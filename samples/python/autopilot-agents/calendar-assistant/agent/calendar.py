"""Bounded manager calendar operations through Work IQ MCP."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta, timezone
from enum import StrEnum
from html.parser import HTMLParser
from typing import Any, Literal
from urllib.parse import quote, urlencode, urlparse
from uuid import UUID
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import httpx
from mcp import ClientSession, McpError
from mcp.types import TextContent
from pydantic import BaseModel, ConfigDict, Field, ValidationError

WORKIQ_ENDPOINT = "https://workiq.svc.cloud.microsoft/mcp"
WORKIQ_SCOPE = "api://workiq.svc.cloud.microsoft/WorkIQAgent.Ask"
GET_SCHEDULE_PATH = "/me/calendar/getSchedule"
SCHEDULE_INTERVAL_MINUTES = 30
MAX_SCHEDULE_SEARCH_DAYS = 14
MAX_ITEMS = 100
PROBE_MAX_ITEMS = 1
MAX_RESPONSE_BYTES = 2_000_000
MAX_MCP_RESPONSE_BYTES = 4_000_000
MAX_DIAGNOSTIC_TEXT_BYTES = 16_384
MAX_DIAGNOSTIC_TEXT_BLOCKS = 4
MAX_DIAGNOSTIC_NODES = 200
MAX_DIAGNOSTIC_DEPTH = 6
_EMAIL_ADDRESS = re.compile(r"^[^@\s]{1,64}@[^@\s]{1,255}$")
_SCHEDULE_EMAIL = re.compile(
    r"[A-Za-z0-9.!#$%&'*+/=?^_`{}~-]{1,64}@"
    r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
    r"(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)*"
)
_WEEKDAY_NAMES = frozenset(
    {
        "monday",
        "tuesday",
        "wednesday",
        "thursday",
        "friday",
        "saturday",
        "sunday",
    }
)
GUID_LENGTH = 36
KNOWN_DIAGNOSTIC_CODES = frozenset(
    {
        "AccessDenied",
        "ConsentRequired",
        "InvalidCalendarCapability",
        "InvalidEventCreateSchema",
        "InvalidEventInput",
        "InvalidScheduleResponse",
        "InvalidJson",
        "InvalidResponse",
        "InvalidStatus",
        "InvalidSchemaJson",
        "InvalidSchemaResponse",
        "MissingScope",
        "MCPRequestFailed",
        "MCPTimeout",
        "NotFound",
        "RequestFailed",
        "RequestTimeout",
        "ResponseTooLarge",
        "TooManyRequests",
        "ToolRequestFailed",
        "UnknownErrorCode",
    }
)


class WorkIQErrorOrigin(StrEnum):
    MCP_EXCEPTION = "mcp_exception"
    TOOL_ERROR_RESULT = "tool_error_result"
    RESPONSE_VALIDATION = "response_validation"
    LOCAL_VALIDATION = "local_validation"
    UNKNOWN = "unknown"


class WorkIQOperation(StrEnum):
    CREATE_EVENT = "create_event"
    GET_EVENT = "get_event"
    UPDATE_EVENT = "update_event"
    CANCEL_EVENT = "cancel_event"
    GET_SCHEDULE = "get_schedule"
    READ_CALENDAR = "read_calendar"
    OTHER = "other"


class WorkIQExceptionClass(StrEnum):
    MCP_ERROR = "McpError"
    TOOL_ERROR_RESULT = "ToolErrorResult"
    RESPONSE_VALIDATION = "ResponseValidation"
    LOCAL_VALIDATION = "LocalValidation"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class WorkIQDiagnostic:
    status_path: str | None = None
    code_path: str | None = None
    conflict: bool = False


class WorkIQError(Exception):
    """A fixed, content-minimized Work IQ failure classification."""

    def __init__(
        self,
        status: int,
        code: str,
        *,
        origin: WorkIQErrorOrigin = WorkIQErrorOrigin.UNKNOWN,
        operation: WorkIQOperation = WorkIQOperation.OTHER,
        exception_class: WorkIQExceptionClass = WorkIQExceptionClass.UNKNOWN,
        diagnostic: WorkIQDiagnostic | None = None,
    ):
        diagnostic_code = _diagnostic_code(code)
        retained_code = (
            code if operation == WorkIQOperation.OTHER else diagnostic_code
        )
        self.status = status
        self.code = retained_code
        self.origin = origin
        self.operation = operation
        self.exception_class = exception_class
        self.diagnostic = diagnostic or WorkIQDiagnostic()
        super().__init__(f"Work IQ returned {status} ({retained_code}).")

    def classify_validation(self, operation: WorkIQOperation) -> WorkIQError:
        self.operation = operation
        if self.origin == WorkIQErrorOrigin.UNKNOWN:
            self.origin = WorkIQErrorOrigin.RESPONSE_VALIDATION
            self.exception_class = WorkIQExceptionClass.RESPONSE_VALIDATION
        return self

class LimitedStream(httpx.AsyncByteStream):
    def __init__(self, stream: httpx.AsyncByteStream):
        self.stream = stream

    async def __aiter__(self):
        size = 0
        async for chunk in self.stream:
            size += len(chunk)
            if size > MAX_MCP_RESPONSE_BYTES:
                raise WorkIQError(0, "ResponseTooLarge")
            yield chunk

    async def aclose(self) -> None:
        await self.stream.aclose()


async def bound_response(response: httpx.Response) -> None:
    if response.is_redirect:
        raise WorkIQError(response.status_code, "RedirectRejected")
    if response.headers.get("Content-Encoding", "identity").lower() != "identity":
        raise WorkIQError(response.status_code, "UnsupportedContentEncoding")
    response.stream = LimitedStream(response.stream)


class DateTimeZone(BaseModel):
    model_config = ConfigDict(extra="ignore")

    date_time: str = Field(alias="dateTime", min_length=1, max_length=100)
    time_zone: str = Field(alias="timeZone", min_length=1, max_length=100)


class Location(BaseModel):
    model_config = ConfigDict(extra="ignore")

    display_name: str | None = Field(
        default=None, alias="displayName", max_length=500
    )


class RawCalendarEvent(BaseModel):
    model_config = ConfigDict(extra="ignore")

    subject: str | None = Field(default=None, max_length=1000)
    start: DateTimeZone
    end: DateTimeZone
    location: Location | None = None
    is_all_day: bool = Field(default=False, alias="isAllDay")
    is_cancelled: bool = Field(default=False, alias="isCancelled")
    show_as: str | None = Field(default=None, alias="showAs", max_length=40)
    sensitivity: str | None = Field(default=None, max_length=40)
    event_type: str | None = Field(default=None, alias="type", max_length=40)


@dataclass(frozen=True)
class CalendarEvent:
    title: str
    start: datetime
    end: datetime
    location: str | None
    is_all_day: bool
    is_cancelled: bool
    show_as: str
    event_type: str | None
    is_private: bool

    @property
    def blocks_time(self) -> bool:
        return (
            not self.is_cancelled
            and self.show_as not in {"free", "workingelsewhere"}
        )

    @property
    def start_utc(self) -> datetime:
        return self.start.astimezone(timezone.utc)

    @property
    def end_utc(self) -> datetime:
        return self.end.astimezone(timezone.utc)


@dataclass(frozen=True)
class CalendarPage:
    events: tuple[CalendarEvent, ...]
    incomplete: bool


@dataclass(frozen=True)
class CalendarProbe:
    incomplete: bool


@dataclass(frozen=True)
class ScheduleProbeRequest:
    email: str
    start: datetime
    end: datetime
    timezone_name: str
    interval_minutes: int = SCHEDULE_INTERVAL_MINUTES
    requested_start: datetime | None = None
    requested_end: datetime | None = None
    business_timezone_name: str | None = None

    @classmethod
    def padded(
        cls,
        *,
        email: str,
        requested_start: datetime,
        requested_end: datetime,
        business_timezone_name: str,
        interval_minutes: int = 15,
    ) -> ScheduleProbeRequest:
        try:
            interval = timedelta(minutes=interval_minutes)
            epoch = datetime(1970, 1, 1, tzinfo=timezone.utc)
            start_utc = requested_start.astimezone(timezone.utc)
            end_utc = requested_end.astimezone(timezone.utc)
            start = epoch + ((start_utc - epoch) // interval) * interval
            end = epoch + ((end_utc - epoch) // interval) * interval
            if end < end_utc:
                end += interval
        except (OverflowError, ValueError) as error:
            raise ValueError(
                "Availability boundaries are outside the supported range."
            ) from error
        return cls(
            email=email,
            start=start,
            end=end,
            timezone_name="UTC",
            interval_minutes=interval_minutes,
            requested_start=requested_start,
            requested_end=requested_end,
            business_timezone_name=business_timezone_name,
        )

    def __post_init__(self) -> None:
        if len(self.email) > 320 or not _SCHEDULE_EMAIL.fullmatch(self.email):
            raise ValueError("A single literal SMTP address is required.")
        if self.interval_minutes not in {15, SCHEDULE_INTERVAL_MINUTES}:
            raise ValueError("Availability interval must be 15 or 30 minutes.")
        local_part, domain = self.email.split("@")
        if local_part.startswith(".") or local_part.endswith(".") or ".." in local_part or len(domain) > 255:
            raise ValueError("A single literal SMTP address is required.")
        requested_start = self.requested_start or self.start
        requested_end = self.requested_end or self.end
        business_timezone_name = (
            self.business_timezone_name or self.timezone_name
        )
        try:
            zone = ZoneInfo(self.timezone_name)
            business_zone = ZoneInfo(business_timezone_name)
        except (ValueError, ZoneInfoNotFoundError):
            raise ValueError("A valid IANA timezone is required.") from None
        for value in (self.start, self.end):
            if value.tzinfo is None or value.utcoffset() is None:
                raise ValueError("Availability boundaries must include a timezone.")
            local = value.astimezone(zone)
            roundtrip = local.astimezone(timezone.utc).astimezone(zone)
            if (
                local.replace(tzinfo=None) != value.replace(tzinfo=None)
                or local.utcoffset() != value.utcoffset()
                or roundtrip.replace(tzinfo=None) != local.replace(tzinfo=None)
                or local.replace(fold=0).utcoffset() != local.replace(fold=1).utcoffset()
                or local.second or local.microsecond
                or local.minute % self.interval_minutes
            ):
                raise ValueError("Use unambiguous local interval boundaries.")
        if (
            requested_start.tzinfo is None
            or requested_start.utcoffset() is None
            or requested_end.tzinfo is None
            or requested_end.utcoffset() is None
        ):
            raise ValueError("Availability boundaries must include a timezone.")
        duration = self.end.astimezone(timezone.utc) - self.start.astimezone(timezone.utc)
        requested_duration = (
            requested_end.astimezone(timezone.utc)
            - requested_start.astimezone(timezone.utc)
        )
        start_padding = (
            requested_start.astimezone(timezone.utc)
            - self.start.astimezone(timezone.utc)
        )
        end_padding = (
            self.end.astimezone(timezone.utc)
            - requested_end.astimezone(timezone.utc)
        )
        interval = timedelta(minutes=self.interval_minutes)
        local_start = requested_start.astimezone(business_zone)
        local_end = requested_end.astimezone(business_zone)
        calendar_dates = (local_end.date() - local_start.date()).days + (
            0
            if not any(
                (
                    local_end.hour,
                    local_end.minute,
                    local_end.second,
                    local_end.microsecond,
                )
            )
            else 1
        )
        if (
            duration <= timedelta(0)
            or requested_duration <= timedelta(0)
            or self.start.astimezone(timezone.utc)
            > requested_start.astimezone(timezone.utc)
            or self.end.astimezone(timezone.utc)
            < requested_end.astimezone(timezone.utc)
            or not 1 <= calendar_dates <= MAX_SCHEDULE_SEARCH_DAYS
            or duration % interval
            or not timedelta(0) <= start_padding < interval
            or not timedelta(0) <= end_padding < interval
            or self.slot_count < 1
        ):
            raise ValueError(
                "Availability must be an increasing window of up to 14 local dates."
            )

    @property
    def slot_count(self) -> int:
        duration = self.end.astimezone(timezone.utc) - self.start.astimezone(timezone.utc)
        return int(duration // timedelta(minutes=self.interval_minutes))


class ScheduleStatus(StrEnum):
    FREE_OR_WORKING_ELSEWHERE = "Free or working elsewhere"
    TENTATIVE = "Tentative"
    BUSY = "Busy"
    OUT_OF_OFFICE = "Out of office"
    UNKNOWN = "Unknown"


@dataclass(frozen=True)
class ScheduleAvailability:
    statuses: tuple[ScheduleStatus, ...]


@dataclass(frozen=True)
class IdentityBinding:
    agent_user_id: str
    agent_mailbox: str
    manager_id: str


class RawAgentProfile(BaseModel):
    model_config = ConfigDict(extra="ignore")

    id: str = Field(min_length=GUID_LENGTH, max_length=GUID_LENGTH)
    mail: str | None = Field(default=None, max_length=320)
    user_principal_name: str | None = Field(
        default=None, alias="userPrincipalName", max_length=320
    )


class RawManagerProfile(BaseModel):
    model_config = ConfigDict(extra="ignore")

    id: str = Field(min_length=GUID_LENGTH, max_length=GUID_LENGTH)


class RawCalendarProbeEvent(BaseModel):
    model_config = ConfigDict(extra="ignore")

    start: DateTimeZone
    end: DateTimeZone


class RawOnlineMeeting(BaseModel):
    model_config = ConfigDict(extra="ignore")

    join_url: str | None = Field(default=None, alias="joinUrl", max_length=2048)


class RawCreatedCalendarEvent(BaseModel):
    model_config = ConfigDict(extra="ignore")

    id: str = Field(min_length=1, max_length=512)
    is_organizer: bool | None = Field(default=None, alias="isOrganizer")
    online_meeting_url: str | None = Field(
        default=None, alias="onlineMeetingUrl", max_length=2048
    )
    online_meeting: RawOnlineMeeting | None = Field(
        default=None, alias="onlineMeeting"
    )


class RawEventAttendee(BaseModel):
    model_config = ConfigDict(extra="ignore")

    email_address: dict[str, Any] = Field(alias="emailAddress")
    attendee_type: str = Field(alias="type", min_length=1, max_length=40)

    @property
    def address(self) -> str:
        value = self.email_address.get("address")
        return value.strip() if isinstance(value, str) else ""


class RawEventBody(BaseModel):
    model_config = ConfigDict(extra="ignore")

    content_type: str = Field(alias="contentType", min_length=1, max_length=40)
    content: str


class RawRecurrencePattern(BaseModel):
    model_config = ConfigDict(extra="ignore")

    pattern_type: str = Field(alias="type", min_length=1, max_length=40)
    interval: int = Field(default=1, ge=1)
    days_of_week: list[str] | None = Field(
        default=None,
        alias="daysOfWeek",
        max_length=7,
    )


class RawRecurrenceRange(BaseModel):
    model_config = ConfigDict(extra="ignore")

    range_type: str = Field(alias="type", min_length=1, max_length=40)
    end_date: date | None = Field(default=None, alias="endDate")


class RawPatternedRecurrence(BaseModel):
    model_config = ConfigDict(extra="ignore")

    pattern: RawRecurrencePattern
    range: RawRecurrenceRange


class RawMutableCalendarEvent(BaseModel):
    model_config = ConfigDict(extra="ignore")

    event_id: str = Field(alias="id", min_length=1, max_length=512)
    subject: str | None = Field(default=None, max_length=1000)
    start: DateTimeZone
    end: DateTimeZone
    attendees: list[RawEventAttendee] = Field(max_length=100)
    body: RawEventBody | None = None
    location: Location | None = None
    is_online_meeting: bool = Field(default=False, alias="isOnlineMeeting")
    recurrence: RawPatternedRecurrence | None = None
    is_organizer: bool = Field(alias="isOrganizer")
    is_cancelled: bool = Field(default=False, alias="isCancelled")
    event_type: str = Field(alias="type", min_length=1, max_length=40)
    etag: str = Field(alias="@odata.etag", min_length=1, max_length=1000)
    sensitivity: str | None = Field(default=None, max_length=40)


class RawMeetingSearchEvent(BaseModel):
    model_config = ConfigDict(extra="ignore")

    event_id: str = Field(alias="id", min_length=1, max_length=512)
    subject: str | None = Field(default=None, max_length=1000)
    start: DateTimeZone
    end: DateTimeZone
    is_organizer: bool = Field(alias="isOrganizer")
    is_cancelled: bool = Field(default=False, alias="isCancelled")
    event_type: str = Field(alias="type", min_length=1, max_length=40)
    sensitivity: str | None = Field(default=None, max_length=40)


@dataclass(frozen=True)
class EventAttendee:
    email_address: dict[str, Any]
    attendee_type: str

    @property
    def address(self) -> str:
        value = self.email_address.get("address")
        return value.strip() if isinstance(value, str) else ""

    def payload(self) -> dict[str, Any]:
        return {
            "emailAddress": dict(self.email_address),
            "type": self.attendee_type,
        }


@dataclass(frozen=True)
class MutableCalendarEvent:
    event_id: str
    subject: str
    start: datetime
    end: datetime
    timezone_name: str
    attendees: tuple[EventAttendee, ...]
    is_organizer: bool
    is_cancelled: bool
    event_type: str
    etag: str
    description: str | None = None
    location: str | None = None
    teams_meeting: bool = False
    recurrence_weekdays: tuple[str, ...] = ()
    recurrence_end_date: date | None = None
    recurrence_open_ended: bool = False
    is_recurring: bool = False
    is_private: bool = False


@dataclass(frozen=True)
class MeetingSearchEvent:
    event_id: str
    subject: str
    start: datetime
    end: datetime
    is_organizer: bool
    is_cancelled: bool
    event_type: str
    is_private: bool = False


@dataclass(frozen=True)
class MeetingSearchPage:
    events: tuple[MeetingSearchEvent, ...]
    incomplete: bool


class RawCreateEntityResponse(BaseModel):
    model_config = ConfigDict(extra="ignore")

    status_code: Literal[201] = Field(alias="statusCode")
    data: RawCreatedCalendarEvent


@dataclass(frozen=True)
class CreatedEventReceipt:
    event_id: str
    teams_join_url_verified: bool = False
    is_organizer: bool | None = None


def _is_https_url(value: str | None) -> bool:
    if not value:
        return False
    parsed = urlparse(value)
    return parsed.scheme.casefold() == "https" and bool(parsed.netloc)


class RawAvailabilityEvent(BaseModel):
    model_config = ConfigDict(extra="ignore")

    start: DateTimeZone
    end: DateTimeZone
    is_all_day: bool = Field(default=False, alias="isAllDay")
    is_cancelled: bool = Field(default=False, alias="isCancelled")
    show_as: str | None = Field(default=None, alias="showAs", max_length=40)
    sensitivity: str | None = Field(default=None, max_length=40)
    event_type: str | None = Field(default=None, alias="type", max_length=40)


def _safe_code(value: object, default: str) -> str:
    if isinstance(value, str) and value.replace(".", "").replace("-", "").isalnum():
        return value[:100]
    return default


def _diagnostic_code(code: str) -> str:
    return code if code in KNOWN_DIAGNOSTIC_CODES else "UnknownErrorCode"


def _is_guid(value: str) -> bool:
    try:
        return str(UUID(value)).casefold() == value.casefold()
    except ValueError:
        return False


def _error_details(value: object) -> tuple[int, str]:
    if not isinstance(value, dict):
        return 0, "InvalidResponse"
    status = value.get("statusCode")
    status = status if type(status) is int and 100 <= status <= 599 else 0
    error = value.get("error")
    if isinstance(error, dict):
        return status, _safe_code(error.get("code"), "RequestFailed")
    return status, _safe_code(value.get("code"), "RequestFailed")


@dataclass(frozen=True)
class _DiagnosticCandidate:
    status: int = 0
    code: str | None = None
    status_path: str | None = None
    code_path: str | None = None
    invalid: bool = False


_INVALID_DIAGNOSTIC_CONTROL = object()


def _diagnostic_status(value: object) -> int:
    return value if type(value) is int and 100 <= value <= 599 else 0


def _diagnostic_known_code(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    for code in KNOWN_DIAGNOSTIC_CODES:
        if value.casefold() == code.casefold():
            return code
    return None


def _diagnostic_path(path: str, key: object) -> str:
    normalized = str(key).casefold()
    safe = {
        "code": "code",
        "data": "data",
        "detail": "detail",
        "details": "details",
        "error": "error",
        "httpstatuscode": "httpStatusCode",
        "innererror": "innerError",
        "results": "results",
        "status": "status",
        "statuscode": "statusCode",
    }.get(normalized, "object")
    return f"{path}.{safe}"


_DIAGNOSTIC_STATUS_PATHS = frozenset(
    {
        "root.status",
        "root.statusCode",
        "root.httpStatusCode",
        "root.error.status",
        "root.error.statusCode",
        "root.error.httpStatusCode",
        "root.data.error.status",
        "root.data.error.statusCode",
        "root.data.error.httpStatusCode",
        "root.results[].status",
        "root.results[].statusCode",
        "root.results[].httpStatusCode",
        "root.results[].error.status",
        "root.results[].error.statusCode",
        "root.results[].error.httpStatusCode",
        "root.results[].data.error.status",
        "root.results[].data.error.statusCode",
        "root.results[].data.error.httpStatusCode",
    }
)
_DIAGNOSTIC_CODE_PATHS = frozenset(
    {
        "root.code",
        "root.error.code",
        "root.data.error.code",
        "root.results[].code",
        "root.results[].error.code",
        "root.results[].data.error.code",
    }
)


def _diagnostic_container_paths() -> frozenset[str]:
    containers: set[str] = set()
    for leaf in _DIAGNOSTIC_STATUS_PATHS | _DIAGNOSTIC_CODE_PATHS:
        parts = leaf.split(".")[:-1]
        for end in range(1, len(parts) + 1):
            path = ".".join(parts[:end])
            containers.add(path)
            containers.add(path.removesuffix("[]"))
    return frozenset(containers)


_DIAGNOSTIC_CONTAINER_PATHS = _diagnostic_container_paths()


def _project_value(
    value: object,
    *,
    channel: str,
) -> tuple[list[_DiagnosticCandidate], bool]:
    candidates: list[_DiagnosticCandidate] = []
    nodes = 0
    truncated = False

    def visit(item: object, path: str, depth: int) -> None:
        nonlocal nodes, truncated
        if nodes >= MAX_DIAGNOSTIC_NODES or depth > MAX_DIAGNOSTIC_DEPTH:
            truncated = True
            return
        nodes += 1
        if isinstance(item, dict):
            lowered = {str(key).casefold(): key for key in item}
            status = 0
            status_key = None
            for name in ("statuscode", "httpstatuscode", "status"):
                key = lowered.get(name)
                status_path = (
                    _diagnostic_path(path, key) if key is not None else None
                )
                candidate = (
                    _diagnostic_status(item.get(key))
                    if status_path in _DIAGNOSTIC_STATUS_PATHS
                    else 0
                )
                if candidate:
                    status = candidate
                    status_key = str(key)
                    break
            code = None
            code_key = lowered.get("code")
            code_path = (
                _diagnostic_path(path, code_key)
                if code_key is not None
                else None
            )
            if code_path in _DIAGNOSTIC_CODE_PATHS:
                code = _diagnostic_known_code(item.get(code_key))
                if code is None and isinstance(item.get(code_key), str):
                    code = "UnknownErrorCode"
            if status or code:
                candidates.append(
                    _DiagnosticCandidate(
                        status=status,
                        code=code,
                        status_path=(
                            f"{channel}:{_diagnostic_path(path, status_key)}"
                            if status_key is not None
                            else None
                        ),
                        code_path=(
                            f"{channel}:{_diagnostic_path(path, code_key)}"
                            if code is not None and code_key is not None
                            else None
                        ),
                    )
                )
            for key, child in item.items():
                child_path = _diagnostic_path(path, key)
                if child_path in _DIAGNOSTIC_CONTAINER_PATHS:
                    visit(child, child_path, depth + 1)
            return
        if isinstance(item, list):
            for child in item:
                visit(child, f"{path}[]", depth + 1)
            return

    visit(value, "root", 0)
    return candidates, truncated


def _project_plain_text(
    text: str,
    *,
    channel: str,
) -> list[_DiagnosticCandidate]:
    candidates: list[_DiagnosticCandidate] = []
    status_match = None
    for pattern in (
        r"(?i)\bstatusCode\b\s*[:=]\s*([1-5]\d\d)\b",
        r"(?i)\bhttpStatusCode\b\s*[:=]\s*([1-5]\d\d)\b",
        r"(?i)\bHTTP\s+([1-5]\d\d)\b",
    ):
        match = re.search(pattern, text)
        if match:
            status_match = int(match.group(1))
            break
    code_match = None
    labeled_code = re.search(
        r"(?i)\b(?:error\s+)?code\s*[:=]\s*"
        r"([A-Za-z][A-Za-z0-9_.-]{1,63})\b",
        text,
    )
    if labeled_code:
        code_match = (
            _diagnostic_known_code(labeled_code.group(1))
            or "UnknownErrorCode"
        )
    if code_match is None and status_match:
        phrase_codes = (
            (
                r"(?i)\b(?:missing|required|insufficient)\s+"
                r"(?:oauth\s+)?scope\b",
                "MissingScope",
            ),
            (r"(?i)\bconsent\s+(?:is\s+)?required\b", "ConsentRequired"),
            (r"(?i)\binsufficient\s+privileges\b", "AccessDenied"),
            (r"(?i)\baccess\s+denied\b", "AccessDenied"),
            (r"(?i)\bforbidden\b", "AccessDenied"),
        )
        for pattern, code in phrase_codes:
            if re.search(pattern, text):
                code_match = code
                break
    if status_match or code_match:
        candidates.append(
            _DiagnosticCandidate(
                status=status_match or 0,
                code=code_match,
                status_path=(
                    f"{channel}:plain-status" if status_match else None
                ),
                code_path=f"{channel}:plain-code" if code_match else None,
            )
        )
    return candidates


def _project_error_channels(
    structured: object,
    texts: list[str],
    *,
    structured_channel: str = "structured",
    text_channel: str = "text",
    default_code: str = "InvalidResponse",
) -> tuple[int, str, WorkIQDiagnostic]:
    candidates: list[_DiagnosticCandidate] = []
    truncated = False
    if structured is not None:
        projected, limited = _project_value(
            structured,
            channel=structured_channel,
        )
        candidates.extend(projected)
        truncated |= limited

    bounded_texts = texts[:MAX_DIAGNOSTIC_TEXT_BLOCKS]
    if len(texts) > MAX_DIAGNOSTIC_TEXT_BLOCKS:
        truncated = True
    for text in bounded_texts:
        encoded = text.encode("utf-8")
        if len(encoded) > MAX_DIAGNOSTIC_TEXT_BYTES:
            text = encoded[:MAX_DIAGNOSTIC_TEXT_BYTES].decode(
                "utf-8",
                errors="ignore",
            )
            truncated = True
        try:
            parsed = json.loads(text)
        except ValueError:
            candidates.extend(
                _project_plain_text(
                    text,
                    channel=f"{text_channel}-plain",
                )
            )
        else:
            projected, limited = _project_value(
                parsed,
                channel=f"{text_channel}-json",
            )
            candidates.extend(projected)
            truncated |= limited

    statuses = {candidate.status for candidate in candidates if candidate.status}
    codes = {candidate.code for candidate in candidates if candidate.code}
    conflict = (
        len(statuses) > 1
        or len(codes) > 1
        or (any(200 <= status < 300 for status in statuses) and bool(codes))
        or (truncated and bool(candidates))
    )
    status = next(iter(statuses)) if len(statuses) == 1 and not conflict else 0
    code = next(iter(codes)) if len(codes) == 1 and not conflict else default_code
    status_paths = {
        candidate.status_path
        for candidate in candidates
        if candidate.status == status and candidate.status_path
    }
    code_paths = {
        candidate.code_path
        for candidate in candidates
        if candidate.code == code and candidate.code_path
    }
    diagnostic = WorkIQDiagnostic(
        status_path=next(iter(status_paths)) if len(status_paths) == 1 else None,
        code_path=next(iter(code_paths)) if len(code_paths) == 1 else None,
        conflict=conflict,
    )
    return status, code, diagnostic


def _successful_result_error(
    result: object,
    *,
    operation: WorkIQOperation,
) -> WorkIQError | None:
    structured = getattr(result, "structuredContent", None)
    texts = [
        item.text
        for item in getattr(result, "content", [])
        if isinstance(item, TextContent)
    ]
    status, code, diagnostic = _project_error_channels(structured, texts)
    if not diagnostic.conflict and status < 400:
        return None
    return WorkIQError(
        status,
        code,
        origin=WorkIQErrorOrigin.RESPONSE_VALIDATION,
        operation=operation,
        exception_class=WorkIQExceptionClass.RESPONSE_VALIDATION,
        diagnostic=diagnostic,
    )


def _calendar_read_error_projection(value: object) -> tuple[object, bool]:
    if not isinstance(value, dict):
        return None, False

    inspected = 0
    exhausted = False

    def consume_field() -> bool:
        nonlocal inspected, exhausted
        if inspected >= MAX_DIAGNOSTIC_NODES:
            exhausted = True
            return False
        inspected += 1
        return True

    def project_error(item: object) -> dict[str, object] | None:
        if item is None:
            return None
        if not isinstance(item, dict):
            return {"code": _INVALID_DIAGNOSTIC_CONTROL}
        projected: dict[str, object] = {}
        valid_classification = False
        invalid_nested_error = False
        for key, child in item.items():
            if not consume_field():
                break
            normalized = str(key).casefold()
            if normalized in {
                "code",
                "httpstatuscode",
                "status",
                "statuscode",
            }:
                projected[str(key)] = child
                if normalized == "code":
                    valid_classification |= isinstance(child, str) and bool(child)
                else:
                    valid_classification |= _diagnostic_status(child) >= 400
            elif normalized == "error" and child is not None:
                invalid_nested_error = True
        if invalid_nested_error or not valid_classification:
            return {"code": _INVALID_DIAGNOSTIC_CONTROL}
        return projected

    def project_fields(item: object) -> tuple[dict[str, object], object]:
        if not isinstance(item, dict):
            return {}, None
        projected: dict[str, object] = {}
        results: object = None
        for key, child in item.items():
            if not consume_field():
                break
            normalized = str(key).casefold()
            if normalized in {
                "code",
                "httpstatuscode",
                "status",
                "statuscode",
            }:
                projected[str(key)] = child
            elif normalized == "error":
                error = project_error(child)
                if error is not None:
                    projected[str(key)] = error
            elif normalized == "data" and isinstance(child, dict):
                data_projection: dict[str, object] = {}
                for data_key, data_child in child.items():
                    if not consume_field():
                        break
                    if str(data_key).casefold() == "error":
                        error = project_error(data_child)
                        if error is not None:
                            data_projection[str(data_key)] = error
                if data_projection:
                    projected[str(key)] = data_projection
            elif normalized == "results":
                results = child
        return projected, results

    projected, results = project_fields(value)
    if isinstance(results, list):
        if len(results) != 1:
            exhausted = True
        projected_results = []
        for item in results[:2]:
            item_projection, _ = project_fields(item)
            projected_results.append(item_projection)
        projected["results"] = projected_results
    elif results is not None:
        exhausted = True
    return projected, exhausted


def _calendar_control_candidates(
    value: object,
    *,
    channel: str,
) -> tuple[list[_DiagnosticCandidate], bool]:
    candidates: list[_DiagnosticCandidate] = []
    nodes = 0
    limited = False

    def visit(item: object, path: str, depth: int) -> None:
        nonlocal nodes, limited
        if nodes >= MAX_DIAGNOSTIC_NODES or depth > MAX_DIAGNOSTIC_DEPTH:
            limited = True
            return
        nodes += 1
        if isinstance(item, dict):
            for key, child in item.items():
                child_path = _diagnostic_path(path, key)
                normalized = str(key).casefold()
                if (
                    normalized in {
                        "httpstatuscode",
                        "status",
                        "statuscode",
                    }
                    and child_path in _DIAGNOSTIC_STATUS_PATHS
                ):
                    status = _diagnostic_status(child)
                    if status:
                        candidates.append(
                            _DiagnosticCandidate(
                                status=status,
                                code=None,
                                status_path=f"{channel}:{child_path}",
                                code_path=None,
                            )
                        )
                elif (
                    normalized == "code"
                    and child_path in _DIAGNOSTIC_CODE_PATHS
                    and child is not None
                ):
                    invalid = child is _INVALID_DIAGNOSTIC_CONTROL
                    code = (
                        None
                        if invalid
                        else (
                            _diagnostic_known_code(child)
                            or "UnknownErrorCode"
                        )
                    )
                    candidates.append(
                        _DiagnosticCandidate(
                            status=0,
                            code=code,
                            status_path=None,
                            code_path=(
                                None
                                if invalid
                                else f"{channel}:{child_path}"
                            ),
                            invalid=invalid,
                        )
                    )
                visit(child, child_path, depth + 1)
            return
        if isinstance(item, list):
            for child in item:
                visit(child, f"{path}[]", depth + 1)

    visit(value, "root", 0)
    return candidates, limited


def _calendar_plain_control_candidates(
    text: str,
    *,
    channel: str,
) -> list[_DiagnosticCandidate]:
    candidates: list[_DiagnosticCandidate] = []
    status_patterns = (
        r"(?i)\bstatusCode\b\s*[:=]\s*([1-5]\d\d)\b",
        r"(?i)\bhttpStatusCode\b\s*[:=]\s*([1-5]\d\d)\b",
        r"(?i)\bstatus\b\s*[:=]\s*([1-5]\d\d)\b",
        r"(?i)\bHTTP\s+([1-5]\d\d)\b",
    )
    statuses: list[int] = []
    for pattern in status_patterns:
        statuses.extend(
            int(match.group(1))
            for match in re.finditer(pattern, text)
        )
    for index, status in enumerate(statuses):
        candidates.append(
            _DiagnosticCandidate(
                status=status,
                code=None,
                status_path=f"{channel}:plain-status-{index}",
                code_path=None,
            )
        )

    labeled_codes = re.finditer(
        r"(?i)\b(?:error\s+)?code\s*[:=]\s*"
        r"([A-Za-z][A-Za-z0-9_.-]{1,63})\b",
        text,
    )
    codes = [
        _diagnostic_known_code(match.group(1)) or "UnknownErrorCode"
        for match in labeled_codes
    ]
    if not codes and statuses:
        phrase_codes = (
            (
                r"(?i)\b(?:missing|required|insufficient)\s+"
                r"(?:oauth\s+)?scope\b",
                "MissingScope",
            ),
            (r"(?i)\bconsent\s+(?:is\s+)?required\b", "ConsentRequired"),
            (r"(?i)\binsufficient\s+privileges\b", "AccessDenied"),
            (r"(?i)\baccess\s+denied\b", "AccessDenied"),
            (r"(?i)\bforbidden\b", "AccessDenied"),
        )
        codes = [
            code
            for pattern, code in phrase_codes
            if re.search(pattern, text)
        ]
    for index, code in enumerate(codes):
        candidates.append(
            _DiagnosticCandidate(
                status=0,
                code=code,
                status_path=None,
                code_path=f"{channel}:plain-code-{index}",
            )
        )
    return candidates


def _calendar_read_error_channels(
    structured: object,
    texts: list[str],
    *,
    trusted_error_text: bool = False,
) -> tuple[int, str, WorkIQDiagnostic]:
    candidates: list[_DiagnosticCandidate] = []
    projected, limited = _calendar_read_error_projection(structured)
    if projected is not None:
        projected_candidates, projected_limited = _calendar_control_candidates(
            projected,
            channel="structured",
        )
        candidates.extend(projected_candidates)
        limited |= projected_limited

    limited |= len(texts) > MAX_DIAGNOSTIC_TEXT_BLOCKS
    for index, original in enumerate(texts[:MAX_DIAGNOSTIC_TEXT_BLOCKS]):
        encoded = original.encode("utf-8")
        if len(encoded) > MAX_RESPONSE_BYTES:
            limited = True
            continue
        try:
            parsed = json.loads(original)
        except RecursionError:
            limited = True
            continue
        except ValueError:
            wrapper_pattern = (
                r"(?:Request\s+failed\s*[:=-]\s*)?"
                if trusted_error_text
                else ""
            )
            code_control = (
                r"(?:error\s+)?code\s*[:=]\s*"
                r"(?:[A-Za-z][A-Za-z0-9_.-]{1,63}\b)?"
            )
            status_control = (
                r"(?:HTTP\s+[1-5]\d\d\b|"
                r"(?:statusCode|httpStatusCode|status)"
                r"\s*[:=]\s*[1-5]\d\d\b)"
                r"(?:\s+(?:Forbidden|TooManyRequests))?"
                r"(?:\s*(?:[,|/-]\s*)?"
                + code_control
                + r")?"
            )
            control_clause = (
                r"(?:" + status_control + r"|" + code_control + r")"
            )
            control_match = re.match(
                r"(?is)^\s*"
                + wrapper_pattern
                + r"(?:error\b\s*[:=-]?\s*)?"
                + r"(?P<control>"
                + control_clause
                + r"(?:\s*;\s*"
                + control_clause
                + r")*)",
                original,
            )
            if not control_match:
                continue
            control_text = control_match.group("control")
            control_encoded = control_text.encode("utf-8")
            if len(control_encoded) > MAX_DIAGNOSTIC_TEXT_BYTES:
                control_text = control_encoded[
                    :MAX_DIAGNOSTIC_TEXT_BYTES
                ].decode(
                    "utf-8",
                    errors="ignore",
                )
                limited = True
            plain_candidates = _calendar_plain_control_candidates(
                control_text,
                channel=f"text-{index}",
            )
            if not plain_candidates:
                plain_candidates.append(
                    _DiagnosticCandidate(
                        status=0,
                        code="UnknownErrorCode",
                        status_path=None,
                        code_path=f"text-{index}:plain-code",
                    )
                )
            candidates.extend(plain_candidates)
        else:
            text_projection, text_limited = _calendar_read_error_projection(
                parsed
            )
            limited |= text_limited
            if text_projection is not None:
                text_candidates, projected_limited = (
                    _calendar_control_candidates(
                        text_projection,
                        channel=f"text-json-{index}",
                    )
                )
                candidates.extend(text_candidates)
                limited |= projected_limited

    statuses = {candidate.status for candidate in candidates if candidate.status}
    codes = {candidate.code for candidate in candidates if candidate.code}
    status_paths = {
        candidate.status_path
        for candidate in candidates
        if candidate.status_path
    }
    code_paths = {
        candidate.code_path
        for candidate in candidates
        if candidate.code_path
    }
    invalid = any(candidate.invalid for candidate in candidates)
    conflict = limited
    conflict |= (
        len(statuses) > 1
        or len(codes) > 1
        or invalid
        or (
            "UnknownErrorCode" in codes
            and (
                not statuses
                or any(200 <= status < 300 for status in statuses)
            )
        )
        or (any(200 <= status < 300 for status in statuses) and bool(codes))
    )
    status = next(iter(statuses)) if len(statuses) == 1 and not conflict else 0
    code = (
        next(iter(codes))
        if len(codes) == 1 and not conflict
        else "InvalidResponse"
    )
    return status, code, WorkIQDiagnostic(
        status_path=(
            sorted(status_paths)[0]
            if status_paths and not conflict
            else None
        ),
        code_path=(
            sorted(code_paths)[0]
            if code_paths and not conflict
            else None
        ),
        conflict=conflict,
    )


def _calendar_read_envelope_failure(
    structured: object,
    texts: list[str],
) -> WorkIQError | None:
    status, code, diagnostic = _calendar_read_error_channels(
        structured,
        texts,
    )
    if (
        not diagnostic.conflict
        and status < 400
        and diagnostic.code_path is None
    ):
        return None
    return _tool_failure(
        status,
        code,
        origin=WorkIQErrorOrigin.RESPONSE_VALIDATION,
        operation=WorkIQOperation.READ_CALENDAR,
        exception_class=WorkIQExceptionClass.RESPONSE_VALIDATION,
        diagnostic=diagnostic,
    )


def _tool_failure(
    status: int,
    code: str,
    *,
    origin: WorkIQErrorOrigin,
    operation: WorkIQOperation,
    exception_class: WorkIQExceptionClass,
    diagnostic: WorkIQDiagnostic | None = None,
) -> WorkIQError:
    if operation is WorkIQOperation.READ_CALENDAR:
        denial_code = code in {"AccessDenied", "ConsentRequired", "MissingScope"}
        transient_code = code in {
            "MCPTimeout",
            "RequestTimeout",
            "TooManyRequests",
        }
        conflicting_classification = (
            status in {401, 403} and transient_code
        ) or (
            (status in {408, 429} or status >= 500) and denial_code
        )
        if conflicting_classification:
            status = 0
            code = "InvalidResponse"
            diagnostic = replace(
                diagnostic or WorkIQDiagnostic(),
                conflict=True,
            )
    return WorkIQError(
        status,
        code,
        origin=origin,
        operation=operation,
        exception_class=exception_class,
        diagnostic=diagnostic,
    )


def _tool_error_failure(
    result: object,
    *,
    operation: WorkIQOperation,
) -> WorkIQError:
    structured = getattr(result, "structuredContent", None)
    texts = [
        item.text
        for item in getattr(result, "content", [])
        if isinstance(item, TextContent)
    ]
    if operation is WorkIQOperation.READ_CALENDAR:
        status, code, diagnostic = _calendar_read_error_channels(
            structured,
            texts,
            trusted_error_text=True,
        )
    else:
        status, code, diagnostic = _project_error_channels(structured, texts)
    return _tool_failure(
        status,
        code,
        origin=WorkIQErrorOrigin.TOOL_ERROR_RESULT,
        operation=operation,
        exception_class=WorkIQExceptionClass.TOOL_ERROR_RESULT,
        diagnostic=diagnostic,
    )


def _mcp_failure(
    error: McpError,
    *,
    operation: WorkIQOperation,
) -> WorkIQError:
    texts = [error.error.message] if error.error.message else []
    if operation is WorkIQOperation.READ_CALENDAR:
        status, code, diagnostic = _calendar_read_error_channels(
            error.error.data,
            texts,
            trusted_error_text=True,
        )
    else:
        status, code, diagnostic = _project_error_channels(
            error.error.data,
            texts,
            structured_channel="mcp-data",
            text_channel="mcp-message",
        )
    if error.error.code == 408:
        status = 408
        code = "MCPTimeout"
        diagnostic = replace(
            diagnostic,
            status_path=diagnostic.status_path or "mcp-protocol",
            code_path=diagnostic.code_path or "mcp-protocol",
        )
    elif (
        operation is not WorkIQOperation.READ_CALENDAR
        and diagnostic.code_path is None
    ):
        code = "InvalidResponse"
    return _tool_failure(
        status,
        code,
        origin=WorkIQErrorOrigin.MCP_EXCEPTION,
        operation=operation,
        exception_class=WorkIQExceptionClass.MCP_ERROR,
        diagnostic=diagnostic,
    )


def _parse_datetime(value: DateTimeZone, manager_zone: ZoneInfo) -> datetime:
    try:
        parsed = datetime.fromisoformat(value.date_time.replace("Z", "+00:00"))
    except ValueError:
        raise WorkIQError(200, "InvalidCalendarDateTime") from None
    if parsed.tzinfo is not None:
        return parsed.astimezone(manager_zone)
    try:
        source_zone = ZoneInfo(value.time_zone)
    except ZoneInfoNotFoundError:
        if value.time_zone.upper() != "UTC":
            raise WorkIQError(200, "UnsupportedCalendarTimeZone") from None
        source_zone = ZoneInfo("UTC")
    return parsed.replace(tzinfo=source_zone).astimezone(manager_zone)


def _event_datetime_in_zone(value: datetime, event_zone: ZoneInfo) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise _invalid_event_input()
    try:
        localized = value.astimezone(event_zone)
    except OverflowError:
        raise _invalid_event_input() from None
    if (
        localized.replace(tzinfo=None) != value.replace(tzinfo=None)
        or localized.utcoffset() != value.utcoffset()
    ):
        raise _invalid_event_input()
    return localized


def _local_clock_is_ambiguous(value: datetime, event_zone: ZoneInfo) -> bool:
    local_naive = value.astimezone(event_zone).replace(tzinfo=None)
    instants: set[datetime] = set()
    for fold in (0, 1):
        candidate = local_naive.replace(tzinfo=event_zone, fold=fold)
        try:
            instant = candidate.astimezone(timezone.utc)
            roundtrip = instant.astimezone(event_zone)
        except OverflowError:
            raise _invalid_event_input() from None
        if roundtrip.replace(tzinfo=None) == local_naive:
            instants.add(instant)
    return len(instants) > 1


def _invalid_event_input() -> WorkIQError:
    return WorkIQError(
        400,
        "InvalidEventInput",
        origin=WorkIQErrorOrigin.LOCAL_VALIDATION,
        operation=WorkIQOperation.CREATE_EVENT,
        exception_class=WorkIQExceptionClass.LOCAL_VALIDATION,
        diagnostic=WorkIQDiagnostic(
            status_path="local-input:validation",
            code_path="local-input:validation",
        ),
    )


def _response_validation_error(
    status: int,
    code: str,
    *,
    operation: WorkIQOperation,
    evidence: object,
) -> WorkIQError:
    return _tool_failure(
        status,
        code,
        origin=WorkIQErrorOrigin.RESPONSE_VALIDATION,
        operation=operation,
        exception_class=WorkIQExceptionClass.RESPONSE_VALIDATION,
    )


def _clean_text(value: str | None, fallback: str, limit: int = 200) -> str:
    cleaned = " ".join((value or "").split())
    return (cleaned or fallback)[:limit]


class _EventBodyTextParser(HTMLParser):
    _BLOCK_TAGS = frozenset({"br", "div", "li", "ol", "p", "ul"})
    _IGNORED_TAGS = frozenset({"head", "script", "style"})

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._ignored_depth = 0
        self._parts: list[str] = []

    def handle_starttag(
        self,
        tag: str,
        attrs: list[tuple[str, str | None]],
    ) -> None:
        del attrs
        if tag in self._IGNORED_TAGS:
            self._ignored_depth += 1
        elif self._ignored_depth == 0 and tag in self._BLOCK_TAGS:
            self._parts.append(" ")

    def handle_startendtag(
        self,
        tag: str,
        attrs: list[tuple[str, str | None]],
    ) -> None:
        del attrs
        if self._ignored_depth == 0 and tag in self._BLOCK_TAGS:
            self._parts.append(" ")

    def handle_endtag(self, tag: str) -> None:
        if tag in self._IGNORED_TAGS and self._ignored_depth > 0:
            self._ignored_depth -= 1
        elif self._ignored_depth == 0 and tag in self._BLOCK_TAGS:
            self._parts.append(" ")

    def handle_data(self, data: str) -> None:
        if self._ignored_depth == 0:
            self._parts.append(data)

    def text(self) -> str:
        return "".join(self._parts)


def _event_body_text(body: RawEventBody | None) -> str | None:
    if body is None:
        return None
    content = body.content
    if body.content_type.casefold() == "html":
        parser = _EventBodyTextParser()
        parser.feed(content)
        parser.close()
        content = parser.text()
    return _clean_text(content, "", 2000) or None


def _weekly_recurrence(
    recurrence: RawPatternedRecurrence | None,
) -> tuple[tuple[str, ...], date | None]:
    if (
        recurrence is None
        or recurrence.pattern.pattern_type.casefold() != "weekly"
        or recurrence.pattern.interval != 1
    ):
        return (), None
    weekdays = tuple(
        day.casefold()
        for day in recurrence.pattern.days_of_week or ()
        if day.casefold() in _WEEKDAY_NAMES
    )
    range_type = recurrence.range.range_type.casefold()
    if range_type == "noend":
        return weekdays, None
    if range_type == "enddate" and recurrence.range.end_date != date.min:
        return weekdays, recurrence.range.end_date
    return (), None


def _sanitize_event(raw: RawCalendarEvent, manager_zone: ZoneInfo) -> CalendarEvent:
    start = _parse_datetime(raw.start, manager_zone)
    end = _parse_datetime(raw.end, manager_zone)
    if end.astimezone(timezone.utc) <= start.astimezone(timezone.utc):
        raise WorkIQError(200, "InvalidCalendarInterval")
    is_private = (raw.sensitivity or "").lower() == "private"
    show_as = (raw.show_as or "unknown").lower()
    if show_as not in {"free", "tentative", "busy", "oof", "workingelsewhere"}:
        show_as = "unknown"
    return CalendarEvent(
        title="[Private event]" if is_private else _clean_text(raw.subject, "(No title)"),
        start=start,
        end=end,
        location=None if is_private else _clean_text(
            raw.location.display_name if raw.location else None, "", 200
        ) or None,
        is_all_day=raw.is_all_day,
        is_cancelled=raw.is_cancelled,
        show_as=show_as,
        event_type=raw.event_type,
        is_private=is_private,
    )


def _sanitize_availability_event(
    raw: RawAvailabilityEvent,
    manager_zone: ZoneInfo,
) -> CalendarEvent:
    start = _parse_datetime(raw.start, manager_zone)
    end = _parse_datetime(raw.end, manager_zone)
    if end.astimezone(timezone.utc) <= start.astimezone(timezone.utc):
        raise WorkIQError(200, "InvalidCalendarInterval")
    show_as = (raw.show_as or "unknown").lower()
    if show_as not in {"free", "tentative", "busy", "oof", "workingelsewhere"}:
        show_as = "unknown"
    return CalendarEvent(
        title="[Private event]"
        if (raw.sensitivity or "").lower() == "private"
        else "(Calendar item)",
        start=start,
        end=end,
        location=None,
        is_all_day=raw.is_all_day,
        is_cancelled=raw.is_cancelled,
        show_as=show_as,
        event_type=raw.event_type,
        is_private=(raw.sensitivity or "").lower() == "private",
    )


class CalendarWorkIQ:
    def __init__(self, session: ClientSession):
        self.session = session

    async def get_schedule(
        self, request: ScheduleProbeRequest
    ) -> ScheduleAvailability:
        payload = {
            "schedules": [request.email],
            "startTime": {
                "dateTime": request.start.strftime("%Y-%m-%dT%H:%M:%S"),
                "timeZone": request.timezone_name,
            },
            "endTime": {
                "dateTime": request.end.strftime("%Y-%m-%dT%H:%M:%S"),
                "timeZone": request.timezone_name,
            },
            "availabilityViewInterval": request.interval_minutes,
        }
        operation = WorkIQOperation.GET_SCHEDULE
        try:
            result = await self.session.call_tool(
                "do_action",
                {
                    "actionUrl": GET_SCHEDULE_PATH,
                    "jsonBody": json.dumps(payload, ensure_ascii=True, separators=(",", ":")),
                },
            )
        except McpError as error:
            raise _mcp_failure(error, operation=operation) from None
        if result.isError:
            raise _tool_error_failure(result, operation=operation)

        def invalid_response() -> WorkIQError:
            return _response_validation_error(
                0, "InvalidScheduleResponse", operation=operation, evidence=None,
            )

        response = result.structuredContent
        texts = [item.text for item in result.content if isinstance(item, TextContent)]
        if any(not isinstance(item, TextContent) for item in result.content):
            raise invalid_response()
        if len(texts) > 1 or any(
            len(text.encode("utf-8")) > MAX_RESPONSE_BYTES for text in texts
        ):
            raise invalid_response()
        if texts:
            try:
                text_response = json.loads(texts[0])
                if response is not None and response != text_response:
                    raise invalid_response()
            except (ValueError, RecursionError):
                raise invalid_response() from None
            response = text_response
        if not isinstance(response, dict):
            raise invalid_response()
        try:
            if len(json.dumps(response).encode("utf-8")) > MAX_RESPONSE_BYTES:
                raise invalid_response()
        except (RecursionError, ValueError):
            raise invalid_response() from None
        if (
            response.get("error") is not None
            or response.get("code") is not None
            or response.get("@odata.nextLink")
        ):
            raise invalid_response()
        if "results" in response:
            if "statusCode" in response and (
                type(response["statusCode"]) is not int or response["statusCode"] != 200
            ):
                raise invalid_response()
            results = response["results"]
            if not isinstance(results, list) or len(results) != 1:
                raise invalid_response()
            response = results[0]
        if (
            not isinstance(response, dict)
            or type(response.get("statusCode")) is not int
        ):
            raise invalid_response()
        if response["statusCode"] != 200:
            status, code = _error_details(response)
            raise _response_validation_error(
                status, code, operation=operation, evidence=None,
            )
        if response.get("error") is not None or response.get("code") is not None:
            raise invalid_response()
        data = response.get("data")
        if not isinstance(data, dict) or data.get("@odata.nextLink") or data.get("error") is not None:
            raise invalid_response()
        values = data.get("value")
        if not isinstance(values, list) or len(values) != 1:
            raise invalid_response()
        schedule = values[0]
        if (
            not isinstance(schedule, dict)
            or not isinstance(schedule.get("scheduleId"), str)
            or schedule["scheduleId"].casefold() != request.email.casefold()
            or schedule.get("error") is not None
        ):
            raise invalid_response()
        view = schedule.get("availabilityView")
        if not isinstance(view, str) or len(view) != request.slot_count:
            raise invalid_response()
        statuses = {
            "0": ScheduleStatus.FREE_OR_WORKING_ELSEWHERE,
            "1": ScheduleStatus.TENTATIVE,
            "2": ScheduleStatus.BUSY,
            "3": ScheduleStatus.OUT_OF_OFFICE,
        }
        return ScheduleAvailability(tuple(statuses.get(value, ScheduleStatus.UNKNOWN) for value in view))

    async def _call_fetch(
        self,
        entity_url: str,
        operation: WorkIQOperation = WorkIQOperation.OTHER,
    ) -> dict[str, Any]:
        try:
            result = await self.session.call_tool("fetch", {"entityUrls": [entity_url]})
        except McpError as error:
            if operation in {
                WorkIQOperation.CREATE_EVENT,
                WorkIQOperation.READ_CALENDAR,
            }:
                raise _mcp_failure(
                    error,
                    operation=operation,
                ) from None
            if error.error.code == 408:
                raise _tool_failure(
                    408,
                    "MCPTimeout",
                    origin=WorkIQErrorOrigin.MCP_EXCEPTION,
                    operation=operation,
                    exception_class=WorkIQExceptionClass.MCP_ERROR,
                ) from None
            status, code = _error_details(error.error.data)
            raise _tool_failure(
                status,
                code or "MCPRequestFailed",
                origin=WorkIQErrorOrigin.MCP_EXCEPTION,
                operation=operation,
                exception_class=WorkIQExceptionClass.MCP_ERROR,
            ) from None
        if result.isError:
            if operation in {
                WorkIQOperation.CREATE_EVENT,
                WorkIQOperation.READ_CALENDAR,
            }:
                raise _tool_error_failure(
                    result,
                    operation=operation,
                )
            detail = result.structuredContent
            status, code = _error_details(detail)
            raise _tool_failure(
                status,
                code or "ToolRequestFailed",
                origin=WorkIQErrorOrigin.TOOL_ERROR_RESULT,
                operation=operation,
                exception_class=WorkIQExceptionClass.TOOL_ERROR_RESULT,
            )
        if operation is WorkIQOperation.CREATE_EVENT:
            conflicting = _successful_result_error(
                result,
                operation=operation,
            )
            if conflicting is not None:
                raise conflicting
        elif operation is WorkIQOperation.READ_CALENDAR:
            conflicting = _calendar_read_envelope_failure(
                result.structuredContent,
                [
                    item.text
                    for item in result.content
                    if isinstance(item, TextContent)
                ],
            )
            if conflicting is not None:
                raise conflicting
        elif operation is WorkIQOperation.GET_EVENT:
            diagnostic_texts = (
                []
                if result.structuredContent is not None
                else [
                    item.text
                    for item in result.content
                    if isinstance(item, TextContent)
                ]
            )
            status, code, diagnostic = _project_error_channels(
                result.structuredContent,
                diagnostic_texts,
            )
            if diagnostic.conflict:
                raise _tool_failure(
                    status,
                    code,
                    origin=WorkIQErrorOrigin.RESPONSE_VALIDATION,
                    operation=operation,
                    exception_class=WorkIQExceptionClass.RESPONSE_VALIDATION,
                    diagnostic=diagnostic,
                )
        data = result.structuredContent
        if data is None:
            texts = [item.text for item in result.content if isinstance(item, TextContent)]
            if len(texts) != 1 or len(texts[0].encode("utf-8")) > MAX_RESPONSE_BYTES:
                if operation != WorkIQOperation.OTHER:
                    raise _response_validation_error(
                        0,
                        "InvalidResponse",
                        operation=operation,
                        evidence=None,
                    )
                raise WorkIQError(0, "InvalidResponse")
            try:
                data = json.loads(texts[0])
            except ValueError:
                if operation != WorkIQOperation.OTHER:
                    raise _response_validation_error(
                        0,
                        "InvalidJson",
                        operation=operation,
                        evidence=None,
                    ) from None
                raise WorkIQError(0, "InvalidJson") from None
        if not isinstance(data, dict):
            if operation != WorkIQOperation.OTHER:
                raise _response_validation_error(
                    0,
                    "InvalidResponse",
                    operation=operation,
                    evidence=data,
                )
            raise WorkIQError(0, "InvalidResponse")
        try:
            encoded_size = len(json.dumps(data).encode("utf-8"))
        except (RecursionError, ValueError):
            if operation != WorkIQOperation.OTHER:
                raise _response_validation_error(
                    0,
                    "InvalidResponse",
                    operation=operation,
                    evidence=data,
                ) from None
            raise WorkIQError(0, "InvalidResponse") from None
        if encoded_size > MAX_RESPONSE_BYTES:
            if operation != WorkIQOperation.OTHER:
                raise _response_validation_error(
                    0,
                    "ResponseTooLarge",
                    operation=operation,
                    evidence=data,
                )
            raise WorkIQError(0, "ResponseTooLarge")
        return data

    async def _call_write_tool(
        self,
        tool_name: str,
        arguments: dict[str, Any],
        operation: WorkIQOperation,
        *,
        accepted_statuses: frozenset[int] | None = None,
        invalid_json_code: str = "InvalidResponse",
        oversized_text_code: str = "ResponseTooLarge",
    ) -> dict[str, Any]:
        try:
            result = await self.session.call_tool(tool_name, arguments)
        except McpError as error:
            raise _mcp_failure(error, operation=operation) from None
        if result.isError:
            raise _tool_error_failure(result, operation=operation)
        conflicting = _successful_result_error(result, operation=operation)
        if conflicting is not None:
            raise conflicting
        data: object = result.structuredContent
        if data is None:
            texts = [item.text for item in result.content if isinstance(item, TextContent)]
            if len(texts) != 1:
                raise _response_validation_error(
                    0,
                    "InvalidResponse",
                    operation=operation,
                    evidence=None,
                )
            if len(texts[0].encode("utf-8")) > MAX_RESPONSE_BYTES:
                raise _response_validation_error(
                    0,
                    oversized_text_code,
                    operation=operation,
                    evidence=None,
                )
            try:
                data = json.loads(texts[0])
            except ValueError:
                raise _response_validation_error(
                    0,
                    invalid_json_code,
                    operation=operation,
                    evidence=None,
                ) from None
        if not isinstance(data, dict):
            raise _response_validation_error(
                0,
                "InvalidResponse",
                operation=operation,
                evidence=data,
            )
        try:
            encoded_size = len(json.dumps(data).encode("utf-8"))
        except (RecursionError, ValueError):
            raise _response_validation_error(
                0,
                "InvalidResponse",
                operation=operation,
                evidence=data,
            ) from None
        if encoded_size > MAX_RESPONSE_BYTES:
            raise _response_validation_error(
                0,
                "ResponseTooLarge",
                operation=operation,
                evidence=data,
            )
        if accepted_statuses is not None:
            status, code, diagnostic = _project_error_channels(
                data,
                [],
                structured_channel="success-envelope",
            )
            if status not in accepted_statuses:
                raise WorkIQError(
                    status,
                    code,
                    origin=WorkIQErrorOrigin.RESPONSE_VALIDATION,
                    operation=operation,
                    exception_class=WorkIQExceptionClass.RESPONSE_VALIDATION,
                    diagnostic=diagnostic,
                )
        return data

    async def _call_create_entity(
        self,
        parent_url: str,
        payload: dict[str, Any],
    ) -> dict[str, Any]:
        return await self._call_write_tool(
            "create_entity",
            {
                "parentUrl": parent_url,
                "jsonBody": json.dumps(
                    payload,
                    ensure_ascii=True,
                    separators=(",", ":"),
                ),
            },
            WorkIQOperation.CREATE_EVENT,
            invalid_json_code="InvalidJson",
            oversized_text_code="InvalidResponse",
        )

    async def _fetch_one(
        self,
        entity_url: str,
        operation: WorkIQOperation = WorkIQOperation.OTHER,
    ) -> dict[str, Any]:
        response = await self._call_fetch(
            entity_url,
            operation,
        )
        results = response.get("results")
        if not isinstance(results, list) or len(results) != 1:
            if operation != WorkIQOperation.OTHER:
                raise _response_validation_error(
                    0,
                    "InvalidIdentityResponse",
                    operation=operation,
                    evidence=response,
                )
            raise WorkIQError(0, "InvalidIdentityResponse")
        item = results[0]
        if not isinstance(item, dict):
            if operation != WorkIQOperation.OTHER:
                raise _response_validation_error(
                    0,
                    "InvalidIdentityResponse",
                    operation=operation,
                    evidence=response,
                )
            raise WorkIQError(0, "InvalidIdentityResponse")
        status, code = _error_details(item)
        if not status:
            if operation != WorkIQOperation.OTHER:
                raise _response_validation_error(
                    0,
                    "InvalidIdentityStatus",
                    operation=operation,
                    evidence=response,
                )
            raise WorkIQError(0, "InvalidIdentityStatus")
        if not 200 <= status < 300:
            if operation != WorkIQOperation.OTHER:
                raise _response_validation_error(
                    status,
                    code,
                    operation=operation,
                    evidence=response,
                )
            raise WorkIQError(status, code, operation=operation)
        data = item.get("data")
        if not isinstance(data, dict):
            if operation != WorkIQOperation.OTHER:
                raise _response_validation_error(
                    0,
                    "InvalidIdentityResponse",
                    operation=operation,
                    evidence=response,
                )
            raise WorkIQError(0, "InvalidIdentityResponse")
        return data

    async def _fetch_calendar_data(self, entity_url: str) -> dict[str, Any]:
        operation = WorkIQOperation.READ_CALENDAR
        response = await self._call_fetch(entity_url, operation)
        conflicting = _calendar_read_envelope_failure(response, [])
        if conflicting is not None:
            raise conflicting
        results = response.get("results")
        if not isinstance(results, list) or len(results) != 1:
            raise _response_validation_error(
                0,
                "InvalidResponse",
                operation=operation,
                evidence=response,
            )
        item = results[0]
        if not isinstance(item, dict):
            raise _response_validation_error(
                0,
                "InvalidResponse",
                operation=operation,
                evidence=response,
            )
        status, code = _error_details(item)
        if not status:
            raise _response_validation_error(
                0,
                "InvalidStatus",
                operation=operation,
                evidence=response,
            )
        if not 200 <= status < 300:
            raise _response_validation_error(
                status,
                code,
                operation=operation,
                evidence=response,
            )
        data = item.get("data")
        if not isinstance(data, dict):
            raise _response_validation_error(
                0,
                "InvalidResponse",
                operation=operation,
                evidence=response,
            )
        return data

    async def resolve_identity(self) -> IdentityBinding:
        profile_data = await self._fetch_one(
            "/me?$select=id,mail,userPrincipalName"
        )
        manager_data = await self._fetch_one("/me/manager?$select=id")
        try:
            profile = RawAgentProfile.model_validate(profile_data)
            manager = RawManagerProfile.model_validate(manager_data)
        except ValidationError:
            raise WorkIQError(200, "InvalidIdentityResponse") from None
        mailbox = (profile.mail or profile.user_principal_name or "").strip()
        if (
            not mailbox
            or len(mailbox) > 320
            or mailbox.count("@") != 1
            or any(character.isspace() for character in mailbox)
        ):
            raise WorkIQError(200, "InvalidAgentMailbox")
        if not _is_guid(profile.id) or not _is_guid(manager.id):
            raise WorkIQError(200, "InvalidIdentityResponse")
        return IdentityBinding(
            agent_user_id=profile.id.lower(),
            agent_mailbox=mailbox,
            manager_id=manager.id.lower(),
        )

    async def create_event(
        self,
        owner: str,
        *,
        subject: str,
        start: datetime,
        end: datetime,
        timezone_name: str,
        transaction_id: str,
        description: str | None = None,
        location: str | None = None,
        required_attendee_emails: list[str] | None = None,
        teams_meeting: bool = False,
        recurrence_weekdays: list[str] | None = None,
        recurrence_end_date: date | None = None,
    ) -> CreatedEventReceipt:
        if not _is_guid(owner):
            raise _invalid_event_input()
        if not _is_guid(transaction_id):
            raise _invalid_event_input()
        if not subject.strip() or len(subject) > 200:
            raise _invalid_event_input()
        if description is not None and len(description) > 2000:
            raise _invalid_event_input()
        if location is not None and (
            not location.strip() or len(location) > 300
        ):
            raise _invalid_event_input()
        attendees = required_attendee_emails or []
        if (
            len(attendees) > 20
            or len({value.casefold() for value in attendees}) != len(attendees)
            or any(not _EMAIL_ADDRESS.fullmatch(value) for value in attendees)
        ):
            raise _invalid_event_input()
        weekdays = recurrence_weekdays or []
        if (
            len(weekdays) > 7
            or len(set(weekdays)) != len(weekdays)
            or any(value not in _WEEKDAY_NAMES for value in weekdays)
            or (
                recurrence_end_date is not None
                and (
                    not weekdays
                    or recurrence_end_date < start.date()
                )
            )
        ):
            raise _invalid_event_input()
        try:
            event_zone = ZoneInfo(timezone_name)
        except ZoneInfoNotFoundError:
            raise _invalid_event_input() from None
        start = _event_datetime_in_zone(start, event_zone)
        end = _event_datetime_in_zone(end, event_zone)
        try:
            invalid_order = (
                end.astimezone(timezone.utc)
                <= start.astimezone(timezone.utc)
            )
        except OverflowError:
            raise _invalid_event_input() from None
        if invalid_order:
            raise _invalid_event_input()
        start_payload = start
        end_payload = end
        payload_timezone = timezone_name
        if _local_clock_is_ambiguous(start, event_zone) or (
            _local_clock_is_ambiguous(end, event_zone)
        ):
            if weekdays:
                raise _invalid_event_input()
            start_payload = start.astimezone(timezone.utc)
            end_payload = end.astimezone(timezone.utc)
            payload_timezone = "UTC"
        payload = {
            "subject": subject.strip(),
            "start": {
                "dateTime": start_payload.strftime("%Y-%m-%dT%H:%M:%S"),
                "timeZone": payload_timezone,
            },
            "end": {
                "dateTime": end_payload.strftime("%Y-%m-%dT%H:%M:%S"),
                "timeZone": payload_timezone,
            },
            "attendees": [
                {
                    "emailAddress": {"address": address},
                    "type": "required",
                }
                for address in attendees
            ],
            "transactionId": transaction_id,
        }
        if description is not None:
            payload["body"] = {
                "contentType": "Text",
                "content": description,
            }
        if location is not None:
            payload["location"] = {"displayName": location}
        if teams_meeting:
            payload["isOnlineMeeting"] = True
            payload["onlineMeetingProvider"] = "teamsForBusiness"
        if weekdays:
            payload["recurrence"] = {
                "pattern": {
                    "type": "weekly",
                    "interval": 1,
                    "daysOfWeek": weekdays,
                },
                "range": {
                    "type": "endDate" if recurrence_end_date else "noEnd",
                    "startDate": start.date().isoformat(),
                },
            }
            if recurrence_end_date is not None:
                payload["recurrence"]["range"]["endDate"] = (
                    recurrence_end_date.isoformat()
                )
        path = f"/users/{quote(owner, safe='')}/calendar/events"
        try:
            data = await self._call_create_entity(path, payload)
            status, code, diagnostic = _project_error_channels(
                data,
                [],
                structured_channel="success-envelope",
            )
            if status != 201:
                raise WorkIQError(
                    status,
                    code,
                    origin=WorkIQErrorOrigin.RESPONSE_VALIDATION,
                    operation=WorkIQOperation.CREATE_EVENT,
                    exception_class=WorkIQExceptionClass.RESPONSE_VALIDATION,
                    diagnostic=diagnostic,
                )
            created = RawCreateEntityResponse.model_validate(data)
        except WorkIQError as error:
            raise error.classify_validation(WorkIQOperation.CREATE_EVENT) from None
        except ValidationError:
            raise WorkIQError(
                200,
                "InvalidResponse",
                origin=WorkIQErrorOrigin.RESPONSE_VALIDATION,
                operation=WorkIQOperation.CREATE_EVENT,
                exception_class=WorkIQExceptionClass.RESPONSE_VALIDATION,
            ) from None
        join_url = (
            created.data.online_meeting.join_url
            if created.data.online_meeting is not None
            else None
        ) or created.data.online_meeting_url
        return CreatedEventReceipt(
            event_id=created.data.id,
            teams_join_url_verified=_is_https_url(join_url),
            is_organizer=created.data.is_organizer,
        )

    async def get_event(
        self,
        owner: str,
        event_id: str,
        manager_zone: ZoneInfo,
    ) -> MutableCalendarEvent:
        if not _is_guid(owner) or not event_id or len(event_id) > 512:
            raise _invalid_event_input()
        fields = (
            "id,subject,start,end,attendees,body,location,isOnlineMeeting,"
            "recurrence,isOrganizer,isCancelled,type,sensitivity"
        )
        path = (
            f"/users/{quote(owner, safe='')}/events/"
            f"{quote(event_id, safe='')}?$select={quote(fields, safe=',@')}"
        )
        try:
            raw = RawMutableCalendarEvent.model_validate(
                await self._fetch_one(path, WorkIQOperation.GET_EVENT)
            )
            start = _parse_datetime(raw.start, manager_zone)
            end = _parse_datetime(raw.end, manager_zone)
        except WorkIQError:
            raise
        except (ValidationError, ValueError, ZoneInfoNotFoundError):
            raise _response_validation_error(
                200,
                "InvalidCalendarEvent",
                operation=WorkIQOperation.GET_EVENT,
                evidence=None,
            ) from None
        attendees = tuple(
            EventAttendee(
                email_address=dict(attendee.email_address),
                attendee_type=attendee.attendee_type,
            )
            for attendee in raw.attendees
            if attendee.address
        )
        if len(attendees) != len(raw.attendees):
            raise _response_validation_error(
                200,
                "InvalidCalendarEvent",
                operation=WorkIQOperation.GET_EVENT,
                evidence=None,
            )
        recurrence_weekdays, recurrence_end_date = _weekly_recurrence(
            raw.recurrence
        )
        return MutableCalendarEvent(
            event_id=raw.event_id,
            subject=(raw.subject or "Untitled meeting").strip() or "Untitled meeting",
            start=start,
            end=end,
            timezone_name=manager_zone.key,
            attendees=attendees,
            is_organizer=raw.is_organizer,
            is_cancelled=raw.is_cancelled,
            event_type=raw.event_type,
            etag=raw.etag,
            description=_event_body_text(raw.body),
            location=_clean_text(
                raw.location.display_name if raw.location else None,
                "",
                300,
            )
            or None,
            teams_meeting=raw.is_online_meeting,
            recurrence_weekdays=recurrence_weekdays,
            recurrence_end_date=recurrence_end_date,
            recurrence_open_ended=(
                raw.recurrence is not None
                and raw.recurrence.range.range_type.casefold() == "noend"
            ),
            is_recurring=(
                raw.recurrence is not None
                or raw.event_type != "singleInstance"
            ),
            is_private=(raw.sensitivity or "").lower() == "private",
        )

    async def update_event(
        self,
        owner: str,
        event_id: str,
        *,
        etag: str,
        payload: dict[str, Any],
    ) -> None:
        if (
            not _is_guid(owner)
            or not event_id
            or len(event_id) > 512
            or not etag
            or len(etag) > 1000
            or not payload
        ):
            raise _invalid_event_input()
        path = f"/users/{quote(owner, safe='')}/events/{quote(event_id, safe='')}"
        await self._call_write_tool(
            "update_entity",
            {
                "entityUrl": path,
                "jsonBody": json.dumps(payload, separators=(",", ":")),
                "headers": {"If-Match": etag},
            },
            WorkIQOperation.UPDATE_EVENT,
            accepted_statuses=frozenset({200}),
        )

    async def cancel_event(
        self,
        owner: str,
        event_id: str,
        *,
        etag: str,
    ) -> None:
        if (
            not _is_guid(owner)
            or not event_id
            or len(event_id) > 512
            or not etag
            or len(etag) > 1000
        ):
            raise _invalid_event_input()
        path = (
            f"/users/{quote(owner, safe='')}/events/"
            f"{quote(event_id, safe='')}/cancel"
        )
        # Work IQ actions do not accept request headers. The caller binds the
        # approval to this eTag and re-reads immediately before invoking cancel.
        await self._call_write_tool(
            "do_action",
            {
                "actionUrl": path,
                "jsonBody": json.dumps({"Comment": ""}, separators=(",", ":")),
            },
            WorkIQOperation.CANCEL_EVENT,
            accepted_statuses=frozenset({202}),
        )

    async def calendar_view(
        self,
        owner: str,
        start: datetime,
        end: datetime,
        manager_zone: ZoneInfo,
    ) -> CalendarPage:
        if not owner.strip() or len(owner) > 320:
            raise ValueError("A configured manager calendar owner is required.")
        if start.tzinfo is None or end.tzinfo is None or not start < end:
            raise ValueError("Calendar boundaries must be increasing aware datetimes.")
        path = f"/users/{quote(owner, safe='')}/calendarView"
        params = {
            "startDateTime": start.isoformat(),
            "endDateTime": end.isoformat(),
            "$top": str(MAX_ITEMS),
            "$select": (
                "subject,start,end,location,isAllDay,isCancelled,"
                "showAs,sensitivity,type"
            ),
        }
        data = await self._fetch_calendar_data(f"{path}?{urlencode(params)}")
        values = data.get("value")
        if not isinstance(values, list) or len(values) > MAX_ITEMS:
            raise WorkIQError(200, "InvalidCollection")
        try:
            parsed_events = tuple(
                _sanitize_event(RawCalendarEvent.model_validate(value), manager_zone)
                for value in values
            )
        except ValidationError:
            raise WorkIQError(200, "InvalidCalendarEvent") from None
        events = tuple(
            event for event in parsed_events
            if (
                event.start_utc < end.astimezone(timezone.utc)
                and start.astimezone(timezone.utc) < event.end_utc
            )
        )
        return CalendarPage(
            events=tuple(
                sorted(events, key=lambda event: (event.start_utc, event.end_utc))
            ),
            incomplete=bool(data.get("@odata.nextLink")) or len(values) == MAX_ITEMS,
        )

    async def upcoming_meetings(
        self,
        owner: str,
        start: datetime,
        end: datetime,
        manager_zone: ZoneInfo,
    ) -> MeetingSearchPage:
        if not _is_guid(owner):
            raise _invalid_event_input()
        if start.tzinfo is None or end.tzinfo is None or not start < end:
            raise ValueError("Calendar boundaries must be increasing aware datetimes.")
        path = f"/users/{quote(owner, safe='')}/calendarView"
        params = {
            "startDateTime": start.isoformat(),
            "endDateTime": end.isoformat(),
            "$top": str(MAX_ITEMS),
            "$select": (
                "id,subject,start,end,isOrganizer,isCancelled,type,sensitivity"
            ),
        }
        data = await self._fetch_calendar_data(f"{path}?{urlencode(params)}")
        values = data.get("value")
        if not isinstance(values, list) or len(values) > MAX_ITEMS:
            raise WorkIQError(200, "InvalidCollection")
        events: list[MeetingSearchEvent] = []
        skipped_invalid_event = False
        for value in values:
            try:
                raw = RawMeetingSearchEvent.model_validate(value)
                event_start = _parse_datetime(raw.start, manager_zone)
                event_end = _parse_datetime(raw.end, manager_zone)
                if event_end.astimezone(timezone.utc) <= event_start.astimezone(
                    timezone.utc
                ):
                    raise ValueError("Calendar event interval is not increasing.")
                events.append(
                    MeetingSearchEvent(
                        event_id=raw.event_id,
                        subject=(
                            (raw.subject or "Untitled meeting").strip()
                            or "Untitled meeting"
                        ),
                        start=event_start,
                        end=event_end,
                        is_organizer=raw.is_organizer,
                        is_cancelled=raw.is_cancelled,
                        event_type=raw.event_type,
                        is_private=(raw.sensitivity or "").lower() == "private",
                    )
                )
            except (
                ValidationError,
                ValueError,
                ZoneInfoNotFoundError,
                WorkIQError,
            ):
                skipped_invalid_event = True
        start_utc = start.astimezone(timezone.utc)
        end_utc = end.astimezone(timezone.utc)
        eligible = tuple(
            event
            for event in events
            if start_utc < event.end.astimezone(timezone.utc)
            and event.start.astimezone(timezone.utc) < end_utc
        )
        return MeetingSearchPage(
            events=tuple(
                sorted(
                    eligible,
                    key=lambda event: (
                        event.start.astimezone(timezone.utc),
                        event.end.astimezone(timezone.utc),
                    ),
                )
            ),
            incomplete=(
                skipped_invalid_event
                or bool(data.get("@odata.nextLink"))
                or len(values) == MAX_ITEMS
            ),
        )

    async def availability_view(
        self,
        owner: str,
        start: datetime,
        end: datetime,
        manager_zone: ZoneInfo,
    ) -> CalendarPage:
        if not owner.strip() or len(owner) > 320:
            raise ValueError("A configured manager calendar owner is required.")
        if start.tzinfo is None or end.tzinfo is None or not start < end:
            raise ValueError("Calendar boundaries must be increasing aware datetimes.")
        path = f"/users/{quote(owner, safe='')}/calendarView"
        params = {
            "startDateTime": start.isoformat(),
            "endDateTime": end.isoformat(),
            "$top": str(MAX_ITEMS),
            "$select": "start,end,isAllDay,isCancelled,showAs,sensitivity,type",
        }
        data = await self._fetch_calendar_data(f"{path}?{urlencode(params)}")
        values = data.get("value")
        if not isinstance(values, list) or len(values) > MAX_ITEMS:
            raise WorkIQError(200, "InvalidCollection")
        try:
            parsed_events = tuple(
                _sanitize_availability_event(
                    RawAvailabilityEvent.model_validate(value),
                    manager_zone,
                )
                for value in values
            )
        except ValidationError:
            raise WorkIQError(200, "InvalidCalendarEvent") from None
        events = tuple(
            event for event in parsed_events
            if (
                event.start_utc < end.astimezone(timezone.utc)
                and start.astimezone(timezone.utc) < event.end_utc
            )
        )
        return CalendarPage(
            events=tuple(
                sorted(events, key=lambda event: (event.start_utc, event.end_utc))
            ),
            incomplete=bool(data.get("@odata.nextLink")) or len(values) == MAX_ITEMS,
        )

    async def probe_calendar_view(
        self,
        owner: str,
        start: datetime,
        end: datetime,
        manager_zone: ZoneInfo,
    ) -> CalendarProbe:
        if not owner.strip() or len(owner) > 320:
            raise ValueError("A verified manager calendar owner is required.")
        if start.tzinfo is None or end.tzinfo is None or not start < end:
            raise ValueError("Calendar boundaries must be increasing aware datetimes.")
        path = f"/users/{quote(owner, safe='')}/calendarView"
        params = {
            "startDateTime": start.isoformat(),
            "endDateTime": end.isoformat(),
            "$top": str(PROBE_MAX_ITEMS),
            "$select": "start,end",
        }
        data = await self._fetch_calendar_data(f"{path}?{urlencode(params)}")
        values = data.get("value")
        if not isinstance(values, list) or len(values) > PROBE_MAX_ITEMS:
            raise WorkIQError(200, "InvalidCollection")
        try:
            for value in values:
                event = RawCalendarProbeEvent.model_validate(value)
                event_start = _parse_datetime(event.start, manager_zone)
                event_end = _parse_datetime(event.end, manager_zone)
                if event_end.astimezone(timezone.utc) <= event_start.astimezone(
                    timezone.utc
                ):
                    raise WorkIQError(200, "InvalidCalendarInterval")
        except ValidationError:
            raise WorkIQError(200, "InvalidCalendarEvent") from None
        return CalendarProbe(
            incomplete=bool(data.get("@odata.nextLink"))
            or len(values) == PROBE_MAX_ITEMS,
        )
