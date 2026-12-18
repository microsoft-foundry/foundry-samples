"""Durable snapshot store for the GitHub Copilot session workspace.

The Copilot CLI persists each session — conversation history, planning state,
and per-turn checkpoints — to a local ``config_dir`` (a SQLite ``session-store.db``
plus a ``session-state/<id>/`` tree). ``resume_session`` reads that directory.
``resume_session`` can reuse those files when the same filesystem is available.
This sample does not rely on a replacement replica having access to that
filesystem; it restores a snapshot when the local session files are missing.

This store makes the Copilot session **container-durable** by snapshotting the
per-session ``config_dir`` into the **Foundry StateStore**
(:class:`FoundryStateStore`) on todo/plan changes and at each turn boundary,
and restoring it on crash
recovery *before* ``resume_session`` runs — the same durable, platform-managed
store the resilient task itself uses. When no ``FOUNDRY_PROJECT_ENDPOINT`` is
configured (the offline demo), it falls back to an atomic local-file copy so the
sample still runs with no credentials.

Mirrors the two-tier pattern from ``resilient-research``: durable application
state lives in an explicit ``FoundryStateStore`` — small markers hold only a
tiny *reference* (a "snapshot exists" flag); the heavy bytes live here.

New snapshots keep the original one-item archive contract but include only the
CLI recovery databases, required conversation/config files, an optional plan,
and explicitly registered continuation files. Todo/plan/required-file changes
can trigger snapshots during a turn. Live snapshots use SQLite's online backup
API, not a raw copy of a database and its active WAL.
"""

from __future__ import annotations

import asyncio
import base64
from contextlib import closing
import hashlib
import io
import json
import logging
import os
import re
import shutil
import sqlite3
import tarfile
import tempfile
import time
import uuid
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any

logger = logging.getLogger(__name__)

