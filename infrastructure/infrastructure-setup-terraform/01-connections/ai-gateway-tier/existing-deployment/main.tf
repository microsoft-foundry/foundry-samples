# ============================================================================
# Publish an EXISTING Foundry model deployment through Azure AI Gateway, and
# give Foundry projects keyless access to it.
#
# Terraform version of
# infrastructure-setup-bicep/01-connections/ai-gateway-existing-deployment, and
# the same steps as the Python SDK sample samples/python/ai-gateway/admin-setup:
#   1. Create the gateway with a system-assigned managed identity.
#   2. Give the gateway identity the Foundry User role on the Foundry account.
#   3. Register the account as a model provider, register the deployment as a
#      model, and publish an alias with a token limit for each caller identity.
#   4. For each project: give the project identity the AI Gateway Models User
#      role on the gateway, and create a connection that signs in with it.
#   5. Optionally, create a runtime API key for an application outside Foundry.
# ============================================================================

locals {
  account_subscription_id = split("/", var.foundry_account_resource_id)[2]
  account_name            = split("/", var.foundry_account_resource_id)[8]
  alias_name              = var.alias_name != "" ? var.alias_name : var.deployment_name

  # Gateway child resource names allow lowercase letters, digits, and hyphens.
  provider_name       = trim(replace(replace(lower(local.account_name), "/[^a-z0-9-]/", "-"), "/-{2,}/", "-"), "-")
  model_resource_name = trim(replace(replace(lower(var.deployment_name), "/[^a-z0-9-]/", "-"), "/-{2,}/", "-"), "-")
  alias_resource_name = trim(replace(replace(lower(local.alias_name), "/[^a-z0-9-]/", "-"), "/-{2,}/", "-"), "-")

  foundry_user_role_id           = "53ca6127-db72-4b80-b1b0-d745d6d5456d"
  ai_gateway_models_user_role_id = "a6b68e3d-a1f0-4c60-8678-237c050cf4ea"

  gateway_id       = "/subscriptions/${var.subscription_id}/resourceGroups/${var.resource_group_name}/providers/Microsoft.ApiManagement/aigateways/${var.gateway_name}"
  workspace_id     = "${azapi_resource.gateway.id}/workspaces/default"
  gateway_hostname = azapi_resource.gateway.output.properties.frontend.defaultHostname
  runtime_base_url = "https://${local.gateway_hostname}/default/models/openai/v1"
  account_endpoint = data.azapi_resource.account.output.properties.endpoint
  model            = data.azapi_resource.deployment.output.properties.model
}

data "azapi_resource" "account" {
  type                   = "Microsoft.CognitiveServices/accounts@2025-06-01"
  resource_id            = var.foundry_account_resource_id
  response_export_values = ["properties.endpoint"]
}

data "azapi_resource" "deployment" {
  type                   = "Microsoft.CognitiveServices/accounts/deployments@2025-06-01"
  resource_id            = "${var.foundry_account_resource_id}/deployments/${var.deployment_name}"
  response_export_values = ["properties.model"]
}

data "azapi_resource" "project" {
  for_each = toset(var.project_resource_ids)

  type                   = "Microsoft.CognitiveServices/accounts/projects@2025-06-01"
  resource_id            = each.value
  response_export_values = ["identity.principalId"]
}

# 1. Gateway.
resource "azapi_resource" "gateway" {
  type                      = "Microsoft.ApiManagement/aigateways@2026-11-01"
  name                      = var.gateway_name
  parent_id                 = "/subscriptions/${var.subscription_id}/resourceGroups/${var.resource_group_name}"
  location                  = var.location
  schema_validation_enabled = false

  identity {
    type = "SystemAssigned"
  }

  body = {
    properties = {}
  }

  response_export_values = ["properties.frontend.defaultHostname"]
}

# 2. Foundry User role for the gateway identity, on the Foundry account.
resource "azapi_resource" "foundry_user_role" {
  count = var.assign_roles ? 1 : 0

  type      = "Microsoft.Authorization/roleAssignments@2022-04-01"
  name      = uuidv5("url", "${local.gateway_id}|${var.foundry_account_resource_id}|${local.foundry_user_role_id}")
  parent_id = data.azapi_resource.account.id

  body = {
    properties = {
      principalId      = azapi_resource.gateway.identity[0].principal_id
      principalType    = "ServicePrincipal"
      roleDefinitionId = "/subscriptions/${local.account_subscription_id}/providers/Microsoft.Authorization/roleDefinitions/${local.foundry_user_role_id}"
    }
  }
}

