# Builders decide routine questions themselves

Date: 2026-11-02. Task t_df7b0cc2c92d (Improve finding: Builder agents on
harness-app asked the operator 45 decision questions across 14 tasks in 14
days). Plan only; nothing is built until the operator approves it.

## Problem

Builders brought the operator choices they could have made themselves:

| Category | Example from the finding | Who should decide |
|---|---|---|
| A. Tests that cannot run locally | "Five Playwright suites drive Deliver (m4, m5, m4r, m4l, p2b) ... CI runs them all and I can't run them" | Builder: run the touched tier, list what was not run; CI by hand is the gate |
| B. Test fallout from a removal the brief asks for | "Removing Deliver breaks 207 test files (~1140 tests) ... even tests of surviving features" | Builder: delete the removed feature's tests, port surviving tests to the replacement harness; report a proposed split to the orchestrator if the fallout changes the size of the work |
| C. Review findings outside the brief | "plain open_task has no per-message guard; a replayed message can open a second composed task" | Builder: fix it if this change caused it or the fix is small and in files it already touches; otherwise note it as a follow-up. Ask only if it is a real risk call |
| D. Compat / shape choices with a repo convention | keep a shim or remove it, migrate history rows or keep them, fence markers | Builder: follow the repo convention, record the choice |

Only scope, risk (security, data loss, irreversible), money and the
operator's taste should reach the operator.

## Root cause

1. **Where the 45 came from.** `improve/asks.py:286-295` counts a run's
   `decision` question under the run's grant role; the role is "builder"
   only for a workflow step run (`core/runs.py:2554`, `grant_role`; a run
   with no step is "manual"). These were Deliver build steps, which got
   `AskUserQuestion` (`runtimes/claude.py:1038-1045`) and a prompt that sent
   "scope changes, risk acceptance" there (`workflow/prompting.py:54-59`,
   `ROUTINE_ON`; `docs/reference/deliver-prompts/build-v1.md:38`). Nothing
   in that prompt said which choices were the builder's own.
2. **That path is gone, but the questions have a new route.** #120 (031
   Task 14, 2026-10-27) removed Deliver. Build work is now a composed task.
   Its agents cannot call `AskUserQuestion` (`runtimes/claude.py:1042`, F11).
   They ask the orchestrator with `send_to_peer` (`compose/agents.py:84-99`,
   `RULES`), and the orchestrator may pass the question on with
   `ask_operator`. Asks counts that as "questions from composed tasks"
   (`improve/asks.py:306-311`), with no role at all.
3. **No layer says what a builder decides.**
   - `compose/agents.py` `ROLE_TEXT["build"]` / `RULES` cover how to ask
     but not when not to.
   - `compose/prompt.py` `COMPOSE_RULES` says "ask_operator only for scope,
     risk, money or taste". It has no examples, so the orchestrator reads
     test fallout from a removal as "scope" and forwards it.
   - The Builder persona (`personas_seed.yaml:26-39`) and the manual-run
     build text (`core/runs.py:415`) say only "Ask with AskUserQuestion when
     a product decision is needed".
   - `AGENTS.md` has the facts (touched tier, CI by hand, exit 3 escalation,
     `history_delivered` / `kind_step` for the Deliver fallout) but no rule
     that turns them into decisions. Builders read "report it so the
     operator can start the full run" as "ask the operator".

## Proposed changes

1. **`AGENTS.md`: new section "Decisions you make yourself"** (fenced
   `<!-- builder decisions -->`). Every composed and manual agent reads it as
   `repo_instructions_untrusted` (`workflow/repo_instructions.py`), at the
   trusted base, so it takes effect once merged. Contents:
   - Default rule: if a choice can be undone, sits inside the brief and has
     a repo convention or an obvious safest option, make it, record it under
     **Decisions** in your report (and in your notes), and carry on.
   - A: a suite you cannot run locally (Playwright, the full suite, live
     tests): run the touched tier, list the suites you did not run and why
     in the report. Exit 3 is a line in the report, not a question.
   - B: fallout from a removal the brief asks for: delete the removed
     feature's own tests and artifacts; port tests of surviving features to
     the replacement world (`ComposeWorld`, `history_delivered`,
     `kind_step`); regenerate artifacts. If the fallout is far larger than
     the brief expects, send the orchestrator a proposed split (what lands
     now, what follows) and keep going on the first part.
   - C: a review finding outside the brief: fix it if your change caused it,
     or if the fix is small and in files you already touch. Otherwise record
     it as a follow-up (file, risk, suggested fix) in the report. Raise it as
     a question only when shipping without the fix is a real risk.
   - D: compat and shape choices: follow the nearest existing convention
     (fences, migrations, history rows) and name the precedent you used.
   - Ask only for: changing what the brief asks for, security or data-loss
     risk, irreversible steps, money, and UI or wording taste. Every question
     carries your recommended option and what you will do if nobody answers.
