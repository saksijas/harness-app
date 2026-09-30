# INFRA-393 slice 3 design: a role-agnostic runtime seat adapter with a Claude reviewer on it

This design follows the operator's correction: one adapter per runtime behind `AgentSeatPort`, with roles as thin services on top. I verified the facts in the brief against the code and they hold; the ones the design depends on are cited inline as path:line. Nothing in the repo was edited.

## 0. Findings that shape the design

- **The durable half of the channel store never touches the RPC client.** The durable half of `CodexMerger` is `codex_merger.py:3995-5940` (wake registration, admission, release) and `:7151-7936` (CI-repair queue). It uses only `_database`, `_now`, `_events`, `_project`, `_wake_claim_lease_seconds` and the journal and reproof helpers. `_rpc` appears only in the thread-lifecycle methods (lines 1814-3360 and 5945-6926).
- **The Codex pin is enforced in the constructor.** `CodexMerger.__init__` runs `_configured_identity` for every project (`codex_merger.py:1859-1860`), which reaches `_validate_merger_binding` and refuses any non-codex runtime (`:383`).
- **The ambiguity latch is driven by the journal, not by the transport.** `_ambiguous_predecessor` reads `wake_admission.*` rows (`codex_merger.py:534-600`). Any deliverer that writes through `merge_flow.wake_admission_journal` (`merge_flow.py:1275`) gets the latch unchanged.
- **Failed attempts keep the dispatch receipt.** `record_wake_attempt_failed` resets only `state` and the claim columns (`codex_merger.py:5076-5090`), so reconciling from the receipt works for any transport.
- **The repo already separates transport ACK from semantic receipt.** A correction's channel ACK proves only that the signal arrived. Acceptance is fetch plus ack carrying `payload_sha256` (`channel_hub.py:3314-3327`, `lead_outbox.py:321-355`). `intake-fetch` makes zero state change by contract (`cli.py:13295-13302`), so it must not be overloaded to record a receipt.
- **Channel packets are derived from source tables.** Four places list packet sources or kinds (or both) today:
  - `lead_intake._PACKET_SOURCES` (`lead_intake.py:99-104`);
  - the watchdog's copy (`response_watchdog.py:229-246`);
  - `publish_pending` (`channel_hub.py:1260+`);
  - the `kind` CHECK constraints on `channel_events` and `lead_intake_deliveries`, last widened by table rebuild in migration 0040.
- **The in-flight branches do not overlap the merger files.** INFRA-385/386/388 do not touch `codex_merger.py`, `codex_queue.py`, `merger_turns.py`, `merge_flow.py` or `channel_hub.py`. All three touch `cli.py` and `tests/test_db.py`. 386 also touches `reviews.py`, and 388 touches `profiles.py` and `response_watchdog.py`.
- **Migration 0128 is free to ship.** 386 carries a test-only fixture named `tests/fixtures/0128_bare_rollback_probe.sql`. It is never shipped and shares only the filename number.

## (a) Modules and symbols

**1. `runtime_adapters.py` (new): a registry keyed by runtime.** This is a no-behavior-change migration of slice 2's registry.
- `RuntimeAdapter` carries the fields below.
  - `runtime`, `capabilities`, `provider` and `prompt_delivery_mode`.
  - `model_pins: Mapping[role, str]`. Codex has `{"merger": "gpt-5.6-sol"}`. Claude-code and hermes have none.
  - `roles_enabled: frozenset[str]`. This is a rollout gate, not a pairing table. Initially codex has `{merger}`, claude-code has `{implementer}` and hermes has `{orchestrator}`.
  - `role_factories: Mapping[role, str]`. Codex has `{"merger": "build_codex_merger_stack"}`.
- `ROLE_REQUIREMENTS: dict[role, RoleRequirement(required_capabilities, lane_role, packet_types)]` absorbs two near-duplicate tables.
  - They are `role_bindings.ROLE_REQUIRED_CAPABILITIES` (`role_bindings.py:63-67`) and `role_topology.KIND_REQUIRED_CAPABILITIES` (`role_topology.py:116-121`). The latter additionally covers `harness`, which the merged table must keep.
  - Both remain as derived aliases.
