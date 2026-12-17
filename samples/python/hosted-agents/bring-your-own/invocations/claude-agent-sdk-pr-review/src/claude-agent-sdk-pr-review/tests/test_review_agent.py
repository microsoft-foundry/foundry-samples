import asyncio
import dataclasses
import json
import os

import httpx
import pytest
from claude_agent_sdk import AssistantMessage, ResultMessage, ToolUseBlock
from claude_agent_sdk._internal.transport.subprocess_cli import SubprocessCLITransport

from github_client import GitHubError, PullRequestReader
from review_agent import (
    ALLOWED_TOOLS, ReviewRequest, ReviewSession, build_options, deny_unlisted_tools, event_stream, format_sse,
    interpret, parse_request, review_events, validate_review,
)

FILES = {"app.py": {"filename": "app.py", "status": "modified", "patch": "@@"}}
SUMMARY = {"head": {"sha": "abc"}, "files": [{"path": "app.py"}], "files_truncated": False}
FINDING = {"severity": "high", "file": "app.py", "line": 3, "title": "SQL injection",
           "rationale": "User input is concatenated into SQL.", "suggested_fix": "Use parameters."}
REVIEW = {"summary": "One issue.", "verdict": "concerns", "findings": [FINDING]}


def loaded_reader() -> PullRequestReader:
    reader = PullRequestReader(httpx.AsyncClient(), "o/r", 7)
    reader.files, reader.summary = dict(FILES), dict(SUMMARY)
    return reader


def result_message(**overrides) -> ResultMessage:
    fields = {"subtype": "success", "duration_ms": 1, "duration_api_ms": 1, "is_error": False, "num_turns": 4,
              "session_id": "s", "total_cost_usd": 0.12}
    return ResultMessage(**{**fields, **overrides})


def tool_use(name: str, **args) -> AssistantMessage:
    return AssistantMessage(content=[ToolUseBlock(id="t1", name=f"mcp__review__{name}", input=args)], model="m")


async def stream(*messages):
    for message in messages:
        yield message


async def collect(events) -> list:
    return [event async for event in events]


# --- request validation ---------------------------------------------------------------------------

def test_parse_request_accepts_minimal_and_full_inputs():
    assert parse_request(b'{"repository":"psf/requests","pull_number":1}') == ReviewRequest("psf/requests", 1)
    full = parse_request(b'{"repository":"a-b/c.d_e","pull_number":2,"focus":"general"}')
    assert full == ReviewRequest("a-b/c.d_e", 2, "general")


@pytest.mark.parametrize("body", [
    b"not json", b"[]", b'{"repository":"o/r"}', b'{"repository":"o/r","pull_number":true}',
    b'{"repository":"o/r","pull_number":"7"}', b'{"repository":"o/r","pull_number":0}',
    b'{"repository":"o","pull_number":1}', b'{"repository":"o/r/x","pull_number":1}',
    b'{"repository":"o/..","pull_number":1}', b'{"repository":"o/r","pull_number":1,"focus":"style"}',
    b'{"repository":"o/r","pull_number":1,"extra":1}', b"\xff",
])
def test_parse_request_rejects_invalid_inputs(body):
    with pytest.raises(ValueError):
        parse_request(body)


# --- submit_review --------------------------------------------------------------------------------

def test_validate_review_reports_schema_and_path_errors():
    assert validate_review(REVIEW, {"app.py"}) == []
    bad = {**REVIEW, "findings": [{**FINDING, "severity": "urgent", "line": 0}]}
    assert len(validate_review(bad, {"app.py"})) == 2
    assert "not in the pull request" in validate_review(REVIEW, {"other.py"})[0]
    assert validate_review({**REVIEW, "extra": 1}, {"app.py"})


async def test_submit_returns_errors_as_tool_errors_and_accepts_only_once():
    session = ReviewSession(loaded_reader())

    rejected = await session.submit({**REVIEW, "verdict": "lgtm"})
    accepted = await session.submit(REVIEW)
    second = await session.submit({**REVIEW, "verdict": "no_issues", "findings": []})

    assert rejected["is_error"] and "verdict" in rejected["content"][0]["text"]
    assert not accepted["is_error"]
    assert second["is_error"] and session.review == REVIEW


