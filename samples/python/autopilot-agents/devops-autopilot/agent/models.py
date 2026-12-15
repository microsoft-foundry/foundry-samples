from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from dataclasses import dataclass
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

PositiveInt = Annotated[int, Field(strict=True, gt=0)]
ShortText = Annotated[str, Field(strict=True, min_length=1, max_length=512)]
MAX_BOARD_URL_LENGTH = 2048


class Contract(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


UPN_PATTERN = (r"[A-Za-z0-9][A-Za-z0-9._%+'-]{0,63}@[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
               r"(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)+")


def is_upn(value: object) -> bool:
    return isinstance(value, str) and len(value) <= 320 and re.fullmatch(UPN_PATTERN, value) is not None


class MutableFields(Contract):
    title: Annotated[str, Field(min_length=1, max_length=256)] | None = None
    description: Annotated[str, Field(min_length=1, max_length=8000)] | None = None
    acceptance: Annotated[str, Field(min_length=1, max_length=4000)] | None = None
    priority: Annotated[int, Field(strict=True, ge=1, le=4)] | None = None


SpeechAct = Literal["action_request", "question", "advice", "hypothetical", "negation", "quoted", "unclear"]
AnswerPurpose = Literal["general", "clarify", "unsupported", "nonaction"]
IdentityText = Annotated[str, Field(min_length=3, max_length=320)]


class Answer(Contract):
    kind: Literal["answer"]
    purpose: AnswerPurpose
    text: Annotated[str, Field(min_length=1, max_length=1000)]

    @model_validator(mode="after")
    def nonblank(self) -> Answer:
        if (not self.text.strip() or any(unicodedata.category(char).startswith("C")
                                        and char not in "\n\t" for char in self.text)):
            raise ValueError("An answer must be nonblank text without control characters.")
        return self


class CreateFields(MutableFields):
    title: Annotated[str, Field(min_length=1, max_length=256)]


class ReadItems(Contract):
    action: Literal["items"]
    target_id: PositiveInt | None = None
    expected_type: ShortText | None = None


class ReadTitle(Contract):
    action: Literal["title"]
    title: Annotated[str, Field(min_length=1, max_length=256)]


class ReadAssignee(Contract):
    action: Literal["assignee"]
    assignee: IdentityText


class ReadHistory(Contract):
    action: Literal["history"]
    target_id: PositiveInt
    field: Literal["all", "state"] = "all"
    state_filter: Annotated[str, Field(min_length=1, max_length=128)] | None = None
    expected_type: ShortText | None = None


class ReadComments(Contract):
    action: Literal["comments"]
    target_id: PositiveInt
    expected_type: ShortText | None = None


class ReadInfo(Contract):
    action: Literal["info"]
    topic: Literal["connection", "columns", "setup", "disconnect", "capabilities", "permissions"]


class ReadRequest(Contract):
    kind: Literal["read"]
    speech_act: SpeechAct
    request: ReadItems | ReadTitle | ReadAssignee | ReadHistory | ReadComments | ReadInfo

class CreateRequest(Contract):
    kind: Literal["create"]
    speech_act: SpeechAct
    fields: CreateFields
    work_item_type: ShortText | None = None
    assignee: IdentityText | None = None


class ChangeFields(Contract):
    action: Literal["fields"]
    target_id: PositiveInt | None
    fields: MutableFields
    expected_type: ShortText | None = None


class ChangeColumn(Contract):
    action: Literal["column"]
    target_id: PositiveInt | None
    column: ShortText
    part: Literal["doing", "done"] | None = None
    expected_type: ShortText | None = None


class ChangeAssignee(Contract):
    action: Literal["assign"]
    target_id: PositiveInt | None
    assignee: IdentityText
    expected_type: ShortText | None = None


class ClearAssignee(Contract):
    action: Literal["unassign"]
    target_id: PositiveInt | None
    expected_type: ShortText | None = None


class AddComment(Contract):
    action: Literal["comment"]
    target_id: PositiveInt | None
    text: Annotated[str, Field(min_length=1, max_length=4000)]
    expected_type: ShortText | None = None


class ChangeRequest(Contract):
    kind: Literal["change"]
    speech_act: SpeechAct
    request: ChangeFields | ChangeColumn | ChangeAssignee | ClearAssignee | AddComment


class LifecycleRequest(Contract):
    kind: Literal["lifecycle"]
    speech_act: SpeechAct
    action: Literal["delete", "restore"]
    target_id: PositiveInt
    expected_type: ShortText | None = None


class ConnectBoard(Contract):
    action: Literal["connect"]
    board_url: Annotated[str, Field(min_length=1, max_length=MAX_BOARD_URL_LENGTH)] | None


class DisconnectBoard(Contract):
    action: Literal["disconnect"]


class ConnectionRequest(Contract):
    kind: Literal["connection"]
    speech_act: SpeechAct
    request: ConnectBoard | DisconnectBoard


class ModelInterpretation(Contract):
    result: Answer | ReadRequest | CreateRequest | ChangeRequest | LifecycleRequest | ConnectionRequest

Intent = Answer | ReadRequest | CreateRequest | ChangeRequest | LifecycleRequest | ConnectionRequest


class AssignedIdentity(Contract):
    id: Annotated[str, Field(min_length=36, max_length=36)]
    unique_name: Annotated[str, Field(min_length=3, max_length=320)]


class Item(Contract):
    id: PositiveInt
    revision: PositiveInt
    item_type: ShortText
    title: Annotated[str, Field(min_length=1, max_length=256)]
    description: Annotated[str, Field(max_length=8000)] = ""
    acceptance: Annotated[str, Field(max_length=4000)] = ""
    state: Annotated[str, Field(min_length=1, max_length=128)]
    area: ShortText
    iteration: ShortText
    priority: Annotated[int, Field(strict=True, ge=1, le=4)] | None = None
    url: str
    field_names: list[str] = Field(default_factory=list)
    board_fields: dict[str, str | bool] = Field(default_factory=dict, max_length=3)
    assignee: AssignedIdentity | None = None
    assignment_known: bool = False


class MutationResult(Contract):
    id: PositiveInt
    revision: PositiveInt
    url: str
    assignee: AssignedIdentity | None = None


class Reply(Contract):
    text: str
    effect: Literal["none", "confirmed", "unknown"] = "none"
    text_format: Literal["markdown", "xml"] = "markdown"


@dataclass(frozen=True)
class Scope:
    organization: str
    project: str
    team: str
    backlog: str
    item_type: str | None = None
    max_items: int = 250
    area: str | None = None
    iteration: str | None = None
    root_iteration_id: str | None = None
    item_types: tuple[str, ...] = ()

    @property
    def allowed_types(self) -> tuple[str, ...]:
        return self.item_types or ((self.item_type,) if self.item_type else ())

    def creation_type(self, requested: str | None = None) -> str:
        matches = [kind for kind in self.allowed_types if requested is not None and kind.casefold() == requested.casefold()]
        selected = (matches[0] if len(matches) == 1 else None) if requested is not None else (
            self.item_type or (self.allowed_types[0] if len(self.allowed_types) == 1 else None))
        if selected is None or selected not in self.allowed_types:
            raise ValueError("Choose one included work-item type; this backlog has no unambiguous default.")
        return selected

@dataclass(frozen=True)
class Caller:
    actor: str
    tenant: str
    instance: str
    conversation: str
    activity: str
    agent_user_id: str | None = None

    def binding(self) -> str:
        return digest([self.actor.casefold(), self.tenant.casefold(), self.instance.casefold(),
                       self.conversation])

    @property
    def operation(self) -> str:
        return digest(self.activity)


def digest(value: object) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
