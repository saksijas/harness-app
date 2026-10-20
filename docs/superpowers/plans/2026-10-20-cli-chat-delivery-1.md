# Plan v1: CLI-style Chat, delivery 1: shared size tokens and Chat test data

Status: approved by the operator (2026-10-20). Design: [CLI-style full-width dashboard](../specs/2026-10-20-cli-style-full-width-dashboard-design-chat-every-page.md). Five-delivery plan: [2026-10-20-switchboard-cli-style-chat.md](2026-10-20-switchboard-cli-style-chat.md).

**Summary:** Adds six shared size tokens to the dashboard's token block and a check that keeps them there. Nothing on screen changes. Adds one Chat test world (messages, tables, crew, decisions, timed history) with a pytest artifact and a small browser check. Commits the CLI-style Chat design and its five-delivery plan under `docs/superpowers/`.

**Scope:** foundation only. No Chat layout, `›`/`●` rendering, tables, footer, drawer, `c` key, decision lines, ETA logic or Telegram change; those are deliveries 2 to 5. No component and no CSS rule outside the token fence changes.

Stay clear of the inline-mockups delivery (branch `sb/t_d976eda7232c`): `core/service.py`, `core/models.py`, `core/migrations.py`, `web/api.py`, `web/models.py`, `workflow/*`, `tests/telegram_fakes.py`, `tests/e2e/m4_harness.py`, `tests/e2e/artifacts/m3b_flow.e2e.json`. No migration, no API field, no Core method. The seed writes rows with raw SQL like `tests/e2e/p2e_tasks.py`.

## A. Shared size tokens

File: `switchboard/web-ui/src/styles.css`, token fence only. These go in the first (dark, default) `:root` block after `--tap`, fenced `/* CLI Chat Task 1 */` … `/* end CLI Chat Task 1 */`. The light blocks are not touched.

- `--gutter: var(--s4)` (16px); `var(--s5)` (24px) at min-width 1024px. Side padding of every full-width page (delivery 2).
- `--line-gap: var(--s1)` (4px). Space between lines inside one turn (delivery 2).
- `--turn-gap: var(--s3)` (12px). Space between turns (delivery 2).
- `--glyph-col: 2ch`. Width of the `›`/`●` prefix column (delivery 2).
- `--footer-h: var(--tap)` (44px). The footer status line (delivery 4).
- `--drawer-w: var(--panel-w)` (20rem). The Crew drawer on desktop (delivery 4).

Put the `--gutter` override in `@media (min-width: 1024px) { :root { --gutter: var(--s5); } }` inside the token fence, before `/* end tokens */`. Add a header comment line naming the CLI Chat tokens and pointing at the design doc.

## B. Chat test data

Directory: `switchboard/tests/e2e/`. In `look_server.py` add a fenced block `# CLI Chat Task 2` … `# end CLI Chat Task 2` with `seed_cli_chat(core: Core) -> dict[str, Any]` and the route `POST /_test/cli_chat_world`. It seeds once per server, a second call returns the same ids, and the route calls `chat_world()` first. Add a docstring paragraph for it.

World contents:

- **Turns** (`core.record_message`, web channel) alternating `user_to_orch` and `orch_to_user`:
  - a one-line question and reply;
  - a multi-line reply with a list, inline code and a fenced block;
  - a small table (3×3) and a wide table (8 columns with a long unbroken cell);
  - HOSTILE text in a table cell and on a line;
  - one long unbroken word (the `LONG_TITLE` pattern);
  - two user lines in a row;
  - a whitespace-trimmed Markdown reply.

  The first user message starts with `CLI chat:`.
- **Crew** per browser project `{phone|desktop}`, tagged: one running run with a recent step, one waiting on an open question (needs you), one idle/up-next task.
- **Decisions:** a plan approval (`_plan_gate_question`), a permission request (`core.raise_question(run, "permission", …)`) and a free-text question, one of them with a hostile title.
- **Timed history:** three finished Deliver workflows with fixed step times (plan 6 min, build 18 min, review 9 min, from `AT`) and one in progress (plan done, build running since a fixed time).
- **Return:**

  ```
  {"marker", "turns", "tables": {small, wide},
   "crew": {phone|desktop: {running, needs_you, idle}},
   "decisions": {plan, permission, text},
   "eta": {done: [wf ids], live: wf id}}
  ```

## C. Docs

The design doc, plus `docs/superpowers/plans/2026-10-20-switchboard-cli-style-chat.md` listing the five deliveries, each with its files, checks and dependencies:

1. tokens and test data;
2. full-width pages and the `›`/`●` thread;
3. monospace tables;
4. footer status line, Crew drawer, `c` key;
5. one-line decisions, ETAs, Telegram plain text.

Add a README index entry, a CHANGELOG `### Added` line under `[Unreleased]` and a dated ledger estimate line. (The approved spec is already on this branch, so don't write a second design doc.)

## Files

- `styles.css`
- `src/tokens.test.ts` (new describe, written first)
- `tests/e2e/look_server.py`
- `tests/e2e/test_look_cli_chat.py` (new, written first)
- `tests/e2e/artifacts/look_cli_chat.e2e.json`
- `web-ui/e2e/look-cli-chat.spec.ts` (new, written first; the name must sort after `look-chat.spec.ts`)
- `web-ui/e2e/screens/look-cli-chat-d1-{dark,light}-{phone,desktop}.png`
- the docs above

## Order of work (tests first, AGENTS.md)

1. Docs.
2. A failing token test in `tokens.test.ts` that reads the fence as `css.slice(0, css.indexOf("/* end tokens */"))`, asserts each name and value exactly, once in the first `:root` and not in the light blocks, plus the 1024px override.
3. The tokens; `pnpm run check` passes.
4. The failing pytest E2E: `test_turns_and_tables`, `test_crew_and_decisions`, `test_timed_history`, each ending with `write_world_artifact(w, "look_cli_chat", …)`.
5. The seed and route. Run once with `SWITCHBOARD_UPDATE_ARTIFACTS=1`, then without, and commit the artifact.
6. The browser check: `needChromium()`; seed `"/_test/cli_chat_world"`; for each scheme on `/app/chat`, the Orchestrator heading, the `CLI chat:` marker and the table header text; computed tokens (`--gutter` 16px phone / 24px desktop via a probe's `padding-left`, `--footer-h` 44px, `--drawer-w` 320px); `checkPage`; `shoot(page, "cli-chat-d1", scheme, who)`.
7. Full runs, docs index/changelog/ledger, push.

## Checks

`uv run pytest -q tests/e2e/test_look_cli_chat.py`, then `uv run pytest -q`; `uv run ruff check .`; `pnpm run check`; `pnpm run e2e:look`; `pnpm run build`; the eval `gate_paths` check.

## Risks

- The shared Look world shifts other specs' counts, so tag crew per project, use unique titles, and if a spec breaks change the seed, never the other spec.
- Seed order is handled because the route calls `chat_world()` first.
- Tokens may differ from the brainstorm plan (operator-approved; record them in the docs).
- Merge conflicts are avoided by the fenced edits.
- `--glyph-col: 2ch` depends on the font.
- Times come from `AT`, not `core.now()`, in the artifact.
