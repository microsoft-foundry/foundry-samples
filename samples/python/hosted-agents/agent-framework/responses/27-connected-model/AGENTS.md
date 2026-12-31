# Coding Agent Instructions - Connected model (bring your own model)

This sample is a **Microsoft Foundry hosted agent**. It's a Microsoft Agent Framework agent, served over the
Responses protocol, that uses a model behind the customer's own gateway through a `ModelGateway` project connection
(`<connection-name>/<model-name>`). It runs in
[Foundry Agent Service](https://learn.microsoft.com/en-us/azure/foundry/agents/concepts/hosted-agents),
which manages hosting, security, scaling, and observability so contributors can focus on
the agent logic.

## Deployment mode

- **Direct code deployment:** `codeConfiguration` declares the Python runtime and entry
  point. The Dockerfile is used only if you choose container deployment.

## Key files

- `azure.yaml` - `azd` manifest for the Foundry project, the `byom-gateway` connection, the hosted agent, its
  environment variables, and deployment mode
- `src/agent-framework-connected-model-responses/main.py` - agent implementation, the `get_order_status` tool, and
  server entry point
- `src/agent-framework-connected-model-responses/pyproject.toml` and `uv.lock` - fully resolved Python runtime
  dependencies
- `src/agent-framework-connected-model-responses/Dockerfile` - container definition for container deployment
- `README.md` - prerequisites and supported local run, test, and deployment paths

Do not commit `.vscode` launch or task files generated when the Foundry Toolkit scaffolds a local workspace.

## Connection and model

- The agent's model is `AZURE_AI_MODEL_DEPLOYMENT_NAME`, set in `azure.yaml` to
  `byom-gateway/${MODEL_GATEWAY_MODEL_NAME}`. Keep the `<connection-name>/<model-name>` form.
- The `byom-gateway` service is an `azure.ai.connection`. Its `target`, `credentials`, and `metadata` values come from
  the service `env` map. Never put a key in `azure.yaml`.
- Keep the agent's `uses` list pointing at the connection service so the connection deploys first.

## Dependency workflow

Follow the shared Python Hosted Agent dependency policy at
`samples/python/hosted-agents/DEPENDENCY_POLICY.md`.

Use `pyproject.toml` and `uv.lock`. The lock must pin the complete direct and transitive runtime graph. Update it
whenever a dependency input changes, and run the policy checker, including its `--resolve` closure check when network
access is available, before completing dependency changes.

## Runtime logging

Use the standard `logging` module for diagnostics emitted by the running hosted
agent. Prefer `logger.info()`, `logger.warning()`, and `logger.exception()` over
`print()` when output must be observable while the long-running process remains
alive; Python stdout may remain buffered in hosted containers.

## Development workflow

The **Azure Developer CLI (`azd`)** manages the hosted-agent lifecycle. From an
initialized agent project, after setting the gateway values with `azd env set`:

```bash
azd deploy byom-gateway                    # Create or update the connection
azd ai agent run                           # Run locally on http://localhost:8088
azd ai agent invoke --local "your message" # Test the local agent
azd deploy                                 # Deploy the connection and the agent to Foundry
azd ai agent invoke "your message"         # Invoke the deployed agent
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
- [Bring your own model to Foundry Agent Service](https://learn.microsoft.com/azure/foundry/agents/how-to/ai-gateway)
- [Microsoft Foundry Skill](https://learn.microsoft.com/en-us/azure/foundry/how-to/develop/use-microsoft-foundry-skill)
