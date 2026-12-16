# Copyright (c) Microsoft. All rights reserved.

"""Customer Support Agent — Optimization-ready hosted agent using Responses protocol.

A realistic customer support agent for a consumer electronics company.
Uses an intentionally bare system prompt so that instruction and skill
optimization can produce visible improvement.

Normal operation (no optimization):
    Uses the minimal default prompt — answers are acceptable but lack
    structure, policy specifics, and procedural guidance.

After optimization:
    Instructions are rewritten with specific policies, tone guidelines,
    troubleshooting frameworks, and discovered skills are appended.
"""

import asyncio
import logging
import os
from urllib.parse import urlparse

from azure.ai.projects import AIProjectClient
from azure.identity import DefaultAzureCredential, get_bearer_token_provider
from openai import OpenAI

from azure.ai.agentserver.responses import (
    CreateResponse,
    ResponseContext,
    ResponsesAgentServerHost,
    ResponsesServerOptions,
    ResponseEventStream,
)
from azure.ai.agentserver.responses.models import (
    ResponseUsage,
    ResponseUsageInputTokensDetails,
    ResponseUsageOutputTokensDetails,
)

from azure.ai.agentserver.optimization import load_config

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("customer-support-agent")

# ── Config ────────────────────────────────────────────────────────────────────
# Intentionally bare — optimization will dramatically improve this.
# Baseline instructions live in .agent_configs/baseline/instructions.md

FALLBACK_INSTRUCTIONS = "You are a helpful customer support agent."

config = load_config()
if config is None:
    from azure.ai.agentserver.optimization import OptimizationConfig
    config = OptimizationConfig(
        instructions=FALLBACK_INSTRUCTIONS,
        model=os.getenv("MODEL_DEPLOYMENT_NAME")
        or os.getenv("AZURE_AI_MODEL_DEPLOYMENT_NAME")
        or "gpt-5.4-mini",
        source="defaults",
    )

MODEL = config.model or os.getenv("MODEL_DEPLOYMENT_NAME", "gpt-5.4-mini")
ALL_INSTRUCTIONS = config.compose_instructions()

logger.info(
    "Config loaded (source=%s, model=%s)", config.source, MODEL
)

# ── Foundry client ────────────────────────────────────────────────────────────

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


def _create_responses_client(
    project_endpoint: str,
    credential: DefaultAzureCredential,
    azure_openai_endpoint: str | None = None,
):
    external_endpoint = _resolve_external_openai_endpoint(
        project_endpoint, azure_openai_endpoint
    )
    if external_endpoint:
        return OpenAI(
            base_url=f"{external_endpoint.rstrip('/')}/openai/v1/",
            api_key=get_bearer_token_provider(
                credential, "https://cognitiveservices.azure.com/.default"
            ),
        ).responses
    return AIProjectClient(
        endpoint=project_endpoint, credential=credential
    ).get_openai_client().responses


_endpoint = (
    os.environ.get("FOUNDRY_PROJECT_ENDPOINT")
    or os.environ.get("AZURE_AI_PROJECT_ENDPOINT")
    or ""
)
if not _endpoint:
    raise EnvironmentError(
        "FOUNDRY_PROJECT_ENDPOINT or AZURE_AI_PROJECT_ENDPOINT must be set."
    )

_credential = DefaultAzureCredential()
_responses_client = _create_responses_client(_endpoint, _credential)

# ── Agent server ──────────────────────────────────────────────────────────────

app = ResponsesAgentServerHost(
    options=ResponsesServerOptions(default_fetch_history_count=20),
)


def _build_input(current_input: str, history: list) -> list[dict]:
    """Build Responses API input from conversation history and current message."""
    input_items = []
    for item in history:
        for content in item.get("content") or []:
            text = content.get("text")
            if content.get("type") == "output_text" and text:
                input_items.append({"role": "assistant", "content": text})
            elif content.get("type") == "input_text" and text:
                input_items.append({"role": "user", "content": text})
    input_items.append({"role": "user", "content": current_input})
    return input_items


@app.response_handler
async def handler(
    request: CreateResponse,
    context: ResponseContext,
    _cancellation_signal: asyncio.Event,
):
    """Forward user input to the model with optimized instructions."""
    user_input = await context.get_input_text() or "Hello!"
    history = await context.get_history()

    logger.info("Processing request %s (model=%s, source=%s)",
                context.response_id, MODEL, config.source)

    input_items = _build_input(user_input, history)

    response = await asyncio.get_running_loop().run_in_executor(
        None,
        lambda: _responses_client.create(
            model=MODEL,
            instructions=ALL_INSTRUCTIONS,
            input=input_items,
            store=False,
        ),
    )

    # Build usage from the model response
    usage = None
    if response.usage:
        usage = ResponseUsage(
            input_tokens=response.usage.input_tokens or 0,
            output_tokens=response.usage.output_tokens or 0,
            total_tokens=response.usage.total_tokens or 0,
            input_tokens_details=ResponseUsageInputTokensDetails(cached_tokens=0),
            output_tokens_details=ResponseUsageOutputTokensDetails(reasoning_tokens=0),
        )

    stream = ResponseEventStream(response_id=context.response_id, request=request)
    async def _events():
        yield stream.emit_created()
        yield stream.emit_in_progress()
        message = stream.add_output_item_message()
        yield message.emit_added()
        text_content = message.add_text_content()
        yield text_content.emit_added()
        yield text_content.emit_delta(response.output_text or "")
        yield text_content.emit_text_done(response.output_text or "")
        yield text_content.emit_done()
        yield message.emit_done()
        yield stream.emit_completed(usage=usage)

    return _events()


app.run()
