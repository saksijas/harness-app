# INFRA-386 candidate notes — automatic reclaim of inactive worktrees

Harness reclaims a completed lane's checkout by itself. A completion,
cancellation or child integration records a durable cleanup REQUEST on
the lease row (migration `0126`, `WorktreeLeases.request_cleanup_in`);
a bounded automatic attempt (`WorktreeCustodian.reclaim_requested`)
drains the queue in request order, resolves the lane's OBLIGATIONS,
proves retention evidence for HEAD, archives anything unretained and
only then removes the checkout under a claim. Anything that holds the
lane defers with a typed reason and a backoff; nothing is ever removed
on doubt.

---

## 1. The re-integration (2026-09-22)

This lane was prepared against INFRA-385 **before 385 merged**. 385 has
since landed on main as `dbdf917a` (#349), and main advanced past it.
The lane is now integrated in four merge commits.

### 1a. `INFRA-386: re-integrate onto main after INFRA-385 merged (#349)`

`feature/infra-386` fast-forwards to the corrected prep head
`origin/prep/infra-386-after-385` (`84d1f6a8`) and merges `origin/main`
at `76c27a4e`.

The prep branch was built on the corrected-but-**unmerged** 385 head
`e10da8bc`; main carries 385 as the merged `dbdf917a`. Those two are not
the same tree, so *every file 385 owns* conflicted between "385 as
corrected" and "385 as merged" — thirteen paths, not the two the intake
forecast predicted. Git picked `0ec82b5f` as the merge base, which is
below 385's corrections, so 385's own rework showed up on the "ours"
side of the merge.

**Resolution rule, applied to every conflict.** Take main's
authoritative version of the file and re-apply *only this lane's own
delta* — `git diff e10da8bc..84d1f6a8 -- <file>` — on top, three-way
against `e10da8bc` as the base. Never `--ours`/`--theirs` on a whole
file; 385's merged fixes and 386's additions both survive by
construction.

| Path | This lane's delta vs `e10da8bc` | Resolution |
| --- | --- | --- |
| `src/hermes_orchestrator/worktree_relocation.py` | none | main's merged 385 verbatim |
| `src/hermes_orchestrator/processes.py` | none | main verbatim |
| `tests/test_config.py` | none | main verbatim |
| `docs/infra-385-candidate-notes.md` | none | main verbatim |
| `src/hermes_orchestrator/config.py` | +23 | re-applied cleanly onto main |
| `src/hermes_orchestrator/git.py` | +90 | re-applied cleanly onto main |
| `src/hermes_orchestrator/worktrees.py` | +1698/−10 | re-applied cleanly onto main |
| `tests/test_worktrees.py` | +2000/−199 | re-applied cleanly onto main; **both sides' assertions stand** — 385's replaced relocation-claim assertions and this lane's obligation/retention/reclaim assertions |
| `src/hermes_orchestrator/cli.py` | +543/−3 | one hunk: both sides append at the same insertion point (between `_ensure_merger_threads`'s `return True` and `_run_daemon`). **Both blocks kept, in sequence**: main's `ORCHESTRATOR_WAKE_DIAGNOSTICS` + `orchestrator_wake_delivery` (INFRA-395), then this lane's `_UNTRACKED_AGGREGATE_TYPE` backoff helpers, `_reclaim_untracked_worktrees` and `_worktree_cleanup_command` |
| `tests/test_worktree_relocation.py` | +138 | one hunk, add/add at end of file. **Both blocks kept, in sequence**: main's `test_a_tilde_worktree_root_is_expanded_not_refused` (385's final fix) then this lane's two reclaim-integration tests (`test_an_open_relocation_claim_defers_the_automatic_reclaim`, `test_a_completed_relocation_leaves_the_reclaim_pointed_at_the_new_path`) |
| `tests/test_db.py` | +469/−199 | 33 hunks, all migration-lineage — see §2 |
| `tests/fixtures/*_bare_rollback_probe.sql` | rename `0126_` → `0128_` | **main's rename wins** (`9126_`) — see below |

**The probe fixtures.** Both sides solved the same problem (this lane's
real `0126` collided with the probe fixture's number) and main's answer
is strictly better: it moved the probes *out of the real migration
number range forever* (`0126_bare_rollback_probe.sql` → `9126_`,
`0130_lock_timeout_probe.sql` → `9132_`) and added the generic
`_max_shipped_version()` helper. This lane's answer — renumber the
fixture to `0128_` and stage it with a new `_stage_probe_above_shipped()`
helper — would have collided again with main's real `0128_seat_packets`.
Main's whole INFRA-364 probe block (`tests/test_db.py`, the three tests
from `test_open_raises_typed_lock_timeout_and_retry_succeeds` through
`test_bare_rollback_in_migration_script_translates_and_refuses_ledger`)
is taken verbatim, `_stage_probe_above_shipped` is dropped as dead, and
`tests/fixtures/0128_bare_rollback_probe.sql` is deleted in favour of
main's `9126_`.

### 1b. `INFRA-386: integrate main at 90d4f66c`

`origin/main` advanced by seven further commits during the
re-integration (INFRA-421, 417, 374, 356, 399, 425, 422, 443). One
conflict, `tests/remote/test_serve.py`: both sides append at the end of
the file — INFRA-425's `test_the_console_pause_and_resume_record_the_requester_named`
and this lane's `_cleanup_handler` strict-path tests. **Both kept, in
sequence.** The migration set is unchanged, so §2 still holds.

### 1c. `INFRA-386: fold INFRA-432's live-process refusal into the obligation list`

`origin/main` advanced to `f8533cca`, which is INFRA-432 (#377) itself —
the lane §5 had been forecasting. Nine conflict hunks across
`runtime.py`, `worktrees.py` and `tests/test_worktrees.py`, all resolved
by hand as unions, plus the behavioural fold that makes 432's refusal a
recorded obligation rather than a printed one. Both are documented in
§5, which is no longer a forecast.

### 1d. `INFRA-386: integrate main at f7d27dde (INFRA-418, docs only)`

`origin/main` advanced once more while §1c was being verified:
INFRA-418 (#378), which adds and reorganises design specs and plans
under `docs/`. No code path, no test and no migration is touched; the
merge is clean and §7's verification stands as run.

After all four merges, `git diff origin/main` is exactly this lane's
own changeset, and migration `0126` is still the only one it carries.

---

## 2. Migration lineage

**`0126_worktree_cleanup_requests.sql` keeps its number.** It does not
collide: main's lineage runs `… 0123, 0124, 0127, 0128, 0129, 0130`.
Both `0125` and `0126` are free, and `0125` is free **permanently** —
INFRA-385's correction deleted `0125_worktree_relocation_claim.sql` and
no lane will claim it again.

Filling a lower gap is sound, and is the documented design rather than a
tolerated accident: `Database._apply_migrations` applies every migration
file whose version is **not yet recorded**, never merely
`version > max` (INFRA-349, `db.py` — "the one merging second carries a
LOWER number than a version a database may already have taken, and must
still apply rather than be skipped forever"). A live database already at
`130` therefore takes `0126` on its next open.

That is proved directly, not asserted in prose:
`tests/test_db.py::test_a_main_lineage_130_database_applies_0126_additively`
stages every shipped migration EXCEPT `0126`, asserts the staged ledger
really ends `…124, 127, 128, 129, 130`, opens the database through
`Database.open`, and shows the runner applies exactly that one
lower-numbered file additively: **one** write (its own ledger insert),
one new object (`worktree_leases_cleanup_requested_idx`),
`worktree_leases` the only changed object, `schema_version()` still
`130`, every pre-existing ledger row byte-identical, and a reopen
writing nothing.

Every schema-version list, ledger list, changed-object set and
`total_changes` expectation in `tests/test_db.py` was **re-derived from
the union of both sides** — main's `…124, 127, 128, 129, 130` with
`126` inserted in its sorted place, and each dependent count
(`rows_before + 18` → `+ 19`, `total_changes == 11/12/13` →
`12/13/14`, `after_ledger[-12:]` → `[-13:]`) incremented by exactly one
for the one extra migration. No expectation was pinned to one side and
no assertion was weakened. `tests/test_db.py` is 105 passed.

---

## 3. Review contract per changed operation

Against `docs/review-contract.md` §1 and §2.

### 3.1 Enqueue a cleanup request on completion

**Entry points (all production, none helper-only).**
`QueueService.complete` and the shared DONE branch of
`QueueService._apply_transition`;
`ReviewService._settle_development_lane` (merge settlement);
`LinearReconciler._release_leases` (the projection reconciler);
`SubagentPackets._request_worktree_cleanup_in` (child integration);
the `request_cleanup` hermes-command handler (`cli.py:9963`).

**State change.** One UPDATE of `worktree_leases`' `0126` columns
(`cleanup_requested_at`, `cleanup_reason`, and the retention/attempt
evidence columns) plus one `worktree.cleanup_requested` event — on the
**caller's already-open connection** (`request_cleanup_in`,
`request_cleanup_for_lease_in`), so the request commits atomically with
the completion that justifies it or rolls back with it. No push, no
branch write, no file removal at this step.

**Identity.** The lease row's `lease_id`, selected by
`(project_key, issue_id)` for live leases, or by exact `path` for the
child/packet path. Never "the row that happens to be open now", never a
timestamp.

**Retry and recovery.** Re-requesting an already-requested lease is a
durable no-op that returns the same result (`request_cleanup_in` writes
only when `cleanup_requested_at IS NULL`). A crash between the
completion write and any follow-on attempt loses nothing: the request is
durable queue state and the next automatic attempt drains it. Supported
recovery operation: `hermes-orchestrator worktree-cleanup --project <p>`.

**Refusal.** Enqueueing has no refusal of its own; it fails **soft** at
the settlement callers (the exception is printed and the settlement is
not rolled back), because the request is the durable part and the
attempt is best-effort.

**Cases tested.** Normal success ✅ · duplicate/replay ✅ (re-request is a
no-op) · competing mutation ✅ (a second connection's request loses the
CAS and writes nothing) · follow-on transition ✅ (the request is what
`reclaim_requested` later selects). *Stale input* — **skipped**: the
operation takes no revision or sha to be stale against. *Interrupted
external action* — **skipped**: there is no external effect at this step.

### 3.2 The bounded automatic attempt — `WorktreeCustodian.reclaim_requested`

**Entry points.** The daemon maintenance tick (`cli.py:4790`); the
`worktree-cleanup` CLI subcommand (`cli.py:_worktree_cleanup_command`);
the best-effort call from `_settle_development_lane` and
`_release_leases`; the `request_cleanup` hermes-command handler.

**State change.** Per lease, in request order, up to `--limit` (default
8): resolve obligations → resolve retention → archive if unretained →
claim → `git worktree remove` → settle the lease. The claim is a CAS on
the existing `cleanup_owner`/`cleanup_claimed_at` boundary; removal is
`WorktreeGit.worktree_remove` / `worktree_remove_force`. Events:
`worktree.cleanup_claimed`, `worktree.cleanup_deferred`,
`worktree.recovery_archived`, `worktree.cleanup_released`,
`worktree.cleanup_recovered`, `worktree.reclaimed`.

**Identity.** The lease row's own `lease_id`, `path` and `checkout_key`
— never a derived path. Retention is proved against the checkout's exact
HEAD sha versus the project's integration branch, never against an issue
flag. Removal is `git worktree remove <repo_path> <path>`, so git itself
refuses anything that is not a registered worktree of that repository:
an ownership proof that needs no root awareness.

**Retry and recovery.** Every attempt is idempotent and bounded. A
deferral writes a typed reason plus an attempt count and a
`next_after` backoff, so a replay of the same tick re-selects only what
is due. A transient `sqlite3.OperationalError` (database locked) is
retried inside a lock budget (`_retry_locked`, `_LockBudgetExhausted`)
and otherwise leaves the request queued for the next tick — the
restart/SQLite-lock acceptance case. A crash between the archive and the
removal leaves the verified archive receipt and the request both
durable; the next attempt re-verifies the receipt rather than
re-archiving.

**Refusal.** Typed deferral reasons, written durably to
`cleanup_last_reason`, never an exception into the caller. An obligation
records `<kind>:<identity>` (`Obligation.reason`) over the vocabulary
`cleanup_claimed` — including `cleanup_claimed:relocate:<id>` for an
open INFRA-385 relocation — `process_active`, **`live_process`**
(INFRA-432's live-process gate, folded in — `live_process:<pid>`, or
`live_process:<n> pids` / `live_process:unknown`; see §5b),
`ports_unavailable`,
`lease_missing`, `sol_writer`, `review_pending`, `review_custody`,
`packet_pending`, `child_started`, `wake_pending`, `review_open`,
`acceptance_pending`, `correction_pending`, `claim_active`,
`ci_repair_wake`, `ci_repair_custody`; the attempt's own reasons are
`git_unavailable:<error>`, `archive_unavailable`,
`no_retention_evidence` and `review_custody_active`. Each carries a
`detail` naming the run that clears it (`claim_owner_refusal_hint`).
Zero writes other than the deferral record. Nothing is removed on doubt.

**Cases tested.** Normal success ✅ · duplicate/replay ✅ (a second run
over an already-reclaimed lease is a no-op; a repeated deferral only
advances the backoff) · stale input ✅ (a stale claim whose owner run
never finished is released and the attempt re-runs; and, for the folded
`live_process` kind, a batch process listing that the re-check under the
claim contradicts — the removal is refused, not performed) · interrupted
external action ✅ (crash between archive and removal; crash between
removal and lease settlement) · competing mutation ✅ (two custodians,
one wins the `cleanup_owner` CAS, the loser defers with
`cleanup_claimed`) · follow-on lifecycle transition ✅ (the settled lease
is what `report_remaining` and the next `target-issue` see).

### 3.3 Recovery archive — `RecoveryArchivePort` / `RecoveryArchiveWriter`

**Entry point.** `reclaim_requested` only, composed in `runtime.py`
(`_build_recovery_archive`) from the project's
`worktree_recovery_archive_dir`.

**State change.** An archive under the configured directory plus one
`worktree.recovery_archived` event carrying the receipt. Nothing is
pushed; no branch is created, rewritten or deleted.

**Identity.** The receipt binds the exact `lease_id`, `path` and HEAD
sha it archived. `verify(receipt)` re-reads the archive and compares.

**Retry and recovery.** `archive()` is content-addressed by that
receipt, so replay converges on one archive. An unverifiable receipt is
a **deferral**, not a removal.

**Refusal.** A project with no `worktree_recovery_archive_dir` gets a
port that refuses, and `reclaim_requested` turns that into a deferral —
so an unconfigured project never silently removes unretained work.

**Cases tested.** Normal success ✅ · duplicate/replay ✅ · interrupted
external action ✅ · stale input ✅ (receipt for a different HEAD fails
`verify` and defers). *Competing mutation* — **skipped**: the archive is
only ever reached under the cleanup claim, which is itself the CAS.

### 3.4 `worktree-cleanup --report`

**Entry point.** `cli.py:_worktree_cleanup_command`. **State change:**
none — read-only. It lists every lease and every registered git worktree
with its owning obligation or its eligibility, which is the issue's
"report remaining paths and precise owning obligation" acceptance item.
Only *normal success* applies; every other case is skipped because the
operation writes nothing.

### 3.5 Deliberately unchanged

The remote console's `request_cleanup` intent (`remote/serve.py`
`_cleanup_handler`) still calls `reclaim_completed_strict`. It is the
operator-facing, fail-closed action of INFRA-234, built on already-durable
remote proof with no automatic retry semantics; `tests/remote/test_serve.py`
locks that in.

---

## 4. Semantic adaptations to the corrected INFRA-385

A clean textual merge would still have been wrong. These are the
behavioural adaptations, all carried through the re-integration
unchanged:

| Site | Change |
| --- | --- |
| `worktrees.py` `_resolve_obligations_in` | The `relocation_active:<id>` obligation kind is **deleted**, not repointed. 385's relocation reservation now rides the existing `cleanup_owner` boundary as a `relocate:<relocation_id>` token (`RELOCATION_OWNER_PREFIX`, `worktrees.py:161`), which the pre-existing `cleanup_claimed` obligation already reports and which `claim_cleanup`/`claim_requested_cleanup` already refuse on — so the automatic reclaim needs **no second check**. The SELECT no longer reads the deleted `relocation_id` column. This is the "delete a check rather than add one" half of the review contract §5. |
| `worktrees.py` `cleanup_claimed` obligation | Its `detail` appends `claim_owner_refusal_hint(...)`, so a deferral on a relocation claim names `worktree-relocate` — the real subcommand that finishes or releases the claim. |
| `worktrees.py` `claim_owner_refusal_hint` | 385's lease-keyed `claim_refusal_hint(lease)` is refactored into an owner-keyed form; the lease-keyed function delegates to it. One sentence, one definition, two callers. |
| `tests/test_worktrees.py` `_seed_relocation_claim` | Seeds a `relocate:<id>` **`cleanup_owner`** — exactly what 385's phase 1 CAS leaves — instead of the deleted columns, and its `OBLIGATION_SEEDS` row expects kind `cleanup_claimed`. |
| `tests/test_worktree_relocation.py` (two appended tests) | A relocation that crashed after its intent leaves a `relocate:` claim, and the automatic reclaim defers with **zero writes** and reason `cleanup_claimed:relocate:<id>`; after phase 3 commits, the claim is gone and the next reclaim works entirely from the **moved** `lease.path`/`checkout_key`, never a remembered old path. |

A REFUSING `worktree-relocate` leaves the lease unclaimed, so a refused
relocation never parks a lane against reclaim.

`cli.py`'s `relocation_id` is **not** stale: it is `RelocationResult`'s
own JSON key, which the 385 correction kept.

---

## 5. INFRA-432 is merged, and folded in

`INFRA-432: Worktree cleanup must not reclaim a checkout a live process
is using` landed on main as `f8533cca` (#377). The forecast this section
used to carry is now history; what follows is what was actually done.

### 5a. The merge — nine hunks, all resolved by hand

`git merge origin/main` at `f8533cca` conflicted in exactly the three
files the forecast named, at nine hunks. No hunk was taken
`--ours`/`--theirs`.

| File | Hunk | Resolution |
| --- | --- | --- |
| `runtime.py` ~169 | both lanes add to the `worktrees` / `worktree_recovery` import block | union: 386's `RecoveryArchiveWriter`/`verify_archive` plus 432's `channel_registration_seats` |
| `runtime.py` ~1531 | 386 adds the `queue` / `subagent_packets` completion-hook wiring where main has nothing | 386's block kept |
| `runtime.py` ~1547 | both lanes add a `WorktreeCustodian(...)` keyword | union: `recovery_archive=_build_recovery_archive(...)` **and** `seat_bindings=lambda: channel_registration_seats(database)` |
| `worktrees.py` ~4196 | `WorktreeCustodian.__init__` parameters (386: `recovery_archive`, `sleep`; 432: `processes`, `seat_bindings`) | union, in that order; no default changed |
| `worktrees.py` ~4224 | the matching assignments and their `#:` comments | union, both comment blocks intact |
| `worktrees.py` ~5217 | after `_bound_processes`: 386 opens its obligations/retention/attempt section, 432 appends `_seat_holders`, `_batch_process_scan`, `_checkout_in_use` | both, in sequence — 432's three methods verbatim, then 386's section, plus the fold in §5b |
| `tests/test_worktrees.py` ~41 / ~56 | both lanes add names to the `from hermes_orchestrator.worktrees import (…)` block | union, ordered as ruff wants |
| `tests/test_worktrees.py` ~7389 | add/add at end of file | both blocks in sequence: 386's two `packet_pending` alias tests, then 432's whole `# --- INFRA-432` block (747 lines) verbatim |

**No assertion of either side was changed.** The two sides never assert
contradicting output for the same input: 432's tests drive `reclaim`,
`_validate_target`, `_resume_cleanup` and `reclaim_completed`, which 386
does not touch, and 386's tests drive `reclaim_requested`, which 432
never reached.

**Migrations: unchanged.** Main's lineage is still `… 0123, 0124, 0127,
0128, 0129, 0130` — 432 shipped no migration — so `0126` still fills a
permanently free gap and every `tests/test_db.py` expectation derived in
§2 still holds, unedited. `tests/test_db.py` merged with no conflict at
all and is 105 passed.

### 5b. The fold — `live_process` is one more obligation

432's gate is kept **exactly as merged**: `processes_using_checkout`,
`_resolved_container`, `_unresolved_locations`, `_seat_holders`,
`_batch_process_scan`, `_checkout_in_use` and
`channel_registration_seats` are byte-identical to main, and all four of
432's own call sites (`reclaim`, `_validate_target`, `_resume_cleanup`,
`reclaim_completed`) still refuse there, with the same messages and the
same zero writes. Nothing was weakened, nothing was collapsed away, and
all of 432's tests pass unchanged.

What is added is the thing 432's notes said belongs here and
deliberately did not build:

> Where that deferral record belongs is INFRA-386: `origin/feature/infra-386`
> already has `defer_cleanup(...)` and `record_retention(...)` keyed by a typed
> `Obligation` reason, and `live_process:<pid>` is one more of those.

`WorktreeCustodian._live_process_obligation(path, candidates)` wraps
`_checkout_in_use` and returns an `Obligation` or `None`;
`_resolve_obligations_in` appends it immediately **after**
`process_active`. That is all it takes: `reclaim_requested` already
defers on `obligations[0].reason`, so a busy checkout now writes
`cleanup_last_reason = live_process:<identity>`, an attempt count, a
backoff and a `worktree.cleanup_deferred` event, and `report_remaining`
lists it beside every other holder — instead of the automatic callers
printing "lease left active" to stderr and leaving the lease `active`
with nothing durable naming why, which is exactly the gap 432 recorded.

**The obligation kind.** `live_process`, added to the
`resolve_obligations` vocabulary and to the `OBLIGATION_QUERIES`
preamble (which notes it is the one kind derived from an OS process
listing rather than a durable table).

* `detail` is `_checkout_in_use`'s message **verbatim** — the pids with
  their truncated commands, the `and N more` truncation, the seat
  rendering (*pid 1143 is the registered seat of cell 'ao-lead' … rotate
  that seat (`hermes-orchestrator rotate-lead --cell ao-lead`) rather
  than killing it*), the `kill` line for the **unregistered** holders
  only, the two degenerate cases (every holder is a seat → no `kill` at
  all; seat bindings unreadable → no `kill`), and
  `LIVE_PROCESS_LISTING_COMMAND`. Not re-worded, not summarised out.
  `tests/test_worktrees.py::test_a_live_process_is_one_more_obligation_carrying_432s_whole_message`
  asserts `obligation.detail == custodian._checkout_in_use(...)`, so the
  two can never drift.
* `identity` is the **pid** when exactly one process holds the checkout
  (`live_process:4242` — the forecast's shape), a **count** when several
  (`live_process:2 pids`), and `unknown` when the process listing failed
  outright. The count is the documented compromise: `identity` in this
  vocabulary is one durable row, and with several holders there is no
  single pid to name, so the summary goes in `identity` and the pids
  themselves stay in `detail`. Emitting one obligation per pid was
  rejected — `defer_cleanup` records `obligations[0]` only, so it would
  have thrown away every holder but the first while duplicating the same
  combined message N times.
* `live_process:unknown` is an obligation, not a pass: "nothing is using
  it" was not proven. The same fail-closed direction 432 takes.

**Ordering.** `process_active` (a registered process lease) is reported
first, `live_process` second. They are the two halves of the same fact
about the same checkout; the registered half is the more specific one
and it clears itself through the claimed stop path, so it is what a
deferral records when a lane has both.

**Batching.** 432 built `_batch_process_scan` because scanning per lease
made a 50-lease sweep walk the process table 50 times (4.5 s against
0.9 s). The fold keeps that: `resolve_obligations` and
`_resolve_obligations_in` take an optional `candidates`, and both
`reclaim_requested` and `report_remaining` take **one** listing for the
whole pass and thread it through. The re-check under the claim (F5)
deliberately passes `None` and takes a **fresh** listing — that pass
exists precisely to catch what changed since the batch one, which is
432's own strict-path rule. Pinned by
`::test_the_automatic_sweeps_obligation_pass_lists_processes_once` (four
queued leases, one listing) and
`::test_the_re_validate_pass_under_the_claim_takes_a_fresh_listing` (a
process that appears after the obligation pass still refuses the
removal; lease untouched, checkout still registered).

**Test wiring.** `FakeRegistry` grew a `processes` list and a `scan()`,
and `_auto_custodian` injects it, so 386's ~250 tests resolve obligations
against an **empty** fake listing instead of the real process table of
whatever host they run on. `("live_process", _seed_live_process)` joins
`OBLIGATION_SEEDS`, which gives the folded kind the same
zero-other-writes deferral proof (exact lease row, exact event list,
total event count, `fake_git.commands == []`, `registry.stop_calls ==
[]`) every other kind has; the seed reuses 432's own `TEST_RUNNER` fake,
the incident's own shape. Three further tests cover the seat rendering
surviving the fold (a registered seat pid is named and excluded from
`kill` while an unregistered shell is not, and the durable reason is
`live_process:2 pids`), a failed listing deferring as
`live_process:unknown` with retention available and never reached, and
the `process_active`-before-`live_process` ordering.

**Not folded:** 432's four explicit call sites stay. 432's notes
imagined them collapsing into the obligation list, but they guard
methods 386 never calls, their tests pin their exact messages and
exception types, and removing them would delete a gate in order to add
one. The obligation is additional coverage for the automatic path, not a
replacement for theirs.

## 6. Deferred, recorded rather than built

**A directory under the configured worktree root with no lease row is
invisible to this lane.** The reclaim path is deliberately row-driven:
`reclaim_requested` iterates lease ROWS and uses `lease.path` and
`lease.checkout_key` — the exact fields 385's phase 3 rewrites in the
same transaction as a move — and there is no directory scan
(`iterdir`/`glob` appear nowhere in `worktrees.py` or
`worktree_recovery.py`) and no `repo_path.parent` derivation. That is
what makes relocation transparent to reclaim, and it is also what makes
an orphaned directory invisible.

The `_reclaim_untracked_worktrees` sweep in `cli.py` narrows the gap but
does not close it. Its scope is deliberately the **intersection** of
(a) paths a durable `worktree.cleanup_candidate` event nominated — which
`SubagentPackets.accept` journals for an accepted packet's non-lease
worktree — and (b) paths `git worktree list` currently registers for
the repository, minus the hard exclusions (`repo_path`, `lead_cwd`, the
main working tree). It uses the untracked aggregate
(`aggregate_id` = the exact path) and the same backoff, and it still
requires clean, unobligated and integration-retained.

So three things remain **recorded, not built**, each needing its own
issue:

1. A registered git worktree that *no* `cleanup_candidate` event ever
   nominated — the Coordinator's 2026-09-21 scratchpad-worktree evidence
   (`wt398`, `wt399`, `wtstale` blocking `target-issue`). The sweep does
   not discover these; something must nominate them.
2. A plain directory under the configured root that git does not
   register at all. Invisible by construction, per the row-driven design
   above.
3. Inventorying the state dir's `checkouts/` and `runtimes/` under a
   stated retention (the Coordinator's other 2026-09-21 ask). No
   supported verb covers either directory today.

---

## 7. Verification

Run from this worktree with `PYTHONPATH=src` and
`/Users/josystem/hermes-orchestrator/.venv/bin/python`, one process at a
time, against the head that merged `origin/main` @ `f8533cca`
(INFRA-432).

| Target | Result |
| --- | --- |
| `tests/test_worktrees.py tests/test_worktree_relocation.py tests/test_worktree_recovery.py tests/test_worktree_identity_repair.py tests/test_worktree_writer_transfer.py tests/test_db.py tests/test_process_identity.py` | 445 passed |
| `tests/integration/test_worktree_cleanup.py tests/remote/test_serve.py tests/test_runtime.py tests/test_config.py tests/test_git.py` | 357 passed |
| `tests/test_cli.py -k "worktree or reclaim or relocate or cleanup"` | 25 passed, 745 deselected |
| `ruff check` on every changed `.py` (27 files) | All checks passed |

Zero failures in this round's selection. The standing known-failures
list — `test_orchestrator_workspace_ensure_reconciles_a_title_only_suffix_change`,
`test_candidate_ready_still_refuses_a_genuine_mismatch_after_partial_settlement`
and `test_prior_ci_failure_blocks_intake_with_critical_packet` — is
pre-existing on plain main and was outside this selection; the earlier
round (§7 of the previous head, main @ `90d4f66c`) reproduced all three
in a detached `origin/main` worktree with identical signatures.

No `ruff format` was run on any pre-existing file.

---

## 8. Correction c44c5c49 (two packets, both Important)

Head `5a86df46` was already integrated with `origin/main`
(`git fetch origin main && git merge --no-edit origin/main` reports
*Already up to date*), so this correction is a single commit on top of
the reviewed sha rather than a merge.

### 8.1 P1 — the report classifies exactly what the sweep would act on

**The defect, restated.** `WorktreeCustodian.report_remaining` had no
notion of the untracked sweep's hard exclusions, so `repo_path`, the
lead cwd, the main working tree and every activation checkout under
`state_dir` were reported `untracked`/`eligible` (or, after the
INFRA-432 fold, `held` with a `live_process` obligation whose `detail`
prescribes `kill <pids>` — for the operator's own shells).

**The fix is one predicate, not two.** `_path_forms` and
`_untracked_sweep_excluded` MOVED from `cli.py` into `worktrees.py`;
`cli.py` now imports them. `_untracked_sweep_excluded` returns the
excluding rule's NAME (`repo_path` / `lead_cwd` / `main_worktree` /
`state_dir`) or `None` instead of a bool, so the sweep filters on
`... is None` and the report labels rows with the same answer. A new
`protected_worktree_paths(repo_path=, lead_cwd=, main_worktree=,
state_dir=)` resolves the four exclusions once into a frozen
`ProtectedPaths`; both call sites build it from the same project fields.
`tests/test_worktrees.py::test_the_report_and_the_sweep_ask_the_one_exclusion_predicate`
asserts `cli._untracked_sweep_excluded is worktrees._untracked_sweep_excluded`
and that every row's `protected_reason` equals what that function
returns for its path, so a second spelling cannot appear later.

**The row.** `report_remaining` takes `protected: ProtectedPaths | None`.
A protected path SHORT-CIRCUITS before any obligation is resolved:
`state='protected'` (untracked) or the lease state (leased),
`status='protected'`, `protected_reason=<rule>`, `obligations=[]`.
Nothing is read from the process registry, the OS process table or the
packet rows for such a row, so it can never carry a `kill` instruction.
The batch process listing is now LAZY (`scan_once`), so a report whose
every row is protected walks the process table zero times
(`::test_a_report_of_only_protected_paths_lists_no_process_at_all`).
`protected_reason` is a new key on EVERY row (`None` when nothing
protects it); the two exact-dict assertions in
`::test_report_remaining_names_the_owning_obligation_or_eligibility`
were extended with it, not relaxed.

`cli._classify_worktree_kind` returns `protected` ahead of
`issue`/`child`/`scratch`, and `_worktree_cleanup_command` builds the
exclusion set from `project.repo_path`, `project.lead_cwd`,
`git worktree list`'s first entry and `settings.state_dir`.
`tests/test_cli.py::test_worktree_cleanup_report_shape_and_classification_through_cli_main`
now asserts `repo_root` is `kind='protected'`, `state='protected'`,
`status='protected'`, `protected_reason='repo_path'`,
`obligations == []` — not `scratch`/`eligible` — plus the two whole-report
invariants (nothing eligible is protected; no protected row carries a
`kill`).

**Live verification.** On a fresh READ-ONLY `.backup` of
`/Users/josystem/.local/share/hermes-orchestrator/state.db` (taken with
`sqlite3 'file:…?mode=ro' '.backup …'`; the live file was never opened
for writing, and the report call is pure read plus `git worktree list`),
38 registered worktrees, project `agent-orchestration`:

| `(state, status)` | before | after |
| --- | --- | --- |
| `('active', 'held')` | 25 | 25 |
| `('active', 'eligible')` | 1 | 1 |
| `('untracked', 'held')` | 6 | 3 |
| `('untracked', 'eligible')` | 6 | 1 |
| `('protected', 'protected')` | — | 8 |

Per-path transitions: `untracked/eligible -> protected(state_dir)` ×5,
`untracked/held -> protected(state_dir)` ×1,
`untracked/held -> protected(repo_path)` ×1 (`/Users/josystem/hermes-orchestrator`),
`untracked/held -> protected(lead_cwd)` ×1 (`/Users/josystem/hermes-orchestrator-live`),
and everything else unchanged. Every `state_dir/checkouts/` row is
protected with reason `state_dir`. Rows carrying a `kill <pids>` line:
6 before, 4 after — the two that disappeared are exactly the primary
checkout and the lead cwd; the four that remain are genuine issue and
scratch checkouts the sweep really would act on. The Reviewer's own
backup (90 rows, 68 `untracked eligible`, 43 `checkouts/`) was taken
before the Coordinator's 2026-09-21/22 hand cleanup; the distribution
is smaller now, the classification defect identical.

### 8.2 P2 — a lease whose directory is gone converges

**The fix.** `_reclaim_requested_one`'s `status_of`/`head_sha` failure
handler now asks `_checkout_absent(lease, path)`: the path exists
NEITHER on the filesystem (not a directory, not a file, not a dangling
symlink) NOR in `git worktree list` for the lease's own repository.
Both halves are required — a path git still registers is the ordinary
removal path's business, and a directory that exists while git forgot it
is a repair, not a settlement — and a `worktree_list` that itself fails
proves nothing and falls back to the old deferral.

When absent, `_settle_absent_checkout` records retention `None` (F4, so
the claim binds to THIS attempt's answer), claims through the existing
`claim_requested_cleanup` and converges through the existing
`_converge_removed` — the SAME receipt (`record_reclaimed` →
`worktree.reclaimed`) a crashed removal converges through, under the
same compare-and-set boundary. Nothing is removed: `_converge_removed`
only prunes and re-reads the registration.

**Deviation from the prescribed mechanism, and why.** The Reviewer's
text says "before `status_of`". The predicate and the outcome are
identical either way; the test is asked in the failure handler instead
because an unconditional `git worktree list` ahead of `status_of` adds
one git subprocess per lease per tick on the healthy path, and — in this
suite — appears in `FakeGit.commands`, which would have forced 12
pre-existing zero-write proofs (`assert fake_git.commands == []`) to be
weakened. Asking it where `status_of` already failed changes no
outcome, costs nothing on the healthy path, and leaves every existing
proof exactly as written. `status_of` on a path that is not there is
the only way this handler is reached for an unobligated lease.

**`claim_requested_cleanup` gained a third authorization.** `absent`
stands beside `retention` and `archived`: there is nothing to retain
evidence about and nothing to remove, so the claim authorizes only the
settlement of a row whose directory is already gone. The
`worktree.cleanup_claimed` payload carries `"absent"`, and the three
existing payload assertions were extended with `"absent": False` — the
new field's value is asserted, not ignored.

**The Sol-held question, answered.** `_converge_removed` has no writer
role of its own and never needs one: the obligation pass runs FIRST, so
a Sol-held lease whose directory vanished defers typed `sol_writer:sol`
and is never settled by this (Builder-side) custodian. The operation
that clears it is the Sol→fable writer return,
`ReviewService.reconcile_merged_leases`; only after it runs does the
lease become settleable here.
`::test_a_sol_held_lease_with_no_directory_defers_typed_and_is_not_settled`
proves both halves in one test. So of the four live pr2-reboot leases
with no directory, `1ALL-3359` (active, fable) settles on the next
sweep and `1ALL-2700`/`3024`/`3032` (sol-held) keep deferring
`sol_writer` until the writer return runs — which is the correct
refusal, not a new block.

**Reviewer repro, run on this tree** (copy at
`…/scratchpad/repro/missing_path.py`; the original was never edited):

```
requested: ('77818d3e81dd4aeebeea649929c73af6',)
attempt 1: {'reclaimed': [{'lease_id': '7781…', 'issue_id': 'ISSUE-1',
  'path': '…/infra386-dyvjwscd/wt-issue', 'head_sha': None,
  'retained_kind': None, 'retained_ref': None, 'archived': False,
  'absent': True}], 'deferred': [], 'archived': []}
attempt 2: {'reclaimed': [], 'deferred': [], 'archived': []}
lease row after: {'state': 'reclaimed', 'cleanup_attempts': 0,
  'cleanup_last_reason': None, 'cleanup_next_after': None}
report: [(False, 'untracked', True, 'eligible', None, [])]
```

Settled on attempt 1, zero deferrals, no backoff, attempt 2 a no-op.
(The one report row is the repro's own origin clone, reported without
an exclusion set — the documented `protected=None` behaviour.)

**Reconcile.** `_stage_worktrees` is deliberately unchanged. A
REQUESTED lease now settles in the custodian's sweep, so reconcile finds
nothing to report and admission stays open
(`tests/test_reconcile.py::test_a_requested_lease_whose_directory_is_gone_is_settled_before_reconcile`);
an UNREQUESTED active lease whose directory vanished is still
`lost_work_suspected`, still blocking
(`::test_an_unrequested_active_lease_with_no_directory_is_still_lost_work`).
Nothing asked for that checkout to be removed, so its disappearance is
still suspected lost work.

### 8.3 Review contract per changed operation

#### `report_remaining` (P1)

**Entry points.** `cli._worktree_cleanup_command` (`--report`) and
`cli._reclaim_untracked_worktrees` (scoped to already-filtered
candidates); `runtime.worktree_custodian` exposes it.

**State change.** NONE — pure read, as before. The only new work is the
in-memory exclusion test, and the process listing became lazy, so the
operation now reads strictly LESS than it did.

**Identity.** The path, in both its normalized-absolute and (when
resolvable) symlink-resolved spellings, matched against the same
`ProtectedPaths` the sweep filters with. A prefix match requires a
separator, so `/repo-lead-other` is not under `/repo-lead` and
`/state-other/checkouts/x` is not under `/state`.

**Retry and replay.** Idempotent by construction: a read with the same
inputs returns the same rows. `protected=None` reproduces the previous
classification exactly, which is what keeps every existing caller and
test honest.

**Refusal.** None — a report refuses nothing. The protected row IS the
refusal surface: it says which rule bars the path instead of inviting
an action on it.

**Cases tested.** Normal success ✅. *Duplicate/replay*, *stale input*,
*competing mutation*, *interrupted external action* — **skipped**: the
operation writes nothing and takes no revision to be stale against
(unchanged from §3.4).

#### `_reclaim_requested_one`, missing-path branch (P2)

**Entry.** Reached only from `reclaim_requested`, only after
`resolve_obligations` returned EMPTY, and only when `status_of`/
`head_sha` raised AND `_checkout_absent` is true.

**State change.** `record_retention(None)` → `claim_requested_cleanup(…,
absent=True)` (`worktree.cleanup_claimed`) → `_converge_removed`:
`git worktree prune`, re-read `git worktree list`, `record_reclaimed`
(`worktree.reclaimed`). Exactly the receipt the removed-path
convergence writes — two events, no third. No removal primitive is
invoked, no process is stopped, nothing is pushed, fetched or archived.

**Identity.** The lease row's own `lease_id` and `path`; the claim CAS
additionally binds `path`, `state IN ('active','checkpointed')`,
`cleanup_requested_at IS NOT NULL`, `retained_kind IS NULL AND
retained_ref IS NULL` and an unclaimed (or TTL-expired `checkpoint:`)
owner. The absence itself is the pair *(not in
`git worktree_list(repo_path)`, nothing at `path`)* — never inferred
from one half.

**Retry and replay.** The settled lease is no longer selected, so a
second sweep is a no-op with zero further events. A crash between the
claim and the convergence leaves a `reclaiming` lease the existing
`reconcile`/`_resume_cleanup` path already converges (its
`lease.path not in worktree_list` branch is the same
`_converge_removed`). A transient SQLite lock is retried inside the
same `_retry_locked` budget and otherwise reported `database_locked`
with the request intact.

**Refusal.** Typed deferrals only, never an exception into the caller:
any obligation (including `sol_writer`) refuses before this branch is
reached; an obligation committed after the snapshot refuses the claim
typed via F5; review custody refuses `review_custody_active`; a failed
prune releases the claim to the state it came from and defers
`git_unavailable:<Type>`; a path that came back between the check and
the prune releases and defers `path_reappeared`. `worktree_list`
failing is not evidence of absence and falls back to
`git_unavailable:<Type>`.

**Cases tested.** Normal success ✅ (settles on the first attempt, zero
deferrals, exact receipt, exact event total) · duplicate/replay ✅
(second sweep is a no-op; report shows it settled, not deferred) ·
stale input ✅ (`_checkout_absent` false because git still registers the
path → the old `git_unavailable` deferral, unchanged) · competing
mutation ✅ (the `sol_writer` obligation refuses ahead of the branch,
and the claim's F5 re-resolution refuses anything committed later) ·
follow-on lifecycle transition ✅ (reconcile reports nothing for the
settled lease and still reports `lost_work_suspected` for an
unrequested one). *Interrupted external action* — **skipped**: this
branch performs no external mutation; the only external call is the
repeat-safe `git worktree prune`.

### 8.4 Verification

One process at a time, from this worktree, `PYTHONPATH=src` with
`/Users/josystem/hermes-orchestrator/.venv/bin/python`.

| Target | Result |
| --- | --- |
| `tests/test_worktrees.py tests/test_worktree_relocation.py tests/test_reconcile.py tests/test_process_identity.py` | 368 passed |
| `tests/test_cli.py -k "worktree or reclaim or relocate or cleanup"` | 25 passed, 745 deselected |
| `tests/integration/test_worktree_cleanup.py tests/test_worktree_recovery.py` | 28 passed |
| `tests/test_runtime.py -k "worktree or cleanup or report"` | 4 passed, 128 deselected |
| `ruff check` on the five changed files | All checks passed |

No `ruff format` was run on any pre-existing file. The live database
was read only through a `mode=ro` `.backup` copy; no live worktree, the
configured live worktree root and no live process was touched.
