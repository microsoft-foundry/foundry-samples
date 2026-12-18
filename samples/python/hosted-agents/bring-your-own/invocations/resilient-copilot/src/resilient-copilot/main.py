"""HTTP host for the resilient Copilot agent (invocations protocol).

Endpoints
---------
``POST /invocations``  JSON string, or ``{"input": "...", "mode": "immediate"|"enqueue"?}``
    * No active turn on this session → starts (or resumes) the resilient task.
    * Active turn on this session → delivers the input to the *live* Copilot
      session as steering (``mode="immediate"``, redirects the current turn) or
      queued follow-up (``mode="enqueue"``). This is Copilot's native
      multi-input control, not the framework's cancel-and-re-enter queue.
    Returns ``202`` with ``{invocation_id, session_id, task_id, action}`` or a
    live SSE stream when ``Accept: text/event-stream`` is set.

``GET /invocations/{id}``
    * ``Accept: text/event-stream`` (+ optional ``?last_event_id=N``) →
      reconnectable SSE; the file-backed replay serves the gap after a client
      drop or a container crash before live-tailing.
    * Otherwise → JSON snapshot of the task's status / metadata.

``POST /invocations`` (or local ``POST /elicit``)
    Body: ``{"session_id","elicitation_id","action","content"?}``.
    Answers a human-in-the-loop pause. If the elicitation is still parked in
    this process, the answer resolves it directly; if it was raised in a
    pre-crash lifetime (no live Future), the answer is delivered to the resumed
    session as a normal message so the human's decision is not lost.

``POST /invocations/{id}/cancel``
    Aborts the in-flight Copilot turn and cooperatively winds down the task.

Streaming wiring: ``streams.use_file_backed_replay(...)`` is registered once at
import so per-turn events persist to disk and survive a container crash;
``cursor_fn`` reads each event's ``sequence_number`` so ``?last_event_id=N``
reconnects skip exactly what the client already received.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import uuid
from collections.abc import AsyncGenerator
from typing import Any

from dotenv import load_dotenv

# Local modules construct environment-dependent snapshot/crash configuration at
# import time, so load .env before importing them.
load_dotenv(override=False)

from starlette.requests import Request
from starlette.responses import JSONResponse, Response, StreamingResponse

from azure.ai.agentserver.core.streaming import (
    EventStream,
    EventStreamNotFoundError,
    streams,
)
from azure.ai.agentserver.core.tasks import set_resilient_tasks_enabled
from azure.ai.agentserver.invocations import InvocationAgentServerHost

try:
    from .agent import (
        HarnessStartingError,
        InputRejectedError,
        InvocationIdConflictError,
        claim_harness_start,
        claim_invocation,
        copilot_agent,
        fail_harness_start,
        get_invocation_status,
        mark_client_cancel,
        release_invocation_claim,
        submit_elicitation_decision,
        submit_native_input,
    )
    from .copilot_session import (
        CopilotHarness,
        HarnessClosingError,
        SendInterruptedError,
    )
    from .store import validate_session_id
except ImportError:  # allow `python main.py` from inside this directory
    from agent import (
        HarnessStartingError,
        InputRejectedError,
        InvocationIdConflictError,
        claim_harness_start,
        claim_invocation,
        copilot_agent,
        fail_harness_start,
        get_invocation_status,
        mark_client_cancel,
        release_invocation_claim,
        submit_elicitation_decision,
        submit_native_input,
    )
    from copilot_session import (
        CopilotHarness,
        HarnessClosingError,
        SendInterruptedError,
    )
    from store import validate_session_id

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

# Per-turn streams persist to disk so they survive a container crash + restart.
# cursor_fn reads the agent's sequence_number so ?last_event_id=N reconnects
# skip already-delivered events. Each event is kept for the default 1-day turn
# timeout plus an hour, so a late reconnect (for example, a human returning to
# answer an elicitation) still replays the whole turn.
_REPLAY_TTL_SECONDS = 25 * 60 * 60
streams.use_file_backed_replay(
    cursor_fn=lambda ev: ev["sequence_number"], ttl_seconds=_REPLAY_TTL_SECONDS
)

app = InvocationAgentServerHost()

# Opt into resilient-task startup recovery so a restarted container re-invokes
# in-flight tasks with ctx.entry_mode == "recovered".
set_resilient_tasks_enabled(True)


def _task_id(session_id: str) -> str:
    return f"copilot-{validate_session_id(session_id)}"


_INPUT_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,128}$")
_ELICITATION_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,128}$")
_MISSING = object()
# Invocation statuses whose turn may still run (an interrupted turn lost its
# lease and may be continued by a recovered owner).
_ACTIVE_STATUSES = frozenset({"running", "interrupted"})
# Each pass delivers natively, claims the replacement start, or waits on the
# request that claimed it. Repeated handoffs past this bound return busy.
_START_ROUTING_ATTEMPTS = 3


def _validate_input_id(value: Any = _MISSING) -> str:
    if value is _MISSING:
        return str(uuid.uuid4())
    if not isinstance(value, str) or not _INPUT_ID_RE.fullmatch(value):
        raise ValueError(
            "input_id must be 1-128 ASCII letters, digits, underscores, or hyphens"
        )
    return value


def _invalid_session_response(exc: ValueError) -> JSONResponse:
    return JSONResponse(
        {"error": "invalid_request", "message": str(exc)}, status_code=400
    )


def _busy_response(exc: HarnessStartingError) -> JSONResponse:
    return JSONResponse(
        {"error": "busy", "message": str(exc)},
        status_code=503,
        headers={"Retry-After": "5"},
    )


def _interrupted_response(exc: SendInterruptedError) -> JSONResponse:
    # The turn stopped before Copilot acknowledged this control, so its
    # delivery is unknown and the invocation id stays claimed. The control is
    # kept for the session's next turn unless this turn was explicitly
    # cancelled. A resend could deliver it twice, so the client is pointed at
    # the owning invocation instead of being invited to retry.
    return JSONResponse(
        {
            "error": "interrupted",
            "message": (
                "The Copilot turn stopped before acknowledging this request. "
                "Unless that turn ends cancelled, the session's next turn "
                "delivers it, so do not resend it; poll invocation_id for the "
                "turn's status."
            ),
            **getattr(exc, "receipt", {}),
        },
        status_code=503,
    )


def _validate_elicitation_id(value: Any) -> str:
    if not isinstance(value, str) or not _ELICITATION_ID_RE.fullmatch(value):
        raise ValueError(
            "elicitation_id must be 1-128 ASCII letters, digits, underscores, or hyphens"
        )
    return value


def _session_id(request: Request) -> str:
    """Resolve the caller's session; the query parameter is only a local fallback."""
    return (
        getattr(request.state, "session_id", "")
        or app.config.session_id
        or request.query_params.get("agent_session_id")
        or ""
    )


