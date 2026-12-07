# Project access and token limits through API Management (Terraform)

Terraform version of the Bicep sample
[`apim-project-token-limits`](../../../infrastructure-setup-bicep/01-connections/apim-project-token-limits/).
It gives an **existing** Foundry project its own access to models behind **Azure API Management
(APIM)**, with token limits for each model deployment. The same inputs create the same product,
product policy, subscription, and connection. For how the limits work, see the
[Bicep README](../../../infrastructure-setup-bicep/01-connections/apim-project-token-limits/README.md#how-the-limits-work).

## What it creates

| Resource | Purpose |
| --- | --- |
| `azurerm_api_management_product` and `azurerm_api_management_product_api` | A product for the project, associated with the API. |
| `azurerm_api_management_product_policy` | The project's token limits for each deployment. |
| `azapi_resource.subscription` | Subscription to the product. Its key is read at apply time and isn't stored in state. |
| `azapi_resource.connection` | `ApiManagement` connection on the project. The key is a write-only value. |
| `azurerm_api_management_api_policy` (optional) | Enforces the limits that each product sets. Only when `add_token_limit_api_policy` is `true`. |

## Prerequisites

- Terraform 1.11 or later, and the Azure CLI signed in with `az login`.
- An APIM API that routes to your Foundry resource and requires a subscription key in the
  `api-key` header, such as the API that Foundry created when you linked APIM in the Foundry
  portal (named after the account).
- Model deployments on the Foundry resource behind the API, and an existing Foundry project.
- Roles: **API Management Service Contributor** on the APIM service, and permission to create
  connections on the project, such as **Contributor** on the Foundry resource.

## Deploy

```bash
cp terraform.tfvars.example terraform.tfvars   # then edit the values
terraform init
terraform apply
```

The `model_references` output lists the model values for agents, such as
`apim-gateway/gpt-4.1-mini`.

## Variables

| Variable | Required | Description |
| --- | --- | --- |
| `subscription_id` | Yes | Subscription of the Foundry project. |
| `project_resource_id` | Yes | Resource ID of the existing project. |
| `apim_resource_id` | Yes | Resource ID of the APIM service. It can be in another subscription. |
| `models` | Yes | Deployments the project can use: `deployment`, and optional `tokens_per_minute`, `token_quota`, and `token_quota_period` (default `Monthly`). |
| `api_name` | No | Name of the API that routes to the Foundry resource. Defaults to the account name. |
| `product_name` | No | Name of the product and subscription. Defaults to `<account>-<project>`. |
| `connection_name` | No | Name of the connection. Defaults to `apim-gateway`. |
| `connection_path_suffix` | No | Path the connection adds after the API path. Defaults to `/openai`. Use `""` when the API service URL already ends in `/openai`. |
| `inference_api_version` | No | `api-version` that agents send. Defaults to `2025-03-01-preview`. |
| `add_token_limit_api_policy` | No | `true` to add the API policy that enforces the limits. Defaults to `false`. |
| `api_backend_id` | No | Backend ID that the added API policy routes to. |
| `credential_version` | No | Change after you regenerate the subscription key to recreate the connection with the new key. |

## Change the limits

Edit `models` and run `terraform apply`. Only the product policy changes.

## Remove a project's access

```bash
terraform destroy
```

This deletes the connection, the subscription, and the product with its policy. The API stays,
because other projects use it.

The API policy is shared by every project that uses the API. If you set
`add_token_limit_api_policy`, set it in only one configuration per API, because
`terraform destroy` also removes the API policy.
