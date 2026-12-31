targetScope = 'resourceGroup'

@description('Name of the VNet in this module deployment resource group.')
param vnetName string

@description('Name of the outbound integration subnet.')
param subnetName string

@description('Free CIDR range for the outbound integration subnet.')
param addressPrefix string

@description('Resource ID of the network security group for outbound integration.')
param networkSecurityGroupId string

resource outboundSubnet 'Microsoft.Network/virtualNetworks/subnets@2024-05-01' = {
  name: '${vnetName}/${subnetName}'
  properties: {
    addressPrefix: addressPrefix
    defaultOutboundAccess: false
    networkSecurityGroup: {
      id: networkSecurityGroupId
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

output subnetId string = outboundSubnet.id