# --- SSE rendering ---------------------------------------------------------


async def _sse_from_stream(
    stream: EventStream,
    invocation_id: str,
    *,
    skip_after: int | None = None,
) -> AsyncGenerator[bytes, None]:
    """Render a stream's events as SSE bytes; each id is the reconnect cursor."""
    try:
        async for chunk in stream.subscribe(after=skip_after):
            seq = chunk.get("sequence_number", "")
            yield f"id: {seq}\ndata: {json.dumps(chunk)}\n\n".encode()
        done = {"type": "done", "invocation_id": invocation_id}
        yield f"event: done\ndata: {json.dumps(done)}\n\n".encode()
    except EventStreamNotFoundError:
        superseded = {"type": "superseded", "invocation_id": invocation_id}
        yield f"event: superseded\ndata: {json.dumps(superseded)}\n\n".encode()


# --- Invocation handlers ---------------------------------------------------


@app.invoke_handler
async def handle_invoke(request: Request) -> Response:
    """Start / resume a turn, or steer / queue a live one."""
    try:
        body = await request.json()
    except ValueError:
        body = None
    data = body if isinstance(body, dict) else {}
    if "elicitation_id" in data:
        return await handle_elicit(request)
    prompt = body if isinstance(body, str) else data.get("input")
    prompt = prompt.strip() if isinstance(prompt, str) else ""
    if not prompt:
        return JSONResponse(
            {
                "error": "invalid_request",
                "message": 'Send a non-empty JSON string or an object with a non-empty "input" string.',
            },
            status_code=400,
        )
    mode = data.get("mode")
    if mode not in (None, "immediate", "enqueue"):
        return JSONResponse(
            {
                "error": "invalid_request",
                "message": 'mode must be "immediate" or "enqueue".',
            },
            status_code=400,
        )

    invocation_id: str = request.state.invocation_id
    try:
        session_id = validate_session_id(str(request.state.session_id))
        input_id = _validate_input_id(
            data["input_id"] if "input_id" in data else _MISSING
        )
        task_id = _task_id(session_id)
    except ValueError as exc:
        return _invalid_session_response(exc)
    conflict = JSONResponse(
        {
            "error": "invocation_id_conflict",
            "message": "This invocation id was already used; send a new request id.",
        },
        status_code=409,
    )
    # Claim the id atomically before any stream or status exists, so concurrent
    # requests cannot share one id's replay stream or status record, even
    # across sessions and replicas. The claim is released only when this
    # request knows nothing was delivered or started, so a retry can reuse the
    # id. Any other outcome, including a client disconnect while the task
    # consumer may already be delivering the input, keeps it claimed.
    try:
        await claim_invocation(
            invocation_id, {"session_id": session_id, "input_id": input_id}
        )
    except InvocationIdConflictError:
        return conflict
    release_claim = False
    try:
        try:
            existing = await get_invocation_status(invocation_id)
        except BaseException:
            release_claim = True
            raise
        if existing is not None:
            # A record written before this request; the id stays claimed.
            return conflict

        # The live task consumer durably journals the input before native
        # Copilot delivery and acknowledges only after a live snapshot is
        # saved. When no harness is usable, exactly one request claims the
        # replacement start; concurrent requests wait for that harness and
        # deliver natively.
        slot = None
        for _ in range(_START_ROUTING_ATTEMPTS):
            try:
                delivered = await submit_native_input(
                    session_id, input_id, prompt, mode or "enqueue"
                )
            except HarnessStartingError as exc:
                release_claim = True
                return _busy_response(exc)
            except SendInterruptedError as exc:
                return _interrupted_response(exc)
            except InputRejectedError as exc:
                release_claim = True
                return JSONResponse(
                    {"error": "input_rejected", "message": str(exc)}, status_code=409
                )
            if delivered is not None:
                return JSONResponse(
                    {
                        **delivered,
                        "action": "steer" if mode == "immediate" else "queue",
                        "session_id": session_id,
                    },
                    status_code=202,
                )
            # None: no usable harness took the input, so nothing was sent.
            slot = claim_harness_start(session_id)
            if slot is not None:
                break
        if slot is None:
            release_claim = True
            return _busy_response(
                HarnessStartingError(
                    "The Copilot session is still starting; retry shortly."
                )
            )

        # This request owns the replacement start: begin a framework-durable
        # turn instead of touching a missing or closing Copilot session.
        try:
            stream = await streams.get_or_create(invocation_id)
        except BaseException as exc:
            # The start was never attempted, so a waiting request may take it over.
            fail_harness_start(session_id, exc, slot)
            release_claim = True
            raise

        # Once requested, a start may take effect even if this request is
        # cancelled, so it runs as its own task and only that task's own
        # failure releases the reservation. Releasing it on a client disconnect
        # would let another request start a second turn that cancels this one.
        # For the same reason the invocation id stays claimed from here on.
        start = asyncio.ensure_future(
            copilot_agent.start(
                task_id=task_id,
                input={
                    "prompt": prompt,
                    "session_id": session_id,
                    "invocation_id": invocation_id,
                    "call_id": getattr(request.state, "call_id", None),
                    "input_id": input_id,
                    "mode": mode,
                },
            )
        )

        def _release_failed_start(task: asyncio.Future[Any]) -> None:
            if task.cancelled():
                fail_harness_start(
                    session_id,
                    HarnessClosingError("Copilot task start was cancelled"),
                    slot,
                )
            elif task.exception() is not None:
                fail_harness_start(session_id, task.exception(), slot)

        start.add_done_callback(_release_failed_start)
        await asyncio.shield(start)
    finally:
        if release_claim:
            try:
                await release_invocation_claim(invocation_id)
            except Exception:  # pylint: disable=broad-except
                logger.exception("failed to release invocation claim %s", invocation_id)

    if "text/event-stream" in request.headers.get("accept", ""):
        return StreamingResponse(
            _sse_from_stream(stream, invocation_id),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "Connection": "keep-alive"},
        )

    return JSONResponse(
        {
            "status": "started",
            "action": "start",
            "invocation_id": invocation_id,
            "session_id": session_id,
            "task_id": task_id,
            "input_id": input_id,
        },
        status_code=202,
    )