async def test_tool_handlers_turn_github_errors_into_tool_errors_and_record_fatal_ones():
    reader = loaded_reader()
    session = ReviewSession(reader)
    tools = {t.name: t for t in session.tools()}

    outside = await tools["get_file_patch"].handler({"path": "secrets.env"})
    assert outside["is_error"] and session.fatal is None

    async def rate_limited(path):
        raise GitHubError("github_rate_limited", "limited", fatal=True, reset_at="2030-01-01T00:00:00+00:00")
    reader.file_at_head = rate_limited
    assert (await tools["get_file_at_head"].handler({"path": "app.py"}))["is_error"]
    assert session.fatal.code == "github_rate_limited"


# --- lockdown -------------------------------------------------------------------------------------

async def test_hook_allows_review_tools_and_denies_everything_else():
    assert await deny_unlisted_tools({"tool_name": "mcp__review__submit_review"}, "t", None) == {}
    for name in ("Bash", "WebFetch", "Read", "mcp__other__get_pull_request"):
        decision = (await deny_unlisted_tools({"tool_name": name}, "t", None))["hookSpecificOutput"]
        assert decision["permissionDecision"] == "deny"


def test_options_remove_builtin_tools_and_isolate_configuration():
    options = build_options(ReviewSession(loaded_reader()), model="claude-x", cwd="/work", max_turns=9)

    assert options.tools == []
    assert options.allowed_tools == ALLOWED_TOOLS and all(t.startswith("mcp__review__") for t in ALLOWED_TOOLS)
    assert list(options.mcp_servers) == ["review"] and options.strict_mcp_config is True
    assert options.permission_mode == "dontAsk"
    assert options.setting_sources == [] and options.skills == []
    assert options.disallowed_tools == [] and options.add_dirs == [] and options.plugins == []
    [matcher] = options.hooks["PreToolUse"]
    assert matcher.matcher is None and matcher.hooks == [deny_unlisted_tools] and matcher.on_failure == "block"
    assert (options.cwd, options.model, options.max_turns) == ("/work", "claude-x", 9)

    # Guard the CLI translation too, so an SDK upgrade cannot silently widen access.
    transport = SubprocessCLITransport(prompt="x", options=dataclasses.replace(options, cli_path="claude"))
    command = transport._build_command()
    assert command[command.index("--tools") + 1] == ""
    assert "--strict-mcp-config" in command and "--setting-sources=" in command
    assert command[command.index("--permission-mode") + 1] == "dontAsk"
    assert json.loads(command[command.index("--mcp-config") + 1]) == {
        "mcpServers": {"review": {"type": "sdk", "name": "review"}}}


# --- message interpretation -----------------------------------------------------------------------

async def test_interpret_emits_progress_then_review_with_meta():
    session = ReviewSession(loaded_reader())
    session.review = REVIEW

    events = await collect(interpret(stream(tool_use("get_file_patch", path="app.py"), result_message()), session))

    assert events[0] == ("progress", {"step": "tool_call", "tool": "get_file_patch", "path": "app.py"})
    kind, review = events[1]
    assert kind == "review" and review["findings"] == [FINDING]
    assert review["meta"] == {"head_sha": "abc", "files_truncated": False, "num_turns": 4, "total_cost_usd": 0.12}


async def test_interpret_errors_when_model_finishes_without_submit_review():
    events = await collect(interpret(stream(result_message(subtype="error_max_turns")), ReviewSession(loaded_reader())))
    assert events == [("error", {"code": "no_review_submitted", "subtype": "error_max_turns",
                                 "message": "The model finished without an accepted submit_review call."})]


async def test_interpret_reports_model_api_failure_separately():
    failed = result_message(is_error=True, api_error_status=401, result="API Error: 401")
    events = await collect(interpret(stream(failed), ReviewSession(loaded_reader())))
    assert events == [("error", {"code": "model_error", "status": 401,
                                 "message": "The Claude model call failed; see agent logs."})]


