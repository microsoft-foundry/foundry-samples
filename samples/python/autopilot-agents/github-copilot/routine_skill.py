"""Manage recurring, text-only Copilot prompts for the current chat."""

import asyncio
import hashlib
import json
import logging
import os
import re
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import httpx
from azure.identity.aio import DefaultAzureCredential
from copilot import Tool, ToolResult
from microsoft_agents.activity import Activity

from agent_tools import AgentBearer, operator_key

CREATE_TOOL = "propose_routine"
LIST_TOOL = "list_routines"
START_TOOL = "propose_start_routine"
STOP_TOOL = "propose_stop_routine"
ROUTINE_TOOLS = {CREATE_TOOL, LIST_TOOL, START_TOOL, STOP_TOOL}
DELIVERY_EVENT = "application/vnd.microsoft.routines.messageDelivery.v1"
DELIVERY_ACTION = "invoke_agent_activityprotocol_api"
SKILL_FILE = Path(__file__).with_name("skills") / "create-routine" / "SKILL.md"
ROUTINE_API_VERSION = "2025-11-15-preview"
ROUTINE_NAME = re.compile(r"copilot-routine-[0-9a-f]{32}")
logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class RoutineProposal:
    name: str
    body: str
    preview: str


@dataclass(frozen=True)
class RoutineStateProposal:
    name: str
    enabled: bool
    preview: str


def _prompt(value: object) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError("Provide the text prompt to run on each occurrence.")
    prompt = value.strip()
    if len(json.dumps(prompt, ensure_ascii=True)) > 1600:
        raise ValueError("Provide a shorter prompt that fits in the Teams preview.")
    return prompt


def _schedule(cron: object, zone: object) -> tuple[str, str]:
    fields = cron.split() if isinstance(cron, str) else []
    if len(fields) != 5:
        raise ValueError("Use a supported five-field cron schedule.")
    minute, hour, month_day, month, day = fields
    interval = (
        minute in {"*/5", "*/6", "*/10", "*/12", "*/15", "*/20", "*/30"}
        and hour == day == "*"
    )
    fixed_minute = re.fullmatch(r"[0-5]?[0-9]", minute)
    fixed_time = fixed_minute and (
        (hour == "*" and day == "*")
        or (
            re.fullmatch(r"(?:[01]?[0-9]|2[0-3])", hour)
            and (day in {"*", "1-5", "0,6"} or re.fullmatch(r"[0-6]", day))
        )
    )
    if month_day != "*" or month != "*" or not (interval or fixed_time):
        raise ValueError("Use a supported interval, hourly, daily, or weekly schedule.")
    if not isinstance(zone, str) or not 0 < len(zone) <= 64:
        raise ValueError("Provide an IANA time zone, such as UTC or America/New_York.")
    try:
        ZoneInfo(zone)
    except (ValueError, ZoneInfoNotFoundError):
        raise ValueError("Provide an IANA time zone, such as UTC or America/New_York.") from None
    if fixed_time:
        fields[0] = str(int(minute))
        if hour != "*":
            fields[1] = str(int(hour))
    return " ".join(fields), "UTC" if zone == "Etc/UTC" else zone


def _routing(activity):
    sender, recipient, chat = activity.from_property, activity.recipient, activity.conversation
    service_url = urlsplit(activity.service_url or "")
    if (
        not sender.id
        or not recipient.id
        or recipient.role != "agenticUser"
        or service_url.scheme != "https"
        or not service_url.hostname
        or service_url.username is not None
    ):
        raise ValueError("The authenticated Teams activity is missing routine delivery routing.")
    tenant = activity.get_agentic_tenant_id()
    agent_recipient = {
        "id": recipient.id,
        "role": "agenticUser",
        "agenticAppId": activity.get_agentic_instance_id(),
        "agenticUserId": activity.get_agentic_user(),
        "tenantId": tenant,
    }
    if blueprint := os.environ.get("FOUNDRY_AGENT_BLUEPRINT_CLIENT_ID"):
        agent_recipient["agenticAppBlueprintId"] = blueprint
    return {
        "channelId": "msteams",
        "serviceUrl": activity.service_url,
        "from": {"id": sender.id, "aadObjectId": sender.aad_object_id},
        "conversation": {"id": chat.id, "conversationType": "personal", "tenantId": tenant},
        "recipient": agent_recipient,
    }


