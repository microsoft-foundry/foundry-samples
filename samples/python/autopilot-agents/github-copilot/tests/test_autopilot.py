import json
import os
import unittest
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock, patch

import httpx
from aiohttp import ClientSession
from mcp.types import CallToolResult, TextContent, Tool as McpTool
from microsoft_agents.activity import Activity
from microsoft_agents.authentication.msal import MsalAuth
from microsoft_agents.hosting.core import ConversationState, MemoryStorage, TurnState
from microsoft_agents.hosting.core.authorization import AuthenticationConstants

import main
from agent_tools import A365_SCOPE, ADO_SCOPE, WORD_SERVER, Server, configured_servers
from routine_skill import LIST_TOOL, routine_tools


class TeamsIngressTests(unittest.IsolatedAsyncioTestCase):
    async def test_hosted_agentic_operator_message_uses_agent_user_tokens_and_replies(self):
        tenant = "11111111-1111-4111-8111-111111111111"
        instance = "22222222-2222-4222-8222-222222222222"
        blueprint = "33333333-3333-4333-8333-333333333333"
        agent_user = "44444444-4444-4444-8444-444444444444"
        operator = "55555555-5555-4555-8555-555555555555"
        connector_scope = AuthenticationConstants.APX_PRODUCTION_SCOPE
        env = {
            "FOUNDRY_HOSTING_ENVIRONMENT": "test",
            "FOUNDRY_AGENT_TENANT_ID": tenant,
            "FOUNDRY_AGENT_BLUEPRINT_CLIENT_ID": blueprint,
            "AZURE_DEVOPS_ORGANIZATION": "test-org",
            "AGENTAPPLICATION__USERAUTHORIZATION__HANDLERS__AGENTIC__TYPE": "AgenticUserAuthorization",
            "AGENTAPPLICATION__USERAUTHORIZATION__HANDLERS__AGENTIC__SETTINGS__SCOPES": A365_SCOPE,
        }
        payload = {
            "id": "incoming-message",
            "type": "message",
            "text": "Hello",
            "channelId": "msteams",
            "serviceUrl": "https://connector.example.test/teams/",
            "from": {"id": "sender", "aadObjectId": operator},
            "conversation": {"id": "test-chat", "tenantId": tenant, "conversationType": "personal"},
            "recipient": {
                "id": "recipient",
                "role": "agenticUser",
                "agenticAppId": instance,
                "agenticUserId": agent_user,
                "tenantId": tenant,
            },
        }
        tokens = {
            connector_scope: "connector-test-token",
            A365_SCOPE: "agent365-test-token",
            ADO_SCOPE: "devops-test-token",
        }

        async def discover_without_mcp_network(bridge):
            server = next(server for server in configured_servers() if server.scope == ADO_SCOPE)
            self.assertEqual(await bridge.token(server), tokens[ADO_SCOPE])
            return []

        reply_response = MagicMock(
            status=200, text=AsyncMock(return_value='{"id":"reply"}'),
            json=AsyncMock(return_value={"id": "reply"}),
        )
        reply_response.__aenter__.return_value = reply_response
        reply = "**Available tools**\n\n- Calendar\n- [Word](https://example.test/word)"
        with (
            patch.dict(os.environ, env, clear=True),
            patch("main.configure_observability"),
            patch("azure.ai.agentserver.activity._foundry_storage.FoundryStorage", return_value=MemoryStorage()),
            patch.object(
                MsalAuth, "get_agentic_user_token", new_callable=AsyncMock,
                side_effect=lambda _tenant, _instance, _user, scopes: tokens[scopes[0]],
            ) as mint,
            patch.object(ClientSession, "_request", autospec=True, return_value=reply_response) as send,
            patch("main.AgentTools.discover", autospec=True, side_effect=discover_without_mcp_network),
            patch("main.ask_copilot", new_callable=AsyncMock, return_value=reply) as ask,
        ):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=main.build_app()), base_url="http://testserver",
            ) as client:
                response = await client.post("/activity/messages", json=payload)

        self.assertEqual(response.status_code, 202, response.text)
        mint.assert_any_await(tenant, instance, agent_user, [connector_scope])
        mint.assert_any_await(tenant, instance, agent_user, [A365_SCOPE])
        mint.assert_any_await(tenant, instance, agent_user, [ADO_SCOPE])
        ask.assert_awaited_once()
        send.assert_awaited_once()
        self.assertEqual(send.call_args.args[0].headers["Authorization"], "Bearer connector-test-token")
        self.assertEqual(send.call_args.kwargs["json"]["text"], reply)
        self.assertEqual(send.call_args.kwargs["json"]["textFormat"], "extendedmarkdown")


class TeamsRoutingTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        agent = Mock()
        main.register_handlers(agent)
        self.selector, self.handler = agent.add_route.call_args.args

    def test_only_selects_teams_direct_messages(self):
        for channel, conversation, kind, expected in [
            ("msteams", "personal", "message", True),
            ("msteams", "groupChat", "message", False),
            ("msteams", "channel", "message", False),
            ("msteams", "personal", "typing", False),
            ("webchat", "personal", "message", False),
        ]:
            with self.subTest(channel=channel, conversation=conversation, kind=kind):
                activity = Activity(
                    channel_id=channel,
                    conversation={"id": "example", "conversationType": conversation},
                    type=kind,
                )
                self.assertEqual(self.selector(SimpleNamespace(activity=activity)), expected)

    @patch("main.ask_copilot", new_callable=AsyncMock, return_value="A reply")
    async def test_replies_only_to_nonblank_text(self, ask_copilot):
        state = Mock(get_value=Mock(return_value=None))
        context = SimpleNamespace(
            activity=Activity(type="message", text="  "), send_activity=AsyncMock()
        )
        await self.handler(context, state)
        ask_copilot.assert_not_awaited()
        context.send_activity.assert_not_awaited()

        context.activity.text = "  A question  "
        await self.handler(context, state)
        ask_copilot.assert_awaited_once_with("A question", history=[])
        context.send_activity.assert_awaited_once_with(
            Activity(type="message", text="A reply", text_format="extendedmarkdown")
        )

    @patch("main.ask_copilot", new_callable=AsyncMock, side_effect=RuntimeError("private detail"))
    async def test_model_failure_sends_generic_reply(self, _ask_copilot):
        state = Mock(get_value=Mock(return_value=None))
        context = SimpleNamespace(
            activity=Activity(type="message", text="A question"), send_activity=AsyncMock()
        )
        with self.assertLogs(main.logger, level="WARNING") as logs:
            await self.handler(context, state)

        context.send_activity.assert_awaited_once_with(
            Activity(
                type="message",
                text="Sorry, I couldn't answer that message. Try again shortly.",
                text_format="plain",
            )
        )
        self.assertNotIn("private detail", logs.output[0])
        state.set_value.assert_not_called()

    @patch("main.ask_copilot", new_callable=AsyncMock, return_value="The project is Orion.")
    async def test_history_survives_new_turns_and_stays_in_its_teams_chat(self, ask):
        storage = MemoryStorage()

        async def turn(handler, chat_id, prompt):
            context = SimpleNamespace(
                activity=Activity(
                    type="message", text=prompt, channel_id="msteams",
                    conversation={"id": chat_id, "conversationType": "personal"},
                ),
                turn_state={},
                send_activity=AsyncMock(),
            )
            state = TurnState(ConversationState(storage))
            await state.conversation.load(context)
            await handler(context, state)
            await state.conversation.save(context)

        await turn(self.handler, "first", "The project is Orion.")
        new_agent = Mock()
        main.register_handlers(new_agent)
        _, new_handler = new_agent.add_route.call_args.args
        await turn(new_handler, "other", "What project?")
        ask.assert_awaited_with("What project?", history=[])
        await turn(new_handler, "first", "What project?")
        ask.assert_awaited_with(
            "What project?", history=[{"user": "The project is Orion.", "assistant": "The project is Orion."}],
        )

    @patch("main.ask_copilot", new_callable=AsyncMock)
    async def test_history_keeps_only_recent_bounded_exchanges(self, ask):
        history = [{"user": str(i), "assistant": "reply"} for i in range(8)]
        state = Mock(get_value=Mock(return_value=history))
        prompt, reply = "a" * 2001, "b" * 2001
        ask.return_value = reply
        context = SimpleNamespace(
            activity=Activity(type="message", text=prompt), send_activity=AsyncMock()
        )
        await self.handler(context, state)
        ask.assert_awaited_once_with(prompt, history=history)
        self.assertEqual(context.send_activity.await_args.args[0].text, reply)
        state.set_value.assert_called_once_with(
            main.CHAT_HISTORY, history[1:] + [{"user": prompt[:2000], "assistant": reply[:2000]}],
        )


