targetScope = 'resourceGroup'

@description('Name of the private hub Foundry account in this module deployment resource group.')
param hubAccountName string

@description('Principal ID of the gateway managed identity.')
param principalId string

var foundryUserRoleId = '53ca6127-db72-4b80-b1b0-d745d6d5456d'

resource hubAccount 'Microsoft.CognitiveServices/accounts@2025-04-01-preview' existing = {
  name: hubAccountName
}

resource foundryUserRole 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  scope: hubAccount
  name: guid(hubAccount.id, principalId, foundryUserRoleId)
  properties: {
    principalId: principalId
    principalType: 'ServicePrincipal'
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', foundryUserRoleId)
  }
}
