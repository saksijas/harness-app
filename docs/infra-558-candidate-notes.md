# INFRA-558 candidate notes

Each INFRA-558 slice adds its own section here. Contract:
`docs/review-contract.md`.

## Part 4: a terminal issue's Reviewer-held lease becomes reclaimable

### Root cause (live evidence, read-only on `state.db`)

Two leases kept `writer_role = 'sol'` after their issues went `done`.
Every `worktree-cleanup` pass deferred them with `sol_writer:sol`:
1ALL-3546 13 times and INFRA-469 12 times, until both rows were set to
`reclaimed` by hand at 2026-09-25T05:11:12 (no `worktree.reclaimed`
event exists).

INFRA-531's `WorktreeLeases.return_reviewer_writers_in` is the step that
hands a done issue's Sol writer back. It runs on the Done write and on
every cleanup pass through `settle_done_issues`. It skips any lease that
a review "owns", meaning a review of the submitted sha whose state is
not in `_REVIEW_DEAD_STATES`. Two review states counted as owners even
though nothing would ever move them again:

- **1ALL-3546 (pr2-reboot, CircleCI policy).** Review `…85843b48…` is
  `merged` (merge `eb9c498b`). INFRA-531 relies on
  `ReviewService.settle_ci_outcomes` to return a CI-governed merged
  writer, but that only happens once the ledger lineage ends in
  `resolved`. The ledger row for `eb9c498b` is `corrected`
  (`successful_successor` → `b93f49f3`, then `6b4a8e26`), and the
  terminal merge `6b4a8e26` is another issue's (1ALL-3628), in state
  `failed`. `ci_repair_custody` for `eb9c498b` is `retired` ("no longer
  among the project's actionable CI failures"). A successful-successor
  edge never sends a failure back to this merge
  (`_originating_merge_sha` follows repair bindings only). So this
  lease had no remaining CI duty, but its writer was held until an
  unrelated merge turned green.
- **INFRA-469 (agent-orchestration).** Review `…e53617b9…` stayed in
  `reconciliation_required`. The operator completed the issue
  (`issue.completed`: the sha merged as PR #430 under INFRA-532). That
  hold belongs to `merge-reconcile --resolve` / `integration-reconcile`.
  Neither writes the checkout, and neither runs for a done issue.
  `reconciliation_required` is also non-terminal for the cleanup
  `review_open` obligation, so returning the writer alone would still
  have deferred the lease with `review_open:<id>`.

INFRA-386 queued the cleanup request correctly (`worktree.cleanup_requested`
`issue.done` / `issue.completed`). The deferral came from INFRA-531's
ownership predicate, which was too broad, not from the queue.

### Changed operation 1: `WorktreeLeases.return_reviewer_writers_in`

- **Entry points:** the same ones as before, with no new command.
  - `queue.settle_terminal_issue_in` on the Done write:
    `QueueService.complete` and the DONE branch of `_apply_transition`
    (merge settlement, acceptance, Linear reconcile).
  - Every cleanup pass through `WorktreeCustodian.reclaim_requested` →
    `settle_done_issues`. That covers the `worktree-cleanup` CLI, the
    daemon maintenance tick and the `request_cleanup` command. Existing
    stuck leases therefore converge on the next pass.
- **State change:** unchanged in form. It is one `transfer_writer_in`
  compare-and-set from Sol to Builder that clears
  `submitted_candidate_sha`, with one `worktree.writer_transferred`
  event, on the caller's transaction. What changed is which reviews
  count as owners:
  - A `merged` review whose own `ci_merge_ledger` row
    (`project_key`, `merge_sha`) is `resolved`, or is `corrected` with
    `correction_json.kind = 'successful_successor'`, no longer owns the
    lease. The `corrected` arm is the fix. The `l.state = 'resolved'` arm
    is only a timing shortcut: `settle_ci_outcomes` returns that writer
    by itself on its next pass, and this saves the wait. The `kind`
    literal must match `ci_window._binding_successor`; a comment at the
    SQL says so.
  - A `reconciliation_required` review no longer owns the lease
    (`_REVIEW_TERMINAL_ISSUE_RELEASED_STATES`).
  - These still own the lease: a `merged` review whose ledger row is
    missing, `unresolved`, `failed`, `corrected` by a
    `reviewer_ci_repair` or Fable-rework binding, or unparseable; live
    `ci_repair_custody`; a pending `ci_repair_wakes`; and review custody.
- **Identity checks:** the lease row is matched by `(project_key,
  issue_id)` and a Reviewer writer. The review is matched
  by the exact `(project_key, issue_id, reviewed_sha =
  submitted_candidate_sha)`. The ledger row is matched by the exact
  `(project_key, merge_sha = reviews.merge_sha)`. CI custody and wakes
  are matched by the exact lease branch. The transfer compare-and-set
  fences on `writer_role`, `writer_ref` and `writer_generation`. The
  settle re-proves the issue is terminal on its own transaction before
  any write (`TerminalIssueNotSettleable` otherwise).
- **Replay:** the writer is already Builder, so the lease no longer
  matches the Reviewer-writer select. Zero writes (test: the replay
  `worktree-cleanup` adds no transfer and no event for the lease).
- **Crash:** the return commits atomically with the settle's other
  writes, or not at all. A crash before commit leaves Sol, and the next
  cleanup pass re-selects the issue (a done issue with a Reviewer-held
  lease is a `settle_done_issues` candidate) and returns it then.
- **Competing mutation:**
  - A reopen that commits first makes the issue non-done, so
    `settle_done_issues` never selects it and the settle refuses it.
  - A CI repair custody bound first keeps ownership (test), and so does
    a pending CI repair wake on the branch (test).
  - A concurrent writer transfer loses or wins at the generation
    compare-and-set. A `CleanupBlocked` refusal skips the lease, and a
    later pass retries it.
  - `settle_ci_outcomes` running after the early return still writes
    the `review.settled` receipt: `_ci_settlement_still_owed_in` stays
    true while `receipt_missing` is true, and
    `_return_merged_writer_to_fable_in` returns `False` for a lease that
    is already Builder or gone.
  - A later `merge-reconcile --resolve` of the
    `reconciliation_required` review tolerates the lease being Builder
    or reclaimed. It also tolerates the lease being Reviewer-held at a
    different, newer sha. That happens when the issue is reopened and
    resubmitted after this release: nothing refuses a resubmission while
    an older `reconciliation_required` review exists (only the next
    verdict is refused, in `record_verdict_in`). Before this commit,
    `_return_merged_writer_to_fable_in` raised "lease … does not match
    merged candidate" there, and the post-merge projection failed soft
    on every pass. It now returns `False` (no write) when the issue's
    lease journal (`worktree.writer_transferred` /
    `worktree.submitted_candidate_advanced` events) shows a lease held
    the reviewed sha and was later handed back to the Builder
    (`ReviewService._lease_released_candidate_in`). The proof reads
    every lease of the same `(project_key, issue_id)`, reclaimed ones
    included, in global journal order (Merger correction 1b6bfb08): the
    release may have reclaimed the old lease before the reopened issue
    registered a new one, and the new lease's own journal never held the
    reviewed sha. The candidate sha must still equal the review's
    `reviewed_sha`. Without that journal proof, a mismatched Reviewer
    hold still raises exactly as before (test:
    `tests/test_merge_resolve.py`, all three shapes).
- **Refusal:** an owned lease is skipped with zero writes. The cleanup
  pass keeps deferring it with `sol_writer:<spelling>` (test,
  parametrized over `failed`, `unresolved`, `reviewer_ci_repair`, a
  Fable-rework binding with no `kind`, and unparseable JSON).

### Changed operation 2: cleanup obligation `review_open` (`OBLIGATION_QUERIES`)

- **Entry points:** `WorktreeCustodian.resolve_obligations`, which
  covers the `worktree-cleanup` pass, its `--report`, and
  `claim_requested_cleanup`'s re-check under the claim.
- **State change:** none, because this is a read. A
  `reconciliation_required` review of an issue whose `admitted_issues`
  row is `done` no longer yields `review_open:<review id>`. On a
  non-done issue it still holds.
- **Identity:** the review is matched by the lease's `(project_key,
  issue_id)`. The `done` check is the `_ISSUE_NOT_DONE` clause INFRA-531
  uses for `wake_pending` and `correction_pending`, and it matches the
  `admitted_issues` row on `issue_id` only, not on `project_key`.
  `issue_id` is that table's primary key, so at most one row matches,
  but the clause does not check that the row belongs to the lease's
  project. It is the same scope those obligations already accept.
- **Replay, crash, refusal:** read-only. A reopened issue makes the
  obligation hold again (bystander test).

### Tests

`tests/test_infra_558_terminal_lease_reclaim.py` has 10 tests. They drive
the real `worktree-cleanup` CLI (`cli.main`) against a real git checkout.
Terminal transitions go through `QueueService.transition(DONE)` and
`QueueService.complete`, and every issue, lease and worktree id is
distinct:

- **1ALL-3546 shape:** the first pass defers `sol_writer`. After the
  ledger corrects through a successful successor, the next pass returns
  the writer and reclaims the lease. A replay writes nothing for the
  lease.
- **Resolved ledger arm:** a done issue's merged review whose own
  merge's `ci_merge_ledger` row is `resolved`. One pass returns the
  writer and reclaims the lease; the replay writes no transfer.
- **INFRA-469 shape:** the completion returns the writer, and one pass
  reclaims the lease with no `review_open` deferral. The replay is a
  no-op.
- **Non-terminal bystander** (same shape, `in_development`, cleanup
  requested): its writer, candidate sha and checkout are unchanged in
  both tests above.
- **Refusal** (5 cases): the merged review is still under its own CI.
- **Competing owners:** live CI repair custody on the branch keeps the
  writer, and so does a pending CI repair wake on the branch.

`tests/test_merge_resolve.py` adds 3 tests through the real
`merge-reconcile --resolve` CLI:

- **Reopened and resubmitted:** the lease journal shows the hold at the
  reviewed sha, its return to the Builder, then a new hold at a newer
  sha. Resolve settles the merge, runs the post-merge projection, and
  leaves the newer hold unchanged. The replay writes nothing. This test
  fails without the `reviews.py` change: the projection never journals
  its after-merge effect.
- **Old lease reclaimed:** the hold at the reviewed sha and its return
  are on a lease that was then checkpointed, claimed and reclaimed
  through the lease API; a NEW lease of the same issue holds the newer
  sha. Resolve runs the post-merge projection and leaves both leases
  unchanged; the replay writes nothing. It fails when the proof reads
  only the live lease's journal. The reclaim runs before the review's
  wake is staged, because that wake's review-custody fence refuses a
  cleanup claim; the proof reads the lease journal only.
- **Unexplained hold:** a Reviewer hold at another sha with no journal
  proof still refuses the writer return. The merge is recorded, but the
  projection stays owed and the lease is unchanged.

Both shape tests fail on `origin/main` 1b227186. The refusal and
competing tests pass on both, which confirms the fix does not loosen
them.

### Caveats

- `tests/test_terminal_issue_settle.py::test_a_done_write_hands_a_sol_writer_back`
  (2 parametrizations) and
  `tests/test_cli.py::test_ci_repair_merged_recovers_the_escalated_founder_through_custody`
  already fail on base 1b227186. The first expects the writer spelling
  `fable` where the code now stores `builder`. None of these failures
  come from this change.
- Other review states on a done issue (`approved`, `blocked`,
  `corrections_required`) still own the writer. There is no live
  evidence that they get stuck, so they are left alone.
- Resolving an old merge on a reopened issue still runs the ordinary
  post-merge projection, so the queue moves the issue to `done` even
  though a newer candidate is under review. That is the existing
  behaviour for a superseded review whose merge landed
  (`test_a_superseded_review_converges_its_landed_merge_through_resolve`);
  this commit does not change it.
- A merged review settled early this way still has its `review.settled`
  receipt written by `settle_ci_outcomes` when its lineage resolves, as
  before. Only the lease no longer waits for that.

## Parts 1 and 2: CLI-only checkouts and artifact dirs

- `artifact-dir <issue-or-project>` creates (idempotently) and prints
  `<worktree_root>/../artifacts/<project>/<name>` (a sibling of the
  worktrees root, like `scratch`). There is no new config key;
  the root is a computed `ProjectConfig.artifact_root`.
- `prompts/claude-lead.md` names `target-issue`, `scratch-worktree add` and
  `artifact-dir` as the only ways to create checkouts and working dirs.
- `checkout-guard` is a PreToolUse:Bash hook installed by `hooks install`
  next to the review gate. It refuses `git worktree add`, `git clone` and
  `mkdir` whose target is outside `~/Work/harness/`, `$TMPDIR`, the Claude
  scratchpad, or a managed layout root (`managed_roots.managed_layout_roots`,
  below), and names the CLI command to use. Configured checkouts are
  allowed so the lead checkouts that part 5 has not yet relocated keep
  working.
- Pre-submission critique of correction 1b6bfb08, changed operations:
  - **M1, roots.** `managed_layout_roots` never adds the legacy
    issue-worktree root (`repo_path.parent`, which is `~` or `~/Work` on
    this host), and it drops any candidate that is `$HOME`, an ancestor of
    `$HOME`, or the parent directory of a project's `repo_path`/`lead_cwd`
    outside the harness layout. A legacy lane
    (`~/<repo>-issue-<ID>`) is in layout only while a LIVE
    `worktree_leases` row (`active`/`checkpointed`/`reclaiming`) holds
    it. The guard reads those rows from `state_dir/state.db`, opened
    `mode=ro` (`read_live_lease_paths`); a missing db means no leases.
    So `mkdir -p ~/Work/golden-corpus2`,
    `git worktree add ~/hermes-orchestrator-issue-INFRA-999` and a bare
    `git clone <url>` from `~` are refused, while a leased lane stays
    writable.
  - **S1-S3, one splitter.** The Ponytail gate's quote-aware scanner
    (logical lines, `$(...)`/backquote substitutions, heredoc bodies)
    and its operator rule moved to `shell_words.py` unchanged, and
    `codex_ponytail_guard` imports them back under their old names.
    `shell_words.command_segments` builds on them, and it is the
    checkout guard's only splitter. Newlines (also glued to `;`, `&&`,
    `|`), pipes, `&`, subshell parens, brace groups and substitution
    bodies all split commands. Heredoc bodies are data (S2), so writing a
    script that contains `mkdir /opt/y` is allowed.
  - **S7, fail-open.** The guard allows the command when the command
    cannot be scanned, when `projects.yaml` cannot load, or when the
    lease db cannot be read. Before, a config-load failure shrank the
    roots to the built-ins, which refused `mkdir` in every lead
    checkout.

## Part 3: daily stray report (report only)

`stray-report` (on demand, read-only, never opens the db for write)
and `_daemon_stray_report_tick` (the daemon's per-tick production
entry point) both call `stray_report.build_stray_report`, which lists
managed-repo worktrees outside every harness-managed root, unknown
top-level dirs under `~/` and `~/Work`, and active leases on terminal
issues. It never deletes, moves or reclaims anything.

Correction 1b6bfb08 packets 5-7 closed three gaps a review of the live
host found:

- **Delivery (packet 5).** The report used to reach only the daemon's
  own stderr. It is now delivered through the SAME operator/Coordinator
  decision inbox `identity_notice.py` (INFRA-406 S3) and
  `stored_login_drift.py` (INFRA-456) already use for a daemon-raised,
  informational-only notice: one `operator_decisions` row per day,
  category `stray_report` -- non-gating and laneless (see
  `operator_decisions.NON_GATING_DECISION_CATEGORIES` /
  `LANELESS_DECISION_CATEGORIES`), so it can never hold dispatch,
  candidate submit or a launch. (`coordinator_actions.py` and
  `control_operations.py` were considered and ruled out: the first ties
  a notification to one piece of work's lane, the second is a versioned
  lifecycle channel addressed to one waiting lead -- neither fits a
  report about the runtime's own layout.) The daily cadence is
  durable rather than in-memory, and the critique's S4-S6 and M2 changed
  it:
  - A tick is due once per UTC calendar date, not after an interval.
    The gate is `state_dir/stray-report/emissions.jsonl`, and its last
    `at` is read by `token_cost._last_snapshot_at` (the reader
    `token_cost_tick` uses), so the gate survives a daemon restart.
  - Every due tick appends one line (`at`, the three counts,
    `decision_id`). A clean day included, so a clean day scans once,
    not on every daemon tick. An empty report raises no notice.
  - A due tick withdraws every still-pending `stray_report` notice from
    an earlier day through `OperatorDecisions.withdraw_request`
    (status `rejected`, actor `harness`, answer "superseded by the
    stray report of <day>"). The inbox therefore holds at most one
    pending stray report.
  - `OperatorDecisions` receives the tick's injected clock, so a
    notice's `recorded_at` is the tick time and no test depends on the
    wall clock. The `request_key` is `stray_report:<UTC date>`.
- **False positives (packet 6).** `settings.state_dir` is now passed
  through to the untracked-worktree exclusion predicate (it used to be
  `None`), and both the worktree section and the top-level-directory
  section ask one new shared helper,
  `hermes_orchestrator.managed_roots.managed_layout_roots`/`in_layout`,
  what "in layout" means -- the SAME helper `checkout_guard` asks, so
  the guard (what an agent may create) and this report (what looks
  abandoned) cannot disagree. That helper covers the shared harness
  layout root, every project's `repo_path`, `lead_cwd`,
  `project_worktree_root`, `scratch_worktree_root`, `review_lane_cwd`
  and `artifact_root`, every path a live lease holds, plus `state_dir`
  itself. It never covers `~`, `~/Work` or any other `repo_path.parent`
  (critique M1): an unleased `~/<repo>-issue-<ID>` is reported, and a
  leased one is not. So an activation checkout under
  `state_dir/checkouts/<sha>` or a scratch worktree is never flagged.
  Dotdirs (`.claude`, `.aws`, `.ssh`, ...) are now skipped as a class
  rather than enumerated on the static allowlist, which stays a small,
  documented set of ordinary account furniture (`Library`, `Desktop`,
  `Documents`, `Downloads`, `Movies`, `Music`, `Pictures`, `Public`,
  `Applications`). The harness's own layout root (`~/Work/harness`) is
  always allowed under `work_root`, unconditionally -- not only when a
  caller happens to pass `extra_allowed_dirs`.
- **Test proof (packet 7).** The suite now drives the real entry
  points instead of calling `build_stray_report` directly: the
  `stray-report` CLI command through `cli.main`
  (`tests/test_infra_558_stray_report_cli.py`) against a MIGRATED
  disposable state db (`Database.open`, real migrations -- never a
  hand-written `CREATE TABLE`) and a production-shaped fixture home
  (`repo_path` at `~/hermes-orchestrator` with its lead checkout
  beside it, a second project at `~/Work/jo-loans`, dotdirs, `Library`,
  `~/Work/harness`, real git worktrees under `state_dir/checkouts/<sha>`
  and the scratch/issue-lane roots, a leased legacy lane
  `~/hermes-orchestrator-issue-INFRA-9` on a non-terminal issue, plus
  the four named strays from the live-host evidence and a done issue's
  still-active lease); the report lists exactly those five findings
  and nothing else, and the on-demand path writes nothing. Daemon-tick
  tests (`tests/test_stray_report.py`) drive `stray_report_tick` and
  `_daemon_stray_report_tick` directly across a simulated restart (a
  fresh `Database` instance against the same on-disk file) and a
  simulated day boundary with an injected clock: one delivery per UTC
  date across a restart, 00:05 D / 23:50 D / 00:05 D+1, yesterday's
  pending notice withdrawn, and a clean day recording one marker line
  and no notice.
- **Live caveat.** On this host `~/hermes-orchestrator-issue-INFRA-379`
  and `~/Work/jo-loans-issue-1ALL-3025` are held by live leases on
  non-terminal issues (queued and in_development). Under the lease rule
  above, the live report does not list them. It will list them once
  those leases end or their issues reach a terminal state (section
  (c)).

## Part 5: relocation (operator action, not in this candidate)

Relocating `/Users/josystem/hermes-orchestrator-live`,
`/Users/josystem/Work/jo-loans-pr2-reboot` and the issue-worktree parent
clone `~/hermes-orchestrator` under `~/Work/harness/` is a seat-boundary
operation via `worktree-relocate` plus a projects.yaml update. It moves live
lead checkouts, so it is left to the operator/Coordinator after this merges;
`stray-report` then confirms no managed checkout remains outside.
