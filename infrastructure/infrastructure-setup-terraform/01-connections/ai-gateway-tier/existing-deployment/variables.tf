variable "subscription_id" {
  description = "Subscription of the gateway."
  type        = string
}

variable "resource_group_name" {
  description = "Existing resource group for the gateway."
  type        = string
}

variable "gateway_name" {
  description = "Name of the gateway: 3-24 lowercase letters, digits, and hyphens."
  type        = string

  validation {
    condition     = can(regex("^[a-z0-9-]{3,24}$", var.gateway_name))
    error_message = "gateway_name must be 3-24 lowercase letters, digits, and hyphens."
  }
}

variable "location" {
  description = "Location of the gateway. AI Gateway is available in a limited set of regions."
  type        = string
}

variable "foundry_account_resource_id" {
  description = "Resource ID of the existing Foundry account."
  type        = string

  validation {
    condition     = can(regex("(?i)^/subscriptions/[^/]+/resourceGroups/[^/]+/providers/Microsoft\\.CognitiveServices/accounts/[^/]+$", var.foundry_account_resource_id))
    error_message = "foundry_account_resource_id must be a Foundry account resource ID: /subscriptions/<sub>/resourceGroups/<rg>/providers/Microsoft.CognitiveServices/accounts/<account>."
  }
}

variable "deployment_name" {
  description = "Name of the existing model deployment on the Foundry account."
  type        = string
}

variable "alias_name" {
  description = "Model name that callers send in the request. Defaults to the deployment name."
  type        = string
  default     = ""
}

variable "tokens_per_minute" {
  description = "Tokens per minute that each caller identity, such as each project, can use through the alias."
  type        = number
  default     = 10000

  validation {
    condition     = var.tokens_per_minute >= 1
    error_message = "tokens_per_minute must be at least 1."
  }
}

variable "project_resource_ids" {
  description = "Resource IDs of existing Foundry projects to give keyless access."
  type        = list(string)
  default     = []

  validation {
    condition     = alltrue([for id in var.project_resource_ids : can(regex("(?i)^/subscriptions/[^/]+/resourceGroups/[^/]+/providers/Microsoft\\.CognitiveServices/accounts/[^/]+/projects/[^/]+$", id))])
    error_message = "Each project_resource_ids entry must be a Foundry project resource ID."
  }
}

variable "connection_name" {
  description = "Name of the connection to create on each project."
  type        = string
  default     = "ai-gateway"
}

variable "api_key_name" {
  description = "Name of a runtime API key for an application outside Foundry. Leave empty to skip."
  type        = string
  default     = ""
}

variable "assign_roles" {
  description = "Set to false when someone else grants the roles. The README lists the roles to grant."
  type        = bool
  default     = true
}