- `role_runtime_adapters.py` becomes a façade.
  - `resolve(role_kind, runtime)` builds today's `RoleRuntimeAdapter` view. It succeeds when the runtime is registered, the role is in `roles_enabled`, and the role's required capabilities are a subset of the adapter's capabilities.
  - `IdentityPolicy` is `(adapter.provider if pinned, model_pins.get(role))`.
  - `factory_hook` is `role_factories.get(role)`.
  - All seven call sites and `tests/test_role_runtime_adapters.py` stay green without modification. The call sites are `duo_check.py:219`, `codex_merger.py:102`, `launch_packages.py:124`, `merge_flow.py:1701`, `project_teams.py:55,1187` and `role_bindings.py:58,109,118`.
  - The cross-kind caveat in the docstring (`role_runtime_adapters.py:36-44`) no longer applies once the registry is keyed by runtime.
- Slice 3 then makes two changes to the claude-code adapter.
  - It adds `merger` and `orchestrator` to `roles_enabled`, and adds the `merge` and `git-write` capabilities.
  - It sets `role_factories["merger"]="build_claude_merger_stack"`.
  - The orchestrator role launches through the same `appended_system_prompt` policy, and the coordinator keeps driving only `hermes-command` intents.

**2. `agent_seat_port.py` (new).**
- `SeatRef(runtime, project_key, role, seat_id, generation, session_id)`.
- `SeatPacket(packet_type, subject_ref, body, dispatch_key)`.
- `SeatAdmission(input_digest, admitted_at, receipt_id, session_id)`.
- `SeatActivity(kind: "idle"|"active"|"uncertain", reason)`.
- `Protocol AgentSeatPort` with methods `attach`, `deliver`, `admission`, `activity` and `rotate`. `attach` binds or launches a managed seat with its role package.
- The structured result stays a role-service CLI command (`submit-review`) and is not a port method.
- `ReviewerSeatPort` (`reviewer_seat_port.py:34-57`) remains as the Codex adapter's internal owner surface. Wrapping `CodexQueueDelivery` behind `AgentSeatPort` is deferred because it changes no behavior and carries high risk.

**3. `claude_seat_adapter.py` (new).** `ClaudeCodeSeatAdapter(database, events, now)` implements the port over the existing lead machinery. The Builder lead, a Claude reviewer and a Claude coordinator all use this same adapter.
- `deliver` persists first. It inserts a `seat_packets` row and a pending `channel_events` row using the same `INSERT OR IGNORE` and `UNIQUE(kind, packet_id, session_id)` dedup that `ChannelHub.publish` uses (`channel_hub.py:1214-1228`, migration `0033`). The daemon's `publish_pending` pushes the event. If the channel stalls, the Stop-hook `intake-poll` offer is the fallback.
- `activity` is derived from durable facts only (see (c) O4).
- `rotate` retires the old worker binding, mints the successor with a generation bump, and re-runs `bind_seat`.

**4. `reviewer_channel_store.py` (new): the least-risk split.** I evaluated four options. The ranking from least risk is: subclass; extracted base class; fresh `ChannelStore` implementation; borrowed unbound methods.
- A fresh `ChannelStore` implementation (`codex_queue.py:512-613`) would duplicate about 2,000 lines of CAS SQL that reviewers have corrected many times. That is the highest drift risk.
- Moving methods into an extracted base class is a 3,000-line churn in an 8,000-line file.
- Borrowing unbound methods is brittle.
- Recommended for slice 3: `class SeatReviewerChannels(CodexMerger)` in the new file. It overrides only `__init__`, `_configured_identity` and the channel-lifecycle methods.
  - `__init__` has no rpc and no prompt file, and validates the binding through `runtime_adapters`.
  - The overridden lifecycle methods are `ensure_thread`, `ensure_thread_owner_aware`, `thread_status`, `resolve_uncertain_channel`, `begin_replacement` and `complete_replacement`. They become seat-based, and `model_proven` is overridden the same way (see O4).
  - Every other RPC method is overridden to raise `SeatRuntimeUnsupported`.
- A guard test asserts that no inherited method reachable from `ChannelStore` or `MergerTurnService` references `_rpc`. The `MergerTurnService` surface it must cover is: `read_channel`, `admitted_stack_binding`, `complete_admitted_wake[_in]`, `next_releasable_candidate`, `releasable_exact_candidate` and `release_delivered_wake`.
- The `codex_merger.py` diff is limited to a `channel_receipt` entry in `_ADMISSION_KIND_IDENTITY` and new optional proof fields. Extracting a true base class is a follow-up after slice 6.

