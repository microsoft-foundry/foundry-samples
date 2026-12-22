---
name: update-foundry-voice-agent-samples-dotnet
description: Update and live-test the C# Voice Agents samples in microsoft-foundry/foundry-samples after the user approves a compatible set of Foundry and OpenAI NuGet packages.
disable-model-invocation: true
---

# Update the C# Voice Agents samples

Work from `samples/csharp/VoiceAgents` in a local checkout of `microsoft-foundry/foundry-samples`. The `README.md` there lists the standalone projects and their configuration. Do not change SDK source or other language samples.

## 1. Discover versions and wait for approval

- Inventory all `.csproj` package references and target frameworks. Check NuGet for [`Azure.AI.Projects`](https://www.nuget.org/packages/Azure.AI.Projects), [`Azure.AI.Projects.Agents`](https://www.nuget.org/packages/Azure.AI.Projects.Agents), and [`OpenAI`](https://www.nuget.org/packages/OpenAI) where used directly or needed by realtime. Check the tagged SDK API and NuGet dependency ranges for the proposed versions and the sample target frameworks. Projects supplies the project client, Agents supplies the Voice Agents surface, and the realtime client uses OpenAI command and event types. Do not assume that the latest version of each package works with the others, or update Azure Identity unless required.
- Send a dated proposal listing the current, latest stable, latest prerelease, and exact recommended version of each relevant package, with source links. Explain compatibility, any required preview or framework change, and what remains unverified.
- **Wait for explicit approval of the exact package set before editing samples, restoring the proposed packages, or running live tests.** Get approval again if compatibility requires changing the set.

## 2. Update projects and add missing scenarios

- Use a local topic branch and preserve unrelated changes. Compare the old and approved API surfaces. Map changes and newly supported behaviors to existing projects, then update every affected `.csproj`, lockfile if present, and call site. Add a standalone console project only for a distinct capability not covered elsewhere.
- Use typed public .NET request, response, and realtime event types where available. Do not hide breakages with blanket experimental warning suppressions. Follow the existing `.env-template` and configuration patterns. Update the README sample index, run instructions, expected results, and cleanup for changed or new examples. Do not add `sample.yaml`.

## 3. Verify the approved set end to end

- In each affected project, run `dotnet restore`, `dotnet list package --include-transitive`, and `dotnet build --no-restore`. Check that NuGet resolved the approved set without version conflicts. Run any documented offline checks, such as `dotnet run --no-build -- --self-test` in `realtime-image-input`.
- Export the documented environment variables from `.env-template` values; `dotnet run` does not load `.env` automatically. Using an authorized nonproduction Foundry project with the required models, run each changed or new sample with `dotnet run --no-build`. Check actual CRUD or readback results, completed realtime responses, matched tool calls and results, and nonempty output for a spoken PCM16 24-kHz mono fixture, as applicable. Keep telephony inspection read-only unless separately authorized.
- Verify cleanup of sample-owned resources. Record the command, expected and observed result, and pass/fail/blocked status for each sample. Rerun fixes; surface unresolved prerequisites or service limitations. Never log credentials, signed URLs, or raw audio. Local checks do not count as live passes.

## 4. Leave the changes for review

Review the diff and remove generated test output. Report the approved package set, feature coverage, live results, and remaining blockers. Leave the changes uncommitted on the local branch; do not commit, push, or open a pull request.
