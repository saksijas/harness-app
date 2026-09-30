# INFRA-381: candidate PR publication through the normal submission flow

## The gap this closes

`candidate submit`/`candidate-ready` already emit an immutable manifest,
write a durable wake, and deliver it to the Merger. Nothing in that path
ever created or verified the candidate's own GitHub pull request: the
Merger's approval gate refuses without a pull request at the exact
reviewed head (`merger_turns.py`'s `_approval_ineligibility_reason`), but
publication was delegated to the Merger by prompt text only
(`prompts/codex-merger.md`), with no durable intent, identity binding,
retry, or truthful pending state. A source-cleared candidate could strand
the Merger at submit-review with a missing pull request, requiring a
human or the Merger to create it by hand out of band.

INFRA-381 closes this by making pull-request publication part of the
normal `deliver` path: durable, retried, and reported truthfully, with no
second PR authority and no change to the existing review/CI guards.

## Where it runs

`CodexQueueDelivery.deliver` calls the publisher immediately after
`register_wake` succeeds and before anything is rendered or dispatched to
the Merger's thread (`codex_queue.py`, `CodexQueueDelivery._ensure_publication`).
Because the wake is durable first, every redelivery of the same candidate
-- `release_next_candidate`, fresh-attempt adoption, or ordinary catch-up
-- retries publication exactly the same way, with no new tick and no
separate scheduler.

The hook runs ONLY when `registration.state` is `"pending"` (register_wake's
own name for a fresh or reclaimed claim proceeding toward delivery) --
never for `"queued"` (a candidate durably queued behind another
candidate's unsettled verdict is published once it is actually released,
not while it waits; see "Known limitation" below), and never for
`in_flight`, `pending_elsewhere`, `deferred`, `rejected`, `completed`,
`graph_blocked`, `system_held`, `project_paused`, or
`project_decommissioned` -- none of those are this candidate's own live
turn at delivery, so a GitHub call there would be a side effect on a wake
that is refusing, or already settled, for its own unrelated reason.

**Correction e60dcbc8 packet 1** removed a prior `"delivered"`/`"admitted"`
branch: publication is decided EXACTLY ONCE, on the `"pending"` claim that
is the only path to `record_wake_delivery_success` (any redelivery of an
already-`"delivered"`/`"admitted"` wake returns `duplicate_delivered`/
`duplicate_admitted` before ever reaching render/dispatch, so a wake can
only reach those states after this hook already returned "proceed" for it
once). That branch also never carried a delivery claim token to release
(`WakeRegistration.claim_token` is `None` for a redelivery -- no claim was
acquired), so its only observable effect was a cosmetic
`publication_pending`/`publication_refused` reason string in place of the
ordinary `duplicate_delivered`/`duplicate_admitted` one, with zero durable
effect and zero automatic retry either way. A pull request closed AFTER
its wake reached `delivered`/`admitted` is out of this packet's scope,
alongside the per-candidate queue-admission gap below.

The publisher (`pull_request_publication.PullRequestPublisher`) is built
once in `merge_flow.build_merge_flow` over:

* the same credentialed `GitHubClient` the flow already merges through
  (no second PR authority -- "Sol owns PRs" stays true);
* `github.PullPublicationJournal`, a durable per-candidate journal over
  the `candidate_pull_requests` table (migration `0120`), modeled on
  `MergeEffectJournal`'s claim/mark_attempted/complete/release discipline;
* a custody resolver over `merge.custody_target_for_pull` (adapted by
  `pull_request_publication.observe_custody_target` into the exact
  observed attempt: kind, table, pull request, lifecycle revision,
  repository, branch, head and the repair row's `custody_id`), so a
  candidate that must stack behind the sole open aggregate/repair-custody
  pull request (INFRA-372/375) is recognized without needing its own PR.
  `PullPublicationJournal.record_awaiting_integration_binding` establishes
  publication-token ownership first, then re-proves that exact attempt
  inside the same `BEGIN IMMEDIATE` transaction as its state write
  (correction af0d84c0 packet 3) -- an abandon-and-rebegin of repair
  custody at the same pull request and numeric revision can never rebind
  a stale observation to the new attempt, and a replay revalidates the
  persisted `custody_id` before ever adopting the binding.

## States

`PullRequestPublisher.ensure` returns one of:

| State | Meaning | Effect on delivery |
| --- | --- | --- |
| `published` | Created a new pull request, response identity verified against the request. | Proceeds to render/dispatch. |
| `reused` | An existing eligible pull request (open, or already merged) matches the exact head and base -- adopted by discovery, or an already-published row re-proven on replay. | Proceeds to render/dispatch. |
| `awaiting_integration_binding` | This candidate stacks behind the sole open aggregate/repair-custody pull request; it needs no PR of its own. | Proceeds to render/dispatch; the stacked-candidate binding (INFRA-288/372/375) is unchanged. |
| `pending` | A retryable condition -- GitHub unavailable, a transport failure or malformed 201 whose outcome is unknown (the row stays fenced `attempted`), an unrelated pull request occupying the base, a competing live claim (`publication_claimed`), a lost compare-and-set or competing exact-row transition (`publication_claim_lost`), a custody that moved before the binding write (`custody_binding_no_longer_live`), a different open pull request already on this exact branch (`pull_request_head_mismatch`), or a published row whose branch no longer carries the head (`pull_request_head_moved`) -- the last two list-derived and possibly transient. | Delivery returns `delivered=False`, reason `publication_pending:<reason>`; the wake returns to plain `pending`, so the next delivery retries automatically. |
| `refused` | A discovery-proven, PERMANENT identity mismatch -- an existing exact-head pull request has the wrong base (`pull_request_base_mismatch`), is closed unmerged (`pull_request_closed`), is a foreign fork (`pull_request_foreign_repository`), or GitHub's create response (or a re-verified adopted response) did not carry the exact requested identity (`pull_request_publication_mismatch`). | Delivery returns `delivered=False`, reason `publication_refused:<reason>`; the journal durably records `state='refused'` (never re-checked against GitHub again for this identity). See "Wake lifecycle on refusal" below for the wake's own terminal transition. |

**Correction af0d84c0 packet 2** normalized this vocabulary: `state` names
the DURABLE disposition the journal row is left in. `refused` is reported
if and only if the row is durably `refused` -- written by that call
(`refuse` from an attempted row, or the exact-row `refuse_published`
compare-and-set from a previously published row whose pull request a
replay's discovery proved closed unmerged, re-targeted or foreign; both
append the one `candidate.publication_refused` event atomically) or
adopted from a prior refusal. Every retryable case is `pending`, including
`pull_request_head_mismatch`: it comes from `list_open_pulls`, a live list
that can change underneath a stale read, so the journal releases it back
to a reclaimable `pending` row and the outcome says so directly -- the
queue consumes the outcome as-is, with no second journal read to
disambiguate an overloaded label.

The publisher never merges, approves, or weakens the exact-head binding
those other operations already enforce; it only creates or verifies the
one pull request a per-candidate submission needs.

## Wake lifecycle on refusal

The publication journal (`PullPublicationJournal`) and the wake's own
durable delivery row (`wake_deliveries`) are two separate ledgers on two
separate connections -- the journal's `refuse()`/`release()` write always
happens first, inside `PullRequestPublisher.ensure`, before
`_ensure_publication` ever sees the outcome and decides what to do with
the wake. **Correction e60dcbc8 packet 1** makes that second write
causally consistent, journal-first, with an idempotent follow-on, and
distinguishes two outcomes `ensure()` used to conflate:

* A `"refused"` outcome -- by the publisher's own invariant (correction
  af0d84c0 packet 2) always a row the journal DURABLY, PERMANENTLY
  refused: `journal.refuse()` from an attempted row, or
  `journal.refuse_published()` on a published replay whose pull request
  closed unmerged, was re-targeted or is now foreign -- is an EXACT-WAKE
  TERMINAL transition: `CodexMerger.record_wake_publication_refused` moves the
  claimed row to a new durable state, `wake_deliveries.state =
  'publication_refused'`, releases its claim, and journals exactly one
  `wake_admission.publication_refused` event carrying the journal's own
  reason -- all in one transaction, replay-safe by the same
  compare-and-set `record_wake_attempt_failed` uses (an exact live
  claim token). This is never plain `'pending'`: a permanently dead
  candidate must never sit at the front of the FIFO forever pretending
  to be retryable, and it must never pretend review completed either.
* A `"pending"` outcome (every retryable case, `pull_request_head_mismatch`
  and read failures included) takes the retryable path --
  `record_wake_attempt_failed`, back to plain `'pending'` for the
  ordinary maintenance path to retry. Only a durable journal refusal ever
  terminalizes a wake.

`'publication_refused'` never holds the reviewer
(`transport_state.wake_delivery_holds_reviewer`'s two state sets do not
include it) and is never selected by
`CodexMerger.next_releasable_candidate`'s `state = 'pending'` FIFO read --
it simply falls out of the queue. The only thing that ever moves it again
is `MergerTurnService.outstanding_wake`'s descendant-supersession scan
(INFRA-218 S2), extended by this same correction to also reconcile
`'pending'`/`'publication_refused'` rows (previously `'admitted'`/
`'delivered'` only): once a strictly newer wake for the SAME issue
carries a candidate SHA proven -- via `ReviewService.is_descendant_candidate`
-- to be a git descendant, the older refused (or still-`'pending'`,
never-delivered) row is retired to `'completed'`, identity-bound, with the
same `wake_delivery.reconciled_complete` event every other supersession
already journals. That newer sibling may itself still be merely
`'pending'` (not yet delivered) -- the whole point of the extension is
that a corrected resubmission need not wait its own turn at the reviewer
before superseding an already-dead predecessor. Replay/restart of the
refused identity makes zero GitHub calls (`register_wake`'s own
terminal-echo fallback for a durable state it does not otherwise
special-case returns the row's own `'publication_refused'` state with no
write) and never journals a second `wake_admission.publication_refused`
event for the same claim.

## Recovery

* **Lost create response.** The claim is fenced (`mark_attempted`) before
  the `POST`. A definitive non-201 refusal releases the row back to
  `pending` with a concrete reason; a genuine transport failure (the
  POST's outcome is unknown -- it may have reached GitHub) instead
  raises `github.GitHubTransportFailure` (a 201 whose payload cannot prove
  the created identity raises `GitHubMalformedPublicationResponse`) and
  the row is left `attempted` -- never released -- so the next delivery's
  discovery step (`discover_pull_request`, run before any create) finds
  the pull request GitHub actually created and adopts (or refuses) it, or
  authoritatively finds nothing and releases to `pending` itself. If that
  recovery READ itself fails, the row stays fenced `attempted` across any
  number of failed reads, lease expiries and restarts (correction
  af0d84c0 packet 4) -- only a successful discovery result may move it.
  Either way, never a second `POST`.
* **Restart between attempt and completion.** If the process is replaced
  entirely after `mark_attempted` but before `complete`/`release` ever
  runs, the row stays `attempted` with its own claim token retained. The
  next `claim()` call for that exact identity returns this row for
  reconciliation (never a second blind `POST`) ONLY once its lease has
  genuinely expired (`claim_expires_at <= now`; `mark_attempted` itself
  refreshes the lease to a fresh window, so a caller whose attempt is
  still genuinely in flight can never have its row reconciled out from
  under it): discovery runs first using the row's own retained token,
  and either adopts the pull request GitHub already has or releases the
  claim back to `pending`. A `claim()` for an `attempted` row whose
  lease has NOT yet expired refuses `pending`/`publication_claimed`,
  exactly like a live `pending` claim, with zero writes.
  `PullPublicationJournal.claim` never raises for this row the way the
  merge journal's `MergeAmbiguous` does, because a lost publication
  response -- unlike a lost merge response -- is always mechanically
  resolvable by asking GitHub.
* **Competing claims.** Two connections publishing the same candidate
  identity at once serialize on the journal's `BEGIN IMMEDIATE`
  transaction; the loser refuses `pending`/`publication_claimed` with
  zero writes of its own and is retried on the next delivery. If a
  reclaimer instead wins an expired lease while the original caller's
  own attempt is merely slow (not actually crashed) and it then loses
  the compare-and-set on its own next journal write
  (`mark_attempted`/`complete`/`record_awaiting_integration_binding`),
  `ensure` catches that stale-token `GitHubError` and returns
  `pending`/`publication_claim_lost` rather than raising -- the row
  itself is exactly whatever the winning caller left it as, and the
  next delivery re-reads it from scratch. The same catch covers a claim
  refused for a stale identity (F1: a base-ref conflict) or any other
  journal-level `GitHubError` `ensure` did not already handle by a more
  specific branch.
* **Re-submission after a transient failure.** Publication identity is
  `(project_key, repository, head_ref, head_sha, base_ref)` only. Title
  and body are first-insert content, recorded once and never compared
  again -- every re-submission (`candidate submit` retried, or a fresh
  `candidate-ready`) mints a new event id and therefore a different pull
  request body, which must never itself look like a conflicting
  identity. A re-run after a transient failure (GitHub briefly
  unavailable, a dropped connection) proceeds exactly like a first
  attempt once GitHub is reachable again: exactly one `POST`.

## Reporting

`candidate submit`/`candidate-ready` (`cli.py`, `_candidate_ready`)
include a `publication` object -- `{"state", "pr_number", "reason"}`, or
`null` when no publisher is wired or no publication row exists yet for
this identity -- in both the JSON payload and the human-readable output.
`handoff_verified` is never `true`, and the candidate is never reported
review-ready, while publication is `pending` or `refused`.

This `publication` object is a read-only report of the CURRENT durable
journal row (never a second GitHub call, and it never claims or mutates
anything), so it reports exactly `published`, `awaiting_integration_binding`,
`refused`, or `pending`. The three discovery-proven, permanent refusal
reasons (`pull_request_base_mismatch`, `pull_request_closed`,
`pull_request_publication_mismatch`, plus `pull_request_foreign_repository`)
are durably `refused` and reported that way -- never re-checked against
GitHub again for this identity. `pull_request_head_mismatch` stays a
retryable `pending` row (see "States" above) and is reported as
`state: "pending"` with that exact reason. The `delivery_reason` field (`publication_refused:<reason>` or
`publication_pending:<reason>` at the moment of that exact attempt) and
the `publication` object's durable `state`/`reason` can differ in wording
for one live attempt without disagreeing about the underlying fact:
whether this identity is published, permanently refused, or still
retryable.

The Merger never creates, edits, or pushes a pull request by hand. A
candidate it sees with no pull request yet is this durable
pending-publication state, reported by `candidate submit`/`candidate-ready`
and resolved automatically by the next delivery -- not something for the
Merger (or a human) to fix out of band.

## Known limitation: queueing behind a published per-candidate PR

This slice publishes a pull request only for a candidate that is not
itself queued (`registration.state == "queued"` skips the hook entirely;
see "Where it runs" above) -- it never changes WHICH candidate gets to
occupy the per-candidate intake slot for a given integration branch in
the first place. In per-candidate mode, `candidate submit`'s intake gate
keeps main's existing behavior unchanged: an unrelated open pull request
already toward the same integration branch occupies that slot at intake,
and the Builder resubmits once it merges. Recognizing that an ALREADY
PUBLISHED per-candidate pull request should itself gate or queue a
*different* candidate's submission at intake time (rather than each
candidate independently discovering the occupied base only once it
reaches the publication hook) is queue admission, not publication -- it
belongs to INFRA-372's queue-admission design, not this issue.
