# INFRA-520 candidate notes: sol_task_* / sol_replacement tables and event types

INFRA-400 slice 6 (parent INFRA-514). Scope: the `sol_task_*` /
`sol_replacement` tables and `sol_task*` event types named in
docs/infra-400-diagnosis.md section 1.6 and slice-plan row 6. State A
only: new rows still use the OLD (model-named) spelling; every reader
accepts both spellings; no existing row or event is rewritten.

This candidate does not edit docs/infra-400-diagnosis.md (per the
coordinator: every slice editing that file collides with the sibling
slices' PRs; INFRA-517 already took a correction for it). Everything
that would have gone there is recorded here instead.

## Tables: no migration (state A keeps the existing names)

Three tables carry `sol_task`/`sol_replacement` in their name:

- `sol_task_reconciliations` (migration 0087) -- actively read/written
  by `sol_task_reconcile.py`.
- `sol_task_retirements` (migrations 0086/0087) -- actively
  read/written by `sol_task_reconcile.py`, `project_decommission.py`,
  `codex_merger.py`.
- `unavailable_sol_replacements` (migration 0094) -- carried for
  schema-lineage compatibility only. Its own migration file says so
  explicitly: "No accepted runtime code reads or writes this table."
  Confirmed live: `grep -rn unavailable_sol_replacements src/` finds
  only the migration itself.

Renaming a table is a migration, and SQLite has no `ALTER TABLE ...
RENAME` compatibility shim that lets old and new names co-exist for
free reads/writes without either a rebuild or a view. Nothing in this
slice's scope needs a second name for these tables: every reader
already reaches them through the SQL string literal `sol_task_
reconciliations`/`sol_task_retirements`, and nothing outside this
slice needs to address them as `reviewer_task_*` yet (no cross-slice
dependency was found). Per the slice-6 plan text ("The tables stay as
they are ... alternatively create views"), a compatibility view was
considered and rejected: a view earns its keep only when some reader
needs the NEW name before the flip, and none does here, so adding one
now would be an unused mechanism with no reader driving it -- exactly
the kind of speculative addition the review contract asks the Merger
to flag. **Decision: no migration in this slice.** The table rename
(with a view alias or a rebuild + copy, matching whichever the other
tables in this program pick) is deferred to the flip (state B), same
as slice 5's project_teams rebuild is deferred to ITS state B.

`unavailable_sol_replacements` is left completely untouched: it has no
runtime reader to make dual-spelling-safe, and its own migration file
already documents why it exists and why it's inert.

## Event/aggregate types: the canonicalizing helper

Every `sol_task*`/`sol_task_reconcile*` event type and aggregate type,
plus the `ExternalClose.kind` discriminator a project decommission
mints for a Sol/reviewer task retirement (diagnosis section 1.6 names
this exact receipt field and its four match sites), now goes through
one owner module: `src/hermes_orchestrator/events.py`. This mirrors
the existing `CURSOR_LIFETIME_SECONDS` pattern in that same file --
"core, imported by both, neither of which may import the other" --
because the three consumer modules (`sol_task_reconcile.py`,
`project_decommission.py`, `task_evidence.py`) must not import each
other (project_decommission.py already avoids importing project_teams
by design, per its own comment at the top of the file, to prevent a
cycle with the modules that import project_decommission.py).

`events.py` adds, in the proven "canonical / legacy-alias / minted"
shape already used by `manifests.py`'s `MINTED_WAKE_STATUSES` /
`canonical_wake_status` / `minted_wake_status` and
`project_team_names.py`'s `MINTED_BOUND_STATES`:

- Nine CANONICAL (role-named) constants that never change:
  `REVIEWER_TASK_RECONCILE_COMPLETED_EVENT`,
  `REVIEWER_TASK_RECONCILE_REFUSED_EVENT`,
  `REVIEWER_TASK_RECONCILE_RETRY_PENDING_EVENT`,
  `REVIEWER_TASK_RETIRED_EVENT`, `REVIEWER_TASK_RETIREMENT_INTENDED_
  EVENT`, `REVIEWER_TASK_RETIRE_REFUSED_EVENT`, `REVIEWER_TASK_
  RECONCILE_AGGREGATE`, `REVIEWER_TASK_AGGREGATE`, `REVIEWER_TASK_
  RETIREMENT_AGGREGATE` -- plus `REVIEWER_TASK_EXTERNAL_CLOSE_KIND`
  for the sibling `ExternalClose.kind` identifier (see below).
- The matching nine `SOL_TASK_*` LEGACY constants (unchanged from
  before this rewrite), plus `SOL_TASK_EXTERNAL_CLOSE_KIND`.
- `REVIEWER_TASK_EVENT_ALIASES` / `REVIEWER_TASK_AGGREGATE_ALIASES` /
  `REVIEWER_TASK_EXTERNAL_CLOSE_KIND_ALIASES`: legacy -> canonical, one
  fixed row per identifier, forever (a pre-INFRA-520 row is permanent
  history; these tables never change).
- `canonical_reviewer_task_event(event_type)` /
  `canonical_reviewer_task_aggregate(aggregate_type)` /
  `canonical_reviewer_task_external_close_kind(kind)`: map EITHER
  spelling to the CANONICAL (role-named) one; any unrelated value
  passes through unchanged. Every reader compares through these
  instead of the raw string. `is_reviewer_task_external_close_kind
  (kind)` is the boolean convenience built on the third one.
- `MINTED_REVIEWER_TASK_EVENTS` / `MINTED_REVIEWER_TASK_AGGREGATES` /
  `MINTED_REVIEWER_TASK_EXTERNAL_CLOSE_KINDS`: canonical -> the
  spelling a FRESH row is written with. State A (as shipped, this
  candidate): every value is the legacy spelling. State B flips ONLY
  these three tables' values to the canonical spelling -- nothing else
  in `events.py`, and nothing in any other file, needs to change.
  `minted_reviewer_task_event(event_type)` /
  `minted_reviewer_task_aggregate(aggregate_type)` /
  `minted_reviewer_task_external_close_kind()`: the writer helpers
  built on these tables. Every writer calls one of these instead of a
  raw literal or a module-level alias computed once at import time (an
  import-time-baked alias cannot be exercised by a test that flips the
  MINTED table at runtime -- see "Rollback" below).

An earlier draft of this design keyed the alias/canonical tables on
the `SOL_TASK_*` (legacy) constants and claimed "the flip changes the
constants' right-hand sides" -- that shape is backwards: it makes
`canonical_*` resolve to the value that is *about* to stop being
written, which means a state-B binary would stop recognizing every
row minted before the flip. The shape above avoids that by keeping the
ALIASES tables and the CANONICAL constants completely fixed, and
concentrating the ONLY thing state B changes in the three `MINTED_*`
tables -- the same design `manifests.py` and `project_team_names.py`
already use for their own two-phase renames.

The `ExternalClose.kind` field (persisted in `project_decommissions.
external_json`, compared at every `is_reviewer_task_external_close_
kind` call site) is a sibling table right next to the event/aggregate
ones in `events.py`, not a separate mechanism in
`project_decommission.py` -- an earlier draft had a standalone
`_SOL_TASK_EXTERNAL_CLOSE_KINDS` tuple and an `is_sol_task_external_
close` function local to `project_decommission.py`; both are gone,
replaced by the same canonical/legacy/minted shape as the event types.
`project_decommission.py` still exposes `SOL_TASK_EXTERNAL_CLOSE_KIND`
/ `REVIEWER_TASK_EXTERNAL_CLOSE_KIND` under their existing names (now
imported from `events.py`, not redefined) since `codex_merger.py` /
`project_teams.py` already import them from this module for their
pre-close fence consult. `external_fence_target()`'s prefix table maps
both kind spellings to the same `sol_thread:` resource prefix (an
unrelated identifier out of this slice's scope -- see diagnosis
section 1.5, `project_teams.sol_thread_id` -- so it is deliberately
NOT renamed here) through `is_reviewer_task_external_close_kind`,
never a raw literal comparison, so the fence still serializes against
the correct resource regardless of which kind spelling a reader
passes, in both rollout states.

## Readers enumerated (`grep sol_task`, `grep sol_replacement`)

Every `sol_task`/`sol_replacement` hit in `src/hermes_orchestrator/`:

| Site | What it is | Change |
| --- | --- | --- |
| `sol_task_reconcile.py`:554/564/602/612/667/677 (event_type/aggregate_type on `sol_task.retired`/`sol_task.retire_refused`) | Writer | Routed through the minted constants |
| `sol_task_reconcile.py`:1250/1251/1279/1280/1297/1298 (`sol_task_reconcile.*` event_type/aggregate_type) | Writer | Routed through the minted constants |
| `project_decommission.py` retirement-intent event write | Writer | Calls `minted_reviewer_task_event(REVIEWER_TASK_RETIREMENT_INTENDED_EVENT)` directly at the write site (no module-level alias -- see "Rollback" below) |
| `project_decommission.py`:~980 `aggregate_type="sol_task_retirement"` | Writer | `minted_reviewer_task_aggregate(REVIEWER_TASK_RETIREMENT_AGGREGATE)` |
| `project_decommission.py` `ExternalClose("sol_task", ...)` (retirement mint) | Writer | `minted_reviewer_task_external_close_kind()` |
| `project_decommission.py` `ExternalClose.kind: Literal[...]` | Type declaration | Widened to include `"reviewer_task"` |
| `project_decommission.py` `external_fence_target()` | Reader (prefix lookup) | `is_reviewer_task_external_close_kind(kind)`; both spellings map to `sol_thread` |
| `project_decommission.py` `_reprove_external_ownership` (`item.kind == "sol_task"`) | Reader | `is_reviewer_task_external_close_kind(item.kind)` |
| `project_decommission.py` `_apply_resource_transition` (`item.kind == "sol_task"`) | Reader | `is_reviewer_task_external_close_kind(item.kind)` |
| `project_decommission.py` `_probe_reconciled`-equivalent (dead-owner probe, `item.kind == "sol_task"`) | Reader | `is_reviewer_task_external_close_kind(item.kind)` |
| `project_decommission.py` takeover/settle loop (`current.kind == "sol_task"`) | Reader | `is_reviewer_task_external_close_kind(current.kind)` |
| `project_decommission.py` `_find_external_item` (`item.kind == kind`) | Internal identity match, always seeded from an already-loaded item in the SAME replay -- never a fresh literal | No change (not a spelling comparison) |
| `project_teams.py`:1334 `refuse_if_external_close_pending(..., kind="sol_task", ...)` | Reader (fence consult before `bind_sol`/`replace_sol`/rotation) | `kind=SOL_TASK_EXTERNAL_CLOSE_KIND` |
| `codex_merger.py`:3198 `refuse_if_external_close_pending(..., kind="sol_task", ...)` | Reader (fence consult before adopting a thread) | `kind=SOL_TASK_EXTERNAL_CLOSE_KIND` |
| `task_evidence.py` `REFUSAL_EVENT_TYPES`/`WAIT_EVENT_TYPES` (`sol_task_reconcile.refused`/`.retry_pending`) | Reader (dashboard/history allowlist) | Literals replaced by the imported constants; `_refusal_event`/`_attention_event` canonicalize the row's `event_type` before the membership check |
| `sol_task_reconcile.py`/`project_decommission.py`/`codex_merger.py`/`cli.py` SQL table names (`sol_task_reconciliations`, `sol_task_retirements`) | Table access | Unchanged (no table rename, see above) |
| `codex_merger.py` `canonical_sol_task_name`/`SOL_TASK_NAME_PREFIXES`/`sol_task_project` | External Codex task **display name** construction (`"Reviewer: <project>"`/`"Merger: <project>"`) | Out of scope: the persisted values are already role-named; only the Python identifiers carry "sol_task", which is display/naming, not a durable identifier (section 0) |
| `merge_flow.py`/`reviewer_channel_store.py` `discover_existing_sol_tasks` | Python method name, no persisted value | Out of scope (later slice, if any) |
| `cli.py` `sol-task-reconcile`/`sol-task-retire` subcommands, `_sol_task_command` | External CLI verb (operator/runbook contract) | Out of scope for this slice (tables + event types only; renaming an operator-facing CLI verb is a separate, larger-blast-radius change) |

Modules checked and confirmed to have NO `sol_task`/`sol_replacement`
reference at all: `dashboard_sources.py`, `baseline_scorecard.py`,
`system_winddown.py`, `reconcile.py`.

## Pattern test (regression guard)

`tests/test_infra520_sol_task_event_types.py::
test_no_raw_sol_task_literal_outside_the_canonicalizing_helper` walks
every `.py` file under `src/hermes_orchestrator/` (AST, same technique
as `tests/test_credential_write_sites.py`) and fails if any file other
than `events.py` contains a bare string constant equal to one of the
ten banned OLD literals -- in a keyword argument, a comparison, or a
container element -- except inside a `typing.Literal[...]` type
declaration (which must repeat the string by construction). The banned
set is derived from `events.REVIEWER_TASK_EVENT_ALIASES` /
`REVIEWER_TASK_AGGREGATE_ALIASES` / `REVIEWER_TASK_EXTERNAL_CLOSE_
KIND_ALIASES` directly, so the test can't drift from what the helper
actually mints. Run alone: passes clean on the post-change tree;
reintroducing any of the raw literals this slice removed (e.g.
`event_type="sol_task.retired"` instead of the minted helper) fails it
immediately.

## Review contract

**Entry points.** `SolTaskReconcile.run` / `RetireDuplicateSolTask.run`
(writers, unchanged behavior); `read_task_evidence` (task_evidence
reader); `close_external` (project decommission's external-close
reader/settler); `refuse_if_external_close_pending` (the fence both
`ProjectTeamService.bind_sol`/`replace_sol` and `CodexMerger.
_refuse_fenced_thread` consult).

**State change.** None beyond routing existing literals through named
constants -- no new column, no new table, no new state machine. The
`ExternalClose.kind` Literal type widens to accept a second spelling;
nothing changes about what state A ever writes.

**Identity/revision checks.** Unaffected -- every CAS/dedup this slice
touches (the retirement audit row, the reconciliation phase row, the
external-close fence) still keys off the same columns it always did;
only the string spelling used to journal/compare an event or discriminator
type changed its routing, never its value in state A.

**Retry/recovery.** Unaffected in state A: replay of a `sol_task_
reconcile`/`sol_task` operation still finds its row by `operation_id`/
`retirement_id`, never by event type. `_find_external_item`'s
kind-equality is always self-consistent (matches against an item this
same replay already loaded), so it needed no change.

**Refusal behavior.** Unaffected.

**Cases tested** (review contract section 2), all through the real
entry points above:

| Case | Test |
| --- | --- |
| Normal success (writer still mints OLD spelling) | Already covered by the existing exact-literal assertions in `tests/test_sol_task_reconcile.py` (`event_types == [...]`, six separate assertions across the six writer sites) -- unchanged by this diff, still green; `test_owner_module_mints_exactly_the_state_a_old_spellings` additionally pins the LEGACY constants and, separately, the STATE-A values of the three `MINTED_REVIEWER_TASK_*` tables; `test_minted_helpers_return_the_legacy_spelling_in_state_a` drives the writer helpers directly |
| Duplicate/replay across spellings | `test_canonical_reviewer_task_event_maps_both_spellings_to_the_new_one` / `test_canonical_reviewer_task_aggregate_maps_both_spellings_to_the_new_one` / `test_canonical_external_close_kind_maps_both_spellings_to_the_new_one` (parametrized over all ten pairs): both spellings canonicalize to the same (canonical/new) identity |
| Reader accepts the NEW spelling (task_evidence) | `test_task_evidence_recognizes_either_sol_task_event_spelling`, through `read_task_evidence`: an event tied to the task's history with EITHER spelling is recognized as a refusal (`sol_task_reconcile.refused`/`reviewer_task_reconcile.refused`) or a wait (`.retry_pending` both spellings), matching `recovery.last_refusal` and `history[-1].attention` |
| Reader accepts the NEW spelling (ExternalClose.kind) | `test_close_external_settles_an_injected_reviewer_task_kind_row`, through `close_external`: a real decommission receipt whose persisted `kind` is rewritten to `"reviewer_task"` (simulating a mixed-fleet/post-flip row -- state A itself never mints this) still archives the task and settles `closed`, exactly like `"sol_task"` |
| Unrelated event types pass through unchanged | `test_canonical_helpers_pass_through_unrelated_values` |
| Fence identity unaffected by kind spelling | `test_external_fence_target_is_identical_for_both_kind_spellings` |
| Regression: no raw literal escapes the helper | `test_no_raw_sol_task_literal_outside_the_canonicalizing_helper` |
| **State B (flip) writer mints role-named rows, real entry point** | `test_state_b_sol_task_reconcile_writes_role_named_rows` (`SolTaskReconcile.run`, both the reconcile-completed AND the embedded duplicate-retired event/aggregate), `test_state_b_retire_duplicate_writes_a_role_named_row` (`RetireDuplicateSolTask.run`), `test_state_b_decommission_writes_role_named_event_and_kind` (`decommission_project`) -- each monkeypatches all three `MINTED_REVIEWER_TASK_*` tables to identity inside a `monkeypatch.context()`, drives the real entry point, and asserts only the canonical spelling was written, never the legacy one |
| **State A reader recognizes rows a state-B writer left behind** | The same three tests: the `monkeypatch.context()` exits (state A restored) BEFORE the assertions run, so every check is a genuine state-A read of a genuine state-B write; `test_state_b_decommission_writes_role_named_event_and_kind` additionally replays the row through the real `close_external` settlement path (not just a canonical-helper call) |
| **State B reader still recognizes OLD `sol_task` rows** | `test_state_b_task_evidence_still_recognizes_legacy_event_rows` (a legacy-spelled event, read while the MINTED tables are flipped to identity) and `test_state_b_close_external_still_settles_an_old_sealed_sol_task_receipt` (a REAL sealed `ExternalClose` receipt minted under state A, then replayed through `close_external` while the MINTED tables are flipped to identity -- proving `external_fence_target`/`_reprove_external_ownership`/`close_external` all still settle it) |

Skipped cases: stale input, competing mutation, interrupted external
action -- none of these are reachable through a pure string-routing
change with no new state machine or external effect.

## Rollback: B->A is now a proven, first-class case

This candidate ships state A (every `MINTED_REVIEWER_TASK_*` table's
values are the legacy spelling), so nothing it ships needs rolling
back on its own -- a checkout of this candidate can be reverted at any
commit boundary with zero durable-state consequence, same as before.

What changed from the first draft: the flip to state B, and a
rollback of state B back to state A, are now BOTH proven directly,
not just argued from the shape of the code. `tests/
test_infra520_sol_task_event_types.py`'s state-B tests (table above)
monkeypatch all three `MINTED_REVIEWER_TASK_*` tables to identity --
simulating state B without touching any other line -- and drive the
real production entry points (`SolTaskReconcile.run`,
`RetireDuplicateSolTask.run`, `decommission_project`/`close_external`)
against a real sqlite schema. This is only possible because every
writer calls a `minted_reviewer_task_*` helper AT THE WRITE SITE:
`project_decommission.py`'s retirement-intent event write originally
went through a module-level alias (`SOL_RETIREMENT_INTENDED_EVENT =
SOL_TASK_RETIREMENT_INTENDED_EVENT`, baked once at import time), which
a runtime monkeypatch of the MINTED table can never see -- that alias
is gone; the write site now calls `minted_reviewer_task_event(...)`
directly, so a test can flip state at runtime and get a truthful
answer. The flip itself, and its rollback, are therefore each exactly
the three `MINTED_REVIEWER_TASK_*` table edits in `events.py` --
nothing else changes in either direction.

## Non-blocking items (do not affect this slice's correctness)

- `external_effects.operation` is built as `f"close_{kind}"` at the
  fence-consult/settle site (`project_decommission.py`:~1665). After
  state B flips `MINTED_REVIEWER_TASK_EXTERNAL_CLOSE_KINDS`, a fresh
  row's operation becomes `close_reviewer_task` instead of
  `close_sol_task`. `system_winddown.py` does select this column back
  (two call sites), but only interpolates it into an operator-facing
  status string (`f"pending {adapter} {operation}"`) -- it is never
  compared or branched on (the one `operation IN (...)` filter in
  those same queries only applies to `adapter = 'linear'` rows, a
  different adapter entirely). The flip changes what text an operator
  sees in a winddown report, nothing else. No action needed in this
  slice or at the flip.
- The historical `operator.sol_task_reconcile.*` event types (referenced
  only in old runbook/doc text, not in `src/hermes_orchestrator/`) have
  no writer and no reader anywhere in the current tree. They are dead
  naming, unrelated to the `sol_task_reconcile.completed`/`.refused`/
  `.retry_pending` events this slice renames, and out of scope here.

## Tests run

- `uv run pytest tests/test_infra520_sol_task_event_types.py tests/test_sol_task_reconcile.py tests/test_project_decommission.py tests/test_project_decommission_external.py tests/test_task_evidence.py -q` (all green: 26 + 33 + 37 + 13 + 28 = 137 passed)
- `uv run ruff check` on every changed `.py` file (clean)
