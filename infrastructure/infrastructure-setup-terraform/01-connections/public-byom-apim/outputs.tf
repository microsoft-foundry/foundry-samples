output "apim_name" {
  description = "Name of the API Management service."
  value       = azurerm_api_management.apim.name
}

output "apim_gateway_url" {
  description = "Gateway URL of the API Management service."
  value       = azurerm_api_management.apim.gateway_url
}

output "apim_principal_id" {
  description = "Principal ID of the API Management identity, for the backend role when assign_backend_role is false."
  value       = azurerm_api_management.apim.identity[0].principal_id
}

output "inference_api_name" {
  description = "Name of the inference API."
  value       = azurerm_api_management_api.inference.name
}

output "byom_connection_name" {
  description = "Name of the connection on the project."
  value       = azapi_resource.connection.name
}

output "model_references" {
  description = "Model values for agents in the project (<connection_name>/<deployment>)."
  value       = [for d in var.backend_model_deployments : "${azapi_resource.connection.name}/${d.name}"]
}
