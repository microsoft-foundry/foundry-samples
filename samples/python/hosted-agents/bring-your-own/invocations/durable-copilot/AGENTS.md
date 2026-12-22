# Coding Agent Instructions

This project is a **Microsoft Foundry hosted agent** — a containerized AI agent that runs in [Foundry Agent Service](https://learn.microsoft.com/en-us/azure/foundry/agents/concepts/hosted-agents). The platform handles containerization, hosting, security, scaling, and observability so you can focus on agent logic.

This sample is the GitHub Copilot SDK agent from the `github-copilot` sample, made
durable with one resilient `@multi_turn_task` from `azure-ai-agentserver-core`:

- **GitHub Copilot SDK** (`github-copilot-sdk`): the agent brain, with its own
  session store under `$HOME`, native steering (`send(mode="immediate")`), and
  `resume_session`.
- **Resilient task**: each turn runs in `copilot_turn`. It keeps the session alive
  past the idle timeout, exits for recovery on shutdown, and re-enters as
  `recovered` after a restart. A turn ends only when the main agent is idle and no
  subagents or background shells are running. A restart stops those processes,
  so the turn records them in `~/.durable-copilot-turn.json` and, after a
  restart, sends Copilot a message to continue and start them again. (Don't use
  `continue_pending_work`: it resumes the model call mid-reply, which models
  that reject assistant prefill fail.)

Keep the sample simple. Copilot's own session store under `$HOME` is the
durable state; the sample adds only that one small file.

## Key files

- `src/durable-copilot/main.py`: HTTP surface (POST starts or steers a turn) and the `copilot_turn` task
- `src/durable-copilot/background.py`: when a turn is really finished (main agent, subagents, shells) and what a recovered turn already did
- `tests/test_sample.py`: focused unit tests (no network)
- `Dockerfile`: container definition

## Development workflow

The **Azure Developer CLI (`azd`)** manages the full lifecycle:

```bash
azd ai agent run                                    # Run locally on http://localhost:8088
azd ai agent invoke --local '{"input": "hi"}'       # Test the local agent
azd deploy                                           # Deploy to Foundry
azd ai agent invoke '{"input": "hi"}'                # Invoke the deployed agent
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
