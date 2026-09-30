import net from "node:net";
import { MAX_LINE_BYTES, validateHubEvent } from "./validate.js";

export interface HubClientOptions {
  socketPath: string;
  project: string;
  cell: string;
  session: string;
  profile: string;
  generation: number;
  capability: string;
  /**
   * Re-read the capability before each registration attempt, so a
   * capability reissued for a running session heals without a process
   * restart. Falls back to the static `capability` when absent or
   * when the read fails.
   */
  readCapability?: () => string;
  /**
   * Cadence for re-attempting registration while parked after a
   * terminal refusal. Defaults to 60s; overridable so tests don't
   * have to wait a full minute.
   */
  parkedRetryMs?: number;
  onEvent: (kind: string, packetId: string, eventId: string, issueId?: string) => void;
  onLog: (message: string) => void;
}

export type AckResult =
  | { kind: "ok" }
  | { kind: "refused"; reason: string }
  | { kind: "timeout" }
  | { kind: "disconnected" };

const INITIAL_BACKOFF_MS = 250;
const MAX_BACKOFF_MS = 5000;
const ACK_TIMEOUT_MS = 10000;
const DEFAULT_PARKED_RETRY_MS = 60000;
const PROBE_NONCE_RE = /^[0-9a-f]{32}$/;

// Refusals no single retry can cure from inside this process: the
// wire protocol itself is wrong, or this process belongs to a
// superseded seat generation. Neither can be fixed by reconnecting
// with the same identity — but the host never respawns a dead stdio
// MCP server mid-session, so this process must NOT exit either: doing
// so would permanently sever the host's only wake channel for the
// rest of the session. Instead it parks (see below) and keeps
// retrying slowly, so a later daemon fix, generation realignment, or
// capability rotation restores the channel with no manual reconnect.
// Everything else (a lagging seat binding, a capability being
// reissued, a hub mid-restart) is retried with the ordinary doubling
// backoff and a fresh capability read — the supported non-interactive
// recovery path for transient refusals.
// "duplicate live registration" joins this set for a different but
// related reason: Claude Code respawns this stdio MCP server with the
// identical HERMES_CONTROL_* env for every subagent, so a child
// sidecar (one that has not been detected and skipped registration in
// main.ts) attempts to register with the lead's exact identity. The
// hub enforces "only one live registration per session" and refuses
// the loser with this exact reason. Retrying fast cannot help — the
// lead's registration is not going away — so this parks the same as
// the two protocol/generation refusals above rather than hammering
// the hub on the 250ms-doubling ladder.
//
// "peer is not the seat process" (INFRA-255 correction 2ce744d2) is the
// hub's verdict from live process lineage: this sidecar's ancestors do
// not include the claude process that owns the bound session (a copy
// inherited by a background worker, or a claude launched for another
// session). It is decided on the FIRST registration after a hub restart
// as much as on a replacement, so connecting first never wins. A
// stale trust anchor for the seat can produce it too, and an operator
// recapture heals that without a relaunch -- exactly what the slow
// parked cadence is for.
const TERMINAL_REFUSALS = new Set<string>([
  "unsupported protocol version",
  "stale binding generation",
  "duplicate live registration",
  "peer is not the seat process",
]);

// The subset of TERMINAL_REFUSALS that gets the extra structured
// "park reason=... attempt=N" line below: both are shaped like a
// subagent's inherited sidecar colliding with the lead's own
// registration (one caught by pid dedup, the other by live process
// lineage), and an operator scanning logs benefits from the same
// structured, identity-free signal for either. The plain protocol/
// generation refusals above are not subagent-shaped and keep only the
// prose park line.
const STRUCTURED_PARK_REASONS = new Set<string>([
  "duplicate live registration",
  "peer is not the seat process",
]);

type State = "connecting" | "registered" | "parked";

interface PendingAck {
  resolve: (result: AckResult) => void;
  timer: NodeJS.Timeout;
}

export class HubClient {
  private readonly opts: HubClientOptions;
  private socket: net.Socket | null = null;
  private state: State = "connecting";
  private backoff = INITIAL_BACKOFF_MS;
  private recvBuffer: Buffer = Buffer.alloc(0);
  private readonly pendingAcks = new Map<string, PendingAck>();
  private stopped = false;
  private reconnectTimer: NodeJS.Timeout | null = null;
  /**
   * Event IDs already forwarded by this sidecar process. The MCP layer
   * queues pre-initialize notifications, so a repeat cannot heal a loss;
   * it only creates another visible chat entry. A replacement sidecar
   * starts with an empty set and receives pending events from hub replay.
   */
  private forwarded = new Set<string>();
  /**
   * Count of "register" messages sent by this process (reset never;
   * process-lifetime). Used only for the structured park log line
   * below — a diagnostic breadcrumb, not protocol state.
   */
  private registerAttempts = 0;

  constructor(opts: HubClientOptions) {
    this.opts = opts;
  }

  start(): void {
    this.connect();
  }

