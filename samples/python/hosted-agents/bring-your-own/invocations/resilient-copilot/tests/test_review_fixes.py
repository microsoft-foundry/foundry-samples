import asyncio
import base64
import copy
import importlib
import io
import json
import os
from pathlib import Path, PurePosixPath
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
import threading
from types import SimpleNamespace
import unittest
import uuid
from unittest.mock import AsyncMock, patch


SRC = Path(__file__).resolve().parents[1] / "src" / "resilient-copilot"
sys.path.insert(0, str(SRC))

import agent
from azure.ai.agentserver.core.storage import (
    FoundryStateStore,
    FoundryStorageConflictError,
    FoundryStoragePreconditionError,
)
from azure.ai.agentserver.core.tasks import TaskContext
from copilot._jsonrpc import JsonRpcClient
from copilot.session import CopilotSession
from copilot.session_events import SessionEventType
from copilot.session_events import SessionEvent
from copilot_session import (
    CopilotHarness,
    CopilotSessionError,
    ElicitationDecisionRequest,
    ElicitationRequest,
    HarnessClosingError,
    SendInterruptedError,
    IdleBoundary,
    NativeInputRequest,
    TodoCheckpointRequest,
)
import store as snapshot_module
import copilot_session as copilot_session_module
from store import (
    SessionSnapshotStore,
    SnapshotOwnershipError,
    SnapshotTooLargeError,
    InvocationIdConflictError,
    InvocationStatusStore,
    _pack_dir,
    _unpack_dir,
    session_storage_key,
    todo_fingerprint,
    validate_session_id,
)
import main


class SnapshotSafetyTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def test_fingerprint_rejects_core_links_before_any_target_read(self):
        for name in ("session.db", "plan.md"):
            with self.subTest(name=name):
                workspace = self.root / name.replace(".", "-")
                workspace.mkdir()
                linked = workspace / name
                with patch.object(
                    Path,
                    "is_symlink",
                    autospec=True,
                    side_effect=lambda path: path == linked,
                ), patch.object(
                    snapshot_module.sqlite3, "connect"
                ) as connect, patch.object(
                    Path, "read_bytes", autospec=True
                ) as read:
                    with self.assertRaisesRegex(ValueError, "regular file"):
                        todo_fingerprint(workspace)
                connect.assert_not_called()
                read.assert_not_called()

    def test_session_ids_are_validated_and_filesystem_keys_are_hashed(self):
        valid = "A_b-9" * 20
        self.assertEqual(validate_session_id(valid), valid)
        key = session_storage_key(valid)
        self.assertEqual(len(key), 64)
        self.assertNotIn(valid, key)
        for invalid in (
            "",
            "../escape",
            r"..\escape",
            "/absolute",
            r"C:\absolute",
            "has/slash",
            "has\\slash",
            "x" * 121,
            "é",
        ):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                validate_session_id(invalid)

    def test_pack_skips_links_before_database_or_jsonl_reads(self):
        source = self.root / "source"
        source.mkdir()
        (source / "keep.txt").write_text("keep", encoding="utf-8")
        link_names = {"linked.db", "linked.jsonl", "linked.txt"}
        for name in link_names:
            (source / name).write_text("outside fixture\n", encoding="utf-8")
        with patch.object(
            Path,
            "is_symlink",
            autospec=True,
            side_effect=lambda item: item.name in link_names,
        ), patch.object(snapshot_module, "_sqlite_backup") as backup, patch.object(
            snapshot_module, "_complete_jsonl_prefix_size"
        ) as prefix:
            blob = _pack_dir(source, live=True)
        backup.assert_not_called()
        prefix.assert_not_called()
        with tarfile.open(fileobj=io.BytesIO(blob), mode="r:gz") as archive:
            self.assertEqual(archive.getnames(), ["keep.txt"])

    def test_pack_and_restore_exclude_real_outside_and_broken_symlinks(self):
        source = self.root / "source"
        source.mkdir()
        outside = self.root / "outside.txt"
        outside.write_text("outside fixture\n", encoding="utf-8")
        (source / "keep.txt").write_text("keep", encoding="utf-8")
        try:
            for name in ("linked.db", "linked.jsonl", "linked.txt"):
                (source / name).symlink_to(outside)
            (source / "broken.db").symlink_to(self.root / "missing")
        except OSError as exc:
            if getattr(exc, "winerror", None) == 1314:
                self.skipTest("Windows symlink privilege is unavailable")
            raise
        for live in (False, True):
            with self.subTest(live=live):
                blob = _pack_dir(source, live=live)
                with tarfile.open(fileobj=io.BytesIO(blob), mode="r:gz") as archive:
                    self.assertEqual(archive.getnames(), ["keep.txt"])
                destination = self.root / f"restored-{live}"
                _unpack_dir(blob, destination)
                self.assertEqual((destination / "keep.txt").read_text(), "keep")
                self.assertEqual(
                    list(destination.iterdir()), [destination / "keep.txt"]
                )
        self.assertEqual(outside.read_text(), "outside fixture\n")

    def test_archive_rejects_traversal_before_replacing_destination(self):
        destination = self.root / "destination"
        destination.mkdir()
        (destination / "keep.txt").write_text("keep", encoding="utf-8")
        blob = io.BytesIO()
        with tarfile.open(fileobj=blob, mode="w:gz") as archive:
            info = tarfile.TarInfo("../escape.txt")
            info.size = 3
            archive.addfile(info, io.BytesIO(b"bad"))
        with self.assertRaisesRegex(ValueError, "Unsafe snapshot"):
            _unpack_dir(blob.getvalue(), destination)
        self.assertEqual((destination / "keep.txt").read_text(), "keep")
        self.assertFalse((self.root / "escape.txt").exists())

    def test_archive_restores_legacy_windows_member_names_safely(self):
        blob = io.BytesIO()
        with tarfile.open(fileobj=blob, mode="w:gz") as archive:
            info = tarfile.TarInfo(r"session-state\test\value.txt")
            info.size = 2
            archive.addfile(info, io.BytesIO(b"ok"))
        destination = self.root / "destination"
        _unpack_dir(blob.getvalue(), destination)
        self.assertEqual(
            (destination / "session-state" / "test" / "value.txt").read_text(),
            "ok",
        )

    async def test_local_restore_reads_legacy_filename_into_safe_directory(self):
        source = self.root / "source"
        source.mkdir()
        (source / "session-store.db").write_bytes(b"db")
        snapshots = SessionSnapshotStore(self.root / "snapshots")
        snapshots._use_state_store = False
        snapshots._legacy_path("legacy").write_bytes(_pack_dir(source))
        destination = self.root / session_storage_key("legacy")
        self.assertTrue(await snapshots.restore("legacy", destination))
        self.assertEqual((destination / "session-store.db").read_bytes(), b"db")

    def _session_archive(self, owner):
        source = self.root / f"source-{owner}"
        (source / "session-state" / owner).mkdir(parents=True)
        (source / "session-store.db").write_bytes(owner.encode())
        (source / "session-state" / owner / "session.db").write_bytes(b"db")
        return _pack_dir(source)

    async def test_legacy_snapshot_name_never_reads_another_sessions_snapshot(self):
        # A valid session id equal to another id's storage key names that
        # session's current file under the legacy (raw-id) scheme.
        other = "other-session"
        colliding = session_storage_key(other)
        snapshots = SessionSnapshotStore(self.root / "snapshots")
        snapshots._use_state_store = False
        snapshots._path(other).write_bytes(self._session_archive(other))
        self.assertEqual(snapshots._legacy_path(colliding), snapshots._path(other))

        self.assertFalse(await snapshots.restore(colliding, self.root / "restored"))
        await snapshots.delete(colliding)
        self.assertTrue(snapshots._path(other).exists())

        # A legacy file the colliding session really owns still migrates.
        snapshots._path(other).write_bytes(self._session_archive(colliding))
        self.assertTrue(await snapshots.restore(colliding, self.root / "owned"))

    async def test_restore_can_ignore_pre_hash_snapshots(self):
        snapshots = SessionSnapshotStore(self.root / "snapshots")
        snapshots._use_state_store = False
        snapshots._legacy_path("legacy").write_bytes(self._session_archive("legacy"))
        self.assertFalse(
            await snapshots.restore(
                "legacy", self.root / "skipped", include_legacy=False
            )
        )
        self.assertTrue(await snapshots.restore("legacy", self.root / "restored"))

    async def test_failed_restore_does_not_vouch_for_the_old_local_copy(self):
        snapshots = SessionSnapshotStore(self.root / "snapshots")
        snapshots._use_state_store = True
        snapshots._store = SimpleNamespace(
            get_item=AsyncMock(
                return_value=SimpleNamespace(
                    value={"tar_gz_b64": base64.b64encode(b"not a tar").decode()},
                    etag="etag-successor",
                    tags={},
                )
            )
        )
        with self.assertRaises(tarfile.TarError):
            await snapshots.restore("test", self.root / "restored")
        self.assertIsNone(snapshots.committed_etag("test"))

    async def test_snapshot_commit_is_fenced_by_ownership_and_etag(self):
        config = self.root / "config"
        config.mkdir()
        snapshots = SessionSnapshotStore(self.root / "snapshots")
        snapshots._use_state_store = True
        cloud = SimpleNamespace(
            create_item=AsyncMock(return_value=SimpleNamespace(etag="etag-1")),
            set_item=AsyncMock(return_value=SimpleNamespace(etag="etag-2")),
            get_item=AsyncMock(
                return_value=SimpleNamespace(etag="etag-other", tags={})
            ),
        )
        snapshots._store = cloud
        selection = patch.object(
            SessionSnapshotStore,
            "_snapshot_selection",
            return_value=([], set(), set(), None, {}),
        )
        with selection, patch.object(snapshot_module, "_pack_selected", return_value=b"x"):
            # Ownership lost while packing: nothing is committed.
            with self.assertRaises(SnapshotOwnershipError):
                await snapshots.save("test", config, may_commit=lambda: False)
            cloud.create_item.assert_not_awaited()
            # First commit creates; later ones are conditioned on its ETag.
            await snapshots.save("test", config, may_commit=lambda: True)
            cloud.create_item.assert_awaited_once()
            await snapshots.save("test", config)
            self.assertEqual(cloud.set_item.await_args.kwargs["if_match"], "etag-1")
            self.assertEqual(snapshots.committed_etag("test"), "etag-2")
            # A successor committed in between: refuse, and forget the ETag.
            cloud.set_item.side_effect = FoundryStoragePreconditionError("changed")
            with self.assertRaises(SnapshotOwnershipError):
                await snapshots.save("test", config)
            self.assertIsNone(snapshots.committed_etag("test"))
            # Without a known ETag, a commit never replaces an existing item.
            cloud.create_item.side_effect = FoundryStorageConflictError("exists")
            with self.assertRaises(SnapshotOwnershipError):
                await snapshots.save("test", config)

            # The client retried a create whose response was lost: the stored
            # item carries this attempt's write id, so it is not a conflict.
            async def applied_then_conflict(key, value, tags=None):
                cloud.get_item.return_value = SimpleNamespace(
                    etag="etag-landed", tags=dict(tags)
                )
                raise FoundryStorageConflictError("exists")

            cloud.create_item.side_effect = applied_then_conflict
            await snapshots.save("test", config)
            self.assertEqual(snapshots.committed_etag("test"), "etag-landed")

    async def test_state_store_limits_serialized_value_including_base64(self):
        config = self.root / "config"
        config.mkdir()
        snapshots = SessionSnapshotStore(self.root / "snapshots")
        snapshots._use_state_store = True
        cloud = SimpleNamespace(
            create_item=AsyncMock(return_value=SimpleNamespace(etag="etag-1")),
            set_item=AsyncMock(),
        )
        snapshots._store = cloud
        with patch.object(
            SessionSnapshotStore,
            "_snapshot_selection",
            return_value=([], set(), set(), None, {}),
        ), patch.object(
            snapshot_module, "_pack_selected", return_value=b"x" * 749_985
        ):
            await snapshots.save("test", config)
        cloud.create_item.assert_awaited_once()

        cloud.create_item.reset_mock()
        with patch.object(
            SessionSnapshotStore,
            "_snapshot_selection",
            return_value=([], set(), set(), None, {}),
        ), patch.object(
            snapshot_module, "_pack_selected", return_value=b"x" * 749_986
        ), self.assertRaisesRegex(
            SnapshotTooLargeError, "1 MB serialized JSON"
        ):
            await snapshots.save("test", config)
        cloud.create_item.assert_not_awaited()
        cloud.set_item.assert_not_awaited()

    def test_live_jsonl_prefix_is_streamed_without_read_bytes(self):
        config = self.root / "config"
        config.mkdir()
        complete = b'{"type":"saved"}\n' * 10_000
        (config / "events.jsonl").write_bytes(complete + b'{"partial":')

        with patch.object(
            Path,
            "read_bytes",
            side_effect=AssertionError("live JSONL must be streamed"),
        ):
            blob = _pack_dir(config, live=True)

        with tarfile.open(fileobj=io.BytesIO(blob), mode="r:gz") as archive:
            restored = archive.extractfile("events.jsonl")
            self.assertIsNotNone(restored)
            self.assertEqual(restored.read(), complete)

    async def test_oversized_pack_preserves_previous_cloud_snapshot(self):
        old_config = self.root / "old-config"
        old_config.mkdir()
        (old_config / "session-store.db").write_bytes(b"old snapshot")
        old_value = {
            "tar_gz_b64": base64.b64encode(_pack_dir(old_config)).decode("ascii")
        }

        config = self.root / "config"
        config.mkdir()
        (config / "large.bin").write_bytes(os.urandom(800_000))
        cloud = SimpleNamespace(
            create_item=AsyncMock(),
            set_item=AsyncMock(),
            get_item=AsyncMock(
                return_value=SimpleNamespace(value=old_value, etag="etag-1")
            ),
        )
        snapshots = SessionSnapshotStore(self.root / "snapshots")
        snapshots._use_state_store = True
        snapshots._store = cloud
        with patch.object(
            SessionSnapshotStore,
            "_snapshot_selection",
            return_value=([PurePosixPath("large.bin")], set(), set(), None, {}),
        ), self.assertRaisesRegex(
            SnapshotTooLargeError, "1 MB serialized JSON"
        ):
            await snapshots.save("test", config)
        cloud.create_item.assert_not_awaited()
        cloud.set_item.assert_not_awaited()

        restored = self.root / "restored"
        self.assertTrue(await snapshots.restore("test", restored))
        self.assertEqual((restored / "session-store.db").read_bytes(), b"old snapshot")

    async def test_versioned_store_uses_thirty_days_and_reads_legacy_cloud_item(self):
        snapshots = SessionSnapshotStore(self.root / "snapshots")
        snapshots._use_state_store = True
        created = SimpleNamespace(get_item=AsyncMock(return_value=None))
        legacy_blob = _pack_dir(self.root)
        legacy = SimpleNamespace(
            get_item=AsyncMock(
                return_value=SimpleNamespace(
                    value={"tar_gz_b64": base64.b64encode(legacy_blob).decode("ascii")}
                )
            )
        )
        snapshots._store = created
        snapshots._legacy_store = legacy
        destination = self.root / "restored"
        self.assertTrue(await snapshots.restore("test", destination))
        legacy.get_item.assert_awaited_once_with("test")

        snapshots = SessionSnapshotStore(self.root / "snapshots-2")
        snapshots._use_state_store = True
        resolved = SimpleNamespace()
        with patch.object(
            FoundryStateStore,
            "get_or_create",
            AsyncMock(return_value=resolved),
        ) as get_or_create:
            self.assertIs(await snapshots._state_store(), resolved)
        self.assertEqual(
            get_or_create.call_args.kwargs["item_ttl_seconds"],
            30 * 24 * 60 * 60,
        )
        self.assertEqual(
            get_or_create.call_args.args[0], "copilot-session-snapshots-v2"
        )

    async def test_missing_legacy_store_is_absent_with_real_local_backend(self):
        state_root = self.root / "real-core-state"
        destination = self.root / "fresh-config"
        with patch.dict(
            os.environ,
            {
                "AGENTSERVER_STATE_ROOT": str(state_root),
                "FOUNDRY_PROJECT_ENDPOINT": "https://example.test",
                "FOUNDRY_HOSTING_ENVIRONMENT": "",
            },
            clear=False,
        ):
            snapshots = SessionSnapshotStore(self.root / "snapshots-real")
            self.assertTrue(snapshots._use_state_store)
            self.assertFalse(await snapshots.restore("fresh", destination))
            await snapshots.aclose()

        self.assertFalse(destination.exists())
        documents = [
            json.loads(path.read_text(encoding="utf-8"))
            for path in state_root.rglob("*.json")
        ]
        store_names = {document["store"]["name"] for document in documents}
        self.assertIn("copilot-session-snapshots-v2", store_names)
        self.assertNotIn("copilot-session-snapshots", store_names)


