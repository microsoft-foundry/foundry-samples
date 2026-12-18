"""Resilient task supervisor for one durable GitHub Copilot session."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable
from dataclasses import dataclass
import json
import logging
import os
from pathlib import Path
import shutil
import tempfile
from typing import Any

from azure.ai.agentserver.core import resolve_state_subdir
from azure.ai.agentserver.core.storage import (
    FoundryStateStore,
    FoundryStorageConflictError,
    FoundryStorageNotFoundError,
    FoundryStoragePreconditionError,
)
from azure.ai.agentserver.core.streaming import (
    EventStreamClosedError,
    EventStreamNotFoundError,
    streams,
)
from azure.ai.agentserver.core.tasks import TaskContext, multi_turn_task

try:
    from .copilot_session import (
        CopilotHarness,
        ElicitationDecisionRequest,
        ElicitationRequest,
        HarnessClosingError,
        NativeInputRequest,
        SendInterruptedError,
        TodoCheckpointDetectionFailure,
        TodoCheckpointRequest,
    )
    from .store import (
        InvocationIdConflictError,
        InvocationStatusStore,
        SessionSnapshotStore,
        SnapshotOwnershipError,
        landed_etag,
        legacy_name_is_ambiguous,
        new_write_id,
        session_storage_key,
        validate_session_id,
    )
except ImportError:  # allow `python main.py` from inside this directory
    from copilot_session import (
        CopilotHarness,
        ElicitationDecisionRequest,
        ElicitationRequest,
        HarnessClosingError,
        NativeInputRequest,
        SendInterruptedError,
        TodoCheckpointDetectionFailure,
        TodoCheckpointRequest,
    )
    from store import (
        InvocationIdConflictError,
        InvocationStatusStore,
        SessionSnapshotStore,
        SnapshotOwnershipError,
        landed_etag,
        legacy_name_is_ambiguous,
        new_write_id,
        session_storage_key,
        validate_session_id,
    )

logger = logging.getLogger(__name__)

_SNAPSHOT_STORE = SessionSnapshotStore(resolve_state_subdir("copilot-snapshots"))
_INVOCATION_STORE = InvocationStatusStore(resolve_state_subdir("copilot-invocations"))
_CONFIG_ROOT = resolve_state_subdir("copilot-sessions")
_SIMULATE_CRASH_AFTER_EVENTS = int(os.environ.get("SIMULATE_CRASH_AFTER_EVENTS", "-1"))
_MAX_INPUT_JOURNAL_ENTRIES = 32
_MAX_INPUT_JOURNAL_BYTES = 512 * 1024
# Starts that found the journal full (or behind older such starts) wait here,
# in arrival order, until a running turn has room. The SDK queues at most 9
# steering starts, and these bounds keep the state well inside one item.
_MAX_DEFERRED_STARTS = 16
_MAX_DEFERRED_START_BYTES = 256 * 1024
_READY_TIMEOUT_SECONDS = 15
# A recovered lifetime numbers its events from at least recovery_count * stride,
# so neither a replacement replica that lost the local replay file nor one still
# holding an older lifetime's replay reuses a cursor a client already saw.
_STREAM_GENERATION_STRIDE = 1_000_000_000


async def _stream_cursor(stream: Any, ctx: TaskContext[dict]) -> int:
    """Return where this lifetime continues the invocation's cursor sequence.

    A recovered lifetime never continues below its generation's range, even
    when this replica still holds a replay from an earlier lifetime: recovery
    can move A -> B -> A, and B's events already used higher cursors.
    """
    cursor = await stream.last_cursor() or 0
    if ctx.entry_mode == "recovered":
        return max(cursor, ctx.recovery_count * _STREAM_GENERATION_STRIDE)
    return cursor


def session_state_store_name(session_id: str) -> str:
    """Return a bounded store name for this session's durable control state."""
    return f"copilot-state-{session_storage_key(session_id)}"


def _legacy_session_state_store_name(session_id: str) -> str:
    """Find pre-hash control records stored under the raw session ID."""
    return f"copilot-state-{validate_session_id(session_id)}"


def _config_dir_for(session_id: str) -> Path:
    """Return a confined per-session Copilot configuration directory."""
    return _CONFIG_ROOT / session_storage_key(session_id)


def _migrate_legacy_config_dir(session_id: str, target: Path) -> bool:
    """Copy a validated pre-hash config directory into the confined hash path."""
    validate_session_id(session_id)
    root = _CONFIG_ROOT.resolve()
    legacy = (_CONFIG_ROOT / session_id).resolve()
    if not legacy.is_relative_to(root) or not (legacy / "session-store.db").is_file():
        return False
    if legacy_name_is_ambiguous(session_id) and not (
        legacy / "session-state" / session_id
    ).is_dir():
        # This name is another session's current directory, not our legacy one.
        return False
    for item in legacy.rglob("*"):
        if item.is_symlink():
            raise ValueError("Legacy Copilot session directory contains a symlink")

    _CONFIG_ROOT.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(
        dir=_CONFIG_ROOT, prefix=f"{session_storage_key(session_id)}-migrate-"
    ) as staging_root:
        staged = Path(staging_root) / "config"
        shutil.copytree(legacy, staged)
        if not (staged / "session-store.db").is_file():
            raise FileNotFoundError("Migrated legacy session has no session-store.db")
        if target.exists():
            shutil.rmtree(target)
        staged.replace(target)
    return True


def _elicitations(state: dict[str, Any]) -> dict[str, dict[str, Any]]:
    markers = state.get("elicitations")
    if markers is None:
        markers = {}
        legacy = state.get("pending_elicitation")
        if isinstance(legacy, dict) and legacy.get("elicitation_id"):
            markers[str(legacy["elicitation_id"])] = dict(legacy)
        state["elicitations"] = markers
    if not isinstance(markers, dict) or not all(
        isinstance(key, str) and isinstance(value, dict)
        for key, value in markers.items()
    ):
        raise ValueError("Durable elicitation state is corrupt")
    return markers


def _sync_pending_elicitation(state: dict[str, Any]) -> None:
    markers = _elicitations(state)
    latest_id = next(reversed(markers), None)
    state["pending_elicitation"] = markers.get(latest_id) if latest_id else None


def _confirm_submitted_elicitations(state: dict[str, Any]) -> None:
    markers = _elicitations(state)
    for elicitation_id in [
        key for key, marker in markers.items() if marker.get("delivery") == "submitted"
    ]:
        del markers[elicitation_id]
    _sync_pending_elicitation(state)


# Invocation status -> terminal stream frame for an already-finished turn.
_TERMINAL_FRAMES = {
    "completed": "turn_complete",
    "cancelled": "cancelled",
    "superseded": "superseded",
}


