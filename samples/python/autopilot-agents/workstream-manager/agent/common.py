"""Shared hosted clients and instance-state persistence."""

from __future__ import annotations

import asyncio
import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime, timezone

from azure.ai.projects.aio import AIProjectClient
from azure.identity.aio import DefaultAzureCredential
from microsoft_agents.hosting.core import TurnContext
from openai import AsyncOpenAI

from .meetings.indexer import trim_meeting_state
from .state import (
    MeetingOccurrence,
    OneTimeSchedule,
    WeeklySchedule,
    WorkstreamState,
    WorkstreamTurnState,
    load_workstream_state,
    save_workstream_state,
)

DEFAULT_AGENT_NAME = "workstream-manager-autopilot"
_state_lock = asyncio.Lock()
_scope_locks: dict[str, asyncio.Lock] = {}
_SCHEDULE_EXPECTATION_UNSET = object()


class WorkIQAuthorizationError(RuntimeError):
    pass


def deployed_agent_name() -> str:
    return os.environ.get("FOUNDRY_AGENT_NAME", "").strip() or DEFAULT_AGENT_NAME


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _scope_lock(scope_hash: str) -> asyncio.Lock:
    return _scope_locks.setdefault(scope_hash, asyncio.Lock())


def _settings() -> tuple[str, str, str, str]:
    return (
        os.environ["FOUNDRY_PROJECT_ENDPOINT"].strip(),
        os.environ["AZURE_AI_MODEL_DEPLOYMENT_NAME"].strip(),
        os.environ["FOUNDRY_AGENT_BLUEPRINT_CLIENT_ID"].strip(),
        os.environ["FOUNDRY_AGENT_TENANT_ID"].strip(),
    )


@asynccontextmanager
async def project_clients() -> AsyncIterator[tuple[AIProjectClient, AsyncOpenAI]]:
    endpoint, _, _, _ = _settings()
    async with DefaultAzureCredential() as credential:
        async with AIProjectClient(endpoint=endpoint, credential=credential) as project:
            async with project.get_openai_client(max_retries=2) as model:
                yield project, model


async def _write_state(
    context: TurnContext, turn: WorkstreamTurnState, state: WorkstreamState,
) -> None:
    save_workstream_state(turn, state)
    await turn.instance.save(context, force=True)


async def _load_state(
    context: TurnContext, turn: WorkstreamTurnState,
) -> WorkstreamState:
    async with _state_lock:
        await turn.instance.load(context, force=True)
        return load_workstream_state(turn)


async def _save_schedule(
    context: TurnContext,
    turn: WorkstreamTurnState,
    scope_hash: str,
    schedule: WeeklySchedule | OneTimeSchedule | None,
    *,
    expected: WeeklySchedule | OneTimeSchedule | None | object = (
        _SCHEDULE_EXPECTATION_UNSET
    ),
) -> bool:
    async with _state_lock:
        await turn.instance.load(context, force=True)
        current = load_workstream_state(turn)
        if (
            expected is not _SCHEDULE_EXPECTATION_UNSET
            and current.schedules.get(scope_hash) != expected
        ):
            return False
        if schedule is None:
            current.schedules.pop(scope_hash, None)
        else:
            current.schedules[scope_hash] = schedule
        await _write_state(context, turn, current)
    return True


async def _save_meeting_changes(
    context: TurnContext,
    turn: WorkstreamTurnState,
    before: WorkstreamState,
    after: WorkstreamState,
    *,
    write: bool = True,
) -> WorkstreamState | None:
    occurrence_updates = {
        key: value.model_copy(deep=True)
        for key, value in after.occurrences.items()
        if key not in before.occurrences or value != before.occurrences[key]
    }
    evidence_updates = {
        key: value.model_copy(deep=True)
        for key, value in after.meeting_evidence.items()
        if (
            key not in before.meeting_evidence
            or value != before.meeting_evidence[key]
        )
    }
    if not occurrence_updates and not evidence_updates:
        return None
    async with _state_lock:
        await turn.instance.load(context, force=True)
        current = load_workstream_state(turn)
        # Evidence and its "indexed" status are saved together or not at all.
        dropped = set()
        for key, record in occurrence_updates.items():
            if key in current.meeting_evidence:
                continue
            existing = current.occurrences.get(key)
            base = before.occurrences.get(key)
            if existing is None:
                if base is None:
                    current.occurrences[key] = record
                else:
                    # Evicted by another turn since this one loaded; don't restore it.
                    dropped.add(key)
            elif key in evidence_updates:
                if all(
                    getattr(existing, name) in (None, getattr(record, name))
                    for name in ("call_id", "meeting_id")
                ):
                    current.occurrences[key] = record
                else:
                    dropped.add(key)
            elif base is not None:
                # Take only the fields this turn changed and no other turn did.
                current.occurrences[key] = existing.model_copy(update={
                    name: getattr(record, name)
                    for name in MeetingOccurrence.model_fields
                    if getattr(record, name) != getattr(base, name)
                    and getattr(existing, name) == getattr(base, name)
                })
        for key, evidence in evidence_updates.items():
            if key not in dropped:
                current.meeting_evidence.setdefault(key, evidence)
        trim_meeting_state(current)
        if write:
            await _write_state(context, turn, current)
    return current
