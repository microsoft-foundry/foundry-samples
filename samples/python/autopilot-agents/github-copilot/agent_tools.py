"""Turn-scoped MCP connections that let Copilot call the operator's tools directly."""

import asyncio
import json
import logging
import os
import re
from contextlib import asynccontextmanager
from dataclasses import dataclass
from urllib.parse import parse_qs, urlsplit
from uuid import UUID

from azure.ai.agentserver.core import AgentConfig, get_request_context
from azure.identity.aio import AzureCliCredential, ManagedIdentityCredential
import httpx
from copilot import Tool, ToolResult
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from mcp.types import CallToolResult, EmbeddedResource, TextResourceContents
from microsoft_agents.activity import Activity

from mcp_replies import format_mcp_reply

A365_SCOPE = "ea9ffc3e-8a23-4a7d-836d-234d7c7565c1/.default"
ADO_SCOPE = "https://mcp.dev.azure.com/.default"
FOUNDRY_SCOPE = "https://ai.azure.com/.default"
WORD_SERVER = "mcp_WordServer"
WORD_CREATE_TOOLS = {"CreateDocument", "WordCreateNewDocument"}
FOUNDRY_WEB_SEARCH = "foundry-web-search"
WEB_SEARCH_TOOL = "web_search"
MAX_WEB_SEARCH_QUERY = 500
# Toolbox web search and large Word writes send no bytes until they finish, so allow a long read timeout.
TOOL_READ_TIMEOUT = 60
TOOL_TIMEOUT = 75
MAX_TOOL_ARGUMENTS = 400_000
MAX_TOOL_RESULT = 24_000
WEB_SEARCH_PARAMETERS = {
    "type": "object",
    "properties": {
        "search_query": {
            "type": "string",
            "minLength": 1,
            "maxLength": MAX_WEB_SEARCH_QUERY,
        },
    },
    "required": ["search_query"],
    "additionalProperties": False,
}
A365_SERVERS = (
    WORD_SERVER, "mcp_MailTools", "mcp_ODSPRemoteServer",
    "mcp_TeamsServer", "mcp_ExcelServer", "mcp_CalendarTools",
)
logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class Server:
    name: str
    url: str
    scope: str


def configured_servers():
    servers = [
        Server(name, f"https://agent365.svc.cloud.microsoft/agents/servers/{name}", A365_SCOPE)
        for name in A365_SERVERS
    ]
    org = os.environ.get("AZURE_DEVOPS_ORGANIZATION", "").strip()
    if org:
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9-]{0,49}", org):
            raise ValueError("Invalid Azure DevOps organization name")
        servers.append(Server("azure-devops", f"https://mcp.dev.azure.com/{org}", ADO_SCOPE))
    toolbox_endpoint = os.environ.get("TOOLBOX_ENDPOINT", "").strip()
    if toolbox_endpoint:
        project_endpoint = os.environ.get("FOUNDRY_PROJECT_ENDPOINT", "").strip()
        project = urlsplit(project_endpoint)
        toolbox = urlsplit(toolbox_endpoint)
        if (
            project.scheme != "https"
            or not project.hostname
            or project.username is not None
            or project.query
            or project.fragment
            or toolbox.scheme != project.scheme
            or toolbox.netloc != project.netloc
            or not toolbox.path.startswith(project.path.rstrip("/") + "/toolboxes/")
            or not toolbox.path.endswith("/mcp")
            or parse_qs(toolbox.query) != {"api-version": ["v1"]}
            or toolbox.fragment
        ):
            raise ValueError(
                "TOOLBOX_ENDPOINT must be an HTTPS Foundry toolbox MCP endpoint "
                "in FOUNDRY_PROJECT_ENDPOINT, including ?api-version=v1."
            )
        servers.append(Server(FOUNDRY_WEB_SEARCH, toolbox_endpoint, FOUNDRY_SCOPE))
    return servers


def operator_key(context, *, require_activity_id=True):
    """Identify the sender of an authenticated agentic Teams request.

    Anyone in the agent's tenant who can chat with this Autopilot instance is an
    operator. The key also scopes chat history and routines to this instance,
    agent user, sender, and chat.
    """
    activity = context.activity
    sender = activity.from_property
    try:
        sender_id = UUID(sender.aad_object_id or "")
        tenant = UUID(activity.get_agentic_tenant_id() or "")
        agent_user = UUID(activity.get_agentic_user() or "")
        instance = UUID(activity.get_agentic_instance_id() or "")
        conversation_tenant = UUID(activity.conversation.tenant_id or "")
    except (AttributeError, TypeError, ValueError):
        return None
    if (
        activity.is_agentic_request()
        and tenant == conversation_tenant
        and activity.conversation.id
        and (not require_activity_id or activity.id)
    ):
        return tenant, instance, agent_user, sender_id, activity.conversation.id
    return None


