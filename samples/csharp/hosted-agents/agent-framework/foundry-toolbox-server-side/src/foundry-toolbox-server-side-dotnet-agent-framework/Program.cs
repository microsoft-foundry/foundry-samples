// Copyright (c) Microsoft. All rights reserved.

/*
 * Foundry Toolbox (Server-Side Tools) — Agent Framework Responses agent for C#
 *
 * Hosted agent that consumes a Foundry Toolbox as server-side tools. The Agent
 * Framework hosting layer connects to the toolbox's managed MCP proxy at startup,
 * discovers its tools, and injects them into every request. Tool calls are brokered
 * by the Foundry platform's toolbox proxy, so the agent never hard-codes or locally
 * executes the tools.
 *
 * Required environment variables:
 *   FOUNDRY_PROJECT_ENDPOINT       — Foundry project endpoint (auto-injected in hosted containers)
 *   AZURE_AI_MODEL_DEPLOYMENT_NAME — Model deployment name (declared in agent.manifest.yaml)
 *   TOOLBOX_NAME                   — Name of the Foundry Toolbox to load
 *
 * Optional environment variables:
 *   AZURE_OPENAI_ENDPOINT          — Cross-account Azure OpenAI or Foundry endpoint for model inference
 */

#pragma warning disable OPENAI001 // Foundry Toolbox hosting and OpenAI Responses APIs are experimental

using System.ClientModel.Primitives;
using Azure.AI.AgentServer.Core;
using Azure.AI.Projects;
using Azure.Identity;
using DotNetEnv;
using Microsoft.Agents.AI;
using Microsoft.Agents.AI.Foundry.Hosting;
using Microsoft.Extensions.AI;
using OpenAI;
using OpenAI.Responses;

// Load .env file if present (for local development)
Env.NoClobber().TraversePath().Load();

var projectEndpoint = new Uri(Environment.GetEnvironmentVariable("FOUNDRY_PROJECT_ENDPOINT")
    ?? throw new InvalidOperationException("FOUNDRY_PROJECT_ENDPOINT environment variable is not set."));

var deployment = Environment.GetEnvironmentVariable("AZURE_AI_MODEL_DEPLOYMENT_NAME")
    ?? throw new InvalidOperationException("AZURE_AI_MODEL_DEPLOYMENT_NAME environment variable is not set.");

var toolboxName = Environment.GetEnvironmentVariable("TOOLBOX_NAME")
    ?? throw new InvalidOperationException("TOOLBOX_NAME environment variable is not set.");

// Create the agent. No toolbox tools are wired up here: the hosting layer supplies them
// at request time (see AddFoundryToolboxes below). Keep AIProjectClient as the default path,
// and switch model inference to OpenAIClient only when AZURE_OPENAI_ENDPOINT points to a
// separate cross-account resource.
const string AgentInstructions =
    "You are a helpful assistant with access to Azure AI Foundry toolbox tools. "
    + "Use the available tools to help answer user questions. Be concise.";
const string AgentName = "foundry-toolbox-server-side";
const string AgentDescription = "Agent with Foundry Toolbox integration using server-side tools.";

var credential = new DefaultAzureCredential();
var externalOpenAiEndpoint = ResolveExternalOpenAiEndpoint(projectEndpoint);
AIAgent agent = externalOpenAiEndpoint is not null
    ? new OpenAIClient(
            new BearerTokenPolicy(credential, "https://cognitiveservices.azure.com/.default"),
            new OpenAIClientOptions { Endpoint = externalOpenAiEndpoint })
        .GetResponsesClient()
        .AsIChatClient(deployment)
        .AsAIAgent(new ChatClientAgentOptions
        {
            Name = AgentName,
            Description = AgentDescription,
            ChatOptions = new ChatOptions
            {
                Instructions = AgentInstructions,
                // Hosted Responses owns conversation persistence; keep model-side storage off.
                RawRepresentationFactory = _ => new CreateResponseOptions { StoredOutputEnabled = false },
            },
        })
    : new AIProjectClient(projectEndpoint, credential)
        .AsAIAgent(
            model: deployment,
            instructions: AgentInstructions,
            name: AgentName,
            description: AgentDescription);

var builder = AgentHost.CreateBuilder(args);
builder.Services.AddFoundryResponses(agent);

// Register the Foundry Toolbox. At startup the hosting layer connects to the toolbox's
// managed MCP proxy (derived from FOUNDRY_PROJECT_ENDPOINT), discovers its tools, and
// injects them into every request. Tool calls are brokered by the Foundry platform, so
// the agent process does not hard-code or locally execute the toolbox's tools. Omitting a
// version resolves the toolbox's current default version.
builder.Services.AddFoundryToolboxes(credential, toolboxName);

builder.RegisterProtocol("responses", endpoints => endpoints.MapFoundryResponses());

var app = builder.Build();
app.Run();

static string GetResourceKey(Uri uri)
{
    var host = uri.Host.ToLowerInvariant();
    ReadOnlySpan<string> suffixes =
    [
        ".services.ai.azure.com",
        ".openai.azure.com",
        ".cognitiveservices.azure.com",
    ];
    foreach (var suffix in suffixes)
    {
        if (host.EndsWith(suffix, StringComparison.Ordinal) && host.Length > suffix.Length)
        {
            return host[..^suffix.Length];
        }
    }

    return host;
}

static Uri? ResolveExternalOpenAiEndpoint(Uri projectEndpoint, string? rawEndpoint = null)
{
    var raw = (rawEndpoint ?? Environment.GetEnvironmentVariable("AZURE_OPENAI_ENDPOINT"))?.Trim();
    if (string.IsNullOrEmpty(raw)
        || raw.StartsWith("${", StringComparison.Ordinal)
        || raw.StartsWith("{{", StringComparison.Ordinal))
    {
        return null;
    }

    if (!Uri.TryCreate(raw, UriKind.Absolute, out var parsed)
        || (parsed.Scheme != Uri.UriSchemeHttp && parsed.Scheme != Uri.UriSchemeHttps)
        || string.IsNullOrEmpty(parsed.Host))
    {
        throw new InvalidOperationException("AZURE_OPENAI_ENDPOINT must be a valid HTTP(S) URL.");
    }

    if (string.Equals(GetResourceKey(parsed), GetResourceKey(projectEndpoint), StringComparison.Ordinal))
    {
        return null;
    }

    var path = parsed.AbsolutePath.TrimEnd('/');
    var projectsIndex = path.IndexOf("/api/projects/", StringComparison.OrdinalIgnoreCase);
    if (projectsIndex >= 0)
    {
        path = path[..projectsIndex];
    }

    if (path.EndsWith("/openai/v1", StringComparison.OrdinalIgnoreCase))
    {
        path = path[..^"/openai/v1".Length];
    }

    var baseUri = $"{parsed.Scheme}://{parsed.Authority}{path}".TrimEnd('/');
    return new Uri($"{baseUri}/openai/v1/");
}
