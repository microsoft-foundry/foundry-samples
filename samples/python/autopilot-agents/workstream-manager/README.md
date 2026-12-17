# Workstream Manager Autopilot

Deploy a Python Autopilot that turns Teams meeting transcripts into
source-linked workstream updates in Microsoft Teams.

Workstream Manager can:

- Observe scheduled, non-channel Teams meetings it is invited to.
- Read completed meeting transcripts through Work IQ and keep the extracted
  notes.
- Create full updates or focused views of decisions, agreed follow-ups, risks,
  blockers, and reported progress.
- Report on today, yesterday, this week, last week, or a rolling 1-31 day period.
- Deliver one recurring or one-time update through native Foundry Routines.

It does not provide arbitrary meeting Q&A, infer what meetings omitted, save
completed reports, read channel meetings, or manage calendar data.
Every report is generated fresh from the saved meeting notes and links to the
meeting sources used.

## Step 1: Check the prerequisites

You need:

- Azure CLI, PowerShell 7, and Azure Developer CLI (**azd**) 1.32.0 or later.
- The `azure.ai.agents` azd extension 1.0.0-beta.18 or later.
- An Azure subscription and a Foundry project where you can deploy hosted agents.
- A model deployment that supports the Responses API and structured outputs.
- A Microsoft 365 test tenant with Teams, Work IQ, and transcript API access.

Resource creation, model usage, Work IQ usage, and Microsoft 365 Copilot credits
can incur charges.

## Step 2: Sign in and select an environment

Clone the public samples repository, then open this sample directory:

```powershell
git clone https://github.com/microsoft-foundry/foundry-samples.git
cd foundry-samples\samples\python\autopilot-agents\workstream-manager
```

Run the remaining commands from this directory:

```powershell
az login --tenant <tenant-id>
azd auth login --tenant-id <tenant-id>
azd env new my-workstream-manager
```

Keep Azure CLI and azd signed in to the same tenant and subscription. The
provisioning prompts let you create or reuse the resource group, Foundry
resource, project, and model deployment.

## Step 3: Provision and deploy

```powershell
azd provision
```

Provisioning does not grant Azure roles. Before deployment, an administrator
must arrange **Foundry Project Manager** access for the developer at the
Foundry project scope.

```powershell
azd deploy
azd ai agent show
```

Deployment packages the Python source directly and creates the hosted agent
`workstream-manager-autopilot`. It does not publish or approve the Microsoft 365
app and does not grant tenant permissions.

## Step 4: Publish and approve

Review [azure.yaml](azure.yaml), then publish:

```powershell
azd ai agent publish
```

The required permissions and responsible roles are:

| Requirement | Who grants or configures it | Why it is needed |
| --- | --- | --- |
| Blueprint approval | AI Administrator or Global Administrator | Make the published Autopilot available in the tenant. |
| Delegated `WorkIQAgent.Ask` permission | AI Administrator or Global Administrator | Let the agent user read supported meeting resources through Work IQ. |
| Teams transcript API access | Teams Administrator | Allow transcript retrieval for supported meetings. |
| Work IQ licensing and spending policy | Microsoft 365 or billing administrator | Authorize Work IQ use and Microsoft 365 Copilot credit charges. |
| Agent instance creation | An allowed tenant user or administrator | Create the hired agent user used in Teams. |

