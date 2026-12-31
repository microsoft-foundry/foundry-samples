variable "subscription_id" {
  description = "Subscription for API Management."
  type        = string
}

variable "resource_group_name" {
  description = "Existing resource group for API Management."
  type        = string
}

variable "location" {
  description = "Region for API Management. Defaults to the resource group location."
  type        = string
  default     = ""
}

# ---------------------------------------------------------------------------
# Existing resources
# ---------------------------------------------------------------------------

variable "project_resource_id" {
  description = "Resource ID of the EXISTING Foundry project that the connection is added to."
  type        = string

  validation {
    condition     = can(regex("(?i)^/subscriptions/[^/]+/resourceGroups/[^/]+/providers/Microsoft\\.CognitiveServices/accounts/[^/]+/projects/[^/]+$", var.project_resource_id))
    error_message = "project_resource_id must be a Foundry project resource ID: /subscriptions/<sub>/resourceGroups/<rg>/providers/Microsoft.CognitiveServices/accounts/<account>/projects/<project>."
  }
}

variable "project_mi_client_id" {
  description = "Application (client) ID of the project's managed identity. API Management accepts tokens only from this identity."
  type        = string

  validation {
    condition     = can(regex("^[0-9a-fA-F-]{36}$", var.project_mi_client_id))
    error_message = "project_mi_client_id must be a GUID."
  }
}

variable "backend_account_resource_id" {
  description = "Resource ID of the EXISTING backend Foundry account that hosts the model deployments."
  type        = string

  validation {
    condition     = can(regex("(?i)^/subscriptions/[^/]+/resourceGroups/[^/]+/providers/Microsoft\\.CognitiveServices/accounts/[^/]+$", var.backend_account_resource_id))
    error_message = "backend_account_resource_id must be a Foundry account resource ID: /subscriptions/<sub>/resourceGroups/<rg>/providers/Microsoft.CognitiveServices/accounts/<account>."
  }
}

variable "backend_region" {
  description = "Region of the backend account, for the x-aigw-region trace header. Defaults to the backend account's location."
  type        = string
  default     = ""
}

variable "assign_backend_role" {
  description = "Give the API Management identity the Cognitive Services User role on the backend account. Needs permission to assign roles, such as Owner or User Access Administrator. Set to false if someone else grants the role."
  type        = bool
  default     = true
}

# ---------------------------------------------------------------------------
# API Management
# ---------------------------------------------------------------------------

variable "apim_name" {
  description = "Globally unique API Management name; resolves to <name>.azure-api.net. Leave empty to generate one."
  type        = string
  default     = ""
}

variable "publisher_email" {
  description = "Publisher email, required to create API Management."
  type        = string
}

variable "publisher_name" {
  description = "Publisher organization name, required to create API Management."
  type        = string
}

# ---------------------------------------------------------------------------
# Connection
# ---------------------------------------------------------------------------

variable "connection_name" {
  description = "Name of the connection. Agents use models as <connection_name>/<deployment>."
  type        = string
  default     = "ai-gateway"
}

variable "inference_api_version" {
  description = "api-version that agents send for inference."
  type        = string
  default     = "2024-10-21"
}

variable "backend_model_deployments" {
  description = "Model deployments on the backend account to make available through the gateway."
  type = list(object({
    name    = string
    format  = string
    version = string
  }))
  default = [
    {
      name    = "gpt-4o"
      format  = "OpenAI"
      version = "2024-11-20"
    },
  ]

  validation {
    condition     = length(var.backend_model_deployments) > 0
    error_message = "Set at least one model deployment."
  }
}
