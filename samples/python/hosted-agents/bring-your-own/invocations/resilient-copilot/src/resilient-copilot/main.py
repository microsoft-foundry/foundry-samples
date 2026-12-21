"""Invocations HTTP host: start, steer/queue, answer, reconnect, poll, cancel."""

from __future__ import annotations

from collections.abc import AsyncIterator
import json
import logging
from typing import Any

from dotenv import load_dotenv
from starlette.requests import Request
from starlette.responses import JSONResponse, Response, StreamingResponse

from azure.ai.agentserver.core.streaming import (
    EventStream,
    EventStreamNotFoundError,
    streams,
)
from azure.ai.agentserver.core.tasks import set_resilient_tasks_enabled
from azure.ai.agentserver.invocations import InvocationAgentServerHost

load_dotenv()

try:
    from .agent import (
        _INVOCATION_STORE,
        copilot_agent,
        get_invocation_status,
        live_harness,
        release_turn,
        reserve_turn,
        restore_question,
        submit_elicitation_decision,
    )
    from .copilot_session import CopilotHarness
    from .store import validate_session_id
except ImportError:  # allows running main.py from inside this directory
    from agent import (
        _INVOCATION_STORE,
        copilot_agent,
        get_invocation_status,
        live_harness,
        release_turn,
        reserve_turn,
        restore_question,
        submit_elicitation_decision,
    )
    from copilot_session import CopilotHarness
    from store import validate_session_id

logger = logging.getLogger(__name__)

streams.use_file_backed_replay(
    cursor_fn=lambda event: event["sequence_number"],
    ttl_seconds=25 * 60 * 60,
)
set_resilient_tasks_enabled(True)
app = InvocationAgentServerHost()


def _session_id(request: Request) -> str:
    # Hosted requests use the platform session; local requests use the query.
    return validate_session_id(
        getattr(request.state, "session_id", None)
        or request.query_params.get("agent_session_id", "")
    )


def _ack(session_id: str, invocation_id: str, task_id: str, action: str) -> JSONResponse:
    return JSONResponse(
        {
            "status": "started" if action == "start" else "running",
            "action": action,
            "session_id": session_id,
            "invocation_id": invocation_id,
            "task_id": task_id,
        },
        status_code=202,
    )


async def _sse_from_stream(
    stream: EventStream, invocation_id: str, *, skip_after: int | None = None
) -> AsyncIterator[bytes]:
    try:
        async for event in stream.subscribe(after=skip_after):
            yield f"id: {event['sequence_number']}\ndata: {json.dumps(event)}\n\n".encode()
        yield f"event: done\ndata: {json.dumps({'invocation_id': invocation_id})}\n\n".encode()
    except EventStreamNotFoundError:
        yield b'event: unavailable\ndata: {"error": "Replay expired"}\n\n'


def _stream_response(
    stream: EventStream, invocation_id: str, skip_after: int | None = None
) -> StreamingResponse:
    return StreamingResponse(
        _sse_from_stream(stream, invocation_id, skip_after=skip_after),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "Connection": "keep-alive"},
    )


