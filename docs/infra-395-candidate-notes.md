# INFRA-395 candidate notes (read this first)

Goal: the Coordinator (the `orchestrator` role) becomes launchable as a
daemon-managed Claude Code session through the runtime-keyed adapter
registry INFRA-393 introduced, so the hermes coordinator can be
deprecated. The live topology is unchanged by this candidate: the
Coordinator stays on `hermes` until an operator runs the flip.

Operator runbook: `docs/operations/role-runtime-switch.md`, section
"Coordinator role runtime switch". The Reviewer sections of that file
(INFRA-393) are untouched; the Coordinator material is a separate,
clearly headed top-level part.

## What the candidate changes

* `runtime_adapters.py`: `orchestrator` is enabled AND materializable on
  the `claude-code` adapter, alongside `hermes`. No new capability: the
  role only ever required `structured-control`.
* `role_topology.py`: an `orchestrator`-kind `RoleTemplate` may declare
  `profile` (an exact `config/profiles.yaml` alias) and `unattended`
  (opts into `--dangerously-skip-permissions`); the orchestrator
  `RoleAssignment` may declare `managed: false` and, with it, `session`.
* `orchestrator_workspace.py`: `compose_pane_command` dispatches per
  runtime — `hermes_pane_command` for `hermes`,
  `claude_coordinator_pane_command` for `claude-code`
  (`claude --name <s> --model <m> --append-system-prompt-file <path>
  [--dangerously-skip-permissions] <kickoff>`). The ~20k-character role
  prompt travels by path, never inline. The composer runs the cmux
  port's own `validate_respawn_command` and raises a typed
  `WorkspaceRefused(pane_command_refused)`. Role proof
  (`contains_pair`) tokenizes the `ps` line with `str.split`, requires
  `claude` as the basename at the executable position (`argv[0]`, or
  `argv[1]` under a listed interpreter such as `node`), and finds the
  adjacent pair `--name <session>` anywhere after it. `adopt_binding`
  and both `ensure` rebuild paths share one `_rebuild`, which prepares
  the successor before closing the incumbent.
* `seat_packages.py`: `("orchestrator", "claude-code")` is registered in
  main's `_RUNTIME_PROMPT_FILES` (the table INFRA-393 S4 added for the
  Merger) as `claude-coordinator.md`; `orchestrator_launch_pins` freezes
  `profile`/`unattended` into a claude-code Coordinator generation's
  hashed binding material.
* `runtime.py`: `orchestrator_role_managed`, `preview_orchestrator_package`
  (write-free), no orchestrator collaborator composed at all under
  `managed: false`, and launch pins frozen per generation.
* `role_reconcile.py`: `binding_drift:` reasons naming exactly which of
  `role_package`/`runtime`/`model`/`provider`/`profile`/`unattended`
  differs; an `unmanaged` status.
* `wake_routes.py`, `remote/orchestrator_instructions.py`,
  `remote/serve.py`: the unmanaged Coordinator's instruction inbox
  resolves from the assignment's `session`, and its wakes are delivered
  by poll.
* `cli.py`: `orchestrator-workspace adopt-binding`, the
  `workspace_fence_held` refusal, and the unmanaged refusals.
* `prompts/claude-coordinator.md`: the role prompt, the durable default
  for `orchestrator` on `claude-code`.

## The one behavior change on the live hermes path

The composed command bytes, the launch expectation, and the pane
environment of a hermes Coordinator are byte-for-byte unchanged, and so
is its role package's content hash. `compose_pane_command("hermes", ...)`
equals `hermes_pane_command(...)`; a hermes respawn is the launch command
byte for byte; a hermes snapshot's `binding` material gains no field.
Proven by `tests/test_orchestrator_workspace.py::test_compose_pane_command_hermes_is_byte_identical_with_a_package`,
`::test_hermes_command_with_no_package_is_byte_identical_to_the_default`,
`::test_a_hermes_respawn_is_the_launch_command_byte_for_byte`, and
`tests/test_seat_packages.py::test_a_hermes_orchestrator_snapshot_is_byte_for_byte_unchanged`.

