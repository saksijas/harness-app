// Shared validation rules for the hermes-control wire protocol (PROTOCOL.md v1)
// and the sidecar's single MCP tool.

export const PACKET_ID_RE = /^[0-9a-f]{32}$/;
export const CAPABILITY_RE = /^[0-9a-f]{64}$/;
// Team-key shape mirrors manifests.LINEAR_ISSUE_PATTERN in the Python
// orchestrator (INFRA-346): a numeric-leading key (e.g. the installed
// "1ALL" team) is accepted as long as it isn't all-digit, so a purely
// numeric "team key" like "123-4" still refuses. The number-part grammar
// (bare "[0-9]+") is unchanged.
export const ISSUE_ID_RE = /^(?![0-9]+-)[A-Z0-9]+-[0-9]+$/;
export const MAX_LINE_BYTES = 4096;

export const EVENT_KINDS = new Set<string>([
  "HERMES_CORRECTION_READY",
  "HERMES_WORK_READY",
  "HERMES_ASSIGNMENT_READY",
  "HERMES_CONTROL_READY",
  // INFRA-393 slice 2: the durable seat-packet envelope
  // (hermes_orchestrator.claude_seat_adapter.ClaudeCodeSeatAdapter.deliver).
  // Deliberately `HARNESS_`, not `HERMES_` -- the operator's naming
  // correction: the system is Harness, not Hermes. Every kind above is
  // a legacy `HERMES_` name that stays exactly as it is until a
  // separate, tracked rename migrates it.
  "HARNESS_PACKET_READY",
]);

export function isPlainObject(value: unknown): value is Record<string, unknown> {
  return (
    typeof value === "object" &&
    value !== null &&
    !Array.isArray(value)
  );
}

export interface HubControlDetail {
  kind: string;
  summary: string;
}

export interface HubEvent {
  event_id: string;
  kind: string;
  packet_id: string;
  session_id: string;
  issue_id?: string;
  detail?: HubControlDetail;
}

// INFRA-340: the control operation's own kind, carried in the optional
// `detail` object on a HERMES_CONTROL_READY event only (see
// channel_hub.py's `_control_packet_detail`). Deliberately narrow --
// lowercase, dot/underscore-separated identifiers such as
// "children.completed" or "lead_input.received" -- since this rides
// the wire additively and must stay easy to reason about.
export const CONTROL_DETAIL_KIND_RE = /^[a-z_][a-z0-9_.]*$/;
export const MAX_CONTROL_DETAIL_KIND_LENGTH = 64;
export const MAX_CONTROL_DETAIL_SUMMARY_LENGTH = 200;
// eslint-disable-next-line no-control-regex -- deliberately matching C0/DEL.
const CONTROL_CHARACTER_RE = /[\x00-\x1f\x7f]/;

function isValidControlDetail(value: unknown): value is HubControlDetail {
  if (!isPlainObject(value)) return false;
  for (const key of Object.keys(value)) {
    if (key !== "kind" && key !== "summary") return false;
  }

  const kind = value["kind"];
  if (
    typeof kind !== "string" ||
    kind.length < 1 ||
    kind.length > MAX_CONTROL_DETAIL_KIND_LENGTH ||
    !CONTROL_DETAIL_KIND_RE.test(kind)
  ) {
    return false;
  }

  const summary = value["summary"];
  if (
    typeof summary !== "string" ||
    summary.length > MAX_CONTROL_DETAIL_SUMMARY_LENGTH ||
    CONTROL_CHARACTER_RE.test(summary)
  ) {
    return false;
  }

  return true;
}

/**
 * Validate a parsed hub "event" message against PROTOCOL.md's rules.
 * Returns the validated fields on success, or null if the message is a
 * protocol violation and must be treated as such (drop the connection).
 */