@app.invoke_handler
async def handle_invoke(request: Request) -> Response:
    """Use the same route and session resolution for prompts and human answers."""
    try:
        body = await request.json()
        session_id = _session_id(request)
        data = body if isinstance(body, dict) else {}
        if "session_id" in data and data["session_id"] != session_id:
            raise ValueError("Body session_id must match the request's session.")
        mode = data.get("mode", "enqueue")
        if mode not in ("immediate", "enqueue"):
            raise ValueError('mode must be "immediate" or "enqueue".')
        answering = "elicitation_id" in data
        if answering:
            eid = data["elicitation_id"]
            if not isinstance(eid, str) or not eid:
                raise ValueError("Provide a non-empty elicitation_id.")
            if data.get("action") not in ("accept", "decline", "cancel"):
                raise ValueError("action must be accept, decline, or cancel.")
            decision: dict[str, Any] = {"action": data["action"]}
            if "content" in data:
                if not isinstance(data["content"], dict):
                    raise ValueError("content must be a JSON object.")
                decision["content"] = data["content"]
            prompt = ""
        else:
            prompt = body if isinstance(body, str) else data.get("input")
            if not isinstance(prompt, str) or not prompt.strip():
                raise ValueError('Send a non-empty JSON string or {"input": "..."}.')
            prompt = prompt.strip()
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)

    invocation_id = request.state.invocation_id
    if await get_invocation_status(invocation_id) is not None:
        return JSONResponse(
            {"error": "This invocation id was already used; send a new one."},
            status_code=409,
        )
    if not CopilotHarness.has_backend():
        return JSONResponse(
            {"error": "Configure a Foundry model or GITHUB_TOKEN."}, status_code=503
        )
    try:
        if answering:
            harness, answer_prompt, question = await submit_elicitation_decision(
                session_id, eid, decision
            )
            prompt = answer_prompt or prompt
        else:
            harness = live_harness(session_id)
            if harness is not None:
                await harness.send(prompt, mode=mode)
        if harness is not None:
            action = "answer" if answering else "steer" if mode == "immediate" else "queue"
            return _ack(session_id, harness.invocation_id, harness.task_id, action)
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)
    except RuntimeError as exc:
        return JSONResponse({"error": str(exc)}, status_code=409)

    if not reserve_turn(session_id, invocation_id):
        # Another request is already starting this session's turn.
        if answering and question is not None:
            await restore_question(session_id, eid, question)
        return JSONResponse(
            {"error": "Copilot is starting or closing; retry shortly."}, status_code=409
        )
    task_id = f"copilot-{session_id}"
    stream = None
    try:
        stream = await streams.get_or_create(invocation_id)
        await _INVOCATION_STORE.put(
            invocation_id,
            {"invocation_id": invocation_id, "task_id": task_id, "status": "running"},
        )
        await copilot_agent.start(
            task_id=task_id,
            input={
                "prompt": prompt,
                "session_id": session_id,
                "invocation_id": invocation_id,
            },
        )
    except Exception:
        logger.exception("Could not start Copilot task")
        release_turn(session_id, invocation_id)
        if answering and question is not None:
            await restore_question(session_id, eid, question)
        if stream is not None:
            await stream.close()
        await _INVOCATION_STORE.put(
            invocation_id,
            {"invocation_id": invocation_id, "task_id": task_id, "status": "failed"},
        )
        return JSONResponse({"error": "Could not start Copilot task."}, status_code=503)
    if "text/event-stream" in request.headers.get("accept", ""):
        return _stream_response(stream, invocation_id)
    return _ack(session_id, invocation_id, task_id, "start")


async def _replay_stream(invocation_id: str, running: bool) -> EventStream | None:
    """Open an invocation's local replay; a finished turn's replay is closed."""
    try:
        stream = await streams.get_or_create(invocation_id)
        if not running:
            await stream.close()
        return stream if await stream.last_cursor() is not None else None
    except (EventStreamNotFoundError, RuntimeError):
        return None


@app.get_invocation_handler
async def handle_get(request: Request) -> Response:
    """Replay then tail with SSE, or return the invocation's own JSON status."""
    try:
        session_id = _session_id(request)
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)
    invocation_id = request.state.invocation_id
    status = await get_invocation_status(invocation_id)
    if status is not None and status["task_id"] != f"copilot-{session_id}":
        # Never serve another session's turn.
        status = None
    if status is None:
        return JSONResponse({"error": "Invocation not found."}, status_code=404)
    if "text/event-stream" in request.headers.get("accept", ""):
        raw = request.query_params.get("last_event_id") or request.headers.get("last-event-id")
        try:
            cursor = int(raw) if raw is not None else None
            if cursor is not None and cursor < 0:
                raise ValueError
        except ValueError:
            return JSONResponse(
                {"error": "last_event_id must be a non-negative integer."}, status_code=400
            )
        live = live_harness(session_id)
        # The local turn closes its own stream after its terminal frame, which
        # it emits after publishing terminal status.
        running = status["status"] == "running" or (
            live is not None and live.invocation_id == invocation_id
        )
        stream = await _replay_stream(invocation_id, running)
        if stream is None:
            return JSONResponse(
                {"error": "No replay on this replica; poll for status."}, status_code=404
            )
        return _stream_response(stream, invocation_id, cursor)

    return JSONResponse(
        {key: value for key, value in status.items() if key != "framework_input_id"}
    )


@app.cancel_invocation_handler
async def handle_cancel(request: Request) -> Response:
    """Cancel only the framework input that owns this invocation."""
    try:
        session_id = _session_id(request)
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)
    invocation = await get_invocation_status(request.state.invocation_id)
    task_id = f"copilot-{session_id}"
    if (
        invocation is None
        or invocation["status"] != "running"
        or invocation["task_id"] != task_id
        or not invocation.get("framework_input_id")
    ):
        return JSONResponse({"error": "No matching active run."}, status_code=404)
    run = await copilot_agent.get_active_run(task_id, invocation["framework_input_id"])
    if run is None:
        return JSONResponse({"error": "No matching active run."}, status_code=404)
    await run.cancel()
    return JSONResponse({"status": "cancelled", "message": "Cancellation requested."})


if __name__ == "__main__":
    app.run()
