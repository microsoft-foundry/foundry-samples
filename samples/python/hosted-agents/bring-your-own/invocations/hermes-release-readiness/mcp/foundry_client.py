"""Authenticated client for the Foundry Invocations protocol."""

from __future__ import annotations

import os
import re
from collections.abc import Callable
from typing import Any
from urllib.parse import quote, urlsplit

import httpx
from azure.identity.aio import DefaultAzureCredential

TOKEN_SCOPE = "https://ai.azure.com/.default"
REQUEST_ID_PATTERN = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")
MAX_INPUT_LENGTH = 18_000


class FoundryClient:
    def __init__(
        self,
        project_endpoint: str,
        agent_name: str,
        session_id: str,
        *,
        credential_factory: Callable[[], Any] = DefaultAzureCredential,
        http_client_factory: Callable[[], httpx.AsyncClient] | None = None,
    ):
        project = urlsplit(project_endpoint)
        if (
            project.scheme != "https"
            or not project.netloc
            or project.username
            or project.password
            or project.query
            or project.fragment
        ):
            raise ValueError(
                "FOUNDRY_PROJECT_ENDPOINT must be an HTTPS project URL without credentials or a query"
            )
        if not agent_name or not session_id:
            raise ValueError("FOUNDRY_AGENT_NAME and FOUNDRY_AGENT_SESSION_ID are required")
        self.endpoint = (
            f"{project_endpoint.rstrip('/')}/agents/{quote(agent_name, safe='')}"
            "/endpoint/protocols/invocations"
        )
        self.session_id = session_id
        self.credential_factory = credential_factory
        self.http_client_factory = http_client_factory or (
            lambda: httpx.AsyncClient(timeout=30)
        )

    @classmethod
    def from_environment(cls) -> FoundryClient:
        return cls(
            os.environ["FOUNDRY_PROJECT_ENDPOINT"],
            os.environ["FOUNDRY_AGENT_NAME"],
            os.environ["FOUNDRY_AGENT_SESSION_ID"],
        )

    async def _request(
        self,
        method: str,
        invocation_id: str | None = None,
        body: dict[str, str] | None = None,
    ) -> dict[str, str]:
        endpoint = self.endpoint
        if invocation_id:
            endpoint += f"/{quote(invocation_id, safe='')}"
        async with self.credential_factory() as credential:
            access_token = await credential.get_token(TOKEN_SCOPE)
            if not access_token or not access_token.token:
                raise RuntimeError("Azure authentication returned no access token")
            async with self.http_client_factory() as client:
                response = await client.request(
                    method,
                    endpoint,
                    params={
                        "api-version": "v1",
                        "agent_session_id": self.session_id,
                    },
                    headers={"authorization": f"Bearer {access_token.token}"},
                    json=body,
                )
        if response.is_error:
            raise RuntimeError(f"Foundry request failed (HTTP {response.status_code})")
        try:
            data = response.json()
        except ValueError as error:
            raise RuntimeError(
                f"Foundry returned a non-JSON response (HTTP {response.status_code})"
            ) from error
        if (
            not isinstance(data, dict)
            or data.get("status") not in {"pending", "completed", "failed"}
            or not isinstance(data.get("job_id"), str)
            or not isinstance(data.get("invocation_id"), str)
            or data.get("session_id") != self.session_id
            or (invocation_id and data.get("invocation_id") != invocation_id)
            or (
                method == "GET"
                and data.get("status") == "completed"
                and (not isinstance(data.get("draft"), str) or not data["draft"].strip())
            )
            or (
                method == "GET"
                and data.get("status") == "failed"
                and (not isinstance(data.get("error"), str) or not data["error"].strip())
            )
        ):
            raise RuntimeError("Foundry returned an invalid release-review response")
        return data

    async def submit_release_review(
        self,
        request_id: str,
        release_name: str,
        change_summary: str,
        verification_evidence: str,
        known_risks: str,
        rollback_plan: str,
    ) -> dict[str, str]:
        if not REQUEST_ID_PATTERN.fullmatch(request_id):
            raise ValueError("request_id must contain 1-128 letters, digits, '.', '_', ':' or '-'")
        values = {
            "release_name": release_name,
            "change_summary": change_summary,
            "verification_evidence": verification_evidence,
            "known_risks": known_risks,
            "rollback_plan": rollback_plan,
        }
        if any(not isinstance(value, str) for value in values.values()):
            raise ValueError("Release evidence fields must be text")
        if any(not values[field].strip() for field in ("release_name", "change_summary", "verification_evidence")):
            raise ValueError("Release name, change summary, and verification evidence are required")
        if sum(map(len, values.values())) > MAX_INPUT_LENGTH:
            raise ValueError(f"Release evidence must total at most {MAX_INPUT_LENGTH} characters")
        return await self._request("POST", body={"request_id": request_id, **values})

    async def get_release_review(self, invocation_id: str) -> dict[str, str]:
        if not invocation_id:
            raise ValueError("invocation_id is required")
        return await self._request("GET", invocation_id=invocation_id)
