# Resilient Copilot: architecture and recovery boundaries

## Overview

This sample runs a real GitHub Copilot SDK agent through the Foundry Invocations
protocol. The Copilot SDK owns the model-and-tool loop. An AgentServer
`@multi_turn_task` supervises that loop, supplies lease-based recovery, and
maintains a reconnectable event stream.

Dependencies are pinned in `src/resilient-copilot/pyproject.toml` and `uv.lock`.
The sample uses GitHub Copilot SDK 1.0.11, AgentServer Core 2.1.0 and
AgentServer Invocations 1.1.0. The deployment manifest uses Python 3.13 code
deployment; the Dockerfile provides a container alternative.

## Components

| Component | Responsibility |
|---|---|
| `main.py` | HTTP invocation, follow-up, elicitation and cancellation routes |
| `agent.py` | One resilient multi-turn task per Foundry session; owns durable state and event handling |
| `copilot_session.py` | Copilot session lifecycle, token acquisition, native controls, hooks and event pump |
| `copilot_background.py` | Parent idleness plus SDK-tracked background subagents and shell commands |
| `store.py` | Session snapshot packing, State Store persistence and restoration |
| `tests/` | Offline regression tests for snapshot and lifecycle boundaries |

```text
Client requests
      |
      v
Invocations host -----> per-session supervision
                              |
                 +------------+------------+
                 |                         |
                 v                         v
          Copilot SDK/CLI           Foundry State Store
          model + tools             application state
                 |                 session snapshots
                 v
          file-backed events ------> reconnecting clients
```

The task and the Copilot session have related identities, but different roles:
the task records execution lifecycle; the Copilot session holds conversation
and planning state. Session identifiers must be validated and filesystem paths
confined before the SDK is started or snapshots are accessed.

## Persistence

There are three distinct persistence boundaries:

1. **Task record.** The framework retains the input and lease state needed to
   invoke the handler after a restart. A multi-turn return suspends the task;
   it does not persist the handler's returned output.
2. **Application state and session snapshot.** The sample saves its control
   state in `FoundryStateStore`. A required-only snapshot contains the CLI's
   recovery databases, conversation/configuration, plan and explicitly
   declared required artifacts. Optional outputs remain on runtime disk.
   Separate invocation-keyed records preserve
   each turn's polling status across later turns in the same session.
   Both the state item and the snapshot are written with an ETag
   precondition: the one this execution last read, restored or wrote, or
   create-only for a new item. An execution therefore never overwrites another
   execution's write. Each write is tagged with a unique write id, so a
   conflict caused by the storage client retrying a write that had already
   landed is recognized as this execution's own. Any other conflict means
   another execution wrote first, and this one stands down (first writer
   wins; a stale writer also stops at its own lease check). It counts as lost
   ownership and ends the turn without further writes. The exception is
   startup, before the turn has done any work: while it still holds the
   lease, it re-reads the state and re-applies its startup changes (legacy
   migration, terminal re-entry cleanup, journaling its prompt) up to five
   times, so a prompt the framework has already handed over is never dropped.
   The state records the
   snapshot ETag it last committed. A turn whose process can't vouch for its
   local session directory (it never committed or restored this snapshot, or
   another execution has since) prefers the durable snapshot: it restores the
   snapshot, which also yields the ETag that later commits are conditioned
   on. If no durable snapshot exists (never taken, or expired), the turn keeps
   the local copy. Storage is named by `sha256(session_id)`; pre-hash (legacy)
   data used the raw id. A valid id shaped like such a hash (in either case)
   would name another session's current data under the legacy scheme, so its
   legacy data is read only when it proves its owner: the config directory or
   snapshot archive must hold `session-state/<session_id>`. Legacy control
   records carry no owner, so they are never read for such an id.