def _finalize_controls(
    state: dict[str, Any],
    status: str,
    *,
    invocation_id: str,
    started: bool = False,
) -> None:
    """Idempotently retire the controls a terminal turn has consumed."""
    if status == "superseded" and not started:
        # A steering short-circuit skipped this turn before it delivered
        # anything; the next turn re-drives every unfinished control.
        return
    if status == "cancelled":
        # Retire what this invocation accepted and anything already delivered.
        # Undelivered controls another invocation accepted stay promised to
        # the session's next turn.
        def inherited(owner: Any, delivery: Any) -> bool:
            return delivery == "accepted" and owner not in (None, invocation_id)

        state["input_journal"] = [
            record
            for record in _input_journal(state)
            if inherited(record.get("invocation_id"), record.get("status"))
        ]
        state["deferred_starts"] = [
            record
            for record in _deferred_starts(state)
            if record.get("invocation_id") not in (None, invocation_id)
        ]
        markers = _elicitations(state)
        for elicitation_id in [
            key
            for key, marker in markers.items()
            if not inherited(marker.get("decision_invocation_id"), marker.get("delivery"))
        ]:
            del markers[elicitation_id]
        _sync_pending_elicitation(state)
        return
    # Completed, or superseded after it started: what it delivered is consumed
    # (an aborted delivery is not replayed); undelivered controls stay.
    journal = _input_journal(state)
    for record in journal:
        if record.get("status") == "delivered":
            record["status"] = "covered"
    state["input_journal"] = [
        record for record in journal if record.get("status") != "covered"
    ]
    _confirm_submitted_elicitations(state)


async def _get_legacy_state_item(session_id: str) -> Any:
    if legacy_name_is_ambiguous(session_id):
        # The raw-id name is another session's current store, and legacy
        # control records carry no owner to validate, so there is none to read.
        return None
    legacy_state_store = FoundryStateStore(_legacy_session_state_store_name(session_id))
    try:
        try:
            return await legacy_state_store.get_item("state")
        except FoundryStorageNotFoundError:
            return None
    finally:
        await legacy_state_store.aclose()


@dataclass
class _HarnessSlot:
    ready: asyncio.Future[CopilotHarness]
    closing: bool = False
    # Set by the one HTTP request that starts this slot's framework turn.
    start_owned: bool = False


_HARNESS_SLOTS: dict[str, _HarnessSlot] = {}
_CLIENT_CANCEL_REQUESTED: set[str] = set()


class HarnessStartingError(RuntimeError):
    """The live Copilot harness is still starting; the caller should retry."""


class InputRejectedError(ValueError):
    """The task consumer refused a native input before sending it to Copilot."""


class ControlInterruptedError(SendInterruptedError):
    """A stop interrupted delivery of a claimed input or decision.

    ``receipt`` identifies the control and its owning turn, whose status tells
    the client whether the kept control will still be delivered.
    """

    def __init__(self, message: str, receipt: dict[str, Any]) -> None:
        super().__init__(message)
        self.receipt = receipt


def _journal_has_room(journal: list[dict[str, Any]], record: dict[str, Any]) -> bool:
    """Whether *record* fits the journal's entry and byte bounds."""
    unfinished = [entry for entry in journal if entry.get("status") != "covered"]
    if len(unfinished) >= _MAX_INPUT_JOURNAL_ENTRIES:
        return False
    size = len(json.dumps([*journal, record], separators=(",", ":")).encode("utf-8"))
    return size <= _MAX_INPUT_JOURNAL_BYTES


def _deferred_starts(state: dict[str, Any]) -> list[dict[str, Any]]:
    waiting = state.setdefault("deferred_starts", [])
    if not isinstance(waiting, list) or not all(
        isinstance(record, dict) for record in waiting
    ):
        raise ValueError("Durable deferred-start state is corrupt")
    return waiting


def _deferred_has_room(waiting: list[dict[str, Any]], record: dict[str, Any]) -> bool:
    if len(waiting) >= _MAX_DEFERRED_STARTS:
        return False
    size = len(json.dumps([*waiting, record], separators=(",", ":")).encode("utf-8"))
    return size <= _MAX_DEFERRED_START_BYTES


def _admit_deferred_starts(state: dict[str, Any]) -> list[dict[str, Any]]:
    """Move deferred starts, oldest first, into the journal while it has room."""
    waiting = _deferred_starts(state)
    journal = _input_journal(state)
    admitted = []
    while waiting and _journal_has_room(journal, {**waiting[0], "status": "accepted"}):
        record = {**waiting.pop(0), "status": "accepted"}
        journal.append(record)
        admitted.append(record)
    return admitted


class _StartupStateConflict(Exception):
    """Another execution wrote the session state during this turn's startup."""


# Startup re-reads after this many conflicting writes before standing down.
_STARTUP_STATE_ATTEMPTS = 5


class _LeaseLostError(SendInterruptedError):
    """A durable write was refused because the task's lease was lost.

    It subclasses :class:`SendInterruptedError` so that a control already sent
    to Copilot reports an unknown delivery: its accepted record is durable, and
    the task's new owner re-drives it.
    """


async def get_invocation_status(invocation_id: str) -> dict[str, Any] | None:
    """Return one invocation's durable polling record."""
    return await _INVOCATION_STORE.get(invocation_id)


async def claim_invocation(invocation_id: str, owner: dict[str, Any]) -> None:
    """Atomically reserve an invocation id for one request.

    :raises InvocationIdConflictError: Another request already holds it.
    """
    await _INVOCATION_STORE.claim(invocation_id, owner)


async def release_invocation_claim(invocation_id: str) -> None:
    """Free a claim whose request neither delivered an input nor started a turn."""
    await _INVOCATION_STORE.release_claim(invocation_id)


def _slot_usable(slot: _HarnessSlot) -> bool:
    """A slot is usable until it closes or its startup has failed."""
    if slot.closing:
        return False
    ready = slot.ready
    return not ready.done() or (not ready.cancelled() and ready.exception() is None)


def reserve_harness(session_id: str) -> _HarnessSlot:
    """Reserve startup routing before ``task.start()`` returns to the caller."""
    validate_session_id(session_id)
    current = _HARNESS_SLOTS.get(session_id)
    if current is not None and _slot_usable(current):
        return current
    slot = _HarnessSlot(asyncio.get_running_loop().create_future())
    _HARNESS_SLOTS[session_id] = slot
    return slot


def claim_harness_start(session_id: str) -> _HarnessSlot | None:
    """Claim the session's next framework start, or return ``None``.

    Concurrent follow-ups that find no usable harness share one replacement
    reservation. Only its first claimant may call ``task.start()``; the others
    must wait for that slot's readiness and deliver natively, so retries with
    the same ``input_id`` deduplicate instead of becoming separate turns.
    """
    slot = reserve_harness(session_id)
    if slot.start_owned:
        return None
    slot.start_owned = True
    return slot


