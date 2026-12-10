# Copyright (c) Microsoft. All rights reserved.

"""Hosted Activity agent with explicit per-user Foundry Toolbox OAuth consent."""

from __future__ import annotations

import logging
import os
from collections.abc import Awaitable, Callable

from agent_framework import (
    Agent,
    FunctionInvocationContext,
    Message,
    MiddlewareFailure,
    function_middleware,
)
from agent_framework.foundry import FoundryChatClient
from agent_framework_foundry_hosting import FoundryToolbox
from azure.ai.agentserver.activity import ActivityAgentServerHost
from azure.ai.agentserver.core import get_request_context
from azure.identity import DefaultAzureCredential
from microsoft_agents.hosting.core import TurnContext, TurnState

from consent import consent_urls, parse_allowed_origins, signin_activity

logger = logging.getLogger("activity-toolbox-consent")


@function_middleware
async def stop_on_tool_error(
    _context: FunctionInvocationContext, call_next: Callable[[], Awaitable[None]]
) -> None:
    try:
        await call_next()
    except Exception as error:
        # Ordinary tool exceptions become model-visible tool results by default.
        # Escape that conversion so the Activity handler, not the model, owns consent.
        raise MiddlewareFailure(
            "Tool execution stopped; return control to the Activity handler."
        ) from error


async def run_agent(prompt: str) -> str:
    """Own the model and MCP transports for this turn, not for the whole process."""
    with DefaultAzureCredential() as credential:
        client = FoundryChatClient(
            project_endpoint=os.environ["FOUNDRY_PROJECT_ENDPOINT"],
            model=os.environ["AZURE_AI_MODEL_DEPLOYMENT_NAME"],
            credential=credential,
        )
        async with client.project_client, client.client:
            # The MCP connection inherits the current Foundry call context. Sharing it
            # across turns could reuse a different user's discovery and authorization.
            async with FoundryToolbox(
                credential=credential,
                url=os.environ["TOOLBOX_ENDPOINT"],
                load_prompts=False,
                timeout=60.0,
            ) as toolbox:
                async with Agent(
                    client=client,
                    instructions=(
                        "Use the connected toolbox to answer the user's request. "
                        "Use read-only tools only. Never invent tool results or claim "
                        "access succeeded when a tool failed."
                    ),
                    tools=[toolbox],
                    middleware=[stop_on_tool_error],
                    default_options={"store": False},
                ) as agent:
                    result = await agent.run([Message(role="user", contents=[prompt])])
                    return result.text


async def on_message(context: TurnContext, _state: TurnState) -> None:
    prompt = (context.activity.text or "").strip()
    if not prompt:
        await context.send_activity(
            "Send a message requesting a read-only toolbox operation."
        )
        return
    if not get_request_context().call_id:
        logger.warning("toolbox_caller_context_missing")
        await context.send_activity(
            "Use the published agent in Teams or Microsoft 365 Copilot. "
            "The Foundry caller context is missing; I will not substitute another user's identity."
        )
        return

    allowed_origins = parse_allowed_origins(os.environ["OAUTH_CONSENT_ALLOWED_ORIGINS"])
    try:
        answer = await run_agent(prompt)
    except Exception as error:
        # Consent may be raised during discovery (async __aenter__) or a tool call.
        # Do not log the exception: its message can contain a signed consent URL.
        urls = consent_urls(error, allowed_origins)
        if urls:
            logger.info("toolbox_consent_required")
            for url in urls:
                await context.send_activity(signin_activity(url))
            return
        await on_error(context, error)
        return
    await context.send_activity(
        answer or "The agent returned no text. Try a more specific request."
    )


async def on_error(context: TurnContext, error: Exception) -> None:
    # Keep a deliberate diagnostic event without raw exception text or traceback.
    logger.error("toolbox_request_failed error_type=%s", type(error).__name__)
    await context.send_activity(
        "The request could not be completed. Ask the agent owner to check this turn's "
        "UTC time and trace ID. No authorization link or tool error details are shown here."
    )


def create_host() -> ActivityAgentServerHost:
    for name in (
        "FOUNDRY_PROJECT_ENDPOINT",
        "AZURE_AI_MODEL_DEPLOYMENT_NAME",
        "TOOLBOX_ENDPOINT",
        "OAUTH_CONSENT_ALLOWED_ORIGINS",
    ):
        if not os.environ.get(name):
            raise ValueError(f"Set {name} before starting the agent.")
    parse_allowed_origins(os.environ["OAUTH_CONSENT_ALLOWED_ORIGINS"])
    host = ActivityAgentServerHost()
    host.agent_app.activity("message")(on_message)
    host.agent_app.error(on_error)
    return host


if __name__ == "__main__":
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s | %(message)s"
    )
    create_host().run()
