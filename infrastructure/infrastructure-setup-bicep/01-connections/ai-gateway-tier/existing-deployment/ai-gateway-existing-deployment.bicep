/*
  Publish an EXISTING Foundry model deployment through Azure AI Gateway, and give Foundry projects
  keyless access to it.

  The same steps as the Python SDK sample samples/python/ai-gateway/admin-setup:
    1. Create the gateway (Microsoft.ApiManagement/aigateways) with a system-assigned managed identity.
    2. Give the gateway identity the Foundry User role on the Foundry account.
    3. Register the account as a model provider that the gateway signs in to with its identity, register
       the deployment as a model, and publish an alias with a token limit for each caller identity.
    4. For each project: give the project identity the AI Gateway Models User role on the gateway, and
       create a connection that signs in with the project identity. Agents use <connectionName>/<alias>.
    5. Optionally, create a runtime API key for an application outside Foundry.

  The deploying identity needs permission to assign roles, such as Owner or Role Based Access Control
  Administrator, on the Foundry account and the gateway resource group.

  Deploy into the gateway's resource group:
    az deployment group create \
      --resource-group <gateway-rg> \
      --template-file ai-gateway-existing-deployment.bicep \
      --parameters @samples/parameters.json
*/

// Bicep doesn't have type definitions for the AI Gateway 2026-11-01 API yet.
#disable-diagnostics BCP081

targetScope = 'resourceGroup'

// ========================================
// REQUIRED PARAMETERS
// ========================================

@description('Name of the gateway: 3-24 lowercase letters, digits, and hyphens.')
@minLength(3)
@maxLength(24)
param gatewayName string

@description('Resource ID of the existing Foundry account.')
param foundryAccountResourceId string

@description('Name of the existing model deployment on the Foundry account.')
param deploymentName string

// ========================================
// OPTIONAL PARAMETERS
// ========================================

@description('Location of the gateway. AI Gateway is available in a limited set of regions.')
param location string = resourceGroup().location

@description('Model name that callers send in the request. Defaults to the deployment name.')
param aliasName string = deploymentName

@description('Tokens per minute that each caller identity, such as each project, can use through the alias.')
@minValue(1)
param tokensPerMinute int = 10000

@description('Resource IDs of existing Foundry projects to give keyless access.')
param projectResourceIds string[] = []

@description('Name of the connection to create on each project.')
param connectionName string = 'ai-gateway'

@description('Name of a runtime API key for an application outside Foundry. Leave empty to skip.')
param apiKeyName string = ''

@description('Set to false when someone else grants the roles. The README lists the roles to grant.')
param assignRoles bool = true

// ========================================
// DERIVED VALUES
// ========================================

var accountSubscriptionId = split(foundryAccountResourceId, '/')[2]
var accountResourceGroupName = split(foundryAccountResourceId, '/')[4]
var accountName = split(foundryAccountResourceId, '/')[8]

// Gateway child resource names allow lowercase letters, digits, and hyphens.
var providerName = replace(replace(toLower(accountName), '.', '-'), '_', '-')
var modelResourceName = replace(replace(toLower(deploymentName), '.', '-'), '_', '-')
var aliasResourceName = replace(replace(toLower(aliasName), '.', '-'), '_', '-')

var foundryUserRoleId = '53ca6127-db72-4b80-b1b0-d745d6d5456d'
var aiGatewayModelsUserRoleId = 'a6b68e3d-a1f0-4c60-8678-237c050cf4ea'

// ========================================
// EXISTING FOUNDRY RESOURCES
// ========================================

resource account 'Microsoft.CognitiveServices/accounts@2025-06-01' existing = {
  name: accountName
  scope: resourceGroup(accountSubscriptionId, accountResourceGroupName)
}

resource deployment 'Microsoft.CognitiveServices/accounts/deployments@2025-06-01' existing = {
  parent: account
  name: deploymentName
}

resource projects 'Microsoft.CognitiveServices/accounts/projects@2025-06-01' existing = [
  for id in projectResourceIds: {
    name: '${split(id, '/')[8]}/${split(id, '/')[10]}'
    scope: resourceGroup(split(id, '/')[2], split(id, '/')[4])
  }
]

// ========================================
// 1. GATEWAY
// ========================================

resource gateway 'Microsoft.ApiManagement/aigateways@2026-11-01' = {
  name: gatewayName
  location: location
  identity: {
    type: 'SystemAssigned'
  }
  properties: {}
}

// The gateway creates a default workspace for providers, models, and aliases.
resource workspace 'Microsoft.ApiManagement/aigateways/workspaces@2026-11-01' existing = {
  parent: gateway
  name: 'default'
}

// ========================================
// 2. FOUNDRY USER ROLE FOR THE GATEWAY IDENTITY
// ========================================

