# Govern Microsoft Foundry agents, models, tools and egress with Azure Policy (Terraform, preview)

> [!IMPORTANT]
> **Preview.** This sample and most of the policies it assigns are in preview. Policy names, parameters, supported values (such as tool types), evaluation and enforcement can change at any time. Test in a non-production scope, start in Audit, and recheck this sample and the linked Learn articles before each rollout.

Terraform version of [`06-foundry-governance`](../../infrastructure-setup-bicep/06-foundry-governance/). It assigns Microsoft Foundry **built-in Azure Policy definitions** — evaluated by Foundry whenever an agent, toolbox, model deployment or RAI policy is created or updated — at **subscription**, **resource group** or **Foundry resource** scope, either one by one or bundled into one custom initiative.

See the Bicep README for the full [controls table](../../infrastructure-setup-bicep/06-foundry-governance/README.md#controls) (including what each control evaluates), [examples and the tool type catalog](../../infrastructure-setup-bicep/06-foundry-governance/README.md#examples), [runtime project tool controls](../../infrastructure-setup-bicep/06-foundry-governance/README.md#runtime-tool-access-project-tool-controls) and [things to know](../../infrastructure-setup-bicep/06-foundry-governance/README.md#things-to-know). The variables mirror the Bicep parameters in snake_case.

## Quick start

Prerequisites: Terraform 1.10+, Azure CLI signed in, and **Owner** or **Resource Policy Contributor** on the target scope (subscription, resource group or Foundry resource). With `initiative.enabled = true` you also need `Microsoft.Authorization/policySetDefinitions/write` on the **subscription** (for example Resource Policy Contributor there): the custom initiative is always defined at subscription scope, even when it's assigned to a resource group or Foundry resource.

```bash
cd code
cp audit-baseline.tfvars my.tfvars   # replace subscription_id and the example values
terraform init
terraform plan -var-file=my.tfvars
terraform apply -var-file=my.tfvars
```

- Set `foundry_resource_ids` to assign at specific Foundry resources (recommended for tool policies: each assignment can evaluate only a limited number of agents and toolboxes), or `resource_group_name = "<resource-group>"` for one resource group. Unset, the assignments cover the whole subscription.
- Known issue (preview): `allowed_agent_kinds` with the `Deny` effect currently rejects every new prompt agent, so `enforce.tfvars` leaves it out; see [Things to know](../../infrastructure-setup-bicep/06-foundry-governance/README.md#things-to-know).
- Use GA tool type names only (for example `web_search`, `browser_automation`). Preview names with a GA counterpart (`web_search_preview`, `browser_automation_preview`) are canonicalized to the GA name, so don't add `_preview` values to `approved_tool_types` or `denied_tool_types`.
- Wait up to 30 minutes for assignments to take effect (30–60 minutes for hosted-agent egress), after every change including Audit → Deny. Compliance reporting can take up to 12 hours.
- Verify a compliant and a non-compliant save of a toolbox or prompt agent, an RAI policy and a **new** hosted-agent version. Then switch to Deny by changing only the `effect` values in `my.tfvars` (`enforce.tfvars` shows which ones) and apply again, so the scope and allow-lists stay the ones you piloted. If `my.tfvars` has `allowed_agent_kinds`, remove it before you set `agents.effect` to `Deny`, as `enforce.tfvars` does (effects are per area; see the known issue above). Don't apply `enforce.tfvars` itself: it has its own example lists and, unless you edit it, subscription scope, so it could replace a pilot with subscription-wide Deny. `enforce = false` (DoNotEnforce) switches off blocking for every assignment; it isn't the same as the `Audit` effect.

## Variables

| Variable | Default | Description |
|---|---|---|
| `subscription_id` | — | Subscription to assign in. |
| `resource_group_name` | `null` | Resource group to scope to. `null` = whole subscription. Ignored when `foundry_resource_ids` is set. |
| `foundry_resource_ids` | `[]` | Full Foundry resource IDs (`Microsoft.CognitiveServices/accounts`) to assign every control at. Recommended for tool policies. |
| `assignment_prefix` | `fg` | Assignment names are `<prefix>-<control>`. |
| `display_name_prefix` | `Foundry governance` | Label appended to every display name (`Tools: only approved tools and MCP servers (<label>)`); names lead with the area so they stay readable when truncated. |
| `enforce` | `true` | `false` = DoNotEnforce (report only). |
| `not_scopes` | `[]` | Resource IDs inside the scope to exclude (resource group, Foundry resource or project). Each must be below a target scope; with `foundry_resource_ids`, each Foundry resource gets only the exclusions beneath it. |
| `agents` | `{}` | `effect`, `allowed_agent_kinds`, `denied_agent_kinds`, `allowed_container_images`, `denied_container_images` |
| `models` | `{}` | `effect`, `allowed_publishers`, `allowed_asset_ids`, `deny_preview_models`, `only_allow_direct_from_azure` |
| `tools` | `{}` | `effect`, `approved_tool_types`, `approved_mcp_endpoints`, `approved_mcp_connectors`, `denied_tool_types`, `denied_mcp_endpoints`, `denied_mcp_connectors` (MCP patterns: at most one `*`) |
| `safety` | `{}` | `enabled` (`false`), `effect` (`Audit`), `filter_name` (`Jailbreak`), `entity_kinds` (`["prompt", "hosted"]`) |
| `egress` | `{}` | `effect`, `enabled` (default: `true` when `permitted_destinations` is set), `permitted_destinations` and `denied_destinations` (up to 100 each), `allowed_action_types` (all four), `rai_policy_controls` (`true`) |
| `initiative` | `{}` | `enabled` (`false`), `name` (base name, default `<prefix>-foundry-governance`; each target scope gets `<name>-<hash of that scope and prefix>`; assignment `<prefix>-initiative`), `display_name` (`Initiative: Foundry agents, models, tools and egress (<label>)`), `assign_individually` (`false`) |

Every `effect` defaults to `Audit`. **An empty list means the policy isn't assigned** — never an allow-list with an empty list, which with Deny blocks everything. Egress is the exception: `enabled = true` with no `permitted_destinations` requires hosted agents to have no traffic-permitting egress rules — for egress an empty list never means unrestricted.

### Scope, egress and initiative example

```hcl
foundry_resource_ids = [
  "/subscriptions/<subscription-id>/resourceGroups/<resource-group>/providers/Microsoft.CognitiveServices/accounts/<foundry-resource>",
]

egress = {
  effect                 = "Deny"
  permitted_destinations = ["api.contoso.com/public/*", "*.in.applicationinsights.azure.com"]
  denied_destinations    = ["api.contoso.com/admin/*"]
}

initiative = {
  enabled      = true
  name         = "contoso-foundry-governance"
  display_name = "Contoso Foundry governance"
}
```

With `initiative.enabled = true`, every control except the agent-kind policies goes into an `azurerm_policy_set_definition` (member parameter values inlined), assigned once per target scope; agent-kind policies stay direct assignments so the Foundry create-agent experience can detect them. `assign_individually = true` also keeps every control as its own assignment. Each target scope (each Foundry resource, or the resource group or subscription) gets its **own** initiative definition, named `<name>-<hash of that scope and prefix>` (`<name>` defaults to `<prefix>-foundry-governance`). The definition stores the effects and lists, so two rollouts never share one, and adding or removing a Foundry resource adds or removes only that resource's definition and assignment, without recreating the others or opening an enforcement gap. The definitions live at subscription scope. The initiative's assignment is always `<prefix>-initiative`, so it can't collide with a direct assignment. Outputs `direct_controls`, `initiative_controls` and `initiative_ids` (keyed by target scope) show the split.

## Notes

- Assignments use `azurerm_subscription_policy_assignment`, `azurerm_resource_group_policy_assignment` or `azurerm_resource_policy_assignment` (one per Foundry resource and control). These resources don't expose a definition version; Azure fills in the major-version selector (`1.*.*-preview` for preview built-ins, `1.*.*` for GA), and `terraform plan` stays clean on re-runs.
- Parameters are passed as JSON, so the assignment matches what the Azure portal and Foundry create.
- Initiative members pin the same major-version selectors through `policy_definition_reference.version`. The initiative is defined in `subscription_id`, so with `initiative.enabled` use Foundry resources in that subscription.
- This module manages Azure Policy only. Project runtime tool controls (`toolControls`) are a separate setting; the [Govern tools](https://learn.microsoft.com/azure/foundry/control-plane/govern-tools?pivots=terraform#update-project-tool-controls-with-terraform) article has an `azapi_update_resource` example.
- Removing a control from your `tfvars` deletes its assignment on the next `apply`; switching `initiative.enabled` replaces the individual assignments with the initiative (or back) in the same `apply`, which leaves a gap while the new assignments take effect. Moving an **enforced** rollout to the initiative: switch in two steps so there's no unenforced gap. First enable the initiative with `initiative.assign_individually = true`, so the direct assignments stay while the initiative takes effect (up to 30 minutes, 30–60 for egress). After a Deny test passes under the initiative, set `initiative.assign_individually` back to `false` and redeploy. Use the same pattern in reverse: to go back to direct assignments, first set `assign_individually = true`, wait and run a Deny test, then set `enabled = false`. Changing `initiative.name` replaces the initiative definitions, which destroys and recreates every `<prefix>-initiative` assignment, so do that with `assign_individually = true` as well. Changing `assignment_prefix` renames, and therefore destroys and recreates, **every** assignment; to avoid a gap, deploy the new prefix as a separate rollout (its own state) next to the old one, run a Deny test, then destroy the old rollout.
- Effects are per area, not per policy: `models.effect` drives both model policies, `tools.effect` both tool policies, `agents.effect` the four agent and image policies, `egress.effect` all four egress policies. Setting an area's `effect` to `Disabled` turns them all off. To turn off a single control, remove the list or flag that enables it and apply; Terraform deletes just that assignment.
- Foundry resource IDs are normalized (case-insensitive, duplicates removed) before they're used as keys, so changing their casing doesn't recreate the assignments.

`Tags: Azure Policy, Governance, Microsoft.CognitiveServices`
