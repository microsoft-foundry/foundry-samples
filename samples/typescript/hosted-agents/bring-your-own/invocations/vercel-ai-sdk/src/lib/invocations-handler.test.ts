import assert from "node:assert/strict";
import { describe, it } from "node:test";
import { createFoundryResponsesModel } from "./foundry-model";
import { createInvocationsHandler } from "./invocations-handler";

const sse = (events: string[]) => events.map((event) => `data: ${event}\n\n`).join("");

const responseStart = [
  '{"type":"response.created","response":{"id":"resp_1","created_at":1,"model":"gpt-5.4-mini"}}',
  '{"type":"response.output_item.added","output_index":0,"item":{"type":"message","id":"msg_1"}}',
  '{"type":"response.output_text.delta","item_id":"msg_1","delta":"Hello"}',
];

function handlerWith(options: {
  apiKey?: () => Promise<string>;
  fetch: typeof globalThis.fetch;
}) {
  return createInvocationsHandler(() =>
    createFoundryResponsesModel({
      endpoint: "https://foundry.example/api/projects/test",
      deployment: "gpt-5.4-mini",
      apiKey: options.apiKey ?? "test-token",
      fetch: options.fetch,
    }),
  );
}

function invocationRequest(signal?: AbortSignal) {
  return new Request("http://localhost/invocations", {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify({ message: "Quote 3 Standard seats." }),
    signal,
  });
}

describe("invocations handler plain-text stream", () => {
  it("returns 502 without secrets when the model fails before text", async () => {
    let fetchCalled = false;
    const handler = handlerWith({
      apiKey: async () => {
        throw new Error("token acquisition failed: secret-detail");
      },
      fetch: async () => {
        fetchCalled = true;
        return new Response("unexpected");
      },
    });

    const originalConsoleError = console.error;
    console.error = () => {};
    try {
      const response = await handler(invocationRequest());
      assert.equal(response.status, 502);
      const body = await response.text();
      assert.deepEqual(JSON.parse(body), { error: "The model request failed." });
      assert.doesNotMatch(body, /secret-detail/);
    } finally {
      console.error = originalConsoleError;
    }
    assert.equal(fetchCalled, false);
  });

  it("errors the stream when the model fails after text was sent", async () => {
    const handler = handlerWith({
      fetch: async () =>
        new Response(
          sse([
            ...responseStart,
            '{"type":"error","code":"server_error","message":"boom"}',
          ]),
          { headers: { "content-type": "text/event-stream" } },
        ),
    });

    const originalConsoleError = console.error;
    console.error = () => {};
    try {
      const response = await handler(invocationRequest());
      assert.equal(response.status, 200);
      assert.equal(response.headers.get("content-type"), "text/plain; charset=utf-8");
      const reader = response.body!.getReader();
      const first = await reader.read();
      assert.equal(new TextDecoder().decode(first.value), "Hello");
      await assert.rejects(async () => {
        while (!(await reader.read()).done) {}
      }, /The model request failed/);
    } finally {
      console.error = originalConsoleError;
    }
  });

  it("forwards client disconnects to the model request", async () => {
    let modelSignal: AbortSignal | undefined;
    const handler = handlerWith({
      fetch: async (_input, init) => {
        modelSignal = init?.signal ?? undefined;
        return new Response(
          new ReadableStream({
            start(controller) {
              controller.enqueue(new TextEncoder().encode(sse(responseStart)));
            },
          }),
          { headers: { "content-type": "text/event-stream" } },
        );
      },
    });
    const client = new AbortController();

    const response = await handler(invocationRequest(client.signal));
    assert.equal(response.status, 200);
    assert.equal(modelSignal?.aborted, false);

    client.abort();
    assert.equal(modelSignal?.aborted, true);
    await response.body?.cancel();
  });
});