module foundryUserRole 'modules/foundry-role.bicep' = if (assignRoles) {
  name: 'aigw-foundry-user-${uniqueString(gateway.id)}'
  scope: resourceGroup(accountSubscriptionId, accountResourceGroupName)
  params: {
    accountName: accountName
    principalId: gateway.identity.principalId
    roleDefinitionId: foundryUserRoleId
  }
}

// ========================================
// 3. MODEL PROVIDER, MODEL, AND ALIAS
// ========================================

resource provider 'Microsoft.ApiManagement/aigateways/workspaces/modelProviders@2026-11-01' = {
  parent: workspace
  name: providerName
  properties: {
    modelProviderType: 'Foundry'
    displayName: accountName
    foundry: {
      endpoint: {
        url: endsWith(account.properties.endpoint, '/') ? account.properties.endpoint : '${account.properties.endpoint}/'
      }
      resourceIds: [
        account.id
      ]
    }
    // The gateway calls Foundry with its managed identity, so no Foundry key is stored in the gateway.
    authentication: {
      managedIdentity: {
        resource: 'https://cognitiveservices.azure.com/'
      }
    }
  }
  dependsOn: [
    foundryUserRole
  ]
}

resource model 'Microsoft.ApiManagement/aigateways/workspaces/modelProviders/models@2026-11-01' = {
  parent: provider
  name: modelResourceName
  properties: {
    displayName: deploymentName
    deployment: {
      resourceId: deployment.id
      // Foundry expects the deployment name in the upstream request's model field.
      modelName: deploymentName
      modelVersion: deployment.properties.model.version
    }
    supportedEndpoints: [
      '/openai/v1/chat/completions'
      '/openai/v1/responses'
    ]
  }
}

resource alias 'Microsoft.ApiManagement/aigateways/workspaces/aliases@2026-11-01' = {
  parent: workspace
  name: aliasResourceName
  properties: {
    aliasName: aliasName
    backendModels: [
      {
        resourceId: model.id
      }
    ]
    // Each caller identity can use up to this many tokens per minute through the alias.
    policies: [
      {
        type: 'tokenLimit'
        period: 'minute'
        count: tokensPerMinute
        counterKey: [
          'identity'
        ]
      }
    ]
  }
}

// ========================================
// 4. KEYLESS PROJECT ACCESS
// ========================================

resource modelsUserRoles 'Microsoft.Authorization/roleAssignments@2022-04-01' = [
  for (id, i) in projectResourceIds: if (assignRoles) {
    scope: workspace
    name: guid(workspace.id, id, aiGatewayModelsUserRoleId)
    properties: {
      principalId: projects[i].identity.principalId
      principalType: 'ServicePrincipal'
      roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', aiGatewayModelsUserRoleId)
    }
  }
]

module connections 'modules/project-connection.bicep' = [
  for (id, i) in projectResourceIds: {
    name: 'aigw-connection-${uniqueString(id, connectionName)}'
    scope: resourceGroup(split(id, '/')[2], split(id, '/')[4])
    params: {
      accountName: split(id, '/')[8]
      projectName: split(id, '/')[10]
      connectionName: connectionName
      gatewayId: gateway.id
      gatewayName: gateway.name
      gatewayLocation: gateway.location
      gatewayHostname: gateway.properties.frontend.defaultHostname
      aliasName: alias.properties.aliasName
      modelName: deployment.properties.model.name
      modelVersion: deployment.properties.model.version
      modelFormat: deployment.properties.model.format
    }
    dependsOn: [
      modelsUserRoles
    ]
  }
]

// ========================================
// 5. OPTIONAL RUNTIME API KEY
// ========================================

resource apiKey 'Microsoft.ApiManagement/aigateways/apiKeys@2026-11-01' = if (!empty(apiKeyName)) {
  parent: gateway
  name: empty(apiKeyName) ? 'unused' : apiKeyName
  properties: {
    displayName: apiKeyName
  }
}

// ========================================
// OUTPUTS
// ========================================

@description('Resource ID of the gateway.')
output gatewayId string = gateway.id

@description('Principal ID of the gateway identity, for the Foundry User role when assignRoles is false.')
output gatewayPrincipalId string = gateway.identity.principalId

@description('Runtime base URL for OpenAI-compatible clients.')
output runtimeBaseUrl string = 'https://${gateway.properties.frontend.defaultHostname}/default/models/openai/v1'

@description('Model name that callers send.')
output aliasName string = alias.properties.aliasName

@description('Model value for agents in each project.')
output modelReference string = '${connectionName}/${aliasName}'

@description('Resource ID of the runtime API key, if created. Read the key with listSecrets.')
output apiKeyId string = empty(apiKeyName) ? '' : apiKey.id
