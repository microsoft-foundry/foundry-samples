"""Owned report routine construction, validation, and readback."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from enum import Enum
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from azure.core.exceptions import (
    HttpResponseError,
    ResourceNotFoundError,
    ServiceRequestError,
    ServiceResponseError,
)
from microsoft_agents.hosting.core import TurnContext

from ..state import ReportPeriod, default_report_period

logger = logging.getLogger(__name__)
REPORT_EVENT = "application/vnd.microsoft.workstreamReport.v1"
ROUTINE_PREFIX = "workstream-report-v1"
OWNER_PREFIX = "workstream-manager:weekly-report:v1"
TIMEOUT_SECONDS = 30
REPORT_FOCUSES = {"full", "decisions", "follow_ups", "risks", "progress"}
ROUTINE_ERRORS = (
    HttpResponseError,
    ServiceRequestError,
    ServiceResponseError,
    TimeoutError,
)
_COMMON_READ_ONLY_METADATA_KEYS = frozenset(
    {
        "id",
        "etag",
        "created_at",
        "updated_at",
        "provisioning_state",
        "system_data",
        "createdAt",
        "updatedAt",
        "provisioningState",
        "systemData",
    }
)
_TRIGGER_READ_ONLY_METADATA_KEYS = _COMMON_READ_ONLY_METADATA_KEYS | {"name"}
_ACTION_READ_ONLY_METADATA_KEYS = _COMMON_READ_ONLY_METADATA_KEYS


class RoutineOutcome(str, Enum):
    CREATED = "created"
    ALREADY_ENABLED = "already_enabled"
    REENABLED = "reenabled"
    DISABLED = "disabled"
    NOT_FOUND = "not_found"
    DIFFERENT_ACTIVE = "different_active"
    CONFLICT = "conflict"
    FAILED = "failed"
    UNCERTAIN = "uncertain"


@dataclass(frozen=True)
class RoutineScope:
    scope_hash: str
    agent_name: str
    blueprint_id: str
    tenant_id: str
    conversation_id: str
    agentic_user_id: str
    agentic_app_id: str
    routing_activity: dict[str, object]


@dataclass(frozen=True)
class RoutineSpec:
    name: str
    description: str
    body: dict[str, object]
    cron: str | None
    at: datetime | None
    time_zone: str
    report_period: ReportPeriod
    focus: str
    scope_hash: str
    schedule_hash: str


@dataclass(frozen=True)
class OwnedRoutineState:
    active: tuple[RoutineSpec, ...]
    disabled: tuple[RoutineSpec, ...] = ()
    conflict: bool = False
    failed: bool = False


def _value(item: object, key: str) -> object:
    if isinstance(item, Mapping):
        return item.get(key)
    return getattr(item, key, None)


def _plain(value: object) -> object:
    if hasattr(value, "as_dict"):
        return _plain(value.as_dict())
    if hasattr(value, "model_dump"):
        return _plain(value.model_dump(mode="json", by_alias=True, exclude_none=True))
    if isinstance(value, Mapping):
        return {key: _plain(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_plain(item) for item in value]
    return value


def _channel(activity: object) -> str | None:
    value = _value(activity, "channel_id")
    return _value(value, "channel") if not isinstance(value, str) else value


def build_scope(
    context: TurnContext, *, agent_name: str, blueprint_id: str, tenant_id: str,
) -> RoutineScope:
    agent_name = agent_name.strip()
    blueprint_id = blueprint_id.strip()
    if not agent_name or not blueprint_id:
        raise ValueError("Authenticated personal-chat routing is incomplete.")
    activity = context.activity
    sender, recipient, conversation = (
        activity.from_property, activity.recipient, activity.conversation,
    )
    values = {
        "channel": _channel(activity),
        "service_url": activity.service_url,
        "sender_id": _value(sender, "id"),
        "sender_aad": _value(sender, "aad_object_id"),
        "recipient_id": _value(recipient, "id"),
        "recipient_role": _value(recipient, "role"),
        "agentic_user": _value(recipient, "agentic_user_id"),
        "agentic_app": _value(recipient, "agentic_app_id"),
        "recipient_tenant": _value(recipient, "tenant_id"),
        "conversation_id": _value(conversation, "id"),
        "conversation_type": _value(conversation, "conversation_type"),
        "conversation_tenant": _value(conversation, "tenant_id"),
    }
    if any(not value for value in values.values()):
        raise ValueError("Authenticated personal-chat routing is incomplete.")
    if values["channel"] != "msteams" or values["conversation_type"] != "personal":
        raise ValueError("Weekly report routines require a personal Teams chat.")
    if values["recipient_role"] != "agenticUser":
        raise ValueError("The recipient is not an agentic user.")
    if len({
        tenant_id.casefold(),
        str(values["recipient_tenant"]).casefold(),
        str(values["conversation_tenant"]).casefold(),
    }) != 1:
        raise ValueError("The activity tenant does not match the hosted tenant.")
    scope_hash = hashlib.sha256("\x1f".join(str(value).casefold() for value in (
        tenant_id, values["agentic_app"], values["agentic_user"],
        values["sender_aad"], values["conversation_id"],
    )).encode()).hexdigest()
    routing = {
        "channelId": values["channel"],
        "serviceUrl": values["service_url"],
        "from": {"id": values["sender_id"], "aadObjectId": values["sender_aad"]},
        "recipient": {
            "id": values["recipient_id"],
            "role": values["recipient_role"],
            "agenticAppId": values["agentic_app"],
            "agenticUserId": values["agentic_user"],
            "tenantId": values["recipient_tenant"],
        },
        "conversation": {
            "id": values["conversation_id"],
            "conversationType": values["conversation_type"],
            "tenantId": values["conversation_tenant"],
        },
    }
    return RoutineScope(
        scope_hash, agent_name, blueprint_id, tenant_id,
        str(values["conversation_id"]), str(values["agentic_user"]),
        str(values["agentic_app"]), routing,
    )


def build_spec(
    scope: RoutineScope, *, cron: str, time_zone: str,
    report_period: ReportPeriod | str | dict[str, object] | None = None,
    focus: str = "full",
) -> RoutineSpec:
    return _build_spec(
        scope,
        cron=cron,
        at=None,
        time_zone=time_zone,
        report_period=(
            default_report_period()
            if report_period is None
            else report_period
        ),
        focus=focus,
    )


def build_timer_spec(
    scope: RoutineScope, *, at: datetime, time_zone: str,
    report_period: ReportPeriod | str | dict[str, object] | None = None,
    focus: str = "full",
) -> RoutineSpec:
    if at.utcoffset() != timedelta(0):
        raise ValueError("Timer instant must be aware UTC.")
    return _build_spec(
        scope,
        cron=None,
        at=at.replace(microsecond=0),
        time_zone=time_zone,
        report_period=(
            default_report_period()
            if report_period is None
            else report_period
        ),
        focus=focus,
    )


def _build_spec(
    scope: RoutineScope, *, cron: str | None, at: datetime | None,
    time_zone: str,
    report_period: ReportPeriod | str | dict[str, object],
    focus: str,
) -> RoutineSpec:
    if (cron is None) == (at is None):
        raise ValueError("Exactly one report routine trigger is required.")
    if cron is not None:
        cron = validate_recurring_cron(cron)
    elif at is None or at.utcoffset() != timedelta(0):
        raise ValueError("Timer instant must be aware UTC.")
    try:
        ZoneInfo(time_zone)
    except (OSError, ValueError, ZoneInfoNotFoundError) as error:
        raise ValueError("A named IANA timezone is required.") from error
    report_period = ReportPeriod.model_validate(report_period)
    if focus not in REPORT_FOCUSES:
        raise ValueError("Unsupported report focus.")
    identity = (
        f"{cron}\x1f{time_zone}"
        if cron is not None
        else f"timer\x1f{at.astimezone(timezone.utc).isoformat()}\x1f{time_zone}"
    )
    if report_period != default_report_period():
        period_identity = (
            f"rolling_days:{report_period.days}"
            if report_period.kind == "rolling_days"
            else report_period.kind
        )
        identity = f"{identity}\x1f{period_identity}"
    if focus != "full":
        identity = f"{identity}\x1f{focus}"
    schedule_hash = hashlib.sha256(identity.encode()).hexdigest()
    name = f"{ROUTINE_PREFIX}-{scope.scope_hash[:20]}-{schedule_hash[:16]}"
    description = f"{OWNER_PREFIX}:{scope.scope_hash}:{schedule_hash}"
    value = {
        "version": 1,
        "scopeHash": scope.scope_hash,
        "scheduleHash": schedule_hash,
        "routineName": name,
        "timeZone": time_zone,
    }
    if report_period != default_report_period():
        value["reportPeriod"] = report_period.kind
        if report_period.kind == "rolling_days":
            value["rollingDays"] = report_period.days
    if focus != "full":
        value["reportFocus"] = focus
    activity = {
        **scope.routing_activity,
        "type": "event",
        "name": REPORT_EVENT,
        "value": value,
    }
    trigger_name, trigger = (
        "weekly-report",
        {
            "type": "schedule",
            "cron_expression": cron,
            "time_zone": time_zone,
        },
    ) if cron is not None else (
        "delivery", {
            "type": "timer",
            "at": at.astimezone(timezone.utc),
            "time_zone": "UTC",
        },
    )
    body = {
        "description": description,
        "enabled": True,
        "triggers": {
            trigger_name: trigger,
        },
        "action": {
            "type": "invoke_agent_activityprotocol_api",
            "agent_name": scope.agent_name,
            "input": activity,
            "conversation_id": scope.conversation_id,
            "agentic_user_id": scope.agentic_user_id,
            "agentic_app_id": scope.agentic_app_id,
            "agentic_app_blueprint_id": scope.blueprint_id,
            "tenant_id": scope.tenant_id,
        },
    }
    return RoutineSpec(
        name, description, body, cron, at, time_zone, report_period, focus,
        scope.scope_hash, schedule_hash,
    )


def routine_matches(routine: object, spec: RoutineSpec) -> bool:
    actual = _plain(routine)
    if (
        _value(actual, "name") != spec.name
        or _value(actual, "description") != spec.description
    ):
        return False
    triggers, action = _value(actual, "triggers"), _value(actual, "action")
    expected_triggers = spec.body["triggers"]
    if not isinstance(triggers, Mapping) or set(triggers) != set(expected_triggers):
        return False
    trigger_name = next(iter(expected_triggers))
    expected_trigger = expected_triggers[trigger_name]
    actual_trigger = triggers[trigger_name]
    if (
        trigger_name == "weekly-report"
        and isinstance(actual_trigger, Mapping)
        and _recurring_zones_equal(
            _value(actual_trigger, "time_zone"),
            _value(expected_trigger, "time_zone"),
        )
    ):
        actual_trigger = {
            **actual_trigger,
            "time_zone": _value(expected_trigger, "time_zone"),
        }
    return (
        _matches_owned_mapping(
            actual_trigger,
            expected_trigger,
            allowed_extra_keys=_TRIGGER_READ_ONLY_METADATA_KEYS,
        )
        and _matches_owned_mapping(
            _action_for_comparison(action),
            _action_for_comparison(spec.body["action"]),
            allowed_extra_keys=_ACTION_READ_ONLY_METADATA_KEYS,
        )
    )


def _action_for_comparison(action: object) -> object:
    value = _plain(action)
    if not isinstance(value, Mapping):
        return value
    activity = value.get("input")
    if not isinstance(activity, Mapping):
        return value
    comparable = dict(activity)
    for key in ("from", "recipient", "conversation"):
        identity = comparable.get(key)
        if isinstance(identity, Mapping):
            comparable[key] = {
                field: item
                for field, item in identity.items()
                if field != "name"
            }
    return {**value, "input": comparable}


def _matches_owned_mapping(
    actual: object,
    expected: object,
    *,
    allowed_extra_keys: frozenset[str],
) -> bool:
    actual_value = _plain(actual)
    expected_value = _plain(expected)
    if not isinstance(actual_value, Mapping) or not isinstance(
        expected_value, Mapping,
    ):
        return False
    actual_keys = set(actual_value)
    expected_keys = set(expected_value)
    if not expected_keys.issubset(actual_keys):
        return False
    if not (actual_keys - expected_keys).issubset(allowed_extra_keys):
        return False
    return all(
        _matches_exact(actual_value[key], expected_item)
        for key, expected_item in expected_value.items()
    )


def _matches_exact(actual: object, expected: object) -> bool:
    actual_value = _plain(actual)
    expected_value = _plain(expected)
    if isinstance(expected_value, datetime):
        return _as_datetime(actual_value) == expected_value.astimezone(
            timezone.utc,
        )
    if isinstance(expected_value, Mapping):
        return (
            isinstance(actual_value, Mapping)
            and set(actual_value) == set(expected_value)
            and all(
                _matches_exact(actual_value[key], expected_item)
                for key, expected_item in expected_value.items()
            )
        )
    if isinstance(expected_value, list):
        return (
            isinstance(actual_value, list)
            and len(actual_value) == len(expected_value)
            and all(
                _matches_exact(actual_item, expected_item)
                for actual_item, expected_item in zip(
                    actual_value, expected_value,
                )
            )
        )
    return actual_value == expected_value


async def _get(routines: object, name: str) -> object | None:
    try:
        return await asyncio.wait_for(routines.get(name), TIMEOUT_SECONDS)
    except ResourceNotFoundError:
        return None


def _owned_name(scope: RoutineScope, name: object) -> bool:
    prefix = f"{ROUTINE_PREFIX}-{scope.scope_hash[:20]}-"
    return isinstance(name, str) and name.startswith(prefix)


def _spec_from_routine(routine: object, scope: RoutineScope) -> RoutineSpec | None:
    name = _value(routine, "name")
    if not _owned_name(scope, name):
        return None
    triggers = _plain(_value(routine, "triggers"))
    if not isinstance(triggers, Mapping) or len(triggers) != 1:
        return None
    trigger_name, trigger = next(iter(triggers.items()))
    action = _plain(_value(routine, "action"))
    trigger_type = _value(trigger, "type")
    cron = _value(trigger, "cron_expression")
    trigger_zone = _value(trigger, "time_zone")
    at = _as_datetime(_value(trigger, "at"))
    time_zone = _value(_value(_value(action, "input"), "value"), "timeZone")
    payload = _value(_value(action, "input"), "value")
    raw_period = _value(payload, "reportPeriod")
    raw_days = _value(payload, "rollingDays")
    report_period: ReportPeriod | str | dict[str, object]
    if raw_period == "rolling_days":
        report_period = {"kind": "rolling_days", "days": raw_days}
    else:
        report_period = raw_period or default_report_period()
    focus = (
        _value(_value(_value(action, "input"), "value"), "reportFocus")
        or "full"
    )
    if (
        trigger_type not in {"schedule", "timer"}
        or trigger_name != (
            "weekly-report" if trigger_type == "schedule" else "delivery"
        )
        or not isinstance(time_zone, str)
        or (
            trigger_type == "schedule"
            and (
                not isinstance(cron, str)
                or not _recurring_zones_equal(trigger_zone, time_zone)
            )
        )
        or (
            trigger_type == "timer"
            and (at is None or trigger_zone != "UTC")
        )
    ):
        return None
    try:
        spec = _build_spec(
            scope,
            cron=cron if trigger_type == "schedule" else None,
            at=at if trigger_type == "timer" else None,
            time_zone=time_zone,
            report_period=report_period,
            focus=str(focus),
        )
    except ValueError:
        return None
    return spec if routine_matches(routine, spec) else None


async def list_owned_routines(
    routines: object, scope: RoutineScope, *, now: datetime | None = None,
) -> OwnedRoutineState:
    active: list[RoutineSpec] = []
    disabled: list[RoutineSpec] = []
    conflict = False
    observed_at = now or datetime.now(timezone.utc)
    try:
        async with asyncio.timeout(TIMEOUT_SECONDS):
            async for routine in routines.list():
                if not _owned_name(scope, _value(routine, "name")):
                    continue
                candidate = _spec_from_routine(routine, scope)
                if candidate is None:
                    conflict = True
                    continue
                enabled = _value(routine, "enabled")
                if (
                    enabled is True
                    and (
                        candidate.at is None
                        or candidate.at > observed_at
                    )
                ):
                    active.append(candidate)
                elif enabled is True and candidate.at is not None:
                    continue
                elif enabled is False:
                    disabled.append(candidate)
                else:
                    conflict = True
    except ROUTINE_ERRORS as error:
        logger.error(
            "Routine scope lookup failed (%s, HTTP %s).",
            type(error).__name__,
            getattr(error, "status_code", None),
        )
        return OwnedRoutineState((), failed=True)
    return OwnedRoutineState(
        tuple(active), tuple(disabled), conflict=conflict,
    )


async def _ensure_exact_enabled(
    routines: object, spec: RoutineSpec,
) -> RoutineOutcome:
    try:
        current = await _get(routines, spec.name)
    except ROUTINE_ERRORS as error:
        logger.error(
            "Routine start lookup failed (%s, HTTP %s).",
            type(error).__name__,
            getattr(error, "status_code", None),
        )
        return RoutineOutcome.FAILED
    created_from_absence = current is None
    if current is not None:
        if not routine_matches(current, spec):
            return RoutineOutcome.CONFLICT
        if _value(current, "enabled") is True:
            return RoutineOutcome.ALREADY_ENABLED
        if _value(current, "enabled") is not False:
            return RoutineOutcome.CONFLICT
        operation = routines.enable(spec.name, retry_total=0)
        success = RoutineOutcome.REENABLED
    else:
        operation = routines.create_or_update(
            spec.name, spec.body, retry_total=0,
        )
        success = RoutineOutcome.CREATED
    error: BaseException | None = None
    try:
        await asyncio.wait_for(operation, TIMEOUT_SECONDS)
    except ROUTINE_ERRORS as caught:
        error = caught
        if current is not None:
            logger.error(
                "Routine enable failed (%s, HTTP %s).",
                type(caught).__name__,
                getattr(caught, "status_code", None),
            )
        else:
            logger.error(
                "Routine creation failed (%s, HTTP %s).",
                type(caught).__name__,
                getattr(caught, "status_code", None),
            )
    try:
        readback = await _get(routines, spec.name)
    except ROUTINE_ERRORS as caught:
        if current is not None:
            logger.error(
                "Routine enable readback failed (%s, HTTP %s).",
                type(caught).__name__,
                getattr(caught, "status_code", None),
            )
        else:
            logger.error(
                "Routine creation readback failed (%s, HTTP %s).",
                type(caught).__name__,
                getattr(caught, "status_code", None),
            )
        return RoutineOutcome.UNCERTAIN
    if readback is None:
        return _error_outcome(error)
    if not routine_matches(readback, spec):
        return RoutineOutcome.CONFLICT
    enabled = _value(readback, "enabled")
    if enabled is True:
        return success
    if enabled is not False:
        return RoutineOutcome.CONFLICT
    if created_from_absence:
        return RoutineOutcome.UNCERTAIN
    return _error_outcome(error)


async def _disable_exact(
    routines: object, spec: RoutineSpec,
) -> RoutineOutcome:
    try:
        current = await _get(routines, spec.name)
    except ROUTINE_ERRORS as error:
        logger.error(
            "Routine stop lookup failed (%s, HTTP %s).",
            type(error).__name__,
            getattr(error, "status_code", None),
        )
        return RoutineOutcome.FAILED
    if current is None:
        return RoutineOutcome.NOT_FOUND
    if not routine_matches(current, spec):
        return RoutineOutcome.CONFLICT
    if _value(current, "enabled") is False:
        return RoutineOutcome.DISABLED
    if _value(current, "enabled") is not True:
        return RoutineOutcome.CONFLICT
    error: BaseException | None = None
    try:
        await asyncio.wait_for(
            routines.disable(spec.name, retry_total=0),
            TIMEOUT_SECONDS,
        )
    except ROUTINE_ERRORS as caught:
        error = caught
        logger.error(
            "Routine disable failed (%s, HTTP %s).",
            type(caught).__name__,
            getattr(caught, "status_code", None),
        )
    try:
        readback = await _get(routines, spec.name)
    except ROUTINE_ERRORS as caught:
        logger.error(
            "Routine disable readback failed (%s, HTTP %s).",
            type(caught).__name__,
            getattr(caught, "status_code", None),
        )
        return RoutineOutcome.UNCERTAIN
    if readback is None:
        return RoutineOutcome.DISABLED
    if not routine_matches(readback, spec):
        return RoutineOutcome.CONFLICT
    enabled = _value(readback, "enabled")
    if enabled is False:
        return RoutineOutcome.DISABLED
    if enabled is not True:
        return RoutineOutcome.CONFLICT
    return _error_outcome(error)


async def ensure_enabled(
    routines: object, scope: RoutineScope, spec: RoutineSpec,
) -> RoutineOutcome:
    state = await list_owned_routines(routines, scope)
    if state.failed:
        return RoutineOutcome.FAILED
    if state.conflict or len(state.active) > 1:
        return RoutineOutcome.CONFLICT
    if not state.active:
        return await _ensure_exact_enabled(routines, spec)
    current = state.active[0]
    if current.schedule_hash == spec.schedule_hash:
        return RoutineOutcome.ALREADY_ENABLED
    return RoutineOutcome.DIFFERENT_ACTIVE


async def disable(
    routines: object, scope: RoutineScope, spec: RoutineSpec | None = None,
) -> RoutineOutcome:
    state = await list_owned_routines(routines, scope)
    if state.failed:
        return RoutineOutcome.FAILED
    if state.conflict or len(state.active) > 1:
        return RoutineOutcome.CONFLICT
    if state.active:
        current = state.active[0]
        if spec is not None and current.schedule_hash != spec.schedule_hash:
            return RoutineOutcome.DIFFERENT_ACTIVE
        return await _disable_exact(routines, current)
    if spec is None:
        return RoutineOutcome.DISABLED if state.disabled else RoutineOutcome.NOT_FOUND
    if any(item.schedule_hash == spec.schedule_hash for item in state.disabled):
        return RoutineOutcome.DISABLED
    return RoutineOutcome.NOT_FOUND


async def status(
    routines: object, scope: RoutineScope, spec: RoutineSpec | None = None,
) -> RoutineOutcome:
    state = await list_owned_routines(routines, scope)
    if state.failed:
        return RoutineOutcome.FAILED
    if state.conflict or len(state.active) > 1:
        return RoutineOutcome.CONFLICT
    if state.active:
        return (
            RoutineOutcome.ALREADY_ENABLED
            if spec is None or state.active[0].schedule_hash == spec.schedule_hash
            else RoutineOutcome.DIFFERENT_ACTIVE
        )
    if spec is None:
        return RoutineOutcome.DISABLED if state.disabled else RoutineOutcome.NOT_FOUND
    if any(item.schedule_hash == spec.schedule_hash for item in state.disabled):
        return RoutineOutcome.DISABLED
    return RoutineOutcome.NOT_FOUND


def validate_recurring_cron(value: str) -> str:
    if len(value.split()) != 5:
        raise ValueError("Cron must have five fields.")
    return value


def _recurring_zones_equal(left: object, right: object) -> bool:
    if left == right:
        return True
    return (
        isinstance(left, str)
        and isinstance(right, str)
        and {left, right} == {"UTC", "Etc/UTC"}
    )


def _is_definitive_rejection(error: BaseException | None) -> bool:
    return (
        isinstance(error, HttpResponseError)
        and error.status_code is not None
        and 400 <= error.status_code < 500
        and error.status_code not in {408, 429}
    )


def _error_outcome(error: BaseException | None) -> RoutineOutcome:
    return (
        RoutineOutcome.FAILED
        if _is_definitive_rejection(error)
        else RoutineOutcome.UNCERTAIN
    )


def _as_datetime(value: object) -> datetime | None:
    if isinstance(value, datetime):
        return (
            value.astimezone(timezone.utc)
            if value.tzinfo is not None else None
        )
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        try:
            return datetime.fromtimestamp(value, timezone.utc)
        except (OverflowError, OSError, ValueError):
            return None
    if isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
        return (
            parsed.astimezone(timezone.utc)
            if parsed.tzinfo is not None else None
        )
    return None


def validate_delivery(
    context: TurnContext, *, scope: RoutineScope, spec: RoutineSpec,
    observed_at: datetime,
) -> datetime:
    activity = context.activity
    if (
        activity.type != "event"
        or _channel(activity) != "msteams"
        or activity.name != REPORT_EVENT
        or not activity.is_agentic_request()
    ):
        raise ValueError("The activity is not a report routine event.")
    actual_scope = build_scope(
        context, agent_name=scope.agent_name,
        blueprint_id=scope.blueprint_id, tenant_id=scope.tenant_id,
    )
    if actual_scope.scope_hash != scope.scope_hash:
        raise ValueError("The routine scope changed.")
    value = activity.value
    expected = spec.body["action"]["input"]["value"]
    if not isinstance(value, Mapping) or json.dumps(value, sort_keys=True) != json.dumps(expected, sort_keys=True):
        raise ValueError("The report routine payload is not owned.")
    timestamp = activity.timestamp
    if timestamp is None:
        timestamp = observed_at
    if not isinstance(timestamp, datetime) or timestamp.tzinfo is None:
        raise ValueError("The routine event lacks an aware timestamp.")
    delivered_at = timestamp.astimezone(timezone.utc)
    if spec.at is not None and delivered_at < spec.at:
        raise ValueError("The one-time report event arrived before its timer.")
    return delivered_at
