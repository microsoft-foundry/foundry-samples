## Repository publication routing

- `microsoft-foundry/foundry-samples` is the sole venue for work intended for publication. Contributions use the normal public pull request path and existing repository checks; a maintainer initiates the merge.
- Do not redirect contributors to or recreate publishable work in `microsoft-foundry/foundry-samples-pr`.
- If a contributor lacks the required access to create the appropriate public-repository branch, surface that clearly and pause for repository-maintainer guidance. Do not invent an alternate publication route.
- Do not propose private staging as a contributor path or recreate retired destructive behavior such as reverse mirroring, replay, `force_full`, direct-public-main publication, or unverified reseeding.
- A manual private-to-public bridge exists only for authorized maintainers handling specifically approved internal content. Do not dispatch that bridge or initiate verified seed recovery without explicit operator authorization; normal publication work still starts as a public pull request.

## Files owned by the AI Platform Docs team

If a file is listed in the CODEOWNERS file with @azure-ai-foundry/ai-platform-docs as the owner, it is owned by the AI Platform Docs team.  For these files:

- Do not change the filename or move the file.
- Do not remove any comments which contain <some_text> or </some_text> (for any text in between the tags)
- Do not remove any cell in a notebook if it contains metadata with "name:" in it.

In a code review, if any of the above rules are broken, please add the following text to your review:
🛑STOP! This PR contains changes that may break documentation.  Please post a message on [ai-platform-docs](https://teams.microsoft.com/l/team/19%3AHhf4F_YfPn3kYGdmWvePNwlbF5-RR8wciQEUwwrcggw1%40thread.tacv2/conversations?groupId=fdaf4412-8993-4ea6-a7d4-aeaded7fc854&tenantId=72f988bf-86f1-41af-91ab-2d7cd011db47) to request help.

Only files owned by the AI Platform Docs team are subject to these rules. 

## Disable local auth on every resource the repo creates

Any template, script, or sample in this repository that creates Azure resources must disable local (key-based) authentication and rely on Microsoft Entra ID (managed identity and RBAC) instead. Microsoft's Secure Future Initiative requires keyless resources, and subscriptions that enforce it deny deployments that create resources with keys enabled.

- Azure AI Services / Cognitive Services, Azure AI Search, Cosmos DB, Event Hubs, Service Bus: set `disableLocalAuth: true`. For AI Search, do not set `authOptions` (it can't be combined with `disableLocalAuth: true`).
- Storage accounts: set `allowSharedKeyAccess: false` and grant the identity the Storage data roles it needs.
- Container registries: set `adminUserEnabled: false`, `anonymousPullEnabled: false`, and `policies.azureADAuthenticationAsArmPolicy.status: 'disabled'` (API version 2023-11-01-preview or later).
- Connections between resources use `authType: 'AAD'` or managed identity, not API keys or connection strings.

If a scenario genuinely needs key-based auth (for example, a third-party endpoint that only supports API keys), make it opt-in through a clearly named parameter that defaults to keyless, and explain why in the sample's README.
