import test from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import {
  FakeHub,
  baseEnv,
  fakeClaudeHost,
  makeCapabilityFile,
  sleep,
  spawnSidecar,
} from "./harness.js";
import { hostSessionFromCommand } from "../src/seat-identity.js";

// INFRA-430: on 2026-09-21 a lead (session dd1dd2b4…) hosted a sidecar
// configured for a seat retired five days earlier (cell f99b5162…,
// session 961daddf…, generation 242). It ran, was refused by the hub
// every minute, and nothing said so for fifteen hours.
const CONFIGURED = "961daddf-c0ab-4bb8-8b7f-bfe0152423d0";
const HOST = "dd1dd2b4-fb6c-41e0-8f6d-ce75728f6174";

function envFor(tmpDir: string, socketPath: string, session: string): NodeJS.ProcessEnv {
  return baseEnv({
    HERMES_CONTROL_SOCKET: socketPath,
    HERMES_CONTROL_PROJECT: "agent-orchestration",
    HERMES_CONTROL_CELL: "f99b5162-25b9-4a34-a2a9-e7add7b21e8e",
    HERMES_CONTROL_SESSION: session,
    HERMES_CONTROL_PROFILE: "max-a",
    HERMES_CONTROL_GENERATION: "242",
    HERMES_CONTROL_CAPABILITY_FILE: makeCapabilityFile(tmpDir),
  });
}

test("a sidecar configured for another session than its claude host exits with one line and never registers", async () => {
  const tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), "hc-foreign-"));
  const hub = await FakeHub.create();
  try {
    const sidecar = spawnSidecar(
      envFor(tmpDir, hub.socketPath, CONFIGURED),
      fakeClaudeHost(tmpDir, HOST)
    );
    try {
      sidecar.send({
        jsonrpc: "2.0",
        id: 1,
        method: "initialize",
        params: { protocolVersion: "2025-06-18" },
      });
      const exitCode = await sidecar.waitForExit(5000);
      assert.notEqual(exitCode, 0);
      await sleep(100);
      assert.equal(hub.connections.length, 0, "must never connect to the hub");

      const lines = sidecar.stderr.join("").split("\n").filter((l) => l.length > 0);
      assert.equal(lines.length, 1, `expected exactly one stderr line, got: ${lines.join(" | ")}`);
      const line = lines[0];
      assert.match(line, /^hermes-control: refusing to run: /);
      assert.ok(line.includes(CONFIGURED), "names the configured session");
      assert.ok(line.includes(HOST), "names the hosting session");
      assert.ok(line.includes("f99b5162-25b9-4a34-a2a9-e7add7b21e8e"), "names the configured cell");
      assert.ok(line.includes("generation 242"));
      assert.ok(
        line.includes("static hermes-control MCP entry"),
        "names the cause"
      );
      assert.ok(
        !line.includes("restore-channel") && !line.includes("rehome-lead"),
        "names no repair command: which one applies depends on the host seat's binding state"
      );
      assert.ok(!line.includes("a".repeat(64)), "never echoes the capability");
    } finally {
      sidecar.child.kill();
    }
  } finally {
    await hub.close();
    fs.rmSync(tmpDir, { recursive: true, force: true });
  }
});

test("a sidecar configured for its own claude host's session registers exactly as before", async () => {
  const tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), "hc-own-"));
  const hub = await FakeHub.create();
  try {
    const sidecar = spawnSidecar(
      envFor(tmpDir, hub.socketPath, HOST),
      fakeClaudeHost(tmpDir, HOST)
    );
    try {
      const conn = await hub.nextConnection(5000);
      const register = await conn.waitForLine((m) => m.op === "register", 5000);
      assert.deepEqual(register, {
        op: "register",
        proto: register.proto,
        project: "agent-orchestration",
        cell_id: "f99b5162-25b9-4a34-a2a9-e7add7b21e8e",
        session_id: HOST,
        profile: "max-a",
        generation: 242,
        capability: "a".repeat(64),
      });
      assert.equal(sidecar.stderr.join("").includes("refusing to run"), false);
    } finally {
      sidecar.child.kill();
    }
  } finally {
    await hub.close();
    fs.rmSync(tmpDir, { recursive: true, force: true });
  }
});

test("hostSessionFromCommand mirrors process_identity.names_seat_session", () => {
  // The live shape (cmux's own restore) and Harness's managed launch.
  assert.equal(
    hostSessionFromCommand(`/Users/x/.local/bin/claude --resume ${HOST} --permission-mode bypassPermissions`),
    HOST
  );
  assert.equal(hostSessionFromCommand(`claude --session-id ${HOST} --settings {"a":1}`), HOST);
  // Not a claude launch, no selector, or a selector without a UUID:
  // nothing is proven, so nothing is refused.
  assert.equal(hostSessionFromCommand(`node --test dist/test/x.test.js --resume ${HOST}`), null);
  assert.equal(hostSessionFromCommand("/Users/x/.local/bin/claude --continue"), null);
  assert.equal(hostSessionFromCommand("claude --resume latest"), null);
  // A shell wrapper packs the launch into one argv token; the flat ps
  // text still starts with the shell, never with claude.
  assert.equal(hostSessionFromCommand(`/bin/zsh -lc claude --resume ${HOST}`), null);
  assert.equal(hostSessionFromCommand(""), null);
});

test("hostSessionFromCommand reads a Codex seat's harness session from its profile", () => {
  const codex = "/opt/codex/vendor/aarch64-apple-darwin/bin/codex";
  const bypass = "--dangerously-bypass-approvals-and-sandbox";
  // Both managed shapes: fresh, and resumed under Codex's own native id
  // (which is NOT the harness session and must never be read as one).
  assert.equal(hostSessionFromCommand(`${codex} -p harness-${HOST} ${bypass}`), HOST);
  assert.equal(
    hostSessionFromCommand(`${codex} -p harness-${HOST.toUpperCase()} ${bypass} resume ${CONFIGURED}`),
    HOST
  );
  assert.equal(hostSessionFromCommand(`codex --profile harness-${HOST}`), HOST);
  // Another profile, a non-uuid suffix, a `codex`-substring executable,
  // a Codex resume with no harness profile, a wrapper shell: nobody.
  assert.equal(hostSessionFromCommand(`${codex} -p work-${HOST} ${bypass}`), null);
  assert.equal(hostSessionFromCommand(`${codex} -p harness-latest ${bypass}`), null);
  assert.equal(hostSessionFromCommand(`/bin/mycodex -p harness-${HOST} x`), null);
  assert.equal(hostSessionFromCommand(`${codex} resume ${HOST} x`), null);
  assert.equal(hostSessionFromCommand(`/bin/zsh -lc codex -p harness-${HOST}`), null);
});
