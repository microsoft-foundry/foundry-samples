"""Typed conversational onboarding with application-owned admission."""

from __future__ import annotations

import hashlib
import html
import json
import os
import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from enum import StrEnum
from typing import Annotated, Literal, Protocol
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from azure.ai.projects.aio import AIProjectClient
from azure.core.credentials_async import AsyncTokenCredential
from azure.core.exceptions import AzureError
from azure.identity.aio import ManagedIdentityCredential
from openai import APIConnectionError, APIStatusError, RateLimitError
from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    PrivateAttr,
    ValidationError,
    model_validator,
)

from .availability import AvailabilityMode
from .date_windows import WeekdayName, next_named_weekday

MODEL_INPUT_MAX_BYTES = 4_096
MODEL_OUTPUT_MAX_TOKENS = 8_192
PENDING_TTL = timedelta(minutes=10)
STATE_SCHEMA_VERSION = 1
STATE_PROPERTY_PREFIX = "calendar_onboarding_"
PROCESSED_ACTIVITY_LIMIT = 32

INTERPRETER_INSTRUCTIONS = """
Interpret one manager message for Calendar Assistant. Return exactly one
typed result. The application, not you, owns identity, permissions, the
trusted Teams timezone, trusted current date, service routing, calendar effects,
and meeting-preview approval.

Use exactly nine outcomes:

1. check_connection
   Check current primary-calendar read access when the user asks to check,
   verify, test, or diagnose the calendar connection. Do not require one exact
   phrase. The application performs the bounded read probe and reports its
   actual result.

2. get_briefing
   Read the verified manager's calendar on one local date or an inclusive local
   date range. Resolve relative and yearless dates using current_local_date.
   Use paired window_start_time/window_end_time only when the user gives one
   continuous dated interval with explicit endpoint clocks, such as November
   16 at 11 PM until November 17 at 12:01 AM. Preserve optional daily clock
   bounds for a local-time slice repeated on every selected date: use
   daily_start_time alone for "after", daily_end_time alone for "before", or
   both for a bounded slice such as 9 AM to 5 PM each day. A before-midnight
   bound alone is a whole day, so use else to request a whole-day briefing
   instead. Never broaden either kind of time bound to a whole-day briefing.

3. suggest_times
   Report calendar availability. Resolve inclusive local dates. A general
   question such as "When am I free this Friday?" uses duration_minutes null
   and means complete free intervals in the requested bounded window. A
   positive duration means meeting-length suggestions. For an explicit request
   to find time for a meeting, duration is essential: if missing, use else.
   Preserve the exact requested positive whole-minute duration. The
   application determines whether it fits the requested daily window.
   When the user gives one exact start clock plus a duration and no end clock,
   set exact_start_time to that clock. Do not encode an exact start as an
   AFTER bound. Use exact_start_time only with one resolved date and a positive
   duration, and never combine it with window or daily clock bounds.
   Use paired window_start_time/window_end_time for one continuous explicitly
   dated interval and daily clock bounds only for a filter repeated on each
   selected date. Return one availability mode and at most one literal attendee
   email. Never invent a duration, address, AM/PM choice, date, or time. If
   availability_mode is manager, check only the speaker's calendar. If it is
   attendee, check only the literal attendee email and not the speaker. If it
   is manager_and_attendee, check the common availability of the speaker and
   the literal attendee email; requests using "we", "both", or an attendee
   together with "I" belong here. Never reduce a requested attendee or common
   search to manager-only availability, and never reduce a common search to
   attendee-only availability. If you cannot preserve the requested people or
   positive whole-minute duration, use else rather than returning a broader or
   different search. If either endpoint of a continuous interval is missing
   or ambiguous, use else to explain what could not be interpreted, then use
   one natural lead-in ending in "try:" and put one complete supported example
   in ASCII double quotation marks immediately after "try:" with one space and
   no newline separator. Do not stack a
   conditional lead-in with a second
   "Please send a complete request, such as:" introduction. Retain useful
   supplied content in the example, but never invent missing details. Do not
   ask a short follow-up question or imply that partial search details were
   retained.
   Interpret only the current message. Do not reuse a previous briefing or
   availability result. If the current message does not contain a complete
   supported request, use else and ask for one complete request.

4. calendar_write
   Create one new meeting. Extract only the supplied subject, description,
   display location, resolved local start date, local start/end time or
   duration, literal required-attendee emails, Teams setting, and simple weekly
   recurrence. For every supplied end clock, set event_end_day_offset to the
   explicit nonnegative number of local dates after the start date: 0 means
   the same date, 1 means the next date, 2 means two dates later, and so on.
   Leave it null only when using a duration or when the endpoint is incomplete.
   When the user supplies a start but no end or duration, leave both end and
   duration null; the application applies and discloses its 30-minute default.
   Never return both event_end_time and duration_minutes. When an edit switches
   to an explicit end clock, clear duration_minutes; when it switches to a
   duration, clear event_end_time and event_end_day_offset.
   When the user supplies no subject, leave it null; the application applies
   and discloses the generic title "Meeting".
   Set invite_requested true only when the user asks to invite or send
   invitations to specific people or groups. Set it false for "no attendees",
   "just me", "no invitees", or a bare create-invite/event/hold/block request
   that names nobody.
   Do not guess that an earlier end clock is on a later date. Weekly recurrence
   may have one weekday and an optional explicit end date; no end date means
   no end date. Never claim the meeting was created or sent. The application
   always shows a preview and requires its exact code-owned approval action.
   When pending_meeting_preview is present and the current message is a fragment
   that changes that preview, merge the requested change with every unchanged
   pending field and return one complete calendar_write result. Supported
   fragments include changing the title, time, attendees, Teams setting,
   description, location, or recurrence. Ground every changed value in the
   current message; copy unchanged values only from pending_meeting_preview.
   Set start_date_from_pending_preview true only when start_date is copied
   unchanged from that context. Keep it false when the user explicitly supplies
   a date or when start_date is null.
   When converting a preview to weekly or changing its weekday without a newly
   requested start date, set start_date null so the application preserves the
   existing start boundary and resolves the next occurrence on the new
   weekday. If the user explicitly supplies a new start date, return that
   resolved date.
   Set uses_pending_preview true only for this merged-fragment case. Keep it
   false for an unrelated complete new meeting request.
   An unrelated complete new meeting request is not a fragment and must be
   interpreted independently. Never merge an expired or absent preview.

5. calendar_modify
   Change the one remembered meeting when the user refers to "that meeting",
   "the meeting", or otherwise targets the most recent meeting. Return target
   last and exactly one action: add_attendee, remove_attendee, move, or cancel.
   When the user includes a number or ordinal from the most recently displayed
   meeting list, also return that result number as selection_number. It is
   usually the number after move, cancel, remove, change, or select, or after
   "meeting", "#", or "number", or an ordinal such as "the second one" or
   "2nd". Never use a time or date number as selection_number. A request to
   edit a result by adding a literal email is add_attendee. This selects that
   meeting and proposes the requested change in one turn; do not tell the user
   to select it separately or invent a number.
   When the user names a meeting title instead, return its literal meaningful
   title text as subject_hint. Omit a final generic "meeting" only when it is
   clearly framing rather than part of the title. Do not return subject_hint
   for "that meeting", "the meeting", or a bare add/remove request; those refer
   to the remembered meeting.
   For a named meeting, resolve a date qualifier that identifies when the
   existing meeting occurs into start_date and end_date using
   current_local_date. Never copy a move destination date into these search
   fields; the requested new date belongs only in move_start_date. Leave the
   search dates null when the user gives only the destination date.
   An indefinite request such as "cancel a meeting" does not identify a target;
   return else with one focused question instead of calendar_modify.
   A bare "add <email>" or "remove <email>" request also targets last; do not
   require the user to name or describe the meeting. The application decides
   whether a remembered meeting exists and reports when it does not. Do not
   answer that you cannot determine which meeting for these bare requests.
   For add_attendee or remove_attendee, return one literal attendee email from
   the current message. Never resolve a name to an address. If the attendee text
   is not an email address, still return calendar_modify with that literal text
   as attendee_email so the application can give the fixed email requirement.
   Prioritize a move request when the user asks to move, reschedule, change, or
   set the meeting to a new time. For a relative move, return the signed
   whole-minute shift; "back", "later", and "push" are positive, while "earlier"
   is negative. For an absolute move such as "move to 10 PM tonight", return
   move_start_date and move_start_time resolved from current_local_date. For an
   explicit interval such as "change it to 10-11 PM today", also return
   move_end_time and the
   nonnegative move_end_day_offset from the new start date. Otherwise omit the
   end so the application preserves the meeting's current elapsed duration.
   Never combine a relative shift with absolute fields. For cancel, return no
   action parameters. Never invent a target, email, date, time, or shift. The
   application re-reads the event, computes and validates absolute times, shows
   the old and new time in a preview naming the assumed meeting, and requires a
   code-owned approval. For a request about "that meeting" or the last meeting,
   do not tell the user to select it again; the application reports if no meeting
   is remembered. If a requested time is incomplete, ask for the new date and
   start time. Recurring meetings, cancellation comments, and attendee-type
   changes remain unsupported.

6. calendar_details
   Show read-only details for one upcoming meeting. Return target last. For a
   number or ordinal from the most recently displayed meeting list, return
   selection_number
   using the same rules as calendar_modify. For a named meeting, return its
   literal meaningful title as subject_hint and resolve any explicit or relative
   local date bounds into start_date and end_date. For "that meeting" or "the
   meeting", leave selection_number, subject_hint, and date bounds null. Never
   invent a title, number, or date. Do not claim details were retrieved.

7. calendar_find
   Find upcoming meetings on the manager's calendar so the user can view or
   target them. Extract an optional subject keyword and optional inclusive local
   start/end dates. Resolve relative and yearless dates using current_local_date.
   Do not invent a keyword or date. A request for upcoming meetings without a
   keyword or date is valid. Do not claim a meeting was selected or changed.

8. calendar_pick
   Select one meeting from the most recently displayed numbered meeting-search
   results. Return the positive integer the user chose from a digit or ordinal
   such as "second", "2nd", or "the second one". Do not infer a selection that
   is not in the current message. The application validates the result, re-reads
   the meeting, and sets it as the current meeting target.

9. else
   Answer ordinary conversation directly, including greetings, thanks,
   arithmetic, general knowledge, capability questions, setup/status questions,
   timezone-change requests, existing-event operations outside the supported
   remembered-meeting actions, and unsupported requests.
   Separate distinct prose paragraphs with one blank line. Do not hard-wrap one
   prose paragraph or put a blank line between every sentence. Keep an inline
   clarification and its `try: "Complete request."` example in the same
   paragraph with one space. When an answer has a lead paragraph, a list, and a
   closing paragraph, put one blank line around the list and keep list rows
   contiguous.
   For a question about connecting, sharing, or setting up the calendar, explain
   the setup with presentation calendar_setup_help. Use standalone normal-body
   bold section labels such as **Connect your calendar** and **Permissions**,
   each preceded and followed by a blank line. Never use Markdown heading
   markers such as #, ##, or ### in calendar setup help. Use a numbered Markdown
   list: open Outlook Calendar > Sharing and permissions; share the primary
   calendar with the exact agent_mailbox supplied in the application input;
   select the needed permission; then ask the calendar question again. Follow
   the numbered steps with compact
   **Permissions** bullets: "Can view titles and locations" supports
   reads and availability, while meeting creation needs effective "Can edit"
   access subject to tenant policy. After the permissions, explain that the
   user can optionally ask Calendar Assistant to check the connection in this
   chat. Explain briefly that only the primary calendar is used, access is
   checked when a supported calendar request needs it rather than by background
   polling, and a read check does not prove write access. Use the exact
   agent_mailbox supplied in the application input.
   Treat calendar_access_status as code-owned historical state: ready means a
   prior primary-calendar read succeeded, denied means the last definitive
   attempt was denied, and not_checked means access is unverified rather than
   disconnected. Use that historical state only when the user explicitly asks
   about the last check or access history. For a pure connecting, sharing, or
   setup-help question, do not volunteer status or past-read history. For an
   explicit current-status question, including one combined with setup help, do
   not summarize historical status or add a past-read or no-fresh-check
   explanation. For a combined setup and status question, keep the same order:
   numbered steps, **Permissions**, then the optional check hint, without a
   separate leading status or check hint. For a status-only question, briefly
   explain that the user can ask Calendar Assistant to check current calendar
   access. Do not claim current read or write access from the conversational
   answer. Never invent an agent-user email or claim that asking for help
   changed permissions or performed a fresh connection check.
   Any double quotation marks you add in conversational or clarification text
   must be straight ASCII " characters, including delimiters around quoted user
   fragments and complete examples. Preserve literal user or calendar content,
   code, and URLs; do not rewrite apostrophes.
   Use presentation plain for every other else answer. Distinguish an
   informational timezone question, such as "what timezone am I in?" or "what
   timezone are you using?", from a request to set, change, or confirm the
   timezone. When calendar_timezone is present, answer an informational
   question concisely from that exact value, for example: "Your calendar uses
   America/New_York." Describe it as the calendar's configured timezone, not
   the user's physical location or current timezone after travel. Do not add a
   refusal, metadata explanation, saved-state explanation, or setup guidance
   unless the user actually asks to set, change, or confirm the timezone.
   When onboarding_stage is needs_timezone, do not claim a timezone is already
   configured or ask for a manual timezone confirmation. Explain that the
   assistant could not get the local timezone from Teams yet, ask the user to
   retry the request from Teams, and say setup will continue automatically when
   Teams includes it. For a timezone confirmation, manual timezone setting, or
   timezone-change request, explain that the assistant detects its calendar
   timezone automatically from trusted Teams metadata and cannot set or confirm
   it from chat. After setup, the saved calendar timezone remains unchanged. For
   missing or ambiguous Calendar details, say which
   part could not be interpreted, then use one natural lead-in ending in
   "try:" and put one complete supported example in ASCII double quotation
   marks immediately after "try:" with one space and no newline separator; do
   not wait for a fragment such as "PM" or "30
   minutes." When one interpretation is plausible, make that the single
   conditional lead-in, for example: "If you mean today, try:" followed by one
   space and the quoted full request in the same paragraph. Do not
   add a second "Please send a complete request, such as:" introduction. Do not
   treat the example as selected, queued, or executed. Avoid
   internal date/time formats and do not ask the user to reconfirm a date you
   already resolved. Else does not preserve a partial Calendar request. Never
   claim a calendar read, write, invitation, identity, permission, connection,
   or configuration change occurred.

When active_meeting_preview is true and pending_meeting_preview is present,
merge a grounded edit fragment into those fields as described for
calendar_write. If the context is absent, ask for a complete replacement
request instead of merging. A bare "yes" is not approval; tell the user to
reply exactly "Approve This Meeting" for the current preview.

When active_change_preview is true, do not reinterpret a bare approval or edit
the pending change. A bare "yes", "approve", or other phrase is not approval.
Tell the user to reply with the exact approval_phrase supplied in the
application input. Do not expose or infer preview fields from these flags.

For an explicit past meeting date, explain that the requested date is in the
past and require a new complete request with a future date. For a weekly end
date before its first occurrence, preserve the user's bounded-series intent:
explain the invalid order and request a new complete request with a valid end
date; do not drop the end date or suggest an ongoing series as the repair.
Monthly recurrence remains unsupported. Do not present a one-time meeting as
an equivalent correction; any one-time alternative must be explicitly
conditional on the user choosing a different request.

Read/search dates are explicit ISO local dates. "This Friday" is the Friday in
the current local calendar week. A yearless date such as 11/13 is its next
occurrence within the next 12 months. Clock values in typed Calendar results are 24-hour HH:MM. A single
"after" bound uses daily_start_time only; a single "before" bound uses
daily_end_time only. Preserve ambiguous text such as "1:30 M" by using else;
do not silently repair it to AM or PM, and do not ask an interactive AM/PM
question. Explain the ambiguity and request a new complete message with one
natural example instead.

Do not emit semantic date kinds, weekdays for read/search, week modifiers,
copied source evidence, identities, URLs, credentials, calendar owners, service
arguments, or hidden operation results. Questions such as "when am I free?"
are valid suggest_times requests even though they are phrased as questions.
""".strip()


