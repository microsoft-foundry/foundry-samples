# Copyright (c) Microsoft. All rights reserved.

"""Read-only GitHub pull-request review worker hosted with the Invocations protocol."""

import logging
import os
from contextlib import aclosing
from urllib.parse import urlparse

from azure.ai.agentserver.invocations import InvocationAgentServerHost
from claude_agent_sdk import ClaudeSDKClient
from starlette.requests import Request
from starlette.responses import JSONResponse, Response, StreamingResponse

from github_client import PullRequestReader, make_http_client
from review_agent import ReviewSession, event_stream, parse_request, review_events

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("pr_review")

# Read the token once, then remove it so the Claude CLI subprocess (which inherits
# os.environ) can never see it. Only the in-process GitHub client holds it.
GITHUB_TOKEN = os.environ.pop("GITHUB_TOKEN", None) or None
if not GITHUB_TOKEN:
    logger.warning("GITHUB_TOKEN is not set; using unauthenticated GitHub requests (60/hour per IP).")

if "ANTHROPIC_FOUNDRY_BASE_URL" not in os.environ:
    resource_name = urlparse(os.environ["FOUNDRY_PROJECT_ENDPOINT"]).netloc.split(".")[0]
    os.environ["ANTHROPIC_FOUNDRY_BASE_URL"] = f"https://{resource_name}.services.ai.azure.com/anthropic"

MODEL = os.environ["ANTHROPIC_MODEL"]
MAX_TURNS = int(os.environ.get("REVIEW_MAX_TURNS", "30"))
TIMEOUT_SECONDS = float(os.environ.get("REVIEW_TIMEOUT_SECONDS", "600"))
HEARTBEAT_SECONDS = 15.0

app = InvocationAgentServerHost()


@app.invoke_handler
async def handle_invoke(request: Request) -> Response:
    try:
        review_request = parse_request(await request.body())
    except ValueError as exc:
        return JSONResponse({"error": {"code": "invalid_request", "message": str(exc)}}, status_code=400)

    async def events():
        async with make_http_client(GITHUB_TOKEN) as http:
            reader = PullRequestReader(http, review_request.repository, review_request.pull_number)
            review = review_events(review_request, ReviewSession(reader), ClaudeSDKClient,
                                   model=MODEL, max_turns=MAX_TURNS)
            async with aclosing(review):
                async for event in review:
                    yield event

    return StreamingResponse(
        event_stream(events(), heartbeat_seconds=HEARTBEAT_SECONDS, timeout_seconds=TIMEOUT_SECONDS),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


if __name__ == "__main__":
    app.run()
