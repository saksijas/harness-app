# INFRA-521 candidate notes: event actors (INFRA-400 slice 7)

## Scope

Provenance actors that name a model or a tool instead of a role:
`events.actor` values `codex_merger` (~2,106 live rows), `codex_queue`
(~1,850), `claude` (~50), and the legacy `sol` (~11, no current
writer). Parent: INFRA-514. Diagnosis: `docs/infra-400-diagnosis.md`
section 1.7 and slice-plan row 7.

## Verification of "no code reads them" (done first, per the brief)

The diagnosis's section 1.7 claim ("Matchers: none. The only actor
filters are `'operator'`, `'harness'` and `'candidate_withdrawal'`")
was re-verified against `origin/main` rather than taken on trust:

- `grep -rn "actor" src/hermes_orchestrator/*.py src/hermes_orchestrator/remote/*.py`
  and a narrower pass for `actor ==`, `actor !=`, `actor in`,
  `row["actor"]`, and SQL `actor = '...'` / `actor IN (...)`.
- Every `actor="<literal>"` site found is a **writer** (a keyword
  argument to `EventInput`/`events.append`), not a comparison.
- Two readers do filter on `events.actor`, but neither compares against
  one of this slice's four renamed spellings:
  - `baseline_scorecard.py:1618-1627` (`_OPERATOR_ACTORS = ("operator",
    "operator-breakglass")`) buckets events into "operator" vs.
    "everything else" for the human-coordination-time metric. Any
    non-operator actor, either spelling, lands in the same bucket.
  - `task_evidence.py:1482` (`OPERATOR_ACTORS`, whose docstring names
    it "INFRA-253's intervention definition") does the identical
    membership test for the `HistoryEntry.intervention` flag shown on
    the task page/JSON (INFRA-354).
- `review_holds.py:716` compares `row["actor"] != SUCCESSION_ACTOR`
  where `SUCCESSION_ACTOR = "review_holds"` -- an unrelated actor, not
  one of the four.
- `operator_decisions.py:394,631` compares its own `actor` column
  (who answered an operator question: `"operator"`/`"harness"`) --a
  different table and a different vocabulary, not `events.actor`.
- Every `lease["writer_role"] == "sol"` / `!= "sol"` site (about 20,
  `candidate_withdrawal.py`, `codex_merger.py`, `merger_turns.py`,
  `reviews.py`, `worktrees.py`, ...) compares `worktree_leases
  .writer_role`, a different column with the same string value --
  that is slice 4 (INFRA-518), not this slice, and is untouched here.
- `task_evidence.py`'s `HistoryEntry.actor` **is** shown verbatim in a
  real display path: `TaskEvidence.as_dict()["history"][*]["actor"]`,
  returned by `GET /api/tasks/{project}/{issue}/evidence` and read by
  the console task page (`remote/task_page.py`). This is display text
  under the review-contract's "durable identifier vs. display text"
  rule (docs/infra-400-diagnosis.md section 0): nothing compares it,
  it is only rendered.

Conclusion: the diagnosis's claim holds for *comparisons*. It does not
mean the value is invisible -- the task-evidence history row displays
it. State A therefore ships the helper + table + the one real display
site that benefits from it + a pattern test that pins the "nothing
compares a raw spelling" invariant down so a future reader can't add
one that forgets the other spelling.

## State A implementation

This now matches slice 2's shape (`manifests.py`: `LEGACY_WAKE_STATUSES`
+ `canonical_wake_status` on the read side, `MINTED_WAKE_STATUSES` +
`minted_wake_status` on the write side) exactly, per reviewer
correction f4ed8004: a legacy-named reader table plus a role-named
writer table, so state B is a one-table flip.

- `hermes_orchestrator.events.LEGACY_ACTOR_NAMES` (renamed from
  `MINTED_ACTOR_NAMES`): the minted role name for each old spelling --
  `codex_merger`/`sol` -> `reviewer`, `codex_queue` -> `review_queue`,
  `claude` -> `builder`. `sol` maps the same way as `codex_merger`
  because it named the same merger/reviewer role before the actor
  spelling changed to `codex_merger`; it has no current writer, so
  only historical rows carry it.
