# Copyright (c) Microsoft. All rights reserved.

"""Shared fixtures: real SDK routes over httpx.ASGITransport, fake model clients, isolated HOME."""

import contextlib
import os
import sys
import threading
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from opentelemetry import trace
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

PROJECT_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_DIR))

import main  # noqa: E402
from resources import ClientFactory, Phase, Resources  # noqa: E402

SECRET = "injected-secret-7f3a"
SESSION_ID = "session-1"
RELEASE_STEPS = ["close_openai_client", "close_project_client", "close_credential", "close_notes_db"]

SPANS = InMemorySpanExporter()
_provider = TracerProvider()
_provider.add_span_processor(SimpleSpanProcessor(SPANS))
trace.set_tracer_provider(_provider)

linux_only = pytest.mark.skipif(not Path("/proc/self/maps").exists(), reason="needs /proc (Linux)")


class FakeHandle:
    """A closable client whose next close() calls can be made to fail or to block."""

    def __init__(self, name: str, closes: list[str]) -> None:
        self.name = name
        self.closes = closes
        self.close_calls = 0
        self.failures_left = 0
        self.close_started = threading.Event()
        self.close_gate: threading.Event | None = None

    def close(self) -> None:
        self.close_calls += 1
        self.closes.append(self.name)
        self.close_started.set()
        if self.close_gate is not None:
            assert self.close_gate.wait(timeout=10), "close() was never released"
        if self.failures_left:
            self.failures_left -= 1
            raise RuntimeError(f"{self.name} failed with {SECRET}")


class FakeOpenAI(FakeHandle):
    def __init__(self, closes: list[str]) -> None:
        super().__init__("close_openai_client", closes)
        self.responses = self
        self.requests: list[dict] = []

    def create(self, **kwargs) -> SimpleNamespace:
        self.requests.append(kwargs)
        return SimpleNamespace(output_text="Use the emailed reset link.")


class FlakyConnection(FakeHandle):
    """Wraps the real SQLite connection so its close() can fail first."""

    def __init__(self, connection, closes: list[str]) -> None:
        super().__init__("close_notes_db", closes)
        self.connection = connection

    def close(self) -> None:
        super().close()
        self.connection.close()


class FakeClients:
    def __init__(self, fail_project_client: bool = False) -> None:
        self.fail_project_client = fail_project_client
        self.closes: list[str] = []
        self.credentials: list[FakeHandle] = []
        self.projects: list[FakeHandle] = []
        self.openai: list[FakeOpenAI] = []
        self.factory = ClientFactory(self._credential, self._project, self._openai)

    def all(self) -> list[FakeHandle]:
        return [*self.credentials, *self.projects, *self.openai]

    def _credential(self) -> FakeHandle:
        self.credentials.append(FakeHandle("close_credential", self.closes))
        return self.credentials[-1]

    def _project(self, _credential) -> FakeHandle:
        if self.fail_project_client:
            raise RuntimeError(f"project client failed with {SECRET}")
        self.projects.append(FakeHandle("close_project_client", self.closes))
        return self.projects[-1]

    def _openai(self, _project) -> FakeOpenAI:
        self.openai.append(FakeOpenAI(self.closes))
        return self.openai[-1]


class FakeClock:
    def __init__(self) -> None:
        self.now = datetime(2026, 1, 1, tzinfo=UTC)

    def __call__(self) -> datetime:
        self.now += timedelta(seconds=1)
        return self.now


@dataclass
class Agent:
    resources: Resources
    app: object
    clients: FakeClients


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    saved = dict(os.environ)
    home_dir = tmp_path / "home"
    home_dir.mkdir()
    os.environ.update(
        HOME=str(home_dir),
        AGENTSERVER_STATE_ROOT=str(tmp_path / "state"),
        FOUNDRY_MEMORY_SNAPSHOT_ENABLED="true",
        AZURE_AI_MODEL_DEPLOYMENT_NAME="test-model",
    )
    for key in ("FOUNDRY_HOSTING_ENVIRONMENT", "APPLICATIONINSIGHTS_CONNECTION_STRING", "FOUNDRY_AGENT_SESSION_ID"):
        os.environ.pop(key, None)
    monkeypatch.chdir(tmp_path)
    SPANS.clear()
    yield home_dir
    os.environ.clear()
    os.environ.update(saved)


@pytest.fixture
def agent():
    clients = FakeClients()
    resources = Resources(clients=clients.factory, clock=FakeClock())
    app = main.create_app(resources)
    resources.warm_up()
    resources.phase = Phase.READY
    yield Agent(resources, app, clients)
    with contextlib.suppress(Exception):
        resources.release_all()


def http(app) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://agent")


async def before_snapshot(client: httpx.AsyncClient) -> httpx.Response:
    return await client.post("/_before_snapshot", json={})


async def after_restore(client: httpx.AsyncClient, restore_id: str, overrides: dict | None = None) -> httpx.Response:
    context = {"session_id": SESSION_ID, "restore_id": restore_id, "session_env_overrides": overrides or {}}
    return await client.post("/_after_restore", json={"session_context": context})


async def readiness(client: httpx.AsyncClient) -> int:
    return (await client.get("/readiness")).status_code


async def ask(client: httpx.AsyncClient, text: str) -> str:
    response = await client.post("/responses", json={"model": "test-model", "input": text})
    response.raise_for_status()
    return response.json()["output"][0]["content"][0]["text"]


def fail_once(monkeypatch, owner, name: str, error: Exception) -> None:
    real = getattr(owner, name)
    calls = []

    def flaky(*args, **kwargs):
        calls.append(name)
        if len(calls) == 1:
            raise error
        return real(*args, **kwargs)

    monkeypatch.setattr(owner, name, flaky)


def handles_under(directory: Path) -> list[str]:
    """Open file descriptors and memory mappings of this process below ``directory``."""
    paths = []
    for fd in os.listdir("/proc/self/fd"):
        with contextlib.suppress(OSError):
            paths.append(os.readlink(f"/proc/self/fd/{fd}"))
    for line in Path("/proc/self/maps").read_text().splitlines():
        fields = line.split(maxsplit=5)
        if len(fields) == 6:
            paths.append(fields[5])
    prefix = str(directory.resolve())
    return [path for path in paths if path.startswith(prefix)]


def spans_text() -> str:
    parts = []
    for span in SPANS.get_finished_spans():
        parts += [span.name, str(dict(span.attributes)), span.status.description or ""]
        parts += [str(dict(event.attributes)) for event in span.events]
    return "\n".join(parts)