async def _replay_stream(invocation_id: str) -> EventStream | None:
    """Return the invocation's replay stream, reloading it after a restart.

    The registry only knows streams this process created, but the replay file
    outlives a restart. Reload it only for invocations this agent recorded. A
    running turn's recovered task appends to the same instance; a finished turn
    never emits again, so its replay is closed to end the reconnect.
    """
    try:
        return await streams.get(invocation_id)
    except EventStreamNotFoundError:
        pass
    status = await get_invocation_status(invocation_id)
    if status is None:
        return None
    try:
        stream = await streams.get_or_create(invocation_id)
        # "interrupted" is not terminal: a recovered owner may still append.
        finished = status.get("status") not in _ACTIVE_STATUSES
        if finished:
            await stream.close()
        # Raises once a reloaded replay's retention window has elapsed.
        cursor = await stream.last_cursor()
        if finished and cursor is None:
            # Every finished turn emitted at least one event, so an empty
            # replay expired or never existed here. Drop the placeholder this
            # lookup created instead of serving a misleading empty stream.
            await streams.delete(invocation_id)
            return None
    except EventStreamNotFoundError:
        return None
    except RuntimeError:
        # The replay file is locked by another writer or is unreadable.
        logger.warning("replay unavailable for invocation %s", invocation_id, exc_info=True)
        return None
    return stream


