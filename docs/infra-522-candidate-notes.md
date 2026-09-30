# INFRA-522 candidate notes

INFRA-400 slice 8 (display text and `SOL_MODEL`), child of INFRA-514. Per
the coordinator's 2026-09-23 heads-up, this candidate does **not** edit
`docs/infra-400-diagnosis.md` (every slice editing that file conflicts;
INFRA-517 already got a correction for it) -- this file is the slice-8
record instead. Base: rebased onto `origin/main` after INFRA-514's slice 2
state A landed (`a931a986`, PR #467).

## 1. `SOL_MODEL` / `SOL_PROVIDER` constant rename

`src/hermes_orchestrator/project_teams.py:70-79`: renamed the two module
constants to `REVIEWER_REQUIRED_MODEL` / `REVIEWER_REQUIRED_PROVIDER`.
Per the diagnosis (section 1.8), these were never durable -- "already
derived from the codex adapter's `identity_policy`. Only the Python
constant name is model-named" -- so the rename carries no migration.

Kept `SOL_MODEL = REVIEWER_REQUIRED_MODEL` and
`SOL_PROVIDER = REVIEWER_REQUIRED_PROVIDER` as deprecated aliases (both
still in `__all__`) rather than rewriting every importer: eight test
files (`test_project_teams_reviewer_member.py`, `test_cells.py`,
`test_project_decommission_external.py`, `test_review_intake.py`,
`test_project_decommission_sol_fence.py`, `test_project_teams.py`,
`test_project_decommission.py`, `test_reviewer_seat_flip.py`) import the
old names across roughly 90 call sites; leaving them on the alias keeps
the diff to the one module instead of touching all eight files for a
pure rename. New test:
`tests/test_project_teams.py::test_sol_model_and_provider_are_deprecated_aliases_that_resolve`
asserts the alias `is` the new name (not merely equal) and that both
spellings are exported.

Also updated: the four docstrings inside `project_teams.py` that
self-document these two constants by name (`_verify_sol_channel`,
`_is_expected_reviewer_identity`, `_channel_is_proven`), and the
`runtime_adapters.py:257-261` comment that names
`project_teams.SOL_MODEL`/`SOL_PROVIDER` -- these had to move to keep
documenting the code correctly, not as part of the general display pass.

**Did not touch:** `project_teams.py`'s own module docstring (still says
"Durable Fable+Sol pair coordinator"), the `SolModelMismatch` exception
class name, the `_verify_sol_channel`/`_verify_sol_identity`/
`_SOL_IDENTITY_POLICY` method/attribute names, or the `ProjectTeam`
dataclass's `sol_model`/`sol_provider`/`fable_*` fields (these mirror the
`project_teams` table's own `fable_*`/`sol_*` columns, which slice 5 --
INFRA-519 -- owns). None of these are "the SOL_MODEL constant" the issue
names, and the outer task scope explicitly restricted the display pass
to `prompts/` and `docs/`, not general source docstrings/identifiers.

**Also considered and explicitly left alone:** `migration_env.py`'s
`ISOLATION_MARKER = ".fable-isolated-worktree"` and
`PROVISION_RECORD = ".fable-provision-record"`. The diagnosis (section
1.8) lists these as a "path contract for migration rehearsals" under its
inventory of durable model-named values, and the slice-8 plan row says
they'd need "a read of the old name" -- i.e. they need the same
state-A/state-B dual-read rollout as every durable rename in this plan,
not a bare substitution. That's out of scope for "the SOL_MODEL constant
... pure display/config names, not durable values," so left untouched.

## 2. Prompt display text (`prompts/*.md`)

Changed `Fable` -> `the Builder` / `Builder` and `Sol` -> `the Reviewer`
/ `Reviewer` / `the Merger` wherever the word named the ROLE, matching
the terminology already established elsewhere in this same tree
(`claude-coordinator.md`'s "the Merger", `codex-merger.md`'s many
existing "Builder"/"Reviewer-owned" references, this very harness's own
system prompt calling itself "a Harness Builder").

**Files changed** (all are prompt assets hashed into role package
snapshots -- see `role_package_snapshots.canonical_json` -- so every one
of these changes changes that role's package hash and its seats rebind
on next launch):