def fail_harness_start(
    session_id: str,
    exc: BaseException,
    expected_slot: _HarnessSlot | None = None,
) -> None:
    """Unblock rapid follow-ups when starting the durable task failed."""
    slot = _HARNESS_SLOTS.get(session_id)
    if slot is None or (expected_slot is not None and slot is not expected_slot):
        return
    slot.closing = True
    if not slot.ready.done():
        # Waiters must not re-raise the owner's cancellation as their own.
        if not isinstance(exc, Exception):
            exc = HarnessClosingError("Copilot harness start was interrupted")
        slot.ready.set_exception(exc)
        slot.ready.exception()
    _HARNESS_SLOTS.pop(session_id, None)


async def _ready_harness(session_id: str) -> CopilotHarness | None:
    slot = _HARNESS_SLOTS.get(session_id)
    if slot is None or not _slot_usable(slot):
        return None
    try:
        harness = await asyncio.wait_for(
            asyncio.shield(slot.ready), _READY_TIMEOUT_SECONDS
        )
    except TimeoutError:
        if slot.ready.done() or slot.closing:
            return None
        # Startup or snapshot restore is still running. Starting another
        # framework input here would bypass Copilot's native controls.
        raise HarnessStartingError(
            "The Copilot session is still starting; retry shortly."
        ) from None
    except Exception:  # pylint: disable=broad-except
        # Startup failed or the harness closed first; the caller may claim a
        # replacement start instead of surfacing another turn's failure.
        return None
    if slot.closing:
        return None
    return harness


async def submit_native_input(
    session_id: str, input_id: str, prompt: str, mode: str
) -> dict[str, Any] | None:
    """Route a follow-up through the active task consumer, if one is usable."""
    validate_session_id(session_id)
    harness = await _ready_harness(session_id)
    if harness is None:
        return None
    try:
        return await harness.queue_input(input_id, prompt, mode)
    except HarnessClosingError:
        return None


async def submit_elicitation_decision(
    session_id: str,
    elicitation_id: str,
    action: str,
    content: dict | None,
) -> dict[str, Any] | None:
    """Route an HITL answer through the active task's durable control queue."""
    validate_session_id(session_id)
    harness = await _ready_harness(session_id)
    if harness is None:
        return None
    try:
        return await harness.queue_elicitation_decision(elicitation_id, action, content)
    except HarnessClosingError:
        return None


def mark_client_cancel(session_id: str) -> None:
    """Record an explicit HTTP cancellation independently of framework flags."""
    validate_session_id(session_id)
    _CLIENT_CANCEL_REQUESTED.add(session_id)


def _consume_client_cancel(session_id: str) -> bool:
    if session_id in _CLIENT_CANCEL_REQUESTED:
        _CLIENT_CANCEL_REQUESTED.remove(session_id)
        return True
    return False


def _event_payload(event: Any) -> dict:
    """Render a Copilot SessionEvent as a stream payload."""
    try:
        body = event.to_dict()
    except Exception:  # pylint: disable=broad-except
        body = {"type": str(getattr(event, "type", "unknown"))}
    return {"kind": "copilot_event", **body}


def _input_journal(state: dict[str, Any]) -> list[dict[str, Any]]:
    journal = state.setdefault("input_journal", [])
    if not isinstance(journal, list):
        raise ValueError("Durable input journal is corrupt")
    return journal


def _decision_message(elicitation_id: str, action: str, content: dict | None) -> str:
    payload: dict[str, Any] = {
        "elicitation_id": elicitation_id,
        "action": action,
    }
    if content is not None:
        payload["content"] = content
    return f"[human elicitation response] {json.dumps(payload, sort_keys=True)}"


def _same_elicitation_decision(
    existing: dict[str, Any], requested: dict[str, Any]
) -> bool:
    """Compare decisions using canonical JSON so bools remain distinct from numbers."""
    return json.dumps(
        existing,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    ) == json.dumps(
        requested,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    )


