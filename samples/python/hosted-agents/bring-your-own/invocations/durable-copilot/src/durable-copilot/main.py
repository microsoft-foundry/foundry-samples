# Copyright (c) Microsoft. All rights reserved.

"""Durable GitHub Copilot agent with the Foundry invocations protocol.

The Copilot code is the same as the GitHub Copilot invocations sample. The
durable part follows the resilient-research sample:

- Each turn runs in a resilient ``@multi_turn_task``, so it outlives the HTTP
  request and the session's idle timeout, and resumes after a restart.
- The turn's events go to a file-backed stream named by the invocation id, so a
  client that lost its connection reconnects with ``GET /invocations/{id}``.
- A message sent while a turn is running steers Copilot natively.

Supports two auth modes selected automatically by environment variables:
  - GITHUB_TOKEN set → uses the GitHub Copilot model (quickest start)
  - FOUNDRY_PROJECT_ENDPOINT + AZURE_AI_MODEL_DEPLOYMENT_NAME set
        → uses a BYOK Foundry model via Managed Identity (no token needed)
"""

import asyncio
import contextlib
import json
import logging
import os
import pathlib
import sys

from dotenv import load_dotenv
from starlette.requests import Request
from starlette.responses import JSONResponse, Response, StreamingResponse

from azure.ai.agentserver.core.streaming import (
    EventStream,
    EventStreamClosedError,
    EventStreamNotFoundError,
    streams,
)
from azure.ai.agentserver.core.tasks import (
    TaskContext,
    multi_turn_task,
    set_resilient_tasks_enabled,
)
from azure.ai.agentserver.invocations import InvocationAgentServerHost
from copilot import CopilotClient, PermissionHandler, ProviderConfig
from copilot.rpc import TaskStatus
from copilot.session_events import SessionEventType

load_dotenv(override=False)

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("durable-copilot")

# Each hosted container serves one session, named by the platform.
SESSION_ID = os.environ.get("FOUNDRY_AGENT_SESSION_ID") or "local"
POLL_SECONDS = 5.0
RECOVERY_NOTE = (
    "The agent restarted while you were working on this request:\n\n{prompt}\n\n"
    "Continue where you left off. The restart stopped any background shells or "
    "subagents you had started, so start again whatever is still needed."
)

# Turn events persist to disk, so a reconnecting client replays what it missed.
# Keep them for a day (the default is 10 minutes); turns can run for hours.
streams.use_file_backed_replay(
    cursor_fn=lambda event: event["sequence_number"], ttl_seconds=24 * 60 * 60
)
set_resilient_tasks_enabled(True)
app = InvocationAgentServerHost()

# On shutdown, end open SSE responses so the server can stop. Their streams stay
# open: the turn resumes after the restart and clients reconnect with GET.
_open_responses: set[asyncio.Future] = set()
app.register_pre_shutdown_callback(lambda: [f.cancel() for f in _open_responses])

_client: CopilotClient | None = None
_session = None


# ── BYOK helpers ─────────────────────────────────────────────────────────────


def _byok_provider() -> tuple[ProviderConfig | None, str | None]:
    """Return (provider, model) for BYOK mode, or (None, None) for Copilot mode."""
    endpoint = os.environ.get("FOUNDRY_PROJECT_ENDPOINT", "")
    model = os.environ.get("AZURE_AI_MODEL_DEPLOYMENT_NAME", "")
    if not endpoint or not model:
        return None, None

    from azure.identity.aio import DefaultAzureCredential

    credential = DefaultAzureCredential()

    # A durable turn can outlive one token, so Copilot asks for a fresh one.
    async def token(_args: dict[str, str]) -> str:
        return (await credential.get_token("https://ai.azure.com/.default")).token

    provider = ProviderConfig(
        type="azure",
        base_url=endpoint,
        wire_api="responses",
        bearer_token_provider=token,
    )
    return provider, model


# ── Session management ───────────────────────────────────────────────────────