  /** Stop reconnecting and tear down the socket. Used by tests that
   * construct a HubClient directly in-process (rather than inside a
   * spawned sidecar, which is simply killed) so no reconnect timer is
   * left running after the test ends. */
  stop(): void {
    this.stopped = true;
    if (this.reconnectTimer) {
      clearTimeout(this.reconnectTimer);
      this.reconnectTimer = null;
    }
    if (this.socket) {
      this.socket.destroy();
    }
  }

  getState(): State {
    return this.state;
  }

  private connect(): void {
    if (this.stopped) return;
    const socket = net.connect(this.opts.socketPath);
    this.socket = socket;
    this.recvBuffer = Buffer.alloc(0);

    socket.on("connect", () => {
      this.sendRegister(socket);
    });

    socket.on("data", (chunk: Buffer) => {
      this.onData(chunk);
    });

    socket.on("error", (err: Error) => {
      this.safeLog(`hub-client: socket error: ${err.message}`);
    });

    socket.on("close", () => {
      this.onClose();
    });
  }

  private currentCapability(): string {
    if (this.opts.readCapability) {
      try {
        const fresh = this.opts.readCapability();
        if (fresh) return fresh;
      } catch (err) {
        this.safeLog(
          `hub-client: capability re-read failed: ${String(err)}`
        );
      }
    }
    return this.opts.capability;
  }

  private sendRegister(socket: net.Socket): void {
    this.registerAttempts++;
    const msg = {
      op: "register",
      proto: 1,
      project: this.opts.project,
      cell_id: this.opts.cell,
      session_id: this.opts.session,
      profile: this.opts.profile,
      generation: this.opts.generation,
      capability: this.currentCapability(),
    };
    socket.write(JSON.stringify(msg) + "\n");
  }

  private onData(chunk: Buffer): void {
    this.recvBuffer = Buffer.concat([this.recvBuffer, chunk]);

    for (;;) {
      const idx = this.recvBuffer.indexOf(0x0a);
      if (idx === -1) {
        if (this.recvBuffer.length > MAX_LINE_BYTES) {
          this.violate("line exceeds 4096 bytes without newline");
        }
        return;
      }

      const line = this.recvBuffer.subarray(0, idx);
      this.recvBuffer = this.recvBuffer.subarray(idx + 1);

      if (line.length > MAX_LINE_BYTES) {
        this.violate("line exceeds 4096 bytes");
        return;
      }

      if (line.length === 0) {
        continue;
      }

      if (!this.handleLine(line)) {
        this.violate("malformed or invalid hub message");
        return;
      }
    }
  }

  /** Returns false if the line is a protocol violation. */
  private handleLine(line: Buffer): boolean {
    let msg: unknown;
    try {
      msg = JSON.parse(line.toString("utf8"));
    } catch {
      return false;
    }

    if (typeof msg !== "object" || msg === null || Array.isArray(msg)) {
      return false;
    }

    const op = (msg as Record<string, unknown>)["op"];

    switch (op) {
      case "registered":
        this.state = "registered";
        this.backoff = INITIAL_BACKOFF_MS;
        // forwarded is process-scoped and is deliberately NOT
        // cleared here: the hub's replay follows every registration,
        // and a still-unacknowledged event_id must stay coalesced
        // across that replay (and across any number of reconnects)
        // for this process — otherwise every reconnect would
        // re-surface it to Claude regardless of how recently it last
        // forwarded (see `forwarded` above and the "event" case
        // below). A brand-new event_id is unaffected and still
        // forwards immediately.
        return true;

      case "refused": {
        const reasonRaw = (msg as Record<string, unknown>)["reason"];
        const reason = typeof reasonRaw === "string" ? reasonRaw : "refused";
        this.safeLog(`hub-client: registration refused: ${reason}`);
        this.failAllPending({ kind: "refused", reason });
        if (TERMINAL_REFUSALS.has(reason)) {
          // Park: stay alive, keep MCP stdio fully responsive, and
          // keep retrying registration on a slow fixed cadence. A
          // second (or later) terminal refusal while already parked
          // is a no-op beyond this log line — it does not exit and
          // does not fall back to the fast backoff.
          const retryMs = this.opts.parkedRetryMs ?? DEFAULT_PARKED_RETRY_MS;
          this.safeLog(
            `hermes-control: parked after terminal refusal (${reason}); ` +
              `retrying registration every ${retryMs}ms until it clears`
          );
          if (STRUCTURED_PARK_REASONS.has(reason)) {
            // Structured, single-line, and deliberately minimal: only
            // the reason and how many times this process has tried to
            // register. No identity fields (project/cell/session/
            // profile/generation/capability) — this is very likely a
            // subagent sidecar colliding with the lead's registration,
            // and that pair is exactly the identity this line must
            // not restate.
            this.safeLog(
              `hermes-control: park reason="${reason}" attempt=${this.registerAttempts}`
            );
          }
          this.state = "parked";
          if (this.socket) {
            this.socket.destroy();
          }
          return true;
        }
        // Transient refusal: keep reconnecting (with the ordinary
        // doubling backoff and a fresh capability read) until the
        // hub's state catches up — the supported non-interactive
        // recovery path.
        this.state = "connecting";
        if (this.socket) {
          this.socket.destroy();
        }
        return true;
      }

      case "event": {
        const validated = validateHubEvent(msg, this.opts.session);
        if (!validated) return false;
        // The hub re-sends every unacknowledged event on registration
        // replay and again on EVERY publish pass (which fires per
        // maintenance tick AND per outbox commit). The one genuine
        // client-side loss case this resend behavior originally
        // existed to heal — a notification written to MCP stdout
        // before the host had answered `initialize` — is now handled
        // by mcp.ts, which queues notifications until initialize is
        // answered and flushes them in order; a hub resend is no
        // longer needed to recover that case.
        //
        // A still-unconfirmed event is shown once for this sidecar
        // lifetime. The hub remains the durable source; replacement
        // sidecars replay it, while new event IDs forward immediately.
        if (this.forwarded.has(validated.event_id)) {
          return true;
        }
        this.forwarded.add(validated.event_id);

        // onEvent ultimately drives sending a notification to the
        // host over MCP stdio: it must never be allowed to take the
        // whole process down. Contain, log, and keep the socket (and
        // the stdio channel) alive for the next event.
        try {
          this.opts.onEvent(
            validated.kind,
            validated.packet_id,
            validated.event_id,
            validated.issue_id
          );
        } catch (err) {
          this.safeLog(
            `hermes-control: internal error handling event ${validated.event_id}: ${String(err)}`
          );
        }
        return true;
      }

      case "probe": {
        const record = msg as Record<string, unknown>;
        const nonce = record["nonce"];
        const sessionId = record["session_id"];
        if (
          typeof nonce !== "string" ||
          !PROBE_NONCE_RE.test(nonce) ||
          sessionId !== this.opts.session ||
          this.state !== "registered" ||
          !this.socket
        ) {
          return false;
        }
        this.socket.write(
          JSON.stringify({
            op: "probe_ack",
            nonce,
            session_id: this.opts.session,
          }) + "\n"
        );
        return true;
      }

      case "ack_ok": {
        const eventId = (msg as Record<string, unknown>)["event_id"];
        if (typeof eventId !== "string") return false;
        this.resolvePending(eventId, { kind: "ok" });
        return true;
      }

      case "ack_refused": {
        const eventId = (msg as Record<string, unknown>)["event_id"];
        const reasonRaw = (msg as Record<string, unknown>)["reason"];
        if (typeof eventId !== "string") return false;
        const reason = typeof reasonRaw === "string" ? reasonRaw : "refused";
        this.resolvePending(eventId, { kind: "refused", reason });
        return true;
      }

      default:
        return false;
    }
  }

