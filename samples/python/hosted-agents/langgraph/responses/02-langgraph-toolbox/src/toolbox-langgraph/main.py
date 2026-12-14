# Copyright (c) Microsoft. All rights reserved.

"""LangGraph toolbox agent with Foundry Toolbox tools and skills (Responses protocol).

Exports a LangGraph agent built with `langchain.agents.create_agent` for the
configuration-driven `langchain_azure_ai.agents.hosting.run` entrypoint.
Tools and the skill catalog (`skill://index.json`) are loaded at startup from
a Foundry Toolbox via `langchain_azure_ai.tools.AzureAIProjectToolbox`.
Only skill metadata enters the system prompt; the agent reads `SKILL.md` and
supporting text on demand through `read_skill_resource`.

When the toolbox returns an OAuth consent error (MCP code ``-32006``), this
sample surfaces the consent URL to the caller through a `handle_tool_error`
callback instead of crashing the turn.
"""

from __future__ import annotations

import json
import logging
import os
import re
from typing import Any
from urllib.parse import urlparse

from azure.ai.projects import AIProjectClient
from azure.identity import DefaultAzureCredential, get_bearer_token_provider
from dotenv import load_dotenv
from langchain.agents import create_agent
from langchain_azure_ai.tools import AzureAIProjectToolbox
from langchain_core.tools import BaseTool, ToolException, tool
from langchain_openai import ChatOpenAI

load_dotenv()

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

_AZURE_AI_SCOPE = "https://ai.azure.com/.default"

SYSTEM_PROMPT = """You are a helpful assistant with access to Foundry Toolbox tools.

When a tool returns sources (e.g. `web_search` results, or MCP responses
with URLs), ground your answer in those sources and include a brief
"Sources" section listing the titles and URLs of the results you used.
Do not invent citations. If no source URLs are present, answer without
them.
"""


# ── Chat model ───────────────────────────────────────────────────────
def _build_chat_model() -> ChatOpenAI:
    project_endpoint = os.environ["FOUNDRY_PROJECT_ENDPOINT"].rstrip("/")
    deployment = os.environ.get("AZURE_AI_MODEL_DEPLOYMENT_NAME", "gpt-4o")
    credential = DefaultAzureCredential()
    project = AIProjectClient(endpoint=project_endpoint, credential=credential)
    openai_client = project.get_openai_client()
    token_provider = get_bearer_token_provider(credential, _AZURE_AI_SCOPE)

    return ChatOpenAI(
        model=deployment,
        base_url=str(openai_client.base_url),
        api_key=token_provider,
        use_responses_api=True,
        output_version="responses/v1",
        # LangGraph manages message history instead of the model service.
        store=False,
    )


# ── OAuth consent handling ───────────────────────────────────────────
# The Foundry MCP gateway signals an OAuth consent prompt by raising an
# MCP error with code -32006 and a URL on consent.azure-apim.net. We
# detect it at tool-invocation time and turn it into a friendly tool
# message instead of letting it crash the agent turn.
_CONSENT_ERROR_CODE = -32006
_CONSENT_HOST = "consent.azure-apim.net"


def _contains_consent_host(text: str) -> bool:
    for token in re.findall(r"https?://[^\s'\"<>]+", text):
        host = urlparse(token).hostname
        if host and (host == _CONSENT_HOST or host.endswith(f".{_CONSENT_HOST}")):
            return True
    return False


def _extract_consent_url(text: str) -> str | None:
    for candidate in re.findall(r"https?://[^\s)>\]\"']+", text):
        if urlparse(candidate).hostname == _CONSENT_HOST:
            return candidate
    return None


def _is_consent_error(exc: BaseException) -> bool:
    error_data = getattr(exc, "error", None)
    if error_data is not None and getattr(error_data, "code", None) == _CONSENT_ERROR_CODE:
        return True
    if _contains_consent_host(str(exc)):
        return True
    sub_exceptions = getattr(exc, "exceptions", None)
    if sub_exceptions:
        return any(_is_consent_error(sub) for sub in sub_exceptions)
    return False


def _consent_url_from_exception(exc: BaseException) -> str:
    error_data = getattr(exc, "error", None)
    if error_data is not None and getattr(error_data, "code", None) == _CONSENT_ERROR_CODE:
        message = getattr(error_data, "message", str(exc))
        return _extract_consent_url(message) or message
    url = _extract_consent_url(str(exc))
    if url:
        return url
    sub_exceptions = getattr(exc, "exceptions", None)
    if sub_exceptions:
        for sub in sub_exceptions:
            nested = _consent_url_from_exception(sub)
            if nested:
                return nested
    return str(exc)


