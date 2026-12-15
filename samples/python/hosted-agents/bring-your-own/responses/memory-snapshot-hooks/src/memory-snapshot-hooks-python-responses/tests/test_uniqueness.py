# Copyright (c) Microsoft. All rights reserved.

"""Restored processes start from identical memory; reseeding must make them diverge."""

import asyncio
import random
from types import SimpleNamespace

from azure.ai.agentserver.core import AgentSessionContext
from conftest import SESSION_ID
from cryptography.hazmat.bindings.openssl.binding import Binding

import hooks


def restore_from(state, resources, restore_id: str) -> tuple[int, dict]:
    random.setstate(state)
    asyncio.run(hooks.after_restore(resources, AgentSessionContext(SESSION_ID, restore_id)))
    return random.getrandbits(64), dict(resources.fingerprints)


def test_reseed_gives_each_restore_unique_randomness(agent):
    state = random.getstate()
    (first_output, first), (second_output, second) = (
        restore_from(state, agent.resources, restore_id) for restore_id in ("restore-1", "restore-2")
    )
    assert first_output != second_output
    # ssl and x25519 always differ within one test process, so only these two prove the reseed here.
    for name in ("random", "span"):
        assert first[name] and first[name] != second[name], name


def test_reseed_feeds_both_openssl_generators(monkeypatch):
    calls = []

    class Lib:
        @staticmethod
        def RAND_add(seed, size, entropy):  # noqa: N802 - OpenSSL name
            calls.append(("cryptography", size, entropy))

    monkeypatch.setattr(hooks.ssl, "RAND_add", lambda seed, entropy: calls.append(("ssl", len(seed), entropy)))
    monkeypatch.setattr(hooks, "Binding", lambda: SimpleNamespace(lib=Lib))
    hooks.reseed()
    assert calls == [("ssl", 32, 32.0), ("cryptography", 32, 32.0)]


def test_without_reseed_restores_repeat_random_output(agent, monkeypatch):
    monkeypatch.setattr(hooks, "reseed", lambda: None)
    state = random.getstate()
    (first_output, first), (second_output, second) = (
        restore_from(state, agent.resources, restore_id) for restore_id in ("restore-1", "restore-2")
    )
    assert first_output == second_output
    assert first["random"] == second["random"]


def test_reseed_runs_before_the_restore_span_starts(agent, monkeypatch):
    calls = []
    real_reseed, real_tracer = hooks.reseed, hooks.tracer

    class TracerSpy:
        def start_span(self, name, *args, **kwargs):
            calls.append(name)
            return real_tracer.start_span(name, *args, **kwargs)

    def reseed_spy():
        calls.append("reseed")
        real_reseed()

    monkeypatch.setattr(hooks, "reseed", reseed_spy)
    monkeypatch.setattr(hooks, "tracer", TracerSpy())
    asyncio.run(hooks.after_restore(agent.resources, AgentSessionContext(SESSION_ID, "restore-1")))
    assert calls == ["reseed", "snapshot.after_restore"]


def test_cryptography_exposes_the_openssl_reseed_function():
    assert hasattr(Binding().lib, "RAND_add")
