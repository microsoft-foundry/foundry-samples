"""Decide when a Copilot turn is really finished.

``session.idle`` only covers the main agent. Subagents and detached shell
commands can keep working after it, so the durable task stays open until the
SDK's own background-task inventory is empty too.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from copilot.rpc import TaskStatus
from copilot.session_events import SessionEventType

logger = logging.getLogger(__name__)

POLL_SECONDS = 30.0
# After background work drains, give Copilot time to react to its completion.
GRACE_SECONDS = 10.0
# Queued at the RPC response of each send, before any later event.
SENT = object()

_NEW_MAIN_TURN = {
    SessionEventType.USER_MESSAGE,
    SessionEventType.ASSISTANT_TURN_START,
    SessionEventType.SYSTEM_NOTIFICATION,
}


def is_main_event(event: Any) -> bool:
    """Events from subagents carry an agent or parent id; the main agent's don't."""
    data = getattr(event, "data", None)
    return not (
        getattr(event, "agent_id", None)
        or getattr(data, "parent_tool_call_id", None)
        or getattr(data, "parent_agent_task_id", None)
    )


class BackgroundWork:
    """Track the main agent, subagents and background shells for one turn."""

    def __init__(self) -> None:
        self.idle = False
        self.unacked_sends = 0
        self.subagents: set[str] = set()
        self.running: set[str] = set()
        self.saw_background = False
        self.inventory_ok = True
        self.refresh_needed = True
        self._idle_since: float | None = None

    def observe(self, event: Any) -> None:
        if event is SENT:
            # Only an idle after this point answers the new message.
            self.unacked_sends -= 1
            self.idle = False
        else:
            kind = event.type
            main = is_main_event(event)
            if main and kind in _NEW_MAIN_TURN:
                self.idle = False
            elif main and kind == SessionEventType.SESSION_ERROR:
                raise RuntimeError(str(event.data))
            elif main and kind == SessionEventType.SESSION_IDLE:
                # An idle queued before a send's response predates that message.
                self.idle = self.unacked_sends == 0
                # session.idle means no attached subagents remain; the
                # inventory still reports any detached work.
                self.subagents.clear()
                self.refresh_needed = True
            elif kind == SessionEventType.SUBAGENT_STARTED:
                self.subagents.add(str(event.data.tool_call_id))
                self.saw_background = True
            elif kind in (SessionEventType.SUBAGENT_COMPLETED, SessionEventType.SUBAGENT_FAILED):
                self.subagents.discard(str(event.data.tool_call_id))
                self.refresh_needed = True
            elif kind == SessionEventType.SESSION_BACKGROUND_TASKS_CHANGED:
                self.refresh_needed = True
        self._idle_since = None

    async def refresh(self, session: Any) -> None:
        """Read the SDK's inventory of running subagents and shell commands."""
        self.refresh_needed = False
        try:
            async with asyncio.timeout(POLL_SECONDS):
                await session.rpc.tasks.refresh()
                listed = await session.rpc.tasks.list()
        except Exception:
            # Keep the last known work; never treat a failed read as "nothing running".
            logger.warning("Could not read Copilot background tasks", exc_info=True)
            self.inventory_ok = False
            return
        self.running = {str(t.id) for t in listed.tasks if t.status == TaskStatus.RUNNING}
        self.saw_background = self.saw_background or bool(self.running)
        self.inventory_ok = True

    def done(self) -> bool:
        if (not self.idle or self.unacked_sends or self.subagents or self.running
                or not self.inventory_ok):
            self._idle_since = None
            return False
        if not self.saw_background:
            return True
        now = asyncio.get_running_loop().time()
        if self._idle_since is None:
            self._idle_since = now
        return now - self._idle_since >= GRACE_SECONDS

    def wait_seconds(self) -> float | None:
        """How long to wait for the next event before checking the inventory again."""
        if self._idle_since is not None:
            elapsed = asyncio.get_running_loop().time() - self._idle_since
            return max(0.0, GRACE_SECONDS - elapsed)
        if self.saw_background or not self.inventory_ok:
            return POLL_SECONDS
        return None


def recorded_turn(history: list[Any], prompt: str) -> bool | None:
    """For a recovered turn: was the prompt sent, and was it answered?

    Returns ``None`` when Copilot never recorded the prompt (send it again),
    ``False`` when it is still being worked on, and ``True`` when the main
    agent already answered it.
    """
    start = None
    for index, event in enumerate(history):
        if (event.type == SessionEventType.USER_MESSAGE and is_main_event(event)
                and getattr(event.data, "content", None) == prompt):
            start = index
    if start is None:
        return None
    answered = False
    for event in history[start + 1:]:
        if not is_main_event(event):
            continue
        if event.type == SessionEventType.ASSISTANT_MESSAGE:
            answered = not getattr(event.data, "tool_requests", None)
        elif event.type in _NEW_MAIN_TURN or event.type == SessionEventType.TOOL_EXECUTION_START:
            answered = False
    return answered
