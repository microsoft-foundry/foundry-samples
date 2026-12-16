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
>   v1.0 passthrough routes (`POST /a2a`, `GET /a2a/.well-known/agent-card.json`)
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
so each manifest is scaffolded into its own `azd` project directory with
`azd ai agent init -m <manifest>`. Because of the protocol mismatch noted above,
exercise the Responses-only `math-expert` executor directly, and point
`concierge` at an **independently provisioned A2A v0.3 target endpoint** with
compatible authentication and card discovery settings until the pair is
migrated to native A2A v1.0.

### Executor (`a2a-executor`) — Scaffold, deploy, and invoke over Responses

From an **empty directory**:

```bash
# Adopts the sample's azure.yaml + src/math-expert
azd ai agent init -m https://github.com/microsoft-foundry/foundry-samples/blob/main/samples/python/hosted-agents/langgraph/a2a/a2a-executor/azure.yaml

# Provision the Foundry project and deploy the executor
cd math-expert   # init roots the project in this subfolder
azd up

# Direct Responses invocation of math-expert (uses its local calculator tool)
azd ai agent invoke math-expert "What is 15 multiplied by 23?"
```

> [!NOTE]
> If you've already cloned this repository, pass a local path to the manifest instead:
> `azd ai agent init -m <path-to-repo>/samples/python/hosted-agents/langgraph/a2a/a2a-executor/azure.yaml`

### Caller (`a2a-caller`) — Scaffold and deploy against a compatible A2A v0.3 target

Ensure you already have a compatible **A2A v0.3** target endpoint (do **not**
point `concierge` at the Responses-only `math-expert` endpoint above). Because
`a2a-caller/azure.yaml` uses `authType: UserEntraToken` with
`audience: https://ai.azure.com` and `type: a2a_preview` (A2A v0.3), one
concrete compatible target is a **non-hosted Foundry agent** (such as a prompt
agent) with [incoming A2A enabled](https://learn.microsoft.com/en-us/azure/foundry/agents/how-to/enable-agent-to-agent-endpoint)
and access granted to the delegated calling identity (for example, **Foundry
Agent Consumer** or **Foundry User**), using its A2A base path
`https://{account}.services.ai.azure.com/api/projects/{project}/agents/{agent}/endpoint/protocols/a2a`.
See [`a2a-caller/README.md`](a2a-caller/README.md#compatible-target-prerequisites)
for authentication and automatic card discovery details before deploying.

From a parent workspace directory outside `math-expert/` (if you just ran the
executor walkthrough above and are still inside `math-expert/`, run `cd ..`
first — adopting a unified `azure.yaml` creates a dedicated `concierge/`
directory):

```bash
azd ai agent init -m https://github.com/microsoft-foundry/foundry-samples/blob/main/samples/python/hosted-agents/langgraph/a2a/a2a-caller/azure.yaml
```

When prompted, select your Foundry project and enter the independently
provisioned A2A v0.3 target URL at the `a2a_executor_endpoint` prompt (`azd`
stores that value in the active `azd` environment while `azure.yaml` retains
`${a2a_executor_endpoint}`).

```bash
# Enter the scaffolded project, remove the template's v1.0 AgentCardPath / agent_card_path
# overrides in azure.yaml by default (set an explicit path only for custom card locations;
# adjust connection auth if non-Foundry), then provision and deploy the caller
cd concierge
azd up

# Invoke concierge against your compatible A2A v0.3 target
azd ai agent invoke concierge "What is 15 multiplied by 23?"
```

## Requirements

- `azd` **>= 1.27.1** and the `azure.ai.agents` extension **>= 1.0.0-beta.9**
  (declarative `agentEndpoint` / `agentCard`).
- A region with Foundry hosted agents + Responses (e.g. `northcentralus`).

## A2A protocol version

Foundry hosted agents support **A2A v1.0 only** (over **JSONRPC** via native
A2A passthrough to `POST /a2a` and `GET /a2a/.well-known/agent-card.json`);
v0.3 is not supported for hosted agents.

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
