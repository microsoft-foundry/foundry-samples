// Copyright (c) Microsoft. All rights reserved.

using A2A;
using Azure.AI.AgentServer.A2A;
using EchoA2A;
using Microsoft.AspNetCore.Builder;
using Microsoft.AspNetCore.Hosting;
using Microsoft.AspNetCore.TestHost;
using Microsoft.Extensions.DependencyInjection;
using NUnit.Framework;

namespace EchoSample.Tests;

[NonParallelizable]
public class TaskIsolationTests
{
    private string? _previousHosting;

    [SetUp]
    public void SetUp() => _previousHosting = Environment.GetEnvironmentVariable("FOUNDRY_HOSTING_ENVIRONMENT");

    [TearDown]
    public void TearDown() => Environment.SetEnvironmentVariable("FOUNDRY_HOSTING_ENVIRONMENT", _previousHosting);

    [Test]
    public async Task OneCallerCannotReadListOrDeleteAnotherCallersTask()
    {
        string caller = "user-a";
        var store = new CallerPartitionedTaskStore(() => caller);
        await store.SaveTaskAsync("task-1", NewTask("task-1"));

        Assert.That((await store.GetTaskAsync("task-1"))!.Id, Is.EqualTo("task-1"));
        caller = "user-b";
        Assert.That(await store.GetTaskAsync("task-1"), Is.Null);
        Assert.That((await store.ListTasksAsync(new ListTasksRequest())).Tasks, Is.Empty);
        await store.DeleteTaskAsync("task-1");

        caller = "user-a";
        Assert.That(await store.GetTaskAsync("task-1"), Is.Not.Null, "another caller's delete must not remove the task");
        Assert.That((await store.ListTasksAsync(new ListTasksRequest())).Tasks.Single().Id, Is.EqualTo("task-1"));
    }

    [Test]
    public void HostedRequestWithoutAUserIdIsRejected()
    {
        Environment.SetEnvironmentVariable("FOUNDRY_HOSTING_ENVIRONMENT", "test");
        var store = new CallerPartitionedTaskStore();
        Assert.ThrowsAsync<UnauthorizedAccessException>(async () => await store.GetTaskAsync("task-1"));
        Assert.ThrowsAsync<UnauthorizedAccessException>(async () => await store.SaveTaskAsync("task-1", NewTask("task-1")));
    }

    [Test]
    public async Task LocalRunsWithoutAUserIdShareOnePartition()
    {
        Environment.SetEnvironmentVariable("FOUNDRY_HOSTING_ENVIRONMENT", null);
        var store = new CallerPartitionedTaskStore();
        await store.SaveTaskAsync("task-1", NewTask("task-1"));
        Assert.That(await store.GetTaskAsync("task-1"), Is.Not.Null);
    }

    [Test]
    public async Task HttpCallersWithDifferentUserIdsCannotSeeEachOthersTasks()
    {
        Environment.SetEnvironmentVariable("FOUNDRY_HOSTING_ENVIRONMENT", null);
        var builder = WebApplication.CreateBuilder();
        builder.WebHost.UseTestServer();
        builder.Services.AddSingleton<ITaskStore, CallerPartitionedTaskStore>();
        builder.Services.AddFoundryA2A<EchoAgent>(EchoAgent.CreateCard("http://localhost/a2a"));
        await using var app = builder.Build();
        app.MapFoundryA2A();
        await app.StartAsync();

        using var httpA = app.GetTestClient();
        httpA.DefaultRequestHeaders.Add("x-agent-user-id", "user-a");
        using var httpB = app.GetTestClient();
        httpB.DefaultRequestHeaders.Add("x-agent-user-id", "user-b");
        using var userA = new A2AClient(new Uri("http://localhost/a2a"), httpA);
        using var userB = new A2AClient(new Uri("http://localhost/a2a"), httpB);

        var response = await userA.SendMessageAsync(new SendMessageRequest
        {
            Message = new Message { Role = Role.User, MessageId = Guid.NewGuid().ToString(), Parts = [Part.FromText("private prompt")] },
            Configuration = new SendMessageConfiguration { ReturnImmediately = false }
        });
        string taskId = response.Task!.Id;

        var own = await userA.GetTaskAsync(new GetTaskRequest { Id = taskId });
        Assert.That(own.Artifacts!.Single().Parts.Single().Text, Is.EqualTo("Echo: private prompt"));
        Assert.ThrowsAsync<A2AException>(async () => await userB.GetTaskAsync(new GetTaskRequest { Id = taskId }));
        var listed = await userB.ListTasksAsync(new ListTasksRequest());
        Assert.That(listed.Tasks, Is.Empty);
        Assert.That((await userA.ListTasksAsync(new ListTasksRequest())).Tasks.Select(task => task.Id), Does.Contain(taskId));
        await app.StopAsync();
    }

    private static AgentTask NewTask(string id) => new()
    {
        Id = id,
        ContextId = "context-" + id,
        Status = new global::A2A.TaskStatus { State = TaskState.Submitted, Timestamp = DateTimeOffset.UtcNow },
    };
}
