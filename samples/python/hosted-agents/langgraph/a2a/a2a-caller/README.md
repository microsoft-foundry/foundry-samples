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
> container without native A2A passthrough routes (`POST /a2a`). See the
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

The caller depends on the executor's *live* A2A endpoint, so the executor is
provisioned **first**, then the caller is pointed at the real endpoint. This
keeps everything within documented azd behavior — no placeholder, no two-phase
re-provision, no hook. Full steps are in the [parent README](../README.md);
in short:

```bash
# 1. Scaffold + deploy the executor
azd ai agent init -m https://github.com/microsoft-foundry/foundry-samples/blob/main/samples/python/hosted-agents/langgraph/a2a/a2a-executor/azure.yaml
cd math-expert
azd up

# 2. Capture its real A2A endpoint
endpoint=$(azd env get-value FOUNDRY_PROJECT_ENDPOINT)
echo "$endpoint/agents/math-expert/endpoint/protocols/a2a/"

# 3. Scaffold + deploy the caller in a sibling directory (select the existing Foundry project and paste the value above at the a2a_executor_endpoint prompt)
cd ..
azd ai agent init -m https://github.com/microsoft-foundry/foundry-samples/blob/main/samples/python/hosted-agents/langgraph/a2a/a2a-caller/azure.yaml
cd concierge
azd up
```

Or in PowerShell:

```powershell
# 1. Scaffold + deploy the executor
azd ai agent init -m https://github.com/microsoft-foundry/foundry-samples/blob/main/samples/python/hosted-agents/langgraph/a2a/a2a-executor/azure.yaml
cd math-expert
azd up

# 2. Capture its real A2A endpoint
$endpoint = azd env get-value FOUNDRY_PROJECT_ENDPOINT
"$endpoint/agents/math-expert/endpoint/protocols/a2a/"

# 3. Scaffold + deploy the caller in a sibling directory (select the existing Foundry project and paste the value above at the a2a_executor_endpoint prompt)
cd ..
azd ai agent init -m https://github.com/microsoft-foundry/foundry-samples/blob/main/samples/python/hosted-agents/langgraph/a2a/a2a-caller/azure.yaml
cd concierge
azd up
```

The caller manifest references `${a2a_executor_endpoint}` in the connection
`target`. During `azd ai agent init`, `azd` prompts for `a2a_executor_endpoint`
and stores your value in the active `azd` environment while `azure.yaml`
retains `${a2a_executor_endpoint}` — so paste the target agent's
*already-provisioned* A2A endpoint (Step 2).

> **Why provision-first?** The executor's A2A endpoint contains the Foundry
> account name, a non-deterministic resource token that does not exist until the
> project is provisioned. Standing the target agent up first gives you a real
> URL to enter during `azd ai agent init`, so no placeholder or two-phase
> environment update is needed.

## Try it

After `azd up` completes with a compatible A2A target endpoint, from the
`concierge/` directory:

```bash
azd ai agent invoke concierge "What is 15 multiplied by 23?"
```
