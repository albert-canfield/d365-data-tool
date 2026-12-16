// Scheduled Azure Container Apps job that runs `d365 run-all` with a managed identity.
// Deploy: az deployment group create -g <rg> -f deploy/azure-container-apps-job.bicep \
//           -p environmentId=<container apps env id> image=<registry>/d365tool:latest \
//           dataverseUrl=https://contoso.crm.dynamics.com
// Then add the managed identity as an application user in the Power Platform admin center.

param location string = resourceGroup().location
param jobName string = 'd365tool-nightly'
param environmentId string
param image string
param dataverseUrl string

@description('Cron expression (UTC).')
param cronExpression string = '0 2 * * *'

@description('Folder inside the image / mounted volume that holds the job YAML files.')
param jobsPath string = '/jobs'

@description('Profile name; the environment variables below define it.')
param profileName string = 'prod'

param allowWrites bool = true
param replicaTimeoutSeconds int = 14400

resource identity 'Microsoft.ManagedIdentity/userAssignedIdentities@2023-01-31' = {
  name: '${jobName}-id'
  location: location
}

resource job 'Microsoft.App/jobs@2024-03-01' = {
  name: jobName
  location: location
  identity: {
    type: 'UserAssigned'
    userAssignedIdentities: {
      '${identity.id}': {}
    }
  }
  properties: {
    environmentId: environmentId
    configuration: {
      triggerType: 'Schedule'
      replicaTimeout: replicaTimeoutSeconds
      replicaRetryLimit: 0
      scheduleTriggerConfig: {
        cronExpression: cronExpression
        parallelism: 1
        replicaCompletionCount: 1
      }
    }
    template: {
      containers: [
        {
          name: 'd365tool'
          image: image
          args: [
            'run-all'
            jobsPath
            '--profile'
            profileName
            '--yes'
          ]
          resources: {
            cpu: json('1.0')
            memory: '2Gi'
          }
          env: [
            { name: 'D365TOOL_PROFILE_${toUpper(profileName)}_URL', value: dataverseUrl }
            { name: 'D365TOOL_PROFILE_${toUpper(profileName)}_AUTH', value: 'managed-identity' }
            { name: 'D365TOOL_PROFILE_${toUpper(profileName)}_CLIENT_ID', value: identity.properties.clientId }
            { name: 'D365TOOL_PROFILE_${toUpper(profileName)}_ALLOW_WRITES', value: string(allowWrites) }
          ]
        }
      ]
    }
  }
}

output jobId string = job.id
output managedIdentityClientId string = identity.properties.clientId
