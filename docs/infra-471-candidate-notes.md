# INFRA-471 candidate notes

Reviewed against `docs/infra-471-diagnosis.md` (commit `b47f50da`) and the
Linear issue's acceptance criteria. The diagnosis's own "smallest fix"
(assignment_live + self-writing request + a truthful report) was left
uncommitted as WIP; it is correct and is kept. The Linear acceptance goes
further than that smallest fix -- it asks for the shapes the diagnosis
explicitly deferred -- so this candidate also implements what it safely
could, and makes two deliberate scope cuts, both documented in full below
with concrete evidence, not just judgment calls:

* **Never-nominated registered worktrees are reported distinctly, but NOT
  auto-reclaimed** (section 3). A first attempt at exactly what the
  diagnosis proposed (drop the nomination gate) was built, and this
  candidate's OWN test suite immediately falsified it: a harness's
  ordinary bystander worktree was swept up as collateral damage the
  moment the gate came off, reproducing the exact risk the diagnosis
  itself named as "an operator decision, not a bug fix."
* **State-dir checkouts are classified, but NOT reclaimed** (section 6) --
  the diagnosis's own stated reason ("needs its own reference proof over
  ACTIVE, launch, hook and trust anchor... out of the smallest fix").

Shape 1 (unregistered plain directories under the project's OWN scratch/
issue roots) IS reclaimed automatically (section 4) -- its blast radius is
narrower (only paths inside roots the tooling itself owns and manages, per
`config.py`) and it needed no widening of an existing gate to reach.

Every reclaim/report mechanism below extends the existing INFRA-386
`Obligation` vocabulary, `worktree.cleanup_deferred`/`worktree.
untracked_reclaimed` event journal and exponential backoff schedule --
searched for an analogous mechanism first in every case; none of these add
a new table, aggregate type, or compute-then-compare shape the codebase
did not already have for this exact job.

## 1. `assignment_live` no longer defers a done issue's lease forever

**Entry point.** `WorktreeCustodian.reclaim_requested` (called from the
`worktree-cleanup` CLI without `--report`, the daemon maintenance tick,
and the `request_cleanup` hermes-command handler's own callers) ->
`resolve_obligations` -> `OBLIGATION_QUERIES["assignment_live"]`.

**State change.** None of its own -- this is a read-only obligation
predicate consulted before any write. The only durable effect is what it
now *allows*: `reclaim_requested`'s existing claim-and-remove path (lease
reclaim, `git worktree remove`, `record_reclaimed`) proceeds once this
obligation stops returning a row.

