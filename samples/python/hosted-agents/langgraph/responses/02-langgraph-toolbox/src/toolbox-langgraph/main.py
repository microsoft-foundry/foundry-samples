# Copyright (c) Microsoft. All rights reserved.

"""LangGraph toolbox agent with Foundry Toolbox tools and skills (Responses protocol).

Exports a LangGraph agent built with `langchain.agents.create_agent` for the
configuration-driven `langchain_azure_ai.agents.hosting.run` entrypoint.
Tools and the skill catalog (`skill://index.json`) are loaded at startup from
a Foundry Toolbox via `langchain_azure_ai.tools.AzureAIProjectToolbox`.
Only skill metadata enters the system prompt; the agent reads `SKILL.md` and
supporting text on demand through `read_skill_resource`.

The toolbox exposes Web Search plus the public Microsoft Learn MCP server.
Tool error handling and schema sanitization use the SDK defaults.
"""

from __future__ import annotations

import json
import logging
import os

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
