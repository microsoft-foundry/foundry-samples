# Copyright (c) Microsoft. All rights reserved.

"""Without memory snapshots the hooks never run, and the agent still serves every command."""

import asyncio
import json

from conftest import ask, http

from main import STATUS_MARKER


def test_responses_work_when_hooks_are_never_called(agent):
    async def scenario():
        async with http(agent.app) as client:
            return [
                await ask(client, text)
                for text in ("status", "note: hello", "notes", "How do I reset a forgotten password?")
            ]

    status, saved, notes, answer = asyncio.run(scenario())
    first_line, marker = status.splitlines()
    assert marker == STATUS_MARKER
    assert json.loads(first_line)["restored"] is False
    assert saved == "NOTE-SAVED 1"
    assert notes == "hello"
    assert answer.endswith("[source: KB-01]")
    assert agent.clients.openai[-1].requests[0]["model"] == "test-model"
