"""Instance-scoped native state for workstream evidence and routines."""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from microsoft_agents.hosting.core import (
    AgentState,
    ConversationState,
    Storage,
    TempState,
    TurnContext,
    TurnState,
    UserState,
)
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    field_serializer,
    model_validator,
)

ReportFocus = Literal["full", "decisions", "follow_ups", "risks", "progress"]


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class ReportPeriod(StrictModel):
    kind: Literal[
        "rolling_days",
        "this_week",
        "last_week",
        "today",
        "yesterday",
    ]
    days: int | None = Field(default=None, ge=1, le=31)

    @model_validator(mode="before")
    @classmethod
    def parse_report_period(cls, value: object) -> object:
        if value == "rolling_7_days":
            return {"kind": "rolling_days", "days": 7}
        if isinstance(value, str):
            return {"kind": value, "days": None}
        return value

    @model_validator(mode="after")
    def validate_days(self) -> ReportPeriod:
        if self.kind == "rolling_days" and self.days is None:
            raise ValueError("Rolling report periods require a day count.")
        if self.kind != "rolling_days" and self.days is not None:
            raise ValueError("Calendar report periods cannot include a day count.")
        return self


def default_report_period() -> ReportPeriod:
    return ReportPeriod(kind="rolling_days", days=7)


def _serialize_report_period(period: ReportPeriod) -> str | dict[str, object]:
    if period == default_report_period():
        return "rolling_7_days"
    if period.kind != "rolling_days":
        return period.kind
    return period.model_dump(mode="json")


class MeetingFact(StrictModel):
    kind: Literal["outcome", "decision", "blocker", "action"]
    text: str
    source_id: str
    quote: str


class MeetingEvidence(StrictModel):
    occurrence_id: str
    meeting_id: str
    chat_id: str
    call_id: str | None = None
    started_at: datetime
    ended_at: datetime
    source_url: str
    transcript_ids: list[str] = Field(max_length=8)
    facts: list[MeetingFact] = Field(max_length=40)
    indexed_at: datetime


class MeetingOccurrence(StrictModel):
    occurrence_id: str
    meeting_id: str | None = None
    chat_id: str
    join_url: str
    started_at: datetime
    ended_at: datetime | None = None
    call_id: str | None = None
    source_url: str
    status: Literal["started", "ended", "indexed"] = "started"


class WeeklySchedule(StrictModel):
    kind: Literal["recurring"] = "recurring"
    cron: str
    time_zone: str
    summary: str
    report_period: ReportPeriod = Field(default_factory=default_report_period)
    focus: ReportFocus = "full"

    @field_serializer("report_period")
    def serialize_report_period(self, period: ReportPeriod) -> str | dict[str, object]:
        return _serialize_report_period(period)


class OneTimeSchedule(StrictModel):
    kind: Literal["one_shot"]
    at: datetime
    time_zone: str
    summary: str
    report_period: ReportPeriod = Field(default_factory=default_report_period)
    focus: ReportFocus = "full"

    @field_serializer("report_period")
    def serialize_report_period(self, period: ReportPeriod) -> str | dict[str, object]:
        return _serialize_report_period(period)


class WorkstreamState(StrictModel):
    occurrences: dict[str, MeetingOccurrence] = Field(default_factory=dict)
    meeting_evidence: dict[str, MeetingEvidence] = Field(default_factory=dict)
    schedules: dict[str, WeeklySchedule | OneTimeSchedule] = Field(
        default_factory=dict,
    )


class InstanceState(AgentState):
    """Persist state across chats for one hired agent instance."""

    def __init__(self, storage: Storage) -> None:
        super().__init__(storage, "WorkstreamInstanceState")

    def get_storage_key(self, turn_context: TurnContext, **_: object) -> str:
        activity = turn_context.activity
        tenant_id = activity.get_agentic_tenant_id()
        agent_user_id = activity.get_agentic_user()
        instance_id = activity.get_agentic_instance_id()
        if not all(isinstance(value, str) and value.strip() for value in (
            tenant_id, agent_user_id, instance_id,
        )):
            raise ValueError("Authenticated agent instance identity is required for state.")
        return (
            f"msteams/workstream-instances/{tenant_id.casefold()}/"
            f"{agent_user_id.casefold()}/{instance_id.casefold()}"
        )


class WorkstreamTurnState(TurnState):
    """Turn state with an additional cross-conversation instance scope."""

    @property
    def instance(self) -> InstanceState:
        return self.get_scope(InstanceState)

    async def load(self, context: TurnContext, storage: Storage) -> WorkstreamTurnState:
        self._scopes[ConversationState.__name__] = ConversationState(storage)
        self._scopes[UserState.__name__] = UserState(storage)
        self._scopes[TempState.SCOPE_NAME] = TempState()
        self._scopes[InstanceState.__name__] = InstanceState(storage)
        for scope in self._scopes.values():
            if hasattr(scope, "load"):
                await scope.load(context)
        return self


STATE_KEY = "workstream_v1"

# Earlier builds stored these under the same key. Discard them on read so an
# upgraded instance doesn't fail every turn that loads state.
RETIRED_STATE_KEYS = frozenset({
    "drafts", "weekly_schedule", "devops_operations", "devops_board",
})


def load_workstream_state(turn: WorkstreamTurnState) -> WorkstreamState:
    persisted = turn.instance.get_value(STATE_KEY, dict)
    if isinstance(persisted, dict):
        persisted = {
            key: value for key, value in persisted.items()
            if key not in RETIRED_STATE_KEYS
        }
    return WorkstreamState.model_validate(persisted, strict=False)


def save_workstream_state(turn: WorkstreamTurnState, state: WorkstreamState) -> None:
    turn.instance.set_value(STATE_KEY, state.model_dump(mode="json"))
