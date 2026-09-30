# INFRA-347: settle a proven direct integration without stranding the reviewer

## The gap

`reconcile_external_merge` (INFRA-194) recovers a candidate merged externally
through a real GitHub pull request before verdict settlement -- it requires a
real, merged `GET /pulls/{number}`. It has no answer for the shape PR2 hit:
an independently reviewed candidate whose implementation landed on the
project's own configured integration branch through a real commit, with **no
pull request at all** -- no exact-head PR, no formal review row, no CircleCI
run tied to a merge, nothing for `submit-review` or `merge-reconcile` to bind
to. `queue-complete` can close an admitted claim externally, but it never
settles a *delivered wake* -- `_reviewer_is_held` does not even look at issue
state, so the wake keeps occupying the one-candidate-at-a-time reviewer slot
forever, and no existing path returns the worktree writer, closes the
issue's own claim/assignment, or projects the issue to Done.

`ReviewService.reconcile_external_integration` (`src/hermes_orchestrator/
reviews.py`) is the settlement for exactly that gap, exposed as the CLI
subcommand `integration-reconcile`.

## What it records -- and what it never fabricates

It records exactly the two facts that are true:

- an independent review happened (bound to the reviewer thread/generation
  and a durable evidence file, by its sha256 digest);
- a real commit with the reviewed candidate's exact tree landed on the
  project's own configured integration branch.

It never invents:

- **a pull request.** The `reviews` row is written with `pr_number = 0` and
  `merge_sha` set to the real integration commit -- an internal sentinel for
  "there is no PR", never a claim that GitHub PR #0 exists. Neither
  `github_merge_effects` (`MergeEffectJournal`) nor the `merge_settlements`
  ledger is written for this outcome: both model a real GitHub PR-shaped
  merge boundary (`repository`, `branch`, `pr_number` all bound to a real
  mutation candidate), and writing a fabricated `pr_number` into either just
  to get a `path`-like audit column would be exactly the fabrication this
  issue rules out. The full audit trail lives in the `reviews` row itself,
  the `review.externally_integrated` event, and the terminal receipt (see
  "The receipt" below).
- **an earlier formal review.** The new terminal state is
  `externally_integrated`, never `approved` or `merged` -- both of those
  names imply a PR/merge history that never happened. Existing review
  evidence (the accepted D1 docs) is bound by digest, never promoted into an
  invented `reviews`/`merge_settlements` row claiming a guarded merge
  occurred.
- **an automatic merge.** The method performs zero git or GitHub mutations.
  It only *reads* the local repository (`GitVerifier.tree_of` /
  `is_ancestor` / `first_parent` against `project.repo_path`) to prove a
  commit that already exists there.
- **a rejection or a deployment.** Neither state is ever written; a
  self-host project's activation-intent discovery (`post_merge.py`) is
  deliberately left untouched by this path (see "What was left" below) --
  an externally integrated commit on a self-host project's integration
  branch does not, by itself, create a `runtime-activate` intent.

## Proofs, before any write

All from existing probes, zero writes on any refusal:

1. `project_key` is registered and `issue_id in manifest.linear_issues`.
2. `integration_branch == project.integration_branch` exactly.
3. Local git (`GitVerifier` over `project.repo_path`): both `integration_sha`
   and `manifest.candidate_sha` resolve to a real local commit; their trees
   are identical; `integration_sha`'s first parent is recorded for the audit
   trail.
