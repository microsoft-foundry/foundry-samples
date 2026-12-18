"""Explicit, verified board configuration for one authenticated hired instance."""

from __future__ import annotations

from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
import json
import re
from typing import Annotated, Literal
from urllib.parse import quote, unquote, urlsplit
from uuid import UUID

from azure.ai.agentserver.core import AgentConfig
from azure.ai.agentserver.core.storage import (
    FoundryStateStore, FoundryStorageConflictError, FoundryStorageError, FoundryStorageNotFoundError,
    FoundryStoragePreconditionError
)
from azure.core.exceptions import ServiceRequestError, ServiceResponseError
from azure.core.pipeline import PipelineRequest
from azure.core.pipeline.policies import SansIOHTTPPolicy
from azure.identity.aio import ManagedIdentityCredential
from pydantic import Field

from .board_metadata import BoardDefinition
from .mcp_client import AdoClient, validated_fields, validate_type_metadata
from .models import MAX_BOARD_URL_LENGTH, Caller, Contract, Scope, ShortText, digest
from .settings import Settings

STORE_NAME = "devops-board-configuration-v1"


class BoardError(RuntimeError):
    def __init__(self, message: str, *, stage: str | None = None) -> None:
        super().__init__(message)
        self.stage = stage


class BoardChangeUnknown(BoardError):
    pass


class BoardConnectionConflict(BoardError):
    pass


class NoStorageRetry(SansIOHTTPPolicy):
    def on_request(self, request: PipelineRequest) -> None:
        request.context.options["retry_total"] = 0


@dataclass(frozen=True)
class BoardLink:
    organization: str
    project: str
    team: str
    name: str

    @property
    def url(self) -> str:
        return (f"https://dev.azure.com/{self.organization}/{quote(self.project, safe='')}"
                f"/_boards/board/t/{quote(self.team, safe='')}/{quote(self.name, safe='')}")


def reject_truncated_board_link(value: str) -> None:
    if re.search(r"https?://[^\s<>]*(?:\u2026|\.\.\.)", value, re.IGNORECASE):
        raise BoardError("The board link is visibly truncated.", stage="board_link_truncated")


def parse_board_link(value: str) -> BoardLink:
    reject_truncated_board_link(value)
    if len(value) > MAX_BOARD_URL_LENGTH or any(char.isspace() or ord(char) < 32 for char in value):
        raise BoardError("Use one HTTPS team-board link, with spaces URL-encoded.")
    parts = urlsplit(value)
    if (parts.scheme != "https" or not parts.netloc.isascii() or parts.netloc.casefold() != parts.hostname
            or parts.username is not None or parts.password is not None or parts.port is not None
            or parts.query or parts.fragment
            or not parts.hostname or re.search(r"%(?![0-9a-fA-F]{2})", parts.path)):
        raise BoardError("Use a full named team-board link without credentials, ports, query or fragment.")
    try:
        path = [unquote(segment, errors="strict") for segment in parts.path.strip("/").split("/")]
    except UnicodeError as error:
        raise BoardError("The board link has invalid URL encoding.") from error
    if parts.hostname == "dev.azure.com" and len(path) == 7:
        org, project, boards, board, marker, team, name = path
    elif re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9-]{0,63}\.visualstudio\.com", parts.hostname) and len(path) == 6:
        org = parts.hostname.removesuffix(".visualstudio.com")
        project, boards, board, marker, team, name = path
    else:
        raise BoardError("Use a full named team-board link; a project Boards page does not identify a team and backlog.")
    if (not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9-]{0,63}", org)
            or (boards, board, marker) != ("_boards", "board", "t")
            or any(not segment.strip() or segment != segment.strip() or len(segment) > 256
                   or segment in {".", ".."} or any(char in segment for char in "/\\%\r\n\x00")
                   or any(ord(char) < 32 for char in segment) for segment in (project, team, name))):
        raise BoardError("The board link contains an unsupported or ambiguous path.")
    for segment in (project, team, name):
        try:
            UUID(segment)
        except ValueError:
            continue
        raise BoardError("Use named project, team and backlog components, not GUID-only links.")
    link = BoardLink(org, project, team, name)
    if len(link.url) > MAX_BOARD_URL_LENGTH:
        raise BoardError("The canonical team-board link is too long.")
    return link


