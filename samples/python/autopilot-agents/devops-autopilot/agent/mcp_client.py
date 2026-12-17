"""Versioned, application-owned operations over the official ADO connection."""

from __future__ import annotations

import json
import logging
import re
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any
from urllib.parse import quote, urlsplit
from uuid import UUID

import httpx
from mcp import ClientSession, McpError
from mcp.client.streamable_http import streamable_http_client
from mcp.types import PaginatedRequestParams, Tool
from microsoft_agents.hosting.core import AuthTypes, Connections, TurnContext
from microsoft_agents.hosting.core.authorization import AccessTokenProviderBase
from pydantic import ValidationError
from jsonschema import Draft202012Validator, SchemaError, ValidationError as JsonSchemaError
from referencing import Registry
from referencing.exceptions import Unresolvable

from .models import AssignedIdentity, Caller, Item, MutationResult, Scope, is_upn
from .settings import Settings

if TYPE_CHECKING:
    from .board_metadata import BoardDefinition, DoneReadScope

READ_TOOLS = frozenset({"wit_backlog", "wit_work_item", "work"})
WRITE_TOOLS = READ_TOOLS | {"wit_work_item_write", "wit_work_item_comment_write"}
SERVER_LABEL = "ado"
BATCH_LIMIT = 200
BASE_FIELDS = ["System.Id", "System.Rev", "System.TeamProject", "System.WorkItemType",
               "System.Title", "System.Description", "System.State", "System.AreaPath",
               "System.IterationPath"]
ACCEPTANCE = "Microsoft.VSTS.Common.AcceptanceCriteria"
ASSIGNED_TO = "System.AssignedTo"
MUTABLE_FIELDS = frozenset({"System.Title", "System.Description",
                            "Microsoft.VSTS.Common.Priority", ACCEPTANCE})
_SCHEMAS = {
    "wit_backlog": ({"list", "list_work_items"}, {"action", "project", "team", "backlogId"}),
    "wit_work_item": ({"get", "get_batch", "get_type", "list_revisions", "list_comments"},
                      {"action", "project", "id", "ids", "fields", "workItemType", "workItemId", "top", "skip", "expand"}),
    "work": ({"get_team_settings"}, {"action", "project", "team"}),
    "wit_work_item_write": ({"create", "update"}, {"action", "project", "id", "workItemType", "fields", "updates"}),
    "wit_work_item_comment_write": ({"add"}, {"action", "project", "workItemId", "comment"}),
}
ACTIVITY_LIMIT = 50
HISTORY_LIMIT = 200
ASSIGNEE_READ_LIMIT = 50
UNREADABLE_ITEMS = "Some backlog items could not be read."
logger = logging.getLogger(__name__)
MCP_SCOPE = "https://mcp.dev.azure.com/.default"
ADO_REST_SCOPE = "499b84ac-1321-427f-aa17-267ca6975798/.default"


async def agent_user_token(provider: AccessTokenProviderBase, caller: Caller, scope: str) -> str:
    if scope not in {MCP_SCOPE, ADO_REST_SCOPE} or caller.agent_user_id is None:
        raise ContractError("The token resource or authenticated agent user is unavailable.", stage="agent_user_token")
    try:
        token = await provider.get_agentic_user_token(caller.tenant, caller.instance, caller.agent_user_id, [scope])
    except Exception as error:
        details = failure_metadata(error)
        logger.error("Agent-user token acquisition failed stage=agent_user_token error_type=%s http_status=%s error_code=%s",
                     details["error_type"], details["http_status"], details["error_code"])
        raise ContractError("The registered agentic token provider could not acquire the agent user token.",
                            stage="agent_user_token") from error
    if (not isinstance(token, str) or not token or len(token) > 32768
            or re.fullmatch(r"[A-Za-z0-9._~+/-]+=*", token) is None):
        raise ContractError("The registered agentic token provider returned no bounded, header-safe bearer token.",
                            stage="agent_user_token")
    return token


def agent_user_provider(settings: Settings, caller: Caller | None, context: TurnContext | None,
                       connection_manager: Connections | None,
                       connection_config: Mapping[str, str] | None) -> AccessTokenProviderBase:
    from azure.ai.agentserver.core import AgentConfig

    if not AgentConfig.from_env().is_hosted or caller is None:
        raise ContractError("Agent user access requires a hosted authenticated Activity; no credential fallback is allowed.",
                            stage="agent_identity")
    try:
        settings.authorize(caller)
    except PermissionError as error:
        raise ContractError("The authenticated recipient's agent user binding is missing or does not match.",
                            stage="agent_identity") from error
    if context is None or connection_manager is None or context.identity is None:
        raise ContractError("The public hosted agentic token provider is unavailable.", stage="agent_identity")
    activity = context.activity
    if (not activity.is_agentic_request() or activity.get_agentic_user() != caller.agent_user_id
            or activity.get_agentic_instance_id() != caller.instance or activity.get_agentic_tenant_id() != caller.tenant
            or getattr(activity.from_property, "aad_object_id", None) != caller.actor):
        raise ContractError("The token request does not match this authenticated Activity.", stage="agent_identity")
    config = connection_config or {}
    prefix = "CONNECTIONS__SERVICE_CONNECTION__SETTINGS__"
    if (config.get(prefix + "AUTHTYPE") != "IdentityProxyManager"
            or not config.get("FOUNDRY_AGENT_BLUEPRINT_CLIENT_ID")
            or config.get(prefix + "CLIENTID") != config.get("FOUNDRY_AGENT_BLUEPRINT_CLIENT_ID")
            or config.get(prefix + "TENANTID", "").casefold() != caller.tenant.casefold()):
        raise ContractError("The public host connection is not bound to the platform blueprint and tenant.",
                            stage="agent_identity")
    try:
        provider = connection_manager.get_token_provider(context.identity, "agentic")
    except ValueError as error:
        raise ContractError("No registered agentic token provider matches this Activity.", stage="agent_identity") from error
    selected = provider.configuration
    if (selected.AUTH_TYPE != AuthTypes.identity_proxy_manager
            or selected.CLIENT_ID != config["FOUNDRY_AGENT_BLUEPRINT_CLIENT_ID"]
            or not isinstance(selected.TENANT_ID, str) or selected.TENANT_ID.casefold() != caller.tenant.casefold()):
        raise ContractError("The selected SDK token provider is not bound to the platform blueprint and authenticated tenant.",
                            stage="agent_identity")
    return provider


def detail_fields(metadata: dict[str, Any]) -> list[str]:
    supported = {field["referenceName"] for field in metadata_fields(metadata)}
    return BASE_FIELDS + [field for field in (ACCEPTANCE, "Microsoft.VSTS.Common.Priority") if field in supported]


class ContractError(RuntimeError):
    def __init__(self, message: str, *, stage: str | None = None) -> None:
        super().__init__(message)
        self.stage = stage



class ScopedItemNotFound(ContractError):
    def __init__(self) -> None:
        super().__init__("That item was not returned by the connected backlog; completed items may be omitted.")


class ScopedReadIncomplete(ContractError):
    pass


class ItemReadError(ContractError):
    pass


class DiscussionReadError(ContractError):
    def __init__(self, target: Item) -> None:
        super().__init__("The verified item's discussion could not be read.")
        self.target = target


def canonical_iteration(project: str, iteration: str) -> bool:
    parts = iteration.split("\\")
    return parts[0] == project and all(
        part and part == part.strip() and part not in {".", ".."}
        and not any(char == "/" or ord(char) < 32 for char in part) for part in parts)


def in_backlog_iteration(scope: Scope, iteration: str) -> bool:
    root = scope.iteration.casefold() if scope.iteration else ""
    path = iteration.casefold()
    return bool(root and canonical_iteration(scope.project.casefold(), root)
                and canonical_iteration(scope.project.casefold(), path)
                and (path == root or path.startswith(root + "\\")))


def metadata_fields(metadata: dict[str, Any]) -> list[dict[str, Any]]:
    collections = [metadata[key] for key in ("fields", "fieldInstances") if metadata.get(key) is not None]
    if (not collections or any(not isinstance(value, list) for value in collections)
            or not 0 < sum(len(value) for value in collections) <= 1024):
        raise ContractError("ADO type metadata lacks a bounded field-reference collection.")
    fields = [field for values in collections for field in values]
    if not all(isinstance(field, dict) and isinstance(field.get("referenceName"), str)
               and 0 < len(field["referenceName"]) <= 256 for field in fields):
        raise ContractError("ADO type metadata contains malformed field references.")
    return fields


