from __future__ import annotations

import os
import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, cast
from urllib.parse import urlsplit
from uuid import UUID

from openai.types.shared import ReasoningEffort

from .models import Caller, Scope

if TYPE_CHECKING:
    from .board_metadata import BoardDefinition

_REASONING_EFFORTS = ("none", "minimal", "low", "medium", "high", "xhigh", "max")


def required(env: dict[str, str], name: str) -> str:
    value = env.get(name, "").strip()
    if not value:
        raise ValueError(f"Set {name} before starting DevOps Autopilot.")
    return value


def uuid_value(value: str, name: str) -> str:
    normalized = str(UUID(value))
    if normalized != value.casefold():
        raise ValueError(f"{name} must be a UUID.")
    return normalized


@dataclass(frozen=True)
class Settings:
    project_endpoint: str
    model: str
    runtime_client_id: str
    hosted_tenant: str
    scope: Scope | None = None
    board_definition: BoardDefinition | None = None
    board_name: str | None = None
    model_inference_endpoint: str | None = None
    board_item_limit: int = 250
    model_reasoning_effort: ReasoningEffort = None

    @property
    def max_board_items(self) -> int:
        return self.scope.max_items if self.scope is not None else self.board_item_limit

    @property
    def target(self) -> Scope:
        if self.scope is None:
            raise ValueError("No verified board connection is available.")
        return self.scope

    @property
    def mcp_endpoint(self) -> str:
        return f"https://mcp.dev.azure.com/{self.target.organization}"

    @classmethod
    def from_env(cls, env: dict[str, str] | None = None) -> Settings:
        env = dict(os.environ) if env is None else env
        project = required(env, "FOUNDRY_PROJECT_ENDPOINT")
        parts = urlsplit(project)
        if (parts.scheme != "https" or not parts.hostname or parts.netloc != parts.hostname
                or not parts.hostname.endswith(".services.ai.azure.com") or parts.query or parts.fragment
                or not re.fullmatch(r"/api/projects/[A-Za-z0-9_-][A-Za-z0-9_.-]*", parts.path)):
            raise ValueError("FOUNDRY_PROJECT_ENDPOINT must be an exact project-qualified HTTPS endpoint.")
        endpoint = env.get("ADO_MODEL_INFERENCE_ENDPOINT", "").strip() or None
        if endpoint is not None and not re.fullmatch(
                r"https://[a-z0-9](?:[a-z0-9-]{0,62}[a-z0-9])?\.openai\.azure\.com/openai/v1/", endpoint):
            raise ValueError("ADO_MODEL_INFERENCE_ENDPOINT must be an Azure OpenAI HTTPS /openai/v1/ endpoint.")

        effort = env.get("ADO_MODEL_REASONING_EFFORT", "").strip() or None
        if effort is not None and effort not in _REASONING_EFFORTS:
            raise ValueError("ADO_MODEL_REASONING_EFFORT must be one of "
                             + ", ".join(_REASONING_EFFORTS) + ", or blank.")
        limit = int(env.get("ADO_MAX_BOARD_ITEMS", "").strip() or "250")
        if not 1 <= limit <= 1000:
            raise ValueError("ADO_MAX_BOARD_ITEMS must be between 1 and 1000.")
        return cls(project_endpoint=project, model=required(env, "AZURE_AI_MODEL_DEPLOYMENT_NAME"),
            runtime_client_id=uuid_value(required(env, "FOUNDRY_AGENT_DEFAULT_INSTANCE_CLIENT_ID"),
                                         "FOUNDRY_AGENT_DEFAULT_INSTANCE_CLIENT_ID"),
            hosted_tenant=uuid_value(required(env, "FOUNDRY_AGENT_TENANT_ID"), "FOUNDRY_AGENT_TENANT_ID"),
            model_inference_endpoint=endpoint, board_item_limit=limit,
            model_reasoning_effort=cast(ReasoningEffort, effort))

    def authorize(self, caller: Caller) -> None:
        try:
            identities = (caller.actor, caller.tenant, caller.instance, caller.agent_user_id)
            if (any(not isinstance(value, str) or str(UUID(value)) != value.casefold() for value in identities)
                    or caller.tenant.casefold() != self.hosted_tenant
                    or not caller.conversation or len(caller.conversation) > 1024
                    or not caller.activity or len(caller.activity) > 1024
                    or any(ord(char) < 32 for char in caller.conversation + caller.activity)
                    or len({caller.actor.casefold(), caller.instance.casefold(), caller.agent_user_id.casefold()}) != 3
                    or caller.agent_user_id.casefold() == self.runtime_client_id.casefold()):
                raise ValueError("Invalid authenticated identity.")
        except (TypeError, ValueError, AttributeError) as error:
            raise PermissionError("The authenticated personal-chat identity does not match the hosted tenant.") from error
