import json
import re
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import httpx
from microsoft_agents.activity import Activity

import main
from routine_skill import DELIVERY_EVENT, ROUTINE_API_VERSION, TOOL_NAME, create_routine, routine_tool

OPERATOR = "11111111-1111-4111-8111-111111111111"
OTHER_OPERATOR = "22222222-2222-4222-8222-222222222222"
TENANT = "33333333-3333-4333-8333-333333333333"
INSTANCE = "44444444-4444-4444-8444-444444444444"
AGENT_USER = "55555555-5555-4555-8555-555555555555"
BLUEPRINT = "66666666-6666-4666-8666-666666666666"
PROJECT = "https://example.services.ai.azure.com/api/projects/sample"
ARGS = {
    "cron_expression": "*/5 * * * *",
    "time_zone": "Etc/UTC",
    "prompt": "Write a short reminder to check the demo.",
}


def chat(text, *, operator=OPERATOR):
    return SimpleNamespace(
        send_activity=AsyncMock(),
        activity=Activity.model_validate(
            {
                "id": "incoming-message",
                "type": "message",
                "text": text,
                "channelId": "msteams",
                "serviceUrl": "https://connector.example.test/teams/",
                "from": {"id": "synthetic-sender", "aadObjectId": operator},
                "conversation": {"id": "synthetic-chat", "tenantId": TENANT, "conversationType": "personal"},
                "recipient": {
                    "id": "synthetic-recipient",
                    "role": "agenticUser",
                    "agenticAppId": INSTANCE,
                    "agenticUserId": AGENT_USER,
                    "tenantId": TENANT,
                },
            }
        ),
    )


