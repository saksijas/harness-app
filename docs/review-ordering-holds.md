# Hold an approved review for an integration prerequisite

Use `review-hold` when an exact, explicitly approved but **unsubmitted**
review in the `delivered` state must wait for the next queued candidate in the same project. Already admitted reviews are refused. It
journals the original approval document, manifest digest, reviewer binding,
prerequisite, and current work custody, then changes only the wake state to
`review_held`. It does not create a submitted verdict, review, merge, or
activation, and does not transfer or close any work claim or worktree lease.

```
hermes-orchestrator review-hold --project PROJECT --event EVENT \
  --candidate-sha SHA --thread THREAD --generation GENERATION \
  --before-event PREREQUISITE_EVENT --verdict APPROVED_JSON --reason REASON --json
```

The held wake survives recovery and duplicate delivery without replay. The
existing queue delivery/recovery path can now admit the prerequisite. This
operation does not skip an older queued candidate or bypass reviewer admission.

After the exact prerequisite wake is completed, its exact review is merged,
and its matching merge settlement is settled, resume the original review:

```
hermes-orchestrator review-resume --project PROJECT --event EVENT \
  --candidate-sha SHA --thread THREAD --generation GENERATION --json
```

Resume refuses while another wake occupies the reviewer or the held manifest,
reviewer binding, or work custody has changed. Both commands are idempotent
for the same recorded operation. The journal retains `review.hold.created`
and `review.hold.resumed` under the `review_hold` aggregate.

Resume restores the delivered wake; it does not merge it.
The reviewer must use ordinary `submit-review` with the preserved original
approval. All normal current-head, integration-base, review, CI, custody,
merge, and activation checks still apply. A changed reviewer binding or
rejected/replaced prerequisite requires reassessment; these commands do not
silently retarget the approval or infer a new one.

## Reassess a hold whose prerequisite was replaced

When the exact prerequisite candidate is durably replaced instead of
integrated — it was corrected, QA-rejected, or superseded by a newer
candidate for the same issue — resume can never be satisfied: it demands
that exact event's own settlement. `review-reassess` is the one supported
operation that moves the ordering forward.

```
hermes-orchestrator review-hold-revision --project PROJECT --event EVENT --json

hermes-orchestrator review-reassess --project PROJECT --event EVENT \
  --candidate-sha SHA --thread THREAD --generation GENERATION \
  --successor-event SUCCESSOR_EVENT --expected-revision REVISION \
  --reason REASON --json
```

`--expected-revision` is the number of `review_hold` journal entries
recorded for this hold. `review-hold-revision` reads it, and every
successful `review-hold`, `review-reassess` and `review-resume` reports
back the revision **its own transaction committed**, inside that same
result — never a second read taken after the commit, which a concurrent
writer could otherwise make describe a different state than the returned
identity. A reassessment that no longer holds the current revision refuses
with zero writes, so a concurrent reassessment and resume cannot overwrite
each other: exactly one wins.

### What authorizes a reassessment

Reassessment is authorized **only** by durable evidence that the exact
recorded prerequisite was replaced, and that the named wake is its actual
forward successor. Succession is never inferred from issue equality,
candidate inequality, a timestamp, or the order rows sit in a table.

Two replacement shapes exist, and no others:

1. **A reviewed prerequisite.** Its `reviews` row — found by (project,
   event) — must *also* carry the hold's own `before_candidate` as its
   `reviewed_sha` and the hold's `before_issue` as its `issue_id`, and its
   state must be `superseded`, `corrections_required` or `qa_rejected`.
   That row is anchored to the append-only journal by its own
   exactly-once `review.recorded` entry, bound on **every** available
   identity before its sequence is trusted: aggregate type `review`,
   aggregate id equal to that exact `review_id`, correlation id equal to
   that exact wake event, and a payload whose `issue_id` and
   `reviewed_sha` equal the review's own. A receipt on a foreign
   aggregate, or naming a different sha or issue, is not this review's
   evidence. That entry's `events.sequence` — a monotonic database
   counter, not a clock — is the **replacement sequence**.
