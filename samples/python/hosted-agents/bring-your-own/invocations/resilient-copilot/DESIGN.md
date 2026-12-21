# Resilient Copilot: design notes

This sample shows how little is needed to make a GitHub Copilot SDK agent
durable on Foundry hosted agents. It deliberately keeps the integration small;
the last section lists what a production agent should add.

## Roles

- **Copilot SDK** runs the agent loop in a Copilot CLI subprocess and keeps the
  conversation in a local session directory (`config_dir`). It provides native
  steering (`send(mode="immediate")`), queueing (`send(mode="enqueue")`),
  `resume_session`, and `on_elicitation_request`.
- **`@multi_turn_task(steerable=True)`** keeps a turn alive without client
  traffic, re-enters it with `entry_mode="recovered"` after a crash, and lets a
  graceful shutdown hand the turn to recovery with `ctx.exit_for_recovery()`.
- **File-backed streams** keep each invocation's events on disk, so clients can
  reconnect with `last_event_id`.
- **Foundry State Store** holds the session snapshot, pending questions, and
  per-invocation status. Without `FOUNDRY_PROJECT_ENDPOINT` the same items are
  local files.

## A turn

1. `POST /invocations` with no live turn for the session calls
   `copilot_agent.start(task_id="copilot-<session_id>")`. A reused invocation id
   is rejected (a best-effort check; see Production considerations). Only one
   request per session starts a turn on a replica; a concurrent one gets `409`,
   because a second `start()` would be framework steering, which cancels the
   running turn.
2. The task restores the latest session snapshot, if one exists, then creates
   or resumes the Copilot session. The snapshot is restored even when local
   files exist, because another replica may have run a later turn.
3. It sends the prompt and writes every Copilot event to the invocation's
   stream until the parent session is idle. Only an idle that follows the
   latest accepted send ends the turn.
4. It stops the CLI, so the files are quiescent, and saves the session
   directory as one archive item. Values larger than 1 MB are handled by the
   State Store service.
5. It records `completed` and logs `resilient-copilot: turn completed and
   checkpointed`.

While a turn is live, further `POST /invocations` requests for the session go
straight to the live Copilot session, so Copilot steers or queues them itself.

## Stops and crashes

- **Shutdown**: abort the CLI, save a snapshot, and call
  `ctx.exit_for_recovery()`. The invocation stays `running`.
- **Cancel**: abort the CLI, save a snapshot, and record `cancelled`. Cancel is
  bound to the invocation's own framework input, so it never cancels a later
  turn in the same session.
- **Crash**: the framework re-enters the task as `recovered`. The task restores
  the last snapshot, resumes the session, and sends the prompt again. Work since
  the last snapshot can repeat, so delivery is at-least-once. A recovered
  lifetime numbers its events from `recovery_count * 1_000_000_000`, so a
  reconnecting client never sees a cursor reused.

## Human in the loop

`on_elicitation_request` emits `elicitation_request`, saves the question, and
waits on a Future. An answer is a `POST /invocations` body with
`elicitation_id`, `action` (`accept`, `decline` or `cancel`) and optional
`content`, the same route locally and on Foundry. If the Future is live it is
resolved. If the question came from an earlier process, the answer is sent to
the live session as a message, or becomes the prompt of a new turn when none is
running, so crash recovery sends it again. After a crash the model may ask a
question again; answer the new one. The
turn watchdog still applies; this is not an unlimited human wait.

## Production considerations

The sample omits the following on purpose. Add what your scenario needs:

- **Idempotent inputs.** Accept a client `input_id` and deduplicate retries; keep
  a durable journal of accepted inputs so none is lost between acceptance and
  delivery. Claim each invocation id atomically (for example with a conditional
  write), including ids used for steer, queue and answer requests; the sample's
  reused-id check is a plain read, so concurrent requests with one id can race.
- **Concurrency between replicas.** Use ETag preconditions (`If-Match`) on state
  and snapshot writes so a stale execution cannot overwrite a newer one, and
  handle lease loss by stopping without writing.
- **Mid-turn checkpoints.** Snapshot after important tool calls (for example todo
  or plan changes) to shorten what a crash repeats; use SQLite's online backup
  for live databases.
- **Background work.** Copilot subagents and detached shell commands can outlive
  the parent idle; wait for the SDK task inventory to drain before ending a turn.
- **Bounded stop paths.** Put timeouts on abort, send and client stop so a CLI
  that never answers cannot block shutdown.
- **Snapshot scope.** Save only the files needed to resume, and watch snapshot
  size.
- **Authorization.** This sample scopes status, stream and cancel to the
  caller's session. Add an authorization model for your users, and treat tool
  permissions (`PermissionHandler.approve_all` here) as a security decision.
- **Steering races.** Requests that arrive while a turn is starting or
  finishing get `409` and must be retried; a production agent can queue them
  durably instead.
