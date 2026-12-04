# Copyright (c) Microsoft. All rights reserved.

"""Application-owned resources and their acquire/release lifecycle."""

import hashlib
import json
import os
import re
import secrets
import sqlite3
import time
from collections import Counter
from collections.abc import Callable
from contextlib import closing
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import Any

from azure.ai.projects import AIProjectClient
from azure.identity import DefaultAzureCredential

KNOWLEDGE_PATH = Path(__file__).parent / "knowledge.json"
_WORD = re.compile(r"[a-z0-9]{3,}")


class Phase(StrEnum):
    READY = "ready"
    BUSY = "busy"
    RELEASED = "released"


class ReleaseError(Exception):
    """One or more release steps failed; their handles stay open for a retry."""

    def __init__(self, failures: list[tuple[str, Exception]]) -> None:
        self.failures = failures
        super().__init__(", ".join(f"{step}:{type(exc).__name__}" for step, exc in failures))


def now_utc() -> datetime:
    return datetime.now(UTC)


def short_hash(value: str | bytes) -> str:
    data = value.encode() if isinstance(value, str) else value
    return hashlib.sha256(data).hexdigest()[:12]


def is_under_home(path: str) -> bool:
    return Path(path).resolve().is_relative_to(Path.home().resolve())


def _words(text: str) -> set[str]:
    return set(_WORD.findall(text.lower()))


class KnowledgeIndex:
    """Support articles plus an inverted index, built once and captured in the snapshot."""

    def __init__(self, path: Path = KNOWLEDGE_PATH) -> None:
        articles = json.loads(path.read_text(encoding="utf-8"))
        self.articles = {article["id"]: article for article in articles}
        self.index: dict[str, set[str]] = {}
        for article_id, article in self.articles.items():
            for word in _words(f"{article['title']} {article['text']}"):
                self.index.setdefault(word, set()).add(article_id)

    def search(self, query: str, k: int = 3) -> list[dict]:
        scores: Counter[str] = Counter()
        for word in _words(query):
            scores.update(self.index.get(word, ()))
        return [self.articles[article_id] for article_id, _ in scores.most_common(k)]


class NotesDb:
    """SQLite notes under $HOME: closed before capture, reopened after every restore."""

    def __init__(self) -> None:
        self.connection: sqlite3.Connection | None = None

    @staticmethod
    def path() -> Path:
        return Path.home() / "support" / "notes.db"

    def open(self) -> None:
        path = self.path()
        path.parent.mkdir(parents=True, exist_ok=True)
        self.connection = sqlite3.connect(path, timeout=2)
        self._query("PRAGMA journal_mode=WAL")
        with self.connection:
            self._query(
                "CREATE TABLE IF NOT EXISTS notes ("
                "id INTEGER PRIMARY KEY, text TEXT NOT NULL, created_utc TEXT NOT NULL)"
            )
            if self._query("PRAGMA user_version")[0][0] < 1:
                self._query("PRAGMA user_version = 1")

    def add(self, text: str, created: datetime) -> int:
        with self.connection:
            self._query("INSERT INTO notes (text, created_utc) VALUES (?, ?)", (text, created.isoformat()))
        return self.count()

    def count(self) -> int:
        return self._query("SELECT COUNT(*) FROM notes")[0][0]

    def texts(self) -> list[str]:
        return [row[0] for row in self._query("SELECT text FROM notes ORDER BY id")]

    def _query(self, sql: str, params: tuple = ()) -> list[tuple]:
        with closing(self.connection.execute(sql, params)) as cursor:
            return cursor.fetchall()


@dataclass(frozen=True)
class ClientFactory:
    credential: Callable[[], Any]
    project_client: Callable[[Any], Any]
    openai_client: Callable[[Any], Any]


def _project_client(credential: Any) -> AIProjectClient:
    return AIProjectClient(endpoint=os.environ["FOUNDRY_PROJECT_ENDPOINT"], credential=credential)


DEFAULT_CLIENTS = ClientFactory(DefaultAzureCredential, _project_client, lambda project: project.get_openai_client())


class ModelClients:
    """Credential, project client, and OpenAI client. Constructing them is network-free."""

    def __init__(self, factory: ClientFactory) -> None:
        self.factory = factory
        self.credential: Any = None
        self.project_client: Any = None
        self.openai_client: Any = None
        self.model = ""

    def open(self) -> None:
        # Each handle is published as soon as it exists so release_all() can close a partial build.
        self.model = os.environ["AZURE_AI_MODEL_DEPLOYMENT_NAME"]
        self.credential = self.factory.credential()
        self.project_client = self.factory.project_client(self.credential)
        self.openai_client = self.factory.openai_client(self.project_client)


class Resources:
    def __init__(self, clients: ClientFactory = DEFAULT_CLIENTS, clock: Callable[[], datetime] = now_utc) -> None:
        self.clock = clock
        self.phase = Phase.RELEASED
        self.knowledge: KnowledgeIndex | None = None
        self.notes = NotesDb()
        self.clients = ModelClients(clients)
        self.instance_id = secrets.token_hex(8)
        self.warmed_at_utc: datetime | None = None
        self.restore_hash: str | None = None
        self.snapshot_age_s: float | None = None
        self.fingerprints: dict[str, str | None] = {}
        self.log_flush_ok: bool | None = None

    def warm_up(self) -> None:
        self.knowledge = KnowledgeIndex()
        self.open_notes_db()
        self.open_clients()
        self.warmed_at_utc = self.clock()

    def open_notes_db(self) -> None:
        self.notes.open()

    def open_clients(self) -> None:
        self.clients.open()

    def mark_restored(self, restore_id: str, restored_at: datetime) -> None:
        self.restore_hash = short_hash(restore_id)
        self.snapshot_age_s = round((restored_at - self.warmed_at_utc).total_seconds(), 3)

    def release_all(self, on_step: Callable[[str, float, str], None] | None = None) -> None:
        """Close every open handle in reverse acquisition order; safe to call repeatedly."""
        failures: list[tuple[str, Exception]] = []
        for step, owner, attribute in self._release_steps():
            handle = getattr(owner, attribute)
            if handle is None:
                continue
            started = time.perf_counter()
            try:
                handle.close()
            except Exception as exc:  # noqa: BLE001 - every remaining step must still run
                failures.append((step, exc))
                outcome = "failed"
            else:
                setattr(owner, attribute, None)
                outcome = "ok"
            if on_step is not None:
                on_step(step, (time.perf_counter() - started) * 1000, outcome)
        if failures:
            raise ReleaseError(failures)

    def _release_steps(self) -> list[tuple[str, Any, str]]:
        return [
            ("close_openai_client", self.clients, "openai_client"),
            ("close_project_client", self.clients, "project_client"),
            ("close_credential", self.clients, "credential"),
            ("close_notes_db", self.notes, "connection"),
        ]
