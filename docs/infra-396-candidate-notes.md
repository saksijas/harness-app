# INFRA-396 candidate notes (read this first)

Goal: a project's Claude Reviewer is a **managed** seat. Harness leases
its profile, launches it, notices when it dies, relaunches it and rebinds
the reviewer channel onto the replacement — without a human.

Before this candidate the Reviewer was the hand-launched session
INFRA-393's `reviewer-seat register` made durable. Nothing probed it. When
it stopped, `merger_session.SeatReviewDriver` recorded `waiting` on every
tick and candidates queued silently until an operator noticed and ran
`reviewer-seat register` + `rotate` by hand.

Diagnosis and plan (file:line evidence for every claim below):
`artifacts/agent-orchestration/infra396-diagnosis-and-plan.md`.
Runbook: `docs/operations/role-runtime-switch.md`, section "The managed
review lane".

## What the candidate changes

* **Migration `0129_review_lane_role.sql`** — the `lane_role` CHECK is
  **dropped** (not widened) on `profile_leases`, `cmux_surface_bindings`
  and `cmux_activation_intents`, by the SQLite table rebuild migration
  0088 established. `NOT NULL DEFAULT 'development'`, column order, every
  other CHECK and every index are preserved verbatim.
  `project_cells.lane_role` (0054) is deliberately **not** touched.
* **`cells.REVIEW_LANE`** (`= "review"`), the third lane value. Its one
  owner is `review_seat_lane`; `cells.py` itself never reads or writes it.
* **`runtime.py`** resolves `prompts/claude-merger.md` into
  `prompt_files["review"]`, so the lane launches the Reviewer role prompt
  through the per-lane lookup `CmuxLeadSeater._seat_command_parts` already
  performs. No new launch path. A seat bound to the merger role package
  still overrides it, exactly as for every other lane.
* **`review_seat_lane.ReviewSeatRecovery`** — the whole feature. Shaped
  like `cells.DevSeatRecovery` (per project, per tick, one attempt, never
  raises) minus its issue half.
* **`ProfilePool.acquire(..., exclude_aliases=...)`** — one keyword-only
  argument, default empty, so every existing caller is unchanged.
* **`cli.py`** — `start-lane --lane review` (with `--release`), and the
  maintenance tick.
* **`CmuxLeadSeater._launch`** — reads the lane-keyed
  `_lane_project_paths` override it has stored since INFRA-219 R5b and
  never consulted, so a non-development lane launches in its own
  checkout. Development resolution is unchanged.
* **`ReviewerSeatRegistry.register_in`** — `register`'s body, verbatim,
  on a caller's open transaction; `register` is now a thin wrapper.
* **`SeatReviewerChannels.configured_identity`** — `_configured_identity`
  as a public pure read, so the lane can refuse a misconfigured merger
  binding before its first write instead of asserting mid-transaction.
* Read-only exposure so both entry points share one pool and one seater:
  `Runtime.cmux_seater`, `Runtime.profile_pool`,
  `ProjectCellService.profiles`.

## Activation is opt-in, per project (critique C-1)

**Merging this changes nothing.** The daemon tick recovers ONLY a
Reviewer seat whose cell has an ACTIVE `role='lead'`
`cmux_surface_bindings` row with a matching `managed_launches` row —
the same durable proof `_managed_hooks_disabled`/`newest_launch` read
(`cmux_surfaces.py`). A hand-launched Reviewer has no cmux binding at
all, so it is the zero-write `seat_unmanaged`: no probe-driven action,
no event, no lease, no second workspace. The first tick after this
merges is a strict no-op on every existing Reviewer.

This matters because the liveness evidence is
`managed_claude_worker_alive` — a `ps -axo args=` match on
`session_id in line AND "claude" in line AND (" --resume " or
" --session-id ")`. `ReviewerSeatRegistry.register` never probed
liveness, so nothing ever guaranteed a registered session is visible in
that shape: a Reviewer started as plain `claude` (or `claude -c`, or
one whose pane was restarted) answers `False` while being perfectly
alive. Acting on that would lease a second profile, launch a second
Claude session, rotate the channel away from the live one and supersede
its seat packet — and the hand-launched workspace is not even closed,
because `CmuxLeadSeater.ensure` only retires a workspace it has a
binding row for.

