# Copyright (c) Microsoft. All rights reserved.

"""Support knowledge agent with production-grade memory-snapshot hooks (Responses protocol).

Warm-up runs before the port binds. ``before_snapshot`` releases application-owned
files and clients; ``after_restore`` reseeds randomness and rebuilds them.
Importing this module has no side effects. See README.md.
"""

import asyncio
import json
import os

from azure.ai.agentserver.core import AgentSessionContext
from azure.ai.agentserver.responses import CreateResponse, ResponseContext, ResponsesAgentServerHost, TextResponse
from starlette.requests import Request
from starlette.responses import JSONResponse

import hooks
from resources import Phase, Resources, is_under_home

STATUS_MARKER = "MSH-STATUS-OK"
NOTE_PREFIX = "note:"
INSTRUCTIONS = "You are a support agent. Answer only from the provided articles and keep the answer short."


def leave_home_cwd() -> None:
    """A working directory under $HOME would keep the session data disk busy during capture."""
    if is_under_home(os.getcwd()):
        os.chdir("/")


def status_text(resources: Resources) -> str:
    status = {
        "restored": resources.restore_hash is not None,
        "restore": resources.restore_hash,
        "version": os.environ.get("FOUNDRY_AGENT_VERSION"),
        "instance": resources.instance_id,
        "fingerprints": resources.fingerprints,
        "notes": resources.notes.count(),
        "snapshot_age_s": resources.snapshot_age_s,
        "log_flush_ok": resources.log_flush_ok,
    }
    return f"{json.dumps(status)}\n{STATUS_MARKER}"


async def answer(resources: Resources, question: str) -> str:
    articles = resources.knowledge.search(question)
    context = "\n\n".join(f"[{article['id']}] {article['title']}: {article['text']}" for article in articles)
    clients = resources.clients
    response = await asyncio.to_thread(
        clients.openai_client.responses.create,
        model=clients.model,
        instructions=INSTRUCTIONS,
        input=f"Articles:\n{context}\n\nQuestion: {question}",
        store=False,
    )
    if not articles:
        return response.output_text
    return f"{response.output_text}\n\n[source: {articles[0]['id']}]"


async def reply(resources: Resources, text: str) -> str:
    command = text.strip()
    if command.lower() == "status":
        return status_text(resources)
    if command.lower() == "notes":
        return "\n".join(resources.notes.texts()) or "No notes yet."
    if command.lower().startswith(NOTE_PREFIX):
        count = resources.notes.add(command[len(NOTE_PREFIX) :].strip(), resources.clock())
        return f"NOTE-SAVED {count}"
    return await answer(resources, command)


def create_app(resources: Resources) -> ResponsesAgentServerHost:
    app = ResponsesAgentServerHost()

    @app.response_handler
    async def handler(request: CreateResponse, context: ResponseContext, _cancellation_signal: asyncio.Event):
        text = await reply(resources, await context.get_input_text())
        return TextResponse(context, request, text=text)

    @app.readiness_handler
    async def readiness(_request: Request) -> JSONResponse:
        ready = resources.phase is Phase.READY
        return JSONResponse({"phase": resources.phase}, status_code=200 if ready else 503)

    @app.before_snapshot_handler
    async def before_snapshot() -> None:
        await hooks.before_snapshot(resources)

    @app.after_restore_handler
    async def after_restore(context: AgentSessionContext) -> None:
        await hooks.after_restore(resources, context)

    return app


def main() -> None:
    resources = Resources()
    app = create_app(resources)  # Build the host first: it configures telemetry.
    try:
        leave_home_cwd()
        resources.warm_up()  # Local and network-free: no token request, no model call.
        resources.phase = Phase.READY
        app.run()  # The Responses host drains in-flight requests before run() returns.
    finally:
        resources.release_all()


if __name__ == "__main__":
    main()
