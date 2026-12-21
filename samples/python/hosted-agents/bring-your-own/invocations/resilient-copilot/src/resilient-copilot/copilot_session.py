"""Small Copilot SDK bridge: authentication, sessions, events, and questions."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
import logging
import os
from pathlib import Path
from typing import Any
import uuid

from copilot import CopilotClient, PermissionHandler, ProviderConfig
from copilot._telemetry import get_trace_context
from copilot.session_events import SessionEventType

logger = logging.getLogger(__name__)

QuestionHandler = Callable[[dict[str, Any]], Awaitable[None]]


class CopilotHarness:
    """Own one CLI process and one session for the duration of a turn."""

    def __init__(
        self, invocation_id: str, task_id: str, on_question: QuestionHandler
    ) -> None:
        self.invocation_id = invocation_id
        self.task_id = task_id
        self.session: Any = None
        self.accepting = True
        self._client: CopilotClient | None = None
        self._credential: Any = None
        self._on_question = on_question
        self._queue: asyncio.Queue[tuple[int, Any]] = asyncio.Queue()
        self._unsubscribe: Callable[[], None] | None = None
        self._pending: dict[str, asyncio.Future] = {}
        self._send_lock = asyncio.Lock()
        self._generation = 0

    @staticmethod
    def has_backend() -> bool:
        byok = bool(
            (
                os.environ.get("AZURE_AI_MODEL_ENDPOINT")
                or os.environ.get("FOUNDRY_PROJECT_ENDPOINT")
            )
            and os.environ.get("AZURE_AI_MODEL_DEPLOYMENT_NAME")
        )
        return byok or bool(os.environ.get("GITHUB_TOKEN"))

    def _byok_provider(self) -> tuple[Any, str | None]:
        endpoint = os.environ.get("AZURE_AI_MODEL_ENDPOINT") or os.environ.get(
            "FOUNDRY_PROJECT_ENDPOINT"
        )
        model = os.environ.get("AZURE_AI_MODEL_DEPLOYMENT_NAME")
        if not endpoint or not model:
            return None, None

        from azure.identity.aio import DefaultAzureCredential

        self._credential = DefaultAzureCredential()

        async def token_provider(_args: dict[str, str]) -> str:
            # Copilot calls this for every model request; Azure Identity caches/refreshes.
            token = await self._credential.get_token("https://ai.azure.com/.default")
            return token.token

        return ProviderConfig(
            type="azure",
            base_url=endpoint,
            wire_api="responses",
            bearer_token_provider=token_provider,
        ), model

    async def start(self, session_id: str, config_dir: Path, *, resume: bool) -> None:
        provider, model = self._byok_provider()
        if not self.has_backend():
            raise RuntimeError("Configure a Foundry model or GITHUB_TOKEN.")
        self._client = CopilotClient() if provider else CopilotClient(
            github_token=os.environ["GITHUB_TOKEN"]
        )
        await self._client.start()
        workspace = config_dir / "work"
        workspace.mkdir(parents=True, exist_ok=True)
        options = {
            "config_directory": str(config_dir),
            "working_directory": str(workspace),
            "streaming": True,
            "provider": provider,
            "model": model,
            # This is a trusted demo, not a sandbox for untrusted users.
            "on_permission_request": PermissionHandler.approve_all,
            "on_elicitation_request": self._elicitation_handler,
        }
        if resume:
            self.session = await self._client.resume_session(session_id, **options)
        else:
            self.session = await self._client.create_session(
                session_id=session_id, **options
            )
        self._unsubscribe = self.session.on(self._on_event)
        logger.info(
            "%s Copilot session: %s", "Resumed" if resume else "Created", session_id
        )

    def _on_event(self, event: Any) -> None:
        """Queue an event with the send generation it arrived in.

        The SDK schedules session events on the event loop with
        ``call_soon_threadsafe``, so this runs on the loop thread.
        """
        self._queue.put_nowait((self._generation, event))

    def _next_generation(self) -> None:
        self._generation += 1

    async def send(self, prompt: str, mode: str = "enqueue") -> str:
        async with self._send_lock:
            if not self.accepting or self.session is None:
                raise RuntimeError("Copilot is starting or closing; retry shortly.")
            loop = asyncio.get_running_loop()

            def accepted(_result: Any) -> None:
                # The SDK calls this on its reader thread before reading the next
                # event, so the bump is queued after older events and before any
                # idle that follows this send. Only those later idles end the turn.
                loop.call_soon_threadsafe(self._next_generation)

            # Same RPC as session.send, plus the SDK's response-boundary hook.
            params = {"sessionId": self.session.session_id, "prompt": prompt, "mode": mode}
            params.update(get_trace_context())
            response = await self.session._client.request(
                "session.send", params, on_response_inline=accepted
            )
            return response["messageId"]

    async def events(self) -> AsyncIterator[Any]:
        idle_generation: int | None = None
        while True:
            generation, event = await self._queue.get()
            yield event
            data = event.data
            parent = not (
                getattr(event, "agent_id", None)
                or getattr(data, "parent_tool_call_id", None)
                or getattr(data, "parent_agent_task_id", None)
            )
            if parent and event.type == SessionEventType.SESSION_ERROR:
                raise RuntimeError(str(data))
            if parent and event.type == SessionEventType.SESSION_IDLE:
                idle_generation = generation
            if idle_generation is not None:
                async with self._send_lock:
                    # End after the events already queued behind the parent idle,
                    # unless a newer native send made that idle stale.
                    if idle_generation == self._generation and self._queue.empty():
                        self.accepting = False
                        return

    async def _elicitation_handler(self, context: Any) -> dict[str, Any]:
        def field(name: str) -> Any:
            if isinstance(context, dict):
                return context.get(name)
            return getattr(context, name, None)

        question = {
            "elicitation_id": str(uuid.uuid4()),
            "message": str(field("message") or ""),
            "schema": dict(field("requestedSchema") or field("requested_schema") or {}),
        }
        future = asyncio.get_running_loop().create_future()
        self._pending[question["elicitation_id"]] = future
        try:
            await self._on_question(question)
            return await future
        except asyncio.CancelledError:
            return {"action": "cancel"}
        finally:
            self._pending.pop(question["elicitation_id"], None)

    def answer_elicitation(self, elicitation_id: str, decision: dict[str, Any]) -> bool:
        future = self._pending.get(elicitation_id)
        if future is None or future.done():
            return False
        future.set_result(decision)
        return True

    async def abort(self) -> None:
        self.accepting = False
        if self.session is not None:
            await self.session.abort()

    async def close(self) -> None:
        """Stop the CLI before the caller snapshots its files."""
        self.accepting = False
        for future in self._pending.values():
            future.cancel()
        if self._unsubscribe is not None:
            self._unsubscribe()
            self._unsubscribe = None
        try:
            if self._client is not None:
                try:
                    await self._client.stop()
                except Exception:
                    # Do not snapshot files while a failed stop leaves a writer.
                    await self._client.force_stop()
                    raise
                finally:
                    self._client = None
                    self.session = None
        finally:
            if self._credential is not None:
                await self._credential.close()
                self._credential = None
