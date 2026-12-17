"""Microsoft Foundry model utilities for the deep research agent."""

from __future__ import annotations

import os

from azure.core.credentials import TokenCredential
from langchain_azure_ai.chat_models import AzureAIOpenAIApiChatModel


def build_chat_model(
    credential: TokenCredential | None = None,
) -> AzureAIOpenAIApiChatModel:
    """Create the chat model backed by the configured Foundry deployment."""
    return AzureAIOpenAIApiChatModel(
        project_endpoint=os.environ["FOUNDRY_PROJECT_ENDPOINT"],
        credential=credential,
        model=os.environ.get("AZURE_AI_MODEL_DEPLOYMENT_NAME") or "gpt-5.6-terra",
        temperature=0.0,
        use_responses_api=True,
        output_version="responses/v1",
        # LangGraph manages message history instead of the model service.
        store=False,
    )
