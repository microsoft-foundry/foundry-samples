# DevOps Autopilot

Manage one Azure Boards backlog from an authenticated private Teams chat.
Ask naturally to read items, create or update one item, assign work, add a
comment, move a card, or delete and restore an item.

Start with the [Hello World walkthrough](../hello-world/README.md) for shared
setup, or compare the [Autopilot samples](../README.md).

## Prerequisites

- Python 3.13, Azure Developer CLI 1.32 or later, and the Azure AI Agents
  extension 1.0.0-beta.16 or later.
- Azure CLI, PowerShell 7, tenant licensing and Azure resource permissions
  described in [Hello World prerequisites](../hello-world/README.md#step-1-install-the-prerequisites).
  Choose a model supporting the Responses API and structured outputs.
- An Azure Boards team board and an administrator who can grant the hired
  agent user access. The app uses that agent user's permissions, not the
  chatting person's individual Azure DevOps permissions.

## Model access

The hosted agent calls the model through its own Foundry project endpoint; no role
assignment is needed for the agent. Azure Boards access is
separate: grant the **hired agent user** the [Azure DevOps membership below](#granting-the-agent-user-access-to-a-board).

## Quickstart

Run these commands in PowerShell 7 from this sample's directory. Keep the parent
`scripts` directory when copying the sample.

1. Sign in to the intended tenant and create or select an environment:

   ```powershell
   az login --tenant <tenant-id>
   azd auth login --tenant-id <tenant-id>
   azd env new <environment-name>
   ```

   Use `azd env select <environment-name>` for an existing environment.
2. Select existing resources or create a Foundry project and model deployment,
   then deploy the code:

   ```powershell
   azd provision
   azd deploy
   azd ai agent show
   ```

   Provisioning saves the selected project, region and model settings; it does
   not grant permissions. Arrange your own project access as described in Hello
   World before deployment; the hosted agent's [model access](#model-access) is
   implicit. Resource creation and model usage can incur charges.
   Deployment alone does not publish an app to Teams.
3. [Publish and create an instance](#publish-to-microsoft-365).
4. Open a private Teams chat and connect a board:
   `Connect to this board <paste your board URL here>`.
   Copy the full named team-board URL from Azure DevOps; legacy
   `https://organization.visualstudio.com/...` team-board links are also accepted.
   Teams can shorten long pasted links. Type the full link or paste it as plain text.
5. Try a complete request:

   ```text
   Show the connected backlog.
   Show Bug #38.
   Create a Bug titled "Update the onboarding checklist" with priority 3.
   Assign #38 to <teammate-email>.
   Move #38 to column InReview.
   Add a comment to #38: "Please include the reproduction steps."
   Show comments for #38.
   Show history for #38.
   Which items are assigned to <teammate-email>?
   Delete #38.
   Restore #38.
   Disconnect my board.
   ```

Use your board's actual item types and column names. A named type must match the
item. If you omit the type for a new item, the board's default is used when one
is defined. For a split column, explicitly request its Doing or Done part.
For example: `Move Bug #38 to column Committed Doing`. Use your board's column
names; Scrum boards may have Approved and Committed rather than Active.

## Publish to Microsoft 365

Review `services.devops-autopilot.activity.publish` in `azure.yaml`. Replace the
sample developer name and URLs if they do not apply to your app. Keep tenant
scope and use an app version starting at `1.0.0`, not `0.x`.

```powershell
azd ai agent publish
```

Ask an **AI Administrator** or **Global Administrator** to approve the pending
**DevOps Autopilot** blueprint in the
[Microsoft 365 admin center](https://admin.cloud.microsoft/?#/agents/all/requested)
and verify it appears in the Agent 365 registry. Have an administrator authorized
to grant API consent review both requested resources:

| Resource | Delegated scopes |
|---|---|
| Azure DevOps REST | `vso.work_write` (Work items: read and write) |
| Azure DevOps MCP | `wit.read`, `work.read`, `wit.write` |

Deployment and publication alone do not grant administrator consent.
The manifest requests these permissions through `optionalPermissionScopes`;
despite the field name, consent for both resources is required for this sample.
An administrator can approve the blueprint without consenting to every requested
scope; ensure both resources' scopes are included.
Before onboarding teammates, have the administrator verify that the blueprint's
grants and scope inheritance cover its hired agent identities for both resources.
See [permission inheritance](https://learn.microsoft.com/en-us/entra/agent-id/concept-inheritable-permissions).
Publication with these non-Graph resource declarations and inherited consent has
not been verified end to end. If using direct per-instance consent instead, the
administrator must grant both resources to that agent identity for its agent user.
Consent for one resource or one existing agent user does not cover the other.

Then, with a licensed account in the same tenant, open Teams **Apps > Agents for
your team**, select the blueprint and create an instance. Grant the hired agent
user the [Azure Boards access below](#permissions), then open its private chat.
Tenant app policies may restrict who can find or use it.

For code-only updates, run `azd deploy`. If publication metadata or permissions
change, increase `appVersion`, run `azd ai agent publish` again in the same
environment, and have the administrator review the updated permissions.
Verify consent and inheritance before retrying an existing instance; republishing
is not proof that its permissions changed.
Existing chats can keep an older version. Check uncertain changes in
Azure DevOps, then stop stale sessions before testing again:

```powershell
..\scripts\stop-agent-sessions.ps1 -AgentName devops-autopilot
```

Do not delete sessions to pick up code or resend an uncertain change to test
the update. Avoid `azd down` when reusing shared resources.

## Permissions

Grant access to the **hired agent user**, not just the human or runtime app.
Every authenticated sender admitted to this hired instance can use its shared
board connection and agent permissions; approve that sharing policy before
granting edit access.

| Work | Required Azure DevOps access |
|---|---|
| Connect and read | Organization/project access, team-board metadata and `View work items in this node` on relevant Area Paths |
| Create, edit, assign, comment and move cards | Read access plus `Edit work items in this node` |
| Delete and restore | Write access plus project-level `Delete and restore work items` |

Full Boards functionality needs Basic access or higher; Stakeholder access has
limitations. The hosted connection uses the hired agent user's Azure DevOps
access in the supported tenant. No blanket organization admin or
repository/code access is required. See [Azure Boards permissions](https://learn.microsoft.com/en-us/azure/devops/boards/get-started/permissions-access-boards?view=azure-devops).

## Granting the agent user access to a board

An organization administrator adds the **hired agent user's UPN**, not the human:

1. Azure DevOps → **Organization settings** → **Users** → **Add users**.
2. Enter the agent user's UPN and choose **Basic**.
3. **Add to projects**: select the board's project and **Contributors**.
4. Clear **Send email invites**, then select **Add**.
5. Verify organization access and project **Contributors** membership.
   The license may initially show **Pending**; that alone is not a failure.

API consent for both REST and MCP remains a separate requirement.

## User-configurable settings

Hosting supplies `FOUNDRY_AGENT_DEFAULT_INSTANCE_CLIENT_ID` and
`FOUNDRY_AGENT_TENANT_ID`; do not set these manually.

| Variable | Meaning |
|---|---|
| `FOUNDRY_PROJECT_ENDPOINT` | HTTPS Foundry project endpoint saved by provisioning |
| `AZURE_AI_MODEL_DEPLOYMENT_NAME` | Model deployment selected during provisioning |
| `ADO_MODEL_INFERENCE_ENDPOINT` | Optional Azure OpenAI HTTPS `/openai/v1/` endpoint; blank uses the project |
| `ADO_MODEL_REASONING_EFFORT` | Optional `none`, `minimal`, `low`, `medium`, `high`, `xhigh` or `max`; blank omits the setting |
| `ADO_MAX_BOARD_ITEMS` | Listing and title-search limit, 1-1000; default 250 |

Reasoning effort is a [per-request setting](https://learn.microsoft.com/en-us/azure/foundry/openai/how-to/reasoning#reasoning-effort),
not a Bicep model-deployment parameter. Leave it blank for the model's default,
which varies by model. Set it only when your model supports the value and testing
shows a benefit worth the extra cost or latency. Reasoning tokens share the
3,000-token output limit.

Run `azd env set ADO_MODEL_REASONING_EFFORT <effort>`, then deploy a new agent
version. To omit it again, set it to `""` and redeploy. A value accepted by this
app can still be unsupported by a particular model.

Set optional values with `azd env set <variable> <value>` before deployment.

## Limits

- Send one complete request per message, up to 12,000 characters. There are no
  bulk actions or continuations from an earlier confirmation.
- Supported fields: title, description, acceptance criteria and priority 1-4.
  Area and Iteration come from the connected team. Move by board column, not by
  directly editing State.
- No tag edits, relationships, hierarchy changes, type conversion, directory
  lookup, scheduling, duplicate-item detection, arbitrary board discovery or board administration.
- Lists omit Done and deleted items. You can read a Done item by exact ID and
  move its card back to an active column when it belongs to the connected board.
- Listing and title search use `ADO_MAX_BOARD_ITEMS`; exact-ID operations can
  work above that count. Large or incomplete reads are reported as incomplete.
- Long descriptions, acceptance criteria and comments are shown as excerpts.
  Description and acceptance-criteria comparisons use only the shown excerpts.
- All-field history is unavailable if a supported history field contains text over
  8,000 characters or an invalid value; state-only history ignores unrelated fields.
- Changes are never retried automatically. If a result is uncertain, check the
  board or Recycle Bin in Azure DevOps before repeating it.
- Re-delivered messages are recognized only while the app keeps running; after a
  restart, check the board before repeating a request.
  Protection is in memory and limited to the last 128 requests per chat and 128
  chats; an older re-delivery may repeat a change, so check the board first.
- Concurrent edits can block an update. Check the latest item before trying again.

## Troubleshooting

- **Cannot connect or read:** check the full team-board URL, the hired agent
  user's project/Area Path access and the app's sign-in.
- **Azure DevOps refused this agent's user:** check whether the hired
  agent user was added to the organization and project. Follow
  [Granting the agent user access to a board](#granting-the-agent-user-access-to-a-board);
  if it is already present, check its Area Path permissions.
- **I couldn't sign in to Azure DevOps as this agent's user:** ask the administrator to check
  the failed Entra sign-in's resource: **Azure DevOps** (REST) or **Azure DevOps MCP**.
  `AADSTS65001` means consent is missing; Azure Boards membership alone does not
  supply it. REST token success does not prove MCP token success. Verify both
  blueprint grants and inheritance, or both direct grants for that agent user;
  do not grant access to the chatting person's identity instead.
- **Changes unavailable:** check the agent's edit permission. Delete/restore
  additionally needs its project permission.
- **Create or assignment error:** check whether the item exists before trying
  again. If it does not, check the supplied title, type, priority and email.
  An error does not by itself prove an assignee lacks board access.
- **Unconfirmed result:** inspect the board or Recycle Bin; do not assume the
  request failed or repeat it automatically.
- **Updated code is not being used:** confirm the intended environment and hosted
  version, then stop stale sessions using the helper above. Publishing
  an app does not move an existing chat to new code.

## Local offline checks

Using Python 3.13, create a virtual environment and install the pinned dependencies
from this sample's directory before running the checks:

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
.\.venv\Scripts\python.exe -m compileall -q agent main.py
.\.venv\Scripts\python.exe -m pip check
```

The offline tests use fake model and board effects; no Azure or Teams access is needed.

## References

- [Hello World walkthrough](../hello-world/README.md)
- [What is an Autopilot in Microsoft Foundry?](https://learn.microsoft.com/azure/foundry/agents/concepts/autopilot-overview)
- [Deploy a hosted agent](https://learn.microsoft.com/azure/foundry/agents/how-to/deploy-hosted-agent)
