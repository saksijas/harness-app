# INFRA-550 candidate notes: a merged PR's own checks count after the merge

## Problem

jo-loans (`pr2-reboot`, branch `polysizer-refactor-2`) runs its real tests
(`ci.yml`: Checks, Type Check, FTS Integration Tests, Lender Portal
Browser Suite) only `on: pull_request`. After a merge, the only workflows on the
branch are CircleCI preview deployments. So the CI ledger resolved merges
as "no workflow failed" / "all workflows succeeded", and each newer
integration head "superseded" an older failure without passing the
failing check. Integration Tests and the Browser Suite had failed on every
one of those PRs, and no repair was dispatched.

## What changed

1. **New opt-in CI authority `github_pull_request`**
   (`config.ProjectConfig.ci_authorities`, `ci_window._KNOWN_AUTHORITIES`).
   It reads the merged PR's own check runs on the PR's head sha. That is
   the ledger's existing `candidate_sha`, the exact head GitHub merged. It
   goes through the existing authority loop, so failure recording, failure
   groups, `pending_authorities`, observation-failure diagnostics and the
   CI repair path are all reused unchanged. `CiWindow._provider_sha` picks
   the commit per authority: `candidate_sha` for `github_pull_request`, and
   the merge sha for every other authority. It is used in the three places
   that read an authority: `_reconcile`, `recheck_stopped_failure` and
   `read_late_failures`.
2. **`GitHubPullRequestChecksAdapter`** (`github.py`) is a subclass of the
   existing `GitHubActionsStatusAdapter`. It uses the same client, the
   same page bound, the same rerun deduplication and the same
   classification. It adds one filter:
   - Only runs from the GitHub Actions app (`app.slug == "github-actions"`)
     count. Other apps' runs on the PR head, such as the CircleCI previews,
     belong to their own authority.
   - A run whose name the project declared in `ci_non_blocking_workflows`
     never counts. This is the INFRA-509 Mission Control rule, reused.

   `GitHubActionsStatusAdapter` gained `check_outcomes(repo, sha)`, which
   returns `(name, raw result)` for each counted run: the run's own
   conclusion when it completed, else its status. Its `check()` behaves
   exactly as before, including treating `skipped` and `neutral` as
   passing at the commit level. The deduplication code moved into a
   module-level helper unchanged.
