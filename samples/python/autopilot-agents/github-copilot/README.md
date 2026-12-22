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
history is separate from regular chat history. Scheduled turns are not stored
in chat history.

While Copilot works on a direct message, the sample shows its progress in
Teams as plan steps. Each step shows either the model's concise reasoning
summary or a short tool title such as "Searching the web". Tool arguments and
results are never shown, and hidden chain-of-thought isn't requested. Plan
progress uses a preview Teams activity contract that may not be enabled for
your tenant. If Teams rejects the first progress update, the sample sends a
normal reply. To turn progress off, run
`azd env set TEAMS_REASONING_PROGRESS false` and redeploy.

Everyone who chats with the agent can use the same six Microsoft 365 MCP
servers and the optional Azure DevOps MCP server, plus an optional native
Foundry Toolbox for Web IQ-powered public web search. There's no operator
allowlist: any user in the agent's tenant who can open a direct chat with the
Autopilot instance gets the tools. Search accepts a public search query only;
it does not search private Microsoft 365 content. Local shell and filesystem
tools are disabled.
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
5. With the Toolbox configured, ask `Search the public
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

Every user in the agent's tenant who chats with the Autopilot instance can use
the Autopilot's privileges; there is no operator allowlist. Control who can
reach the agent through who can create and chat with instances in Teams. To
skip Azure DevOps, leave `AZURE_DEVOPS_ORGANIZATION` empty and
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
- **Search the web for Microsoft's last two years of stock performance, write a
  detailed analysis in a Word document, and share it with `<email>`.** Copilot
  plans the steps, runs several searches, creates the document, and shares it
  in one turn.

Use a test project first. **Tool calls run immediately, with no confirmation
step.** Copilot can chain several calls in one turn, for example searching the
web, creating a Word document, and sharing it, so every action a user
requests (and anything the model decides is part of that request) uses the
agent user's permissions right away. Anyone chatting with the agent gets
tools, and the instructions tell Copilot to call write tools only for actions
requested in the current message. Even so, grant the agent user only the
permissions you're comfortable letting any user in the tenant use without
review. If a tool call fails or times out,
Copilot is told the outcome is unknown and not to repeat the write; check the
target before retrying.

Word creates the file in the agent user's OneDrive, not the operator's. The
reply includes **Open in Word** when Word returns a link. The link doesn't grant
access; if it doesn't open for you, check your permissions before asking the
agent to create the file again. The Word MCP server can create a document but
can't append to one, so Copilot writes the full content in a single call. A
long report (for example, several thousand words gathered from multiple
searches) can take a few minutes; Teams shows each step as it runs, and a turn
can take up to 10 minutes. Very long documents may still exceed the model's
output limit, in which case ask for a shorter report.

Copilot receives each tool result as a short summary with safe web links, plus
the raw result (truncated to 24,000 characters) so it can use returned IDs in
follow-up calls. Tool results are treated as untrusted data.

Tool availability depends on the configured servers, consent, and permissions.
Web Search uses the Foundry Toolbox endpoint and the hosting identity; it does
not add delegated Microsoft 365 permissions.
See the [Azure DevOps remote MCP tool catalog](https://learn.microsoft.com/azure/devops/mcp-server/remote-mcp-server?view=azure-devops)
for the supported PR and pipeline actions.

## Manage recurring Copilot prompts

The [create-routine skill](skills/create-routine/SKILL.md) is loaded for
every chat with the agent. In a direct chat, send a request such as:

> Every weekday at 9 AM America/New_York, ask Copilot to write a one-sentence
> reminder to review the test results.

The routine is created immediately and enabled; the reply includes its
generated name, schedule, and status as confirmed by Foundry. An identical
request reuses the same generated name and does not overwrite or re-enable an
existing routine.

Ask **List my routines** to see schedules and whether they are enabled or stopped.
Foundry lists routines across the whole project, so the sample filters them:
the list includes only routines created by this Autopilot instance for you in
this Teams chat, and shows up to ten matches. Start and stop apply the same
check, so routines from other instances, operators, or chats can't be changed.
Use the exact name in **Stop routine `<name>`** to disable future runs or
**Start routine `<name>`** to resume its existing schedule. Both take effect
immediately. Stopping does not delete the routine or cancel a run in
progress, and starting does not trigger an immediate run.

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