def approved_settings(settings: Settings, link: BoardLink) -> Settings:
    return replace(settings, scope=Scope(link.organization, link.project, link.team, "",
                   max_items=settings.max_board_items), board_definition=None, board_name=link.name)


class BoardBinding(Contract):
    version: Literal[2] = 2
    tenant: ShortText
    instance: ShortText
    scope: Scope
    board_name: ShortText
    board_url: Annotated[str, Field(min_length=1, max_length=MAX_BOARD_URL_LENGTH)]
    agent_user: ShortText
    definition: BoardDefinition | None = None

    def settings_for(self, settings: Settings, caller: Caller) -> Settings:
        settings.authorize(caller)
        if (self.tenant != caller.tenant.casefold() or self.instance != caller.instance.casefold()
                or self.agent_user != caller.agent_user_id):
            raise BoardError("Stored board configuration does not match the authenticated hired instance and agent user.",
                             stage="agent_identity")
        link = parse_board_link(self.board_url)
        if (link.name != self.board_name or not self.scope.backlog
                or (self.scope.organization, self.scope.project, self.scope.team) != (link.organization, link.project, link.team)):
            raise BoardError("Stored board configuration no longer matches the approved target policy.")
        if (self.definition is None or self.definition.name != self.board_name
                or not self.scope.item_types or len(set(self.scope.item_types)) != len(self.scope.item_types)
                or set(self.definition.type_states) != set(self.scope.item_types)
                or self.scope.item_type is not None and self.scope.item_type not in self.scope.item_types):
            raise BoardError("Stored board/type metadata is incomplete or inconsistent.")
        validate_placement(self.scope)
        return replace(settings, scope=replace(self.scope, max_items=settings.max_board_items),
                       board_definition=self.definition, board_name=self.board_name)


def validate_placement(scope: Scope) -> None:
    if not scope.area or not scope.iteration:
        raise BoardError("Team metadata did not identify a default area and backlog iteration path.", stage="team_placement")
    for value in (scope.area, scope.iteration):
        if (len(value) > 512 or not (value == scope.project or value.startswith(scope.project + "\\"))
                or "\\\\" in value or any(char in value for char in "/\r\n\x00")):
            raise BoardError("Team placement is not a canonical path in the selected project.")
    if scope.root_iteration_id is not None:
        if scope.iteration != scope.project or str(UUID(scope.root_iteration_id)) != scope.root_iteration_id:
            raise BoardError("The root iteration identity does not match the verified project root.")


