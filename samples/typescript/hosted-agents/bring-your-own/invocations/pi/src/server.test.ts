import assert from "node:assert/strict";
import { once } from "node:events";
import type { AddressInfo } from "node:net";
import test from "node:test";
import type { Settings } from "./config.js";
import { createApp, type Worker } from "./server.js";
import type { WorkerResult } from "./worker.js";

const settings: Settings = {
  projectEndpoint: "https://example.services.ai.azure.com/api/projects/demo",
  model: "test",
  repositories: ["contoso/pricing"],
  port: 0,
  gitBaseUrl: "https://github.com",
};

const result: WorkerResult = {
  status: "passed",
  repository: "contoso/pricing",
  ref: "HEAD",
  commit: "abc",
  target: "src/sum.mjs",
  testFile: "src/sum.pi.test.mjs",
  patch: "+test",
  tests: { exitCode: 0, output: "pass 1", durationMs: 5 },
  summary: "Covered sum.",
};

async function start(t: test.TestContext, worker: Worker): Promise<string> {
  const server = createApp(settings, worker);
  server.listen(0, "127.0.0.1");
  await once(server, "listening");
  t.after(() => new Promise<void>((resolve) => { server.closeAllConnections(); server.close(() => resolve()); }));
  return `http://127.0.0.1:${(server.address() as AddressInfo).port}`;
}

const json = (body: unknown): RequestInit => ({
  method: "POST",
  headers: { "content-type": "application/json" },
  body: JSON.stringify(body),
});

function events(text: string): { event: string; data: any }[] {
  return text.split("\n\n").filter((block) => block.startsWith("event:")).map((block) => {
    const [event, data] = block.split("\n");
    return { event: event.slice(7), data: JSON.parse(data.slice(6)) };
  });
}

test("serves readiness and rejects invalid invocations before starting work", async (t) => {
  const url = await start(t, async () => assert.fail("worker must not run"));
  assert.deepEqual(await (await fetch(`${url}/readiness`)).json(), { status: "ready" });
  assert.equal((await fetch(`${url}/other`)).status, 404);
  assert.equal((await fetch(`${url}/invocations`, { method: "POST", headers: { "content-type": "application/json" }, body: "{" })).status, 400);
  const invalid = await fetch(`${url}/invocations`, json({ target: "../secret.js" }));
  assert.equal(invalid.status, 400);
  assert.match((await invalid.json()).error, /target must be/);
  assert.equal((await fetch(`${url}/invocations`, { method: "POST", body: "x".repeat(17 * 1024) })).status, 413);
});

test("streams progress and the completion result", async (t) => {
  const url = await start(t, async (job, _signal, onProgress) => {
    assert.deepEqual(job, { repository: "contoso/pricing", ref: "HEAD", target: "src/sum.mjs" });
    onProgress("working");
    return result;
  });
  const response = await fetch(`${url}/invocations`, { method: "POST", body: "src/sum.mjs" });
  assert.equal(response.headers.get("content-type"), "text/event-stream; charset=utf-8");
  assert.deepEqual(events(await response.text()), [
    { event: "started", data: { repository: "contoso/pricing", ref: "HEAD", target: "src/sum.mjs" } },
    { event: "progress", data: { message: "working" } },
    { event: "complete", data: result },
  ]);
});

test("streams worker failures as error events", async (t) => {
  const url = await start(t, async () => { throw new Error("git fetch failed"); });
  const body = await (await fetch(`${url}/invocations`, json({ target: "src/sum.mjs" }))).text();
  assert.deepEqual(events(body).at(-1), { event: "error", data: { message: "git fetch failed" } });
});

test("allows one job at a time and cancels the job when the client disconnects", async (t) => {
  let release!: (signal: AbortSignal) => void;
  const cancelled = new Promise<AbortSignal>((resolve) => { release = resolve; });
  let entered!: () => void;
  const started = new Promise<void>((resolve) => { entered = resolve; });
  const url = await start(t, (_job, signal) => new Promise((_resolve, reject) => {
    entered();
    signal.addEventListener("abort", () => { release(signal); reject(signal.reason); }, { once: true });
  }));

  const client = new AbortController();
  const first = await fetch(`${url}/invocations`, { ...json({ target: "src/sum.mjs" }), signal: client.signal });
  await started;
  assert.equal((await fetch(`${url}/invocations`, json({ target: "src/sum.mjs" }))).status, 429);

  client.abort();
  await first.body?.cancel().catch(() => {});
  const signal = await cancelled;
  assert.match(String(signal.reason), /client disconnected/);
});