**5. `claude_merger_delivery.py` (new).**
- `ClaudeMergerDelivery` implements `WakeDeliverer` (`merger_turns.py:329-338`). It offers `deliver_ci_repair` and `owner_endpoint_available`, matching `ContractAwareDelivery` (`codex_merger.py:8013-8046`).
- `SeatThreadReports` implements `ThreadReportSource` by returning the recorded verdict summary from durable state.
- The preflight is the mapping from manifest, provenance and coordinator-action checks plus `register_wake` state to a `QueueDeliveryResult` (`codex_queue.py:1084-1385`).
  - It is extracted verbatim into `reviewer_delivery_preflight.py::claim_for_delivery(...) -> QueueDeliveryResult | ClaimedWake`.
  - Both deliverers call it. This is a pure move, guarded by the existing `tests/test_codex_queue.py`.

**6. `merge_flow.py`.**
- Add a `MergerStack` Protocol with `merger`, `delivery`, `contract_delivery`, `reports`, `session_factory` and `rpc: CodexRpcClient | None`.
- Add `build_claude_merger_stack`.
- Replace the `factory_hook != ...` refusal (`merge_flow.py:1702-1707`) with a dispatch dict.
- Per-project selection:
  - Group projects by `settings.roles.resolve(project_key,"merger").runtime`.
  - Build one stack per runtime in use.
  - Expose `RoutedChannels`, `RoutedDelivery` and `RoutedReports`, which pick a stack by `project_key`. Every port method already takes `project_key`, so this routing is mechanical.
- `MergeFlow.rpc` becomes optional. The CLI sites that use `flow.rpc.*` (`cli.py:3425,3478,4159,6185…`) are guarded.
- **Daemon composition with an optional `rpc` (critique I5).** `MergerSession` owns the App-Server connection, so the daemon builds it only when `flow.rpc` exists and only over the projects that connection serves.
  - Every project whose merger factory is not an owner-driven one (`cli._seat_driven_merger_projects`; all projects when `flow.rpc is None`) is driven by `merger_session.SeatReviewDriver` from the same maintenance tick.
  - Both share `merger_session.OwnerFreeReviewWork`: the pause read, the pinned release with its `merger.admission_catchup` journal, the graph-blocked resume, and the stalled-wake surfacing. These are the former `MergerSession` methods, moved unchanged.
  - The driver never reads `flow.rpc`. A mixed topology with an unreachable App Server still dispatches, admits and settles its seat projects.

**7. Correction source label.**
- `reviews.py:3592,3725,3742,4114,4276` replace the literal with `self._correction_source(project_key)`. This returns `codex_review` for Codex and `claude_review` for Claude. Codex rows stay byte-identical.
- No CHECK constraint covers `source`.
- The label records which runtime reviewed; it is not part of a candidate's identity. A replay therefore looks the existing correction up under every reviewer label (`reviews.REVIEW_CORRECTION_SOURCES`), current label first, so a `corrections_required` record replayed after a flip finds its row and delivers no duplicate (critique M6).
- The `lead_outbox.py:197,294` defaults are unchanged.

**8. CLI additions.**
- `packet-fetch --session --packet`.
- `review-context --session [--json]`. It is read-only and returns thread, generation, event, issue, sha, branch, manifest path and digest, and contract version.
- `reviewer-seat bind|rotate --project --session --expected-generation`.

## (b) Schema

**Migration 0128, `seat_packets`.**
- New table `seat_packets` with columns `packet_id` (32 hex; PK), `packet_type`, `project_key`, `role`, `seat_id`, `seat_generation`, `session_id`, `subject_ref`, `dispatch_key UNIQUE`, `body`, `body_sha256`, `state CHECK IN ('published','received','superseded')`, `created_at`, `received_at`, `received_digest` and `receipt_id`.
- Rebuild `channel_events` and `lead_intake_deliveries` to admit `HARNESS_PACKET_READY`, following the 0040 precedent.

**No change is needed on three existing tables.**
- `wake_deliveries.admission_kind` is unconstrained TEXT (`0091:35`).
- `reviewer_channels` needs no change.
- `work_claims.role` already allows `'review'` (`0062:34`).

