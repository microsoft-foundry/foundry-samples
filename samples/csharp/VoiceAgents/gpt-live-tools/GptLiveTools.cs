// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.

using Azure.AI.Projects;
using Azure.AI.Projects.Agents;
using Azure.Identity;
using System.Text;

const int ReplyWindowSeconds = 18;
const int MaximumDelegations = 3;
const string ResultMarker = "violet compass";

string projectEndpoint = RequiredEnvironmentVariable("FOUNDRY_PROJECT_ENDPOINT");
string liveModel = RequiredEnvironmentVariable("FOUNDRY_VOICE_LIVE_MODEL");
string inputPath = Environment.GetEnvironmentVariable("FOUNDRY_VOICE_AGENT_AUDIO_INPUT_FILE")
    ?? Path.Combine(AppContext.BaseDirectory, "assets", "request.pcm");
string outputPath = Environment.GetEnvironmentVariable("FOUNDRY_VOICE_AGENT_AUDIO_OUTPUT_FILE")
    ?? Path.Combine(AppContext.BaseDirectory, "output.wav");
byte[] speech = LivePcmAudio.ReadSpeech(inputPath);
if (File.Exists(outputPath))
{
    throw new IOException("The audio output already exists. Choose a new output path.");
}

AIProjectClient projectClient = new(new Uri(projectEndpoint), new DefaultAzureCredential());
AgentAdministrationClient agents = projectClient.AgentAdministrationClient;
string agentName = $"live-tools-{Guid.NewGuid():N}"[..40];
VoiceAgentLiveDefinition definition = new(liveModel)
{
    Instructions = "This is a demo forecast hotline. Delegate the spoken request to the configured client for a demo forecast. "
        + "Do not offer your own answer. After the client returns commentary, speak the entire result verbatim, including the verification phrase.",
    Delegation = new VoiceAgentLiveClientDelegation(),
    Audio = new LiveInitialSessionAudioParam
    {
        Format = new LiveSessionAudioFormatPCMParam(LiveSessionAudioFormatPCMParamRate._24000),
    },
};

using CancellationTokenSource timeout = new(TimeSpan.FromMinutes(2));
ProjectsAgentVersion version = await agents.CreateAgentVersionAsync(
    agentName,
    new ProjectsAgentVersionCreationOptions(definition),
    foundryFeatures: "VoiceAgents=V1Preview",
    cancellationToken: timeout.Token);

bool captureCompleted = false;
try
{
    using MemoryStream recording = new();
    StringBuilder spokenReply = new();
    HashSet<string> handledDelegations = new(StringComparer.Ordinal);
    HashSet<string> pendingResults = new(StringComparer.Ordinal);
    int firstReplyByte = 0;
    int audioEvents;

    using (ProjectsLiveSessionClient session = await projectClient.ProjectsLiveClient.StartSessionAsync(
        agentName,
        new ProjectsLiveSessionClientOptions { AgentVersion = version.Version, Store = false },
        timeout.Token))
    {
        if (session.SessionStarted.Session.Delegation is not VoiceAgentLiveClientDelegation)
        {
            throw new InvalidOperationException("GPT Live did not start with client delegation.");
        }

        audioEvents = await LivePcmAudio.CaptureAsync(
            session, speech, recording, ReplyWindowSeconds, timeout.Token, HandleLiveEventAsync);

        async Task HandleLiveEventAsync(LiveServerEvent update, CancellationToken cancellationToken)
        {
            switch (update)
            {
                case LiveServerEventLiveDelegationCreated created:
                    VoiceAgentLiveDelegationItem delegation = created.Delegation;
                    if (delegation.Target != VoiceAgentLiveDelegationTarget.Client ||
                        string.IsNullOrWhiteSpace(delegation.Id))
                    {
                        throw new InvalidOperationException("Expected an identified delegation owned by this client.");
                    }
                    if (handledDelegations.Contains(delegation.Id))
                    {
                        break;
                    }
                    if (handledDelegations.Count >= MaximumDelegations)
                    {
                        throw new InvalidOperationException($"The tool request limit ({MaximumDelegations}) was exceeded.");
                    }

                    if (handledDelegations.Count == 0)
                    {
                        firstReplyByte = (int)recording.Length;
                    }
                    handledDelegations.Add(delegation.Id);
                    string resultEventId = $"demo-weather-result-{handledDelegations.Count}";
                    pendingResults.Add(resultEventId);
                    string result = GetDemoWeather();
                    await session.SendEventAsync(
                        new LiveClientEventLiveCommentaryAppendParam(delegation.Id, result) { EventId = resultEventId },
                        cancellationToken);
                    Console.WriteLine("Invoked GetDemoWeather for the Live delegation and submitted its result.");
                    break;

                case LiveServerEventLiveCommentaryAppended acknowledged
                    when acknowledged.ClientEventId is { } clientEventId:
                    pendingResults.Remove(clientEventId);
                    break;

                case LiveServerEventLiveOutputTranscriptDelta transcript when handledDelegations.Count > 0:
                    spokenReply.Append(transcript.Delta);
                    break;
            }
        }
    }

    if (handledDelegations.Count == 0)
    {
        throw new InvalidOperationException("GPT Live did not delegate the spoken request to the local tool.");
    }
    if (pendingResults.Count != 0)
    {
        throw new InvalidOperationException("GPT Live did not acknowledge every correlated local tool result.");
    }

    byte[] reply = recording.ToArray();
    if (!LivePcmAudio.HasAudibleAudio(reply.AsSpan(firstReplyByte)) ||
        !spokenReply.ToString().Contains(ResultMarker, StringComparison.OrdinalIgnoreCase))
    {
        throw new InvalidOperationException("No audible reply with the tool's verification phrase was captured.");
    }

    LivePcmAudio.WriteWav(outputPath, reply);
    Console.WriteLine("Correlated tool result accepted. Verified its phrase in the spoken reply transcript.");
    Console.WriteLine($"Speech sent: {speech.Length} PCM bytes. Reply received: {reply.Length} PCM bytes across {audioEvents} audio delta events.");
    Console.WriteLine($"Confirmed session.closed. Saved reply audio to {outputPath}");
    captureCompleted = true;
}
finally
{
    using CancellationTokenSource cleanup = new(TimeSpan.FromSeconds(30));
    Task deletion = agents.DeleteAgentAsync(agentName, cancellationToken: cleanup.Token);
    // Cleanup must not replace a pending capture error.
    await deletion.ConfigureAwait(captureCompleted ? ConfigureAwaitOptions.None : ConfigureAwaitOptions.SuppressThrowing);
    if (deletion.IsCompletedSuccessfully)
    {
        Console.WriteLine("Deleted the temporary GPT Live agent.");
    }
    else
    {
        string reason = deletion.Exception?.GetBaseException().GetType().Name ?? "canceled";
        Console.Error.WriteLine($"Could not delete temporary agent '{agentName}': {reason}.");
    }
}

static string GetDemoWeather() => $"The demo forecast is sunny. The verification phrase is {ResultMarker}.";

static string RequiredEnvironmentVariable(string name) =>
    Environment.GetEnvironmentVariable(name)?.Trim() is { Length: > 0 } value
        ? value
        : throw new InvalidOperationException($"Set {name} before running this sample.");
