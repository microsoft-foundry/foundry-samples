// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.

using Azure.AI.Projects;
using Azure.AI.Projects.Agents;
using Azure.Identity;
using OpenAI.Realtime;
using System.Collections.Concurrent;
using System.Diagnostics;

string projectEndpoint = RequiredEnvironmentVariable("FOUNDRY_PROJECT_ENDPOINT");
string model = RequiredEnvironmentVariable("FOUNDRY_VOICE_AGENT_MODEL");

Environment.SetEnvironmentVariable("AZURE_EXPERIMENTAL_ENABLE_GENAI_TRACING", "true");
Environment.SetEnvironmentVariable("OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT", "false");

string[] spanNames = ["voice_agents.realtime.connect", "voice_agents.realtime.session", "invoke_agent"];
ConcurrentDictionary<string, ActivityTraceId> traceIds = new();
using ActivityListener listener = new()
{
    ShouldListenTo = source => source.Name == "Azure.AI.Projects.ProjectsRealtimeClient",
    Sample = (ref ActivityCreationOptions<ActivityContext> _) => ActivitySamplingResult.AllData,
    ActivityStopped = activity =>
    {
        if (spanNames.Contains(activity.OperationName))
        {
            traceIds[activity.OperationName] = activity.TraceId;
        }
    },
};
ActivitySource.AddActivityListener(listener);

AIProjectClient projectClient = new(new Uri(projectEndpoint), new DefaultAzureCredential());
AgentAdministrationClient agents = projectClient.AgentAdministrationClient;
string agentName = $"trace-{Guid.NewGuid():N}";
VoiceAgentDefinition definition = new()
{
    ModelType = VoiceModelType.SelfDeployed,
    Model = model,
    Instructions = "Answer in at most one sentence.",
};
definition.OutputModalities.Add(VoiceOutputModality.Text);

using CancellationTokenSource timeout = new(TimeSpan.FromMinutes(2));
CancellationToken cancellationToken = timeout.Token;
await agents.CreateAgentVersionAsync(agentName, new ProjectsAgentVersionCreationOptions(definition), cancellationToken: cancellationToken);

bool traceVerified = false;
try
{
    using (RealtimeSessionClient session = await projectClient.ProjectsRealtimeClient.StartSessionAsync(
        agentName,
        intent: null,
        options: new ProjectsRealtimeSessionClientOptions { QueryString = "store=false" },
        cancellationToken: cancellationToken))
    {
        await session.AddItemAsync(RealtimeItem.CreateUserMessageItem("Say hello in one short sentence."), cancellationToken);
        await session.StartResponseAsync(cancellationToken);
        await VerifyTextTurnAsync(session, cancellationToken);
    }

    // Dispose the session before checking spans: the session span ends on disposal.
    if (!spanNames.All(traceIds.ContainsKey) || traceIds.Values.Distinct().Count() != 1)
    {
        throw new InvalidOperationException("Expected connection, session, and response spans in one realtime trace.");
    }

    foreach (string name in spanNames)
    {
        Console.WriteLine($"{name}: {traceIds[name]}");
    }
    traceVerified = true;
}
finally
{
    using CancellationTokenSource cleanup = new(TimeSpan.FromSeconds(30));
    await AwaitDeletionAsync(agents.DeleteAgentAsync(agentName, cancellationToken: cleanup.Token), agentName, traceVerified);
}

static async Task VerifyTextTurnAsync(RealtimeSessionClient session, CancellationToken cancellationToken)
{
    bool receivedText = false;
    await foreach (RealtimeServerUpdate update in session.ReceiveUpdatesAsync(cancellationToken))
    {
        switch (update)
        {
            case RealtimeServerUpdateResponseOutputTextDelta text:
                receivedText |= !string.IsNullOrWhiteSpace(text.Delta);
                break;
            case RealtimeServerUpdateResponseDone done:
                if (done.Response.Status != RealtimeResponseStatus.Completed || !receivedText)
                {
                    throw new InvalidOperationException($"No completed text turn. Response status: {done.Response.Status}.");
                }
                return;
            case RealtimeServerUpdateError error:
                throw new InvalidOperationException($"Realtime error: {error.Error.Message}");
        }
    }

    throw new InvalidOperationException("The realtime stream ended before the text turn completed.");
}

static async Task AwaitDeletionAsync(Task deletion, string agentName, bool traceVerified)
{
    // Report cleanup failures without replacing an exception from the sample.
    await deletion.ConfigureAwait(traceVerified ? ConfigureAwaitOptions.None : ConfigureAwaitOptions.SuppressThrowing);
    if (deletion.IsCompletedSuccessfully)
    {
        Console.WriteLine("Deleted the temporary realtime agent.");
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