  private resolvePending(eventId: string, result: AckResult): void {
    const pending = this.pendingAcks.get(eventId);
    if (!pending) return;
    clearTimeout(pending.timer);
    this.pendingAcks.delete(eventId);
    pending.resolve(result);
  }

  private failAllPending(result: AckResult): void {
    for (const [eventId, pending] of this.pendingAcks) {
      clearTimeout(pending.timer);
      pending.resolve(result);
      this.pendingAcks.delete(eventId);
    }
  }

  private violate(reason: string): void {
    this.safeLog(`hub-client: protocol violation: ${reason}`);
    if (this.socket) {
      this.socket.destroy();
    }
  }

  /**
   * Route every log line through here rather than calling
   * `this.opts.onLog` directly: a throwing logger (e.g. a broken
   * stderr pipe) must not be able to take the process down either.
   */
  private safeLog(message: string): void {
    try {
      this.opts.onLog(message);
    } catch {
      // Best-effort logging only; nothing further to do if even this
      // fails.
    }
  }

  private onClose(): void {
    this.socket = null;
    this.recvBuffer = Buffer.alloc(0);
    this.failAllPending({ kind: "disconnected" });

    if (this.stopped) {
      return;
    }

    if (this.state === "parked") {
      // Slow fixed cadence, no doubling: this keeps trying forever
      // until a daemon fix, generation realignment, or capability
      // rotation lets registration succeed again, with no manual
      // reconnect required.
      const delay = this.opts.parkedRetryMs ?? DEFAULT_PARKED_RETRY_MS;
      this.reconnectTimer = setTimeout(() => {
        this.reconnectTimer = null;
        this.connect();
      }, delay);
      return;
    }

    const delay = this.backoff;
    this.backoff = Math.min(this.backoff * 2, MAX_BACKOFF_MS);
    this.reconnectTimer = setTimeout(() => {
      this.reconnectTimer = null;
      this.connect();
    }, delay);
  }

  ack(eventId: string, packetId: string): Promise<AckResult> {
    if (this.state !== "registered" || !this.socket) {
      return Promise.resolve({ kind: "disconnected" });
    }

    const socket = this.socket;
    return new Promise<AckResult>((resolve) => {
      const timer = setTimeout(() => {
        this.pendingAcks.delete(eventId);
        resolve({ kind: "timeout" });
      }, ACK_TIMEOUT_MS);

      this.pendingAcks.set(eventId, { resolve, timer });

      const msg = {
        op: "ack",
        event_id: eventId,
        packet_id: packetId,
        session_id: this.opts.session,
      };
      socket.write(JSON.stringify(msg) + "\n");
    });
  }
}
