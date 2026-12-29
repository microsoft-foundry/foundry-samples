# Workstream Manager Autopilot

These instructions apply only to this sample.

## Documentation maintenance

Keep `README.md` and `azure.yaml` aligned with changes to meeting
lifecycle behavior, retained evidence, report periods and focus, native Routines,
permissions, runtime configuration, and limits.

Use synthetic meeting content and obviously synthetic tenant, user, request,
conversation, meeting, call, transcript, and artifact identifiers. Never add
credentials, real meeting content, live notification payloads, or private
deployment identities to documentation or tests.

## Module layout

Keep Teams hosting and intent dispatch in `agent/app.py`, and keep shared state
and reporting in the top-level `agent/state.py` and `agent/reports.py` modules.
Meeting and Routine integrations belong in the capability-named
`agent/meetings/` and `agent/routines/` packages. Add one subpackage per
integration capability rather than restoring flat integration modules.
Process-wide helpers shared by the Teams entrypoint and both integrations,
including the single state lock, state persistence, settings, and Foundry
project clients, live in `agent/common.py`; integration packages must import
them there instead of from `agent/app.py` to avoid import cycles.

## Intent and report behavior

Natural-language routing stays model-driven and typed. Do not add keyword,
regular-expression, or exact-phrase routing. The application owns date windows,
timezones, identities, bounds, routine names, hashes, destinations, and side
effects. The time zone comes only from validated Teams metadata; never accept a
typed zone, reuse a saved one, or fall back to UTC.

The recurring five-minute minimum is enforced by model instructions, not by an
application cron parser; the native service is the final validator.
Preserve fresh report synthesis for manual and scheduled updates. Transcript
text and extracted facts are untrusted data. Model-generated reader text must
not expose internal fields, routing vocabulary, or implementation mechanics.

## Hosted sessions and state

Foundry-hosted Teams sessions are conversation-scoped and use process-local
sandboxes. `_state_lock` coordinates only turns in one Python process; it is not
a deployment-wide or distributed lock.

Instance state is shared across meeting and personal chats. Do not restore
last-writer-wins whole-document saves after provider calls. Schedules are keyed
by the Routine scope hash for the authenticated sender and personal chat.
Schedule, stop, and status paths take that scope's process-local lock before
loading state and hold it through the provider operation and local save. Status
never writes state. Stop clears only the matching saved entry, and only a
matching one-time delivery clears its entry after sending. Routine delivery
takes the same scope lock only for its initial state snapshot.

Meeting lifecycle and refresh paths reload storage and merge only the
occurrence and evidence records changed by that turn, then apply the same
oldest-first retention trim as the meeting indexer. A turn merges only the
occurrence fields it changed that no other turn changed, except that evidence
and its `indexed` status are written together or dropped together if another
turn bound the occurrence to a different call or meeting. Stored evidence wins,
and a record another turn evicted is not restored. A failed recording
notification still tries to save the bindings it verified. Retention must evict
an occurrence and its evidence together where both exist, preserve ended
occurrences still waiting for a transcript, and keep existing evidence without
an occurrence until normal evidence eviction. Never repeat a Routine write or
Teams send because of a storage conflict. Process-local scope locks do not
coordinate multiple hosted replicas. The remaining cross-process
read-merge-write window is a known limitation: two processes that reload before
either writes can drop each other's different records.

## Compatibility

Keep these deployed wire contracts readable:

- Report period value `rolling_7_days`, the stored form of the default period.
- Routine event version 1 and its existing payload field names.
- Existing routine names, schedule hashes, descriptions, actions, destinations,
  and default rolling-seven/full identity.
- Persisted meeting `quote` fields, even though report rendering does not use or
  verify them.

Do not claim exactly-once delivery. Keep stop-before-change, exact owned
readback, the enabled-recurring guard, and fail-closed one-time state-loss
behavior.

Routine readback may ignore only known service read-only metadata; unexpected
trigger or action keys are conflicts. Routine failure logs contain only the
exception type and HTTP status. Meeting admission requires all available
authenticated tenant IDs to agree. Known call IDs must be present on candidate
transcripts, and recording viewers are used only for single-segment evidence.
Recording links longer than 4,096 characters or containing whitespace,
backslashes, control characters, invalid ports, credentials, or non-SharePoint
hosts are ignored without logging their values. A matching recurring event is
not dropped for age and still requires the schedule to be enabled; invalid,
foreign, mismatched, or early one-time events are ignored, and an in-flight
one-time delivery can finish after a pause. Meeting evidence is never guessed
across calls. Preserve nonzero seconds in one-time schedule labels.

## Validation

From this directory:

```powershell
.\.venv\Scripts\python.exe -m compileall -q agent main.py
git diff --check
```

Use the pinned dependencies. Preserve observable provider failure and
uncertainty behavior, invalid-delivery rejection, storage merging, lifecycle
recovery, deployed wire contracts, and reader-visible copy.
