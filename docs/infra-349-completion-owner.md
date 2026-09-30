# INFRA-349 — the one completion owner for an issue-bound roadmap node

## The fixture, preserved

Production acceptance fixture (2026-09-15 16:25 UTC): supported completion
disposition `a4993fc1db4948ecabe3f8a0ab479518` settled admitted issue
INFRA-280 to done after verified PR274/runtime76. Its bound roadmap node
(`roadmap:ao-280`) nevertheless stayed `planned`: the disposition durably
resolved the issue's own blocking `work_node` residual
(`residual_completion._observe_work_nodes` -- a roadmap node bound to an
issue, sitting non-terminal, is itself a residual that must be explicitly
disposed of or independently completed before the issue can reach done)
without ever writing to `work_nodes` itself. So `roadmap:ao-349`, bound to
successor issue INFRA-349 and waiting on `roadmap:ao-280` through a
`work_edges` prerequisite, stayed parked despite Linear and the issue path
both already reading INFRA-280 as Done. The coordinator's only way out was
an explicit `work-graph set-state roadmap:ao-280 --state done` -- a SECOND,
manual completion writer racing (and disagreeing with, until run) the
issue's own durable state.

This document records that history unchanged. Nothing below rewrites what
happened; it records the ONE shared mechanism that now makes it
structurally unnecessary going forward.

## Every completion owner that existed before this change

An admitted issue reaches `done` durably through exactly these writers,
every one of them a real, already-shipped production path:

1. `QueueService.complete` (`src/hermes_orchestrator/queue.py`) -- the
   explicit operator/`queue-complete` completion, and the follow-on
   completion a `new_scope`/`obsolete` residual disposition's own CLI
   handler (`cli._completion_dispose`) issues once the disposition itself
   is durable.
2. `QueueService._apply_transition`'s `IssueState.DONE` branch -- the
   ONE shared write beneath `transition`/`transition_if`/`transition_if_in`,
   reached by `ReviewService._transition_after_merge` (the post-merge Done
   CAS reviews.py performs after a candidate merges) and by every other
   caller of those three methods.
3. `ResidualDispositionStore.apply_in` -- durably records an operator's
   disposition, but (module docstring, unchanged) NEVER itself decides the
   issue is done and NEVER writes `admitted_issues` or `work_nodes`; it is
   not a completion owner on its own; the issue's actual Done write still
   runs through (1) or (2) afterward, always in a SEPARATE transaction.

Before INFRA-349, the roadmap node bound to an issue (`work_node_bindings`
row with `execution_node = 'issue:<issue_id>'`, whose `work_nodes.issue_id`
names that same issue) had exactly TWO ways to ever reach `done`:

* `graph_lifecycle.reconcile_in`/`tick` -- an entirely separate, eventually
  consistent repair pass that completes a binding purely from its OWN
  independently observable evidence (a named `review_merged` review
  reaching `merged` at the exact bound SHA, or an exact
  `verification_receipt`). It has no idea the ISSUE itself reached done
  through an unrelated path (an operator's explicit completion, or a
  disposition waiving the very `work_node` residual the node itself is).
* `project_work_graph.WorkGraphStore.set_state` -- a fully manual,
  no-questions-asked write, the ONLY thing that ever closed the gap the
  fixture recorded.

Neither of these is itself an "issue completion" writer, so the roadmap
node's own `state` column and the issue's own durable state could --
and, per the fixture, did -- disagree indefinitely.

## The one shared helper

`graph_lifecycle.complete_bound_node_in(connection, project_key, issue_id,
*, evidence, now)` (`src/hermes_orchestrator/graph_lifecycle.py`) is now
called, on the SAME open connection/transaction, from every writer in the
numbered list above that actually performs the issue's own Done write:

* `QueueService.complete`, immediately after the `issue.completed` event
  and work-claim closure, still inside the same `database.transaction()`.
* `QueueService._apply_transition`'s `IssueState.DONE` branch, immediately
  after the work-claim closure there -- this single call site is what
  covers `transition`/`transition_if`/`transition_if_in` (and therefore
  `ReviewService._transition_after_merge`'s post-merge Done CAS) all at
  once; `reviews.py` itself needed no change.

`ResidualDispositionStore.apply_in` needed no call: it never durably
completes an issue, so it is never a Done-write site.

Behavior:

* Looks up the roadmap node bound to `issue:<issue_id>` in `project_key`
  (`execution_node` naming the issue AND the node's own `issue_id` column
  agreeing -- the identical identity proof `current_issue_binding_in`
  already required). No binding at all is the common case (most issues
  are not graph-bound) and is a silent no-op.
* An already-`done` node is idempotent -- no write, no event. Replaying an
  issue's completion (or reaching this after `reconcile_in` already closed
  the SAME node earlier in the SAME transaction) never double-writes.
* A `verification_receipt` policy is NEVER settled here: it is
  independent evidence that completes purely through its own attested
  receipt. A diagnostic `work_graph.completion_deferred` event records why
  the node stayed exactly as found.
