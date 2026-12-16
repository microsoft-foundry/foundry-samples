"""Hosted meeting lifecycle and report preparation."""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import timedelta

import httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from microsoft_agents.hosting.core import AgentApplication, TurnContext
from microsoft_agents.hosting.msteams import TeamsTurnContext
from microsoft_teams.api.activities.event.meeting_end import MeetingEndEventValue
from microsoft_teams.api.activities.event.meeting_start import MeetingStartEventValue
from openai import AsyncOpenAI

from ..common import (
    WorkIQAuthorizationError,
    _load_state,
    _save_meeting_changes,
    _settings,
    project_clients,
)
from ..reports import GeneratedReport, ReportBuilder, ReportWindow
from ..state import ReportFocus, WorkstreamState, WorkstreamTurnState
from .analysis import MeetingEvidenceExtractor
from .indexer import (
    MeetingIndexer,
    RecordingAvailable,
    meeting_chat_id,
    pending_occurrences,
)
from .workiq import (
    WORKIQ_ENDPOINT,
    WORKIQ_SCOPE,
    MeetingWorkIQ,
    bound_response,
)

logger = logging.getLogger(__name__)


class MeetingHandlers:
    def __init__(self, agent: AgentApplication[WorkstreamTurnState]) -> None:
        self.agent = agent

    @asynccontextmanager
    async def workiq(self, context: TurnContext) -> AsyncIterator[MeetingWorkIQ]:
        token = await self.agent.auth.exchange_token(
            context, scopes=[WORKIQ_SCOPE], auth_handler_id="AGENTIC",
        )
        if not token.token or not context.activity.get_agentic_user():
            raise WorkIQAuthorizationError(
                "Agent-user Work IQ authorization is unavailable."
            )
        async with httpx.AsyncClient(
            headers={
                "Authorization": f"Bearer {token.token}",
                "Accept-Encoding": "identity",
            },
            timeout=30,
            follow_redirects=False,
            event_hooks={"response": [bound_response]},
        ) as client:
            async with streamable_http_client(
                WORKIQ_ENDPOINT, http_client=client,
            ) as (read, write, _):
                async with ClientSession(
                    read, write, read_timeout_seconds=timedelta(seconds=30),
                ) as session:
                    await session.initialize()
                    yield MeetingWorkIQ(session)

    @asynccontextmanager
    async def indexer(
        self, context: TurnContext, turn: WorkstreamTurnState,
    ) -> AsyncIterator[tuple[MeetingIndexer, WorkstreamState]]:
        state = await _load_state(context, turn)
        before = state.model_copy(deep=True)
        try:
            async with self.workiq(context) as workiq:
                async with project_clients() as (_, model):
                    yield MeetingIndexer(
                        state,
                        workiq,
                        MeetingEvidenceExtractor(model, _settings()[1]),
                    ), state
        except Exception:
            # Keep the call and meeting bindings this turn already verified.
            try:
                await _save_meeting_changes(context, turn, before, state)
            except Exception as save_error:
                logger.warning(
                    "Could not save meeting changes after a failed turn (%s)",
                    type(save_error).__name__,
                )
            raise
        await _save_meeting_changes(context, turn, before, state)

    async def start(
        self, context: TeamsTurnContext, turn: WorkstreamTurnState,
        event: MeetingStartEventValue,
    ) -> None:
        state = await _load_state(context, turn)
        before = state.model_copy(deep=True)
        await MeetingIndexer(state, None, None).start(
            event,
            meeting_chat_id(context.activity, event),
        )
        await _save_meeting_changes(context, turn, before, state)

    async def end(
        self, context: TeamsTurnContext, turn: WorkstreamTurnState,
        event: MeetingEndEventValue,
    ) -> None:
        state = await _load_state(context, turn)
        before = state.model_copy(deep=True)
        await MeetingIndexer(state, None, None).end(
            event,
            meeting_chat_id(context.activity, event),
        )
        await _save_meeting_changes(context, turn, before, state)

    async def recording(
        self, context: TurnContext, turn: WorkstreamTurnState,
    ) -> None:
        signal = RecordingAvailable.from_activity(context.activity)
        if signal is None:
            raise ValueError("Expected a transcript-ready notification.")
        async with self.indexer(context, turn) as (indexer, _):
            await indexer.recording_available(signal)


async def _prepare_report(
    context: TurnContext,
    turn: WorkstreamTurnState,
    before: WorkstreamState,
    state: WorkstreamState,
    model: AsyncOpenAI,
    *,
    meetings: MeetingHandlers | None,
    window: ReportWindow,
    focus: ReportFocus = "full",
) -> GeneratedReport:
    pending = pending_occurrences(
        state,
        start=window.start,
        end=window.end,
    )
    if pending:
        if meetings is None:
            raise RuntimeError("Meeting refresh is unavailable.")
        async with meetings.workiq(context) as workiq:
            await MeetingIndexer(
                state,
                workiq,
                MeetingEvidenceExtractor(model, _settings()[1]),
            ).refresh_pending(pending)
    builder = ReportBuilder(model, _settings()[1])
    report = await builder.build(state, window=window, focus=focus)
    saved = await _save_meeting_changes(context, turn, before, state, write=False)
    # Send only evidence the saved notes will keep; the caller saves after this.
    if saved is not None and any(
        saved.meeting_evidence.get(key) != item
        for key, item in state.meeting_evidence.items()
        if window.start <= item.ended_at < window.end
    ):
        report = await builder.build(saved, window=window, focus=focus)
    return report