- `hermes_orchestrator.events.canonical_actor(actor)`: returns
  `LEGACY_ACTOR_NAMES.get(actor, actor)` -- accepts either spelling of
  a renamed actor and passes every other actor (`operator`, `harness`,
  `orchestrator`, `candidate_withdrawal`, a future already-canonical
  role name, ...) through unchanged.
- `hermes_orchestrator.events.MINTED_ACTORS` (new): the spelling this
  runtime writes for a role, per `manifests.MINTED_WAKE_STATUSES`'s
  shape -- `reviewer` -> `codex_merger`, `review_queue` ->
  `codex_queue`, `builder` -> `claude`. In state A it is still the
  legacy spelling; state B (INFRA-528) flips only this table's values
  to the role-named spelling.
- `hermes_orchestrator.events.minted_actor(role)` (new): returns
  `MINTED_ACTORS[role]` -- the spelling a fresh event naming `role` is
  written with.
- `task_evidence.py`'s `_history()` now displays
  `canonical_actor(raw_actor)` in `HistoryEntry.actor` instead of the
  raw stored value; `HistoryEntry.intervention` still tests the raw
  value against `OPERATOR_ACTORS` (unaffected either way, since
  `operator`/`operator-breakglass` are outside this slice).
- **Writers now route through `MINTED_ACTORS`, not a raw literal.**
  Every `actor="codex_merger"` site (reviews.py, codex_merger.py,
  reviewer_fix.py) is now `actor=minted_actor("reviewer")`; every
  `actor="codex_queue"` site (merge_flow.py, coordinator_actions.py)
  is `actor=minted_actor("review_queue")`; the one `actor="claude"`
  site (native_intent.py:~1724) is `actor=minted_actor("builder")`.
  State A's `MINTED_ACTORS` values are still the legacy spellings, so
  every one of these 25 call sites (across the six files) writes
  exactly the same string as before this candidate -- only the
  indirection changed. Flipping state B is now a one-table edit to
  `MINTED_ACTORS`, with no per-writer diff, matching slice 2's
  `MINTED_WAKE_STATUSES` flip exactly.
- **Existing rows are never rewritten.** No migration; nothing UPDATEs
  `events.actor`.
- New pattern test (`tests/test_events.py::
  test_no_raw_actor_literal_comparison_bypasses_canonical_actor`): an
  AST scan of every file under `src/hermes_orchestrator/` for a
  `==`/`!=`/`in`/`not in` comparison between something naming `actor`
  and a string literal equal to one of the four old spellings. It
  fails today for zero matches (proving the invariant) and will fail
  for any future matcher that hard-codes one spelling instead of going
  through `canonical_actor`.
- New writer-routing test (`tests/test_events.py::
  test_no_raw_legacy_actor_literal_remains_at_a_writer_site`): an
  AST/grep guard over the six writer files above, asserting no
  `actor="codex_merger"`/`"codex_queue"`/`"claude"`/`"sol"` literal
  remains -- every one goes through `minted_actor`.

## Rollback (state A -> pre-A, and state B -> state A later)

- **This slice's rollback:** reverting this candidate removes
  `canonical_actor`/`LEGACY_ACTOR_NAMES`/`MINTED_ACTORS`/
  `minted_actor` and the task-evidence display change, and restores
  the six writer literals. Nothing durable was written differently
  (state A's `MINTED_ACTORS` mints the same spellings the removed
  literals did), so rollback is a pure code revert -- no data
  migration to invert.
- **Why state A must ship before state B:** once state B flips
  `MINTED_ACTORS` to mint `reviewer`/`review_queue`/`builder`, a
  pre-flip binary would need to keep reading those values as opaque
  strings (it already does -- nothing compares them) and, if it ever
  needs to classify them, needs `canonical_actor` already in place.
  Landing the reader helper and the `MINTED_ACTORS` writer table now,
  before state B mints the new spelling, means state B's own rollback
  (reverting `MINTED_ACTORS` to the legacy values) is safe on the
  FIRST deploy of state B -- a one-table B->A flip, not a per-writer
  revert.

