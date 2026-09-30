# INFRA-458: lead rotation must resolve the live assignment past submitted lanes

## Outcome

A lead rotation's first-turn permit correction (`prepare_takeover`'s
already-acknowledged branch, the exact path `rotate-lead` drives)
resolves "the cell's live assignment" to the assignment for the issue
the incumbent's current work claim actually names — never simply the
newest `lead_assignments` row across every issue the cell has ever
touched. A Builder that has submitted several candidates in a row, or
whose older lanes closed by hand-merge/cancel, can still be rotated:
rotation never refuses because a *finished* lane happens to be newer,
by timestamp, than the one lane still actually open.

## The defect (live evidence 2026-09-22, cell fcf9f909)

`ProjectCellService._correct_or_renew_permit` picked the newest
non-superseded `lead_assignments` row by `(updated_at, rowid)` alone,
across every issue the cell had ever been assigned, and required its
bound worktree lease to be exactly the one lease `_rotation_lease` can
ever return (this cell's own live, `'fable'`-written lease for the
issue its current work *claim* names). `_rotation_lease` is correct —
it never re-resolves a Reviewer-owned lease — but "newest row across
every issue" is not "live assignment": a row stays
`published`/`acknowledged` long after its issue stops being this
cell's open work (candidate submitted and lease transferred to the
Reviewer; issue closed by hand and lease reclaimed), so a finished
lane sat newer than the one lane (INFRA-442) still actually open. The
permit correction demanded `_rotation_lease` reproduce the newest,
finished lane's lease and refused when it (correctly) couldn't:

> permit d8d24607… is missing worktree lease evidence and the durable
> lease '3b3f5c24…' the cell's live assignment binds could not be
> re-resolved as this cell's own live, unleased-elsewhere, fable-written
> worktree lease; nothing corrected

Hand repair filled the permit's evidence from INFRA-442's still-`fable`
lease and reran `rotate-lead`.

## Revision history on this candidate

The first pass fixed the literal incident shape (several Reviewer-owned
lanes newer than a live one) with a `writer_role`/lease-`state`
heuristic in the assignment-selection query itself: skip a candidate
row only when its bound lease positively resolves as live and
Reviewer-owned (`writer_role = 'sol'`, not `'reclaimed'`). A pre-submit
critique (round 1, on commit c95c383f) found this heuristic reachable
by two distinct misfires, both because it still searched across every
issue the cell had ever touched rather than anchoring to the one issue
that is actually live:

1. **Reclaimed-lease-newer.** An unrelated, older issue closed by hand
   (merge or cancel) has its lease reclaimed by
   `WorktreeLeases.reclaim_completed` regardless of the assignment
   row's own state (`~worktrees.py:4757`); `retire_terminal_in` only
   runs after merge settlement, so the `lead_assignments` row itself
   stays non-superseded. That lease's `writer_role` is still `'fable'`
   (reclaim never transfers writer role) — the heuristic's `NOT EXISTS
   (... writer_role = 'sol' ...)` never skips it — so if that row is
   newer than the cell's actual live assignment, it gets picked,
   mismatches `_rotation_lease`, and refuses exactly the rotation
   INFRA-458 exists to unblock.
2. **Lease-less-newer.** With three assignments ordered live `L`
   (`'fable'`) oldest, lease-less `N` (a different issue, published
   with no lease at all) middle, and a submitted lane newest: the
   heuristic skips the submitted lane (Reviewer-owned) but not `N` (no
   lease to positively identify as Reviewer-owned), picks `N` as
   "newest unskipped", finds no lease id, and returns with no evidence
   — even though `L`'s lease is perfectly live and `_rotation_lease`
   would resolve it. The correction is silently skipped.

**Fix (round 2, this candidate):** stop reasoning about lease state in
the selection query at all. Anchor the query on
`self._claims.current_for_cell(cell_id, role=lane_role)` — the exact
resolver `_rotation_lease` (`~cells.py:2246`) and first-turn permit
issuance (`~cells.py:3569`) already use to answer "which issue is this
cell's actual current work" — and add `AND la.issue_id = ?` with the
claim's `issue_id`. No current claim at all returns immediately (no
evidence required), mirroring `_rotation_lease`'s own `claim is None`
case. The `writer_role`/lease-`state` heuristic is gone entirely: the
claim is the one durable fact that already distinguishes "still open"
from "finished," for every way a lane can finish, so no enumeration of
finish-shapes is needed.

## Search for an existing pattern (review-contract §5)

- **A "which issue is my current work" resolver.** Found exactly one:
  `self._claims.current_for_cell` (`WorkClaims.current_for_cell`),
  already the anchor for `_rotation_lease` and for first-turn permit
  issuance's own `current_claim` lookup. **Reused directly** — this
  correction path now asks the identical question those two call sites
  already ask, rather than inventing a second "which issue is live"
  computation from `lead_assignments` timestamps.
- **A "which lease is mine" resolver.** Found exactly one:
  `ProjectCellService._rotation_lease` (reads `worktree_leases.active`
  for the claim's issue, filtered to `writer_role == 'fable'`).
  Untouched by this revision — the downstream identity proof against
  it (lease id, issue id, project key) is exactly what it was before
  either round of this fix.
- **A "skip a finished lane" predicate.** Round 1 added one
  (`writer_role = 'sol' AND state != 'reclaimed'`); round 2 **deletes
  it** rather than extending it to also cover the reclaim-on-close
  shape — per review-contract §5's own preference for the correction
  that deletes a check over the one that adds another, once an
  existing identity resolver (the claim) already answers the question
  more directly and without needing to enumerate every finish-shape.
- **No new table, column, state, or poll/retry loop, either round.**
  The fix is entirely inside the one existing `SELECT` in
  `_correct_or_renew_permit`, now filtered by the claim's `issue_id`
  instead of a lease-state predicate; nothing else in `cells.py` or the
  schema changed.

## Per-operation statement (review-contract §1)

### `ProjectCellService._correct_or_renew_permit` — assignment-selection query only

- **Entry point.** `prepare_takeover`'s already-acknowledged branch
  (called from `rotate-lead`'s real `ProjectCellService` composition),
  right before `_renew_or_retire_expired_permit` — unchanged call site,
  unchanged surrounding control flow.
- **State change.** Unchanged shape: on a proven match, one transaction
  revokes the evidence-less permit and inserts its correction, exactly
  as before. The only change is which `lead_assignments` row the
  method reads to find `assignment_lease_id`/`issue_id`/`project_key`
  to prove against `_rotation_lease`'s own independent resolution.
- **Identity / revision checks.** `self._claims.current_for_cell`
  names the cell's current issue first; the query then selects the
  newest non-superseded assignment row **for that issue alone** —
  never a different, merely-newer-by-timestamp issue. No current claim
  at all is treated exactly like `_rotation_lease`'s own `claim is
  None` case: return, no evidence required. This is deliberately not a
  heuristic over lease state: an assignment for the claim's issue that
  names no lease, or whose recorded lease no longer resolves to
  anything live and `'fable'` (reclaimed, transferred, or a
  corrupted/dangling reference), still reaches the pre-existing
  identity proof against `_rotation_lease` below and refuses exactly as
  before — including when the claim's OWN issue's own lease has since
  been submitted mid-rotation (narrow window between candidate
  submission and the claim actually closing): the claim being open is
  not itself proof of a re-resolvable lease.
- **Retry / recovery.** Unchanged: idempotent on a permit that already
  carries lease evidence (returns immediately); a second
  `prepare_takeover` call is a no-op once corrected.
- **Refusal behavior.** Unchanged shape and unchanged message: the
  final comparison against `_rotation_lease`'s independent resolution
  (lease id, issue id, project key, all three) still raises
  `RotationBlocked` with zero writes on any mismatch — including a
  resolvable-but-wrong lease, an unresolvable/reclaimed one, or a
  since-submitted one, for the claim's own issue. "No assignment for
  the claim's issue names a lease at all" or "no current claim" is the
  pre-existing no-lease shape: no worktree evidence is required, not a
  refusal.

## Applicable cases (review-contract §2)

| Case | Covered by |
| --- | --- |
| Normal success, single live assignment (pre-existing, unchanged) | `test_prepare_takeover_corrects_a_permit_missing_lease_evidence`, `test_prepare_takeover_corrects_an_expired_permit_missing_lease_evidence` |
| Normal success past submitted lanes (the incident shape) | `test_prepare_takeover_resolves_live_assignment_past_submitted_lanes` — reproduces the live shape (8 non-superseded assignments across issues, 7 with a lease already transferred to `'sol'` and strictly newer by `updated_at`, 1 still `'fable'` for the cell's current claim); the corrected permit binds exactly the still-`fable` lease |
| Critique misfire 1: reclaimed-lease-newer lane | `test_prepare_takeover_resolves_live_assignment_past_a_reclaimed_newer_lane` — an unrelated issue's lease is reclaimed (still `writer_role='fable'`) and its assignment row published after the current issue's own, proven to be the bare-newest row; the claim-anchored query never considers it and resolves the live lease regardless |
| Critique misfire 2: lease-less-newer lane between live and submitted | `test_prepare_takeover_resolves_live_assignment_past_a_lease_less_newer_lane` — reproduces the exact `L (fable) < lease-less N (other issue) < submitted (yet another issue)` ordering; asserts that ordering, then asserts the correction still resolves `L` |
| No live claim at all (documented no-lease path, new door) | `test_prepare_takeover_needs_no_evidence_with_no_current_claim` — the cell's work claim is closed before rotation; `prepare_takeover` succeeds, the permit is left with zero lease evidence, and the permit table gains no new row |
| The claim's own issue's lease is submitted mid-rotation (regression guard on round 2 itself) | `test_prepare_takeover_refuses_when_the_current_issues_lease_is_submitted` — the claim stays open but its assignment's recorded lease is now Reviewer-owned; still refuses typed with zero writes, proving claim-anchoring is not a license to accept any lease the claim's issue happens to name |
| Stale/unresolvable lease still refuses (regression guard) | Pre-existing `test_prepare_takeover_refuses_correction_when_assignment_binds_other_lease` (dangling `worktree_lease_id`) and `test_prepare_takeover_refuses_correction_when_the_lease_is_unresolvable` (lease reclaimed out from under the cell) — both re-run unmodified and still refuse typed with zero writes |
| Competing mutation / wrong project-issue identity (pre-existing) | `test_prepare_takeover_refuses_correction_when_assignment_binds_other_lease` already covers "the recorded lease is not the one `_rotation_lease` re-resolves"; untouched by this fix |

**Skipped, and why:** a live two-connection race transferring a lease
to the Reviewer mid-correction is not independently modeled — the
existing "unresolvable"/"other lease"/"submitted mid-rotation" tests
already prove the downstream identity comparison (not this query) is
what catches a lease that changed out from under the read, and that
comparison is unchanged by either round of this fix.

## Boundary held

- No new table, column, or state; `lead_assignments.state` still has
  only `published`/`acknowledged`/`superseded` — "which issue is live"
  is read from the work claim, never from a new column on the
  assignment row.
- `_rotation_lease` itself, `rotation_cwd`, and first-turn permit
  issuance (`prepare_takeover`'s not-yet-acknowledged branch) are
  untouched — the defect was isolated to the correction path's own
  assignment-selection query, both rounds.
- INFRA-457's `request_rotation`/session-bound CAS/rotation-kind
  derivation is untouched; this candidate builds on it without
  re-implementing any part of it.

## Verification

- `uv run ruff check src/hermes_orchestrator/cells.py tests/test_cells.py`: clean.
- `pytest tests/test_cells.py -k "correct_or_renew_permit or resolves_live_assignment or refuses_when_the_current_issues_lease_is_submitted or needs_no_evidence_with_no_current_claim or refuses_correction"`: 7 passed (2 pre-existing regression guards + 5 INFRA-458 tests).
- `pytest tests/test_cells.py`: 282 passed (full file, confirms no regression elsewhere in the cell service).
- `pytest tests/test_lead_rotation.py tests/test_worktrees.py`: 389 passed (rotation state machine and worktree-lease writer-transfer coverage, both directly adjacent to this change).
