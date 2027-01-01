import json
import os
import unittest
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import httpx
from copilot import ToolResult
from mcp.types import CallToolResult, TextContent, Tool

from agent_tools import (
    A365_SCOPE,
    ADO_SCOPE,
    FOUNDRY_SCOPE,
    FOUNDRY_WEB_SEARCH,
    TOOL_READ_TIMEOUT,
    WEB_SEARCH_PARAMETERS,
    WEB_SEARCH_TOOL,
    WORD_SERVER,
    AgentTools,
    Server,
    configured_servers,
    connect,
    operator_key,
)
from mcp_replies import format_mcp_reply

ADO = Server("azure-devops", "https://mcp.dev.azure.com/example", ADO_SCOPE)
OPERATOR = "11111111-1111-4111-8111-111111111111"
TENANT = "22222222-2222-4222-8222-222222222222"


class OperatorTests(unittest.TestCase):
    @patch.dict("os.environ", {}, clear=True)
    def test_any_sender_in_the_agent_tenant_is_an_operator(self):
        activity = SimpleNamespace(
            id="message",
            from_property=SimpleNamespace(aad_object_id=OPERATOR),
            conversation=SimpleNamespace(id="chat", tenant_id=TENANT),
            get_agentic_tenant_id=Mock(return_value=TENANT),
            get_agentic_user=Mock(return_value="33333333-3333-4333-8333-333333333333"),
            get_agentic_instance_id=Mock(return_value="44444444-4444-4444-8444-444444444444"),
            is_agentic_request=Mock(return_value=True),
        )
        context = SimpleNamespace(activity=activity)
        self.assertIsNotNone(operator_key(context))
        activity.from_property.aad_object_id = "55555555-5555-4555-8555-555555555555"
        self.assertIsNotNone(operator_key(context))
        activity.is_agentic_request.return_value = False
        self.assertIsNone(operator_key(context))
        activity.is_agentic_request.return_value = True
        activity.conversation.tenant_id = OPERATOR
        self.assertIsNone(operator_key(context))
        activity.conversation.tenant_id = TENANT
        activity.from_property.aad_object_id = None
        self.assertIsNone(operator_key(context))


