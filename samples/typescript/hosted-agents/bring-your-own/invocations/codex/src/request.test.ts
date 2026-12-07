import assert from "node:assert/strict";
import test from "node:test";
import type { Settings } from "./config.js";
import { parseJob, RequestError } from "./request.js";

const settings = { repositories: ["contoso/quotes"] } as Settings;

test("parseJob accepts JSON and text requests and fills defaults", () => {
  assert.deepEqual(parseJob({ repository: "Contoso/Quotes", package: "lru-cache", version: "11.5.4" }, settings), {
    repository: "contoso/quotes", ref: "HEAD", directory: ".", package: "lru-cache", version: "11.5.4",
  });
  assert.deepEqual(parseJob("@types/node@24.3.0 in packages/api", settings), {
    repository: "contoso/quotes", ref: "HEAD", directory: "packages/api", package: "@types/node", version: "24.3.0",
  });
  assert.equal(parseJob({ input: "lru-cache@11.5.4" }, settings).package, "lru-cache");
});

test("parseJob rejects requests outside the allowlist or with unsafe values", () => {
  const job = { package: "lru-cache", version: "11.5.4" };
  const rejected: [unknown, RegExp][] = [
    [{ ...job, repository: "other/repo" }, /ALLOWED_GITHUB_REPOSITORIES/],
    [{ ...job, ref: "--upload-pack=evil" }, /ref must be/],
    [{ ...job, ref: "main..HEAD" }, /ref must be/],
    [{ ...job, directory: "../outside" }, /directory must be/],
    [{ ...job, directory: "app/node_modules/x" }, /directory must be/],
    [{ ...job, directory: "/etc" }, /directory must be/],
    [{ ...job, package: "Bad Name" }, /package must be/],
    [{ ...job, version: "^11.0.0" }, /exact semantic version/],
    [{ ...job, version: "latest" }, /exact semantic version/],
    ["upgrade everything", /Provide/],
  ];
  for (const [body, message] of rejected) {
    assert.throws(() => parseJob(body, settings), (error: unknown) => error instanceof RequestError && message.test(error.message), JSON.stringify(body));
  }
  assert.throws(() => parseJob(job, { repositories: ["a/b", "c/d"] } as Settings), /Provide repository/);
});
