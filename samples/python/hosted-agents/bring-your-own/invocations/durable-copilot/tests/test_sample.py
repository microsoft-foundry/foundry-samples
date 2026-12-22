"""Focused tests for the durable Copilot sample. No network or Copilot CLI."""

import asyncio
import json
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src" / "durable-copilot"))

import background  # noqa: E402
import main  # noqa: E402
from copilot.rpc import TaskStatus  # noqa: E402
from copilot.session_events import SessionEventType as E  # noqa: E402


def event(kind, agent_id=None, **data):
    return SimpleNamespace(
        type=kind, agent_id=agent_id, data=SimpleNamespace(**data),
        to_dict=lambda: {"type": kind.value},
    )


class FakeSession:
    """Orders a send's response and later events like the SDK reader thread does."""

    def __init__(self, live, *, before=(), after=(), history=(), inventory=((),)):
        self.session_id = live.session_id
        self.live = live
        self.before, self.after = list(before), list(after)
        self.history = list(history)
        self.inventory = [list(tasks) for tasks in inventory]
        self.sent = []
        self.abort = AsyncMock()
        self._client = SimpleNamespace(request=self.request)
        self.rpc = SimpleNamespace(tasks=SimpleNamespace(
            refresh=AsyncMock(), list=AsyncMock(side_effect=self.list_tasks)))

    async def request(self, method, params, *, on_response_inline):
        self.sent.append((params["prompt"], params["mode"]))
        for item in self.before:  # read before the response: older than this send
            self.live.receive(item)
        on_response_inline({"messageId": "m"})
        loop = asyncio.get_running_loop()
        for item in self.after:  # read after the response
            loop.call_soon(self.live.receive, item)
        return {"messageId": "m"}

    async def list_tasks(self):
        tasks = self.inventory.pop(0) if len(self.inventory) > 1 else self.inventory[0]
        return SimpleNamespace(tasks=[
            SimpleNamespace(id=t, status=TaskStatus.RUNNING) for t in tasks])

    async def get_events(self):
        return self.history


