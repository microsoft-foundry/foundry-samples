// Copyright (c) Microsoft. All rights reserved.

namespace TravelAgents;

// A failure this sample raises on purpose; its message is written for callers and contains no secrets.
public sealed class SampleException(string message) : InvalidOperationException(message);

public static class SafeError
{
    // Known sample failures keep their message so a caller can recover (for example the setting name or the
    // current plan version). Anything else, such as HTTP or SDK errors, is reduced to its type to avoid leaking details.
    public static string Describe(Exception error) => error switch
    {
        SampleException or ArgumentException or KeyNotFoundException or UnauthorizedAccessException
            or InvalidDataException or ResearchException or SpecialistTaskException => $"{error.GetType().Name}: {error.Message}",
        _ => error.GetType().Name,
    };
}