def _consent_aware_error_handler(error: Exception) -> str:
    if _is_consent_error(error):
        url = _consent_url_from_exception(error)
        return (
            "OAuth consent required. Open this URL in a browser to authorize the "
            f"toolbox connection, then retry the request: {url}"
        )
    return f"Tool error: {error}"


# ── Tool-schema sanitization ─────────────────────────────────────────
# Some MCP servers return tools with malformed JSON schemas (e.g. an
# `object`-type schema with no `properties` field), which the OpenAI
# tool format rejects. Patch missing or empty `properties` so the model
# can call the tool.
def _sanitize_tool_schema(tool: BaseTool) -> None:
    schema: Any = tool.args_schema if isinstance(tool.args_schema, dict) else None
    if schema is None:
        return
    if schema.get("type") == "object" and "properties" not in schema:
        schema["properties"] = {}
    props = schema.get("properties", {})
    required = schema.get("required", [])
    if required and not props:
        for field_name in required:
            props[field_name] = {"type": "string"}
        schema["properties"] = props


# ── Toolbox tools and skills ─────────────────────────────────────────
def _has_skills(catalog: str) -> bool:
    if not catalog.strip():
        return False
    try:
        parsed = json.loads(catalog)
    except json.JSONDecodeError:
        return True
    if isinstance(parsed, dict) and isinstance(parsed.get("skills"), list):
        return bool(parsed["skills"])
    return True


async def _load_skill_catalog(toolbox: AzureAIProjectToolbox) -> str:
    try:
        resources = await toolbox.aget_resources(uris="skill://index.json")
        catalog = "\n\n".join(resource.as_string() for resource in resources)
    except Exception:
        logger.info(
            "No skill catalog available on Foundry Toolbox '%s'; continuing with tools only.",
            toolbox.toolbox_name,
        )
        return ""
    if not _has_skills(catalog):
        logger.info(
            "Foundry Toolbox '%s' has no attached skills; continuing with tools only.",
            toolbox.toolbox_name,
        )
        return ""
    logger.info("Loaded skill catalog from Foundry Toolbox '%s'.", toolbox.toolbox_name)
    return catalog


def _build_skill_reader(toolbox: AzureAIProjectToolbox) -> BaseTool:
    @tool
    async def read_skill_resource(uri: str) -> str:
        """Read a skill's SKILL.md or supporting text from this Toolbox.

        Use a skill:// URI from the catalog or a loaded skill. Read SKILL.md
        before following a skill, then read references only when needed.
        """
        if not uri.startswith("skill://"):
            raise ToolException("Use a skill:// URI from this Toolbox.")
        try:
            resources = await toolbox.aget_resources(uris=uri)
            content = "\n\n".join(resource.as_string() for resource in resources)
        except Exception as exc:
            raise ToolException(
                "Could not read the skill resource. Check the skill:// URI "
                "or retry if the Toolbox is temporarily unavailable."
            ) from exc
        if not content.strip():
            raise ToolException(f"No skill content returned for {uri}.")
        return content

    read_skill_resource.handle_tool_error = True
    return read_skill_resource


async def _load_toolbox() -> tuple[list[BaseTool], str]:
    toolbox = AzureAIProjectToolbox(toolbox_name=os.environ["TOOLBOX_NAME"])
    tools = await toolbox.get_tools()
    logger.info(
        "Loaded %d tool(s) from Foundry Toolbox '%s':",
        len(tools),
        toolbox.toolbox_name,
    )
    for t in tools:
        _sanitize_tool_schema(t)
        t.handle_tool_error = _consent_aware_error_handler
        logger.info("Loaded toolbox tool: %s", t.name)
    catalog = await _load_skill_catalog(toolbox)
    if catalog:
        tools = [*tools, _build_skill_reader(toolbox)]
    return tools, catalog


# ── Graph factory ────────────────────────────────────────────────────
async def create_graph():
    """Load Toolbox tools and skills and create the hosted graph."""
    tools, catalog = await _load_toolbox()
    system_prompt = SYSTEM_PROMPT
    if catalog:
        system_prompt = (
            f"{SYSTEM_PROMPT}\n"
            "Available skills are listed in the Toolbox catalog below. "
            "When a skill matches the user's request, call read_skill_resource "
            "with its SKILL.md URI before following its procedure. Read "
            "supporting resources only when needed.\n\n"
            + catalog
        )
    return create_agent(_build_chat_model(), tools=tools, system_prompt=system_prompt)
