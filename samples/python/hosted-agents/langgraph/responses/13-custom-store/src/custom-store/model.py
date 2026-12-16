# Copyright (c) Microsoft. All rights reserved.

"""Foundry model configuration for hosted and on-premises deployments."""

from __future__ import annotations

import os

from azure.core.credentials import TokenCredential
from langchain_azure_ai.chat_models import AzureAIOpenAIApiChatModel


def _project_endpoint() -> str:
    endpoint = os.environ.get("FOUNDRY_PROJECT_ENDPOINT") or os.environ.get(
        "AZURE_AI_PROJECT_ENDPOINT"
    )
    if not endpoint:
        raise ValueError("FOUNDRY_PROJECT_ENDPOINT is required")
    return endpoint.rstrip("/")


def build_chat_model(
    credential: TokenCredential | None = None,
) -> AzureAIOpenAIApiChatModel:
    """Use the configured API key, falling back to Azure credentials."""
    project_endpoint = _project_endpoint()
    if api_key := os.environ.get("AZURE_AI_API_KEY"):
        return AzureAIOpenAIApiChatModel(
            endpoint=f"{project_endpoint}/openai/v1",
            credential=api_key,
            model=os.environ["AZURE_AI_MODEL_DEPLOYMENT_NAME"],
            use_responses_api=True,
            output_version="responses/v1",
            # LangGraph manages message history instead of the model service.
            store=False,
        )
    return AzureAIOpenAIApiChatModel(
        project_endpoint=project_endpoint,
        credential=credential,
        model=os.environ["AZURE_AI_MODEL_DEPLOYMENT_NAME"],
        use_responses_api=True,
        output_version="responses/v1",
        # LangGraph manages message history instead of the model service.
        store=False,
    )