@multi_turn_task(name="copilot_agent", steerable=True)
async def copilot_agent(ctx: TaskContext[dict]) -> None:
    """Supervise one Copilot turn and durably serialize native controls."""
    session_id = validate_session_id(str(ctx.input["session_id"]))
    inv_id: str = ctx.input["invocation_id"]
    prompt: str = ctx.input["prompt"]
    recovered = ctx.entry_mode == "recovered"
    # A cancel already set on entry is the framework's steering short-circuit:
    # it pre-sets ctx.cancel when newer starts are queued behind this one,
    # including on a recovered entry. A lease loss can only cancel a running
    # handler, and a watchdog timeout is reported by its own flag.
    short_circuited = ctx.cancel.is_set() and not ctx.timeout_exceeded
    task_id = f"copilot-{session_id}"
    framework_input_id = str(ctx.input_id)
    config_dir = _config_dir_for(session_id)
    slot = reserve_harness(session_id)
    # A running handler owns this slot: requests must wait for its readiness
    # and deliver natively, never start (and thereby cancel) this turn.
    slot.start_owned = True
    harness = CopilotHarness()
    stream = None
    state_store = None
    watcher: asyncio.Task[None] | None = None
    seq = 0
    prior_failed = False
    prior_error = None
    foreign_invocation = False
    client_cancelled = False
    cancel_cause_lost: bool | None = None
    # Set when a conditional write shows another execution wrote this
    # session's state or snapshot: this one no longer owns it.
    fenced = asyncio.Event()
    state_store: Any = None
    state: dict[str, Any] = {}
    state_etag: str | None = None

    def lose_ownership() -> None:
        nonlocal cancel_cause_lost
        cancel_cause_lost = True
        fenced.set()

    async def record_lease_loss() -> None:
        """Tell clients this execution stopped; never write for a non-owner.

        The invocation is marked ``interrupted`` only while it still says
        ``running`` (compare-and-swap), so a new owner's finished status is
        never overwritten and its own later writes replace this one. Both
        steps are best-effort: lease loss often comes with storage trouble.
        """
        nonlocal stream, seq
        logger.warning(
            "resilient-copilot: turn lost its task lease (invocation=%s)", inv_id
        )
        try:
            await _INVOCATION_STORE.put_if_status(
                inv_id,
                "running",
                task_id=task_id,
                framework_input_id=framework_input_id,
                status="interrupted",
                task_status="in_progress",
            )
            if stream is None:
                stream = await streams.get_or_create(inv_id)
                seq = await _stream_cursor(stream, ctx)
            seq += 1
            await stream.emit({"sequence_number": seq, "type": "interrupted"})
        except Exception:  # pylint: disable=broad-except
            logger.warning(
                "resilient-copilot: could not record the lease loss "
                "(invocation=%s)",
                inv_id,
                exc_info=True,
            )

    async def write_state(*, startup: bool = False) -> None:
        """Write the session state only while this execution still owns it.

        The write is conditioned on the ETag this execution last read or
        wrote (create-only for a new item), so it never overwrites another
        execution's write. A conflict caused by this write itself (a retried
        request that had already landed) is recognized by its write id; any
        other conflict means another execution wrote first, and this one
        stands down rather than overwrite it.
        """
        nonlocal state_etag
        if lease_lost():
            raise _LeaseLostError("state write skipped after lease loss")
        write_id = new_write_id()
        tags = {"write_id": write_id}
        try:
            if state_etag is None:
                ref = await state_store.create_item("state", state, tags=tags)
            else:
                ref = await state_store.set_item(
                    "state", state, tags=tags, if_match=state_etag
                )
            state_etag = ref.etag
        except (FoundryStorageConflictError, FoundryStoragePreconditionError) as exc:
            landed = await landed_etag(state_store, "state", write_id)
            if landed is None and startup and not lease_lost():
                # Nothing is done yet; the startup loop re-reads and reapplies.
                raise _StartupStateConflict("session state changed") from exc
            if landed is None:
                lose_ownership()
                raise _LeaseLostError(
                    "another execution updated this session's state"
                ) from exc
            state_etag = landed

    def lease_lost() -> bool:
        """Whether ctx.cancel had no cause: the task's lease was lost.

        Decided once, on the first look after ctx.cancel is set, and never
        revised: the framework sets every cause flag before it sets cancel, so
        a later HTTP cancel or queued start cannot turn a lease loss back into
        a turn that may write. After a lease loss another execution may own
        the session state, the invocation status and the stream.
        """
        nonlocal cancel_cause_lost
        if cancel_cause_lost is None:
            if not ctx.cancel.is_set():
                return False
            cancel_cause_lost = (
                not ctx.timeout_exceeded
                and not ctx.shutdown.is_set()
                and not getattr(ctx, "cancel_requested", False)
                and not client_cancelled
                and session_id not in _CLIENT_CANCEL_REQUESTED
                and not short_circuited
                and getattr(ctx, "pending_input_count", 0) <= 0
            )
        return cancel_cause_lost

    try:
        prior = await _INVOCATION_STORE.get(inv_id)
        if (
            not recovered
            and prior is not None
            and prior.get("framework_input_id") != framework_input_id
        ):
            # Another framework input reused this invocation id: leave that
            # invocation's record and stream untouched. Recovered entries are
            # exempt: they replay the original input payload, but the SDK
            # takes their input id from the task's latest queued start.
            foreign_invocation = True
            raise ValueError(f"invocation id {inv_id!r} is already in use")
        terminal_status = (prior or {}).get("status")
        if prior is not None and terminal_status == "failed":
            prior_failed = True
            prior_error = (prior.get("payload") or {}).get("error")
            raise RuntimeError(
                (prior_error or {}).get("message") or "This Copilot turn already failed."
            )

        if not (config_dir / "session-store.db").exists():
            await asyncio.to_thread(_migrate_legacy_config_dir, session_id, config_dir)
        state_store = await FoundryStateStore.get_or_create(
            session_state_store_name(session_id),
            item_ttl_seconds=30 * 24 * 60 * 60,
            description="Copilot durable controls and snapshot marker",
        )
        # Journal every initial prompt so a turn that stops before delivering it
        # (shutdown, or a steering short-circuit) hands it to the next turn in
        # arrival order. HTTP starts always carry an input_id; a direct start
        # without one gets an internal id that no client id can match.
        incoming_input_id = ctx.input.get("input_id") or f"invocation:{inv_id}"
        incoming_mode = ctx.input.get("mode") or "enqueue"
        # Load the state and apply this turn's startup changes to it. If
        # another execution writes in between while this one still holds the
        # lease (a stale writer that has not noticed its loss yet), apply them
        # again to the fresh state: standing down here would drop a prompt
        # the framework already handed over.
        for _attempt in range(_STARTUP_STATE_ATTEMPTS):
            state_item = await state_store.get_item("state")
            state_etag = state_item.etag if state_item is not None else None
            legacy_state_migrated = False
            if state_item is None:
                state_item = await _get_legacy_state_item(session_id)
                legacy_state_migrated = state_item is not None
            state = (
                dict(state_item.value)
                if state_item is not None and isinstance(state_item.value, dict)
                else {}
            )
            _elicitations(state)
            _sync_pending_elicitation(state)
            try:
                if legacy_state_migrated:
                    await write_state(startup=True)

                # A crash after the terminal record but before the framework
                # commits the handler return re-enters this invocation. Finish
                # it again instead of journaling and replaying a finished prompt.
                if terminal_status in _TERMINAL_FRAMES:
                    # A superseded turn's re-entry keeps everything it
                    # delivered: a repeat is the documented at-least-once
                    # crash window.
                    _finalize_controls(state, terminal_status, invocation_id=inv_id)
                    await write_state(startup=True)
                    break

                journal = _input_journal(state)
                waiting = _deferred_starts(state)
                incoming_record = next(
                    (
                        record
                        for record in [*journal, *waiting]
                        if record.get("input_id") == incoming_input_id
                    ),
                    None,
                )
                if incoming_record is not None and (
                    incoming_record.get("prompt") != prompt
                    or incoming_record.get("mode") != incoming_mode
                ):
                    raise ValueError(
                        "input_id is already bound to a different prompt or mode"
                    )
                changed = False
                if incoming_record is None:
                    incoming_record = {
                        "input_id": incoming_input_id,
                        "prompt": prompt,
                        "mode": incoming_mode,
                        "status": "accepted",
                        "invocation_id": inv_id,
                    }
                    if not _journal_has_room([], incoming_record):
                        raise ValueError(
                            "Durable native-input journal would exceed 512 KiB; "
                            "send a smaller input."
                        )
                    if waiting or not _journal_has_room(journal, incoming_record):
                        # Inherited controls fill the journal (or older starts
                        # already wait): only a running turn can drain them,
                        # so this prompt waits, durably and in arrival order,
                        # until one has room.
                        incoming_record["status"] = "deferred"
                        if not _deferred_has_room(waiting, incoming_record):
                            raise RuntimeError(
                                "Durable native-input journal is full; resend "
                                "this input after the session's next turn has run."
                            )
                        waiting.append(incoming_record)
                    else:
                        journal.append(incoming_record)
                    changed = True
                if _admit_deferred_starts(state):
                    changed = True
                if changed:
                    await write_state(startup=True)
                break
            except _StartupStateConflict:
                continue
        else:
            lose_ownership()
            raise _LeaseLostError("the session state kept changing during startup")

        if terminal_status in _TERMINAL_FRAMES:
            stream = await streams.get_or_create(inv_id)
            seq = await _stream_cursor(stream, ctx) + 1
            try:
                await stream.emit(
                    {"sequence_number": seq, "type": _TERMINAL_FRAMES[terminal_status]}
                )
            except (EventStreamClosedError, EventStreamNotFoundError):
                pass
            await stream.close()
            return
        if lease_lost():
            # Never reset a successor's status to running.
            raise _LeaseLostError("invocation status skipped after lease loss")
        await _INVOCATION_STORE.put(
            inv_id,
            task_id=task_id,
            framework_input_id=framework_input_id,
            status="running",
            task_status="in_progress",
        )

        stream = await streams.get_or_create(inv_id)
        seq = await _stream_cursor(stream, ctx)

        async def emit(payload: dict[str, Any]) -> None:
            nonlocal seq
            seq += 1
            await stream.emit({"sequence_number": seq, **payload})

        async def persist_state() -> None:
            # After a lease loss durable state stays at the last write before
            # it, which is where the owner (or the next turn) continues from.
            await write_state()

        async def save_snapshot(*, live: bool) -> None:
            if lease_lost():
                raise _LeaseLostError("snapshot skipped after lease loss")
            try:
                await _SNAPSHOT_STORE.save(
                    session_id,
                    config_dir,
                    live=live,
                    may_commit=lambda: not lease_lost(),
                )
            except SnapshotOwnershipError as exc:
                if not lease_lost():
                    lose_ownership()
                raise _LeaseLostError(str(exc)) from exc
            state["has_snapshot"] = True
            # Lets a later turn tell whether its local copy is still current.
            state["snapshot_etag"] = _SNAPSHOT_STORE.committed_etag(session_id)
            await persist_state()

        def snapshot_ready() -> bool:
            return (config_dir / "session-store.db").is_file() and (
                config_dir / "session-state" / session_id / "session.db"
            ).is_file()

        async def persist_input_delivery(record: dict[str, Any]) -> None:
            if state.get("has_snapshot") or snapshot_ready():
                await save_snapshot(live=True)
            else:
                logger.info(
                    "copilot_input_delivered_before_snapshot_ready "
                    "session=%s input_id=%s",
                    session_id,
                    record["input_id"],
                )
            record["status"] = "delivered"
            record["receipt"] = {
                "status": "delivered",
                "input_id": record["input_id"],
                "invocation_id": inv_id,
                "task_id": task_id,
            }
            await persist_state()

        async def process_elicitation_request(request: ElicitationRequest) -> None:
            try:
                markers = _elicitations(state)
                existing = markers.get(request.elicitation_id, {})
                markers[request.elicitation_id] = {
                    "elicitation_id": request.elicitation_id,
                    "message": request.message,
                    "schema": request.schema,
                    "decision": existing.get("decision"),
                    "delivery": existing.get("delivery"),
                    "decision_invocation_id": existing.get("decision_invocation_id"),
                }
                _sync_pending_elicitation(state)
                await persist_state()
                await emit(
                    {
                        "type": "elicitation_request",
                        "elicitation_id": request.elicitation_id,
                        "message": request.message,
                        "schema": request.schema,
                    }
                )
            except BaseException as exc:
                if not request.acknowledged.done():
                    request.acknowledged.set_exception(exc)
                raise
            else:
                if not request.acknowledged.done():
                    request.acknowledged.set_result(None)

        async def process_native_input(request: NativeInputRequest) -> None:
            try:
                journal = _input_journal(state)
                record = next(
                    (
                        entry
                        for entry in journal
                        if entry.get("input_id") == request.input_id
                    ),
                    None,
                )
                if record is None:
                    waiting_record = next(
                        (
                            entry
                            for entry in _deferred_starts(state)
                            if entry.get("input_id") == request.input_id
                        ),
                        None,
                    )
                    if waiting_record is not None:
                        # A retry of a start that is already durably waiting:
                        # report it rather than refuse it.
                        if (
                            waiting_record.get("prompt") != request.prompt
                            or waiting_record.get("mode") != request.mode
                        ):
                            error = InputRejectedError(
                                "input_id is already bound to a different prompt or mode"
                            )
                            if not request.acknowledged.done():
                                request.acknowledged.set_exception(error)
                            return
                        if not request.acknowledged.done():
                            request.acknowledged.set_result(
                                {
                                    "status": "deferred",
                                    "input_id": request.input_id,
                                    "invocation_id": waiting_record.get("invocation_id"),
                                    "task_id": task_id,
                                    "deduplicated": True,
                                }
                            )
                        return
                if record is None and _deferred_starts(state):
                    # Earlier starts wait for journal room; a later input must
                    # not overtake them.
                    error = InputRejectedError(
                        "Durable native-input journal is full; wait for the "
                        "current Copilot turn to reach idle before retrying."
                    )
                    if not request.acknowledged.done():
                        request.acknowledged.set_exception(error)
                    return
                if record is not None and (
                    record.get("prompt") != request.prompt
                    or record.get("mode") != request.mode
                ):
                    error = InputRejectedError(
                        "input_id is already bound to a different prompt or mode"
                    )
                    if not request.acknowledged.done():
                        request.acknowledged.set_exception(error)
                    return
                if record is not None and record.get("status") == "delivered":
                    receipt = record.get("receipt")
                    if not isinstance(receipt, dict):
                        receipt = {
                            "status": "delivered",
                            "input_id": request.input_id,
                        }
                    result = {
                        "invocation_id": inv_id,
                        "task_id": task_id,
                        **receipt,
                        "deduplicated": True,
                    }
                else:
                    if record is None:
                        unfinished = [
                            entry
                            for entry in journal
                            if entry.get("status") != "covered"
                        ]
                        if len(unfinished) >= _MAX_INPUT_JOURNAL_ENTRIES:
                            error = InputRejectedError(
                                "Durable native-input journal is full; wait for the "
                                "current Copilot turn to reach idle before retrying."
                            )
                            if not request.acknowledged.done():
                                request.acknowledged.set_exception(error)
                            return
                        record = {
                            "input_id": request.input_id,
                            "prompt": request.prompt,
                            "mode": request.mode,
                            "status": "accepted",
                            "invocation_id": inv_id,
                        }
                        journal.append(record)
                        journal_size = len(
                            json.dumps(journal, separators=(",", ":")).encode("utf-8")
                        )
                        if journal_size > _MAX_INPUT_JOURNAL_BYTES:
                            journal.pop()
                            error = InputRejectedError(
                                "Durable native-input journal would exceed 512 KiB; "
                                "send a smaller input or wait for the current turn "
                                "to reach idle."
                            )
                            if not request.acknowledged.done():
                                request.acknowledged.set_exception(error)
                            return
                        try:
                            await persist_state()
                        except _LeaseLostError:
                            # Neither durably accepted nor sent: the HTTP layer
                            # routes it to a start the task's owner receives.
                            journal.remove(record)
                            if not request.acknowledged.done():
                                request.acknowledged.set_exception(
                                    HarnessClosingError(
                                        "Copilot turn lost its task lease"
                                    )
                                )
                            return
                    await harness.send(
                        record["prompt"],
                        mode=record["mode"],
                        causal_idle=True,
                    )
                    await persist_input_delivery(record)
                    result = {
                        **record["receipt"],
                        "deduplicated": False,
                    }
                if not request.acknowledged.done():
                    request.acknowledged.set_result(result)
            except SendInterruptedError as exc:
                # The turn is stopping; the input stays journaled as accepted.
                # Its delivery is unknown, so the caller must not fall back to
                # another turn, and the stopping drain continues.
                if not request.acknowledged.done():
                    request.acknowledged.set_exception(
                        ControlInterruptedError(
                            str(exc),
                            {
                                "status": "interrupted",
                                "input_id": request.input_id,
                                "invocation_id": inv_id,
                                "task_id": task_id,
                            },
                        )
                    )
            except BaseException as exc:
                if not request.acknowledged.done():
                    request.acknowledged.set_exception(exc)
                raise

        async def deliver_elicitation_decision(
            elicitation_id: str, action: str, content: dict | None
        ) -> str:
            live = harness.answer_elicitation(elicitation_id, action, content)
            if live:
                delivery = "answered"
            else:
                await harness.send(
                    _decision_message(elicitation_id, action, content),
                    mode="enqueue",
                    causal_idle=True,
                )
                delivery = "delivered_as_message"
            harness.discard_recovered_elicitation(elicitation_id)
            await save_snapshot(live=True)
            marker = _elicitations(state).get(elicitation_id)
            if (
                marker is not None
                and (marker.get("decision") or {}).get("action") == action
            ):
                marker["delivery"] = "submitted"
            _sync_pending_elicitation(state)
            await persist_state()
            return delivery

        async def process_elicitation(
            request: ElicitationDecisionRequest,
        ) -> None:
            try:
                marker = _elicitations(state).get(request.elicitation_id)
                if marker is None:
                    error = ValueError(
                        "elicitation_id does not match the pending request"
                    )
                    if not request.acknowledged.done():
                        request.acknowledged.set_exception(error)
                    return
                requested_decision = {
                    "action": request.action,
                    "content": request.content,
                }
                existing_decision = marker.get("decision")
                if existing_decision is not None:
                    if not _same_elicitation_decision(
                        existing_decision, requested_decision
                    ):
                        error = ValueError(
                            "elicitation decision is already bound to different "
                            "action or content"
                        )
                        if not request.acknowledged.done():
                            request.acknowledged.set_exception(error)
                        return
                    if marker.get("delivery") == "submitted":
                        receipt = marker.get("receipt")
                        if not isinstance(receipt, dict):
                            receipt = {
                                "status": "answered",
                                "elicitation_id": request.elicitation_id,
                            }
                        if not request.acknowledged.done():
                            request.acknowledged.set_result(dict(receipt))
                        return
                previous = {
                    key: marker.get(key)
                    for key in ("decision", "delivery", "decision_invocation_id")
                }
                marker["decision"] = requested_decision
                marker["delivery"] = "accepted"
                marker["decision_invocation_id"] = inv_id
                _sync_pending_elicitation(state)
                try:
                    await persist_state()
                except _LeaseLostError:
                    # Not durably accepted: report no live consumer, and the
                    # client answers again when the task's owner asks.
                    marker.update(previous)
                    if not request.acknowledged.done():
                        request.acknowledged.set_exception(
                            HarnessClosingError("Copilot turn lost its task lease")
                        )
                    return
                delivery = await deliver_elicitation_decision(
                    request.elicitation_id, request.action, request.content
                )
                receipt = {
                    "status": delivery,
                    "elicitation_id": request.elicitation_id,
                }
                marker["receipt"] = receipt
                await persist_state()
                if not request.acknowledged.done():
                    request.acknowledged.set_result(dict(receipt))
            except SendInterruptedError as exc:
                # The decision stays recorded as accepted; the turn's outcome
                # decides whether the next turn delivers or retires it.
                if not request.acknowledged.done():
                    request.acknowledged.set_exception(
                        ControlInterruptedError(
                            str(exc),
                            {
                                "status": "interrupted",
                                "elicitation_id": request.elicitation_id,
                                "invocation_id": inv_id,
                                "task_id": task_id,
                            },
                        )
                    )
            except BaseException as exc:
                if not request.acknowledged.done():
                    request.acknowledged.set_exception(exc)
                raise

        await emit(
            {
                "type": "turn_start",
                "invocation_id": inv_id,
                "session_id": session_id,
                "entry_mode": ctx.entry_mode,
                "recovery_count": ctx.recovery_count,
            }
        )

        have_session = (config_dir / "session-store.db").exists()
        committed_etag = _SNAPSHOT_STORE.committed_etag(session_id)
        if (
            have_session
            and _SNAPSHOT_STORE.fenced
            and (committed_etag is None or committed_etag != state.get("snapshot_etag"))
        ):
            # This process can't vouch for its local copy: it never committed
            # or restored this session's snapshot, or another execution has
            # committed since. A durable snapshot is current, and committing
            # over it from the local copy would lose that progress; restoring
            # it also learns the ETag that later commits are conditioned on.
            # Never the legacy store: a local copy is at least as new as that.
            if await _SNAPSHOT_STORE.restore(
                session_id, config_dir, include_legacy=False
            ):
                logger.info(
                    "resilient-copilot: replaced the local session copy with "
                    "the durable snapshot (session=%s)",
                    session_id,
                )
                if not (config_dir / "session-store.db").exists():
                    raise FileNotFoundError(
                        "Restored Copilot snapshot has no session-store.db"
                    )
            else:
                # No durable snapshot (never taken, or expired): the local
                # copy is the only one, so keep using it.
                logger.info(
                    "resilient-copilot: no durable snapshot; keeping the local "
                    "session copy (session=%s)",
                    session_id,
                )
        if not have_session:
            restored = await _SNAPSHOT_STORE.restore(session_id, config_dir)
            if state.get("has_snapshot") and not restored:
                raise FileNotFoundError(
                    "Durable state says a Copilot snapshot exists, but it could "
                    "not be restored. Refusing to create a new conversation."
                )
            have_session = restored and (config_dir / "session-store.db").exists()
            if restored and not have_session:
                raise FileNotFoundError(
                    "Restored Copilot snapshot has no session-store.db"
                )

        elicitation_markers = list(_elicitations(state).values())
        harness.bind_recovered_elicitations(elicitation_markers)

        def stop_controls() -> None:
            if not slot.closing:
                slot.closing = True
                harness.stop_accepting_controls()

        # True once a cancel/shutdown/timeout signal stopped this turn's work,
        # as opposed to the turn draining on its own.
        stop_seen = False

        async def watch_stop() -> None:
            nonlocal stop_seen
            await _wait_for_stop(ctx, fenced)
            lease_lost()  # decide the cancel's cause while its flags are fresh
            stop_seen = True
            stop_controls()
            await harness.abort()

        async def deliver_startup_controls() -> None:
            if recovered:
                await emit({"type": "recovered", "recovery_count": ctx.recovery_count})
                for marker in elicitation_markers:
                    if marker.get("decision"):
                        continue
                    await emit(
                        {
                            "type": "elicitation_request",
                            "recovered": True,
                            **marker,
                        }
                    )

            # Re-drive, in arrival order, every control that was durably
            # accepted but not covered by a completed Copilot idle boundary;
            # this includes the turn's own initial prompt. A crash after send
            # and before the receipt update can therefore deliver at least twice.
            for record in list(_input_journal(state)):
                if record.get("status") in {"accepted", "delivered"}:
                    await harness.send(
                        record["prompt"],
                        mode=record["mode"],
                        causal_idle=True,
                    )
                    await persist_input_delivery(record)

            for marker in list(_elicitations(state).values()):
                decision = marker.get("decision")
                if not decision:
                    continue
                await deliver_elicitation_decision(
                    marker["elicitation_id"],
                    decision["action"],
                    decision.get("content"),
                )

        # Cancellation and shutdown interrupt every startup wait, not just the
        # event drain: a CLI start or send that never answers must not keep
        # the turn from reaching its stopping boundary and final checkpoint.
        # The watcher runs before any send, so an abort interrupts them.
        started = False
        try:
            await _unless_stopped(
                ctx,
                harness.start(
                    session_id,
                    recover=have_session,
                    config_directory=str(config_dir),
                ),
            )
            started = True
        except _TurnStopped:
            lease_lost()
            stop_seen = True
        if started:
            if not slot.ready.done():
                slot.ready.set_result(harness)
            watcher = asyncio.create_task(watch_stop())
            try:
                await deliver_startup_controls()
            except SendInterruptedError:
                # A stop interrupted a send. Its input stays journaled as
                # accepted, and the turn's outcome decides what happens to it.
                # Drain the stopping turn below.
                pass

            while True:
                async for event in _events_until_stop_failure(harness.events(), watcher):
                    if ctx.cancel.is_set() or ctx.shutdown.is_set() or fenced.is_set():
                        lease_lost()
                        stop_seen = True
                        stop_controls()
                    if isinstance(event, (NativeInputRequest, ElicitationDecisionRequest)):
                        if slot.closing or not harness.claim_control(event):
                            continue
                    if lease_lost() and isinstance(
                        event,
                        (
                            TodoCheckpointRequest,
                            TodoCheckpointDetectionFailure,
                            ElicitationRequest,
                        ),
                    ):
                        # The task's lease was lost: another execution may own the
                        # snapshot and session state, so unblock the CLI without
                        # writing or surfacing the request. The checkpoint is not
                        # recorded and the question is answered "cancel"; the
                        # owner's restored session raises it again.
                        if not event.acknowledged.done():
                            event.acknowledged.set_exception(
                                HarnessClosingError("Copilot turn lost its task lease")
                            )
                        continue
                    if isinstance(event, TodoCheckpointRequest):
                        try:
                            await save_snapshot(live=True)
                            state["todo_fingerprint"] = event.fingerprint
                            await persist_state()
                            await emit(
                                {
                                    "type": "todo_checkpoint",
                                    "fingerprint": event.fingerprint,
                                }
                            )
                        except _LeaseLostError as exc:
                            if not event.acknowledged.done():
                                event.acknowledged.set_exception(exc)
                        except BaseException as exc:
                            if not event.acknowledged.done():
                                event.acknowledged.set_exception(exc)
                            raise
                        else:
                            if not event.acknowledged.done():
                                event.acknowledged.set_result(None)
                        continue
                    if isinstance(event, TodoCheckpointDetectionFailure):
                        if not event.acknowledged.done():
                            event.acknowledged.set_exception(event.error)
                        raise event.error
                    if isinstance(event, ElicitationRequest):
                        try:
                            await process_elicitation_request(event)
                        except _LeaseLostError:
                            pass  # its ack already carries the error
                        continue
                    if isinstance(event, NativeInputRequest):
                        await process_native_input(event)
                        continue
                    if isinstance(event, ElicitationDecisionRequest):
                        await process_elicitation(event)
                        continue
                    await emit(_event_payload(event))
                    _maybe_crash(seq, enabled=not recovered)
                if (
                    not _deferred_starts(state)
                    or ctx.cancel.is_set()
                    or ctx.shutdown.is_set()
                    or ctx.timeout_exceeded
                    or fenced.is_set()
                ):
                    break
                # The backlog reached its idle, which covers it: retire it, then
                # admit the waiting starts (oldest first) and drain again.
                _finalize_controls(state, "completed", invocation_id=inv_id)
                admitted = _admit_deferred_starts(state)
                if not admitted:
                    raise RuntimeError(
                        "Durable native-input journal is still full after its "
                        "backlog was delivered; resend the waiting inputs later."
                    )
                await persist_state()
                try:
                    for record in admitted:
                        await harness.send(
                            record["prompt"], mode=record["mode"], causal_idle=True
                        )
                        await persist_input_delivery(record)
                except SendInterruptedError:
                    pass  # they stay journaled as accepted; the outcome decides

        # Classify how the turn ended. A signal already raised when the drain
        # ended stopped this turn even if the watcher had not run yet; nothing
        # awaits between the drain's end and this check. A drain that finished
        # with no signal is a completed turn, whatever arrives afterwards.
        # Otherwise the SDK's cancel-cause surface disambiguates ctx.cancel:
        # an explicit cancel retires this turn's controls; a steering cancel
        # (newer starts queued behind this one) supersedes it and hands the
        # undelivered controls to the next turn; a cancel with no cause means
        # the framework lost or could not renew this task's lease.
        if (
            ctx.cancel.is_set()
            or ctx.shutdown.is_set()
            or ctx.timeout_exceeded
            or fenced.is_set()
        ):
            stop_seen = True
        drained_naturally = started and not stop_seen
        client_cancelled = _consume_client_cancel(session_id)
        explicit_cancel = client_cancelled or bool(
            getattr(ctx, "cancel_requested", False)
        )
        if drained_naturally:
            outcome = "completed"
        elif lease_lost():
            # Decided when the stop was first seen; causes that arrive later
            # (a client cancel, a queued start, the watchdog) don't revive it.
            outcome = "ownership_lost"
        elif ctx.timeout_exceeded:
            outcome = "timeout"
        elif ctx.shutdown.is_set() and not explicit_cancel:
            outcome = "shutdown"
        elif explicit_cancel:
            outcome = "cancelled"
        else:
            outcome = "superseded"
        if cancel_cause_lost is None:
            # A lease loss after the drain ended (while closing) can no longer
            # stop a finished turn's bookkeeping: that window is the same as a
            # crash just after completion, covered by recovery's re-entry.
            cancel_cause_lost = False

        stop_controls()
        await harness.abort()
        await harness.close()

        if outcome == "timeout":
            raise TimeoutError("The Copilot turn exceeded its time limit.")
        if outcome == "ownership_lost":
            # Another execution may own the task and its durable state now, so
            # write neither state nor a snapshot. Recovery, or the session's
            # next turn, continues from the last checkpoint and re-drives the
            # journaled controls. The stream stays open for a recovered entry.
            await record_lease_loss()
            return
        # A turn that never started the CLI changed nothing to snapshot.
        if started and (
            outcome == "completed"
            or state.get("has_snapshot")
            or snapshot_ready()
        ):
            await save_snapshot(live=True)
        else:
            await persist_state()
        if outcome == "shutdown":
            return await ctx.exit_for_recovery()

        # Record the terminal status before retiring controls: re-entry after a
        # crash in between repeats the idempotent finalization, not the prompt.
        terminal_status = outcome
        await _INVOCATION_STORE.put(
            inv_id,
            task_id=task_id,
            framework_input_id=framework_input_id,
            status=terminal_status,
            task_status="cancelled" if terminal_status == "cancelled" else "suspended",
        )
        _finalize_controls(
            state, terminal_status, invocation_id=inv_id, started=started
        )
        await persist_state()
        if terminal_status == "completed":
            logger.info(
                "resilient-copilot: turn completed and checkpointed (invocation=%s)",
                inv_id,
            )
        elif terminal_status == "superseded":
            logger.info(
                "resilient-copilot: turn superseded by a queued input (invocation=%s)",
                inv_id,
            )
        await emit({"type": _TERMINAL_FRAMES[terminal_status]})
        await stream.close()
    except Exception as exc:  # pylint: disable=broad-except
        if isinstance(exc, _LeaseLostError):
            # A durable write was refused after the lease loss (possibly during
            # startup); another execution may own the task.
            await record_lease_loss()
            return None
        logger.exception("resilient-copilot: turn failed (invocation=%s)", inv_id)
        if lease_lost():
            # Another execution may own the invocation's status and stream.
            raise
        error = prior_error or {
            "type": type(exc).__name__,
            "message": str(exc)[:2000],
        }
        if not (prior_failed or foreign_invocation):
            try:
                await _INVOCATION_STORE.put(
                    inv_id,
                    task_id=task_id,
                    framework_input_id=framework_input_id,
                    status="failed",
                    task_status="failed",
                    payload={"error": error},
                )
            except Exception:  # pylint: disable=broad-except
                logger.exception("failed to persist invocation failure status")
        if not slot.ready.done():
            slot.ready.set_exception(exc)
            slot.ready.exception()
        if stream is None and not foreign_invocation:
            # Startup failed before the turn acquired its stream; acquire it
            # now so SSE subscribers still receive a terminal frame.
            try:
                stream = await streams.get_or_create(inv_id)
                seq = await _stream_cursor(stream, ctx)
            except Exception:  # pylint: disable=broad-except
                logger.exception("failed to open invocation stream for failure frame")
                stream = None
        if stream is not None:
            try:
                seq += 1
                await stream.emit(
                    {
                        "sequence_number": seq,
                        "type": "turn_failed",
                        "error": error,
                    }
                )
            except (EventStreamClosedError, EventStreamNotFoundError):
                pass
            except Exception:  # pylint: disable=broad-except
                logger.exception("failed to emit terminal turn_failed frame")
            try:
                await stream.close()
            except Exception:  # pylint: disable=broad-except
                logger.exception("failed to close failed turn stream")
        raise
    finally:
        slot.closing = True
        if not slot.ready.done():
            slot.ready.set_exception(
                HarnessClosingError("Copilot harness closed before becoming ready")
            )
            slot.ready.exception()
        harness.stop_accepting_controls()
        if watcher is not None:
            watcher.cancel()
            await asyncio.gather(watcher, return_exceptions=True)
        await harness.close()
        if state_store is not None:
            try:
                await state_store.aclose()
            except Exception:  # pylint: disable=broad-except
                logger.exception("failed to close Copilot state store")
        if _HARNESS_SLOTS.get(session_id) is slot:
            _HARNESS_SLOTS.pop(session_id, None)
        _CLIENT_CANCEL_REQUESTED.discard(session_id)


