<!-- Begin standard disclaimer — do not modify -->
**IMPORTANT!** All samples and other resources made available in this GitHub repository ("samples") are designed to assist in accelerating development of agents, solutions, and agent workflows for various scenarios. Review all provided resources and carefully test output behavior in the context of your use case. AI responses may be inaccurate and AI actions should be monitored with human oversight. Learn more in the transparency note for [Agent Service](https://learn.microsoft.com/en-us/azure/ai-foundry/responsible-ai/agents/transparency-note).

Agents, solutions, or other output you create may be subject to legal and regulatory requirements, may require licenses, or may not be suitable for all industries, scenarios, or use cases. By using any sample, you are acknowledging that any output created using those samples are solely your responsibility, and that you will comply with all applicable laws, regulations, and relevant safety standards, terms of service, and codes of conduct.

Third-party samples contained in this folder are subject to their own designated terms, and they have not been tested or verified by Microsoft or its affiliates.

Microsoft has no responsibility to you or others with respect to any of these samples or any resulting output.
<!-- End standard disclaimer -->

# What this sample demonstrates

A hosted agent that runs the [OpenAI Codex CLI](https://github.com/openai/codex) inside its container and points Codex at a model deployed in your Microsoft Foundry resource. Codex authenticates with the agent's own managed identity, so no API key is stored in the image, the agent definition, or environment variables.

Use it as a starting point when you already have Codex-based automation and want to run it as a Foundry hosted agent on Foundry models.

## How It Works

### Codex on a Foundry model

[`config.toml`](src/codex-cli-responses/config.toml) adds a Codex model provider for the Azure OpenAI v1 endpoint of your Foundry resource (`https://YOUR-RESOURCE.openai.azure.com/openai/v1`) with `wire_api = "responses"`. Instead of an API key, the provider's `auth` section runs [`get_token.py`](src/codex-cli-responses/get_token.py), which uses `DefaultAzureCredential` to print a Microsoft Entra token for `https://cognitiveservices.azure.com/.default`. In a hosted container that is the agent's managed identity; locally it is your Azure CLI login.

At startup [`main.py`](src/codex-cli-responses/main.py) copies `config.toml` into a sample-owned Codex home (a new private temporary folder, or `CODEX_SAMPLE_HOME` if set) and runs Codex with `CODEX_HOME` pointing there, so your own `~/.codex` settings are never changed. It fills the `YOUR-RESOURCE` and `YOUR-MODEL-DEPLOYMENT` placeholders from `AZURE_OPENAI_BASE_URL` and `AZURE_AI_MODEL_DEPLOYMENT_NAME`, and points the token command at its own Python interpreter and the `get_token.py` next to it, so the same file works in the container and in local runs.

### Agent Hosting

The agent uses the [Azure AI AgentServer Responses SDK](https://pypi.org/project/azure-ai-agentserver-responses/). For each request, the handler runs one non-interactive Codex turn:

```bash
codex exec --ephemeral --skip-git-repo-check --sandbox read-only --output-last-message <file> -
```

in a fresh temporary working directory. The `-` tells Codex to read the prompt from stdin, and the handler writes the user input there, so text such as `--help` or `resume` is never parsed as a Codex option or subcommand. The handler returns Codex's final message as a `TextResponse`. `--ephemeral` keeps Codex from saving session files, so one request's prompt and answer are not left on disk for later requests. If Codex fails, the reply contains its exit code and the end of its error output. If the request is cancelled or times out, the handler stops the Codex process before it removes the working directory.

### Container image

The [`Dockerfile`](src/codex-cli-responses/Dockerfile) downloads a pinned Codex CLI release (`CODEX_VERSION`, Linux x86_64 musl build) from GitHub, checks the tarball against `CODEX_SHA256`, and fails the build if the checksum does not match. To upgrade Codex, change both build arguments; the SHA-256 is listed on the asset in the [Codex releases](https://github.com/openai/codex/releases) page.

This sample needs a container deployment (`docker.path` in `azure.yaml`) because the Codex CLI binary is installed by the Dockerfile.

## Prerequisites

1. **Azure Developer CLI (`azd`)** 1.27.1 or later, with the Foundry extension (`azd ext install microsoft.foundry`), signed in with `azd auth login`.
2. **Azure CLI**, signed in with `az login`. Used to grant the agent's identity access to the model.
3. **Python 3.12 or higher** and **uv 0.11.7 or later** (for local runs).
4. **A Foundry resource with a model deployment** that Codex supports through the Responses API, for example `gpt-5-mini`. `azd provision` can create one.
5. **Permission to create role assignments** on that Foundry resource (for example Owner or User Access Administrator).
6. **The Codex CLI** on your `PATH` for local runs only ([install Codex](https://github.com/openai/codex#installing-and-running-codex-cli)). The container image installs its own copy.

### Environment Variables

See [`.env.example`](src/codex-cli-responses/.env.example).

| Variable | Required | Description |
|----------|----------|-------------|
| `AZURE_OPENAI_BASE_URL` | Yes | Azure OpenAI v1 base URL of the resource that hosts your model, for example `https://YOUR-RESOURCE.openai.azure.com/openai/v1`. |
| `AZURE_AI_MODEL_DEPLOYMENT_NAME` | Yes | Model deployment name on that resource. Declared in `azure.yaml` (default `gpt-5-mini`). |
| `CODEX_SANDBOX` | No | Codex sandbox mode for each run: `read-only` (default), `workspace-write` or `danger-full-access`. |
| `CODEX_TIMEOUT_SECONDS` | No | Seconds to wait for one Codex run (default `300`). |
| `CODEX_SAMPLE_HOME` | No | Folder the sample uses as Codex home (default: a new private temporary folder, removed on exit). |

## Option 1: Azure Developer CLI (`azd`)

```bash
mkdir codex-cli-agent && cd codex-cli-agent

azd ai agent init -m https://github.com/microsoft-foundry/foundry-samples/blob/main/samples/python/hosted-agents/bring-your-own/responses/codex-cli/azure.yaml

# Provision the Foundry project and model deployment (skip if you target an existing project)
azd provision

# Point Codex at the resource that hosts your model deployment
azd env set AZURE_OPENAI_BASE_URL https://YOUR-RESOURCE.openai.azure.com/openai/v1
```

> [!NOTE]
> If you already have a Foundry project and model deployment, add `-p <project-id> -d <deployment-name>` to `azd ai agent init`.

### Run locally

```bash
azd ai agent run
azd ai agent invoke --local "Reply with exactly: hello from Codex"
```

Locally, Codex uses your Azure CLI login, so your own account needs **Cognitive Services OpenAI User** on the Foundry resource.

### Deploy to Foundry

```bash
azd deploy
```

### Grant the agent's identity access to the model

Each hosted agent gets its own managed identity (the agent's instance identity). Codex calls the model with that identity, so it needs the **Cognitive Services OpenAI User** role on the Foundry resource that hosts the model deployment.

1. Find the agent's instance identity principal ID. It is `instance_identity.principal_id` on the agent version, shown in the Foundry portal on the agent's details page or in the response of the agent get API:

   ```bash
   az rest --method get \
     --url "https://YOUR-RESOURCE.services.ai.azure.com/api/projects/YOUR-PROJECT/agents/codex-cli-responses?api-version=v1" \
     --resource https://ai.azure.com \
     --query "versions.latest.instance_identity.principal_id" -o tsv
   ```

2. Assign the role on the Foundry resource:

   ```bash
   az role assignment create \
     --assignee-object-id <instance-identity-principal-id> \
     --assignee-principal-type ServicePrincipal \
     --role "Cognitive Services OpenAI User" \
     --scope /subscriptions/<subscription-id>/resourceGroups/<resource-group>/providers/Microsoft.CognitiveServices/accounts/YOUR-RESOURCE
   ```

New role assignments can take a few minutes, sometimes 5 to 10, to take effect. Until then, and whenever the role is missing, the agent replies with Codex's error, which includes a 401 such as:

```text
unexpected status 401 Unauthorized: The principal `<instance-identity-principal-id>` lacks the required data action `Microsoft.CognitiveServices/accounts/OpenAI/models/read` to perform `GET /openai/v1/models` operation.
```

Wait a few minutes and invoke again.

### Invoke the deployed agent

```bash
azd ai agent invoke "Reply with exactly: hello from Codex"
```

To stream logs from the running agent:

```bash
azd ai agent monitor
```

## Option 2: Run manually

```bash
cd src/codex-cli-responses
cp .env.example .env   # fill in AZURE_OPENAI_BASE_URL and AZURE_AI_MODEL_DEPLOYMENT_NAME
set -a; source .env; set +a

pipx install uv==0.11.7
uv sync --frozen --python 3.12

uv run --no-sync python main.py
```

The agent listens on `http://localhost:8088`:

```bash
curl -sS -X POST http://localhost:8088/responses \
  -H "Content-Type: application/json" \
  -d '{"input": "Reply with exactly: hello from Codex", "stream": false}'
```

## Customizing

- **Sandbox**: the default `read-only` sandbox lets Codex read files but not change them or run commands that write. Set `CODEX_SANDBOX=workspace-write` to let Codex edit files in its temporary working directory. In that mode, the `[sandbox_workspace_write]` settings in `config.toml` keep `/tmp` and `$TMPDIR` read-only, so commands Codex runs can't change the sample's Codex configuration; commands that need scratch space should write inside the working directory. Review [Codex sandboxing](https://github.com/openai/codex/blob/main/docs/sandbox.md) before widening it.
- **Model**: any Responses API model deployment on the same resource works; change `AZURE_AI_MODEL_DEPLOYMENT_NAME`.
- **Codex version**: change `CODEX_VERSION` and `CODEX_SHA256` in the Dockerfile.

## Troubleshooting

| Symptom | Fix |
|---------|-----|
| Reply contains `401 Unauthorized` and `lacks the required data action` | The agent's instance identity does not have **Cognitive Services OpenAI User** on the Foundry resource yet. Assign it (see above) and wait up to 10 minutes. |
| Reply contains `YOUR-RESOURCE` or a DNS error | `AZURE_OPENAI_BASE_URL` is not set. Set it and redeploy. |
| Reply contains `404` for the model | `AZURE_AI_MODEL_DEPLOYMENT_NAME` does not match a deployment on that resource. |
| Docker build fails with `Codex tarball checksum mismatch` | `CODEX_SHA256` does not match `CODEX_VERSION`. Copy the SHA-256 from the release asset. |

## Clean up

Delete the agent when you are done. If the agent still has live sessions, a plain delete returns HTTP 409; add `force=true` to delete the agent and its sessions:

```bash
az rest --method delete \
  --url "https://YOUR-RESOURCE.services.ai.azure.com/api/projects/YOUR-PROJECT/agents/codex-cli-responses?api-version=v1&force=true" \
  --resource https://ai.azure.com
```

Then remove the role assignment you created:

```bash
az role assignment delete \
  --assignee <instance-identity-principal-id> \
  --role "Cognitive Services OpenAI User" \
  --scope /subscriptions/<subscription-id>/resourceGroups/<resource-group>/providers/Microsoft.CognitiveServices/accounts/YOUR-RESOURCE
```

To remove everything `azd provision` created, run `azd down`.

## Next steps

- [Hosted agents overview](https://learn.microsoft.com/en-us/azure/foundry/agents/concepts/hosted-agents)
- [Codex configuration reference](https://github.com/openai/codex/blob/main/docs/config.md)