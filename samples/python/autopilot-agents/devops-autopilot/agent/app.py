from __future__ import annotations

import asyncio
import logging
from collections.abc import Mapping
from contextlib import AsyncExitStack
from dataclasses import replace
from functools import partial
from weakref import WeakValueDictionary

from azure.ai.agentserver.activity import ActivityAgentServerHost
from azure.ai.agentserver.core import configure_observability
from microsoft_agents.activity import Activity, ActivityTypes
from microsoft_agents.hosting.core import AgentApplication, RouteRank, TurnContext, TurnState


from pydantic import ValidationError

from .board import (
    BoardChangeUnknown, BoardConnectionConflict, BoardError, approved_settings, open_board_config,
    parse_board_link, reject_truncated_board_link, verify_board
)
from .board_metadata import connect_board_metadata
from .idempotency import IdempotencyStore, ReadCapacity
from .lifecycle import connect_lifecycle
from .mcp_client import (
    ContractError, configure_agent_user_logging, connect_ado, failure_metadata, agent_user_provider, mcp_failure_metadata
)
from .models import Caller, ConnectionRequest, ConnectBoard, Reply
from .reasoning import Reasoner, intent_context, open_reasoner
from .settings import Settings
from .workflow import CONNECT_EXAMPLE, DevOpsWorkflow, Outcome, TurnProgress, plain, replay

logger = logging.getLogger(__name__)

CONNECTION_REASONS = {
    "TOKEN": "I couldn't sign in to Azure DevOps as this agent's user. "
             "Ask an administrator to check the agent user setup.",
    "IDENTITY": "I couldn't verify this agent's user and app identity together. "
                "Ask an administrator to check the agent instance and sign-in setup.",
    "ADO_HTTP_401": "Azure DevOps didn't accept this agent's sign-in. "
                    "Ask an administrator to check the agent user's sign-in and organization access.",
    "ADO_HTTP_403": "Azure DevOps refused this agent's user. "
                    "Check its organization access and project permissions.",
    "ADO_HTTP_404": "Azure DevOps couldn't find the requested board or backlog. "
                    "Check the organization, project, team and board name in the link, and the agent user's access.",
    "MCP_CONNECT": "I couldn't reach Azure DevOps. Try again in a minute. "
                   "If it keeps failing, ask an administrator to check the app's Azure DevOps connection.",
    "LINK_TRUNCATED": "The link looks cut off, which can happen when Teams shortens a long pasted link. "
                      "Type the full team-board link or paste it as plain text, then send it again.",
    "TEAM_PLACEMENT": "I couldn't verify the team's default area or backlog iteration. "
                      "Check both in Project settings > Team configuration.",
    "BACKLOG_NAME": "The link's backlog name didn't match one unique team backlog. "
                    "Copy the full named team-board link from Azure DevOps.",
    "COLUMN_MAPPING": "The board's columns don't have verified state mappings for every included work-item type. "
                      "Ask a team administrator to check the board column settings.",
    "FIELDS": "Required work-item fields are read-only in this process. "
              "Ask a process administrator to check the title, state, area and iteration fields.",
    "UNKNOWN": "I couldn't verify this connection. "
               "Check the team-board link and ask an administrator to check the app's access.",
}


def connection_failure_code(error: BaseException, stage: str) -> str:
    stages, seen, pending = set(), set(), [error]
    while pending and len(seen) < 32:
        current = pending.pop()
        if id(current) in seen:
            continue
        seen.add(id(current))
        if isinstance(current, (BoardError, ContractError)):
            stages.add(current.stage)
        if current.__cause__ is not None:
            pending.append(current.__cause__)
        if isinstance(current, BaseExceptionGroup):
            pending.extend(current.exceptions[:32 - len(seen)])
    for known, code in (("board_link_truncated", "LINK_TRUNCATED"),
                         ("agent_user_token", "TOKEN"), ("agent_identity", "IDENTITY"),
                        ("team_placement", "TEAM_PLACEMENT"), ("backlog_name", "BACKLOG_NAME"),
                        ("column_mapping", "COLUMN_MAPPING"), ("fields", "FIELDS"),
                        ("mcp_connect", "MCP_CONNECT")):
        if known in stages:
            return code
    if stage == "mcp_connect":
        return "MCP_CONNECT"
    if stage in {"board_metadata", "board_verification"}:
        status = failure_metadata(error)["http_status"]
        if status in {401, 403, 404}:
            return f"ADO_HTTP_{status}"
    return "UNKNOWN"