3. **Replay stream.** Copilot events are written to a file-backed stream with
   increasing sequence numbers. This is separate from the State Store snapshot;
   saving an event is not proof that the session snapshot was committed. Each
   event is retained for 25 hours, longer than the default 1-day turn timeout,
   so a late reconnect still sees the turn's elicitation requests. A restarted
   process reloads the replay file on reconnect, but only for invocations with a
   status record. A finished turn's reloaded replay is closed so the reconnect
   ends; if it has no events (expired, or never on this replica) the reconnect
   returns 404 and the client polls for status. Each request claims its
   invocation id with an atomic create in a separate State Store (an exclusive
   file locally) before any stream or status exists, so concurrent requests
   can't share an id across sessions or replicas. The claim is released only
   when the request knows nothing was delivered or started: a busy response,
   a rejection before sending (journal full or oversized, or an `input_id`
   conflict), or a failure looking up the status record or creating the
   replay stream. Every other outcome keeps the id claimed (30-day
   retention), including any other failure or disconnect while the input is
   being routed. That covers a client disconnect while the task consumer may
   still be delivering the input, a failure after sending, a crash, and a
   `task.start()` call whose outcome is unknown. A retry
   with the same id therefore gets `409` instead of delivering the input twice;
   clients should send a new invocation id for each new request. A
   non-recovered entry that finds another framework input's record also
   leaves that record and stream untouched.

In hosted execution the State Store is platform-backed. Local execution uses
local storage fallbacks; those do not prove survival of hosted container
replacement. The full event-history guarantee also depends on retention and
preservation of the stream's backing storage.

### Todo checkpoints

Multiple todos can finish during one Copilot turn. A todo update does not create
another Foundry turn or another independently decorated task.

The pinned Copilot CLI exposes a session workspace containing `session.db`.
After a tool finishes, the sample compares committed `todos` and `todo_deps`
rows, `plan.md`, the required-file declaration and declared file contents
against the last acknowledged state. If they changed, the hook requests a
snapshot and waits for persistence acknowledgement.

The task consumer performs the write in its execution context, then emits
`todo_checkpoint`. This is important because the Copilot SDK logs hook errors
without necessarily stopping the model. The task must fail explicitly when
checkpoint detection or persistence fails; detection errors must reach the
consumer even when the SDK suppresses the hook exception.

Live snapshots use SQLite's online backup API, rather than copying active DB
and WAL files. Database sidecars and process lock files are excluded from live
archives, and incomplete JSONL tails are omitted.
The final checkpoint uses the same live-safe path; requesting CLI shutdown
does not prove that every writer actually stopped.

Only the known CLI recovery files and declared required workspace files are
stored. The declaration is
`session-state/<session_id>/continuation-files.json`, with schema
`copilot-continuation-files/v1` and an array of workspace-relative regular-file
paths. Missing, escaping or symlink paths fail explicitly. Optional outputs,
caches and diagnostics stay on runtime disk; there is no persistent-disk
guarantee. Files outside this workspace require their own durable storage.

Each SQLite database is consistent independently. The archive is not a single
transaction across all files, and it cannot make outside tool effects exactly
once.

### One required-only archive

Keep the original `copilot-session-snapshots-v2` store and its single
`tar_gz_b64` value per session. File selection changes, not the persistence
protocol: consistent database backups, recovery history/configuration, plan
state and declared continuation artifacts share one archive.

The required-file declaration and selected files must agree. A checkpoint
must not archive a changed declaration pointing at files it did not select.
Explicitly required files such as `uv.lock` are not mistaken for CLI process
locks, and executables retain their file modes.

All packing and validation completes before the one State Store write. Failure
preserves the prior saved snapshot; success acknowledges that write. Offline
mode uses the same archive with atomic local replacement. The archive format
and v2/v1 read fallback remain compatible with existing snapshots. New writes
omit unregistered optional data, even after restoring an older full archive.

Control/HITL receipts and invocation status remain in their existing stores.
There are no new category stores, multi-item manifests or generation pointers.

### Value size and retention

