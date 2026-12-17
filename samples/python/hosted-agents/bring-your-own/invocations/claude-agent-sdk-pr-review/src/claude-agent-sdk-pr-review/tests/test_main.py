import importlib
import os
import sys
from unittest.mock import patch

import httpx
import pytest
import pytest_asyncio
from azure.ai.agentserver.invocations import InvocationAgentServerHost

import github_client


@pytest.fixture
def main(monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", "ghp_secret")
    monkeypatch.setenv("ANTHROPIC_MODEL", "claude-test")
    monkeypatch.setenv("FOUNDRY_PROJECT_ENDPOINT", "https://my-res.services.ai.azure.com/api/projects/p")
    monkeypatch.delenv("ANTHROPIC_FOUNDRY_BASE_URL", raising=False)
    sys.modules.pop("main", None)
    with patch("azure.ai.agentserver.invocations.InvocationAgentServerHost",
               lambda: InvocationAgentServerHost(configure_observability=None)):
        module = importlib.import_module("main")
    yield module
    sys.modules.pop("main", None)


@pytest_asyncio.fixture
async def client(main):
    async with main.app.router.lifespan_context(main.app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app), base_url="http://agent") as c:
            yield c


def test_startup_hides_github_token_from_claude_subprocess_and_derives_foundry_url(main):
    assert main.GITHUB_TOKEN == "ghp_secret"
    assert "GITHUB_TOKEN" not in os.environ
    assert os.environ["ANTHROPIC_FOUNDRY_BASE_URL"] == "https://my-res.services.ai.azure.com/anthropic"


async def test_invalid_request_returns_400(client):
    response = await client.post("/invocations", content=b'{"repository":"o/r"}')

    assert response.status_code == 400
    assert response.json()["error"]["code"] == "invalid_request"


async def test_github_failure_is_streamed_as_sse_error_before_claude_starts(main, client, monkeypatch):
    seen = []

    def github(request):
        seen.append(request)
        return httpx.Response(404)

    monkeypatch.setattr(main, "make_http_client",
                        lambda token: github_client.make_http_client(token, httpx.MockTransport(github)))
    monkeypatch.setattr(main, "ClaudeSDKClient", lambda **_: pytest.fail("Claude must not start"))

    response = await client.post("/invocations", json={"repository": "o/r", "pull_number": 7})

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/event-stream")
    assert response.text.startswith("event: error\n")
    assert '"github_not_found"' in response.text
    assert seen[0].headers["Authorization"] == "Bearer ghp_secret"