def validated_fields(metadata: dict[str, Any], names: Iterable[str]) -> dict[str, dict[str, Any]]:
    fields = metadata_fields(metadata)
    result: dict[str, dict[str, Any]] = {}
    for name in sorted(names):
        matches = [field for field in fields if field["referenceName"] == name]
        if not matches:
            raise ContractError(f"Field {name} is absent from the live process.")
        first = json.dumps(matches[0], sort_keys=True, separators=(",", ":"))
        if any(json.dumps(field, sort_keys=True, separators=(",", ":")) != first for field in matches[1:]):
            raise ContractError(f"Field {name} has conflicting process metadata; this operation is not validated for editing.")
        if any(key in matches[0] and type(matches[0][key]) is not bool for key in ("readOnly", "alwaysRequired")):
            raise ContractError(f"Field {name} has malformed validation flags; this operation is not validated for editing.")
        result[name] = matches[0]
    return result


def validate_type_metadata(value: Any, item_type: str) -> dict[str, Any]:
    if not isinstance(value, dict) or value.get("name") != item_type:
        raise ContractError("ADO type metadata did not match the selected work-item type.")
    metadata_fields(value)
    states = value.get("states")
    if (not isinstance(states, list) or not 0 < len(states) <= 128
            or not all(isinstance(state, dict) and isinstance(state.get("name"), str)
                       and 0 < len(state["name"]) <= 128 for state in states)):
        raise ContractError("ADO type metadata lacks bounded, typed state definitions.")
    return value




def log_read_failure(tool: str, action: str) -> None:
    logger.warning("ADO read contract failure stage=result tool=%s action=%s reason=invalid_payload", tool, action)




def mcp_failure_metadata(error: BaseException) -> tuple[str, int | None]:
    pending, seen, error_type = [error], set(), type(error).__name__
    while pending and len(seen) < 32:
        current = pending.pop()
        if id(current) in seen:
            continue
        seen.add(id(current))
        if isinstance(current, McpError):
            code = current.error.code
            return type(current).__name__, code if type(code) is int and -(2**31) <= code < 2**31 else None
        if current.__cause__ is not None:
            pending.append(current.__cause__)
        if isinstance(current, BaseExceptionGroup):
            pending.extend(current.exceptions[:32 - len(seen)])
        else:
            error_type = type(current).__name__
    return error_type, None


def failure_metadata(error: BaseException) -> dict[str, str | int | bool | None]:
    result: dict[str, str | int | bool | None] = {
        "error_type": type(error).__name__, "http_status": None, "error_code": None,
        "request_id": None, "body_unavailable": None,
    }
    pending, seen = [error], set()
    while pending and len(seen) < 32:
        current = pending.pop()
        if id(current) in seen:
            continue
        seen.add(id(current))
        if isinstance(current, BaseExceptionGroup):
            pending.extend(current.exceptions)
        else:
            result["error_type"] = type(current).__name__
        if current.__cause__ is not None:
            pending.append(current.__cause__)
        response = getattr(current, "response", None)
        status = getattr(response, "status_code", getattr(current, "status_code", None))
        if type(status) is not int:
            continue
        result["error_type"], result["http_status"] = type(current).__name__, status
        headers = getattr(response, "headers", {})
        code = headers.get("x-ms-error-code") or getattr(current, "code", None)
        request_id = next((headers.get(key) for key in ("x-ms-request-id", "x-request-id", "apim-request-id")
                           if headers.get(key)), None)
        if isinstance(response, httpx.Response):
            result["body_unavailable"] = not response.is_stream_consumed
            if response.is_stream_consumed:
                try:
                    payload = response.json()
                except (ValueError, httpx.ResponseNotRead):
                    payload = None
                if isinstance(payload, dict) and isinstance(payload.get("error"), dict):
                    code = code or payload["error"].get("code")
        if isinstance(code, str) and re.fullmatch(r"[A-Za-z][A-Za-z0-9_.-]{0,79}", code):
            result["error_code"] = code
        if isinstance(request_id, str) and re.fullmatch(r"[A-Za-z0-9-]{8,64}", request_id):
            result["request_id"] = request_id
        break
    return result


class UnknownEffect(RuntimeError):
    pass


def create_error_metadata(result: Any) -> dict[str, str | None]:
    facts: dict[str, str | None] = {"format": "unclassified", "provider_code": None}
    if result.structuredContent is not None or len(result.content) != 1 or result.content[0].type != "text":
        facts["format"] = "ambiguous"
        return facts
    text = result.content[0].text
    if len(text) > 8192:
        facts["format"] = "oversized"
        return facts
    if text.startswith("Error creating work item: "):
        facts["format"] = "create_error"
        match = re.match(r"\AError creating work item: (TF401320|TF401232):(?:\s|$)", text)
        if match and re.findall(r"(?<!\w)TF[0-9]{6}(?!\w)", text) == [match[1]]:
            facts["provider_code"] = match[1]
    return facts


def log_mutation_failure(reason: str, action: str, *, result: Any = None,
                         error: BaseException | None = None, tool_details: dict[str, str | None] | None = None) -> None:
    logger.warning("ADO mutation outcome unknown reason=%s action=%s error=%s is_error=%s content_count=%s structured=%s tool_details=%s",
                   reason, action, failure_metadata(error) if error is not None else None,
                   result.isError if result is not None else None,
                   len(result.content) if result is not None else None,
                   result.structuredContent is not None if result is not None else None, tool_details)


class Conflict(RuntimeError):
    pass


class AgenticTokenLogFilter(logging.Filter):
    """Keep SDK auth diagnostics without recording token responses or private descriptions."""

    def filter(self, record: logging.LogRecord) -> bool:
        arguments = record.args if isinstance(record.args, tuple) else (record.args,)
        code = next((value.get("error") for value in arguments if isinstance(value, dict)), None)
        code = code if isinstance(code, str) and re.fullmatch(r"[A-Za-z][A-Za-z0-9_.-]{0,79}", code) else None
        record.msg, record.args = "Registered agentic token provider diagnostic stage=agent_user_token error_code=%s", (code,)
        record.exc_info = record.exc_text = record.stack_info = None
        return True


def configure_agent_user_logging() -> None:
    sdk_logger = logging.getLogger("microsoft_agents.authentication.msal.msal_auth")
    if not any(isinstance(value, AgenticTokenLogFilter) for value in sdk_logger.filters):
        sdk_logger.addFilter(AgenticTokenLogFilter())


class AgentUserAuth(httpx.Auth):
    """Per-turn agent user authentication; never requesting-human or app fallback."""

    requires_request_body = True

    def __init__(self, provider: AccessTokenProviderBase, caller: Caller, endpoint: str,
                 label: str = SERVER_LABEL) -> None:
        parsed = urlsplit(endpoint)
        if (parsed.scheme != "https" or parsed.netloc != "mcp.dev.azure.com"
                or not re.fullmatch(r"/[A-Za-z0-9][A-Za-z0-9-]{0,63}", parsed.path)
                or parsed.query or parsed.fragment):
            raise ContractError("Agent user tokens are only valid for an exact official organization MCP endpoint.")
        self.provider, self.caller, self.endpoint = provider, caller, endpoint
        self._token: str | None = None
        self._read_names = {alias: logical for logical in READ_TOOLS
                            for alias in (logical, f"{label}.{logical}", f"{label}___{logical}")}

    def _validate_endpoint(self, request: httpx.Request) -> None:
        if str(request.url) != self.endpoint:
            raise ContractError("Agent-user authentication is restricted to the exact configured official MCP endpoint.")

    async def validate_request(self, request: httpx.Request) -> None:
        self._validate_endpoint(request)

    async def _mint(self) -> str:
        return await agent_user_token(self.provider, self.caller, MCP_SCOPE)

    def _can_refresh(self, request: httpx.Request) -> bool:
        try:
            message = json.loads(request.content)
        except ValueError:
            return False
        method = message.get("method")
        if method in {"initialize", "ping", "tools/list", "notifications/initialized"}:
            return True
        parameters = message.get("params", {})
        arguments = parameters.get("arguments", {})
        logical = self._read_names.get(parameters.get("name"))
        return (method == "tools/call" and logical is not None
                and arguments.get("action") in _SCHEMAS[logical][0])

    async def async_auth_flow(self, request: httpx.Request) -> AsyncIterator[httpx.Request]:
        self._validate_endpoint(request)
        if self._token is None:
            self._token = await self._mint()
        request.headers["Authorization"] = f"Bearer {self._token}"
        response = yield request
        if response.is_redirect:
            await response.aclose()
            raise ContractError("MCP authentication redirects are not allowed.")
        if response.status_code == 401:
            if self._can_refresh(request):
                # HTTPX consumes and closes this response before sending the yielded retry.
                self._token = await self._mint()
                request.headers["Authorization"] = f"Bearer {self._token}"
                final = yield request
                if final.is_redirect:
                    await final.aclose()
                    raise ContractError("MCP authentication redirects are not allowed.")

    def clear(self) -> None:
        self._token = None


@dataclass(frozen=True)
class Candidates:
    items: tuple[Item, ...]
    complete: bool
    reason: str = ""
    unreadable_ids: tuple[int, ...] = ()


