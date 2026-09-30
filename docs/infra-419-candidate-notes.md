# INFRA-419 — seat packet dispatch must wake the Reviewer

Graph node: "Seat packet dispatch must wake the Reviewer: pull-only leaves
packets unfetched". Deliverable: one visible wake per dispatched seat packet
via the existing wake route; idempotent; never gates `packet-fetch`.

## For the Reviewer: what this candidate is, and what the categorical fix is

**The categorical fix for "packets sit unfetched" is a MANAGED Reviewer
seat (INFRA-396, merged), not this candidate.** A Reviewer launched by the
managed review lane (`start-lane --lane review`) attaches the control
channel and registers with the hub exactly as a Builder seat does --
registration is keyed on the cmux binding, not on a `project_cells` row --
and the hub already pushes `HARNESS_PACKET_READY` events. For that seat the
hub's existing push IS the wake; nothing in this candidate is needed for
it to be told about a packet.

A HAND-LAUNCHED Reviewer has no cmux binding and no channel. Nothing can
be pushed or typed to it, by this candidate or by anything else: it learns
of a packet only when someone tells it. On 2026-09-21 every Reviewer on
the host was hand-launched, which is why packets waited (one for 55
minutes) until a human nudged the pane.

What this candidate adds is therefore deliberately small:

1. a GUARDED typed fallback for a managed seat whose push did not land
   (channel event published for at least 90 s AND the seat proven idle;
   never in the launch tick, so its Enter can never answer a trust or
   login dialog);
2. VISIBILITY for every seat, including hand-launched ones: the pending
   listing names a published-but-unfetched packet, why the seat was not
   woken, and an agent-runnable clearing command;
3. nothing that gates `packet-fetch`.

Weigh it as the fallback and the visibility. If both Reviewers become
managed seats, item 1 becomes a rarely used safety net and item 2 remains
useful. Read code, not run: no managed Reviewer existed on this host, so
the claim that a managed seat registers and receives the push rests on
`cmux_surfaces.py` (channel attachment in `CmuxLeadSeater.ensure` for any
lane) and `channel_hub.py` (registration lookup and `publish_pending`),
cited in section 0.

## 0. Design question answered first (correction after the first critique)

**Does a MANAGED review-lane seat register a control channel? Yes.**

* The review lane launches through the SAME seater as a Builder seat:
  `_review_seat_lane_recovery(... launcher=seater)` (`cli.py:7522`), fed
  `runtime.cmux_seater` by the daemon (`cli.py:20821-20835`) — the seater
  composed with `channel_launch=channel_launcher` and
  `channel_trust=channel_confirmer` (`runtime.py:1885-1887`, `1918-1925`).
* `CmuxLeadSeater.ensure` attaches hermes-control for ANY lane: the only
  condition is `classic_command is not None and self._channel_launch is not
  None` (`cmux_surfaces.py:5174`); `lane_role` is not consulted.
* The hub's registration is keyed on the cmux binding, NOT on a
  `project_cells` row: capability, `lead_seat_for(cell_id, session_id)`,
  project/profile/generation equality and classic evidence
  (`channel_hub.py:2728-2762`). `publish` skips continuation admission when
  the cell has no `project_cells` row and proceeds (`channel_hub.py:1216-1224`),
  and `publish_pending` already pushes every pending `HARNESS_PACKET_READY`
  event (`channel_hub.py:1526-1544`).

So for a registered managed Reviewer the hub's EXISTING push is the delivery,
and it is safe (it goes through the MCP channel, never the prompt buffer).

**The hub's typed fallback cannot serve a Reviewer, and it is not one check.**
`_bound_cell` (an active `project_cells` row, `lead_children.py:90-106`) gates
it twice (`channel_hub.py:2239` pre-filter, `:1779` inside the claim), and
`seat_is_idle` returns False without a `lead_turn.stopped` record
(`lead_wakes.py:406-413`) that the Stop hook journals only under the same
`_bound_cell` (`cli.py:14181`). `_bound_cell` is "the ONE binding predicate
every lead-hook path shares" (offers, child tracking, idle dispatch): widening
it would change every lead hook for a session that has no cell — larger and
less safe than it looks.

**Chosen design (smaller, safe):**

1. Registered seat: the hub push is the wake. The tick does nothing until the
   packet's channel event is `published` (`published_at IS NOT NULL`) — the
   same predicate as `channel_hub.py:1612-1613`; a published event proves the
   seat's channel registered, i.e. startup/trust/login dialogs are past.
