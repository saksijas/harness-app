import fs from "node:fs";
import { CAPABILITY_RE } from "./validate.js";
import { HubClient } from "./hub-client.js";
import { McpServer } from "./mcp.js";
import { foreignHostSession } from "./seat-identity.js";

function fail(message: string): never {
  process.stderr.write(`hermes-control: ${message}\n`);
  process.exit(1);
}

function logContained(prefix: string, err: unknown): void {
  try {
    const detail = err instanceof Error ? err.stack ?? err.message : String(err);
    process.stderr.write(`hermes-control: ${prefix}: ${detail}\n`);
  } catch {
    // Best-effort logging only; if stderr itself is broken there is
    // nothing further we can do here.
  }
}

// The host is the sidecar's only wake channel and it never respawns a
// dead stdio MCP server mid-session: any uncaught exception here would
// permanently sever that channel for the rest of the session. These
// are a last-resort backstop behind the per-call containment in
// hub-client.ts and mcp.ts — contain, log, and keep serving. The only
// path that may still exit the process once running is the MCP stdio
// "close" handler below (the host itself is gone, so there is nothing
// left to keep serving for).
process.on("uncaughtException", (err) => {
  logContained("uncaught exception (contained)", err);
});
process.on("unhandledRejection", (reason) => {
  logContained("unhandled rejection (contained)", reason);
});

function optionalPositiveInteger(name: string, defaultValue: number): number {
  const value = process.env[name];
  if (typeof value !== "string" || value.length === 0) {
    return defaultValue;
  }
  if (!/^\d+$/.test(value) || Number.parseInt(value, 10) <= 0) {
    fail(`environment variable ${name} must be a positive integer`);
  }
  return Number.parseInt(value, 10);
}

function requireNonEmpty(name: string): string {
  const value = process.env[name];
  if (typeof value !== "string" || value.length === 0) {
    fail(`missing required environment variable ${name}`);
  }
  return value as string;
}

function requireAbsolutePath(name: string): string {
  const value = requireNonEmpty(name);
  if (!value.startsWith("/")) {
    fail(`environment variable ${name} must be an absolute path`);
  }
  return value;
}

function requireInteger(name: string): number {
  const value = requireNonEmpty(name);
  if (!/^-?\d+$/.test(value)) {
    fail(`environment variable ${name} must be an integer`);
  }
  return Number.parseInt(value, 10);
}

// Claude Code respawns this stdio MCP server per subagent with the
// identical HERMES_CONTROL_* env as the lead (see INFRA-255): with no
// detection, a child sidecar would attempt to register with the
// lead's exact identity and get displaced on the hub's "only one live
// registration per session" rule, hammering the fast reconnect ladder
// against a refusal that fast-retrying cannot cure. As of this
// writing Claude Code does not document a subagent-identifying
// environment variable (an open feature request asks for one but it
// is neither implemented nor documented), so this list is a
// best-effort set of markers plus one explicit operator/harness
// override. The hub-side "duplicate live registration" refusal (see
// hub-client.ts TERMINAL_REFUSALS) remains the authoritative guard
// regardless of whether any of these are ever set.
const SUBAGENT_ENV_MARKERS = [
  "CLAUDE_AGENT_ID",
  "CLAUDE_CODE_AGENT_ID",
  "CLAUDE_SUBAGENT",
  "HERMES_CONTROL_DISABLE_REGISTRATION",
] as const;

function isSubagentContext(): boolean {
  return SUBAGENT_ENV_MARKERS.some((name) => {
    const value = process.env[name];
    return typeof value === "string" && value.length > 0;
  });
}

function readCapability(path: string): string {
  let raw: string;
  try {
    raw = fs.readFileSync(path, "utf8");
  } catch (err) {
    fail(`unable to read capability file ${path}: ${String(err)}`);
  }
  const capability = raw.trim();
  if (!CAPABILITY_RE.test(capability)) {
    fail(`capability file ${path} does not contain 64 lowercase hex characters`);
  }
  return capability;
}

function main(): void {
  const socketPath = requireAbsolutePath("HERMES_CONTROL_SOCKET");
  const project = requireNonEmpty("HERMES_CONTROL_PROJECT");
  const cell = requireNonEmpty("HERMES_CONTROL_CELL");
  const session = requireNonEmpty("HERMES_CONTROL_SESSION");
  const profile = requireNonEmpty("HERMES_CONTROL_PROFILE");
  const generation = requireInteger("HERMES_CONTROL_GENERATION");
  const capabilityFile = requireAbsolutePath("HERMES_CONTROL_CAPABILITY_FILE");
  // INFRA-430: refuse to run with an identity that is not this
  // session's own (see seat-identity.ts). The env is read exactly once,
  // here, so this is the only place an identity can enter the process.
  // One line naming both identities and the cause, then exit, so the
  // host seat honestly has NO channel instead of one the hub refuses
  // forever. The repair depends on that seat's own binding state, which
  // this process cannot read, so no command is named here: Harness
  // files the `channel.blocked` receipt that names it.
  const hostSession = foreignHostSession(session);
  if (hostSession !== null) {
    fail(
      `refusing to run: configured for session ${session} (cell ${cell}, ` +
        `generation ${generation}) but hosted by claude session ${hostSession}; ` +
        "this identity belongs to another seat (a static hermes-control MCP entry " +
        "in the Claude profile config, not the session's own --mcp-config) — remove " +
        `that entry; session ${hostSession} then has no hermes-control channel until ` +
        "Harness relaunches it in place"
    );
  }
  const capability = readCapability(capabilityFile);
  // Not part of the documented sidecar configuration (PROTOCOL.md):
  // an internal knob so tests don't have to wait a full minute for
  // the parked retry cadence. Absent in normal operation, where the
  // 60s default applies.
  const parkedRetryMs = optionalPositiveInteger("HERMES_CONTROL_PARK_RETRY_MS", 60000);
  const onLog = (message: string): void => {
    process.stderr.write(`${message}\n`);
  };

  let mcp: McpServer | null = null;

  const hub = new HubClient({
    socketPath,
    project,
    cell,
    session,
    profile,
    generation,
    capability,
    parkedRetryMs,
    readCapability: () => {
      // A reissued capability heals a running session on the next
      // registration attempt; a failed re-read falls back to the
      // startup value rather than killing the channel.
      const raw = fs.readFileSync(capabilityFile, "utf8").trim();
      return CAPABILITY_RE.test(raw) ? raw : "";
    },
    onEvent: (kind, packetId, eventId, issueId) => {
      mcp?.notifyChannelEvent(kind, packetId, eventId, issueId);
    },
    onLog,
  });

  mcp = new McpServer(hub, onLog);

  if (isSubagentContext()) {
    // Skip registration entirely: no connect(), no socket, no
    // reconnect timer ever created. Tools are still served normally;
    // the ack tool simply reports "channel unavailable" (hub state
    // stays "connecting" with no attempt made) since there is nothing
    // for this process to register.
    onLog("hermes-control: subagent context, not registering the lead channel");
  } else {
    hub.start();
  }
  mcp.start(() => {
    onLog("hermes-control: MCP stdio closed; exiting so the hub sees the channel go away");
    process.exit(1);
  });
}

main();