@dataclass(frozen=True)
class HistoryEntry:
    fields: Mapping[str, str | int | None]
    date: str | None


@dataclass(frozen=True)
class Comment:
    id: int
    version: int
    text: str
    actor: str | None
    date: str | None
    cropped: bool = False


def activity_actor(value: Any) -> str | None:
    if isinstance(value, dict):
        value = value.get("displayName")
    if value is not None and (not isinstance(value, str) or not value.strip() or len(value) > 256):
        raise ContractError("The activity actor metadata is malformed.")
    return value


def activity_date(value: Any) -> str | None:
    if value is None:
        return None
    try:
        if not isinstance(value, str) or len(value) > 64 or datetime.fromisoformat(value).tzinfo is None:
            raise ValueError("Unverified activity time.")
    except ValueError as error:
        raise ContractError("The activity timestamp is malformed.") from error
    return value


def parse_comment(value: Any, item_id: int, *, truncate: bool = False) -> Comment:
    if not isinstance(value, dict) or value.get("workItemId") != item_id or type(value.get("workItemId")) is not int:
        raise ContractError("The comment does not bind the exact work item.")
    identifier = value.get("id", value.get("commentId"))
    if (type(identifier) is not int or not 0 < identifier <= 2147483647
            or "commentId" in value and (type(value["commentId"]) is not int or value["commentId"] != identifier)
            or type(value.get("version")) is not int or value["version"] < 1
            or not isinstance(value.get("text"), str) or not truncate and len(value["text"]) > 4000
            or value.get("isDeleted") is not None and value["isDeleted"] is not False):
        raise ContractError("The comment identity, version or literal content could not be verified.")
    return Comment(identifier, value["version"], value["text"][:4000], activity_actor(value.get("createdBy")),
                   activity_date(value.get("createdDate")), len(value["text"]) > 4000)