- `prompts/claude-lead.md` (5 substitutions): "Plans remain Fable-owned"
  -> "Builder-owned"; "Sol's exact reproducible evidence" -> "The
  Reviewer's..."; "Fable commits and pushes" -> "the Builder commits...";
  "Sol explicitly invokes submit-review" -> "The Reviewer explicitly...";
  "If Sol returns a defect" -> "If the Reviewer returns a defect".
- `prompts/codex-merger.md` (5 substitutions): title "# Sol merger role
  contract" -> "# Reviewer merger role contract"; "You are the one Sol
  merge lead" -> "...one Reviewer merge lead"; two "returns to/the
  failure to the Fable lead" -> "...the Builder"; "never supervise Fable"
  -> "...the Builder".
- `prompts/claude-merger.md` (3 substitutions): the same "Fable lead" (x2)
  and "never supervise Fable" instances as `codex-merger.md` (this file
  already said "You are the one Harness Merger", so needed no title
  change).
- `prompts/hermes-orchestrator.md` (6 substitutions): "You are not
  Sol: Sol is..." -> "You are not the Merger: the Merger is..." (x4 "Sol"
  in that paragraph); "own merger (Sol) ... read back Sol's verdicts" ->
  "own merger ... read back its verdicts" (dropped the parenthetical
  rather than writing "own merger (the Merger)").
- `prompts/claude-coordinator.md` (1 substitution): "You are not Sol/the
  Merger:" -> "You are not the Merger:" (this file already carried both
  spellings as a transition breadcrumb; slice 8 completes it).
- `prompts/claude-harness.md` (1 substitution): "Sol correction 110ed759"
  -> "Reviewer correction 110ed759" (attribution prose only).

**Left alone in `prompts/`, with reasons:**

- `claude-lead.md`: "Fable only for orchestration, integration..." (the
  `config/model-tiers.yaml` tier name) and `` `planner-fable` `` (a real
  Agent-tool `subagent_type`) -- both are the "genuine model/tool
  references (model tiers, planner-fable...)" the task named as
  exceptions.
- `claude-lead.md`: "that read says Sol currently owns the issue
  worktree" / "If Fable owns the lease" -- these describe the live
  `worktree_leases.writer_role` value (`'fable'`/`'sol'`), which slice 4
  (INFRA-518) owns exclusively. Risky to reword next to a durable value
  a sibling is actively renaming; left alone and noted here per "if a
  prompt change is risky, leave it and note it."