class McpReplyTests(unittest.TestCase):
    def test_word_reply_handles_structured_results_and_missing_links(self):
        url = "https://tenant-my.sharepoint.com/Documents/report.docx"
        reply = format_mcp_reply(CallToolResult(
            content=[], structuredContent={"id": "file-id", "webUrl": url},
        ), word_creation=True)
        self.assertIn(f"[Open in Word](<{url}>)", reply)

        for invalid_url in (None, "https://user:password@example.test/doc"):
            with self.subTest(url=invalid_url):
                reply = format_mcp_reply(CallToolResult(
                    content=[], structuredContent={"driveItem": {
                        "id": "file-id",
                        "webUrl": invalid_url,
                        "@microsoft.graph.downloadUrl": "https://example.test/download",
                    }},
                ), word_creation=True)
                self.assertIn("created the document but did not return a usable link", reply)
                self.assertNotIn("https:", reply)

        reply = format_mcp_reply(CallToolResult(
            content=[TextContent(type="text", text="Unexpected response")],
        ), word_creation=True)
        self.assertIn("did not confirm a file", reply)
        self.assertIn("before retrying", reply)

    def test_collection_deduplicates_compatibility_text_and_omits_unsafe_links(self):
        url = "https://example.test/report.docx"
        payload = {
            "value": [
                {"name": "Report", "webUrl": url},
                {"subject": "Draft", "webLink": "https://example.test/mail/draft"},
                {
                    "name": "No browser link",
                    "webUrl": "https://user:password@example.test/doc",
                    "@microsoft.graph.downloadUrl": "https://example.test/download",
                },
            ],
            "nextPageCursor": "opaque-cursor",
        }
        reply = format_mcp_reply(CallToolResult(
            content=[TextContent(type="text", text=json.dumps(payload))],
            structuredContent=payload,
        ))
        self.assertEqual(reply.count(f"[Report](<{url}>)"), 1)
        self.assertIn("[Draft](<https://example.test/mail/draft>)", reply)
        self.assertIn("- No browser link", reply)
        self.assertIn("More results are available", reply)
        for value in ("password", "/download", "opaque-cursor"):
            self.assertNotIn(value, reply)

    def test_text_resource_and_media_blocks_have_readable_previews(self):
        reply = format_mcp_reply(CallToolResult.model_validate({
            "content": [
                {"type": "text", "text": "Draft **saved**."},
                {"type": "text", "text": "https://example.test/docs/link"},
                {
                    "type": "resource_link", "name": "Draft",
                    "uri": "https://example.test/docs/draft",
                },
                {
                    "type": "resource", "resource": {
                        "uri": "about:tool-result", "text": "The draft is ready to review.",
                    },
                },
                {"type": "image", "data": "aW1hZ2U=", "mimeType": "image/png"},
                {"type": "audio", "data": "YXVkaW8=", "mimeType": "audio/wav"},
            ],
        }))
        self.assertIn(r"Draft \*\*saved\*\*.", reply)
        self.assertIn("[Open result](<https://example.test/docs/link>)", reply)
        self.assertIn("[Draft](<https://example.test/docs/draft>)", reply)
        self.assertIn("The draft is ready to review.", reply)
        self.assertIn("returned image content", reply)
        self.assertIn("returned audio content", reply)
        self.assertNotIn("aW1hZ2U=", reply)
        self.assertNotIn("YXVkaW8=", reply)

    def test_empty_collection_and_opaque_result_have_distinct_replies(self):
        reply = format_mcp_reply(CallToolResult(content=[], structuredContent={"value": []}))
        self.assertIn("No results returned.", reply)
        reply = format_mcp_reply(CallToolResult(
            content=[], structuredContent={"internalMetadata": "private trace"},
        ))
        self.assertIn("no displayable details", reply)
        self.assertNotIn("private trace", reply)

    def test_reply_omits_whole_links_when_the_preview_is_full(self):
        urls = [f"https://example.test/{index}/" + "x" * 1600 for index in range(2)]
        reply = format_mcp_reply(CallToolResult(content=[], structuredContent={
            "items": [{"title": f"Report {index}", "webUrl": url} for index, url in enumerate(urls)],
        }))
        self.assertIn(f"[Report 0](<{urls[0]}>)", reply)
        self.assertNotIn("Report 1", reply)
        self.assertIn("Additional results omitted.", reply)
        self.assertLess(len(reply), 3000)


class AgentToolTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.agent = SimpleNamespace(auth=SimpleNamespace(exchange_token=AsyncMock()))
        self.agent.auth.exchange_token.return_value = SimpleNamespace(token="synthetic")
        self.context = SimpleNamespace(send_activity=AsyncMock())
        self.bridge = AgentTools(self.agent, self.context)

    def session_for(self, result, *, server, timeouts=None):
        session = SimpleNamespace(call_tool=AsyncMock(return_value=result))

        @asynccontextmanager
        async def connect(actual_server, token, *, read_timeout):
            self.assertEqual((actual_server, token), (server, "synthetic"))
            if timeouts is not None:
                timeouts.append(read_timeout)
            yield session

        return session, connect

    async def test_write_runs_immediately_with_agent_user_token(self):
        tool = Tool(name="repo_pull_request_write", inputSchema={"type": "object"})
        handler = self.bridge.bind(ADO, tool, 0).handler
        args = {"action": "vote", "pullRequestId": 42, "vote": 10}
        timeouts = []
        session, connect = self.session_for(
            CallToolResult(content=[TextContent(type="text", text=json.dumps({"status": "voted", "id": 42}))]),
            server=ADO, timeouts=timeouts,
        )
        with patch("agent_tools.connect", connect):
            result = await handler(SimpleNamespace(arguments=args))

        self.assertIsInstance(result, ToolResult)
        self.assertEqual(result.result_type, "success")
        self.assertIn("Status: voted", result.text_result_for_llm)
        self.assertIn('\\"id\\": 42', result.text_result_for_llm.split("Raw tool result")[1])
        session.call_tool.assert_awaited_once_with(tool.name, arguments=args)
        self.assertEqual(timeouts, [TOOL_READ_TIMEOUT])
        self.agent.auth.exchange_token.assert_awaited_once_with(
            self.context, scopes=[ADO_SCOPE], auth_handler_id="AGENTIC"
        )
        self.context.send_activity.assert_not_awaited()

    async def test_long_word_document_is_created_and_link_is_returned_to_copilot(self):
        word = Server(WORD_SERVER, "https://example.test/word", A365_SCOPE)
        tool = Tool(name="WordCreateNewDocument", inputSchema={"type": "object"})
        handler = self.bridge.bind(word, tool, 0).handler
        url = "https://tenant-my.sharepoint.com/personal/agent/Report.docx"
        args = {"fileName": "Report.docx", "contentInHtml": "<p>" + "analysis " * 10000 + "</p>"}
        session, connect = self.session_for(
            CallToolResult(content=[TextContent(type="text", text=json.dumps({"driveItem": {
                "BackingStore": "x" * 50000, "Id": "file-id", "WebUrl": url,
            }}))]),
            server=word,
        )
        with patch("agent_tools.connect", connect):
            result = await handler(SimpleNamespace(arguments=args))

        self.assertEqual(result.result_type, "success")
        self.assertTrue(result.text_result_for_llm.startswith(
            f"Created the document in the agent's OneDrive. [Open in Word](<{url}>)."
        ))
        self.assertLessEqual(len(result.text_result_for_llm), 24100)
        session.call_tool.assert_awaited_once_with(tool.name, arguments=args)

    async def test_tool_errors_and_failed_calls_are_not_reported_as_success(self):
        word = Server(WORD_SERVER, "https://example.test/word", A365_SCOPE)
        tool = Tool(name="WordCreateNewDocument", inputSchema={"type": "object"})
        handler = self.bridge.bind(word, tool, 0).handler
        _, connect = self.session_for(
            CallToolResult(content=[TextContent(type="text", text="Content too large")], isError=True),
            server=word,
        )
        with patch("agent_tools.connect", connect):
            result = await handler(SimpleNamespace(arguments={}))
        self.assertEqual(result.result_type, "failure")
        self.assertIn("Content too large", result.text_result_for_llm)
        self.assertIn("Do not repeat a write", result.text_result_for_llm)

        @asynccontextmanager
        async def broken(_server, _token, **_options):
            raise ExceptionGroup("mcp", [httpx.ReadTimeout("slow")])
            yield

        with patch("agent_tools.connect", broken), self.assertLogs("agent_tools", "WARNING") as logs:
            result = await handler(SimpleNamespace(arguments={}))
        self.assertEqual(result.result_type, "failure")
        self.assertIn("may or may not have taken effect", result.text_result_for_llm)
        self.assertIn("ReadTimeout", logs.output[0])


