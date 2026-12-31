# What this sample demonstrates

A hosted agent, built with Microsoft Agent Framework, that uses a model behind your own gateway instead of a
model deployed in Foundry. This is also called bring your own model (BYOM). The agent references the model as
`<connection-name>/<model-name>` and calls a local tool, so the sample shows that tool calling works through the
gateway too.

## How it works

[`azure.yaml`](./azure.yaml) declares three services:

| Service | What it is |
|---|---|
| `ai-project` | Your Foundry project. |
| `byom-gateway` | A `ModelGateway` project connection to your gateway, with an API key. The Foundry Connections extension creates it when you deploy. |
| `agent-framework-connected-model-responses` | The hosted agent. It depends on the connection, and its model is `byom-gateway/<model-name>`. |

The agent uses `FoundryChatClient` to send Responses API requests to the Foundry project. The project resolves the
`byom-gateway` connection and forwards each request to your gateway with the stored key. The agent code doesn't change
compared with a Foundry-deployed model; only the model name does. See `main.py` for the implementation.

Follow the shared [Python startup configuration](https://github.com/microsoft-foundry/foundry-samples/blob/main/samples/python/hosted-agents/README.md#python-startup-configuration)
for deployment environments and dependency compatibility.

### Gateway settings

The connection reads these azd environment values:

| Variable | Description |
|---|---|
| `MODEL_GATEWAY_URL` | The gateway's base URL for an OpenAI-compatible API, such as `https://<your-gateway>/v1`. Don't include an operation path such as `/chat/completions`. |
| `MODEL_GATEWAY_API_KEY` | The gateway's API key. |
| `MODEL_GATEWAY_MODEL_NAME` | The model name that the gateway exposes, such as `gpt-4o`. |
| `MODEL_GATEWAY_DEPLOYMENT_IN_PATH` | `true` if the gateway expects `/deployments/<model>/` in the URL path; `false` if the model goes in the request body. |
| `MODEL_GATEWAY_INFERENCE_API_VERSION` | The `api-version` query parameter for inference calls, or an empty value if the gateway doesn't need one. |

For an Azure OpenAI deployment in another Foundry resource, use `https://<resource>.openai.azure.com/openai`,
`MODEL_GATEWAY_DEPLOYMENT_IN_PATH=true`, and an API version such as `2025-03-01-preview`.

## Prerequisites

1. A Foundry project. It doesn't need a model deployment, because the model comes from your gateway.
2. **Python 3.13 or later.**
3. **Roles (RBAC):** **Foundry User** on the project, and permission to create connections in it, such as
   **Contributor** on the Foundry resource.
4. **Additional Azure resources:** a model gateway or provider with an OpenAI-compatible API, such as Azure API
   Management, LiteLLM, Kong, or another Foundry resource. Its model must support tool calling.
5. **Environment variables / secrets:** the [gateway settings](#gateway-settings) above. The API key is stored in
   your local azd environment; keep the `.azure` folder out of source control.

## Option 1: Azure Developer CLI (`azd`)

### Prerequisites

1. **Azure Developer CLI (`azd`) 1.37.0 or later** — [Install azd](https://learn.microsoft.com/en-us/azure/developer/azure-developer-cli/install-azd)
2. Install the Foundry extension, which includes the Agents and Connections extensions:

   ```bash
   azd ext install microsoft.foundry
   ```

3. Authenticate:

   ```bash
   azd auth login
   ```

### Initialize the agent project

No cloning required. Create a new folder and initialize from the manifest:

```bash
mkdir my-agent && cd my-agent
azd ai agent init -m https://github.com/microsoft-foundry/foundry-samples/blob/main/samples/python/hosted-agents/agent-framework/responses/27-connected-model/azure.yaml
```

Follow the prompts to configure your Foundry project. If you don't have an existing Foundry project,
`azd ai agent init` will guide you through creating one. You don't need a model deployment.

### Set the gateway settings

Bash:

```bash
azd env set MODEL_GATEWAY_URL "https://<your-gateway>/v1"
azd env set MODEL_GATEWAY_MODEL_NAME "gpt-4o"
azd env set MODEL_GATEWAY_DEPLOYMENT_IN_PATH "false"
azd env set MODEL_GATEWAY_INFERENCE_API_VERSION ""
read -rsp "Gateway API key: " key && echo && azd env set MODEL_GATEWAY_API_KEY "$key" && unset key
```

PowerShell:

```powershell
azd env set MODEL_GATEWAY_URL "https://<your-gateway>/v1"
azd env set MODEL_GATEWAY_MODEL_NAME "gpt-4o"
azd env set MODEL_GATEWAY_DEPLOYMENT_IN_PATH "false"
azd env set MODEL_GATEWAY_INFERENCE_API_VERSION ""
$key = Read-Host "Gateway API key" -MaskInput; azd env set MODEL_GATEWAY_API_KEY $key; Remove-Variable key
```

### Create the connection

```bash
azd deploy byom-gateway
```

This creates or updates the `byom-gateway` connection on your project. If the project already has a connection with
that name, it's replaced.

### Run the agent locally

```bash
azd ai agent run
```

The agent host will start on `http://localhost:8088`.

### Invoke the local agent

In a separate terminal, from the project directory:

```bash
azd ai agent invoke --local "What is the status of order ORD-1001?"
```

The answer includes the tracking code `TRK-7731`, which only the `get_order_status` tool returns.

### Deploy to Foundry

Once tested locally, deploy to Microsoft Foundry:

```bash
azd deploy
```

`azd up` provisions, creates the connection, and deploys the agent in one step. For the full deployment guide, see
[Deploy a hosted agent](https://learn.microsoft.com/en-us/azure/foundry/agents/how-to/deploy-hosted-agent).

### Invoke the deployed agent

```bash
azd ai agent invoke "What is the status of order ORD-1001?"
```

## Option 2: VS Code (Foundry Toolkit)

### Prerequisites

1. **VS Code** with the **[Foundry Toolkit](https://marketplace.visualstudio.com/items?itemName=ms-windows-ai-studio.windows-ai-studio)** extension installed.
2. For debugging Python in VS Code, install the **[Python](https://marketplace.visualstudio.com/items?itemName=ms-python.python)** extension pack.
3. **Azure CLI** — [Install Azure CLI](https://learn.microsoft.com/cli/azure/install-azure-cli), then run `az login` in the VS Code integrated terminal.
4. The `byom-gateway` connection on your project. Create it with Option 1's `azd deploy byom-gateway`, or with any
   method in [Create a connection another way](#create-a-connection-another-way).

### Set up the Python virtual environment

- Open the Command Palette (`Ctrl+Shift+P`) and run **Python: Create Environment...** to create a virtual environment in the workspace (or **Python: Select Interpreter** to use an existing one).
- Install the complete, resolved dependency graph from the sample's `pyproject.toml` and `uv.lock`:

  ```bash
  uv sync --frozen
  ```

### Run and debug the agent

Copy `src/agent-framework-connected-model-responses/.env.example` to `.env` and set `FOUNDRY_PROJECT_ENDPOINT` and
`AZURE_AI_MODEL_DEPLOYMENT_NAME`, for example `byom-gateway/gpt-4o`. Then press **F5** to start the agent. The agent
starts and the **Agent Inspector** opens automatically. Chat with the agent in the Inspector.

### Or run manually, then open the Inspector

1. Set the required environment variables and sign in to Azure with the Azure CLI (`az login`).
2. Start the agent: `python main.py` (listens on `http://localhost:8088`).
3. Command Palette (`Ctrl+Shift+P`) → **Foundry Toolkit: Open Agent Inspector**, then send a message to test.

### Deploy to Foundry

Use Option 1's `azd deploy`, which also creates the connection that the agent needs.

## Create a connection another way

The agent only needs a connection and a model name, so you can use any connection that reaches your gateway:

- **An existing connection:** remove the `byom-gateway` service from `azure.yaml`, remove it from the agent's `uses`
  list, and set the agent's `AZURE_AI_MODEL_DEPLOYMENT_NAME` to `<your-connection>/<model-name>`.
- **Keyless with Azure API Management:** in the `byom-gateway` service, set `category` to `ApiManagement` and
  `authType` to `ProjectManagedIdentity`, set `audience` (for example, `https://cognitiveservices.azure.com/`), and
  remove `credentials`. Then configure API Management to accept the project's managed identity. See
  [Configure managed identity authentication for API Management](https://learn.microsoft.com/azure/foundry/agents/how-to/ai-gateway#configure-managed-identity-authentication-for-api-management).
- **Azure AI Gateway:** create the connection in the Foundry portal and select the aliases to expose, then use it as an
  existing connection. The model name is the alias.
- **Azure Developer CLI commands:** run `azd ai connection create` with the same settings.
- **Infrastructure as code:** use the Bicep templates in
  [`infrastructure-setup-bicep/01-connections`](../../../../../../infrastructure/infrastructure-setup-bicep/01-connections/),
  such as [`model-gateway`](../../../../../../infrastructure/infrastructure-setup-bicep/01-connections/model-gateway/)
  and [`apim`](../../../../../../infrastructure/infrastructure-setup-bicep/01-connections/apim/).

For every connection setting, see
[Bring your own model to Foundry Agent Service](https://learn.microsoft.com/azure/foundry/agents/how-to/ai-gateway).

## Troubleshooting

| Symptom | Cause and fix |
|---|---|
| `Connection 'byom-gateway' not found` right after you create the connection | A new connection can take a minute or two before agents can use it. Wait, and invoke again. |
| `DeploymentNotFound` or `404` from the gateway | Check that `MODEL_GATEWAY_URL` is a base URL without an operation path, and check `MODEL_GATEWAY_DEPLOYMENT_IN_PATH` and `MODEL_GATEWAY_MODEL_NAME`. Then run `azd deploy byom-gateway` again. |
| `401` from the gateway | Check `MODEL_GATEWAY_API_KEY`, then run `azd deploy byom-gateway` again. |
| The answer doesn't include the tracking code | The gateway model must support tool calling. |
| The agent fails to start with `Set AZURE_AI_MODEL_DEPLOYMENT_NAME to <connection-name>/<model-name>` | Set `MODEL_GATEWAY_MODEL_NAME`, or set `AZURE_AI_MODEL_DEPLOYMENT_NAME` in `.env` for a local run. |

Connected models don't support every Foundry feature, such as guardrails and memory. See the
[current limitations](https://learn.microsoft.com/azure/foundry/agents/how-to/connected-models#review-limitations).

## Next steps

- [Quickstart: Create a hosted agent](https://learn.microsoft.com/en-us/azure/foundry/agents/quickstarts/quickstart-hosted-agent)
- [Connected model with a prompt agent](../../../../foundry-models/connected-models/) — the same model reference
  from a prompt agent
- [Local tools](../02-tools/) — the same tool pattern with a Foundry-deployed model