async def verify_board(ado: AdoClient, link: BoardLink, caller: Caller, definition: BoardDefinition) -> BoardBinding:
    if ado.mutations_allowed:
        raise BoardError("Board setup must use a query-only agent connection.")
    metadata = await ado.backlog_metadata(board_name=link.name, validate_types=False)
    if metadata.get("name") != link.name:
        raise BoardError("The link's backlog name was not uniquely verified by team backlog metadata.", stage="backlog_name")
    category = metadata.get("id")
    if not isinstance(category, str) or not category or len(category) > 256 or any(char in category for char in "\r\n\x00"):
        raise BoardError("The selected backlog did not return an authoritative category ID.")
    default = metadata.get("defaultWorkItemType")
    types = tuple(row["name"] for row in metadata["workItemTypes"])
    if not 0 < len(types) <= 128 or len(set(types)) != len(types) or any(not kind or len(kind) > 256 for kind in types):
        raise BoardError("The backlog included types are malformed or ambiguous.")
    if default is not None and (not isinstance(default, dict) or default.get("name") not in types):
        raise BoardError("The backlog default type does not belong to its included types.")
    if definition.name != link.name:
        raise BoardError("The selected board definition did not match the named backlog.", stage="backlog_name")
    states = {}
    for kind in types:
        value = validate_type_metadata(await ado.call("wit_work_item", {
            "action": "get_type", "project": ado.scope.project, "workItemType": kind}), kind)
        fields = validated_fields(value, ("System.Title", "System.State", "System.AreaPath", "System.IterationPath"))
        if any(field.get("readOnly") is True for field in fields.values()):
            raise BoardError("Required work-item fields are not supported by the selected process.", stage="fields")
        states[kind] = [state["name"] for state in value["states"]]
        if any(kind not in column.state_mappings or column.state_mappings[kind] not in states[kind] for column in definition.columns):
            raise BoardError("Board columns do not provide verified per-type workflow-state mappings.", stage="column_mapping")
    placement = await ado.call("work", {"action": "get_team_settings", "project": ado.scope.project, "team": ado.scope.team})
    if not isinstance(placement, dict) or not isinstance(placement.get("backlogIteration"), dict):
        raise BoardError("The team did not return typed placement metadata.", stage="team_placement")
    iteration = placement["backlogIteration"]
    path = iteration.get("path")
    if isinstance(path, str) and path.startswith("\\") and not path.startswith("\\\\"):
        path = path[1:]
    root = None
    if path in ("", ado.scope.project) and iteration.get("name") == ado.scope.project and iteration.get("id") is not None:
        try:
            root = str(UUID(iteration["id"]))
        except (ValueError, KeyError, TypeError) as error:
            raise BoardError("The project-root iteration lacks a verified ID.") from error
        path = ado.scope.project
    area = placement.get("defaultAreaPath")
    if not isinstance(area, str) or not isinstance(path, str):
        raise BoardError("The team did not return a default area and iteration path.", stage="team_placement")
    scope = replace(ado.scope, backlog=category, area=area, iteration=path, root_iteration_id=root,
                    item_type=default["name"] if default is not None else types[0] if len(types) == 1 else None,
                    item_types=types)
    validate_placement(scope)
    if not caller.agent_user_id:
        raise BoardError("An authenticated agent user is required to verify the board.", stage="agent_identity")
    return BoardBinding(version=2, tenant=caller.tenant.casefold(), instance=caller.instance.casefold(), scope=scope,
                        board_name=link.name, board_url=link.url, agent_user=caller.agent_user_id,
                        definition=definition.model_copy(update={"type_states": states}))


