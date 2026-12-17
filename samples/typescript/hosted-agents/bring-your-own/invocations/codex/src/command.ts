import { spawn } from "node:child_process";

export interface CommandOptions {
  cwd: string;
  env: NodeJS.ProcessEnv;
  signal: AbortSignal;
  /** Bytes of combined output kept. When exceeded, the most recent output is kept. */
  maxOutputBytes?: number;
  /** Keep the first `maxOutputBytes` instead of the most recent ones. */
  keepHead?: boolean;
  /** Receives stdout line by line instead of adding it to `output`. */
  onStdoutLine?: (line: string) => void;
}

export interface CommandResult {
  exitCode: number | null;
  signal: NodeJS.Signals | null;
  output: string;
  truncated: boolean;
}

/**
 * Runs a command without a shell in its own process group and kills the whole group on abort.
 * Resolves for any exit code; rejects only when the command cannot start or the signal aborts.
 */
export function runCommand(command: string, args: string[], options: CommandOptions): Promise<CommandResult> {
  options.signal.throwIfAborted();
  const limit = options.maxOutputBytes ?? 64 * 1024;
  return new Promise((resolve, reject) => {
    const child = spawn(command, args, {
      cwd: options.cwd,
      env: options.env,
      detached: true,
      stdio: ["ignore", "pipe", "pipe"],
    });
    let output = Buffer.alloc(0);
    let truncated = false;
    let pending = "";
    const kill = () => {
      if (!child.pid) return;
      try {
        process.kill(-child.pid, "SIGKILL");
      } catch (error) {
        if ((error as NodeJS.ErrnoException).code !== "ESRCH") console.error("Could not kill process group:", error);
      }
    };
    const capture = (chunk: Buffer) => {
      if (options.keepHead && output.length >= limit) {
        truncated = true;
        return;
      }
      output = Buffer.concat([output, chunk]);
      if (output.length > limit) {
        output = options.keepHead ? output.subarray(0, limit) : output.subarray(output.length - limit);
        truncated = true;
      }
    };
    const lines = (chunk: Buffer) => {
      pending += chunk.toString("utf8");
      const parts = pending.split("\n");
      pending = parts.pop() ?? "";
      if (pending.length > 4 * 1024 * 1024) pending = "";
      for (const line of parts) if (line.trim()) options.onStdoutLine?.(line);
    };
    child.stdout.on("data", options.onStdoutLine ? lines : capture);
    child.stderr.on("data", capture);
    options.signal.addEventListener("abort", kill, { once: true });

    let spawnError: Error | undefined;
    child.on("error", (error) => { spawnError = error; });
    // Kill leftover background processes that still hold the pipes open.
    child.on("exit", kill);
    child.on("close", (exitCode, signal) => {
      options.signal.removeEventListener("abort", kill);
      if (spawnError) return reject(spawnError);
      if (options.signal.aborted) return reject(options.signal.reason);
      if (pending.trim()) options.onStdoutLine?.(pending);
      resolve({ exitCode, signal, output: output.toString("utf8"), truncated });
    });
  });
}

/** Runs a command and throws with a short output tail if it fails. */
export async function runChecked(command: string, args: string[], options: CommandOptions): Promise<string> {
  const result = await runCommand(command, args, options);
  if (result.exitCode !== 0) {
    const detail = result.output.trim().slice(-2_000);
    throw new Error(`${command} ${args[0] ?? ""} failed (${result.signal ?? `exit ${result.exitCode}`}): ${detail}`);
  }
  return result.output;
}
