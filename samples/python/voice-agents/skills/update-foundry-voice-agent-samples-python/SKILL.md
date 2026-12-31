---
name: update-foundry-voice-agent-samples-python
description: Update and live-test the Python Voice Agents samples in microsoft-foundry/foundry-samples after approval of the azure-ai-projects voice extra and any required package changes.
disable-model-invocation: true
---

# Update the Python Voice Agents samples

Work from `samples/python/voice-agents` in a local checkout of `microsoft-foundry/foundry-samples`. Use that directory's `README.md` for scenario and fixture setup. Do not change SDK source or other language samples.

## 1. Discover versions and wait for approval

- Read `requirements.txt` and the sample imports. Check [PyPI](https://pypi.org/project/azure-ai-projects/) and the tagged Azure SDK for Python release for `azure-ai-projects`, including `Requires-Python` and dependencies activated by the `[voice]` extra. Do not drop the extra or separately pin its dependencies without a reason.
- The azd-managed GPT Live example (see `gpt-live/README.md` in the sample area) has its own manifest and uses the OpenAI realtime client. Include it only if the requested update affects its own dependencies and the user approves that scope.
- Send a dated proposal listing current, latest stable, latest prerelease, and exact recommended versions with source links. Explain version constraints, separate Realtime and Native GPT Live API or preview changes, and what remains unverified.
- **Wait for explicit approval of the exact package set before editing samples, installing the proposed packages, or running live tests.** Get approval again if the set needs to change.

## 2. Update the direct SDK samples and add missing scenarios

- Use a local topic branch and preserve unrelated changes. Update the exact `azure-ai-projects[voice]` pin and all affected samples. Compare released API surfaces to find newly supported scenarios; extend the closest existing script or add a focused runnable example for a distinct capability.
- Keep sync and async paths aligned where both exist. Do not mix Realtime and Native GPT Live events or storage APIs: Live waits for service-owned `session.started` and checks `session.closed`. Apply preview options only where the approved release requires them. Follow the nested `gpt-live` instructions if that example is in scope. Update the README's sample list, configuration, expected results, and cleanup as needed. Do not add `sample.yaml`.

## 3. Verify the approved version end to end

- In a clean virtual environment run `python -m pip install -r requirements.txt`, `python -m pip show azure-ai-projects`, and `python -m pip check`. Run `python -m compileall -q -l .` and `python voice_agent_realtime_image_conversation.py --self-test` from the sample root. Validate any in-scope azd client separately with its documented dependencies and tests.
- Run every changed or new example with an authorized nonproduction project and its documented deployment and fixture. Exercise both sync and async behavior. Use the documented `--audio-file` and `--output-audio` options for device-free PCM16 mono 24-kHz WAV runs. Verify nonempty audio separately from response completion; check tool and delegation correlation or persisted transcript/audio where applicable. Use the hardware path when testing microphone behavior.
- For telephony, verify prerequisites and obtain separate permission before using any flag that places, schedules, transfers, or ends calls. Use synthetic inputs and clean up only run-owned resources. Record each command, expected and observed result, and pass/fail/blocked status. Rerun fixes and report missing prerequisites or feature access; offline checks are not live E2E. Never log credentials, signed URLs, or raw audio.

## 4. Leave the changes for review

Review the diff and remove generated test output. Report the exact packages, feature coverage, live results, and remaining blockers. Leave the changes uncommitted on the local branch; do not commit, push, or open a pull request.
