# GitHub Copilot Autopilot

Deploy a Microsoft 365 Autopilot that uses the GitHub Copilot Python SDK to
answer Teams direct messages. Foundry AgentServer receives the Activity and
returns the reply to Teams; Copilot runs the model request against a Responses
API deployment in your existing Foundry project. The SDK downloads and caches
its matching CLI runtime on first use. The hosted sandbox needs outbound
access to [GitHub release downloads](https://github.com/github/copilot-cli/releases)
as well as the Foundry model endpoint. No separate CLI install, GitHub token,
or GitHub Copilot subscription is required.

Each nonempty direct message gets a fresh Copilot SDK session. The sample
carries over the last eight successful text exchanges from that Teams chat
(up to 2,000 characters per message) using Foundry-backed conversation state.
Unlike [`foundry-autopilot-agent`](../../foundry-autopilot-agent/readme.md),
which calls the Responses API directly and tracks `previous_response_id`,
this sample supplies the recent transcript to the SDK as context. Operator
history is separate from regular chat history. Approval previews, confirmation
commands, and scheduled turns are not stored in chat history.

Configured operators can use the same six Microsoft 365 MCP servers and the
optional Azure DevOps MCP server, plus an optional native Foundry Toolbox for
Web IQ-powered public web search. Search is available only in allowlisted
operators' chats. It accepts a public search query only; it does not search
private Microsoft 365 content. Local shell and filesystem tools are disabled.
The sample does not handle attachments, group chats, or channel messages.

## Prerequisites

- An existing [Foundry project](https://learn.microsoft.com/azure/foundry/how-to/create-projects)
  in a [region that supports hosted agents](https://learn.microsoft.com/azure/foundry/agents/concepts/hosted-agents#region-availability),
  with an [OpenAI model deployment](https://learn.microsoft.com/azure/foundry/foundry-models/how-to/create-model-deployments)
  that supports the Responses API. Requests incur model usage charges.
- **Foundry Project Manager** access to deploy and publish. Ensure the project's
  managed identity has **Cognitive Services User** on the Foundry resource so
  the hosted workload can invoke the model. If using web search, grant the
  hosting identity **Foundry User** on the project to access the Toolbox.
- A tenant with Microsoft Agent 365, licensed Teams users, and an **AI
  Administrator** or **Global Administrator** to approve the blueprint.
- [Azure Developer CLI](https://learn.microsoft.com/azure/developer/azure-developer-cli/install-azd)
  1.32.0 or later, the `azure.ai.agents` extension 1.0.0-beta.16 or later, and
  the `azure.ai.toolboxes` extension 1.0.0-beta.9 or later for web search.
  Local checks also require [uv](https://docs.astral.sh/uv/getting-started/installation/)
  and Python 3.13.

## Deploy and publish

From this directory, sign in to the tenant hosting your project and configure an
`azd` environment. Use the project's full ARM resource ID and API endpoint
(`https://<resource>.services.ai.azure.com/api/projects/<project>`), its region,
and the **deployment name**, which can differ from the model name.

```powershell
azd auth login --tenant-id <tenant-id>
azd ext install azure.ai.agents
azd env new my-copilot-autopilot --subscription "<subscription-id>" --location "<project-region>"
azd env set AZURE_AI_PROJECT_ID "<project-resource-id>"
azd env set FOUNDRY_PROJECT_ENDPOINT "<project-endpoint>"
azd env set AZURE_AI_MODEL_DEPLOYMENT_NAME "<deployment-name>"
azd env set AUTOPILOT_OPERATOR_IDS "<operator-entra-object-id>,<another-operator-object-id>"
azd env set AZURE_DEVOPS_ORGANIZATION "<organization-name>"
azd ext install azure.ai.toolboxes
$projectEndpoint = azd env get-value FOUNDRY_PROJECT_ENDPOINT
azd ai toolbox create public-web-search `
  --project-endpoint $projectEndpoint `
  --from-file .\toolbox.yaml `
  --output json
azd ai toolbox show public-web-search --project-endpoint $projectEndpoint
azd env set TOOLBOX_ENDPOINT (azd env get-value TOOLBOX_PUBLIC_WEB_SEARCH_MCP_ENDPOINT)
azd deploy
azd ai agent show
```

The Toolbox is optional. Skip its creation and `TOOLBOX_ENDPOINT` setting to
disable web search. The Toolbox definition contains only native Foundry Web
Search. Web search is billed under
[Bing grounding terms](https://learn.microsoft.com/azure/foundry/agents/how-to/tools/web-search),
and search terms and results are processed outside Foundry's compliance and
geographic boundaries. Use public search terms only; do not send secrets,
personal information, private files, or confidential questions.
Local Toolbox calls use `AzureCliCredential`; run `az login` before testing
search locally. The deployed agent uses its managed identity.

This sample reuses the configured project and model; it does not provision new
ones. `azd deploy` uploads the Python code directly, without a Dockerfile or
container registry. Foundry injects the project endpoint and hosted identity.
The sample uses Microsoft Entra ID to authenticate to the model and the
project-scoped Toolbox.

Review the `activity.publish` metadata in [`azure.yaml`](azure.yaml), including
the display name and privacy and terms URLs. Then submit the deployed blueprint
to the tenant catalog:

```powershell
azd ai agent publish
```

1. Have your administrator approve **GitHub Copilot Autopilot** and accept the
   requested permissions under [Agents in the Microsoft 365 admin center](https://admin.cloud.microsoft/?#/agents/all/requested).
2. In Teams, open **Apps** > **Agents for your team**, select the approved
   blueprint, and create an instance.
3. In a direct chat, send `Draft a two-sentence welcome for a fictional book club.`
   Expect a text reply generated by the configured Foundry model.
4. In the same chat, send `Make the second sentence shorter.` The agent should
   revise its previous reply without needing you to paste it.
5. As an allowlisted operator with the Toolbox configured, ask `Search the public
   web for the latest US car sales forecast and summarize the sources.` The
   reply should include links to the public sources it used.

For code-only updates, run `azd deploy` again. If an existing Teams conversation
still uses the previous version, run
`..\scripts\stop-agent-sessions.ps1 -AgentName github-copilot-autopilot`
from this directory. Republish when publication metadata changes.

The Microsoft 365 Agents SDK pins match the [Meeting Assistant](../meeting-assistant)
sample. With Activity AgentServer `1.0.0`, Hosting Core `1.11.0` rejects hosted
agentic Teams requests with HTTP `401` before the Copilot handler runs. If you
deployed the earlier dependency set, redeploy with the updated lockfile and
start a new session before retrying. No additional blueprint scopes are needed
for this fix.

## Enable MCP tools and try Azure DevOps

Set `AUTOPILOT_OPERATOR_IDS` to the comma-separated Entra object IDs of people
authorized to use the Autopilot's privileges. If unset, the sample only answers
with text. To skip Azure DevOps, leave `AZURE_DEVOPS_ORGANIZATION` empty and
remove its entry from `activity.publish.optionalPermissionScopes` before
publishing. The publish manifest requests these delegated permissions:

| Resource application | Delegated permissions |
| --- | --- |
| Agent 365 MCP (`ea9ffc3e-8a23-4a7d-836d-234d7c7565c1`) | `McpServers.Word.All`, `McpServers.Mail.All`, `McpServers.OneDriveSharepoint.All`, `McpServers.Teams.All`, `McpServers.Excel.All`, `McpServers.Calendar.All` |
| Azure DevOps remote MCP (`2a72489c-aab2-4b65-b93a-a91edccf33b8`) | `repos.write` for PR reads, comments, and votes; `pipelines.write` for finding and queuing existing pipelines |

If a previous blueprint grant includes the legacy `Ado.Mcp.Tools` scope, revoke
that grant to make the granular Azure DevOps scopes effective.

Grant the **Autopilot instance's agent user** only the required organization,
repository, reviewer, and pipeline permissions. The sample exchanges a token
through the incoming Activity's `AGENTIC` handler for each MCP audience. The
token authenticates the HTTP connection; it is not passed to Copilot or used
as the model credential. The separate managed Foundry Toolbox in the reference
sample is not part of this delegated MCP configuration.

In the operator's direct Teams chat, try requests like:

- **Review PR 42 in the `Demo` repository and summarize findings. Do not post yet.**
- **Post this comment on PR 42 in `Demo`: Please add a test for the empty input.**
- **Cast an approve vote on PR 42 in `Demo`.** Azure DevOps branch policies
  still apply; a vote isn't a merge.
- **Queue the existing `Deploy to Test` YAML pipeline in `Demo` for `main`.**
  This queues a pipeline run, not a Classic Release.

Use a test project and review every preview. For a write, the agent shows the
exact MCP server, tool, and arguments. Reply `APPROVE <code>` in the same chat
within five minutes. The code is single-use and bound to that operator and
agent instance. Previews are kept in memory and are lost when the host restarts
or a confirmation reaches a different replica.

Word creates the file in the agent user's OneDrive, not the operator's. If Word
returns a link, the agent replies with **Open in Word**. The link doesn't grant
access; if it doesn't open for you, check your permissions before asking the
agent to create the file again.

For other approved MCP actions, Teams shows a short result preview instead of
raw JSON. For example, OneDrive and SharePoint search matches appear as clickable
file or folder names when the tool returns a web link. The preview omits
diagnostic metadata and doesn't fetch more pages, open returned resources, or
change permissions.

Only known Azure DevOps read tools run without a preview; all other tools are
treated as potentially mutating. If a confirmed action's response is uncertain,
check the target before making another request.

Tool availability depends on the configured servers, consent, and permissions.
Web Search uses the Foundry Toolbox endpoint and the hosting identity; it does
not add delegated Microsoft 365 permissions.
See the [Azure DevOps remote MCP tool catalog](https://learn.microsoft.com/azure/devops/mcp-server/remote-mcp-server?view=azure-devops)
for the supported PR and pipeline actions.

## Manage recurring Copilot prompts

The [create-routine skill](skills/create-routine/SKILL.md) is loaded for
allowlisted operators. In a direct chat, send a request such as:

> Every weekday at 9 AM America/New_York, ask Copilot to write a one-sentence
> reminder to review the test results.

Review the cron expression, time zone, and exact prompt in the reply, then
send `APPROVE <code>` in the same chat. The sample reports creation only after
Foundry confirms the enabled routine. An identical request reuses the same
generated name and does not overwrite or re-enable an existing routine.

Ask **List my routines** to see schedules and whether they are enabled or stopped.
The list includes only this sample's routines for you, this agent, and this
Teams chat, and shows up to ten matches. Use the exact name in **Stop routine
`<name>`** to disable future runs or **Start routine `<name>`** to resume its
existing schedule. Both require approving the preview. Stopping does not
delete the routine or cancel a run in progress, and starting does not trigger
an immediate run.

The operator route uses the `AGENTIC` handler and requires Agent 365 MCP
consent as described above. For the Routines API itself, the hosting identity
needs permission to read and write routines in the configured Foundry project.
The host obtains its own Foundry token and binds the action to the current
agent and Teams chat. The model never gets the token or supplies routing IDs.

The routine uses the preview `invoke_agent_activityprotocol_api` action. A
scheduled run delivers an Activity Protocol event rather than replaying the
operator's message, so it starts a **text-only** turn with no chat history or
tools. A creation confirmation is not proof that the scheduled reply reached
Teams. Check the first run in a test chat before relying on the schedule.

## Validate locally

```powershell
uv sync --frozen
uv run --frozen python -m unittest discover -s tests -v
```

The tests exercise direct-message routing, hosted Activity ingress, and the
Copilot turn lifecycle without Azure credentials. The Teams walkthrough above
verifies live token acquisition, model permissions, and reply delivery end to end.