class RequestFailure(RuntimeError):
    def __init__(self, stage: str, *, may_have_mutated: bool | None = None) -> None:
        super().__init__("I failed at a dependency or delivery boundary.")
        self.stage = stage
        self.may_have_mutated = may_have_mutated


def failure_reply(error: Exception) -> str:
    if isinstance(error, RequestFailure) and error.stage == "operation_ownership":
        return ("I couldn't start this request. No new work-item change was sent. "
                "Check any unfinished request before trying again.")
    if isinstance(error, RequestFailure) and error.may_have_mutated is False:
        return "I couldn't complete the request. I didn't change any work items."
    return ("I couldn't confirm the final outcome. A change may have been applied. "
            "Don't repeat this request; check Azure DevOps first.")


def private_message(context: TurnContext) -> bool:
    activity = context.activity
    return (activity.type == "message" and activity.channel_id is not None
            and activity.channel_id.channel == "msteams" and activity.conversation is not None
            and activity.conversation.conversation_type == "personal")


def authenticated_caller(context: TurnContext) -> Caller:
    activity = context.activity
    if not activity.is_agentic_request():
        raise PermissionError("An authenticated agentic Activity is required.")
    return Caller(actor=getattr(activity.from_property, "aad_object_id", None) or "",
                  tenant=activity.get_agentic_tenant_id() or "", instance=activity.get_agentic_instance_id() or "",
                  conversation=getattr(activity.conversation, "id", None) or "", activity=activity.id or "",
                  agent_user_id=activity.get_agentic_user())


