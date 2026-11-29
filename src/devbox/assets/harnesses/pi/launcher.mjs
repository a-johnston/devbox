#!/usr/bin/env node
/**
 * Devbox's Pi entry point: the interactive UI, or an Agent Client Protocol server
 * on stdio (--acp) for coordinators. Keep credentials in Pi's native locked store,
 * independently of the per-instance agent directory. This is deliberately not a
 * replacement for the full Pi CLI (package management, RPC, print mode).
 */
import { readFileSync, realpathSync } from "node:fs";
import { join, resolve } from "node:path";
import { createInterface } from "node:readline/promises";
import { Readable } from "node:stream";
import { fileURLToPath } from "node:url";

const HELP = `Usage: devbox-pi [--append-system-prompt FILE] [--fork SESSION | --acp]

Starts Pi's interactive UI with devbox's shared credential store, or with --acp
serves the Agent Client Protocol on stdio for a coordinator.
DEVBOX_SHARED_AUTH selects the directory containing auth.json and its lock.
Without it, credentials stay in Pi's normal, instance-local agent directory.

Options:
  --append-system-prompt FILE  Append instructions (repeatable)
  --fork SESSION              Fork a saved conversation into the current workspace
  --acp                       Serve ACP on stdio instead of the interactive UI
  --approve / --no-approve    Allow / skip protected project configuration
  --offline                   Disable startup network checks
  --no-extensions              Disable extensions, including built-ins
  --help, -h                  Show this help

Use the ordinary pi command for package management and other CLI modes.
`;

export function parseArgs(args) {
  const options = { prompts: [] };
  for (let i = 0; i < args.length; i++) {
    const arg = args[i];
    if (arg === "--help" || arg === "-h") options.help = true;
    else if (arg === "--offline") options.offline = true;
    else if (arg === "--no-extensions") options.noExtensions = true;
    else if (arg === "--approve") options.projectTrusted = true;
    else if (arg === "--no-approve") options.projectTrusted = false;
    else if (arg === "--acp") options.acp = true;
    else if (arg === "--append-system-prompt" || arg === "--fork") {
      const value = args[++i];
      if (!value || value.startsWith("--"))
        throw new Error(`${arg} requires a file path`);
      if (arg === "--append-system-prompt")
        options.prompts.push(resolve(value));
      else {
        if (options.fork) throw new Error("--fork may only be supplied once");
        options.fork = resolve(value);
      }
    } else
      throw new Error(`Unsupported argument: ${arg}. Run devbox-pi --help.`);
  }
  if (options.acp && options.fork)
    throw new Error("--fork cannot be combined with --acp");
  return options;
}

async function askProjectTrust(cwd) {
  if (!process.stdin.isTTY) return false;
  const input = createInterface({
    input: process.stdin,
    output: process.stdout,
  });
  try {
    const answer = await input.question(
      `Load project settings and executable extensions from ${cwd}? [y/N] `,
    );
    return /^(y|yes)$/i.test(answer.trim());
  } finally {
    input.close();
  }
}

function sharedAuthPath(sdk, env) {
  return join(
    env.DEVBOX_SHARED_AUTH ? resolve(env.DEVBOX_SHARED_AUTH) : sdk.getAgentDir(),
    "auth.json",
  );
}

function credentialsNotice(authPath, env) {
  return `Pi credentials: ${authPath}${env.DEVBOX_SHARED_AUTH ? " (shared by devbox instances)" : " (isolated)"}`;
}

/**
 * The runtime factory both modes share: shared auth, appended instructions, project trust and
 * built-in extensions. `extensions` are added after the built-ins; `confirmTrust` asks when no
 * saved decision or policy applies and the session has no UI of its own.
 */
