# Copyright (c) Microsoft. All rights reserved.

"""Recognize structured Toolbox consent challenges without exposing raw errors."""

from __future__ import annotations

import json
import re
from builtins import BaseExceptionGroup
from urllib.parse import urlsplit

from mcp.shared.exceptions import McpError
from microsoft_agents.activity import Activity, Attachment


def _origin(url: object) -> str | None:
    if not isinstance(url, str) or not url:
        return None
    if any(char.isspace() or ord(char) < 32 or ord(char) == 127 for char in url):
        return None
    if "\\" in url:
        return None
    try:
        parsed = urlsplit(url)
        hostname = parsed.hostname
        if (
            parsed.scheme != "https"
            or not hostname
            or parsed.username is not None
            or parsed.password is not None
            or parsed.port not in (None, 443)
            or not re.fullmatch(r"[a-zA-Z0-9.-]+", hostname)
            or parsed.netloc.lower() not in (hostname, f"{hostname}:443")
        ):
            return None
    except ValueError:
        return None
    return f"https://{hostname}"


def parse_allowed_origins(value: str) -> frozenset[str]:
    """Require operator-configured, exact HTTPS origins; never infer trust from an error."""
    origins = set()
    for entry in value.split(","):
        entry = entry.strip()
        origin = _origin(entry)
        if origin is None:
            raise ValueError(
                "Configure OAUTH_CONSENT_ALLOWED_ORIGINS with HTTPS origins."
            )
        parsed = urlsplit(entry)
        if parsed.path not in ("", "/") or parsed.query or parsed.fragment:
            raise ValueError(
                "Consent origins must not contain paths, queries, or fragments."
            )
        origins.add(origin)
    return frozenset(origins)


def consent_urls(error: BaseException, allowed_origins: frozenset[str]) -> list[str]:
    """Find MCP -32006 challenges, including SDK wrappers and exception groups."""
    pending = [error]
    visited = set()
    urls: list[str] = []
    while pending:
        current = pending.pop()
        if id(current) in visited:
            continue
        visited.add(id(current))
        pending.extend(arg for arg in current.args if isinstance(arg, BaseException))
        if current.__cause__ is not None:
            pending.append(current.__cause__)
        elif current.__context__ is not None:
            pending.append(current.__context__)
        if isinstance(current, BaseExceptionGroup):
            pending.extend(current.exceptions)
        if not isinstance(current, McpError) or current.error.code != -32006:
            continue

        data = current.error.data
        message = current.error.message.removeprefix("Request failed (remote): ")
        candidates: list[object]
        if isinstance(data, dict) and "detail" in data:
            # An explicit but invalid detail must not fall back to the message.
            candidates = [data["detail"]]
        elif _origin(message) is not None:
            candidates = [message]
        else:
            # tools/list prefixes its JSON details with a human-readable summary.
            start = message.find("{")
            if start < 0:
                continue
            try:
                details = json.loads(message[start:])
            except json.JSONDecodeError:
                continue
            errors = details.get("errors") if isinstance(details, dict) else None
            if not isinstance(errors, list):
                continue
            candidates = []
            for item in errors:
                if not isinstance(item, dict) or item.get("type") not in (
                    "mcp",
                    "a2a_preview",
                ):
                    continue
                challenge = item.get("error")
                if (
                    isinstance(challenge, dict)
                    and challenge.get("code") == "CONSENT_REQUIRED"
                ):
                    candidates.append(challenge.get("message"))
        for url in candidates:
            if (
                isinstance(url, str)
                and _origin(url) in allowed_origins
                and url not in urls
            ):
                urls.append(url)
    return urls


def signin_activity(url: str) -> Activity:
    """Put the validated URL only in a sign-in action, never in the message text."""
    return Activity(
        type="message",
        text=(
            "This tool needs your authorization. Select Sign in to review the request. "
            "After granting access, send your original message again. "
            "If you decline or cancel, the tool remains unavailable; nothing resumes automatically."
        ),
        attachments=[
            Attachment(
                content_type="application/vnd.microsoft.card.signin",
                content={
                    "text": "Authorize access to the connected tool",
                    "buttons": [{"type": "signin", "title": "Sign in", "value": url}],
                },
            )
        ],
    )
