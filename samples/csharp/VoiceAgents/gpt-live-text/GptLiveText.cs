// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.

using Azure.AI.Projects;
using Azure.AI.Projects.Agents;
using Azure.Identity;
using OpenAI.Responses;
using System.Text;
using System.Text.Json;

string projectEndpoint = RequiredEnvironmentVariable("FOUNDRY_PROJECT_ENDPOINT");
string liveModel = RequiredEnvironmentVariable("FOUNDRY_VOICE_LIVE_MODEL");
string responsesModel = RequiredEnvironmentVariable("FOUNDRY_MODEL_NAME");

AIProjectClient projectClient = new(new Uri(projectEndpoint), new DefaultAzureCredential());
AgentAdministrationClient agents = projectClient.AgentAdministrationClient;
string agentName = $"live-{Guid.NewGuid():N}";
VoiceAgentLiveDefinition definition = new(liveModel)
{
    Instructions = "Use the Responses backend to answer text questions.",
    Delegation = new VoiceAgentLiveResponsesDelegation(new LiveResponsesDelegationSettingsInputParam(responsesModel)
    {
        Instructions = "Answer with one short sentence.",
    }),
};

using CancellationTokenSource timeout = new(TimeSpan.FromMinutes(2));
CancellationToken cancellationToken = timeout.Token;
ProjectsAgentVersion version = await agents.CreateAgentVersionAsync(
    agentName,
    new ProjectsAgentVersionCreationOptions(definition),
    foundryFeatures: "VoiceAgents=V1Preview",
    cancellationToken: cancellationToken);

bool turnCompleted = false;
try
{
    using (ProjectsLiveSessionClient session = await projectClient.ProjectsLiveClient.StartSessionAsync(
        agentName,
        new ProjectsLiveSessionClientOptions { AgentVersion = version.Version, Store = false },
        cancellationToken))
    {
        // Foundry sends session.started before StartSessionAsync returns.
        await session.SendEventAsync(
            new LiveClientEventLiveResponseItemCreateParam(ResponseItem.CreateUserMessageItem("Name one planet in our solar system.")),
            cancellationToken);
        await session.SendEventAsync(new LiveClientEventLiveResponseCreateParam(), cancellationToken);

        string reply = await ReadReplyAsync(session, cancellationToken);
        Console.WriteLine($"Responses backend: {reply}");
        await session.CloseAsync(cancellationToken);
        Console.WriteLine("Confirmed session.closed.");
    }
    turnCompleted = true;
}
finally
{
    using CancellationTokenSource cleanup = new(TimeSpan.FromSeconds(30));
    await AwaitDeletionAsync(agents.DeleteAgentAsync(agentName, cancellationToken: cleanup.Token), agentName, turnCompleted);
}

static async Task<string> ReadReplyAsync(ProjectsLiveSessionClient session, CancellationToken cancellationToken)
{
    StringBuilder reply = new();
    await foreach (LiveServerEvent update in session.ReceiveEventsAsync(cancellationToken))
    {
        switch (update)
        {
            case LiveServerEventLiveErrorEvent error:
                throw new InvalidOperationException($"Live error: {error.Error.Message}");
            case LiveServerEventLiveSessionClosed:
                throw new InvalidOperationException("The Live session closed before the text turn completed.");
            case LiveServerEventLiveResponseEvent response:
                string eventType = ReadEventString(response, "type");
                if (string.IsNullOrWhiteSpace(eventType))
                {
                    throw new InvalidDataException("The Responses event 'type' must not be blank.");
                }
                switch (eventType)
                {
                    case "response.output_text.delta":
                        reply.Append(ReadEventString(response, "delta"));
                        break;
                    case "response.completed":
                        string text = reply.ToString();
                        return !string.IsNullOrWhiteSpace(text)
                            ? text
                            : throw new InvalidOperationException("The Responses backend returned no text.");
                    case "error":
                    case "response.failed":
                    case "response.incomplete":
                        throw new InvalidOperationException($"The Responses backend did not complete: {eventType}.");
                }
                break;
        }
    }

    throw new InvalidOperationException("The Live event stream ended before the text turn completed.");
}

static string ReadEventString(LiveServerEventLiveResponseEvent response, string propertyName)
{
    if (!response.Event.TryGetValue(propertyName, out BinaryData? value) || value is null)
    {
        throw new InvalidDataException($"The Responses event is missing '{propertyName}'.");
    }

    try
    {
        return value.ToObjectFromJson<string>()
            ?? throw new InvalidDataException($"The Responses event '{propertyName}' must be a string.");
    }
    catch (JsonException error)
    {
        throw new InvalidDataException($"The Responses event '{propertyName}' must be a string.", error);
    }
}

static async Task AwaitDeletionAsync(Task deletion, string agentName, bool turnCompleted)
{
    // Report cleanup failures without replacing an exception from the sample.
    await deletion.ConfigureAwait(turnCompleted ? ConfigureAwaitOptions.None : ConfigureAwaitOptions.SuppressThrowing);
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
