# Copyright (c) Microsoft. All rights reserved.

"""Read-only GitHub REST access scoped to a single pull request."""

from datetime import UTC, datetime
from typing import Any
from urllib.parse import quote

import httpx

API_URL = "https://api.github.com"
MAX_FILES = 300
MAX_BODY_CHARS = 4_000
MAX_PATCH_CHARS = 60_000
MAX_FILE_BYTES = 100_000


class GitHubError(Exception):
    """A GitHub failure; ``fatal`` errors (auth, rate limit) end the review."""

    def __init__(self, code: str, message: str, *, fatal: bool = False, reset_at: str | None = None):
        super().__init__(message)
        self.code, self.fatal, self.reset_at = code, fatal, reset_at


def make_http_client(token: str | None, transport: httpx.AsyncBaseTransport | None = None) -> httpx.AsyncClient:
    headers = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return httpx.AsyncClient(base_url=API_URL, headers=headers, timeout=30.0, transport=transport)


def _raise_for_status(response: httpx.Response) -> None:
    if response.is_success:
        return
    remaining = response.headers.get("x-ratelimit-remaining")
    if response.status_code == 429 or (response.status_code == 403 and remaining == "0"):
        reset = response.headers.get("x-ratelimit-reset")
        reset_at = datetime.fromtimestamp(int(reset), UTC).isoformat() if reset and reset.isdigit() else None
        raise GitHubError("github_rate_limited", f"GitHub rate limit exceeded; resets at {reset_at or 'unknown'}.",
                          fatal=True, reset_at=reset_at)
    if response.status_code in (401, 403):
        raise GitHubError("github_forbidden", f"GitHub denied access (HTTP {response.status_code}).", fatal=True)
    if response.status_code == 404:
        raise GitHubError("github_not_found", "Not found, or not visible to the configured GitHub token.")
    raise GitHubError("github_error", f"GitHub returned HTTP {response.status_code}.")


class PullRequestReader:
    """Reads one pull request. File paths outside its changed-file list are rejected."""

    def __init__(self, http: httpx.AsyncClient, repository: str, pull_number: int):
        self._http, self._base = http, f"/repos/{repository}"
        self._pull_number = pull_number
        self.summary: dict[str, Any] | None = None
        self.files: dict[str, dict[str, Any]] = {}

    async def load(self) -> dict[str, Any]:
        if self.summary is not None:
            return self.summary
        response = await self._http.get(f"{self._base}/pulls/{self._pull_number}")
        _raise_for_status(response)
        pr = response.json()
        page = 1
        while len(self.files) < MAX_FILES:
            response = await self._http.get(f"{self._base}/pulls/{self._pull_number}/files",
                                            params={"per_page": 100, "page": page})
            _raise_for_status(response)
            batch = response.json()
            for item in batch[: MAX_FILES - len(self.files)]:
                self.files[item["filename"]] = item
            if len(batch) < 100:
                break
            page += 1
        body = pr.get("body") or ""
        self.summary = {
            "title": pr["title"],
            "author": (pr.get("user") or {}).get("login"),
            "state": pr["state"],
            "body": body[:MAX_BODY_CHARS],
            "body_truncated": len(body) > MAX_BODY_CHARS,
            "base": {"ref": pr["base"]["ref"], "sha": pr["base"]["sha"]},
            "head": {"ref": pr["head"]["ref"], "sha": pr["head"]["sha"]},
            "changed_files": pr.get("changed_files", len(self.files)),
            "files": [{"path": p, "status": f["status"], "additions": f.get("additions"),
                       "deletions": f.get("deletions"), "has_patch": "patch" in f} for p, f in self.files.items()],
            "files_truncated": pr.get("changed_files", 0) > len(self.files),
        }
        return self.summary

    def _require_file(self, path: str) -> dict[str, Any]:
        if path not in self.files:
            raise GitHubError("path_not_in_pull_request", f"'{path}' is not in this pull request's file list.")
        return self.files[path]

    async def file_patch(self, path: str) -> dict[str, Any]:
        await self.load()
        patch = self._require_file(path).get("patch")
        if patch is None:
            return {"path": path, "patch": None,
                    "reason": "GitHub omitted the patch (binary file or diff too large)."}
        return {"path": path, "patch": patch[:MAX_PATCH_CHARS], "truncated": len(patch) > MAX_PATCH_CHARS}

    async def file_at_head(self, path: str) -> dict[str, Any]:
        summary = await self.load()
        if self._require_file(path)["status"] == "removed":
            return {"path": path, "content": None, "reason": "File is deleted at the head commit."}
        url = f"{self._base}/contents/{quote(path, safe='/')}"
        headers = {"Accept": "application/vnd.github.raw+json"}
        async with self._http.stream("GET", url, params={"ref": summary["head"]["sha"]}, headers=headers) as response:
            if not response.is_success:
                await response.aread()
                _raise_for_status(response)
            data = bytearray()
            async for chunk in response.aiter_bytes():
                data.extend(chunk)
                if len(data) > MAX_FILE_BYTES:
                    break
        if b"\x00" in data:
            return {"path": path, "content": None, "reason": "Binary file."}
        truncated = len(data) > MAX_FILE_BYTES
        text = bytes(data[:MAX_FILE_BYTES]).decode("utf-8", errors="replace")
        return {"path": path, "content": text, "truncated": truncated}