class HarnessTests(unittest.IsolatedAsyncioTestCase):
    async def test_bearer_token_provider_refreshes_and_credential_closes(self):
        credential = SimpleNamespace(
            get_token=AsyncMock(
                side_effect=[
                    SimpleNamespace(token="first"),
                    SimpleNamespace(token="second"),
                ]
            ),
            close=AsyncMock(),
        )
        harness = CopilotHarness()
        with patch.dict(
            os.environ,
            {
                "FOUNDRY_PROJECT_ENDPOINT": "https://example.test",
                "AZURE_AI_MODEL_DEPLOYMENT_NAME": "model",
            },
            clear=True,
        ), patch("azure.identity.aio.DefaultAzureCredential", return_value=credential):
            self.assertTrue(harness.has_backend())
            provider, model = harness._byok_provider()
        self.assertEqual(model, "model")
        self.assertEqual(provider["base_url"], "https://example.test")
        callback = provider["bearer_token_provider"]
        self.assertEqual(await callback({}), "first")
        self.assertEqual(await callback({}), "second")
        self.assertEqual(credential.get_token.await_count, 2)
        await harness.close()
        credential.close.assert_awaited_once()

    async def test_model_endpoint_override_preserves_storage_project(self):
        for project in ("https://storage.example.test", ""):
            with self.subTest(project=project):
                credential = SimpleNamespace(close=AsyncMock())
                harness = CopilotHarness()
                with patch.dict(
                    os.environ,
                    {
                        "FOUNDRY_PROJECT_ENDPOINT": project,
                        "AZURE_AI_MODEL_ENDPOINT": "https://model.example.test",
                        "AZURE_AI_MODEL_DEPLOYMENT_NAME": "model",
                    },
                    clear=True,
                ), patch(
                    "azure.identity.aio.DefaultAzureCredential", return_value=credential
                ):
                    self.assertTrue(harness.has_backend())
                    provider, model = harness._byok_provider()
                    self.assertEqual(os.environ["FOUNDRY_PROJECT_ENDPOINT"], project)
                self.assertEqual(provider["base_url"], "https://model.example.test")
                self.assertEqual(provider["wire_api"], "responses")
                self.assertEqual(model, "model")
                await harness.close()
                credential.close.assert_awaited_once()

    def test_model_endpoint_without_deployment_does_not_enable_backend(self):
        harness = CopilotHarness()
        with patch.dict(
            os.environ,
            {"AZURE_AI_MODEL_ENDPOINT": "https://model.example.test"},
            clear=True,
        ), patch("azure.identity.aio.DefaultAzureCredential") as credential:
            self.assertFalse(harness.has_backend())
            self.assertEqual(harness._byok_provider(), (None, None))
            credential.assert_not_called()

    async def test_resume_failure_never_creates_fresh_session(self):
        harness = CopilotHarness()
        client = SimpleNamespace(
            start=AsyncMock(),
            resume_session=AsyncMock(side_effect=OSError("corrupt session")),
            create_session=AsyncMock(),
            stop=AsyncMock(),
        )
        with patch("copilot_session.CopilotClient", return_value=client), patch.dict(
            os.environ, {"GITHUB_TOKEN": "test"}, clear=True
        ), patch.object(harness, "_byok_provider", return_value=(None, None)):
            with self.assertRaisesRegex(OSError, "corrupt session"):
                await harness.start("test", recover=True)
        client.create_session.assert_not_awaited()
        client.stop.assert_awaited_once()

    async def test_session_error_is_forwarded_then_terminates_iterator(self):
        harness = CopilotHarness()
        event = SimpleNamespace(type=SessionEventType.SESSION_ERROR, data="failed")
        harness._on_event(event)
        events = harness.events()
        self.assertIs(await anext(events), event)
        with self.assertRaisesRegex(CopilotSessionError, "failed"):
            await anext(events)

    async def test_close_rejects_pending_control(self):
        harness = CopilotHarness()
        pending = asyncio.create_task(harness.queue_input("input", "prompt", "enqueue"))
        await asyncio.sleep(0)
        await harness.close()
        with self.assertRaises(HarnessClosingError):
            await pending

    async def test_stop_only_rejects_unclaimed_controls(self):
        for decision in (False, True):
            with self.subTest(decision=decision):
                harness = CopilotHarness()
                if decision:
                    accepted = asyncio.create_task(
                        harness.queue_elicitation_decision("question", "accept", {})
                    )
                else:
                    accepted = asyncio.create_task(
                        harness.queue_input("claimed", "sent", "enqueue")
                    )
                await asyncio.sleep(0)
                request = await harness._queue.get()
                self.assertTrue(harness.claim_control(request))
                queued = asyncio.create_task(
                    harness.queue_input("unclaimed", "not sent", "enqueue")
                )
                await asyncio.sleep(0)

                harness.stop_accepting_controls()

                with self.assertRaises(HarnessClosingError):
                    await queued
                self.assertFalse(accepted.done())
                receipt = {"status": "delivered"}
                request.acknowledged.set_result(receipt)
                self.assertEqual(await accepted, receipt)
                self.assertFalse(harness._claimed_controls)
                await harness.close()

    async def test_close_does_not_make_claimed_controls_eligible_for_fallback(self):
        harness = CopilotHarness()
        pending = asyncio.create_task(harness.queue_input("input", "prompt", "enqueue"))
        await asyncio.sleep(0)
        harness.claim_control(await harness._queue.get())
        await harness.close()
        with self.assertRaisesRegex(
            RuntimeError, "closed before control acknowledgement"
        ) as error:
            await pending
        self.assertNotIsInstance(error.exception, HarnessClosingError)

    async def test_abort_during_causal_send_keeps_abort_idle_and_ends_drain(self):
        # "during_turn": the CLI was mid-turn, so the abort itself emits idle.
        # "before_send": the abort reached an idle CLI first; only the
        # post-send abort can stop the turn that the late input started.
        for case in ("during_turn", "before_send"):
            with self.subTest(case=case):
                release = asyncio.Event()
                requested = asyncio.Event()
                turn_active = case == "during_turn"
                harness = CopilotHarness()
                stale_idle = SimpleNamespace(
                    type=SessionEventType.SESSION_IDLE, value="stale"
                )
                abort_idle = SimpleNamespace(
                    type=SessionEventType.SESSION_IDLE, value="abort"
                )

                class Client:
                    async def request(self, method, params, *, on_response_inline):
                        nonlocal turn_active
                        requested.set()
                        await release.wait()
                        if case == "before_send":
                            # The aborted, idle CLI starts a turn for this input.
                            turn_active = True
                        on_response_inline({"messageId": "message-id"})
                        return {"messageId": "message-id"}

                async def abort():
                    nonlocal turn_active
                    if turn_active:
                        turn_active = False
                        harness._on_event(abort_idle)

                harness.session = SimpleNamespace(
                    _client=Client(),
                    session_id="session",
                    abort=AsyncMock(side_effect=abort),
                )
                harness._on_event(stale_idle)
                sending = asyncio.create_task(
                    harness.send("follow up", mode="enqueue", causal_idle=True)
                )
                try:
                    await asyncio.wait_for(requested.wait(), 2)
                    while not harness._queue.empty():
                        await asyncio.sleep(0)
                    with patch.object(
                        copilot_session_module, "ABORT_SETTLE_SECONDS", 0.05
                    ):
                        await harness.abort()
                        # The stop interrupts the unanswered send instead of
                        # leaving the turn waiting on it.
                        with self.assertRaises(SendInterruptedError):
                            await asyncio.wait_for(sending, 2)

                        received = []

                        async def drain():
                            async for event in harness.events():
                                received.append(event)

                        await asyncio.wait_for(drain(), 2)
                    # The barrier keeps the abort's idle and drops only the
                    # stale one; with no active turn the settle deadline ends
                    # the drain instead.
                    self.assertEqual(
                        received, [abort_idle] if case == "during_turn" else []
                    )
                    # One abort for the stop and one after the interrupted send.
                    self.assertEqual(harness.session.abort.await_count, 2)
                finally:
                    release.set()
                    if not sending.done():
                        sending.cancel()
                    await asyncio.gather(sending, return_exceptions=True)

    async def test_pinned_dispatcher_orders_idle_around_send_response(self):
        async def exercise(order):
            harness = CopilotHarness()
            loop = asyncio.get_running_loop()
            rpc = JsonRpcClient(
                SimpleNamespace(
                    stdin=SimpleNamespace(write=lambda _data: None, flush=lambda: None)
                )
            )
            rpc._loop = loop
            idle = SimpleNamespace(type=SessionEventType.SESSION_IDLE)
            ordinary = SimpleNamespace(type=SessionEventType.ASSISTANT_INTENT)
            rpc.set_notification_handler(
                lambda _method, params: harness._on_event(
                    idle if params["kind"] == "idle" else ordinary
                )
            )
            harness.session = SimpleNamespace(
                _client=rpc,
                session_id="session",
                abort=AsyncMock(),
            )
            sending = asyncio.create_task(
                harness.send("follow up", mode="enqueue", causal_idle=True)
            )
            while not rpc.pending_requests:
                await asyncio.sleep(0)
            request_id = next(iter(rpc.pending_requests))

            messages = {
                "ordinary": {
                    "jsonrpc": "2.0",
                    "method": "session.event",
                    "params": {"kind": "ordinary"},
                },
                "idle": {
                    "jsonrpc": "2.0",
                    "method": "session.event",
                    "params": {"kind": "idle"},
                },
                "response": {
                    "jsonrpc": "2.0",
                    "id": request_id,
                    "result": {"messageId": "message-id"},
                },
            }
            thread = threading.Thread(
                target=lambda: [rpc._handle_message(messages[name]) for name in order]
            )
            thread.start()
            await asyncio.to_thread(thread.join)
            self.assertEqual(await asyncio.wait_for(sending, 2), "message-id")
            return harness, idle, ordinary

        stale_harness, stale_idle, ordinary = await exercise(
            ("ordinary", "idle", "response")
        )
        self.assertIs(
            await asyncio.wait_for(anext(stale_harness.events()), 2), ordinary
        )
        waiting = asyncio.create_task(anext(stale_harness.events()))
        await asyncio.sleep(0)
        self.assertFalse(waiting.done())
        stale_harness._on_event(stale_idle)
        self.assertIs(await asyncio.wait_for(waiting, 2), stale_idle)

        current_harness, current_idle, _ = await exercise(("response", "idle"))
        self.assertIs(
            await asyncio.wait_for(anext(current_harness.events()), 2),
            current_idle,
        )

    async def test_cancelled_send_barrier_cleans_receiver_without_event_loss(self):
        release = asyncio.Event()

        class Client:
            async def request(self, method, params, *, on_response_inline):
                await release.wait()
                return {"messageId": "never"}

        harness = CopilotHarness()
        harness.session = SimpleNamespace(_client=Client(), session_id="session")
        sending = asyncio.create_task(
            harness.send("follow up", mode="enqueue", causal_idle=True)
        )
        await asyncio.sleep(0)
        sending.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await sending

        event = SimpleNamespace(type=SessionEventType.ASSISTANT_INTENT)
        harness._on_event(event)
        self.assertIs(await asyncio.wait_for(anext(harness.events()), 2), event)
        self.assertFalse(
            any(
                "_next_event" in repr(task.get_coro())
                for task in asyncio.all_tasks()
                if task is not asyncio.current_task() and not task.done()
            )
        )

    async def test_cancelled_send_barrier_preserves_concurrently_dequeued_event(self):
        release = asyncio.Event()

        class Client:
            async def request(self, method, params, *, on_response_inline):
                await release.wait()
                return {"messageId": "never"}

        harness = CopilotHarness()
        harness.session = SimpleNamespace(_client=Client(), session_id="session")
        event = SimpleNamespace(type=SessionEventType.ASSISTANT_INTENT)
        harness._enqueue_event(event)
        original_wait = copilot_session_module.asyncio.wait

        async def cancel_after_receiver_finishes(tasks, **kwargs):
            receive = next(
                (task for task in tasks if "_next_event" in repr(task.get_coro())),
                None,
            )
            if receive is None:
                # send()'s own stop race; only the barrier's receiver is probed.
                return await original_wait(tasks, **kwargs)
            await original_wait({receive}, return_when=asyncio.ALL_COMPLETED)
            asyncio.current_task().cancel()
            await asyncio.sleep(0)

        with patch.object(
            copilot_session_module.asyncio,
            "wait",
            side_effect=cancel_after_receiver_finishes,
        ):
            with self.assertRaises(asyncio.CancelledError):
                await harness.send("follow up", mode="enqueue", causal_idle=True)

        self.assertIs(await asyncio.wait_for(anext(harness.events()), 2), event)

    async def test_sdk_reader_thread_events_wake_loop_in_debug_mode(self):
        harness = CopilotHarness()
        loop = asyncio.get_running_loop()
        old_debug = loop.get_debug()
        errors = []
        old_handler = loop.get_exception_handler()
        loop.set_debug(True)
        loop.set_exception_handler(lambda _loop, context: errors.append(context))
        events = [
            SimpleNamespace(type=SessionEventType.ASSISTANT_INTENT, value=index)
            for index in range(3)
        ]
        idle = SimpleNamespace(type=SessionEventType.SESSION_IDLE, value=3)
        try:
            thread = threading.Thread(
                target=lambda: [harness._on_event(event) for event in [*events, idle]]
            )
            thread.start()
            await asyncio.to_thread(thread.join)
            received = [event async for event in harness.events()]
            self.assertEqual(received, [*events, idle])
            await harness.close()
            after_close = threading.Thread(target=lambda: harness._on_event(events[0]))
            after_close.start()
            await asyncio.to_thread(after_close.join)
            await asyncio.sleep(0)
        finally:
            loop.set_exception_handler(old_handler)
            loop.set_debug(old_debug)
        self.assertEqual(errors, [])
        self.assertTrue(harness._queue.empty())

    async def test_pinned_elicitation_dispatcher_waits_for_consumer_ack(self):
        response_started = asyncio.Event()
        response_release = asyncio.Event()

        class Client:
            async def request(self, method, params):
                response_started.set()
                await response_release.wait()
                return {"success": True}

        harness = CopilotHarness()
        sdk_session = CopilotSession("session", Client())
        sdk_session._elicitation_handler = harness._elicitation_handler
        event = SessionEvent.from_dict(
            {
                "type": "elicitation.requested",
                "id": "00000000-0000-0000-0000-000000000001",
                "timestamp": "2026-10-12T00:00:00Z",
                "data": {
                    "requestId": "request-1",
                    "message": "Continue?",
                },
            }
        )
        sdk_session._dispatch_event(event)

        request = await asyncio.wait_for(harness._queue.get(), 2)
        self.assertIsInstance(request, ElicitationRequest)
        self.assertFalse(response_started.is_set())
        request.acknowledged.set_result(None)
        self.assertTrue(
            harness.answer_elicitation(request.elicitation_id, "accept", {})
        )
        await asyncio.wait_for(response_started.wait(), 2)
        self.assertTrue(
            any(
                "_handle_elicitation_request" in repr(task.get_coro())
                for task in asyncio.all_tasks()
                if not task.done()
            )
        )
        response_release.set()
        for _ in range(20):
            await asyncio.sleep(0)
            if not any(
                "_handle_elicitation_request" in repr(task.get_coro())
                for task in asyncio.all_tasks()
                if not task.done()
            ):
                break
        self.assertFalse(
            any(
                "_handle_elicitation_request" in repr(task.get_coro())
                for task in asyncio.all_tasks()
                if not task.done()
            )
        )


class FakeStream:
    def __init__(self):
        self.frames = []
        self.close = AsyncMock()

    async def last_cursor(self):
        return 0

    async def emit(self, frame):
        self.frames.append(frame)


def snapshot_fake(**members):
    """An agent snapshot-store double: unfenced (local) storage by default."""
    return SimpleNamespace(
        fenced=False, committed_etag=lambda _session_id: None, **members
    )


class FakeStateStore:
    """One-item state store with ETag preconditions, like FoundryStateStore."""

    def __init__(self, value=None, log=None):
        self.value = copy.deepcopy(value)
        self.log = log
        self.aclose = AsyncMock()
        self.version = 0 if value is None else 1
        self.tags = {}

    @property
    def etag(self):
        return None if self.value is None else f"etag-{self.version}"

    async def get_item(self, key):
        if self.value is None:
            return None
        return SimpleNamespace(
            value=copy.deepcopy(self.value), etag=self.etag, tags=dict(self.tags)
        )

    async def create_item(self, key, value, tags=None):
        if self.value is not None:
            raise FoundryStorageConflictError("state already exists")
        return self._write(key, value, tags)

    async def set_item(self, key, value, *, tags=None, if_match=None, **_kwargs):
        if if_match is not None and if_match != self.etag:
            raise FoundryStoragePreconditionError("state changed")
        return self._write(key, value, tags)

    def _write(self, key, value, tags=None):
        self.value = copy.deepcopy(value)
        self.tags = dict(tags or {})
        self.version += 1
        if self.log is not None:
            statuses = [entry.get("status") for entry in value.get("input_journal", [])]
            self.log.append(f"state:{','.join(statuses)}")
        return SimpleNamespace(key=key, etag=self.etag)


class FakeInvocationStore:
    def __init__(self):
        self.records = {}
        self.claims = {}

    async def claim(self, invocation_id, owner):
        if invocation_id in self.claims:
            raise InvocationIdConflictError(invocation_id)
        self.claims[invocation_id] = dict(owner)

    async def release_claim(self, invocation_id):
        self.claims.pop(invocation_id, None)

    async def get(self, invocation_id):
        value = self.records.get(invocation_id)
        return copy.deepcopy(value)

    async def put(
        self,
        invocation_id,
        *,
        task_id,
        framework_input_id,
        status,
        task_status,
        payload=None,
    ):
        self.records[invocation_id] = {
            "task_id": task_id,
            "invocation_id": invocation_id,
            "framework_input_id": framework_input_id,
            "status": status,
            "task_status": task_status,
            "payload": payload,
        }

    async def put_if_status(self, invocation_id, expected_status, **fields):
        current = self.records.get(invocation_id)
        if current is None or current.get("status") != expected_status:
            return False
        await self.put(invocation_id, **fields)
        return True


class QueueHarness:
    instances = []
    start_gate = None
    log = None

    def __init__(self):
        self.queue = asyncio.Queue()
        self.pending = set()
        self.accepting = True
        self.sent = []
        self.start = AsyncMock(side_effect=self._start)
        self.abort = AsyncMock(side_effect=self._abort)
        self.close = AsyncMock(side_effect=self._close)
        self.idle_seen = asyncio.Event()
        self.live_elicitation = False
        type(self).instances.append(self)

    async def _start(self, *args, **kwargs):
        if type(self).start_gate is not None:
            await type(self).start_gate.wait()

    async def send(self, prompt, *, mode=None, causal_idle=False):
        self.sent.append((prompt, mode))
        if type(self).log is not None:
            type(self).log.append(f"send:{prompt}")
        return "message"

    async def events(self):
        while True:
            item = await self.queue.get()
            if item is None:
                self.idle_seen.set()
                return
            yield item

    async def queue_input(self, input_id, prompt, mode):
        if not self.accepting:
            raise HarnessClosingError()
        request = NativeInputRequest(
            input_id, prompt, mode, asyncio.get_running_loop().create_future()
        )
        self.pending.add(request.acknowledged)
        await self.queue.put(request)
        try:
            return await request.acknowledged
        finally:
            self.pending.discard(request.acknowledged)

    async def queue_elicitation_decision(self, elicitation_id, action, content):
        if not self.accepting:
            raise HarnessClosingError()
        request = ElicitationDecisionRequest(
            elicitation_id,
            action,
            content,
            asyncio.get_running_loop().create_future(),
        )
        self.pending.add(request.acknowledged)
        await self.queue.put(request)
        try:
            return await request.acknowledged
        finally:
            self.pending.discard(request.acknowledged)

    def answer_elicitation(self, elicitation_id, action, content):
        return self.live_elicitation

    def bind_recovered_elicitations(self, markers):
        self.bound_markers = markers

    def discard_recovered_elicitation(self, elicitation_id):
        return None

    def claim_control(self, request):
        if not self.accepting or request.acknowledged.done():
            return False
        self.pending.discard(request.acknowledged)
        return True

    def stop_accepting_controls(self):
        self.accepting = False
        for pending in self.pending:
            if not pending.done():
                pending.set_exception(HarnessClosingError())

    async def _abort(self):
        return None

    async def _close(self):
        self.stop_accepting_controls()


class ImmediateHarness(QueueHarness):
    async def events(self):
        if False:
            yield None


class AgentTaskTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        agent._HARNESS_SLOTS.clear()
        agent._CLIENT_CANCEL_REQUESTED.clear()
        QueueHarness.instances.clear()
        QueueHarness.start_gate = None
        QueueHarness.log = None
        ImmediateHarness.log = None
        self.invocation_store = FakeInvocationStore()
        invocation_patch = patch.object(
            agent, "_INVOCATION_STORE", self.invocation_store
        )
        invocation_patch.start()
        self.addCleanup(invocation_patch.stop)

    def context(
        self,
        *,
        entry_mode="fresh",
        cancel=False,
        shutdown=False,
        cancel_requested=False,
        timeout_exceeded=False,
        is_steered_turn=False,
        pending_input_count=0,
        invocation_id="invocation",
        framework_input_id="framework-input",
        native_input_id=None,
        mode=None,
        prompt="initial",
    ):
        cancel_event = asyncio.Event()
        shutdown_event = asyncio.Event()
        if cancel:
            cancel_event.set()
        if shutdown:
            shutdown_event.set()
        task_input = {
            "invocation_id": invocation_id,
            "prompt": prompt,
            "session_id": "session",
        }
        if native_input_id is not None:
            task_input["input_id"] = native_input_id
        if mode is not None:
            task_input["mode"] = mode
        return SimpleNamespace(
            input=task_input,
            entry_mode=entry_mode,
            input_id=framework_input_id,
            recovery_count=1 if entry_mode == "recovered" else 0,
            cancel=cancel_event,
            shutdown=shutdown_event,
            cancel_requested=cancel_requested,
            timeout_exceeded=timeout_exceeded,
            is_steered_turn=is_steered_turn,
            pending_input_count=pending_input_count,
            exit_for_recovery=AsyncMock(return_value="deferred"),
        )

    async def run_task(
        self,
        *,
        context=None,
        state=None,
        harness=ImmediateHarness,
        restore=False,
        restore_side_effect=None,
        snapshot_side_effect=None,
        log=None,
        invocation_store=None,
        stream=None,
    ):
        context = context or self.context()
        stream = stream or FakeStream()
        state_store = FakeStateStore(state, log)
        snapshot = snapshot_fake(
            restore=AsyncMock(return_value=restore),
            save=AsyncMock(side_effect=snapshot_side_effect),
        )
        if restore_side_effect is not None:
            snapshot.restore.side_effect = restore_side_effect
        invocation_store = invocation_store or FakeInvocationStore()
        with patch.object(agent, "_CONFIG_ROOT", self.root / "config"), patch.object(
            agent, "_SNAPSHOT_STORE", snapshot
        ), patch.object(agent, "_INVOCATION_STORE", invocation_store), patch.object(
            agent, "CopilotHarness", harness
        ), patch.object(
            agent.streams, "get_or_create", AsyncMock(return_value=stream)
        ), patch.object(
            agent.FoundryStateStore,
            "get_or_create",
            AsyncMock(return_value=state_store),
        ), patch.object(
            agent, "_get_legacy_state_item", AsyncMock(return_value=None)
        ):
            result = await agent.copilot_agent._fn(context)
        return result, stream, state_store, snapshot

    async def test_missing_local_db_restores_on_resumed_entry(self):
        async def restore(_session_id, config_dir):
            config_dir.mkdir(parents=True)
            (config_dir / "session-store.db").write_bytes(b"db")
            return True

        await self.run_task(
            context=self.context(entry_mode="resumed"),
            state={"has_snapshot": True},
            restore_side_effect=restore,
        )
        harness = QueueHarness.instances[-1]
        self.assertTrue(harness.start.call_args.kwargs["recover"])

    async def test_promised_snapshot_missing_fails_instead_of_starting_fresh(self):
        with self.assertRaisesRegex(FileNotFoundError, "says a Copilot snapshot"):
            await self.run_task(
                state={"has_snapshot": True},
                invocation_store=self.invocation_store,
            )
        QueueHarness.instances[-1].start.assert_not_awaited()
        self.assertEqual(
            self.invocation_store.records["invocation"]["status"], "failed"
        )

    async def test_legacy_config_and_marker_migrate_before_fresh_fallback(self):
        config_root = self.root / "legacy-config-root"
        legacy = config_root / "session"
        legacy.mkdir(parents=True)
        (legacy / "session-store.db").write_bytes(b"legacy-db")
        (legacy / "session-state").mkdir()
        (legacy / "session-state" / "history").write_text(
            "legacy-history", encoding="utf-8"
        )
        new_store = FakeStateStore()
        legacy_store = FakeStateStore(
            {
                "pending_elicitation": {
                    "elicitation_id": "legacy-question",
                    "message": "Continue?",
                    "schema": {},
                    "decision": None,
                }
            }
        )
        snapshot = snapshot_fake(
            restore=AsyncMock(return_value=False), save=AsyncMock()
        )
        stream = FakeStream()

        class StateStores:
            @classmethod
            async def get_or_create(cls, *args, **kwargs):
                return new_store

            def __new__(cls, name):
                self.assertEqual(name, "copilot-state-session")
                return legacy_store

        with patch.object(agent, "_CONFIG_ROOT", config_root), patch.object(
            agent, "_SNAPSHOT_STORE", snapshot
        ), patch.object(agent, "CopilotHarness", ImmediateHarness), patch.object(
            agent.streams, "get_or_create", AsyncMock(return_value=stream)
        ), patch.object(
            agent, "FoundryStateStore", StateStores
        ):
            await agent.copilot_agent._fn(self.context())

        hashed = config_root / session_storage_key("session")
        self.assertEqual((hashed / "session-store.db").read_bytes(), b"legacy-db")
        self.assertEqual(
            (hashed / "session-state" / "history").read_text(encoding="utf-8"),
            "legacy-history",
        )
        self.assertTrue((legacy / "session-store.db").exists())
        snapshot.restore.assert_not_awaited()
        harness = ImmediateHarness.instances[-1]
        self.assertTrue(harness.start.call_args.kwargs["recover"])
        self.assertEqual(
            new_store.value["pending_elicitation"]["elicitation_id"],
            "legacy-question",
        )
        legacy_store.aclose.assert_awaited_once()

    async def test_legacy_marker_migrates_after_config_was_already_copied(self):
        config_root = self.root / "partial-migration-root"
        hashed = config_root / session_storage_key("session")
        hashed.mkdir(parents=True)
        (hashed / "session-store.db").write_bytes(b"already-copied")
        new_store = FakeStateStore()
        legacy_store = FakeStateStore(
            {
                "pending_elicitation": {
                    "elicitation_id": "legacy-question",
                    "message": "Continue?",
                    "schema": {},
                    "decision": None,
                }
            }
        )
        snapshot = snapshot_fake(
            restore=AsyncMock(return_value=False), save=AsyncMock()
        )
        stream = FakeStream()

        class StateStores:
            @classmethod
            async def get_or_create(cls, *args, **kwargs):
                return new_store

            def __new__(cls, name):
                self.assertEqual(name, "copilot-state-session")
                return legacy_store

        with patch.object(agent, "_CONFIG_ROOT", config_root), patch.object(
            agent, "_SNAPSHOT_STORE", snapshot
        ), patch.object(agent, "CopilotHarness", ImmediateHarness), patch.object(
            agent.streams, "get_or_create", AsyncMock(return_value=stream)
        ), patch.object(
            agent, "FoundryStateStore", StateStores
        ):
            await agent.copilot_agent._fn(self.context())

        snapshot.restore.assert_not_awaited()
        self.assertEqual(
            new_store.value["pending_elicitation"]["elicitation_id"],
            "legacy-question",
        )
        self.assertTrue(
            ImmediateHarness.instances[-1].start.call_args.kwargs["recover"]
        )
        legacy_store.aclose.assert_awaited_once()

    async def test_shutdown_defers_without_closing_stream_or_failure_frame(self):
        class StopHarness(QueueHarness):
            async def events(self):
                while not (self.abort.await_count):
                    await asyncio.sleep(0)
                if False:
                    yield None

        shutdown = asyncio.Event()
        shutdown.set()
        context = TaskContext(
            task_id="copilot-session",
            session_id="session",
            input={
                "invocation_id": "invocation",
                "prompt": "initial",
                "session_id": "session",
            },
            recovery_count=1,
            entry_mode="recovered",
            shutdown=shutdown,
        )
        result, stream, _, snapshot = await self.run_task(
            context=context,
            harness=StopHarness,
            invocation_store=self.invocation_store,
        )
        self.assertEqual(type(result).__name__, "_ExitForRecovery")
        stream.close.assert_not_awaited()
        self.assertNotIn("turn_failed", [frame["type"] for frame in stream.frames])
        snapshot.save.assert_not_awaited()
        self.assertEqual(
            self.invocation_store.records["invocation"]["status"], "running"
        )

    async def test_explicit_cancel_is_not_resurrected(self):
        class StopHarness(QueueHarness):
            async def events(self):
                while not self.abort.await_count:
                    await asyncio.sleep(0)
                if False:
                    yield None

        context = self.context(
            cancel=True, shutdown=True, native_input_id="initial-input"
        )
        agent.mark_client_cancel("session")
        _, stream, state_store, snapshot = await self.run_task(
            context=context,
            harness=StopHarness,
            invocation_store=self.invocation_store,
        )
        context.exit_for_recovery.assert_not_awaited()
        snapshot.save.assert_not_awaited()
        self.assertEqual(state_store.value["input_journal"], [])
        self.assertIn("cancelled", [frame["type"] for frame in stream.frames])
        stream.close.assert_awaited_once()
        self.assertEqual(
            self.invocation_store.records["invocation"]["status"], "cancelled"
        )

    async def test_cancel_drains_and_acknowledges_internal_checkpoint_events(self):
        class DrainingHarness(QueueHarness):
            def __init__(self):
                super().__init__()
                self.checkpoint = None
                self.events_finished = False
                loop = asyncio.get_running_loop()
                self.controls = (
                    NativeInputRequest(
                        "follow-up", "do not send", "enqueue", loop.create_future()
                    ),
                    ElicitationDecisionRequest(
                        "question", "accept", {}, loop.create_future()
                    ),
                )
                self.pending.update(control.acknowledged for control in self.controls)

            async def events(self):
                while not self.abort.await_count:
                    await asyncio.sleep(0)
                yield SimpleNamespace(
                    type="assistant.message",
                    to_dict=lambda: {"type": "assistant.message"},
                )
                for control in self.controls:
                    yield control
                self.checkpoint = TodoCheckpointRequest(
                    None, asyncio.get_running_loop().create_future()
                )
                yield self.checkpoint
                await self.checkpoint.acknowledged
                self.events_finished = True
                yield SimpleNamespace(
                    type="session.idle",
                    to_dict=lambda: {"type": "session.idle"},
                )

            async def _start(self, *args, **kwargs):
                await super()._start(*args, **kwargs)
                context.cancel.set()

            async def _close(self):
                if not self.events_finished:
                    raise AssertionError("closed before draining to parent idle")
                await super()._close()

        context = self.context(cancel_requested=True)
        await asyncio.wait_for(
            self.run_task(
                context=context,
                harness=DrainingHarness,
                invocation_store=self.invocation_store,
            ),
            2,
        )
        harness = DrainingHarness.instances[-1]
        self.assertFalse(harness.accepting)
        self.assertEqual(harness.sent, [("initial", "enqueue")])
        for control in harness.controls:
            self.assertIsInstance(control.acknowledged.exception(), HarnessClosingError)
        self.assertTrue(harness.checkpoint.acknowledged.done())
        self.assertIsNone(harness.checkpoint.acknowledged.result())
        harness.close.assert_awaited()

    async def test_shutdown_before_session_databases_exist_exits_for_recovery(self):
        class StartingHarness(QueueHarness):
            async def _start(self, *args, **kwargs):
                await super()._start(*args, **kwargs)
                context.shutdown.set()

            async def events(self):
                while not self.abort.await_count:
                    await asyncio.sleep(0)
                yield SimpleNamespace(
                    type="assistant.message",
                    to_dict=lambda: {"type": "assistant.message"},
                )

        context = self.context(native_input_id="initial-input")
        result, _, state_store, snapshot = await asyncio.wait_for(
            self.run_task(
                context=context,
                harness=StartingHarness,
                invocation_store=self.invocation_store,
            ),
            2,
        )
        self.assertEqual(result, "deferred")
        context.exit_for_recovery.assert_awaited_once()
        snapshot.save.assert_not_awaited()
        self.assertEqual(
            state_store.value["input_journal"][0]["status"], "delivered"
        )
        self.assertEqual(
            self.invocation_store.records["invocation"]["status"], "running"
        )

    async def test_recovered_terminal_invocation_finalizes_without_replay(self):
        # A start queued behind this turn advances the task's last_input_id,
        # so recovery can re-enter with that id rather than this turn's.
        cases = [
            (status, frame, entry_input)
            for status, frame in (
                ("completed", "turn_complete"),
                ("cancelled", "cancelled"),
                ("superseded", "superseded"),
            )
            for entry_input in ("framework-input", "queued-start-input")
        ]
        for status, frame, entry_input in cases:
            with self.subTest(status=status, entry_input=entry_input):
                QueueHarness.instances.clear()
                invocation_store = FakeInvocationStore()
                await invocation_store.put(
                    "invocation",
                    task_id="copilot-session",
                    framework_input_id="framework-input",
                    status=status,
                    task_status="cancelled" if status == "cancelled" else "suspended",
                )
                state = {
                    "input_journal": [
                        {
                            "input_id": "initial-input",
                            "prompt": "initial",
                            "mode": "enqueue",
                            "status": "delivered",
                        },
                        {
                            "input_id": "later",
                            "prompt": "later",
                            "mode": "enqueue",
                            "status": "accepted",
                        },
                    ]
                }
                _, stream, state_store, _ = await asyncio.wait_for(
                    self.run_task(
                        context=self.context(
                            entry_mode="recovered",
                            native_input_id="initial-input",
                            framework_input_id=entry_input,
                        ),
                        state=state,
                        harness=QueueHarness,
                        invocation_store=invocation_store,
                    ),
                    5,
                )
                harness = QueueHarness.instances[-1]
                harness.start.assert_not_awaited()
                self.assertEqual(harness.sent, [])
                self.assertEqual(invocation_store.records["invocation"]["status"], status)
                # Re-entry cannot tell whether a superseded turn delivered
                # anything, so it keeps the whole journal (at-least-once).
                expected = {
                    "completed": [state["input_journal"][1]],
                    "cancelled": [],
                    "superseded": list(state["input_journal"]),
                }[status]
                self.assertEqual(state_store.value["input_journal"], expected)
                self.assertEqual(stream.frames[-1]["type"], frame)
                stream.close.assert_awaited()

    async def test_watchdog_timeout_fails_instead_of_cancelling(self):
        context = self.context(cancel=True, timeout_exceeded=True)
        stream = FakeStream()
        with self.assertRaisesRegex(TimeoutError, "exceeded its time limit"):
            await self.run_task(
                context=context, stream=stream, invocation_store=self.invocation_store
            )
        self.assertEqual(self.invocation_store.records["invocation"]["status"], "failed")
        self.assertEqual(stream.frames[-1]["type"], "turn_failed")
        self.assertEqual(stream.frames[-1]["error"]["type"], "TimeoutError")
        stream.close.assert_awaited_once()

    async def test_reused_invocation_id_never_touches_the_earlier_invocation(self):
        for status in ("completed", "cancelled", "failed", "running"):
            with self.subTest(status=status):
                QueueHarness.instances.clear()
                invocation_store = FakeInvocationStore()
                await invocation_store.put(
                    "invocation",
                    task_id="copilot-session",
                    framework_input_id="earlier-input",
                    status=status,
                    task_status="suspended",
                    payload={"error": {"type": "OSError", "message": "old"}},
                )
                earlier = await invocation_store.get("invocation")
                stream = FakeStream()
                with self.assertRaisesRegex(ValueError, "already in use"):
                    await self.run_task(
                        context=self.context(framework_input_id="new-input"),
                        stream=stream,
                        invocation_store=invocation_store,
                    )
                self.assertEqual(await invocation_store.get("invocation"), earlier)
                self.assertEqual(stream.frames, [])
                stream.close.assert_not_awaited()
                QueueHarness.instances[-1].start.assert_not_awaited()

    async def test_recovered_cursor_never_falls_below_its_generation(self):
        # Recovery moved A -> B -> A: this replica still holds A's first replay
        # (cursor 101) while B already emitted in generation 1's range.
        floor = 2 * agent._STREAM_GENERATION_STRIDE
        for local, expected in ((101, floor), (floor + 7, floor + 7)):
            with self.subTest(local=local):
                stream = FakeStream()
                stream.last_cursor = AsyncMock(return_value=local)
                context = self.context(entry_mode="recovered")
                context.recovery_count = 2
                self.assertEqual(await agent._stream_cursor(stream, context), expected)
        # Non-recovered entries continue the replay as before.
        stream = FakeStream()
        stream.last_cursor = AsyncMock(return_value=101)
        self.assertEqual(await agent._stream_cursor(stream, self.context()), 101)

    async def test_recovered_failed_invocation_preserves_error_without_replay(self):
        error = {"type": "OSError", "message": "snapshot failed"}
        await self.invocation_store.put(
            "invocation",
            task_id="copilot-session",
            framework_input_id="framework-input",
            status="failed",
            task_status="failed",
            payload={"error": error},
        )
        prior = await self.invocation_store.get("invocation")
        stream = FakeStream()
        with self.assertRaisesRegex(RuntimeError, "snapshot failed"):
            await self.run_task(
                context=self.context(entry_mode="recovered", native_input_id="initial"),
                stream=stream,
                invocation_store=self.invocation_store,
            )
        QueueHarness.instances[-1].start.assert_not_awaited()
        self.assertEqual(await self.invocation_store.get("invocation"), prior)
        # The local replay is empty, so the recovered lifetime starts a new
        # cursor range above anything a client saw before the crash.
        self.assertEqual(
            stream.frames,
            [
                {
                    "sequence_number": agent._STREAM_GENERATION_STRIDE + 1,
                    "type": "turn_failed",
                    "error": error,
                }
            ],
        )
        stream.close.assert_awaited_once()

    async def test_stop_during_native_input_snapshot_finishes_delivery_without_fallback(self):
        for shutdown in (False, True):
            with self.subTest(shutdown=shutdown):
                snapshot_started = asyncio.Event()
                snapshot_release = asyncio.Event()
                initial_sent = asyncio.Event()
                aborted = asyncio.Event()
                context = self.context(cancel_requested=not shutdown)
                harness = CopilotHarness()
                harness.start = AsyncMock()

                async def send(prompt, **kwargs):
                    initial_sent.set()
                    return "message"

                async def abort():
                    aborted.set()
                    harness._on_event(
                        SimpleNamespace(type=SessionEventType.SESSION_IDLE)
                    )

                async def save(*args, **kwargs):
                    if "follow up" not in [
                        call.args[0] for call in harness.send.await_args_list
                    ]:
                        return
                    snapshot_started.set()
                    await snapshot_release.wait()

                harness.send = AsyncMock(side_effect=send)
                harness.session = SimpleNamespace(abort=AsyncMock(side_effect=abort))
                config = self.root / "config" / session_storage_key("session")
                workspace = config / "session-state" / "session"
                workspace.mkdir(parents=True, exist_ok=True)
                sqlite3.connect(config / "session-store.db").close()
                sqlite3.connect(workspace / "session.db").close()
                with patch.object(main.copilot_agent, "start", AsyncMock()) as start:
                    task = asyncio.create_task(
                        self.run_task(
                            context=context,
                            harness=lambda: harness,
                            snapshot_side_effect=save,
                        )
                    )
                    request = None
                    try:
                        await asyncio.wait_for(initial_sent.wait(), 2)
                        request = asyncio.create_task(
                            main.handle_invoke(
                                HttpValidationTests.request(
                                    {"input": "follow up", "input_id": "input-1"},
                                    invocation_id="follow-up-request",
                                )
                            )
                        )
                        await asyncio.wait_for(snapshot_started.wait(), 2)
                        (context.shutdown if shutdown else context.cancel).set()
                        await asyncio.wait_for(aborted.wait(), 2)
                        self.assertFalse(request.done())

                        snapshot_release.set()
                        response = await asyncio.wait_for(request, 2)
                        await asyncio.wait_for(task, 2)

                        self.assertEqual(response.status_code, 202)
                        self.assertEqual(
                            json.loads(response.body)["status"], "delivered"
                        )
                        self.assertEqual(
                            [call.args[0] for call in harness.send.await_args_list],
                            ["initial", "follow up"],
                        )
                        start.assert_not_awaited()
                        self.assertFalse(harness._claimed_controls)
                    finally:
                        snapshot_release.set()
                        pending = [task] + ([request] if request is not None else [])
                        for item in pending:
                            if not item.done():
                                item.cancel()
                        await asyncio.gather(*pending, return_exceptions=True)

    def _hanging_harness(
        self, *, hang_on=("initial",), idle_on_abort=True, abort_hangs=False
    ):
        """A real CopilotHarness whose CLI never answers selected sends.

        ``harness.test_session`` keeps the fake session after close() clears it.
        """
        harness = CopilotHarness()
        harness.start = AsyncMock()
        sent = []
        entered = asyncio.Event()

        async def session_send(prompt, mode=None):
            sent.append(prompt)
            if prompt in hang_on:
                entered.set()
                await asyncio.Future()
            return f"message-{len(sent)}"

        async def session_abort():
            if idle_on_abort:
                harness._on_event(SimpleNamespace(type=SessionEventType.SESSION_IDLE))
            if abort_hangs:
                await asyncio.Future()

        harness.session = SimpleNamespace(
            send=AsyncMock(side_effect=session_send),
            abort=AsyncMock(side_effect=session_abort),
        )
        harness.test_session = harness.session
        return harness, sent, entered

    async def test_stop_interrupts_unanswered_startup_send(self):
        # Neither an abort idle nor a send answer arrives: the settle deadline
        # must still let the turn reach its stopping boundary.
        for shutdown, idle_on_abort in (
            (False, True),
            (True, True),
            (False, False),
            (True, False),
        ):
            with self.subTest(shutdown=shutdown, idle_on_abort=idle_on_abort):
                QueueHarness.instances.clear()
                harness, sent, entered = self._hanging_harness(
                    idle_on_abort=idle_on_abort
                )
                context = self.context(
                    native_input_id="initial-input", cancel_requested=not shutdown
                )
                invocation_store = FakeInvocationStore()
                with patch.object(copilot_session_module, "ABORT_SETTLE_SECONDS", 0.05):
                    task = asyncio.create_task(
                        self.run_task(
                            context=context,
                            harness=lambda: harness,
                            invocation_store=invocation_store,
                        )
                    )
                    try:
                        await asyncio.wait_for(entered.wait(), 2)
                        (context.shutdown if shutdown else context.cancel).set()
                        result, stream, state_store, _ = await asyncio.wait_for(task, 2)
                    finally:
                        if not task.done():
                            task.cancel()
                        await asyncio.gather(task, return_exceptions=True)
                self.assertEqual(sent, ["initial"])
                harness.test_session.abort.assert_awaited()
                if shutdown:
                    self.assertEqual(result, "deferred")
                    context.exit_for_recovery.assert_awaited_once()
                    # Recovery re-drives the input whose delivery is unknown.
                    self.assertEqual(
                        state_store.value["input_journal"][0]["status"], "accepted"
                    )
                    self.assertEqual(
                        invocation_store.records["invocation"]["status"], "running"
                    )
                else:
                    context.exit_for_recovery.assert_not_awaited()
                    self.assertEqual(state_store.value["input_journal"], [])
                    self.assertEqual(
                        invocation_store.records["invocation"]["status"], "cancelled"
                    )
                    self.assertEqual(stream.frames[-1]["type"], "cancelled")

    async def test_stop_interrupts_unanswered_cli_start(self):
        for shutdown in (False, True):
            with self.subTest(shutdown=shutdown):
                harness, sent, _ = self._hanging_harness()
                start_entered = asyncio.Event()
                start_cancelled = asyncio.Event()

                async def hanging_start(*_args, **_kwargs):
                    start_entered.set()
                    try:
                        await asyncio.Future()
                    except asyncio.CancelledError:
                        start_cancelled.set()
                        raise

                harness.start = AsyncMock(side_effect=hanging_start)
                harness.close = AsyncMock()
                context = self.context(
                    native_input_id="initial-input", cancel_requested=not shutdown
                )
                invocation_store = FakeInvocationStore()
                task = asyncio.create_task(
                    self.run_task(
                        context=context,
                        harness=lambda: harness,
                        invocation_store=invocation_store,
                    )
                )
                try:
                    await asyncio.wait_for(start_entered.wait(), 2)
                    (context.shutdown if shutdown else context.cancel).set()
                    result, _, state_store, snapshot = await asyncio.wait_for(task, 2)
                finally:
                    if not task.done():
                        task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
                self.assertTrue(start_cancelled.is_set())
                self.assertEqual(sent, [])
                harness.close.assert_awaited()
                snapshot.save.assert_not_awaited()
                if shutdown:
                    self.assertEqual(result, "deferred")
                    self.assertEqual(
                        state_store.value["input_journal"][0]["status"], "accepted"
                    )
                else:
                    self.assertEqual(
                        invocation_store.records["invocation"]["status"], "cancelled"
                    )

    async def test_stop_interrupts_unanswered_follow_up_send(self):
        harness, sent, entered = self._hanging_harness(hang_on=("follow up",))
        context = self.context()
        invocation_store = FakeInvocationStore()
        with patch.object(copilot_session_module, "ABORT_SETTLE_SECONDS", 0.05):
            task = asyncio.create_task(
                self.run_task(
                    context=context,
                    harness=lambda: harness,
                    invocation_store=invocation_store,
                )
            )
            request = None
            try:
                async def initial_sent():
                    while not harness.test_session.send.await_count:
                        await asyncio.sleep(0)

                await asyncio.wait_for(initial_sent(), 2)
                request = asyncio.create_task(
                    main.handle_invoke(
                        HttpValidationTests.request(
                            {"input": "follow up", "input_id": "follow-up"},
                            invocation_id="follow-up-request",
                        )
                    )
                )
                await asyncio.wait_for(entered.wait(), 2)
                context.shutdown.set()
                response = await asyncio.wait_for(request, 2)
                result, _, state_store, _ = await asyncio.wait_for(task, 2)
            finally:
                pending = [task] + ([request] if request is not None else [])
                for item in pending:
                    if not item.done():
                        item.cancel()
                await asyncio.gather(*pending, return_exceptions=True)
        # Delivery is unknown: no fallback turn, and the id stays claimed. The
        # receipt names the kept input so a retry with the same input_id is
        # deduplicated; nothing invites a blind retry.
        self.assertEqual(response.status_code, 503)
        body = json.loads(response.body)
        self.assertEqual(body["error"], "interrupted")
        self.assertEqual(body["input_id"], "follow-up")
        self.assertEqual(body["invocation_id"], "invocation")
        self.assertEqual(body["task_id"], "copilot-session")
        self.assertNotIn("retry-after", response.headers)
        self.assertIn("follow-up-request", invocation_store.claims)
        self.assertEqual(sent, ["initial", "follow up"])
        self.assertEqual(result, "deferred")
        follow_up = next(
            record
            for record in state_store.value["input_journal"]
            if record["input_id"] == "follow-up"
        )
        self.assertEqual(follow_up["status"], "accepted")

    async def test_steering_short_circuit_supersedes_turn_and_keeps_its_input(self):
        # The SDK pre-sets ctx.cancel (without cancel_requested) on a steered
        # turn when newer starts are queued behind it. The turn must not start
        # or retire anything: the next turn delivers its input first.
        context = self.context(
            cancel=True, is_steered_turn=True, native_input_id="initial-input"
        )
        _, stream, state_store, snapshot = await asyncio.wait_for(
            self.run_task(
                context=context,
                harness=QueueHarness,
                invocation_store=self.invocation_store,
            ),
            2,
        )
        first = QueueHarness.instances[-1]
        first.start.assert_not_awaited()
        self.assertEqual(first.sent, [])
        snapshot.save.assert_not_awaited()
        context.exit_for_recovery.assert_not_awaited()
        record = self.invocation_store.records["invocation"]
        self.assertEqual(record["status"], "superseded")
        self.assertEqual(record["task_status"], "suspended")
        self.assertEqual(stream.frames[-1]["type"], "superseded")
        stream.close.assert_awaited_once()
        self.assertEqual(
            [
                (entry["input_id"], entry["status"])
                for entry in state_store.value["input_journal"]
            ],
            [("initial-input", "accepted")],
        )

        QueueHarness.instances.clear()
        next_context = self.context(
            invocation_id="next-invocation",
            framework_input_id="next-framework-input",
            native_input_id="next-input",
            prompt="next",
        )
        task = asyncio.create_task(
            self.run_task(
                context=next_context,
                state=state_store.value,
                harness=QueueHarness,
                invocation_store=self.invocation_store,
            )
        )
        try:
            async def both_sent():
                while (
                    not QueueHarness.instances
                    or len(QueueHarness.instances[-1].sent) < 2
                ):
                    await asyncio.sleep(0)

            await asyncio.wait_for(both_sent(), 2)
            await QueueHarness.instances[-1].queue.put(None)
            _, _, next_state, _ = await asyncio.wait_for(task, 2)
        finally:
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        self.assertEqual(
            QueueHarness.instances[-1].sent,
            [("initial", "enqueue"), ("next", "enqueue")],
        )
        self.assertEqual(
            self.invocation_store.records["next-invocation"]["status"], "completed"
        )
        self.assertEqual(next_state.value["input_journal"], [])

    async def test_recovered_entry_with_preset_cancel_is_superseded(self):
        # A follow-up queued while the turn was stopping leaves the SDK's
        # steering cancel_requested set, so the recovered entry starts with
        # ctx.cancel pre-set but is_steered_turn False and no pending count.
        context = self.context(
            entry_mode="recovered", cancel=True, native_input_id="initial-input"
        )
        _, stream, state_store, _ = await asyncio.wait_for(
            self.run_task(
                context=context,
                state={
                    "input_journal": [
                        {
                            "input_id": "initial-input",
                            "prompt": "initial",
                            "mode": "enqueue",
                            "status": "accepted",
                            "invocation_id": "invocation",
                        }
                    ]
                },
                harness=QueueHarness,
                invocation_store=self.invocation_store,
            ),
            2,
        )
        self.assertEqual(
            self.invocation_store.records["invocation"]["status"], "superseded"
        )
        self.assertEqual(stream.frames[-1]["type"], "superseded")
        stream.close.assert_awaited_once()
        self.assertEqual(
            state_store.value["input_journal"][0]["status"], "accepted"
        )

    async def test_steering_cancel_mid_turn_retires_only_delivered_inputs(self):
        # The steering poll records pending_input_count and then sets
        # ctx.cancel on a running turn. What the turn delivered is consumed,
        # not replayed; what it never delivered goes to the next turn.
        class SteeredHarness(QueueHarness):
            async def events(self):
                context.pending_input_count = 1
                context.cancel.set()
                while not self.abort.await_count:
                    await asyncio.sleep(0)
                if False:
                    yield None

        context = self.context(native_input_id="initial-input")
        undelivered = {
            "input_id": "other",
            "prompt": "other",
            "mode": "enqueue",
            "status": "accepted",
            "invocation_id": "other-invocation",
        }
        _, stream, state_store, _ = await asyncio.wait_for(
            self.run_task(
                context=context,
                state={"input_journal": [dict(undelivered)]},
                harness=SteeredHarness,
                invocation_store=self.invocation_store,
            ),
            2,
        )
        self.assertEqual(
            self.invocation_store.records["invocation"]["status"], "superseded"
        )
        self.assertEqual(stream.frames[-1]["type"], "superseded")
        self.assertEqual(
            [entry["input_id"] for entry in state_store.value["input_journal"]],
            [],
        )
        self.assertEqual(
            SteeredHarness.instances[-1].sent,
            [("other", "enqueue"), ("initial", "enqueue")],
        )

    async def test_cancel_without_cause_keeps_durable_state_for_the_lease_owner(self):
        # Lease loss, renewal failure and eviction set ctx.cancel with no cause
        # flag. Another execution may own the task: write no state or snapshot,
        # leave the stream open, and keep every journaled control.
        class LeaseLostHarness(QueueHarness):
            async def events(self):
                context.cancel.set()
                while not self.abort.await_count:
                    await asyncio.sleep(0)
                if False:
                    yield None

        context = self.context(native_input_id="initial-input")
        log = []
        result, stream, state_store, snapshot = await asyncio.wait_for(
            self.run_task(
                context=context,
                harness=LeaseLostHarness,
                invocation_store=self.invocation_store,
                log=log,
            ),
            2,
        )
        self.assertIsNone(result)
        context.exit_for_recovery.assert_not_awaited()
        record = self.invocation_store.records["invocation"]
        self.assertEqual(record["status"], "interrupted")
        self.assertEqual(record["task_status"], "in_progress")
        self.assertEqual(stream.frames[-1]["type"], "interrupted")
        stream.close.assert_not_awaited()
        writes_after_delivery = log[log.index("state:delivered") + 1 :]
        self.assertFalse(
            [entry for entry in writes_after_delivery if entry.startswith("state:")]
        )
        self.assertEqual(
            state_store.value["input_journal"][0]["input_id"], "initial-input"
        )

    async def test_lease_loss_never_overwrites_a_new_owners_finished_status(self):
        invocation_store = self.invocation_store

        class TakenOverHarness(QueueHarness):
            async def events(self):
                context.cancel.set()
                # The new owner finishes the turn before this one settles.
                invocation_store.records["invocation"]["status"] = "completed"
                while not self.abort.await_count:
                    await asyncio.sleep(0)
                if False:
                    yield None

        context = self.context(native_input_id="initial-input")
        await asyncio.wait_for(
            self.run_task(
                context=context,
                harness=TakenOverHarness,
                invocation_store=invocation_store,
            ),
            2,
        )
        self.assertEqual(invocation_store.records["invocation"]["status"], "completed")

    async def test_lease_loss_failures_never_record_a_non_owner_failure(self):
        # Lease loss often comes with storage trouble. Neither a failing
        # status write nor a failing abort may record "failed" or close the
        # stream for an invocation another execution may own.
        for failure in ("status_write", "watcher_abort", "abort"):
            with self.subTest(failure=failure):
                QueueHarness.instances.clear()
                invocation_store = FakeInvocationStore()

                class LeaseLostHarness(QueueHarness):
                    async def events(self):
                        context.cancel.set()
                        while not self.abort.await_count:
                            await asyncio.sleep(0)
                        if False:
                            yield None

                    async def _abort(self):
                        # The watcher aborts first; classification aborts again.
                        if (failure == "watcher_abort") or (
                            failure == "abort" and self.abort.await_count > 1
                        ):
                            raise RuntimeError("abort failed")

                if failure == "status_write":
                    invocation_store.put_if_status = AsyncMock(
                        side_effect=OSError("storage unavailable")
                    )
                context = self.context(native_input_id="initial-input")
                stream = FakeStream()
                run = self.run_task(
                    context=context,
                    harness=LeaseLostHarness,
                    invocation_store=invocation_store,
                    stream=stream,
                )
                if failure != "status_write":
                    with self.assertRaisesRegex(RuntimeError, "abort failed"):
                        await asyncio.wait_for(run, 2)
                else:
                    await asyncio.wait_for(run, 2)
                self.assertEqual(
                    invocation_store.records["invocation"]["status"], "running"
                )
                self.assertNotIn(
                    "turn_failed", [frame["type"] for frame in stream.frames]
                )
                stream.close.assert_not_awaited()

    async def test_lease_loss_drains_checkpoints_and_questions_without_writing(self):
        # Requests queued behind a lease loss must not overwrite a replacement
        # owner's snapshot or state; they are unblocked without writing.
        acks = []

        class LeaseLostHarness(QueueHarness):
            async def events(self):
                context.cancel.set()
                loop = asyncio.get_running_loop()
                checkpoint = TodoCheckpointRequest("fingerprint", loop.create_future())
                question = ElicitationRequest(
                    "question", "Proceed?", {}, loop.create_future()
                )
                acks.extend([checkpoint.acknowledged, question.acknowledged])
                yield checkpoint
                yield question
                while not self.abort.await_count:
                    await asyncio.sleep(0)

        context = self.context(native_input_id="initial-input")
        log = []
        _, stream, state_store, snapshot = await asyncio.wait_for(
            self.run_task(
                context=context,
                harness=LeaseLostHarness,
                invocation_store=self.invocation_store,
                log=log,
            ),
            2,
        )
        snapshot.save.assert_not_awaited()
        writes_after_delivery = log[log.index("state:delivered") + 1 :]
        self.assertFalse(
            [entry for entry in writes_after_delivery if entry.startswith("state:")]
        )
        self.assertEqual(state_store.value.get("elicitations") or {}, {})
        for ack in acks:
            self.assertIsInstance(ack.exception(), HarnessClosingError)
        frame_types = [frame["type"] for frame in stream.frames]
        self.assertNotIn("todo_checkpoint", frame_types)
        self.assertNotIn("elicitation_request", frame_types)
        self.assertEqual(frame_types[-1], "interrupted")

    async def test_lease_loss_is_not_revived_by_a_later_cancel_cause(self):
        # The lease-loss decision is made when the stop is first seen. A client
        # cancel or a queued start that lands during the drain must not turn
        # it into a cancelled or superseded turn that clears the journal.
        for late in ("client_cancel", "queued_start"):
            with self.subTest(late=late):
                QueueHarness.instances.clear()
                agent._CLIENT_CANCEL_REQUESTED.clear()
                invocation_store = FakeInvocationStore()

                class LateCauseHarness(QueueHarness):
                    async def events(self):
                        context.cancel.set()
                        while not self.abort.await_count:
                            await asyncio.sleep(0)
                        if late == "client_cancel":
                            agent.mark_client_cancel("session")
                        else:
                            context.pending_input_count = 1
                        if False:
                            yield None

                context = self.context(native_input_id="initial-input")
                log = []
                _, _, state_store, snapshot = await asyncio.wait_for(
                    self.run_task(
                        context=context,
                        harness=LateCauseHarness,
                        invocation_store=invocation_store,
                        log=log,
                    ),
                    2,
                )
                self.assertEqual(
                    invocation_store.records["invocation"]["status"], "interrupted"
                )
                snapshot.save.assert_not_awaited()
                writes_after_delivery = log[log.index("state:delivered") + 1 :]
                self.assertFalse(
                    [e for e in writes_after_delivery if e.startswith("state:")]
                )
                self.assertEqual(
                    [r["input_id"] for r in state_store.value["input_journal"]],
                    ["initial-input"],
                )

    async def test_follow_up_sent_as_the_lease_is_lost_reports_unknown_delivery(self):
        # The send completed but its delivery receipt cannot be written: the
        # caller must not get "delivered"; the accepted record stays durable
        # for the task's new owner to re-drive.
        class SentThenLostHarness(QueueHarness):
            async def send(self, prompt, *, mode=None, causal_idle=False):
                result = await super().send(
                    prompt, mode=mode, causal_idle=causal_idle
                )
                if prompt == "follow up":
                    context.cancel.set()
                return result

            async def _abort(self):
                await self.queue.put(None)

        context = self.context(native_input_id="initial-input")
        task = asyncio.create_task(
            self.run_task(
                context=context,
                harness=SentThenLostHarness,
                invocation_store=self.invocation_store,
            )
        )
        try:
            async def initial_sent():
                while not (
                    SentThenLostHarness.instances
                    and SentThenLostHarness.instances[-1].sent
                ):
                    await asyncio.sleep(0)

            await asyncio.wait_for(initial_sent(), 2)
            with self.assertRaises(SendInterruptedError) as raised:
                await asyncio.wait_for(
                    agent.submit_native_input(
                        "session", "follow-up", "follow up", "enqueue"
                    ),
                    2,
                )
            self.assertEqual(raised.exception.receipt["input_id"], "follow-up")
            _, _, state_store, _ = await asyncio.wait_for(task, 2)
        finally:
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        follow_up = next(
            record
            for record in state_store.value["input_journal"]
            if record["input_id"] == "follow-up"
        )
        self.assertEqual(follow_up["status"], "accepted")
        self.assertEqual(
            self.invocation_store.records["invocation"]["status"], "interrupted"
        )

    async def test_lease_loss_while_closing_a_drained_turn_still_completes_it(self):
        class LateLossHarness(QueueHarness):
            async def _close(self):
                context.cancel.set()
                await super()._close()

        context = self.context(native_input_id="initial-input")
        task = asyncio.create_task(
            self.run_task(
                context=context,
                harness=LateLossHarness,
                invocation_store=self.invocation_store,
            )
        )
        try:
            async def initial_sent():
                while not (
                    LateLossHarness.instances and LateLossHarness.instances[-1].sent
                ):
                    await asyncio.sleep(0)

            await asyncio.wait_for(initial_sent(), 2)
            await LateLossHarness.instances[-1].queue.put(None)
            _, stream, state_store, _ = await asyncio.wait_for(task, 2)
        finally:
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        self.assertEqual(
            self.invocation_store.records["invocation"]["status"], "completed"
        )
        self.assertEqual(stream.frames[-1]["type"], "turn_complete")
        stream.close.assert_awaited_once()
        self.assertEqual(state_store.value["input_journal"], [])

    async def test_legacy_names_never_load_another_sessions_state_or_config(self):
        other = "other-session"
        colliding = session_storage_key(other)
        with patch.object(agent, "FoundryStateStore") as legacy_store:
            self.assertIsNone(await agent._get_legacy_state_item(colliding))
            # Case-insensitive file systems resolve uppercase hex to the same name.
            self.assertIsNone(await agent._get_legacy_state_item(colliding.upper()))
        legacy_store.assert_not_called()

        root = self.root / "config"
        with patch.object(agent, "_CONFIG_ROOT", root):
            other_current = agent._config_dir_for(other)
            (other_current / "session-state" / other).mkdir(parents=True)
            (other_current / "session-store.db").write_bytes(b"other")
            target = agent._config_dir_for(colliding)
            self.assertFalse(agent._migrate_legacy_config_dir(colliding, target))
            self.assertFalse(target.exists())
            # A legacy directory the session really owns still migrates.
            (other_current / "session-state" / colliding).mkdir()
            self.assertTrue(agent._migrate_legacy_config_dir(colliding, target))

    async def test_ownership_lost_during_initial_state_read_writes_nothing(self):
        class LosingStateStore(FakeStateStore):
            async def get_item(self, key):
                context.cancel.set()  # the lease is lost during the read
                return await super().get_item(key)

        context = self.context(native_input_id="initial-input")
        state_store = LosingStateStore({"input_journal": []}, log := [])
        with patch.object(agent, "_CONFIG_ROOT", self.root / "config"), patch.object(
            agent, "_SNAPSHOT_STORE", snapshot_fake(restore=AsyncMock(), save=AsyncMock())
        ), patch.object(agent, "_INVOCATION_STORE", self.invocation_store), patch.object(
            agent, "CopilotHarness", QueueHarness
        ), patch.object(
            agent.streams, "get_or_create", AsyncMock(return_value=FakeStream())
        ), patch.object(
            agent.FoundryStateStore, "get_or_create", AsyncMock(return_value=state_store)
        ), patch.object(
            agent, "_get_legacy_state_item", AsyncMock(return_value=None)
        ):
            result = await asyncio.wait_for(agent.copilot_agent._fn(context), 2)
        self.assertIsNone(result)
        self.assertEqual(log, [])
        self.assertNotIn("invocation", self.invocation_store.records)

    async def test_retried_state_write_that_landed_is_not_a_conflict(self):
        # The storage client retries a conditional write whose response was
        # lost; the retry's precondition failure is this write's own doing.
        class LostResponseStateStore(FakeStateStore):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                self.lost = False

            async def set_item(self, key, value, **kwargs):
                ref = await super().set_item(key, value, **kwargs)
                if not self.lost:
                    self.lost = True
                    raise FoundryStoragePreconditionError("retried after it landed")
                return ref

        with patch.object(agent.FoundryStateStore, "get_or_create") as get_or_create:
            state_store = LostResponseStateStore({"input_journal": []})
            get_or_create.return_value = state_store
            with patch.object(agent, "_CONFIG_ROOT", self.root / "config"), patch.object(
                agent, "_SNAPSHOT_STORE",
                snapshot_fake(restore=AsyncMock(return_value=False), save=AsyncMock()),
            ), patch.object(agent, "CopilotHarness", ImmediateHarness), patch.object(
                agent.streams, "get_or_create", AsyncMock(return_value=FakeStream())
            ), patch.object(
                agent, "_get_legacy_state_item", AsyncMock(return_value=None)
            ):
                await asyncio.wait_for(
                    agent.copilot_agent._fn(
                        self.context(native_input_id="initial-input")
                    ),
                    2,
                )
        self.assertTrue(state_store.lost)
        self.assertEqual(
            self.invocation_store.records["invocation"]["status"], "completed"
        )
        self.assertEqual(state_store.value["input_journal"], [])

    async def test_startup_reapplies_its_prompt_after_a_stale_state_write(self):
        # A stale execution writes the state between this turn's initial read
        # and its journal write. This turn still holds the lease, so it keeps
        # both: it re-reads, re-journals its prompt and delivers both inputs.
        stale_state = {
            "input_journal": [
                {
                    "input_id": "stale-input",
                    "prompt": "stale",
                    "mode": "enqueue",
                    "status": "accepted",
                    "invocation_id": "stale-invocation",
                }
            ]
        }

        class RacingStateStore(FakeStateStore):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                self.raced = False

            async def set_item(self, key, value, **kwargs):
                if not self.raced:
                    self.raced = True
                    self._write(key, stale_state, {"write_id": "stale"})
                return await super().set_item(key, value, **kwargs)

        state_store = RacingStateStore({"input_journal": []})
        with patch.object(agent, "_CONFIG_ROOT", self.root / "config"), patch.object(
            agent, "_SNAPSHOT_STORE",
            snapshot_fake(restore=AsyncMock(return_value=False), save=AsyncMock()),
        ), patch.object(agent, "CopilotHarness", ImmediateHarness), patch.object(
            agent.streams, "get_or_create", AsyncMock(return_value=FakeStream())
        ), patch.object(
            agent.FoundryStateStore, "get_or_create", AsyncMock(return_value=state_store)
        ), patch.object(
            agent, "_get_legacy_state_item", AsyncMock(return_value=None)
        ):
            await asyncio.wait_for(
                agent.copilot_agent._fn(self.context(native_input_id="initial-input")),
                2,
            )
        self.assertTrue(state_store.raced)
        self.assertEqual(
            ImmediateHarness.instances[-1].sent,
            [("stale", "enqueue"), ("initial", "enqueue")],
        )
        self.assertEqual(
            self.invocation_store.records["invocation"]["status"], "completed"
        )

    async def test_successor_state_write_fences_this_execution(self):
        # Another execution writes the session state mid-turn: this one's next
        # conditional write fails, it stops, and it never overwrites the state.
        successor_state = {"input_journal": [], "owner": "successor"}

        class SuccessorHarness(QueueHarness):
            async def events(self):
                state_store.value = copy.deepcopy(successor_state)
                state_store.version += 1
                checkpoint = TodoCheckpointRequest(
                    "fingerprint", asyncio.get_running_loop().create_future()
                )
                yield checkpoint
                while not self.abort.await_count:
                    await asyncio.sleep(0)

        context = self.context(native_input_id="initial-input")
        state_store = None

        original = FakeStateStore.__init__

        def capture(self, *args, **kwargs):
            nonlocal state_store
            original(self, *args, **kwargs)
            state_store = self

        with patch.object(FakeStateStore, "__init__", capture):
            _, stream, _, _ = await asyncio.wait_for(
                self.run_task(
                    context=context,
                    harness=SuccessorHarness,
                    invocation_store=self.invocation_store,
                ),
                2,
            )
        self.assertEqual(state_store.value, successor_state)
        self.assertEqual(
            self.invocation_store.records["invocation"]["status"], "interrupted"
        )
        self.assertEqual(stream.frames[-1]["type"], "interrupted")

    async def test_unvouched_local_copy_prefers_the_durable_snapshot(self):
        # When this process never committed or restored the snapshot, or the
        # durable one moved on, a durable snapshot replaces the local copy (and
        # its ETag fences later commits); without one, the local copy is kept.
        cases = [
            ("successor_committed", {"has_snapshot": True, "snapshot_etag": "theirs"}, "mine", True),
            ("unrecorded_snapshot", {}, None, True),
            ("snapshot_expired", {"has_snapshot": True, "snapshot_etag": "mine"}, None, False),
        ]
        for name, state, committed, restorable in cases:
            with self.subTest(case=name):
                QueueHarness.instances.clear()
                config = self.root / name / session_storage_key("session")
                workspace = config / "session-state" / "session"
                workspace.mkdir(parents=True)
                sqlite3.connect(config / "session-store.db").close()
                sqlite3.connect(workspace / "session.db").close()
                snapshot = snapshot_fake(
                    restore=AsyncMock(return_value=restorable), save=AsyncMock()
                )
                snapshot.fenced = True
                snapshot.committed_etag = lambda _session_id, value=committed: value
                invocation_store = FakeInvocationStore()
                with patch.object(agent, "_SNAPSHOT_STORE", snapshot), patch.object(
                    agent, "_CONFIG_ROOT", self.root / name
                ), patch.object(agent, "_INVOCATION_STORE", invocation_store), patch.object(
                    agent, "CopilotHarness", ImmediateHarness
                ), patch.object(
                    agent.streams, "get_or_create", AsyncMock(return_value=FakeStream())
                ), patch.object(
                    agent.FoundryStateStore,
                    "get_or_create",
                    AsyncMock(return_value=FakeStateStore(state)),
                ), patch.object(
                    agent, "_get_legacy_state_item", AsyncMock(return_value=None)
                ):
                    await asyncio.wait_for(agent.copilot_agent._fn(self.context()), 2)
                snapshot.restore.assert_awaited_once()
                # The local copy is at least as new as any pre-hash snapshot.
                self.assertIs(
                    snapshot.restore.await_args.kwargs["include_legacy"], False
                )
                self.assertEqual(
                    invocation_store.records["invocation"]["status"], "completed"
                )

    def _full_journal(self):
        return {
            "input_journal": [
                {
                    "input_id": name,
                    "prompt": name,
                    "mode": "enqueue",
                    "status": "accepted",
                    "invocation_id": "earlier-invocation",
                }
                for name in ("first", "second")
            ]
        }

    async def test_full_journal_is_drained_before_the_turn_accepts_its_prompt(self):
        # Inherited controls fill the journal. The running turn delivers them,
        # and once their idle frees room it journals and delivers its own
        # prompt, so the journal never holds more than its bound.
        log = []
        context = self.context(native_input_id="initial-input")
        with patch.object(agent, "_MAX_INPUT_JOURNAL_ENTRIES", 2):
            task = asyncio.create_task(
                self.run_task(
                    context=context,
                    state=self._full_journal(),
                    harness=QueueHarness,
                    invocation_store=self.invocation_store,
                    log=log,
                )
            )
            try:
                async def sent(count):
                    while not (
                        QueueHarness.instances
                        and len(QueueHarness.instances[-1].sent) >= count
                    ):
                        await asyncio.sleep(0)

                await asyncio.wait_for(sent(2), 2)
                await QueueHarness.instances[-1].queue.put(None)  # backlog idle
                await asyncio.wait_for(sent(3), 2)
                await QueueHarness.instances[-1].queue.put(None)  # prompt idle
                _, stream, state_store, _ = await asyncio.wait_for(task, 2)
            finally:
                if not task.done():
                    task.cancel()
                await asyncio.gather(task, return_exceptions=True)
        self.assertEqual(
            QueueHarness.instances[-1].sent,
            [("first", "enqueue"), ("second", "enqueue"), ("initial", "enqueue")],
        )
        self.assertEqual(
            self.invocation_store.records["invocation"]["status"], "completed"
        )
        self.assertEqual(state_store.value["input_journal"], [])
        self.assertLessEqual(
            max(len(entry.split(":", 1)[1].split(",")) for entry in log), 2
        )

    async def test_short_circuited_turn_with_a_full_journal_defers_its_prompt(self):
        # A short-circuited turn cannot drain the journal; its prompt waits
        # durably for the turn that can, and a bounded wait list refuses
        # visibly only once it is full too.
        context = self.context(cancel=True, native_input_id="initial-input")
        with patch.object(agent, "_MAX_INPUT_JOURNAL_ENTRIES", 2):
            _, _, state_store, _ = await asyncio.wait_for(
                self.run_task(
                    context=context,
                    state=self._full_journal(),
                    harness=QueueHarness,
                    invocation_store=self.invocation_store,
                ),
                2,
            )
        self.assertEqual(
            self.invocation_store.records["invocation"]["status"], "superseded"
        )
        self.assertEqual(
            [r["input_id"] for r in state_store.value["deferred_starts"]],
            ["initial-input"],
        )
        self.assertEqual(len(state_store.value["input_journal"]), 2)

        self.invocation_store = FakeInvocationStore()
        with patch.object(agent, "_MAX_INPUT_JOURNAL_ENTRIES", 2), patch.object(
            agent, "_MAX_DEFERRED_STARTS", 1
        ), self.assertRaisesRegex(RuntimeError, "journal is full; resend"):
            await asyncio.wait_for(
                self.run_task(
                    context=self.context(
                        cancel=True,
                        invocation_id="later-invocation",
                        framework_input_id="later-framework-input",
                        native_input_id="later-input",
                    ),
                    state=state_store.value,
                    harness=QueueHarness,
                    invocation_store=self.invocation_store,
                ),
                2,
            )

    def test_cancel_retires_only_its_own_deferred_start(self):
        def start(owner):
            return {
                "input_id": owner,
                "prompt": owner,
                "mode": "enqueue",
                "status": "deferred",
                "invocation_id": owner,
            }

        state = {"deferred_starts": [start("invocation"), start("other-invocation")]}
        agent._finalize_controls(state, "cancelled", invocation_id="invocation")
        self.assertEqual(state["deferred_starts"], [start("other-invocation")])

    async def test_next_running_turn_delivers_deferred_starts_in_arrival_order(self):
        # Prompts left waiting by short-circuited turns are delivered after the
        # backlog and before the running turn's own prompt.
        state = self._full_journal()
        state["deferred_starts"] = [
            {
                "input_id": "waiting",
                "prompt": "waiting",
                "mode": "enqueue",
                "status": "deferred",
                "invocation_id": "short-circuited-invocation",
            }
        ]
        context = self.context(native_input_id="initial-input")
        with patch.object(agent, "_MAX_INPUT_JOURNAL_ENTRIES", 2):
            task = asyncio.create_task(
                self.run_task(
                    context=context,
                    state=state,
                    harness=QueueHarness,
                    invocation_store=self.invocation_store,
                )
            )
            try:
                async def sent(count):
                    while not (
                        QueueHarness.instances
                        and len(QueueHarness.instances[-1].sent) >= count
                    ):
                        await asyncio.sleep(0)

                await asyncio.wait_for(sent(2), 2)
                # A follow-up must not overtake the waiting starts.
                with self.assertRaisesRegex(agent.InputRejectedError, "journal is full"):
                    await asyncio.wait_for(
                        agent.submit_native_input(
                            "session", "late", "late follow-up", "enqueue"
                        ),
                        2,
                    )
                # A retry of the waiting start is acknowledged, not refused.
                retry = await asyncio.wait_for(
                    agent.submit_native_input("session", "waiting", "waiting", "enqueue"),
                    2,
                )
                self.assertEqual(retry["status"], "deferred")
                self.assertTrue(retry["deduplicated"])
                self.assertEqual(retry["invocation_id"], "short-circuited-invocation")
                await QueueHarness.instances[-1].queue.put(None)
                await asyncio.wait_for(sent(4), 2)
                await QueueHarness.instances[-1].queue.put(None)
                _, _, state_store, _ = await asyncio.wait_for(task, 2)
            finally:
                if not task.done():
                    task.cancel()
                await asyncio.gather(task, return_exceptions=True)
        self.assertEqual(
            [prompt for prompt, _mode in QueueHarness.instances[-1].sent],
            ["first", "second", "waiting", "initial"],
        )
        self.assertEqual(state_store.value["input_journal"], [])
        self.assertEqual(state_store.value["deferred_starts"], [])

    async def test_superseded_turn_hands_its_deferred_prompt_to_the_next_turn(self):
        class SteeredHarness(QueueHarness):
            async def events(self):
                while len(self.sent) < 2:
                    await asyncio.sleep(0)
                context.pending_input_count = 1
                context.cancel.set()
                while not self.abort.await_count:
                    await asyncio.sleep(0)
                if False:
                    yield None

        context = self.context(native_input_id="initial-input")
        with patch.object(agent, "_MAX_INPUT_JOURNAL_ENTRIES", 2):
            _, _, state_store, _ = await asyncio.wait_for(
                self.run_task(
                    context=context,
                    state=self._full_journal(),
                    harness=SteeredHarness,
                    invocation_store=self.invocation_store,
                ),
                2,
            )
        self.assertEqual(
            self.invocation_store.records["invocation"]["status"], "superseded"
        )
        # The delivered backlog is retired; the prompt still waits durably.
        self.assertEqual(state_store.value["input_journal"], [])
        self.assertEqual(
            [
                (entry["input_id"], entry["status"])
                for entry in state_store.value["deferred_starts"]
            ],
            [("initial-input", "deferred")],
        )

    async def test_explicit_cancel_keeps_controls_promised_by_other_invocations(self):
        # A superseded or interrupted invocation's undelivered controls are
        # promised to the next turn; cancelling that turn before it delivers
        # them must not discard them.
        QueueHarness.start_gate = asyncio.Event()
        context = self.context(native_input_id="own-input", cancel_requested=True)
        inherited_input = {
            "input_id": "inherited",
            "prompt": "inherited",
            "mode": "enqueue",
            "status": "accepted",
            "invocation_id": "superseded-invocation",
        }
        state = {
            "input_journal": [dict(inherited_input)],
            "elicitations": {
                "inherited-question": {
                    "elicitation_id": "inherited-question",
                    "decision": {"action": "accept", "content": {}},
                    "delivery": "accepted",
                    "decision_invocation_id": "superseded-invocation",
                },
                "own-question": {
                    "elicitation_id": "own-question",
                    "decision": {"action": "accept", "content": {}},
                    "delivery": "accepted",
                    "decision_invocation_id": "invocation",
                },
            },
        }
        task = asyncio.create_task(
            self.run_task(
                context=context,
                state=state,
                harness=QueueHarness,
                invocation_store=self.invocation_store,
            )
        )
        try:
            async def start_entered():
                while not (
                    QueueHarness.instances
                    and QueueHarness.instances[-1].start.await_count
                ):
                    await asyncio.sleep(0)

            await asyncio.wait_for(start_entered(), 2)
            context.cancel.set()
            _, stream, state_store, _ = await asyncio.wait_for(task, 2)
        finally:
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        self.assertEqual(
            self.invocation_store.records["invocation"]["status"], "cancelled"
        )
        self.assertEqual(state_store.value["input_journal"], [inherited_input])
        self.assertEqual(
            list(state_store.value["elicitations"]), ["inherited-question"]
        )

    async def test_stop_completes_when_cli_never_answers_abort(self):
        # session.abort is an RPC with no timeout; a CLI that never answers it
        # must not keep the turn from its stopping boundary.
        for shutdown in (False, True):
            with self.subTest(shutdown=shutdown):
                QueueHarness.instances.clear()
                harness, sent, entered = self._hanging_harness(
                    idle_on_abort=False, abort_hangs=True
                )
                context = self.context(
                    native_input_id="initial-input", cancel_requested=not shutdown
                )
                invocation_store = FakeInvocationStore()
                with patch.object(copilot_session_module, "ABORT_SETTLE_SECONDS", 0.05):
                    task = asyncio.create_task(
                        self.run_task(
                            context=context,
                            harness=lambda: harness,
                            invocation_store=invocation_store,
                        )
                    )
                    try:
                        await asyncio.wait_for(entered.wait(), 2)
                        (context.shutdown if shutdown else context.cancel).set()
                        result, _, state_store, _ = await asyncio.wait_for(task, 2)
                    finally:
                        if not task.done():
                            task.cancel()
                        await asyncio.gather(task, return_exceptions=True)
                self.assertEqual(sent, ["initial"])
                harness.test_session.abort.assert_awaited()
                if shutdown:
                    self.assertEqual(result, "deferred")
                    self.assertEqual(
                        state_store.value["input_journal"][0]["status"], "accepted"
                    )
                else:
                    self.assertEqual(
                        invocation_store.records["invocation"]["status"], "cancelled"
                    )

    async def test_close_bounds_client_stop_and_retires_the_session(self):
        harness = CopilotHarness()

        async def hanging_stop():
            await asyncio.Future()

        client = SimpleNamespace(
            stop=AsyncMock(side_effect=hanging_stop), force_stop=AsyncMock()
        )
        session = SimpleNamespace(abort=AsyncMock())
        harness._client = client
        harness.session = session
        with patch.object(copilot_session_module, "CLIENT_STOP_SECONDS", 0.05):
            await asyncio.wait_for(harness.close(), 2)
        client.force_stop.assert_awaited_once()
        self.assertIsNone(harness.session)
        # A stop after close must not reach the stopped CLI.
        await asyncio.wait_for(harness.abort(), 2)
        session.abort.assert_not_awaited()

    async def test_native_input_waits_for_ready_and_is_durable_before_202(self):
        log = []
        QueueHarness.start_gate = asyncio.Event()
        QueueHarness.log = log
        context = self.context()
        with patch.object(agent, "_CONFIG_ROOT", self.root / "config"):
            slot = agent.reserve_harness("session")
        self.assertFalse(slot.ready.done())

        stream = FakeStream()
        state_store = FakeStateStore({}, log)
        snapshot = snapshot_fake(
            restore=AsyncMock(return_value=False),
            save=AsyncMock(side_effect=lambda *args, **kwargs: log.append("snapshot")),
        )
        with patch.object(agent, "_CONFIG_ROOT", self.root / "config"), patch.object(
            agent, "_SNAPSHOT_STORE", snapshot
        ), patch.object(agent, "CopilotHarness", QueueHarness), patch.object(
            agent.streams, "get_or_create", AsyncMock(return_value=stream)
        ), patch.object(
            agent.FoundryStateStore,
            "get_or_create",
            AsyncMock(return_value=state_store),
        ):
            task = asyncio.create_task(agent.copilot_agent._fn(context))
            submit = asyncio.create_task(
                agent.submit_native_input(
                    "session", "input-1", "follow up", "immediate"
                )
            )
            await asyncio.sleep(0)
            self.assertFalse(submit.done())
            config_dir = self.root / "config" / session_storage_key("session")
            workspace = config_dir / "session-state" / "session"
            workspace.mkdir(parents=True)
            sqlite3.connect(config_dir / "session-store.db").close()
            sqlite3.connect(workspace / "session.db").close()
            QueueHarness.start_gate.set()
            result = await asyncio.wait_for(submit, 2)
            self.assertEqual(result["status"], "delivered")
            self.assertEqual(result["invocation_id"], "invocation")
            self.assertEqual(result["task_id"], "copilot-session")
            harness = QueueHarness.instances[-1]
            self.assertLess(log.index("state:accepted"), log.index("send:follow up"))
            self.assertIn("snapshot", log[log.index("send:follow up"):])
            duplicate = await agent.submit_native_input(
                "session", "input-1", "follow up", "immediate"
            )
            self.assertTrue(duplicate["deduplicated"])
            self.assertEqual(duplicate["invocation_id"], "invocation")
            self.assertEqual(duplicate["task_id"], "copilot-session")
            with self.assertRaisesRegex(agent.InputRejectedError, "different prompt"):
                await agent.submit_native_input(
                    "session", "input-1", "different", "immediate"
                )
            with self.assertRaisesRegex(
                agent.InputRejectedError, "different prompt or mode"
            ):
                await agent.submit_native_input(
                    "session", "input-1", "follow up", "enqueue"
                )
            with self.assertRaisesRegex(agent.InputRejectedError, "exceed 512 KiB"):
                await agent.submit_native_input(
                    "session", "too-large", "x" * (513 * 1024), "enqueue"
                )
            with patch.object(agent, "_MAX_INPUT_JOURNAL_ENTRIES", 0), self.assertRaisesRegex(
                agent.InputRejectedError, "journal is full"
            ):
                await agent.submit_native_input(
                    "session", "over-capacity", "later", "enqueue"
                )
            self.assertFalse(task.done())
            await harness.queue.put(None)
            await asyncio.wait_for(task, 2)
            self.assertEqual(state_store.value["input_journal"], [])
            self.assertIsNone(
                await agent.submit_native_input(
                    "session", "after-close", "later", "enqueue"
                )
            )

    async def test_initial_input_is_reserved_before_ready_and_retries_deduplicate(self):
        log = []
        QueueHarness.start_gate = asyncio.Event()
        QueueHarness.log = log
        state_store = FakeStateStore({}, log)
        snapshot = snapshot_fake(
            restore=AsyncMock(return_value=False),
            save=AsyncMock(side_effect=lambda *args, **kwargs: log.append("snapshot")),
        )
        stream = FakeStream()
        context = self.context(
            native_input_id="initial-id",
            prompt="initial prompt",
            mode="immediate",
        )
        with patch.object(
            agent, "_CONFIG_ROOT", self.root / "config-initial-reservation"
        ), patch.object(agent, "_SNAPSHOT_STORE", snapshot), patch.object(
            agent, "CopilotHarness", QueueHarness
        ), patch.object(
            agent.streams, "get_or_create", AsyncMock(return_value=stream)
        ), patch.object(
            agent.FoundryStateStore,
            "get_or_create",
            AsyncMock(return_value=state_store),
        ), patch.object(
            agent, "_get_legacy_state_item", AsyncMock(return_value=None)
        ):
            task = asyncio.create_task(agent.copilot_agent._fn(context))
            while "input_journal" not in (state_store.value or {}):
                await asyncio.sleep(0)
            # A slot brought up by a running handler can't be claimed for a
            # second framework start that would cancel this turn.
            self.assertTrue(agent._HARNESS_SLOTS["session"].start_owned)
            self.assertIsNone(agent.claim_harness_start("session"))
            record = state_store.value["input_journal"][0]
            self.assertEqual(
                record,
                {
                    "input_id": "initial-id",
                    "prompt": "initial prompt",
                    "mode": "immediate",
                    "status": "accepted",
                    "invocation_id": "invocation",
                },
            )
            retry_before_ready = asyncio.create_task(
                agent.submit_native_input(
                    "session", "initial-id", "initial prompt", "immediate"
                )
            )
            await asyncio.sleep(0)
            self.assertFalse(retry_before_ready.done())
            QueueHarness.start_gate.set()
            before_receipt = await asyncio.wait_for(retry_before_ready, 2)
            self.assertEqual(
                before_receipt,
                {
                    "status": "delivered",
                    "input_id": "initial-id",
                    "invocation_id": "invocation",
                    "task_id": "copilot-session",
                    "deduplicated": True,
                },
            )
            harness = QueueHarness.instances[-1]
            self.assertEqual(harness.sent, [("initial prompt", "immediate")])
            snapshot.save.assert_not_awaited()
            self.assertNotIn("has_snapshot", state_store.value)
            after_receipt = await agent.submit_native_input(
                "session", "initial-id", "initial prompt", "immediate"
            )
            self.assertEqual(after_receipt, before_receipt)
            self.assertEqual(harness.sent, [("initial prompt", "immediate")])

            for prompt, mode in (
                ("different prompt", "immediate"),
                ("initial prompt", "enqueue"),
            ):
                with self.subTest(prompt=prompt, mode=mode), self.assertRaisesRegex(
                    ValueError, "different prompt or mode"
                ):
                    await agent.submit_native_input(
                        "session", "initial-id", prompt, mode
                    )
            self.assertEqual(
                state_store.value["input_journal"][0]["prompt"],
                "initial prompt",
            )
            self.assertEqual(
                state_store.value["input_journal"][0]["mode"],
                "immediate",
            )
            self.assertEqual(harness.sent, [("initial prompt", "immediate")])
            early_followup = await agent.submit_native_input(
                "session", "early-followup", "follow up", "enqueue"
            )
            self.assertEqual(early_followup["status"], "delivered")
            self.assertEqual(
                harness.sent,
                [
                    ("initial prompt", "immediate"),
                    ("follow up", "enqueue"),
                ],
            )
            snapshot.save.assert_not_awaited()
            self.assertNotIn("has_snapshot", state_store.value)

            config_dir = Path(harness.start.call_args.kwargs["config_directory"])
            workspace = config_dir / "session-state" / "session"
            workspace.mkdir(parents=True)
            sqlite3.connect(config_dir / "session-store.db").close()
            sqlite3.connect(workspace / "session.db").close()
            checkpoint_ack = asyncio.get_running_loop().create_future()
            await harness.queue.put(
                TodoCheckpointRequest("startup-ready", checkpoint_ack)
            )
            await asyncio.wait_for(checkpoint_ack, 2)
            self.assertTrue(state_store.value["has_snapshot"])
            self.assertEqual(snapshot.save.await_count, 1)
            await harness.queue.put(None)
            await task
            self.assertEqual(snapshot.save.await_count, 2)

    async def test_initial_delivery_uses_only_final_snapshot_after_late_db_creation(
        self,
    ):
        QueueHarness.start_gate = asyncio.Event()
        state_store = FakeStateStore({})
        snapshot = snapshot_fake(
            restore=AsyncMock(return_value=False),
            save=AsyncMock(),
        )
        stream = FakeStream()
        context = self.context(
            native_input_id="initial-id",
            prompt="initial prompt",
            mode="enqueue",
        )
        with patch.object(
            agent, "_CONFIG_ROOT", self.root / "config-final-only"
        ), patch.object(agent, "_SNAPSHOT_STORE", snapshot), patch.object(
            agent, "CopilotHarness", QueueHarness
        ), patch.object(
            agent.streams, "get_or_create", AsyncMock(return_value=stream)
        ), patch.object(
            agent.FoundryStateStore,
            "get_or_create",
            AsyncMock(return_value=state_store),
        ), patch.object(
            agent, "_get_legacy_state_item", AsyncMock(return_value=None)
        ):
            task = asyncio.create_task(agent.copilot_agent._fn(context))
            while "input_journal" not in (state_store.value or {}):
                await asyncio.sleep(0)
            retry = asyncio.create_task(
                agent.submit_native_input(
                    "session", "initial-id", "initial prompt", "enqueue"
                )
            )
            QueueHarness.start_gate.set()
            self.assertTrue((await asyncio.wait_for(retry, 2))["deduplicated"])
            harness = QueueHarness.instances[-1]
            snapshot.save.assert_not_awaited()
            self.assertNotIn("has_snapshot", state_store.value)

            config_dir = Path(harness.start.call_args.kwargs["config_directory"])
            workspace = config_dir / "session-state" / "session"
            workspace.mkdir(parents=True)
            sqlite3.connect(config_dir / "session-store.db").close()
            sqlite3.connect(workspace / "session.db").close()
            await harness.queue.put(None)
            await task
            snapshot.save.assert_awaited_once()
            self.assertEqual(snapshot.save.await_args.args, ("session", config_dir))
            self.assertIs(snapshot.save.await_args.kwargs["live"], True)
            self.assertTrue(state_store.value["has_snapshot"])

    async def test_final_checkpoint_preserves_committed_wal_with_a_writer_remaining(
        self,
    ):
        config = self.root / "config" / session_storage_key("session")
        workspace = config / "session-state" / "session"
        workspace.mkdir(parents=True)
        root_db = sqlite3.connect(config / "session-store.db")
        root_db.execute("CREATE TABLE sessions (id TEXT)")
        root_db.commit()
        root_db.close()
        writer = sqlite3.connect(workspace / "session.db")
        self.addCleanup(writer.close)
        writer.execute("PRAGMA journal_mode=WAL")
        writer.execute("CREATE TABLE proof (value TEXT)")
        writer.execute("INSERT INTO proof VALUES ('committed-in-wal')")
        writer.commit()
        self.assertTrue((workspace / "session.db-wal").exists())
        snapshots = SessionSnapshotStore(self.root / "final-snapshots")
        snapshots._use_state_store = False

        _, _, _, snapshot = await self.run_task(snapshot_side_effect=snapshots.save)
        self.assertEqual(snapshot.save.await_args.args, ("session", config))
        self.assertIs(snapshot.save.await_args.kwargs["live"], True)
        restored = self.root / "restored-final"
        self.assertTrue(await snapshots.restore("session", restored))
        restored_db = sqlite3.connect(
            restored / "session-state" / "session" / "session.db"
        )
        self.addCleanup(restored_db.close)
        self.assertEqual(
            restored_db.execute("SELECT value FROM proof").fetchall(),
            [("committed-in-wal",)],
        )

    async def test_crash_before_first_database_keeps_journal_without_snapshot_promise(
        self,
    ):
        QueueHarness.start_gate = asyncio.Event()
        state_store = FakeStateStore({})
        snapshot = snapshot_fake(
            restore=AsyncMock(return_value=False),
            save=AsyncMock(),
        )
        stream = FakeStream()
        context = self.context(
            native_input_id="initial-id",
            prompt="initial prompt",
            mode="enqueue",
        )
        with patch.object(
            agent, "_CONFIG_ROOT", self.root / "config-crash-before-db"
        ), patch.object(agent, "_SNAPSHOT_STORE", snapshot), patch.object(
            agent, "CopilotHarness", QueueHarness
        ), patch.object(
            agent.streams, "get_or_create", AsyncMock(return_value=stream)
        ), patch.object(
            agent.FoundryStateStore,
            "get_or_create",
            AsyncMock(return_value=state_store),
        ), patch.object(
            agent, "_get_legacy_state_item", AsyncMock(return_value=None)
        ):
            task = asyncio.create_task(agent.copilot_agent._fn(context))
            QueueHarness.start_gate.set()
            while not QueueHarness.instances:
                await asyncio.sleep(0)
            harness = QueueHarness.instances[-1]
            while (
                len(harness.sent) != 1
                or state_store.value["input_journal"][0]["status"] != "delivered"
            ):
                await asyncio.sleep(0)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
            snapshot.save.assert_not_awaited()
            self.assertNotIn("has_snapshot", state_store.value)
            self.assertEqual(
                state_store.value["input_journal"][0]["status"], "delivered"
            )

        recovery_state = copy.deepcopy(state_store.value)
        ImmediateHarness.instances.clear()
        await self.run_task(
            context=self.context(
                entry_mode="recovered",
                native_input_id="initial-id",
                prompt="initial prompt",
                mode="enqueue",
            ),
            state=recovery_state,
            restore=False,
        )
        recovered_harness = ImmediateHarness.instances[-1]
        self.assertFalse(recovered_harness.start.call_args.kwargs["recover"])
        self.assertEqual(
            recovered_harness.sent,
            [("initial prompt", "enqueue")],
        )

    async def test_promised_snapshot_missing_db_fails_delivery_without_new_receipt(
        self,
    ):
        config_root = self.root / "config-promised-strict"
        config_dir = config_root / session_storage_key("session")
        config_dir.mkdir(parents=True)
        (config_dir / "session-store.db").write_bytes(b"local-root-db")

        snapshot = SessionSnapshotStore(self.root / "strict-snapshots")
        snapshot._use_state_store = False
        previous_source = self.root / "previous-source"
        previous_source.mkdir()
        (previous_source / "session-store.db").write_bytes(b"previous")
        previous_blob = _pack_dir(previous_source)
        snapshot._path("session").write_bytes(previous_blob)

        record = {
            "input_id": "initial-id",
            "prompt": "initial prompt",
            "mode": "enqueue",
            "status": "accepted",
        }
        state_store = FakeStateStore(
            {
                "has_snapshot": True,
                "input_journal": [record],
            }
        )
        stream = FakeStream()
        with patch.object(agent, "_CONFIG_ROOT", config_root), patch.object(
            agent, "_SNAPSHOT_STORE", snapshot
        ), patch.object(agent, "CopilotHarness", ImmediateHarness), patch.object(
            agent.streams, "get_or_create", AsyncMock(return_value=stream)
        ), patch.object(
            agent.FoundryStateStore,
            "get_or_create",
            AsyncMock(return_value=state_store),
        ), patch.object(
            agent, "_get_legacy_state_item", AsyncMock(return_value=None)
        ):
            with self.assertRaisesRegex(
                FileNotFoundError, "required Copilot recovery database"
            ):
                await agent.copilot_agent._fn(
                    self.context(
                        native_input_id="initial-id",
                        prompt="initial prompt",
                        mode="enqueue",
                    )
                )

        self.assertEqual(snapshot._path("session").read_bytes(), previous_blob)
        persisted = state_store.value["input_journal"][0]
        self.assertEqual(persisted["status"], "accepted")
        self.assertNotIn("receipt", persisted)
        self.assertEqual(
            [frame["type"] for frame in stream.frames],
            ["turn_start", "turn_failed"],
        )

    async def test_idle_queued_during_acceptance_does_not_cover_native_input(self):
        harness = CopilotHarness()
        idle = SimpleNamespace(type=SessionEventType.SESSION_IDLE)

        class Session:
            abort = AsyncMock()

            async def send(self, prompt, *, mode=None):
                return f"message-{prompt}"

        harness.session = Session()
        harness.start = AsyncMock()
        stream = FakeStream()
        snapshot = snapshot_fake(
            restore=AsyncMock(return_value=False), save=AsyncMock()
        )

        class IdleInjectingStateStore(FakeStateStore):
            def __init__(self):
                super().__init__({})
                self.injected = False

            async def set_item(self, key, value, **kwargs):
                ref = await super().set_item(key, value, **kwargs)
                statuses = [
                    entry.get("status") for entry in value.get("input_journal", [])
                ]
                if statuses == ["accepted"] and not self.injected:
                    self.injected = True
                    harness._on_event(idle)
                return ref

        state_store = IdleInjectingStateStore()
        with patch.object(
            agent, "_CONFIG_ROOT", self.root / "config-idle"
        ), patch.object(agent, "_SNAPSHOT_STORE", snapshot), patch.object(
            agent, "CopilotHarness", return_value=harness
        ), patch.object(
            agent.streams, "get_or_create", AsyncMock(return_value=stream)
        ), patch.object(
            agent.FoundryStateStore,
            "get_or_create",
            AsyncMock(return_value=state_store),
        ):
            task = asyncio.create_task(agent.copilot_agent._fn(self.context()))

            async def started():
                while not harness.start.await_count:
                    await asyncio.sleep(0)

            await asyncio.wait_for(started(), 2)
            result = await agent.submit_native_input(
                "session", "input-idle", "follow up", "enqueue"
            )
            self.assertEqual(result["status"], "delivered")
            self.assertFalse(task.done())
            self.assertEqual(
                state_store.value["input_journal"][0]["status"], "delivered"
            )
            harness._on_event(idle)
            await asyncio.wait_for(task, 2)
            self.assertEqual(state_store.value["input_journal"], [])

    async def test_during_close_routes_away_from_the_old_harness(self):
        class ClosingHarness(QueueHarness):
            close_started = None
            close_gate = None

            async def _close(self):
                type(self).close_started.set()
                await type(self).close_gate.wait()
                self.stop_accepting_controls()

        ClosingHarness.close_started = asyncio.Event()
        ClosingHarness.close_gate = asyncio.Event()
        stream = FakeStream()
        state_store = FakeStateStore({})
        snapshot = snapshot_fake(
            restore=AsyncMock(return_value=False), save=AsyncMock()
        )
        with patch.object(agent, "_CONFIG_ROOT", self.root / "config"), patch.object(
            agent, "_SNAPSHOT_STORE", snapshot
        ), patch.object(agent, "CopilotHarness", ClosingHarness), patch.object(
            agent.streams, "get_or_create", AsyncMock(return_value=stream)
        ), patch.object(
            agent.FoundryStateStore,
            "get_or_create",
            AsyncMock(return_value=state_store),
        ):
            task = asyncio.create_task(agent.copilot_agent._fn(self.context()))
            while not ClosingHarness.instances:
                await asyncio.sleep(0)
            harness = ClosingHarness.instances[-1]
            while not harness.start.await_count:
                await asyncio.sleep(0)
            await harness.queue.put(None)
            await ClosingHarness.close_started.wait()
            self.assertIsNone(
                await agent.submit_native_input(
                    "session", "during-close", "later", "enqueue"
                )
            )
            ClosingHarness.close_gate.set()
            await task

    async def test_normal_completion_leaves_no_stop_watcher_tasks(self):
        await self.run_task()
        await asyncio.sleep(0)
        pending = [
            task
            for task in asyncio.all_tasks()
            if task is not asyncio.current_task()
            and not task.done()
            and "watch_stop" in repr(task.get_coro())
        ]
        self.assertEqual(pending, [])

    async def test_early_startup_failure_terminates_the_invocation_stream(self):
        stream = FakeStream()
        context = self.context(
            native_input_id="oversized",
            mode="enqueue",
            prompt="x" * (600 * 1024),
        )
        with self.assertRaisesRegex(ValueError, "512 KiB"):
            await self.run_task(
                context=context,
                harness=QueueHarness,
                invocation_store=self.invocation_store,
                stream=stream,
            )
        self.assertEqual(
            self.invocation_store.records["invocation"]["status"], "failed"
        )
        self.assertEqual(stream.frames[-1]["type"], "turn_failed")
        stream.close.assert_awaited()

    async def test_failed_abort_fails_the_turn_instead_of_hanging(self):
        class FailingAbortHarness(QueueHarness):
            async def _abort(self):
                raise RuntimeError("abort failed")

        with self.assertRaisesRegex(RuntimeError, "abort failed"):
            await asyncio.wait_for(
                self.run_task(
                    context=self.context(cancel=True, cancel_requested=True),
                    harness=FailingAbortHarness,
                    invocation_store=self.invocation_store,
                ),
                2,
            )
        self.assertEqual(
            self.invocation_store.records["invocation"]["status"], "failed"
        )
        await asyncio.sleep(0)
        pending = [
            task
            for task in asyncio.all_tasks()
            if task is not asyncio.current_task() and not task.done()
        ]
        self.assertEqual(pending, [])

    async def test_sequential_turns_keep_independent_invocation_status(self):
        statuses = FakeInvocationStore()
        await self.run_task(
            context=self.context(invocation_id="old-invocation"),
            invocation_store=statuses,
        )
        self.assertEqual(statuses.records["old-invocation"]["status"], "completed")

        QueueHarness.instances.clear()
        new_turn = asyncio.create_task(
            self.run_task(
                context=self.context(invocation_id="new-invocation"),
                harness=QueueHarness,
                invocation_store=statuses,
            )
        )
        while not QueueHarness.instances:
            await asyncio.sleep(0)
        harness = QueueHarness.instances[-1]
        while not harness.start.await_count:
            await asyncio.sleep(0)

        self.assertEqual(statuses.records["old-invocation"]["status"], "completed")
        self.assertEqual(statuses.records["new-invocation"]["status"], "running")
        await harness.queue.put(None)
        await asyncio.wait_for(new_turn, 2)
        self.assertEqual(statuses.records["old-invocation"]["status"], "completed")
        self.assertEqual(statuses.records["new-invocation"]["status"], "completed")

    async def test_second_question_during_first_snapshot_keeps_both_ids(self):
        state = {
            "pending_elicitation": {
                "elicitation_id": "question-1",
                "message": "First?",
                "schema": {},
                "decision": None,
            }
        }
        stream = FakeStream()
        state_store = FakeStateStore(state)
        question_2_ack = asyncio.get_running_loop().create_future()
        injected = False

        async def save(_session_id, _config_dir, *, live=False, **_kwargs):
            nonlocal injected
            if live and not injected:
                injected = True
                await QueueHarness.instances[-1].queue.put(
                    ElicitationRequest(
                        "question-2",
                        "Second?",
                        {},
                        question_2_ack,
                    )
                )

        snapshot = snapshot_fake(
            restore=AsyncMock(return_value=False),
            save=AsyncMock(side_effect=save),
        )
        with patch.object(
            agent, "_CONFIG_ROOT", self.root / "config-two-questions"
        ), patch.object(agent, "_SNAPSHOT_STORE", snapshot), patch.object(
            agent, "CopilotHarness", QueueHarness
        ), patch.object(
            agent.streams, "get_or_create", AsyncMock(return_value=stream)
        ), patch.object(
            agent.FoundryStateStore,
            "get_or_create",
            AsyncMock(return_value=state_store),
        ):
            task = asyncio.create_task(agent.copilot_agent._fn(self.context()))
            while not QueueHarness.instances:
                await asyncio.sleep(0)
            harness = QueueHarness.instances[-1]
            while not harness.start.await_count:
                await asyncio.sleep(0)
            result = await agent.submit_elicitation_decision(
                "session", "question-1", "accept", {}
            )
            self.assertEqual(result["status"], "delivered_as_message")
            await asyncio.wait_for(question_2_ack, 2)
            sent_count = len(harness.sent)
            self.assertEqual(
                await agent.submit_elicitation_decision(
                    "session", "question-1", "accept", {}
                ),
                result,
            )
            self.assertEqual(len(harness.sent), sent_count)
            markers = state_store.value["elicitations"]
            self.assertEqual(markers["question-1"]["delivery"], "submitted")
            self.assertIsNone(markers["question-2"]["decision"])
            self.assertEqual(
                state_store.value["pending_elicitation"]["elicitation_id"],
                "question-2",
            )
            await harness.queue.put(None)
            await asyncio.wait_for(task, 2)
            markers = state_store.value["elicitations"]
            self.assertNotIn("question-1", markers)
            self.assertIn("question-2", markers)

    async def test_todo_checkpoint_does_not_confirm_blocked_hitl_response(self):
        state = {
            "pending_elicitation": {
                "elicitation_id": "question-1",
                "message": "Continue?",
                "schema": {},
                "decision": None,
            }
        }
        stream = FakeStream()
        state_store = FakeStateStore(state)
        checkpoint_ack = asyncio.get_running_loop().create_future()
        injected = False

        async def save(_session_id, _config_dir, *, live=False, **_kwargs):
            nonlocal injected
            if live and not injected:
                injected = True
                await QueueHarness.instances[-1].queue.put(
                    TodoCheckpointRequest("parallel-tool", checkpoint_ack)
                )

        snapshot = snapshot_fake(
            restore=AsyncMock(return_value=False),
            save=AsyncMock(side_effect=save),
        )
        with patch.object(
            agent, "_CONFIG_ROOT", self.root / "config-hitl-checkpoint"
        ), patch.object(agent, "_SNAPSHOT_STORE", snapshot), patch.object(
            agent, "CopilotHarness", QueueHarness
        ), patch.object(
            agent.streams, "get_or_create", AsyncMock(return_value=stream)
        ), patch.object(
            agent.FoundryStateStore,
            "get_or_create",
            AsyncMock(return_value=state_store),
        ):
            task = asyncio.create_task(agent.copilot_agent._fn(self.context()))
            while not QueueHarness.instances:
                await asyncio.sleep(0)
            harness = QueueHarness.instances[-1]
            while not harness.start.await_count:
                await asyncio.sleep(0)
            result = await agent.submit_elicitation_decision(
                "session", "question-1", "accept", {}
            )
            self.assertEqual(result["status"], "delivered_as_message")
            await asyncio.wait_for(checkpoint_ack, 2)
            self.assertEqual(
                state_store.value["elicitations"]["question-1"]["delivery"],
                "submitted",
            )
            await harness.queue.put(None)
            await asyncio.wait_for(task, 2)
            self.assertNotIn("question-1", state_store.value["elicitations"])

    async def test_recovery_replays_uncovered_accepted_inputs(self):
        state = {
            "input_journal": [
                {
                    "input_id": "accepted",
                    "prompt": "accepted prompt",
                    "mode": "enqueue",
                    "status": "delivered",
                }
            ]
        }

        async def restore(_session_id, config_dir):
            workspace = config_dir / "session-state" / "session"
            workspace.mkdir(parents=True)
            (config_dir / "session-store.db").write_bytes(b"db")
            (workspace / "session.db").write_bytes(b"db")
            return True

        _, _, _, snapshot = await self.run_task(
            context=self.context(
                entry_mode="recovered",
                native_input_id="accepted",
                mode="enqueue",
                prompt="accepted prompt",
            ),
            state=state,
            restore_side_effect=restore,
        )
        harness = ImmediateHarness.instances[-1]
        self.assertEqual(harness.sent, [("accepted prompt", "enqueue")])
        self.assertEqual(snapshot.save.await_count, 2)

    async def test_recovery_replays_initial_record_only_once_for_each_status(self):
        for status in ("accepted", "delivered"):
            with self.subTest(status=status):
                agent._HARNESS_SLOTS.clear()
                ImmediateHarness.instances.clear()
                record = {
                    "input_id": "initial-id",
                    "prompt": "initial prompt",
                    "mode": "enqueue",
                    "status": status,
                }
                if status == "delivered":
                    record["receipt"] = {
                        "status": "delivered",
                        "input_id": "initial-id",
                    }
                state = {"input_journal": [record]}

                async def restore(_session_id, config_dir):
                    workspace = config_dir / "session-state" / "session"
                    workspace.mkdir(parents=True)
                    (config_dir / "session-store.db").write_bytes(b"db")
                    (workspace / "session.db").write_bytes(b"db")
                    return True

                _, _, _, snapshot = await self.run_task(
                    context=self.context(
                        entry_mode="recovered",
                        native_input_id="initial-id",
                        prompt="initial prompt",
                        mode="enqueue",
                    ),
                    state=state,
                    restore_side_effect=restore,
                )
                self.assertEqual(
                    ImmediateHarness.instances[-1].sent,
                    [("initial prompt", "enqueue")],
                )
                self.assertEqual(snapshot.save.await_count, 2)

    async def test_existing_accepted_input_rejects_prompt_and_mode_conflicts(self):
        state = {
            "input_journal": [
                {
                    "input_id": "accepted",
                    "prompt": "original",
                    "mode": "enqueue",
                    "status": "accepted",
                }
            ]
        }
        for prompt, mode in (("different", "enqueue"), ("original", "immediate")):
            with self.subTest(prompt=prompt, mode=mode):
                agent._HARNESS_SLOTS.clear()
                ImmediateHarness.instances.clear()
                with self.assertRaisesRegex(ValueError, "different prompt or mode"):
                    await self.run_task(
                        context=self.context(
                            native_input_id="accepted",
                            prompt=prompt,
                            mode=mode,
                        ),
                        state=state,
                    )
                self.assertEqual(ImmediateHarness.instances[-1].sent, [])

    async def test_recovered_hitl_decisions_remain_until_idle_and_keep_empty_accept(
        self,
    ):
        for action, content in (
            ("accept", {}),
            ("decline", None),
            ("cancel", None),
        ):
            with self.subTest(action=action):
                agent._HARNESS_SLOTS.clear()
                QueueHarness.instances.clear()
                state = {
                    "pending_elicitation": {
                        "elicitation_id": "elicitation-1",
                        "message": "Continue?",
                        "schema": {},
                        "decision": None,
                    }
                }
                stream = FakeStream()
                state_store = FakeStateStore(state)
                snapshot = snapshot_fake(
                    restore=AsyncMock(return_value=False), save=AsyncMock()
                )
                with patch.object(
                    agent, "_CONFIG_ROOT", self.root / f"config-{action}"
                ), patch.object(agent, "_SNAPSHOT_STORE", snapshot), patch.object(
                    agent, "CopilotHarness", QueueHarness
                ), patch.object(
                    agent.streams, "get_or_create", AsyncMock(return_value=stream)
                ), patch.object(
                    agent.FoundryStateStore,
                    "get_or_create",
                    AsyncMock(return_value=state_store),
                ):
                    task = asyncio.create_task(
                        agent.copilot_agent._fn(
                            self.context(invocation_id=f"invocation-{action}")
                        )
                    )
                    while not QueueHarness.instances:
                        await asyncio.sleep(0)
                    harness = QueueHarness.instances[-1]
                    while not harness.start.await_count:
                        await asyncio.sleep(0)
                    with self.assertRaisesRegex(ValueError, "does not match"):
                        await agent.submit_elicitation_decision(
                            "session", "stale", action, content
                        )
                    result = await agent.submit_elicitation_decision(
                        "session", "elicitation-1", action, content
                    )
                    self.assertIn(
                        result["status"], {"answered", "delivered_as_message"}
                    )
                    payload = json.loads(harness.sent[-1][0].split("] ", 1)[1])
                    self.assertEqual(payload["action"], action)
                    if action == "accept":
                        self.assertEqual(payload["content"], {})
                    sent_count = len(harness.sent)
                    duplicate = await agent.submit_elicitation_decision(
                        "session", "elicitation-1", action, content
                    )
                    self.assertEqual(duplicate, result)
                    self.assertEqual(len(harness.sent), sent_count)
                    conflicting_action = "decline" if action == "accept" else "accept"
                    with self.assertRaisesRegex(
                        ValueError, "different action or content"
                    ):
                        await agent.submit_elicitation_decision(
                            "session",
                            "elicitation-1",
                            conflicting_action,
                            {} if conflicting_action == "accept" else None,
                        )
                    self.assertEqual(len(harness.sent), sent_count)
                    self.assertEqual(
                        state_store.value["pending_elicitation"]["delivery"],
                        "submitted",
                    )
                    await harness.queue.put(None)
                    await task
                    self.assertIsNone(state_store.value["pending_elicitation"])

    async def test_recovered_submitted_decision_retry_is_deduplicated(self):
        receipt = {
            "status": "delivered_as_message",
            "elicitation_id": "elicitation-1",
        }
        state = {
            "pending_elicitation": {
                "elicitation_id": "elicitation-1",
                "message": "Continue?",
                "schema": {},
                "decision": {"action": "accept", "content": {}},
                "delivery": "submitted",
                "receipt": receipt,
            }
        }
        stream = FakeStream()
        state_store = FakeStateStore(state)
        snapshot = snapshot_fake(
            restore=AsyncMock(return_value=False), save=AsyncMock()
        )
        with patch.object(
            agent, "_CONFIG_ROOT", self.root / "config-recovered-submitted"
        ), patch.object(agent, "_SNAPSHOT_STORE", snapshot), patch.object(
            agent, "CopilotHarness", QueueHarness
        ), patch.object(
            agent.streams, "get_or_create", AsyncMock(return_value=stream)
        ), patch.object(
            agent.FoundryStateStore,
            "get_or_create",
            AsyncMock(return_value=state_store),
        ):
            task = asyncio.create_task(
                agent.copilot_agent._fn(self.context(entry_mode="recovered"))
            )
            while not QueueHarness.instances:
                await asyncio.sleep(0)
            harness = QueueHarness.instances[-1]
            while not harness.start.await_count:
                await asyncio.sleep(0)
            while len(harness.sent) < 2:
                await asyncio.sleep(0)
            sent_count = len(harness.sent)
            duplicate = await agent.submit_elicitation_decision(
                "session", "elicitation-1", "accept", {}
            )
            self.assertEqual(duplicate, receipt)
            self.assertEqual(len(harness.sent), sent_count)
            with self.assertRaisesRegex(ValueError, "different action or content"):
                await agent.submit_elicitation_decision(
                    "session", "elicitation-1", "decline", None
                )
            self.assertEqual(len(harness.sent), sent_count)
            await harness.queue.put(None)
            await task

    async def test_decision_dedupe_preserves_json_types_and_dict_key_order(self):
        markers = {
            question: {
                "elicitation_id": question,
                "message": question,
                "schema": {},
                "decision": None,
            }
            for question in ("bool-first", "int-first", "nested", "key-order")
        }
        state = {
            "elicitations": markers,
            "pending_elicitation": markers["key-order"],
        }
        stream = FakeStream()
        state_store = FakeStateStore(state)
        snapshot = snapshot_fake(
            restore=AsyncMock(return_value=False), save=AsyncMock()
        )
        with patch.object(
            agent, "_CONFIG_ROOT", self.root / "config-json-types"
        ), patch.object(agent, "_SNAPSHOT_STORE", snapshot), patch.object(
            agent, "CopilotHarness", QueueHarness
        ), patch.object(
            agent.streams, "get_or_create", AsyncMock(return_value=stream)
        ), patch.object(
            agent.FoundryStateStore,
            "get_or_create",
            AsyncMock(return_value=state_store),
        ):
            task = asyncio.create_task(agent.copilot_agent._fn(self.context()))
            while not QueueHarness.instances:
                await asyncio.sleep(0)
            harness = QueueHarness.instances[-1]
            while not harness.start.await_count:
                await asyncio.sleep(0)

            cases = (
                ("bool-first", {"value": True}, {"value": 1}),
                ("int-first", {"value": 1}, {"value": True}),
                (
                    "nested",
                    {"items": [{"value": True}]},
                    {"items": [{"value": 1}]},
                ),
            )
            for question, accepted, conflicting in cases:
                receipt = await agent.submit_elicitation_decision(
                    "session", question, "accept", accepted
                )
                sent_count = len(harness.sent)
                self.assertEqual(
                    await agent.submit_elicitation_decision(
                        "session", question, "accept", accepted
                    ),
                    receipt,
                )
                self.assertEqual(len(harness.sent), sent_count)
                with self.assertRaisesRegex(ValueError, "different action or content"):
                    await agent.submit_elicitation_decision(
                        "session", question, "accept", conflicting
                    )
                self.assertEqual(len(harness.sent), sent_count)

            receipt = await agent.submit_elicitation_decision(
                "session",
                "key-order",
                "accept",
                {"first": 1, "second": "two"},
            )
            sent_count = len(harness.sent)
            self.assertEqual(
                await agent.submit_elicitation_decision(
                    "session",
                    "key-order",
                    "accept",
                    {"second": "two", "first": 1},
                ),
                receipt,
            )
            self.assertEqual(len(harness.sent), sent_count)
            self.assertEqual(set(state_store.value["elicitations"]), set(markers))
            await harness.queue.put(None)
            await task

    def test_crash_hook_is_disabled_for_recovered_entry(self):
        with patch.object(agent, "_SIMULATE_CRASH_AFTER_EVENTS", 1), patch.object(
            agent.os, "_exit"
        ) as exit_mock:
            agent._maybe_crash(5, enabled=False)
            exit_mock.assert_not_called()
            agent._maybe_crash(1, enabled=True)
            exit_mock.assert_called_once_with(1)


