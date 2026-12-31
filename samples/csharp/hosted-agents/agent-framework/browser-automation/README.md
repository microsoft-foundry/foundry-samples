# Browser Automation Agent (C#, Agent Framework)

This sample hosts a C# Agent Framework agent over the Responses protocol and gives it the GA Azure Playwright browser tools through a Foundry Toolbox MCP connection.

## What this sample demonstrates

- Runtime browser-tool discovery through Foundry Toolbox MCP
- Browser-session reuse through `browserSessionId`
- Exact live-view URL delivery outside model-generated text
- Browser lifecycle, scraping, and form-filling guidance through prompts and skills
- Automated Playwright workspace, connection, toolbox, and RBAC setup
- Workspace capability status and optional browser profile, proxy, secret-store, and recording selection

No browser tool schema is hardcoded in the application, and no local browser CLI or CDP attachment is required.

## How it works

1. Deployment hooks provision or reuse an Azure Playwright workspace.
2. The hooks create a Foundry project connection targeting the workspace's GA MCP endpoint and publish a Toolbox with a `browser_automation` tool.
3. `AddFoundryToolboxes` discovers the browser tools at runtime.
4. The model uses the discovered create-session tool and passes its `browserSessionId` to subsequent browser calls.
5. Middleware removes `liveViewUrl` from model-visible tool output and streams the exact URL directly to the user.

## Key files

| Path | Purpose |
| --- | --- |
| `src/bat-csharp-maf/Program.cs` | Builds and hosts the Agent Framework agent. |
| `src/bat-csharp-maf/utils/Middlewares.cs` | Logs calls and injects exact live-view links. |
| `src/bat-csharp-maf/utils/ToolCatalog.cs` | Publishes actual runtime tool schemas in Responses metadata. |
| `src/bat-csharp-maf/prompts/base.md` | Browser lifecycle and automation behavior. |
| `src/bat-csharp-maf/skills/` | Browser automation procedures loaded by the agent. |
| `hooks/setup-toolbox.*` | Publishes the GA browser automation toolbox. |
| `hooks/playwright-capabilities.py` | Reads workspace capabilities and prompts for agent-specific selections. |
| `hooks/terminal_ui.py` | Shared terminal prompts and loading messages. |
| `infra-modules/playwright-connection.bicep` | Creates the GA MCP project connection. |

## Prerequisites

- An Azure AI Foundry project with a deployed chat model
- Azure CLI and Azure Developer CLI
- Python 3.9+ for setup hooks (`python` on Windows, `python3` on POSIX)
- .NET 10 SDK for local development
- Docker for local container builds

The provisioning hook can create a Playwright workspace when the current identity has permission. Set `PLAYWRIGHT_SERVICE_RESOURCE_ID` to reuse an existing workspace.

## Configuration

For local development, copy `.env.example` to `.env` or set:

```dotenv
FOUNDRY_PROJECT_ENDPOINT=https://<account>.services.ai.azure.com/api/projects/<project>
AZURE_AI_MODEL_DEPLOYMENT_NAME=gpt-4.1
TOOLBOX_NAME=browser-automation-tools
```

Run `az login` before starting locally so `DefaultAzureCredential` can authenticate model and Toolbox calls.

## Option 1: Azure Developer CLI

Initialize from a directory outside the sample:

```bash
azd ai agent init -t ./browser-automation/azure.yaml
azd provision
```

The `postprovision` hook creates or reuses the Playwright workspace, creates the GA MCP connection, and publishes the `browser_automation` toolbox.

### Select optional workspace capabilities

For an existing workspace, setup shows capability status and offers browser profiles, proxies, secret stores, and recording. Use arrow keys or type to filter, **Enter** to select, and **?** for help. Yes/no prompts default to **Yes**.

Recording can capture sensitive page content and network traffic. Choices are saved for reruns and shared by consumers of the connection.

For a new workspace, select a region and authentication type, then configure optional capabilities through the printed portal link before using them. Workspace names are stable per resource group, project, and region; existing workspaces are not renamed or deleted.

Run and invoke locally:

```bash
azd ai agent run
azd ai agent invoke --local --new-session "Open https://example.com and report the page title."
azd ai agent invoke --local "Follow the first link using the same browser session."
```

Deploy and invoke:

```bash
azd deploy
azd ai agent invoke --new-session "Open https://example.com and report the page title."
```

The `postdeploy` hook assigns the browser role required by the configured project or hosted-agent identity.

## Option 2: VS Code

Install the Foundry Toolkit and C# Dev Kit extensions. After initializing the sample, press **F5** to run the agent and open Agent Inspector. To run manually:

```bash
cd src/bat-csharp-maf
dotnet restore
dotnet run
```

Use **Foundry Toolkit: Deploy Hosted Agent** to deploy from VS Code.

## Browser lifecycle

Agent Framework discovers the browser tools through MCP `tools/list`. The agent uses the discovered tools to create and close sessions, reusing the returned `browserSessionId` for later calls and requests.

Live-view URLs are emitted by middleware so their signed fragments remain unchanged.

Keep the browser open after successful tasks and while waiting for user input, approval, CAPTCHA, MFA, or manual browser steps. A completed response is not a request to close the browser. Resume in the same session after the user replies, and close only when the user explicitly asks.

This is an agent behavior policy, not an indefinite browser-lifetime guarantee. Hosted compute and browser-service idle limits still apply.

## CI and non-interactive provisioning

Disable hook prompts and configure an existing workspace before `azd provision --no-prompt`:

```bash
azd env set AZD_NO_PROMPT "true"
azd env set PLAYWRIGHT_SERVICE_RESOURCE_ID "/subscriptions/<sub>/resourceGroups/<rg>/providers/Microsoft.LoadTestService/playwrightWorkspaces/<name>"
azd env set PLAYWRIGHT_AUTH_TYPE "ProjectManagedIdentity"
```

To create a workspace instead:

```bash
azd env set PLAYWRIGHT_REGION "eastus"
azd env set PLAYWRIGHT_AUTH_TYPE "ProjectManagedIdentity"
```

Supported authentication values are `ProjectManagedIdentity`, `AgenticIdentityToken`, and interactive `ApiKey`.

For an existing workspace, optionally configure capabilities without prompts:

```bash
azd env set PLAYWRIGHT_BROWSER_PROFILE_ID "<profile-id>"
azd env set PLAYWRIGHT_PROXY_CONFIG_ID "<proxy-config-id>"
azd env set PLAYWRIGHT_SECRET_STORE_ID "<secret-store-id>"
azd env set PLAYWRIGHT_ENABLE_RECORDING "false"
```

Unset capabilities remain off. Supplied IDs must belong to the existing workspace and its enabled capabilities; validation or list failures stop provisioning.

To change an already configured connection, run `hooks/setup-playwright.*`, then `hooks/setup-toolbox.*` from the sample directory (`.ps1` on Windows, `.sh` on POSIX). Otherwise, `postprovision` skips configured connections.

When switching workspaces, review or reset capability values, then clear the saved scope with `azd env set PLAYWRIGHT_CAPABILITIES_RESOURCE_ID ""` before rerunning setup.

## Customize the sample

- Change agent behavior in `prompts/base.md`.
- Add procedures under `skills/`.
- Adjust live-view and browser-session handling in `utils/Middlewares.cs`.
- Change hosted resources in `azure.yaml`.