2. The tick keeps ONE typed path, as the stalled-push fallback, under exactly
   the lead fallback's preconditions: event `published` for at least
   `CHANNEL_EVENT_FALLBACK_SECONDS`, AND `seat_is_idle(session)` (the packet's
   own event excluded, as the hub does). To make that proof obtainable the
   Stop hook journals `lead_turn.stopped` for one more exact case: a session
   that holds the active lead surface binding of the seat a `seat_packets`
   row was dispatched to. Nothing else reads that record for such a session.
3. Anything else (event `pending`, not yet idle, no binding, dead surface):
   type nothing, write NO terminal outcome, show it in the listing with an
   agent-runnable clearing command (`intake-signal --kind packet`).

## 1. Diagnosis (file:line on main b65c5b0e)

### (a) Where a seat packet is dispatched, and what is durable then

Every seat packet goes through ONE funnel,
`ClaudeCodeSeatAdapter.deliver` (`src/hermes_orchestrator/claude_seat_adapter.py:180`).
Its callers, all in `src/hermes_orchestrator/claude_merger_delivery.py`:

| call site | line | what |
| --- | --- | --- |
| `_dispatch_and_reconcile` | 603 | ordinary head dispatch of a candidate `review_wake` (and its replay / replacement after a moved binding) |
| `redispatch_review_wake` | 722 | INFRA-397 re-offer to the seat that now holds the channel (new generation -> new `dispatch_key`) |
| `deliver_ci_repair` | 1011 | `ci_repair` packet |

A correction / reviewer-fix follow-up is not its own packet type: the next
candidate of the issue is a new `review_wake` through line 603.
Those callers run in more than one process (the daemon's `SeatReviewDriver.tick`,
`merger_session.py:2529`; `candidate submit`'s inline emit; `submit-review`'s
inline reconcile), so a hook "at the call site" would have to exist in every one
of them.

Durable at that moment, in one transaction (`claude_seat_adapter.py:241-296`):

* a `seat_packets` row (migration `0128_seat_packets.sql`): `packet_id`
  (= `dispatch_key[:32]`), `dispatch_key` UNIQUE, `project_key`, `role`,
  `seat_id` (= the cell id `reviewer-seat:<project>`), `seat_generation`,
  `session_id`, `state = 'published'`;
* a `channel_events` row `(HARNESS_PACKET_READY, packet_id, session_id)` in
  state `pending`.

State machine: `published` -> `received` (the seat ran `packet-fetch`;
terminal) or `published` -> `superseded` (a newer dispatch for the same subject,
or a moved binding). There is no `answered` state on the packet: the verdict is
`submit-review`'s own record.

### (b) How a LEAD seat is woken today, end to end

Three layers, all keyed by `(kind, packet_id, session_id)`:

1. **Channel push** — `ChannelHub.publish_pending` (`channel_hub.py:1518-1545`
   for packets) pushes the pending `channel_events` row to the session's
   registered control channel. Needs an active `channel_registrations` row.
2. **Stop-hook offer** — `LeadIntakePoll.next_offer` (`lead_intake.py:623`)
   offers the packet when the session next Stops. It returns `None` at
   `lead_intake.py:636` for any session with no active `project_cells` row.
3. **The visible pane wake** — `ManualIntakeSignal.send`
   (`lead_intake.py:1474`). This is the ONE function that types into a seat's
   pane: the closed-grammar envelope `"<KIND> <32-hex packet id>\n"` through
   `CmuxControlPort.deliver_intake_envelope` (`cmux.py:1412`). It is what the
   operator's `intake-signal` command (`cli.py:19091`) and the hub's stalled
   event fallback (`channel_hub.py:1547`, wired at `channel_hub.py:1060`) use.
   * finds the pane by cell id: `CmuxSurfaceBindings.active_lead(cell_id)`
     (`cmux_surfaces.py:1352`), then proves `binding.session_id == session_id`
     and `is_classic` (`cmux_surfaces.py:1265`);
   * missing / other-session / non-classic binding, cmux unavailable, or a dead
     surface: raises `IntakeRefused` BEFORE any write or send
     (`lead_intake.py:1521-1534`, `1587-1599`);
   * idempotency: the `lead_intake_deliveries` row, UNIQUE
     `(kind, packet_id, session_id)` (0128 already admits
     `HARNESS_PACKET_READY`), written `announced` BEFORE the pane write
     (`lead_intake.py:1601-1628`), so a crash after typing never types twice;
   * pacing/retry: none of its own. The paced re-nudge that exists
     (`response_watchdog.py`, `fallback_stalled_channel_events`) keys on a
     `channel_events` row that reached `published` and on the session's
     `project_cells` row / `lead_turn.stopped` journal (`seat_is_idle`,
     `lead_wakes.py:193`).

