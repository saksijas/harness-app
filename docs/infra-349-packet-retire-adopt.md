# INFRA-349: packet `retire`/`adopt`

## Problem this closes

A Builder created planned packet `0ec224d5903747578b56ca1b8ba16da3` for
issue `1ALL-3046`, but the native child (agent `aef1e1a7e7399404b`,
invocation `tool_use_id` `toolu_015pcwRTegaBHLZ1PWfqddrV`) started
**without** the packet ever being reserved (no invocation binding), and
the issue stayed queued. Before this change:

- `SubagentPackets.reject` accepts only `returned`/`reserved` — a
  `planned` packet has no truthful way off the ledger through it.
- `SubagentPackets.expire_orphans` only ever touches `reserved` rows —
  it has no opinion about a `planned` packet either.

So a planned packet that is obsolete, or one whose invocation is
already running unreserved, had **no truthful supported operation**.
This adds two narrow, explicit ledger operations rather than widening
`reject` or `expire_orphans`. Raw DB edits remain forbidden; every
state change below still goes through a durable, atomic
compare-and-swap plus event.

## `SubagentPackets.retire(packet_id, *, reason, observed_invocation=None)`

CAS `planned` → `rejected`. For a packet that was **never reserved or
bound to an invocation** (superseded scope, a duplicate plan, a stale
Builder pass, or an obsolete plan left behind after an unbound native
child ran against the same issue).

