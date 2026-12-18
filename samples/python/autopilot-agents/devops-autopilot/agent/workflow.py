from __future__ import annotations

import asyncio
import html
import logging
import json
import re
from collections.abc import Awaitable, Mapping
from contextlib import AbstractAsyncContextManager, AsyncExitStack
from dataclasses import dataclass
from datetime import datetime, timezone
from html.parser import HTMLParser
from typing import Callable, get_args
from urllib.parse import urlsplit

import httpx
from mcp import McpError
from pydantic import ValidationError

from .admission import (
    ActionAdmissionError, AdmissionError, ColumnPartError, IdentityAdmissionError, MissingItemIdError, PriorityParameterError,
    ReadAdmissionError, validate_source
)
from .board import BoardLink, parse_board_link
from .board_metadata import (
    BoardDefinition, BoardMetadataReader, DoneReadScope, SplitColumnPartRequired, board_field, column_updates
)
from .idempotency import IdempotencyError, IdempotencyStore, Operation, OperationStatus
from .lifecycle import LifecycleClient, parse_deleted
from .mcp_client import (
    ASSIGNED_TO, ASSIGNEE_READ_LIMIT, UNREADABLE_ITEMS, AdoClient, Candidates, Conflict, ContractError, HistoryEntry,
    Comment, DiscussionReadError, ItemReadError,
    ScopedItemNotFound, ScopedReadIncomplete, UnknownEffect, activity_date, assignment_matches,
    canonical_item_link, canonical_iteration, failure_metadata, in_backlog_iteration
)
from .models import (
    AddComment, Answer, Caller, ChangeAssignee, ChangeColumn, ChangeFields, ChangeRequest, ClearAssignee,
    ConnectionRequest, CreateRequest, Intent, Item, LifecycleRequest, ReadAssignee, ReadComments, ReadHistory,
    ReadInfo, ReadItems, ReadRequest, ReadTitle, MutationResult, Reply, SpeechAct
)
from .reasoning import Reasoner, ReasoningError, reasoning_category, reasoning_failure, reasoning_reason
from .settings import Settings

logger = logging.getLogger(__name__)


def request_board_note(target_url: str | None) -> str:
    return ("\n\n[Open the board](" + target_url + ")" if target_url is not None else
            "\n\nI couldn't tell which board this used. Check your boards before trying again.")


def replay(operation: Operation) -> Reply:
    if operation.reply is not None:
        return operation.reply.model_copy(deep=True)
    return Reply(text="I can't confirm the result of this request yet. Don't repeat it; check Azure DevOps first."
                      + request_board_note(operation.target_url))


class ItemTypeMismatch(AdmissionError):
    def __init__(self, item: Item, expected: str) -> None:
        super().__init__(f"I found that item #{item.id} is a {plain(item.item_type)}, not a {plain(expected)}. I didn't change it.")


FIELD_LABELS = {
    "System.Title": "Title",
    "System.Description": "Description",
    "System.State": "State",
    "Microsoft.VSTS.Common.Priority": "Priority",
    "Microsoft.VSTS.Common.AcceptanceCriteria": "Acceptance criteria",
    ASSIGNED_TO: "Assignee",
}
GENERAL_CLARIFICATION = (
    "I couldn't identify one complete request, so I didn't change anything. "
    "For a new item, include its title and any other values to use. "
    "For an existing-item change, include its exact ID and desired value."
)
CONNECT_EXAMPLE = (
    "For example: `Connect to this board <paste your board URL here>`.\n"
    "Replace `<paste your board URL here>` with the address copied from your team's board page in Azure DevOps."
)


@dataclass
class TurnProgress:
    phase: str = "operation_ownership"
    sent: bool | None = None


@dataclass
class Outcome:
    reply: Reply
    status: OperationStatus = "done"
    persisted: bool = False
    append_board_note: bool = True


