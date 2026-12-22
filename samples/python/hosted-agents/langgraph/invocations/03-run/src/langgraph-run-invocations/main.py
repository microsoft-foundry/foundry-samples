"""Sample 03 - configuration-driven Invocations API host.

Defines a minimal no-tool ``create_agent`` graph that uses durable Foundry
checkpointing.
The ``langchain_azure_ai.agents.hosting.run`` module loads the graph from
``langgraph.json`` and hosts it with the selected protocol.

Required environment variables (set in `.env` or your shell):

    FOUNDRY_PROJECT_ENDPOINT        e.g. https://<acct>.services.ai.azure.com/api/projects/<proj>
    AZURE_AI_MODEL_DEPLOYMENT_NAME  e.g. gpt-5.4-mini (defaults to "gpt-5.4-mini")
    PORT                            optional, defaults to 8088

Run::

    az login
    cp .env.example .env  # then edit the values
    python -m langchain_azure_ai.agents.hosting.run --protocol invocations

Then in another terminal:

    curl -i -X POST http://127.0.0.1:8088/invocations \
      -H 'Content-Type: application/json' \
      -d '{"message":"My name is Alice."}'
"""
from __future__ import annotations

import os

from azure.identity import DefaultAzureCredential
from dotenv import load_dotenv
from langchain.agents import create_agent

from langchain_azure_ai.agents.hosting import FoundryCheckpointSaver
from langchain_azure_ai.chat_models import AzureAIOpenAIApiChatModel

load_dotenv()


def _build_chat_model() -> AzureAIOpenAIApiChatModel:
    return AzureAIOpenAIApiChatModel(
        project_endpoint=os.environ["FOUNDRY_PROJECT_ENDPOINT"],
        credential=DefaultAzureCredential(),
        model=os.environ.get("AZURE_AI_MODEL_DEPLOYMENT_NAME", "").strip()
        or "gpt-5.4-mini",
        use_responses_api=True,
        output_version="responses/v1",
        # LangGraph manages message history instead of the model service.
        store=False,
    )


graph = create_agent(
    _build_chat_model(),
    tools=[],
    checkpointer=FoundryCheckpointSaver(user_isolation=True),
)
