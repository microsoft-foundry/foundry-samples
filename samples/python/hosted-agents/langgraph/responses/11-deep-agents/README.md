# Run multi-step research with Deep Agents

Plan research, delegate focused searches, and save a cited report that you can
revise in a later turn. This sample adapts LangChain's
[Build a deep research agent](https://docs.langchain.com/oss/python/deepagents/deep-research)
tutorial to Microsoft Foundry hosting over the Responses protocol.

## Try these scenarios

- **Bring together evidence from multiple sources.** Give the agent a broad
  research question. It plans the work, delegates focused searches to research
  subagents that use Foundry web search, and saves a report with citations.
- **Continue after a review.** Return to the same conversation with new
  evidence. The graph restores the saved report from its checkpoint and uses
  it to [create a revised version](#download-and-update-reports).
- **Share and verify both report versions.** Publish the original and revised
  reports as separate private Azure Blob snapshots. Download each version with
  Microsoft Entra ID and verify its SHA256 digest.

## How it works

The coordinator saves the request to `/research_request.md`, plans the work, and delegates research instead of searching directly. Research subagents use the tutorial's bounded search loop: two or three searches for simple questions and at most five for complex questions. The coordinator consolidates their citations, writes `/report-v1.md`, and verifies that the report covers the original request.

The agent uses a model deployed in the Foundry project. Its coordinator and research subagent share all tools loaded from the `deep-agents-tools` Toolbox. The Toolbox is declared as an `azure.ai.toolbox` service in `azure.yaml`, and the hosted agent lists it under `uses`, so `azd` deploys the Toolbox before the agent.

The coordinator also has `publish_report(report_name)`, adapted from the
[SDK sample's Blob publication tool](https://github.com/langchain-ai/langchain-azure/blob/c480d810ca96e77860db64ba3403c3bf13d5dfcf/samples/hosting/langgraph-hosted-agents/responses/12_deep_agents/report_export.py).
It reads the selected saved virtual file, uploads a separate private Blob, and
returns its SHA256, Blob name, and unsigned HTTPS Blob URL. Both uploads and
downloads use Microsoft Entra ID; it never generates a SAS or uses account keys. Working
files remain in the existing checkpoint-backed state for later edits; Blob is
an export destination, not a new filesystem or checkpointer.

## Project structure

The application follows the official Deep Research example's modular structure:

```text
src/langgraph-deep-agents/
├── main.py
├── agent.py
├── utils.py
├── report_export.py
├── download_report.py
└── research_agent/
    ├── __init__.py
    ├── prompts.py
    └── tools.py
```

- `main.py` owns the Foundry checkpoint, Responses server, and report-upload credential lifecycle.
- `agent.py` composes the coordinator, research subagent, and planning middleware.
- `utils.py` constructs the Foundry-backed chat model.
- `report_export.py` publishes a saved report without changing its working copy.
- `download_report.py` downloads with the caller's Entra identity and verifies SHA256 before saving.
- `research_agent/prompts.py` contains the research workflow and delegation instructions.
- `research_agent/tools.py` loads the tools exposed by the Foundry Toolbox.

The extra `main.py` is the hosting adaptation that starts the Foundry Responses server, and `report_export.py` adds Blob publication. The existing model helper and research-module layout are preserved.

## Prerequisites

1. Install the [Azure Developer CLI (`azd`)](https://learn.microsoft.com/azure/developer/azure-developer-cli/install-azd).
2. Install the Foundry agent extension with `azd extension install azure.ai.agents`.
3. Authenticate with `azd auth login`.
4. Install Python 3.14.
5. Install [uv](https://docs.astral.sh/uv/getting-started/installation/) 0.11.7
   or later and ensure it is available on `PATH`.
6. Install [Azure CLI](https://learn.microsoft.com/cli/azure/install-azure-cli) and
   authenticate with `az login` for the additional Storage setup below.

## Initialize and provision

```bash
mkdir hosted-langgraph-deep-agent && cd hosted-langgraph-deep-agent
azd ai agent init -m https://github.com/microsoft-foundry/foundry-samples/blob/main/samples/python/hosted-agents/langgraph/responses/11-deep-agents/azure.yaml
```

### Configure private report Storage

The manifest does not create report Storage or grant external Blob permissions.
Use a dedicated private account/container, or create one with the Bash commands
below. Select the Storage subscription explicitly; it can differ from Foundry's
subscription in the same tenant. The resource creator needs Contributor, and an
administrator needs Owner or Role Based Access Control Administrator to assign roles.

| Identity | Role | Scope |
| --- | --- | --- |
| Local developer (the identity used by `DefaultAzureCredential`) | `Storage Blob Data Contributor` | Report container |
| Deployed agent instance identity | `Storage Blob Data Contributor` | Report container |
| Download-only report reader | `Storage Blob Data Reader` | Report container |

```bash
SUBSCRIPTION_ID="<storage-subscription-id>"
LOCATION="<azure-region>"
REPORT_RESOURCE_GROUP="<dedicated-report-resource-group>"
REPORT_STORAGE_ACCOUNT="<globally-unique-storage-account>"
REPORT_STORAGE_CONTAINER="reports"
DEVELOPER_PRINCIPAL_ID="<local-developer-object-id>"

az group create --subscription "$SUBSCRIPTION_ID" --name "$REPORT_RESOURCE_GROUP" --location "$LOCATION"
az storage account create --subscription "$SUBSCRIPTION_ID" --resource-group "$REPORT_RESOURCE_GROUP" --name "$REPORT_STORAGE_ACCOUNT" --location "$LOCATION" --sku Standard_LRS --kind StorageV2 --https-only true --min-tls-version TLS1_2 --allow-blob-public-access false --allow-shared-key-access false
az storage container-rm create --subscription "$SUBSCRIPTION_ID" --resource-group "$REPORT_RESOURCE_GROUP" --storage-account "$REPORT_STORAGE_ACCOUNT" --name "$REPORT_STORAGE_CONTAINER" --public-access off
azd env set AZURE_STORAGE_ACCOUNT_NAME "$REPORT_STORAGE_ACCOUNT"
azd env set AZURE_STORAGE_CONTAINER_NAME "$REPORT_STORAGE_CONTAINER"
REPORT_STORAGE_ID=$(az storage account show --subscription "$SUBSCRIPTION_ID" --resource-group "$REPORT_RESOURCE_GROUP" --name "$REPORT_STORAGE_ACCOUNT" --query id -o tsv)
REPORT_CONTAINER_SCOPE="$REPORT_STORAGE_ID/blobServices/default/containers/$REPORT_STORAGE_CONTAINER"
az role assignment create --subscription "$SUBSCRIPTION_ID" --assignee-object-id "$DEVELOPER_PRINCIPAL_ID" --assignee-principal-type User --role "Storage Blob Data Contributor" --scope "$REPORT_CONTAINER_SCOPE"
```

With existing Storage, skip the three resource-creation commands. For an
interactive developer, find the object ID with `az ad signed-in-user show --query
id -o tsv`; for a service principal, use its object ID and change
`--assignee-principal-type` to `ServicePrincipal`. Allow time for RBAC propagation.
For a separate download-only user, have the Storage administrator run:

```bash
REPORT_READER_PRINCIPAL_ID="<download-user-object-id>"
az role assignment create --subscription "$SUBSCRIPTION_ID" --assignee-object-id "$REPORT_READER_PRINCIPAL_ID" --assignee-principal-type User --role "Storage Blob Data Reader" --scope "$REPORT_CONTAINER_SCOPE"
```

This grants access to all reports in that container, not per-user report isolation;
use separate containers or an independently authorized download service if users
must be isolated from one another.

PowerShell equivalent for existing private Storage:

```powershell
$SUBSCRIPTION_ID = "<storage-subscription-id>"
$REPORT_RESOURCE_GROUP = "<report-resource-group>"
$REPORT_STORAGE_ACCOUNT = "<storage-account>"
$REPORT_STORAGE_CONTAINER = "reports"
$DEVELOPER_PRINCIPAL_ID = "<local-developer-object-id>"
azd env set AZURE_STORAGE_ACCOUNT_NAME $REPORT_STORAGE_ACCOUNT
azd env set AZURE_STORAGE_CONTAINER_NAME $REPORT_STORAGE_CONTAINER
$REPORT_STORAGE_ID = az storage account show --subscription $SUBSCRIPTION_ID --resource-group $REPORT_RESOURCE_GROUP --name $REPORT_STORAGE_ACCOUNT --query id -o tsv
$REPORT_CONTAINER_SCOPE = "$REPORT_STORAGE_ID/blobServices/default/containers/$REPORT_STORAGE_CONTAINER"
az role assignment create --subscription $SUBSCRIPTION_ID --assignee-object-id $DEVELOPER_PRINCIPAL_ID --assignee-principal-type User --role "Storage Blob Data Contributor" --scope $REPORT_CONTAINER_SCOPE
```

For a separate download-only user:

```powershell
$REPORT_READER_PRINCIPAL_ID = "<download-user-object-id>"
az role assignment create --subscription $SUBSCRIPTION_ID --assignee-object-id $REPORT_READER_PRINCIPAL_ID --assignee-principal-type User --role "Storage Blob Data Reader" --scope $REPORT_CONTAINER_SCOPE
```

Then provision and deploy the existing Foundry services:

```bash
azd up
```

`azd up` provisions the Foundry project and model, then deploys the connection-free web-search Toolbox and hosted agent together. No external search API key is required.

## Run locally

```bash
azd ai agent run --no-client
```

In another terminal:

```bash
azd ai agent invoke --local "Compare the latest approaches to small language models on consumer devices, publish the report, and return its Blob URL and SHA256 for Entra-authenticated download."
```

The local server also accepts Responses requests at `http://localhost:8088/responses`.

When running `python main.py` directly, set `REPORT_STORAGE_ACCOUNT_URL` and
`REPORT_STORAGE_CONTAINER` in `.env`, as shown in `.env.example`. `azd` maps them
from `AZURE_STORAGE_ACCOUNT_NAME` and `AZURE_STORAGE_CONTAINER_NAME` automatically.
Local runs still need the cloud model, deployed Toolbox, private container, and
the developer's separate Blob permissions.

## Deploy

```bash
azd deploy
```

Before hosted invocation, have the Storage administrator assign the data role
to the deployed agent's **instance identity**, separately from the developer:

```bash
AGENT_PRINCIPAL_ID=$(azd ai agent show langgraph-deep-agents -o json | python -c 'import json,sys; print(json.load(sys.stdin)["instance_identity"]["principal_id"])')
az role assignment create --subscription "$SUBSCRIPTION_ID" --assignee-object-id "$AGENT_PRINCIPAL_ID" --assignee-principal-type ServicePrincipal --role "Storage Blob Data Contributor" --scope "$REPORT_CONTAINER_SCOPE"
```

```powershell
$AGENT_PRINCIPAL_ID = (azd ai agent show langgraph-deep-agents -o json | ConvertFrom-Json).instance_identity.principal_id
az role assignment create --subscription $SUBSCRIPTION_ID --assignee-object-id $AGENT_PRINCIPAL_ID --assignee-principal-type ServicePrincipal --role "Storage Blob Data Contributor" --scope $REPORT_CONTAINER_SCOPE
```

Do not grant the project's identity or blueprint instead. `azd deploy` does not
configure these external grants. Recheck the instance principal after deployment,
wait for propagation, and then invoke:

```bash
azd ai agent invoke "Compare recent on-device small language models on memory use, latency, and quality. Delegate research on those topics and reconcile claims across sources. Save and publish the cited report, then return its Blob URL and SHA256."
```

See [Microsoft Foundry hosted agents](https://learn.microsoft.com/azure/foundry/agents/how-to/deploy-hosted-agent) for the complete deployment workflow.

## Debug in VS Code

Open this sample folder in VS Code, run `uv sync --frozen` from `src/langgraph-deep-agents`, select `src/langgraph-deep-agents/.venv` as the Python interpreter, and create `.env` from `.env.example`. Press **F5** to start the server under `debugpy` and open Foundry Toolkit Agent Inspector.

Complete the model, Toolbox, private Storage, and developer Blob-access setup
before F5. The Toolkit does not grant external Storage permissions.

## Download and update reports

Sign in with `az login` as an authorized report reader, then run the included
downloader from `src/langgraph-deep-agents`. Opening the Blob URL directly in a
browser does not automatically authenticate.

```bash
uv run --frozen python download_report.py --blob-url "<blob_url>" --sha256 "<sha256>" --output "/path/outside/repository/report-v1.md"
```

The downloader uses `DefaultAzureCredential` and your own Entra identity. It
rejects SAS URLs and verifies the returned SHA256 before writing a file. For an
Azure CLI download, use the `blob_name` returned by `publish_report`:

```bash
az storage blob download --account-name "$REPORT_STORAGE_ACCOUNT" --container-name "$REPORT_STORAGE_CONTAINER" --name "<blob_name>" --file "/path/outside/repository/report-v1.md" --auth-mode login
```

Unlike the included downloader, the Azure CLI command does not compare SHA256;
check the downloaded digest separately.

After reviewing the report, return to the same conversation and session. Send
a follow-up request that requires the agent to use the saved report.

```text
Read /report-v1.md and find an additional source on memory use. Copy the original
to /report-v2.md, then revise the copy to explain whether the new evidence changes
the comparison. Publish the revised report and return its Blob URL and SHA256.
```

Download the revised report with your Entra identity. Check that it cites the
new source, and use the original URL and digest to verify that the first
published version is unchanged. For direct Responses API calls, pass the
latest response ID as `previous_response_id` and reuse the hosted session ID.

Publication failures leave the saved report editable and return no URL. Download
access is evaluated using the downloader's Entra identity and current Blob RBAC,
not possession of a link. Reports have no automatic expiry: delete your test
exports explicitly, and remove separately created Storage resources when no
longer needed. `azd down` does not remove those resources.

## Telemetry and logging

Connect Application Insights to your Foundry project to view hosted traces; for
local export, optionally set `APPLICATIONINSIGHTS_CONNECTION_STRING`. The host
captures message and tool content in traces by default, while the sample's INFO
logs omit report contents. For sensitive production workloads, set
`OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT=false` to keep spans without
capturing content.
