# Copyright (c) Microsoft. All rights reserved.

"""LangGraph math-expert agent with incoming A2A (Responses protocol).

Hosts a LangGraph agent built with `langchain.agents.create_agent` on Foundry
over the Responses protocol, using
`langchain_azure_ai.agents.hosting.ResponsesHostServer`.

Incoming A2A is declared in azure.yaml via `agentEndpoint` + `agentCard`, so
`azd deploy` exposes this agent over A2A (in addition to Responses). Other
Foundry agents (e.g. the sibling `a2a-caller`) can then reach it through
Foundry's A2A endpoint. The agent code itself stays a plain Responses agent —
A2A is added declaratively by the platform, not in code.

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
def calculator(
    expression: Annotated[str, "A math expression to evaluate, e.g. '15 * 23'."],
) -> str:
    """Evaluate a simple arithmetic expression and return the result."""
    try:
        cleaned = expression.strip()
        if not cleaned or len(cleaned) > _MAX_EXPRESSION_LENGTH:
            raise ValueError("Expression must be 1 to 100 characters")
        return str(_eval_math(ast.parse(cleaned, mode="eval")))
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
