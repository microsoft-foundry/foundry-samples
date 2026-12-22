"""Runtime regression tests for the LangGraph workflows sample.

Run in this sample's frozen runtime environment:
    uv run --no-sync --project src/langgraph-workflows-responses python -m unittest discover -s tests -p "test_*.py" -v
"""

from __future__ import annotations

import importlib.util
import os
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

from langchain_azure_ai.agents.hosting import ResponsesHostServer
from langchain_core.messages import AIMessage
from starlette.testclient import TestClient

SAMPLE = (
    Path(__file__).resolve().parents[1]
    / "src/langgraph-workflows-responses/main.py"
)


class WorkflowsSampleTests(unittest.TestCase):
    def test_workflows_handoffs_extract_text_from_responses_v1_blocks(self) -> None:
        state_root = self.enterContext(tempfile.TemporaryDirectory())
        spec = importlib.util.spec_from_file_location(
            "workflows_sample_blocks", SAMPLE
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

    def test_build_chat_model_defaults_and_explicit_deployment(self) -> None:
        spec = importlib.util.spec_from_file_location(
            "workflows_sample_model", SAMPLE
        )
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