**The exception, and it applies to hermes too:** every rebuild now binds
the successor generation's package write-ahead — resolves it, materializes
it, composes and validates its command — **before** `close_workspace`.
Before this candidate, `_create` resolved and bound the successor package
*after* the incumbent workspace had already been closed.

Consequence, for hermes as much as for claude-code: a rebuild that fails
at package resolution, materialization or command validation now leaves
the incumbent Coordinator running instead of leaving zero Coordinators;
and a crash between the bind and the create leaves a durably prebound,
never-launched successor generation. That prebound row is expected
write-ahead state, not a fault — `adopt-binding` reuses it when it
matches the topology and steps over it when it does not
(`skipped_generations`), and the next automatic rebuild launches it.
This was the correction for critique C1.

## Review-contract statements, per operation

Every refusal below is zero-write unless stated. "Clears" names the
supported command or event that ends the refusal.

### Compose and launch (`compose_pane_command` -> `_prepare_launch` -> `_create`)

* **Entry point**: the daemon's `OrchestratorWorkspaceOwner` tick and
  `start()`; `orchestrator-workspace ensure|smoke` under the lifecycle
  fence.
* **State change**: the successor generation's role package is bound and
  materialized, then the cmux workspace is created, then the binding row
  is written (`bind_orchestrator`, or `replace` N -> N+1) in one
  transaction. Runtime/env/expectation on the live instance are committed
  only after the workspace exists and its binding is durable (M3).
* **Identity checks**: the pane is proven by `contains_pair` — `claude`
  as the basename at the executable position, and the adjacent pair
  `--name <session>` anywhere after it, in any process of the pane's own
  correlated process tree. Prompt or kickoff text CAN prove the role;
  tree-scoping is what makes that safe, and no pane this repo composes
  carries its prompt inline (it travels by file path, and the kickoff is
  a fixed constant with no `--name`). A Coordinator pane must therefore
  never be launched with prompt or kickoff text containing `--name <its
  own session>`. `CLAUDE_CONFIG_DIR` is validated against
  `_SAFE_PATH`, and travels as pane environment and as an
  `env CLAUDE_CONFIG_DIR=...` prefix on a respawn (M4). The materialized
  instructions path is checked against the same grammar.
* **Replay / crash**: the operation is generation-keyed. A rerun with the
  generation already bound reuses the durable snapshot (never recomputes
  from current config); a workspace created but never bound is closed as
  an orphan by `_close_orphans` on the next pass.
* **Competing mutation**: the workspace lifecycle fence, plus the binding
  ledger's compare-and-set on `replace`.
* **Refusal + what clears it**: `pane_command_refused`,
  `materialized_package_unsafe_path`, `coordinator_profile_unresolved`
  (M6: the profile registry's own errors are absorbed into this one typed
  refusal at both boundaries), `unsupported_runtime_adapter:<runtime>`,
  `orchestrator_package_conflict`, `orchestrator_package_unbound`. In the
  daemon these are recorded as `owner.last_error` and retried next tick —
  they never abort `start()` and never skip the rest of the maintenance
  pass. Cleared by fixing `config/roles.yaml` / `config/profiles.yaml` and
  running `adopt-binding` (see below), or by the next tick once the
  underlying cause is gone.

### Adopt a changed binding (`orchestrator-workspace adopt-binding`)

* **Entry point**: the CLI only, under the workspace lifecycle fence. The
  daemon never calls it, and never compares a bound package with the
  topology.
* **State change**: the target generation's package is bound write-ahead,
  the incumbent workspace closed (only if live), the successor created,
  and the binding replaced N -> target in one transaction, reason
  `orchestrator_binding_adopted`.
* **Identity checks**: `expected_generation` must equal the active
  generation; the caller's `adoption(generation)` hash read is evaluated
  here against the binding this call itself reads, so a replay or a
  second adopter compares the generation active *now*, never hashes
  captured earlier. Before the close, the active binding is re-read and
  must still be the same `binding_id`.
* **Replay / crash**: idempotent by convergence. After the write-ahead
  bind, a replay finds the target prebound to the desired hash and reuses
  it; after the close, the replay skips the close (not live) and creates;
  after the create but before the replace, the unbound marker workspace is
  closed as an orphan first, so exactly one Coordinator survives; after
  the replace, the replay is `unchanged` with zero writes.
