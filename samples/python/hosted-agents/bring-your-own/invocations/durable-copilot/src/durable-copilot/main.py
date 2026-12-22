"""A GitHub Copilot agent made durable with one resilient task.

The Copilot code is the same as the plain GitHub Copilot sample. The durable
part is ``copilot_turn``: each turn runs in a ``@multi_turn_task``, so it
outlives the HTTP request and the session's idle timeout, and resumes after a
restart. Copilot keeps its sessions in its default store under ``$HOME``, which
is the agent's persistent data disk.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
from pathlib import Path
from typing import Any
import uuid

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

# Each hosted container serves one session, named by the platform. Tasks use
# the same id, falling back to "local" when it is not set.
SESSION_ID = os.environ.get("FOUNDRY_AGENT_SESSION_ID") or "local"
TASK_ID = "copilot"
# On the persistent disk: the turn whose prompt Copilot accepted, and the
# background shells and subagents it is running. A restart stops those
# processes, so a recovered turn asks Copilot to start them again.
STATE_FILE = Path.home() / ".durable-copilot-turn.json"

set_resilient_tasks_enabled(True)
app = InvocationAgentServerHost()

_live: LiveSession | None = None
# SSE clients; every event of the current turn is sent to all of them.
_listeners: set[asyncio.Queue] = set()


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


class LiveSession:
    """This container's Copilot session, and the turn running on it."""

    def __init__(self) -> None:
        self.client: CopilotClient | None = None
        self.session: Any = None
        self.queue: asyncio.Queue = asyncio.Queue()
        self.lock = asyncio.Lock()
        self.work = BackgroundWork()
        self.active = False
        self.turn_id: str | None = None
        self.saved: list[str] | None = None

    def save(self) -> None:
        """Record this turn and its running background work, when it changes."""
        background = sorted(self.work.running.values())
        if background != self.saved:
            STATE_FILE.write_text(json.dumps({"turn_id": self.turn_id, "background": background}))
            self.saved = background

    def receive(self, event: Any) -> None:
        # The SDK delivers session events on the event loop.
        self.queue.put_nowait(event)

    async def open(self) -> None:
        provider, model = _byok_provider()
        self.client = (CopilotClient() if provider
                       else CopilotClient(github_token=os.environ["GITHUB_TOKEN"]))
        options = dict(
            on_event=self.receive,
            on_permission_request=PermissionHandler.approve_all,
            working_directory=str(Path.home()),
            streaming=True,
            provider=provider,
            model=model,
        )
        try:
            await self.client.start()
            if await self.client.get_session_metadata(SESSION_ID) is None:
                self.session = await self.client.create_session(session_id=SESSION_ID, **options)
            else:
                # Work that a restart interrupted is marked as interrupted; a
                # recovered turn tells Copilot to continue it.
                self.session = await self.client.resume_session(SESSION_ID, **options)
        except BaseException:  # including cancellation, so no Copilot CLI leaks
            await self.client.force_stop()
            raise

    async def send(self, prompt: str, mode: str = "enqueue") -> None:
        """``session.send``, plus a SENT marker at its RPC response in the event queue."""
        loop = asyncio.get_running_loop()
        params = {"sessionId": SESSION_ID, "prompt": prompt, "mode": mode}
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
        """Send a message into the running turn; False if no turn is running."""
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
                self.save()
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
                _broadcast(event.to_dict())


def _saved_turn() -> dict[str, Any]:
    try:
        return json.loads(STATE_FILE.read_text())
    except (FileNotFoundError, ValueError):
        return {}


def _recovery_note(stopped: list[str]) -> str:
    note = "The agent restarted before this turn finished."
    if stopped:
        items = "\n".join(f"- {item}" for item in stopped)
        note += f" The restart stopped this background work:\n{items}\n"
    return note + " Continue where you left off, and start again whatever is still needed."


def _broadcast(item: dict[str, Any] | None) -> None:
    for listener in list(_listeners):
        listener.put_nowait(item)