See the
[Work IQ quickstart](https://learn.microsoft.com/microsoft-365/copilot/extensibility/work-iq/mcp/quickstart/foundry),
[Work IQ permissions](https://learn.microsoft.com/microsoft-365/copilot/extensibility/work-iq/permissions),
and
[Teams transcript API access](https://learn.microsoft.com/en-us/microsoftteams/meeting-transcript-api-access).

## Step 5: Create an instance

After approval, create an instance through Teams **Apps > Agents for your team**.
The hired agent user is the identity invited to meetings and contacted in a
personal chat. Deployment and publication alone do not create this instance or
grant consent.

## Step 6: Try a meeting and a report

1. Invite the agent user before a scheduled Teams meeting that is not a channel
   meeting.
2. Start transcription during the meeting.
3. Wait for the meeting to end and for the transcript to become available.
4. In a personal chat with the same hired instance, send one of:

```text
Draft this week's update
What decisions did we make today?
Draft the last 10 days
Prepare my update every weekday at 9 AM
Send me today's decisions at 4 PM
Show my workstream status
Pause scheduled updates
```

Report links open the meeting chat or the recording. A recording link is used
only when the source is a single transcript segment; otherwise the link opens
the meeting chat. Review generated
facts against those sources.

## Runtime configuration

Edit the service `env` mapping in [azure.yaml](azure.yaml) and redeploy to change
hosted settings. Set the same variables explicitly for local runs.

| Environment variable | Purpose |
| --- | --- |
| `FOUNDRY_PROJECT_ENDPOINT` | Foundry project endpoint. Hosting supplies it; local runs must set it. |
| `AZURE_AI_MODEL_DEPLOYMENT_NAME` | Responses API model deployment used for intent, extraction, and report synthesis. |
| `FOUNDRY_AGENT_BLUEPRINT_CLIENT_ID` | Published blueprint identity supplied by hosting. |
| `FOUNDRY_AGENT_TENANT_ID` | Tenant identity supplied by hosting. |
| `FOUNDRY_AGENT_NAME` | Optional deployed agent-name override. The portable default is `workstream-manager-autopilot`. |
| `AGENTAPPLICATION__USERAUTHORIZATION__HANDLERS__AGENTIC__TYPE` | Uses the agent user for Work IQ authorization. |
| `AGENTAPPLICATION__USERAUTHORIZATION__HANDLERS__AGENTIC__SETTINGS__SCOPES` | Delegated Work IQ scope; keep aligned with publication permissions. |
| `FOUNDRY_AGENT365_TRACING_ENABLED` | Enables hosted Agent 365 tracing. |
| `OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT` | Keep `false` to prevent SDK model-content capture. |

## Updating the agent

For code or runtime-setting changes:

```powershell
azd deploy
azd ai agent show
```

An `ACTIVE` deployment version proves that deployment completed. It does not
prove that an already-running hosted session adopted that version. Session
refresh is a separate supported platform operation. From this directory, stop
the existing sessions so the next invocation resumes against the latest active
version:

```powershell
..\scripts\stop-agent-sessions.ps1 -AgentName workstream-manager-autopilot
```

Pass `-Environment <environment-name>` to the script when the active
environment is not the intended target. Stopping preserves the logical session
and stored state. Never delete the session or its state to adopt code. Verify
adoption on the next turn. Republish only when publication metadata or
permissions change.

Avoid `azd down` when an environment reuses shared resources.

## Limits

- Requests for reports, schedules, and status are handled only in a one-on-one
  personal Teams chat. Group chat and channel messages are ignored, and the
  agent does not reply in meeting chats. It observes only the scheduled,
  non-channel meetings it is invited to.
- Access is limited to authenticated users in the same tenant who can reach the
  same hired instance. Saved meeting notes are instance-wide and visible
  to anyone the platform allows to chat with that instance. There is no separate
  manager-only gate.
- One recurring or one-time report schedule is supported per personal chat and
  sender. A new schedule does not silently replace a different active one.
- Scheduling changes are serialized within a running agent instance. They are
  not coordinated across multiple hosted replicas.
- The agent keeps the 20 most recent meetings with their extracted notes. A
  transcript with more than eight segments or 120,000 characters, or an
  incomplete one, is skipped rather than partly used.
- Meeting coverage depends on Teams reporting the meeting start and end and on
  the transcript becoming available. A missing notification or unreadable
  transcript can leave a meeting out of a report.
- Notes cover the transcript segments available when a meeting is first
  processed. A segment that becomes available later is not added.
- If you rejoin the same meeting within a few minutes and Teams can't tell
  which call a transcript belongs to, that meeting is skipped in reports until
  Teams confirms.
- If new meeting notes arrive while a report is being prepared, that report
  can differ from a later draft for the same period.
- Reports are generated fresh and not saved, so a request for a latest or saved
  report creates nothing.
- Extracted facts and quotes are model-generated. Report claims cite a meeting
  source, but quotes are not checked against the transcript, so review them
  against the linked source.
- Last week is the previous calendar week, Monday 00:00 up to the next Monday.
  A rolling number of days ends at the request time and includes the current
  partial day. The time zone comes only from Teams. If Teams doesn't supply a
  valid one, a draft, schedule, or one-time update asks the user to send the
  request again and nothing is guessed.
- Scheduled updates are not guaranteed to be sent exactly once, so a repeated
  trigger can send an update again. Pausing a schedule cannot recall an update
  already in progress.

## Local offline checks

No Azure or Microsoft 365 sign-in is required:

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -m compileall -q agent main.py
```

Keep direct dependencies in [pyproject.toml](pyproject.toml) synchronized with
the deployment freeze in [requirements.txt](requirements.txt).

## Troubleshooting

### I couldn't read meeting transcripts

Verify the `WorkIQAgent.Ask` consent, agent user licensing and spending policy,
the Teams transcript API setting, and that the meeting was scheduled and not a
channel meeting. Then try again.

### I couldn't initialize Work IQ authorization

Complete any sign-in or consent prompt and retry. If it keeps failing, ask an
administrator to verify this agent's Work IQ connection.

### A report is missing a meeting

Confirm transcription completed and the transcript is readable. A meeting is
left out when its transcript isn't available yet or exceeds the transcript
limits in [Limits](#limits). Other meetings are still reported.

### I can't confirm the result yet

Send `Show my workstream status` before trying again. The agent does not repeat
a schedule change when the result is unclear.

### A recurring delivery does not appear

Check that exactly one matching schedule is active, the hired instance and
personal chat are unchanged, and the hosted session adopted the latest
deployment. Triggers that don't match the saved schedule or that arrive early
are logged and ignored. A recurring update also requires the schedule to still
be enabled. An in-progress one-time update can still finish.

### The request service or report service is busy

Wait and retry. A failed request or report does not change saved meetings or
schedule settings.