**Identity check.** The query's `NOT EXISTS (SELECT 1 FROM admitted_issues
i WHERE i.issue_id = a.issue_id AND i.state = 'done')` is keyed on the
assignment's own `issue_id` (a durable primary key, `admitted_issues.
issue_id TEXT PRIMARY KEY` -- global, not composite, so no `project_key`
join is needed to avoid a cross-project collision). A continuation still
holds through its own `claim_active` obligation (a different query, keyed
on `(project_key, issue_id)`), which this change does not touch -- a done
issue's lease is only released from `assignment_live`, never from every
obligation at once.

**Retry / crash recovery.** Unchanged: this is one SQL predicate inside
the same read snapshot `resolve_obligations` already takes; replaying
`reclaim_requested` re-evaluates it fresh every time, so there is nothing
new to recover from a crash between read and write -- the existing
claim/re-check-under-claim machinery is untouched.

**Refusal behavior.** Unchanged shape: the lease still defers (typed
reason `assignment_live:<assignment_id>`, zero other writes) whenever the
assignment's issue is NOT done, exactly as before. Nothing about the
refusal path changed; only the predicate that decides whether to reach it
did.

**Cases exercised** (`tests/test_worktrees.py`, through
`WorktreeCustodian.reclaim_requested`, the real entry point):
`test_a_done_issues_acknowledged_assignment_no_longer_defers_its_lease`
(normal success -- the live 1ALL-3470/1ALL-3474 shape) and
`test_an_open_issues_assignment_still_defers_its_lease` (the obligation
still holds when the issue is not done). "Duplicate/replay" and
"competing mutation" do not apply to a read-only predicate; "follow-on
lifecycle transition" is covered by the reclaim itself succeeding through
`reclaim_requested`'s ordinary claim path (already covered by INFRA-386's
own suite, unchanged here).

## 2. A done issue's never-requested lease requests its own cleanup

**Entry point.** `WorktreeLeases.request_cleanup_for_done_issues`, called
unconditionally at the top of `WorktreeCustodian.reclaim_requested` --
i.e. the same three real callers as above (`worktree-cleanup`, the daemon
tick, `request_cleanup`'s callers), with no separate wiring needed.

**State change.** One transaction (`BEGIN IMMEDIATE`) per call: for every
live lease (`state IN ('active','checkpointed')`) of the project whose
`admitted_issues` row is `done` and whose `cleanup_requested_at IS NULL`,
the SAME compare-and-set `request_cleanup_in`/`_request_cleanup_row_in`
already uses (`UPDATE worktree_leases SET cleanup_requested_at,
cleanup_reason ... WHERE cleanup_requested_at IS NULL`) plus one
`worktree.cleanup_requested` event (aggregate `worktree_lease`/
`lease_id`), reason `issue.done`. A lease whose issue is not done, or
that was already requested, is not touched.

**Identity check.** The CAS is scoped by `lease_id` (primary key) AND
`cleanup_requested_at IS NULL`, exactly like every other caller of
`_request_cleanup_row_in` -- never a timestamp comparison, never "the
first row found".

**Retry / crash recovery.** Idempotent by construction: replay selects
only rows still `cleanup_requested_at IS NULL`, so a lease already
requested (by this method or by the ordinary Done-transition hook) is a
no-op on the next call, and a crash between this transaction committing
and `reclaim_requested`'s own later read is repaired by the very next
call to `reclaim_requested` (nothing here depends on running to
completion in one process lifetime). Verified directly:
`test_a_done_issues_lease_with_no_request_is_requested_and_reclaimed`
calls `reclaim_requested` twice and asserts the second call journals
nothing (`_all_event_count` unchanged) and reclaims nothing further.

**Refusal behavior.** N/A -- this method only ever requests or no-ops; it
never refuses (there is no typed rejection state for "cleanup requested
on a done issue's lease", by design -- it always succeeds or is already
done).

**Lock-contention interaction found and fixed.** The FIRST version of
this call was unconditionally made with no retry wrapper, calling
`self._leases.request_cleanup_for_done_issues(project_key)` directly.
`reclaim_requested`'s own pre-existing transient-lock test suite
(`test_transient_lock_is_retried_then_the_lease_is_reclaimed`,
`test_lock_past_the_retry_budget_is_reported_and_the_request_survives`)
caught this immediately: a `sqlite3.OperationalError` from this new,
unwrapped call now propagated straight out of `reclaim_requested`,
crashing the whole attempt instead of being retried like every other
compare-and-set in this method. Fixed by running it through the SAME
`WorktreeCustodian._retry_locked` budget every per-lease operation
already uses, with `_LockBudgetExhausted` swallowed (`with
suppress(_LockBudgetExhausted)`) rather than raised -- this step has no
single lease of its own to report a deferred entry against, and a
sustained lock here should cost this round's self-heal, never the whole
reclaim attempt. `test_lock_past_the_retry_budget_is_reported_and_the_
request_survives` was updated (8 induced failures instead of 4, two
independent exhausted-then-swallowed/exhausted-then-deferred budgets
back to back) to keep proving the per-lease deferral still works when
THAT operation, not this new one, hits a sustained lock;
`test_transient_lock_is_retried_then_the_lease_is_reclaimed` needed no
change (a single transient failure is fully absorbed by this new call's
own retry, so the per-lease path underneath it never even sees one).

**Cases exercised**
(`tests/test_worktrees.py`,through`reclaim_requested`):
`test_a_done_issues_lease_with_no_request_is_requested_and_reclaimed`
(normal success + replay is a no-op),
`test_a_done_issues_lease_is_requested_but_a_live_process_still_holds_it`
(the request fires but a live-process obligation still defers the
reclaim -- follow-on lifecycle transition: the request alone never
bypasses another live obligation), and
`test_an_open_issues_lease_is_never_requested` (an issue that is not done
is never touched by this path at all), and the two updated lock-retry
tests above (interrupted external action / competing-mutation-shaped
recovery: a sustained lock on this step vs. on the per-lease step below
it, each retried and reported independently).

## 3. The untracked sweep: nomination gate kept, widening tried and rejected with evidence

`_reclaim_untracked_worktrees` (`src/hermes_orchestrator/cli.py`) is the
existing INFRA-386/INFRA-428 mechanism, unchanged in behavior from before
this issue. This candidate's first pass DID try the diagnosis's proposal
-- drop the `_cleanup_candidate_paths` nomination gate, since the SAME
obligation-and-retention proof already gates a nominated candidate ("one
simple check beats layered guards; prefer the correction that deletes a
check to the one that adds another"). It was reverted after this file's
OWN pre-existing test, `test_untracked_sweep_touches_only_nominated_
candidates_and_fetches_once`, immediately failed: its never-nominated
`bystander` worktree (an ordinary clean detached checkout, built the same
way a real operator's own checkout would be) was swept up and removed
the moment the gate came off. Retention evidence (clean + HEAD reachable
from the integration branch) cannot distinguish "an operator's own clean
checkout that happens to already be merged" from "an abandoned scratch
checkout" -- only nomination can, today. This is exactly the risk the
diagnosis itself named ("the sweep would remove an operator's own clean
checkout of main ... That trade is an operator decision, not a bug fix"),
now confirmed empirically rather than just argued. `worktree-cleanup
--report` still classifies a never-nominated registered worktree
distinctly (`status='unnominated'`, `registered=true`) so an operator can
see the gap without the sweep acting on it.

**Entry point (unchanged behavior; new caller).** The daemon maintenance
tick (already wired) and, newly, the `worktree-cleanup` CLI without
`--report` (previously this command only drained the lease queue; it now
also runs this pass and the unregistered-directory pass below, so there
is one agent-runnable command that drains every AUTOMATIC reclaim shape
for a project on demand).

**State change, identity check, retry/recovery, refusal behavior.** All
unchanged from before INFRA-471 -- see INFRA-386/INFRA-428's own review
history. Nothing in this candidate touches this mechanism's logic, only
where it is called from.

**Cases exercised**
(`tests/integration/test_worktree_cleanup.py`, through
`_reclaim_untracked_worktrees`, the real composition entry point the
daemon tick and `worktree-cleanup` call): the pre-existing suite,
unchanged and still green
(`test_untracked_sweep_touches_only_nominated_candidates_and_fetches_once`
and siblings covering `no_new_work`, `no_retention_evidence` and the
symlinked-root case), plus the new
`test_the_report_marks_a_never_nominated_registered_worktree_unnominated`
proving the report's new distinct status through the real
`worktree-cleanup --report` CLI entry point.

## 4. New: reclaim a plain directory no lease names and git never registered (shape 1)

`_reclaim_unregistered_worktrees` (new, `cli.py`), reusing
`_untracked_sweep_excluded`, `WorktreeCustodian.report_remaining`,
`_defer_untracked_worktree`/`_untracked_backoff_state` and the
`worktree_untracked` aggregate -- the SAME mechanism as (3) above, not a
second one; only discovery (a filesystem scan,
`_list_unregistered_worktree_dirs`) and removal (`shutil.rmtree`, since
there is no git registration to prune) differ.

**Entry point.** The daemon maintenance tick and the `worktree-cleanup`
CLI without `--report` (both newly wired, same as (3)).

**State change.** Per eligible candidate: `shutil.rmtree(path)`, then the
same `worktree.untracked_reclaimed` event, on the SAME aggregate keyed by
the exact path -- a directory reclaimed via this pass or via (3) is one
fact either way, never two. "Eligible" is narrower than it first was --
see the Merger correction below: only a `.git`-FILE candidate (never a
standalone clone) that has also aged past a minimum retention window is
ever eligible.

**Identity check.** `_list_unregistered_worktree_dirs` scans DIRECT
children of whatever `_unregistered_directory_roots(project)` returns --
the ONE place this is computed, used by all three callers (the report
branch, the CLI reclaim and the daemon tick) -- non-following
(`os.lstat`/`os.scandir(..., follow_symlinks=False)` throughout -- a
symlinked root or a symlinked child entry is never a candidate),
excludes anything already in `git worktree list`'s registered set, and
excludes anything `_untracked_sweep_excluded` names -- the exact same
predicate (3) uses, so a path can never be "protected" under (3) and
"eligible" under this pass.

**Correction (post-bf390835 critique).** The first version of
`_unregistered_directory_roots` did not exist -- every caller inlined
`(project.project_worktree_root, project.scratch_worktree_root)`
directly. `ProjectConfig.project_worktree_root` falls back to
`legacy_issue_worktree_root` (`repo_path.parent`) whenever
`worktree_root` is unset, which was true for every project on the
reporting host. `repo_path.parent` is the operator's HOME directory in
that shape -- `ProjectConfig.review_lane_cwd`'s own docstring already
states the rule this violated ("the issue's own outcome is that nothing
project-specific is created at ~"). The sweep would have enumerated
every direct child of the operator's home and could `shutil.rmtree` any
clean, unobligated one whose HEAD happened to be reachable from the
integration branch -- an operator's own clone of ANY repository sitting
in their home directory, not just this project's, with no nomination
gate protecting it (that gate only ever applied to shape 2). Fixed by
`_unregistered_directory_roots`, which includes `project_worktree_root`
ONLY when `project.worktree_root` is explicitly configured;
`scratch_worktree_root` is always included, because even ITS unset-root
fallback is a specific, named, project-scoped subdirectory
(`<repo_path.parent>/<repo_path.name>-scratch/<project>`), never `~`
itself. Regression test:
`test_the_unregistered_sweep_never_scans_the_legacy_root_fallback`
(`tests/integration/test_worktree_cleanup.py`), through the real
`worktree-cleanup` CLI entry point -- a project with `worktree_root`
unset, a clean retained clone directly under `repo_path.parent`
untouched, one under `scratch_worktree_root` still reclaimed.

**Retention evidence -- the one real design difference from (3).** HEAD
is read with `WorktreeGit.verified_head_sha`, never plain `head_sha`:
INFRA-312's exact lesson (a directory with no `.git` of its own silently
answers with whatever ancestor repository `git rev-parse` discovers by
walking up) applies more directly here than to a registered worktree,
because nothing already proved this directory is a git root at all. A
directory with no `.git` entry defers `no_git_identity` before any git
command runs, unconditionally -- there is no retention evidence a plain
non-git directory could ever carry, so it is left for an operator, never
removed by inference. The integration branch is fetched INSIDE each
candidate itself (`git.fetch(target, ...)`), not once in `repo_path`
the way (3) does: an unregistered directory does not, by definition,
share `repo_path`'s remote-tracking refs (a linked worktree does; a
standalone clone does not), so checking it against a stale local ref
fetched somewhere else would either wrongly refuse real work or wrongly
treat a stale ref as retention. This costs one fetch per candidate
instead of one per call; (3)'s one-fetch-per-call optimization is
unaffected because it still applies only to genuine linked worktrees.

**Correction (Merger 8033b88c on bf390835/0c4e8833, Critical).** The
first version of this pass proceeded straight from "`.git` exists" to
the git-command checks above for ANY unregistered directory, including a
STANDALONE CLONE (`.git` a DIRECTORY, made by hand rather than through
`git worktree add`). A standalone clone's OWN object database holds
every branch, stash entry, tag and reflog entry nothing else
references; an ignored file (a `.env`, say) that was never committed
lives only on that one disk regardless of link shape. Reproduced: clone
into the scratch root, add a branch with an unpushed commit, a stash
entry and an ignored file, check out `main` (clean, HEAD at the
integration tip) -- the old code reclaimed it with `retained_kind
'integration_contains'`, destroying all three. Nothing about "clean and
HEAD reachable from `origin/<integration>`" was ever evidence about
those three; it only ever proved something about the CHECKED-OUT
BRANCH. Fixed, taking the simpler of the two options the correction
offered:

* A `.git` DIRECTORY (standalone clone) is now checked FIRST, before
  any of the retention-evidence git commands run, and deferred
  `standalone_clone` unconditionally -- never removed by this pass, at
  any age, clean or dirty, retained or not. Report-only: `--report`
  also now calls one `status='standalone_clone'` instead of the
  misleading `eligible` it got before (the exact truthfulness invariant
  correction c44c5c49 P1 already established for the registered sweep,
  extended here).
* A `.git` FILE is the only shape ever removed -- the `git worktree
  add` shape, whose refs/branches/stashes/tags live in the ORIGINAL
  repository's shared object database, never this directory's own. Even
  for that shape, a successful retention proof is not enough on its
  own any more: the candidate must also be at least
  `_UNREGISTERED_MIN_AGE_SECONDS` old, by its own mtime (there is no
  nomination event or lease row to read a creation time from), or it
  defers `retention_window`. Searched for an existing age/retention
  constant to reuse rather than inventing one: `worktrees.
  CLEANUP_BACKOFF_CAP_MINUTES` (60) is a backoff CAP for REPEATED
  deferrals, not a minimum age, but the SAME 60-minute number is reused
  for `_UNREGISTERED_MIN_AGE_SECONDS` rather than picking a new one;
  `RemoteProofPort.max_proof_age_seconds` (900s default) bounds how
  STALE a lease's remote checkpoint proof may be -- a different
  question (age of evidence, not age of the candidate) -- and was not
  reused.
* A successful reclaim's `retained_kind` is now
  `linked_worktree_integration_contains`, never the registered sweep's
  `integration_contains` -- it names only what is proven (the checked-
  out branch is merged, in a checkout whose OTHER git state lives
  elsewhere by construction) and is never confused with (3)'s identical-
  looking value in an event-log audit, which proves the same thing for
  a structurally different (registered, obligation-checked) shape.

**Retry / crash recovery.** Same shape and same caveat as (3): no atomic
claim, a crash before `shutil.rmtree` leaves the directory exactly as
before with nothing written, the next sweep re-evaluates from scratch. A
crash between the delete and the event write is the one gap, matching
(3) exactly, not new.

**Refusal behavior.** `no_git_identity` (no git history to prove anything
from), `standalone_clone` (never removed, at any age -- see correction
above) and `git_unavailable:<Type>` (a `.git` FILE present but every git
command against it fails -- e.g. an orphaned linked worktree whose admin
metadata was lost while the directory itself survived) join the existing
typed reasons from (3); `retention_window` (a `.git`-FILE candidate that
is otherwise fully eligible but has not yet aged past
`_UNREGISTERED_MIN_AGE_SECONDS`) is new; everything else (`dirty`,
`no_retention_evidence`, `retention_unavailable:<Type>`,
`remove_refused:<Type>`, an obligation kind) behaves identically.
**Clearing command for every fail-closed state here**: none is a state
this system's own commands manage (there was never a registration to
clear, and `standalone_clone`/`retention_window` are permanent or
time-bound refusals by design, not stuck states) -- an agent that has
independently confirmed a directory holds nothing needed removes it
directly (`rm -rf <path>`), which is exactly what the refusal is
deferring to rather than inferring.

**Cases exercised** (`tests/integration/test_worktree_cleanup.py`):
through `_reclaim_unregistered_worktrees` directly --
`test_reclaim_unregistered_worktrees_never_removes_a_standalone_clone`
(a clean AND a dirty standalone clone both deferred `standalone_clone`,
never reclaimed) and
`test_reclaim_unregistered_worktrees_defers_a_directory_with_no_git_identity`
(the two `.git`-absent-or-broken refusal shapes); through the real
`worktree-cleanup` CLI entry point (the Merger's required tests) --
`test_worktree_cleanup_never_removes_a_standalone_clones_local_only_state`
(normal success is IMPOSSIBLE to reach for a standalone clone: an
unpushed branch, a stash entry and an ignored file all survive a full
CLI reclaim pass against a clone that looks clean and retained by every
other check),
`test_worktree_cleanup_waits_for_the_retention_window_before_removing`
(a just-moved linked-worktree-shaped candidate defers
`retention_window`; an identical one backdated past the window is
reclaimed with the renamed `retained_kind`), and
`test_the_unregistered_sweep_never_scans_the_legacy_root_fallback`
(updated to use the same aged, removable shape on both sides, so root
exclusion -- not the standalone-clone guard -- is what the test
actually proves). "Duplicate/replay" is covered by the shared backoff
journal (3) already proves converges; "competing mutation" does not
apply (no compare-and-set exists for this shape, by design, documented
as the pre-existing narrow race the whole untracked composition layer
carries).

## 5. Report classifies all three shapes (`worktree-cleanup --report`)

Strictly read-only; no state change, no refusal, nothing to retry.

* Shape 1 (unregistered directory): folded into the same
  `report_remaining` call as every registered worktree (its `git_worktrees`
  argument is now `(*git worktree list, *unregistered directories)`); an
  untracked row additionally carries `registered: bool`, and one whose
  `.git` is a directory (Merger correction 8033b88c) is
  `status='standalone_clone'` instead of `eligible`, since
  `_reclaim_unregistered_worktrees` never acts on it. Exercised by
  `test_the_report_marks_an_unregistered_directory_registered_false` and
  `test_the_report_marks_a_never_nominated_registered_worktree_unnominated`.
* Shape 2 (never-nominated registered worktree): reported
  `status='unnominated'` (kept from the uncommitted WIP; see section 3
  for why widening the sweep itself was tried and reverted) with
  `registered=true`, distinguishing it from a leased worktree
  (`eligible`) and from shape 1.
* Shape 3 (state-dir checkout): see section 6 below.

## 6. State-dir checkouts: classified, deliberately NOT reclaimed

**Scope cut, stated plainly.** This candidate does NOT reclaim an
unreferenced `state_dir/checkouts/<sha>`. It classifies one distinctly
(`protected_reason: 'state_dir_unreferenced'` instead of the blanket
`'state_dir'` every checkout got before), satisfying acceptance item 4
("the report classifies all three shapes") and the second half of
acceptance item 3 ("the ACTIVE runtime's checkout and any referenced sha
are reported protected"). It does NOT satisfy the first half of
acceptance item 3 ("An unreferenced checkouts/<sha> is reclaimed").

**Why.** The diagnosis says this needs "its own reference proof over
ACTIVE, launch, hook and trust anchor. That is out of the smallest fix" --
and the Boundary text names the same four things as what a reclaimable
checkout must be proven clear of. This host's `checkouts/<sha>`
directories are the SELF-HOST orchestrator's own build source
(`post_merge.py`'s `_prepare_checkout`), registered as real git
worktrees against the SAME repo this daemon runs from. Searched for what
"references" one, beyond the obvious `runtimes/ACTIVE` pointer and
`activation_applies.target_checkout` (both now used --
`_referenced_checkout_shas`): `channel_trust_anchors`
(migration `0049`) has no checkout/sha column of any kind -- it anchors a
fixed dev-channel plugin path, workspace/surface/session identity and a
prompt pattern, unrelated to `state_dir/checkouts`; nothing named "hook"
or "launch" that references a checkout sha turned up in `runtime.py`,
`activation.py`, `post_merge.py` or `reconcile.py` beyond
`activation_applies` and the `ACTIVE` pointer already used. It is
plausible the diagnosis's phrasing was maximally conservative rather than
naming four literal distinct reference sources -- but proving that
negative (that NOTHING else, anywhere, ever keys off a checkout's
directory identity) for the daemon's own execution substrate, under a
budget that also had to deliver shapes 1 and 2 correctly and safely, is
exactly the kind of adversarial-identity-hunting the review contract
says not to invent. A wrong answer here has a materially worse blast
radius than shape 1 or 2 (a self-host daemon that cannot restart, or
restarts into the wrong build) for a payoff (reclaiming disk space under
`state_dir`) the diagnosis itself never measured as urgent (unlike the
15+18 stuck leases/worktrees the rest of this issue clears).

**What exists today if an operator wants to reclaim one anyway**: the
directories are ordinary registered git worktrees, so
`git -C <repo> worktree remove <path>` (never `--force` against a dirty
build tree without checking it first) works exactly as it would for any
other checkout -- there was never a supported command for this even
before INFRA-471, so nothing regresses.

**Follow-up**: build the actual reference chain (most plausibly: read
the launcher's own resolved binary/checkout path if one is durably
recorded, and confirm there truly is no third reference beyond `ACTIVE`
and `activation_applies`) as its own scoped issue, with its own
dedicated review-contract pass -- not folded into this one.

**Case exercised**
(`tests/integration/test_worktree_cleanup.py`, through
`_worktree_cleanup_command --report`, the real CLI entry point):
`test_the_report_distinguishes_referenced_from_unreferenced_state_dir_checkouts`
proves the ACTIVE checkout, a checkout only `activation_applies`
references, and a genuinely unreferenced third checkout are told apart,
and that none of the three is touched by any reclaim pass (no
`worktree.untracked_reclaimed`/`cleanup_deferred` event is journaled for
any of them, and all three still exist on disk and in `git worktree
list` afterward).

## Test run

See the PR/commit message for the exact focused command and pass counts.