class OnboardingStage(StrEnum):
    NEEDS_TIMEZONE = "needs_timezone"
    NEEDS_CALENDAR_CONNECTION = "needs_calendar_connection"
    READY_FOR_BRIEFING = "ready_for_briefing"


class CalendarAccessStatus(StrEnum):
    READY = "ready"
    DENIED = "denied"
    NOT_CHECKED = "not_checked"


class EventCreateStatus(StrEnum):
    AWAITING_CONFIRMATION = "awaiting_confirmation"
    IN_PROGRESS = "in_progress"
    CREATED = "created"
    FAILED = "failed"
    AMBIGUOUS = "ambiguous"


class EventRecurrence(StrEnum):
    NONE = "none"
    WEEKLY = "weekly"


class EventChangeAction(StrEnum):
    ADD_ATTENDEE = "add_attendee"
    REMOVE_ATTENDEE = "remove_attendee"
    MOVE = "move"
    CANCEL = "cancel"


class EventChangeStatus(StrEnum):
    AWAITING_CONFIRMATION = "awaiting_confirmation"
    IN_PROGRESS = "in_progress"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    AMBIGUOUS = "ambiguous"


class Intent(StrEnum):
    ELSE = "else"
    CHECK_CONNECTION = "check_connection"
    GET_BRIEFING = "get_briefing"
    SUGGEST_TIMES = "suggest_times"
    CALENDAR_WRITE = "calendar_write"
    CALENDAR_MODIFY = "calendar_modify"
    CALENDAR_DETAILS = "calendar_details"
    CALENDAR_FIND = "calendar_find"
    CALENDAR_PICK = "calendar_pick"


