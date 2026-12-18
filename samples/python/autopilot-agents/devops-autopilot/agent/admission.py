"""Validate plain current-message values and scoped operation structure."""

from __future__ import annotations

import re
from functools import cached_property
from collections.abc import Sequence

from .models import (
    AddComment, Answer, ChangeAssignee, ChangeColumn, ChangeFields, ChangeRequest, ClearAssignee,
    ConnectionRequest, CreateRequest, Intent, LifecycleRequest, ReadAssignee, ReadComments, ReadHistory,
    ReadInfo, ReadItems, ReadRequest, ReadTitle, UPN_PATTERN, is_upn
)


class AdmissionError(ValueError):
    pass


class ReadAdmissionError(AdmissionError):
    pass


class MissingItemIdError(AdmissionError):
    pass


class PriorityParameterError(AdmissionError):
    pass


class ColumnPartError(AdmissionError):
    pass


class IdentityAdmissionError(AdmissionError):
    pass


class ActionAdmissionError(AdmissionError):
    pass


_FIELD_NAMES = {
    "title": "System.Title", "description": "System.Description",
    "acceptance": "Microsoft.VSTS.Common.AcceptanceCriteria",
    "priority": "Microsoft.VSTS.Common.Priority",
}


def _quotes(message: str) -> list[tuple[int, int]]:
    quote, opening, ranges = None, 0, []
    pairs = {'"': '"', "'": "'", "`": "`", "\u201c": "\u201d", "\u2018": "\u2019"}
    for index, char in enumerate(message):
        backslashes = len(message[:index]) - len(message[:index].rstrip("\\"))
        if backslashes % 2:
            continue
        if (char in {"'", "\u2019"} and index and message[index - 1].isalnum()
                and (quote is None or message[index + 1:index + 2].isalnum())):
            continue
        if quote is None and char in pairs:
            quote, opening = pairs[char], index
        elif quote == char:
            ranges.append((opening, index))
            quote = None
        elif quote is None and char in {"\u201d", "\u2019"}:
            raise AdmissionError("Balance quoted values before requesting a mutation.")
    if quote is not None:
        raise AdmissionError("Balance quoted values before requesting a mutation.")
    return ranges


def _literal_values(intent: Intent) -> list[str]:
    request = intent.request if isinstance(intent, (ReadRequest, ChangeRequest)) else intent
    fields = request.fields if isinstance(request, (CreateRequest, ChangeFields)) else None
    values = ([fields.title, fields.description, fields.acceptance] if fields is not None else [])
    if isinstance(request, CreateRequest):
        values.append(request.assignee)
    elif isinstance(request, (ReadTitle, ReadAssignee, ChangeAssignee)):
        values.append(request.title if isinstance(request, ReadTitle) else request.assignee)
    elif isinstance(request, ReadHistory):
        values.append(request.state_filter)
    elif isinstance(request, ChangeColumn):
        values.append(request.column)
    elif isinstance(request, AddComment):
        values.append(request.text)
    return [value for value in values if value is not None]

def _literal_bounds(message: str, start: int, end: int) -> tuple[int, int]:
    pairs = {"(": ")", "[": "]", "<": ">", '"': '"', "'": "'", "`": "`",
             "\u201c": "\u201d", "\u2018": "\u2019"}
    while start and end < len(message) and pairs.get(message[start - 1]) == message[end]:
        start, end = start - 1, end + 1
    return start, end

