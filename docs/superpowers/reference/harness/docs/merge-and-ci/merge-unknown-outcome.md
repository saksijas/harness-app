# Merge with an unknown outcome (INFRA-403)

## What happens by itself

The Harness merges an approved candidate through one guarded GitHub
call. The row in `github_merge_effects` (`effect_id = merge:<review_id>`)
is moved to `attempted` immediately before the mutation, and the attempt
owns that row for one lease (`github.MERGE_OUTCOME_WAIT_SECONDS`, six
minutes -- longer than the merge call plus the minutes GitHub keeps
answering "merge already in progress" after a client-side failure).

An outcome the call cannot classify -- the transport died, GitHub
answered a 5xx or "merge already in progress", the payload was
malformed, GitHub could not be read at all, or another live attempt
holds the lease -- is a **bounded wait**, never a failure and never
`reconciliation_required`. The settlement stays `recorded`, the review
stays `approved`, and the outcome carries `merge_outcome_pending: ...`
with a `retry_after`. (A 405 that is GitHub REFUSING the merge is a
different thing: see "When GitHub refuses the merge outright".)

Every settle pass then re-reads the pull request and converges on it
(`ReviewService._converge_merge_effect`):

| GitHub says | what happens |
| --- | --- |
| merged at the effect's bound head | the effect completes with the observed merge sha; the review settles as an ordinary merge (review `merged`, settlement `settled`, CI ledger row, wake `completed`) |
| still open and unmerged at that head, lease live | wait; read again next pass |
| still open and unmerged at that head, lease expired, and the review can still be merged (`approved`, or the legacy park this reopens) | the row is reclaimed and the same exact-head merge is sent again |
| still open and unmerged at that head, lease expired, but the review has ENDED (`superseded` by a fresh verdict, or `blocked`) | nothing will ever retry that merge, so the row is deleted, the wake released and one event appended -- the newer candidate carries the work |
| closed, head moved, merged at another head, other base | that attempt provably did not land and can never land: the row is deleted and the ordinary classification runs (`stale`, or an included candidate), which releases the wake |

This convergence does not depend on the review still being `approved`.
A merge that LANDS after a fresh candidate verdict superseded the review
(or after an older runtime parked it, or after a refusal blocked it) is
still a fact on GitHub, so the one review bound to that merge records it:
it reopens, settles as an ordinary merge, and its wake completes. The
newer candidate's own review is untouched -- it is reviewed and merged on
top of the new main as usual, or goes `stale` when its base no longer
applies. The convergence pass selects on the merge effect's own
`attempted` state and nothing else, so a `failed` settlement converges
too.

## When GitHub refuses the merge outright

`mergeable` covers conflicts only. Branch protection -- a required
approving review, a required status check, CODEOWNERS -- lets the
pre-merge gate pass and then answers the merge itself with 405. A token
without the repository scope, or an org policy, answers 403; a failed
validation (an invalid merge method) answers 422. None of those is a
wait: none changes by itself, and retrying any of them forever would be
one live merge mutation per lease with the Reviewer held.

Two refusals DO change by themselves and stay waits: a merge GitHub says
is "already in progress", and "Base branch was modified" -- main moved
inside GitHub's recompute window just before the merge call; the next
attempt sees the recomputed state. A 403 that carries NO message is not
one of them: a proxy, a WAF or an IP block answers every attempt the same
way, so it is bounded exactly like any other 403 (one wait, then
`blocked`).

Only those PERMANENT client-side refusals -- a 403, 405 or 422 whose
message is not a rate limit -- are ever bounded: the pull request is read
once, and what bounds the retrying is the durable fact that a previous
attempt already sent this exact merge. GitHub rejected that PUT before
acting on it, so no mutation is outstanding when the row is released.

