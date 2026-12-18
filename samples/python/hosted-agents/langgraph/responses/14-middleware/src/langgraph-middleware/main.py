"""Run the native middleware agent with explicit startup resource ownership."""

from __future__ import annotations

import asyncio
import logging
import os

from agent import build_agent
from azure.identity import DefaultAzureCredential
from dotenv import load_dotenv
from langchain_azure_ai.agents.hosting import (
    FoundryCheckpointSaver,
    ResponsesHostServer,
)
from langchain_azure_ai.chat_models import AzureAIOpenAIApiChatModel


async def main() -> None:
    """Keep credentials, model transports, and checkpoints alive until host exit."""
    load_dotenv()
    logging.basicConfig(level=logging.INFO)
    with DefaultAzureCredential() as credential:
        model = AzureAIOpenAIApiChatModel(
            project_endpoint=os.environ["FOUNDRY_PROJECT_ENDPOINT"],
            credential=credential,
            model=os.environ.get("AZURE_AI_MODEL_DEPLOYMENT_NAME") or "gpt-5.4-mini",
            use_responses_api=True,
            output_version="responses/v1",
            # LangGraph manages message history instead of the model service.
            store=False,
        )
        with model.root_client:
            async with (
                model.root_async_client,
                FoundryCheckpointSaver(user_isolation=True) as checkpointer,
            ):
                graph = build_agent(model, checkpointer)
                await ResponsesHostServer(graph).run_async(
                    port=int(os.environ.get("PORT", "8088"))
                )


if __name__ == "__main__":
    asyncio.run(main())
