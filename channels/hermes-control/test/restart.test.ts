import test from "node:test";
import assert from "node:assert/strict";
import { startFixture, initializeSidecar } from "./setup.js";
import { FakeHub, sleep } from "./harness.js";

// These tests exercise INFRA-278: after the Hermes-control hub is
// restarted (its listener goes away and comes back up at the exact
// same socket path), the sidecar must re-register with its unchanged
// identity and resume normal event/ack flow with no operator action,
// and must never lose or duplicate an event or an acknowledgment
// across the restart. `FakeHub.stopListening()` simulates the hub
// process dying (destroys every accepted connection and closes the
// listener without touching the socket path on disk), and
// `FakeHub.createAt(path)` simulates a fresh hub incarnation binding
// to that same path afterward — exactly what the real daemon does on
// restart.

test("hub restart: sidecar reconnects unprompted, re-registers with the identical identity, and acknowledges a replayed event exactly once", async () => {
  const fx = await startFixture();
  let hub2: FakeHub | null = null;
  try {
    await initializeSidecar(fx.sidecar);

    const first = await fx.hub.nextConnection();
    const registerMsg1 = await first.waitForLine((m) => m.op === "register");
    first.send({ op: "registered", proto: 1 });
    await sleep(100);

    // The hub process dies: its listener and every accepted
    // connection disappear. No operator/harness action follows.
    await fx.hub.stopListening();

    // A new hub incarnation comes up at the exact same socket path.
    hub2 = await FakeHub.createAt(fx.hub.socketPath);

    const second = await hub2.nextConnection();
    const registerMsg2 = await second.waitForLine((m) => m.op === "register");

    // Same cell/session/profile/generation identity as the very first
    // registration, with no operator action in between.
    assert.equal(registerMsg2.project, registerMsg1.project);
    assert.equal(registerMsg2.cell_id, registerMsg1.cell_id);
    assert.equal(registerMsg2.session_id, registerMsg1.session_id);
    assert.equal(registerMsg2.profile, registerMsg1.profile);
    assert.equal(registerMsg2.generation, registerMsg1.generation);
    assert.equal(registerMsg2.cell_id, "cell-1");
    assert.equal(registerMsg2.session_id, fx.session);
    assert.equal(registerMsg2.profile, "profile-1");
    assert.equal(registerMsg2.generation, 3);

    second.send({ op: "registered", proto: 1 });
    await sleep(100);

    // The new hub replays a pending event from before the restart.
    const packetId = "a".repeat(32);
    second.send({
      op: "event",
      event_id: "evt-restart-1",
      kind: "HERMES_WORK_READY",
      packet_id: packetId,
      session_id: fx.session,
    });

    const notif = await fx.sidecar.nextMessage(
      (m) => m.method === "notifications/claude/channel"
    );
    assert.equal(notif.params.meta.event_id, "evt-restart-1");

    fx.sidecar.send({
      jsonrpc: "2.0",
      id: 801,
      method: "tools/call",
      params: {
        name: "hermes_acknowledge_intake",
        arguments: { packet_id: packetId, event_id: "evt-restart-1" },
      },
    });

    const ackLine = await second.waitForLine((m) => m.op === "ack");
    assert.deepEqual(ackLine, {
      op: "ack",
      event_id: "evt-restart-1",
      packet_id: packetId,
      session_id: fx.session,
    });
    second.send({ op: "ack_ok", event_id: "evt-restart-1" });

    const resp = await fx.sidecar.nextMessage((m) => m.id === 801);
    assert.equal(resp.result.isError, undefined);
    assert.deepEqual(resp.result.content, [
      { type: "text", text: "acknowledged evt-restart-1" },
    ]);

    // Acknowledged exactly once: only one "ack" line was ever sent to
    // the post-restart hub for this event.
    const ackCount = second.lines.filter((l) => {
      const parsed = JSON.parse(l);
      return parsed.op === "ack" && parsed.event_id === "evt-restart-1";
    }).length;
    assert.equal(ackCount, 1);
  } finally {
    if (hub2) await hub2.stopListening();
    await fx.teardown();
  }
});

test("hub restart with a terminal refusal: the sidecar parks (no reconnect storm) and only retries after parkedRetryMs, registering once the hub accepts", async () => {
  const fx = await startFixture({ HERMES_CONTROL_PARK_RETRY_MS: "300" });
  try {
    await initializeSidecar(fx.sidecar);

    const first = await fx.hub.nextConnection();
    await first.waitForLine((m) => m.op === "register");
    first.send({ op: "registered", proto: 1 });
    await sleep(100);

    // The hub comes back up after a restart, but this time refuses
    // the sidecar's registration for a reason no fast retry can cure
    // (e.g. a stale binding generation carried over the restart).
    first.send({ op: "refused", reason: "stale binding generation" });

    // The MCP server must remain fully responsive while parked.
    fx.sidecar.send({ jsonrpc: "2.0", id: 802, method: "ping" });
    const pong = await fx.sidecar.nextMessage((m) => m.id === 802);
    assert.deepEqual(pong.result, {});

    // Comfortably inside the 300ms park interval: no second
    // connection attempt yet.
    await sleep(120);
    assert.equal(
      fx.hub.connections.length,
      1,
      "must not reconnect on the fast ladder after a terminal refusal"
    );
    assert.equal(fx.sidecar.child.exitCode, null);

    // After parkedRetryMs elapses, the sidecar retries on its own —
    // no operator action — and the hub now accepts.
    const second = await fx.hub.nextConnection(2500);
    const reregister = await second.waitForLine((m) => m.op === "register");
    assert.equal(reregister.session_id, fx.session);
    second.send({ op: "registered", proto: 1 });
    await sleep(100);

    assert.equal(
      fx.hub.connections.length,
      2,
      "expected exactly one retry after the park interval"
    );
    assert.equal(fx.sidecar.child.exitCode, null);
  } finally {
    await fx.teardown();
  }
});

