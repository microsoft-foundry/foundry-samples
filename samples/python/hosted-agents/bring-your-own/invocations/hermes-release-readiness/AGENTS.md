# Coding Agent Instructions - Hermes release readiness

This sample connects a local Hermes Agent to a Python Microsoft Foundry Hosted
Agent through a stdio MCP server. The hosted worker uses the Responses API to
prepare a release-evidence draft; it never approves, blocks, deploys, or rolls
back a release.

## Deployment mode

- **Direct code deployment:** `codeConfiguration` in `azure.yaml` declares the
  Python runtime and entry point. A Dockerfile is not required.

## Key files

- `azure.yaml` - Foundry project, model deployment, hosted worker, and protocol
- `src/hermes-release-readiness/main.py` - durable Invocations worker
- `src/hermes-release-readiness/pyproject.toml` and `uv.lock` - worker dependencies
- `mcp/server.py` and `mcp/foundry_client.py` - local Hermes MCP integration
- `mcp/pyproject.toml` and `mcp/uv.lock` - MCP server dependencies
- `README.md` - deployment, identity, Hermes setup, and retry guidance

## Dependency workflow

Follow `samples/python/hosted-agents/DEPENDENCY_POLICY.md` for both Python
projects. Keep each `pyproject.toml` and `uv.lock` synchronized and validate
with the repository dependency checker before changing dependencies.

## Runtime logging

Use the standard `logging` module for hosted-worker diagnostics. Do not log
release evidence, access tokens, or generated drafts.

## Development workflow

Deploy the hosted worker with `azd`; run Hermes locally with the stdio MCP
server configured as shown in `README.md`. A deployment session is shared by
the configured MCP server and is not a multi-user isolation boundary.
