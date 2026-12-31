// Preview: part of the 06-foundry-governance sample. Policies, parameters and
// enforcement can change at any time; see README.md.
// Creates the given policy assignments on one Foundry resource
// (Microsoft.CognitiveServices/accounts) in this resource group.
// main.bicep calls this once per entry in foundryResourceIds.

targetScope = 'resourceGroup'

@description('Name of the Foundry resource.')
param foundryResourceName string

@description('Assignments to create: [{ name, properties }], built by main.bicep.')
param assignments array

@description('Exclusions for these assignments; each must be below this scope.')
param notScopes string[] = []

resource foundryResource 'Microsoft.CognitiveServices/accounts@2025-06-01' existing = {
  name: foundryResourceName
}

resource policyAssignments 'Microsoft.Authorization/policyAssignments@2024-04-01' = [
  for a in assignments: {
    name: a.name
    scope: foundryResource
    properties: union(a.properties, { notScopes: notScopes })
  }
]