test("two hub restarts in a row: exactly one connection attempt per hub incarnation, never two live sockets at once", async () => {
  const fx = await startFixture();
  let hub2: FakeHub | null = null;
  let hub3: FakeHub | null = null;
  try {
    await initializeSidecar(fx.sidecar);

    const first = await fx.hub.nextConnection();
    await first.waitForLine((m) => m.op === "register");
    first.send({ op: "registered", proto: 1 });
    await sleep(100);

    // First restart.
    await fx.hub.stopListening();
    hub2 = await FakeHub.createAt(fx.hub.socketPath);
    const second = await hub2.nextConnection();
    await second.waitForLine((m) => m.op === "register");
    second.send({ op: "registered", proto: 1 });
    await sleep(150);
    assert.equal(
      hub2.connections.length,
      1,
      "exactly one connection attempt against the first restarted hub incarnation"
    );

    // Second restart, back to back.
    await hub2.stopListening();
    hub3 = await FakeHub.createAt(fx.hub.socketPath);
    const third = await hub3.nextConnection();
    await third.waitForLine((m) => m.op === "register");
    third.send({ op: "registered", proto: 1 });
    await sleep(150);
    assert.equal(
      hub3.connections.length,
      1,
      "exactly one connection attempt against the second restarted hub incarnation"
    );

    assert.equal(fx.sidecar.child.exitCode, null);
  } finally {
    if (hub2) await hub2.stopListening();
    if (hub3) await hub3.stopListening();
    await fx.teardown();
  }
});

test("an ack in flight when the hub restarts is not lost: the retried ack after reconnect succeeds exactly once", async () => {
  const fx = await startFixture();
  let hub2: FakeHub | null = null;
  try {
    await initializeSidecar(fx.sidecar);

    const first = await fx.hub.nextConnection();
    await first.waitForLine((m) => m.op === "register");
    first.send({ op: "registered", proto: 1 });
    await sleep(100);

    const packetId = "b".repeat(32);
    first.send({
      op: "event",
      event_id: "evt-inflight-1",
      kind: "HERMES_WORK_READY",
      packet_id: packetId,
      session_id: fx.session,
    });
    await fx.sidecar.nextMessage((m) => m.method === "notifications/claude/channel");

    // The lead acknowledges, but the hub is torn down (restart)
    // before it can answer ack_ok/ack_refused.
    fx.sidecar.send({
      jsonrpc: "2.0",
      id: 803,
      method: "tools/call",
      params: {
        name: "hermes_acknowledge_intake",
        arguments: { packet_id: packetId, event_id: "evt-inflight-1" },
      },
    });
    await first.waitForLine((m) => m.op === "ack" && m.event_id === "evt-inflight-1");

    await fx.hub.stopListening();

    // The interrupted tools/call must fail closed rather than hang
    // forever or silently succeed.
    const resp1 = await fx.sidecar.nextMessage((m) => m.id === 803);
    assert.equal(resp1.result.isError, true);
    assert.equal(
      resp1.result.content[0].text,
      "channel unavailable: not connected to hub"
    );

    // New hub incarnation comes up and replays the still-unacknowledged
    // event (from its point of view the ack never happened).
    hub2 = await FakeHub.createAt(fx.hub.socketPath);
    const second = await hub2.nextConnection();
    await second.waitForLine((m) => m.op === "register");
    second.send({ op: "registered", proto: 1 });
    await sleep(100);

    second.send({
      op: "event",
      event_id: "evt-inflight-1",
      kind: "HERMES_WORK_READY",
      packet_id: packetId,
      session_id: fx.session,
    });
    // Already shown once by this sidecar process; must not re-surface
    // as a second visible notification.
    await assert.rejects(
      () => fx.sidecar.nextMessage((m) => m.method === "notifications/claude/channel", 300),
      /timed out/
    );

    // The lead retries the ack tool call for the same event.
    fx.sidecar.send({
      jsonrpc: "2.0",
      id: 804,
      method: "tools/call",
      params: {
        name: "hermes_acknowledge_intake",
        arguments: { packet_id: packetId, event_id: "evt-inflight-1" },
      },
    });

    const ackLine = await second.waitForLine((m) => m.op === "ack");
    assert.deepEqual(ackLine, {
      op: "ack",
      event_id: "evt-inflight-1",
      packet_id: packetId,
      session_id: fx.session,
    });
    second.send({ op: "ack_ok", event_id: "evt-inflight-1" });

    const resp2 = await fx.sidecar.nextMessage((m) => m.id === 804);
    assert.equal(resp2.result.isError, undefined);
    assert.deepEqual(resp2.result.content, [
      { type: "text", text: "acknowledged evt-inflight-1" },
    ]);

    // Exactly one ack line reached the post-restart hub for this event.
    const ackCount = second.lines.filter((l) => {
      const parsed = JSON.parse(l);
      return parsed.op === "ack" && parsed.event_id === "evt-inflight-1";
    }).length;
    assert.equal(ackCount, 1);
  } finally {
    if (hub2) await hub2.stopListening();
    await fx.teardown();
  }
});
