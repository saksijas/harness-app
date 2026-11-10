# Direct mode: no plan when the operator points at the work

Date: 2026-11-05. Status: approved by the operator on 2026-11-05:
*"if i send gh link with PR or tell them look at this no planning is needed
only getting context and then spawning subagent development"*.

## Today

Core gates every composed publish on an approved plan. `push_branch`,
`open_pr` and `finish(pr)` call `approval.publish_gate`; outside the
operator's own message it runs `_plan_refusal`, which refuses with
`no approved plan for task …` until the operator approves a committed plan.
The orchestrator's rules (compose/prompt.py `COMPOSE_RULES`) tell it to
`request_plan_approval` first. The one bypass is the repo's
`auto_approve_plan` (`approval.auto_approve_tx`, `compose.plan_auto_approved`).

On the operator's own message the plan check is already skipped, but only
for that one call: the build agents finish later, on task-event wakes, and
their push is refused for want of a plan.

## The change

### 1. A waiver, from the operator's message only

- `open_task` takes `plan: "ask" | "skip"` (default `ask`); so does
  admission (`admit.admit_composed`, `admit.admit_brief`) with the wake that
  asks.
- New tool `waive_plan {task}` waives the plan of an existing composed task.
- Core accepts `skip` / `waive_plan` **only while the orchestrator handles
  the operator's own message** (`operator_ask.asked(wake)`: a
  `user_message` wake with its stored message id). Anything else (an agent
  or task-event wake, Linear, GitHub issue intake, PR watch, Improve) is
  refused with: `plan: skip is the operator's own message only (this wake:
  <kind>): request_plan_approval instead`.
- The waiver (`approval.waive_plan_tx`) sets `plan_approved_at=now`,
  `plan_approved_by="operator_message"`, writes the event
  `compose.plan_waived` with `message_id`, and a Core line in the notebook.
  It is idempotent. No migration: the existing columns hold it.
- `_plan_refusal` treats a waived task as approved: no plan commit or blob
  check. A plan recorded later (`request_plan_approval`) clears the waiver,
  as it clears any approval; the new plan then needs its approval.
- Start-over does not carry a waiver (`keep_plan` needs a recorded plan).

### 2. The orchestrator's rule (COMPOSE_RULES)

When the operator's message holds a GitHub PR or issue link, or says "look
at this", "just fix", "no plan" or "go" (direct mode):

1. open the task with `plan: skip` (a PR: `target {pr}`), or `waive_plan`
   an existing one;
2. gather the context itself (`github_read`, `gh_api`, `fetch_ref`), or with
   one read agent for a big PR: the description, diff, review comments, CI
   status and linked issue;
3. `note` a short context note: the change, the files, what done means;
4. spawn build agents directly, several in parallel when the pieces are
   independent, and a review agent on their commits;
5. push: for an existing PR, `push_branch` to that PR's branch (the task's
   own branch when it was opened on the PR), no new PR.

Without the trigger, planning stays as today.

### 3. Nothing else is relaxed

The secrets scan, no force-push, no main or default branch, the denied
config keys and the CI-config question all hold on a waived task.

## Defaults chosen

- `plan` defaults to `ask`; the waiver is per task, not per repo.
- No Unread item for a waiver (the operator asked for it); the event and the
  notebook line are the audit.
- The issue path of `open_task` with `plan: skip` waives the task the issue
  opened, right after it is admitted.
- The protocol pack's version goes from 2 to 3 (compose/prompt.py and
  orchestrator/tools.py changed).