Can that route address `reviewer-seat:<project>` as-is? **Almost.** A managed
review-lane launch (INFRA-396) seats through `CmuxLeadSeater.ensure`, so the
cell has an active `role='lead'` `cmux_surface_bindings` row with classic
evidence (`cmux_surfaces.py:4656`), and `lead_intake._PACKET_SOURCES`
(`lead_intake.py:111-117`) already maps `HARNESS_PACKET_READY` to
`seat_packets`. Two gaps:

* `cmux.INTAKE_SIGNAL_PATTERN` (`cmux.py:74-78`) never learned the fifth kind —
  `deliver_intake_envelope` raises `ValueError` for `HARNESS_PACKET_READY`
  although `lead_intake.INTAKE_ENVELOPE_PATTERN`, `channel_events` and
  `lead_intake_deliveries` all admit it;
* nothing ever CALLS the route for a seat packet.

### Why packets sit unfetched (live evidence, read-only, 2026-09-21)

Live `state.db`: all four seat packets have a `HARNESS_PACKET_READY`
`channel_events` row with `attempts = 0`, `published_at IS NULL`, moved to
`acked` only at the moment of `packet-fetch`; zero `lead_intake_deliveries`
rows of that kind; zero `project_cells` rows for a `reviewer-seat:*` cell; both
active reviewer `worker_bindings` have `cmux_surface_uuid IS NULL`. One packet
(`805f7671…`) waited 57 minutes. So for a Reviewer seat: layer 1 never pushes
(no channel registration), layer 2 returns `None` (no `project_cells` row), and
layer 3 is never called. The role contract (`prompts/claude-merger.md:9-13`)
promises a `HARNESS_PACKET_READY` signal that nothing sends.

The paced re-nudges cannot be reused unchanged: both need a `published` channel
event and a `project_cells` session, and `seat_is_idle` needs `lead_turn.stopped`
records a reviewer session never journals ("never stopped" reads busy forever).

### (c) A hand-launched Reviewer (no surface binding)

Nothing can reach it through cmux: `active_lead(cell)` is `None`, so the signal
refuses before any send. The packet stays `published` and pullable exactly as
today (`review-context` names `pending_packet`; `packet-fetch` works). The
listing must say the seat was not woken, with the command to type.

## 2. What is built (after the first critique)

`src/hermes_orchestrator/seat_packet_wakes.py` — `SeatPacketWakes.tick()`, one
daemon maintenance step right after `seat_driver.tick()`:

* **The hub's push is the wake** for a registered managed seat (section 0).
  The tick is only the stalled-push fallback the hub cannot provide for a
  session with no `project_cells` row, plus the visibility of unfetched packets.
* **Derived from durable state** (`_PACKET_SELECT`, `:87`): every `seat_packets`
  row still `published`, joined to its own `HARNESS_PACKET_READY` channel event,
  with two terminal markers — the `seat_packet.wake_sent` event and the route's
  `lead_intake_deliveries` row.
* **The safety rule** (`_waiting_reason`, `:152`): the automatic tick types ONLY
  when the packet's channel event is `published` with `published_at` at least
  `SETTLE_SECONDS` (90 s = `channel_hub.CHANNEL_EVENT_FALLBACK_SECONDS`) old AND
  `lead_wakes.seat_is_idle(session, exclude_channel_event_id=<its own event>)`
  holds — the lead fallback's own preconditions. A published event proves the
  seat's channel registered, which cannot happen while a channel-trust,
  folder-trust or login dialog is up; the Stop proves the prompt is idle.
  Otherwise the tick types nothing and WRITES nothing. The launch + dispatch +
  wake same-tick case therefore never types.
* **The idle proof is obtainable**: the Stop hook journals `lead_turn.stopped`
  for one more exact case (`journals_stops`, `:129`; `cli.py:14191`): the session
  that holds the ACTIVE lead surface binding of the seat a `seat_packets` row
  names. A hand-launched session stays inert.
* **One route**: `ManualIntakeSignal.send(kind=HARNESS_PACKET_READY, ...)`
  (`_attempt`, `:293`). No new transport or table; the only transport change is
  the fifth kind in `cmux.INTAKE_SIGNAL_PATTERN`.