@app.get_invocation_handler
async def handle_get(request: Request) -> Response:
    """Stream (reconnectable) OR poll the per-invocation state."""
    invocation_id: str = request.state.invocation_id

    if "text/event-stream" in request.headers.get("accept", ""):
        raw = request.query_params.get("last_event_id", "") or request.headers.get(
            "last-event-id", ""
        )
        skip_after: int | None = (
            int(raw) if raw.isascii() and raw.isdigit() else None
        )
        stream = await _replay_stream(invocation_id)
        if stream is None:
            return JSONResponse(
                {
                    "status": "not_found",
                    "message": (
                        "No replay is available for this invocation id; poll it "
                        "without Accept: text/event-stream for its status."
                    ),
                },
                status_code=404,
            )
        return StreamingResponse(
            _sse_from_stream(stream, invocation_id, skip_after=skip_after),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "Connection": "keep-alive"},
        )

    status = await get_invocation_status(invocation_id)
    if status is None:
        return JSONResponse({"error": "Task not found"}, status_code=404)
    return JSONResponse(
        {
            "task_id": status.get("task_id"),
            "invocation_id": status.get("invocation_id"),
            "status": status.get("status"),
            "task_status": status.get("task_status"),
            "payload": status.get("payload"),
        }
    )


@app.cancel_invocation_handler
async def handle_cancel(request: Request) -> Response:
    """Abort the in-flight Copilot turn and wind the task down."""
    session_id = _session_id(request)
    if not session_id:
        return JSONResponse(
            {
                "status": "not_found",
                "message": "Provide ?agent_session_id=<id>.",
            }
        )
    try:
        session_id = validate_session_id(session_id)
    except ValueError as exc:
        return _invalid_session_response(exc)
    invocation_id: str = request.state.invocation_id
    invocation = await get_invocation_status(invocation_id)
    if invocation is None or invocation.get("status") not in _ACTIVE_STATUSES:
        return JSONResponse(
            {
                "status": "not_found",
                "message": "No active task for this invocation.",
            }
        )
    expected_task_id = _task_id(session_id)
    if invocation.get("task_id") != expected_task_id:
        return JSONResponse(
            {
                "status": "not_found",
                "message": "Invocation does not belong to the supplied session.",
            }
        )
    framework_input_id = invocation.get("framework_input_id")
    if not isinstance(framework_input_id, str) or not framework_input_id:
        return JSONResponse(
            {
                "status": "not_found",
                "message": (
                    "Invocation has no exact framework input identity and cannot "
                    "be cancelled safely."
                ),
            }
        )
    run = await copilot_agent.get_active_run(
        expected_task_id,
        framework_input_id,
    )
    if run is None:
        return JSONResponse(
            {
                "status": "not_found",
                "message": "No active task to cancel.",
            }
        )
    mark_client_cancel(session_id)
    await run.cancel()
    return JSONResponse(
        {"status": "cancelled", "message": "Task cancellation requested."}
    )


