<!-- Begin standard disclaimer — do not modify -->
**IMPORTANT!** All samples and other resources made available in this GitHub repository ("samples") are designed to assist in accelerating development of agents, solutions, and agent workflows for various scenarios. Review all provided resources and carefully test output behavior in the context of your use case. AI responses may be inaccurate and AI actions should be monitored with human oversight. Learn more in the transparency note for [Agent Service](https://learn.microsoft.com/en-us/azure/ai-foundry/responsible-ai/agents/transparency-note).

Agents, solutions, or other output you create may be subject to legal and regulatory requirements, may require licenses, or may not be suitable for all industries, scenarios, or use cases. By using any sample, you are acknowledging that any output created using those samples are solely your responsibility, and that you will comply with all applicable laws, regulations, and relevant safety standards, terms of service, and codes of conduct.

Third-party samples contained in this folder are subject to their own designated terms, and they have not been tested or verified by Microsoft or its affiliates.

Microsoft has no responsibility to you or others with respect to any of these samples or any resulting output.
<!-- End standard disclaimer -->

# Resilient Copilot

A GitHub Copilot agent that survives idle periods, container crashes, and dropped
connections. The [GitHub Copilot SDK](https://pypi.org/project/github-copilot-sdk/)
is the agent brain. A resilient `@multi_turn_task` from
[`azure-ai-agentserver-core`](https://pypi.org/project/azure-ai-agentserver-core/)
hosts it over the [invocations protocol](https://pypi.org/project/azure-ai-agentserver-invocations/).

## What this sample demonstrates

| Capability | How it works |
|---|---|
| **Durable session** | After every turn the Copilot CLI's session directory is saved as one item in the Foundry State Store. The next turn restores it before `resume_session`, on any replica. |
| **Crash recovery** | After a crash the framework re-enters the task with `entry_mode="recovered"`. The task restores the last snapshot, resumes the session, and sends the turn's prompt again (at-least-once). |
| **Steering and queueing** | A request that arrives while a turn is running goes straight to the live Copilot session: `"mode": "immediate"` redirects it, `"enqueue"` (the default) queues a follow-up. |
| **Reconnectable streaming** | Every Copilot event is written to a file-backed stream with an increasing `sequence_number`. Reconnect with `?last_event_id=N` without missing events. |
| **Human in the loop** | When the model asks a question, the stream emits `elicitation_request`. Answer it through the same `POST /invocations` route, locally and on Foundry. |

## How it works

```
POST /invocations ──► main.py ──► live turn?  yes: send(immediate|enqueue) or answer a question
                                              no:  copilot_agent.start(...)
                                                        │
                                                        ▼
                      agent.py  @multi_turn_task: restore snapshot → start/resume Copilot
                                → send prompt → stream events until idle → snapshot
                                                        │
                      copilot_session.py: Copilot SDK client, session, events, questions
GET /invocations/{id} ──► replay + live tail (SSE), or JSON status
```

- One Copilot session per Foundry session (`task_id = "copilot-<session_id>"`).
- A shutdown aborts the turn, saves a snapshot, and hands the turn to recovery
  (`ctx.exit_for_recovery()`). A cancel aborts it and marks it `cancelled`.
- Pending questions are kept in a small State Store item, so an answer that
  arrives after a restart is delivered to the resumed session as a message.

See [DESIGN.md](./DESIGN.md) for the design and what a production agent should add.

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
| `FOUNDRY_PROJECT_ENDPOINT` | Foundry model and State Store | Set automatically when hosted; set it in `.env` for local runs. |
| `AZURE_AI_MODEL_DEPLOYMENT_NAME` | Foundry model | Model deployment name. |
| `AZURE_AI_MODEL_ENDPOINT` | No | Use a model in another Foundry project. |
| `GITHUB_TOKEN` | GitHub model | Used when no Foundry model is configured. |
| `SIMULATE_CRASH_AFTER_EVENTS` | No | Local crash test (see below). |

Without `FOUNDRY_PROJECT_ENDPOINT`, snapshots and status records are kept in
local files so the sample also runs offline.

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
cd src/resilient-copilot
cp .env.example .env      # then edit
uv sync --frozen
az login                  # for the Foundry model
uv run --frozen python main.py
```

On native Windows, keep `AGENTSERVER_STATE_ROOT` short if the CLI reports
`unable to open database file`, for example
`$env:AGENTSERVER_STATE_ROOT = Join-Path $env:TEMP 'copilot-state'`.

## Try it

Locally, pick a session id and pass it as `agent_session_id` on every request.
On Foundry, the platform supplies the session.

### 1. Stream a turn, then reconnect

```bash
curl -N -X POST "http://localhost:8088/invocations?agent_session_id=demo" \
  -H "Content-Type: application/json" -H "Accept: text/event-stream" \
  -d '"Compare async and threads in Python, step by step."'
```

The first event carries the `invocation_id`. To reconnect after a drop, pass the
last `sequence_number` you received:

```bash
curl -N "http://localhost:8088/invocations/<invocation_id>?agent_session_id=demo&last_event_id=<N>" \
  -H "Accept: text/event-stream"
```

Without `Accept: text/event-stream`, the same `GET` returns the turn's status
(`running`, `completed`, `cancelled` or `failed`). Events are kept for 25 hours.

### 2. Steer or queue the running turn

```bash
curl -X POST "http://localhost:8088/invocations?agent_session_id=demo" \
  -H "Content-Type: application/json" \
  -d '{"input": "Focus only on asyncio.", "mode": "immediate"}'

curl -X POST "http://localhost:8088/invocations?agent_session_id=demo" \
  -H "Content-Type: application/json" \
  -d '{"input": "Then summarize in 3 bullets.", "mode": "enqueue"}'
```

### 3. Answer a question

Ask for something like `Ask me before taking any action.` When the stream emits
an `elicitation_request`, answer with its `elicitation_id`:

```bash
curl -X POST "http://localhost:8088/invocations?agent_session_id=demo" \
  -H "Content-Type: application/json" \
  -d '{"elicitation_id": "<eid>", "action": "accept", "content": {"approved": true}}'
```

Use the fields from the event's `schema` in `content`. For `decline` or `cancel`,
omit `content`. On Foundry, send the same body to the agent's invocation endpoint.

### 4. Crash and recover

Run with `SIMULATE_CRASH_AFTER_EVENTS=5` and start a streaming turn. The process
exits after the fifth event. Restart it: the framework re-enters the task as
`recovered`, the stream continues with a `recovered` event, and a client that
reconnects with its last `last_event_id` sees every new event. A recovered turn
numbers its events from `recovery_count × 1,000,000,000`, so cursors never repeat.

Recovery sends the prompt again, so a tool call can run twice. Make external
actions idempotent.

### 5. Cancel

```bash
curl -X POST "http://localhost:8088/invocations/<invocation_id>/cancel?agent_session_id=demo"
```

## Run the tests

```bash
uv run --frozen --project src/resilient-copilot python -m unittest discover -s tests -v
```

## Troubleshooting

- **`503` "Configure a Foundry model or GITHUB_TOKEN"**: set one backend in `.env`.
- **`409` "Copilot is starting or closing"**: a turn for the session is starting
  or finishing; retry.
- **`404` on reconnect**: the replay is not on this replica or has expired; poll
  the status instead.
- **Windows: a restarted run can't reopen a stream**: delete
  `"$env:AGENTSERVER_STATE_ROOT"/streams/*.lock` after a hard kill.

## Next steps

- [github-copilot](../github-copilot): the minimal Copilot SDK agent.
- [resilient-research](../resilient-research): the same resilient primitives with a
  synthetic research agent.
- [Hosted agents overview](https://learn.microsoft.com/azure/foundry/agents/concepts/hosted-agents).