2. **`compose/agents.py` `RULES`** (Core's, so it applies on every repo).
   Add one sentence: "Decide routine choices yourself (tests you cannot
   run, test fallout from a change the brief asks for, findings outside the
   brief, repo conventions): record each under Decisions in your report.
   Ask the orchestrator only for scope, risk, money or taste, with your
   recommendation and what you will do meanwhile."
3. **`compose/prompt.py` `COMPOSE_RULES`** (eval gate path). Extend the
   "Agents ask you" rule:
   - answer an agent's routine question yourself with `message_agent` and
     `note` the decision;
   - give A–C as examples that are *not* scope (unrunnable suites, fallout
     from a removal the brief asks for, out-of-brief findings become
     follow-ups);
   - before `ask_operator`, check that the agent sent a recommendation, and
     pass it on.
   The text before "Example" must keep avoiding the F22 words.
4. **Builder persona and manual-run text.** `personas_seed.yaml` builder
   `instructions` and `core/runs.py:415` get the same one-line default rule
   ("decide routine choices yourself and record them; ask only for scope,
   risk, money or taste"). The seed only affects new databases, so the
   execution record tells the operator how to edit an existing Builder
   persona in the dashboard. No migration rewrites their persona.
5. **Optional: attribution, so the next Improve run can measure this.** Let
   `ask_operator` take an optional `agent` (the asking agent's id). Asks
   would then key a composed ask by that agent's capability, so a finding
   reads "from build agents" instead of "from composed tasks". It touches
   `compose/tools.py`, `compose/questions.py` (`raise_ask_tx` body) and
   `improve/asks.py:306`. I recommend it but would ship it as a separate
   commit. It can be dropped without affecting changes 1–4.

## Tests

The tests come first, following AGENTS.md:
- `tests/test_compose_prompt.py` `test_prompt_states_every_rule`: pin the
  new phrases (answer routine questions yourself and note them; unrunnable
  suites, removal fallout and out-of-brief findings are not scope; pass on
  the recommendation). The F22 check stays green.
- `tests/e2e/test_compose_agents.py`: a build agent's first prompt contains
  the decide-routine rule. Regenerate `compose_agents.e2e.json` (it embeds
  `RULES`) with `SWITCHBOARD_UPDATE_ARTIFACTS=1`, and any other artifact
  the touched tier flags (`skip_permissions`, `pair_guards`).
- `tests/test_persona_seed.py`: the builder seed carries the rule.
- If change 5 ships: `tests/test_improve_asks.py` (or the existing asks test
  file) gets a composed ask with an `agent` keyed by its capability, one
  without it keyed as today, and an unknown agent id refused.
- AGENTS.md is prose with no test. It is checked by reading the
  `repo_instructions_untrusted` section of the next composed build agent.
- Run the touched tier only. `compose/prompt.py` is an eval gate path, so
  the PR carries an Eval delta block (`switchboard eval cite RUN`); this
  needs the operator to run the eval.

## Risks

- **Too much autonomy.** Builders might call a real scope cut "fallout"
  and drop coverage quietly. Mitigation: every decision appears under
  Decisions in the report; large fallout still goes to the orchestrator as
  a proposed split; the reviewer and plan approval are unchanged.
- **Prompt length and eval drift.** `COMPOSE_RULES` is eval-gated. Keep the
  addition to about four lines and measure it with the eval set.
- **Seed vs database.** Existing Builder personas keep their old text
  (change 4 reaches new databases only). Changes 1–3 carry the fix either
  way.
- **The finding's own count will not drop at once.** The 45 are history
  from Deliver step runs in a 14-day window. The new route (composed asks)
  is counted separately, so success should be measured on "questions from
  composed tasks" on harness-app (and on build agents if change 5 ships)
  over the next 14 days.
