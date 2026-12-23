"""Prevent redelivered Teams Activities from repeating work-item changes.
Reuse saved replies by Activity ID and fingerprint; reject conflicting/in-flight
requests. Bounded process-local state cannot protect across restarts or instances.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, replace
from typing import Literal
import uuid

from .models import MAX_BOARD_URL_LENGTH, Caller, Reply, digest

OperationStatus = Literal["processing", "confirmed", "failed", "uncertain", "done"]


class IdempotencyError(RuntimeError):
    pass


class ReadCapacity(IdempotencyError):
    pass


@dataclass(frozen=True)
class Operation:
    fingerprint: str
    token: str
    status: OperationStatus = "processing"
    reply: Reply | None = None
    target_url: str | None = None

    def snapshot(self) -> Operation:
        return replace(self, reply=self.reply.model_copy(deep=True) if self.reply is not None else None)


class IdempotencyStore:
    MAX_OPERATIONS = 128
    MAX_DOCUMENTS = 128

    def __init__(self) -> None:
        self._records: dict[str, dict[str, Operation]] = {}
        self._lock = asyncio.Lock()

    def _replace(self, caller: Caller, operation: Operation) -> None:
        key = caller.binding()
        current = self._records.get(key, {})
        candidate = {**current, caller.operation: operation.snapshot()}
        if caller.operation not in current and len(current) >= self.MAX_OPERATIONS:
            oldest = next((identifier for identifier, value in current.items() if value.status != "processing"), None)
            if oldest is None:
                raise IdempotencyError("Another operation is in flight; existing records were preserved.")
            del candidate[oldest]
        if key not in self._records and len(self._records) >= self.MAX_DOCUMENTS:
            oldest = next((binding for binding, records in self._records.items()
                           if not any(value.status == "processing" for value in records.values())), None)
            if oldest is None:
                raise ReadCapacity("I can't make changes right now. You can still ask me to read the board.")
            del self._records[oldest]
        self._records.pop(key, None)
        self._records[key] = candidate

    def _owned(self, caller: Caller, token: str, status: OperationStatus = "processing") -> Operation:
        value = self._records.get(caller.binding(), {}).get(caller.operation)
        if value is None or value.token != token or value.status != status:
            raise IdempotencyError("The request owner no longer matches.")
        return value

    async def begin(self, caller: Caller, message: str) -> tuple[Operation, bool]:
        async with self._lock:
            key = caller.binding()
            if key in self._records:
                self._records[key] = self._records.pop(key)
            records = self._records.get(key, {})
            fingerprint = digest(message)
            existing = records.get(caller.operation)
            if existing is not None:
                if existing.fingerprint != fingerprint:
                    raise IdempotencyError("The Activity ID was reused for different content.")
                return existing.snapshot(), False
            if any(value.status == "processing" for value in records.values()):
                raise IdempotencyError("Another operation is in flight or needs reconciliation. No automatic retry is safe.")
            value = Operation(fingerprint, uuid.uuid4().hex)
            self._replace(caller, value)
            return value, True

    async def attribute(self, caller: Caller, token: str, target_url: str) -> None:
        if not target_url or len(target_url) > MAX_BOARD_URL_LENGTH:
            raise IdempotencyError("The validated target attribution is missing or oversized.")
        async with self._lock:
            value = self._owned(caller, token)
            if value.target_url is not None and value.target_url != target_url:
                raise IdempotencyError("An operation cannot change its captured target.")
            self._replace(caller, replace(value, target_url=target_url))

    async def complete(self, caller: Caller, token: str, reply: Reply, *, status: OperationStatus = "done") -> None:
        if status not in {"done", "failed", "confirmed", "uncertain"}:
            raise IdempotencyError("This result cannot complete the operation; existing records were preserved.")
        async with self._lock:
            value = self._owned(caller, token)
            if len(reply.text.encode("utf-8")) > 24000:
                raise IdempotencyError("The reply exceeds its size limit; no result was replaced.")
            self._replace(caller, replace(value, status=status, reply=reply))

    async def observe_uncertain(self, caller: Caller, token: str, expected: Reply, reply: Reply) -> Reply:
        if not reply.text or len(reply.text.encode("utf-8")) > 24000 or reply.effect != "unknown":
            raise IdempotencyError("The updated reply is missing, oversized or changes the outcome.")
        async with self._lock:
            value = self._owned(caller, token, "uncertain")
            if value.reply != expected or expected.effect != "unknown":
                raise IdempotencyError("Only the owned unchanged uncertainty may record an observation.")
            self._replace(caller, replace(value, reply=reply))
            return reply

    async def settle_processing(self, caller: Caller, token: str, reply: Reply) -> None:
        async with self._lock:
            try:
                value = self._owned(caller, token)
            except IdempotencyError:
                return
            self._replace(caller, replace(value, reply=reply,
                status="uncertain" if reply.effect == "unknown" else "failed"))
