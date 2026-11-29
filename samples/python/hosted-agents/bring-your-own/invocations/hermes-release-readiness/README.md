# Hermes release readiness with Foundry Hosted Agents

Connect Hermes Agent to a Microsoft Foundry Hosted Agent through a local
stdio MCP server. Hermes submits release evidence, receives an asynchronous
job handle, and retrieves a concise draft for a person to review. The worker
uses the Responses API; it does not approve or block a release, deploy code,
or run rollback actions.

## How it works

The sample has two separately authenticated hops:

1. Hermes starts `mcp/server.py` as a local stdio process. The MCP server uses
   `DefaultAzureCredential` in the Hermes process to call the Foundry
   Invocations endpoint.
2. The hosted worker uses its Foundry runtime identity to call the configured
   model deployment through the Responses API.

The worker stores an idempotent job and a mapping from each Foundry
`invocation_id` to its internal `job_id`. The MCP server returns the platform
invocation ID; use that ID with the status tool. A job ID is not an invocation
ID.

## Prerequisites

- An existing Foundry project with the `gpt-6-sol` model deployment.
- Access for the identity running Hermes to invoke the hosted agent, and
  project/model access for the hosted worker identity.
- Azure CLI (`az`), Azure Developer CLI (`azd`) 1.35.0 or later with the
  `microsoft.foundry` extension, and access to the project. Sign in with
  `az login` and `azd auth login`.
- Hermes Agent with native MCP support, Python 3.12 or later, and
  [uv](https://docs.astral.sh/uv/).

Install the Foundry extension if needed:

```bash
azd ext install microsoft.foundry
```

## Deploy the worker

From this directory, create an `azd` environment and point it at your existing
Foundry project. Set the project endpoint in both variables as shown:

```bash
azd env new hermes-release-readiness
azd env set AZURE_SUBSCRIPTION_ID "<subscription-id>"
azd env set AZURE_LOCATION "<foundry-project-region>"
azd env set AZURE_AI_PROJECT_ID "<foundry-project-resource-id>"
azd env set FOUNDRY_PROJECT_ENDPOINT "https://<resource>.services.ai.azure.com/api/projects/<project>"
azd env set AZURE_AI_PROJECT_ENDPOINT "https://<resource>.services.ai.azure.com/api/projects/<project>"
azd env set AZURE_AI_MODEL_DEPLOYMENT_NAME "gpt-6-sol"
azd deploy
```

The subscription ID, project region, and project ARM resource ID are required
deployment metadata; the project endpoint alone does not provide them. Copy
these values from **Manage** > **Project details** in the Foundry portal.

The manifest uses direct code deployment and declares a `gpt-6-sol`
deployment for project provisioning. If you already provisioned the project
and deployment, deploy the agent without reprovisioning Azure resources.

Create a stable hosted session for this Hermes MCP configuration:

```bash
azd ai agent sessions create hermes-release-readiness \
  --session-id "hermes-release-readiness-session"
```

Keep the session ID stable for retries and status checks. If the hosted
session expires, create a new one and update the Hermes configuration.

## Configure Hermes

Install the MCP server's locked dependencies:

```bash
uv sync --frozen --directory mcp
```

Copy `mcp/hermes-config.example.yaml` into `~/.hermes/config.yaml`, merge it
with your existing settings, and replace the absolute sample path and
project/session values. The `mcp_servers` key is the Hermes stdio MCP
configuration format; Hermes discovers the server's tools when it starts.
See the [Hermes MCP guide](https://hermesagent.nousresearch.com/docs/user-guide/features/mcp).

```yaml
mcp_servers:
  foundry_release_readiness:
    command: "uv"
    args:
      - "run"
      - "--frozen"
      - "--directory"
      - "/absolute/path/to/hermes-release-readiness/mcp"
      - "python"
      - "server.py"
    env:
      FOUNDRY_PROJECT_ENDPOINT: "https://<resource>.services.ai.azure.com/api/projects/<project>"
      FOUNDRY_AGENT_NAME: "hermes-release-readiness"
      FOUNDRY_AGENT_SESSION_ID: "hermes-release-readiness-session"
```

The caller's Azure identity must be available to the process running Hermes;
for local development, sign in with `az login`. Do not put access tokens in
the YAML configuration. Restart Hermes and confirm it discovers
`mcp_foundry_release_readiness_submit_release_review` and
`mcp_foundry_release_readiness_get_release_review`.

## Try it

Ask Hermes to submit the following evidence using
`mcp_foundry_release_readiness_submit_release_review`:

```text
request_id: release-42-rev1
release_name: checkout-api 4.2
change_summary: Moves checkout traffic to the new payment adapter.
verification_evidence: Unit tests pass; canary p95 is 240 ms.
known_risks: Rollback ownership is not confirmed.
rollback_plan: Restore the previous adapter routing if error rate exceeds 2%.
```

The tool returns a status, a `job_id`, and a Foundry `invocation_id`. If the
status is `pending`, call
`mcp_foundry_release_readiness_get_release_review` with that invocation ID.
Continue checking while pending. A completed response contains a draft headed
**Draft for human review - not an approval.** Review the evidence and
recommendations yourself; this sample intentionally provides no release
decision.

## Retry and isolation considerations

- `request_id` identifies one release-evidence snapshot. Repeating the same ID
  and evidence returns the same job; different evidence with the same ID is
  rejected with HTTP 409. Use a new ID for a revised snapshot.
- Repeated submissions can receive different platform invocation IDs. Use the
  ID from the specific submission whose result you are retrieving.
- A worker restart can repeat an interrupted model call, so this is not an
  exactly-once execution guarantee. Pending work is reconciled as failed after
  its three-minute job budget; late model output is not accepted.
- The MCP configuration uses one shared caller identity and one stable hosted
  session. It is suitable for a private, single-user Hermes installation, not
  for isolating multiple Hermes users or tenants. Use separate deployments,
  credentials, and sessions when separate security boundaries are required.
- Release evidence is untrusted input. The worker does not fetch external
  release data or perform operational actions.

## Local checks

```bash
uv sync --frozen --directory src/hermes-release-readiness
uv run --frozen --directory src/hermes-release-readiness python -m pytest -q

uv sync --frozen --directory mcp
uv run --frozen --directory mcp python -m pytest -q
```

The MCP test reads the example Hermes configuration, starts its configured
stdio server, and checks tool discovery. The cloud contract separately
requires a completed draft from the hosted Invocations worker; it does not
claim that Hermes itself was run in the cloud test.
