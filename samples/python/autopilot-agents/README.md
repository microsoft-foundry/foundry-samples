# Python Autopilot agents

These samples deploy Python agents directly to Microsoft Foundry Agent Service
and publish their hosted-agent identity blueprints as Microsoft 365 Autopilots.
Autopilots work as persistent, named members of an organization and can
participate in Microsoft Teams conversations.

## Choose a sample

| Sample | What you will build |
| --- | --- |
| [Hello World](hello-world/README.md) | A minimal agent that responds to Teams direct messages, group chats, and channel messages that mention it. Interactively create or reuse its Foundry project and model deployment. |
| [GitHub Copilot](github-copilot/README.md) | Answer Teams direct messages with the GitHub Copilot SDK and use Microsoft 365 and Azure DevOps MCP tools under the Autopilot identity, with Teams confirmation for writes. |
| [Foundry Toolbox](foundry-toolbox/README.md) | Combine Microsoft Learn and Bing-backed Web Search in one Foundry Toolbox to answer questions about Microsoft guidance and current public web information. |
| [Meeting Assistant](meeting-assistant/README.md) | Post meeting agenda reminders and transcript-grounded closure reports. |
| [Routines](routines/README.md) | Create timers and recurring reminders, inspect their stored schedule, and disable them from a personal Teams chat. |
| [Calendar Assistant](calendar-assistant/README.md) | Read the assigned manager's calendar, find meeting times, and create a meeting after a complete preview and explicit approval in a personal Teams chat. |
| [DevOps Autopilot](devops-autopilot/README.md) | Read, create, update, assign, comment on, move, delete and restore work items on one Azure Boards backlog from a private Teams chat. |

Start with the [Hello World walkthrough](hello-world/README.md#step-1-install-the-prerequisites).
It contains the complete sequence: prerequisites, permissions, sign-in,
interactive provisioning, deployment, Microsoft 365 publication, administrator approval,
and your first Teams conversation.

## Shared utilities

The [session-stop script](scripts/stop-agent-sessions.ps1) is shared by the
samples. Each sample documents the exact command to run after updating its code.

## References

- [What is an Autopilot in Microsoft Foundry?](https://learn.microsoft.com/azure/foundry/agents/concepts/autopilot-overview)
- [Deploy a hosted agent](https://learn.microsoft.com/azure/foundry/agents/how-to/deploy-hosted-agent)
- [Publish an Autopilot in Microsoft Agent 365](https://learn.microsoft.com/azure/foundry/agents/how-to/agent-365)
- [Hosted agent permissions](https://learn.microsoft.com/azure/foundry/agents/concepts/hosted-agent-permissions)