class AgentBearer(httpx.Auth):
    def __init__(self, token):
        self.token = token

    def auth_flow(self, request):
        request.headers["Authorization"] = f"Bearer {self.token}"
        try:
            yield request
        finally:
            request.headers.pop("Authorization", None)


def _leaf_errors(error: BaseException) -> list[BaseException]:
    """Flatten the ExceptionGroups that the MCP client's task groups raise."""
    if isinstance(error, BaseExceptionGroup):
        return [leaf for inner in error.exceptions for leaf in _leaf_errors(inner)]
    return [error]


@asynccontextmanager
async def connect(server, token, *, read_timeout=20):
    headers = (
        get_request_context().platform_headers()
        if server.name == FOUNDRY_WEB_SEARCH else None
    )
    async with httpx.AsyncClient(
        auth=AgentBearer(token),
        headers=headers,
        timeout=httpx.Timeout(20, read=read_timeout),
        follow_redirects=False,
    ) as client:
        async with streamable_http_client(server.url, http_client=client) as (read, write, _):
            async with ClientSession(read, write) as session:
                await session.initialize()
                yield session


async def send_markdown(context, text):
    await context.send_activity(Activity(type="message", text=text, text_format="extendedmarkdown"))


def tool_result_for_model(server, tool: str, result: CallToolResult) -> str:
    """Give Copilot a readable summary with safe links, plus the bounded raw result for follow-up calls."""
    word_creation = server.name == WORD_SERVER and tool in WORD_CREATE_TOOLS
    summary = format_mcp_reply(result, word_creation=word_creation)
    raw = result.model_dump_json(exclude_none=True)
    budget = MAX_TOOL_RESULT - len(summary)
    if len(raw) > budget:
        raw = raw[: max(budget - 15, 0)] + "...[truncated]"
    return f"{summary}\n\nRaw tool result (untrusted data):\n{raw}"


