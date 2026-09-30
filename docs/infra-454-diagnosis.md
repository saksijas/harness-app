# INFRA-454 diagnosis: why merged issues stay in development

Evidence comes from a read-only `.backup` copy of the live state DB, taken
2026-09-22 ~23:53Z, schema 131. No command wrote to live state.

## Summary

Since INFRA-408 merged (2026-09-21T20:09Z), **53** candidate merges reached a
`settled` `merge_settlements` row. **2** completed on their own.
**51 (96%)** were held short of Done by a check on the **issue's own
roadmap node**. Every one of the 51 then needed a Coordinator or operator to
finish it by hand. That covers today's ten and the nine named in the Linear
comment.

The class is **"the issue's own graph node is treated as outstanding work of
that same issue"**. Two checks do this, and together they cover 100% of the
drift:

| Class | Where | Count since 408 | Shape |
|---|---|---|---|
| **B. Finalizer holds on the issue's own running node** | `terminal_ownership.settle_issue_ownership_in` -> `_work_node_active` (`terminal_ownership.py:781`, called at `:1015`) | **49** | own node `running` (bound or unbound). The finalizer holds `work_node_active:<own node>` BEFORE retiring anything, so the assignment and claim stay live. The barrier then reports assignment + claim (+ node) and holds the issue at `review`. |
| **C. Barrier holds on the issue's own unbound node** | `residual_completion._observe_work_nodes` (`residual_completion.py:668`) via `graph_lifecycle._issue_bound_node_row` (`graph_lifecycle.py:6219`) | **2** (INFRA-426, INFRA-427) | own node `planned` with no `work_node_bindings` row. The finalizer does not hold on `planned`, so it retires the assignment and claim. But the INFRA-408 skip only recognises a *bound* node, so the node itself is the one remaining residual. |
| A. Completed automatically | n/a | 2 (INFRA-409, 1ALL-3361) | bound node, not `running` at merge |

Of the 49 held merges in class B (48 distinct issues; 1ALL-3469 merged
twice), 40 had an **unbound** own node and 9 had a **bound** one. Live
counts show that most issue nodes are unbound: 103 of the 107
`planned`/`running` nodes that carry a `work_nodes.issue_id` have no
binding row. That makes class C the latent default once class B is fixed.

### Currently drifted (live, un-repaired)

- **1ALL-3537**: review `merged` (885d93c1), settlement `settled`, issue
  `review`, node `roadmap:pr2:1all-3537` `running` and unbound. Held twice as
  `ownership_held:work_node_active:roadmap:pr2:1all-3537`. The last hold was
  23:36:13Z, from the INFRA-408 maintenance re-drive.

### How the ten hand-settled today were closed

INFRA-445, 476, 428, 426, 427, 479, 386, 416, 394 and 382 all went to
`done` at `2026-09-22T23:40:35.000000+00:00`, with their nodes following at
23:40:46-50Z. The issues have **no `issue.completed` / `issue.transitioned`
event**. That means raw SQL: the finalizer was bypassed, which is why their
assignments and claims are still live (see INFRA-493 below).

## Lifecycle transitions: writer and trigger

| # | Transition | Writer (file:line) | Trigger |
|---|---|---|---|
| 1 | review `approved` -> `merged` | `ReviewService._finish_proven_transition` -> `_transition(record, "merged")` (`reviews.py:8956`), from `_settle_proven` (`reviews.py:8712`) | Merger's proven merge (guarded or externally merged) |
| 2 | merge effect completed: `merge_settlements` -> `settled` | `MergeSettlements.mark_merged` / `mark_settled` (`settlement.py:326`, `:350`) | settlement tail right after 1 |
| 3a | assignment retired, claim closed, replay holds released | `terminal_ownership.settle_issue_ownership_in` (`terminal_ownership.py:938`); writes at `:1184` (`claims.close_in`) and `:1191` (`assignments.retire_terminal_in`) | `ReviewService._settle_ownership_before_done_in` (`reviews.py:15381`), inside `_completion_pre_check` (`reviews.py:15314`), on the Done CAS connection |
| 3b | issue `review` -> `done` | `ReviewService._transition_after_merge` (`reviews.py:1800`) -> `QueueService._apply_transition` DONE branch (`queue.py:659`), gated by `CompletionBarrier.check_in` (`completion_barrier.py:223`) -> `residual_completion.observe_residuals` | `_project_after_merge` (`reviews.py:15447`) after 2; replayed by `reconcile_terminal_ownership` (`reviews.py:7143`) on every daemon maintenance tick (`cli.py:4963`, INFRA-408) |
| 4 | graph node -> `done` | `graph_lifecycle.complete_bound_node_in` (`graph_lifecycle.py:6394`), called by `queue.py:523` / `:742` in the same transaction as 3b | the Done write itself |
| 5 | workstream (worktree lease) released | `ReviewService._settle_development_lane` (`reviews.py:15603`) -> `WorktreeLeases.request_cleanup` + `WorktreeCustodian.reclaim_requested` | only after 3b succeeds (`_project_after_merge`) or after a residue settlement |

Order inside the one Done transaction: 3a (finalizer) -> barrier -> 3b ->
4. Class B breaks the chain at **3a**. Class C breaks it at **the barrier**.
Either way 3b, 4 and 5 never run, and the transaction commits only the
`completion_held` marker.

### Why a node is `running`

Nodes are set `running` by `work_graph.node_upserted` (the
`WorkGraphStore.upsert_node_in` writer, `project_work_graph.py:~860`) when
the lane starts. For example, `roadmap:ao-445` went `planned` -> `running` at
04:33:30Z, the same second its assignment was published. `running` therefore
means "this issue is being developed". That is the normal state of the
issue's own node at the moment its candidate merges, which makes class B the
default outcome of every merge.

