# INFRA-459 candidate notes

## Scope beyond INFRA-505

INFRA-505 (commit `5ed8fbc3`, already merged onto this branch) built the
`[<short id>] <role word>` title scheme and one shared
`cmux_surfaces.seat_workspace_title` used by both the launcher and
prior-seat discovery. Re-reading INFRA-459's three acceptance rows
against that baseline:

- *"The Reviewer seat launch is titled `[SHORT] Reviewer]` in the same
  group"* and *"No harness role vocabulary ... appears in a workspace
  title"* — the title half of both rows is already satisfied by
  `seat_workspace_title`'s `_SEAT_ROLE_TITLE_WORDS` mapping
  (`development` -> `Builder`, `review` -> `Reviewer`, `harness` ->
  `Harness`); nothing here needed a second title scheme. The remaining,
  genuinely new half of both rows is **group membership** — no such
  concept existed anywhere in `cmux.py`/`cmux_surfaces.py` before this
  change (verified: no `group`/`folder`/`workspace-group` token existed
  in the cmux protocol, the CLI adapter, or any project config). This is
  the one operation this candidate adds.
- *"A rotation yields exactly one `[SHORT] Builder]` workspace inside the
  project group; the incumbent's is closed after retirement"* — the
  "closed after retirement" half was, on inspection, **already
  implemented** before this issue, on two paths that both funnel through
  the same `_activate_lead_seat` managed-launch boundary INFRA-505
  extended:
  - `CmuxLeadSeater.ensure` (ordinary rotation): finds the cell's active
    binding is for a different session and calls
    `_retire_rotated_seat`, which closes the exact old workspace by
    UUID and transitions its binding to `closed` *before* the
    replacement is ever created (`cmux_surfaces.py:5517`). One workspace
    is live at a time; there is no sibling window.
  - `CmuxLeadSeater.stage`/`lead_rotation.LeadRotation` (INFRA-302
    visible takeover, `commit_transfer=True`): stages the replacement
    beside the still-active incumbent, and only after `cells.rotate`
    commits the transfer does `close_retired` close the incumbent's
    workspace and mark its binding closed (`lead_rotation.py:2361`,
    `cmux_surfaces.py:5223`).

  Existing tests already exercise both paths through their real entry
  points (`test_seater_retires_the_old_seat_on_session_rotation`,
  `test_uncertain_rotation_close_holds_the_seat_residual`, and the
  `commit_transfer`/visible-takeover suite in `test_lead_rotation.py`).
  No new retirement machinery was added — doing so would have
  duplicated a working, already-reviewed mechanism. The one thing this
  candidate verifies (by extending
  `test_seater_retires_the_old_seat_on_session_rotation`, see below) is
  that the *replacement* workspace created by that same rotation also
  joins the project group, so "exactly one workspace, inside the
  group" holds end to end.

  The 2026-09-22 operator comment on the issue ("the incumbent is never
  retired... an IDLE incumbent... stays alive indefinitely") describes a
  *different* seat: one discovered after a database reset by
  `builder_seats.PriorBuilderSeats` (no binding row survives a reset, so
  neither retirement path above ever runs), retired by hand via
  `builder-seat-retire`. That tool, and the comment's second item (the
  channel-trust gate not seeing the replacement's dialog), touch surface
  bindings and trust anchors, which the issue's boundary explicitly
  places out of scope for this candidate.

## New operation: project-group placement

Revised after the coordinator's live, read-only characterization of the
real cmux CLI (`cmux workspace-group list --json` / `cmux workspace-group
add --group <group> --workspace <ws>`): `add` documents no proof that a
bare group NAME is accepted (`new-workspace --group` documents accepting
an `id|ref`, and `workspace-group add` was never independently proven to
accept a name either), so placement is now a two-step, name-to-ref
resolution followed by an idempotent add — never a single call keyed by
`project_key` directly.

- **Entry point.** `cmux_surfaces._activate_lead_seat`, the one managed
  launch boundary — reached via `CmuxLeadSeater.ensure`/`stage` (fresh
  Builder/Reviewer/Harness launches and in-place rotation) and via
  `CmuxSurfaceReconciler`'s restart-recovery launch (`replace`). It
  delegates the whole operation to the new `cmux_surfaces
  ._join_project_group(port, workspace_uuid=ref.workspace_uuid,
  project_key=project_key)` helper, unconditionally (no `suppress`
  wrapper needed at the call site — the helper never raises).
- **State change and side effects.**
  1. `port.workspace_groups()` — `cmux workspace-group list --json`,
     parsed into `CmuxWorkspaceGroup(name, ref, anchor_workspace_ref,
     member_workspace_refs)` records. Every field but the top-level
     `groups` array is read as an opaque identity string — never
     parsed, reformatted, or assumed to be a UUID or a short numeric ref
     — so this is correct regardless of which shape cmux emits under
     this adapter's own `--id-format uuids`.
  2. The group whose `name` **exactly** equals `project_key` is
     resolved (never a prefix/substring match). `project_key` (e.g.
     `agent-orchestration`, `pr2-reboot`) is the project's own cmux
     folder name — the same identity the issue's screenshot shows as
     the folder, distinct from the bracketed `short_id` the title
     carries — so no second per-project config key was needed.
  3. If `workspace_uuid` is already in that group's
     `member_workspace_refs`, nothing further happens (idempotent
     short-circuit — see replay below).
  4. Otherwise, `port.add_workspace_to_group(workspace_uuid,
     group.ref)` — the resolved **ref**, never the name.
  No new durable row anywhere: group membership, like the title, is
  fully reconstructible from `project_key` (by way of a fresh listing)
  at any time, so there is nothing to persist.
- **Identity checks.** The group is matched by exact `name` equality;
  the add (when it happens) addresses the exact `ref.workspace_uuid`
  this same call just durably bound, joining the exact resolved
  `group.ref` — never a name, never "the group that happens to be
  first."
- **Replay / crash recovery.** The whole operation runs strictly after
  the seat binding is durably active (same position as the cosmetic
  rename beside it). A crash or failure at ANY step — the listing call,
  name resolution finding nothing, or the add itself — leaves the
  binding durably active regardless; the workspace is simply left
  ungrouped (or partially grouped) until a later pass or an operator
  catches up, never a durable-state defect, never retried by this call.
  If a prior pass already ran `add` successfully but crashed before
  this call returned (or cmux placed the workspace in its group by some
  other means), the NEXT pass's listing shows the workspace already a
  member and skips `add` entirely — step 3 above is exactly this
  replay's idempotent short-circuit, proven by
  `test_a_workspace_already_in_its_group_is_never_added_again`.
- **Refusal behavior.** Never refuses or blocks the launch. Every
  failure mode — listing failure, no matching group (this candidate
  never creates or deletes one), or a failed add — is instead recorded
  as a visible, non-fatal marker: `port.set_status(workspace_uuid,
  "cmux_group", <reason>)`, the same `set-status` primitive this
  codebase already uses elsewhere for operator-visible, non-durable
  workspace state (e.g. `CmuxWakePublisher._publish`'s `"wake"` status).
  `<reason>` is one of `"list_failed"`, `"not_found:<project_key>"`, or
  `"add_failed"` — itself best-effort (`suppress(CmuxError)`), so a
  failure to even set the marker still never blocks the launch.

### Applicable review-contract cases

| Case | Covered by |
| --- | --- |
| Normal success | `test_a_fresh_seat_carries_the_operator_naming_scheme_title` (Builder + Reviewer, same resolved group ref), `test_stale_lead_surface_is_replaced_with_exact_identity` (restart-recovery replacement) |
| Interrupted external action (rotation replaces in place) | `test_seater_retires_the_old_seat_on_session_rotation`, extended to assert both the closed-and-retired incumbent and the grouped replacement |
| Duplicate or replay (idempotent membership) | `test_a_workspace_already_in_its_group_is_never_added_again` |
| Refusal behavior / never blocks — add fails | `test_a_refused_group_add_never_blocks_the_launch` |
| Refusal behavior / never blocks — no matching group | `test_no_matching_group_never_blocks_the_launch` |
| Refusal behavior / never blocks — listing fails | `test_a_failed_group_listing_never_blocks_the_launch` |
| Wire-shape parsing (real listing response) | `test_workspace_groups_parses_the_coordinators_live_json_shape`, `test_workspace_groups_fails_closed_on_a_malformed_response` (`tests/test_cmux.py`) |
| Stale input, competing mutation | Not applicable — no revision/compare-and-set exists at this step, only a listing read followed by a conditional, idempotent add |

## Caveat: CLI shape

Per instructions this candidate never calls the real cmux. The
coordinator DID check the real CLI read-only and reported back:
`cmux workspace-group add --group <group> --workspace <ws>` exists, and
`cmux workspace-group list --json` returns exactly the shape
`test_workspace_groups_parses_the_coordinators_live_json_shape` uses as
its fixture (verbatim, `groups[].{name,ref,anchor_workspace_ref,
member_workspace_refs}` plus a top-level `window_ref`). That flag shape
and that JSON shape are now the verified basis for the adapter, not a
guess.

What remains unverified (the coordinator's own caveat, carried
forward): `add`'s `--group` value is passed as the group's `ref`
(resolved from the `list` response), never a bare name — `new-workspace
--group` documents accepting an `id|ref` but never proves a NAME is
accepted, and `workspace-group add` itself was not independently
checked against a name. If the real CLI turns out to also accept a name
directly, `_join_project_group`'s resolve-then-add shape still works
unchanged (it would just always find a match); if `add` requires
something `list --json` does not expose as `ref` verbatim, only
`cmux_surfaces._join_project_group` and `CmuxCliAdapter
.add_workspace_to_group` need to change — the protocol methods, the
allowlist entry, and every launch-path caller are shape-agnostic.

## Files touched

- `src/hermes_orchestrator/cmux.py` — `CmuxWorkspaceGroup`,
  `CmuxControlPort.workspace_groups`/`add_workspace_to_group`,
  `CmuxCliAdapter` implementations, `_ALLOWED_COMMANDS` entry.
- `src/hermes_orchestrator/cmux_surfaces.py` — new `_join_project_group`
  helper, called unconditionally from `_activate_lead_seat`.
- `tests/test_cmux.py`, `tests/test_cmux_surfaces.py`,
  `tests/test_runtime.py`, `tests/test_seat_pid_association.py` — fake
  port updates (`workspace_groups`, a mutating `add_workspace_to_group`
  fake that mirrors real group-membership semantics in
  `tests/test_cmux_surfaces.py`) plus new/extended tests (see table
  above).