def _personal_teams(activity) -> bool:
    return bool(
        activity.channel_id
        and activity.channel_id.channel == "msteams"
        and activity.conversation
        and activity.conversation.conversation_type == "personal"
    )


def _routine_scope(context):
    key = operator_key(context)
    if key is None or context.activity.type != "message" or not _personal_teams(context.activity):
        raise ValueError("Routines require an authenticated operator in a Teams direct chat.")
    return key, os.environ.get("FOUNDRY_AGENT_NAME", "").strip() or "github-copilot-autopilot"


def _make_proposal(context, args: object) -> RoutineProposal:
    if not isinstance(args, dict) or args.keys() != {"cron_expression", "time_zone", "prompt"}:
        raise ValueError("Provide only the schedule, time zone, and prompt.")
    key, agent = _routine_scope(context)
    cron, zone = _schedule(args["cron_expression"], args["time_zone"])
    prompt = _prompt(args["prompt"])
    identity = json.dumps([*(str(value) for value in key), agent, cron, zone, prompt])
    name = "copilot-routine-" + hashlib.sha256(identity.encode()).hexdigest()[:32]
    body = {
        "description": "Runs a recurring text-only Copilot prompt in Teams.",
        "enabled": True,
        "triggers": {
            "schedule": {"type": "schedule", "cron_expression": cron, "time_zone": zone},
        },
        "action": {
            "type": DELIVERY_ACTION,
            "agent_name": agent,
            "input": {
                **_routing(context.activity),
                "type": "event",
                "name": DELIVERY_EVENT,
                "value": {"prompt": prompt},
            },
        },
    }
    preview = (
        f"Proposed routine: {name}\n"
        f"Schedule: {cron} ({zone}), enabled on creation\n"
        f"Prompt: {json.dumps(prompt, ensure_ascii=True)}\n"
        "Destination: this Teams chat. Each run is text-only."
    )
    return RoutineProposal(name, json.dumps(body), preview)


