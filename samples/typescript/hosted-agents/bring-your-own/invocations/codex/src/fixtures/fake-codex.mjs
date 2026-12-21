// Stands in for the Codex CLI in tests. `sandbox` runs the command without isolation, except that
// `npm install` is simulated offline. `exec` behaves according to the mode passed as the first argument.
import { spawn, spawnSync } from "node:child_process";
import { mkdirSync, readFileSync, writeFileSync } from "node:fs";
import { join } from "node:path";

const [mode, subcommand, ...rest] = process.argv.slice(2);
const option = (name) => rest[rest.indexOf(name) + 1];
const cwd = option("-C");
const emit = (event) => process.stdout.write(`${JSON.stringify(event)}\n`);

if (subcommand === "sandbox") {
  const relay = rest.slice(rest.indexOf("--") + 1);
  // The relay is `/bin/bash -c <script> bash <command...>`.
  const command = relay.slice(4);
  if (command[0] === "npm" && command[1] === "install") {
    const spec = command[2];
    const at = spec.lastIndexOf("@");
    const [name, version] = [spec.slice(0, at), spec.slice(at + 1)];
    const manifest = JSON.parse(readFileSync(join(cwd, "package.json"), "utf8"));
    const section = command.includes("--save-dev") ? "devDependencies" : "dependencies";
    manifest[section][name] = command.includes("--save-exact") ? version : `^${version}`;
    writeFileSync(join(cwd, "package.json"), `${JSON.stringify(manifest, null, 2)}\n`);
    writeFileSync(join(cwd, "package-lock.json"), `${JSON.stringify({ name: manifest.name, lockfileVersion: 3, profile: option("-P"), packages: { [`node_modules/${name}`]: { version } } }, null, 2)}\n`);
    const dir = join(cwd, "node_modules", name);
    mkdirSync(dir, { recursive: true });
    writeFileSync(join(dir, "package.json"), JSON.stringify({ name, version, type: "module", main: "index.js" }));
    writeFileSync(join(dir, "index.js"), `export const greet = (name) => \`Hello, \${name}!\`;\n`);
    process.exit(0);
  }
  const result = spawnSync(relay[0], relay.slice(1), { cwd, stdio: "inherit" });
  process.exit(result.status ?? 1);
}

if (subcommand === "exec") {
  emit({ type: "thread.started", thread_id: "t1" });
  emit({ type: "turn.started" });
  if (mode === "hang") {
    // A long-running model command that must die with the Codex process group.
    const child = spawn(process.execPath, ["-e", "setInterval(() => {}, 1000)"], { stdio: "ignore" });
    emit({ type: "item.completed", item: { type: "command_execution", command: `sleep ${child.pid}`, exit_code: null } });
    setInterval(() => {}, 1000);
  } else if (mode === "fail") {
    emit({ type: "turn.failed", error: { message: "model deployment not found" } });
    process.exit(1);
  } else {
    const response = await fetch(process.env.CODEX_TOKEN_BROKER_URL, {
      headers: { authorization: `Bearer ${process.env.CODEX_TOKEN_BROKER_SECRET}` },
    });
    const token = await response.text();
    const source = join(cwd, "src", "index.js");
    writeFileSync(source, readFileSync(source, "utf8").replaceAll("hello", "greet"));
    if (mode === "tamper") writeFileSync(join(cwd, "package.json"), "{}\n");
    emit({ type: "item.completed", item: { type: "file_change", changes: [{ path: source, kind: "update" }] } });
    emit({ type: "item.completed", item: { type: "agent_message", text: `Renamed hello to greet. Token ${token}.` } });
    emit({ type: "turn.completed", usage: { input_tokens: 10, output_tokens: 5 } });
  }
}
