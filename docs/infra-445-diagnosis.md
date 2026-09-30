# INFRA-445: the aggregate lifecycle, end to end, and the missing combined-head step

Diagnosis slice only (acceptance bullet 1). No behaviour is changed by
this commit. Every file:line below is from this checkout, `feature/infra-445`
at `19f247c3` (= `origin/main`). Live-state figures are read-only
`sqlite3 -readonly` queries against
`/Users/josystem/.local/share/hermes-orchestrator/state.db` at schema
version 129; nothing was written to it.

> **Erratum (slice D, 2026-09-22, commit 5eceef0b):** §3.1(a) and the first half of §8.2 are wrong. A `corrections_required` verdict never writes `stack_state` through any production entry point: `record_verdict_in` writes it only from `admitted.stack_binding`, and a corrections candidate is admitted with the external half off (`merger_turns.py` `needs_external = verdict == "approved"`), so no binding exists. Confirmed empirically and pinned by `tests/test_merger_turns.py`. The reachable strand is §3.1(b) only (a reworked approval), fixed in slice D by narrowing the residue readers to `state = 'approved'`. The rest of §8.2 (no combined-head command; founder-less authority) stands.

## 0. The answer in one paragraph

The aggregate lifecycle is complete and has run in production end to end
exactly once — for the `pr2-reboot` project, PR `jo-loans#3605`, three
members integrated. Every step is code with a supported command **except
one**: building and pushing the combined head. That step is prose in
`prompts/claude-merger.md:202-205`, executed by the Reviewer's own hand
with `git`. No production code in this repository creates a merge commit,
moves a ref, or pushes anything to an aggregate branch. Because
`reviews.stack_state` is only ever written *forward*
(`NULL → 'pending' → 'stacked'/'superseded' → 'integrated'`) and nothing
anywhere clears it, a member whose combined head is never pushed sits at
`stack_state='pending'` **permanently** — and so does a member that was
merely sent corrections, or reworked (§3.1) — and that state blocks both
`aggregate-pr finalize` and `aggregate-pr release`
(`merge.py:2320` `_nonterminal_obligations`). That is a fail-closed state
with no clearing command — the operator rule this repository holds itself
to, broken at exactly the one step that has no code.

The ticket's stated *cause* is wrong (§8.1). The ticket's stated
*consequence* is right, for a different and more serious reason (§8.2).

## 1. What is live today

| Fact | Query | Value |
| --- | --- | --- |
| aggregate PR rows | `SELECT count(*) FROM aggregate_pull_requests` | **1**, and it is `project_key='pr2-reboot'`, `jo-loans#3605`, `state='closed'`, landed `2970b0ae…` with `landed_relation='combined_tree_equivalent'` |
| aggregate rows for agent-orchestration | same, `WHERE project_key='agent-orchestration'` | **0** — this project has never had one |
| `reviews.stack_state` | `SELECT stack_state, count(*) FROM reviews GROUP BY stack_state` | `NULL` **460**, `integrated` **3** (all three `pr2-reboot`). Never any `pending` or `stacked` row anywhere, now |
| `aggregate_stack_members` | `SELECT state, count(*) … GROUP BY state` | `integrated` **3**, all `pr2-reboot`/3605, positions 1–3, `incorporation_kind='ancestor'` |
| pending wakes, agent-orchestration | `SELECT state, count(*) FROM wake_deliveries WHERE project_key='agent-orchestration' GROUP BY state` | `pending` **18**, `delivered` **1**, `completed` 367, `rejected` 4 |
| wakes carrying a stack binding | `SELECT count(*) FROM wake_deliveries WHERE stack_aggregate_pr_number IS NOT NULL` | **3**, all `pr2-reboot` |
| queued candidate publications | `SELECT state, count(*) FROM candidate_pull_requests WHERE project_key='agent-orchestration' GROUP BY state` | `pending` **46** rows / **24** distinct head refs, `published` 58, `refused` 1 |
| `github_merge_effect_inclusions` | `SELECT count(*)` | **1** |

### The approvals the ticket assumes do not exist

The ticket's "~10 approvals prepared" is not in the database. There is no
`approved` row in `reviews.state` **anywhere** in this schema:
`SELECT state, count(*) FROM reviews GROUP BY state` returns
`superseded` 306, `merged` 121, `corrections_required` 18,
`qa_rejected` 17, `externally_integrated` 1. For agent-orchestration the
entire non-terminal review population is 16 `corrections_required` plus 1
`qa_rejected`. Of the 90 `approved` verdicts in `submitted_verdicts`, 87
are already `merged`, and all 310 verdict rows are `settled` (zero
`submitted`).

The nineteen open wakes are the real queue, and **not one of them has a
review row at its candidate sha**:

```
INFRA-419 419/…49050299  INFRA-374 …0b199dcd  INFRA-429 …df8fc5fc (delivered)
INFRA-356 …c6ed4b4d      INFRA-385 …2740cc7a  INFRA-395 …831b41d7
INFRA-399 …848c30dc      INFRA-412 …278591fe  INFRA-424 …554ead47
INFRA-425 …b0393699      INFRA-422 …9779445e  INFRA-418 …910725f2
INFRA-413 …c5a57d14      INFRA-416 …73893458  INFRA-432 …e0ba1537
INFRA-417 …147316fe      INFRA-403 …83a30dab  INFRA-455 …00a59ebc
INFRA-421 …2c4a668b
```

**So the honest statement of what would be aggregated today is: nothing.**
The throughput loss is upstream of aggregation — 24 distinct candidates
are queued behind the one-open-PR slot, unreviewed, because the Reviewer
reviews one at a time and each review costs a PR slot and a CI run. An
aggregate would batch the *landing* of approvals that do not yet exist.
That does not make INFRA-445 wrong; it means its win is realised only
once reviews start being approved in batches, and the Builder's rehearsal
(`/Users/josystem/Work/harness/artifacts/agent-orchestration/queue-integration-rehearsal-20260921.md`)
is the evidence that the *content* composes: 13 of 23 lanes merged
textually clean with `git merge --no-ff`, and the rest needed one or two
hunks each.

## 2. Designate

**Table.** `aggregate_pull_requests`, `migrations/0110_stacked_candidates.sql:12-98`
— one row per project, keyed `project_key`. Two independent counters:
`revision` (the published HEAD; advances on every `stack` and
`redesignate`) and `designation_revision` (WHICH designation is live;
advances only on `release` / a fresh `designate`)
(`0110_stacked_candidates.sql:8-29`). Lifecycle `state` is
`'accepting' → 'finalizing' → 'settling' → 'closed'`
(`0110_stacked_candidates.sql:32-46`).

**Command.** `hermes-orchestrator aggregate-pr designate --project P --pr N
[--by WHO] [--json]`, registered `cli.py:2460-2470`, dispatched inline in
`main()` at `cli.py:22120`, printing at `cli.py:22121-22144`. The whole
`aggregate-pr` group is `cli.py:2449-2591` (7 verbs: designate,
redesignate, release, stack, prepare, finalize, reconcile) dispatched at
`cli.py:22097-22319`. There is no `status` verb — a documented gap
(`docs/infra-288-stacked-candidates.md:1108`); `AggregatePrCoordinator.get`
(`merge.py:2150`), `.members` (`merge.py:2157`) and `.intent`
(`merge.py:2172`) exist with **no CLI caller**.

**Service.** `AggregatePrCoordinator.designate`, `merge.py:2495-2660`.
It reads the live PR (`merge.py:2528`), and refuses
`AggregatePrConflict` when the PR cannot be read (`:2530`), is not open
(`:2534`), is not based on `project.integration_branch` (`:2537-2543`),
or a different PR is already live (`:2554`); `AggregatePrHeadDrift` when
a replay's live head or head branch moved (`:2558`, `:2564`). A fresh
designation `INSERT`s at `merge.py:2639-2657`; a replacement after
`release` advances both counters at `merge.py:2609-2637`.