# The TTL is set when the store is created. Write to a new 30-day store
# without changing the existing one-hour store, which remains a read fallback.
_STORE_NAME = "copilot-session-snapshots-v2"
_LEGACY_STORE_NAME = "copilot-session-snapshots"
_ITEM_TTL_SECONDS = 30 * 24 * 60 * 60
_MAX_STATE_VALUE_BYTES = 1_000_000
_STATE_VALUE_JSON_OVERHEAD = len(
    json.dumps({"tar_gz_b64": ""}, separators=(",", ":")).encode("utf-8")
)
_MAX_BASE64_CHARS = ((_MAX_STATE_VALUE_BYTES - _STATE_VALUE_JSON_OVERHEAD) // 4) * 4
_MAX_ARCHIVE_BYTES = (_MAX_BASE64_CHARS // 4) * 3
_SESSION_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,120}$")
_INVOCATION_STORE_NAME = "copilot-invocations"
_INVOCATION_CLAIM_STORE_NAME = "copilot-invocation-claims"
_INVOCATION_TTL_SECONDS = 30 * 24 * 60 * 60
_PIN_SCHEMA = "copilot-continuation-files/v1"
_PIN_FILENAME = "continuation-files.json"
_SQLITE_SUFFIXES = (".db", ".sqlite", ".sqlite3")


class SnapshotTooLargeError(ValueError):
    """The serialized StateStore value exceeds the service's hard maximum."""


class InvocationIdConflictError(ValueError):
    """Another request already claimed this invocation id."""


def _snapshot_too_large_error() -> SnapshotTooLargeError:
    return SnapshotTooLargeError(
        "Copilot session snapshot exceeds Foundry StateStore's 1 MB serialized "
        "JSON value limit. Reduce the selected required data before retrying."
    )


class _SizeLimitedBytesIO(io.BytesIO):
    """Bytes buffer that fails before its retained compressed output exceeds a cap."""

    def __init__(self, max_bytes: int) -> None:
        super().__init__()
        self._max_bytes = max_bytes

    def write(self, data: bytes) -> int:
        if self.tell() + len(data) > self._max_bytes:
            raise _snapshot_too_large_error()
        return super().write(data)


def validate_session_id(session_id: str) -> str:
    """Validate a Foundry session id before using it in any boundary API."""
    if not isinstance(session_id, str) or not _SESSION_ID_RE.fullmatch(session_id):
        raise ValueError(
            "session_id must be 1-120 ASCII letters, digits, underscores, or hyphens"
        )
    return session_id


def session_storage_key(session_id: str) -> str:
    """Return a stable, bounded filesystem key for an external session id."""
    validate_session_id(session_id)
    return hashlib.sha256(session_id.encode("utf-8")).hexdigest()


# Case-insensitive: on a case-insensitive filesystem an uppercase-hex id still
# names another session's current directory or file.
_STORAGE_KEY_RE = re.compile(r"^[0-9a-f]{64}$", re.IGNORECASE)


def legacy_name_is_ambiguous(session_id: str) -> bool:
    """Whether a pre-hash (raw-id) storage name could be another session's.

    Current storage is named by ``session_storage_key``. A valid session id
    with the same shape as such a key names another session's current data
    when used as a legacy name, so legacy data under it is trusted only when
    it proves ownership.
    """
    return bool(_STORAGE_KEY_RE.fullmatch(validate_session_id(session_id)))


def archive_belongs_to(blob: bytes, session_id: str) -> bool:
    """Whether a snapshot archive holds *session_id*'s own Copilot session."""
    prefix = f"session-state/{session_id}/"
    try:
        with tarfile.open(fileobj=io.BytesIO(blob), mode="r:gz") as tar:
            return any(
                member.name.lstrip("./").startswith(prefix) for member in tar
            )
    except (tarfile.TarError, OSError, EOFError):
        return False


class SnapshotOwnershipError(RuntimeError):
    """Another execution committed this session's snapshot since this one did."""


def new_write_id() -> str:
    """Return a unique id tagging one conditional write attempt."""
    return uuid.uuid4().hex


async def landed_etag(store: Any, key: str, write_id: str) -> str | None:
    """Return the item's ETag if *write_id*'s write is the one stored.

    A conditional write whose response was lost (and that the storage client
    retried) reports a conflict with itself; its tag tells it apart from a
    write by another execution.
    """
    item = await store.get_item(key)
    tags = getattr(item, "tags", None) or {}
    if item is not None and tags.get("write_id") == write_id:
        return item.etag
    return None


def _safe_relative_path(value: Any) -> PurePosixPath:
    if not isinstance(value, str) or not value or "\\" in value:
        raise ValueError("required continuation paths must be non-empty POSIX strings")
    path = PurePosixPath(value)
    if path.is_absolute() or ".." in path.parts or "." in path.parts:
        raise ValueError(f"unsafe required continuation path: {value!r}")
    return path


def _load_required_selection(
    workspace: Path,
) -> tuple[list[PurePosixPath], bytes | None]:
    manifest_path = workspace / _PIN_FILENAME
    if manifest_path.is_symlink():
        raise ValueError(f"{_PIN_FILENAME} must be a regular file")
    if not manifest_path.exists():
        return [], None
    if not manifest_path.is_file():
        raise ValueError(f"{_PIN_FILENAME} must be a regular file")
    declaration = manifest_path.read_bytes()
    value = json.loads(declaration)
    if not isinstance(value, dict) or value.get("schema") != _PIN_SCHEMA:
        raise ValueError(f"{_PIN_FILENAME} must use schema {_PIN_SCHEMA!r}")
    raw_paths = value.get("paths")
    if not isinstance(raw_paths, list):
        raise ValueError(f"{_PIN_FILENAME} paths must be a list")
    paths = [_safe_relative_path(item) for item in raw_paths]
    if len(set(paths)) != len(paths):
        raise ValueError(f"{_PIN_FILENAME} contains duplicate paths")
    for path in paths:
        target = workspace.joinpath(*path.parts)
        if target.is_symlink() or not target.is_file():
            raise FileNotFoundError(
                f"registered required continuation file is missing or invalid: {path}"
            )
        if not target.resolve().is_relative_to(workspace.resolve()):
            raise ValueError(f"required continuation path escapes workspace: {path}")
    return paths, declaration


def _load_required_paths(workspace: Path) -> list[PurePosixPath]:
    return _load_required_selection(workspace)[0]


def _file_metadata(path: Path, relative: PurePosixPath) -> dict[str, Any]:
    content_hash = hashlib.sha256()
    size = 0
    with path.open("rb") as source:
        while chunk := source.read(64 * 1024):
            content_hash.update(chunk)
            size += len(chunk)
    return {
        "path": relative.as_posix(),
        "type": "file",
        "size": size,
        "sha256": content_hash.hexdigest(),
        "mode": path.stat().st_mode & 0o777,
    }


def _required_file_metadata(workspace: Path, relative: PurePosixPath) -> dict[str, Any]:
    path = workspace.joinpath(*relative.parts)
    if relative.suffix not in _SQLITE_SUFFIXES:
        return _file_metadata(path, relative)
    # A committed write can live only in the -wal file while the main database
    # file is unchanged, so hash an online backup that includes it.
    with tempfile.TemporaryDirectory(prefix="copilot-fingerprint-") as staging:
        backup = Path(staging) / "backup.db"
        _sqlite_backup(path, backup)
        metadata = _file_metadata(backup, relative)
    metadata["mode"] = path.stat().st_mode & 0o777
    return metadata


def _is_lockfile(name: str) -> bool:
    """Stale per-process lock files must not travel into a restored workspace."""
    base = os.path.basename(name)
    return base.endswith(".lock") or ".lock" in base


def todo_fingerprint(workspace: Path) -> str | None:
    """Identify committed todo/dependency rows and the session's plan file."""
    state: dict[str, Any] = {}
    db_path = workspace / "session.db"
    if db_path.is_symlink():
        raise ValueError("session.db must be a regular file")
    if db_path.exists():
        with closing(
            sqlite3.connect(db_path.as_uri() + "?mode=ro", uri=True, timeout=5)
        ) as db:
            db.execute("BEGIN")
            for table in ("todos", "todo_deps"):
                exists = db.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                    (table,),
                ).fetchone()
                if exists:
                    cursor = db.execute(f"SELECT * FROM {table}")
                    columns = [column[0] for column in cursor.description]
                    rows = sorted(
                        (list(row) for row in cursor.fetchall()),
                        key=lambda row: json.dumps(row, default=str),
                    )
                    state[table] = {"columns": columns, "rows": rows}
    plan = workspace / "plan.md"
    if plan.is_symlink():
        raise ValueError("plan.md must be a regular file")
    if plan.exists():
        state["plan"] = hashlib.sha256(plan.read_bytes()).hexdigest()
    required_paths = _load_required_paths(workspace)
    if (workspace / _PIN_FILENAME).exists():
        state["continuation_manifest"] = hashlib.sha256(
            (workspace / _PIN_FILENAME).read_bytes()
        ).hexdigest()
    if required_paths:
        state["required_files"] = [
            _required_file_metadata(workspace, path) for path in required_paths
        ]
    if not state:
        return None
    return hashlib.sha256(
        json.dumps(state, sort_keys=True, default=str).encode("utf-8")
    ).hexdigest()