**Migration 0129 (slice 4).**
- Rebuild `project_cells`, `profile_leases`, `cmux_surface_bindings` and `cmux_activation_intents` to allow `lane_role IN ('development','harness','review')`. Today's constraints are in `0054:16-18`, `0055:24-26` and `0056:16-18,40-42`.
- Each rebuild runs inside `BEGIN IMMEDIATE…COMMIT` with its indexes re-created, following the 0088 pattern.

**Migration numbering.**
- Numbers 0125, 0126 and 0127 are held by INFRA-385, 386 and 388.
- Whichever branch merges last updates the version lists in `tests/test_db.py` (`:20,440`).

## (c) Operation contracts

**O1. Dispatch a review packet.**
- **Entry point:** `ClaudeMergerDelivery.deliver`, called by `CandidateEmitter`, `MergerTurnService.release_next_candidate` and `CiSettlementTick` (`merge_flow.py:2108,2166,2196`).
- **State change:** the shared preflight claims the wake through `register_wake`. After the claim, the steps are as follows.
  - `rendered = contract header (version) + event.render(generation)`.
  - The header is one line, `Harness Claude Merger contract <version>`. A packet that replaces one retired before it was fetched carries a second header line, `Redispatch N: this packet replaces one retired before it was fetched.`, where N counts the retired packets for that subject. The line exists to change the body digest, so the replacement gets a dispatch key and packet id of its own; a Reviewer reads it as "this is the same candidate again", never as a new one.
  - `digest = wake_input_digest(rendered)`.
  - `record_wake_dispatch` writes the dispatch receipt (`codex_merger.py:5157`).
  - One transaction then inserts `seat_packets` with `packet_id = dispatch_key[:32]`, inserts a pending `channel_events` row, and journals `wake_admission.requested`.
- **Identity checks:** the seat is the ACTIVE `worker_bindings` row of the ready channel's cell, resolved by `cell_id` alone, and it must be exactly the `(cell, worker generation, session)` journaled for the current channel generation (`reviewer_channel_store.seat_matches_channel`). The channel generation and the seat's worker generation are different numbers and are never compared: a bind seeds the channel generation from the worker generation, and every rotation bumps the channel generation by one regardless of the new seat's worker generation. The dispatch key binds project, event, thread, CHANNEL generation and digest (`:1447-1465`).
- **Replay and crash:**
  - A receipt with no packet re-inserts the packet idempotently.
  - A published packet is never re-sent. The claim is released with `retry_pending: seat_receipt_pending`.
  - A receipt under a moved binding or digest is cleared with `clear_wake_dispatch`, and the orphan packet moves to `superseded` in the same transaction.
- **Competing mutation:** with two connections, the `register_wake` claim CAS lets exactly one win. The loser sees `in_flight` or `pending_elsewhere`.
- **One packet out at a time:** a dispatched wake returns to `pending` until its receipt is admitted, which the per-row `_reviewer_is_held` cannot see. `codex_merger._seat_dispatch_holder` is the companion fence, read inside the `register_wake` claim transaction and by the release reads.
  - The holder is the one `pending` wake whose receipt is bound to the current channel `(thread_id, generation)` and whose `seat_packets` row under that exact `dispatch_key` is `published` or `received`.
  - Any other wake is `queued` (`candidate_queued`) with no claim. The holder is never fenced by its own receipt, and `next_releasable_candidate` returns it so its redelivery commits the admission.
  - A receipt bound to a stale thread or generation, or to a `superseded` packet, holds nothing. The ordinary release claims that wake and the clear-and-re-dispatch branch above runs once.
  - The `seat_packets` join scopes the fence to the seat route. A Codex receipt never holds, so Codex release behavior is unchanged.
- **Refusal:** all existing typed reasons are unchanged. Two are new, `seat_unbound` and `seat_generation_stale`, and both write nothing beyond releasing the claim.

**O2. Seat receipt.**
- **Entry point:** the `packet-fetch` CLI, with the MCP tool as a thin wrapper.
- **State change:** one `BEGIN IMMEDIATE` transaction does the following.
  - Move the packet from `published` to `received`.
  - Set `received_at` (aware UTC), `received_digest` (sha256 of the exact bytes emitted) and `receipt_id`.
  - Mark the `channel_events` row `acked`.
  - Mark any intake offer `delivered`.
  - Write a `seat_packet.received` event.
  - Print the body.
