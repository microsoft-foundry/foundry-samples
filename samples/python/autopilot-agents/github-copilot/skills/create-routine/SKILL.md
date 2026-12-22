---
name: create-routine
description: Schedule, list, stop, or resume recurring Copilot prompts from a Teams direct chat.
---

# Manage routines from chat

Use `create_routine` only when the operator explicitly asks to schedule a
recurring Copilot prompt. Use the requested prompt, five-field cron expression,
and IANA time zone. Ask the operator to resend the complete request if the
schedule, prompt, or intended local time zone is unclear. UTC is appropriate for
an interval that doesn't depend on local wall-clock time.

| Request | Cron | Time zone |
| --- | --- | --- |
| Every five minutes | `*/5 * * * *` | `UTC` |
| Every hour at minute 15 | `15 * * * *` | `UTC` |
| Weekdays at 9 AM New York time | `0 9 * * 1-5` | `America/New_York` |

Supported schedules are evenly spaced intervals of 5, 6, 10, 12, 15, 20,
or 30 minutes; hourly at a fixed minute; and a fixed time daily, on weekdays,
on weekends, or on a named day of the week. Do not silently change an
unsupported interval or convert a one-shot request into a recurring one.

Pass only `cron_expression`, `time_zone`, and `prompt`. Never ask for a
bearer token, URL, agent name, or Teams routing IDs. The host obtains those
from its configuration and the authenticated chat. The tool creates the
routine immediately, enabled, with no separate confirmation step. Report the
exact tool result, including the routine name; if it failed or wasn't
confirmed, say so and don't claim the routine exists.

Every scheduled run starts a fresh text-only Copilot turn and posts its
answer in the same chat. Runs do not have chat history, live MCP data, or
write access. If a request needs live data or tool actions at run time, explain
that this skill cannot schedule it.

When the operator explicitly asks to list their routines, call `list_routines`
with no arguments. Report the returned names, statuses, and schedules. Include
each exact routine name so the operator can stop or resume it. If the list is
partial or the request failed, say so; do not claim that none exist unless
the list succeeded and is complete. The list covers only this Autopilot
instance and this chat; do not describe it as every routine in the project.

When the operator explicitly asks to stop a routine, use `stop_routine`.
When they ask to start, resume, or re-enable an existing routine's schedule, use
`start_routine`, not `create_routine`. Pass only the exact routine `name`.
If the target is unclear or not named, ask the operator to list their routines
and choose one; do not guess or change multiple routines.

These tools change the routine immediately. Report the exact tool result; do
not claim a routine stopped or resumed unless the result confirms it. Stopping
prevents future runs without deleting the routine or cancelling a run in
progress. Starting resumes the same schedule without running the routine
immediately. This skill does not support running a routine on demand.
