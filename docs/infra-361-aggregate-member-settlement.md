# INFRA-361: settle merged aggregate members

First delivery of INFRA-361 — the bounded repair of the
[INFRA-288](infra-288-stacked-candidates.md) aggregate settlement path,
after the PR2 incident of September 16 on runtime `adb8329a30f0`.

Sol correction `0d222b2c` packet 1 then added the second half: the
founding aggregate merge's **durable exact-head pre-merge gate**. Until
it, the merge was authorized optimistically and the CI obligation was
recorded as unresolved *after* the pull request had already landed. That
section is at the end of this document.

## The incident

Aggregate pull request `jo-loans#3605` was settling. Its founder,
1ALL-3276, merged as `2970b0aeffdf9ab9669d962e91d23338010ec120`; the
ledger recorded reviewed combined head
`5bbdee3067c2d15b68e486f9b6ef73601eaf594f` with a
`combined_tree_equivalent` landing proof — the relation a GitHub squash
always produces. Three recorded members stayed behind:

| issue | candidate | `aggregate_stack_members` | review |
| --- | --- | --- | --- |
| 1ALL-3148 | `7dd725dd` | `stacked` | `stale`, no merge sha |
| 1ALL-3046 | `8981adea` | `stacked` | `stale`, no merge sha |
| 1ALL-3033 | `215dc2e5` | `stacked` | `stale`, no merge sha |

All three transitioned `approved -> stale` at 02:34:22–23Z — **before**
the external merge — with reason exactly `"pull request no longer matches
the approved candidate"`. The later exact-review settlement calls merely
report that persisted reason; they are not the original transition.

## Diagnosis

### The caller

`ReviewService.resume_settlements` → `merge_approved(settlement_id)` →
`_drive_merge` → `reviews.py:4427` (`_transition(record, "stale", …)`).
That is the only site in the whole system that writes `'stale'`.

A stack member's settlement is created `recorded` by `record_verdict` and
is then *fenced* rather than settled, so it never leaves `recorded` and is
therefore **permanently resumable**. Every recovery boundary in the
system — `MergerSession.startup`/`reopen_if_allowed`, every
`MergerTurnService` intake-boundary resume, and `hermes merge-settle
--project` — re-drives it. Three members re-driven in one pass is exactly
the 02:34:22–23Z one-second window in the event log.

### Why the fence did not exclude them

The stack fence was keyed on the `reviews.stack_state` **mirror**, not on
the `aggregate_stack_members` **membership ledger**:

```python
FENCED_STACK_STATES = ("pending", "stacked")     # reviews.py
if record.stack_state in FENCED_STACK_STATES: ...
```

Three facts combine into the defect:

1. **The mirror has four values, the fence covers two.** `NULL`
   (ordinary review), `'pending'`, `'stacked'`, `'superseded'` and
   `'integrated'` are all reachable; only `'pending'` and `'stacked'`
   were fenced.
2. **The mirror and the ledger are written by different transactions and
   nothing tied them together.** `AggregatePrCoordinator.stack` inserts
   the `aggregate_stack_members` row and then updates the mirror with an
   *unchecked* compare-and-set (`… AND stack_state = 'pending'`, rowcount
   ignored); `settle_stacked_members` wrote the review's `merged` row, its
   receipt, the membership promotion and the mirror in four separate
   transactions. Any crash or CAS miss between them leaves the two halves
   disagreeing, permanently.
3. **The `AGGREGATE_NON_MEMBER` guard — the one that catches a
   non-founder review of a live aggregate — is suppressed for any review
   whose mirror is non-`NULL`**, and `_live_aggregate_row` only matches an
   aggregate in `('accepting', 'finalizing', 'settling')`, so it returns
   `None` once the designation is closed, released or re-designated onto
   another pull request.

So for a review that is a durably recorded member, `approved`, with a
mirror that is not `'pending'`/`'stacked'`, `_drive_merge` fell straight
through to the ordinary exact-head binding check, took
`merge_target_sha = record.reviewed_sha` (its own candidate — it is not
the bound founder), compared it against the aggregate pull request's live
head, which is by construction the *combined* head, and could only fail.
The transition CAS then rewrote the row, checking `state = 'approved'`
alone — never membership.

Three shapes were reproduced against the real composed path (real
`Database`, real `ReviewService`/`CiWindow`/`CandidateAdmission`/
`GitHubIntakeGate`/`AggregatePrCoordinator`, real git repository, real
`git merge --squash`):

