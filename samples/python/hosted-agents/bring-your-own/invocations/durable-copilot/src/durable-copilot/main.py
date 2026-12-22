"""A GitHub Copilot agent made durable with one resilient task.

The Copilot code is the same as the plain GitHub Copilot sample. The durable
part is ``copilot_turn``: each turn runs in a ``@multi_turn_task``, so it
outlives the HTTP request and the session's idle timeout, and resumes after a
restart. Copilot keeps its sessions in its default store under ``$HOME``, which
is the agent's persistent data disk.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
from pathlib import Path
from typing import Any

from dotenv import load_dotenv
from starlette.requests import Request
from starlette.responses import JSONResponse, Response, StreamingResponse

from azure.ai.agentserver.core.tasks import (
    TaskConflictError,
    TaskContext,
    multi_turn_task,
    set_resilient_tasks_enabled,
)
from azure.ai.agentserver.invocations import InvocationAgentServerHost
from copilot import CopilotClient, PermissionHandler, ProviderConfig
from copilot._telemetry import get_trace_context

try:
    from .background import SENT, BackgroundWork, recorded_turn
except ImportError:  # running main.py from this directory
    from background import SENT, BackgroundWork, recorded_turn

load_dotenv(override=False)
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("durable-copilot")

set_resilient_tasks_enabled(True)
app = InvocationAgentServerHost()

_client: CopilotClient | None = None
_client_lock = asyncio.Lock()
_provider: ProviderConfig | None = None
_model: str | None = None
_sessions: dict[str, LiveSession] = {}
# SSE clients of each session; every event of its turns is sent to all of them.
_listeners: dict[str, set[asyncio.Queue]] = {}


def has_backend() -> bool:
    byok = os.environ.get("FOUNDRY_PROJECT_ENDPOINT") and os.environ.get(
        "AZURE_AI_MODEL_DEPLOYMENT_NAME"
    )
    return bool(byok or os.environ.get("GITHUB_TOKEN"))


def _byok_provider() -> tuple[ProviderConfig | None, str | None]:
    endpoint = os.environ.get("FOUNDRY_PROJECT_ENDPOINT")
    model = os.environ.get("AZURE_AI_MODEL_DEPLOYMENT_NAME")
    if not endpoint or not model:
        return None, None
    from azure.identity.aio import DefaultAzureCredential

    credential = DefaultAzureCredential()

    async def token_provider(_args: dict[str, str]) -> str:
        # Called for each model request; Azure Identity caches and refreshes.
        return (await credential.get_token("https://ai.azure.com/.default")).token

    provider = ProviderConfig(
        type="azure", base_url=endpoint, wire_api="responses",
        bearer_token_provider=token_provider,
    )
    return provider, model


async def _get_client() -> CopilotClient:
    global _client, _provider, _model
    async with _client_lock:
        if _client is None:
            _provider, _model = _byok_provider()
            client = (CopilotClient() if _provider
                      else CopilotClient(github_token=os.environ["GITHUB_TOKEN"]))
            await client.start()
            _client = client
        return _client


class LiveSession:
    """One Copilot session in this process, and the turn running on it."""

    def __init__(self, session_id: str) -> None:
        self.session_id = session_id
        self.session: Any = None
        self.queue: asyncio.Queue = asyncio.Queue()
        self.lock = asyncio.Lock()
        self.work = BackgroundWork()
        self.active = False

    def receive(self, event: Any) -> None:
        # The SDK delivers session events on the event loop.
        self.queue.put_nowait(event)

    async def open(self, *, recovered: bool) -> None:
        client = await _get_client()
        options = dict(
            on_event=self.receive,
            on_permission_request=PermissionHandler.approve_all,
            working_directory=str(Path.home()),
            streaming=True,
            provider=_provider,
            model=_model,
        )
        if await client.get_session_metadata(self.session_id) is None:
            self.session = await client.create_session(session_id=self.session_id, **options)
        else:
            # After a restart, let Copilot finish the work it had in flight.
            self.session = await client.resume_session(
                self.session_id, continue_pending_work=recovered or None, **options
            )

    async def send(self, prompt: str, mode: str = "enqueue") -> None:
        """``session.send``, plus a SENT marker at its RPC response in the event queue."""
        loop = asyncio.get_running_loop()
        params = {"sessionId": self.session_id, "prompt": prompt, "mode": mode}
        params.update(get_trace_context())
        self.work.unacked_sends += 1
        try:
            # The SDK runs this callback on its reader thread before it reads the
            # next event, so SENT lands between older events and newer ones.
            await self.session._client.request(
                "session.send", params,
                on_response_inline=lambda _: loop.call_soon_threadsafe(
                    self.queue.put_nowait, SENT),
            )
        except Exception:
            self.work.unacked_sends -= 1
            raise

    async def steer(self, prompt: str) -> bool:
        """Send a message into the running turn; False if no turn is running here."""
        async with self.lock:
            if not self.active:
                return False
            await self.send(prompt, mode="immediate")
            return True

    async def run_until_done(self) -> None:
        """Stream events until the main agent, subagents and shells are all done."""
        work = self.work
        while True:
            if work.refresh_needed and self.queue.empty():
                await work.refresh(self.session)
            async with self.lock:
                if self.queue.empty() and work.done():
                    self.active = False
                    return
            try:
                async with asyncio.timeout(work.wait_seconds()):
                    event = await self.queue.get()
            except TimeoutError:
                work.refresh_needed = True
                continue
            work.observe(event)
            if event is not SENT:
                _broadcast(self.session_id, event.to_dict())


def _broadcast(session_id: str, item: dict[str, Any] | None) -> None:
    for listener in list(_listeners.get(session_id, ())):
        listener.put_nowait(item)


@multi_turn_task(name="copilot_turn")
async def copilot_turn(ctx: TaskContext[dict]) -> None:
    """Run one Copilot turn durably."""
    session_id = ctx.input["session_id"]
    prompt = ctx.input["prompt"]
    recovered = ctx.entry_mode == "recovered"
    live = run = None
    stops: list[asyncio.Task] = []
    try:
        live = _sessions.get(session_id)
        if live is None:
            live = LiveSession(session_id)
            await live.open(recovered=recovered)
            _sessions[session_id] = live
        async with live.lock:
            while not live.queue.empty():
                live.queue.get_nowait()  # events from before this turn
            live.work = BackgroundWork()
            live.active = True

        answered = None
        if recovered:
            answered = recorded_turn(await live.session.get_events(), prompt)
        if answered is None:
            await live.send(prompt)
        else:
            live.work.idle = answered
        run = asyncio.create_task(live.run_until_done())
        stops = [asyncio.create_task(e.wait()) for e in (ctx.shutdown, ctx.cancel)]
        await asyncio.wait([run, *stops], return_when=asyncio.FIRST_COMPLETED)
        if not run.done():
            run.cancel()
            if ctx.shutdown.is_set():
                # Copilot's session and files are on disk; resume after the restart.
                logger.info("durable-copilot: turn paused for recovery")
                return await ctx.exit_for_recovery()
            await live.session.abort()
            logger.info("durable-copilot: turn cancelled")
            return
        await run
        logger.info("durable-copilot: turn completed")
    except Exception as exc:
        logger.exception("durable-copilot: turn failed")
        _broadcast(session_id, {"type": "error", "message": str(exc)})
        raise
    finally:
        for task in [run, *stops]:
            if task is not None and not task.done():
                task.cancel()
        if live is not None:
            live.active = False
        _broadcast(session_id, None)


def _sse(session_id: str, listener: asyncio.Queue, status: dict[str, Any]):
    async def events():
        try:
            yield f"data: {json.dumps(status)}\n\n".encode()
            while (item := await listener.get()) is not None:
                yield f"data: {json.dumps(item, default=str)}\n\n".encode()
            yield f"event: done\ndata: {json.dumps(status)}\n\n".encode()
        finally:
            _listeners.get(session_id, set()).discard(listener)

    return StreamingResponse(
        events(), media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "Connection": "keep-alive"},
    )


@app.invoke_handler
async def handle_invoke(request: Request) -> Response:
    """Start a turn, or steer the running one, and stream the turn's events."""
    try:
        body = await request.json()
    except json.JSONDecodeError:
        body = None
    prompt = body.get("input") if isinstance(body, dict) else body
    if not isinstance(prompt, str) or not prompt.strip():
        return JSONResponse(
            {"error": 'Send a JSON string or {"input": "..."}.'}, status_code=400
        )
    prompt = prompt.strip()
    if not has_backend():
        return JSONResponse(
            {"error": "Set FOUNDRY_PROJECT_ENDPOINT and AZURE_AI_MODEL_DEPLOYMENT_NAME, "
                      "or GITHUB_TOKEN."}, status_code=503,
        )
    session_id = request.state.session_id
    task_id = f"copilot-{session_id}"
    listener: asyncio.Queue = asyncio.Queue()
    _listeners.setdefault(session_id, set()).add(listener)
    try:
        live = _sessions.get(session_id)
        if live is not None and await live.steer(prompt):
            action = "steered"
        else:
            await copilot_turn.start(
                task_id=task_id, input={"session_id": session_id, "prompt": prompt}
            )
            action = "started"
    except TaskConflictError:
        _listeners[session_id].discard(listener)
        return JSONResponse(
            {"error": "A turn for this session is starting or finishing; retry shortly."},
            status_code=409,
        )
    except Exception:
        _listeners[session_id].discard(listener)
        logger.exception("Could not start or steer the Copilot turn")
        return JSONResponse({"error": "Could not reach Copilot."}, status_code=503)

    status = {"type": f"turn.{action}", "session_id": session_id, "task_id": task_id}
    return _sse(session_id, listener, status)


if __name__ == "__main__":
    app.run()
