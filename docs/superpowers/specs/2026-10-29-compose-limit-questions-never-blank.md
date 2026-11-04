# Compose limit questions never render blank

**Bug.** #121 made a composed task's `ask` and `plan` questions render. The
others still showed a blank card when the operator tapped Answer. Live
example: workflow question `q_acbb3a7e4b06`, kind `approval`, body
`{"compose":"idle","actions":["resume","stop"]}`. Its body had no text, and
the dashboard knew only `ask` and `plan`, so the card had a bare title and no
buttons. `compose/questions.py` raises three more kinds:

- `raise_cap_tx`: `compose: cap` (the turn cap; Extend or Stop), kind `approval`;
- `raise_idle_tx`: `compose: idle` (nothing runs, waits or asks; Resume or Stop), kind `approval`;
- `raise_budget_tx`: `compose: budget` (the budget cap; Extend or Stop), kind
  `failure` with `error_kind: budget`.

**Goal.** Every compose question, including one the dashboard does not know
yet, shows a title, a sentence or its facts, and one button per action that
posts an answer `compose.questions.validate` accepts.

## Ways it could fail (written before the code)

1. The card is blank: a bare title, no sentence, no buttons (the bug).
2. A row raised before this change (no `summary_plain`) still says nothing.
3. A button is missing for one of `body.actions`, or an answer is not exactly
   `{action}` (`validate` refuses extra keys for the limit kinds).
4. Stop, which cancels the task, goes without a confirmation.
5. The budget question, a `failure`, keeps a manual run's words ("Stop: the
   worktree is kept") or a delivery's Retry and Take over.
6. An unknown compose kind renders nothing.
7. The new body text carries a third-party title (a Linear or GitHub issue's
   own title) that the API deliberately hides.
8. Old keys (`turns`, `turn_cap`, `detail`, `cap`, `actions`) go missing and
   break Telegram or old rows.

## Server (`switchboard/src/switchboard/compose/questions.py`, `inbox.py`)

- `_raise_tx` adds `task_id` and `task_title` to every compose body.
  `task_title` is `agent_title(task)`, the same title the API's
  `question.task_title` shows, so a Linear task reads `Linear issue ENG-1` and
  never the issue's own title (failure mode 7; `test_api_linear` pins it).
- `summary_plain`, one sentence per kind:
  - idle: "Every agent on <title> is idle and nothing is waiting. Resume the task or stop it?"
  - cap: "<title> used <turns> of its <turn_cap> orchestrator turns. Extend the turn limit or stop the task?"
  - budget: "<title> spent <used> of its <cap> <cap word>. Extend the budget or stop the task?"
    (Core's `caps.fmt` and `caps.CAP_WORDS`, e.g. "$1.20 of its $1.00 cost cap")
  - ask: its cleaned question text. Plan already had `summary_plain`.
- Every existing key is kept. Telegram's rendering is unchanged.
- Home's row titles (`inbox._COMPOSE_TITLES`): cap is "A task reached its
  turn limit", idle is "A task is idle". The budget row already reads "Over its
  budget".

## UI (`switchboard/web-ui/src/components/QuestionCard.tsx`)

`QuestionCardCompact` is `ChatQuestionCard` with `compact` in the same file.
`InboxList.tsx` renders the server's `item.title` (fixed above) and
`pages/Questions.tsx` renders `QuestionCard`, so neither needed a code change.

- **Kinds.** `composeOf` returns any `body.compose` of a workflow question of
  kind `approval` or `failure`. `ask` and `plan` keep their own parts; every
  other kind goes through the new limit parts. The budget question no longer
  goes through the delivery's failure parts (failure mode 5).
- **Titles.** `COMPOSE_TITLES` adds idle "Task idle", cap "Turn limit
  reached" and budget "Budget reached". `questionLabel` uses the same titles.
- **Summary.** The card shows `summary_plain`. A row without it gets a
  built-in sentence: idle and cap are built from the task title and
  `turns`/`turn_cap`, and budget uses `body.detail` (failure mode 2).
- **Buttons and answers.** There is one button per `body.actions`, labelled
  Extend, Resume or Stop as in Telegram (`LIMIT_LABELS`). Any other action is
  shown in sentence case (`go_ahead` becomes "Go ahead"). Each button posts exactly
  `{"answer": {"action": "<action>"}}` to `POST /api/questions/<id>/answer`.
  Stop asks for confirmation first ("cancels the task and stops its agents").
  The first action that is not Stop is the primary one.
- **Chat card.** One tap per action (`complete: true`), the sentence in the
  body. The compact row shows the sentence as its preview and offers Answer, not
  Open, for the budget question too.
- **Unknown kinds (fallback).** Titled "Task question (<kind>)". The card shows
  `summary_plain` if present, then the body as key/values in a `<dl>`, without
  `compose`, `actions`, `summary_plain`, `task_id` and `task_title`. Values are
  one line, and objects are shown as JSON. One button per action as above. The
  card is never blank (failure mode 6).

## Tests (written first; each failed before the fix)

- `web-ui/src/components/QuestionCardComposeLimits.test.tsx` (vitest, 13
  cases): idle (title, sentence, Resume posts `{action: resume}`, Stop asks
  first); cap (sentence, Extend posts `{action: extend}`); budget (title,
  sentence, only Extend and Stop, no "worktree is kept"); old idle, cap and
  budget rows without `summary_plain`; an unknown kind (`shrink`: title,
  key/values, "Go ahead" posts `{action: go_ahead}`); chat cards for idle,
  budget and the unknown kind; compact previews.
- `tests/e2e/test_compose_caps.py::test_limit_questions_carry_a_plain_summary_and_their_task`:
  drives a real idle, cap (41 turns) and budget ($1.20 over $1.00) question in
  `ComposeWorld` and reads each body and Home row title through the API.
- `tests/e2e/artifacts/look_cards.e2e.json` regenerated: the idle board card's
  preview changes from "Waiting for your approval" to the idle sentence. No
  other change.

## Results

- `pnpm test`: 111 files, 1227 tests passed. `tsc`, `pnpm build` and ruff
  pass.
- Touched tier (`switchboard.devtools.testsel touched`, not escalated):
  180 passed, 4 failed. All 4 fail the same way on a clean checkout of base
  `860a965b`, so this change did not cause them:
  - `tests/e2e/test_m5_harness_smoke.py::test_m5_socket_guard`: a
    `PermissionError` from the agent sandbox, not from the code;
  - `tests/e2e/test_p1_report_model.py::test_digest_buckets`: the committed
    `p1_report_model` artifact differs;
  - `tests/e2e/test_p1_report_surfaces.py::test_digest_markdown`: the
    committed `p1_report_surfaces` artifact differs;
  - `tests/e2e/test_p2e_home.py::test_home_and_task_list`: expects "An agent
    has a question" where Home says "The orchestrator has a question".
- These four need their own follow-up. Running the full suite (`gh workflow run ci`) is
  the operator's call.

## Commits

- `aba65896` Compose limit questions never render blank (idle, cap, budget, unknown)
- this plan document
