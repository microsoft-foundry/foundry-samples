"""Hosted routine request and delivery handlers."""

from __future__ import annotations

import logging

from microsoft_agents.hosting.core import TurnContext

from ..common import (
    _load_state,
    _save_meeting_changes,
    _save_schedule,
    _scope_lock,
    _settings,
    _utc_now,
    deployed_agent_name,
    project_clients,
)
from ..meetings.handlers import MeetingHandlers, _prepare_report
from ..reports import resolve_report_window
from ..state import (
    OneTimeSchedule,
    WeeklySchedule,
    WorkstreamTurnState,
)
from .client import (
    RoutineOutcome,
    RoutineScope,
    RoutineSpec,
    build_scope,
    build_spec,
    build_timer_spec,
    list_owned_routines,
    status,
    validate_delivery,
)

logger = logging.getLogger(__name__)


def _routine_scope(context: TurnContext) -> RoutineScope:
    _, _, blueprint_id, tenant_id = _settings()
    return build_scope(
        context,
        agent_name=deployed_agent_name(),
        blueprint_id=blueprint_id,
        tenant_id=tenant_id,
    )


def _routine_spec(
    context: TurnContext, schedule: WeeklySchedule | OneTimeSchedule,
) -> tuple[RoutineScope, RoutineSpec]:
    scope = _routine_scope(context)
    if isinstance(schedule, OneTimeSchedule):
        return scope, build_timer_spec(
            scope,
            at=schedule.at,
            time_zone=schedule.time_zone,
            report_period=schedule.report_period,
            focus=schedule.focus,
        )
    return scope, build_spec(
        scope,
        cron=schedule.cron,
        time_zone=schedule.time_zone,
        report_period=schedule.report_period,
        focus=schedule.focus,
    )


async def handle_routine(
    context: TurnContext,
    turn: WorkstreamTurnState,
    *,
    meetings: MeetingHandlers,
) -> None:
    observed_at = _utc_now()
    scope = _routine_scope(context)
    async with _scope_lock(scope.scope_hash):
        state = await _load_state(context, turn)
    before = state.model_copy(deep=True)
    schedule = state.schedules.get(scope.scope_hash)
    async with project_clients() as (project, model):
        if schedule is None:
            owned = await list_owned_routines(
                project.beta.routines,
                scope,
                now=observed_at,
            )
            if (
                owned.failed
                or owned.conflict
                or len(owned.active) != 1
                or owned.active[0].cron is None
            ):
                logger.warning(
                    "Ignoring report routine without one recoverable recurring schedule."
                )
                return
            spec = owned.active[0]
            schedule = WeeklySchedule(
                cron=spec.cron,
                time_zone=spec.time_zone,
                summary="Scheduled update",
                report_period=spec.report_period,
                focus=spec.focus,
            )
        else:
            _, expected_spec = _routine_spec(context, schedule)
            spec = expected_spec
            if isinstance(schedule, WeeklySchedule):
                owned = await list_owned_routines(
                    project.beta.routines,
                    scope,
                    now=observed_at,
                )
                if (
                    not owned.failed
                    and not owned.conflict
                    and len(owned.active) == 1
                    and owned.active[0].cron is not None
                    and owned.active[0].schedule_hash
                    == expected_spec.schedule_hash
                ):
                    spec = owned.active[0]
        try:
            period_end = validate_delivery(
                context, scope=scope, spec=spec, observed_at=observed_at,
            )
        except ValueError as error:
            logger.warning(
                "Ignoring invalid report routine event (%s).",
                type(error).__name__,
            )
            return
        window = resolve_report_window(
            schedule.report_period,
            reference=period_end,
            time_zone=schedule.time_zone,
        )
        if (
            not isinstance(schedule, OneTimeSchedule)
            and await status(project.beta.routines, scope, spec)
            is not RoutineOutcome.ALREADY_ENABLED
        ):
            logger.warning("Ignoring report event without an enabled owned schedule.")
            return
        report = await _prepare_report(
            context, turn, before, state, model, meetings=meetings,
            window=window, focus=schedule.focus,
        )
    await _save_meeting_changes(context, turn, before, state)
    await context.send_activity(report.markdown)
    if isinstance(schedule, OneTimeSchedule):
        await _save_schedule(
            context,
            turn,
            scope.scope_hash,
            None,
            expected=schedule,
        )
