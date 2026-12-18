import asyncio
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch


SRC = Path(__file__).resolve().parents[1] / "src" / "resilient-copilot"
sys.path.insert(0, str(SRC))

from copilot.session_events import SessionEvent, SessionEventType

import copilot_background
import copilot_session
from copilot_session import CopilotHarness, CopilotSessionError


def _event(kind, *, agent_id=None, **data):
    return SimpleNamespace(type=kind, agent_id=agent_id, data=SimpleNamespace(**data))


def _child_event(kind):
    return SessionEvent.from_dict(
        {
            "id": "00000000-0000-0000-0000-000000000001",
            "timestamp": "2026-11-22T09:00:00Z",
            "parentId": None,
            "type": kind,
            "data": (
                {"errorType": "subagent", "message": "child failed"}
                if kind == "session.error"
                else {}
            ),
            "agentId": "child",
        }
    )


class _Tasks:
    def __init__(self):
        self.items = []
        self.fail = False
        self.listed = asyncio.Event()

    async def refresh(self):
        if self.fail:
            raise RuntimeError("temporarily unavailable")

    async def list(self):
        self.listed.set()
        return SimpleNamespace(tasks=list(self.items))


def _harness_with_tasks():
    harness = CopilotHarness()
    tasks = _Tasks()
    harness.session = SimpleNamespace(
        rpc=SimpleNamespace(tasks=tasks), abort=AsyncMock()
    )
    return harness, tasks


async def _collect(events, sink):
    async for event in events:
        sink.append(event)


class BackgroundWorkTests(unittest.IsolatedAsyncioTestCase):
    async def test_running_inventory_blocks_completion_and_survives_refresh_failure(self):
        work = copilot_background.BackgroundWork()
        harness, tasks = _harness_with_tasks()
        tasks.items = [{"id": "shell", "type": "shell", "status": "running"}]
        work.observe(_event(SessionEventType.SESSION_IDLE))
        await work.refresh(harness.session)
        self.assertFalse(work.completed())
        tasks.fail = True
        await work.refresh(harness.session)
        self.assertEqual({"shell"}, work.running)
        self.assertFalse(work.completed())
        tasks.fail = False
        tasks.items = []
        await work.refresh(harness.session)
        with patch.object(copilot_background, "IDLE_GRACE_SECONDS", 0):
            self.assertTrue(work.completed())

    async def test_child_idle_does_not_mark_parent_idle(self):
        work = copilot_background.BackgroundWork()
        work.observe(_event(SessionEventType.SUBAGENT_STARTED, tool_call_id="call"))
        work.observe(_child_event("session.idle"))
        self.assertFalse(work.session_idle)
        self.assertEqual({"call"}, work.subagents)

    async def test_short_lived_task_notification_keeps_idle_grace(self):
        work = copilot_background.BackgroundWork()
        harness, _tasks = _harness_with_tasks()
        work.observe(_event(SessionEventType.SESSION_BACKGROUND_TASKS_CHANGED))
        work.observe(_event(SessionEventType.SESSION_IDLE))
        await work.refresh(harness.session)
        self.assertFalse(work.completed())
        self.assertIsNotNone(work.poll_delay())


