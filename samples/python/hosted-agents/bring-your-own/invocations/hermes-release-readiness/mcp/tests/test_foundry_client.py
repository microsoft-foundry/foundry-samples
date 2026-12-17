from types import SimpleNamespace

import httpx
import pytest

from foundry_client import FoundryClient


class Credential:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        return None

    async def get_token(self, scope):
        assert scope == "https://ai.azure.com/.default"
        return SimpleNamespace(token="test-token")


def make_client(handler):
    return FoundryClient(
        "https://resource.services.ai.azure.com/api/projects/project",
        "hermes-release-readiness",
        "release-session",
        credential_factory=Credential,
        http_client_factory=lambda: httpx.AsyncClient(
            transport=httpx.MockTransport(handler)
        ),
    )


@pytest.mark.asyncio
async def test_submit_sends_authenticated_invocations_request_and_returns_handles():
    async def handler(request):
        assert request.method == "POST"
        assert request.url.path.endswith("/agents/hermes-release-readiness/endpoint/protocols/invocations")
        assert request.url.params["api-version"] == "v1"
        assert request.url.params["agent_session_id"] == "release-session"
        assert request.headers["authorization"] == "Bearer test-token"
        assert request.read().decode().find('"request_id":"release-42"') >= 0
        return httpx.Response(
            202,
            json={
                "status": "pending",
                "job_id": "review-123",
                "invocation_id": "inv-456",
                "session_id": "release-session",
            },
        )

    result = await make_client(handler).submit_release_review(
        "release-42", "release", "changes", "tests", "", ""
    )
    assert result["status"] == "pending"
    assert result["job_id"] == "review-123"
    assert result["invocation_id"] == "inv-456"


@pytest.mark.parametrize(
    ("status", "terminal_field", "terminal_value"),
    [
        ("completed", "draft", "Draft for human review - not an approval."),
        ("failed", "error", "The release draft could not be prepared."),
    ],
)
@pytest.mark.asyncio
async def test_submit_retry_returns_terminal_result(status, terminal_field, terminal_value):
    async def handler(_request):
        return httpx.Response(
            202,
            json={
                "status": status,
                "job_id": "review-123",
                "invocation_id": "inv-456",
                "session_id": "release-session",
                terminal_field: terminal_value,
            },
        )

    result = await make_client(handler).submit_release_review(
        "release-42", "release", "changes", "tests", "", ""
    )
    assert result["status"] == status
    assert result[terminal_field] == terminal_value


@pytest.mark.parametrize(
    ("status", "missing_field"),
    [("completed", "draft"), ("failed", "error")],
)
@pytest.mark.asyncio
async def test_submit_rejects_terminal_response_without_result(status, missing_field):
    async def handler(_request):
        return httpx.Response(
            202,
            json={
                "status": status,
                "job_id": "review-123",
                "invocation_id": "inv-456",
                "session_id": "release-session",
            },
        )

    with pytest.raises(RuntimeError, match="invalid release-review response"):
        await make_client(handler).submit_release_review(
            "release-42", "release", "changes", "tests", "", ""
        )


@pytest.mark.asyncio
async def test_status_requires_a_matching_invocation_and_returns_draft():
    async def handler(request):
        assert request.method == "GET"
        assert request.url.path.endswith("/invocations/inv-456")
        return httpx.Response(
            200,
            json={
                "status": "completed",
                "job_id": "review-123",
                "invocation_id": "inv-456",
                "session_id": "release-session",
                "draft": "Draft for human review - not an approval.",
            },
        )

    result = await make_client(handler).get_release_review("inv-456")
    assert result["draft"].startswith("Draft for human review")


@pytest.mark.asyncio
async def test_malformed_foundry_response_is_not_returned_as_success():
    async def handler(_request):
        return httpx.Response(
            200,
            json={
                "status": "completed",
                "job_id": "review-123",
                "invocation_id": "inv-456",
                "session_id": "another-session",
                "draft": "A draft.",
            },
        )

    with pytest.raises(RuntimeError, match="invalid release-review response"):
        await make_client(handler).get_release_review("inv-456")


def test_project_endpoint_must_be_https_and_session_must_be_configured():
    with pytest.raises(ValueError, match="HTTPS project URL"):
        FoundryClient("http://resource/project", "agent", "session")
    with pytest.raises(ValueError, match="SESSION_ID"):
        FoundryClient(
            "https://resource.services.ai.azure.com/api/projects/project",
            "agent",
            "",
        )
