"""Native Teams calendar assistant for an assigned manager."""

from __future__ import annotations

import asyncio
import json
import logging
import re
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from functools import partial
from html import escape
from uuid import UUID, uuid5
from weakref import WeakValueDictionary
from zoneinfo import ZoneInfo

import httpx
from aiohttp import ClientError
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from microsoft_agents.activity import Activity
from microsoft_agents.hosting.core import (
    AgentApplication,
    RouteRank,
    TurnContext,
    TurnState,
)

from .calendar import (
    WORKIQ_ENDPOINT,
    WORKIQ_SCOPE,
    CalendarPage,
    CalendarWorkIQ,
    MeetingSearchEvent,
    MutableCalendarEvent,
    ScheduleProbeRequest,
    CreatedEventReceipt,
    IdentityBinding,
    WorkIQError,
    WorkIQOperation,
    bound_response,
)
from .availability import (
    AvailabilityMode,
    RequestTimeBound,
    RequestTimeBoundKind,
    WorkingHours,
    availability_window,
    combine_availability_pages,
    effective_availability_window,
    format_free_intervals,
    format_suggestions,
    exact_slot_if_available,
    free_intervals,
    schedule_availability_page,
    search_segments,
    suggest_slots,
)
from .briefing import format_briefing, request_for_selection
from .date_windows import (
    DateKind,
    DateSelection,
    DateWindowTooWideError,
    compile_exact_duration_window,
    next_named_weekday,
    valid_daily_time_bounds,
)
from .onboarding import (
    ActivityCoordinates,
    BriefingProposal,
    CalendarDetailsProposal,
    CalendarFindProposal,
    CalendarPickProposal,
    CalendarWriteProposal,
    CalendarModifyProposal,
    ConnectionCheckProposal,
    ElseProposal,
    EventCreateStatus,
    EventChangeAction,
    EventChangeStatus,
    EventRecurrence,
    InterpretationError,
    InterpretationFailureCategory,
    InterpretationUnavailable,
    Interpreter,
    ModelInterpreter,
    OnboardingStage,
    OnboardingState,
    PENDING_TTL,
    PendingEventCreate,
    PendingEventChange,
    MeetingSearchCandidate,
    PendingMeetingSearch,
    RememberedMeeting,
    SuggestTimesProposal,
    calendar_access_status,
    load_state,
    new_state,
    remember_activity,
    runtime_settings_from_env,
    save_state,
    sharing_guidance,
    settings_summary,
    stage_guidance,
    state_matches,
)

logger = logging.getLogger(__name__)
GUID = re.compile(r"^[0-9a-fA-F]{8}-(?:[0-9a-fA-F]{4}-){3}[0-9a-fA-F]{12}$")
EVENT_CREATE_NAMESPACE = UUID("82de4269-5fd2-45e0-88f6-fde5bbc7767e")
MEETING_CREATE_APPROVAL = "Approve This Meeting"
MEETING_CHANGE_APPROVAL = "Approve This Change"
MEETING_CANCEL_APPROVAL = "Approve Cancellation"
DEFAULT_EVENT_DURATION_MINUTES = 30
DEFAULT_EVENT_SUBJECT = "Meeting"
MAX_MEETING_SEARCH_DAYS = 31
MAX_MEETING_SEARCH_RESULTS = 5
MAX_CONVERSATION_ID_LENGTH = 1024
_conversation_locks: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()


def _is_meeting_approval(value: str) -> bool:
    return _normalized_phrase(value) == MEETING_CREATE_APPROVAL.casefold()


def _normalized_phrase(value: str) -> str:
    return " ".join(value.strip().casefold().split())


def _is_change_approval(value: str) -> bool:
    return _normalized_phrase(value) == MEETING_CHANGE_APPROVAL.casefold()


def _is_cancel_approval(value: str) -> bool:
    return _normalized_phrase(value) == MEETING_CANCEL_APPROVAL.casefold()


class WorkIQAuthorizationUnavailable(Exception):
    """The verified agent-user Work IQ authorization is unavailable."""


class WorkIQCleanupError(Exception):
    """The per-turn Work IQ session failed after turn processing completed."""


def _event_create_confirmation(event: PendingEventCreate) -> str:
    attendees = (
        ", ".join(event.required_attendee_emails)
        if event.required_attendee_emails
        else "None"
    )
    items = [
        f"<li><strong>Title:</strong> {escape(event.subject)}</li>",
        (
            f"<li><strong>When:</strong> {escape(_event_time_text(event))} "
            f"({escape(event.timezone_name)}; "
            f"{escape(_event_elapsed_text(event))})</li>"
        ),
        f"<li><strong>Attendees:</strong> {escape(attendees)}</li>",
        (
            "<li><strong>Teams Meeting:</strong> "
            f"{'Yes' if event.teams_meeting else 'No'}</li>"
        ),
        (
            f"<li><strong>Location:</strong> {escape(event.location)}</li>"
            if event.location is not None
            else "<li><strong>Location:</strong> None</li>"
        ),
        (
            f"<li><strong>Description:</strong> {escape(event.description)}</li>"
            if event.description is not None
            else "<li><strong>Description:</strong> None</li>"
        ),
    ]
    if event.recurrence is EventRecurrence.WEEKLY:
        weekdays = ", ".join(day.title() for day in event.recurrence_weekdays)
        recurrence_end = (
            "through " + _display_date(event.recurrence_end_date)
            if event.recurrence_end_date is not None
            else "no end date"
        )
        items.append(
            "<li><strong>Repeats:</strong> "
            f"Every {escape(weekdays)}; {escape(recurrence_end)}</li>"
        )
    else:
        items.append("<li><strong>Repeats:</strong> None</li>")
    sections = [
        "<p><strong>Meeting preview</strong></p>",
        "<ul>" + "".join(items) + "</ul>",
    ]
    if event.required_attendee_emails:
        sections.extend(
            (
                "<p>Creating this meeting will send invitations to the listed "
                "addresses.</p>",
                "<br />",
            )
        )
    sections.append(
        (
            f'<p>Reply exactly <strong>"{MEETING_CREATE_APPROVAL}"</strong> '
            "to create it. "
            "To change details, say what to change and I will show the full "
            "updated preview. Only the latest preview can be approved.</p>"
        )
    )
    return "".join(sections)


def _pending_meeting_preview_context(
    state: OnboardingState,
) -> dict[str, object] | None:
    event = state.event_create
    if (
        not _has_active_meeting_preview(state)
        or event is None
        or event.end_mode is None
    ):
        return None
    explicit_end = event.end_mode == "explicit"
    duration_minutes = (
        None
        if explicit_end
        else int(
            (
                event.end.astimezone(timezone.utc)
                - event.start.astimezone(timezone.utc)
            ).total_seconds()
            // 60
        )
    )
    return {
        "event_subject": event.subject,
        "event_description": event.description,
        "event_location": event.location,
        "start_date": event.start.date().isoformat(),
        "event_start_time": event.start.strftime("%H:%M"),
        "event_end_time": event.end.strftime("%H:%M") if explicit_end else None,
        "event_end_day_offset": (
            (event.end.date() - event.start.date()).days
            if explicit_end
            else None
        ),
        "duration_minutes": duration_minutes,
        "required_attendee_emails": list(event.required_attendee_emails),
        "invite_requested": bool(event.required_attendee_emails),
        "teams_meeting": event.teams_meeting,
        "recurrence": event.recurrence.value,
        "recurrence_weekdays": list(event.recurrence_weekdays),
        "recurrence_end_date": (
            event.recurrence_end_date.isoformat()
            if event.recurrence_end_date is not None
            else None
        ),
    }


def _pending_meeting_request_example(event: PendingEventCreate) -> str:
    request = (
        f'Create a meeting called "{event.subject}" on '
        f"{_display_date(event.start.date())} at "
        f"{_display_clock(event.start)}"
    )
    if event.end_mode == "duration":
        request += f" for {_elapsed_text(event.start, event.end)}"
    else:
        request += f" ending at {_display_clock(event.end)}"
        if event.end.date() != event.start.date():
            request += f" on {_display_date(event.end.date())}"
    if event.required_attendee_emails:
        request += " with " + ", ".join(event.required_attendee_emails)
    if event.teams_meeting:
        request += " as a Teams meeting"
    else:
        request += " without a Teams meeting"
    if event.location is not None:
        request += f' at "{event.location}"'
    if event.description is not None:
        request += f' with description "{event.description}"'
    if event.recurrence is EventRecurrence.WEEKLY:
        request += (
            " repeating every "
            + ", ".join(day.title() for day in event.recurrence_weekdays)
        )
        if event.recurrence_end_date is not None:
            request += f" through {_display_date(event.recurrence_end_date)}"
        else:
            request += " with no end date"
    return request + "."


def _pending_preview_edit_fallback(event: PendingEventCreate) -> str:
    example = _escape_markdown_text(_pending_meeting_request_example(event))
    return (
        "I couldn't apply that change to the current preview. Send a complete "
        "request, for example: "
        f"{example} "
        f'Or reply exactly **"{MEETING_CREATE_APPROVAL}"** to approve the '
        "current preview."
    )


def expire_pending_event_create(state: OnboardingState, now: datetime) -> bool:
    event = state.event_create
    if event is None or event.status is not EventCreateStatus.AWAITING_CONFIRMATION:
        return False
    expires_at = event.expires_at.replace(
        tzinfo=event.expires_at.tzinfo or timezone.utc
    )
    if expires_at > now:
        return False
    state.event_create = None
    return True


def _escape_markdown_text(value: str) -> str:
    return re.sub(r"([\\`*_\[\]])", r"\\\1", value)


def _display_date(value: date) -> str:
    return f"{value.strftime('%B')} {value.day}, {value.year}"


def _display_clock(value: datetime) -> str:
    rendered = value.strftime("%I:%M %p").lstrip("0")
    return rendered.replace(":00 ", " ")


def _aware_utc_timestamp(value: datetime | None) -> datetime | None:
    if value is None or value.tzinfo is None or value.utcoffset() is None:
        return None
    return value.astimezone(timezone.utc)


def _event_elapsed_text(event: PendingEventCreate) -> str:
    return _elapsed_text(event.start, event.end)


