# Copyright (c) Microsoft. All rights reserved.

"""Readiness, release, retry, and restore behavior through the real SDK lifecycle routes."""

import asyncio
import json
import logging
import os
import subprocess
import sys
import threading
import time

import pytest
from azure.ai.agentserver.core import AgentSessionContext
from azure.ai.agentserver.responses import ResponsesAgentServerHost
from conftest import (
    PROJECT_DIR,
    RELEASE_STEPS,
    SECRET,
    SESSION_ID,
    FakeClients,
    FlakyConnection,
    after_restore,
    ask,
    before_snapshot,
    fail_once,
    handles_under,
    http,
    linux_only,
    readiness,
    spans_text,
)

import hooks
import main
from resources import Phase, Resources, is_under_home


def test_readiness_follows_the_hook_lifecycle(agent, monkeypatch):
    blocking = agent.resources.clients.openai_client
    blocking.close_gate = threading.Event()
    during_release: list[int] = []

    async def probe_readiness() -> int:
        async with http(agent.app) as client:
            return await readiness(client)

    def probe_while_close_blocks() -> None:
        # close() blocks the hook's event loop, so readiness is probed from a second thread and loop.
        if blocking.close_started.wait(timeout=10):
            during_release.append(asyncio.run(probe_readiness()))
        blocking.close_gate.set()

    async def scenario():
        async with http(agent.app) as client:
            assert await readiness(client) == 200
            prober = threading.Thread(target=probe_while_close_blocks)
            prober.start()
            assert (await before_snapshot(client)).status_code == 200
            prober.join()
            assert during_release == [503]
            assert await readiness(client) == 503

            assert (await after_restore(client, "restore-1")).status_code == 200
            assert await readiness(client) == 200

            fail_once(monkeypatch, agent.resources.notes, "open", RuntimeError(SECRET))
            assert (await after_restore(client, "restore-2")).status_code == 500
            assert await readiness(client) == 503
            assert (await after_restore(client, "restore-2")).status_code == 200
            assert await readiness(client) == 200

    asyncio.run(scenario())


@linux_only
def test_before_snapshot_releases_everything_under_home(agent, home):
    agent.resources.notes.add("hello", agent.resources.clock())
    assert handles_under(home), "the notes database should be open before capture"

    async def scenario():
        async with http(agent.app) as client:
            assert (await before_snapshot(client)).status_code == 200

    asyncio.run(scenario())
    assert handles_under(home) == []
    assert not list((home / "support").glob("notes.db-*"))
    assert not is_under_home(os.getcwd())
    assert [handle.close_calls for handle in agent.clients.all()] == [1, 1, 1]


@pytest.mark.parametrize("failing_step", RELEASE_STEPS)
def test_failed_release_step_is_retried_without_repeating_successful_closes(agent, failing_step):
    resources = agent.resources
    resources.notes.connection = FlakyConnection(resources.notes.connection, agent.clients.closes)
    handles = {
        "close_openai_client": resources.clients.openai_client,
        "close_project_client": resources.clients.project_client,
        "close_credential": resources.clients.credential,
        "close_notes_db": resources.notes.connection,
    }
    handles[failing_step].failures_left = 1

    async def scenario():
        async with http(agent.app) as client:
            assert (await before_snapshot(client)).status_code == 500
            assert agent.clients.closes == RELEASE_STEPS
            assert await readiness(client) == 503
            assert (await before_snapshot(client)).status_code == 200

    asyncio.run(scenario())
    for step, handle in handles.items():
        assert handle.close_calls == (2 if step == failing_step else 1), step
    assert resources.clients.openai_client is None
    assert resources.clients.project_client is None
    assert resources.clients.credential is None
    assert resources.notes.connection is None


@linux_only
def test_after_restore_on_open_resources_replaces_clients_without_leaks(agent, home):
    open_before = len(handles_under(home))
    original = agent.clients.all()

    async def scenario():
        async with http(agent.app) as client:
            assert (await after_restore(client, "restore-1")).status_code == 200
            assert (await after_restore(client, "restore-2")).status_code == 200

    asyncio.run(scenario())
    assert len(handles_under(home)) == open_before
    assert [handle.close_calls for handle in original] == [1, 1, 1]
    assert len(agent.clients.openai) == 3
    assert agent.resources.clients.openai_client is agent.clients.openai[-1]


