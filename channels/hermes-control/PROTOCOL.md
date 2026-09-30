# hermes-control wire protocol (version 1)

The closed control path between the Hermes channel hub (Python, Unix
domain socket server under the private state directory) and the
`hermes-control` MCP channel sidecar (Node, spawned over stdio by the
visible classic Claude session).

This channel is not a chat surface. It carries bounded intake
notifications, their exact acknowledgments, and an in-memory transport
probe. The authoritative packet never crosses this socket; the lead
fetches it by id from the durable Hermes store.

## Framing

Newline-delimited JSON, UTF-8, one message per line. A line longer
than 4096 bytes is a protocol violation: the reader closes the
connection without processing it. Unknown `op` values, non-object
messages, and messages violating any rule below are protocol
violations handled the same way. Both sides fail closed; there is no
lenient mode.

## Registration (sidecar → hub, first message)

```json
{"op": "register", "proto": 1, "project": "<project key>",
 "cell_id": "<cell id>", "session_id": "<claude session uuid>",
 "profile": "<profile alias>", "generation": <integer>,
 "capability": "<64 lowercase hex>"}
```

The hub verifies every field against durable state: the session must
be the active classic lead for that exact project/cell with the
current generation, and the capability's SHA-256 must match the
issued, unretired session capability. On success the hub answers
`{"op": "registered", "proto": 1}` and the connection stays open. On
any mismatch it answers `{"op": "refused", "reason": "<short>"}` and
closes; the reason never echoes the capability.

Only one live registration per session, decided by process ownership,
not merely by the identity fields above. A new registration
supersedes and closes the previous connection when:

- the previous connection is no longer open (it disconnected, or the
  hub had not yet noticed it die);
- it comes from the SAME OS process as the previous connection (the
  sidecar itself reconnecting); or
- it carries a STRICTLY NEWER `generation` than the previous
  connection's (a genuine relaunch — the new generation is still
  re-validated against the live binding as above).