Everything else is a WAIT, however long it lasts: a 5xx (500/502/503/504
-- a gateway timeout can even conceal a merge GitHub accepted), a 429, a
rate-limit 403 ("API rate limit exceeded", "secondary rate limit", "abuse
detection") and any status not named here. They say nothing about the
candidate. The effect row stays `attempted`, the review stays `approved`,
one head-guarded merge call is sent per lease at most, and the settle
path re-reads the pull request on every pass -- so a GitHub incident
longer than a lease blocks nothing, and a concealed merge is recorded by
the daemon with no operator step.

| the refusal | what happens |
| --- | --- |
| a 405 saying `Merge already in progress` (the 2026-09-20 shape) | the bounded wait above; GitHub is still finishing the merge. The match is deliberately narrow -- a protected branch's own "checks are in progress" is a refusal, not a wait. A merge that lands while the row is still `attempted` is recorded by the settle path by itself. Once a refusal has ended the review `blocked` the row is released to `pending` and is not polled again; should GitHub nevertheless show the pull request merged at the reviewed head afterwards, `hermes-orchestrator merge-reconcile --resolve` records it (it reopens the blocked review and settles it) |
| a 405 with any other message, and the pull request re-reads still open and unmerged at the bound head | nothing merged: the claim is released and the review is **`blocked`** carrying GitHub's message. One merge mutation, total |
| any other permanent refusal (a 403 or 422 that is not a rate limit, a 405 with no message at all) | one bounded wait. The second one at the same bound head, after a full lease -- the journal row now proves this exact merge was already sent -- is `blocked` the same way. Two merge mutations, total, ever |
| a 5xx, a 429, a rate-limit 403, any other status | a wait, NEVER bounded: `merge_outcome_pending` with a `retry_after`, the review stays `approved`, the row `attempted`. At most one merge call per lease; the first 200 merges it, and a merge that landed behind the error is adopted from the pull-request read. See "clearing a wait that never ends" below |

`blocked` is not a dead end and needs no operator: the review's wake is
released, and the next verdict for the issue supersedes it. Read the
message -- it is the review's own `reason` -- fix what GitHub named -- approve the pull request, get the check green -- and
submit a candidate with a NEW head (a new commit): the wake registry
answers a resubmission of the same candidate sha as already `completed`,
so the same head is never reviewed twice.

The head compared with GitHub is the **effect row's own bound head**, not
the review's `reviewed_sha` -- an aggregate pull request's founding
review merges its tracked combined head.

Nobody has to run anything. Three owners drive this:

- `hermes-orchestrator merge-settle --project <p> --review <review_id>` answers with
  ONE read: `--wait-seconds N` opts into polling in the foreground (one
  read every 15 s; 420 is one full attempt lease plus the retry after
  it), and is only worth passing when you are waiting at the terminal;
- the Codex-owner daemon tick (`MergerSession.reopen_if_allowed` ->
  `ReviewService.resume_pending_merges`), one read per waiting review per
  15 s, no App Server connection needed;
- the seat-routed daemon tick (`SeatReviewDriver._settlements_step` ->
  `ReviewService.resume_settlements`), for a project whose Merger is a
  seat and whose flow has no RPC at all. That step is gated at a 60 s
  retry interval, so a seat-routed project converges up to 60 s after a
  change, not 15 s.

Never edit the effect row by hand and never merge the pull request on
GitHub to "unstick" it.

### Clearing a wait that never ends

The waits that stay unbounded by design -- a 5xx, a 429, a rate-limit
403, a status not named above, and the two self-clearing refusals
("already in progress", "Base branch was modified") -- are all VISIBLE
and all clearable with commands that already exist. No wait needs a new
verb, and none needs a hand-edited row.

**What it is waiting for** is named by either command. Neither is
read-only: `merge-settle` IS the settle path, so past the attempt's
lease it re-sends the one head-guarded merge PUT (correction fc050768:
this section used to call them both read-only), and `--resolve` writes
when -- and only when -- GitHub proves the merge landed.

- `hermes-orchestrator merge-settle --project <p> --review <review_id>` answers
  `merge_outcome_pending: ...` carrying GitHub's own status and message,
  the transport the merge took, and the `retry_after` (the attempt's
  lease expiry). It is the settle path itself: inside the attempt's
  lease it reads and reports, and once that lease has expired the same
  call sends the head-guarded merge again (at most one per lease);
- `hermes-orchestrator merge-reconcile --project <p> --issue <i> --event <e> --pr <n>
  --resolve` reads GitHub once and answers with the effect row's bound
  head, the pull request as GitHub shows it (`observed`), the effect
  state, and one of `attempt_lease_live` (with the expiry to wait until),
  `retry_safe` or `merged`. It writes nothing unless GitHub proves the
  merge landed.

**What ends it**, in order of preference:

1. *wait* -- a 5xx, a 429 or a rate limit ends by itself, and a merge
   that landed behind it is adopted by the settle path with no operator
   step at all;
2. *`hermes-orchestrator merge-reconcile --resolve`* -- if the pull request is in fact
   merged at the effect's bound head (which a gateway timeout can
   conceal), this records it and settles the review immediately instead
   of waiting for the next daemon pass;
