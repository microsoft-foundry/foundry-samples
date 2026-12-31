# What this sample demonstrates

A Python **hosted Activity agent** that turns Foundry Toolbox OAuth consent
challenges into **sign-in cards** in Teams or Microsoft 365 Copilot, instead of
sending the raw `CONSENT_REQUIRED` exception to the user.

This is agent-side consent handling. The Activity host delivers activities; it
does not run the Responses host's OAuth-consent translation for this application.

## How it works

1. The Activity host receives a message and establishes the Foundry caller context.
2. The handler creates a fresh `FoundryToolbox` and Agent Framework agent for that
   turn. The Toolbox client forwards the platform call ID with its authenticated
   requests so Foundry can resolve the invoking user.
3. If tool discovery or execution raises a structured MCP consent challenge, the
   handler validates the link against an operator-configured origin allowlist.
4. The handler sends an `application/vnd.microsoft.card.signin` attachment with a
   `signin` action. It does not expose the raw exception as chat text.
5. After completing the provider's authorization page, the user **sends the
   original message again**. A new Toolbox connection checks their access.

See [main.py](src/toolbox-oauth-consent/main.py) and
[consent.py](src/toolbox-oauth-consent/consent.py).

Function middleware prevents ordinary tool exceptions from being converted into
model-visible error results. The framework may make a final provider request to
close an aborted tool turn; the middleware does not give it the raw challenge.

The parser recognizes MCP and Work IQ (`a2a_preview`) discovery consent errors,
plus MCP `-32006` execution errors with a consent URL in `data.detail` or directly
in the message. An explicit `data.detail` takes precedence; an invalid detail
does not fall back to the message. All forms use the same origin allowlist.

**No automatic resume:** this sample stores no pending prompts, access tokens, or
consent URLs. It does not implement a sign-in callback. Declining or closing the
authorization page does not send an approval/denial event to this application.
The tool remains unavailable until authorization succeeds. This OAuth flow is
different from per-tool-call MCP approval prompts.