class DevOpsWorkflow:
    def __init__(self, settings: Settings, idempotency: IdempotencyStore, *,
                 reasoner_factory: Callable[[], Awaitable[Reasoner]],
                 progress: TurnProgress,
                 ado_context: Callable[[], AbstractAsyncContextManager[AdoClient]] | None = None,
                 ado_read_context: Callable[[], AbstractAsyncContextManager[AdoClient]] | None = None,
                 lifecycle_context: Callable[[], AbstractAsyncContextManager[LifecycleClient]] | None = None,
                 lifecycle_read_context: Callable[[], AbstractAsyncContextManager[LifecycleClient]] | None = None,
                 board_context: Callable[[], AbstractAsyncContextManager[Callable[[], Awaitable[BoardDefinition]]]] | None = None,
                 target_url: str | None = None,
                 change_connection: Callable[[ConnectionRequest], Awaitable[Outcome]] | None = None,
                 board_connected: bool = True) -> None:
        self.settings, self.idempotency, self.progress = settings, idempotency, progress
        self._ado: AdoClient | None = None
        self._reasoner: Reasoner | None = None
        self._ado_context = ado_context
        self._ado_read_context = ado_read_context
        self._lifecycle_context = lifecycle_context
        self._lifecycle_read_context = lifecycle_read_context
        self._board_context = board_context
        self._reasoner_factory = reasoner_factory
        self._change_connection, self.board_connected = change_connection, board_connected
        self.target_url = target_url
        self.uncached_read = False

    @property
    def ado(self) -> AdoClient:
        if self._ado is None:
            raise ContractError("The scoped ADO connection was not established.")
        return self._ado

    @property
    def reasoner(self) -> Reasoner:
        if self._reasoner is None:
            raise ReasoningError("Natural-language interpretation requires the configured model.", category="runtime_configuration")
        return self._reasoner

    def creation_type(self, requested: str | None) -> str:
        try:
            return self.settings.target.creation_type(requested)
        except ValueError as error:
            raise AdmissionError(str(error)) from error

    async def handle(self, caller: Caller, message: str, *, token: str | None = None,
                     uncached_read: bool = False) -> Reply:
        self.progress.sent = False
        self.uncached_read = uncached_read
        self.settings.authorize(caller)
        if token is None and not uncached_read:
            raise IdempotencyError("A request owner is required.")
        if not message.strip() or len(message) > 12000:
            reply = Reply(text="I couldn't process that message. Send no more than 12,000 characters."
                          if len(message) > 12000 else "I need a message describing what you'd like me to do.")
            if token is not None:
                await self.idempotency.complete(caller, token, reply, status="failed")
            return reply
        self.progress.phase = "intent"
        proposal = None
        async with AsyncExitStack() as resources:
            try:
                self._reasoner = await self._reasoner_factory()
                self.progress.phase = "intent"
                proposal = await self.reasoner.interpret(message)
                self.progress.phase = "intent_validation"
                if self.uncached_read and not isinstance(proposal, (Answer, ReadRequest)):
                    raise ReadAdmissionError("I can't make changes right now. You can still ask me to read the board.")
                try:
                    fields = validate_source(message, proposal, query_only=self.uncached_read)
                except MissingItemIdError:
                    request = proposal.request if isinstance(proposal, ChangeRequest) else None
                    text = ("For assignment changes, include one exact item ID and a complete email address. "
                            "Display names, 'me' and directory lookup aren't supported. "
                            "To clear an assignment, explicitly request unassign with the item ID."
                            if isinstance(request, (ChangeAssignee, ClearAssignee)) else
                            "Which work item should I update? Include its exact ID (for example, #123). No change was applied."
                            if isinstance(request, (ChangeFields, ChangeColumn)) and proposal.speech_act == "action_request"
                            else GENERAL_CLARIFICATION)
                    proposal = Answer(kind="answer", purpose="clarify", text=text)
                    fields = {}
                except PriorityParameterError as error:
                    raise ReasoningError("The requested priority could not be verified.", category="intent_priority_parameter") from error
                except ColumnPartError:
                    raise
                except AdmissionError as error:
                    if self.uncached_read or isinstance(error, (IdentityAdmissionError, ActionAdmissionError)):
                        raise
                    raise ReasoningError("The model's selected values could not be verified.", category="intent_grounding") from error
                if (self.target_url is not None and token is not None
                        and (not isinstance(proposal, ConnectionRequest) or proposal.request.action == "disconnect")):
                    await self.idempotency.attribute(caller, token, self.target_url)
                self.progress.phase = f"operation_{proposal.kind}"
                outcome = await self._process(caller, proposal, fields, token, resources)
            except asyncio.CancelledError:
                raise
            except (AdmissionError, ContractError, ReasoningError, ValidationError, IdempotencyError) as error:
                if (isinstance(error, ColumnPartError) and isinstance(proposal, ChangeRequest)
                        and isinstance(proposal.request, ChangeColumn) and self.settings.board_definition is not None):
                    columns = [column for column in self.settings.board_definition.columns
                               if column.name.casefold() == proposal.request.column.casefold()]
                    if len(columns) == 1 and columns[0].split is True:
                        error = SplitColumnPartRequired(columns[0].name)
                details = failure_metadata(error)
                speech = getattr(proposal, "speech_act", None)
                speech = speech if type(speech) is str and speech in get_args(SpeechAct) else None
                reason_code = "SPLIT_COLUMN_PART" if isinstance(error, SplitColumnPartRequired) else "REQUEST_BLOCKED"
                logger.warning("DevOps request blocked stage=%s error_type=%s http_status=%s error_code=%s request_id=%s body_unavailable=%s speech_act=%s action_request=%s reasoning_category=%s reasoning_failure=%s reason_code=%s",
                               self.progress.phase, details["error_type"], details["http_status"], details["error_code"],
                               details["request_id"], details["body_unavailable"],
                               speech, speech == "action_request" if speech is not None else None,
                               reasoning_category(error), reasoning_failure(error), reason_code)
                outcome = Outcome(Reply(text=str(error) if isinstance(error, ReadAdmissionError) else
                                        request_error(error, proposal, self.progress.sent),
                                        effect="unknown" if self.progress.sent else "none"),
                                  status="uncertain" if self.progress.sent else "failed")
            finally:
                self._ado = None
                self._reasoner = None
            await self._finish(caller, token, outcome)
        return outcome.reply

    async def _finish(self, caller: Caller, token: str | None, outcome: Outcome) -> bool:
        if outcome.persisted:
            return True
        outcome.persisted = True
        if self.uncached_read:
            outcome.reply.text += "\nI may not remember this reply."
        else:
            if token is None:
                raise IdempotencyError("No request owner was established.")
            if outcome.status == "uncertain" and outcome.append_board_note:
                outcome.reply.text += request_board_note(self.target_url)
            try:
                await self.idempotency.complete(caller, token, outcome.reply, status=outcome.status)
            except IdempotencyError:
                if outcome.reply.effect == "none":
                    raise
                warning = "I couldn't remember the result. Don't repeat the request; check Azure DevOps first."
                if outcome.reply.effect == "confirmed":
                    outcome.reply.text = warning + "\n\n" + outcome.reply.text
                elif outcome.reply.text_format == "xml":
                    outcome.reply.text = outcome.reply.text[:-4] + " I couldn't remember the result.</p>"
                else:
                    outcome.reply.text += ("\n\n" if outcome.append_board_note else " ") + warning
                return False
        return True

    async def _unknown_outcome(self, caller: Caller, token: str, reply: Reply,
                               verify: Callable[[], Awaitable[str]], *, guidance: str | None = None) -> Outcome:
        intro = reply.text
        if guidance is not None:
            reply.text = f"<p>{intro}</p><br/><p>{guidance}</p>"
        outcome = Outcome(reply, status="uncertain", append_board_note=guidance is None)
        if not await self._finish(caller, token, outcome):
            return outcome
        try:
            observation = await verify()
        except* (ContractError, httpx.HTTPError, McpError, TimeoutError, OSError, ValueError, PermissionError) as error:
            logger.warning("Current-state verification unavailable error_type=%s", type(error).__name__)
            observation = ("I couldn't check the current assignee." if guidance is not None else
                           "I couldn't check the item. The change may or may not have happened; check Azure DevOps before trying again.")
        note = request_board_note(self.target_url) if guidance is None else ""
        text = (f"<p>{intro} {html.escape(observation)}</p><br/><p>{guidance}</p>" if guidance is not None else
                reply.text[:-len(note)].rstrip("\n") + "\n\n" + observation + note)
        try:
            observed = reply.model_copy(update={"text": text})
            reply = await self.idempotency.observe_uncertain(caller, token, reply, observed)
        except IdempotencyError as error:
            logger.error("Current-state observation could not be recorded error_type=%s", type(error).__name__)
            warning = ("I couldn't remember this check."
                       + (" I still can't confirm whether the request succeeded." if guidance is None else ""))
            reply = reply.model_copy(update={"text": text[:-len(note)] + "\n" + warning + note
                if guidance is None else text[:-4] + " " + html.escape(warning) + "</p>"})
        return Outcome(reply, persisted=True)

    def _validate_current(self, value: Item, original: Item | None = None) -> None:
        scope = self.settings.target
        if (value.item_type not in scope.allowed_types or value.area != scope.area
                or value.url != canonical_item_link(scope, value.id)
                or not canonical_iteration(scope.project, value.iteration)):
            raise ContractError("Current-state read does not match the original authorized scope.")
        if original is not None and (value.id != original.id or value.item_type != original.item_type
                or value.area != original.area or value.iteration != original.iteration or value.revision < original.revision):
            raise ContractError("Current-state read does not match the original target/type/placement/revision.")

    async def _verify_fields_now(self, target: Item, fields: dict[str, str | int], board: BoardDefinition | None) -> str:
        if self._ado_read_context is None:
            return ("I couldn't check the current assignee." if fields.get(ASSIGNED_TO) else
                    "I couldn't check the item. Check Azure DevOps before trying again.")
        async with self._ado_read_context() as ado:
            current = await ado.get_item(target.id, expected_type=target.item_type, board=board, assignment=ASSIGNED_TO in fields)
        self._validate_current(current, target)
        if (any(name not in current.field_names for name in fields if name != ASSIGNED_TO)
                or ASSIGNED_TO in fields and not current.assignment_known):
            raise ContractError("Current-state read lacks a verified requested-field projection.")
        mismatch = verify_fields(fields, current)
        if fields.get(ASSIGNED_TO):
            return ("The current assignee doesn't match your request." if mismatch else
                    "The current assignee matches your request.")
        return ("I checked the item. Its values " + ("don't all match" if mismatch else "match")
                + " the request, but I still can't tell whether this request changed them. Check Azure DevOps before trying again.")

    async def _verify_lifecycle_now(self, target: Item, metadata: dict) -> str:
        observed, incomplete = [], False
        if self._ado_read_context is not None:
            try:
                async with self._ado_read_context() as ado:
                    live = await ado.get_item(target.id, expected_type=target.item_type)
                self._validate_current(live, target)
                observed.append("item on the board")
            except* (ContractError, httpx.HTTPError, McpError, TimeoutError, OSError, ValueError, PermissionError) as error:
                logger.warning("Current live-item check unavailable error_type=%s", type(error).__name__)
                incomplete = True
        else:
            incomplete = True
        if self._lifecycle_read_context is not None:
            try:
                async with self._lifecycle_read_context() as client:
                    deleted = await client.deleted(target.id, metadata)
                self._validate_current(deleted, target)
                observed.append("item in the Recycle Bin")
            except* (ContractError, httpx.HTTPError, McpError, TimeoutError, OSError, ValueError, PermissionError) as error:
                logger.warning("Current recycle-bin check unavailable error_type=%s", type(error).__name__)
                incomplete = True
        else:
            incomplete = True
        if len(observed) == 2:
            return "I found the item both on the board and in the Recycle Bin. I still can't tell whether the request succeeded; check Azure DevOps before trying again."
        if observed:
            return ("I found the " + observed[0] + ". "
                    + ("I couldn't complete the other check; that doesn't show it's absent. " if incomplete else "")
                    + "I still can't tell whether this request changed it. Check Azure DevOps before trying again.")
        return "I couldn't find the item on the board or confirm it in the Recycle Bin. The change may or may not have happened; check Azure DevOps before trying again."

    async def _connect(self, resources: AsyncExitStack) -> None:
        if self._ado is None:
            connection = self._ado_read_context if self.uncached_read else self._ado_context
            if connection is None:
                raise ContractError("The scoped ADO dependency is unavailable.")
            self._ado = await resources.enter_async_context(connection())
        self._ado.on_dispatch = self._mark_dispatch

    def _mark_dispatch(self) -> None:
        self.progress.sent = True

    async def _process(self, caller: Caller, proposal: Intent, fields: dict[str, str | int],
                       token: str | None, resources: AsyncExitStack) -> Outcome:
        if isinstance(proposal, ConnectionRequest):
            if self._change_connection is None:
                raise ContractError("The board connection service is unavailable.")
            return await self._change_connection(proposal)
        request = proposal.request if isinstance(proposal, (ReadRequest, ChangeRequest)) else proposal
        if not self.board_connected and not isinstance(proposal, Answer) and not (
                isinstance(request, ReadInfo) and request.topic in {"setup", "disconnect"}):
            return Outcome(Reply(text="I don't have a board connected yet. Connect a board so I can help with its items.\n"
                + CONNECT_EXAMPLE))
        if isinstance(proposal, Answer):
            text = html.escape(proposal.text, quote=False)
            return Outcome(Reply(text=text))
        if isinstance(request, ReadInfo) and request.topic == "capabilities":
            text = "I can show items, find titles, read history/comments, and check backlog assignments on this board."
            text += (" I can't make new changes right now." if self.uncached_read else
                     " I can create or update one item, assign/unassign it, add a comment, move its card, "
                     "move it to the Recycle Bin or restore it, with the app's Azure DevOps permissions.")
            if not self.uncached_read:
                text += " You can also ask to disconnect this board."
            return Outcome(Reply(text=text))
        if isinstance(request, ReadAssignee):
            login = request.assignee
            try:
                if self._ado_read_context is not None:
                    async with self._ado_read_context() as ado:
                        scan = await ado.list_assigned(login)
                else:
                    raise ContractError("The query scoped ADO dependency is unavailable.")
            except* (ContractError, httpx.HTTPError, McpError, TimeoutError, OSError) as error:
                logger.warning("Assignee lookup dependency incomplete error_type=%s", type(error).__name__)
                scan = Candidates((), False, "The query ADO connection could not complete its checks.")
            if any(not item.assignment_known or not assignment_matches(item.assignee, login) for item in scan.items):
                raise ContractError("Assignee lookup returned an unverified identity projection.")
            return Outcome(Reply(text=format_assignee_matches(scan, self.settings.board_name)))
        if isinstance(request, ReadInfo) and request.topic == "permissions":
            return Outcome(Reply(text="Ask your board admin to check access."))
        if isinstance(request, ReadTitle):
            query = request.title
            if not query.strip() or len(query) > 256:
                raise AdmissionError("Supply a nonempty literal title or title fragment of at most 256 characters.")
            await self._connect(resources)
            board = self.settings.board_definition
            scan = await self.ado.list_candidates(**({"board": board} if board is not None else {}))
            if not scan.complete and scan.reason != UNREADABLE_ITEMS:
                return Outcome(Reply(text="I couldn't finish searching the connected backlog. Results are incomplete; "
                                     "I can't confirm whether that title is present." + unreadable_note(scan)))
            folded = query.casefold()
            matches = sorted((item for item in scan.items if folded in item.title.casefold()),
                             key=lambda item: (item.title.casefold() != folded, item.id))
            exact = sum(item.title.casefold() == folded for item in matches)
            if not scan.complete:
                text = ("I couldn't finish searching the connected backlog. "
                        "I can't confirm whether every matching title is shown." + unreadable_note(scan))
                if matches:
                    text += "\n\n" + "\n".join("- " + item_summary(item) for item in matches[:20])
                if len(text.encode("utf-8")) > 24000:
                    raise ContractError("The title matches exceed one reply's size limit; supply a narrower title fragment.")
                return Outcome(Reply(text=text))
            text = (f"I found {len(matches)} title {'match' if len(matches) == 1 else 'matches'} ({exact} exact) in the connected backlog; "
                    f"showing {min(20, len(matches))}.\n")
            text += ("\n" + format_item(matches[0], board=board) if len(matches) == 1 and exact == 1 else
                     "\n".join("- " + item_summary(item) for item in matches[:20]))
            if not matches:
                text = "I found no matching titles in the connected backlog."
            elif len(matches) == 1:
                if exact == 0:
                    text += f"\n\nUse Show #{matches[0].id} to read this item's details."
                text += ("\n\n" if exact else " ") + f"To update this item, include #{matches[0].id} and the change you want."
            else:
                text += "\n\nTo update an item, include its #number and the change you want."
            text += " Done and deleted items aren't searched."
            if len(text.encode("utf-8")) > 24000:
                raise ContractError("The title matches exceed one reply's size limit; supply a narrower title fragment.")
            return Outcome(Reply(text=text))
        if isinstance(request, ReadInfo):
            if request.topic == "disconnect":
                text = ("To disconnect a board, for example: `Disconnect my board`. "
                        "This removes only the saved connection, not the board or its items.")
                if not self.board_connected:
                    text = "I don't have a board connected, so I have nothing to disconnect.\n" + text
                return Outcome(Reply(text=text))
            if request.topic == "setup":
                return Outcome(Reply(text=("I don't have a board connected.\n" if not self.board_connected else "")
                    + CONNECT_EXAMPLE + "\nYou can also ask to switch boards with the new board URL."))
            board = self.settings.board_definition
            name = self.settings.board_name
            if name is None:
                raise ContractError("The loaded binding did not supply its board identity.")
            scope = self.settings.target
            link = BoardLink(scope.organization, scope.project, scope.team, name).url
            if request.topic == "columns":
                if self._board_context is None or board is None:
                    raise ContractError("The connected board's verified column metadata is unavailable.")
                reader = await resources.enter_async_context(self._board_context())
                current = await reader()
                if current.id != board.id or current.name != name:
                    raise ContractError("The board identity changed during the column read.")
                lines = []
                for column in current.columns:
                    mappings = "; ".join(plain(kind) + ": " + plain(column.state_mappings[kind])
                                         for kind in scope.allowed_types if kind in column.state_mappings)
                    labels = [column.name + " — Doing", column.name + " — Done"] if column.split is True else [column.name]
                    lines.extend("- **" + plain(label) + "**" + (": " + mappings if mappings else "") for label in labels)
                text = f"I found these columns on [{plain(name)}]({link}):\n" + "\n".join(lines)
                if len(text.encode("utf-8")) > 24000:
                    raise ContractError("The board column metadata exceeds one bounded reply.")
                return Outcome(Reply(text=text))
            text = f"I'm connected to [{plain(name)}]({link})."
            text += "\nDefault type: " + plain(self.settings.target.item_type or "not defined; specify a type") + "."
            prefix = text + "\nIncluded types: "
            types = [plain(kind) for kind in scope.allowed_types]
            suffix = "."
            while types and len((prefix + ", ".join(types) + suffix).encode("utf-8")) > 24000:
                types.pop()
                suffix = ".\nI haven't shown every included type."
            text = prefix + ", ".join(types) + suffix
            return Outcome(Reply(text=text))
        if isinstance(request, ReadItems):
            await self._connect(resources)
            if request.target_id is not None:
                board = self.settings.board_definition
                try:
                    item = await self.ado.get_scoped(request.target_id, **({"board": board} if board is not None else {}))
                except ScopedItemNotFound:
                    if board is None or not self.settings.board_name or self._board_context is None:
                        raise
                    try:
                        reader = await resources.enter_async_context(self._board_context())
                        if not isinstance(reader, BoardMetadataReader):
                            raise ContractError("The completed-item metadata reader is unavailable.")
                        item, live = await self.ado.get_done_scoped(request.target_id, board, reader.read_done_scope)
                    except ScopedItemNotFound:
                        raise
                    except ContractError as error:
                        raise ScopedReadIncomplete("The completed-item fallback could not be verified.") from error
                    require_item_type(item, request.expected_type)
                    return Outcome(Reply(text=format_item(item, board=live)))
                except ItemReadError:
                    return Outcome(Reply(text="I couldn't read "
                        + f"[#{request.target_id}]({canonical_item_link(self.settings.target, request.target_id)}). "
                        "Open it in Azure DevOps to view its details."), status="failed")
                require_item_type(item, request.expected_type)
                return Outcome(Reply(text=format_item(item, board=board)))
            scan = await self.ado.list_candidates()
            if not scan.complete and scan.reason != UNREADABLE_ITEMS:
                return Outcome(Reply(text="I couldn't finish reading the connected backlog. Results are incomplete; check the board in Azure DevOps."
                                     + unreadable_note(scan)))
            lines = []
            for item in scan.items[:20]:
                line = "- " + format_item(item, detail=False).replace("\r", r"\r").replace("\n", r"\n")
                if len("\n".join(lines + [line]).encode("utf-8")) > 20000:
                    break
                lines.append(line)
            text = "\n".join(lines)
            return Outcome(Reply(text=f"I {'found' if scan.complete else 'could read'} {len(scan.items)} active {'item' if len(scan.items) == 1 else 'items'} and am showing {len(lines)}:"
                                 + ("\n" + text if text else "")
                                 + unreadable_note(scan) + "\n\nDone and deleted items aren't included."))
        if isinstance(request, (ReadHistory, ReadComments)):
            await self._connect(resources)
            if isinstance(request, ReadHistory):
                target, entries, complete = await self.ado.history(request.target_id,
                    names=frozenset({"System.State"}) if request.field == "state" or request.state_filter is not None else None)
                require_item_type(target, request.expected_type)
                return Outcome(Reply(text=format_history(target, entries, complete, request)))
            try:
                target, entries, complete = await self.ado.comments(request.target_id)
            except DiscussionReadError as error:
                require_item_type(error.target, request.expected_type)
                logger.warning("Discussion read unavailable error_type=%s", type(error.__cause__).__name__)
                return Outcome(Reply(text=discussion_unavailable(error.target,
                    access=failure_metadata(error)["http_status"] in {401, 403})), status="failed")
            require_item_type(target, request.expected_type)
            text = f"I found {len(entries)} {'comment' if len(entries) == 1 else 'comments'} on {item_summary(target)} and am showing {min(20, len(entries))}:"
            text += "\n" + "\n".join(f"- {plain(entry.actor or 'unknown actor')} ({history_time(entry.date)}): "
                                      + comment_excerpt(entry) for entry in entries[:20])
            if not entries:
                text = f"I found no comments on {item_summary(target)}."
            if not complete:
                text += "\nResults are incomplete; later comments may not be included."
            if len(entries) > 20 or not complete:
                text += f"\n\nView the full discussion on {item_summary(target, include_title=False)}."
            if len(text.encode("utf-8")) > 24000:
                logger.warning("Discussion reply exceeds size limit")
                return Outcome(Reply(text=discussion_unavailable(target)), status="failed")
            return Outcome(Reply(text=text))
        if isinstance(request, AddComment):
            return await self._add_comment(request, token, resources)
        if isinstance(request, ChangeColumn):
            return await self._move_column(caller, request, token, resources)
        if isinstance(request, (ChangeFields, ChangeAssignee, ClearAssignee)):
            return await self._update(caller, request, fields, token, resources)
        if isinstance(proposal, CreateRequest):
            return await self._create(caller, proposal, fields, token, resources)
        if isinstance(proposal, LifecycleRequest):
            return await self._lifecycle(caller, proposal, token, resources)
        raise AdmissionError("Unsupported action.")

    async def _add_comment(self, proposal: AddComment, token: str | None,
                           resources: AsyncExitStack) -> Outcome:
        if token is None:
            raise IdempotencyError("Request ownership is required before adding a comment.")
        await self._connect(resources)
        source = await self.ado.activity_target(proposal.target_id)
        require_item_type(source, proposal.expected_type)
        try:
            result = await self.ado.add_comment(source, proposal.text)
        except Conflict:
            self.progress.sent = False
            return Outcome(Reply(text="I couldn't apply this request because an item changed. "
                                 f"Check the latest item before trying again.\n\n{item_summary(source)}"), status="failed")
        except UnknownEffect:
            reply = Reply(text="I couldn't confirm whether the comment was added. "
                               "Don't repeat this request; check the item's discussion in Azure DevOps first."
                               f"\n\n{item_summary(source)}\n", effect="unknown")
            return Outcome(reply, status="uncertain")
        reply = Reply(text=f"Added comment to {item_summary(source)}", effect="confirmed")
        try:
            _, entries, _ = await self.ado.comments(source.id)
            verified = any(not entry.cropped and entry.id == result.id and entry.version >= result.version and entry.text == result.text
                           for entry in entries)
            if not verified:
                raise ContractError("The bounded readback did not contain the acknowledged comment.")
        except ContractError as error:
            logger.warning("Comment readback unavailable details=%s", failure_metadata(error))
            reply.text = ("I sent the comment, "
                          "but I couldn't confirm it appears on the item. Don't repeat it; check Azure DevOps first."
                          f"\n\n{item_summary(source)}")
        return Outcome(reply, status="confirmed")

    async def _lifecycle(self, caller: Caller, proposal: LifecycleRequest, token: str | None,
                         resources: AsyncExitStack) -> Outcome:
        self.settings.authorize(caller)
        if token is None or proposal.target_id is None or proposal.target_id > 2147483647:
            raise AdmissionError("Delete/restore needs one exact positive int32 item ID and request ownership.")
        await self._connect(resources)
        if self._lifecycle_context is None:
            raise ContractError("The agent user lifecycle adapter is unavailable.")
        client = await resources.enter_async_context(self._lifecycle_context())
        client.on_dispatch = self._mark_dispatch
        if proposal.action == "delete":
            target = await self.ado.get_scoped(proposal.target_id)
            if target.area != self.settings.target.area or not in_backlog_iteration(self.settings.target, target.iteration):
                raise ContractError("The item is outside the bound team's lifecycle placement.")
            metadata = await self.ado.type_metadata(target.item_type)
        else:
            await self.ado.backlog_metadata()
            value = await client.request("GET", proposal.target_id)
            resource = value.get("resource", {}) if isinstance(value, dict) else {}
            kind = resource.get("fields", {}).get("System.WorkItemType") if isinstance(resource, dict) and isinstance(resource.get("fields"), dict) else None
            if kind not in self.settings.target.allowed_types:
                raise ContractError("The deleted item's type is outside the configured backlog.")
            metadata = await self.ado.type_metadata(kind)
            target = parse_deleted(value, self.settings.target, proposal.target_id, metadata)
        if proposal.expected_type is not None and proposal.expected_type.casefold() != target.item_type.casefold():
            raise AdmissionError("The requested type differs from the actual lifecycle target type.")
        try:
            if proposal.action == "delete":
                await self.ado.check_activity_targets(target)
            result = await client.mutate(proposal.action, target, metadata)
            if proposal.action == "restore":
                try:
                    verified = await self.ado.get_item(target.id, expected_type=target.item_type)
                except ContractError as error:
                    raise UnknownEffect("Restore was acknowledged but scoped readback failed.") from error
                if (verified.id != target.id or verified.revision < result.revision or verified.item_type != target.item_type
                        or verified.area != target.area or verified.iteration != target.iteration
                        or not in_backlog_iteration(self.settings.target, verified.iteration)):
                    raise UnknownEffect("Restore readback did not match the bound item.")
        except Conflict:
            reason = (f"Azure DevOps rejected the {proposal.action} request." if self.progress.sent else
                      f"I didn't send the {proposal.action} request because the item changed before the final check.")
            self.progress.sent = False
            return Outcome(Reply(text=reason + " "
                                 "Check the item and Recycle Bin before sending a new request."
                                 f"\n\n{item_summary(target)}"), status="failed")
        except UnknownEffect:
            reply = Reply(text=f"I couldn't confirm whether the item was {'deleted' if proposal.action == 'delete' else 'restored'}. "
                               "Don't repeat this request; check the board and Recycle Bin in Azure DevOps."
                               f"\n\n{item_summary(target)}\n", effect="unknown")
            return await self._unknown_outcome(caller, token, reply, lambda: self._verify_lifecycle_now(target, metadata))
        except ContractError as error:
            if failure_metadata(error)["http_status"] in {401, 403, 404}:
                self.progress.sent = False
            raise
        text = (f'Moved to the Recycle Bin — {item_summary(target)}\n\nTo bring it back, say "Restore #{target.id}".' if proposal.action == "delete" else
                f"Restored {item_summary(target)}")
        reply = Reply(text=text, effect="confirmed")
        return Outcome(reply, status="confirmed")

    async def _update(self, caller: Caller, proposal: ChangeFields | ChangeAssignee | ClearAssignee, fields: dict[str, str | int],
                      token: str | None, resources: AsyncExitStack) -> Outcome:
        if token is None:
            raise IdempotencyError("Request ownership is required before an update.")
        await self._connect(resources)
        target = await self.ado.get_scoped(proposal.target_id)
        if isinstance(proposal, ChangeFields) and proposal.expected_type is not None and proposal.expected_type.casefold() != target.item_type.casefold():
            raise AdmissionError("The requested type differs from the actual target type.")
        if isinstance(proposal, (ChangeAssignee, ClearAssignee)):
            require_item_type(target, proposal.expected_type)
        if ASSIGNED_TO in fields:
            projected = await self.ado.get_item(target.id, expected_type=target.item_type, assignment=True)
            require_same_target(target, projected)
            target = projected
        if not verify_fields(fields, target):
            await self.ado.validate(fields, target)
            text = unchanged_update(target, fields)
            return Outcome(Reply(text=text))
        return await self._execute(caller, token, fields, target)

    async def _move_column(self, caller: Caller, proposal: ChangeColumn, token: str | None,
                            resources: AsyncExitStack) -> Outcome:
        if token is None or self._board_context is None or not self.settings.board_name:
            raise AdmissionError("The bound board's column-move contract is unavailable.")
        await self._connect(resources)
        completed_read = None
        try:
            target = await self.ado.get_scoped(proposal.target_id)
        except ScopedItemNotFound:
            if self.settings.board_definition is None:
                raise
            try:
                reader = await resources.enter_async_context(self._board_context())
                if not isinstance(reader, BoardMetadataReader):
                    raise ContractError("The completed-item metadata reader is unavailable.")
                target, board = await self.ado.get_done_scoped(
                    proposal.target_id, self.settings.board_definition, reader.read_done_scope)
            except ScopedItemNotFound:
                raise
            except ContractError as error:
                raise ScopedReadIncomplete("The completed-item fallback could not be verified.") from error
            completed_read = reader.read_done_scope
        else:
            read_board = await resources.enter_async_context(self._board_context())
            board = await read_board()
            projected = await self.ado.get_item(target.id, expected_type=target.item_type, board=board)
            require_same_target(target, projected)
            target = projected
        if proposal.expected_type is not None and proposal.expected_type.casefold() != target.item_type.casefold():
            raise AdmissionError("The requested type differs from the actual target type.")
        if (board.name != self.settings.board_name
                or self.settings.board_definition is not None and board.id != self.settings.board_definition.id):
            raise ContractError("The board identity changed; no card move was attempted.")
        fields = column_updates(board, target, proposal.column, proposal.part)
        if not verify_fields(fields, target):
            return Outcome(Reply(text="Already in the requested column"
                                 + (f" ({plain(proposal.part)})" if proposal.part else "") + ": "
                                 + item_summary(target)))
        return await self._execute(caller, token, fields, target, board=board, completed_read=completed_read)

    async def _create(self, caller: Caller, proposal: CreateRequest, fields: dict[str, str | int], token: str | None,
                      resources: AsyncExitStack) -> Outcome:
        selected = self.creation_type(proposal.work_item_type)
        if token is None:
            raise IdempotencyError("Request ownership is required before creation.")
        await self._connect(resources)
        await self.ado.backlog_metadata()
        return await self._execute(caller, token, fields, item_type=selected)

    async def _execute(self, caller: Caller, token: str, fields: dict[str, str | int],
                       item: Item | None = None, *, item_type: str | None = None,
                       board: BoardDefinition | None = None,
                       completed_read: Callable[[], Awaitable[DoneReadScope]] | None = None) -> Outcome:
        try:
            if item is None:
                result = await self.ado.create(
                    fields, **({"item_type": item_type} if item_type is not None and item_type != self.settings.target.item_type else {}))
            elif completed_read is not None:
                if board is None:
                    raise ContractError("The completed-card return lacks its verified board.")
                result = await self.ado.return_done_card(item, fields, board=board, read_board=completed_read)
            else:
                result = await self.ado.update(item, fields, **({"board": board} if board is not None else {}))
        except Conflict:
            self.progress.sent = False
            current = await self.ado.get_scoped(item.id) if item is not None and completed_read is None else None
            text = ("I didn't apply this update because the item changed after I read it. "
                    "Nothing was overwritten. Check the latest item before trying again."
                    f"\n\n{item_summary(current or item)}")
            if current is not None:
                text += f"\n\nCurrent state: {plain(current.state)}."
            return Outcome(Reply(text=text), status="failed")
        except UnknownEffect:
            assignee = fields.get(ASSIGNED_TO)
            link = f"[Azure DevOps]({self.target_url})" if self.target_url is not None else "Azure DevOps"
            assignment_guidance = (
                "That user may not be assignable or may not have access to the Azure DevOps project, "
                "or another service issue may have occurred. "
                + "Check " + (f'<a href="{html.escape(parse_board_link(self.target_url).url, quote=True)}">Azure DevOps</a>'
                    if self.target_url is not None else "Azure DevOps")
                + " before repeating the request.") if assignee else None
            if item is None:
                if assignment_guidance is not None:
                    return Outcome(Reply(text="<p>I couldn't confirm whether the item was created and assigned to "
                        + html.escape(str(assignee)) + f".</p><br/><p>{assignment_guidance}</p>",
                        effect="unknown", text_format="xml"),
                        status="uncertain", append_board_note=False)
                guidance = ("If it isn't there, check the title, item type, priority"
                            + (", and assignee." if ASSIGNED_TO in fields else "."))
                return Outcome(Reply(text="I couldn't confirm whether the item was created. "
                                     + f"Check {link} before repeating the request. " + guidance, effect="unknown"),
                               status="uncertain", append_board_note=False)
            if assignment_guidance is not None:
                reference = (f'<a href="{html.escape(canonical_item_link(self.settings.target, item.id), quote=True)}">'
                             + html.escape(f"{item.item_type} {item.id}") + "</a>")
                reply = Reply(text=f"I couldn't confirm whether {reference} "
                    + f"was assigned to {html.escape(str(assignee))}.", effect="unknown", text_format="xml")
                return await self._unknown_outcome(caller, token, reply,
                    lambda: self._verify_fields_now(item, fields, board), guidance=assignment_guidance)
            reply = Reply(text="I couldn't confirm whether the item was updated. Check Azure DevOps before repeating it."
                               + "\n\n" + item_summary(item, include_title="System.Title" not in fields), effect="unknown")
            return await self._unknown_outcome(caller, token, reply, lambda: self._verify_fields_now(item, fields, board))
        known_item = item if item is not None and "System.Title" not in fields else result
        summary = item_summary(known_item)
        reply = Reply(text=f"I {'updated' if item is not None else 'created'} the item, "
                           "but I couldn't confirm its final values. Don't repeat the request; check the item in Azure DevOps."
                           f"\n\n{summary}",
                      effect="confirmed")
        try:
            if completed_read is not None:
                verified = await self.ado.get_scoped(result.id, board=board)
                self._validate_current(verified, item)
            else:
                verified = await self.ado.get_item(result.id, expected_type=item.item_type if item is not None else self.creation_type(item_type),
                                                   **({"board": board} if board is not None else {}),
                                                   **({"assignment": True} if ASSIGNED_TO in fields else {}))
                if item is None:
                    self._validate_current(verified)
                    if (verified.item_type != self.creation_type(item_type)
                            or verified.area != self.settings.target.area
                            or verified.iteration != self.settings.target.iteration):
                        raise ContractError("Create readback differs from the selected type or exact default placement.")
            if (verified.revision < result.revision
                    or completed_read is not None and verified.revision != result.revision):
                raise ContractError("Readback revision does not verify the confirmed mutation result.")
            mismatches = verify_fields(fields, verified)
            if completed_read is not None:
                destination = next((column for column in board.columns
                                    if column.name == fields[board.fields["columnField"]]), None)
                if destination is None:
                    raise ContractError("The completed-card destination could not be verified.")
                if verified.state != destination.state_mappings.get(verified.item_type):
                    mismatches.append("System.State")
            if (ASSIGNED_TO in fields and ASSIGNED_TO not in mismatches and verified.assignee is not None
                    and result.assignee is not None and verified.assignee.id.casefold() != result.assignee.id.casefold()):
                mismatches.append(ASSIGNED_TO)
            if mismatches:
                labels = ", ".join(dict.fromkeys(
                    "Column" if board is not None and name == board.fields.get("doneField") else field_label(name, board)
                    for name in mismatches))
                reply.text = (f"I {'updated' if item is not None else 'created'} the item, but {labels} "
                              + ("changed again after that update. " if verified.revision > result.revision else
                                 "didn't match your request. ")
                              + f"Don't repeat this request; check the item in Azure DevOps.\n\n{item_summary(verified)}")
            else:
                reply.text = (f"Created {item_summary(verified)}" if item is None else
                              confirmed_update(verified, fields, board, previous=item))
        except ContractError as error:
            logger.warning("Item readback unavailable details=%s", failure_metadata(error))
        return Outcome(reply, status="confirmed")


