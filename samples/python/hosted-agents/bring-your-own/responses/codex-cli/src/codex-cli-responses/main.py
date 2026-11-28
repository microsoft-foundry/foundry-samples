# Copyright (c) Microsoft. All rights reserved.

"""Codex CLI — Bring Your Own Responses agent.

Runs the OpenAI Codex CLI (`codex exec`) inside the hosted container for each
request. Codex calls a Foundry model with the agent's own managed identity
(no API key) and the final Codex message is returned through the Responses
protocol. See README.md for setup.
"""

import asyncio
import logging
import os
import shutil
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

_base_url = os.environ.get("AZURE_OPENAI_BASE_URL", "").strip()
_model = os.environ.get("AZURE_AI_MODEL_DEPLOYMENT_NAME", "").strip()
_sandbox = os.environ.get("CODEX_SANDBOX", "read-only")
_timeout = int(os.environ.get("CODEX_TIMEOUT_SECONDS", "300"))


def _prepare_codex_home() -> Path:
    """Write config.toml into CODEX_HOME, filling placeholders from env vars."""
    home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
    home.mkdir(parents=True, exist_ok=True)
    config = (_HERE / "config.toml").read_text(encoding="utf-8")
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


async def _run_codex(prompt: str) -> str:
    """Run one non-interactive Codex turn and return its final message."""
    workdir = Path(tempfile.mkdtemp(prefix="codex-"))
    last_message = workdir / "last-message.txt"
    cmd = [
        "codex",
        "exec",
        "--skip-git-repo-check",
        "--sandbox",
        _sandbox,
        "--output-last-message",
        str(last_message),
        prompt,
    ]
    env = dict(os.environ, CODEX_HOME=str(_codex_home))
    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            cwd=workdir,
            env=env,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            stdout, stderr = await asyncio.wait_for(proc.communicate(), _timeout)
        except TimeoutError:
            proc.kill()
            await proc.wait()
            logger.warning("codex exec timed out after %s s", _timeout)
            return f"Codex did not finish within {_timeout} seconds."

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
    _cancellation_signal: asyncio.Event,
):
    """Pass the user's input to Codex and return Codex's answer."""
    prompt = await context.get_input_text() or "Say hello."
    answer = await _run_codex(prompt)
    return TextResponse(context, request, text=answer)


app.run()
