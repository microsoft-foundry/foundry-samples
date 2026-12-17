"""Sample 13 - Responses API branching, rewind, and regeneration.

Hosts a checkpointed ``create_agent`` graph with response branching enabled.
Clients select a branch point with ``previous_response_id`` instead of
continuing from the latest checkpoint in the thread.

Required environment variables (set in ``.env`` or your shell):

    FOUNDRY_PROJECT_ENDPOINT        Foundry project endpoint
    AZURE_AI_MODEL_DEPLOYMENT_NAME  defaults to "gpt-5.4-mini"
    PORT                            optional, defaults to 8088

Run::

    az login
    cp .env.example .env  # then edit the values
    python main.py

Then in another terminal::

    python client.py
"""

from __future__ import annotations

import asyncio
import os

from azure.identity import DefaultAzureCredential
from dotenv import load_dotenv
from langchain.agents import create_agent
from langchain_azure_ai.agents.hosting import (
    FoundryCheckpointSaver,
    ResponsesHostServer,
)
from langchain_azure_ai.chat_models import AzureAIOpenAIApiChatModel

load_dotenv()


def _build_chat_model(
    credential: DefaultAzureCredential,
) -> AzureAIOpenAIApiChatModel:
    return AzureAIOpenAIApiChatModel(
        project_endpoint=os.environ["FOUNDRY_PROJECT_ENDPOINT"],
        credential=credential,
        model=os.environ.get("AZURE_AI_MODEL_DEPLOYMENT_NAME", "").strip()
        or "gpt-5.4-mini",
        use_responses_api=True,
        output_version="responses/v1",
        # LangGraph manages message history instead of the model service.
        store=False,
    )


async def main() -> None:
    """Start the branching host with Foundry checkpointing."""
    with DefaultAzureCredential() as credential:
        model = _build_chat_model(credential)
        with model.root_client:
            async with (
                model.root_async_client,
                # Preserve user_isolation=False so both interactive and app-only
                # callers (such as automated CI) can branch on the hosted store.
                FoundryCheckpointSaver(user_isolation=False) as checkpointer,
            ):
                graph = create_agent(
                    model,
                    system_prompt=(
                        "You remember a single integer. Follow requests to set, "
                        "add to, or recall it using this conversation's history. "
                        "Reply with only the current integer."
                    ),
                    checkpointer=checkpointer,
                )
                await ResponsesHostServer(
                    graph, enable_response_branching=True
                ).run_async(port=int(os.environ.get("PORT", "8088")))


if __name__ == "__main__":
    asyncio.run(main())
