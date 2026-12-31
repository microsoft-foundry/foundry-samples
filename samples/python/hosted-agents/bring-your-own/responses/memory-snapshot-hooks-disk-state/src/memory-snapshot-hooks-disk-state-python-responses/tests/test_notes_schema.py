# Copyright (c) Microsoft. All rights reserved.

"""The notes schema is idempotent and accepts databases created by earlier versions."""

import sqlite3
from contextlib import closing
from datetime import UTC, datetime

from resources import NotesDb


def schema(db: NotesDb) -> tuple[int, list]:
    version = db._query("PRAGMA user_version")[0][0]
    tables = db._query("SELECT name, sql FROM sqlite_master WHERE type = 'table'")
    return version, tables


def test_empty_home_creates_the_table_and_version():
    db = NotesDb()
    db.open()
    version, tables = schema(db)
    db.connection.close()
    assert version == 1
    assert [name for name, _ in tables] == ["notes"]


def test_existing_notes_survive_open():
    path = NotesDb.path()
    path.parent.mkdir(parents=True)
    with closing(sqlite3.connect(path)) as connection, connection:
        connection.execute(
            "CREATE TABLE notes (id INTEGER PRIMARY KEY, text TEXT NOT NULL, created_utc TEXT NOT NULL)"
        )
        connection.executemany(
            "INSERT INTO notes (text, created_utc) VALUES (?, ?)", [("first", "2026-01-01"), ("second", "2026-01-02")]
        )

    db = NotesDb()
    db.open()
    assert db.texts() == ["first", "second"]
    assert schema(db)[0] == 1
    db.connection.close()


def test_reopening_is_a_no_op():
    db = NotesDb()
    db.open()
    db.add("kept", datetime(2026, 1, 1, tzinfo=UTC))
    first = schema(db)
    db.connection.close()

    db.open()
    assert schema(db) == first
    assert db.texts() == ["kept"]
    db.connection.close()