- `codex-merger.md:127` / `claude-merger.md:169`: "a lease that is no
  longer the exact Sol writer custody of the held candidate" -- same
  reason (worktree lease writer-role custody, slice 4's territory).
- `claude-coordinator.md`: "model gpt-5.6-sol" (a literal model id) and
  "never open a Codex task" (the actual Codex.app, a genuine tool
  reference) -- both exceptions.

## 3. Docs display text (`docs/`)

`docs/README.md`'s "Current operator runbooks" section is the only part
of `docs/` this candidate treats as live, current documentation.
Everything else that matched `Fable`/`Sol`/`Codex` was either:

- `docs/archive/**`, `docs/infra-*-candidate-notes.md`,
  `docs/infra-*-diagnosis.md`, `docs/superpowers/plans/**`/`specs/**`:
  historical, point-in-time delivery/candidate records (several
  explicitly say so, e.g. `docs/README.md`'s "Historical delivery
  evidence" section). Rewriting a historical record's vocabulary would
  misrepresent what was actually said/done at the time; not touched.
- Every other `Fable`/`Sol` mention found in `docs/operations/*.md` was
  either (a) a "Canonical terms" glossary line that *already*
  deliberately preserves the old name alongside the new one for reader
  disambiguation (`roles-topology.md`, `role-runtime-switch.md`,
  `verdict-skew-recover.md`) -- left as-is, that pattern is intentional
  and pre-dates this slice; (b) a literal quotation of the durable
  `writer_role` value (`` `writer_role == "sol"` ``, "role `sol`") --
  slice 4's territory, left alone; or (c) `Fable` capacity/quota text in
  `provider-caps.md` (`FABLE_CAP_FALLBACK`, "You've hit your Fable 5
  limit") -- genuinely model-scoped per diagnosis section 0, left alone.
- Nearly every `Codex` mention across `docs/operations/*.md` is a
  genuine reference to the actual Codex application/runtime adapter
  (`Codex App Server`, `codex app-server unavailable`, Codex RPC) --
  left alone.

**Files changed** (plain attribution prose, not glossary/durable text):

- `docs/operations/config-adoption.md` (3 substitutions): "Sol
  correction(s) ..." -> "Reviewer correction(s) ..." (historical
  correction-id citations, same pattern as `claude-harness.md` above).
- `docs/operations/restart-stalled-lead.md` (2 substitutions): same
  "Sol correction(s)" -> "Reviewer correction(s)" pattern. Note this
  file's own README entry says its "canonical-terms reconciliation is
  deferred" -- these two edits are plain attribution prose, not the
  canonical-terms section, so they don't touch what that deferral is
  about.

## 4. Tests updated for the prompt-text rename

Prompt-pinning tests that asserted the exact old wording (would have
failed against the new prompt text):

- `tests/test_lead_prompt.py`: `test_submission_ownership_split` ("fable
  commits and pushes" / "sol explicitly invokes..." ->
  "the builder commits..." / "the reviewer explicitly..."),
  `test_fast_lane_delegation_and_evidence` ("plans remain fable-owned"
  -> "...builder-owned"), plus the module docstring.
- `tests/test_merger_prompt.py`: `test_prompt_carries_the_operator_approved_role`
  ("one sol merge lead" -> "one reviewer merge lead", "never supervise
  fable" -> "never supervise the builder"),
  `test_prompt_states_ci_custody_through_green` ("returns the failure to
  the fable lead" -> "...to the builder").
- `tests/test_seat_packages.py`:
  `test_orchestrator_default_prompt_identifies_as_global_nous_not_sol`
  renamed to `..._not_the_merger` and its assertions updated ("Sol alone
  holds" -> "the merger alone holds", "you never claim sol" -> "you
  never claim the merger").
- `tests/test_project_teams.py`: new
  `test_sol_model_and_provider_are_deprecated_aliases_that_resolve`.

**Checked and left alone** (pin durable `writer_role` refusal strings or
are pure historical-attribution comments, unaffected by this candidate):
`tests/test_cli.py` ("whose writer is 'fable', not Sol", "is not
sol-owned at the reviewed sha"), `tests/test_merger_turns.py` /
`test_rejected_candidate_lease.py` (same "not sol-owned" refusal), and
the many `# Sol correction <sha>` / `Sol's exact reproduction` comments
scattered through `tests/*.py` docstrings (historical citations, not
prompt-text assertions; out of the `prompts/`+`docs/` scope).

## 5. `src/hermes_orchestrator/codex_merger.py`'s in-code goal string

`test_codex_merger.py::test_goal_is_one_succinct_paragraph_of_role_and_boundaries`
pins `"returns to the fable lead as structured corrections"` against a
Python string literal (the `thread/goal/set` objective) inside
`codex_merger.py`, not a `prompts/` asset. Left untouched: out of the
`prompts/`+`docs/` scope this issue names, even though it's
human-facing text with the same shape as the prompt wording above.
Noted here as a candidate for a future slice-8-adjacent cleanup.

## 6. Test results

Focused suite (prompt-pinning tests plus every file this candidate
touched), foreground, after the host-wide pytest guard cleared:

```
uv run pytest tests/test_lead_prompt.py tests/test_operating_model_prompts.py \
  tests/test_role_packages.py tests/test_seat_packages.py \
  tests/test_merger_prompt.py tests/test_project_teams.py -q
```

170 passed, 1 pre-existing failure --
`test_merger_prompt.py::test_prompt_is_one_operational_paragraph` (expects
exactly 3 blank-line-separated paragraphs in `codex-merger.md`, finds 5).
Confirmed pre-existing on `origin/main` before this candidate's changes
(reproduced by chunking `git show origin/main:prompts/codex-merger.md`
the same way the test does: 5 paragraphs there too, unrelated to any
edit in this candidate).

`uv run ruff check` on every changed `.py` file: clean.
