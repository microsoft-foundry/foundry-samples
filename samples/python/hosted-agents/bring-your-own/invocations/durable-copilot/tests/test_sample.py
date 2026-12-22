"""Focused tests for the durable Copilot sample. No network or Copilot CLI."""

import asyncio
import json
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

os.environ.setdefault("AGENTSERVER_STATE_ROOT", tempfile.mkdtemp())
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src" / "durable-copilot"))

import main  # noqa: E402
from copilot.rpc import TaskStatus  # noqa: E402
from copilot.session_events import SessionEventType  # noqa: E402


async def forever(*_args, **_kwargs):
    await asyncio.Future()


def fake_session(*, processing=(False,), running=((),), events=({"type": "session.idle"},), send=None):
    """A Copilot session that emits ``events`` on send and reports status values in order."""
    processing, running = list(processing), [list(r) for r in running]
    handlers = []

    def next_of(values):
        return values.pop(0) if len(values) > 1 else values[0]

    async def emit_events(*_args, **_kwargs):
        for event in events:
            for handler in list(handlers):
                handler(SimpleNamespace(
                    type=SessionEventType(event["type"]), data=SimpleNamespace(**event),
                    to_dict=lambda e=event: e))

    def on(handler):
        handlers.append(handler)
        return lambda: handlers.remove(handler)

    return SimpleNamespace(
        on=on, handlers=handlers, abort=AsyncMock(),
        send=AsyncMock(side_effect=send or emit_events),
        rpc=SimpleNamespace(
            metadata=SimpleNamespace(is_processing=AsyncMock(
                side_effect=lambda: SimpleNamespace(processing=next_of(processing)))),
            tasks=SimpleNamespace(wait_for_pending=AsyncMock(), list=AsyncMock(
                side_effect=lambda: SimpleNamespace(tasks=[
                    SimpleNamespace(status=TaskStatus.RUNNING) for _ in next_of(running)]))),
        ),
    )


def fake_client(**overrides):
    client = SimpleNamespace(
        start=AsyncMock(), force_stop=AsyncMock(),
        get_session_metadata=AsyncMock(return_value=object()),
        resume_session=AsyncMock(return_value="resumed"),
        create_session=AsyncMock(return_value="created"),
    )
    client.__dict__.update(overrides)
    return client


async def collect(response) -> str:
    return "".join([chunk.decode() async for chunk in response.body_iterator])


