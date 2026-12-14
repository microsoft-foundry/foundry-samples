# Project access and token limits through API Management

This sample gives an **existing** Foundry project its own access to models behind
**Azure API Management (APIM)**, with token limits for each model deployment. Agents in the
project use the models as connected models (`<connectionName>/<deployment>`), and APIM
enforces the project's limits.

Use it to add a project to an APIM AI gateway or to change a project's token limits. Foundry
no longer creates APIM gateway links or edits token limits; you make these changes in APIM,
for example with this template. See
[what's changing for existing API Management customers](https://learn.microsoft.com/azure/foundry/configuration/enable-ai-api-management-gateway-portal#existing-api-management-customers-what-is-changing-in-foundry)
and [Enforce token limits for models](https://learn.microsoft.com/azure/foundry/control-plane/how-to-enforce-limits-models).

A Terraform version is in
[`infrastructure-setup-terraform/01-connections/apim-project-token-limits`](../../../infrastructure-setup-terraform/01-connections/apim-project-token-limits/).

## What it creates

| Resource | Where | Purpose |
| --- | --- | --- |
| Product `productName` | APIM | One per project, associated with the API. |
| Product policy | APIM | Sets the project's token limits for each deployment. |
| Subscription `productName` | APIM | Its key identifies the project's requests. |
| Connection `connectionName` | Foundry project | `ApiManagement` connection that uses the subscription key. Its target is `<gateway URL>/<API path>/openai`. |
| API policy (optional) | APIM | Enforces the limits that each product sets. Only when `addTokenLimitApiPolicy` is `true`. |

## How the limits work

The **API policy** runs `llm-token-limit` for each request. Its counter key is
`product/<product>/deployment/<deployment>`, so each project (product) and deployment has its
own counter.

The **product policy** sets the values for one project:

```xml
<set-variable name="tokenlimit-gpt-4.1-mini" value="10000" />             <!-- tokens per minute -->
<set-variable name="tokenquota-gpt-4.1-mini" value="1000000|Monthly" />   <!-- quota|window -->
```

- A request over the rate gets `429 Too Many Requests`. A request over the quota gets
  `403 Forbidden`. Quota windows are `Hourly`, `Daily`, `Weekly`, `Monthly`, or `Yearly`, in UTC.
- A deployment without a limit isn't limited for this project.
- The policy doesn't estimate prompt tokens, so one request can go over a limit before the
  counter updates. The next request is blocked.

This is the same convention that Foundry used for gateways linked in the Foundry portal, so the
API that Foundry created already has the API policy. For any other API, set
`addTokenLimitApiPolicy` to `true` to add
[`policies/token-limits-api-policy.xml`](./policies/token-limits-api-policy.xml). This
**replaces** the API's current policy, so set `apiBackendId` to keep routing to your backend.

## Prerequisites

1. Azure CLI 2.67 or later, signed in.
2. An APIM API that routes to your Foundry resource and requires a subscription key in the
   `api-key` header, such as the API that Foundry created (named after the account). To use the
   `api-key` header on another API, run
   `az apim api update --resource-group <apim-rg> --service-name <apim> --api-id <api> --subscription-key-header-name api-key`.
3. Model deployments on the Foundry resource behind the API.
4. An existing Foundry project.
5. Roles: **API Management Service Contributor** on the APIM service, and permission to create
   connections on the project, such as **Contributor** on the Foundry resource.

## Parameters

| Parameter | Required | Description |
| --- | --- | --- |
| `aiFoundryAccountName` | Yes | Name of the existing Foundry account. |
| `projectName` | Yes | Name of the existing project. |
| `apimResourceId` | Yes | Resource ID of the APIM service. It can be in another resource group or subscription. |
| `models` | Yes | Deployments the project can use: `deployment`, and optional `tokensPerMinute`, `tokenQuota`, and `tokenQuotaPeriod` (default `Monthly`). |
| `apiName` | No | Name of the API that routes to the Foundry resource. Defaults to the account name. |
| `productName` | No | Name of the product and subscription. Defaults to `<account>-<project>`. |
| `connectionName` | No | Name of the connection. Defaults to `apim-gateway`. |
| `connectionPathSuffix` | No | Path the connection adds after the API path. Defaults to `/openai`, for an API that forwards to the Foundry resource root. Use `''` when the API service URL already ends in `/openai`. |
| `inferenceApiVersion` | No | `api-version` that agents send. Defaults to `2025-03-01-preview`. |
| `addTokenLimitApiPolicy` | No | `true` to add the API policy that enforces the limits. Defaults to `false`. |
| `apiBackendId` | No | Backend ID that the added API policy routes to. Leave empty when the API sets its own service URL. |

## Deploy

1. Edit [`samples/parameters.json`](./samples/parameters.json).
2. Deploy into the resource group of the Foundry account:

   ```bash
   az deployment group create \
     --resource-group <foundry-rg> \
     --template-file apim-project-token-limits.bicep \
     --parameters @samples/parameters.json
   ```

The `modelReferences` output lists the model values for agents, such as
`apim-gateway/gpt-4.1-mini`.

## Test

Create an agent that uses one of the `modelReferences`, for example with
[`public-byom-apim/samples/create-agent.py`](../public-byom-apim/samples/create-agent.py):

```bash
python ../public-byom-apim/samples/create-agent.py \
  --endpoint https://<account>.services.ai.azure.com/api/projects/<project> \
  --model    apim-gateway/gpt-4.1-mini \
  --prompt   "Say hello in five words."
```

To see a limit, call the gateway with the project's subscription key until it returns `429`
(rate) or `403` (quota):

```bash
key=$(az rest --method post \
  --url "https://management.azure.com<apimResourceId>/subscriptions/<productName>/listSecrets?api-version=2024-05-01" \
  --query primaryKey -o tsv)

curl -s -o /dev/null -w "%{http_code}\n" \
  "https://<apim>.azure-api.net/<api-path>/openai/deployments/<deployment>/chat/completions?api-version=2025-03-01-preview" \
  -H "api-key: $key" -H "Content-Type: application/json" \
  -d '{"messages":[{"role":"user","content":"Count from 1 to 40."}]}'
```

## Change the limits

Edit `models` and deploy again. Only the product policy changes; the subscription key and the
connection stay the same. To give another project access, deploy again with that project's
`projectName`.

## Remove a project's access

Delete the connection, then the product and its subscription:

```bash
az resource delete --api-version 2025-04-01-preview --ids \
  "/subscriptions/<sub>/resourceGroups/<foundry-rg>/providers/Microsoft.CognitiveServices/accounts/<account>/projects/<project>/connections/<connectionName>"

az apim product delete --resource-group <apim-rg> --service-name <apim> \
  --product-id <productName> --delete-subscriptions true --yes
```

The API and its policy stay, because other projects use them.

## Troubleshooting

| Symptom | What to check |
| --- | --- |
| `401` from the gateway | The API must accept the subscription key in the `api-key` header. |
| `404` or `DeploymentNotFound` | `connectionPathSuffix`: use `/openai` when the API forwards to the Foundry resource root. Check the deployment name. |
| Limits have no effect | The API policy must enforce the product variables. For an API that Foundry didn't create, set `addTokenLimitApiPolicy`. Agents must use the connection's model (`<connectionName>/<deployment>`), not a direct deployment. |
| Unrelated traffic shares a limit | Each product and deployment has its own counter. Give each project its own product. |
