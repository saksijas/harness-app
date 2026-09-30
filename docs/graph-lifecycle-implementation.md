# Graph-driven work lifecycle

Roadmap nodes can now bind to admitted issue execution. The graph is the common
source for roadmap readiness, dispatch selection and completion drift. Issue,
assignment, packet, review, CI and verification records remain authoritative.
This implementation does not move active work or create issues implicitly.

## Execution contract

Use `work-graph bind --node-id roadmap:NAME --execution-node issue:ISSUE
--completion '{"kind":"manual"}' --expected-revision 0 --json` to bind an existing
roadmap node to its linked admitted issue in the same project. Revision zero
means no existing binding; updates require the current binding revision.

For NEW work, admit and bind in one transaction instead: `queue-add ISSUE
--project P --priority N --operator-instruction ID --roadmap-node roadmap:NAME
[--completion '{"kind":"manual"}'] [--expected-revision 0]` composes
`QueueService.admit_in`, the node's issue link and `graph_lifecycle.bind_node_in`
on one connection (INFRA-336, comments fbc26722/086c84b6), so the issue is never
visible to any dispatch owner without its graph prerequisites. A refusal
anywhere unwinds the admission, the link, the binding and their events; the
identical command replayed is idempotent, and a different completion policy at a
stale revision is refused rather than overwriting the established one. The four
mapped PR2 issues (M4/OLD-3148, M5A/OLD-3149, M5B/OLD-3152, final-quality/
OLD-3139) are admitted through this path. Standalone `work-graph bind` remains
for work that is already admitted.

The scheduler resolves that selection through the normal issue target operation:
lease, claim, immutable package and assignment commit together. All nonterminal
roadmap aliases for the issue must be ready. Their combined resource claims,
issue prerequisites, admission, capacity, project pause and system-intent gates
remain effective. Selection deduplicates execution identities and charges the
issue lane capacity. Idle dispatch repeats graph selection in the composing
transaction, so an earlier snapshot cannot authorize work after a gate changes.
A graph error refuses automatic dispatch instead of falling back to queue rank.

An unbound roadmap node is dependency-ready when appropriate but cannot dispatch;
it reports `missing execution binding`. Packet nodes keep their existing owner.
Roadmap bindings to packet, review, verification or rehearsal executors are
explicitly rejected until an adapter owns their complete execution transaction.

## Binding, transfer and lease authority (INFRA-371 correction 34c0d70b)

One transaction-local exclusive-claim authority,
`graph_lifecycle._exclusive_holders_in`, decides every operation that takes an
exclusive claim: `bind_node_in` (an INITIAL bind at `--expected-revision 0` and
a renewal alike), `transfer_resources_in`, and `WorktreeLeases.register_in`.
Each caller runs it on its own connection inside its own `BEGIN IMMEDIATE`, so
the check and the write it guards are one transaction and two competing
writers serialize on the SQLite writer lock: the second always observes the
first's committed holder row. Exclusive claims are `worktree` identities and
every other non-`file:` kind (`project_work_graph.exclusive_claims`); `file:`
edit scope is shareable across isolated worktrees and never refuses anything.
Worktree claims are compared as typed identities through
`exclusive_claim_overlap` and `WorktreeClaimResolver`, never by re-resolving a
path against the filesystem.

Holder classes, each read by one bounded statement, using the same terminal
classification `bind_node_in` and `build_graph` already share:

- a NON-terminal binding's held `claims_json` (terminal means the binding is
  exactly `issue:<X>`, the node's own `issue_id` is `X`, and `admitted_issues`
  records `X` in a terminal state; anything else stays live);
- another issue's live `worktree_leases` row (`state != 'reclaimed'`), by its
  stored `worktree_identity`;
- a `reserved` or `returned` `subagent_packets` worktree (a returned packet
  holds its claim until accepted/rejected/failed settles it), for ANY issue,
  including the caller's own -- there is no same-issue exemption from an
  exclusive worktree conflict.

