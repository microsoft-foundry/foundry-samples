import json
import re
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import httpx
from copilot import ToolResult
from microsoft_agents.activity import Activity

import main
from routine_skill import (
    CREATE_TOOL, DELIVERY_EVENT, LIST_TOOL, ROUTINE_API_VERSION, START_TOOL, STOP_TOOL,
    create_routine, routine_tools, set_routine_enabled,
)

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


def chat(text, *, operator=OPERATOR, chat_id="synthetic-chat"):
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
                "conversation": {"id": chat_id, "tenantId": TENANT, "conversationType": "personal"},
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


async def invoke_tool(bridge, name, args):
    tool = next(tool for tool in routine_tools(bridge) if tool.name == name)
    return await tool.handler(SimpleNamespace(arguments=args))


async def stored_routine(context, *, enabled=True):
    bridge = SimpleNamespace(context=context, proposal=None)
    await invoke_tool(bridge, CREATE_TOOL, ARGS)
    return json.loads(bridge.proposal.body) | {"name": bridge.proposal.name, "enabled": enabled}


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
            tool = next(tool for tool in tools if tool.name == CREATE_TOOL)
            result = await tool.handler(SimpleNamespace(arguments=ARGS))
            self.assertIsInstance(result, ToolResult)
            return result.text_result_for_llm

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
        for args in (
            ARGS | {"agent_name": "other-agent"},
            ARGS | {"cron_expression": "*/1 * * * *"},
            ARGS | {"time_zone": "No/Such_Zone"},
        ):
            with self.subTest(args=args):
                await invoke_tool(bridge, CREATE_TOOL, args)
                self.assertIsNone(bridge.proposal)

    async def test_existing_routine_is_not_overwritten(self):
        bridge = SimpleNamespace(context=chat("Schedule this"), proposal=None)
        await invoke_tool(bridge, CREATE_TOOL, ARGS)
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

    async def test_list_routines_follows_preview_cursor_and_only_returns_current_chat_metadata(self):
        context = chat("List my routines")
        own = await stored_routine(context, enabled=False)
        other_chat = await stored_routine(chat("Schedule", chat_id="another-chat"))
        other_operator = await stored_routine(chat("Schedule", operator=OTHER_OPERATOR))
        other_agent = own | {"action": own["action"] | {"agent_name": "another-agent"}}
        seen = []
        cursor = "opaque/+cursor="

        def foundry(request):
            self.assertEqual(request.method, "GET")
            self.assertEqual(str(request.url.copy_with(query=None)), PROJECT + "/routines")
            self.assertEqual(request.headers["Foundry-Features"], "Routines=V1Preview")
            self.assertEqual(request.url.params["api-version"], ROUTINE_API_VERSION)
            seen.append(request.url.params.get("after"))
            if len(seen) == 1:
                return httpx.Response(200, json={
                    "data": [other_chat, other_operator, other_agent],
                    "has_more": True,
                    "last_id": cursor,
                })
            return httpx.Response(200, json={"data": [own], "has_more": False, "last_id": None})

        http_client = httpx.AsyncClient
        bridge = SimpleNamespace(context=context, proposal=None)
        with (
            patch("routine_skill.DefaultAzureCredential") as credentials,
            patch("routine_skill.httpx.AsyncClient", side_effect=lambda **kw: http_client(
                **kw, transport=httpx.MockTransport(foundry)
            )),
        ):
            credentials.return_value.__aenter__.return_value.get_token = AsyncMock(
                return_value=SimpleNamespace(token="synthetic")
            )
            result = await invoke_tool(bridge, LIST_TOOL, {})
        self.assertEqual(result.result_type, "success")
        self.assertEqual(seen, [None, cursor])
        self.assertIsNone(bridge.proposal)
        self.assertEqual(json.loads(result.text_result_for_llm), {
            "routines": [{
                "name": own["name"],
                "status": "stopped",
                "prompt_preview": ARGS["prompt"],
                "cron_expression": ARGS["cron_expression"],
                "time_zone": "UTC",
            }],
            "partial": False,
        })

    async def test_start_and_stop_require_approval_and_change_only_the_named_owned_routine(self):
        for enabled in (True, False):
            with self.subTest(enabled=enabled):
                await self.check_routine_approval(enabled)

    async def check_routine_approval(self, enabled):
        tool_name, verb, action = (START_TOOL, "Start", "enable") if enabled else (STOP_TOOL, "Stop", "disable")
        own = await stored_routine(chat("Schedule"), enabled=not enabled)
        foreign = await stored_routine(chat("Schedule", chat_id="another-chat"), enabled=not enabled)
        requests = []

        def foundry(request):
            self.assertEqual(request.url.params["api-version"], ROUTINE_API_VERSION)
            self.assertEqual(request.headers["Foundry-Features"], "Routines=V1Preview")
            requests.append((request.method, str(request.url.copy_with(query=None))))
            if request.method == "GET":
                return httpx.Response(200, json=foreign if request.url.path.endswith(foreign["name"]) else own)
            self.assertEqual(request.content, b"")
            return httpx.Response(200, json=own | {"enabled": enabled})

        http_client = httpx.AsyncClient
        agent = Mock()
        main.register_handlers(agent)
        _, on_chat = agent.add_route.call_args_list[1].args
        state = Mock(get_value=Mock(return_value=None))
        bridge = SimpleNamespace(context=chat(f"{verb} it"), proposal=None)
        rejected = await invoke_tool(bridge, tool_name, {"name": "../routines"})
        self.assertEqual(rejected.result_type, "failure")
        self.assertIsNone(bridge.proposal)

        async def model(prompt, tools, *, history):
            tool = next(tool for tool in tools if tool.name == tool_name)
            result = await tool.handler(SimpleNamespace(arguments={"name": prompt.removeprefix(f"{verb} ")}))
            return result.text_result_for_llm

        with (
            patch("main.AgentTools.discover", new=AsyncMock(side_effect=list)),
            patch("main.ask_copilot", side_effect=model),
            patch("routine_skill.DefaultAzureCredential") as credentials,
            patch("routine_skill.httpx.AsyncClient", side_effect=lambda **kw: http_client(
                **kw, transport=httpx.MockTransport(foundry)
            )),
            patch("agent_tools.secrets.token_hex", return_value="0123456789abcdef"),
        ):
            credentials.return_value.__aenter__.return_value.get_token = AsyncMock(
                return_value=SimpleNamespace(token="synthetic")
            )
            request = chat(f"{verb} {foreign['name']}")
            await on_chat(request, state)
            self.assertEqual(requests, [])
            confirmation = chat("APPROVE 0123456789abcdef")
            await on_chat(confirmation, state)
            self.assertIn("No change was made", confirmation.send_activity.await_args.args[0].text)

            request = chat(f"{verb} {own['name']}")
            await on_chat(request, state)
            preview = request.send_activity.await_args.args[0].text
            self.assertIn(own["name"], preview)
            self.assertIn("existing schedule" if enabled else "without deleting", preview)
            code = re.search(r"APPROVE [0-9a-f]{16}", preview)[0]
            self.assertEqual(requests, [("GET", f"{PROJECT}/routines/{foreign['name']}")])
            await on_chat(chat(code, operator=OTHER_OPERATOR), state)
            self.assertEqual(len(requests), 1)

            confirmation = chat(code)
            await on_chat(confirmation, state)
            outcome = "Started" if enabled else "Stopped"
            self.assertIn(f"{outcome} routine {own['name']}", confirmation.send_activity.await_args.args[0].text)
            await on_chat(chat(code), state)

        self.assertEqual(requests, [
            ("GET", f"{PROJECT}/routines/{foreign['name']}"),
            ("GET", f"{PROJECT}/routines/{own['name']}"),
            ("POST", f"{PROJECT}/routines/{own['name']}:{action}"),
        ])

    async def test_start_and_stop_do_not_repeat_or_claim_an_unconfirmed_change(self):
        for enabled, tool_name, action, status in (
            (True, START_TOOL, "enable", "enabled"), (False, STOP_TOOL, "disable", "stopped"),
        ):
            with self.subTest(enabled=enabled):
                await self.check_noop_and_unconfirmed_change(enabled, tool_name, action, status)

    async def check_noop_and_unconfirmed_change(self, enabled, tool_name, action, status):
        context = chat("Change routine")
        routine = await stored_routine(context)
        bridge = SimpleNamespace(context=context, proposal=None)
        await invoke_tool(bridge, tool_name, {"name": routine["name"]})
        client = Mock(get=AsyncMock(), post=AsyncMock())
        url = f"{PROJECT}/routines/{routine['name']}"
        with patch("routine_skill._routines_client") as connect:
            connect.return_value.__aenter__.return_value = (client, f"{PROJECT}/routines")
            client.get.return_value = httpx.Response(
                200, request=httpx.Request("GET", url), json=routine | {"enabled": enabled},
            )
            self.assertIn(f"already {status}", await set_routine_enabled(context, bridge.proposal))
            client.post.assert_not_awaited()

            unchanged = routine | {"enabled": not enabled}
            client.get.return_value = httpx.Response(200, request=httpx.Request("GET", url), json=unchanged)
            client.post.return_value = httpx.Response(
                200, request=httpx.Request("POST", f"{url}:{action}"), json=unchanged,
            )
            with self.assertRaisesRegex(RuntimeError, f"did not confirm the routine {action} operation"):
                await set_routine_enabled(context, bridge.proposal)
            client.post.assert_awaited_once_with(f"{url}:{action}")