3a. **(Sol correction 7e3f2b6c packet 1) Authoritative remote ancestry.**
   `integration_sha` must be an ancestor of the AUTHORITATIVE remote branch
   -- `<remote>/<integration_branch>` -- never a bare, possibly stale local
   `integration_branch` ref. A production incident proved why: the live PR2
   checkout's local `polysizer-refactor-2` sat 137 commits behind
   `origin/polysizer-refactor-2`, so `git merge-base --is-ancestor <sha>
   polysizer-refactor-2` returned false while the same check against
   `origin/polysizer-refactor-2` returned true.
   - `<remote>` is `_worktree_lease_remote(issue_id)`: the exact remote this
     issue's own `worktree_leases` row recorded. `ProjectConfig` carries no
     remote field at all, so there is no project-level fallback -- an issue
     with no worktree lease refuses outright (`no worktree lease recorded a
     remote for issue ...`).
   - The remote head is resolved with the existing typed
     `GitVerifier.remote_head` probe (`git ls-remote --heads` -- a read-only
     network query, never a `fetch`). A genuinely absent branch (`ls-remote`
     reports zero matching refs) or a failed query (any other non-zero/
     malformed outcome) both refuse, never read as ancestry proven or
     denied.
   - That resolved remote head commit must already be present in the LOCAL
     object database -- proven with the existing `GitVerifier.head_of`
     probe -- or this refuses `remote head ... is not present locally;
     fetch first` rather than fetching itself. The operator's checkout must
     have fetched already.
   - `is_ancestor(integration_sha, <resolved remote head sha>)` may still
     succeed when the remote branch has advanced arbitrarily far past
     `integration_sha` -- it is never required to be the exact tip.
   - The resolved remote, the fully-qualified ref, and the remote head sha
     are all recorded on the `review.externally_integrated` event
     (`integration_remote`, `integration_remote_ref`,
     `integration_remote_head_sha`) for the audit trail.
   - The operation remains read-only with respect to project branches and
     commits throughout: `ls-remote`, `rev-parse`/`head_of`, and
     `merge-base --is-ancestor` are the only three git operations this proof
     performs, and none of them writes a ref, a commit, or a working tree.
4. The review evidence file's exact bytes hash to `review_evidence_sha256`.
5. The `wake_deliveries` row for `(project_key, manifest.event_id)` is bound
   to this exact issue and candidate sha and sits in `delivered` or
   `admitted`.
6. **(Sol correction 9e0c5a72 packet 3) Reviewer identity.** That same
   `wake_deliveries` row's own frozen `thread_id`/`generation` -- captured
   at delivery -- are both non-`NULL` and equal `--thread`/`--generation`
   exactly. `reviewer_channels` (the project's *current* reviewer channel,
   which may have been replaced since delivery) is never consulted: a later
   channel replacement must never relabel who actually reviewed this
   candidate. A `NULL` or mismatched identity refuses as `reviewer identity
   mismatch`, before any write.
7. **Issue lifecycle state -- read fresh, inside the settlement
   transaction.** The issue is admitted, and either:
   - it is already `done`, and durable, EXACT completion provenance also
     exists for it -- (Sol correction 7e3f2b6c packet 2)
     `_durable_completion_evidence_names`: an `issue.completed` or
     `issue.transitioned` (`to: "done"`) event whose journaled
     `evidence`/`reason` text names BOTH `manifest.candidate_sha` and
     `integration_sha`, or a linked work-graph node already recorded `done`
     (`work_nodes.state`) backed by its own `work_graph.node_state`
     transition-to-`done` event whose `reason` names both. An issue id
     merely matching is never enough -- a generic Done event/node for
     UNRELATED work (a different candidate closed the issue, or a roadmap
     node someone else marked done) refuses exactly like no event at all --
     unless this exact review row already exists (see Idempotency); or
   - it is **not** yet `done`, in which case it must sit in one of the
     ordinary in-flight states this recovery is allowed to advance --
     `in_development`, `review`, `qa`, or `post_merge_acceptance`. `queued`,
     `paused`, `blocked`, or any other state refuses untouched: an operator
     or the system explicitly holding an issue is never overwritten by this
     recovery.

   **(Sol correction 7e3f2b6c packet 2) Read fresh, inside the transaction.**
   Both the issue's live state and, for an already-done issue, its exact
   completion evidence are read on the SETTLEMENT TRANSACTION's own
   connection, immediately after `BEGIN IMMEDIATE` -- never from a snapshot
   taken before that transaction opened. The prior shape read the issue's
   state (and, for an already-done issue, its provenance) BEFORE the
   transaction started; a concurrent writer against the same database file
   (a separate process -- the daemon, or another CLI invocation) that
   reopened, held, or completed the issue for an unrelated reason in that
   gap could still be settled under the stale `already_done` decision this
   method read earlier, because the already-done branch performed no queue
   CAS and so no re-proof of its own. Moving the read inside the
   transaction closes that gap: a race that flips `done` to `paused`,
   `blocked`, or any other active state before this transaction's own read
   is observed fresh, and refuses -- leaving the wake, ownership, review,
   and receipt all untouched.

