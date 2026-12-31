---
name: update-foundry-voice-agent-samples-java
description: Update and live-test the Java Voice Agents samples in microsoft-foundry/foundry-samples with the user-approved Azure AI Agents Maven release.
disable-model-invocation: true
---

# Update the Java Voice Agents samples

Work from `samples/java/voice-agents` in a local checkout of `microsoft-foundry/foundry-samples`. The `README.md` there lists the runnable Maven classes and their fixtures. Do not change SDK source or other language samples.

## 1. Discover versions and wait for approval

- Read `pom.xml` and check [Maven Central](https://central.sonatype.com/artifact/com.azure/azure-ai-agents) for `com.azure:azure-ai-agents`. Compare the release POM and tagged Azure SDK for Java API with the sample JDK and Maven compiler target. Identify separately required artifacts only if the released signatures or dependencies require them; do not add a Projects package by analogy with .NET.
- Send a dated proposal listing the current, latest stable, latest prerelease, and exact recommended versions with source links. Explain compatibility, any JDK or preview requirement, and what remains unverified.
- **Wait for explicit approval of the exact package set before editing samples, resolving the proposed dependencies, or running live tests.** Get approval again if you need a different version or another direct dependency.

## 2. Update the Maven project and add missing scenarios

- Use a local topic branch and preserve unrelated changes. Map release API changes and newly supported behaviors to the existing classes, update the POM and all affected callers, and add a runnable class only for a distinct new capability. Keep classes under `com.azure.ai.agents.voice` and reuse the existing sample utilities where applicable.
- Use the typed Agents APIs. Preserve equivalent sync and async behavior where both APIs exist and keep async work bounded so the sample does not exit before updates are processed. Update the README class list, prerequisites, expected results, and cleanup. Do not add `sample.yaml`.

## 3. Verify the approved release end to end

- Run `mvn --batch-mode dependency:tree` to verify the resolved artifacts and `mvn --batch-mode compile` to build the shared module. Run the image sample's offline `--self-test` through `exec:java` with `-Dexec.args=--self-test` when applicable.
- Configure `FOUNDRY_PROJECT_ENDPOINT`, deployments, and sample-specific fixtures in an authorized nonproduction project. For each changed or new runnable class use `mvn --batch-mode exec:java "-Dexec.mainClass=com.azure.ai.agents.voice.<SampleClass>"`. Exercise the sync and async paths separately. Verify the actual lifecycle or completed realtime turn; for the audio class confirm microphone input and speaker output, and for readback use a test conversation with persistence enabled and verify transcript or audio content. Do not count a text-only run as microphone coverage.
- Verify cleanup of sample-owned resources. Record each command, expected and observed result, and pass/fail/blocked status. Rerun fixes and call out missing audio devices, project setup, or feature availability. Never log credentials, signed URLs, or raw audio. Get separate consent before placing calls or changing external systems.

## 4. Leave the changes for review

Review the diff and remove generated test output. Report the approved packages, feature coverage, live results, and remaining blockers. Leave the changes uncommitted on the local branch; do not commit, push, or open a pull request.
