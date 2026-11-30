import assert from "node:assert/strict";
import { mkdir, mkdtemp, readFile, realpath, rm, symlink, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";
import test from "node:test";
import { confine, createWorkspaceTools, runTests } from "./workspace.js";

async function workspace(t: test.TestContext): Promise<{ root: string; outside: string }> {
  const base = await realpath(await mkdtemp(join(tmpdir(), "pi-workspace-test-")));
  t.after(() => rm(base, { recursive: true, force: true }));
  const root = join(base, "repo");
  await mkdir(join(root, "src"), { recursive: true });
  await mkdir(join(root, ".git"));
  await writeFile(join(root, ".git", "config"), "secret");
  await writeFile(join(root, ".env"), "TOKEN=secret");
  await writeFile(join(root, "src", "sum.mjs"), "export const sum = (a, b) => a + b;\n");
  await writeFile(join(base, "outside.txt"), "outside");
  await symlink(join(base, "outside.txt"), join(root, "src", "link.txt"));
  return { root, outside: join(base, "outside.txt") };
}

type Tool = { name: string; execute: (...args: any[]) => Promise<{ content: { type: string; text?: string }[] }> };

async function call(tools: Tool[], name: string, params: object) {
  const tool = tools.find((candidate) => candidate.name === name)!;
  return tool.execute("call-1", params, new AbortController().signal, undefined, undefined);
}

const text = (result: { content: { text?: string }[] }) => result.content.map((item) => item.text ?? "").join("");

test("confine allows workspace files and rejects escapes and hidden files", async (t) => {
  const { root, outside } = await workspace(t);
  assert.equal(await confine(root, "src/sum.mjs"), join(root, "src", "sum.mjs"));
  for (const path of ["../outside.txt", outside, "src/link.txt", ".git/config", ".env", "missing.mjs"]) {
    await assert.rejects(confine(root, path), undefined, path);
  }
});

test("Pi file tools are confined to the workspace and the single test file", async (t) => {
  const { root } = await workspace(t);
  const tools = createWorkspaceTools(root, "src/sum.pi.test.mjs") as unknown as Tool[];

  assert.match(text(await call(tools, "read", { path: "src/sum.mjs" })), /export const sum/);
  await assert.rejects(call(tools, "read", { path: "src/link.txt" }), /outside the workspace/);
  await assert.rejects(call(tools, "read", { path: ".env" }), /outside the workspace/);
  const listing = text(await call(tools, "ls", { path: "." }));
  assert.match(listing, /src\//);
  assert.doesNotMatch(listing, /\.git|\.env/);

  await assert.rejects(call(tools, "write", { path: "src/sum.mjs", content: "x" }), /Only src\/sum\.pi\.test\.mjs/);
  await assert.rejects(call(tools, "write", { path: "../escape.mjs", content: "x" }), /Only src\/sum\.pi\.test\.mjs/);
  await call(tools, "write", { path: "src/sum.pi.test.mjs", content: "// test\n" });
  assert.equal(await readFile(join(root, "src", "sum.pi.test.mjs"), "utf8"), "// test\n");
});

test("runTests runs the test file without network, writes, child processes, or outside reads", async (t) => {
  const { root, outside } = await workspace(t);
  await writeFile(
    join(root, "src", "sum.pi.test.mjs"),
    `import assert from "node:assert/strict";
import { readFileSync, writeFileSync } from "node:fs";
import { execFileSync } from "node:child_process";
import test from "node:test";
import { sum } from "./sum.mjs";

test("sum", () => assert.equal(sum(2, 3), 5));
test("environment is empty", () => assert.equal(process.env.TOKEN, undefined));
test("sandbox denies escapes", async () => {
  assert.throws(() => readFileSync(${JSON.stringify(outside)}), { code: "ERR_ACCESS_DENIED" });
  assert.throws(() => writeFileSync("written.txt", "x"), { code: "ERR_ACCESS_DENIED" });
  assert.throws(() => execFileSync("git", ["--version"]), { code: "ERR_ACCESS_DENIED" });
  await assert.rejects(fetch("http://127.0.0.1/"), (error) => (error.cause ?? error).code === "ERR_ACCESS_DENIED");
});
`,
  );
  const passing = await runTests(root, "src/sum.pi.test.mjs", new AbortController().signal);
  assert.equal(passing.passed, true, passing.output);
  assert.match(passing.output, /pass 3/);

  await writeFile(join(root, "src", "sum.pi.test.mjs"), `import test from "node:test";\ntest("fails", () => { throw new Error("nope"); });\n`);
  const failing = await runTests(root, "src/sum.pi.test.mjs", new AbortController().signal);
  assert.equal(failing.passed, false);
  assert.equal(failing.exitCode, 1);
  assert.match(failing.output, /nope/);
});