## One transaction, then a journaled projection

Inside one transaction: the `reviews` row (`externally_integrated`,
`pr_number` 0, `merge_sha = integration_sha`); the
`review.externally_integrated` event (candidate, integration sha and parent,
tree, branch, evidence path/digest, and the *wake's own* frozen reviewer
thread/generation -- never the caller's raw arguments, which are only ever
accepted once proven equal to them); the wake completed via
`CodexMerger.complete_delivered_wake_in` (new primitive, alongside
`complete_admitted_wake_in`) -- freeing `_reviewer_is_held` for the next
queued candidate; this issue's own live claim/assignment closed with the
same collaborator primitives (`WorkClaims.close_in`,
`LeadAssignments.retire_terminal_in`) `terminal_ownership.
settle_issue_ownership_in` uses for a guarded merge (composed directly here,
since that module's own proof predicate recognizes only a `state = 'merged'`
review bound to a *settled* `merge_settlements` row -- see "What was left");
the worktree writer returned to fable unconditionally, bypassing CI custody
entirely (there is no merge PR for CircleCI to resolve against, so this
settles immediately regardless of the project's CI policy); and the
terminal receipt (`_record_external_integration_settled_in` -- see "The
receipt" below).

**For a not-already-done issue only**, this same transaction also performs
the queue's own CAS to Done or QA (fenced to the states proof 7 above
allows) and journals the after-merge Linear projection target-only (never a
live Linear call inside the transaction); post-commit, the same fail-soft
apply `reconcile_external_merge` runs projects that target to Linear, and a
crash before that apply leaves the durable pending effect for
`reconcile_post_merge_projections` to replay at the next recovery boundary.

**For an already-done issue**, BOTH of those are skipped entirely: the queue
and its graph are already `done`, so there is no CAS to make and no
completion projection to duplicate. Only the obligations still missing for
this event are settled -- the review row and event above, the wake
completion, ownership closure (a claim or assignment still open is closed;
one already closed by whatever completed the issue is untouched), the
writer return, and the receipt.

## The receipt

`_record_external_integration_settled_in` reuses the same `review.settled`
control-operation kind a guarded merge's receipt uses (every consumer of
that kind treats its `result` generically, never assuming `outcome ==
"merged"`, so a resuming implementer session still sees its terminal outcome
exactly like any other) -- but the payload shape is truthful to what
actually happened, never the guarded path's shape:

- `outcome`: `"externally_integrated"`, never `"merged"`.
- `pr_number`: `null` -- never the `reviews` row's placeholder `0`, which
  would read as a real PR numbered zero.
- `activation`: `{"state": "not_applicable", "reason": "externally
  integrated; no merge pull request"}` -- never the guarded path's
  `{"state": "pending"}`, which would falsely promise a deployment that
  will never happen.
- `candidate_sha` / `candidate_branch`: the wake's own delivered candidate
  and branch.
- `integration_sha` / `integration_branch`: the project's configured branch
  and the real commit that actually landed there -- kept separate from the
  candidate fields above; the two are frequently different branches
  entirely.

Deduplicated under its own `review.externally_integrated:{review_id}` key,
distinct from a guarded merge's `review.settled:{review_id}` -- the two
outcomes are never confused. `reconcile_missing_outcomes` repairs a
receipt an externally integrated settlement could not initially deliver
(e.g. no originating seat resolved yet) exactly like it already repairs a
guarded merge's, routed independently by state (`merged` vs
`externally_integrated`); a genuine guarded merge's receipt stays
byte-identical.

## Idempotency

A second call with the same review id, candidate sha, and integration sha
returns the recorded outcome with no further writes. A different candidate
or integration sha for an existing review id refuses. An issue already
`done` with no durable completion provenance and no matching review row
refuses rather than silently claiming an unrelated completion; one *with*
that provenance settles as the already-completed recovery described above.

## Readers widened to accept `externally_integrated`

`ReviewService._merged_review` (reviews.py) -- "the newest review that
proved this issue's implementation landed" -- now matches
`state IN ('merged', 'externally_integrated')`. This is what lets
`reconcile_post_merge_projections`'s generic pending-effect replay loop (and,
transitively, `reconcile_acceptance` and completion-hold convergence) find
and repair an externally integrated review exactly like a guarded one.

### What was left `merged`-only, and why

