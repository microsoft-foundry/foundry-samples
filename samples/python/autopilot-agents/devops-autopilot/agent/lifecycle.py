"""Supply soft delete and restore, absent from the sample's allowed MCP operations.
Use agent-user REST access limited to project-scoped item/Recycle Bin routes;
never retry a mutation, and verify its result before reporting success.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable, Mapping
from contextlib import asynccontextmanager
import json
import logging
import re
from urllib.parse import quote

import httpx
from microsoft_agents.hosting.core import Connections, TurnContext
from microsoft_agents.hosting.core.authorization import AccessTokenProviderBase

from .mcp_client import (
    ADO_REST_SCOPE, Conflict, ContractError, UnknownEffect, canonical_item_link, failure_metadata,
    agent_user_provider, agent_user_token, in_backlog_iteration, parse_item
)
from .models import Caller, Item, Scope
from .settings import Settings

logger = logging.getLogger(__name__)


def parse_deleted(value: object, scope: Scope, item_id: int, metadata: dict) -> Item:
    if type(item_id) is not int or not 0 < item_id <= 2147483647:
        raise ContractError("The recycle-bin response requires one exact positive int32 item ID.")
    if not isinstance(value, dict):
        raise ContractError("The recycle-bin response lacks an authoritative work item.")
    outer_id = value.get("id")
    if not (type(outer_id) is int and outer_id == item_id or isinstance(outer_id, str) and outer_id == str(item_id)):
        raise ContractError("The recycle-bin response selected a different item.")
    project_values = [value[key] for key in ("project", "Project") if key in value]
    if not project_values or any(project != scope.project for project in project_values):
        raise ContractError("The deleted item is not in the configured project.")
    deleted = [value[key] for key in ("deletedDate", "DeletedDate") if key in value]
    if (not deleted or any(not isinstance(date, str) or not 0 < len(date) <= 128 for date in deleted)
            or len(set(deleted)) != 1):
        raise ContractError("The recycle-bin response lacks consistent deletion metadata.")
    if not isinstance(value.get("resource"), dict):
        raise ContractError("The recycle-bin response lacks typed item details.")
    item = parse_item({**value["resource"], "url": canonical_item_link(scope, item_id)}, scope, metadata)
    if (item.id != item_id or item.area != scope.area or not in_backlog_iteration(scope, item.iteration)
            or item.item_type not in scope.allowed_types):
        raise ContractError("The deleted item does not match a bound work-item type and team placement.")
    return item


class LifecycleAuth(httpx.Auth):
    def __init__(self, provider: AccessTokenProviderBase, caller: Caller, scope: Scope, *, query_only: bool = False) -> None:
        self.provider, self.caller = provider, caller
        self.base = f"https://dev.azure.com/{scope.organization}/{quote(scope.project, safe='')}/_apis/wit/"
        self.token: str | None = None
        self.query_only = query_only

    def validate_request(self, request: httpx.Request) -> None:
        if self.query_only and request.method != "GET":
            raise ContractError("Current-state verification is limited to recycle-bin GET requests.")
        path = str(request.url)
        patterns = {"GET": "recyclebin", "DELETE": "workitems", "PATCH": "recyclebin"}
        kind = patterns.get(request.method)
        if (kind is None or re.fullmatch(re.escape(self.base + kind + "/") + r"[1-9][0-9]{0,9}\?api-version=7\.1", path) is None):
            raise ContractError("Lifecycle authentication is limited to the exact project, one item and API 7.1.")
        item_id = int(path.split("/")[-1].split("?")[0])
        if item_id > 2147483647:
            raise ContractError("Lifecycle item IDs must be positive int32 values.")
        if request.method == "PATCH" and request.content != b'{"isDeleted":false}':
            raise ContractError("Only restoration with isDeleted=false is supported.")
        if request.method != "PATCH" and request.content:
            raise ContractError("Lifecycle reads and soft deletion do not accept request bodies.")

    async def async_auth_flow(self, request: httpx.Request) -> AsyncIterator[httpx.Request]:
        self.validate_request(request)
        if self.token is None:
            self.token = await agent_user_token(self.provider, self.caller, ADO_REST_SCOPE)
        request.headers["Authorization"] = "Bearer " + self.token
        yield request

    def clear(self) -> None:
        self.token = None


class LifecycleClient:
    def __init__(self, http: httpx.AsyncClient, scope: Scope) -> None:
        self.http, self.scope = http, scope
        self.on_dispatch: Callable[[], None] | None = None
        self.base = f"https://dev.azure.com/{scope.organization}/{quote(scope.project, safe='')}/_apis/wit/"

    async def request(self, method: str, item_id: int) -> object:
        if type(item_id) is not int or not 0 < item_id <= 2147483647:
            raise ContractError("Lifecycle requires one exact positive int32 item ID.")
        mutation = method != "GET"
        if method not in {"GET", "DELETE", "PATCH"}:
            raise ContractError("Unsupported lifecycle operation.")
        kind = "workitems" if method == "DELETE" else "recyclebin"
        try:
            if mutation and self.on_dispatch is not None:
                self.on_dispatch()
            async with self.http.stream(method, self.base + kind + f"/{item_id}?api-version=7.1",
                                        content=b'{"isDeleted":false}' if method == "PATCH" else None,
                                        headers={"Content-Type": "application/json"} if method == "PATCH" else None) as response:
                status = response.status_code
                if status >= 300:
                    logger.warning("Lifecycle response rejected action=%s http_status=%s", method, status)
                if status in {401, 403, 404}:
                    cause = httpx.HTTPStatusError("Lifecycle endpoint refused access or target.", request=response.request, response=response)
                    raise ContractError(f"Lifecycle access or target unavailable (HTTP {status}); no lifecycle retry was attempted.") from cause
                if status in {409, 412}:
                    raise Conflict("Azure DevOps rejected the lifecycle operation; no retry was attempted.")
                if response.is_redirect or status not in ({200} if method == "GET" else {200, 204} if method == "DELETE" else {200}):
                    raise UnknownEffect("Lifecycle response is not definitive. Do not retry.") if mutation else ContractError("Recycle-bin read failed.")
                body = bytearray()
                async for chunk in response.aiter_bytes():
                    body.extend(chunk)
                    if len(body) > 1_000_000:
                        raise ValueError("Lifecycle response exceeds its bound.")
                if status == 204:
                    return None
                return json.loads(body)
        except (httpx.HTTPError, TimeoutError, OSError, ValueError) as error:
            details = failure_metadata(error)
            logger.warning("Lifecycle dependency failed action=%s error_type=%s http_status=%s",
                           method, details["error_type"], details["http_status"])
            if mutation:
                raise UnknownEffect("The lifecycle response is unknown. Do not retry.") from error
            raise ContractError("The recycle-bin item could not be read; no fallback was used.") from error

    async def deleted(self, item_id: int, metadata: dict) -> Item:
        return parse_deleted(await self.request("GET", item_id), self.scope, item_id, metadata)

    async def mutate(self, action: str, item: Item, metadata: dict) -> Item:
        if action not in {"delete", "restore"}:
            raise ContractError("Only soft delete and restore are supported.")
        value = await self.request("DELETE" if action == "delete" else "PATCH", item.id)
        try:
            if value is not None:
                result = parse_deleted(value, self.scope, item.id, metadata)
                if result.revision < item.revision:
                    raise ContractError("The lifecycle result predates the scoped item.")
            if action == "delete":
                verified = await self.deleted(item.id, metadata)
                if verified.revision < item.revision:
                    raise ContractError("The deleted-item readback predates the scoped item.")
                return verified
            if value is None:
                raise ContractError("Restore did not return its authoritative item.")
            return result
        except (ContractError, Conflict) as error:
            raise UnknownEffect("Lifecycle dispatch may have succeeded but its result/readback could not be verified. Do not retry.") from error


@asynccontextmanager
async def connect_lifecycle(settings: Settings, *, caller: Caller, context: TurnContext,
                            connection_manager: Connections, connection_config: Mapping[str, str] | None = None,
                            query_only: bool = False):
    settings.authorize(caller)
    provider = agent_user_provider(settings, caller, context, connection_manager, connection_config)
    auth = LifecycleAuth(provider, caller, settings.target, query_only=query_only)
    try:
        async with httpx.AsyncClient(auth=auth, follow_redirects=False, timeout=30) as http:
            yield LifecycleClient(http, settings.target)
    finally:
        auth.clear()