`planned` proves only one fact: this packet was never reserved/bound
through `reserve()` or `adopt()`. It proves **nothing** about whether
a native child actually started against the underlying issue — a
child can run entirely without ever reserving its packet (that is
exactly `adopt`'s own motive), leaving the packet `planned` while real
work happened unbound. `retire` therefore never claims that no native
child launched or touched the work; it only records that *this
packet* was never reserved/bound. When an unbound native invocation
is separately known to have occurred, `retire` still applies — the
caller may pass `observed_invocation` (e.g. a `tool_use_id` or agent
id) and it is recorded verbatim, purely informationally, never as a
claim about what that invocation did. If that invocation's work
should instead be bound to this packet, use `adopt` instead.

- Appends one `subagent_packet.retired` event in the same transaction
  as the CAS, with payload:
  ```json
  {"reason": "<reason>", "retired_from": "planned", "never_reserved": true}
  ```
  or, when `observed_invocation` is given:
  ```json
  {"reason": "<reason>", "retired_from": "planned", "never_reserved": true, "observed_unbound_invocation": "<observed_invocation>"}
  ```
- No active-parent prerequisite: retirement never requires an active
  parent session; a stale planned packet must be retirable from any
  caller.
- No migration and no new state were added — `rejected` is one of the
  states the existing `subagent_packets.state` CHECK constraint
  (`planned`, `reserved`, `returned`, `failed`, `rejected`, `accepted`)
  already allows. `retire` is simply a second, narrower path into that
  same terminal state, for a packet that was never reserved.
- `reject` is **completely unchanged**: it still accepts only
  `returned`/`reserved` and still refuses `planned`. A packet whose
  invocation has already reserved or returned must still go through
  `reject`, never `retire`.

### Refusals (all `PacketRefused`, zero writes)

- Unknown `packet_id`.
- Any packet not currently `planned` — including `reserved`,
  `returned`, `failed`, `rejected`, and `accepted`. Message:
  `packet <id> is not retirable`.

### Idempotency

Retiring an already-retired packet refuses: the packet is now
`rejected`, no longer `planned`, so the second call hits the same
"not retirable" refusal as any other non-`planned` packet. There is no
special-cased "already retired" success — the operation is not
idempotent in the sense of returning the same success twice; it is
idempotent in the sense that it can be **safely retried** and will
never double-journal a `subagent_packet.retired` event or corrupt
state. A caller must treat a second refusal for the same packet as
"already handled", by first checking `packets.get(packet_id).state ==
'rejected'`.

## `SubagentPackets.adopt(packet_id, *, session_id, tool_use_id, reason, guard=None, after=None)`

Binds a `planned` packet to an invocation that is **already running**.
CAS `planned` → `reserved`, exactly like `reserve()`.

Internally, `reserve()` was refactored so its whole in-transaction
core (session check, `MAX_ACTIVE_CHILDREN` capacity check, prerequisite
check via `work_edges`, the pre-work blob measurement, the `guard`/
`after` hooks, and the CAS itself) now lives in a private
`_reserve_in(connection, packet_id, ...)` method. `reserve()` and
`adopt()` are both thin wrappers that open one transaction and call
`_reserve_in` — there is exactly one implementation of that sequence,
so `adopt` can never bypass a check a launch-time reservation would
have applied.

Two differences from an ordinary `reserve()`:

- The `subagent_packet.reserved` event's payload additionally carries
  `"adopted": true` and `"adoption_reason": "<reason>"`.
- A separate, durable `subagent_packet.adopted` event is appended in
  the **same transaction**, with payload:
  ```json
  {"tool_use_id": "<tool_use_id>", "reason": "<reason>", "measured_after_launch": true}
  ```

### Refusals (all `PacketRefused`, zero writes)

- Empty `tool_use_id` — checked before the transaction opens.
- `tool_use_id` already bound to a **different** packet that is still
  `reserved` or `returned` (non-terminal — a `returned` packet still
  holds its claim until accepted/rejected/failed, same convention
  `PacketAdmission`'s own overlap rule uses). Message:
  `tool_use_id <id> is already bound to packet <other_id>`. A
  `tool_use_id` freed by a packet that reached `failed`, `rejected`, or
  `accepted` is no longer live and may be adopted onto a new packet.
- Every refusal `reserve()` already documents, unchanged, via the
  shared `_reserve_in` core: unknown packet, foreign `session_id`,
  packet not `planned` (already reserved or otherwise), an incomplete
  (`work_edges`) dependency, an unreadable worktree at measurement
  time, the six-active-child cap, and a `guard` refusal.

### Honest caveat: post-launch measurement

`reserve()`'s pre-work blob measurement is meant to capture the
worktree's state **before** the child touches it. `adopt()` cannot
offer that guarantee: by construction, the child is already running by
the time `adopt` is called, so its `reserved_blobs` snapshot is
measured **after** the child may have already made edits. This is not
a genuine pre-work boundary — it is a **post-launch baseline**. The
`subagent_packet.adopted` event records this truthfully as
`"measured_after_launch": true` so nothing downstream (a boundary
audit, an operator reading the event log) can mistake an adopted
packet's `reserved_blobs` for a true "before" snapshot. `settle()`/
`accept()`'s own boundary checks are otherwise unaffected — they still
diff the live worktree against whatever was last recorded — but the
very first thing they diff against may already include work the child
did before adoption ran.

### `guard`/`after` reuse — `adopt_packet` shares the exact reservation authority

**Sol correction (INFRA-349, review of candidate `6b16b70`, correction
`042423cd`).** The original cut of this change shipped the gap
described just below as a "deliberate, documented" caveat: the
`adopt_packet` hermes-command handler passed `guard=None`, so an
adoption's reservation was proven only by a human pre-check, never
atomically with the CAS. Sol's finding: a human pre-check is not an
atomic gate, and the adjacent code comment plus this very doc
acknowledged as much. That gap is now closed.

`PacketAdmission._guard` and `PacketAdmission._close_window_in` are
thin instance-bound delegates over two module-level functions in
`packet_admission.py`:

- `reservation_guard_in(connection, *, project_key, issue_id,
  packet_id, now)` — the exact in-transaction predicate an ordinary
  launch-time reservation proves: no exact pending coordinator action
  for this packet, the parent issue's active work-graph execution
  identity (INFRA-274), the system is not wound down and the project
  is not paused, and the work graph's own `dispatch_eligible` verdict
  for the packet's node (dependency acceptance, exclusive
  worktree/shared-resource ownership -- INFRA-371: `file:` edit scope
  is never exclusive and may overlap freely across proven isolated
  worktrees, including a same-issue parent/child pair -- cross-executor
  claim conflicts, child-slot capacity, parent-issue terminal state).
- `close_dispatch_window_in(connection, *, cell_id, project_key,
  packet, metrics, attribution)` — the matching window-close, a no-op
  when `metrics` is `None`.

Both take their collaborators as plain arguments rather than reading
instance state, so `cli.py`'s `adopt_packet` handler passes them
directly to `SubagentPackets.adopt`'s own `guard`/`after` hooks —
constructing its own `DispatchMetrics`/attribution lookup ad hoc the
same way other `cli.py` dispatch call sites already do (see
`_dispatch_attribution`) — on **adopt's own transaction**, immediately
before its CAS. There is exactly one reservation authority now: an
adoption refuses (zero packet/event/window writes; the whole
transaction rolls back) under precisely the same conditions a
launch-time `reserve()` would, and a successful adoption closes the
cell's open dispatch window in the SAME transaction as the
reservation, exactly like `PacketAdmission` does. A window-close
failure (`packet_admission._WindowCloseFailed`) is caught by the
handler and re-raised as an ordinary `ValueError`, surfacing as a
`rejected` hermes-command result rather than an unhandled crash.

There is no more manual pre-check to perform before running
`adopt_packet` — the command itself now proves everything a normal
reservation would, atomically.

## hermes-command surface

Two new intents, registered next to `reject_packet`:

- `retire_packet`: `RetirePacketCommand(intent="retire_packet",
  packet_id, reason)` → `SubagentPackets.retire`.
- `adopt_packet`: `AdoptPacketCommand(intent="adopt_packet",
  packet_id, tool_use_id, reason)` → `SubagentPackets.adopt`.

For `adopt_packet`, the handler reads the packet first
(`packets.get(command.packet_id)`) purely to resolve its `issue_id`,
then derives `session_id` the same way `create_packet` does —
`_active_cell_for_issue(runtime.database, issue_id)` — rather than
trusting any caller-supplied session. `adopt()` itself still
independently re-checks the packet's bound session inside its own
transaction, so this lookup is not itself an authorization decision.

Both intents are added to `_ALLOWED_INTENTS` in `hermes_tools.py` and
registered in the handler dict in `cli.py`'s `_hermes_handlers`,
immediately next to `reject_packet`.

## Exact invocations for packet `0ec224d5903747578b56ca1b8ba16da3`

Both commands below assume the PR2 Helper runs from a worktree cwd and
therefore passes `--repo-root /Users/josystem/hermes-orchestrator`
(the launcher/CLI needs it explicitly from a linked worktree).

**If the native child (`toolu_015pcwRTegaBHLZ1PWfqddrV`) has already
finished** — retire the packet; it was never truthfully reserved and
nothing should adopt it after the fact:

```bash
hermes-command --repo-root /Users/josystem/hermes-orchestrator --json '{
  "intent": "retire_packet",
  "packet_id": "0ec224d5903747578b56ca1b8ba16da3",
  "reason": "native child aef1e1a7e7399404b (tool_use_id toolu_015pcwRTegaBHLZ1PWfqddrV) already finished without ever reserving this packet; retiring the stale planned row"
}'
```

**If the native child is still running and the parent issue
(`1ALL-3046`) is still active** — adopt the packet onto the running
invocation instead:

```bash
hermes-command --repo-root /Users/josystem/hermes-orchestrator --json '{
  "intent": "adopt_packet",
  "packet_id": "0ec224d5903747578b56ca1b8ba16da3",
  "tool_use_id": "toolu_015pcwRTegaBHLZ1PWfqddrV",
  "reason": "binding already-running native child aef1e1a7e7399404b to its planned packet after INFRA-349; no invocation binding was ever recorded at launch"
}'
```

No manual pre-check is required before running the `adopt_packet`
invocation: the handler now proves, atomically on `adopt`'s own
transaction, that issue `1ALL-3046` still has an active work-graph
execution identity (not terminal), that the owning project is not
paused and the system is not wound down, and that the packet's node is
graph dispatch-eligible — exactly the same reservation authority a
normal `reserve()` proves (see "`guard`/`after` reuse" above). A
refusal on any of these is reported as an ordinary `rejected` result,
with zero packet/event/dispatch-window writes.

Both commands print one JSON line
(`{"correlation_id": ..., "code": ..., "state": {...}}`); `"code":
"accepted"` with `"state"` containing the packet payload
(`packet_id`, `state`, ...) is success. `"code": "rejected"` carries
`"state": {"reason": "..."}` naming the exact refusal (e.g. `packet
0ec224d5903747578b56ca1b8ba16da3 is not retirable` if it was already
reserved/returned/rejected/accepted by the time this runs, or `packet
0ec224d5903747578b56ca1b8ba16da3 is not reservable` if it is no longer
`planned` by the time `adopt_packet` runs).

## Files changed

- `src/hermes_orchestrator/subagent_packets.py` — `retire`, `adopt`,
  and the shared `_reserve_in` core `reserve` now delegates to.
- `src/hermes_orchestrator/hermes_tools.py` — `RetirePacketCommand`,
  `AdoptPacketCommand`, both added to the `HermesCommand` union and
  `_ALLOWED_INTENTS`.
- `src/hermes_orchestrator/cli.py` — `retire_packet`/`adopt_packet`
  handlers next to `reject_packet`, registered in the same
  `_hermes_handlers` dict.
- `tests/test_packet_retire_adopt.py` — new.

### Sol correction 042423cd (packet 1)

- `src/hermes_orchestrator/packet_admission.py` — extracted
  `reservation_guard_in`/`close_dispatch_window_in` as module-level
  functions; `PacketAdmission._guard`/`_close_window_in` now delegate
  to them (behaviour byte-identical for the ordinary launch-time
  gate).
- `src/hermes_orchestrator/cli.py` — `adopt_packet` now passes
  `guard=`/`after=` built from those two functions to
  `SubagentPackets.adopt`, on adopt's own transaction; a
  `_WindowCloseFailed` from the window-close is caught and re-raised
  as `ValueError` so it surfaces as an ordinary `rejected` result.
- `tests/test_packet_retire_adopt.py` — added command-level composed
  tests (`TestAdoptPacketCommandSharesReservationAuthority`) covering
  every refusal (terminal parent, system wind-down, project pause,
  exact pending coordinator action, graph claim conflict) and the
  successful adoption's dispatch-window close, all through the real
  `adopt_packet` handler from `cli._hermes_handlers`.
- This doc — removed the "guard reuse — not wired" caveat and the
  manual pre-check instruction; both are obsolete now that `adopt`
  shares the exact reservation authority.

### Sol correction b1fa03ad (packet 2)

**Finding:** the original `retire` event asserted a boolean flag
claiming that no native child had ever launched against the issue.
`planned` proves only that a packet was never reserved/bound to an
invocation — it proves nothing about whether a native child actually
ran against the issue (the candidate's own motivating incident, and
the live PR2 evidence for packet `0ec224d5903747578b56ca1b8ba16da3`,
are both cases where a native child ran while the packet stayed
`planned`/unreserved). The event was therefore asserting a fact the
ledger cannot establish.

- `src/hermes_orchestrator/subagent_packets.py` — `retire`'s event
  payload key is now `never_reserved: true` (the old, retracted
  "no child launched" claim is gone); the docstring is rewritten to
  say `planned` only proves never-reserved/unbound, not that no
  native child ran. `retire` now also accepts an optional
  `observed_invocation: str | None` recorded verbatim as
  `observed_unbound_invocation` when given — purely informational.
  Confirmed (and documented) that `retire` carries no active-parent
  prerequisite.
- This doc — replaced every occurrence of the retracted "no child
  launched" wording with `never_reserved`/unbound-retirement wording
  and documented `observed_invocation`.
- `tests/test_packet_retire_adopt.py` — added a regression for a
  planned/unreserved packet with a known unbound native-child
  occurrence proving retirement succeeds without emitting or
  documenting the retracted "no child launched" claim; renamed
  "never launched" tests/assertions to "never reserved".
- **Follow-up (not in this packet):** `RetirePacketCommand` in
  `hermes_tools.py` (and its `cli.py` handler) do not yet accept
  `observed_invocation` — the ledger method accepting the optional
  argument is sufficient for this packet; wiring it through the
  hermes-command surface is left for a future pass.
