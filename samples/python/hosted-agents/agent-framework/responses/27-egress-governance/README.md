# Govern hosted-agent network egress with Azure Policy (Python)

Assign a published built-in initiative, then see the difference between rejecting a
network guardrail save and rejecting a hosted-agent version. This is the Python
Agent Framework sample. The host returns a fixed response without calling a model
or an external service. Governance is enforced by Foundry and Azure Policy, not by
the host's code.

## How it works

| Boundary | What is checked | Deny result |
| --- | --- | --- |
| Control plane | Network egress settings when a Responsible AI (RAI) policy resource is saved | `403 RequestDisallowedByPolicy` |
| Data plane | The guardrail referenced by a new hosted-agent version, including missing egress settings or attachment | `403 agent_policy_denied` |
| Runtime | Outbound requests made by a running hosted agent | Separate from this sample; see the [runtime sample](../18-egress-control/) |

The admin helper assigns one of the two published built-in initiatives at account
scope. Enter permitted destinations, denied destinations, and allowed rule actions
once in [`parameters.json`](parameters.json), before running `init`. The state file
freezes those values for the run, including later Audit-to-Deny changes. The helper
does not create custom definitions, copy built-in rule bodies, or require custom
data-plane definition allowlisting.

| Initiative | Built-in initiative ID | Included definitions |
| --- | --- | --- |
| Baseline | `007862ee-7a5d-4c00-911b-8a29e9b1adc6` | Control-plane baseline and endpoints (`RaiPolicyEgressBaseline`); data-plane hosted-agent restrictions (`HostedAgentEgressRestrictions`) |
| Comprehensive | `c780c8f1-50d5-4e92-a11e-29a658cb248c` | Baseline members plus control-plane rewrite destinations (`RaiPolicyEgressRewriteRestrictions`) and header/credential safety (`RaiPolicyEgressHeaderCredentialSafety`) |

Comprehensive adds earlier rewrite and header validation at guardrail save time.
**Both initiatives include the same combined data-plane policy**, including its
rewrite and credential checks. Each initiative starts its included definitions in
`Audit`; the helper switches to `Deny` or `Disabled` using assignment `policyEffect`
overrides scoped to each member's `policyDefinitionReferenceId`. Assignments
reference `/providers/Microsoft.Authorization/policySetDefinitions/<ID>`.

## Prerequisites

- Python 3.13 for the host, Python 3.10+ for the standard-library-only admin helper,
  and Azure CLI signed in with `az login`.
- `azd` 1.27.1+ with the Foundry extension (`azd ext install microsoft.foundry`),
  or VS Code with Foundry Toolkit.