@dataclass
class AdoClient:
    session: ClientSession
    scope: Scope
    tools: Mapping[str, Tool]
    mutations_allowed: bool = False
    on_dispatch: Callable[[], None] | None = None

    _validators: dict[str, Draft202012Validator] = field(default_factory=dict, init=False)

    _metadata: dict[str, dict[str, Any]] = field(default_factory=dict, init=False)

    async def call(self, name: str, arguments: dict[str, Any], *, mutation: bool = False) -> Any:
        if (name not in self.tools or (mutation and not self.mutations_allowed)
                or arguments.get("action") not in _SCHEMAS[name][0] or mutation != (name not in READ_TOOLS)):
            raise ContractError("The selected capability does not admit this operation.")
        if arguments.get("project") != self.scope.project:
            raise ContractError("Every ADO operation must bind the configured project.")
        try:
            if name not in self._validators:
                self._validators[name] = Draft202012Validator(self.tools[name].inputSchema, registry=Registry())
            self._validators[name].validate(arguments)
        except (JsonSchemaError, SchemaError, Unresolvable) as error:
            raise ContractError("The selected ADO arguments violate its advertised input schema.") from error
        try:
            if mutation and self.on_dispatch is not None:
                self.on_dispatch()
            try:
                result = await self.session.call_tool(self.tools[name].name, arguments=arguments)
            finally:
                if mutation:
                    self._metadata.clear()
        except (httpx.HTTPError, McpError, TimeoutError, OSError) as error:
            if mutation:
                log_mutation_failure('transport_or_protocol', arguments['action'], error=error)
                raise UnknownEffect("The MCP mutation response is unknown. Do not retry automatically.") from error
            raise ContractError(f"ADO read transport failed ({type(error).__name__}).", stage="mcp_connect") from error
        if result.isError:
            if mutation:
                if name == "wit_work_item_write" and arguments["action"] == "update":
                    text = "\n".join(part.text for part in result.content if part.type == "text")
                    status_conflict = re.match(
                        r"\AError updating work item \[HTTP (?:409 Conflict|412 Precondition Failed)\]:",
                        text) or re.fullmatch(
                        r"(?:Error updating work item:\s*)?(?:409\s+Conflict|412\s+Precondition\s+Failed)\.?",
                        text.strip(), re.IGNORECASE)
                    if status_conflict or re.search(r"\bTF401232\b", text):
                        raise Conflict("ADO rejected the revision precondition; no automatic overwrite was attempted.")
                # Tool errors can follow a remote save; only a verified revision conflict is definitive.
                create_error = name == "wit_work_item_write" and arguments["action"] == "create"
                details = create_error_metadata(result) if create_error else None
                log_mutation_failure('tool_error', arguments['action'], result=result, tool_details=details)
                raise UnknownEffect("ADO returned a mutation error without a definitive no-effect result.")
            raise ContractError("ADO rejected the configured read operation.")
        payload = result.structuredContent
        if payload is None:
            texts = [part.text for part in result.content if part.type == "text"]
            if (name == "work" and arguments["action"] == "get_team_settings" and len(texts) == 2
                    and texts[0] == f"Project: {self.scope.project}, Team: {self.scope.team}"):
                texts = texts[1:]
            try:
                if len(texts) != 1 or len([part for part in result.content if part.type != "text"]) != 0:
                    raise ValueError("No unique JSON content block.")
                payload = json.loads(texts[0])
            except (ValueError, UnicodeError) as error:
                if mutation:
                    log_mutation_failure('content_json', arguments['action'], result=result, error=error)
                    raise UnknownEffect("ADO returned an unreadable mutation result.") from error
                raise ContractError("ADO returned malformed JSON.") from error
        if len(json.dumps(payload)) > 4_000_000:
            if mutation:
                log_mutation_failure('payload_size', arguments['action'], result=result)
                raise UnknownEffect("ADO returned an oversized mutation result.")
            raise ContractError("ADO response exceeds the bounded payload limit.")
        return payload

    async def type_metadata(self, item_type: str | None = None) -> dict[str, Any]:
        selected = item_type or self.scope.creation_type()
        if selected not in self.scope.allowed_types:
            raise ContractError("The requested work-item type is outside the configured backlog.")
        if selected not in self._metadata:
            value = await self.call("wit_work_item", {"action": "get_type", "project": self.scope.project,
                                                     "workItemType": selected})
            self._metadata[selected] = validate_type_metadata(value, selected)
        return self._metadata[selected]

    async def backlog_metadata(self, *, board_name: str | None = None, validate_types: bool = True) -> dict[str, Any]:
        backlogs = rows(await self.call("wit_backlog", {"action": "list", "project": self.scope.project,
                                                       "team": self.scope.team}))
        if not self.scope.backlog and (board_name is None or validate_types):
            raise ContractError("An unverified selection can only resolve one named backlog's metadata.")
        selected = [value for value in backlogs if (value.get("id") == self.scope.backlog if self.scope.backlog else
                                                   value.get("name") == board_name)]
        if len(selected) != 1:
            raise ContractError("Configured team backlog was not uniquely returned.",
                                stage="backlog_name" if board_name is not None else None)
        if board_name is not None and (selected[0].get("name") != board_name
                                       or len([value for value in backlogs if value.get("name") == board_name]) != 1):
            raise ContractError("The named team backlog was not uniquely returned.", stage="backlog_name")
        types = selected[0].get("workItemTypes")
        if (not isinstance(types, list) or not types
                or not all(isinstance(value, dict) and isinstance(value.get("name"), str) for value in types)
                or validate_types and {value["name"] for value in types} != set(self.scope.allowed_types)):
            raise ContractError("Backlog metadata does not match the bound included work-item types.")
        return selected[0]

    async def membership(self) -> list[int]:
        self._metadata.clear()
        await self.backlog_metadata()
        payload = await self.call("wit_backlog", {"action": "list_work_items", "project": self.scope.project,
                                                  "team": self.scope.team, "backlogId": self.scope.backlog})
        ids = backlog_ids(payload, self.scope)
        return ids

    async def list_candidates(self, *, board: BoardDefinition | None = None) -> Candidates:
        try:
            ids = await self.membership()
            if len(ids) > self.scope.max_items:
                raise IncompletePage(f"Backlog exceeds the configured {self.scope.max_items}-item read cap.")
        except IncompletePage as error:
            return Candidates((), False, str(error))
        metadata = {kind: await self.type_metadata(kind) for kind in self.scope.allowed_types}
        fields = list(dict.fromkeys(field for value in metadata.values() for field in detail_fields(value)))
        if board is not None:
            fields += list(board.fields.values())
        items: list[Item] = []
        unreadable: list[int] = []
        for offset in range(0, len(ids), BATCH_LIMIT):
            batch = ids[offset:offset + BATCH_LIMIT]
            payload = await self.call("wit_work_item", {"action": "get_batch", "project": self.scope.project,
                                                       "ids": batch, "fields": fields})
            try:
                values = rows(payload)
                if (len(values) != len(batch) or any(type(row.get("id")) is not int for row in values)
                        or {row["id"] for row in values} != set(batch)
                        or any(isinstance(row.get("fields"), dict) and "System.Id" in row["fields"]
                               and (type(row["fields"]["System.Id"]) is not int
                                    or row["fields"]["System.Id"] != row["id"]) for row in values)):
                    raise ContractError("Detail response did not exactly cover the requested batch IDs.")
                parsed = []
                for row in values:
                    try:
                        kind = row.get("fields", {}).get("System.WorkItemType") if isinstance(row.get("fields"), dict) else None
                        if not isinstance(kind, str) or kind not in metadata:
                            raise ContractError("Backlog item type is outside the bound included types.")
                        parsed.append(parse_item(row, self.scope, metadata[kind],
                                                 **({"board_fields": board.fields.values()} if board is not None else {})))
                    except ContractError:
                        log_read_failure('wit_work_item', 'get_batch')
                        unreadable.append(row["id"])
            except IncompletePage as error:
                return Candidates(tuple(items), False, str(error), tuple(unreadable))
            except ContractError:
                log_read_failure('wit_work_item', 'get_batch')
                raise
            items.extend(parsed)
        return Candidates(tuple(items), not unreadable, UNREADABLE_ITEMS if unreadable else "", tuple(unreadable))

    async def get_scoped(self, item_id: int, *, board: BoardDefinition | None = None) -> Item:
        if item_id not in await self.membership():
            raise ScopedItemNotFound()
        return await self.get_item(item_id, **({"board": board} if board is not None else {}))

    async def get_done_scoped(self, item_id: int, board: BoardDefinition,
                              read_board: Callable[[], Awaitable[DoneReadScope]]) -> tuple[Item, BoardDefinition]:
        item, done_scope = await self._done_candidate(item_id, board, read_board)
        return item, done_scope.board

    async def _done_candidate(self, item_id: int, board: BoardDefinition,
                              read_board: Callable[[], Awaitable[DoneReadScope]]) -> tuple[Item, DoneReadScope]:
        if type(item_id) is not int or not 0 < item_id <= 2147483647:
            raise ContractError("One exact positive int32 item ID is required.")
        missing = ScopedItemNotFound()
        if not self.scope.area or not self.scope.iteration:
            raise ContractError("The completed-item scope lacks verified placement.")
        await self.validate_placement()
        done = await read_board()
        live = done.board
        if live.id != board.id or live.name != board.name or not done.outgoing_columns:
            raise ContractError("The completed-item board identity or outgoing-column metadata is unavailable.")
        projected = list(dict.fromkeys(BASE_FIELDS + list(live.fields.values())))
        payload = await self.call("wit_work_item", {"action": "get", "project": self.scope.project,
                                                   "id": item_id, "fields": projected})
        try:
            values = rows(payload)
            if len(values) != 1 or not isinstance(values[0].get("fields"), dict):
                raise ContractError("The completed-item read did not return one item with fields.")
            row, fields = values[0], values[0]["fields"]
            kind = fields.get("System.WorkItemType")
            if (type(row.get("id")) is not int or row["id"] != item_id
                    or "System.Id" in fields and (type(fields["System.Id"]) is not int or fields["System.Id"] != item_id)):
                raise ContractError("The completed-item read returned a different target identity.")
            if not isinstance(fields.get("System.TeamProject"), str) or not isinstance(kind, str):
                raise ContractError("The completed-item project or type projection is malformed.")
            if fields["System.TeamProject"] != self.scope.project or kind not in self.scope.allowed_types:
                raise missing
            revision = row.get("rev")
            if (type(revision) is not int or revision < 1
                    or "System.Rev" in fields and (type(fields["System.Rev"]) is not int or fields["System.Rev"] != revision)):
                raise ContractError("The completed item has an invalid native revision.")
            metadata = await self.type_metadata(kind)
            selected = list(dict.fromkeys(detail_fields(metadata) + list(live.fields.values())))
            if set(selected) - set(projected):
                payload = await self.call("wit_work_item", {"action": "get", "project": self.scope.project,
                                                           "id": item_id, "fields": selected})
                values = rows(payload)
                if (len(values) != 1 or values[0].get("id") != item_id or values[0].get("rev") != revision
                        or not isinstance(values[0].get("fields"), dict)
                        or values[0]["fields"].get("System.TeamProject") != self.scope.project
                        or values[0]["fields"].get("System.WorkItemType") != kind):
                    raise ContractError("The completed item changed during field verification.")
                row = values[0]
            item = parse_item(row, self.scope, metadata, board_fields=live.fields.values())
            if live.fields["columnField"] not in item.board_fields:
                raise ContractError("The completed-item projection lacks its board column.")
            columns = [column for column in live.columns if column.name == item.board_fields.get(live.fields["columnField"])]
            if len(columns) > 1:
                raise ContractError("The completed-item board column metadata is ambiguous.")
            if columns and (columns[0].state_mappings.get(item.item_type) is None
                            or columns[0].split is True and type(item.board_fields.get(live.fields["doneField"])) is not bool):
                raise ContractError("The completed-item mapping or split-part projection is incomplete.")
            if (item.area != self.scope.area or not in_backlog_iteration(self.scope, item.iteration)
                    or len(columns) != 1 or columns[0].id not in done.outgoing_columns
                    or columns[0].state_mappings.get(item.item_type) != item.state):
                raise missing
            return item, done
        except IncompletePage:
            raise
        except ContractError:
            log_read_failure('wit_work_item', 'get')
            raise

    async def list_assigned(self, login: str) -> Candidates:
        if not is_upn(login):
            raise ContractError("Assignee lookup requires one literal bounded UPN/email.")
        matches: list[Item] = []
        stage, baseline_count, checked_count = "scan", 0, 0
        scope_matches: dict[str, bool] = {}
        try:
            scan = await self.list_candidates()
            baseline_count = len(scan.items)
            if not scan.complete:
                return Candidates((), False, scan.reason)
            if len(scan.items) > ASSIGNEE_READ_LIMIT:
                return Candidates((), False, f"Backlog exceeds the {ASSIGNEE_READ_LIMIT}-item identity-read cap.")
            stage = "placement"
            if self.scope.area is None or self.scope.iteration is None:
                raise ContractError("Assignee lookup requires the connected team's verified placement.")
            metadata: dict[str, dict[str, Any]] = {}
            for candidate in sorted(scan.items, key=lambda item: item.id):
                stage = "placement"
                iteration_valid = canonical_iteration(self.scope.project, candidate.iteration)
                scope_matches = {"area": candidate.area == self.scope.area,
                                 "iteration": candidate.iteration == self.scope.iteration,
                                 "iteration_project": iteration_valid}
                if candidate.area != self.scope.area or not iteration_valid:
                    raise ContractError("An item is outside the authorized Area or lacks a canonical project iteration.")
                if candidate.item_type not in metadata:
                    stage = "type_metadata"
                    metadata[candidate.item_type] = await self.type_metadata(candidate.item_type)
                    stage = "identity_field"
                    validated_fields(metadata[candidate.item_type], (ASSIGNED_TO,))
                definition = metadata[candidate.item_type]
                stage = "projected_get"
                payload = await self.call("wit_work_item", {
                    "action": "get", "project": self.scope.project, "id": candidate.id,
                    "fields": detail_fields(definition) + [ASSIGNED_TO],
                })
                stage = "row_contract"
                values = rows(payload)
                if len(values) != 1:
                    raise ContractError("The identity read did not return one exact item.")
                stage = "item_contract"
                item = parse_item(values[0], self.scope, definition, assignment_requested=True)
                stage = "snapshot_compare"
                scope_matches = {"id": item.id == candidate.id, "revision": item.revision == candidate.revision,
                                 "type": item.item_type == candidate.item_type, "area": item.area == candidate.area,
                                 "iteration": item.iteration == candidate.iteration}
                if (item.id != candidate.id or item.revision != candidate.revision
                        or item.item_type != candidate.item_type or item.area != candidate.area
                        or item.iteration != candidate.iteration):
                    raise ContractError("An identity read changed or did not match the scoped backlog snapshot.")
                if assignment_matches(item.assignee, login):
                    matches.append(item)
                checked_count += 1
            return Candidates(tuple(matches), True)
        except ContractError as error:
            logger.warning("Assignee lookup coverage incomplete stage=%s error_type=%s baseline_count=%s checked_count=%s diagnostics=%s",
                           stage, type(error).__name__, baseline_count, checked_count, json.dumps({"scope_matches": scope_matches}, separators=(",", ":")))
            return Candidates(tuple(matches), False, "Some scoped item or identity reads could not be verified.")

    async def get_item(self, item_id: int, *, board: BoardDefinition | None = None, assignment: bool = False,
                       expected_type: str | None = None) -> Item:
        if expected_type is not None and expected_type not in self.scope.allowed_types:
            raise ContractError("The expected item type is outside the bound backlog.")
        metadata = await self.type_metadata(expected_type) if expected_type is not None else (
            await self.type_metadata(self.scope.allowed_types[0]) if len(self.scope.allowed_types) == 1 else None)
        fields = detail_fields(metadata) if metadata is not None else None
        if assignment and metadata is not None:
            validated_fields(metadata, (ASSIGNED_TO,))
            fields += [ASSIGNED_TO]
        if fields is not None and board is not None:
            fields += list(board.fields.values())
        payload = await self.call("wit_work_item", {"action": "get", "project": self.scope.project,
                                                   "id": item_id, **({"fields": fields} if fields is not None else {})})
        try:
            values = rows(payload)
            if len(values) != 1:
                raise ItemReadError("Expected exactly one requested work item.")
            kind = values[0].get("fields", {}).get("System.WorkItemType") if isinstance(values[0].get("fields"), dict) else None
            if expected_type is not None and kind != expected_type:
                raise ItemReadError("The verification returned a different item type.")
            if kind not in self.scope.allowed_types:
                raise ItemReadError("The item type is outside the bound backlog.")
            actual_metadata = metadata if metadata is not None else await self.type_metadata(kind)
            if assignment:
                validated_fields(actual_metadata, (ASSIGNED_TO,))
                if fields is None:
                    selected = detail_fields(actual_metadata) + [ASSIGNED_TO]
                    if board is not None:
                        selected += list(board.fields.values())
                    values = rows(await self.call("wit_work_item", {"action": "get", "project": self.scope.project,
                                                                  "id": item_id, "fields": selected}))
                    if (len(values) != 1 or not isinstance(values[0].get("fields"), dict)
                            or values[0]["fields"].get("System.WorkItemType") != kind):
                        raise ContractError("The assignment projection changed or omitted the actual item type.")
            try:
                item = parse_item(values[0], self.scope, actual_metadata,
                                  **({"assignment_requested": True} if assignment else {}),
                                  **({"board_fields": board.fields.values()} if board is not None else {}))
            except ContractError as error:
                raise ItemReadError("The requested work item could not be parsed.") from error
            if item.id != item_id:
                raise ItemReadError("ADO returned a different target ID.")
        except IncompletePage:
            raise
        except ContractError:
            log_read_failure('wit_work_item', 'get')
            raise
        return item

    async def activity_target(self, item_id: int) -> Item:
        if type(item_id) is not int or not 0 < item_id <= 2147483647:
            raise ContractError("One exact positive int32 work-item ID is required.")
        target = await self.get_scoped(item_id)
        if target.area != self.scope.area or not in_backlog_iteration(self.scope, target.iteration):
            raise ContractError("The activity target is outside the bound team's placement.")
        return target

    async def history(self, item_id: int, *, names: frozenset[str] | None = None) -> tuple[Item, tuple[HistoryEntry, ...], bool]:
        target = await self.activity_target(item_id)
        start = max(0, target.revision - HISTORY_LIMIT)
        entries = []
        for offset in range(start, target.revision, ACTIVITY_LIMIT):
            top = min(ACTIVITY_LIMIT, target.revision - offset)
            payload = await self.call("wit_work_item", {"action": "list_revisions", "project": self.scope.project,
                                      "workItemId": target.id, "skip": offset, "top": top, "expand": "Fields"})
            values = rows(payload)
            if len(values) != top:
                raise ContractError("History pagination did not exactly cover the bounded requested range.")
            for expected, value in enumerate(values, offset + 1):
                fields = value.get("fields")
                if (type(value.get("id")) is not int or value["id"] != target.id
                        or type(value.get("rev")) is not int or value["rev"] != expected
                        or not isinstance(fields, dict) or fields.get("System.TeamProject") != self.scope.project
                        or fields.get("System.WorkItemType") not in self.scope.allowed_types
                        or any(name in fields and type(fields[name]) is not int for name in ("System.Id", "System.Rev"))
                        or fields.get("System.Id", target.id) != target.id or fields.get("System.Rev", expected) != expected):
                    raise ContractError("History returned an unordered, foreign or mismatched snapshot.")
                selected = {name: fields[name] for name in
                            (names if names is not None else MUTABLE_FIELDS | {"System.State"}) if name in fields}
                if any(value is not None and not (
                    type(value) is int if name == "Microsoft.VSTS.Common.Priority" else
                    isinstance(value, str) and len(value) <= 8000) for name, value in selected.items()):
                    raise ContractError("Historical field values exceed the supported typed context.")
                entries.append(HistoryEntry(selected, activity_date(fields.get("System.ChangedDate"))))
        return target, tuple(entries), start == 0

    async def comments(self, item_id: int) -> tuple[Item, tuple[Comment, ...], bool]:
        target = await self.activity_target(item_id)
        try:
            return await self._comments(target)
        except (ContractError, httpx.HTTPError, McpError, TimeoutError, OSError, ValueError, PermissionError) as error:
            raise DiscussionReadError(target) from error

    async def _comments(self, target: Item) -> tuple[Item, tuple[Comment, ...], bool]:
        payload = await self.call("wit_work_item", {"action": "list_comments", "project": self.scope.project,
                                                   "workItemId": target.id, "top": ACTIVITY_LIMIT})
        if not isinstance(payload, dict) or not isinstance(payload.get("comments"), list):
            raise ContractError("Comments did not return the verified comment-list shape.")
        values = payload["comments"]
        if len(values) > ACTIVITY_LIMIT or type(payload.get("count")) is not int or payload["count"] != len(values):
            raise ContractError("Comment page count is inconsistent with its bounded contents.")
        entries = tuple(parse_comment(value, target.id, truncate=True) for value in values)
        total = payload.get("totalCount")
        if (len({value.id for value in entries}) != len(entries)
                or total is not None and (type(total) is not int or total < len(entries))):
            raise ContractError("Comment identities or total count are inconsistent.")
        complete = (not any(payload.get(key) for key in ("continuationToken", "nextPage", "nextLink", "hasMore"))
                    and (total == len(entries) if total is not None else len(entries) < ACTIVITY_LIMIT))
        return target, entries, complete

    async def check_activity_targets(self, *targets: Item) -> None:
        identifiers = await self.membership()
        for target in targets:
            if target.id not in identifiers:
                raise Conflict("An activity target left the connected backlog before dispatch.")
            current = await self.get_item(target.id, expected_type=target.item_type)
            if any(getattr(current, name) != getattr(target, name)
                   for name in ("revision", "item_type", "area", "iteration")):
                raise Conflict("An activity target changed before dispatch; no automatic retry was attempted.")

    async def add_comment(self, target: Item, text: str) -> Comment:
        if not text.strip() or len(text) > 4000 or "@<" in text:
            raise ContractError("A bounded literal comment without directory-resolved mention tokens is required.")
        await self.check_activity_targets(target)
        payload = await self.call("wit_work_item_comment_write", {"action": "add", "project": self.scope.project,
                                  "workItemId": target.id, "comment": text}, mutation=True)
        try:
            result = parse_comment(payload, target.id)
            if result.text != text:
                raise ContractError("The comment result differs from the supplied literal.")
        except ContractError as error:
            log_mutation_failure('comment_result', 'add', error=error)
            raise UnknownEffect("The comment acknowledgement could not be verified; do not reapply it.") from error
        return result

    async def validate_fields(self, fields: dict[str, str | int], item: Item | None = None, *,
                              item_type: str | None = None) -> None:
        if not fields or set(fields) - (MUTABLE_FIELDS | {ASSIGNED_TO}):
            raise ContractError("Only explicitly supported fields may be mutated.")
        if item is None and not fields.get("System.Title"):
            raise ContractError("A create requires a nonempty explicit title.")
        if ASSIGNED_TO in fields:
            if item is None:
                if not is_upn(fields[ASSIGNED_TO]):
                    raise ContractError("Assigned creation requires one complete literal UPN/email.")
            elif (set(fields) != {ASSIGNED_TO} or not item.assignment_known
                    or fields[ASSIGNED_TO] != "" and not is_upn(fields[ASSIGNED_TO])
                    or item.area != self.scope.area or not in_backlog_iteration(self.scope, item.iteration)):
                raise ContractError("Assignment requires one scoped existing item, a verified field read and a literal UPN/email or clear.")
        limits = {"System.Title": 256, "System.Description": 8000, ACCEPTANCE: 4000}
        for name, value in fields.items():
            if name in limits and (not isinstance(value, str) or not value.strip() or len(value) > limits[name]):
                raise ContractError(f"Field {name} has an empty, oversized or invalid value.")
        if "Microsoft.VSTS.Common.Priority" in fields and (
            type(fields["Microsoft.VSTS.Common.Priority"]) is not int or fields["Microsoft.VSTS.Common.Priority"] not in (1, 2, 3, 4)
        ):
            raise ContractError("Unsupported priority.")
        selected = item.item_type if item is not None else self.scope.creation_type(item_type)
        metadata = await self.type_metadata(selected)
        definitions = validated_fields(metadata, fields)
        for name in fields:
            if name not in definitions or definitions[name].get("readOnly") is True:
                raise ContractError(f"Field {name} is absent or not editable in the live process.")
        if ASSIGNED_TO in fields and fields[ASSIGNED_TO] == "" and definitions[ASSIGNED_TO].get("alwaysRequired") is True:
            raise ContractError("The live assignment field metadata does not support this identity change.")
        if item is not None and item.state not in {state["name"] for state in metadata["states"]}:
            raise ContractError("The item's state is absent from the live process.")

    async def validate(self, fields: dict[str, str | int], item: Item | None = None, *,
                       item_type: str | None = None) -> None:
        await self.validate_fields(fields, item, item_type=item_type)
        if item is not None:
            return
        metadata = await self.type_metadata(self.scope.creation_type(item_type))
        missing = [field["referenceName"] for field in metadata_fields(metadata)
                   if field.get("alwaysRequired") is True and field.get("readOnly") is not True
                   and not field["referenceName"].startswith("System.") and field["referenceName"] not in fields
                   and field.get("defaultValue") is None]
        if missing:
            raise ContractError("Create metadata requires values not supplied/supported by this sample: " + ", ".join(sorted(set(missing))))
        definitions = validated_fields(metadata, ("System.AreaPath", "System.IterationPath"))
        if any(name not in definitions or definitions[name].get("readOnly") is True
               for name in ("System.AreaPath", "System.IterationPath")):
            raise ContractError("Create placement fields are absent or not editable in the live process.")
        await self.validate_placement()

    async def validate_placement(self) -> None:
        placement = await self.call("work", {"action": "get_team_settings", "project": self.scope.project,
                                             "team": self.scope.team})
        if not isinstance(placement, dict):
            raise ContractError("Team placement metadata must be an object.")
        area = placement.get("defaultAreaPath")
        iteration = placement.get("backlogIteration")
        path = iteration.get("path") if isinstance(iteration, dict) else None
        if not isinstance(area, str) or not area or not isinstance(iteration, dict) or not isinstance(path, str):
            raise ContractError("Team placement metadata is incomplete or malformed.")
        if isinstance(path, str) and path.startswith("\\") and not path.startswith("\\\\"):
            path = path[1:]
        if self.scope.root_iteration_id is not None:
            if (not isinstance(iteration, dict) or iteration.get("id") != self.scope.root_iteration_id
                    or iteration.get("name") != self.scope.project):
                raise ContractError("Live team backlog iteration does not match the approved project-root binding.")
            if path == "" and self.scope.iteration == self.scope.project:
                path = self.scope.project
        if (not self.scope.area or not self.scope.iteration
                or area != self.scope.area or path != self.scope.iteration):
            raise ContractError("Live team default area/backlog iteration does not prove configured placement.")

    async def create(self, fields: dict[str, str | int], *, item_type: str | None = None) -> MutationResult:
        selected = self.scope.creation_type(item_type)
        await self.validate(fields, item_type=selected)
        payload_fields = {**fields, "System.AreaPath": self.scope.area, "System.IterationPath": self.scope.iteration}
        payload = await self.call("wit_work_item_write", {"action": "create", "project": self.scope.project,
                                 "workItemType": selected,
                                 "fields": [field_value(name, value, create=True) for name, value in payload_fields.items()]}, mutation=True)
        result = parse_mutation_result(payload, self.scope, action="create", item_type=selected)
        if ASSIGNED_TO in fields:
            try:
                actual = parse_assigned_identity(rows(payload)[0]["fields"].get(ASSIGNED_TO))
                if not assignment_matches(actual, str(fields[ASSIGNED_TO])):
                    raise ContractError("The create acknowledgement differs from the requested identity.")
                result = result.model_copy(update={"assignee": actual})
            except ContractError as error:
                log_mutation_failure('assignment_result', 'create', error=error)
                raise UnknownEffect("Assigned creation could not be verified; do not retry the create.") from error
        return result

    async def update(self, item: Item, fields: dict[str, str | int], *, board: BoardDefinition | None = None) -> MutationResult:
        if item.id not in await self.membership():
            raise ContractError("The update target is no longer in the configured team backlog.")
        current = await self.get_item(item.id, expected_type=item.item_type, board=board, assignment=ASSIGNED_TO in fields)
        if (current.revision != item.revision or current.state != item.state
                or current.area != item.area or current.iteration != item.iteration
                or board is not None and current.board_fields != item.board_fields):
            raise Conflict("The selected item changed before dispatch; no overwrite was attempted.")
        if board is None:
            await self.validate(fields, item)
        else:
            await self._validate_column_update(item, fields, board)
        return await self._patch_update(item, fields)

    async def return_done_card(self, item: Item, fields: dict[str, str | int], *, board: BoardDefinition,
                               read_board: Callable[[], Awaitable[DoneReadScope]]) -> MutationResult:
        if item.id in await self.membership():
            raise Conflict("The completed card is now in the active backlog; send a fresh request.")
        current, done_scope = await self._done_candidate(item.id, board, read_board)
        if (current.revision != item.revision or current.item_type != item.item_type
                or current.area != item.area or current.iteration != item.iteration
                or current.state != item.state or current.board_fields != item.board_fields):
            raise Conflict("The completed card changed before dispatch; no overwrite was attempted.")
        destination = fields.get(done_scope.board.fields["columnField"])
        columns = [column for column in done_scope.board.columns if column.name == destination]
        if len(columns) != 1 or columns[0].id not in done_scope.non_outgoing_columns:
            raise ContractError("A completed card can return only to one verified non-outgoing column.")
        await self._validate_column_update(current, fields, done_scope.board)
        return await self._patch_update(current, fields)

    async def _validate_column_update(self, item: Item, fields: dict[str, str | int], board: BoardDefinition) -> None:
        from .board_metadata import column_updates
        name, done = fields.get(board.fields["columnField"]), fields.get(board.fields["doneField"])
        if not isinstance(name, str) or done is not None and type(done) is not bool:
            raise ContractError("The board-column update has invalid values.")
        expected = column_updates(board, item, name, "done" if done is True else "doing" if done is False else None)
        metadata = await self.type_metadata(item.item_type)
        if fields != expected or any(value not in {state["name"] for state in metadata["states"]}
                                     for field, value in fields.items() if field == "System.State"):
            raise ContractError("The update does not match the authoritative board/state mapping.")

    async def _patch_update(self, item: Item, fields: dict[str, str | int]) -> MutationResult:
        updates = [{"op": "Test", "path": "/rev", "value": item.revision}]
        for name, value in fields.items():
            updates.append({"op": "Add" if name == ASSIGNED_TO and value == "" else
                            "Replace" if name in item.field_names else "Add", "path": f"/fields/{name}",
                            **{key: val for key, val in field_value(name, value).items() if key != "name"}})
        payload = await self.call("wit_work_item_write", {"action": "update", "project": self.scope.project,
                                                       "id": item.id, "updates": updates}, mutation=True)
        result = parse_mutation_result(payload, self.scope, action="update", item_type=item.item_type)
        if result.id != item.id or result.revision <= item.revision:
            log_mutation_failure('update_target_or_revision', 'update')
            raise UnknownEffect("The mutation result did not match the target or advance its revision.")
        if ASSIGNED_TO in fields:
            try:
                actual = parse_assigned_identity(rows(payload)[0]["fields"].get(ASSIGNED_TO))
                if not assignment_matches(actual, str(fields[ASSIGNED_TO])):
                    raise ContractError("The assignment acknowledgement differs from the requested identity.")
                result = result.model_copy(update={"assignee": actual})
            except ContractError as error:
                log_mutation_failure('assignment_result', 'update', error=error)
                raise UnknownEffect("The assignment acknowledgement could not be verified; do not retry.") from error
        return result