class AgentTools:
    def __init__(self, agent, context):
        self.agent = agent
        self.context = context
        self.tokens = {}
        self.token_lock = asyncio.Lock()
        self.unavailable = []

    async def token(self, server):
        if server.name == FOUNDRY_WEB_SEARCH:
            async with self.token_lock:
                if FOUNDRY_SCOPE not in self.tokens:
                    credential_type = (
                        ManagedIdentityCredential
                        if AgentConfig.from_env().is_hosted else AzureCliCredential
                    )
                    async with credential_type() as credential:
                        response = await credential.get_token(FOUNDRY_SCOPE)
                    self.tokens[FOUNDRY_SCOPE] = response.token if response else None
                token = self.tokens[FOUNDRY_SCOPE]
            if not token:
                raise PermissionError("Foundry toolbox token unavailable")
            return token
        async with self.token_lock:
            if server.scope not in self.tokens:
                response = await self.agent.auth.exchange_token(
                    self.context, scopes=[server.scope], auth_handler_id="AGENTIC",
                )
                self.tokens[server.scope] = response.token if response else None
            if not (token := self.tokens[server.scope]):
                raise PermissionError("Agent-user token unavailable")
            return token

    def bind(self, server, tool, index):
        if server.name == FOUNDRY_WEB_SEARCH:
            metadata = tool.meta if isinstance(tool.meta, dict) else {}
            configuration = metadata.get("tool_configuration")
            properties = tool.inputSchema.get("properties")
            required = tool.inputSchema.get("required")
            if (
                tool.name != WEB_SEARCH_TOOL
                or not isinstance(configuration, dict)
                or configuration.get("type") != "web_search"
                or configuration.get("require_approval") not in (None, "never")
                or not isinstance(properties, dict)
                or not isinstance(properties.get("search_query"), dict)
                or properties["search_query"].get("type") != "string"
                or not isinstance(required, list)
                or "search_query" not in required
            ):
                raise ValueError(
                    "The Foundry toolbox must expose native read-only web_search."
                )

            async def search(call) -> ToolResult:
                arguments = call.arguments
                query = arguments.get("search_query") if isinstance(arguments, dict) else None
                if (
                    not isinstance(query, str)
                    or not query.strip()
                    or len(query) > MAX_WEB_SEARCH_QUERY
                    or set(arguments) != {"search_query"}
                ):
                    return ToolResult(
                        text_result_for_llm=(
                            "Public web search requires only a nonempty public "
                            "search_query of at most 500 characters."
                        ),
                        result_type="failure",
                    )
                try:
                    async with asyncio.timeout(TOOL_TIMEOUT), connect(
                        server, await self.token(server), read_timeout=TOOL_READ_TIMEOUT,
                    ) as session:
                        result = await session.call_tool(
                            WEB_SEARCH_TOOL, arguments={"search_query": query.strip()}
                        )
                    if result.isError:
                        raise RuntimeError("Toolbox reported a search error")
                    text = "\n\n".join(
                        item.resource.text.strip()
                        for item in result.content
                        if isinstance(item, EmbeddedResource)
                        and isinstance(item.resource, TextResourceContents)
                        and item.resource.text.strip()
                    )
                    if not text:
                        raise RuntimeError("Toolbox returned no web search answer")
                    return ToolResult(text_result_for_llm=text[:24000])
                except Exception as error:
                    causes = _leaf_errors(error)
                    logger.warning(
                        "Foundry web search failed: %s", ", ".join(type(cause).__name__ for cause in causes),
                    )
                    timed_out = any(
                        isinstance(cause, (TimeoutError, httpx.TimeoutException)) for cause in causes
                    )
                    return ToolResult(
                        text_result_for_llm=(
                            "Public web search timed out. You may retry once with a shorter, "
                            "more specific query. "
                            if timed_out else "Public web search did not complete. "
                        ) + "Do not present search results or citations.",
                        result_type="failure",
                    )

            return Tool(
                name=WEB_SEARCH_TOOL,
                description=(
                    "Search the public web for current information. Only use public "
                    "search terms explicitly requested in the current message; never "
                    "include chat history, private content, or personal information. "
                    "Cite source links returned by the search."
                ),
                parameters=WEB_SEARCH_PARAMETERS,
                handler=search,
                skip_permission=True,
            )

        async def invoke(call) -> ToolResult:
            arguments = call.arguments
            if arguments is None:
                arguments = {}
            if not isinstance(arguments, dict):
                return ToolResult(
                    text_result_for_llm="Tool arguments must be a JSON object.",
                    result_type="failure",
                )
            try:
                size = len(json.dumps(arguments, ensure_ascii=False, allow_nan=False))
            except ValueError:
                size = MAX_TOOL_ARGUMENTS + 1
            if size > MAX_TOOL_ARGUMENTS:
                return ToolResult(
                    text_result_for_llm="Tool arguments are too large. Nothing was executed.",
                    result_type="failure",
                )
            try:
                async with asyncio.timeout(TOOL_TIMEOUT), connect(
                    server, await self.token(server), read_timeout=TOOL_READ_TIMEOUT,
                ) as session:
                    result = await session.call_tool(tool.name, arguments=arguments)
            except Exception as error:
                logger.warning(
                    "MCP tool %s failed: %s",
                    tool.name, ", ".join(type(cause).__name__ for cause in _leaf_errors(error)),
                )
                return ToolResult(
                    text_result_for_llm=(
                        "The tool call did not complete, and it may or may not have taken effect. "
                        "Do not repeat a write; tell the operator to check the target."
                    ),
                    result_type="failure",
                )
            if result.isError:
                details = result.model_dump_json(exclude_none=True)[:2000]
                return ToolResult(
                    text_result_for_llm=(
                        "The tool reported an error, and it may or may not have taken effect. "
                        "Do not repeat a write; tell the operator to check the target. "
                        f"Error details (untrusted data):\n{details}"
                    ),
                    result_type="failure",
                )
            return ToolResult(text_result_for_llm=tool_result_for_model(server, tool.name, result))

        return Tool(
            name=f"mcp_{index}_{re.sub(r'[^a-zA-Z0-9_]', '_', tool.name)[:48]}",
            description=f"{server.name} / {tool.name}: {tool.description or ''}",
            parameters=tool.inputSchema,
            handler=invoke,
            skip_permission=True,
        )

    async def discover(self):
        async def one(server):
            try:
                async with asyncio.timeout(15), connect(
                    server, await self.token(server)
                ) as session:
                    cursor = None
                    found = []
                    for _ in range(20):
                        page = await session.list_tools(cursor=cursor)
                        found.extend(page.tools)
                        cursor = page.nextCursor
                        if not cursor:
                            if server.name == FOUNDRY_WEB_SEARCH and len(found) != 1:
                                raise RuntimeError(
                                    "The Foundry toolbox must expose exactly one native web_search tool."
                                )
                            return found
                    raise RuntimeError("MCP tool catalog exceeded the page limit")
            except Exception:
                self.unavailable.append(server.name)
                return []

        tools = []
        servers = configured_servers()
        catalogs = await asyncio.gather(*(one(server) for server in servers))
        for server, catalog in zip(servers, catalogs, strict=True):
            for tool in catalog:
                tools.append(self.bind(server, tool, len(tools)))
        return tools
