# INFRA-444: advance review evidence for a queued candidate

Diagnosis first, per the issue's own boundary ("Start with a written
diagnosis (no code)"), then the smallest coherent first slice: a queued
candidate can receive advance review evidence, and a
`corrections_required` finding can be returned to the lead, without the
candidate ever holding the publication slot. The exact-head approval path
(`submit-review`, CI, mergeability, merge) is untouched.

**Pre-submit critique revision.** The first pass added a dedicated
`advance_review_evidence` table carrying `verdict_json`/`finding`/
thread-generation columns alongside the `reviews` row `corrections_
required` already wrote — a second review store, exactly what the issue's
own boundary names out of scope ("reuse the INFRA-375 evidence path").
It also computed staleness but never refused anything with it, and tied
'clear' and `corrections_required` to one shared identity row, which
made a legitimate upgrade from 'clear' to a real correction (the
Reviewer looks again and finds something, while the candidate is still
queued) read as a conflict. §1d/§1e/§3 below are the corrected design:
'clear' evidence is a plain event on the EXISTING `events` table,
`corrections_required` stays exactly on the EXISTING `reviews` row it
already used, staleness is enforced (not just computed) at the moment
evidence is recorded, and the two finding kinds share no identity to
conflict over.

**Merger correction ca0959ed.** Two more defects on that same revision,
both fixed here, on top of 403f75fa (not a correction to it):

1. (Critical) The staleness probe compared against
   `git.head_of(project.repo_path, project.integration_branch)` -- the
   LOCAL branch ref, never fetched. A local checkout can sit arbitrarily
   far behind `origin` (the live incident: this host's own local `main`
   behind `origin/main`), so the probe both missed real upstream
   collisions the stale local ref never saw and refused perfectly good
   candidates whose base was a real ancestor of the actual remote head.
   Fixed by fetching `origin` first and comparing against
   `origin/<integration_branch>`, the exact idiom
   `merge.IntegrationMerge._prove` and
   `aggregate_integration_open._seed` already use; a failed fetch
   refuses typed, with the same zero-write guarantee every other
   refusal here carries, never a silent fallback to the local ref.
2. (Important) `_record_advance_corrections` handed a pre-existing
   `reviews` row for the event blind to `record_verdict_in`, so its
   generic "review id is already bound to a different candidate"
   `ValueError` (a REAL condition: the slot review for this event may
   already be `approved`) -- and a refused sol→fable lease handback
   (`ReworkSettlementBlocked`) -- surfaced as raw, unhandled tracebacks
   instead of a typed CLI refusal, and the pending-wake check was
   skipped whenever ANY row already existed for the event, not just a
   genuine replay. Fixed: the existing row's own state/identity is
   checked FIRST -- only an exact `corrections_required` replay of THIS
   candidate may proceed; everything else refuses outright, zero
   writes -- and both exceptions `record_verdict_in` can still raise are
   now mapped to `SubmissionRejected` with the reason.

## 1. Diagnosis

### 1a. What holds the slot today, and why

