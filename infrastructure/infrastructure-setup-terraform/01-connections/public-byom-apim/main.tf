# ============================================================================
# Public (non-VNet) bring-your-own-model through Azure API Management.
#
# Terraform version of
# infrastructure-setup-bicep/01-connections/public-byom-apim. Given an existing
# Foundry project and an existing backend Foundry account with model
# deployments, it creates:
#   - A public StandardV2 API Management service with a system-assigned
#     managed identity.
#   - The Cognitive Services User role for that identity on the backend account.
#   - The /inference API, with a policy that accepts only the project's
#     managed identity and calls the backend with API Management's identity.
#   - A keyless connection on the project. Agents use the backend deployments
#     as <connection_name>/<deployment>.
# ============================================================================

locals {
  location             = var.location != "" ? var.location : data.azurerm_resource_group.apim.location
  apim_name            = var.apim_name != "" ? var.apim_name : "apim-${substr(sha1(data.azurerm_resource_group.apim.id), 0, 4)}-aigw"
  backend_account_name = split("/", var.backend_account_resource_id)[8]
  backend_region       = var.backend_region != "" ? var.backend_region : data.azapi_resource.backend_account.location
  backend_base_url     = "https://${data.azapi_resource.backend_account.output.properties.customSubDomainName}.openai.azure.com/openai"

  # The project requests tokens for this audience, and API Management requests tokens for the backend with it.
  token_audience = "https://cognitiveservices.azure.com/"
  api_path       = "inference"
}

data "azurerm_client_config" "current" {}

data "azurerm_resource_group" "apim" {
  name = var.resource_group_name
}

data "azapi_resource" "backend_account" {
  type                   = "Microsoft.CognitiveServices/accounts@2025-04-01-preview"
  resource_id            = var.backend_account_resource_id
  response_export_values = ["properties.customSubDomainName"]
}

# Public StandardV2 API Management service.
resource "azurerm_api_management" "apim" {
  name                          = local.apim_name
  location                      = local.location
  resource_group_name           = var.resource_group_name
  publisher_name                = var.publisher_name
  publisher_email               = var.publisher_email
  sku_name                      = "StandardV2_1"
  public_network_access_enabled = true

  identity {
    type = "SystemAssigned"
  }
}

# Let API Management's identity call the backend account.
resource "azurerm_role_assignment" "apim_backend" {
  count = var.assign_backend_role ? 1 : 0

  scope                = var.backend_account_resource_id
  role_definition_name = "Cognitive Services User"
  principal_id         = azurerm_api_management.apim.identity[0].principal_id
  principal_type       = "ServicePrincipal"
}

# /inference API. No subscription key: the policy authenticates callers by their token.
resource "azurerm_api_management_api" "inference" {
  name                  = local.api_path
  resource_group_name   = var.resource_group_name
  api_management_name   = azurerm_api_management.apim.name
  revision              = "1"
  display_name          = "Foundry inference (AI Gateway)"
  path                  = local.api_path
  protocols             = ["https"]
  subscription_required = false
  service_url           = local.backend_base_url
}

resource "azurerm_api_management_api_operation" "chat_completions" {
  operation_id        = "chat-completions"
  api_name            = azurerm_api_management_api.inference.name
  api_management_name = azurerm_api_management.apim.name
  resource_group_name = var.resource_group_name
  display_name        = "Chat Completions"
  method              = "POST"
  url_template        = "/deployments/{deploymentName}/chat/completions"

  template_parameter {
    name        = "deploymentName"
    type        = "string"
    required    = true
    description = "Model deployment name on the backend Foundry account"
  }

  request {
    query_parameter {
      name     = "api-version"
      type     = "string"
      required = false
    }
  }
}

resource "azurerm_api_management_api_policy" "inference" {
  api_name            = azurerm_api_management_api.inference.name
  api_management_name = azurerm_api_management.apim.name
  resource_group_name = var.resource_group_name

  xml_content = templatefile("${path.module}/policies/inference-api-policy.xml.tftpl", {
    tenant_id            = data.azurerm_client_config.current.tenant_id
    project_mi_client_id = var.project_mi_client_id
    token_audience       = local.token_audience
    backend_base_url     = local.backend_base_url
    apim_name            = azurerm_api_management.apim.name
    backend_account_name = local.backend_account_name
    project_region       = local.location
    backend_region       = local.backend_region
  })

  depends_on = [azurerm_role_assignment.apim_backend]
}

# Keyless connection on the project: the project's managed identity signs in to API Management.
resource "azapi_resource" "connection" {
  type                      = "Microsoft.CognitiveServices/accounts/projects/connections@2025-04-01-preview"
  name                      = var.connection_name
  parent_id                 = var.project_resource_id
  schema_validation_enabled = false

  body = {
    properties = {
      category      = "ApiManagement"
      target        = "${azurerm_api_management.apim.gateway_url}/${azurerm_api_management_api.inference.path}"
      authType      = "ProjectManagedIdentity"
      audience      = "https://cognitiveservices.azure.com"
      isSharedToAll = true
      credentials   = {}
      metadata = {
        deploymentInPath    = "true"
        inferenceAPIVersion = var.inference_api_version
        models = jsonencode([for d in var.backend_model_deployments : {
          name       = d.name
          properties = { model = { name = d.name, version = d.version, format = d.format } }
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

  depends_on = [
    azurerm_api_management_api_operation.chat_completions,
    azurerm_api_management_api_policy.inference,
  ]
}
