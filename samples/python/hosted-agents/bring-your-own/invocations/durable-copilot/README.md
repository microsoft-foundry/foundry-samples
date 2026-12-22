<!-- Begin standard disclaimer — do not modify -->
**IMPORTANT!** All samples and other resources made available in this GitHub repository ("samples") are designed to assist in accelerating development of agents, solutions, and agent workflows for various scenarios. Review all provided resources and carefully test output behavior in the context of your use case. AI responses may be inaccurate and AI actions should be monitored with human oversight. Learn more in the transparency note for [Agent Service](https://learn.microsoft.com/en-us/azure/ai-foundry/responsible-ai/agents/transparency-note).

Agents, solutions, or other output you create may be subject to legal and regulatory requirements, may require licenses, or may not be suitable for all industries, scenarios, or use cases. By using any sample, you are acknowledging that any output created using those samples are solely your responsibility, and that you will comply with all applicable laws, regulations, and relevant safety standards, terms of service, and codes of conduct.

Third-party samples contained in this folder are subject to their own designated terms, and they have not been tested or verified by Microsoft or its affiliates.

Microsoft has no responsibility to you or others with respect to any of these samples or any resulting output.
<!-- End standard disclaimer -->

# Durable Copilot

The [GitHub Copilot SDK](https://pypi.org/project/github-copilot-sdk/) agent from
the [github-copilot](../github-copilot) sample, made durable. One resilient
`@multi_turn_task` from
[`azure-ai-agentserver-core`](https://pypi.org/project/azure-ai-agentserver-core/)
runs each turn, so the work, including Copilot's subagents and background shell
commands, outlives the HTTP request and the session's idle timeout, and picks up
again after a restart.

## What this sample demonstrates

| Capability | How it works |
|---|---|
| **Survives the idle timeout** | A running task keeps its lease, and the platform keeps the session alive while a task holds a lease. The client can disconnect. |
| **Waits for subagents and shells** | A turn ends only when the main agent is idle **and** Copilot's background-task inventory (`session.rpc.tasks.list()`) has no running subagents or shell commands. |
| **Resumes after a restart** | On shutdown the task calls `ctx.exit_for_recovery()`. On the next start it re-enters as `recovered` and resumes the Copilot session from disk. If Copilot never recorded the prompt, the turn sends it again; if Copilot had not finished, the turn tells it to continue. |
| **Restarts background work** | A restart stops running subagents and shell processes, and Copilot doesn't restart them by itself. The turn keeps a list of them on disk; after a restart it tells Copilot what was stopped, and Copilot starts it again. |
| **Native steering** | A message sent while a turn runs goes to Copilot with `send(mode="immediate")`. |

Copilot keeps its sessions in its default store under `$HOME`, which is the
agent's persistent data disk. The sample adds one small file there,
`.durable-copilot-turn.json`: the current turn's id and its running background
work.

## How it works

```
POST /invocations ──► turn running here?  yes: session.send(prompt, mode="immediate")
                                          no:  copilot_turn.start(task_id="copilot")
                                                    │
                      @multi_turn_task copilot_turn ▼
                        create / resume the Copilot session (from $HOME)
                        send the prompt (unless a recovered turn already recorded it)
                        stream events until: main agent idle
                                             + no running subagents or shells
                        shutdown → exit_for_recovery()  ·  restart → recovered
                        recovered, unfinished or with stopped background work
                                → tell Copilot to continue and restart that work
```

- `main.py` is the github-copilot sample plus `copilot_turn`.
- `background.py` decides when a turn is really finished.
- Each hosted container serves one session. The Copilot session and the task
  both use the platform's `FOUNDRY_AGENT_SESSION_ID`.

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
azd ai agent invoke --local '"Hi, what can you do?"'
azd deploy                                     # deploy to Foundry
azd ai agent invoke '"Hi, what can you do?"'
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
curl -N -X POST "http://localhost:8088/invocations" \
  -H "Content-Type: application/json" \
  -d '"Start a background shell that counts to 60 slowly, then report the result."'
```

The response is a stream, as in the github-copilot sample. The first event is
`{"type": "turn.started", ...}`, each Copilot event follows as `data: {...}`,
and the stream ends with `event: done` when the main agent and its background
work have finished. If the client disconnects, the turn keeps running.

### 2. Steer it

While the turn runs, send another message:

```bash
curl -N -X POST "http://localhost:8088/invocations" \
  -H "Content-Type: application/json" -d '"Count to 30 instead."'
```

Its stream starts with `{"type": "turn.steered", ...}` and then follows the
running turn, which Copilot redirects.

### 3. Stop and resume

While the background shell from step 1 runs, stop the agent with `Ctrl+C`, as
the platform does when it stops a container. The log shows
`durable-copilot: turn paused for recovery`. Start the agent again: the
framework re-enters the turn as `recovered`, the turn tells Copilot that the
shell was stopped, Copilot starts it again, and the turn completes when it
finishes. A hard crash recovers the same way.

Restarted work begins again from the start, and an interrupted tool call can
run again, so make external actions idempotent.

## Run the tests

```bash
uv run --frozen --project src/durable-copilot python -m unittest discover -s tests -v
```

## Troubleshooting

- **`503`**: set a Foundry model or `GITHUB_TOKEN` in `.env`.
- **`409` "starting or finishing"**: a turn is starting or finishing; retry.
- **A message right after a restart is not answered**: the first request can
  resume the interrupted turn instead; send the message again once it finishes.
- **Windows: `unable to open database file`**: keep `AGENTSERVER_STATE_ROOT`
  short, for example `$env:AGENTSERVER_STATE_ROOT = Join-Path $env:TEMP 'copilot-state'`.

## Next steps

- [github-copilot](../github-copilot): the same agent without durability.
- [resilient-research](../resilient-research): resilient tasks with application checkpoints.
- [Hosted agents overview](https://learn.microsoft.com/azure/foundry/agents/concepts/hosted-agents).