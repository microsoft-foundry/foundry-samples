import {
  convertToModelMessages,
  stepCountIs,
  streamText,
  tool,
  type LanguageModel,
  type TextStreamPart,
  type ToolSet,
} from "ai";
import { z } from "zod";
import { maxInvocationBodyBytes, parseInvocation } from "./invocation";
import { calculateQuote } from "./quote";

const systemPrompt =
  "You are a SaaS seat-planning assistant helping IT administrators estimate monthly license spend for growing teams. Use the estimateSubscription tool for every quote, ask for Standard and Premium seat counts when they are missing, and explain that the sample rates are illustrative rather than real vendor pricing.";

async function readBoundedBody(request: Request) {
  const reader = request.body?.getReader();
  if (!reader) {
    return { success: false as const, status: 400, error: "A request body is required." };
  }

  const chunks: Uint8Array[] = [];
  let totalBytes = 0;
  while (true) {
    const { done, value } = await reader.read();
    if (done) {
      break;
    }
    totalBytes += value.byteLength;
    if (totalBytes > maxInvocationBodyBytes) {
      await reader.cancel();
      return {
        success: false as const,
        status: 413,
        error: "The request body exceeds the 64 KiB limit.",
      };
    }
    chunks.push(value);
  }

  return {
    success: true as const,
    text: Buffer.concat(chunks).toString("utf8"),
  };
}

const modelFailureMessage = "The model request failed.";

// toTextStreamResponse() drops error parts, so a failed model call would end
// as an empty or truncated 200. Wait for the first text so early failures can
// return 502, and error the stream if the model fails after text is sent.
async function createPlainTextResponse<TOOLS extends ToolSet>(
  fullStream: AsyncIterable<TextStreamPart<TOOLS>>,
): Promise<Response> {
  const parts = fullStream[Symbol.asyncIterator]();
  const encoder = new TextEncoder();

  const nextText = async (): Promise<string | undefined> => {
    while (true) {
      const { done, value } = await parts.next();
      if (done) {
        return undefined;
      }
      if (value.type === "error") {
        console.error("Invocation model stream failed:", value.error);
        throw new Error(modelFailureMessage);
      }
      if (value.type === "abort") {
        throw new Error("The model request was aborted.");
      }
      if (value.type === "text-delta" && value.text) {
        return value.text;
      }
    }
  };

  let firstText: string | undefined;
  try {
    firstText = await nextText();
  } catch (error) {
    await parts.return?.();
    return Response.json(
      { error: error instanceof Error ? error.message : modelFailureMessage },
      { status: 502 },
    );
  }

  return new Response(
    new ReadableStream<Uint8Array>({
      start(controller) {
        if (firstText === undefined) {
          controller.close();
        } else {
          controller.enqueue(encoder.encode(firstText));
        }
      },
      async pull(controller) {
        try {
          const text = await nextText();
          if (text === undefined) {
            controller.close();
          } else {
            controller.enqueue(encoder.encode(text));
          }
        } catch (error) {
          controller.error(error);
        }
      },
      async cancel() {
        await parts.return?.();
      },
    }),
    { headers: { "content-type": "text/plain; charset=utf-8" } },
  );
}

export function createInvocationsHandler(getModel: () => LanguageModel) {
  return (request: Request) => handleInvocation(request, getModel);
}

async function handleInvocation(
  request: Request,
  getModel: () => LanguageModel,
) {
  const body = await readBoundedBody(request);
  if (!body.success) {
    return Response.json({ error: body.error }, { status: body.status });
  }

  let input: unknown;
  if (request.headers.get("content-type")?.includes("application/json")) {
    try {
      input = JSON.parse(body.text) as unknown;
    } catch {
      return Response.json(
        { error: "The request body must be valid JSON." },
        { status: 400 },
      );
    }
  } else {
    input = body.text;
  }

  const invocation = parseInvocation(input);
  if (!invocation.success) {
    return Response.json({ error: invocation.error }, { status: 400 });
  }

  const result = streamText({
    model: getModel(),
    system: systemPrompt,
    messages: await convertToModelMessages(invocation.messages),
    tools: {
      estimateSubscription: tool({
        description:
          "Calculate an illustrative monthly SaaS license quote for Standard and Premium seats using the sample catalog.",
        inputSchema: z.object({
          standardSeats: z.number().int().min(0).max(1000),
          premiumSeats: z.number().int().min(0).max(1000),
        }),
        execute: async ({ standardSeats, premiumSeats }) =>
          calculateQuote(standardSeats, premiumSeats),
      }),
    },
    stopWhen: stepCountIs(3),
    abortSignal: request.signal,
  });

  if (invocation.format === "ui") {
    return result.toUIMessageStreamResponse();
  }

  return createPlainTextResponse(result.fullStream);
}