2. **A never-reviewed prerequisite.** Only the repository's one strict
   terminal withdrawal proof: the wake is `rejected` in exactly the shape
   `candidate-withdraw` leaves (no attempts, no thread, no generation, no
   claim) *and* `candidate_withdrawal.prove_withdrawal_receipts` — the
   very predicate `CandidateWithdrawal`'s own replay path calls — proves
   the complete correlated receipt **pair**: exactly one
   `wake_delivery.withdrawn` and exactly one
   `worktree.writer_transferred`, each written by that module with the
   exact key set and genuine integer generations, correlated to the same
   event on the lease the withdrawal names, agreeing on every shared
   identity field, with the sol → fable return recorded at exactly one
   generation past the withdrawal. The absence of a review row proves
   nothing on its own: a live `pending`, `claimed`, `delivered` or
   `admitted` prerequisite refuses.

### The active succession chain

Succession is **recorded, never inferred**, and the predecessor is never
chosen by scanning for "the newest replaced same-issue wake" nor from
"the issue's oldest row". A chain exists only because a hold is waiting
behind a candidate, so its **anchor** is the exact prerequisite the real
hold lifecycle accepted and still records:

- for every `review_hold` journal in **this project** whose newest entry
  is `review.hold.created` or `review.hold.reassessed` (a released hold's
  newest entry is `review.hold.resumed`), the anchor is that entry's
  **current** `before_event` — so a reassessed hold anchors on its
  current prerequisite, not its original one;
- every further member is exactly the successor named by a **consumed**,
  project-bound `wake.succession_recorded` edge from the previous member;
- the walk stops at the first member with no outgoing edge: the active
  **tail**.

Older completed, integrated, blocked, withdrawn or **legacy** wakes for
the same issue are never anchors and are never walked, so they can no
longer strand a hold. If no live hold in this project names the issue,
there is no chain to advance and registration journals nothing
(`no_chain_anchor`).

Because the anchor is the held prerequisite itself, **a hold whose
prerequisite is live (pending or delivered) is always advanceable**:
correcting or withdrawing that exact prerequisite opens its authority and
the next registration for the issue consumes it. `review-hold` refuses,
typed and with zero writes, to create a hold behind a prerequisite that
is *already* durably replaced (`prerequisite_not_holdable`) and names the
recovery — hold behind that replacement's successor candidate instead —
so an unadvanceable hold cannot be created at all.

### Edge identity: one authoritative decoder

Wake event ids carry no project identity, and a payload is only a claim,
so **every** reader — the chain walk, the replay lookup and
reassessment's own binding — goes through one decoder,
`decode_succession_edge(connection, project_key, row)`.

**Discovery and decoding are one fail-closed boundary.** Candidate
selection never filters on a field the decoder is responsible for
validating — not `event_type`, not `actor`, not `aggregate_type`, and not
the aggregate's shape — so a receipt whose own identifying field was
corrupted still reaches the decoder instead of vanishing from the query.
For this issue's wakes `W` (event ids in this project), their expected
succession aggregates `A = succession_aggregate(project, w)` and, for
each durably replaced wake, its expected epoch authority id
`U = succession_authority_id(project, w, kind, sequence)`, the scan is:

```sql
SELECT event_id, event_type, actor, aggregate_type, aggregate_id, correlation_id, payload_json
FROM events
WHERE event_id IN U OR aggregate_id IN A OR correlation_id IN W
   OR payload_json LIKE '%"<issue_id>"%' ESCAPE '\'
   OR payload_json LIKE '%"<w>"%' ESCAPE '\'   -- one per w in W
ORDER BY sequence
```

Plain `LIKE` substring matching on the raw stored text — never
`json_extract` — so unreadable JSON can raise nothing out of SQL. The
`LIKE` set is bounded by this issue's wakes (typically a handful).
Over-matching is deliberate and harmless: everything selected goes to the
decoder.