def routine_tools(bridge) -> list[Tool]:
    async def propose(call) -> ToolResult:
        if bridge.proposal is not None:
            return ToolResult(
                text_result_for_llm="Only one action can be proposed per message.", result_type="failure",
            )
        try:
            bridge.proposal = _make_proposal(bridge.context, call.arguments)
        except ValueError as error:
            return ToolResult(text_result_for_llm=str(error), result_type="failure")
        return ToolResult(
            text_result_for_llm="Proposed only. Teams will show an approval preview; nothing was created.",
        )

    async def list_current(call) -> ToolResult:
        if call.arguments not in (None, {}):
            return ToolResult(text_result_for_llm="List routines takes no arguments.", result_type="failure")
        try:
            key, agent = _routine_scope(bridge.context)
            return ToolResult(text_result_for_llm=await _list_routines(key, agent))
        except Exception as error:
            logger.warning("Routine list failed: %s", type(error).__name__)
            return ToolResult(
                text_result_for_llm="Could not list routines. Do not report that none exist.",
                result_type="failure",
            )

    def state_tool(*, enabled: bool) -> Tool:
        verb = "start" if enabled else "stop"
        preview = (
            "This resumes the existing schedule without running the routine immediately."
            if enabled
            else "This disables future runs without deleting the routine or cancelling a run in progress."
        )

        async def propose_state(call) -> ToolResult:
            if bridge.proposal is not None:
                return ToolResult(
                    text_result_for_llm="Only one action can be proposed per message.", result_type="failure",
                )
            args = call.arguments
            name = args.get("name") if isinstance(args, dict) and args.keys() == {"name"} else None
            if not isinstance(name, str) or not ROUTINE_NAME.fullmatch(name):
                return ToolResult(
                    text_result_for_llm="Provide the exact routine name from this chat's routine list.",
                    result_type="failure",
                )
            try:
                _routine_scope(bridge.context)
            except ValueError as error:
                return ToolResult(text_result_for_llm=str(error), result_type="failure")
            bridge.proposal = RoutineStateProposal(name, enabled, f"Proposed {verb}: {name}\n{preview}")
            return ToolResult(
                text_result_for_llm="Proposed only. Teams will show an approval preview; nothing was changed.",
            )

        action = "resume the schedule for" if enabled else "disable future runs of"
        return Tool(
            name=START_TOOL if enabled else STOP_TOOL,
            description=f"Propose to {action} one existing routine in this Teams chat by its exact name.",
            parameters={
                "type": "object",
                "properties": {
                    "name": {"type": "string", "pattern": f"^{ROUTINE_NAME.pattern}$"},
                },
                "required": ["name"],
                "additionalProperties": False,
            },
            handler=propose_state,
            skip_permission=True,
        )

    return [
        Tool(
            name=CREATE_TOOL,
            description="Propose a recurring, text-only Copilot prompt in this Teams chat.",
            parameters={
                "type": "object",
                "properties": {
                    "cron_expression": {"type": "string", "description": "Five-field cron expression"},
                    "time_zone": {"type": "string", "description": "IANA time zone"},
                    "prompt": {"type": "string", "description": "Exact prompt to run on each occurrence"},
                },
                "required": ["cron_expression", "time_zone", "prompt"],
                "additionalProperties": False,
            },
            handler=propose,
            skip_permission=True,
        ),
        Tool(
            name=LIST_TOOL,
            description="List the operator's recurring Copilot prompts in this Teams chat and their status.",
            parameters={"type": "object", "properties": {}, "additionalProperties": False},
            handler=list_current,
            skip_permission=True,
        ),
        state_tool(enabled=True),
        state_tool(enabled=False),
    ]


@asynccontextmanager
async def _routines_client():
    endpoint = os.environ["FOUNDRY_PROJECT_ENDPOINT"].rstrip("/")
    url = urlsplit(endpoint)
    if (
        url.scheme != "https"
        or not url.hostname
        or not url.hostname.endswith(".services.ai.azure.com")
        or url.username is not None
        or url.query
        or url.fragment
        or not re.fullmatch(r"/api/projects/[A-Za-z0-9_-]+", url.path)
    ):
        raise ValueError("FOUNDRY_PROJECT_ENDPOINT must be a Foundry project endpoint.")
    async with asyncio.timeout(30), DefaultAzureCredential() as credential:
        token = await credential.get_token("https://ai.azure.com/.default")
        async with httpx.AsyncClient(
            auth=AgentBearer(token.token),
            params={"api-version": ROUTINE_API_VERSION},
            headers={"Foundry-Features": "Routines=V1Preview"},
            timeout=10,
            follow_redirects=False,
        ) as client:
            yield client, f"{endpoint}/routines"


async def create_routine(proposal: RoutineProposal) -> str:
    body = json.loads(proposal.body)
    async with _routines_client() as (client, collection):
        resource = f"{collection}/{proposal.name}"
        response = await client.get(resource)
        if response.status_code != 404:
            response.raise_for_status()
            return f"Routine {proposal.name} already exists. No change was made."
        response = await client.put(resource, json=body, headers={"If-None-Match": "*"})
        if response.status_code == 412:
            return f"Routine {proposal.name} already exists. No change was made."
        response.raise_for_status()
        if response.json().get("enabled") is not True:
            raise RuntimeError("Foundry did not confirm an enabled routine.")
    return f"Created routine {proposal.name}."


