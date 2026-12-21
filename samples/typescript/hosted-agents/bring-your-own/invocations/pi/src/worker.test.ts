import assert from "node:assert/strict";
import { access, mkdir, mkdtemp, realpath, rm, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import { dirname, join } from "node:path";
import test from "node:test";
import type { Agent, AgentTask } from "./agent.js";
import { runChecked } from "./command.js";
import type { Settings } from "./config.js";
import { runWorker } from "./worker.js";

const passingTest = `import assert from "node:assert/strict";
import test from "node:test";
import { sum } from "./sum.mjs";
test("adds", () => assert.equal(sum(2, 3), 5));
`;

/** Creates a local Git remote at `<base>/contoso/pricing.git` and returns worker settings for it. */
async function remote(t: test.TestContext): Promise<{ settings: Settings; commit: string }> {
  const base = await realpath(await mkdtemp(join(tmpdir(), "pi-worker-test-")));
  t.after(() => rm(base, { recursive: true, force: true }));
  const repo = join(base, "contoso", "pricing.git");
  const files: Record<string, string> = {
    "README.md": "# Pricing\n",
    "src/sum.mjs": "export const sum = (a, b) => a + b;\n",
    "src/existing.mjs": "export const x = 1;\n",
    "src/existing.pi.test.mjs": "// already tested\n",
    "docs/large.txt": "not needed\n",
  };
  for (const [path, content] of Object.entries(files)) {
    await mkdir(dirname(join(repo, path)), { recursive: true });
    await writeFile(join(repo, path), content);
  }
  const options = { cwd: repo, env: { PATH: process.env.PATH, HOME: base, GIT_CONFIG_NOSYSTEM: "1" }, signal: new AbortController().signal };
  const git = (...args: string[]) => runChecked("git", args, options);
  await git("init", "-q", "-b", "main");
  await git("config", "uploadpack.allowFilter", "true");
  await git("add", ".");
  await git("-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "-q", "-m", "initial");
  const commit = (await git("rev-parse", "HEAD")).trim();
  return {
    settings: {
      projectEndpoint: "https://example.services.ai.azure.com/api/projects/demo",
      model: "test",
      repositories: ["contoso/pricing"],
      port: 8088,
      gitBaseUrl: `file://${base}`,
    },
    commit,
  };
}

function writingAgent(content: string, inspect?: (task: AgentTask) => Promise<void>): Agent & { tasks: AgentTask[] } {
  const tasks: AgentTask[] = [];
  const agent = async (task: AgentTask) => {
    tasks.push(task);
    await inspect?.(task);
    await writeFile(join(task.workspace, task.testFile), content);
    return "Covered sum.";
  };
  return Object.assign(agent, { tasks });
}

const exists = (path: string) => access(path).then(() => true, () => false);
const signal = () => new AbortController().signal;

test("runWorker returns a patch and the authoritative test result, then deletes the workspace", async (t) => {
  const { settings, commit } = await remote(t);
  const agent = writingAgent(passingTest, async (task) => {
    assert.equal(await exists(join(task.workspace, "README.md")), true);
    assert.equal(await exists(join(task.workspace, "docs", "large.txt")), false, "sparse checkout skips other directories");
  });
  const progress: string[] = [];

  const result = await runWorker(settings, { repository: "contoso/pricing", ref: "main", target: "src/sum.mjs" }, agent, signal(), (message) => progress.push(message));

  assert.equal(result.status, "passed");
  assert.equal(result.commit, commit);
  assert.equal(result.testFile, "src/sum.pi.test.mjs");
  assert.equal(result.summary, "Covered sum.");
  assert.equal(result.tests.exitCode, 0);
  assert.match(result.patch, /^\+\+\+ b\/src\/sum\.pi\.test\.mjs$/m);
  assert.match(result.patch, /^\+test\("adds"/m);
  assert.deepEqual(progress, [
    "Fetching contoso/pricing@main.",
    "Pi is writing src/sum.pi.test.mjs.",
    "Running src/sum.pi.test.mjs for the final result.",
  ]);
  assert.equal(await exists(dirname(agent.tasks[0].workspace)), false);
});

test("runWorker reports failing generated tests as a failed result", async (t) => {
  const { settings } = await remote(t);
  const agent = writingAgent(`import test from "node:test";\ntest("fails", () => { throw new Error("nope"); });\n`);
  const result = await runWorker(settings, { repository: "contoso/pricing", ref: "HEAD", target: "src/sum.mjs" }, agent, signal(), () => {});
  assert.equal(result.status, "failed");
  assert.equal(result.tests.exitCode, 1);
  assert.match(result.tests.output, /nope/);
});

test("runWorker rejects invalid targets and unexpected workspace changes", async (t) => {
  const { settings } = await remote(t);
  const job = (target: string, ref = "main") => ({ repository: "contoso/pricing", ref, target });
  const agent = writingAgent(passingTest);
  await assert.rejects(runWorker(settings, job("src/missing.mjs"), agent, signal(), () => {}), /was not found/);
  await assert.rejects(runWorker(settings, job("src/existing.mjs"), agent, signal(), () => {}), /already exists/);
  await assert.rejects(runWorker(settings, job("src/sum.mjs", "no-such-branch"), agent, signal(), () => {}), /git fetch failed/);
  assert.equal(agent.tasks.length, 0);

  const silent: Agent = async () => "Did nothing.";
  await assert.rejects(runWorker(settings, job("src/sum.mjs"), silent, signal(), () => {}), /did not write src\/sum\.pi\.test\.mjs/);
  const extra = writingAgent(passingTest, (task) => writeFile(join(task.workspace, "src", "sum.mjs"), "changed"));
  await assert.rejects(runWorker(settings, job("src/sum.mjs"), extra, signal(), () => {}), /unexpected changes: M src\/sum\.mjs/);
});

test("runWorker stops and cleans up when the invocation is cancelled", async (t) => {
  const { settings } = await remote(t);
  const controller = new AbortController();
  let workspace = "";
  const agent: Agent = async (task) => {
    workspace = task.workspace;
    controller.abort(new Error("Invocation client disconnected."));
    task.signal.throwIfAborted();
    return "unreachable";
  };
  await assert.rejects(
    runWorker(settings, { repository: "contoso/pricing", ref: "main", target: "src/sum.mjs" }, agent, controller.signal, () => {}),
    /client disconnected/,
  );
  assert.equal(await exists(dirname(workspace)), false);
});
