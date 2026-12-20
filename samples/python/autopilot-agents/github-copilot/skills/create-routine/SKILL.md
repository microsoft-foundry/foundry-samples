---
name: create-routine
description: Propose a recurring Foundry routine from a Teams direct message that asks Copilot to run a text prompt on a schedule.
---

# Create a routine from chat

Use `propose_routine` only when the operator explicitly asks to schedule a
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
from its configuration and the authenticated chat. The tool only proposes
the routine. The host previews the stored schedule and exact prompt, and
creates it only after the operator replies with the confirmation code.
Do not claim the proposal was created or will run until the host confirms it.

Every scheduled run starts a fresh text-only Copilot turn and posts its
answer in the same chat. Runs do not have chat history, live MCP data, or
write access. If a request needs live data or tool actions at run time, explain
that this skill cannot schedule it.
