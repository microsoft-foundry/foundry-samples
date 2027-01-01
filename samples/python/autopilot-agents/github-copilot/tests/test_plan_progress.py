import asyncio
import os
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from copilot.session_events import (
    AssistantReasoningData,
    AssistantReasoningDeltaData,
    ToolExecutionCompleteData,
    ToolExecutionStartData,
)
from microsoft_agents.activity import Activity
from microsoft_agents.hosting.core.connector import ConnectorClientBase

import plan_progress
from plan_progress import PlanProgress


def teams_context(connector=None, *, activity_id="incoming"):
    activity = Activity.model_validate({
        "id": activity_id,
        "type": "message",
        "text": "Hello",
        "channelId": "msteams",
        "serviceUrl": "https://connector.example.test/teams/",
        "from": {"id": "sender"},
        "recipient": {"id": "agent"},
        "conversation": {"id": "chat", "conversationType": "personal"},
    })
    services = {ConnectorClientBase: connector} if connector else {}
    return SimpleNamespace(activity=activity, services=services, send_activity=AsyncMock())


def fake_connector(send=None):
    return SimpleNamespace(conversations=SimpleNamespace(
        send_to_conversation=AsyncMock(side_effect=send),
    ))


def event(data):
    return SimpleNamespace(data=data)


def wire(activity):
    return activity.model_dump(by_alias=True, exclude_unset=True, mode="json")["entities"][0]


def plans(connector):
    return [
        (call.args[0], call.args[1])
        for call in connector.conversations.send_to_conversation.await_args_list
    ]


@patch.object(plan_progress, "UPDATE_INTERVAL", 0)
@patch.dict(os.environ, {"TEAMS_REASONING_PROGRESS": "true"})
class PlanProgressTests(unittest.IsolatedAsyncioTestCase):
    async def test_streams_reasoning_and_tools_then_completes_plan(self):
        connector = fake_connector()
        context = teams_context(connector)
        async with PlanProgress(context) as progress:
            on_event = progress.copilot_options()["on_event"]
            thread = threading.Thread(target=lambda: [
                on_event(event(AssistantReasoningDeltaData("**Planning search**\nCheck", "r1"))),
                on_event(event(AssistantReasoningDeltaData(" sources.", "r1"))),
            ])
            thread.start()
            thread.join()
            await asyncio.sleep(0.05)
            progress.handle(event(ToolExecutionStartData("call-1", "web_search", arguments={"q": "secret"})))
            await asyncio.sleep(0.05)
            progress.handle(event(ToolExecutionCompleteData(False, "call-1")))
            progress.handle(event(AssistantReasoningData("**Answering**\nSummarize.", "r2")))
            await progress.finish("**Done**")

        sent = plans(connector)
        self.assertTrue(all(conversation == "chat" for conversation, _ in sent))
        self.assertTrue(all(activity.reply_to_id == "incoming" for _, activity in sent))
        updates = [wire(activity) for _, activity in sent]
        self.assertEqual([activity.type for _, activity in sent][-1], "message")
        self.assertTrue(all(activity.type == "typing" for _, activity in sent[:-1]))
        self.assertEqual([update["planType"] for update in updates][0], "start")
        self.assertTrue(all(update["planType"] == "continue" for update in updates[1:-1]))
        self.assertEqual(updates[-1], {"type": "planInfo", "planType": "complete"})
        self.assertEqual(sent[-1][1].text, "**Done**")
        self.assertEqual(sent[-1][1].text_format, "extendedmarkdown")

        latest = {}
        for update in updates[:-1]:
            for step in update["steps"]:
                previous = latest.get(step["id"])
                self.assertEqual(step["version"], previous["version"] + 1 if previous else 1)
                latest[step["id"]] = step
            self.assertLessEqual(
                sum(step["status"] == "active" for step in latest.values()), 1,
            )
        self.assertEqual(latest["reasoning-r1"]["title"], "Planning search")
        self.assertEqual(latest["reasoning-r1"]["description"], "Check sources.")
        self.assertEqual(latest["tool-1"]["title"], "Searching the web")
        self.assertEqual(latest["tool-1"]["description"], "The tool did not complete.")
        self.assertNotIn("secret", str(updates))
        self.assertEqual(latest["reasoning-r2"]["title"], "Answering")
        self.assertTrue(all(step["status"] == "completed" for step in latest.values()))
        context.send_activity.assert_not_awaited()

    async def test_rejected_start_falls_back_to_normal_reply(self):
        connector = fake_connector(RuntimeError("not enabled"))
        context = teams_context(connector)
        async with PlanProgress(context) as progress:
            progress.handle(event(AssistantReasoningDeltaData("Thinking", "r1")))
            await asyncio.sleep(0.05)
            await progress.finish("Answer")

        connector.conversations.send_to_conversation.assert_awaited_once()
        reply = context.send_activity.await_args.args[0]
        self.assertEqual(reply.text, "Answer")
        self.assertIsNone(reply.entities)

    async def test_failed_update_still_completes_plan(self):
        calls = 0

        async def send(*_args):
            nonlocal calls
            calls += 1
            if calls == 2:
                raise RuntimeError("throttled")

        connector = fake_connector(send)
        context = teams_context(connector)
        async with PlanProgress(context) as progress:
            progress.handle(event(AssistantReasoningDeltaData("First", "r1")))
            await asyncio.sleep(0.05)
            progress.handle(event(ToolExecutionStartData("call-1", "mcp_1_listItems")))
            await asyncio.sleep(0.05)
            await progress.finish("Answer", "plain")

        sent = plans(connector)
        self.assertEqual(len(sent), 3)
        final = sent[-1][1]
        self.assertEqual(final.text, "Answer")
        self.assertEqual(wire(final)["planType"], "complete")
        context.send_activity.assert_not_awaited()

    async def test_disabled_without_connector_activity_id_or_setting(self):
        contexts = [teams_context(), teams_context(fake_connector(), activity_id=None)]
        with patch.dict(os.environ, {"TEAMS_REASONING_PROGRESS": "false"}):
            contexts.append(teams_context(fake_connector()))
            for context in contexts:
                async with PlanProgress(context) as progress:
                    self.assertEqual(progress.copilot_options(), {})
                    await progress.finish("Answer")
                context.send_activity.assert_awaited_once()

    async def test_exit_without_finish_stops_worker(self):
        connector = fake_connector()
        async with PlanProgress(teams_context(connector)) as progress:
            worker = progress.worker
            progress.handle(event(AssistantReasoningDeltaData("Thinking", "r1")))
        self.assertTrue(worker.done())
        self.assertIsNone(progress.worker)


if __name__ == "__main__":
    unittest.main()
