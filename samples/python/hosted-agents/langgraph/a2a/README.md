# LangGraph Agent-to-Agent (A2A) on Foundry hosted agents

A two-agent [LangGraph](https://langchain-ai.github.io/langgraph/) sample that
illustrates the LangGraph **Responses** hosting and `AzureAIProjectToolbox`
wiring patterns for a two-agent **agent-to-agent (A2A)** pair on Microsoft
Foundry hosted agents.

> [!IMPORTANT]
> **Current hosted-A2A protocol limitation:** Deployed end-to-end A2A delegation
> between these two manifests is **unverified** under Foundry's current hosted
> A2A contract. Specifically:
> - `a2a-executor` serves the **Responses** container protocol only
>   (`ResponsesHostServer`) with a pre-existing declarative
>   `agentEndpoint` / `agentCard` manifest; it does **not** serve the native A2A
>   v1.0 passthrough routes (`POST /a2a`, `/.well-known/agent-card.json`)
>   described in the [hosted-agent A2A passthrough contract](https://learn.microsoft.com/en-us/azure/foundry/agents/concepts/hosted-agent-contract#a2a-passthrough-preview).
> - `a2a-caller/azure.yaml` declares its toolbox tool with `type: a2a_preview`
>   (documented by Foundry as A2A **v0.3** — see [Agent-to-Agent tool](https://learn.microsoft.com/en-us/azure/foundry/agents/how-to/tools/agent-to-agent))
>   alongside `agentCard/v1.0` paths, whereas Foundry hosted agents support A2A
>   **v1.0 only**.
>
> Migrating this pair to native A2A v1.0 passthrough and a v1.0-compatible tool
> declaration is tracked separately. Today, `a2a-executor` runs over
> `/responses` (with its local `calculator` tool) and `a2a-caller` demonstrates
> loading a Foundry Toolbox over MCP via `AzureAIProjectToolbox`.

## The two agents

| Folder | Agent | Role |
| --- | --- | --- |
| [`a2a-executor/`](a2a-executor/README.md) | `math-expert` | **Math expert.** A LangGraph Responses agent (`ResponsesHostServer`) whose pre-existing `azure.yaml` also declares `agentEndpoint` (`responses`, `a2a`) and `agentCard`. |
| [`a2a-caller/`](a2a-caller/README.md) | `concierge` | **Concierge.** A LangGraph Responses agent that loads tools from a Foundry **Toolbox** (`a2a_preview` in `azure.yaml`) over MCP via `AzureAIProjectToolbox`. |

### How A2A is wired

- **Executor (`a2a-executor`)** — the Python entrypoint is a plain LangGraph
  Responses agent (`ResponsesHostServer`, `/responses` only). Its pre-existing
  [`a2a-executor/azure.yaml`](a2a-executor/azure.yaml) declares `agentEndpoint`
  (`responses`, `a2a`) and `agentCard`, without a native `/a2a` container route.
- **Caller (`a2a-caller`)** — [`a2a-caller/azure.yaml`](a2a-caller/azure.yaml)
  declares a `RemoteA2A` **connection** plus a **toolbox** containing an
  `a2a_preview` tool. At runtime the container loads the toolbox over MCP via
  `AzureAIProjectToolbox` (backed by `langchain-mcp-adapters`) and passes the
  discovered tools to LangGraph.

## Scaffolding into an azd project

Each agent is self-contained (its `azure.yaml` sits next to its code),
so you scaffold **two sibling azd projects** from these manifests with
`azd ai agent init -m <manifest>` (both targeting the same Foundry project).
Because the caller's A2A connection must point at the executor's *live*
endpoint, the executor is **provisioned and deployed first** — then the caller
is scaffolded into its own sibling directory and pointed at the real endpoint.

### Step 1 — Scaffold, provision, and deploy the executor

From an **empty directory**:

```bash
# Adopts the sample's azure.yaml + src/math-expert
azd ai agent init -m https://github.com/microsoft-foundry/foundry-samples/blob/main/samples/python/hosted-agents/langgraph/a2a/a2a-executor/azure.yaml

# Provision the Foundry project and deploy the executor
cd math-expert   # init roots the project in this subfolder
azd up
```

> [!NOTE]
> If you've already cloned this repository, pass a local path to the manifest instead:
> `azd ai agent init -m <path-to-repo>/samples/python/hosted-agents/langgraph/a2a/a2a-executor/azure.yaml`

### Step 2 — Capture the executor's A2A endpoint

```bash
endpoint=$(azd env get-value FOUNDRY_PROJECT_ENDPOINT)
executorA2A="$endpoint/agents/math-expert/endpoint/protocols/a2a/"
echo "$executorA2A"   # copy this value
```

Or in PowerShell:

```powershell
$endpoint = azd env get-value FOUNDRY_PROJECT_ENDPOINT
$executorA2A = "$endpoint/agents/math-expert/endpoint/protocols/a2a/"
$executorA2A   # copy this value
```

### Step 3 — Scaffold and deploy the caller in a sibling directory

Return to the parent workspace directory (outside `math-expert/`) before
initializing `concierge`, because adopting a unified `azure.yaml` creates a
dedicated project directory (`concierge/`):

```bash
cd ..
azd ai agent init -m https://github.com/microsoft-foundry/foundry-samples/blob/main/samples/python/hosted-agents/langgraph/a2a/a2a-caller/azure.yaml
```

When prompted, select the **existing Foundry project** from Step 1 and paste
the `$executorA2A` value from Step 2 at the `a2a_executor_endpoint` prompt.
Because the executor project is already provisioned, you have its
project-scoped URL ready to store in the caller's `azd` environment.

```bash
# Provision the RemoteA2A connection + toolbox and deploy the caller
cd concierge
azd up
```

## Try it

You can invoke the Responses-only `math-expert` executor directly (from the
`math-expert/` directory), or test `concierge` once pointed at a compatible A2A
endpoint (from the `concierge/` directory):

```bash
# Direct Responses invocation of math-expert (uses its local calculator tool)
azd ai agent invoke math-expert "What is 15 multiplied by 23?"

# Caller invocation (requires an A2A target matching the caller's tool protocol)
azd ai agent invoke concierge "What is 15 multiplied by 23?"
```

Inspect the executor's A2A card endpoint (when exposed by your Foundry project):

```bash
tok=$(az account get-access-token --resource "https://ai.azure.com" --query accessToken -o tsv)
ep=$(azd env get-value FOUNDRY_PROJECT_ENDPOINT)
curl -s -H "Authorization: Bearer $tok" \
    "$ep/agents/math-expert/endpoint/protocols/a2a/agentCard/v1.0" | jq
```

Or in PowerShell:

```powershell
$tok = az account get-access-token --resource "https://ai.azure.com" --query accessToken -o tsv
$ep  = azd env get-value FOUNDRY_PROJECT_ENDPOINT
Invoke-RestMethod -Uri "$ep/agents/math-expert/endpoint/protocols/a2a/agentCard/v1.0" `
    -Headers @{ Authorization = "Bearer $tok" } | ConvertTo-Json -Depth 8
```

## Requirements

- `azd` **>= 1.27.1** and the `azure.ai.agents` extension **>= 1.0.0-beta.9**
  (declarative `agentEndpoint` / `agentCard`).
- A region with Foundry hosted agents + Responses (e.g. `northcentralus`).

## A2A protocol version

Foundry hosted agents support **A2A v1.0 only** (over **JSONRPC** via native
A2A passthrough to `POST /a2a`); v0.3 is not supported for hosted agents.

Note that these sample manifests currently reflect an earlier prototype shape:
- `a2a-executor/azure.yaml` declares `agentEndpoint` (`responses`, `a2a`) +
  `agentCard` alongside a Responses-only `ResponsesHostServer` container.
- `a2a-caller/azure.yaml` declares `type: a2a_preview` (documented as A2A v0.3)
  with `AgentCardPath: /agentCard/v1.0` and `agent_card_path: agentCard/v1.0`.

For current Foundry A2A requirements, see:
- [Hosted-agent A2A passthrough contract](https://learn.microsoft.com/en-us/azure/foundry/agents/concepts/hosted-agent-contract#a2a-passthrough-preview)
- [Agent-to-Agent tool protocol versions](https://learn.microsoft.com/en-us/azure/foundry/agents/how-to/tools/agent-to-agent)
- [Enable incoming A2A on a Foundry agent](https://learn.microsoft.com/en-us/azure/foundry/agents/how-to/enable-agent-to-agent-endpoint)
- [Host an A2A server on Foundry](https://learn.microsoft.com/en-us/azure/foundry/agents/how-to/host-agent-to-agent-server)
