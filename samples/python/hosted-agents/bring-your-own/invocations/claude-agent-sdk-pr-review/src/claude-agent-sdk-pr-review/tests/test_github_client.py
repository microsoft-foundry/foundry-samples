import httpx
import pytest

import github_client
from github_client import GitHubError, PullRequestReader, make_http_client

HEAD_SHA = "abc123"


def pr_payload(changed_files: int) -> dict:
    return {"title": "Add feature", "user": {"login": "octo"}, "state": "closed", "body": "x" * 5000,
            "base": {"ref": "main", "sha": "base1"}, "head": {"ref": "feature", "sha": HEAD_SHA},
            "changed_files": changed_files}


def file_entry(name: str, **extra) -> dict:
    return {"filename": name, "status": "modified", "additions": 1, "deletions": 0, "patch": "@@ -1 +1 @@", **extra}


class FakeGitHub:
    """Minimal GitHub REST stand-in that records every request it serves."""

    def __init__(self, files: list[dict], contents: dict[str, bytes] | None = None):
        self.files, self.contents, self.requests = files, contents or {}, []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        path = request.url.raw_path.decode().split("?")[0]
        if path == "/repos/o/r/pulls/7":
            return httpx.Response(200, json=pr_payload(len(self.files)))
        if path == "/repos/o/r/pulls/7/files":
            page, per_page = int(request.url.params["page"]), int(request.url.params["per_page"])
            return httpx.Response(200, json=self.files[(page - 1) * per_page: page * per_page])
        if path.startswith("/repos/o/r/contents/"):
            key = path.removeprefix("/repos/o/r/contents/")
            return httpx.Response(200, content=self.contents[key]) if key in self.contents else httpx.Response(404)
        return httpx.Response(404)


def reader_for(fake) -> PullRequestReader:
    return PullRequestReader(make_http_client("tkn", httpx.MockTransport(fake)), "o/r", 7)


async def test_load_summarizes_pr_and_caps_file_pagination(monkeypatch):
    monkeypatch.setattr(github_client, "MAX_FILES", 150)
    fake = FakeGitHub([file_entry(f"f{i}.py") for i in range(250)])
    reader = reader_for(fake)

    summary = await reader.load()
    await reader.load()

    assert len(summary["files"]) == 150
    assert summary["files_truncated"] is True and summary["changed_files"] == 250
    assert summary["body_truncated"] is True and len(summary["body"]) == github_client.MAX_BODY_CHARS
    assert summary["head"]["sha"] == HEAD_SHA
    assert len(fake.requests) == 3  # PR + two file pages; second load() is cached
    assert fake.requests[0].headers["Authorization"] == "Bearer tkn"


def test_tokenless_client_sends_no_authorization_header():
    assert "Authorization" not in make_http_client(None).headers


async def test_file_patch_reports_omitted_patch_and_rejects_paths_outside_pr():
    fake = FakeGitHub([file_entry("a.py"), {"filename": "logo.png", "status": "added"}])
    reader = reader_for(fake)

    assert (await reader.file_patch("a.py"))["patch"] == "@@ -1 +1 @@"
    omitted = await reader.file_patch("logo.png")
    assert omitted["patch"] is None and "omitted" in omitted["reason"]
    with pytest.raises(GitHubError) as err:
        await reader.file_patch("../secrets.py")
    assert err.value.code == "path_not_in_pull_request" and not err.value.fatal


async def test_file_at_head_encodes_path_pins_head_sha_and_caps_size(monkeypatch):
    monkeypatch.setattr(github_client, "MAX_FILE_BYTES", 10)
    name = "dir/my file#1.py"
    fake = FakeGitHub([file_entry(name)], {"dir/my%20file%231.py": b"0123456789ABCDEF"})
    reader = reader_for(fake)

    result = await reader.file_at_head(name)

    assert result == {"path": name, "content": "0123456789", "truncated": True}
    request = fake.requests[-1]
    assert request.url.params["ref"] == HEAD_SHA
    assert request.headers["Accept"] == "application/vnd.github.raw+json"


async def test_file_at_head_handles_binary_and_removed_files_without_fetching_removed():
    fake = FakeGitHub([file_entry("bin.dat"), file_entry("gone.py", status="removed")], {"bin.dat": b"ab\x00cd"})
    reader = reader_for(fake)

    assert (await reader.file_at_head("bin.dat"))["reason"] == "Binary file."
    requests_before = len(fake.requests)
    assert (await reader.file_at_head("gone.py"))["content"] is None
    assert len(fake.requests) == requests_before


@pytest.mark.parametrize(
    ("status", "headers", "code", "fatal", "reset_at"),
    [
        (403, {"x-ratelimit-remaining": "0", "x-ratelimit-reset": "1700000000"}, "github_rate_limited", True,
         "2023-11-14T22:13:20+00:00"),
        (429, {}, "github_rate_limited", True, None),
        (401, {}, "github_forbidden", True, None),
        (403, {"x-ratelimit-remaining": "12"}, "github_forbidden", True, None),
        (404, {}, "github_not_found", False, None),
        (502, {}, "github_error", False, None),
    ],
)
async def test_http_errors_map_to_github_errors(status, headers, code, fatal, reset_at):
    reader = reader_for(lambda request: httpx.Response(status, headers=headers))

    with pytest.raises(GitHubError) as err:
        await reader.load()

    assert (err.value.code, err.value.fatal, err.value.reset_at) == (code, fatal, reset_at)
