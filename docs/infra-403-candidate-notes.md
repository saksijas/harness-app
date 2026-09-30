# INFRA-403 candidate notes

Merges converge on their own: the GitHub timeout, the unknown-outcome
latch, and the merge transport.

## Step 0 (already on main)

`a64cc2e` (INFRA-405, PR #318) gave the GitHub and Linear httpx clients
an explicit 180 s timeout. That alone removes the 2026-09-20 root cause
(httpx 0.28's 5 s default killing a merge call GitHub then took minutes
to finish). Everything below removes the *latch* that made each of those
timeouts need an operator.

## What changed since the second critique (39d01a12)

The convergence mechanism itself is unchanged -- one shared
`_converge_merge_effect`, the compare-and-sets, `discard_unlanded_in`,
the typed waits, the deleted refusals, the wake release. Seven findings
on top of it:

| finding | what changed |
| --- | --- |
| **C1** a LANDED merge was lost forever when the review was superseded mid-convergence | the convergence runs BEFORE the approved gate, in `merge_approved` (`_converge_orphaned_effect`, no settlement claim, exactly as `--resolve` does it) and again in `_drive_merge`; a landed merge reopens the one review bound to it from `reconciliation_required`, `superseded` or `blocked`, and the ordinary already-merged tail settles it. `resume_pending_merges` selects on the effect's own `attempted` state alone |
| **C2** a permanently unmergeable pull request was an unbounded merge livelock | `GitHubClient._classify_refused_merge`: GitHub's own message classifies the 405. "already in progress" stays the bounded wait; any other 405 whose post-405 re-read shows the pull request still open and unmerged at the bound head releases the claim and raises `MergeBlocked` with GitHub's message; an unclassifiable 405 gets one wait and is bounded on the second at the same head. `blocked` releases the wake and a fresh verdict supersedes it |
| **C3 / I4 / I5** the `gh` transport was the untested production default, merging under `gh`'s own login | httpx stays the DEFAULT; `gh` is opt-in with `HARNESS_MERGE_TRANSPORT=gh`. `tests/test_gh_merge_transport.py` covers the adapter through an injected runner, and the runbook documents both transports, the credential difference, how to enable and how to fall back |
| **I1** the reviewer-channel fence exemption keyed on "a row exists" | it keys on the crossed mutation boundary: `effect.state in ('attempted','completed')`. A `pending` row (what `release()` leaves) re-applies the fence |
| **I2** `gh_merge_transport._merge` checked the head before `merged` | swapped, so a merge that landed can never read as a race lost |
| **I3** nothing recorded WHICH transport merged | `GitHubClient.merge_transport_name`, in the `merge_effect.resolved` payload and in every pending/wait message |
| **M1 / M2** | `merge-settle --wait-seconds` defaults to 0; `GitHubError` around the drive is the same typed bounded wait, releasing the claim |

Two consequences worth naming:

- `merge-settle` (and every daemon pass) now clears the legacy park by
  itself -- review `reconciliation_required` + settlement `failed` is
  just another shape C1's convergence reaches. `merge-reconcile
  --resolve` is a diagnostic and a backup, no longer the only way out of
  anything.
- the C2 post-405 re-read is a second pull-request read under the same
  `attempted` lease, so `GH_MERGE_TIMEOUT_SECONDS` drops from 240 to 180
  (the httpx client's own timeout): 180 + 60 + 60 = 300, strictly inside
  `MERGE_OUTCOME_WAIT_SECONDS` = 360.

M5 and M3/M4/M6 are documented in
`docs/operations/merge-unknown-outcome.md` rather than changed --
see "Skipped, and why" below.

## What changed since the third critique (79c4ba86)

Five findings, each at the entry point its probe used, each with a test
that failed before the fix.

| finding | what changed |
| --- | --- |
| **C1** the UNLANDED half of the supersede window was a permanent per-tick GitHub read with the Reviewer held | `_converge_merge_effect`: `retriable` now also requires a review a merge can still be made FOR (`approved`, or the `reconciliation_required` the unlanded reopen brings back). A `superseded`/`blocked` review takes the EXISTING discard path -- row deleted, wake released, one `merge_effect.resolved` event -- and `--resolve` says that instead of claiming `merge-settle` retries a merge nothing will retry |
| **C2** the livelock bound was keyed to HTTP 405, so a permanent 403/422 still looped | every non-200/non-409 answer goes through `_classify_refused_merge`, and the bound is `claim.reclaimed` -- the durable fact that a previous attempt already sent this exact merge -- not the status code: `refused and (claim.reclaimed or (status == 405 and message))`. At most two merge PUTs for any refusal shape. GitHub's own "already in progress" 405 is unchanged |
| **I1** the `completed`-effect shortcut silently un-parked a CURRENT-runtime `reconciliation_required` review | gated to `record.state in ("superseded", "blocked")`, the crash window it exists for. A parked review with a `completed` effect is now zero GitHub reads and zero writes, and the settle path names the command that clears it |
| **I2** the new `except GitHubError` swallowed a permanent 401/403 into an endless silent wait | a read GitHub refuses for WHO WE ARE is typed (`GitHubAuthFailure`) and re-raised past both waits, after the settlement claim is released, so the daemon's existing once-per-process `merger.seat_tick_failed` diagnostic fires again |
| **M1 / M2** | the `gh` timeout comment no longer claims the httpx transport is strictly inside the lease, and the runbook's "what clears each" table gains the `reconciliation_required` row and the auth-failure row, and drops the wrong "only older runtimes create these rows" claim |

Three things worth stating rather than hiding:

- **The two `reconciliation_required` shapes ARE distinguishable by
  existing row state**, so I1 needed no new column and no new taxonomy.
  The legacy park (the 2026-09-20 runtime) has an `attempted` effect:
  the merge call's outcome was never established, so it still converges
  and retries, and `test_merge_settle_itself_clears_a_legacy_park_and_
  retries` still passes unchanged. The current runtime's park comes from
  `prove_landed` failing AFTER the merge landed, so its effect is
  `completed`. Only the second is an operator hold, and it keeps its
  clearing command (`merge-reconcile --resolve` / `integration-
  reconcile`), now named in the settle path's own answer.
- **C2's clearing route for a permanent 403/422** is the same one 405
  already had: the review is `blocked` carrying GitHub's message, its
  wake is released, and the next verdict for the issue supersedes it --
  the agent fixes what GitHub named and submits the candidate again.
  Nothing dead-ends: a `blocked` review whose merge later turns out to
  have landed still converges, because `_reopen_parked_review_in(landed=
  True)` reopens `blocked` and the ordinary already-merged tail settles
  it (critique-2's C1 path, unchanged).
- **M1: the httpx arithmetic is not strict, and that is fine.** `gh`
  stays 180 + 60 + 60 = 300 < 360. The DEFAULT transport reads with the
  same 180 s budget it writes with, so its worst case is 180 + 180 = 360
  -- exactly the lease. Rather than adding a mechanism (a per-request
  timeout), the comment and a new test state it: the only write that can
  follow that re-read is a release compare-and-set on the attempt's own
  claim token, which a row another converger reclaimed simply ignores,
  and that converger then resolves the row from its own read.

Knowingly not covered: a logged-out `gh` (the opt-in transport) still
answers with a plain `GitHubError` and keeps the bounded wait -- telling
"logged out" from "GitHub is down" there means matching `gh`'s prose,
which is the taxonomy this correction was told not to invent. (Fourth
critique, F2: GitHub's rate-limit 403 on a read is no longer an auth
failure -- it is a plain `GitHubError`, an ordinary wait -- and the auth
failure itself is reported, never raised. See the next section.)

## Fourth critique (08b788ba)

Three findings, each with a test that failed before the fix. The third
critique's C2 and I2 rows above are superseded where they disagree.

| finding | what changed |
| --- | --- |
| **F1** (Critical) the C2 bound treated EVERY non-200 as a refusal, so a 5xx, a 429 or a rate-limit 403 lasting longer than one lease ended every approved review `blocked` -- and a plain transport timeout followed by one 502 did too | `_classify_refused_merge` bounds only a PERMANENT client-side refusal: `status in (403, 405, 422)` and the message is not a rate limit (`_RATE_LIMITED`, one case-insensitive match on "rate limit" / "abuse detection"; `github.py` had no classifier to reuse). Everything else stays `MergeOutcomePending`: row `attempted`, review `approved`, wake held, at most one PUT per lease. The "already in progress" wait is unchanged |
| **F1 addendum 2** the bound releases the row to `pending`, which `resume_pending_merges` (`attempted` only) never reads again | with the narrowed bound this happens only for a genuine 403/405/422: GitHub rejects those PUTs synchronously, before acting on them, and the bound additionally requires the re-read to show the pull request still OPEN and UNMERGED at the bound head -- so no mutation is outstanding when the row is released. The statuses that CAN conceal an accepted merge (504 and the other 5xx) keep the row `attempted` and converge by themselves (test: two 504s, then the transport lands the merge -> `merged`, no operator step). The residual -- an earlier timed-out PUT still finishing while a later PUT is refused without the "in progress" message -- is cleared by `merge-reconcile --resolve`, and the runbook now says so instead of claiming the convergence reopens it |
| **F2** (Important) the I2 re-raise let a 401/403 on the pull-request read escape `merge_approved`, aborting `resume_settlements`' loop, its GitHub-free tail and every `submit_review` of the project -- for up to an hour on GitHub's rate-limit 403 | both re-raises are deleted: every `GitHubError` is the typed deferred wait again. `GitHubAuthFailure` is kept (401, or a 403 that is not a rate limit) only so `ReviewService._report_github_read_failure` (renamed by correction fc050768, which added the 404) can emit ONE stderr line and ONE `merger.seat_tick_failed`-shaped event per (project, error type) per process; it is caught with the other `GitHubError`s and never raised past the wait. The seat driver's `_failed` is not reachable from `ReviewService`, so this is the smallest equivalent. A rate-limit 403 on a read is a plain `GitHubError`: an ordinary wait, no diagnostic |
| **F3** (Minor) a merge that lands AFTER the C1 discard (review `superseded`/`blocked`, effect row gone) had no clearing command | `resolve_unknown_merge` with no effect row and such a review reads the pull request once; merged at the review's own head -> `_reopen_parked_review_in(landed=True)` + `reconcile_external_merge` records it (corrected by fc050768 packet 1; it was `merge_approved`, whose claim fence answered `stale_settlement` for this exact path after the reopen had already written); otherwise `nothing_to_resolve`, zero writes. `discard_unlanded_in`'s docstring now names the still-open case |

Runbook corrections: 5xx / 429 / rate limits are waits and never bounded;
"still lands and is still recorded" is true only while the row stays
`attempted`, with `--resolve` as the fallback after a `blocked`; "submit
again" after `blocked` means a NEW head, because the wake registry
deduplicates the same candidate sha; the F3 row is in the "what clears
each" table.

## The transport: survey and decision

Survey of everything that depends on the merge-path GitHub transport
(`GitHubTransport.request`):

| caller | calls | decision |
| --- | --- | --- |
| `GitHubClient.merge` (`github.py:2164`) | its own `GET /repos/{r}/pulls/{n}` and `PUT .../merge` | **`gh` CLI** |
| `GitHubClient.get_pull_request` (`github.py:2007`) | every classification, reconciliation, intake-gate and aggregate-designation read | httpx |
| `GitHubClient.list_open_pulls`, `discover_pull_request` | intake gate, administrative re-proof | httpx |
| `GitHubClient.create_pull_request` | INFRA-381 candidate publication | httpx |
| `GitHubDeployments`, `GitHubActionsClient` | CI evidence (deployments, statuses, check runs) | httpx |

**Decision: adapt only the merge path, and keep httpx the default.** The
merge is the one call that must not die client-side and the one whose
retry is dangerous, and `gh` does exactly that call -- `gh pr merge <n>
-R <repo> --squash --match-head-commit <sha>` -- with its own
authentication, timeouts and retries. Everything else is an ordinary
read with no mutation behind it; moving it would be churn, and a pull
request is a GitHub API object that git alone cannot read anyway, so the
httpx client stays.

The `gh` adapter ships **dormant**: httpx is still what merges unless
`HARNESS_MERGE_TRANSPORT=gh` is set (`merge_flow.gh_merge_transport`).
Three reasons, and they are the answer to C3/I4:

1. httpx is the proven path, and it now carries the 180 s timeout
   (`a64cc2e`, on main) that was the ACTUAL 2026-09-20 root cause. The
   convergence in this candidate is what removes the latch; neither
   needed a new transport.
2. `gh` authenticates with `gh`'s OWN login, not the Harness's audited
   Keychain token. The merge's actor, scopes and audit trail change
   silently with it, and a logged-out `gh` turns every merge pre-read
   into a `GitHubError` (now a bounded wait, M2, but still no merge).
3. an untested 201-line subprocess adapter in front of the system's
   single most dangerous mutation is not something to default to. It is
   now unit-tested through an injected runner
   (`tests/test_gh_merge_transport.py`), and the way to prove
   it is one merge with the variable set, then a follow-up that flips
   the default.

Shape (`gh_merge_transport.py`): one adapter behind the **existing**
`GitHubTransport` port, so the journal, the classification and every
caller are unchanged. It serves exactly the two merge-path paths and
raises on anything else. It never reads, passes or logs a token; no
shell, arguments as a list, a bounded timeout per call, `gh` output
sanitized and token patterns redacted before it reaches a message.
The merge's outcome is **not** parsed out of `gh`'s prose: after the merge
command returns, whatever its exit code, the pull request is read once
and that read decides it (200 with the merge commit / 409 for a moved
head / otherwise not merged). For a merge that did not happen the
adapter answers what `gh` said, and the client classifies it exactly as
it does httpx's answers for the statuses that matter -- but NOT for 401,
which httpx's pull-request read raises as a named `GitHubAuthFailure`
while a `gh` merge `HTTP 401` is a bare 401 (a wait): output that
CONTAINS `gh`'s own `HTTP <status>` is that status with the cleaned
message (5xx and 429
stay waits, 403 and 422 are bounded on the second merge; 409 is excepted
because the read just proved the head did not move); any other failure
text is a 405 carrying it, ended on the first attempt like GitHub's own
405 message; `gh` exiting 0 or failing silently is a 405 with no
message, one lease of wait and then bounded.

Composition (`merge_flow.gh_merge_transport`, wired into the deferred
`GitHubClient`): `None` -- the merge stays on httpx -- unless
`HARNESS_MERGE_TRANSPORT=gh` AND `gh` is on the composition's own
`PATH`. A missing `gh` under that variable leaves the merge on httpx
rather than failing closed, so there is no state to clear either way.

Test-suite guard (`tests/conftest.py:52-85`, autouse): the composition
finds no `gh`, a `GhCliMergeTransport` without an injected runner refuses
to spawn, and an httpx request leaving this host fails instead of opening
a socket. No test can reach real GitHub.

## Contract per changed operation

### 1. The merge call -- `GitHubClient.merge` (`github.py:2164`)

*Before*: any outcome it could not classify left the effect row
`attempted` forever (`MergeAmbiguous` / a bare `GitHubError`), the review
parked `reconciliation_required` and the settlement `failed`. Only an
operator could clear it.

*Now*: every unclassifiable outcome raises `MergeOutcomePending`
(`github.py:66`) -- a **bounded wait** carrying `retry_after`. The
attempt owns the row for `MERGE_OUTCOME_WAIT_SECONDS = 360`, set by
`mark_attempted`, which is longer than the call itself plus the 3-5
minutes GitHub keeps answering "merge already in progress". Covered:
transport failure, a 5xx, a malformed 200, an already-merged pull
request at this head, and a lease held by another live attempt
(`MergeInFlight`). 409 (head changed) and a structural `merged: false`
stay documented no-merges and release the claim, exactly as before.

*And (C2)*: an **unclassifiable** outcome is not the same as a
**refusal**. `_classify_refused_merge` reads GitHub's own message on a
405: "merge already in progress" is the wait above; any other message,
once the post-405 re-read shows the pull request still open and unmerged
at the bound head, releases the claim and raises `MergeBlocked` carrying
that message. A 405 with no message gets one wait, and the second one at
the same bound head after a full lease (`MergeClaim.reclaimed`) is
bounded the same way. At most two merge mutations are ever sent for one
permanently refused pull request. `blocked` releases the wake and is
superseded by the next verdict for the issue -- the supported clearing
path, no operator state edit.

*And (I3)*: every one of those messages names the transport that sent
the merge (`via httpx` / `via gh`), and so does the
`merge_effect.resolved` event payload.

*What clears the wait*: nothing manual. The settle path re-reads. Once
the lease expires the row is reclaimable (`_claim_existing`,
`github.py:531` -- `attempted` is no longer excluded), and the retry is
safe because the mutation carries the exact expected head, so GitHub
refuses it on a moved head and on an already-merged pull request.

### 2. The convergence step -- `ReviewService._converge_merge_effect` (`reviews.py:9638`)

The one function. Given a merge effect that is not `completed` and a pull
request just read from GitHub, it returns `merged` / `wait` / `retry`:

- **merged at the effect's bound head** -> `complete_observed_in`
  (`github.py:642`) compare-and-sets the row to `completed` with the
  observed merge sha, a parked review reopens, and one
  `merge_effect.resolved` event is appended -- all in one transaction.
  The bound head is `effect.request["sha"]`, never `record.reviewed_sha`,
  so an aggregate pull request's founding review converges on its tracked
  combined head.
- **not merged, lease live** (or the compare-and-set lost a race) ->
  wait, zero writes, `retry_after` = the lease expiry. Merged at the
  bound head but with no merge commit reported yet is also a short wait
  (`MERGE_REREAD_SECONDS`, `reviews.py:863`).
- **not merged, lease expired** -> that attempt did not land. Still open
  at the bound head: the row is left reclaimable. Otherwise (closed, head
  moved, merged at another head, other base) `discard_unlanded_in`
  (`github.py:677`) deletes it, because GitHub can never merge that head
  again, and the ordinary classification then runs from a clean journal.
  A parked review reopens and, when the review is discarded or reopened,
  its wake is released (`reviews.py:9707`) so the Reviewer is never held.

Callers -- the same function, no duplicate:

- `_drive_merge` (`reviews.py:6751`), i.e. every settle entry:
  `merge-settle`, `complete_review`'s direct drive, and every daemon
  resume;
- `resolve_unknown_merge` (`reviews.py:9486`), the backup command;
- the daemon's own per-tick pass, `resume_pending_merges`
  (`reviews.py:5634`), from `MergerSession._resume_pending_merges`
  (`merger_session.py:821`, at most every `MERGE_CONVERGENCE_INTERVAL`
  = 15 s, never a sleep, no App Server) and -- for a seat-driven project
  with no RPC at all -- from `SeatReviewDriver._settlements_step`
  (`merger_session.py:2560`) through `resume_settlements`.

`merge-settle --review` answers with ONE read (M1: `--wait-seconds`
defaults to 0, so no existing agent caller blocks). `--wait-seconds N`
opts into the foreground poll -- one read every 15 s, nothing held
between reads; `MERGE_SETTLE_WAIT_SECONDS` = 420 is one full lease plus
the retry after it, for waiting at a terminal.

A typed `GitHubError` anywhere in the drive is that same bounded wait
(M2): `merge_approved` catches it, releases the settlement claim and
returns `merge_outcome_pending`, so one failed read can no longer abort
the rest of a seat driver's settlement sweep. The two leases stay as
they are -- the settlement claim at 300 s, the merge effect at 360 s --
deliberately: the effect row, not the settlement, is the authority on
whether a mutation is outstanding, so it must outlive the claim, and the
one consequence of the shorter claim (another converger winning the row
from under an in-flight attempt, which raises "stale claim token") is
now a bounded wait rather than an escaping exception.

*What clears every remaining wait*: `merge_outcome_pending` and "the
exclusive merge claim is held elsewhere" both carry `retry_after`; both
end by themselves when that moment passes. Neither needs a command.

### 3. `merge-reconcile --resolve` (`cli.py:4870`, `reviews.py:9486`)

Runs step 2 by hand, against the same GitHub read, and prints the
observed facts. Never calls the merge. Since C1 the settle path reaches
every shape it reaches -- including a review an **older** runtime parked
`reconciliation_required` with a `failed` settlement -- so this is a
diagnostic and a backup, not the only way out of anything. Results: `merged`, `retry_safe`, `nothing_to_resolve` (exit 0).
Refusals, all with zero writes, five remain, each with a supported
clearing action -- see `docs/operations/merge-unknown-outcome.md`:
`resolve_review_not_found` and `resolve_identity_mismatch` (bad
arguments), `resolve_github_read_failed` (run it again),
`resolve_attempt_lease_live` (wait until `retry_after`, which is in the
JSON), `resolve_effect_changed_concurrently` (run it again).
The explicit identity chain (`--submitted-sha`,
`--final-integration-sha`, `--merge-sha`) is accepted and ignored.

## Every remaining wait and refusal, and what clears it

No durable state exists that only an operator can clear. The complete
list, as an agent meets it:

| state | what clears it |
| --- | --- |
| `merge_outcome_pending: ...` (dead transport, a 5xx / 429 / rate limit however long it lasts, malformed answer, "in progress", a failed `gh pr view`, "no merge was performed", a stale claim token) | time, at the `retry_after` it carries. The daemon's own pass re-reads |
| `the exclusive merge claim is held elsewhere` | time, at the `retry_after`: another driver's lease expires |
| `stale_settlement` | a fresh generation-bound submission. Only reachable BEFORE the merge boundary (I1) |
| review `blocked` | GitHub's own message is the review's `reason`; fix what it names and submit a NEW head (the wake registry deduplicates the same sha) -- a fresh verdict supersedes `blocked` and releases the wake |
| review `stale` | submit again for the live head; the Reviewer is already released |
| review `reconciliation_required` | `merge-reconcile --resolve` (or `integration-reconcile`). With an `attempted` effect (the legacy park) one `merge-settle` clears it by itself; with a `completed` one (the post-merge proof failed) it is an operator hold and resubmitting cannot clear it -- `record_verdict` refuses the issue's next verdict while it exists |
| `GitHubAuthFailure` on stderr + one `merger.seat_tick_failed` event, the outcome itself still a `merge_outcome_pending` wait | not time: the runtime's GitHub credential cannot read the repository. Fix the token. Nothing durable changed, nothing is aborted, and the settlement stays resumable |
| review `superseded`/`blocked`, effect discarded, pull request merged afterwards (F3) | `merge-reconcile --resolve` records it through `reconcile_external_merge` (fc050768 packet 1); not merged -> `nothing_to_resolve` |
| settlement `failed` with `revoked_for_rework:` beside an `attempted`/`completed` effect | nothing reopens it, by design (INFRA-249 Part B). The convergence skips the reopen, records what GitHub shows on the effect row and journals the skip; `merge-settle` answers with the revocation reason and where the issue goes, `--resolve` answers `nothing_to_resolve` with zero writes, and the correction's own candidate carries the issue (fc050768 packet 2) |
| `--resolve` refusals (`resolve_review_not_found`, `resolve_identity_mismatch`, `resolve_github_read_failed`, `resolve_attempt_lease_live`, `resolve_effect_changed_concurrently`) | bad arguments, time, or run it again; each writes nothing |
| a stacked member waiting on a discarded founder (M5) | `aggregate-pr redesignate` (retains members) or `aggregate-pr release` |

## Guards deleted

Answering the 2026-09-20 direction (prefer deleting a check; queue rather
than refuse):

- **`github.py`**: `_claim_existing`'s refusal of an `attempted` row
  (twice); the `405 -> MergeBlocked` branch; the two `MergeAmbiguous`
  raises for a malformed merge response; the `MergeAmbiguous` raise for
  "merged at the expected head while the journal holds a pending
  intent". `MergeAmbiguous` survives only for genuinely ambiguous
  pull-request *discovery*.
- **`reviews.py`**: eleven of the sixteen `RESOLVE_*` refusal codes are
  gone -- `resolve_effect_head_not_reviewed_head` (F1),
  `resolve_closed_unmerged`, `resolve_head_changed`,
  `resolve_merged_at_different_head`, `resolve_base_mismatch`,
  `resolve_repository_mismatch`, `resolve_pull_request_not_found` (F4;
  each is now the same reset, and `merge-settle` classifies the review
  `stale`), `resolve_landing_unproven` (M1: the pre-compare-and-set
  `prove_landed` is deleted -- GitHub's own `merged: true` at the exact
  bound head *is* the truth, and `reconcile_external_merge` already
  proves and repairs the tail), `resolve_ambiguous_pull_request_state`
  (M2: the `"status 404" in str(error)` sniff is gone -- an unreadable
  GitHub is one code), `resolve_review_not_resolvable` and
  `resolve_settlement_not_retryable` (M3: unreachable guards).
- **`_stale_settlement_reason`** (F2, scoped by I1): the
  reviewer-channel thread/generation fence no longer applies to a
  settlement whose merge effect is `attempted` or `completed`. That
  settlement crossed the merge boundary once under the channel that
  approved it; what remains is convergence of one sha-exact,
  head-guarded merge, which must not dead-end because the Reviewer was
  replaced while GitHub was slow. A `pending` row proves the opposite --
  it is what `release()` leaves after a definitive no-merge, and what a
  crash before `mark_attempted` leaves -- so the fence still applies to
  it and no brand-new merge is sent under a replaced Reviewer.
- **`cli.py`** (M4): `--resolve` no longer refuses an identity chain.

## Skipped, and why

- **M5** (`resolve_unknown_in` accepting `pending` with `response=None`):
  the method is unused by the new path and no caller can reach the shape.
  Adding a restriction would be adding a guard, which the direction says
  not to do.
- **M6** (the merged-case tests did not exercise the production
  composition): closed for the acceptance case --
  `tests/integration/test_merge_convergence_daemon.py` runs the real
  `GitHubClient` + journal over the production-shaped flow and asserts
  the `ci_merge_ledger` row. `tests/test_merge_resolve.py` still patches
  `cli._open_merge_flow` for the by-hand command, as every existing
  `merge-reconcile` test does.
- **The `gh` transport is not exercised against a real `gh`.** It is
  unit-tested through an injected runner (`tests/test_gh_merge_transport.
  py`); the suite guard forbids spawning the real binary, and the
  composition test asserts the selection rather than running it. It is
  dormant in production until someone sets `HARNESS_MERGE_TRANSPORT=gh`,
  and unsetting that variable is the one-step fallback. M3 (an old `gh`
  and `--match-head-commit`) and M4 (GraphQL `mergeable: UNKNOWN`) are
  documented in the runbook as things to know before enabling it; the
  default transport has neither.
- **M5, a discarded founder effect releasing only the founder's wake.**
  Not changed: a stacked member's work is still owed, so completing its
  wake would discard it. The members are safe -- `record_inclusion_in`
  requires a `completed` founder effect and `discard_unlanded_in`
  requires `response_json IS NULL`, so no dangling inclusion row is
  reachable -- and `aggregate-pr redesignate` (retaining the members) or
  `aggregate-pr release` moves them. Both are named in the runbook now.
- **M6, the seat driver's 60 s floor.** Documented in the runbook
  ("up to 60 s for a seat-routed project"), not changed: it is the seat
  tick's own retry interval, and the convergence is not urgent work.
- **Aggregate designation is not re-proven here.** The founder case is
  tested at the durable shape it produces (an effect bound to a head that
  is not the review's `reviewed_sha`); the designation itself is proven
  in `tests/test_stacked_candidates.py`.

## Fifth critique (7cc6abe5)

Approvable; three small corrections, all applied:

- **I3 (introduced by the fourth round).** `merge-reconcile --resolve`'s
  no-effect path reopened any `superseded`/`blocked` review whose pull
  request was merged at its head -- including a review that had been
  REJECTED and then superseded, leaving it durably `approved` with no
  settlement. It now also requires a recorded settlement (only an approval
  records one). Test:
  `test_resolve_never_reopens_a_rejected_review_a_human_merged_anyway`
  (fails without the guard; zero writes, zero reads with it).
- **I1.** A 405 "Base branch was modified" clears by itself and is now a
  wait beside "already in progress"; the runbook no longer calls it a 422
  that never changes. Required-status-check refusals stay refusals by
  design (runbook).
- **M1 (reverted by the sixth round -- see below).** A 403 with no message
  was made a wait.
- **I2 (fixed in a follow-up).** Through the dormant opt-in `gh`
  transport every failed merge was a 405 with a message, so a transient
  failure (`HTTP 502: Bad Gateway`) read as permanent. The adapter now
  answers the status `gh` printed (shape above). Only the
  `HTTP <status>` token is read, wherever in the output it appears
  (sixth critique): a connection error `gh` prints without a
  status, in an outage short enough that the read after it succeeds, is
  still a 405 with its message. Tests drive the real `GitHubClient` over
  the adapter for six lease cycles of `HTTP 502` / `HTTP 504` /
  `HTTP 429` / a rate-limit 403 (always a wait), `HTTP 403` / `HTTP 422`
  (blocked on the second merge) and `gh`'s own refusal text (blocked on
  the first). Proved failing first: with `gh_merge_transport.py` at
  45175a53 and the new tests in place, 15 of them fail (every status
  mapping and every client-level wait; the 502 case ends as
  `MergeBlocked ... status 405 via gh` on cycle 0, which is exactly I2)
  and 33 pass. The "no status at all stays a 405" cases, the
  rate-limit 403 and `gh`'s own refusal text pass either way -- they are
  the guard that the unchanged paths stayed unchanged.

## Sixth critique @ 40c16c3f -- applied

- **MAJOR (M1's widening).** The fifth round's M1 moved "a 403 with no
  message" into the ONE class with no end: `permanent` excluded it, so the
  classifier waited on it for ever -- one live merge PUT per lease, the
  settlement `attempted`, the review held `approved` and the Reviewer
  held, with no command able to clear it. A proxy, a WAF or an IP block
  answers every attempt the same way, so that is not a transient. The
  clause `and (response.status != 403 or bool(message))` is deleted
  (`github.py:2461`): a 403 with no message is bounded like every other
  403 -- one wait, then `claim.reclaimed` ends it `blocked`, which a fresh
  verdict supersedes. "Base branch was modified" and "already in progress"
  DO clear by themselves and stay waits (unchanged). Failing first:
  `test_a_403_with_no_message_waits_once_and_is_then_bounded` asserted
  `put_count == 2` and got **13** at 40c16c3f (twelve lease cycles, one
  live merge mutation each).
- **The remaining unbounded waits are visible and clearable** (no new
  verb). `merge-settle` and `merge-reconcile --resolve` both name what the
  wait is waiting for (GitHub's status and message, the effect's bound
  head, the lease expiry); a merge concealed behind the error is recorded
  by `--resolve` or by the daemon; and a wait whose cause never clears is
  ended by the ordinary repair -- a candidate with a NEW head supersedes
  the review and the next settle pass discards the row and releases the
  Reviewer. Written up in `docs/operations/merge-unknown-outcome.md`
  ("Clearing a wait that never ends") and proved by
  `test_a_never_ending_502_wait_is_cleared_by_a_fresh_verdict` (four lease
  cycles of the same 502, four merge PUTs, then a fresh verdict: row gone,
  wake `completed`, no fifth PUT).
- **MAJOR (`gh` status parsing).** `_HTTP_STATUS.match` was anchored at
  byte 0 of the whitespace-collapsed text, so any prefix in real `gh`
  stderr -- `failed to merge pull request: ...`, a `gh: ...  (HTTP 405)`
  suffix form, a warning line printed first -- lost the status and fell
  back to "405 with a message", which the client ends on the FIRST
  attempt: exactly the I2 defect, silently restored. Now `.search`
  (`gh_merge_transport.py:86`, `:170`); the pattern already requires the
  literal `HTTP ` plus a 4xx/5xx token not followed by a digit, so
  `HTTP 5020` and prose still read as 405.
- **MINOR (401 through `gh`).** Not changed: a merge `HTTP 401` through
  the dormant `gh` transport is a bare 401 (an unbounded wait), never the
  named `GitHubAuthFailure` httpx's READ path raises. The note below no
  longer claims the transports are identical for 401.

## Corrections after review (fc050768)

Three Important packets on `48f41d45`, each with the Reviewer's probe
before and after. Merged `origin/main` (`0754931d`) into the lane first.

### Packet 1 -- `--resolve` wrote, then refused, then said there was nothing to resolve

| | |
| --- | --- |
| change | `reviews.py:9808` -- the F3 branch (no effect row, review `superseded`/`blocked`) now calls the fence-exempt `reconcile_external_merge(...)` with the identity chain read from the pull request, instead of `merge_approved`. `reviews.py:893` + `:9825` + `:9925` + `cli.py:5315` -- the result kind is no longer unconditional: `RESOLVED_UNSETTLED` (`merged_not_settled`, exit 1) when GitHub proves the merge and the reconciliation did not settle the review |
| why | that review owns no effect row, so the crossed-boundary exemption inside `_stale_settlement_reason` (INFRA-412's constraint -- **untouched**) cannot apply to it. A Reviewer generation that moved on while GitHub finished the merge made the claim fence answer `stale_settlement` AFTER `_reopen_parked_review_in` had committed in its own transaction: the superseded review was durably re-approved beside the newer candidate's approved review, with a `review.approved` event for a merge nothing recorded. `reconcile_external_merge` proves the landing against git, never merges, and takes the claim without that fence -- exactly what the effect-present tail already does for the same ENDED states |
| tests | `tests/test_merge_resolve.py::test_resolve_after_the_discard_converges_under_a_replaced_reviewer` (the p8 shape) and `::test_resolve_says_merged_not_settled_when_the_claim_is_held_elsewhere`. Seen failing first at `0e8b1ab9~1`: `assert 1 == 0` (the command refused) and `assert 'merged' == 'merged_not_settled'` |
| probe p8 before | `--resolve` code=1 `stale_settlement`, `PROBE p8 zero-write: False`, `p8 approved reviews on the issue: 2 [(review:demo:evt-1, approved), (review:demo:evt-2, approved)]`, then `merge-settle` code=1 and a second `--resolve` `nothing_to_resolve` -- while the pull request was merged |
| probe p8 after | `--resolve` code=0 `resolution: merged`, `review=merged settlement=settled effect=completed wake=completed`, ONE ledger row, `puts=1`; the issue's reviews are `[(review:demo:evt-1, merged), (review:demo:evt-2, approved)]`; `merge-settle` code=0 `merged`; the second `--resolve` replays the same answer. Probe pE: `{'resolution': 'merged', 'state': 'merged'}` where it was `{'resolution': 'merged', 'state': 'stale_settlement'}` |

### Packet 2 -- a `SettlementConflict` escaped the convergence into a latch with no clearing command

| | |
| --- | --- |
| change | `reviews.py:10189` `_reopen_refusal_in` (a pure READ) is consulted before the first write of every reopen: `_reopen_parked_review_in` (`:10286`) returns `False`, `_converge_merge_effect` names the skip in the `merge_effect.resolved` event it already writes (`:10046` `review_reopen_refused`), `_converge_orphaned_effect` journals `settlement.reopen_skipped` (`:10221`), `merge_approved` adds where the issue goes to the answer (`:5535`), and `resolve_unknown_merge` returns `nothing_to_resolve` with zero writes. `reviews.py:5769` -- `resume_pending_merges` also skips any row that still raises `SettlementConflict` (a settlement moved between the selection and the drive), journaling `merge.convergence_skipped` and answering for that row (`_skip_unconvergeable_row`, `:5780`) |
| why | `reopen_failed_in` raises for a settlement stamped `revoked_for_rework:` (INFRA-249 Part B) and nothing caught it, so one row aborted the whole project's sweep -- and it raised AFTER the review row had been flipped to `approved`. Suppressing the raise in place would have left `approved` beside a settlement that can never settle (packet 1's defect in a new place), so the refusal is read first instead. The skipped row is never silent: it is journaled, `merge-settle` names the revocation and the way forward, and the effect row still records what GitHub shows |
| test | `tests/test_merge_convergence.py::test_a_revoked_settlement_never_aborts_the_convergence_sweep` and `::test_a_settlement_that_vanishes_before_the_drive_is_skipped_not_fatal`. Seen failing first at `d5a117ea~1`: both raised `SettlementConflict` out of `resume_pending_merges` |
| probe pA before | `PROBE pA RAISED SettlementConflict: settlement review:demo:evt-1 was revoked for rework and can never be reopened`; after it review=`superseded` settlement=`failed` effect=`attempted`, and `merge-settle code=1` and `--resolve code=1` both answered that bare error |
| probe pA after | `PROBE pA outcomes: ['superseded']` (no raise), effect=`completed` (the merge GitHub shows is recorded), review still `superseded`; `merge-settle code=1` with `reason: 'revoked_for_rework:corr-1; the approval this settlement bound was revoked for rework and can never be reopened, so the review is not reopened ... the correction's own candidate carries the issue'`; `--resolve code=0` `nothing_to_resolve` with that reason and zero writes |

### Packet 3 -- the diagnostic missed the status GitHub actually sends

| | |
| --- | --- |
| change | `github.py:80` `GitHubNotFound` and `github.py:2111` -- a 404 on the pull-request read is typed, with a message that names the status and both readings of it. `reviews.py:10132` -- `_report_github_auth_failure` becomes `_report_github_read_failure` and reports `GitHubAuthFailure` **and** `GitHubNotFound`. Report-only: still a `GitHubError`, still the same bounded wait |
| why | `Jo-Solutions-Engineering/harness` is PRIVATE, and GitHub answers 404 -- not 403 -- to a token that has lost access to a private repository, because it hides the resource's existence from an unauthorized caller. So 404 is the status this runtime actually receives, and it was the one status the new diagnostic did not cover |
| lost access vs a deleted pull request | **They cannot be distinguished from this read**, and that is GitHub's deliberate behaviour: the same 404, with the same body, for a private resource a token may not see and for one that does not exist. A second read (`GET /repos/{owner}/{repo}`) would narrow it -- 200 there with 404 on the pull request means the number is genuinely gone -- but it is not proof either (repository-level access can outlive pull-request-level access on some app installations), and it spends a call on every tick of a wait. Reporting both is still right: neither reading is cleared by any number of timed retries, in both the merge outcome cannot be established, and both need a person. So the message names both and accuses neither, and the error TYPE keeps the ambiguous 404 apart from the unambiguous 401/403 in the journal |
| tests | `tests/test_merge_convergence.py::test_a_404_on_the_pull_request_read_is_reported_once` and `tests/test_github.py::test_get_pull_request_types_a_404_as_a_read_it_cannot_make`. Seen failing first with the 404 raise removed: `assert [] == [{'project_key': 'demo', 'step': 'settlements', 'error': 'GitHubNotFound'}]` and `GitHubError: GitHub pull-request read returned status 404`. `tests/test_github.py::test_get_pull_request_rejects_non_200` now uses a 500 for the generic case |
| probe p5 before / after | three ticks of `deferred, merge_outcome_pending: GitHub pull-request read returned status 404` with `PROBE p5 diagnostics: 0` -> the same three bounded waits, now naming `status 404` and both readings, with `PROBE p5 diagnostics: 1`. Probe pD1: `[404] diagnostics: 0 -> 1`; `[401] 1` and `[502] 0` unchanged |

### What these fixes falsify in the notes and the runbook

- the F3 row above said `merge_approved` records the late landing; it is
  `reconcile_external_merge` now, and the row says so.
- `merge-reconcile --resolve` has a fourth result,
  `merged_not_settled` (exit 1), documented in
  `docs/operations/merge-unknown-outcome.md`.
- that runbook called `merge-settle` and `--resolve` "read-only
  commands". `merge-settle` IS the settle path: past the attempt's lease
  the same call re-sends the head-guarded merge PUT (probe pD2:
  `puts 1->2`). Corrected there.
- that runbook's route 3 claimed a fresh verdict ends "a credential that
  will never be restored". It does not: the discard needs a successful
  pull-request read to prove the attempt unlanded (probe pD1: 404, 401
  and 502 all stay `deferred` after three lease cycles). Route 3 now
  reads "while GitHub can still be read", and names the three read
  statuses that are reported instead.

## Correction 16bd468e

One Important packet on `83a30dab`. Merged `origin/main` (`dbdf917a`)
into the lane first.

### The packet -- a failed proof AFTER the reopen stranded the row

| | |
| --- | --- |
| change | `reviews.py:9858` -- the F3 branch no longer commits `_reopen_parked_review_in` in its own transaction before calling `reconcile_external_merge`. It hands the review over (`reopen_landed=record`), and `reconcile_external_merge` (`:9305`, `:9451`) performs that reopen as the FIRST statement of its own write transaction. `_prove_included_settlement` (`:10415`) takes `pending_reopen` so its read-only proof accepts the review's pre-reopen state, exactly the state the reopen restores |
| why | every check that can refuse -- the GitHub read, the identity checks, the `git fetch` and `prove_landed` -- runs before that transaction opens. So a transient fetch failure or a failed ancestor proof now raises `ReconciliationRequired` with **nothing written**: zero-write by construction, not by rollback. The alternative (catch `ReconciliationRequired` and roll the reopen back) was rejected: `Database.transaction()` is `BEGIN IMMEDIATE` and refuses to nest, so the reopen could not be held open across the reconciliation, and a compensating write after a committed reopen is not zero-write -- it would have to delete the `review.approved` event it had already journaled |
| before | `--resolve` -> exit 1 `merge commit is not reachable from the integration branch`, review left `approved`, settlement `recorded`, **no effect row**, wake `completed`, ledger `[]`. A second `--resolve` -> exit 0 `this review owns no merge effect; nothing to resolve`; `merge-settle` -> exit 1 `stale_settlement`; and BOTH still refused after the proof succeeded again. Only the identity-chain `merge-reconcile` cleared it |
| after | `--resolve` -> exit 1, the same message, and `review=superseded settlement=failed effect=None wake=completed ledger=[]` -- byte-identical whole rows and whole event rows before and after. Run again while it still fails: still zero-write. Once the fetch succeeds, the same `--resolve` -> exit 0 `resolution: merged`, `review=merged settlement=settled effect=completed wake=completed`, ONE ledger row `(e403..., a403...)`, `puts=1`, and the issue's reviews are `[(evt-1, merged), (evt-2, approved)]` |
| tests | `tests/test_merge_resolve.py::test_a_failed_proof_after_the_reopen_writes_nothing_and_resolve_retries` and `::test_a_row_already_stranded_by_the_uncorrected_reopen_is_cleared`. Mutation-proven: with the reopen put back in its own transaction the first test fails on the zero-write oracle (`Differing items: {'reviews': ...} != ...`, `{'merge_settlements': ...}`) |
| probe pF after | `PROBE pF --resolve (proof fails) code=1 ...: review=superseded settlement=failed effect=None wake=completed puts=1 ledger=[]`, `PROBE pF zero-write: True`, reviews `[(evt-1, superseded), (evt-2, approved)]`; the 2nd `--resolve` the same; `merge-settle` exit 1 `superseded` (no `stale_settlement` latch); `--resolve` once the proof is ok -> code 0 `merged`, then `merge-settle` code 0 `externally merged; reconciled reviewed_tree_equivalent`; reviews `[(evt-1, merged), (evt-2, approved)]` |
| probe pF2 after | the stranded state no longer exists to exit from: after the failed `--resolve` the review is still `superseded`, so the identity-chain `merge-reconcile` correctly refuses `a review in state 'superseded' cannot be reconciled as merged`. `--resolve` is the command for that shape, and it completes it |

### Review contract -- `merge-reconcile --resolve`, F3 branch (no effect row)

- **Entry point.** `hermes merge-reconcile --resolve --project --issue
  --event --pr` (`cli.py:1386` / `:5300` -> `ReviewService.resolve_unknown_merge`,
  `reviews.py:9676`), driven end to end in `tests/test_merge_resolve.py`
  over a real migrated SQLite database, the real `ReviewService`,
  settlement ledger and merge-effect journal, and the real `GitHubClient`
  over a stateful fake transport. `hermes merge-settle` is the second
  entry point every test replays against.
- **State change and side effects.** On the F3 branch: one GitHub
  pull-request read, one `git fetch` + landing proof, then ONE write
  transaction that carries the review's reopen (`superseded`/`blocked`
  -> `approved`, its `failed` settlement -> `recorded`, one
  `review.approved` event) together with the reconciliation's own
  review/settlement receipts; the effect row (`record_external`), the CI
  ledger row, the settlement's `merged`/`settled` marks and the Linear
  projection follow it, each idempotent under its deterministic id. The
  wake completes in a final transaction. No merge call is ever made on
  this path (`puts` never increases).
