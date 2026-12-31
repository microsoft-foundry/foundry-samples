# Contributing to Microsoft Foundry Samples

This repository contains official Microsoft Foundry documentation samples. Changes are submitted as pull requests directly to this repository.

## Reporting Issues

If you find a bug, have a question, or want to suggest an improvement to an existing sample, please [open an issue](https://github.com/microsoft-foundry/foundry-samples/issues/new) on this repository. We welcome feedback from everyone!

Before starting a substantial change, check for an existing issue. Open one when discussion or design agreement would help avoid duplicate work.

## Contributing Changes

Sample contributions are currently limited to Microsoft Foundry teams with permission to create a branch in this repository, so sample changes must use a same-repository branch.

Contributors should always submit publishable changes through a public same-repository pull request. Do not use a private staging repository or internal publication workflow as a contributor path. If you cannot create a branch in this repository, ask a repository maintainer for guidance.

1. **Create a branch in this repository.** Use a same-repository branch for all sample changes.
2. **Make a focused change.** Keep each pull request scoped to one sample, fix, or related set of updates. Follow the conventions in the surrounding sample.
3. **Respect file ownership.** Review [CODEOWNERS](.github/CODEOWNERS) before editing. The listed owners receive review requests when their files change; CODEOWNERS routing does not itself require an approving review.
4. **Validate locally.** Run the setup, build, test, or sample-specific validation documented by the affected sample. Never commit credentials, local environment files, or generated secrets.
5. **Open a pull request against `main`.** In the pull request description, explain what changed, why it changed, and the local validation you ran. Link the relevant issue when one exists.

### Retired `sample.yaml` metadata

The shared validation infrastructure that read `sample.yaml` files has been removed, and nothing in this repository uses them anymore. Do not add `sample.yaml` to new samples. Feature teams should delete existing `sample.yaml` files from the sample directories they own.

### Pull request checks

Pull requests run repository validation automatically:

- The required checks must pass.
- Review and address the other checks reported on the pull request.
- Contributor pull requests are not merged automatically. The team that owns the affected feature or area reviews the change and handles merging after the required checks pass.

The [Hosted-agent policies workflow](.github/workflows/hosted-agent-policies.yml)
checks [behavior contracts for new Python/C# hosted agents](.azure-pipelines/hosted-agent-tests/README.md)
and [reproducible dependencies for new or dependency-updated Python hosted agents](samples/python/hosted-agents/DEPENDENCY_POLICY.md).
Both policy jobs are credential-free and can run on fork PRs after any required
GitHub approval. This does not change the same-repository contribution requirement.

## Contributor License Agreement

This project requires a Contributor License Agreement (CLA). When you submit a pull request, a CLA bot will check whether you need to sign one and guide you through the process. You only need to do this once across all Microsoft repos. For details, visit <https://cla.opensource.microsoft.com>.

## Code of Conduct

This project has adopted the [Microsoft Open Source Code of Conduct](https://opensource.microsoft.com/codeofconduct/). For more information, see the [Code of Conduct FAQ](https://opensource.microsoft.com/codeofconduct/faq/) or contact [opencode@microsoft.com](mailto:opencode@microsoft.com).
