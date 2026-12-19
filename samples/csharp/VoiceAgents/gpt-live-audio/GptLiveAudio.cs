// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.

using Azure.AI.Projects;
using Azure.AI.Projects.Agents;
using Azure.Identity;

const int ReplyWindowSeconds = 8;

string projectEndpoint = RequiredEnvironmentVariable("FOUNDRY_PROJECT_ENDPOINT");
string liveModel = RequiredEnvironmentVariable("FOUNDRY_VOICE_LIVE_MODEL");
string inputPath = Environment.GetEnvironmentVariable("FOUNDRY_VOICE_AGENT_AUDIO_INPUT_FILE")
    ?? Path.Combine(AppContext.BaseDirectory, "assets", "input.pcm");
string outputPath = Environment.GetEnvironmentVariable("FOUNDRY_VOICE_AGENT_AUDIO_OUTPUT_FILE")
    ?? Path.Combine(AppContext.BaseDirectory, "output.wav");
byte[] speech = LivePcmAudio.ReadSpeech(inputPath);
if (File.Exists(outputPath))
{
    throw new IOException("The audio output already exists. Choose a new output path.");
}

AIProjectClient projectClient = new(new Uri(projectEndpoint), new DefaultAzureCredential());
AgentAdministrationClient agents = projectClient.AgentAdministrationClient;
string agentName = $"live-audio-{Guid.NewGuid():N}"[..40];
VoiceAgentLiveDefinition definition = new(liveModel)
{
    Instructions = "Answer the speaker in one short spoken sentence.",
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
    int audioEvents;
    using (ProjectsLiveSessionClient session = await projectClient.ProjectsLiveClient.StartSessionAsync(
        agentName,
        new ProjectsLiveSessionClientOptions { AgentVersion = version.Version, Store = false },
        timeout.Token))
    {
        audioEvents = await LivePcmAudio.CaptureAsync(session, speech, recording, ReplyWindowSeconds, timeout.Token);
    }

    byte[] reply = recording.ToArray();
    if (!LivePcmAudio.HasAudibleAudio(reply))
    {
        throw new InvalidOperationException("GPT Live returned no audible reply audio.");
    }

    LivePcmAudio.WriteWav(outputPath, reply);
    Console.WriteLine($"Speech sent: {speech.Length} PCM bytes.");
    Console.WriteLine($"Reply received: {reply.Length} PCM bytes across {audioEvents} audio delta events.");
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

static string RequiredEnvironmentVariable(string name) =>
    Environment.GetEnvironmentVariable(name)?.Trim() is { Length: > 0 } value
        ? value
        : throw new InvalidOperationException($"Set {name} before running this sample.");
