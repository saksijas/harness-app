# Channel-trust anchors: capture, confirm, rebind, adopt, recover

Canonical terms: "lead"/"lead seat" below is the current-code name for the
canonical Builder Role occupying a Seat; "Hermes" is the current-code name
for the canonical Coordinator runtime binding. Every CLI command, table
name, and event type below keeps its current name verbatim. A channel
registration being absent is a Health fact, never a durable State: a Seat
whose package/identity chain is otherwise proven is never "recovered" in
the canonical sense while its channel reports anything other than
`active` (see "Reporting: 'recovered' now also means 'intake-ready'"
below). See `docs/superpowers/specs/2026-09-08-harness-canonical-contract.md`
Section 3 (Roles) and Section 7 (reserved terms: State, Health).

INFRA-197 (v5.1 amendment, operator decision
`infra-197-trusted-channel-auto-approval-20260830-v1`): after ONE exact
manual trust event of ONE exact `harness-control` development-channel build,
a narrowly scoped automatic confirmation may stand in for Claude Code's
per-launch development-channel dialog. A `ChannelTrustAnchor`
(`hermes_orchestrator.channel_trust`) durably records every fact that
manual trust event proved true, and `ChannelTrustGate` re-derives every one
of those facts live before ever pressing Enter on the caller's behalf. This
page covers the operator-facing CLI surface over that state machine, ending
with `channel-trust-recover` (INFRA-261).

Channel naming (INFRA-394): the channel now presents as `harness-control`.
The MCP server key the launcher generates is `harness-control`, Claude
Code's development-channel dialog lists `server:harness-control`, and the
sidecar environment is written as `HARNESS_CONTROL_*` alongside the legacy
`HERMES_CONTROL_*`. The old spellings (`hermes-control`,
`server:hermes-control`) are still accepted everywhere, and an anchor
captured under either spelling verifies a launch presenting the other. The
sidecar's own bytes are unchanged -- its manifest name, `serverInfo` name and
its single tool `hermes_acknowledge_intake` keep the legacy spelling, so the
digests every live anchor holds still match and activation needs no manual
confirmation. That rename rides on the next sidecar change that forces
re-trust anyway. The sidecar's source directory is still
`channels/hermes-control`.

## The state machine, briefly

| Operation | Purpose | Requires |
|-----------|---------|----------|
| `ChannelTrustAnchors.capture` | Record a brand-new anchor from a manual trust event's measured facts | The cell must have **no** active anchor |
| `ChannelTrustAnchors.rebind` | Carry an anchor forward across a managed rotation of the **same** cell (new session/surface/workspace, possibly a new immutable-runtime generation) | The active predecessor's content re-measures identical; profile drift is honored only as Harness's own durable selection (active lead binding + bound activation intent) |
| `ChannelTrustAnchors.adopt` | Copy a proven anchor onto a **second**, anchor-less cell | Same content-equality bar as `rebind`; the source anchor is not retired |
| `ChannelTrustAnchors.recover` | Atomically **replace** a cell's active anchor when it names a session that is no longer the cell's live session (INFRA-261) | The stale session must be provably not live; content must still match the stale anchor |
| `ChannelTrustAnchors.retire` | Mark one anchor `retired` | The anchor must be `active` |

Every one of these is fail-closed: a mismatch, missing binding, or
concurrent change refuses with a `TrustRefused` and, except where the
docstring says otherwise, zero database mutation.

## Recovery: `channel-trust-recover` (INFRA-261)

### The problem it solves

`rebind` is the normal path for carrying trust forward across a rotation,
but it requires the cell's *current* active lead seat binding (plus its
bound write-ahead activation intent) to authorize any profile drift. When a
lead is respawned without a replacement command, the daemon closes that
binding and marks the cell failed (`dead_worker_surface_missing`) -- so by
the time an operator re-adopts the exact failed cell/session, there is no
live binding left for `rebind` to check against, even though the active
trust anchor still names the now-retired session. Before this command, the
only way forward was a raw `UPDATE channel_trust_anchors ...` against the
live database. `channel-trust-recover` is the supported replacement for
that raw edit.