# On SIGTERM, end open streams first so the server can drain and the running
# turn gets ctx.shutdown. Clients reconnect by sending another message.
app.register_pre_shutdown_callback(lambda: _broadcast(None))


@multi_turn_task(name="copilot_turn")
async def copilot_turn(ctx: TaskContext[dict]) -> None:
    """Run one Copilot turn durably."""
    global _live
    live: LiveSession | None = None

    async def turn() -> None:
        global _live
        nonlocal live
        if _live is None:
            live = LiveSession()
            await live.open()
            _live = live
        live = _live
        turn_id = ctx.input["turn_id"]
        async with live.lock:
            while not live.queue.empty():
                live.queue.get_nowait()  # events from before this turn
            live.work = BackgroundWork()
            live.active = True
            live.turn_id, live.saved = turn_id, None
        prompt = ctx.input["prompt"]
        saved = _saved_turn()
        answered = None
        if ctx.entry_mode == "recovered" and saved.get("turn_id") == turn_id:
            answered = recorded_turn(await live.session.get_events(), prompt)
        if answered is None:
            await live.send(prompt)
            live.save()
        elif answered and not saved.get("background"):
            live.work.idle = True
        else:
            # The restart interrupted Copilot or stopped its background work.
            await live.send(_recovery_note(saved.get("background", [])))
        await live.run_until_done()

    # Watch for shutdown and cancel from the start, even while Copilot opens.
    run = asyncio.create_task(turn())
    stops = [asyncio.create_task(e.wait()) for e in (ctx.shutdown, ctx.cancel)]
    try:
        await asyncio.wait([run, *stops], return_when=asyncio.FIRST_COMPLETED)
        if not run.done():
            run.cancel()
            await asyncio.gather(run, return_exceptions=True)
            if ctx.shutdown.is_set():
                # Copilot's session and files are on disk; resume after the restart.
                logger.info("durable-copilot: turn paused for recovery")
                return await ctx.exit_for_recovery()
            if live is not None and live.session is not None:
                await live.session.abort()
            logger.info("durable-copilot: turn cancelled")
            return
        await run
        logger.info("durable-copilot: turn completed")
    except Exception as exc:
        logger.exception("durable-copilot: turn failed")
        _broadcast({"type": "error", "message": str(exc)})
        if live is not None and _live is live:
            # Reopen from $HOME next turn, in case the Copilot CLI died.
            _live = None
            if live.client is not None:
                with contextlib.suppress(Exception):
                    await live.client.force_stop()
        raise
    finally:
        for task in [run, *stops]:
            if not task.done():
                task.cancel()
        if live is not None:
            live.active = False
        _broadcast(None)


def _sse(listener: asyncio.Queue, status: dict[str, Any]) -> StreamingResponse:
    async def events():
        try:
            yield f"data: {json.dumps(status)}\n\n".encode()
            while (item := await listener.get()) is not None:
                yield f"data: {json.dumps(item, default=str)}\n\n".encode()
            yield f"event: done\ndata: {json.dumps(status)}\n\n".encode()
        finally:
            _listeners.discard(listener)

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
    listener: asyncio.Queue = asyncio.Queue()
    _listeners.add(listener)
    try:
        if _live is not None and await _live.steer(prompt):
            action = "steered"
        else:
            await copilot_turn.start(
                task_id=TASK_ID, input={"prompt": prompt, "turn_id": uuid.uuid4().hex}
            )
            action = "started"
    except TaskConflictError:
        _listeners.discard(listener)
        return JSONResponse(
            {"error": "A turn is starting or finishing; retry shortly."}, status_code=409
        )
    except Exception:
        _listeners.discard(listener)
        logger.exception("Could not start or steer the Copilot turn")
        return JSONResponse({"error": "Could not reach Copilot."}, status_code=503)

    return _sse(listener, {"type": f"turn.{action}", "session_id": SESSION_ID})


if __name__ == "__main__":
    app.run()