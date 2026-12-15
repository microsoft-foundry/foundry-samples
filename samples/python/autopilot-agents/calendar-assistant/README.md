# Calendar Assistant Autopilot

A native Teams assistant that helps one assigned manager read their calendar,
find meeting times, and create a new meeting after an explicit preview.

Calendar Assistant uses `ActivityAgentServerHost(digital_worker=True)`,
managed identity for the model, and the native `AGENTIC` Work IQ authorization
flow. Application code owns identity, calendar routing, timezone validation,
state transitions, meeting payloads, and success criteria. The model returns
one of nine typed results: a connection check, briefing, availability,
new-meeting fields, remembered-meeting changes, read-only meeting details,
upcoming-meeting search, numbered selection, or an ordinary answer.

## What it supports

- Personal Teams chat with the platform-assigned manager.
- An IANA calendar timezone automatically detected from trusted Teams activity
  metadata after manager and agent identity checks.
- Calendar briefings for an inclusive window of up to 31 local dates.
- Free intervals or meeting suggestions for up to 14 local dates.
- Exact dated read windows, including intervals that cross midnight, plus
  optional repeated per-day hours such as 9 AM–5 PM each day.
- Manager-only, one literal-email attendee, or mutual availability through
  `getSchedule`.
- Meeting previews show UTC elapsed duration alongside local wall-clock times,
  including across daylight-saving transitions.
- One-time meetings and simple weekly series.
- Required attendees, plain-text description, display-only location, and a
  Teams meeting preference.
- A complete effective preview followed by the exact **Approve This Meeting**
  action.
- A bounded upcoming-meeting search and numbered picker; a result number can
  be selected alone or included directly in an add/remove/move/cancel request.
- A named meeting title is searched before a change; duplicate titles require
  choosing an option rather than guessing.
- Read-only details for one titled, numbered, or current meeting, including its
  time, attendees, Teams setting, location, description, and recurrence.
- Adding or removing one literal attendee, moving, or cancelling the remembered
  meeting after a fresh read and explicit approval.

For example:

> Schedule Coffee Chat every Friday from 12:00 to 12:30 PM as a Teams meeting
> and invite person@example.com.

If no recurrence end is supplied, the preview states **Repeats every Friday;
no end date**. Approval creates the series and requests invitations for the
listed attendees; delivery is not verified.

An ordinary appointment without attendees is also valid. The assistant does
not invent people, email addresses, dates, times, or durations. A name without
a literal email address cannot be resolved through contacts or a directory.

## Safety and behavior

The assistant verifies the authenticated tenant, hired instance, agent-user,
sender, and conversation before model interpretation or state writes. It then
resolves `/me` and `/me/manager` through Work IQ and admits only the assigned
manager.

Meeting creation is fail-closed:

1. The assistant resolves all effective fields in the saved Teams timezone.
2. It sends a preview and records the successful delivery time.
3. Only a later activity containing exactly **Approve This Meeting** can
   proceed. Its aware channel timestamp must be after preview delivery and no
   later than the turn's pre-lock ingress time.
4. It persists an `in_progress` barrier before calling `create_entity`.
5. Success requires the documented `201` result and a returned event ID.
6. An unknown outcome is never retried.

Unsupported stored state is rejected before model or Calendar effects.
Unresolved current meeting writes remain a write blocker and require manual
reconciliation.

State is stored through SDK conversation storage. Briefing and availability
requests are self-contained. Calendar Assistant remembers at most one one-time
meeting: the latest meeting it created, changed, or selected. That meeting can
have one literal attendee added or removed, be moved to a relative or absolute
time, or be cancelled after preview and approval. Cancellation or weekly
creation clears the remembered meeting. An absolute move keeps the current
duration unless the user supplies a new end time.

Upcoming search covers at most 31 local dates and shows up to five results.
The numbered list expires after 10 minutes. Changes report that attendee
delivery was requested but not verified.

## Limits