# 3. Model provider, model, and alias.
resource "azapi_resource" "model_provider" {
  type                      = "Microsoft.ApiManagement/aigateways/workspaces/modelProviders@2026-11-01"
  name                      = local.provider_name
  parent_id                 = local.workspace_id
  schema_validation_enabled = false

  body = {
    properties = {
      modelProviderType = "Foundry"
      displayName       = local.account_name
      foundry = {
        endpoint = {
          url = endswith(local.account_endpoint, "/") ? local.account_endpoint : "${local.account_endpoint}/"
        }
        resourceIds = [data.azapi_resource.account.id]
      }
      # The gateway calls Foundry with its managed identity, so no Foundry key is stored in the gateway.
      authentication = {
        managedIdentity = {
          resource = "https://cognitiveservices.azure.com/"
        }
      }
    }
  }

  depends_on = [azapi_resource.foundry_user_role]
}

resource "azapi_resource" "model" {
  type                      = "Microsoft.ApiManagement/aigateways/workspaces/modelProviders/models@2026-11-01"
  name                      = local.model_resource_name
  parent_id                 = azapi_resource.model_provider.id
  schema_validation_enabled = false

  body = {
    properties = {
      displayName = var.deployment_name
      deployment = {
        resourceId = data.azapi_resource.deployment.id
        # Foundry expects the deployment name in the upstream request's model field.
        modelName    = var.deployment_name
        modelVersion = local.model.version
      }
      supportedEndpoints = ["/openai/v1/chat/completions", "/openai/v1/responses"]
    }
  }
}

resource "azapi_resource" "alias" {
  type                      = "Microsoft.ApiManagement/aigateways/workspaces/aliases@2026-11-01"
  name                      = local.alias_resource_name
  parent_id                 = local.workspace_id
  schema_validation_enabled = false

  body = {
    properties = {
      aliasName     = local.alias_name
      backendModels = [{ resourceId = azapi_resource.model.id }]
      # Each caller identity can use up to this many tokens per minute through the alias.
      policies = [{
        type       = "tokenLimit"
        period     = "minute"
        count      = var.tokens_per_minute
        counterKey = ["identity"]
      }]
    }
  }
}

# 4. Keyless project access: AI Gateway Models User on the gateway, and a connection.
resource "azapi_resource" "models_user_role" {
  for_each = var.assign_roles ? toset(var.project_resource_ids) : toset([])

  type      = "Microsoft.Authorization/roleAssignments@2022-04-01"
  name      = uuidv5("url", "${local.gateway_id}/workspaces/default|${each.value}|${local.ai_gateway_models_user_role_id}")
  parent_id = local.workspace_id

  body = {
    properties = {
      principalId      = data.azapi_resource.project[each.value].output.identity.principalId
      principalType    = "ServicePrincipal"
      roleDefinitionId = "/subscriptions/${var.subscription_id}/providers/Microsoft.Authorization/roleDefinitions/${local.ai_gateway_models_user_role_id}"
    }
  }
}

resource "azapi_resource" "connection" {
  for_each = toset(var.project_resource_ids)

  type                      = "Microsoft.CognitiveServices/accounts/projects/connections@2025-04-01-preview"
  name                      = var.connection_name
  parent_id                 = each.value
  schema_validation_enabled = false

  body = {
    properties = {
      category      = "ApiManagement"
      target        = local.runtime_base_url
      authType      = "ProjectManagedIdentity"
      audience      = "https://azure-api.net/aigateway"
      isSharedToAll = false
      credentials   = {}
      metadata = {
        apimResourceKind = "AiGateway"
        apimResource = jsonencode({
          id             = azapi_resource.gateway.id
          name           = azapi_resource.gateway.name
          gatewayUrl     = "https://${local.gateway_hostname}"
          location       = azapi_resource.gateway.location
          subscriptionId = var.subscription_id
          resourceGroup  = var.resource_group_name
        })
        deploymentInPath    = "false"
        inferenceAPIVersion = ""
        models = jsonencode([{
          name = local.alias_name
          properties = {
            model = { name = local.model.name, version = local.model.version, format = local.model.format }
          }
        }])
      }
    }
  }

  # Changing connections on the same project in parallel can return an etag conflict.
  retry = {
    error_message_regex = ["TransientError", "Etag conflict"]
  }

  lifecycle {
    # The service stores isSharedToAll = false on a project connection, whatever value is sent; don't keep changing it.
    ignore_changes = [body.properties.isSharedToAll]
  }

  depends_on = [azapi_resource.models_user_role, azapi_resource.alias]
}

# 5. Optional runtime API key for an application outside Foundry.
resource "azapi_resource" "api_key" {
  count = var.api_key_name != "" ? 1 : 0

  type                      = "Microsoft.ApiManagement/aigateways/apiKeys@2026-11-01"
  name                      = var.api_key_name
  parent_id                 = azapi_resource.gateway.id
  schema_validation_enabled = false

  body = {
    properties = {
      displayName = var.api_key_name
    }
  }
}
