# Copyright (c) Microsoft. All rights reserved.

"""Codex CLI — Bring Your Own Responses agent.

Runs the OpenAI Codex CLI (`codex exec`) inside the hosted container for each
request. Codex calls a Foundry model with the agent's own managed identity
(no API key) and the final Codex message is returned through the Responses
protocol. See README.md for setup.
"""

import asyncio
import atexit
import json
import logging
import os
import shutil
import sys
import tempfile
from pathlib import Path

from azure.ai.agentserver.responses import (
    CreateResponse,
    ResponseContext,
    ResponsesAgentServerHost,
    TextResponse,
)

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("codex_cli_agent")

_HERE = Path(__file__).resolve().parent
_PLACEHOLDER_BASE_URL = "https://YOUR-RESOURCE.openai.azure.com/openai/v1"
_PLACEHOLDER_MODEL = "YOUR-MODEL-DEPLOYMENT"
_CONTAINER_TOKEN_COMMAND = '"python3"'
_CONTAINER_TOKEN_SCRIPT = '"/app/user_agent/get_token.py"'

_base_url = os.environ.get("AZURE_OPENAI_BASE_URL", "").strip()
_model = os.environ.get("AZURE_AI_MODEL_DEPLOYMENT_NAME", "").strip()
_sandbox = os.environ.get("CODEX_SANDBOX", "read-only")
_timeout = int(os.environ.get("CODEX_TIMEOUT_SECONDS", "300"))


def _prepare_codex_home() -> Path:
    """Write config.toml into a sample-owned Codex home, filling placeholders from env vars.

    The sample never writes to the user's own ~/.codex, so local runs keep the
    user's normal Codex settings. By default it uses a new private temporary
    folder that is removed on exit. Set CODEX_SAMPLE_HOME to choose a folder.
    """
    sample_home = os.environ.get("CODEX_SAMPLE_HOME")
    if sample_home:
        home = Path(sample_home).expanduser().resolve()
        home.mkdir(parents=True, exist_ok=True)
    else:
        home = Path(tempfile.mkdtemp(prefix="codex-home-"))
        atexit.register(shutil.rmtree, home, ignore_errors=True)
    config = (_HERE / "config.toml").read_text(encoding="utf-8")
    # Run get_token.py from this folder with this interpreter, so the token command
    # works both in the container and in local runs (JSON strings are valid TOML strings).
    config = config.replace(_CONTAINER_TOKEN_COMMAND, json.dumps(sys.executable), 1)
    config = config.replace(_CONTAINER_TOKEN_SCRIPT, json.dumps(str(_HERE / "get_token.py")), 1)
    if _base_url:
        config = config.replace(_PLACEHOLDER_BASE_URL, _base_url.rstrip("/"))
    if _model:
        config = config.replace(_PLACEHOLDER_MODEL, _model)
    if "YOUR-" in config:
        logger.warning(
            "config.toml still has placeholders; set AZURE_OPENAI_BASE_URL and "
            "AZURE_AI_MODEL_DEPLOYMENT_NAME or edit config.toml."
        )
    (home / "config.toml").write_text(config, encoding="utf-8")
    return home


_codex_home = _prepare_codex_home()

app = ResponsesAgentServerHost()


async def _run_codex(prompt: str, cancellation_signal: asyncio.Event) -> str:
    """Run one non-interactive Codex turn and return its final message."""
    workdir = Path(tempfile.mkdtemp(prefix="codex-"))
    last_message = workdir / "last-message.txt"
    cmd = [
        "codex",
        "exec",
        "--ephemeral",
        "--skip-git-repo-check",
        "--sandbox",
        _sandbox,
        "--output-last-message",
        str(last_message),
        # "-" makes Codex read the prompt from stdin, so user text such as
        # "--help" or "resume" is never parsed as CLI options or subcommands.
        "-",
    ]
    env = dict(os.environ, CODEX_HOME=str(_codex_home))
    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            cwd=workdir,
            env=env,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        communicate = asyncio.ensure_future(proc.communicate(prompt.encode("utf-8")))
        cancelled = asyncio.ensure_future(cancellation_signal.wait())
        stopped = False
        try:
            await asyncio.wait(
                {communicate, cancelled},
                timeout=_timeout,
                return_when=asyncio.FIRST_COMPLETED,
            )
        finally:
            cancelled.cancel()
            if not communicate.done():
                # Timeout, client cancel or handler task cancellation: stop Codex
                # before its working directory is removed.
                stopped = True
                proc.kill()
                await communicate

        if stopped:
            if cancellation_signal.is_set():
                logger.info("codex exec cancelled")
                return "Codex run was cancelled."
            logger.warning("codex exec timed out after %s s", _timeout)
            return f"Codex did not finish within {_timeout} seconds."

        stdout, stderr = communicate.result()
        logger.info("codex exec finished with exit code %s", proc.returncode)
        if proc.returncode == 0 and last_message.exists():
            answer = last_message.read_text(encoding="utf-8").strip()
            if answer:
                return answer
        tail = (stderr or stdout or b"").decode("utf-8", "replace")[-2000:]
        logger.warning("codex exec failed: %s", tail)
        return f"Codex exited with code {proc.returncode}.\n{tail}"
    finally:
        shutil.rmtree(workdir, ignore_errors=True)


@app.response_handler
async def handler(
    request: CreateResponse,
    context: ResponseContext,
    cancellation_signal: asyncio.Event,
):
    """Pass the user's input to Codex and return Codex's answer."""
    prompt = await context.get_input_text() or "Say hello."
    answer = await _run_codex(prompt, cancellation_signal)
    return TextResponse(context, request, text=answer)


app.run()
