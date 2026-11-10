# CC8 No "shall I…?" at turn end: execution record

**Date:** 2026-11-04. **Branch:** `cc8/s1` (worktree `.worktrees/cc8`, off `origin/reviewfb/s1` c36e1f5a, PR #176 open, stacked on #175). **Execution:** native, task by task, TDD, each task's diff reviewed before the next. **Spec:** `docs/superpowers/specs/2026-11-04-cc8-turn-end-nudge-design.md`. **Plan:** `2026-11-04-cc8-plan.md`. **Migration:** none.

## Commits

| Task | What | Commits |
|---|---|---|
| — | spec and plan | c8578792 |
| 1 | `core/turn_end.py` classifier (permission, options, recommendation), `turn_end` settings, SENSITIVE | ac0ae08b |
| 2 | `core/turn_nudge.py`, the hook in `RunManager.turn_finished`, routed-ask marks in `tool_use` and `question` | 0fe695b9 |
| 3 | E2E world, README, HOW-IT-WORKS §5m, config example | 4cb6fcbb |
| — | review fix: an interrupted turn is never nudged; this record | see the PR |

## Defaults chosen (operator: "don't wait on me")

- `turn_end.nudge: true`, `max_nudges_per_run: 3`, `max_nudges_away: 5` (each 0..20); `turn_end` SENSITIVE in `change_config` (flagged, never denied).
- **Away** = no dashboard stream open (the attention gate's `Presence`). Switchboard has no quiet hours and no Telegram presence today, so this is the only existing signal.
- **Who:** composed `build` agents (their current run), manual runs whose persona capability is `build`, and plan-mode runs. Not: composed review/read/research agents, helper children, jams, workflow step runs (the engine reads their output), runs whose snapshot role is `review`, the orchestrator's chat (not a RunManager run).
- **Routed questions:** a `decision` question through `RunManager.question` (AskUserQuestion on Claude and Codex), an `AskUserQuestion` or `ask_orchestrator` tool call in the turn, a pending run question, or a pending compose `ask` for this agent (the orchestrator's `ask_operator(agent=…)`).
- **The nudge continues the turn:** status stays `running`, no idle, no `run_idle`, no composed `on_idle`, no Unread item and **no `run.turn_source`**, so "who started this turn" (Pair Task 4, 057) is unchanged. Recorded as `run.nudged {match, phrase, sentence, n, away}` (`match`, not `kind`: `events_for` merges the row's own `kind`), a `[core]` run message and a transcript entry.
- **Once per turn** by events (a nudge newer than the last idle), so a restart keeps both the count and the rule. Never after an interrupt, under crew's stop-all, while moving accounts, or during a 030 hand-off (030 runs first).
- **Classifier choices:** only the closing counts; code, inline code and quoted lines are dropped; trailing courtesy (≤ 3 words) is skipped. "Let me know if you have any questions" and "let me know if anything breaks" do not match; a recommendation about a follow-up, a separate PR or later work does not match (builders are told to list out-of-task findings); "Recommended: X. Done: …" does not match.
- The nudge text is a Core message, not the prompt or the tool list: no pin update.

## Tests

- `tests/test_cc8_turn_end.py` (36: 18 real phrasings that match, 15 that must not, phrase/sentence, texts and caps, settings and SENSITIVE).
- `tests/test_cc8_turn_nudge.py` (11: one nudge then a real idle; no turn source; cap 3; off; a decided turn; planner yes, reviewer no; step run no; AskUserQuestion no (one turn only); pending question no; away text and cap 5; interrupted no).
- `tests/e2e/test_cc8_turn_end_nudge.py` (4: a composed builder's "Shall I add tests?" gets exactly one nudge, stays running, no compose wake and no brain wake, then idles normally; a review agent never; an AskUserQuestion turn never; away text and the cap).
- Neighbours by name: runs, interrupts, manual stall, budget caps (103 with Task 2's); compose agents, 057 wake cost / config / slim / spend, compose handoff, wake classes, compose wakes, attention rules / store / callers / inbox, config changes, config, jam session, compose questions, operator ask (264 passed, 2 failed); docs (153 passed, 1 failed). ruff check clean.
- Failing on the base already (checked in a detached worktree of `origin/reviewfb/s1`): `test_compose_questions::test_compose_questions` and `test_operator_ask::test_orchestrator_initiated_connector_write_asks_allow` (timed out waiting for a connector approval), and `test_docs_v1_1::test_how_it_works_states_the_latest_schema` (left to #175, as 038 recorded).

## Not live-checked

- No live daemon run: a real Claude or Codex session receiving the nudge mid-reader (Claude's pump, Codex's notifier) was exercised only through the fake runtimes; 030's context-use ask sends the same way from inside the reader.
- The false-positive rate on real transcripts was not measured; the phrase table is from typical phrasings, not mined from the operator's database.
- Away detection with the dashboard open on a phone in the background (the stream stays open) reads as present.
