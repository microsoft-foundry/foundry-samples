// Copyright (c) Microsoft. All rights reserved.

using System.Collections.Concurrent;
using A2A;
using Azure.AI.AgentServer.Core;

namespace TravelAgents;

/// <summary>
/// Keeps A2A Task snapshots in this process, as <see cref="InMemoryTaskStore"/> does, but gives each caller
/// its own store so one user cannot read, list or delete another user's Tasks.
/// </summary>
/// <remarks>
/// The caller is the platform user ID (<c>x-agent-user-id</c>). Hosted requests without one are rejected
/// instead of sharing a partition. Locally there is no platform identity, so all callers share one partition.
/// Partitions live until the process stops, like the in-memory store they wrap.
/// </remarks>
public sealed class CallerPartitionedTaskStore(Func<string>? caller = null) : ITaskStore
{
    private readonly ConcurrentDictionary<string, InMemoryTaskStore> _partitions = new(StringComparer.Ordinal);
    private readonly Func<string> _caller = caller ?? CurrentCaller;

    public Task<AgentTask?> GetTaskAsync(string taskId, CancellationToken cancellationToken = default) =>
        Partition().GetTaskAsync(taskId, cancellationToken);

    public Task SaveTaskAsync(string taskId, AgentTask task, CancellationToken cancellationToken = default) =>
        Partition().SaveTaskAsync(taskId, task, cancellationToken);

    public Task DeleteTaskAsync(string taskId, CancellationToken cancellationToken = default) =>
        Partition().DeleteTaskAsync(taskId, cancellationToken);

    public Task<ListTasksResponse> ListTasksAsync(ListTasksRequest request, CancellationToken cancellationToken = default) =>
        Partition().ListTasksAsync(request, cancellationToken);

    private InMemoryTaskStore Partition() => _partitions.GetOrAdd(_caller(), static _ => new InMemoryTaskStore());

    private static string CurrentCaller()
    {
        string? userId = FoundryAgentRequestContext.Current.UserId;
        if (!string.IsNullOrEmpty(userId))
        {
            return userId;
        }

        if (!string.IsNullOrEmpty(Environment.GetEnvironmentVariable("FOUNDRY_HOSTING_ENVIRONMENT")))
        {
            throw new UnauthorizedAccessException("Hosted Task storage requires the platform user ID (x-agent-user-id).");
        }

        return "local-anonymous";
    }
}
