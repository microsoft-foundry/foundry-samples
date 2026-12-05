"""Deterministic bounded calendar briefings."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from html import escape
from zoneinfo import ZoneInfo

from .calendar import CalendarEvent, CalendarPage
from .date_windows import (
    MAX_BRIEFING_DAYS,
    DateSelection,
    DateWindow,
    allowed_read_segments,
    compile_read_window,
    local_date_start,
    valid_daily_time_bounds,
)
from .time_display import interval_needs_zone_labels, zone_label

MAX_DISPLAY_ITEMS = 20
MAX_REPLY_CHARS = 12_000


@dataclass(frozen=True)
class BriefingRequest:
    label: str
    start_date: date
    end_date: date
    start: datetime
    end: datetime
    window_start_time: time | None = None
    window_end_time: time | None = None
    daily_start_time: time | None = None
    daily_end_time: time | None = None
    allowed_segments: tuple[tuple[datetime, datetime], ...] = ()

def request_for_selection(
    selection: DateSelection,
    now: datetime,
    zone: ZoneInfo,
    daily_start_time: str | None = None,
    daily_end_time: str | None = None,
    window_start_time: str | None = None,
    window_end_time: str | None = None,
) -> BriefingRequest:
    return request_for_window(
        compile_read_window(
            selection,
            now,
            zone,
            max_span_days=MAX_BRIEFING_DAYS,
            allow_past=True,
            window_start_time=window_start_time,
            window_end_time=window_end_time,
        ),
        daily_start_time,
        daily_end_time,
    )


def request_for_window(
    window: DateWindow,
    daily_start_time: str | None = None,
    daily_end_time: str | None = None,
) -> BriefingRequest:
    start_time = (
        time.fromisoformat(daily_start_time)
        if daily_start_time is not None
        else None
    )
    end_time = (
        time.fromisoformat(daily_end_time)
        if daily_end_time is not None
        else None
    )
    if not valid_daily_time_bounds(start_time, end_time):
        raise ValueError("Briefing clock bounds must increase within one local day.")
    segments = allowed_read_segments(
        window,
        daily_start_time=start_time,
        daily_end_time=end_time,
    )
    if not segments:
        raise ValueError("The briefing time window is empty.")
    return BriefingRequest(
        window.label,
        window.start_date,
        window.end_date,
        window.start,
        window.end,
        window.window_start_time,
        window.window_end_time,
        start_time,
        end_time,
        segments,
    )


def overlapping_indexes(events: tuple[CalendarEvent, ...]) -> set[int]:
    blocking = [
        (index, event)
        for index, event in enumerate(events)
        if event.blocks_time
    ]
    overlapping: set[int] = set()
    for position, (left_index, left) in enumerate(blocking):
        for right_index, right in blocking[position + 1 :]:
            if right.start_utc >= left.end_utc:
                break
            if left.start_utc < right.end_utc and right.start_utc < left.end_utc:
                overlapping.update((left_index, right_index))
    return overlapping


def _event_time(
    event: CalendarEvent,
    display_date: date | None = None,
    zone: ZoneInfo | None = None,
) -> str:
    if event.is_all_day:
        return "All day"
    start_at = event.start.astimezone(zone) if zone else event.start
    end_at = event.end.astimezone(zone) if zone else event.end
    includes_zones = interval_needs_zone_labels(start_at, end_at)
    start = start_at.strftime("%I:%M %p").lstrip("0")
    end = end_at.strftime("%I:%M %p").lstrip("0")
    if start_at.date() != end_at.date():
        start = start.replace(":00 ", " ")
        end = end.replace(":00 ", " ")
    if includes_zones:
        start += f" {zone_label(start_at)}"
        end += f" {zone_label(end_at)}"
    if start_at.date() != end_at.date():
        end_with_date = (
            f"{end_at.strftime('%A, %B')} {end_at.day}, {end_at.year} at {end}"
        )
        if display_date == start_at.date():
            return f"{start}–{end_with_date}"
        start_with_date = (
            f"{start_at.strftime('%A, %B')} {start_at.day}, "
            f"{start_at.year} at {start}"
        )
        return f"{start_with_date}–{end_with_date}"
    if not includes_zones and start[-2:] == end[-2:]:
        start = start[:-3]
    return f"{start}–{end}"


def _event_line(
    event: CalendarEvent,
    overlaps: bool,
    display_date: date | None = None,
    zone: ZoneInfo | None = None,
) -> str:
    status = {
        "oof": "Out of office",
        "outofoffice": "Out of office",
        "workingelsewhere": "Working elsewhere",
    }.get(event.show_as.casefold(), event.show_as.title())
    attributes = [status]
    if event.is_cancelled:
        attributes.append("Cancelled")
    if overlaps:
        attributes.append("Overlap")
    details = " · ".join(attributes)
    title = "[Private event]" if event.is_private else event.title
    location = (
        f" · {escape(event.location)}"
        if event.location and not event.is_private
        else ""
    )
    return (
        f"<li>{escape(_event_time(event, display_date, zone))} — "
        f"{escape(title)}{location} · {escape(details)}</li>"
    )


def _event_overlaps_date(
    event: CalendarEvent,
    display_date: date,
    request: BriefingRequest,
    zone: ZoneInfo,
) -> bool:
    day_start_utc = local_date_start(display_date, zone).astimezone(timezone.utc)
    day_end_utc = local_date_start(
        display_date + timedelta(days=1),
        zone,
    ).astimezone(timezone.utc)
    return any(
        event.start_utc < min(segment_end.astimezone(timezone.utc), day_end_utc)
        and max(segment_start.astimezone(timezone.utc), day_start_utc)
        < event.end_utc
        for segment_start, segment_end in request.allowed_segments
        if segment_start.astimezone(timezone.utc) < day_end_utc
        and day_start_utc < segment_end.astimezone(timezone.utc)
    )


def _date_has_allowed_time(
    display_date: date,
    request: BriefingRequest,
    zone: ZoneInfo,
) -> bool:
    day_start_utc = local_date_start(display_date, zone).astimezone(timezone.utc)
    day_end_utc = local_date_start(
        display_date + timedelta(days=1),
        zone,
    ).astimezone(timezone.utc)
    return any(
        segment_start.astimezone(timezone.utc) < day_end_utc
        and day_start_utc < segment_end.astimezone(timezone.utc)
        for segment_start, segment_end in request.allowed_segments
    )


def _display_date(value: date) -> str:
    return f"{value.strftime('%A, %B')} {value.day}"


def _display_range(start: date, end: date) -> str:
    if start == end:
        return f"{start.strftime('%A, %B')} {start.day}, {start.year}"
    if start.year == end.year:
        if start.month == end.month:
            return f"{start.strftime('%b')} {start.day}–{end.day}, {end.year}"
        return (
            f"{start.strftime('%b')} {start.day}–"
            f"{end.strftime('%b')} {end.day}, {end.year}"
        )
    return (
        f"{start.strftime('%b')} {start.day}, {start.year}–"
        f"{end.strftime('%b')} {end.day}, {end.year}"
    )


def _display_clock(value: datetime) -> str:
    return value.strftime("%I:%M %p").lstrip("0").replace(":00 ", " ")


def _briefing_heading(
    request: BriefingRequest,
    timezone_name: str,
    owner_label: str,
) -> str:
    if request.window_start_time is not None:
        if request.start.date() == request.end.date():
            start = _display_clock(request.start)
            end = _display_clock(request.end)
            if start[-2:] == end[-2:]:
                start = start[:-3]
            date_text = (
                f"{_display_range(request.start.date(), request.end.date())} "
                f"· {start}–{end}"
            )
        else:
            start = request.start.strftime(
                "%b %d, %Y at %I:%M %p"
            ).replace(" 0", " ")
            end = request.end.strftime(
                "%b %d, %Y at %I:%M %p"
            ).replace(" 0", " ")
            date_text = f"{start}–{end}"
    else:
        end_date = request.end_date - timedelta(days=1)
        date_text = _display_range(request.start_date, end_date)
    if request.window_start_time is None:
        date_text = request.label
    title = f"{owner_label} calendar · {date_text}"
    if request.daily_start_time is not None and request.daily_end_time is not None:
        start = request.daily_start_time.strftime("%I:%M %p").lstrip("0")
        end = request.daily_end_time.strftime("%I:%M %p").lstrip("0")
        title += f" · {start}–{end} each day"
    elif request.daily_start_time is not None:
        start = request.daily_start_time.strftime("%I:%M %p").lstrip("0")
        suffix = " each day" if request.end_date - request.start_date > timedelta(days=1) else ""
        title += f" · after {start}{suffix}"
    elif request.daily_end_time is not None:
        end = request.daily_end_time.strftime("%I:%M %p").lstrip("0")
        suffix = " each day" if request.end_date - request.start_date > timedelta(days=1) else ""
        title += f" · before {end}{suffix}"
    return f"<p><strong>{escape(title)} ({escape(timezone_name)})</strong></p>"


def _warning(message: str) -> str:
    return (
        "<p><strong>Some events may be missing from this view.</strong> "
        f"{escape(message)}</p>"
    )


def _empty_day_text(request: BriefingRequest) -> str:
    if (
        request.window_start_time is not None
        or request.daily_start_time is not None
        or request.daily_end_time is not None
    ):
        return "No events in this time window."
    return "No events scheduled."


def format_briefing(
    request: BriefingRequest,
    page: CalendarPage,
    timezone_name: str,
    owner_label: str,
) -> str:
    heading = _briefing_heading(request, timezone_name, owner_label)
    zone = ZoneInfo(timezone_name)
    relevant_events = tuple(
        event
        for event in page.events
        if any(
            _event_overlaps_date(
                event,
                display_date,
                request,
                zone,
            )
            for display_date in (
                request.start_date + timedelta(days=offset)
                for offset in range(
                    (request.end_date - request.start_date).days
                )
            )
        )
    )
    if not relevant_events:
        if page.incomplete:
            return heading + _warning(
                "This view may be incomplete. Try a shorter window."
            )

    overlap_indexes = overlapping_indexes(relevant_events)
    displayed = relevant_events[:MAX_DISPLAY_ITEMS]
    grouped: dict[date, list[tuple[int, CalendarEvent]]] = {}
    occupied_dates: set[date] = set()
    current_date = request.start_date
    while current_date < request.end_date:
        if any(
            _event_overlaps_date(
                event,
                current_date,
                request,
                zone,
            )
            for event in relevant_events
        ):
            occupied_dates.add(current_date)
        current_date += timedelta(days=1)
    for index, event in enumerate(displayed):
        current_date = request.start_date
        while current_date < request.end_date:
            if _event_overlaps_date(
                event,
                current_date,
                request,
                zone,
            ):
                grouped.setdefault(current_date, []).append((index, event))
            current_date += timedelta(days=1)
    sections = [heading]
    single_date = request.end_date == request.start_date + timedelta(days=1)
    current_date = request.start_date
    while current_date < request.end_date:
        if not _date_has_allowed_time(current_date, request, zone):
            current_date += timedelta(days=1)
            continue
        events = grouped.get(current_date, [])
        if events or (not page.incomplete and current_date not in occupied_dates):
            section = (
                []
                if single_date
                else [f"<p><strong>{escape(_display_date(current_date))}</strong>"]
            )
            if events:
                if not single_date:
                    section.append("</p>")
                section.append("<ul>")
                section.extend(
                    _event_line(
                        event,
                        index in overlap_indexes,
                        current_date,
                        zone,
                    )
                    for index, event in events
                )
                section.append("</ul>")
            else:
                if single_date:
                    section.append(f"<p>{escape(_empty_day_text(request))}</p>")
                else:
                    section.append(
                        f" — {escape(_empty_day_text(request))}</p>"
                    )
            sections.append("".join(section))
        elif current_date in occupied_dates:
            sections.append(
                f"<p><strong>{escape(_display_date(current_date))}</strong></p>"
                "<p><em>Additional returned events are not displayed.</em></p>"
            )
        current_date += timedelta(days=1)
    day_section_end = len(sections)
    if page.incomplete:
        sections.append(
            _warning("This view may be incomplete. Try a shorter window.")
        )
    if len(relevant_events) > len(displayed):
        sections.append(
            _warning(
                f"Showing {len(displayed)} of {len(relevant_events)} matching "
                "events. Try a shorter window."
            )
        )
    reply = "".join(sections[:day_section_end])
    warnings = sections[day_section_end:]
    if warnings:
        if day_section_end > 1:
            reply += "<br />"
        reply += "<br />".join(warnings)
    if len(reply) > MAX_REPLY_CHARS:
        return (
            heading
            + _warning(
                "This view is too large to display. Ask for a shorter window."
            )
        )
    return reply
