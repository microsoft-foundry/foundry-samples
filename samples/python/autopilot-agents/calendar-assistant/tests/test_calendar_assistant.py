"""Offline Calendar approval and model-request tests using native SDK state."""

from contextlib import asynccontextmanager
from copy import deepcopy
from datetime import date, datetime, time, timedelta, timezone
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, MagicMock, patch
from zoneinfo import ZoneInfo

from azure.core.exceptions import AzureError
from mcp.types import TextContent
from microsoft_agents.activity import Activity, ResourceResponse
from microsoft_agents.hosting.core import ConversationState, MemoryStorage, TurnContext, TurnState

from agent import app, availability, briefing, onboarding
from agent.calendar import (
    CalendarEvent,
    CalendarPage,
    CalendarWorkIQ,
    EventAttendee,
    IdentityBinding,
    MeetingSearchEvent,
    MeetingSearchPage,
    MutableCalendarEvent,
    WorkIQError,
)

from agent.date_windows import (
    DateKind,
    DateSelection,
    DateWindow,
    DateWindowTooWideError,
)


TENANT = "00000000-0000-4000-8000-000000000001"
MANAGER = "00000000-0000-4000-8000-000000000002"
AGENT = "00000000-0000-4000-8000-000000000003"
INSTANCE = "00000000-0000-4000-8000-000000000004"
NOW = datetime(2030, 1, 7, 12, tzinfo=timezone.utc)


class OfflineCalendar(CalendarWorkIQ):
    def __init__(self, harness):
        self.harness = harness
        self.calls = []
        self.saved_before_create = []
        self.error = None
        self.mutation_error = None
        self.mutation_calls = []
        self.events = {}
        self.search_incomplete = False

    async def resolve_identity(self):
        return IdentityBinding(AGENT, "agent@example.com", MANAGER)

    async def _call_create_entity(self, path, payload):
        self.saved_before_create.append(await self.harness.read_state())
        self.calls.append((path, deepcopy(payload)))
        if self.error is not None:
            raise self.error
        start = payload["start"]
        end = payload["end"]
        zone = ZoneInfo(start["timeZone"])
        event_id = (
            "test-created-event"
            if len(self.calls) == 1
            else f"test-created-event-{len(self.calls)}"
        )
        event = MutableCalendarEvent(
            event_id=event_id,
            subject=payload["subject"],
            start=datetime.fromisoformat(start["dateTime"]).replace(tzinfo=zone),
            end=datetime.fromisoformat(end["dateTime"]).replace(tzinfo=zone),
            timezone_name=start["timeZone"],
            attendees=tuple(
                EventAttendee(
                    email_address=dict(attendee["emailAddress"]),
                    attendee_type=attendee["type"],
                )
                for attendee in payload.get("attendees", [])
            ),
            is_organizer=True,
            is_cancelled=False,
            event_type="singleInstance",
            etag='"etag-1"',
        )
        self.events[event.event_id] = event
        return {"statusCode": 201, "data": {"id": event_id}}

    async def get_event(self, _owner, event_id, _manager_zone):
        self.mutation_calls.append(("get", event_id))
        if self.mutation_error is not None:
            error = self.mutation_error
            self.mutation_error = None
            raise error
        event = self.events.get(event_id)
        if event is None:
            raise WorkIQError(404, "NotFound")
        return event

    async def update_event(self, _owner, event_id, *, etag, payload):
        self.mutation_calls.append(("update", event_id, etag, deepcopy(payload)))
        if self.mutation_error is not None:
            error = self.mutation_error
            self.mutation_error = None
            raise error
        event = self.events[event_id]
        if etag != event.etag:
            raise WorkIQError(412, "PreconditionFailed")
        attendees = event.attendees
        start = event.start
        end = event.end
        if "attendees" in payload:
            attendees = tuple(
                EventAttendee(
                    email_address=dict(attendee["emailAddress"]),
                    attendee_type=attendee["type"],
                )
                for attendee in payload["attendees"]
            )
        if "start" in payload:
            zone = ZoneInfo(payload["start"]["timeZone"])
            start = datetime.fromisoformat(
                payload["start"]["dateTime"]
            ).replace(tzinfo=zone)
            end = datetime.fromisoformat(
                payload["end"]["dateTime"]
            ).replace(tzinfo=zone)
        self.events[event_id] = MutableCalendarEvent(
            event_id=event.event_id,
            subject=event.subject,
            start=start,
            end=end,
            timezone_name=event.timezone_name,
            attendees=attendees,
            is_organizer=event.is_organizer,
            is_cancelled=False,
            event_type=event.event_type,
            etag='"etag-2"',
        )

    async def cancel_event(self, _owner, event_id, *, etag):
        self.mutation_calls.append(("cancel", event_id, etag))
        if self.mutation_error is not None:
            error = self.mutation_error
            self.mutation_error = None
            raise error
        event = self.events[event_id]
        self.events[event_id] = MutableCalendarEvent(
            **{**event.__dict__, "is_cancelled": True, "etag": '"etag-2"'}
        )

    async def upcoming_meetings(
        self,
        _owner,
        start,
        end,
        _manager_zone,
    ):
        self.mutation_calls.append(("search", start, end))
        events = tuple(
            sorted(
                (
                    MeetingSearchEvent(
                        event_id=event.event_id,
                        subject=event.subject,
                        start=event.start,
                        end=event.end,
                        is_organizer=event.is_organizer,
                        is_cancelled=event.is_cancelled,
                        event_type=event.event_type,
                        is_private=event.is_private,
                    )
                    for event in self.events.values()
                    if event.start < end and start < event.end
                ),
                key=lambda event: event.start,
            )
        )
        return MeetingSearchPage(
            events=events,
            incomplete=self.search_incomplete,
        )


class CalendarHarness:
    def __init__(self):
        self.now = NOW
        self.storage = MemoryStorage()
        self.sent = []
        self.sequence = 0
        self.interpreter = SimpleNamespace(interpret=AsyncMock(
            return_value=onboarding.CalendarWriteProposal(
                intent="calendar_write", event_subject="Coffee",
                start_date=(NOW + timedelta(days=1)).date(),
                event_start_time="10:00", duration_minutes=30,
                required_attendee_emails=["person@example.com"],
                teams_meeting=False, recurrence="none",
            ),
        ))
        self.handler = app.CalendarHandlers(
            None, app.Settings("https://example.invalid/projects/test", "test-model"),
            interpreter=self.interpreter, clock=lambda: self.now,
        )
        self.calendar = OfflineCalendar(self)

        @asynccontextmanager
        async def workiq_client(context):
            yield self.calendar

        self.handler.workiq_client = workiq_client

    def context(self, text="", *, activity_id=None, timestamp=None):
        self.sequence += 1
        activity = Activity.model_validate({
            "type": "message", "id": activity_id or f"test-{self.sequence}",
            "text": text, **({"timestamp": timestamp} if timestamp is not None else {}),
            "channelId": "msteams", "localTimezone": "UTC",
            "serviceUrl": "https://example.invalid",
            "conversation": {
                "id": "test-personal-chat", "conversationType": "personal",
                "tenantId": TENANT,
            },
            "from": {"aadObjectId": MANAGER},
            "recipient": {
                "role": "agenticUser", "tenantId": TENANT,
                "agenticUserId": AGENT, "agenticAppId": INSTANCE,
            },
        })
        return TurnContext(self, activity)

    async def send_activities(self, context, activities):
        self.sent.extend(activities)
        return [ResourceResponse(id=f"reply-{len(self.sent)}") for _ in activities]

    async def read_state(self):
        context = self.context()
        state = TurnState(ConversationState(self.storage))
        await state.conversation.load(context, force=True)
        coordinates = app.authenticated_personal_coordinates(context.activity)
        return deepcopy(state.get_value(coordinates.state_path))

    async def initialize(self):
        context = self.context()
        state = TurnState(ConversationState(self.storage))
        await state.conversation.load(context, force=True)
        coordinates = app.authenticated_personal_coordinates(context.activity)
        saved = onboarding.new_state(
            coordinates, manager_id=MANAGER, agent_mailbox="agent@example.com",
            now=self.now,
        )
        saved.timezone_name = "UTC"
        saved.connection_checked_at = self.now
        saved.stage = onboarding.OnboardingStage.READY_FOR_BRIEFING
        onboarding.save_state(state, coordinates, saved)
        await state.conversation.save(context, force=True)

    async def message(self, text, *, activity_id=None, timestamp=None):
        context = self.context(text, activity_id=activity_id, timestamp=timestamp)
        state = TurnState(ConversationState(self.storage))
        await self.handler.on_message(context, state)
        return context

    async def preview(self):
        await self.message("Schedule Coffee tomorrow at 10 AM for 30 minutes with person@example.com.")

    async def approve(self, *, activity_id=None):
        self.now += timedelta(seconds=2)
        return await self.message(
            "Approve This Meeting", activity_id=activity_id, timestamp=self.now,
        )

    async def create_meeting(self):
        await self.preview()
        await self.approve()
        self.sent.clear()

    async def propose_change(self, proposal, text="change that meeting"):
        self.interpreter.interpret.reset_mock()
        self.interpreter.interpret.return_value = proposal
        await self.message(text, timestamp=self.now)

    async def approve_change(self, phrase="Approve This Change"):
        self.now += timedelta(seconds=2)
        await self.message(phrase, timestamp=self.now)