- A **dedicated disposable public-Azure Foundry account and project**.
  For the regions where the governance preview is available, see
  [Govern hosted-agent egress with Azure Policy](https://learn.microsoft.com/azure/foundry/agents/how-to/govern-hosted-agent-egress-azure-policy).
  Catalog publication does not establish service-feature availability.
- Administrator permission to assign Azure Policy at the account, such as Resource
  Policy Contributor. Developer permission to manage RAI policies and hosted agents.
  Contributor alone does not grant assignment-write access. The Azure Policy
  assignments need no managed identity or remediation role. Image-pull permissions
  are a separate deployment prerequisite. No Key Vault or actual credential is
  needed for these fixtures.
- A digest-pinned image built from this sample, accessible to the project. Build
  with your normal hosted-agent deployment flow or the Dockerfile below.

> Account-scoped assignments affect **every applicable resource and project on that
> account**, not just the names created here. Do not run this on a shared account.
> Inherited assignments still apply and are not disabled by this sample. Keep the
> state file until cleanup finishes. An interrupted or unexpectedly successful
> negative test can leave resources that still need cleanup.

## Prepare the probe host

Run from this directory in a repository checkout. No model deployment is needed.

```bash
azd auth login
azd provision
```

Select or create the dedicated project. Do this before assigning Deny: provisioning
or deploying an unguarded agent afterward may itself be rejected.

Build and push `src/egress-governance/Dockerfile` to a registry the project can
pull from, using your existing hosted-agent image-build workflow. For an existing
Azure Container Registry:

```bash
az acr build --registry "<registry-name>" \
  --image egress-governance:v1 src/egress-governance
az acr repository show --name "<registry-name>" \
  --image egress-governance:v1 --query digest --output tsv
```

Use the returned digest in `AGENT_IMAGE` below. The helper registers new versions
directly so that accepted and rejected requests are visible without starting a
session. It never invokes the agent or tests token retrieval.

An ACR build does **not** grant the Foundry project access to pull the image.
For a registry you configured manually, grant the project's managed identity
the image-pull role appropriate to the registry's permission mode: AcrPull for
RBAC-only registries, or Container Registry Repository Reader for ABAC-enabled
registries. Creating these grants requires separate role-assignment permission.
See [hosted-agent deployment permissions](https://learn.microsoft.com/azure/foundry/agents/how-to/deploy-hosted-agent#required-permissions).
The agent's per-agent identity is not the project identity used for image pulls.
Without that access, version registration can succeed but provisioning fails
with `ImageError`; that is not a governance denial or a working hosted agent.

For an optional local host check, use uv 0.11.7:

```bash
cd src/egress-governance
uv venv --python 3.13
uv pip sync --python .venv/bin/python requirements.txt
.venv/bin/python main.py
```

Alternatively, run `azd ai agent run` from the sample root. In another terminal,
run `azd ai agent invoke --local "Check the governance probe."`. In VS Code, use
Foundry Toolkit to run the sample and Agent Inspector to send the same message.
Expected text: `Governance sample ready.` A local response proves only the host
works, not that any Azure Policy assignment is being evaluated.

On Windows, use `.venv\Scripts\python.exe` instead of `.venv/bin/python`.

The fully resolved `requirements.txt` is generated with
`uv pip compile --universal --python-version 3.13 --no-header --no-annotate requirements.in -o requirements.txt`.
This sample uses the repository's requirements-file fallback so corporate feed
URLs are not embedded in a public `uv.lock`. Configure approved package sources
locally; the sample and container remain usable with public PyPI.

## 1. Administrator: select the target and assign Audit

The commands use Bash. In PowerShell, set the same variables with
`$env:NAME = "value"` and reference them with `$env:NAME`.

```bash
export ACCOUNT_ID="/subscriptions/<subscription>/resourceGroups/<rg>/providers/Microsoft.CognitiveServices/accounts/<account>"
export PROJECT_ENDPOINT="https://<account>.services.ai.azure.com/api/projects/<project>"
export AGENT_IMAGE="<registry>.azurecr.io/egress-governance@sha256:<digest>"

python governance.py init --account-id "$ACCOUNT_ID" --project-endpoint "$PROJECT_ENDPOINT"
python governance.py assign --confirm-account "$ACCOUNT_ID" --initiative baseline --effect Audit
```

`init` reads both published initiatives and checks account/project access.
`assign` writes a single uniquely named account-scoped initiative assignment. The
helper stores its ownership and the shared parameters in `.egress-governance.json`.

The example permits `httpbin.org/get` and `httpbin.org/headers`, excludes
`unapproved.example.com`, and permits all four rule actions. A rule action named
Deny is not the Azure Policy Deny effect.

## 2. Developer: create the fixtures under Audit

```bash
python governance.py guardrail --fixture good --expect allowed
python governance.py guardrail --fixture no-egress --expect allowed
python governance.py guardrail --fixture bad-source --expect allowed
python governance.py agent --fixture none --image "$AGENT_IMAGE" --python-runtime --expect allowed
python governance.py agent --fixture bad-source --image "$AGENT_IMAGE" --python-runtime --expect allowed
```

Audit does not block these writes. After assignment propagation, use
**Azure portal > Policy > Compliance** to inspect the assignments and available
resource/component details. The bad source and unguarded hosted version should be
noncompliant. Reporting is asynchronous: a successful write, empty result set, or
zero-resource summary is not proof of successful Audit evaluation.

## 3. Administrator: switch to Deny, then test both boundaries

```bash
python governance.py assign --confirm-account "$ACCOUNT_ID" --initiative baseline --effect Deny
```

Allow **30-60 minutes** for data-plane assignment changes to propagate. Control-plane
assignment changes also take time. Neither waiting nor an assignment GET proves
enforcement; the expected attributed denial is the check. The helper fails rather
than silently retrying an unexpectedly allowed negative case. Inspect the result
and propagation before rerunning. Use `cleanup` if abandoning the run.

```bash
# Saving an approved guardrail succeeds; an unapproved source update is denied.
python governance.py guardrail --fixture good --expect allowed
python governance.py guardrail --fixture bad-source --expect denied --member baseline

# No egress settings still passes the CP checks. DP closes that gap.
python governance.py guardrail --fixture no-egress --expect allowed
python governance.py agent --fixture none --image "$AGENT_IMAGE" --python-runtime --expect denied
python governance.py agent --fixture no-egress --image "$AGENT_IMAGE" --python-runtime --expect denied
python governance.py agent --fixture bad-source --image "$AGENT_IMAGE" --python-runtime --expect denied
python governance.py agent --fixture good --image "$AGENT_IMAGE" --python-runtime --expect allowed
```

Expected denials must identify this run's assignment and the intended built-in.
A generic 403, authentication error, invalid image, or sandbox provisioning error
is not a successful policy test. Every agent command uses a new name, preventing
an identical-version response from masquerading as a fresh admission decision.
The guardrail helper also checks that a denied update preserves the stored resource.

## 4. Optional: add rewrite and header save-time checks

First, while still using Baseline:

```bash
# CP baseline accepts these source endpoints, but DP rejects their unsafe settings.
python governance.py guardrail --fixture bad-rewrite --expect allowed
python governance.py guardrail --fixture bad-headers --expect allowed
python governance.py agent --fixture bad-rewrite --image "$AGENT_IMAGE" --python-runtime --expect denied
python governance.py agent --fixture bad-headers --image "$AGENT_IMAGE" --python-runtime --expect denied

python governance.py assign --confirm-account "$ACCOUNT_ID" --initiative comprehensive --effect Deny
```

Switching initiatives removes the previous Baseline assignment before creating the
Comprehensive assignment so the account has no overlapping assignments. After the
new assignment propagates:

```bash
python governance.py guardrail --fixture bad-rewrite --expect denied --member rewrite
python governance.py guardrail --fixture bad-headers --expect denied --member headers
```

The first fixture rewrites an approved source to an unapproved destination.
The second uses an approved destination but explicitly selects HTTP for a Rewrite
that injects a managed-identity header. Its reference contains a target resource;
no token is acquired and no real credential is supplied. These examples isolate
the two additional CP checks instead of relying on an unrelated source violation.

## Cleanup

```bash
python governance.py cleanup
```

Cleanup removes this run's assignments first, then its agent and guardrail
resources, verifying absence. It does not delete built-ins, account, project,
registry, or other agents. An asynchronous deletion is polled for up to five minutes
per resource; it is marked complete only after GET returns 404.
Keep the state file and rerun cleanup if any deletion
fails. No sessions are started here; if you started one manually, stop it before
deleting the agent. Separately remove infrastructure you created for this sample
through its original deployment environment, after checking ownership.

## Troubleshooting and limits

- Azure Policy `effect` (Audit/Deny/Disabled), assignment `enforcementMode`
  (Default/DoNotEnforce), and guardrail runtime mode (Enforced/Audit) are independent.
  This helper keeps assignment enforcement enabled. Assignment Audit does not
  change the guardrail's runtime mode.
- Empty permitted destinations means no traffic-permitting scopes, not unrestricted
  traffic. Each destination list supports at most 100 entries. Use host, host/path,
  or host/path/* without scheme, port, query, or fragment. `*.contoso.com` includes
  the apex and subdomains.
- CP path checks ignore case; DP permitted paths are case-sensitive. Denied overlap
  checks ignore case. A broad permitting scope overlapping a denied subtree fails
  even if a separate runtime Deny rule covers that subtree.
- Assignments do not create or attach guardrails, change runtime rules, or revoke
  existing sessions. Compliant runtime mode is Enforced with default Deny.
- The cloud `test-spec.yml` covers only the model-free host response. The opt-in
  admin/developer walkthrough above is separate evidence; the shared host runner
  does not assign policies or certify these denial scenarios.

## Next steps

- [Runtime egress controls](../18-egress-control/)
- [Govern hosted-agent egress with Azure Policy](https://learn.microsoft.com/azure/foundry/agents/how-to/govern-hosted-agent-egress-azure-policy)
- [C# counterpart](../../../../../csharp/hosted-agents/agent-framework/egress-governance/)