export function runtimeFactory(
  sdk,
  options,
  env,
  { extensions = [], confirmTrust = askProjectTrust } = {},
) {
  const authPath = sharedAuthPath(sdk, env);
  const appendSystemPrompt = options.prompts.map((file) =>
    readFileSync(file, "utf8"),
  );
  const trustStore = new sdk.ProjectTrustStore(sdk.getAgentDir());
  const trustDecisions = new Map();

  return async ({
    cwd,
    agentDir,
    sessionManager,
    sessionStartEvent,
    projectTrustContext,
  }) => {
    const settingsManager = sdk.SettingsManager.create(cwd, agentDir, {
      projectTrusted: false,
    });
    let projectTrusted = options.projectTrusted ?? trustDecisions.get(cwd);
    if (projectTrusted === undefined) {
      projectTrusted =
        !sdk.hasTrustRequiringProjectResources(cwd) || trustStore.get(cwd);
      // A missing decision may be null or undefined; neither is a refusal.
      if (projectTrusted == null) {
        const policy = settingsManager.getDefaultProjectTrust();
        const confirm = () =>
          projectTrustContext?.hasUI
            ? projectTrustContext.ui.confirm(
                "Trust project?",
                `Load settings and executable extensions from ${cwd}?`,
              )
            : sessionStartEvent
              ? false
              : confirmTrust(cwd);
        projectTrusted =
          policy === "always" || (policy !== "never" && (await confirm()));
      }
      trustDecisions.set(cwd, projectTrusted);
    }
    settingsManager.setProjectTrusted(projectTrusted);
    // Recreated for /new, /resume and /fork too: never fall back to local auth.
    const modelRuntime = await sdk.ModelRuntime.create({
      authPath,
      modelsPath: join(agentDir, "models.json"),
    });
    const services = await sdk.createAgentSessionServices({
      cwd,
      agentDir,
      modelRuntime,
      settingsManager,
      resourceLoaderOptions: {
        appendSystemPrompt,
        noExtensions: options.noExtensions,
        extensionFactories: [
          {
            name: "codemode",
            factory: sdk.createCodemodeExtension(),
            builtin: true,
            replaceable: true,
          },
          {
            name: "tool-search",
            factory: sdk.createToolSearchExtension(),
            builtin: true,
            replaceable: true,
          },
          {
            name: "mcp",
            factory: sdk.createMcpExtension(),
            builtin: true,
            replaceable: true,
          },
          ...extensions,
        ],
      },
    });
    const modelPatterns = settingsManager.getEnabledModels();
    const scope = modelPatterns?.length
      ? await sdk.resolveModelScopeWithDiagnostics(modelPatterns, modelRuntime)
      : { scopedModels: [], diagnostics: [] };
    return {
      ...(await sdk.createAgentSessionFromServices({
        services,
        sessionManager,
        sessionStartEvent,
        scopedModels: scope.scopedModels,
      })),
      services,
      diagnostics: [...services.diagnostics, ...scope.diagnostics],
    };
  };
}

// Exported so tests can exercise launch/replacement wiring without a Pi install
// or a model service. The executable below supplies the actual Pi SDK.
export async function launch(
  sdk,
  options,
  env = process.env,
  cwd = process.cwd(),
) {
  const sessionDir = env.PI_CODING_AGENT_SESSION_DIR;
  const sessionManager = options.fork
    ? sdk.SessionManager.forkFrom(options.fork, cwd, sessionDir)
    : sdk.SessionManager.create(cwd, sessionDir);
  const runtime = await sdk.createAgentSessionRuntime(
    runtimeFactory(sdk, options, env),
    { cwd, agentDir: sdk.getAgentDir(), sessionManager },
  );
  try {
    sdk.initTheme(runtime.services.settingsManager.getTheme());
    console.log(credentialsNotice(sharedAuthPath(sdk, env), env));
    await new sdk.InteractiveMode(runtime, {
      startupDiagnostics: runtime.diagnostics,
      modelFallbackMessage: runtime.modelFallbackMessage,
      autoTrustOnReloadCwd: sdk.hasTrustRequiringProjectResources(cwd)
        ? undefined
        : cwd,
    }).run();
  } finally {
    await runtime.dispose();
  }
}

// ---------------------------------------------------------------------------
// Agent Client Protocol
// ---------------------------------------------------------------------------

