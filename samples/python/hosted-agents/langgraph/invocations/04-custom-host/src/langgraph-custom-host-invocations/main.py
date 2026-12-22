# Copyright (c) Microsoft. All rights reserved.

"""Location-aware chat with custom Invocations headers and input items."""

from __future__ import annotations

import ast
import asyncio
import math
import operator
import os
from contextvars import ContextVar
from datetime import datetime, timezone
from typing import Annotated, Any, Literal, cast

from azure.identity import DefaultAzureCredential
from dotenv import load_dotenv
from langchain_core.messages import AIMessage, BaseMessage, SystemMessage
from langchain_core.tools import tool
from langgraph.graph import END, START, StateGraph
from langgraph.graph.message import add_messages
from langgraph.prebuilt import ToolNode
from starlette.datastructures import Headers
from starlette.requests import Request
from starlette.types import ASGIApp, Receive, Scope, Send
from typing_extensions import TypedDict

from langchain_azure_ai.agents.hosting import (
    FoundryCheckpointSaver,
    InvocationsHostServer,
)
from langchain_azure_ai.chat_models import AzureAIOpenAIApiChatModel

load_dotenv()

_DEFAULT_LOCALE = "en-US"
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


class Location(TypedDict):
    label: str
    latitude: float
    longitude: float


class AssistantState(TypedDict, total=False):
    messages: Annotated[list[BaseMessage], add_messages]
    locale: str
    location: Location


_request_locale: ContextVar[str] = ContextVar(
    "request_locale",
    default=_DEFAULT_LOCALE,
)
_request_location: ContextVar[Location | None] = ContextVar(
    "request_location",
    default=None,
)


def _parse_location(item: dict[str, Any]) -> Location:
    location = item.get("location")
    if not isinstance(location, dict):
        raise ValueError("Location item must include a 'location' object.")
    label = location.get("label")
    latitude = location.get("latitude")
    longitude = location.get("longitude")
    if (
        not isinstance(label, str)
        or not label.strip()
        or isinstance(latitude, bool)
        or not isinstance(latitude, (int, float))
        or isinstance(longitude, bool)
        or not isinstance(longitude, (int, float))
        or (isinstance(latitude, float) and not math.isfinite(latitude))
        or (isinstance(longitude, float) and not math.isfinite(longitude))
        or not (-90 <= latitude <= 90)
        or not (-180 <= longitude <= 180)
    ):
        raise ValueError(
            "Location object must include non-empty string 'label' and finite "
            "numeric 'latitude' in [-90, 90] and 'longitude' in [-180, 180]."
        )
    return {
        "label": label,
        "latitude": float(latitude),
        "longitude": float(longitude),
    }


def _temperature_unit(locale: str) -> Literal["celsius", "fahrenheit"]:
    region = locale.rsplit("-", maxsplit=1)[-1].upper()
    return "fahrenheit" if region in {"US", "BS", "BZ", "KY", "PW"} else "celsius"


def _message_text(item: dict[str, Any]) -> str:
    content = item.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for part in content:
            if not isinstance(part, dict):
                raise ValueError("Message content parts must be JSON objects.")
            if part.get("type") == "input_text":
                text = part.get("text")
                if not isinstance(text, str):
                    raise ValueError(
                        "'input_text' content parts must include a string 'text' field."
                    )
                parts.append(text)
        return "".join(parts)
    raise ValueError(
        "User message 'content' must be a string or a list of content parts."
    )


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


@tool
def get_weather(
    location: Annotated[str, "Location label supplied in the system context."],
    latitude: Annotated[float, "Location latitude supplied in the system context."],
    longitude: Annotated[
        float, "Location longitude supplied in the system context."
    ],
    unit: Annotated[
        Literal["celsius", "fahrenheit"],
        "Temperature unit supplied in the system context.",
    ],
) -> str:
    """Return deterministic fake weather for the supplied location."""
    conditions = ("sunny", "partly cloudy", "windy", "light rain")
    seed = int(abs(latitude * 10) + abs(longitude * 10))
    temperature_c = 14 + seed % 15
    if unit == "fahrenheit":
        temperature = round(temperature_c * 9 / 5 + 32)
        suffix = "F"
    else:
        temperature = temperature_c
        suffix = "C"
    condition = conditions[seed % len(conditions)]
    return f"Fake weather for {location}: {temperature} degrees {suffix}, {condition}."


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


def _build_chat_model(
    credential: DefaultAzureCredential,
) -> AzureAIOpenAIApiChatModel:
    return AzureAIOpenAIApiChatModel(
        project_endpoint=os.environ["FOUNDRY_PROJECT_ENDPOINT"],
        credential=credential,
        model=os.environ.get("AZURE_AI_MODEL_DEPLOYMENT_NAME", "").strip()
        or "gpt-5.4-mini",
        use_responses_api=True,
        output_version="responses/v1",
        # LangGraph manages message history instead of the model service.
        store=False,
    )


