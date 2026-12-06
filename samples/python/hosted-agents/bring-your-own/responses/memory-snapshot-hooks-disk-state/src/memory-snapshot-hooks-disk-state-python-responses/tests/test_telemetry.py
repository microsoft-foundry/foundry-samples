# Copyright (c) Microsoft. All rights reserved.

"""Each hook emits one span with step events and one log line; only before_snapshot flushes them."""

import asyncio
import json
import logging
import time

from conftest import RELEASE_STEPS, SESSION_ID, SPANS, after_restore, ask, before_snapshot, http, spans_text

import hooks

OVERRIDE_VALUE = "override-value-91c2"


def test_hooks_emit_one_span_and_log_line_each_and_only_capture_flushes(agent, monkeypatch, caplog):
    caplog.set_level(logging.INFO)
    span_flushes, log_flushes = [], []

    async def flush_spans(timeout_millis: int) -> None:
        span_flushes.append(timeout_millis)

    class LoggerProvider:
        def force_flush(self, timeout_millis: int) -> bool:
            log_flushes.append(timeout_millis)
            return True

    monkeypatch.setattr(hooks, "flush_spans_async", flush_spans)
    monkeypatch.setattr(hooks, "get_logger_provider", LoggerProvider)

    async def scenario():
        async with http(agent.app) as client:
            assert (await before_snapshot(client)).status_code == 200
            assert (await after_restore(client, "restore-1", {"SAMPLE_SETTING": OVERRIDE_VALUE})).status_code == 200
            return await ask(client, "status")

    status = json.loads(asyncio.run(scenario()).splitlines()[0])

    spans = [span for span in SPANS.get_finished_spans() if span.name.startswith("snapshot.")]
    assert [span.name for span in spans] == ["snapshot.before_snapshot", "snapshot.after_restore"]
    before, after = spans
    assert [event.attributes["step"] for event in before.events] == [*RELEASE_STEPS, "check_cwd"]
    assert [event.attributes["step"] for event in after.events] == [
        "fingerprints",
        "open_notes_db",
        "open_clients",
        "mark_restored",
    ]
    assert after.attributes["microsoft.session.id"] == SESSION_ID
    assert after.attributes["snapshot.outcome"] == "ok"
    assert after.attributes["snapshot.restore"] == status["restore"]
    assert after.attributes["snapshot.fingerprint.span"] == status["fingerprints"]["span"]
    assert after.attributes["snapshot.age_s"] == status["snapshot_age_s"] == 1.0

    assert span_flushes == log_flushes == [hooks.FLUSH_TIMEOUT_MS]

    lines = [record.getMessage() for record in caplog.records if record.name == "hooks"]
    assert len(lines) == 2
    assert lines[0].startswith("snapshot.before_snapshot outcome=ok")
    assert lines[1].startswith("snapshot.after_restore outcome=ok") and lines[1].endswith("overrides=1")
    assert OVERRIDE_VALUE not in spans_text()
    assert OVERRIDE_VALUE not in "\n".join(lines)


def test_before_snapshot_waits_for_a_slow_flush_and_ignores_export_errors(agent, monkeypatch):
    events: list[str] = []

    async def flush_spans(timeout_millis: int) -> None:
        await asyncio.sleep(0.05)
        events.append("spans")
        raise RuntimeError("exporter unavailable")

    class LoggerProvider:
        def force_flush(self, timeout_millis: int) -> bool:
            time.sleep(0.05)
            events.append("logs")
            raise RuntimeError("exporter unavailable")

    monkeypatch.setattr(hooks, "flush_spans_async", flush_spans)
    monkeypatch.setattr(hooks, "get_logger_provider", LoggerProvider)

    async def scenario():
        async with http(agent.app) as client:
            response = await before_snapshot(client)
            events.append("response")
            return response

    assert asyncio.run(scenario()).status_code == 200
    assert events == ["spans", "logs", "response"]
