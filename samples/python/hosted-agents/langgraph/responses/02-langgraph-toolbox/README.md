# What this sample demonstrates

A [LangGraph](https://langchain-ai.github.io/langgraph/) ReAct agent that loads both **tools** and **skills** from a **Foundry Toolbox** in Microsoft Foundry, hosted on Foundry over the **Responses protocol** using [`langchain_azure_ai.agents.hosting`](https://github.com/langchain-ai/langchain-azure/tree/main/libs/azure-ai/langchain_azure_ai/agents/hosting).

This sample demonstrates two independent Toolbox capabilities in one agent:

- **Load tools**: call remote Toolbox tools (`web_search` and the public **Microsoft Learn MCP** server) loaded via `AzureAIProjectToolbox.get_tools()`, without managing any credentials.
- **Load skills**: discover the Toolbox's skill catalog at startup and read an attached skill (the included [release-notes skill](src/toolbox-langgraph/skill-src/release-notes/SKILL.md)) on demand via `AzureAIProjectToolbox.aget_resources()`, without requiring the skill to call remote tools.

## Creating a Foundry Toolbox

To use your own tools, choose the tool type and authentication mode from the table below, then follow the linked guide to configure that tool in your toolbox.

To run this sample as provided, upload the bundled **`release-notes`** skill and create a toolbox named **`my-toolbox`** with **Web Search**, the public **Microsoft Learn MCP** server, and the **`release-notes`** skill by following either the `azd` or VS Code steps below.

### Toolbox tool types

| Type | Variant | Description | Guide |
|------|---------|-------------|-------|
| **Built-in** | Web search, code interpreter, ... | Ready-to-use tools hosted by Foundry with no external MCP server to connect. | [Built-in tools guide](../../../SUPPORTED_TOOLBOX_SCENARIOS/tools/built-in-tools.md) |
| **MCP** | Unauthenticated | Anonymous — you provide nothing. | [Setup guide](../../../SUPPORTED_TOOLBOX_SCENARIOS/tools/mcp-unauthenticated.md) |
| **MCP** | Key-based | A shared static key you provide as a header (e.g. `Authorization: Bearer <token>`). | [Setup guide](../../../SUPPORTED_TOOLBOX_SCENARIOS/tools/mcp-key-auth.md) |
| **MCP** | Microsoft Entra<br>(Agent Identity / Project Managed Identity) | • Accesses MCP as the **agent/project** itself.<br>• Need grant the agent/project's identity access on the MCP.<br>• No user sign-in or consent. | [Setup guide](../../../SUPPORTED_TOOLBOX_SCENARIOS/tools/mcp-microsoft-entra.md) |
| **MCP** | OAuth Identity Passthrough | • Accesses MCP as the signed-in **user**.<br>• Need register the OAuth app.<br>• User consents on first use. | [Setup guide](../../../SUPPORTED_TOOLBOX_SCENARIOS/tools/mcp-oauth-custom.md) |
| **MCP - Foundry Catalog** | OAuth Identity Passthrough<br>(Managed) | • Accesses MCP as the signed-in **user**.<br>• No OAuth app to set up — Foundry uses its own.<br>• User consents on first use.<br>• Only some catalog MCP support it. | [Setup guide](../../../SUPPORTED_TOOLBOX_SCENARIOS/tools/mcp-oauth-managed.md) |
| **MCP - Foundry Catalog** | OAuth Identity Passthrough<br>(User Entra Token) | • Accesses MCP as the signed-in **user**.<br>• No OAuth app to set up — Foundry uses its own.<br>• No user consent needed.<br>• Only some catalog MCP support it. | [Setup guide](../../../SUPPORTED_TOOLBOX_SCENARIOS/tools/mcp-user-entra-token.md) |
| **OpenAPI** | External REST API | Any REST API with an OpenAPI 3.x spec. | [Setup guide](../../../SUPPORTED_TOOLBOX_SCENARIOS/tools/openapi.md) |
| **A2A** | Remote agent (Agent-to-Agent) | Call another remote agent. | [Setup guide](../../../SUPPORTED_TOOLBOX_SCENARIOS/tools/a2a.md) |
| **Skills** | MCP-based Agent Skills | Reusable skill procedures discovered via `skill://index.json` and read on demand. | [Setup guide](../../../SUPPORTED_TOOLBOX_SCENARIOS/tools/mcp-skills.md) |

## Prerequisites

- Python 3.14
- A Microsoft Foundry project
- Azure CLI installed and logged in (`az login`)

The sample bundles [`toolbox.yaml`](src/toolbox-langgraph/toolbox.yaml) and
[`skill-src/release-notes/SKILL.md`](src/toolbox-langgraph/skill-src/release-notes/SKILL.md).
Neither tool requires a secret. Upload the skill and create the toolbox before running the agent by
following the `azd` or VS Code steps below.

> [!NOTE]
> By default, `AzureAIProjectToolbox` targets the toolbox's default version (`TOOLBOX_NAME`). Pass `toolbox_version` when constructing `AzureAIProjectToolbox` to pin a specific version (requires `langchain-azure-ai>=1.3.0`). Tools and the skill catalog are loaded once per process; restart the host after updating toolbox tools or skill metadata.

## How It Works

### Toolbox tool and skill loading

[`langchain_azure_ai.tools.AzureAIProjectToolbox`](https://github.com/langchain-ai/langchain-azure/blob/main/libs/azure-ai/langchain_azure_ai/tools/_toolbox.py) connects to the configured Foundry Toolbox using `DefaultAzureCredential`:

- `await toolbox.get_tools()` fetches the Toolbox's remote tools as standard LangChain `BaseTool` instances.
- `await toolbox.aget_resources(uris="skill://index.json")` fetches the Toolbox's skill catalog and adds only skill metadata (names, descriptions, and `skill://` URIs) to the system prompt. If the Toolbox has no attached skills, the agent starts with tools only.

When skills are attached, the agent also registers a local LangChain `@tool`, `read_skill_resource`:

- For a **tool request**, the model calls the remote Toolbox tools directly without reading a skill.
- For a **skill request**, the model calls `read_skill_resource` with the matching `SKILL.md` URI. It reads the content from the Toolbox via `aget_resources()`, returns it as a tool message, and follows the procedure directly. Supporting text files can be read through the same tool when needed.

This follows the [Agent Skills](https://agentskills.io/) progressive-disclosure pattern using the standard LangChain `create_agent` graph and the [`AzureAIProjectToolbox` skill resource API](https://learn.microsoft.com/azure/foundry/how-to/develop/langchain-toolbox#load-skills-from-a-toolbox). `read_skill_resource` accepts only `skill://` URIs from this Toolbox; it does not read local host files or execute skill scripts.

If you build with `deepagents`, prefer `AzureAIProjectToolbox.aget_skills()` / `get_skills()` with `create_deep_agent(skills=["/skills/"], ...)` instead of wiring `aget_resources()` and a custom `read_skill_resource` tool by hand. See [Load skills for deep agents](https://learn.microsoft.com/azure/foundry/how-to/develop/langchain-toolbox#load-skills-for-deep-agents) for `StateBackend` and `FilesystemBackend` setup examples.

### LangGraph Agent

The compiled graph is built with `langchain.agents.create_agent(model, tools=tools, system_prompt=...)`, which returns a compiled LangGraph runnable implementing the standard ReAct loop. The system prompt instructs the agent to ground answers in tool-provided sources and include a brief Sources section when URLs are present.

### OAuth consent handling

If a toolbox connection ever needs additional consent (for example, an MCP server backed by an OAuth connection), the Foundry MCP gateway raises an MCP error with code `-32006` and a URL on `consent.azure-apim.net`. The sample installs a `handle_tool_error` callback on every loaded tool that detects this case and returns a friendly tool message containing the consent URL — the agent surfaces it to the caller, and the conversation continues instead of crashing.

### Tool schema sanitization

Some MCP servers return tools with malformed JSON schemas (e.g. `object`-type schemas with no `properties` field), which the OpenAI tool format rejects. The sample patches missing or empty `properties` before handing the tools to LangGraph.

### Agent Hosting

`langchain_azure_ai.agents.hosting.run` loads the graph factory from
`langgraph.json` and exposes the OpenAI-compatible Responses endpoint at
`/responses`. It handles conversation history, streaming lifecycle events, and
tool-call surfacing automatically.

See [main.py](src/toolbox-langgraph/main.py) for the full implementation.

## Option 1: Azure Developer CLI (`azd`)

### Prerequisites

1. **Azure Developer CLI (`azd`)** — [Install azd](https://learn.microsoft.com/en-us/azure/developer/azure-developer-cli/install-azd) (1.27.1 or later)
2. Install the Foundry extension:

   ```bash
   azd ext install microsoft.foundry
   ```

3. Authenticate:

   ```bash
   azd auth login
   ```

4. Python 3.14.
5. [uv](https://docs.astral.sh/uv/getting-started/installation/) 0.11.7 or later,
   installed and available on `PATH`.

### Initialize the agent project

No cloning required. Create a new folder and initialize from the manifest:

```bash
mkdir hosted-langgraph-agent && cd hosted-langgraph-agent
azd ai agent init -m https://github.com/microsoft-foundry/foundry-samples/blob/main/samples/python/hosted-agents/langgraph/responses/02-langgraph-toolbox/azure.yaml
```

### Create the toolbox with `azd ai`

To use a tool type that is not included in this sample, follow its setup guide in the [Toolbox tool types](#toolbox-tool-types) table above and update the bundled [`toolbox.yaml`](src/toolbox-langgraph/toolbox.yaml).

To run this sample as provided, first upload the bundled [`release-notes`](src/toolbox-langgraph/skill-src/release-notes/SKILL.md) skill, then create `my-toolbox` from [`toolbox.yaml`](src/toolbox-langgraph/toolbox.yaml):

```bash
azd ai skill create release-notes \
  --file ./src/toolbox-langgraph/skill-src/release-notes --no-prompt
azd ai toolbox create my-toolbox \
  --from-file ./src/toolbox-langgraph/toolbox.yaml --no-prompt
```

If you already have a toolbox and want to attach the skill without recreating it, inspect its current `default_version`, attach `release-notes` to a new version based on it, and publish that version:

```bash
azd ai toolbox show my-toolbox --output json
azd ai toolbox skill add my-toolbox release-notes \
  --from-version "<default-version>" --no-prompt
azd ai toolbox publish my-toolbox "<new-version>" --no-prompt
```

If the skill already exists and you edit it, upload a new version with:

```bash
azd ai skill update release-notes \
  --file ./src/toolbox-langgraph/skill-src/release-notes --no-prompt
```

An unpinned skill reference follows the skill's default version; to pin one, reference `release-notes@<skill-version>` instead. Skills must live in the same Foundry project as the toolbox. The files under `skill-src/` are upload sources only; the host reads skills from the toolbox with no local fallback. See the Foundry guides for [skills](https://learn.microsoft.com/azure/foundry/agents/how-to/tools/skills) and [attaching skills to a toolbox](https://learn.microsoft.com/azure/foundry/agents/how-to/tools/toolbox#attach-skills-to-a-toolbox).

The agent reads `TOOLBOX_NAME=my-toolbox` and consumes the toolbox's current default version.

### Provision Azure resources (if needed)

If you don't already have a Foundry project and model deployment, provision them:

```bash
azd provision
```

If `my-toolbox` does not already exist, create it with the command in
[Creating a Foundry Toolbox](#creating-a-foundry-toolbox) before running
`azd deploy`.

### Run the agent locally

```bash
azd ai agent run
```

The agent host will start on `http://localhost:8088`.

### Invoke the local agent

In a separate terminal, send a query to the agent:

```bash
# Call a Toolbox tool directly
azd ai agent invoke --local "How do I create a Foundry project with the Azure CLI?"

# Load and follow the attached release-notes skill
azd ai agent invoke --local "Draft customer release notes for v2.0 from these commits: feat: add --timeout flag (default 30s); fix: retry transient 429 responses; breaking: drop Python 3.10 support, require 3.11+."
```

Or invoke directly with curl:

```bash
# Tool discovery
curl -X POST http://localhost:8088/responses \
    -H "Content-Type: application/json" \
    -d '{"input": "What tools do you have?"}'

# web_search
curl -X POST http://localhost:8088/responses \
    -H "Content-Type: application/json" \
    -d '{"input": "What is the latest stable Python release?"}'

# Microsoft Learn MCP
curl -X POST http://localhost:8088/responses \
    -H "Content-Type: application/json" \
    -d '{"input": "How do I create a Foundry project with the Azure CLI?"}'

# Toolbox skill (non-streaming)
curl -X POST http://localhost:8088/responses \
    -H "Content-Type: application/json" \
    -d '{"input": "Draft customer release notes for v2.0 from these commits: feat: add --timeout flag (default 30s); fix: retry transient 429 responses; breaking: drop Python 3.10 support, require 3.11+."}'

# Toolbox skill (streaming over SSE)
curl -N -X POST http://localhost:8088/responses \
    -H "Content-Type: application/json" \
    -d '{"input": "Draft customer release notes for v2.0 from these commits: feat: add --timeout flag (default 30s); fix: retry transient 429 responses; breaking: drop Python 3.10 support, require 3.11+.", "stream": true}'
```

The skill request should surface a `read_skill_resource` call for `skill://release-notes/SKILL.md`, followed by release notes organized under **Highlights**, **Fixes**, **Breaking Changes**, and **Upgrade Steps**.

### Deploy to Foundry

Deploy the agent to Microsoft Foundry:

```bash
azd deploy
```

For the full deployment guide, see [Azure AI Foundry hosted agents](https://aka.ms/azdaiagent/docs).

### Invoke the deployed agent

```bash
azd ai agent invoke "How do I create a Foundry project with the Azure CLI?"
```

## Option 2: VS Code (Foundry Toolkit)

### Prerequisites

1. **VS Code** with the **[Foundry Toolkit](https://marketplace.visualstudio.com/items?itemName=ms-windows-ai-studio.windows-ai-studio)** extension installed.
2. For debugging Python in VS Code, install the **[Python](https://marketplace.visualstudio.com/items?itemName=ms-python.python)** extension pack.

### Set up the Python virtual environment

- Install uv if it is not already available:

  ```bash
  python -m pip install uv
  ```

- From the sample root, sync the committed environment:

  ```bash
  cd src/toolbox-langgraph
  uv sync --frozen
  ```

- In VS Code, select `src/toolbox-langgraph/.venv` as the Python interpreter.

### Create the toolbox

The toolbox must exist in your Foundry project before you run the agent. This sample expects a toolbox named **`my-toolbox`**. Create it with the VS Code Foundry Toolkit extension:

1. In the **Foundry Toolkit** view (signed in), open **Tool Catalog** → **Catalog** tab → **Toolboxes** → **Create Your Toolbox**.

   Or, if you're reading this README in VS Code, directly click [[Create in VS Code]](vscode://ms-windows-ai-studio.windows-ai-studio/open_tools).
2. In the **Included** panel, click **+ Add ▾** → **Add tools**. Add **Web Search**, then add an unauthenticated MCP server with the URL `https://learn.microsoft.com/api/mcp`. To use different tools, follow the tool's **Guide** in the [Toolbox tool types](#toolbox-tool-types) table above.
3. Follow the configuration dialog to add each tool.
4. Back on **Build a Custom Toolbox**, name the toolbox **`my-toolbox`**, then click **Publish**.
5. To also exercise the skill example, upload `src/toolbox-langgraph/skill-src/release-notes` and attach `release-notes` to `my-toolbox` using the `azd ai skill create` and `azd ai toolbox skill add` commands above.
6. Set `TOOLBOX_NAME=my-toolbox` in the sample's `.env` file.

### Run and debug the agent

Press **F5** to start the agent. The agent starts and the **Agent Inspector** opens automatically. Chat with the agent in the Inspector.

### Or run manually, then open the Inspector

1. Set `FOUNDRY_PROJECT_ENDPOINT` and `TOOLBOX_NAME`, and sign in with `az login`.
   Set `AZURE_AI_MODEL_DEPLOYMENT_NAME` if your project uses a deployment name
   other than `gpt-5.4-mini`.
2. From `src/toolbox-langgraph`, start the agent:
   `uv run --no-sync python -m langchain_azure_ai.agents.hosting.run --protocol responses`
   (listens on `http://localhost:8088`).
3. Command Palette (`Ctrl+Shift+P`) → **Foundry Toolkit: Open Agent Inspector**, then send a message to test.

### Deploy to Foundry

1. Open the Command Palette (`Ctrl+Shift+P`) and run **Foundry Toolkit: Deploy Hosted Agent**. The extension opens a **Deploy Hosted Agent** wizard and reads `azure.yaml` to auto-populate settings.
2. If prompted, complete **Foundry Project Setup** to select subscription and project.
3. On the **Basics** tab, choose deployment method (**Code** or **Container**) and confirm the agent name.
4. On **Review + Deploy**, confirm runtime details, pick **CPU and Memory** size, and click **Deploy**.
5. After deployment, invoke the agent in the Agent Playground and stream live logs from the **Logs** tab.

## Troubleshooting

### Agent starts but returns no tools

Check that the toolbox exists in your Foundry project and that `TOOLBOX_NAME`
matches its name. The sample uses `my-toolbox` by default; create it separately
using the `azd` or VS Code steps above.

### Agent answers a skill prompt without reading `SKILL.md`

Verify that `release-notes` is attached to the toolbox's published default version
in the same Foundry project, then restart the host so it reloads `skill://index.json`.
If no skills are attached, the agent starts with tools only and does not register
`read_skill_resource`.

### OAuth consent required

If a toolbox connection needs additional consent, the gateway returns an MCP error with code `-32006` and a URL on `consent.azure-apim.net`. The agent surfaces this URL through a tool message of the form:

```
OAuth consent required. Open this URL in a browser to authorize the toolbox connection, then retry the request: https://consent.azure-apim.net/...
```

Open the URL, complete the consent flow, then retry the original request.

### Tool call failures don't crash the agent

A `handle_tool_error` callback is installed on every loaded tool, so MCP tool errors are returned as tool messages rather than raising exceptions that would break conversation state.

### Tool schemas rejected by OpenAI

The sample sanitizes malformed schemas from MCP servers (missing `properties` on `object`-type schemas) at load time. If you see `400 Invalid tool schema` errors anyway, inspect the raw tool schema returned by your MCP server — there may be additional shape issues.