def register_handlers(agent: AgentApplication[TurnState], settings: Settings,
                      connection_config: Mapping[str, str] | None = None) -> None:
    idempotency = IdempotencyStore()
    turn_locks: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()

    @agent.error
    async def on_error(context: TurnContext, error: Exception) -> None:
        details = failure_metadata(error)
        logger.error("DevOps request failed stage=%s error_type=%s http_status=%s error_code=%s request_id=%s body_unavailable=%s",
                     getattr(error, "stage", "unclassified"), details["error_type"], details["http_status"],
                     details["error_code"], details["request_id"], details["body_unavailable"])
        try:
            await context.send_activity(failure_reply(error))
        except Exception as send_error:
            logger.error("Failed to send error reply error_type=%s", type(send_error).__name__)

    async def respond(context: TurnContext, _state: TurnState) -> None:
        try:
            caller = authenticated_caller(context)
            settings.authorize(caller)
            tenant = getattr(context.activity.conversation, "tenant_id", None)
            if (not private_message(context) or not isinstance(tenant, str)
                    or tenant.casefold() != caller.tenant.casefold()
                    or not getattr(context.activity.recipient, "tenant_id", None)):
                raise PermissionError("The authenticated personal-chat identity does not match the hosted tenant.")
        except PermissionError:
            await context.send_activity("I couldn't verify your sign-in for this app. I didn't change the board or any work items.")
            return
        async with turn_locks.setdefault(caller.binding(), asyncio.Lock()):
            await respond_turn(context, caller, settings)

    async def respond_turn(context: TurnContext, caller: Caller, settings: Settings) -> None:
        message = TurnContext.remove_recipient_mention(context.activity) or ""
        has_wrapper = any(isinstance(entity.type, str) and entity.type.strip().casefold() in {"mention", "quotedreply"}
                          for entity in context.activity.entities or ())
        progress = TurnProgress()
        token = None
        uncached_read = False

        async def settle_failure(error: RequestFailure) -> None:
            if token is None:
                return
            settlement = asyncio.create_task(idempotency.settle_processing(caller, token,
                Reply(text=failure_reply(error), effect="unknown" if progress.sent else "none")))
            cancellation = None
            while not settlement.done():
                try:
                    await asyncio.shield(settlement)
                except asyncio.CancelledError as cancelled:
                    cancellation = cancelled
                except Exception:
                    break
            try:
                settlement.result()
            except Exception as settlement_error:
                logger.error("Request settlement failed error_type=%s", type(settlement_error).__name__)
            if cancellation is not None:
                raise cancellation

        async def board_reply(text: str) -> Reply:
            nonlocal token
            reply = Reply(text=text)
            if token is not None:
                await idempotency.complete(caller, token, reply, status="failed")
                token = None
            return reply

        try:
            try:
                try:
                    operation, acquired = await idempotency.begin(caller, message)
                except ReadCapacity:
                    uncached_read = True
                else:
                    if not acquired:
                        reply = replay(operation)
                        progress.sent = operation.status in {"processing", "uncertain", "confirmed"}
                        progress.phase = "reply_delivery"
                        await context.send_activity(Activity(type=ActivityTypes.message, text=reply.text,
                                                             text_format=reply.text_format))
                        return
                    token = operation.token
                progress.sent = False
                progress.phase = "agent_identity"
                agent_user_provider(settings, caller, context, agent.connection_manager, connection_config)
                progress.phase = "board_configuration"
                async with open_board_config(settings) as configurations:
                    binding, binding_etag = await configurations.load_version(caller)
                turn_settings = (binding.settings_for(settings, caller) if binding is not None else
                                 replace(settings, scope=None, board_definition=None, board_name=None))
            except (BoardError, ContractError, PermissionError, ValidationError, ValueError) as error:
                logger.warning("Board configuration blocked error_type=%s", type(error).__name__)
                text = ("I couldn't sign in to Azure DevOps. Ask your app administrator to check the app's access. "
                        "I didn't change the board or any work items.")
                reply = await board_reply(text)
                await context.send_activity(reply.text)
                return
        except asyncio.CancelledError:
            await settle_failure(RequestFailure(progress.phase, may_have_mutated=progress.sent))
            raise
        except Exception as error:
            failure = RequestFailure(progress.phase, may_have_mutated=progress.sent)
            await settle_failure(failure)
            raise failure from error
        progress.phase = "model_client"
        try:
            async with AsyncExitStack() as resources:
                async def change_connection(proposal: ConnectionRequest) -> Outcome:
                    request = proposal.request
                    connection_stage = "configuration"
                    try:
                        settings.authorize(caller)
                        if isinstance(request, ConnectBoard):
                            connection_stage = "board_link"
                            reject_truncated_board_link(message)
                        if has_wrapper:
                            connection_stage = "connection_source"
                            raise BoardError("Connection changes require the sender's plain request.")
                        verified_binding = None
                        if isinstance(request, ConnectBoard):
                            if request.board_url is None:
                                return Outcome(Reply(text="I need your board link to connect.\n" + CONNECT_EXAMPLE))
                            link = parse_board_link(request.board_url)
                            read_settings = approved_settings(settings, link)
                            if token is not None:
                                await idempotency.attribute(caller, token, link.url)
                            if binding is None or binding.board_url != link.url:
                                connection_stage = "board_metadata"
                                async with connect_board_metadata(read_settings, link.name, caller=caller, context=context,
                                        connection_manager=agent.connection_manager, connection_config=connection_config) as read_definition:
                                    definition = await read_definition()
                                connection_stage = "mcp_connect"
                                async with connect_ado(read_settings, caller=caller, context=context,
                                        connection_manager=agent.connection_manager, connection_config=connection_config,
                                        query_only=True) as ado:
                                    connection_stage = "board_verification"
                                    verified_binding = await verify_board(ado, link, caller, definition)
                                candidate = verified_binding.settings_for(settings, caller)
                                if len(intent_context(" " * 12000, candidate.scope, candidate.board_definition)) > Reasoner.MAX_INTENT_CHARS:
                                    return Outcome(Reply(text="That board has more columns and states than I can handle."),
                                                   status="failed")
                        connection_stage = "configuration"
                        async with open_board_config(settings) as configurations:
                            current, etag = await configurations.load_version(caller)
                            if current != binding or etag != binding_etag:
                                raise BoardError("The connection changed while the request was being interpreted.")
                            if request.action == "disconnect" and current is None:
                                return Outcome(Reply(text="The board is already disconnected. "
                                    "No board is connected.\n" + CONNECT_EXAMPLE))
                            if current is not None:
                                current.settings_for(settings, caller)
                            if isinstance(request, ConnectBoard) and verified_binding is None:
                                return Outcome(Reply(text=f"Already connected to [{plain(current.board_name)}]({current.board_url}). "
                                    "The connection is unchanged."))
                            if current is not None and not etag:
                                raise BoardError("The connection has no concurrency token.")
                            if request.action == "disconnect":
                                if binding is None or binding_etag is None:
                                    raise BoardError("The saved connection could not be verified.")
                                progress.sent = True
                                await configurations.disconnect(caller, binding, binding_etag)
                            elif current is not None:
                                progress.sent = True
                                await configurations.replace(caller, binding, verified_binding, binding_etag)
                        if request.action == "disconnect":
                            return Outcome(Reply(text="Disconnected the board. No work items were changed.\n"
                                f"To reconnect to the same board, for example: `Connect to this board {binding.board_url}`."))
                        if binding is None:
                            if verified_binding is None:
                                raise BoardError("The new board could not be verified.")
                            async with open_board_config(settings, create=True) as configurations:
                                progress.sent = True
                                await configurations.bind(caller, verified_binding)
                        return Outcome(Reply(text=f"Connected to [{plain(verified_binding.board_name)}]({verified_binding.board_url}). "
                            "New requests will use this board."))
                    except BoardConnectionConflict as error:
                        logger.warning("Board connection conditional conflict error_type=%s", type(error).__name__)
                        progress.sent = False
                        return Outcome(Reply(text="I didn't change the board because it changed while I was working. "
                            "Check which board is connected before trying again."), status="failed")
                    except BoardChangeUnknown as error:
                        logger.warning("Board connection outcome unknown error_type=%s", type(error).__name__)
                        return Outcome(Reply(text="I couldn't confirm which board is connected. Don't repeat this request; "
                            "check the connection first.", effect="unknown"), status="uncertain")
                    except (BoardError, ContractError, PermissionError, ValidationError, ValueError) as error:
                        code = (connection_failure_code(error, connection_stage)
                                if isinstance(request, ConnectBoard) and not progress.sent else None)
                        mcp_error_type, mcp_error_code = (mcp_failure_metadata(error)
                                                          if code == "MCP_CONNECT" else (None, None))
                        logger.warning("Board connection change blocked stage=%s error_type=%s reason_code=%s "
                                       "mcp_error_type=%s mcp_error_code=%s",
                                       connection_stage, type(error).__name__, code, mcp_error_type, mcp_error_code)
                        if progress.sent:
                            return Outcome(Reply(text="I couldn't confirm which board is connected. Don't repeat this request; "
                                "check the connection first.", effect="unknown"), status="uncertain")
                        text = (f"I couldn't connect to that board. {CONNECTION_REASONS[code]}"
                                if code is not None else
                                "I couldn't disconnect the board. "
                                "Check which board is connected and ask your app administrator to check access.")
                        return Outcome(Reply(text=text), status="failed")

                async def reasoner_factory():
                    progress.phase = "model_client"
                    value = await resources.enter_async_context(open_reasoner(turn_settings))
                    progress.phase = "workflow"
                    return value

                workflow = DevOpsWorkflow(turn_settings, idempotency, reasoner_factory=reasoner_factory, progress=progress,
                                         change_connection=change_connection, board_connected=binding is not None,
                                         target_url=getattr(binding, "board_url", None),
                                         board_context=lambda: connect_board_metadata(
                                             turn_settings, turn_settings.board_name, caller=caller, context=context,
                                             connection_manager=agent.connection_manager, connection_config=connection_config),
                                         lifecycle_context=lambda: connect_lifecycle(
                                             turn_settings, caller=caller, context=context,
                                             connection_manager=agent.connection_manager, connection_config=connection_config),
                                         lifecycle_read_context=lambda: connect_lifecycle(
                                             turn_settings,
                                             caller=caller, context=context, connection_manager=agent.connection_manager,
                                             connection_config=connection_config, query_only=True),
                                         ado_context=lambda: connect_ado(
                                             turn_settings, caller=caller, context=context,
                                             connection_manager=agent.connection_manager,
                                             connection_config=connection_config),
                                         ado_read_context=lambda: connect_ado(
                                             turn_settings,
                                             caller=caller, context=context, connection_manager=agent.connection_manager,
                                             connection_config=connection_config, query_only=True))
                progress.phase = "workflow"
                reply = await workflow.handle(caller, message, token=token, uncached_read=uncached_read)
                progress.sent = progress.sent or reply.effect in {"confirmed", "unknown"}
                progress.phase = "reply_delivery"
                await context.send_activity(Activity(type=ActivityTypes.message, text=reply.text,
                                                     text_format=reply.text_format))
                progress.phase = "resource_cleanup"
        except asyncio.CancelledError:
            await settle_failure(RequestFailure(progress.phase, may_have_mutated=progress.sent))
            raise
        except Exception as error:
            failure = RequestFailure(progress.phase, may_have_mutated=progress.sent)
            await settle_failure(failure)
            raise failure from error

    agent.add_route(private_message, respond)

    async def unsupported(context: TurnContext, _state: TurnState) -> None:
        logger.info("Ignored unsupported Activity type=%s", context.activity.type)

    agent.add_route(lambda _context: True, unsupported, rank=RouteRank.LAST)


def build_app() -> ActivityAgentServerHost:
    settings = Settings.from_env()
    configure_agent_user_logging()
    host = ActivityAgentServerHost(digital_worker=True, configure_observability=partial(
        configure_observability, instrumentation_options={"openai_agents": {"enabled": False}}))
    register_handlers(host.agent_app, settings, host.connection_config)
    return host


def main() -> None:
    build_app().run()
