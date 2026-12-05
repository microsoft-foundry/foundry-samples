"""Deterministic manager-only meeting-time suggestions."""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import date, datetime, time, timedelta, timezone
from enum import StrEnum
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict, Field

from .calendar import (
    CalendarEvent,
    CalendarPage,
    ScheduleAvailability,
    ScheduleProbeRequest,
    ScheduleStatus,
)
from .date_windows import (
    MAX_MEETING_SEARCH_DAYS,
    DateSelection,
    DateWindow,
    allowed_read_segments,
    compile_read_window,
    local_date_start,
    valid_daily_time_bounds,
)
from .time_display import interval_needs_zone_labels, zone_label

MAX_SEARCH_DAYS = MAX_MEETING_SEARCH_DAYS
MAX_SUGGESTIONS = 3
MAX_DISPLAY_INTERVALS = 20
SLOT_GRID_MINUTES = 15


class AvailabilityMode(StrEnum):
    MANAGER = "manager"
    ATTENDEE = "attendee"
    MANAGER_AND_ATTENDEE = "manager_and_attendee"


class RequestTimeBoundKind(StrEnum):
    AFTER = "after"
    BEFORE = "before"


class RequestTimeBound(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: RequestTimeBoundKind
    value: str = Field(pattern=r"^(?:[01]\d|2[0-3]):[0-5]\d$")


@dataclass(frozen=True)
class WorkingHours:
    start: time | None = None
    end: time | None = None
    weekdays: tuple[int, ...] = tuple(range(7))

    def __post_init__(self) -> None:
        if (self.start is None) != (self.end is None):
            raise ValueError("Both search-window times must be supplied together.")
        if not valid_daily_time_bounds(self.start, self.end):
            raise ValueError("Working hours must have an increasing same-day range.")
        if not self.weekdays or any(day not in range(7) for day in self.weekdays):
            raise ValueError("Working days must be valid weekdays.")

    @property
    def is_full_day(self) -> bool:
        return self.start is None

    @property
    def ends_at_next_midnight(self) -> bool:
        return (
            self.start is not None
            and self.start > time.min
            and self.end == time.min
        )


AvailabilityWindow = DateWindow


@dataclass(frozen=True)
class SuggestedSlot:
    start: datetime
    end: datetime


@dataclass(frozen=True)
class _FreeDisplayInterval:
    start: datetime
    end: datetime
    end_of_day: bool


def availability_window(
    selection: DateSelection,
    now: datetime,
    zone: ZoneInfo,
    window_start_time: str | None = None,
    window_end_time: str | None = None,
) -> AvailabilityWindow:
    window = compile_read_window(
        selection,
        now,
        zone,
        max_span_days=MAX_SEARCH_DAYS,
        allow_past=True,
        window_start_time=window_start_time,
        window_end_time=window_end_time,
    )
    if window.end_date <= now.astimezone(zone).date():
        raise ValueError(
            "The requested availability window is wholly in the past."
        )
    return window


def effective_availability_window(
    window: AvailabilityWindow,
    now: datetime,
) -> AvailabilityWindow | None:
    now_utc = now.astimezone(timezone.utc)
    end_utc = window.end.astimezone(timezone.utc)
    if now_utc >= end_utc:
        return None
    if now_utc <= window.start.astimezone(timezone.utc):
        return window
    return replace(
        window,
        start=now_utc.astimezone(window.start.tzinfo),
    )


def _ceil_grid(value: datetime) -> datetime:
    value_utc = value.astimezone(timezone.utc)
    minute_remainder = value_utc.minute % SLOT_GRID_MINUTES
    seconds = value_utc.second or value_utc.microsecond
    if minute_remainder or seconds:
        value_utc += timedelta(
            minutes=SLOT_GRID_MINUTES - minute_remainder,
            seconds=-value_utc.second,
            microseconds=-value_utc.microsecond,
        )
    return value_utc


def _blocking_intervals(
    page: CalendarPage,
    start: datetime,
    end: datetime,
) -> tuple[tuple[datetime, datetime], ...]:
    clipped = sorted(
        (
            max(event.start_utc, start),
            min(event.end_utc, end),
        )
        for event in page.events
        if event.blocks_time and event.start_utc < end and start < event.end_utc
    )
    merged: list[tuple[datetime, datetime]] = []
    for interval_start, interval_end in clipped:
        if not merged or interval_start > merged[-1][1]:
            merged.append((interval_start, interval_end))
        else:
            merged[-1] = (merged[-1][0], max(merged[-1][1], interval_end))
    return tuple(merged)


def search_segments(
    window: AvailabilityWindow,
    working_hours: WorkingHours,
    request_time_bound: RequestTimeBound | None,
) -> tuple[tuple[datetime, datetime], ...]:
    daily_start, daily_end = _effective_daily_bounds(
        working_hours,
        request_time_bound,
    )
    return allowed_read_segments(
        window,
        daily_start_time=daily_start,
        daily_end_time=daily_end,
        weekdays=working_hours.weekdays,
    )


def _effective_daily_bounds(
    working_hours: WorkingHours,
    request_time_bound: RequestTimeBound | None,
) -> tuple[time | None, time | None]:
    daily_start = working_hours.start
    daily_end = working_hours.end
    if request_time_bound is not None:
        bound = time.fromisoformat(request_time_bound.value)
        if request_time_bound.kind is RequestTimeBoundKind.AFTER:
            daily_start = max(daily_start or time.min, bound)
        else:
            if bound == time.min and daily_end is not None:
                pass
            elif daily_end is None or daily_end == time.min:
                daily_end = bound
            else:
                daily_end = min(daily_end, bound)
    return daily_start, daily_end


def schedule_availability_page(
    request: ScheduleProbeRequest,
    availability: ScheduleAvailability,
) -> CalendarPage:
    if len(availability.statuses) != request.slot_count:
        return CalendarPage((), True)
    interval = timedelta(minutes=request.interval_minutes)
    start_utc = request.start.astimezone(timezone.utc)
    events: list[CalendarEvent] = []
    blocked_start: datetime | None = None
    for index, status in enumerate((*availability.statuses, None)):
        instant = start_utc + interval * index
        is_blocked = status not in {
            None,
            ScheduleStatus.FREE_OR_WORKING_ELSEWHERE,
        }
        if is_blocked and blocked_start is None:
            blocked_start = instant
        elif not is_blocked and blocked_start is not None:
            events.append(
                CalendarEvent(
                    title="[Private availability]",
                    start=blocked_start.astimezone(request.start.tzinfo),
                    end=instant.astimezone(request.start.tzinfo),
                    location=None,
                    is_all_day=False,
                    is_cancelled=False,
                    show_as="busy",
                    event_type="occurrence",
                    is_private=True,
                )
            )
            blocked_start = None
    return CalendarPage(tuple(events), False)


def combine_availability_pages(*pages: CalendarPage) -> CalendarPage:
    return CalendarPage(
        tuple(event for page in pages for event in page.events),
        any(page.incomplete for page in pages),
    )


def suggest_slots(
    page: CalendarPage,
    window: AvailabilityWindow,
    working_hours: WorkingHours,
    duration_minutes: int,
    now: datetime,
    request_time_bound: RequestTimeBound | None = None,
    *,
    segments: tuple[tuple[datetime, datetime], ...] | None = None,
) -> tuple[SuggestedSlot, ...]:
    if page.incomplete:
        return ()
    if (
        isinstance(duration_minutes, bool)
        or not isinstance(duration_minutes, int)
        or duration_minutes <= 0
    ):
        raise ValueError("Meeting duration must be a positive whole minute.")

    now_utc = now.astimezone(timezone.utc)
    blocking = _blocking_intervals(
        page,
        window.start.astimezone(timezone.utc),
        window.end.astimezone(timezone.utc),
    )
    slots: list[SuggestedSlot] = []
    zone = window.start.tzinfo
    effective_segments = (
        search_segments(window, working_hours, request_time_bound)
        if segments is None
        else segments
    )
    for local_start, local_end in effective_segments:
        if len(slots) >= MAX_SUGGESTIONS:
            break
        start_utc = _ceil_grid(max(local_start.astimezone(timezone.utc), now_utc))
        if start_utc <= now_utc:
            start_utc += timedelta(minutes=SLOT_GRID_MINUTES)
        end_utc = local_end.astimezone(timezone.utc)
        available_minutes = int((end_utc - start_utc).total_seconds() // 60)
        if duration_minutes > available_minutes:
            continue
        duration = timedelta(minutes=duration_minutes)
        candidate = start_utc
        while candidate + duration <= end_utc and len(slots) < MAX_SUGGESTIONS:
            candidate_end = candidate + duration
            if not any(
                busy_start < candidate_end and candidate < busy_end
                for busy_start, busy_end in blocking
            ):
                slots.append(
                    SuggestedSlot(
                        candidate.astimezone(zone),
                        candidate_end.astimezone(zone),
                    )
                )
            candidate += timedelta(minutes=SLOT_GRID_MINUTES)
    return tuple(slots)


def exact_slot_if_available(
    page: CalendarPage,
    window: AvailabilityWindow,
    duration_minutes: int,
    now: datetime,
) -> tuple[SuggestedSlot, ...]:
    if page.incomplete:
        return ()
    if (
        isinstance(duration_minutes, bool)
        or not isinstance(duration_minutes, int)
        or duration_minutes <= 0
    ):
        raise ValueError("Meeting duration must be a positive whole minute.")
    start_utc = window.start.astimezone(timezone.utc)
    end_utc = window.end.astimezone(timezone.utc)
    if start_utc <= now.astimezone(timezone.utc):
        return ()
    if end_utc - start_utc != timedelta(minutes=duration_minutes):
        raise ValueError("The exact meeting window does not match its duration.")
    if any(
        busy_start < end_utc and start_utc < busy_end
        for busy_start, busy_end in _blocking_intervals(
            page,
            start_utc,
            end_utc,
        )
    ):
        return ()
    return (SuggestedSlot(window.start, window.end),)


def free_intervals(
    page: CalendarPage,
    window: AvailabilityWindow,
    working_hours: WorkingHours,
    now: datetime,
    request_time_bound: RequestTimeBound | None = None,
    *,
    segments: tuple[tuple[datetime, datetime], ...] | None = None,
) -> tuple[SuggestedSlot, ...]:
    if page.incomplete:
        return ()

    blocking = _blocking_intervals(
        page,
        window.start.astimezone(timezone.utc),
        window.end.astimezone(timezone.utc),
    )
    intervals: list[SuggestedSlot] = []
    zone = window.start.tzinfo
    effective_segments = (
        search_segments(window, working_hours, request_time_bound)
        if segments is None
        else segments
    )
    for local_start, local_end in effective_segments:
        segment_start = local_start.astimezone(timezone.utc)
        segment_end = local_end.astimezone(timezone.utc)
        cursor = segment_start
        for busy_start, busy_end in blocking:
            if busy_end <= cursor:
                continue
            if busy_start >= segment_end:
                break
            if cursor < busy_start:
                intervals.append(
                    SuggestedSlot(
                        cursor.astimezone(zone),
                        min(busy_start, segment_end).astimezone(zone),
                    )
                )
            cursor = max(cursor, busy_end)
            if cursor >= segment_end:
                break
        if cursor < segment_end:
            intervals.append(
                SuggestedSlot(
                    cursor.astimezone(zone),
                    segment_end.astimezone(zone),
                )
            )
    return tuple(intervals)


def _availability_scope(
    availability_mode: AvailabilityMode,
    attendee_email: str | None,
) -> tuple[str, str]:
    if availability_mode is AvailabilityMode.ATTENDEE:
        return (
            attendee_email or "the attendee",
            f"I checked only {attendee_email}; your calendar was not checked. "
            "Attendee availability uses 15-minute blocks.",
        )
    if availability_mode is AvailabilityMode.MANAGER_AND_ATTENDEE:
        return (
            f"you and {attendee_email}",
            "Attendee availability uses 15-minute blocks.",
        )
    scope_note = (
        f"I checked only your calendar; {attendee_email} was not checked."
        if attendee_email
        else ""
    )
    return ("you", scope_note)


def _display_time(value: time) -> str:
    rendered = value.strftime("%I:%M %p").lstrip("0")
    return rendered.replace(":00 ", " ")


def _display_time_range(start: time, end: time) -> str:
    start_text = _display_time(start)
    end_text = _display_time(end)
    if start_text[-2:] == end_text[-2:]:
        start_text = start_text[:-3]
    return f"{start_text}–{end_text}"


def _display_date(value: date) -> str:
    return f"{value.strftime('%A, %B')} {value.day}, {value.year}"


def _display_plain_date(value: date) -> str:
    return f"{value.strftime('%B')} {value.day}, {value.year}"


def _display_date_range(start: date, end: date) -> str:
    if start == end:
        return _display_date(start)
    if start.year == end.year:
        if start.month == end.month:
            return f"{start.strftime('%B')} {start.day}–{end.day}, {end.year}"
        return (
            f"{start.strftime('%B')} {start.day}–"
            f"{end.strftime('%B')} {end.day}, {end.year}"
        )
    return (
        f"{start.strftime('%B')} {start.day}, {start.year}–"
        f"{end.strftime('%B')} {end.day}, {end.year}"
    )


def _display_interval(start: datetime, end: datetime) -> str:
    includes_zones = interval_needs_zone_labels(start, end)
    start_text = _display_time(start.timetz().replace(tzinfo=None))
    end_text = _display_time(end.timetz().replace(tzinfo=None))
    if includes_zones:
        start_text += f" {zone_label(start)}"
        end_text += f" {zone_label(end)}"
    if start.date() != end.date():
        return (
            f"{_display_date(start.date())} at "
            f"{start_text}–"
            f"{_display_date(end.date())} at "
            f"{end_text}"
        )
    if not includes_zones and start_text[-2:] == end_text[-2:]:
        start_text = start_text[:-3]
    return f"{start_text}–{end_text}"


def _display_exact_interval(start: datetime, end: datetime) -> str:
    if start.date() == end.date():
        return (
            f"{_display_plain_date(start.date())} at "
            f"{_display_interval(start, end)}"
        )
    start_text = _display_time(start.timetz().replace(tzinfo=None))
    end_text = _display_time(end.timetz().replace(tzinfo=None))
    if interval_needs_zone_labels(start, end):
        start_text += f" {zone_label(start)}"
        end_text += f" {zone_label(end)}"
    return (
        f"{_display_plain_date(start.date())} at "
        f"{start_text}–"
        f"{_display_plain_date(end.date())} at "
        f"{end_text}"
    )


def _display_end_of_day_interval(start: datetime, end: datetime) -> str:
    includes_zones = interval_needs_zone_labels(start, end)
    start_text = _display_time(start.timetz().replace(tzinfo=None))
    if includes_zones:
        start_text += f" {zone_label(start)}"
    end_label = f" {zone_label(end)}" if includes_zones else ""
    return f"{start_text}–midnight{end_label} (end of day)"


def _display_suggestion_interval(start: datetime, end: datetime) -> str:
    zone = start.tzinfo
    if (
        isinstance(zone, ZoneInfo)
        and end.date() == start.date() + timedelta(days=1)
        and end.timetz().replace(tzinfo=None) == time.min
        and end.astimezone(timezone.utc)
        == local_date_start(end.date(), zone).astimezone(timezone.utc)
    ):
        return _display_end_of_day_interval(start, end)
    return _display_interval(start, end)


def _free_display_intervals(
    intervals: tuple[SuggestedSlot, ...],
    zone: ZoneInfo,
) -> tuple[_FreeDisplayInterval, ...]:
    displayed: list[_FreeDisplayInterval] = []
    for interval in intervals:
        cursor_utc = interval.start.astimezone(timezone.utc)
        end_utc = interval.end.astimezone(timezone.utc)
        while cursor_utc < end_utc:
            local_start = cursor_utc.astimezone(zone)
            next_date = local_start.date() + timedelta(days=1)
            boundary_utc = local_date_start(next_date, zone).astimezone(timezone.utc)
            segment_end_utc = min(end_utc, boundary_utc)
            if segment_end_utc <= cursor_utc:
                raise ValueError("The free-time display interval is invalid.")
            displayed.append(
                _FreeDisplayInterval(
                    start=local_start,
                    end=segment_end_utc.astimezone(zone),
                    end_of_day=segment_end_utc == boundary_utc,
                )
            )
            cursor_utc = segment_end_utc
    return tuple(displayed)


def _display_free_interval(interval: _FreeDisplayInterval) -> str:
    if interval.end_of_day:
        return _display_end_of_day_interval(interval.start, interval.end)
    includes_zones = interval_needs_zone_labels(interval.start, interval.end)
    start_text = _display_time(interval.start.timetz().replace(tzinfo=None))
    end_text = _display_time(interval.end.timetz().replace(tzinfo=None))
    if includes_zones:
        start_text += f" {zone_label(interval.start)}"
        end_text += f" {zone_label(interval.end)}"
    if (
        not includes_zones
        and start_text != "12 AM"
        and start_text[-2:] == end_text[-2:]
    ):
        start_text = start_text[:-3]
    return f"{start_text}–{end_text}"


def _free_interval_lines(
    intervals: tuple[_FreeDisplayInterval, ...],
    *,
    single_date: bool,
) -> list[str]:
    if single_date:
        return [f"- {_display_free_interval(interval)}" for interval in intervals]
    lines: list[str] = []
    current_date: date | None = None
    for interval in intervals:
        if interval.start.date() != current_date:
            current_date = interval.start.date()
            if lines:
                lines.append("")
            lines.append(f"**{_display_date(current_date)}**")
        lines.append(f"- {_display_free_interval(interval)}")
    return lines


def _interval_lines(
    intervals: tuple[SuggestedSlot, ...],
    *,
    single_date: bool,
) -> list[str]:
    if single_date:
        return [
            f"- {_display_suggestion_interval(interval.start, interval.end)}"
            for interval in intervals
        ]
    lines: list[str] = []
    current_date: date | None = None
    for interval in intervals:
        if interval.start.date() != current_date:
            current_date = interval.start.date()
            if lines:
                lines.append("")
            lines.append(f"**{_display_date(current_date)}**")
        lines.append(
            f"- {_display_suggestion_interval(interval.start, interval.end)}"
        )
    return lines


def _availability_window_text(
    window: AvailabilityWindow,
    working_hours: WorkingHours,
    request_time_bound: RequestTimeBound | None,
    now: datetime | None,
) -> tuple[str, str]:
    date_range = _display_date_range(
        window.start_date,
        window.end_date - timedelta(days=1),
    )
    daily_start, daily_end = _effective_daily_bounds(
        working_hours,
        request_time_bound,
    )
    has_daily_filter = daily_start is not None or daily_end is not None
    if not has_daily_filter:
        starts_today = (
            now is not None
            and window.start_date == now.astimezone(window.start.tzinfo).date()
        )
        if (
            starts_today
            and window.end_date - window.start_date > timedelta(days=1)
        ):
            hours = "Remaining today, then whole local days."
        elif starts_today:
            hours = "Remaining today."
        else:
            hours = "Whole local day."
    elif daily_start is None:
        hours = f"Midnight through {_display_time(daily_end)}."
    elif daily_end is None:
        hours = f"After {_display_time(daily_start)} through midnight."
    else:
        end_text = (
            "midnight next day"
            if daily_start > time.min and daily_end == time.min
            else None
        )
        hours = (
            f"{_display_time(daily_start)}–{end_text}."
            if end_text is not None
            else f"{_display_time_range(daily_start, daily_end)}."
        )
    if window.has_explicit_bounds:
        exact_window = (
            f"{_display_interval(window.start, window.end)}."
            if window.start.date() == window.end.date()
            else f"{_display_exact_interval(window.start, window.end)}."
        )
        if has_daily_filter:
            exact_window += f" Daily filter: {hours}"
        return date_range, exact_window
    return date_range, hours


def _availability_window_line(
    window: AvailabilityWindow,
    hours: str,
    request_time_bound: RequestTimeBound | None,
    explicit_hours: bool,
) -> str | None:
    if (
        window.has_explicit_bounds
        or explicit_hours
        or request_time_bound is not None
    ):
        return f"Window: {hours}"
    return None


def format_suggestions(
    slots: tuple[SuggestedSlot, ...],
    window: AvailabilityWindow,
    working_hours: WorkingHours,
    duration_minutes: int,
    timezone_name: str,
    attendee_email: str | None,
    request_time_bound: RequestTimeBound | None = None,
    availability_mode: AvailabilityMode = AvailabilityMode.MANAGER,
    explicit_hours: bool = False,
    now: datetime | None = None,
) -> str:
    date_range, hours = _availability_window_text(
        window,
        working_hours,
        request_time_bound,
        now,
    )
    subject, scope_note = _availability_scope(
        availability_mode,
        attendee_email,
    )
    heading = "**" + (
        f"{duration_minutes}-minute options for {subject} on {date_range} "
        f"({timezone_name}):"
    ) + "**"
    window_line = _availability_window_line(
        window,
        hours,
        request_time_bound,
        explicit_hours,
    )
    if not slots:
        no_result = (
            "- No common options were found in this window."
            if availability_mode is AvailabilityMode.MANAGER_AND_ATTENDEE
            else (
                f"- No {duration_minutes}-minute options were found in this "
                "window."
            )
        )
        details = [heading]
        if window_line is not None:
            details.extend(("", window_line))
        details.extend(("", no_result))
        if scope_note:
            details.extend(("", scope_note))
        return "\n".join(details)
    lines = _interval_lines(
        slots,
        single_date=window.end_date == window.start_date + timedelta(days=1),
    )
    sections = [heading]
    if window_line is not None:
        sections.append(window_line)
    sections.append("\n".join(lines))
    if scope_note:
        sections.append(scope_note)
    return "\n\n".join(sections)


def format_free_intervals(
    intervals: tuple[SuggestedSlot, ...],
    window: AvailabilityWindow,
    working_hours: WorkingHours,
    timezone_name: str,
    attendee_email: str | None,
    request_time_bound: RequestTimeBound | None = None,
    availability_mode: AvailabilityMode = AvailabilityMode.MANAGER,
    explicit_hours: bool = False,
    now: datetime | None = None,
) -> str:
    date_range, hours = _availability_window_text(
        window,
        working_hours,
        request_time_bound,
        now,
    )
    subject, scope_note = _availability_scope(
        availability_mode,
        attendee_email,
    )
    heading = "**" + (
        f"Your free time on {date_range} ({timezone_name}):"
        if availability_mode is AvailabilityMode.MANAGER
        else f"Free time for {subject} on {date_range} ({timezone_name}):"
    ) + "**"
    window_line = _availability_window_line(
        window,
        hours,
        request_time_bound,
        explicit_hours,
    )
    if not intervals:
        details = [heading]
        if window_line is not None:
            details.extend(("", window_line))
        details.extend(("", "- No free time was found in this window."))
        if scope_note:
            details.extend(("", scope_note))
        return "\n".join(details)
    display_intervals = _free_display_intervals(
        intervals,
        ZoneInfo(timezone_name),
    )
    displayed = display_intervals[:MAX_DISPLAY_INTERVALS]
    lines = _free_interval_lines(
        displayed,
        single_date=window.end_date == window.start_date + timedelta(days=1),
    )
    truncation = (
        f"\n\nShowing {len(displayed)} of {len(display_intervals)} free intervals; "
        "ask for a shorter window to see the rest."
        if len(display_intervals) > len(displayed)
        else ""
    )
    footer = f"\n\n{scope_note}" if scope_note else ""
    sections = [heading]
    if window_line is not None:
        sections.append(window_line)
    sections.append("\n".join(lines) + truncation + footer)
    return "\n\n".join(sections)
