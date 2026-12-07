# ============================================================================
# Give an EXISTING Foundry project its own access to models behind Azure API
# Management (APIM), with token limits for each model deployment.
#
# Terraform version of
# infrastructure-setup-bicep/01-connections/apim-project-token-limits. On an
# existing APIM API that routes to your Foundry resource, it creates a product
# for the project, a product policy with the project's token limits, a
# subscription to the product, and an ApiManagement connection on the project
# that uses the subscription key. The key is read at apply time and sent as a
# write-only value, so it's never stored in state or plan files.
# ============================================================================

locals {
  account_name         = split("/", var.project_resource_id)[8]
  project_name         = split("/", var.project_resource_id)[10]
  apim_subscription_id = split("/", var.apim_resource_id)[2]
  apim_resource_group  = split("/", var.apim_resource_id)[4]
  apim_service_name    = split("/", var.apim_resource_id)[8]
  api_name             = var.api_name != "" ? var.api_name : lower(local.account_name)
  product_name         = var.product_name != "" ? var.product_name : lower("${local.account_name}-${local.project_name}")

  # The API policy reads these variables for the deployment in each request:
  #   tokenlimit-<deployment> = tokens per minute
  #   tokenquota-<deployment> = <tokens>|<period>
  limit_variables = flatten([for m in var.models : concat(
    m.tokens_per_minute == null ? [] : ["<set-variable name=\"tokenlimit-${m.deployment}\" value=\"${m.tokens_per_minute}\" />"],
    m.token_quota == null ? [] : ["<set-variable name=\"tokenquota-${m.deployment}\" value=\"${m.token_quota}|${m.token_quota_period}\" />"],
  )])

  product_policy = join("\n", concat(
    ["<policies>", "  <inbound>", "    <base />"],
    [for line in local.limit_variables : "    ${line}"],
    ["  </inbound>", "  <backend>", "    <base />", "  </backend>", "  <outbound>", "    <base />", "  </outbound>", "  <on-error>", "    <base />", "  </on-error>", "</policies>"],
  ))

  api_policy = replace(
    file("${path.module}/policies/token-limits-api-policy.xml"),
    "<!-- set-backend-service -->",
    var.api_backend_id == "" ? "" : "<set-backend-service backend-id=\"${var.api_backend_id}\" />",
  )
}

data "azapi_resource" "apim" {
  type                   = "Microsoft.ApiManagement/service@2024-05-01"
  resource_id            = var.apim_resource_id
  response_export_values = ["properties.gatewayUrl"]
}

data "azapi_resource" "api" {
  type                   = "Microsoft.ApiManagement/service/apis@2024-05-01"
  resource_id            = "${var.apim_resource_id}/apis/${local.api_name}"
  response_export_values = ["properties.path"]
}

# 1. Product for the project, associated with the API.
resource "azurerm_api_management_product" "project" {
  product_id            = local.product_name
  api_management_name   = local.apim_service_name
  resource_group_name   = local.apim_resource_group
  display_name          = local.product_name
  description           = "Access for Foundry project ${local.project_name} in ${local.account_name}."
  subscription_required = true
  approval_required     = false
  published             = true
}

resource "azurerm_api_management_product_api" "project" {
  api_name            = local.api_name
  product_id          = azurerm_api_management_product.project.product_id
  api_management_name = local.apim_service_name
  resource_group_name = local.apim_resource_group
}

# 2. Product policy with the project's token limits.
resource "azurerm_api_management_product_policy" "limits" {
  product_id          = azurerm_api_management_product.project.product_id
  api_management_name = local.apim_service_name
  resource_group_name = local.apim_resource_group
  xml_content         = local.product_policy
}

# Optional: the API policy that enforces the limits that each product sets.
resource "azurerm_api_management_api_policy" "token_limits" {
  count = var.add_token_limit_api_policy ? 1 : 0

  api_name            = local.api_name
  api_management_name = local.apim_service_name
  resource_group_name = local.apim_resource_group
  xml_content         = local.api_policy
}

# 3. Subscription to the product. azapi keeps its keys out of state.
resource "azapi_resource" "subscription" {
  type      = "Microsoft.ApiManagement/service/subscriptions@2024-05-01"
  name      = local.product_name
  parent_id = var.apim_resource_id

  body = {
    properties = {
      displayName  = local.product_name
      scope        = azurerm_api_management_product.project.id
      state        = "active"
      allowTracing = false
    }
  }
}

ephemeral "azapi_resource_action" "subscription_keys" {
  type                   = "Microsoft.ApiManagement/service/subscriptions@2024-05-01"
  resource_id            = azapi_resource.subscription.id
  action                 = "listSecrets"
  method                 = "POST"
  response_export_values = ["primaryKey"]
}

# 4. ApiManagement connection on the project, with the subscription key.
resource "azapi_resource" "connection" {
  type                      = "Microsoft.CognitiveServices/accounts/projects/connections@2025-04-01-preview"
  name                      = var.connection_name
  parent_id                 = var.project_resource_id
  schema_validation_enabled = false

  body = {
    properties = {
      category      = "ApiManagement"
      target        = "${data.azapi_resource.apim.output.properties.gatewayUrl}/${data.azapi_resource.api.output.properties.path}${var.connection_path_suffix}"
      authType      = "ApiKey"
      isSharedToAll = false
      metadata = {
        deploymentInPath    = "true"
        inferenceAPIVersion = var.inference_api_version
        models = jsonencode([for m in var.models : {
          name       = m.deployment
          properties = { model = { name = m.deployment, format = "OpenAI" } }
        }])
      }
    }
  }

  # Write-only: sent on every create and update, and never stored in state or plan files.
  sensitive_body = {
    properties = {
      credentials = {
        key = ephemeral.azapi_resource_action.subscription_keys.output.primaryKey
      }
    }
  }

  replace_triggers_external_values = [var.credential_version]

  # Changing connections on the same project in parallel can return an etag conflict.
  retry = {
    error_message_regex = ["TransientError", "Etag conflict"]
  }

  lifecycle {
    # The service stores isSharedToAll = false on a project connection, whatever value is sent; don't keep changing it.
    ignore_changes = [body.properties.isSharedToAll]
  }

  # Create the connection once the project's access and limits are in place.
  depends_on = [
    azurerm_api_management_product_api.project,
    azurerm_api_management_product_policy.limits,
    azurerm_api_management_api_policy.token_limits,
  ]
}