- **Identity checks:** the `--session` value must be the active `worker_bindings.session_id` for `(seat_id, seat_generation)`.
- **Replay:** a repeat fetch prints the same bytes and writes nothing.
- **Competing mutation:** the receipt row is written once, and the CAS loser re-reads it.
- **Refusal:** `session_mismatch`, `seat_generation_stale` or `packet_superseded`, all with zero writes.

**O3. Admission commit.**
- **Entry point:** `record_wake_delivery_success(admission=AdmissionProof(kind="channel_receipt", …))`.
  - It is reached from O1's reconcile branch on the daemon's seat tick (`SeatReviewDriver.tick`, O3a).
  - It is also reached inline from `submit-review`, after `MergerTurnService.check_submission_gates` and before `submit_review` persists anything, so a fast seat never hits the "no outstanding wake" refusal and a refused submission (self-review, provenance, stale thread or generation) writes nothing (critique M1).
- **The proof:**
  - `input_digest` is `seat_packets.received_digest`.
  - `admitted_at` is `received_at`.
  - The identity fields are `queue_item_id = packet_id` and `item_id = receipt_id`, added to `_ADMISSION_KIND_IDENTITY` (`:1377-1381`).
- **Strictness:** `admission_proof_defect` is unchanged (`:1402-1440`). It checks identity, requires an aware `admitted_at` at or after `dispatched_at`, and applies the row-bound SQL match on all receipt fields plus candidate and issue (`:4789-4818`).
- **Added checks:** inside the same transaction, the packet row must be `received` with a matching `dispatch_key`, and the receiving session must be the binding's session. A failure returns `False` with zero writes.

**O3a. The seat tick (critique I5).**
- **Entry point:** the daemon maintenance tick, `cli._run_daemon` -> `SeatReviewDriver.tick`, once per tick per seat-driven project, under the durable system gate.
- **State change:** none of its own beyond journal events: `merger.admission_catchup` per release, `merger.seat_tick_failed` once per (project, step, error type) per process, and one `system.inspection_only` while the system gate holds it. It calls `ReviewService.resume_settlements`, `MergerTurnService.handle_turn`, `MergerTurnService.release_next_candidate` (pinned to the exact head event) and `reconcile_dispatched_admission`, each of which keeps its own transaction and compare-and-set.
- **Identity:** the head event from `next_releasable_candidate`; the dispatch receipt's `(thread_id, generation)` against the ready channel's; the packet by `seat_packets.dispatch_key`.
- **Replay and crash:** every decision is re-read from durable rows each tick, so a restart needs no hand-off. A `published` packet or an unbound seat is a zero-write wait. A situation already acted on is retried at most once per `retry_interval` (in-memory pacing only; exact-once stays with the delivery claim and the dispatch key).
- **Refusal:** a paused project, an unreadable pause state, or a held system performs no release; a step that raises is contained per project and per step.

**O4. Bind or rotate the reviewer channel.**
- **Entry point:** `reviewer-seat bind|rotate`, which reaches `SeatReviewerChannels.ensure_thread` and `begin_replacement`/`complete_replacement`.
- **Identity:**
  - `thread_id` is the reviewing `cell_id`.
  - `generation` is channel-owned. It is set from the seat's `worker_bindings.generation` at bind time and bumped by one on every rotation, so after the first rotation it no longer equals any worker generation. `--expected-generation` on the command is the seat's WORKER generation; `submit-review --generation` is the CHANNEL generation.
  - The exact `(cell_id, channel_generation, worker_generation, session_id)` is journaled (`reviewer_seat.bound` / `reviewer_seat.rotated`), and that journaled seat is what every reader compares the active binding with.
- **One transaction.** `reviewer-seat bind|rotate` runs every identity, collision, self-review and account-separation check first, then commits together: the channel row, the merger package bound at the channel key, the requeue of every unreviewed wake the retired binding held (`delivered`, `claimed`, or `pending` under a dispatch receipt, whether that binding was a Claude seat or a Codex thread), `ProjectTeamService.replace_reviewer_member`, and the resolution of the project's pending `seat_unbound`/`seat_generation_stale` Merger coordinator actions. A refusal at any point leaves all of it unwritten.
- **Model and provider proof:**
  - `model` and `provider` come from the binding.
  - `model_verified_at` is stamped only when a `seat_package_bindings(seat_id, generation)` row exists AT THE CHANNEL KEY -- `seat_id` is the channel's `thread_id` and `generation` is the CHANNEL generation, the one key the channel store, `project_teams`, `duo_check`, `roles status` and the daemon's seat adoption all agree on -- with role `merger` and a runtime matching the binding (`seat_packages.py:843`; the `duo_check.py:213-226` check already has this shape).
  - The profile's account identity (`profiles.py:573`) must also be readable, and it is journaled.
  - `model_proven` is overridden to require the package hash to match.
