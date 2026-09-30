# INFRA-454 candidate notes

Merged candidates now take their issue to Done by themselves. The issue's
graph node, assignment, claim and lane go with it. The evidence and the
root-cause classes are in `docs/infra-454-diagnosis.md`.

## Scope, stated plainly

The change is not limited to merged candidates. The rule lives in
`_issue_bound_node_row`, which every Done write reads, so it reaches
**every** Done write:

- the fresh merge (`_project_after_merge`) and the daemon tick
  (`reconcile_terminal_ownership`);
- `queue-complete`;
- `completion-dispose` (obsolete and rehome);
- a QA pass;
- acceptance satisfy.

Behaviour that changes for an issue whose own node is unbound (the
majority of live nodes):

- `queue-complete` on an issue with no review at all now completes the
  issue and its node. Before, the lone node was a residual and the call
  refused `ScopeRequired`.
- An obsoleted or rehomed issue's own node now goes `done`, not
  `cancelled`, and so **releases its dependents**. Live: 21 unbound open
  nodes that carry an issue id have outgoing edges.
- Bound nodes (`issue:<id>`) already behaved exactly this way since
  INFRA-349. The change extends the same behaviour to the unbound shape;
  it adds no new behaviour class.

This is an accepted operator decision (critique 69e60c9c, finding 2).

## What changed

The fix applies one rule at the one place that names the node: **the
issue's own roadmap node is completed by the issue's Done write, so it is
never outstanding work of that same issue.**

1. `graph_lifecycle._issue_bound_node_row` now returns the issue's own
   node. That is the node bound to `issue:<id>` as before. When no node is
   bound, it is the one non-cancelled node that carries `issue_id=<id>` and
   has no binding row, under the implicit `manual` policy. Two or more such
   nodes are ambiguous, so the function names none of them and each keeps
   blocking. **Accepted decision:** a lone unbound node carrying the issue
   id is taken as the issue's own node, even if someone meant it as
   separate work. Live: 0 of the 264 nodes that carry an issue id are
   anything other than that issue's own roadmap node. Only INFRA-388 and
   INFRA-439 carry more than one node, and both are handled (INFRA-388:
   bound + unbound, both done; INFRA-439: a cancelled stray plus the
   planned own node). The only writer of such nodes is
   `WorkGraphStore.upsert_node_in` (`project_work_graph.py:911`); no
   correction or CI-repair path creates work nodes. Separate work under
   one issue is expressed by binding it (a `verification:<gate>` node
   still blocks) or by a separate issue. All three readers go through this function:
   - `complete_bound_node_in`, the Done write. This means the unbound
     majority of nodes now reach `done` together with their issue.
   - `node_settled_by_issue_completion_in`, which is INFRA-408's
     residual-inventory skip.
   - The finalizer (next item).
2. `terminal_ownership._work_node_active` now skips the node that
   `node_settled_by_issue_completion_in` names. INFRA-322's finalizer held
   on the issue's own `running` node before it retired anything. That hold
   stranded 49 of 53 settled merges after INFRA-408, which fixed only the
   barrier that runs after the finalizer.

No new state, table, command, event, writer, or daemon step. The existing
`reconcile_terminal_ownership` maintenance pass now converges the class. On a
copy of the live DB, it settles 1ALL-3537, which is still drifted, with zero
residuals left.

## Per-operation contract

- **Entry point.** The same three as before: the fresh merge
  (`_project_after_merge`), the daemon tick
  (`reconcile_terminal_ownership`), and `queue-complete` /
  `completion-dispose` (both through `complete_bound_node_in`).
- **State change.** For a merged review (the authority is below):
  - the finalizer retires the assignment and closes the claim;
  - the barrier is clear;
  - the issue goes to `done` with its `issue.transitioned` event;
  - the own node goes to `done` with its `work_graph.node_state` event;
  - lane cleanup is requested;
  - the Linear Done projection is journaled.
- **Authority.** On the daemon tick, the reconcile selector picks only a
  merged review whose settlement is `settled`. On the fresh merge path,
  the authority is the proven `merged` review itself, not the settlement
  state: the finalizer answers `no_settled_merge` and lets Done proceed,
  and what holds Done while the lane is still live is the live
  assignment and claim. So a merged review with a settlement in
  `recorded`, `merging`, `merged` or `failed` and no live lane completes
  on the fresh path. Bound manual nodes already completed this way.
