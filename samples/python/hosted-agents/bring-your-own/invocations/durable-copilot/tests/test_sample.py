"""Focused tests for the durable Copilot sample. No network or Copilot CLI."""

import asyncio
import json
from pathlib import Path
import sys
import tempfile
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
            SimpleNamespace(id=t, status=TaskStatus.RUNNING, command=f"run {t}") for t in tasks])

    async def get_events(self):
        return self.history


class SampleTestCase(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        main._live = None
        main._listeners.clear()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.state_file = Path(tmp.name) / "turn.json"
        patcher = patch.object(main, "STATE_FILE", self.state_file)
        patcher.start()
        self.addCleanup(patcher.stop)
        for name, value in (("POLL_SECONDS", 0.01), ("GRACE_SECONDS", 0.01)):
            patcher = patch.object(background, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def live(self, **session):
        live = main.LiveSession()
        live.session = FakeSession(live, **session)
        main._live = live
        return live

    @staticmethod
    def context(entry_mode="fresh", prompt="hello"):
        return SimpleNamespace(
            input={"prompt": prompt, "turn_id": "turn-1"}, entry_mode=entry_mode,
            shutdown=asyncio.Event(), cancel=asyncio.Event(),
            exit_for_recovery=AsyncMock(return_value="deferred"),
        )

    def save_turn(self, turn_id="turn-1", background=()):
        self.state_file.write_text(json.dumps({"turn_id": turn_id, "background": list(background)}))

    def saved_turn(self):
        return json.loads(self.state_file.read_text())

    async def run_turn(self, ctx, timeout=2):
        await asyncio.wait_for(main.copilot_turn._fn(ctx), timeout)


class TurnTests(SampleTestCase):
    async def test_turn_streams_events_and_ends_on_the_main_idle(self):
        live = self.live(after=[event(E.ASSISTANT_MESSAGE, content="hi"), event(E.SESSION_IDLE)])
        listener = asyncio.Queue()
        main._listeners.add(listener)
        with self.assertLogs(main.logger, "INFO") as logs:
            await self.run_turn(self.context())
        self.assertEqual(live.session.sent, [("hello", "enqueue")])
        self.assertEqual(self.saved_turn(), {"turn_id": "turn-1", "background": []})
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

    async def test_background_work_missed_by_the_inventory_still_gets_the_grace(self):
        # A shell started and finished between reads; only its notification shows.
        self.live(after=[event(E.SESSION_BACKGROUND_TASKS_CHANGED), event(E.SESSION_IDLE)])
        with patch.object(background, "GRACE_SECONDS", 0.3):
            task = asyncio.create_task(self.run_turn(self.context()))
            await asyncio.sleep(0.1)
            self.assertFalse(task.done())
            await task

    async def test_failed_inventory_read_never_ends_the_turn(self):
        live = self.live(after=[event(E.SESSION_IDLE)])
        live.session.rpc.tasks.list = AsyncMock(side_effect=RuntimeError("rpc down"))
        task = asyncio.create_task(self.run_turn(self.context()))
        await asyncio.sleep(0.1)
        self.assertFalse(task.done())
        live.session.rpc.tasks.list = AsyncMock(return_value=SimpleNamespace(tasks=[]))
        await task

    async def test_recovered_turn_does_not_resend_a_sent_prompt(self):
        # The CLI tags the main agent's own prompt with a parent task id.
        answered = [event(E.USER_MESSAGE, content="hello", parent_agent_task_id="task-1"),
                    event(E.ASSISTANT_MESSAGE, content="done", tool_requests=None)]
        self.save_turn()
        live = self.live(history=answered)
        await self.run_turn(self.context(entry_mode="recovered"))
        self.assertEqual(live.session.sent, [])

    async def test_recovered_turn_sends_a_prompt_it_never_sent(self):
        # An earlier turn with the same text was answered; this one never sent.
        answered = [event(E.USER_MESSAGE, content="hello"),
                    event(E.ASSISTANT_MESSAGE, content="done", tool_requests=None)]
        for marker in (None, "earlier-turn"):
            with self.subTest(marker=marker):
                if marker:
                    self.save_turn(marker)
                live = self.live(history=answered, after=[event(E.SESSION_IDLE)])
                await self.run_turn(self.context(entry_mode="recovered"))
                self.assertEqual(live.session.sent, [("hello", "enqueue")])

    async def test_recovered_turn_asks_copilot_to_continue_unfinished_work(self):
        # A user message, not a resumed model call: models reject assistant prefill.
        in_progress = [event(E.USER_MESSAGE, content="hello"), event(E.TOOL_EXECUTION_START)]
        self.save_turn()
        live = self.live(history=in_progress, after=[event(E.SESSION_IDLE)])
        await self.run_turn(self.context(entry_mode="recovered"))
        [(note, mode)] = live.session.sent
        self.assertIn("restarted before this turn finished", note)
        self.assertEqual(mode, "enqueue")

    async def test_shutdown_pauses_the_turn_for_recovery_without_aborting(self):
        live = self.live()
        ctx = self.context()
        task = asyncio.create_task(main.copilot_turn._fn(ctx))
        await asyncio.sleep(0.05)
        ctx.shutdown.set()
        self.assertEqual(await asyncio.wait_for(task, 2), "deferred")
        live.session.abort.assert_not_awaited()

    async def test_background_work_stopped_by_a_restart_is_started_again(self):
        # Before the restart: a detached shell runs after the main agent's reply.
        self.live(after=[event(E.SESSION_IDLE)], inventory=[("shell-1",)])
        ctx = self.context()
        task = asyncio.create_task(main.copilot_turn._fn(ctx))
        await asyncio.sleep(0.05)
        self.assertEqual(self.saved_turn()["background"], ["shell command: run shell-1"])
        ctx.shutdown.set()
        self.assertEqual(await asyncio.wait_for(task, 2), "deferred")

        # After the restart the shell is gone; Copilot is asked to start it again.
        answered = [event(E.USER_MESSAGE, content="hello"),
                    event(E.ASSISTANT_MESSAGE, content="started", tool_requests=None)]
        live = self.live(history=answered, after=[event(E.SESSION_IDLE)])
        await self.run_turn(self.context(entry_mode="recovered"))
        [(note, mode)] = live.session.sent
        self.assertIn("shell command: run shell-1", note)
        self.assertEqual(mode, "enqueue")
        self.assertEqual(self.saved_turn()["background"], [])

    async def test_shutdown_while_copilot_is_opening_pauses_for_recovery(self):
        async def never_starts():
            await asyncio.Future()

        client = self.fake_client(start=never_starts)
        ctx = self.context()
        with patch.object(main, "CopilotClient", return_value=client), \
                patch.dict(main.os.environ, {"GITHUB_TOKEN": "t"}):
            task = asyncio.create_task(main.copilot_turn._fn(ctx))
            await asyncio.sleep(0.05)
            ctx.shutdown.set()
            self.assertEqual(await asyncio.wait_for(task, 2), "deferred")
        client.force_stop.assert_awaited_once()  # the half-open CLI is stopped

    async def test_a_copilot_cli_that_exits_fails_the_turn_so_it_reopens(self):
        # The CLI exiting sends no event; the next inventory poll notices it.
        live = self.live(inventory=[()])
        live.client = SimpleNamespace(force_stop=AsyncMock())
        live.session.rpc.tasks.list = AsyncMock(
            side_effect=[SimpleNamespace(tasks=[]), BrokenPipeError()])
        with self.assertLogs(main.logger, "ERROR"), self.assertRaises(BrokenPipeError):
            await self.run_turn(self.context())
        self.assertIsNone(main._live)
        live.client.force_stop.assert_awaited_once()

    async def test_a_failed_turn_reopens_copilot_next_time(self):
        live = self.live(after=[event(E.SESSION_ERROR, message="model unavailable")])
        live.client = SimpleNamespace(force_stop=AsyncMock())
        with self.assertLogs(main.logger, "ERROR") as logs, self.assertRaises(RuntimeError):
            await self.run_turn(self.context())
        self.assertIn("durable-copilot: turn failed", "\n".join(logs.output))
        live.client.force_stop.assert_awaited_once()
        self.assertIsNone(main._live)

    @staticmethod
    def fake_client(**overrides):
        client = SimpleNamespace(
            start=AsyncMock(), force_stop=AsyncMock(),
            get_session_metadata=AsyncMock(return_value=object()),
            resume_session=AsyncMock(return_value="session"),
            create_session=AsyncMock(),
        )
        for name, value in overrides.items():
            setattr(client, name, value)
        return client

    async def test_an_existing_session_is_resumed_from_home(self):
        client = self.fake_client()
        with patch.object(main, "CopilotClient", return_value=client), \
                patch.dict(main.os.environ, {"GITHUB_TOKEN": "t"}):
            await main.LiveSession().open()
        self.assertEqual(client.resume_session.await_args.args, (main.SESSION_ID,))
        self.assertNotIn("continue_pending_work", client.resume_session.await_args.kwargs)
        client.create_session.assert_not_awaited()

    async def test_a_session_that_cannot_open_still_ends_the_stream(self):
        for failing in ("start", "get_session_metadata"):
            with self.subTest(failing=failing):
                listener = asyncio.Queue()
                main._listeners.add(listener)
                client = self.fake_client(**{failing: AsyncMock(side_effect=RuntimeError("no CLI"))})
                with patch.object(main, "CopilotClient", return_value=client), \
                        patch.dict(main.os.environ, {"GITHUB_TOKEN": "t"}), \
                        self.assertLogs(main.logger, "ERROR"), self.assertRaises(RuntimeError):
                    await self.run_turn(self.context())
                self.assertEqual(listener.get_nowait(), {"type": "error", "message": "no CLI"})
                self.assertIsNone(listener.get_nowait())
                client.force_stop.assert_awaited_once()  # no leaked Copilot CLI
                self.assertIsNone(main._live)
                main._listeners.clear()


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
        return request

    async def test_a_prompt_starts_a_durable_turn(self):
        for body in ("hello", {"input": "hello"}):
            with self.subTest(body=body), patch.object(main.copilot_turn, "start",
                                                       AsyncMock()) as start:
                response = await main.handle_invoke(self.request(body))
                self.assertEqual(response.media_type, "text/event-stream")
                self.assertEqual((await self.first_chunk(response))["type"], "turn.started")
                self.assertEqual(start.await_args.kwargs["task_id"], "copilot")
                self.assertEqual(start.await_args.kwargs["input"]["prompt"], "hello")
                self.assertTrue(start.await_args.kwargs["input"]["turn_id"])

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
        conflict = main.TaskConflictError("copilot", "in_progress")
        with patch.object(main.copilot_turn, "start", AsyncMock(side_effect=conflict)):
            response = await main.handle_invoke(self.request("hello"))
        self.assertEqual(response.status_code, 409)
        self.assertEqual(main._listeners, set())

    async def test_the_turns_events_are_streamed(self):
        async def start(**_kwargs):
            main._broadcast({"type": "assistant.message"})
            main._broadcast(None)

        with patch.object(main.copilot_turn, "start", side_effect=start):
            response = await main.handle_invoke(self.request("hello"))
            body = b"".join([chunk async for chunk in response.body_iterator]).decode()
        started, event_line, done = body.strip().split("\n\n")
        self.assertIn('"turn.started"', started)
        self.assertEqual(event_line, 'data: {"type": "assistant.message"}')
        self.assertTrue(done.startswith("event: done"))
        self.assertEqual(main._listeners, set())


if __name__ == "__main__":
    unittest.main()