def require_same_target(original: Item, projected: Item) -> None:
    if any(getattr(projected, name) != getattr(original, name)
           for name in ("id", "item_type", "revision", "state", "area", "iteration")):
        raise ContractError("The selected item changed while reading its fields; no change was sent.")


def require_item_type(item: Item, expected: str | None) -> None:
    if expected is not None and expected.casefold() != item.item_type.casefold():
        raise ItemTypeMismatch(item, expected)


def unreadable_note(scan: Candidates) -> str:
    if not scan.unreadable_ids:
        return ""
    ids = ", ".join(f"#{identifier}" for identifier in scan.unreadable_ids[:10])
    if len(scan.unreadable_ids) > 10:
        ids += ", ..."
    count = len(scan.unreadable_ids)
    return f"\nI couldn't read {count} {'item' if count == 1 else 'items'} ({ids}). Results are incomplete."


def discussion_unavailable(target: Item, *, access: bool = False) -> str:
    return ("I couldn't read the discussion on " + item_summary(target, include_title=False) + "."
            + (" Ask an administrator to check the app's access." if access else "")
            + " Open it in Azure DevOps to read the discussion.")


def item_summary(item: Item | MutationResult | None, *, include_title: bool = True) -> str:
    if item is None:
        return "the item (details unavailable)"
    title = getattr(item, "title", None) if include_title else None
    title_text = (plain(title[:160]) + ("... [title excerpt]" if len(title) > 160 else "")
                  if isinstance(title, str) and title else None)
    label = f"{plain(item.item_type)} {item.id}" if isinstance(item, Item) else f"#{item.id} - details unavailable"
    try:
        parts = urlsplit(item.url)
        canonical = (parts.scheme == "https" and parts.netloc == "dev.azure.com" and not parts.query and not parts.fragment
                     and re.fullmatch(r"/[^/]+/[^/]+/_workitems/edit/" + str(item.id), parts.path) is not None)
    except ValueError:
        canonical = False
    reference = f"[{label}]({item.url})" if canonical else label + " (link unavailable)"
    return reference + (f": {title_text}" if title_text else "")