- **Identity.** The own node is either the bound node (`execution_node =
  issue:<id>` and `work_nodes.issue_id = <id>`, first by `node_id`) or the
  single unbound, non-cancelled node with `issue_id = <id>` in the
  project. It is never picked by title or by state.
- **Retry.** Idempotent. A done issue is no longer drift, a done node is a
  no-op, and the replay test asserts zero writes.
- **Refusal.** Unchanged, and still visible:
  - Any other active node of the issue holds as
    `ownership_held:work_node_active:<node>`.
  - A `review_merged` policy that is short of its proof still defers.
  - A settlement that is not `settled` is never selected by the daemon
    tick's reconcile selector (see Authority for the fresh merge path).
  - Every hold is recorded as a `completion_held` marker.
  - Clearing an ambiguity hold (two or more non-cancelled unbound nodes
    of the issue): `work-graph set-state <extra node> cancelled|done`
    (unbound, so no bound-issue guard applies), then the next tick
    converges. Not `completion-dispose`: that completes the issue
    directly through `queue.complete`, skipping the finalizer, and with
    an ambiguous pair it leaves both nodes open because
    `complete_bound_node_in` names neither.
  - The ambiguity hold is not a new fail-closed state. It is a strict
    subset of the pre-fix hold, in which one node already held.
  - `done` nodes count toward the ambiguity (`state != 'cancelled'`,
    `graph_lifecycle.py:6268`), kept on purpose: excluding them would
    widen the accepted decision above to "own node done + a lone
    follow-up node", which would then be completed as the own node. The
    shape this leaves stuck is a second-round issue with an old `done`
    unbound node plus its current running one; it holds as class B and
    is cleared by the `set-state` command above. Live instances: 0.

## Tests

`tests/test_merged_lifecycle_drift.py` uses the live shapes. The node is
upserted the way `work-graph upsert` leaves it, the development claim is
linked to a `published` assignment, and there is a registered lease. Each
case runs through `reconcile_terminal_ownership`.

- Class B unbound (INFRA-445), class B bound (INFRA-386), and class C
  (INFRA-426) each converge in one pass. Each checks: issue done with one
  done transition, node done, assignment superseded, claim closed, one
  `ownership.terminal_settled`, cleanup requested, and Linear Done. The
  replay writes nothing.
- A settlement in `recorded`, `merging`, `merged` or `failed`: the pass
  selects nothing and every table is unchanged.
- A CI-escalated merge (1ALL-3538/3567, `qa_rejected` + `in_development`)
  is left alone.
- A second running node of the same issue still holds, with zero ownership
  writes, and the hold reason is recorded.