**The decoder first asks whether a row purports to be a succession edge
at all**, because that wide scan also returns review receipts, hold
journal entries and the other wake-delivery events that legitimately
share the `wake:<project>:<event>` aggregate. A row purports only through
a succession-*specific* identity that survives single-field corruption:
it declares `event_type = 'wake.succession_recorded'`, **or** its
`event_id` is one of this project's expected epoch authority ids `U`,
**or** its readable payload carries succession-edge keys
(`predecessor_event`, `successor_event`, `authority_id`). Anything else
is skipped, never refused. So corrupting `event_type` alone still leaves
the payload keys and the authority id; corrupting the payload alone still
leaves the event type and the authority id.

**Project classification is part of the fail-closed boundary.** The
payload is parsed under `try`/`except` first. A row **claims this
project** when its `wake:<project>:` aggregate prefix names it **or** its
parsed `payload.project_key` names it.

| row | result |
| --- | --- |
| claims this project (either half) | validated in full; anything unprovable ⇒ `SuccessionEdgeMalformed` |
| **split identity** — only one half names this project | `SuccessionEdgeMalformed` (both directions: payload here + aggregate elsewhere, and aggregate here + payload elsewhere) |
| does not claim this project, aggregate names one other project, payload names that same project **or is unreadable**, and it impersonates neither one of this project's expected succession aggregates `A` nor one of its expected authority ids `U` | **invisible** — zero effect here |
| does not claim this project, aggregate and payload do not name one consistent project | `SuccessionEdgeMalformed` |

An unreadable payload on a *foreign* aggregate is deliberately invisible
rather than malformed: it cannot claim this project, and the project that
owns that aggregate is the one that must answer for it. An unreadable
payload on a **same-project** aggregate is malformed.

A claiming row must then prove all of:

| # | check |
| --- | --- |
| 1 | `event_type == 'wake.succession_recorded'`, `actor == 'review_holds'`, `aggregate_type == 'wake_delivery'` |
| 2 | the payload is readable, an object, with the **exact** key set, string endpoints, integer `replacement_sequence` |
| 3 | both halves of the project identity name this project |
| 4 | `aggregate_id == succession_aggregate(project, payload.successor_event)` |
| 5 | `correlation_id == payload.successor_event` |
| 6 | the recorded epoch (`replacement`, `replacement_sequence`) is the predecessor's own, and `event_id == payload.authority_id ==` the authority id **recomputed** from `(project, predecessor_event, replacement kind, replacement sequence)` — kind and sequence taken from the predecessor's durable replacement proof read **fresh from the database**, never from the payload |
| 7 | both endpoints resolve to real `wake_deliveries` rows in **this** project whose `issue_id` and `candidate_sha` equal the edge's recorded issue and candidates |

Inside `register_wake` a `SuccessionEdgeMalformed` propagates as
`SuccessionChainMalformed`, rolling the whole registration back (no wake
row, event, claim or delivery state, typed `state`); inside
`review-reassess` it becomes the stable typed zero-write refusal
`succession_edge_malformed`, leaving the hold journal and revision
unchanged. Recovery in both cases: repair or remove the unprovable
receipt, then replay the identical registration or reassessment, which
converges on one exact edge and one advancement.

### The durable successor edge

Inside `CodexMerger.register_wake`'s own `INSERT INTO wake_deliveries`
transaction — the single transaction in which a candidate wake comes into
existence — `record_succession_in` resolves the anchored tail and tries
to **consume its successor authority** for that tail's exact replacement
**epoch**.

The authority is one durable slot per project, predecessor and epoch:

```
uuid5(ns, "wake-succession-authority:<project>:<predecessor_event>:<replacement kind>:<replacement sequence>")
```

