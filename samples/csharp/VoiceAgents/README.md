---
page_type: sample
languages:
- csharp
products:
- ai-services
- azure
description: Microsoft Foundry Voice Agents samples in C#, covering agent management, realtime streaming and tracing, GPT Live, and telephony inspection.
---

# 🎙️ Voice Agents C# Samples

These samples use [`Azure.AI.Projects` 3.1.0](https://www.nuget.org/packages/Azure.AI.Projects/3.1.0) and [`Azure.AI.Projects.Agents` 3.1.0](https://www.nuget.org/packages/Azure.AI.Projects.Agents/3.1.0) to work with Microsoft Foundry **Voice Agents**. Core Realtime management, conversations, and non-SIP telephony are generally available. Native GPT Live still requires the `VoiceAgents=V1Preview` opt-in when creating an agent definition.

The streaming samples use [`OpenAI` 2.15.0](https://www.nuget.org/packages/OpenAI/2.15.0) with `ProjectsRealtimeSessionClient`, which extends `OpenAI.Realtime.RealtimeSessionClient` and connects to the Foundry voice-agent endpoint. Its .NET client and event types still require the `AAIP002` and `OPENAI002` experimental opt-ins. GPT Live uses `ProjectsLiveSessionClient` with a separate session protocol.

## Samples

| Sample | Description |
| --- | --- |
| [`configure-voice-agent`](./configure-voice-agent) | Create a self-deployed voice agent definition with a greeting and disabled conversation storage, then retrieve and delete it. |
| [`generate-voice-agent`](./generate-voice-agent) | Generate a managed voice agent from a natural-language goal and inspect its generated definition. |
| [`manage-voice-agent`](./manage-voice-agent) | Full agent management lifecycle: create, read, update via new versions, list recent agents, inspect version history, enable/disable, and delete. |
| [`realtime-audio`](./realtime-audio) | Stream raw PCM16 audio to a voice agent over a realtime connection and save the streamed audio response. |
| [`realtime-image-input`](./realtime-image-input) | Send one text-and-image turn to an existing voice agent and validate the response lifecycle. |
| [`realtime-text-and-tools`](./realtime-text-and-tools) | Send text to a voice agent, stream its text/audio response, and handle a local function tool call. |
| [`voice-agent-conversations`](./voice-agent-conversations) | Inspect a stored voice agent conversation - its items and model responses - through the Conversation REST API. |
| [`telephony-inspection`](./telephony-inspection) | Read-only inspection of a voice agent's telephony bindings, transfer targets, and call history. |
| [`gpt-live-text`](./gpt-live-text) | Delegate a typed turn to a Responses model in a native GPT Live session (preview). |
| [`gpt-live-audio`](./gpt-live-audio) | Stream recorded speech into a native GPT Live session and save the audible reply as WAV (preview). |
| [`gpt-live-tools`](./gpt-live-tools) | Turn a spoken request into client-owned delegation, run a local tool, and hear GPT Live speak the result (preview). |
| [`realtime-tracing`](./realtime-tracing) | Verify that the Realtime SDK emits correlated connection, session, and response spans without recording message content. |

## Prerequisites

- [.NET 8 SDK](https://dotnet.microsoft.com/download) or later
- An Azure subscription with a [Microsoft Foundry](https://ai.azure.com) project that has Voice Agents enabled, and a realtime/cascaded voice model deployment (for example `gpt-realtime`)
- Sign in with the Azure CLI so [`DefaultAzureCredential`](https://www.nuget.org/packages/Azure.Identity) can authenticate: `az login`
- Your identity needs the **Azure AI User** role (or equivalent) on the Foundry project

## Running a sample

Each sample is self-contained. From a sample's folder:

```bash
cp .env-template .env   # then fill in your values, and set them as environment variables
dotnet run
```

Every sample reads its configuration from environment variables (see each sample's `.env-template`); `dotnet run` does not load a `.env` file automatically, so export the values from it into your shell first (for example `Get-Content .env | ForEach-Object { if ($_ -match '^([^=]+)="?([^"]*)"?$') { Set-Item "Env:$($Matches[1])" $Matches[2] } }` in PowerShell, or `set -a; source .env; set +a` in bash).

For `realtime-image-input`, use an existing voice agent with a model deployment that supports realtime image input. Run `dotnet run -- --self-test` from that sample's folder to validate the image command locally without signing in.

For `gpt-live-text`, set `FOUNDRY_VOICE_LIVE_MODEL` to a GPT Live deployment and `FOUNDRY_MODEL_NAME` to a Responses-compatible deployment in the project. A successful run prints a backend text reply and confirms `session.closed`. It does not use a microphone or store the conversation.

For `gpt-live-audio`, set `FOUNDRY_VOICE_LIVE_MODEL` to a GPT Live deployment. It streams the same recorded speech fixture as `realtime-audio` by default, or accepts up to 30 seconds of raw PCM16 little-endian, mono, 24-kHz speech via `FOUNDRY_VOICE_AGENT_AUDIO_INPUT_FILE`. It needs no microphone, speaker, or Responses deployment. The sample sends silence for eight seconds after the recording while it collects reply audio. That capture window can cut off longer replies; it is not a speech-completion signal. A successful run reports audio bytes and delta events, confirms `session.closed`, and saves non-silent audio to a new WAV file. Choose a new `FOUNDRY_VOICE_AGENT_AUDIO_OUTPUT_FILE` or remove the previous output before rerunning.

`gpt-live-tools` uses the same audio settings and includes a synthetic spoken question: "What is the demo forecast from the local weather tool?" When GPT Live delegates the request to the client, the app runs a local demo tool (no weather API), sends its result as commentary with the delegation ID, and waits for the matching acknowledgement. It sends 18 seconds of silence after the input to give GPT Live time to speak the result. A successful run requires audible PCM and the tool's verification phrase in the spoken transcript. Native client delegation is separate from Realtime or Responses function-call events.

For `realtime-tracing`, set `FOUNDRY_VOICE_AGENT_MODEL` to a Realtime deployment. A successful run prints three span names with the same trace ID. It uses a local .NET listener, so no telemetry exporter or Application Insights resource is required. The GPT Live and tracing samples attempt to delete their temporary agent even if the run fails, and report cleanup failures separately from an earlier error.

For `telephony-inspection`, use an existing agent with bindings and call history to see populated results. The sample lists and reads existing data; it does not place calls.

## Learn more

- [`Azure.AI.Projects` on NuGet](https://www.nuget.org/packages/Azure.AI.Projects)
- [`Azure.AI.Projects.Agents` on NuGet](https://www.nuget.org/packages/Azure.AI.Projects.Agents)
- [Azure SDK for JS - ai-projects voice agent samples](../../javascript/voice-agents) (the JavaScript/TypeScript equivalents of these samples, including a browser-based console)
