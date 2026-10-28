# Compose question cards (web UI bug fix)

**Cause.** A composed task's operator questions (`compose/questions.py`) are workflow questions of kind `approval` with `body.compose` set (`"ask"`, `"plan"`) and no `body.gate`. `QuestionCard.tsx` picked titles and bodies by `body.gate` only, so these questions rendered as a bare "Approval" card with no text and no usable buttons.

**What each component renders now** (`composeOf(question)` detects the two kinds):

- `QuestionCard` (Questions page), compose ask: title "Question from the orchestrator", the question text, one button per option, and a "Your reply" box with Send reply.
- `QuestionCard`, compose plan: title "Plan approval", `summary_plain`, "Plan: `<path from plan_ref>` at `<plan_commit[:12]>`", a comment box, and Approve, Comment (disabled until there is text) and Stop (confirmed first: it cancels the task).
- `ChatQuestionCard` (chat, dock): the same body. One-tap choices are the options (ask), or Approve and Stop (plan). "More…" opens `/questions/<id>` for a typed reply or a comment.
- Compact chat row: the preview is the ask's question or the plan's summary. The action is "Answer", which opens the question page.
- `questionLabel` and `workflowTitle` return the two titles above.

**Answer shapes** (POST `/api/questions/{id}/answer`, body `{answer}`), matching `compose.questions.validate`:

- ask: `{action: "answer", choice}` with `choice` one of `body.options`, or `{action: "answer", text}` with text trimmed, non-empty and at most 2000 characters (`COMMENT_MAX`). Never both.
- plan: `{action: "approve"}`, `{action: "stop"}`, or `{action: "comment", text}`. No other keys (`_keys`), and the text follows the same rules as above.

These are the same answers as Telegram's buttons (`channels/render.py` `_compose_callback`).

**Inbox title (`inbox.py`).** `_workflow_title` checks `body.compose` before `body.gate`. A Home row now reads "A plan is ready for your approval" (plan) or "The orchestrator has a question" (ask), not "An agent has a question".

**Tests.**

- `web-ui/src/components/QuestionCardCompose.test.tsx`: 10 vitest tests built on the two real bodies (`q_788af14a49ab`, `q_01d356df4619`). They cover rendering, the exact posted bodies, empty-text guards, the Stop confirmation, and the chat and compact cards. They were written first and failed 10/10 before the fix.
- `tests/e2e/test_compose_questions.py`: asserts both inbox titles through `/api/inbox/items`. The committed artifact is unchanged.

**Out of scope.** The compose `cap` and `idle` questions still have no web body or buttons.
