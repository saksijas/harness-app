# INFRA-541 candidate notes: per-project review checklist

Base: `main` at `4f2edbb8`.

## Scope correction from the Coordinator

Part 1 of the issue ("put the reviewer-fix rule into the Claude Reviewer
seat's launch instructions") was dropped by an explicit mid-task
Coordinator instruction. The premise check below found the rule was
already present, and the Coordinator directed: make no edits to
`prompts/claude-merger.md`, `prompts/codex-merger.md`, or the
reviewer-fix rule text, and leave the exclusion wording for a separate
operator decision. This candidate implements only part 2 (the per-project
review checklist) and its two read paths (Reviewer, Builder critic).

## Premise finding (part 1, not acted on)

`prompts/claude-merger.md` lines 42-62 already state the reviewer-fix
rule (when to fix vs. return: "three files, fifty changed lines, thirty
minutes"; the `ACCEPT_WITH_REVIEWER_FIX` label; the Ponytail guard that
gates the `reviewer-fix` command). `seat_packages.py`'s
`_RUNTIME_PROMPT_FILES[("merger", "claude-code")]` maps to
`claude-merger.md`, and `_resolve_snapshot` resolves that exact file for
a `merger` role bound to `runtime: claude-code` — i.e. a Claude Reviewer
seat. So the rule already reaches the seat at launch; nothing was
missing except (a) the exact `reviewer-fix` command/flags and (b) how to
record the fix in the verdict, neither of which this candidate touches
per the scope correction above.

## What changed (part 2 only)

1. `config/review-checklists/pr2-reboot.md` and
   `config/review-checklists/agent-orchestration.md` — new, checked-in,
   ≤40-line per-project checklists, seeded from each project's last ~20
   `lead_corrections` rows (read-only query of the live db, see below).
2. `src/hermes_orchestrator/seat_packages.py` — a new, small, idempotent
   composition step, `SeatPackageBinder._compose_checklist_pointer`,
   mirroring the existing `_compose_instructions`/review-contract
   pattern: for the two roles that already embed the review contract
   (`implementer`, `merger` — the Builder lead and the Reviewer), it
   appends one short line naming
   `config/review-checklists/<project_key>.md` to the resolved
   instructions, gated on the file actually existing under
   `settings.repo_root`. No content is embedded, only the path: the
   checklist is a live, editable file (the Reviewer appends a line to it
   when a correction reveals a new recurring class), so every reader
   must open the current file at review/critique time rather than act on
   a frozen copy from whichever moment the seat last launched.
3. `tests/test_seat_packages.py` — three new tests (see below).

No new keys were added to `config/projects.yaml`/`ProjectConfig`: the
checklist path is derived purely from `project_key`
(`config/review-checklists/<project_key>.md`), never configured.

## Per-changed-operation note (launch text only)

This changes prompt/launch composition only. There is no shared
lifecycle state, no migration, and no external effect:
`_compose_checklist_pointer` is a pure function of `instructions`,
`role`, and `project_key`, called during `_resolve_snapshot` (already a
pure read with no store/bind write — see its docstring). It changes the
`instructions` string that rides the role package's content hash, so a
project that newly gets a checklist file (or loses one) changes hash at
its *next* seat generation, exactly like every other prompt-asset change
this module already handles (INFRA-304's review contract). No new
table, no new event type, no new CLI command.

## Resolution path (mirrors the review contract)

`REVIEW_CONTRACT_ROLES`/`_review_contract_text` already establish the
pattern: resolve a durable asset by name for `{"implementer", "merger"}`
and append it once (idempotent via a marker), leaving instructions
unchanged when the asset does not exist. `CHECKLIST_POINTER_ROLES` is
the same two roles; `CHECKLIST_POINTER_MARKER` ("Project review
checklist:") is the same kind of idempotence marker. The one deliberate
difference: the review contract embeds full *content* resolved through
the durable-runtime-preferring `prompt_resolver`, because it must be
identical for every project. The checklist instead embeds only a
*pointer* (the repo-relative path), computed straight from
`settings.repo_root` and `project_key`, because (a) it must stay
resolvable per project without a config key, and (b) embedding content
would freeze it at launch, defeating the "Reviewer appends a line" live
edit workflow.

**No checklist file (default behavior, tested):** `_compose_checklist_pointer`
checks `(repo_root / "config" / "review-checklists" / f"{project_key}.md").is_file()`
and returns `instructions` unchanged when it is absent — never a
resolution failure, never an empty section. This is exercised by
`test_a_project_with_no_checklist_file_gets_no_pointer_and_still_launches`
(project `demo`, the default test fixture project, which carries no
checklist file).

## Tests

- `tests/test_seat_packages.py::test_claude_reviewer_launch_text_includes_the_checklist_pointer`
  — binds a `merger` seat for project `agent-orchestration` with
  `runtime: claude-code` (a Claude Reviewer seat) and a checklist file
  present; asserts the rendered `instructions` (the resolved package's
  `payload["instructions"]`) contain the marker and the exact path.
- `tests/test_seat_packages.py::test_builder_lead_launch_text_includes_the_checklist_pointer`
  — same, for the `implementer` (Builder lead) role, proving the lead's
  own resolved instructions carry the pointer it needs to include in
  every pre-submission critique brief.
- `tests/test_seat_packages.py::test_a_project_with_no_checklist_file_gets_no_pointer_and_still_launches`
  — project `demo` (no checklist file): both roles still bind
  successfully and neither's instructions carry the marker.

## Seeding the checklists (read-only)

Read via `sqlite3 -readonly ~/.local/share/hermes-orchestrator/state.db`
against `lead_corrections` (schema: `src/hermes_orchestrator/migrations/
0009_legacy_channel_upgrade.sql`, unchanged since). `SELECT DISTINCT
project_key FROM lead_corrections` returned exactly `agent-orchestration`
and `pr2-reboot` (PR2's live project key, confirmed against
`config/roles.yaml`'s `pr2-reboot`/`pr2-reboot-implementer` entries — not
the bare `pr2` some test fixtures use as a project-key literal). The
last 20 `required_correction` fields per project (by `created_at DESC`)
were read and distilled by hand into the recurring classes each
checklist file lists; the db was never written to.

## Post-merge step (not done here)

Per the issue: removing the Coordinator's interim handoff file,
`handoffs/reviewer-fix-small-corrections-20260924.md`, happens after
this candidate merges, not in this change.

## Live check after activation

One `reviewer_fixes` row (the `reviewer-fix` receipt) should appear per
project within a day of activation whenever a Reviewer actually takes
the bounded-fix path — i.e. this candidate should not change that rate;
it only adds a checklist pointer to launch text. Check with (read-only):
`sqlite3 -readonly ~/.local/share/hermes-orchestrator/state.db "SELECT
project_key, count(*) FROM reviewer_fixes WHERE created_at >=
datetime('now','-1 day') GROUP BY project_key;"` (exact column names per
`src/hermes_orchestrator/migrations/0036_reviewer_fix_publication_intent.sql`
and `0037_reviewer_fix_owner_lease.sql`).

## Verification

From the worktree:

```
RUN="tests/test_seat_packages.py"; uv run pytest ${=RUN} -q -p no:cacheprovider
```
45 passed.

Wider sweep (seat-package/role-package/prompt-rendering suites, run
together to check for incidental regressions from the new composition
step):
```
tests/test_seat_packages.py tests/test_review_contract.py tests/test_launch_packages.py
tests/test_operating_model_prompts.py tests/test_role_bindings.py tests/test_role_topology.py
tests/test_merger_prompt.py tests/test_claude_merger_delivery.py tests/test_claude_seat_adapter.py
tests/test_role_packages.py tests/test_role_reconcile.py tests/test_role_runtime_adapters.py
tests/test_runtime_adapters.py tests/test_takeover_continuation.py
```
478 collected, 475 passed, 3 failed. All 3 failures reproduce identically
with this candidate's diff stashed out (verified with `git stash` against
this exact worktree, then restored): `test_merger_prompt.py::
test_prompt_is_one_operational_paragraph` and two in
`test_takeover_continuation.py` (`TypeError: work_context() missing 1
required keyword-only argument: 'slot_limits'`) — pre-existing on this
branch's base, unrelated to this change.

`ruff check src/hermes_orchestrator/seat_packages.py tests/test_seat_packages.py`:
all checks passed. No new `.py` files were added, so `ruff format` was
not run.

## Caveats

- The checklist pointer line's wording ("the Reviewer appends one line
  there...") is identical for both roles for simplicity; only the
  Reviewer is expected to append, the Builder critic only reads.
- Checklist existence is checked against `settings.repo_root` directly
  (not through the activated-runtime-preferring `prompt_resolver`, which
  only knows how to resolve under `prompts/`). This matches how
  `docs/review-contract.md` is already referenced by literal path in
  `prompts/claude-lead.md`'s own static text, and keeps the resolution
  simple as the issue asks; it means a seat launched against a stale
  checkout could see a slightly stale pointer existence-check, exactly
  like every other repo-relative doc reference already in these prompts.
- The two seeded checklists are a first pass distilled by hand from the
  last 20 `required_correction` strings per project; they are meant to
  grow by the Reviewer's own one-line appends, not to be exhaustive now.