3. *submit a candidate with a NEW head* -- the ordinary repair, and it
   works **while GitHub can still be read**. A fresh verdict for the
   issue supersedes the waiting review, and the very next settle pass
   reads the pull request, discards the unlanded effect row, releases the
   Reviewer's wake and sends no further merge
   (`_converge_merge_effect`). That ends a wait whose cause never clears
   on the merge PUT itself -- a permanent proxy answer, a 5xx that never
   stops -- because the discard is only ever made against a pull request
   GitHub showed unmerged at the effect's bound head. It never assumes a
   merge did not land.

   When the READ is what fails, a fresh verdict does NOT clear the wait:
   no read has proven the attempt unlanded, so the effect row stays
   `attempted` (correction fc050768: this route used to claim it ended "a
   credential that will never be restored"). Three read statuses say the
   repository cannot be read by this runtime, and all three are
   REPORTED -- one stderr line and one `merger.seat_tick_failed` event
   per (project, error type) per process -- instead of waiting silently:
   a 401, a 403 that is not a rate limit, and a **404**. GitHub answers
   404, not 403, for a PRIVATE repository a token can no longer see
   (`Jo-Solutions-Engineering/harness` is private), and it answers the
   identical 404 for a pull request that no longer exists: one read
   cannot tell those apart, so the diagnostic names both readings and
   accuses neither. Restore the credential -- or confirm the pull request
   still exists -- and the next pass converges by itself.

Tests:
`tests/test_merge_resolve.py::test_a_never_ending_502_wait_is_cleared_by_a_fresh_verdict`
(four lease cycles of the same 502, then a fresh verdict clears it),
`tests/test_merge_convergence.py::test_a_403_with_no_message_waits_once_and_is_then_bounded`,
`tests/test_merge_convergence.py::test_a_credential_failure_is_a_wait_with_exactly_one_diagnostic`
and
`tests/test_merge_convergence.py::test_a_404_on_the_pull_request_read_is_reported_once`.

## The two merge transports

The merge call and its own pull-request read can run through either of
two transports. Everything else in the system (every other pull-request
read, the intake gate, CI evidence, candidate publication) is always
httpx.

| | default | opt-in |
| --- | --- | --- |
| transport | httpx (`HttpxGitHubTransport`) | the `gh` CLI (`GhCliMergeTransport`) |
| selected by | nothing -- this is what runs | `HARNESS_MERGE_TRANSPORT=gh` in the daemon's environment |
| authenticates with | the Harness's audited Keychain token (`GITHUB_KEYCHAIN_SERVICE`) | **`gh`'s own login** (`~/.config/gh/hosts.yml`), so the merge's actor, scopes and audit trail are that account's, not the Harness's |
| the merge it sends | `PUT /repos/{repo}/pulls/{n}/merge` with the exact expected head | `gh pr merge <n> -R <repo> --squash --match-head-commit <sha>` -- no `--auto`, no `--admin`, no `--delete-branch` |

To enable it, set `HARNESS_MERGE_TRANSPORT=gh` for the daemon (and for
any shell that runs `merge-settle`) and make sure `gh` is on that
process's `PATH`. To fall back, unset it -- there is no state to clear
and nothing to migrate: the next merge call simply uses httpx. If `gh`
is not on the `PATH`, the merge stays on httpx anyway.

Three things to know before enabling it:

- the merge depends on `--match-head-commit`, and a `gh` old enough to
  lack that flag exits with `unknown flag`. That reads as a refused
  merge (405 above) and blocks the review with `gh`'s own message
  rather than merging anything. Check `gh pr merge --help` on the
  daemon's host before enabling it.
- `gh` reports `mergeable` from GraphQL, which answers `UNKNOWN` for a
  while after any push. `UNKNOWN` fails the pre-merge gate closed
  ("pull request is not cleanly mergeable"), so a merge attempted
  seconds after a push blocks more often than it does on httpx.
- which transport performed a merge is durable: the
  `merge_effect.resolved` event carries `transport`, and every wait
  message names it (`via gh` / `via httpx`).

## The backup command

`merge-reconcile --resolve` runs that same convergence step by hand,
against the same GitHub read, and prints the observed facts. It performs
no merge, ever. `merge-settle` and the daemon now reach every shape it
reaches -- including the legacy park: a review parked
`reconciliation_required` with a `failed` settlement **and an
`attempted` merge effect**, which an older runtime left behind and which
one settle pass now reopens and retries.

The current runtime does create `reconciliation_required` rows, and they
are a different thing: when the merge LANDED and the post-merge proof
failed, the review is parked with a **`completed`** effect. That park
deliberately holds the issue -- `record_verdict` refuses the next
verdict while it exists -- so no settle pass clears it. This command
(or `integration-reconcile`) is the way out of that one.

```
hermes-orchestrator merge-reconcile --resolve \
  --project <project> --issue <ISSUE-ID> --event <event_id> --pr <number> [--json]
```

`--project`, `--issue`, `--event` and `--pr` must name the review's own
durable identity (`review:<project>:<event_id>`, its issue and pull
request, read from the candidate manifest). It performs no merge, ever.
With `--resolve`, `--submitted-sha`, `--final-integration-sha` and
`--merge-sha` are accepted and ignored: the merge identity is read from
the effect row and from GitHub. WITHOUT `--resolve` (the identity-chain
recovery below) all three are required.

Its results:

1. `"resolution": "merged"` (exit 0) -- the effect completed with the
   merge sha GitHub reported and the review settled (`merged` /
   `settled`, its wake completed). Repeating the command is a no-op with
   the same answer.
2. `"resolution": "merged_not_settled"` (exit 1) -- GitHub proves the
   merge landed, and the reconciliation behind it did NOT settle the
   review: its exclusive merge claim is held elsewhere, or its
   settlement cannot be reopened. Nothing merges again; run it again
   once that claim expires (`merge-settle` reports the same state
   meanwhile). Correction fc050768: this answer used to be reported as
   `"resolution": "merged"` beside a `"state"` that was not `merged`.
3. `"resolution": "retry_safe"` -- that attempt did not land. In one
   transaction a legacy-parked review returns to `approved`, its
   `failed` settlement to `recorded`, and the effect row is either left
   reclaimable (still open at the bound head, and the review can still
   be merged) or deleted. Then `merge-settle` -- or the next daemon pass
   -- retries the head-guarded merge or ends the review `stale`. When
   the review itself has ENDED (a fresh verdict superseded it, or a
   refusal blocked it) nothing retries the merge: the row is discarded,
   the Reviewer released, and the answer says so.
4. `"resolution": "nothing_to_resolve"` -- the review owns no merge
   effect, or it owns none and the pull request is not merged at its
   reviewed head; nothing was written.

### A failed fetch or a failed proof while it records a late landing

When this command records a merge that landed after the attempt was
discarded (a review `superseded` or `blocked` with no effect row, see
the table below), it must prove the landing against git first: it
fetches the integration branch and proves the merge commit reachable
from it and the reviewed work carried by it. If that fetch fails, or
the proof does not hold yet, the command exits 1 with the proof's own
message -- most often `merge commit is not reachable from the
integration branch`.

**That attempt writes nothing at all.** The review is left exactly as it
was (`superseded` or `blocked`, its settlement `failed`, no effect row),
and running `merge-reconcile --resolve` again once the fetch succeeds
records the landing in full. There is nothing to clear and nothing to
repair; correction 16bd468e performs the review's reopen inside the
reconciliation's own write transaction, which opens only after the
proof, so a failed fetch or proof writes nothing. The window that remains
is a failure BETWEEN that transaction's commit and the effect row's own
insert (a `database is locked` from the daemon writing beside the
operator command, a kill, a session cap): that leaves the review
`approved`, its settlement `recorded` and no effect row, and it is
cleared by the same identity-chain command below.

#### If a row was left `approved` / `recorded` with no effect row

Before that correction the reopen committed on its own, so a proof that
failed just after it left the review `approved` with its settlement
`recorded` and **no effect row** while the pull request was merged on
GitHub. `--resolve` answers `nothing_to_resolve` for that shape (an
`approved` review owning no effect row is the ordinary pre-merge shape)
and `merge-settle` may refuse it `stale_settlement`. The command that
clears it is `merge-reconcile` **without** `--resolve`, with the
explicit identity chain -- the INFRA-194 recovery path:

```
hermes-orchestrator merge-reconcile \
  --project <project> --issue <ISSUE-ID> --event <event_id> --pr <number> \
  --submitted-sha <reviewed sha> \
  --final-integration-sha <the pull request's merged head> \
  --merge-sha <the merge commit> [--json]
```
`--submitted-sha` is the candidate manifest's `candidate_sha` (not the
pull request head: they differ for a moved head or an aggregate);
`--final-integration-sha` and `--merge-sha` are GitHub's `headRefOid`
and `mergeCommit` for that pull request, e.g.
`gh pr view <n> -R <repo> --json headRefOid,mergeCommit`.