* **Terminal means typed.** The route refuses BEFORE any write, so a refusal
  (`no_surface_binding`, `surface_bound_to_other_session`, `signal_refused`,
  `cmux_error` raised before the delivery row, `cmux_not_configured`) is retried
  next tick; only the FIRST refusal is journaled, once, under
  `seat-packet-wake-refused:<packet_id>` (`wake_refused_event_id`, `:110`). A
  typed envelope is recorded as `seat-packet-wake:<packet_id>`; a delivery row
  (crash before that event, an operator's own signal, a Stop-hook offer) is
  honoured and never typed again. Cost of a waiting packet: one read per tick.
* **Wake text**: the fixed envelope `HARNESS_PACKET_READY <packet_id>`; the role
  contract (`prompts/claude-merger.md`) maps it to `packet-fetch`.
* **Best effort**: `tick()` never raises; nothing in `packet-fetch`,
  `review-context`, the seat driver or the delivery adapter reads these events.
  Held with the other automatic steps while the system is not "on" (INFRA-330).
* **Deliberate signal**: `intake-signal --kind packet` (`cli.py:1988`, mapping
  `cli.py:19150-19154`). ASYMMETRY, as `ManualIntakeSignal`'s docstring states
  it: the automatic tick needs the published + idle proof because no metadata
  proves a prompt buffer empty; the deliberate invocation IS the ownership
  assertion, so it is not under the tick's guard (every fail-closed check of the
  route still applies).
* **Listing**: `wake-deliver-administrative --project P --list-pending` gains
  `seat_packets` (`unfetched_packets`, `:321`): `woken`, `wake pending`, or
  `seat not woken: <reason>`, plus `pane_bound` and the clearing action.

## 3. Waiting states and their clearing actions

Every command below is printed filled-in by the listing.

| state (listing `wake`) | meaning | clearing action an AGENT can run |
| --- | --- | --- |
| `woken` | envelope typed (or offered) | none; the seat fetches |
| `wake pending` | published, settled, idle | none: the next daemon tick types it (start/resume the daemon) |
| `seat not woken: channel_not_connected` | the seat's channel never took the push — startup not proven past, or a hand-launched seat | **never `intake-signal`** (correction 267a7c2e P3): a trust or login dialog may be on the pane and the signal's trailing Enter would confirm it. Wait for the push, or the Reviewer session itself runs `hermes-orchestrator packet-fetch --session <s> --packet <id>` — which is also the only action for a seat with no bound pane |
| `seat not woken: channel_push_settling` | pushed < 90 s ago | none: wait; or the same `intake-signal` |
| `seat not woken: seat_not_proven_idle` | pushed, but no Stop newer than the last turn start (the seat is mid-turn, or never stopped) | **never `intake-signal`** (correction 267a7c2e P3): the pane is mid-turn. Wait for the seat's next Stop — the daemon then wakes it — or the Reviewer session runs the `packet-fetch` line |
| `seat not woken: no_surface_binding` / `surface_bound_to_other_session` / `signal_refused` / `cmux_error` / `cmux_not_configured` | the route refused; retried every tick | the same `intake-signal` (bound), else the `packet-fetch` line |

`intake-signal` has no `--project` flag (`cli.py:1982-1989`): the exact command
is `--cell --session --packet --kind packet`, and that is what the listing
prints. `start-lane --project P --lane review` is NOT a clearing action for a
live seat: it only relaunches a DEAD MANAGED seat, answers `seat_alive` for a
live managed one (`review_seat_lane.py:403-413`) and must not be run beside a
live hand-launched Reviewer (`seat_unmanaged`, `:415-427`).

**Live-host fact (read-only, 2026-09-21):** every Reviewer on this host is
hand-launched: zero `reviewer-seat:*` cmux bindings and zero channel
registrations. For them only the listing helps, until the seat is managed
(`start-lane --lane review` after the hand-launched one is stopped); then the
push, the guarded fallback and `intake-signal` all apply.

## 4. Deliberately NOT built