def _sqlite_backup(src: Path, dst: Path) -> None:
    deadline = time.monotonic() + 10

    def progress(status: int, remaining: int, total: int) -> None:
        if time.monotonic() > deadline:
            raise TimeoutError(f"Timed out snapshotting SQLite database {src.name}")

    with closing(
        sqlite3.connect(src.as_uri() + "?mode=ro", uri=True, timeout=5)
    ) as source, closing(sqlite3.connect(dst)) as target:
        source.backup(target, pages=128, progress=progress, sleep=0.01)
    shutil.copymode(src, dst)


def _complete_jsonl_prefix_size(path: Path) -> int:
    """Return the byte length through the final complete JSONL record."""
    size = path.stat().st_size
    with path.open("rb") as source:
        position = size
        while position:
            chunk_size = min(position, 64 * 1024)
            position -= chunk_size
            source.seek(position)
            chunk = source.read(chunk_size)
            newline = chunk.rfind(b"\n")
            if newline >= 0:
                return position + newline + 1
    return 0


def _pack_dir(
    src: Path,
    *,
    live: bool = False,
    max_archive_bytes: int | None = None,
    explicit_allowlist: bool = False,
) -> bytes:
    """Return a gzip'd tar of *src*'s contents (excluding stale lock files)."""
    output = (
        io.BytesIO()
        if max_archive_bytes is None
        else _SizeLimitedBytesIO(max_archive_bytes)
    )
    with tempfile.TemporaryDirectory(prefix="copilot-snapshot-") as staging:
        stage = Path(staging)
        with tarfile.open(fileobj=output, mode="w|gz", compresslevel=9) as tar:
            for item in sorted(src.rglob("*")):
                if (
                    item.is_symlink()
                    or not item.is_file()
                    or (not explicit_allowlist and _is_lockfile(item.name))
                ):
                    continue
                relative = item.relative_to(src)
                if live and item.name.endswith(("-wal", "-shm", "-journal")):
                    continue
                if live and item.suffix in (".db", ".sqlite", ".sqlite3"):
                    backup = stage / relative
                    backup.parent.mkdir(parents=True, exist_ok=True)
                    _sqlite_backup(item, backup)
                    tar.add(backup, arcname=relative.as_posix())
                elif live and item.suffix == ".jsonl":
                    info = tarfile.TarInfo(relative.as_posix())
                    info.size = _complete_jsonl_prefix_size(item)
                    with item.open("rb") as source:
                        tar.addfile(info, source)
                else:
                    tar.add(item, arcname=relative.as_posix())
    return output.getvalue()