async def handle_elicit(request: Request) -> Response:
    """Answer a human-in-the-loop elicitation pause.

    Body: ``{"session_id","elicitation_id","action","content"?}`` where
    ``action`` is ``"accept" | "decline" | "cancel"``.
    """
    try:
        data = await request.json()
        session_id = validate_session_id(data["session_id"])
        if not hasattr(request.state, "session_id"):
            request.state.session_id = (
                app.config.session_id or request.query_params.get("agent_session_id")
            )
        caller_session_id = validate_session_id(request.state.session_id)
        elicitation_id = _validate_elicitation_id(data["elicitation_id"])
        action = str(data.get("action", "accept"))
        content = data.get("content")
    except ValueError as exc:
        return _invalid_session_response(exc)
    except (json.JSONDecodeError, KeyError, TypeError):
        return JSONResponse(
            {
                "error": "invalid_request",
                "message": (
                    'Body must include "session_id" and "elicitation_id" '
                    '(and usually "action"/"content").'
                ),
            },
            status_code=400,
        )
    if session_id != caller_session_id:
        return JSONResponse(
            {
                "error": "forbidden",
                "message": "session_id must match the caller's resolved session.",
            },
            status_code=403,
        )
    if action not in ("accept", "decline", "cancel"):
        return JSONResponse(
            {
                "error": "invalid_request",
                "message": "action must be accept, decline, or cancel.",
            },
            status_code=400,
        )
    if content is not None and not isinstance(content, dict):
        return JSONResponse(
            {
                "error": "invalid_request",
                "message": "content must be a JSON object when provided.",
            },
            status_code=400,
        )

    try:
        result = await submit_elicitation_decision(
            session_id, elicitation_id, action, content
        )
    except HarnessStartingError as exc:
        return _busy_response(exc)
    except SendInterruptedError as exc:
        return _interrupted_response(exc)
    except ValueError as exc:
        return JSONResponse(
            {"error": "invalid_request", "message": str(exc)}, status_code=409
        )
    if result is not None:
        return JSONResponse(result)
    return JSONResponse(
        {
            "status": "no_pending_elicitation",
            "message": "No active durable task is accepting this elicitation decision.",
        },
        status_code=409,
    )


app.add_route("/elicit", handle_elicit, methods=["POST"])


if __name__ == "__main__":
    if not CopilotHarness.has_backend():
        import sys

        sys.exit(
            "Error: Set GITHUB_TOKEN (Copilot model) or FOUNDRY_PROJECT_ENDPOINT + "
            "AZURE_AI_MODEL_DEPLOYMENT_NAME (BYOK Foundry model)."
        )
    app.run()