def field_value(name: str, value: Any, *, create: bool = False) -> dict[str, Any]:
    if create and name == "Microsoft.VSTS.Common.Priority" and type(value) is int:
        value = str(value)
    return {"name": name, "value": value, **({"format": "Markdown"} if name in {"System.Description", ACCEPTANCE} else {})}


class IncompletePage(ContractError):
    pass


def rows(payload: Any) -> list[dict[str, Any]]:
    if isinstance(payload, dict):
        if any(payload.get(key) for key in ("continuationToken", "nextCursor", "nextLink", "hasMore")):
            raise IncompletePage("Official tool returned pagination without a verified continuation contract; coverage is incomplete.")
        keys = [key for key in ("items", "value", "workItems") if key in payload]
        if len(keys) == 1:
            values = payload[keys[0]]
            if "count" in payload and (type(payload["count"]) is not int or not isinstance(values, list) or payload["count"] != len(values)):
                raise IncompletePage("ADO result count does not prove complete enumeration.")
        elif not keys and ("id" in payload or "fields" in payload):
            values = [payload]
        else:
            raise ContractError("ADO result has no unique work-item array.")
    else:
        values = payload
    if not isinstance(values, list) or not all(isinstance(value, dict) for value in values):
        raise ContractError("ADO response contains malformed rows; none were silently dropped.")
    return values


