"""Focused tests for the resilient Copilot sample. No network or Copilot CLI."""

import asyncio
import io
import json
import os
from pathlib import Path
import sys
import tarfile
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

SRC = Path(__file__).resolve().parents[1] / "src" / "resilient-copilot"
sys.path.insert(0, str(SRC))

import agent  # noqa: E402
import copilot_session  # noqa: E402
import main  # noqa: E402
import store  # noqa: E402
from copilot.session_events import SessionEventType  # noqa: E402


class FakeStream:
    def __init__(self, last_cursor=0, events=()):
        self.frames = []
        self._last = last_cursor
        self._events = list(events)
        self.close = AsyncMock()

    async def last_cursor(self):
        return self._last

    async def emit(self, frame):
        self.frames.append(frame)

    async def subscribe(self, after=None):
        for event in self._events:
            if after is None or event["sequence_number"] > after:
                yield event


class FakeEvent:
    def __init__(self, kind):
        self.kind = kind

    def to_dict(self):
        return {"type": self.kind}


class FakeHarness:
    """Stands in for CopilotHarness; records what the turn asks of it."""

    instances = []
    block = False

    def __init__(self, invocation_id, task_id, on_question):
        self.invocation_id = invocation_id
        self.task_id = task_id
        self.on_question = on_question
        self.accepting = True
        self.session = None
        self.sent = []
        self.resumed = None
        self.abort = AsyncMock()
        self.close = AsyncMock(side_effect=self._close)
        FakeHarness.instances.append(self)

    async def start(self, session_id, config_dir, *, resume):
        self.resumed = resume
        config_dir.mkdir(parents=True, exist_ok=True)
        (config_dir / "session-store.db").write_text(f"turn {len(self.instances)}")
        self.session = object()

    async def _close(self):
        self.accepting = False
        self.session = None

    async def send(self, prompt, mode="enqueue"):
        self.sent.append((prompt, mode))
        return "message-id"

    async def events(self):
        yield FakeEvent("assistant.message")
        if FakeHarness.block:
            await asyncio.Future()

    def answer_elicitation(self, elicitation_id, decision):
        return False