class HarnessDrainTests(unittest.IsolatedAsyncioTestCase):
    async def test_child_idle_and_error_do_not_end_the_turn(self):
        harness = CopilotHarness()
        child_idle = _child_event("session.idle")
        child_error = _child_event("session.error")
        main_idle = _event(SessionEventType.SESSION_IDLE)
        for event in (child_idle, child_error, main_idle):
            harness._on_event(event)
        received = []
        await asyncio.wait_for(_collect(harness.events(), received), 2)
        self.assertEqual([child_idle, child_error, main_idle], received)

    async def test_main_session_error_still_terminates(self):
        harness = CopilotHarness()
        harness._on_event(_event(SessionEventType.SESSION_ERROR, message="failed"))
        with self.assertRaises(CopilotSessionError):
            await asyncio.wait_for(_collect(harness.events(), []), 2)

    async def test_detached_shell_keeps_turn_alive_until_inventory_drains(self):
        harness, tasks = _harness_with_tasks()
        tasks.items = [{"id": "shell", "type": "shell", "status": "running"}]
        received = []
        with patch.object(copilot_background, "POLL_SECONDS", 0.05), patch.object(
            copilot_background, "IDLE_GRACE_SECONDS", 0
        ):
            draining = asyncio.create_task(_collect(harness.events(), received))
            idle = _event(SessionEventType.SESSION_IDLE)
            harness._on_event(idle)
            await asyncio.wait_for(tasks.listed.wait(), 2)
            await asyncio.sleep(0.2)
            self.assertFalse(draining.done())
            tasks.items = [{"id": "shell", "type": "shell", "status": "completed"}]
            await asyncio.wait_for(draining, 2)
        self.assertEqual([idle], received)

    async def test_subagent_completion_and_followup_turn_drain_within_grace(self):
        harness, tasks = _harness_with_tasks()
        started = _event(SessionEventType.SUBAGENT_STARTED, tool_call_id="call")
        first_idle = _event(SessionEventType.SESSION_IDLE)
        completed = _event(SessionEventType.SUBAGENT_COMPLETED, tool_call_id="call")
        notice = _event(SessionEventType.SYSTEM_NOTIFICATION)
        followup = _event(SessionEventType.ASSISTANT_MESSAGE, content="done")
        final_idle = _event(SessionEventType.SESSION_IDLE)
        received = []
        # A long grace keeps the drain open deterministically after the first
        # parent idle; a zero grace then lets the final idle finish at once.
        with patch.object(copilot_background, "IDLE_GRACE_SECONDS", 60):
            harness._on_event(started)
            harness._on_event(first_idle)
            draining = asyncio.create_task(_collect(harness.events(), received))
            await asyncio.wait_for(tasks.listed.wait(), 2)
            await asyncio.sleep(0)
            self.assertFalse(draining.done())
            for event in (completed, notice, followup, final_idle):
                harness._on_event(event)
        with patch.object(copilot_background, "IDLE_GRACE_SECONDS", 0):
            await asyncio.wait_for(draining, 2)
        self.assertEqual(
            [started, first_idle, completed, notice, followup, final_idle], received
        )

    async def test_send_after_consumed_idle_waits_for_the_new_idle(self):
        harness = CopilotHarness()
        harness.session = SimpleNamespace(send=AsyncMock(return_value="message-id"))
        first_idle = _event(SessionEventType.SESSION_IDLE)
        steer = SimpleNamespace(kind="steer")
        harness._on_event(first_idle)
        harness._queue.put_nowait(steer)
        events = harness.events()
        self.assertIs(await anext(events), first_idle)
        self.assertIs(await anext(events), steer)
        await harness.send("steer", mode="immediate", causal_idle=True)
        waiting = asyncio.create_task(anext(events))
        await asyncio.sleep(0.05)
        self.assertFalse(waiting.done())
        second_idle = _event(SessionEventType.SESSION_IDLE)
        harness._on_event(second_idle)
        self.assertIs(await asyncio.wait_for(waiting, 2), second_idle)

    async def test_abort_stops_draining_background_work(self):
        harness, tasks = _harness_with_tasks()
        tasks.items = [{"id": "shell", "type": "shell", "status": "running"}]
        received = []
        draining = asyncio.create_task(_collect(harness.events(), received))
        harness._on_event(_event(SessionEventType.SESSION_IDLE))
        await asyncio.wait_for(tasks.listed.wait(), 2)
        await harness.abort()
        await asyncio.wait_for(draining, 2)
        harness.session.abort.assert_awaited_once()

    async def test_abort_does_not_refresh_inventory_after_parent_idle(self):
        harness, tasks = _harness_with_tasks()
        await harness.abort()
        idle = _event(SessionEventType.SESSION_IDLE)
        harness._on_event(idle)

        received = []
        await asyncio.wait_for(_collect(harness.events(), received), 2)

        self.assertEqual(received, [idle])
        self.assertFalse(tasks.listed.is_set())

    async def test_stopping_drain_ends_at_settle_deadline_without_idle(self):
        harness, tasks = _harness_with_tasks()
        notice = _event(SessionEventType.ASSISTANT_MESSAGE, content="partial")
        harness._on_event(notice)
        with patch.object(copilot_session, "ABORT_SETTLE_SECONDS", 0.05):
            await harness.abort()
            received = []
            # No parent idle ever arrives after the abort.
            await asyncio.wait_for(_collect(harness.events(), received), 2)
        self.assertEqual(received, [notice])
        self.assertFalse(tasks.listed.is_set())

    async def test_stopping_drain_ends_at_deadline_while_events_keep_arriving(self):
        # Queued events return without waiting, so a CLI that keeps streaming
        # without a parent idle must not extend the drain past the deadline.
        harness, _ = _harness_with_tasks()
        harness._on_event(_event(SessionEventType.ASSISTANT_MESSAGE, content="first"))
        received = []

        async def drain():
            async for event in harness.events():
                received.append(event)
                harness._on_event(
                    _event(SessionEventType.ASSISTANT_MESSAGE, content="more")
                )
                await asyncio.sleep(0.001)

        with patch.object(copilot_session, "ABORT_SETTLE_SECONDS", 0.05):
            await harness.abort()
            await asyncio.wait_for(drain(), 2)
        self.assertTrue(received)

    async def test_abort_cancels_inflight_inventory_rpc_and_drains_parent_idle(self):
        for operation in ("refresh", "list"):
            with self.subTest(operation=operation):
                harness, tasks = _harness_with_tasks()
                started = asyncio.Event()
                cleaned_up = asyncio.Event()

                async def blocked():
                    started.set()
                    try:
                        await asyncio.Future()
                    finally:
                        cleaned_up.set()

                setattr(tasks, operation, blocked)
                harness._background.refresh_required = True
                received = []
                draining = asyncio.create_task(_collect(harness.events(), received))
                try:
                    await asyncio.wait_for(started.wait(), 2)
                    await harness.abort()
                    idle = _event(SessionEventType.SESSION_IDLE)
                    harness._on_event(idle)
                    await asyncio.wait_for(draining, 2)

                    self.assertTrue(cleaned_up.is_set())
                    self.assertEqual(received, [idle])
                    harness.session.abort.assert_awaited_once()
                finally:
                    draining.cancel()
                    await asyncio.gather(draining, return_exceptions=True)

    async def test_cancelled_event_consumer_cleans_up_inventory_refresh(self):
        harness, tasks = _harness_with_tasks()
        started = asyncio.Event()
        cleaned_up = asyncio.Event()

        async def blocked():
            started.set()
            try:
                await asyncio.Future()
            finally:
                cleaned_up.set()

        tasks.refresh = blocked
        harness._background.refresh_required = True
        draining = asyncio.create_task(_collect(harness.events(), []))
        try:
            await asyncio.wait_for(started.wait(), 2)
            draining.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await draining
            self.assertTrue(cleaned_up.is_set())
        finally:
            draining.cancel()
            await asyncio.gather(draining, return_exceptions=True)


if __name__ == "__main__":
    unittest.main()
