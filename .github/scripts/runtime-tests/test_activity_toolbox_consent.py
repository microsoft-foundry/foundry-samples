"""Offline consent regressions; no Azure account, model, or live MCP server required.

Run in the sample's frozen environment from the repository root:
    python .github/scripts/runtime-tests/test_activity_toolbox_consent.py
"""

from __future__ import annotations

import importlib.util
import json
import os
from builtins import ExceptionGroup
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

import httpx
from agent_framework import Agent, FunctionTool, MiddlewareFailure
from agent_framework.openai import OpenAIChatClient
from azure.ai.agentserver.core import (
    FoundryAgentRequestContext,
    reset_request_context,
    set_request_context,
)
from azure.core.credentials import AccessToken
from mcp.shared.exceptions import McpError
from mcp.types import ErrorData
from microsoft_agents.activity import Activity
from openai import AsyncOpenAI

ROOT = Path(__file__).resolve().parents[3]
SAMPLE = ROOT / (
    "samples/python/hosted-agents/bring-your-own/activity/"
    "toolbox-oauth-consent/src/toolbox-oauth-consent"
)


def load_module(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


consent = load_module("activity_consent", SAMPLE / "consent.py")
with patch.dict(sys.modules, {"consent": consent}):
    sample = load_module("activity_consent_main", SAMPLE / "main.py")

ORIGIN = "https://consent.example.com"
URL = f"{ORIGIN}/authorize?state=synthetic-secret"
ALLOWED = frozenset({ORIGIN})


def challenge(url=URL, *, code=-32006, details=None, source_type="mcp"):
    if details is None:
        details = {
            "errors": [
                {
                    "name": "github",
                    "type": source_type,
                    "error": {"code": "CONSENT_REQUIRED", "message": url},
                }
            ]
        }
    return McpError(
        ErrorData(code=code, message="tools/list failed " + json.dumps(details))
    )


class ConsentParsingTests(unittest.TestCase):
    def test_direct_execution_challenges_are_accepted(self):
        errors = [
            McpError(ErrorData(code=-32006, message=URL)),
            McpError(ErrorData(code=-32006, message=URL, data={"other": "value"})),
            McpError(ErrorData(code=-32006, message="Request failed (remote): " + URL)),
            McpError(
                ErrorData(
                    code=-32006,
                    message="Tool execution requires consent.",
                    data={"detail": URL},
                )
            ),
        ]
        for error in errors:
            with self.subTest(data=error.error.data, message=error.error.message):
                self.assertEqual(consent.consent_urls(error, ALLOWED), [URL])

    def test_invalid_detail_does_not_fall_back_to_message(self):
        for detail in (None, {}, [URL], 42, "", "https://attacker.test/authorize"):
            with self.subTest(detail=detail):
                error = McpError(
                    ErrorData(code=-32006, message=URL, data={"detail": detail})
                )
                self.assertEqual(consent.consent_urls(error, ALLOWED), [])

    def test_detail_takes_precedence_over_message(self):
        detail = f"{ORIGIN}/second?state=other"
        error = McpError(ErrorData(code=-32006, message=URL, data={"detail": detail}))
        self.assertEqual(consent.consent_urls(error, ALLOWED), [detail])

    def test_work_iq_discovery_challenge_is_accepted(self):
        self.assertEqual(
            consent.consent_urls(challenge(source_type="a2a_preview"), ALLOWED),
            [URL],
        )

    def test_wrappers_groups_and_cycles_preserve_unique_challenges(self):
        error = challenge()
        wrapper = RuntimeError("SDK wrapper", error)
        wrapper.__cause__ = error
        error.__context__ = wrapper
        group = ExceptionGroup(
            "transport cleanup", [wrapper, challenge(), ValueError("other")]
        )
        self.assertEqual(consent.consent_urls(group, ALLOWED), [URL])

    def test_untrusted_or_malformed_urls_never_become_actions(self):
        urls = [
            "http://consent.example.com/authorize",
            "https://consent.example.com.attacker.test/authorize",
            "https://attacker.test/consent.example.com",
            "https://user@consent.example.com/authorize",
            "https://consent.example.com:8443/authorize",
            "https://consent.example.com:/authorize",
            "https://consent.example.com\\@attacker.test",
            "https://consent.example.com/\nforged",
            "https://consent.example.com/%0a",  # A signed path is opaque, not a new origin.
        ]
        for url in urls[:-1]:
            with self.subTest(url=url):
                for error in (
                    challenge(url),
                    challenge(url, source_type="a2a_preview"),
                    McpError(ErrorData(code=-32006, message=url)),
                    McpError(
                        ErrorData(code=-32006, message="Failed", data={"detail": url})
                    ),
                ):
                    self.assertEqual(consent.consent_urls(error, ALLOWED), [])
        self.assertEqual(consent.consent_urls(challenge(urls[-1]), ALLOWED), [urls[-1]])
        self.assertEqual(consent.consent_urls(challenge(), frozenset()), [])

    def test_only_structured_consent_errors_are_accepted(self):
        errors = [
            ValueError(f"CONSENT_REQUIRED {URL}"),
            challenge(code=-32603),
            McpError(ErrorData(code=-32603, message=URL, data={"detail": URL})),
            challenge(source_type="unsupported"),
            McpError(ErrorData(code=-32006, message="tools/list failed {invalid")),
            challenge(details=[]),
            challenge(details={"errors": "not a list"}),
            challenge(details={"errors": [None, {"error": "not an object"}]}),
            challenge(
                details={
                    "errors": [
                        {"type": "mcp", "error": {"code": "OTHER", "message": URL}}
                    ]
                }
            ),
            challenge(
                details={
                    "errors": [
                        {
                            "type": "a2a_preview",
                            "error": {"code": "OTHER", "message": URL},
                        }
                    ]
                }
            ),
        ]
        for error in errors:
            with self.subTest(error=type(error).__name__):
                self.assertEqual(consent.consent_urls(error, ALLOWED), [])

    def test_multiple_connections_and_duplicate_urls(self):
        details = {
            "errors": [
                {"type": "mcp", "error": {"code": "CONSENT_REQUIRED", "message": url}}
                for url in [URL, URL, f"{ORIGIN}/second?state=other"]
            ]
        }
        self.assertEqual(
            consent.consent_urls(challenge(details=details), ALLOWED),
            [URL, f"{ORIGIN}/second?state=other"],
        )

    def test_origin_configuration_is_exact_and_fails_closed(self):
        self.assertEqual(
            consent.parse_allowed_origins(
                " https://CONSENT.example.com:443/, https://other.example.com "
            ),
            frozenset({ORIGIN, "https://other.example.com"}),
        )
        for value in (
            "",
            "*",
            "http://consent.example.com",
            URL,
            ORIGIN + ",",
            ORIGIN + "/path",
        ):
            with self.subTest(value=value), self.assertRaises(ValueError):
                consent.parse_allowed_origins(value)


class ActivityConsentTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.enterContext(
            patch.dict(os.environ, {"OAUTH_CONSENT_ALLOWED_ORIGINS": ORIGIN})
        )
        self.token = set_request_context(
            FoundryAgentRequestContext(call_id="caller-one")
        )
        self.addCleanup(reset_request_context, self.token)
        self.context = SimpleNamespace(
            activity=Activity(type="message", text="List my available agents."),
            send_activity=AsyncMock(),
        )

    async def test_challenge_is_a_signin_card_not_raw_text_or_automatic_retry(self):
        with (
            patch.object(
                sample, "run_agent", new=AsyncMock(side_effect=challenge())
            ) as run,
            self.assertLogs(sample.logger, level="INFO") as logs,
        ):
            await sample.on_message(self.context, None)
        run.assert_awaited_once()
        activity = self.context.send_activity.await_args.args[0]
        payload = activity.model_dump(by_alias=True, exclude_none=True)
        self.assertEqual(
            payload["attachments"][0]["contentType"],
            "application/vnd.microsoft.card.signin",
        )
        self.assertEqual(
            payload["attachments"][0]["content"]["buttons"],
            [{"type": "signin", "title": "Sign in", "value": URL}],
        )
        self.assertNotIn(URL, payload["text"])
        self.assertIn("send your original message again", payload["text"])
        self.assertIn("decline or cancel", payload["text"])
        self.assertNotIn("synthetic-secret", "".join(logs.output))

    async def test_nonconsent_and_rejected_links_have_safe_errors(self):
        for error in (ValueError(URL), challenge("https://attacker.test/authorize")):
            with self.subTest(error=type(error).__name__):
                self.context.send_activity.reset_mock()
                with (
                    patch.object(sample, "run_agent", new=AsyncMock(side_effect=error)),
                    self.assertLogs(sample.logger, level="ERROR") as logs,
                ):
                    await sample.on_message(self.context, None)
                reply = self.context.send_activity.await_args.args[0]
                self.assertIsInstance(reply, str)
                self.assertIn("could not be completed", reply)
                self.assertNotIn(URL, reply)
                self.assertNotIn("synthetic-secret", "".join(logs.output))

    async def test_missing_caller_context_does_not_call_toolbox(self):
        token = set_request_context(FoundryAgentRequestContext())
        try:
            with patch.object(sample, "run_agent", new=AsyncMock()) as run:
                await sample.on_message(self.context, None)
            run.assert_not_awaited()
            self.assertIn(
                "caller context is missing",
                self.context.send_activity.await_args.args[0],
            )
        finally:
            reset_request_context(token)

    async def test_new_message_after_authorization_returns_real_result(self):
        with patch.object(
            sample,
            "run_agent",
            new=AsyncMock(side_effect=[challenge(), "Actual tool result"]),
        ) as run:
            await sample.on_message(self.context, None)
            await sample.on_message(self.context, None)
        self.assertEqual(run.await_count, 2)
        self.assertEqual(
            self.context.send_activity.await_args.args[0], "Actual tool result"
        )

    async def test_real_work_iq_discovery_reaches_card_and_isolates_caller_context(
        self,
    ):
        requests = []
        clients = []
        real_async_client = httpx.AsyncClient

        def transport(request):
            requests.append(request)
            if request.method != "POST":
                return httpx.Response(405)
            body = json.loads(request.content)
            if body["method"] == "notifications/initialized":
                return httpx.Response(202)
            if body["method"] == "ping":
                return httpx.Response(
                    200, json={"jsonrpc": "2.0", "id": body["id"], "result": {}}
                )
            if body["method"] == "initialize":
                result = {
                    "protocolVersion": "2025-03-26",
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "offline-toolbox", "version": "1"},
                }
                return httpx.Response(
                    200, json={"jsonrpc": "2.0", "id": body["id"], "result": result}
                )
            self.assertEqual(body["method"], "tools/list")
            return httpx.Response(
                200,
                json={
                    "jsonrpc": "2.0",
                    "id": body["id"],
                    "error": challenge(source_type="a2a_preview").error.model_dump(),
                },
            )

        def http_client(**kwargs):
            client = real_async_client(
                transport=httpx.MockTransport(transport), **kwargs
            )
            clients.append(client)
            return client

        credential = SimpleNamespace(
            get_token=lambda *a, **k: AccessToken("synthetic-token", 9999999999)
        )
        credential_context = unittest.mock.MagicMock()
        credential_context.__enter__.return_value = credential
        model = SimpleNamespace(project_client=AsyncMock(), client=AsyncMock())
        with (
            patch.dict(
                os.environ,
                {
                    "FOUNDRY_PROJECT_ENDPOINT": "https://project.example.com/api/projects/test",
                    "AZURE_AI_MODEL_DEPLOYMENT_NAME": "offline-model",
                    "TOOLBOX_ENDPOINT": "https://project.example.com/toolboxes/test/mcp",
                },
            ),
            patch.object(
                sample, "DefaultAzureCredential", return_value=credential_context
            ),
            patch.object(sample, "FoundryChatClient", return_value=model),
            patch(
                "agent_framework_foundry_hosting._toolbox.httpx.AsyncClient",
                side_effect=http_client,
            ),
        ):
            for caller in ("caller-one", "caller-two"):
                token = set_request_context(FoundryAgentRequestContext(call_id=caller))
                try:
                    await sample.on_message(self.context, None)
                finally:
                    reset_request_context(token)
        discovery = [
            request
            for request in requests
            if request.method == "POST"
            and json.loads(request.content)["method"] == "tools/list"
        ]
        self.assertEqual(
            [request.headers["x-agent-foundry-call-id"] for request in discovery],
            ["caller-one", "caller-two"],
        )
        self.assertTrue(
            all(
                request.headers["authorization"] == "Bearer synthetic-token"
                for request in discovery
            )
        )
        self.assertEqual(len(clients), 2)
        self.assertTrue(all(client.is_closed for client in clients))
        self.assertEqual(self.context.send_activity.await_count, 2)
        for call in self.context.send_activity.await_args_list:
            self.assertIsInstance(call.args[0], Activity)
            self.assertEqual(
                call.args[0].attachments[0].content["buttons"][0]["value"], URL
            )

    async def test_real_function_loop_propagates_consent_instead_of_sending_error_to_model(
        self,
    ):
        model_requests = []
        tool_calls = []

        def model_transport(request):
            body = json.loads(request.content)
            model_requests.append(body)
            if len(model_requests) > 1:
                output = [
                    {
                        "type": "message",
                        "id": "message-one",
                        "role": "assistant",
                        "status": "completed",
                        "content": [
                            {
                                "type": "output_text",
                                "text": "Stopped.",
                                "annotations": [],
                            }
                        ],
                    }
                ]
            else:
                output = [
                    {
                        "type": "function_call",
                        "id": "fc-one",
                        "call_id": "tool-call",
                        "name": "read_tool",
                        "arguments": "{}",
                    }
                ]
            return httpx.Response(
                200,
                json={
                    "id": "offline-response",
                    "object": "response",
                    "created_at": 0,
                    "model": "offline",
                    "status": "completed",
                    "output": output,
                },
            )

        async def read_tool():
            tool_calls.append("read_tool")
            raise McpError(
                ErrorData(
                    code=-32006,
                    message="Tool execution requires consent.",
                    data={"detail": URL},
                )
            )

        async with (
            httpx.AsyncClient(transport=httpx.MockTransport(model_transport)) as http,
            AsyncOpenAI(api_key="synthetic-key", http_client=http) as api,
        ):
            client = OpenAIChatClient(model="offline", async_client=api)
            async with Agent(
                client=client,
                tools=[FunctionTool(name="read_tool", func=read_tool)],
                middleware=[sample.stop_on_tool_error],
            ) as agent:
                with self.assertRaises(MiddlewareFailure) as caught:
                    await agent.run("Read the tool.")
        self.assertEqual(tool_calls, ["read_tool"])
        self.assertNotIn("synthetic-secret", json.dumps(model_requests))
        self.assertEqual(consent.consent_urls(caught.exception, ALLOWED), [URL])
        with patch.object(
            sample, "run_agent", new=AsyncMock(side_effect=caught.exception)
        ):
            await sample.on_message(self.context, None)
        activity = self.context.send_activity.await_args.args[0]
        self.assertEqual(activity.attachments[0].content["buttons"][0]["value"], URL)
        self.assertNotIn(URL, activity.text)


if __name__ == "__main__":
    unittest.main()