def _system_prompt(state: AssistantState) -> str:
    locale = state.get("locale", _DEFAULT_LOCALE)
    location = state.get("location")
    prompt = (
        "You are a concise personal assistant. Use the language and formatting "
        f"conventions associated with locale {locale}. "
    )
    if location is None:
        return (
            prompt
            + "No location has been shared. If the user asks about weather, ask "
            "them to share a location."
        )

    unit = _temperature_unit(locale)
    return (
        prompt
        + f"The user shared {location['label']} at "
        f"{location['latitude']}, {location['longitude']}. For weather questions, "
        "call get_weather with exactly this location, these coordinates, and "
        f"the {unit} unit."
    )


def _build_graph(
    model: AzureAIOpenAIApiChatModel,
    checkpointer: FoundryCheckpointSaver,
):
    tools = [get_weather, get_current_time, calculator]
    tool_model = model.bind_tools(tools)

    async def assistant(state: AssistantState) -> dict[str, list[BaseMessage]]:
        response = await tool_model.ainvoke(
            [SystemMessage(content=_system_prompt(state)), *state["messages"]]
        )
        return {"messages": [response]}

    def route_after_assistant(state: AssistantState) -> str:
        latest = state["messages"][-1]
        return "tools" if isinstance(latest, AIMessage) and latest.tool_calls else END

    builder = StateGraph(AssistantState)
    builder.add_node("assistant", assistant)
    builder.add_node("tools", ToolNode(tools))
    builder.add_edge(START, "assistant")
    builder.add_conditional_edges("assistant", route_after_assistant)
    builder.add_edge("tools", "assistant")
    return builder.compile(checkpointer=checkpointer)


class _RequestContextMiddleware:
    """Scope custom locale and location context variables to each HTTP request."""

    def __init__(self, app: ASGIApp) -> None:
        self._app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self._app(scope, receive, send)
            return
        headers = Headers(scope=scope)
        locale_token = _request_locale.set(
            headers.get("x-client-user-locale", _DEFAULT_LOCALE)
        )
        location_token = _request_location.set(None)
        try:
            await self._app(scope, receive, send)
        finally:
            _request_location.reset(location_token)
            _request_locale.reset(locale_token)


class LocationAwareInvocationsHostServer(
    InvocationsHostServer[AssistantState, AssistantState]
):
    """Parse custom request extensions into location-aware graph state."""

    def __init__(self, graph: Any) -> None:
        super().__init__(graph)
        self.app.add_middleware(_RequestContextMiddleware)

    async def parse_request(self, request: Request) -> tuple[str, bool]:
        try:
            data = await request.json()
        except Exception as exc:
            raise ValueError("Request body must be valid JSON.") from exc
        if not isinstance(data, dict):
            raise ValueError("Request body must be a JSON object.")

        raw_message = data.get("message")
        if isinstance(raw_message, str):
            message, stream = await super().parse_request(request)
            _request_location.set(None)
        elif isinstance(raw_message, list):
            if not all(isinstance(item, dict) for item in raw_message):
                raise ValueError(
                    "Each item in list 'message' must be a JSON object."
                )
            location_item = next(
                (
                    item
                    for item in raw_message
                    if item.get("message_type") == "location"
                ),
                None,
            )
            user_message = next(
                (
                    item
                    for item in raw_message
                    if item.get("type") == "message" and item.get("role") == "user"
                ),
                None,
            )
            if user_message is None:
                raise ValueError(
                    "List 'message' input must include a user message item."
                )
            message = _message_text(user_message)
            if not message.strip():
                raise ValueError("User message content must be non-empty.")
            stream = data.get("stream", False)
            if not isinstance(stream, bool):
                raise ValueError("Request body field 'stream' must be a boolean.")
            _request_location.set(
                _parse_location(location_item) if location_item is not None else None
            )
        else:
            raise ValueError(
                "Field 'message' must be a string or a list of message items."
            )

        return cast(str, message), stream

    def build_input(self, message: str) -> AssistantState:
        graph_input = super().build_input(message)
        graph_input["locale"] = _request_locale.get()
        if location := _request_location.get():
            graph_input["location"] = location
        return cast(AssistantState, graph_input)


async def main() -> None:
    with DefaultAzureCredential() as credential:
        model = _build_chat_model(credential)
        with model.root_client:
            async with (
                model.root_async_client,
                FoundryCheckpointSaver(user_isolation=True) as checkpointer,
            ):
                host = LocationAwareInvocationsHostServer(
                    _build_graph(model, checkpointer)
                )
                await host.run_async(port=int(os.environ.get("PORT", "8088")))


if __name__ == "__main__":
    asyncio.run(main())
