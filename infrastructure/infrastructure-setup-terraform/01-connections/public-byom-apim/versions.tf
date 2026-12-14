terraform {
  required_providers {
    azapi = {
      source  = "azure/azapi"
      version = "~> 2.5"
    }
    azurerm = {
      source  = "hashicorp/azurerm"
      version = "~> 4.37"
    }
  }
  required_version = ">= 1.9.0, < 2.0.0"

  # Uncomment to store state in Azure Storage
  # backend "azurerm" {}
}