Per operation:

| operation | holders checked | excluded | typed refusal |
| --- | --- | --- | --- |
| `bind_node_in` (initial bind and renewal) | bindings, leases, packets | this node; this issue's own lease | `BindingClaimOverlap` (`reason` `claim_overlap_with_other_binding`, `holders` names each binding/lease/packet holder; `worktree_identity_unprovable` when a `wt:legacy:` identity is on either side) |
| `transfer_resources_in` | bindings, leases, packets | source and destination bindings; the destination issue's own lease | `ResourceTransferRefused` `resource_overlap` / `worktree_held_by_lease` / `conflicting_reservation` (`worktree_identity_unprovable` as above) |
| `WorktreeLeases.register_in` | bindings, leases, packets | this issue's own bindings; this issue's own lease | `WorktreeHeldRefusal` (`code` `worktree_held_by_binding` / `worktree_held_by_lease` / `worktree_held_by_packet`, a `ValueError`); `WorktreeIdentityUnprovableRefusal` for an unprovable holder or for the composed backfill's refusal on another row (`WorktreeBackfillRefusal`, naming that row's id/checkout path when known) |

Every refusal happens before the operation's first write: no binding row or
revision, no `work_graph.binding_changed`, `claims_released`,
`resources_transferred`, `worktree.registered` or reseed event, no lease row and
no transfer receipt. The only part of `bind_node_in` still gated on an EXISTING
binding is the claim-retention union (an occupying execution keeps the prior
snapshot's claims across a narrowing renewal); the terminal-holder release
decision runs for a first bind exactly as for a renewal, so the first bind that
reuses a terminal holder's claim durably releases it (one `claims_released`
event, the historical binding's revision bumps once). Retry and
expected-revision behavior are unchanged: an identical established binding is
returned untouched, a different binding still needs the exact current
revision, and an exact transfer replay returns its original receipt with zero
writes. Standalone `work-graph bind` therefore remains the entry for
already-admitted work; it can no longer first-bind a worktree or shared
resource a live binding, another issue's lease or an unsettled packet holds,
in either ordering of a race with lease registration or packet reservation.

## Completion contract

To declare that a node's deliverable is a particular reviewed merge, bind with
`{"kind":"review_merged","review_id":"REVIEW_ID","reviewed_sha":"EXACT_SHA"}`.
The review must already exist for the linked issue and project. Reconciliation
requires that exact review in `merged` state with a recorded merge SHA. This
policy declares merged scope; it does not declare application acceptance or QA
complete. Existing issue acceptance, CI, verification and Completion Check gates
continue to decide issue completion. No optional preview becomes a new graph gate.

A binding records a hash of its scope: project, issue, deliverable,
authorization, optionality, owner role and claims (not the display title). Editing that scope invalidates
the binding until explicit renewal. Progress-state changes do not change scope.
Legacy display links retain manual completion; no automatic policy is inferred
from `issue_id`. Terminal nodes are never rebound or automatically reopened.

The completion barrier reconciles explicit policies in its own transaction before
observing residual scope. A merged roadmap deliverable therefore cannot circularly
block the issue whose merge proves it complete. Other manual scope remains a
blocker. Completing bound roadmap scope does not terminate the issue's execution
identity or skip its remaining checks.

## Repair and inspection

Every committed domain event performs exactly one constant-cost write: it
advances `work_graph_repair.event_watermark` (INFRA-336 finding 3). No
producer transaction ever walks the bindings. `work-graph reconcile` and the
daemon maintenance tick are the only walkers: each tick processes at most
`limit` (64) bindings whose `checked_sequence` is behind the watermark,
ordered by `checked_sequence, node_id`, and stamps each one with the
watermark it observed. A durable 60-second repair sweep re-examines bindings
even when no producer emitted an event; it is bounded too, continuing
strictly after `work_graph_repair.sweep_cursor` and wrapping around, so a
quiet ledger with more than `limit` non-completing bindings still reaches
every binding (coordinator note 6742057a). The watermark, the sweep cursor
and each binding's `checked_sequence` persist across restarts; the former
`work_graph_dirty` queue is dropped by migration 0104.

Each completion uses a compare-and-set and journals the binding revision,
the scope revision hash, the exact review evidence, and an honest causation
record (finding 4): `evidence_sequence`/`evidence_event_id` name the exact
`review.merged` event for the bound review at or before
`observed_watermark`; any caller-supplied `trigger_sequence` is journaled
separately as observation context and is never claimed as the cause. When
no evidence event can be found (for example a review moved to merged
outside the event ledger), the journal records `causation: "unresolved"`
and `evidence_sequence: null` rather than borrowing a trigger. Replaying the
same evidence changes nothing.

A binding's scope hash covers project, issue, deliverable, authorization,
optionality, owner role and claims -- not the display title, so a roadmap
rename never invalidates a binding; a deliverable or claim change still
does.

`work-graph drift --project PROJECT --json` reports evidence drift and unbound
manual scope without reconciling it. `work-graph reconcile --limit 64 --json`
processes a bounded batch. `work-graph show --project PROJECT --json` exposes each
node's execution target and the scheduler's selection. Read snapshots use a
savepoint and also compose inside an existing dispatch transaction.

## Verification and rollout

Regression coverage exercises typed roadmap dispatch through the real idle
assignment and acknowledgment flow, all-alias prerequisite gating, exact review
identity, manual-scope preservation, scope revision conflicts, replay, restart,
bounded periodic repair, additive migration and same-transaction completion.
Existing resource, wind-down, review, CI and residual suites cover the preserved
authority gates. Production drift is inspected on a SQLite backup before rollout.
No PR2 application typechecks or active Builder changes are part of this work.

Deploy through the normal independent review and immutable runtime activation
path. Existing nodes remain manual until a scope owner deliberately binds them;
there is no bulk migration that guesses execution or completion authority.

## PR2 rollout mapping (INFRA-336, coordinator comment b50ff62b)

Bind M4 to OLD-3148, M5A to OLD-3149, M5B to OLD-3152 and final-quality to
OLD-3139 when those issues are admitted; their existing roadmap prerequisite
edges define the execution order. Do not bind OLD-3150 to M3-complete: its
original execution node is done and its current rework flows through
`work-graph return-scope` (INFRA-335), so binding it would make the
correction wait on the rehearsal and Tier 3 nodes that themselves require the
correction. Targeted regressions, the fresh-production rehearsal, Tier 3,
M3-complete and PR2-complete stay independent verification/completion nodes
with manual scope. No historical backfill and no reopening of done nodes.

## Managed packet admission (INFRA-338)

Shipped: a managed subagent packet (an `Agent` launch whose description
carries `packet:<id>`) is admitted through `PacketAdmission`, which now
proves eligibility on the reservation's own `BEGIN IMMEDIATE` connection,
immediately before the `planned -> reserved` compare-and-set, with the SAME
graph every dispatch owner consults (`scheduler.graph_snapshot` /
`project_work_graph.build_graph`): the parent issue's execution identity is
active, the system is not held and the project is not paused, every
`depends_on` packet is accepted, the packet's worktree and any other
EXCLUSIVE claim overlap no CLAIM-HOLDING packet (`reserved` or `returned`
-- see below), no running node of ANOTHER executor -- INCLUDING the
packet's own parent issue (INFRA-371) -- holds a `worktree:` or other
EXCLUSIVE claim on them, and a child slot is free. `file:` edit scope is
never exclusive: it is filtered out of every one of these comparisons
(`project_work_graph.exclusive_claims`) and may overlap freely across
proven isolated worktrees, including a same-issue parent/child pair. The
refusal reason is the packet node's own `parked_reason`, so `work-graph
show --project P --json` and the gate's message always say the same
thing. Two concurrent reservations of overlapping packets cannot both
commit: the second observes the first's `reserved` row inside the
serialized write transaction. The cell's dispatch-window close commits in
the SAME transaction as the reservation CAS and its
`subagent_packet.reserved` event -- all three commit together or roll
back together (see below). A packet's own parent issue -- and that
parent's bound roadmap aliases -- delegating DISJOINT `file:` scope to
its own bounded child is the intended pattern and is never blocked; there
is no exemption for an EXCLUSIVE claim (INFRA-371), so a child packet
naming its own parent's live worktree lease, or any other exclusive
resource the parent's execution already holds, refuses exactly like a
foreign-issue conflict. Cross-executor conflicts stay effective until the
packet is `accepted`, `failed`, or `rejected`.

A packet's claims are held while it is `reserved` OR `returned` -- a
returned (completed, awaiting review) packet is NOT "running" for
`MAX_ACTIVE_CHILDREN` slot-counting purposes (that count, and
`work-graph`'s own `running` list, stay reserved-only), but it still HOLDS
its EXCLUSIVE worktree/shared-resource claims against every other packet
AND every other roadmap/issue node's own conflict check, exactly like a
reserved one, until `accept()`/`reject()`/`settle(failed)` releases them;
its `file:` edit scope is never exclusive, so an overlapping `file:` claim
from another holder never conflicts -- only a shared physical worktree
does. A packet's public claims (`file:<path>` plus `worktree:<path>`) use
the SAME vocabulary a roadmap or issue node's claims already do, so a
packet and a bound roadmap executor claiming the same physical worktree
are compared identically (as typed worktree identities, through
`exclusive_claim_overlap`/`WorktreeClaimResolver`, never by re-resolving
either side's raw path against the filesystem) regardless of which one is
running, which one is merely eligible in the same dispatch round
(`scheduler.select_dispatch`'s own claim bookkeeping resolves that case),
or which kind's admission path runs the check.

Identity vocabulary: every real, existing checkout -- a git checkout or a
plain directory -- carries exactly one minted `wt:phys:<uuid>` identity,
read from or minted once into a durable marker file inside the checkout
itself (`<git_dir>/hermes-worktree-identity`, or
`<dir>/.hermes-worktree-identity` for a non-git directory), established at
the write boundary (`WorktreeLeases.register_in`, `SubagentPackets.create`)
from ONE resolution of the caller's path (`graph_lifecycle.
resolve_checkout_for_write`: the canonical `checkout_key` and the
marker-backed identity derive from a single `os.path.realpath`
observation, revalidated by `revalidate_resolved_checkout` immediately
before the row INSERT/CAS -- a symlink retarget, rename swap or marker
change in between refuses typed `checkout_moved` with zero writes). An
issue's synthetic exclusive marker is `wt:issue:<ISSUE-ID>`. The earlier
`wt:git:`/`wt:path:` forms no longer exist.

Fail-closed legacy blast radius: a `worktree_leases`/`subagent_packets` row
written before this typed vocabulary existed (`worktree_identity IS NULL`)
is converted by the composed backfill (`bind_node_in`/
`transfer_resources_in`/`upsert_node_in`) or the standalone `work-graph
repair-worktree-identities` operation. A stored path that still names an
existing checkout gets its real `wt:phys:<uuid>` identity (read from the
marker, minted from the durable seed evidence of other live rows at the
same checkout, or minted fresh). ONLY two durably-evidenced cases are
stamped with a typed `wt:legacy:<row_id>` identity instead: the stored
absolute path is positively absent at conversion time, or the stored path
is relative and the project records no repository root to anchor it
against -- there is no filesystem evidence left to recover what checkout
it actually named. Such a row is fundamentally unprovable: it may have
aliased a checkout another row's claim also names, or it may not have, and
nothing durable was ever captured that could tell the two cases apart.
Because of that, EVERY worktree-claiming comparison anywhere in the row's
project that would need to weigh it -- packet admission, dispatch
selection, bind renewal, resource transfer -- refuses with the typed,
zero-write reason `worktree_identity_unprovable` for as long as the legacy
row still HOLDS its claim (its own execution is still in an occupying
state), rather than guessing the row is distinct from -- or the same as --
whatever else is being compared. This is deliberately wider than just that
one row's own checks: an unprovable holder can poison any OTHER node's
worktree comparison too, since neither side can honestly rule out that
they name the same physical checkout. Recovery for a `wt:legacy:` row is
its own execution reaching a terminal state (the claim is released and it
drops out of every other comparison's holder set); there is no forced
reclassification of a stamped legacy identity.

An EXISTING checkout whose identity cannot be established for an
OPERATIONAL reason at conversion time -- `git rev-parse` exits non-zero,
times out or cannot be spawned; the identity marker cannot be read or
written; a plain-directory root marker's provenance cannot be proven; the
durable-seed check refuses -- is NEVER stamped `wt:legacy:`. The conversion
refuses typed with zero writes (`worktree_identity_operational`, raised
through `work-graph repair-worktree-identities` -- exit 2, naming the row
and the condition -- and through the composed backfill boundaries, which
roll back with it) and the row stays `worktree_identity IS NULL`. The
supported recovery is to repair the condition (restore the git
administrative directory, fix permissions, resolve the durable-seed
conflict) and rerun `work-graph repair-worktree-identities`: ordinary
replay converts the same row to `wt:phys:<uuid>` with its matching
`checkout_key`, exactly once.

Supported commands: `subagent-gate` (the PreToolUse hook; unchanged
invocation), `work-graph show --project P --json` (packet nodes carry the
same `dispatch_eligible`/`parked_reason` the gate enforces), and the existing
`child-start`/`child-stop` hooks that settle a reserved packet.

Interruption and retry: a repeated admission of the same packet (same or
different tool use id) refuses on the `planned -> reserved` compare-and-set,
so a retried launch never starts a duplicate child; a crash inside the
in-transaction guard leaves zero writes. The dispatch-window close is part
of the reservation transaction, not a suppressed best-effort side effect: a
failure from the LOCAL window-close write or its event propagates and rolls
back the whole reservation (the CAS and the `subagent_packet.reserved` event
included), so admission fails closed rather than leaving a reservation with
its window still open -- `admit` still never raises, reporting a
`"reservation failed: <reason>"` refusal instead. Only the OPTIONAL
attribution lookup (cosmetic metadata on the closing receipt) may fail
silently and default to `(None, None)`.
Settlement is hook-driven: the `child-stop` hook settles every completed
child of the seat on each stop, and a durable `subagent.completed` or
`subagent.failed` event carrying the packet id settles it too. Honest gap:
a reservation whose child dies before any hook or event ever names it has
no automatic recovery today -- `SubagentPackets.expire_orphans` exists for
exactly that liveness-based fallback but has no production caller -- so
such a packet stays `reserved`, holding a child slot and its claims, until
an operator rejects it. Wiring that fallback to a liveness source is a
design decision left to INFRA-340's adoption/recovery pass.

Boundary: an `Agent` launch with no `packet:<id>` marker never touches the
ledger or the graph; it is admitted freeze-only. Such unmarked children are
for read-only inspection and helpers. A child that is allowed to mutate files
another executor may be holding must be launched as a packet so its claims
are represented; the gate cannot see the file intent of an unmarked launch
and does not try to infer it. Packets are not mandated for identity
policing, only for overlap.

Planned (INFRA-339/340): review and verification executors claim through the
same graph decisions, and the adoption/recovery pass enumerates every
execution owner and retires replaced paths.


## Review and verification through the graph (INFRA-339)

Entry points inventoried and where the graph is consulted:

- **Review start.** `CodexMerger.register_wake` (the durable wake-delivery
  claim) consults `project_work_graph.review_readiness` on the claim
  connection immediately after the durable system hold and before the
  one-candidate-at-a-time check; a blocked issue yields `graph_blocked`
  with zero claim writes and one deduplicated `wake.graph_blocked` journal
  entry, the row stays `pending`, and the ordinary release pass (startup
  recovery, INFRA-342 catch-up, `release_next_candidate`) delivers it once
  the prerequisite lands. `CodexMerger.admit_wake` (delivered to admitted)
  re-runs the same predicate on its CAS connection. `release_next_candidate`
  keeps only a cheap advisory pre-check. The delivery adapter reports the
  reason `graph_blocked`.
- **Readiness predicate.** `review_readiness` refuses only on termination
  evidence from `issue_execution_active` (a terminal issue or a terminal
  unbound node linked to it) or when the issue node or any roadmap alias
  bound to it is parked on a structural reason: `waiting on`, `cycle
  with`, `unresolved prerequisite`, `not authorized`, `scope changed`
  (`REVIEW_READINESS_BLOCKING_PREFIXES`). Capacity, claim and occupancy
  reasons never block a review of already-running work. An issue with no
  `admitted_issues` row at all is absence of graph data, not evidence, and
  is not blocked here (the existing ledgers refuse such wakes on their own
  terms).
- **Verification result.** A roadmap verification node binds to the
  policy `{"kind":"verification_receipt","gate_id":G,"tree_hash":T,
  "candidate_sha":S,"dirty_patch_hash":D,"dependency_hash":Y,
  "runner_fingerprint":R,"command":C}` (all seven evidence fields
  required; INFRA-339 packet 3, `candidate_sha` added by Sol correction
  03f54358) with executor `verification:G` (never dispatched). It
  completes only when a `verification_receipts` row matches the WHOLE
  tuple — not merely gate and tree, which alone under-specify what was
  actually tested: a green run over an uncommitted edit to a clean HEAD
  shares that HEAD's `tree_hash` but carries a non-empty
  `dirty_patch_hash`, so it never completes a binding recorded against
  the clean tree (`D` is the literal empty string for a clean tree, a
  64-hex sha256 of `git diff HEAD` otherwise — see `Verifier._context`).
  `tree_hash` alone (`HEAD^{tree}`) also cannot distinguish the candidate
  COMMIT evidence was produced under — two different candidate SHAs can
  share one identical tree (an empty commit, say) — so `candidate_sha`
  (`git rev-parse HEAD`, measured by the runner itself, never
  caller-asserted) is bound and matched exactly too: a receipt for a
  different candidate never completes a binding for another one even
  when every other field is identical. A failing run, another tree,
  candidate, gate, dirty state, dependency set, runner or command never
  completes it, and an issue merge is never taken as proof tests ran.
  Beyond the exact tuple, the matching receipt's signature must also
  verify through `Verifier.validate_attested`, via an injectable
  `receipt_validator` (`graph_lifecycle.reconcile_in`/`tick`/
  `drift_report`) that defaults to a `Verifier` built from an optional
  `state_dir` — a forged/tampered row, or a call with no validator
  available, never completes the node either (reason `"verification
  receipt cannot be attested"` when unattestable, distinct from
  `"waiting for exact verification receipt"` when no matching row exists
  at all). `Verifier.run_verified` composes `graph_lifecycle.reconcile_in`
  restricted to bindings for that gate and tree into its own receipt
  transaction, passing its own instance's `validate_attested` as the
  validator, so the node's completion, its `work_graph.reconciled` event
  with the receipt's own `verification_receipt.recorded` event as
  evidence causation, and the receipt commit or roll back together, and
  successors become dependency-ready through the ordinary prerequisite
  rule. An identical rerun on an unchanged tree/candidate/context
  resolves to the same content-addressed receipt (`candidate_sha` is part
  of the content address) and records nothing new — no second `.recorded`
  event and no repair-watermark advance (INFRA-339 packet 4); a run that
  differs in any evidence field, including only `candidate_sha`, is a
  different receipt and reconciles only the bindings that name that exact
  evidence.
