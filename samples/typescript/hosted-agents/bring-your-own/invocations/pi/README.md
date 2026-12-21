<!-- Begin standard disclaimer — do not modify -->
**IMPORTANT!** All samples and other resources made available in this GitHub repository ("samples") are designed to assist in accelerating development of agents, solutions, and agent workflows for various scenarios. Review all provided resources and carefully test output behavior in the context of your use case. AI responses may be inaccurate and AI actions should be monitored with human oversight. Learn more in the transparency note for [Agent Service](https://learn.microsoft.com/en-us/azure/ai-foundry/responsible-ai/agents/transparency-note).

Agents, solutions, or other output you create may be subject to legal and regulatory requirements, may require licenses, or may not be suitable for all industries, scenarios, or use cases. By using any sample, you are acknowledging that any output created using those samples are solely your responsibility, and that you will comply with all applicable laws, regulations, and relevant safety standards, terms of service, and codes of conduct.

Third-party samples contained in this folder are subject to their own designated terms, and they have not been tested or verified by Microsoft or its affiliates.

Microsoft has no responsibility to you or others with respect to any of these samples or any resulting output.
<!-- End standard disclaimer -->

# Pi test-coverage worker

This sample hosts the [Pi coding agent](https://github.com/earendil-works/pi)
(`@earendil-works/pi-coding-agent` 1.7.0) on Foundry Hosted Agents as a small, read-only
coding worker. Give it a public GitHub repository, a ref, and a JavaScript module. The worker:

1. Fetches that one commit with a shallow, sparse checkout into a temporary directory.
2. Runs Pi headlessly through its SDK. Pi can only read the checkout, write a single new test file,
   and call a `run_tests` tool.
3. Runs the generated test file once more and returns it to the caller as a patch, with the test
   output and Pi's summary.

The worker never pushes, opens pull requests, or holds a GitHub token. You decide whether to
apply the patch.

Pi suits this job because it is a minimal harness. Its SDK runs in-process, every built-in tool
accepts replaceable file operations, and custom tools are plain TypeScript objects. The sample uses
those features to replace Pi's default tools with workspace-confined versions, register
`run_tests`, and load no extensions, skills, or `AGENTS.md` files from the untrusted checkout.

Clients use the Foundry **Invocations** protocol. Pi calls the Foundry **Responses** API
(`<project endpoint>/openai/v1/responses`) through a custom provider whose `fetch` swaps the
placeholder API key for a Microsoft Entra token from `DefaultAzureCredential`. The sample
contains no API keys.

> **Trust boundary:** This is not a sandbox. Repository content and model output are untrusted,
> and generated tests execute in the same container as the agent. The controls below reduce what
> a mistaken or manipulated model can do, but they do not isolate a malicious repository. Restrict
> who can invoke the agent and which repositories it accepts, and review a patch before you apply it.

## Architecture

```text
client ──POST /invocations──▶ server.ts ──▶ worker.ts
                         SSE ◀──           │  git fetch --depth 1 --filter=blob:none (sparse)
                                           ▼
                                       agent.ts ── Pi SDK session (in-process)
                                           │   tools: read, ls, write (confined), run_tests
                                           │   model: Foundry Responses API + Entra token (model.ts)
                                           ▼
                                   workspace.ts ── node --permission --test <file>
```

| File | Purpose |
| --- | --- |
| `src/server.ts` | HTTP server: `GET /readiness`, `POST /invocations` (server-sent events). |
| `src/request.ts` | Validates the repository, ref, and target path. |
| `src/worker.ts` | Fetches the commit, runs Pi, runs the final tests, builds the patch, and deletes the workspace. |
| `src/agent.ts` | Creates the Pi session, system prompt, tool allowlist, `run_tests` tool, and limits. |
| `src/workspace.ts` | Confined Pi file operations and the permission-restricted test runner. |
| `src/model.ts` | Registers the Foundry deployment as a Pi provider with Entra authentication. |

## Prerequisites

- A Linux or macOS shell (or WSL on Windows), Node.js 26.4.0 or later, Git 2.25 or later, and npm.
- A Foundry project with a tool-capable model deployment that supports the Responses API, and
  an identity that can call it. Locally, that is your Azure CLI sign-in, which needs a
  model-inference role on the project, such as **Foundry User** (formerly Azure AI User). When
  deployed, the hosted agent's own identity calls the model; it can use models in its own project
  without a role assignment.
- The [Azure Developer CLI](https://learn.microsoft.com/azure/developer/azure-developer-cli/install-azd)
  and its Foundry agents extension for deployment.
- A public GitHub repository with a dependency-free JavaScript module to test. The tests can import
  only Node.js built-in modules and files from the target's directory or the repository root; the
  worker does not install dependencies.

## Try the pricing example

`demo/src/pricing.mjs` is a small dependency-free module in this repository. To use it, allow
`microsoft-foundry/foundry-samples` and set the target to
`samples/typescript/hosted-agents/bring-your-own/invocations/pi/demo/src/pricing.mjs`. The sparse
checkout fetches only that directory and the repository's root files, not the whole repository.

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
    "target": "samples/typescript/hosted-agents/bring-your-own/invocations/pi/demo/src/pricing.mjs"
  }'
```

`repository` may be omitted when only one repository is allowed, and `ref` defaults to the
repository's default branch (`HEAD`). A plain-text body, or JSON with only an `input` or `message`
string, is treated as the target path. `azd ai agent invoke` sends a positional message as a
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
Validation errors are returned before streaming starts as HTTP 400, 413, or 429 with
`{"error": "..."}`.

```json
{
  "status": "passed",
  "repository": "microsoft-foundry/foundry-samples",
  "ref": "main",
  "commit": "<full commit SHA>",
  "target": ".../demo/src/pricing.mjs",
  "testFile": ".../demo/src/pricing.pi.test.mjs",
  "patch": "diff --git a/.../pricing.pi.test.mjs b/.../pricing.pi.test.mjs\nnew file mode 100644\n...",
  "tests": { "exitCode": 0, "output": "✔ ...", "durationMs": 120 },
  "summary": "Pi's summary of what the tests cover and any suspected bugs."
}
```

- `status` is `passed` only if the worker's own final run of the test file exits with 0. Pi's
  claims are not trusted. `failed` still returns the patch and output so that you can inspect them.
- An `error` event (`{"message": "..."}`) means no usable result. Examples: the target does not
  exist, the test file already exists, Pi did not write a file, the workspace changed unexpectedly,
  a model error occurred, a limit was exceeded, or the job timed out or was canceled.
- Apply the patch to the same commit with `git apply`.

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
azd env new pi-worker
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
  "samples/typescript/hosted-agents/bring-your-own/invocations/pi/demo/src/pricing.mjs"
```

The included `azure.yaml` can alternatively provision a project and a default `gpt-5.4-mini`
deployment with `azd provision`.

**RBAC:** the hosted agent calls the model as its own agent identity. Foundry grants that identity
model inference in its own project by default, so no role assignment is needed when the model
deployment is in the same project. Callers need permission to invoke agents in the project, such
as the **Foundry Agent Consumer** or **Foundry User** role. See
[Hosted agent permissions](https://learn.microsoft.com/azure/foundry/agents/concepts/hosted-agent-permissions).
The worker needs no GitHub credentials and no other Azure permissions.

## Security model

- **Repository and ref.** Only repositories in `ALLOWED_GITHUB_REPOSITORIES` are accepted. Refs and
  target paths are validated, and the target must be a regular `.js`, `.mjs`, or `.cjs` file of
  256 KiB or less. Hidden and `node_modules` path segments are rejected.
- **Checkout.** Each job runs `git fetch --depth 1 --filter=blob:none` and a sparse checkout of the
  target's directory into a new temporary directory. Git runs without system or global
  configuration, credential prompts, or hooks. `core.symlinks=false` checks out symbolic links as
  plain files. Submodules are not fetched.
- **Pi configuration.** A custom Pi `ResourceLoader` loads no extensions, skills, prompt templates,
  themes, or `AGENTS.md` files. That keeps repository files out of the system prompt and keeps
  repository code from loading as Pi extensions. Pi's runtime state lives in a private directory
  outside the checkout, and Pi sessions are held in memory.
- **Tools.** The Pi tool allowlist is `read`, `ls`, `write`, and `run_tests`. Pi has no `bash`,
  `edit`, `grep`, or `find` tools here. `read` and `ls` resolve symbolic links and refuse paths
  outside the checkout, `.git`, and `.env*` files. `write` can create only the one test file, up to
  64 KiB, with `O_NOFOLLOW`. A job can make at most 40 tool calls and 5 test runs.
- **Test execution.** Tests run as `node --permission --allow-fs-read=<checkout> --test
  --test-isolation=none <test file>` with an empty environment, a 60-second timeout, and a 32 KiB
  output cap. The Node.js
  [permission model](https://nodejs.org/api/permissions.html#permission-model) then denies file
  writes, reads outside the checkout, network access, child processes, and worker threads. The
  model has no secrets to read: the Entra token is acquired in the server process and never
  enters the test environment. Node.js documents this model as a seat belt, **not** a security
  boundary against malicious code. Native add-ons and undiscovered bypasses can escape it, and the
  process runs as the container user.
- **Model egress.** The provider's `fetch` allows only `POST` to the project's Responses endpoint
  and refuses redirects.
- **Lifetime.** Each job's workspace, Pi state, and Git home are deleted when the job ends,
  including on error and cancellation. Nothing persists between invocations, including
  invocations in the same session.

## Behavior and limits

- One job runs at a time per container; additional requests receive HTTP 429. A request body is
  limited to 16 KiB. A job times out after 10 minutes and is canceled when the client
  disconnects. Cancellation aborts Pi and kills the running test process group.
- Only JavaScript modules whose tests need nothing beyond Node.js built-ins and files in the sparse
  checkout are supported. Packages are not installed. TypeScript sources, browser code, and code
  that needs network, timers, or file writes in tests are out of scope unless you adapt the worker.
- Generated tests describe current behavior. Pi is asked to report suspected bugs in its
  summary instead of writing failing tests. Review the tests; passing tests do not prove the module
  is correct.
- Private repositories are not supported. Adding them requires a read-only credential kept out of
  the Pi and test environments.
