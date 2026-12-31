# Resource IDs are absolute, so the Foundry account and projects can be in other resource groups
# or subscriptions; the signed-in identity needs access to all of them.
provider "azapi" {
  subscription_id = var.subscription_id
}
