import assert from "node:assert/strict";
import test from "node:test";
import { loadSettings, type Settings } from "./config.js";
import { isValidRef, parseJob, RequestError, testFileFor } from "./request.js";

const env = {
  FOUNDRY_PROJECT_ENDPOINT: "https://example.services.ai.azure.com/api/projects/demo/",
  AZURE_AI_MODEL_DEPLOYMENT_NAME: "gpt-5.4-mini",
  ALLOWED_GITHUB_REPOSITORIES: "Contoso/Pricing, contoso/web",
};

test("loadSettings normalizes the endpoint and allowed repositories", () => {
  const settings = loadSettings(env);
  assert.equal(settings.projectEndpoint, "https://example.services.ai.azure.com/api/projects/demo");
  assert.deepEqual(settings.repositories, ["contoso/pricing", "contoso/web"]);
  assert.equal(settings.port, 8088);
  assert.equal(settings.gitBaseUrl, "https://github.com");
});

test("loadSettings rejects unsafe configuration", () => {
  for (const [name, value] of Object.entries({
    FOUNDRY_PROJECT_ENDPOINT: "http://example.services.ai.azure.com/api/projects/demo",
    AZURE_AI_MODEL_DEPLOYMENT_NAME: "../model",
    ALLOWED_GITHUB_REPOSITORIES: "contoso/pricing,https://example.com/repo",
  })) {
    assert.throws(() => loadSettings({ ...env, [name]: value }), new RegExp(name === "FOUNDRY_PROJECT_ENDPOINT" ? "endpoint" : name));
  }
  assert.throws(() => loadSettings({ ...env, ALLOWED_GITHUB_REPOSITORIES: " , " }), /ALLOWED_GITHUB_REPOSITORIES/);
});

const settings: Settings = { ...loadSettings(env), repositories: ["contoso/pricing"] };

test("parseJob accepts a target path or a JSON job", () => {
  assert.deepEqual(parseJob(" src/price.mjs ", settings), {
    repository: "contoso/pricing",
    ref: "HEAD",
    target: "src/price.mjs",
  });
  assert.deepEqual(parseJob({ input: "src/price.mjs" }, settings), parseJob("src/price.mjs", settings));
  assert.deepEqual(parseJob({ repository: "Contoso/Pricing", ref: "v1.2.0", target: "lib/a.cjs" }, settings), {
    repository: "contoso/pricing",
    ref: "v1.2.0",
    target: "lib/a.cjs",
  });
});

test("parseJob rejects repositories, refs, and targets outside the contract", () => {
  const cases: unknown[] = [
    { repository: "contoso/other", target: "a.js" },
    { target: "../a.js" },
    { target: "/etc/a.js" },
    { target: ".github/a.js" },
    { target: "node_modules/x/a.js" },
    { target: "src/a.test.mjs" },
    { target: "src/a.ts" },
    { target: "a.js", ref: "--upload-pack=x" },
    { target: "a.js", ref: "main..dev" },
    ["a.js"],
  ];
  for (const body of cases) assert.throws(() => parseJob(body, settings), RequestError, JSON.stringify(body));
  assert.equal(isValidRef("0123456789abcdef0123456789abcdef01234567"), true);
  assert.equal(isValidRef("feature/x.lock"), false);
});

test("testFileFor names a sibling test module", () => {
  assert.equal(testFileFor("src/price.cjs"), "src/price.pi.test.mjs");
  assert.equal(testFileFor("index.js"), "index.pi.test.mjs");
});
