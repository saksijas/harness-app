# INFRA-548 candidate notes: generated reference docs, architecture, work and seat lifecycle docs

## Design

- **Generator**: `src/hermes_orchestrator/reference_docs.py` mirrors the
  INFRA-545 pattern (`src/hermes_orchestrator/capabilities.py`): a
  `--write`/`--check` CLI (`python -m hermes_orchestrator.reference_docs`),
  deterministic sorted output, a `<!-- generated: ... -->` marker, and the
  same `expected_files()`/`stale_files()`/`write_files()`/`main()` shape.
  It produces three files, `docs/reference/{cli,state,events}.md`, each
  derived from the real system rather than hand-maintained prose:
  - **cli.md** walks the REAL argparse parser (`cli._parser()`)
    recursively via `argparse._SubParsersAction`/`_choices_actions`, never
    a parse of `cli.py`'s source text. 180 commands as of this branch's
    HEAD (a moving count on sibling branches; see Caveats).
  - **state.md** derives every table from `Database.open()` (every
    migration applied to a fresh temp database, then `sqlite_master`
    introspected) -- the authoritative table set, not a text guess. Each
    table's creating migration is attributed by replaying every
    migration file's `CREATE TABLE`/`DROP TABLE`/`ALTER TABLE ... RENAME
    TO` in file order, with SQL `--` comments stripped first (a comment
    that mentions `CREATE TABLE` in prose was initially mis-captured as a
    real statement -- see Errors below). Writer modules come from an
    AST-scoped scan of `.execute(...)` call string literals, restricted
    to already-confirmed table names, so English prose in a docstring or
    comment can never be attributed as a writer. 112 tables; 6 have no
    writer module found (`journal_identity`, `managed_writer_freezes`,
    `managed_writer_operations`, `schema_migrations`,
    `unavailable_sol_replacements`, `wake_reattestations`) -- each is
    written only through generic migration-script replay or a
    dynamically built table name, and is left blank rather than guessed.
  - **events.md** walks the same AST for every `EventInput(event_type=
    ...)` call; an f-string is recorded as its static prefix plus `*`. A
    meaning is filled in only from the small hand-maintained
    `EVENT_MEANINGS` dict in the generator, left blank otherwise. 298
    unique event types (a moving count on sibling branches; see Caveats).
- **Hand-written docs** (`docs/architecture.md`, `docs/work-lifecycle.md`,
  `docs/seat-lifecycle.md`, each ~160-200 lines): read from the cited
  source files, with file:line citations throughout, cross-checked
  against the generated `docs/reference/*.md` for table/event names
  rather than re-deriving them by hand. Where something could not be
  confidently established from the source in the time available, it is
  named as such rather than invented (see "What this document does not
  cover" in each).
- **Archive**: `docs/superpowers/specs/2026-08-26-hermes-orchestration-
  system-design.md` moved with `git mv` to
  `docs/archive/specs/2026-08-26-hermes-orchestration-system-design.md`.
  `docs/README.md` already labeled it "historical context; ... superseded
  by v2" before this change -- this candidate acts on that existing
  label. Four documentation files linking to it by path were updated:
  `docs/README.md`, `docs/superpowers/plans/README.md`,
  `docs/superpowers/specs/2026-09-08-harness-canonical-contract.md`,
  `docs/superpowers/specs/2026-09-12-agent-centered-harness-contract.md`.
  Five links inside the five already-archived 2026-08-26 delivery plans
  (`docs/archive/plans/2026-08-26-hermes-orchestrator-*.md`) were
  deliberately left unedited: `docs/archive/README.md` documents that
  archive content is "preserved verbatim, unchanged from when [it was]
  accepted", so rewriting a path inside them would violate that
  convention; each still names the spec by its original path for
  historical-record purposes. `docs/archive/README.md` gained a
  `specs/` entry.
- **"Codex-era prompt indexes"**: grepped extensively (`docs/`,
  `prompts/`, filenames and content for "prompt index"/"index prompt"/
  "codex.*index") and found no file matching that description beyond a
  single false-positive (a SQL `index` column mentioned near the word
  "Codex" in `docs/operations/role-runtime-switch.md:814`, an unrelated,
  current runbook). `prompts/` holds only the seven live, actively-loaded
  role prompt files (`claude-*.md`, `codex-merger.md`,
  `hermes-orchestrator.md`, `review-contract.md`) -- none is an "index"
  and none is Codex-era-stale. Concluded no second file exists to
  archive under this description; only the one system-design doc was
  moved. This is a caveat, not a guess: if a specific second file was
  intended, it was not found by an exhaustive search and should be named
  explicitly in a follow-up.
- **Review checklist**: added one line to
  `config/review-checklists/agent-orchestration.md`'s "Recurring
  classes" list -- "Does this change a lifecycle state, refusal or
  command? Update the lifecycle doc" -- naming both the hand-written
  docs and the generated-doc regeneration command. Kept the file at 34
  lines, under its own ~40-line convention
  (`config/review-checklists/agent-orchestration.md:5`).
  `config/review-checklists/pr2-reboot.md` (a different project's
  fees/sizer/receipt domain) was read and deliberately left untouched:
  the new item is specific to this repo's own lifecycle/refusal/command
  concepts, which do not apply there.

## Errors found and fixed while building the generator

- A migration's SQL comment that merely *mentions* `CREATE TABLE
  gadgets` in prose (documenting the pattern, not issuing it) was
  initially mis-captured by the creating-migration regex, and a bare
  `CREATE TABLE IF` with no following identifier once matched the
  literal word "IF" as a table name via backtracking. Fixed by stripping
  `--` line comments (`_strip_sql_comments`) before regex matching.
  Regression-covered by `test_creating_migrations_tracks_create_drop_
  and_rename` in `tests/test_reference_docs.py`.
- A naive whole-file regex scan for writer modules matched English
  prose in Python comments/docstrings (e.g. "delete from above").
  Fixed by scanning only the string-literal argument of `.execute(...)`
  calls via `ast.parse`/`ast.walk`, plus restricting matches to
  already-confirmed table names. Regression-covered by
  `test_table_writers_ignores_prose_that_is_not_a_real_table`.
  `INSERT OR IGNORE/REPLACE INTO` and `UPDATE OR ...` (SQLite
  conflict-resolution syntax) were initially missed by the DML regex;
  fixed and covered by
  `test_table_writers_recognizes_conflict_resolution_forms`.
- `cli_commands()` walked `argparse`'s `_choices_actions`, which argparse
  itself only populates for a subparser added with `help=` truthy. Two
  real commands were silently invisible in the first generated
  `docs/reference/cli.md` as a result: the `hermes-command` legacy
  alias of `harness-command` (`cli.py:2137-2142`, INFRA-394 stage 3) and
  the `reviewer-seat bind`/`reviewer-seat rotate` subcommands
  (`cli.py:2596-2606`, added in a loop with no `help=`). Fixed by
  walking `action.choices` (every real, invokable name, aliases
  included) instead, falling back to empty help text for a name with no
  pseudo action. Regression-covered by
  `test_cli_commands_walks_nested_subparsers`'s `"quiet"` fixture entry
  (added with no `help=`) and confirmed against the real parser: `grep
  -n "reviewer-seat bind\|hermes-command" docs/reference/cli.md` now
  finds both. The companion round-trip test,
  `test_check_reports_a_stale_reference_doc`, needed a real `src/`
  (symlinked from the repo) under its `tmp_path` for the same reason --
  `state.md`/`events.md` are derived from `<root>/src`, so a `tmp_path`
  with no source tree produced content that could never match what
  `--check` would regenerate against it.

## Tests

`tests/test_reference_docs.py`: one CI-acceptance staleness test
(`test_checked_in_reference_docs_are_current`, mirroring
`tests/test_capability_cards.py`'s `test_checked_in_cards_are_current`),
one write/check round-trip test on `tmp_path`, and one or two unit tests
per extractor against a small fixture (`cli_commands`/`render_cli_md`
against a hand-built nested argparse parser; `creating_migrations`
against a fixture migrations directory covering create/rename/drop and
the comment-prose false-positive; `table_writers` against a fixture `.py`
tree covering `INSERT OR IGNORE/REPLACE INTO`, `UPDATE OR ...`, and a
docstring false-positive; `event_types` against a fixture covering a
static and an f-string `EventInput` call, and the `EVENT_MEANINGS`
fallback).

## Caveats

- The "Codex-era prompt indexes" half of the archive task could not be
  matched to a real file after an exhaustive search; see above. Flag
  this explicitly to the reviewer/operator in case a specific file was
  meant that this search missed.
- 6 tables in `docs/reference/state.md` have no writer module listed
  (see Design above) -- this is an honest static-analysis gap, not a
  bug: each is written through generic migration-script replay or a
  dynamically built table name that a source-text AST scan cannot
  attribute.
- The hand-written docs are a snapshot of this branch's HEAD; INFRA-546,
  559 and 563 are landing commands/tables/events on sibling branches in
  parallel, so both the generated and hand-written docs will need a
  mechanical `--write` regeneration (and a light hand-doc pass) after
  the next rebase. The generator's output is deterministic (sorted),
  so that regeneration is a clean diff, not a hand reconciliation.
- The state-dir markdown on this host (`~/.local/share/hermes-
  orchestrator/*.md`) was read-only surveyed (never written) per the
  task's constraint. It holds a large, separate set of operator/recovery
  markdown (`COORDINATION.md`, `HARNESS-PROGRESS-CHECKPOINT.md`,
  `recovery-notes/*.md`, `handoffs/*.md`, `seat-agents/*.md`, and more)
  that is out of this candidate's scope entirely -- it is not part of
  this git repository. A targeted search of it for a stale copy of the
  2026-08-26 system design or a "Codex-era prompt index" (by filename
  and by content) found neither. Operator follow-up: if that directory
  should itself be pruned or archived, treat it as a separate,
  host-level housekeeping step -- this candidate makes no changes there.
