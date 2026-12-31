// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.

using Azure.AI.Projects;
using Azure.AI.Projects.Agents;
using System.Buffers.Binary;
using System.Diagnostics;

internal static class LivePcmAudio
{
    private const int SampleRate = 24_000;
    private const int BytesPerSecond = SampleRate * sizeof(short);
    private const int FrameDurationMilliseconds = 20;
    private const int FrameBytes = BytesPerSecond * FrameDurationMilliseconds / 1_000;

    internal static async Task<int> CaptureAsync(
        ProjectsLiveSessionClient session, byte[] speech, Stream recording, int replyWindowSeconds,
        CancellationToken cancellationToken, Func<LiveServerEvent, CancellationToken, Task>? onEvent = null)
    {
        using CancellationTokenSource flow = CancellationTokenSource.CreateLinkedTokenSource(cancellationToken);
        Task<int> receiving = ReceiveAudioAsync(session, recording, onEvent, flow.Token);
        Task sending = SendAudioAndCloseAsync(session, speech, replyWindowSeconds, flow.Token);
        Task first = await Task.WhenAny(receiving, sending);
        if (!first.IsCompletedSuccessfully)
        {
            await flow.CancelAsync();
            await Task.WhenAll(receiving, sending).ConfigureAwait(ConfigureAwaitOptions.SuppressThrowing);
            await first;
        }
        await Task.WhenAll(receiving, sending);
        return await receiving;
    }

    private static async Task SendAudioAndCloseAsync(
        ProjectsLiveSessionClient session, byte[] speech, int replyWindowSeconds, CancellationToken cancellationToken)
    {
        for (int offset = 0; offset < speech.Length; offset += FrameBytes)
        {
            await SendFrameAsync(speech.AsMemory(offset, Math.Min(FrameBytes, speech.Length - offset)));
        }

        // Keep Live's audio clock moving while listening for the reply.
        byte[] silence = new byte[FrameBytes];
        for (int frame = 0; frame < replyWindowSeconds * BytesPerSecond / FrameBytes; frame++)
        {
            await SendFrameAsync(silence);
        }
        await session.CloseAsync(cancellationToken);

        async Task SendFrameAsync(ReadOnlyMemory<byte> frame)
        {
            long started = Stopwatch.GetTimestamp();
            await session.SendInputAudioAsync(BinaryData.FromBytes(frame), cancellationToken);
            TimeSpan remaining = TimeSpan.FromSeconds((double)frame.Length / BytesPerSecond) - Stopwatch.GetElapsedTime(started);
            if (remaining > TimeSpan.Zero)
            {
                await Task.Delay(remaining, cancellationToken);
            }
        }
    }

    private static async Task<int> ReceiveAudioAsync(
        ProjectsLiveSessionClient session, Stream recording,
        Func<LiveServerEvent, CancellationToken, Task>? onEvent, CancellationToken cancellationToken)
    {
        int audioEvents = 0;
        await foreach (LiveServerEvent update in session.ReceiveEventsAsync(cancellationToken))
        {
            switch (update)
            {
                case LiveOutputAudioDelta audio:
                    byte[] pcm = Convert.FromBase64String(audio.Delta);
                    if (pcm.Length % sizeof(short) != 0)
                    {
                        throw new InvalidDataException("GPT Live returned an incomplete PCM16 sample.");
                    }
                    if (pcm.Length > 0)
                    {
                        await recording.WriteAsync(pcm, cancellationToken);
                        audioEvents++;
                    }
                    break;
                case LiveServerEventLiveSessionClosed:
                    return audioEvents;
                case LiveServerEventLiveErrorEvent error:
                    throw new InvalidOperationException($"Live audio error: {error.Error.Message}");
                default:
                    if (onEvent is not null)
                    {
                        await onEvent(update, cancellationToken);
                    }
                    break;
            }
        }

        throw new InvalidOperationException("The audio stream ended before session.closed.");
    }

    internal static byte[] ReadSpeech(string path)
    {
        using FileStream input = File.OpenRead(path);
        if (input.Length == 0 || input.Length > BytesPerSecond * 30 || input.Length % sizeof(short) != 0)
        {
            throw new InvalidDataException("Input must contain complete 16-bit samples of mono, 24-kHz raw PCM and be at most 30 seconds long.");
        }

        byte[] speech = new byte[(int)input.Length];
        input.ReadExactly(speech);
        return HasAudibleAudio(speech)
            ? speech
            : throw new InvalidDataException("Input must contain audible speech, not silence.");
    }

    internal static bool HasAudibleAudio(ReadOnlySpan<byte> pcm)
    {
        for (int offset = 0; offset < pcm.Length; offset += sizeof(short))
        {
            if (Math.Abs((int)BinaryPrimitives.ReadInt16LittleEndian(pcm[offset..])) > 256)
            {
                return true;
            }
        }
        return false;
    }

    internal static void WriteWav(string path, byte[] pcm)
    {
        using BinaryWriter writer = new(new FileStream(path, FileMode.CreateNew));
        writer.Write("RIFF"u8);
        writer.Write(36 + pcm.Length);
        writer.Write("WAVEfmt "u8);
        writer.Write(16);
        writer.Write((ushort)1); // PCM
        writer.Write((ushort)1); // mono
        writer.Write(SampleRate);
        writer.Write(BytesPerSecond);
        writer.Write((ushort)sizeof(short));
        writer.Write((ushort)16);
        writer.Write("data"u8);
        writer.Write(pcm.Length);
        writer.Write(pcm);
    }
}
