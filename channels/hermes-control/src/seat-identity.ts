import { execFileSync } from "node:child_process";
import path from "node:path";

// INFRA-430: the sidecar's identity (HERMES_CONTROL_SESSION, cell,
// generation) is per session and is only ever delivered by the
// session-scoped `--mcp-config channels/<session>.mcp.json` Harness
// composes at launch. A static `hermes-control` entry in a Claude
// profile's own config hands that frozen identity to EVERY session in
// the project — live on 2026-09-21 a lead hosted a sidecar speaking
// for a seat retired five days earlier, was refused by the hub every
// minute, and nothing said so. So before anything else the sidecar
// asks the one thing it can know about its host: the command line of
// its direct parent. This is the same evidence, read the same way, as
// the hub's own seat-process proof
// (`process_identity.names_seat_session`): a `claude` executable in
// the first two tokens plus `--resume`/`--session-id` immediately
// followed by a session UUID.
//
// Correction ec769a6c: `process_identity._selected_sessions` (Python)
// is the SOURCE OF TRUTH for that rule; this stays a twin, not an
// import, because this process runs under node before any Python is
// reachable (it is the MCP server Claude Code spawns, and it must
// refuse a mismatched identity at startup) -- so any change to the
// selector flags, the executable check or the UUID shape must be made
// in both files, and `seat-identity.test.ts` plus
// `tests/test_process_identity.py` are the paired proofs.

const SESSION_SELECTOR_FLAGS = new Set(["--resume", "--session-id"]);
// Codex seats: Codex accepts no session id at launch, so a managed Codex
// seat names its harness session through its per-seat profile,
// `codex -p harness-<seat uuid>` (twin of process_identity's
// _CODEX_PROFILE_FLAGS / _CODEX_SEAT_PROFILE_PREFIX).
const CODEX_PROFILE_FLAGS = new Set(["-p", "--profile"]);
const CODEX_SEAT_PROFILE_PREFIX = "harness-";
const UUID_RE = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;

/**
 * The session a `claude` launch line names, or null when the line is
 * not a claude launch or names no session (a wrapper shell, a test
 * runner, `claude --continue`). Null means "nothing proven": the
 * caller then behaves exactly as it always has.
 */
export function hostSessionFromCommand(command: string): string | null {
  const tokens = command.split(/\s+/).filter((token) => token.length > 0);
  if (tokens.length < 3) {
    return null;
  }
  const head = tokens.slice(0, 2).map((token) => path.basename(token).toLowerCase());
  if (head.some((name) => name.includes("claude"))) {
    for (let index = 0; index < tokens.length - 1; index++) {
      if (SESSION_SELECTOR_FLAGS.has(tokens[index]) && UUID_RE.test(tokens[index + 1])) {
        return tokens[index + 1].toLowerCase();
      }
    }
    return null;
  }
  if (head.some((name) => name === "codex")) {
    for (let index = 0; index < tokens.length - 1; index++) {
      const next = tokens[index + 1];
      if (
        CODEX_PROFILE_FLAGS.has(tokens[index]) &&
        next.startsWith(CODEX_SEAT_PROFILE_PREFIX) &&
        UUID_RE.test(next.slice(CODEX_SEAT_PROFILE_PREFIX.length))
      ) {
        return next.slice(CODEX_SEAT_PROFILE_PREFIX.length).toLowerCase();
      }
    }
  }
  return null;
}

/** The direct parent's full command line, or null when unreadable. */
export function readParentCommand(): string | null {
  try {
    return execFileSync("/bin/ps", ["-ww", "-o", "command=", "-p", String(process.ppid)], {
      encoding: "utf8",
      timeout: 2000,
      stdio: ["ignore", "pipe", "ignore"],
    }).trim();
  } catch {
    return null;
  }
}

/**
 * The session of the claude process hosting this sidecar when it is
 * PROVABLY not `configuredSession`; null when it matches or when
 * nothing can be proven (an unprovable identity must never starve a
 * genuine lead — the hub's seat-process proof takes the same stance).
 */
export function foreignHostSession(
  configuredSession: string,
  parentCommand: string | null = readParentCommand()
): string | null {
  if (parentCommand === null) {
    return null;
  }
  const host = hostSessionFromCommand(parentCommand);
  if (host === null || host === configuredSession.toLowerCase()) {
    return null;
  }
  return host;
}