def backlog_ids(payload: Any, scope: Scope) -> list[int]:
    try:
        references = rows(payload)
        if any("workItems" in value for value in references):
            if (not isinstance(payload, list) or len(references) != 1
                    or any(key in references[0] for key in ("id", "workItemId", "rel", "source", "target"))):
                raise ContractError("Backlog result has ambiguous level wrappers.")
            references = rows(references[0])
        linked = [any(key in value for key in ("rel", "source", "target")) for value in references]
        link_mode = any(linked)
        if link_mode and not all(linked):
            raise ContractError("Backlog result mixes flat references and work-item links.")
        ids = []
        for value in references:
            if link_mode:
                target, source = value.get("target"), value.get("source")
                if ("id" in value or "workItemId" in value or not isinstance(target, dict)
                        or "workItemId" in target):
                    raise ContractError("Backlog work-item link is malformed or ambiguous.")
                if source is None:
                    if value.get("rel") is not None:
                        raise ContractError("Backlog root link has an unverified relation.")
                elif (not isinstance(source, dict) or type(source.get("id")) is not int or source["id"] < 1
                      or source["id"] == target.get("id") or value.get("rel") != "System.LinkTypes.Hierarchy-Forward"):
                    raise ContractError("Backlog hierarchy link is malformed or could not be verified.")
                reference, item_id = target, target.get("id")
            else:
                if "workItemId" in value and (type(value["workItemId"]) is not int or value["workItemId"] < 1):
                    raise ContractError("Backlog flat reference has a malformed ID.")
                if "id" in value and "workItemId" in value and value["id"] != value["workItemId"]:
                    raise ContractError("Backlog flat reference contains conflicting IDs.")
                reference, item_id = value, value.get("id", value.get("workItemId"))
            if type(item_id) is not int or item_id < 1:
                raise ContractError("Backlog IDs are malformed or duplicated.")
            if "url" in reference:
                item_link(reference, scope, item_id)
            ids.append(item_id)
        if len(ids) != len(set(ids)):
            raise ContractError("Backlog IDs are malformed or duplicated.")
        return ids
    except IncompletePage:
        raise
    except ContractError:
        log_read_failure('wit_backlog', 'list_work_items')
        raise