- **Legacy (pre-schema-106) verification bindings (Sol correction
  9422976a).** `migrations/0106_verification_receipt_candidate.sql` adds
  `candidate_sha` only to `verification_receipts`; a `verification_receipt`
  policy already stored in `work_node_bindings` at schema 105 has no
  `candidate_sha` key at all and its exact tested candidate can never be
  reconstructed after the fact. `graph_lifecycle._verification_policy`
  recognizes that shape at READ time — every path that indexes a
  verification policy's `candidate_sha` (`observe_binding`, the evidence
  lookup in `_evidence_event`, and transitively `drift_report`, `tick`'s
  watermark and periodic sweeps, and `Verifier.run_verified`'s own
  gate/tree-restricted `reconcile_in` call) routes through this one
  helper instead of indexing the field directly — and returns a
  `LegacyVerificationPolicy` rather than raising `KeyError`. A legacy
  policy is fail-closed: it can never be satisfied by any receipt,
  including one recorded at the identical gate/tree under a different
  candidate, and it reports the stable reason `LEGACY_VERIFICATION_REASON`
  ("binding renewal required: verification policy predates candidate
  identity (schema 106); rebind with candidate_sha") through the same
  result shape every other "not satisfied" outcome already uses — the
  node stays planned/incomplete, and no event is journaled from this
  alone. No migration rewrites the stored policy document (there is
  nothing safe to fill `candidate_sha` in with); the only way out is an
  explicit renewal — an ordinary `bind_node`/`bind_node_in` call with a
  complete 8-key policy (including a proven `candidate_sha`) at the
  binding's current `expected_revision` (INFRA-336's CAS) — after which
  exact-candidate receipt completion and restart repair behave exactly as
  they do for any other `verification_receipt` binding.
