# Public bring-your-own-model through Azure API Management (Terraform)

Terraform version of the Bicep sample
[`public-byom-apim`](../../../infrastructure-setup-bicep/01-connections/public-byom-apim/).
Given an existing Foundry project and an existing backend Foundry account with model
deployments, it creates a public (non-VNet) **Azure API Management (APIM)** AI gateway in front
of the backend, and a **keyless** connection on the project. Agents use the backend
deployments as `<connection_name>/<deployment>`.

Reference: [Bring your own model to Foundry Agent Service](https://learn.microsoft.com/azure/foundry/agents/how-to/ai-gateway).

## What it creates

| Resource | Purpose |
| --- | --- |
| `azurerm_api_management.apim` | Public StandardV2 APIM service with a system-assigned managed identity. |
| `azurerm_role_assignment.apim_backend` | **Cognitive Services User** for the APIM identity on the backend account, so APIM can call the models. Skipped when `assign_backend_role` is `false`. |
| `azurerm_api_management_api.inference` and its operation | The `/inference` API: `POST /deployments/{deploymentName}/chat/completions`. No subscription key. |
| `azurerm_api_management_api_policy.inference` | Accepts only tokens from the project's managed identity (`validate-azure-ad-token`), then calls the backend with the APIM identity (`authentication-managed-identity`). Adds `x-aigw-backend` and `x-aigw-region` trace headers. |
| `azapi_resource.connection` | `ApiManagement` connection on the project that signs in with the project's managed identity. No key is stored. |

## Prerequisites

- Terraform 1.9 or later, and the Azure CLI signed in with `az login`.
- An existing Foundry project with a system-assigned managed identity.
- An existing backend Foundry account with your model deployments. It can be in another
  resource group.
- An existing resource group for APIM.
- The **application (client) ID** of the project's managed identity:

  ```bash
  principal_id=$(az resource show --ids <project-resource-id> --api-version 2025-04-01-preview \
    --query identity.principalId -o tsv)
  az ad sp show --id "$principal_id" --query appId -o tsv
  ```

- Roles: **Contributor** on the APIM resource group, permission to create connections on the
  project, and, unless `assign_backend_role` is `false`, **Owner** or **User Access
  Administrator** on the backend account.

## Deploy

```bash
cp terraform.tfvars.example terraform.tfvars   # then edit the values
terraform init
terraform apply
```

Creating the APIM service can take several minutes.

## Variables

| Variable | Required | Description |
| --- | --- | --- |
| `subscription_id` | Yes | Subscription for APIM. |
| `resource_group_name` | Yes | Existing resource group for APIM. |
| `project_resource_id` | Yes | Resource ID of the existing project that gets the connection. |
| `project_mi_client_id` | Yes | Application (client) ID of the project's managed identity. |
| `backend_account_resource_id` | Yes | Resource ID of the backend Foundry account that hosts the models. |
| `publisher_email` | Yes | Publisher email, required to create APIM. |
| `publisher_name` | Yes | Publisher organization name, required to create APIM. |
| `location` | No | Region for APIM. Defaults to the resource group location. |
| `backend_region` | No | Region of the backend account, for the trace header. Defaults to the backend account's location. |
| `assign_backend_role` | No | `false` to skip the role assignment. Defaults to `true`. |
| `apim_name` | No | Globally unique APIM name. Generated when empty. |
| `connection_name` | No | Name of the connection. Defaults to `ai-gateway`. |
| `inference_api_version` | No | `api-version` that agents send. Defaults to `2024-10-21`. |
| `backend_model_deployments` | No | Deployments to make available: `name`, `format`, and `version`. Defaults to `gpt-4o`. |

Differences from the Bicep version: the backend account is set by resource ID, so it doesn't
have to be in the deployment's resource group, and the outputs also include
`apim_principal_id` and `model_references`.

## Create an agent

Use a value from the `model_references` output as the model of a prompt agent, for example with
the Bicep sample's
[`create-agent.py`](../../../infrastructure-setup-bicep/01-connections/public-byom-apim/samples/create-agent.py):

```bash
python create-agent.py \
  --endpoint https://<account>.services.ai.azure.com/api/projects/<project> \
  --model    ai-gateway/gpt-4o \
  --prompt   "Say hello in five words."
```

A call to the gateway without the project's token returns `401`.

## If `assign_backend_role` is `false`

Someone who can assign roles on the backend account must give the APIM identity access before
inference works:

```bash
az role assignment create \
  --assignee-object-id <apim_principal_id> \
  --assignee-principal-type ServicePrincipal \
  --role "Cognitive Services User" \
  --scope <backend_account_resource_id>
```

## Remove

```bash
terraform destroy
```

This deletes the connection, the role assignment, and the APIM service. By default, the
`azurerm` provider also purges the soft-deleted APIM service, so you can reuse its name right
away.
