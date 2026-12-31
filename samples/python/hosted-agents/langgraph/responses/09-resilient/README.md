# Run long-running LangGraph jobs with resilient Responses

This sample hosts a [LangGraph](https://langchain-ai.github.io/langgraph/)
trip-planning agent on Microsoft Foundry over the **Responses protocol** using
[`langchain_azure_ai.agents.hosting`](https://github.com/langchain-ai/langchain-azure/tree/main/libs/azure-ai/langchain_azure_ai/agents/hosting).
The sample combines Agent Server's resilient background response lifecycle
with durable LangGraph checkpoints so an interrupted turn can continue after
the host restarts.

> **Work in progress / experimental.** The resilience APIs and recovery
> behavior demonstrated by this sample may change.

## Try these scenarios

- **Start a background job and check it later.**
  [Create a stored background response](#create-and-retrieve-a-response) and
  use its response ID to check progress after the client disconnects.
- **Reconnect to an interrupted stream.** The included client retrieves the
  same response and replays events after its last SSE cursor when a connection
  drops, the stream ends early, or the server returns an HTTP `5xx` error.
- **Cancel an active job.** [Cancel a background response](#cancel-a-response)
  by ID and check its terminal status.
- **Recover after a host restart.** [Validate crash recovery](#validate-crash-recovery)
  during a tool call. The same response continues from a durable LangGraph
  checkpoint. [A step can run again](#graph-and-handler-behavior) if the host
  stops before its progress is saved.
- **Wait for human approval.** The graph pauses before booking a trip. In a
  later turn, [approve or deny the booking](#approve-the-booking) to resolve it.
- **Redirect a running turn.** Send a new instruction when the host advertises
  steering support for the conversation.

## How It Works

### Graph shape

The agent is a real-model `StateGraph`. Flight and hotel searches run
automatically, while `book_trip` pauses at a durable LangGraph `interrupt()`
until the client approves or denies the tool call.

```text
START -> agent -> [search tools | approval] -> agent -> END
```

See [main.py](src/langchain-azure-resilient-responses/main.py) for the graph,
tools, and hosting configuration.

### Recovery model

Recovery depends on two persistent layers: Agent Server stores the durable
response and replayable events, while the LangGraph checkpointer stores
workflow state. `FoundryCheckpointSaver` uses Foundry State Store when hosted
and automatically falls back to a file-backed local state store. Both modes
retain graph state across a process restart.

### Agent hosting

`langchain_azure_ai.agents.hosting.run` loads the graph from `langgraph.json`
and exposes the OpenAI-compatible `/responses` endpoint. The configured server
options enable background recovery and active-turn steering. The host maps the
conversation ID to the LangGraph thread and uses `previous_response_id` to
continue the latest completed checkpoint.

## Option 1: Azure Developer CLI (`azd`)

### Prerequisites

- Python 3.14
- [uv](https://docs.astral.sh/uv/getting-started/installation/) 0.11.7 or later,
  installed and available on `PATH`
- [Azure Developer CLI (`azd`)](https://learn.microsoft.com/en-us/azure/developer/azure-developer-cli/install-azd)
- Azure CLI authenticated with `az login`
- A Microsoft Foundry project and model deployment accessible through
  `DefaultAzureCredential`

Install the Foundry extension and authenticate:

```bash
azd ext install microsoft.foundry
azd auth login
```

See the [parent sample guide](../../README.md#running-the-agent-host-locally)
for general Foundry setup options.

### Configure the environment

Create `src/langchain-azure-resilient-responses/.env`:

```dotenv
FOUNDRY_PROJECT_ENDPOINT="https://<account>.services.ai.azure.com/api/projects/<project>"
AZURE_AI_MODEL_DEPLOYMENT_NAME="gpt-5.4-mini"
```

### Start the host

From the sample root, start the host:

```bash
azd ai agent run --no-client
```

The Responses endpoint is available at
`http://127.0.0.1:8088/responses` by default.

### Use the Textual client

In another terminal, start the Textual CUI:

```bash
cd client
uv sync --frozen
uv run --no-sync python client.py
```

Ask it to book a trip. The CUI displays the proposed `book_trip` arguments
when the graph pauses; choose **Approve** to continue or **Deny** to reject the
tool call.

The CUI generates a conversation ID at startup, creates a stable response ID
for every turn, sends `background=true`, `stream=true`, and `store=true`, and
reconnects from the last received SSE sequence number. It also supports
cancellation and enables the composer during active output only when the server
advertises steering support.

See [client/client.py](client/client.py) for the recovery client
implementation.

Useful client options:

| Option                | Purpose                                                               |
| --------------------- | --------------------------------------------------------------------- |
| `--url`               | Host base URL or full Responses endpoint. Defaults to the local host. |
| `--auth`              | Acquire an Azure AI bearer token for a deployed agent.                |
| `--reconnect-timeout` | Seconds to keep recovering an interrupted turn. Defaults to 120.      |

## Option 2: VS Code (Foundry Toolkit)

Install the
[Foundry Toolkit](https://marketplace.visualstudio.com/items?itemName=ms-windows-ai-studio.windows-ai-studio)
and Python extensions. Install the agent dependencies and start the host:

```bash
cd src/langchain-azure-resilient-responses
uv sync --frozen
uv run --no-sync python -m langchain_azure_ai.agents.hosting.run --protocol responses \
  --option resilient_background=true \
  --option steerable_conversations=true
```

Then open **Agent Inspector** in VS Code
(Command Palette: **Foundry Toolkit: Open Agent Inspector**) and send:

```text
Find flights and a hotel for a two-night trip to Paris.
```

Use the Textual client to try approval, stream reconnect, and steering. To test
recovery from a host process crash, follow the [crash recovery walkthrough](#validate-crash-recovery).

<a name="test-crash-recovery"></a>

## Validate crash recovery

### Validate locally with azd

From the sample root, start the host.

```bash
azd ai agent run --no-client
```

In a second terminal, submit a stored background response to the local
endpoint. Save the `id` from the JSON response.

```bash
curl -sS -X POST http://127.0.0.1:8088/responses \
  -H "Content-Type: application/json" \
  -d '{
    "input": "Call simulate_crash once. After it returns, repeat the tool result verbatim.",
    "background": true,
    "store": true
  }'
```

The tool stops the host on its first execution. Restart the host with
`azd ai agent run --no-client` from the same directory and with the same
environment and local state. Retrieve the original response by ID.

```bash
curl -sS "http://127.0.0.1:8088/responses/<response-id>"
```

If the response is still in progress, repeat the GET request with the same ID.

### Validate on Foundry with azd

After [deploying the agent to Foundry](#deploying-the-agent-to-foundry), use
`azd` to submit a stored background response. The `simulate_crash` tool stops
the host process on its first execution. Save the response ID returned by `azd`.

```bash
azd ai agent invoke --new-session --new-conversation --long-running --no-wait \
  "Call simulate_crash once. After it returns, repeat the tool result verbatim."
```

Use the saved ID to follow the response through host replacement and check its
final status.

```bash
azd ai agent invocations follow --protocol responses --id "<response-id>"
azd ai agent invocations show --protocol responses --id "<response-id>"
```

If the connection drops while Foundry replaces the process, run `follow` again
with the same ID.

### Check the recovered response

In either environment, confirm that the original response reaches `completed`
and reports the following result from the recovered tool call.

```text
Crash recovery succeeded; resumed the pending tool call from checkpoint.
```

## Protocol reference

### Create and retrieve a response

Choose the response ID before create and reuse it for all recovery requests:

```bash
curl -N -X POST http://127.0.0.1:8088/responses \
  -H "Content-Type: application/json" \
  -H "x-agent-response-id: <response-id>" \
  -d '{
    "input": "Book a two-night trip to Paris",
    "conversation": "trip-demo",
    "background": true,
    "stream": true,
    "store": true
  }'
```

Retrieve the stored response by that same ID:

```bash
curl "http://127.0.0.1:8088/responses/<response-id>"
```

To poll for completion without streaming, set `stream` to `false` in the
create request. You can close the client after submission and retrieve the
response later by the same ID. Check the `status` field until it reaches a
terminal state.

### Approve the booking

The first turn completes with an `mcp_approval_request`. Use its `id` in the
next response, keep the same conversation, and link the completed turn with
`previous_response_id`:

```bash
curl -N -X POST http://127.0.0.1:8088/responses \
  -H "Content-Type: application/json" \
  -H "x-agent-response-id: <next-response-id>" \
  -d '{
    "input": [{
      "type": "mcp_approval_response",
      "approval_request_id": "<approval-request-id>",
      "approve": true
    }],
    "conversation": "trip-demo",
    "previous_response_id": "<response-id>",
    "background": true,
    "stream": true,
    "store": true
  }'
```

The sample CUI constructs both approval and denial responses automatically.

### Cancel a response

```bash
curl -X POST "http://127.0.0.1:8088/responses/<response-id>/cancel"
```

Send the request while the response is active, then retrieve the same response
and check for `cancelled`. Completed checkpoints and external effects persist.

## Recovery contract

### Client behavior

| Condition                                                                   | Required action                                                                                  |
| --------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------ |
| Connection failure, SSE termination without a terminal event, or HTTP `5xx` | Retrieve the same stable response ID until it becomes terminal or the reconnect timeout expires. |
| Retrieval returns `404` before create was admitted                          | Retry create with the same response ID. Never generate a replacement ID.                         |
| Other HTTP `4xx` or an explicit terminal protocol event                     | Treat the result as final; do not retry it.                                                      |
| Starting the next turn                                                      | Reuse the conversation ID and send the latest response ID as `previous_response_id`.             |

Resilient Responses must use `background=true` and `store=true`. This sample
also uses `stream=true` so the client can replay events after its last received
`sequence_number`. Conversation history is linear; the integration does not
fork an older response into a second branch.

### Graph and handler behavior

- Compile the graph with a durable checkpointer that survives process
  replacement and is accessible to every recovering host instance.
- Keep durable workflow data in LangGraph state. Process memory, local caches,
  active HTTP requests, `ResponseContext`, and cancellation events are
  transient.
- Make nodes replay-safe. A crash between the LangGraph checkpoint and the
  paired Responses checkpoint can execute the last node again.
- Make external side effects idempotent, or deduplicate them with a stable
  operation key. At-least-once execution applies to writes, payments, email,
  queue publication, and other mutating tool calls.
- Keep checkpointed state serializable and compatible across deployments.

Before using this pattern in production, crash-test every node boundary and
both sides of each external side effect. Review the checkpoint retention period
and use durable stores for any additional application state.

## Configuration

| Variable                         | Default          | Purpose                                                                                |
| -------------------------------- | ---------------- | -------------------------------------------------------------------------------------- |
| `PORT`                           | `8088`           | HTTP port for the agent host.                                                          |
| `AGENTSERVER_STATE_ROOT`         | `~/.agentserver` | Local durable task, response, replay-stream, and LangGraph checkpoint state.           |
| `FOUNDRY_PROJECT_ENDPOINT`       | None             | Required Foundry project endpoint.                                                     |
| `AZURE_AI_MODEL_DEPLOYMENT_NAME` | `gpt-5.4-mini`   | Foundry model deployment name (defaults to `gpt-5.4-mini` when unset or empty; set it if your deployment uses another name). |

Hosted checkpoint items use Foundry State Store's default 30-day sliding TTL.
Local checkpoints remain beneath `${AGENTSERVER_STATE_ROOT}/state_stores`.

## Deploying the Agent to Foundry

See the [parent deployment guide](../../README.md#deploying-the-agent-to-foundry)
for the common hosted-agent workflow. This directory is an independent `azd`
project. Its [azure.yaml](azure.yaml) defines a single steerable Responses
service (`langchain-azure-resilient-responses-steerable`).

Install `azd` and authenticate:

```powershell
azd auth login
```

Create a local deployment configuration from the committed template if you do not already have `src\langchain-azure-resilient-responses\.env` (if you already created it for local runs, reuse that file and add any missing deployment values):

```powershell
if (-not (Test-Path .\src\langchain-azure-resilient-responses\.env)) {
  Copy-Item .\src\langchain-azure-resilient-responses\.env.example .\src\langchain-azure-resilient-responses\.env
}
```

Replace the placeholders in `src\langchain-azure-resilient-responses\.env`.
To use an existing Foundry project, uncomment and set
`FOUNDRY_PROJECT_ENDPOINT` and `AZURE_AI_PROJECT_ID`; its configured model
deployment must already exist.

Create and select a new `azd` environment:

```powershell
azd env new resilient
```

If the target `azd` environment already exists, select it instead. This is also
how you switch away from another currently selected environment:

```powershell
azd env list
azd env select '<environment-name>'
```

Import `src\langchain-azure-resilient-responses\.env` into the selected `azd`
environment:

```powershell
azd env set --file .\src\langchain-azure-resilient-responses\.env
```

To create a new Foundry project and the model declared in `azure.yaml`, provision
them before deploying:

```powershell
azd provision
azd deploy
```

If `src\langchain-azure-resilient-responses\.env` targets an existing Foundry
project, do not run `azd provision`. The project and selected model deployment
must already exist; deploy the agent directly:

```powershell
azd deploy
```

Run CUI against a deployed Microsoft Foundry agent with Azure authentication:

```bash
cd client
uv run --no-sync python client.py --url "https://<account>.services.ai.azure.com/api/projects/<project>/agents/<agent-name>/endpoint/protocols/openai/responses?api-version=v1" --auth
```