def field_label(name: str, board: BoardDefinition | None = None) -> str:
    if board is not None and board.fields.get("columnField") == name:
        return "Column"
    return FIELD_LABELS.get(name, "Field")


def unchanged_update(item: Item, fields: dict[str, str | int]) -> str:
    if ASSIGNED_TO in fields:
        outcome = f"Already assigned to {plain(str(fields[ASSIGNED_TO]))}." if fields[ASSIGNED_TO] else "Already unassigned."
    elif len(fields) == 1:
        name = next(iter(fields))
        outcome = ("No change needed: description already matches the requested text." if name == "System.Description" else
                   f"No change needed: {field_label(name).lower()} is already current.")
    else:
        outcome = "No changes needed: the requested fields are already current."
    return outcome.removesuffix(".") + f": {item_summary(item)}"


def confirmed_update(item: Item, fields: dict[str, str | int], board: BoardDefinition | None, *,
                     previous: Item | None = None) -> str:
    summary = item_summary(item)
    if ASSIGNED_TO in fields:
        return (f"Assigned to {plain(str(fields[ASSIGNED_TO]))}: {summary}" if fields[ASSIGNED_TO] else
                f"Unassigned {summary}")
    if board is not None and board.fields["columnField"] in fields:
        label = plain(str(fields[board.fields["columnField"]]))
        if board.fields["doneField"] in fields:
            label += " — " + ("Done" if fields[board.fields["doneField"]] else "Doing")
        return f"Moved to **{label}**: {summary}"
    if len(fields) == 1:
        name = next(iter(fields))
        reference = item_summary(item, include_title=False)
        if name == "System.Title":
            old = f" from {excerpt(previous.title)}" if previous is not None and previous.id == item.id else ""
            return f"Updated {reference} title{old} to {excerpt(item.title)}."
        return f"Updated {field_label(name).lower()} on {summary}"
    values = {"System.Title": item.title, "System.Description": item.description,
              "Microsoft.VSTS.Common.AcceptanceCriteria": item.acceptance,
              "Microsoft.VSTS.Common.Priority": item.priority}
    rows = [f"- **{field_label(name)}:** {excerpt(values[name])}" for name in fields]
    return f"Updated {item_summary(item, include_title=False)}.\n\n" + "\n".join(rows)


