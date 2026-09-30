# INFRA-495 candidate notes

Goal: `start-lane --project P --lane review` seats a fresh managed Reviewer
on both live projects, and that Reviewer is woken for a dispatched packet
through its normal channel path, with nobody typing into its pane. No new
watcher.

## Root cause (one cause, two symptoms)

`CmuxLeadSeater._seat_command_parts` resolves a seat's role package by
`(cell_id, active WORKER generation)`. A Reviewer's merger package is never
bound under that key. `SeatReviewerChannels._prove_package_in` binds it
under the reviewer CHANNEL's `(thread_id, generation)` (see
`_package_binding_matches`). After rotations and hand re-registrations the
two counters drift apart. The review lane then launched whatever that
unrelated key happened to name.

Read-only query of the live `state.db` on 2026-09-23:

| project | active worker gen | channel gen | package at (seat, worker gen) | result |
|---|---|---|---|---|
| agent-orchestration | 3 | 4 | `ef82…` (merger, claude-code) | `LaunchPackageError: role 'merger' bound to runtime 'claude-code', which this launch boundary cannot drive` |
| pr2-reboot | 2 | 7 | none (`seat_unbound`) | fell back to `prompt_files["review"]` = `prompts/claude-merger.md`, and `classic_resume_command` refused it: `CmuxBindingConflict: only a resolved Claude lead prompt or a materialized role-package instructions file may extend a classic seat` (`_INSTRUCTIONS_PATH_PATTERN` admits only `claude-(lead\|harness).md` or `packages/<hash>/instructions.md`) |

A second fault made the AO symptom possible: `runtime_adapters._REGISTRY`
left `merger` out of `claude-code`'s `materializable_roles`. INFRA-393 kept
it out because the Claude Reviewer was an "interim unmanaged" seat. INFRA-396
made the seat managed but did not change the registry.

The existing INFRA-396 tests missed both faults because every review-lane
test launched through a `FakeSeater`. None of them composed the real
`CmuxLeadSeater`.

A hand-launched Reviewer (`claude --session-id … --append-system-prompt-file
prompts/claude-merger.md` + `reviewer-seat register`) gets no wake because
it has no harness-control channel (`--mcp-config … --dangerously-load-
development-channels server:harness-control`) and no cmux binding. The hub
therefore has no registration to push `HARNESS_PACKET_READY` to, and
`SeatPacketWakes` has no pane to fall back on. The managed launch provides
both. It just never got as far as launching.

## The change

- `runtime_adapters.py`: `merger` joins `claude-code`'s
  `materializable_roles`. Its prompt delivery is `appended_system_prompt`,
  the same as the implementer's.
- `launch_packages.LaunchPackageMaterializer.materialize(snapshot)`:
  materializes a snapshot's content-addressed `instructions.md`. It writes
  no store row and binds nothing. Every integrity, adapter and model check
  that `for_hash` runs still runs.
- `CmuxLeadSeater.ensure(..., launch_package=None)`: an already-materialized
  package that the caller resolved for this launch. It is routed through
  the existing `frozen_package` seam of `_seat_command_parts`, so the
  command is rendered exactly as for any bound package, through the same
  grammar. The seam is refused without a classic command. A review-lane
  launch WITHOUT it is refused (`CmuxBindingConflict`): the review lane
  never resolves by worker generation and never falls back to
  `claude-merger.md`.
