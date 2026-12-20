import json
import unittest
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from mcp.types import Tool

from agent_tools import ADO_SCOPE, AgentTools, Approvals, Proposal, Server, operator_key

ADO = Server("azure-devops", "https://mcp.dev.azure.com/example", ADO_SCOPE)
OPERATOR = "11111111-1111-4111-8111-111111111111"
TENANT = "22222222-2222-4222-8222-222222222222"


class OperatorTests(unittest.TestCase):
    @patch.dict("os.environ", {"AUTOPILOT_OPERATOR_IDS": OPERATOR})
    def test_requires_allowlisted_sender_and_matching_agentic_tenant(self):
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
        activity.is_agentic_request.return_value = False
        self.assertIsNone(operator_key(context))
        activity.is_agentic_request.return_value = True
        activity.conversation.tenant_id = OPERATOR
        self.assertIsNone(operator_key(context))
        activity.conversation.tenant_id = TENANT
        activity.from_property.aad_object_id = TENANT
        self.assertIsNone(operator_key(context))


class AgentToolTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.agent = SimpleNamespace(auth=SimpleNamespace(exchange_token=AsyncMock()))
        self.agent.auth.exchange_token.return_value = SimpleNamespace(token="synthetic")
        self.context = SimpleNamespace(send_activity=AsyncMock())
        self.bridge = AgentTools(self.agent, self.context)

    async def test_write_is_only_proposed_then_uses_fresh_agent_user_token(self):
        tool = Tool(name="repo_pull_request_write", inputSchema={"type": "object"})
        handler = self.bridge.bind(ADO, tool, 0).handler
        args = {"action": "vote", "pullRequestId": 42, "vote": 10}
        with patch("agent_tools.connect") as connect:
            await handler(SimpleNamespace(arguments=args))
            connect.assert_not_called()
        self.agent.auth.exchange_token.assert_not_awaited()

        session = Mock()
        session.call_tool = AsyncMock(
            return_value=SimpleNamespace(isError=False, model_dump_json=Mock(return_value="{}"))
        )

        @asynccontextmanager
        async def connect(server, token):
            self.assertEqual((server, token), (ADO, "synthetic"))
            yield session

        with patch("agent_tools.connect", connect), patch(
            "agent_tools.configured_servers", return_value=[ADO]
        ):
            await self.bridge.confirm(self.bridge.proposal)
        self.agent.auth.exchange_token.assert_awaited_once_with(
            self.context, scopes=[ADO_SCOPE], auth_handler_id="AGENTIC"
        )
        session.call_tool.assert_awaited_once_with(tool.name, arguments=args)

    @patch("agent_tools.secrets.token_hex", return_value="0123456789abcdef")
    async def test_preview_binds_exact_arguments_and_is_single_use(self, _):
        approver = Approvals()
        proposal = Proposal(ADO, "pipelines_write", json.dumps({"action": "queue_build", "id": 1}))
        await approver.preview(self.context, ("operator", "conversation"), proposal)
        preview = self.context.send_activity.await_args.args[0].text
        self.assertIn(proposal.arguments, preview)
        self.assertIn("APPROVE 0123456789abcdef", preview)
        self.assertIsNone(approver.consume("0123456789abcdef", ("someone else", "conversation")))
        self.assertEqual(
            approver.consume("0123456789abcdef", ("operator", "conversation")), proposal
        )
        self.assertIsNone(approver.consume("0123456789abcdef", ("operator", "conversation")))

    @patch("agent_tools.secrets.token_hex", return_value="0123456789abcdef")
    async def test_failed_preview_cannot_be_confirmed(self, _):
        approver = Approvals()
        self.context.send_activity.side_effect = TimeoutError
        with self.assertRaises(TimeoutError):
            await approver.preview(self.context, ("operator",), Proposal(ADO, "tool", "{}"))
        self.assertIsNone(approver.consume("0123456789abcdef", ("operator",)))
