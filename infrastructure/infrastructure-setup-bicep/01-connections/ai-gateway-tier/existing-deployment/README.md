# Publish an existing Foundry deployment through Azure AI Gateway

This sample publishes an **existing** Foundry model deployment through **Azure AI Gateway**
(`Microsoft.ApiManagement/aigateways`, API version `2026-11-01`) and gives Foundry projects
**keyless** access to it. Agents in each project use the model as
`<connectionName>/<alias>`, and the gateway applies a token limit to each project.

Compared with the parent [`ai-gateway-tier`](../) sample, which also creates a Foundry account,
project, and model deployment and connects projects with an API key, this sample works with the
resources you already have and connects projects without keys.

A Terraform version is in
[`infrastructure-setup-terraform/01-connections/ai-gateway-tier/existing-deployment`](../../../../infrastructure-setup-terraform/01-connections/ai-gateway-tier/existing-deployment/).
For background, see
[Configure Azure AI Gateway in your Foundry resources](https://learn.microsoft.com/azure/foundry/configuration/enable-ai-api-management-gateway-portal#hub-and-spoke-pattern-with-azure-ai-gateway).

## What it creates

| Step | Resources | Notes |
| --- | --- | --- |
| 1 | Gateway with a system-assigned managed identity | |
| 2 | **Foundry User** role for the gateway identity on the Foundry account | The gateway calls Foundry without a key. |
| 3 | Model provider (the Foundry account), model (the deployment), and alias | Callers send the alias as the model name. The alias has a tokens-per-minute limit for each caller identity, so each project has its own limit. |
| 4 | For each project: **AI Gateway Models User** role for the project identity on the gateway, and an `ApiManagement` connection that signs in with the project identity | No gateway key is stored in Foundry. |
| 5 | Runtime API key (optional) | For an application outside Foundry. |

## Prerequisites

1. Azure CLI, signed in.
2. An existing Foundry account with a model deployment, and existing projects that have a
   system-assigned managed identity.
3. A region where Azure AI Gateway is available, for the gateway.
4. Roles:
   - **Contributor** on the gateway's resource group.
   - Permission to create connections on the projects, such as **Contributor** on the Foundry
     resource.
   - To let the template assign roles, **Owner** or **Role Based Access Control Administrator**
     on the Foundry account and the gateway's resource group. Otherwise, set `assignRoles` to
     `false` and [grant the roles yourself](#grant-the-roles-yourself).

## Parameters

| Parameter | Required | Description |
| --- | --- | --- |
| `gatewayName` | Yes | Name of the gateway: 3-24 lowercase letters, digits, and hyphens. |
| `foundryAccountResourceId` | Yes | Resource ID of the existing Foundry account. It can be in another resource group or subscription. |
| `deploymentName` | Yes | Name of the existing model deployment. |
| `location` | No | Location of the gateway. Defaults to the resource group location. |
| `aliasName` | No | Model name that callers send. Defaults to the deployment name. |
| `tokensPerMinute` | No | Tokens per minute for each caller identity, such as each project. Defaults to `10000`. |
| `projectResourceIds` | No | Resource IDs of the projects to give keyless access. |
| `connectionName` | No | Name of the connection on each project. Defaults to `ai-gateway`. |
| `apiKeyName` | No | Name of a runtime API key to create for an application outside Foundry. |
| `assignRoles` | No | `false` to skip the role assignments. Defaults to `true`. |

## Deploy

1. Edit [`samples/parameters.json`](./samples/parameters.json).
2. Deploy into the gateway's resource group:

   ```bash
   az deployment group create \
     --resource-group <gateway-rg> \
     --template-file ai-gateway-existing-deployment.bicep \
     --parameters @samples/parameters.json
   ```

The outputs include `modelReference` (such as `ai-gateway/gpt-4.1-mini`), `runtimeBaseUrl`, and
`apiKeyId`.

## Test

New role assignments can take a few minutes to apply.

From an agent in a project, use `modelReference` as the model, for example with
[`public-byom-apim/samples/create-agent.py`](../../public-byom-apim/samples/create-agent.py):

```bash
python ../../public-byom-apim/samples/create-agent.py \
  --endpoint https://<account>.services.ai.azure.com/api/projects/<project> \
  --model    ai-gateway/gpt-4.1-mini \
  --prompt   "Say hello in five words."
```

From an application outside Foundry, read the runtime API key and send it as a bearer token:

```bash
key=$(az rest --method post --url "https://management.azure.com<apiKeyId>/listSecrets?api-version=2026-11-01" \
  --query primaryKey -o tsv)

curl "<runtimeBaseUrl>/chat/completions" \
  -H "Authorization: Bearer $key" -H "Content-Type: application/json" \
  -d '{"model": "gpt-4.1-mini", "messages": [{"role": "user", "content": "Say hello in five words."}]}'
```

Keep the key in a secret store, such as Azure Key Vault.

## Grant the roles yourself

If `assignRoles` is `false`, grant these roles:

| Principal | Role | Scope |
| --- | --- | --- |
| Gateway identity (`gatewayPrincipalId` output) | Foundry User (`53ca6127-db72-4b80-b1b0-d745d6d5456d`) | The Foundry account |
| Each project's managed identity | AI Gateway Models User (`a6b68e3d-a1f0-4c60-8678-237c050cf4ea`) | `<gatewayId>/workspaces/default` |

Get a project's principal ID with
`az resource show --ids <projectResourceId> --api-version 2025-06-01 --query identity.principalId -o tsv`.

```bash
az role assignment create --assignee-object-id <gatewayPrincipalId> --assignee-principal-type ServicePrincipal \
  --role 53ca6127-db72-4b80-b1b0-d745d6d5456d --scope <foundryAccountResourceId>

az role assignment create --assignee-object-id <projectPrincipalId> --assignee-principal-type ServicePrincipal \
  --role a6b68e3d-a1f0-4c60-8678-237c050cf4ea --scope <gatewayId>/workspaces/default
```

## Change the token limit

Change `tokensPerMinute` and deploy again. To give another project access, add it to
`projectResourceIds` and deploy again.

## Remove

Delete each project's connection and role assignment, the gateway identity's role on the Foundry
account, and then the gateway. Deleting the gateway also deletes its providers, models, aliases,
and keys.

```bash
az resource delete --api-version 2025-04-01-preview --ids <projectResourceId>/connections/<connectionName>

az role assignment delete --assignee <projectPrincipalId> --scope <gatewayId>/workspaces/default \
  --role a6b68e3d-a1f0-4c60-8678-237c050cf4ea

az role assignment delete --assignee <gatewayPrincipalId> --scope <foundryAccountResourceId> \
  --role 53ca6127-db72-4b80-b1b0-d745d6d5456d

az resource delete --api-version 2026-11-01 --ids <gatewayId>
```

## Troubleshooting

| Symptom | What to check |
| --- | --- |
| `AuthorizationFailed` for `Microsoft.Authorization/roleAssignments/write` | You can't assign roles. Set `assignRoles` to `false` and ask an administrator to [grant the roles](#grant-the-roles-yourself). |
| `401` or `403` right after deployment | Role assignments can take a few minutes to apply. Try again. |
| `429 Too Many Requests` | The caller went over `tokensPerMinute`. Each project identity and each API key has its own counter. |
| `Connection '<name>' not found` | A new connection can take a minute or two before agents can use it. |