Hosted snapshots are capped at the documented [1 MB State Store item limit](https://learn.microsoft.com/en-us/azure/foundry/agents/concepts/agent-state-store).
The limit applies to the serialized JSON value, including the base64-encoded
archive, not just to the compressed archive. The sample does not provision
Blob Storage. Applications that need larger snapshots should store the
archive in Blob Storage and keep a reference in the State Store. Persistence
failures must not be reported as completed work.

Snapshot retention must cover the task's recovery window, not merely a short
local demonstration. State Store item retention is write-sliding and separate
from task-record retention; keeping a task active does not refresh an untouched
snapshot.

## Invocation and native controls

A first invocation starts the resilient task. Follow-ups must wait for a ready
Copilot harness or be routed to a durable next-turn path when the previous
harness is closing.

Invocation status is keyed by invocation ID, separately from the reusable
session task. Polling an earlier invocation must not expose a later turn's
active status or payload merely because both turns share that task. Cancelling
a completed invocation must not cancel a newer invocation sharing its session.
Cancellation must also bind to the invocation's stored framework input identity
and task identity; checking status before a session-only lookup is insufficient
because a later turn can start between those operations.

Native `send(mode="immediate")` redirects an active Copilot turn.
`send(mode="enqueue")` submits a follow-up after the current work. These are
Copilot controls, distinct from the framework's cancellation-driven steering
queue.

An accepted HTTP response requires durable acceptance of the input, not merely
a send to the live subprocess. Accepted-input and human-decision records allow
recovery to find unfinished controls. A crash between delivery and its durable
receipt can require replay; this is at-least-once processing, not an exactly-once
message or effect guarantee.

Initial input IDs are reserved before harness readiness. Every turn's initial
prompt is journaled before the CLI starts (a direct task start without an
`input_id` gets an internal `invocation:<id>` key that no client ID can match),
and startup delivers the unfinished journal in arrival order. Before the CLI
creates its workspace database, persist the delivery receipt in the journal
without claiming a snapshot. Post-tool/final checkpoints still require the recovery
databases. Once a snapshot exists, a missing required database is an error,
not another startup deferral.

Callers may supply a stable `input_id` for native follow-up retries. Conflicting
content for the same ID is rejected before checking its delivery status.
An absent ID is generated; an explicitly invalid value is rejected.
The unfinished-input journal is bounded
to 32 entries and 512 KiB of JSON; it is not an unbounded message queue.
A full journal never blocks the turn that could drain it. A starting turn
whose prompt finds no room (or finds older starts already waiting) parks it,
durably and in arrival order, in a bounded `deferred_starts` list (16 entries,
256 KiB). This applies to a steering-short-circuited turn, which cannot drain.
A running turn first delivers the journal's backlog, then, after each idle
that covers it, moves waiting starts into the freed room, oldest first, and
delivers them before finishing. While starts wait, new native inputs get the
"journal is full" rejection so they cannot overtake them. Only when the
waiting list is full too is a start refused, visibly, with a "resend" error.
An explicit cancel retires the invocation's own waiting start and keeps the
others.
Once a harness enters closing, further inputs use a framework-durable next
turn instead of being sent to the closing subprocess. Concurrent inputs share
one replacement reservation: its first claimant calls `task.start()`, and the
others wait for that harness and deliver natively. A reservation whose startup
failed is replaced rather than reused, so a waiting input can claim the next
start instead of inheriting another request's failure. Only a failure of the
start itself releases the reservation: once `task.start()` is requested it runs
shielded from the HTTP request, because a client disconnect does not undo an
accepted start, and a second start would steer into and cancel that turn. A
slot brought up by a running handler is likewise never claimable for another
start.

The native-send adapter uses the pinned SDK's reader-thread response callback
to separate an old queued idle notification from completion of newly submitted
work. This is a version-specific integration covered by ordering tests; keep
the dependency lock and those tests together when upgrading the SDK. An abort
enqueues its stop marker before calling the CLI, so idles after that marker are
kept: dropping the abort's idle would leave a stopping event pump waiting
forever. A stop interrupts a send that is still waiting for Copilot's answer
(`SendInterruptedError`) and aborts again, because the input may have started
a turn the earlier abort did not cover.

SDK reader-thread callbacks are marshalled onto the harness's owning event
loop before touching its asyncio queue. Cancelling a send also cancels and
awaits its outstanding receiver; an item dequeued concurrently must be retained
in order, not discarded during cleanup.

## Background work

A parent `session.idle` does not end the turn. Copilot can leave background
subagents and attached or detached shell commands running, and their
completion starts a follow-up model turn. Closing the client at the first idle
would kill that work, so the event pump keeps the task alive until:

- the parent session is idle (subagent idle and error events carry an
  `agentId` or parent link and are ignored for completion);
- the refreshed `session.rpc.tasks` inventory has no `running` entries; and
- when background work was seen, a 10-second grace passes without a new parent
  turn starting.

The inventory is re-read on `session.background_tasks_changed`, subagent
events and parent idle, and every 30 seconds while work is outstanding. An
inventory error keeps the last known running set and retries; it never
completes the turn early. An explicit abort (cancellation or shutdown) ends at
the next parent idle, or after the 15-second abort settle deadline, without
waiting for background work, because closing the client stops that work.

Only SDK-tracked work is covered. There is no cap on how long a detached
command may run; the task lifetime, cancellation and shutdown still apply.
Process memory of a running shell does not survive a crash: recovery restores
the snapshotted session and re-drives its input, so non-idempotent side effects
still need application-level reconciliation.

## Human in the loop

The elicitation callback records the pending question and exposes it to the
client. Live responses resolve a pending Copilot Future. After a crash that
Future is gone, so the sample must validate the reply against the durable
question ID and preserve its action and optional content.

`accept` with empty content, `decline` and `cancel` are valid decisions.
Before routing, validate the body session against the request's resolved
session. Hosted callers answer through the invocation endpoint, which binds to
the caller's session. The local `/elicit` shortcut accepts `agent_session_id`
when no host session is configured. The body cannot override either binding.
Unknown or stale question IDs must not be injected into another question's
conversation. A recovered decision can be delivered as a structured message
when the original Future no longer exists; the question may be asked again.

Completing an in-memory Future is not proof that the CLI durably consumed a
decision. Keep the accepted decision replayable until a valid session idle
boundary. An unrelated todo checkpoint does not confirm a decision. Question
updates must be serialized, and completing one decision must not erase a
different pending question.

An identical retry of a submitted decision returns its existing receipt rather
than delivering another message. A conflicting action or content for that
question is rejected before modifying the accepted decision.

The per-turn watchdog remains applicable while the handler is running or
parked on an elicitation. The sample is not an unlimited human-wait workflow
engine.

## Recovery

When the framework invokes an interrupted task as `recovered`, the handler
reloads its application state and restores the latest snapshot before opening
the Copilot session. Restoration is also needed on a later `resumed` turn when
the local session directory is absent after compute replacement.

If saved state promises a snapshot and it cannot be restored, fail explicitly.
Do not silently create a new conversation after an authentication, network,
SDK or corrupt-state resumption error.

Recovering an accepted input can repeat a delivery. Completed external actions
need a destination idempotency key or another application-level deduplication
mechanism. Neither a stable task ID nor a snapshot supplies exactly-once effects.

A turn records its terminal `completed`, `cancelled` or `superseded` invocation
status before retiring its input journal. If the process dies before the
framework commits the handler return, re-entry sees the terminal status,
repeats that idempotent cleanup, closes the replay stream and returns without
starting Copilot or replaying the prompt.

Native follow-up receipts carry the owning turn's `invocation_id` and `task_id`,
so clients can poll, reconnect to or cancel the turn that received the input.

## Cancellation, shutdown and errors

Explicit client cancellation winds down the current work without requesting
automatic recovery. On cancellation or shutdown, stop accepting controls but
continue handling queued internal events through the parent idle boundary so
checkpoint acknowledgements are not stranded.
Consumer-owned controls finish their durable acknowledgements; only requests
that have not been claimed may be rejected with a closing error and routed to
another turn. This prevents shutdown during a post-send snapshot from
redelivering an already-sent input. Graceful process shutdown saves state and
defers through `ctx.exit_for_recovery()` before terminating the
replay stream. If the CLI has not created its recovery databases and no snapshot
has been promised, defer without snapshotting and keep the accepted input
journal. Explicit cancellation also skips that unavailable snapshot, but
retires the invocation's controls instead. Once a snapshot is promised,
missing recovery files remain a failure. `TaskDeferred` is not a normal handler
failure.

The cancellation/shutdown watcher and its child waiters must be cancelled and
awaited when a turn ends. No wait may outlast a stop. A turn that is already
stopped when it begins never starts the CLI; a stop during the CLI start
interrupts it (the turn then closes without draining or snapshotting). The
watcher runs before the first send, so it also interrupts startup delivery. Any
send still waiting for Copilot's answer raises `SendInterruptedError`: its input
or decision stays journaled as accepted, and the turn's outcome decides what
happens to it. HTTP callers get `503 interrupted` with a receipt (`input_id` or
`elicitation_id`, `invocation_id`, `task_id`) and no `Retry-After`; the
invocation id stays claimed, because delivery is unknown. Clients should poll
the owning invocation rather than resend: unless it ends `cancelled`, the next
turn delivers the kept control. After an abort, the stopping drain ends at the
parent idle or after `ABORT_SETTLE_SECONDS` (15 seconds), whichever comes
first, so a CLI that never answers cannot block the final checkpoint. The same
deadline bounds the `session.abort` RPCs, which have no timeout of their own,
and closing the client force-stops it if `stop()` does not finish within 15
seconds. A closed harness forgets its session, so a later abort is a no-op.
Background inventory refreshes race against the harness stop signal; on abort,
the event pump cancels and joins an in-flight refresh before draining queued
events. A parent Copilot `session.error` is terminal even if no idle event
follows; a subagent's error is reported to the parent and does not end the
turn.

The turn's outcome is decided when its drain ends. A drain that reaches the
parent idle with no stop signal raised is `completed`, even if a signal arrives
while closing. Otherwise a watchdog timeout fails the turn, shutdown defers for
recovery (unless the client also cancelled), and the cause of `ctx.cancel`
decides the rest:

- An explicit cancel (the sample's HTTP cancel endpoint, or a framework cancel
  that sets `ctx.cancel_requested`) is `cancelled`. It retires the controls
  this invocation accepted and anything already delivered. Undelivered
  controls that another invocation accepted stay for the session's next turn.
- A steering cancel is `superseded`. The framework sets `pending_input_count`
  before cancelling a running turn, or pre-sets `ctx.cancel` on entry when
  newer starts are queued behind it, including on a recovered entry. A lease
  loss can only cancel a running handler, so any cancel already set on entry
  (other than a watchdog timeout) is treated as this short-circuit. A turn that
  never started keeps every control. A turn that started retires what it
  delivered, like a completed turn, so an aborted delivery is not replayed.
  Either way, the next turn delivers the undelivered controls in arrival order,
  before its own prompt.
- A cancel with no cause means the framework lost, or could not renew, the
  task's lease, and a failed ETag precondition on a state or snapshot write is
  treated the same way. A loss during startup ends the turn before it writes
  anything, its `running` status included. Later, the turn writes no session
  state or snapshot; a snapshot packed while ownership was lost is not
  committed. It marks the invocation `interrupted` (only while
  its record still says `running`, so a new owner's finished status is never
  overwritten), emits an `interrupted` frame and returns, leaving the stream
  open. `interrupted` is not terminal: a recovered owner continues the
  invocation, and reconnects and cancels treat it like `running`. If nothing
  recovers it (the lease was only unrenewable), the session's next turn
  delivers its journaled controls from the last checkpoint. The status write
  and frame are best-effort, and a failure after a lease loss never records
  `failed` or closes the stream. The lease-loss decision is made when the stop
  is first seen and never revised, because a client cancel or queued start
  that arrives later must not let the turn write. From then on every durable
  write is refused:
  - checkpoints and questions queued in the drain are unblocked without
    writing (the question is answered `cancel`; the owner's restored session
    asks it again);
  - a follow-up refused before it was durably accepted is routed to a start
    the owner receives, and a decision gets `409 no_pending_elicitation`;
  - a control already sent returns `503 interrupted`, because its accepted
    record is durable and the owner re-drives it.

The crash-simulation hook exercises a hard process exit. It must not fire again
on recovered entry merely because the resumed stream cursor exceeds its
configured threshold.

## Authentication

With a Foundry model configured, the Copilot provider obtains audience-scoped
tokens through Azure credentials. Long turns need token acquisition on demand,
rather than one bearer token fixed for the whole session. The GitHub backend
uses the configured GitHub token.

An optional model endpoint override must not replace the hosting project's
State Store binding. Cross-resource models require inference authorization for
the hosted identity.

Credentials are not snapshot contents. New token acquisition remains subject
to current identity configuration and permissions. This demonstration
auto-approves tool permissions and should only receive trusted requests.

## Validation boundaries

Offline tests exercise WAL-safe snapshots, fresh-directory restore,
acknowledgement and failure handling. Real local Copilot tests can demonstrate
todo checkpoints and session resumption using a live model.

Those results do not establish hosted State Store writes, managed-identity
authorization, Linux container replacement or platform recovery. Those require
separate deployed-agent tests. Run the commands in README; do not substitute
historical investigation logs for current validation.