def request_error(error: Exception, proposal: Intent | None, attempted: bool) -> str:
    if (isinstance(error, SplitColumnPartRequired) and not attempted
            and isinstance(proposal, ChangeRequest) and isinstance(proposal.request, ChangeColumn)):
        request = proposal.request
        kind = plain(request.expected_type) + " " if request.expected_type else ""
        column = plain(error.column)
        return (f"{column} is split. Resend with Doing or Done, for example: "
                f"Move {kind}#{request.target_id} to column {column} Doing.")
    if isinstance(error, ItemTypeMismatch) and not attempted:
        return str(error)
    if isinstance(error, ScopedReadIncomplete) and isinstance(error.__cause__, Exception):
        return (request_error(error.__cause__, proposal, attempted)
                + "\nItems absent from this backlog may be Done, deleted, or outside this board.")
    details = failure_metadata(error)
    status = details["http_status"]
    if isinstance(error, ScopedItemNotFound) and not attempted:
        return "I couldn't find the item here. It may be Done, deleted, or on another board."
    if isinstance(error, ReasoningError):
        reason = reasoning_reason(error, status)
        if attempted:
            return ("I couldn't finish processing this request after a change may have been sent. "
                    "Don't repeat it; check the item in Azure DevOps first.")
        return reason or "I couldn't understand the request reliably, so I didn't make a change. Check the details and try again."
    if status in {401, 403}:
        return ("I couldn't access this board in Azure DevOps. Ask an administrator to check the app's access. "
                "I couldn't confirm a change.")
    if isinstance(error, IdempotencyError):
        return "I may still be handling an earlier request, or I may have lost its result. Don't repeat a change; check Azure DevOps first."
    request = proposal.request if isinstance(proposal, (ReadRequest, ChangeRequest)) else proposal
    if isinstance(error, AdmissionError):
        if isinstance(request, (ChangeAssignee, ClearAssignee, ReadAssignee)):
            return ("I couldn't identify one supported request. Use one complete email address, not a display name or 'me'. "
                    "For assignment changes, include one exact item ID; for a lookup, ask without other filters.")
        if isinstance(proposal, CreateRequest):
            return "I couldn't verify this new item. Check its title, type and field values."
        return "I couldn't identify one supported request. Check the details and send one complete request."
    if isinstance(request, (ChangeAssignee, ClearAssignee)):
        return "I couldn't confirm the assignment change. Check the item in Azure DevOps before trying again."
    if isinstance(proposal, (CreateRequest, ChangeRequest, LifecycleRequest)):
        return ("I couldn't verify the item or this change. Check the connected board and item in Azure DevOps."
                + (" No change was confirmed; don't repeat the request until you've checked." if attempted else
                   " I didn't apply the change."))
    return "I couldn't complete this read of the connected board. Check the item in Azure DevOps; the result is incomplete."


