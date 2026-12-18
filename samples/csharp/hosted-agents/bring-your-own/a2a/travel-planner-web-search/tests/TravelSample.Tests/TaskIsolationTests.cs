// Copyright (c) Microsoft. All rights reserved.

using A2A;
using NUnit.Framework;
using TravelAgents;

namespace TravelSample.Tests;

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
    }

    [Test]
    public void HostedRequestWithoutAUserIdIsRejected()
    {
        Environment.SetEnvironmentVariable("FOUNDRY_HOSTING_ENVIRONMENT", "test");
        var store = new CallerPartitionedTaskStore();
        Assert.ThrowsAsync<UnauthorizedAccessException>(async () => await store.GetTaskAsync("task-1"));
    }

    private static AgentTask NewTask(string id) => new()
    {
        Id = id,
        ContextId = "context-" + id,
        Status = new global::A2A.TaskStatus { State = TaskState.Submitted, Timestamp = DateTimeOffset.UtcNow },
    };
}
