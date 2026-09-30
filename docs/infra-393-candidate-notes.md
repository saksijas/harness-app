# INFRA-393 candidate notes (read this first)

Goal: remove the Codex/Sol dependency from review and merge. A project's
Reviewer (the `merger` role) can be a Claude Code seat that receives
durable packets, with no Codex App Server reachable at any step.

Design: `docs/infra-393-runtime-seat-adapter-design.md`.
Flip procedure: `docs/operations/role-runtime-switch.md` (executed
literally by
`tests/test_reviewer_seat_flip.py::test_the_runbook_command_sequence_flips_a_codex_project_end_to_end`).

## What the candidate changes

* Provider per role is a topology setting (`roles.yaml`, `merger.runtime`).
  `merge_flow` composes, per project, either the unchanged Codex stack or
  the Claude stack, behind `RoutedChannels` / `RoutedDelivery` /
  `RoutedReports`.
* Migration `0128_seat_packets.sql`: the `seat_packets` table, and
  `channel_events` / `lead_intake_deliveries` admit `HARNESS_PACKET_READY`.
* `claude_seat_adapter.ClaudeCodeSeatAdapter` (`AgentSeatPort`): durable
  packet publish, `packet-fetch` receipt, supersede, activity.
* `claude_merger_delivery.ClaudeMergerDelivery`: the seat wake deliverer.
  It shares `reviewer_delivery_preflight` (claim, manifest, provenance,
  coordinator actions) with `CodexQueueDelivery`.
* `reviewer_channel_store.SeatReviewerChannels`: bind / rotate of the
  reviewer channel onto a seat, self-review refusal, the rotation requeue.
* `reviewer_seats.py` + CLI `reviewer-seat register|bind|rotate`,
  `review-context`, `packet-fetch`; `submit-review` runs its read-only
  gates before the inline admission reconcile.
* `merger_session.SeatReviewDriver`: the daemon's per-tick driver for
  seat-driven projects (no App Server connection involved).
* `project_teams.replace_reviewer_member`: the pair's reviewer member
  follows the channel in the same transaction.
* `duo_check.seat_handoff_outcome`: `candidate-ready` / candidate submit
  exit 0 for a verified seat handoff.
* Parity suite `tests/integration/test_reviewer_flow_runtime_parity.py`
  runs every reviewer-flow contract case against both stacks.

## Review-contract statements, per operation

Every refusal below is zero-write unless stated. "Clears" names the
supported command or event that ends the refusal.

### Deliver (`ClaudeMergerDelivery.deliver`)

* Entry point: `CandidateEmitter.emit`, `release_next_candidate`, the
  seat tick.
* State change: ONE transaction writes the dispatch receipt on
  `wake_deliveries` and the `seat_packets` row plus its
  `HARNESS_PACKET_READY` channel event; the wake returns to `pending`
  (`retry_pending: seat_receipt_pending`) until the packet is fetched.
* Identity: the channel cell's ACTIVE worker binding must be the exact
  `(cell, worker generation, session)` the ready channel generation was
  bound to (`seat_matches_channel`).
* Replay / crash: a matching receipt goes back through the port under its
  own `dispatch_key` (no-op if the packet exists, re-insert if missing).
  A receipt under a moved binding or changed digest is cleared and its
  packet superseded in one transaction, then one new packet is sent.
* Competing mutation: the delivery claim (token + expiry) and the
  `dispatch_key` uniqueness; a loser releases its claim.
* Refusals and what clears them:
  `channel_unavailable` / `seat_unbound` / `seat_generation_stale` ->
  `reviewer-seat register` + `bind|rotate` (which also resolves the
  coordinator action filed for it);
  `coordinator_action_pending` -> the curing `reviewer-seat` command, or
  the coordinator's operator-decision answer (the `apply_operator_decision`
  control command) for any other blocker;
  `seat_receipt_pending` -> the seat's `packet-fetch` (an ordinary wait);
  `seat_delivery_failed` -> ordinary retry on the next tick (no action
  filed, exception text not journaled).

### Packet fetch (`packet-fetch` -> `ClaudeCodeSeatAdapter.receive`)

* State change: one `BEGIN IMMEDIATE`: `published -> received` with
  `received_at`, `received_digest`, `receipt_id`; channel event `acked`;
  `seat_packet.received` journaled.
* Identity: the session must be the active binding of the packet's own
  `(seat_id, seat_generation)`.
* Replay: the same bytes and receipt, zero writes, only to the session on
  the receipt. Competing fetches serialize on the write lock.
* Refusals: `packet_not_found`; `packet_superseded` -> fetch the
  replacement named by `review-context`; `session_mismatch`,
  `seat_generation_stale` -> `reviewer-seat rotate` onto the new session.

### Admission

* Entry point: the seat tick (or `submit-review` inline, after its gates).
* State change: `record_wake_delivery_success` with
  `AdmissionProof(kind="channel_receipt")` read from the packet receipt;
  wake `pending -> delivered` bound to the channel `(thread, generation)`.
* Identity: receipt's dispatch key, channel compare-and-swap.
* Replay: an already admitted wake is a no-op. A rotation before
  admission makes the compare-and-swap fail; the rotation requeue already
  returned the wake to `pending`.

### Submit-review ordering

1. `check_submission_gates` (read only): unknown project, held review,
   channel not ready, thread/generation not the ready binding, provenance,
   `self_review_refused`.
2. Inline admission reconcile (only if the daemon has not admitted yet).
3. Prevalidation (manifest, verdict document, PR discovery and
   eligibility for approvals, `validate_only`), all before persistence.
