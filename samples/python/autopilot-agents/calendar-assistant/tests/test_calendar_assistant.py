"""Offline Calendar approval and model-request tests using native SDK state."""

from contextlib import asynccontextmanager
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, MagicMock, patch

from azure.core.exceptions import AzureError
from microsoft_agents.activity import Activity, ResourceResponse
from microsoft_agents.hosting.core import ConversationState, MemoryStorage, TurnContext, TurnState

from agent import app, onboarding
from agent.calendar import CalendarWorkIQ, IdentityBinding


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

    async def resolve_identity(self):
        return IdentityBinding(AGENT, "agent@example.com", MANAGER)

    async def _call_create_entity(self, path, payload):
        self.saved_before_create.append(await self.harness.read_state())
        self.calls.append((path, deepcopy(payload)))
        if self.error is not None:
            raise self.error
        return {"statusCode": 201, "data": {"id": "test-created-event"}}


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


class CalendarAssistantTests(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.harness = CalendarHarness()
        await self.harness.initialize()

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

    async def test_failed_in_progress_save_prevents_create(self):
        h = self.harness
        await h.preview()
        with patch.object(h.storage, "write", side_effect=OSError("test storage unavailable")) as write:
            with self.assertRaises(OSError):
                await h.approve()
        write.assert_awaited_once()
        self.assertEqual(h.calendar.calls, [])
        self.assertFalse(any("Created **" in activity.text for activity in h.sent))
        self.assertNotEqual((await h.read_state())["event_create"]["status"], "created")

    async def test_unknown_create_outcome_is_not_retried_after_restore(self):
        h = self.harness
        await h.preview()
        h.calendar.error = TimeoutError("test provider timeout")
        await h.approve()
        self.assertEqual(len(h.calendar.calls), 1)
        self.assertEqual((await h.read_state())["event_create"]["status"], "ambiguous")
        self.assertIn("I won't retry it", h.sent[-1].text)
        await h.approve()
        await h.preview()
        self.assertEqual(len(h.calendar.calls), 1)
        self.assertEqual((await h.read_state())["event_create"]["status"], "ambiguous")

    async def test_model_request_disables_storage_and_closes_clients(self):
        for fail in (False, True):
            with self.subTest(provider_error=fail):
                credential, project, model = MagicMock(), MagicMock(), MagicMock()
                for resource in (credential, project, model):
                    resource.__aenter__ = AsyncMock(return_value=resource)
                    resource.__aexit__ = AsyncMock(return_value=False)
                parsed = onboarding.ModelInterpretationResult.model_validate({
                    "result": {"intent": "check_connection"},
                })
                model.responses.parse = AsyncMock(
                    return_value=SimpleNamespace(output_parsed=parsed),
                    side_effect=AzureError("test model unavailable") if fail else None,
                )
                project.get_openai_client.return_value = model
                interpreter = onboarding.ModelInterpreter(
                    "https://example.invalid/projects/test", "test-model",
                    credential_factory=lambda: credential,
                )
                with patch.object(onboarding, "AIProjectClient", return_value=project):
                    request = interpreter.interpret(
                        "Check calendar connection.",
                        stage=onboarding.OnboardingStage.READY_FOR_BRIEFING,
                        agent_mailbox="agent@example.com",
                        calendar_access_status=onboarding.CalendarAccessStatus.READY,
                    )
                    if fail:
                        with self.assertRaises(onboarding.InterpretationUnavailable) as caught:
                            await request
                        self.assertEqual(caught.exception.category,
                                         onboarding.InterpretationFailureCategory.UNAVAILABLE)
                    else:
                        self.assertEqual(await request, parsed.result)
                model.responses.parse.assert_awaited_once()
                options = model.responses.parse.call_args.kwargs
                self.assertIs(options.get("store"), False)
                self.assertEqual(options["model"], "test-model")
                self.assertIs(options["text_format"], onboarding.ModelInterpretationResult)
                project.get_openai_client.assert_called_once_with(max_retries=0)
                for resource in (model, project, credential):
                    resource.__aexit__.assert_awaited_once()
