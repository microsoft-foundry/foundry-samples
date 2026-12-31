/*
  Give an EXISTING Foundry project its own access to models behind Azure API Management (APIM),
  with token limits for each model deployment.

  On an existing APIM API that routes to your Foundry resource, this template creates:
    1. A product for the project, associated with the API.
    2. A product policy that sets the project's token limits for each model deployment.
    3. A subscription to the product. Its key identifies the project's requests.
    4. An ApiManagement connection on the project that uses the subscription key, so agents in
       the project use a model as <connectionName>/<deployment> through the gateway.

  The API policy enforces the limits that each product sets. An API that Foundry created when you
  linked APIM in the Foundry portal already has this policy. For another API, set
  addTokenLimitApiPolicy to true to add it (this replaces the API's current policy).

  Deploy into the resource group of the Foundry account:
    az deployment group create \
      --resource-group <foundry-rg> \
      --template-file apim-project-token-limits.bicep \
      --parameters @samples/parameters.json
*/

targetScope = 'resourceGroup'

@description('A model deployment that the project can use, with optional token limits.')
type projectModel = {
  @description('Model deployment name, as it appears in request paths (/openai/deployments/<deployment>/...).')
  deployment: string

  @description('Tokens per minute for this project and deployment. Requests over the rate get 429.')
  tokensPerMinute: int?

  @description('Token quota for this project and deployment. Requests over the quota get 403.')
  tokenQuota: int?

  @description('Quota window, in UTC. Defaults to Monthly.')
  tokenQuotaPeriod: ('Hourly' | 'Daily' | 'Weekly' | 'Monthly' | 'Yearly')?
}

// ========================================
// REQUIRED PARAMETERS
// ========================================

@description('Name of the existing Foundry account.')
param aiFoundryAccountName string

@description('Name of the existing project to give access.')
param projectName string

@description('Resource ID of the API Management service.')
param apimResourceId string

@description('Model deployments that the project can use, with optional token limits.')
@minLength(1)
param models projectModel[]

// ========================================
// OPTIONAL PARAMETERS
// ========================================

@description('Name of the existing API in API Management that routes to your Foundry resource. For an API that Foundry created when you linked APIM in the Foundry portal, this is the account name.')
param apiName string = toLower(aiFoundryAccountName)

@description('Name of the product and subscription for this project.')
param productName string = toLower('${aiFoundryAccountName}-${projectName}')

@description('Name of the connection to create on the project.')
param connectionName string = 'apim-gateway'

@description('Path that the connection adds after the API path. Use /openai when the API forwards requests to the Foundry resource root, as the API that Foundry created does. Use an empty string when the API service URL already ends in /openai.')
param connectionPathSuffix string = '/openai'

@description('api-version that agents send to the gateway.')
param inferenceApiVersion string = '2025-03-01-preview'

@description('Set to true to replace the API policy with one that enforces the token limits that each product sets. Not needed for an API that Foundry created.')
param addTokenLimitApiPolicy bool = false

@description('Backend ID that the added API policy routes requests to. Used only when addTokenLimitApiPolicy is true. Leave empty when the API sets its own service URL.')
param apiBackendId string = ''

// ========================================
// DERIVED VALUES
// ========================================

var apimSubscriptionId = split(apimResourceId, '/')[2]
var apimResourceGroupName = split(apimResourceId, '/')[4]
var apimServiceName = split(apimResourceId, '/')[8]

// The API policy reads these variables for the deployment in each request:
//   tokenlimit-<deployment> = tokens per minute
//   tokenquota-<deployment> = <tokens>|<period>
var limitVariables = flatten(map(models, m => concat(
  m.?tokensPerMinute == null ? [] : ['<set-variable name="tokenlimit-${m.deployment}" value="${m.tokensPerMinute!}" />'],
  m.?tokenQuota == null ? [] : ['<set-variable name="tokenquota-${m.deployment}" value="${m.tokenQuota!}|${m.?tokenQuotaPeriod ?? 'Monthly'}" />']
)))

var productPolicy = join(concat(
  ['<policies>', '  <inbound>', '    <base />'],
  map(limitVariables, line => '    ${line}'),
  ['  </inbound>', '  <backend>', '    <base />', '  </backend>', '  <outbound>', '    <base />', '  </outbound>', '  <on-error>', '    <base />', '  </on-error>', '</policies>']
), '\n')

var apiPolicy = addTokenLimitApiPolicy ? replace(
  loadTextContent('policies/token-limits-api-policy.xml'),
  '<!-- set-backend-service -->',
  empty(apiBackendId) ? '' : '<set-backend-service backend-id="${apiBackendId}" />'
) : ''

// ========================================
// EXISTING RESOURCES
// ========================================

resource aiFoundry 'Microsoft.CognitiveServices/accounts@2025-04-01-preview' existing = {
  name: aiFoundryAccountName
}

resource project 'Microsoft.CognitiveServices/accounts/projects@2025-04-01-preview' existing = {
  parent: aiFoundry
  name: projectName
}

resource apim 'Microsoft.ApiManagement/service@2024-05-01' existing = {
  name: apimServiceName
  scope: resourceGroup(apimSubscriptionId, apimResourceGroupName)
}

// ========================================
// 1-3. PRODUCT, PRODUCT POLICY, AND SUBSCRIPTION (in the APIM resource group)
// ========================================

module gateway 'modules/apim-project-product.bicep' = {
  name: 'apim-project-${uniqueString(productName)}'
  scope: resourceGroup(apimSubscriptionId, apimResourceGroupName)
  params: {
    apimServiceName: apimServiceName
    apiName: apiName
    productName: productName
    productDescription: 'Access for Foundry project ${projectName} in ${aiFoundryAccountName}.'
    productPolicy: productPolicy
    apiPolicy: apiPolicy
  }
}

// Read the subscription key only after the module creates the subscription.
resource productSubscription 'Microsoft.ApiManagement/service/subscriptions@2024-05-01' existing = {
  parent: apim
  name: productName
  dependsOn: [
    gateway
  ]
}

// ========================================
// 4. PROJECT CONNECTION
// ========================================

resource connection 'Microsoft.CognitiveServices/accounts/projects/connections@2025-04-01-preview' = {
  parent: project
  name: connectionName
  properties: {
    category: 'ApiManagement'
    target: '${gateway.outputs.gatewayUrl}/${gateway.outputs.apiPath}${connectionPathSuffix}'
    authType: 'ApiKey'
    isSharedToAll: false
    credentials: {
      key: productSubscription.listSecrets().primaryKey
    }
    metadata: {
      deploymentInPath: 'true'
      inferenceAPIVersion: inferenceApiVersion
      models: string(map(models, m => {
        name: m.deployment
        properties: {
          model: {
            name: m.deployment
            format: 'OpenAI'
          }
        }
      }))
    }
  }
}

// ========================================
// OUTPUTS
// ========================================

@description('Resource ID of the product for the project.')
output productId string = gateway.outputs.productId

@description('Name of the subscription whose key the connection uses.')
output subscriptionName string = productName

@description('Name of the connection on the project.')
output connectionName string = connection.name

@description('Model values for agents in the project.')
output modelReferences string[] = map(models, m => '${connectionName}/${m.deployment}')
