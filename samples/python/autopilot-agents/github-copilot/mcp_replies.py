"""Summarize MCP results with safe links for Copilot and Teams replies."""

import json
import re
from collections.abc import Iterator
from urllib.parse import urlsplit

from mcp.types import (
    AudioContent,
    CallToolResult,
    EmbeddedResource,
    ImageContent,
    ResourceLink,
    TextContent,
    TextResourceContents,
)


def _text_payload(text: str) -> object:
    text = text.strip()
    if not text or text.casefold().startswith("correlationid:"):
        return None
    try:
        return json.loads(text)
    except (ValueError, RecursionError):
        return None if text.startswith(("{", '[{', '["')) else text


def _payloads(result: CallToolResult) -> Iterator[object]:
    if result.structuredContent is not None:
        yield result.structuredContent
    for block in result.content:
        if isinstance(block, TextContent):
            yield _text_payload(block.text)
        elif isinstance(block, ResourceLink):
            yield {"title": block.title or block.name, "webUrl": str(block.uri)}
        elif isinstance(block, EmbeddedResource):
            if isinstance(block.resource, TextResourceContents):
                yield _text_payload(block.resource.text)
            else:
                yield "The tool returned a file that this sample cannot preview in Teams."
        elif isinstance(block, (ImageContent, AudioContent)):
            yield f"The tool returned {block.type} content that this sample cannot preview in Teams."


def _web_url(value: object) -> str | None:
    if not isinstance(value, str) or len(value) > 2048 or re.search(r'["\\<>\s\x00-\x1f\x7f]', value):
        return None
    try:
        url = urlsplit(value)
        if url.scheme == "https" and url.hostname and url.username is None and url.port != 0:
            return value
    except ValueError:
        pass
    return None


def _excerpt(value: object, limit: int = 300) -> str:
    if not isinstance(value, (str, bool, int, float)):
        return ""
    text = " ".join(str(value).split())
    if len(text) > limit:
        text = f"{text[:limit - 3]}..."
    return re.sub(r"([\\`*_\[\]<>&~])", r"\\\1", text)


def _rows(payload: object, depth: int = 0) -> Iterator[str]:
    if depth == 5:
        return
    if isinstance(payload, list):
        if not payload:
            yield "No results returned."
        for item in payload:
            yield from _rows(item, depth + 1)
        return
    if not isinstance(payload, dict):
        if link := _web_url(payload):
            yield f"[Open result](<{link}>)"
        elif text := _excerpt(payload):
            yield text
        return

    fields = {key.casefold(): value for key, value in payload.items()}
    for key in ("name", "displayname", "title", "subject", "filename"):
        if label := _excerpt(fields.get(key), 120):
            break
    for key in ("weburl", "weblink", "html_url"):
        if link := _web_url(fields.get(key)):
            break
    links = fields.get("_links")
    web = links.get("web") if isinstance(links, dict) else None
    if not link and isinstance(web, dict):
        link = _web_url(web.get("href"))
    if link:
        yield f"[{label or 'Open result'}](<{link}>)"
    elif label:
        yield label

    for key in ("status", "state", "message", "summary", "text", "bodypreview"):
        if text := _excerpt(fields.get(key)):
            yield f"{key.capitalize()}: {text}" if key in ("status", "state") else text
    error = fields.get("error")
    if isinstance(error, dict):
        error = error.get("message") or error.get("code")
    if text := _excerpt(error):
        yield f"Error: {text}"

    for key in ("value", "items", "results", "data", "result", "driveitem", "content", "values"):
        if key in fields:
            yield from _rows(fields[key], depth + 1)
    if fields.get("nextpagecursor") or fields.get("@odata.nextlink"):
        yield "More results are available; only this page was returned."


def _word_reply(payloads: Iterator[object]) -> str:
    has_file = False
    for payload in payloads:
        if not isinstance(payload, dict):
            continue
        item = payload.get("driveItem", payload)
        if not isinstance(item, dict):
            continue
        item_id = item.get("Id") or item.get("id")
        has_file = has_file or (isinstance(item_id, str) and bool(item_id.strip()))
        if link := _web_url(item.get("WebUrl")) or _web_url(item.get("webUrl")):
            return f"Created the document in the agent's OneDrive. [Open in Word](<{link}>)."
    if has_file:
        return "Word created the document but did not return a usable link. Check the agent's OneDrive."
    return "Word did not confirm a file or return a link. Check the agent's OneDrive before retrying."


def format_mcp_reply(result: CallToolResult, *, word_creation: bool = False) -> str:
    payloads = _payloads(result)
    if word_creation:
        return _word_reply(payloads)

    lines = ["**MCP result**", ""]
    seen = set()
    rows = (row for payload in payloads for row in _rows(payload))
    for row in rows:
        if row in seen:
            continue
        line = f"- {row}"
        if len(seen) == 8 or sum(len(entry) + 1 for entry in lines) + len(line) > 2900:
            lines.append("- Additional results omitted.")
            break
        seen.add(row)
        lines.append(line)
    if not seen:
        return "The tool returned no displayable details. Check the target before retrying."
    return "\n".join(lines)