- A cancelled stray node with the same issue id (INFRA-439's shape) does
  not hide or block the own node.

`tests/test_terminal_ownership.py::test_holds_on_running_work_node` pinned
the drift shape itself: a lone unbound running node, expected to hold. It
is replaced by two tests:
- `test_holds_on_a_running_work_node_other_than_the_issues_own`: two
  nodes, so the hold survives for real extra work;
- `test_the_issues_own_running_node_does_not_hold`: the live shape now
  settles.

## Not done here: operator decisions

1. **CI-escalated merges (INFRA-249).** 1ALL-3538 and 1ALL-3567 sit in
   `in_development` after merging because a post-merge CI failure was
   escalated to the lead as rework. The ticket body would count them as
   done. **Recommendation:** keep INFRA-249's behaviour. The issue completes
   when the corrective merges, or through `queue-complete` with a
   disposition when the fix is rehomed.
2. **INFRA-493 (stale assignments on done issues).** It has the same root
   cause for INFRA-382, 386, 394, 416, 428, 445, 476 and 479. They were
   hand-settled by raw SQL, so the finalizer never ran. This fix stops new
   cases but does not clear these 8: the legacy-residue pass uses
   `close_claims=False` and refuses `active_claim`, as pinned by
   `test_terminal_ownership_flow.py::test_scenario9...` "Refusal 2".
   **Recommendation for INFRA-493:** close the retiring-epoch claim in that
   pass. The epoch and continuation proofs already protect continuations.
3. **Paused issues with a live wake.** There is no live instance to fix.
   1ALL-3282 left `paused` on its own approval at 2026-09-22T02:50Z, and
   nothing is `paused` now.

## Other test edits

`tests/test_residual_completion.py` (its `_seed_work_node`) and two tests
in `tests/test_completion_barrier.py` (`..._rescoped_under_obsolete` and
`..._rescoped_under_new_scope`) seeded a lone unbound node as their example
of outstanding work. Under this fix, that shape is the issue's own node. They
now bind the node to a verification gate, which is genuinely outstanding,
so their assertions are unchanged. The binding is seeded through
`bind_node_in` (executor `verification:gate`, the full eight-key
`verification_receipt` policy), so it is a shape production can write. A
terminal node is bound while nonterminal and then moved, because
production refuses to rebind a terminal scope. The lone unbound shape gets its own tests:
`test_the_issues_own_unbound_node_is_not_a_residual` and
`test_two_unbound_nodes_of_the_issue_are_both_residuals`.

## Other notes

- **Pre-existing cross-project read.** `_work_node_active`
  (`terminal_ownership.py:808-813`) reads active nodes by `issue_id`
  across all projects, while the own node it skips is project-scoped.
  Not a regression and not changed here. Live: 0 issue ids carry nodes in
  more than one project, and `admitted_issues.issue_id` is the primary
  key.

## Follow-up (not in this change)

**CI-failure escalation after an immediate Done.** Done now happens at
merge, so INFRA-249's post-merge CI escalation usually reopens the issue
from `done` (`escalate_ci_failure_in` allows `done -> in_development`).
Nothing reopens the node: it stays `done` with its dependents released
while the issue is back in development. 1ALL-3538 shows this live. This
should be its own issue: the escalation should reopen the own node
through the same `_issue_bound_node_row` rule.

## Critique (69e60c9c) disposition

| # | Finding | Class | Disposition |
|---|---------|-------|-------------|
| 1 | A lone unbound node is always taken as the issue's own node | Decision | Accepted. Stated under "What changed" with the live count (0 of 264) and the one writer (`project_work_graph.py:911`). |
| 2 | The barrier change reaches every Done write, not only merged+settled | Decision | Accepted. New "Scope, stated plainly" section: queue-complete with no review, obsolete/rehome now `done` and releasing dependents (21 live), bound nodes since INFRA-349. |
| 3 | "Not settled is never selected" is wrong on the fresh merge path | Minor | Fixed in the notes: the fresh-path authority is the proven `merged` review, held by the live assignment/claim. |
| 4 | Wrong clearing command for the ambiguity hold | Minor | Fixed in the notes: `work-graph set-state <extra node> cancelled\|done` then the next tick, not `completion-dispose`. |
| 5 | `done` nodes count toward the ambiguity | Minor, decision | Kept. Reason and the stuck second-round shape (0 live) recorded under Refusal. |
| 6 | Seeded verification bindings are not production-shaped | Minor | Fixed in the tests: both helpers bind through `bind_node_in`; assertions unchanged. |
| 7 | Cross-project read in `_work_node_active` | Minor, pre-existing | Recorded under "Other notes"; 0 live collisions. |
| 8 | CI escalation reopens the issue but not its node | Minor, follow-on | Recorded as a follow-up for its own issue; 1ALL-3538 live. |

No production-code change came from the critique.

## Suite results

Run through the heavy lock wrapper:
- Every suite that touches work nodes, completion, ownership or reviews
  (43 files), plus `tests/test_cli.py`.
- Branch: 2422 passed and 34 failed in the 43 files. `test_cli.py`: 2
  failed.
- The same 43 files on a clean `origin/main` worktree (since removed) fail
  the identical 34. They are mostly `build_graph() missing slot_limit`
  TypeErrors, `BindingClaimOverlap` and `ResidualDispositionRefused`: the
  five `*same_scope*` barrier tests, `test_graph_claims_capacity` (7),
  `test_task_completion_successors` (3), `test_queue_add_bound` (3),
  `test_work_graph_cli` (4), `test_graph_verification_evidence` (3), and
  others.
- `test_cli.py`: the two known failures,
  `test_orchestrator_workspace_ensure_reconciles_a_title_only_suffix_change`
  and
  `test_candidate_ready_still_refuses_a_genuine_mismatch_after_partial_settlement`.
- No failure is new.
