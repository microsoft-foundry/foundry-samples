"""Read-only board definition where the official MCP catalog has no board-mapping action."""

from __future__ import annotations

from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass
import json
import re
from typing import Any
from urllib.parse import quote
from uuid import UUID

import httpx
from microsoft_agents.hosting.core import Connections, TurnContext
from microsoft_agents.hosting.core.authorization import AccessTokenProviderBase
from pydantic import Field, ValidationError, model_validator

from .mcp_client import ADO_REST_SCOPE, ContractError, agent_user_provider, agent_user_token
from .models import Caller, Contract, Item, ShortText
from .settings import Settings


class Column(Contract):
    id: ShortText
    name: ShortText
    state_mappings: dict[str, str] = Field(max_length=128)
    split: bool | None = None

    @model_validator(mode="before")
    @classmethod
    def read_saved_column(cls, value: Any) -> Any:
        return {key: child for key, child in value.items() if key != "limit"} if isinstance(value, dict) else value


class BoardDefinition(Contract):
    id: ShortText
    name: ShortText
    columns: list[Column] = Field(min_length=1, max_length=128)
    fields: dict[str, str] = Field(min_length=3, max_length=3)
    type_states: dict[str, list[str]] = Field(default_factory=dict, max_length=128)

    @model_validator(mode="before")
    @classmethod
    def read_saved_definition(cls, value: Any) -> Any:
        return {key: child for key, child in value.items() if key not in {
            "revision", "rows", "required_fields"}} if isinstance(value, dict) else value


@dataclass(frozen=True)
class DoneReadScope:
    board: BoardDefinition
    outgoing_columns: frozenset[str]
    non_outgoing_columns: frozenset[str] = frozenset()


def parse_board_definition(value: object, name: str) -> BoardDefinition:
    if not isinstance(value, dict) or value.get("name") != name or value.get("isValid") is not True:
        raise ContractError("The exact selected board definition was not returned as valid.")
    try:
        board_id = str(UUID(value["id"]))
        columns = [Column(id=str(UUID(column["id"])), name=column["name"], state_mappings=column["stateMappings"],
                          split=column.get("isSplit")) for column in value["columns"]]
        fields = {key: value["fields"][key]["referenceName"] for key in ("columnField", "doneField", "rowField")}
        result = BoardDefinition(id=board_id, name=name, columns=columns, fields=fields)
    except (ValueError, KeyError, TypeError, ValidationError) as error:
        raise ContractError("Board mapping metadata is incomplete or malformed.") from error
    if (len({column.id for column in columns}) != len(columns)
            or any(not board_field(key, reference) for key, reference in fields.items())
            or any(not state or len(state) > 128 or not kind or len(kind) > 256
                   for column in columns for kind, state in column.state_mappings.items())):
        raise ContractError("Board columns or field references are not verified.")
    return result


def board_field(key: str, value: str) -> bool:
    system = {"columnField": "System.BoardColumn", "doneField": "System.BoardColumnDone", "rowField": "System.BoardLane"}
    suffix = {"columnField": "Column", "doneField": "Column.Done", "rowField": "Lane"}
    return value == system[key] or re.fullmatch(r"WEF_[0-9a-fA-F]{32}_Kanban\." + re.escape(suffix[key]), value) is not None


class SplitColumnPartRequired(ContractError):
    def __init__(self, column: str) -> None:
        super().__init__("This column is split. Specify its Doing or Done part.", stage="column_part")
        self.column = column