## Tests

- `tests/test_events.py`:
  - `test_canonical_actor_maps_old_model_and_tool_spellings_to_role_names`
    (now against `LEGACY_ACTOR_NAMES`)
  - `test_canonical_actor_is_stable_on_new_spellings_and_unrelated_actors`
    (both old and new spellings, plus actors outside this slice)
  - `test_minted_actors_mints_the_legacy_spelling_in_state_a` (new):
    `MINTED_ACTORS`'s three values equal the old spellings
    `LEGACY_ACTOR_NAMES` maps FROM, and `minted_actor(role)` returns
    that legacy spelling for every role -- the state-A invariant
    correction f4ed8004 asks for.
  - `test_no_raw_actor_literal_comparison_bypasses_canonical_actor`
    (the pattern-test guard, over real source files)
  - `test_no_raw_legacy_actor_literal_remains_at_a_writer_site` (new):
    an AST scan of the six writer files (reviews.py, codex_merger.py,
    reviewer_fix.py, merge_flow.py, coordinator_actions.py,
    native_intent.py) asserting every `actor=` keyword argument to
    `EventInput`/`events.append` is `minted_actor(...)`, never a raw
    `"codex_merger"`/`"codex_queue"`/`"claude"`/`"sol"` literal --
    proves all 25 writer call sites route through `MINTED_ACTORS`.
- `tests/test_task_evidence.py::test_history_actor_is_canonicalized_for_both_old_and_new_spellings`:
  writes real `events` rows (through the production `EventStore`, via
  the existing `task_evidence_fixtures.event` helper) with
  `actor="codex_merger"`, `"codex_queue"`, `"claude"`, `"sol"`, an
  already-canonical `"reviewer"`, and an unrelated `"operator"`; reads
  them back through `read_task_evidence` (the real production entry
  point used by the console task page and its JSON twin); asserts the
  displayed `HistoryEntry.actor` is the canonical role name for every
  spelling, `intervention` is unaffected, and the raw `events.actor`
  column in the database still holds the original spelling (never
  rewritten).
- Real-writer proof, one call site per module driven through its
  existing production test (not a new fixture), asserting the written
  `events.actor` row equals `minted_actor(...)`'s state-A value:
  `tests/test_reviewer_fix.py::test_the_happy_path_orders_gate_intent_push_finalize`,
  `tests/test_merge_flow.py::test_build_merge_flow_wires_the_wake_admission_journal`,
  `tests/test_coordinator_actions.py::test_merger_hook_failure_never_changes_the_delivery_outcome`,
  `tests/test_native_intent.py::test_session_start_sources_map_to_the_three_event_kinds`.
  reviews.py and codex_merger.py (21 of the 25 call sites, across many
  private methods with heavier fixtures) rely on the AST guard above
  for completeness rather than a driven test per site.

Focused run: `uv run pytest tests/test_events.py tests/test_task_evidence.py
tests/test_reviews.py tests/test_codex_merger.py tests/test_reviewer_fix.py
tests/test_merge_flow.py tests/test_coordinator_actions.py
tests/test_native_intent.py -q` (see PR/commit for the exact pass count).
`uv run ruff check` clean on every changed source and test file (no
`ruff format` run against pre-existing files).

## Caveats / left open

- `codex` (3 live rows, no current writer, not named in the Linear
  issue or the slice-plan table) is left alone: it isn't one of the
  four values this slice scopes, and nothing compares or displays it
  specially.
- `operator_decisions.actor` and `project_pauses.actor` /
  `remote/*` "pause actor" fields are a different vocabulary
  (who answered/paused, e.g. `operator`, `harness`, `remote`) and are
  out of scope; verified they never hold one of the four renamed
  values.
- State B (flipping the writers to mint `reviewer`/`review_queue`/
  `builder`) is intentionally not part of this slice, matching the
  brief's "ship reader-accepts-both before flipping what is written"
  rule.
