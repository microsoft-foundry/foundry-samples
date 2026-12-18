<!-- Begin standard disclaimer — do not modify -->
**IMPORTANT!** All samples and other resources made available in this GitHub repository ("samples") are designed to assist in accelerating development of agents, solutions, and agent workflows for various scenarios. Review all provided resources and carefully test output behavior in the context of your use case. AI responses may be inaccurate and AI actions should be monitored with human oversight. Learn more in the transparency note for [Agent Service](https://learn.microsoft.com/en-us/azure/ai-foundry/responsible-ai/agents/transparency-note).

Agents, solutions, or other output you create may be subject to legal and regulatory requirements, may require licenses, or may not be suitable for all industries, scenarios, or use cases. By using any sample, you are acknowledging that any output created using those samples are solely your responsibility, and that you will comply with all applicable laws, regulations, and relevant safety standards, terms of service, and codes of conduct.

Third-party samples contained in this folder are subject to their own designated terms, and they have not been tested or verified by Microsoft or its affiliates.

Microsoft has no responsibility to you or others with respect to any of these samples or any resulting output.
<!-- End standard disclaimer -->

> [!IMPORTANT]
> Agent Optimizer is currently in limited preview and only available through a sign-up process. To access the service, complete the [intake form](https://aka.ms/ao/preview-form). This preview is provided without a service-level agreement, and we don't recommend it for production workloads. Certain features might not be supported or might have constrained capabilities. For more information, see [Supplemental Terms of Use for Microsoft Azure Previews](https://azure.microsoft.com/en-us/support/legal/preview-supplemental-terms/).

# What this sample demonstrates

A **realistic customer support agent** for a consumer electronics company — ready for the **agent optimizer in Foundry Agent Service**. This sample demonstrates meaningful optimization delta: the baseline agent starts with a bare prompt and the agent optimizer rewrites instructions and discovers skills that dramatically improve response quality.

Use this sample to:
- See how optimization transforms a weak baseline into a production-quality agent
- Understand instruction optimization (prompt rewriting) and skill discovery
- Learn the full optimization workflow with a realistic evaluation dataset

## The Scenario

**Contoso Electronics** needs a support agent that handles:
- Order status inquiries and tracking
- Return/exchange processing
- Warranty claims
- Technical troubleshooting
- Complaint handling with empathy
- Escalation to human agents

The baseline prompt is deliberately bare: `"You are a helpful customer support agent."` The agent optimizer rewrites this with specific policies, tone guidelines, and procedural skills.

| Optimization target | What it does | Expected improvement |
|---|---|---|
| **Instruction** | Rewrites the system prompt with policies, formatting, guardrails | Baseline ~0.40 → Optimized ~0.80+ |
| **Skill** | Discovers procedural skills (troubleshooting, returns, escalation) | Adds structured behaviors |

## How It Works

### Model Integration

The agent uses the Foundry SDK with the Responses protocol. It loads optimized instructions via `load_config()` and applies them to every model call.

### Optimization Config Loading

Same pattern as the hello-world sample:
1. **Optimization candidate** — `OPTIMIZATION_CANDIDATE_ID` env var (during evaluation)
2. **Local baseline** — `.agent_configs/baseline/instructions.md`
3. **Hardcoded fallback** — Bare prompt

### Evaluation Dataset

`eval.jsonl` contains 10 evaluation tasks with ~40 criteria covering:
- Order inquiries, returns, warranty claims
- Technical troubleshooting, escalation decisions
- Complaint handling, product recommendations
- Safety guardrails (no medical/legal advice)

## Running the Agent Locally

### Prerequisites

1. **Azure Developer CLI (`azd`)** v1.25.3+
   - [Install azd](https://learn.microsoft.com/en-us/azure/developer/azure-developer-cli/install-azd)
   - Install the agent optimizer extension: `azd ext install azure.ai.agents`
   - Authenticate: `azd auth login`

2. **Azure CLI** — `az login`

3. **Python 3.12+**

### Environment Variables

See [`.env.example`](src/optimization-customer-support-python-responses/.env.example) for the full list.

| Variable | Required | Description |
|----------|----------|-------------|
| `FOUNDRY_PROJECT_ENDPOINT` | Yes | Foundry project endpoint. Auto-injected in hosted containers. |
| `AZURE_AI_MODEL_DEPLOYMENT_NAME` | Yes | Model deployment name (e.g., `gpt-5.4-mini`). |
| `AZURE_OPENAI_ENDPOINT` | No | Optional cross-account Azure OpenAI or Foundry endpoint for in-container model inference when the deployment lives outside the Foundry project resource. |
| `OPTIMIZATION_LOCAL_DIR` | Yes | Path to agent config directory (default: `.agent_configs`). |
| `APPLICATIONINSIGHTS_CONNECTION_STRING` | Recommended | Enables telemetry. |

## Option 1: Azure Developer CLI (`azd`)

### Initialize the agent project

```bash
azd ai agent init -t https://github.com/microsoft-foundry/foundry-samples/blob/main/samples/python/hosted-agents/bring-your-own/responses/optimization-customer-support/azure.yaml
```

The interactive flow prompts for your Azure subscription, region, and model deployment settings. This adopts the sample's `azure.yaml` as your project manifest and configures the environment.

### Provision and deploy

```bash
cd optimization-customer-support-python-responses
az login
azd auth login
azd provision
azd deploy
```

### Invoke the agent

```bash
azd ai agent invoke "I ordered a laptop 3 days ago and haven't received a shipping confirmation. Order #12345."
```

### Container Mode and BYO-AKS Deployments

When deploying to a BYO-AKS capability host or running in container mode, initialize with `--deploy-mode container` so `azd` packages [`src/optimization-customer-support-python-responses/Dockerfile`](src/optimization-customer-support-python-responses/Dockerfile) and deploys an immutable image digest (`<registry>/<repo>@sha256:<digest>`):

```bash
azd ai agent init --deploy-mode container -t https://github.com/microsoft-foundry/foundry-samples/blob/main/samples/python/hosted-agents/bring-your-own/responses/optimization-customer-support/azure.yaml
```

- **Container sizing**: On capacity-constrained BYO-AKS node pools, you can lower `container.resources` in `azure.yaml` to `cpu: '0.5'` and `memory: 1Gi` before running `azd deploy`.
- **Cross-account inference vs. control-plane optimization**: Setting `AZURE_OPENAI_ENDPOINT` to a separate Azure OpenAI or Foundry resource routes in-container `main.py` Responses inference to that external resource (grant **Cognitive Services OpenAI User** on that resource to the hosted agent's runtime identity). Control-plane evaluation and optimization jobs (`azd ai eval` and `azd ai agent optimize`) still resolve `--generation-model`, `--judge-model`, `--eval-model`, and `--optimize-model` against deployments registered in the Foundry project itself.

## Option 2: VS Code (Foundry Toolkit)

### Prerequisites

1. **VS Code** with the **[Foundry Toolkit](https://marketplace.visualstudio.com/items?itemName=ms-windows-ai-studio.windows-ai-studio)** extension installed.
2. For debugging Python in VS Code, install the **[Python](https://marketplace.visualstudio.com/items?itemName=ms-python.python)** extension pack.

### Set up the Python virtual environment

- With Python 3.12 or later and [pipx](https://pipx.pypa.io/stable/installation/), install uv outside the project environment, then let uv create and synchronize the locked environment:

  ```bash
  cd src/optimization-customer-support-python-responses

  pipx install uv==0.11.7
  uv sync --frozen --python 3.12
  ```
- Open the Command Palette (`Ctrl+Shift+P`), run **Python: Select Interpreter**, and select `src/optimization-customer-support-python-responses/.venv`.

### Run and debug the agent

Press **F5** to start the agent. The agent starts and the **Agent Inspector** opens automatically. Chat with the agent in the Inspector.

### Or run manually, then open the Inspector

1. Set the required environment variables and sign in to Azure with the Azure CLI (`az login`).
2. From `src/optimization-customer-support-python-responses`, start the agent: `uv run --no-sync python main.py` (listens on `http://localhost:8088`).
3. Command Palette (`Ctrl+Shift+P`) → **Foundry Toolkit: Open Agent Inspector**, then send a message to test.

### Deploy to Foundry

Run **Foundry Toolkit: Deploy Hosted Agent** and follow the wizard.

## Running Optimization

Install the evaluations extension (`azd ext install azure.ai.evaluations`) and create a turn-level dataset evaluation before running the optimizer. The legacy `eval.yaml` file in `src/` is not used by `azd ai agent optimize`.

### Generate evaluation assets and measure the baseline

Replace `<agent-name>` with the deployed agent service `name` in `azure.yaml`, and replace `<generation-deployment>` and `<judge-deployment>` with model deployments in your Foundry project (for example, `gpt-5.4-mini`):

```bash
azd ai eval generate \
  --target <agent-name> \
  --from prompt \
  --generation-model <generation-deployment> \
  --dataset-name support-tests \
  --evaluator-name support-rubric \
  --max-samples 15 \
  --agent-instruction "A customer support agent for a consumer electronics company. It handles order inquiries, returns and refunds, warranty claims, device troubleshooting, complaints, product recommendations, and escalation to a human agent."

azd ai eval init \
  --target <agent-name> \
  --source dataset \
  --dataset support-tests \
  --evaluation-level turn \
  --evaluator builtin.task_completion \
  --evaluator support-rubric \
  --path ./evals \
  --judge-model <judge-deployment> \
  --name optimize-check

azd ai eval create optimize-check
azd ai eval run start --eval optimize-check --name baseline --wait
```

### Run optimization

Run the optimizer against the `optimize-check` evaluation, specifying your evaluation model (for example, `gpt-5.4-mini`) and optimization model (for example, `gpt-5.4`):

```bash
azd ai agent optimize \
  --eval optimize-check \
  --max-candidates 2 \
  --eval-model <eval-deployment> \
  --optimize-model <optimization-deployment>
```

### Monitor progress

```bash
azd ai agent optimize status <job-id> --watch
```

### Apply and deploy the best candidate

```bash
azd ai agent optimize apply --candidate <candidate-id>
azd deploy
```

### Verify improvement

```bash
azd ai agent invoke "I want to return my headphones. They stopped working after 2 weeks."
azd ai eval run start --eval optimize-check --name optimized --wait
```

Compare the response quality and independent evaluation results before and after optimization — you should see structured troubleshooting steps, empathetic language, and clear policy references.

## Files

| File | Purpose |
|------|---------|
| `azure.yaml` | Template manifest and hosted agent deployment configuration for `azd ai agent init` |
| `src/optimization-customer-support-python-responses/main.py` | Agent entry point — Responses handler + optimization config loading |
| `src/optimization-customer-support-python-responses/Dockerfile` | Container image build |
| `src/optimization-customer-support-python-responses/pyproject.toml` / `uv.lock` | Python dependencies and reproducible lock (includes optimization wheel) |
| `src/optimization-customer-support-python-responses/.agent_configs/baseline/` | Baseline agent config (`instructions.md`, `metadata.yaml`) |
| `src/optimization-customer-support-python-responses/skills/` | Baseline skill definitions (`escalation`, `handle-return`, `safety-boundaries`, `troubleshoot-device`) |
| `src/optimization-customer-support-python-responses/eval.yaml` | Legacy evaluation configuration; not used by the current optimizer |
| `src/optimization-customer-support-python-responses/eval.jsonl` | Full evaluation dataset (10 tasks, ~40 criteria) |
| `src/optimization-customer-support-python-responses/eval-quick.jsonl` | Quick evaluation dataset (3 tasks — faster iteration) |
| `src/optimization-customer-support-python-responses/.env.example` | Environment variable documentation |
