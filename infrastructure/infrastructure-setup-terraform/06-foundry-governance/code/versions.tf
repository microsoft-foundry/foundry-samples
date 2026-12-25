# Preview: part of the 06-foundry-governance sample. Policies, parameters and
# enforcement can change at any time; see ../README.md.

terraform {
  required_version = ">= 1.10.0, < 2.0.0"

  required_providers {
    azurerm = {
      source  = "hashicorp/azurerm"
      version = "~> 4.43" # 4.43.0 fixes API errors when initiative members are added or removed
    }
  }
}
