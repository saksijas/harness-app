# INFRA-491 candidate notes

Clean fleet restart: `start-lane` could not re-adopt a rotated Builder
cell, and `--model` in the anchor argv broke the channel's seat proof.

## Changed operations

### 1. Failed Builder cell re-adoption (`start-lane --lane development`)

- **Entry point.** `hermes-orchestrator start-lane --project P --lane
  development [--issue I]` → `cli._start_lane` →
  `_adopt_relaunched_failed_lane` → `CmuxSurfaceBindings.
  recoverable_failed_leads` / `adopt_failed_lead`. Unchanged wiring,
  except that `_start_lane` now passes `worker_alive=
  managed_claude_worker_alive` explicitly (resolved at call time rather
  than the default bound at definition).
- **Root cause.** Both the candidate query and the in-transaction recheck
  required `worker_bindings.generation == cmux_surface_bindings.generation`.
  These are separate counters. A surface rotation or a lost seat advances
  the surface counter alone. On the live restart AO had worker gen 3 and
  surface gen 7, so it could never be adopted. pr2 had 3 and 3 by
  coincidence, so it was adopted.
- **Identity now.** The failed cell, the closed classic binding and the
  cell's one active worker binding must name the same session, profile
  and surface. The `worker_bindings_active` unique index guarantees
  there is only one active worker binding per cell. The binding must
  also be the cell's newest lead surface generation, which is the
  generation the channel registers at (`channel_registrations.generation`
  follows the surface counter; live AO: surface 9, channel 9, worker 4).
  The close must be the dead-worker sweep's own
  (`dead_worker_surface_missing`). The newest-generation rule is
  checked again inside the adoption transaction.
- **State change.** Unchanged: in one transaction the cell goes
  `failed → active`, the binding goes `closed → active` (new workspace,
  same generation), the profile lease is restored if it is missing, and
  `cmux_binding.readopted` is appended. Worker bindings and work claims
  are not touched. `start-lane` then reports `already_running` for the
  adopted cell, both with and without `--issue`, so it never reaches the
  `failed_launch_recovery_pending` dispatch refusal.
- **Replay.** A second `start-lane` finds the cell active. It reports
  `already_running` and writes nothing (snapshot-equal).
- **Crash mid-adopt.** Adoption is one transaction. A failure at the
  event append rolls back every write. The next `start-lane` works
  everything out again and adopts exactly once.
- **Refusal (zero writes).** If the worker is not alive, the surface is
  not live, there is more than one candidate, or the binding has been
  superseded by a newer surface generation, nothing is adopted and
  nothing is written. `start-lane` then reports the lane empty as
  before.
- **Competing mutation.** Unchanged CAS: `state = 'failed'` /
  `state = 'closed'` rowcount checks inside the transaction.
- **Cases skipped.** None beyond the above. A follow-on lifecycle
  transition (rotation) works from the ordinary active cell.

### 2. Channel seat proof across `--model` (`_argv_matches_template`)

- **Entry point.** `channel_trust._argv_matches_template` is the one
  definition of seat command identity. The hub's `seat_process_proof`,
  anchor verification (`argv_template_match`, `channel_trust` gate
  checks), `channel_restore`, `channel_reconnect` and
  `seat_workspaces._launch_command_matches_anchor` all reach it, so one
  change covers every proof.
- **Change.** A sixth bounded slot: the token right after `--model` may
  differ when the live argv also has `--model` at that same position and
  both values match `launch_packages.MODEL_PATTERN`. That is the same
  "safe bare CLI argument" grammar the launch boundary validates a bound
  model against, imported rather than copied. Adding, removing or moving
  `--model` still refuses, as does an unsafe value or a changed value
  after any other flag.
- **State change.** None. This is a pure predicate. Anchors are not
  rewritten, and an exact-match rebind keeps the predecessor template.
- **Review lane (INFRA-495).** The managed Reviewer argv
  (`--model opus --append-system-prompt-file …`) matches its own anchor
  exactly as before and now also across a model change. No review-lane
  code was edited.

### 3. Per-process seat proof across `--model` (`seat_capacity.prove_seat_root`)

- **Entry points.** `ChannelHub._associate_seat_pid_for_registration`
  (the step that links `seat_pid` when a seat registers) and
  `freeze_seat_authority` → `CmuxSeatCapacitySweep.tick` (usage-limit
  capacity observation).
- **Change.** `prove_seat_root` no longer requires the live root's
  `--model` to equal the durable launch command's `--model`. Before
  this, a seat relaunched with a different model passed
  `seat_process_proof` but got `None` here forever, silently. Its
  `seat_pid` was never linked and its capacity was never recorded. The
  proof is now session identity plus the managed-launch axes (trusted
  executable, cwd, profile dir, no route overrides), the same rule as
  `_argv_matches_template`. `SeatAuthority.model` still reports the
  running model as observed. The now-unused `_model_from_command` helper
  was removed.
- **State change.** None of its own. It only widens which proven roots
  the existing association and observation writes accept.

## Tests

- `tests/test_infra_491_fleet_restart_readopt.py` (5): real `start-lane`
  on a migrated database, with a fake cmux port, a fake `ps` probe and a
  stubbed launch composition that is never reached. The real
  `CmuxDeadLeadSweep` produces the failed state for both an AO-shaped
  cell (worker gen 3, surface gen 7, 15 claims) and a pr2-shaped cell
  (3/3, 21 claims). Covers success with and without `--issue` plus
  replay, a dead worker refused with zero writes, a superseded
  generation refused with zero writes, and a crash mid-adopt followed by
  a replay that adopts. The success cases (and the replay after a crash)
  fail on the old predicate.
- `tests/test_seat_pid_association.py` (+1): a seat relaunched with
  `--model opus` against a launch with no model still gets its
  `seat_pid` associated at registration, and the real capacity sweep
  records the cap. This test fails on the previous commit.
- `tests/test_channel_hub.py::TestSeatProcessProof` (+5): relaunch with
  a different `--model` passes; the INFRA-495 review argv passes; the
  slot stays bounded.

## Caveats / follow-ups

- `channel_hub._probe_builder` (around line 2649) and
  `duo_check.py:145` also join `s.generation = w.generation`, the same
  cross-counter comparison. They are outside this issue's boundary and
  are not changed here. A rotated Builder cell such as AO is invisible
  to those two readers.
- The issue's comment about `rotate-lead` refusing when the Builder's
  newest claim has been handed to review (`_correct_or_renew_permit` /
  `_rotation_lease`) is a separate blocker and is not addressed here.
