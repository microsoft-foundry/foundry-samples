// Preview: part of the 06-foundry-governance sample. Policies, parameters and
// enforcement can change at any time; see README.md.
// Creates the given policy assignments at resource group scope.
// main.bicep calls this when resourceGroupName is set; Bicep needs a module to
// deploy to a scope other than the calling file's targetScope.

targetScope = 'resourceGroup'

@description('Assignments to create: [{ name, properties }], built by main.bicep.')
param assignments array

@description('Exclusions for these assignments; each must be below this scope.')
param notScopes string[] = []

resource policyAssignments 'Microsoft.Authorization/policyAssignments@2024-04-01' = [
  for a in assignments: {
    name: a.name
    properties: union(a.properties, { notScopes: notScopes })
  }
]
