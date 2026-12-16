# Copyright (c) Microsoft. All rights reserved.

"""LangGraph multi-turn chat agent with local tools (Invocations protocol).

Exports a LangGraph agent for the configuration-driven
`langchain_azure_ai.agents.hosting.run` entrypoint.

Conversation state is persisted server-side by ``FoundryCheckpointSaver``
and keyed by ``agent_session_id`` (wired by the host into
``RunnableConfig.configurable.thread_id``).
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
from langchain_azure_ai.agents.hosting import FoundryCheckpointSaver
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
_MAX_EXPRESSION_LENGTH = 256
_MAX_AST_NODES = 64
_MAX_RESULT_DIGITS = 100
_MAX_ABS_VALUE = 10**_MAX_RESULT_DIGITS
_MAX_EXPONENT = 1000


def _validate_number(value: object) -> int | float:
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or (isinstance(value, float) and not math.isfinite(value))
    ):
        raise ValueError("Result must be a finite real number")
    if abs(value) > _MAX_ABS_VALUE:
        raise ValueError("Numeric value exceeds limit")
    return value


def _eval_math_node(node: ast.AST) -> int | float:
    if isinstance(node, ast.Expression):
        return _eval_math_node(node.body)
    if isinstance(node, ast.Constant):
        return _validate_number(node.value)
    if isinstance(node, ast.UnaryOp) and type(node.op) in _UNARY_OPS:
        return _validate_number(_UNARY_OPS[type(node.op)](_eval_math_node(node.operand)))
    if isinstance(node, ast.BinOp) and type(node.op) in _BINARY_OPS:
        left = _eval_math_node(node.left)
        right = _eval_math_node(node.right)
        if isinstance(node.op, ast.Pow):
            if abs(right) > _MAX_EXPONENT:
                raise ValueError("Exponent too large")
            if left < 0 and isinstance(right, float) and not right.is_integer():
                raise ValueError("Complex results are not supported")
            if left == 0 and right < 0:
                raise ZeroDivisionError("0.0 cannot be raised to a negative power")
            if left != 0 and right * math.log10(abs(left)) > _MAX_RESULT_DIGITS + 1:
                raise ValueError("Power result exceeds limit")
        elif isinstance(node.op, ast.Mult):
            if (
                left != 0
                and right != 0
                and math.log10(abs(left)) + math.log10(abs(right))
                > _MAX_RESULT_DIGITS + 1
            ):
                raise ValueError("Multiplication result exceeds limit")
        return _validate_number(_BINARY_OPS[type(node.op)](left, right))
    raise ValueError(f"Unsupported expression element: {type(node).__name__}")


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
        if not cleaned:
            raise ValueError("Expression cannot be empty")
        if len(cleaned) > _MAX_EXPRESSION_LENGTH:
            raise ValueError("Expression too long")
        tree = ast.parse(cleaned, mode="eval")
        if sum(1 for _ in ast.walk(tree)) > _MAX_AST_NODES:
            raise ValueError("Expression too complex")
        return str(_eval_math_node(tree))
    except Exception as exc:
        return f"Error: {exc}"


# ── Chat model ───────────────────────────────────────────────────────
def _build_chat_model() -> AzureAIOpenAIApiChatModel:
    return AzureAIOpenAIApiChatModel(
        project_endpoint=os.environ["FOUNDRY_PROJECT_ENDPOINT"],
        credential=DefaultAzureCredential(),
        model=os.environ.get("AZURE_AI_MODEL_DEPLOYMENT_NAME") or "gpt-5.4-mini",
        use_responses_api=True,
        output_version="responses/v1",
        # LangGraph manages message history instead of the model service.
        store=False,
    )


graph = create_agent(
    _build_chat_model(),
    tools=[get_current_time, calculator],
    checkpointer=FoundryCheckpointSaver(user_isolation=True),
)
