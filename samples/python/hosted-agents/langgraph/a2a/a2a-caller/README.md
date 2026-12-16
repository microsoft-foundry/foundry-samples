# LangGraph A2A Caller — Concierge (Responses)

A [LangGraph](https://langchain-ai.github.io/langgraph/) concierge agent hosted
on Foundry over the **Responses protocol** using
[`langchain_azure_ai.agents.hosting`](https://github.com/langchain-ai/langchain-azure/tree/main/libs/azure-ai/langchain_azure_ai/agents/hosting),
showing how to load a Foundry Toolbox over MCP via `AzureAIProjectToolbox` to
delegate specialist questions to a remote A2A agent.

This is the **caller** half of the A2A pair.

> [!IMPORTANT]
> Deployed end-to-end A2A delegation against the sibling
> [`a2a-executor`](../a2a-executor/README.md) is currently **unverified**: this
> manifest declares `type: a2a_preview` (documented by Foundry as A2A **v0.3** —
> see [Agent-to-Agent tool](https://learn.microsoft.com/en-us/azure/foundry/agents/how-to/tools/agent-to-agent))
> with `agentCard/v1.0` metadata, and `a2a-executor` hosts a Responses-only
> container without native A2A passthrough routes (`POST /a2a`,
> `GET /a2a/.well-known/agent-card.json`). To run `concierge` end to end today,
> point it at an **independently provisioned A2A v0.3 target** (see
> [Compatible target prerequisites](#compatible-target-prerequisites) for
> authentication and automatic card discovery settings). See the
> [parent README](../README.md#a2a-protocol-version) for the current hosted A2A
> contract.

## How it works

### LangGraph agent

The agent is built with `langchain.agents.create_agent(model, tools=[...])` and
a concierge system prompt. The LLM decides when to call the delegation tool. See
[main.py](src/concierge/main.py).

### Delegation over A2A (the key part)

Delegation tools are loaded at startup from a Foundry **Toolbox** over MCP using
`langchain_azure_ai.tools.AzureAIProjectToolbox` (backed by
[`langchain-mcp-adapters`](https://github.com/langchain-ai/langchain-mcp-adapters)):

```python
async with AzureAIProjectToolbox(
    project_endpoint=os.environ["FOUNDRY_PROJECT_ENDPOINT"],
    toolbox_name=os.environ["TOOLBOX_NAME"],
    credential=credential,
) as toolbox:
    tools = await toolbox.get_tools()
```

The toolbox itself is declared **declaratively** in
[azure.yaml](azure.yaml), not in code:

```yaml
services:
  math-expert-a2a:
    host: azure.ai.connection
    uses:
      - ai-project
    category: RemoteA2A
    target: '${a2a_executor_endpoint}'   # independently provisioned target's A2A base URL
    authType: UserEntraToken
    audience: https://ai.azure.com
    metadata:
      AgentCardPath: /agentCard/v1.0
  a2a-delegation-tools:
    host: azure.ai.toolbox
    uses:
      - ai-project
      - math-expert-a2a
    description: Toolbox exposing the math-expert A2A executor agent.
    tools:
      - type: a2a_preview
        name: math_expert
        description: Delegates arithmetic and math questions to the math-expert A2A agent.
        connection: math-expert-a2a
        agent_card_path: agentCard/v1.0
```

`azd` provisions the `RemoteA2A` connection + toolbox; the running container
loads the toolbox's `math_expert` tool over MCP and hands it to LangGraph.

### Agent hosting

The compiled graph is hosted with `ResponsesHostServer`, which exposes the
OpenAI-compatible Responses endpoint at `/responses`. Conversation state is
managed server-side by the platform via `previous_response_id`.

## Scaffolding into an azd project

The caller depends on an already-provisioned **A2A v0.3** target endpoint (do
**not** wire it to the Responses-only sibling `math-expert` endpoint until the
pair is migrated to native A2A v1.0).

### Compatible target prerequisites

By default, `a2a-caller/azure.yaml` configures the `RemoteA2A` connection with
`authType: UserEntraToken` and `audience: https://ai.azure.com` alongside
`type: a2a_preview` (A2A v0.3), so using the manifest's default auth requires
an A2A **v0.3** target that accepts delegated Microsoft Entra ID tokens for
`https://ai.azure.com`. One
concrete compatible target is a **non-hosted Microsoft Foundry agent** (for
example, a Foundry prompt agent) with
[incoming A2A enabled](https://learn.microsoft.com/en-us/azure/foundry/agents/how-to/enable-agent-to-agent-endpoint):

- **Target URL (`a2a_executor_endpoint`):** Use the target agent's A2A base
  path:
  `https://{account}.services.ai.azure.com/api/projects/{project}/agents/{agent}/endpoint/protocols/a2a`.
- **Authentication:** Ensure the delegated Microsoft Entra calling identity has
  permission to invoke the target Foundry agent (for example, the **Foundry
  Agent Consumer** or **Foundry User** role on the target project). If you
  target a non-Foundry A2A v0.3 server with a different auth mechanism (such as
  API key or OAuth), replace the connection's authentication configuration in
  `azure.yaml` with the settings required for that mode (for example,
  custom-key headers for API-key auth or OAuth client settings; `audience`
  applies only to token-based modes that use it) — see
  [Agent2Agent (A2A) authentication](https://learn.microsoft.com/en-us/azure/foundry/agents/concepts/agent-to-agent-authentication)
  and [Create an A2A connection](https://learn.microsoft.com/en-us/azure/foundry/agents/how-to/tools/agent-to-agent#create-an-a2a-connection).
- **Agent card discovery:** For Foundry-to-Foundry connections, Microsoft
  Foundry's [Agent-to-Agent tool guidance](https://learn.microsoft.com/en-us/azure/foundry/agents/how-to/tools/agent-to-agent)
  uses **automatic card discovery** rather than an explicit card path. Because
  the manifest template currently sets prototype v1.0 overrides
  (`metadata.AgentCardPath: /agentCard/v1.0` and `agent_card_path: agentCard/v1.0`)
  alongside `type: a2a_preview` (v0.3), remove those explicit card-path
  overrides in your scaffolded `azure.yaml` by default before running `azd up`
  (this applies to both non-hosted Foundry targets — whose v0.3 card you can
  verify directly at `<target-base-url>/agentCard/v0.3` — and external A2A v0.3
  servers serving the standard `/.well-known/agent-card.json` path). Specify an
  explicit card path only when targeting an external A2A v0.3 server whose card
  is hosted at a custom (non-default) location. If an external target requires
  authentication to read its agent card, also set
  `send_credentials_for_agent_card: true` on the `a2a_preview` tool (see
  [Credentials for the agent card request](https://learn.microsoft.com/en-us/azure/foundry/agents/concepts/agent-to-agent-authentication#credentials-for-the-agent-card-request)).

From an empty directory (or a sibling directory outside any existing `azd`
project):

```bash
# Scaffold the caller; paste your compatible A2A v0.3 target base URL at the a2a_executor_endpoint prompt
azd ai agent init -m https://github.com/microsoft-foundry/foundry-samples/blob/main/samples/python/hosted-agents/langgraph/a2a/a2a-caller/azure.yaml
cd concierge
# Remove the template's v1.0 AgentCardPath / agent_card_path overrides in azure.yaml by default
# (set an explicit path only for custom card locations; adjust connection auth if non-Foundry)
azd up
```

Or in PowerShell:

```powershell
# Scaffold the caller; paste your compatible A2A v0.3 target base URL at the a2a_executor_endpoint prompt
azd ai agent init -m https://github.com/microsoft-foundry/foundry-samples/blob/main/samples/python/hosted-agents/langgraph/a2a/a2a-caller/azure.yaml
cd concierge
# Remove the template's v1.0 AgentCardPath / agent_card_path overrides in azure.yaml by default
# (set an explicit path only for custom card locations; adjust connection auth if non-Foundry)
azd up
```

The caller manifest references `${a2a_executor_endpoint}` in the connection
`target`. During `azd ai agent init`, `azd` prompts for `a2a_executor_endpoint`
and stores your value in the active `azd` environment while `azure.yaml`
retains `${a2a_executor_endpoint}` — enter the URL of your independently
provisioned A2A v0.3 target agent, remove the template's v1.0 `AgentCardPath` /
`agent_card_path` overrides in `azure.yaml` by default (for both Foundry
automatic card discovery and standard `/.well-known/agent-card.json` external
targets), and specify an explicit card path only for an external server with a
custom card location.

## Try it

After `azd up` completes against a compatible A2A v0.3 target endpoint, from the
`concierge/` directory:

```bash
azd ai agent invoke concierge "What is 15 multiplied by 23?"
```
