# Copyright (c) Microsoft. All rights reserved.

"""Foundry Memory hosted agent sample.

This agent uses :class:`FoundryMemoryProvider` to give an otherwise stateless
hosted agent persistent, semantic memory backed by an Azure AI Foundry
Memory Store. The store itself is provisioned once via
``provision_memory_store.py`` and its name is passed in through the
``MEMORY_STORE_NAME`` environment variable.

Unlike the standalone ``azure_ai_foundry_memory.py`` sample, here we construct
the :class:`FoundryChatClient` first and then reuse its underlying
``AIProjectClient`` for the memory provider, so both share a single client
instance and authentication context.
"""

import asyncio
import logging
import os
from urllib.parse import urlparse

from agent_framework import Agent
from agent_framework.foundry import FoundryChatClient, FoundryMemoryProvider
from agent_framework.openai import OpenAIChatClient
from agent_framework_foundry_hosting import ResponsesHostServer
from azure.identity.aio import DefaultAzureCredential
from dotenv import load_dotenv

load_dotenv()

logger = logging.getLogger(__name__)

_AZURE_AI_HOST_SUFFIXES = (
    ".services.ai.azure.com",
    ".openai.azure.com",
    ".cognitiveservices.azure.com",
)


def _resolved_env(name: str) -> str:
    """Return an env var value, treating un-substituted ``${VAR}`` / ``{{VAR}}`` placeholders as empty.

    Hosted-agent runtimes that perform template substitution on ``agent.yaml`` /
    ``agent.manifest.yaml`` may leave the literal ``${VAR}`` or ``{{VAR}}`` text
    when ``VAR`` is undefined at deploy time (e.g. CI smoke runs that don't
    provision a memory store). The sample should treat that case the same as
    "unset" so the agent still starts and responds — just without the optional
    memory capability.
    """
    value = os.environ.get(name, "").strip()
    if (value.startswith("${") and value.endswith("}")) or (
        value.startswith("{{") and value.endswith("}}")
    ):
        return ""
    return value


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
        _resolved_env("AZURE_OPENAI_ENDPOINT")
        if azure_openai_endpoint is None
        else azure_openai_endpoint.strip()
    )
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
        allow_preview=True,
    )


async def main() -> None:
    project_endpoint = os.environ["FOUNDRY_PROJECT_ENDPOINT"]
    credential = DefaultAzureCredential()

    # Default to FoundryChatClient (with allow_preview=True so FoundryMemoryProvider
    # can reuse its AIProjectClient), or switch model inference to OpenAIChatClient
    # when AZURE_OPENAI_ENDPOINT targets a separate cross-account resource.
    client = _create_chat_client(
        project_endpoint=project_endpoint,
        model=os.environ["AZURE_AI_MODEL_DEPLOYMENT_NAME"],
        credential=credential,
    )

    memory_store_name = _resolved_env("MEMORY_STORE_NAME")
    context_providers = []
    if not memory_store_name:
        logger.warning("MEMORY_STORE_NAME is not set; memory will not be available to the agent.")
    else:
        # Reuse client.project_client when using FoundryChatClient, or fall back to
        # project_endpoint + credential so FoundryMemoryProvider stays bound to the
        # Foundry project when model inference uses an external AZURE_OPENAI_ENDPOINT.
        memory_provider = FoundryMemoryProvider(
            project_client=getattr(client, "project_client", None),
            project_endpoint=project_endpoint,
            credential=credential,
            allow_preview=True,
            memory_store_name=memory_store_name,
            # Start memory extraction immediately after each turn (instead of the
            # default 300-second debounce) so follow-up sessions recall new facts promptly.
            update_delay=0,
            # Note: `/memory_stores` resolves `{{$userId}}` from the Bearer token on the
            # store request (`<oid>_<tid>`). Locally under user credentials this isolates
            # per developer; inside a hosted container using ManagedIdentityCredential it
            # resolves to the agent's instance identity unless per-request `x-agent-user-id`
            # scoping is configured.
            scope="{{$userId}}",
        )
        context_providers.append(memory_provider)

    agent = Agent(
        client=client,
        instructions=(
            "You are a helpful assistant that remembers facts the user has shared "
            "across conversations. Relevant memories from previous interactions are "
            "automatically provided to you in the system context. Use them when "
            "answering, and acknowledge when you are relying on remembered facts."
        ),
        context_providers=context_providers,
        # History will be managed by the hosting infrastructure, thus there
        # is no need to store history by the service. Learn more at:
        # https://developers.openai.com/api/reference/resources/responses/methods/create
        default_options={"store": False},
    )
    server = ResponsesHostServer(agent)
    await server.run_async()


if __name__ == "__main__":
    asyncio.run(main())
