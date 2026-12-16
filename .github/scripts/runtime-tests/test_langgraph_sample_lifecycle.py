"""Local sample lifecycle regressions using runtime dependencies, not Azure access.

Run from the repository root in the sample's frozen runtime environment:
    python .github/scripts/runtime-tests/test_langgraph_sample_lifecycle.py
"""

from __future__ import annotations

import importlib.util
import json
import os
import sys
import tempfile
import types
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import AsyncMock, patch

from langchain_azure_ai.agents.hosting import InvocationsHostServer, ResponsesHostServer
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, AIMessageChunk, HumanMessage
from langchain_core.outputs import ChatGeneration, ChatGenerationChunk, ChatResult
from langgraph.checkpoint.memory import InMemorySaver
from starlette.testclient import TestClient

ROOT = Path(__file__).resolve().parents[3]
SAMPLE = ROOT / (
    "samples/python/hosted-agents/langgraph/responses/07-human-in-the-loop/"
    "src/langgraph-human-in-the-loop-responses/main.py"
)
WORKFLOWS_SAMPLE = ROOT / (
    "samples/python/hosted-agents/langgraph/responses/05-workflows/"
    "src/langgraph-workflows-responses/main.py"
)
CUSTOM_INVOCATIONS_SAMPLE = ROOT / (
    "samples/python/hosted-agents/langgraph/invocations/04-custom-host/"
    "src/langgraph-custom-host-invocations/main.py"
)