Adoption is therefore explicit and per project:
`start-lane --project P --lane review` (which passes `adopt=True`). Even
there, a bound session the probe proves ALIVE is reported and left
completely alone — the documented procedure is **stop the hand-launched
Reviewer first, run the command, then watch two ticks for `seat_alive`
and no repeating `review_seat.relaunched`**. `--release` hands the
project back. See the runbook's "Adopting a project".

The same gate is what keeps a LIVE seat the channel does not name from
being "converged" (critique I-2). That branch exists for the crash
window of this mechanism's own install; a healthy, hand-registered seat
that fails `seat_matches_channel` — because its operator re-registered
it a different number of times than the channel was rotated — is
`seat_unmanaged` and untouched, and `reviewer-seat rotate` remains the
command that moves a channel onto a live seat.

## The contract

`ReviewSeatRecovery.recover(project_key, adopt=...)` is the ONE function
both entry points call (`start-lane --lane review` with `adopt=True` and
the daemon's maintenance tick with `adopt=False`), so an operator's
first provisioning and the daemon's recovery cannot diverge.

**Entry points.** `cli._start_review_lane`; `cli._run_daemon`'s
`_maintenance`, immediately before `SeatReviewDriver.tick` (so the driver
has a Reviewer to deliver to) and held by `_daemon_execution_allowed`
with every other automatic start path (INFRA-330).

**Reads, in order.** The project's `reviewer_channels` row; the ACTIVE
`worker_bindings` row of `reviewer_seats.reviewer_seat_cell_id(project)`;
the managed-launch proof for that seat (above);
`managed_claude_worker_alive(session_id)` — the same tri-state `ps` probe
the dead-lead sweep retires on.

**State change.** Nothing at all unless a MANAGED seat is definitively
down, or a managed live seat's channel has not caught up with it. A
relaunch writes, in order:

1. the durable `profile_leases` row for the `review` lane — exactly one
   row per `(project_key, 'review')` (migration 0129's
   `one_profile_lease_per_project_lane`), written under that same
   predicate, so a relaunch onto a different alias releases the previous
   review lease in the same write. The candidate's unqualified
   `DELETE ... WHERE profile_alias = ?` is gone (critique M-3);
2. the cmux workspace, the `lane_role='review'` lead binding and the
   `managed_launches` row — `CmuxLeadSeater.ensure(issue_id=None,
   lane_role='review')`, unchanged, which retires the dead seat's
   workspace itself;
3. in ONE transaction: `ReviewerSeatRegistry.register_in(...,
   expected_generation=<old>)` (the `worker_bindings` swap and its
   `reviewer_seat.registered` event), `rotate_seat_in` (or
   `bind_seat_in` when the project has no channel yet), the merger
   package binding, `replace_reviewer_member`, the cured Merger
   coordinator actions, and one `review_seat.relaunched` event. The
   rotation bumps the channel generation by exactly one and returns
   every unreviewed wake to `pending`, so the driver redelivers on its
   next tick with no help.

`refuse_builder_account` — a pure read — runs before (1), so a Builder
alias never reaches the launch; `register_in` re-proves it inside (3).

**Bound (critique C-2).** The registration is BELOW the launch. A launch
that raises — profile not logged in (`SeatAuthRefused`), a folder-trust
prompt, cmux down, a `CmuxBindingConflict` — leaves the seat row, its
generation, the bindings and the event total UNCHANGED, and the lane
costs exactly one attempt per tick. At most ONE
`review_seat.relaunch_failed` event per project per daemon process (an
in-memory report de-duplicator, not a durable brake, so it needs no
clearing command), whose detail names the clearing step. The earlier
claim that the candidate was "byte-for-byte `DevSeatRecovery`'s bound"
was **wrong**: `DevSeatRecovery` brakes on `ProjectCellService.dispatch`'s
durable `failed` cell and its `failed_launch_recovery_pending` refusal,
which this lane has no equivalent of. Writing nothing is the bound
instead. Measured on the old order: 5 raising ticks took the seat
generation 1 → 6 and the event total 4 → 19; on the new order the seat
row is identical and the event total grows by one.

**Replay / crash.** Every step is idempotent on its own durable identity.

* lease written, then crash → the same alias is re-offered next tick and
  the row is rewritten identically;
* `ensure` succeeded, then crash before (3) → the next tick finds the
  launched-but-unregistered session through the seater's OWN active lead
  binding (it has a `managed_launches` row and has never held a worker
  binding), hands that same session back to `ensure` — which adopts the
  pane — and registers and rotates onto it. Exactly one Reviewer, no
  third workspace;
* registered and rotated, then crash → `seat_alive`, zero writes.

**Competing mutation.** `register_in`'s compare-and-swap on the seat
generation and `rotate_seat_in`'s compare-and-swap on the channel
identity, now in the same transaction. A loser writes nothing and retries
next tick.

**Journal.** One `review_seat.relaunched` event per relaunch (or per
completed interrupted rotation), carrying project, cell, session,
profile alias NAME, worker generation, channel generation, lane, and the
`admitted_unsettled_event_ids` report (below). Never a token, an email
address, or anything read out of a config directory.

## In-flight reviews (critique I-3)

`_requeue_wakes_held_by` requeues `delivered`, `claimed` and
dispatched-`pending` wakes. It deliberately never touches an `admitted`
one — the state a Reviewer is in once it has fetched the packet and is
actually reviewing — nor anything with a settled verdict, a `reviews`
row or a `merge_settlements` row. `reviewer-seat bind|rotate` print
those event ids for the operator (`admitted_unsettled_event_ids`,
`cli.py`), and the automatic path now does the same: the ids are in the
`review_seat.relaunched` payload and in `start-lane --lane review`'s
JSON and human output.

That is visibility, and **INFRA-397 slice A proved it is also the right
answer**: `admitted` does not mean "the Reviewer is reading the packet",
it means a verdict was already submitted and its settlement is in
flight, so re-dispatching one would race a live settlement. The entry is
an operator follow-up whose clearing action is for the new seat to
re-submit that verdict; see `docs/infra-397-candidate-notes.md`. (The
reconciliation of a half-done merge — an `attempted` effect — was never
INFRA-397's: it is INFRA-403's `_converge_merge_effect`/
`resume_pending_merges`.)

## The working directory (critique I-1)

The managed Reviewer launches in the project's **repository root**
(`ProjectConfig.repo_path`), never the Builder's `lead_cwd`.

Evidence for the choice, in the order the critique asked for it:

* There is no existing reviewer/merger cwd config field
  (`grep -i 'reviewer_cwd|merger_cwd|review_worktree'` over `src/`,
  `config/` and `docs/` is empty), and none is added here.
* The convention already exists and is `repo_path`: the operator kit
  this lane replaces,
  `artifacts/agent-orchestration/reviewer-claude/launch-reviewer.sh`,
  resolves a project's repo root (from `config/projects.yaml`'s
  `repo_path`, then `status --json`, then the `project_teams.repo_path`
  column) and `cd`s there before exec'ing `claude`. The hand-launched
  Reviewer has always run in the repository root.
