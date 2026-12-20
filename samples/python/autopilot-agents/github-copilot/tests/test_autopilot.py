import os
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock, patch

import httpx
from aiohttp import ClientSession
from microsoft_agents.activity import Activity
from microsoft_agents.authentication.msal import MsalAuth
from microsoft_agents.hosting.core import MemoryStorage
from microsoft_agents.hosting.core.authorization import AuthenticationConstants

import main
from agent_tools import A365_SCOPE, ADO_SCOPE, configured_servers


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
            "AUTOPILOT_OPERATOR_IDS": operator,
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
            patch("main.ask_copilot", new_callable=AsyncMock, return_value="A reply") as ask,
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
        self.assertEqual(send.call_args.kwargs["json"]["text"], "A reply")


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
        context = SimpleNamespace(
            activity=Activity(type="message", text="  "), send_activity=AsyncMock()
        )
        await self.handler(context, None)
        ask_copilot.assert_not_awaited()
        context.send_activity.assert_not_awaited()

        context.activity.text = "  A question  "
        await self.handler(context, None)
        ask_copilot.assert_awaited_once_with("A question")
        context.send_activity.assert_awaited_once_with("A reply")

    @patch("main.ask_copilot", new_callable=AsyncMock, side_effect=RuntimeError("private detail"))
    async def test_model_failure_sends_generic_reply(self, _ask_copilot):
        context = SimpleNamespace(
            activity=Activity(type="message", text="A question"), send_activity=AsyncMock()
        )
        with self.assertLogs(main.logger, level="WARNING") as logs:
            await self.handler(context, None)

        context.send_activity.assert_awaited_once_with(
            "Sorry, I couldn't answer that message. Try again shortly."
        )
        self.assertNotIn("private detail", logs.output[0])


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
        proposal_tool = main.routine_tool(Mock())
        await main.ask_copilot("Schedule a recurring prompt.", [proposal_tool])
        config = client.create_session.call_args.kwargs
        self.assertIn("# Create a routine from chat", config["system_message"]["content"])
        self.assertEqual(config["tools"], [proposal_tool])

        await main.ask_copilot("This is a scheduled prompt.")
        config = client.create_session.call_args.kwargs
        self.assertNotIn("# Create a routine from chat", config["system_message"]["content"])
        self.assertIsNone(config["tools"])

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
        session.send_and_wait.assert_awaited_once_with("A question", timeout=45)
        client.create_session.return_value.__aexit__.assert_awaited_once()
        sdk.return_value.__aexit__.assert_awaited_once()
        self.assertFalse(Path(sdk.call_args.kwargs["base_directory"]).exists())
