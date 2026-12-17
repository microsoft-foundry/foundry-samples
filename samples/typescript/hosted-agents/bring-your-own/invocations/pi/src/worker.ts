import { lstat, mkdir, mkdtemp, realpath, rm, stat } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join, posix } from "node:path";
import type { Agent } from "./agent.js";
import { runChecked, type CommandOptions } from "./command.js";
import type { Settings } from "./config.js";
import { testFileFor, type Job } from "./request.js";
import { confine, maxReadBytes, runTests } from "./workspace.js";

export interface WorkerResult {
  status: "passed" | "failed";
  repository: string;
  ref: string;
  commit: string;
  target: string;
  testFile: string;
  /** Unified diff that adds the generated test file. */
  patch: string;
  tests: { exitCode: number | null; output: string; durationMs: number };
  summary: string;
}

const gitTimeoutMs = 120_000;

async function clone(settings: Settings, job: Job, root: string, signal: AbortSignal): Promise<string> {
  const workspace = join(root, "repo");
  const home = join(root, "home");
  await mkdir(home);
  const options = (cwd: string): CommandOptions => ({
    cwd,
    signal: AbortSignal.any([signal, AbortSignal.timeout(gitTimeoutMs)]),
    env: {
      PATH: process.env.PATH,
      HOME: home,
      LC_ALL: "C",
      GIT_TERMINAL_PROMPT: "0",
      GIT_CONFIG_NOSYSTEM: "1",
      GIT_CONFIG_GLOBAL: "/dev/null",
    },
  });
  await runChecked("git", ["init", "-q", workspace], options(root));
  const git = (...args: string[]) => runChecked("git", args, options(workspace));
  await git("config", "core.symlinks", "false");
  await git("config", "core.hooksPath", "/dev/null");
  await git("remote", "add", "origin", `${settings.gitBaseUrl}/${job.repository}.git`);
  // Fetch one commit without file contents, then materialize only the target's directory.
  await git("fetch", "-q", "--depth", "1", "--filter=blob:none", "--no-tags", "origin", job.ref);
  const directory = posix.dirname(job.target);
  await git("sparse-checkout", "init", "--cone");
  await git("sparse-checkout", "set", "--", ...(directory === "." ? [] : [directory]));
  await git("checkout", "-q", "--detach", "FETCH_HEAD");
  return workspace;
}

export async function runWorker(
  settings: Settings,
  job: Job,
  agent: Agent,
  signal: AbortSignal,
  onProgress: (message: string) => void,
): Promise<WorkerResult> {
  const root = await realpath(await mkdtemp(join(tmpdir(), "pi-worker-")));
  try {
    onProgress(`Fetching ${job.repository}@${job.ref}.`);
    const workspace = await clone(settings, job, root, signal);
    const git = (...args: string[]) =>
      runChecked("git", args, {
        cwd: workspace,
        signal,
        env: { PATH: process.env.PATH, HOME: join(root, "home"), GIT_CONFIG_NOSYSTEM: "1", GIT_CONFIG_GLOBAL: "/dev/null" },
      });
    const commit = (await git("rev-parse", "HEAD")).trim();

    let source: string;
    try {
      source = await confine(workspace, job.target);
    } catch {
      throw new Error(`${job.target} was not found in ${job.repository}@${commit.slice(0, 12)}.`);
    }
    const info = await stat(source);
    if (!info.isFile() || info.size > maxReadBytes) {
      throw new Error(`${job.target} must be a regular file smaller than ${maxReadBytes} bytes.`);
    }
    const testFile = testFileFor(job.target);
    if (await lstat(join(workspace, testFile)).then(() => true, () => false)) {
      throw new Error(`${testFile} already exists in the repository.`);
    }

    onProgress(`Pi is writing ${testFile}.`);
    const stateDir = join(root, "pi");
    await mkdir(stateDir);
    const summary = await agent({ workspace, stateDir, target: job.target, testFile, signal, onProgress });

    if (!(await lstat(join(workspace, testFile)).then((entry) => entry.isFile(), () => false))) {
      throw new Error(`Pi did not write ${testFile}.`);
    }
    onProgress(`Running ${testFile} for the final result.`);
    const tests = await runTests(workspace, testFile, signal);
    const changes = (await git("status", "--porcelain", "--untracked-files=all")).trim();
    if (changes !== `?? ${testFile}`) {
      throw new Error(`The workspace has unexpected changes: ${changes.slice(0, 500)}`);
    }
    await git("add", "--intent-to-add", "--", testFile);
    const patch = await git("diff", "--no-color", "--no-ext-diff", "--", testFile);

    return {
      status: tests.passed ? "passed" : "failed",
      repository: job.repository,
      ref: job.ref,
      commit,
      target: job.target,
      testFile,
      patch,
      tests: { exitCode: tests.exitCode, output: tests.output, durationMs: tests.durationMs },
      summary,
    };
  } finally {
    await rm(root, { recursive: true, force: true, maxRetries: 3 });
  }
}
