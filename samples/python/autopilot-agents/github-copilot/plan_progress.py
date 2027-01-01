"""Show Copilot reasoning summaries and tool activity as Teams plan progress."""

import asyncio
import logging
import os
import re

from copilot.session_events import (
    AssistantReasoningData,
    AssistantReasoningDeltaData,
    ToolExecutionCompleteData,
    ToolExecutionStartData,
)
from microsoft_agents.activity import Activity, Entity
from microsoft_agents.hosting.core import TurnContext
from microsoft_agents.hosting.core.connector import ConnectorClientBase

logger = logging.getLogger(__name__)
MAX_STEPS = 12
MAX_TITLE = 80
MAX_DESCRIPTION = 1000
UPDATE_INTERVAL = 1.0
TOOL_TITLES = {
    "web_search": "Searching the web",
    "create_routine": "Creating a routine",
    "list_routines": "Checking your routines",
    "start_routine": "Starting a routine",
    "stop_routine": "Stopping a routine",
}


def _enabled(context) -> bool:
    activity = context.activity
    return (
        os.environ.get("TEAMS_REASONING_PROGRESS", "true").strip().lower() != "false"
        and bool(activity.id)
        and activity.channel_id is not None
        and activity.channel_id.channel == "msteams"
        and activity.conversation is not None
        and activity.conversation.conversation_type == "personal"
    )


def _tool_title(name: str) -> str:
    if name in TOOL_TITLES:
        return TOOL_TITLES[name]
    if match := re.fullmatch(r"mcp_\d+_(\w+)", name):
        return f"Working with {match[1]}"[:MAX_TITLE]
    return "Using a tool"


def _reasoning_step(text: str) -> tuple[str, str]:
    text = text.strip()
    title = "Thinking"
    if match := re.match(r"\*\*([^*\n]{1,80})\*\*\s*", text):
        title, text = match[1].strip(), text[match.end():]
    if len(text) > MAX_DESCRIPTION:
        text = text[: MAX_DESCRIPTION - 3].rstrip() + "..."
    return title, text


class PlanProgress:
    """Mirror one Copilot turn into the Teams `planInfo` progress protocol.

    Updates are best effort. If Teams rejects the first update, the turn
    replies normally. Later failures stop progress updates but still complete
    the plan with the final reply.
    """

    def __init__(self, context: TurnContext):
        self.context = context
        services = getattr(context, "services", None)
        self.connector = services.get(ConnectorClientBase) if services is not None else None
        self.enabled = self.connector is not None and _enabled(context)
        self.started = False
        self.updates_failed = False
        self.steps: dict[str, dict] = {}
        self.sent: dict[str, dict] = {}
        self.active: str | None = None
        self.reasoning: dict[str, str] = {}
        self.tools: dict[str, str] = {}
        self.wake = asyncio.Event()
        self.stopping = asyncio.Event()
        self.closed = False
        self.worker: asyncio.Task | None = None

    async def __aenter__(self):
        if self.enabled:
            self.worker = asyncio.create_task(self._run())
        return self

    async def __aexit__(self, *_exc):
        await self._stop()

    def copilot_options(self) -> dict:
        """Return `ask_copilot` keyword arguments for streaming this turn's events."""
        if not self.enabled:
            return {}
        loop = asyncio.get_running_loop()
        # The Copilot SDK can invoke callbacks on its reader thread.
        return {"on_event": lambda event: loop.call_soon_threadsafe(self.handle, event)}

    def handle(self, event) -> None:
        data = event.data
        if isinstance(data, (AssistantReasoningDeltaData, AssistantReasoningData)):
            step_id = self._reasoning_step_id(data.reasoning_id)
            if step_id is None:
                return
            if isinstance(data, AssistantReasoningDeltaData):
                self.reasoning[step_id] += data.delta_content
            else:
                self.reasoning[step_id] = data.content
            title, description = _reasoning_step(self.reasoning[step_id])
            self._update(step_id, title=title, description=description)
        elif isinstance(data, ToolExecutionStartData):
            step_id = self._new_step(f"tool-{len(self.tools) + 1}", _tool_title(data.tool_name))
            if step_id is not None:
                self.tools[data.tool_call_id] = step_id
        elif isinstance(data, ToolExecutionCompleteData):
            if step_id := self.tools.get(data.tool_call_id):
                fields = {"status": "completed"}
                if not data.success:
                    fields["description"] = "The tool did not complete."
                self._update(step_id, **fields)
                if self.active == step_id:
                    self.active = None

    async def finish(self, text: str, text_format: str = "extendedmarkdown") -> None:
        """Send the turn's final reply, completing any plan that was started."""
        await self._stop()
        reply = Activity(type="message", text=text, text_format=text_format)
        if not self.started:
            await self.context.send_activity(reply)
            return
        for step_id, step in self.steps.items():
            if step["status"] == "active":
                self._update(step_id, status="completed")
        await self._flush()
        reply.entities = [Entity(type="planInfo", planType="complete")]
        try:
            await self._post(reply)
        except Exception as error:
            logger.warning("Teams plan completion failed: %s", type(error).__name__)
            reply.entities = None
            await self.context.send_activity(reply)

    def _reasoning_step_id(self, reasoning_id: str) -> str | None:
        step_id = f"reasoning-{reasoning_id}"
        if step_id not in self.steps and self._new_step(step_id, "Thinking") is None:
            return None
        self.reasoning.setdefault(step_id, "")
        return step_id

    def _new_step(self, step_id: str, title: str) -> str | None:
        if len(self.steps) >= MAX_STEPS:
            return None
        if self.active and self.active != step_id:
            self._update(self.active, status="completed")
        self.steps[step_id] = {"id": step_id, "status": "active", "title": title}
        self.active = step_id
        self.wake.set()
        return step_id

    def _update(self, step_id: str, **fields) -> None:
        step = self.steps[step_id]
        if fields.get("description") == "":
            fields.pop("description")
        step.update(fields)
        self.wake.set()

    async def _run(self) -> None:
        while True:
            await self.wake.wait()
            self.wake.clear()
            if self.closed:
                return
            await self._flush()
            try:
                await asyncio.wait_for(self.stopping.wait(), UPDATE_INTERVAL)
            except TimeoutError:
                pass

    async def _stop(self) -> None:
        # Let an in-flight update finish so step versions stay in sync with Teams.
        self.closed = True
        self.stopping.set()
        self.wake.set()
        if self.worker is not None:
            await self.worker
            self.worker = None

    async def _flush(self) -> None:
        if not self.enabled or self.updates_failed:
            return
        changed = []
        for step_id, step in self.steps.items():
            sent = self.sent.get(step_id)
            if sent is None or {k: v for k, v in sent.items() if k != "version"} != step:
                changed.append({**step, "version": sent["version"] + 1 if sent else 1})
        if not changed:
            return
        plan_type = "continue" if self.started else "start"
        update = Activity(
            type="typing", entities=[Entity(type="planInfo", planType=plan_type, steps=changed)],
        )
        try:
            await self._post(update)
        except Exception as error:
            logger.warning("Teams plan %s failed: %s", plan_type, type(error).__name__)
            if self.started:
                self.updates_failed = True
            else:
                self.enabled = False
            return
        self.started = True
        for step in changed:
            self.sent[step["id"]] = dict(step)

    async def _post(self, activity: Activity) -> None:
        reference = self.context.activity.get_conversation_reference()
        activity = TurnContext.apply_conversation_reference(activity, reference)
        activity.reply_to_id = self.context.activity.id
        await self.connector.conversations.send_to_conversation(activity.conversation.id, activity)
