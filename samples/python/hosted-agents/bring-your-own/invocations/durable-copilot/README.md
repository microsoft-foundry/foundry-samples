<!-- Begin standard disclaimer — do not modify -->
**IMPORTANT!** All samples and other resources made available in this GitHub repository ("samples") are designed to assist in accelerating development of agents, solutions, and agent workflows for various scenarios. Review all provided resources and carefully test output behavior in the context of your use case. AI responses may be inaccurate and AI actions should be monitored with human oversight. Learn more in the transparency note for [Agent Service](https://learn.microsoft.com/en-us/azure/ai-foundry/responsible-ai/agents/transparency-note).

Agents, solutions, or other output you create may be subject to legal and regulatory requirements, may require licenses, or may not be suitable for all industries, scenarios, or use cases. By using any sample, you are acknowledging that any output created using those samples are solely your responsibility, and that you will comply with all applicable laws, regulations, and relevant safety standards, terms of service, and codes of conduct.

Third-party samples contained in this folder are subject to their own designated terms, and they have not been tested or verified by Microsoft or its affiliates.

Microsoft has no responsibility to you or others with respect to any of these samples or any resulting output.
<!-- End standard disclaimer -->

# Durable Copilot

The [GitHub Copilot SDK](https://pypi.org/project/github-copilot-sdk/) agent from
the [github-copilot](../github-copilot) sample, made durable the same way as the
[resilient-research](../resilient-research) sample. One resilient
`@multi_turn_task` from
[`azure-ai-agentserver-core`](https://pypi.org/project/azure-ai-agentserver-core/)
runs each turn, so the work, including Copilot's subagents and background shell
commands, outlives the HTTP request and the session's idle timeout, and picks up
again after a restart.

## What this sample demonstrates

| Capability | How it works |
|---|---|
| **Survives the idle timeout** | A running task keeps its lease, and the platform keeps the session alive while a task holds a lease. The client can disconnect. |
| **Reconnects without losing events** | Each turn's events go to a file-backed stream named by the invocation id (`streams.use_file_backed_replay`). `GET /invocations/{id}` with `Last-Event-ID` replays what the client missed in the last day, even after a restart. |
| **Waits for subagents and shells** | After the main reply (`session.idle`), the turn waits with `session.rpc.tasks.wait_for_pending()` until Copilot's background subagents and shell commands, and the follow-up turns they trigger, have finished. |
| **Resumes after a restart** | On shutdown the task calls `ctx.exit_for_recovery()`. On the next start it re-enters as `recovered`, resumes the Copilot session from disk, and tells Copilot it was restarted while working on the request. |
| **Restarts background work** | A restart stops running subagents and shell processes, and Copilot doesn't restart them by itself. The recovery message asks Copilot to start again whatever is still needed; it knows from its history what was running. |
| **Native steering** | The task is `steerable`. A message sent while a turn runs ends that turn's stream with `steered`, and the next turn passes the message to Copilot with `mode="immediate"`, so Copilot changes course without being stopped. |

There is no extra storage for the agent's work: Copilot keeps its session in
its default store under `$HOME`, which is the agent's persistent data disk.

## How it works

```
POST /invocations {"input"} ──► streams.get_or_create(invocation_id)
                                copilot_turn.start(task_id="copilot", input={input, invocation_id})
                                return the stream as SSE
                                         │
          @multi_turn_task copilot_turn  ▼  (steerable)
            create / resume the Copilot session (from $HOME)
            send(input, mode="immediate"), wait for session.idle  ← main agent
            tasks.wait_for_pending()                              ← subagents, shells, follow-ups
            every Copilot event → stream.emit({"sequence_number": n, ...})
            done     → close the stream
            steered  → close the stream; Copilot keeps working, the next turn steers it
            shutdown → exit_for_recovery(); the stream stays open
            recovered → "you were restarted while working on <input>; continue"

GET /invocations/{id} (Last-Event-ID: n) ──► replay events after n, then follow live
```

- `main.py` is the github-copilot sample plus `copilot_turn` and the stream.
- Each hosted container serves one session, so one task (`copilot`) runs all
  of its turns. The Copilot session uses the platform's `FOUNDRY_AGENT_SESSION_ID`.

## Prerequisites

- A Foundry project with a model deployment that supports the Responses API
  (for example `gpt-5.4-mini`), or a GitHub fine-grained token with
  **Copilot Requests: Read-only**.
- Python 3.13 and [uv](https://docs.astral.sh/uv/).
- [Azure Developer CLI](https://learn.microsoft.com/azure/developer/azure-developer-cli/install-azd)
  with the `azure.ai.agents` extension.

### Environment variables

| Variable | Required | Description |
|---|---|---|
| `FOUNDRY_PROJECT_ENDPOINT` | Foundry model | Set automatically when hosted; set it in `.env` for local runs. |
| `AZURE_AI_MODEL_DEPLOYMENT_NAME` | Foundry model | Model deployment name. |
| `GITHUB_TOKEN` | GitHub model | Used when no Foundry model is configured. |
| `FOUNDRY_AGENT_SESSION_ID` | No | Set by the platform when hosted. Locally it defaults to `local`. |

## Option 1: Azure Developer CLI (`azd`)

```bash
azd auth login
azd provision                                  # Foundry project + model deployment
azd ai agent run                               # run locally on http://localhost:8088
azd ai agent invoke --local '{"input": "Hi, what can you do?"}'
azd deploy                                     # deploy to Foundry
azd ai agent invoke '{"input": "Hi, what can you do?"}'
```

## Option 2: Run with Python

```bash
cd src/durable-copilot
cp .env.example .env      # then edit
uv sync --frozen
az login                  # for the Foundry model
uv run --frozen python main.py
```

## Try it

### 1. Start a turn and stream it

```bash
curl -N -i -X POST "http://localhost:8088/invocations" \
  -H "Content-Type: application/json" \
  -d '{"input": "Start a background shell that counts to 60 slowly, then report the result."}'
```

The response is a stream, as in the github-copilot sample. Each Copilot event
arrives as `id: <n>` and `data: {"sequence_number": n, ...}`, and the stream
ends with `event: done` when the main agent and its background work have
finished. If the client disconnects, the turn keeps running. The
`x-agent-invocation-id` response header names the turn.

### 2. Reconnect

Use the turn's invocation id and the last `id` you received to pick up where
you left off:

```bash
curl -N "http://localhost:8088/invocations/<invocation-id>" -H "Last-Event-ID: 5"
```

### 3. Steer it

While the turn runs, send another message:

```bash
curl -N -X POST "http://localhost:8088/invocations" \
  -H "Content-Type: application/json" -d '{"input": "Count to 30 instead."}'
```

The first stream ends with `{"type": "steered"}`. The new stream follows
Copilot as it changes course.

### 4. Stop and resume

While the background shell from step 1 runs, close the `curl` and stop the
agent with `Ctrl+C`, as the platform does when it stops a container. (While a
client is connected, the server waits for it first.) The log shows
`durable-copilot: turn paused for recovery`. Start the agent again and
reconnect as in step 2: the stream continues with `{"type": "recovered"}`, the
turn tells Copilot it was restarted, Copilot starts the shell again, and the
stream ends when it finishes. A hard crash recovers the same way.

Restarted work begins again from the start, and an interrupted tool call can
run again, so make external actions idempotent.

## Run the tests

```bash
uv run --frozen --project src/durable-copilot python -m unittest discover -s tests -v
```

## Troubleshooting

- **`turn failed` in the log**: check the backend (a Foundry model or
  `GITHUB_TOKEN` in `.env`); the next message opens Copilot again.
- **`404` on reconnect**: the invocation id is unknown. The stream keeps each
  event for a day, so a client that reconnects later can miss earlier events.
- **Windows: `unable to open database file`**: keep `AGENTSERVER_STATE_ROOT`
  short, for example `$env:AGENTSERVER_STATE_ROOT = Join-Path $env:TEMP 'copilot-state'`.

## Next steps

- [github-copilot](../github-copilot): the same agent without durability.
- [resilient-research](../resilient-research): resilient tasks with application checkpoints.
- [Hosted agents overview](https://learn.microsoft.com/azure/foundry/agents/concepts/hosted-agents).