- `settle_ci_outcomes` and every CI-ledger reader in `reviews.py`
  (`reconcile_merged_leases`, the CI-custody branch of
  `_transition_after_merge`). An externally integrated commit has no merge
  PR for CircleCI to resolve against -- there is no CI-governed lease to
  wait on, so this path settles immediately instead of joining CI custody.
  Assuming otherwise would strand the worktree writer forever waiting on a
  CircleCI run that will never be tied to this candidate.
- `terminal_ownership._resolve_terminal_review` (and so
  `ReviewService._settle_ownership_before_done_in`), and
  `merger_turns.py`'s `_reconcile_settled_wake` / `_reconcile_superseded_wake`
  -- both require a *settled* `merge_settlements` row, which this outcome
  deliberately never creates (see "What it never fabricates" above). Calling
  `_settle_ownership_before_done_in` here is still harmless and composed
  first, for the same-issue holds it recognizes against some *other* review;
  the actual claim/assignment closure for this outcome is performed directly
  (see above). The wake-scoped readers never need to fire at all here: this
  method completes the wake itself, atomically, so it never reaches
  `wake_deliveries` in a state either scan is looking for.
- `post_merge.py`'s self-host activation-intent discovery (`state =
  'merged'`). Self-host activation is a separate, deployment-sensitive
  concern out of scope for this settlement; a self-host project completing
  through external integration does not get a `runtime-activate` intent from
  this change.

## CLI usage

```
hermes integration-reconcile \
  --project <project> --issue <ISSUE-ID> --event-id <event-id> \
  --integration-sha <sha> --integration-branch <branch> \
  --review-evidence-file <path> --review-evidence-sha256 <digest> \
  --thread <reviewer-thread-id> --generation <reviewer-generation> \
  [--json]
```

It loads the immutable manifest for `--event-id` the way `merge-reconcile`
does, calls `reconcile_external_integration`, and prints the outcome.
Refusals exit 1 with the exact reason; a settled outcome exits 0.

### The exact PR2 fixture

Project `pr2`; issue `1ALL-3275`; candidate
`b9a5874bc865d5b8dbafe0856801f99189b9ef7f`; event
`fable_ready-1all-3275-b9a5874bc865-20260915T082100`. The real direct
integration is `3160e331ae5cf65b0c79af7020ec0626740e627f` into
`polysizer-refactor-2` (pr2's configured integration branch), whose parent is
`4cdef484885b471a5173c860e7b7438ea7f50596` and whose tree
(`8aedcf47447813aa9697ea6dac5d8d231bcdc71a`) matches the reviewed candidate.
The accepted D1 review evidence is
`/Users/josystem/Work/pr2-d1-formal-review-b9a5874b.md`; its sha256, computed
at run time (never hard-coded, since the evidence file is not this
worktree's to fabricate a digest for) via:

```
shasum -a 256 /Users/josystem/Work/pr2-d1-formal-review-b9a5874b.md
```

is `9c61f9379494d0d82267a1b12779512d85477a96a793c4adb0dabd9e8966db1b`.

**Reviewer identity (Sol correction 9e0c5a72 packet 3): read the WAKE's
frozen values, never the current channel.** `--thread`/`--generation` must
equal the exact `thread_id`/`generation` the delivered wake for this event
recorded at delivery -- `reviewer_channels` (the project's *current*
reviewer channel) is never the right source: a channel replaced any time
after delivery still leaves this wake's own historical binding frozen in
`wake_deliveries`, and reconciliation refuses a value that does not match
it exactly. The live database is not this worktree's to read, so the
operator reads it directly from the running deployment's `state.db`
(typically `~/.local/share/hermes-orchestrator/state.db`, or the project's
configured `--state-dir`) with a read-only connection:

```
sqlite3 "file:$STATE_DIR/state.db?mode=ro" \
  "SELECT thread_id, generation FROM wake_deliveries \
   WHERE project_key = 'pr2' \
   AND event_id = 'fable_ready-1all-3275-b9a5874bc865-20260915T082100';"
