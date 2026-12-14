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
  # 1.11 or later: the ephemeral key read and the write-only connection credential keep the
  # API Management subscription key out of state and plan files.
  required_version = ">= 1.11.0, < 2.0.0"

  # Uncomment to store state in Azure Storage
  # backend "azurerm" {}
}
