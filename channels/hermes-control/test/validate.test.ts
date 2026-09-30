import test from "node:test";
import assert from "node:assert/strict";
import {
  ISSUE_ID_RE,
  validateHubEvent,
  composeNotificationContent,
} from "../src/validate.js";

// INFRA-346: the installed Linear project's team key is numeric-leading
// (e.g. "1ALL", as in "1ALL-3275"). ISSUE_ID_RE must accept that shape
// consistently with letter-leading keys, while still refusing a purely
// numeric "team key", lowercase, empty, or hyphen-bounded input -- the
// same bounded acceptance the Python orchestrator's manifests/worktrees/
// channel_hub validators enforce.

test("ISSUE_ID_RE accepts a numeric-leading team key", () => {
  assert.match("1ALL-3275", ISSUE_ID_RE);
});

test("ISSUE_ID_RE still accepts letter-leading team keys", () => {
  for (const good of ["INFRA-201", "ENG-9", "OLD-3150"]) {
    assert.match(good, ISSUE_ID_RE);
  }
});

test("ISSUE_ID_RE still refuses malformed identifiers", () => {
  for (const bad of ["1all-1", "123-4", "-1", "INFRA-", "eng-9", "ENG9"]) {
    assert.doesNotMatch(bad, ISSUE_ID_RE);
  }
});

test("validateHubEvent accepts a HERMES_WORK_READY event carrying a numeric-leading issue_id", () => {
  const packetId = "a".repeat(32);
  const result = validateHubEvent(
    {
      op: "event",
      event_id: "evt-1",
      kind: "HERMES_WORK_READY",
      packet_id: packetId,
      session_id: "sess-1",
      issue_id: "1ALL-3275",
    },
    "sess-1"
  );
  assert.deepEqual(result, {
    event_id: "evt-1",
    kind: "HERMES_WORK_READY",
    packet_id: packetId,
    session_id: "sess-1",
    issue_id: "1ALL-3275",
  });
});

test("validateHubEvent accepts a HARNESS_PACKET_READY event (INFRA-393 slice 2)", () => {
  const packetId = "a".repeat(32);
  const result = validateHubEvent(
    {
      op: "event",
      event_id: "evt-1",
      kind: "HARNESS_PACKET_READY",
      packet_id: packetId,
      session_id: "sess-1",
    },
    "sess-1"
  );
  assert.deepEqual(result, {
    event_id: "evt-1",
    kind: "HARNESS_PACKET_READY",
    packet_id: packetId,
    session_id: "sess-1",
  });
});

test("validateHubEvent still refuses a purely numeric team key as issue_id", () => {
  const packetId = "a".repeat(32);
  const result = validateHubEvent(
    {
      op: "event",
      event_id: "evt-1",
      kind: "HERMES_WORK_READY",
      packet_id: packetId,
      session_id: "sess-1",
      issue_id: "123-4",
    },
    "sess-1"
  );
  assert.equal(result, null);
});

test("composeNotificationContent renders the numeric-leading issue_id on the wire", () => {
  const packetId = "b".repeat(32);
  assert.equal(
    composeNotificationContent("HERMES_WORK_READY", packetId, "1ALL-3275"),
    `Work 1ALL-3275 ${packetId}`
  );
});

// INFRA-340: optional `detail` on HERMES_CONTROL_READY events only
// (channel_hub.py's `_control_packet_detail`) -- {kind, summary}, both
// bounded strings. Absent, it stays valid; malformed, it invalidates
// the whole event exactly like any other malformed field; on any other
// kind it is dropped rather than validated.

test("validateHubEvent accepts a HERMES_CONTROL_READY event with a well-formed detail", () => {
  const packetId = "a".repeat(32);
  const result = validateHubEvent(
    {
      op: "event",
      event_id: "evt-1",
      kind: "HERMES_CONTROL_READY",
      packet_id: packetId,
      session_id: "sess-1",
      detail: { kind: "children.completed", summary: "8 complete, 1 outstanding" },
    },
    "sess-1"
  );
  assert.deepEqual(result, {
    event_id: "evt-1",
    kind: "HERMES_CONTROL_READY",
    packet_id: packetId,
    session_id: "sess-1",
    detail: { kind: "children.completed", summary: "8 complete, 1 outstanding" },
  });
});

test("validateHubEvent accepts a HERMES_CONTROL_READY event with no detail at all", () => {
  const packetId = "a".repeat(32);
  const result = validateHubEvent(
    {
      op: "event",
      event_id: "evt-1",
      kind: "HERMES_CONTROL_READY",
      packet_id: packetId,
      session_id: "sess-1",
    },
    "sess-1"
  );
  assert.deepEqual(result, {
    event_id: "evt-1",
    kind: "HERMES_CONTROL_READY",
    packet_id: packetId,
    session_id: "sess-1",
  });
  assert.ok(!("detail" in (result as object)));
});

