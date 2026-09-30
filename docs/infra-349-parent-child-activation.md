# INFRA-349: a planned child never pre-empts its own parent's activation

## The production defect (runtime 02ffd972, 2026-09-15 16:55 UTC)

`scheduler.graph_snapshot(connection, 'pr2', activating_issue='1ALL-3046')`
returned an empty `selected_issue_ids`, so `cells._activate_issue_body`
refused the ACK of assignment `cf0276af…` although its cell, session and
lease all matched. The graph had:

- `roadmap:pr2:1all-3046`, bound to `issue:1ALL-3046` (queued, being
  activated), with seven `file:` claims;
- planned packet `0ec224d5…` on the SAME issue, bounded to those seven
  files (the Builder had planned the child before the parent activated).

`select_dispatch` orders packets before issues before roadmap nodes. The
planned child was `dispatch_eligible` (nothing in `build_graph` gated it
on its parent), was selected first, took the seven claims, and the
parent's alias was skipped for "claim conflict with selected
packet:0ec224d5…". A child had pre-empted the activation that alone could
ever start it.

## The fix: two composed rules in the existing graph and selection

1. **A child cannot launch outside its parent's active execution**
   (`project_work_graph.build_graph`, packet branch of the eligibility
   loop). A planned packet whose parent issue's derived state is not
   `running` (`in_development`) is parked with
   `waiting for parent issue <id> activation (currently <state>)` and is
   never `dispatch_eligible`, never in `graph.eligible`, never a
   selection candidate. This makes the graph agree with the admission
   gate, whose `guard` already refuses such a reservation through
   `issue_execution_active`. It also covers the D2 fixture: a correction
   packet on an issue whose candidate is in Merger custody (`review`) no
   longer appears dispatchable.
2. **A child's claims never conflict with its own parent.**
   `_find_claim_conflict` skips a claim-holding packet of the node's own
   issue (mirroring the same-issue exemption
   `_find_cross_executor_conflict` already applied in the other
   direction), and `select_dispatch`'s per-round `claim_owner`
   bookkeeping ignores a shared claim between a packet and a node of
   the same issue (`_same_issue_parent_child`).

Everything else is unchanged: a packet of a DIFFERENT issue still parks
an overlapping alias, pause/capacity/lane checks are untouched, and
assignment replay is unaffected. Regression:
`tests/test_parent_child_activation.py` proves the composed ACK predicate
(`cells._graph_selected_issue`) with a planned child plus the seven-file
overlap, normal child reservation once the parent is active, the
queued/review parking, and the preserved cross-issue conflict.

## Live recovery (PR2 Helper, after deployment)

After the fix deploys, activation of `1ALL-3046` succeeds on the next
ACK. The planned packet `0ec224d5…` then has one of two truthful
dispositions through the ledger operations documented in
`docs/infra-349-packet-retire-adopt.md`:

- the native child `aef1e1a7e7399404b` (invocation
  `toolu_015pcwRTegaBHLZ1PWfqddrV`) is still running: `adopt_packet`
  binds the planned packet to that live invocation through the shared
  reservation core (post-launch measurement recorded honestly);
- the child has already finished: `retire_packet` retires the
  never-reserved/unbound planned packet with a reason (the packet was
  never reserved or bound to the invocation — retirement makes no
  claim about whether the native child itself ran or touched the
  work; the operator may additionally record the known invocation via
  `observed_invocation` on `SubagentPackets.retire`), and any real
  output is handled through ordinary review of the parent, never a
  fabricated packet acceptance.

No reserve-then-fail, no raw `state.db` edit, no duplicate launch.