* **Competing mutation**: excluded by the fence; should the active binding
  change underneath anyway, the ledger's compare-and-set refuses the
  replace and the call reports `binding_generation_stale`.
* **Follow-on transition**: a successor prebound to a package the topology
  no longer wants is stepped over — the target becomes the first
  generation above N that is unbound or prebound to exactly the desired
  package, reported as `skipped_generations` (capped by
  `orchestrator_prebound_generations_exhausted`).
* **Refusal + what clears it**:
  * `workspace_fence_held` — **stop the daemon**, run `adopt-binding`,
    start the daemon; the refusal payload names that recovery verbatim.
  * `orchestrator_unbound` — run `orchestrator-workspace ensure` first.
  * `binding_generation_stale` — re-read `roles status --json` and pass
    the `observed.generation` it reports.
  * `orchestrator_unmanaged` — the assignment says `managed: false`;
    remove it and restart the daemon.
  * `orchestrator_pane_marked` — the command was run from INSIDE the
    marked Coordinator pane (`HERMES_ORCH_SEAT` is set), where only the
    outside lock-holding daemon may own the workspace lifecycle. Cleared
    by an operator running it from a shell outside the pane with the
    daemon stopped. A Coordinator that sees `binding_drift` reports it
    and raises an operator decision; it never runs this command and
    never stops the daemon.
  * `orchestrator_package_unbound` — the topology's desired package
    cannot be RESOLVED at all (typically a merged-but-not-activated
    runtime whose `prompts/claude-coordinator.md` the activated artifact
    does not carry; prompt assets resolve through
    `<state-dir>/runtimes/ACTIVE`). The refusal names the missing asset;
    cleared by `runtime-activate --apply`. Zero writes, exit 1 — never
    the silent `unchanged` this used to report.
  * `pane_command_refused` / `coordinator_profile_unresolved` /
    `materialized_package_unsafe_path` /
    `unsupported_runtime_adapter:<runtime>` — the zero-write preflight
    (`preview_orchestrator_package`, no store/binding/file write)
    rejected the target; fix the topology or `config/profiles.yaml` and
    rerun. Nothing was written and the incumbent is still running.

### `managed: false` transition (unmanaged Coordinator)

* **Entry point**: `managed: false` on the global orchestrator assignment
  in `config/roles.yaml`, applied at the **next daemon start** — the
  daemon reads `roles.yaml` once, at startup, and never reloads it.
* **State change**: none. No `OrchestratorWorkspaceOwner` is composed, so
  the daemon never creates, adopts or respawns a pane -- and it closes
  nothing, changes no binding and writes no event either, at startup or on
  any tick. That is the ticket's acceptance line taken literally: with
  `managed: false` the daemon performs zero workspace writes. Whatever
  binding was active stays active, so a Coordinator session living in that
  workspace survives the flip.
* **Identity checks**: the assignment's `session` must be one bounded
  token and, when `config/hermes.yaml` declares a wake-target
  `session_name`, must equal it.
* **Replay / crash**: nothing to replay. Every unmanaged pass -- this
  daemon's ticks and every later restart -- reads `roles.yaml` at startup,
  composes nothing, and writes nothing.
* **Removing the old workspace** is a deliberate, separate operator act
  with exactly one window: the role must still be `managed: true` (once
  unmanaged the command refuses `orchestrator_unmanaged`) AND the daemon
  must be stopped (every `orchestrator-workspace` action except `focus`
  takes the workspace lifecycle fence the running daemon holds for its
  whole lifetime, cli.py `acquire_workspace_fence`, and otherwise refuses
  `workspace lifecycle fence is held`). Order: stop the daemon ->
  `hermes-orchestrator orchestrator-workspace smoke` (no Coordinator
  session living in the workspace) -> flip `managed: false` -> start the
  daemon. `smoke` is the only CLI path that reaches the existing
  `OrchestratorWorkspaceOwner.teardown()` ->
  `OrchestratorWorkspaceLifecycle.close()` (it closes the workspace and
  marks its binding closed), and only on a green smoke: a failing
  `start()` raises `WorkspaceRefused` before any teardown.