test("validateHubEvent refuses a HERMES_CONTROL_READY event with an empty detail.kind", () => {
  const packetId = "a".repeat(32);
  const result = validateHubEvent(
    {
      op: "event",
      event_id: "evt-1",
      kind: "HERMES_CONTROL_READY",
      packet_id: packetId,
      session_id: "sess-1",
      detail: { kind: "", summary: "anything" },
    },
    "sess-1"
  );
  assert.equal(result, null);
});

test("validateHubEvent refuses a HERMES_CONTROL_READY event with an over-length detail.kind", () => {
  const packetId = "a".repeat(32);
  const result = validateHubEvent(
    {
      op: "event",
      event_id: "evt-1",
      kind: "HERMES_CONTROL_READY",
      packet_id: packetId,
      session_id: "sess-1",
      detail: { kind: "a".repeat(65), summary: "anything" },
    },
    "sess-1"
  );
  assert.equal(result, null);
});

test("validateHubEvent refuses a HERMES_CONTROL_READY event with a badly-shaped detail.kind", () => {
  const packetId = "a".repeat(32);
  for (const badKind of ["Children.Completed", "1children", "children completed", "children-completed"]) {
    const result = validateHubEvent(
      {
        op: "event",
        event_id: "evt-1",
        kind: "HERMES_CONTROL_READY",
        packet_id: packetId,
        session_id: "sess-1",
        detail: { kind: badKind, summary: "anything" },
      },
      "sess-1"
    );
    assert.equal(result, null, `expected ${JSON.stringify(badKind)} to be refused`);
  }
});

test("validateHubEvent refuses a HERMES_CONTROL_READY event with an over-length detail.summary", () => {
  const packetId = "a".repeat(32);
  const result = validateHubEvent(
    {
      op: "event",
      event_id: "evt-1",
      kind: "HERMES_CONTROL_READY",
      packet_id: packetId,
      session_id: "sess-1",
      detail: { kind: "children.completed", summary: "x".repeat(201) },
    },
    "sess-1"
  );
  assert.equal(result, null);
});

test("validateHubEvent refuses a HERMES_CONTROL_READY event with control characters in detail.summary", () => {
  const packetId = "a".repeat(32);
  const result = validateHubEvent(
    {
      op: "event",
      event_id: "evt-1",
      kind: "HERMES_CONTROL_READY",
      packet_id: packetId,
      session_id: "sess-1",
      detail: { kind: "children.completed", summary: "8 complete\n1 outstanding" },
    },
    "sess-1"
  );
  assert.equal(result, null);
});

test("validateHubEvent refuses a HERMES_CONTROL_READY event with an unexpected key inside detail", () => {
  const packetId = "a".repeat(32);
  const result = validateHubEvent(
    {
      op: "event",
      event_id: "evt-1",
      kind: "HERMES_CONTROL_READY",
      packet_id: packetId,
      session_id: "sess-1",
      detail: { kind: "children.completed", summary: "ok", extra: "nope" },
    },
    "sess-1"
  );
  assert.equal(result, null);
});

test("validateHubEvent refuses a HERMES_CONTROL_READY event whose detail is not an object", () => {
  const packetId = "a".repeat(32);
  const result = validateHubEvent(
    {
      op: "event",
      event_id: "evt-1",
      kind: "HERMES_CONTROL_READY",
      packet_id: packetId,
      session_id: "sess-1",
      detail: "children.completed: 8 complete",
    },
    "sess-1"
  );
  assert.equal(result, null);
});

test("validateHubEvent drops (rather than rejects) a detail object on a non-control kind", () => {
  const packetId = "a".repeat(32);
  const result = validateHubEvent(
    {
      op: "event",
      event_id: "evt-1",
      kind: "HERMES_ASSIGNMENT_READY",
      packet_id: packetId,
      session_id: "sess-1",
      // Malformed by HERMES_CONTROL_READY's own rules -- must still be
      // silently dropped, not treated as a protocol violation, since
      // `detail` is only ever meaningful on HERMES_CONTROL_READY.
      detail: { kind: "", summary: "x".repeat(500) },
    },
    "sess-1"
  );
  assert.deepEqual(result, {
    event_id: "evt-1",
    kind: "HERMES_ASSIGNMENT_READY",
    packet_id: packetId,
    session_id: "sess-1",
  });
  assert.ok(!("detail" in (result as object)));
});

test("composeNotificationContent for Control is unchanged by the detail field", () => {
  const packetId = "c".repeat(32);
  assert.equal(
    composeNotificationContent("HERMES_CONTROL_READY", packetId),
    `Control ${packetId} ready.`
  );
});