| mirror | aggregate designation | result of `merge_approved(member)` |
| --- | --- | --- |
| `'stacked'` | live | `deferred` — correctly fenced |
| `'pending'` | live | `deferred` — correctly fenced |
| `'integrated'` | live | **`stale`**, the incident's exact reason |
| `'superseded'` | live | **`stale`**, the incident's exact reason |
| `NULL` | live | `deferred` (`AGGREGATE_NON_MEMBER`) |
| `NULL` | closed / re-designated | **`stale`**, the incident's exact reason |

The same one-line fall-through also covers the race the diagnosis brief
names directly: a membership recorded *after* the review entered the
drive path. Every check above the stale write ran against a snapshot read
taken before an `await` on GitHub, and the CAS re-checked only `state`, so
a `stack` committing in that window staled the member it had just
recorded.

Which of those mirror values the three PR2 members actually carried cannot
be read from here — the live state directory is out of scope for this
delivery, and the reviews are already `stale` so the drive-time mirror is
no longer recoverable from the row. The repair therefore closes **all** of
them by keying the fence on the durable membership rather than the mirror,
and by re-proving it inside the transition's own transaction.

## The changed operations

### 1. `_drive_merge` / `merge_approved` — the membership fence

- **Entry point.** `ReviewService.resume_settlements` (daemon startup,
  every `MergerTurnService` intake boundary, `hermes merge-settle`),
  `ReviewService.complete_review`'s direct drive, and the
  `hermes merge-settle <review-id>` CLI handler, all of which reach the
  merge boundary through `merge_approved`.
- **State change and side effects.** None on the fenced path. Nothing is
  claimed, nothing is released, nothing external is touched; the outcome
  is `'deferred'` with reason `STACK_MEMBER_RECORDED`.
- **Identity and revision checks.** `_recorded_member_row` keys on the
  exact durable identity — `(project_key, review_id, reviewed_sha)` with
  `aggregate_stack_members.state IN ('stacked', 'integrated')`. Never the
  pull-request number, never the issue, never "the row that happens to be
  open now". The aggregate's own lifecycle state is deliberately *not*
  part of the key: a released, re-designated or closed designation must
  not un-record a membership that still exists. `'superseded'` members are
  excluded — that behavior was rewritten and renewed-reviewed under a
  different candidate, and the ordinary review state machine retires the
  original.
- **Retry and recovery.** The fence is pure and idempotent; repeated
  resumes report the identical refusal. The member integrates only
  through `settle_stacked_members`, which drives the proven-merge tail
  directly under its own claim.
- **Refusal behavior.** `STACK_MEMBER_RECORDED`, zero writes. The fence
  is checked in `merge_approved` (before the aggregate fence, because the
  membership is the stronger durable fact) and repeated in `_drive_merge`
  as defence in depth.

### 2. The stale transition — membership re-proven inside the CAS

- **Entry point.** The same `_drive_merge`.
- **State change and side effects.** `_transition` gained an optional
  `guard(connection)` that runs first, on the same connection, inside the
  same `BEGIN IMMEDIATE` as the CAS. A non-`None` return raises
  `TransitionFenced`, the transaction rolls back and **nothing** is
  written — not the review row, not the `review.stale` event, not
  `on_commit`'s receipt.
- **Identity and revision checks.** The guard re-reads
  `aggregate_stack_members` on that connection. The competing mutation
  (`aggregate-pr stack` committing between the drive's snapshot and this
  write) therefore loses the race explicitly instead of being ignored.
- **Retry and recovery.** The caller returns `'deferred'`; the settlement
  is released back to `recorded` by `merge_approved`, so the member stays
  resumable and is settled by the aggregate path.
- **Refusal behavior.** `STACK_MEMBER_RECORDED`, zero writes.

### 3. `AggregatePrCoordinator.stack` — a checked mirror CAS

- **Entry point.** `hermes aggregate-pr stack` (and
  `aggregate-pr reconcile`, which shares this body).
- **State change and side effects.** Unchanged on the success path. The
  `UPDATE reviews SET stack_state = 'stacked' … AND stack_state =
  'pending'` now asserts `rowcount == 1`.