The edge event is journaled **under that id**, and `events.event_id` is
UNIQUE — so the id itself is the compare-and-set. The epoch is the exact
durable replacement fact already proven above: the replaced review's own
`review.recorded` sequence, or the withdrawal receipt pair's sequence.
The payload carries `{project_key, issue_id, predecessor_event,
predecessor_candidate, successor_event, successor_candidate,
authority_id, replacement, replacement_review_id,
replacement_review_state, replacement_sequence, withdrawal_lease_id,
withdrawal_writer_generation}`.

`register_wake` reports what it did on `WakeRegistration.succession`:

| outcome | meaning |
| --- | --- |
| `no_chain_anchor` | no live hold in this project names this issue. Nothing journaled; the wake registers normally. |
| `no_replaced_predecessor` | every anchored tail is still live and no edge was followed. Nothing journaled. |
| `succession_recorded` | this candidate consumed the anchored tail's authority; the one edge is journaled. |
| `succession_replayed` | this exact successor already holds an edge. No second event. |
| `succession_authority_consumed` | the chain already advanced and its tail is a live candidate — B3 while B2 holds the slot, or the loser of a registration race. **Nothing** is journaled, not even a partial event. |
| `succession_anchor_ambiguous` | two anchors each offer a replaced, unconsumed tail. Nothing journaled. |
| `succession_chain_malformed` | the recorded edges are not a simple path. **The whole registration is refused**: the transaction rolls back, so there is no wake row, event, claim or delivery state, and `WakeRegistration.state` is `succession_chain_malformed` rather than a registered state. Recovery: repair the duplicate or cyclic edges for that issue and replay the identical registration, which then converges with no duplicate wake or edge. |

So after B1 is corrected, B2 consumes B1's epoch; B3, registered while B2
is still live, gets **no** edge and `review-reassess` refuses `B1 → B3`
with zero writes. Correcting or withdrawing that unrelated B3 later
changes nothing: B3 is not a chain member, so once B2 is itself replaced
the next registration (B4) consumes **B2's** authority and the chain
advances B1 → B2 → B4. No new table and no migration — the authority
lives in the existing append-only events journal.

`review-reassess` then accepts the named wake only when:

- exactly one such edge exists for it, and its `project_key`,
  `issue_id`, `predecessor_event`, `predecessor_candidate`,
  `successor_event` and `successor_candidate` equal this project, this
  hold's **exact** recorded prerequisite and the named wake
  (`successor_not_linked` otherwise);
- the edge's recorded replacement identity equals the one the
  prerequisite proves **now**, and its `authority_id` is exactly the
  authority that prerequisite's current epoch owns — so the edge that
  authorizes the move provably *consumed* that slot
  (`successor_edge_mismatch` otherwise);
- the recorded prerequisite still proves replacement by the same two
  shapes above; and
- the named wake has never been traversed by **this hold's own journal**
  — not the original `before_event`, not any later one, and not any
  recorded `superseded_prerequisite.event` — which refuses every repeat
  and every cycle, including corrected B1 → B2 → B1.

A chain works because each link was recorded once, by the lifecycle, at
the moment it became true: B4's own registration finds B2 replaced at the
anchored tail and consumes B2's epoch.

### Exact identity, custody and publication

Both ends are re-proven against their sealed immutable manifests inside
the deciding transaction, to the **same standard ordinary admission
uses**: the manifest is read with the wake's complete registered durable
file identity — device, inode, size, mtime and mode, not only the content
digest — so a byte-identical replacement at a new inode is rejected here
exactly as it is at admission; and every admission-relevant field must
agree, including the wake's own `status` alongside event, candidate,
base, branch and issue. The proven digests, inodes, statuses, bases and
branches of both ends, and the whole succession edge, are carried in the
reassessment event rather than copied from unverified wake fields.

