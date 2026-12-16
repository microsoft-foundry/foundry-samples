# Copyright (c) Microsoft. All rights reserved.

"""Foundry model configuration for hosted and on-premises deployments."""

from __future__ import annotations

import os

import httpx
from azure.core.credentials import TokenCredential
from langchain_azure_ai.chat_models import AzureAIOpenAIApiChatModel


def _project_endpoint() -> str:
    endpoint = os.environ.get("FOUNDRY_PROJECT_ENDPOINT") or os.environ.get(
        "AZURE_AI_PROJECT_ENDPOINT"
    )
    if not endpoint:
        raise ValueError("FOUNDRY_PROJECT_ENDPOINT is required")
    return endpoint.rstrip("/")


def get_api_key() -> str | None:
    """Return the configured API key, or None when unset or blank."""
    return os.environ.get("AZURE_AI_API_KEY", "").strip() or None


def build_chat_model(
    credential: TokenCredential | None = None,
) -> AzureAIOpenAIApiChatModel:
    """Use the configured API key, falling back to Azure credentials."""
    project_endpoint = _project_endpoint()
    model_name = os.environ["AZURE_AI_MODEL_DEPLOYMENT_NAME"]
    if api_key := get_api_key():
        http_client = httpx.Client()
        http_async_client = httpx.AsyncClient()
        try:
            return AzureAIOpenAIApiChatModel(
                endpoint=f"{project_endpoint}/openai/v1",
                api_key=api_key,
                model=model_name,
                use_responses_api=True,
                output_version="responses/v1",
                # LangGraph manages message history instead of the model service.
                store=False,
                http_client=http_client,
                http_async_client=http_async_client,
                default_headers={"x-ms-useragent": "langchain-azure-ai"},
            )
        except Exception:
            http_client.close()
            raise
    return AzureAIOpenAIApiChatModel(
        project_endpoint=project_endpoint,
        credential=credential,
        model=model_name,
        use_responses_api=True,
        output_version="responses/v1",
        # LangGraph manages message history instead of the model service.
        store=False,
    )
