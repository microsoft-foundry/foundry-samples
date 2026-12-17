import { constants } from "node:fs";
import { access, open, readdir, readFile, realpath, stat } from "node:fs/promises";
import { dirname, isAbsolute, join, relative, resolve, sep } from "node:path";
import {
  createLsToolDefinition,
  createReadToolDefinition,
  createWriteToolDefinition,
  defineTool,
} from "@earendil-works/pi-coding-agent";
import { runCommand } from "./command.js";

export const maxReadBytes = 256 * 1024;
export const maxTestFileBytes = 64 * 1024;
const testTimeoutMs = 60_000;
const maxTestOutputBytes = 32 * 1024;

export interface TestRun {
  passed: boolean;
  exitCode: number | null;
  output: string;
  durationMs: number;
}

function hiddenFromModel(name: string): boolean {
  return name === ".git" || name.startsWith(".env");
}

/**
 * Resolves symlinks and verifies that a path stays inside the workspace root and outside `.git`
 * and `.env*`. `root` must already be a real path.
 */
export async function confine(root: string, path: string): Promise<string> {
  const real = await realpath(resolve(root, path));
  const rel = relative(root, real);
  if (rel === ".." || rel.startsWith(`..${sep}`) || isAbsolute(rel) || rel.split(sep).some(hiddenFromModel)) {
    throw new Error("Path is outside the workspace.");
  }
  return real;
}

/** Pi's read, ls, and write tools with file operations confined to the workspace. */
export function createWorkspaceTools(root: string, testFile: string) {
  const testPath = join(root, testFile);
  const read = createReadToolDefinition(root, {
    autoResizeImages: false,
    operations: {
      access: async (path) => access(await confine(root, path), constants.R_OK),
      readFile: async (path) => {
        const real = await confine(root, path);
        const info = await stat(real);
        if (!info.isFile()) throw new Error("Only regular files can be read.");
        if (info.size > maxReadBytes) throw new Error(`Files larger than ${maxReadBytes} bytes cannot be read.`);
        return readFile(real);
      },
    },
  });
  const ls = createLsToolDefinition(root, {
    operations: {
      exists: async (path) => confine(root, path).then(() => true, () => false),
      stat: async (path) => stat(await confine(root, path)),
      readdir: async (path) => (await readdir(await confine(root, path))).filter((name) => !hiddenFromModel(name)),
    },
  });
  const write = createWriteToolDefinition(root, {
    operations: {
      mkdir: async (dir) => {
        if (resolve(dir) !== dirname(testPath)) throw new Error(`Only ${testFile} can be written.`);
      },
      writeFile: async (path, content) => {
        if (resolve(path) !== testPath) throw new Error(`Only ${testFile} can be written.`);
        if (Buffer.byteLength(content) > maxTestFileBytes) {
          throw new Error(`The test file must be smaller than ${maxTestFileBytes} bytes.`);
        }
        if ((await realpath(dirname(testPath))) !== dirname(testPath)) {
          throw new Error("The test file directory must not be a symbolic link.");
        }
        const file = await open(
          testPath,
          constants.O_WRONLY | constants.O_CREAT | constants.O_TRUNC | constants.O_NOFOLLOW,
          0o644,
        );
        try {
          await file.writeFile(content);
        } finally {
          await file.close();
        }
      },
    },
  });
  return [defineTool(read), defineTool(ls), defineTool(write)];
}

/**
 * Runs one test file with the Node test runner under the Node permission model: read access to
 * the workspace only, and no writes, network, child processes, or inherited environment.
 */
export async function runTests(root: string, testFile: string, signal: AbortSignal): Promise<TestRun> {
  const started = performance.now();
  const timeout = AbortSignal.timeout(testTimeoutMs);
  try {
    const result = await runCommand(
      process.execPath,
      [
        "--permission",
        `--allow-fs-read=${root}`,
        "--test",
        "--test-isolation=none",
        "--test-reporter=spec",
        testFile,
      ],
      {
        cwd: root,
        env: { NO_COLOR: "1", NODE_ENV: "test" },
        signal: AbortSignal.any([signal, timeout]),
        maxOutputBytes: maxTestOutputBytes,
      },
    );
    const output = result.truncated ? `${result.output}\n[output truncated]` : result.output;
    return {
      passed: result.exitCode === 0 && !result.truncated,
      exitCode: result.exitCode,
      output,
      durationMs: Math.round(performance.now() - started),
    };
  } catch (error) {
    if (signal.aborted || !timeout.aborted) throw error;
    return {
      passed: false,
      exitCode: null,
      output: `The test run exceeded ${testTimeoutMs / 1000} seconds and was stopped.`,
      durationMs: Math.round(performance.now() - started),
    };
  }
}
