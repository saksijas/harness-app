# 073 Human QA hand-off: design

Roadmap item [073](../followups/README.md#073--human-qa-hand-off). Status: built
on this spec straight away (operator rule, 2026-11-07: no approval round on specs).

## Requirement

An optional "Human QA" stop between review and merge, set per repo. Switchboard
sends a named tester the PR and its preview link, waits for their answer (pass,
or fail with notes), shows the wait on the task card ("Waits: QA Ana"), and moves
the task on the answer: a pass leaves it ready for the operator's merge, a fail
goes back to the builder with the notes. Off by default.

## Where the stop sits

A composed task reaches "ready for the operator's merge" at one place:
`finish(pr)` (`compose/finish.py`). After its checks (plan check, `verify_pr`,
the 055 review conversation's `finish_block`) it sends `pr.ready` and closes the
task. The QA stop sits there, after every check passes and before the `pr.ready`
write. So review has passed, and nothing else changes for a repo without QA.

## Configuration (repos.yaml)

```yaml
repos:
  - alias: app
    github: acme/app
    qa:
      testers:
        - name: Ana
          github: ana-qa
      preview_url: https://pr-{number}.preview.example.com   # optional
```

- No `qa` block means QA is off (the default). `qa` needs the repo's `github`.
- `testers`: 1 to 5 entries, each with a display `name` (1 to 40 plain
  characters) and a `github` login (the way Switchboard reaches them).
- `preview_url`: optional https template. `{number}` is the PR number and
  `{branch}` is the task branch. If it is unset, the message says the
  preview is in the PR's own checks and deployments.

**How a tester is reached (decision).** The channels Switchboard has today are
the operator's Telegram chat (one `telegram_chat_id`; the bot takes updates only
from that chat), the web UI (the operator's login) and GitHub, where Core
already posts as the operator's `gh` login (055). The tester is not the
operator, so the one channel that reaches them is GitHub: Core posts one PR
comment that @mentions them, and GitHub notifies them by mail or app. They answer
on the PR. Telegram for testers would need a multi-chat bot. That is not in
this item; follow-up "073b tester Telegram".

## The loop

1. The orchestrator calls `finish(pr)`, and every check passes. With QA on, and no
   pass recorded at exactly the PR heads `finish` just checked, Core:
   - checks the PR watch can read the answer (`pr_watch.enabled` and
     `auto_watch_deliveries`). If it can't, `finish` is refused with the setting
     to turn on, and nothing is written;
   - posts one issue comment on the task's (bottom) PR: the @mentions, the PR
     link (with the whole stack for a stack), the preview link, the head SHA, and
     the reply format `/qa pass` or `/qa fail <notes>`. It carries the marker
     `<!-- switchboard:qa -->`;
   - writes one `compose_qa` row (`asked`) with the comment id, the heads and
     the testers asked. One transaction does this, and it withdraws an older
     open row of the task;
   - starts the PR's watch (`engine.watch_pr_of`, the same call `complete` makes
     later, so no second watch);
   - answers `waiting for Human QA by Ana on PR #4 at abc1234: ...`. The task
     stays open and its workflow stays `active`.
2. Each PR-watch pass on that PR (`poller._poll`, after 055's hook) reads the
   pass's issue comments. A comment counts only when it is newer than the ask
   (a higher issue-comment id), its author is a tester of that row (GitHub
   login, case-insensitive), it carries no Switchboard marker, and it starts
   with `/qa pass` or `/qa fail`. The first such comment settles the row:
   a compare-and-set from `asked`, so a second pass or a second comment does
   nothing.
   - **pass**: the row becomes `passed`. The orchestrator is woken
     (`compose.qa`): "Human QA passed by Ana ...: call finish(pr) now".
   - **fail**: the row becomes `failed` with the notes (one line, at most 1000
     characters). The task's live build agent gets the notes, which are a
     person's text and are marked as such. The orchestrator is woken with the
     line. With no live builder, the line says to spawn or re-brief one.
3. `finish(pr)` again:
   - `passed` at the same heads: the finish goes on. The `pr.ready` notice adds
     "Human QA passed by Ana." and the task closes `done`. Its watch is the
     one from step 1.
   - `asked` at the same heads: refused, "Human QA by Ana is open on PR #4 ...:
     wait for their answer". Nothing is written. The one exception is
     recovery: if the ask's watch is missing (the daemon stopped between the
     ask's commit and its watch), the watch is started again.
   - `failed` at the same heads: refused, "Human QA failed at abc1234 ...: push
     the builder's fix, then finish again". Nothing is written.
   - Any row at other heads (the builder pushed): a new ask (step 1). It
     withdraws an open one, and an old answer never counts for a new head.
4. `finish(cancelled)` withdraws an open ask in its own transaction.
   `finish(answered)` has no PR and so no QA.

Eval instances (`publish.capture_for`) skip QA: they have no tester and no
GitHub.

## State

Migration 45, table `compose_qa`: `id`, `task_id`, `slug`, `number`, `pr_url`,
`heads` (JSON list, bottom first), `testers` (JSON `[{name, github}]`),
`comment_id`, `state` (`asked`, `passed`, `failed`, `withdrawn`),
`answered_by`, `notes`, `answer_comment_id`, `asked_at`, `answered_at`. A unique
partial index allows one `asked` row per task. Nothing existing derives this:
the card and the poll must know the open ask without a GitHub read.

## The card

While an `asked` row is open, the card's 068 reason (`compose/why.classify`,
`TaskCardOut.why`) is `waits` with who `"QA Ana"` (or `"QA Ana, Ben"`):
"⏳ Waits: QA Ana", with the ask as its evidence. It comes after "Needs your
call" and before the working and loop checks, because `finish(pr)` has run and
only the tester can move the task. (Built first as a separate
`TaskCardOut.waits` field; folded into 068's `why` when main was merged, so the
card shows one wait line.)

## Events

The events are `compose.qa_asked` (task, PR, heads, comment id),
`compose.qa_answered` (verdict, tester, comment id) and `compose.qa_withdrawn`.

## Known gaps (named follow-ups)

- **073b tester Telegram**: testers on Telegram need a multi-chat bot.
- **073c QA comment notice**: the tester's answer is a new PR comment, so the
  PR watch also sends the operator its usual "new comments" notice.
- **073d skip QA**: the operator has no "skip QA" button. Removing `qa` from
  repos.yaml and finishing again does it.

## Tests

The E2E world is `tests/e2e/test_073_human_qa.py` (ComposeWorld, fake gh with
`review_writes`). The failure modes are listed at its top. Its artifact is
`tests/e2e/artifacts/human_qa.e2e.json`. Config validation is in
`tests/test_073_qa_config.py`, and the card line in `web-ui` `TaskCard.test.tsx`.