class CalendarAssistantTests(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.harness = CalendarHarness()
        await self.harness.initialize()

    def _briefing_window(
        self,
        start_date: date,
        end_date: date,
        zone: ZoneInfo,
    ) -> DateWindow:
        return DateWindow(
            label=f"{start_date.isoformat()} through {end_date.isoformat()}",
            start_date=start_date,
            end_date=end_date + timedelta(days=1),
            start=datetime.combine(start_date, time.min, zone),
            end=datetime.combine(end_date + timedelta(days=1), time.min, zone),
        )

    def test_one_sided_briefing_bounds_build_daily_segments(self):
        zone = ZoneInfo("America/New_York")
        window = self._briefing_window(date(2030, 1, 7), date(2030, 1, 8), zone)
        cases = (
            ("14:00", None, (14, 0), (0, 0), "after 2:00 PM each day"),
            (None, "12:00", (0, 0), (12, 0), "before 12:00 PM each day"),
            ("00:00", None, (0, 0), (0, 0), "after 12:00 AM each day"),
        )
        for daily_start, daily_end, start_clock, end_clock, heading in cases:
            with self.subTest(start=daily_start, end=daily_end):
                request = briefing.request_for_window(window, daily_start, daily_end)
                self.assertEqual(len(request.allowed_segments), 2)
                for segment_start, segment_end in request.allowed_segments:
                    self.assertEqual(
                        (segment_start.hour, segment_start.minute),
                        start_clock,
                    )
                    self.assertEqual(
                        (segment_end.hour, segment_end.minute),
                        end_clock,
                    )
                    self.assertEqual(segment_end.date(), segment_start.date() + (
                        timedelta(days=1) if end_clock == (0, 0) else timedelta()
                    ))
                rendered = briefing.format_briefing(
                    request,
                    CalendarPage((), False),
                    zone.key,
                    "Your",
                )
                self.assertIn(heading, rendered)
                self.assertIn("No events in this time window.", rendered)

    def test_briefing_bounds_reject_invalid_and_dst_boundaries(self):
        zone = ZoneInfo("America/New_York")
        normal = self._briefing_window(date(2030, 1, 7), date(2030, 1, 7), zone)
        for daily_start, daily_end in (
            (None, "00:00"),
            ("17:00", "09:00"),
            ("09:00", "09:00"),
        ):
            with self.subTest(start=daily_start, end=daily_end):
                with self.assertRaises(ValueError):
                    briefing.request_for_window(normal, daily_start, daily_end)
        for value_date, daily_start, daily_end in (
            (date(2027, 3, 14), "02:30", None),
            (date(2027, 11, 7), None, "01:30"),
        ):
            with self.subTest(date=value_date, start=daily_start, end=daily_end):
                window = self._briefing_window(value_date, value_date, zone)
                with self.assertRaises(ValueError):
                    briefing.request_for_window(window, daily_start, daily_end)
        clarification = app._store_calendar_clarification(
            onboarding.BriefingProposal(
                intent="get_briefing",
                start_date=date(2030, 1, 7),
                end_date=date(2030, 1, 7),
                daily_end_time="00:00",
            )
        )
        self.assertEqual(clarification[1], "briefing_time_window_unsupported")
        self.assertIn('Try an "after" time', clarification[0])

    def test_one_sided_briefing_preserves_past_and_date_limit(self):
        zone = ZoneInfo("America/New_York")
        today = briefing.request_for_selection(
            DateSelection(
                kind=DateKind.EXPLICIT_DATE,
                year=2030,
                month=1,
                day=7,
            ),
            datetime(2030, 1, 7, 20, tzinfo=zone),
            zone,
            daily_start_time="14:00",
        )
        self.assertEqual(today.allowed_segments[0][0].hour, 14)
        rendered = briefing.format_briefing(
            today,
            CalendarPage(
                (
                    CalendarEvent(
                        title="Before",
                        start=datetime(2030, 1, 7, 13, tzinfo=zone),
                        end=datetime(2030, 1, 7, 13, 30, tzinfo=zone),
                        location=None,
                        is_all_day=False,
                        is_cancelled=False,
                        show_as="busy",
                        event_type="singleInstance",
                        is_private=False,
                    ),
                    CalendarEvent(
                        title="After",
                        start=datetime(2030, 1, 7, 15, tzinfo=zone),
                        end=datetime(2030, 1, 7, 15, 30, tzinfo=zone),
                        location=None,
                        is_all_day=False,
                        is_cancelled=False,
                        show_as="busy",
                        event_type="singleInstance",
                        is_private=False,
                    ),
                ),
                False,
            ),
            zone.key,
            "Your",
        )
        self.assertIn("after 2:00 PM", rendered)
        self.assertNotIn("after 2:00 PM each day", rendered)
        self.assertNotIn("Before", rendered)
        self.assertIn("After", rendered)
        selection = DateSelection(
            kind=DateKind.EXPLICIT_RANGE,
            year=2030,
            month=1,
            day=1,
            end_year=2030,
            end_month=1,
            end_day=31,
        )
        request = briefing.request_for_selection(
            selection,
            datetime(2029, 12, 1, tzinfo=zone),
            zone,
            daily_end_time="12:00",
        )
        self.assertEqual(len(request.allowed_segments), 31)
        with self.assertRaises(DateWindowTooWideError):
            briefing.request_for_selection(
                selection.model_copy(update={"end_month": 2, "end_day": 1}),
                datetime(2029, 12, 1, tzinfo=zone),
                zone,
                daily_end_time="12:00",
            )

    def test_paired_and_whole_day_briefings_are_unchanged(self):
        zone = ZoneInfo("America/New_York")
        window = self._briefing_window(date(2030, 1, 7), date(2030, 1, 7), zone)
        paired = briefing.request_for_window(window, "09:00", "17:00")
        midnight_end = briefing.request_for_window(window, "18:00", "00:00")
        whole_day = briefing.request_for_window(window)
        self.assertEqual(
            (paired.allowed_segments[0][0].hour, paired.allowed_segments[0][1].hour),
            (9, 17),
        )
        self.assertEqual(
            (
                midnight_end.allowed_segments[0][0].hour,
                midnight_end.allowed_segments[0][1].hour,
                midnight_end.allowed_segments[0][1].date(),
            ),
            (18, 0, date(2030, 1, 8)),
        )
        self.assertEqual(whole_day.allowed_segments, ((window.start, window.end),))
        self.assertIn(
            "No events scheduled.",
            briefing.format_briefing(
                whole_day,
                CalendarPage((), False),
                zone.key,
                "Your",
            ),
        )

    def test_briefing_continuous_and_daily_bounds_cannot_mix(self):
        with self.assertRaises(ValueError):
            onboarding.BriefingProposal(
                intent="get_briefing",
                start_date=date(2030, 1, 7),
                end_date=date(2030, 1, 7),
                window_start_time="09:00",
                window_end_time="10:00",
                daily_start_time="09:00",
            )

    def test_availability_before_midnight_behavior_is_unchanged(self):
        zone = ZoneInfo("America/New_York")
        window = self._briefing_window(date(2030, 1, 7), date(2030, 1, 7), zone)
        segments = availability.search_segments(
            window,
            availability.WorkingHours(),
            availability.RequestTimeBound(
                kind=availability.RequestTimeBoundKind.BEFORE,
                value="00:00",
            ),
        )
        self.assertEqual(segments, ((window.start, window.end),))

    async def test_preview_then_approval_creates_one_meeting(self):
        h = self.harness
        await h.preview()
        self.assertEqual(h.calendar.calls, [])
        self.assertIn("Meeting preview", h.sent[-1].text)
        self.assertEqual(h.sent[-1].text_format, "xml")
        pending = (await h.read_state())["event_create"]
        self.assertTrue(pending["delivery_verified"])
        self.assertIsNotNone(pending["preview_delivered_at"])
        await h.approve()
        self.assertEqual(len(h.calendar.calls), 1)
        path, payload = h.calendar.calls[0]
        self.assertEqual(path, f"/users/{MANAGER}/calendar/events")
        self.assertEqual(payload, {
            "subject": "Coffee",
            "start": {"dateTime": "2030-01-08T10:00:00", "timeZone": "UTC"},
            "end": {"dateTime": "2030-01-08T10:30:00", "timeZone": "UTC"},
            "attendees": [{"emailAddress": {"address": "person@example.com"}, "type": "required"}],
            "transactionId": pending["transaction_id"],
        })
        self.assertIn("Created **Coffee**", h.sent[-1].text)
        saved = (await h.read_state())["event_create"]
        self.assertEqual(saved["status"], "created")
        self.assertEqual(saved["event_id"], "test-created-event")
        h.interpreter.interpret.assert_awaited_once()

    async def test_pending_create_fragments_replace_complete_preview(self):
        h = self.harness
        await h.preview()
        cases = (
            (
                "make it a Teams meeting",
                onboarding.CalendarWriteProposal(
                    intent="calendar_write",
                    uses_pending_preview=True,
                    start_date_from_pending_preview=True,
                    event_subject="Coffee",
                    start_date=date(2030, 1, 8),
                    event_start_time="10:00",
                    duration_minutes=30,
                    required_attendee_emails=["person@example.com"],
                    invite_requested=True,
                    teams_meeting=True,
                    recurrence="none",
                ),
                "<strong>Teams Meeting:</strong> Yes",
            ),
            (
                "make it 9 to 10",
                onboarding.CalendarWriteProposal(
                    intent="calendar_write",
                    uses_pending_preview=True,
                    start_date_from_pending_preview=True,
                    event_subject="Coffee",
                    start_date=date(2030, 1, 8),
                    event_start_time="09:00",
                    event_end_time="10:00",
                    event_end_day_offset=0,
                    required_attendee_emails=["person@example.com"],
                    invite_requested=True,
                    teams_meeting=True,
                    recurrence="none",
                ),
                "60 minutes",
            ),
            (
                "add second@example.test as an attendee",
                onboarding.CalendarWriteProposal(
                    intent="calendar_write",
                    uses_pending_preview=True,
                    start_date_from_pending_preview=True,
                    event_subject="Coffee",
                    start_date=date(2030, 1, 8),
                    event_start_time="09:00",
                    event_end_time="10:00",
                    event_end_day_offset=0,
                    required_attendee_emails=[
                        "person@example.com",
                        "second@example.test",
                    ],
                    invite_requested=True,
                    teams_meeting=True,
                    recurrence="none",
                ),
                "person@example.com, second@example.test",
            ),
            (
                "change the title to Focus",
                onboarding.CalendarWriteProposal(
                    intent="calendar_write",
                    uses_pending_preview=True,
                    start_date_from_pending_preview=True,
                    event_subject="Focus",
                    start_date=date(2030, 1, 8),
                    event_start_time="09:00",
                    event_end_time="10:00",
                    event_end_day_offset=0,
                    required_attendee_emails=[
                        "person@example.com",
                        "second@example.test",
                    ],
                    invite_requested=True,
                    teams_meeting=True,
                    recurrence="none",
                ),
                "<strong>Title:</strong> Focus",
            ),
        )
        for text, proposal, expected in cases:
            h.interpreter.interpret.reset_mock()
            h.interpreter.interpret.return_value = proposal
            await h.message(text, timestamp=h.now)
            self.assertIn(expected, h.sent[-1].text)
            context = h.interpreter.interpret.await_args.kwargs[
                "pending_meeting_preview"
            ]
            self.assertIsNotNone(context)
            self.assertEqual(context["event_subject"], "Coffee")
        h.interpreter.interpret.return_value = onboarding.ElseProposal(
            intent="else",
            answer="Okay.",
            presentation="plain",
        )
        await h.message("thanks", timestamp=h.now)
        context = h.interpreter.interpret.await_args.kwargs[
            "pending_meeting_preview"
        ]
        self.assertEqual(context["event_end_time"], "10:00")
        self.assertEqual(context["event_end_day_offset"], 0)
        self.assertIsNone(context["duration_minutes"])
        self.assertIn(
            "second@example.test",
            (await h.read_state())["event_create"]["required_attendee_emails"],
        )
        with self.assertRaises(onboarding.InterpretationError):
            onboarding.admit_proposal(
                "add second@example.test as an attendee",
                proposal.model_copy(
                    update={
                        "required_attendee_emails": [
                            "invented@example.test",
                            "second@example.test",
                        ]
                    }
                ),
                pending_meeting_preview={
                    "required_attendee_emails": ["person@example.com"],
                },
            )

    async def test_weekly_pending_preview_context_and_fallback_are_stable(self):
        h = self.harness
        h.interpreter.interpret.return_value = onboarding.CalendarWriteProposal(
            intent="calendar_write",
            event_subject="Weekly sync",
            start_date=date(2030, 1, 11),
            event_start_time="10:00",
            duration_minutes=30,
            required_attendee_emails=[],
            invite_requested=False,
            teams_meeting=False,
            recurrence="weekly",
            recurrence_weekdays=["friday"],
        )
        await h.message(
            "Schedule Weekly sync every Friday at 10 AM for 30 minutes.",
            timestamp=h.now,
        )
        h.interpreter.interpret.return_value = onboarding.admit_proposal(
            "make it Thursdays instead",
            onboarding.CalendarWriteProposal(
                intent="calendar_write",
                uses_pending_preview=True,
                event_subject="Weekly sync",
                start_date=None,
                event_start_time="10:00",
                duration_minutes=30,
                required_attendee_emails=[],
                invite_requested=False,
                teams_meeting=False,
                recurrence="weekly",
                recurrence_weekdays=["thursday"],
            ),
            pending_meeting_preview={
                "event_subject": "Weekly sync",
                "start_date": "2030-01-11",
                "event_start_time": "10:00",
                "duration_minutes": 30,
                "required_attendee_emails": [],
                "recurrence": "weekly",
                "recurrence_weekdays": ["friday"],
            },
        )
        await h.message("make it Thursdays instead", timestamp=h.now)
        self.assertIn("Every Thursday; no end date", h.sent[-1].text)
        self.assertIn("January 17, 2030", h.sent[-1].text)
        h.interpreter.interpret.side_effect = onboarding.InterpretationError(
            "calendar_write_preview_edit_rejected"
        )
        await h.message("change its location", timestamp=h.now)
        context = h.interpreter.interpret.await_args.kwargs[
            "pending_meeting_preview"
        ]
        self.assertEqual(context["duration_minutes"], 30)
        self.assertEqual(context["recurrence_weekdays"], ["thursday"])
        self.assertIn("repeating every Thursday", h.sent[-1].text)

    async def test_last_meeting_add_attendee_preserves_current_attendees(self):
        h = self.harness
        await h.create_meeting()
        h.interpreter.interpret.return_value = onboarding.ElseProposal(
            intent="else", answer="Okay.", presentation="plain",
        )
        await h.message("thanks", timestamp=h.now)
        self.assertIsNotNone((await h.read_state())["last_meeting"])

        await h.propose_change(
            onboarding.CalendarModifyProposal(
                intent="calendar_modify",
                action="add_attendee",
                target="last",
                attendee_email="second@example.test",
            ),
            "add second@example.test",
        )
        self.assertIn("Assumed meeting", h.sent[-1].text)
        self.assertEqual(h.calendar.mutation_calls[-1][0], "get")
        await h.approve_change()
        updates = [
            call for call in h.calendar.mutation_calls if call[0] == "update"
        ]
        self.assertEqual(len(updates), 1)
        self.assertEqual(
            updates[0][3]["attendees"],
            [
                {
                    "emailAddress": {"address": "person@example.com"},
                    "type": "required",
                },
                {
                    "emailAddress": {"address": "second@example.test"},
                    "type": "required",
                },
            ],
        )
        self.assertIn("Delivery to attendees was not verified", h.sent[-1].text)
        self.assertEqual(
            (await h.read_state())["last_meeting"]["required_attendee_emails"],
            ["person@example.com", "second@example.test"],
        )

    async def test_remove_attendee_preserves_other_attendee_payloads(self):
        h = self.harness
        await h.create_meeting()
        event = h.calendar.events["test-created-event"]
        h.calendar.events[event.event_id] = MutableCalendarEvent(
            **{
                **event.__dict__,
                "attendees": (
                    EventAttendee(
                        email_address={
                            "address": "person@example.com",
                            "name": "Person",
                        },
                        attendee_type="required",
                    ),
                    EventAttendee(
                        email_address={
                            "address": "optional@example.test",
                            "name": "Optional Person",
                        },
                        attendee_type="optional",
                    ),
                ),
            }
        )
        await h.propose_change(
            onboarding.CalendarModifyProposal(
                intent="calendar_modify",
                action="remove_attendee",
                target="last",
                attendee_email="PERSON@example.com",
            ),
            "remove PERSON@example.com from that meeting",
        )
        self.assertIn("Remove attendee", h.sent[-1].text)
        self.assertIn(
            "Resulting attendees:</strong> optional@example.test",
            h.sent[-1].text,
        )
        self.assertNotIn(
            "Resulting attendees:</strong> person@example.com",
            h.sent[-1].text,
        )
        await h.approve_change()
        update = next(
            call for call in h.calendar.mutation_calls if call[0] == "update"
        )
        self.assertEqual(
            update[3]["attendees"],
            [
                {
                    "emailAddress": {
                        "address": "optional@example.test",
                        "name": "Optional Person",
                    },
                    "type": "optional",
                }
            ],
        )
        self.assertEqual(
            (await h.read_state())["last_meeting"]["required_attendee_emails"],
            ["optional@example.test"],
        )

    async def test_named_meeting_change_uses_date_qualifier(self):
        h = self.harness
        for index in (1, 2):
            h.calendar.events[f"fox-{index}"] = MutableCalendarEvent(
                event_id=f"fox-{index}",
                subject="Fox Review",
                start=NOW + timedelta(days=index),
                end=NOW + timedelta(days=index, minutes=30),
                timezone_name="UTC",
                attendees=(),
                is_organizer=True,
                is_cancelled=False,
                event_type="singleInstance",
                etag=f'"fox-{index}"',
            )
        await h.propose_change(
            onboarding.CalendarModifyProposal(
                intent="calendar_modify",
                action="cancel",
                target="last",
                subject_hint="Fox Review",
                start_date=date(2030, 1, 9),
                end_date=date(2030, 1, 9),
            ),
            "cancel the Fox Review meeting on January 9",
        )
        self.assertIn("Cancellation preview", h.sent[-1].text)
        self.assertNotIn("Upcoming meetings", h.sent[-1].text)
        search = next(
            call for call in h.calendar.mutation_calls if call[0] == "search"
        )
        self.assertEqual(search[1].date(), date(2030, 1, 9))
        self.assertEqual(search[2].date(), date(2030, 1, 10))

        h.calendar.mutation_calls.clear()
        await h.propose_change(
            onboarding.CalendarModifyProposal(
                intent="calendar_modify",
                action="move",
                target="last",
                subject_hint="Fox Review",
                move_start_date=date(2030, 1, 12),
                move_start_time="15:00",
            ),
            "move Fox Review to January 12 at 3 PM",
        )
        search = next(
            call for call in h.calendar.mutation_calls if call[0] == "search"
        )
        self.assertEqual(search[1].date(), NOW.date())
        self.assertEqual(
            search[2].date(),
            NOW.date() + timedelta(days=31),
        )

    async def test_named_meeting_change_lists_duplicates_and_never_falls_back(self):
        h = self.harness
        await h.create_meeting()
        for index in (1, 2):
            h.calendar.events[f"fox-review-{index}"] = MutableCalendarEvent(
                event_id=f"fox-review-{index}",
                subject="Fox Review",
                start=NOW + timedelta(days=index + 1),
                end=NOW + timedelta(days=index + 1, minutes=30),
                timezone_name="UTC",
                attendees=(
                    EventAttendee(
                        email_address={"address": "person@example.test"},
                        attendee_type="required",
                    ),
                ),
                is_organizer=True,
                is_cancelled=False,
                event_type="singleInstance",
                etag=f'"fox-etag-{index}"',
            )

        await h.propose_change(
            onboarding.CalendarModifyProposal(
                intent="calendar_modify",
                action="remove_attendee",
                target="last",
                subject_hint="Fox Review",
                attendee_email="person@example.test",
            ),
            "remove person@example.test from Fox Review meeting",
        )

        saved = await h.read_state()
        self.assertIn("Upcoming meetings", h.sent[-1].text)
        self.assertEqual(h.sent[-1].text.count("Fox Review"), 2)
        self.assertIn(
            "Try: <strong>Remove person@example.test from 2.</strong>",
            h.sent[-1].text,
        )
        self.assertNotIn("remember", h.sent[-1].text)
        self.assertEqual(h.sent[-1].text_format, "xml")
        self.assertIsNone(saved["event_change"])
        self.assertEqual(saved["last_meeting"]["subject"], "Coffee")
        self.assertEqual(len(saved["meeting_search"]["candidates"]), 2)

        with patch.object(app, "send_reply", AsyncMock(return_value=False)):
            await h.propose_change(
                onboarding.CalendarModifyProposal(
                    intent="calendar_modify",
                    action="cancel",
                    target="last",
                    subject_hint="Fox Review",
                ),
                "cancel the Fox Review meeting",
            )
        self.assertIsNone((await h.read_state())["meeting_search"])

        for action in ("cancel", "move", "add_attendee", "remove_attendee"):
            with self.subTest(action=action):
                attendee_email = (
                    "person@example.test"
                    if action in {"add_attendee", "remove_attendee"}
                    else None
                )
                await h.propose_change(
                    onboarding.CalendarModifyProposal(
                        intent="calendar_modify",
                        action=action,
                        target="last",
                        subject_hint="Missing Review",
                        attendee_email=attendee_email,
                        shift_minutes=30 if action == "move" else None,
                    ),
                    (
                        f"{action} Missing Review meeting"
                        + (
                            " person@example.test"
                            if attendee_email is not None
                            else ""
                        )
                    ),
                )

                saved = await h.read_state()
                self.assertEqual(
                    h.sent[-1].text,
                    'I found no changeable upcoming meeting titled "Missing Review" '
                    "in the next 31 days.",
                )
                self.assertIsNone(saved["event_change"])
                self.assertEqual(saved["last_meeting"]["subject"], "Coffee")
                self.assertIsNone(saved["meeting_search"])

        h = CalendarHarness()
        await h.initialize()
        h.calendar.events["fox-review"] = MutableCalendarEvent(
            event_id="fox-review",
            subject="Fox Review",
            start=NOW + timedelta(days=2),
            end=NOW + timedelta(days=2, minutes=30),
            timezone_name="UTC",
            attendees=(),
            is_organizer=True,
            is_cancelled=False,
            event_type="singleInstance",
            etag='"fox-etag"',
        )
        h.calendar.search_incomplete = True
        await h.propose_change(
            onboarding.CalendarModifyProposal(
                intent="calendar_modify",
                action="cancel",
                target="last",
                subject_hint="Fox Review",
            ),
            "cancel the Fox Review meeting",
        )
        self.assertIsNone((await h.read_state())["event_change"])
        self.assertTrue((await h.read_state())["meeting_search"]["incomplete"])

        h = CalendarHarness()
        await h.initialize()
        await h.propose_change(
            onboarding.CalendarFindProposal(intent="calendar_find"),
            "show my upcoming meetings",
        )
        self.assertEqual(
            h.sent[-1].text,
            "I found no eligible upcoming meetings in that window.",
        )

    async def test_meeting_details_supports_unique_numbered_and_remembered_targets(self):
        h = self.harness
        h.calendar.events["hello-world"] = MutableCalendarEvent(
            event_id="hello-world",
            subject="Hello World",
            start=NOW + timedelta(hours=2),
            end=NOW + timedelta(hours=2, minutes=45),
            timezone_name="UTC",
            attendees=(
                EventAttendee(
                    email_address={"address": "person@example.test"},
                    attendee_type="required",
                ),
            ),
            is_organizer=True,
            is_cancelled=False,
            event_type="singleInstance",
            etag='"hello-etag"',
            description="Discuss the launch.",
            location="Room 42",
            teams_meeting=True,
            recurrence_weekdays=("friday",),
        )

        await h.propose_change(
            onboarding.CalendarDetailsProposal(
                intent="calendar_details",
                target="last",
                subject_hint="Hello World",
                start_date=NOW.date(),
                end_date=NOW.date(),
            ),
            "show me details about today's Hello World meeting",
        )
        details = h.sent[-1]
        self.assertEqual(details.text_format, "xml")
        self.assertIn("<strong>Meeting details</strong>", details.text)
        self.assertNotIn("Upcoming meetings", details.text)
        self.assertIn("<strong>Title:</strong> Hello World", details.text)
        self.assertIn("45 minutes", details.text)
        self.assertIn("person@example.test", details.text)
        self.assertIn("<strong>Teams Meeting:</strong> Yes", details.text)
        self.assertIn("<strong>Location:</strong> Room 42", details.text)
        self.assertIn(
            "<strong>Description:</strong> Discuss the launch.",
            details.text,
        )
        self.assertIn(
            "<strong>Repeats:</strong> Every Friday; no end date",
            details.text,
        )
        self.assertNotIn("Approve", details.text)
        self.assertEqual(
            (await h.read_state())["last_meeting"]["event_id"],
            "hello-world",
        )

        await h.propose_change(
            onboarding.CalendarFindProposal(
                intent="calendar_find",
                keyword="hello world",
            ),
            "find Hello World",
        )
        await h.propose_change(
            onboarding.CalendarDetailsProposal(
                intent="calendar_details",
                target="last",
                selection_number=1,
            ),
            "show details for 1",
        )
        self.assertIn("<strong>Meeting details</strong>", h.sent[-1].text)
        self.assertNotIn("Upcoming meetings", h.sent[-1].text)

        await h.propose_change(
            onboarding.CalendarDetailsProposal(
                intent="calendar_details",
                target="last",
            ),
            "what are the details for that meeting",
        )
        self.assertIn("<strong>Title:</strong> Hello World", h.sent[-1].text)
        self.assertFalse(
            any(
                call[0] in {"update", "cancel"}
                for call in h.calendar.mutation_calls
            )
        )

    def test_meeting_details_description_hides_invite_boilerplate(self):
        english = (
            "Microsoft Teams meeting Join: "
            "https://teams.microsoft.com/l/meetup-join/example Passcode: 123 "
            "https://teams.microsoft.com/meetingOptions/example"
        )
        non_english = (
            "Microsoft Teams 会議 参加: "
            "https://teams.microsoft.com/meet/example"
        )
        organizer = (
            "Discuss the launch. Microsoft Teams meeting Join: "
            "https://aka.ms/JoinTeamsMeeting"
        )
        divider = "Keep this note " + ("_" * 10) + " invite details"
        self.assertIsNone(app._details_description(english))
        self.assertIsNone(app._details_description(non_english))
        self.assertEqual(
            app._details_description(organizer),
            "Discuss the launch.",
        )
        self.assertEqual(
            app._details_description(divider),
            "Keep this note",
        )
        self.assertEqual(
            app._details_description("x" * 400),
            "x" * 300,
        )
        self.assertEqual(
            app._details_description(
                "Organizer note https://contoso.example/agenda invite footer"
            ),
            "Organizer note",
        )

    async def test_find_and_pick_upcoming_meeting_sets_remembered_target(self):
        h = self.harness
        h.calendar.events["planning-1"] = MutableCalendarEvent(
            event_id="planning-1",
            subject="Quarterly Planning",
            start=NOW + timedelta(days=2),
            end=NOW + timedelta(days=2, minutes=45),
            timezone_name="UTC",
            attendees=(
                EventAttendee(
                    email_address={"address": "person@example.test"},
                    attendee_type="required",
                ),
            ),
            is_organizer=True,
            is_cancelled=False,
            event_type="singleInstance",
            etag='"planning-etag"',
        )
        await h.propose_change(
            onboarding.CalendarFindProposal(
                intent="calendar_find",
                keyword="planning",
            ),
            "find my upcoming planning meetings",
        )
        self.assertIn("Upcoming meetings", h.sent[-1].text)
        self.assertIn("Quarterly Planning", h.sent[-1].text)
        self.assertIn("<ol><li>Quarterly Planning", h.sent[-1].text)
        self.assertNotIn("<strong>1.</strong>", h.sent[-1].text)
        self.assertNotIn("remember", h.sent[-1].text)
        self.assertEqual(h.sent[-1].text_format, "xml")
        saved = await h.read_state()
        self.assertEqual(
            saved["meeting_search"]["candidates"][0]["event_id"],
            "planning-1",
        )

        await h.propose_change(
            onboarding.CalendarPickProposal(
                intent="calendar_pick",
                selection_number=1,
            ),
            "1",
        )
        saved = await h.read_state()
        self.assertEqual(saved["last_meeting"]["event_id"], "planning-1")
        self.assertIsNone(saved["meeting_search"])
        self.assertIn('refer to "that meeting"', h.sent[-1].text)

        await h.propose_change(
            onboarding.CalendarModifyProposal(
                intent="calendar_modify",
                action="remove_attendee",
                target="last",
                attendee_email="person@example.test",
            ),
            "remove person@example.test from that meeting",
        )
        self.assertIn("Quarterly Planning", h.sent[-1].text)

    async def test_meeting_picker_rejects_out_of_range_and_expired_results(self):
        h = self.harness
        h.calendar.events["meeting-1"] = MutableCalendarEvent(
            event_id="meeting-1",
            subject="One",
            start=NOW + timedelta(days=1),
            end=NOW + timedelta(days=1, minutes=30),
            timezone_name="UTC",
            attendees=(),
            is_organizer=True,
            is_cancelled=False,
            event_type="singleInstance",
            etag='"etag"',
        )
        await h.propose_change(
            onboarding.CalendarFindProposal(intent="calendar_find"),
            "find upcoming meetings",
        )
        await h.propose_change(
            onboarding.CalendarPickProposal(
                intent="calendar_pick",
                selection_number=5,
            ),
            "5",
        )
        self.assertEqual(
            h.sent[-1].text,
            "There is only 1 meeting in this list. Use "
            "<strong>1</strong> or <strong>first</strong> to identify it.",
        )
        self.assertEqual(h.sent[-1].text_format, "xml")
        saved = await h.read_state()
        self.assertIsNotNone(saved["meeting_search"])
        self.assertIsNone(saved["event_change"])

        h.now += onboarding.PENDING_TTL
        await h.propose_change(
            onboarding.CalendarPickProposal(
                intent="calendar_pick",
                selection_number=1,
            ),
            "1",
        )
        self.assertEqual(
            h.sent[-1].text,
            "That numbered meeting list expired. Try: "
            "<strong>find my upcoming meetings</strong> first.",
        )
        self.assertEqual(h.sent[-1].text_format, "xml")
        self.assertIsNone((await h.read_state())["meeting_search"])

        proposal = onboarding.CalendarPickProposal(
            intent="calendar_pick",
            selection_number=1,
        )
        self.assertEqual(onboarding.admit_proposal("2", proposal), proposal)

        h.interpreter.interpret.return_value = onboarding.CalendarFindProposal(
            intent="calendar_find",
        )
        with patch.object(app, "send_reply", AsyncMock(return_value=False)):
            await h.message("find upcoming meetings", timestamp=h.now)
        self.assertIsNone((await h.read_state())["meeting_search"])

    async def test_numbered_meeting_change_selects_and_previews_move_or_cancel(self):
        cases = (
            ("move", "move 1 to 2 pm tomorrow", "14:00"),
            ("cancel", "cancel 1", None),
        )
        for action, source_text, move_start_time in cases:
            with self.subTest(action=action, source_text=source_text):
                h = CalendarHarness()
                await h.initialize()
                h.calendar.events["meeting-1"] = MutableCalendarEvent(
                    event_id="meeting-1",
                    subject="Planning",
                    start=NOW + timedelta(days=1),
                    end=NOW + timedelta(days=1, minutes=30),
                    timezone_name="UTC",
                    attendees=(),
                    is_organizer=True,
                    is_cancelled=False,
                    event_type="singleInstance",
                    etag='"etag"',
                )
                await h.propose_change(
                    onboarding.CalendarFindProposal(intent="calendar_find"),
                    "find upcoming meetings",
                )
                proposal = onboarding.CalendarModifyProposal(
                    intent="calendar_modify",
                    action=action,
                    target="last",
                    selection_number=1,
                    **(
                        {
                            "move_start_date": (NOW + timedelta(days=1)).date(),
                            "move_start_time": move_start_time,
                        }
                        if action == "move"
                        else {}
                    ),
                )
                self.assertEqual(
                    onboarding.admit_proposal(source_text, proposal),
                    proposal,
                )
                await h.propose_change(
                    proposal,
                    source_text,
                )
                saved = await h.read_state()
                self.assertEqual(saved["last_meeting"]["event_id"], "meeting-1")
                self.assertIsNone(saved["meeting_search"])
                self.assertEqual(saved["event_change"]["event_id"], "meeting-1")
                self.assertIn("Assumed meeting:</strong> Planning", h.sent[-1].text)
                self.assertIn(
                    (
                        "Approve This Change"
                        if action == "move"
                        else "Approve Cancellation"
                    ),
                    h.sent[-1].text,
                )

    async def test_numbered_change_refuses_out_of_range_instead_of_using_remembered(self):
        h = self.harness
        for index, subject in ((1, "One"), (2, "Two")):
            h.calendar.events[f"meeting-{index}"] = MutableCalendarEvent(
                event_id=f"meeting-{index}",
                subject=subject,
                start=NOW + timedelta(days=index),
                end=NOW + timedelta(days=index, minutes=30),
                timezone_name="UTC",
                attendees=(),
                is_organizer=True,
                is_cancelled=False,
                event_type="singleInstance",
                etag=f'"etag-{index}"',
            )
        await h.propose_change(
            onboarding.CalendarFindProposal(intent="calendar_find"),
            "find upcoming meetings",
        )
        await h.propose_change(
            onboarding.CalendarModifyProposal(
                intent="calendar_modify",
                action="cancel",
                target="last",
                selection_number=2,
            ),
            "cancel 2",
        )
        self.assertIn("Assumed meeting:</strong> Two", h.sent[-1].text)

        await h.propose_change(
            onboarding.CalendarFindProposal(intent="calendar_find"),
            "find upcoming meetings",
        )
        for selection_number, source_text in (
            (3, "move the third one to 11:45 pm tomorrow"),
            (9, "move 9 to 11:45 pm tomorrow"),
        ):
            proposal = onboarding.CalendarModifyProposal(
                intent="calendar_modify",
                action="move",
                target="last",
                selection_number=selection_number,
                move_start_date=(NOW + timedelta(days=1)).date(),
                move_start_time="23:45",
            )
            self.assertEqual(
                onboarding.admit_proposal(source_text, proposal),
                proposal,
            )
            await h.propose_change(proposal, source_text)

            saved = await h.read_state()
            self.assertEqual(
                h.sent[-1].text,
                "There are only 2 meetings in this list. Choose an option from "
                "<strong>1</strong> to <strong>2</strong>.",
            )
            self.assertEqual(h.sent[-1].text_format, "xml")
            self.assertEqual(saved["last_meeting"]["event_id"], "meeting-2")
            self.assertIsNotNone(saved["meeting_search"])
            self.assertIsNone(saved["event_change"])

    async def test_meeting_search_excludes_ineligible_and_discloses_truncation(self):
        h = self.harness
        for index in range(6):
            h.calendar.events[f"meeting-{index}"] = MutableCalendarEvent(
                event_id=f"meeting-{index}",
                subject=f"Planning {index}",
                start=NOW + timedelta(days=1, hours=index),
                end=NOW + timedelta(days=1, hours=index, minutes=30),
                timezone_name="UTC",
                attendees=(),
                is_organizer=True,
                is_cancelled=False,
                event_type="singleInstance",
                etag=f'"etag-{index}"',
            )
        h.calendar.events["not-organizer"] = MutableCalendarEvent(
            event_id="not-organizer",
            subject="Planning guest",
            start=NOW + timedelta(days=1),
            end=NOW + timedelta(days=1, minutes=30),
            timezone_name="UTC",
            attendees=(),
            is_organizer=False,
            is_cancelled=False,
            event_type="singleInstance",
            etag='"guest-etag"',
        )
        h.calendar.search_incomplete = True
        await h.propose_change(
            onboarding.CalendarFindProposal(
                intent="calendar_find",
                keyword="planning",
            ),
            "find upcoming planning meetings",
        )
        saved = await h.read_state()
        self.assertEqual(len(saved["meeting_search"]["candidates"]), 5)
        self.assertNotIn(
            "not-organizer",
            {
                candidate["event_id"]
                for candidate in saved["meeting_search"]["candidates"]
            },
        )
        self.assertIn("Showing the first five eligible matches", h.sent[-1].text)
        self.assertIn("calendar returned a partial page", h.sent[-1].text)

        workiq = CalendarWorkIQ(SimpleNamespace())
        raw = {
            "id": "event-1",
            "subject": "Planning",
            "start": {"dateTime": "2030-01-08T18:00:00", "timeZone": "UTC"},
            "end": {"dateTime": "2030-01-08T18:30:00", "timeZone": "UTC"},
            "isOrganizer": True,
            "isCancelled": False,
            "type": "singleInstance",
        }
        malformed = {
            **raw,
            "id": "invalid-time",
            "start": {"dateTime": "not-a-date", "timeZone": "UTC"},
        }
        with patch.object(
            workiq,
            "_fetch_calendar_data",
            AsyncMock(return_value={"value": [raw, malformed]}),
        ):
            page = await workiq.upcoming_meetings(
                MANAGER,
                datetime(2030, 1, 8, tzinfo=timezone.utc),
                datetime(2030, 1, 9, tzinfo=timezone.utc),
                ZoneInfo("America/Los_Angeles"),
            )
        self.assertEqual(page.events[0].event_id, "event-1")
        self.assertTrue(page.incomplete)

    async def test_last_meeting_move_preserves_duration_and_cancel_clears_slot(self):
        h = self.harness
        await h.create_meeting()
        event = h.calendar.events["test-created-event"]
        event = MutableCalendarEvent(
            **{
                **event.__dict__,
                "attendees": tuple(
                    EventAttendee(
                        email_address={
                            "address": f"person{index}@example.test"
                        },
                        attendee_type="required",
                    )
                    for index in range(25)
                ),
            }
        )
        h.calendar.events[event.event_id] = event
        await h.propose_change(
            onboarding.CalendarModifyProposal(
                intent="calendar_modify",
                action="move",
                target="last",
                shift_minutes=60,
            ),
            "push that meeting back an hour",
        )
        await h.approve_change()
        update = next(
            call for call in h.calendar.mutation_calls if call[0] == "update"
        )
        self.assertEqual(update[3]["start"]["dateTime"], "2030-01-08T11:00:00")
        self.assertEqual(update[3]["start"]["timeZone"], "UTC")
        self.assertEqual(update[3]["end"]["dateTime"], "2030-01-08T11:30:00")
        remembered = (await h.read_state())["last_meeting"]
        self.assertEqual(remembered["start"], "2030-01-08T11:00:00Z")
        self.assertEqual(remembered["end"], "2030-01-08T11:30:00Z")
        self.assertEqual(len(remembered["required_attendee_emails"]), 20)
        self.assertEqual(
            (await h.read_state())["event_change"]["status"],
            "succeeded",
        )

        await h.propose_change(
            onboarding.CalendarModifyProposal(
                intent="calendar_modify",
                action="move",
                target="last",
                move_start_date=date(2030, 1, 8),
                move_start_time="22:00",
            ),
            "move that meeting to 10 pm tonight",
        )
        await h.approve_change()
        update = [
            call for call in h.calendar.mutation_calls if call[0] == "update"
        ][-1]
        self.assertEqual(update[3]["start"]["dateTime"], "2030-01-08T22:00:00")
        self.assertEqual(update[3]["end"]["dateTime"], "2030-01-08T22:30:00")

        await h.propose_change(
            onboarding.CalendarModifyProposal(
                intent="calendar_modify",
                action="cancel",
                target="last",
            ),
            "I no longer need the meeting, cancel it",
        )
        await h.approve_change("Approve Cancellation")
        self.assertEqual(
            [call[0] for call in h.calendar.mutation_calls].count("cancel"),
            1,
        )
        self.assertIsNone((await h.read_state())["last_meeting"])
        self.assertIn("Cancellation requested", h.sent[-1].text)

        await h.propose_change(
            onboarding.CalendarModifyProposal(
                intent="calendar_modify",
                action="cancel",
                target="last",
            ),
            "cancel that meeting",
        )
        self.assertIn("don't have a recent meeting", h.sent[-1].text)
        await h.calendar.cancel_event(
            MANAGER,
            "test-created-event",
            etag='"stale-etag"',
        )
        self.assertTrue(h.calendar.events["test-created-event"].is_cancelled)

    async def test_change_requires_exact_phrase_and_aborts_on_drift(self):
        h = self.harness
        await h.create_meeting()
        await h.propose_change(
            onboarding.CalendarModifyProposal(
                intent="calendar_modify",
                action="move",
                target="last",
                shift_minutes=60,
            ),
        )
        h.interpreter.interpret.return_value = onboarding.ElseProposal(
            intent="else",
            answer="Reply with exactly Approve This Change.",
            presentation="plain",
        )
        await h.approve_change("yes")
        self.assertFalse(any(
            call[0] == "update" for call in h.calendar.mutation_calls
        ))
        self.assertEqual(
            (await h.read_state())["event_change"]["status"],
            "awaiting_confirmation",
        )
        event = h.calendar.events["test-created-event"]
        h.calendar.events[event.event_id] = MutableCalendarEvent(
            **{**event.__dict__, "etag": '"external-change"'}
        )
        await h.approve_change()
        self.assertFalse(any(
            call[0] == "update" for call in h.calendar.mutation_calls
        ))
        self.assertIn("changed after the preview", h.sent[-1].text)
        self.assertIsNone((await h.read_state())["event_change"])

        h = CalendarHarness()
        await h.initialize()
        await h.create_meeting()
        await h.propose_change(
            onboarding.CalendarModifyProposal(
                intent="calendar_modify",
                action="move",
                target="last",
                move_start_date=date(2030, 1, 8),
                move_start_time="22:00",
            ),
            "move it to 10 pm tomorrow",
        )
        await h.propose_change(
            onboarding.CalendarModifyProposal(
                intent="calendar_modify",
                action="move",
                target="last",
                move_start_date=NOW.date(),
                move_start_time="10:00",
            ),
            "actually move it to 10 am today",
        )
        self.assertIsNone((await h.read_state())["event_change"])
        await h.approve_change()
        self.assertFalse(
            any(call[0] == "update" for call in h.calendar.mutation_calls)
        )

        h = CalendarHarness()
        await h.initialize()
        await h.create_meeting()
        await h.propose_change(
            onboarding.CalendarModifyProposal(
                intent="calendar_modify",
                action="cancel",
                target="last",
            ),
            "cancel that meeting",
        )
        h.interpreter.interpret.return_value = onboarding.CalendarWriteProposal(
            intent="calendar_write",
            event_subject="New meeting",
            start_date=date(2030, 1, 9),
            event_start_time="10:00",
            duration_minutes=30,
            required_attendee_emails=[],
            teams_meeting=False,
            recurrence="none",
        )
        await h.message(
            "Schedule New meeting Wednesday at 10 AM for 30 minutes.",
            timestamp=h.now,
        )
        await h.approve()
        self.assertIsNone((await h.read_state())["event_change"])
        await h.approve_change("Approve Cancellation")
        self.assertEqual(
            [call[0] for call in h.calendar.mutation_calls].count("cancel"),
            0,
        )

    async def test_change_412_and_unknown_outcomes_are_not_retried(self):
        for error, expected_status, expected_text in (
            (
                WorkIQError(412, "PreconditionFailed"),
                None,
                "changed during approval",
            ),
            (
                WorkIQError(0, "RequestTimeout"),
                "ambiguous",
                "won't retry it",
            ),
            (
                WorkIQError(408, "RequestTimeout"),
                "ambiguous",
                "won't retry it",
            ),
        ):
            with self.subTest(error=error.code):
                h = CalendarHarness()
                await h.initialize()
                await h.create_meeting()
                await h.propose_change(
                    onboarding.CalendarModifyProposal(
                        intent="calendar_modify",
                        action="move",
                        target="last",
                        shift_minutes=60,
                    ),
                )
                if error.status == 0:
                    await h.preview()
                original_update = h.calendar.update_event
                calls = 0

                async def fail_once(*args, **kwargs):
                    nonlocal calls
                    calls += 1
                    if calls == 1:
                        raise error
                    return await original_update(*args, **kwargs)

                h.calendar.update_event = fail_once
                await h.approve_change()
                self.assertEqual(calls, 1)
                self.assertIn(expected_text, h.sent[-1].text)
                saved = (await h.read_state())["event_change"]
                if expected_status is None:
                    self.assertIsNone(saved)
                else:
                    self.assertEqual(saved["status"], expected_status)
                    if error.status == 0:
                        create_calls = len(h.calendar.calls)
                        await h.approve()
                        self.assertEqual(len(h.calendar.calls), create_calls)
                        self.assertIn("won't retry it", h.sent[-1].text)
                        await h.preview()
                        self.assertEqual(len(h.calendar.calls), create_calls)
                        self.assertEqual(
                            (await h.read_state())["event_change"]["status"],
                            "ambiguous",
                        )
                    await h.approve_change()
                    self.assertEqual(calls, 1)
                    h.calendar.events["meeting-2"] = MutableCalendarEvent(
                        event_id="meeting-2",
                        subject="Planning",
                        start=NOW + timedelta(days=2),
                        end=NOW + timedelta(days=2, minutes=30),
                        timezone_name="UTC",
                        attendees=(),
                        is_organizer=True,
                        is_cancelled=False,
                        event_type="singleInstance",
                        etag='"etag-2"',
                    )
                    await h.propose_change(
                        onboarding.CalendarFindProposal(
                            intent="calendar_find",
                            keyword="planning",
                        ),
                        "find upcoming planning meetings",
                    )
                    await h.propose_change(
                        onboarding.CalendarPickProposal(
                            intent="calendar_pick",
                            selection_number=1,
                        ),
                        "1",
                    )
                    self.assertEqual(
                        (await h.read_state())["event_change"]["status"],
                        "ambiguous",
                    )
                    await h.propose_change(
                        onboarding.CalendarModifyProposal(
                            intent="calendar_modify",
                            action="move",
                            target="last",
                            shift_minutes=30,
                        ),
                        "move that meeting later by 30 minutes",
                    )
                    self.assertIn("won't retry it", h.sent[-1].text)

    async def test_change_refuses_missing_cancelled_recurring_past_and_nonorganizer(self):
        cases = (
            ("cancelled", {"is_cancelled": True}, "already cancelled", True),
            ("recurring", {"event_type": "seriesMaster"}, "one-time meetings", True),
            ("past", {"start": NOW - timedelta(hours=2), "end": NOW - timedelta(hours=1)}, "already started", False),
            ("not-organizer", {"is_organizer": False}, "organized by this calendar", False),
        )
        for label, changes, expected, clears in cases:
            with self.subTest(case=label):
                h = CalendarHarness()
                await h.initialize()
                await h.create_meeting()
                event = h.calendar.events["test-created-event"]
                h.calendar.events[event.event_id] = MutableCalendarEvent(
                    **{**event.__dict__, **changes}
                )
                await h.propose_change(
                    onboarding.CalendarModifyProposal(
                        intent="calendar_modify",
                        action="cancel",
                        target="last",
                    ),
                )
                self.assertIn(expected, h.sent[-1].text)
                self.assertEqual(
                    (await h.read_state())["last_meeting"] is None,
                    clears,
                )
        h = CalendarHarness()
        await h.initialize()
        state = await h.read_state()
        self.assertIsNone(state["last_meeting"])
        await h.propose_change(
            onboarding.CalendarModifyProposal(
                intent="calendar_modify",
                action="cancel",
                target="last",
            ),
        )
        self.assertIn("don't have a recent meeting", h.sent[-1].text)

        h = CalendarHarness()
        await h.initialize()
        await h.create_meeting()
        del h.calendar.events["test-created-event"]
        await h.propose_change(
            onboarding.CalendarModifyProposal(
                intent="calendar_modify",
                action="cancel",
                target="last",
            ),
        )
        self.assertIn("no longer available", h.sent[-1].text)
        self.assertIsNone((await h.read_state())["last_meeting"])

    async def test_workiq_event_mutation_contracts_use_etags_and_preserve_attendees(self):
        workiq = CalendarWorkIQ(SimpleNamespace())
        raw = {
            "id": "event-1",
            "subject": "Coffee",
            "start": {"dateTime": "2030-01-08T10:00:00", "timeZone": "UTC"},
            "end": {"dateTime": "2030-01-08T10:30:00", "timeZone": "UTC"},
            "attendees": [
                {
                    "emailAddress": {
                        "address": "person@example.com",
                        "name": "Person",
                    },
                    "type": "required",
                }
            ],
            "body": {
                "contentType": "html",
                "content": "<p>Discuss <strong>the launch</strong>.</p>",
            },
            "location": {"displayName": "Room 42"},
            "isOnlineMeeting": True,
            "recurrence": {
                "pattern": {
                    "type": "weekly",
                    "interval": 1,
                    "daysOfWeek": ["friday"],
                },
                "range": {
                    "type": "endDate",
                    "endDate": "2030-02-01",
                },
            },
            "isOrganizer": True,
            "isCancelled": False,
            "type": "singleInstance",
            "@odata.etag": '"etag-1"',
        }
        with patch.object(workiq, "_fetch_one", AsyncMock(return_value=raw)) as fetch:
            event = await workiq.get_event(MANAGER, "event-1", ZoneInfo("UTC"))
        self.assertEqual(event.attendees[0].payload(), raw["attendees"][0])
        self.assertEqual(event.etag, '"etag-1"')
        self.assertEqual(event.description, "Discuss the launch.")
        self.assertEqual(event.location, "Room 42")
        self.assertTrue(event.teams_meeting)
        self.assertEqual(event.recurrence_weekdays, ("friday",))
        self.assertEqual(event.recurrence_end_date, date(2030, 2, 1))
        self.assertTrue(event.is_recurring)
        self.assertNotIn("@odata.etag", fetch.await_args.args[0])
        self.assertIn("body,location,isOnlineMeeting,recurrence", fetch.await_args.args[0])

        with patch.object(
            workiq, "_call_write_tool", AsyncMock(return_value={})
        ) as mutation:
            await workiq.update_event(
                MANAGER,
                "event-1",
                etag=event.etag,
                payload={"attendees": [event.attendees[0].payload()]},
            )
            await workiq.cancel_event(MANAGER, "event-1", etag=event.etag)
        update_args = mutation.await_args_list[0].args[1]
        self.assertEqual(update_args["entityUrl"], f"/users/{MANAGER}/events/event-1")
        self.assertEqual(update_args["headers"], {"If-Match": '"etag-1"'})
        self.assertIn('"name":"Person"', update_args["jsonBody"])
        self.assertEqual(
            mutation.await_args_list[0].kwargs["accepted_statuses"],
            frozenset({200}),
        )
        cancel_args = mutation.await_args_list[1].args[1]
        self.assertEqual(
            cancel_args,
            {
                "actionUrl": f"/users/{MANAGER}/events/event-1/cancel",
                "jsonBody": '{"Comment":""}',
            },
        )
        self.assertEqual(
            mutation.await_args_list[1].kwargs["accepted_statuses"],
            frozenset({202}),
        )

        incomplete = (
            {key: value for key, value in raw.items() if key != "attendees"},
            {
                **raw,
                "attendees": [
                    {
                        "emailAddress": {"name": "Missing address"},
                        "type": "required",
                    }
                ],
            },
        )
        for snapshot in incomplete:
            with self.subTest(attendees=snapshot.get("attendees")):
                with patch.object(
                    workiq,
                    "_fetch_one",
                    AsyncMock(return_value=snapshot),
                ):
                    with self.assertRaises(WorkIQError):
                        await workiq.get_event(
                            MANAGER,
                            "event-1",
                            ZoneInfo("UTC"),
                        )

    async def test_event_reads_and_writes_validate_envelopes_without_scanning_event_data(self):
        attendees = [
            {
                "emailAddress": {"address": f"person{index}@example.com"},
                "type": "required",
            }
            for index in range(60)
        ]
        raw = {
            "id": "event-1",
            "subject": "Planning",
            "start": {"dateTime": "2030-01-08T10:00:00", "timeZone": "UTC"},
            "end": {"dateTime": "2030-01-08T10:30:00", "timeZone": "UTC"},
            "attendees": attendees,
            "isOrganizer": True,
            "type": "singleInstance",
            "@odata.etag": '"etag-1"',
        }

        def workiq_for(structured, texts=()):
            session = SimpleNamespace(
                call_tool=AsyncMock(
                    return_value=SimpleNamespace(
                        isError=False,
                        structuredContent=structured,
                        content=[
                            TextContent(type="text", text=text)
                            for text in texts
                        ],
                    )
                )
            )
            return CalendarWorkIQ(session)

        zone = ZoneInfo("UTC")
        fetched = await workiq_for(
            {"results": [{"statusCode": 200, "data": raw}]},
            ("Discuss how to investigate HTTP 403 errors.",),
        ).get_event(MANAGER, "event-1", zone)
        self.assertEqual(len(fetched.attendees), 60)
        self.assertFalse(fetched.is_private)
        private = await workiq_for(
            {
                "results": [
                    {
                        "statusCode": 200,
                        "data": {**raw, "sensitivity": "private"},
                    }
                ]
            }
        ).get_event(MANAGER, "event-1", zone)
        self.assertTrue(private.is_private)
        for conflict in (
            {"statusCode": 403, "error": {"code": "AccessDenied"}},
            {"error": {"code": "AccessDenied"}},
        ):
            with self.subTest(conflict=conflict):
                with self.assertRaises(WorkIQError):
                    await workiq_for(
                        {
                            **conflict,
                            "results": [{"statusCode": 200, "data": raw}],
                        }
                    ).get_event(MANAGER, "event-1", zone)
        with self.assertRaises(WorkIQError) as missing:
            await workiq_for(
                {
                    "results": [
                        {
                            "statusCode": 404,
                            "error": {"message": "gone"},
                        }
                    ]
                }
            ).get_event(MANAGER, "event-1", zone)
        self.assertEqual(missing.exception.status, 404)

        await workiq_for({"statusCode": 200, "data": raw}).update_event(
            MANAGER,
            "event-1",
            etag='"etag-1"',
            payload={"attendees": attendees},
        )
        with self.assertRaises(WorkIQError):
            await workiq_for(
                {
                    "statusCode": 200,
                    "data": {"error": {"code": "AccessDenied"}},
                }
            ).update_event(
                MANAGER,
                "event-1",
                etag='"etag-1"',
                payload={"subject": "Planning"},
            )

    async def test_private_meetings_are_not_listed_viewed_or_changed(self):
        h = self.harness
        base = {
            "start": NOW + timedelta(days=1),
            "end": NOW + timedelta(days=1, minutes=30),
            "timezone_name": "UTC",
            "attendees": (),
            "is_organizer": True,
            "is_cancelled": False,
            "event_type": "singleInstance",
            "etag": '"etag-1"',
        }
        private = MutableCalendarEvent(
            event_id="private-1",
            subject="Secret planning",
            is_private=True,
            **base,
        )
        h.calendar.events[private.event_id] = private
        await h.propose_change(
            onboarding.CalendarFindProposal(
                intent="calendar_find",
                keyword="secret",
            ),
            "find secret meetings",
        )
        self.assertNotIn("Secret", h.sent[-1].text)
        self.assertIsNone((await h.read_state())["meeting_search"])
        for check in (app._event_is_viewable, app._event_is_changeable):
            self.assertIn("Private", check(private, NOW))
            private_cancelled = MutableCalendarEvent(
                **{**private.__dict__, "is_cancelled": True}
            )
            self.assertIn("Private", check(private_cancelled, NOW))

        workiq = CalendarWorkIQ(SimpleNamespace())
        raw = {
            "id": "event-1",
            "subject": "Secret planning",
            "start": {"dateTime": "2030-01-08T18:00:00", "timeZone": "UTC"},
            "end": {"dateTime": "2030-01-08T18:30:00", "timeZone": "UTC"},
            "isOrganizer": True,
            "type": "singleInstance",
            "sensitivity": "private",
        }
        with patch.object(
            workiq,
            "_fetch_calendar_data",
            AsyncMock(return_value={"value": [raw]}),
        ):
            page = await workiq.upcoming_meetings(
                MANAGER,
                datetime(2030, 1, 8, tzinfo=timezone.utc),
                datetime(2030, 1, 9, tzinfo=timezone.utc),
                ZoneInfo("UTC"),
            )
        self.assertTrue(page.events[0].is_private)

    async def test_selection_numbers_require_an_active_numbered_list(self):
        h = self.harness
        await h.create_meeting()
        for source_text, selection_number, start_date, start_time in (
            (
                "move that meeting to 2 pm tomorrow",
                2,
                (NOW + timedelta(days=1)).date(),
                "14:00",
            ),
            (
                "move that meeting to December 15 at 10 AM",
                15,
                date(2030, 12, 15),
                "10:00",
            ),
        ):
            with self.subTest(source_text=source_text):
                await h.propose_change(
                    onboarding.CalendarModifyProposal(
                        intent="calendar_modify",
                        action="move",
                        target="last",
                        selection_number=selection_number,
                        move_start_date=start_date,
                        move_start_time=start_time,
                    ),
                    source_text,
                )
                saved = await h.read_state()
                self.assertEqual(
                    saved["event_change"]["event_id"],
                    "test-created-event",
                )
                self.assertIn(
                    "Assumed meeting:</strong> Coffee",
                    h.sent[-1].text,
                )

        h.calendar.events["meeting-2"] = MutableCalendarEvent(
            event_id="meeting-2",
            subject="Planning",
            start=NOW + timedelta(days=2),
            end=NOW + timedelta(days=2, minutes=30),
            timezone_name="UTC",
            attendees=(),
            is_organizer=True,
            is_cancelled=False,
            event_type="singleInstance",
            etag='"etag-2"',
        )
        await h.propose_change(
            onboarding.CalendarFindProposal(intent="calendar_find"),
            "find upcoming meetings",
        )
        await h.propose_change(
            onboarding.CalendarModifyProposal(
                intent="calendar_modify",
                action="cancel",
                target="last",
                selection_number=2,
            ),
            "cancel the second one",
        )
        self.assertEqual(
            (await h.read_state())["event_change"]["event_id"],
            "meeting-2",
        )

        h = CalendarHarness()
        await h.initialize()
        await h.create_meeting()
        await h.propose_change(
            onboarding.CalendarFindProposal(intent="calendar_find"),
            "find upcoming meetings",
        )
        h.now += onboarding.PENDING_TTL
        await h.propose_change(
            onboarding.CalendarModifyProposal(
                intent="calendar_modify",
                action="move",
                target="last",
                selection_number=1,
                move_start_date=(NOW + timedelta(days=2)).date(),
                move_start_time="15:00",
            ),
            "move that meeting to 3 pm Wednesday",
        )
        saved = await h.read_state()
        self.assertIsNone(saved["meeting_search"])
        self.assertEqual(
            saved["event_change"]["event_id"],
            "test-created-event",
        )

        self.assertEqual(
            onboarding._admit_subject_hint(
                "show details for 预算评审",
                "预算评审",
            ),
            "预算评审",
        )
        for text, hint in (
            ("show details for the meeting", "the meeting"),
            ("show details for 预算评审", "季度评审"),
        ):
            with self.subTest(hint=hint):
                with self.assertRaises(onboarding.InterpretationError):
                    onboarding._admit_subject_hint(text, hint)

    async def test_approval_without_later_aware_timestamp_does_not_create(self):
        for label in ("missing", "naive", "before", "equal"):
            with self.subTest(timestamp=label):
                h = CalendarHarness()
                await h.initialize()
                await h.preview()
                timestamp = {
                    "missing": None, "naive": NOW.replace(tzinfo=None),
                    "before": NOW - timedelta(seconds=1), "equal": NOW,
                }[label]
                h.now += timedelta(seconds=2)
                await h.message("Approve This Meeting", timestamp=timestamp)
                self.assertEqual(h.calendar.calls, [])
                self.assertEqual((await h.read_state())["event_create"]["status"],
                                 "awaiting_confirmation")
                self.assertIn("current preview is still waiting", h.sent[-1].text)
                await h.approve()
                self.assertEqual(len(h.calendar.calls), 1)

    async def test_duplicate_approval_does_not_create_again(self):
        h = self.harness
        await h.preview()
        approved = await h.approve()
        await h.approve(activity_id=approved.activity.id)
        await h.approve()
        self.assertEqual(len(h.calendar.calls), 1)
        self.assertIn("already created", h.sent[-1].text)
        self.assertEqual((await h.read_state())["event_create"]["status"], "created")
        h.interpreter.interpret.assert_awaited_once()

    async def test_in_progress_is_saved_before_provider_create(self):
        h = self.harness
        await h.preview()
        create = h.calendar._call_create_entity

        async def check_save_before_create(path, payload):
            write.assert_awaited_once()
            return await create(path, payload)

        with (
            patch.object(h.storage, "write", wraps=h.storage.write) as write,
            patch.object(h.calendar, "_call_create_entity", side_effect=check_save_before_create),
        ):
            approved = await h.approve()
        self.assertEqual(len(h.calendar.saved_before_create), 1)
        saved = h.calendar.saved_before_create[0]
        self.assertEqual(saved["event_create"]["status"], "in_progress")
        self.assertEqual(saved["event_create"]["confirmation_activity_id"], approved.activity.id)
        self.assertIn(approved.activity.id, saved["processed_activity_ids"])

        h = CalendarHarness()
        await h.initialize()
        await h.preview()
        with patch.object(
            h.storage,
            "write",
            side_effect=OSError("test storage unavailable"),
        ):
            with self.assertRaises(OSError):
                await h.approve()
        self.assertEqual(h.calendar.calls, [])

        for fail in (False, True):
            with self.subTest(model_provider_error=fail):
                credential, project, model = MagicMock(), MagicMock(), MagicMock()
                for resource in (credential, project, model):
                    resource.__aenter__ = AsyncMock(return_value=resource)
                    resource.__aexit__ = AsyncMock(return_value=False)
                parsed = onboarding.ModelInterpretationResult.model_validate({
                    "result": {"intent": "check_connection"},
                })
                model.responses.parse = AsyncMock(
                    return_value=SimpleNamespace(output_parsed=parsed),
                    side_effect=(
                        AzureError("test model unavailable")
                        if fail
                        else None
                    ),
                )
                project.get_openai_client.return_value = model
                interpreter = onboarding.ModelInterpreter(
                    "https://example.invalid/projects/test",
                    "test-model",
                    credential_factory=lambda: credential,
                )
                with patch.object(
                    onboarding,
                    "AIProjectClient",
                    return_value=project,
                ):
                    request = interpreter.interpret(
                        "Check calendar connection.",
                        stage=onboarding.OnboardingStage.READY_FOR_BRIEFING,
                        agent_mailbox="agent@example.com",
                        calendar_access_status=onboarding.CalendarAccessStatus.READY,
                    )
                    if fail:
                        with self.assertRaises(
                            onboarding.InterpretationUnavailable
                        ) as caught:
                            await request
                        self.assertEqual(
                            caught.exception.category,
                            onboarding.InterpretationFailureCategory.UNAVAILABLE,
                        )
                    else:
                        self.assertEqual(await request, parsed.result)
                options = model.responses.parse.call_args.kwargs
                self.assertIs(options.get("store"), False)
                project.get_openai_client.assert_called_once_with(max_retries=0)
                for resource in (model, project, credential):
                    resource.__aexit__.assert_awaited_once()

    async def test_unknown_create_outcome_is_not_retried_after_restore(self):
        h = self.harness
        await h.create_meeting()
        await h.preview()
        await h.propose_change(
            onboarding.CalendarModifyProposal(
                intent="calendar_modify",
                action="cancel",
                target="last",
            ),
            "cancel that meeting",
        )
        h.calendar.error = TimeoutError("test provider timeout")
        await h.approve()
        self.assertEqual(len(h.calendar.calls), 2)
        self.assertEqual((await h.read_state())["event_create"]["status"], "ambiguous")
        self.assertIn("I won't retry it", h.sent[-1].text)
        await h.approve_change("Approve Cancellation")
        self.assertFalse(
            any(call[0] == "cancel" for call in h.calendar.mutation_calls)
        )
        self.assertIn("I won't retry it", h.sent[-1].text)
        await h.propose_change(
            onboarding.CalendarModifyProposal(
                intent="calendar_modify",
                action="move",
                target="last",
                shift_minutes=30,
            ),
            "move that meeting later by 30 minutes",
        )
        self.assertEqual(
            (await h.read_state())["event_change"]["status"],
            "awaiting_confirmation",
        )
        self.assertIn("I won't retry it", h.sent[-1].text)
        await h.approve()
        await h.preview()
        self.assertEqual(len(h.calendar.calls), 2)
        self.assertEqual((await h.read_state())["event_create"]["status"], "ambiguous")
