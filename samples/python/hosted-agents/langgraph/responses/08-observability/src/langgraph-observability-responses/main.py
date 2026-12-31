# Copyright (c) Microsoft. All rights reserved.

"""LangGraph chat agent demonstrating built-in hosted-agent observability (Responses protocol).

Exports a LangGraph agent for the configuration-driven
`langchain_azure_ai.agents.hosting.run` entrypoint. The underlying
`ResponsesHostServer` (`azure-ai-agentserver-core` + `microsoft-opentelemetry`)
owns OpenTelemetry tracing, metrics, logs, and LangChain GenAI instrumentation
by default.

Do not also call `enable_auto_tracing()` or initialize a second
`TracerProvider` under the hosted server, which can duplicate model and tool
spans. In hosted mode, Foundry injects `APPLICATIONINSIGHTS_CONNECTION_STRING`;
locally, set `APPLICATIONINSIGHTS_CONNECTION_STRING` or
`OTEL_EXPORTER_OTLP_ENDPOINT` in `.env` to export telemetry.
"""

from __future__ import annotations

import ast
import math
import operator
import os
from datetime import datetime, timezone
from typing import Annotated

from azure.identity import DefaultAzureCredential
from dotenv import load_dotenv
from langchain.agents import create_agent
from langchain_azure_ai.chat_models import AzureAIOpenAIApiChatModel
from langchain_core.tools import tool

load_dotenv()

_BINARY_OPS = {
    ast.Add: operator.add,
    ast.Sub: operator.sub,
    ast.Mult: operator.mul,
    ast.Div: operator.truediv,
    ast.FloorDiv: operator.floordiv,
    ast.Mod: operator.mod,
    ast.Pow: operator.pow,
}
_UNARY_OPS = {
    ast.UAdd: operator.pos,
    ast.USub: operator.neg,
}
_MAX_EXPRESSION_LENGTH = 100
_MAX_VALUE = 10**15
_MAX_EXPONENT = 100


def _eval_math(node: ast.AST) -> int | float:
    if isinstance(node, ast.Expression):
        return _eval_math(node.body)
    if isinstance(node, ast.Constant):
        value = node.value
    elif isinstance(node, ast.UnaryOp) and type(node.op) in _UNARY_OPS:
        value = _UNARY_OPS[type(node.op)](_eval_math(node.operand))
    elif isinstance(node, ast.BinOp) and type(node.op) in _BINARY_OPS:
        left, right = _eval_math(node.left), _eval_math(node.right)
        if isinstance(node.op, ast.Pow) and abs(right) > _MAX_EXPONENT:
            raise ValueError("Exponent out of range")
        value = _BINARY_OPS[type(node.op)](left, right)
    else:
        raise ValueError(f"Unsupported syntax: {type(node).__name__}")
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or (isinstance(value, float) and not math.isfinite(value))
        or abs(value) > _MAX_VALUE
    ):
        raise ValueError("Result must be a finite number within range")
    return value


# ── Tools ────────────────────────────────────────────────────────────
@tool
def get_current_time() -> str:
    """Return the current UTC date and time."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")


@tool
def calculator(
    expression: Annotated[str, "A math expression to evaluate, e.g. '42 * 17'."],
) -> str:
    """Evaluate a simple math expression and return the result."""
    try:
        cleaned = expression.strip()
        if not cleaned or len(cleaned) > _MAX_EXPRESSION_LENGTH:
            raise ValueError("Expression must be 1 to 100 characters")
        return str(_eval_math(ast.parse(cleaned, mode="eval")))
    except Exception as exc:
        return f"Error: {exc}"


# ── Chat model ───────────────────────────────────────────────────────
def _build_chat_model() -> AzureAIOpenAIApiChatModel:
    # Route through the Responses API so spans include `gen_ai.response.id`;
    # without it the Foundry Portal trace view renders empty even though
    # the underlying traces reach App Insights.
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


def create_graph():
    """Create the graph loaded by the hosting entrypoint."""
    return create_agent(
        _build_chat_model(),
        tools=[get_current_time, calculator],
        system_prompt="You are a friendly assistant. Keep your answers brief.",
    )
