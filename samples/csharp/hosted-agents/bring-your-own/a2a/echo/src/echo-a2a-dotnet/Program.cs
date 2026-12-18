// Copyright (c) Microsoft. All rights reserved.

using A2A;
using Azure.AI.AgentServer.A2A;
using Azure.AI.AgentServer.Core;
using EchoA2A;

var builder = AgentHost.CreateBuilder(args);
// Task snapshots stay in this process (like the Python reference) but are partitioned per caller.
builder.Services.AddSingleton<ITaskStore, CallerPartitionedTaskStore>();
builder.AddA2A<EchoAgent>(EchoAgent.CreateCard(
    Environment.GetEnvironmentVariable("A2A_AGENT_URL") ?? "http://localhost:8088/a2a"));
await builder.Build().RunAsync();