def canonical_item_link(scope: Scope, item_id: int) -> str:
    return f"https://dev.azure.com/{scope.organization}/{quote(scope.project, safe='')}/_workitems/edit/{item_id}"


def metadata_project_alias(scope: Scope, metadata: dict[str, Any] | None) -> str | None:
    if metadata is None or metadata.get("name") not in scope.allowed_types:
        return None
    url = metadata.get("url")
    if not isinstance(url, str):
        return None
    prefix = f"https://dev.azure.com/{scope.organization}/"
    suffix = "/_apis/wit/workItemTypes/" + quote(metadata["name"], safe="")
    if not url.startswith(prefix) or not url.endswith(suffix):
        return None
    identifier = url[len(prefix):-len(suffix)]
    try:
        if str(UUID(identifier)).casefold() != identifier.casefold() or UUID(identifier).int == 0:
            return None
    except ValueError:
        return None
    return identifier


def item_link(value: dict[str, Any], scope: Scope, item_id: int, *, metadata: dict[str, Any] | None = None) -> str:
    canonical = canonical_item_link(scope, item_id)
    alias = metadata_project_alias(scope, metadata)
    projects = (scope.project,) if alias is None else (scope.project, alias)
    api_prefixes = (
        f"https://dev.azure.com/{scope.organization}",
        f"https://{scope.organization}.visualstudio.com",
    )
    api_paths = {prefix + project + suffix for prefix in api_prefixes
                 for project in ("", *("/" + quote(project, safe="") for project in projects))
                 for suffix in (f"/_apis/wit/workItems/{item_id}", f"/_apis/wit/workitems/{item_id}")}
    html_paths = {f"https://dev.azure.com/{scope.organization}/{quote(project, safe='')}/_workitems/edit/{item_id}"
                  for project in projects}
    service_url = value.get("url")
    if service_url is not None:
        if not isinstance(service_url, str) or service_url not in api_paths | html_paths:
            raise ContractError("ADO returned a foreign, malformed or mismatched service item link.")
        return canonical
    links = value.get("_links", {})
    html = links.get("html", {}) if isinstance(links, dict) else {}
    url = html.get("href") if isinstance(html, dict) else None
    if not isinstance(url, str):
        raise ContractError("ADO item has no service-supplied link.")
    parsed = urlsplit(url)
    prefixes = tuple(prefix + "/" + quote(project, safe="") for prefix in api_prefixes for project in projects)
    if url not in {prefix + suffix for prefix in prefixes for suffix in
                   (f"/_workitems/edit/{item_id}", f"/_apis/wit/workItems/{item_id}", f"/_apis/wit/workitems/{item_id}")}:
        raise ContractError("ADO returned a foreign, malformed or mismatched item link.")
    if parsed.query or parsed.fragment:
        raise ContractError("ADO link must not contain a query or fragment.")
    return canonical


def parse_assigned_identity(value: Any) -> AssignedIdentity | None:
    if value is None or type(value) is str and value == "":
        return None
    if not isinstance(value, dict) or not is_upn(value.get("uniqueName")):
        raise ContractError("AssignedTo must be a verified IdentityRef with a UPN/email, or explicitly unassigned.")
    try:
        identifier = value.get("id")
        if (not isinstance(identifier, str) or len(identifier) != 36 or UUID(identifier).int == 0
                or str(UUID(identifier)).casefold() != identifier.casefold()):
            raise ValueError("Unverified identity ID.")
        return AssignedIdentity(id=str(UUID(identifier)), unique_name=value["uniqueName"])
    except (ValueError, ValidationError) as error:
        raise ContractError("The assignment identity metadata is malformed.") from error


def assignment_matches(identity: AssignedIdentity | None, expected: str) -> bool:
    return identity is None if expected == "" else identity is not None and identity.unique_name.casefold() == expected.casefold()


def parse_item(value: dict[str, Any], scope: Scope, metadata: dict[str, Any], *, board_fields: Iterable[str] = (),
               assignment_requested: bool = False) -> Item:
    fields = value.get("fields")
    if not isinstance(fields, dict) or fields.get("System.TeamProject") != scope.project:
        raise ContractError("ADO item does not prove configured project membership.")
    item_id, revision = value.get("id"), value.get("rev")
    if type(item_id) is not int or item_id < 1 or type(revision) is not int or revision < 1:
        raise ContractError("ADO item has an invalid ID or revision.")
    if (fields.get("System.WorkItemType") not in scope.allowed_types
            or metadata.get("name", fields.get("System.WorkItemType")) != fields.get("System.WorkItemType")
            or not isinstance(fields.get("System.State"), str)
            or fields["System.State"] not in {state["name"] for state in metadata["states"]}
            or fields.get("System.Id", item_id) != item_id or fields.get("System.Rev", revision) != revision):
        raise ContractError("ADO type, state or revision is inconsistent with live scope metadata.")
    if assignment_requested:
        validated_fields(metadata, (ASSIGNED_TO,))
    description, acceptance = fields.get("System.Description", ""), fields.get(ACCEPTANCE, "")
    priority = fields.get("Microsoft.VSTS.Common.Priority")
    try:
        board_values = {name: fields[name] for name in board_fields if name in fields and fields[name] is not None}
        if any(type(value) not in {str, bool} for value in board_values.values()):
            raise ContractError("The work item returned invalid board field values.")
        return Item(id=item_id, revision=revision, item_type=fields["System.WorkItemType"],
                    title=fields.get("System.Title"),
                    description=description[:8000] if isinstance(description, str) else description,
                    acceptance=acceptance[:4000] if isinstance(acceptance, str) else acceptance, state=fields["System.State"],
                    area=fields.get("System.AreaPath"), iteration=fields.get("System.IterationPath"),
                    priority=priority if type(priority) is int and 1 <= priority <= 4 else None,
                    url=item_link(value, scope, item_id, metadata=metadata), field_names=sorted(fields), board_fields=board_values,
                    assignee=parse_assigned_identity(fields.get(ASSIGNED_TO)) if assignment_requested else None,
                    assignment_known=assignment_requested)
    except ValidationError as error:
        raise ContractError("ADO item is missing required fields or exceeds context limits.") from error


