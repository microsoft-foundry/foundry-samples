targetScope = 'resourceGroup'

@description('Azure region for the VNet.')
param location string

@description('Name of the virtual network.')
param vnetName string

@description('Whether to reuse an existing VNet.')
param useExistingVnet bool = false

@description('Subscription ID of the existing VNet.')
param existingVnetSubscriptionId string = subscription().subscriptionId

@description('Resource group of the existing VNet.')
param existingVnetResourceGroupName string = resourceGroup().name

@description('Name of the agent subnet.')
param agentSubnetName string

@description('Name of the private-endpoint subnet.')
param peSubnetName string

@description('Address space for a new VNet.')
param vnetAddressPrefix string = ''

@description('Address prefix for the agent subnet.')
param agentSubnetPrefix string = ''

@description('Address prefix for the private-endpoint subnet.')
param peSubnetPrefix string = ''

@description('Name of the gateway outbound integration subnet.')
param apimOutboundSubnetName string

@description('Address prefix for the gateway outbound integration subnet.')
param apimOutboundSubnetPrefix string

@description('Resource ID of the gateway outbound network security group.')
param apimOutboundNsgId string

var vnetAddress = empty(vnetAddressPrefix) ? '192.168.0.0/16' : vnetAddressPrefix
var agentSubnetAddress = empty(agentSubnetPrefix) ? cidrSubnet(vnetAddress, 24, 0) : agentSubnetPrefix
var peSubnetAddress = empty(peSubnetPrefix) ? cidrSubnet(vnetAddress, 24, 1) : peSubnetPrefix

// Keep every sample-owned subnet in the new-VNet PUT, including on redeployment.
resource newVnet 'Microsoft.Network/virtualNetworks@2024-05-01' = if (!useExistingVnet) {
  name: vnetName
  location: location
  properties: {
    addressSpace: {
      addressPrefixes: [
        vnetAddress
      ]
    }
    subnets: [
      {
        name: agentSubnetName
        properties: {
          addressPrefix: agentSubnetAddress
          delegations: [
            {
              name: 'Microsoft.app/environments'
              properties: {
                serviceName: 'Microsoft.App/environments'
              }
            }
          ]
        }
      }
      {
        name: peSubnetName
        properties: {
          addressPrefix: peSubnetAddress
        }
      }
      {
        name: apimOutboundSubnetName
        properties: {
          addressPrefix: apimOutboundSubnetPrefix
          defaultOutboundAccess: false
          networkSecurityGroup: {
            id: apimOutboundNsgId
          }
          delegations: [
            {
              name: 'Microsoft.App/environments'
              properties: {
                serviceName: 'Microsoft.App/environments'
              }
            }
          ]
        }
      }
    ]
  }
}

module existingVnet '../../modules-network-secured/existing-vnet.bicep' = if (useExistingVnet) {
  name: 'existing-vnet-deployment'
  scope: resourceGroup(existingVnetSubscriptionId, existingVnetResourceGroupName)
  params: {
    vnetName: vnetName
    vnetResourceGroupName: existingVnetResourceGroupName
    vnetSubscriptionId: existingVnetSubscriptionId
    agentSubnetName: agentSubnetName
    peSubnetName: peSubnetName
    agentSubnetPrefix: agentSubnetPrefix
    peSubnetPrefix: peSubnetPrefix
  }
}

var newVnetId = resourceId('Microsoft.Network/virtualNetworks', vnetName)

output virtualNetworkName string = useExistingVnet ? existingVnet!.outputs.virtualNetworkName : vnetName
output virtualNetworkId string = useExistingVnet ? existingVnet!.outputs.virtualNetworkId : newVnetId
output virtualNetworkSubscriptionId string = useExistingVnet ? existingVnet!.outputs.virtualNetworkSubscriptionId : subscription().subscriptionId
output virtualNetworkResourceGroup string = useExistingVnet ? existingVnet!.outputs.virtualNetworkResourceGroup : resourceGroup().name
output agentSubnetName string = agentSubnetName
output peSubnetName string = peSubnetName
output agentSubnetId string = useExistingVnet ? existingVnet!.outputs.agentSubnetId : '${newVnetId}/subnets/${agentSubnetName}'
output peSubnetId string = useExistingVnet ? existingVnet!.outputs.peSubnetId : '${newVnetId}/subnets/${peSubnetName}'
output apimOutboundSubnetId string = '${newVnetId}/subnets/${apimOutboundSubnetName}'