def excerpt(value: str | int | None) -> str:
    if value is None:
        return "(unknown)"
    text = json.dumps(value, ensure_ascii=False)
    return plain(text[:400]) + (" [excerpt]" if len(text) > 400 else "")


class CommentText(HTMLParser):
    blocks = frozenset({"div", "p", "br", "hr", "li", "ul", "ol", "blockquote", "pre",
                        "table", "thead", "tbody", "tfoot", "tr", "td", "th", "h1", "h2", "h3", "h4", "h5", "h6"})
    tags = blocks | {"span", "a", "b", "strong", "i", "em", "u", "s", "strike", "code", "img", "sub", "sup"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self.markup = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in self.tags:
            self.markup = True
            if tag in self.blocks:
                self.parts.append(" ")
        else:
            self.parts.append(self.get_starttag_text())

    def handle_endtag(self, tag: str) -> None:
        if tag in self.tags:
            self.markup = True
            if tag in self.blocks:
                self.parts.append(" ")
        else:
            self.parts.append(f"</{tag}>")

    handle_startendtag = handle_starttag

    def handle_data(self, data: str) -> None:
        self.parts.append(data)


def display_text(value: str, *, cropped: bool = False) -> str:
    parser = CommentText()
    try:
        parser.feed(re.sub(r"(`+).+?\1", lambda span: span[0].replace("<", "&lt;"), value, flags=re.S))
        tail = parser.rawdata.casefold()
        tag = (tail.lstrip("</").split(maxsplit=1) or [""])[0].rstrip("/")
        cut_tag = cropped and parser.markup and tail.startswith("<") and (
            tag in parser.tags or tail.startswith("</") and any(name.startswith(tag) for name in parser.tags))
        if not cut_tag:
            parser.close()
        return " ".join("".join(parser.parts).split()) if parser.markup else value
    except (AssertionError, ValueError) as error:
        logger.warning("HTML display conversion unavailable error_type=%s", type(error).__name__)
        return value


def comment_excerpt(entry: Comment) -> str:
    text = excerpt(display_text(entry.text, cropped=entry.cropped))
    return text + (" [excerpt]" if entry.cropped and not text.endswith(" [excerpt]") else "")


def history_time(value: str | None) -> str:
    if value is None:
        return "unknown time"
    activity_date(value)
    return datetime.fromisoformat(value).astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


def format_history(target: Item, entries: tuple[HistoryEntry, ...], complete: bool, proposal: ReadHistory) -> str:
    changes = []
    baseline = entries[0] if not complete and entries else None
    previous: Mapping[str, str | int | None] = baseline.fields if baseline is not None else {}
    for entry in entries[1:] if baseline is not None else entries:
        for field in sorted(previous.keys() | entry.fields.keys()):
            if proposal.field == "state" or proposal.state_filter is not None:
                if field != "System.State":
                    continue
            value = entry.fields.get(field)
            if proposal.state_filter is not None and (not isinstance(value, str) or value.casefold() != proposal.state_filter.casefold()):
                continue
            if field not in previous or value != previous[field]:
                current = excerpt(value) if field in entry.fields else "(cleared)"
                changes.append(f"- {history_time(entry.date)} | "
                               f"{FIELD_LABELS.get(field, field)}: {excerpt(previous.get(field))} -> {current}")
        previous = entry.fields
    text = f"I found {len(changes)} {'change' if len(changes) == 1 else 'changes'} for {item_summary(target)} and am showing the latest {min(50, len(changes))}:"
    text += "\n" + ("\n".join(changes[-50:]) if changes else "I found no matching changes.")
    if not complete:
        text += "\nI could check only the latest 200 item versions; earlier history isn't included."
        if baseline is not None:
            text += ("\nThe earliest state I could check was "
                     + excerpt(baseline.fields.get("System.State")) + ". Its earlier transition time is unknown.")
    if any(entry.date is None for entry in entries):
        text += "\nMissing times are shown as unknown."
    if len(text.encode("utf-8")) > 24000:
        raise ContractError("The bounded history exceeds one reply's size limit; request workflow-state history or inspect Azure DevOps.")
    return text


def format_item(item: Item, *, detail: bool = True, board: BoardDefinition | None = None) -> str:
    if not detail:
        return f"{item_summary(item)} | {plain(item.state)}"
    description_cropped, acceptance_cropped = len(item.description) >= 8000, len(item.acceptance) >= 4000
    description = display_text(item.description, cropped=description_cropped)
    acceptance = display_text(item.acceptance, cropped=acceptance_cropped)
    rows = [f"- **State:** {plain(item.state)}"]
    if board is not None and board_field("columnField", board.fields.get("columnField", "")):
        name = item.board_fields.get(board.fields["columnField"])
        if isinstance(name, str):
            matches = [column for column in board.columns if column.name == name]
            if len(matches) == 1 and matches[0].state_mappings.get(item.item_type):
                column = plain(name)
                done = item.board_fields.get(board.fields.get("doneField", ""))
                if (matches[0].split is True and type(done) is bool
                        and board_field("doneField", board.fields.get("doneField", ""))):
                    column += " — " + ("Done" if done else "Doing")
                column = "**" + column + "**"
                rows.append("- **Board column:** " + column)
    if item.priority is not None:
        rows.append(f"- **Priority:** {item.priority}")
    rows.extend([f"- **Area:** {plain(item.area)}", f"- **Iteration:** {plain(item.iteration)}",
                 f"- **Description:** {plain(description[:2000]) or '(none)'}"
                 + (" [excerpt]" if description_cropped or len(description) > 2000 else "")])
    if acceptance or acceptance_cropped:
        rows.append(f"- **Acceptance criteria:** {plain(acceptance[:1000]) or '(none)'}"
                    + (" [excerpt]" if acceptance_cropped or len(acceptance) > 1000 else ""))
    return "I found " + item_summary(item) + "\n\n" + "\n".join(rows)


def format_assignee_matches(scan: Candidates, board_name: str | None = None) -> str:
    scope = f"**{plain(board_name)}**" if board_name else "the connected backlog"
    coverage = ""
    if not scan.complete:
        explanation = "I couldn't verify every item."
        if scan.reason == f"Backlog exceeds the {ASSIGNEE_READ_LIMIT}-item identity-read cap.":
            explanation = f"This lookup can check at most {ASSIGNEE_READ_LIMIT} items; the backlog is larger."
        else:
            limit = re.fullmatch(r"Backlog exceeds the configured ([1-9][0-9]{0,3})-item read cap\.", scan.reason)
            if limit is not None and int(limit[1]) <= 1000:
                explanation = f"The backlog exceeds its configured limit of {int(limit[1])} items."
        coverage = "Results are incomplete. " + explanation + " This is not a complete list."
    lines: list[str] = []
    for item in sorted(scan.items, key=lambda item: item.id)[:20]:
        line = f"- {item_summary(item)} | {plain(item.state)}"
        if len(("\n".join(lines + [line]) + coverage).encode("utf-8")) > 22000:
            break
        lines.append(line)
    text = f"I found {len(scan.items)} assignment {'match' if len(scan.items) == 1 else 'matches'} on {scope}."
    if len(lines) < len(scan.items):
        text += f" Showing {len(lines)}."
    if coverage:
        text += "\n" + coverage
    if lines:
        text += "\n" + "\n".join(lines)
    elif scan.complete and not scan.items:
        text = f"I found no items assigned to that email address on {scope}."
    elif not lines:
        text = f"I couldn't finish the assignment lookup on {scope}. No matches were verified; that doesn't mean none exist.\n{coverage}"
    if len(lines) < len(scan.items):
        text += "\nI haven't shown every match; check the connected backlog to see them all."
    return text


def plain(text: str) -> str:
    value = text.replace("\\", "\\\\").replace("\r", " ").replace("\n", " ")
    for char in "[]()*_`<>!":
        value = value.replace(char, "\\" + char)
    return value


def verify_fields(fields: dict[str, str | int], item: Item) -> list[str]:
    actual = {"System.Title": item.title, "System.Description": item.description,
              "Microsoft.VSTS.Common.AcceptanceCriteria": item.acceptance, "System.State": item.state,
              "Microsoft.VSTS.Common.Priority": item.priority}
    actual.update(item.board_fields)
    mismatches = []
    for name, value in fields.items():
        if name == ASSIGNED_TO:
            if not item.assignment_known or not assignment_matches(item.assignee, str(value)):
                mismatches.append(name)
        elif actual.get(name) != value:
            mismatches.append(name)
    return mismatches