```

Both columns must be non-`NULL`; carry them into `--thread`/`--generation`
exactly as read. (The example values below,
`01a08ce9-a812-7d01-b9e4-86ab81af1e3d` at generation `1`, are illustrative
only -- always re-read the live row rather than trusting a value recorded
here, which can go stale the moment any wake advances.)

```
hermes integration-reconcile \
  --project pr2 --issue 1ALL-3275 \
  --event-id fable_ready-1all-3275-b9a5874bc865-20260915T082100 \
  --integration-sha 3160e331ae5cf65b0c79af7020ec0626740e627f \
  --integration-branch polysizer-refactor-2 \
  --review-evidence-file /Users/josystem/Work/pr2-d1-formal-review-b9a5874b.md \
  --review-evidence-sha256 9c61f9379494d0d82267a1b12779512d85477a96a793c4adb0dabd9e8966db1b \
  --thread 01a08ce9-a812-7d01-b9e4-86ab81af1e3d --generation 1 \
  --json
```

PR2 Helper -- which owns the exact external-completion disposition and all
PR2 mutations -- runs this command after activation; it never mutates PR2
state itself, and no PR2 row is ever touched by anything in this worktree's
change other than through this one operator-run command.

## Live proof (Sol correction 7e3f2b6c packet 1, test 4)

Run 2026-09-15 against a read-only `.backup` copy of the live
`~/.local/share/hermes-orchestrator/state.db` -- never the live database
itself, and never a write to the live `/Users/josystem/Work/jo-loans`
checkout. This confirms the fixed command settles the exact live PR2 shape
(issue `1ALL-3275` already `done`) end to end, and that the resolved
`--thread`/`--generation` values documented above
(`01a08ce9-a812-7d01-b9e4-86ab81af1e3d` at generation `1`) are, as of this
run, the live wake's actual frozen identity -- re-read them again before any
future run, since they can go stale the moment any wake advances.

**Preparation (read-only against the live artifacts):**

```
sqlite3 -readonly /Users/josystem/.local/share/hermes-orchestrator/state.db \
  ".backup $SCRATCH/state.db"
cp /Users/josystem/.local/share/hermes-orchestrator/manifests/fable_ready-1all-3275-b9a5874bc865-20260915T082100.json \
  "$SCRATCH/manifests/"
chmod 444 "$SCRATCH/manifests/fable_ready-1all-3275-b9a5874bc865-20260915T082100.json"
```

(The manifest file is read-only immutable-file input the CLI's
`read_manifest_snapshot` requires -- copied, never written back, and
`chmod 444` reproduces the source's own read-only mode so the strict-read
check accepts it.)

Read-only proofs against the real `jo-loans` checkout, before running
anything (all four are on the hard-safety allow-list):

```
$ git -C /Users/josystem/Work/jo-loans rev-parse refs/heads/polysizer-refactor-2
48d942823a42dca40c0bf4dfbd90483290484a6e
$ git -C /Users/josystem/Work/jo-loans rev-parse refs/remotes/origin/polysizer-refactor-2
3160e331ae5cf65b0c79af7020ec0626740e627f
$ git -C /Users/josystem/Work/jo-loans ls-remote --heads origin polysizer-refactor-2
3160e331ae5cf65b0c79af7020ec0626740e627f	refs/heads/polysizer-refactor-2
$ git -C /Users/josystem/Work/jo-loans merge-base --is-ancestor \
    3160e331ae5cf65b0c79af7020ec0626740e627f polysizer-refactor-2 ; echo $?
1   # false: the STALE LOCAL branch does not contain the integration commit
$ git -C /Users/josystem/Work/jo-loans merge-base --is-ancestor \
    3160e331ae5cf65b0c79af7020ec0626740e627f origin/polysizer-refactor-2 ; echo $?
0   # true: the AUTHORITATIVE remote branch does
```

This is the exact production defect Packet 1 exists for, caught live: the
local branch is 137 commits behind and does not contain the integration
commit as an ancestor; `origin/polysizer-refactor-2` does. The fixed
`reconcile_external_integration` resolves ancestry against the remote,
never the stale local ref.

Ref snapshot before, the run itself, and the ref snapshot after:

```
$ git -C /Users/josystem/Work/jo-loans for-each-ref > "$SCRATCH/for-each-ref.before.txt"

