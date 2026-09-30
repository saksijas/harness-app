# INFRA-280: residual same_scope through the shared target composition

Priority first consolidation slice. Scope: `residual_dispositions.py`'s
`same_scope` writer, `issue_targeting.py`'s composed-target primitive,
and the bounded repair for the one live orphaned row this defect
produced.

## The defect

`ResidualDispositionStore._apply_same_scope` (the writer behind
`hermes-orchestrator completion-dispose --disposition same_scope`) is a
SEPARATE code path from `target-issue`, and it minted its own
assignment packet with a bare `LeadAssignments.publish_in` call:

```python
assignment = self._assignments.publish_in(
    connection,
    project_key=project_key,
    issue_id=issue_id,
    cell_id=str(cell["cell_id"]),
    session_id=str(cell["session_id"]),
    profile_alias=str(cell["profile_alias"] or ""),
    instruction_id=f"residual-same-scope:{disposition_id}",
    queue_transition=f"{current_state.value}->{IssueState.IN_DEVELOPMENT.value}",
    instruction_body=brief,
    assignment_kind=PRODUCT_IMPLEMENTATION,
)
```

-- `src/hermes_orchestrator/residual_dispositions.py`, the old
`_apply_same_scope` body (module revision immediately before this
slice). Unlike `issue_targeting.compose_issue_target`, this call never
resolved the seat's bound role package, never opened the development
work claim, and never bound the issue's worktree lease. Every packet it
published carried `package_hash`, `seat_generation`, `worktree_lease_id`
and `work_claim_id` all `NULL` -- durable, but never actionable and
never repairable by the ordinary composition, because that
composition's own orphan repair
(`issue_targeting._same_scope_return_needs_repair`) explicitly refuses
any issue with a live assignment (its condition 2). The live instance:
`lead_assignments` row `91473c0ff7d54f6f89141ec5d82c4dff` --
`instruction_id = "residual-same-scope:19079406fb63441e91f699d01629c9ba"`,
state `acknowledged`, every link column `NULL` -- for issue INFRA-345,
which has an active Fable worktree lease (`12409af555a94fdb907dba7ffe6534c3`,
writer generation 17) and no active development work claim.

## The single writer now

`_apply_same_scope` composes its wake through
`issue_targeting.compose_issue_target_in` -- the **same** shared
composition `target-issue` (`compose_issue_target`) publishes through --
on the SAME connection/transaction as the disposition's own write, so
the composed assignment, its claim, its lease binding, the disposition
row, and the issue's queue transition all commit together or not at
all.

`compose_issue_target` itself is now a thin wrapper: its pre-lock
checks (instruction/project validation, the Linear read, the pre-lock
lease read/validation, the one-time integration fetch), then one call
into `compose_issue_target_in(connection, ...)`, inside its own
`database.transaction()`. `compose_issue_target_in` is the entire
former transactional body, unchanged in behavior for every existing
caller -- one implementation, two entry points (`src/hermes_orchestrator/issue_targeting.py`,
`compose_issue_target` / `compose_issue_target_in`).

Two narrow additions to `compose_issue_target_in` let the residual path
reuse it without forking its logic or its predicates:

- `instruction_id_override` -- when given, the published packet's
  `instruction_id` is this exact string instead of the admitted issue's
  own durable `admitted_issues.instruction_id`. `_apply_same_scope`
  passes `f"{RESIDUAL_SAME_SCOPE_PREFIX}{disposition_id}"` (the same
  `residual-same-scope:<disposition id>` naming the old bare publisher
  used), so the published packet still names the disposition that woke
  it -- and `LeadAssignments.link_residual_in`'s own repair predicate
  still recognizes it.
- `residual_continuation` -- forwarded to `_prove_development_target`.
  A residual same_scope disposition wakes an issue the completion
  barrier already held short of Done (typically
  `post_merge_acceptance`, and sometimes already `in_development`,
  giving the `in_development -> in_development` transition label) --
  never merely `queued`/`blocked`, and not necessarily the OLD-3150
  `in_development`-orphan shape `_same_scope_return_needs_repair`
  recognizes either. `_apply_same_scope`'s own gates (the completion
  barrier / `observe_residuals`, the writer-returned-or-absent check,
  and its own live-cell selection) already authorized the continuation
  before this is reached, so `residual_continuation=True` skips
  re-proving admission/dependency-readiness/lane-occupancy/pending-
  operator-decision (this issue is not entering the lane for the first
  time) and only additionally refuses a `done` issue; the live
  cell/session/profile proof (`_prove_live_development_cell`) still
  runs unconditionally, exactly as for every other caller.