class OperatorReplyTests(unittest.IsolatedAsyncioTestCase):
    async def test_tool_runs_in_the_same_turn_without_an_approve_command(self):
        agent = Mock()
        agent.auth.exchange_token = AsyncMock(return_value=SimpleNamespace(token="synthetic"))
        main.register_handlers(agent)
        _, handler = agent.add_route.call_args_list[1].args
        context = SimpleNamespace(
            activity=Activity(type="message", text="Create a Word report about the demo."),
            send_activity=AsyncMock(),
        )
        state = Mock(get_value=Mock(return_value=None))
        server = Server(WORD_SERVER, "https://example.test/mcp", A365_SCOPE)
        tool = McpTool(name="CreateDocument", inputSchema={"type": "object"})
        args = {"fileName": "Report.docx", "contentInHtml": "<p>" + "x" * 5000 + "</p>"}
        url = "https://tenant-my.sharepoint.com/personal/agent/Report.docx?arg=(report)&view=1"
        session = SimpleNamespace(
            list_tools=AsyncMock(return_value=SimpleNamespace(tools=[tool], nextCursor=None)),
            call_tool=AsyncMock(return_value=CallToolResult(content=[TextContent(
                type="text",
                text=json.dumps({"driveItem": {"Id": "file-id", "Name": "Report.docx", "WebUrl": url}}),
            )])),
        )

        @asynccontextmanager
        async def connect(_server, _token, **_options):
            yield session

        async def model(_prompt, tools, *, history):
            result = await tools[0].handler(SimpleNamespace(arguments=args))
            return result.text_result_for_llm.split("\n\n")[0]

        with (
            patch("main.operator_key", return_value=("operator", "chat")),
            patch("agent_tools.configured_servers", return_value=[server]),
            patch("agent_tools.connect", connect),
            patch("main.ask_copilot", side_effect=model) as ask,
        ):
            await handler(context, state)

        ask.assert_awaited_once()
        session.call_tool.assert_awaited_once_with("CreateDocument", arguments=args)
        context.send_activity.assert_awaited_once()
        reply = context.send_activity.await_args.args[0]
        self.assertEqual(reply.text_format, "extendedmarkdown")
        self.assertEqual(
            reply.text, f"Created the document in the agent's OneDrive. [Open in Word](<{url}>).",
        )
        self.assertNotIn("APPROVE", reply.text)

    @patch("main.operator_key", return_value=("operator", "chat"))
    @patch("main.AgentTools.discover", new_callable=AsyncMock, return_value=[])
    async def test_reply_preserves_markdown_list_and_link(self, _discover, _operator_key):
        agent = Mock()
        main.register_handlers(agent)
        _, handler = agent.add_route.call_args_list[1].args
        context = SimpleNamespace(
            activity=Activity(type="message", text="What tools can you call?"),
            send_activity=AsyncMock(),
        )
        reply = "**Available tools**\n\n- Calendar\n- [Word](https://example.test/word)"
        operator_history = [{"user": "What can you do?", "assistant": "I can help with Office."}]
        state = Mock(get_value=Mock(side_effect={
            main.CHAT_HISTORY: [{"user": "other mode", "assistant": "other reply"}],
            main.OPERATOR_HISTORY: operator_history,
        }.get))
        with patch("main.ask_copilot", new=AsyncMock(return_value=reply)) as ask:
            await handler(context, state)

        self.assertEqual(ask.await_args.kwargs["history"], operator_history)
        state.set_value.assert_called_once_with(main.OPERATOR_HISTORY, operator_history + [
            {"user": context.activity.text, "assistant": reply},
        ])
        context.send_activity.assert_awaited_once_with(
            Activity(type="message", text=reply, text_format="extendedmarkdown")
        )