* `repo_path` is already a first-class field, distinct from `lead_cwd`
  (`lead_worktree or repo_path`), and `cells` already keeps issue lanes
  out of it via `issue_repo_paths`/`_forbidden_lane_paths`.

Mechanically: `CmuxLeadSeater._launch` now reads the lane-keyed
`_lane_project_paths` override the constructor has stored since
INFRA-219 R5b and nothing ever read (`cwd = lane_project_paths.get(
(project_key, lane_role), project_paths.get(project_key))`), and both
compositions map `(alias, 'review') -> project.repo_path` —
`runtime.open_runtime` for the daemon, `_open_rotation_collaborators`
for the CLI. Development is byte-identical: no `development` key is ever
put in that mapping.

**Bootstrap trust follows the lane cwds (critique D-1).**
`ProfileBootstrap`'s `managed_repo_paths` used to be `project.lead_cwd`
alone, so with a `lead_worktree` configured the managed Reviewer would
have launched into a folder the profile had never trusted. That is the
one launch failure this stack CANNOT observe: the pane blocks on "Do you
trust the files in this folder?" while `ensure` returns normally, the
seat is registered, the channel rotates onto it and
`managed_claude_worker_alive` reports it alive forever — a silently dead
review lane, never a `relaunch_failed`. Both compositions
(`runtime.open_runtime`, `cli._open_rotation_collaborators`) therefore
now derive `managed_repo_paths` from the SAME lane mapping the seater
launches from: every project's `lead_cwd` UNION the composed lane cwds
(`cmux_lane_project_paths.values()` in the daemon, the one lane's
`project_paths.values()` in the CLI). That is Sol correction c5600e31's
rule — bootstrap trust and the seat cwd must AGREE — applied to the new
lane, and it closes the identical pre-existing harness-lane gap with it.