$ .venv/bin/hermes-orchestrator --repo-root /Users/josystem/hermes-orchestrator \
    --state-dir "$SCRATCH" integration-reconcile \
    --project pr2 --issue 1ALL-3275 \
    --event-id fable_ready-1all-3275-b9a5874bc865-20260915T082100 \
    --integration-sha 3160e331ae5cf65b0c79af7020ec0626740e627f \
    --integration-branch polysizer-refactor-2 \
    --review-evidence-file /Users/josystem/Work/pr2-d1-formal-review-b9a5874b.md \
    --review-evidence-sha256 9c61f9379494d0d82267a1b12779512d85477a96a793c4adb0dabd9e8966db1b \
    --thread 01a08ce9-a812-7d01-b9e4-86ab81af1e3d --generation 1 \
    --json
{"issue_id":"1ALL-3275","merge_sha":"3160e331ae5cf65b0c79af7020ec0626740e627f","reason":"external integration; review evidence /Users/josystem/Work/pr2-d1-formal-review-b9a5874b.md sha256 9c61f9379494d0d82267a1b12779512d85477a96a793c4adb0dabd9e8966db1b; reviewer 01a08ce9-a812-7d01-b9e4-86ab81af1e3d:1","review_id":"review:pr2:fable_ready-1all-3275-b9a5874bc865-20260915T082100","state":"externally_integrated"}
$ echo $?
0

$ git -C /Users/josystem/Work/jo-loans for-each-ref > "$SCRATCH/for-each-ref.after.txt"
$ diff "$SCRATCH/for-each-ref.before.txt" "$SCRATCH/for-each-ref.after.txt" ; echo $?
0   # byte-identical -- zero repository refs changed
```

Obligations settled in the scratch copy (queried after the run, against
`$SCRATCH/state.db` only):

```
reviews:            review:pr2:fable_ready-1all-3275-b9a5874bc865-20260915T082100
                     state=externally_integrated pr_number=0
                     reviewed_sha=b9a5874bc865d5b8dbafe0856801f99189b9ef7f
                     merge_sha=3160e331ae5cf65b0c79af7020ec0626740e627f
wake_deliveries:     state: delivered -> completed (reviewer slot freed)
events:              review.externally_integrated, already_done_recovery=true,
                     integration_remote=origin,
                     integration_remote_ref=origin/polysizer-refactor-2,
                     integration_remote_head_sha=3160e331ae5cf65b0c79af7020ec0626740e627f
control_operations:  review.externally_integrated:review:pr2:...082100
                     outcome=externally_integrated, pr_number=null,
                     activation={"state":"not_applicable","reason":"externally
                     integrated; no merge pull request"},
                     lease={"writer_role":"fable","writer_ref":null,
                     "submitted_candidate_sha":null}
worktree_leases:     lease 2022057a822540efbf6a7ed5d96b3cb7 writer_role: sol -> fable
admitted_issues:     1ALL-3275 state unchanged: done (no CAS -- already-done recovery)
work_claims:         aa2397cbbb5e4009b564b413c7798a68 state: closed (unchanged)
lead_assignments:    423ab0e791d34eb3885ca6d3669a26ec state: acknowledged -> superseded
```

A second run with identical arguments against the same scratch copy
returned the same JSON, exit `0`, and left `review.externally_integrated`
at exactly one event (idempotent replay, no further writes).

**Caveats:**

- This is the ALREADY-DONE recovery branch (`admitted_issues.state` was
  already `done`, with durable completion provenance from a real
  operator `issue.completed` event whose `evidence` field already named
  both the candidate and integrated-commit shas). That branch performs NO
  queue CAS and, per `reconcile_external_integration`'s own control flow,
  NEVER calls the Linear-projection collaborator (`_project_external_
  integration_fail_soft` and the `ExternalEffectStore.begin_in` journal
  are both under `if not already_done:`, skipped here) -- so this run made
  zero Linear/GitHub network calls, live or otherwise, by construction
  before it was ever started; `--state-dir` alone does not need to isolate
  anything here since nothing external was ever going to be reached on
  this code path. A NOT-already-done issue's proof would additionally need
  to confirm the same isolation before running, since that path does
  journal a Linear-projection intent (though still never a live call
  inside the transaction).
- The `worktree_leases`, `work_claims`, and `lead_assignments` writes above
  are internal `hermes-orchestrator` bookkeeping rows in the (scratch copy
  of the) state database -- never a mutation of the real git checkout or
  any GitHub/Linear resource.