class CopilotTurnTests(unittest.IsolatedAsyncioTestCase):
    @patch.dict(
        os.environ,
        {
            "FOUNDRY_PROJECT_ENDPOINT": "https://example.services.ai.azure.com/api/projects/sample",
            "AZURE_AI_MODEL_DEPLOYMENT_NAME": "sample-model",
        },
    )
    @patch("main.DefaultAzureCredential")
    @patch("main.CopilotClient")
    async def test_skill_instructions_are_passed_only_with_the_routine_tool(self, sdk, credentials):
        credentials.return_value.__aenter__.return_value.get_token = AsyncMock(
            return_value=SimpleNamespace(token="test-token")
        )
        client = sdk.return_value.__aenter__.return_value
        client.create_session = AsyncMock()
        client.create_session.return_value.__aenter__.return_value.send_and_wait = AsyncMock(
            return_value=SimpleNamespace(data=SimpleNamespace(content="A reply"))
        )
        tools = routine_tools(Mock())
        history = [{"user": "Can you schedule reminders?", "assistant": "Yes."}]
        await main.ask_copilot("Schedule a recurring prompt.", tools, history=history)
        config = client.create_session.call_args.kwargs
        self.assertIn("# Manage routines from chat", config["system_message"]["content"])
        self.assertEqual(config["tools"], tools)
        session = client.create_session.return_value.__aenter__.return_value
        self.assertEqual(json.loads(session.send_and_wait.await_args.args[0]), {
            "history": history, "current_message": "Schedule a recurring prompt.",
        })

        await main.ask_copilot("List my routines.", [next(tool for tool in tools if tool.name == LIST_TOOL)])
        config = client.create_session.call_args.kwargs
        self.assertIn("# Manage routines from chat", config["system_message"]["content"])

        await main.ask_copilot("This is a scheduled prompt.")
        config = client.create_session.call_args.kwargs
        self.assertNotIn("# Manage routines from chat", config["system_message"]["content"])
        self.assertIsNone(config["tools"])

    @patch.dict(
        os.environ,
        {
            "FOUNDRY_PROJECT_ENDPOINT": "https://example.services.ai.azure.com/api/projects/sample",
            "AZURE_AI_MODEL_DEPLOYMENT_NAME": "sample-model",
        },
    )
    @patch("main.DefaultAzureCredential")
    @patch("main.CopilotClient")
    async def test_event_listener_enables_reasoning_summary_streaming(self, sdk, credentials):
        credentials.return_value.__aenter__.return_value.get_token = AsyncMock(
            return_value=SimpleNamespace(token="test-token")
        )
        client = sdk.return_value.__aenter__.return_value
        client.create_session = AsyncMock()
        session = client.create_session.return_value.__aenter__.return_value
        session.on = Mock()
        session.send_and_wait = AsyncMock(
            return_value=SimpleNamespace(data=SimpleNamespace(content="A reply"))
        )

        await main.ask_copilot("A question")
        config = client.create_session.call_args.kwargs
        self.assertFalse(config["streaming"])
        self.assertNotIn("reasoning_summary", config)
        session.on.assert_not_called()

        listener = Mock()
        await main.ask_copilot("A question", on_event=listener)
        config = client.create_session.call_args.kwargs
        self.assertTrue(config["streaming"])
        self.assertEqual(config["reasoning_summary"], "concise")
        session.on.assert_called_once_with(listener)

    @patch.dict(
        os.environ,
        {
            "FOUNDRY_PROJECT_ENDPOINT": "https://example.services.ai.azure.com/api/projects/sample",
            "AZURE_AI_MODEL_DEPLOYMENT_NAME": "sample-model",
        },
    )
    @patch("main.DefaultAzureCredential")
    @patch("main.CopilotClient")
    async def test_rejected_reasoning_summary_falls_back_to_a_normal_turn(self, sdk, credentials):
        credentials.return_value.__aenter__.return_value.get_token = AsyncMock(
            return_value=SimpleNamespace(token="test-token")
        )
        client = sdk.return_value.__aenter__.return_value
        session = MagicMock()
        turn = session.__aenter__.return_value
        turn.on = Mock()
        turn.send_and_wait = AsyncMock(
            return_value=SimpleNamespace(data=SimpleNamespace(content="A reply"))
        )
        client.create_session = AsyncMock(side_effect=[ValueError("reasoningSummary"), session])

        reply = await main.ask_copilot("A question", on_event=Mock())

        self.assertEqual(reply, "A reply")
        first, second = (call.kwargs for call in client.create_session.call_args_list)
        self.assertEqual(first["reasoning_summary"], "concise")
        self.assertFalse(second["streaming"])
        self.assertNotIn("reasoning_summary", second)
        turn.on.assert_not_called()
        turn.send_and_wait.assert_awaited_once()

    @patch.dict(
        os.environ,
        {
            "FOUNDRY_PROJECT_ENDPOINT": "https://example.services.ai.azure.com/api/projects/sample/",
            "AZURE_AI_MODEL_DEPLOYMENT_NAME": "sample-model",
        },
    )
    @patch("main.DefaultAzureCredential")
    @patch("main.CopilotClient")
    async def test_turn_uses_foundry_and_releases_resources_on_timeout(self, sdk, credentials):
        credential = credentials.return_value.__aenter__.return_value
        credential.get_token = AsyncMock(return_value=SimpleNamespace(token="test-token"))
        client = sdk.return_value.__aenter__.return_value
        client.create_session = AsyncMock()
        session = client.create_session.return_value.__aenter__.return_value
        session.send_and_wait = AsyncMock(side_effect=TimeoutError)

        with self.assertRaises(TimeoutError):
            await main.ask_copilot("A question")

        credential.get_token.assert_awaited_once_with("https://ai.azure.com/.default")
        config = client.create_session.call_args.kwargs
        self.assertEqual(config["model"], "sample-model")
        self.assertEqual(config["provider"]["wire_api"], "responses")
        self.assertEqual(config["provider"]["bearer_token"], "test-token")
        self.assertEqual(
            config["provider"]["base_url"],
            "https://example.services.ai.azure.com/api/projects/sample",
        )
        self.assertEqual(config["available_tools"], [])
        self.assertEqual(set(config["excluded_tools"]), {"builtin:*", "mcp:*"})
        session.send_and_wait.assert_awaited_once()
        self.assertEqual(json.loads(session.send_and_wait.await_args.args[0]), {
            "history": [], "current_message": "A question",
        })
        self.assertEqual(session.send_and_wait.await_args.kwargs, {"timeout": main.COPILOT_TURN_TIMEOUT})
        client.create_session.return_value.__aexit__.assert_awaited_once()
        sdk.return_value.__aexit__.assert_awaited_once()
        self.assertFalse(Path(sdk.call_args.kwargs["base_directory"]).exists())
