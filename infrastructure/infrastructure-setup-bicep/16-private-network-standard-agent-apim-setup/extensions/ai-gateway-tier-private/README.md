---
description: The VNet (network-secured) variant of the AI Gateway tier for the Microsoft Foundry golden path. A self-contained, one-shot deployment that stands up the full private-network standard-agent foundation (VNet, private Foundry account + project, Cosmos/Search/Storage with private endpoints and DNS, capability host) AND adds a private hub Foundry account behind a standalone AI Gateway (Microsoft.ApiManagement/aigateways, 2026-11-01) with inbound-public + outbound-VNet-integrated networking, then a ModelGateway connection on the project. An agent consumes the model as <connectionName>/<modelName> via the Responses API.
page_type: sample
products:
- azure
- azure-resource-manager
- azure-api-management
- azure-ai-foundry
urlFragment: ai-gateway-tier-private
languages:
- bicep
- json
---

# Network-secured AI Gateway tier (preview) — self-contained (Path B)

The **VNet (Path B)** variant of [`01-connections/ai-gateway-tier`](../../../01-connections/ai-gateway-tier/).
It is **self-contained and one-shot**: a single deployment stands up the full
[template 16](../../) private-network **standard-agent foundation** *and* the **AI Gateway tier**
(`Microsoft.ApiManagement/aigateways@2026-11-01`) in front of a **private** Foundry model — no separate "deploy template 16 first"
step. Like the sibling [`byom-cross-region`](../byom-cross-region/) extension, it references the
shared [`../../modules-network-secured/*`](../../modules-network-secured/) modules and inlines the
orchestration.

Unlike `byom-cross-region` (which uses a StandardV2 APIM and a manual `/inference` policy chain), this
variant uses the purpose-built AI Gateway tier with a native Foundry managed-identity provider and a
token-limit policy.

## Network posture — inbound-public + outbound-private

The gateway is **inbound-public, outbound-private** (the same posture as `byom-cross-region`):

- **Outbound** VNet integration (`backend.subnet.id` pointing to a subnet delegated to
  `Microsoft.App/environments`) lets the gateway reach the **private hub account** (`publicNetworkAccess:
  Disabled`) over the VNet.
- **Inbound** is public in this sample: it does not configure gateway inbound private endpoints or
  disable gateway public access. The project's **data proxy in the agent subnet** sends model calls
  to the service-returned `frontend.defaultHostname` with the runtime key. The agent subnet therefore needs **outbound HTTPS
  access to the gateway's public hostname**; the gateway then reaches the hub privately over the VNet.

> [!IMPORTANT]
> This sample uses the standalone GA resource API
> (`Microsoft.ApiManagement/aigateways`, `2026-11-01`) with **preview outbound VNet integration**.
> It selects **East US 2** or **Sweden Central**; check current gateway and model availability before
> deployment. The whole sample deploys in **one** region
> (the `region` parameter, default `swedencentral`) because outbound integration requires the VNet in
> the **same region** as the gateway. Older Bicep type catalogs can emit **BCP081** warnings for
> the GA gateway and child types; compilation alone does not verify live networking.

## What it deploys

A single deployment, in one resource group and region:

