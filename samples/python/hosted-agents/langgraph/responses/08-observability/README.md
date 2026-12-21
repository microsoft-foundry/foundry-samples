# What this sample demonstrates

An **instrumented** [LangGraph](https://langchain-ai.github.io/langgraph/) agent hosted on Foundry over the **Responses protocol** using [`langchain_azure_ai.agents.hosting`](https://github.com/langchain-ai/langchain-azure/tree/main/libs/azure-ai/langchain_azure_ai/agents/hosting). It demonstrates how the hosted Responses server automatically emits [GenAI OpenTelemetry](https://opentelemetry.io/docs/specs/semconv/gen-ai/) spans for agent runs, model calls, and tool executions, alongside host-configured metrics and standard Python application logging—both locally and when deployed to Foundry—without custom tracing boilerplate.

## How It Works

### Tools

| Tool | Purpose |
|---|---|
| `get_current_time` | Local `@tool` — returns the current UTC time. |
| `calculator` | Local `@tool` — evaluates a math expression. |

System prompt: *"You are a friendly assistant. Keep your answers brief."*

### LangGraph Agent

The compiled graph is built with `langchain.agents.create_agent(model, tools=[...], system_prompt=...)`, which returns a compiled LangGraph runnable implementing the standard ReAct loop.

See [main.py](src/langgraph-observability-responses/main.py) for the full implementation.

### Agent Hosting

The graph factory is registered in `langgraph.json` and loaded by `langchain_azure_ai.agents.hosting.run`, which exposes the OpenAI-compatible Responses endpoint at `/responses` and handles conversation history, streaming lifecycle events, and tool-call surfacing automatically.

### Instrumentation

The stock `ResponsesHostServer` (`azure-ai-agentserver-core` + `microsoft-opentelemetry`) owns LangChain instrumentation, exporters, and Foundry span enrichment by default. No extra `enable_auto_tracing()` call or manual `TracerProvider` setup is required—do **not** also call `enable_auto_tracing()` or initialize a second `TracerProvider` under the hosted server, because composing both can duplicate model and tool spans. (Use `enable_auto_tracing()` only when running LangGraph standalone outside the Foundry hosted server.)

The host automatically configures timestamped `INFO` console logging and reads the following built-in telemetry environment variables:

| Variable | Default | Purpose |
|---|---|---|
| `APPLICATIONINSIGHTS_CONNECTION_STRING` | Injected when hosted; unset locally | Export traces, metrics, and logs to Azure Monitor / Application Insights. |
| `OTEL_EXPORTER_OTLP_ENDPOINT` | Unset | Export traces and metrics to an OTLP HTTP collector during local runs (standard Python application logs continue to appear in the terminal; when neither Azure Monitor nor OTLP is configured locally, the host exports spans to the terminal). |
| `OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT` | `true` | Capture prompts, completions, and tool arguments/results on spans. Set to `false` in production (`OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT: 'false'` in `azure.yaml` `env` for deployed runs, or `OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT=false` in `.env` for local runs) to keep spans while omitting message/tool content. |
| `OTEL_SDK_DISABLED` | `false` | Set to `true` to disable OpenTelemetry entirely. |

> **Note on LLM GenAI events:** In the pinned telemetry stack, GenAI LLM events are disabled by default (when enabled, they are emitted as separate OpenTelemetry log records rather than span attributes).

The `APPLICATIONINSIGHTS_CONNECTION_STRING` environment variable is injected automatically when the agent is deployed to Foundry, so no extra setup is needed in hosted mode. To ship telemetry from a **local** run to Application Insights, set `APPLICATIONINSIGHTS_CONNECTION_STRING` in `src/langgraph-observability-responses/.env` (for `uv run --no-sync python -m langchain_azure_ai.agents.hosting.run --protocol responses`) or via `azd env set` (for `azd ai agent run`). For a local OTLP collector, set `OTEL_EXPORTER_OTLP_ENDPOINT` in `src/langgraph-observability-responses/.env` or your shell environment (note that `azd ai agent run` forwards `APPLICATIONINSIGHTS_CONNECTION_STRING` and the service `env` map, so to pass `OTEL_EXPORTER_OTLP_ENDPOINT` from `azd env`, map `OTEL_EXPORTER_OTLP_ENDPOINT: ${OTEL_EXPORTER_OTLP_ENDPOINT}` under the service `env` in `azure.yaml`).

## Option 1: Azure Developer CLI (`azd`)

### Prerequisites

1. **Azure Developer CLI (`azd`)** — [Install azd](https://learn.microsoft.com/en-us/azure/developer/azure-developer-cli/install-azd)
2. Install the Foundry extension:

   ```bash
   azd ext install microsoft.foundry
   ```

3. Authenticate:

   ```bash
   azd auth login
   ```

4. Python 3.13 or later.
5. [uv](https://docs.astral.sh/uv/getting-started/installation/) 0.11.7 or later,
   installed and available on `PATH`.

### Initialize the agent project

No cloning required. Create a new folder and initialize from the manifest:

```bash
mkdir hosted-langgraph-agent && cd hosted-langgraph-agent
azd ai agent init -m https://github.com/microsoft-foundry/foundry-samples/blob/main/samples/python/hosted-agents/langgraph/responses/08-observability/azure.yaml
```

Follow the prompts to configure your Foundry project and model deployment. If you don't have an existing Foundry project, `azd ai agent init` will guide you through creating one.

### Provision Azure resources (if needed)

If you don't already have a Foundry project and model deployment:

```bash
azd provision
```

### Run the agent locally

```bash
azd ai agent run
```

The agent host will start on `http://localhost:8088`. To ship telemetry from a local run, also set `APPLICATIONINSIGHTS_CONNECTION_STRING` via `azd env set` — see [.env.example](src/langgraph-observability-responses/.env.example).

### Invoke the local agent

In a separate terminal, invoke the running agent. This single-turn request exercises both tools and produces a rich span tree:

```bash
azd ai agent invoke --local "What time is it right now, and what is 42 multiplied by 17?"
```

Or invoke directly with curl:

```bash
curl -X POST http://localhost:8088/responses \
    -H "Content-Type: application/json" \
    -d '{"input": "What time is it right now, and what is 42 multiplied by 17?"}'
```

A typical span hierarchy for this request:

- `invoke_agent` — the overall agent turn.
- `chat` — each call to the underlying model.
- `execute_tool` — each tool invocation (`get_current_time`, `calculator`).

See the [OpenTelemetry GenAI Semantic Conventions](https://opentelemetry.io/docs/specs/semconv/gen-ai/) for the span and attribute reference.

### Deploy to Foundry

Once tested locally, deploy to Microsoft Foundry:

```bash
azd deploy
```

For the full deployment guide, see [Azure AI Foundry hosted agents](https://aka.ms/azdaiagent/docs).

### Invoke the deployed agent

```bash
azd ai agent invoke "What time is it right now, and what is 42 multiplied by 17?"
```

Once deployed, the agent's traces, metrics, and logs flow into the Application Insights workspace associated with your Foundry project. In the Foundry portal, open the agent and switch to the **Traces** tab to see each conversation and drill into its span tree.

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
  cd src/langgraph-observability-responses
  uv sync --frozen
  ```

- In VS Code, select `src/langgraph-observability-responses/.venv` as the Python interpreter.
### Run and debug the agent

Press **F5** to start the agent. The agent starts and the **Agent Inspector** opens automatically. Chat with the agent in the Inspector.

### Or run manually, then open the Inspector

1. Set the required environment variables and sign in to Azure with the Azure CLI (`az login`).
2. Start the agent: `uv run --no-sync python -m langchain_azure_ai.agents.hosting.run --protocol responses` (listens on `http://localhost:8088`).
3. Command Palette (`Ctrl+Shift+P`) → **Foundry Toolkit: Open Agent Inspector**, then send a message to test.

### Deploy to Foundry

1. Open the Command Palette (`Ctrl+Shift+P`) and run **Foundry Toolkit: Deploy Hosted Agent**. The extension opens a **Deploy Hosted Agent** wizard and reads `azure.yaml` to auto-populate settings.
2. If prompted, complete **Foundry Project Setup** to select subscription and project.
3. On the **Basics** tab, choose deployment method (**Code** or **Container**) and confirm the agent name.
4. On **Review + Deploy**, confirm runtime details, pick **CPU and Memory** size, and click **Deploy**.
5. After deployment, invoke the agent in the Agent Playground and stream live logs from the **Logs** tab.
