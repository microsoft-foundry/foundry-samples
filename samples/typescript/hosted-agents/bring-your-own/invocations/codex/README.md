<!-- Begin standard disclaimer — do not modify -->
**IMPORTANT!** All samples and other resources made available in this GitHub repository ("samples") are designed to assist in accelerating development of agents, solutions, and agent workflows for various scenarios. Review all provided resources and carefully test output behavior in the context of your use case. AI responses may be inaccurate and AI actions should be monitored with human oversight. Learn more in the transparency note for [Agent Service](https://learn.microsoft.com/en-us/azure/ai-foundry/responsible-ai/agents/transparency-note).

Agents, solutions, or other output you create may be subject to legal and regulatory requirements, may require licenses, or may not be suitable for all industries, scenarios, or use cases. By using any sample, you are acknowledging that any output created using those samples are solely your responsibility, and that you will comply with all applicable laws, regulations, and relevant safety standards, terms of service, and codes of conduct.

Third-party samples contained in this folder are subject to their own designated terms, and they have not been tested or verified by Microsoft or its affiliates.

Microsoft has no responsibility to you or others with respect to any of these samples or any resulting output.
<!-- End standard disclaimer -->

# Codex dependency-upgrade worker

This sample hosts [OpenAI Codex](https://github.com/openai/codex) (`@openai/codex` 0.172.0) on
Foundry Hosted Agents as a dependency-upgrade worker. Give it a public GitHub repository, a ref, a
package directory, an npm package, and an exact target version. The worker:

1. Fetches that one commit with a shallow, sparse checkout into a temporary directory.
2. Runs `npm install <package>@<version> --ignore-scripts` and then `npm test`, both inside the
   Codex sandbox.
3. If the tests fail, runs `codex exec` once to fix the breakage. Codex can edit only the
   package's source and tests; `package.json`, the lockfile, and `node_modules` are read-only, and
   its commands have no network access.
4. Runs `npm test` again and returns the patch, both test results, and Codex's summary.

The worker never pushes, opens pull requests, or holds a GitHub token. You decide whether to
apply the patch.

Codex suits this job because its non-interactive mode (`codex exec --json`) streams structured
events, and it ships an OS-level sandbox with named permission profiles. The worker uses one
profile for the dependency install (network on, scripts off) and a stricter one for Codex and the
tests (network off, dependency files locked). The worker, not Codex, decides the final status.

Clients use the Foundry **Invocations** protocol. Codex calls the Foundry **Responses** API
(`<project endpoint>/openai/v1/responses`) as a custom model provider. Its
[`auth.command`](https://developers.openai.com/codex/config-reference) fetches a short-lived
Microsoft Entra token from a per-job loopback broker in the server process, which gets it from
`DefaultAzureCredential`. The sample contains no API keys.

> **Trust boundary:** Repository content and model output are untrusted. Model-run commands and
> the tests execute in the Codex sandbox (bubblewrap and seccomp on Linux), but that sandbox shares
> the container's kernel. Restrict who can invoke the agent and which repositories it accepts, and
> review a patch before you apply it.

## Architecture

```text
client ──POST /invocations──▶ server.ts ──▶ worker.ts
                         SSE ◀──           │  git fetch --depth 1 --filter=blob:none (sparse)
                                           │  codex sandbox -P upgrade-install -- npm install ...
                                           │  codex sandbox -P upgrade -- npm test
                                           ▼
                                       codex.ts ── codex exec --json (only if the tests fail)
                                           │   permissions profile "upgrade": write package dir,
                                           │   dependency files read-only, no network
                                           │   model: Foundry Responses API, auth.command ──▶
                                           ▼                         token-broker.ts (Entra)
                                   worker.ts ── final npm test, git diff, delete workspace
```

| File | Purpose |
| --- | --- |
| `src/server.ts` | HTTP server: `GET /readiness`, `POST /invocations` (server-sent events). |
| `src/request.ts` | Validates the repository, ref, directory, package name, and version. |
| `src/worker.ts` | Fetches the commit, installs, tests, runs Codex, checks its changes, builds the patch, and deletes the workspace. |
| `src/codex.ts` | Generates the per-job Codex `config.toml` and runs `codex sandbox` and `codex exec`. |
| `src/token-broker.ts` | Serves Entra tokens to the Codex `auth.command` over loopback, guarded by a per-job secret. |
| `src/npm.ts` | Reads `package.json` and builds the `npm install` arguments. |
| `src/command.ts` | Runs processes in their own process group with timeouts and output caps. |
| `demo/` | A small package that breaks when `lru-cache` is upgraded from 6.0.0 to 11.5.4. |

## Prerequisites

- Linux x64 (or WSL 2) with unprivileged user namespaces enabled, which the Codex sandbox needs;
  Node.js 26.4.0 or later; Git 2.25 or later; npm; and Bash.
- A Foundry project with a model deployment that supports the Responses API and works with Codex,
  and an identity that can call it. Locally, that is your Azure CLI sign-in, which needs a
  model-inference role on the project, such as **Foundry User** (formerly Azure AI User). When
  deployed, the hosted agent's own identity calls the model; it can use models in its own project
  without a role assignment.
- The [Azure Developer CLI](https://learn.microsoft.com/azure/developer/azure-developer-cli/install-azd)
  and its Foundry agents extension for deployment.
- A public GitHub repository with an npm package whose `package.json` has a `test` script and lists
  the dependency directly in `dependencies` or `devDependencies`.

## Try the lru-cache example

`demo/` is a small package in this repository that caches quotes with `lru-cache` 6.0.0. Its tests
pass on 6.0.0. Version 7 and later removed the default export and renamed `maxAge`, `del`, `reset`,
and `itemCount`, so the tests fail after an upgrade to 11.5.4 until the code is updated. To use it,
allow `microsoft-foundry/foundry-samples` and set the directory to
`samples/typescript/hosted-agents/bring-your-own/invocations/codex/demo`. The sparse checkout fetches
only that directory and the repository's root files.

## Run locally

From this directory, authenticate to Azure and set the variables in your shell:

```bash
az login
export FOUNDRY_PROJECT_ENDPOINT="https://YOUR-ACCOUNT.services.ai.azure.com/api/projects/YOUR-PROJECT"
export AZURE_AI_MODEL_DEPLOYMENT_NAME="YOUR-DEPLOYMENT"
export ALLOWED_GITHUB_REPOSITORIES="microsoft-foundry/foundry-samples"
npm ci
npm run build
npm start
```

In another terminal:

```bash
curl -N http://localhost:8088/invocations \
  -H 'content-type: application/json' \
  -d '{
    "repository": "microsoft-foundry/foundry-samples",
    "ref": "main",
    "directory": "samples/typescript/hosted-agents/bring-your-own/invocations/codex/demo",
    "package": "lru-cache",
    "version": "11.5.4"
  }'
```

`repository` may be omitted when only one repository is allowed, `ref` defaults to the
repository's default branch (`HEAD`), and `directory` defaults to the repository root. A
plain-text body, or JSON with only an `input` or `message` string, can use the form
`lru-cache@11.5.4 in path/to/package`. `azd ai agent invoke` sends a positional message as a
`text/plain` body, and sends an `--input-file` JSON document as `application/json`.

## Configuration

| Variable | Required | Description |
| --- | --- | --- |
| `FOUNDRY_PROJECT_ENDPOINT` | Yes | Foundry project endpoint, `https://<account>.services.ai.azure.com/api/projects/<project>`. Foundry sets it in hosted containers. `AZURE_AI_PROJECT_ENDPOINT` is accepted locally when it is not set. |
| `AZURE_AI_MODEL_DEPLOYMENT_NAME` | Yes | Model deployment name in that project. |
| `ALLOWED_GITHUB_REPOSITORIES` | Yes | Comma-separated `owner/name` list of public GitHub repositories that callers may request. |
| `PORT` | No | Listening port. Defaults to `8088`. |

## Result contract

The response is a server-sent event stream: `started` (the validated job), zero or more
`progress` events (`{"message": "..."}`), and then exactly one `complete` or `error` event.
Progress events report each step and each Codex command, file edit, and message. Validation
errors are returned before streaming starts as HTTP 400, 413, or 429 with `{"error": "..."}`.

```json
{
  "status": "passed",
  "repository": "microsoft-foundry/foundry-samples",
  "ref": "main",
  "commit": "<full commit SHA>",
  "directory": ".../codex/demo",
  "package": "lru-cache",
  "from": "6.0.0",
  "to": "11.5.4",
  "changedFiles": ["M\t.../demo/package-lock.json", "M\t.../demo/package.json", "M\t.../demo/src/quote-cache.js"],
  "patch": "diff --git a/.../demo/package-lock.json b/.../demo/package-lock.json\n...",
  "patchTruncated": false,
  "tests": {
    "afterUpgrade": { "exitCode": 1, "output": "... does not provide an export named 'default' ...", "durationMs": 400 },
    "final": { "exitCode": 0, "output": "# pass 1 ...", "durationMs": 400 }
  },
  "codexRan": true,
  "summary": "Codex's summary of what broke and what it changed."
}
```

- `status` is `passed` only if the worker's own final `npm test` exits with 0. Codex's claims are
  not trusted. `failed` still returns the patch and output so that you can inspect them.
- `codexRan` is `false` when the tests already pass after the upgrade; the patch then contains only
  the `package.json` and lockfile changes.
- An `error` event (`{"message": "..."}`) means no usable result. Examples: the directory or
  dependency does not exist, `npm install` failed, Codex changed `package.json` or the lockfile, a
  file outside the directory changed, a model error occurred, a limit was exceeded, or the job timed
  out or was canceled.
- Apply the patch to the same commit with `git apply`, then run `npm install` to restore
  `node_modules`. The patch is capped at 1 MiB (`patchTruncated`), and each test output keeps its
  last 8 KiB.

## Deploy and invoke

To use an existing Foundry project, model deployment, and Azure Container Registry, configure
the `ai-project` service in your local copy of `azure.yaml` to reference that project instead
of provisioning the default model. Leave the agent service unchanged:

```yaml
  ai-project:
    host: azure.ai.project
    endpoint: https://YOUR-ACCOUNT.services.ai.azure.com/api/projects/YOUR-PROJECT
```

Then configure an azd environment from this directory and deploy:

```bash
azd auth login
azd env new codex-upgrade
azd env set FOUNDRY_PROJECT_ENDPOINT "https://YOUR-ACCOUNT.services.ai.azure.com/api/projects/YOUR-PROJECT"
azd env set AZURE_SUBSCRIPTION_ID "YOUR-SUBSCRIPTION-ID"
azd env set AZURE_RESOURCE_GROUP "YOUR-RESOURCE-GROUP"
azd env set AZURE_AI_ACCOUNT_NAME "YOUR-ACCOUNT"
azd env set AZURE_AI_PROJECT_NAME "YOUR-PROJECT"
azd env set AZURE_AI_PROJECT_ID "/subscriptions/YOUR-SUBSCRIPTION-ID/resourceGroups/YOUR-RESOURCE-GROUP/providers/Microsoft.CognitiveServices/accounts/YOUR-ACCOUNT/projects/YOUR-PROJECT"
azd env set AZURE_CONTAINER_REGISTRY_ENDPOINT "YOUR-REGISTRY.azurecr.io"
azd env set AZURE_AI_MODEL_DEPLOYMENT_NAME "YOUR-MODEL-DEPLOYMENT"
azd env set ALLOWED_GITHUB_REPOSITORIES "microsoft-foundry/foundry-samples"
azd deploy
azd ai agent invoke --protocol invocations \
  "lru-cache@11.5.4 in samples/typescript/hosted-agents/bring-your-own/invocations/codex/demo"
```

The included `azure.yaml` can alternatively provision a project and a default `gpt-5.4-mini`
deployment with `azd provision`. The container requests 2 CPU and 4 GiB because the job runs
`npm install`, the tests, and Codex.

**RBAC:** the hosted agent calls the model as its own agent identity. Foundry grants that identity
model inference in its own project by default, so no role assignment is needed when the model
deployment is in the same project. Callers need permission to invoke agents in the project, such
as the **Foundry Agent Consumer** or **Foundry User** role. See
[Hosted agent permissions](https://learn.microsoft.com/azure/foundry/agents/concepts/hosted-agent-permissions).
The worker needs no GitHub credentials and no other Azure permissions.

## Security model

- **Repository and request.** Only repositories in `ALLOWED_GITHUB_REPOSITORIES` are accepted. The
  ref, directory, package name, and version are validated; the version must be exact. Hidden and
  `node_modules` directory segments are rejected, and the directory must resolve inside the checkout.
- **Checkout.** Each job runs `git fetch --depth 1 --filter=blob:none` and a sparse checkout of the
  package directory into a new temporary directory. Git runs without system or global
  configuration, credential prompts, or hooks. `core.symlinks=false` checks out symbolic links as
  plain files. Submodules are not fetched.
- **Codex configuration.** Each job gets a private `CODEX_HOME` with a generated `config.toml`,
  and Codex runs with `--strict-config` and `--ephemeral`. Approvals are off
  (`approval_policy = "never"`), so Codex never waits for a person. Web search, memories, hooks,
  plugins, apps, skills, history, and analytics are off. `project_doc_max_bytes = 0` keeps the
  repository's `AGENTS.md` out of the instructions, and the checkout is marked untrusted, so Codex
  ignores the repository's `.codex/config.toml`.
- **Sandbox.** All commands from the repository and from the model run through the Codex sandbox
  (bubblewrap with seccomp on Linux) with a named permissions profile. The filesystem is read-only
  except the package directory and a per-job scratch directory used as `HOME` and `TMPDIR`.
  `CODEX_HOME`, the worker's Git home, and the workload identity token file are unreadable.
  Commands get a fixed environment (`shell_environment_policy.inherit = "none"`), so no server
  variables reach them.
  - `upgrade-install` (only the worker's `npm install`): network on, so npm can reach the registry.
    `--ignore-scripts` prevents install scripts, and `--registry` overrides the repository's
    `.npmrc` registry. Other `.npmrc` settings in the checkout still apply.
  - `upgrade` (the tests and everything Codex runs): network off. `package.json`, the lockfile, and
    `node_modules` are read-only. The worker also fingerprints `package.json` and the lockfile, and
    checks the installed version, before it accepts Codex's changes.
- **Model credentials.** No API key exists. The Entra token is acquired in the server process.
  Codex's `auth.command` fetches it from a broker on `127.0.0.1` that requires a random per-job
  secret, which only the Codex process receives. Sandboxed commands have neither the secret nor
  network access, so they cannot reach the broker. The broker stops when the job ends.
- **Lifetime.** Each job's checkout, `node_modules`, Codex state, and scratch directory are deleted
  when the job ends, including on error and cancellation. Nothing persists between invocations,
  including invocations in the same session.

## Behavior and limits

- One job runs at a time per container; additional requests receive HTTP 429. A request body is
  limited to 16 KiB. A job times out after 30 minutes and is canceled when the client
  disconnects. Cancellation kills the process group of the running Codex, `npm`, or Git process.
- Time limits: 5 minutes for `npm install`, 5 minutes for each `npm test`, and 15 minutes for Codex.
  Command output is capped, and each test output in the result keeps its last 8 KiB.
- Only npm packages are supported, and only direct dependencies. Workspaces, other package managers,
  and tests that need network access are out of scope unless you adapt the worker. Install scripts
  do not run, so packages that need a native build step may fail their tests.
- Codex runs once per job. If its change does not make the tests pass, the result is `failed`
  with the patch and test output.
- Private repositories and private registries are not supported. Adding them requires credentials
  kept out of the sandbox.
