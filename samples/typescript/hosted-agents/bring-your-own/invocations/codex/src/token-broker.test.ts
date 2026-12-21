import assert from "node:assert/strict";
import { execFile } from "node:child_process";
import test from "node:test";
import { promisify } from "node:util";
import { startTokenBroker, tokenCommandScript } from "./token-broker.js";

test("the token broker serves tokens only to the Codex auth command that holds the job secret", async (t) => {
  let calls = 0;
  const broker = await startTokenBroker(async () => `token-${++calls}`);
  t.after(() => broker.close());
  assert.match(broker.url, /^http:\/\/127\.0\.0\.1:\d+\/token$/);

  assert.equal((await fetch(broker.url)).status, 404);
  assert.equal((await fetch(broker.url, { headers: { authorization: "Bearer wrong" } })).status, 404);
  assert.equal(calls, 0);

  const env = { PATH: process.env.PATH, CODEX_TOKEN_BROKER_URL: broker.url, CODEX_TOKEN_BROKER_SECRET: broker.secret };
  const { stdout } = await promisify(execFile)(process.execPath, ["-e", tokenCommandScript], { env });
  assert.equal(stdout, "token-1");
});

test("the Codex auth command fails when the broker cannot get a token", async (t) => {
  const broker = await startTokenBroker(async () => { throw new Error("no identity"); });
  t.after(() => broker.close());
  const env = { PATH: process.env.PATH, CODEX_TOKEN_BROKER_URL: broker.url, CODEX_TOKEN_BROKER_SECRET: broker.secret };
  await assert.rejects(promisify(execFile)(process.execPath, ["-e", tokenCommandScript], { env }), /token broker returned 503/);
});
