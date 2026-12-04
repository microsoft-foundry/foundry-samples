import assert from "node:assert/strict";
import test from "node:test";
import { runChecked, runCommand } from "./command.js";

const options = (signal = new AbortController().signal) => ({ cwd: process.cwd(), env: {}, signal });

test("runCommand resolves non-zero exits and caps output", async () => {
  const result = await runCommand(
    process.execPath,
    ["-e", "process.stdout.write('x'.repeat(5000)); process.exit(3)"],
    { ...options(), maxOutputBytes: 100 },
  );
  assert.equal(result.exitCode, 3);
  assert.equal(result.output.length, 100);
  assert.equal(result.truncated, true);
  await assert.rejects(runChecked(process.execPath, ["-e", "console.error('boom'); process.exit(2)"], options()), /exit 2\): boom/);
});

test("runCommand kills the process group when aborted", { timeout: 10_000 }, async () => {
  const controller = new AbortController();
  const started = runCommand(
    process.execPath,
    ["-e", "require('child_process').spawn(process.execPath, ['-e', 'setInterval(() => {}, 1000)'], { stdio: 'inherit' }); console.log('ready'); setInterval(() => {}, 1000)"],
    options(controller.signal),
  );
  // The command never exits on its own; abort is the only way the promise settles.
  setImmediate(() => controller.abort(new Error("stop")));
  await assert.rejects(started, /stop/);
});