def test_after_restore_failure_is_sanitized_and_retryable(agent, monkeypatch, caplog):
    caplog.set_level(logging.INFO)
    fail_once(monkeypatch, agent.resources.notes, "open", RuntimeError(SECRET))

    async def scenario():
        async with http(agent.app) as client:
            failed = await after_restore(client, "restore-1")
            assert failed.status_code == 500
            assert SECRET not in failed.text
            assert (await after_restore(client, "restore-1")).status_code == 200
            return await ask(client, "status")

    status = asyncio.run(scenario())
    assert json.loads(status.splitlines()[0])["restored"] is True
    assert "after_restore:open_notes_db:RuntimeError" in caplog.text
    assert SECRET not in caplog.text
    assert SECRET not in spans_text()


def test_reseed_failure_is_sanitized_and_blocks_readiness_until_retry(agent, monkeypatch, caplog):
    caplog.set_level(logging.INFO)
    fail_once(monkeypatch, hooks, "reseed", RuntimeError(SECRET))
    flushes: list[str] = []

    async def flush_spans(timeout_millis: int) -> None:
        flushes.append("spans")

    class LoggerProvider:
        def force_flush(self, timeout_millis: int) -> bool:
            flushes.append("logs")
            return True

    monkeypatch.setattr(hooks, "flush_spans_async", flush_spans)
    monkeypatch.setattr(hooks, "get_logger_provider", LoggerProvider)

    async def scenario():
        async with http(agent.app) as client:
            assert (await after_restore(client, "restore-1")).status_code == 500
            assert await readiness(client) == 503
            assert agent.resources.phase is Phase.BUSY
            assert (await after_restore(client, "restore-1")).status_code == 200
            assert await readiness(client) == 200

    asyncio.run(scenario())
    assert "after_restore:reseed:RuntimeError" in caplog.text
    lines = [record.getMessage() for record in caplog.records if record.name == "hooks"]
    assert lines[0].startswith("snapshot.after_restore outcome=failed")
    assert lines[0].endswith("error=after_restore:reseed:RuntimeError")
    assert flushes == []
    assert SECRET not in caplog.text


def test_restore_never_flushes_and_reports_ready_only_after_rebuild(agent, monkeypatch):
    flushes: list[str] = []
    phases = []

    async def flush_spans(timeout_millis: int) -> None:
        flushes.append("spans")

    class LoggerProvider:
        def force_flush(self, timeout_millis: int) -> bool:
            flushes.append("logs")
            return True

    open_clients = agent.resources.open_clients

    def record_phase_and_open_clients() -> None:
        phases.append(agent.resources.phase)
        open_clients()

    monkeypatch.setattr(hooks, "flush_spans_async", flush_spans)
    monkeypatch.setattr(hooks, "get_logger_provider", LoggerProvider)
    monkeypatch.setattr(agent.resources, "open_clients", record_phase_and_open_clients)
    asyncio.run(hooks.after_restore(agent.resources, AgentSessionContext(SESSION_ID, "restore-1")))
    assert phases == [Phase.BUSY]
    assert agent.resources.phase is Phase.READY
    assert flushes == []


def test_fingerprint_failure_on_open_resources_blocks_readiness(agent, monkeypatch):
    fail_once(monkeypatch, hooks, "fingerprints", RuntimeError(SECRET))

    async def scenario():
        async with http(agent.app) as client:
            assert await readiness(client) == 200
            assert (await after_restore(client, "restore-1")).status_code == 500
            assert await readiness(client) == 503
            assert (await after_restore(client, "restore-1")).status_code == 200
            assert await readiness(client) == 200

    asyncio.run(scenario())


