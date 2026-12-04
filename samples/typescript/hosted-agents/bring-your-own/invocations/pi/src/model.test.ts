import assert from "node:assert/strict";
import test from "node:test";
import { createFoundryFetch } from "./model.js";

const endpoint = "https://example.services.ai.azure.com/api/projects/demo";
const tokens = { getToken: async (scope: string) => ({ token: `token-for-${scope}`, expiresOnTimestamp: Date.now() + 60_000 }) };

test("Foundry fetch swaps the placeholder key for an Entra token and types role messages", async () => {
  let sent: { url: string; init: RequestInit } | undefined;
  const fetcher = (async (url: string, init: RequestInit) => {
    sent = { url, init };
    return new Response("{}");
  }) as unknown as typeof fetch;
  const foundryFetch = createFoundryFetch(endpoint, tokens, fetcher);

  await foundryFetch(`${endpoint}/openai/v1/responses`, {
    method: "POST",
    headers: { authorization: "Bearer managed-identity", "api-key": "managed-identity" },
    body: JSON.stringify({ input: [{ role: "user", content: "hi" }, { type: "function_call_output", call_id: "1" }] }),
  });

  assert.equal(sent?.url, `${endpoint}/openai/v1/responses`);
  const headers = new Headers(sent?.init.headers);
  assert.equal(headers.get("authorization"), "Bearer token-for-https://ai.azure.com/.default");
  assert.equal(headers.get("api-key"), null);
  assert.equal(sent?.init.redirect, "error");
  assert.deepEqual(JSON.parse(String(sent?.init.body)).input, [
    { role: "user", content: "hi", type: "message" },
    { type: "function_call_output", call_id: "1" },
  ]);
});

test("Foundry fetch refuses any other URL or method", async () => {
  const foundryFetch = createFoundryFetch(endpoint, tokens, (() => assert.fail("must not send")) as typeof fetch);
  await assert.rejects(foundryFetch("https://attacker.example/openai/v1/responses", { method: "POST", body: "{}" }), /outside/);
  await assert.rejects(foundryFetch(`${endpoint}/openai/v1/responses`), /outside/);
  await assert.rejects(foundryFetch(`${endpoint}/openai/v1/files`, { method: "POST", body: "{}" }), /outside/);
});
