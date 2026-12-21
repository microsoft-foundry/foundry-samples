---
name: update-foundry-voice-agent-samples-typescript
description: Update, type-check, and live-test the TypeScript Voice Agents samples in microsoft-foundry/foundry-samples after approval of the Foundry npm package version.
disable-model-invocation: true
---

# Update the TypeScript Voice Agents samples

Work from `samples/typescript/voice-agents` in a local checkout of `microsoft-foundry/foundry-samples`. These are Node.js TypeScript ports of the JavaScript examples. Use that directory's `README.md` for project setup. Do not change SDK source or update other language samples without approval.

## 1. Discover versions and wait for approval

- Inventory `package.json`, `package-lock.json`, and `tsconfig.json` files. Use `npm view @azure/ai-projects dist-tags versions --json` and the tagged SDK API declarations to find the latest stable and prerelease versions. Verify the recommended release's Node engines, ESM exports, and public types against the sample toolchain, including any required Foundry preview features.
- Send a dated proposal listing current pins, latest stable and prerelease versions, the exact recommended package set, and source links. Explain compatibility and unresolved gaps. Keep unrelated compiler and runtime dependencies unchanged unless the package requires a separately approved change.
- **Wait for explicit approval of the exact package set before editing samples, installing the proposed packages, or running live tests.** Get approval again if the package set needs to change.

## 2. Update the typed Node.js samples

- Use a local topic branch and preserve unrelated changes. In every affected project, update the pin and lockfile via `npm install --save-exact "@azure/ai-projects@<approved-version>"`. Compare the old and approved public APIs, update all affected callers, and add focused examples for distinct new behaviors not already covered.
- Use public types and narrow realtime events by their discriminant; do not use `any` or loosen TypeScript settings to bypass a breaking API change. Preserve behavior relative to the matching JavaScript samples, but do not change them implicitly. Update the README index, configuration, expected results, and cleanup. Do not add `sample.yaml`.

## 3. Verify the compiled and live behavior

- Run `npm ci`, `npm ls @azure/ai-projects`, and `npm run build` in every affected project. Run `npm test` where defined. The `tsx` runner used by `npm start` alone does not establish type correctness.
- Run each changed or new example with `npm start` using its documented `.env` setup, an authorized nonproduction project, and the required model and fixtures. Verify the actual outcome: completed realtime response, nonempty audio, correlated tool result, or expected conversation readback as applicable. Verify cleanup of run-owned resources and get separate permission for calls or external changes.
- The Vite apps are written in TypeScript but live in the JavaScript sample area. For browser-facing SDK changes, use the `update-foundry-voice-agent-samples-javascript` skill as a reference for a matching-version real-browser run if the user approves that scope. Do not add duplicate browser apps or count a Node.js run as browser coverage.
- Record each command, expected and observed result, and pass/fail/blocked status. Rerun fixes and report unresolved prerequisites or coverage gaps. Never log credentials, signed URLs, or raw audio.

## 4. Leave the changes for review

Review the diff and remove generated test output. Report the exact packages, feature coverage, build and live results, and any blockers. Leave the changes uncommitted on the local branch; do not commit, push, or open a pull request.