When the held issue has a live worktree lease, the leased checkout is
measured once with the existing bounded read-only git probe immediately
before the transaction: clean tree, the lease's recorded branch, and a
local head *and* live remote head both equal to the held candidate. The
lease must be exact Sol writer custody (role `sol`, a writer ref, the
held candidate as `submitted_candidate_sha`, unclaimed), and that measured
identity — including its generation — is re-proven inside the
transaction, together with the project's aggregate pull-request
designation revision, head revision, head sha and publication intent. Any
drift, or an `intent_state` that is not `none`, refuses and names
`aggregate-pr reconcile` as the recovery. Reassessment never mutates the
checkout, the lease, the aggregate or the pull request.

### Refusals

Every refusal is typed, writes nothing, and — under `--json` — is
serialized as `{"refused": CODE, "detail": TEXT}` with a nonzero exit.
This covers **every** reachable refusal of `review-hold`,
`review-reassess`, `review-resume` and `review-hold-revision`, input and
configuration failures included. The stable codes are `unknown_project`,
`verdict_unreadable`, `invalid_input`, `reason_required`,
`self_prerequisite`, `hold_binding_required`, `verdict_not_approved`,
`hold_conflict`, `wake_not_delivered`, `already_submitted`,
`reviewer_occupied`, `prerequisite_not_queued`, `prerequisite_not_next`,
`prerequisite_identity_mismatch`, `reviewer_binding_changed`,
`wake_identity_mismatch`, `held_manifest_mismatch`, `no_recorded_hold`,
`held_identity_changed`, `hold_released`, `wake_not_held`,
`held_custody_changed`, `stale_revision`, `successor_unknown`,
`successor_wrong_issue`, `successor_is_current_prerequisite`,
`successor_same_candidate`, `successor_already_traversed`,
`successor_not_linked`, `successor_edge_mismatch`,
`succession_edge_malformed`, `prerequisite_not_holdable`,
`predecessor_wake_missing`, `predecessor_identity_mismatch`,
`predecessor_review_identity_mismatch`, `predecessor_not_replaced`,
`predecessor_settled`, `predecessor_replacement_unjournaled`,
`predecessor_withdrawal_receipt_mismatch`,
`predecessor_manifest_mismatch`, `successor_manifest_mismatch`,
`custody_conflicting_lease`, `custody_lease_drift`,
`custody_lease_claimed`, `custody_probe_failed`, `custody_tree_dirty`,
`custody_wrong_branch`, `custody_local_head_drift`,
`custody_remote_head_drift`, `original_state_not_delivered`,
`prerequisite_not_settled`, `aggregate_revision_drift` and
`aggregate_publication_pending`.

Reassessment records a *pending* successor and nothing more. It journals
`review.hold.reassessed` under the same `review_hold` aggregate, carrying
the original approval document, manifest digest, work custody and original
state forward unchanged, the replaced prerequisite's identities under
`superseded_prerequisite`, the new prerequisite, the Merger's `reason`, the
deciding `reassessed_by` thread and generation, and the new `revision`. It
never changes the wake state, implies approval of the successor,
manufactures a settlement, or moves a claim or lease. A repeated call
naming the same successor returns the recorded outcome and writes no second
event.

Release still runs through `review-resume`, which reads the newest recorded
prerequisite and applies the same unchanged predicate: the successor's wake
completed, its exact review merged, and its matching merge settlement
settled. A pending, failed, superseded or merely finalizing successor
cannot release the hold. Once it does settle, the held review re-enters
ordinary admission and the current-base check exactly as before.

Reassessment changes ordering, never content. If integration needs
*rewritten* content — a conflict-resolved candidate that no longer replays
the reviewed commit — that is not a hold transition and there is no second
repair operation. The supported custody is the already-delivered INFRA-288
renewal path: publish the rewritten head through `aggregate-pr prepare`
with `--renewed-review` naming an approved, stack-pending renewed review of
that rewritten candidate (and `aggregate-pr redesignate` when the founding
candidate itself is the one being corrected), which requires that renewed
review to have been independently admitted and approved first. Never
resolve conflicts in an untracked checkout, retroactively approve, or
mutate the held SHA.