| Area | Current limit |
| --- | --- |
| Chat and owner | One verified manager in one personal Teams conversation. |
| Briefing window | One start-inclusive/end-exclusive window covering up to 31 local dates; at most 20 displayed events. Date-only ranges remain inclusive. |
| Availability window | One start-inclusive/end-exclusive window covering up to 14 local dates. Durationless free-time reads include the full requested window, including earlier today or earlier dates when the window also includes today or later; positive-duration suggestions and exact meeting checks remain future-only. Wholly past-date windows are unsupported. At most 20 free intervals are displayed. Without per-day hours, uninterrupted free time may cross midnight. |
| Calendar reads | Up to 100 fetched items; pagination or truncation produces an incomplete warning, never assumed free time. |
| Meeting picker | Upcoming one-time meetings over at most 31 local dates; up to 5 matches; list expires after 10 minutes. |
| Availability attendee | Zero or one literal email address; mutual availability uses one `getSchedule` request. Attendee status is evaluated in conservative 15-minute blocks and clipped to the exact requested window. |
| Meeting recipients | Up to 20 literal required-attendee email addresses. |
| Title | An omitted subject defaults to the generic title **Meeting** and is disclosed in the preview. |
| Duration | A start without an end or duration defaults to 30 minutes and is disclosed in the preview. Otherwise, any positive whole number of minutes that resolves to a valid future interval is supported; there is no arbitrary 120-minute cap. |
| Suggestions | General searches use a 15-minute start grid and show at most 3 suggestions. An exact start plus duration checks only that requested interval without rounding or widening it. |
| Day boundaries | Whole-day and weekend read windows are supported. Meeting durations may span multiple local dates. An explicit end clock must identify its local end date; midnight and later-date endpoints are supported. Explicit local clocks in a daylight-saving gap or repeated hour are rejected. A one-time duration may preserve a known repeated-hour endpoint; a weekly series cannot use an ambiguous repeated-hour wall clock. |
| Daily read filters | Paired 9 AM–5 PM and single-sided after/before filters apply separately to every selected date and never combine excluded nights. An after-midnight filter is an explicit full-day slice. For briefings, a before-midnight-only filter is rejected instead of silently becoming a whole day; availability treats it as the full day. |
| Recurrence | One-time or weekly interval 1; explicit weekday, optional end date, otherwise disclosed as no end date. |
| Approval | Previews expire after 10 minutes. Create: **Approve This Meeting**. Add, remove, or move: **Approve This Change**. Cancel: **Approve Cancellation**. |
| Location | Display text only, not a room reservation. |
| Teams meeting | Requests `teamsForBusiness`; a missing join URL is reported as unverified. |

Deferred: contact lookup, room booking, attendee-type editing, mail, RSVP,
Busy/OOF, generic Work IQ access, cancellation comments, past-meeting search,
and complex or editable series.

## Step 1: Check the prerequisites

Install:

1. [Azure Developer CLI (`azd`)](https://learn.microsoft.com/azure/developer/azure-developer-cli/install-azd)
   **1.32.0 or later**.
2. [Azure CLI (`az`)](https://learn.microsoft.com/cli/azure/install-azure-cli)
   **2.80 or later**.
3. Python 3.11 or later. The hosted runtime is Python 3.13, as declared in
   `azure.yaml`.
4. [PowerShell 7 or later](https://learn.microsoft.com/powershell/scripting/install/installing-powershell).

Install the `azure.ai.agents` azd extension at **1.0.0-beta.18 or later**, as
required by `azure.yaml`:

```powershell
azd ext install azure.ai.agents
```

If it is already installed, update it instead:

```powershell
azd ext upgrade azure.ai.agents
```

You also need:

- Access to create or reuse a Microsoft Foundry resource, project, and model
  deployment.
- The provisioning identity needs permission to create or select the declared
  Azure resources. Calendar Assistant does not grant that permission to itself.
- A tenant that supports hosted M365 agents and Work IQ.
- Required Microsoft 365 licenses and tenant policies for the manager and hired
  agent-user.
- Tenant-admin approval and consent for the published app and its
  `WorkIQAgent.Ask` scope.
- The agent hired for the intended manager.
- The manager's primary calendar shared with the agent-user at the access level
  required for the selected operations. Read sharing alone does not grant
  create permission; meeting creation requires effective calendar write access.

Manager assignment, calendar sharing, admin consent, app publication, and
hiring are separate from Azure deployment. The runtime does not grant roles,
change permissions, publish the M365 app, or hire itself.

## Step 2: Sign in and select an environment

Run all remaining commands in PowerShell 7 from the directory containing this
README. Sign both CLIs into the tenant where you will deploy and publish the
agent, then create or select an azd environment:

```powershell
az login --tenant <tenant-id>
azd auth login --tenant-id <tenant-id>
azd version
azd extension list
azd env list
azd env new <environment-name>   # or: azd env select <existing-name>
```

The selected environment stores the application's resource choices. A different
environment name does not create a separately named hosted agent in the same
Foundry project; the service name is fixed in `azure.yaml`.

## Step 3: Provision and deploy

```powershell
azd provision
azd deploy
azd ai agent show
```

The interactive pre-provision hook selects existing resources when names match
or prepares new resources otherwise. It preserves the selected region and an
existing model deployment's name, model, version, SKU, and capacity. New model
deployments use a catalog default version that supports the configured SKU.
Review the selected subscription, location, resource names, model version, SKU,
and capacity before approving provisioning. New resources, model deployments,
hosted-agent compute, model inference, and Microsoft 365 licensing can incur
charges.

The hosted service receives:

| Setting | Purpose |
| --- | --- |
| `FOUNDRY_PROJECT_ENDPOINT` | Foundry project used by the typed interpreter. |
| `AZURE_AI_MODEL_DEPLOYMENT_NAME` | Selected model deployment. |
| `AGENTAPPLICATION__...__AGENTIC__...` | Native Work IQ user authorization configuration. |

## Step 4: Publish and create an instance

Deployment and Microsoft 365 publication are separate. Review the
`services.calendar-assistant-autopilot.activity.publish` block in
[`azure.yaml`](azure.yaml), then publish:

```powershell
azd ai agent publish
```

Tenant publication requires an IT administrator to approve the app and its
requested Work IQ permission. Have an **AI Administrator** or **Global
Administrator** approve the **Calendar Assistant Autopilot** blueprint in
[Agents in the Microsoft 365 admin center](https://admin.cloud.microsoft/?#/agents/all/requested).
After approval, create or hire an instance for the intended manager through
Teams **Apps > Agents for your team**.

Publishing is not performed by `azd deploy`, and publishing or approval does
not create an instance. Verify `azd ai agent show` reports the intended hosted
agent and version. See the current
[Autopilot publication workflow](https://learn.microsoft.com/azure/foundry/agents/how-to/agent-365).

The identities have different jobs:

| Identity | Responsibility |
| --- | --- |
| Human deployer | Selects the Azure tenant/subscription/environment and runs provision/deploy/publish commands. |
| Hosted runtime managed identity | Invokes the Foundry project/model for typed interpretation. |
| Hired agent-user | Receives Work IQ user authorization and calendar access in Microsoft 365. |
| Assigned manager | Uses the personal chat and explicitly approves meeting creation, changes, and cancellation. |

## Step 5: Share the primary calendar and verify access

Share the assigned manager's **primary calendar** with the email address of the
**hired agent-user**. Do not share it with the hosted runtime managed identity,
the blueprint service principal, or the human deployer.

In Outlook on the web:

1. Open **Calendar**.
2. Under **Calendars**, right-click the manager's primary calendar, normally
   named **Calendar**, and select **Sharing and permissions**.
3. Enter the hired agent-user's email address.
4. Select the least access needed:
   - **Can view titles and locations** supports Calendar Assistant reads and
     availability checks.
   - **Can edit** is required for effective meeting creation, subject to tenant
     consent and policy.
5. Select **Share**.

Do not grant **Delegate** unless a separate application requirement needs it.
Do not publish an HTML or ICS calendar link for Calendar Assistant; published
calendars are read-only and are not how Work IQ accesses the manager's
calendar. See
[Share your calendar in Outlook on the web](https://support.microsoft.com/en-us/outlook/share-your-calendar-in-outlook-on-the-web).

Sharing does not require an OAuth command, credential exchange, or calendar ID
registration in the chat. It changes Microsoft 365 permissions for the hired
agent-user. Calendar Assistant does not receive a sharing event or poll for
permission changes in the background; a supported calendar request checks
access through its own bounded read.

Open the personal Teams chat with the hired instance. The assistant first
uses a valid named IANA timezone supplied by Teams activity metadata and
continues setup automatically without reading the calendar. If Teams does not
supply valid timezone metadata on the first message, send another message
after the Teams client provides it; the assistant does not guess a timezone or
accept a free-form alias as confirmation. The assistant answers the first
message directly instead of prepending a separate greeting or setup guide.

After sharing, ask the supported calendar question again. A valid briefing or
manager-availability request uses that requested bounded read to verify access
and answers only when the read succeeds. An empty successful read also records
the connection as ready. Invalid, incomplete, ambiguous, or over-wide requests
are rejected before any calendar access. Calendar operations return one result
instead of sending a separate read-scope notice first.

Setup-only help and ordinary current-status questions do not volunteer prior
read history or a no-fresh-check narration. A current-status question explains
that the user can ask Calendar Assistant to check the connection without
running an automatic probe.
Saved access results are described only when the user explicitly asks about
the last check or access history.

For an optional standalone diagnostic, ask Calendar Assistant in natural
language to check current calendar access. This is not a required setup step.
It performs a read-only probe against the verified manager's default calendar.
The bounded probe requests at most one event's start and end, does not show
event details, and records the successful check time in conversation state. It
does not prove write access.
If sharing is changed or revoked later, the next calendar operation can fail
and show the sharing steps again. Transient service failures do not claim that
sharing was revoked and do not clear a prior successful status.
Malformed or conflicting read failures also preserve the prior status and give
conditional sharing and retry guidance without issuing another calendar call.

Calendar Assistant reads and writes only the verified manager's primary/default
calendar. It does not enumerate, aggregate, or let the user select secondary or
additional shared calendars. Sharing more than one calendar does not expand
Calendar Assistant's scope.

Manager assignment, blueprint approval, Work IQ consent, instance hiring, and
calendar sharing are separate requirements. A successful connection check
confirms the read path only after the other setup requirements are in place.

## Step 6: Use the assistant

Use normal language:

```text
What's on my calendar tomorrow?
When am I free this Friday from noon to 2 PM?
Find 45 minutes when person@example.com and I are both free next week.
Schedule Coffee Chat Friday from noon to 12:30 PM as a Teams meeting.
```

Calendar reads verify access as part of the requested bounded operation; the
standalone connection check is optional. A new complete meeting request
replaces only an unapproved natural preview. Existing one-time meetings can be
found, viewed, moved, cancelled, or updated by adding or removing one required
attendee after the applicable preview and approval.

## Update and verify

From this sample's directory, prepare a local environment and run the offline
checks. On Windows, the tests need the `tzdata` package installed below; this
local prerequisite does not change `requirements.txt` or the hosted runtime.

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -m pip install tzdata
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
.\.venv\Scripts\python.exe -m compileall -q agent main.py
```

The offline tests mock identity, model, and provider effects; no Azure or
Microsoft 365 access is needed.

For a deployment update:

```powershell
azd package
azd deploy
.\scripts\stop-agent-sessions.ps1 -AgentName calendar-assistant-autopilot
azd ai agent show --output json
```

`azd package` is local packaging; it does not provision, upload, publish, or
change Microsoft 365 data. Review the package contents before deployment.

Existing hosted sessions may remain attached to the previous sandbox after a
redeployment. Stop them so the next invocation uses the latest active version;
this preserves the logical session and persisted state. Pass `-Environment`
when targeting a non-current azd environment. Do not delete sessions as an
update step.

For a deployed update, confirm the selected azd environment before deployment,
then compare the service/version reported by `azd ai agent show` with the
intended deployment. Publish a new M365 app version only when the app package or
manifest change requires it. Redeployment, publication, admin approval, hiring,
and conversation-state lifecycle are distinct operations; do not clear state
as a blanket update step.

## Troubleshooting

- **Setup is blocked:** verify the chat is personal, the sender is the assigned
  manager, and the hired agent-user identity is current.
- **Connection check is denied:** verify the primary calendar is shared with
  the hired agent-user email—not the runtime identity or deployer—and check
  tenant consent, Work IQ availability, licensing, and tenant sharing policy. A
  manager relationship does not itself grant calendar access.
- **Another calendar is missing:** Calendar Assistant uses only the
  verified manager's primary/default calendar. Secondary calendars and other
  shared calendars are not enumerated or combined.
- **Reads work but creation is denied:** verify the agent-user has effective
  **Can edit** access. **Can view titles and locations** is read-only and is
  insufficient for creation.
- **A create result is uncertain:** inspect the calendar before trying again.
  Calendar Assistant preserves the no-retry barrier.
- **Stored state is unavailable:** reconcile or clear the unsupported state
  outside the conversation. Calendar Assistant does not reset state or retry
  an uncertain meeting write automatically.

Local compilation and local validation cannot certify hosted identity,
tenant policy, storage durability, invitation delivery, service load, every
model paraphrase, or general availability of preview SDK components.

## References

- [Hello World Autopilot](https://github.com/microsoft-foundry/foundry-samples/tree/main/samples/python/autopilot-agents/hello-world)
- [Meeting Assistant Autopilot](https://github.com/microsoft-foundry/foundry-samples/tree/main/samples/python/autopilot-agents/meeting-assistant)
- [What is an Autopilot in Microsoft Foundry?](https://learn.microsoft.com/azure/foundry/agents/concepts/autopilot-overview)
- [Deploy a hosted agent](https://learn.microsoft.com/azure/foundry/agents/how-to/deploy-hosted-agent)
- [Publish an Autopilot in Microsoft Agent 365](https://learn.microsoft.com/azure/foundry/agents/how-to/agent-365)
- [Work IQ setup](https://learn.microsoft.com/microsoft-365/copilot/extensibility/work-iq/mcp/quickstart/foundry)
