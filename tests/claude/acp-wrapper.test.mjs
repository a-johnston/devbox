import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import { mkdtempSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { test } from "node:test";
import { fileURLToPath } from "node:url";
import {
  injectSystemPrompt,
  parseArgs,
} from "../../src/devbox/assets/harnesses/claude/acp-wrapper.mjs";

const WRAPPER = fileURLToPath(
  new URL(
    "../../src/devbox/assets/harnesses/claude/acp-wrapper.mjs",
    import.meta.url,
  ),
);

function temp(t) {
  const dir = mkdtempSync(join(tmpdir(), "devbox-claude-acp-test-"));
  t.after(() => rmSync(dir, { recursive: true, force: true }));
  return dir;
}

const request = (method, params, id = 1) => ({
  jsonrpc: "2.0",
  id,
  method,
  params,
});

test("a session request without a system prompt gets an appended one", () => {
  for (const method of [
    "session/new",
    "session/load",
    "session/resume",
    "session/fork",
  ]) {
    const result = injectSystemPrompt(request(method, { cwd: "/w" }), "RULES");
    assert.deepEqual(result.params, {
      cwd: "/w",
      systemPrompt: {
        mode: "append",
        content: [{ type: "text", text: "RULES" }],
      },
    });
    assert.equal(result.method, method);
    assert.equal(result.id, 1);
  }
});

test("a request without params still gets the instructions", () => {
  const result = injectSystemPrompt(request("session/new", undefined), "RULES");
  assert.deepEqual(result.params.systemPrompt.content, [
    { type: "text", text: "RULES" },
  ]);
});

test("a client's system prompt keeps its mode and gains the instructions last", () => {
  for (const mode of ["append", "override"]) {
    const original = {
      mode,
      content: [{ type: "text", text: "client" }],
    };
    const message = request("session/new", { systemPrompt: original });
    const result = injectSystemPrompt(message, "RULES");
    assert.deepEqual(result.params.systemPrompt, {
      mode,
      content: [
        { type: "text", text: "client" },
        { type: "text", text: "RULES" },
      ],
    });
    // The input is not modified.
    assert.equal(original.content.length, 1);
  }
});

test("other traffic is returned unchanged", () => {
  const messages = [
    request("session/prompt", { sessionId: "s", prompt: [] }),
    request("initialize", { protocolVersion: 1 }),
    { jsonrpc: "2.0", method: "session/new", params: {} }, // notification: no id
    { jsonrpc: "2.0", id: 1, result: { sessionId: "s" } }, // response
    "not an object",
    null,
  ];
  for (const message of messages) {
    assert.equal(injectSystemPrompt(message, "RULES"), message);
  }
});

test("parseArgs separates prompt files from the child's argv", () => {
  assert.deepEqual(parseArgs([]), { prompts: [], child: ["claude-agent-acp"] });
  const options = parseArgs([
    "--append-system-prompt",
    "a.md",
    "--append-system-prompt",
    "b.md",
    "--",
    "node",
    "fake.mjs",
    "--append-system-prompt",
  ]);
  assert.equal(options.prompts.length, 2);
  assert.match(options.prompts[0], /a\.md$/);
  assert.deepEqual(options.child, [
    "node",
    "fake.mjs",
    "--append-system-prompt",
  ]);
  assert.throws(() => parseArgs(["--append-system-prompt"]), /requires a file/);
  assert.throws(() => parseArgs(["--nope"]), /Unsupported argument/);
});

/** A child that records every line it receives (as `got:<line>`), emits an stderr marker and exits as told. */
function fakeChild(dir, { exitCode = 0 } = {}) {
  const file = join(dir, "child.mjs");
  writeFileSync(
    file,
    `
import { createInterface } from "node:readline";
console.error("child-stderr");
const rl = createInterface({ input: process.stdin });
rl.on("line", (line) => process.stdout.write("got:" + line + "\\n"));
rl.on("close", () => process.exit(${exitCode}));
`,
  );
  return file;
}

function run(args, input, { hold = false } = {}) {
  const child = spawn(process.execPath, [WRAPPER, ...args], {
    stdio: ["pipe", "pipe", "pipe"],
  });
  let stdout = "";
  let stderr = "";
  child.stdout.setEncoding("utf8").on("data", (d) => (stdout += d));
  child.stderr.setEncoding("utf8").on("data", (d) => (stderr += d));
  const done = new Promise((resolve) =>
    child.on("close", (code, signal) =>
      resolve({ code, signal, stdout, stderr }),
    ),
  );
  if (input !== undefined) child.stdin.write(input);
  if (!hold) child.stdin.end();
  return { child, done, output: () => stdout };
}

test("the relay injects instructions on session/new and leaves other lines byte-identical", async (t) => {
  const dir = temp(t);
  const prompts = join(dir, "env.md");
  const second = join(dir, "more.md");
  writeFileSync(prompts, "FIRST");
  writeFileSync(second, "SECOND");
  const odd = '{ "jsonrpc":"2.0",  "id":2,"method":"session/prompt","params":{"x":1} }';
  const lines = [
    '{"jsonrpc":"2.0","id":1,"method":"session/new","params":{"cwd":"/w"}}',
    odd,
    "not json at all",
    "",
  ];
  const { done } = run(
    [
      "--append-system-prompt",
      prompts,
      "--append-system-prompt",
      second,
      "--",
      process.execPath,
      fakeChild(dir),
    ],
    lines.join("\n") + "\n",
  );
  const result = await done;
  assert.equal(result.code, 0);
  const out = result.stdout.split("\n").filter(Boolean);
  const first = JSON.parse(out[0].slice("got:".length));
  assert.equal(first.params.cwd, "/w");
  assert.deepEqual(first.params.systemPrompt, {
    mode: "append",
    content: [{ type: "text", text: "FIRST\n\nSECOND" }],
  });
  assert.equal(out[1], "got:" + odd);
  assert.equal(out[2], "got:not json at all");
  assert.match(result.stderr, /child-stderr/);
});

test("without prompt files nothing is injected", async (t) => {
  const dir = temp(t);
  const line =
    '{"jsonrpc":"2.0","id":1,"method":"session/new","params":{"cwd":"/w"}}';
  const { done } = run(["--", process.execPath, fakeChild(dir)], line + "\n");
  const result = await done;
  assert.equal(result.stdout, "got:" + line + "\n");
});

test("the child's exit status becomes the wrapper's", async (t) => {
  const dir = temp(t);
  const { done } = run(
    ["--", process.execPath, fakeChild(dir, { exitCode: 7 })],
    "{}\n",
  );
  assert.equal((await done).code, 7);
});

test("responses stream back before the client closes stdin", async (t) => {
  const dir = temp(t);
  const { child, done, output } = run(
    ["--", process.execPath, fakeChild(dir)],
    '{"id":1}\n',
    { hold: true },
  );
  const deadline = Date.now() + 5000;
  while (!output().includes('got:{"id":1}\n')) {
    assert.ok(Date.now() < deadline, "no streamed response");
    await new Promise((r) => setTimeout(r, 20));
  }
  // Ending stdin closes the child's, which then exits.
  child.stdin.end();
  assert.equal((await done).code, 0);
});

test("the wrapper exits when the child exits, even if stdin stays open", async (t) => {
  const dir = temp(t);
  const file = join(dir, "quit.mjs");
  writeFileSync(file, "process.exit(3);\n");
  const { child, done } = run(["--", process.execPath, file], undefined, {
    hold: true,
  });
  t.after(() => child.kill());
  assert.equal((await done).code, 3);
});

test("a child that cannot be started fails clearly", async () => {
  const { done } = run(["--", "/nonexistent/devbox-child"], undefined);
  const result = await done;
  assert.equal(result.code, 1);
  assert.match(result.stderr, /devbox-claude-acp: .*devbox-child/);
});

test("a missing prompt file fails before starting the child", async (t) => {
  const dir = temp(t);
  const { done } = run(
    [
      "--append-system-prompt",
      join(dir, "absent.md"),
      "--",
      process.execPath,
      fakeChild(dir),
    ],
    "{}\n",
  );
  const result = await done;
  assert.equal(result.code, 1);
  assert.match(result.stderr, /devbox-claude-acp: .*absent\.md/);
  assert.equal(result.stdout, "");
});

test("flooding a slow child neither warns about listeners nor loses lines", async (t) => {
  const dir = temp(t);
  const file = join(dir, "slow.mjs");
  writeFileSync(
    file,
    `
import { createInterface } from "node:readline";
// Not reading for a while makes the wrapper's writes back up.
await new Promise((resolve) => setTimeout(resolve, 500));
let count = 0;
const rl = createInterface({ input: process.stdin });
rl.on("line", () => count++);
rl.on("close", () => { process.stdout.write("count:" + count + "\\n"); process.exit(0); });
`,
  );
  // The child's pipe takes ~128 KB before writes report backpressure. A short first line keeps that
  // point inside a later chunk, so one chunk holds many backpressured writes.
  const first = '{"a":"' + "x".repeat(990) + '"}\n';
  const rest = '{"a":10}\n'.repeat(25_000);
  const { child, done } = run(["--", process.execPath, file], first, { hold: true });
  await new Promise((r) => setTimeout(r, 100));
  child.stdin.end(rest);
  const result = await done;
  assert.equal(result.code, 0);
  assert.doesNotMatch(result.stderr, /MaxListenersExceededWarning/);
  assert.equal(result.stdout, "count:25001\n");
});
