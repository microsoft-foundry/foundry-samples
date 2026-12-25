# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

"""Preserve HTTP request correlation through the Agents SDK turn pipeline."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from contextvars import ContextVar
import asyncio
import json
import logging
import os

from aiohttp.web import Request, Response
from microsoft_agents.activity import (
    Activity,
    ActivityTypes,
    DeliveryModes,
    InvokeResponse,
)
from microsoft_agents.hosting.aiohttp import CloudAdapter
from microsoft_agents.hosting.core import Agent, ClaimsIdentity, TurnContext
from opentelemetry import propagate, trace
from opentelemetry.trace import Span, Status, StatusCode


_TRACE_PARENT_ATTRIBUTE = "_foundry_request_trace_parent"
logger = logging.getLogger(__name__)
_request_trace_parent: ContextVar[str | None] = ContextVar(
    "foundry_request_trace_parent",
    default=None,
)
_agent_span: ContextVar[Span | None] = ContextVar("foundry_agent_span", default=None)


def set_current_span_response(
    response_id: str | None,
    output_text: str,
) -> None:
    """Record the Responses API result on the active invoke_agent span."""
    span = _agent_span.get()
    if span is None:
        return

    if response_id:
        span.set_attribute("gen_ai.response.id", response_id)

    if not output_text:
        return

    part = {"type": "text"}
    if os.getenv(
        "OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT", "false"
    ).lower() == "true":
        part["content"] = output_text

    span.set_attribute(
        "gen_ai.output.messages",
        json.dumps([{"role": "assistant", "parts": [part]}]),
    )


def _capture_current_trace_parent() -> str | None:
    carrier: dict[str, str] = {}
    propagate.inject(carrier)
    return carrier.get("traceparent")


def _requires_synchronous_response(activity: Activity) -> bool:
    """Whether the caller reads the turn's result from the HTTP response."""
    return activity.type == ActivityTypes.invoke or activity.delivery_mode in (
        DeliveryModes.expect_replies,
        DeliveryModes.stream,
    )


class CorrelatingCloudAdapter(CloudAdapter):
    """Attach the trace parent to each activity and acknowledge long turns early.

    The channel caller abandons the HTTP request after about 30 seconds, while a
    model turn with tool calls can take longer. Activities whose replies are sent
    through the Bot Connector are therefore acknowledged with ``202`` once the
    request is validated, and the turn finishes in the background.
    """

    def __init__(self, **kwargs) -> None:
        super().__init__(**kwargs)
        self._background_turns: set[asyncio.Task[None]] = set()

    async def process(self, request: Request, agent: Agent) -> Response | None:
        token = _request_trace_parent.set(_capture_current_trace_parent())
        try:
            return await super().process(request, agent)
        finally:
            _request_trace_parent.reset(token)

    async def process_activity(
        self,
        claims_identity: ClaimsIdentity,
        activity: Activity,
        callback: Callable[[TurnContext], Awaitable[None]],
    ) -> InvokeResponse | None:
        trace_parent = _request_trace_parent.get()
        if trace_parent:
            object.__setattr__(activity, _TRACE_PARENT_ATTRIBUTE, trace_parent)

        if _requires_synchronous_response(activity):
            return await super().process_activity(claims_identity, activity, callback)

        turn = asyncio.create_task(
            super().process_activity(claims_identity, activity, callback)
        )
        self._background_turns.add(turn)
        turn.add_done_callback(self._complete_background_turn)
        return None

    def _complete_background_turn(self, turn: asyncio.Task[None]) -> None:
        self._background_turns.discard(turn)
        if not turn.cancelled() and turn.exception() is not None:
            logger.error(
                "Background agent turn failed after the activity was acknowledged.",
                exc_info=turn.exception(),
            )

    async def wait_for_background_turns(self, timeout_seconds: float) -> None:
        """Wait for acknowledged turns to send their replies before shutdown."""
        if not self._background_turns:
            return

        _, pending = await asyncio.wait(
            set(self._background_turns), timeout=timeout_seconds
        )
        if pending:
            logger.warning(
                "%d acknowledged agent turn(s) did not finish before shutdown.",
                len(pending),
            )


class AgentRequestCorrelationMiddleware:
    """Restore the request trace while the agent processes a turn."""

    async def on_turn(
        self,
        context: TurnContext,
        logic: Callable[[TurnContext], Awaitable[None]],
    ) -> None:
        trace_parent = getattr(
            context.activity,
            _TRACE_PARENT_ATTRIBUTE,
            None,
        ) or _request_trace_parent.get()
        parent_context = (
            propagate.extract({"traceparent": trace_parent}) if trace_parent else None
        )
        agent_name = os.getenv("FOUNDRY_AGENT_NAME") or "FoundryDigitalWorker"
        agent_version = os.getenv("FOUNDRY_AGENT_VERSION") or "unknown"
        agent_id = f"{agent_name}:{agent_version}"
        tracer = trace.get_tracer(__name__)
        with tracer.start_as_current_span(
            f"invoke_agent {agent_name}",
            context=parent_context,
            record_exception=False,
            set_status_on_exception=False,
        ) as span:
            span_token = _agent_span.set(span)
            try:
                input_text = getattr(context.activity, "text", None)
                span.set_attribute("gen_ai.operation.name", "invoke_agent")
                span.set_attribute("gen_ai.agent.id", agent_id)
                span.set_attribute("microsoft.gen_ai.main_agent.id", agent_id)
                span.set_attribute("gen_ai.agent.name", agent_name)
                parts = []
                if input_text:
                    part = {"type": "text"}
                    if os.getenv(
                        "OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT", "false"
                    ).lower() == "true":
                        part["content"] = input_text
                    parts.append(part)
                span.set_attribute(
                    "gen_ai.input.messages",
                    json.dumps([{"role": "user", "parts": parts}]),
                )
                try:
                    await logic(context)
                except Exception as ex:
                    span.record_exception(ex)
                    span.set_status(Status(StatusCode.ERROR, str(ex)))
                    raise
            finally:
                _agent_span.reset(span_token)
