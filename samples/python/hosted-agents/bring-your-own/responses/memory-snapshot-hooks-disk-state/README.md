<!-- Begin standard disclaimer — do not modify -->
**IMPORTANT!** All samples and other resources made available in this GitHub repository ("samples") are designed to assist in accelerating development of agents, solutions, and agent workflows for various scenarios. Review all provided resources and carefully test output behavior in the context of your use case. AI responses may be inaccurate and AI actions should be monitored with human oversight. Learn more in the transparency note for [Agent Service](https://learn.microsoft.com/en-us/azure/ai-foundry/responsible-ai/agents/transparency-note).

Agents, solutions, or other output you create may be subject to legal and regulatory requirements, may require licenses, or may not be suitable for all industries, scenarios, or use cases. By using any sample, you are acknowledging that any output created using those samples are solely your responsibility, and that you will comply with all applicable laws, regulations, and relevant safety standards, terms of service, and codes of conduct.

Third-party samples contained in this folder are subject to their own designated terms, and they have not been tested or verified by Microsoft or its affiliates.

Microsoft has no responsibility to you or others with respect to any of these samples or any resulting output.
<!-- End standard disclaimer -->

# What this sample demonstrates

> For the same hooks without per-session files under `$HOME`, see the [core memory snapshot hooks sample](../memory-snapshot-hooks/).

A Bring Your Own hosted agent on the **Responses protocol** that shows production-grade
[memory snapshot](https://learn.microsoft.com/en-us/azure/foundry/agents/how-to/use-hosted-agent-memory-snapshots)
hooks for **application-owned** resources. The agent is a small support knowledge agent. It:

- warms up once before capture, so every restored session starts with a loaded knowledge index;
- keeps support notes in a SQLite database under `$HOME`;
- releases every application-owned file and client in `before_snapshot`;
- reseeds user-space randomness first in `after_restore`, then rebuilds its database handle and model clients;
- keeps both hooks idempotent and retry-safe, with sanitized errors;
- proves per-session uniqueness with non-secret fingerprints;
- makes each hook visible in Application Insights.

The same code works with and without memory snapshots. Notes the agent writes under `$HOME` are still there when the session resumes after idle and after you deploy a new version of the agent (see [Storage behavior](#storage-behavior)).

## How it works

The code is split into three modules in [`src/memory-snapshot-hooks-disk-state-python-responses`](src/memory-snapshot-hooks-disk-state-python-responses):

| Module | Responsibility |
| --- | --- |
| [`main.py`](src/memory-snapshot-hooks-disk-state-python-responses/main.py) | `create_app()` registers the Responses handler, readiness, and both hooks. `main()` warms up, runs the server, and releases resources on every exit. Importing the module has no side effects. |
| [`resources.py`](src/memory-snapshot-hooks-disk-state-python-responses/resources.py) | Knowledge index, SQLite notes database, model clients, the readiness phase, and `release_all()`. |
| [`hooks.py`](src/memory-snapshot-hooks-disk-state-python-responses/hooks.py) | `reseed()`, fingerprints, `before_snapshot`, `after_restore`, telemetry flush, and error sanitization. |

Follow the shared [Python startup configuration](https://github.com/microsoft-foundry/foundry-samples/blob/main/samples/python/hosted-agents/README.md#python-startup-configuration)
for deployment environments and dependency compatibility.

### Commands

| Input | Reply |
| --- | --- |
| `status` | JSON with `restored`, a hashed `restore` ID, agent `version`, `instance` ID, `fingerprints`, note count, `snapshot_age_s`, followed by `MSH-STATUS-OK`. No model call. |
| `note: <text>` | Saves a note under `$HOME/support/notes.db` and replies `NOTE-SAVED <count>`. No model call. |
| `notes` | Lists saved notes. No model call. |
| anything else | Retrieves the top support articles, asks the model, and appends `[source: KB-nn]`. |

### Lifecycle

1. **Warm-up.** `main()` loads the knowledge index, opens the notes database, and constructs the model clients, then starts the server.
2. **`before_snapshot`.** Foundry calls the hook once the agent reports ready. The sample closes the notes database and the model clients.
3. **Snapshot.** Foundry captures the warmed-up process for the agent version.
4. **Restore.** Each new session starts from that snapshot.
5. **`after_restore`.** The sample reseeds randomness, reopens the notes database, and rebuilds the model clients.
6. **Requests.** Foundry forwards the session's requests only after `after_restore` succeeds.

- **Startup.** `main()` builds the host first (it configures telemetry), moves the working directory off `$HOME`, and calls `warm_up()` before `app.run()`, so the port opens only when the agent is warm. Warm-up is local: it loads and indexes `knowledge.json`, opens the notes database, and constructs the model clients without requesting a token or calling the model.
- **Readiness contract.** `GET /readiness` returns `200` only in the `READY` phase and `503` while a hook runs, after a failed hook, or after `before_snapshot` released resources. The check is local and cheap. Foundry waits for readiness before it calls `before_snapshot`; after a restore, a successful `after_restore` is what lets requests through.
- **No requests during hooks.** Foundry calls `before_snapshot` before any session uses the process, and forwards a session's requests only after `after_restore` succeeds. The sample therefore needs no request gate.
- **Shutdown.** The Responses host owns the shutdown handler and drains in-flight requests inside `app.run()`. The sample registers no shutdown handler; `main()` releases resources in a `finally` block after `run()` returns or fails.

### What is released and rebuilt

| Resource | Warm-up | `before_snapshot` | `after_restore` | Why |
| --- | --- | --- | --- | --- |
| Knowledge index from `knowledge.json` | load and index | kept | kept | Immutable and expensive to build; this is the work the snapshot saves. |
| Notes database `$HOME/support/notes.db` (WAL) | open | close | reopen | Files and memory mappings under `$HOME` must be closed before the snapshot. Closing the last connection checkpoints the WAL and removes `-wal`/`-shm`. |
| `DefaultAzureCredential` → `AIProjectClient` → OpenAI client | construct | close (reverse order) | construct after the reseed | Connection pools, TLS sessions, and token caches must not be shared by restored sessions. |
| Instance ID and fingerprints | generate | — | regenerate | Prove that each restored session is unique. |

`release_all()` closes handles in reverse acquisition order, attempts every close even after one fails, clears each handle only after its close succeeds, and raises once at the end. A retried hook therefore closes only what is still open. `after_restore` calls `release_all()` before reopening, so a retry or a second restore never leaks a handle. Both hooks fail only for local faults, such as a database that can't be opened. Neither makes an application network call. The only network I/O is the best-effort telemetry flush in `before_snapshot`; `after_restore` makes none.

### Uniqueness after restore

Every session restored from one snapshot starts with the same process memory. Without a reseed, user-space random generators repeat across sessions: Python `random` (which also generates OpenTelemetry span IDs), OpenSSL's generator used by `ssl`, and the separate OpenSSL bundled with `cryptography`. `os.urandom` and `secrets` read the operating system's generator, which has been fresh after restore on Foundry; treat that as an observed behavior, not a portable guarantee.

`reseed()` is the first statement of `after_restore`, before any span or client is created:

```python
random.seed(os.urandom(32))
ssl.RAND_add(os.urandom(32), 32.0)
seed = os.urandom(32)
Binding().lib.RAND_add(seed, len(seed), 32.0)  # cryptography.hazmat.bindings.openssl.binding
```

If your agent might run without `cryptography`, guard the import:

```python
try:
    from cryptography.hazmat.bindings.openssl.binding import Binding
except ImportError:
    Binding = None
```

Keep the `cryptography` reseed even though this sample doesn't use `cryptography` before capture. If your warm-up does (for example, to generate or load keys), every restored session otherwise produces the same random values and keys, such as identical X25519 key pairs.

Recreate any module-owned `random.Random()` objects in the same function, and use `secrets` or `uuid.uuid4()` for identifiers. In testing, restored sessions without the reseed produced identical generator output, and every session was distinct with it. A unit test checks that `RAND_add` remains available in the pinned `cryptography` version.

The `status` command and the `snapshot.after_restore` span expose four fingerprints computed once, right after the reseed. Each is the first 12 hex characters of a SHA-256 digest; none is a raw random value or key:

| Fingerprint | Source |
| --- | --- |
| `random` | `random.getrandbits(128)` |
| `ssl` | `ssl.RAND_bytes(16)` |
| `x25519` | public key of a throwaway X25519 key pair (the private key is discarded) |
| `span` | ID of the `snapshot.after_restore` span, generated in the process |

Other libraries can hold their own randomness or TLS state, such as gRPC (BoringSSL), binary database drivers, private `random.Random` instances, and NumPy's global generator. `PYTHONHASHSEED` can't be reseeded after startup.

> [!IMPORTANT]
> These hooks cover **application-owned** state only. Objects that the SDK creates before capture, such as the Responses storage provider with its credential and transport and the telemetry exporters and their connections, keep their pre-snapshot state, as does code that runs before the user hook. The application can't rebuild them, and this sample makes no claim about whole-process freshness.

### Storage behavior

Notes the agent writes under `$HOME` are still there when the session resumes after idle and after you deploy a new version of the agent: the session keeps its `$HOME`, and the restored process reopens the same database.

Correctness never depends on notes persisting; conversation state is stored by Foundry. A session can keep a database created by an earlier version of your agent, so schema changes must be idempotent: the sample uses `CREATE TABLE IF NOT EXISTS` and `PRAGMA user_version`.

### Time budgets

`before_snapshot` must return within 60 seconds. Foundry waits up to 30 seconds for each `after_restore` call and makes up to three attempts when the hook returns a server error or doesn't answer ([Enable memory snapshots](https://learn.microsoft.com/en-us/azure/foundry/agents/how-to/use-hosted-agent-memory-snapshots)). A hook can therefore run more than once, so both hooks must be safe to retry. This sample targets under 10 seconds for `before_snapshot` and under 5 seconds for `after_restore`; the unit tests measure both.

`flush_spans_async` and `AgentSessionContext` are experimental SDK APIs and log a one-time warning when first used.

## Prerequisites

1. An existing Foundry project with a deployed model (or create them during setup in Option 1).
2. **Python 3.13.**
3. **uv 0.11.7 or later** — [Install uv](https://docs.astral.sh/uv/getting-started/installation/).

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

No cloning required. Create a new folder and initialize from the manifest:

```bash
mkdir memory-snapshot-hooks-disk-state && cd memory-snapshot-hooks-disk-state
azd ai agent init -m https://github.com/microsoft-foundry/foundry-samples/blob/main/samples/python/hosted-agents/bring-your-own/responses/memory-snapshot-hooks-disk-state/azure.yaml
```

Follow the prompts to configure your Foundry project and model deployment. If you don't have an existing Foundry project, `azd ai agent init` will guide you through creating one.

### Provision Azure resources (if needed)

```bash
azd provision
```

### Run the agent locally

```bash
azd ai agent run
```

The agent host starts on `http://localhost:8088`.

### Invoke the local agent

In a separate terminal, from the project directory:

```bash
azd ai agent invoke --local "status"
azd ai agent invoke --local "How do I reset a forgotten password?"
```

### Deploy to Foundry

The committed `azure.yaml` is the **cold-start compatibility path**: it doesn't enable memory snapshots, so the hooks aren't called and the agent behaves like any other hosted agent.

```bash
azd deploy
```

For the full deployment guide, see [Deploy a hosted agent](https://learn.microsoft.com/en-us/azure/foundry/agents/how-to/deploy-hosted-agent).

### Invoke the deployed agent

```bash
azd ai agent invoke "status"
azd ai agent invoke "note: hello"
azd ai agent invoke "How do I reset a forgotten password?"
```

### Enable memory snapshots

Memory snapshots are in preview. Enabling them with `azd` requires `azd` 1.37.0 or later and the `azure.ai.agents` extension 1.0.0-beta.23 or later; the cold-start path above works with the earlier versions in the prerequisites.

Add `enableMemorySnapshot: true` to the agent service in `azure.yaml`:

```yaml
services:
  memory-snapshot-hooks-disk-state-python-responses:
    host: azure.ai.agent
    # ...existing settings...
    enableMemorySnapshot: true
```

Then turn on the preview CLI switch and deploy a new version:

```bash
export AZD_ALPHA_ENABLE_AGENTS_MEMORY_SNAPSHOT=true
azd deploy
```

If you create versions through the REST API instead, add `"enable_memory_snapshot": true` to the hosted agent definition.

Confirm that snapshots are active by starting a new session:

```bash
azd ai agent invoke --new-session "status"
```

The reply must show `"restored": true`. If it shows `false`, the session started cold and memory snapshots aren't active for that version.

To see a note survive idle and a new version, keep using the same session, and pass the session ID that `azd` printed on the `Session:` line of an earlier invoke. A running session keeps its current version until it goes idle, so wait longer than the version's idle timeout (15 minutes by default) before you read the notes. `azd deploy` creates a new version only when the code or settings changed.

```bash
azd ai agent invoke "note: hello"
azd deploy
# Wait until the session is idle, then:
azd ai agent invoke --session-id <session-id> "status"
azd ai agent invoke --session-id <session-id> "notes"
```

The `status` reply must show the new `version` and `"restored": true`, and `notes` must still list `hello`.

## Option 2: VS Code (Foundry Toolkit)

### Prerequisites

1. **VS Code** with the **[Foundry Toolkit](https://marketplace.visualstudio.com/items?itemName=ms-windows-ai-studio.windows-ai-studio)** extension installed.
2. For debugging Python in VS Code, install the **[Python](https://marketplace.visualstudio.com/items?itemName=ms-python.python)** extension pack.
3. **Azure CLI** — [Install Azure CLI](https://learn.microsoft.com/cli/azure/install-azure-cli), then run `az login` in the VS Code integrated terminal.

### Set up the Python virtual environment

Install the locked dependencies from `pyproject.toml` and `uv.lock`:

```bash
cd src/memory-snapshot-hooks-disk-state-python-responses
uv sync --frozen
```

Then select the `.venv` interpreter with **Python: Select Interpreter**. See the [Python Hosted Agent dependency policy](https://github.com/microsoft-foundry/foundry-samples/blob/main/samples/python/hosted-agents/DEPENDENCY_POLICY.md) when you change dependencies.

### Run and debug the agent

Press **F5** to start the agent. The agent starts and the **Agent Inspector** opens automatically. Send `status` in the Inspector.

### Or run manually, then open the Inspector

1. Set `FOUNDRY_PROJECT_ENDPOINT` and `AZURE_AI_MODEL_DEPLOYMENT_NAME` (see `.env.example`) and sign in with `az login`.
2. Start the agent: `uv run --no-sync python main.py` (listens on `http://localhost:8088`).
3. Command Palette (`Ctrl+Shift+P`) → **Foundry Toolkit: Open Agent Inspector**, then send a message to test.

### Deploy to Foundry

1. Open the Command Palette (`Ctrl+Shift+P`) and run **Foundry Toolkit: Deploy Hosted Agent**. The extension opens a **Deploy Hosted Agent** wizard and reads `azure.yaml` to identify the service source folder and auto-populate settings.
2. If prompted, complete **Foundry Project Setup** to select subscription and project.
3. On the **Basics** tab, choose the **Code** deployment method and confirm the agent name.
4. On **Review + Deploy**, confirm runtime details, pick **CPU and Memory** size, and click **Deploy**.
5. After deployment, invoke the agent in the Agent Playground and stream live logs from the **Logs** tab.

## Verify in Application Insights

Each hook emits one span (`snapshot.before_snapshot` or `snapshot.after_restore`) with a `snapshot.step` event per step and the attributes `snapshot.outcome`, `snapshot.duration_ms`, `snapshot.instance_id`, the hashed `snapshot.restore`, `snapshot.age_s`, and the fingerprints. The restore span carries `microsoft.session.id`. Each hook also writes one log line that starts with `snapshot.`, `before_snapshot` then makes a best-effort flush of spans and logs, so buffered telemetry isn't frozen into the snapshot. The flush waits for the exporter, which retries, so it can take longer than its nominal timeout; `before_snapshot` runs off the request path and has a longer timeout. `after_restore` doesn't flush, so a slow telemetry endpoint can't delay a restore: its span and log line are exported on the SDK's normal batch schedule, and the log line also goes to the container console at once. `/readiness` stays `503` until `after_restore` has finished. If the reseed fails, `after_restore` writes only the log line (`snapshot.after_restore outcome=failed error=after_restore:reseed:<ExceptionType>`) and creates no span, because span IDs come from the generator that failed to reseed.

Telemetry arrives after 3 to 5 minutes. Correlate by session or instance ID rather than by role instance. Run these queries against the Log Analytics workspace connected to your Application Insights resource:

```kql
AppDependencies
| where TimeGenerated > ago(1d) and Name startswith "snapshot."
| project TimeGenerated, Name, Success, DurationMs,
          Session = tostring(Properties["microsoft.session.id"]),
          Outcome = tostring(Properties["snapshot.outcome"]),
          Instance = tostring(Properties["snapshot.instance_id"]), OperationId
| order by TimeGenerated desc
```

```kql
AppTraces
| where TimeGenerated > ago(1d) and Message startswith "snapshot."
| project TimeGenerated, Message, SeverityLevel, Session = tostring(Properties["microsoft.session.id"]), OperationId
```

The SDK's access-log line for `POST /_before_snapshot` is written after the response and can appear once for each restored session.

`azure.yaml` sets `OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT` to `"false"`, so prompts and completions aren't recorded in telemetry. The SDK default is `true`; set the value to `"true"` only if you need message content for debugging.

## Production checklist

1. **Scope.** The hooks cover application-owned state only. SDK-owned objects, such as the storage provider and its credential and the telemetry exporters, are created before capture and aren't rebuilt.
2. **Single-slot hooks.** `before_snapshot_handler`, `after_restore_handler`, `readiness_handler`, and `shutdown_handler` each hold one function. Extend your existing hook; don't register a second one. The Responses host already uses the shutdown slot.
3. **Reseed first.** Call `reseed()` as the first statement of `after_restore`.
4. **Recreate clients.** Close every client in `before_snapshot` and create it again after the reseed.
5. **Free `$HOME`.** Close files and database connections under `$HOME` in `before_snapshot`, keep the process working directory outside `$HOME`, and stop child processes, as shown in the following pattern. Otherwise the snapshot fails.
6. **Retry safety.** Make both hooks idempotent and safe to retry.
7. **Schema compatibility.** Make schema changes idempotent and accept databases created by earlier versions of your agent.
8. **Telemetry.** Flush spans and logs at the end of `before_snapshot`, and wait for the flush. Don't flush in `after_restore`: the export has no reliable time limit.
9. **No secrets in errors.** Report only the step and exception type.

<!-- subprocess-snippet -->
If your agent runs child processes, stop them in `before_snapshot` and start them again in `after_restore`, after `reseed()`:

```python
import subprocess

STOP_TIMEOUT_S = 5
child: subprocess.Popen | None = None


def start_child(command: list[str]) -> None:
    """Call during warm-up and in after_restore, after reseed()."""
    global child
    stop_child()
    child = subprocess.Popen(command, cwd="/")  # keep the child's working directory off $HOME


def stop_child() -> None:
    """Call in before_snapshot: terminate, wait briefly, then kill."""
    global child
    if child is None:
        return
    child.terminate()
    try:
        child.wait(timeout=STOP_TIMEOUT_S)
    except subprocess.TimeoutExpired:
        child.kill()
        child.wait()
    child = None
```

## Troubleshooting

### Snapshot capture fails and the version status is `failed`

Read the error message in the agent version response, then check the application logs for warm-up, readiness, and `before_snapshot` errors. The snapshot fails if the process still uses `$HOME`: close every file and database connection under `$HOME` in `before_snapshot`, keep the working directory outside `$HOME`, and stop any child process that uses it. On Linux, list what's still open with `ls -l /proc/<pid>/fd` and `grep "$HOME" /proc/<pid>/maps`. The unit test `test_before_snapshot_releases_everything_under_home` performs the same check.

### Sessions fail with `session_restore_failed`

`after_restore` failed. Find the `snapshot.after_restore outcome=failed` log line and the failed `snapshot.step` event. The SDK logs a `HookError` such as `after_restore:open_notes_db:OperationalError`, which names the hook, the step, and the exception type. A reseed failure writes only the log line, with no span or step event. Readiness stays `503` until a retry succeeds. If every attempt fails, Foundry records the failure for that restore, so later requests to the session return the same error; after you fix the cause, stop the session and send another request.

### Requests to a new or resumed session fail after about 90 seconds

`after_restore` is too slow. Check `snapshot.duration_ms` and the step events for the slow step. Keep `after_restore` local: don't call the network, flush telemetry, request tokens, or call the model. In `before_snapshot`, the only network call should be the telemetry flush.

## Next steps

- [Enable memory snapshots for hosted agents](https://learn.microsoft.com/en-us/azure/foundry/agents/how-to/use-hosted-agent-memory-snapshots)
- [Manage hosted agent sessions](https://learn.microsoft.com/en-us/azure/foundry/agents/how-to/manage-hosted-sessions)
- [uv and pyproject sample](../uv-pyproject/)
- Prior art on snapshot uniqueness and hooks:
  [AWS Lambda SnapStart runtime hooks for Python](https://docs.aws.amazon.com/lambda/latest/dg/snapstart-runtime-hooks-python.html),
  [AWS Lambda SnapStart uniqueness](https://docs.aws.amazon.com/lambda/latest/dg/snapstart-uniqueness.html),
  [OpenJDK CRaC](https://openjdk.org/projects/crac/), and
  [Firecracker random for clones](https://github.com/firecracker-microvm/firecracker/blob/main/docs/snapshotting/random-for-clones.md)