def test_hooks_leave_no_background_work_and_meet_time_targets(agent):
    resources = agent.resources

    async def run(hook) -> float:
        tasks, threads = asyncio.all_tasks(), set(threading.enumerate())
        started = time.perf_counter()
        await hook()
        elapsed = time.perf_counter() - started
        assert asyncio.all_tasks() <= tasks
        new_threads = set(threading.enumerate()) - threads
        assert not [thread.name for thread in new_threads if not thread.name.startswith("asyncio")]
        return elapsed

    async def scenario():
        assert await run(lambda: hooks.before_snapshot(resources)) < 10
        assert await run(lambda: hooks.after_restore(resources, AgentSessionContext(SESSION_ID, "restore-1"))) < 5

    asyncio.run(scenario())


def test_sample_registers_no_shutdown_handler(monkeypatch):
    calls = []
    for name in ("shutdown_handler", "register_pre_shutdown_callback"):
        original = getattr(ResponsesAgentServerHost, name)

        def spy(self, fn, _original=original, _name=name):
            calls.append(_name)
            return _original(self, fn)

        monkeypatch.setattr(ResponsesAgentServerHost, name, spy)

    ResponsesAgentServerHost()
    sdk_registrations = list(calls)
    calls.clear()
    main.create_app(Resources(clients=FakeClients().factory))
    assert calls == sdk_registrations


class FakeApp:
    def __init__(self, error: Exception | None) -> None:
        self.error = error

    def run(self) -> None:
        if self.error:
            raise self.error


@pytest.mark.parametrize("failure", ["warm_up", "run", None])
def test_main_releases_resources_on_every_exit(monkeypatch, home, failure):
    clients = FakeClients()
    resources = Resources(clients=clients.factory)
    monkeypatch.setattr(main, "Resources", lambda: resources)
    monkeypatch.setattr(main, "create_app", lambda _resources: FakeApp(RuntimeError() if failure == "run" else None))
    if failure == "warm_up":
        monkeypatch.delenv("AZURE_AI_MODEL_DEPLOYMENT_NAME")  # fails after the notes database is open

    if failure:
        with pytest.raises((KeyError, RuntimeError)):
            main.main()
    else:
        main.main()

    assert (home / "support" / "notes.db").exists()
    assert resources.notes.connection is None
    assert resources.clients.credential is resources.clients.openai_client is None
    assert all(handle.close_calls == 1 for handle in clients.all())


def test_main_closes_a_partially_built_client_set(monkeypatch):
    clients = FakeClients(fail_project_client=True)
    resources = Resources(clients=clients.factory)
    monkeypatch.setattr(main, "Resources", lambda: resources)
    monkeypatch.setattr(main, "create_app", lambda _resources: FakeApp(None))

    with pytest.raises(RuntimeError):
        main.main()

    assert [credential.close_calls for credential in clients.credentials] == [1]
    assert resources.clients.credential is None


def test_main_moves_the_working_directory_off_home(monkeypatch, home):
    work = home / "work"
    work.mkdir()
    monkeypatch.chdir(work)
    resources = Resources(clients=FakeClients().factory)
    cwd_during_run = []
    app = FakeApp(None)
    app.run = lambda: cwd_during_run.append(os.getcwd())
    monkeypatch.setattr(main, "Resources", lambda: resources)
    monkeypatch.setattr(main, "create_app", lambda _resources: app)

    main.main()

    assert cwd_during_run == ["/"]
    assert os.getcwd() == "/"


def test_before_snapshot_fails_while_the_working_directory_is_under_home(agent, home, monkeypatch, caplog):
    caplog.set_level(logging.INFO)
    monkeypatch.chdir(home)

    async def scenario():
        async with http(agent.app) as client:
            assert (await before_snapshot(client)).status_code == 500
            assert await readiness(client) == 503

    asyncio.run(scenario())
    assert "before_snapshot:check_cwd:RuntimeError" in caplog.text


def test_importing_main_has_no_side_effects(home, tmp_path):
    result = subprocess.run(
        [sys.executable, "-c", "import main"], cwd=PROJECT_DIR, capture_output=True, text=True, timeout=120
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout == ""
    assert list(home.iterdir()) == []
    assert not (tmp_path / "state").exists()