def _copy_prefix(source: Path, target: Path, size: int) -> None:
    remaining = size
    with source.open("rb") as input_file, target.open("wb") as output_file:
        while remaining:
            chunk = input_file.read(min(64 * 1024, remaining))
            if not chunk:
                raise OSError(f"file changed while snapshotting: {source}")
            output_file.write(chunk)
            remaining -= len(chunk)


def _pack_selected(
    root: Path,
    relative_paths: list[PurePosixPath],
    *,
    sqlite_paths: set[PurePosixPath],
    jsonl_paths: set[PurePosixPath],
    frozen_files: dict[PurePosixPath, bytes],
    live: bool,
    max_archive_bytes: int,
) -> bytes:
    """Pack an explicit required-file allowlist at its original relative paths."""
    with tempfile.TemporaryDirectory(prefix="copilot-selected-") as staging_name:
        staging = Path(staging_name)
        for relative in relative_paths:
            source = root.joinpath(*relative.parts)
            target = staging.joinpath(*relative.parts)
            target.parent.mkdir(parents=True, exist_ok=True)
            if relative in frozen_files:
                target.write_bytes(frozen_files[relative])
            elif source.is_symlink() or not source.is_file():
                raise FileNotFoundError(
                    f"snapshot-required file is missing or invalid: {relative}"
                )
            elif not source.resolve().is_relative_to(root.resolve()):
                raise ValueError(f"snapshot-required path escapes root: {relative}")
            elif live and relative in sqlite_paths:
                _sqlite_backup(source, target)
            elif live and relative in jsonl_paths:
                _copy_prefix(source, target, _complete_jsonl_prefix_size(source))
            else:
                shutil.copy2(source, target)
        blob = _pack_dir(
            staging,
            live=False,
            max_archive_bytes=max_archive_bytes,
            explicit_allowlist=True,
        )
    return blob


def _unpack_dir(blob: bytes, dst: Path) -> None:
    """Restore a gzip'd tar *blob* into *dst* (created fresh)."""
    with tarfile.open(fileobj=io.BytesIO(blob), mode="r:gz") as tar:
        members = tar.getmembers()
        for member in members:
            original_name = member.name
            name = original_name.replace("\\", "/")
            path = PurePosixPath(name)
            if (
                not name
                or path.is_absolute()
                or ".." in path.parts
                or PureWindowsPath(original_name).drive
                or member.issym()
                or member.islnk()
                or not (member.isfile() or member.isdir())
            ):
                raise ValueError(f"Unsafe snapshot archive member: {original_name!r}")
            member.name = name

        dst.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(
            dir=dst.parent, prefix=f"{dst.name}-restore-"
        ) as staging_name:
            staging = Path(staging_name)
            tar.extractall(staging, members=members, filter="data")
            if dst.exists():
                shutil.rmtree(dst)
            staging.replace(dst)