const TOOL_KINDS = {
  read: "read",
  edit: "edit",
  write: "edit",
  bash: "execute",
  grep: "search",
  find: "search",
  ls: "search",
};

const MCP_SERVER_NAME = /^[A-Za-z0-9_-]+$/;

/**
 * ACP `mcpServers` as Pi registrations. They are declared directly to the model: a
 * coordinator's tools (such as a workflow transition) must not hide behind codemode.
 */
export function piMcpServers(servers = []) {
  const pairs = (list = []) =>
    Object.fromEntries(list.map(({ name, value }) => [name, value]));
  return servers.map((server) => {
    if (!MCP_SERVER_NAME.test(server.name ?? ""))
      throw new Error(
        `MCP server name ${JSON.stringify(server.name)} must use letters, digits, _ and -`,
      );
    if (server.type === "sse")
      throw new Error(
        `MCP server ${server.name}: SSE is not supported; use Streamable HTTP`,
      );
    const config =
      server.type === "http"
        ? { type: "http", url: server.url, headers: pairs(server.headers) }
        : {
            type: "stdio",
            command: server.command,
            args: server.args ?? [],
            env: pairs(server.env),
          };
    return { name: server.name, config: { ...config, exposure: "direct" } };
  });
}

/** ACP prompt content as one Pi message. Text is sent literally, never as a slash command. */
export function promptText(blocks) {
  return blocks
    .map((block) => {
      if (block.type === "text") return block.text;
      if (block.type === "resource_link")
        return `[${block.name ?? block.uri}](${block.uri})`;
      if (block.type === "resource" && typeof block.resource?.text === "string")
        return `<resource uri="${block.resource.uri}">\n${block.resource.text}\n</resource>`;
      throw new Error(`Unsupported prompt content: ${block.type}`);
    })
    .join("\n\n");
}

function toolText(result) {
  const content = Array.isArray(result?.content) ? result.content : [];
  return content
    .filter((part) => part.type === "text")
    .map((part) => part.text)
    .join("\n");
}

/** One Pi session event as an ACP session update, or undefined when it has none. */
export function acpUpdate(event) {
  // Tool calls nested in another tool's run are that tool's business, not this turn's.
  if (event.parentToolCallId) return undefined;
  if (event.type === "message_update") {
    const delta = event.assistantMessageEvent;
    if (delta?.type === "text_delta")
      return {
        sessionUpdate: "agent_message_chunk",
        content: { type: "text", text: delta.delta },
      };
    if (delta?.type === "thinking_delta")
      return {
        sessionUpdate: "agent_thought_chunk",
        content: { type: "text", text: delta.delta },
      };
    return undefined;
  }
  if (event.type === "tool_execution_start")
    return {
      sessionUpdate: "tool_call",
      toolCallId: event.toolCallId,
      title: event.toolName,
      kind: TOOL_KINDS[event.toolName] ?? "other",
      status: "in_progress",
      rawInput: event.args,
    };
  if (event.type === "tool_execution_end") {
    const text = toolText(event.result);
    return {
      sessionUpdate: "tool_call_update",
      toolCallId: event.toolCallId,
      status: event.isError ? "failed" : "completed",
      rawOutput: event.result,
      ...(text
        ? { content: [{ type: "content", content: { type: "text", text } }] }
        : {}),
    };
  }
  return undefined;
}

/** How the turn ended, from the last assistant message; Pi errors fail the prompt request. */
export function stopReason(cancelled, message) {
  if (cancelled || message?.stopReason === "aborted") return "cancelled";
  if (message?.stopReason === "error")
    throw new Error(message.errorMessage || "Pi stopped with an error");
  if (message?.stopReason === "length") return "max_tokens";
  return "end_turn";
}

/**
 * ACP agent over Pi runtimes: one runtime per ACP session, all sharing the credential store.
 * `notify` sends a `session/update` notification's params.
 */
