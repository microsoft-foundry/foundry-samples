output "product_id" {
  description = "Resource ID of the product for the project."
  value       = azurerm_api_management_product.project.id
}

output "subscription_name" {
  description = "Name of the subscription whose key the connection uses."
  value       = azapi_resource.subscription.name
}

output "connection_name" {
  description = "Name of the connection on the project."
  value       = azapi_resource.connection.name
}

output "model_references" {
  description = "Model values for agents in the project (<connection_name>/<deployment>)."
  value       = [for m in var.models : "${azapi_resource.connection.name}/${m.deployment}"]
}
