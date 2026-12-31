"""Runtime regression tests for the LangGraph custom Invocations host sample.

Run in this sample's frozen runtime environment:
    uv run --no-sync --project src/langgraph-custom-host-invocations python -m unittest discover -s tests -p "test_*.py" -v
"""

from __future__ import annotations

import asyncio
import importlib.util
import os
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
from langchain_azure_ai.agents.hosting import InvocationsHostServer
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, AIMessageChunk
from langchain_core.outputs import ChatGeneration, ChatGenerationChunk, ChatResult
from langgraph.checkpoint.memory import InMemorySaver
from starlette.testclient import TestClient

SAMPLE = (
    Path(__file__).resolve().parents[1]
    / "src/langgraph-custom-host-invocations/main.py"
)


class _EchoContextModel(BaseChatModel):
    overlap_target: int = 0
    in_flight: int = 0
    peak_in_flight: int = 0
    entered: int = 0
    barrier: Any = None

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
            generations=[
                ChatGeneration(message=AIMessage(content=self._format(messages)))
            ]
        )

    async def _agenerate(self, messages, stop=None, run_manager=None, **kwargs):
        if self.overlap_target > 1 and self.barrier is not None:
            self.in_flight += 1
            self.entered += 1
            self.peak_in_flight = max(self.peak_in_flight, self.in_flight)
            if self.entered >= self.overlap_target:
                self.barrier.set()
            try:
                await asyncio.wait_for(self.barrier.wait(), timeout=5.0)
                return self._generate(messages)
            finally:
                self.in_flight -= 1
        return self._generate(messages)

    async def _astream(self, messages, stop=None, run_manager=None, **kwargs):
        yield ChatGenerationChunk(
            message=AIMessageChunk(content=self._format(messages))
        )


def _load_sample(test_case: unittest.TestCase, module_name: str, state_root: str):
    spec = importlib.util.spec_from_file_location(module_name, SAMPLE)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    test_case.enterContext(patch.dict(sys.modules, {module.__name__: module}))
    with (
        patch.dict(
            os.environ,
            {"AGENTSERVER_STATE_ROOT": state_root, "OTEL_SDK_DISABLED": "true"},
        ),
        patch("dotenv.load_dotenv"),
    ):
        spec.loader.exec_module(module)
    return module