* **Refusal + what clears it**: `orchestrator-workspace
  ensure|smoke|adopt-binding` return `{"refused": "orchestrator_unmanaged"}`
  with zero writes and `roles status` reports `unmanaged`. `focus` is
  deliberately NOT refused -- it returns before that gate and focuses the
  still-active binding's workspace, so the surviving Coordinator
  workspace stays reachable; it finds nothing only if that workspace was
  closed first. Cleared by removing `managed`/`session` and restarting the
  daemon: the binding left active is adopted (or rebuilt if its workspace
  is gone); if it was closed deliberately first, startup performs an
  ordinary first bind under the ledger's next generation, for whatever
  `runtime` the template names.

### Unmanaged instruction inbox and wakes

* **Entry point**: `hermes-command pending_instructions`,
  `fetch_instruction`, `instruction_disposition`; the Photon gateway mints
  operator instructions for the same identity.
* **State change**: unchanged from the managed path — the same durable
  instruction rows and dispositions. Only the *consumer resolution*
  changes: with no lifecycle and no active binding, the Orchestrator
  consumer is resolved from the assignment's `session`.
* **Identity checks**: the declared `session` must exist and must not
  disagree with the configured wake target.
* **Replay / crash**: the inbox is durable; a reread returns the same
  pending rows until a disposition is recorded.
* **Wakes**: no surface wake transport exists for an unmanaged role. The
  daemon says so once at startup (`orchestrator_unmanaged_poll_inbox`) and
  orchestrator wakes stay on the durable inbox, read with `pending_wakes`
  and acknowledged with `ack_wake`. Nothing pushes into the pane.
* **Refusal + what clears it**: with no `session`, or one the wake target
  disagrees with, all three intents refuse with "orchestrator session
  unavailable or ambiguous" and write nothing. Cleared by declaring a
  `session` that matches the wake target and restarting the daemon.

## Tested operator flip and rollback

The runbook's command sequence is driven through the real CLI entry point
over the real package store:

* Forward flip (hermes -> claude-code) with the shipped
  `prompts/claude-coordinator.md` and a port that runs the real
  `validate_respawn_command`:
  `tests/test_cli.py::test_adopt_binding_launches_the_shipped_claude_coordinator`.
* Replay / no-op: `::test_adopt_binding_is_a_no_op_when_unchanged`.
* Refusals, zero writes, incumbent untouched:
  `::test_adopt_binding_that_cannot_launch_refuses_with_zero_writes`,
  `::test_adopt_binding_refuses_stale_expected_generation_with_zero_writes`,
  `::test_adopt_binding_refuses_when_no_active_binding_with_zero_writes`,
  `::test_adopt_binding_refuses_while_the_daemon_holds_the_fence`.
* Crash convergence:
  `::test_adopt_binding_crash_between_close_and_create_converges_on_replay`,
  `::test_adopt_binding_crash_between_create_and_replace_converges_on_replay`.
* Prebound successor the topology no longer wants:
  `::test_adopt_binding_steps_over_an_abandoned_prebound_successor`.
* Launch-pin edit under a new generation:
  `::test_adopt_binding_applies_a_launch_pin_edit_under_a_new_generation`.
* **Rollback** to hermes with the topology already reverted, landing on
  generation 3 and never reusing 1:
  `::test_adopt_binding_rolls_back_to_hermes_at_generation_three`.
* Unmanaged path:
  `::test_daemon_under_managed_false_performs_zero_workspace_writes`,
  `::test_managed_false_leaves_the_active_binding_and_workspace_untouched`,
  `::test_orchestrator_workspace_unmanaged_refuses_ensure_smoke_adopt`,
  `::test_unmanaged_instruction_inbox_resolves_the_configured_session`,
  `::test_unmanaged_instruction_inbox_refuses_an_unproven_identity`,
  `::test_unmanaged_orchestrator_wakes_are_delivered_by_poll`.

## Known remaining runtime coupling

* The `profile` pin is static and unleased: it is resolved directly
  through `ProfileRegistry`, never through `profile_leases`/
  `project_cells` (whose `lane_role` CHECK does not admit
  `'orchestrator'`), so account separation from an implementer
  `profile_constraint` pool is an operator choice, not enforced. No code
  in this candidate reads credential material.
