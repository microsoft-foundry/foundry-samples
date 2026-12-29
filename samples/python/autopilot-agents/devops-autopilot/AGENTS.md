# DevOps Autopilot

## Supported scope

Keep the current single-item Azure Boards features: backlog/detail/title,
history/comments, email assignment lookup, create/edit/assign/comment, board
column moves including verified Done-card return, delete/restore and saved
board connect/switch/disconnect. Preserve named `dev.azure.com` and legacy
`visualstudio.com` team-board links. Keep read type checks and the model's
answer purposes.

## Safety and behavior

- Use only the authenticated hired agent user's platform-provided access.
  Preserve tenant/instance/user checks; no PAT, CLI, human or app fallback.
- Keep the fixed Azure DevOps address, allow-listed operations and actual
  argument validation. Do not send model-selected endpoints, credentials or
  extra fields.
- Preserve current-message literal, exact item-ID and complete email checks.
  Values inside titles/comments must not become targets or additional actions.
- Retain conditional board changes/readback, final membership/selected-item
  checks, original update revision and lifecycle/Recycle Bin checks.
- Never retry a mutation automatically or turn an unknown result into a
  guaranteed failure. Preserve duplicate-delivery protection and in-flight
  ownership. A new complete request may follow an older unknown result.
- Changes use the signed-in agent user's Azure DevOps permissions, with no
  feature-enable flag or version setting. Preserve connections limited to reads
  for connection and outcome checks; do not weaken runtime guards.
- Keep response copy plain, first-person and outcome-first. Escape user data;
  never show provider prose, internal mechanics, numeric status codes or secrets.
  Do not scrub model answers with a destructive output rewriter.

## Development and dependencies

Compile changed modules with `python -m compileall -q agent main.py` and run
`python -m pip check`.
Do not install or upgrade packages unnecessarily. Keep direct dependencies and
`requirements.txt` compatible; native transitive packages can still be required
even without a direct import.

## Deployment boundaries

`azd provision` uses the shared create-or-reuse hook and Bicep resources.
Keep provisioning separate from code deployment; do not add permission grants,
publication or session-reset side effects to either step.
Keep both publication requests explicit: Azure DevOps REST `vso.work_write`
and MCP `wit.read`, `work.read`, `wit.write`. Permission
changes require a publication-version bump and separate administrator consent;
verify both resources' grants and inheritance rather than assuming coverage.
Direct per-instance consent must also cover both resources for the agent user.
Verify the uploaded package, active version and active chat version separately;
do not confuse a healthy deployment with a successful user operation.