export function validateHubEvent(
  msg: unknown,
  expectedSessionId: string
): HubEvent | null {
  if (!isPlainObject(msg)) return null;
  if (msg["op"] !== "event") return null;

  const eventId = msg["event_id"];
  if (typeof eventId !== "string" || eventId.length < 1 || eventId.length > 128) {
    return null;
  }

  const kind = msg["kind"];
  if (typeof kind !== "string" || !EVENT_KINDS.has(kind)) {
    return null;
  }

  const packetId = msg["packet_id"];
  if (typeof packetId !== "string" || !PACKET_ID_RE.test(packetId)) {
    return null;
  }

  const sessionId = msg["session_id"];
  if (typeof sessionId !== "string" || sessionId !== expectedSessionId) {
    return null;
  }

  const issueId = msg["issue_id"];
  if (issueId !== undefined && (typeof issueId !== "string" || !ISSUE_ID_RE.test(issueId))) {
    return null;
  }

  // INFRA-340: `detail` is an additive, OPTIONAL field the hub sends
  // only on HERMES_CONTROL_READY events (channel_hub.py's
  // `_control_packet_detail`). On every other kind it is dropped
  // silently rather than validated or rejected -- a peer that has not
  // learned this field yet (or a hub that never populates it for a
  // given kind) must not be penalized for an unrelated stray key. On
  // HERMES_CONTROL_READY a malformed `detail` IS a protocol violation,
  // exactly like any other malformed field on this envelope.
  let detail: HubControlDetail | undefined;
  if (kind === "HERMES_CONTROL_READY") {
    const rawDetail = msg["detail"];
    if (rawDetail !== undefined) {
      if (!isValidControlDetail(rawDetail)) return null;
      detail = { kind: rawDetail.kind, summary: rawDetail.summary };
    }
  }

  return {
    event_id: eventId,
    kind,
    packet_id: packetId,
    session_id: sessionId,
    ...(issueId === undefined ? {} : { issue_id: issueId }),
    ...(detail === undefined ? {} : { detail }),
  };
}

/**
 * Compose concise operator- and agent-readable content for the client's
 * `notifications/claude/channel` contract. Claude does not expose channel
 * metadata to the model, so the visible line must carry the exact packet id
 * the lead needs for durable intake. Each variant stays short enough for the
 * collapsed cmux row. The
 * client treats a malformed `content` as a ProtocolError that kills
 * the whole stdio connection (observed live), so the sidecar must
 * never hand it one. Returns null when either input would violate the
 * exact envelope grammar — the caller must then drop the notification
 * rather than send it.
 */
export function composeNotificationContent(
  kind: string,
  packetId: string,
  issueId?: string
): string | null {
  if (!EVENT_KINDS.has(kind)) return null;
  if (!PACKET_ID_RE.test(packetId)) return null;
  switch (kind) {
    case "HERMES_ASSIGNMENT_READY":
      return `Assignment ${packetId} ready.`;
    case "HERMES_CORRECTION_READY":
      return `Corrections ${packetId} ready.`;
    case "HERMES_WORK_READY":
      if (issueId !== undefined) {
        if (!ISSUE_ID_RE.test(issueId)) return null;
        return `Work ${issueId} ${packetId}`;
      }
      return `Work ${packetId} ready.`;
    case "HERMES_CONTROL_READY":
      return `Control ${packetId} ready.`;
    case "HARNESS_PACKET_READY":
      return `Packet ${packetId} ready.`;
    default:
      return null;
  }
}

export interface AckToolArgs {
  packet_id: string;
  event_id: string;
}

/**
 * Validate arguments for the hermes_acknowledge_intake tool against its
 * declared inputSchema. Returns the validated args, or an error message
 * describing the first violation found.
 */
export function validateAckArgs(
  args: unknown
): { ok: true; value: AckToolArgs } | { ok: false; message: string } {
  if (!isPlainObject(args)) {
    return { ok: false, message: "arguments must be an object" };
  }

  const keys = Object.keys(args);
  const allowed = new Set(["packet_id", "event_id"]);
  for (const key of keys) {
    if (!allowed.has(key)) {
      return { ok: false, message: `unexpected property: ${key}` };
    }
  }

  const packetId = args["packet_id"];
  if (typeof packetId !== "string") {
    return { ok: false, message: "packet_id is required and must be a string" };
  }
  if (!PACKET_ID_RE.test(packetId)) {
    return { ok: false, message: "packet_id must be 32 lowercase hex characters" };
  }

  const eventId = args["event_id"];
  if (typeof eventId !== "string") {
    return { ok: false, message: "event_id is required and must be a string" };
  }
  if (eventId.length < 1 || eventId.length > 128) {
    return { ok: false, message: "event_id must be between 1 and 128 characters" };
  }

  return { ok: true, value: { packet_id: packetId, event_id: eventId } };
}