- **Identity and revision checks.** `_require_resolution_identity` on the
  review's durable identity (`review:<project>:<event_id>`, issue, PR);
  the pull request must be `merged` with a merge commit, at exactly
  `record.reviewed_sha`, `record.branch` and the project's integration
  branch; `reconcile_external_merge` then re-checks repository, head,
  merge sha and base, and `prove_landed` proves reachability and the
  reviewed tree against git. The reopen's own compare-and-set is the
  review's state (`_LANDED_REOPEN_STATES`).
- **Retry and recovery.** A failed fetch or proof is zero-write and the
  same command is simply run again (the packet above). A successful
  resolve replays as a no-op from both `--resolve` and `merge-settle`
  (whole-row and whole-event equality). A crash between the
  reconciliation's commit and the wake completion leaves an effect row,
  so the rerun takes the effect-present tail and completes the wake. For
  a row a PRE-correction runtime already stranded (`approved` /
  `recorded` / no effect row), the supported recovery is
  `merge-reconcile` with the explicit identity chain, documented in
  `docs/operations/merge-unknown-outcome.md` and proven by
  `::test_a_row_already_stranded_by_the_uncorrected_reopen_is_cleared`.
- **Refusal behavior.** Zero writes on every refusal of this branch: the
  pull request not merged at the reviewed head (`nothing_to_resolve`), a
  settlement revoked for rework (`nothing_to_resolve`, naming the
  revocation), an unreadable GitHub (`resolve_github_read_failed`), and
  now a failed fetch or landing proof (exit 1 with the proof's message).
- **Cases tested.** Normal success (the proof succeeds on the retry);
  duplicate/replay (the successful resolve replayed from both entry
  points); interrupted external action (the merge landed after the
  attempt was discarded -- the whole F3 shape -- and the proof failing
  between the two writes); follow-on lifecycle transition (`merge-settle`
  after the resolve, and the issue never carrying two approved reviews).
- **Cases skipped.** Competing mutation on this branch specifically: the
  two-connection race is already covered for the effect-present
  compare-and-set (`::test_two_resolvers_race_exactly_one_compare_and_set_wins`
  and the two stale-read tests), and the F3 branch has no effect row to
  race for -- its serialization is the single `BEGIN IMMEDIATE` the
  reopen now shares with the receipts. Stale input beyond the identity
  checks is covered by `::test_bad_arguments_refuse_before_any_github_read`. Critique C1: the window that remains is a failure between that transaction's commit and the effect row's insert (`record_external` runs in its own transaction); it leaves review `approved`, settlement `recorded`, no effect row, and the runbook's identity-chain `merge-reconcile` clears it (proven by `test_a_row_already_stranded_by_the_uncorrected_reopen_is_cleared`). Folding `record_external_in` into the reconciliation transaction (the existing `MergeEffectJournal` shape) is a follow-on issue (C2).

### What this falsifies in the notes and the runbook

- the packet-1 row above said the F3 branch calls
  `reconcile_external_merge` after reopening the review. The reopen is no
  longer a separate transaction: it is performed by that method, inside
  its own.
- `docs/operations/merge-unknown-outcome.md` now states what a failed
  fetch or proof does on this path (nothing), and names the identity-chain
  `merge-reconcile` for a row a pre-correction runtime already stranded.


### Critique (correction 16bd468e) disposition

Artifact: `artifacts/agent-orchestration/infra403-critique-corr-16bd468e-c3fa442e.md`. No Blocker; no code change. C1 (docs claimed the stranded shape unreachable; it is reachable in the post-commit window) fixed in the runbook, this section and the test docstring. C2 (fold `record_external_in` into the transaction) deferred as a follow-on issue -- operator decision, recommended later round. C3 (where the three shas come from; `--submitted-sha` etc. are required without `--resolve`) fixed in the runbook. C4-C8 notes: `work_graph_repair` is a pure function of `events` (oracle complete in effect); the wake-completion crash window on this branch is already closed by the discard; the competing-mutation fence is the in-transaction re-read guard, not the reopen CAS; a revoke between pre-check and transaction answers with the bare `ValueError` text, zero writes; `_LANDED_REOPEN_STATES` matches the reopen CAS exactly and must not be narrowed.

### Merge with main cb7ace3c (INFRA-443/422 landed)

INFRA-443 added `GitHubPullRequestMissing` for the same 404 read this lane types as `GitHubNotFound`. Resolution: `GitHubPullRequestMissing` is now a subclass of `GitHubNotFound`; the read raises the subclass with this lane's message, so the resolve path (`except GitHubNotFound`) and the publication-slot close path (`except GitHubPullRequestMissing`) both see the one read. The convergence diagnostic names the concrete class, so `test_a_404_on_the_pull_request_read_is_reported_once` now expects `GitHubPullRequestMissing`.
