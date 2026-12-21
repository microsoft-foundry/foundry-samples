"""Foundry State Store persistence, with atomic local files for local runs."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import io
import json
import os
from pathlib import Path, PurePosixPath, PureWindowsPath
import re
import shutil
import tarfile
from typing import Any
import uuid

_ITEM_TTL_SECONDS = 30 * 24 * 60 * 60
_SESSION_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,120}$")


def validate_session_id(session_id: str) -> str:
    """Validate an id before passing it to the CLI."""
    if not isinstance(session_id, str) or not _SESSION_ID_RE.fullmatch(session_id):
        raise ValueError("session_id must be 1–120 ASCII letters, digits, '_' or '-'.")
    return session_id


def session_storage_key(session_id: str) -> str:
    """Keep session-controlled names out of filesystem paths."""
    return hashlib.sha256(validate_session_id(session_id).encode()).hexdigest()


class ItemStore:
    """Small JSON items in Foundry, or local files when no endpoint is set."""

    def __init__(self, name: str, base_dir: Path) -> None:
        self._name = name
        self._base = base_dir
        self._use_state_store = bool(os.environ.get("FOUNDRY_PROJECT_ENDPOINT"))
        self._store: Any = None

    async def _state_store(self) -> Any:
        if self._store is None:
            from azure.ai.agentserver.core.storage import FoundryStateStore

            self._store = await FoundryStateStore.get_or_create(
                self._name, item_ttl_seconds=_ITEM_TTL_SECONDS
            )
        return self._store

    def _path(self, key: str) -> Path:
        return self._base / f"{hashlib.sha256(key.encode()).hexdigest()}.json"

    async def get(self, key: str) -> dict[str, Any] | None:
        if self._use_state_store:
            item = await (await self._state_store()).get_item(key)
            return item.value if item is not None else None
        path = self._path(key)
        if not path.exists():
            return None
        return await asyncio.to_thread(lambda: json.loads(path.read_text(encoding="utf-8")))

    async def put(self, key: str, value: dict[str, Any]) -> None:
        if self._use_state_store:
            await (await self._state_store()).set_item(key, value)
        else:
            await asyncio.to_thread(self._write_local, key, value)

    def _write_local(self, key: str, value: dict[str, Any]) -> None:
        self._base.mkdir(parents=True, exist_ok=True)
        target = self._path(key)
        pending = target.with_suffix(f".{uuid.uuid4().hex}.new")
        try:
            with pending.open("x", encoding="utf-8") as handle:
                json.dump(value, handle)
                handle.flush()
                os.fsync(handle.fileno())
            pending.replace(target)
        finally:
            pending.unlink(missing_ok=True)


def has_session_files(config_dir: Path) -> bool:
    """An empty directory is not a saved CLI session."""
    return config_dir.is_dir() and any(path.is_file() for path in config_dir.rglob("*"))


def _pack_dir(config_dir: Path) -> bytes:
    def regular_files(member: tarfile.TarInfo) -> tarfile.TarInfo | None:
        return member if member.isfile() or member.isdir() else None

    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
        archive.add(config_dir, arcname=".", filter=regular_files)
    return buffer.getvalue()


def _unpack_dir(blob: bytes, config_dir: Path) -> None:
    """Validate the entire archive before extracting into a sibling directory."""
    config_dir.parent.mkdir(parents=True, exist_ok=True)
    staging = config_dir.with_name(f"{config_dir.name}.restore-{uuid.uuid4().hex}")
    try:
        with tarfile.open(fileobj=io.BytesIO(blob), mode="r:gz") as archive:
            for member in archive.getmembers():
                path = PurePosixPath(member.name)
                if (
                    "\\" in member.name
                    or path.is_absolute()
                    or PureWindowsPath(member.name).drive
                    or ".." in path.parts
                    or not (member.isfile() or member.isdir())
                ):
                    raise ValueError(f"Unsafe snapshot archive member: {member.name}")
            archive.extractall(staging, filter="data")
        if config_dir.exists():
            shutil.rmtree(config_dir)
        staging.replace(config_dir)
    finally:
        if staging.exists():
            shutil.rmtree(staging)


class SessionSnapshotStore:
    """One base64 tar.gz item for each session's quiescent config directory."""

    def __init__(self, base_dir: Path) -> None:
        self._items = ItemStore("copilot-snapshots", base_dir)

    async def save(self, session_id: str, config_dir: Path) -> None:
        """Call only after the CLI has closed."""
        key = session_storage_key(session_id)
        blob = await asyncio.to_thread(_pack_dir, config_dir)
        await self._items.put(key, {"archive": base64.b64encode(blob).decode("ascii")})

    async def restore(self, session_id: str, config_dir: Path) -> bool:
        """Replace the local copy with the latest snapshot, if there is one.

        Each turn ends with a snapshot, so it is never older than a completed
        turn; a local copy may be, if another replica ran a later turn.
        """
        key = session_storage_key(session_id)
        item = await self._items.get(key)
        if item is None:
            return False
        blob = base64.b64decode(item["archive"], validate=True)
        await asyncio.to_thread(_unpack_dir, blob, config_dir)
        return True