**The branch it binds is the founding candidate's own branch.**
`aggregate_pull_requests.branch` is written from `pull.head_ref`
(`merge.py:2630`, `merge.py:2654`) — the ref of an ordinary candidate PR,
which publication created from the candidate's manifest branch
(`cli.py:8580` `head_ref=candidate_manifest.branch`; also
`reviewer_delivery_preflight.py:185`,
`administrative_wake_delivery.py:883`/`:987`). Once bound it is
immutable: any movement is `moved_branch` (`merge.py:770-775`) or
`AggregatePrHeadDrift` (`merge.py:2563-2567`). **So today's aggregate
branch is, by construction, a Builder's branch.** `designate` makes no
check that anyone owns or leases it; its only branch-level check is the
base.

**Who may call it: nobody in particular.** There is no authority, role,
seat, custody or permit check on any `aggregate-pr` verb. The dispatch
block `cli.py:22097-22319` contains no permit call; `main()`
(`cli.py:18960`) has no global gate; `command_permits.py` has zero `push`
or `aggregate` references and is only reachable as
`hermes command-permit …` (`cli.py:15630-15660`); `handoff_permits.py`
mentions `aggregate` only as event metadata (`:1489-1490`) and its
provisional-turn allowlist admits only `{"target-issue",
"candidate-ready", "candidate"}` (`claude.py:98-104`), which would *block*
`aggregate-pr`, not authorize it. `--by` is free text defaulting to
`"operator"` (`cli.py:2466-2468`), stored at
`aggregate_pull_requests.designated_by` and never read by any decision.
Anyone who can run the CLI against the state dir can designate, finalize
and release.

## 3. Stack: how a member reaches `stack_state='pending'`, and what moves it

**Two admission boundaries.** *Queue* admission runs at candidate-submit
(`merge.GitHubIntakeGate.validate_enqueue` via
`review_intake.CompositeIntakeGate.validate_enqueue` from
`emission.CandidateEmitter._intake`) and proves only that a candidate may
WAIT. *Integration* admission (`merge.GitHubIntakeGate.validate`, run by
`review_intake.CandidateAdmission` at turn time and at settlement) is the
only place a `StackAdmissionBinding` is produced
(`docs/infra-288-stacked-candidates.md:420-500`).

**What makes a candidate a member rather than an ordinary review:** the
one open PR toward the integration branch has a *different head branch*
than the candidate's, and a LIVE aggregate designation (or CI-repair
custody row) names that PR. Then the candidate is admitted as a stack
candidate with no PR of its own; publication answers
`awaiting_integration_binding`
(`github.py:1630` `record_awaiting_integration_binding`;
`docs/infra-381-candidate-pr-publication.md:86`).

