// Copyright (c) Microsoft. All rights reserved.

using A2A;
using Azure.AI.AgentServer.A2A;
using Azure.AI.AgentServer.Core;
using TravelAgents;

var builder = AgentHost.CreateBuilder(args);
// Task snapshots stay in this process but are partitioned per caller, so users cannot read each other's Tasks.
builder.Services.AddSingleton<ITaskStore, CallerPartitionedTaskStore>();
builder.Services.AddSingleton<ResearchRuntime>();
builder.AddA2A<TravelAgent>(TravelAgent.CreateCard(
    Settings.Required("AGENT_ROLE"),
    Environment.GetEnvironmentVariable("A2A_AGENT_URL") ?? "http://localhost:8088/a2a"));
await builder.Build().RunAsync();

public partial class Program;