class LiteralSourceValidator:
    def __init__(self, message: str, values: list[str], expected_type: str | None, *, unwrap: bool):
        self.text, self.values = message, values
        wrapped = message.strip()
        pairs = {'"': '"', "'": "'", "`": "`", "\u201c": "\u201d", "\u2018": "\u2019"}
        if (unwrap and "\r" not in message and "\n" not in message and len(wrapped) >= 2
                and pairs.get(wrapped[0]) == wrapped[-1]
                and (len(wrapped) - 1 - len(wrapped[:-1].rstrip("\\"))) % 2 == 0):
            inner = wrapped[1:-1]
            if (inner not in values and not re.fullmatch(r"#?[0-9]+", inner.strip())
                    and (expected_type is None or inner.casefold() != expected_type.casefold())):
                quotes = _quotes(inner)
                spans = [match.span() for value in values if value for match in re.finditer(re.escape(value), inner)]
                if all(inner[start + 1:end] in values or any(a <= start and end < b for a, b in spans)
                       for start, end in quotes):
                    self.text, self.quotes = inner, quotes

    @cached_property
    def quotes(self) -> list[tuple[int, int]]:
        return _quotes(self.text)

    def literal(self, value: str) -> None:
        if not value or value not in self.text:
            raise AdmissionError("Supplied values must occur literally in the current message.")
        if re.fullmatch(r"#?[0-9]+", value):
            unquoted = re.finditer(r"(?<![\w#./:+-])" + re.escape(value)
                + r"""(?=$|\s|[)\]},;!?"'\u201d\u2019`](?=$|\s)|\.(?=$|\s|[)\]}]))""", self.text)
            if (not any(self.text[a + 1:b] == value for a, b in self.quotes)
                    and not any(not any(match.start() <= b and match.end() > a for a, b in self.quotes)
                                for match in unquoted)):
                raise AdmissionError("Numeric field values must occur as complete tokens outside item IDs.")
        if not any(all((not (a < match.start() <= b) or match.span() == (a + 1, b))
                       and not (match.start() <= a < match.end() <= b) for a, b in self.quotes)
                   for match in re.finditer(re.escape(value), self.text)):
            raise AdmissionError("Supply the complete quoted literal, not a fragment from inside it.")

    def parameter(self, value: str | int) -> bool:
        pattern = (r"(?<![\w#./:+-])" + str(value)
                   + r"""(?=$|\s|[)\]},;!?"'\u201d\u2019`](?=$|\s)|\.(?=$|\s|[)\]}]))"""
                   if type(value) is int else
                   r"""(?:^|(?<=[\s([{,:;!?"'\u201c\u2018`]))""" + re.escape(value)
                   + r"""(?=$|[\s)\]},:;!?"'\u201d\u2019`]|\.(?=$|\s|[)\]}]))""")
        matches = [match for match in re.finditer(pattern, self.text, re.IGNORECASE)
                   if type(value) is int or match[0].casefold() == value.casefold()]
        payload_count = sum(sum(type(value) is int or match[0].casefold() == value.casefold()
                                for match in re.finditer(pattern, payload, re.IGNORECASE)) for payload in self.values)
        return len(matches) > payload_count and any(not any(a <= match.start() <= b for a, b in self.quotes)
                                                    for match in matches)

    def identifiers(self, priority: int | None) -> set[int]:
        outside = list(self.text)
        for a, b in self.quotes:
            outside[a:b + 1] = " " * (b - a + 1)
        outside = "".join(outside)
        canonical = (r"""(?:^|(?<=[\s([{<,;!?]))#?([0-9]+)"""
                     + r"""(?=$|\s|[)\]}>,:;!?"'\u201d\u2019`]|\.(?=$|\s|[)\]}>]))""")
        original = {(match.span(1), match[1]) for match in re.finditer(canonical, outside)}
        quoted_values = [self.text[a + 1:b] for a, b in self.quotes]
        for value in sorted(self.values, key=len, reverse=True):
            if re.fullmatch(r"#?[0-9]+", value) and value in quoted_values:
                quoted_values.remove(value)
                continue
            outside = (re.sub(r"(?<![\w#])" + re.escape(value) + r"(?!\w)", " " * len(value), outside)
                       if re.fullmatch(r"#?[0-9]+", value) else outside.replace(value, " " * len(value)))
        if priority is not None:
            outside = re.sub(r"(?<![\w#])" + str(priority) + r"(?!\w)", " ", outside, count=1)
        matches = list(re.finditer(r"(?<![\w/:])#*([0-9]+)(?!\w)", outside))
        if any((match.span(1), match[1]) not in original for match in matches):
            raise AdmissionError("Supplied field data cannot expose a different item ID token.")
        if any(len(match[1]) > 10 or match[1].startswith("0") or int(match[1]) > 2147483647 for match in matches):
            raise AdmissionError("Use exact positive int32 item IDs without leading zeroes.")
        return {int(match[1]) for match in matches}

    def identity(self, login: str, *, payloads: Sequence[str] = ()) -> None:
        source = self.text
        for value in sorted((value for value in payloads if re.search(UPN_PATTERN, value)), key=len, reverse=True):
            source = source.replace(value, " " * len(value), 1)
        if not is_upn(login) or re.findall(UPN_PATTERN, source) != [login]:
            raise IdentityAdmissionError("Supply one complete current-message UPN/email, not an inferred identity or prefix.")
        source_matches = {(m.start(), m.end(), m.group()) for m in re.finditer(UPN_PATTERN, self.text)}
        for match in re.finditer(re.escape(login), source):
            if (*match.span(), login) not in source_matches:
                raise IdentityAdmissionError("The identity must be one complete original-message token.")
            start, end = _literal_bounds(self.text, *match.span())
            if (start and not self.text[start - 1].isspace()
                    or re.match(r"[.,;:!?]*(?:\s|$)", self.text[end:]) is None):
                raise IdentityAdmissionError("Supply the complete identity token, optionally in balanced wrappers.")