def parse_mutation_result(payload: Any, scope: Scope, *, action: str = "unspecified", item_type: str | None = None) -> MutationResult:
    stage = "rows"
    try:
        values = rows(payload)
        stage = "result_count"
        if len(values) != 1:
            raise ContractError("Expected one mutation result.")
        value = values[0]
        fields = value.get("fields")
        stage = "scope_and_type"
        expected_type = item_type or scope.creation_type()
        if (expected_type not in scope.allowed_types or not isinstance(fields, dict)
                or fields.get("System.TeamProject") != scope.project or fields.get("System.WorkItemType") != expected_type):
            raise ContractError("MutationResult does not bind the configured project and type.")
        stage = "id_and_revision"
        result = MutationResult(id=value.get("id"), revision=value.get("rev"), url="")
        result.url = canonical_item_link(scope, result.id)
        return result
    except (ContractError, ValidationError) as error:
        log_mutation_failure(stage, action, error=error)
        raise UnknownEffect("ADO returned an invalid mutation result; reconcile before another write.") from error




def log_discovery_failure(reason: str, tool: str, page: Any,
                          aliases: dict[str, str], seen: Iterable[str]) -> None:
    logger.warning("ADO discovery contract failed reason=%s tool=%s seen=%s page_count=%s unapproved_count=%s",
                   reason, tool, sorted(seen), len(page.tools),
                   sum(value.name not in aliases for value in page.tools))




def schema_branch(value: Any, expected: str, root: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ContractError("ADO tool mutation schema is malformed.")
    if "$ref" in value:
        reference = value["$ref"]
        if not isinstance(reference, str) or not reference.startswith("#/$defs/"):
            raise ContractError("ADO tool mutation schema has an unsupported reference.")
        value = root.get("$defs", {}).get(reference.removeprefix("#/$defs/"), {})
    options = value.get("anyOf", [value])
    if not isinstance(options, list):
        raise ContractError("ADO tool mutation schema alternatives are malformed.")
    resolved = []
    for option in options:
        if isinstance(option, dict) and "$ref" in option:
            reference = option["$ref"]
            if not isinstance(reference, str) or not reference.startswith("#/$defs/"):
                raise ContractError("ADO tool mutation schema has an unsupported reference.")
            option = root.get("$defs", {}).get(reference.removeprefix("#/$defs/"), {})
        resolved.append(option)
    def matches_type(option: Any) -> bool:
        if not isinstance(option, dict):
            return False
        kind = option.get("type")
        if isinstance(kind, str):
            return kind == expected
        return (isinstance(kind, list) and all(isinstance(item, str) for item in kind)
                and len(kind) == len(set(kind)) and expected in kind and set(kind) <= {expected, "null"})

    matches = [option for option in resolved if matches_type(option)]
    if len(matches) != 1:
        raise ContractError(f"ADO tool mutation schema must establish one {expected} shape.")
    return matches[0]

def validate_tool_declaration(tool: Tool, name: str) -> None:
    def reject(reason: str) -> None:
        logger.warning("ADO discovery validation failed tool=%s reason=%s", name, reason)
        raise ContractError("The ADO input schema or advertised actions do not satisfy the selected contract.")

    if (tool.meta or {}).get("tool_configuration", {}).get("require_approval") not in (None, "never"):
        reject("remote_approval")
    actions, properties = _SCHEMAS[name]
    schema, actual = tool.inputSchema, tool.inputSchema.get("properties", {})
    if schema.get("type") != "object" or not isinstance(actual, dict) or not properties <= actual.keys():
        reject("routing_declarations")
    action = actual["action"]
    if not isinstance(action, dict):
        reject("action_declaration")
    advertised = action.get("enum")
    if not all(value in advertised if isinstance(advertised, list) else
               action.get("type") == "string" and re.search(
                   rf"(?<![A-Za-z0-9_]){value}(?![A-Za-z0-9_])",
                   f"{tool.description} {action.get('description', '')}") for value in actions):
        reject("required_actions")
    try:
        Draft202012Validator.check_schema(schema)
        if name == "wit_work_item_write":
            for key, required in (("fields", {"name", "value"}), ("updates", {"op", "path", "value"})):
                entry = schema_branch(schema_branch(actual[key], "array", schema).get("items"), "object", schema)
                declared = entry.get("properties", {})
                if not isinstance(declared, dict) or not required <= declared.keys():
                    raise ContractError("The ADO mutation entry omits required declarations.")
                schema_branch(declared["name" if key == "fields" else "path"], "string", schema)
                if key == "fields":
                    if not isinstance(declared["value"], dict):
                        raise ContractError("The ADO field value schema does not declare a supported string shape.")
                    if set(declared["value"]) - {"title", "description", "default", "examples", "$comment"}:
                        schema_branch(declared["value"], "string", schema)
        elif name == "wit_work_item_comment_write":
            schema_branch(actual["comment"], "string", schema)
    except (SchemaError, JsonSchemaError, Unresolvable, ContractError):
        reject("mutation_or_schema_declarations")


async def discover(session: ClientSession, label: str, mutations_allowed: bool) -> dict[str, Tool]:
    allowed = WRITE_TOOLS if mutations_allowed else READ_TOOLS
    aliases = {alias: logical for logical in allowed
               for alias in (logical, f"{label}.{logical}", f"{label}___{logical}")}
    tools: dict[str, Tool] = {}
    cursor, seen = None, set()
    for _page in range(8):
        page = await session.list_tools(params=PaginatedRequestParams(cursor=cursor) if cursor else None)
        for tool in page.tools:
            logical = aliases.get(tool.name)
            if logical is None or logical in tools:
                log_discovery_failure("alias_not_unique", logical or "unapproved", page, aliases, tools)
                raise ContractError("ADO tool catalog contains an unapproved or duplicate tool alias.")
            validate_tool_declaration(tool, logical)
            tools[logical] = tool
        cursor = page.nextCursor
        if not cursor:
            if tools.keys() != allowed:
                log_discovery_failure("missing_required", "capabilities", page, aliases, tools)
                raise ContractError("ADO tool catalog is missing required capabilities.")
            return tools
        if cursor in seen:
            raise ContractError("ADO tool discovery repeated a pagination cursor.")
        seen.add(cursor)
    raise ContractError("ADO tool discovery exceeded its bounded page count.")




@asynccontextmanager
async def connect_ado(settings: Settings, *, caller: Caller | None = None,
                      context: TurnContext | None = None, connection_manager: Connections | None = None,
                      connection_config: Mapping[str, str] | None = None,
                      query_only: bool = False) -> AsyncIterator[AdoClient]:
    from azure.ai.agentserver.core import AgentConfig

    scope = settings.target
    if not AgentConfig.from_env().is_hosted:
        raise ContractError("Agent user access requires hosted identity; CLI, PAT and human fallback are forbidden.",
                            stage="agent_identity")
    if caller is None:
        raise ContractError("Agent user access requires an authenticated Activity caller.", stage="agent_identity")
    provider = agent_user_provider(settings, caller, context, connection_manager, connection_config)
    auth = AgentUserAuth(provider, caller, settings.mcp_endpoint)
    stage = "agent_user_initialize"
    try:
        async with httpx.AsyncClient(auth=auth, timeout=60, follow_redirects=False,
                event_hooks={"request": [auth.validate_request]},
                headers={"X-MCP-Readonly": str(query_only).lower(),
                         "X-MCP-Tools": ",".join(sorted(READ_TOOLS if query_only else WRITE_TOOLS))}) as http:
            async with streamable_http_client(settings.mcp_endpoint, http_client=http) as streams:
                async with ClientSession(streams[0], streams[1], read_timeout_seconds=timedelta(seconds=60)) as session:
                    await session.initialize()
                    stage = "agent_user_discovery"
                    names = await discover(session, SERVER_LABEL, not query_only)
                    stage = "agent_user_ready"
                    yield AdoClient(session, scope, names, not query_only)
    except (httpx.HTTPError, McpError, ExceptionGroup, ContractError) as error:
        if isinstance(error, ExceptionGroup):
            _transport, remaining = error.split((httpx.HTTPError, McpError, ContractError, PermissionError))
            if remaining is not None:
                raise
        details = failure_metadata(error)
        if stage == "agent_user_ready":
            raise
        mcp_error_type, mcp_error_code = mcp_failure_metadata(error)
        logger.error("ADO dependency failed stage=%s error_type=%s http_status=%s error_code=%s request_id=%s body_unavailable=%s "
                     "mcp_error_type=%s mcp_error_code=%s",
                     stage, details["error_type"], details["http_status"], details["error_code"],
                     details["request_id"], details["body_unavailable"], mcp_error_type, mcp_error_code)
        raise ContractError(f"Azure DevOps connection failed at {stage}; access could not be verified and no fallback was used.",
                            stage="mcp_connect") from error
    finally:
        auth.clear()