| Layer | Resource | Purpose |
|-------|----------|---------|
| Foundation | VNet (agent + private-endpoint subnets) | Network-secured perimeter for the agent and private endpoints |
| Foundation | Private Foundry account + project (`publicNetworkAccess: Disabled`) | The agent's account and project |
| Foundation | Cosmos DB, AI Search, Storage + private endpoints + private DNS | Agent dependencies, reachable only over the VNet |
| Foundation | Project capability host | The agent runtime |
| Gateway | `apim-outbound` subnet (delegated `Microsoft.App/environments`, NSG) | Outbound integration target for the gateway |
| Gateway | Private hub Foundry account (`publicNetworkAccess: Disabled`) + model + private endpoint | The model backend, reachable only over the VNet (reuses the foundation's DNS zones) |
| Gateway | Standalone AI Gateway (`Microsoft.ApiManagement/aigateways@2026-11-01`) + Foundry MI provider + gateway model (token-limit policy) + callable alias + runtime key + Foundry User role | The gateway, importing the private hub over managed identity |
| Gateway | ModelGateway `ApiKey` connection on the project | Surfaces the model as `<connectionName>/<modelName>` for the agent |

## Prerequisites

1. **A resource group** in **East US 2** or **Sweden Central**. For migration from the deprecated APIM
   `AIGateway` SKU, use a **fresh resource group and VNet**; see the cutover guidance below.
2. **Azure CLI** logged in (`az login`) with **AI Gateway enabled** in that region.
3. Quota for the model (default `gpt-5.4`, `GlobalStandard`) in the region — the consumer account and
   the private hub each deploy one model (capacity `1` by default).
4. Resource-deployment **and role-assignment permissions** on the target resource group, for example
   **Contributor + Role Based Access Control Administrator**, or **Owner**. Contributor (or a custom
   equivalent) must cover the foundation resources, `Microsoft.ApiManagement/aigateways/*`, deployment
   operations, and `Microsoft.ApiManagement/aigateways/apiKeys/listSecrets/action` used to populate the
   connection. The deployer also needs `Microsoft.Authorization/roleAssignments/write` for the
   foundation's data-store grants and the gateway identity's **Foundry User** grant on the hub.
   **API Management Service Contributor alone is insufficient**: it covers
   `Microsoft.ApiManagement/service/*`, not the standalone gateway. Creating a resource group additionally
   requires resource-group creation permission at subscription scope, or an administrator-created group.
5. `pip install "azure-ai-projects>=2.0.0" azure-identity` for the agent step.
6. The **SDK caller** needs **Foundry User** on the **private project** (a project-scoped
   assignment, or inherited from a parent scope) to create and invoke a prompt agent.
   An administrator must grant this separately after deployment; the template's hub-scoped
   Foundry User assignment is for the **gateway managed identity**, not the SDK caller.
7. Run the Responses API smoke test and SDK client from a **host that can resolve the project's
   private DNS and reach its private endpoint**, such as a host in the VNet or a connected network
   with the appropriate DNS forwarding. Running the ARM deployment command outside the VNet does
   not provide this data-plane connectivity.

## Deploy

> [!IMPORTANT]
> **Migrating from the deprecated APIM `AIGateway` SKU requires a side-by-side cutover**, not an in-place
> rerun. Incremental deployments do not remove the old APIM gateway, which remains attached to
> `apim-outbound`. Changing that occupied subnet's delegation from `Microsoft.Web/serverFarms` to
> `Microsoft.App/environments` can be rejected before the standalone gateway is created.
> Deploy into a **fresh resource group and VNet** (leave `existingVnetResourceId` empty), verify the new
> project and gateway model path, switch clients to the new project endpoint, and only then retire the
> old deployment through your normal reviewed cleanup process. Do not reuse the preview deployment's
> resource group or VNet for this command.
> Run the Responses API smoke test from a privately connected host using an identity with
> Foundry User on the new project **before switching clients**.

Optionally edit [`main.bicepparam`](./main.bicepparam) (for example, `region`, `modelName`, or the
`apimOutboundSubnetPrefix`), then:

```powershell
az group create --name <rg> --location swedencentral
az deployment group create --resource-group <rg> --template-file main.bicep --parameters main.bicepparam
```

The runtime key is read via `listSecrets` in the same deployment, so there is no manual key step.
The connection uses the service-returned frontend hostname and waits for the callable model alias.
`backend.subnet` is configured by this template. This template creates the standalone gateway;
it does not convert an existing APIM service.
The hub Foundry User assignment name includes the gateway's managed-identity principal ID, so recreating
the gateway creates a new grant rather than trying to change an existing grant's principal. Old grants
are not removed by incremental deployment; retire stale grants through your reviewed cleanup process.

For optional VNet reuse, `existingVnetResourceId` can identify a VNet in another resource group in the
**same subscription and region**. The outbound subnet module targets that VNet's resource group and
returns the actual subnet ID to `backend.subnet`. For a new deployment into a reused VNet, supply
**unused, distinct subnet names and free, non-overlapping prefixes** for `agentSubnetName`,
`peSubnetName`, and `apimOutboundSubnetName` and their corresponding prefix parameters. The foundation
writes the agent and private-endpoint subnets by name; it does not preserve existing NAT gateway,
route table, or network security group associations on those subnets. Do not target existing
workload subnets: overwriting their settings can break connectivity, including outbound HTTPS
from the agent subnet to the public gateway frontend.

The deployer needs `Microsoft.Resources/deployments/*` permissions in the **VNet's resource group**
for the scoped modules, plus `Microsoft.Network/virtualNetworks/read`,
`Microsoft.Network/virtualNetworks/join/action`, `Microsoft.Network/virtualNetworks/subnets/read`,
`Microsoft.Network/virtualNetworks/subnets/write`, and
`Microsoft.Network/virtualNetworks/subnets/join/action` for the foundation's VNet lookup,
private DNS links, subnet updates, and private endpoints/gateway integration.
These are additional to permissions on the deployment resource group; subnet-write/join alone
is insufficient. This does not make an occupied preview gateway subnet reusable for migration.

For a new VNet, all three sample-owned subnets are included in the same VNet update, so redeploying
the stack does not omit the gateway's attached outbound subnet. The scoped outbound child-subnet
module runs only for reused VNets. Verify same-stack redeployment with the gateway still attached
as part of live validation; compilation does not prove that redeployment succeeds.

## Create an agent

Identical to [golden-path step 6](../../../golden-path/README.md#step-6--create-an-agent-both-paths):
a **prompt agent** bound to `<connectionName>/<modelName>` (default `ai-gateway/gpt-5.4`), invoked
through the **Responses API**. Point the SDK at the deployment's `projectEndpoint` output (the private
project this sample creates). The deployment establishes private connectivity for the agent runtime,
not for your local SDK host; satisfy the caller permissions and private-network prerequisites above.

## Generated templates

`main.json` and `azuredeploy.json` are generated with Bicep **0.39.26**. Five foundation
role-assignment `scope` expressions use relative resource paths instead of `resourceId(...)`.
Each embedded deployment uses resource-group scope with inner
expression evaluation, so those paths resolve to the same storage, Cosmos DB and Search resources
in that module's target subscription and resource group. The foundation assignments are unchanged
by this revision. Compilation and static scope checks do not replace live deployment verification.

## Parameters

| Parameter | Default | Description |
|-----------|---------|-------------|
| `region` | `swedencentral` | Single region for every resource. This sample selects `eastus2` / `swedencentral`; verify current gateway and model availability. |
| `aiServices` | `aiservices` | Base name for the Foundry account (a unique suffix is appended). |
| `firstProjectName` | `project` | Base name for the project. |
| `modelName` / `modelFormat` / `modelVersion` | `gpt-5.4` / `OpenAI` / `2026-03-05` | Model deployed on the consumer account and the private hub; the gateway imports the hub deployment. |
| `modelSkuName` / `modelCapacity` | `GlobalStandard` / `1` | Deployment SKU and capacity. |
| `vnetName` / `agentSubnetName` / `peSubnetName` | `agent-vnet-test` / `agent-subnet` / `pe-subnet` | VNet and subnet names (created new). |
| `existingVnetResourceId`, `aiSearchResourceId`, `azureStorageAccountResourceId`, `azureCosmosDBAccountResourceId` | `''` | Optional — reuse existing resources instead of creating them. |
| `apimOutboundSubnetName` / `apimOutboundSubnetPrefix` | `apim-outbound` / `192.168.2.0/27` | New delegated outbound subnet (must be a free `/27` in the VNet). |
| `hubAccountName` | `aigwhub` | Base name for the private hub account (a unique suffix is appended). |
| `gatewayName` | auto | 3–24 lowercase letters, digits or hyphens, starting and ending with a letter or digit. Auto-generated if empty; runtime hostname is returned by the service. |
| `tokensPerMinute` | `100` | Token-limit policy budget per caller identity. Low by default so the token-limit policy is easy to test (HTTP 429 throttling). |
| `connectionName` | `ai-gateway` | Callers reference `<connectionName>/<modelName>`. |
| `authHeaderName` | `api-key` | Header the connection uses to send the gateway key. |
| `isSharedToAll` | `true` | Surface the connection in the portal "Admin-connected models" picker. |

## References

- [Foundry golden path](../../../golden-path/README.md) — this is the Path B (VNet) AI Gateway tier variant.
- [Public (non-VNet) AI Gateway tier](../../../01-connections/ai-gateway-tier/) — the Path A counterpart.
- [Configure private networking for AI Gateway tier (preview)](https://learn.microsoft.com/azure/api-management/ai-gateway-configure-private-networking).
- [Bring your own model to Foundry Agent Service](https://learn.microsoft.com/azure/foundry/agents/how-to/ai-gateway) — prompt agent + Responses API.
- [Role-based access control for Microsoft Foundry](https://learn.microsoft.com/azure/foundry/concepts/rbac-foundry).
