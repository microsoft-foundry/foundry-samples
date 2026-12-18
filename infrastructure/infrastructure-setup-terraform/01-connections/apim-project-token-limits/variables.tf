variable "subscription_id" {
  description = "Subscription of the Foundry project."
  type        = string
}

variable "project_resource_id" {
  description = "Resource ID of the EXISTING Foundry project to give access (.../accounts/<account>/projects/<project>)."
  type        = string

  validation {
    condition     = can(regex("(?i)^/subscriptions/[^/]+/resourceGroups/[^/]+/providers/Microsoft\\.CognitiveServices/accounts/[^/]+/projects/[^/]+$", var.project_resource_id))
    error_message = "project_resource_id must be a Foundry project resource ID: /subscriptions/<sub>/resourceGroups/<rg>/providers/Microsoft.CognitiveServices/accounts/<account>/projects/<project>."
  }
}

variable "apim_resource_id" {
  description = "Resource ID of the API Management service."
  type        = string

  validation {
    condition     = can(regex("(?i)^/subscriptions/[^/]+/resourceGroups/[^/]+/providers/Microsoft\\.ApiManagement/service/[^/]+$", var.apim_resource_id))
    error_message = "apim_resource_id must be an API Management service resource ID: /subscriptions/<sub>/resourceGroups/<rg>/providers/Microsoft.ApiManagement/service/<name>."
  }
}

variable "models" {
  description = <<-EOT
    Model deployments that the project can use, with optional token limits:
      deployment         - model deployment name, as it appears in request paths (/openai/deployments/<deployment>/...)
      tokens_per_minute  - tokens per minute for this project and deployment; requests over the rate get 429
      token_quota        - token quota for this project and deployment; requests over the quota get 403
      token_quota_period - quota window, in UTC: Hourly, Daily, Weekly, Monthly (default), or Yearly
  EOT
  type = list(object({
    deployment         = string
    tokens_per_minute  = optional(number)
    token_quota        = optional(number)
    token_quota_period = optional(string, "Monthly")
  }))

  validation {
    condition     = length(var.models) > 0
    error_message = "Set at least one model deployment."
  }

  validation {
    condition     = alltrue([for m in var.models : contains(["Hourly", "Daily", "Weekly", "Monthly", "Yearly"], m.token_quota_period)])
    error_message = "token_quota_period must be Hourly, Daily, Weekly, Monthly, or Yearly."
  }
}

variable "api_name" {
  description = "Name of the existing API in API Management that routes to your Foundry resource. Defaults to the account name, which is the API that Foundry created when you linked API Management in the Foundry portal."
  type        = string
  default     = ""
}

variable "product_name" {
  description = "Name of the product and subscription for this project. Defaults to <account>-<project>."
  type        = string
  default     = ""
}

variable "connection_name" {
  description = "Name of the connection to create on the project."
  type        = string
  default     = "apim-gateway"
}

variable "connection_path_suffix" {
  description = "Path that the connection adds after the API path. Use /openai when the API forwards requests to the Foundry resource root, as the API that Foundry created does. Use an empty string when the API service URL already ends in /openai."
  type        = string
  default     = "/openai"
}

variable "inference_api_version" {
  description = "api-version that agents send to the gateway."
  type        = string
  default     = "2025-03-01-preview"
}

variable "add_token_limit_api_policy" {
  description = "Set to true to replace the API policy with one that enforces the token limits that each product sets. Not needed for an API that Foundry created. Set it in only one configuration per API: destroy removes the API policy."
  type        = bool
  default     = false
}

variable "api_backend_id" {
  description = "Backend ID that the added API policy routes requests to. Used only when add_token_limit_api_policy is true. Leave empty when the API sets its own service URL."
  type        = string
  default     = ""
}

variable "credential_version" {
  description = "Change this value after you regenerate the subscription key, to recreate the connection with the new key."
  type        = string
  default     = "1"
}