async def test_interpret_stops_at_first_fatal_github_error():
    session = ReviewSession(loaded_reader())
    session.fatal = GitHubError("github_rate_limited", "limited", fatal=True, reset_at="2030-01-01T00:00:00+00:00")

    events = await collect(interpret(stream(tool_use("get_pull_request"), result_message()), session))

    assert events[-1] == ("error", {"code": "github_rate_limited", "message": "limited",
                                    "rate_limit_reset": "2030-01-01T00:00:00+00:00"})


async def test_interpret_reports_stream_that_ends_without_result():
    events = await collect(interpret(stream(), ReviewSession(loaded_reader())))
    assert events == [("error", {"code": "stream_ended", "message": "The Claude session ended without a result."})]


# --- SSE stream -----------------------------------------------------------------------------------

def test_format_sse_frames_one_event():
    assert format_sse("review", {"a": 1}) == 'event: review\ndata: {"a": 1}\n\n'


async def test_event_stream_sends_heartbeat_while_idle():
    release = asyncio.Event()

    async def slow():
        await release.wait()
        yield "progress", {"step": "x"}

    frames = event_stream(slow(), heartbeat_seconds=0.01, timeout_seconds=30)
    assert await anext(frames) == ": ping\n\n"
    release.set()
    rest = [frame async for frame in frames if frame != ": ping\n\n"]
    assert rest == [format_sse("progress", {"step": "x"})]


async def test_event_stream_maps_github_errors_raised_before_the_model_starts():
    async def failing():
        raise GitHubError("github_not_found", "Not found.")
        yield  # pragma: no cover

    frames = await collect(event_stream(failing(), heartbeat_seconds=5, timeout_seconds=5))
    assert frames == [format_sse("error", {"code": "github_not_found", "message": "Not found.",
                                           "rate_limit_reset": None})]


class FakeClient:
    """Stands in for ClaudeSDKClient at its public boundary: async context manager, query, receive_response."""

    def __init__(self, options, script):
        self.options, self.script = options, script
        self.prompts, self.exited, self.cwd_was_empty = [], False, None

    async def __aenter__(self):
        self.cwd_was_empty = os.listdir(self.options.cwd) == []
        return self

    async def __aexit__(self, *exc_info):
        self.exited = True

    async def query(self, prompt):
        self.prompts.append(prompt)

    def receive_response(self):
        return self.script()


def start_review(session, script, **stream_kwargs):
    clients = []

    def client_factory(*, options):
        clients.append(FakeClient(options, script))
        return clients[-1]

    events = review_events(ReviewRequest("o/r", 7), session, client_factory, model="m", max_turns=5)
    return event_stream(events, **{"heartbeat_seconds": 5, "timeout_seconds": 5, **stream_kwargs}), clients


async def test_review_events_runs_review_in_empty_cwd_and_closes_client():
    session = ReviewSession(loaded_reader())

    async def script():
        yield tool_use("submit_review")
        await session.submit(REVIEW)
        yield result_message()

    frames, clients = start_review(session, script)
    events = await collect(frames)

    [client] = clients
    assert '"pull_request_loaded"' in events[0] and '"submit_review"' in events[1]
    assert events[-1].startswith("event: review\n")
    assert "pull request #7 in o/r" in client.prompts[0]
    assert client.cwd_was_empty and client.exited and not os.path.exists(client.options.cwd)


async def test_client_disconnect_tears_down_claude_session():
    started = asyncio.Event()

    async def script():
        started.set()
        await asyncio.Event().wait()  # model never finishes
        yield  # pragma: no cover

    frames, clients = start_review(ReviewSession(loaded_reader()), script)
    assert '"pull_request_loaded"' in await anext(frames)
    await started.wait()
    await frames.aclose()  # what Starlette does when the HTTP client goes away

    assert clients[0].exited


async def test_overall_timeout_emits_error_and_tears_down_claude_session():
    async def script():
        await asyncio.Event().wait()
        yield  # pragma: no cover

    frames, clients = start_review(ReviewSession(loaded_reader()), script, timeout_seconds=0.05)
    events = await collect(frames)

    assert events[-1] == format_sse("error", {"code": "timeout", "message": "Review exceeded 0.05s."})
    assert clients[0].exited