Every one of those paths is operator-configured in
`config/projects.yaml`: `lead_worktree` (or `repo_path` when none is
set) gives `lead_cwd`, the harness lane's checkout is its deterministic
sibling, and the review lane IS `repo_path`. Stated plainly: **enabling
the review lane pre-accepts folder trust for the repository root on the
Reviewer's profile**, exactly the way a Builder lane pre-accepts folder
trust for its own worktree. A project with no review (or harness) lane
path composed still does not trust the primary checkout —
`tests/test_runtime.py::test_live_runtime_composes_every_lead_cwd_from_the_dedicated_worktree`
asserts the trusted set EQUALS the composed lane cwds, in both
directions.

## The profile lease (critique I-4)

Exactly one review lease per project, enforced by migration 0129's
unique index on `(project_key, lane_role)` and written under that
predicate. `start-lane --project P --lane review --release` is the
clearing command: one flag, one delete — it releases the in-memory pool
affinity (`ProfilePool.release(..., lane_role='review')`, the same call
`cells` and `CmuxDeadLeadSweep` make) and deletes the durable row.
Idempotent; refused on any other lane.

**It refuses under a live Reviewer (critique D-2).** That lease and the
pool's `active_project_count` are the only two things keeping a Builder
off the Reviewer's Max account — `builder_profile_aliases` reads
`development` rows only, so nothing on the Builder side excludes a
Reviewer's alias — and `--release` frees both. So `release_lease` first
reads the seat cell's active binding and probes it with the same
tri-state probe the tick uses: alive, or an unknown that fails closed
toward alive, is `lease_held_by_live_seat` — zero writes, exit 1, and a
detail naming the session and the clearing step ("stop that Reviewer,
then re-run `start-lane --lane review --release`"). A dead or absent
seat releases exactly as before. The three statuses are
`lease_released`, `lease_absent` and `lease_held_by_live_seat`.

**Priority inversion, stated plainly.** `ProfilePool.acquire` is
first-fit over the registry with no notion of lane priority, and
`review_seat_recovery.tick()` runs inside the same `_maintenance` pass,
*before* the supervisor dispatches planned actions. `builder_profile_
aliases` excludes only THIS project's development-lane aliases — never
another project's Builder, never the harness lane. So a Reviewer can
take the last free alias out from under a Builder dispatch later in the
same pass, and the steady-state requirement becomes one alias per
adopted Reviewer *besides* the Builders'. No new priority mechanism is
introduced: provision the aliases, or `--release` a review lane you are
not using.

## Every outcome, and what clears it

`recover` returns a typed `ReviewSeatOutcome`. None of these is a durable
fail-closed state; each one is re-evaluated from durable rows on the very
next tick.

| status | means | zero writes? | clearing command |
|---|---|---|---|
| `seat_alive` | the bound session is up | yes | none needed |
| `seat_probe_unknown` | `ps` could not answer; treated as alive (never retire on an unknown) | yes | none needed; resolves when the probe answers |
| `seat_unmanaged` | the seat has no `managed_launches` row: this lane never launched it, so it is never acted on automatically | yes | none needed. To adopt it: stop that Reviewer, then `start-lane --project P --lane review`. To only move the channel onto a live hand-run seat: `reviewer-seat rotate` |
| `relaunched` | a dead managed seat was relaunched and rebound | no | none needed |
| `rotated` | a managed live seat the channel had not caught up with; only the channel moved | no | none needed |
| `relaunch_failed` | `CmuxLeadSeater.ensure` raised (not logged in, cmux down); the seat row, its bindings and the event total are unchanged, but **the review lease on the named alias IS held** — it is taken before the launch and reused by the next attempt | no seat/channel/registration write; one deduped event per distinct cause per project per process; the lease row stays | log in on the named profile / restore cmux, then `start-lane --project P --lane review` to retry now. To give the account back instead: `start-lane --project P --lane review --release` |
| `profile_unavailable` | no configured alias is both eligible/unleased and not the Builder's — a **wait**, retried every tick | yes | free an alias: `start-lane --project <other> --lane review --release` gives back another project's review alias; otherwise stop whatever holds it or `provider-probe` it back to eligible, or seat one by hand: `reviewer-seat register --project P --session <hand-launched> --profile <alias>` |
| `channel_unbound` | no reviewer channel and no seat registration: no identity to launch against | yes | `reviewer-seat register` then `reviewer-seat bind` (the first bind is still an operator step) |
| `channel_not_ready` | the channel is `replacing`/`uncertain` — an operator-owned recovery, never raced here | yes | the existing channel recovery command for that state |
| `channel_not_seat_routed` | the channel names a Codex (or other non-seat) thread | yes | none: the runtime flip is `reviewer-seat rotate` (INFRA-397 makes it automatic) |

`start-lane --lane review` exits 0 for `relaunched`, `rotated`,
`seat_alive` and `seat_probe_unknown`, and nonzero for the rest so the
operator sees them. It refuses `--issue` (`issue_not_permitted`) and
`--harness-run` at the CLI boundary: a Reviewer holds neither.
`--release` exits 0 for `lease_released` and `lease_absent`, exits 1 for
`lease_held_by_live_seat` (critique D-2: the Reviewer using that account
is still running), and is refused (`release_requires_review_lane`) on
any other lane.

Failures raised by a collaborator (a stale generation, a refused
registration) are suppressed per project by `tick` and surfaced by
`start-lane --lane review`, which is itself the supported clearing step
— it re-runs the same steps against the same durable state.

## Deliberately left out

* **No `project_cells` row for the Reviewer.** `reviewer_seats`' module
  docstring enumerates what one would switch on: `lead_intake.next_offer`
  would offer the Builder's corrections and assignments to the Reviewer,
  `execution_occupancy.active_workers` would charge it a Builder slot, and
  the response watchdog's `_seat_snapshot_on` would enroll it in
  `AccountSwitch`.
* **No automatic account switch, and no enrollment in the response
  watchdog's switch path** (INFRA-406's rule, honoured literally). A
  usage-limited Reviewer is a dead-or-idle seat relaunched on the SAME
  alias; if that alias is capped, the pool finds nothing eligible and the
  lane waits.
