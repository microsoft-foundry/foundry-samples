# Calendar Assistant Autopilot

These instructions apply only to Calendar Assistant.

- Keep the native `ActivityAgentServerHost(digital_worker=True)` activity host
  and register handlers on `host.agent_app`.
- Admit only an authenticated agentic personal Teams chat whose sender matches
  the platform-assigned manager resolved through `/me` and `/me/manager`.
- Use managed identity for the model and the native `AGENTIC` Work IQ
  authorization handler. Do not add developer, app-only, interactive-user, or
  Graph credential fallbacks.
- Keep the model contract to the nine typed results in `onboarding.py`:
  connection check, briefing, availability/suggest times, calendar create,
  calendar modify, calendar details, calendar find, calendar pick, and else.
  Application code owns identity, routing, timezone, state, payloads, approval,
  and service-result facts.
- Initialize an unset calendar timezone only from validated trusted Teams
  activity metadata after identity admission. Do not add a chat confirmation,
  manual timezone setter, alias parser, guessed default, or manager-sourced
  fallback. Preserve an already saved timezone.
- Let an admitted bounded manager-calendar read verify read access through that
  requested operation. Do not require a separate probe, mark attendee-only
  schedule checks as manager access, treat partial data as complete, or infer
  write access from a successful read.
- Preserve bounded briefings, normal `getSchedule` availability, and the
  one-time/simple-weekly create flow, including explicit overnight and
  multi-day intervals. Explicit end clocks require a nonnegative local-date
  offset; durations use positive UTC elapsed minutes.
- Treat every briefing and availability message as a complete current request.
  Do not persist or provide prior read parameters for conversational
  refinements. Limit multi-turn meeting state to delivered create or change
  previews, the remembered meeting target, and the most recently delivered
  numbered search list. Keep search, pick, and details read-only. Require a
  code-owned preview and approval before add-attendee, remove-attendee, move,
  or cancel writes.
- Keep read semantics on one exact named-zone, start-inclusive/end-exclusive
  outer window. Explicit dated endpoint clocks are distinct from repeated
  per-day hours. Build allowed segments before effects, validate 31/14 covered
  local-date limits on the exact business window, and use any outward UTC
  `getSchedule` padding only as conservative evidence clipped back to that
  window. Reject skipped or ambiguous local boundaries, bound provider reads
  from the actual padded interval rather than assumed DST shift sizes, never
  bridge excluded nights, and never treat unknown provider buckets as free.
- Require a delivered complete preview and exact **Approve This Meeting**
  activity. Persist `in_progress` before `create_entity`, persist the outcome
  before replying, require `201` plus an event ID, and never retry ambiguity.
- Require meeting state to have `source: natural`. Reject unsupported stored
  shapes before model or Calendar effects. Unresolved `in_progress` or
  `ambiguous` records block new writes.
- Retain strict response limits, redirect/content-encoding rejection, bounded
  status/code classification, structured/text conflict detection, and malformed
  result rejection. Classify Calendar read failures only from explicit MCP
  exceptions, tool-error results, and validated error-envelope fields; never
  scan successful event content for error words. Conflicting or unknown read
  failures preserve prior access state and remain fail closed. Conversation
  state may retain only bounded typed identity, setup, access, replay, outcome,
  and explicitly supplied meeting-proposal fields needed for preview and
  approval.
  Never log or persist raw chat, fetched calendar details, raw model output,
  bodies, headers, tokens, claims, or arbitrary upstream error text.
- Keep literal-email grounding, GUID validation, privacy filtering, replay
  protection, pending expiry, and conversation-scoped state.
- Keep existing-event mutation limited to add or remove one required attendee,
  move, and cancel. Do not add contact lookup, room booking, optional
  attendees, series mutation, complex recurrence, mail, RSVP, Busy/OOF
  controls, or generic Work IQ tools.
- Keep `requirements.txt` fully pinned. Do not change auth scopes, service keys,
  runtime, model selection, permissions, or resource provisioning behavior as
  incidental cleanup.
- Validate with `python -m unittest discover -s tests -v` and local
  compile/package checks.