def validate_source(message: str, intent: Intent, *, query_only: bool = False) -> dict[str, str | int]:
    if not isinstance(intent, Intent):
        raise AdmissionError("The operation is not a closed public request.")
    if isinstance(intent, Answer):
        return {}
    if query_only and not isinstance(intent, ReadRequest):
        raise ReadAdmissionError("I can't make changes right now. You can still ask me to read the board.")
    request = intent.request if isinstance(intent, (ReadRequest, ChangeRequest, ConnectionRequest)) else intent
    expected_type = (intent.work_item_type if isinstance(intent, CreateRequest) else
                     request.expected_type if isinstance(request, (ReadItems, ReadHistory, ReadComments,
                         ChangeFields, ChangeColumn, ChangeAssignee, ClearAssignee, AddComment,
                         LifecycleRequest)) else None)
    values = _literal_values(intent)
    source_validator = LiteralSourceValidator(message, values, expected_type, unwrap=(
        not isinstance(intent, (Answer, ConnectionRequest)) and not isinstance(request, ReadInfo)
        and intent.speech_act == "action_request"))
    if isinstance(intent, ConnectionRequest) and intent.speech_act != "action_request":
        raise AdmissionError("A connection change requires an immediate request, not a question or reported instruction.")
    if isinstance(intent, ConnectionRequest) and request.action == "connect" and request.board_url is not None:
        source_validator.literal(request.board_url)
        urls = list(re.finditer(r"https?://", message, re.IGNORECASE))
        start = message.find(request.board_url)
        if len(urls) != 1 or urls[0].start() != start:
            raise AdmissionError("Supply exactly one complete literal board URL in the current request.")
        start, end = _literal_bounds(message, start, start + len(request.board_url))
        if (start and not message[start - 1].isspace()
                or re.match(r"[.,;:!?]*(?:\s|$)", message[end:]) is None):
            raise AdmissionError("Supply the complete board URL, optionally in balanced wrappers.")
    message = source_validator.text
    for value in values:
        if value:
            source_validator.literal(value)
    fields = request.fields if isinstance(request, (CreateRequest, ChangeFields)) else None
    priority = fields.priority if fields is not None else None
    if priority is not None and not source_validator.parameter(priority):
        raise PriorityParameterError("Priority must be supplied in the current message.")
    if expected_type is not None and not source_validator.parameter(expected_type):
        raise AdmissionError("An explicit work-item type must occur outside supplied field data.")
    target = (request.target_id if isinstance(request, (ReadItems, ReadHistory, ReadComments, ChangeFields,
                                                       ChangeColumn, ChangeAssignee, ClearAssignee,
                                                       AddComment, LifecycleRequest)) else None)
    required_id = isinstance(request, (ReadHistory, ReadComments, ChangeFields, ChangeColumn, ChangeAssignee,
                                       ClearAssignee, AddComment, LifecycleRequest))
    if isinstance(request, ReadItems) and expected_type is not None and target is None:
        raise AdmissionError("A requested item type requires one exact current-message item ID.")
    targets = {target} if target is not None else set()
    if any(value > 2147483647 for value in targets):
        raise AdmissionError("Use exact positive int32 item IDs.")
    targeted = not isinstance(intent, ConnectionRequest) and not isinstance(request, ReadInfo)
    id_pattern = r"(?<![\w/:])#*([0-9]+)(?!\w)"
    if targeted and (isinstance(request, (ChangeFields, ChangeColumn)) or targets or re.search(id_pattern, message)):
        identifiers = source_validator.identifiers(priority)
        if not identifiers and required_id:
            raise MissingItemIdError("This operation needs an exact item ID in the current message.")
        if identifiers != targets:
            raise AdmissionError("Supply exactly the current numeric item ID or IDs; payload text cannot supply a target.")
    if required_id and target is None:
        raise MissingItemIdError("This operation needs an exact item ID in the current message.")
    if query_only and (not isinstance(intent, ReadRequest) or intent.speech_act not in {"question", "action_request"}
            or isinstance(request, ReadInfo) and re.search(r"(?<!\w)#[0-9]+(?!\w)", message)):
        raise ReadAdmissionError("I can't make changes right now. You can still ask me to read the board.")
    if isinstance(request, ReadAssignee):
        if intent.speech_act not in {"question", "action_request"}:
            raise IdentityAdmissionError("Supply one complete literal UPN/email for a query assignee lookup.")
        source_validator.identity(request.assignee)
        outside = source_validator.text.replace(request.assignee, "")
        if "@" in outside or re.search(r"\[[A-Za-z][A-Za-z0-9_.]*\]|=|--|/\*|\*/|;\s*\S", outside):
            raise IdentityAdmissionError("Assignee lookup does not accept additional identities or query filters.")
    mutation = isinstance(intent, (CreateRequest, ChangeRequest, LifecycleRequest))
    if mutation and intent.speech_act != "action_request":
        raise ActionAdmissionError("No current-message action request was established.")
    result = {reference: value for name, reference in _FIELD_NAMES.items()
              if fields is not None and (value := getattr(fields, name)) is not None}
    if isinstance(request, CreateRequest) and request.assignee is not None:
        source_validator.identity(request.assignee, payloads=[
            value for value in (fields.title, fields.description, fields.acceptance) if value])
        result["System.AssignedTo"] = request.assignee
    if isinstance(request, ChangeFields) and not result:
        raise AdmissionError("Supply field edits or a column move, not both.")
    if isinstance(request, ChangeAssignee):
        source_validator.identity(request.assignee)
        result["System.AssignedTo"] = request.assignee
    elif isinstance(request, ClearAssignee):
        if re.search(UPN_PATTERN, message):
            raise AdmissionError("An unassign request cannot silently ignore another identity.")
        result["System.AssignedTo"] = ""
    elif isinstance(request, AddComment) and (not request.text.strip() or "@<" in request.text):
        raise AdmissionError("Supply the complete literal comment without directory mention tokens.")
    if isinstance(request, ChangeColumn) and request.part is not None and not source_validator.parameter(request.part):
        raise ColumnPartError("A split-column part must occur outside the supplied column literal.")
    return result
