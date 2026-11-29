#!/usr/bin/env node
/**
 * Devbox's Claude ACP entry point (`devbox-claude-acp`). claude-agent-acp has no option for
 * extra instructions, but accepts a `systemPrompt` on the requests that open a session. This
 * relays the client's newline-delimited JSON to the adapter and adds devbox's instructions
 * to those requests; all other traffic, and everything the adapter says, passes through
 * untouched. The adapter's stdout and stderr are the wrapper's own.
 */
import { spawn } from "node:child_process";
import { readFileSync, realpathSync } from "node:fs";
import { constants } from "node:os";
import { resolve } from "node:path";
import { StringDecoder } from "node:string_decoder";
import { fileURLToPath } from "node:url";

const DEFAULT_CHILD = ["claude-agent-acp"];
const SESSION_METHODS = new Set([
  "session/new",
  "session/load",
  "session/resume",
  "session/fork",
]);

const HELP = `Usage: devbox-claude-acp [--append-system-prompt FILE]... [-- CHILD [ARGS...]]

Serves the Agent Client Protocol on stdio by relaying to claude-agent-acp (or CHILD),
appending the instructions in each FILE to every session's system prompt.

Options:
  --append-system-prompt FILE  Append instructions (repeatable; files are joined by a blank line)
  --help, -h                   Show this help
`;

export function parseArgs(args) {
  const options = { prompts: [], child: DEFAULT_CHILD };
  for (let i = 0; i < args.length; i++) {
    const arg = args[i];
    if (arg === "--") {
      if (i + 1 < args.length) options.child = args.slice(i + 1);
      break;
    } else if (arg === "--help" || arg === "-h") options.help = true;
    else if (arg === "--append-system-prompt") {
      const value = args[++i];
      if (!value || value.startsWith("--"))
        throw new Error(`${arg} requires a file path`);
      options.prompts.push(resolve(value));
    } else
      throw new Error(
        `Unsupported argument: ${arg}. Run devbox-claude-acp --help.`,
      );
  }
  return options;
}

/**
 * Adds `text` to the system prompt of a client request that opens a session. A client's own
 * prompt keeps its mode (an override stays one, but still carries devbox's constraints); the
 * input is never modified, and any other message is returned as is.
 */
export function injectSystemPrompt(message, text) {
  if (
    !message ||
    typeof message !== "object" ||
    !SESSION_METHODS.has(message.method) ||
    message.id === undefined
  )
    return message;
  const entry = { type: "text", text };
  const existing = message.params?.systemPrompt;
  let systemPrompt;
  if (existing === undefined || existing === null)
    systemPrompt = { mode: "append", content: [entry] };
  else if (typeof existing === "object" && !Array.isArray(existing))
    systemPrompt = {
      ...existing,
      content: [
        ...(Array.isArray(existing.content) ? existing.content : []),
        entry,
      ],
    };
  // Malformed: leave it for the adapter to reject rather than guess what was meant.
  else return message;
  return { ...message, params: { ...message.params, systemPrompt } };
}

/** The line with instructions added, or the original text when it needs no change. */
function rewriteLine(line, text) {
  let message;
  try {
    message = JSON.parse(line);
  } catch {
    return line;
  }
  const rewritten = injectSystemPrompt(message, text);
  return rewritten === message ? line : JSON.stringify(rewritten);
}

/** Relays `input` to `output` a line at a time (terminators preserved), without buffering the stream. */
function relayLines(input, output, transform) {
  const decoder = new StringDecoder("utf8");
  let pending = "";
  let draining = false;
  const write = (chunk) => {
    if (!output.write(chunk) && !draining) {
      draining = true;
      input.pause();
      output.once("drain", () => {
        draining = false;
        input.resume();
      });
    }
  };
  input.on("data", (chunk) => {
    pending += decoder.write(chunk);
    let end;
    while ((end = pending.indexOf("\n")) !== -1) {
      write(transform(pending.slice(0, end)) + "\n");
      pending = pending.slice(end + 1);
    }
  });
  input.on("end", () => {
    pending += decoder.end();
    // An unterminated final line is relayed as it came.
    if (pending) write(transform(pending));
    output.end();
  });
}

function exitStatus(code, signal) {
  if (code !== null) return code;
  return 128 + (constants.signals[signal] ?? 0);
}

export function main(args = process.argv.slice(2)) {
  const options = parseArgs(args);
  if (options.help) {
    process.stdout.write(HELP);
    return;
  }
  const text = options.prompts
    .map((file) => readFileSync(file, "utf8"))
    .join("\n\n");
  const [command, ...childArgs] = options.child;
  const child = spawn(command, childArgs, {
    stdio: ["pipe", "inherit", "inherit"],
  });
  child.on("error", (error) => {
    console.error(`devbox-claude-acp: ${error.message}`);
    process.exit(1);
  });
  // The client may disappear first, or the child may stop reading; its exit decides the outcome.
  child.stdin.on("error", () => {});
  child.on("exit", (code, signal) => process.exit(exitStatus(code, signal)));
  for (const signal of ["SIGINT", "SIGTERM", "SIGHUP"])
    process.on(signal, () => child.kill(signal));
  relayLines(
    process.stdin,
    child.stdin,
    text ? (line) => rewriteLine(line, text) : (line) => line,
  );
}

if (
  process.argv[1] &&
  realpathSync(process.argv[1]) === fileURLToPath(import.meta.url)
) {
  try {
    main();
  } catch (error) {
    console.error(`devbox-claude-acp: ${error.message}`);
    process.exitCode = 1;
  }
}