- **Prerequisite release.** No new mechanism: successors read readiness
  from the same graph, and the review path above admits them on the next
  ordinary release pass.

Narrow follow-ups extracted from this issue ship independently: pending
review admission catch-up (INFRA-342) and atomic assignment/claim
restoration on same-scope return (INFRA-343).

### Coordinator action requests (correction 616bccca, packet 1)

`coordinator_actions.py` is the one shared production operation the
Builder and the Merger use to record a blocker that needs coordinator
work. `request_coordinator_action_in` composes, on one transaction, the
`operator_decisions` row (category `coordinator_action`, dedup on
`sha256(project|issue|role|blocker_code|work_ref)` through
`OperatorDecisions.raise_request_in`), the `coordinator_action`
`lead_terminal_wakes` notification obligation, and a
`coordinator_action.requested` event; a duplicate converges with zero
writes. Delivery and recovery reuse the existing decision inbox and lead
wake machinery; `DecisionInbox.resolve` settles only the exact decision
(a builder-role request resumes its lane once through the existing
`decision_resolved` wake, a merger-role request journals
`coordinator_action.resolved` and leaves the wake to the ordinary
release pass).

Intake entry points: `ProjectCellService.dispatch` and
`PacketAdmission.admit` (Builder), `candidate submit` (candidate
intake), and `CodexQueueDelivery.deliver` (Merger, wired by
`merge_flow` through `merger_delivery_hook`). Only actionable refusals
file a request (`manifest_invalid`, `binding_mismatch`,
`event_conflict`, `admission_uncertain`, and a `graph_blocked` whose
journaled reason is a scope, cycle, unresolved-prerequisite or
authorization defect); ordinary waits (`queued`, `system_held`,
`candidate_queued`, a `waiting on …` park) never do. A failing hook
journals `coordinator_action.request_failed` and never changes the
delivery outcome.

