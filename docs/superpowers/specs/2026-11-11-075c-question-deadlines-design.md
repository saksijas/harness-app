# 075c: question deadlines and low-risk auto-answers

Date: 2026-11-11. Phase 4 item E. Operator decision: only low-risk questions auto-answer.

## What

A composed task's `ask_operator` question can carry three optional fields:
`deadline_minutes` (1 to 1440), `default_answer` (one of its options) and `risk`
(`low` or `normal`, `normal` by default). Core stores them in the question's body, along
with `deadline_at`.

- **Reminder.** At half the deadline, Core sends one reminder through the notice path.
  This is a task-less interrupt, so it never replaces the question's own item. The reminder
  goes even when auto-answer is off.
- **Auto-answer.** At the deadline, if `questions.auto_answer_low_risk` is on and the
  question passes the exclusion list, Core answers with the default through
  `RunManager.answer`: `by=core`, `via=deadline`. That is the path an operator's answer
  takes, so it is compare-and-set and the first answer wins. Core then records
  `question.auto_answered` (by, answer, question, why, task) and posts one quiet notice:
  "Auto-answered '<q>' with '<default>' (deadline passed). Reply to change it." The task's
  wake and its notebook line say that Core answered, not the operator. If the question is
  excluded, or auto-answer is off, Core records `question.deadline_passed` once with the
  reason.
- **Correction.** The operator may answer later: on the card, by a Telegram reply to the
  notice (which names the question), or by a reply to the question. That answer is
  validated as an answer to the question. Core records `question.corrected`, adds a
  notebook line and sends a `compose.answered` wake telling the orchestrator to pass the
  correction to the agent that asked. Core's answer stays on the question's record.
- **Daemon down or asleep.** A question that reaches its deadline without having been
  reminded is never answered then. This happens when the daemon was down (`on_startup`),
  when a laptop slept through both the 50% point and the deadline with the process still
  running, or when a startup grace failed (`sweep`). The question gets a reminder and a
  fresh 15-minute deadline (`question.deadline_grace`). Core answers only on a later tick.
- **UI.** `QuestionCard` shows "Deadline in N min · Default: X", plus "(low risk: Core may
  answer with it)" only when the server sends `auto_answer_eligible`. That flag is computed
  from `questions.auto_answer_low_risk` and `refusal()`, never from the agent's label. Once Core has answered, the card shows the
  auto-answer line and the answer controls, so the operator can correct it.

## Why

Low-risk questions should not stall a task overnight. The danger is Core speaking in the
operator's name, so Core enforces the exclusions itself and never trusts the agent's
label alone.

## Decisions

- **Exclusions are enforced in Core** (`workflow/deadlines.refusal`), in three layers:
  - Excluded kinds: permission, decision, failure (which covers the budget and turn caps)
    and routine.
  - Source checks: only a workflow `approval` with `body.compose == "ask"` and actions
    `["answer"]` is eligible. Every gate is excluded (plan, agent_config, stack_config,
    hook_config), and so is every other compose question (plan, cap, idle, budget, wakes).
  - Label and default: the risk must be `low`, and the default must be one of the options.
  - Topic words: the question, options, default, why and recommendation are checked for
    push/merge/publish, money, data, deletes, credentials, permissions, plan approval and
    CI/config words. The word lists are broad on purpose: a false match only means the
    operator answers.
- **A second check in the answer path.** `RunManager.answer` checks the list again for any
  answer `via=deadline`, and checks the `auto_answer_low_risk` flag too. Only `by=core` may
  use that path.
- **Residual risk, stated plainly.** For a free-text ask, the topic words are the only
  guard. "Proceed with step 4?" labelled low may be auto-answered "Yes" when step 4 is a
  push or a delete, and no question kind can capture free text. The real safeguards are the
  downstream gates, which Core's answer never opens:
  - A plan waiver needs the operator's answer: `waive_plan_on_answer_tx` refuses
    `answered_by="core"`, and a test pins this.
  - The push-to-CI Allow is a separate store (`orchestrator/push_ci`).
  - Merges stay the operator's.
  - Permissions are a separate question kind.
  - The secrets scan, no force-push and no push to the default branch still hold.

  The operator turns auto-answer on knowing a low-risk ask can move work forward up to
  those gates.
- **The default must be one of the options.** This is stricter than free text, and it
  means Core's answer is always a choice the agent offered.
- **No migration.** The deadline state is kept in the question body, written with a
  compare-and-set on the raw body as `routine.escalate_routine` does. The fields are
  `deadline_at`, `deadline_reminded`, `deadline_grace` and `deadline_done`.
- **Plan-cap safety.** Core's answer never renews the turn cap, and it never counts as
  the operator's for a plan waiver (`OPERATOR_ANSWERED_BY`) or for 033's preference
  signals (they read `user`/`operator` only).
- **How the correction reaches the agent.** It goes through the task's orchestrator wake,
  the same route the original answer took. Composed agents never talk to the operator
  directly.

## Tests

`tests/test_075c_question_deadlines.py`:

- Field validation.
- The reminder fires once at 50%, and also fires with auto-answer off.
- A low-risk question is answered at the deadline, with its event, notice, wake and
  notebook line.
- The operator's earlier answer wins, including a lost race.
- A late answer becomes a correction, is validated, and is never the orchestrator's.
- Startup grace applies, and a question before its deadline is left alone.
- Each of 38 exclusion cases is refused even when labelled low.
- An excluded ask is never answered by the sweep.
- The answer path refuses an excluded Core answer.
- The tool schema and the prompt text carry the new fields.
- Auto-answer is off by default.

`web-ui/src/components/QuestionCardDeadline.test.tsx`: the countdown and default, and the
auto-answered line with the correction post.