export class PiAcpAgent {
  constructor(sdk, options, env, notify) {
    this.sdk = sdk;
    this.options = options;
    this.env = env;
    this.notify = notify;
    this.sessions = new Map();
    // Updates keep their order, and a prompt's response follows its updates.
    this.updates = Promise.resolve();
  }

  initialize() {
    return {
      protocolVersion: 1,
      agentInfo: { name: "devbox-pi", version: this.sdk.VERSION ?? "unknown" },
      agentCapabilities: {
        loadSession: false,
        promptCapabilities: {
          image: false,
          audio: false,
          embeddedContext: true,
        },
        mcpCapabilities: { http: true, sse: false },
      },
      authMethods: [],
    };
  }

  send(sessionId, update) {
    this.updates = this.updates
      .then(() => this.notify({ sessionId, update }))
      .catch((error) =>
        console.error(`devbox-pi: session update failed: ${error.message}`),
      );
  }

  async newSession({ cwd, mcpServers }) {
    const servers = piMcpServers(mcpServers);
    const extensions = servers.length
      ? [
          {
            name: "devbox-acp-mcp",
            factory: (pi) => {
              for (const { name, config } of servers)
                pi.registerMcpServer(name, config);
            },
          },
        ]
      : [];
    const runtime = await this.sdk.createAgentSessionRuntime(
      // Never ask: stdin is the protocol stream.
      runtimeFactory(this.sdk, this.options, this.env, {
        extensions,
        confirmTrust: async () => false,
      }),
      {
        cwd,
        agentDir: this.sdk.getAgentDir(),
        sessionManager: this.sdk.SessionManager.create(
          cwd,
          this.env.PI_CODING_AGENT_SESSION_DIR,
        ),
      },
    );
    for (const diagnostic of runtime.diagnostics ?? [])
      console.error(`devbox-pi: ${diagnostic.message ?? diagnostic}`);
    // The ACP session ID stays fixed if an extension command replaces Pi's session.
    const sessionId = runtime.session.sessionId;
    const state = { runtime, running: false, cancelled: false, last: undefined };
    const bind = async () => {
      state.unsubscribe?.();
      // Subscribe before binding, so session_start handlers' events are delivered.
      state.unsubscribe = runtime.session.subscribe((event) => {
        if (
          event.type === "message_end" &&
          event.message?.role === "assistant"
        )
          state.last = event.message;
        const update = acpUpdate(event);
        if (update) this.send(sessionId, update);
      });
      await runtime.session.bindExtensions({
        mode: "rpc",
        onError: (error) =>
          console.error(
            `devbox-pi: extension ${error.extensionPath}: ${error.error}`,
          ),
      });
    };
    runtime.setRebindSession?.(bind);
    await bind();
    this.sessions.set(sessionId, state);
    return { sessionId, configOptions: this.configOptions(state) };
  }

  /** Model and thinking level as ACP select options, read from the live Pi session. */
  configOptions(state) {
    // runtime.session can be replaced (/new, /resume), so never cache it.
    const { session } = state.runtime;
    const key = (model) => `${model.provider}/${model.id}`;
    const options = [];
    const models = session.modelRuntime.getAvailableSnapshot();
    if (models.length)
      options.push({
        id: "model",
        name: "Model",
        category: "model",
        type: "select",
        currentValue: session.model ? key(session.model) : "",
        options: models.map((model) => ({
          value: key(model),
          name: model.name ?? model.id,
        })),
      });
    options.push({
      id: "thought_level",
      name: "Thinking",
      category: "thought_level",
      type: "select",
      currentValue: session.thinkingLevel,
      options: session
        .getAvailableThinkingLevels()
        .map((level) => ({ value: level, name: level })),
    });
    return options;
  }