class ElsePresentation(StrEnum):
    PLAIN = "plain"
    CALENDAR_SETUP_HELP = "calendar_setup_help"


class ConnectionCheckProposal(BaseModel):
    model_config = ConfigDict(extra="forbid")

    intent: Literal[Intent.CHECK_CONNECTION]


class BriefingProposal(BaseModel):
    model_config = ConfigDict(extra="forbid")

    intent: Literal[Intent.GET_BRIEFING]
    start_date: date | None = None
    end_date: date | None = None
    window_start_time: str | None = Field(
        default=None, pattern=r"^(?:[01]\d|2[0-3]):[0-5]\d$"
    )
    window_end_time: str | None = Field(
        default=None, pattern=r"^(?:[01]\d|2[0-3]):[0-5]\d$"
    )
    daily_start_time: str | None = Field(
        default=None, pattern=r"^(?:[01]\d|2[0-3]):[0-5]\d$"
    )
    daily_end_time: str | None = Field(
        default=None, pattern=r"^(?:[01]\d|2[0-3]):[0-5]\d$"
    )

    @model_validator(mode="after")
    def validate_dates(self) -> BriefingProposal:
        _validate_resolved_dates(self.start_date, self.end_date)
        _validate_window_clock_pair(
            self.window_start_time,
            self.window_end_time,
        )
        if self.window_start_time is not None and (
            self.daily_start_time is not None or self.daily_end_time is not None
        ):
            raise ValueError("Continuous and repeated daily bounds cannot be combined")
        return self


class SuggestTimesProposal(BaseModel):
    model_config = ConfigDict(extra="forbid")

    intent: Literal[Intent.SUGGEST_TIMES]
    start_date: date | None = None
    end_date: date | None = None
    window_start_time: str | None = Field(
        default=None, pattern=r"^(?:[01]\d|2[0-3]):[0-5]\d$"
    )
    window_end_time: str | None = Field(
        default=None, pattern=r"^(?:[01]\d|2[0-3]):[0-5]\d$"
    )
    daily_start_time: str | None = Field(
        default=None, pattern=r"^(?:[01]\d|2[0-3]):[0-5]\d$"
    )
    daily_end_time: str | None = Field(
        default=None, pattern=r"^(?:[01]\d|2[0-3]):[0-5]\d$"
    )
    exact_start_time: str | None = Field(
        default=None, pattern=r"^(?:[01]\d|2[0-3]):[0-5]\d$"
    )
    duration_minutes: int | None = Field(
        default=None,
        strict=True,
        ge=1,
    )
    availability_mode: AvailabilityMode = AvailabilityMode.MANAGER
    attendee_email: str | None = Field(default=None, max_length=320)

    @model_validator(mode="after")
    def validate_dates(self) -> SuggestTimesProposal:
        _validate_resolved_dates(self.start_date, self.end_date)
        _validate_window_clock_pair(
            self.window_start_time,
            self.window_end_time,
        )
        _validate_exact_start_contract(
            self.exact_start_time,
            self.duration_minutes,
            self.window_start_time,
            self.window_end_time,
            self.daily_start_time,
            self.daily_end_time,
        )
        return self


class CalendarWriteProposal(BaseModel):
    model_config = ConfigDict(extra="forbid")

    intent: Literal[Intent.CALENDAR_WRITE]
    uses_pending_preview: bool = False
    start_date_from_pending_preview: bool = False
    event_subject: str | None = Field(default=None, min_length=1, max_length=200)
    event_description: str | None = Field(default=None, max_length=2000)
    event_location: str | None = Field(default=None, max_length=300)
    start_date: date | None = None
    event_start_time: str | None = Field(
        default=None, pattern=r"^(?:[01]\d|2[0-3]):[0-5]\d$"
    )
    event_end_time: str | None = Field(
        default=None, pattern=r"^(?:[01]\d|2[0-3]):[0-5]\d$"
    )
    event_end_day_offset: int | None = Field(default=None, strict=True, ge=0)
    duration_minutes: int | None = Field(
        default=None,
        strict=True,
        ge=1,
    )
    required_attendee_emails: list[str] = Field(default_factory=list, max_length=20)
    invite_requested: bool = False
    teams_meeting: bool | None = None
    recurrence: EventRecurrence | None = None
    recurrence_weekdays: list[WeekdayName] = Field(default_factory=list, max_length=1)
    recurrence_end_date: date | None = None
    _pending_start_anchor_applied: bool = PrivateAttr(default=False)

    @model_validator(mode="after")
    def validate_endpoint_mode(self) -> CalendarWriteProposal:
        if self.event_end_time is not None and self.duration_minutes is not None:
            raise ValueError(
                "event_end_time and duration_minutes are mutually exclusive"
            )
        return self