## Adoption audit and recovery proof (INFRA-340)

Full entry-point-by-entry-point citations live in
`docs/infra-340-graph-adoption.md`; this section records only the
production-facing conclusions.

**Adoption is complete for the named entry points.** Every fresh-dispatch
admission/activation owner (`cells.ProjectCellService._dispatch_locked`,
`cells._activate_issue_body`'s transactional re-proof, `cells.DevSeatRecovery`,
`cli._dispatch_idle_lead`) shares one graph-authority predicate,
`cells._graph_selected_issue`, itself built on
`scheduler.graph_snapshot`/`selected_issue_ids` — the identical call the
dashboard's graph panel and `work_context`'s `dispatch` field use, so the
visible graph and the dispatch decision can never diverge from each other
by construction (`build_graph` is a pure read over durable rows). A graph
failure never falls back to raw queue rank (`scheduler.py`'s dispatch
loop marks the whole project's plan refused rather than reselecting by
`QueueService.list_ranked` alone); `packet_admission._overlap_conflict`,
the pre-INFRA-338 standalone overlap read, has been fully removed in
favor of the same `graph_snapshot`-derived `dispatch_eligible` verdict
consulted inside `PacketAdmission._guard`'s own reservation transaction.

**What is retained, deliberately.** `QueueService.list_ranked`
(`overlap_risk`/`admitted_at`/`priority` ordering) still decides
*iteration order* among candidates everywhere a caller walks the queue,
and `dependency_ready` is still a live hard gate (`issue_targeting.py`,
the transactional activation body, and `cli._dispatch_idle_lead` each
refuse outright on `dependency_ready = 0`) — neither is a duplicate
decision path; they compose with, rather than compete against, the graph
gate. `overlap_risk` itself has been fully demoted to an ordering
tiebreak with no remaining boolean/gating use.