Follow the shared [Python startup configuration](../../../README.md#python-startup-configuration)
and [dependency policy](../../../DEPENDENCY_POLICY.md).

## Prerequisites

1. **Python 3.13** and **uv 0.11.7**.
2. A Foundry project enabled for hosted agents, with a supported model deployment.
3. An existing **Foundry Toolbox with a user OAuth connection**, such as GitHub
   managed OAuth or Work IQ. Configure it in the Foundry portal. An API key,
   personal access token, or agent-only connection does not exercise user consent.
   For this sample, expose **read-only tools only**; a model instruction alone is
   not an authorization boundary.
4. Permission to deploy/publish a hosted agent and grant the agent identity access
   to the project/Toolbox. The hosting identity needs Foundry data-plane access;
   user consent does not replace project RBAC.
5. Permission to use the published agent in Teams or Microsoft 365 Copilot in the
   same Entra tenant, including any tenant app or connector consent policies.

### Configuration

| Variable | Value |
| --- | --- |
| `FOUNDRY_PROJECT_ENDPOINT` | Your Foundry project's endpoint. |
| `AZURE_AI_MODEL_DEPLOYMENT_NAME` | An existing model deployment name. |
| `TOOLBOX_ENDPOINT` | The existing Toolbox's MCP endpoint copied from Foundry. |
| `OAUTH_CONSENT_ALLOWED_ORIGINS` | Comma-separated, exact HTTPS origins for the trusted consent service. No paths, wildcards, or query strings. |

Confirm the consent service's exact origin with the connection/service owner.
For example, the service may use a regional host under `consent.azure-apim.net`.
Do not allow every subdomain or trust a hostname just because it appeared in an
exception. Only the original, validated URL is placed in the card action; its
query parameters may contain sensitive, short-lived state.

## Option 1: Azure Developer CLI (`azd`)

### Prerequisites

Install [azd 1.27.1 or later](https://learn.microsoft.com/en-us/azure/developer/azure-developer-cli/install-azd),
the Foundry extension, and sign in:

```powershell
azd ext install microsoft.foundry
azd auth login
```

The manifest requires `azure.ai.agents` 1.0.0-beta.9 or later for its service
environment map.

### Initialize the agent project

From a clone of this repository, open this sample directory:

```powershell
Set-Location samples\python\hosted-agents\bring-your-own\activity\toolbox-oauth-consent
azd ai agent init -m azure.yaml
```

Select the existing project containing your model and Toolbox. Pick a unique
agent name during setup; Azure Bot names must also be unique. If you edit the
manifest name, keep the agent service key and its `name` consistent.

Set the four configuration values in the initialized environment:

```powershell
azd env set FOUNDRY_PROJECT_ENDPOINT "<project-endpoint>"
azd env set AZURE_AI_MODEL_DEPLOYMENT_NAME "<model-deployment>"
azd env set TOOLBOX_ENDPOINT "<toolbox-mcp-endpoint>"
azd env set OAUTH_CONSENT_ALLOWED_ORIGINS "https://<trusted-consent-host>"
```

This sample reuses existing resources; it does not provision an OAuth connection
or a Toolbox. If you create a new project with `azd provision`, configure those
dependencies and model deployment before running the agent.

### Run the agent locally

```powershell
azd ai agent run
```

The Activity host listens on port 8088. A synthetic local turn without a Foundry
call ID returns a caller-context warning and does not call the Toolbox. Local
startup and offline tests are useful, but they do **not** prove delegated OAuth.
Do not inject another user's call ID or bearer token to bypass this check.

### Deploy to Foundry

```powershell
azd deploy
```

The manifest uses direct code deployment with the committed `pyproject.toml` and
`uv.lock`. No Dockerfile is required. See the
[hosted-agent deployment guide](https://learn.microsoft.com/en-us/azure/foundry/agents/how-to/deploy-hosted-agent).

### Invoke the deployed agent

Publish the deployed agent from Foundry using the portal's Teams/Microsoft 365
Copilot flow and RBAC settings for your intended users. Complete any generated
`TEAMS_APP_SETUP.md` instructions and tenant app approval requirements. Open the
published agent as an authorized test user, then follow the manual checks below.

Use the real published channel, not `azd ai agent invoke`'s Responses path, for
end-to-end consent verification.

## Option 2: VS Code (Foundry Toolkit)

Install the [Foundry Toolkit](https://marketplace.visualstudio.com/items?itemName=ms-windows-ai-studio.windows-ai-studio),
Python extension, Azure CLI, and uv 0.11.7, then run `az login`.

Open this sample folder. In the runtime directory, install frozen dependencies:

```powershell
Set-Location src\toolbox-oauth-consent
uv sync --frozen
```

Configure the four environment variables in the Toolkit's generated local
environment, or set them in the terminal before running `uv run --no-sync python main.py`.
Toolkit-generated F5 configuration may be used for local startup/debugging; do
not commit generated `.vscode` files. Local tools cannot simulate a real user's
Foundry caller context or consent grant.

Run **Foundry Toolkit: Deploy Hosted Agent**, select this sample's `azure.yaml`
and the existing project, and choose **Code** deployment. After deployment,
publish through Foundry and test in Teams/Copilot as described above.

## Manual consent checks

Use a test user who does not already have a grant for the connection. Ask for
a read-only operation supported by your configured Toolbox, for example:

> Use GitHub MCP to read README.md from github/docs on the main branch.
> Return the actual tool result; do not invent information.

| Check | Expected outcome |
| --- | --- |
| Fresh user, consent needed | Sign-in card appears, not raw `CONSENT_REQUIRED` text. |
| Decline/cancel in the authorization page | No automatic retry or claim of success. Resending the request still requires consent. |
| Complete authorization, then resend | The tool executes with that user's grant and returns its real result. |
| A different user without a grant | Their own consent challenge; no reuse of the first user's authorization. |
| Unknown origin or malformed challenge | Generic failure message, no untrusted sign-in action. |

Do not remove real users' grants to test. Use a dedicated test identity and
coordinate any revocation with the connection owner.

## Offline regression tests

From the repository root, after syncing the sample's dependencies:

```powershell
uv run --no-sync --project samples\python\hosted-agents\bring-your-own\activity\toolbox-oauth-consent\src\toolbox-oauth-consent python samples\python\hosted-agents\bring-your-own\activity\toolbox-oauth-consent\tests\test_activity_toolbox_consent.py
```

These tests exercise the real parser, card payload, handler, MCP discovery over
a mocked HTTP transport, per-turn call-ID forwarding/cleanup, and Agent
Framework's tool-error middleware. They do not authenticate to Azure, render a
real Teams card, or establish that a provider granted consent.

A public behavior contract is registered under
`.azure-pipelines/hosted-agent-tests/python/bring-your-own/activity/toolbox-oauth-consent/`.
The shared cloud runner has no Activity/interactive-OAuth client, so this sample
is explicitly deployment-skiplisted. Schema validation is available; Activity
protocol planning and live execution require a dedicated harness/manual checks,
not substituting a Responses or Invocations plan.

## Troubleshooting

- **No card appears:** the user may already have consent, or the connection may
  use an app identity/key instead of user OAuth.
- **Generic failure instead of a card:** verify the connection, agent identity,
  RBAC, and exact trusted consent origin. Do not broaden the allowlist based on
  arbitrary exception text.
- **Card appears again after authorization:** resend the request and verify the
  browser used the intended account/tenant. Tenant policies or a missing grant
  may still block access.
- **Caller-context warning:** use the published Teams/Copilot agent, not a local
  request without platform caller context.
- **Diagnostics:** sample-owned handlers log event names/error types, not raw
  challenges. SDK logs and OpenTelemetry may still capture exception details;
  protect those diagnostic stores and review their content/retention settings.
  Never paste signed consent URLs into public issues.

## Next steps

- [Minimal Activity echo agent](../echo/)
- [Responses-based Foundry Toolbox agent](../../../agent-framework/responses/04-foundry-toolbox/)
- [Hosted agents overview](https://learn.microsoft.com/en-us/azure/foundry/agents/concepts/hosted-agents)