async def _ensure_session():
    """Resume the session from $HOME (the persistent data disk) or create it."""
    global _client, _session
    if _session is not None:
        return _session

    provider, model = _byok_provider()
    client = CopilotClient(github_token=os.environ.get("GITHUB_TOKEN"))
    common = dict(
        on_permission_request=PermissionHandler.approve_all,
        streaming=True,
        working_directory=str(pathlib.Path.home()),
        provider=provider,
        model=model,
    )
    try:
        await client.start()
        if await client.get_session_metadata(SESSION_ID) is None:
            _session = await client.create_session(session_id=SESSION_ID, **common)
            logger.info("Created session: %s", SESSION_ID)
        else:
            _session = await client.resume_session(SESSION_ID, **common)
            logger.info("Resumed session: %s", SESSION_ID)
    except BaseException:
        await client.force_stop()
        raise
    _client = client
    return _session


async def _reset() -> None:
    """Drop the session so the next turn reopens it, in case the Copilot CLI died."""
    global _client, _session
    client, _client, _session = _client, None, None
    if client is not None:
        with contextlib.suppress(Exception):
            await client.force_stop()


# ── Durable turn ─────────────────────────────────────────────────────────────


async def _run_turn(prompt: str, on_event, sent: asyncio.Event) -> None:
    """Send the prompt, then wait until Copilot and its background work are done."""
    session = await _ensure_session()
    idle = asyncio.get_running_loop().create_future()

    def on_session_event(event) -> None:
        on_event(event.to_dict())
        if idle.done():
            return
        if event.type == SessionEventType.SESSION_IDLE:
            idle.set_result(None)
        elif event.type == SessionEventType.SESSION_ERROR:
            idle.set_exception(RuntimeError(getattr(event.data, "message", "error")))

    unsubscribe = session.on(on_session_event)
    try:
        # "immediate" steers Copilot if it is still working on the previous message.
        await session.send(prompt, mode="immediate")
        sent.set()
        # A Copilot CLI that exits sends no event, but the status call fails.
        while not idle.done():
            await asyncio.wait([idle], timeout=POLL_SECONDS)
            await session.rpc.metadata.is_processing()
        idle.result()
        # Background shells and subagents can trigger follow-up turns.
        while True:
            await session.rpc.tasks.wait_for_pending()
            tasks = (await session.rpc.tasks.list()).tasks
            busy = (await session.rpc.metadata.is_processing()).processing
            if not busy and all(t.status != TaskStatus.RUNNING for t in tasks):
                return
            await asyncio.sleep(POLL_SECONDS)
    finally:
        unsubscribe()


@multi_turn_task(name="copilot_turn", steerable=True)
async def copilot_turn(ctx: TaskContext[dict]) -> None:
    """Run one Copilot turn durably and stream its events to the invocation."""
    stream = await streams.get_or_create(ctx.input["invocation_id"])
    seq = await stream.last_cursor() or 0
    events: asyncio.Queue = asyncio.Queue()

    async def emit(event: dict) -> None:
        nonlocal seq
        seq += 1
        await stream.emit({"sequence_number": seq, **event})

    async def forward() -> None:
        while (event := await events.get()) is not None:
            await emit(event)

    prompt = ctx.input["input"]
    if ctx.entry_mode == "recovered":
        try:
            await emit({"type": "recovered"})
        except EventStreamClosedError:
            return  # the turn had finished just before the restart
        prompt = RECOVERY_NOTE.format(prompt=prompt)

    sent = asyncio.Event()

    async def steered() -> None:
        await ctx.cancel.wait()
        await sent.wait()  # hand over only once Copilot has this turn's message

    forwarding = asyncio.create_task(forward())
    work = asyncio.create_task(_run_turn(prompt, events.put_nowait, sent))
    stops = [asyncio.create_task(ctx.shutdown.wait()), asyncio.create_task(steered())]

    async def finish(*last: dict) -> None:
        for event in [*last, None]:
            events.put_nowait(event)
        try:
            await forwarding
        finally:
            await stream.close()

    try:
        await asyncio.wait([work, *stops], return_when=asyncio.FIRST_COMPLETED)
        if not work.done():
            work.cancel()
            await asyncio.gather(work, return_exceptions=True)
            if ctx.shutdown.is_set():
                # The stream stays open; this turn resumes after the restart.
                logger.info("durable-copilot: turn paused for recovery")
                return await ctx.exit_for_recovery()
            # A new message arrived. Copilot keeps working, and the next turn
            # passes the message to it.
            logger.info("durable-copilot: turn steered")
            return await finish({"type": "steered"})
        await work
        logger.info("durable-copilot: turn completed")
        await finish()
    except Exception as exc:
        logger.exception("durable-copilot: turn failed")
        await _reset()
        with contextlib.suppress(Exception):
            await finish({"type": "error", "message": str(exc)})
        raise
    finally:
        for task in [work, forwarding, *stops]:
            task.cancel()