@patch.dict(
    "os.environ",
    {
        "AUTOPILOT_OPERATOR_IDS": f"{OPERATOR},{OTHER_OPERATOR}",
        "FOUNDRY_PROJECT_ENDPOINT": PROJECT,
        "FOUNDRY_AGENT_NAME": "sample-agent",
        "FOUNDRY_AGENT_BLUEPRINT_CLIENT_ID": BLUEPRINT,
    },
)
class RoutineTests(unittest.IsolatedAsyncioTestCase):
    async def test_chat_preview_then_confirmed_put_and_tool_free_delivery(self):
        requests = []
        bodies = []

        def foundry(request):
            requests.append(request.method)
            self.assertEqual(request.headers["Authorization"], "Bearer synthetic")
            self.assertEqual(request.headers["Foundry-Features"], "Routines=V1Preview")
            self.assertEqual(request.url.params["api-version"], ROUTINE_API_VERSION)
            self.assertTrue(str(request.url).startswith(PROJECT + "/routines/copilot-routine-"))
            if request.method == "GET":
                return httpx.Response(404)
            self.assertEqual(request.headers["If-None-Match"], "*")
            bodies.append(json.loads(request.content))
            return httpx.Response(201, json=bodies[-1])

        http_client = httpx.AsyncClient
        agent = Mock()
        main.register_handlers(agent)
        routes = [call.args for call in agent.add_route.call_args_list]
        delivery_selector, deliver = routes[0]
        operator_selector, on_chat = routes[1]
        request = chat("Every five minutes, ask Copilot to write a short reminder to check the demo.")
        state = Mock(get_value=Mock(return_value=None))

        async def model(_prompt, tools, *, history):
            self.assertEqual(history, [])
            tool = next(tool for tool in tools if tool.name == TOOL_NAME)
            return await tool.handler(SimpleNamespace(arguments=ARGS))

        with (
            patch("main.AgentTools.discover", new=AsyncMock(return_value=[])),
            patch("main.ask_copilot", side_effect=model) as ask,
            patch("routine_skill.DefaultAzureCredential") as credentials,
            patch("routine_skill.httpx.AsyncClient", side_effect=lambda **kw: http_client(
                **kw, transport=httpx.MockTransport(foundry)
            )),
            patch("agent_tools.secrets.token_hex", return_value="0123456789abcdef"),
        ):
            credential = credentials.return_value.__aenter__.return_value
            credential.get_token = AsyncMock(return_value=SimpleNamespace(token="synthetic"))
            self.assertTrue(operator_selector(request))
            await on_chat(request, state)
            self.assertEqual(requests, [])
            preview = request.send_activity.await_args.args[0].text
            self.assertIn("*/5 * * * * (UTC)", preview)
            self.assertIn(ARGS["prompt"], preview)
            code = re.search(r"APPROVE [0-9a-f]{16}", preview)[0]

            await on_chat(chat(code, operator=OTHER_OPERATOR), state)
            self.assertEqual(requests, [])
            confirmation = chat(code)
            await on_chat(confirmation, state)
            self.assertEqual(requests, ["GET", "PUT"])
            self.assertIn("Created routine", confirmation.send_activity.await_args.args[0].text)
            await on_chat(chat(code), state)
            self.assertEqual(requests, ["GET", "PUT"])

            body = bodies[0]
            self.assertEqual(body["triggers"]["schedule"], {
                "type": "schedule", "cron_expression": "*/5 * * * *", "time_zone": "UTC",
            })
            self.assertEqual(body["action"]["type"], "invoke_agent_activityprotocol_api")
            self.assertEqual(body["action"]["agent_name"], "sample-agent")
            event = body["action"]["input"]
            self.assertEqual(event["conversation"]["id"], request.activity.conversation.id)
            self.assertEqual(event["from"]["aadObjectId"], OPERATOR)
            self.assertEqual(event["recipient"]["agenticAppBlueprintId"], BLUEPRINT)
            self.assertEqual(event["name"], DELIVERY_EVENT)
            callback = SimpleNamespace(activity=Activity.model_validate(event), send_activity=AsyncMock())
            self.assertFalse(operator_selector(callback))
            self.assertTrue(delivery_selector(callback))
            ask.side_effect = None
            ask.return_value = "Time to check the demo."
            await deliver(callback, state)
            ask.assert_awaited_with(ARGS["prompt"])
            state.set_value.assert_not_called()
            reply = callback.send_activity.await_args.args[0]
            self.assertEqual(reply.text, "Time to check the demo.")
            self.assertEqual(reply.text_format, "extendedmarkdown")
            self.assertEqual(requests, ["GET", "PUT"])

    async def test_model_cannot_supply_routing_or_propose_too_frequent_schedule(self):
        bridge = SimpleNamespace(context=chat("Schedule this"), proposal=None)
        invoke = routine_tool(bridge).handler
        for args in (
            ARGS | {"agent_name": "other-agent"},
            ARGS | {"cron_expression": "*/1 * * * *"},
            ARGS | {"time_zone": "No/Such_Zone"},
        ):
            with self.subTest(args=args):
                await invoke(SimpleNamespace(arguments=args))
                self.assertIsNone(bridge.proposal)

    async def test_existing_routine_is_not_overwritten(self):
        bridge = SimpleNamespace(context=chat("Schedule this"), proposal=None)
        await routine_tool(bridge).handler(SimpleNamespace(arguments=ARGS))
        client = Mock()
        client.get = AsyncMock(
            return_value=httpx.Response(
                200, request=httpx.Request("GET", PROJECT), json={"enabled": False}
            )
        )
        client.put = AsyncMock()
        with (
            patch("routine_skill.DefaultAzureCredential") as credentials,
            patch("routine_skill.httpx.AsyncClient") as factory,
        ):
            credentials.return_value.__aenter__.return_value.get_token = AsyncMock(
                return_value=SimpleNamespace(token="synthetic")
            )
            factory.return_value.__aenter__.return_value = client
            result = await create_routine(bridge.proposal)
        self.assertIn("No change was made", result)
        client.put.assert_not_awaited()
