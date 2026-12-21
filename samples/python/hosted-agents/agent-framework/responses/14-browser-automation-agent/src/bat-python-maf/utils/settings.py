from __future__ import annotations

import os
from dataclasses import dataclass
from urllib.parse import urlparse

from azure.core.credentials import AccessToken, TokenCredential

DEFAULT_AZURE_SCOPE = "https://ai.azure.com/.default"
DEFAULT_TOOLBOX_NAME = "browser-automation-tools"
_AZURE_AI_HOST_SUFFIXES = (
    ".services.ai.azure.com",
    ".openai.azure.com",
    ".cognitiveservices.azure.com",
)


@dataclass(frozen=True)
class AgentSettings:
    project_endpoint: str
    model: str
    azure_scope: str
    toolbox_name: str
    mcp_timeout_seconds: int
    verbose: bool
    azure_openai_endpoint: str | None = None


@dataclass(frozen=True)
class ScopedAzureCredential:
    credential: TokenCredential
    scope: str

    def get_token(self, *scopes: str, **kwargs: object) -> AccessToken:
        return self.credential.get_token(self.scope, **kwargs)


def is_template_placeholder(value: str) -> bool:
    stripped = value.strip()
    return (
        (stripped.startswith("{{") and stripped.endswith("}}"))
        or (stripped.startswith("${") and stripped.endswith("}"))
    )


def require_env(*names: str) -> str:
    for name in names:
        value = os.getenv(name)
        if value and not is_template_placeholder(value):
            return value
    raise RuntimeError(f"Missing required environment variable: {' or '.join(names)}")


def optional_env(*names: str) -> str | None:
    for name in names:
        value = os.getenv(name)
        if value and not is_template_placeholder(value):
            return value
    return None


def int_env(name: str, default_value: int) -> int:
    value = os.getenv(name)
    if not value or is_template_placeholder(value):
        return default_value
    return int(value)


def bool_env(name: str) -> bool:
    return os.getenv(name, "").lower() in {"1", "true", "yes"}


def normalize_foundry_project_endpoint(endpoint: str) -> str:
    normalized = endpoint.rstrip("/")
    suffix = "/openai/v1"
    if normalized.endswith(suffix):
        return normalized[: -len(suffix)]
    return normalized


def _resource_key(endpoint: str) -> str:
    host = (urlparse(endpoint).hostname or "").lower()
    for suffix in _AZURE_AI_HOST_SUFFIXES:
        if host.endswith(suffix) and len(host) > len(suffix):
            return host[: -len(suffix)]
    return host


def resolve_external_openai_endpoint(
    project_endpoint: str,
    azure_openai_endpoint: str | None = None,
) -> str | None:
    raw = (
        optional_env("AZURE_OPENAI_ENDPOINT") or ""
        if azure_openai_endpoint is None
        else azure_openai_endpoint
    ).strip()
    if not raw or is_template_placeholder(raw) or raw.startswith(("${", "{{")):
        return None
    parsed = urlparse(raw)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ValueError("AZURE_OPENAI_ENDPOINT must be a valid HTTP(S) URL.")
    if project_endpoint and _resource_key(raw) == _resource_key(project_endpoint):
        return None
    path = parsed.path.rstrip("/")
    if "/api/projects/" in path:
        path = path.split("/api/projects/", 1)[0]
    if path.endswith("/openai/v1"):
        path = path[: -len("/openai/v1")]
    return f"{parsed.scheme}://{parsed.netloc}{path}".rstrip("/")


def make_settings() -> AgentSettings:
    project_endpoint = normalize_foundry_project_endpoint(
        require_env(
            "FOUNDRY_PROJECT_ENDPOINT",
            "AZURE_FOUNDRY_PROJECT_ENDPOINT",
            "AZURE_AI_PROJECT_ENDPOINT",
        ),
    )

    return AgentSettings(
        project_endpoint=project_endpoint,
        model=require_env(
            "AZURE_AI_MODEL_DEPLOYMENT_NAME",
            "BROWSER_AGENT_MODEL",
            "AZURE_OPENAI_DEPLOYMENT_NAME",
        ),
        azure_scope=optional_env("AZURE_AI_SCOPE", "AZURE_OPENAI_SCOPE")
        or DEFAULT_AZURE_SCOPE,
        toolbox_name=DEFAULT_TOOLBOX_NAME,
        mcp_timeout_seconds=int_env("BROWSER_AGENT_MCP_TIMEOUT_SECONDS", 120),
        verbose=bool_env("BROWSER_AGENT_VERBOSE"),
        azure_openai_endpoint=resolve_external_openai_endpoint(project_endpoint),
    )
