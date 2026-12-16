# Copyright (c) Microsoft. All rights reserved.

"""LangGraph concierge agent that delegates to a remote A2A agent (Responses protocol).

Hosts a LangGraph agent built with `langchain.agents.create_agent` on Foundry
over the Responses protocol, using
`langchain_azure_ai.agents.hosting.ResponsesHostServer`.

Delegation tools are loaded at startup from a Foundry **Toolbox** over MCP via
`langchain_azure_ai.tools.AzureAIProjectToolbox`. The toolbox (declared in
azure.yaml) exposes an `a2a_preview` tool that proxies calls to a
remote A2A-compatible agent through a `RemoteA2A` connection (the sibling
`a2a-executor` is the intended target once migrated to Foundry's native A2A
protocol). The LLM decides when to delegate.

Conversation state is managed server-side by the platform via
`previous_response_id` — no application-side session storage is needed.
"""

from __future__ import annotations

import asyncio
import logging
import os

from azure.identity import DefaultAzureCredential
from dotenv import load_dotenv
from langchain.agents import create_agent

from langchain_azure_ai.agents.hosting import ResponsesHostServer
from langchain_azure_ai.chat_models import AzureAIOpenAIApiChatModel
from langchain_azure_ai.tools import AzureAIProjectToolbox

load_dotenv()

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)


# ── Chat model ───────────────────────────────────────────────────────
def _build_chat_model(
    credential: DefaultAzureCredential,
) -> AzureAIOpenAIApiChatModel:
    return AzureAIOpenAIApiChatModel(
        project_endpoint=os.environ["FOUNDRY_PROJECT_ENDPOINT"],
        credential=credential,
        model=os.environ.get("AZURE_AI_MODEL_DEPLOYMENT_NAME") or "gpt-5.4-mini",
        use_responses_api=True,
        output_version="responses/v1",
        # LangGraph manages message history instead of the model service.
        store=False,
    )


_INSTRUCTIONS = (
    "You are a friendly concierge agent. When the user asks a question that is "
    "best answered by a specialist, delegate the request to the remote agent "
    "exposed through the A2A delegation tool, then summarize the result back to "
    "the user in a concise, friendly tone. If no remote skill is relevant, answer "
    "directly."
)


# ── Entrypoint ───────────────────────────────────────────────────────
async def main() -> None:
    toolbox_name = os.environ["TOOLBOX_NAME"]
    port = int(os.environ.get("PORT", "8088"))

    with DefaultAzureCredential() as credential:
        async with AzureAIProjectToolbox(
            project_endpoint=os.environ["FOUNDRY_PROJECT_ENDPOINT"],
            toolbox_name=toolbox_name,
            credential=credential,
        ) as toolbox:
            tools = await toolbox.get_tools()
            logger.info(
                "Loaded %d tool(s) from Foundry Toolbox '%s' for A2A delegation:",
                len(tools),
                toolbox_name,
            )
            for tool in tools:
                logger.info("Loaded delegation tool: %s", tool.name)

            model = _build_chat_model(credential)
            with model.root_client:
                async with model.root_async_client:
                    graph = create_agent(
                        model,
                        tools=tools,
                        system_prompt=_INSTRUCTIONS,
                    )
                    await ResponsesHostServer(graph).run_async(port=port)


if __name__ == "__main__":
    asyncio.run(main())