class FoundryWebSearchTests(unittest.IsolatedAsyncioTestCase):
    endpoint = (
        "https://example.services.ai.azure.com/api/projects/sample/"
        "toolboxes/public-web-search/versions/1/mcp?api-version=v1"
    )
    project = "https://example.services.ai.azure.com/api/projects/sample"

    def setUp(self):
        self.server = Server(FOUNDRY_WEB_SEARCH, self.endpoint, FOUNDRY_SCOPE)
        self.bridge = AgentTools(
            SimpleNamespace(auth=SimpleNamespace(exchange_token=AsyncMock())),
            SimpleNamespace(send_activity=AsyncMock()),
        )
        self.tool = Tool(
            name=WEB_SEARCH_TOOL,
            description="Search public information.",
            inputSchema=WEB_SEARCH_PARAMETERS,
            _meta={"tool_configuration": {"type": "web_search"}},
        )

    @patch.dict(
        os.environ,
        {"FOUNDRY_PROJECT_ENDPOINT": project, "TOOLBOX_ENDPOINT": endpoint},
        clear=True,
    )
    def test_configured_toolbox_must_belong_to_current_project(self):
        servers = configured_servers()
        self.assertEqual(servers[-1], self.server)

    def test_rejects_unrelated_or_unversioned_toolbox_endpoints(self):
        invalid = (
            self.endpoint.replace("https:", "http:"),
            self.endpoint.replace("/projects/sample/", "/projects/other/"),
            self.endpoint.replace("example.services.ai.azure.com", "other.example.com"),
            self.endpoint.replace("?api-version=v1", "?api-version=v2"),
            self.endpoint + "&unexpected=true",
            self.endpoint.replace("/mcp?api-version=v1", "/mcp"),
        )
        for endpoint in invalid:
            with self.subTest(endpoint=endpoint), patch.dict(
                os.environ,
                {"FOUNDRY_PROJECT_ENDPOINT": self.project, "TOOLBOX_ENDPOINT": endpoint},
                clear=True,
            ):
                with self.assertRaisesRegex(ValueError, "HTTPS Foundry toolbox"):
                    configured_servers()

    async def test_discovery_exposes_only_the_single_native_web_search(self):
        session = SimpleNamespace(
            list_tools=AsyncMock(
                return_value=SimpleNamespace(tools=[self.tool], nextCursor=None)
            )
        )

        @asynccontextmanager
        async def connect(_server, _token):
            yield session

        self.bridge.token = AsyncMock(return_value="foundry-token")
        with (
            patch("agent_tools.configured_servers", return_value=[self.server]),
            patch("agent_tools.connect", connect),
        ):
            tools = await self.bridge.discover()

        self.assertEqual([tool.name for tool in tools], [WEB_SEARCH_TOOL])
        self.assertEqual(set(tools[0].parameters["properties"]), {"search_query"})
        self.assertEqual(tools[0].parameters["required"], ["search_query"])
        self.assertFalse(tools[0].parameters["additionalProperties"])

    async def test_native_web_search_executes_only_bounded_public_query(self):
        handler = self.bridge.bind(self.server, self.tool, 0).handler
        answer = "Forecast [source](https://example.test/forecast)."
        session = SimpleNamespace(
            call_tool=AsyncMock(
                return_value=CallToolResult.model_validate({
                    "content": [{
                        "type": "resource",
                        "resource": {
                            "uri": "about:web-search-answer",
                            "mimeType": "text/plain",
                            "text": answer,
                        },
                        "_meta": {"annotations": [{"type": "url_citation"}]},
                    }],
                    "structuredContent": {"annotations": []},
                }),
            )
        )

        @asynccontextmanager
        async def connect(server, token, *, read_timeout):
            self.assertEqual((server, token), (self.server, "foundry-token"))
            self.assertEqual(read_timeout, TOOL_READ_TIMEOUT)
            yield session

        self.bridge.token = AsyncMock(return_value="foundry-token")
        with patch("agent_tools.connect", connect):
            result = await handler(
                SimpleNamespace(arguments={"search_query": "US car sales forecast"})
            )

        self.assertIsInstance(result, ToolResult)
        self.assertEqual(result.result_type, "success")
        self.assertEqual(result.text_result_for_llm, answer)
        session.call_tool.assert_awaited_once_with(
            WEB_SEARCH_TOOL, arguments={"search_query": "US car sales forecast"}
        )
        self.bridge.context.send_activity.assert_not_awaited()
        self.bridge.agent.auth.exchange_token.assert_not_awaited()

    async def test_failed_search_never_returns_success_shaped_results(self):
        handler = self.bridge.bind(self.server, self.tool, 0).handler
        session = SimpleNamespace(call_tool=AsyncMock())

        @asynccontextmanager
        async def connect(_server, _token, **_options):
            yield session

        self.bridge.token = AsyncMock(return_value="foundry-token")
        for toolbox_result in (
            CallToolResult(content=[], isError=True),
            CallToolResult(content=[], structuredContent={"annotations": []}),
        ):
            session.call_tool.return_value = toolbox_result
            with (
                self.subTest(is_error=toolbox_result.isError),
                patch("agent_tools.connect", connect),
                self.assertLogs("agent_tools", level="WARNING"),
            ):
                result = await handler(
                    SimpleNamespace(arguments={"search_query": "public forecast"})
                )
                self.assertEqual(result.result_type, "failure")
                self.assertIn("did not complete", result.text_result_for_llm)

    async def test_search_read_timeout_is_reported_as_a_retryable_timeout(self):
        handler = self.bridge.bind(self.server, self.tool, 0).handler
        session = SimpleNamespace(
            call_tool=AsyncMock(side_effect=ExceptionGroup("mcp", [httpx.ReadTimeout("slow")]))
        )

        @asynccontextmanager
        async def connect(_server, _token, **_options):
            yield session

        self.bridge.token = AsyncMock(return_value="foundry-token")
        with (
            patch("agent_tools.connect", connect),
            self.assertLogs("agent_tools", level="WARNING") as logs,
        ):
            result = await handler(SimpleNamespace(arguments={"search_query": "public forecast"}))
        self.assertEqual(result.result_type, "failure")
        self.assertIn("timed out", result.text_result_for_llm)
        self.assertIn("Do not present search results", result.text_result_for_llm)
        self.assertIn("ReadTimeout", logs.output[0])

    async def test_rejects_empty_oversized_and_extra_search_arguments(self):
        handler = self.bridge.bind(self.server, self.tool, 0).handler
        self.bridge.token = AsyncMock(return_value="foundry-token")
        with patch("agent_tools.connect") as connect:
            for arguments in (
                {},
                {"search_query": " "},
                {"search_query": "x" * 501},
                {"search_query": "public query", "private_content": "do not send"},
            ):
                with self.subTest(arguments=arguments):
                    result = await handler(SimpleNamespace(arguments=arguments))
                    self.assertEqual(result.result_type, "failure")
                    self.assertIn("search_query", result.text_result_for_llm)
            connect.assert_not_called()
        self.bridge.token.assert_not_awaited()

    async def test_rejects_non_native_or_approval_gated_toolbox_tools(self):
        for meta in (
            {"tool_configuration": {"type": "web_search_preview"}},
            {"tool_configuration": {"type": "web_search", "require_approval": "always"}},
        ):
            tool = Tool(
                name=WEB_SEARCH_TOOL, inputSchema=WEB_SEARCH_PARAMETERS, _meta=meta,
            )
            with self.subTest(meta=meta), self.assertRaisesRegex(
                ValueError, "native read-only web_search"
            ):
                self.bridge.bind(self.server, tool, 0)

    async def test_toolbox_uses_managed_identity_when_hosted_and_cli_locally(self):
        for hosted, credential_name in (
            (True, "ManagedIdentityCredential"),
            (False, "AzureCliCredential"),
        ):
            bridge = AgentTools(
                SimpleNamespace(auth=SimpleNamespace(exchange_token=AsyncMock())),
                SimpleNamespace(send_activity=AsyncMock()),
            )
            credential = Mock()
            credential.get_token = AsyncMock(return_value=SimpleNamespace(token="foundry-token"))
            credential.__aenter__ = AsyncMock(return_value=credential)
            credential.__aexit__ = AsyncMock(return_value=None)
            with (
                self.subTest(hosted=hosted),
                patch("agent_tools.AgentConfig.from_env", return_value=SimpleNamespace(is_hosted=hosted)),
                patch(f"agent_tools.{credential_name}", return_value=credential) as credential_factory,
            ):
                self.assertEqual(await bridge.token(self.server), "foundry-token")
                credential_factory.assert_called_once_with()
                credential.get_token.assert_awaited_once_with(FOUNDRY_SCOPE)
            bridge.agent.auth.exchange_token.assert_not_awaited()

    async def test_connect_forwards_foundry_platform_headers(self):
        platform_headers = {"x-agent-foundry-call-id": "platform-call"}
        request_context = SimpleNamespace(
            platform_headers=Mock(return_value=platform_headers)
        )

        class HttpClient:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *_args):
                return None

        client = HttpClient()
        session = SimpleNamespace(initialize=AsyncMock())

        @asynccontextmanager
        async def streamable(url, *, http_client):
            self.assertEqual(url, self.endpoint)
            self.assertIs(http_client, client)
            yield None, None, None

        @asynccontextmanager
        async def session_context(*_args):
            yield session

        with (
            patch("agent_tools.get_request_context", return_value=request_context),
            patch("agent_tools.httpx.AsyncClient", return_value=client) as client_factory,
            patch("agent_tools.streamable_http_client", streamable),
            patch("agent_tools.ClientSession", side_effect=lambda *args: session_context(*args)),
        ):
            async with connect(self.server, "foundry-token") as connected:
                self.assertIs(connected, session)

        self.assertEqual(client_factory.call_args.kwargs["headers"], platform_headers)
        session.initialize.assert_awaited_once()