class BoardConfigurations:
    def __init__(self, store: FoundryStateStore, exists: bool) -> None:
        self.store, self.exists = store, exists

    @staticmethod
    def key(caller: Caller) -> str:
        return digest(["board-binding-v1", caller.tenant.casefold(), caller.instance.casefold()])

    async def load(self, caller: Caller) -> BoardBinding | None:
        binding, _etag = await self.load_version(caller)
        return binding

    async def load_version(self, caller: Caller) -> tuple[BoardBinding | None, str | None]:
        if not self.exists:
            return None, None
        item = await self.store.get_item(self.key(caller))
        if item is None:
            return None, None
        if item.key != self.key(caller) or not isinstance(item.etag, str) or not item.etag:
            raise BoardError("Configuration read lacks a concurrency token.")
        return BoardBinding.model_validate_json(json.dumps(item.value)), item.etag

    async def replace(self, caller: Caller, previous: BoardBinding, desired: BoardBinding, etag: str) -> None:
        if (not self.exists or not etag or previous.tenant != desired.tenant or previous.instance != desired.instance
                or previous.agent_user != desired.agent_user or previous.tenant != caller.tenant.casefold()
                or previous.instance != caller.instance.casefold() or previous.agent_user != caller.agent_user_id):
            raise BoardError("Conditional replacement requires the existing instance binding and its read ETag.")
        try:
            saved = await self.store.set_item(self.key(caller), desired.model_dump(mode="json"), if_match=etag)
        except (FoundryStoragePreconditionError, FoundryStorageNotFoundError) as error:
            raise BoardConnectionConflict("The binding changed or disappeared before replacement. Nothing was overwritten; no retry was attempted.") from error
        except (FoundryStorageError, ServiceRequestError, ServiceResponseError, OSError, TimeoutError, ValueError) as error:
            raise BoardChangeUnknown("Board change outcome unknown. No write was resent; inspect configuration.") from error
        if (getattr(saved, "key", None) != self.key(caller) or not isinstance(getattr(saved, "etag", None), str)
                or not saved.etag or saved.etag == etag):
            raise BoardChangeUnknown("Board change outcome unknown. No write was resent; inspect configuration.")
        try:
            observed, observed_etag = await self.load_version(caller)
        except (BoardError, FoundryStorageError, ServiceRequestError, ServiceResponseError, OSError, TimeoutError, ValueError) as error:
            raise BoardChangeUnknown("Board change outcome unknown: acknowledgement readback failed. Do not resend; inspect configuration.") from error
        if observed != desired or observed_etag != saved.etag:
            raise BoardChangeUnknown("Board change outcome unknown: acknowledgement and readback did not agree. No retry; inspect configuration.")

    async def disconnect(self, caller: Caller, previous: BoardBinding, etag: str) -> None:
        if (not self.exists or not etag or previous.tenant != caller.tenant.casefold()
                or previous.instance != caller.instance.casefold() or previous.agent_user != caller.agent_user_id):
            raise BoardError("Conditional disconnect requires the existing instance binding and its read ETag.")
        try:
            deleted = await self.store.delete_item(self.key(caller), if_match=etag)
        except (FoundryStoragePreconditionError, FoundryStorageNotFoundError) as error:
            raise BoardConnectionConflict("The binding changed or disappeared before disconnect. Nothing was deleted; no retry was attempted.") from error
        except (FoundryStorageError, ServiceRequestError, ServiceResponseError, OSError, TimeoutError, ValueError) as error:
            raise BoardChangeUnknown("Board change outcome unknown. No write was resent; inspect configuration.") from error
        if getattr(deleted, "key", None) != self.key(caller) or getattr(deleted, "deleted", None) is not True:
            raise BoardChangeUnknown("Board change outcome unknown. No write was resent; inspect configuration.")
        try:
            observed = await self.load(caller)
        except (BoardError, FoundryStorageError, ServiceRequestError, ServiceResponseError, OSError, TimeoutError, ValueError) as error:
            raise BoardChangeUnknown("Board disconnect outcome unknown: acknowledgement readback failed. Do not resend; inspect configuration.") from error
        if observed is not None:
            raise BoardChangeUnknown("Board disconnect outcome unknown: a binding was present at readback. No retry; inspect configuration.")

    async def bind(self, caller: Caller, binding: BoardBinding) -> None:
        if not self.exists:
            raise BoardError("The configuration store was not explicitly opened for setup.")
        existing = await self.load(caller)
        if existing is None:
            try:
                created = await self.store.create_item(self.key(caller), binding.model_dump(mode="json"))
            except FoundryStorageConflictError as error:
                raise BoardConnectionConflict("Another setup request won the binding ownership. Inspect the connected board before trying setup again.") from error
            if created.key != self.key(caller) or not isinstance(created.etag, str) or not created.etag:
                raise BoardError("The binding may have been stored, but its acknowledgement lacks a concurrency token. Inspect configuration before retrying.")
            if await self.load(caller) != binding:
                raise BoardError("Configuration acknowledgement could not be reconciled. No ADO work item was changed.")
        elif existing != binding:
            raise BoardConnectionConflict("A different saved connection requires a verified conditional replacement.")


@asynccontextmanager
async def open_board_config(settings: Settings, *, create: bool = False):
    if not AgentConfig.from_env().is_hosted:
        raise BoardError("Board configuration requires hosted native storage; no local filesystem or human credential fallback is allowed.")
    async with ManagedIdentityCredential() as credential:
        if create:
            store = await FoundryStateStore.get_or_create(
                STORE_NAME, credential=credential, endpoint=settings.project_endpoint,
                user_isolation=False, item_ttl_seconds=-1, per_call_policies=[NoStorageRetry()])
        else:
            store = FoundryStateStore(STORE_NAME, credential=credential, endpoint=settings.project_endpoint,
                                      per_call_policies=[NoStorageRetry()])
        async with store:
            try:
                descriptor = await store.get()
            except FoundryStorageNotFoundError:
                if create:
                    raise
                yield BoardConfigurations(store, False)
                return
            if (descriptor.name != STORE_NAME or descriptor.user_isolation is not False
                    or type(descriptor.item_ttl_seconds) is not int or descriptor.item_ttl_seconds != -1):
                raise BoardError("Native configuration store must report shared-instance isolation and non-expiring items; no binding was used.")
            yield BoardConfigurations(store, True)
