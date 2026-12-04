import { existsSync } from "node:fs";
import { writeFile } from "node:fs/promises";
import { dirname, join, relative } from "node:path";
import { runCommand, type CommandResult } from "./command.js";
import type { Settings } from "./config.js";
import { tokenCommandScript, type TokenSource, startTokenBroker } from "./token-broker.js";
import { toToml, type TomlTable } from "./toml.js";

/** Per-job directories. All of them live under one temporary root that is deleted afterward. */
export interface JobPaths {
  /** Package directory inside the checkout: the only writable part of the repository. */
  packageDir: string;
  /** Codex state and `config.toml`. Hidden from model commands. */
  codexHome: string;
  /** HOME for Git and Codex. Hidden from model commands. */
  home: string;
  /** HOME and TMPDIR for sandboxed commands, including npm's cache. */
  scratch: string;
}

export const sandboxProfile = "upgrade";
export const installProfile = "upgrade-install";

/** Files that pin dependency versions. Model commands can read but not change them. */
export const lockedFiles = ["package.json", "package-lock.json", "npm-shrinkwrap.json", "node_modules"];

/** Environment for every sandboxed command. Nothing from the server's environment is inherited. */
export function sandboxEnvironment(paths: JobPaths): Record<string, string> {
  return {
    // The server's Node.js comes first so that npm and tests use it rather than another installed version.
    PATH: [dirname(process.execPath), process.env.PATH ?? "/usr/local/bin:/usr/bin:/bin"].join(":"),
    HOME: paths.scratch,
    TMPDIR: paths.scratch,
    LANG: "C.UTF-8",
    CI: "true",
    NO_COLOR: "1",
    npm_config_cache: join(paths.scratch, ".npm"),
    npm_config_update_notifier: "false",
  };
}

function filesystem(paths: JobPaths, lockDependencies: boolean): TomlTable {
  const entries: TomlTable = { ":root": "read", [paths.packageDir]: "write", [paths.scratch]: "write" };
  for (const file of lockDependencies ? lockedFiles : []) {
    const path = join(paths.packageDir, file);
    if (existsSync(path)) entries[path] = "read";
  }
  const hidden = [paths.codexHome, paths.home, process.env.AZURE_FEDERATED_TOKEN_FILE];
  for (const path of hidden) if (path && existsSync(path)) entries[path] = "none";
  return entries;
}

/** Builds the Codex `config.toml` for one job. */
export function codexConfig(settings: Settings, paths: JobPaths): TomlTable {
  return {
    model_provider: "foundry",
    model: settings.model,
    approval_policy: "never",
    default_permissions: sandboxProfile,
    // Keep the repository's AGENTS.md and project-local config out of the model's instructions.
    project_doc_max_bytes: 0,
    check_for_update_on_startup: false,
    web_search: "disabled",
    analytics: { enabled: false },
    history: { persistence: "none" },
    skills: { include_instructions: false, bundled: { enabled: false } },
    features: { memories: false, hooks: false, plugins: false, apps: false },
    shell_environment_policy: { inherit: "none", set: sandboxEnvironment(paths) },
    model_providers: {
      foundry: {
        name: "Microsoft Foundry",
        base_url: `${settings.projectEndpoint}/openai/v1`,
        wire_api: "responses",
        auth: { command: process.execPath, args: ["-e", tokenCommandScript], refresh_interval_ms: 300_000 },
      },
    },
    permissions: {
      [sandboxProfile]: { filesystem: filesystem(paths, true), network: { enabled: false } },
      // Only the wrapper's `npm install --ignore-scripts` uses this profile.
      [installProfile]: { filesystem: filesystem(paths, false), network: { enabled: true } },
    },
    projects: { [paths.packageDir]: { trust_level: "untrusted" } },
  };
}

/** Writes `config.toml`. Call again after files such as `node_modules` appear so their rules apply. */
export async function writeCodexConfig(settings: Settings, paths: JobPaths): Promise<void> {
  await writeFile(join(paths.codexHome, "config.toml"), toToml(codexConfig(settings, paths)), { mode: 0o600 });
}

