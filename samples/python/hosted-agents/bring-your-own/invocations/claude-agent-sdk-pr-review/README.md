# Claude Agent SDK — Pull-Request Review Worker (Invocations)

**IMPORTANT!** All samples and other resources made available in this GitHub repository ("samples") are designed to assist in accelerating development of agents, solutions, and agent workflows for various scenarios. Review all provided resources and carefully test output behavior in the context of your use case. AI responses may be inaccurate and AI actions should be monitored with human oversight.

## What this sample demonstrates

A read-only GitHub pull-request security and code review worker: **a code-analysis worker built on custom in-process MCP tools**, running on Foundry-hosted Claude through the [Claude Agent SDK](https://pypi.org/project/claude-agent-sdk/) and the [azure-ai-agentserver-invocations](https://pypi.org/project/azure-ai-agentserver-invocations/) protocol.

You send `{"repository": "owner/name", "pull_number": 123}`. The agent reads the pull request through four narrowly scoped tools, and streams progress plus one validated, structured review as Server-Sent Events (SSE). It cannot run shell commands, read the container's file system, browse the web, or write to GitHub.

## How it works

```text
POST /invocations {"repository","pull_number","focus"}
  └─ main.py            validate input (400 on error), prefetch the PR, open an SSE stream
     └─ ClaudeSDKClient  Foundry-hosted Claude, built-in tools removed
        └─ in-process MCP server "review"  (review_agent.py)
           ├─ get_pull_request   metadata + changed-file list (capped at 300 files)
           ├─ get_file_patch     unified diff for one changed file
           ├─ get_file_at_head   head-commit content for one changed file (100 KB cap)
           └─ submit_review      structured findings, schema-validated, accepted once
              └─ github_client.py  read-only GitHub REST calls with httpx
```

- **Tools run in the agent process.** `create_sdk_mcp_server` exposes Python functions as MCP tools without a separate server. Only these tools hold GitHub access; the model never sees the token.
- **Paths are scoped to the pull request.** Every path a tool accepts must appear in the pull request's changed-file list. Content is fetched at the head commit SHA. Paths are URL-encoded.
- **GitHub limits are explicit.** When GitHub omits a patch (binary or very large diffs), the tool says so instead of returning an empty diff. Files over 100 KB are truncated and binary files are reported, not returned. If the file list is capped, the summary reports `files_truncated`.
- **The review is validated.** `submit_review` checks the payload against a JSON schema and the PR file list. Validation failures go back to the model as tool errors so it can fix and resubmit; a second accepted review is rejected.

Follow the shared [Python startup configuration](https://github.com/microsoft-foundry/foundry-samples/blob/main/samples/python/hosted-agents/README.md#python-startup-configuration) for deployment environments and dependency compatibility.

### Request

| Field | Required | Description |
| ----- | -------- | ----------- |
| `repository` | Yes | `owner/name` of a GitHub repository visible to the configured token |
| `pull_number` | Yes | Pull-request number (positive integer) |
| `focus` | No | `security` (default) or `general` |

Unknown fields, malformed JSON, and invalid values return HTTP 400 with `{"error": {"code": "invalid_request", "message": ...}}`.

### Response stream

The response is `text/event-stream`:

| Event | When | Data |
| ----- | ---- | ---- |
| `progress` | PR loaded; each tool call | `{"step": "pull_request_loaded", "files": 2, ...}` or `{"step": "tool_call", "tool": "get_file_patch", "path": "src/app.py"}` |
| `: ping` (comment) | Every 15 seconds without another event | Keeps proxies from closing an idle stream |
| `review` | Once, on success | `{"summary", "verdict", "findings": [...], "meta": {"head_sha", "files_truncated", "num_turns", "total_cost_usd"}}` |
| `error` | Instead of `review` | `{"code", "message", ...}` |

`verdict` is `no_issues`, `comments`, or `concerns`. Each finding has `severity` (`critical`, `high`, `medium`, `low`, `info`), `file` (a changed file), `line` (a positive integer or `null`), `title`, `rationale`, and `suggested_fix`.

Error codes include `github_not_found`, `github_forbidden`, `github_rate_limited` (with `rate_limit_reset` as an ISO timestamp), `model_error` (the Claude call failed; `status` holds the HTTP status, for example 401), `no_review_submitted` (the model stopped, for example at the turn limit, without an accepted `submit_review`), `timeout`, and `internal_error`.

### Environment variables

| Variable | Required | Description |
| -------- | -------- | ----------- |
| `FOUNDRY_PROJECT_ENDPOINT` | Auto-injected | Provided by Foundry in the hosted container. Set it yourself for local runs. |
| `CLAUDE_CODE_USE_FOUNDRY` | Yes (`1`) | Routes the Claude Agent SDK to Microsoft Foundry |
| `ANTHROPIC_MODEL` | Yes | Claude deployment name. `azure.yaml` sets `claude-opus-4-7`. |
| `ANTHROPIC_FOUNDRY_BASE_URL` | Derived | Built from `FOUNDRY_PROJECT_ENDPOINT` as `https://<resource>.services.ai.azure.com/anthropic` unless already set |
| `GITHUB_TOKEN` | Deployed: yes. Local: optional | Read-only GitHub token. In Foundry it is injected from the `github-pr-review` connection. |
| `REVIEW_MAX_TURNS` | No (`30`) | Maximum Claude turns per review |
| `REVIEW_TIMEOUT_SECONDS` | No (`600`) | Overall time limit per review |

### Security model

Pull-request titles, descriptions, diffs, and file contents are written by the pull-request author and are **untrusted**. The sample limits what that content can make the model do:

- **Built-in tools are removed, not just unapproved.** `tools=[]` removes every Claude Code built-in tool (Bash, Read, Write, WebFetch, sub-agents, and others) from the model's context. `allowed_tools` only pre-approves the four review tools; it does not remove anything by itself.
- **Defense in depth.** `permission_mode="dontAsk"` denies anything not pre-approved, and a `PreToolUse` hook denies and logs any tool outside `mcp__review__*`. `strict_mcp_config=True` ignores other MCP configuration.
- **No ambient configuration.** `setting_sources=[]` stops the CLI from loading `CLAUDE.md` or `.claude` settings, and `skills=[]` hides every skill from the model (the Skill and Agent tools are removed anyway). The working directory is a new, empty temporary directory per request.
- **The token stays out of the model's process.** `main.py` reads `GITHUB_TOKEN` once, then removes it from `os.environ` before any Claude CLI subprocess starts (the SDK passes the current environment to that subprocess). Only the in-process GitHub client holds it.
- **Bounded work.** Turn and time limits apply to every review. If the client disconnects or the time limit is reached, the stream cancels the review and the SDK client stops the Claude CLI subprocess.
- **Untrusted-input prompt.** The system prompt tells Claude to treat pull-request content as data and to report instruction-like text as a finding.

`tests/test_review_agent.py` asserts these options and the command line they produce, so an SDK upgrade cannot silently widen access.

#### GitHub token

Use a [fine-grained personal access token](https://docs.github.com/en/authentication/keeping-your-account-and-data-secure/managing-your-personal-access-tokens#creating-a-fine-grained-personal-access-token) with **read-only** access to **Contents** and **Pull requests**, limited to the repositories you want reviewed. Public repositories need only public read access.

- **Deployed agents need a token.** Without one, GitHub allows 60 requests per hour, shared by every caller from the same outbound IP address, so hosted reviews fail quickly with `github_rate_limited`.
- **How the token reaches the agent.** `azure.yaml` stores the token in a Foundry `CustomKeys` connection named `github-pr-review`. The agent's `GITHUB_TOKEN` is `${{connections.github-pr-review.credentials.token}}`, which Foundry resolves when the container starts; the token is not stored in the agent definition or in `azure.yaml`.
- **Residual risk.** `azd env set` stores the value in your local `.azure/<env>/.env` file, and the resolved value is a process environment variable inside the container until `main.py` removes it. Anyone who can change the agent's code or read the connection's secrets can read the token. Keep the token read-only and narrowly scoped, and rotate it regularly.
- **Local runs** may omit the token for occasional reviews of public repositories.

## Prerequisites

1. A Foundry project in a resource with a **Claude** model deployment (`claude-opus-4-7` by default).
2. **Python 3.12 or later** and [uv](https://docs.astral.sh/uv/getting-started/installation/) 0.11.7 or later.
3. **Roles (RBAC):** after deployment, the agent's runtime identity needs **Foundry User** at the Foundry **account** scope to call Claude. See [RBAC configuration after deployment](#-critical-rbac-configuration-after-deployment).
4. **Additional Azure resources:** a `CustomKeys` connection for the GitHub token. `azd provision` creates it from `azure.yaml`.
5. **Environment variables / secrets:** `GITHUB_TOKEN` (see [GitHub token](#github-token)).

## Option 1: Azure Developer CLI (`azd`)

### Prerequisites

1. **Azure Developer CLI (`azd`) 1.27.1 or later** — [Install azd](https://learn.microsoft.com/en-us/azure/developer/azure-developer-cli/install-azd)
2. Install the Foundry extension:

   ```bash
   azd ext install microsoft.foundry
   ```

3. Authenticate:

   ```bash
   azd auth login
   ```

### Initialize the agent project

```bash
mkdir pr-review-agent && cd pr-review-agent
azd ai agent init -m https://github.com/microsoft-foundry/foundry-samples/blob/main/samples/python/hosted-agents/bring-your-own/invocations/claude-agent-sdk-pr-review/azure.yaml
```

Choose a Foundry resource that has a Claude deployment. If your deployment is not named `claude-opus-4-7`, change `ANTHROPIC_MODEL` in `azure.yaml`.

### Provision Azure resources

Set the GitHub token before provisioning so the connection is created with it:

```bash
azd env set GITHUB_TOKEN "<fine-grained-read-only-token>"
azd provision
```

### Run the agent locally

```bash
azd ai agent run
```

The agent host starts on `http://localhost:8088`.

### Invoke the local agent

```bash
azd ai agent invoke --local '{"repository": "psf/requests", "pull_number": 6963}'
```

Or with curl (`-N` disables buffering so events appear as they arrive):

```bash
curl -sS -N -X POST http://localhost:8088/invocations \
  -H "Content-Type: application/json" \
  -H "Accept: text/event-stream" \
  -d '{"repository": "psf/requests", "pull_number": 6963, "focus": "security"}'
```

Example output (abridged):

```text
event: progress
data: {"step": "pull_request_loaded", "files": 2, "files_truncated": false}

event: progress
data: {"step": "tool_call", "tool": "get_file_patch", "path": "src/requests/utils.py"}

event: review
data: {"summary": "...", "verdict": "no_issues", "findings": [], "meta": {"head_sha": "...", "num_turns": 6, ...}}
```

### Deploy to Foundry

```bash
azd deploy
```

> After deployment, configure RBAC — see [⚠️ CRITICAL: RBAC Configuration After Deployment](#-critical-rbac-configuration-after-deployment) below.

### Invoke the deployed agent

```bash
azd ai agent invoke '{"repository": "psf/requests", "pull_number": 6963}'
```

## Option 2: VS Code (Foundry Toolkit)

### Prerequisites

1. **VS Code** with the **[Foundry Toolkit](https://marketplace.visualstudio.com/items?itemName=ms-windows-ai-studio.windows-ai-studio)** extension installed.
2. For debugging Python in VS Code, install the **[Python](https://marketplace.visualstudio.com/items?itemName=ms-python.python)** extension pack.
3. **Azure CLI** — [Install Azure CLI](https://learn.microsoft.com/cli/azure/install-azure-cli), then run `az login` in the VS Code integrated terminal.

### Set up the Python virtual environment

```bash
cd src/claude-agent-sdk-pr-review
pipx install uv==0.11.7
uv sync --frozen --python 3.13
```

Then run **Python: Select Interpreter** and select `src/claude-agent-sdk-pr-review/.venv`.

### Run and debug the agent

Copy `.env.example` to `.env`, fill in the values, and press **F5**. The agent starts and the **Agent Inspector** opens automatically.

### Or run manually

1. Export `FOUNDRY_PROJECT_ENDPOINT`, `CLAUDE_CODE_USE_FOUNDRY=1`, `ANTHROPIC_MODEL`, and optionally `GITHUB_TOKEN`, then run `az login`.
2. From `src/claude-agent-sdk-pr-review`, run `uv run --no-sync python main.py` (listens on `http://localhost:8088`).
3. Send a request with the curl command above, or open **Foundry Toolkit: Open Agent Inspector**.

### Deploy to Foundry

1. Run **Foundry Toolkit: Deploy Hosted Agent** from the Command Palette. The wizard reads `azure.yaml`.
2. Complete **Foundry Project Setup** if prompted, choose **Code** or **Container**, and confirm the agent name.
3. On **Review + Deploy**, pick **CPU and Memory** and click **Deploy**.
4. Make sure the `github-pr-review` connection exists with your token, and configure RBAC as described below.

## ⚠️ CRITICAL: RBAC Configuration After Deployment

After `azd deploy`, you **must** assign the `Foundry User` role at the **account scope** to the agent's runtime identity. Without it, the agent starts but every review fails with `401 Unauthorized` when it calls Claude.

Foundry authorizes at two levels: the **project** scope (agent operations) and the **account** scope (model inference, which the Claude Agent SDK uses).

1. Get the runtime principal ID from `instance_identity.principal_id`:

   ```bash
   azd ai agent show
   ```

2. Get your subscription ID (`az account show --query id -o tsv`), resource group, and account name (`AZURE_AI_ACCOUNT_NAME` in `azd env get-values`).

3. Assign the role:

   ```bash
   az role assignment create \
     --assignee-object-id <PRINCIPAL_ID> \
     --assignee-principal-type ServicePrincipal \
     --role "Foundry User" \
     --scope /subscriptions/<SUBSCRIPTION_ID>/resourceGroups/<RESOURCE_GROUP>/providers/Microsoft.CognitiveServices/accounts/<ACCOUNT_NAME>
   ```

   PowerShell:

   ```powershell
   az role assignment create --assignee-object-id <PRINCIPAL_ID> --assignee-principal-type ServicePrincipal --role "Foundry User" --scope "/subscriptions/<SUBSCRIPTION_ID>/resourceGroups/<RESOURCE_GROUP>/providers/Microsoft.CognitiveServices/accounts/<ACCOUNT_NAME>"
   ```

4. Verify that `Foundry User` appears at both project and account scope:

   ```bash
   az role assignment list --assignee-object-id <PRINCIPAL_ID> --all -o table
   ```

5. Wait 2–5 minutes for propagation, then invoke the agent with a new session:

   ```bash
   azd ai agent invoke --new-session '{"repository": "psf/requests", "pull_number": 6963}'
   ```

## Cost and latency

`claude-opus-4-7` gives the strongest analysis but is the most expensive and slowest Claude option. A review typically takes several model turns (one per tool call), so a small pull request can take a minute or more, and large pull requests cost more because diffs and file contents are sent to the model. The final `review` event reports `num_turns` and `total_cost_usd` (as estimated by the SDK). To reduce cost and latency, set `ANTHROPIC_MODEL` to a smaller Claude deployment, lower `REVIEW_MAX_TURNS`, or lower the size caps in `github_client.py`.

## Limitations

- **Advisory only — not a merge gate.** Findings can be wrong or incomplete. Do not use the verdict to approve, block, or merge pull requests automatically; a human reviewer should decide.
- **Prompt injection can bias the result.** The tool lockdown stops pull-request content from making the agent run commands or reach other systems, but text in a pull request can still mislead the model into missing issues or changing its verdict.
- **Partial view of large pull requests.** The sample reads at most 300 changed files and 100 KB per file, and GitHub omits patches for very large or binary diffs. Check `files_truncated` and treat reviews of large pull requests as partial.
- **Read-only, one pull request at a time.** The agent does not post comments, check out code, run tests, or look at files outside the pull request.
- **No sessions.** Each invocation is independent; repeat a request to re-review.

## Testing

```bash
cd src/claude-agent-sdk-pr-review
uv sync --frozen
uv run --frozen python -m pytest -q
```

The tests cover input validation, the GitHub client (with `httpx.MockTransport`), path and size limits, `submit_review` behavior, the tool-lockdown options, message handling with real SDK message types, SSE framing and heartbeats, and cancellation of the Claude client on disconnect and timeout. They do not call GitHub or Claude.

## Troubleshooting

- **`model_error` with `status: 401`** → the runtime identity lacks `Foundry User` at account scope → follow the RBAC steps above.
- **`github_rate_limited`** → no token, or the token's hourly limit is used up → set `GITHUB_TOKEN`, re-run `azd provision`, and retry after `rate_limit_reset`.
- **`github_not_found` for a private repository** → the token cannot see it → grant the fine-grained token access to that repository.
- **`no_review_submitted`** with `subtype: error_max_turns` → the pull request needed more turns → raise `REVIEW_MAX_TURNS` or narrow the review.

## Next steps

- [Quickstart: Create a hosted agent](https://learn.microsoft.com/en-us/azure/foundry/agents/quickstarts/quickstart-hosted-agent)
- [Claude Agent SDK (Invocations)](../claude-agent-sdk/) — the minimal getting-started version of this sample
- [Claude Agent SDK custom tools](https://code.claude.com/docs/en/agent-sdk/custom-tools)
