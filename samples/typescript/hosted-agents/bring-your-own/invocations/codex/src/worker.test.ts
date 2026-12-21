import assert from "node:assert/strict";
import { mkdir, mkdtemp, readdir, realpath, rm, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import { dirname, join } from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";
import { runChecked } from "./command.js";
import type { Settings } from "./config.js";
import type { Job } from "./request.js";
import { runWorker } from "./worker.js";

const fakeCodex = fileURLToPath(new URL("./fixtures/fake-codex.mjs", import.meta.url));

const files: Record<string, string> = {
  "README.md": "# Greetings\n",
  "docs/large.txt": "not needed\n",
  "app/package.json": `${JSON.stringify({ name: "greetings", type: "module", scripts: { test: "node --test" }, dependencies: { greeter: "1.0.0" } }, null, 2)}\n`,
  "app/src/index.js": 'import { hello } from "greeter";\nexport const welcome = (name) => hello(name);\n',
  "app/test/index.test.js": 'import assert from "node:assert/strict";\nimport test from "node:test";\nimport { welcome } from "../src/index.js";\ntest("welcomes", () => assert.equal(welcome("Ada"), "Hello, Ada!"));\n',
};

/**
 * Creates a local Git remote `contoso/greetings` whose `main` breaks when the fake `greeter` 2.0.0
 * renames `hello` to `greet`, and whose `ready` branch already uses `greet`.
 */
async function remote(t: test.TestContext, mode = "fix"): Promise<{ settings: Settings; commit: string; tokens: string[] }> {
  const base = await realpath(await mkdtemp(join(tmpdir(), "codex-worker-test-")));
  t.after(() => rm(base, { recursive: true, force: true }));
  const repo = join(base, "contoso", "greetings.git");
  for (const [path, content] of Object.entries(files)) {
    await mkdir(dirname(join(repo, path)), { recursive: true });
    await writeFile(join(repo, path), content);
  }
  const options = { cwd: repo, env: { PATH: process.env.PATH, HOME: base, GIT_CONFIG_NOSYSTEM: "1" }, signal: new AbortController().signal };
  const git = (...args: string[]) => runChecked("git", args, options);
  const commit = async () => {
    await git("add", ".");
    await git("-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "-q", "-m", "change");
    return (await git("rev-parse", "HEAD")).trim();
  };
  await git("init", "-q", "-b", "main");
  await git("config", "uploadpack.allowFilter", "true");
  const main = await commit();
  await git("checkout", "-q", "-b", "ready");
  await writeFile(join(repo, "app/src/index.js"), 'import { greet } from "greeter";\nexport const welcome = (name) => greet(name);\n');
  await commit();
  await git("checkout", "-q", "main");
  const tokens: string[] = [];
  return {
    settings: {
      projectEndpoint: "https://example.services.ai.azure.com/api/projects/demo",
      model: "test",
      repositories: ["contoso/greetings"],
      port: 8088,
      gitBaseUrl: `file://${base}`,
      registry: "https://registry.npmjs.org/",
      codex: [process.execPath, fakeCodex, mode],
    },
    commit: main,
    tokens,
  };
}

const job: Job = { repository: "contoso/greetings", ref: "main", directory: "app", package: "greeter", version: "2.0.0" };
const alive = (pid: number) => { try { process.kill(pid, 0); return true; } catch { return false; } };
const signal = () => new AbortController().signal;
const getToken = async () => "entra-token";

/** Returns this process's worker roots so tests can check that each job deletes its own. */
async function roots(): Promise<string[]> {
  return (await readdir(tmpdir())).filter((name) => name.startsWith("codex-upgrade-"));
}

test("runWorker bumps the dependency, lets Codex fix the breakage, and returns the patch", async (t) => {
  const { settings, commit } = await remote(t);
  const before = await roots();
  const progress: string[] = [];

  const result = await runWorker(settings, job, { getToken }, signal(), (message) => progress.push(message));

  assert.equal(result.status, "passed");
  assert.equal(result.commit, commit);
  assert.deepEqual([result.from, result.to, result.codexRan], ["1.0.0", "2.0.0", true]);
  assert.notEqual(result.tests.afterUpgrade.exitCode, 0);
  assert.match(result.tests.afterUpgrade.output, /does not provide an export named 'hello'/);
  assert.equal(result.tests.final.exitCode, 0);
  assert.equal(result.summary, "Renamed hello to greet. Token entra-token.", "Codex got the Entra token through the broker");
  assert.deepEqual(result.changedFiles, ["A\tapp/package-lock.json", "M\tapp/package.json", "M\tapp/src/index.js"], "node_modules is never part of the patch");
  assert.match(result.patch, /-\s+"greeter": "1\.0\.0"\n\+\s+"greeter": "2\.0\.0"/);
  assert.match(result.patch, /\+import \{ greet \} from "greeter";/);
  assert.ok(progress.includes("Codex edited src/index.js (update)."), progress.join("\n"));
  assert.deepEqual(await roots(), before, "the job workspace was deleted");
});

test("runWorker skips Codex when the tests pass after the bump", async (t) => {
  const { settings } = await remote(t, "fail");
  const result = await runWorker(settings, { ...job, ref: "ready" }, { getToken: async () => assert.fail("no token needed") }, signal(), () => {});
  assert.equal(result.status, "passed");
  assert.equal(result.codexRan, false);
  assert.match(result.summary, /no code changes were needed/);
  assert.deepEqual(result.changedFiles, ["A\tapp/package-lock.json", "M\tapp/package.json"]);
});

test("runWorker rejects a Codex run that edits package.json", async (t) => {
  const { settings } = await remote(t, "tamper");
  await assert.rejects(runWorker(settings, job, { getToken }, signal(), () => {}), /Codex changed package\.json or the lockfile/);
});

test("runWorker reports Codex turn failures", async (t) => {
  const { settings } = await remote(t, "fail");
  await assert.rejects(runWorker(settings, job, { getToken }, signal(), () => {}), /Codex failed \(exit 1\): model deployment not found/);
});

test("runWorker rejects requests that do not match the package", async (t) => {
  const { settings } = await remote(t);
  await assert.rejects(runWorker(settings, { ...job, package: "left-pad" }, { getToken }, signal(), () => {}), /left-pad is not a direct dependency/);
  await assert.rejects(runWorker(settings, { ...job, version: "1.0.0" }, { getToken }, signal(), () => {}), /already pinned to 1\.0\.0/);
  await assert.rejects(runWorker(settings, { ...job, directory: "missing" }, { getToken }, signal(), () => {}), /missing is not a directory/);
});

test("cancelling a job kills Codex and its commands and deletes the workspace", async (t) => {
  const { settings } = await remote(t, "hang");
  const before = await roots();
  const controller = new AbortController();
  let commandPid = 0;
  const run = runWorker(settings, job, { getToken }, controller.signal, (message) => {
    const match = /^Codex ran `sleep (\d+)`/.exec(message);
    if (match) {
      commandPid = Number(match[1]);
      controller.abort(new Error("client disconnected"));
    }
  });

  await assert.rejects(run, /client disconnected/);
  assert.ok(commandPid > 0);
  for (let i = 0; i < 50 && alive(commandPid); i++) await new Promise((resolve) => setTimeout(resolve, 10));
  assert.equal(alive(commandPid), false, "the command Codex started was killed");
  assert.deepEqual(await roots(), before, "the job workspace was deleted");
});