- **Refusal behavior.** `StackMemberRejected`; the whole publication
  transaction rolls back, the publication intent is kept, and the
  identical push/stack retry is clean. The row was already proven
  `'pending'` by `_bound_member_review` inside this same transaction, so a
  zero rowcount can only mean the mirror and the ledger have diverged —
  which is now a typed refusal instead of a silently half-recorded member.

### 4. `settle_stacked_members` — administrative stale recovery

- **Entry point.** `ReviewService.resume_settlements` →
  `reconcile_stacked_candidates` → `_settle_aggregate_stack`, and the
  periodic `CiSettlementTick.tick_project` maintenance cadence, which
  drives `reconcile_stacked_candidates` on every pass. Also reached
  directly from `merge_approved`'s `_maybe_settle_stack` tail when the
  founding merge lands in the same call.
- **State change and side effects.** For an eligible member the review
  transitions **straight from `'stale'` to `'merged'`** carrying the
  founder's squash landing sha. It is never re-approved. That CAS, the
  `review.settled` receipt (or the `review.ci_pending` marker under
  CircleCI custody), the `aggregate_stack_members` promotion to
  `'integrated'` and the `reviews.stack_state` mirror all commit on **one
  connection** — `_finish_proven_transition` gained `also_commit` for
  exactly this. The settlement ledger tail (`mark_merged`/`mark_settled`)
  and the Linear projection follow as separately recoverable work, as they
  already do for a direct merge, so no projection is ever awaited while a
  merge lease is open. WIP release is the same `_project_after_merge` /
  `on_merged` tail an ordinary merge uses, so each member releases only
  its own completed work.
- **Identity and revision checks.** `_member_settlement_refusal`, re-run
  as the transition's own `guard`:
  - the member's own candidate must not be the proven combined head (no
    member may individually equal the aggregate PR head);
  - a durable membership row for this exact review **and** candidate must
    exist;
  - for a `'stale'` review: the reason must be **exactly**
    `ADMINISTRATIVE_STALE_REASON`, `merge_sha` must be `NULL`, and an
    approved verdict must be recorded **before** the stale transition —
    proven from the review's own immutable event log (`review.recorded`
    with `state == 'approved'`, followed later by a `review.stale` whose
    payload names `approved` as the state it left).

  The caller's existing proofs still hold unchanged above all of this: the
  founder must be `merged` with a real merge sha, `_prove_landing` must
  prove the combined head landed in it (`combined_head_reachable` or
  `combined_tree_equivalent`), and the member's recorded
  `stacked_head_sha` must be equal to or an ancestor of that combined
  head.
- **Retry and recovery.** The member's settlement was marked `failed` by
  the same drive that staled it; nothing external ever happened under that
  claim (the stale branch calls GitHub zero times), so it is reopened with
  `MergeSettlements.reopen_failed` under a named reason. A settlement
  revoked for rework refuses there permanently. A crash between the
  review-write transaction and the settlement tail converges on the next
  `resume_settlements` (the settlement is `merged`, which is re-claimable)
  with no duplicate `merge.proven`, `review.merged`, receipt or Linear
  projection.
- **Refusal behavior.** Each ineligible member is reported as a
  `'deferred'` `MergeOutcome` carrying its own typed reason —
  `MEMBER_REFUSAL_NOT_ADMINISTRATIVE`,
  `MEMBER_REFUSAL_NO_RECORDED_APPROVAL`,
  `MEMBER_REFUSAL_EQUALS_COMBINED_HEAD`,
  `MEMBER_REFUSAL_MERGE_SHA_RECORDED`,
  `MEMBER_REFUSAL_MEMBERSHIP_UNRECORDED`,
  `MEMBER_REFUSAL_SETTLEMENT_UNAVAILABLE` — with zero writes. A
  `corrections_required`, `superseded`, `withdrawn`, `qa_rejected`,
  `blocked` or `reconciliation_required` review is skipped entirely and
  never settled on any path. Because every refused member keeps its
  `'stacked'` row, `_settle_aggregate_stack`'s residue count stays
  non-zero and **the aggregate designation stays `'settling'`** — it
  closes only when every member obligation is settled.

## Applicable cases (section 2 of `docs/review-contract.md`)

All in `tests/test_stacked_candidates.py`, on the existing real-git
fixture (a real repository, a real `git merge --no-ff` cumulative head for
three independent members, and a real `git merge --squash` landing whose
tree equals the combined head and whose ancestry does not contain it).