* No leased rotation on capacity/cooldown for the Coordinator seat.
* The kickoff is one reviewed constant, not configurable per deployment.
* The claude-code receipt is a launch marker under transport
  `claude_code_pane` (the launcher-assigned `--name` proven in argv plus
  the bound package's instructions digest), not a provider
  acknowledgement — deliberately relabelled, per critique M1.

## Activation

Merging this candidate changes nothing live. The Coordinator moves only
when an operator edits `config/roles.yaml` and runs the flip in
`docs/operations/role-runtime-switch.md`.

## Second critique (slice @ 5d72c96f) and what was done

* **C-A (critical), fixed in code.** The role proof's `contains_pair`
  mode walked only LEADING options and stopped at the first bare token.
  A real cmux-launched Claude pane carries `--settings <JSON containing
  spaces>`, injected by cmux's wrapper shim, ahead of `--name`; under
  `str.split` that JSON becomes many bare tokens, so `--name` was never
  reached, the pane was never `role_proven`, and `_adopt` respawned it
  on every maintenance tick. The walk is DELETED: the pair need only be
  adjacent anywhere after the executable position. The false positive
  the walk defended against cannot occur (the kickoff is a fixed
  constant carrying no `--name`, the ~20k prompt travels by file path
  and never enters argv, and the scan is already scoped to the pane's
  own process tree). Proven at `ensure()` with a cmux-shaped process
  table: `role_proven` and zero respawns across two consecutive ticks.
  The shim shape is now part of the `ps_shaped` test helper
  (`cmux_shim=True`).
* **M-A, fixed in code.** `contains_pair` and `exact` now resolve the
  executable position through ONE shared helper, and `node` joins the
  bounded interpreter set, so an npm-global `node .../claude` install
  proves exactly as the native binary does — while
  `node .../other-tool --name <session>` still does not.
* **I-A, fixed in the prompt.** `prompts/claude-coordinator.md` now
  tells the Coordinator to acknowledge each handled wake with
  `ack_wake`; a test asserts the byte appears in the shipped prompt.
  Without it the unmanaged deployment re-reads every wake forever.
* **I-B, documented, no code change.** A rebuild binds the successor
  package before closing the incumbent, so a transient cmux failure
  after the bind (not only a crash) leaves generation N active with N+1
  prebound. It is harmless and self-correcting — the next rebuild reuses
  N+1 — and if the topology changed meanwhile, `adopt-binding` with the
  daemon stopped steps over it (`skipped_generations`). Written into the
  runbook's prebound-successor section.
* **M-B, documented, no check added.** No account-separation rule
  applies to the Coordinator's `profile`, and none should: the rule that
  exists is about review independence, which the Coordinator has no part
  in, and operator policy permits shared subscriptions. The runbook
  Prerequisites now recommend a Coordinator-only alias for the
  operational reason instead — the Coordinator burns its subscription
  continuously and has no leased rotation when rate-limited.

### Safe first step for the live deployment

1. Enable `managed: false` only, with `session:` naming the running
   unmanaged Coordinator's `--name`, and restart the daemon. This stops
   the dead-model hermes pane being respawned and gives the
   already-running Claude Coordinator a working inbox. It closes nothing:
   the active binding and its workspace -- where the live Coordinator
   session runs -- are left exactly as they are. If the old workspace
   should also go, close it deliberately FIRST, while the role is still
   managed and after confirming no Coordinator session lives in it, with
   `orchestrator-workspace smoke` (the existing
   `OrchestratorWorkspaceLifecycle.close()` path); never as a side effect
   of the flip.
2. Leave `runtime: claude-code` on the orchestrator template,
   `adopt-binding` and `unattended: true` OFF until that is observed
   working.
3. After the managed flip eventually lands, confirm with `roles status
   --json` that `respawned` stays empty across two maintenance ticks —
   that single observation is the direct check for C-A.

### Third critique

Delta review of `0b00d55b` (the role-proof fix, the `ack_wake` clause and
the second critique's notes). No Critical, no code finding: the role
proof is approved as shipped and the merge with `origin/main` was clean.
Everything below is prompt or documentation text.

* **I-2, fixed (prompt).** The standing loop instructed
  `pending_instructions`, `pending_wakes` and `ack_wake`, but the
  prompt's own `hermes-command` catalogue never specified them — while
  the catalogue's closing rule forbids inferring a field name. A
  compliant Coordinator would have refused to invent the payload, or
  invented it and guessed wrong, leaving the ledger growing
  unacknowledged: exactly the failure the ack clause was added to close.
  The five calls (`pending_instructions`, `fetch_instruction`,
  `instruction_disposition`, `pending_wakes`, `ack_wake`) are now
  catalogue entries with the field names copied verbatim from
  `hermes_tools`, with `consumer` marked optional and the
  after-you-have-acted ack timing kept. Two tests: the catalogue FORM of
  each call must appear in the shipped prompt, and every intent the
  prompt catalogues must be in the real `_ALLOWED_INTENTS` registry, so
  the prompt can never instruct an unregistered call.
* **I-1, fixed (docs).** Three sites still promised the property the
  role-proof fix deleted (`--name <session>` "among the leading options",
  "prompt or kickoff text can never prove the role"). They now state the
  real one: the adjacent pair anywhere after the executable position of
  a process in the pane's OWN correlated tree. Free text CAN prove the
  role; tree-scoping is what makes that safe. The operational rule that
  follows is written down — never launch a Coordinator pane with prompt
  or kickoff text carrying `--name <its own session>` inline. Every pane
  this repo composes satisfies it: the prompt travels by file path and
  the kickoff is a fixed constant.
* **M-2 + M-1, documented, no code change.** An interpreter FLAG before
  the script (`node --max-old-space-size=... /path/claude`) is not
  recognised, so the role would never prove and the pane would respawn
  every tick with `role_proven: False` as the only diagnostic; the
  runbook now names the two supported shapes (native `claude`, or a bare
  `node /path/to/claude`). It also records that the shared
  `_executable_position` lets `exact` mode accept a `node`-wrapped
  executable — harmless, and no caller depends on it.
* **M-3, fixed (test).** The missing negative at the level where it
  bites: a dead Coordinator whose wrapper shells survive
  (`/bin/zsh -lic claude --name <session> ...` plus an `sh -c` re-exec,
  no `claude` process) is not proven and is respawned exactly once
  through `ensure()`, and a sub-agent-shaped child under a live
  Coordinator changes nothing.

## Corrections after review (5688ee45)

Three Important findings against reviewed sha `21d40cbb`. The Reviewer's
probes live in its own scratchpad
(`.../pre/INFRA-395/probes/test_probe_395.py`) and were run exactly as
the packets name them.

* **Packet 1 — an unresolvable `adopt-binding` was a silent success.**
  `adopt_binding`'s `if desired is None: return unchanged` treated an
  UNRESOLVABLE desired package (a merged-but-not-activated runtime whose
  `prompts/claude-coordinator.md` the activated artifact does not carry)
  exactly like an unconfigured orchestrator, because
  `SeatPackageBinder.adoption_state` answers both with `None`. The
  zero-write preflight that raises the typed refusal was never reached.
  * Change: `orchestrator_workspace.py:1950-1955` — the already wired
    `package_previewer` is called for the generation an adoption would
    launch (`binding.generation + 1`) BEFORE `unchanged` is returned; it
    returns `None` only for an unconfigured orchestrator and raises the
    typed `orchestrator_package_unbound` otherwise. No new mechanism, no
    new state, still zero writes. `runtime.py:648-663` — that refusal
    now names the missing asset and `runtime-activate --apply`.
  * Tests: `tests/test_orchestrator_workspace.py:4863`
    (`::test_adopt_binding_refuses_an_unresolvable_desired_package`,
    typed refusal + zero writes), `tests/test_cli.py:8674` (same through
    the CLI: exit 1, `refused: orchestrator_package_unbound`).
  * Probe `::test_d_adopt_with_unresolvable_desired_package_reports_unchanged`
    — before: exit 0, `"outcome": "unchanged"`, the only signal a stderr
    line. After: exit 1, `{"refused": "orchestrator_package_unbound"}`
    naming the missing prompt and `runtime-activate --apply`; the probe's
    own assertion now holds.

* **Packet 2 — the Coordinator prompt instructed a guaranteed refusal.**
  The pane is launched with `HERMES_ORCH_SEAT` set, so `_refuse_if_marked()`
  refuses `adopt-binding` from it every time, and the fence refusal's
  named recovery is "stop the daemon".
  * Change: `prompts/claude-coordinator.md:159-171` and `:338-345` —
    `adopt-binding` is an OPERATOR-run action, from a shell OUTSIDE the
    pane, with the daemon stopped; the Coordinator's own action on
    `binding_drift` is to REPORT it and raise an operator decision, never
    to run the command and never to stop the daemon.
    `orchestrator_workspace.py:2101-2124` — the marked-pane refusal
    carries its own typed reason `orchestrator_pane_marked` (so the CLI
    stops emitting the untyped `orchestrator_binding_adopt_refused`
    fallback) and its message names the operator's outside-the-pane
    clearing, never "stop the daemon". The guard itself is unchanged and
    stays. `runtime.py:2143-2148` and
    `docs/operations/role-runtime-switch.md:643-655` say the same.
  * Tests: `tests/test_orchestrator_workspace.py:4980`
    (`::test_adopt_binding_refuses_when_marked` now asserts
    `reason == "orchestrator_pane_marked"`, no "stop the daemon" in the
    message, zero writes), `tests/test_operating_model_prompts.py:101`
    (`::test_coordinator_prompt_never_initiates_its_own_adopt_binding` —
    the new clauses present, the three old "OPERATOR- or
    COORDINATOR-initiated" ones absent).
  * Probe `::test_c_coordinator_initiated_adopt_binding_from_its_own_pane`
    — before: exit 1, `refused: orchestrator_binding_adopt_refused` (the
    untyped fallback) for an action the shipped prompt told the
    Coordinator it could initiate. After: exit 1, `refused:
    orchestrator_pane_marked`, a message naming the operator's clearing
    path, and a prompt that no longer instructs it. The probe still fails
    its `exit_code == 0` assertion by design: the guard is correct and
    stays; what the finding asked for was the prompt and the typed code.

* **Packet 3 — `managed: false` now really is zero-write (option (a)).**
  The reviewed candidate made the unmanaged daemon CLOSE the bound
  workspace and mark the binding closed, contradicting the ticket's
  literal acceptance line and re-implementing
  `OrchestratorWorkspaceLifecycle.close()` in a second class.
  That retirement class, its durable-reason constant and all their
  runtime/CLI wiring are DELETED, not rerouted: the class name appears
  nowhere in `src`, `tests`, `docs` or `prompts` any more (its own
  removal note here deliberately does not spell it, so that grep stays
  clean).
  * Change: `orchestrator_workspace.py` (class and constant removed),
    `runtime.py:2151-2170` (the unmanaged branch composes nothing; the
    `Runtime.orchestrator_retirement` field, its local and its import are
    gone), `cli.py:247`, `:3898`, `:4070`, `:4262`, `:4360`, `:21125`
    (parameter, start step, tick step, the all-None maintenance guard and
    the `Runtime` hand-off removed), `role_topology.py:273-290`
    (`managed` docstring corrected),
    `docs/operations/role-runtime-switch.md:884-901` and the notes'
    `managed: false` section and "Safe first step" above.
  * Tests: `tests/test_cli.py:2520`
    (`::test_daemon_under_managed_false_performs_zero_workspace_writes`
    replaces `::test_daemon_retires_an_unmanaged_orchestrator_binding_exactly_once`:
    two unmanaged daemon runs from an ACTIVE binding and a live
    workspace — whole binding rows and every `cmux*` event total
    identical, `port.closed == []`, the workspace still live),
    `tests/test_runtime.py:1246`
    (`::test_managed_false_leaves_the_active_binding_and_workspace_untouched`,
    the same proof through `open_runtime`'s own composition across two
    restarts; the crash-replay test of the deleted mechanism is gone).
  * No probe: the finding was raised against the candidate's own test and
    the ticket's acceptance line, not a probe.

## Corrections after the critique of `5eeaada8`

The critique (SHIP WITH FOLLOW-UPS, 0 BLOCKER, 2 MAJOR, 3 MINOR) is
answered in full. Each finding was re-verified against the code before
it was fixed; none was rejected.

* **MAJOR-1 (doc-untrue) — "`focus` finds nothing" under `managed: false`.**
  False since the packet-3 deletion: the binding survives the flip, and
  `focus` returns from its own branch in `cli.py` BEFORE the
  `orchestrator_unmanaged` gate, reads the active binding directly
  (`focus_orchestrator_workspace`) and focuses its live workspace —
  which is exactly what the surviving-workspace bullet eight lines above
  promises. Fixed in `docs/operations/role-runtime-switch.md` (the
  unmanaged bullet list) and in this file's `managed: false` section:
  both now say `focus` is deliberately exempt and finds nothing only if
  the workspace was closed first. The same false sentence in the code
  comment at `cli.py` (the `orchestrator_unmanaged` gate) is corrected
  too, so nothing in the tree still claims it.

* **MAJOR-2 — the only named removal path could not run as written.**
  `orchestrator-workspace smoke` was told to be run "BEFORE the flip,
  while the role is still managed", i.e. with the daemon up — but every
  `orchestrator-workspace` action except `focus` takes the workspace
  lifecycle fence the daemon holds for its whole lifetime, so it refuses
  `workspace lifecycle fence is held`. Two constraints bite at once and
  leave a single window, now stated together in both
  `docs/operations/role-runtime-switch.md` and this file: stop the
  daemon → run `smoke` on the still-managed config → flip
  `managed: false` → start the daemon. Both files also record that
  `smoke` only reaches `teardown()` on a green run (a failing `start()`
  raises first and closes nothing), and that skipping the step is safe.

* **MINOR-1 — the `orchestrator_pane_marked` message still named
  stopping the daemon.** Reworded rather than re-pinned: the message is
  read by the Coordinator session it refuses, which must never stop the
  daemon, so it now names only that session's action (report the drift,
  raise an operator decision) and points at
  `docs/operations/role-runtime-switch.md`, where the operator procedure
  — including the daemon stop — already lives. The test
  (`::test_adopt_binding_refuses_when_marked`) pins what the message
  says plus the property in any wording: `"stop" not in message.lower()`
  replaces the `"stop the daemon"` substring the old text walked around
  with "the daemon stopped".

* **MINOR-2 — a prebound successor re-opened the exit-0 silent success.**
  Fixed, in a few lines. `preview_orchestrator_package` now takes
  `generation: int | None`, and `None` means "what the current topology
  resolves", skipping the `RolePackageStore.operative` short-circuit
  entirely. `adopt_binding`'s `desired is None` probe asks for that
  desired resolution instead of `binding.generation + 1`, so a successor
  already prebound by an interrupted rebuild can no longer answer from
  its frozen snapshot and turn an unresolvable package into `unchanged`,
  exit 0 — the exact defect packet 1 was filed for.
  * Test, seen failing first (`DID NOT RAISE WorkspaceRefused`):
    `tests/test_orchestrator_workspace.py::test_adopt_binding_refuses_an_unresolvable_desired_package_with_a_prebound_successor`
    — a real `Settings`, a real prebound generation 2 through
    `resolve_orchestrator_package`, the prompt asset then removed, and
    the REAL `preview_orchestrator_package` wired in as the previewer.
    It asserts the typed refusal plus zero writes (same binding row,
    `port.created == 1`, `port.closed == []`, unchanged `events` total).
    The existing unit twin now pins `previewed == [None]`.

* **MINOR-3 — `runtime-activate --apply` was named for failures it
  cannot clear.** `preview_snapshot`'s `OSError` and `ValueError` are
  now separate `except` clauses in `runtime.py`. `OSError` (a missing or
  unreadable prompt asset, which resolves through
  `<state-dir>/runtimes/ACTIVE`) keeps the `runtime-activate --apply`
  sentence, which genuinely clears it. `ValueError` (an invalid role
  binding out of `role_bindings.py`'s validators) says instead that no
  command clears it and names `config/roles.yaml` as the thing to
  correct. Both keep the `orchestrator_package_unbound` reason and the
  zero-write guarantee, so `tests/test_cli.py:8713`'s missing-asset
  assertion is unaffected.