A registration from a DIFFERENT, still-open OS process at the SAME
`generation` as the previous connection is refused as
`{"op": "refused", "reason": "duplicate live registration"}` and
closed — a TERMINAL refusal the sidecar must park on rather than
retry (see the sidecar's terminal-refusal handling), since retrying
with the same identity can never change the outcome. No registration
row, `channel.closed` event, or `channel.reregistered` receipt is
written for a refusal of this kind. This exists because Claude Code
re-spawns the identical `hermes-control` sidecar configuration for
every subagent of a lead — same project/cell/session/profile/
generation/capability — so without this check a subagent's sidecar
and the lead's own sidecar would perpetually supersede and displace
each other.

Process identity is read from the OS at connection-accept time (the
Unix peer credential — `SO_PEERCRED` on Linux, `LOCAL_PEERPID` on
macOS) and is best-effort: when it cannot be proven for the previous
connection, the new connection, or both, the hub falls back to the
unconditional supersede described above, so an unprovable identity
can never itself starve a genuine lead.

Before any of the above, EVERY registration — the very first one after
a hub start or restart included — requires the peer's DIRECT PARENT
process to be a `claude` launch whose `--resume`/`--session-id` names
exactly the registering `session_id` (and, with an active trust
anchor, whose argv matches the anchor's launch template) (INFRA-255
correction 2ce744d2, Merger correction d615458d). The hub reads the
peer's live process lineage (parent by parent, from the OS) but only
the immediate parent decides ownership — a matching `claude` process
farther up the tree is never evidence. A sidecar whose parent is a
background worker process is refused even when the role-owning claude
is farther up the tree, and so is a sidecar spawned under a `claude`
launched for any other session; either is refused as
`{"op": "refused", "reason": "peer is not the seat process"}` — a
TERMINAL refusal the sidecar parks on. Connecting first therefore
never wins: with zero registrations and zero events after a restart,
the child is still refused and the lead, arriving later, is accepted.
The refusal writes nothing durable (no registration row, no event, no
`channel.blocked` receipt). Only when the lineage cannot be read at
all does the hub journal one `channel.ownership_unproven` event per
session and fall back to the behaviour above; environment markers set
inside subagents are never used as the hub's evidence.

### The sidecar refuses a foreign identity itself (INFRA-430)

Before it reads its capability or opens the socket, the sidecar reads
its direct parent's command line (`ps -o command= -p <ppid>`) with the
same rule as the hub's seat-process proof: a `claude` executable plus
`--resume`/`--session-id <uuid>`. When that parent PROVABLY names a
different session than `HERMES_CONTROL_SESSION` — the shape of a static
`hermes-control` entry in a Claude profile's own config handing one
seat's frozen identity to every session in the project — it writes ONE
stderr line naming both identities and the cause and exits 1 without
ever connecting. It names no repair command: which one applies depends
on the host seat's own cmux binding state, which this process cannot
read. When the parent names the same session, names none, or cannot be
read, behaviour is unchanged. The identity refusals a hub still sees
from an older build are filed as one live `channel.blocked` receipt
addressed to the REAL seat, naming the repair that runs from that
seat's binding state (see `channel_hub.py` `_record_channel_blocked`).

## Events (hub → sidecar, only after registration)

```json
{"op": "event", "event_id": "<opaque id, <=128 chars>",
 "kind": "HERMES_CORRECTION_READY" | "HERMES_WORK_READY"
   | "HERMES_ASSIGNMENT_READY" | "HERMES_CONTROL_READY"
   | "HARNESS_PACKET_READY",
 "packet_id": "<32 lowercase hex>",
 "session_id": "<claude session uuid>"}
```

`HARNESS_PACKET_READY` (INFRA-393 slice 2) is the durable seat-packet
envelope dispatched by `hermes_orchestrator.claude_seat_adapter.
ClaudeCodeSeatAdapter.deliver`. It deliberately carries the operator's
corrected system name (Harness, not Hermes) rather than the legacy
`HERMES_` prefix every kind above still carries; those stay exactly as
they are until a separate, tracked rename migrates them.

The hub persists the event durably before writing it to the socket.
The sidecar re-validates: known kind, exact packet id shape, its own
session id. Valid events are surfaced to Claude as a
`notifications/claude/channel` notification with the client's exact
params contract — a required string `content` holding the bounded
envelope `<KIND> <packet_id>`, plus `meta` limited to the
identifier-keyed strings `kind`, `packet_id`, and `event_id` (the ids
the lead needs to fetch the durable packet and call the ACK tool).
Nothing else rides along: a malformed shape is a client-side
ProtocolError that drops the whole MCP connection (observed live),
and when that stdio pipe closes the sidecar exits so the hub sees the
channel go away instead of feeding a zombie. Invalid events are
protocol violations.

## Acknowledgment (sidecar → hub)

Sent only from the sidecar's single MCP tool, after the lead has
retrieved and validated the durable packet:

```json
{"op": "ack", "event_id": "<id>", "packet_id": "<32 hex>",
 "session_id": "<claude session uuid>"}
```

The hub replies `{"op": "ack_ok", "event_id": "<id>"}` after a
compare-and-set transition of that exact event for that exact
session, or `{"op": "ack_refused", "event_id": "<id>",
"reason": "<short>"}` when identity, state, or ids do not match.
Acknowledging an already-acknowledged event is refused; the delivery
state does not change (exactly-once effective intake).

## Liveness probe

A local `duo-check` client opens a separate connection to the mode-0600 hub
socket and sends its first and only request:

```json
{"op": "probe", "proto": 1, "project": "<project key>",
 "nonce": "<32 lowercase hex>", "timeout_ms": 30000}
```

The hub resolves exactly one active development cell whose worker, cmux
surface, channel registration, and current in-memory connection all agree. It
sends that connection `{"op":"probe","nonce":"...","session_id":"..."}`.
The sidecar validates the nonce and its own session, then immediately returns
`{"op":"probe_ack","nonce":"...","session_id":"..."}` without notifying
the model. Only after that exact echo does the hub answer the requesting client
with `probe_ok` and the cell/session/generation evidence. Missing or ambiguous
identity and timeouts return `probe_refused`.

Probe state lives only in the hub process. It creates no packet, event, control
operation, candidate, review, or conversation item.

## Replay

On every successful registration the hub re-sends, oldest first,
each of that session's events not yet acknowledged. The sidecar and
lead must treat a replayed event as the same delivery: the packet is
deduplicated by packet/event plus session identity downstream.

The hub's replay semantics above are unchanged. What the sidecar does
with a replay is a presentation-layer concern only: it presents each
still-unacknowledged event to Claude at most once per bounded window
(default 15 minutes, configurable) across any number of reconnects
and hub re-sends, and it holds any notification until the host has
answered `initialize`, flushing queued ones in order immediately
afterward.

## Sidecar configuration (environment only)

- `HERMES_CONTROL_SOCKET` — absolute path of the hub's Unix socket.
- `HERMES_CONTROL_PROJECT`, `HERMES_CONTROL_CELL`,
  `HERMES_CONTROL_SESSION`, `HERMES_CONTROL_PROFILE`,
  `HERMES_CONTROL_GENERATION` — the exact registration identity.
- `HERMES_CONTROL_CAPABILITY_FILE` — path to the mode-0600 file
  holding the 64-hex capability. The sidecar reads it at connect
  time and never writes it to argv, logs, stdout, or events.

The capability appears on the wire only inside the register message
over the private socket. Everything the sidecar prints for humans
goes to stderr; stdout belongs exclusively to MCP.