It performs no merge either: it re-proves the landing and reconstructs
the review, settlement (`externally_merged`), effect, ledger and Linear
receipts under their deterministic ids, so it is idempotent. Proven by
`tests/test_merge_resolve.py::test_a_row_already_stranded_by_the_uncorrected_reopen_is_cleared`.

## Every remaining refusal, and what clears it

Each refuses with zero writes.

| `code` | what clears it |
| --- | --- |
| `resolve_review_not_found` | name the review's real `--project`/`--event`; nothing is wrong with the state |
| `resolve_identity_mismatch` | the message lists each field that differs; pass the review's own identity |
| `resolve_github_read_failed` | run it again once GitHub answers |
| `resolve_attempt_lease_live` | wait until the `retry_after` in the JSON, then run it again (or do nothing: the settle path is already reading) |
| `resolve_effect_changed_concurrently` | another writer won the row during the read; run it again |

There is no refusal that needs an operator to edit state. A closed pull
request, a moved head, a merge at another head and a changed base are no
longer refusals at all: they reset the review and `merge-settle` ends it
`stale`, which releases the Reviewer and lets a fresh candidate be
reviewed for the issue.

The settle path's own non-terminal answers, and what clears each:

| the outcome says | what clears it |
| --- | --- |
| `merge_outcome_pending: ...` with a `retry_after` | time. The next pass after that moment re-reads the pull request; nothing is held meanwhile. Covers a dead transport, a refusal's first attempt, a malformed answer, a `gh pr view` that failed, and GitHub's own "no merge was performed" |
| `merge_outcome_pending: ... GitHub refused the pull-request read with status 401` (or a 403 that is not a rate limit), plus ONE stderr line `merger seat tick failed ... GitHubAuthFailure` and ONE `merger.seat_tick_failed` event per project per process | time does NOT clear this one: the runtime's GitHub credential cannot read that repository. Fix the token. It is still only a wait -- it never aborts the settlement pass or a verdict submission -- nothing durable changed, and the settlement stays resumable. A rate-limit 403 is an ordinary wait with no diagnostic: time clears it |
| `the exclusive merge claim is held elsewhere` | time, at the `retry_after`: another driver is mid-drive and its lease expires |
| `stale_settlement` (the reviewed thread and generation no longer match the ready reviewer channel) | a fresh generation-bound submission re-approves the candidate. This applies only BEFORE the merge boundary: a settlement whose merge effect is `attempted` or `completed` converges regardless of who the Reviewer is now |
| review `blocked` | read GitHub's message in the review's `reason`, fix it, and submit a NEW head (a same-sha resubmission is deduplicated by the wake registry): a fresh verdict supersedes `blocked` |
| review `superseded` or `blocked`, its merge effect already discarded, and GitHub then shows the pull request MERGED at the reviewed head (a merge GitHub accepted and finished only after the discard) | `hermes-orchestrator merge-reconcile --resolve`: with no effect row it reads the pull request once, and a merge at the review's own head is recorded (review `merged`, one ledger row, no merge call). Not merged: `nothing_to_resolve`, zero writes |
| review `approved`, settlement `recorded`, **no effect row**, and GitHub shows the pull request merged at the reviewed head (left by a runtime older than correction 16bd468e, or by a failure between the reconciliation's commit and the effect row's insert) | `hermes-orchestrator merge-reconcile` with the explicit `--submitted-sha` / `--final-integration-sha` / `--merge-sha` identity chain, as above. `--resolve` answers `nothing_to_resolve` here and `merge-settle` may refuse `stale_settlement` |
| review `stale` | submit the candidate again for the live head; the Reviewer is already released |
| review `reconciliation_required` | `hermes-orchestrator merge-reconcile --resolve` (or `hermes-orchestrator integration-reconcile`). Resubmitting does NOT clear it: `record_verdict` refuses the issue's next verdict while this park exists. An `attempted` effect means the legacy shape, which one `merge-settle` clears by itself; a `completed` one means the merge landed and its post-merge proof failed, which is an operator hold and stays until reconciled |