* no new transport, table, migration or channel kind; no free-text typing;
* no gating: no dispatch, fetch, admission or settlement reads the wake;
* no widening of the hub's typed fallback: `ChannelHub.
  fallback_stalled_channel_events` stays gated on `_bound_cell` at both sites,
  so exactly one mechanism ever types a seat packet (correction 267a7c2e P2
  weighed relaxing it and did not — see section 8);
* `_bound_cell` itself is untouched; the two lead HOOKS (Stop and
  `UserPromptSubmit`) fall back to `managed_seat_cell` for the one exact
  managed seat a packet was dispatched to, so a Reviewer seat's turn boundary
  is recorded at both ends (correction 267a7c2e P2);
* no pacing/backoff: a refused packet costs one bindings read (plus one cmux
  liveness call when bound) per tick;
* no change to the Codex route: no `seat_packets` rows, nothing selected.

## 5. Interactions

* **INFRA-414** (`origin/feature/infra-414`): merges clean.
* **INFRA-420** (`origin/prep/infra-420-wip`) adds a `holding` list to the same
  `list_pending` dict (`administrative_wake_delivery.py`) and the same CLI
  render: two adjacent additions — keep BOTH (`seat_packets` and `holding` do
  not collide). Reconciling the two messages for one unfetched candidate: 420's
  `awaiting_verdict ... none: the Reviewer holds this candidate` is true only
  once the packet is `received`; while the packet is still `published` the 419
  line (`seat not woken` / `wake pending`) is the operative one, so the second
  lander should word 420's row "dispatched, not fetched yet — see the packet
  line" for a wake whose packet is still `published`.
* **INFRA-421** (lost lead surface binding self-heals): a healed binding for the
  SAME session is now woken by the next tick on its own (refusals are no longer
  terminal).

## 6. First critique (cfca15ef) and what changed

* **C1** — the tick typed text + Enter into a just-launched pane. Now guarded by
  the published channel event + settle + `seat_is_idle` (`seat_packet_wakes.py`
  `_waiting_reason :152`, `_wake :230`); tests
  `test_a_dispatched_packet_wakes_the_bound_seat_exactly_once` (pending → nothing
  typed, NO outcome, snapshot unchanged across ticks, incl. the same-tick
  dispatch+wake; published without Stop → nothing; published + Stop → one wake),
  `test_a_freshly_pushed_event_is_given_its_settle_time_first`,
  `test_the_stop_hook_stays_inert_for_a_hand_launched_reviewer`.
* **I1** — refusals were terminal. Now only a typed envelope is
  (`_PACKET_SELECT :87`, `_record`); test
  `test_a_transient_refusal_is_retried_and_the_wake_is_sent_once`.
* **I2** — no agent-runnable clearing action. `intake-signal --kind packet`
  (`cli.py:1988`, `:19150`), `_clearing :401`; test
  `test_the_deliberate_signal_clears_a_waiting_packet_and_the_tick_stays_quiet`
  runs the listed command through `cli.main`.
* **M1** — `test_the_daemon_command_ticks_the_runtimes_wake_step` drives
  `cli.main daemon --once` (fails without `seat_packet_wakes=
  runtime.seat_packet_wakes`); `tests/test_runtime.py` asserts the cmux-less and
  the cmux composition. The file docstring now lists the real entry points.
* **M2** — params renamed `dead_surface`; `lost_binding` is a real
  `mark_lost` binding → `no_surface_binding`.
* **M3** (inherited) — a send that RAISED after the delivery row: the listing
  says `seat not woken: cmux_error` (not "woken"), and `intake-signal` re-types.
  A crash between the row and the pane write still reads `woken`.
* **M4** — see section 5.

## 7. Where it landed (file:line)

* `src/hermes_orchestrator/seat_packet_wakes.py` — everything above.
* `src/hermes_orchestrator/cmux.py` `INTAKE_SIGNAL_PATTERN` — fifth kind.
* `src/hermes_orchestrator/cli.py` — `_run_daemon` collaborator (`:3992-4000`),
  daemon wiring (`:20851`), `intake-signal --kind packet` (`:1988`, `:19150`),
  Stop journal for a dispatched managed seat (`:14191`), listing render.
* `src/hermes_orchestrator/runtime.py` — composition with / without cmux.
* `src/hermes_orchestrator/administrative_wake_delivery.py` `list_pending`.
* `prompts/claude-merger.md`, `docs/operations/role-runtime-switch.md`.
* Tests: `tests/integration/test_seat_packet_wake.py`,
  `tests/test_seat_packet_wake_reoffer.py`, `tests/test_runtime.py`.

Searched for an existing pattern before building: `ManualIntakeSignal`,
`LeadIntakeRouter`/`LeadIntakeTransport` (metadata only — never types),
`ChannelHub.publish_pending` / `fallback_stalled_channel_events`,
`ResponseWatchdog._maybe_nudge`, `LeadWakes.commit` + `wake_routes.py`
(`HERMES_LEAD_WAKE`, coordinator-pane only), `CmuxWakeAnnouncer`, the Stop-hook
`LeadIntakePoll`. `ManualIntakeSignal.send` is the only one that types into an
arbitrary bound seat pane and already knows the packet kind, its source table
and its dedup row; `ClaudeCodeSeatAdapter.receive` already settles that row to
`delivered` on fetch (`claude_seat_adapter.py:444-450`).

## 8. Corrections after review (267a7c2e)

Reviewed sha `47f7ce22`; merged `origin/main` first (`fbd1620b`). Three
Important packets. The Reviewer's nine repros
(`.../pre/INFRA-419/repro/test_repro.py`) all passed on the reviewed sha; the
seven that assert a defect now fail, and the two controls
(`test_R3_control_one_packet_with_the_same_timing_IS_typed`,
`test_R6_hand_launched_seat_is_a_clean_noop`) still pass.

| packet | change (file:line) | test | repro that stopped passing |
| --- | --- | --- | --- |
| **P1** transient fault was terminal and the listing lied | `seat_packet_wakes.py` `wake_claim_id` (`:127-151`) and the `claim_id=` argument to `send` (`:428`); only `announced`/`delivered` count as `signalled` in `_PACKET_SELECT` (`:104-107`); `unfetched_packets` derives `woken` from the row state and the waiting reason live (`:470-497`) | `tests/integration/test_seat_packet_wake.py::test_one_transient_cmux_fault_is_retried_and_types_exactly_once`, `::test_an_envelope_already_on_the_pane_is_never_typed_a_second_time`; `FAILURES` now pins the route's own claim event | `R1`, `R2`, `R1b` |
| **P2** no per-session arbitration | `seat_packet_wakes.py` `stalled_by_session` (`:205-227`), the whole stalled set in `_waiting_reason` (`:231-268`), one typed wake per session in `tick` (`:316-345`); `lead_wakes.py` `seat_is_idle` gains three turn-START branches — `SEAT_PACKET_WAKE_SENT_EVENT`, the packet's `announced`/`delivered` delivery row, and `PROMPT_SUBMITTED_EVENT_TYPES` (`:509-527`); `native_intent.py` `record_prompt_submitted` falls back to `managed_seat_cell` (`:1105-1121`) | `::test_one_seat_is_typed_at_most_once_per_tick`, `::test_two_stalled_packets_never_prove_each_other_busy`, `::test_a_prompt_typed_into_the_seat_holds_the_wake_until_its_stop`, `tests/test_lead_wakes.py::test_the_mirrored_turn_start_identities_match_the_modules_that_own_them` | `R3`, `R4`, `R5`, `R7` |
| **P3** the offered clearing action was the forbidden keystroke | `seat_packet_wakes.py` `_UNSAFE_TO_SIGNAL` + `_clearing` (`:538-604`); `lead_intake.py` both kind refusals named from `_PACKET_SOURCES` (`:195-201`, `:1503-1511`); `docs/operations/role-runtime-switch.md` block reordered after the `packet-fetch` sentence and its clearing list rewritten | `::test_the_clearing_action_for_an_unready_channel_never_types`, `::test_the_clearing_action_for_a_busy_seat_never_types`, `tests/test_lead_intake.py::...::test_an_unknown_kind_is_refused_by_naming_every_legal_kind`; `::test_the_deliberate_signal_clears_a_waiting_packet_and_the_tick_stays_quiet` now drives `channel_push_settling`, the state the signal IS offered for | (no repro; the C1 Critical this resubmission exists to close) |

### P2: why the loop stayed instead of the hub's fallback

The Reviewer preferred relaxing `ChannelHub.fallback_stalled_channel_events`'s
`_bound_cell` gate (`channel_hub.py:1779`, `:2239`) with `journals_stops` and
deleting the loop. That cannot serve P1, and the two packets are one change:

* the hub calls `self._fallback.send(kind=…, packet_id=…, cell_id=…,
  session_id=…)` (`channel_hub.py:1676-1681`) with **no `claim_id`**, i.e. the
  exact one-shot path that writes `lead_intake_deliveries` `announced` BEFORE
  the pane write (`lead_intake.py:1585-1628`) — the defect P1 requires
  removing. Giving the hub a claim id would change the delivery semantics of
  every assignment, correction, control and work envelope, which its own
  claim/done markers are built around.
* the hub fires **once per event** and resumes a failed shot only by a
  time-based lease renewal (`_claim_fallback`'s `_fallback_lease_cutoff`
  compare-and-set). P1's R1/R2 require the retry on the NEXT tick, resolved
  against the pane; a lease renewal cannot do that.
* the hub's fallback is also optional (`if self._fallback is None: return ()`),
  while a `seat_packets` row exists whenever a seat packet is dispatched.

So the loop kept the seat and borrowed the hub's ARBITRATION verbatim —
`stalled_by_session` is the hub's per-session stalled set, `woken_sessions` is
its `signalled_sessions`, and the turn-start evidence went into `seat_is_idle`
beside `FALLBACK_SIGNALLED_EVENT_TYPE` rather than into a second predicate.
Idleness still has exactly one definition, and `_bound_cell` still decides
which mechanism owns a session, so neither can type into the same pane.

## 9. Correction c04c2b90

Reviewed sha `49050299`; two packets. `origin/main` merged again first
(`90d4f66c`, INFRA-443 — well past the `19f247c3` the Critical cited:
INFRA-385, 395, 399, 421, 422, 425, 443 and more have landed since).

### P1 (Critical) — the head did not merge onto main

`git merge origin/main` conflicts in exactly the two files the Reviewer
named, and git's keep-both output is wrong in both. Each hunk resolved by
hand; no `--theirs` / `--ours` anywhere.

**`administrative_wake_delivery.py` (one hunk, ~866-964).** INFRA-420 added
a `"holding"` key AND the whole `_holding_wake` method at the site this
candidate added `"seat_packets"`. The main-side hunk therefore spans from
the `"holding"` entry, through `list_pending`'s closing `}`, through all of
`_holding_wake`, and ends INSIDE `_holding_wake`'s own return dict — so a
concatenation in the wrong order drops `"seat_packets"` into
`_holding_wake`'s dict, where `moment` (a `list_pending` local) is
undefined: `NameError` on every `--list-pending`, 22 failures.

Resolution: both keys are listed as SIBLING entries of `list_pending`'s own
return dict, `"seat_packets"` then `"holding"`, and `_holding_wake` follows
unchanged from main:

```python
    "wakes": [self._pending_wake(project_key, row, moment) for row in rows],
    # INFRA-419: ... INFRA-420's ``holding`` key is the SIBLING entry
    # below -- both are additions to THIS dict (``list_pending``'s return
    # value), never to ``_holding_wake``'s: keep both here.
    "seat_packets": unfetched_packets(self._database, project_key, now=moment),
    "holding": [self._holding_wake(project_key, row) for row in holding],
}
```

`moment` is bound at the top of `list_pending` and is the only variable
either entry needs; `holding` is main's own row list, selected just above.

**`cli.py` (one hunk, ~5115-5132).** Both sides add an unpacked generator to
the SAME `"\n".join([...])` human render, and the two generators iterate
different sequences (`listing["seat_packets"]` vs `listing["holding"]`), so
concatenating the two bodies inside one `*( ... )` is a `SyntaxError`.

Resolution: two separate `*( ... )` blocks — the packet lines keep their
`*(` opener and get their own `),`, and the held-wake lines get a fresh
`*(` of their own (with a comment saying why they can never share one).
Render order matches the dict: undelivered wakes, then seat packets, then
`HOLDING` lines.

Everything else in the merge auto-resolved (`lead_intake.py`, `runtime.py`,
`docs/operations/role-runtime-switch.md`, `tests/test_lead_intake.py`,
`tests/test_runtime.py`). No migration collision: main's newest is
`0130_events_type_aggregate_index.sql` and this candidate adds none.

### P2 (Important) — the hub's settle-window cutoff now applies to the idle proof

`stalled_by_session` collected EVERY unfetched sibling's channel event into
the per-session exclusion set regardless of age, so a push the hub made 10 s
ago was excluded from the idle proof and seat A's envelope + Enter went into
the pane inside sibling B's settle window (Reviewer probe
`test_delta2.py::test_R12`, reproduced on the merged tree: `typed:
['HARNESS_PACKET_READY 6e84b6…']  listing: [('6e84b6','woken'),
('bbbbbb','seat not woken: channel_push_settling')]`). That was a THIRD
definition of idleness, and it contradicted this candidate's own
`channel_push_settling` rule for a packet's OWN push.

Fix (`seat_packet_wakes.py`):

* `_push_state(row, now, settle)` is the hub's selection test for one
  channel event — `state = 'published' AND published_at IS NOT NULL AND
  published_at <= now - <bound>` — returning `None` (stalled) or the waiting
  state (`channel_not_connected` / `channel_push_settling`).
* `stalled_by_session(rows, *, now, settle)` admits a row only when
  `_push_state` says stalled. A younger push therefore stays in
  `seat_is_idle`'s `COALESCE(acked_at, published_at, …)` MAX and the seat
  reads busy.
* `_waiting_reason` calls the SAME `_push_state` for the packet's own push,
  so a packet can never be excluded by a rule its own state would refuse.
* One `now` and one bound per tick / per listing read, shared by the stalled
  set and every idle proof it feeds.

**The bound is reused, not restated.** `SETTLE_SECONDS = 90.0` is gone;
`seat_packet_wakes.settle_seconds()` delegates to
`lead_intake.channel_event_fallback_bound_seconds()` — the accessor
`LeadIntakePoll._acquire` already used, whose docstring already calls it
"the ONE staleness bound both fallback paths share" — which lazily returns
`channel_hub.CHANNEL_EVENT_FALLBACK_SECONDS` itself. It was renamed from
`_channel_event_fallback_bound_seconds` (public now that a third module
shares it) and its docstring names this caller. It stays LAZY for the reason
already recorded there: `channel_hub` imports `CORRECTION_READY` /
`WORK_READY` / `IntakeRefused` / `ManualIntakeSignal` from `lead_intake`,
which `seat_packet_wakes` imports, so a top-level import the other way is
circular — and it would also drag the hub's sockets/psutil/sidecar into the
pure read behind `wake-deliver-administrative --list-pending`. The number is
never copied, and `SeatPacketWakes(settle=None)` resolves it per tick rather
than freezing it into a default argument at import time.

Tests (`tests/integration/test_seat_packet_wake.py` — this candidate's
seat-packet tests live there and in `tests/test_seat_packet_wake_reoffer.py`;
there is no `tests/test_seat_packet_wakes.py`):

* `test_a_siblings_fresh_push_holds_the_wake_until_it_too_has_settled` — the
  R12 shape in both directions. A stalled 3600 s, Stop 1800 s ago, sibling B
  pushed 10 s ago: one tick types NOTHING, the listing reads A
  `seat_not_woken: seat_not_proven_idle` and B `channel_push_settling`, and
  no `seat_packet.wake_*` event is written. The same push aged past
  `settle_seconds()`: the next tick types A's envelope exactly once.
* `test_the_settle_bound_is_the_hubs_own_constant_and_not_a_copy` — pins
  `settle_seconds() == channel_hub.CHANNEL_EVENT_FALLBACK_SECONDS` through
  the shared accessor, so the indirection can never drift off the hub.

### Review contract — `stalled_by_session` (`seat_packet_wakes.py`)

* **Entry point.** Exactly two callers, both in this module:
  `SeatPacketWakes.tick()` (the daemon's one seat-packet maintenance step,
  run right after `seat_driver.tick()`) and `unfetched_packets()` (the pure
  read behind `wake-deliver-administrative --project P --list-pending`).
  Nothing else imports it; no dispatch, fetch, admission or settlement path
  reads it.
* **What it is.** A read-only projection of rows the caller already
  selected: given the tick's `_PACKET_SELECT` rows, a `now` and the shared
  settle bound, it returns `{session_id: {channel_event_id, …}}` for the
  pushes that are STALLED by the hub's own definition. It opens no
  transaction, executes no SQL, writes no row and no event, and raises
  nothing on a row with a missing or unparseable `published_at` (that row is
  simply not stalled). It is a proof about state, never a change to it.
* **Why the set exists.** Its members are EXCLUDED from
  `lead_wakes.seat_is_idle`'s turn-start evidence, so the packets that are
  themselves waiting cannot stand as proof that the seat is busy with them
  (INFRA-245's mutual-suppression shape). Membership widens what may be
  typed, so it is deliberately the NARROWER of the two readings: a push that
  is not provably stale stays as busy evidence and the seat is left alone.
* **Cases tested.** `test_two_stalled_packets_never_prove_each_other_busy`
  (two aged pushes, neither suppresses the other — one wake);
  `test_a_siblings_fresh_push_holds_the_wake_until_it_too_has_settled` (a
  10 s-old sibling is NOT stalled, nothing is typed; past the bound it is,
  and one envelope goes out); `test_a_freshly_pushed_event_is_given_its
  _settle_time_first` (the packet's own push, same predicate);
  `test_one_seat_is_typed_at_most_once_per_tick`;
  `test_the_settle_bound_is_the_hubs_own_constant_and_not_a_copy`.

`origin/main` advanced again mid-round (`cb7ace3c`, INFRA-398 Ponytail
review gate, which touches `cli.py`, `cmux.py`, `prompts/claude-merger.md`
and the runbook). It was merged too; that one auto-resolved with no
conflict, and every number below is from the tree that contains it.

### Verification

* `tests/test_administrative_wake_delivery.py tests/integration/
  test_seat_packet_wake.py tests/test_seat_packet_wake_reoffer.py
  tests/test_channel_hub.py tests/test_lead_intake.py tests/test_lead_wakes.py
  tests/test_runtime.py tests/test_native_intent.py tests/test_merger_prompt.py`
  -> **651 passed, 1 failed**:
  `tests/test_merger_prompt.py::test_prompt_is_one_operational_paragraph`,
  PRE-EXISTING on main -- proved by swapping `origin/main`'s own
  `prompts/claude-merger.md` in and re-running: it still fails. This
  candidate's edit to that prompt is inside an existing paragraph and adds
  none, so the pinned paragraph count is identical on both trees.
* `tests/test_cli.py` (through the heavy lock wrapper) -> **763 passed,
  2 failed**, both on the known pre-existing list
  (`test_orchestrator_workspace_ensure_reconciles_a_title_only_suffix_change`,
  `test_candidate_ready_still_refuses_a_genuine_mismatch_after_partial_settlement`).
  The third listed pre-existing failure,
  `test_command_permit_run_sigint_reaps_wrapped_child_before_permit_frees`,
  passed.
* Reviewer probes on the corrected tree: `test_R12` now FAILS (the defect is
  gone -- `typed: []`, A `seat_not_proven_idle`, B `channel_push_settling`);
  `test_R8` and `test_R9` still fail (still fixed by 267a7c2e).
* `ruff check` on the four changed `.py` files: all checks passed. No
  existing file was reformatted.