class SampleTestCase(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        main._sessions.clear()
        main._listeners.clear()
        for name, value in (("POLL_SECONDS", 0.01), ("GRACE_SECONDS", 0.01)):
            patcher = patch.object(background, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def live(self, **session):
        live = main.LiveSession("s1")
        live.session = FakeSession(live, **session)
        main._sessions["s1"] = live
        return live

    @staticmethod
    def context(entry_mode="fresh", prompt="hello"):
        return SimpleNamespace(
            input={"session_id": "s1", "prompt": prompt}, entry_mode=entry_mode,
            shutdown=asyncio.Event(), cancel=asyncio.Event(),
            exit_for_recovery=AsyncMock(return_value="deferred"),
        )

    async def run_turn(self, ctx, timeout=2):
        await asyncio.wait_for(main.copilot_turn._fn(ctx), timeout)


class TurnTests(SampleTestCase):
    async def test_turn_streams_events_and_ends_on_the_main_idle(self):
        live = self.live(after=[event(E.ASSISTANT_MESSAGE, content="hi"), event(E.SESSION_IDLE)])
        listener = asyncio.Queue()
        main._listeners["s1"] = {listener}
        with self.assertLogs(main.logger, "INFO") as logs:
            await self.run_turn(self.context())
        self.assertEqual(live.session.sent, [("hello", "enqueue")])
        self.assertIn("durable-copilot: turn completed", "\n".join(logs.output))
        items = [listener.get_nowait() for _ in range(listener.qsize())]
        self.assertEqual(items, [{"type": "assistant.message"}, {"type": "session.idle"}, None])
        self.assertFalse(live.active)

    async def test_idle_from_before_the_send_does_not_end_the_turn(self):
        live = self.live(before=[event(E.SESSION_IDLE)])
        task = asyncio.create_task(self.run_turn(self.context()))
        await asyncio.sleep(0.05)
        self.assertFalse(task.done())
        live.receive(event(E.SESSION_IDLE))
        await task

    async def test_subagent_idle_does_not_end_the_turn(self):
        live = self.live(after=[event(E.SESSION_IDLE, agent_id="sub")])
        task = asyncio.create_task(self.run_turn(self.context()))
        await asyncio.sleep(0.05)
        self.assertFalse(task.done())
        live.receive(event(E.SESSION_IDLE))
        await task

    async def test_background_work_keeps_the_turn_open_until_it_drains(self):
        # A detached shell is still running after the main agent goes idle.
        live = self.live(after=[event(E.SESSION_IDLE)],
                         inventory=[("shell-1",), ("shell-1",), ()])
        await self.run_turn(self.context())
        self.assertGreaterEqual(live.session.rpc.tasks.list.await_count, 3)

    async def test_failed_inventory_read_never_ends_the_turn(self):
        live = self.live(after=[event(E.SESSION_IDLE)])
        live.session.rpc.tasks.list = AsyncMock(side_effect=RuntimeError("rpc down"))
        task = asyncio.create_task(self.run_turn(self.context()))
        await asyncio.sleep(0.1)
        self.assertFalse(task.done())
        live.session.rpc.tasks.list = AsyncMock(return_value=SimpleNamespace(tasks=[]))
        await task

    async def test_recovered_turn_does_not_resend_a_recorded_prompt(self):
        answered = [event(E.USER_MESSAGE, content="hello"),
                    event(E.ASSISTANT_MESSAGE, content="done", tool_requests=None)]
        live = self.live(history=answered)
        await self.run_turn(self.context(entry_mode="recovered"))
        self.assertEqual(live.session.sent, [])

        live = self.live(history=[event(E.USER_MESSAGE, content="earlier")],
                         after=[event(E.SESSION_IDLE)])
        await self.run_turn(self.context(entry_mode="recovered"))
        self.assertEqual(live.session.sent, [("hello", "enqueue")])

    async def test_recovered_turn_waits_for_unfinished_work(self):
        in_progress = [event(E.USER_MESSAGE, content="hello"), event(E.TOOL_EXECUTION_START)]
        live = self.live(history=in_progress)
        task = asyncio.create_task(self.run_turn(self.context(entry_mode="recovered")))
        await asyncio.sleep(0.05)
        self.assertFalse(task.done())
        live.receive(event(E.SESSION_IDLE))
        await task
        self.assertEqual(live.session.sent, [])

    async def test_shutdown_pauses_the_turn_for_recovery_without_aborting(self):
        live = self.live()
        ctx = self.context()
        task = asyncio.create_task(main.copilot_turn._fn(ctx))
        await asyncio.sleep(0.05)
        ctx.shutdown.set()
        self.assertEqual(await asyncio.wait_for(task, 2), "deferred")
        live.session.abort.assert_not_awaited()

    async def test_a_session_error_fails_the_turn(self):
        self.live(after=[event(E.SESSION_ERROR, message="model unavailable")])
        with self.assertLogs(main.logger, "ERROR") as logs, self.assertRaises(RuntimeError):
            await self.run_turn(self.context())
        self.assertIn("durable-copilot: turn failed", "\n".join(logs.output))

    async def test_a_recovered_session_resumes_its_pending_work(self):
        client = SimpleNamespace(
            get_session_metadata=AsyncMock(return_value=object()),
            resume_session=AsyncMock(return_value="session"),
            create_session=AsyncMock(),
        )
        with patch.object(main, "_get_client", AsyncMock(return_value=client)):
            await main.LiveSession("s1").open(recovered=True)
        self.assertTrue(client.resume_session.await_args.kwargs["continue_pending_work"])
        client.create_session.assert_not_awaited()

    async def test_a_session_that_cannot_open_still_ends_the_stream(self):
        listener = asyncio.Queue()
        main._listeners["s1"] = {listener}
        with patch.object(main, "_get_client", AsyncMock(side_effect=RuntimeError("no CLI"))), \
                self.assertLogs(main.logger, "ERROR"), self.assertRaises(RuntimeError):
            await self.run_turn(self.context())
        self.assertEqual(listener.get_nowait(), {"type": "error", "message": "no CLI"})
        self.assertIsNone(listener.get_nowait())


class HttpTests(SampleTestCase):
    def setUp(self):
        super().setUp()
        patcher = patch.object(main, "has_backend", return_value=True)
        patcher.start()
        self.addCleanup(patcher.stop)

    @staticmethod
    async def first_chunk(response):
        chunk = await anext(response.body_iterator)
        await response.body_iterator.aclose()
        return json.loads(chunk.decode().removeprefix("data: "))

    @staticmethod
    def request(body):
        sent = False

        async def receive():
            nonlocal sent
            if sent:
                return {"type": "http.disconnect"}
            sent = True
            return {"type": "http.request", "body": json.dumps(body).encode()}

        request = main.Request(
            {"type": "http", "method": "POST", "path": "/invocations",
             "query_string": b"", "headers": []},
            receive,
        )
        request.state.session_id = "s1"
        request.state.invocation_id = "inv"
        return request

    async def test_a_prompt_starts_a_durable_turn(self):
        for body in ("hello", {"input": "hello"}):
            with self.subTest(body=body), patch.object(main.copilot_turn, "start",
                                                       AsyncMock()) as start:
                response = await main.handle_invoke(self.request(body))
                self.assertEqual(response.media_type, "text/event-stream")
                self.assertEqual((await self.first_chunk(response))["type"], "turn.started")
                self.assertEqual(start.await_args.kwargs["task_id"], "copilot-s1")
                self.assertEqual(start.await_args.kwargs["input"]["prompt"], "hello")

    async def test_invalid_input_is_rejected(self):
        for body in ({"input": ""}, 42, {"text": "hi"}):
            with self.subTest(body=body):
                self.assertEqual((await main.handle_invoke(self.request(body))).status_code, 400)

    async def test_a_prompt_during_a_turn_steers_copilot_natively(self):
        live = self.live()
        live.active = True
        with patch.object(main.copilot_turn, "start", AsyncMock()) as start:
            response = await main.handle_invoke(self.request({"input": "faster"}))
        self.assertEqual((await self.first_chunk(response))["type"], "turn.steered")
        self.assertEqual(live.session.sent, [("faster", "immediate")])
        start.assert_not_awaited()

    async def test_a_turn_that_is_starting_elsewhere_returns_409(self):
        conflict = main.TaskConflictError("copilot-s1", "in_progress")
        with patch.object(main.copilot_turn, "start", AsyncMock(side_effect=conflict)):
            response = await main.handle_invoke(self.request("hello"))
        self.assertEqual(response.status_code, 409)
        self.assertEqual(main._listeners["s1"], set())

    async def test_the_turns_events_are_streamed(self):
        async def start(**_kwargs):
            main._broadcast("s1", {"type": "assistant.message"})
            main._broadcast("s1", None)

        with patch.object(main.copilot_turn, "start", side_effect=start):
            response = await main.handle_invoke(self.request("hello"))
            body = b"".join([chunk async for chunk in response.body_iterator]).decode()
        started, event_line, done = body.strip().split("\n\n")
        self.assertIn('"turn.started"', started)
        self.assertEqual(event_line, 'data: {"type": "assistant.message"}')
        self.assertTrue(done.startswith("event: done"))
        self.assertEqual(main._listeners["s1"], set())


if __name__ == "__main__":
    unittest.main()
