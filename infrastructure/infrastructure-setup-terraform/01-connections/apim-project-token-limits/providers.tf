# Resource IDs are absolute, so the project and the API Management service can be in
# different subscriptions; the signed-in identity needs access to both.
provider "azapi" {
  subscription_id = var.subscription_id
}

# azurerm manages the API Management product and policies, in the API Management subscription.
provider "azurerm" {
  subscription_id = local.apim_subscription_id
  # Don't register resource providers; the identity might only have access to API Management.
  resource_provider_registrations = "none"
  features {}
}
