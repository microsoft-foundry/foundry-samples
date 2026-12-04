output "gateway_id" {
  description = "Resource ID of the gateway."
  value       = azapi_resource.gateway.id
}

output "gateway_principal_id" {
  description = "Principal ID of the gateway identity, for the Foundry User role when assign_roles is false."
  value       = azapi_resource.gateway.identity[0].principal_id
}

output "runtime_base_url" {
  description = "Runtime base URL for OpenAI-compatible clients."
  value       = local.runtime_base_url
}

output "alias_name" {
  description = "Model name that callers send."
  value       = local.alias_name
}

output "model_reference" {
  description = "Model value for agents in each project (<connection_name>/<alias>)."
  value       = "${var.connection_name}/${local.alias_name}"
}

output "api_key_id" {
  description = "Resource ID of the runtime API key, if created. Read the key with listSecrets."
  value       = var.api_key_name != "" ? azapi_resource.api_key[0].id : ""
}
