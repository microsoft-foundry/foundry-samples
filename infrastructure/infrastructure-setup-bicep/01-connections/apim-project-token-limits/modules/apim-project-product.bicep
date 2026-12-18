/*
  Per-project API Management artifacts. Deployed into the API Management resource group.

  Creates:
    - Product       : subscription required, published, associated with the API
    - Product policy: sets the project's token-limit variables
    - Subscription  : scoped to the product; the project connection uses its key
    - API policy    : only when apiPolicy isn't empty; replaces the API's current policy
*/

@description('Name of the existing API Management service.')
param apimServiceName string

@description('Name of the existing API that routes to the Foundry resource.')
param apiName string

@description('Name of the product and subscription to create.')
param productName string

@description('Description of the product.')
param productDescription string

@description('Product policy XML.')
param productPolicy string

@description('API policy XML. Leave empty to keep the API policy unchanged.')
param apiPolicy string = ''

resource apim 'Microsoft.ApiManagement/service@2024-05-01' existing = {
  name: apimServiceName
}

resource api 'Microsoft.ApiManagement/service/apis@2024-05-01' existing = {
  parent: apim
  name: apiName
}

resource product 'Microsoft.ApiManagement/service/products@2024-05-01' = {
  parent: apim
  name: productName
  properties: {
    displayName: productName
    description: productDescription
    subscriptionRequired: true
    approvalRequired: false
    state: 'published'
  }
}

resource productApi 'Microsoft.ApiManagement/service/products/apis@2024-05-01' = {
  parent: product
  name: api.name
}

resource productPolicyResource 'Microsoft.ApiManagement/service/products/policies@2024-05-01' = {
  parent: product
  name: 'policy'
  properties: {
    format: 'rawxml'
    value: productPolicy
  }
}

resource subscription 'Microsoft.ApiManagement/service/subscriptions@2024-05-01' = {
  parent: apim
  name: productName
  properties: {
    displayName: productName
    scope: product.id
    state: 'active'
    allowTracing: false
  }
}

resource apiPolicyResource 'Microsoft.ApiManagement/service/apis/policies@2024-05-01' = if (!empty(apiPolicy)) {
  parent: api
  name: 'policy'
  properties: {
    format: 'rawxml'
    value: apiPolicy
  }
}

@description('Gateway URL of the API Management service.')
output gatewayUrl string = apim.properties.gatewayUrl

@description('Path of the API.')
output apiPath string = api.properties.path

@description('Resource ID of the product.')
output productId string = product.id

@description('Name of the subscription.')
output subscriptionName string = subscription.name