# ── HTTP ─────────────────────────────────────────────────────────────────────


def _sse(stream: EventStream, invocation_id: str, after: int | None = None) -> Response:
    async def events():
        closing = asyncio.get_running_loop().create_future()
        _open_responses.add(closing)
        subscription = aiter(stream.subscribe(after=after))
        try:
            while True:
                next_event = asyncio.ensure_future(anext(subscription))
                await asyncio.wait([next_event, closing], return_when=asyncio.FIRST_COMPLETED)
                if closing.done():  # shutting down; the client reconnects later
                    next_event.cancel()
                    return
                try:
                    event = next_event.result()
                except StopAsyncIteration:
                    break
                yield f"id: {event['sequence_number']}\ndata: {json.dumps(event)}\n\n".encode()
            done = {"invocation_id": invocation_id, "session_id": SESSION_ID}
            yield f"event: done\ndata: {json.dumps(done)}\n\n".encode()
        finally:
            _open_responses.discard(closing)

    return StreamingResponse(
        events(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "Connection": "keep-alive"},
    )


@app.invoke_handler
async def handle_invoke(request: Request) -> Response:
    """Start a turn (or steer the running one) and stream its events."""
    try:
        data = await request.json()
        if not isinstance(data, dict):
            raise ValueError("body is not a JSON object")
        input_text = data.get("input")
        if not isinstance(input_text, str) or not input_text.strip():
            raise ValueError('missing or empty "input" field')
    except (json.JSONDecodeError, ValueError):
        return JSONResponse(
            status_code=400,
            content={
                "error": "invalid_request",
                "message": (
                    'Request body must be a JSON object with a non-empty "input" string, '
                    'e.g. {"input": "What can you help me with?"}'
                ),
            },
        )
    invocation_id = request.state.invocation_id
    stream = await streams.get_or_create(invocation_id)
    # One task per session: a message sent while a turn runs is queued as a steer.
    await copilot_turn.start(
        task_id="copilot",
        input={"input": input_text.strip(), "invocation_id": invocation_id},
    )
    return _sse(stream, invocation_id)


@app.get_invocation_handler
async def handle_get(request: Request) -> Response:
    """Reconnect to a turn's events, skipping those up to ``Last-Event-ID``."""
    invocation_id = request.state.invocation_id
    last = request.headers.get("last-event-id") or request.query_params.get("last_event_id", "")
    try:
        stream = await streams.get(invocation_id)
    except EventStreamNotFoundError:
        return JSONResponse({"error": "not_found"}, status_code=404)
    return _sse(stream, invocation_id, int(last) if last.isdigit() else None)


if __name__ == "__main__":
    has_token = bool(os.environ.get("GITHUB_TOKEN"))
    has_byok = bool(
        os.environ.get("FOUNDRY_PROJECT_ENDPOINT")
        and os.environ.get("AZURE_AI_MODEL_DEPLOYMENT_NAME")
    )
    if not has_token and not has_byok:
        sys.exit(
            "Error: Set GITHUB_TOKEN (Copilot model) or "
            "FOUNDRY_PROJECT_ENDPOINT + AZURE_AI_MODEL_DEPLOYMENT_NAME "
            "(BYOK Foundry model)")
    app.run()