class _TurnStopped(Exception):
    """Cancellation or shutdown interrupted a startup wait."""


async def _wait_for_stop(ctx: TaskContext[dict], *extra: asyncio.Event) -> None:
    """Return once the turn is cancelled, shutdown starts, or *extra* is set."""
    waits = [
        asyncio.ensure_future(event.wait())
        for event in (ctx.cancel, ctx.shutdown, *extra)
    ]
    try:
        await asyncio.wait(waits, return_when=asyncio.FIRST_COMPLETED)
    finally:
        for child in waits:
            if not child.done():
                child.cancel()
        await asyncio.gather(*waits, return_exceptions=True)


async def _unless_stopped(ctx: TaskContext[dict], awaitable: Awaitable[Any]) -> Any:
    """Await ``awaitable``, abandoning it if the turn is stopped first.

    :raises _TurnStopped: Cancellation or shutdown arrived before it finished.
    """
    if ctx.cancel.is_set() or ctx.shutdown.is_set():
        # Already stopped (for example a steering short-circuit): never start.
        if asyncio.iscoroutine(awaitable):
            awaitable.close()
        raise _TurnStopped
    work = asyncio.ensure_future(awaitable)
    stop = asyncio.ensure_future(_wait_for_stop(ctx))
    try:
        await asyncio.wait({work, stop}, return_when=asyncio.FIRST_COMPLETED)
        if work.done():
            return work.result()
        raise _TurnStopped
    finally:
        for task in (work, stop):
            if not task.done():
                task.cancel()
        await asyncio.gather(work, stop, return_exceptions=True)