### Why the node is often unbound

`work_node_bindings` rows exist only where a lead ran `work-graph bind`.
Roadmap import and upsert set `work_nodes.issue_id` but do not bind. So
`complete_bound_node_in` also **never completes an unbound node on Done**.
That is why the Coordinator had to set every node `done` by hand after
setting the issue `done` (transition 4 is missing for the unbound majority).

## Was INFRA-408 supposed to cover this, and why did it miss?

Yes, and it was aimed at exactly this. INFRA-408 did two things:

1. It made `residual_completion._observe_work_nodes` skip "the node the
   issue's own Done write settles".
2. It wired `reconcile_terminal_ownership` into the daemon tick so the
   merged+settled drift is re-driven every pass.

It missed for two reasons, one for each class:

- **Class B (49/51): it fixed the barrier but not the finalizer that runs
  before it.** INFRA-322's `settle_issue_ownership_in` has its own copy of
  the node check (`_work_node_active`: any `running`/`blocked` node with
  this `issue_id`). It returns `held` with zero writes before the barrier
  is consulted. INFRA-408's skip never ran for these issues. The re-drive
  did run (1ALL-3537's second hold at 23:36Z is the 408 tick), but each
  pass hit the same finalizer hold, so it converged on nothing. INFRA-408's
  own test seeded the node `planned`, which the finalizer ignores, so the
  running shape was never exercised.
- **Class C (2/51): its "own node" identity requires a binding row.**
  `_issue_bound_node_row` joins `work_node_bindings`, but most issue nodes
  have none. The 408 notes called "a sibling node with no binding"
  outstanding work. In live data an unbound node carrying the issue's id is
  the issue's own node: no issue has two nonterminal nodes (INFRA-439 has a
  cancelled `roadmap:ao-` plus `roadmap:ao-439`; INFRA-388 has two `done`).

## Is the ticket premise right? What is already delivered?

- **"Close the candidate's assignment and work claim on a merged verdict"
  (comment): already delivered** by INFRA-322 (`settle_issue_ownership_in`
  before the barrier). It did not fire because of class B. The comment
  describes the symptom (assignment `published`, claim `active`), not the
  cause.
- **"Advance when GitHub reports the PR merged" (body): not needed, and a
  second writer.** Every one of the 51 already had the durable facts: a
  `merged` review with `merge_sha` and a matching `settled` settlement.
  INFRA-408's pass already selects them (`projection_drift_issues`).
  Adding a GitHub read would add a writer next to the one that exists.
- **1ALL-3358/3359/3360/3282/3538/3567 "qa_rejected but merged": the premise
  is partly wrong.** Each review *was* recorded `merged` and its
  settlement `settled`. Each was first stuck by class B, the same as
  everything else. Hours later, INFRA-249's `escalate_ci_failure_in`
  (`reviews.py:13404`) turned the post-merge CI failure into rework:
  review `merged` -> `qa_rejected`, issue -> `in_development`, and a
  correction delivered to the lead. That is designed behaviour ("CI
  failed on the merged head, the lead owes a fix"), not drift. Treating it
  as `done` would discard the delivered correction. **Operator decision,
  recommendation: keep it.** The issue completes when the corrective
  candidate merges, or through `queue-complete` with a disposition when the
  fix is rehomed (as 1ALL-3282's ruling did). This slice does not touch it.
- **1ALL-3282 "paused while under verdict": not reproduced as a live
  gap.** The `paused` came from an operator recovery transition on
  2026-09-16. The approval moved it `paused -> review` automatically at
  2026-09-22T02:50:35Z. No admitted issue is `paused` in the snapshot. No
  code change is proposed for it without a live instance.

## INFRA-493 (stale assignments re-offered for done issues)

It has the **same root cause for 8 of the 20** done issues that still hold a
live assignment: INFRA-382, 386, 394, 416, 428, 445, 476 and 479.

1. Class B held the finalizer, so their assignment and claim were never
   retired.
2. The hand settle used raw SQL and bypassed the finalizer.
3. The legacy-residue half of `reconcile_terminal_ownership` calls the
   finalizer with `close_claims=False` (`reviews.py:7214`). It refuses
   `active_claim:<own claim>` for each of them (simulated on the scratch
   copy).

This fix stops new cases, but it does **not** clear these 8. That refusal is
a deliberate INFRA-322 rule, pinned by
`test_terminal_ownership_flow.py::test_scenario9_legacy_residue_settles_and_refusals_hold`
("Refusal 2"). Changing it belongs to INFRA-493. **Recommendation for
INFRA-493:** make the residue pass close the retiring-epoch claim
(`close_claims=True`). The epoch and continuation proofs already protect a
continuation's claim.

The other 12 are different shapes: 8 `no_settled_merge`, plus
`continuation_claim_unproven`, `nonterminal_packet` and `nonterminal_review`.

## The categorical fix (next commit)

One rule, "an issue's own node is settled by the issue's Done write, so it
is never outstanding work of that issue", applied at the single place that
names the node:

1. `graph_lifecycle._issue_bound_node_row` returns the issue's own node:
   the node bound to `issue:<id>`, or else the one node carrying
   `issue_id=<id>` with no binding at all (implicit `manual` policy). A
   cancelled node is never the own node.
2. `terminal_ownership._work_node_active` skips the node
   `node_settled_by_issue_completion_in` names. This is the same function
   the barrier's skip already uses, so there is no second copy of the rule.

This fixes class B through (2), and class C and the missing transition 4
through (1). No new state, table, command or writer: the existing
`reconcile_terminal_ownership` tick converges every drifted issue, including
1ALL-3537, and the Done write completes the node.