def _elapsed_text(start: datetime, end: datetime) -> str:
    elapsed = end.astimezone(timezone.utc) - start.astimezone(timezone.utc)
    total_minutes = int(elapsed.total_seconds() // 60)
    suffix = "" if total_minutes == 1 else "s"
    return f"{total_minutes} minute{suffix}"


def _meeting_time_text(start_at: datetime, end_at: datetime) -> str:
    start = _display_clock(start_at)
    end = _display_clock(end_at)
    if start_at.date() != end_at.date():
        return (
            f"{start_at.strftime('%A, %B')} {start_at.day}, "
            f"{start_at.year}, {start}–"
            f"{end_at.strftime('%A, %B')} {end_at.day}, "
            f"{end_at.year}, {end}"
        )
    if start[-2:] == end[-2:]:
        start = start[:-3]
    return (
        f"{start_at.strftime('%A, %B')} {start_at.day}, "
        f"{start_at.year}, {start}–{end}"
    )


def _event_time_text(event: PendingEventCreate) -> str:
    return _meeting_time_text(event.start, event.end)


def _utc_offset_text(value: datetime) -> str:
    offset = value.utcoffset()
    if offset is None:
        return "UTC offset unavailable"
    total_minutes = int(offset.total_seconds() // 60)
    sign = "+" if total_minutes >= 0 else "-"
    hours, minutes = divmod(abs(total_minutes), 60)
    return f"UTC{sign}{hours:02d}:{minutes:02d}"


def _remembered_meeting(event: MutableCalendarEvent) -> RememberedMeeting:
    return RememberedMeeting(
        event_id=event.event_id,
        subject=event.subject[:200],
        start=event.start,
        end=event.end,
        timezone_name=event.timezone_name,
        required_attendee_emails=[
            attendee.address for attendee in event.attendees if attendee.address
        ][:20],
    )


def _remembered_changed_meeting(change: PendingEventChange) -> RememberedMeeting:
    attendees = list(change.current_attendee_emails)
    if change.action is EventChangeAction.ADD_ATTENDEE:
        attendees.append(change.attendee_email or "")
    elif change.action is EventChangeAction.REMOVE_ATTENDEE:
        attendees = [
            attendee
            for attendee in attendees
            if attendee.casefold() != (change.attendee_email or "").casefold()
        ]
    start = change.new_start or change.current_start
    end = change.new_end or change.current_end
    return RememberedMeeting(
        event_id=change.event_id,
        subject=change.subject,
        start=start,
        end=end,
        timezone_name=change.timezone_name,
        required_attendee_emails=attendees[:20],
    )


def _meeting_search_suggestion(state: OnboardingState) -> str:
    remembered_title = (
        state.last_meeting.subject.strip()
        if state.last_meeting is not None
        else ""
    )
    searchable_title = " ".join(remembered_title.split())
    if (
        remembered_title
        and remembered_title == searchable_title
        and len(remembered_title) <= 100
    ):
        return f"find my meetings titled {escape(remembered_title)}"
    return "find my upcoming meetings"


def _has_active_meeting_search(
    state: OnboardingState,
    now: datetime,
) -> bool:
    search = state.meeting_search
    if search is None:
        return False
    if now.astimezone(timezone.utc) >= search.expires_at.astimezone(timezone.utc):
        state.meeting_search = None
        return False
    return True


def _event_change_confirmation(change: PendingEventChange) -> str:
    subject = escape(change.subject)
    current_offset = _utc_offset_text(change.current_start)
    current_end_offset = _utc_offset_text(change.current_end)
    if current_end_offset != current_offset:
        current_offset = f"{current_offset} to {current_end_offset}"
    if change.action in {
        EventChangeAction.ADD_ATTENDEE,
        EventChangeAction.REMOVE_ATTENDEE,
    }:
        resulting_attendees = list(change.current_attendee_emails)
        if change.action is EventChangeAction.ADD_ATTENDEE:
            resulting_attendees.append(change.attendee_email or "")
            action_detail = (
                "<li><strong>Add required attendee:</strong> "
                f"{escape(change.attendee_email or '')}</li>"
            )
        else:
            resulting_attendees = [
                attendee
                for attendee in resulting_attendees
                if attendee.casefold() != (change.attendee_email or "").casefold()
            ]
            action_detail = (
                "<li><strong>Remove attendee:</strong> "
                f"{escape(change.attendee_email or '')}</li>"
            )
        attendee_text = ", ".join(resulting_attendees) or "None"
        detail = (
            f"{action_detail}"
            "<li><strong>Resulting attendees:</strong> "
            f"{escape(attendee_text)}</li>"
        )
        approval = MEETING_CHANGE_APPROVAL
        heading = "Meeting change preview"
    elif change.action is EventChangeAction.MOVE:
        new_offset = _utc_offset_text(change.new_start)
        new_end_offset = _utc_offset_text(change.new_end)
        if new_end_offset != new_offset:
            new_offset = f"{new_offset} to {new_end_offset}"
        detail = (
            "<li><strong>New time:</strong> "
            f"{escape(_meeting_time_text(change.new_start, change.new_end))} "
            f"({escape(change.timezone_name)}, "
            f"{escape(new_offset)})</li>"
        )
        approval = MEETING_CHANGE_APPROVAL
        heading = "Meeting change preview"
    else:
        detail = "<li><strong>Action:</strong> Cancel this meeting</li>"
        approval = MEETING_CANCEL_APPROVAL
        heading = "Cancellation preview"
    return (
        f"<strong>{heading}</strong><ul>"
        f"<li><strong>Assumed meeting:</strong> {subject}</li>"
        f"<li><strong>Current time:</strong> "
        f"{escape(_meeting_time_text(change.current_start, change.current_end))} "
        f"({escape(change.timezone_name)}, "
        f"{escape(current_offset)})</li>"
        f"{detail}</ul>"
        f"Reply with exactly <strong>{escape(approval)}</strong> to continue."
    )


def _event_change_existing_message(change: PendingEventChange) -> str:
    if change.status is EventChangeStatus.AWAITING_CONFIRMATION:
        return _event_change_confirmation(change)
    if change.status is EventChangeStatus.IN_PROGRESS:
        return (
            "The approved meeting change is still marked as in progress. "
            "I won't repeat it automatically."
        )
    if change.status is EventChangeStatus.AMBIGUOUS:
        return (
            "I couldn't confirm whether that meeting change completed. I won't "
            "retry it. Check the meeting before making another change."
        )
    if change.status is EventChangeStatus.SUCCEEDED:
        return "That meeting change was already requested. I won't repeat it."
    return "That meeting change is closed. Send a new request to try again."


def _change_preview_active(state: OnboardingState) -> bool:
    return (
        state.event_change is not None
        and state.event_change.status is EventChangeStatus.AWAITING_CONFIRMATION
    )


def _change_approval_phrase(state: OnboardingState) -> str | None:
    if not _change_preview_active(state):
        return None
    return (
        MEETING_CANCEL_APPROVAL
        if state.event_change.action is EventChangeAction.CANCEL
        else MEETING_CHANGE_APPROVAL
    )


def _expire_pending_event_change(state: OnboardingState, now: datetime) -> bool:
    pending = state.event_change
    if (
        pending is None
        or pending.status is not EventChangeStatus.AWAITING_CONFIRMATION
        or now.astimezone(timezone.utc) < pending.expires_at.astimezone(timezone.utc)
    ):
        return False
    state.event_change = None
    return True


def _event_is_changeable(
    event: MutableCalendarEvent | MeetingSearchEvent,
    now: datetime,
) -> str | None:
    if event.is_private:
        return "Private meetings can't be viewed or changed here."
    if event.is_cancelled:
        return "That meeting is already cancelled."
    if event.event_type != "singleInstance":
        return "This sample only changes one-time meetings, not a series."
    if not event.is_organizer:
        return "Only meetings organized by this calendar can be changed."
    if event.start.astimezone(timezone.utc) <= now.astimezone(timezone.utc):
        return "That meeting has already started or passed."
    return None


def _event_is_viewable(
    event: MutableCalendarEvent | MeetingSearchEvent,
    now: datetime,
) -> str | None:
    if event.is_private:
        return "Private meetings can't be viewed or changed here."
    if event.is_cancelled:
        return "That meeting is already cancelled."
    if (
        isinstance(event, MutableCalendarEvent)
        and event.event_type == "seriesMaster"
    ):
        if (
            event.recurrence_open_ended
            or (
                event.recurrence_end_date is not None
                and event.recurrence_end_date
                >= now.astimezone(ZoneInfo(event.timezone_name)).date()
            )
        ):
            return None
    if event.end.astimezone(timezone.utc) <= now.astimezone(timezone.utc):
        return "That meeting has already ended."
    return None


def _meeting_search_results(
    search: PendingMeetingSearch,
    timezone_name: str,
) -> str:
    items = "".join(
        (
            f"<li>{escape(candidate.subject)} — "
            f"{escape(_meeting_time_text(candidate.start, candidate.end))}</li>"
        )
        for candidate in search.candidates
    )
    return (
        "<strong>Upcoming meetings</strong><ol>"
        f"{items}</ol>"
        f"Times are shown in {escape(timezone_name)}."
    )


def _numbered_change_example(
    request: CalendarModifyProposal | CalendarDetailsProposal,
    option_number: int,
) -> str:
    if isinstance(request, CalendarDetailsProposal):
        return f"Show details for {option_number}."
    if request.action is EventChangeAction.CANCEL:
        return f"Cancel {option_number}."
    if request.action is EventChangeAction.MOVE:
        return f"Move {option_number} to 3 PM today."
    attendee = request.attendee_email or "person@example.com"
    if request.action is EventChangeAction.ADD_ATTENDEE:
        return f"Add {attendee} to {option_number}."
    return f"Remove {attendee} from {option_number}."


def _meeting_details(event: MutableCalendarEvent) -> str:
    attendees = ", ".join(
        attendee.address for attendee in event.attendees if attendee.address
    ) or "None"
    if event.recurrence_weekdays:
        recurrence_end = (
            "through " + _display_date(event.recurrence_end_date)
            if event.recurrence_end_date is not None
            else "no end date"
        )
        repeats = (
            "Every "
            + ", ".join(day.title() for day in event.recurrence_weekdays)
            + f"; {recurrence_end}"
        )
    elif event.is_recurring:
        repeats = "Recurring series"
    else:
        repeats = "None"
    description = _details_description(event.description)
    items = (
        f"<li><strong>Title:</strong> {escape(event.subject)}</li>",
        (
            f"<li><strong>When:</strong> "
            f"{escape(_meeting_time_text(event.start, event.end))} "
            f"({escape(event.timezone_name)}; "
            f"{escape(_elapsed_text(event.start, event.end))})</li>"
        ),
        f"<li><strong>Attendees:</strong> {escape(attendees)}</li>",
        (
            "<li><strong>Teams Meeting:</strong> "
            f"{'Yes' if event.teams_meeting else 'No'}</li>"
        ),
        f"<li><strong>Location:</strong> {escape(event.location or 'None')}</li>",
        (
            "<li><strong>Description:</strong> "
            f"{escape(description or 'None')}</li>"
        ),
        f"<li><strong>Repeats:</strong> {escape(repeats)}</li>",
    )
    return (
        "<p><strong>Meeting details</strong></p><ul>"
        + "".join(items)
        + "</ul>"
    )


_DETAILS_DIVIDER = re.compile(r"(?:_{10,}|-{10,})")
_DETAILS_URL = re.compile(r"https?://\S+", re.IGNORECASE)
_DETAILS_TEAMS_URL = re.compile(
    r"https?://(?:"
    r"(?:www\.)?teams\.microsoft\.com/(?:l/meetup-join|meet|meetingOptions)"
    r"|aka\.ms/JoinTeamsMeeting"
    r")\S*",
    re.IGNORECASE,
)


def _details_description(value: str | None) -> str | None:
    description = " ".join((value or "").split())
    if not description:
        return None
    markers = [
        match
        for pattern in (_DETAILS_DIVIDER, _DETAILS_URL)
        if (match := pattern.search(description)) is not None
    ]
    if not markers:
        return description[:300]
    marker = min(markers, key=lambda match: match.start())
    prefix = description[: marker.start()].rstrip(" :-|")
    if _DETAILS_TEAMS_URL.match(marker.group()):
        sentence_break, separator_length = max(
            (
                (prefix.rfind(separator), len(separator))
                for separator in (". ", "! ", "? ", "。", "！", "？")
            ),
            key=lambda item: item[0],
        )
        remnant_start = (
            sentence_break + separator_length
            if sentence_break >= 0
            else 0
        )
        remnant = prefix[remnant_start:].strip(" :-|")
        if len(remnant) <= 40:
            prefix = prefix[:remnant_start].rstrip(" :-|")
    return prefix[:300] or None


def _named_meeting_not_found(
    subject: str,
    start_date: date | None,
    end_date: date | None,
    local_date: date,
    *,
    changeable: bool = False,
) -> str:
    if start_date is None and end_date is None:
        window = f"in the next {MAX_MEETING_SEARCH_DAYS} days"
    else:
        effective_start = start_date or local_date
        effective_end = end_date or effective_start
        if effective_start == effective_end:
            window = f"on {_display_date(effective_start)}"
        else:
            window = (
                f"from {_display_date(effective_start)} through "
                f"{_display_date(effective_end)}"
            )
    return (
        f"I found no {'changeable ' if changeable else ''}upcoming meeting titled "
        f'"{_escape_markdown_text(subject)}" '
        f"{window}."
    )


def _event_create_existing_message(event: PendingEventCreate) -> str:
    if event.status == EventCreateStatus.AWAITING_CONFIRMATION:
        return _event_create_confirmation(event)
    if event.status == EventCreateStatus.CREATED:
        return (
            "This meeting was already created. I won't create it again. "
            "Send a new complete meeting request to start another preview."
        )
    if event.status == EventCreateStatus.IN_PROGRESS:
        return (
            "The approved meeting request is still marked as in progress. "
            "I won't repeat or cancel it automatically."
        )
    if event.status == EventCreateStatus.AMBIGUOUS:
        return (
            "I couldn't confirm whether the approved meeting was created. I won't "
            "retry it. Check your calendar for the exact title and time before "
            "taking any further action."
        )
    return (
        "The meeting wasn't created, and this request is closed. A new meeting "
        "requires a new preview and approval."
    )


def _unresolved_write_barrier(
    state: OnboardingState,
) -> tuple[str, str, str] | None:
    event_create = state.event_create
    if event_create is not None and event_create.status in {
        EventCreateStatus.IN_PROGRESS,
        EventCreateStatus.AMBIGUOUS,
    }:
        return (
            "create",
            _event_create_existing_message(event_create),
            "event_create_write_barrier",
        )
    event_change = state.event_change
    if event_change is not None and event_change.status in {
        EventChangeStatus.IN_PROGRESS,
        EventChangeStatus.AMBIGUOUS,
    }:
        return (
            "change",
            _event_change_existing_message(event_change),
            "event_change_write_barrier",
        )
    return None


def _proposal_date_selection(
    proposal: BriefingProposal | SuggestTimesProposal | CalendarWriteProposal,
) -> DateSelection | None:
    start_date = proposal.start_date
    end_date = (
        proposal.end_date
        if isinstance(proposal, (BriefingProposal, SuggestTimesProposal))
        else start_date
    )
    if start_date is None or end_date is None:
        return None
    if start_date == end_date:
        return DateSelection(
            kind=DateKind.EXPLICIT_DATE,
            year=start_date.year,
            month=start_date.month,
            day=start_date.day,
        )
    return DateSelection(
        kind=DateKind.EXPLICIT_RANGE,
        year=start_date.year,
        month=start_date.month,
        day=start_date.day,
        end_year=end_date.year,
        end_month=end_date.month,
        end_day=end_date.day,
    )


def _availability_constraints(
    proposal: SuggestTimesProposal,
) -> tuple[str | None, str | None, RequestTimeBound | None]:
    if proposal.daily_start_time is not None and proposal.daily_end_time is not None:
        return proposal.daily_start_time, proposal.daily_end_time, None
    if proposal.daily_start_time is not None:
        return (
            None,
            None,
            RequestTimeBound(
                kind=RequestTimeBoundKind.AFTER,
                value=proposal.daily_start_time,
            ),
        )
    if proposal.daily_end_time is not None:
        return (
            None,
            None,
            RequestTimeBound(
                kind=RequestTimeBoundKind.BEFORE,
                value=proposal.daily_end_time,
            ),
        )
    return None, None, None


def _event_request_missing_fields(request: CalendarWriteProposal) -> list[str]:
    missing: list[str] = []
    if request.recurrence is EventRecurrence.WEEKLY:
        if not request.recurrence_weekdays:
            missing.append("weekly weekday")
    elif request.start_date is None:
        missing.append("date")
    if request.event_start_time is None:
        missing.append("start time")
    if request.event_end_day_offset is not None and request.event_end_time is None:
        missing.append("end time")
    elif request.event_end_time is not None and request.event_end_day_offset is None:
        missing.append("which local date contains the end time")
    if request.invite_requested and not request.required_attendee_emails:
        missing.append("literal attendee email address")
    return missing


def _explicit_local_datetime(
    local_date: date,
    local_time: time,
    zone: ZoneInfo,
) -> datetime:
    naive = datetime.combine(local_date, local_time)
    candidates: dict[datetime, datetime] = {}
    for fold in (0, 1):
        candidate = naive.replace(tzinfo=zone, fold=fold)
        try:
            instant = candidate.astimezone(timezone.utc)
            roundtrip = instant.astimezone(zone)
        except OverflowError:
            raise ValueError("invalid_interval") from None
        if roundtrip.replace(tzinfo=None) == naive:
            candidates[instant] = candidate
    if len(candidates) != 1:
        raise ValueError("invalid_local_time")
    return next(iter(candidates.values()))


def _local_clock_is_ambiguous(value: datetime, zone: ZoneInfo) -> bool:
    local_naive = value.astimezone(zone).replace(tzinfo=None)
    instants: set[datetime] = set()
    for fold in (0, 1):
        candidate = local_naive.replace(tzinfo=zone, fold=fold)
        try:
            instant = candidate.astimezone(timezone.utc)
            roundtrip = instant.astimezone(zone)
        except OverflowError:
            raise ValueError("invalid_interval") from None
        if roundtrip.replace(tzinfo=None) == local_naive:
            instants.add(instant)
    return len(instants) > 1


def _event_request_datetimes(
    request: CalendarWriteProposal,
    *,
    now: datetime,
    zone: ZoneInfo,
) -> tuple[datetime, datetime]:
    if request.event_start_time is None:
        raise ValueError("missing_start_time")
    start_time = datetime.strptime(request.event_start_time, "%H:%M").time()
    if request.recurrence is EventRecurrence.WEEKLY:
        if len(request.recurrence_weekdays) != 1:
            raise ValueError("unsupported_recurrence")
        if request.start_date is not None:
            date_selection = _proposal_date_selection(request)
            if date_selection is None:
                raise ValueError("missing_recurrence_start")
            selected = request_for_selection(date_selection, now, zone)
            if (selected.end_date - selected.start_date).days != 1:
                raise ValueError("unsupported_date_range")
            start_date = selected.start_date
            recurrence_weekday = str(request.recurrence_weekdays[0])
            if start_date.strftime("%A").casefold() != recurrence_weekday.casefold():
                raise ValueError("recurrence_start_weekday_mismatch")
        else:
            start_date = next_named_weekday(
                request.recurrence_weekdays[0],
                now.astimezone(zone).date(),
            )
    else:
        date_selection = _proposal_date_selection(request)
        if date_selection is None:
            raise ValueError("missing_date")
        selected = request_for_selection(date_selection, now, zone)
        if (selected.end_date - selected.start_date).days != 1:
            raise ValueError("unsupported_date_range")
        start_date = selected.start_date
    can_roll_weekly_anchor = (
        request.recurrence is EventRecurrence.WEEKLY
        and (
            request.start_date is None
            or request._pending_start_anchor_applied
        )
    )
    if (
        start_date < now.astimezone(zone).date()
        and not can_roll_weekly_anchor
    ):
        raise ValueError("past_date")
    start = _explicit_local_datetime(start_date, start_time, zone)
    while (
        can_roll_weekly_anchor
        and start.astimezone(timezone.utc) <= now.astimezone(timezone.utc)
    ):
        try:
            start = _explicit_local_datetime(
                start.date() + timedelta(days=7),
                start_time,
                zone,
            )
        except OverflowError:
            raise ValueError("invalid_interval") from None
    if request.event_end_time is not None:
        end_day_offset = request.event_end_day_offset
        if end_day_offset is None:
            raise ValueError("missing_end_day_offset")
        try:
            end_date = start.date() + timedelta(days=end_day_offset)
        except OverflowError:
            raise ValueError("invalid_interval") from None
        end = _explicit_local_datetime(
            end_date,
            datetime.strptime(request.event_end_time, "%H:%M").time(),
            zone,
        )
    else:
        duration_minutes = (
            request.duration_minutes
            if request.duration_minutes is not None
            else DEFAULT_EVENT_DURATION_MINUTES
        )
        if duration_minutes <= 0:
            raise ValueError("invalid_interval")
        try:
            end = (
                start.astimezone(timezone.utc) + timedelta(minutes=duration_minutes)
            ).astimezone(zone)
        except OverflowError:
            raise ValueError("invalid_interval") from None
    if request.recurrence is EventRecurrence.WEEKLY and (
        _local_clock_is_ambiguous(start, zone) or _local_clock_is_ambiguous(end, zone)
    ):
        raise ValueError("unsupported_recurrence")
    if end.astimezone(timezone.utc) <= start.astimezone(
        timezone.utc
    ) or start.astimezone(timezone.utc) <= now.astimezone(timezone.utc):
        raise ValueError("invalid_interval")
    return start, end


def _natural_event_transaction_id(
    coordinates: ActivityCoordinates,
    state: OnboardingState,
    request: CalendarWriteProposal,
    start: datetime,
    end: datetime,
) -> str:
    material = json.dumps(
        {
            "namespace": coordinates.namespace,
            "activity": coordinates.activity_id,
            "manager": state.manager_id.casefold(),
            "subject": request.event_subject,
            "description": request.event_description,
            "location": request.event_location,
            "start": start.isoformat(),
            "end": end.isoformat(),
            "timezone": state.timezone_name,
            "attendees": request.required_attendee_emails,
            "teams": bool(request.teams_meeting),
            "recurrence": (request.recurrence or EventRecurrence.NONE).value,
            "weekdays": request.recurrence_weekdays,
            "recurrenceEnd": (
                request.recurrence_end_date.isoformat()
                if request.recurrence_end_date
                else None
            ),
        },
        ensure_ascii=True,
        separators=(",", ":"),
        sort_keys=True,
    )
    return str(uuid5(EVENT_CREATE_NAMESPACE, material))


class AgenticBearerAuth(httpx.Auth):
    def __init__(self, token: str):
        self.token = token

    def auth_flow(self, request: httpx.Request):
        request.headers["Author" + "ization"] = " ".join(("Bearer", self.token))
        yield request


@dataclass(frozen=True)
class Settings:
    project_endpoint: str
    model_deployment: str

    @classmethod
    def from_env(cls) -> Settings:
        return cls(*runtime_settings_from_env())


def authenticated_personal_coordinates(
    activity: Activity,
) -> ActivityCoordinates | None:
    conversation = activity.conversation
    sender = activity.from_property
    channel = activity.channel_id
    tenant = activity.get_agentic_tenant_id()
    agent_user = activity.get_agentic_user()
    instance = activity.get_agentic_instance_id()
    activity_id = (activity.id or "").strip()
    conversation_id = (conversation.id if conversation else "") or ""
    conversation_tenant = (conversation.tenant_id or "").strip() if conversation else ""
    sender_id = (sender.aad_object_id or "").strip() if sender else ""
    if not (
        activity.type == "message"
        and channel
        and channel.channel == "msteams"
        and activity.is_agentic_request()
        and conversation
        and conversation.conversation_type == "personal"
        and 0 < len(conversation_id) <= MAX_CONVERSATION_ID_LENGTH
        and activity_id
        and sender_id
        and agent_user
        and instance
        and tenant
        and conversation_tenant
        and GUID.fullmatch(sender_id)
        and GUID.fullmatch(agent_user)
        and GUID.fullmatch(instance)
        and GUID.fullmatch(tenant)
        and GUID.fullmatch(conversation_tenant)
        and tenant.casefold() == conversation_tenant.casefold()
    ):
        return None
    local_timezone = (activity.local_timezone or "").strip() or None
    return ActivityCoordinates(
        tenant_id=tenant.lower(),
        instance_id=instance.lower(),
        sender_id=sender_id.lower(),
        agent_user_id=agent_user.lower(),
        conversation_id=conversation_id,
        activity_id=activity_id[:512],
        local_timezone=local_timezone,
    )


def is_authenticated_personal_message(context: TurnContext) -> bool:
    return authenticated_personal_coordinates(context.activity) is not None


async def send_reply(
    context: TurnContext,
    text: str,
    *,
    text_format: str | None = None,
) -> bool:
    try:
        payload = (
            Activity(type="message", text=text, text_format=text_format)
            if text_format
            else text
        )
        await context.send_activity(payload)
    except (ClientError, TimeoutError) as error:
        logger.warning("Calendar reply failed: class=%s", type(error).__name__)
        return False
    return True


def _lock_for(namespace: str) -> asyncio.Lock:
    lock = _conversation_locks.get(namespace)
    if lock is None:
        lock = asyncio.Lock()
        _conversation_locks[namespace] = lock
    return lock


def _single_grouped_exception(
    error: BaseExceptionGroup,
) -> BaseException | None:
    leaves: list[BaseException] = []

    def collect(item: BaseException) -> None:
        if isinstance(item, BaseExceptionGroup):
            for nested in item.exceptions:
                collect(nested)
        else:
            leaves.append(item)

    collect(error)
    if len(leaves) != 1:
        return None
    return leaves[0]


def _has_cancellation_leaf(error: BaseException) -> bool:
    if isinstance(error, asyncio.CancelledError):
        return True
    return isinstance(error, BaseExceptionGroup) and any(
        _has_cancellation_leaf(item) for item in error.exceptions
    )


def _cancellation_is_active(*errors: BaseException | None) -> bool:
    task = asyncio.current_task()
    return (task is not None and task.cancelling() > 0) or any(
        error is not None and _has_cancellation_leaf(error) for error in errors
    )


def _identity_unavailable_message(error: WorkIQError | None = None) -> str:
    if error is not None and CalendarHandlers._calendar_transient(error):
        return _identity_transient_message()
    if error is not None and error.code.casefold() in {
        "invalidagentmailbox",
        "invalididentityresponse",
    }:
        return (
            "I couldn't verify who manages this assistant, so I did not access "
            "the calendar. Try again later. If it continues, contact your "
            "administrator."
        )
    return (
        "I couldn't verify who manages this assistant for this request, so I "
        "did not access the calendar. Try again later. If it continues, "
        "contact your administrator."
    )


def _identity_transient_message() -> str:
    return (
        "The service couldn't verify who manages this assistant right now, so "
        "I did not access the calendar. Try again later."
    )


_INTERPRETATION_FAILURE_MESSAGES = {
    "message_too_long": (
        "That request is too long to process safely. No calendar change was made."
    ),
    "attendee_not_grounded": (
        "I couldn't match the attendee email to your request. Please include "
        "the exact email address. No meeting request was submitted."
    ),
    "meeting_subject_not_grounded": (
        "I couldn't match the meeting title to your request. Please include "
        "the title exactly as you know it. No calendar change was made."
    ),
    "availability_contract_invalid": (
        "I couldn't determine whose availability to check. Please ask for your "
        "availability, one attendee's availability, or both, and include the "
        "attendee's exact email address when needed. No calendar was read."
    ),
    "recurrence_contract_invalid": (
        "I couldn't use those repeat details. For a weekly series, include one "
        "weekday and optionally an end date. No meeting request was submitted."
    ),
    "recurrence_weekday_missing": (
        "I couldn't determine which weekday the meeting should repeat. Please "
        "include one weekday. No meeting request was submitted."
    ),
    "recurrence_weekday_without_weekly": (
        "I couldn't use a repeat weekday without a weekly series. Please "
        "restate whether this is a one-time meeting or a weekly meeting. No "
        "meeting request was submitted."
    ),
}


def _interpretation_failure_message(reason: str) -> str:
    message = _INTERPRETATION_FAILURE_MESSAGES.get(
        reason,
        "I couldn't understand the request details. Please restate the complete "
        "request. No calendar change was made.",
    )
    return message


def _interpretation_unavailable_message(
    category: InterpretationFailureCategory,
) -> str:
    if category == InterpretationFailureCategory.RATE_LIMIT:
        return (
            "The language model is temporarily rate limited. Wait briefly and "
            "try the complete request again."
        )
    if category == InterpretationFailureCategory.INVALID_RESULT:
        return (
            "I couldn't safely understand that response, so I did not access "
            "or change the calendar. Please restate the complete request."
        )
    return (
        "I couldn't interpret that request right now, so I did not access or "
        "change the calendar. Please try the complete request again."
    )


def _has_active_meeting_preview(state: OnboardingState) -> bool:
    event = state.event_create
    return bool(
        event is not None
        and event.status is EventCreateStatus.AWAITING_CONFIRMATION
        and event.displayed
        and event.delivery_verified
        and event.preview_delivered_at is not None
    )


def _store_calendar_clarification(
    request: BriefingProposal | SuggestTimesProposal,
) -> tuple[str, str] | None:
    if isinstance(request, BriefingProposal):
        daily_start = (
            time.fromisoformat(request.daily_start_time)
            if request.daily_start_time is not None
            else None
        )
        daily_end = (
            time.fromisoformat(request.daily_end_time)
            if request.daily_end_time is not None
            else None
        )
        if not valid_daily_time_bounds(daily_start, daily_end):
            return (
                "I couldn't use that time window. Try an \"after\" time, a "
                "\"before\" time, or a range like \"9 AM to 5 PM\", for "
                'example: "Show my calendar this Friday after 2 PM." I did '
                "not read your calendar.",
                "briefing_time_window_unsupported",
            )
    date_selection = _proposal_date_selection(request)
    if date_selection is None:
        if isinstance(request, SuggestTimesProposal):
            return (
                "I need a date or bounded date range before I can search. "
                'Please try: "Find 30 minutes when I am free this Friday from '
                '12 PM to 2 PM." I have not read your calendar.',
                "meeting_date_required",
            )
        return (
            "I need a date or bounded date range before I can show a "
            'briefing. Please try: "Show my calendar this Friday." I have not '
            "read your calendar.",
            "briefing_date_required",
        )
    return None


class CalendarHandlers:
    def __init__(
        self,
        agent: AgentApplication[TurnState],
        settings: Settings,
        *,
        interpreter: Interpreter | None = None,
        clock: Callable[[], datetime] | None = None,
    ):
        self.agent = agent
        self.settings = settings
        self.interpreter = interpreter or ModelInterpreter(
            settings.project_endpoint,
            settings.model_deployment,
        )
        self.clock = clock or partial(datetime.now, timezone.utc)

    @asynccontextmanager
    async def workiq_client(
        self,
        context: TurnContext,
    ) -> AsyncIterator[CalendarWorkIQ]:
        activity_agent_user = context.activity.get_agentic_user()
        if not activity_agent_user:
            raise WorkIQAuthorizationUnavailable("Agent-user identity is missing.")
        token = await self.agent.auth.exchange_token(
            context, scopes=[WORKIQ_SCOPE], auth_handler_id="AGENTIC"
        )
        if not token.token:
            raise WorkIQAuthorizationUnavailable(
                "Agent-user Work IQ authorization returned no token."
            )
        body_completed = False
        body_error: BaseException | None = None
        try:
            async with httpx.AsyncClient(
                headers={
                    "Authorization": "******",
                    "Accept-Encoding": "identity",
                },
                auth=AgenticBearerAuth(token.token),
                timeout=30,
                follow_redirects=False,
                event_hooks={"response": [bound_response]},
            ) as client:
                async with streamable_http_client(
                    WORKIQ_ENDPOINT, http_client=client
                ) as (read, write, _):
                    async with ClientSession(
                        read, write, read_timeout_seconds=timedelta(seconds=30)
                    ) as session:
                        await session.initialize()
                        try:
                            yield CalendarWorkIQ(session)
                        except BaseException as error:
                            body_error = error
                            raise
                        else:
                            body_completed = True
        except BaseExceptionGroup as error:
            if _cancellation_is_active(body_error, error):
                raise asyncio.CancelledError() from error
            if body_error is not None:
                raise body_error from error
            leaf = _single_grouped_exception(error)
            if body_completed:
                raise WorkIQCleanupError(type(leaf or error).__name__) from error
            if isinstance(
                leaf,
                (
                    WorkIQError,
                    asyncio.TimeoutError,
                    httpx.HTTPError,
                    WorkIQAuthorizationUnavailable,
                ),
            ):
                raise leaf from error
            raise
        except BaseException as error:
            if _cancellation_is_active(body_error, error):
                raise asyncio.CancelledError() from error
            if body_error is not None and error is not body_error:
                raise body_error from error
            if body_completed:
                raise WorkIQCleanupError(type(error).__name__) from error
            raise

    @staticmethod
    def _calendar_access_denied(error: WorkIQError) -> bool:
        if error.diagnostic.conflict:
            return False
        code = error.code.casefold()
        code_denied = (
            "accessdenied" in code
            or "forbidden" in code
            or "policy" in code
            or "blocked" in code
        )
        return error.status in {401, 403} or (
            code_denied
            and (
                error.operation is not WorkIQOperation.READ_CALENDAR
                or error.status == 0
            )
        )

    @staticmethod
    def _calendar_transient(error: WorkIQError) -> bool:
        code = error.code.casefold()
        return (
            error.status in {408, 429}
            or error.status >= 500
            or code in {"mcptimeout", "requesttimeout"}
        )

    @staticmethod
    def _calendar_unknown_guidance(
        state: OnboardingState,
        *,
        unavailable_result: str,
        retry_request: str,
    ) -> str:
        return (
            "I couldn't verify complete usable calendar data for that window, "
            f"so I couldn't {unavailable_result}. If your primary calendar is "
            "already shared with this agent, "
            f"{retry_request}. Otherwise, review these sharing steps:\n\n"
            + sharing_guidance(state)
        )

    @staticmethod
    def _event_create_success_message(
        event: PendingEventCreate,
        receipt: CreatedEventReceipt,
    ) -> str:
        lines = [
            "Created "
            + f"**{_escape_markdown_text(event.subject)}** "
            + f"for {_event_time_text(event)} "
            + f"({event.timezone_name})."
        ]
        if event.required_attendee_emails:
            lines.append(
                "Invitations were requested for "
                + ", ".join(
                    _escape_markdown_text(email)
                    for email in event.required_attendee_emails
                )
                + ". Delivery was not independently verified."
            )
        else:
            lines[0] += " No attendees were added."
        if event.recurrence is EventRecurrence.WEEKLY:
            recurrence_end = (
                "through " + _display_date(event.recurrence_end_date)
                if event.recurrence_end_date
                else "no end date"
            )
            lines.append(
                "Repeats every "
                + ", ".join(day.title() for day in event.recurrence_weekdays)
                + f"; {recurrence_end}."
            )
        if event.teams_meeting:
            lines.append(
                "Teams meeting: "
                + (
                    "join link confirmed."
                    if receipt.teams_join_url_verified
                    else "a join link was not confirmed in the create response."
                )
            )
        return "\n\n".join(lines)

    async def _handle_event_create_request(
        self,
        workiq: CalendarWorkIQ,
        state: OnboardingState,
        request: CalendarWriteProposal,
        coordinates: ActivityCoordinates,
        identity: IdentityBinding,
        now: datetime,
    ) -> tuple[str, str]:
        barrier = _unresolved_write_barrier(state)
        if barrier is not None:
            return barrier[1], barrier[2]
        current_event = state.event_create
        if current_event is not None:
            if current_event.status is not EventCreateStatus.AWAITING_CONFIRMATION:
                state.event_create = None
        missing_fields = _event_request_missing_fields(request)
        if missing_fields:
            return (
                "I still need: "
                + ", ".join(missing_fields)
                + ". Send a new complete meeting request with all required "
                "details. No meeting has been scheduled.",
                "event_create_details_required",
            )
        if state.timezone_name is None:
            return (
                stage_guidance(state) + " No meeting has been scheduled.",
                "event_create_timezone_required",
            )
        zone = ZoneInfo(state.timezone_name)
        try:
            start, end = _event_request_datetimes(
                request,
                now=now,
                zone=zone,
            )
        except ValueError as error:
            if str(error) == "past_date":
                return (
                    "The requested meeting date is in the past. Send a new "
                    "complete meeting request with a future date. No meeting "
                    "has been scheduled.",
                    "event_create_date_in_past",
                )
            return (
                "I couldn't resolve one future meeting interval in "
                f"{state.timezone_name}. Send a new complete meeting request "
                "with a start date and an unambiguous end date and time, or "
                "duration. No meeting has "
                "been scheduled.",
                "event_create_time_invalid",
            )
        if (
            request.recurrence_end_date is not None
            and request.recurrence_end_date < start.date()
        ):
            return (
                "The requested series end date is before the first occurrence. "
                "Send a new complete weekly meeting request with an end date "
                "on or after the first occurrence. I did not remove the end "
                "date or make the series ongoing. No meeting has been scheduled.",
                "event_create_recurrence_end_invalid",
            )
        if state.connection_checked_at is None:
            probe_message, probe_outcome = await self._handle_calendar_request(
                workiq,
                state,
                ConnectionCheckProposal(intent="check_connection"),
                identity,
                now,
            )
            if probe_outcome != "calendar_probe_succeeded":
                return probe_message, probe_outcome
        event = PendingEventCreate(
            subject=request.event_subject or DEFAULT_EVENT_SUBJECT,
            start=start,
            end=end,
            end_mode=(
                "explicit"
                if request.event_end_time is not None
                else "duration"
            ),
            timezone_name=state.timezone_name,
            description=request.event_description,
            location=request.event_location,
            required_attendee_emails=request.required_attendee_emails,
            teams_meeting=bool(request.teams_meeting),
            recurrence=request.recurrence or EventRecurrence.NONE,
            recurrence_weekdays=request.recurrence_weekdays,
            recurrence_end_date=request.recurrence_end_date,
            source="natural",
            transaction_id=_natural_event_transaction_id(
                coordinates,
                state,
                request,
                start,
                end,
            ),
            expires_at=now + PENDING_TTL,
        )
        state.event_create = event
        return (
            _event_create_confirmation(event),
            "event_create_confirmation_required",
        )

    async def _handle_event_change_request(
        self,
        workiq: CalendarWorkIQ,
        state: OnboardingState,
        request: CalendarModifyProposal,
        now: datetime,
    ) -> tuple[str, str]:
        barrier = _unresolved_write_barrier(state)
        if barrier is not None:
            return barrier[1], barrier[2]
        state.event_change = None
        if (
            request.selection_number is not None
            and _has_active_meeting_search(state, now)
        ):
            event, refusal = await self._select_meeting(
                workiq,
                state,
                request.selection_number,
                now,
            )
            if refusal is not None:
                return refusal
            if event is None:
                raise RuntimeError("Meeting selection did not return an event.")
        elif request.subject_hint is not None:
            search_reply, search_outcome = await self._handle_meeting_search(
                workiq,
                state,
                CalendarFindProposal(
                    intent="calendar_find",
                    keyword=request.subject_hint,
                    start_date=request.start_date,
                    end_date=request.end_date,
                ),
                now,
            )
            search = state.meeting_search
            if search is None:
                if search_outcome == "meeting_find_no_matches":
                    return (
                        _named_meeting_not_found(
                            request.subject_hint,
                            request.start_date,
                            request.end_date,
                            now.astimezone(
                                ZoneInfo(state.timezone_name)
                            ).date(),
                            changeable=True,
                        ),
                        "event_change_target_not_found",
                    )
                return search_reply, search_outcome
            if search.incomplete or len(search.candidates) != 1:
                option_number = min(2, len(search.candidates))
                return (
                    search_reply
                    + " Try: <strong>"
                    + escape(_numbered_change_example(request, option_number))
                    + "</strong>",
                    "event_change_target_multiple",
                )
            event, refusal = await self._select_meeting(workiq, state, 1, now)
            if refusal is not None:
                state.meeting_search = None
                return refusal
            if event is None:
                raise RuntimeError("Meeting title search did not return an event.")
            state.meeting_search = None
        else:
            remembered = state.last_meeting
            if remembered is None:
                return (
                    "I don't have a recent meeting from this chat to change. "
                    "Create a meeting here first.",
                    "event_change_target_missing",
                )
            if state.timezone_name is None:
                return stage_guidance(state), "event_change_timezone_required"
            try:
                event = await workiq.get_event(
                    state.manager_id,
                    remembered.event_id,
                    ZoneInfo(state.timezone_name),
                )
            except WorkIQError as error:
                if error.status == 404:
                    if (
                        state.last_meeting is not None
                        and state.last_meeting.event_id == remembered.event_id
                    ):
                        state.last_meeting = None
                    state.event_change = None
                    return (
                        "That remembered meeting is no longer available. Create or "
                        "change another meeting before referring to \"that meeting\".",
                        "event_change_target_not_found",
                    )
                if error.status == 403:
                    return (
                        "Calendar edit access is not available for that meeting. I "
                        "did not change it.",
                        "event_change_access_denied",
                    )
                return (
                    "I couldn't retrieve that meeting right now, so I did not "
                    "change it. Retry later.",
                    "event_change_read_unavailable",
                )
            ineligible = _event_is_changeable(event, now)
            if ineligible is not None:
                if event.is_cancelled or event.event_type != "singleInstance":
                    state.last_meeting = None
                state.event_change = None
                return (
                    ineligible + " I did not change it.",
                    "event_change_ineligible",
                )

        attendee_email: str | None = None
        new_start: datetime | None = None
        new_end: datetime | None = None
        if request.action in {
            EventChangeAction.ADD_ATTENDEE,
            EventChangeAction.REMOVE_ATTENDEE,
        }:
            attendee_email = request.attendee_email
            if attendee_email is None:
                raise TypeError("Admitted attendee change is missing an email.")
            attendee_present = any(
                attendee.address.casefold() == attendee_email.casefold()
                for attendee in event.attendees
            )
            if (
                request.action is EventChangeAction.ADD_ATTENDEE
                and attendee_present
            ):
                state.last_meeting = _remembered_meeting(event)
                if request.selection_number is not None:
                    state.meeting_search = None
                state.event_change = None
                return (
                    f"{attendee_email} is already an attendee on "
                    f"**{_escape_markdown_text(event.subject)}**. I did not "
                    "send another update.",
                    "event_change_attendee_already_present",
                )
            if (
                request.action is EventChangeAction.REMOVE_ATTENDEE
                and not attendee_present
            ):
                state.last_meeting = _remembered_meeting(event)
                if request.selection_number is not None:
                    state.meeting_search = None
                state.event_change = None
                return (
                    f"{attendee_email} is not an attendee on "
                    f"**{_escape_markdown_text(event.subject)}**. I did not "
                    "send an update.",
                    "event_change_attendee_not_present",
                )
            if (
                request.action is EventChangeAction.ADD_ATTENDEE
                and len(event.attendees) >= 20
            ):
                return (
                    "That meeting already has the maximum 20 attendees supported "
                    "by this sample. I did not change it.",
                    "event_change_attendee_limit",
                )
        elif request.action is EventChangeAction.MOVE:
            if request.shift_minutes is not None:
                delta = timedelta(minutes=request.shift_minutes)
                try:
                    new_start = (
                        event.start.astimezone(timezone.utc) + delta
                    ).astimezone(event.start.tzinfo)
                    new_end = (
                        event.end.astimezone(timezone.utc) + delta
                    ).astimezone(event.end.tzinfo)
                except (OverflowError, ValueError):
                    return (
                        "That time change is outside the supported calendar range. "
                        "I did not change the meeting.",
                        "event_change_time_invalid",
                    )
            else:
                if (
                    request.move_start_date is None
                    or request.move_start_time is None
                ):
                    raise TypeError("Admitted absolute move is missing its start.")
                manager_zone = ZoneInfo(state.timezone_name)
                try:
                    new_start = _explicit_local_datetime(
                        request.move_start_date,
                        datetime.strptime(
                            request.move_start_time,
                            "%H:%M",
                        ).time(),
                        manager_zone,
                    )
                    if request.move_end_time is not None:
                        if request.move_end_day_offset is None:
                            raise TypeError(
                                "Admitted absolute move is missing its end date."
                            )
                        new_end_date = request.move_start_date + timedelta(
                            days=request.move_end_day_offset
                        )
                        new_end = _explicit_local_datetime(
                            new_end_date,
                            datetime.strptime(
                                request.move_end_time,
                                "%H:%M",
                            ).time(),
                            manager_zone,
                        )
                    else:
                        duration = (
                            event.end.astimezone(timezone.utc)
                            - event.start.astimezone(timezone.utc)
                        )
                        new_end = (
                            new_start.astimezone(timezone.utc) + duration
                        ).astimezone(manager_zone)
                except (OverflowError, ValueError):
                    return (
                        "That new date or time is invalid or ambiguous in "
                        f"{state.timezone_name}. I did not change the meeting.",
                        "event_change_time_invalid",
                    )
            if new_end.astimezone(timezone.utc) <= new_start.astimezone(timezone.utc):
                return (
                    "The new meeting end must be after its start. I did not "
                    "change the meeting.",
                    "event_change_time_invalid",
                )
            if (
                new_start.astimezone(timezone.utc)
                == event.start.astimezone(timezone.utc)
                and new_end.astimezone(timezone.utc)
                == event.end.astimezone(timezone.utc)
            ):
                state.last_meeting = _remembered_meeting(event)
                if request.selection_number is not None:
                    state.meeting_search = None
                state.event_change = None
                return (
                    f"**{_escape_markdown_text(event.subject)}** is already at "
                    f"{_meeting_time_text(event.start, event.end)}. I did not "
                    "send an update.",
                    "event_change_time_unchanged",
                )
            if new_start.astimezone(timezone.utc) <= now.astimezone(timezone.utc):
                return (
                    "That change would move the meeting into the past. I did "
                    "not change it.",
                    "event_change_time_in_past",
                )

        state.last_meeting = _remembered_meeting(event)
        if request.selection_number is not None:
            state.meeting_search = None
        state.event_change = PendingEventChange(
            action=request.action,
            event_id=event.event_id,
            subject=event.subject[:200],
            etag=event.etag,
            current_start=event.start,
            current_end=event.end,
            timezone_name=event.timezone_name,
            current_attendee_emails=[
                attendee.address for attendee in event.attendees if attendee.address
            ],
            attendee_email=attendee_email,
            new_start=new_start,
            new_end=new_end,
            expires_at=now + PENDING_TTL,
        )
        return (
            _event_change_confirmation(state.event_change),
            "event_change_confirmation_required",
        )

    async def _handle_meeting_search(
        self,
        workiq: CalendarWorkIQ,
        state: OnboardingState,
        request: CalendarFindProposal,
        now: datetime,
        *,
        read_only: bool = False,
    ) -> tuple[str, str]:
        if state.timezone_name is None:
            return stage_guidance(state), "meeting_find_timezone_required"
        manager_zone = ZoneInfo(state.timezone_name)
        local_now = now.astimezone(manager_zone)
        start_date = request.start_date or local_now.date()
        end_date = request.end_date or (
            start_date
            if request.start_date is not None
            else start_date + timedelta(days=MAX_MEETING_SEARCH_DAYS - 1)
        )
        if end_date < start_date:
            state.meeting_search = None
            return (
                "The meeting search end date must be on or after its start date.",
                "meeting_find_date_range_invalid",
            )
        if (end_date - start_date).days + 1 > MAX_MEETING_SEARCH_DAYS:
            state.meeting_search = None
            return (
                f"Search at most {MAX_MEETING_SEARCH_DAYS} days at a time.",
                "meeting_find_range_too_wide",
            )
        if end_date < local_now.date():
            state.meeting_search = None
            return (
                "This picker searches upcoming meetings, not past meetings.",
                "meeting_find_past_only",
            )
        start = max(
            local_now,
            datetime.combine(start_date, time.min, manager_zone),
        )
        try:
            exclusive_end_date = end_date + timedelta(days=1)
        except OverflowError:
            state.meeting_search = None
            return (
                "That meeting search date is outside the supported calendar range.",
                "meeting_find_date_out_of_range",
            )
        end = datetime.combine(exclusive_end_date, time.min, manager_zone)
        try:
            page = await workiq.upcoming_meetings(
                state.manager_id,
                start,
                end,
                manager_zone,
            )
        except WorkIQError as error:
            state.meeting_search = None
            if error.status == 403:
                return (
                    "Calendar read access is not available, so I couldn't find "
                    "upcoming meetings.",
                    "meeting_find_access_denied",
                )
            return (
                "I couldn't retrieve upcoming meetings right now. Try again later.",
                "meeting_find_unavailable",
            )
        keyword = request.keyword.casefold() if request.keyword is not None else None
        matches = [
            event
            for event in page.events
            if (
                _event_is_viewable(event, now)
                if read_only
                else _event_is_changeable(event, now)
            )
            is None
            and (keyword is None or keyword in event.subject.casefold())
        ]
        if not matches:
            state.meeting_search = None
            if page.incomplete:
                return (
                    "The calendar returned a partial result set, so I couldn't "
                    "safely confirm there were no matches. Use a shorter date "
                    "range or a more specific title.",
                    "meeting_find_incomplete",
                )
            return (
                "I found no eligible upcoming meetings in that window.",
                "meeting_find_no_matches",
            )
        candidates = [
            MeetingSearchCandidate(
                event_id=event.event_id,
                subject=event.subject[:200],
                start=event.start,
                end=event.end,
            )
            for event in matches[:MAX_MEETING_SEARCH_RESULTS]
        ]
        state.meeting_search = PendingMeetingSearch(
            candidates=candidates,
            expires_at=now + PENDING_TTL,
            incomplete=page.incomplete,
        )
        reply = _meeting_search_results(
            state.meeting_search,
            state.timezone_name,
        )
        if len(matches) > MAX_MEETING_SEARCH_RESULTS:
            reply += (
                " Showing the first five eligible matches; refine the title or "
                "date range if the meeting is not listed."
            )
        if page.incomplete:
            reply += (
                " The calendar returned a partial page, so additional matches "
                "may exist; use a shorter date range or a more specific title."
            )
        return reply, "meeting_find_results"

    async def _handle_meeting_details(
        self,
        workiq: CalendarWorkIQ,
        state: OnboardingState,
        request: CalendarDetailsProposal,
        now: datetime,
    ) -> tuple[str, str]:
        selected_target = False
        if (
            request.selection_number is not None
            and _has_active_meeting_search(state, now)
        ):
            event, refusal = await self._select_meeting(
                workiq,
                state,
                request.selection_number,
                now,
                read_only=True,
            )
            if refusal is not None:
                return refusal
            selected_target = True
        elif request.subject_hint is not None:
            search_reply, search_outcome = await self._handle_meeting_search(
                workiq,
                state,
                CalendarFindProposal(
                    intent="calendar_find",
                    keyword=request.subject_hint,
                    start_date=request.start_date,
                    end_date=request.end_date,
                ),
                now,
                read_only=True,
            )
            search = state.meeting_search
            if search is None:
                if search_outcome == "meeting_find_no_matches":
                    if state.timezone_name is None:
                        return (
                            stage_guidance(state),
                            "meeting_details_timezone_required",
                        )
                    return (
                        _named_meeting_not_found(
                            request.subject_hint,
                            request.start_date,
                            request.end_date,
                            now.astimezone(
                                ZoneInfo(state.timezone_name)
                            ).date(),
                        ),
                        "meeting_details_target_not_found",
                    )
                return search_reply, search_outcome
            if search.incomplete or len(search.candidates) != 1:
                option_number = min(2, len(search.candidates))
                return (
                    search_reply
                    + " Try: <strong>"
                    + escape(_numbered_change_example(request, option_number))
                    + "</strong>",
                    "meeting_details_target_multiple",
                )
            event, refusal = await self._select_meeting(
                workiq,
                state,
                1,
                now,
                read_only=True,
            )
            if refusal is not None:
                state.meeting_search = None
                return refusal
            state.meeting_search = None
            selected_target = True
        else:
            remembered = state.last_meeting
            if remembered is None:
                return (
                    "I don't have a current meeting target in this chat. Find a "
                    "meeting or name its title first.",
                    "meeting_details_target_missing",
                )
            if state.timezone_name is None:
                return (
                    stage_guidance(state),
                    "meeting_details_timezone_required",
                )
            try:
                event = await workiq.get_event(
                    state.manager_id,
                    remembered.event_id,
                    ZoneInfo(state.timezone_name),
                )
            except WorkIQError as error:
                if error.status == 404:
                    state.last_meeting = None
                    return (
                        "That meeting is no longer available.",
                        "meeting_details_target_not_found",
                    )
                return (
                    "I couldn't retrieve that meeting's details right now. "
                    "Try again later.",
                    "meeting_details_unavailable",
                )
            refusal = _event_is_viewable(event, now)
            if refusal is not None:
                return refusal, "meeting_details_ineligible"
        if event is None:
            raise RuntimeError("Meeting details targeting did not return an event.")
        if selected_target:
            state.last_meeting = _remembered_meeting(event)
            state.meeting_search = None
        return _meeting_details(event), "meeting_details_returned"

    async def _select_meeting(
        self,
        workiq: CalendarWorkIQ,
        state: OnboardingState,
        selection_number: int,
        now: datetime,
        *,
        read_only: bool = False,
    ) -> tuple[MutableCalendarEvent | None, tuple[str, str] | None]:
        search = state.meeting_search
        if search is None:
            return None, (
                "There isn't a current numbered meeting list. Try: "
                f"<strong>{_meeting_search_suggestion(state)}</strong> first.",
                "meeting_pick_missing_search",
            )
        if now.astimezone(timezone.utc) >= search.expires_at.astimezone(timezone.utc):
            state.meeting_search = None
            return None, (
                "That numbered meeting list expired. Try: "
                f"<strong>{_meeting_search_suggestion(state)}</strong> first.",
                "meeting_pick_expired",
            )
        index = selection_number - 1
        if index >= len(search.candidates):
            option_count = len(search.candidates)
            return None, (
                (
                    "There is only 1 meeting in this list. Use "
                    "<strong>1</strong> or <strong>first</strong> to identify it."
                    if option_count == 1
                    else (
                        f"There are only {option_count} meetings in this list. "
                        "Choose an option from <strong>1</strong> to "
                        f"<strong>{option_count}</strong>."
                    )
                ),
                "meeting_pick_out_of_range",
            )
        if state.timezone_name is None:
            return None, (
                stage_guidance(state),
                "meeting_pick_timezone_required",
            )
        candidate = search.candidates[index]
        try:
            event = await workiq.get_event(
                state.manager_id,
                candidate.event_id,
                ZoneInfo(state.timezone_name),
            )
        except WorkIQError as error:
            if error.status == 404:
                state.meeting_search = None
                return None, (
                    "That meeting is no longer available. Find upcoming meetings "
                    "again.",
                    "meeting_pick_not_found",
                )
            return None, (
                "I couldn't re-check that meeting. Try again later.",
                "meeting_pick_unavailable",
            )
        refusal = (
            _event_is_viewable(event, now)
            if read_only
            else _event_is_changeable(event, now)
        )
        if refusal is not None:
            state.meeting_search = None
            return None, (
                refusal
                + (
                    " I couldn't show its details."
                    if read_only
                    else " No change was made."
                ),
                "meeting_pick_ineligible",
            )
        return event, None

    async def _handle_meeting_pick(
        self,
        workiq: CalendarWorkIQ,
        state: OnboardingState,
        request: CalendarPickProposal,
        now: datetime,
    ) -> tuple[str, str]:
        event, refusal = await self._select_meeting(
            workiq,
            state,
            request.selection_number,
            now,
        )
        if refusal is not None:
            return refusal
        if event is None:
            raise RuntimeError("Meeting selection did not return an event.")
        state.last_meeting = _remembered_meeting(event)
        state.meeting_search = None
        if (
            state.event_change is None
            or state.event_change.status
            not in {
                EventChangeStatus.IN_PROGRESS,
                EventChangeStatus.AMBIGUOUS,
            }
        ):
            state.event_change = None
        return (
            f"I'll use **{_escape_markdown_text(event.subject)}** at "
            f"{_meeting_time_text(event.start, event.end)} "
            f"({_escape_markdown_text(event.timezone_name)}) when you refer to "
            '"that meeting".',
            "meeting_pick_selected",
        )

    async def _handle_calendar_request(
        self,
        workiq: CalendarWorkIQ,
        state: OnboardingState,
        request: ConnectionCheckProposal | BriefingProposal | SuggestTimesProposal,
        identity: IdentityBinding,
        now: datetime,
    ) -> tuple[str, str]:
        if state.timezone_name is None:
            return (
                stage_guidance(state),
                "calendar_timezone_required",
            )

        manager_zone = ZoneInfo(state.timezone_name)
        if isinstance(request, ConnectionCheckProposal):
            local_now = now.astimezone(manager_zone)
            next_midnight = datetime.combine(
                local_now.date() + timedelta(days=1),
                time.min,
                manager_zone,
            )
            end = min(local_now + timedelta(hours=1), next_midnight)
            try:
                await workiq.probe_calendar_view(
                    identity.manager_id,
                    local_now,
                    end,
                    manager_zone,
                )
            except WorkIQError as error:
                logger.warning(
                    "Calendar connection probe failed: status=%s code=%s",
                    error.status,
                    error.code,
                )
                if self._calendar_access_denied(error):
                    state.connection_checked_at = None
                    state.connection_access_denied_at = now
                    state.stage = OnboardingStage.NEEDS_CALENDAR_CONNECTION
                    return (
                        "I can't access your primary calendar yet.\n\n"
                        + sharing_guidance(state),
                        "calendar_access_denied",
                    )
                if error.status == 404:
                    return (
                        "I couldn't reach your calendar, so I couldn't confirm "
                        "the connection. Try the connection check again later. "
                        "No event details were displayed.",
                        "calendar_probe_route_unavailable",
                    )
                if error.status == 429:
                    return (
                        "The calendar service is temporarily rate limited. Wait "
                        "briefly and ask me to check the connection again.",
                        "calendar_probe_throttled",
                    )
                if self._calendar_transient(error):
                    return (
                        "The calendar service was temporarily unavailable. Ask "
                        "me to check the connection again later.",
                        "calendar_probe_unavailable",
                    )
                return (
                    self._calendar_unknown_guidance(
                        state,
                        unavailable_result="confirm the connection",
                        retry_request="retry the connection check",
                    ),
                    "calendar_probe_invalid",
                )
            except (
                asyncio.TimeoutError,
                httpx.HTTPError,
                WorkIQAuthorizationUnavailable,
            ):
                logger.warning("Calendar connection probe transport was unavailable")
                return (
                    "The calendar connection check was temporarily unavailable. "
                    "Ask me to check it again later.",
                    "calendar_probe_unavailable",
                )
            state.connection_checked_at = now
            state.connection_access_denied_at = None
            state.stage = OnboardingStage.READY_FOR_BRIEFING
            return (
                "Calendar connected.",
                "calendar_probe_succeeded",
            )

        clarification = _store_calendar_clarification(
            request,
        )
        if clarification is not None:
            return clarification

        if isinstance(request, SuggestTimesProposal):
            date_selection = _proposal_date_selection(request)
            if date_selection is None:
                raise RuntimeError("Availability date was not resolved.")
            working_start, working_end, request_time_bound = _availability_constraints(
                request
            )
            try:
                exact_start = request.exact_start_time
                if exact_start is not None:
                    if request.duration_minutes is None:
                        raise ValueError("An exact start requires a meeting duration.")
                    window = compile_exact_duration_window(
                        date_selection,
                        now,
                        manager_zone,
                        start_time=exact_start,
                        duration_minutes=request.duration_minutes,
                    )
                else:
                    window = availability_window(
                        date_selection,
                        now,
                        manager_zone,
                        request.window_start_time,
                        request.window_end_time,
                    )
            except DateWindowTooWideError as error:
                return (
                    f"{error.label} spans {error.span_days} days, but meeting "
                    f"searches can cover at most {error.max_span_days} days. "
                    "Please send a new complete request with the duration, your "
                    "chosen future date or bounded date range, and any hours or "
                    "attendee. I did not read your calendar or keep a partial "
                    "search.",
                    "meeting_date_invalid",
                )
            except ValueError as error:
                return (
                    f"I couldn't use that availability window: {error} "
                    "Availability windows must include today or a later local "
                    "date and can cover at most 14 days. I did not read your "
                    "calendar.",
                    "meeting_date_invalid",
                )
            try:
                working_hours = (
                    WorkingHours(
                        time.fromisoformat(working_start),
                        time.fromisoformat(working_end),
                    )
                    if working_start and working_end
                    else WorkingHours()
                )
                effective_window = (
                    window
                    if request.duration_minutes is None
                    else (
                        window
                        if exact_start is not None
                        and now.astimezone(timezone.utc)
                        < window.start.astimezone(timezone.utc)
                        else (
                            None
                            if exact_start is not None
                            else effective_availability_window(window, now)
                        )
                    )
                )
                segments = (
                    ((effective_window.start, effective_window.end),)
                    if exact_start is not None and effective_window is not None
                    else (
                        search_segments(
                            effective_window,
                            working_hours,
                            request_time_bound,
                        )
                        if effective_window is not None
                        else ()
                    )
                )
            except ValueError as error:
                return (
                    f"I couldn't use that availability window: {error} "
                    "I did not read any calendar.",
                    "meeting_date_invalid",
                )
            schedule_request: ScheduleProbeRequest | None = None
            if segments and request.availability_mode is not AvailabilityMode.MANAGER:
                if request.attendee_email is None:
                    raise RuntimeError(
                        "Attendee availability mode requires one attendee email."
                    )
                try:
                    schedule_request = ScheduleProbeRequest.padded(
                        email=request.attendee_email,
                        requested_start=effective_window.start,
                        requested_end=effective_window.end,
                        business_timezone_name=state.timezone_name,
                        interval_minutes=15,
                    )
                except ValueError as error:
                    return (
                        f"I couldn't use that attendee availability window: "
                        f"{error} I did not read either calendar.",
                        "attendee_availability_invalid",
                    )
            if not segments:
                return (
                    "That availability request has no time left after applying "
                    "the dated window and daily-time filters, so I did not read "
                    "any calendar.",
                    "meeting_window_empty",
                )
            try:
                page = (
                    CalendarPage((), False)
                    if request.availability_mode is AvailabilityMode.ATTENDEE
                    else await workiq.availability_view(
                        identity.manager_id,
                        effective_window.start,
                        effective_window.end,
                        manager_zone,
                    )
                )
            except WorkIQError as error:
                logger.warning(
                    "Calendar availability read failed: status=%s code=%s",
                    error.status,
                    error.code,
                )
                if self._calendar_access_denied(error):
                    state.connection_checked_at = None
                    state.connection_access_denied_at = now
                    state.stage = OnboardingStage.NEEDS_CALENDAR_CONNECTION
                    return (
                        "I can't access your primary calendar yet, so I did not "
                        "suggest times.\n\n" + sharing_guidance(state),
                        "meeting_access_revoked",
                    )
                if error.status == 404:
                    return (
                        "I couldn't retrieve your calendar, so I couldn't "
                        "suggest times. Please retry your availability request "
                        "later.",
                        "meeting_route_unavailable",
                    )
                if error.status == 429:
                    return (
                        "The calendar service is temporarily rate limited, so I "
                        "couldn't suggest times. Wait briefly and retry your "
                        "availability request.",
                        "meeting_search_throttled",
                    )
                if self._calendar_transient(error):
                    return (
                        "I couldn't retrieve your calendar right now, so I "
                        "couldn't suggest times. Retry your availability request "
                        "later.",
                        "meeting_search_unavailable",
                    )
                return (
                    self._calendar_unknown_guidance(
                        state,
                        unavailable_result="suggest times",
                        retry_request="retry your original availability question",
                    ),
                    "meeting_search_invalid",
                )
            except (
                asyncio.TimeoutError,
                httpx.HTTPError,
                WorkIQAuthorizationUnavailable,
            ):
                logger.warning("Calendar availability transport was unavailable")
                return (
                    "I couldn't retrieve your calendar right now, so I couldn't "
                    "suggest times. Retry your availability request later.",
                    "meeting_search_unavailable",
                )
            if request.availability_mode is not AvailabilityMode.ATTENDEE:
                state.connection_checked_at = now
                state.connection_access_denied_at = None
                state.stage = OnboardingStage.READY_FOR_BRIEFING
            if schedule_request is not None:
                try:
                    schedule = await workiq.get_schedule(schedule_request)
                except (
                    asyncio.TimeoutError,
                    httpx.HTTPError,
                    WorkIQAuthorizationUnavailable,
                    WorkIQError,
                    ValueError,
                ) as error:
                    logger.warning(
                        "Attendee schedule read failed: type=%s",
                        type(error).__name__,
                    )
                    return (
                        "I couldn't retrieve this person's calendar "
                        "availability.",
                        "attendee_availability_unavailable",
                    )
                attendee_page = schedule_availability_page(
                    schedule_request,
                    schedule,
                )
                if attendee_page.incomplete:
                    return (
                        "I couldn't retrieve this person's calendar "
                        "availability.",
                        "attendee_availability_unavailable",
                    )
                page = combine_availability_pages(page, attendee_page)
            if page.incomplete:
                return (
                    "I couldn't confirm complete availability for that window, "
                    "so I can't safely list free time. Try a shorter window.",
                    "meeting_search_incomplete",
                )
            if request.duration_minutes is None:
                intervals = free_intervals(
                    page,
                    window,
                    working_hours,
                    now,
                    request_time_bound,
                    segments=segments,
                )
                return (
                    format_free_intervals(
                        intervals,
                        window,
                        working_hours,
                        state.timezone_name,
                        request.attendee_email,
                        request_time_bound,
                        request.availability_mode,
                        explicit_hours=bool(working_start and working_end),
                        now=now,
                    ),
                    "calendar_free_intervals_returned",
                )
            slots = (
                exact_slot_if_available(
                    page,
                    window,
                    request.duration_minutes,
                    now,
                )
                if exact_start is not None
                else suggest_slots(
                    page,
                    window,
                    working_hours,
                    request.duration_minutes,
                    now,
                    request_time_bound,
                    segments=segments,
                )
            )
            return (
                format_suggestions(
                    slots,
                    window,
                    working_hours,
                    request.duration_minutes,
                    state.timezone_name,
                    request.attendee_email,
                    request_time_bound,
                    request.availability_mode,
                    explicit_hours=bool(
                        exact_start is not None or (working_start and working_end)
                    ),
                    now=now,
                ),
                "meeting_suggestions_returned",
            )

        date_selection = _proposal_date_selection(request)
        if date_selection is None:
            raise RuntimeError("Briefing date was not resolved.")
        try:
            briefing_request = request_for_selection(
                date_selection,
                now,
                manager_zone,
                request.daily_start_time,
                request.daily_end_time,
                request.window_start_time,
                request.window_end_time,
            )
        except ValueError as error:
            return (
                f"I couldn't use that briefing window: {error} Briefings can "
                "cover at most 31 days. I did not read your calendar.",
                "briefing_date_invalid",
            )
        try:
            page = await workiq.calendar_view(
                identity.manager_id,
                briefing_request.start,
                briefing_request.end,
                manager_zone,
            )
        except WorkIQError as error:
            logger.warning(
                "Calendar briefing read failed: status=%s code=%s",
                error.status,
                error.code,
            )
            if self._calendar_access_denied(error):
                state.connection_checked_at = None
                state.connection_access_denied_at = now
                state.stage = OnboardingStage.NEEDS_CALENDAR_CONNECTION
                return (
                    "I can't access your primary calendar yet, so I did not "
                    "produce a briefing.\n\n" + sharing_guidance(state),
                    "calendar_access_revoked",
                )
            if error.status == 404:
                return (
                    "I couldn't retrieve your calendar, so I couldn't show "
                    "that briefing. Please retry your calendar question later.",
                    "calendar_briefing_route_unavailable",
                )
            if error.status == 429:
                return (
                    "The calendar service is temporarily rate limited, so I "
                    "couldn't show that briefing. Wait briefly and retry your "
                    "calendar question.",
                    "calendar_briefing_throttled",
                )
            if self._calendar_transient(error):
                return (
                    "I couldn't retrieve your calendar right now, so I couldn't "
                    "show that briefing. Retry your calendar question later.",
                    "calendar_briefing_unavailable",
                )
            return (
                self._calendar_unknown_guidance(
                    state,
                    unavailable_result="show the briefing",
                    retry_request="retry your original calendar question",
                ),
                "calendar_briefing_invalid",
            )
        except (
            asyncio.TimeoutError,
            httpx.HTTPError,
            WorkIQAuthorizationUnavailable,
        ):
            logger.warning("Calendar briefing transport was unavailable")
            return (
                "I couldn't retrieve your calendar right now, so I couldn't show "
                "that briefing. Retry your calendar question later.",
                "calendar_briefing_unavailable",
            )
        state.connection_checked_at = now
        state.connection_access_denied_at = None
        state.stage = OnboardingStage.READY_FOR_BRIEFING
        return (
            format_briefing(
                briefing_request,
                page,
                state.timezone_name,
                "Your",
            ),
            "calendar_briefing_returned",
        )

    async def on_message(self, context: TurnContext, turn_state: TurnState) -> None:
        coordinates = authenticated_personal_coordinates(context.activity)
        if coordinates is None:
            return
        ingress_at = self.clock()
        async with _lock_for(coordinates.conversation_lock_namespace):
            result: tuple[str, str, OnboardingState | None] | None = None
            try:
                async with self.workiq_client(context) as workiq:
                    result = await self._process_turn(
                        context,
                        turn_state,
                        coordinates,
                        workiq,
                        ingress_at,
                    )
            except WorkIQCleanupError as error:
                logger.warning(
                    "Calendar Work IQ cleanup failed after turn processing: class=%s",
                    str(error),
                )
                if result is None:
                    raise
            except WorkIQError as error:
                logger.warning(
                    "Calendar onboarding identity resolution failed: status=%s code=%s",
                    error.status,
                    error.code,
                )
                result = (_identity_unavailable_message(error), "identity_failed", None)
            except httpx.HTTPStatusError as error:
                status = error.response.status_code
                logger.warning(
                    "Calendar onboarding identity resolution returned status=%s",
                    status,
                )
                result = (
                    (
                        _identity_transient_message()
                        if status in {408, 429} or status >= 500
                        else _identity_unavailable_message()
                    ),
                    "identity_failed",
                    None,
                )
            except (asyncio.TimeoutError, httpx.RequestError):
                logger.warning(
                    "Calendar onboarding identity resolution transport was unavailable"
                )
                result = (_identity_transient_message(), "identity_failed", None)
            except WorkIQAuthorizationUnavailable:
                logger.warning(
                    "Calendar onboarding identity authorization was unavailable"
                )
                result = (_identity_unavailable_message(), "identity_failed", None)

            if result is None:
                raise RuntimeError("Calendar turn did not produce a result.")
            reply, outcome, state = result
            is_event_create_preview = (
                state is not None
                and state.event_create is not None
                and state.event_create.status
                is EventCreateStatus.AWAITING_CONFIRMATION
                and (
                    outcome == "event_create_confirmation_required"
                    or (
                        outcome == "activity_replayed"
                        and state.event_create.confirmation_activity_id
                        == coordinates.activity_id
                    )
                )
            )
            is_event_change_preview = (
                state is not None
                and state.event_change is not None
                and state.event_change.status
                is EventChangeStatus.AWAITING_CONFIRMATION
                and outcome in {
                    "event_change_confirmation_required",
                    "activity_replayed",
                }
            )
            delivered = await send_reply(
                context,
                reply,
                text_format=(
                    "xml"
                    if outcome == "calendar_briefing_returned"
                    or outcome in {
                        "meeting_find_results",
                        "meeting_pick_expired",
                        "meeting_pick_missing_search",
                        "meeting_pick_out_of_range",
                        "event_change_target_multiple",
                        "meeting_details_target_multiple",
                        "meeting_details_returned",
                    }
                    or is_event_create_preview
                    or is_event_change_preview
                    else None
                ),
            )
            if delivered and state is not None:
                if (
                    state.event_create is not None
                    and not state.event_create.displayed
                    and outcome == "event_create_confirmation_required"
                ):
                    delivered_at = _aware_utc_timestamp(self.clock())
                    if delivered_at is None:
                        logger.error(
                            "Calendar preview delivery clock was not timezone-aware"
                        )
                    else:
                        state.event_create.preview_delivered_at = delivered_at
                        state.event_create.displayed = True
                        state.event_create.delivery_verified = True
                        save_state(turn_state, coordinates, state)
                        await turn_state.conversation.save(context, force=True)
                if (
                    state.event_change is not None
                    and not state.event_change.displayed
                    and outcome == "event_change_confirmation_required"
                ):
                    delivered_at = _aware_utc_timestamp(self.clock())
                    if delivered_at is None:
                        logger.error(
                            "Calendar change preview delivery clock was not "
                            "timezone-aware"
                        )
                    else:
                        state.event_change.preview_delivered_at = delivered_at
                        state.event_change.displayed = True
                        state.event_change.delivery_verified = True
                        save_state(turn_state, coordinates, state)
                        await turn_state.conversation.save(context, force=True)
            elif (
                state is not None
                and outcome in {
                    "meeting_find_results",
                    "event_change_target_multiple",
                    "meeting_details_target_multiple",
                }
                and state.meeting_search is not None
            ):
                state.meeting_search = None
                save_state(turn_state, coordinates, state)
                await turn_state.conversation.save(context, force=True)

    async def _process_turn(
        self,
        context: TurnContext,
        turn_state: TurnState,
        coordinates: ActivityCoordinates,
        workiq: CalendarWorkIQ,
        ingress_at: datetime,
    ) -> tuple[str, str, OnboardingState | None]:
        incoming_text = context.activity.text or ""
        try:
            identity = await workiq.resolve_identity()
        except WorkIQError as error:
            logger.warning(
                "Calendar onboarding identity resolution failed: status=%s code=%s",
                error.status,
                error.code,
            )
            return _identity_unavailable_message(error), "identity_failed", None
        except httpx.HTTPStatusError as error:
            status = error.response.status_code
            logger.warning(
                "Calendar onboarding identity resolution returned status=%s",
                status,
            )
            return (
                (
                    _identity_transient_message()
                    if status in {408, 429} or status >= 500
                    else _identity_unavailable_message()
                ),
                "identity_failed",
                None,
            )
        except (asyncio.TimeoutError, httpx.RequestError):
            logger.warning(
                "Calendar onboarding identity resolution transport was unavailable"
            )
            return _identity_transient_message(), "identity_failed", None

        if identity.agent_user_id.casefold() != coordinates.agent_user_id.casefold():
            logger.warning("Rejected onboarding with mismatched agent-user identity")
            return (
                "This chat does not match the assistant identity assigned to "
                "this instance, so I did not access the calendar.",
                "identity_mismatch",
                None,
            )
        if identity.manager_id.casefold() != coordinates.sender_id.casefold():
            logger.warning("Rejected onboarding from a non-manager sender")
            return (
                "I can only set up this instance with its currently assigned manager.",
                "manager_mismatch",
                None,
            )

        await turn_state.conversation.load(context, force=True)
        now = self.clock()
        try:
            state = load_state(turn_state, coordinates)
        except ValueError:
            logger.error("Stored calendar onboarding state failed validation")
            return (
                "Calendar setup state is unavailable and was not changed.",
                "state_invalid",
                None,
            )
        if state is None:
            state = new_state(
                coordinates,
                manager_id=identity.manager_id,
                agent_mailbox=identity.agent_mailbox,
                now=now,
            )
        elif not state_matches(
            state,
            coordinates,
            manager_id=identity.manager_id,
            agent_mailbox=identity.agent_mailbox,
        ):
            logger.warning("Blocked onboarding after an identity assignment change")
            return (
                "The verified manager or agent identity changed. Calendar setup "
                "is suspended and was not transferred.",
                "identity_assignment_changed",
                None,
            )

        if coordinates.activity_id in state.processed_activity_ids:
            if (
                state.event_change is not None
                and state.event_change.confirmation_activity_id
                == coordinates.activity_id
            ):
                return (
                    _event_change_existing_message(state.event_change),
                    "activity_replayed",
                    state,
                )
            if (
                state.event_create is not None
                and state.event_create.confirmation_activity_id
                == coordinates.activity_id
            ):
                return (
                    _event_create_existing_message(state.event_create),
                    "activity_replayed",
                    state,
                )
            return (
                "I already processed that message.\n\n" + settings_summary(state),
                "activity_replayed",
                state,
            )

        expired_natural_preview = expire_pending_event_create(state, now)
        expired_change_preview = _expire_pending_event_change(state, now)
        if expired_natural_preview or expired_change_preview:
            save_state(turn_state, coordinates, state)
            await turn_state.conversation.save(context, force=True)
        if _is_change_approval(incoming_text) or _is_cancel_approval(incoming_text):
            pending = state.event_change
            barrier = _unresolved_write_barrier(state)
            approval_sent_at = _aware_utc_timestamp(context.activity.timestamp)
            approval_ingress_at = _aware_utc_timestamp(ingress_at)
            expected_action = (
                EventChangeAction.CANCEL
                if _is_cancel_approval(incoming_text)
                else None
            )
            if barrier is not None and barrier[0] == "create":
                reply, outcome = barrier[1], barrier[2]
            elif pending is None:
                reply = (
                    "That change preview has expired. Nothing was changed. Send "
                    "a new request for a fresh preview."
                    if expired_change_preview
                    else "There isn't a current meeting change preview to approve."
                )
                outcome = "event_change_approval_without_preview"
            elif pending.status in {
                EventChangeStatus.IN_PROGRESS,
                EventChangeStatus.AMBIGUOUS,
                EventChangeStatus.SUCCEEDED,
                EventChangeStatus.FAILED,
            }:
                reply = _event_change_existing_message(pending)
                outcome = "event_change_already_recorded"
            elif (
                expected_action is EventChangeAction.CANCEL
                and pending.action is not EventChangeAction.CANCEL
            ) or (
                expected_action is None
                and pending.action is EventChangeAction.CANCEL
            ):
                reply = (
                    "That approval phrase does not match the current preview. "
                    f"Reply with exactly **{_change_approval_phrase(state)}**."
                )
                outcome = "event_change_wrong_approval"
            elif (
                not pending.displayed
                or not pending.delivery_verified
                or pending.preview_delivered_at is None
            ):
                state.event_change = None
                reply = (
                    "The complete change preview was not delivered successfully, "
                    "so I did not change the meeting. Send the request again."
                )
                outcome = "event_change_preview_not_delivered"
            elif approval_sent_at is None or approval_ingress_at is None:
                reply = (
                    "I couldn't verify when that approval was sent, so I did not "
                    "change the meeting. The current preview is still waiting."
                )
                outcome = "event_change_approval_time_unverified"
            elif not (
                pending.preview_delivered_at.astimezone(timezone.utc)
                < approval_sent_at
                <= approval_ingress_at
            ):
                reply = (
                    "That approval was not sent after the current preview, so I "
                    "did not change the meeting. The current preview is still waiting."
                )
                outcome = "event_change_approval_before_preview"
            else:
                try:
                    current = await workiq.get_event(
                        state.manager_id,
                        pending.event_id,
                        ZoneInfo(state.timezone_name or pending.timezone_name),
                    )
                except WorkIQError as error:
                    if error.status == 404:
                        state.last_meeting = None
                        state.event_change = None
                        reply = (
                            "That meeting is no longer available. I did not retry "
                            "or change another meeting."
                        )
                        outcome = "event_change_target_not_found"
                    else:
                        reply = (
                            "I couldn't re-check that meeting, so I did not "
                            "change it. The current preview is still waiting."
                        )
                        outcome = "event_change_read_unavailable"
                else:
                    refusal = _event_is_changeable(current, now)
                    if refusal is not None:
                        if current.is_cancelled or current.event_type != "singleInstance":
                            if (
                                state.last_meeting is not None
                                and state.last_meeting.event_id == pending.event_id
                            ):
                                state.last_meeting = None
                        state.event_change = None
                        reply = refusal + " I did not change it."
                        outcome = "event_change_ineligible"
                    elif current.etag != pending.etag:
                        state.last_meeting = _remembered_meeting(current)
                        state.event_change = None
                        reply = (
                            "That meeting changed after the preview, so I did not "
                            "overwrite it. Send the change request again to review "
                            "the latest version."
                        )
                        outcome = "event_change_drifted"
                    else:
                        write_now = self.clock()
                        refusal = _event_is_changeable(current, write_now)
                        if refusal is not None:
                            if (
                                current.is_cancelled
                                or current.event_type != "singleInstance"
                            ):
                                if (
                                    state.last_meeting is not None
                                    and state.last_meeting.event_id
                                    == pending.event_id
                                ):
                                    state.last_meeting = None
                            state.event_change = None
                            reply = refusal + " I did not change it."
                            outcome = "event_change_ineligible"
                            remember_activity(state, coordinates.activity_id)
                            save_state(turn_state, coordinates, state)
                            await turn_state.conversation.save(context, force=True)
                            return reply, outcome, state
                        if (
                            write_now.astimezone(timezone.utc)
                            >= pending.expires_at.astimezone(timezone.utc)
                        ):
                            state.event_change = None
                            remember_activity(state, coordinates.activity_id)
                            save_state(turn_state, coordinates, state)
                            await turn_state.conversation.save(context, force=True)
                            return (
                                "That change preview expired while I was "
                                "re-checking the meeting. I did not change it.",
                                "event_change_preview_expired",
                                state,
                            )
                        if (
                            pending.action is EventChangeAction.MOVE
                            and pending.new_start is not None
                            and pending.new_start.astimezone(timezone.utc)
                            <= write_now.astimezone(timezone.utc)
                        ):
                            state.event_change = None
                            remember_activity(state, coordinates.activity_id)
                            save_state(turn_state, coordinates, state)
                            await turn_state.conversation.save(context, force=True)
                            return (
                                "That proposed time has already arrived or "
                                "passed. I did not change the meeting.",
                                "event_change_time_in_past",
                                state,
                            )
                        pending.status = EventChangeStatus.IN_PROGRESS
                        pending.confirmation_activity_id = coordinates.activity_id
                        remember_activity(state, coordinates.activity_id)
                        save_state(turn_state, coordinates, state)
                        await turn_state.conversation.save(context, force=True)
                        try:
                            if pending.action in {
                                EventChangeAction.ADD_ATTENDEE,
                                EventChangeAction.REMOVE_ATTENDEE,
                            }:
                                if pending.attendee_email is None:
                                    raise RuntimeError(
                                        "Stored attendee preview is missing its email."
                                    )
                                attendees = [
                                    attendee.payload()
                                    for attendee in current.attendees
                                    if (
                                        pending.action
                                        is not EventChangeAction.REMOVE_ATTENDEE
                                        or attendee.address.casefold()
                                        != pending.attendee_email.casefold()
                                    )
                                ]
                                if (
                                    pending.action
                                    is EventChangeAction.ADD_ATTENDEE
                                ):
                                    attendees.append(
                                        {
                                            "emailAddress": {
                                                "address": pending.attendee_email
                                            },
                                            "type": "required",
                                        }
                                    )
                                await workiq.update_event(
                                    state.manager_id,
                                    pending.event_id,
                                    etag=pending.etag,
                                    payload={"attendees": attendees},
                                )
                            elif pending.action is EventChangeAction.MOVE:
                                if pending.new_start is None or pending.new_end is None:
                                    raise RuntimeError(
                                        "Stored move preview is missing its interval."
                                    )
                                await workiq.update_event(
                                    state.manager_id,
                                    pending.event_id,
                                    etag=pending.etag,
                                    payload={
                                        "start": {
                                            "dateTime": pending.new_start.astimezone(
                                                timezone.utc
                                            ).replace(tzinfo=None).isoformat(),
                                            "timeZone": "UTC",
                                        },
                                        "end": {
                                            "dateTime": pending.new_end.astimezone(
                                                timezone.utc
                                            ).replace(tzinfo=None).isoformat(),
                                            "timeZone": "UTC",
                                        },
                                    },
                                )
                            else:
                                await workiq.cancel_event(
                                    state.manager_id,
                                    pending.event_id,
                                    etag=pending.etag,
                                )
                        except WorkIQError as error:
                            if error.status == 412:
                                pending.status = EventChangeStatus.FAILED
                                state.event_change = None
                                reply = (
                                    "That meeting changed during approval, so I "
                                    "did not overwrite it. Send the request again "
                                    "for a fresh preview."
                                )
                                outcome = "event_change_conflict"
                            elif (
                                400 <= error.status < 500
                                and error.status not in {408, 429}
                            ):
                                pending.status = EventChangeStatus.FAILED
                                reply = (
                                    "The calendar rejected that meeting change, "
                                    "so it was not completed."
                                )
                                outcome = "event_change_failed"
                            else:
                                pending.status = EventChangeStatus.AMBIGUOUS
                                reply = (
                                    "I couldn't confirm whether that meeting "
                                    "change completed. I won't retry it. Check "
                                    "the meeting before making another change."
                                )
                                outcome = "event_change_ambiguous"
                        except (asyncio.TimeoutError, httpx.HTTPError):
                            pending.status = EventChangeStatus.AMBIGUOUS
                            reply = (
                                "I couldn't confirm whether that meeting change "
                                "completed. I won't retry it. Check the meeting "
                                "before making another change."
                            )
                            outcome = "event_change_ambiguous"
                        else:
                            pending.status = EventChangeStatus.SUCCEEDED
                            if pending.action is EventChangeAction.CANCEL:
                                if (
                                    state.last_meeting is not None
                                    and state.last_meeting.event_id
                                    == pending.event_id
                                ):
                                    state.last_meeting = None
                                reply = (
                                    f"Cancellation requested for "
                                    f"**{_escape_markdown_text(pending.subject)}**. "
                                    "Delivery to attendees was not verified."
                                )
                                outcome = "event_cancel_requested"
                            else:
                                state.last_meeting = _remembered_changed_meeting(
                                    pending
                                )
                                reply = (
                                    f"Update requested for "
                                    f"**{_escape_markdown_text(pending.subject)}**. "
                                    "Delivery to attendees was not verified."
                                )
                                outcome = "event_change_requested"

            if (
                pending is None
                or pending.status is not EventChangeStatus.IN_PROGRESS
            ):
                remember_activity(state, coordinates.activity_id)
            save_state(turn_state, coordinates, state)
            await turn_state.conversation.save(context, force=True)
            return reply, outcome, state
        if _is_meeting_approval(incoming_text):
            pending = state.event_create
            barrier = _unresolved_write_barrier(state)
            approval_sent_at = _aware_utc_timestamp(context.activity.timestamp)
            approval_ingress_at = _aware_utc_timestamp(ingress_at)
            if barrier is not None and barrier[0] == "change":
                reply, outcome = barrier[1], barrier[2]
            elif pending is None:
                reply = (
                    "That preview has expired. Nothing was sent. Please send a "
                    "new complete meeting request for a fresh preview."
                    if expired_natural_preview
                    else "There isn't a current meeting preview to approve. "
                    "Please send a new complete meeting request."
                )
                outcome = "event_create_no_active_preview"
            elif pending.status is not EventCreateStatus.AWAITING_CONFIRMATION:
                reply = _event_create_existing_message(pending)
                outcome = "event_create_not_approvable"
            elif not pending.displayed or not pending.delivery_verified:
                reply = (
                    "The complete meeting preview was not delivered successfully, "
                    "so I did not create it. Send the complete request again."
                )
                outcome = "event_create_preview_not_delivered"
            elif pending.preview_delivered_at is None:
                state.event_create = None
                reply = (
                    "That meeting preview does not have verifiable delivery timing, "
                    "so I did not create it. Send a new complete meeting request for "
                    "a fresh preview."
                )
                outcome = "event_create_preview_delivery_unverified"
            elif approval_sent_at is None or approval_ingress_at is None:
                reply = (
                    "I couldn't verify when that approval was sent, so I did not "
                    "create the meeting. The current preview is still waiting; "
                    f'reply exactly **"{MEETING_CREATE_APPROVAL}"** again.'
                )
                outcome = "event_create_approval_time_unverified"
            elif not (
                pending.preview_delivered_at.astimezone(timezone.utc)
                < approval_sent_at
                <= approval_ingress_at
            ):
                reply = (
                    "I couldn't verify that this approval followed the current "
                    "meeting preview, so I did not create the meeting. The current "
                    "preview is still waiting; reply exactly "
                    f'**"{MEETING_CREATE_APPROVAL}"** again.'
                )
                outcome = "event_create_approval_not_fresh"
            elif state.timezone_name is None:
                reply = stage_guidance(state) + " No meeting has been scheduled."
                outcome = "event_create_timezone_required"
            elif pending.start.astimezone(timezone.utc) <= self.clock().astimezone(
                timezone.utc
            ):
                state.event_create = None
                reply = (
                    "That meeting's start time has already arrived or passed, so I "
                    "did not create it. Send a new complete meeting request for a "
                    "future time."
                )
                outcome = "event_create_preview_start_expired"
            else:
                pending.status = EventCreateStatus.IN_PROGRESS
                pending.confirmation_activity_id = coordinates.activity_id
                remember_activity(state, coordinates.activity_id)
                save_state(turn_state, coordinates, state)
                await turn_state.conversation.save(context, force=True)
                create_access_denied = False
                try:
                    receipt = await workiq.create_event(
                        state.manager_id,
                        subject=pending.subject,
                        start=pending.start,
                        end=pending.end,
                        timezone_name=pending.timezone_name,
                        transaction_id=pending.transaction_id,
                        description=pending.description,
                        location=pending.location,
                        required_attendee_emails=pending.required_attendee_emails,
                        teams_meeting=pending.teams_meeting,
                        recurrence_weekdays=(
                            pending.recurrence_weekdays
                            if pending.recurrence is EventRecurrence.WEEKLY
                            else None
                        ),
                        recurrence_end_date=pending.recurrence_end_date,
                    )
                except WorkIQError as error:
                    logger.warning(
                        "Calendar event create failed: status=%s class=%s",
                        error.status,
                        error.exception_class.value,
                    )
                    create_access_denied = self._calendar_access_denied(error)
                    pending.status = (
                        EventCreateStatus.FAILED
                        if error.status in {400, 401, 403, 404}
                        else EventCreateStatus.AMBIGUOUS
                    )
                except (asyncio.TimeoutError, httpx.HTTPError):
                    logger.warning(
                        "Calendar event create transport outcome was unknown"
                    )
                    pending.status = EventCreateStatus.AMBIGUOUS
                else:
                    pending.status = EventCreateStatus.CREATED
                    pending.event_id = receipt.event_id
                    if pending.recurrence is EventRecurrence.NONE:
                        state.last_meeting = RememberedMeeting(
                            event_id=receipt.event_id,
                            subject=pending.subject,
                            start=pending.start,
                            end=pending.end,
                            timezone_name=pending.timezone_name,
                            required_attendee_emails=list(
                                pending.required_attendee_emails
                            ),
                        )
                    else:
                        state.last_meeting = None
                    if not (
                        state.event_change is not None
                        and state.event_change.status
                        in {
                            EventChangeStatus.IN_PROGRESS,
                            EventChangeStatus.AMBIGUOUS,
                        }
                    ):
                        state.event_change = None
                if pending.status is EventCreateStatus.CREATED:
                    reply = self._event_create_success_message(pending, receipt)
                    outcome = "event_create_succeeded"
                elif pending.status is EventCreateStatus.FAILED:
                    if create_access_denied:
                        reply = (
                            "I couldn't create the approved meeting because "
                            "calendar write access was not available. Verify "
                            "that the primary calendar is shared with the hired "
                            "agent-user using **Can edit**, subject to tenant "
                            "policy. The request is closed and wasn't retried; "
                            "a new attempt requires a new preview and approval."
                        )
                    else:
                        reply = (
                            "I couldn't create the approved meeting. The request "
                            "is closed and wasn't retried. A new attempt requires "
                            "a new preview and approval."
                        )
                    outcome = "event_create_failed"
                else:
                    reply = (
                        "I couldn't confirm whether the approved meeting was "
                        "created. I won't retry it. Check your calendar for the "
                        "exact title and time before taking any further action."
                    )
                    outcome = "event_create_ambiguous"
                try:
                    save_state(turn_state, coordinates, state)
                    await turn_state.conversation.save(context, force=True)
                except Exception as error:
                    logger.error(
                        "Calendar event outcome persistence failed (%s)",
                        type(error).__name__,
                    )
                    return (
                        "The create request completed, but I couldn't save its "
                        "final status. I won't retry it. Check your calendar for "
                        "the exact title and time before taking any further action.",
                        "event_create_outcome_persistence_failed",
                        None,
                    )
                return reply, outcome, state

            remember_activity(state, coordinates.activity_id)
            save_state(turn_state, coordinates, state)
            await turn_state.conversation.save(context, force=True)
            return reply, outcome, state

        manager_zone = (
            ZoneInfo(state.timezone_name) if state.timezone_name is not None else None
        )
        try:
            request = await self.interpreter.interpret(
                incoming_text,
                stage=state.stage,
                agent_mailbox=state.agent_mailbox,
                calendar_access_status=calendar_access_status(state),
                active_meeting_preview=_has_active_meeting_preview(state),
                pending_meeting_preview=_pending_meeting_preview_context(state),
                active_change_preview=_change_preview_active(state),
                approval_phrase=_change_approval_phrase(state),
                current_local_date=(
                    now.astimezone(manager_zone).date()
                    if manager_zone is not None
                    else None
                ),
                timezone_name=state.timezone_name,
            )
        except InterpretationError as error:
            logger.warning(
                "Calendar onboarding interpretation was rejected: reason=%s",
                error.reason,
            )
            if (
                state.event_change is not None
                and state.event_change.status
                is EventChangeStatus.AWAITING_CONFIRMATION
            ):
                state.event_change = None
            pending_create = state.event_create
            reply = (
                _pending_preview_edit_fallback(pending_create)
                if (
                    error.reason == "calendar_write_preview_edit_rejected"
                    and pending_create is not None
                    and _has_active_meeting_preview(state)
                )
                else _interpretation_failure_message(error.reason)
            )
            outcome = "interpretation_rejected"
        except InterpretationUnavailable as error:
            diagnostic = error.diagnostic
            logger.warning(
                "Calendar onboarding interpretation was unavailable: "
                "category=%s stage=%s exception=%s status=%s "
                "correlation=%s causes=%s validation=%s",
                error.category.value,
                diagnostic.stage.value if diagnostic else "unknown",
                diagnostic.exception_type if diagnostic else "unknown",
                diagnostic.status_code if diagnostic else None,
                diagnostic.correlation_id if diagnostic else None,
                diagnostic.cause_types if diagnostic else (),
                diagnostic.validation_errors if diagnostic else (),
            )
            if (
                error.category is InterpretationFailureCategory.INVALID_RESULT
                and state.event_change is not None
                and state.event_change.status
                is EventChangeStatus.AWAITING_CONFIRMATION
            ):
                state.event_change = None
            reply = _interpretation_unavailable_message(error.category)
            outcome = f"interpretation_{error.category.value}"
        else:
            if isinstance(request, CalendarWriteProposal):
                reply, outcome = await self._handle_event_create_request(
                    workiq,
                    state,
                    request,
                    coordinates,
                    identity,
                    now,
                )
            elif isinstance(request, CalendarModifyProposal):
                reply, outcome = await self._handle_event_change_request(
                    workiq,
                    state,
                    request,
                    now,
                )
            elif isinstance(request, CalendarDetailsProposal):
                reply, outcome = await self._handle_meeting_details(
                    workiq,
                    state,
                    request,
                    now,
                )
            elif isinstance(request, CalendarFindProposal):
                reply, outcome = await self._handle_meeting_search(
                    workiq,
                    state,
                    request,
                    now,
                )
            elif isinstance(request, CalendarPickProposal):
                reply, outcome = await self._handle_meeting_pick(
                    workiq,
                    state,
                    request,
                    now,
                )
            elif isinstance(
                request,
                (ConnectionCheckProposal, BriefingProposal, SuggestTimesProposal),
            ):
                reply, outcome = await self._handle_calendar_request(
                    workiq,
                    state,
                    request,
                    identity,
                    now,
                )
            elif isinstance(request, ElseProposal):
                reply, outcome = request.answer, "else"
            else:
                raise TypeError("Unsupported admitted Calendar proposal.")

        remember_activity(state, coordinates.activity_id)
        save_state(turn_state, coordinates, state)
        await turn_state.conversation.save(context, force=True)
        return reply, outcome, state


async def on_error(context: TurnContext, error: Exception) -> None:
    logger.error("Calendar onboarding turn failed (%s)", type(error).__name__)
    await send_reply(
        context,
        "Something went wrong. If you approved a meeting, check your calendar "
        "before trying again. Otherwise, please retry your request.",
    )


async def ignore(_context: TurnContext, _state: TurnState) -> None:
    logger.debug("Ignoring an unsupported or unauthenticated activity")


def register_handlers(
    agent: AgentApplication[TurnState], handlers: CalendarHandlers
) -> None:
    agent.error(on_error)
    agent.add_route(
        is_authenticated_personal_message,
        handlers.on_message,
        auth_handlers=["AGENTIC"],
    )
    agent.add_route(lambda _context: True, ignore, rank=RouteRank.LAST)


def build_app():
    from azure.ai.agentserver.activity import ActivityAgentServerHost
    from azure.ai.agentserver.core import configure_observability

    settings = Settings.from_env()
    host = ActivityAgentServerHost(
        digital_worker=True,
        configure_observability=partial(
            configure_observability,
            instrumentation_options={"openai_agents": {"enabled": False}},
        ),
    )
    register_handlers(
        host.agent_app,
        CalendarHandlers(host.agent_app, settings),
    )
    return host


def main() -> None:
    logger.info("Starting Calendar Assistant Autopilot")
    build_app().run()
