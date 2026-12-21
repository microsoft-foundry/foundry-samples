---
name: update-foundry-voice-agent-samples-javascript
description: Refresh the JavaScript Voice Agents samples in microsoft-foundry/foundry-samples against an approved npm release and verify both Node.js and real-browser workflows.
disable-model-invocation: true
---

# Update the JavaScript Voice Agents samples

Work from `samples/javascript/voice-agents` in a local checkout of `microsoft-foundry/foundry-samples`. Include the Node.js examples and both Vite apps listed in that directory's `README.md`, even though the browser clients are written in TypeScript. Do not change SDK source or the separate TypeScript sample area.

## 1. Discover versions and wait for approval

- Inventory each `package.json` and `package-lock.json`. Use `npm view @azure/ai-projects dist-tags versions --json` and the tagged Azure SDK for JavaScript source to find the latest stable and prerelease versions. Verify the recommended release's Node.js engines, browser exports, and browser realtime/Live APIs; a working Node entry point does not prove browser compatibility. Check any required feature opt-ins.
- Send a dated proposal listing current pins, latest stable and prerelease versions, the exact recommended package set, and source links. Explain compatibility or unresolved gaps and do not propose unrelated dependency upgrades.
- **Wait for explicit approval of the exact package set before editing samples, installing the proposed packages, or running live tests.** Get approval again if the package set needs to change.

## 2. Update the Node.js and browser projects

- Use a local topic branch and preserve unrelated changes. In each affected project, update the exact pin and lockfile via `npm install --save-exact "@azure/ai-projects@<approved-version>"`. Map API changes and newly available features to existing examples, update all affected callers, and add focused examples for distinct uncovered scenarios.
- Keep the local Azure CLI token bridge local to the browser dev servers. Do not add secrets to client-side environment variables or logs. Preserve supported Realtime and GPT Live session behavior and use only preview options required by the approved release. Update the README sample list, `.env-template` settings, verification steps, and cleanup as needed. Do not add `sample.yaml`.

## 3. Verify Node.js and both browser apps end to end

- In every affected folder, run `npm ci` and `npm ls @azure/ai-projects`. For Node examples, run `node --check app.js` and `npm test` where defined, then run each changed or new example with `npm start` against an authorized nonproduction Foundry project. Verify the scenario outcome: completed response, actual audio output, matching tool call/result, or persisted item as appropriate.
- For **both `browser-voice-console` and `browser-gpt-live`**, run `npm run build` and `npm run dev -- --host 127.0.0.1` with the approved package. Open the printed URL in a real browser. Configure a test-owned console agent and the GPT Live deployment and Responses delegation model for typed GPT Live turns. Connect, send a typed turn, allow microphone access, and send a spoken turn with synthetic speech, using a test input device if needed. Verify real service replies in the UI and nonempty audio reaches playback. Disconnect, verify session closure and temporary agent cleanup, and stop the dev servers. Do not expose the token bridge beyond loopback.
- Record the command or browser steps, expected and observed behavior, and pass/fail/blocked status for each sample and browser flow. A Vite build, Node run, mocked service, or transcript alone does not prove browser audio works. Get separate consent for live phone calls or external actions. A realtime response alone does not validate telephony soundscape playback.

## 4. Leave the changes for review

Review the diff and remove generated test output. Report the exact packages, coverage, separate Node and browser results, and any blockers. Leave the changes uncommitted on the local branch; do not commit, push, or open a pull request.