| Case | Test |
| --- | --- |
| Normal success | `test_three_members_settle_with_one_administratively_stale_member` — three members, one administratively stale, all settling their own gate through `resume_settlements`; the aggregate closes; one GitHub merge, under the founder's effect id |
| Duplicate or replay | the same test's repeated `resume_settlements` / `reconcile_stacked_candidates`, and `test_the_maintenance_cadence_recovers_the_incident_shape` through `CiSettlementTick.tick` |
| Stale input | `test_a_genuinely_invalidated_member_stays_a_typed_refusal` (different stale reason, `corrections_required`, `superseded`, `withdrawn`, no recorded approval, candidate equal to the combined head, settlement revoked for rework) |
| Interrupted external action | `test_an_interrupted_member_settlement_converges_exactly_once` — crash between the atomic review/receipt/membership write and the settlement tail; repeated settlement converges with no duplicate receipts, events or projections |
| Competing mutation | `test_a_member_recorded_during_the_drive_refuses_inside_the_cas` — the membership becomes visible only inside the transition's own transaction, and the write refuses with zero writes |
| Follow-on lifecycle transition | `test_a_stale_member_outside_the_proven_combined_tree_is_never_settled` — a member outside the proven combined tree, and a merge sha with no landing proof, leave the aggregate `'settling'` and recoverable |

Plus the recurrence regression,
`test_the_ordinary_drive_path_never_stales_a_recorded_member`,
parametrized over every diverged mirror value (`NULL`, `'superseded'`,
`'integrated'`) and over a live and a closed aggregate designation.

## Deliberately not done

- No new reconciliation service, table or migration. The repair lives in
  the operations that already own it.
- No raw PR2 write, no new pull request, no re-merge, no changed
  candidate. PR2's Helper/Merger own live recovery after this is reviewed
  and deployed.
- `src/hermes_orchestrator/review_holds.py` is untouched — INFRA-360 owns
  it.

---

# The founding merge gate (Sol correction `0d222b2c` packet 1)

## The defect

`ReviewService._drive_merge` called `IntegrationMerge.merge_approved` for
the founding aggregate review **before any exact-head CI or preview proof
existed**. Only afterwards did `_settle_proven` record the merge in the
optimistic CI window and `_finish_proven_transition` write
`review.ci_pending`. `_settle_aggregate_stack` then accepted
`combined_tree_equivalent` — the relation *every* GitHub squash produces —
as its landing proof, integrated the members, and closed the aggregate as
soon as membership residue was empty.

A production-shaped real-git reproduction with `ci_policy='circleci'` and
no resolved CI result merged the pull request, recorded an unresolved
`ci_merge_ledger` row, transitioned founder and member to `merged`,
promoted the member to `integrated` and closed the aggregate with
`landed_relation='combined_tree_equivalent'` — two `review.ci_pending`
events and zero `review.settled` receipts. Identity-equivalent landing
was being accepted while the configured exact-head checks were unresolved.

## 1. The changed operation (section 1 of `docs/review-contract.md`)

### Entry point

`ReviewService.merge_approved(settlement_id)` → `_drive_merge` — the one
production path every settlement entry crosses (`MergerSession.startup` /
`reopen_if_allowed`, every `MergerTurnService` intake-boundary resume, and
`hermes merge-settle --project`). The gate runs **only** for the
aggregate's explicitly designated founding review; an ordinary
single-candidate review never reaches it and keeps its behavior
byte-for-byte.

### Configured obligations

`ReviewService.merge_obligations(project_key)` derives them from policy
that is already configured, never invented:

| Obligation | Configured by | Evidence |
| --- | --- | --- |
| `ci` | `ProjectConfig.ci == 'circleci'` | the project's `CiStatusPort` (`CircleCiStatusAdapter`) asked for the **exact combined head**, not for a merge commit |
| `preview` | `ProjectConfig.preview` naming a provider (default `none`) | the project's real preview/deployment provider asked for that same exact head |

The obligation and its provider are the **same** field, so there is no
parseable configuration in which a project owes preview evidence with no
reachable success. A project that owes neither obligation gets `None`
from the gate and keeps the pre-gate behavior byte-for-byte. An unrouted
port for a configured obligation refuses as `unavailable` — absence is
never success.

#### The preview/deployment provider (Sol correction `e2327a29` packet 1)