- **`project_teams`:** `_verify_sol_identity` (`:1181-1195`) and the constants in `_verify_sol_channel` (`:1149-1150`) read the policy for the project's bound runtime.
  - With no model pin, the supplied model and provider must equal the persisted, verified channel row.
  - Both must also equal the binding.
- **Activity:**
  - `active` means a `delivered`/`admitted` unsettled wake exists, or a `received` packet with no verdict exists.
  - `idle` means none of those, plus an active worker binding, an active channel registration, and no open watchdog `uncertain`/`limit` episode.
  - Anything else is `uncertain`, which blocks the release and journals `retry_pending: seat_liveness_uncertain`.
  - Panes are never scraped.
- **INFRA-380 recovery:** channel-scoped owner-snapshot recovery is unnecessary because there is no desktop history to rebuild. `recovery_claim_live` is still honored because it is checked inside `register_wake`. The watchdog's rotation is the recovery path.
- **Refusal:** `StaleChannelError` with zero writes (`:3063-3078`).

**O5. `review-context`.**
- A pure read. It refuses `session_not_reviewer` unless the session is the active binding of the channel's cell.

**O6. Self-review refusal.**
- The check exists at bind time and at `submit-review` time.
- It refuses when `reviewer_channels.thread_id` equals the `candidate_provenance.implementer_seat_id` cell.
- It also refuses when the reviewing session equals the implementer's session.
- The reason is `self_review_refused`, with zero writes. It is checked before persistence, beside the provenance gate (`merger_turns.py:4027-4050`).

**Invariants preserved.** One-at-a-time review, one-open-PR intake, provenance and correction binding are untouched. They live in `register_wake`, `_reviewer_is_held`, `CandidateAdmission` and the intake gates (`merge_flow.py:1762-1808`), and both stacks share them.

## (d) Implementation slices

The five slices are file-disjoint. S1 lands first and S2-S4 run in parallel after it. S5 runs last.

| Slice | Owns | Tests |
|---|---|---|
| **S1 registry and port** | `runtime_adapters.py`, `agent_seat_port.py`, the `role_runtime_adapters.py` façade, aliases in `role_bindings.py` and `role_topology.py`, `docs/operations/roles-topology.md` | `test_role_runtime_adapters.py` unmodified; new `test_runtime_adapters.py`, which covers façade equivalence for every pair and typed refusal |
| **S2 packets and adapter** | migration `0128`, `claude_seat_adapter.py`, the packet-kind additions in `channel_hub.py`, `lead_intake.py` and `response_watchdog.py`, `channels/hermes-control` | Migration upgrade and rollback; publish, replay and dedup; fetch receipt, including replay, stale session and two connections; watchdog sees an outstanding packet |
| **S3 reviewer role service** | `reviewer_channel_store.py`, `claude_merger_delivery.py`, `reviewer_delivery_preflight.py`, the move in `codex_queue.py`, the proof kind in `codex_merger.py`, `project_teams.py` | O1, O3 and O4 contract cases; no-`_rpc` guard; `test_codex_queue.py` and `test_codex_merger.py` stay green |
| **S4 composition and CLI** | `merge_flow.py`, `reviews.py`, `cli.py`, `prompts/claude-merger.md`, `docs/operations/role-runtime-switch.md` | Routed per-project stacks; source label; `review-context`; self-review refusal with zero writes |
| **S5 parametrized suites** | `tests/integration/test_fable_ready_acceptance.py:157`, `test_durable_inbox_recovery.py:349`, new `tests/integration/seat_stacks.py` | `ProductionShapedFlow(stack=codex\|claude)` covering the nine-candidate drain, lost response, restart, duplicate delivery, competing dispatch on two connections, zero-write refusals for stale thread or generation, and self-review refusal; `test_provider_neutral_verdict.py` rerun per stack |

