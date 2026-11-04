# CC8 No "shall I…?" at turn end

**Date:** 2026-11-04. **Roadmap:** CC8 (with 015 W3, Builder turn discipline). **Operator:** asked 2026-11-04, "don't wait on me". **Base:** `reviewfb/s1` (038, PR #176, stacked on 057's #175). **Migration:** none.

## Problem

An agent whose turn ends with "Shall I add tests?" or "I recommend X" sits idle until something wakes it. Since 057 the orchestrator wakes far less often, so an idle "shall I?" now costs hours. Builders are already told to "decide routine choices yourself" (builders decide), but nothing checks it at turn end.

Agents never register hooks: hooks live in operator config behind the agent-config gate. So this is Core's own turn-end handling (`RunManager.turn_finished`), never a hook in an agent's settings.

## Decisions

**D1. Classifier.** `core/turn_end.py`, pure and deterministic, no model call, no I/O. `classify(text) -> Match | None`, where `Match(kind, phrase, sentence)` and `kind` is `permission`, `recommendation` or `options`. It reads only the closing of the turn's final message (the runtime's `result` / last text), after it drops fenced code, inline code and quoted lines (`>`), and trailing courtesy lines of three words or fewer ("Thanks!").
- **permission:** the final sentence, or a trailing run of questions, contains "shall I/we", "should I/we", "want me to", "would you like me to", "do you want me to", "let me know if/whether", "can I go ahead", "ok to proceed", a bare "Proceed?", or an offer "I can … if you'd like/want". A permission phrase must close the message: "Should I add tests? Yes, added 4." does not match. "Let me know if you have any questions/concerns/feedback" and "let me know if anything breaks" are courtesy, not permission, and do not match.
- **recommendation:** "Recommended:", "Recommendation:", "I (would|'d) recommend", "I recommend", "my recommendation is", "I (would|'d) suggest" in the last paragraph (or the last two when the last is a list), not followed by a sentence that says it was done ("done", "I did", "I've applied/implemented/made…"), and not about a follow-up ("follow-up", "out of scope", "separate PR/task/issue", "later", "future"). Builders are told to list findings outside the task in their summary; nudging those would push scope creep.
- **options:** two or more option lines ("Option A", or a lettered/numbered list introduced or closed by "option(s)", "either", "which", "choose", "prefer", "approach") in the last two paragraphs, and no choice phrase ("I chose", "I went with", "I picked", "going with", "Decision:", "I'll go with", "I implemented").
Order: permission, then options, then recommendation. The table of real phrasings is the test (`tests/test_cc8_turn_end.py`).

**D2. Who is nudged.** Build and plan runs only:
- a composed agent of capability `build` (not ended, its current run);
- a manual run (no `step_id`, not composed) whose persona capability is `build`, or whose task mode is `plan` (the planner).
Never: composed `review`, `read` or `research` agents, helper children, jams, Pair runs, workflow step runs, the orchestrator's own chat (not a RunManager run).

**D3. What is already routed is never nudged.** No nudge when, in this turn, the run asked a `decision` question (AskUserQuestion on Claude, the same on Codex, through `RunManager.question`) or called `AskUserQuestion` or `ask_orchestrator`; when the run has a pending Switchboard question; or when its composed task has a pending compose `ask` question for this agent (the orchestrator's `ask_operator(agent=…)`, the 031 operator ask). The operator's own message to a run is never a nudge trigger by itself.

**D4. Core's response.** On a match Core sends one message into the same live session, queued, as the continuation of the same turn:
> You ended by asking permission for work that's in scope. Decide and do it now, or say exactly what you need from the operator and why only they can decide.

followed by `Your message ended with: "<sentence>"` (at most 200 characters). The run stays `running`: no idle status, no `run_idle` notice, no composed `on_idle`, no Unread item, no `run.turn_source` event (so 057's and Pair Task 4's "who started this turn" reading is unchanged). It is recorded as a `run.nudged` event `{kind, phrase, sentence, n, away}`, the transcript line `[core] …` and a system transcript entry.

**D5. Limits.** At most once per turn: the turn that a nudge started is never nudged (the next idle is a real idle). At most `turn_end.max_nudges_per_run` per run (default 3), counted from `run.nudged` events, so a restart keeps the count. After that the turn ends as usual. Never a turn someone interrupted (a `run.interrupted` since the last idle). Not under crew's stop-all (only the operator's words reach a run then), not while the run is moving accounts, not during a context hand-off (030 runs first).

**D6. Away mode.** The away signal is the attention gate's dashboard presence (`attention_store.presence_of(core)`): no dashboard stream open means the operator is away. There are no quiet hours and no Telegram presence in Switchboard today, so presence is the only existing signal. Away: the stronger text and up to `turn_end.max_nudges_away` (default 5):
> The operator is away and will not answer for hours. You ended by asking permission for work that's in scope. Decide and do it now, or say exactly what you need from the operator and why only they can decide. Do not stop again to ask for anything you can decide yourself.

**D7. Config.** `turn_end:` in `switchboard.yaml`: `nudge: true` (default), `max_nudges_per_run: 3` (0..20), `max_nudges_away: 5` (0..20). `turn_end` is SENSITIVE in `change_config` (flagged, never denied).

**D8. 057.** A nudge is a Core message to a live session, never an orchestrator wake: no `compose.wake`, no `run_idle`. The orchestrator hears only the idle that follows the nudged turn, as it would have heard the first.

## Not changed

The prompts and the tool list (no pin update), migrations, hooks and agent settings, the orchestrator.