def _owned_prompt(routine: object, key, agent: str) -> str | None:
    if not isinstance(routine, dict):
        return None
    name, action = routine.get("name"), routine.get("action")
    if (
        not isinstance(name, str) or not ROUTINE_NAME.fullmatch(name)
        or not isinstance(action, dict) or action.get("type") != DELIVERY_ACTION
        or action.get("agent_name") != agent
    ):
        return None
    try:
        context = SimpleNamespace(activity=Activity.model_validate(action.get("input")))
    except ValueError:
        return None
    if operator_key(context, require_activity_id=False) != key:
        return None
    return _event_prompt(context.activity)


async def _list_routines(key, agent: str) -> str:
    entries = []
    params = {"limit": "50"}
    cursors = set()
    async with _routines_client() as (client, collection):
        for _ in range(10):
            response = await client.get(collection, params=params)
            response.raise_for_status()
            page = response.json()
            if not isinstance(page, dict) or not isinstance(page.get("data"), list):
                raise RuntimeError("Foundry did not return a routine list.")
            for routine in page["data"]:
                if (prompt := _owned_prompt(routine, key, agent)) is None:
                    continue
                if len(entries) == 10:
                    return json.dumps({"routines": entries, "partial": True})
                enabled = routine.get("enabled")
                entry = {
                    "name": routine["name"],
                    "status": "enabled" if enabled is True else "stopped" if enabled is False else "unknown",
                    "prompt_preview": prompt[:120] + ("..." if len(prompt) > 120 else ""),
                }
                triggers = routine.get("triggers")
                schedule = triggers.get("schedule") if isinstance(triggers, dict) else None
                if isinstance(schedule, dict):
                    for field, limit in (("cron_expression", 100), ("time_zone", 64)):
                        if isinstance(schedule.get(field), str):
                            entry[field] = schedule[field][:limit]
                entries.append(entry)
            if page.get("has_more") is False:
                return json.dumps({"routines": entries, "partial": False})
            cursor = page.get("last_id")
            if (
                page.get("has_more") is not True
                or not isinstance(cursor, str)
                or not cursor
                or cursor in cursors
            ):
                raise RuntimeError("Foundry did not return a usable routine list cursor.")
            cursors.add(cursor)
            params["after"] = cursor
    return json.dumps({"routines": entries, "partial": True})


async def set_routine_enabled(context, proposal: RoutineStateProposal) -> str:
    key, agent = _routine_scope(context)
    not_found = "No matching routine was found for this operator in this Teams chat. No change was made."
    async with _routines_client() as (client, collection):
        resource = f"{collection}/{proposal.name}"
        response = await client.get(resource)
        if response.status_code == 404:
            return not_found
        response.raise_for_status()
        routine = response.json()
        if _owned_prompt(routine, key, agent) is None or routine["name"] != proposal.name:
            return not_found
        current = routine.get("enabled")
        if not isinstance(current, bool):
            raise RuntimeError("Foundry did not return the routine's current state.")
        if current is proposal.enabled:
            status = "enabled" if current else "stopped"
            return f"Routine {proposal.name} was already {status}. No change was made."
        action = "enable" if proposal.enabled else "disable"
        response = await client.post(f"{resource}:{action}")
        if response.status_code == 404:
            return not_found
        response.raise_for_status()
        stored = response.json()
        if (
            not isinstance(stored, dict)
            or stored.get("enabled") is not proposal.enabled
            or stored.get("name") != proposal.name
        ):
            raise RuntimeError(f"Foundry did not confirm the routine {action} operation.")
    if proposal.enabled:
        return f"Started routine {proposal.name}. It will run on its existing schedule."
    return f"Stopped routine {proposal.name}. Future scheduled runs are disabled."


def _event_prompt(activity) -> str | None:
    if (
        activity.type != "event"
        or activity.name != DELIVERY_EVENT
        or not _personal_teams(activity)
    ):
        return None
    if not isinstance(activity.value, dict) or activity.value.keys() != {"prompt"}:
        return None
    try:
        return _prompt(activity.value["prompt"])
    except ValueError:
        return None


def delivery_prompt(context) -> str | None:
    if (prompt := _event_prompt(context.activity)) and operator_key(context, require_activity_id=False):
        return prompt
    return None