### What it does

`ChannelTrustAnchors.recover` re-measures every content fact from disk
exactly as `capture` does (owning uid, entry sha256, dist-tree sha256,
manifest name/version -- no symlink substitution tolerated anywhere on the
chain), then, in **one transaction**:

1. Refuses `anchor_already_current` if the cell's active anchor already
   names the recovering `session_id` -- calling this command again after a
   successful recovery is a safe, inert refusal (idempotent).
2. Refuses (`stale_session_is_live` in the message) if the caller's
   durable evidence says the anchor's current session is still live.
3. Refuses (`"new trust decision, not a recovery"`) if the freshly
   measured content does not match the stale anchor's own recorded
   content -- a recovery fixes a bookkeeping mismatch for an *unchanged*
   build; a genuinely different build must go through an explicit
   `retire` followed by a fresh `capture` instead.
4. On success: retires the stale anchor (`channel_trust_anchor.retired`,
   payload `{"reason": "recovered"}`) and inserts the successor as the
   cell's new active anchor (`channel_trust_anchor.captured`, payload
   carrying `recovered_from` naming the retired anchor's id).

The library never determines liveness itself -- `stale_session_is_live` is
supplied by the caller from durable evidence. The CLI computes it as: does
an `active` `channel_registrations` row, or an `active`
`cmux_surface_bindings` row, still name the stale anchor's session? Either
one existing means the session is still live and the command refuses.

### Usage

```
hermes-orchestrator channel-trust-recover \
  --cell <cell-id> \
  --session <the live session that should hold trust now> \
  --profile <profile alias> \
  --workspace-uuid <cmux workspace uuid> \
  --surface-uuid <cmux surface uuid> \
  --evidence <path to evidence.json> \
  --json
```

The evidence file needs `launch_argv_template` (the live launch argument
list) and, optionally, `prompt_pattern` (the confirmation prompt shape, if
already captured from the live dialog -- omit it to leave the anchor's
prompt evidence pending, exactly as `capture` allows). It may also be the
same evidence file `channel-trust-capture` consumes; the extra recorded
fields are simply ignored. The canonical entry path and package root are
resolved the same way `channel-trust-confirm` resolves them (the current
sidecar build at this repo/state-dir), never read from the evidence file.

On success the command prints `old_anchor_id`, `new_anchor_id`, and
`prompt_evidence` (`"bound"` or `"pending"`) and exits `0`. On any refusal
it prints `{"error": "<reason>"}` and exits `1`; the reason names which of
the checks above failed (`anchor_already_current`,
`stale_session_is_live`, or the content-drift message).

## Rotation trust refresh (INFRA-263)

### The problem it solves

`rotate-lead` seats the replacement session's cmux pane and waits for its
`harness-control` registration before reporting `complete` (see
`lead_rotation.py`) -- but a registered channel is not the same thing as a
*trusted* one. Before INFRA-263, a successful `rotate-lead` could report
`complete` while the cell's active `channel_trust_anchors` row still named
the *retired* incumbent session: `ChannelTrustConfirmer.confirm_seat`
(`cmux_surfaces.py`) tried `ChannelTrustAnchors.rebind` first, which
correctly refuses on any real content drift (a rebuilt sidecar artifact,
for instance) and falls through to `ChannelTrustGate.evaluate`, which also
refuses -- and, before INFRA-263, stashed no evidence for that refusal,
because the gate's evidence stash was wired for the `anchor_present` shape
only (INFRA-187). The operator's manual confirmation therefore had nowhere
to land: `capture_after_confirmation` never saw a matching receipt, no
anchor was ever pinned to the replacement seat, and `bound_seat_at` kept
refusing `anchor_missing_for_surface` for a pane `rotate-lead` had already
declared ready.

### What changed