- Provider-session receipt (critique 3): a launch made with
  `launch_package` has no worker generation of its own yet
  (`worker_generations(cell_id)` still names the predecessor's), so its
  receipt is filed under the INFRA-302 staged aggregate
  (`staged_takeover_seat_id(cell, session)`). The registration
  transaction then carries it onto the registered generation with
  `ProviderSessionReceipts.reattribute_staged_in`, exactly as a staged
  takeover's transfer does.
- `ReviewSeatRecovery(launch_package=, package_store=, provider_sessions=)`:
  `_relaunch` resolves a `ReviewLaunch(snapshot, package)` before the
  lease and passes the package to `ensure`. It is composed once in
  `cli._review_seat_lane_recovery`, the builder that both entry points
  (`start-lane --lane review` and the daemon tick) share. It uses
  `SeatPackageBinder.preview_snapshot(project, "merger")` followed by
  `materialize`.
- Binding the launched hash (critique 1): the install transaction stores
  the launched snapshot (`RolePackageStore.store_in`). It then binds the new
  channel generation by that frozen hash:
  `SeatReviewerChannels.rotate_seat_in`/`bind_seat_in(package_hash=)` →
  `_prove_package_in` → `SeatPackageBinder.bind_seat_in(content_hash=)`,
  the INFRA-302 frozen-package bind. It never re-resolves configuration
  after the launch. The launched hash is recorded twice, so it can be
  checked: in the durable `managed_launches.command` (its
  `packages/<hash>/instructions.md` path) and in the
  `review_seat.relaunched` payload (`package_hash`).
- Crash-adopt (critiques 1 and 4): an orphan (launched, never registered,
  still running) is checked against its launched hash, which is read back
  from `managed_launches.command`.
  - If a fresh resolution gives the same hash, the orphan is adopted and
    bound under that hash.
  - If the fresh resolution gives a different hash, or the launched hash is
    unrecorded, the orphan is not adopted. A fresh Reviewer is launched on
    the new package, and `ensure` closes the orphan's workspace.
  - If resolution fails while the orphan's launched snapshot is already
    stored, the orphan is adopted on exactly that snapshot, so a broken
    configuration does not strand a live pane. If the snapshot is not
    stored, the result is `launch_package_refused`.
- Restart recovery (critique 2): `reviewer_channel_store.review_package_
  generation(cell, session)` finds the reviewer channel generation whose
  journaled seat is that session. `CmuxSurfaceReconciler(review_package_
  generations=...)`, wired in `open_runtime`, resumes a review-lane binding
  ONLY on the package bound at that generation. Nothing composed, no
  channel naming the session, or nothing bound there: in each case the
  launch fails closed (`CmuxBindingConflict`, so the seat is recorded
  `lost` and the review lane relaunches it). `preflight_resume_command`
  refuses the review lane outright. It previews the implementer package
  for Builder rotations, and a Reviewer is never rotated there.
- New status `launch_package_refused`, documented in
  `docs/operations/role-runtime-switch.md`.

The command grammar is unchanged.

## Lifecycle statement (docs/review-contract.md)

- **Entry points.** `cli.main start-lane --project P --lane review`
  (`_start_review_lane` → `ReviewSeatRecovery.recover(adopt=True)`) and the
  daemon maintenance tick (`ReviewSeatRecovery.tick`), which is the same
  method.
- **State change.** Before the launch this candidate adds no durable write.
  Its first effect is a file: the content-addressed
  `<state_dir>/packages/<hash>/instructions.md`. It is write-once and
  tamper-checked, and is written before the lease. The launch then records
  what INFRA-396 already recorded: a `profile_leases` row for the `review`
  lane, the cmux workspace, binding and `managed_launches` row, and one
  transaction containing: the launched `role_package_snapshots` row
  (idempotent, content-addressed), `worker_bindings`, the channel rotation,
  the merger `seat_package_bindings` row at the new channel generation
  (bound by the launched hash), the reattributed provider-session receipt
  (when one was filed), the pair member, and `review_seat.relaunched`
  carrying `package_hash`. The pane command now carries
  `--model <merger model> --append-system-prompt-file <state_dir>/packages/<hash>/instructions.md`
  and the harness-control channel.
- **Identity.** The launched package is identified by its snapshot content
  hash. The registration binds that exact hash through the frozen-package
  bind, so the channel binds what the pane runs even if the configuration
  changes in between. `test_the_channel_binds_the_launched_package_when_
  config_changes_mid_launch` edits the prompt while the pane is being
  created. A resumed Reviewer is resolved by its channel generation, which
  is keyed by session, never by worker generation. The adapter and model
  are validated by the materializer before any command exists.
- **Replay / crash mid-launch.**
  - A second run against a live, bound seat is a zero-write `seat_alive`.
  - A crash after the workspace launched but before the registration
    transaction leaves a managed, unregistered session. The next run finds
    it as the `pending` orphan and compares its launched hash (from
    `managed_launches.command`) with a fresh resolution.
    - The same hash: the session is reused. `ensure` reuses the pane, with
      no second workspace, and the orphan is bound under that hash.
    - A different hash: a fresh Reviewer is launched on the new package,
      and the orphan's workspace is closed.
    - Resolution failed but the launched snapshot is stored: the orphan is
      adopted on that snapshot.
  - A reboot resumes the seat on its channel-keyed package, or fails closed
    to `lost`, which the lane then relaunches.
  - Tests covering these on both projects:
    - `test_a_crash_between_launch_and_registration_converges_on_one_reviewer`
    - `test_an_orphan_on_a_superseded_package_is_retired_and_relaunched`
    - `test_an_orphan_is_adopted_on_its_stored_package_when_config_breaks`
    - `test_a_rebooted_reviewer_resumes_on_its_channel_package_not_a_stale_one`
- **Refusal.** When the merger package cannot be materialized, the result
  is `launch_package_refused` with exit 1. The detail starts with the typed
  `LaunchPackageError.reason`: `merger_package_unresolved`, `model_invalid`,
  `unsupported_runtime_adapter:<rt>`, `materialized_package_tampered`, and
  so on. This happens before the lease, the launch and every row, so it
  makes zero writes (the test compares every table). It is not a durable
  fail-closed state. The daemon retries it every tick, and it clears once
  the configuration is fixed. Launch failures after this point are
  unchanged (`relaunch_failed`).

## Tests

`tests/test_review_lane_managed_launch.py` runs 20 cases, each against both
an AO-shaped and a pr2-shaped project. The shapes are built with the real
`reviewer-seat register`/`bind` commands the operator ran by hand. Each
case goes through `cli.main start-lane` with the real
`_open_rotation_collaborators`, `CmuxLeadSeater`, `ChannelLauncher`, role
package store and binder. Only these are faked: the cmux CLI (`FakePort`),
the `claude auth status` probe, the `ps` liveness probe and the Node binary
lookup.

- The seeded shapes reproduce the live keys.
- Launch: the exact pane command, launched equal to bound,
  `managed_launches`, `HARNESS_LANE_ROLE=review`, and
  `model_verified_at` set.
- Wake: a sidecar registers with the identity and capability from the
  launch's own channel config. The real `ClaudeCodeSeatAdapter.deliver`
  dispatches a review packet, and the real `ChannelHub.publish_pending`
  pushes `HARNESS_PACKET_READY <packet_id>` to that session. Nothing is
  typed into the pane.
- Refusal: zero writes, typed reason.
- Crash mid-launch, then replay.
- Critique fixes:
  - The mid-launch configuration change still binds the launched hash.
  - An orphan on a superseded package is retired and a Reviewer relaunched.
  - An orphan is adopted on its stored package when the configuration breaks.
  - The launch receipt is reattributed to the registered generation, and
    none lands on the predecessor's generation.
  - A reboot through the real `CmuxSurfaceReconciler.reconcile` resumes on
    the channel package. For pr2, it avoids the stale package that the new
    worker generation keys.

`tests/test_cmux_surfaces.py`: the review-lane reconciler resumes on the
channel generation's package and not the worker generation's. It fails
closed (`lost`, nothing launched) when no channel lookup is composed.

Against the first candidate's sources (`da8080b7`), all 10 new critique
cases fail. Run against the `origin/main` sources, 8 of the first 10 cases
fail. The launch, wake,
refusal and crash cases fail on both shapes, and the failures are exactly
the two live refusal texts (`relaunch_failed` carrying `LaunchPackageError`
for AO and `CmuxBindingConflict` for pr2). The two shape tests pass on both
trees.

## Caveats and operator steps

- **After merge and activation:**
  1. Stop each project's hand-launched Reviewer.
  2. Run `hermes-orchestrator start-lane --project agent-orchestration --lane review --json`.
  3. Run `hermes-orchestrator start-lane --project pr2-reboot --lane review --json`.

  Each should report `relaunched`. The rotation returns unreviewed wakes to
  `pending`, and the seat driver redelivers them on the next tick.
- The launched Reviewer now runs with `--model <merger model>` (live:
  `opus`). The hand launch passed no `--model`.
- A review-lane seat that no channel names after a reboot (for example a
  hand-registered seat the channel was never rotated onto) is recorded
  `lost` rather than resumed, and the lane relaunches it fresh.
- An orphan whose launched snapshot is neither stored nor re-resolvable
  (the configuration broke before any bind stored it) is reported
  `launch_package_refused` and left running unregistered until the
  configuration is fixed. It is never bound to a package it does not run.
- Behaviour change: `preflight_resume_command` now refuses
  `lane_role="review"`. No caller passes it today.
- Unchanged pre-existing failures: `tests/test_failed_launch_reseat_cli.py`
  has 5 failures on `origin/main` as well (`acknowledge_target_in()
  missing slot_limit`).
