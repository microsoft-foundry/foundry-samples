import os
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from microsoft_agents.activity import Activity

import main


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
