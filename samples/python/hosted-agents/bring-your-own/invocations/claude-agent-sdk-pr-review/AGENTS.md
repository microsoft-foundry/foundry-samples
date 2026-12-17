# Coding Agent Instructions - Claude Agent SDK PR Review

This sample is a **Microsoft Foundry hosted agent**. It is a read-only GitHub
pull-request review worker: Foundry-hosted Claude, driven by the Claude Agent SDK,
analyzes one pull request through custom in-process MCP tools and streams a validated,
structured review over the Invocations protocol. It runs in
[Foundry Agent Service](https://learn.microsoft.com/en-us/azure/foundry/agents/concepts/hosted-agents),
which manages hosting, security, scaling, and observability so contributors can focus on
the agent logic.

## Deployment mode

- **Direct code deployment:** `codeConfiguration` declares the Python runtime and entry
  point. The `Dockerfile` is kept for container builds and local parity.

## Key files

- `azure.yaml` - `azd` manifest for the Foundry project, the GitHub token connection,
  the hosted agent, and its environment variables
- `src/claude-agent-sdk-pr-review/main.py` - Invocations host, startup configuration,
  and the HTTP handler
- `src/claude-agent-sdk-pr-review/review_agent.py` - request validation, MCP tools,
  tool lockdown options, message interpretation, and the SSE stream
- `src/claude-agent-sdk-pr-review/github_client.py` - read-only, size-capped GitHub
  REST access scoped to one pull request
- `src/claude-agent-sdk-pr-review/tests/` - pytest suite (run with
  `uv run --frozen python -m pytest -q`)
- `src/claude-agent-sdk-pr-review/pyproject.toml` and `uv.lock` - fully resolved Python
  runtime dependencies
- `README.md` - prerequisites, security model, and supported run, test, and deployment
  paths

Do not commit `.vscode` launch or task files generated when the Foundry Toolkit
scaffolds a local workspace.

## Security invariants

Keep these properties when changing the sample; `tests/test_review_agent.py` asserts them:

- Built-in Claude Code tools are removed with `tools=[]`. `allowed_tools` only
  pre-approves tools; it does not remove any.
- `permission_mode="dontAsk"`, `strict_mcp_config=True`, `setting_sources=[]`,
  `skills=[]`, an empty temporary `cwd`, and a `PreToolUse` hook that denies every tool
  outside `mcp__review__*`.
- `GITHUB_TOKEN` is removed from `os.environ` at startup so the Claude CLI subprocess
  never inherits it.
- Every file path a tool accepts must be in the pull request's changed-file list.

## Dependency workflow

Follow the shared Python Hosted Agent dependency policy at
`samples/python/hosted-agents/DEPENDENCY_POLICY.md`.

Use `pyproject.toml` and `uv.lock`. Update the lock whenever a dependency input changes,
then run the policy checker, including its `--resolve` closure check when network access
is available. When upgrading `claude-agent-sdk`, re-verify the lockdown options against
the installed SDK source and keep the options test passing.

## Runtime logging

Use the standard `logging` module for diagnostics emitted by the running hosted agent.
Never log the GitHub token or raw pull-request content.

## Development workflow

```bash
azd provision                              # Provision the project and GitHub connection
azd ai agent run                           # Run locally on http://localhost:8088
azd ai agent invoke --local '{"repository":"psf/requests","pull_number":6963}'
azd deploy                                 # Deploy to Foundry
azd ai agent invoke '{"repository":"psf/requests","pull_number":6963}'
azd down                                   # Remove resources created for the project
```

## Microsoft Foundry Skill

Install the **Microsoft Foundry Skill** for guided deployment, evaluation, and
troubleshooting workflows.

Direct install (preferred, works with any coding agent):

```bash
npx skills add https://github.com/microsoft/azure-skills --skill microsoft-foundry
```

Or install the Azure Skills Plugin:

- **Copilot CLI**: `/plugin marketplace add microsoft/azure-skills` then
  `/plugin install azure@azure-skills`
- **Claude Code**: `/plugin install azure@claude-plugins-official`

Then ask naturally, for example:
`Use the Microsoft Foundry Skill to deploy this agent.`

## References

- [Hosted agents overview](https://learn.microsoft.com/en-us/azure/foundry/agents/concepts/hosted-agents)
- [Microsoft Foundry Skill](https://learn.microsoft.com/en-us/azure/foundry/how-to/develop/use-microsoft-foundry-skill)