Every successful transition appends one `merge_effect.resolved` event
(aggregate `merge_effect`, id `merge:<review_id>`) naming the resolution,
the from/to effect state, the effect's bound head and the observed
pull-request facts.

## A founder whose merge is discarded, and its stacked members

When a discarded attempt belongs to an aggregate pull request's founding
review, the convergence releases the FOUNDER's wake only. Members
recorded in `aggregate_stack_members` keep `stack_state = 'stacked'`,
stay fenced (a member never merges on its own), and keep their own
wakes: their work is still owed, and nothing about it changed. They are
safe -- no dangling inclusion row is possible, because an inclusion
requires a `completed` founder effect and a discard requires the effect
to carry no response -- but they do wait for the aggregate, and two
commands move it:

- `hermes-orchestrator aggregate-pr redesignate --project <p> --pr <n> --candidate
  <sha> --expected-revision <r>` transfers the founding identity to the
  corrected founding candidate and retains every stacked member;
- `hermes-orchestrator aggregate-pr release --project <p> --pr <n>` gives up the
  aggregate entirely.

## If someone else merges after outcome 2

`merge-settle` re-reads the pull request first, so a pull request already
merged at the bound head settles as externally merged with no merge call.
If it merges inside the retry itself, GitHub refuses the duplicate
mutation, that answer is another bounded wait, and the next read adopts
the merge. Nothing merges twice: the mutation always carries the exact
expected head, and GitHub merges a pull request once.