`ResidualDispositionStore` gained four new optional collaborators
(`leases`, `claims`, `git`, `repo_path`, plus `forbidden`/`remote`/
`integration_branch` with the same defaults `compose_issue_target`
uses) -- `None` by default, like the pre-existing `worktrees`/`roles`
collaborators, so every OTHER disposition kind (`new_scope`,
`obsolete`) and every refusal that fires before composition (no
`LeadAssignments`, writer not returned, no live cell, an unauthorized
lane) is unaffected. `_apply_same_scope` refuses `NO_AUTHORIZED_SESSION`
with zero writes, checked immediately before composing, if any of the
four is missing -- there is no partial/legacy publish left to fall back
to. The CLI wires all four from `_open_completion_barrier` (`cli.py`),
reusing the SAME `WorktreeLeases` instance already composed for the
writer-returned check, plus a fresh `WorkClaims`, `WorktreeGit()`, and
the resolved project's `repo_path`/`integration_branch`/forbidden-path
set -- identical to the `target-issue` CLI handler's own wiring.

Nothing about `new_scope`/`obsolete`, the idempotency-fingerprint
replay contract, the writer-returned-or-absent gate, or the
authorized-lane-kind gate changed.

## The bounded repair for the existing partial shape

`target-issue`'s own orphan repair
(`_same_scope_return_needs_repair`) cannot express this shape by
design -- its condition 2 requires **no** live assignment for the
issue, and an orphaned residual packet always is one. Extending that
predicate to admit a live assignment would blur an invariant its own
docstring states explicitly ("never a general door to retargeting
arbitrary in-development work"), so this is a separate, narrower
primitive instead: `issue_targeting.repair_residual_same_scope_link_in`,
reached only through a dedicated CLI command,
`hermes-orchestrator assignment-link-residual`.

It accepts only a live `published`/`acknowledged` assignment whose
`instruction_id` starts with `residual-same-scope:` and whose four link
columns (`package_hash`, `seat_generation`, `worktree_lease_id`,
`work_claim_id`) are **all** `NULL`. On that exact shape, in one
transaction, it:

1. re-proves the issue's own single live worktree lease is attachable
   and `writer_role = 'fable'` (refuses `lease_not_fable` for a
   Sol-owned lease, `no_active_lease` for zero or more than one);
2. snapshots the cell's current bound seat package/generation through
   `package_binding.bound_package_in` (refuses `no_package` /
   `stale_binding`);
3. opens the development work claim, idempotently
   (`WorkClaims.open_in` -- a second call finds the SAME active claim,
   never a duplicate);
4. UPDATEs the exact assignment row in place
   (`LeadAssignments.link_residual_in`) -- `assignment_id`, `state`,
   `acknowledged_at`, `created_at` and `instruction_id` are all
   preserved exactly; only the four link columns and `updated_at`
   change -- and journals `assignment.residual_linked` with the
   before/after link fields.

It never creates or transfers a worktree lease, never manufactures Sol
ownership, and never opens a fresh admission -- only the bounded repair
for this one exact row shape. A row whose links are already fully set
AND match what the repair would bind is a zero-write idempotent success
(`already_linked: true`, no second `WorkClaims.open_in` call, no second
event); one already linked to something ELSE refuses `conflict`. Any
other assignment shape (wrong state, wrong `instruction_id` prefix, a
partially-linked row) refuses `wrong_shape` / `conflict` with zero
writes, before any read of the lease or package. A crash between the
claim opening and the row UPDATE converges on replay: `WorkClaims.
open_in` is itself idempotent, so the replay reuses the SAME claim and
the UPDATE (still matching all-`NULL` links) succeeds exactly once.

### The exact repair command for the live row

```
hermes-orchestrator assignment-link-residual \
  --assignment 91473c0ff7d54f6f89141ec5d82c4dff \
  --session 9d5b58de-0f61-43e3-b4a8-a010bcb30082 \
  --json
```

Predicate this run must satisfy (all read-only, proven before any
write): assignment `91473c0ff7d54f6f89141ec5d82c4dff` is `published` or
`acknowledged`, its `instruction_id` starts with
`residual-same-scope:`, its `session_id` equals
`9d5b58de-0f61-43e3-b4a8-a010bcb30082`, and its four link columns are
all `NULL` (true today). It binds issue INFRA-345's existing active
Fable lease `12409af555a94fdb907dba7ffe6534c3` (generation 17) and the
cell's current bound package -- it never creates a new lease and never
disturbs disposition `19079406fb63441e91f699d01629c9ba`'s own evidence
row. Re-running the same command after a successful repair is a
zero-write, `already_linked: true` no-op.

## Remaining compatibility reader

`residual_dispositions._select_live_cell` and the writer-returned/
authorized-lane gates are unchanged. A caller reading
`lead_assignments` rows published before this slice landed still sees
the legacy `NULL`-linked shape for any UN-repaired historical row
(including `91473c0ff7d54f6f89141ec5d82c4dff` until the command above
runs); `assignment_needs_activation` and `acknowledge_target_in`
already refuse to ACK a lease-less packet as a development target
(`"names no worktree lease"`), so an un-repaired legacy row was never
silently treated as complete -- only never repairable through
`target-issue` either, which this slice fixes.

## Sol correction b5881159

Two gaps found after this slice landed.

### Packet 1: the already-linked replay never re-proved the live seat or the exact active claim

`repair_residual_same_scope_link_in`'s already-linked (`already_linked:
true`) replay branch compared only `package_hash`/`seat_generation`/
`worktree_lease_id` against the cell's live binding -- never the named
cell's own liveness/lane/lease (an inactive or wrong-lane cell, or an
expired profile lease, was never re-checked), and never that
`assignment.work_claim_id` still names the cell's exact ACTIVE
development claim. Closing that claim -- or closing it and opening a
replacement naming the same (issue, cell) tuple -- left all three
compared columns unchanged, so a replay reported `already_linked: true`
success for a claim that was no longer live, contradicting
`compose_issue_target_in`'s and `acknowledge_target_in`'s own exact-claim
predicate (`work_claims.claim_id = ? AND project_key = ? AND issue_id =
? AND cell_id = ? AND role = 'development' AND child_lane = '' AND
state = 'active'`).

The fix: both the fresh-link and the already-linked replay path now
call the shared `_prove_live_development_cell` (project/cell/session,
live development-lane state, active profile lease) before touching a
claim or the row -- refuses `cell_not_live` with zero writes. The
already-linked branch additionally re-proves `work_claim_id` against
the SAME exact active-claim predicate composed-target replay
(`compose_issue_target_in`'s `original_claim` query) and
`acknowledge_target_in` use, before returning `already_linked: true` --
a stale claim refuses `stale_claim` with zero writes rather than being
silently reopened or overwritten. The all-`NULL` first repair (the
shape documented above) and its in-place identity are unchanged.

### Packet 2: the lease-absent same_scope path could create from an unfetched ref

`ResidualDispositionStore.apply_in` (and `_apply_same_scope`) run
entirely on the caller's already-open connection -- they never open
`BEGIN IMMEDIATE` themselves (see "The single writer now" above). When
an issue has no live worktree lease, `_apply_same_scope` still passes
`pre_lease=None` into `compose_issue_target_in`, which then creates the
issue's first lane via `prepare_issue_worktree(..., fetch_integration=
False)` -- correct only because `compose_issue_target` (the wrapper
`target-issue` calls) fetches the integration head itself, OUTSIDE its
own `database.transaction()`, before ever calling the `_in` half.
`completion-dispose` had no equivalent pre-lock fetch, so a lease-absent
`same_scope` continuation could create its first lane from a
stale/unresolved local remote-tracking ref.

The fix mirrors `compose_issue_target`'s own wrapper/`_in` split, at the
one place that can run it: `cli.py`'s `_completion_dispose` handler, the
only caller of `apply_in` that already opens the write transaction
(`ResidualDispositionStore`/`CompletionBarrier` are out of this
correction's ownership and unchanged). Before `with database.
transaction()` opens, when `--disposition same_scope` and the resolved
project's collaborators are wired, `_completion_dispose` reads whether
the issue already has a live lease (`WorktreeLeases.active(project_key)`
filtered to the issue -- the same pre-lock read `compose_issue_target`
itself performs); if none exists, it runs the ONE network step,
`WorktreeGit().fetch(project.repo_path, "origin",
project.integration_branch)`, and refuses closed (exit 1, zero writes --
the transaction never opens) on failure. An existing live lease skips
the fetch entirely -- byte-identical to before. Inside the transaction,
`compose_issue_target_in`'s existing re-proof under lock (`pre_lease is
None and live_lease is not None` -> re-validate the checkout;
`live_lease is None` -> create from the now-freshly-fetched head)
already does the "re-prove the lease state inside the transaction" half
unchanged -- no new parameter was needed there, because the ordering
(fetch, THEN open the transaction) is the same proof
`compose_issue_target`'s own two-entry-point idiom relies on.
