# Publish an existing Foundry deployment through Azure AI Gateway (Terraform)

Terraform version of the Bicep sample
[`ai-gateway-tier/existing-deployment`](../../../../infrastructure-setup-bicep/01-connections/ai-gateway-tier/existing-deployment/).
It publishes an **existing** Foundry model deployment through **Azure AI Gateway**
(`Microsoft.ApiManagement/aigateways`, API version `2026-11-01`) and gives Foundry projects
**keyless** access to it. The same inputs create the same resources. For what each resource does,
how to test, and the roles to grant, see the
[Bicep README](../../../../infrastructure-setup-bicep/01-connections/ai-gateway-tier/existing-deployment/README.md).

## What it creates

| Resource | Purpose |
| --- | --- |
| `azapi_resource.gateway` | Gateway with a system-assigned managed identity. |
| `azapi_resource.foundry_user_role` | **Foundry User** role for the gateway identity on the Foundry account. |
| `azapi_resource.model_provider`, `azapi_resource.model`, `azapi_resource.alias` | The account as a model provider, the deployment as a model, and an alias with a tokens-per-minute limit for each caller identity. |
| `azapi_resource.models_user_role`, `azapi_resource.connection` | For each project: **AI Gateway Models User** on the gateway, and a connection that signs in with the project identity. |
| `azapi_resource.api_key` (optional) | Runtime API key for an application outside Foundry. |

## Prerequisites

- Terraform 1.9 or later, and the Azure CLI signed in with `az login`.
- An existing Foundry account with a model deployment, and existing projects that have a
  system-assigned managed identity.
- An existing resource group for the gateway, in a region where Azure AI Gateway is available.
- Roles: **Contributor** on the gateway's resource group, permission to create connections on
  the projects, and, unless `assign_roles` is `false`, **Owner** or **Role Based Access Control
  Administrator** on the Foundry account and the gateway's resource group.

## Deploy

```bash
cp terraform.tfvars.example terraform.tfvars   # then edit the values
terraform init
terraform apply
```

The outputs include `model_reference` (such as `ai-gateway/gpt-4.1-mini`), `runtime_base_url`,
and `api_key_id`.

## Variables

| Variable | Required | Description |
| --- | --- | --- |
| `subscription_id` | Yes | Subscription of the gateway. |
| `resource_group_name` | Yes | Existing resource group for the gateway. |
| `gateway_name` | Yes | Name of the gateway: 3-24 lowercase letters, digits, and hyphens. |
| `location` | Yes | Location of the gateway. |
| `foundry_account_resource_id` | Yes | Resource ID of the existing Foundry account. |
| `deployment_name` | Yes | Name of the existing model deployment. |
| `alias_name` | No | Model name that callers send. Defaults to the deployment name. |
| `tokens_per_minute` | No | Tokens per minute for each caller identity, such as each project. Defaults to `10000`. |
| `project_resource_ids` | No | Resource IDs of the projects to give keyless access. |
| `connection_name` | No | Name of the connection on each project. Defaults to `ai-gateway`. |
| `api_key_name` | No | Name of a runtime API key to create for an application outside Foundry. |
| `assign_roles` | No | `false` to skip the role assignments. Defaults to `true`. |

## Change or remove

Edit the variables and run `terraform apply`. `terraform destroy` deletes the connections, the
role assignments, and the gateway with its providers, models, aliases, and keys.
