"""A resilient task around a durable Copilot session. Recovery is at-least-once."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
import json
import logging
import os
from pathlib import Path
import time
from typing import Any

from azure.ai.agentserver.core import resolve_state_subdir
from azure.ai.agentserver.core.streaming import streams
from azure.ai.agentserver.core.tasks import TaskContext, multi_turn_task

try:
    from .copilot_session import CopilotHarness
    from .store import (
        ItemStore,
        SessionSnapshotStore,
        has_session_files,
        session_storage_key,
        validate_session_id,
    )
except ImportError:  # allows running main.py from inside this directory
    from copilot_session import CopilotHarness
    from store import (
        ItemStore,
        SessionSnapshotStore,
        has_session_files,
        session_storage_key,
        validate_session_id,
    )

logger = logging.getLogger(__name__)

_CONFIG_ROOT = resolve_state_subdir("copilot-sessions")
_SNAPSHOT_STORE = SessionSnapshotStore(resolve_state_subdir("copilot-snapshots"))
_CONTROL_STORE = ItemStore("copilot-controls", resolve_state_subdir("copilot-controls"))
_INVOCATION_STORE = ItemStore("copilot-invocations", resolve_state_subdir("copilot-invocations"))
_LIVE: dict[str, CopilotHarness] = {}
# Sessions whose new turn was requested here: (invocation id, reserved at).
_STARTING: dict[str, tuple[str, float]] = {}
# Covers the gap until the turn appears in _LIVE; also frees a session whose
# start() returned without running that input's handler here.
_START_RESERVATION_SECONDS = 60.0
# Serializes this process's read-modify-write of pending questions.
_CONTROL_LOCK = asyncio.Lock()
_SIMULATE_CRASH_AFTER_EVENTS = int(os.environ.get("SIMULATE_CRASH_AFTER_EVENTS", "-1"))

EmitFn = Callable[[dict[str, Any]], Awaitable[None]]


def _config_dir_for(session_id: str) -> Path:
    return _CONFIG_ROOT / session_storage_key(session_id)


def live_harness(session_id: str) -> CopilotHarness | None:
    return _LIVE.get(session_id)


def reserve_turn(session_id: str, invocation_id: str) -> bool:
    """Let one request start a session's turn; the turn releases it on exit.

    A second ``start()`` would be framework steering, which cancels the
    running turn instead of queueing the prompt in Copilot.
    """
    now = time.monotonic()
    held = _STARTING.get(session_id)
    if session_id in _LIVE or (held and now - held[1] < _START_RESERVATION_SECONDS):
        return False
    _STARTING[session_id] = (invocation_id, now)
    return True


def release_turn(session_id: str, invocation_id: str) -> None:
    held = _STARTING.get(session_id)
    if held and held[0] == invocation_id:
        del _STARTING[session_id]


async def get_invocation_status(invocation_id: str) -> dict[str, Any] | None:
    return await _INVOCATION_STORE.get(invocation_id)


def _decision_message(question: dict[str, Any]) -> str:
    return f"[human elicitation response] {json.dumps(question)}"


async def submit_elicitation_decision(
    session_id: str, elicitation_id: str, decision: dict[str, Any]
) -> tuple[CopilotHarness | None, str | None, dict[str, Any] | None]:
    """Answer a pending question.

    A live question is answered directly; otherwise the answer becomes the
    prompt of a new turn, so crash recovery sends it again.
    """
    harness = live_harness(session_id)
    if harness is not None and (not harness.accepting or harness.session is None):
        raise RuntimeError("Copilot is starting or closing; retry shortly.")
    async with _CONTROL_LOCK:
        key = session_storage_key(session_id)
        state = await _CONTROL_STORE.get(key) or {}
        question = state.get("questions", {}).pop(elicitation_id, None)
        if question is None:
            raise ValueError("No pending question with that elicitation_id.")
        message = _decision_message({**question, "decision": decision})
        if harness is not None and not harness.answer_elicitation(elicitation_id, decision):
            # The question came from an earlier process; tell the live session.
            await harness.send(message, mode="immediate")
        await _CONTROL_STORE.put(key, state)
    if harness is not None:
        return harness, None, None
    return None, message, question


async def restore_question(session_id: str, elicitation_id: str, question: dict) -> None:
    """Put back a question whose answer could not start a turn."""
    async with _CONTROL_LOCK:
        key = session_storage_key(session_id)
        state = await _CONTROL_STORE.get(key) or {}
        state.setdefault("questions", {})[elicitation_id] = question
        await _CONTROL_STORE.put(key, state)


async def _run_turn(
    ctx: TaskContext[dict], harness: CopilotHarness, config_dir: Path, emit: EmitFn
) -> None:
    """Restore, create/resume, then send and stream until Copilot is idle."""
    session_id = ctx.input["session_id"]
    await _SNAPSHOT_STORE.restore(session_id, config_dir)
    await harness.start(session_id, config_dir, resume=has_session_files(config_dir))
    await harness.send(ctx.input["prompt"])
    async for event in harness.events():
        await emit({"kind": "copilot_event", **event.to_dict()})


@multi_turn_task(name="copilot_agent", steerable=True)
async def copilot_agent(ctx: TaskContext[dict]) -> None:
    """Keep one Copilot turn alive independently of its HTTP caller."""
    try:
        return await _copilot_turn(ctx)
    finally:
        release_turn(ctx.input["session_id"], ctx.input["invocation_id"])


async def _copilot_turn(ctx: TaskContext[dict]) -> None:
    session_id = validate_session_id(ctx.input["session_id"])
    inv_id = ctx.input["invocation_id"]
    config_dir = _config_dir_for(session_id)
    stream = await streams.get_or_create(inv_id)
    previous = await get_invocation_status(inv_id)
    if previous and previous["status"] in ("completed", "cancelled", "failed"):
        await stream.close()
        if previous["status"] == "failed":
            raise RuntimeError(previous.get("error", "The prior turn failed."))
        return

    seq = await stream.last_cursor() or 0
    recovered = ctx.entry_mode == "recovered"
    if recovered:
        seq = max(seq, ctx.recovery_count * 1_000_000_000)
    emitted = 0
    emit_lock = asyncio.Lock()

    async def emit(payload: dict[str, Any]) -> None:
        nonlocal seq, emitted
        async with emit_lock:
            seq += 1
            await stream.emit({**payload, "sequence_number": seq})
            if payload.get("kind") == "copilot_event":
                emitted += 1
            if (
                not recovered
                and payload.get("kind") == "copilot_event"
                and 0 <= _SIMULATE_CRASH_AFTER_EVENTS <= emitted
            ):
                logger.warning("Simulating a crash after %d events", emitted)
                os._exit(1)

    async def on_question(question: dict[str, Any]) -> None:
        async with _CONTROL_LOCK:
            key = session_storage_key(session_id)
            state = await _CONTROL_STORE.get(key) or {}
            state.setdefault("questions", {})[question["elicitation_id"]] = question
            await _CONTROL_STORE.put(key, state)
            await emit({"type": "elicitation_request", **question})

    harness = CopilotHarness(inv_id, ctx.task_id, on_question)
    _LIVE[session_id] = harness
    record = {
        "invocation_id": inv_id,
        "task_id": ctx.task_id,
        "framework_input_id": str(ctx.input_id),
        "status": "running",
    }
    work: asyncio.Task | None = None
    stops: list[asyncio.Task] = []
    closed = False
    started = False

    async def close_and_snapshot(*, abort: bool) -> None:
        nonlocal closed, started
        harness.accepting = False
        # Files can only be newer than the durable snapshot once Copilot started.
        started = started or harness.session is not None
        try:
            if abort:
                await harness.abort()
        finally:
            await harness.close()
        closed = True
        if started and has_session_files(config_dir):
            await _SNAPSHOT_STORE.save(session_id, config_dir)

    try:
        await _INVOCATION_STORE.put(inv_id, record)
        await emit(
            {
                "type": "recovered" if recovered else "turn_start",
                "invocation_id": inv_id,
                "session_id": session_id,
            }
        )
        work = asyncio.create_task(_run_turn(ctx, harness, config_dir, emit))
        stops = [asyncio.create_task(signal.wait()) for signal in (ctx.cancel, ctx.shutdown)]
        await asyncio.wait([work, *stops], return_when=asyncio.FIRST_COMPLETED)
        # A turn that already reached idle completes, even if a stop arrives now.
        stopping = not work.done()
        if stopping:
            harness.accepting = False
            work.cancel()
            await asyncio.gather(work, return_exceptions=True)
        else:
            await work
        await close_and_snapshot(abort=stopping)
        if stopping and ctx.shutdown.is_set():
            return await ctx.exit_for_recovery()
        if ctx.timeout_exceeded:
            raise TimeoutError("The Copilot turn exceeded its time limit.")
        record["status"] = "cancelled" if stopping else "completed"
        await _INVOCATION_STORE.put(inv_id, record)
        if not stopping:
            logger.info("resilient-copilot: turn completed and checkpointed")
        await emit({"type": "cancelled" if stopping else "turn_complete"})
        await stream.close()
    except Exception as exc:
        logger.exception("resilient-copilot: turn failed")
        if not closed:
            try:
                await close_and_snapshot(abort=True)
            except Exception:
                logger.exception("Could not close and checkpoint Copilot")
        record.update(status="failed", error=str(exc))
        await _INVOCATION_STORE.put(inv_id, record)
        await emit({"type": "turn_failed", "error": str(exc)})
        await stream.close()
        raise
    finally:
        for task in ([work] if work is not None else []) + stops:
            if not task.done():
                task.cancel()
        await asyncio.gather(
            *([work] if work is not None else []), *stops, return_exceptions=True
        )
        if not closed:
            await harness.close()
        if _LIVE.get(session_id) is harness:
            del _LIVE[session_id]
