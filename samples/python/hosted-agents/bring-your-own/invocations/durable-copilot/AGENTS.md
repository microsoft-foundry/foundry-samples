# Coding Agent Instructions

This project is a **Microsoft Foundry hosted agent** — a containerized AI agent that runs in [Foundry Agent Service](https://learn.microsoft.com/en-us/azure/foundry/agents/concepts/hosted-agents). The platform handles containerization, hosting, security, scaling, and observability so you can focus on agent logic.

This sample is the GitHub Copilot SDK agent from the `github-copilot` sample, made
durable with the AgentServer resilient-task SDK the same way as the
`resilient-research` sample:

- **GitHub Copilot SDK** (`github-copilot-sdk`): the agent brain, with its own
  session store under `$HOME`, native steering (`mode="immediate"`), and
  `resume_session`.
- **Resilient task**: each turn runs in `copilot_turn`, a steerable
  `@multi_turn_task` (one task per session, `task_id="copilot"`). It keeps the
  session alive past the idle timeout, exits for recovery on shutdown, and
  re-enters as `recovered` after a restart. A turn waits for the main agent
  (`send` then `session.idle`; not `send_and_wait`, which times out after 60s by default and gives no point to mark the message as sent) and then for subagents, background shells and their
  follow-ups (`session.rpc.tasks.wait_for_pending()`). A restart stops those
  processes, so a recovered turn tells Copilot it was restarted and to start
  again what is still needed. (Don't use `continue_pending_work`: it resumes the
  model call mid-reply, which models that reject assistant prefill fail.)
- **Streams**: the turn's Copilot events go to a file-backed stream named by the
  invocation id (`streams.use_file_backed_replay`), with a `sequence_number`
  cursor. `GET /invocations/{id}` with `Last-Event-ID` replays missed events.
  The stream is closed when a turn completes, is steered or fails, and stays
  open across a restart.
- **Steering**: a new POST while a turn runs is queued by the framework and sets
  `ctx.cancel`. The running turn ends its stream with `steered` but does not
  abort Copilot; the next turn sends the message with `mode="immediate"`.
- **Shutdown**: on SIGTERM the server first waits for open SSE responses, as in
  `resilient-research`. When they end, the turn gets `ctx.shutdown` and calls
  `ctx.exit_for_recovery()`. If the container is killed first, the turn
  recovers the same way as after a crash. Either way, clients reconnect with GET.
- **SDK version**: keep `azure-ai-agentserver-core` at 2.4.0 or later; earlier
  versions lose a steered turn's input when it is recovered.

Keep the sample simple. Copilot's own session store under `$HOME` is the
durable state of the agent's work; the sample adds no checkpoint storage.

## Key files

- `src/durable-copilot/main.py`: the github-copilot sample code, the `copilot_turn` task, and the POST/GET handlers
- `tests/test_sample.py`: focused unit tests (no network)
- `Dockerfile`: container definition
## Development workflow

The **Azure Developer CLI (`azd`)** manages the full lifecycle:

```bash
azd ai agent run                                    # Run locally on http://localhost:8088
azd ai agent invoke --local "hi"                    # Test the local agent
azd deploy                                           # Deploy to Foundry
azd ai agent invoke "hi"                             # Invoke the deployed agent
```

## Microsoft Foundry Skill

Install the **Microsoft Foundry Skill** for guided deployment, evaluation, and troubleshooting workflows.

Direct install (preferred, works with any coding agent):

```bash
npx skills add https://github.com/microsoft/azure-skills --skill microsoft-foundry
```

Or install the Azure Skills Plugin:

- **Copilot CLI**: `/plugin marketplace add microsoft/azure-skills` then `/plugin install azure@azure-skills`
- **Claude Code**: `/plugin install azure@claude-plugins-official`

Then ask naturally, e.g. `Use the Microsoft Foundry Skill to deploy this agent.`

## References

- [Hosted agents overview](https://learn.microsoft.com/en-us/azure/foundry/agents/concepts/hosted-agents)
- [Microsoft Foundry Skill](https://learn.microsoft.com/en-us/azure/foundry/how-to/develop/use-microsoft-foundry-skill)
