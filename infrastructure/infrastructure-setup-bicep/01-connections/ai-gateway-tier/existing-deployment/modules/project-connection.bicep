/*
  Keyless connection from a Foundry project to an Azure AI Gateway. Deployed into the project's
  resource group. The connection signs in with the project's managed identity, so no gateway key
  is stored in Foundry.
*/

@description('Name of the Foundry account that contains the project.')
param accountName string

@description('Name of the existing project.')
param projectName string

@description('Name of the connection.')
param connectionName string

@description('Resource ID of the gateway.')
param gatewayId string

@description('Name of the gateway.')
param gatewayName string

@description('Location of the gateway.')
param gatewayLocation string

@description('Default host name of the gateway.')
param gatewayHostname string

@description('Alias that agents use as the model name.')
param aliasName string

@description('Name of the model behind the alias.')
param modelName string

@description('Version of the model behind the alias.')
param modelVersion string

@description('Format of the model behind the alias.')
param modelFormat string

resource account 'Microsoft.CognitiveServices/accounts@2025-06-01' existing = {
  name: accountName
}

resource project 'Microsoft.CognitiveServices/accounts/projects@2025-06-01' existing = {
  parent: account
  name: projectName
}

resource connection 'Microsoft.CognitiveServices/accounts/projects/connections@2025-04-01-preview' = {
  parent: project
  name: connectionName
  properties: {
    category: 'ApiManagement'
    target: 'https://${gatewayHostname}/default/models/openai/v1'
    // The type definitions don't list ProjectManagedIdentity yet; the service accepts it.
    #disable-next-line BCP036
    authType: 'ProjectManagedIdentity'
    audience: 'https://azure-api.net/aigateway'
    isSharedToAll: false
    credentials: {}
    metadata: {
      apimResourceKind: 'AiGateway'
      apimResource: string({
        id: gatewayId
        name: gatewayName
        gatewayUrl: 'https://${gatewayHostname}'
        location: gatewayLocation
        subscriptionId: split(gatewayId, '/')[2]
        resourceGroup: split(gatewayId, '/')[4]
      })
      deploymentInPath: 'false'
      inferenceAPIVersion: ''
      models: string([
        {
          name: aliasName
          properties: {
            model: {
              name: modelName
              version: modelVersion
              format: modelFormat
            }
          }
        }
      ])
    }
  }
}

@description('Name of the connection.')
output connectionName string = connection.name