class StartupEnvironmentTests(unittest.TestCase):
    def test_dotenv_is_loaded_before_environment_dependent_local_modules(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / ".env").write_text(
                "FOUNDRY_PROJECT_ENDPOINT=https://example.test\n"
                "SIMULATE_CRASH_AFTER_EVENTS=7\n",
                encoding="utf-8",
            )
            script = (
                "import sys;"
                f"sys.path.insert(0, {str(SRC)!r});"
                "import main,agent;"
                "print(agent._SNAPSHOT_STORE._use_state_store,"
                "agent._SIMULATE_CRASH_AFTER_EVENTS)"
            )
            env = os.environ.copy()
            env.pop("FOUNDRY_PROJECT_ENDPOINT", None)
            env.pop("SIMULATE_CRASH_AFTER_EVENTS", None)
            env["AGENTSERVER_STATE_ROOT"] = str(root / "state")
            result = subprocess.run(
                [sys.executable, "-c", script],
                cwd=root,
                env=env,
                capture_output=True,
                text=True,
                check=True,
                timeout=30,
            )
        self.assertIn("True 7", result.stdout)


class HttpValidationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        agent._HARNESS_SLOTS.clear()
        self.addCleanup(agent._HARNESS_SLOTS.clear)
        self.invocation_store = FakeInvocationStore()
        store_patch = patch.object(agent, "_INVOCATION_STORE", self.invocation_store)
        store_patch.start()
        self.addCleanup(store_patch.stop)

    async def test_reused_invocation_id_is_rejected_before_routing(self):
        await self.invocation_store.put(
            "invocation",
            task_id="copilot-session",
            framework_input_id="earlier-input",
            status="completed",
            task_status="suspended",
        )
        with patch.object(
            main, "submit_native_input", AsyncMock()
        ) as submit, patch.object(main.copilot_agent, "start", AsyncMock()) as start:
            response = await main.handle_invoke(self.request({"input": "hello"}))
        self.assertEqual(response.status_code, 409)
        self.assertEqual(
            json.loads(response.body)["error"], "invocation_id_conflict"
        )
        submit.assert_not_awaited()
        start.assert_not_awaited()

    async def test_concurrent_requests_cannot_share_an_invocation_id(self):
        # Two sessions, same invocation id, neither has a status record yet.
        submit_entered = asyncio.Event()
        submit_release = asyncio.Event()

        async def submit(*_args):
            submit_entered.set()
            await submit_release.wait()
            return None

        with patch.object(main, "submit_native_input", side_effect=submit), patch.object(
            main.streams, "get_or_create", AsyncMock(return_value=SimpleNamespace())
        ) as get_or_create, patch.object(main.copilot_agent, "start", AsyncMock()) as start:
            first = asyncio.create_task(
                main.handle_invoke(
                    self.request({"input": "a"}, session_id="session-a", invocation_id="shared")
                )
            )
            await asyncio.wait_for(submit_entered.wait(), 2)
            second = await asyncio.wait_for(
                main.handle_invoke(
                    self.request(
                        {"input": "b"}, session_id="session-b", invocation_id="shared"
                    )
                ),
                2,
            )
            submit_release.set()
            first_response = await asyncio.wait_for(first, 2)

        self.assertEqual(second.status_code, 409)
        self.assertEqual(json.loads(second.body)["error"], "invocation_id_conflict")
        self.assertEqual(first_response.status_code, 202)
        start.assert_awaited_once()
        get_or_create.assert_awaited_once_with("shared")
        self.assertEqual(self.invocation_store.claims["shared"]["session_id"], "session-a")

    async def test_invocation_claim_is_kept_only_after_delivery_or_start(self):
        async def outcome(submit=None, start=None, stream=None):
            self.invocation_store.claims.clear()
            agent._HARNESS_SLOTS.clear()
            with patch.object(
                main, "submit_native_input", submit or AsyncMock(return_value=None)
            ), patch.object(
                main.streams,
                "get_or_create",
                stream or AsyncMock(return_value=SimpleNamespace()),
            ), patch.object(main.copilot_agent, "start", start or AsyncMock()):
                try:
                    response = await main.handle_invoke(self.request({"input": "x"}))
                except Exception as exc:  # pylint: disable=broad-except
                    response = exc
            return response, "invocation" in self.invocation_store.claims

        busy = AsyncMock(side_effect=agent.HarnessStartingError("starting"))
        rejected = AsyncMock(side_effect=agent.InputRejectedError("journal is full"))
        delivered = AsyncMock(return_value={"status": "delivered", "input_id": "x"})
        # A failure after harness.send (e.g. the post-send snapshot) is not a
        # rejection, even though SnapshotTooLargeError is also a ValueError.
        sent_then_failed = AsyncMock(side_effect=SnapshotTooLargeError("too large"))
        stream_failed = AsyncMock(side_effect=OSError("stream failed"))
        start_failed = AsyncMock(side_effect=RuntimeError("start failed"))

        # Nothing was delivered or started: a retry may reuse the id.
        for name, kwargs, status in (
            ("busy", {"submit": busy}, 503),
            ("rejected", {"submit": rejected}, 409),
            ("stream failure", {"stream": stream_failed}, OSError),
        ):
            with self.subTest(name):
                response, claimed = await outcome(**kwargs)
                if isinstance(status, int):
                    self.assertEqual(response.status_code, status)
                else:
                    self.assertIsInstance(response, status)
                self.assertFalse(claimed)

        # Delivered, started, or an outcome that is unknown: keep it.
        for name, kwargs, status in (
            ("delivered", {"submit": delivered}, 202),
            ("started", {}, 202),
            ("start failed", {"start": start_failed}, RuntimeError),
            ("failed after send", {"submit": sent_then_failed}, SnapshotTooLargeError),
        ):
            with self.subTest(name):
                response, claimed = await outcome(**kwargs)
                if isinstance(status, int):
                    self.assertEqual(response.status_code, status)
                else:
                    self.assertIsInstance(response, status)
                self.assertTrue(claimed)

    async def test_disconnect_while_consumer_delivers_keeps_invocation_claimed(self):
        consumer_claimed = asyncio.Event()
        never_acknowledged = asyncio.get_running_loop().create_future()

        async def submit(*_args):
            # The task consumer owns the input and may still deliver it.
            consumer_claimed.set()
            return await never_acknowledged

        with patch.object(main, "submit_native_input", side_effect=submit) as submitted, patch.object(
            main.copilot_agent, "start", AsyncMock()
        ) as start:
            request = asyncio.create_task(
                main.handle_invoke(self.request({"input": "follow up"}))
            )
            await asyncio.wait_for(consumer_claimed.wait(), 2)
            request.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await request
            self.assertIn("invocation", self.invocation_store.claims)

            # Retrying the same id (no explicit input_id) cannot deliver twice.
            retry = await asyncio.wait_for(
                main.handle_invoke(self.request({"input": "follow up"})), 2
            )
        never_acknowledged.cancel()
        self.assertEqual(retry.status_code, 409)
        self.assertEqual(json.loads(retry.body)["error"], "invocation_id_conflict")
        self.assertEqual(submitted.await_count, 1)
        start.assert_not_awaited()

    async def test_local_invocation_claims_are_atomic_and_releasable(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(
            os.environ, {"FOUNDRY_PROJECT_ENDPOINT": ""}
        ):
            store = InvocationStatusStore(Path(tmp))
            results = await asyncio.gather(
                *(
                    store.claim("shared", {"session_id": f"s{index}"})
                    for index in range(8)
                ),
                return_exceptions=True,
            )
            self.assertEqual(
                sum(result is None for result in results), 1, results
            )
            self.assertTrue(
                all(
                    isinstance(result, InvocationIdConflictError)
                    for result in results
                    if result is not None
                )
            )
            await store.release_claim("shared")
            await store.claim("shared", {"session_id": "retry"})
            await store.release_claim("missing")

    async def test_conditional_status_write_never_overwrites_a_changed_record(self):
        fields = {
            "task_id": "t",
            "framework_input_id": "f",
            "status": "interrupted",
            "task_status": "in_progress",
        }
        with tempfile.TemporaryDirectory() as tmp, patch.dict(
            os.environ, {"FOUNDRY_PROJECT_ENDPOINT": ""}
        ):
            store = InvocationStatusStore(Path(tmp))
            self.assertFalse(await store.put_if_status("missing", "running", **fields))
            await store.put(
                "inv", task_id="t", framework_input_id="f",
                status="completed", task_status="suspended",
            )
            self.assertFalse(await store.put_if_status("inv", "running", **fields))
            self.assertEqual((await store.get("inv"))["status"], "completed")
            await store.put(
                "inv", task_id="t", framework_input_id="f",
                status="running", task_status="in_progress",
            )
            self.assertTrue(await store.put_if_status("inv", "running", **fields))
            self.assertEqual((await store.get("inv"))["status"], "interrupted")

            # Hosted storage: the write is conditioned on the item's ETag, so
            # a writer that lands between the read and the write wins.
            from azure.ai.agentserver.core.storage import (
                FoundryStoragePreconditionError,
            )

            hosted = SimpleNamespace(
                get_item=AsyncMock(
                    return_value=SimpleNamespace(
                        value={"status": "running"}, etag="etag-1"
                    )
                ),
                set_item=AsyncMock(
                    side_effect=FoundryStoragePreconditionError("changed")
                ),
            )
            store._use_state_store = True
            store._store = hosted
            self.assertFalse(await store.put_if_status("inv", "running", **fields))
            self.assertEqual(hosted.set_item.await_args.kwargs["if_match"], "etag-1")
            hosted.set_item.side_effect = None
            self.assertTrue(await store.put_if_status("inv", "running", **fields))

    @staticmethod
    def request(
        body=None,
        *,
        session_id="session",
        invocation_id="invocation",
        method="POST",
        accept=None,
    ):
        sent = False

        async def receive():
            nonlocal sent
            if sent:
                return {"type": "http.disconnect"}
            sent = True
            return {
                "type": "http.request",
                "body": json.dumps(body).encode(),
                "more_body": False,
            }

        request = main.Request(
            {
                "type": "http",
                "method": method,
                "path": "/invocations",
                "query_string": b"",
                "headers": ([(b"accept", accept.encode("ascii"))] if accept else []),
            },
            receive,
        )
        request.state.session_id = session_id
        request.state.invocation_id = invocation_id
        request.state.call_id = "call"
        return request

    async def test_invalid_http_session_id_returns_standard_400(self):
        response = await main.handle_invoke(
            self.request({"input": "hello"}, session_id="../escape")
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(json.loads(response.body)["error"], "invalid_request")

    async def test_invalid_prompts_are_rejected_before_submission(self):
        with patch.object(
            main, "submit_native_input", AsyncMock()
        ) as submit, patch.object(main.copilot_agent, "start", AsyncMock()) as start:
            for body in (None, 0, False, [], {}, "  ", {"input": []}, {"input": " "}):
                with self.subTest(body=body):
                    response = await main.handle_invoke(self.request(body))
                    self.assertEqual(response.status_code, 400)
            submit.assert_not_awaited()
            start.assert_not_awaited()

    async def test_accepts_json_string_and_input_object(self):
        for index, (body, mode) in enumerate(
            (
                ("  hello  ", "enqueue"),
                ({"input": "  hello  ", "mode": "immediate"}, "immediate"),
            )
        ):
            with self.subTest(body=body), patch.object(
                main,
                "submit_native_input",
                AsyncMock(return_value={"status": "delivered"}),
            ) as submit:
                response = await main.handle_invoke(
                    self.request(body, invocation_id=f"invocation-{index}")
                )
                self.assertEqual(response.status_code, 202)
                self.assertEqual(submit.call_args.args[2:], ("hello", mode))

    async def test_explicit_invalid_input_ids_are_rejected_not_regenerated(self):
        with patch.object(main.copilot_agent, "start", AsyncMock()) as start:
            for value in ("", None, 0, False):
                with self.subTest(value=value):
                    response = await main.handle_invoke(
                        self.request(
                            {"input": "hello", "input_id": value},
                            session_id="session",
                        )
                    )
                    self.assertEqual(response.status_code, 400)
            start.assert_not_awaited()

    async def test_starting_harness_returns_busy_without_new_framework_input(self):
        slot = agent.reserve_harness("session")
        self.addCleanup(agent._HARNESS_SLOTS.pop, "session", None)
        with patch.object(agent, "_READY_TIMEOUT_SECONDS", 0.01), patch.object(
            main.streams, "get_or_create", AsyncMock(return_value=SimpleNamespace())
        ), patch.object(
            main.copilot_agent, "start", AsyncMock()
        ) as start:
            invoke = await main.handle_invoke(
                self.request({"input": "hello", "input_id": "retry-1"})
            )
            elicit = await main.handle_elicit(
                self.request(
                    {
                        "session_id": "session",
                        "elicitation_id": "question-1",
                        "action": "accept",
                    }
                )
            )
        self.assertFalse(slot.ready.done())
        for response in (invoke, elicit):
            self.assertEqual(response.status_code, 503)
            self.assertEqual(json.loads(response.body)["error"], "busy")
            self.assertIn("retry-after", response.headers)
        start.assert_not_awaited()

    async def test_absent_input_id_is_generated_once(self):
        generated = uuid.UUID("00000000-0000-0000-0000-000000000123")
        stream = SimpleNamespace()
        with patch.object(main.uuid, "uuid4", return_value=generated), patch.object(
            main, "submit_native_input", AsyncMock(return_value=None)
        ), patch.object(
            main.streams, "get_or_create", AsyncMock(return_value=stream)
        ), patch.object(
            main.copilot_agent, "start", AsyncMock()
        ) as start, patch.object(
            main, "claim_harness_start"
        ):
            response = await main.handle_invoke(
                self.request({"input": "hello"}, session_id="session")
            )
        self.assertEqual(response.status_code, 202)
        self.assertEqual(
            start.call_args.kwargs["input"]["input_id"],
            str(generated),
        )

    async def test_invocations_routes_elicitation_to_the_same_session(self):
        body = {
            "session_id": "session",
            "elicitation_id": "question",
            "action": "accept",
            "content": {"approved": True},
        }
        with patch.object(
            main, "submit_elicitation_decision", AsyncMock(return_value={"status": "ok"})
        ) as submit, patch.object(main.copilot_agent, "start", AsyncMock()) as start:
            forbidden = await main.handle_invoke(self.request(body, session_id="other"))
            self.assertEqual(forbidden.status_code, 403)
            submit.assert_not_awaited()
            response = await main.handle_invoke(self.request(body))
        self.assertEqual(response.status_code, 200)
        submit.assert_awaited_once_with("session", "question", "accept", {"approved": True})
        start.assert_not_awaited()

    async def test_elicitation_rejects_non_string_session_ids_without_routing(self):
        with patch.object(main, "submit_elicitation_decision", AsyncMock()) as submit:
            for value in (None, 123, False, ["session"], {"session": "id"}):
                with self.subTest(value=value):
                    response = await main.handle_elicit(
                        self.request(
                            {
                                "session_id": value,
                                "elicitation_id": "question",
                                "action": "accept",
                            }
                        )
                    )
                    self.assertEqual(response.status_code, 400)
            submit.assert_not_awaited()

    async def test_elicitation_preserves_literal_valid_string_session_ids(self):
        for session_id in ("session", "None", "123"):
            with self.subTest(session_id=session_id), patch.object(
                main,
                "submit_elicitation_decision",
                AsyncMock(return_value={"status": "answered"}),
            ) as submit:
                response = await main.handle_elicit(
                    self.request(
                        {
                            "session_id": session_id,
                            "elicitation_id": "question",
                            "action": "accept",
                        },
                        session_id=session_id,
                    )
                )
                self.assertEqual(response.status_code, 200)
                self.assertEqual(submit.await_args.args[0], session_id)

    async def test_elicitation_rejects_other_or_invalid_caller_sessions(self):
        with patch.object(main, "submit_elicitation_decision", AsyncMock()) as submit:
            for action in ("accept", "decline", "cancel"):
                with self.subTest(action=action):
                    response = await main.handle_elicit(
                        self.request(
                            {
                                "session_id": "other-session",
                                "elicitation_id": "question",
                                "action": action,
                            },
                            session_id="caller-session",
                        )
                    )
                    self.assertEqual(response.status_code, 403)
            for caller in (None, 123, "", "../escape"):
                with self.subTest(caller=caller):
                    response = await main.handle_elicit(
                        self.request(
                            {
                                "session_id": "session",
                                "elicitation_id": "question",
                                "action": "accept",
                            },
                            session_id=caller,
                        )
                    )
                    self.assertEqual(response.status_code, 400)
            submit.assert_not_awaited()

    async def test_elicit_custom_route_resolves_session_without_body_fallback(self):
        import httpx

        body = {
            "session_id": "session",
            "elicitation_id": "question",
            "action": "accept",
        }
        with patch.object(main.app.config, "session_id", ""), patch.object(
            main,
            "submit_elicitation_decision",
            AsyncMock(return_value={"status": "answered"}),
        ) as submit:
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=main.app),
                base_url="http://localhost",
            ) as client:
                missing = await client.post("/elicit", json=body)
                self.assertEqual(missing.status_code, 400)
                mismatch = await client.post(
                    "/elicit?agent_session_id=other-session", json=body
                )
                self.assertEqual(mismatch.status_code, 403)
                matching = await client.post(
                    "/elicit?agent_session_id=session", json=body
                )
                self.assertEqual(matching.status_code, 200)
                submit.assert_awaited_once_with("session", "question", "accept", None)
                submit.reset_mock()
                with patch.object(main.app.config, "session_id", "hosted-session"):
                    override = await client.post(
                        "/elicit?agent_session_id=session", json=body
                    )
                    self.assertEqual(override.status_code, 403)
                    submit.assert_not_awaited()
                    matching_hosted = await client.post(
                        "/elicit?agent_session_id=session",
                        json={**body, "session_id": "hosted-session"},
                    )
                    self.assertEqual(matching_hosted.status_code, 200)
                    submit.assert_awaited_once_with(
                        "hosted-session", "question", "accept", None
                    )

    async def test_non_string_elicitation_ids_are_rejected(self):
        with patch.object(main, "submit_elicitation_decision", AsyncMock()) as submit:
            for value in (None, 0, False):
                with self.subTest(value=value):
                    response = await main.handle_elicit(
                        self.request(
                            {
                                "session_id": "session",
                                "elicitation_id": value,
                                "action": "accept",
                            },
                            session_id="session",
                        )
                    )
                    self.assertEqual(response.status_code, 400)
            submit.assert_not_awaited()

    async def test_no_live_harness_falls_back_to_framework_durable_turn(self):
        request = self.request(
            {"input": "hello", "mode": "immediate", "input_id": "stable"},
            session_id="session",
        )
        stream = SimpleNamespace()
        with patch.object(
            main, "submit_native_input", AsyncMock(return_value=None)
        ), patch.object(
            main.streams, "get_or_create", AsyncMock(return_value=stream)
        ), patch.object(
            main.copilot_agent, "start", AsyncMock()
        ) as start, patch.object(
            main, "claim_harness_start"
        ):
            response = await main.handle_invoke(request)
        self.assertEqual(response.status_code, 202)
        self.assertEqual(json.loads(response.body)["action"], "start")
        start.assert_awaited_once()

    async def test_concurrent_first_requests_reserve_before_stream_await(self):
        stream_entered = asyncio.Event()
        stream_release = asyncio.Event()
        harness = SimpleNamespace(
            queue_input=AsyncMock(
                return_value={
                    "status": "delivered",
                    "input_id": "same-id",
                    "deduplicated": True,
                }
            )
        )

        async def get_stream(_invocation_id):
            stream_entered.set()
            await stream_release.wait()
            return SimpleNamespace()

        async def start_task(**_kwargs):
            slot = agent._HARNESS_SLOTS["session"]
            if not slot.ready.done():
                slot.ready.set_result(harness)

        with patch.object(
            main.streams, "get_or_create", side_effect=get_stream
        ) as get_or_create, patch.object(
            main.copilot_agent, "start", side_effect=start_task
        ) as start:
            first = asyncio.create_task(
                main.handle_invoke(
                    self.request(
                        {"input": "hello", "input_id": "same-id"},
                        session_id="session",
                        invocation_id="first",
                    )
                )
            )
            await stream_entered.wait()
            second = asyncio.create_task(
                main.handle_invoke(
                    self.request(
                        {"input": "hello", "input_id": "same-id"},
                        session_id="session",
                        invocation_id="second",
                    )
                )
            )
            await asyncio.sleep(0)
            start.assert_not_awaited()
            stream_release.set()
            first_response, second_response = await asyncio.gather(first, second)

        self.assertEqual(json.loads(first_response.body)["action"], "start")
        self.assertEqual(json.loads(second_response.body)["action"], "queue")
        start.assert_awaited_once()
        get_or_create.assert_awaited_once_with("first")
        harness.queue_input.assert_awaited_once_with("same-id", "hello", "enqueue")

    async def _closing_slot_handoff(self, start_task):
        """Park two same-id follow-ups on a harness, then close it under them."""
        loop = asyncio.get_running_loop()
        rejected = loop.create_future()
        both_waiting = asyncio.Event()
        waiting = 0

        async def old_queue_input(*_args):
            nonlocal waiting
            waiting += 1
            if waiting == 2:
                both_waiting.set()
            await rejected

        old_slot = agent.reserve_harness("session")
        old_slot.ready.set_result(SimpleNamespace(queue_input=old_queue_input))
        with patch.object(
            main.streams, "get_or_create", AsyncMock(return_value=SimpleNamespace())
        ), patch.object(main.copilot_agent, "start", side_effect=start_task) as start:
            requests = [
                asyncio.create_task(
                    main.handle_invoke(
                        self.request(
                            {"input": "hello", "input_id": "same-id"},
                            invocation_id=name,
                        )
                    )
                )
                for name in ("first", "second")
            ]
            await asyncio.wait_for(both_waiting.wait(), 2)
            old_slot.closing = True
            rejected.set_exception(HarnessClosingError())
            results = await asyncio.wait_for(
                asyncio.gather(*requests, return_exceptions=True), 5
            )
        return results, start

    async def test_closing_slot_handoff_starts_one_replacement_turn(self):
        replacement = SimpleNamespace(
            queue_input=AsyncMock(
                return_value={
                    "status": "delivered",
                    "input_id": "same-id",
                    "deduplicated": True,
                }
            )
        )

        async def start_task(**_kwargs):
            # Yield so the non-owner reaches the shared reservation first.
            await asyncio.sleep(0.05)
            agent._HARNESS_SLOTS["session"].ready.set_result(replacement)

        results, start = await self._closing_slot_handoff(start_task)

        start.assert_awaited_once()
        self.assertEqual(
            sorted(json.loads(result.body)["action"] for result in results),
            ["queue", "start"],
        )
        replacement.queue_input.assert_awaited_once_with(
            "same-id", "hello", "enqueue"
        )

    async def test_owner_disconnect_during_start_keeps_reservation_single_flight(self):
        start_entered = asyncio.Event()
        start_release = asyncio.Event()
        replacement = SimpleNamespace(
            queue_input=AsyncMock(
                return_value={"status": "delivered", "input_id": "follow-id"}
            )
        )
        owners = []

        async def start_task(**kwargs):
            owners.append(kwargs["input"]["invocation_id"])
            start_entered.set()
            await start_release.wait()
            # The framework accepted the start; its handler readies the harness.
            agent._HARNESS_SLOTS["session"].ready.set_result(replacement)

        with patch.object(
            main.streams, "get_or_create", AsyncMock(return_value=SimpleNamespace())
        ), patch.object(main.copilot_agent, "start", side_effect=start_task) as start:
            owner = asyncio.create_task(
                main.handle_invoke(
                    self.request(
                        {"input": "first", "input_id": "first-id"},
                        invocation_id="owner",
                    )
                )
            )
            await asyncio.wait_for(start_entered.wait(), 2)
            follower = asyncio.create_task(
                main.handle_invoke(
                    self.request(
                        {"input": "follow", "input_id": "follow-id"},
                        invocation_id="follower",
                    )
                )
            )
            await asyncio.sleep(0)
            owner.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await owner
            # The disconnect must not release the reservation mid-start.
            self.assertIn("session", agent._HARNESS_SLOTS)
            self.assertFalse(follower.done())

            start_release.set()
            response = await asyncio.wait_for(follower, 2)

        self.assertEqual(response.status_code, 202)
        self.assertEqual(json.loads(response.body)["action"], "queue")
        start.assert_awaited_once()
        self.assertEqual(owners, ["owner"])
        replacement.queue_input.assert_awaited_once_with(
            "follow-id", "follow", "enqueue"
        )

    async def test_stream_start_failure_lets_follower_claim_a_fresh_start(self):
        for owner_error in (
            OSError("stream creation failed"),
            asyncio.CancelledError(),
        ):
            with self.subTest(owner_error=type(owner_error).__name__):
                agent._HARNESS_SLOTS.clear()
                self.invocation_store.claims.clear()
                await self._assert_follower_claims_after_owner_failure(owner_error)

    async def _assert_follower_claims_after_owner_failure(self, owner_error):
        stream_entered = asyncio.Event()
        stream_release = asyncio.Event()
        calls = 0
        replacement_harness = SimpleNamespace(
            queue_input=AsyncMock(
                return_value={"status": "delivered", "input_id": "retry-id"}
            )
        )

        async def get_stream(_invocation_id):
            nonlocal calls
            calls += 1
            if calls == 1:
                stream_entered.set()
                await stream_release.wait()
                raise owner_error
            return SimpleNamespace()

        async def start_task(**_kwargs):
            slot = agent._HARNESS_SLOTS["session"]
            if not slot.ready.done():
                slot.ready.set_result(replacement_harness)

        with patch.object(
            main.streams, "get_or_create", side_effect=get_stream
        ), patch.object(main.copilot_agent, "start", side_effect=start_task) as start:
            first = asyncio.create_task(
                main.handle_invoke(
                    self.request(
                        {"input": "first", "input_id": "first-id"},
                        session_id="session",
                        invocation_id="first",
                    )
                )
            )
            await stream_entered.wait()
            follower = asyncio.create_task(
                main.handle_invoke(
                    self.request(
                        {"input": "follow", "input_id": "follow-id"},
                        session_id="session",
                        invocation_id="follower",
                    )
                )
            )
            stream_release.set()
            first_outcome, follower_outcome = await asyncio.wait_for(
                asyncio.gather(first, follower, return_exceptions=True),
                2,
            )
            # The owner's failure is its own; the follower was never attempted,
            # so it claims a fresh start rather than inheriting that error.
            self.assertIsInstance(first_outcome, type(owner_error))
            self.assertEqual(follower_outcome.status_code, 202)
            self.assertEqual(json.loads(follower_outcome.body)["action"], "start")
            self.assertEqual(
                start.call_args.kwargs["input"]["invocation_id"], "follower"
            )

            retry = await main.handle_invoke(
                self.request(
                    {"input": "retry", "input_id": "retry-id"},
                    session_id="session",
                    invocation_id="retry",
                )
            )

        self.assertEqual(retry.status_code, 202)
        self.assertEqual(json.loads(retry.body)["action"], "queue")
        start.assert_awaited_once()
        replacement_harness.queue_input.assert_awaited_once_with(
            "retry-id", "retry", "enqueue"
        )

    async def test_polling_old_invocation_stays_terminal_during_new_turn(self):
        statuses = {
            "old": {
                "task_id": "copilot-session",
                "invocation_id": "old",
                "status": "completed",
                "task_status": "suspended",
                "payload": None,
            },
            "new": {
                "task_id": "copilot-session",
                "invocation_id": "new",
                "status": "running",
                "task_status": "in_progress",
                "payload": None,
            },
        }

        async def get_status(invocation_id):
            return copy.deepcopy(statuses.get(invocation_id))

        with patch.object(main, "get_invocation_status", side_effect=get_status):
            old_response = await main.handle_get(
                self.request(
                    method="GET",
                    invocation_id="old",
                )
            )
            new_response = await main.handle_get(
                self.request(
                    method="GET",
                    invocation_id="new",
                )
            )
            statuses["new"]["status"] = "completed"
            statuses["new"]["task_status"] = "suspended"
            old_after = await main.handle_get(
                self.request(method="GET", invocation_id="old")
            )
            missing = await main.handle_get(
                self.request(method="GET", invocation_id="unknown")
            )

        self.assertEqual(json.loads(old_response.body)["status"], "completed")
        self.assertEqual(json.loads(new_response.body)["status"], "running")
        self.assertEqual(json.loads(old_after.body)["status"], "completed")
        self.assertEqual(json.loads(old_after.body)["invocation_id"], "old")
        self.assertEqual(
            set(json.loads(old_after.body)),
            {"task_id", "invocation_id", "status", "task_status", "payload"},
        )
        self.assertEqual(missing.status_code, 404)

    async def test_cancel_race_cannot_cancel_replacement_input(self):
        invocation_a = {
            "task_id": "copilot-session",
            "framework_input_id": "framework-a",
            "status": "running",
        }
        run_b = SimpleNamespace(cancel=AsyncMock())

        async def exact_lookup(task_id, framework_input_id):
            self.assertEqual(task_id, "copilot-session")
            # A completed and B became active after the metadata read.
            return run_b if framework_input_id == "framework-b" else None

        with patch.object(
            main, "get_invocation_status", AsyncMock(return_value=invocation_a)
        ), patch.object(
            main.copilot_agent,
            "get_active_run",
            AsyncMock(side_effect=exact_lookup),
        ) as get_active:
            response = await main.handle_cancel(
                self.request(
                    method="POST",
                    invocation_id="invocation-a",
                    session_id="session",
                )
            )

        self.assertEqual(json.loads(response.body)["status"], "not_found")
        get_active.assert_awaited_once_with("copilot-session", "framework-a")
        run_b.cancel.assert_not_awaited()

    async def test_cancel_rejects_mismatched_session_and_legacy_identity(self):
        get_active = AsyncMock()
        with patch.object(
            main,
            "get_invocation_status",
            AsyncMock(
                return_value={
                    "task_id": "copilot-other",
                    "framework_input_id": "framework-a",
                    "status": "running",
                }
            ),
        ), patch.object(main.copilot_agent, "get_active_run", get_active):
            mismatched = await main.handle_cancel(
                self.request(
                    method="POST",
                    invocation_id="invocation-a",
                    session_id="session",
                )
            )
        self.assertIn("does not belong", json.loads(mismatched.body)["message"])
        get_active.assert_not_awaited()

        with patch.object(
            main,
            "get_invocation_status",
            AsyncMock(
                return_value={
                    "task_id": "copilot-session",
                    "status": "running",
                }
            ),
        ), patch.object(main.copilot_agent, "get_active_run", get_active):
            legacy = await main.handle_cancel(
                self.request(
                    method="POST",
                    invocation_id="legacy",
                    session_id="session",
                )
            )
        self.assertIn("no exact framework input", json.loads(legacy.body)["message"])
        get_active.assert_not_awaited()

    async def test_cancel_exact_framework_input_cancels_matching_run(self):
        run = SimpleNamespace(cancel=AsyncMock())
        with patch.object(
            main,
            "get_invocation_status",
            AsyncMock(
                return_value={
                    "task_id": "copilot-session",
                    "framework_input_id": "framework-b",
                    "status": "running",
                }
            ),
        ), patch.object(
            main.copilot_agent,
            "get_active_run",
            AsyncMock(return_value=run),
        ) as get_active:
            response = await main.handle_cancel(
                self.request(
                    method="POST",
                    invocation_id="invocation-b",
                    session_id="session",
                )
            )
        self.assertEqual(json.loads(response.body)["status"], "cancelled")
        get_active.assert_awaited_once_with("copilot-session", "framework-b")
        run.cancel.assert_awaited_once()

    async def test_cancel_query_session_cannot_override_resolved_session(self):
        run = SimpleNamespace(cancel=AsyncMock())
        request = self.request(
            method="POST", invocation_id="invocation-b", session_id="session"
        )
        request.scope["query_string"] = b"agent_session_id=other"
        with patch.object(
            main,
            "get_invocation_status",
            AsyncMock(
                return_value={
                    "task_id": "copilot-other",
                    "framework_input_id": "framework-b",
                    "status": "running",
                }
            ),
        ), patch.object(
            main.copilot_agent,
            "get_active_run",
            AsyncMock(return_value=run),
        ) as get_active:
            response = await main.handle_cancel(request)
        self.assertIn("does not belong", json.loads(response.body)["message"])
        get_active.assert_not_awaited()
        run.cancel.assert_not_awaited()

    async def test_sse_done_frame_uses_requested_invocation_id(self):
        class Stream:
            async def subscribe(self, after=None):
                if False:
                    yield None

        with patch.object(main.streams, "get", AsyncMock(return_value=Stream())):
            response = await main.handle_get(
                self.request(
                    method="GET",
                    invocation_id="old",
                    accept="text/event-stream",
                )
            )
            body = b"".join([chunk async for chunk in response.body_iterator])
        self.assertIn(b'"invocation_id": "old"', body)

    async def test_sse_ignores_non_ascii_digit_cursor(self):
        class Stream:
            after = "unset"

            async def subscribe(self, after=None):
                Stream.after = after
                if False:
                    yield None

        with patch.object(main.streams, "get", AsyncMock(return_value=Stream())):
            # "²" is str.isdigit() but not int()-parseable: percent-encoded in
            # the query, and as its latin-1 byte in the header.
            for source in ("query", "header"):
                with self.subTest(source=source):
                    Stream.after = "unset"
                    request = self.request(
                        method="GET", invocation_id="inv", accept="text/event-stream"
                    )
                    if source == "query":
                        request.scope["query_string"] = b"last_event_id=%C2%B2"
                        self.assertEqual(
                            request.query_params["last_event_id"], "\u00b2"
                        )
                    else:
                        request.scope["headers"].append((b"last-event-id", b"\xb2"))
                        self.assertEqual(request.headers["last-event-id"], "\u00b2")
                    response = await main.handle_get(request)
                    self.assertEqual(response.status_code, 200)
                    [chunk async for chunk in response.body_iterator]
                    self.assertIsNone(Stream.after)

    def _restart_registries(self, ttl_seconds=None):
        """Two registries over one replay directory: before and after a restart."""
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self._replay_dir = Path(tmp.name)
        registries = []
        for _ in range(2):
            registry = type(main.streams)()
            registry.use_file_backed_replay(
                storage_dir=Path(tmp.name),
                cursor_fn=lambda ev: ev["sequence_number"],
                ttl_seconds=ttl_seconds or main._REPLAY_TTL_SECONDS,
            )
            registries.append(registry)
        # Runs before the directory cleanup: Windows can't delete open files.
        self.addCleanup(self._release_registry, registries[1])
        return registries

    @classmethod
    def _release_registry(cls, registry):
        for stream in list(registry._slots.values()):
            if hasattr(stream, "_file") and not stream._file.closed:
                cls._crash(stream)

    @staticmethod
    def _crash(stream):
        """Release a stream's file and lock the way a process exit would."""
        stream._cleanup_locks()
        stream._file.close()

    @staticmethod
    async def _sse_events(response, *, until=None):
        events = []
        async for chunk in response.body_iterator:
            text = chunk.decode() if isinstance(chunk, bytes) else chunk
            data = [line[6:] for line in text.splitlines() if line.startswith("data: ")]
            events.extend(json.loads(item) for item in data)
            if until is not None and until(events):
                break
        return events

    def _status(self, status):
        return AsyncMock(
            return_value={"invocation_id": "inv", "status": status, "task_id": "t"}
        )

    async def test_sse_reconnect_after_restart_replays_finished_turn(self):
        before, after = self._restart_registries()
        stream = await before.get_or_create("inv")
        for seq in (1, 2):
            await stream.emit({"sequence_number": seq, "type": "event"})
        self._crash(stream)

        with patch.object(main, "streams", after), patch.object(
            main, "get_invocation_status", self._status("completed")
        ):
            request = self.request(
                method="GET", invocation_id="inv", accept="text/event-stream"
            )
            request.scope["query_string"] = b"last_event_id=1"
            response = await main.handle_get(request)
            events = await asyncio.wait_for(self._sse_events(response), 2)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            events,
            [{"sequence_number": 2, "type": "event"}, {"type": "done", "invocation_id": "inv"}],
        )

    async def test_sse_reconnect_after_restart_tails_running_turn(self):
        # An interrupted turn lost its lease and may still be recovered.
        for status in ("running", "interrupted"):
            with self.subTest(status=status):
                before, after = self._restart_registries()
                stream = await before.get_or_create("inv")
                await stream.emit({"sequence_number": 1, "type": "event"})
                self._crash(stream)

                with patch.object(main, "streams", after), patch.object(
                    main, "get_invocation_status", self._status(status)
                ):
                    response = await main.handle_get(
                        self.request(method="GET", invocation_id="inv", accept="text/event-stream")
                    )
                    reading = asyncio.create_task(self._sse_events(response))
                    # The recovered task appends to the same reloaded instance.
                    recovered = await after.get_or_create("inv")
                    await recovered.emit({"sequence_number": 2, "type": "event"})
                    await recovered.close()
                    events = await asyncio.wait_for(reading, 2)

                self.assertEqual(
                    [event.get("sequence_number") for event in events], [1, 2, None]
                )
                self.assertEqual(events[-1]["type"], "done")

    async def test_sse_reconnect_without_replay_returns_404(self):
        def replay_files():
            return sorted(path.name for path in self._replay_dir.glob("*.jsonl"))

        async def reconnect(registry, status):
            with patch.object(main, "streams", registry), patch.object(
                main, "get_invocation_status", status
            ):
                return await main.handle_get(
                    self.request(
                        method="GET", invocation_id="inv", accept="text/event-stream"
                    )
                )

        # Unknown invocation: no record, so no stream or file is created.
        _, after = self._restart_registries()
        response = await reconnect(after, AsyncMock(return_value=None))
        self.assertEqual(response.status_code, 404)
        with self.assertRaises(main.EventStreamNotFoundError):
            await after.get("inv")
        self.assertEqual(replay_files(), [])

        # Finished turn whose replay was never on this replica.
        _, after = self._restart_registries()
        for _ in range(2):
            response = await reconnect(after, self._status("completed"))
            self.assertEqual(response.status_code, 404)
        self.assertEqual(replay_files(), [])

        # Finished turn whose retention elapsed: the reload after a restart and
        # every later reconnect return 404 without re-creating the replay.
        before, after = self._restart_registries(ttl_seconds=0.01)
        stream = await before.get_or_create("inv")
        await stream.emit({"sequence_number": 1, "type": "event"}, close=True)
        self._crash(stream)
        await asyncio.sleep(0.05)
        for _ in range(3):
            response = await reconnect(after, self._status("completed"))
            self.assertEqual(response.status_code, 404)
        self.assertEqual(replay_files(), [])


if __name__ == "__main__":
    unittest.main()
