# Copyright (c) Microsoft. All rights reserved.

import asyncio
import os
from urllib.parse import urlparse

from agent_framework import Agent
from agent_framework.foundry import FoundryChatClient
from agent_framework.openai import OpenAIChatClient
from agent_framework_foundry_hosting import FoundryToolbox, ResponsesHostServer
from azure.identity import DefaultAzureCredential
from dotenv import load_dotenv

# Load environment variables from .env file
load_dotenv()

_AZURE_AI_HOST_SUFFIXES = (
    ".services.ai.azure.com",
    ".openai.azure.com",
    ".cognitiveservices.azure.com",
)


def _resource_key(endpoint: str) -> str:
    host = (urlparse(endpoint).hostname or "").lower()
    for suffix in _AZURE_AI_HOST_SUFFIXES:
        if host.endswith(suffix) and len(host) > len(suffix):
            return host[: -len(suffix)]
    return host


def _resolve_external_openai_endpoint(
    project_endpoint: str,
    azure_openai_endpoint: str | None = None,
) -> str | None:
    raw = (
        os.environ.get("AZURE_OPENAI_ENDPOINT", "")
        if azure_openai_endpoint is None
        else azure_openai_endpoint
    ).strip()
    if not raw or raw.startswith(("${", "{{")):
        return None
    parsed = urlparse(raw)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ValueError("AZURE_OPENAI_ENDPOINT must be a valid HTTP(S) URL.")
    if project_endpoint and _resource_key(raw) == _resource_key(project_endpoint):
        return None
    path = parsed.path.rstrip("/")
    if "/api/projects/" in path:
        path = path.split("/api/projects/", 1)[0]
    if path.endswith("/openai/v1"):
        path = path[: -len("/openai/v1")]
    return f"{parsed.scheme}://{parsed.netloc}{path}".rstrip("/")


def _create_chat_client(
    project_endpoint: str,
    model: str,
    credential: DefaultAzureCredential,
    azure_openai_endpoint: str | None = None,
) -> FoundryChatClient | OpenAIChatClient:
    external_endpoint = _resolve_external_openai_endpoint(
        project_endpoint, azure_openai_endpoint
    )
    if external_endpoint:
        return OpenAIChatClient(
            model=model,
            azure_endpoint=external_endpoint,
            credential=credential,
        )
    return FoundryChatClient(
        project_endpoint=project_endpoint,
        model=model,
        credential=credential,
    )


async def main():
    credential = DefaultAzureCredential()

    # FoundryToolbox resolves the toolbox endpoint from the environment
    # (TOOLBOX_ENDPOINT, or FOUNDRY_PROJECT_ENDPOINT + TOOLBOX_NAME) and authenticates
    # every request with the credential. The toolbox proxies the call to the Azure AI
    # Search knowledge base using the agent's managed identity, which is configured on
    # the `knowledge-base-mcp` connection in agent.manifest.yaml. The hosting server
    # enters the agent, which connects the toolbox on first use and closes it at shutdown.
    toolbox = FoundryToolbox(credential, name="knowledge_base")

    client = _create_chat_client(
        project_endpoint=os.environ["FOUNDRY_PROJECT_ENDPOINT"],
        model=os.environ["AZURE_AI_MODEL_DEPLOYMENT_NAME"],
        credential=credential,
    )

    agent = Agent(
        client=client,
        instructions=(
            "You are a helpful assistant. Use the knowledge base tool to answer "
            "user questions. Answer only when the knowledge base tool output "
            "includes retrieved source references; if no matching source citations "
            "are returned or the sources don't answer the question, respond with "
            "'I don't know' and do not answer from general model knowledge. When "
            "you use information from the knowledge base, include citations to "
            "the retrieved sources."
        ),
        tools=toolbox,
        # History will be managed by the hosting infrastructure, thus there
        # is no need to store history by the service. Learn more at:
        # https://developers.openai.com/api/reference/resources/responses/methods/create
        default_options={"store": False},
    )

    server = ResponsesHostServer(agent)
    await server.run_async()


if __name__ == "__main__":
    asyncio.run(main())
