/*
  Gives a principal a role on an existing Foundry account. Deployed into the account's resource group.
*/

@description('Name of the existing Foundry account.')
param accountName string

@description('Principal ID to give the role.')
param principalId string

@description('ID of the role definition.')
param roleDefinitionId string

resource account 'Microsoft.CognitiveServices/accounts@2025-06-01' existing = {
  name: accountName
}

resource roleAssignment 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  scope: account
  name: guid(account.id, principalId, roleDefinitionId)
  properties: {
    principalId: principalId
    principalType: 'ServicePrincipal'
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', roleDefinitionId)
  }
}