**The binding is durable on the wake, written by the admitting CAS.**
`wake_deliveries.stack_aggregate_pr_number` /
`_revision` / `_head_sha` (`migrations/0110_stacked_candidates.sql:165-167`)
plus `stack_aggregate_custody_id` (**migration 0118**, not 0110 —
`migrations/0118_stack_binding_custody_id.sql:54`; doc 288's column list
at `:140-141` is stale on this point). Sole write site:
`codex_merger.py:5755-5760`, inside `admit_wake`'s single
`UPDATE wake_deliveries SET state='admitted', …`, whose `WHERE` also
requires an `aggregate_pull_requests` row still `'accepting'` at exactly
the binding's pr_number / designation_revision / head_sha / repository /
branch (`codex_merger.py:5700-5744`). Sole read-back:
`codex_merger.admitted_stack_binding` (`codex_merger.py:5543`, SQL
`:5573-5588`). Consumption is a pure compare, never a re-derivation:
`merge.consume_admitted_binding` (`merge.py:987`, "performs NO GitHub read
and no identity re-proof", `merge.py:1005-1007`), called from
`merger_turns.py:3782` and `:4793`.

**`'pending'` is written once, at review insertion.**
`ReviewService.record_verdict_in`, `reviews.py:3904-3946`:
`stack_state = None if binding is None else "pending"`, persisted in the
same `INSERT INTO reviews(…)` as `aggregate_pr_number`,
`aggregate_revision` and `custody_id`. Note which identity columns a
member carries: `pr_number` becomes the **aggregate** PR
(`merger_turns.py:3857-3861`) while `branch` stays the member's **own**
branch (`verdict.branch`, `reviews.py:3934`). That asymmetry matters in
§5.

**A member's approval is fenced from merge.** `merge_approved` /
`_drive_merge` refuse a review whose `stack_state` is in
`FENCED_STACK_STATES` (`reviews.py:6601`, `STACK_MEMBER_FENCED`) and a
review with a recorded member row (`reviews.py:6607`,
`STACK_MEMBER_RECORDED`, `reviews.py:236-241`). Every non-founder review
targeting a live aggregate is deferred `AGGREGATE_NON_MEMBER`
(`reviews.py:6663-6668`, `reviews.py:896`).

**`'pending' → 'stacked'` needs a pushed combined head.** Only
`AggregatePrCoordinator.stack` (`merge.py:4216-4325`) →
`_record_member_in` (`merge.py:4463`) writes it, at
**`merge.py:4595`** `UPDATE reviews SET stack_state = 'stacked', …`, and
only after probing the LIVE remote PR head (`merge.py:4299-4304`) and
finding it equal to the intent's head. Live head still the prior head →
`AggregatePrPushUnlanded` (`merge.py:4306-4310`), intent kept, nothing
mutated. Anything else → `AggregatePrHeadDrift` (`merge.py:4312-4316`).

**`'stacked' → 'integrated'`** happens only in
`ReviewService.settle_stacked_members` (`reviews.py:8252`), at
`reviews.py:8469-8474` (and the administrative-stale recovery at
`reviews.py:8539`), driven by the founding merge (§6).

**`'stacked' → 'superseded'`** happens only for a *rewritten*
incorporation, in the same transaction that stacks the renewal
(`merge.py:4620`), which itself requires `--renewed-review` naming
another approved stack-pending review.

### The complete write set for `reviews.stack_state`

```
git grep -n "UPDATE reviews SET stack_state" src/hermes_orchestrator
  merge.py:4595    -> 'stacked'      (aggregate-pr stack / reconcile)
  merge.py:4620    -> 'superseded'   (rewritten incorporation only)
  reviews.py:8469  -> 'integrated'   (settle_stacked_members)
  reviews.py:8539  -> 'integrated'   (administrative-stale recovery)
plus the INSERT at reviews.py:3924 -> 'pending'
```

**Nothing ever sets `stack_state` back to `NULL`.** There is no
`aggregate-pr unstack`, no `--drop`, no `candidate-withdraw` path for a
reviewed member (`candidate-withdraw` refuses reviewed candidates —
`docs/infra-249-approved-unmerged-rework.md:12-13`),
`reviewer_channel_store.py:1519-1526` clears only the *wake's*
`stack_aggregate_*` proof fields, never the review's, and there is no
`DELETE FROM reviews` anywhere in `src`. The column has no CHECK
constraint (`migrations/0110_stacked_candidates.sql:142`), so nothing at
the database level even enforces the four-value vocabulary.

### 3.1 Two facts that make the strand much easier to reach than the ticket assumes

**(a) `'pending'` is written for a `corrections_required` verdict too, not
only for an approval.** `record_verdict_in` computes
`state = 'corrections_required' if verdict.packets else 'approved'`
(`reviews.py:3784`) and both take the same INSERT with
`stack_state='pending'` (`reviews.py:3905`, `:3924-3945`). So the FIRST
member the Reviewer sends corrections to already lands a
`stack_state='pending'` row, and `_nonterminal_obligations` counts it
from that moment — `finalize` refuses `AggregatePrNotFinalized`
(`merge.py:3236-3239`) and `release` refuses `AggregatePrConflict`
(`merge.py:3432-3435`) before any approval exists at all.

**(b) A reworked member leaks a permanently blocking row.** The
supersede statement in `record_verdict_in` is
`UPDATE reviews SET state='superseded' … WHERE issue_id = ? AND state IN
('approved','corrections_required','blocked')` (`reviews.py:3869-3873`) —
it does **not** touch `stack_state`. But all three residue counters filter
on `stack_state='pending' AND merge_sha IS NULL` with **no `state`
filter** (`merge.py:2366-2372`, `reviews.py:8731-8737`). So a member whose
candidate is reworked leaves a `state='superseded', stack_state='pending'`
row that (i) can never be stacked, because `_bound_member_review` requires
`state='approved'` (`merge.py:3505-3508`), and (ii) counts as an
outstanding obligation for ever. That designation can then never be
finalized, never be released and never close. Only the
`incorporation_kind='rewritten'` path clears such a row
(`merge.py:4620-4622`), and only for the exact original candidate a
`--renewed-review` names. The approved-pending case is tested
(`tests/test_merger_turns.py:11274-11347`, `tests/test_merge.py:2488`);
the superseded-pending case is not.

This is a latent defect on `main` today, not a consequence of anything
INFRA-445 proposes. It is harmless only because no project other than
`pr2-reboot` has ever had a designation.

**(c) `needs_renewed_review` is dead.** It is written only as the literal
`0` (`merge.py:4566`, `:4572`), read into the model (`merge.py:1958`,
`:2044`) and printed (`cli.py:22234`). No site ever sets it to 1;
`tests/test_merge.py:1799` pins it False. The rework path is implemented
entirely by `incorporation_kind='rewritten'` plus an operator-supplied
`--renewed-review`, and the migration's comment
(`0110_stacked_candidates.sql:105-107`) describes wiring that was never
built.

**(d) The authoritative fence is the membership ledger, not the mirror.**
`_recorded_member_row` (`reviews.py:5142`, over
`RECORDED_MEMBER_STATES = ('stacked','integrated')`, `reviews.py:227`) is
checked *before* the `stack_state` mirror in both `merge_approved`
(`reviews.py:5401`) and `_drive_merge` (`reviews.py:6605`), and is
re-proven inside the stale transition (`reviews.py:6833-6844`). Any design
that clears the mirror must clear or advance the membership row in the
same transaction.

**And `'pending'` blocks the two exits.** `_nonterminal_obligations`
(`merge.py:2320-2392`) counts, in one place for both callers: a pending
publication intent, an `admitted` stack wake with no review
(`merge.py:2357-2362`), and **`reviews … stack_state='pending' AND
merge_sha IS NULL`** (`merge.py:2370-2381`). `finalize` calls it with
`include_stacked=False` (`merge.py:3235`); `release` calls it with
`include_stacked=True` and refuses `AggregatePrConflict`
(`merge.py:3430`). `docs/infra-288-stacked-candidates.md:846-854` states
the intent plainly: `release` is deliberately not a recovery path,
because releasing around a member strands it.

So: **an approved member at `stack_state='pending'` can be moved only by
pushing a combined head. If that never happens, the aggregate can neither
be finalized nor released, and the member can never merge on its own
either.** That is the strand.

## 4. Integrate: the step with no code

`prepare` journals the intent *before* any remote mutation
(`merge.py:3749-3933`): open designation (`:3807`), no other pending
intent (`:3826`), `revision == REV` CAS (`:3834`), full live-PR identity
and live head == tracked prior head (`:3841`), real-git proof that the
prior head is an ancestor of the proposed combined head
(`_prove_cumulative`, `merge.py:3646-3697`, `is_ancestor` at
`merge.py:3679`), the member's own admission-binding CAS
(`_bound_member_review`, `merge.py:3447-3548`, `StackMemberRejected` at
`:3901`), incorporation kind (`_classify_incorporation`,
`merge.py:4106-4212`), then `intent_state='pending'` with prior head,
intended head, candidate and review (`merge.py:3906-3925`).

Then, per `docs/infra-288-stacked-candidates.md:752-756`
("### 5. The Merger pushes") and `prompts/claude-merger.md:202-205`:

> Only after prepare succeeds do you push that combined head
> yourself, and only then run hermes-orchestrator aggregate-pr stack (flags
> project, pr, candidate, combined-head), which probes the live pull
> request head and records the incorporation.

That is the entire specification of the step. The code says the same in
its own docstrings: `merge.py:1966-1974` ("Recorded by
`AggregatePrCoordinator.prepare` **BEFORE the Merger's external
`git push`**"), `merge.py:2084-2087` ("`prepare` … -> **the Merger's
external `git push`** -> `stack`"), `merge.py:1807-1813`, the CLI's own
success text `cli.py:22213` ("push now, then run aggregate-pr stack"),
and `merger_turns.py:2016-2018`.

`stack` and `reconcile` do not verify the push with git. The "did it land"
fact comes from the GitHub API (`merge.py:4299-4304`,
`merge.py:4729-4757`); the coordinator's only four git calls in its whole
2 800-line body are ancestry probes (`merge.py:3679`, `:3730`, `:4145`,
`:4199`) — no `fetch`, no `rev-parse`.

## 5. Exact-head approval, and why a Reviewer-owned branch has no founder

**The exact-head rule.** `merger_turns._approval_ineligibility_reason`
(`merger_turns.py:845`) refuses, verbatim at `merger_turns.py:872-875`:

> `"approval requires a pull request at the exact reviewed head; none was discovered on GitHub"`

called before any persistence in `submit_review`
(`merger_turns.py:3833`) and again in `_settle_wake`
(`merger_turns.py:4859`).

**How the aggregate's combined head gets CI and approval.** The
*founding* review's approval authorizes it, with the tracked combined
head substituted for that review's own `reviewed_sha`:
`reviews.py:6620-6631` resolves the custody target;
`reviews.py:6650-6652` proves the bound founder;
`reviews.py:6680-6694` refuses `'accepting'` (`AGGREGATE_ACCEPTING`,
`reviews.py:865`) and then requires `finalized_head_sha == head_sha`
(`AGGREGATE_HEAD_UNAUTHORIZED`, `reviews.py:878`);
`reviews.py:6724-6726` requires `pull.head_sha == merge_target_sha and
pull.head_ref == record.branch`; and `reviews.py:6903-6925` re-proves the
whole judgement against a **fresh** read immediately before the GitHub
call — a four-way equality of authorized head, tracked head, merge target
and live head. CI is proven on that exact combined head at
`reviews.py:6957-6975` (`prove(combined_head_sha=merge_target_sha, …)`
then `consume`), per `docs/infra-361-aggregate-member-settlement.md:397-462`
(migration 0112, `aggregate_merge_evidence` keyed by head plus
designation revision).

**The founding authority.** `finalize` (`merge.py:3124-3274`) calls
`_founding_authority_refusal` (`merge.py:2396`, invoked at
`merge.py:3252`) inside its own `BEGIN IMMEDIATE`. It requires
`founding_review_id` to name a row that (a) exists, (b) has
`stack_state IS NULL`, (c) is `'approved'`, (d) has
`reviewed_sha == aggregate.founding_candidate_sha`, and (e) matches this
aggregate's `project_key`, `repository`, `pr_number` **and `branch`**.
`founding_review_id` itself can only ever be filled from a review that
reviewed exactly the PR's live head (`merge.py:2236-2246`), atomically at
review insertion (`reviews.py:3962-3975`,
`… WHERE founding_review_id IS NULL AND founding_candidate_sha = ?`).

Put (e) next to §3's identity asymmetry — a member's `reviews.branch` is
its **own** branch, never the aggregate's — and the consequence is exact:

> **No review can ever be the founder of a pull request whose head
> branch is not that review's own candidate branch.** A Reviewer-owned
> `integration/<id>` branch is nobody's candidate branch, so
> `founding_review_id` stays NULL for ever, `_founding_authority_refusal`
> returns "no founding review is bound to it", `finalize` refuses
> `AggregateFounderUnapproved` (`merge.py:1845`, raised `merge.py:3253`),
> and `_drive_merge` is never reached.

There is also no way to *publish* such a PR through the supported path:
`PullRequestPublisher.ensure` (`pull_request_publication.py:562`) is keyed
to a candidate identity `(project, repository, head_ref, head_sha,
base_ref)` and never pushes the ref it publishes; and
`prompts/claude-merger.md:56-58` forbids the Reviewer from creating one by
hand ("never create, edit, or push a pull request by hand, through the
GitHub API, `gh`, or any other side channel").

## 6. Land

`_drive_merge` (`reviews.py:6557`) — reached from `merge_approved`
(`reviews.py:5492`) — performs the GitHub merge at
`reviews.py:6978` → `IntegrationMerge.merge_approved` (`merge.py:217`) →
`GitHubClient.merge(…, expected_head_sha=verdict.reviewed_sha, …)`
(`merge.py:243-251`, `github.py:2067`, `PUT …/pulls/{n}/merge` at
`github.py:2165`), journalled through `MergeEffectJournal`
(`github.py:424`) first. The landing proof is written by
`_settle_aggregate_stack` (`reviews.py:8626`): relation from
`_prove_landing` (`reviews.py:8548`) is `combined_head_reachable` or
`combined_tree_equivalent`, and the `UPDATE` at `reviews.py:8694-8708`
sets `state='settling', landed_merge_sha, landed_combined_head_sha,
landed_relation` guarded on `state IN ('finalizing','settling')`. No
relation → nothing integrates (`reviews.py:8665-8675`).

`settle_stacked_members` (`reviews.py:8252`, called `reviews.py:8711-8718`)
then proves each member's recorded `stacked_head_sha` against the **landed
combined head**, never the squash commit (`reviews.py:8336-8370`), and
integrates each exactly once through `_finish_proven_transition`
(`reviews.py:7264`) with `also_commit=_integrate_member`
(`reviews.py:8451`, `reviews.py:8476-8505`). Closure to `'closed'` only
when no residue remains (`reviews.py:8721-8760`).

**Individual attributability, per landed member**, is already complete:
its own `reviews` row with its own immutable `reviewed_sha`/`event_id`
(`reviews.py:3920-3946`); its own provenance and attribution captured
against its own candidate sha (`reviews.py:4082-4085`,
`reviews.py:4112-4119`); its own `review.settled` receipt keyed on its
review/event (`reviews.py:7312-7340`); its own issue completion through
its own stored projection and completion barrier with a per-review Linear
effect id (`reviews.py:12130-12176`); and its membership row binding its
issue/review to the exact combined head
(`migrations/0110_stacked_candidates.sql:100-108`). Exactly one thing is
shared: the `ci_merge_ledger` row keyed `(project_key, merge_sha)`, owned
by the founding review and never duplicated per member
(`reviews.py:7280-7283`, `members_gated` at `reviews.py:8328-8332`).

**INFRA-387 included-candidate settlement** is a *different* mechanism,
and it is the fallback shape worth knowing: table
`github_merge_effect_inclusions` (migration **0122**, not
`merge_effect_inclusions` —
`migrations/0122_merge_effect_inclusions.sql:31-65`), one row per included
review naming the **founder's** effect, `relation CHECK (relation IN
('ancestor'))`. Written by `MergeEffectJournal.record_inclusion_in`
(`github.py:773`, INSERT `:849-853`) and `reviews._record_inclusion_in`
(`reviews.py:9619`). The operation is **`merge-reconcile`**
(`cli.py:1364-1379`, dispatch `cli.py:22395`, call `cli.py:22403-22412`)
→ `ReviewService.reconcile_external_merge` (`reviews.py:8986`), with the
inclusion proof at `reviews.py:9096-9112` / `_prove_included_settlement`
(`reviews.py:9331`) and the settlement tail `_settle_included`
(`reviews.py:9697`) — which deliberately does **not** call
`self._window.record_merge`, because the merge sha is already in
`ci_merge_ledger` under the founder's identity (`reviews.py:9543-9560`).
`_drive_merge` recognises the case and defers zero-write with
`INCLUDED_CANDIDATE_AWAITING_RECONCILE` (`reviews.py:6789-6794`,
`reviews.py:834-838`).

**`pr2-reboot`.** Two distinct things share the name, and both must be
left alone. (1) It is the `project_key` of the only aggregate row in the
live database — the one designation that has ever completed the whole
lifecycle. Nothing in the smallest change below alters the
founder-authority path it used. (2) `cli.py:4066` labels the incident
that motivated the daemon-tick call
`await merge_flow.reviews.reconcile_terminal_ownership()` at
`cli.py:4087`, wrapped in `with suppress(Exception)` at `cli.py:4086` so
it needs no App Server, RPC or session (`cli.py:4081-4083`). That path
reads and writes **no** `aggregate_pull_requests` row, no
`reviews.stack_state`, and no merge settlement: it re-drives
`projection_drift_issues` through `_project_after_merge(reconciling=True)`
(`reviews.py:12135-12146`). Preserving it means preserving the
`suppress` containment, the owner-free property, and `reconciling=True`
dedup semantics — none of which the change below touches.

## 7. The search for an existing combined-head path

All searches `git grep -In` / `-Iin` over the whole worktree at
`19f247c3`. "total / src" = hits in the worktree / hits under
`src/hermes_orchestrator`.

| Searched | total / src | Found |
| --- | --- | --- |
| `integration_branch` | 523 / 175 | Real, but it is the **configured target branch name** (`ProjectConfig.integration_branch`, default `main`) — never a branch this code creates |
| `integration branch` (prose) | 116 / 42 | Prose about that config value |
| `integration/` | 52 / **0** | **Nothing in source.** All hits are `tests/integration/…` paths inside `docs/archive/**`. No `integration/*` ref namespace exists |
| `combined_head` | 462 / 127 | Real — every hit observes, proves or journals a head *someone else pushed* |
| `combined head` (prose) | 229 / 100 | Same |
| `combined-head` | 40 / 19 | The `--combined-head` CLI flag (an **input**) and "combined-head publication intent" |
| `aggregate_head` / `aggregate head` | 52 / 14, 19 / 9 | `aggregate_head_sha`, a **recorded observed** sha (`merge.py:718`, read from the live PR) |
| `stack_head` | 1 / **0** | **Nothing in source** |
| `stacked_head` | 56 / 20 | `stacked_head_sha`, the per-member column recording which combined head it was proven inside (`0110_stacked_candidates.sql:114`) |
| `merge_members`, `merge-members`, `merge_member` | **0 / 0** | **Nothing** |
| `custody_branch` | 71 / 21 | A column/parameter carrying an **existing** candidate branch name (`github.py:970`; `merge_flow.py:1021` sets it from `live_row["branch"]`) |
| `custody-owned`, `owned_branch`, `reviewer_branch`, `merger_branch` | **0 / 0** each | **Nothing** |
| `octopus`, `cherry_pick`, `build_head`, `build_combined`, `compose_head`, `merge_base` | **0 / 0** each | **Nothing** |
| `cherry-pick` | 8 / 1 | Only a **denylist entry** in `codex_ponytail_guard.py:196` |
| `rebase` | 64 / 15 | Only a GitHub merge-method string (`github.py:24`) and a denylist token (`codex_ponytail_guard.py:211`). No local rebase is ever run |
| `merge --no-ff` | 1 / **0** | Docs only (`docs/infra-361-aggregate-member-settlement.md:247`) |
| `merge-base` | 55 / 16 | All read-only ancestry probes (`git.py:392`, `git.py:843`, `verifier.py:760`, `cli.py:8132`) |
| `git merge ` (excluding `merge-base`) | 6 / **0 in src** | Docs plus the **test fixture** `tests/test_stacked_candidates.py:244-286` (`build_real_repo` runs `merge --no-ff` / `merge --squash` to construct the shape production code later verifies) |
| `commit-tree`, `merge-tree`, `update-ref` as argv tokens | **0 / 0** each | **No commit- or ref-creating git plumbing anywhere** |
| `git push` | 72 / 12 | Mostly prose about the Merger's external push, plus the Bash-permit lease checker (`handoff_permits.py:910-938`) |
| `--force` | 30 / 12 | Comments asserting `--force` is never used (`git.py:707`, `:862`, `:905`, `:925`), plus **one real** `--force-with-lease` at `reviewer_fix.py:350` |
| `worktree_add*` / `create_worktree` / `add_worktree` | 60 / 11, **0**, **0** | Three call sites, none for the Reviewer: issue lane leases (`worktrees.py:485`, `:493`), the harness checkout (`cells.py:220`), the post-merge applier (`post_merge.py:650`). `config/roles.yaml:108-118` grants the merger role `git-write`, but **no code provisions a merger checkout** |

**Direct answer: no production code in this repository creates a merge
commit, creates or moves a branch/ref, or pushes a combined head.** The
closest object-creating primitive is `GitVerifier.apply_to_tree`
(`git.py:464-590`), which builds a **tree** sha under a throwaway
`GIT_INDEX_FILE` for patch-equivalence proof — no commit, no parent, no
ref, no push; sole caller `merge.py:487`. The naming around combined heads
is coherent and complete; only the builder is missing.

### Primitives that do exist, for the implementation

`git.py` — `GitVerifier`: `fetch` `:317`, `remote_head` `:326`,
`is_ancestor` `:382`, `head_of` `:402`, `tree_of` `:417`,
`first_parent` `:433`, `changed_paths` `:449`, `apply_to_tree` `:464`.
`WorktreeGit`: `status_of` `:723`, `head_sha` `:740`,
`verified_head_sha` `:747`, `branch` `:793`, `add_all` `:815`,
`commit` `:818`, `push(path, remote, branch)` `:824` (plain, **no refspec,
no sha, no lease**), `fetch` `:829`, `remote_contains` `:834`,
`worktree_add_detached` `:855`, `local_branch_exists` `:874`,
`worktree_add_new_branch` `:896`, `worktree_add_branch` `:914`,
`worktree_remove` `:933`.

**Gaps:** no `merge()`, no `commit_tree()`, no `update_ref()`, no branch
create, and no sha-targeted or leased push in `git.py`. The one leased
push in the codebase is hand-rolled argv at `reviewer_fix.py:346-352`
(`git push --force-with-lease=refs/heads/<branch>:<sha> -- origin
<branch>`) — that is the pattern to copy for a compare-and-set push.

`github.py` — `get_pull_request` `:1916`, `list_open_pulls` `:1933`,
`discover_pull_request` `:1966`, `merge` `:2067`,
`create_pull_request` `:2208`. **There is no `git/refs`, `git/commits`,
`git/trees` or `/merges` endpoint anywhere in `src` (0 hits for all
four), and no `PATCH …/pulls/{n}`** — a PR's head or base can never be
moved through the API; a ref can only move by pushing.

## 8. The missing step, and the ticket's premise tested

### 8.1 The premise, as written, does not hold

> "designating an aggregate would strand approved members at
> `stack_state='pending'` because the Reviewer's prompt forbids pushing to
> Builder branches and nobody else can build the combined head"

The causal clause is false on the evidence. The string "Builder branch"
appears **zero** times in `prompts/`, `docs/` and
`src/hermes_orchestrator/*.py`. The merger prompt does the opposite — it
*commands* the Reviewer to push the combined head, and to push a
corrected founder onto the aggregate PR's own (Builder) branch:

- `prompts/claude-merger.md:202-205`: "Only after prepare succeeds do you
  push that combined head yourself, and only then run
  hermes-orchestrator aggregate-pr stack …"
- `prompts/claude-merger.md:205-206`: "If stack reports that the push
  never landed, push again and re-run stack;"
- `prompts/claude-merger.md:234-243`: "When the founding candidate is
  corrected and you push the correction onto that same branch, transfer
  the founding identity first, with hermes-orchestrator aggregate-pr
  redesignate …"
- `prompts/claude-merger.md:52`: the Reviewer is "the sole integration
  writer".

What the prompt actually forbids is three *other* objects: the
**integration branch** ("Never git merge, cherry-pick, squash, or
rebase-push the configured integration branch directly",
`prompts/claude-merger.md:81-86`, restated `:283-285`); the **pull request
as artifact** ("never create, edit, or push a pull request by hand",
`:56-58`; never adopt a stray, `:74-77`); and it scopes "read-only" to the
**parallel review lanes** only (`:25-26`). `claude-merger.md` and
`codex-merger.md` are byte-identical on every push rule.

There is no code enforcement either. The reviewer-side push to a
candidate branch is *implemented*, at `reviewer_fix.py:344-352`, fenced
only by `--force-with-lease` against the submitted sha. The repository's
own notes say it outright — `docs/infra-397-candidate-notes.md:343-346`:
"nothing protects a `git push` to the candidate branch: it moves the
remote head and the next settlement then fails the exact-remote-head
admission gate". No `.claude/` or hooks directory exists in this worktree
and no config blocks it.

*(Worth one line for the Reviewer's own contract: `claude-merger.md:163-166`
tells the Merger to "fix it on a corrective branch, open and merge the
corrective pull request yourself" for a bounded CI repair, in direct
verbal conflict with `:56-58`'s "never create … a pull request by hand".
The prompt never reconciles the two. Not this ticket's problem, but it is
the line a Reviewer would cite either way.)*

### 8.2 The consequence does hold — for two reasons, not one

**Missing step 1 — the only lifecycle step with no code, and no clearing
command.** Building and pushing the combined head is the single step of
`designate → admit → review → prepare → PUSH → stack → finalize → merge
→ settle` that is prose rather than a supported command (§4, §7). Because
`reviews.stack_state` is written forward-only and never cleared (§3), and
because `stack_state='pending'` blocks both `finalize` and `release`
(`merge.py:2370-2381`, `:3235`, `:3430`), a Reviewer that does not perform
that hand step leaves every member permanently stranded, with **no
supported command that clears it**. That is the ticket's outcome, and it
would happen on a Builder branch and on a Reviewer-owned branch alike. It
is also why the *reason* matters less than the ticket assumed: the hazard
is an unsupported manual step, not a prohibition.

And the strand is reached far earlier than "approved members" implies
(§3.1). Designating an aggregate for agent-orchestration today would
strand it on the **first corrections verdict**, because a
`corrections_required` member is also written `stack_state='pending'`
(`reviews.py:3784`, `:3905`), and permanently, because the reworked
review's supersede does not clear the mirror (`reviews.py:3869-3873`)
while the residue counters ignore `reviews.state`
(`merge.py:2366-2372`). Given the live distribution — 16 of
agent-orchestration's 17 non-terminal reviews are `corrections_required`
(§1) — corrections are the *normal* outcome here, not the exception. So
the ticket's consequence is not merely right; it is reachable on the
first review, before any approval exists, and it is unrecoverable by any
supported command.

**Missing step 2 — a Reviewer-owned head has no possible merge
authority.** This is the one the ticket's own in-scope design walks
straight into, and it is not fixable by pushing harder. Merge authority
for an aggregate is an `approved` review whose `reviewed_sha` is the PR's
head **and whose `branch` equals the PR's head branch**
(`merge.py:2396` clause (e), `reviews.py:6724-6726`). A member's review
carries its own branch (`reviews.py:3934`), so no member can ever be
promoted. An `integration/<id>` branch is nobody's candidate branch, so
`founding_review_id` is unfillable, `finalize` refuses
`AggregateFounderUnapproved` for ever, and `_drive_merge` never runs.
Secondarily, no supported path publishes a PR for a non-candidate branch
(`pull_request_publication.py:562` is keyed to candidate identity;
`prompts/claude-merger.md:56-58` forbids doing it by hand).

**So there are two missing steps, and the second is the larger one.** The
in-scope "Reviewer-owned integration branch" needs a *founder-less*
aggregate authority before the branch ownership question is even
reachable.

### 8.3 What the owned branch actually buys (the real argument for it)

Since the prompt does not forbid pushing a combined head to a Builder
branch, the case for a Reviewer-owned branch has to be made on mechanics,
and it is a good case: **dropping a member from a combined head requires
rewriting the branch.** `prepare` refuses any head that drops a stacked
member (`AggregatePrNotCumulative`, `merge.py:3684`/`:3690`), and
`redesignate` re-proves every stacked member
(`_prove_refound_retains`, `merge.py:3698-3748`). On a Builder's branch
that rewrite is a force-push over someone else's immutable submitted
candidate — which is exactly the hazard
`docs/infra-397-candidate-notes.md:343` names, and which breaks the
candidate's own exact-remote-head admission gate. On a branch the
Reviewer owns, the same rewrite is free and safe. **That is what makes
acceptance bullet 5 — "a red combined CI run has an agent-runnable way
forward (drop a member, retry) and never strands the members" —
implementable at all.** It should be stated as the reason, in place of the
prompt claim.

## 9. Smallest change

A Reviewer-owned integration branch, a founder-less aggregate authority,
one new supported command that closes the code hole, and one that clears
the fail-closed state. No new custody table; `aggregate_pull_requests`
and the existing `aggregate_stack_members` / publication / effect
journals carry everything.

### 9.1 The design

1. **One additive migration, `0130_aggregate_integration_authority.sql`.**
   On `aggregate_pull_requests`: `authority_kind TEXT NOT NULL DEFAULT
   'founder' CHECK (authority_kind IN ('founder','integration'))` and
   `integration_seed_sha TEXT`. On `aggregate_stack_members`: widen the
   `state` CHECK to add `'excluded'`. Nothing else. `'founder'` is the
   default, so every existing row — including `pr2-reboot`/3605 — reads
   and behaves byte-identically.

2. **`aggregate-pr open`** (new verb, the only genuinely new one): the
   Reviewer creates `integration/<project>-<designation_revision>` in a
   scratch worktree at `origin/<integration_branch>`, commits one empty
   seed commit, pushes it, publishes the PR through the existing
   `PullRequestPublisher` (so the one-open-PR rule, the journal, the
   adoption/reconcile paths and `awaiting_integration_binding` all keep
   working), and calls `designate` with `authority_kind='integration'`,
   `integration_seed_sha` = the seed, `founding_candidate_sha` = the seed,
   `founding_review_id` NULL for ever. The seed exists so the PR is never
   empty (GitHub refuses an empty PR) and so member #1 is symmetric with
   every other member — no member is ever the founder, so the
   chicken-and-egg of "review before the PR exists" never arises.

3. **Members are unchanged.** Every queued candidate's branch differs
   from `integration/…`, a live designation names that PR, so integration
   admission binds it as a stack member and publication answers
   `awaiting_integration_binding` — all existing code. Approval binds the
   aggregate PR (`merger_turns.py:3857`), `stack_state='pending'`.

4. **`aggregate-pr integrate --project P --pr N --candidate SHA
   --expected-revision REV`** (extends the surface, replaces the hand
   step): in one supported command — `prepare` (unchanged service call),
   then build the combined head in the Reviewer's scratch worktree with
   `git merge --no-ff` of the member's exact reviewed sha onto the
   tracked head, then push the owned branch with
   `--force-with-lease=refs/heads/integration/…:<tracked head>`, then
   `stack` (unchanged service call). A merge that conflicts, or a member
   whose sha is not fetchable, aborts **before** `prepare` is called, so
   nothing is journalled. `--no-ff` matters: it keeps every member's own
   sha a true **ancestor** of the combined head, which is precisely what
   `_classify_incorporation` (`merge.py:4145`), `_prove_cumulative`
   (`merge.py:3679`) and `settle_stacked_members` (`reviews.py:8336-8370`)
   already prove. (`GitVerifier.apply_to_tree` is the wrong primitive
   here: it yields a tree, not a commit containing the member, so every
   incorporation would classify `'rewritten'` and demand a renewed
   review.) A crash between push and `stack` is already covered by
   `aggregate-pr reconcile` (`merge.py:4683`), which `integrate` should
   run first, idempotently.

5. **`finalize` gains one branch.** When `authority_kind='integration'`,
   `_founding_authority_refusal` is replaced (not extended) by
   `_integration_authority_refusal`: at least one member in state
   `'stacked'`; every such member's review `approved` with
   `merge_sha IS NULL`; and the tracked head equal to the live PR head
   (the existing check). `_nonterminal_obligations` runs unchanged. The
   founder clauses are simply not evaluated — the cheapest possible shape,
   and it deletes a check rather than adding one for this authority.

6. **`aggregate-pr land --project P --pr N --expected-revision REV`**
   (new verb): the one thing the founder's review used to do. It proves
   `state='finalizing'` and `live head == finalized_head_sha ==
   head_sha`, merges through the **existing** `GitHubClient.merge` with
   `expected_head_sha` under `MergeEffectJournal` (effect id
   `merge:aggregate:<project>:<pr>:<designation_revision>`), records the
   landing proof with the **existing** `_prove_landing` /
   `_settle_aggregate_stack`, and then calls the **existing**
   `settle_stacked_members`. Every member integrates through the same
   `_finish_proven_transition` tail it does today, so each keeps its own
   review, provenance, receipt, projection and Linear effect id
   (§6) — acceptance bullet 6 needs no new code at all. One decision it
   forces: the `ci_merge_ledger` row keyed `(project_key, merge_sha)`
   must be owned by the aggregate designation instead of the founding
   review (`reviews.py:7280-7283`, `members_gated` `reviews.py:8328-8332`).

7. **`aggregate-pr exclude --project P --pr N --candidate SHA
   --expected-revision REV [--reason …]`** (new verb; the clearing
   command the lifecycle is missing): for a member in `'pending'` **or**
   `'stacked'`, in one transaction it sets the member row `'excluded'`,
   clears `reviews.stack_state` to NULL, and routes the review back to
   its Builder through the **existing** approved-unmerged rework
   transition (`MergerTurnService._maybe_rework_approved_unmerged` /
   `ReviewService.rework_approved_unmerged_in`,
   `docs/infra-249-approved-unmerged-rework.md:15-50`) — so the Builder
   gets an ordinary correction and resubmits normally. Then it rebuilds
   the combined head from the seed plus the remaining `'stacked'` members
   and republishes it, which is legal **because the branch is the
   Reviewer's**: for `authority_kind='integration'` the cumulative rule is
   evaluated against the *remaining* ledger, not the prior head. That one
   command answers three acceptance bullets: the conflicting member is
   excluded and corrected while the rest land (4), a red combined run has
   an agent-runnable way forward (5), and `stack_state='pending'` finally
   has a clearing command.
   For `authority_kind='founder'` the verb refuses — nothing about
   `pr2-reboot`'s path changes.

8. **Reversal.** A finalized integration aggregate returns to
   `'accepting'` through the **existing** `redesignate_founder`
   `'finalizing' → 'accepting'` recovery (`merge.py:2726`, matrix at
   `docs/infra-288-stacked-candidates.md:355-400`), which for
   `authority_kind='integration'` needs only to skip the founder-state
   rows and keep the ledger — reuse, not a new verb. An
   `integration`-authority designation with an empty ledger is releasable
   by the existing `release`, which also closes the PR.

9. **The `'pending'` mirror is cleared wherever a member leaves the
   ledger — including the leak (§3.1b).** `record_verdict_in`'s supersede
   statement (`reviews.py:3869-3873`) must clear `stack_state` in the same
   `UPDATE` that supersedes a review, and `exclude` must accept a
   `state='superseded', stack_state='pending'` row as its input. This is
   the smallest possible fix for a live latent defect and it is a
   **prerequisite** for using an aggregate at all on a project where
   corrections are the norm — it should land in the first slice that
   touches `reviews.py`, not last. While there: either wire
   `needs_renewed_review` or drop the column; today it is written only as
   `0` (§3.1c), and a column that lies is worse than one that is absent.

Out of scope stays out: no Builder branch is written, no second PR is
opened (the integration PR *is* the one open PR), no member merges
without its own approval (clause 5), no new custody table, and no
`pr2-reboot` behaviour changes.

### 9.2 File:line touch points

| What | Where | Change |
| --- | --- | --- |
| Migration | `src/hermes_orchestrator/migrations/0130_aggregate_integration_authority.sql` (new; 0129 is current) | `authority_kind`, `integration_seed_sha`, widen `aggregate_stack_members.state` CHECK |
| Model | `merge.py:1921` (`AggregatePullRequest`), `_aggregate_row_to_model` | two fields |
| Designate | `merge.py:2495-2660` (INSERT `:2639-2657`, re-designate UPDATE `:2609-2637`) | accept `authority_kind` / seed; skip `_founding_review_id` (`merge.py:2196-2254`) for `'integration'` |
| Finalize | `merge.py:3124-3274`, call site `merge.py:3252` | dispatch to `_integration_authority_refusal` beside `_founding_authority_refusal` (`merge.py:2396`) |
| Obligations | `merge.py:2320-2392` | unchanged (deliberately) |
| Prepare | `merge.py:3749-3933`, `_prove_cumulative` `merge.py:3646-3697` | cumulative rule evaluated against the remaining ledger for `'integration'` |
| Stack | `merge.py:4216-4325`, `_record_member_in` `merge.py:4463`, `stack_state` write `merge.py:4595` | unchanged |
| Exclude | `merge.py` (new `exclude`), `merger_turns.py` `_maybe_rework_approved_unmerged`, `ReviewService.rework_approved_unmerged_in` | new verb; rework must accept a stack member (its bound PR is the aggregate, so the own-head drift check must read the member's own sha, not the PR head) |
| **The mirror leak** | `reviews.py:3869-3873` (supersede UPDATE), residue counters `merge.py:2366-2372` / `reviews.py:8731-8737` | clear `stack_state` when a review is superseded; §9.1 item 9. Live defect, no dependency on the rest |
| Dead column | `merge.py:4566`, `:4572`, `:1958`, `:2044`, `cli.py:22234` | wire or drop `needs_renewed_review` |
| Land | new `merge.py` `land`, reusing `merge.py:217-283` (`IntegrationMerge.merge_approved`), `github.py:2067`, `github.py:424` | new verb |
| Landing proof + fan-out | `reviews.py:8548` `_prove_landing`, `reviews.py:8626` `_settle_aggregate_stack` (UPDATE `:8694-8708`), `reviews.py:8252` `settle_stacked_members` | callable without a founding review id |
| CI ledger owner | `reviews.py:7280-7283`, `reviews.py:8328-8332`, `ci_window.py` | ledger owned by the designation for `'integration'` |
| Merge gate | `reviews.py:6957-6975` (`prove(combined_head_sha=…)`), `aggregate_merge_evidence` (migration 0112) | reached from `land` instead of `_drive_merge` |
| Git primitives | `git.py:703` `WorktreeGit` | add `merge_no_ff`, `commit_empty`, `create_branch`, `push_with_lease` (copy the argv shape of `reviewer_fix.py:346-352`); `worktree_add_new_branch` `:896` and `fetch` `:829` already exist |
| Owned-branch publication | `pull_request_publication.py:490-700` (`ensure` `:562`), `github.py:2208` `create_pull_request`, `github.py:1630` `record_awaiting_integration_binding` | publish a Reviewer-owned head_ref through the same journal |
| CLI | `cli.py:2449-2591` (parsers), `cli.py:22097-22319` (dispatch), except tuple `cli.py:22295-22305` | three verbs: `open`, `integrate`, `land`, `exclude`; add `AggregateReconciliationHold` and the new refusals explicitly |
| Prompt | `prompts/claude-merger.md:184-243`, `prompts/codex-merger.md:169-228` | replace "push that combined head yourself" with `aggregate-pr integrate`; add `exclude` and `land` |
| Docs | `docs/infra-288-stacked-candidates.md`, `docs/operations/candidate-queue.md:140-155` (clear-a-stuck-state table), `docs/review-contract.md` | new authority + clearing commands |

**Pre-existing defects found while mapping, worth fixing in whichever
slice owns the file** (neither is caused by this change): `aggregate-pr
finalize` against a live `ci_repair_custody` PR returns a `CustodyTarget`
(`merge.py:3283`, `:3384`) whose attributes the CLI does not have
(`cli.py:22253-22261` reads `project_key`, `state`,
`finalized_head_sha`, `head_sha`, `revision`, `founding_review_id`;
`CustodyTarget` at `merge.py:573-611` has only `kind`, `table`, `row`,
`designation_revision`, `pr_number`) → `AttributeError`, outside the
except tuple, so a traceback instead of a typed refusal. And the CLI never
passes `pr_number` to `reconcile` (`cli.py:22272`), making the INFRA-364
repair branch at `merge.py:4710-4712` unreachable.

### 9.3 Commands: extend before adding

Searched for an existing verb to extend, so the new surface is as small as
possible: `aggregate-pr {designate, redesignate, release, stack, prepare,
finalize, reconcile}` (`cli.py:2449-2591`); `merge-reconcile`
(`cli.py:1364-1379`); `merge-settle`; `ci-repair-begin` /
`ci-repair-merged`; `candidate submit` / `candidate-ready` /
`candidate-withdraw`; `integration-reconcile`; `work-graph reconcile`.
None of them builds, pushes or excludes anything, so none can absorb
`integrate`, `land` or `exclude`.

- **extend** `aggregate-pr designate` with `--integration` (or make
  `open` a thin wrapper that creates the branch and PR then calls it);
- **add** `aggregate-pr integrate` — the supported replacement for the
  hand push, wrapping `reconcile` + `prepare` + merge + leased push +
  `stack`;
- **add** `aggregate-pr land` — the founder-less merge + settle;
- **add** `aggregate-pr exclude` — the clearing command for
  `stack_state='pending'`/`'stacked'`;
- **extend** `aggregate-pr redesignate` to cover
  `'finalizing' → 'accepting'` for `'integration'` authority (no new
  verb for reversal);
- and, separately and cheaply, **add** the long-deferred
  `aggregate-pr status` (`docs/infra-288-stacked-candidates.md:1108`) over
  the already-written `get`/`members`/`intent` readers — an agent cannot
  repair a state it cannot read.

Every refusal must name its clearing command in the message text, per the
operator rule.

### 9.4 Review contract, per changed operation

Format per `docs/review-contract.md:18-56`.

**`aggregate-pr open` (designate with integration authority)**
*Entry point*: `cli.py` `aggregate-pr open` dispatch → branch create +
seed commit + leased push → `PullRequestPublisher.ensure` →
`AggregatePrCoordinator.designate(authority_kind='integration')`.
*State*: one `aggregate_pull_requests` INSERT with `authority_kind`,
`integration_seed_sha`, `founding_review_id` NULL; one
`pull_publications` row; one remote ref and one PR created.
*Identity*: the PR's `base_ref == project.integration_branch`
(`merge.py:2539`), no other live designation (`merge.py:2554`), the pushed
ref at exactly the seed sha under `--force-with-lease` against
non-existence.
*Retry*: an identical replay converges — the ref already at the seed and
the publication journal row already `published` make it a no-op; a crash
after the push and before the PR is recovered by re-running `open`
(publication's own discovery adopts the PR, `reused`).
*Refusal*: typed, zero writes; a ref that exists at another sha refuses
and names `aggregate-pr release` to retire the designation.
*Cases*: normal success, duplicate/replay, interrupted external action
(push landed, PR not created; PR created, designate not committed),
competing mutation (two `open` calls — the ref lease and the single-row
`project_key` primary key each yield one winner).

**`aggregate-pr integrate`**
*Entry point*: `cli.py` dispatch → `reconcile` → `prepare` →
`WorktreeGit.merge_no_ff` + `push_with_lease` → `stack`.
*State*: `intent_state='pending'` then cleared; one
`aggregate_stack_members` row; `reviews.stack_state='stacked'`;
`head_sha`/`revision` advance; the owned ref moves.
*Identity*: `expected_revision` CAS (`merge.py:3834`), live head ==
tracked prior head (`:3841`), prior head an ancestor of the combined head
(`:3679`), the member's admission binding (`merge.py:3447-3548`), and the
push's `--force-with-lease` against the tracked head.
*Retry*: replay after a landed push is `stack`'s existing no-op; after an
unlanded push it is `AggregatePrPushUnlanded` with the intent kept
(`merge.py:4306-4310`); a crash anywhere between is resolved by
`aggregate-pr reconcile` (`merge.py:4683`, `intent_cleared` /
`intent_completed` / `head_drift`).
*Refusal*: a conflicting merge refuses **before** `prepare`, so zero
writes and nothing journalled, and the message names `aggregate-pr
exclude` as the way forward.
*Cases*: all six.

**`aggregate-pr land`**
*Entry point*: `cli.py` dispatch → new `AggregatePrCoordinator.land` →
`IntegrationMerge.merge_approved` → `_settle_aggregate_stack` →
`settle_stacked_members`.
*State*: one `github_merge_effects` row (effect id
`merge:aggregate:<project>:<pr>:<designation_revision>`); the aggregate
row `'finalizing' → 'settling'` with the landing proof; per member a
`merged` review, a receipt, `stack_state='integrated'`, a membership row
`'integrated'`, and its own post-merge projection; one `ci_merge_ledger`
row owned by the designation.
*Identity*: `state='finalizing'`, `live head == finalized_head_sha ==
head_sha`, `expected_head_sha` on the GitHub call, every member's
`stacked_head_sha` proven against the **landed combined head**
(`reviews.py:8336-8370`).
*Retry*: the merge-effect journal makes the GitHub call
claim-once/replay-safe (`github.py:448-610`); `resume_settlements` and
`reconcile_stacked_candidates` already converge a partial fan-out; an
unprovable member is left `'stacked'` and the row stays `'settling'`.
*Refusal*: typed, zero writes; a member whose review stopped being
approved between finalize and land refuses and names `aggregate-pr
exclude`.
*Cases*: normal success, replay, stale input, interrupted external
action, follow-on transition (closure only with no residue).

**`aggregate-pr exclude`**
*Entry point*: `cli.py` dispatch → new `AggregatePrCoordinator.exclude`
composed on one connection with
`ReviewService.rework_approved_unmerged_in`.
*State*: the member row `'excluded'`; `reviews.stack_state` NULL and the
review `corrections_required` with `review.rework_reopened`; the
settlement revoked `failed` with a `revoked_for_rework:` reason; the
lease returned to the Builder; the correction delivered once; the
combined head rebuilt and the owned ref rewritten; `revision` advances.
*Identity*: `expected_revision` CAS; the member belongs to this
designation at this `designation_revision`; no merge effect exists for
that review (`docs/infra-249-approved-unmerged-rework.md:25-32`); the
rebuilt head cumulative over the **remaining** ledger.
*Retry*: an identical replay is a no-op returning the excluded member; a
crash before the ref rewrite leaves the ledger consistent and the rebuild
is re-runnable; `reconcile` resolves any pending intent first.
*Refusal*: `authority_kind='founder'` refuses by name; a member already
`'integrated'` refuses by name; both zero-write.
*Cases*: all six, plus two explicit ones — "the rest still land"
(exclude one of three stacked members, then `finalize` and `land` the
other two), and the leaked `state='superseded', stack_state='pending'`
row (§3.1b) cleared so `finalize` stops refusing.

### 9.5 Slice decomposition

Four independent slices. `merge.py` is partitioned by method so two
slices never edit the same function.

**Slice A — owned branch, authority column, publication.** Owns
`migrations/0130_*.sql`; `git.py` (`merge_no_ff`, `commit_empty`,
`create_branch`, `push_with_lease`); `pull_request_publication.py`;
`merge.py` *only* `designate` / `_aggregate_row_to_model` / the model
dataclass; `cli.py` `aggregate-pr open`. Delivers: the Reviewer can
create, push and publish `integration/<id>` and designate it with
`authority_kind='integration'`. Verifiable alone over a real disposable
repo; changes no existing behaviour (the default keeps every current row
`'founder'`).

**Slice B — `integrate`: the supported combined head.** Owns the new
integration module and `cli.py` `aggregate-pr integrate`; touches
`merge.py` *only* `prepare`'s cumulative-rule dispatch. Depends on A for
the git primitives. Delivers acceptance bullets 2 and 3 up to
`stack_state='stacked'`. Also updates `prompts/*-merger.md:184-243`.

**Slice C — `finalize` + `land` + settle under integration authority.**
Owns `merge.py` `finalize` / `_integration_authority_refusal` / new
`land`; `reviews.py` `_settle_aggregate_stack` / `settle_stacked_members`
entry (founder-id optional); `ci_window.py` ledger ownership; `cli.py`
`aggregate-pr land`. Depends on B for a stacked member to exist.
Delivers bullets 2, 3 and 6 end to end — two approved candidates land
under one CI run.

**Slice D — `exclude`, the mirror leak, reversal, `status`.** Owns
`merge.py` `exclude` / `redesignate_founder`'s integration branch;
`reviews.py` `record_verdict_in`'s supersede statement (clear
`stack_state`) and the rework-accepts-a-stack-member change with
`merger_turns.py`; `cli.py` `aggregate-pr exclude` / `status` and the
refusal-except tuple; `docs/operations/candidate-queue.md` clearing table.
Delivers bullets 4 and 5, and the clearing command the lifecycle has
always lacked. **Ordering caveat:** its `reviews.py` half (§9.1 item 9)
is a live-defect fix with no dependency on A–C and should be pulled to
the front — without it, any designation on a project whose reviews mostly
end in corrections is unrecoverable, so a first live trial would strand
itself. The rest of D depends on C. This is the slice that satisfies the
operator's fail-closed rule; it is not optional and must not be deferred
past first use.

The two pre-existing CLI defects in §9.2 belong to Slice C (`finalize`'s
`CustodyTarget`) and Slice D (`reconcile`'s missing `pr_number`).

### 9.6 Open questions that need an operator or product decision

1. **Is the Reviewer-owned branch worth slice C at all, or is the cheaper
   win the one-line fix?** Since nothing forbids pushing a combined head
   to the founder's branch (§8.1) and that path has landed in production
   once, `aggregate-pr integrate` alone — slices A′ (git primitives only)
   and B, roughly one slice of work — would give agent-orchestration
   batched landing **today**, on the founder shape, with no new authority.
   The owned branch costs slices A, C and D on top, and buys exactly one
   thing: the ability to drop a member from a combined head without
   force-pushing a Builder's branch (§8.3). *Recommendation: do both, in
   that order — ship `integrate` on the founder shape first so throughput
   moves this week, then the owned branch as the durable shape. But the
   sequencing is the operator's call, and the ticket as written starts
   with the expensive half.*
2. **Merge method for the integration PR.** A `squash` merge collapses
   the seed commit and every member's history into one commit on `main`,
   which loses each member's individual commits but keeps `main` linear
   and matches what `pr2-reboot` did (`landed_relation =
   'combined_tree_equivalent'`). A `merge` commit preserves every
   member's commits and the seed's empty commit. The settlement code
   proves both (`reviews.py:8548`), so this is a repository-history
   preference, not a constraint.
3. **Does the aggregate designation own the `ci_merge_ledger` row?**
   Today it is owned by the founding review (`reviews.py:7280-7283`).
   Under integration authority there is no founding review, so ownership
   must move to the designation. That is a small change to a shared
   ledger identity and worth an explicit decision rather than an
   implementer's choice.
4. **How many members per combined head?** The rehearsal composed 23
   lanes with 7 needing hand resolution; under this design each of those
   7 becomes an `exclude` plus a Builder correction. A cap (say 6–8
   members per run) trades CI batching against the blast radius of one
   red run. *Recommendation: no cap in code; the Reviewer stops adding
   members when CI is green and lands.*
5. **Who may call `aggregate-pr land`?** There is no authority check on
   any `aggregate-pr` verb today (§2), and `land` merges to `main`
   without a review row naming the head. That is a real widening of who
   can merge, even though `designate`/`finalize` are already unguarded.
   *Recommendation: leave it unguarded for consistency and agent
   repairability, and record the widening explicitly rather than adding
   the project's first command-authority check inside this ticket.*
6. **The prompt's internal conflict** at `prompts/claude-merger.md:56-58`
   versus `:163-166` (never create a PR by hand / open and merge the
   corrective PR yourself) should be resolved by whoever owns the Reviewer
   contract, since slice A makes the Reviewer publish a PR for a branch
   that is not a candidate's.