class LangGraphSampleLifecycleTests(unittest.TestCase):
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

    def test_workflows_handoffs_extract_text_from_responses_v1_blocks(self) -> None:
        state_root = self.enterContext(tempfile.TemporaryDirectory())
        spec = importlib.util.spec_from_file_location(
            "workflows_sample_blocks", WORKFLOWS_SAMPLE
        )
        self.assertIsNotNone(spec)
        self.assertIsNotNone(spec.loader)
        module = importlib.util.module_from_spec(spec)
        model = types.SimpleNamespace(
            ainvoke=AsyncMock(
                side_effect=[
                    AIMessage(
                        content=[
                            {"type": "reasoning", "summary": []},
                            {"type": "text", "text": "RAW-SLOGAN"},
                        ]
                    ),
                    AIMessage(
                        content=[
                            {"type": "text", "text": "COMPLIANT-SLOGAN"},
                        ]
                    ),
                    AIMessage(
                        content=[
                            {"type": "text", "text": "*** COMPLIANT-SLOGAN ***"},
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
            graph = module._build_graph(model)
            with TestClient(ResponsesHostServer(graph).app) as client:
                resp = client.post(
                    "/responses",
                    json={"input": "Electric bicycles"},
                )
                self.assertEqual(resp.status_code, 200, resp.text)
                self.assertEqual(model.ainvoke.await_count, 3)
                self.assertEqual(
                    model.ainvoke.await_args_list[0].args[0][1].content,
                    "Electric bicycles",
                )
                self.assertEqual(
                    model.ainvoke.await_args_list[1].args[0][1].content,
                    "RAW-SLOGAN",
                )
                self.assertEqual(
                    model.ainvoke.await_args_list[2].args[0][1].content,
                    "COMPLIANT-SLOGAN",
                )
                output_text = "".join(
                    part.get("text", "")
                    for item in resp.json()["output"]
                    if item.get("type") == "message"
                    for part in item.get("content", [])
                )
                self.assertEqual(output_text, "*** COMPLIANT-SLOGAN ***")

    def test_custom_invocations_host_validation_streaming_and_locale_isolation(
        self,
    ) -> None:
        state_root = self.enterContext(tempfile.TemporaryDirectory())
        spec = importlib.util.spec_from_file_location(
            "custom_invocations_sample", CUSTOM_INVOCATIONS_SAMPLE
        )
        self.assertIsNotNone(spec)
        self.assertIsNotNone(spec.loader)
        module = importlib.util.module_from_spec(spec)

        class _EchoContextModel(BaseChatModel):
            @property
            def _llm_type(self) -> str:
                return "echo-context"

            def bind_tools(self, _tools: list) -> "_EchoContextModel":
                return self

            def _format(self, messages: list) -> str:
                sys_text = messages[0].content if messages else ""
                user_text = messages[-1].content if len(messages) > 1 else ""
                return f"{sys_text} || {user_text}"

            def _generate(self, messages, stop=None, run_manager=None, **kwargs):
                return ChatResult(
                    generations=[ChatGeneration(message=AIMessage(content=self._format(messages)))]
                )

            async def _agenerate(self, messages, stop=None, run_manager=None, **kwargs):
                return self._generate(messages)

            async def _astream(self, messages, stop=None, run_manager=None, **kwargs):
                yield ChatGenerationChunk(
                    message=AIMessageChunk(content=self._format(messages))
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
                graph = module._build_graph(_EchoContextModel())
            host = module.LocationAwareInvocationsHostServer(graph)
            self.assertIsInstance(host, InvocationsHostServer)
            with TestClient(host.app) as client:
                # Invalid coordinates (401-digit int overflow, 1e999 inf, out-of-range) -> 400
                huge_int_body = (
                    '{"message":[{"message_type":"location","location":'
                    '{"label":"Huge","latitude":' + ("9" * 401) + ',"longitude":0}},'
                    '{"type":"message","role":"user","content":"weather?"}]}'
                )
                resp_huge = client.post(
                    "/invocations",
                    content=huge_int_body,
                    headers={"content-type": "application/json"},
                )
                self.assertEqual(resp_huge.status_code, 400, resp_huge.text)

                inf_body = (
                    '{"message":[{"message_type":"location","location":'
                    '{"label":"Inf","latitude":1e999,"longitude":0}},'
                    '{"type":"message","role":"user","content":"weather?"}]}'
                )
                resp_inf = client.post(
                    "/invocations",
                    content=inf_body,
                    headers={"content-type": "application/json"},
                )
                self.assertEqual(resp_inf.status_code, 400, resp_inf.text)

                resp_oob = client.post(
                    "/invocations",
                    json={
                        "message": [
                            {
                                "message_type": "location",
                                "location": {
                                    "label": "OOB",
                                    "latitude": 91.0,
                                    "longitude": 0.0,
                                },
                            },
                            {"type": "message", "role": "user", "content": "weather?"},
                        ]
                    },
                )
                self.assertEqual(resp_oob.status_code, 400, resp_oob.text)

                # Mixed malformed list input (non-dict item, numeric input_text) -> 400
                resp_nondict = client.post(
                    "/invocations",
                    json={
                        "message": [
                            "not-an-object",
                            {"type": "message", "role": "user", "content": "hello"},
                        ]
                    },
                )
                self.assertEqual(resp_nondict.status_code, 400, resp_nondict.text)

                resp_bad_part = client.post(
                    "/invocations",
                    json={
                        "message": [
                            {
                                "type": "message",
                                "role": "user",
                                "content": [
                                    {"type": "input_text", "text": 123},
                                    {"type": "input_text", "text": "valid"},
                                ],
                            }
                        ]
                    },
                )
                self.assertEqual(resp_bad_part.status_code, 400, resp_bad_part.text)

                # Valid location turn followed by streaming follow-up on same agent_session_id
                turn1 = client.post(
                    "/invocations?agent_session_id=sess-stream",
                    headers={"x-client-user-locale": "fr-FR"},
                    json={
                        "message": [
                            {
                                "message_type": "location",
                                "location": {
                                    "label": "Seattle, WA",
                                    "latitude": 47.6062,
                                    "longitude": -122.3321,
                                },
                            },
                            {"type": "message", "role": "user", "content": "First"},
                        ]
                    },
                )
                self.assertEqual(turn1.status_code, 200, turn1.text)
                self.assertIn("Seattle, WA", turn1.text)
                self.assertIn("celsius", turn1.text)

                turn2 = client.post(
                    "/invocations?agent_session_id=sess-stream",
                    headers={"x-client-user-locale": "fr-FR"},
                    json={"message": "Second", "stream": True},
                )
                self.assertEqual(turn2.status_code, 200, turn2.text)
                self.assertIn("Seattle, WA", turn2.text)
                self.assertIn("done", turn2.text)

                # Concurrent locale isolation across independent sessions
                def call_locale(locale: str, session_id: str) -> str:
                    response = client.post(
                        f"/invocations?agent_session_id={session_id}",
                        headers={"x-client-user-locale": locale},
                        json={"message": f"hi-{locale}"},
                    )
                    self.assertEqual(response.status_code, 200, response.text)
                    return response.text

                with ThreadPoolExecutor(max_workers=2) as pool:
                    fut_us = pool.submit(call_locale, "en-US", "iso-us")
                    fut_fr = pool.submit(call_locale, "fr-FR", "iso-fr")
                    us_text = fut_us.result()
                    fr_text = fut_fr.result()
                self.assertIn("locale en-US", us_text)
                self.assertNotIn("locale fr-FR", us_text)
                self.assertNotIn("Seattle, WA", us_text)
                self.assertIn("locale fr-FR", fr_text)
                self.assertNotIn("locale en-US", fr_text)
                self.assertNotIn("Seattle, WA", fr_text)

if __name__ == "__main__":
    unittest.main()