INFRA-221's rule (`_reviewer_is_held`, `codex_merger.py`) is: nothing is
released to the Reviewer thread until the current candidate's verdict is
durably settled, and a candidate is reviewed only once it owns the slot.
Concretely: `CodexMerger.register_wake` leaves a second candidate's wake
row `pending` (`release_or_queue`, INFRA-221 docstring) while an earlier
wake for the project is `claimed`/`delivered`/`admitted`; the queued row
*is* the queue entry (`docs/operations/candidate-queue.md`). The one
place a verdict may be recorded today, `MergerTurnService.submit_review`,
only ever settles `outstanding_wake`'s own return value — and that
method is explicitly, permanently restricted to exactly
`'admitted'`/`'delivered'` (INFRA-223, `merger_turns.py:1076-1084`: "the
RETURN below is deliberately limited ... and must stay that way"). So
today, review work and slot occupancy are the same interval by
construction: nothing can be proven about a queued candidate until it is
delivered.

### 1b. What can be proven from the SHA alone vs. what needs the exact head

The codebase already draws this exact line, twice, for a different
reason (never to let a queued candidate skip the slot — always to let a
`corrections_required` verdict settle without credentials):

* `review_intake.CandidateAdmission._run_checks`'s `external_gates` split
  (INFRA-212/217, `review_intake.py:742-772`). The **LOCAL** half — the
  immutable manifest, the wake envelope's exact match against it, the
  ready reviewer channel — needs nothing but durable local state. The
  **EXTERNAL** half — remote branch head, base policy's fetch, the
  intake gate's CircleCI/GitHub reconciliation and the one-open-PR rule —
  crosses a boundary and needs credentials. `merger_turns._settle_wake`
  already passes `external_gates=False` for a `corrections_required`
  verdict for exactly this reason: "it opens no pull request, merges
  nothing, and its only durable effects are the review row and the
  correction packets routed to the lead."
* `merger_turns.MergerTurnService.submit_review`'s own docstring
  (INFRA-212): "every validation … is proven from durable local state, so
  a `corrections_required` submission validates, persists and settles
  … with no Linear, GitHub, CircleCI, App Server, Keychain, network or
  cmux access at all. Only an approval … reaches the credentialed
  steps."

So the codebase's own boundary is not "candidate SHA vs. exact head" in
the abstract — it is **"crosses an external boundary" vs. "does not."**
Diff reading, tests on the candidate tree, a second-mechanism search, and
critique are all local-state operations over an immutable manifest
(`manifests.CandidateManifest`: `event_id`, `candidate_sha`, `base_sha`,
`branch`, `changed_files`, sealed by a content digest at the freeze
boundary — INFRA-358). CI and mergeability are the only things that
*must* wait for the exact published head, because they are questions
about GitHub/CircleCI state that does not exist until a pull request is
open at that exact SHA.

### 1c. What `record_verdict_in` itself actually requires

Read end to end (`reviews.py`, `record_verdict_in`): it takes an
`AdmittedCandidate` (`project_key`, `manifest`, `thread_id`,
`generation`, `drift`, `stack_binding`) and a `ReviewVerdict`. It never
reads `wake_deliveries` and never calls `admit_wake` (the
one-admitted-candidate-per-project compare-and-set) — that CAS happens
strictly *before* `record_verdict_in` is ever called, in
`CandidateAdmission.admit`, run by `_settle_wake`. The `AdmittedCandidate`
dataclass itself documents a mode with no `pr_number` and no admission
CAS at all: `review_intake.py:510-516`, "`None` for … every admission
that ran with `external_gates=False` (a `corrections_required`
settlement, which crosses no external boundary and merges nothing)."
`record_verdict_in`'s `corrections_required` branch writes: the `reviews`
row (`pr_number` conventionally `0` when there is no pull request —
proven by the existing test
`test_no_pull_request_settles_corrections_required_with_pr_number_zero`
and by `reconcile_external_integration`'s own "`pr_number` 0 — there is
no PR, never a fabricated one"), `review.recorded` + `review.corrections`
events, the sol→fable worktree lease CAS
(`_return_writer_to_fable_in` — keyed on the *issue's* lease and the
exact `reviewed_sha`, not on wake state at all), and the correction
delivery (`_deliver_review_correction_in` →
`LeadCorrectionOutbox.deliver_in`). **None of this requires the
candidate to have ever been admitted or delivered.** The one piece
missing for a queued candidate is the wake's own terminal write, which
`record_verdict_in` never performs (its caller does, via
`CodexMerger.release_delivered_wake` / `complete_admitted_wake_in` — both
scoped to `'delivered'`/`'admitted'`, neither applicable to a `'pending'`
row). This is exactly why the `corrections_required` half of this slice
needed almost no new storage at all: `record_verdict_in`, called
directly with a hand-built `AdmittedCandidate`, already does everything
a queued candidate's correction needs.

### 1d. Search for an existing mechanism to reuse

Searched (by name and by shape) before settling on the design in §1e:

* **The `events` table itself** (`migrations/0001_initial.sql`,
  `events.py`) — the mechanism actually reused for 'clear' evidence.
  Append-only, already the durable home for every other advisory/
  provenance fact this codebase records beside a `reviews` row
  (`review.recorded`, `review.corrections`, `review.return_pending`, …),
  already has the exact identity primitive needed
  (`events.event_id UNIQUE`, so a deterministic id makes a replay a
  plain `SELECT` and a duplicate `INSERT` structurally impossible), and
  — the concrete reason this reads efficiently — migration 0130
  (INFRA-429) already added `events_type_aggregate_idx ON
  events(event_type, aggregate_id, sequence)`, which is exactly the
  shape a `WHERE event_type = 'review.advance_evidence' AND aggregate_id
  = ?` lookup needs. The deterministic-event-id idiom itself
  (`_ensure_return_pending_in`'s `f"event:review.return_pending:
  {review_id}"`, checked with `SELECT 1 FROM events WHERE event_id = ?`
  before appending) is reused verbatim, not reinvented.
* **`reviews.reconcile_external_integration`'s `review_evidence_path` /
  `review_evidence_sha256`** (INFRA-347). The closest existing shape to
  "durable, identity-bound evidence, distinct from a formal `reviews`
  row" — but bound to a *file on disk* hashed at settlement, built for a
  review that happened entirely outside this system (no wake, no
  manifest). Its pattern (verify the exact identity before trusting
  evidence, refuse rather than silently trust) is echoed in the
  staleness proof (§1e point 4), not reused as storage.
* **`candidate_withdrawal._terminalize_wake`** (INFRA-187). The only
  existing wake-terminal write that CASes straight from `'pending'`
  rather than through `'admitted'`. Reused as the precedent for
  `reject_pending_wake_in`'s CAS shape (same `UPDATE … WHERE state =
  'pending'` idiom), not reused directly: its own precondition
  (`attempts = 0`, fully unbound — "never dispatched at all") is
  narrower than needed here, and its job (undo a mistaken submission,
  reset the branch) is a different operation from routing a real
  correction to the lead.
* **`manifests.CandidateManifest`** (INFRA-358/372/375). Already the
  exact identity — `event_id` (embeds `candidate_sha` + `base_sha` via
  the manifest digest), `changed_files` — a "queued immutable review
  evidence" mechanism needs. Reused directly as the identity the
  advance-evidence event is keyed on and the source of the staleness
  probe's file list; no second identity scheme invented.
* **`review_intake.CandidateAdmission`'s `external_gates` split** and
  **`submit_review`'s corrections-only credential-free path**
  (INFRA-212/217). The precedent for "what can be proven and acted on
  without crossing GitHub/CI" — reused as the exact boundary advance
  review may act inside: never open, discover or close a pull request;
  never call GitHub, CircleCI or Linear directly.
* **`ReviewService.record_verdict_in` / the `LeadCorrectionOutbox`**.
  The existing, fully-proven "write a `corrections_required` review and
  return the issue to its lead" mechanism. Reused **directly** (called
  with a hand-built `AdmittedCandidate`, exactly as `_settle_wake`
  already does after its own `CandidateAdmission.admit`) rather than
  re-implemented, and — the correction from the first pass — with NO
  second write anywhere else: `corrections_required` from advance review
  lands in `reviews` and only `reviews`, byte-identical in shape to an
  ordinary approval-track correction.
* **Rejected: a dedicated `advance_review_evidence` table** (the first
  pass's own design). It duplicated identity and content the `events`
  table and the `reviews` table already carry between them, needed its
  own migration, and — because it gave 'clear' and `corrections_required`
  one shared row per `event_id` — made a later `corrections_required`
  finding for an already-'clear'-marked candidate look like a competing
  write instead of the ordinary supersession it is. Removed.

### 1e. The smallest change

Extend the existing queue entry (`wake_deliveries.state = 'pending'`, the
row that already *is* the queue) with a second, narrower entry point that
may act on it *without* claiming it — writing to the two stores that
already exist, never a third:

1. A new `MergerTurnService.advance_review` entry point, gated by the
   SAME read-only checks `submit_review` already runs
   (`check_submission_gates`, reused verbatim — project, held-review,
   channel-ready, provenance, self-review), but reading the EXACT wake
   row by `(project_key, event_id)` instead of `outstanding_wake` — so
   INFRA-223's "admitted/delivered only" restriction is never touched.
2. A 'clear' finding (nothing found against this exact SHA so far) is
   appended as a plain `review.advance_evidence` event on the EXISTING
   `events` table, deduplicated by a deterministic event id keyed on
   `(project_key, wake event_id, candidate_sha)`
   (`ReviewService.record_advance_clear_evidence_in`). No new table, no
   migration. The wake is completely untouched — still `'pending'`,
   still in its exact place in line.
3. A `corrections_required` finding is delivered by calling
   `ReviewService.record_verdict_in` **directly**, exactly the way the
   atomic rework-settlement path already does, with a hand-built
   `AdmittedCandidate` from the queued wake's own manifest — landing in
   the ORDINARY `reviews` row, nowhere else. The wake is retired straight
   from `'pending'` to `'rejected'` (`CodexMerger.reject_pending_wake_in`,
   the one new wake-state CAS, mirroring
   `candidate_withdrawal._terminalize_wake`'s shape) in the SAME
   transaction. `admit_wake`'s one-admitted-candidate CAS is never
   called — the candidate never occupies the slot.
4. Staleness is enforced, not just computed: before a FRESH 'clear' event
   is written, `ReviewService.advance_evidence_staleness_reason` (a
   read-only probe — `GitVerifier`, reused unchanged) fetches `origin`
   and checks whether `origin/<integration_branch>` has already moved
   under one of the candidate's own touched files since the candidate's
   base — never the bare LOCAL branch ref, which can lag the real
   remote arbitrarily far behind (merger correction ca0959ed: the exact
   fetch-then-compare-`origin/<branch>` idiom
   `merge.IntegrationMerge._prove` / `aggregate_integration_open._seed`
   already use; a failed fetch refuses typed here too, never a silent
   fallback to the local ref). A stale finding is refused OUTRIGHT —
   `SubmissionRejected`, zero writes — never recorded. The identical
   probe is exposed read-only as `advance-review-status --project P
   --event E --candidate-sha S` for a reader to re-check an
   already-recorded event before trusting it (a stale read is reported
   as though the event were absent); neither call ever touches
   `submit-review`'s own exact-head proof.
5. 'clear' and `corrections_required` share NO identity to reconcile: the
   `events` table and the `reviews` table are two independent stores, so
   a 'clear' finding recorded first is never in the way of a LATER
   `corrections_required` finding for the exact same still-pending wake
   — the Reviewer looking again and finding something needs no
   special-case code at all, only the ordinary `reviews`-row eligibility
   check (does a row already exist for this `review_id`? is the wake
   still `'pending'`?) that `corrections_required` already runs.

## 2. What this slice covers, and what it explicitly defers

**Covered** (acceptance criteria from the issue):

* "A queued candidate can receive advance review evidence without
  holding the publication slot" — yes, `advance-review` on a `'pending'`
  wake.
* "A `corrections_required` finding can be returned from advance review
  WITHOUT the candidate ever taking the slot" — yes, the wake CASes
  `'pending'` → `'rejected'` directly; `admit_wake` is never called.
* "Evidence is refused as stale when the candidate SHA changed" — for
  free, structurally: the advance-evidence event id embeds `candidate_
  sha` via the manifest-bound wake `event_id`, so a corrected
  resubmission gets a fresh `event_id` and can never collide with or read
  back the old event as though it were its own.
* "Evidence is refused as stale when … main changed under the files it
  touches" — enforced at the moment evidence is recorded (a stale
  'clear' finding is refused outright, zero writes) and re-checked at
  read time (`advance-review-status` treats a now-stale event as
  absent), both against the real staleness probe (`test_advance_review_
  refuses_evidence_that_is_already_stale_on_arrival`, proven with a fake
  git double; `test_advance_evidence_staleness_reads_the_local_
  integration_branch`, proven against a real local git repository).
* "A `corrections_required` finding can be returned from advance review
  WITHOUT the candidate ever taking the slot" AND "'clear' is never in
  the way of a later `corrections_required` finding" — yes,
  `test_advance_review_corrections_required_supersedes_a_prior_clear_
  finding` drives exactly that sequence.
* "One-open-PR and exact-head approval are unchanged" — yes: this slice
  adds no caller of `PullRequestPublisher`, no caller of GitHub/CircleCI,
  and never touches `admit_wake`/`outstanding_wake`. The full existing
  suite (below) is the proof.

**Deferred, explicitly** (the issue's own escape hatch: "implement the
smallest coherent first slice and state the remainder"):

* **The Reviewer's remaining work is limited to what the exact head
  requires** (acceptance criterion 3, the second half — visibility of
  advance evidence to the Reviewer, and using it to shorten what
  `submit_review` re-does). This slice makes advance evidence durable and
  readable (`advance-review-status`), but does not change `submit_
  review`'s own prompt/checklist to consume it — that is a
  Reviewer-prompt/production-wiring change (what the LLM is told to read
  before re-verifying), outside this Python-level plumbing slice, and
  belongs with whoever owns `prompts/codex-merger.md` /
  `prompts/claude-merger.md` (the same files `docs/review-contract.md`
  itself says carry the reviewer-facing half of a contract like this
  one). No "consumed" bookkeeping is written anywhere for this reason:
  there is nothing yet that actually shortens real work for it to mark as
  spent, and adding a state field for it now would be exactly the
  "layered guard for a case the real proof already covers" the Merger is
  told to flag (`docs/review-contract.md` §5).
* **A `submit-review` prevalidation refusal when relied-on evidence is
  stale.** Deliberately not built: advance evidence is advisory context
  for the Reviewer's own judgment, never a second authority over the
  real exact-head proof, which already runs in full regardless. The
  staleness read is for the Reviewer (or an operator) to call before
  trusting old notes, not wired as a blocking gate on the real approval.
* **Fetching the remote before the staleness probe.** It reads the local
  clone's current knowledge only (documented on
  `advance_evidence_staleness_reason`) — consistent with "never crosses
  an external boundary," but means a clone that has not fetched recently
  can under-report staleness. Named, not silently assumed away.
* **Folding advance-evidence visibility into `review-context` or
  `status`.** A dedicated read command exists
  (`advance-review-status --project P --event E --candidate-sha S`,
  wrapping `advance_evidence_staleness_reason` unchanged — never writes,
  never gates `submit-review`), but it is not yet folded into the
  Reviewer's own orientation reads. That composition is the natural next
  slice once a real Reviewer prompt consumes this.

## 3. Per-operation statement (`docs/review-contract.md` §1/§2)

### Operation: record advance review evidence ('clear' finding)

* **Entry point.** `advance-review` (CLI) →
  `MergerTurnService.advance_review` → `_record_advance_clear`
  (`merger_turns.py`) → `ReviewService.record_advance_clear_evidence_in`
  (`reviews.py`).
* **State change.** One transaction, one row on the EXISTING `events`
  table: `event_type='review.advance_evidence'`, `aggregate_type=
  'review'`, `aggregate_id=f"review:{project_key}:{event_id}"`,
  `correlation_id=event_id`, a deterministic `event_id` (
  `ReviewService.advance_evidence_event_id`) keyed on `(project_key,
  wake event_id, candidate_sha)`, payload `{issue_id, candidate_sha,
  base_sha, changed_files, reviewer_thread_id, reviewer_generation,
  verdict_json}`. `wake_deliveries` is read but never written for a
  FRESH write — the candidate stays exactly `'pending'`, in its exact
  place in line. No new table, no migration.
* **Identity and revision checks.** A FRESH write additionally requires
  the exact `wake_deliveries` row to currently be `state = 'pending'`
  with the caller-supplied `issue_id`/`candidate_sha`, re-proven a
  second time inside the write transaction (never the pre-check alone,
  which closes the TOCTOU window). The row's own manifest (read by
  `manifest_path` + `manifest_digest`, never trusted from the caller) is
  the authority for `branch`/`base_sha`/`changed_files`; the caller's
  `verdict_json` is bound to that manifest via `VerdictBinding`, exactly
  like `submit_review`. BEFORE any write, `advance_evidence_staleness_
  reason` must return `None` against the manifest's own `base_sha`/
  `changed_files` — a stale base is refused outright.
* **Retry and recovery.** An identical resubmission (byte-identical
  payload for the same deterministic event id) is a stable, zero-write
  replay — decided entirely inside the SAME transaction as the write
  attempt (`record_advance_clear_evidence_in`'s own `SELECT` before
  `INSERT`, and `events.event_id UNIQUE` as the structural backstop). A
  crash between the two never leaves a duplicate: SQLite's `BEGIN
  IMMEDIATE` makes the read-then-insert atomic.
* **Refusal behavior.** Typed `SubmissionRejected`, zero writes, for: an
  unregistered project, a held review, a non-ready or mismatched
  reviewer channel, incomplete provenance, self-review (all from
  `check_submission_gates`, unchanged); evidence that would already be
  stale on arrival; a FRESH write whose wake is not exactly `'pending'`
  (including the current slot owner — that uses `submit-review`); an
  identity mismatch against the wake's own row or its manifest; a
  malformed verdict document. `AdvanceEvidenceConflict` (a DIFFERENT
  payload already recorded for this exact deterministic event id) is
  likewise zero-write and mapped to `SubmissionRejected` at the
  CLI/service boundary.

### Operation: return corrections from advance review (`corrections_required`)

* **Entry point.** `advance-review` (CLI) →
  `MergerTurnService.advance_review` → `_record_advance_corrections`
  (`merger_turns.py`) → `ReviewService.record_verdict_in` (`reviews.py`,
  called directly, unmodified) and `CodexMerger.reject_pending_wake_in`.
* **State change.** ONE transaction: the `wake_deliveries` row CASed
  `'pending'` → `'rejected'` (`reject_pending_wake_in`, bound to the
  exact `candidate_sha`) — skipped entirely on a replay (below); the
  ORDINARY `reviews` row (`state='corrections_required'`, `pr_number=0`,
  matching the existing "no pull request" convention) plus
  `review.recorded`/`review.corrections` events, the sol→fable lease CAS,
  and the canonical `lead_corrections` row (`record_verdict_in`,
  unmodified — no second write anywhere else). Post-commit (after this
  transaction commits): the outbox notification and the queue's
  return-to-lead (`ReviewService.finish_advance_correction` →
  `return_corrections_to_lead`, byte-for-byte the same post-commit
  effects `record_verdict`'s own corrections branch runs).
* **Identity and revision checks.** Inside ONE transaction: whether a
  `reviews` row already exists for `review_id = f"review:{project_key}:
  {event_id}"` decides fresh-vs-replay. Merger correction ca0959ed: that
  existing row is NEVER handed blind to `record_verdict_in` — its own
  `state`/`reviewed_sha`/`pr_number`/`branch` are checked FIRST, and only
  an EXACT `corrections_required` replay of THIS candidate (`reviewed_
  sha = candidate_sha`, `pr_number = 0`, `branch` matching the manifest)
  is allowed through; anything else (an approved/merged slot review, a
  different candidate) refuses outright, zero writes, before
  `record_verdict_in` is ever called. A FRESH write (no existing row)
  additionally requires the exact `wake_deliveries` row to be `state =
  'pending'` with the caller's `issue_id`/`candidate_sha`, re-proven
  inside the SAME transaction as the CAS — this pending-wake check runs
  ONLY on the fresh path, unchanged. `record_verdict_in`'s own identity
  proof (the verdict's `repository`/`branch`/`reviewed_sha` bound to the
  manifest, implementer provenance re-proven inside the transaction)
  still runs unmodified underneath both branches — nothing about that
  proof is weakened or bypassed for a queued candidate. A prior 'clear'
  event for the same `event_id` is never consulted or required to agree
  with anything here — see §1e point 5.
* **Retry and recovery.** A replay of an identical corrections
  resubmission is decided by the existing-row check above (state
  `corrections_required`, matching candidate) falling through to
  `record_verdict_in`'s OWN existing-row identity check (unmodified) —
  because the `existing-review` read and the wake-state re-check both
  run inside the SAME `BEGIN IMMEDIATE` transaction, a replay never
  attempts the wake CAS a second time (it would fail: the wake is
  already `'rejected'`). A crash AFTER this transaction commits but
  BEFORE the post-commit notify/return is recovered for free by the
  EXISTING sweep: because the `reviews` row this writes is
  indistinguishable in shape from an ordinary `corrections_required`
  review, `ReviewService.reconcile_pending_returns` (unmodified)
  discovers and replays it at the next recovery boundary
  (`resume_settlements`), with no INFRA-444-specific recovery code at
  all.
* **Refusal behavior.** Everything the 'clear' case refuses (except the
  staleness check, which does not apply here — see §1e point 4's scope),
  plus: an existing review for this event that is not an exact
  corrections-replay of this candidate (above); the wake CAS
  (`reject_pending_wake_in`) losing its own race on a FRESH write — a
  competing claim, resubmission, or withdrawal between the read and the
  write — rolls the WHOLE transaction back; every `ValueError` and
  `ReworkSettlementBlocked` `record_verdict_in` itself can raise (a
  refused sol→fable lease handback, a stuck `reconciliation_required`
  review on the issue, …) is now caught and mapped to `SubmissionRejected`
  with the reason (merger correction ca0959ed) — before this fix these
  propagated as raw, unhandled tracebacks past the CLI's own
  `except SubmissionRejected`.

## 4. Follow-on lifecycle transition, proven

`docs/review-contract.md`'s table asks: "does the next transition still
find the state it expects, and can every reachable state recover?" Three
follow-ons were checked:

* A queued candidate that received 'clear' advance evidence, then is
  released to the slot in the ORDINARY way (the earlier candidate's
  verdict settles): `submit_review` reads the SAME manifest it always
  did and proves the SAME exact-head checks it always did — the prior
  'clear' event is never read, never required, and never blocks
  anything; it simply stays in the events log as historical provenance.
* A queued candidate whose 'clear' finding is superseded by a LATER
  `corrections_required` finding while still `'pending'`:
  `test_advance_review_corrections_required_supersedes_a_prior_clear_
  finding` proves the correction delivers normally (the `reviews` row,
  the wake CAS, the outbox) and the earlier event is left untouched,
  still readable.
* A queued candidate whose advance-review correction was already
  delivered (wake `'rejected'`, a real `reviews` row): if the Builder
  resubmits, the NEW candidate carries a fresh `event_id` per INFRA-358 —
  a brand-new row in `wake_deliveries` and a brand-new `review_id`;
  nothing reads the retired wake or the retired review as though it were
  still live.

## 5. Tests

`tests/test_merger_turns.py`, INFRA-444 section: normal success (both
findings — `test_advance_review_records_clear_evidence_without_touching_
the_slot`, `test_advance_review_returns_corrections_without_the_
candidate_ever_taking_the_slot`), duplicate/replay
(`test_advance_review_replay_is_idempotent`), stale/refused input
(`test_advance_review_refuses_a_wake_that_already_holds_the_slot` — the
slot owner is not a valid target — and `test_advance_review_refuses_
evidence_that_is_already_stale_on_arrival`, staleness enforced at record
time against a fake git double), competing mutation
(`test_advance_review_refuses_conflicting_clear_evidence_for_the_same_
identity`, exercised directly against the identity/conflict check since
the real entry point can never produce two different payloads for one
identity), follow-on lifecycle transition/supersession
(`test_advance_review_corrections_required_supersedes_a_prior_clear_
finding`), the staleness probe against a REAL upstream repository AND a
real clone of it whose own local branch deliberately never advances
(`test_advance_evidence_staleness_proves_against_the_fetched_remote`,
merger correction ca0959ed P1 — proves the probe fetches and compares
`origin/main`, never the stale local ref, both for a real upstream
collision the local ref never saw and for a base ahead of the stale
local ref but present on origin), and two more refusal cases from
correction ca0959ed P2
(`test_advance_review_refuses_when_the_event_already_has_an_approved_
review`, `test_advance_review_maps_a_refused_lease_handback_to_a_typed_
refusal` — both a typed `SubmissionRejected`, zero row changes, where the
un-corrected code raised a raw, unhandled exception).

Every existing test in `tests/test_merger_turns.py`,
`tests/test_reviews.py`, `tests/test_codex_merger.py`, and
`tests/test_candidate_queue_slot.py` (the dedicated whole-slot suite
`docs/review-contract.md` §6 names for any publication-slot-semantics
change) is run unmodified as the proof that one-open-PR and exact-head
approval are unchanged — see the top-level report for exact counts.
`tests/test_merge_flow.py` proves the production wiring
(`build_merge_flow` now passes a real `GitVerifier` into
`MergerTurnService`) still composes. `tests/test_db.py` needed NO changes
at all in this revision: no new migration, no new table, so the accepted
migration lineage stays at 131, byte-identical to before this slice.

Two pre-existing failures in that combined run are unrelated to this
slice and were confirmed, by reverting every INFRA-444 source/test edit
back to this branch's fork point and re-running each in isolation, to
fail identically with none of this change applied:
`test_issue_scoped_retry_loads_a_not_loaded_thread_before_proving_idle`
(`tests/test_merger_turns.py`, a `retry_stalled_wakes_for_issue`/
`thread/read` sequencing case this slice never touches) and
`test_ponytail_guard_binds_nowhere_but_the_managed_sol_boundary`
(`tests/test_codex_merger.py`; `src/hermes_orchestrator/claude.py`
imports `codex_ponytail_guard` since commit `5ebad531` INFRA-473, a file
and module this slice never touches).
