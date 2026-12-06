# Coding Agent Instructions - Memory snapshot hooks with disk state (Python, Responses)

This sample is a **Microsoft Foundry hosted agent**. It is a support knowledge agent built
on the Responses protocol that shows retry-safe `before_snapshot` and `after_restore`
hooks for application-owned resources. It runs in
[Foundry Agent Service](https://learn.microsoft.com/en-us/azure/foundry/agents/concepts/hosted-agents),
which manages hosting, security, scaling, and observability so contributors can focus on
the agent logic.

## Deployment mode

- **Direct code deployment:** `codeConfiguration` declares the Python runtime and entry
  point. A Dockerfile is not required.

## Key files

- `azure.yaml` - `azd` manifest for the Foundry project, hosted agent, model deployment,
  environment variables, and deployment mode
- `src/memory-snapshot-hooks-disk-state-python-responses/main.py` - host, Responses handler,
  readiness, hook registration, and the `main()` startup/cleanup path
- `src/memory-snapshot-hooks-disk-state-python-responses/resources.py` - knowledge index, notes
  database, model clients, readiness phase, and `release_all()`
- `src/memory-snapshot-hooks-disk-state-python-responses/hooks.py` - reseed, fingerprints, the two
  hooks, telemetry flush, and error sanitization
- `src/memory-snapshot-hooks-disk-state-python-responses/knowledge.json` - support articles loaded
  during warm-up
- `src/memory-snapshot-hooks-disk-state-python-responses/pyproject.toml` and `uv.lock` - fully
  resolved Python dependencies
- `src/memory-snapshot-hooks-disk-state-python-responses/tests/` - unit tests against the real SDK
  routes (excluded from deployment by `.azdignore`)
- `README.md` - lifecycle explanation, production checklist, and run/deploy paths

Do not commit `.vscode` launch or task files generated when the Foundry Toolkit scaffolds
a local workspace.

## Memory-snapshot rules

- Hooks are single slots. Extend the existing `before_snapshot` and `after_restore`
  functions; never register a second handler.
- Do not register a shutdown handler or pre-shutdown callback. The Responses host owns
  both; cleanup runs in `main()` after `app.run()` returns.
- `reseed()` must stay the first statement of `after_restore`. Create clients only after it.
- Every new application-owned file, connection, client, or child process must be closed
  in `release_all()` and reopened in `after_restore`. Keep both paths idempotent.
- Keep `after_restore` local: no application network calls, token requests, or model calls (the best-effort telemetry flush is the only network I/O).
- Hook errors must carry only the hook, step, and exception type (`HookError`).

## Dependency workflow

Follow the shared Python Hosted Agent dependency policy at
`samples/python/hosted-agents/DEPENDENCY_POLICY.md`.

Use `pyproject.toml` and `uv.lock`. Run `uv lock` after changing dependencies and commit
the updated lock. Run the policy checker, including its `--resolve` closure check when
network access is available, before completing dependency changes.

## Runtime logging

Use the standard `logging` module for diagnostics emitted by the running hosted
agent. Prefer `logger.info()`, `logger.warning()`, and `logger.exception()` over
`print()`; Python stdout may remain buffered in hosted containers. Never log secrets,
session environment override values, or raw exception text from hooks.

## Development workflow

```bash
azd provision                              # Provision declared Azure resources, if needed
azd ai agent run                           # Run locally on http://localhost:8088
azd ai agent invoke --local "status"       # Test the local agent
azd deploy                                 # Deploy to Foundry
azd ai agent invoke "status"               # Invoke the deployed agent
azd down                                   # Remove resources created for the project
```

Run the unit tests from `src/memory-snapshot-hooks-disk-state-python-responses`:

```bash
uv sync --frozen
uv run --no-sync python -m pytest -q tests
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
- [Enable memory snapshots for hosted agents](https://learn.microsoft.com/en-us/azure/foundry/agents/how-to/use-hosted-agent-memory-snapshots)
- [Microsoft Foundry Skill](https://learn.microsoft.com/en-us/azure/foundry/how-to/develop/use-microsoft-foundry-skill)
