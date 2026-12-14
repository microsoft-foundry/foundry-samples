"""Bounded Work IQ reads for meeting and transcript resources."""

from __future__ import annotations

import base64
import binascii
import json
import re
import uuid
from typing import Any
from urllib.parse import quote, urlencode, urlsplit

import httpx
from mcp import ClientSession, McpError
from mcp.types import TextContent

WORKIQ_ENDPOINT = "https://workiq.svc.cloud.microsoft/mcp"
WORKIQ_SCOPE = "api://workiq.svc.cloud.microsoft/WorkIQAgent.Ask"
MAX_RESPONSE_BYTES = 2_000_000
MAX_ITEMS = 100
MAX_MCP_RESPONSE_BYTES = 4_000_000
MAX_TOOL_ERROR_BYTES = 32_000
SAFE_ERROR_CODE = re.compile(r"[A-Za-z][A-Za-z0-9_.-]{0,127}")


class WorkIQError(Exception):
    def __init__(
        self, status: int, code: str, correlation_id: str | None = None,
    ) -> None:
        self.status = status
        self.code = code
        self.correlation_id = correlation_id
        super().__init__(f"Work IQ returned {status} ({code}).")


class LimitedStream(httpx.AsyncByteStream):
    def __init__(self, stream: httpx.AsyncByteStream) -> None:
        self.stream = stream

    async def __aiter__(self):
        size = 0
        async for chunk in self.stream:
            size += len(chunk)
            if size > MAX_MCP_RESPONSE_BYTES:
                raise WorkIQError(0, "ResponseTooLarge")
            yield chunk

    async def aclose(self) -> None:
        await self.stream.aclose()


async def bound_response(response: httpx.Response) -> None:
    if response.is_redirect:
        raise WorkIQError(response.status_code, "RedirectRejected")
    if response.headers.get("Content-Encoding", "identity").lower() != "identity":
        raise WorkIQError(response.status_code, "UnsupportedContentEncoding")
    response.stream = LimitedStream(response.stream)


def _segment(value: str) -> str:
    if not value.strip() or value in {".", ".."} or len(value) > 4096:
        raise ValueError("A valid resource identifier is required.")
    return quote(value, safe="")


def _safe_tool_error(
    content: list[Any], structured_content: dict[str, Any] | None,
) -> tuple[int, str, str | None]:
    payload = structured_content
    if payload is None:
        texts = [item.text for item in content if isinstance(item, TextContent)]
        if len(texts) != 1 or len(texts[0].encode()) > MAX_TOOL_ERROR_BYTES:
            return 0, "ToolError", None
        try:
            payload = json.loads(texts[0])
        except ValueError:
            return 0, "ToolError", None
    elif len(json.dumps(payload).encode()) > MAX_TOOL_ERROR_BYTES:
        return 0, "ToolError", None
    if not isinstance(payload, dict):
        return 0, "ToolError", None

    error = payload.get("error")
    details = error if isinstance(error, dict) else payload
    status = next(
        (
            value
            for source in (payload, details)
            for key in ("statusCode", "status", "httpStatusCode")
            if type(value := source.get(key)) is int
            and 100 <= value <= 599
        ),
        0,
    )
    code = next((
        value for key in ("code", "errorCode")
        if isinstance(value := details.get(key), str)
        and SAFE_ERROR_CODE.fullmatch(value)
    ), "ToolError")
    inner = details.get("innerError")
    candidates = [payload, details]
    if isinstance(inner, dict):
        candidates.append(inner)
    correlation_id = None
    for source in candidates:
        for key in ("request-id", "requestId", "correlationId", "correlation-id"):
            value = source.get(key)
            if isinstance(value, str):
                try:
                    correlation_id = str(uuid.UUID(value))
                except ValueError:
                    continue
                break
        if correlation_id:
            break
    return status, code, correlation_id


