"""Turn-scoped MCP connections and an operator-confirmed tool boundary."""

import asyncio
import json
import os
import re
import secrets
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass
from uuid import UUID

import httpx
from copilot import Tool
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from microsoft_agents.activity import Activity

A365_SCOPE = "ea9ffc3e-8a23-4a7d-836d-234d7c7565c1/.default"
ADO_SCOPE = "https://mcp.dev.azure.com/.default"
A365_SERVERS = (
    "mcp_WordServer", "mcp_MailTools", "mcp_ODSPRemoteServer",
    "mcp_TeamsServer", "mcp_ExcelServer", "mcp_CalendarTools",
)
ADO_READ_TOOLS = {
    "repo_branch", "repo_file", "repo_pull_request", "repo_pull_request_thread",
    "repo_repository", "repo_search_commits", "search_code", "pipelines_definition",
    "pipelines_run",
}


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
    return servers


def operator_key(context, *, require_activity_id=True):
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
    operators = os.environ.get("AUTOPILOT_OPERATOR_IDS", "").lower().split(",")
    if (
        activity.is_agentic_request()
        and tenant == conversation_tenant
        and str(sender_id) in {value.strip() for value in operators}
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


@asynccontextmanager
async def connect(server, token):
    async with httpx.AsyncClient(
        auth=AgentBearer(token), timeout=20, follow_redirects=False,
    ) as client:
        async with streamable_http_client(server.url, http_client=client) as (read, write, _):
            async with ClientSession(read, write) as session:
                await session.initialize()
                yield session


@dataclass(frozen=True)
class Proposal:
    server: Server
    tool: str
    arguments: str


class Approvals:
    def __init__(self):
        self.pending = {}

    async def preview(self, context, key, proposal, *, summary=None):
        self.prune()
        if len(self.pending) >= 128:
            raise RuntimeError("Too many pending approvals")
        code = secrets.token_hex(8)
        record = (time.monotonic() + 300, key, False, proposal)
        self.pending[code] = record
        try:
            if summary is None:
                summary = (
                    f"Proposed MCP action: {proposal.server.name} / {proposal.tool}\n"
                    f"Arguments: {proposal.arguments}"
                )
            await send_plain(
                context,
                f"{summary}\n\n"
                f"To run exactly this action, reply APPROVE {code} within five minutes.",
            )
        except BaseException:
            self.pending.pop(code, None)
            raise
        if self.pending.get(code) == record:
            self.pending[code] = (record[0], key, True, proposal)

    def prune(self):
        for code, (expiry, *_) in list(self.pending.items()):
            if expiry <= time.monotonic():
                del self.pending[code]

    def consume(self, code, key):
        self.prune()
        record = self.pending.get(code)
        if record and record[1] == key and record[2]:
            return self.pending.pop(code)[3]
        return None


async def send_plain(context, text):
    await context.send_activity(Activity(type="message", text=text, text_format="plain"))


async def execute(session, name, args):
    result = await session.call_tool(name, arguments=args)
    if result.isError:
        raise RuntimeError("MCP tool reported an error")
    return result.model_dump_json(exclude_none=True)


class AgentTools:
    def __init__(self, agent, context):
        self.agent = agent
        self.context = context
        self.proposal = None
        self.tokens = {}
        self.token_lock = asyncio.Lock()
        self.unavailable = []

    async def token(self, server):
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
        async def invoke(call):
            arguments = call.arguments
            if arguments is None:
                arguments = {}
            if not isinstance(arguments, dict):
                return "Tool arguments must be a JSON object."
            if server.name == "azure-devops" and tool.name in ADO_READ_TOOLS:
                try:
                    async with asyncio.timeout(25), connect(
                        server, await self.token(server)
                    ) as session:
                        return (await execute(session, tool.name, arguments))[:24000]
                except Exception:
                    return "The Azure DevOps read did not complete."

            encoded = json.dumps(arguments, ensure_ascii=True, sort_keys=True, allow_nan=False)
            if len(encoded) > 2500:
                return "Arguments are too long for a complete Teams preview. Make a smaller request."
            if self.proposal is None:
                self.proposal = Proposal(server, tool.name, encoded)
                return "Proposed only. Teams will show an approval preview; nothing was executed."
            return "Only one action can be proposed per message. Nothing else was executed."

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

    async def confirm(self, proposal):
        if proposal.server not in configured_servers():
            raise PermissionError("The approved MCP server is no longer configured")
        async with asyncio.timeout(30), connect(
            proposal.server, await self.token(proposal.server)
        ) as session:
            return await execute(session, proposal.tool, json.loads(proposal.arguments))