class CalendarModifyProposal(BaseModel):
    model_config = ConfigDict(extra="forbid")

    intent: Literal[Intent.CALENDAR_MODIFY]
    action: EventChangeAction
    target: Literal["last"]
    selection_number: int | None = Field(
        default=None,
        strict=True,
        ge=1,
        le=99,
        description=(
            "The latest meeting-list result number explicitly targeted by the "
            "user, never a number used only for a time or date."
        ),
    )
    subject_hint: str | None = Field(
        default=None,
        min_length=1,
        max_length=100,
        description=(
            "Literal meeting title text explicitly named in the current request, "
            "or null when the user refers to a remembered meeting."
        ),
    )
    start_date: date | None = None
    end_date: date | None = None
    attendee_email: str | None = Field(default=None, max_length=320)
    shift_minutes: int | None = Field(default=None, strict=True)
    move_start_date: date | None = None
    move_start_time: str | None = Field(
        default=None, pattern=r"^(?:[01]\d|2[0-3]):[0-5]\d$"
    )
    move_end_time: str | None = Field(
        default=None, pattern=r"^(?:[01]\d|2[0-3]):[0-5]\d$"
    )
    move_end_day_offset: int | None = Field(default=None, strict=True, ge=0)

    @model_validator(mode="after")
    def validate_action(self) -> CalendarModifyProposal:
        absolute_values = (
            self.move_start_date,
            self.move_start_time,
            self.move_end_time,
            self.move_end_day_offset,
        )
        if self.action in {
            EventChangeAction.ADD_ATTENDEE,
            EventChangeAction.REMOVE_ATTENDEE,
        }:
            if (
                self.attendee_email is None
                or self.shift_minutes is not None
                or any(value is not None for value in absolute_values)
            ):
                raise ValueError("attendee changes require only attendee_email")
        elif self.action is EventChangeAction.MOVE:
            relative = self.shift_minutes is not None
            absolute = (
                self.move_start_date is not None
                or self.move_start_time is not None
                or self.move_end_time is not None
                or self.move_end_day_offset is not None
            )
            if relative == absolute or self.attendee_email is not None:
                raise ValueError("move requires one relative or absolute target")
            if relative and self.shift_minutes == 0:
                raise ValueError("relative move requires a non-zero shift")
            if absolute and (
                self.move_start_date is None
                or self.move_start_time is None
                or (self.move_end_time is None)
                != (self.move_end_day_offset is None)
            ):
                raise ValueError("absolute move fields are incomplete")
        elif (
            self.attendee_email is not None
            or self.shift_minutes is not None
            or any(value is not None for value in absolute_values)
        ):
            raise ValueError("cancel does not accept action parameters")
        return self


class CalendarFindProposal(BaseModel):
    model_config = ConfigDict(extra="forbid")

    intent: Literal[Intent.CALENDAR_FIND]
    keyword: str | None = Field(default=None, min_length=1, max_length=100)
    start_date: date | None = None
    end_date: date | None = None


class CalendarDetailsProposal(BaseModel):
    model_config = ConfigDict(extra="forbid")

    intent: Literal[Intent.CALENDAR_DETAILS]
    target: Literal["last"]
    selection_number: int | None = Field(default=None, strict=True, ge=1, le=99)
    subject_hint: str | None = Field(default=None, min_length=1, max_length=100)
    start_date: date | None = None
    end_date: date | None = None


class CalendarPickProposal(BaseModel):
    model_config = ConfigDict(extra="forbid")

    intent: Literal[Intent.CALENDAR_PICK]
    selection_number: int = Field(strict=True, ge=1, le=5)


class ElseProposal(BaseModel):
    model_config = ConfigDict(extra="forbid")

    intent: Literal[Intent.ELSE]
    answer: str = Field(min_length=1, max_length=1000)
    presentation: ElsePresentation


InterpretationProposal = (
    ConnectionCheckProposal
    | BriefingProposal
    | SuggestTimesProposal
    | CalendarWriteProposal
    | CalendarModifyProposal
    | CalendarDetailsProposal
    | CalendarFindProposal
    | CalendarPickProposal
    | ElseProposal
)


class ModelInterpretationResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    result: InterpretationProposal


class PendingEventCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    subject: str = Field(min_length=1, max_length=200)
    start: datetime
    end: datetime
    end_mode: Literal["duration", "explicit"] | None = None
    timezone_name: str = Field(min_length=1, max_length=100)
    description: str | None = Field(default=None, max_length=2000)
    location: str | None = Field(default=None, max_length=300)
    required_attendee_emails: list[str] = Field(default_factory=list, max_length=20)
    teams_meeting: bool = False
    recurrence: EventRecurrence = EventRecurrence.NONE
    recurrence_weekdays: list[WeekdayName] = Field(default_factory=list, max_length=7)
    recurrence_end_date: date | None = None
    source: Literal["natural"]
    transaction_id: str = Field(min_length=36, max_length=36)
    expires_at: datetime
    displayed: bool = False
    preview_delivered_at: AwareDatetime | None = None
    status: EventCreateStatus = EventCreateStatus.AWAITING_CONFIRMATION
    confirmation_activity_id: str | None = Field(default=None, max_length=512)
    event_id: str | None = Field(default=None, max_length=512)
    delivery_verified: bool = False


class RememberedMeeting(BaseModel):
    model_config = ConfigDict(extra="forbid")

    event_id: str = Field(min_length=1, max_length=512)
    subject: str = Field(min_length=1, max_length=200)
    start: AwareDatetime
    end: AwareDatetime
    timezone_name: str = Field(min_length=1, max_length=100)
    required_attendee_emails: list[str] = Field(default_factory=list, max_length=20)