  async setConfigOption({ sessionId, configId, value }) {
    const state = this.session(sessionId);
    const { session } = state.runtime;
    if (configId === "model") {
      const models = session.modelRuntime.getAvailableSnapshot();
      // Compare whole keys, not split values: model IDs may themselves contain slashes.
      const model = models.find(
        (m) => `${m.provider}/${m.id}` === String(value),
      );
      if (!model)
        throw new Error(
          `Unknown model: ${value}; available: ${models.map((m) => `${m.provider}/${m.id}`).join(", ")}`,
        );
      await session.setModel(model);
    } else if (configId === "thought_level") {
      const levels = session.getAvailableThinkingLevels();
      if (!levels.includes(value))
        throw new Error(
          `Unknown thinking level: ${value}; available: ${levels.join(", ")}`,
        );
      session.setThinkingLevel(value);
    } else throw new Error(`Unknown config option: ${configId}`);
    return { configOptions: this.configOptions(state) };
  }

  session(sessionId) {
    const state = this.sessions.get(sessionId);
    if (!state) throw new Error(`Unknown session: ${sessionId}`);
    return state;
  }

  async prompt({ sessionId, prompt }) {
    const state = this.session(sessionId);
    if (state.running)
      throw new Error("A prompt is already running in this session");
    const text = promptText(prompt);
    Object.assign(state, { running: true, cancelled: false, last: undefined });
    try {
      await state.runtime.session.prompt(text, {
        source: "rpc",
        expandPromptTemplates: false,
      });
      await state.runtime.session.waitForIdle();
    } finally {
      state.running = false;
    }
    await this.updates;
    return { stopReason: stopReason(state.cancelled, state.last) };
  }

  async cancel({ sessionId }) {
    const state = this.sessions.get(sessionId);
    if (!state?.running) return;
    state.cancelled = true;
    await state.runtime.session.abort();
  }

  async dispose() {
    for (const state of this.sessions.values()) {
      state.unsubscribe?.();
      await state.runtime.dispose();
    }
    this.sessions.clear();
  }
}

/** Serve ACP on stdio until the client disconnects. `acp` is the ACP SDK module. */
export async function serveAcp(
  sdk,
  acp,
  options,
  env = process.env,
  stdin = process.stdin,
  stdout = process.stdout,
) {
  // Only protocol messages may reach stdout: the SDK, extensions and notices use stderr.
  const write = stdout.write.bind(stdout);
  stdout.write = (...args) => process.stderr.write(...args);
  const output = new WritableStream({
    write: (chunk) =>
      new Promise((resolve, reject) =>
        write(chunk, (error) => (error ? reject(error) : resolve())),
      ),
  });
  console.error(credentialsNotice(sharedAuthPath(sdk, env), env));
  let connection;
  const agent = new PiAcpAgent(sdk, options, env, (params) =>
    connection.client.notify("session/update", params),
  );
  connection = acp
    .agent()
    .onRequest("initialize", () => agent.initialize())
    .onRequest("session/new", ({ params }) => agent.newSession(params))
    .onRequest("session/prompt", ({ params }) => agent.prompt(params))
    .onRequest("session/set_config_option", ({ params }) =>
      agent.setConfigOption(params),
    )
    .onNotification("session/cancel", ({ params }) => agent.cancel(params))
    .connect(acp.ndJsonStream(output, Readable.toWeb(stdin)));
  try {
    await connection.closed;
  } finally {
    await agent.dispose();
  }
}

async function main() {
  const options = parseArgs(process.argv.slice(2));
  if (options.help) {
    process.stdout.write(HELP);
    return;
  }
  if (options.offline) {
    process.env.PI_OFFLINE = "1";
    process.env.PI_SKIP_VERSION_CHECK = "1";
  }
  const sdk = await import("@earendil-works/pi-coding-agent");
  if (options.acp) {
    await serveAcp(sdk, await import("@agentclientprotocol/sdk"), options);
    // MCP connections and timers must not keep a disconnected server alive.
    process.exit(process.exitCode ?? 0);
  }
  await launch(sdk, options);
}

if (
  process.argv[1] &&
  realpathSync(process.argv[1]) === fileURLToPath(import.meta.url)
) {
  main().catch((error) => {
    console.error(`devbox-pi: ${error.message}`);
    process.exitCode = 1;
  });
}