function codexEnvironment(paths: JobPaths, extra: Record<string, string> = {}): Record<string, string> {
  return {
    PATH: sandboxEnvironment(paths).PATH,
    HOME: paths.home,
    // Codex refuses to create its helper binaries when CODEX_HOME is under TMPDIR.
    TMPDIR: paths.home,
    CODEX_HOME: paths.codexHome,
    LANG: "C.UTF-8",
    ...extra,
  };
}

/** Runs a command inside the Codex sandbox (bubblewrap and seccomp on Linux) with a permission profile. */
export function runSandboxed(
  settings: Settings,
  paths: JobPaths,
  profile: string,
  command: string[],
  signal: AbortSignal,
): Promise<CommandResult> {
  const [program, ...prefix] = settings.codex;
  // Node.js programs inside the sandbox cannot write to the socket-based stdio that Node.js gives
  // child processes, so relay the command's output through an ordinary pipe inside the sandbox.
  const relay = ["/bin/bash", "-c", 'set -o pipefail; "$@" 2>&1 | cat', "bash", ...command];
  return runCommand(program, [...prefix, "sandbox", "-C", paths.packageDir, "-P", profile, "--", ...relay], {
    cwd: paths.packageDir,
    env: codexEnvironment(paths),
    signal,
    maxOutputBytes: 32 * 1024,
  });
}

export interface CodexRun {
  /** Codex's final message. */
  summary: string;
  usage?: { input_tokens?: number; output_tokens?: number };
}

const clip = (text: string, length: number) => (text.length > length ? `${text.slice(0, length - 1)}…` : text);

/** Turns one `codex exec --json` event into a progress message, or returns undefined to skip it. */
export function describeEvent(event: any, baseDir = ""): string | undefined {
  const item = event?.item;
  if (event?.type !== "item.completed" || !item) return undefined;
  switch (item.type) {
    case "command_execution":
      return `Codex ran \`${clip(String(item.command ?? ""), 200)}\` (exit ${item.exit_code ?? "?"}).`;
    case "file_change":
      return `Codex edited ${(item.changes ?? []).map((change: any) => `${relative(baseDir, String(change.path))} (${change.kind})`).join(", ")}.`;
    case "agent_message":
      return `Codex: ${clip(String(item.text ?? ""), 500)}`;
    case "error":
      return `Codex warning: ${clip(String(item.message ?? ""), 300)}`;
    default:
      return undefined;
  }
}

/** Runs one non-interactive Codex turn with JSON events and a per-job Entra token broker. */
export async function runCodex(
  settings: Settings,
  paths: JobPaths,
  prompt: string,
  getToken: TokenSource,
  signal: AbortSignal,
  onProgress: (message: string) => void,
): Promise<CodexRun> {
  const broker = await startTokenBroker(getToken);
  try {
    let summary = "";
    let usage: CodexRun["usage"];
    let failure: string | undefined;
    const [program, ...prefix] = settings.codex;
    const args = [...prefix, "exec", "--json", "--ephemeral", "--strict-config", "--skip-git-repo-check", "-C", paths.packageDir, prompt];
    const result = await runCommand(program, args, {
      cwd: paths.packageDir,
      env: codexEnvironment(paths, { CODEX_TOKEN_BROKER_URL: broker.url, CODEX_TOKEN_BROKER_SECRET: broker.secret }),
      signal,
      maxOutputBytes: 16 * 1024,
      onStdoutLine: (line) => {
        let event: any;
        try {
          event = JSON.parse(line);
        } catch {
          return;
        }
        if (event.type === "item.completed" && event.item?.type === "agent_message") summary = String(event.item.text ?? "");
        if (event.type === "turn.completed") usage = event.usage;
        if (event.type === "turn.failed") failure = event.error?.message;
        if (event.type === "error") failure = event.message;
        const message = describeEvent(event, paths.packageDir);
        if (message) onProgress(message);
      },
    });
    if (failure || result.exitCode !== 0) {
      const detail = failure ?? result.output.trim().split("\n").filter((line) => !line.includes("codex_models_manager")).slice(-5).join("\n");
      throw new Error(`Codex failed (${result.signal ?? `exit ${result.exitCode}`}): ${clip(detail, 2_000)}`);
    }
    return { summary, usage };
  } finally {
    await broker.close();
  }
}
