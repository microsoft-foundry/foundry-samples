import assert from "node:assert/strict";
import test from "node:test";
import { runCommand } from "./command.js";

const options = (signal = new AbortController().signal) => ({ cwd: process.cwd(), env: { PATH: process.env.PATH }, signal });
const alive = (pid: number) => { try { process.kill(pid, 0); return true; } catch { return false; } };

test("runCommand kills the whole process group when the signal aborts", async () => {
  const controller = new AbortController();
  let grandchild = 0;
  const script = 'const { spawn } = require("node:child_process"); const c = spawn(process.execPath, ["-e", "setInterval(() => {}, 1000)"], { stdio: "ignore" }); console.log(c.pid); setInterval(() => {}, 1000);';
  const run = runCommand(process.execPath, ["-e", script], {
    ...options(controller.signal),
    onStdoutLine: (line) => { grandchild = Number(line); controller.abort(new Error("client disconnected")); },
  });
  await assert.rejects(run, /client disconnected/);
  assert.ok(grandchild > 0);
  for (let i = 0; i < 50 && alive(grandchild); i++) await new Promise((resolve) => setTimeout(resolve, 10));
  assert.equal(alive(grandchild), false, "the grandchild process was killed with its group");
});

test("runCommand caps output, keeping the tail by default or the head on request", async () => {
  const args = ["-e", 'process.stdout.write("a".repeat(100) + "b".repeat(100))'];
  const tail = await runCommand(process.execPath, args, { ...options(), maxOutputBytes: 10 });
  assert.deepEqual([tail.exitCode, tail.output, tail.truncated], [0, "b".repeat(10), true]);
  const head = await runCommand(process.execPath, args, { ...options(), maxOutputBytes: 10, keepHead: true });
  assert.equal(head.output, "a".repeat(10));
});
