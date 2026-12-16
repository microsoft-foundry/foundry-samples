# Copyright (c) Microsoft. All rights reserved.

"""LangGraph math-expert agent (Responses protocol).

Hosts a LangGraph agent built with `langchain.agents.create_agent` on Foundry
over the Responses protocol, using
`langchain_azure_ai.agents.hosting.ResponsesHostServer`.

This container serves the Responses protocol (`/responses`) only and does not
implement native A2A passthrough routes (`POST /a2a` or
`GET /a2a/.well-known/agent-card.json`). Its pre-existing `azure.yaml` declares
`agentEndpoint` (`responses`, `a2a`) and `agentCard`; migrating the executor to
Foundry's native A2A v1.0 passthrough contract is tracked separately from this
LangGraph SDK alignment.

Conversation state is managed server-side by the platform via
`previous_response_id` — no application-side session storage is needed.
"""

from __future__ import annotations

import ast
import asyncio
import logging
import math
import operator
import os
from typing import Annotated

from azure.identity import DefaultAzureCredential
from dotenv import load_dotenv
from langchain.agents import create_agent
from langchain_core.tools import tool

from langchain_azure_ai.agents.hosting import ResponsesHostServer
from langchain_azure_ai.chat_models import AzureAIOpenAIApiChatModel

load_dotenv()

logging.basicConfig(level=logging.INFO)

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
def calculator(
    expression: Annotated[str, "A math expression to evaluate, e.g. '15 * 23'."],
) -> str:
    """Evaluate a simple arithmetic expression and return the result."""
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
    except Exception as exc:  # noqa: BLE001 - surface the error to the model
        return f"Error: {exc}"


# ── Chat model ───────────────────────────────────────────────────────
def _build_chat_model(
    credential: DefaultAzureCredential,
) -> AzureAIOpenAIApiChatModel:
    return AzureAIOpenAIApiChatModel(
        project_endpoint=os.environ["FOUNDRY_PROJECT_ENDPOINT"],
        credential=credential,
        model=os.environ.get("AZURE_AI_MODEL_DEPLOYMENT_NAME") or "gpt-5.4-mini",
        use_responses_api=True,
        output_version="responses/v1",
        # LangGraph manages message history instead of the model service.
        store=False,
    )


_INSTRUCTIONS = (
    "You are a math expert. When the user asks an arithmetic or algebra question, "
    "use the calculator tool to compute the answer carefully, then reply with a "
    "concise numeric result followed by a one-sentence explanation of the steps. "
    "If the question is not math-related, politely say that you only answer math "
    "questions."
)


# ── Entrypoint ───────────────────────────────────────────────────────
async def main() -> None:
    port = int(os.environ.get("PORT", "8088"))

    with DefaultAzureCredential() as credential:
        model = _build_chat_model(credential)
        with model.root_client:
            async with model.root_async_client:
                graph = create_agent(
                    model,
                    tools=[calculator],
                    system_prompt=_INSTRUCTIONS,
                )
                await ResponsesHostServer(graph).run_async(port=port)


if __name__ == "__main__":
    asyncio.run(main())
