"""Runtime regression tests for the LangGraph HITL sample.

Run in this sample's frozen runtime environment:
    uv run --no-sync --project src/langgraph-human-in-the-loop-responses python -m unittest discover -s tests -p "test_*.py" -v
"""

from __future__ import annotations

import importlib.util
import json
import os
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

from langchain_azure_ai.agents.hosting import ResponsesHostServer
from langchain_core.messages import AIMessage, HumanMessage
from langgraph.checkpoint.memory import InMemorySaver
from starlette.testclient import TestClient

SAMPLE = (
    Path(__file__).resolve().parents[1]
    / "src/langgraph-human-in-the-loop-responses/main.py"
)


class HitlSampleTests(unittest.TestCase):
    def test_revision_then_new_task_isolates_model_context(self) -> None:
        state_root = self.enterContext(tempfile.TemporaryDirectory())
        spec = importlib.util.spec_from_file_location("hitl_sample_lifecycle", SAMPLE)
        self.assertIsNotNone(spec)
        self.assertIsNotNone(spec.loader)
        module = importlib.util.module_from_spec(spec)
        model = types.SimpleNamespace(
            ainvoke=AsyncMock(
                side_effect=[
                    AIMessage(content="SEATTLE-DRAFT-ORIGINAL"),
                    AIMessage(content="SEATTLE-DRAFT-REVISED"),
                    AIMessage(content="PARIS-DRAFT"),
                ]
            )
        )
        with (
            patch.dict(sys.modules, {module.__name__: module}),
            patch.dict(
                os.environ,
                {"AGENTSERVER_STATE_ROOT": state_root, "OTEL_SDK_DISABLED": "true"},
            ),
            patch("dotenv.load_dotenv"),
        ):
            spec.loader.exec_module(module)
            with patch.object(
                module, "FoundryCheckpointSaver", return_value=InMemorySaver()
            ):
                graph = module._build_graph(model)
            with TestClient(ResponsesHostServer(graph).app) as client:
                conversation = {"id": "hitl-lifecycle"}

                def post(input_items: object) -> dict:
                    response = client.post(
                        "/responses",
                        json={"conversation": conversation, "input": input_items},
                    )
                    self.assertEqual(response.status_code, 200, response.text)
                    payload = response.json()
                    self.assertEqual(payload["status"], "completed", payload)
                    return payload

                def pending(payload: dict) -> dict:
                    requests = [
                        item
                        for item in payload["output"]
                        if item.get("type") == "mcp_approval_request"
                    ]
                    self.assertEqual(len(requests), 1, payload)
                    return requests[0]

                def approve(payload: dict) -> dict:
                    return post(
                        [
                            {
                                "type": "mcp_approval_response",
                                "approval_request_id": pending(payload)["id"],
                                "approve": True,
                            }
                        ]
                    )

                def assistant_text(payload: dict) -> str:
                    return "".join(
                        part.get("text", "")
                        for item in payload["output"]
                        if item.get("type") == "message"
                        for part in item.get("content", [])
                    )

                initial = post("Draft a Seattle launch email.")
                pending(initial)
                original_call = model.ainvoke.await_args_list[0]
                self.assertEqual(
                    original_call.args[0][1].content, "Draft a Seattle launch email."
                )
                sentinels = [
                    item
                    for item in initial["output"]
                    if item.get("type") == "function_call"
                    and item.get("name") == "__hosted_agent_adapter_interrupt__"
                ]
                self.assertEqual(len(sentinels), 1, initial)
                feedback = "Keep the Seattle launch date, but shorten the email."
                revised = post(
                    [
                        {
                            "type": "function_call_output",
                            "call_id": sentinels[0]["call_id"],
                            "output": json.dumps({"resume": {"feedback": feedback}}),
                        }
                    ]
                )
                self.assertEqual(
                    json.loads(pending(revised)["arguments"])["value"]["draft"],
                    "SEATTLE-DRAFT-REVISED",
                )
                self.assertEqual(model.ainvoke.await_count, 2)
                revision_messages = model.ainvoke.await_args_list[1].args[0]
                self.assertEqual(
                    [message.content for message in revision_messages[1:]],
                    [
                        "Draft a Seattle launch email.",
                        "SEATTLE-DRAFT-ORIGINAL",
                        f"Revision feedback: {feedback}",
                    ],
                    "revision must apply the current draft and feedback",
                )
                self.assertIsInstance(revision_messages[2], AIMessage)
                self.assertIsInstance(revision_messages[3], HumanMessage)
                approved = approve(revised)
                self.assertFalse(
                    any(
                        item.get("type") == "mcp_approval_request"
                        for item in approved["output"]
                    ),
                    approved,
                )
                self.assertEqual(model.ainvoke.await_count, 2)
                self.assertEqual(assistant_text(approved), "SEATTLE-DRAFT-REVISED")

                following = post("Draft a Paris event invitation.")
                self.assertEqual(model.ainvoke.await_count, 3)
                following_messages = model.ainvoke.await_args_list[2].args[0]
                self.assertEqual(
                    [message.content for message in following_messages[1:]],
                    ["Draft a Paris event invitation."],
                    "new task must exclude the previous draft and revision feedback",
                )
                self.assertEqual(
                    json.loads(pending(following)["arguments"])["value"]["draft"],
                    "PARIS-DRAFT",
                )
                final = approve(following)
                self.assertEqual(model.ainvoke.await_count, 3)
                self.assertEqual(assistant_text(final), "PARIS-DRAFT")
                self.assertFalse(
                    any(
                        item.get("type") == "mcp_approval_request"
                        for item in final["output"]
                    ),
                    final,
                )

    def test_hitl_extracts_text_from_responses_v1_blocks(self) -> None:
        state_root = self.enterContext(tempfile.TemporaryDirectory())
        spec = importlib.util.spec_from_file_location("hitl_sample_blocks", SAMPLE)
        self.assertIsNotNone(spec)
        self.assertIsNotNone(spec.loader)
        module = importlib.util.module_from_spec(spec)
        model = types.SimpleNamespace(
            ainvoke=AsyncMock(
                side_effect=[
                    AIMessage(
                        content=[
                            {"type": "reasoning", "summary": []},
                            {"type": "text", "text": "BLOCK-DRAFT-V1"},
                        ]
                    ),
                    AIMessage(
                        content=[
                            {"type": "reasoning", "summary": []},
                            {"type": "text", "text": "BLOCK-DRAFT-V2"},
                        ]
                    ),
                ]
            )
        )
        with (
            patch.dict(sys.modules, {module.__name__: module}),
            patch.dict(
                os.environ,
                {"AGENTSERVER_STATE_ROOT": state_root, "OTEL_SDK_DISABLED": "true"},
            ),
            patch("dotenv.load_dotenv"),
        ):
            spec.loader.exec_module(module)
            with patch.object(
                module, "FoundryCheckpointSaver", return_value=InMemorySaver()
            ):
                graph = module._build_graph(model)
            with TestClient(ResponsesHostServer(graph).app) as client:
                conversation = {"id": "hitl-blocks"}
                initial = client.post(
                    "/responses",
                    json={"conversation": conversation, "input": "Draft a notice."},
                )
                self.assertEqual(initial.status_code, 200, initial.text)
                initial_payload = initial.json()
                requests = [
                    item
                    for item in initial_payload["output"]
                    if item.get("type") == "mcp_approval_request"
                ]
                self.assertEqual(
                    json.loads(requests[0]["arguments"])["value"]["draft"],
                    "BLOCK-DRAFT-V1",
                )
                sentinels = [
                    item
                    for item in initial_payload["output"]
                    if item.get("type") == "function_call"
                    and item.get("name") == "__hosted_agent_adapter_interrupt__"
                ]
                revised = client.post(
                    "/responses",
                    json={
                        "conversation": conversation,
                        "input": [
                            {
                                "type": "function_call_output",
                                "call_id": sentinels[0]["call_id"],
                                "output": json.dumps(
                                    {"resume": {"feedback": "Make it tighter."}}
                                ),
                            }
                        ],
                    },
                )
                self.assertEqual(revised.status_code, 200, revised.text)
                revised_payload = revised.json()
                revised_req = [
                    item
                    for item in revised_payload["output"]
                    if item.get("type") == "mcp_approval_request"
                ][0]
                self.assertEqual(
                    json.loads(revised_req["arguments"])["value"]["draft"],
                    "BLOCK-DRAFT-V2",
                )
                approved = client.post(
                    "/responses",
                    json={
                        "conversation": conversation,
                        "input": [
                            {
                                "type": "mcp_approval_response",
                                "approval_request_id": revised_req["id"],
                                "approve": True,
                            }
                        ],
                    },
                )
                self.assertEqual(approved.status_code, 200, approved.text)
                text = "".join(
                    part.get("text", "")
                    for item in approved.json()["output"]
                    if item.get("type") == "message"
                    for part in item.get("content", [])
                )
                self.assertEqual(text, "BLOCK-DRAFT-V2")

    def test_build_chat_model_defaults_and_explicit_deployment(self) -> None:
        spec = importlib.util.spec_from_file_location("hitl_sample_model", SAMPLE)
        self.assertIsNotNone(spec)
        self.assertIsNotNone(spec.loader)
        module = importlib.util.module_from_spec(spec)
        endpoint = "https://example.services.ai.azure.com/api/projects/demo"
        credential = MagicMock()
        with (
            patch.dict(sys.modules, {module.__name__: module}),
            patch("dotenv.load_dotenv"),
        ):
            spec.loader.exec_module(module)
            cases = [
                ("unset", None, "gpt-5.4-mini"),
                ("empty", "", "gpt-5.4-mini"),
                ("whitespace", "   ", "gpt-5.4-mini"),
                ("explicit", "custom-deployment", "custom-deployment"),
            ]
            for label, deployment_value, expected_model in cases:
                with self.subTest(case=label):
                    env = {"FOUNDRY_PROJECT_ENDPOINT": endpoint}
                    if deployment_value is not None:
                        env["AZURE_AI_MODEL_DEPLOYMENT_NAME"] = deployment_value
                    with (
                        patch.dict(os.environ, env, clear=True),
                        patch.object(
                            module, "DefaultAzureCredential", return_value=credential
                        ),
                        patch.object(module, "AzureAIOpenAIApiChatModel") as model_cls,
                    ):
                        module._build_chat_model()
                        model_cls.assert_called_once_with(
                            project_endpoint=endpoint,
                            credential=credential,
                            model=expected_model,
                            use_responses_api=True,
                            output_version="responses/v1",
                            store=False,
                        )


if __name__ == "__main__":
    unittest.main()