class CustomInvocationsHostTests(unittest.TestCase):
    def _build_host(self, module_name: str, model: _EchoContextModel | None = None):
        state_root = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(
            patch.dict(
                os.environ,
                {"AGENTSERVER_STATE_ROOT": state_root, "OTEL_SDK_DISABLED": "true"},
            )
        )
        module = _load_sample(self, module_name, state_root)
        graph = module._build_graph(model or _EchoContextModel(), InMemorySaver())
        host = module.LocationAwareInvocationsHostServer(graph)
        self.assertIsInstance(host, InvocationsHostServer)
        return module, host

    def test_list_message_without_location_returns_200(self) -> None:
        _, host = self._build_host("custom_invocations_no_location")
        with TestClient(host.app) as client:
            resp = client.post(
                "/invocations?agent_session_id=list-no-loc",
                json={
                    "message": [
                        {"type": "message", "role": "user", "content": "hello"}
                    ]
                },
            )
            self.assertEqual(resp.status_code, 200, resp.text)
            self.assertIn("hello", resp.text)
            self.assertIn("locale en-US", resp.text)
            self.assertNotIn("User location:", resp.text)

            parts_resp = client.post(
                "/invocations?agent_session_id=list-parts-no-loc",
                json={
                    "message": [
                        {
                            "type": "message",
                            "role": "user",
                            "content": [
                                {"type": "input_text", "text": "hello "},
                                {"type": "input_text", "text": "world"},
                            ],
                        }
                    ]
                },
            )
            self.assertEqual(parts_resp.status_code, 200, parts_resp.text)
            self.assertIn("hello world", parts_resp.text)

    def test_invalid_payloads_return_400(self) -> None:
        _, host = self._build_host("custom_invocations_validation")
        with TestClient(host.app) as client:
            raw_400_cases = [
                (
                    "401-digit latitude overflow",
                    '{"message":[{"message_type":"location","location":'
                    '{"label":"Huge","latitude":' + ("9" * 401) + ',"longitude":0}},'
                    '{"type":"message","role":"user","content":"weather?"}]}',
                ),
                (
                    "1e999 infinite latitude",
                    '{"message":[{"message_type":"location","location":'
                    '{"label":"Inf","latitude":1e999,"longitude":0}},'
                    '{"type":"message","role":"user","content":"weather?"}]}',
                ),
                ("malformed JSON body", "{not-valid-json"),
            ]
            for label, body in raw_400_cases:
                with self.subTest(label=label):
                    resp = client.post(
                        "/invocations",
                        content=body,
                        headers={"content-type": "application/json"},
                    )
                    self.assertEqual(resp.status_code, 400, resp.text)

            json_400_cases = [
                (
                    "out-of-range latitude",
                    {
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
                ),
                (
                    "out-of-range longitude",
                    {
                        "message": [
                            {
                                "message_type": "location",
                                "location": {
                                    "label": "OOB",
                                    "latitude": 0.0,
                                    "longitude": 181.0,
                                },
                            },
                            {"type": "message", "role": "user", "content": "weather?"},
                        ]
                    },
                ),
                (
                    "non-dict item in list message",
                    {
                        "message": [
                            "not-an-object",
                            {"type": "message", "role": "user", "content": "hello"},
                        ]
                    },
                ),
                (
                    "numeric input_text field",
                    {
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
                ),
                (
                    "location-only list missing user message",
                    {
                        "message": [
                            {
                                "message_type": "location",
                                "location": {
                                    "label": "Seattle, WA",
                                    "latitude": 47.6062,
                                    "longitude": -122.3321,
                                },
                            }
                        ]
                    },
                ),
                (
                    "non-boolean stream",
                    {
                        "message": [
                            {"type": "message", "role": "user", "content": "hello"}
                        ],
                        "stream": "true",
                    },
                ),
                (
                    "whitespace-only user content",
                    {
                        "message": [
                            {"type": "message", "role": "user", "content": "   "}
                        ]
                    },
                ),
            ]
            for label, payload in json_400_cases:
                with self.subTest(label=label):
                    resp = client.post("/invocations", json=payload)
                    self.assertEqual(resp.status_code, 400, resp.text)

    def test_streaming_followup_and_default_locale_fallback(self) -> None:
        _, host = self._build_host("custom_invocations_stream")
        with TestClient(host.app) as client:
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

            # Follow-up request without x-client-user-locale must fall back to en-US
            # and must not inherit the prior turn's locale or location.
            default_turn = client.post(
                "/invocations?agent_session_id=sess-default",
                json={"message": "Default locale check"},
            )
            self.assertEqual(default_turn.status_code, 200, default_turn.text)
            self.assertIn("locale en-US", default_turn.text)
            self.assertIn("No location has been shared.", default_turn.text)
            self.assertNotIn("fr-FR", default_turn.text)
            self.assertNotIn("Seattle, WA", default_turn.text)

    def test_calculator_safe_arithmetic_and_bounds(self) -> None:
        state_root = self.enterContext(tempfile.TemporaryDirectory())
        module = _load_sample(self, "custom_invocations_calculator", state_root)

        valid_cases = [
            ("42 * 17", "714"),
            ("  (10 + 5) * 2 - 4 / 2  ", "28.0"),
            ("-7 + +3", "-4"),
            ("17 // 5", "3"),
            ("17 % 5", "2"),
            ("2 ** 10", "1024"),
        ]
        for expression, expected in valid_cases:
            with self.subTest(valid=expression):
                self.assertEqual(
                    module.calculator.invoke({"expression": expression}), expected
                )

        error_cases = [
            "",
            "   ",
            "1" + "+1" * 60,
            "__import__('os').system('echo hi')",
            "(1).__class__",
            "True + 1",
            "'abc'",
            "(-1) ** 0.5",
            "1 / 0",
            "1e309",
            "2 ** 101",
            "9 ** 9 ** 9",
            "10 ** 16",
        ]
        for expression in error_cases:
            with self.subTest(invalid=expression):
                result = module.calculator.invoke({"expression": expression})
                self.assertTrue(
                    result.startswith("Error:"), f"{expression!r} -> {result!r}"
                )

    def test_build_chat_model_deployment_fallback(self) -> None:
        state_root = self.enterContext(tempfile.TemporaryDirectory())
        module = _load_sample(self, "custom_invocations_model", state_root)
        credential = MagicMock()
        endpoint = "https://example.services.ai.azure.com/api/projects/demo"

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
                    patch.object(module, "AzureAIOpenAIApiChatModel") as model_cls,
                ):
                    module._build_chat_model(credential)
                    model_cls.assert_called_once_with(
                        project_endpoint=endpoint,
                        credential=credential,
                        model=expected_model,
                        use_responses_api=True,
                        output_version="responses/v1",
                        store=False,
                    )


class CustomInvocationsAsyncContextTests(unittest.IsolatedAsyncioTestCase):
    async def test_middleware_resets_contextvars_and_isolates_concurrent_requests(
        self,
    ) -> None:
        state_root = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(
            patch.dict(
                os.environ,
                {"AGENTSERVER_STATE_ROOT": state_root, "OTEL_SDK_DISABLED": "true"},
            )
        )
        module = _load_sample(self, "custom_invocations_async", state_root)
        barrier = asyncio.Event()
        model = _EchoContextModel(overlap_target=2, barrier=barrier)
        graph = module._build_graph(model, InMemorySaver())
        host = module.LocationAwareInvocationsHostServer(graph)

        async with host.app.router.lifespan_context(host.app):
            transport = httpx.ASGITransport(app=host.app)
            async with httpx.AsyncClient(
                transport=transport, base_url="http://testserver"
            ) as client:
                # Part 1: Verify _RequestContextMiddleware resets both ContextVars
                # in finally on both 200 and 400 responses.
                model.overlap_target = 0
                sentinel_loc = {
                    "label": "Sentinel",
                    "latitude": 0.0,
                    "longitude": 0.0,
                }
                locale_tok = module._request_locale.set("zz-ZZ")
                loc_tok = module._request_location.set(sentinel_loc)
                try:
                    ok_resp = await client.post(
                        "/invocations?agent_session_id=reset-ok",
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
                                {"type": "message", "role": "user", "content": "hi"},
                            ]
                        },
                    )
                    self.assertEqual(ok_resp.status_code, 200, ok_resp.text)
                    self.assertEqual(module._request_locale.get(), "zz-ZZ")
                    self.assertEqual(module._request_location.get(), sentinel_loc)

                    err_resp = await client.post(
                        "/invocations?agent_session_id=reset-err",
                        headers={"x-client-user-locale": "de-DE"},
                        json={"message": []},
                    )
                    self.assertEqual(err_resp.status_code, 400, err_resp.text)
                    self.assertEqual(module._request_locale.get(), "zz-ZZ")
                    self.assertEqual(module._request_location.get(), sentinel_loc)
                finally:
                    module._request_location.reset(loc_tok)
                    module._request_locale.reset(locale_tok)

                # Part 2: Force true mid-flight overlap between two concurrent requests.
                model.overlap_target = 2
                model.entered = 0
                model.peak_in_flight = 0
                barrier.clear()

                req_default = client.post(
                    "/invocations?agent_session_id=iso-default",
                    json={"message": "hi-default"},
                )
                req_fr = client.post(
                    "/invocations?agent_session_id=iso-fr",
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
                            {"type": "message", "role": "user", "content": "hi-fr"},
                        ]
                    },
                )
                resp_default, resp_fr = await asyncio.gather(req_default, req_fr)

                self.assertEqual(model.peak_in_flight, 2)
                self.assertEqual(resp_default.status_code, 200, resp_default.text)
                self.assertEqual(resp_fr.status_code, 200, resp_fr.text)
                self.assertIn("locale en-US", resp_default.text)
                self.assertIn("No location has been shared.", resp_default.text)
                self.assertNotIn("fr-FR", resp_default.text)
                self.assertNotIn("Seattle, WA", resp_default.text)
                self.assertIn("locale fr-FR", resp_fr.text)
                self.assertIn("celsius", resp_fr.text)
                self.assertIn("Seattle, WA", resp_fr.text)
                self.assertNotIn("en-US", resp_fr.text)

    async def test_main_lifo_cleanup_on_success_and_failure(self) -> None:
        state_root = self.enterContext(tempfile.TemporaryDirectory())
        module = _load_sample(self, "custom_invocations_main_cleanup", state_root)

        for failure in (False, True):
            with self.subTest(failure=failure):
                exits: list[str] = []
                credential_scope = MagicMock()
                credential_scope.__exit__.side_effect = (
                    lambda *args: exits.append("credential") or False
                )
                credential = credential_scope.__enter__.return_value

                model = MagicMock()
                model.root_client = MagicMock()
                model.root_client.__exit__.side_effect = (
                    lambda *args: exits.append("root_client") or False
                )
                model.root_async_client = MagicMock()
                model.root_async_client.__aenter__ = AsyncMock(
                    return_value=model.root_async_client
                )
                model.root_async_client.__aexit__ = AsyncMock(
                    side_effect=lambda *args: exits.append("root_async_client")
                    or False
                )

                checkpoint_scope = MagicMock()
                checkpoint_scope.__aenter__ = AsyncMock()
                checkpoint_scope.__aexit__ = AsyncMock(
                    side_effect=lambda *args: exits.append("checkpointer") or False
                )
                checkpointer = checkpoint_scope.__aenter__.return_value

                graph = MagicMock()
                host = MagicMock()
                host.run_async = AsyncMock(
                    side_effect=RuntimeError("server stopped") if failure else None
                )

                with (
                    patch.dict(os.environ, {"PORT": "8091"}),
                    patch.object(
                        module, "DefaultAzureCredential", return_value=credential_scope
                    ),
                    patch.object(
                        module, "_build_chat_model", return_value=model
                    ) as build_model,
                    patch.object(
                        module, "FoundryCheckpointSaver", return_value=checkpoint_scope
                    ) as checkpoint_factory,
                    patch.object(
                        module, "_build_graph", return_value=graph
                    ) as build_graph,
                    patch.object(
                        module, "LocationAwareInvocationsHostServer", return_value=host
                    ) as host_cls,
                ):
                    if failure:
                        with self.assertRaisesRegex(RuntimeError, "server stopped"):
                            await module.main()
                    else:
                        await module.main()
                    build_model.assert_called_once_with(credential)
                    checkpoint_factory.assert_called_once_with(user_isolation=True)
                    build_graph.assert_called_once_with(model, checkpointer)
                    host_cls.assert_called_once_with(graph)
                    host.run_async.assert_awaited_once_with(port=8091)
                    self.assertEqual(
                        exits,
                        [
                            "checkpointer",
                            "root_async_client",
                            "root_client",
                            "credential",
                        ],
                    )


if __name__ == "__main__":
    unittest.main()