**Unchanged content** (the common case: a rotation that changes only the
seat's session/surface/workspace identity, not the packaged build) is
still fully automatic: `rebind` carries the existing anchor forward in one
transaction, the gate matches every re-derived field, and the one Enter is
pressed with zero receipts and zero operator involvement.

**Real content drift** on a rotation's replacement seat now fails closed
through the *same* visible-confirmation path INFRA-187 already used for an
anchor-less cell, extended to cover this shape too:

1. `rebind` refuses (`channel.rebind_refused`, unchanged), and the gate's
   `evaluate` falls through as before -- but now, whenever the anchor it
   evaluated against names a session *different* from the one being
   evaluated (a rotation's replacement facing the retired session's
   anchor, never an ordinary same-session build change), its
   `channel.approval_required` receipt also stashes the full evidence
   (`session_id`, `entry_path`, `package_root`, `launch_argv`, `screen`
   when available, `entry_sha256`, `dist_tree_sha256`) plus
   `stale_anchor_id` naming the anchor that refused it.
2. The operator confirms the visible dialog by hand, exactly as before.
3. The replacement session's first registration reaches the hub's
   existing `capture_after_confirmation` call (`channel_hub.py`,
   unchanged wiring) with no new plumbing: it now also recognizes a
   receipt carrying `stale_anchor_id`, re-validates the same
   screen-marker/digest evidence INFRA-187 always required, additionally
   proves the stale anchor is still the cell's active one, that its
   session is genuinely not live (no active `channel_registrations` row,
   no active `cmux_surface_bindings` row), and that the registering
   workspace/surface is the cell's own active lead binding -- then, in
   **one transaction**, retires the stale anchor
   (`channel_trust_anchor.retired`, payload `{"reason":
   "replaced_after_confirmation", "replaced_by_session": <session>}`) and
   inserts the successor pinned to the exact (session, cell, workspace,
   surface) with the approved prompt pattern
   (`channel_trust_anchor.captured`, payload adding `recovered_from`,
   `content_changed`, `confirmation_receipt_id`). The retired session's
   anchor can never authorize the replacement and is retired only inside
   the same transaction that proves and inserts the new one (requirement
   3) -- and a re-registration is a bounded no-op, since the receipt is
   marked superseded in that same transaction.

### `rotate-lead` waits for it and refuses until it lands

`LeadRotation._completion_report` waits -- bounded by the same
registration window, polling with the injected sleep -- for an **active**
`channel_trust_anchors` row pinned to exactly (replacement session, cell,
the active lead binding's workspace, surface), i.e. until
`bound_seat_at`/`work-context` would succeed for that exact pane. The
report's `trust` field names the outcome: `"rebound"` (unchanged content,
carried forward automatically), `"captured"` (the visible-confirmation
replacement path above), or `"confirmation_required"` (still not pinned at
the deadline, in which case `trust_receipt` names the
`channel.approval_required` receipt an operator must resolve). In the
`"confirmation_required"` case the report is `ok=False` at
`phase="channel_trust"` and `lead_rotation.completed` is deliberately
**not** journaled -- the seat stays bound and recoverable exactly as the
existing channel-registration wait already behaves, and a rerun of
`rotate-lead` re-enters this same idempotent path and completes once the
anchor is pinned.

### When to reach for `recover` instead of `rebind`

Use `rebind` whenever the cell's active lead seat binding and its bound
activation intent are intact -- that is the normal, fully-automated
rotation path and needs no operator command at all. Reach for
`channel-trust-recover` only when that binding is already gone (the seat
failed and was closed) and the active anchor is now provably stale: the
session it names has no active channel registration and no active cmux
surface binding anywhere in the database. If the "stale" session turns out
to still be live, the command refuses on purpose -- retiring a live
session's anchor out from under it would silently strand a running seat
with no trust at all; resolve why it still looks live before touching
anything.

## Channel reconnect after a hub restart (INFRA-278)

### The problem it solves

The `harness-control` sidecar parks -- stays alive, keeps MCP stdio fully
responsive, and retries registration on its own slow fixed cadence forever
-- whenever the hub answers with one of its `TERMINAL_REFUSALS`
(`channels/hermes-control/src/hub-client.ts`): an unsupported protocol
version, a stale binding generation, a duplicate live registration, or
`"peer is not the seat process"`. The hub decides those refusals entirely
from the CONNECTING peer's evidence at the moment it connects
(`ChannelHub._refuse_registration`/`_seat_process_conflict`, backed by
`seat_process_proof`/`read_process_lineage` and the cell's active
`ChannelTrustAnchor`) -- a hub restart (which drops all in-memory
connection state) can leave a perfectly legitimate, still-live seat
looking stale or unprovable forever, with nothing in the sidecar's own
retry ladder able to fix it. Historically the only way out was a raw
terminal paste or a raw `UPDATE channel_registrations ...` against the
live database -- exactly the kind of raw-state edit this operation exists
to replace.

### What it does

`hermes_orchestrator.channel_reconnect.ChannelReconnect.recover` is the
one supported exact-session recovery transition for this situation. It
never touches the worker/seat process, never edits
`channel_registrations` or `channel_trust_anchors`, and never types into a
pane -- it only reads durable state, then re-derives identity **out of
band**, against the currently live process tree, using the exact same
predicate the hub itself applies to a live connection. In order:

1. The project's live *development* cell must exist and be bound to
   exactly the given session -- else `NO_LIVE_CELL` / `SESSION_MISMATCH`.
2. If the newest `channel_registrations` row for that cell/session is
   already `active`, nothing needs recovering: the result is
   `already_registered`, with **zero** writes.
3. The cell must carry a durable active `ChannelTrustAnchor` -- else
   `TRUST_ANCHOR_MISSING`.
4. The prior registration's recorded `seat_pid` (the role-owning `claude`
   root) must still be observably alive right now -- else `SEAT_NOT_ALIVE`
   -- and its recorded `peer_pid` (the sidecar's own OS pid -- the EXACT
   sidecar process a grant will bind to, never merely "some sidecar this
   seat owns") must still be alive and pass `seat_process_proof` against
   this session and the anchor's launch argv template, read fresh --
   else `IDENTITY_UNPROVEN`. A `peer_pid` that was never recorded at all
   (`NULL`) is `IDENTITY_UNPROVEN` too: no grant is ever minted without
   an independently proven sidecar pid to bind it to.
5. Live-grant eligibility (step 6 below) and the insert are checked and
   performed together, in **one** `BEGIN IMMEDIATE` transaction: stale
   `granted` rows for this exact (cell, session) whose `expires_at` has
   already passed are expired first, and only then is "is one still
   live?" re-read -- never as an earlier, separate check a second racing
   `recover` call could slip between. A durable partial unique index
   (`channel_reconnect_grants(cell_id, session_id) WHERE state =
   'granted'`) backstops that recheck: a race that somehow still lands
   two inserts loses the second one to the index, reported identically.
   Either way the loser gets `GRANT_ALREADY_LIVE`, with zero effect.
6. Otherwise one durable, TTL-bounded row lands in
   `channel_reconnect_grants` (`state='granted'`) alongside one
   `channel.reconnect_granted` event, in the same transaction. The result
   is `granted`.

Every refusal fails **before** any effect and journals exactly one
`channel.reconnect_refused` event naming the typed reason -- never a raw
process, registration, or trust-anchor mutation.

#### A grant binds the complete authority it proved

A grant is not a standing allowlist: it names one exact (cell, session,
generation, seat_pid, sidecar_pid) tuple, is consumed at most once (a
compare-and-swap on `state`, via `ChannelReconnect.consume_in`), and
expires on its own (default TTL 600 seconds) even if never consumed. It
also durably freezes the COMPLETE authority `recover` proved at mint
time -- the cell's active `anchor_id`, its active lead binding's
`profile_alias` and OWN generation (`binding_generation`, deliberately
distinct from the `generation` column, which names the protocol identity
a stale reconnect resends and is *meant* to differ from the binding's
current generation), the seat's bound role package content hash
(`package_hash`, `seat_package_bindings`, or `NULL` when none), and the
EXACT sidecar process (`sidecar_pid`, `sidecar_proof_json`) -- and
`consume_in` revalidates every one of those facts FRESH, on the
consuming connection, before ever honoring the grant. A mismatch on any
of them (a retired/replaced anchor, a changed profile, a second relaunch
since mint, a changed package, a different sidecar process) journals a
typed `channel.reconnect_grant_authority_mismatch` event
(`GRANT_AUTHORITY_MISMATCH:<field>`) and refuses the grant WITHOUT
consuming it -- it stays live for a later, genuinely matching attempt --
and the registration itself is refused exactly as it would be with no
grant at all. A prior out-of-band proof never defeats a current
authoritative mismatch.

##### The grant binds the exact sidecar process, not merely its seat

A second reviewer correction closed a gap in the first cut above: a grant
bound only `seat_pid` (the role-owning `claude` root), never the
SIDECAR's own pid -- and froze a `sidecar_identity` column as the active
anchor's `session_id`, a value that is essentially constant for a cell
and proves nothing about which process is connecting. Two sibling
sidecars sharing one parent seat (a lead's sidecar and a subagent's
re-spawned copy of it, the INFRA-255 shape) derive the SAME `seat_pid`,
so a grant minted for one could be consumed by a registration attempt
from the OTHER. Two columns now bind the EXACT sidecar process instead:

* `sidecar_pid` -- the prior registration's own `peer_pid`, independently
  re-proven alive and owning the seat at mint time (the SAME
  `seat_process_proof`/`read_process_lineage` predicate the hub applies
  to a live connection).
* `sidecar_proof_json` -- the lineage fingerprint that proved
  `sidecar_pid` at mint time (`pid`, `ppid`, `argv_template_match`,
  `start_time` -- `start_time` is currently always `null`, since the
  lineage reader exposes no process-start-time signal).

`consume_in` now additionally takes the CONSUMING connection's own
OS-authenticated `peer_pid` and refuses (`GRANT_AUTHORITY_MISMATCH:
sidecar`, grant left live) unless it equals `sidecar_pid` exactly AND a
fresh lineage read of that same pid, taken right now, still reproduces
the fingerprint -- never trusting the frozen JSON as proof on its own,
since an OS pid can be reused by an unrelated process between mint and
consumption. `sidecar_identity` keeps its column but changes meaning: it
is now the canonical string `pid:<sidecar_pid>` (or
`pid:<sidecar_pid>:<start_time>` when a start time is available) --
informational/audit only, never itself compared at consumption.
`_peek_reconnect_grant` (the hub's own non-consuming eligibility check,
see below) applies the same `sidecar_pid = <incoming peer_pid>`
requirement before a grant is even considered usable.

#### One atomic registration decision

The hub evaluates the COMPLETE registration decision (protocol, identity,
generation, classic-seat evidence, seat-process proof, duplicate-owner)
first, entirely without consuming anything -- a live grant is only ever
peeked at (`_peek_reconnect_grant`) while deciding whether the attempt may
proceed at all, carrying at most ONE such authorization across every
check it might excuse. Only once that whole decision has passed does the
hub open ONE `BEGIN IMMEDIATE` transaction that revalidates and actually
consumes the grant (the authority check above), closes any prior
registration row monotonically, and inserts the new one
(`ChannelHub._complete_registration`); a late refusal (the grant's
authority no longer matches by the time of actual consumption) or an
insert failure rolls the whole transaction back together, so a grant can
never be left consumed without the registration it was meant to unblock
actually landing. `channel.reconnect_grant_consumed` is journaled inside
that same transaction. See `channel_reconnect.py`'s module docstring for
the exact two call sites (`_refuse_registration`'s stale-generation check,
`_seat_process_conflict`'s failed live-proof check) this excuses.

### Usage

INFRA-504 retired the `channel-reconnect` CLI subcommand that used to
wire this recovery transition for an operator to run by hand (it
carried the same brittle location/boundary checks INFRA-475 had
already dropped from `restore-channel`, so an operator picking it
instead of `restore-channel` could hit an unclearable proof). An agent
or operator recovering a seat's channel now always runs
`restore-channel`; `lane_intent` names it as the next supported
transition (`channel_restore.restore_channel_command`).

`ChannelReconnect.recover` itself is unchanged and remains a
production collaborator: `ChannelHub` still wires one into its own
registration decision (see below), so the class, its grant table, and
its precondition ladder stay live and tested even though no CLI
subcommand invokes `recover` directly any more.

The hub actually consumes a grant at both documented call sites now
(`ChannelHub._refuse_registration`/`_seat_process_conflict`, via the
`ChannelReconnect` collaborator wired into `ChannelHub.__init__`): a live
match, once its complete authority is revalidated, is consumed at most
once as part of the one atomic registration transaction described above,
and one `channel.reconnect_grant_consumed` event is journaled alongside
it; without a match (or on an authority mismatch), refusal behavior is
exactly as before this recovery transition existed. Both the
non-consuming eligibility peek (`_peek_reconnect_grant`) and the actual
consumption (`ChannelReconnect.consume_in`) take the CONNECTING
sidecar's own OS-authenticated `peer_pid` (the same `SO_PEERCRED`-style
value the hub reads at accept, in `_handle`) -- never only the parent
seat pid derived from it -- so a different sidecar process that happens
to share the proven one's parent seat can never spend its grant.

### Surviving an abrupt hub death: incarnations and orphaned rows

An abrupt hub death (a killed process, a host crash) never runs
`ChannelHub.stop()`, so its `channel_registrations` rows stay durably
`active` forever -- there is no connection left to close them. Every
`ChannelHub.start()` mints and durably records its own
`hub_incarnation_id` (`channel_hub_incarnations`) BEFORE it ever accepts a
connection, stamps it onto every registration row it itself accepts
(`channel_registrations.hub_incarnation_id`), and, in that same startup
transaction, closes every still-`active` row a PREDECESSOR incarnation (or
a legacy, pre-migration `NULL`-incarnation row) left behind
(`close_reason = "hub_lost"`). `channel_hub.channel_registration_status`
also refuses to trust such a row directly, read-time only: an
otherwise-`active` row whose incarnation is not the newest one recorded
reads as inactive with reason `CHANNEL_ORPHANED` -- covering the narrow
window before a fresh hub exists at all to run the closure above.
`ChannelReconnect.recover` reads through this SAME authoritative status
(never the raw SQL `state` column), so it is never falsely
`already_registered` against an orphaned row either.

### Reporting: "recovered" now also means "intake-ready"

A healthy binding with an adopted role package is still not a genuinely
recovered lane while its channel is closed, was never registered, or is
orphaned (see above) -- `lead_intake.LeadIntakePoll`'s Stop-hook poll AND
`lead_intake.LeadIntakeTransport`'s production announcement claims
(`_claim`/`_take_over_stale`, covering all four intake event kinds --
correction, work, assignment, control -- through `LeadIntakeRouter`)
withhold every offer/claim for exactly that reason, checked on the same
connection as the claim itself, so every surface that reports or acts on
lane health agrees with it:

* `lane_intent.resolve_lane_intent`'s `recover-existing` outcome for a
  `healthy_active` lane additionally requires `ObservedLaneState
  .channel_status.active`; without it the result is `not_achieved` with
  reason `channel_not_registered` and `next_command` set to this
  subcommand's argv.
* `start-lane`'s already-running output and `work-context`'s Brief both
  carry a `channel` object (`registration` status plus `intake_ready:
  bool`) -- a live worker is not the same fact as an intake-ready one.
* The Stop-hook `intake-poll` prints a typed no-offer
  (`{"decision": "allow", "no_offer": "channel_not_registered",
  "close_reason": ..., "pending": N, "recover": [...]}`, or the same
  facts on one line without `--json`) instead of silently doing nothing
  when a candidate exists but the channel does not -- the hook still
  exits `0`; withholding is not a failure.