class SessionSnapshotStore:
    """Durable session-id -> workspace-snapshot store (StateStore, file fallback)."""

    def __init__(self, base_dir: Path) -> None:
        self._base = base_dir
        self._base.mkdir(parents=True, exist_ok=True)
        # Use the Foundry StateStore when an endpoint is available; otherwise
        # fall back to the local file store for the offline demo.
        self._use_state_store = bool(os.environ.get("FOUNDRY_PROJECT_ENDPOINT"))
        self._store: Any = None
        self._legacy_store: Any = None
        # ETag of each session's snapshot as this process last committed or
        # restored it: the precondition for its next commit.
        self._etags: dict[str, str] = {}

    @property
    def fenced(self) -> bool:
        """Whether commits are ETag-conditioned (shared, hosted storage)."""
        return self._use_state_store

    def committed_etag(self, session_id: str) -> str | None:
        """The snapshot ETag this process last committed or restored."""
        return self._etags.get(session_id)

    async def _state_store(self) -> Any:
        """Lazily resolve (or create) the Foundry StateStore for this agent."""
        if self._store is None:
            from azure.ai.agentserver.core.storage import (  # noqa: PLC0415
                FoundryStateStore,
            )

            self._store = await FoundryStateStore.get_or_create(
                _STORE_NAME,
                item_ttl_seconds=_ITEM_TTL_SECONDS,
            )
        return self._store

    async def _legacy_state_store(self) -> Any:
        """Bind the old store without creating it, solely for migration reads."""
        if self._legacy_store is None:
            from azure.ai.agentserver.core.storage import (  # noqa: PLC0415
                FoundryStateStore,
            )

            self._legacy_store = FoundryStateStore(_LEGACY_STORE_NAME)
        return self._legacy_store

    @staticmethod
    def _snapshot_selection(session_id: str, config_dir: Path) -> tuple[
        list[PurePosixPath],
        set[PurePosixPath],
        set[PurePosixPath],
        bytes | None,
        dict[PurePosixPath, bytes],
    ]:
        workspace_relative = PurePosixPath("session-state") / session_id
        workspace = config_dir.joinpath(*workspace_relative.parts)
        recovery = [
            PurePosixPath("session-store.db"),
            workspace_relative / "session.db",
        ]
        for relative in recovery:
            path = config_dir.joinpath(*relative.parts)
            if path.is_symlink() or not path.is_file():
                raise FileNotFoundError(
                    f"required Copilot recovery database is missing: {relative}"
                )

        conversation_candidates = [
            workspace_relative / "events.jsonl",
            workspace_relative / "workspace.yaml",
            workspace_relative / "checkpoints" / "index.md",
        ]
        selected = list(recovery)
        for path in conversation_candidates:
            candidate = config_dir.joinpath(*path.parts)
            if candidate.is_symlink():
                raise ValueError(f"Copilot recovery path is a symlink: {path}")
            if candidate.is_file():
                selected.append(path)
        plan_path = workspace_relative / "plan.md"
        plan_candidate = config_dir.joinpath(*plan_path.parts)
        if plan_candidate.is_symlink():
            raise ValueError(f"Copilot plan path is a symlink: {plan_path}")
        if plan_candidate.is_file():
            selected.append(plan_path)
        required_paths, declaration = _load_required_selection(workspace)
        required = [workspace_relative / path for path in required_paths]
        duplicates = set(selected).intersection(required)
        if duplicates:
            raise ValueError(
                "registered required continuation files duplicate core paths: "
                + ", ".join(sorted(path.as_posix() for path in duplicates))
            )
        selected.extend(required)
        frozen_files: dict[PurePosixPath, bytes] = {}
        if declaration is not None:
            declaration_relative = workspace_relative / _PIN_FILENAME
            if declaration_relative not in selected:
                selected.append(declaration_relative)
            frozen_files[declaration_relative] = declaration
        sqlite_paths = set(recovery)
        sqlite_paths.update(
            path for path in required if path.suffix in _SQLITE_SUFFIXES
        )
        # Only the CLI-owned event log is truncated to its last complete record;
        # declared continuation files are app-owned and must round-trip as-is.
        jsonl_paths = {workspace_relative / "events.jsonl"}
        return selected, sqlite_paths, jsonl_paths, declaration, frozen_files

    async def save(
        self,
        session_id: str,
        config_dir: Path,
        *,
        live: bool = False,
        may_commit: Any = None,
    ) -> None:
        """Atomically replace one required-only V2 snapshot.

        ``may_commit`` is rechecked after packing, which yields to the event
        loop. In shared storage the commit is conditioned on the ETag this
        process last committed or restored (create-only when it has none), so
        an execution that lost the session cannot overwrite its successor.

        :raises SnapshotOwnershipError: Ownership was lost while packing, or
            another execution committed first.
        """
        validate_session_id(session_id)
        if not config_dir.exists():
            raise FileNotFoundError(
                f"Copilot session directory not found: {config_dir}"
            )
        (
            selected,
            sqlite_paths,
            jsonl_paths,
            declaration,
            frozen_files,
        ) = self._snapshot_selection(session_id, config_dir)
        blob = await asyncio.to_thread(
            _pack_selected,
            config_dir,
            selected,
            sqlite_paths=sqlite_paths,
            jsonl_paths=jsonl_paths,
            frozen_files=frozen_files,
            live=live,
            max_archive_bytes=_MAX_ARCHIVE_BYTES,
        )

        workspace = config_dir / "session-state" / session_id
        declaration_path = workspace / _PIN_FILENAME
        if declaration_path.is_symlink() or (
            declaration_path.exists() and not declaration_path.is_file()
        ):
            raise RuntimeError(f"{_PIN_FILENAME} changed to an invalid file")
        current_declaration = (
            declaration_path.read_bytes() if declaration_path.exists() else None
        )
        if current_declaration != declaration:
            raise RuntimeError(
                f"{_PIN_FILENAME} changed while the snapshot was being committed"
            )
        if may_commit is not None and not may_commit():
            raise SnapshotOwnershipError(
                "session ownership was lost while the snapshot was packed"
            )
        if self._use_state_store:
            from azure.ai.agentserver.core.storage import (  # noqa: PLC0415
                FoundryStorageConflictError,
                FoundryStoragePreconditionError,
            )

            value = {"tar_gz_b64": base64.b64encode(blob).decode("ascii")}
            serialized_size = len(
                json.dumps(value, separators=(",", ":")).encode("utf-8")
            )
            if serialized_size > _MAX_STATE_VALUE_BYTES:
                raise _snapshot_too_large_error()
            store = await self._state_store()
            etag = self._etags.get(session_id)
            write_id = new_write_id()
            tags = {"write_id": write_id}
            try:
                if etag is None:
                    ref = await store.create_item(session_id, value, tags=tags)
                else:
                    ref = await store.set_item(
                        session_id, value, tags=tags, if_match=etag
                    )
                committed = ref.etag
            except (FoundryStorageConflictError, FoundryStoragePreconditionError) as exc:
                committed = await landed_etag(store, session_id, write_id)
                if committed is None:
                    self._etags.pop(session_id, None)
                    raise SnapshotOwnershipError(
                        "another execution committed this session's snapshot"
                    ) from exc
            self._etags[session_id] = committed
            logger.info(
                "Saved required-only Copilot snapshot to StateStore "
                "(%d archive bytes, %d serialized bytes) for %s",
                len(blob),
                serialized_size,
                session_id,
            )
            return

        target = self._path(session_id)
        fd, tmp = tempfile.mkstemp(
            dir=str(self._base),
            prefix=f"{session_storage_key(session_id)}_",
            suffix=".tgz",
        )
        try:
            with open(fd, "wb") as handle:
                handle.write(blob)
            Path(tmp).replace(target)
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise

    async def restore(
        self, session_id: str, config_dir: Path, *, include_legacy: bool = True
    ) -> bool:
        """Restore the snapshot for *session_id* into *config_dir*.

        Returns True if a snapshot was found and restored, else False (a fresh
        session should be created). ``include_legacy=False`` ignores pre-hash
        snapshots, for a caller that already holds a local copy at least as
        new as any of them.
        """
        validate_session_id(session_id)
        blob: bytes | None = None
        restored_etag: str | None = None
        if self._use_state_store:
            store = await self._state_store()
            item = await store.get_item(session_id)
            if item is not None:
                restored_etag = item.etag
            elif include_legacy:
                from azure.ai.agentserver.core.storage import (  # noqa: PLC0415
                    FoundryStorageNotFoundError,
                )

                # The legacy store is a separate store keyed by the raw id, so
                # its names cannot collide with the current store's.
                legacy = await self._legacy_state_store()
                try:
                    item = await legacy.get_item(session_id)
                except FoundryStorageNotFoundError:
                    item = None
            if item is not None:
                encoded = (item.value or {}).get("tar_gz_b64")
                if encoded:
                    blob = base64.b64decode(encoded)
        else:
            path = self._path(session_id)
            if path.exists():
                blob = path.read_bytes()
            elif include_legacy:
                blob = self._read_owned_legacy(session_id)

        if blob is None:
            return False
        _unpack_dir(blob, config_dir)
        # Only a copy that is actually on disk may vouch for later commits.
        if restored_etag is not None:
            self._etags[session_id] = restored_etag
        logger.info(
            "Restored Copilot session snapshot (%d bytes) for %s", len(blob), session_id
        )
        return True

    async def delete(self, session_id: str) -> None:
        """Remove the snapshot for *session_id* if present; no-op otherwise."""
        validate_session_id(session_id)
        if self._use_state_store:
            from azure.ai.agentserver.core.storage import (  # noqa: PLC0415
                FoundryStorageNotFoundError,
            )

            store = await self._state_store()
            try:
                await store.delete_item(session_id)
            except FoundryStorageNotFoundError:
                pass
            self._etags.pop(session_id, None)
            return

        path = self._path(session_id)
        if path.exists():
            path.unlink()
        if self._read_owned_legacy(session_id) is not None:
            self._legacy_path(session_id).unlink(missing_ok=True)

    def _path(self, session_id: str) -> Path:
        return self._base / f"{session_storage_key(session_id)}.tgz"

    def _legacy_path(self, session_id: str) -> Path:
        """Return the pre-hash filename for migration of already-valid ids."""
        return self._base / f"{session_id}.tgz"

    def _read_owned_legacy(self, session_id: str) -> bytes | None:
        """Read the pre-hash snapshot file, if it is this session's own.

        For an id shaped like a storage key, the legacy name is another
        session's current file, so the archive must prove its owner.
        """
        path = self._legacy_path(session_id)
        if not path.is_file():
            return None
        blob = path.read_bytes()
        if legacy_name_is_ambiguous(session_id) and not archive_belongs_to(
            blob, session_id
        ):
            return None
        return blob

    async def aclose(self) -> None:
        """Close any StateStore clients created by this snapshot store."""
        for store in (self._store, self._legacy_store):
            if store is not None:
                await store.aclose()
        self._store = None
        self._legacy_store = None


