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
> point it at an **independently provisioned A2A v0.3 target** whose card path
> matches your connection and toolbox configuration (and adjust
> `AgentCardPath` / `agent_card_path` if needed). See the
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
    target: '${a2a_executor_endpoint}'   # the executor's A2A endpoint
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
pair is migrated to native A2A v1.0). From an empty directory (or a sibling
directory outside any existing `azd` project):

```bash
# Scaffold + deploy the caller; paste your independently provisioned A2A v0.3 target URL at the a2a_executor_endpoint prompt
azd ai agent init -m https://github.com/microsoft-foundry/foundry-samples/blob/main/samples/python/hosted-agents/langgraph/a2a/a2a-caller/azure.yaml
cd concierge
azd up
```

Or in PowerShell:

```powershell
# Scaffold + deploy the caller; paste your independently provisioned A2A v0.3 target URL at the a2a_executor_endpoint prompt
azd ai agent init -m https://github.com/microsoft-foundry/foundry-samples/blob/main/samples/python/hosted-agents/langgraph/a2a/a2a-caller/azure.yaml
cd concierge
azd up
```

The caller manifest references `${a2a_executor_endpoint}` in the connection
`target`. During `azd ai agent init`, `azd` prompts for `a2a_executor_endpoint`
and stores your value in the active `azd` environment while `azure.yaml`
retains `${a2a_executor_endpoint}` — enter the URL of your independently
provisioned A2A v0.3 target agent (and align `AgentCardPath` /
`agent_card_path` in `azure.yaml` with that target's agent card path).

## Try it

After `azd up` completes against a compatible A2A v0.3 target endpoint, from the
`concierge/` directory:

```bash
azd ai agent invoke concierge "What is 15 multiplied by 23?"
```