The predecessor of this section declared the obligation with a bare
`preview: 'required'` and shipped **no** provider, so `RoutedMergeEvidence`
was never composed in production, `ReviewService.merge_evidence` stayed
`CiStatusEvidence` alone, and every project that declared the obligation
was permanently `unavailable`. That literal is gone.

`ProjectConfig.preview` is now either the string `none` (the default, and
byte-compatible with every existing configuration) or
`config.PreviewEvidenceConfig`:

```yaml
    preview:                        # GitHub Deployments (Vercel, Netlify, …)
      provider: github_deployment
      environment: preview
```
```yaml
    preview:                        # a commit status published by a CI job
      provider: github_status
      context: preview/vercel
```

A `github_deployment` provider with no `environment`, a `github_status`
provider with no `context`, either provider handed the other's field, and
the retired `required` literal all fail **at load time**.

Both are read by `github.GitHubHeadEvidenceClient` over the orchestrator's
**existing** authenticated GitHub REST transport — the same
`GitHubTransport` boundary, the same credential, and the same fail-closed
error vocabulary the merge mutation itself crosses. That is the choice on
purpose: it is the only external surface the repository already has a
client for that can answer *"what is the preview/deployment state of this
exact commit?"*, so no new service, credential or daemon is introduced.
Both reads are bounded — a fixed number of requests, no polling, no
pagination past the first page — and neither opens a database
transaction; the caller records the answer.

| Provider | Read | Evidence revision |
| --- | --- | --- |
| `github_deployment` | `GET /repos/{repo}/deployments?sha={head}&environment={env}` (newest first), then `GET /repos/{repo}/deployments/{id}/statuses` (newest first). Two fixed requests: GitHub exposes no sha-filtered deployment-**status** endpoint, so the deployment id must be resolved first | `deployment:{deployment_id}:status:{status_id}` |
| `github_status` | `GET /repos/{repo}/commits/{head}/status`, matching the configured `context` exactly. One request | `status:{status_id}:{updated_at}` |

`merge_flow.build_merge_evidence` composes both halves from resolved
`Settings` and `build_merge_flow` passes the result to
`ReviewService`'s **constructor** (`merge_evidence=`). Nothing mutates
the service afterwards, and the GitHub credential for the preview client
is read only at its first point of use, and only when some project
actually configures a provider.

`MergeEvidence.revision` carries the provider's own identity for the
answer, and `MergeEvidence.ledger_detail` folds it into the recorded
`aggregate_merge_evidence.detail`. Because `evidence_revision` advances
exactly when `(state, detail)` changes, a preview that was re-deployed
for the same immutable head between `prove` and `consume` advances the
CAS anchor and the intent bound to the old revision refuses as
`stale_revision` — the same mechanism CI already used, with no new column
and no migration.

Outcome mapping, fail-closed in every direction:

| Provider answer | Gate |
| --- | --- |
| deployment status `success`, commit status `success` | `success` |
| `failure`, `error` | `failing` |
| `pending`, `queued`, `in_progress`, `inactive`, no deployment yet, no such context yet, no status published yet | `pending` |
| non-200, malformed payload, unknown state, transport failure | `unavailable` |
| the newest evidence names a different `sha` | `wrong_head` |
| the bound revision moved between `prove` and `consume` | `stale_revision` |

### State change and side effects

Migration `0112` adds two tables.

`aggregate_merge_evidence` — the observation ledger, keyed
`(project_key, pr_number, obligation, head_sha, designation_revision)`.
The head and the designation revision are part of the **key**, so
evidence gathered for one combined head or under one designation can
never be read as evidence for another. `evidence_revision` advances only
when the observed `(state, detail)` actually changes; it is the
compare-and-set anchor.

`aggregate_merge_intents` — the durable authorization. `intent_id` is a
digest of the whole binding: repository, pull request, combined head,
designation revision, aggregate revision, candidate-set digest and
evidence digest. Lifecycle `observed → merging → landed`, plus
`superseded` when a newer proven binding replaces a live intent that never
crossed the boundary. A partial unique index enforces **at most one live
intent per aggregate pull request**.

Three operations around exactly one external call:

1. **`AggregateMergeGate.prove`** — bounded external reads first (at most
   one per obligation per pass, and **none** for an obligation whose
   exact-head evidence is already durably successful, because a successful
   result for an immutable revision cannot become unsuccessful). Then
   **one `BEGIN IMMEDIATE` transaction** that: re-reads the aggregate row
   under a compare-and-set on `state IN ('finalizing','settling')`,
   `revision`, `designation_revision`, `head_sha` **and**
   `finalized_head_sha`; records the observed evidence; classifies it;
   supersedes any stale live intent; and inserts the intent row.