def column_updates(board: BoardDefinition, item: Item, name: str, part: str | None) -> dict[str, str | bool]:
    if set(board.fields) != {"columnField", "doneField", "rowField"}:
        raise ContractError("The board field references are incomplete.")
    matches = [column for column in board.columns if column.name.casefold() == name.casefold()]
    if len(matches) != 1:
        raise ContractError("The requested board column is missing or ambiguous.")
    column = matches[0]
    state = column.state_mappings.get(item.item_type)
    if state is None or not column.name or any(not board_field(key, reference) for key, reference in board.fields.items()):
        raise ContractError("The board does not verify this item's column mapping or field references.")
    fields: dict[str, str | bool] = {board.fields["columnField"]: column.name}
    if column.split is True:
        if part not in {"doing", "done"}:
            raise SplitColumnPartRequired(column.name)
        fields[board.fields["doneField"]] = part == "done"
    elif part is not None:
        raise ContractError("A split-column part was requested but this column is not verified as split.")
    if state != item.state:
        fields["System.State"] = state
    return fields


class BoardMetadataAuth(httpx.Auth):
    def __init__(self, provider: AccessTokenProviderBase, caller: Caller, url: str) -> None:
        self.provider, self.caller, self.url = provider, caller, url
        self.token: str | None = None

    async def async_auth_flow(self, request: httpx.Request) -> AsyncIterator[httpx.Request]:
        if request.method != "GET" or str(request.url) != self.url or request.content:
            raise ContractError("Board metadata access is limited to GET on the exact selected board route.")
        if self.token is None:
            self.token = await agent_user_token(self.provider, self.caller, ADO_REST_SCOPE)
        request.headers["Authorization"] = "Bearer " + self.token
        yield request


@dataclass(frozen=True)
class BoardMetadataReader:
    http: httpx.AsyncClient
    url: str
    name: str

    async def _payload(self) -> dict[str, Any]:
        try:
            async with self.http.stream("GET", self.url) as response:
                response.raise_for_status()
                if response.status_code != 200:
                    raise ContractError(f"Board definition read failed (HTTP {response.status_code}); no fallback or retry.")
                data = bytearray()
                async for chunk in response.aiter_bytes():
                    data.extend(chunk)
                    if len(data) > 1_000_000:
                        raise ContractError("Board definition exceeds the bounded payload limit.")
                value = json.loads(data)
                if not isinstance(value, dict):
                    raise ContractError("Board definition must be an object.")
                return value
        except (httpx.HTTPError, TimeoutError, OSError, ValueError) as error:
            raise ContractError("The board definition could not be read; no fallback or retry was used.") from error

    async def __call__(self) -> BoardDefinition:
        return parse_board_definition(await self._payload(), self.name)

    async def read_done_scope(self) -> DoneReadScope:
        value = await self._payload()
        board = parse_board_definition(value, self.name)
        outgoing, non_outgoing = set(), set()
        for column, raw in zip(board.columns, value["columns"], strict=True):
            kind = raw.get("columnType")
            if kind is not None and (not isinstance(kind, str) or kind not in {"incoming", "inProgress", "outgoing"}):
                raise ContractError("The board column type metadata is malformed.")
            if kind == "outgoing":
                outgoing.add(column.id)
            elif kind in {"incoming", "inProgress"}:
                non_outgoing.add(column.id)
        return DoneReadScope(board, frozenset(outgoing), frozenset(non_outgoing))


@asynccontextmanager
async def connect_board_metadata(settings: Settings, board_name: str | None, *, caller: Caller, context: TurnContext,
                                 connection_manager: Connections, connection_config: Mapping[str, str] | None = None):
    if not board_name or len(board_name) > 256 or any(char in board_name for char in "/\\\r\n\x00"):
        raise ContractError("The exact bound board name is required for metadata access.")
    scope = settings.target
    provider = agent_user_provider(settings, caller, context, connection_manager, connection_config)
    url = (f"https://dev.azure.com/{scope.organization}/{quote(scope.project, safe='')}/{quote(scope.team, safe='')}"
           f"/_apis/work/boards/{quote(board_name, safe='')}?api-version=7.1")
    auth = BoardMetadataAuth(provider, caller, url)
    try:
        async with httpx.AsyncClient(auth=auth, follow_redirects=False, timeout=30) as http:
            yield BoardMetadataReader(http, url, board_name)
    finally:
        auth.token = None
