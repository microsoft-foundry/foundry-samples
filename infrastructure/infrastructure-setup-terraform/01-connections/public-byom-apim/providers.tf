# azurerm manages API Management and the role assignment. On destroy, it purges the
# soft-deleted API Management service by default, so you can reuse the name.
provider "azurerm" {
  subscription_id = var.subscription_id
  # Don't register resource providers; the identity might only have access to the resource group.
  resource_provider_registrations = "none"
  features {}
}

# azapi manages the Foundry connection.
provider "azapi" {
  subscription_id = var.subscription_id
}
