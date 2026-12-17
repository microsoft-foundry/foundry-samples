# Copyright (c) Microsoft. All rights reserved.

"""Memory-snapshot hooks for application-owned state.

``before_snapshot`` releases files and clients before capture. ``after_restore``
reseeds user-space randomness first, then rebuilds every released resource.
Both are retry-safe and report sanitized errors only.
"""

import asyncio
import contextlib
import logging
import os
import random
import secrets
import ssl
import time
from collections.abc import Callable
from typing import Any

from azure.ai.agentserver.core import AgentSessionContext, flush_spans_async
from cryptography.hazmat.bindings.openssl.binding import Binding
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey
from opentelemetry import trace
from opentelemetry._logs import get_logger_provider
from opentelemetry.trace import Span, Status, StatusCode

from resources import Phase, ReleaseError, Resources, is_under_home, short_hash

logger = logging.getLogger(__name__)
tracer = trace.get_tracer(__name__)

FLUSH_TIMEOUT_MS = 2000


class HookError(RuntimeError):
    """Sanitized hook failure: names the hook, step, and exception type only."""


def reseed() -> None:
    """Give this restored process its own user-space randomness."""
    random.seed(os.urandom(32))
    ssl.RAND_add(os.urandom(32), 32.0)
    seed = os.urandom(32)
    Binding().lib.RAND_add(seed, len(seed), 32.0)  # cryptography bundles its own OpenSSL
    # Recreate any module-owned random.Random() instances here as well.


def fingerprints(span: Span) -> dict[str, str | None]:
    """Non-secret digests that differ between restored sessions only when reseeding works."""
    span_context = span.get_span_context()
    return {
        "random": short_hash(random.getrandbits(128).to_bytes(16)),
        "ssl": short_hash(ssl.RAND_bytes(16)),
        "x25519": short_hash(X25519PrivateKey.generate().public_key().public_bytes_raw()),
        "span": short_hash(span_context.span_id.to_bytes(8)) if span_context.is_valid else None,
    }


async def before_snapshot(resources: Resources) -> None:
    hook = "before_snapshot"
    resources.phase = Phase.BUSY
    started = time.perf_counter()
    span = tracer.start_span(f"snapshot.{hook}")
    error: str | None = None
    try:
        with trace.use_span(span, end_on_exit=False, record_exception=False, set_status_on_exception=False):
            try:
                _release(span, hook, resources)
                _step(span, hook, "check_cwd", _check_cwd)
                resources.phase = Phase.RELEASED
            except HookError as exc:
                error = str(exc)
                raise
            finally:
                _finish(span, hook, resources, started, error, {})
    finally:
        await flush_telemetry()


async def after_restore(resources: Resources, context: AgentSessionContext) -> None:
    hook = "after_restore"
    try:
        reseed()
    except Exception as exc:  # noqa: BLE001 - sanitized below
        resources.phase = Phase.BUSY
        error = f"{hook}:reseed:{type(exc).__name__}"
        # No span here: span IDs come from the generator that failed to reseed.
        logger.info("snapshot.%s outcome=failed error=%s", hook, error)
        raise HookError(error) from None
    resources.phase = Phase.BUSY
    resources.instance_id = secrets.token_hex(8)
    started = time.perf_counter()
    span = tracer.start_span(f"snapshot.{hook}")
    span.set_attribute("microsoft.session.id", context.session_id)
    error: str | None = None
    with trace.use_span(span, end_on_exit=False, record_exception=False, set_status_on_exception=False):
        try:
            resources.fingerprints = _step(span, hook, "fingerprints", lambda: fingerprints(span))
            _release(span, hook, resources)
            _step(span, hook, "open_notes_db", resources.open_notes_db)
            _step(span, hook, "open_clients", resources.open_clients)
            _step(
                span, hook, "mark_restored", lambda: resources.mark_restored(context.restore_id, resources.clock())
            )
        except HookError as exc:
            error = str(exc)
            raise
        finally:
            details = {"overrides": len(context.session_env_overrides)}
            _finish(span, hook, resources, started, error, details)
    # Ready only once the whole hook has succeeded.
    resources.phase = Phase.READY


async def flush_telemetry() -> None:
    """Best-effort export of buffered spans and logs before capture; never fails the hook.

    Only `before_snapshot` calls this, so buffered telemetry isn't frozen into the snapshot. The SDK doesn't enforce
    `FLUSH_TIMEOUT_MS`, and the exporter retries, so a slow endpoint can make this take much longer. The flush is
    awaited, never cancelled, so no export is running when the process is frozen. `after_restore` doesn't flush: it
    stays local, and its telemetry is exported on the SDK's normal schedule.
    """
    with contextlib.suppress(Exception):
        await flush_spans_async(timeout_millis=FLUSH_TIMEOUT_MS)
    force_flush = getattr(get_logger_provider(), "force_flush", None)
    if force_flush is not None:
        with contextlib.suppress(Exception):
            await asyncio.to_thread(force_flush, timeout_millis=FLUSH_TIMEOUT_MS)


def _check_cwd() -> None:
    if is_under_home(os.getcwd()):
        raise RuntimeError("working directory is under HOME")


def _release(span: Span, hook: str, resources: Resources) -> None:
    def record(step: str, duration_ms: float, outcome: str) -> None:
        _add_step_event(span, step, duration_ms, outcome)

    try:
        resources.release_all(on_step=record)
    except ReleaseError as exc:
        raise HookError(f"{hook}:{exc}") from None


def _step(span: Span, hook: str, step: str, action: Callable[[], Any]) -> Any:
    started = time.perf_counter()
    try:
        result = action()
    except Exception as exc:  # noqa: BLE001 - sanitized below
        _add_step_event(span, step, (time.perf_counter() - started) * 1000, "failed", type(exc).__name__)
        raise HookError(f"{hook}:{step}:{type(exc).__name__}") from None
    _add_step_event(span, step, (time.perf_counter() - started) * 1000, "ok")
    return result


def _add_step_event(span: Span, step: str, duration_ms: float, outcome: str, error_type: str = "") -> None:
    attributes = {"step": step, "duration_ms": round(duration_ms, 3), "outcome": outcome}
    if error_type:
        attributes["error.type"] = error_type
    span.add_event("snapshot.step", attributes)


def _finish(
    span: Span, hook: str, resources: Resources, started: float, error: str | None, details: dict[str, Any]
) -> None:
    outcome = "failed" if error else "ok"
    duration_ms = round((time.perf_counter() - started) * 1000, 3)
    span.set_attributes(
        {
            "snapshot.outcome": outcome,
            "snapshot.duration_ms": duration_ms,
            "snapshot.instance_id": resources.instance_id,
            **({"snapshot.restore": resources.restore_hash} if resources.restore_hash else {}),
            **({"snapshot.age_s": resources.snapshot_age_s} if resources.snapshot_age_s is not None else {}),
            **{f"snapshot.fingerprint.{name}": value for name, value in resources.fingerprints.items() if value},
        }
    )
    if error:
        span.set_status(Status(StatusCode.ERROR, error))
    span.end()
    extra = "".join(f" {key}={value}" for key, value in details.items())
    logger.info(
        "snapshot.%s outcome=%s duration_ms=%s instance=%s%s", hook, outcome, duration_ms, resources.instance_id, extra
    )