**One adoption gap found, not fixed here.** `work_context`'s
`ready_backlog` field (the seat-facing "here is runnable work" view) is
derived solely from `project_driver.replenishment_targets`
(`dependency_ready`, lane headroom, no pending operator decision, not
already leased) and is never intersected with
`scheduler.graph_snapshot`/`selected_issue_ids` — unlike the actual
`cli._dispatch_idle_lead` action, which explicitly filters ranked
candidates to `graph_eligible` before picking one. A seat's view can
therefore list an issue as ready that the dispatch action will skip as
graph-ineligible (an unresolved roadmap prerequisite, a claim conflict, a
missing execution binding), with no `wait_reason` surfaced, since
`wait_reason` is only computed once `ready_backlog` is already empty.
Filed as a finding for the lead to assign; no `src/` file was changed to
fix it as part of this audit.

**Recovery is proven at three boundaries** by new, disposable-state test
modules that reopen the `Database` mid-test to simulate a restart:
`tests/test_graph_recovery_admission.py` (commit `admit_bound_in`, lose
the wake, recover exactly once), `tests/test_graph_recovery_launch_result.py`
(receipt-before-invoke interruption on delivery; a settled verdict whose
post-commit `review.settled` receipt is lost, recovered via
`ReviewService.reconcile_missing_outcomes`),
and `tests/test_graph_recovery_completion.py` (a verification receipt
recorded with the successor tick lost, and a `review_merged` binding
whose tick is lost, each recovered exactly once via `graph_lifecycle.tick`).

**Roadmap.** `docs/roadmap/agent-orchestration.work-graph.json` already
carries visible `planned` nodes for INFRA-280 (work/attempt storage
consolidation) and INFRA-298 (cleanup), and keeps both
`roadmap:graph-migration-complete` (INFRA-337) and
`roadmap:graph-adoption-recovery` (INFRA-340 itself) at `state: "planned"`
rather than `done` — closing either requires activation evidence the lead
supplies. No roadmap edit was needed.