async def _events_until_stop_failure(
    events: AsyncIterator[Any], watcher: asyncio.Task[None]
) -> AsyncIterator[Any]:
    """Yield harness events, re-raising a failed stop watcher.

    The watcher aborts the Copilot turn on cancel or shutdown. If that abort
    fails, the harness may never emit its idle boundary, so waiting only on the
    next event would hang the turn. Race each event against the watcher.
    """
    iterator = aiter(events)
    while True:
        next_event = asyncio.ensure_future(anext(iterator))
        try:
            if not watcher.done():
                await asyncio.wait(
                    {next_event, watcher}, return_when=asyncio.FIRST_COMPLETED
                )
            if (
                watcher.done()
                and not watcher.cancelled()
                and watcher.exception() is not None
            ):
                raise watcher.exception()
            event = await next_event
        except StopAsyncIteration:
            return
        finally:
            if not next_event.done():
                next_event.cancel()
                await asyncio.gather(next_event, return_exceptions=True)
            elif not next_event.cancelled():
                next_event.exception()
        yield event


def _maybe_crash(emitted: int, *, enabled: bool = True) -> None:
    """Hard-crash after N emitted events when the one-shot hook is armed."""
    if enabled and 0 <= _SIMULATE_CRASH_AFTER_EVENTS <= emitted:
        logger.warning(
            "SIMULATE_CRASH_AFTER_EVENTS=%d reached (emitted=%d); os._exit(1).",
            _SIMULATE_CRASH_AFTER_EVENTS,
            emitted,
        )
        os._exit(1)