2. **`AggregateMergeGate.consume`** — at the merge boundary, immediately
   before `IntegrationMerge.merge_approved`, one `BEGIN IMMEDIATE`
   transaction whose entire effect is a single CAS moving the intent
   `observed → merging`, guarded by the same aggregate identities, by the
   evidence digest recomputed from the live evidence rows, and by the
   candidate-set digest. Never check-then-act.
3. **`AggregateMergeGate.record_receipt`** — after GitHub returns, the
   merge sha is bound to the intent that authorized it (`→ landed`) and an
   `aggregate.merge_receipt` event is appended in the same transaction.

Downstream of a gated merge:

- `review.ci_pending` is **never** written — the CI is already proven, so
  `_finish_proven_transition` records the `review.settled` receipt at
  merge time exactly as a policy-`none` project does;
- the `ci_merge_ledger` row is recorded and then durably resolved
  (`CiWindow.resolve_pre_merge_gated`, zero CircleCI calls) so the
  unresolved window is not held open by an answer that is already durable;
- `_settle_aggregate_stack` promotes **no** member and closes **nothing**
  while `AggregateMergeGate.unresolved_obligations` is non-empty. The
  landing relation is still recorded (it is a real identity proof and the
  next pass needs it) but source, ancestry and tree equivalence prove
  identity only, never CI or preview. The closure predicate re-reads the
  obligations after member settlement, because a competing worker can
  record a CI flip in that window.

### Identity and revision checks

Everything is exact durable identity: repository, pull-request number,
the **authorized** combined head (`finalized_head_sha`, which must equal
the tracked `head_sha` and the head being merged), `designation_revision`,
`revision`, the sorted candidate set (founding candidate plus every
`'stacked'` member), and each obligation's `evidence_revision`. No
timestamp, no "the row that happens to be open now", no branch-latest CI
answer: an observation whose own `head_sha` differs from the head asked
about refuses as `wrong_head`.

### Retry and recovery

| Interruption | Convergence |
| --- | --- |
| crash after the intent, before the GitHub call | replay re-proves the gate, finds the **same** `intent_id` (the binding is a digest, so an unchanged authorization produces an unchanged id), consumes it and merges exactly once; the durable successful evidence is reused, so CI is not re-queried |
| crash after the GitHub call, before the receipt | replay reads the pull request, sees it merged at the exact combined head, proves the landing, finds the live `'merging'` intent for that exact head and records the receipt there — no duplicate merge |
| an already-landed **premature** merge (no successful gate) | `AggregateMergeGate.verify_landed` runs exact postmerge verification **at the landed commit**. Verified success records a landed intent and settles as a gated merge would. Otherwise the failures are recorded durably, the merge is entered in the CI ledger and immediately marked `failed` with the standard correction packet, so the **existing** repair/escalation custody (`CiSettlementTick` → `register_ci_repair` → `ci_repair_wakes`) opens on it with the CI/preview failures visible. No duplicate merge is ever issued, no member is promoted, the aggregate stays `'settling'` |
| a competing head/designation/evidence mutation | the losing side is a CAS that matches zero rows — at `prove` (the aggregate re-read), at `consume` (the intent update and both digests), or at the receipt |

### Refusal behavior

Five typed codes, all zero-write for review, member, aggregate,
settlement, CI-ledger and gate state, and all calling GitHub zero times.
A refusal inside the gate transaction raises and rolls the whole
`BEGIN IMMEDIATE` transaction back, so not even the evidence ledger moves.

| Code | Meaning |
| --- | --- |
| `pending` | the obligation is not terminal (including a missing pipeline) |
| `failing` | the obligation terminally failed |
| `unavailable` | no port serves the obligation, or it raised |
| `wrong_head` | the evidence identifies a different head than the authorized combined head |
| `stale_revision` | the designation, its revision, its authorized head, the evidence revisions or the candidate set moved after the observation |

The reason string is `aggregate merge gate: <obligation> evidence <code>
(<detail>)` and is reported as a `'deferred'` `MergeOutcome`, so the claim
is released and the settlement stays permanently resumable.

## 2. Applicable cases (section 2 of `docs/review-contract.md`)