class SampleTestCase(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        main._client, main._session = None, None
        main.streams.use_in_memory_replay(cursor_fn=lambda event: event["sequence_number"])
        self.invocation = f"inv-{self._testMethodName}"

    def use(self, session):
        main._client, main._session = fake_client(), session
        return session

    def context(self, entry_mode="fresh"):
        return SimpleNamespace(
            input={"input": "hello", "invocation_id": self.invocation}, entry_mode=entry_mode,
            shutdown=asyncio.Event(), cancel=asyncio.Event(),
            exit_for_recovery=AsyncMock(return_value="deferred"),
        )

    async def stream(self):
        return await main.streams.get_or_create(self.invocation)

    async def events(self, after=None):
        """The stream's events; only for closed streams."""
        stream = await self.stream()
        return [event async for event in stream.subscribe(after=after)]


class SessionTests(SampleTestCase):
    async def test_resumes_the_saved_session_or_creates_it(self):
        for metadata, expected in ((object(), "resumed"), (None, "created")):
            main._session = None
            client = fake_client(get_session_metadata=AsyncMock(return_value=metadata))
            with patch.object(main, "CopilotClient", return_value=client):
                self.assertEqual(await main._ensure_session(), expected)
            self.assertIs(main._client, client)

    async def test_a_failed_start_stops_the_cli(self):
        client = fake_client(start=AsyncMock(side_effect=RuntimeError("boom")))
        with patch.object(main, "CopilotClient", return_value=client):
            with self.assertRaises(RuntimeError):
                await main._ensure_session()
        client.force_stop.assert_awaited_once()
        self.assertIsNone(main._client)


class TurnTests(SampleTestCase):
    async def asyncSetUp(self):
        poll = patch.object(main, "POLL_SECONDS", 0.01)
        poll.start()
        self.addCleanup(poll.stop)

    async def test_waits_for_background_work_and_its_follow_up_turns(self):
        session = self.use(fake_session(processing=(False, True, False), running=(("shell",), (), ())))
        await main._run_turn("hello", lambda _event: None, asyncio.Event())
        session.send.assert_awaited_once_with("hello", mode="immediate")
        self.assertEqual(session.rpc.tasks.wait_for_pending.await_count, 3)
        self.assertEqual(session.handlers, [])

    async def test_a_completed_turn_streams_copilot_events_then_closes(self):
        self.use(fake_session(events=({"type": "assistant.message"}, {"type": "session.idle"})))
        await main.copilot_turn._fn(self.context())
        self.assertEqual(await self.events(), [
            {"sequence_number": 1, "type": "assistant.message"},
            {"sequence_number": 2, "type": "session.idle"},
        ])

    async def test_a_recovered_turn_continues_the_stream_and_tells_copilot(self):
        await (await self.stream()).emit({"sequence_number": 1, "type": "before.restart"})
        session = self.use(fake_session(events=({"type": "assistant.message"}, {"type": "session.idle"})))
        await main.copilot_turn._fn(self.context("recovered"))
        prompt = session.send.await_args.args[0]
        self.assertIn("restarted", prompt)
        self.assertIn("hello", prompt)
        self.assertEqual([e["type"] for e in await self.events(after=1)],
                         ["recovered", "assistant.message", "session.idle"])

    async def test_a_turn_that_finished_before_the_restart_does_not_rerun(self):
        await (await self.stream()).close()
        session = self.use(fake_session())
        await main.copilot_turn._fn(self.context("recovered"))
        session.send.assert_not_awaited()

    async def test_shutdown_pauses_the_turn_and_leaves_the_stream_open(self):
        session = self.use(fake_session(send=forever))
        ctx = self.context()
        task = asyncio.create_task(main.copilot_turn._fn(ctx))
        await asyncio.sleep(0.01)
        ctx.shutdown.set()
        self.assertEqual(await task, "deferred")
        session.abort.assert_not_awaited()
        await (await self.stream()).emit({"sequence_number": 1})  # still open

    async def test_a_steer_ends_this_turn_but_lets_copilot_keep_working(self):
        session = self.use(fake_session(events=()))  # sent; Copilot is still working
        ctx = self.context()
        task = asyncio.create_task(main.copilot_turn._fn(ctx))
        await asyncio.sleep(0.01)
        ctx.cancel.set()
        await asyncio.wait_for(task, 2)
        session.abort.assert_not_awaited()
        self.assertEqual([e["type"] for e in await self.events()], ["steered"])

    async def test_a_steer_waits_until_copilot_has_this_turns_message(self):
        opened = asyncio.Event()

        async def open_slowly():
            await opened.wait()
            return session

        session = fake_session(events=())
        ctx = self.context("recovered")
        with patch.object(main, "_ensure_session", side_effect=open_slowly):
            task = asyncio.create_task(main.copilot_turn._fn(ctx))
            ctx.cancel.set()
            await asyncio.sleep(0.01)
            self.assertFalse(task.done())
            opened.set()
            await asyncio.wait_for(task, 2)
        self.assertIn("restarted", session.send.await_args.args[0])
        self.assertEqual([e["type"] for e in await self.events()], ["recovered", "steered"])

    async def test_a_cli_that_exits_mid_reply_fails_the_turn(self):
        session = self.use(fake_session(events=()))  # no session.idle ever arrives
        session.rpc.metadata.is_processing = AsyncMock(side_effect=OSError("cli exited"))
        client = main._client
        with self.assertRaises(OSError):
            await asyncio.wait_for(main.copilot_turn._fn(self.context()), 2)
        client.force_stop.assert_awaited_once()
        self.assertEqual([e["type"] for e in await self.events()], ["error"])

    async def test_a_failed_turn_reports_the_error_and_resets_copilot(self):
        session = self.use(fake_session(send=AsyncMock(side_effect=OSError("cli died"))))
        client = main._client
        with self.assertRaises(OSError):
            await main.copilot_turn._fn(self.context())
        client.force_stop.assert_awaited_once()
        self.assertIsNone(main._session)
        self.assertEqual(await self.events(), [
            {"sequence_number": 1, "type": "error", "message": "cli died"}])
        self.assertEqual(session.handlers, [])


class HttpTests(SampleTestCase):
    def request(self, body, headers=None):
        async def json_body():
            return json.loads(body)

        return SimpleNamespace(
            json=json_body, headers=headers or {}, query_params={},
            state=SimpleNamespace(invocation_id=self.invocation),
        )

    async def test_rejects_a_missing_input(self):
        for body in ("[]", "{}", '{"input": " "}', "nope"):
            with self.subTest(body=body), patch.object(main.copilot_turn, "start", AsyncMock()) as start:
                response = await main.handle_invoke(self.request(body))
                self.assertEqual(response.status_code, 400)
                start.assert_not_awaited()

    async def test_starts_the_session_task_and_streams_its_events(self):
        async def start(task_id, input):
            stream = await main.streams.get(input["invocation_id"])
            await stream.emit({"sequence_number": 1, "type": "assistant.message"})
            await stream.close()

        with patch.object(main.copilot_turn, "start", AsyncMock(side_effect=start)) as starter:
            response = await main.handle_invoke(self.request('{"input": " hi "}'))
        starter.assert_awaited_once_with(
            task_id="copilot", input={"input": "hi", "invocation_id": self.invocation})
        body = await collect(response)
        self.assertIn('id: 1\ndata: {"sequence_number": 1, "type": "assistant.message"}', body)
        self.assertTrue(body.rstrip().endswith('"session_id": "local"}'))

    async def test_reconnect_skips_events_the_client_already_has(self):
        stream = await self.stream()
        for n in (1, 2):
            await stream.emit({"sequence_number": n})
        await stream.close()
        response = await main.handle_get(self.request("{}", {"last-event-id": "1"}))
        body = await collect(response)
        self.assertNotIn("id: 1\n", body)
        self.assertIn("id: 2\n", body)

    async def test_shutdown_ends_open_responses_but_not_the_stream(self):
        stream = await self.stream()
        await stream.emit({"sequence_number": 1})
        response = main._sse(stream, self.invocation)
        body = asyncio.ensure_future(collect(response))
        await asyncio.sleep(0.01)
        for callback in main.app._pre_shutdown_callbacks:
            callback()
        text = await asyncio.wait_for(body, 2)
        self.assertIn("id: 1\n", text)
        self.assertNotIn("event: done", text)
        await stream.emit({"sequence_number": 2})  # still open for the resumed turn

    async def test_reconnect_to_an_unknown_invocation_is_404(self):
        response = await main.handle_get(self.request("{}"))
        self.assertEqual(response.status_code, 404)


if __name__ == "__main__":
    unittest.main()