* **No watchdog coverage of the review lane, no nudge, no pane reads.**
  Death detection is the `ps`-level probe only. A seat that is ALIVE but
  wedged is not handled here and stays an operator observation.
* **No multi-reviewer pool** — one seat per project, the existing
  `reviewer_seat_cell_id` identity.
* **No in-flight review hand-off** — INFRA-397. `rotate_seat_in`'s
  existing requeue is the whole story: an unreviewed wake goes back to
  `pending`; a verdict already `submitted` settles through the driver.
* **No Ponytail review gate on the seat** — INFRA-398.
* **No `roles status` desired-vs-observed for the lane** — INFRA-397.
* **No new config key.** The lane draws any configured alias that is not
  in `builder_profile_aliases(project)` and holds no other lane's lease;
  the workspace is created visible, exactly as `CmuxLeadSeater.ensure`
  creates a Builder's; the working directory is the project's existing
  `repo_path` (see "The working directory" above).
* **No new priority mechanism for profile aliases** — the inversion is
  documented, not engineered around (see "The profile lease").
* **No durable attempt counter or failure brake.** A failed launch
  writes nothing, which is the bound; a durable counter would be a new
  fail-closed state needing its own clearing command.

## Deviations from the approved plan

* The plan's step 6 was `rotate_seat_in` alone. The candidate also runs
  `ProjectTeamService.replace_reviewer_member` in the same transaction —
  exactly what `reviewer-seat rotate` does. Without it, every automatic
  rotation would leave the pair naming a stale reviewer member, and the
  next daemon start's `reconcile_existing` would mark the pair
  `uncertain` — a fail-closed state with a manual clearing command, for
  a step that is meant to remove the human.
* The plan's step 1 returned "nothing to recover" whenever the seat's
  active binding was missing. The candidate distinguishes a LIVE seat the
  channel does not name (finish the channel move; never launch a second
  Reviewer) from a definitively dead one, which is what makes the
  launch/install crash window converge. Since the critique, both are
  gated on the managed-launch proof.
* The plan implied the lane is active wherever the `merger` role
  resolves to a seat runtime. It is not: activation is per project and
  explicit (`seat_unmanaged` / `start-lane --lane review`), which is
  what makes this safe to merge onto a host whose Reviewers are live,
  hand-launched sessions.
