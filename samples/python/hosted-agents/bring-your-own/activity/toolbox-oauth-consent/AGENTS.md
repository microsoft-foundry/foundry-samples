# Coding Agent Instructions - Activity Toolbox OAuth consent

This Microsoft Foundry hosted agent uses the Activity protocol, the M365 Agents
SDK, and Agent Framework's Foundry Toolbox client. It demonstrates explicit
OAuth consent cards for Teams and Microsoft 365 Copilot.

## Deployment mode

Direct code deployment: `azure.yaml` declares Python 3.13 and `main.py` as the
entry point. No Dockerfile is needed. Keep `PYTHONNOUSERSITE: "1"` in the
service environment.

## Key files

- `azure.yaml` - hosted agent manifest and environment variables
- `src/toolbox-oauth-consent/main.py` - request-scoped agent, Activity handlers,
  and fail-closed tool middleware
- `src/toolbox-oauth-consent/consent.py` - structured challenge parsing and cards
- `src/toolbox-oauth-consent/pyproject.toml` and `uv.lock` - runtime dependency graph
- `README.md` - setup, deployment, manual consent checks, and offline tests

Do not commit generated `.vscode` files, credentials, or signed consent URLs.

## Dependency workflow

Follow `samples/python/hosted-agents/DEPENDENCY_POLICY.md`. Use `uv==0.11.7`,
keep the project and lock synchronized, and run frozen resolution checks.

## Consent and caller identity

- Keep each Toolbox connection scoped to one incoming turn. The MCP connection
  inherits the platform caller context when it connects.
- Never substitute a developer identity when the Foundry call context is absent.
- Accept only structured MCP `-32006` / `CONSENT_REQUIRED` errors and exact
  operator-configured HTTPS consent origins.
- Put validated links in sign-in card actions, not raw error messages.
- Do not automatically replay tools after consent or treat a card click as proof
  of authorization. The user must send another message; Toolbox checks access.
- Do not add OAuth callback or token-storage code to this sample.

## Runtime logging

Use standard `logging` with deliberate sample-owned events. Do not log exception
messages, tracebacks, or signed URLs in these handlers. Dependency logs and
telemetry require their own access and retention controls.

## Development workflow

See the README for `azd` and Foundry Toolkit setup. Offline regressions live at
`.github/scripts/runtime-tests/test_activity_toolbox_consent.py` and run in the
sample's locked environment. Keep their workflow registration intact.

The shared cloud runner does not implement Activity or interactive OAuth.
Preserve the deployment skiplist entry and manual validation instructions.
Do not claim live Teams coverage from an offline regression.

## References

- [Hosted agents overview](https://learn.microsoft.com/en-us/azure/foundry/agents/concepts/hosted-agents)
- [Microsoft Foundry Skill](https://learn.microsoft.com/en-us/azure/foundry/how-to/develop/use-microsoft-foundry-skill)