4. Persist the verdict (a stale `submitted` row from a retired binding is
   superseded), then settle.

Clears: held review -> `review-resume`; stale thread/generation -> use the
values from `review-context`; self-review -> rotate the channel onto an
independent seat.

### Seat tick (`SeatReviewDriver`)

Per project per tick: restart sweep of resumable settlements; settle a
`submitted` verdict older than the grace; then the head pending wake:
wait (zero writes) with no ready channel / no seat / unfetched packet,
commit the admission when the packet is `received`, otherwise
`release_next_candidate` pinned to that event. Pacing memory is in
process only; exactly-once is the claim's and the dispatch key's job.
The mixed-runtime router answers `wake_dispatch`, so a Claude project is
driven beside a Codex one.

### Hold (one review at a time)

`codex_merger._seat_dispatch_holder`: a `pending` wake whose dispatch
receipt names the current channel and whose packet is `published` or
`received` holds the reviewer, so a burst is dispatched one at a time.
The hold survives a rotation (no worker-generation join term). Cleared by
the verdict settling, or by a rotation requeue.

### Register / bind / rotate

* `reviewer-seat register`: one `worker_bindings` row at cell
  `reviewer-seat:<project>`, invisible to the managed lead lifecycle.
  Replay of the same `(session, alias)` writes nothing; a restarted
  session replaces the active one with `--expected-generation`.
  Refusals: `session_invalid`, `profile_invalid`, `profile_unknown`
  (fix the argument); `seat_occupied` / `seat_generation_stale` (pass
  `--expected-generation` with the active generation);
  `seat_profile_conflict`; `builder_session`,
  `session_managed_elsewhere`, `builder_profile_shared` (use an
  independent session and profile).
* `reviewer-seat bind|rotate`: ONE transaction: channel bind/rotate at
  the channel generation, merger package bound at the CHANNEL key
  `(cell, channel generation)`, `replace_reviewer_member`, and the cure
  of pending Merger coordinator actions filed for `seat_unbound` /
  `seat_generation_stale` (`resolve_cured_merger_actions_in`, matched by
  exact `request_key`, journaled `coordinator_action.resolved`).
* Codex -> seat flip: `rotate` works with Codex unreachable. Wakes the old
  binding held (`delivered`, `claimed`, or `pending` under a dispatch
  receipt) return to a clean `pending` in the same transaction
  (`wake.requeued_for_seat_rotation`), FIFO preserved. Only a SETTLED
  verdict, a review or a merge settlement keeps a wake out; a verdict row
  still `submitted` for the retired binding does not (the new seat's
  submission supersedes it). `admitted` wakes are left to settlement and
  listed as `admitted_unsettled_event_ids` in the output.
* Replay: a completed rotate writes nothing; a `replacing` channel or a
  pair re-bind that never landed converges by running the same command.
* Competing mutation: channel compare-and-swap on
  `(thread, generation)`; two rotations have one winner, the loser gets
  `stale_channel`.
* Refusals (all before the first write): `seat_unbound` (register first),
  `seat_generation_stale` (pass the active generation),
  `self_review_refused` / `builder_profile_shared` (use an independent
  seat), `seat_package_collision`, `channel_missing` (use `bind`),
  `stale_channel` (re-read and retry), `merger_model_mismatch`,
  `stale_member` / `stale_team` / `team_uncertain` (team reconcile),
  `seat_runtime_unsupported` (topology names a non-seat runtime).

### Candidate-submit handoff

`duo_check.seat_handoff_outcome` (pure read): for a seat-routed project
a registered, not-yet-admitted wake is a verified handoff when it is
`admitted`, `dispatched; admission pending the Reviewer's fetch`,
`queued behind <event>`, or `waiting for a Reviewer seat`; `candidate-ready` exits 0 and names the
outcome. Anything else is a real failure (exit 1).

### Team rebind (`ProjectTeamService.replace_reviewer_member`)

On the caller's transaction. Checks runtime/model/provider against the
merger binding, the live pair (`uncertain` refuses; same member = replay,
zero writes; otherwise the member must equal `expected_previous`), the
owning channel row, and the proof (Codex: verified stamp; seat: the
merger package with intact hash). Then supersedes the live pair with
generation + 1. No live pair: returns `None` and the daemon's
`reconcile_existing` binds it later.

## Contract cases skipped, and why

* Parity `test_stale_seat_on_packet_fetch…[codex]`: unreachable for Codex
  (the App Server holds the input; there is no fetch receipt or seat
  session to go stale).
* Parity self-review cases `[codex]` (two): unreachable (Codex thread ids
  and Builder cell/session ids are disjoint identity spaces).
* The self-review account-identity comparison (design O4) is deferred:
  it needs a `claude auth status` probe or the INFRA-370 account records.
  `builder_profile_shared` is the interim check.

## Known remaining Codex dependencies

* `duo_check.probe_merger_task` round trip is Codex-only.
* Transcript-proof recovery commands are Codex-only.
* `writer_role` is still named `"sol"`, and the reviewer-fix path is not
  audited for seats.
* Cosmetic actor strings still say Codex/Sol.
* Rollback to Codex is untested (no App Server exists to test against).

## Activation

Activating this generation before any project flips is a no-op for live
behavior: the `MergerSession` bodies are byte-identical for Codex
projects, no seat driver is built while no project's merger is a seat,
and no channel is newly marked uncertain. Schema moves to 128 (additive
table plus a CHECK-widening rebuild of two tables; 0125/0126 stay
reserved by other lanes). A project changes behavior only when its
`roles.yaml` merger runtime is edited and the runbook is run.