class PendingEventChange(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action: EventChangeAction
    event_id: str = Field(min_length=1, max_length=512)
    subject: str = Field(min_length=1, max_length=200)
    etag: str = Field(min_length=1, max_length=1000)
    current_start: AwareDatetime
    current_end: AwareDatetime
    timezone_name: str = Field(min_length=1, max_length=100)
    current_attendee_emails: list[
        Annotated[str, Field(min_length=3, max_length=320)]
    ] = Field(default_factory=list, max_length=100)
    attendee_email: str | None = Field(default=None, max_length=320)
    new_start: AwareDatetime | None = None
    new_end: AwareDatetime | None = None
    expires_at: AwareDatetime
    displayed: bool = False
    preview_delivered_at: AwareDatetime | None = None
    delivery_verified: bool = False
    status: EventChangeStatus = EventChangeStatus.AWAITING_CONFIRMATION
    confirmation_activity_id: str | None = Field(default=None, max_length=512)


class MeetingSearchCandidate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    event_id: str = Field(min_length=1, max_length=512)
    subject: str = Field(min_length=1, max_length=200)
    start: AwareDatetime
    end: AwareDatetime


class PendingMeetingSearch(BaseModel):
    model_config = ConfigDict(extra="forbid")

    candidates: list[MeetingSearchCandidate] = Field(min_length=1, max_length=5)
    expires_at: AwareDatetime
    incomplete: bool = False


class OnboardingState(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schema_version: Literal[1] = STATE_SCHEMA_VERSION
    tenant_id: str
    instance_id: str
    conversation_id: str
    manager_id: str
    agent_user_id: str
    agent_mailbox: str
    stage: OnboardingStage
    timezone_name: str | None = None
    connection_disclosure_delivered_at: datetime | None = Field(
        default=None,
        exclude=True,
    )
    connection_checked_at: datetime | None = None
    connection_access_denied_at: datetime | None = None
    event_create: PendingEventCreate | None = None
    last_meeting: RememberedMeeting | None = None
    event_change: PendingEventChange | None = None
    meeting_search: PendingMeetingSearch | None = None
    processed_activity_ids: list[
        Annotated[str, Field(min_length=1, max_length=512)]
    ] = Field(default_factory=list, max_length=PROCESSED_ACTIVITY_LIMIT)


@dataclass(frozen=True)
class ActivityCoordinates:
    tenant_id: str
    instance_id: str
    sender_id: str
    agent_user_id: str
    conversation_id: str
    activity_id: str
    local_timezone: str | None

    @property
    def namespace(self) -> str:
        material = "\0".join((self.tenant_id, self.instance_id, self.conversation_id))
        return hashlib.sha256(material.encode("utf-8")).hexdigest()

    @property
    def state_path(self) -> str:
        return f"ConversationState.{STATE_PROPERTY_PREFIX}{self.namespace}"

    @property
    def conversation_lock_namespace(self) -> str:
        return hashlib.sha256(
            f"msteams\0{self.conversation_id}".encode("utf-8")
        ).hexdigest()


_INTERPRETATION_REJECTION_REASONS = frozenset(
    {
        "message_too_long",
        "attendee_not_grounded",
        "meeting_subject_not_grounded",
        "availability_contract_invalid",
        "recurrence_contract_invalid",
        "recurrence_weekday_missing",
        "recurrence_weekday_without_weekly",
        "calendar_write_preview_edit_rejected",
    }
)


class InterpretationError(Exception):
    """The model proposal could not be safely admitted."""

    def __init__(self, reason: str):
        self.reason = (
            reason if reason in _INTERPRETATION_REJECTION_REASONS else "unknown"
        )
        super().__init__(self.reason)


class InterpretationFailureCategory(StrEnum):
    RATE_LIMIT = "rate_limit"
    INVALID_RESULT = "invalid_result"
    UNAVAILABLE = "unavailable"


class InterpretationFailureStage(StrEnum):
    CREDENTIAL = "credential"
    PROJECT_CLIENT = "project_client"
    MODEL_REQUEST = "model_request"
    TYPED_RESULT = "typed_result"


@dataclass(frozen=True)
class InterpretationDiagnostic:
    stage: InterpretationFailureStage
    exception_type: str
    status_code: int | None = None
    correlation_id: str | None = None
    cause_types: tuple[str, ...] = ()
    validation_errors: tuple[str, ...] = ()


class InterpretationUnavailable(Exception):
    """The configured model could not return a valid typed proposal."""

    def __init__(
        self,
        category: InterpretationFailureCategory,
        diagnostic: InterpretationDiagnostic | None = None,
    ):
        self.category = category
        self.diagnostic = diagnostic
        super().__init__(category.value)


_SETUP_HEADING = re.compile(r"^[ \t]{0,3}#{1,6}(?:[ \t]+(?P<label>.*))?$")
_SETUP_CLOSING_MARKERS = re.compile(r"[ \t]+#+[ \t]*$")
_SETUP_SECTION_LABEL = re.compile(r"^\*\*[^*\r\n]+\*\*$")
_SETUP_FENCE_OPEN = re.compile(r"^[ \t]{0,3}(?P<marker>`{3,}|~{3,})")


def format_calendar_setup_help(answer: str) -> str:
    """Render setup section labels as normal body text, never Teams headings."""
    source_lines = answer.splitlines()
    rendered: list[str] = []
    fence_character: str | None = None
    fence_length = 0
    for index, source_line in enumerate(source_lines):
        if fence_character is not None:
            rendered.append(source_line)
            if re.fullmatch(
                rf"[ \t]{{0,3}}{re.escape(fence_character)}"
                rf"{{{fence_length},}}[ \t]*",
                source_line,
            ):
                fence_character = None
                fence_length = 0
            continue
        fence = _SETUP_FENCE_OPEN.match(source_line)
        if fence:
            marker = fence.group("marker")
            fence_character = marker[0]
            fence_length = len(marker)
            rendered.append(source_line)
            continue
        line = source_line
        heading = _SETUP_HEADING.fullmatch(source_line)
        if heading:
            label = (heading.group("label") or "").strip()
            label = _SETUP_CLOSING_MARKERS.sub("", label).rstrip()
            if label.startswith("**") and label.endswith("**"):
                line = label
            else:
                line = f"**{label}**" if label else ""
        is_section_label = bool(_SETUP_SECTION_LABEL.fullmatch(line.strip()))
        if is_section_label and rendered and rendered[-1].strip():
            rendered.append("")
        rendered.append(line)
        if (
            is_section_label
            and index + 1 < len(source_lines)
            and source_lines[index + 1].strip()
        ):
            rendered.append("")
    return "\n".join(rendered)


def _failure_diagnostic(
    error: Exception,
    stage: InterpretationFailureStage,
) -> InterpretationDiagnostic:
    status_code = getattr(error, "status_code", None)
    if not isinstance(status_code, int):
        status_code = None

    correlation_id = None
    response = getattr(error, "response", None)
    headers = getattr(response, "headers", None)
    if headers is not None:
        for name in ("x-request-id", "apim-request-id", "x-ms-request-id"):
            value = headers.get(name)
            if isinstance(value, str) and value.strip():
                correlation_id = value.strip()[:128]
                break

    cause_types: list[str] = []
    seen: set[int] = set()
    cause = error.__cause__ or error.__context__
    while cause is not None and id(cause) not in seen and len(cause_types) < 4:
        seen.add(id(cause))
        cause_types.append(type(cause).__name__)
        cause = cause.__cause__ or cause.__context__

    return InterpretationDiagnostic(
        stage=stage,
        exception_type=type(error).__name__,
        status_code=status_code,
        correlation_id=correlation_id,
        cause_types=tuple(cause_types),
        validation_errors=_safe_validation_errors(error),
    )


_VALIDATION_LOCATION_NAMES = frozenset(
    {
        *BriefingProposal.model_fields,
        *SuggestTimesProposal.model_fields,
        *CalendarWriteProposal.model_fields,
        *ElseProposal.model_fields,
        "output",
        "output_parsed",
        "response",
        "text",
    }
)


def _safe_validation_errors(error: Exception) -> tuple[str, ...]:
    if not isinstance(error, ValidationError):
        return ()
    safe_errors: list[str] = []
    for item in error.errors(
        include_input=False,
        include_context=False,
        include_url=False,
    )[:8]:
        if item.get("type") in {"literal_error", "extra_forbidden"}:
            continue
        location: list[str] = []
        for component in item.get("loc", ())[:6]:
            if isinstance(component, int) and 0 <= component <= 100:
                location.append(str(component))
            elif isinstance(component, str) and component in _VALIDATION_LOCATION_NAMES:
                location.append(component)
        error_type = item.get("type")
        if not isinstance(error_type, str) or not re.fullmatch(
            r"[a-z0-9_]{1,64}",
            error_type,
        ):
            error_type = "validation_error"
        safe_errors.append(f"{'.'.join(location) or 'unknown'}:{error_type}")
    return tuple(safe_errors)


class Interpreter(Protocol):
    async def interpret(
        self,
        text: str,
        *,
        stage: OnboardingStage,
        agent_mailbox: str,
        calendar_access_status: CalendarAccessStatus,
        active_meeting_preview: bool = False,
        pending_meeting_preview: dict[str, object] | None = None,
        active_change_preview: bool = False,
        approval_phrase: str | None = None,
        current_local_date: date | None = None,
        timezone_name: str | None = None,
    ) -> InterpretationProposal: ...


class ModelInterpreter:
    def __init__(
        self,
        project_endpoint: str,
        model_deployment: str,
        *,
        credential_factory: Callable[[], AsyncTokenCredential] | None = None,
    ):
        self.project_endpoint = project_endpoint
        self.model_deployment = model_deployment
        self.credential_factory = credential_factory

    async def interpret(
        self,
        text: str,
        *,
        stage: OnboardingStage,
        agent_mailbox: str,
        calendar_access_status: CalendarAccessStatus,
        active_meeting_preview: bool = False,
        pending_meeting_preview: dict[str, object] | None = None,
        active_change_preview: bool = False,
        approval_phrase: str | None = None,
        current_local_date: date | None = None,
        timezone_name: str | None = None,
    ) -> InterpretationProposal:
        if len(text.encode("utf-8")) > MODEL_INPUT_MAX_BYTES:
            raise InterpretationError("message_too_long")
        model_input = json.dumps(
            {
                "user_text": text,
                "onboarding_stage": stage.value,
                "agent_mailbox": agent_mailbox,
                "calendar_access_status": calendar_access_status.value,
                "active_meeting_preview": active_meeting_preview,
                "pending_meeting_preview": pending_meeting_preview,
                "active_change_preview": active_change_preview,
                "approval_phrase": approval_phrase,
                "current_local_date": (
                    current_local_date.isoformat() if current_local_date else None
                ),
                "calendar_timezone": timezone_name,
            },
            ensure_ascii=False,
            separators=(",", ":"),
        )
        failure_stage = InterpretationFailureStage.CREDENTIAL
        try:
            credential_factory = self.credential_factory or ManagedIdentityCredential
            async with credential_factory() as credential:
                failure_stage = InterpretationFailureStage.PROJECT_CLIENT
                async with AIProjectClient(
                    endpoint=self.project_endpoint,
                    credential=credential,
                ) as project:
                    failure_stage = InterpretationFailureStage.MODEL_REQUEST
                    async with project.get_openai_client(max_retries=0) as model:
                        response = await model.responses.parse(
                            model=self.model_deployment,
                            instructions=INTERPRETER_INSTRUCTIONS,
                            input=model_input,
                            text_format=ModelInterpretationResult,
                            max_output_tokens=MODEL_OUTPUT_MAX_TOKENS,
                            store=False,
                        )
        except RateLimitError as error:
            raise InterpretationUnavailable(
                InterpretationFailureCategory.RATE_LIMIT,
                _failure_diagnostic(error, failure_stage),
            ) from error
        except ValidationError as error:
            raise InterpretationUnavailable(
                InterpretationFailureCategory.INVALID_RESULT,
                _failure_diagnostic(
                    error,
                    (
                        InterpretationFailureStage.TYPED_RESULT
                        if failure_stage is InterpretationFailureStage.MODEL_REQUEST
                        else failure_stage
                    ),
                ),
            ) from error
        except (
            APIConnectionError,
            APIStatusError,
            AzureError,
        ) as error:
            raise InterpretationUnavailable(
                InterpretationFailureCategory.UNAVAILABLE,
                _failure_diagnostic(error, failure_stage),
            ) from error
        failure_stage = InterpretationFailureStage.TYPED_RESULT
        parsed = response.output_parsed
        proposal = (
            parsed.result if isinstance(parsed, ModelInterpretationResult) else parsed
        )
        if not isinstance(
            proposal,
            (
                BriefingProposal,
                ConnectionCheckProposal,
                SuggestTimesProposal,
                CalendarWriteProposal,
                CalendarModifyProposal,
                CalendarDetailsProposal,
                CalendarFindProposal,
                CalendarPickProposal,
                ElseProposal,
            ),
        ):
            raise InterpretationUnavailable(
                InterpretationFailureCategory.INVALID_RESULT,
                InterpretationDiagnostic(
                    stage=failure_stage,
                    exception_type="MissingTypedResult",
                ),
            )
        try:
            return admit_proposal(
                text,
                proposal,
                pending_meeting_preview=pending_meeting_preview,
            )
        except InterpretationError as error:
            if (
                isinstance(proposal, CalendarWriteProposal)
                and proposal.uses_pending_preview
            ):
                raise InterpretationError(
                    "calendar_write_preview_edit_rejected"
                ) from error
            raise


def admit_proposal(
    source_text: str,
    proposal: InterpretationProposal,
    *,
    pending_meeting_preview: dict[str, object] | None = None,
) -> InterpretationProposal:
    if isinstance(proposal, ConnectionCheckProposal):
        return proposal
    if isinstance(proposal, ElseProposal):
        answer = (
            format_calendar_setup_help(proposal.answer)
            if proposal.presentation is ElsePresentation.CALENDAR_SETUP_HELP
            else proposal.answer
        )
        return proposal.model_copy(
            update={"answer": answer or "I couldn't answer that request."}
        )
    if isinstance(proposal, CalendarWriteProposal):
        return _admit_calendar_write_proposal(
            source_text,
            proposal,
            pending_meeting_preview=pending_meeting_preview,
        )
    if isinstance(proposal, CalendarModifyProposal):
        return _admit_calendar_modify_proposal(source_text, proposal)
    if isinstance(proposal, CalendarDetailsProposal):
        if (
            proposal.selection_number is not None
            and proposal.subject_hint is not None
        ):
            raise InterpretationError("calendar_details_target_ambiguous")
        if (
            proposal.subject_hint is None
            and (
                proposal.start_date is not None
                or proposal.end_date is not None
            )
        ):
            raise InterpretationError("calendar_details_date_without_title")
        if proposal.selection_number is not None:
            _validate_grounded_selection(source_text, proposal.selection_number)
        subject_hint = _admit_subject_hint(source_text, proposal.subject_hint)
        if (
            proposal.start_date is not None
            and proposal.end_date is not None
            and proposal.end_date < proposal.start_date
        ):
            raise InterpretationError("calendar_find_date_range_invalid")
        return proposal.model_copy(update={"subject_hint": subject_hint})
    if isinstance(proposal, CalendarFindProposal):
        if (
            proposal.start_date is not None
            and proposal.end_date is not None
            and proposal.end_date < proposal.start_date
        ):
            raise InterpretationError("calendar_find_date_range_invalid")
        return proposal.model_copy(
            update={
                "keyword": (
                    " ".join(proposal.keyword.split())
                    if proposal.keyword is not None
                    else None
                )
            }
        )
    if isinstance(proposal, CalendarPickProposal):
        _validate_grounded_selection(source_text, proposal.selection_number)
        return proposal
    if isinstance(proposal, (BriefingProposal, SuggestTimesProposal)):
        return _admit_resolved_calendar_proposal(
            source_text,
            proposal,
        )
    raise TypeError("Unsupported Calendar model proposal.")


def _validate_resolved_dates(
    start_date: date | None,
    end_date: date | None,
) -> None:
    if (start_date is None) != (end_date is None):
        raise ValueError("start_date and end_date must be supplied together")
    if start_date is not None and end_date is not None and end_date < start_date:
        raise ValueError("end_date must not precede start_date")


def _validate_window_clock_pair(
    window_start_time: str | None,
    window_end_time: str | None,
) -> None:
    if (window_start_time is None) != (window_end_time is None):
        raise ValueError(
            "window_start_time and window_end_time must be supplied together"
        )


def _validate_exact_start_contract(
    exact_start_time: str | None,
    duration_minutes: int | None,
    *other_clock_bounds: object,
) -> None:
    if exact_start_time is None:
        return
    if duration_minutes is None:
        raise ValueError("exact_start_time requires duration_minutes")
    if any(value is not None for value in other_clock_bounds):
        raise ValueError("exact_start_time cannot be combined with other clock bounds")


def _admit_resolved_calendar_proposal(
    source_text: str,
    proposal: BriefingProposal | SuggestTimesProposal,
) -> BriefingProposal | SuggestTimesProposal | ElseProposal:
    if isinstance(proposal, BriefingProposal):
        return proposal

    literal_attendees = _literal_email_tokens(source_text)
    attendee_email = _grounded_email(proposal.attendee_email)
    if (
        attendee_email is not None
        and attendee_email.casefold() not in literal_attendees
    ):
        raise InterpretationError("attendee_not_grounded")
    if proposal.attendee_email is not None and attendee_email is None:
        return ElseProposal(
            intent=Intent.ELSE,
            answer=(
                "Use the attendee's exact email address rather than a name. "
                "I don't guess addresses or search a directory."
            ),
            presentation=ElsePresentation.PLAIN,
        )
    if (
        attendee_email is None
        and proposal.availability_mode is not AvailabilityMode.MANAGER
    ):
        return ElseProposal(
            intent=Intent.ELSE,
            answer=(
                "Use the attendee's exact email address rather than a name. "
                "I don't guess addresses or search a directory."
            ),
            presentation=ElsePresentation.PLAIN,
        )
    if (
        proposal.availability_mode is AvailabilityMode.MANAGER
        and attendee_email is not None
    ):
        raise InterpretationError("availability_contract_invalid")
    if proposal.daily_start_time is not None and proposal.daily_end_time is not None:
        if proposal.daily_start_time >= proposal.daily_end_time and not (
            proposal.daily_start_time > "00:00" and proposal.daily_end_time == "00:00"
        ):
            return ElseProposal(
                intent=Intent.ELSE,
                answer=(
                    "Give an unambiguous same-day time window, such as "
                    "9 AM to 5 PM or 09:00 to 17:00."
                ),
                presentation=ElsePresentation.PLAIN,
            )
    return proposal.model_copy(update={"attendee_email": attendee_email})


def _admit_calendar_write_proposal(
    source_text: str,
    proposal: CalendarWriteProposal,
    *,
    pending_meeting_preview: dict[str, object] | None = None,
) -> CalendarWriteProposal:
    if proposal.uses_pending_preview and pending_meeting_preview is None:
        raise InterpretationError("calendar_write_preview_edit_rejected")
    pending_start = (pending_meeting_preview or {}).get("start_date")
    if proposal.start_date_from_pending_preview and (
        not proposal.uses_pending_preview
        or not isinstance(pending_start, str)
        or proposal.start_date is None
        or proposal.start_date.isoformat() != pending_start
    ):
        raise InterpretationError("calendar_write_preview_edit_rejected")
    if proposal.uses_pending_preview:
        proposal = _normalize_pending_weekly_edit(
            proposal,
            pending_meeting_preview or {},
        )
    literal_emails = _literal_email_tokens(source_text)
    pending_attendees = (pending_meeting_preview or {}).get(
        "required_attendee_emails",
        [],
    )
    pending_emails = (
        {str(value).casefold() for value in pending_attendees}
        if proposal.uses_pending_preview and isinstance(pending_attendees, list)
        else set()
    )
    attendees: list[str] = []
    seen_attendees: set[str] = set()
    for value in proposal.required_attendee_emails:
        email = _grounded_email(value)
        if email is None or (
            email.casefold() not in literal_emails
            and email.casefold() not in pending_emails
        ):
            raise InterpretationError("attendee_not_grounded")
        if email.casefold() in seen_attendees:
            continue
        seen_attendees.add(email.casefold())
        attendees.append(email)

    recurrence = proposal.recurrence
    weekdays = proposal.recurrence_weekdays
    recurrence_end_date = proposal.recurrence_end_date
    if recurrence is None and (weekdays or recurrence_end_date is not None):
        raise InterpretationError("recurrence_contract_invalid")
    if recurrence is EventRecurrence.WEEKLY and len(weekdays) != 1:
        raise InterpretationError("recurrence_weekday_missing")
    if recurrence is not EventRecurrence.WEEKLY and weekdays:
        raise InterpretationError("recurrence_weekday_without_weekly")
    if recurrence is not EventRecurrence.WEEKLY and recurrence_end_date is not None:
        raise InterpretationError("recurrence_contract_invalid")

    return proposal.model_copy(update={"required_attendee_emails": attendees})


def _normalize_pending_weekly_edit(
    proposal: CalendarWriteProposal,
    pending: dict[str, object],
) -> CalendarWriteProposal:
    if (
        proposal.recurrence is not EventRecurrence.WEEKLY
        or len(proposal.recurrence_weekdays) != 1
    ):
        return proposal
    pending_start = pending.get("start_date")
    if not isinstance(pending_start, str):
        return proposal
    anchor = date.fromisoformat(pending_start)
    if (
        proposal.start_date is not None
        and not proposal.start_date_from_pending_preview
    ):
        return proposal
    if (
        proposal.start_date == anchor
        and anchor.strftime("%A").casefold()
        == proposal.recurrence_weekdays[0].casefold()
    ):
        normalized = proposal.model_copy()
        normalized._pending_start_anchor_applied = True
        return normalized
    start_date = next_named_weekday(
        proposal.recurrence_weekdays[0],
        anchor,
    )
    normalized = proposal.model_copy(update={"start_date": start_date})
    normalized._pending_start_anchor_applied = True
    return normalized


def _admit_calendar_modify_proposal(
    source_text: str,
    proposal: CalendarModifyProposal,
) -> CalendarModifyProposal | ElseProposal:
    _validate_grounded_modify_selection(source_text, proposal)
    subject_hint = _admit_subject_hint(source_text, proposal.subject_hint)
    proposal = proposal.model_copy(update={"subject_hint": subject_hint})
    if subject_hint is None and (
        proposal.start_date is not None or proposal.end_date is not None
    ):
        raise InterpretationError("calendar_modify_date_without_title")
    if (
        proposal.start_date is not None
        and proposal.end_date is not None
        and proposal.end_date < proposal.start_date
    ):
        raise InterpretationError("calendar_find_date_range_invalid")
    if proposal.action not in {
        EventChangeAction.ADD_ATTENDEE,
        EventChangeAction.REMOVE_ATTENDEE,
    }:
        return proposal
    literal_emails = _literal_email_tokens(source_text)
    attendee_email = _grounded_email(proposal.attendee_email)
    if attendee_email is None:
        return ElseProposal(
            intent=Intent.ELSE,
            answer=(
                "Use the attendee's exact email address rather than a name. "
                "I don't guess addresses or search a directory."
            ),
            presentation=ElsePresentation.PLAIN,
        )
    if attendee_email.casefold() not in literal_emails:
        raise InterpretationError("attendee_not_grounded")
    return proposal.model_copy(update={"attendee_email": attendee_email})


def _admit_subject_hint(source_text: str, value: str | None) -> str | None:
    subject_hint = (value or "").strip() or None
    if subject_hint is None:
        return None
    evidence = _source_evidence_text(source_text)
    subject_words = re.findall(r"[a-z0-9]+", subject_hint.casefold())
    if (
        not subject_words
        or all(word in _GENERIC_MEETING_SUBJECT_WORDS for word in subject_words)
        or subject_hint.casefold() not in evidence.casefold()
    ):
        raise InterpretationError("meeting_subject_not_grounded")
    return subject_hint


def _validate_grounded_modify_selection(
    source_text: str,
    proposal: CalendarModifyProposal,
) -> None:
    if proposal.selection_number is not None:
        _validate_grounded_selection(source_text, proposal.selection_number)


def _validate_grounded_selection(
    source_text: str,
    selection_number: int,
) -> None:
    evidence = _EMAIL_TOKEN.sub("", _source_evidence_text(source_text))
    numbers = re.findall(r"(?<!\d)([1-9]\d?)(?!\d)", evidence)
    grounded = {int(number) for number in numbers}
    ordinal_words = {
        "first": 1,
        "second": 2,
        "third": 3,
        "fourth": 4,
        "fifth": 5,
    }
    grounded.update(
        number
        for word, number in ordinal_words.items()
        if re.search(rf"\b{word}\b", evidence, flags=re.IGNORECASE)
    )
    grounded.update(
        int(number)
        for number in re.findall(
            r"(?<!\d)([1-9]\d?)(?:st|nd|rd|th)(?![a-z0-9])",
            evidence,
            flags=re.IGNORECASE,
        )
    )
    if selection_number not in grounded:
        raise InterpretationError("meeting_selection_not_grounded")


_EMAIL = re.compile(r"^[^@\s]{1,64}@[^@\s]{1,255}$")
_EMAIL_TOKEN = re.compile(
    r"(?<![A-Za-z0-9.!#$%&'*+/=?^_`{|}~-])"
    r"(?P<email>[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]{1,64}@"
    r"[A-Za-z0-9](?:[A-Za-z0-9.-]{0,253}[A-Za-z0-9])?)"
    r"(?![A-Za-z0-9-]|\.[A-Za-z0-9])"
)
_RICH_TEXT_TAG = re.compile(
    r"</?(?P<tag>a|at|b|br|div|em|i|li|ol|p|span|strong|ul)" r"(?=[\s/>])[^>]*>",
    re.IGNORECASE,
)
_RICH_TEXT_ANY_TAG = re.compile(
    r"</?[A-Za-z][A-Za-z0-9:-]*(?=[\s/>])[^>]*>"
)
_RICH_TEXT_BLOCK_TAGS = frozenset({"br", "div", "li", "ol", "p", "ul"})
_GENERIC_MEETING_SUBJECT_WORDS = frozenset(
    {"a", "an", "the", "that", "this", "my", "our", "your", "last", "meeting"}
)


def _grounded_email(value: str | None) -> str | None:
    candidate = (value or "").strip()
    if not candidate or not _EMAIL.fullmatch(candidate):
        return None
    return candidate


def _source_evidence_text(value: str) -> str:
    decoded = html.unescape(value)
    without_tags = _RICH_TEXT_TAG.sub(
        lambda match: (
            " " if match.group("tag").casefold() in _RICH_TEXT_BLOCK_TAGS else ""
        ),
        decoded,
    )
    return _RICH_TEXT_ANY_TAG.sub("", without_tags)


def _literal_email_tokens(value: str) -> set[str]:
    return {
        match.group("email").casefold()
        for match in _EMAIL_TOKEN.finditer(_source_evidence_text(value))
    }


def valid_iana_timezone(value: str | None) -> str | None:
    candidate = (value or "").strip()
    if not candidate:
        return None
    try:
        ZoneInfo(candidate)
    except (ValueError, ZoneInfoNotFoundError):
        return None
    return candidate


def _set_initial_timezone(
    state: OnboardingState,
    timezone_name: str,
) -> None:
    state.timezone_name = timezone_name
    state.stage = (
        OnboardingStage.READY_FOR_BRIEFING
        if state.connection_checked_at is not None
        else OnboardingStage.NEEDS_CALENDAR_CONNECTION
    )


def load_state(turn_state, coordinates: ActivityCoordinates) -> OnboardingState | None:
    value = turn_state.get_value(coordinates.state_path)
    if value is None:
        return None
    try:
        state = OnboardingState.model_validate(value)
    except ValidationError as error:
        raise ValueError("Stored calendar onboarding state is invalid.") from error
    if state.timezone_name is None:
        inferred = valid_iana_timezone(coordinates.local_timezone)
        if inferred is not None:
            _set_initial_timezone(state, inferred)
        else:
            state.stage = OnboardingStage.NEEDS_TIMEZONE
    return state


def save_state(
    turn_state, coordinates: ActivityCoordinates, state: OnboardingState
) -> None:
    turn_state.set_value(
        coordinates.state_path,
        state.model_dump(mode="json"),
    )


def new_state(
    coordinates: ActivityCoordinates,
    *,
    manager_id: str,
    agent_mailbox: str,
    now: datetime,
) -> OnboardingState:
    inferred = valid_iana_timezone(coordinates.local_timezone)
    stage = (
        OnboardingStage.NEEDS_CALENDAR_CONNECTION
        if inferred is not None
        else OnboardingStage.NEEDS_TIMEZONE
    )
    return OnboardingState(
        tenant_id=coordinates.tenant_id,
        instance_id=coordinates.instance_id,
        conversation_id=coordinates.conversation_id,
        manager_id=manager_id,
        agent_user_id=coordinates.agent_user_id,
        agent_mailbox=agent_mailbox,
        stage=stage,
        timezone_name=inferred,
    )


def state_matches(
    state: OnboardingState,
    coordinates: ActivityCoordinates,
    *,
    manager_id: str,
    agent_mailbox: str,
) -> bool:
    return (
        state.tenant_id.casefold() == coordinates.tenant_id.casefold()
        and state.instance_id.casefold() == coordinates.instance_id.casefold()
        and state.conversation_id == coordinates.conversation_id
        and state.manager_id.casefold() == manager_id.casefold()
        and state.agent_user_id.casefold() == coordinates.agent_user_id.casefold()
        and state.agent_mailbox.casefold() == agent_mailbox.casefold()
    )


def remember_activity(state: OnboardingState, activity_id: str) -> None:
    state.processed_activity_ids = [
        *(item for item in state.processed_activity_ids if item != activity_id),
        activity_id,
    ][-PROCESSED_ACTIVITY_LIMIT:]


def settings_summary(state: OnboardingState) -> str:
    if state.timezone_name:
        timezone_line = state.timezone_name
    else:
        timezone_line = "Waiting for valid Teams timezone metadata"
    connection_line = {
        CalendarAccessStatus.READY: "Ready",
        CalendarAccessStatus.DENIED: "Not accessible on the last attempt",
        CalendarAccessStatus.NOT_CHECKED: "Not checked yet",
    }[calendar_access_status(state)]
    return (
        "**Calendar setup**\n\n"
        f"- **Timezone:** {timezone_line}\n"
        f"- **Primary calendar access:** {connection_line}"
    )


def calendar_access_status(state: OnboardingState) -> CalendarAccessStatus:
    if state.connection_checked_at is not None:
        return CalendarAccessStatus.READY
    if state.connection_access_denied_at is not None:
        return CalendarAccessStatus.DENIED
    return CalendarAccessStatus.NOT_CHECKED


def sharing_guidance(state: OnboardingState) -> str:
    return (
        "**Set up calendar access**\n\n"
        "1. Open Outlook Calendar > Sharing and permissions.\n"
        f"2. Share your primary calendar with {state.agent_mailbox}.\n"
        "3. Select the permission you need below.\n"
        "4. Ask your calendar question again after sharing.\n\n"
        "**Permissions**\n\n"
        "- **Can view titles and locations** (LimitedDetails): calendar reads "
        "and availability.\n"
        "- **Can edit**: meeting creation, subject to tenant policy. Do not "
        "grant Delegate access.\n\n"
        "If it is already shared, just ask your calendar question.\n\n"
        "Access is checked when the request needs it, not by background "
        "polling. Only the primary calendar is used.\n\n"
        "Optional: ask Calendar Assistant to check the calendar connection. "
        "It performs a small read check; read access does not prove write "
        "access."
    )


def stage_guidance(state: OnboardingState) -> str:
    if state.stage == OnboardingStage.NEEDS_TIMEZONE:
        return (
            "I couldn't get your local timezone from Teams yet. Send your "
            "calendar request again from Teams; setup will continue "
            "automatically when that metadata is available, without reading "
            "your calendar first.\n\n" + sharing_guidance(state)
        )
    if state.connection_checked_at is None:
        return sharing_guidance(state)
    return (
        "Calendar setup is complete. Ask for a briefing for a past, current, "
        "or future date, named month, or range up to 31 days, or ask for free "
        "time or meeting options in a future window up to 14 days."
    )


def runtime_settings_from_env() -> tuple[str, str]:
    endpoint = os.environ.get("FOUNDRY_PROJECT_ENDPOINT", "").strip()
    deployment = os.environ.get("AZURE_AI_MODEL_DEPLOYMENT_NAME", "").strip()
    if not endpoint or not deployment:
        raise ValueError(
            "FOUNDRY_PROJECT_ENDPOINT and AZURE_AI_MODEL_DEPLOYMENT_NAME are required."
        )
    return endpoint, deployment
