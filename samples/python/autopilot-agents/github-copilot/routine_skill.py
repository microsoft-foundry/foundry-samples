"""Build and create a recurring, text-only Copilot prompt for the current chat."""

import asyncio
import hashlib
import json
import os
import re
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import httpx
from azure.identity.aio import DefaultAzureCredential
from copilot import Tool

from agent_tools import AgentBearer, operator_key

TOOL_NAME = "propose_routine"
DELIVERY_EVENT = "application/vnd.microsoft.routines.messageDelivery.v1"
SKILL_FILE = Path(__file__).with_name("skills") / "create-routine" / "SKILL.md"
ROUTINE_API_VERSION = "2025-11-15-preview"


@dataclass(frozen=True)
class RoutineProposal:
    name: str
    body: str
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


def _make_proposal(context, args: object) -> RoutineProposal:
    if not isinstance(args, dict) or args.keys() != {"cron_expression", "time_zone", "prompt"}:
        raise ValueError("Provide only the schedule, time zone, and prompt.")
    key = operator_key(context)
    if key is None or context.activity.type != "message" or not _personal_teams(context.activity):
        raise ValueError("Routines require an authenticated operator in a Teams direct chat.")
    cron, zone = _schedule(args["cron_expression"], args["time_zone"])
    prompt = _prompt(args["prompt"])
    agent = os.environ.get("FOUNDRY_AGENT_NAME", "").strip() or "github-copilot-autopilot"
    identity = json.dumps([*(str(value) for value in key), agent, cron, zone, prompt])
    name = "copilot-routine-" + hashlib.sha256(identity.encode()).hexdigest()[:32]
    body = {
        "description": "Runs a recurring text-only Copilot prompt in Teams.",
        "enabled": True,
        "triggers": {
            "schedule": {"type": "schedule", "cron_expression": cron, "time_zone": zone},
        },
        "action": {
            "type": "invoke_agent_activityprotocol_api",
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


def routine_tool(bridge) -> Tool:
    async def propose(call):
        if bridge.proposal is not None:
            return "Only one action can be proposed per message."
        try:
            bridge.proposal = _make_proposal(bridge.context, call.arguments)
        except ValueError as error:
            return str(error)
        return "Proposed only. Teams will show an approval preview; nothing was created."

    return Tool(
        name=TOOL_NAME,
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
    )


async def create_routine(proposal: RoutineProposal) -> str:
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
    resource = f"{endpoint}/routines/{proposal.name}"
    body = json.loads(proposal.body)
    async with asyncio.timeout(30), DefaultAzureCredential() as credential:
        token = await credential.get_token("https://ai.azure.com/.default")
        async with httpx.AsyncClient(
            auth=AgentBearer(token.token),
            params={"api-version": ROUTINE_API_VERSION},
            headers={"Foundry-Features": "Routines=V1Preview"},
            timeout=10,
            follow_redirects=False,
        ) as client:
            response = await client.get(resource)
            if response.status_code != 404:
                response.raise_for_status()
                return f"Routine {proposal.name} already exists. No change was made."
            response = await client.put(resource, json=body, headers={"If-None-Match": "*"})
            if response.status_code == 412:
                return f"Routine {proposal.name} already exists. No change was made."
            response.raise_for_status()
            stored = response.json()
            if stored.get("enabled") is not True:
                raise RuntimeError("Foundry did not confirm an enabled routine.")
    return f"Created routine {proposal.name}."


def delivery_prompt(context) -> str | None:
    activity = context.activity
    if (
        activity.type != "event"
        or activity.name != DELIVERY_EVENT
        or not _personal_teams(activity)
        or operator_key(context, require_activity_id=False) is None
    ):
        return None
    if not isinstance(activity.value, dict) or activity.value.keys() != {"prompt"}:
        return None
    try:
        return _prompt(activity.value["prompt"])
    except ValueError:
        return None