class MeetingWorkIQ:
    def __init__(self, session: ClientSession) -> None:
        self.session = session

    async def _call(self, tool: str, arguments: dict[str, Any]) -> dict[str, Any]:
        try:
            result = await self.session.call_tool(tool, arguments)
        except McpError as error:
            raise WorkIQError(0, f"MCP{error.error.code}") from None
        if result.isError:
            raise WorkIQError(*_safe_tool_error(
                result.content, result.structuredContent,
            ))
        data = result.structuredContent
        if data is None and tool == "fetch":
            texts = [item.text for item in result.content if isinstance(item, TextContent)]
            if len(texts) != 1 or len(texts[0].encode()) > MAX_RESPONSE_BYTES:
                raise WorkIQError(0, "InvalidResponse")
            try:
                data = json.loads(texts[0])
            except ValueError:
                raise WorkIQError(0, "InvalidJson") from None
        if not isinstance(data, dict):
            raise WorkIQError(0, "InvalidResponse")
        if len(json.dumps(data).encode()) > MAX_MCP_RESPONSE_BYTES:
            raise WorkIQError(0, "ResponseTooLarge")
        return data

    @staticmethod
    def _check_status(result: dict[str, Any]) -> None:
        status = result.get("statusCode")
        if type(status) is not int or not 100 <= status <= 599:
            raise WorkIQError(0, "InvalidStatus")
        if not 200 <= status < 300:
            error = result.get("error")
            code = error.get("code") if isinstance(error, dict) else "RequestFailed"
            raise WorkIQError(
                status,
                code
                if isinstance(code, str) and SAFE_ERROR_CODE.fullmatch(code)
                else "RequestFailed",
            )

    async def _get(self, path: str, params: dict[str, str] | None = None) -> dict[str, Any]:
        parsed = urlsplit(path)
        if not path.startswith("/") or path.startswith("//") or any((
            parsed.scheme, parsed.netloc, parsed.query, parsed.fragment,
        )):
            raise ValueError("Work IQ requires a relative resource path.")
        entity_url = path + ("?" + urlencode(params) if params else "")
        result = await self._call("fetch", {"entityUrls": [entity_url]})
        rows = result.get("results")
        if not isinstance(rows, list) or len(rows) != 1 or not isinstance(rows[0], dict):
            raise WorkIQError(0, "InvalidResponse")
        self._check_status(rows[0])
        data = rows[0].get("data")
        if not isinstance(data, dict) or len(json.dumps(data).encode()) > MAX_RESPONSE_BYTES:
            raise WorkIQError(200, "InvalidResponse")
        return data

    async def _list(self, path: str, params: dict[str, str]) -> dict[str, Any]:
        data = await self._get(path, {"$top": str(MAX_ITEMS), **params})
        items = data.get("value")
        if (
            not isinstance(items, list)
            or len(items) > MAX_ITEMS
            or any(not isinstance(item, dict) for item in items)
        ):
            raise WorkIQError(200, "InvalidCollection")
        return {"items": items, "has_more": bool(data.get("@odata.nextLink"))}

    async def meeting_in_chat(self, join_url: str, chat_id: str) -> dict[str, Any]:
        parsed = urlsplit(join_url)
        if parsed.scheme != "https" or parsed.hostname not in {
            "teams.microsoft.com", "teams.live.com",
        }:
            raise ValueError("A Teams HTTPS join URL is required.")
        escaped = join_url.replace("'", "''")
        result = await self._list("/me/onlineMeetings", {
            "$filter": f"JoinWebUrl eq '{escaped}'",
            "$select": "id,chatInfo,joinWebUrl",
        })
        matches = [
            item for item in result["items"]
            if isinstance(item, dict) and (item.get("chatInfo") or {}).get("threadId") == chat_id
        ]
        if result["has_more"] or len(matches) != 1 or not matches[0].get("id"):
            raise ValueError("The meeting could not be uniquely bound to this chat.")
        return matches[0]

    async def list_transcripts(
        self, meeting_id: str, *, call_id: str | None,
    ) -> dict[str, Any]:
        params = {"$select": "id,createdDateTime,endDateTime"}
        if call_id:
            escaped = call_id.replace("'", "''")
            params = {"$select": "id,callId", "$filter": f"callId eq '{escaped}'"}
        return await self._list(
            f"/me/onlineMeetings/{_segment(meeting_id)}/transcripts", params,
        )

    async def get_transcript(self, meeting_id: str, transcript_id: str) -> str:
        path = (
            f"/me/onlineMeetings/{_segment(meeting_id)}/transcripts/"
            f"{_segment(transcript_id)}/content?$format=text/vtt"
        )
        result = await self._call("fetch_blob", {"path": path})
        self._check_status(result)
        encoded, size = result.get("base64Content"), result.get("sizeBytes")
        mime = result.get("contentType")
        if (
            not isinstance(encoded, str)
            or type(size) is not int
            or not 0 <= size <= MAX_RESPONSE_BYTES
            or len(encoded) > 4 * ((MAX_RESPONSE_BYTES + 2) // 3)
            or not isinstance(mime, str)
            or mime.split(";", 1)[0].strip().lower() != "text/vtt"
        ):
            raise WorkIQError(200, "InvalidBlob")
        try:
            content = base64.b64decode(encoded, validate=True)
        except (ValueError, binascii.Error):
            raise WorkIQError(200, "InvalidBase64") from None
        if len(content) != size:
            raise WorkIQError(200, "InvalidBlobSize")
        try:
            return content.decode("utf-8-sig")
        except UnicodeDecodeError:
            raise WorkIQError(200, "InvalidTranscriptEncoding") from None
