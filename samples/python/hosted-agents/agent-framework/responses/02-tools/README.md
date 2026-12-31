# Agent with Local Tools (Responses Protocol)

An [Agent Framework](https://github.com/microsoft/agent-framework) agent with **locally-defined Python tools** hosted on Microsoft Foundry using the **Responses protocol**. This sample shows how to define custom tools with the `@tool` decorator and register them with the agent so the model can call them during a conversation. A `get_weather` function is included as an example tool.

> **When to use local tools vs. a toolbox:** Local `@tool` functions are the right choice for self-contained logic you own and run in-process. For tools you want to share across agents — web search, code interpreter, MCP servers, OpenAPI, and more — package them behind a [Foundry Toolbox](../04-foundry-toolbox/) instead, which adds a single managed MCP endpoint with centralized authentication and versioning. See the [Foundry Toolbox sample](../04-foundry-toolbox/) and the [toolbox documentation](https://learn.microsoft.com/azure/foundry/agents/how-to/tools/toolbox).

## How it works

The agent uses `FoundryChatClient` from the Agent Framework and is served via `ResponsesHostServer`. By default it sets `model` to `"Auto"` (Foundry Model Router [Auto (preview)](https://learn.microsoft.com/azure/foundry/openai/how-to/model-router)), so no model deployment is required in supported Model Router regions. Note that Auto processes requests as Global Standard and may route prompts and tool results outside Microsoft/Azure facilities if your resource has an [eligible Claude deployment (Anthropic infrastructure)](https://learn.microsoft.com/azure/foundry/openai/concepts/model-router-models#claude-models) or if [Fireworks models](https://learn.microsoft.com/azure/foundry/openai/concepts/model-router-models#fireworks-models) are enabled for your subscription (see [Data, privacy, and security](https://learn.microsoft.com/azure/foundry/responsible-ai/openai/data-privacy) and [Fireworks privacy FAQ](https://learn.microsoft.com/azure/foundry/how-to/fireworks/privacy-compliance-faq)). If you have provider, data-residency, or data-handling requirements (or prefer a dedicated model for production), set `AZURE_AI_MODEL_DEPLOYMENT_NAME` to a compatible deployment—via `azd env set` when using `azd` (Option 1), or in `src/agent-framework-agent-with-local-tools-responses/.env` copied from [.env.example](src/agent-framework-agent-with-local-tools-responses/.env.example) when using VS Code / Foundry Toolkit (Option 2)—before starting (`azd ai agent run` / F5) or deploying (`azd deploy` / Foundry Toolkit) the agent. If you change it later, restart the local agent or redeploy, target the new hosted version, and start a fresh session (for example, `azd ai agent invoke --new-session`) before sending requests (see [Configure hosted agent environment variables](https://learn.microsoft.com/azure/foundry/agents/how-to/configure-hosted-agent-env-variables)). Custom tools are defined with the `@tool` decorator — the model sees each function's signature and docstring and decides when to call them. See [main.py](src/agent-framework-agent-with-local-tools-responses/main.py) for the implementation.

## Option 1: Azure Developer CLI (`azd`)

### Prerequisites

1. **Azure Developer CLI (`azd`)** — [Install azd](https://learn.microsoft.com/en-us/azure/developer/azure-developer-cli/install-azd)
2. Install the AI agent extension:
   ```bash
   azd ext install microsoft.foundry
   ```
3. Authenticate:
   ```bash
   azd auth login
   ```

### Initialize the agent project

No cloning required. Create a new folder and initialize from the manifest:

- **Using Model Router Auto (default):** During `azd ai agent init`, select or create a Foundry project in a region that supports **both** [Hosted Agents](https://learn.microsoft.com/azure/foundry/agents/concepts/limits-quotas-regions) and [Model Router](https://learn.microsoft.com/azure/foundry/openai/concepts/model-router-models#supported-regions) (for example, `westus3`, `northcentralus`, or `eastus2`), with [Auto enabled](https://learn.microsoft.com/azure/foundry/openai/how-to/model-router-configure#turn-off-auto) and unassigned [Global Standard Model Router quota](https://learn.microsoft.com/azure/foundry/openai/concepts/model-router-quotas#quota-for-auto). If reusing an existing Foundry resource, confirm it does not already have a deployment named `Auto` (a same-named deployment [takes precedence over Model Router Auto](https://learn.microsoft.com/azure/foundry/openai/how-to/model-router-configure)). Leave `AZURE_AI_MODEL_DEPLOYMENT_NAME` unset so no model deployment is required.
- **Using a dedicated model or a non-Model-Router region (such as `westus2`):** Select any [Hosted Agents](https://learn.microsoft.com/azure/foundry/agents/concepts/limits-quotas-regions) region during initialization, then follow [Deploying in a non-Model-Router region (or using a dedicated model)](#deploying-in-a-non-model-router-region-or-using-a-dedicated-model) below before provisioning or running the agent.

```bash
mkdir my-tools-agent && cd my-tools-agent

azd ai agent init -m https://github.com/microsoft-foundry/foundry-samples/blob/main/samples/python/hosted-agents/agent-framework/responses/02-tools/azure.yaml
```

### Provision Azure resources (if needed)

If you don't already have a Foundry project **and are using Model Router Auto**, run:

```bash
azd provision
```

If you are creating a new project for a **non-Model-Router region or a dedicated model**, skip the command above and follow step 1 in the next section so the project and model deployment are provisioned together.

#### Deploying in a non-Model-Router region (or using a dedicated model)

If you deploy to a region that doesn't support Model Router (such as `westus2`), or if Auto is unavailable or you prefer a dedicated model deployment:

1. **For a new project (before running `azd provision`):** Add a `deployments` entry under `services.ai-project` in `azure.yaml` for a tool-capable [Responses API model](https://learn.microsoft.com/azure/foundry/openai/how-to/responses#supported-models), version, and SKU [available in your target region](https://learn.microsoft.com/azure/foundry/foundry-models/concepts/models-sold-directly-by-azure-region-availability) (model and SKU availability varies by region—for example, `gpt-5.4-mini` with `GlobalStandard` is broadly available across Azure OpenAI regions, but not in `westus2`). Clear any empty `AI_PROJECT_DEPLOYMENTS` override in the active `azd` environment (so `AI_PROJECT_DEPLOYMENTS=[]` does not override `azure.yaml`), set `AZURE_AI_MODEL_DEPLOYMENT_NAME` to the same deployment name, and then provision the project and model deployment together. During interactive `azd provision`, verify that the selected model, version, and SKU match a tool-capable Responses model—or run `azd provision --no-prompt` once your subscription and location are configured to apply the `azure.yaml` defaults unchanged.

   **Example `azure.yaml` deployment block** (replace `name`, `model`, `version`, and `sku` with a model available in your region):

   ```yaml
   services:
     ai-project:
       host: azure.ai.project
       deployments:
         - name: gpt-5.4-mini
           model:
             format: OpenAI
             name: gpt-5.4-mini
             version: '2026-03-17'
           sku:
             name: GlobalStandard
             capacity: 10
   ```

   ```bash
   azd env set AI_PROJECT_DEPLOYMENTS ""
   azd env set AZURE_AI_MODEL_DEPLOYMENT_NAME "<deployment-name>" # match `deployments[].name` above (e.g., "gpt-5.4-mini")
   azd provision # verify interactive model prompts, or use `azd provision --no-prompt` once subscription and location are set
   ```

2. **For an existing Foundry project (including one already provisioned without a model):** Deploy a tool-capable [Responses API model](https://learn.microsoft.com/azure/foundry/openai/how-to/responses#supported-models) in your project—or pick an existing deployment that supports the Responses API and function calling (for example, not an embedding-only deployment)—and set it before starting (`azd ai agent run`) or deploying (`azd deploy`) the agent (if you change it later, restart the local agent or redeploy, target the new hosted version, and start a fresh session—for example, `azd ai agent invoke --new-session`—before sending requests):

   ```bash
   azd env set AZURE_AI_MODEL_DEPLOYMENT_NAME "<deployment-name>"
   ```

### Run the agent locally

```bash
azd ai agent run
```

The agent host will start on `http://localhost:8088`.

### Invoke the local agent

In a separate terminal, from the project directory:

```bash
azd ai agent invoke --local "What is the weather in Seattle?"
```

### Deploy to Foundry

Once tested locally, deploy to Microsoft Foundry:

```bash
azd deploy
```

For the full deployment guide, see [Deploy a hosted agent](https://learn.microsoft.com/en-us/azure/foundry/agents/how-to/deploy-hosted-agent).

### Invoke the deployed agent

```bash
azd ai agent invoke "What is the weather in Seattle?"
```

## Option 2: VS Code (Foundry Toolkit)

### Prerequisites

1. **VS Code** with the **[Foundry Toolkit](https://marketplace.visualstudio.com/items?itemName=ms-windows-ai-studio.windows-ai-studio)** extension installed.
2. For debugging Python in VS Code, install the **[Python](https://marketplace.visualstudio.com/items?itemName=ms-python.python)** extension pack.
3. **Python 3.13 or later** and [uv](https://docs.astral.sh/uv/getting-started/installation/) installed outside the project virtual environment.

### Set up the Python virtual environment

- Create and synchronize the locked environment:

  ```bash
   uv sync --frozen
  ```
- Open the Command Palette (`Ctrl+Shift+P`), run **Python: Select Interpreter**, and select the `.venv` created by uv.

### Configure environment variables

Copy [.env.example](src/agent-framework-agent-with-local-tools-responses/.env.example) to `.env` in `src/agent-framework-agent-with-local-tools-responses/` (VS Code / Foundry Toolkit reads this `.env` file rather than the active `azd` environment). Set `FOUNDRY_PROJECT_ENDPOINT` and review the Auto prerequisites in [Initialize the agent project](#initialize-the-agent-project) (supported region, Auto enabled, unassigned Global Standard Model Router quota, and verifying a reused resource has no existing deployment named `Auto`) before running or deploying. If you are using a dedicated model deployment instead of Model Router Auto (or deploying to a non-Model-Router region), set `AZURE_AI_MODEL_DEPLOYMENT_NAME` to a tool-capable Responses API deployment name before running or deploying from the Toolkit.

### Run and debug the agent

Press **F5** to start the agent. The agent starts and the **Agent Inspector** opens automatically. Chat with the agent in the Inspector.

### Or run manually, then open the Inspector

1. Set the required environment variables and sign in to Azure with the Azure CLI (`az login`).
2. Start the agent: `uv run --no-sync python main.py` (listens on `http://localhost:8088`).
3. Command Palette (`Ctrl+Shift+P`) → **Foundry Toolkit: Open Agent Inspector**, then send a message to test.

### Deploy to Foundry

1. Open the sample root folder (`02-tools`) in VS Code, open the Command Palette (`Ctrl+Shift+P`), and run **Foundry Toolkit: Deploy Hosted Agent**. The extension opens a **Deploy Hosted Agent** wizard and reads [azure.yaml](azure.yaml) to auto-populate settings (including resolving `AZURE_AI_MODEL_DEPLOYMENT_NAME` from `.env` via the hosted service's `env` map).
2. If prompted, complete **Foundry Project Setup** to select subscription and project.
3. On the **Basics** tab, choose deployment method (**Code** or **Container**) and confirm the agent name.
4. On **Review + Deploy**, confirm runtime details, pick **CPU and Memory** size, and click **Deploy**.
5. After deployment, invoke the agent in the Agent Playground and stream live logs from the **Logs** tab.

## Next steps

- [Quickstart: Create a hosted agent](https://learn.microsoft.com/en-us/azure/foundry/agents/quickstarts/quickstart-hosted-agent) — end-to-end walkthrough using `azd`
- [Tool catalog](https://learn.microsoft.com/en-us/azure/foundry/agents/concepts/tool-catalog) — browse available tools to extend your agent (Bing Search, Azure AI Search, file search, code interpreter, and more)
- [Manage hosted agents](https://learn.microsoft.com/en-us/azure/foundry/agents/how-to/manage-hosted-agent) — monitor and manage deployed agents
- [Basic agent](../01-basic/) — minimal agent with no tools
- [Use Foundry Toolbox](../04-foundry-toolbox/) — sample with Azure Foundry Toolbox integration
