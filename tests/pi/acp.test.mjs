import assert from "node:assert/strict";
import { mkdtempSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { Readable } from "node:stream";
import { test } from "node:test";
import {
  PiAcpAgent,
  acpUpdate,
  parseArgs,
  piMcpServers,
  promptText,
  serveAcp,
  stopReason,
} from "../../src/devbox/assets/harnesses/pi/launcher.mjs";

function temp(t) {
  const dir = mkdtempSync(join(tmpdir(), "devbox-pi-acp-test-"));
  t.after(() => rmSync(dir, { recursive: true, force: true }));
  return dir;
}

const assistant = (stopReason, extra = {}) => ({
  type: "message_end",
  message: { role: "assistant", stopReason, ...extra },
});
const text = (delta) => ({
  type: "message_update",
  assistantMessageEvent: { type: "text_delta", delta },
});

const MODELS = [
  { provider: "openai", id: "gpt-6.2-sol", name: "GPT 6.2 Sol" },
  { provider: "anthropic", id: "claude-x", name: "Claude X" },
];

class FakeSession {
  constructor(id, script) {
    this.sessionId = id;
    this.script = script;
    this.listeners = new Set();
    this.prompts = [];
    this.model = MODELS[0];
    this.thinkingLevel = "medium";
    this.modelRuntime = { getAvailableSnapshot: () => MODELS };
    this.setModelCalls = [];
  }
  getAvailableThinkingLevels() {
    return ["off", "low", "medium", "high"];
  }
  async setModel(model) {
    this.setModelCalls.push(model);
    this.model = model;
  }
  setThinkingLevel(level) {
    this.thinkingLevel = level;
  }
  subscribe(listener) {
    this.listeners.add(listener);
    return () => this.listeners.delete(listener);
  }
  emit(event) {
    for (const listener of this.listeners) listener(event);
  }
  async bindExtensions(bindings) {
    this.bindings = bindings;
  }
  async prompt(text, options) {
    this.prompts.push({ text, options });
    await this.script(this);
  }
  async waitForIdle() {}
  async abort() {
    this.aborted = true;
    this.release?.();
  }
}

function fakeSdk(agentDir, script) {
  const calls = {
    models: [],
    services: [],
    managers: [],
    trusted: [],
    disposed: 0,
    sessions: [],
  };
  const sdk = {
    VERSION: "9.9.9",
    getAgentDir: () => agentDir,
    ProjectTrustStore: class {
      get() {
        return null;
      }
    },
    // Untrusted project resources with an "ask" policy: ACP must refuse, not read stdin.
    hasTrustRequiringProjectResources: () => true,
    SettingsManager: {
      create: () => ({
        getEnabledModels: () => undefined,
        getDefaultProjectTrust: () => "ask",
        setProjectTrusted: (value) => calls.trusted.push(value),
      }),
    },
    SessionManager: {
      create: (...args) => {
        calls.managers.push(args);
        return { args };
      },
    },
    ModelRuntime: {
      create: async (options) => {
        calls.models.push(options);
        return options;
      },
    },
    createCodemodeExtension: () => () => {},
    createToolSearchExtension: () => () => {},
    createMcpExtension: () => () => {},
    createAgentSessionServices: async (options) => {
      calls.services.push(options);
      return { ...options, diagnostics: [] };
    },
    createAgentSessionFromServices: async () => {
      const session = new FakeSession(`pi-${calls.sessions.length + 1}`, script);
      calls.sessions.push(session);
      return { session };
    },
    createAgentSessionRuntime: async (factory, options) => {
      const created = await factory(options);
      return {
        ...created,
        setRebindSession: (rebind) => {
          calls.rebind = rebind;
        },
        dispose: async () => {
          calls.disposed++;
        },
      };
    },
  };
  return { sdk, calls };
}

function agentFor(t, script = async () => {}) {
  const dir = temp(t);
  const instructions = join(dir, "environment.md");
  writeFileSync(instructions, "Devbox instructions");
  const { sdk, calls } = fakeSdk(join(dir, "agent"), script);
  const updates = [];
  const env = {
    DEVBOX_SHARED_AUTH: join(dir, "shared"),
    PI_CODING_AGENT_SESSION_DIR: join(dir, "sessions"),
  };
  const agent = new PiAcpAgent(
    sdk,
    parseArgs(["--acp", "--append-system-prompt", instructions]),
    env,
    async (params) => {
      // Slow delivery: the prompt response must still wait for every update.
      await new Promise((resolve) => setImmediate(resolve));
      updates.push(params);
    },
  );
  return { agent, calls, updates, dir };
}

test("new sessions offer model and thinking level as config options", async (t) => {
  const { agent } = agentFor(t);
  const { configOptions } = await agent.newSession({ cwd: "/w", mcpServers: [] });
  assert.deepEqual(configOptions, [
    {
      id: "model",
      name: "Model",
      category: "model",
      type: "select",
      currentValue: "openai/gpt-6.2-sol",
      options: [
        { value: "openai/gpt-6.2-sol", name: "GPT 6.2 Sol" },
        { value: "anthropic/claude-x", name: "Claude X" },
      ],
    },
    {
      id: "thought_level",
      name: "Thinking",
      category: "thought_level",
      type: "select",
      currentValue: "medium",
      options: ["off", "low", "medium", "high"].map((l) => ({ value: l, name: l })),
    },
  ]);
});

test("setConfigOption switches the model and thinking level of the live session", async (t) => {
  const { agent, calls } = agentFor(t);
  const { sessionId } = await agent.newSession({ cwd: "/w", mcpServers: [] });
  let result = await agent.setConfigOption({
    sessionId,
    configId: "model",
    value: "anthropic/claude-x",
  });
  assert.deepEqual(calls.sessions[0].setModelCalls, [MODELS[1]]);
  assert.equal(result.configOptions[0].currentValue, "anthropic/claude-x");
  result = await agent.setConfigOption({
    sessionId,
    configId: "thought_level",
    value: "high",
  });
  assert.equal(calls.sessions[0].thinkingLevel, "high");
  assert.equal(result.configOptions[1].currentValue, "high");
  assert.equal(result.configOptions[0].currentValue, "anthropic/claude-x");
});

test("setConfigOption follows a replaced Pi session", async (t) => {
  const { agent, calls } = agentFor(t);
  const { sessionId } = await agent.newSession({ cwd: "/w", mcpServers: [] });
  const replacement = new FakeSession("pi-2", async () => {});
  agent.sessions.get(sessionId).runtime.session = replacement;
  await agent.setConfigOption({ sessionId, configId: "thought_level", value: "low" });
  assert.equal(replacement.thinkingLevel, "low");
  assert.equal(calls.sessions[0].thinkingLevel, "medium");
});

test("setConfigOption rejects unknown values and options", async (t) => {
  const { agent, calls } = agentFor(t);
  const { sessionId } = await agent.newSession({ cwd: "/w", mcpServers: [] });
  await assert.rejects(
    agent.setConfigOption({ sessionId, configId: "model", value: "nope/x" }),
    /Unknown model: nope\/x; available: openai\/gpt-6.2-sol, anthropic\/claude-x/,
  );
  await assert.rejects(
    agent.setConfigOption({ sessionId, configId: "thought_level", value: "extreme" }),
    /Unknown thinking level: extreme; available: off, low, medium, high/,
  );
  await assert.rejects(
    agent.setConfigOption({ sessionId, configId: "mode", value: "x" }),
    /Unknown config option: mode/,
  );
  await assert.rejects(
    agent.setConfigOption({ sessionId: "nope", configId: "model", value: "x/y" }),
    /Unknown session/,
  );
  assert.deepEqual(calls.sessions[0].setModelCalls, []);
  assert.equal(calls.sessions[0].model, MODELS[0]);
});

test("--acp is its own mode and cannot fork", () => {
  assert.equal(parseArgs(["--acp"]).acp, true);
  assert.throws(() => parseArgs(["--acp", "--fork", "/saved.jsonl"]), /--fork/);
});

test("ACP MCP servers become directly exposed Pi registrations", () => {
  assert.deepEqual(
    piMcpServers([
      {
        type: "http",
        name: "smagentic-tools",
        url: "http://192.168.64.1:5000/mcp",
        headers: [{ name: "Authorization", value: "Bearer t" }],
      },
      {
        name: "local_lsp",
        command: "lsp-mcp",
        args: ["--stdio"],
        env: [{ name: "LOG", value: "1" }],
      },
    ]),
    [
      {
        name: "smagentic-tools",
        config: {
          type: "http",
          url: "http://192.168.64.1:5000/mcp",
          headers: { Authorization: "Bearer t" },
          exposure: "direct",
        },
      },
      {
        name: "local_lsp",
        config: {
          type: "stdio",
          command: "lsp-mcp",
          args: ["--stdio"],
          env: { LOG: "1" },
          exposure: "direct",
        },
      },
    ],
  );
  assert.deepEqual(piMcpServers(undefined), []);
  assert.throws(
    () => piMcpServers([{ type: "sse", name: "old", url: "u", headers: [] }]),
    /SSE/,
  );
  assert.throws(
    () => piMcpServers([{ name: "bad name", command: "x", args: [], env: [] }]),
    /letters, digits/,
  );
});

test("prompt content is sent as literal text", () => {
  assert.equal(
    promptText([
      { type: "text", text: "/new is not a command here" },
      { type: "resource_link", uri: "file:///w/a.txt", name: "a.txt" },
      { type: "resource", resource: { uri: "file:///w/b.txt", text: "B" } },
    ]),
    '/new is not a command here\n\n[a.txt](file:///w/a.txt)\n\n<resource uri="file:///w/b.txt">\nB\n</resource>',
  );
  assert.throws(() => promptText([{ type: "image", data: "", mimeType: "image/png" }]), /image/);
});

test("Pi events map to ACP session updates", () => {
  assert.deepEqual(acpUpdate(text("hi")), {
    sessionUpdate: "agent_message_chunk",
    content: { type: "text", text: "hi" },
  });
  assert.equal(
    acpUpdate({
      type: "message_update",
      assistantMessageEvent: { type: "thinking_delta", delta: "hm" },
    }).sessionUpdate,
    "agent_thought_chunk",
  );
  assert.deepEqual(
    acpUpdate({
      type: "tool_execution_start",
      toolCallId: "t1",
      toolName: "bash",
      args: { command: "ls" },
    }),
    {
      sessionUpdate: "tool_call",
      toolCallId: "t1",
      title: "bash",
      kind: "execute",
      status: "in_progress",
      rawInput: { command: "ls" },
    },
  );
  const result = { content: [{ type: "text", text: "boom" }] };
  assert.deepEqual(
    acpUpdate({
      type: "tool_execution_end",
      toolCallId: "t1",
      toolName: "mcp__x__y",
      result,
      isError: true,
    }),
    {
      sessionUpdate: "tool_call_update",
      toolCallId: "t1",
      status: "failed",
      rawOutput: result,
      content: [{ type: "content", content: { type: "text", text: "boom" } }],
    },
  );
  assert.equal(
    acpUpdate({
      type: "tool_execution_start",
      toolCallId: "t2",
      toolName: "read",
      args: {},
      parentToolCallId: "t1",
    }),
    undefined,
  );
  assert.equal(acpUpdate({ type: "agent_settled", aborted: false }), undefined);
});

test("stop reasons come from the last assistant message", () => {
  assert.equal(stopReason(false, { stopReason: "stop" }), "end_turn");
  assert.equal(stopReason(false, undefined), "end_turn");
  assert.equal(stopReason(false, { stopReason: "length" }), "max_tokens");
  assert.equal(stopReason(false, { stopReason: "aborted" }), "cancelled");
  assert.equal(stopReason(true, { stopReason: "stop" }), "cancelled");
  assert.throws(
    () => stopReason(false, { stopReason: "error", errorMessage: "no API key" }),
    /no API key/,
  );
});

test("a session uses shared auth, registers MCP servers and never asks for trust", async (t) => {
  const { agent, calls, dir } = agentFor(t);
  assert.equal(agent.initialize().agentCapabilities.mcpCapabilities.http, true);
  const { sessionId } = await agent.newSession({
    cwd: "/workspace/p",
    mcpServers: [{ type: "http", name: "tools", url: "http://h/mcp", headers: [] }],
  });
  assert.equal(sessionId, "pi-1");
  assert.deepEqual(calls.managers, [["/workspace/p", join(dir, "sessions")]]);
  assert.equal(calls.models[0].authPath, join(dir, "shared/auth.json"));
  assert.deepEqual(calls.trusted, [false]);
  const options = calls.services[0].resourceLoaderOptions;
  assert.deepEqual(options.appendSystemPrompt, ["Devbox instructions"]);
  const registration = options.extensionFactories.at(-1);
  assert.equal(registration.name, "devbox-acp-mcp");
  const registered = [];
  registration.factory({ registerMcpServer: (...args) => registered.push(args) });
  assert.deepEqual(registered, [
    ["tools", { type: "http", url: "http://h/mcp", headers: {}, exposure: "direct" }],
  ]);
  assert.equal(calls.sessions[0].bindings.mode, "rpc");
  await agent.dispose();
  assert.equal(calls.disposed, 1);
});

test("without MCP servers no registration extension is added", async (t) => {
  const { agent, calls } = agentFor(t);
  await agent.newSession({ cwd: "/w", mcpServers: [] });
  assert.deepEqual(
    calls.services[0].resourceLoaderOptions.extensionFactories.map((e) => e.name),
    ["codemode", "tool-search", "mcp"],
  );
});

test("a prompt responds only after its updates, in order", async (t) => {
  const { agent, calls, updates } = agentFor(t, async (session) => {
    session.emit(text("Hello"));
    session.emit(text(", world"));
    session.emit(assistant("stop"));
  });
  const { sessionId } = await agent.newSession({ cwd: "/w", mcpServers: [] });
  const response = await agent.prompt({
    sessionId,
    prompt: [{ type: "text", text: "/hi" }],
  });
  assert.deepEqual(response, { stopReason: "end_turn" });
  assert.deepEqual(
    updates.map((u) => [u.sessionId, u.update.content.text]),
    [
      [sessionId, "Hello"],
      [sessionId, ", world"],
    ],
  );
  assert.deepEqual(calls.sessions[0].prompts, [
    { text: "/hi", options: { source: "rpc", expandPromptTemplates: false } },
  ]);
});

test("cancel ends the running prompt as cancelled; a second prompt is refused", async (t) => {
  const { agent } = agentFor(t, (session) => {
    return new Promise((resolve) => {
      session.release = () => {
        session.emit(assistant("aborted"));
        resolve();
      };
    });
  });
  const { sessionId } = await agent.newSession({ cwd: "/w", mcpServers: [] });
  const running = agent.prompt({ sessionId, prompt: [{ type: "text", text: "go" }] });
  await assert.rejects(
    agent.prompt({ sessionId, prompt: [{ type: "text", text: "again" }] }),
    /already running/,
  );
  await agent.cancel({ sessionId });
  assert.deepEqual(await running, { stopReason: "cancelled" });
  await agent.cancel({ sessionId: "unknown" });
});

test("a Pi error fails the prompt and unknown sessions are rejected", async (t) => {
  const { agent } = agentFor(t, async (session) => {
    session.emit(assistant("error", { errorMessage: "No API key for model" }));
  });
  const { sessionId } = await agent.newSession({ cwd: "/w", mcpServers: [] });
  await assert.rejects(
    agent.prompt({ sessionId, prompt: [{ type: "text", text: "go" }] }),
    /No API key/,
  );
  await assert.rejects(
    agent.prompt({ sessionId: "nope", prompt: [] }),
    /Unknown session/,
  );
});

test("serveAcp keeps stdout for the protocol and disposes on disconnect", async (t) => {
  const dir = temp(t);
  const { sdk, calls } = fakeSdk(join(dir, "agent"), async () => {});
  const written = [];
  const stdout = {
    write: (chunk, callback) => {
      written.push(String(chunk));
      callback?.();
      return true;
    },
  };
  let close;
  const handlers = {};
  const acp = {
    agent: () => {
      const app = {
        onRequest: (method, handler) => ((handlers[method] = handler), app),
        onNotification: (method, handler) => ((handlers[method] = handler), app),
        connect: (stream) => {
          app.stream = stream;
          return {
            client: { notify: async () => {} },
            closed: new Promise((resolve) => (close = resolve)),
          };
        },
      };
      acp.app = app;
      return app;
    },
    ndJsonStream: (output, input) => ({ output, input }),
  };
  const served = serveAcp(sdk, acp, parseArgs(["--acp"]), {}, Readable.from([]), stdout);
  await new Promise((resolve) => setImmediate(resolve));
  assert.deepEqual(Object.keys(handlers).sort(), [
    "initialize",
    "session/cancel",
    "session/new",
    "session/prompt",
    "session/set_config_option",
  ]);
  // Anything else writing to stdout is diverted; the protocol writer still reaches it.
  const original = process.stderr.write;
  const diverted = [];
  process.stderr.write = (chunk) => (diverted.push(String(chunk)), true);
  try {
    stdout.write("stray log\n");
  } finally {
    process.stderr.write = original;
  }
  assert.deepEqual(diverted, ["stray log\n"]);
  const writer = acp.app.stream.output.getWriter();
  await writer.write('{"jsonrpc":"2.0"}\n');
  assert.deepEqual(written, ['{"jsonrpc":"2.0"}\n']);
  await handlers["session/new"]({ params: { cwd: "/w", mcpServers: [] } });
  close();
  await served;
  assert.equal(calls.disposed, 1);
});