**Slice 3 versus slice 4.**
- Slice 3 ships an interim unmanaged seat. The Claude reviewer is an operator-launched Claude Code session made a seat by `reviewer-seat register`, which writes one `worker_bindings` row under the deterministic cell id `reviewer-seat:<project_key>` and NO `project_cells` row. The managed lead lifecycle (capacity, dispatch, intake offers, rotation, the response watchdog) keys on `project_cells`, so it never sees the seat, and no CHECK needs widening. `reviewer-seat rotate` (or `bind` for a project with no channel yet) then moves the channel onto it; see `docs/operations/role-runtime-switch.md`.
- Slice 4 owns migration `0129`. It also owns `start-lane --lane review` (`cli.py:2796`), the lane-keyed profile lease (`profiles.py:693-808`) and managed launch with `bounded-merger-v1` through the appended system prompt (`role_topology.py:971`).

## (e) Flip safety notes for slice 6

- **Pending wakes.** A `pending` wake carries no binding. After the flip it claims against the new channel and delivers once.
- **A dispatched-but-unadmitted wake.** Its receipt mismatches the new `(thread, generation)`. `clear_wake_dispatch` clears it, the old packet is superseded, and exactly one new packet is sent. A late fetch of the old packet refuses `packet_superseded`.
- **A held review.** A `delivered` or `admitted` wake keeps `_reviewer_is_held` true, so nothing is released behind it. `reviewer-seat rotate` returns a `delivered` (or `claimed`, or dispatched) wake that has no submitted verdict, review or settlement to `pending` inside the rotation transaction (`wake.requeued_for_seat_rotation`), because after the rotation no reviewer could ever settle it under the old `(thread, generation)`; ordinary delivery then sends exactly one packet to the new seat. An `admitted` wake, and any wake whose verdict is already in, is settlement's business and is left alone; a stale `submitted` row is handled by the existing supersede CAS (`merger_turns.py:4052-4059`).

## Open risks

1. **Subclassing.** `SeatReviewerChannels` inherits about 40 Codex-only methods. The guard test and the raising overrides must be exhaustive, and the journal `actor="codex_merger"` strings (`:4826`) stay misleading until a real base class is extracted.
2. **Admission latency.** The receipt is committed by the next tick or inline at `submit-review`. The claim lease is 300 s (`:1791`). A seat that never fetches leaves `pending` plus the latch reason, so the head wake is retried in order, which is the intended behavior. The watchdog's nudge-then-rotate thresholds for this case still need tuning.
3. **Digest independence.** `received_digest` is computed from the stored body, so it proves the exact bytes Hermes served. It does not prove what the model actually read. This is the same strength as the correction `payload_sha256` precedent.
4. **Process boundary.** CLI-side delivery cannot reach the in-daemon hub. The design relies on `publish_pending` and nudge latency, and the Stop-hook fallback covers a dead sidecar.
5. **Merge conflicts.** `cli.py`, `tests/test_db.py`, `reviews.py` (with 386) and `response_watchdog.py` (with 388) will conflict. Schedule S2 and S4 rebases after those branches land.
6. **Interim lane.** Placing the reviewer on the interim `harness` lane overloads lane semantics. `attribution_source.implementer_seat` counts harness claims as producing claims (`attribution_source.py:146-171`), so the reviewer cell must hold a `review` work claim, never a `harness` claim.
7. **Rollout gate.** Once `orchestrator` is enabled on claude-code, `launch_packages` will materialize it. The pane-command composition, which is hermes-only today, belongs to slice 5 and must refuse the runtime until that slice ships.

### Critical Files for Implementation
- /Users/josystem/hermes-orchestrator-issue-INFRA-393/src/hermes_orchestrator/codex_merger.py
- /Users/josystem/hermes-orchestrator-issue-INFRA-393/src/hermes_orchestrator/codex_queue.py
- /Users/josystem/hermes-orchestrator-issue-INFRA-393/src/hermes_orchestrator/merge_flow.py
- /Users/josystem/hermes-orchestrator-issue-INFRA-393/src/hermes_orchestrator/channel_hub.py
- /Users/josystem/hermes-orchestrator-issue-INFRA-393/src/hermes_orchestrator/role_runtime_adapters.py