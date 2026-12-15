"""Validated local-date windows for briefings and meeting searches."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from enum import StrEnum
from typing import Literal
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict, Field

MAX_BRIEFING_DAYS = 31
MAX_MEETING_SEARCH_DAYS = 14


class DateKind(StrEnum):
    EXPLICIT_DATE = "explicit_date"
    EXPLICIT_RANGE = "explicit_range"


WeekdayName = Literal[
    "monday",
    "tuesday",
    "wednesday",
    "thursday",
    "friday",
    "saturday",
    "sunday",
]

_WEEKDAYS: tuple[WeekdayName, ...] = (
    "monday",
    "tuesday",
    "wednesday",
    "thursday",
    "friday",
    "saturday",
    "sunday",
)


class DateSelection(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: DateKind
    year: int | None = Field(default=None, ge=1, le=9999)
    month: int | None = Field(default=None, ge=1, le=12)
    day: int | None = Field(default=None, ge=1, le=31)
    end_year: int | None = Field(default=None, ge=1, le=9999)
    end_month: int | None = Field(default=None, ge=1, le=12)
    end_day: int | None = Field(default=None, ge=1, le=31)


class DateWindowTooWideError(ValueError):
    def __init__(self, label: str, span_days: int, max_span_days: int):
        self.label = label
        self.span_days = span_days
        self.max_span_days = max_span_days
        super().__init__(
            f"The requested date range exceeds the {max_span_days}-day limit."
        )


@dataclass(frozen=True)
class DateWindow:
    label: str
    start_date: date
    end_date: date
    start: datetime
    end: datetime
    requested_end_date: date | None = None
    window_start_time: time | None = None
    window_end_time: time | None = None

    @property
    def span_days(self) -> int:
        return (self.end_date - self.start_date).days

    @property
    def has_explicit_bounds(self) -> bool:
        return self.window_start_time is not None

    @property
    def endpoint_date(self) -> date:
        return self.requested_end_date or self.end_date - timedelta(days=1)


def _explicit_date(
    year: int | None,
    month: int | None,
    day: int | None,
) -> date:
    if year is None or month is None or day is None:
        raise ValueError("The explicit date is incomplete.")
    try:
        return date(year, month, day)
    except ValueError as error:
        raise ValueError("The explicit date is invalid.") from error


def _add_days(value: date, days: int) -> date:
    try:
        return value + timedelta(days=days)
    except OverflowError as error:
        raise ValueError(
            "The requested calendar date is outside the supported range."
        ) from error


def next_named_weekday(
    weekday: WeekdayName,
    local_date: date,
) -> date:
    offset = (_WEEKDAYS.index(weekday) - local_date.weekday()) % 7
    return _add_days(local_date, offset)


def _friendly_range(start: date, end_inclusive: date) -> str:
    if start == end_inclusive:
        return f"{start.strftime('%A, %B')} {start.day}, {start.year}"
    if start.year == end_inclusive.year and start.month == end_inclusive.month:
        return (
            f"{start.strftime('%B')} {start.day}–{end_inclusive.day}, "
            f"{start.year}"
        )
    if start.year == end_inclusive.year:
        return (
            f"{start.strftime('%B')} {start.day}–"
            f"{end_inclusive.strftime('%B')} {end_inclusive.day}, {start.year}"
        )
    return (
        f"{start.strftime('%B')} {start.day}, {start.year}–"
        f"{end_inclusive.strftime('%B')} {end_inclusive.day}, "
        f"{end_inclusive.year}"
    )


def compile_date_window(
    selection: DateSelection,
    now: datetime,
    zone: ZoneInfo,
    *,
    max_span_days: int,
    allow_past: bool = False,
) -> DateWindow:
    local_date = now.astimezone(zone).date()
    kind = selection.kind
    if kind is DateKind.EXPLICIT_DATE:
        start_date = _explicit_date(
            selection.year,
            selection.month,
            selection.day,
        )
        end_date = _add_days(start_date, 1)
    elif kind is DateKind.EXPLICIT_RANGE:
        start_date = _explicit_date(
            selection.year,
            selection.month,
            selection.day,
        )
        end_inclusive = _explicit_date(
            selection.end_year,
            selection.end_month,
            selection.end_day,
        )
        end_date = _add_days(end_inclusive, 1)
    else:
        raise ValueError("The date selection is unsupported.")

    span_days = (end_date - start_date).days
    if span_days <= 0:
        raise ValueError("The requested date range is reversed.")
    if start_date < local_date and not allow_past:
        raise ValueError("The requested date range is in the past.")
    if span_days > max_span_days:
        raise DateWindowTooWideError(
            _friendly_range(start_date, end_date - timedelta(days=1)),
            span_days,
            max_span_days,
        )

    boundaries = [
        local_date_start(_add_days(start_date, offset), zone)
        for offset in range(span_days + 1)
    ]
    if any(
        left.astimezone(timezone.utc) >= right.astimezone(timezone.utc)
        for left, right in zip(boundaries, boundaries[1:])
    ):
        raise ValueError("The requested calendar date range is empty.")
    start = boundaries[0]
    end = boundaries[-1]
    if start.astimezone(timezone.utc) >= end.astimezone(timezone.utc):
        raise ValueError("The requested calendar date range is empty.")
    return DateWindow(
        label=_friendly_range(start_date, end_date - timedelta(days=1)),
        start_date=start_date,
        end_date=end_date,
        requested_end_date=end_date - timedelta(days=1),
        start=start,
        end=end,
    )


def local_date_start(value_date: date, zone: ZoneInfo) -> datetime:
    candidates: list[datetime] = []
    try:
        for fold in (0, 1):
            local_midnight = datetime.combine(
                value_date,
                time.min,
                zone,
            ).replace(fold=fold)
            roundtrip = local_midnight.astimezone(timezone.utc).astimezone(zone)
            if roundtrip.date() == value_date:
                candidates.append(roundtrip)
    except (OverflowError, ValueError) as error:
        raise ValueError(
            "The requested calendar date is outside the supported range."
        ) from error
    if not candidates:
        raise ValueError("The requested local calendar date does not exist.")
    return min(candidates, key=lambda value: value.astimezone(timezone.utc))


def _validated_local_datetime(
    value_date: date,
    value_time: time,
    zone: ZoneInfo,
) -> datetime:
    try:
        value = datetime.combine(value_date, value_time, zone)
        value_utc = value.astimezone(timezone.utc)
        roundtrip = value_utc.astimezone(zone)
    except (OverflowError, ValueError) as error:
        raise ValueError(
            "The requested calendar time is outside the supported range."
        ) from error
    if (
        roundtrip.replace(tzinfo=None) != value.replace(tzinfo=None)
        or roundtrip.utcoffset() != value.utcoffset()
        or value.replace(fold=0).utcoffset() != value.replace(fold=1).utcoffset()
    ):
        raise ValueError("Use an unambiguous local calendar time.")
    return value


def _covered_end_date(value: datetime) -> date:
    local_date = value.date()
    if value.timetz().replace(tzinfo=None) == time.min:
        return local_date
    return _add_days(local_date, 1)


def compile_read_window(
    selection: DateSelection,
    now: datetime,
    zone: ZoneInfo,
    *,
    max_span_days: int,
    allow_past: bool = False,
    window_start_time: str | None = None,
    window_end_time: str | None = None,
) -> DateWindow:
    if (window_start_time is None) != (window_end_time is None):
        raise ValueError(
            "Please include both a start time and an end time for that date."
        )
    if window_start_time is None:
        return compile_date_window(
            selection,
            now,
            zone,
            max_span_days=max_span_days,
            allow_past=allow_past,
        )
    if selection.kind is DateKind.EXPLICIT_DATE:
        start_date = _explicit_date(
            selection.year,
            selection.month,
            selection.day,
        )
        endpoint_date = start_date
    elif selection.kind is DateKind.EXPLICIT_RANGE:
        start_date = _explicit_date(
            selection.year,
            selection.month,
            selection.day,
        )
        endpoint_date = _explicit_date(
            selection.end_year,
            selection.end_month,
            selection.end_day,
        )
    else:
        raise ValueError(
            "Explicit clock endpoints require explicit resolved dates."
        )
    local_date = now.astimezone(zone).date()
    if endpoint_date < start_date:
        raise ValueError("The requested date range is reversed.")
    if start_date < local_date and not allow_past:
        raise ValueError("The requested date range is in the past.")
    try:
        start_time = time.fromisoformat(window_start_time)
        end_time = time.fromisoformat(window_end_time)
    except ValueError as error:
        raise ValueError(
            "The start or end time is invalid. Use a clear local time, such as "
            "9:00 AM or 17:00."
        ) from error
    start = _validated_local_datetime(start_date, start_time, zone)
    end = _validated_local_datetime(endpoint_date, end_time, zone)
    try:
        if end.astimezone(timezone.utc) <= start.astimezone(timezone.utc):
            raise ValueError("The dated calendar window must increase.")
    except (OverflowError, ValueError) as error:
        if isinstance(error, ValueError) and str(error) == (
            "The dated calendar window must increase."
        ):
            raise
        raise ValueError(
            "The requested calendar time is outside the supported range."
        ) from error
    covered_end_date = _covered_end_date(end)
    covered_dates = (covered_end_date - start_date).days
    if covered_dates <= 0:
        raise ValueError("The dated calendar window must cover a local date.")
    if covered_dates > max_span_days:
        raise DateWindowTooWideError(
            _friendly_range(
                start_date,
                covered_end_date - timedelta(days=1),
            ),
            covered_dates,
            max_span_days,
        )
    boundaries = [
        local_date_start(_add_days(start_date, offset), zone)
        for offset in range(covered_dates + 1)
    ]
    if any(
        left.astimezone(timezone.utc) >= right.astimezone(timezone.utc)
        for left, right in zip(boundaries, boundaries[1:])
    ):
        raise ValueError("The requested calendar date range is empty.")
    return DateWindow(
        label=_friendly_range(
            start_date,
            covered_end_date - timedelta(days=1),
        ),
        start_date=start_date,
        end_date=covered_end_date,
        requested_end_date=endpoint_date,
        start=start,
        end=end,
        window_start_time=start_time,
        window_end_time=end_time,
    )


def compile_exact_duration_window(
    selection: DateSelection,
    now: datetime,
    zone: ZoneInfo,
    *,
    start_time: str,
    duration_minutes: int,
) -> DateWindow:
    if selection.kind is not DateKind.EXPLICIT_DATE:
        raise ValueError("An exact meeting time requires one explicit date.")
    if (
        isinstance(duration_minutes, bool)
        or not isinstance(duration_minutes, int)
        or duration_minutes <= 0
    ):
        raise ValueError("Meeting duration must be a positive whole minute.")
    start_date = _explicit_date(
        selection.year,
        selection.month,
        selection.day,
    )
    if start_date < now.astimezone(zone).date():
        raise ValueError("The requested date is in the past.")
    try:
        parsed_start_time = time.fromisoformat(start_time)
        start = _validated_local_datetime(start_date, parsed_start_time, zone)
        end = (
            start.astimezone(timezone.utc) + timedelta(minutes=duration_minutes)
        ).astimezone(zone)
    except (OverflowError, ValueError) as error:
        if isinstance(error, ValueError) and str(error) in {
            "The requested local time does not exist in this timezone.",
            "The requested local time is ambiguous in this timezone.",
            "Use an unambiguous local calendar time.",
        }:
            raise
        raise ValueError(
            "The requested calendar time is outside the supported range."
        ) from error
    covered_end_date = _covered_end_date(end)
    covered_dates = (covered_end_date - start_date).days
    if covered_dates > MAX_MEETING_SEARCH_DAYS:
        raise DateWindowTooWideError(
            _friendly_range(
                start_date,
                covered_end_date - timedelta(days=1),
            ),
            covered_dates,
            MAX_MEETING_SEARCH_DAYS,
        )
    return DateWindow(
        label=_friendly_range(
            start_date,
            covered_end_date - timedelta(days=1),
        ),
        start_date=start_date,
        end_date=covered_end_date,
        requested_end_date=end.date(),
        start=start,
        end=end,
        window_start_time=parsed_start_time,
        window_end_time=end.timetz().replace(tzinfo=None),
    )


def allowed_read_segments(
    window: DateWindow,
    *,
    daily_start_time: time | None = None,
    daily_end_time: time | None = None,
    weekdays: tuple[int, ...] = tuple(range(7)),
) -> tuple[tuple[datetime, datetime], ...]:
    if not weekdays or any(day not in range(7) for day in weekdays):
        raise ValueError("Working days must be valid weekdays.")
    if daily_start_time is None and daily_end_time is None and len(weekdays) == 7:
        return ((window.start, window.end),)

    window_start_utc = window.start.astimezone(timezone.utc)
    window_end_utc = window.end.astimezone(timezone.utc)
    zone = window.start.tzinfo
    if zone is None:
        raise ValueError("Calendar windows require a timezone.")

    def local_value(
        value_date: date,
        value_time: time,
        *,
        derived_midnight: bool = False,
    ) -> datetime:
        if isinstance(zone, ZoneInfo):
            if derived_midnight:
                return local_date_start(value_date, zone)
            return _validated_local_datetime(value_date, value_time, zone)
        return datetime.combine(value_date, value_time, zone)

    segments: list[tuple[datetime, datetime]] = []
    current_date = window.start_date
    while current_date < window.end_date:
        if current_date.weekday() in weekdays:
            start = local_value(
                current_date,
                daily_start_time or time.min,
                derived_midnight=daily_start_time is None,
            )
            if daily_end_time is None:
                end_date = _add_days(current_date, 1)
                end_time = time.min
            elif daily_end_time == time.min:
                end_date = _add_days(current_date, 1)
                end_time = time.min
            else:
                end_date = current_date
                end_time = daily_end_time
            end = local_value(
                end_date,
                end_time,
                derived_midnight=end_time == time.min,
            )
            start_utc = max(start.astimezone(timezone.utc), window_start_utc)
            end_utc = min(end.astimezone(timezone.utc), window_end_utc)
            if start_utc < end_utc:
                segments.append(
                    (
                        start_utc.astimezone(zone),
                        end_utc.astimezone(zone),
                    )
                )
        current_date = _add_days(current_date, 1)
    return tuple(segments)


def valid_daily_time_bounds(
    start: time | None,
    end: time | None,
) -> bool:
    if start is None:
        return end is None or end > time.min
    if end is None:
        return True
    return start < end or (start > time.min and end == time.min)
