import asyncio
from types import SimpleNamespace
from unittest.mock import patch

import httpx
import pytest
import pytest_asyncio
from azure.ai.agentserver.core.tasks import TaskContext
from azure.ai.agentserver.invocations import InvocationAgentServerHost

with patch(
    "azure.ai.agentserver.invocations.InvocationAgentServerHost",
    lambda: InvocationAgentServerHost(configure_observability=None),
):
    import main


@pytest_asyncio.fixture
async def client(monkeypatch, tmp_path):
    monkeypatch.setenv("AGENTSERVER_STATE_ROOT", str(tmp_path))
    monkeypatch.delenv("FOUNDRY_HOSTING_ENVIRONMENT", raising=False)
    async with main.app.router.lifespan_context(main.app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=main.app), base_url="http://agent"
        ) as test_client:
            yield test_client
        if main._observers:
            await asyncio.gather(*list(main._observers))


def release_payload(request_id="release-42-rev1"):
    return {
        "request_id": request_id,
        "release_name": "checkout-api 4.2",
        "change_summary": "Moves checkout traffic to the new payment adapter.",
        "verification_evidence": "Unit tests pass; canary p95 is 240 ms.",
        "known_risks": "The rollback owner is not confirmed.",
        "rollback_plan": "Restore the previous adapter routing if error rate exceeds 2%.",
    }


async def test_retries_share_one_job_and_each_invocation_can_retrieve_the_draft(
    client, monkeypatch
):
    started, release = asyncio.Event(), asyncio.Event()
    calls = []

    async def make_review(ctx):
        assert ctx.input["call_id"] == "foundry-call-123"
        calls.append(ctx.input["release"])
        started.set()
        await release.wait()
        return "Draft for human review - not an approval.\n\nChange summary: checkout adapter update."

    monkeypatch.setattr(main, "make_review", make_review)
    params = {"agent_session_id": "release-session"}
    body = release_payload()
    try:
        first = await client.post(
            "/invocations",
            params=params,
            json=body,
            headers={"x-agent-foundry-call-id": "foundry-call-123"},
        )
        assert first.status_code == 202
        await asyncio.wait_for(started.wait(), timeout=10)

        retry = await client.post("/invocations", params=params, json=body)
        first_data, retry_data = first.json(), retry.json()
        assert first_data["job_id"] == retry_data["job_id"]
        assert first_data["invocation_id"] != retry_data["invocation_id"]

        conflict = await client.post(
            "/invocations", params=params, json={**body, "known_risks": "New evidence."}
        )
        assert conflict.status_code == 409
        other_session = await client.get(
            f"/invocations/{first_data['invocation_id']}",
            params={"agent_session_id": "another-session"},
        )
        assert other_session.status_code == 404

        release.set()
        if main._observers:
            await asyncio.wait_for(asyncio.gather(*list(main._observers)), timeout=10)
        for data in (first_data, retry_data):
            completed = await client.get(
                f"/invocations/{data['invocation_id']}", params=params
            )
            assert completed.status_code == 200
            assert completed.json()["status"] == "completed"
            assert completed.json()["draft"].startswith(
                "Draft for human review - not an approval."
            )
        completed_retry = await client.post("/invocations", params=params, json=body)
        completed_retry_data = completed_retry.json()
        assert completed_retry_data["status"] == "completed"
        assert completed_retry_data["job_id"] == first_data["job_id"]
        assert completed_retry_data["draft"].startswith(
            "Draft for human review - not an approval."
        )
        assert len(calls) == 1
    finally:
        release.set()


@pytest.mark.parametrize(
    "body",
    [
        [],
        {**release_payload(), "request_id": "bad request id"},
        {**release_payload(), "release_name": ""},
        {**release_payload(), "verification_evidence": "x" * (main.MAX_INPUT_LENGTH + 1)},
    ],
)
async def test_invalid_release_evidence_is_rejected(client, body):
    response = await client.post(
        "/invocations",
        params={"agent_session_id": "invalid-session"},
        json=body,
    )
    assert response.status_code == 400


async def test_malformed_json_is_rejected(client):
    response = await client.post(
        "/invocations?agent_session_id=invalid-session",
        content=b"not-json",
        headers={"content-type": "application/json"},
    )
    assert response.status_code == 400


async def test_hosted_session_mismatch_is_rejected(client, monkeypatch):
    monkeypatch.setenv("FOUNDRY_HOSTING_ENVIRONMENT", "hosted")
    monkeypatch.setenv("FOUNDRY_AGENT_SESSION_ID", "actual-session")
    response = await client.post(
        "/invocations",
        params={"agent_session_id": "other-session"},
        json=release_payload(),
    )
    assert response.status_code == 400


async def test_model_failure_is_visible_as_failed_status(client, monkeypatch):
    async def fail(_ctx):
        raise ValueError("model failed")

    monkeypatch.setattr(main, "make_review", fail)
    params = {"agent_session_id": "failure-session"}
    response = await client.post("/invocations", params=params, json=release_payload("failed"))
    assert response.status_code == 202
    if main._observers:
        await asyncio.wait_for(asyncio.gather(*list(main._observers)), timeout=10)
    result = await client.get(
        f"/invocations/{response.json()['invocation_id']}", params=params
    )
    assert result.json()["status"] == "failed"
    assert "error" in result.json()
    assert "draft" not in result.json()
    retry = await client.post(
        "/invocations", params=params, json=release_payload("failed")
    )
    assert retry.json()["status"] == "failed"
    assert retry.json()["error"] == result.json()["error"]
    assert "draft" not in retry.json()


async def test_model_output_is_always_labeled_as_a_human_review_draft(monkeypatch):
    async def create(**kwargs):
        assert "Do not decide ready or not ready" in kwargs["instructions"]
        assert "Do not invent facts" in kwargs["instructions"]
        return SimpleNamespace(status="completed", output_text="Risks to review: none provided.")

    class Project:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        def get_openai_client(self):
            return OpenAIClient()

    class OpenAIClient(Project):
        responses = SimpleNamespace(create=create)

    class Credential:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

    class ProjectFactory(Project):
        def __init__(self, **_kwargs):
            pass

    monkeypatch.setenv("FOUNDRY_PROJECT_ENDPOINT", "https://example.test/project")
    monkeypatch.setenv("AZURE_AI_MODEL_DEPLOYMENT_NAME", "gpt-6-sol")
    monkeypatch.setattr(main, "DefaultAzureCredential", Credential)
    monkeypatch.setattr(main, "AIProjectClient", ProjectFactory)
    ctx = TaskContext(task_id="draft", session_id="session", input={"release": {}})
    draft = await main.make_review(ctx)
    assert draft.startswith("Draft for human review - not an approval.")
    assert "Risks to review" in draft


async def test_container_shutdown_interrupts_a_blocked_model_call():
    model_cancelled = asyncio.Event()
    model_started = asyncio.Event()

    async def create(**_kwargs):
        model_started.set()
        try:
            await asyncio.Event().wait()
        finally:
            model_cancelled.set()

    ctx = TaskContext(task_id="task-1", session_id="session-1", input={})
    client = SimpleNamespace(responses=SimpleNamespace(create=create))
    call = asyncio.create_task(main.call_model(ctx, client, "model", "instructions", "input"))
    await model_started.wait()
    ctx.shutdown.set()

    with pytest.raises(main.TaskInterrupted):
        await call
    assert model_cancelled.is_set()
    assert not ctx.cancel.is_set()