class SampleTestCase(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        env = patch.dict(os.environ, {"FOUNDRY_PROJECT_ENDPOINT": ""})
        env.start()
        self.addCleanup(env.stop)
        self.snapshots = store.SessionSnapshotStore(self.root / "snapshots")
        self.controls = store.ItemStore("controls", self.root / "controls")
        self.invocations = store.ItemStore("invocations", self.root / "invocations")
        self.stream = FakeStream()
        FakeHarness.instances = []
        FakeHarness.block = False
        agent._LIVE.clear()
        agent._STARTING.clear()
        for target, name, value in (
            (agent, "_CONFIG_ROOT", self.root / "config"),
            (agent, "_SNAPSHOT_STORE", self.snapshots),
            (agent, "_CONTROL_STORE", self.controls),
            (agent, "_INVOCATION_STORE", self.invocations),
            (main, "_INVOCATION_STORE", self.invocations),
            (agent, "CopilotHarness", FakeHarness),
            (agent.streams, "get_or_create", AsyncMock(return_value=self.stream)),
        ):
            patcher = patch.object(target, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def context(self, *, entry_mode="fresh", recovery_count=0, prompt="hello"):
        return SimpleNamespace(
            input={"prompt": prompt, "session_id": "session", "invocation_id": "inv"},
            entry_mode=entry_mode,
            recovery_count=recovery_count,
            task_id="copilot-session",
            input_id="framework-input",
            cancel=asyncio.Event(),
            shutdown=asyncio.Event(),
            timeout_exceeded=False,
            exit_for_recovery=AsyncMock(return_value="deferred"),
        )

    @staticmethod
    def request(body=None, *, session_id="session", invocation_id="inv", accept=None,
                query=b""):
        sent = False

        async def receive():
            nonlocal sent
            if sent:
                return {"type": "http.disconnect"}
            sent = True
            return {"type": "http.request", "body": json.dumps(body).encode()}

        headers = [(b"accept", accept.encode())] if accept else []
        request = main.Request(
            {"type": "http", "method": "POST", "path": "/invocations",
             "query_string": query, "headers": headers},
            receive,
        )
        request.state.session_id = session_id
        request.state.invocation_id = invocation_id
        request.state.call_id = "call"
        return request


class SnapshotTests(SampleTestCase):
    async def test_snapshot_round_trip_replaces_a_stale_local_copy(self):
        source = self.root / "source"
        (source / "session-state").mkdir(parents=True)
        (source / "session-store.db").write_text("latest")
        await self.snapshots.save("session", source)

        target = self.root / "target"
        target.mkdir()
        (target / "session-store.db").write_text("stale")
        self.assertTrue(await self.snapshots.restore("session", target))
        self.assertEqual((target / "session-store.db").read_text(), "latest")

    async def test_restore_without_a_snapshot_keeps_local_files(self):
        target = self.root / "target"
        target.mkdir()
        (target / "session-store.db").write_text("local")
        self.assertFalse(await self.snapshots.restore("session", target))
        self.assertEqual((target / "session-store.db").read_text(), "local")

    def test_unsafe_archive_members_are_rejected(self):
        for name in ("../escape.txt", "dir\\escape.txt", "/abs.txt"):
            with self.subTest(name=name):
                blob = io.BytesIO()
                with tarfile.open(fileobj=blob, mode="w:gz") as archive:
                    info = tarfile.TarInfo(name)
                    info.size = 1
                    archive.addfile(info, io.BytesIO(b"x"))
                destination = self.root / "dest"
                destination.mkdir(exist_ok=True)
                (destination / "keep").write_text("keep")
                with self.assertRaisesRegex(ValueError, "Unsafe snapshot"):
                    store._unpack_dir(blob.getvalue(), destination)
                self.assertEqual((destination / "keep").read_text(), "keep")
                self.assertFalse((self.root / "escape.txt").exists())

    def test_session_id_is_validated_and_hashed(self):
        with self.assertRaises(ValueError):
            store.session_storage_key("../escape")
        self.assertEqual(len(store.session_storage_key("session")), 64)


class TurnTests(SampleTestCase):
    async def test_turn_streams_checkpoints_and_completes(self):
        self.assertTrue(agent.reserve_turn("session", "inv"))
        with self.assertLogs(agent.logger, "INFO") as logs:
            await agent.copilot_agent._fn(self.context())
        self.assertNotIn("session", agent._STARTING)
        self.assertIn("resilient-copilot: turn completed and checkpointed",
                      "\n".join(logs.output))
        self.assertEqual(
            [frame.get("type") for frame in self.stream.frames],
            ["turn_start", "assistant.message", "turn_complete"],
        )
        self.assertEqual(
            [frame["sequence_number"] for frame in self.stream.frames], [1, 2, 3]
        )
        harness = FakeHarness.instances[-1]
        self.assertFalse(harness.resumed)
        self.assertEqual(harness.sent, [("hello", "enqueue")])
        self.assertEqual((await self.invocations.get("inv"))["status"], "completed")
        self.stream.close.assert_awaited_once()
        restored = self.root / "restored"
        self.assertTrue(await self.snapshots.restore("session", restored))
        self.assertNotIn("session", agent._LIVE)

    async def test_recovered_turn_restores_resumes_and_resends(self):
        await agent.copilot_agent._fn(self.context())
        # The replacement replica has no local session files.
        for path in sorted((self.root / "config").rglob("*"), reverse=True):
            path.unlink() if path.is_file() else path.rmdir()
        self.stream = FakeStream(last_cursor=3)
        with patch.object(agent.streams, "get_or_create", AsyncMock(return_value=self.stream)):
            await self.invocations.put("inv", {"status": "running", "task_id": "copilot-session"})
            await agent.copilot_agent._fn(
                self.context(entry_mode="recovered", recovery_count=1)
            )
        harness = FakeHarness.instances[-1]
        self.assertTrue(harness.resumed)
        self.assertEqual(harness.sent, [("hello", "enqueue")])
        first = self.stream.frames[0]
        self.assertEqual(first["type"], "recovered")
        self.assertEqual(first["sequence_number"], 1_000_000_001)

    async def test_shutdown_checkpoints_and_defers_to_recovery(self):
        FakeHarness.block = True
        ctx = self.context()
        task = asyncio.create_task(agent.copilot_agent._fn(ctx))
        while not FakeHarness.instances or not FakeHarness.instances[-1].sent:
            await asyncio.sleep(0)
        ctx.shutdown.set()
        self.assertEqual(await asyncio.wait_for(task, 2), "deferred")
        ctx.exit_for_recovery.assert_awaited_once()
        FakeHarness.instances[-1].abort.assert_awaited_once()
        self.assertEqual((await self.invocations.get("inv"))["status"], "running")
        self.assertTrue(await self.snapshots.restore("session", self.root / "r"))

    async def test_cancel_stops_the_turn(self):
        FakeHarness.block = True
        ctx = self.context()
        task = asyncio.create_task(agent.copilot_agent._fn(ctx))
        while not FakeHarness.instances or not FakeHarness.instances[-1].sent:
            await asyncio.sleep(0)
        ctx.cancel.set()
        await asyncio.wait_for(task, 2)
        self.assertEqual((await self.invocations.get("inv"))["status"], "cancelled")
        self.assertEqual(self.stream.frames[-1]["type"], "cancelled")

    async def test_failed_turn_is_recorded_and_logged(self):
        async def broken_send(self, prompt, mode="enqueue"):
            raise RuntimeError("model unavailable")

        with patch.object(FakeHarness, "send", broken_send), self.assertLogs(
            agent.logger, "ERROR"
        ) as logs, self.assertRaisesRegex(RuntimeError, "model unavailable"):
            await agent.copilot_agent._fn(self.context())
        self.assertIn("resilient-copilot: turn failed", "\n".join(logs.output))
        self.assertEqual((await self.invocations.get("inv"))["status"], "failed")
        self.assertEqual(self.stream.frames[-1]["type"], "turn_failed")

    async def test_failed_restore_keeps_the_durable_snapshot(self):
        config_dir = agent._config_dir_for("session")
        config_dir.mkdir(parents=True)
        (config_dir / "session-store.db").write_text("durable")
        await self.snapshots.save("session", config_dir)
        (config_dir / "session-store.db").write_text("stale")
        with patch.object(self.snapshots, "restore",
                          AsyncMock(side_effect=RuntimeError("store down"))), \
                self.assertLogs(agent.logger, "ERROR"), \
                self.assertRaisesRegex(RuntimeError, "store down"):
            await agent.copilot_agent._fn(self.context())
        restored = self.root / "restored"
        self.assertTrue(await self.snapshots.restore("session", restored))
        self.assertEqual((restored / "session-store.db").read_text(), "durable")

    async def test_failed_stop_still_snapshots_a_started_session(self):
        calls = 0

        async def stop_fails_once(harness):
            nonlocal calls
            calls += 1
            harness.accepting = False
            harness.session = None  # Like CopilotHarness.close, even on failure.
            if calls == 1:
                raise RuntimeError("stop failed")

        with patch.object(FakeHarness, "_close", stop_fails_once), \
                self.assertLogs(agent.logger, "ERROR"), \
                self.assertRaisesRegex(RuntimeError, "stop failed"):
            await agent.copilot_agent._fn(self.context())
        restored = self.root / "restored"
        self.assertTrue(await self.snapshots.restore("session", restored))
        self.assertEqual((restored / "session-store.db").read_text(), "turn 1")

    @staticmethod
    def rpc_session(*, fail=False, after_response=None):
        """Fake session whose RPC client orders work like the SDK reader thread."""

        async def request(method, params, *, on_response_inline):
            loop = asyncio.get_running_loop()
            future = loop.create_future()
            if fail:
                loop.call_soon_threadsafe(future.set_exception, RuntimeError("x"))
            else:
                result = {"messageId": "m"}
                on_response_inline(result)
                loop.call_soon_threadsafe(future.set_result, result)
                if after_response is not None:
                    # An event read right after the response, before send() resumes.
                    loop.call_soon_threadsafe(after_response)
            return await future

        return SimpleNamespace(session_id="s", _client=SimpleNamespace(request=request))

    @staticmethod
    def idle():
        return SimpleNamespace(type=SessionEventType.SESSION_IDLE,
                               data=SimpleNamespace(), agent_id=None)

    async def test_harness_ends_on_an_idle_from_a_failed_send(self):
        # A send that fails must not make an earlier idle look stale.
        harness = copilot_session.CopilotHarness("inv", "task", AsyncMock())
        harness.session = self.rpc_session(fail=True)
        idle = self.idle()
        harness._on_event(idle)
        with self.assertRaises(RuntimeError):
            await harness.send("steer", mode="immediate")
        events = [event async for event in harness.events()]
        self.assertEqual(events, [idle])

    async def test_idle_queued_before_a_native_send_does_not_end_the_turn(self):
        harness = copilot_session.CopilotHarness("inv", "task", AsyncMock())
        harness.session = self.rpc_session()
        stale = self.idle()
        harness._on_event(stale)
        await harness.send("steer", mode="immediate")
        fresh = self.idle()
        harness._on_event(fresh)
        events = [event async for event in harness.events()]
        self.assertEqual(events, [stale, fresh])

    async def test_idle_right_after_the_send_response_ends_the_turn(self):
        harness = copilot_session.CopilotHarness("inv", "task", AsyncMock())
        idle = self.idle()
        harness.session = self.rpc_session(after_response=lambda: harness._on_event(idle))
        await harness.send("steer", mode="immediate")

        async def collect():
            return [event async for event in harness.events()]

        self.assertEqual(await asyncio.wait_for(collect(), timeout=2), [idle])

    async def test_events_queued_behind_the_parent_idle_still_end_the_turn(self):
        harness = copilot_session.CopilotHarness("inv", "task", AsyncMock())
        parent = self.idle()
        child = SimpleNamespace(type=SessionEventType.SESSION_IDLE,
                                data=SimpleNamespace(), agent_id="subagent")
        harness._on_event(parent)
        harness._on_event(child)

        async def collect():
            return [event async for event in harness.events()]

        self.assertEqual(await asyncio.wait_for(collect(), timeout=2), [parent, child])


class HttpTests(SampleTestCase):
    def setUp(self):
        super().setUp()
        backend = patch.object(main.CopilotHarness, "has_backend", return_value=True)
        backend.start()
        self.addCleanup(backend.stop)

    async def test_string_or_object_input_starts_a_turn(self):
        for body in ("hello", {"input": "hello"}):
            with self.subTest(body=body), patch.object(
                main.copilot_agent, "start", AsyncMock()
            ) as start, patch.object(main.streams, "get_or_create",
                                     AsyncMock(return_value=FakeStream())):
                invocation_id = f"inv-{type(body).__name__}"
                agent._STARTING.clear()  # The mocked start never runs the turn.
                response = await main.handle_invoke(
                    self.request(body, invocation_id=invocation_id)
                )
                self.assertEqual(response.status_code, 202)
                self.assertEqual(json.loads(response.body)["action"], "start")
                self.assertEqual(start.await_args.kwargs["input"]["prompt"], "hello")

    async def test_invalid_requests_are_rejected(self):
        for body in ({"input": ""}, {"input": "hi", "mode": "later"}, 42):
            with self.subTest(body=body):
                response = await main.handle_invoke(self.request(body))
                self.assertEqual(response.status_code, 400)

    async def test_reused_invocation_id_is_rejected(self):
        await self.invocations.put("inv", {"status": "completed", "task_id": "copilot-session"})
        with patch.object(main.copilot_agent, "start", AsyncMock()) as start:
            response = await main.handle_invoke(self.request("hello"))
        self.assertEqual(response.status_code, 409)
        start.assert_not_awaited()

    async def test_input_to_a_live_turn_steers_or_queues_natively(self):
        harness = FakeHarness("live-inv", "copilot-session", AsyncMock())
        harness.session = object()
        agent._LIVE["session"] = harness
        with patch.object(main.copilot_agent, "start", AsyncMock()) as start:
            steer = await main.handle_invoke(
                self.request({"input": "faster", "mode": "immediate"}, invocation_id="i2")
            )
            queue = await main.handle_invoke(self.request("then this", invocation_id="i3"))
        start.assert_not_awaited()
        self.assertEqual(harness.sent, [("faster", "immediate"), ("then this", "enqueue")])
        self.assertEqual(json.loads(steer.body)["action"], "steer")
        self.assertEqual(json.loads(queue.body)["action"], "queue")
        self.assertEqual(json.loads(steer.body)["invocation_id"], "live-inv")

    async def test_answer_resolves_a_live_question(self):
        key = store.session_storage_key("session")
        await self.controls.put(key, {"questions": {"q1": {"elicitation_id": "q1"}}})
        harness = FakeHarness("live-inv", "copilot-session", AsyncMock())
        harness.session = object()
        harness.answer_elicitation = lambda eid, decision: eid == "q1"
        agent._LIVE["session"] = harness
        response = await main.handle_invoke(self.request(
            {"elicitation_id": "q1", "action": "accept", "content": {"ok": True}},
            invocation_id="answer",
        ))
        self.assertEqual(response.status_code, 202)
        self.assertEqual(json.loads(response.body)["action"], "answer")
        self.assertEqual(harness.sent, [])
        self.assertEqual((await self.controls.get(key))["questions"], {})

    async def test_answer_after_a_restart_starts_a_turn_with_the_decision(self):
        key = store.session_storage_key("session")
        await self.controls.put(key, {"questions": {"q1": {"elicitation_id": "q1"}}})
        with patch.object(main.copilot_agent, "start", AsyncMock()) as start, patch.object(
            main.streams, "get_or_create", AsyncMock(return_value=FakeStream())
        ):
            response = await main.handle_invoke(self.request(
                {"elicitation_id": "q1", "action": "decline"}, invocation_id="answer"
            ))
        self.assertEqual(response.status_code, 202)
        # The answer is the new turn's prompt, so crash recovery sends it again.
        prompt = start.await_args.kwargs["input"]["prompt"]
        self.assertIn('"elicitation_id": "q1"', prompt)
        self.assertIn('"action": "decline"', prompt)
        self.assertEqual((await self.controls.get(key))["questions"], {})
        again = await main.handle_invoke(self.request(
            {"elicitation_id": "q1", "action": "decline"}, invocation_id="again"
        ))
        self.assertEqual(again.status_code, 400)

    async def test_answer_is_kept_when_its_turn_cannot_start(self):
        key = store.session_storage_key("session")
        await self.controls.put(key, {"questions": {"q1": {"elicitation_id": "q1"}}})
        with patch.object(main.copilot_agent, "start",
                          AsyncMock(side_effect=RuntimeError("busy"))), patch.object(
            main.streams, "get_or_create", AsyncMock(return_value=FakeStream())
        ):
            response = await main.handle_invoke(self.request(
                {"elicitation_id": "q1", "action": "accept"}, invocation_id="answer"
            ))
        self.assertEqual(response.status_code, 503)
        self.assertIn("q1", (await self.controls.get(key))["questions"])
        self.assertNotIn("session", agent._STARTING)

    async def test_concurrent_requests_start_only_one_turn(self):
        gate = asyncio.Event()

        async def slow_stream(_invocation_id):
            await gate.wait()
            return FakeStream()

        with patch.object(main.copilot_agent, "start", AsyncMock()) as start, patch.object(
            main.streams, "get_or_create", AsyncMock(side_effect=slow_stream)
        ):
            first = asyncio.create_task(
                main.handle_invoke(self.request("first", invocation_id="i1"))
            )
            while "session" not in agent._STARTING:
                await asyncio.sleep(0)
            second = await asyncio.wait_for(
                main.handle_invoke(self.request("second", invocation_id="i2")), timeout=2
            )
            gate.set()
            self.assertEqual((await first).status_code, 202)
        self.assertEqual(second.status_code, 409)
        start.assert_awaited_once()
        # The started turn releases the reservation when it ends.
        agent.release_turn("session", "i1")
        self.assertNotIn("session", agent._STARTING)

    def test_a_start_reservation_whose_turn_never_ran_expires(self):
        with patch.object(agent.time, "monotonic", return_value=1000.0):
            self.assertTrue(agent.reserve_turn("session", "i1"))
            self.assertFalse(agent.reserve_turn("session", "i2"))
        later = 1000.0 + agent._START_RESERVATION_SECONDS
        with patch.object(agent.time, "monotonic", return_value=later):
            self.assertTrue(agent.reserve_turn("session", "i2"))
        agent.release_turn("session", "i1")  # A late exit must not free i2.
        self.assertIn("session", agent._STARTING)

    async def test_answer_is_kept_when_its_stream_cannot_be_created(self):
        key = store.session_storage_key("session")
        await self.controls.put(key, {"questions": {"q1": {"elicitation_id": "q1"}}})
        with patch.object(main.copilot_agent, "start", AsyncMock()) as start, patch.object(
            main.streams, "get_or_create", AsyncMock(side_effect=RuntimeError("down"))
        ):
            response = await main.handle_invoke(self.request(
                {"elicitation_id": "q1", "action": "accept"}, invocation_id="answer"
            ))
        self.assertEqual(response.status_code, 503)
        start.assert_not_awaited()
        self.assertIn("q1", (await self.controls.get(key))["questions"])

    async def test_cancel_targets_only_the_invocations_own_run(self):
        await self.invocations.put("inv", {
            "status": "running", "task_id": "copilot-session",
            "framework_input_id": "framework-input",
        })
        run = SimpleNamespace(cancel=AsyncMock())
        with patch.object(main.copilot_agent, "get_active_run",
                          AsyncMock(return_value=run)) as get_run:
            response = await main.handle_cancel(self.request())
            other = await main.handle_cancel(self.request(session_id="other"))
        self.assertEqual(response.status_code, 200)
        get_run.assert_awaited_once_with("copilot-session", "framework-input")
        run.cancel.assert_awaited_once()
        self.assertEqual(other.status_code, 404)

    async def test_status_is_scoped_to_the_callers_session(self):
        await self.invocations.put("inv", {
            "status": "running", "task_id": "copilot-session",
            "framework_input_id": "framework-input",
        })
        own = await main.handle_get(self.request())
        self.assertEqual(json.loads(own.body)["status"], "running")
        self.assertNotIn("framework_input_id", json.loads(own.body))
        other = await main.handle_get(self.request(session_id="other"))
        self.assertEqual(other.status_code, 404)
        missing = await main.handle_get(self.request(session_id=""))
        self.assertEqual(missing.status_code, 400)

    async def test_sse_reconnect_replays_after_last_event_id(self):
        await self.invocations.put("inv", {"status": "completed", "task_id": "copilot-session"})
        events = [{"sequence_number": n, "type": "event"} for n in (1, 2, 3)]
        with patch.object(main.streams, "get_or_create",
                          AsyncMock(return_value=FakeStream(3, events))):
            response = await main.handle_get(self.request(
                accept="text/event-stream", query=b"last_event_id=1"
            ))
            body = b"".join([chunk async for chunk in response.body_iterator]).decode()
        self.assertNotIn("id: 1\n", body)
        self.assertIn("id: 2\n", body)
        self.assertIn("id: 3\n", body)
        self.assertIn("event: done", body)

    async def test_reconnect_does_not_close_a_finalizing_local_turn(self):
        # Terminal status is written before the turn emits its last frame.
        await self.invocations.put("inv", {"status": "completed", "task_id": "copilot-session"})
        agent._LIVE["session"] = FakeHarness("inv", "copilot-session", AsyncMock())
        stream = FakeStream(1, [{"sequence_number": 1, "type": "event"}])
        with patch.object(main.streams, "get_or_create", AsyncMock(return_value=stream)):
            await main.handle_get(self.request(accept="text/event-stream"))
            stream.close.assert_not_awaited()
            agent._LIVE.clear()
            await main.handle_get(self.request(accept="text/event-stream"))
            stream.close.assert_awaited_once()


if __name__ == "__main__":
    unittest.main()