* The plan's order registered before launching. It launches first and
  registers in the install transaction, so a failed launch writes
  nothing at all.
* `bind_seat_in` is used when the project has no channel at all, so the
  operator's first provisioning and the daemon's recovery really are one
  function.
* Three read-only accessors the plan did not name (`Runtime.cmux_seater`,
  `Runtime.profile_pool`, `ProjectCellService.profiles`) exist so both
  entry points lease from the SAME pool — the one whose durable leases
  were already rehydrated — instead of building a second, unrestored one.

## Tests

* `tests/test_review_seat_lane.py` — the real class over a real migrated
  database with the real channel store, pair service, seat registry and
  profile pool. Only the `ps` probe and `CmuxLeadSeater.ensure` are
  doubles. Cases: live seat → zero writes across two ticks (whole rows
  and the event total unchanged); unknown probe → zero writes; dead seat
  → exactly one relaunch, seat at generation N+1, channel rotated once,
  the held wake back to `pending`, second tick a no-op; only Builder
  aliases free → typed wait with zero writes, then a relaunch once one
  frees; a Codex-routed project is untouched. Plus the corrections:

  * **C-1** — a hand-launched seat (no `managed_launches` row) whose
    probe reads dead: two whole daemon ticks, whole-row plus event-total
    zero-write proof, `seater.calls == []`; and the managed case, which
    relaunches exactly once.
  * **C-1 (adoption)** — `recover(adopt=True)` on a live hand-launched
    seat is `seat_unmanaged` with zero writes; on one that is not
    provably alive it launches the managed Reviewer, after which the
    ordinary tick owns it.
  * **I-2** — a live, hand-registered seat the channel does not name,
    holding a `delivered` wake: zero writes and the wake still
    `delivered`.
  * **C-2** — the seater raises on five consecutive ticks: the active
    seat row and its generation are identical, ticks 2–5 are whole-row
    no-ops, the event total grows by one, exactly one review lease row,
    `len(seater.calls) == 5`; then a succeeding launch relaunches
    normally.
  * **C-2 (crash window)** — `ensure` succeeded and the process died
    before the install transaction: the next tick reuses that exact
    session through the seater's own binding row (`seater.calls == 1`),
    registers and rotates onto it, and the tick after is a no-op.
  * **D-5 (crash window, orphan also dead)** — the same rows, but the
    launched-but-unregistered session is dead too: it is probed before
    it is reused, so the tick goes straight to a fresh relaunch. One
    `ensure` call, one new seat generation, and the channel generation
    advances by ONE, not two. The orphan still answers the opt-in gate
    either way — a dead orphan is this lane's own launch, never someone
    else's Reviewer.
  * **I-3** — an `admitted` wake across a relaunch: its id is in the
    outcome, in the `review_seat.relaunched` payload and in the
    command's JSON, and its row is byte-identical afterwards.
  * **I-4 / D-2** — one review lease across relaunches, a relaunch onto
    a different alias frees the previous one, `release_lease` /
    `--release` is idempotent and refused off-lane, and it refuses with
    zero writes (whole-row and event-total) while the project's Reviewer
    is alive or its probe is unknown.
  * **D-3** — three ticks on one cause write one
    `review_seat.relaunch_failed`; two ticks on a DIFFERENT cause write
    exactly one more, and the payloads name both causes in order.

  Plus both real entry points: `cli.main(["start-lane", "--lane",
  "review", ...])` end to end and its `--issue` refusal, and
  `cli._run_daemon(once=True)`.
* `tests/test_cmux_surfaces.py::test_a_review_lane_seat_launches_in_its_own_checkout`
  — `ensure(lane_role='review')` creates its workspace in the lane's
  path, not the Builder's; the development lane is unaffected (I-1).
* `tests/test_runtime.py::test_live_runtime_seats_the_review_lane_outside_the_builder_worktree`
  — the live composition maps `(project, 'review')` to `repo_path` (I-1).
* `tests/test_db.py::test_migration_0129_admits_a_review_lane_and_preserves_every_row`
  — 0129 on a copy of a schema-128 database carrying real `lane_role`
  rows: every row and index survives, the review lane inserts on all
  three tables, the unique indexes and the other CHECKs still bind, and
  the column default survives the rebuild.