3. **Supersede gate** (`CiWindow._newer_head_passes_failed_checks`, called
   from `_supersede_failure_with_newer_head`). A newer unresolved head
   supersedes the oldest failed row only when every failing GitHub check
   that failure recorded passes on the newer head. A failed check is a
   `(authority, job)` pair from the stored `failure_signature` of each
   failure group; `job` is the check name with any matrix suffix removed
   (`ci_failure_groups.check_job_name`). Only a raw `success`
   conclusion is a pass. Missing, pending, failing, `skipped` or
   `neutral` on the newer head is not: jo-loans' FTS Integration Tests
   has `needs: [checks, lint, typecheck]`, so it is skipped whenever an
   upstream job fails, and a skipped job proves nothing.

   **Coverage proof (correction ce026a94 packet 3).** Passing checks are
   not enough: the newer head's tested commit must also contain the
   failed merge. A `pull_request` run tests `refs/pull/N/merge` against
   the base as it was when the run started, and `merge.py` does not
   require the PR to be up to date. So a Reviewer repair whose checks
   ran before merge B landed never tested B's code. The rule chosen is
   the ancestor rule: after the checks pass, the port's
   `includes_commit(repo, failed_merge_sha, tested_sha)` makes one
   GitHub compare read (`GET /repos/{repo}/compare/{failed}...{tested}`).
   The tested commit is the PR head (`candidate_sha`) for
   `github_pull_request` and the merge sha for `github_actions`. Status
   `ahead` or `identical` means it contains the failed merge; `behind`
   or `diverged` means it does not. Anything else is a `GitHubError`,
   which is journaled and never counts as a pass. The timestamp rule
   (check runs started after the failed merge's `merged_at`) was
   rejected: a GitHub re-run keeps the original event's `GITHUB_SHA`,
   so a run that starts later can still test the old merge ref.

   When a head is not proven, it is skipped and the next older eligible
   head is tried (packet 5): a stuck or red newest head no longer blocks
   an older head that is proven. With no proven head, the failure is
   carried forward: the row stays `failed`, keeps blocking intake, and
   is registered and delivered as a CI repair by the existing
   `CiSettlementTick`.

   When a failure has named-check evidence, a head proven as above may
   supersede it even if that head is already bound to another failure (a
   `reviewer_ci_repair` or `successful_successor` binding). This covers
   two red merges A and B that share the window: a Reviewer repair C
   bound to A, re-run on a head that contains B, also fixes B. An
   unproven head never waives INFRA-249's double-booking guard: it does
   not supersede at all. The guard still applies unchanged to failures
   without named-check evidence (CircleCI, older packets).

   The supersede is also tried once more in the same `_reconcile` pass
   right after a failure with named-check evidence is recorded, so B is
   superseded by C before the tick registers a repair for it: exactly
   one repair is routed. That second call names the just-recorded
   `merge_sha` and selects exactly that failed row (packet 4); it never
   re-evaluates an older failure carried forward. Failures without that
   evidence keep their next-boundary supersede, as before.
4. **Wiring** (`merge_flow.py`): the adapter is composed only when some
   project declares `github_pull_request`. It uses the same GitHub
   credential and transport as `github_actions`, plus a map of
   non-blocking check names keyed by `owner/repo`. Several projects can
   share one repository (the three harness projects do), so the map
   merges the names of every project on that repository that declares
   `github_pull_request`; a project that does not declare it contributes
   nothing. The port only receives the repository slug, so names are not
   separated per project on a shared repository. Both GitHub ports now
   list `check_outcomes` and `includes_commit` in their
   `DeferredCollaborator` surface.
5. **Rows that cannot clear stay stuck no longer (correction ce026a94
   packet 5).** In `GitHubPullRequestChecksAdapter` only:
   - A merged PR with zero counted GitHub Actions runs, and no run
     ignored for a stale `head_sha`, is `success` (`no GitHub Actions
     check runs for <sha>`). There is nothing for this authority to
     observe; the other authorities (CircleCI) still judge the merge.
     Critic S3: the adapter returns this as `NoPullRequestCheckRuns` (a
     `CiCheck` subclass), and `CiWindow._graced` keeps it nonterminal
     until `PULL_REQUEST_NO_RUNS_GRACE` (15 minutes, a module constant in
     `ci_window.py`) has passed since the ledger row's `recorded_at`, so
     runs that GitHub has not created yet are not missed. The grace
     applies at all three read sites: `_reconcile`, the late-failure
     read and the stopped-failure re-read. A timestamp that cannot be
     parsed stays nonterminal.
     Runs from other apps and declared non-blocking runs are not counted,
     so a PR head carrying only those also resolves.
   - `action_required` is a failure. The PR is already merged, so a run
     still waiting on approval can never run for it. The row is recorded
     `failed` and routed to CI repair like any other failure.

   `GitHubActionsStatusAdapter` (the `github_actions` authority on the
   merge sha) is unchanged: zero runs is still pending there, because
   the branch's workflows may not have been queued yet.
6. **Repair lands first (correction ce026a94 packet 1).**
   `MergeFlow.record_ci_repair_merged` (the `ci-repair-merged` command)
   can now prove an origin failure the ledger never recorded. See the
   operation contract below.

No migration and no new table. The failing check identities are the
existing `failure_signature` entries in `ci_merge_ledger.packet_json`.

## Operation contract

### Merge resolution (`CiWindow._reconcile`)

- **Entry point:** the daemon's `CiSettlementTick.tick_project` calls
  `CiWindow.reconcile_at_intake`, or `reconcile_event` for the intake
  claim.
- **State change:** an `unresolved` row moves to `failed`, with the packet
  and failure groups, when any counted PR check failed. It moves to
  `resolved` only when every configured authority succeeded, including
  `github_pull_request`.
- **Identity:** the row's exact `merge_sha` is sent to CircleCI. The row's
  exact `candidate_sha` (the PR head) is sent to GitHub. Each run's own
  `head_sha` must equal the sha requested, or the run is ignored. No
  timestamp is used.
- **Replay:** once the row is `failed`, `stored_failure` short-circuits and
  the replay makes no provider read and writes nothing. The test proves
  the event count and ledger rows are identical after the replay.
- **Read error:** a `GitHubError` (non-200 status, malformed payload or
  page bound) is journaled once through `_record_observation_failure`
  (deduplicated) and the row stays `unresolved`, even when CircleCI is
  green.
- **Refusal:** `_reconcile` raises `ValueError` when a project declares
  `github_pull_request` but no port is configured. This mirrors the
  existing `github_actions` refusal.

### Supersede (`CiWindow._supersede_failure_with_newer_head`)

- **Entry point:** the start of every `_reconcile`, on the same tick.
- **Entry point (second call):** inside the same `_reconcile`, right
  after a failure with named-check evidence is recorded
  (`named_checks_only=True`; a no-op for failures without that evidence).
- **State change:** a `failed` row moves to `corrected` with
  `{"kind": "successful_successor", "merge_sha": <newer>}`. When the
  failure has named-check evidence, this happens only when every
  recorded failing GitHub check has a raw `success` conclusion on the
  newer head, and then even if that head is already bound to another
  failure. Otherwise there is no write.
- **Identity:** the failed row's exact `merge_sha` and its stored
  `(authority, job)` signatures. The newer head is read by the successor
  row's exact `candidate_sha` for `github_pull_request`, or by its
  `merge_sha` for `github_actions`, and compared by check name. The
  existing CAS `UPDATE ... WHERE state = 'failed'` and the claim guard are
  unchanged.
- **Replay:** a replay makes the same read and gets the same result.
  Carrying the failure forward writes nothing (the ledger snapshot is
  identical). After a supersede there is no failed row left to consider.
- **Read error:** it is journaled as the newer head's
  `ci_window.observation_failed` (provider `github_pull_request`, message
  naming the failed merge sha, deduplicated). The failed row is left
  untouched: an error is never counted as a pass.
- **Refusal:** if the port is missing or has no `check_outcomes`, the
  newer head does not supersede. A failure without named-check evidence
  never consumes a head already bound to another failure (INFRA-249).
- **Ownership:** each `_supersede_failed_item` CAS still raises
  `_OwnershipLost` when the claim is lost. The same-pass call widens the
  window in which that can happen within one tick; the tick fails the
  same way it already does for the first call, and the next tick retries.

### Supersede proof rule (correction ce026a94 packets 3 to 5)

- **Entry point:** both supersede calls above.
- **State change:** none of its own. A head is proven only when (a) every
  named failing check has a raw `success` on the head, and (b) the
  head's tested commit contains the failed merge
  (`includes_commit`, GitHub compare, status `ahead`/`identical`).
  Only a proven head reaches the existing `_supersede_failed_item` CAS.
- **Identity:** the compare read names the failed row's exact
  `merge_sha` as base and the successor's exact tested sha as head. The
  same-pass call selects the failed row by `project_key` and the
  just-recorded `merge_sha` with `state = 'failed'`; the boundary call
  still takes the oldest failed row.
- **Replay:** reads only. Carrying a failure forward writes nothing; the
  compare read is repeated on the next tick.
- **Read error:** a compare `GitHubError` is journaled as the successor's
  `ci_window.observation_failed` (provider `github_pull_request`,
  message naming both shas and the error, deduplicated) and the head is
  not proven.
- **Refusal:** a port without `includes_commit` never proves a head.
  Unproven heads are skipped and older eligible heads are tried
  (newest first, the unresolved window is at most 8 rows).

### Repair lands first (`MergeFlow.record_ci_repair_merged`)

- **Entry point:** `hermes-command ci-repair-merged` (CLI), which
  delegates to `MergeFlow.record_ci_repair_merged`.
- **State change:** before the transaction, and only when the origin row
  is `unresolved` or `resolved`, the project declares
  `github_pull_request` and the port is wired,
  `CiWindow.prove_origin_pr_checks_failed` re-reads the origin PR's own
  checks on its `candidate_sha`. Only an outcome of `failure` returns a
  proof, which carries the ordinary failure packet and failure groups
  (`_failure_packet`, `_failure_group_fields`, plus
  `pending_authorities` when the prior state was `unresolved`). Inside
  the existing transaction, on the `failed_wake` path,
  `CiWindow.record_origin_failure_in` performs a CAS from the proven
  prior state to `failed` with that packet and appends one
  `ci_window.origin_failure_recorded` event. The existing
  `bind_reviewer_repair_in` then binds the corrective merge
  (`reviewer_ci_repair`) in the same transaction. No wake is required
  for an origin recorded this way, because none was ever registered.
  The receipt and the CLI payload report `origin_failure_recorded: true`.
  No second ledger: the row, packet shape and binding are the existing
  ones.
- **Identity:** the origin row's exact `(project_key, merge_sha)` and its
  exact `candidate_sha` (PR head); each run's `head_sha` must match.
  The corrective merge is proven exactly as before
  (`prove_reviewer_repair_merge`).
- **Replay:** the origin is then `corrected`, so the proof reads nothing,
  and the existing top-of-transaction replay check returns the receipt
  with zero writes (`origin_failure_recorded: false`).
- **Recovery:** if a concurrent tick moves the row first, the CAS records
  nothing and the ordinary checks decide from committed state: a row the
  tick recorded `failed` needs its wake, as before.
- **Refusal:** passing, pending or unreadable origin checks give no
  proof; nothing is written (not even a diagnostic) and the command
  refuses `stale_origin_ledger_state` exactly as before.

### Repair routing (`CiSettlementTick.tick_project`)

Unchanged. Every `failed` row is registered once as a CI repair wake:
Reviewer fix when bounded, else Builder. The existing idempotency on
`(project_key, merge_sha)` covers replay.

## Tests

`tests/test_ci_window_pull_request_checks.py` drives the real
`CiSettlementTick` over the real migrated database from `Acceptance`. It
uses the real adapter and client over a scripted GitHub transport with
check-run payloads shaped like GitHub's: distinct merge and head shas, run
ids, suites and apps. The file covers:

- PR checks fail while the branch is green: the failure is recorded on the
  PR head (not the merge sha), a repair is registered, and a replayed tick
  writes nothing.
- The newer head passes the same checks: the older failure is superseded
  and the newer head resolves.
- The newer head still fails the check, is still running it, has a
  cancelled matrix leg, or reports it `neutral`: the older failure is
  not superseded, stays byte for byte unchanged, is still routed, and a
  replay writes nothing.
- The newer head's stored failing checks are `skipped` because an
  upstream job (Checks) failed: no supersede.
- Two red merges share the window; a Reviewer repair bound (through the
  real `bind_reviewer_repair_in`) to the first also passes the checks:
  the second is superseded by the repair in the same pass that records
  its failure, and exactly one repair is ever registered.
- A failure without named-check evidence (a CircleCI branch failure)
  never consumes a repair bound to another failure.
- A GitHub read error during supersede: a diagnostic is journaled, there
  is no supersede, and a repeat journals nothing new.
- A GitHub read error during resolution: the merge stays unresolved and
  the observation error is reported.
- Preview failures stay non-blocking: the two jo-loans GitHub Actions
  preview jobs (`Destroy Preview Environments`, `Auto-Approve
  Previews`) declared non-blocking, and the CircleCI Mission Control app
  run. The merge resolves and no repair is registered.
- An adapter unit test: only GitHub Actions runs that are not declared
  non-blocking count.
- The production composition through `build_merge_flow`: the built
  window carries the adapter, composed lazily on first use; the
  non-blocking names of projects sharing the repository are merged; a
  project not declaring the authority contributes none.
- `tests/test_config.py`: `ci_authorities: [circleci,
  github_pull_request]` parses.

Added for correction ce026a94 (same file, same entry point):

- Packet 3: repair C is bound to A and its checks pass, but its head does
  not contain B (compare `diverged`, `behind`, or a 502 read error). B
  is not superseded, stays `failed` and is routed to its own repair; the
  read error is journaled; a replay writes nothing. When C is re-run on
  a head that contains B (compare `ahead`), B is superseded by C and
  only A's repair is registered.
- Packet 4: an older A' is recorded failed (Type Check) by a competing
  reconciliation while this pass reads B; this pass then records B (FTS
  Integration Tests). The newest head C fails Type Check but passes B's
  check and contains B: B is superseded in the same pass and exactly one
  repair (A''s) is registered.
- Packet 5: a merged PR with no runs, or with only uncounted runs,
  resolves once the grace has passed (it is still unresolved at 0 and at
  grace minus one second, in `tests/test_ci_window_pull_request_checks.py`); `action_required` is recorded `failed` and routed to repair;
  a stuck newest head (Type Check still running) does not block an older
  head that passes and contains the failed merge.

`tests/test_ci_repair_merged_pr_checks.py` (packet 1) drives
`MergeFlow.record_ci_repair_merged` over a real migrated database with
the real adapter:
- Origin `unresolved`, and separately `resolved` under the old rule, with
  failed PR checks: the call succeeds on the `failed_wake` path, the
  origin ends `corrected` with the `reviewer_ci_repair` binding and the
  Type Check failure packet, one `ci_window.origin_failure_recorded`
  event is written, and the replay writes nothing and makes no GitHub
  read.
- Origin checks passing (`unresolved` and `resolved`), still running, or
  unreadable: refuses `stale_origin_ledger_state` with zero writes.

More mutation checks: forcing `includes_commit` to pass fails the packet
3 "not superseded" cases and the packet 4 case; dropping the
`failed_merge_sha` selection fails the packet 4 case.

Mutation checks:
- With the gate forced to `True`, the "not superseded" cases and the
  supersede read-error case fail.
- Counting `skipped`/`neutral` as a pass fails the skipped and neutral
  cases.
- Removing the same-pass supersede, or keeping INFRA-249's guard for
  failures with evidence, fails the two-red-merges case.
- Dropping the guard entirely fails the no-evidence double-booking case.

## Skipped cases and why

- **CircleCI failures keep the pre-INFRA-550 supersede rule.** The
  CircleCI adapter cannot answer "did job X pass on sha Y". A newer
  branch head is still judged by its own CircleCI reconciliation, which
  runs on the branch, so a persistent CircleCI failure is recorded again
  on the newer head. A mixed failure checks only its GitHub signatures.
- **Only failing check names are compared, not branch protection's
  required-check list.** Reading branch protection would be a second
  GitHub surface. Every GitHub Actions check on the PR head counts,
  except declared non-blocking names.
- **Signatures a Builder merged away.** After a Builder regroup merges
  groups (INFRA-384 S4), only the first member's `failure_signature`
  survives on the merged group. A check that exists only in a merged-away
  member is not compared. Similarly, if an evidence line is truncated
  enough that it no longer parses as a check line, its signature falls
  back to the normalized reason and never matches. That fails closed:
  the failure is never superseded.
- **No PR check runs, and `action_required`** (correction ce026a94
  packet 5). A merged PR with zero counted GitHub Actions runs (a
  `paths-ignore` or `[skip ci]` PR) now resolves under this authority,
  and `action_required` is a failure routed to repair, so neither holds
  an unresolved slot. Residual risk: a PR merged before its workflows
  were even queued would read zero runs and resolve. This candidate
  does not check whether the merge path prevents that. Runs ignored for
  a stale `head_sha` still keep the row pending, because they show that
  runs exist.
- **The ancestor rule is conservative for PR heads.** A PR head contains
  the failed merge only when the branch was updated from base after
  that merge. A repair that GitHub tested on a fresh
  `refs/pull/N/merge` without updating its branch does not prove it,
  so the failure is carried forward and routed to repair. That fails
  closed.
- **Cost of supersede.** An unproven head no longer stops the search, so
  one tick may read the check runs, and after a pass one compare, for
  each unresolved head newer than the failure (at most 8).
- **A `resolved`-to-`failed` flip in `ci-repair-merged`** records the
  ledger truth, but it does not reopen a review that already settled
  on the old green result. The repair binding is what closes it.
- **`github_actions` projects' supersede gate is now stricter too.** A
  failure recorded under `github_actions` now needs its named checks to
  pass on the newer head's merge sha, with a raw `success`. No live
  project declares `github_actions`, so nothing changes in production
  today.
- **Cost:** while a failure is carried forward, each tick makes one
  check-runs read per GitHub authority for the newest eligible head. The
  read is bounded by `GitHubActionsClient.max_pages`.
- **`ci_non_blocking_workflows` is matched by exact check name** on the
  PR head. For GitHub Actions that is the job's `name:`, not the
  workflow's. The existing `Preview Deployment (Mission Control)` entry
  is a CircleCI workflow and never matches a GitHub Actions run.

## Activation and the live check (not run)

This candidate changes no configuration. After the runtime carrying it
activates (per the config-keys-forbid-extra rule), change `pr2-reboot`
in `projects.yaml`:

```yaml
    ci: circleci
    ci_authorities: [circleci, github_pull_request]
    ci_non_blocking_workflows:
      - "Preview Deployment (Mission Control)"
      - "Destroy Preview Environments"
      - "Auto-Approve Previews"
```

The two new names are GitHub Actions jobs that land on the PR head:
`cleanup.yml` "Destroy Preview Environments" runs on `pull_request:
closed`, and `auto-approve-preview.yml` "Auto-Approve Previews" runs on
`pull_request: labeled`. Without them, a failure of either would block
the merge.

Live check after activation, read-only:

1. `gh api repos/Jo-Solutions-Engineering/jo-loans/commits/<head of the
   next merged PR>/check-runs?filter=latest` should show the `ci.yml` jobs
   under app `github-actions`.
2. After the next merge on `polysizer-refactor-2`, the next ci-settle tick
   should give that merge's `ci_merge_ledger` row the state `failed`, with
   a reason such as `check Type Check failure` and signatures with
   authority `github_pull_request` for Type Check, Integration Tests and
   Lender Portal Browser Suite. It should not resolve as "all workflows
   succeeded".
3. A CI repair wake for that merge sha should appear, routed through the
   existing Reviewer or Builder path, and the project's intake should
   report `blocked_prior_failure` until a repair lands whose PR head
   passes those checks.
4. Merges already recorded before activation are not re-read by the
   tick. They already resolved or were corrected under the old rule, so
   the current red state reaches repair through the first merge after
   activation. A Reviewer repair that lands first for such a merge (a
   `resolved` or `unresolved` origin) is now accepted by
   `ci-repair-merged`, which re-reads that origin's PR checks
   (correction ce026a94 packet 1).

## Append a finding to an open correction (correction ce026a94 packet 2)

The Builder chose option B: the correction stays one record
(`packets_json` and its digest), so the INFRA-193 complete-read proof
still holds.

Searches, recorded before the change:
- `lead_corrections` writes across `src/`: there was no
  `UPDATE lead_corrections SET packets_json` anywhere. The only UPDATEs
  change `state` (withdraw, retire, recovery and acknowledge in
  `lead_outbox.py`).
- The nearest existing shape is the late-failure and regroup path
  (`CiWindow.merge_late_failures_in` ->
  `ReviewService._plan_added_groups_in` ->
  `LeadCorrectionOutbox.plan_group_packets_in`). It plans
  `rework:<cid>:<group_key>` packets but keeps the correction row
  unchanged, so `fetch-correction` never showed the added group. The
  append reuses its group identity and its planner.
- Correction wake delivery: the channel hub's `publish_pending` and the
  Stop-hook intake offer both derive from `lead_corrections` rows in
  state `pending`. Both dedupe on `UNIQUE(kind, packet_id, session_id)`
  and never re-deliver a spent row (`channel_events` `acked` or
  `superseded`; `lead_intake_deliveries` `delivered` or `superseded`).
  No existing helper re-arms a correction wake, and no table references
  those rows.

### Review contract (`ci-repair-escalate` on a merge with an open correction)

- **Entry point:** `hermes-command ci-repair-escalate --project P
  --merge-sha M --reason R`. In the command's single transaction,
  `ReviewService.append_ci_failure_finding_in` runs first. If it returns
  `None`, `escalate_ci_failure_in` and `mark_ci_repair_escalated_in` run
  exactly as before.
- **When it applies (critic M1):** M's `ci_merge_ledger`
  `packet_json.correction_id` names a correction, whatever the ledger
  row's state (`failed`, `corrected`, `resolved`). The first escalation
  writes that link (`record_failure_correction_in`, or
  `bind_failure_to_origin_lane_in` for a failed reviewer repair), and no
  later ledger write clears it. No link returns `None` and the first
  escalation runs.
  - `pending` or `acknowledged`: the append below.
  - Closed (`resolved`, `superseded`, anything else): if the ledger row
    is `failed` and the founding review is still merged, `None` (the
    first escalation's own path). Otherwise it refuses
    `correction_closed` with zero writes. The message names the
    correction and its state and gives the real next command:
    `ci-repair-escalate` on the successor merge (the resolved event's
    `corrective_merge_sha`, or the ledger row of the replacement
    candidate) once its CI has failed, or `submit-review ...
    --candidate-sha C` when a replacement candidate exists but has not
    merged.
- **Finding identity:** a finding is one root-cause group in M's stored
  failure (`failure_group_packets`). A group is already in the
  correction when its `group_key`, or a key it answers to (a regroup's
  `member_keys`/`parent_key`), is the `group_key` of a correction
  packet. A correction whose packet has no `group_key` (a one-group
  failure) also holds the stored packet's own `group_key`. A new
  finding reaches the ledger through the existing failure writers, such
  as a late authority failure.
- **Reason finding (critic M1):** the Reviewer's `--reason` is its own
  finding, independent of the ledger. It becomes one packet with
  `group_key` = `escalation_reason_key(M, R)` =
  `reason:` + sha256(M + whitespace-normalized R)[:12] (`reviews.py`).
  Severity Critical, bound to the correction's candidate; its
  `required_tests` are the deduplicated union of the correction's
  packets' tests (none gives `missing_failure_packet`). The reason is
  new unless that key is already a correction packet or the same
  normalized reason is on this merge's `review.ci_escalated` event (the
  first escalation's own reason). The ledger-group append stays: one
  call can add both. When the correction is grouped, the reason packet
  is planned through `plan_group_packets_in`; a single-lane correction
  is not re-planned (its `rework:<cid>` packet stays).
- **Reservation (critic S1):** if a replacement candidate holds the
  correction (`active_correction_reservation_in`), the append refuses
  `correction_reserved_by_candidate` before the CAS, with zero writes.
  The message names the candidate sha, the reservation event id and
  the replacement event, and says to return the finding with
  `submit-review --candidate-sha <sha>` (or, once it merges,
  `ci-repair-escalate` on its merge).
- **Packets:** the new groups are built the same way the first
  escalation builds them: `group_correction_packet`, then
  `reassessed_packets`, then bound to the correction's candidate
  (repository, branch, PR, reviewed sha). A failed reviewer-repair
  merge is also rebound to the originating lane through the shared
  `_origin_lane_packet`. A group with no `required_tests` refuses
  `missing_failure_packet`.
- **State change:** `LeadCorrectionOutbox.append_packets_in` runs one
  CAS: `UPDATE lead_corrections SET packets_json = old + new, state =
  'pending', acknowledged_at = NULL WHERE correction_id AND state = <read
  state> AND packets_json = <read payload>`. `declared_count` and
  `payload_sha256` are derived from that column, so they are recomputed
  by the same write. Then:
  - **`pending`:** rewritten in place. An ack with the old digest (or
    the old count) is refused by the existing
    `CorrectionConfirmationRefused` mismatch check, so the lead must
    fetch again.
  - **`acknowledged`:** moves back to `pending`.
  - **Wake re-arm (critic S2), on every append:** the
    `HERMES_CORRECTION_READY` rows for this correction are reset in
    place, never deleted, in the same transaction
    (`_rearm_correction_ready_in`). `channel_events` in any state but
    `pending` goes back to `pending` with `published_at`/`acked_at`
    NULL. `lead_intake_deliveries` in any state but `claimed` goes back
    to `claimed` with `offer_token`/`offered_at`/`delivered_at` NULL and
    `claimed_at` = `updated_at` = now. These are the values each row's
    first insert gives it. Row ids and `attempts` are kept, so the
    response watchdog's `(delivery_id, state, attempts)` receipts never
    repeat. After
    commit the command calls `outbox.notify` and `nudge_channel`, the
    same post-commit steps as a fresh escalation. The existing
    `publish_pending` and Stop-hook paths then deliver the correction
    again; no new delivery path is added.
  - The new groups' rework packets are planned through
    `_plan_added_groups_in` (a replay there writes nothing).
  - The review, issue state, repair wake and Linear projection are not
    touched again; the first escalation owns them.
- **Journal:** one `lead_correction.finding_appended` event (aggregate
  `lead_correction`, id = correction id) with `project_key`,
  `issue_id`, `merge_sha`, `reason`, `prior_state`,
  `old_payload_sha256`, `new_payload_sha256`, `added_count`,
  `declared_count` and `group_keys`.
- **Result:** exit 0 with `{project_key, merge_sha, issue_id,
  correction_id, state: "appended", declared_count, payload_sha256}`.
- **Replay:** if no ledger group and no reason is new, nothing is
  written or notified, and the same JSON is returned with `state:
  "unchanged"`. This includes the first escalation's own reason, which
  used to refuse `no_restorable_founding_review`.
  `tests/test_cli.py::test_ci_repair_escalate_returns_the_stored_packet_to_fable_atomically`
  pinned that refusal on replay; it now asserts exit 0, `unchanged` and
  byte-identical tables.
- **Competing mutation:** a concurrent acknowledgement, append or
  resolution that changes the row between the read and the CAS makes
  the CAS miss. The command refuses `correction_changed`
  (`CorrectionAppendRefused`) and the transaction rolls back with zero
  writes. A retry reads the record as it now stands: an acknowledged
  correction is appended and moved back to pending, and a resolved one
  gets `correction_closed`. Under the command's
  `BEGIN IMMEDIATE`, an ack that commits after the append is refused by
  the digest check.
- **Limits:** when a single ungrouped
  correction gains a group, the correction has mixed packets (one
  without a `group_key`). `correction_group_packets` then treats it as a
  single-packet correction, and the added group is covered by its own
  `rework:<cid>:<group_key>` packet, which is the late-failure rule.

Tests (`tests/test_ci_repair_escalate_append.py`, through the CLI over the
production-shaped merge flow; the second failure is folded in by the real
`merge_late_failures_in`):
- A pending correction takes the ledger group and the reason packet
  (3 packets). `fetch` returns them with the first one byte-identical,
  plus the new digest. One event is journaled (`added_count` 2).
  Old-digest acks are refused, and a new-digest ack succeeds.
- An acknowledged correction returns to pending with `acknowledged_at`
  cleared. The acked channel event and the delivered intake row keep
  their ids and attempts and are back at `pending` and `claimed`;
  `notify` fired once, and the stale ack is refused.
- A published channel event (attempts 2) and an offered intake row
  (attempts 3) are reset in place the same way (S2).
- The live shape (M1): an acknowledged correction whose ledger row is
  `corrected`, with no new ledger failure. A reason-only escalation
  appends one `reason:` packet that `fetch` returns and the ledger row
  stays `corrected`. The same reason with different whitespace prints
  `unchanged` with zero writes, and a different reason appends another.
- A reservation held by a replacement candidate refuses
  `correction_reserved_by_candidate`, naming the candidate and the
  reservation, with zero writes and no notify (S1).
- A replayed append prints `unchanged` with the same ids and digest,
  zero writes and no notify. The first escalation's own replay is also
  `unchanged`.
- Resolved and superseded corrections refuse `correction_closed` and
  name `ci-repair-escalate --project demo --merge-sha`, with zero
  writes.
- An ack or a resolve injected between the append's read and its CAS
  gives a `correction_changed` refusal with zero writes. The retry
  appends, or refuses `correction_closed` for the resolved correction.
- Mutation checks: disabling the reservation check fails the S1 test,
  and skipping the re-arm fails both re-arm tests.

Other critic items:
- **S4:** `HttpxGitHubTransport.request` wraps every `httpx.HTTPError`
  in `GitHubTransportFailure` (a `GitHubError`, outcome unknown), naming
  only the error type. `tests/test_github.py` covers connect and read
  timeouts, connect errors and protocol errors.
- **Nits:** `ci_window.group_aliases` is public, and a replayed append
  prints state `unchanged`.