* A `review_merged` policy settles here ONLY when the named review is
  already proven `merged` at the exact bound SHA (the identical proof
  `observe_binding` requires) -- an issue reaching done through an
  unrelated path is never, by itself, proof that specific review merged.
  When the proof is absent, the same diagnostic event is journaled and the
  node stays planned.
* Every other policy -- `manual`, the only remaining supported kind --
  completes immediately: the bound issue reaching done, on this
  connection, IS the explicit action a `manual` policy has always
  required. This is precisely the gap the fixture recorded: nothing else
  ever performed that action automatically before.
* The completed node's `work_graph.node_state` event carries `evidence`
  (and `reason`, the same string) verbatim -- the disposition id, merge
  sha, or completion evidence text the caller already had in hand --
  under the SAME event type and field shape `WorkGraphStore.set_state`
  and `graph_same_scope` already write, so a reader of a node's state
  history sees one vocabulary regardless of which writer produced a given
  row, and `ReviewService`'s own external-integration recovery (which
  already reads `work_graph.node_state` events for a `candidate_sha`/
  `integration_sha` pair by substring containment) needs no new reader.

Because this runs on the caller's own already-open connection inside the
caller's own `BEGIN IMMEDIATE`, there is no transaction boundary between
"the issue is durably done" and "the bound node is durably done" for a
caller to crash between -- a fault in the node write rolls back the issue
write too (proven in `tests/test_task_completion_successors.py::
test_node_write_failure_leaves_the_issue_not_done`, which injects exactly
that fault and asserts the issue never reaches done). This is also why no
new background writer was introduced: the existing `reconcile_in`/`tick`
sweep still owns exactly the evidence-driven completions it always did,
and now provably has nothing left to do for a node this helper already
closed (`tests/test_task_completion_successors.py::
test_restart_then_tick_never_re_signals_an_already_completed_node`).

## What `work-graph set-state` still covers

`WorkGraphStore.set_state` (`src/hermes_orchestrator/project_work_graph.py`)
stays the explicit, documented recovery path for a roadmap node with NO
issue binding at all -- a pure roadmap placeholder, or a node bound only
to a `verification:<gate_id>` evidence executor. For a node bound to
`issue:<issue_id>`, the issue's own durable state is now the sole
authority over whether that node is `done`, and `set_state` refuses
before any write whenever the requested state would disagree with it:

* `state == "done"` while the bound issue is not done -- refused with
  guidance to complete the issue itself (`queue-complete`,
  `completion-dispose`, or the review merge flow) rather than forcing the
  node done directly.
* any state other than `done` while the bound issue IS done -- refused;
  the node's completion is derived from the issue's own, not
  independently revocable.

Any other request on a bound node (a state that agrees with, or is simply
orthogonal to, the issue's done-ness -- e.g. parking it `blocked` while
the issue is still `in_development`) is unaffected and still writes
exactly as before. The CLI's `work-graph set-state` handler
(`cli._work_graph_set_state`) needed no change: it already turns any
`ValueError` from `store.set_state` into the same exit-2 refusal it always
did, so this refusal surfaces with zero cli.py edits.

The coordinator's original fixture-era `work-graph set-state
roadmap:ao-280 --state done` call is exactly the case this refusal now
makes unreachable in the first place -- by the time the issue is done, the
node already is too, and if it were not (issue still open),
`set_state ... --state done` on that same node is refused outright.

## Removed / redirected writers

* No writer was removed outright -- `reconcile_in`/`tick` keeps its exact
  existing evidence-driven scope (a `review_merged`/`verification_receipt`
  policy proving itself independently of any issue completion), and
  `WorkGraphStore.set_state` keeps its exact existing scope for an
  unbound node.
* `WorkGraphStore.set_state` is REDIRECTED (narrowed, not removed) for an
  issue-bound node: it no longer accepts a request that would create or
  perpetuate a disagreement with the issue's own durable state. It is
  never again the writer that closes a `manual`-policy issue-bound node --
  `complete_bound_node_in` is.
* No second background writer was added to "mirror" the issue's status
  into the graph on a delay; the one durable write happens once, in the
  issue's own transaction.

## Types / readers

* No new table, column, or event type. `complete_bound_node_in` writes
  `work_nodes.state`/`parked_reason` (already-existing columns) and
  appends the already-existing `work_graph.node_state` event type
  (previously written only by `WorkGraphStore.set_state` and
  `graph_same_scope`) plus one new, purely diagnostic event type,
  `work_graph.completion_deferred`, for the two cases a bound node
  legitimately stays planned despite its issue reaching done.
* `project_work_graph.build_graph` / `scheduler.selected_issue_ids` (the
  dependency-readiness and dispatch-selection readers) are unchanged --
  they already treat `work_nodes.state == 'done'` as the one true
  predecessor-satisfied signal; this work makes that column agree with
  the issue's own state in the same transaction, rather than changing
  what those readers look at.