All in `tests/test_stacked_candidates.py`, through the real
`merge_approved` entry point on the existing real-git fixture.

| Case | Test |
| --- | --- |
| Normal success | `test_the_exact_head_ci_gate_decides_the_founding_merge[success]` — one GitHub merge, receipt bound to the intent, `review.settled` and **zero** `review.ci_pending`, ledger resolved, member integrated, aggregate closed |
| Normal success (both obligations) | `test_the_preview_gate_decides_the_founding_merge_alongside_ci[success]` — CI and preview both observed at the exact combined head and both bound into the intent |
| Normal success, **production composition** | `test_the_production_preview_provider_decides_the_founding_merge[success-github_deployment/github_status]` — the flow is built by the real `build_merge_flow` from resolved `Settings`, the only fake is GitHub's HTTP transport, and both obligations' evidence revisions (including the real deployment-status / commit-status identity) are bound into the durable intent |
| Stale input, **production composition** | the `pending` / `failure` / `unavailable` / `wrong_head` / `stale_revision` parametrizations of that test, for both providers — typed refusal, zero merge calls, and every decision column byte-for-byte unchanged |
| Provider composition and classification | `tests/test_merge_flow.py::test_build_merge_flow_composes_a_real_preview_evidence_provider`, `…_routes_no_preview_port_without_a_provider`, `…_classifies_the_exact_head`, `…_reports_a_foreign_head`, `…_is_unavailable_not_successful_when_github_fails`, `…_commit_status_provider_binds_its_own_revision` |
| Configuration | `tests/test_config.py::test_preview_defaults_to_none_and_parses_a_real_provider`, `test_preview_provider_validation_fails_closed` |
| Stale input | the `pending` / `failure` / `unavailable` / `wrong_head` / `stale_revision` parametrizations of both tests above — typed refusal, zero GitHub calls, byte-for-byte unchanged state |
| Duplicate or replay | `test_a_crash_between_the_intent_and_the_github_call_replays_once` — the same intent id, one merge, one exact-head CI read across both passes |
| Interrupted external action | the same test, and `test_a_crash_after_the_call_before_the_receipt_records_the_receipt` — the landed merge is detected by exact head and the receipt recorded, with no duplicate merge |
| Duplicate / interrupted, **production composition** | `test_a_crash_before_the_preview_gated_call_replays_once` (same intent id, one merge, and exactly one bounded read per obligation across both passes) and `test_a_crash_after_the_preview_gated_call_records_the_receipt` |
| Follow-on lifecycle, **production composition** | `test_a_premature_landing_is_verified_against_the_preview_provider[True/False]` — the landed commit is verified through the real preview adapter; while the preview is unresolved there, no duplicate merge, no member promotion and no aggregate closure |
| Competing mutation | `test_a_competing_writer_wins_or_loses_the_gate_by_compare_and_set` — two connections, a racing designation mutation inside the observation window (no intent bound at all) and a racing evidence mutation between the intent and the boundary (the consume CAS loses); then the winner merges exactly once |
| Follow-on lifecycle transition | `test_an_already_landed_premature_merge_enters_postmerge_custody[True/False]` — verified success settles and closes; unverified opens the existing `ci_repair_wakes` custody with the failure visible, promotes no member, closes nothing, and a replayed reconciliation still changes nothing |

## Deliberately not done

- The **non-aggregate single-candidate** merge path is unchanged. Its
  candidate's own head is the pull-request head and it has never had an
  aggregate designation, candidate set or combined head to bind an intent
  to; INFRA-249's post-merge CI custody still owns it. Extending the same
  gate to it is a separate, larger change to every ordinary merge and was
  not in this correction's scope.
- No new service and no new daemon. The gate is a collaborator of the
  existing `ReviewService`, driven from the operation that already owns
  the merge boundary, and the repair custody it opens is the one that
  already exists.
- No **third** preview provider beyond the two GitHub reads above. A
  project whose preview evidence lives somewhere the orchestrator has no
  client for (a vendor API, a bespoke webhook ledger) still configures
  `preview: none` and is gated on CI alone, rather than being handed a
  provider that would need a new service and a new credential.

## Review custody

The completion/ownership/lease-reclamation side of INFRA-361 -- the
review-custody fence and the one supported recovery for an
already-submitted verdict whose channel or lease outlived it -- is
documented separately in
[`docs/infra-361-review-custody-fence.md`](infra-361-review-custody-fence.md).