class InvocationStatusStore:
    """Durable invocation-id -> polling status store.

    Each request claims its invocation id atomically before creating a stream
    or starting work, so concurrent requests can never share one id's replay
    stream or status record, whichever session or replica serves them.
    """

    def __init__(self, base_dir: Path) -> None:
        self._base = base_dir
        self._base.mkdir(parents=True, exist_ok=True)
        self._claims = self._base / "claims"
        self._claims.mkdir(exist_ok=True)
        self._use_state_store = bool(os.environ.get("FOUNDRY_PROJECT_ENDPOINT"))
        self._store: Any = None
        self._claim_store: Any = None

    async def _state_store(self) -> Any:
        if self._store is None:
            from azure.ai.agentserver.core.storage import (  # noqa: PLC0415
                FoundryStateStore,
            )

            self._store = await FoundryStateStore.get_or_create(
                _INVOCATION_STORE_NAME,
                item_ttl_seconds=_INVOCATION_TTL_SECONDS,
            )
        return self._store

    async def _claims_state_store(self) -> Any:
        if self._claim_store is None:
            from azure.ai.agentserver.core.storage import (  # noqa: PLC0415
                FoundryStateStore,
            )

            self._claim_store = await FoundryStateStore.get_or_create(
                _INVOCATION_CLAIM_STORE_NAME,
                item_ttl_seconds=_INVOCATION_TTL_SECONDS,
            )
        return self._claim_store

    async def claim(self, invocation_id: str, owner: dict[str, Any]) -> None:
        """Reserve ``invocation_id``; raise if another request already holds it."""
        if self._use_state_store:
            from azure.ai.agentserver.core.storage import (  # noqa: PLC0415
                FoundryStorageConflictError,
            )

            try:
                await (await self._claims_state_store()).create_item(
                    invocation_id, owner
                )
            except FoundryStorageConflictError as exc:
                raise InvocationIdConflictError(invocation_id) from exc
            return
        try:
            fd = os.open(
                self._claim_path(invocation_id), os.O_CREAT | os.O_EXCL | os.O_WRONLY
            )
        except FileExistsError as exc:
            raise InvocationIdConflictError(invocation_id) from exc
        with open(fd, "w", encoding="utf-8") as handle:
            json.dump(owner, handle)

    async def release_claim(self, invocation_id: str) -> None:
        """Free a claim whose request neither delivered nor started anything."""
        if self._use_state_store:
            from azure.ai.agentserver.core.storage import (  # noqa: PLC0415
                FoundryStorageNotFoundError,
            )

            try:
                await (await self._claims_state_store()).delete_item(invocation_id)
            except FoundryStorageNotFoundError:
                pass
            return
        self._claim_path(invocation_id).unlink(missing_ok=True)

    def _claim_path(self, invocation_id: str) -> Path:
        key = hashlib.sha256(invocation_id.encode("utf-8")).hexdigest()
        return self._claims / f"{key}.json"

    async def get(self, invocation_id: str) -> dict[str, Any] | None:
        if self._use_state_store:
            item = await (await self._state_store()).get_item(invocation_id)
            return (
                dict(item.value)
                if item is not None and isinstance(item.value, dict)
                else None
            )
        path = self._path(invocation_id)
        if not path.exists():
            return None
        value = json.loads(path.read_text(encoding="utf-8"))
        return dict(value) if isinstance(value, dict) else None

    async def put(
        self,
        invocation_id: str,
        *,
        task_id: str,
        framework_input_id: str,
        status: str,
        task_status: str,
        payload: Any = None,
    ) -> None:
        value = {
            "task_id": task_id,
            "invocation_id": invocation_id,
            "framework_input_id": framework_input_id,
            "status": status,
            "task_status": task_status,
            "payload": payload,
        }
        if self._use_state_store:
            await (await self._state_store()).set_item(invocation_id, value)
            return
        await self._write_local(invocation_id, value)

    async def put_if_status(
        self,
        invocation_id: str,
        expected_status: str,
        *,
        task_id: str,
        framework_input_id: str,
        status: str,
        task_status: str,
        payload: Any = None,
    ) -> bool:
        """Replace the record only while its status is still ``expected_status``.

        :return: ``False`` when the record is missing or another writer changed
            it first; nothing is written then.
        """
        value = {
            "task_id": task_id,
            "invocation_id": invocation_id,
            "framework_input_id": framework_input_id,
            "status": status,
            "task_status": task_status,
            "payload": payload,
        }
        if self._use_state_store:
            from azure.ai.agentserver.core.storage import (  # noqa: PLC0415
                FoundryStoragePreconditionError,
            )

            store = await self._state_store()
            item = await store.get_item(invocation_id)
            if (
                item is None
                or not isinstance(item.value, dict)
                or item.value.get("status") != expected_status
            ):
                return False
            try:
                await store.set_item(invocation_id, value, if_match=item.etag)
            except FoundryStoragePreconditionError:
                return False
            return True
        # Local storage serves one process; the read and the write below do not
        # yield to the event loop in between.
        path = self._path(invocation_id)
        current = (
            json.loads(path.read_text(encoding="utf-8")) if path.exists() else None
        )
        if not isinstance(current, dict) or current.get("status") != expected_status:
            return False
        await self._write_local(invocation_id, value)
        return True

    async def _write_local(self, invocation_id: str, value: dict[str, Any]) -> None:
        target = self._path(invocation_id)
        fd, tmp = tempfile.mkstemp(
            dir=str(self._base),
            prefix=f"{hashlib.sha256(invocation_id.encode()).hexdigest()}_",
            suffix=".tmp",
        )
        try:
            with open(fd, "w", encoding="utf-8") as handle:
                json.dump(value, handle)
            Path(tmp).replace(target)
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise

    def _path(self, invocation_id: str) -> Path:
        key = hashlib.sha256(invocation_id.encode("utf-8")).hexdigest()
        return self._base / f"{key}.json"
