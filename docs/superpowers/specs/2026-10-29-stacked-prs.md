# Stacked pull requests from a composed task

Date: 2026-10-29. Task t_ac1612865091 (build agent t_c4bac7d3fe9e). Status:
plan, waiting for the operator's approval. Nothing is built yet.

## Why

A composed task gets exactly one PR today: `open_pr` opens its branch into the
default branch and refuses a second (B-R28, `compose/publish.py` `open_pr`).
`push_branch` can already push `sb/<task>-<name>` branches, but no PR can be
opened from them, and so a large change cannot be reviewed as a stack of small
PRs, each on the one below it.

## What changes

1. **`open_pr` takes `branch` and `base`** (both optional).
   - `branch`, the head: the task's branch (the default), or an
     `sb/<task>-<name>` branch that this task pushed with `push_branch` (a
     `task.branch_pushed` event of the task with that `target`).
   - `base`: the default branch for the first PR of the task; for every later
     PR, the head of the task's current top PR (the default when left out).
     Any other base is refused with the expected one named. The stack is
     linear and built bottom-up, so there is no tree and no cycle.
   - New refusals: a head that already has a PR in the stack; a head equal to
     the base; a base whose GitHub tip is not an ancestor of the head's tip
     (the head is not stacked on it); a task that continues an adopted PR
     (B-R28 stays: no stack on an adopted PR); a stack in an eval instance
     (the capture records one PR per task, see Risks).
   - Unchanged, at each PR's own head: no forks, never the default branch as
     head (`push_branch.check_target`), the head's GitHub tip read and the
     plan check (`approval.publish_gate`) at exactly that tip (skipped and
     audited on the operator's message), draft support, the reconcile with
     `push_branch.open_pr` (now with the PR's base) when `gh pr create`
     fails. The secret scan runs on every push of every branch, as now.
   - Result: `{number, url, position, branch, base}`.
2. **A task holds several PRs.** Migration 29, table `compose_prs`, one row per
   PR. `composed_tasks.pr_url`/`pr_number` keep the first (bottom) PR, so the
   intake write-back (`records.pr_receipt`), agents' own-PR access
   (`core/agent_gh.py`) and pair context read what they read today.
3. **Core watches, finishes and shows the whole stack.**
   - `finish(outcome pr)` takes `pr_urls` (bottom first). A one-PR task may
     still pass `pr_url`. With two or more PRs, `pr_urls` must be exactly the
     recorded stack in order (the refusal lists it). Each PR is checked as
     today at its own head (the plan check at the tip, `verify_pr`: that head,
     that SHA, not a draft, not a fork, no second PR on the head), and its
     base must be the recorded one (a new optional `base` check in
     `verify_pr`). One `pr.ready` interrupt lists the stack in order.
   - `complete` starts one watch per PR of the stack (the watch is now deduped
     by PR, not by task). `unfinished` reports a PR outcome while any stack PR
     has no watch.
   - When one PR of a stack merges or closes, only that PR's watch stops, and
     the task's attention items are closed only once no watch of the task is
     live (today the first merge would close them all).
   - The status snapshot gets a `pr_stacks` key, left out when no task has two
     or more PRs, so today's snapshots keep their exact shape. Each entry has
     the task and its PRs in order (`#12 sb/t → main`, `#13 sb/t-api → sb/t`)
     with each watch's state. The composed wake index line adds
     `PRs #12 ← #13`.
   - The task detail API gets `pr_stack` (left out when empty), and the
     dashboard's task page shows it in order: position, number and link, head
     → base, draft, watch state.
4. **Retarget when a lower PR merges.** In the poller's `_ended`, after a
   merged PR's watch stops, Core finds the stack PR whose base is the merged
   PR's head. If GitHub has not retargeted it already (it does when the merged
   head branch is deleted), Core runs `gh pr edit <n> --repo <slug>
   --base=<default>` through a new `github_pr.edit_pr_base` wrapper (the same
   `_gh` runner, pinned `GH_CONFIG_DIR`, no stderr in messages). Then it
   re-reads the PR (`gh_reads.pr_state`) and records the row's new base
   (`compose.pr_retargeted` event). The outcomes, each one notice to the
   operator:
   - retargeted: "PR #13 now targets main (PR #12 merged)". After a squash
     merge it adds that #13 still shows #12's commits until its branch merges
     main; a build agent merges main into the branch and `push_branch` pushes
     it, fast-forward. Core never rebases or force-pushes.
   - the edit failed, or the read still shows the old base: "Retarget PR #13 to
     main by hand: Core's edit failed (…)". The row keeps its base.
   - the lower PR closed without merging: "PR #12 closed unmerged; PR #13
     still targets sb/t". No edit.

   The retarget runs on the merge pass only, once per (watch, merge) (the
   notice dedupe key `retarget:<number>`), and never edits a PR outside the
   task's own stack.
5. **Tool descriptions, prompts, HOW-IT-WORKS.** `open_pr` and `finish`
   schemas and texts (`orchestrator/tools.py`), the compose preamble's tool
   list and its example (`compose/prompt.py`), `policy.py`'s notes where they
   say "one PR", and HOW-IT-WORKS' composed-task publish section and PR
   watcher section.

## Migration 29

```sql
CREATE TABLE compose_prs(
  task_id TEXT NOT NULL REFERENCES tasks(id),
  position INTEGER NOT NULL CHECK(position >= 1),
  head TEXT NOT NULL, base TEXT NOT NULL,
  number INTEGER, url TEXT NOT NULL,     -- number NULL: an eval capture's PR
  head_sha TEXT NOT NULL, draft INTEGER NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL, retargeted_at TEXT,
  PRIMARY KEY(task_id, position), UNIQUE(task_id, head))
```

Additive, with no backfill. A task whose PR was opened before 29 (or was
adopted) has no rows. Its stack reader `records.pr_stack(core, task_id)`
returns one synthesized entry from `composed_tasks` (head `branch`, base the
default branch, position 1), so every reader handles one shape. `open_pr` on a
task with `pr_number` set and no rows refuses as today. The entry is fenced
`# stacked PRs Task 1`.

## API changes

| Where | Today | After |
|---|---|---|
| `open_pr` tool | `{task, title, body, draft?}` | `+ branch?, base?`; result `+ position, branch, base` |
| `finish` tool | `pr_url?` | `+ pr_urls?` (array, ≤ 10, each ≤ 300); one of the two with `pr`; at most 10 PRs per stack |
| `publish.open_pr` | one PR | `branch=None, base=None` keyword args |
| `pr_verify.verify_pr` | – | `base: str \| None = None` |
| `github_pr` | create, list, view | `+ edit_pr_base(auth, slug, number, base, runner)` |
| `engine.watch_pr_of` | dedupes by task | dedupes by live watch of the PR |
| snapshot | – | `pr_stacks` (only when a stack has ≥ 2 PRs) |
| `GET /api/tasks/{id}` | `pr_watch` | `+ pr_stack` (left out when empty) |

## Tests (written first, e2e in `ComposeWorld`)

How it could fail, listed before the code:
1. A head that this task never pushed, another task's branch, the default
   branch or a fork head gets a PR.
2. A base outside the stack, or out of order, is accepted, which gives a tree,
   a cycle or a PR into another task's branch.
3. The plan check runs only at the bottom head, so an upper branch without the
   approved plan is published on a worker wake.
4. A second PR for the same head; a parallel `open_pr` makes two rows at one
   position (the per-task lock must cover it).
5. `composed_tasks.pr_url`/`pr_number` move to the top PR, which breaks the
   write-back and agents' PR access.
6. `finish` verifies one PR and leaves the others unverified or unwatched; a
   draft or out-of-date PR in the middle passes.
7. The first merge closes the whole task's attention items, or stops the other
   watches.
8. The retarget edits a PR outside the stack, runs twice, or reports success
   when GitHub kept the old base; a failure is silent.
9. Today's single-PR flow changes (its artifacts move), or the snapshot shape
   changes for tasks without a stack.

New file `switchboard/tests/e2e/test_compose_stacked_prs.py`, artifact
`compose_stacked_prs.e2e.json`:
- a worker wake with an approved plan pushes `sb/<t>` and `sb/<t>-api`, opens
  two PRs (the second on the first), finishes with `pr_urls`, merges the
  first (squash) and watches Core retarget the second; the rows, events,
  interrupts, notices and fake gh calls are recorded (1, 3, 5, 6, 7, 8);
- the refusals, one call each: an unpushed head, another task's `sb/` branch,
  `main`, a base off the stack top, a head already in the stack, a head not
  stacked on its base, a single `pr_url` for a two-PR stack, a draft in the
  middle at finish (1, 2, 4, 6);
- two `open_pr` calls at once (`ComposeWorld.concurrently`): one row per
  position (4);
- the retarget edit fails (fake gh), so there is one "by hand" notice and the
  row keeps its base; GitHub retargeted it already, so there is no edit; the
  lower PR closed unmerged, so there is no edit and one notice (8);
- the existing `test_compose_publish.py` flows unchanged, with their artifacts
  regenerated only where the new wake-index words or `compose_prs` row appear,
  each diff checked (9).

Plus `tests/test_migrations.py` for 29, and `tests/test_github_pr.py` for
`edit_pr_base` (argv, `--base=` form, no stderr echoed). The fake gh
(`tests/fakes/fake_gh.py`) answers `pr edit N --base=B` only when the state
has `"pr_edit": true`. Elsewhere `pr edit` stays forbidden, so no other world
changes. The web: a vitest for the task page's stack list (order, links,
left out when empty), and `schema.d.ts` regenerated.

## Slices (one commit each, tests first)

1. Migration 29, `records.pr_stack` and `add_pr_tx`, migration test.
2. `open_pr` `branch`/`base` with every guard, the tool schema; stacked e2e
   scenarios for opening and refusing.
3. `finish` with `pr_urls`, `verify_pr` `base`, a watch per PR, `unfinished`,
   attention closed on the last watch; e2e finish scenarios.
4. Retarget: `github_pr.edit_pr_base`, fake gh `pr edit`, the poller hook and
   notices; e2e merge, fail, already-retargeted and closed scenarios.
5. Snapshot `pr_stacks`, the wake index words, task detail `pr_stack`, the
   dashboard list (vitest), `schema.d.ts`.
6. Tool descriptions, compose prompt, policy notes, HOW-IT-WORKS; prompt
   artifacts regenerated.

Validation per slice: `uv run python -m switchboard.devtools.testsel touched`
from `switchboard/`. Slice 4 edits `tests/fakes/fake_gh.py`, which is not in
`ESCALATE`, so no full-suite escalation is expected. If one occurs, I report
it.

## Risks

- **Squash merges.** After a squash, the retargeted PR shows the lower PR's
  commits until its branch merges the default branch. Core says so in the
  notice and never rebases. Cleaning it is a merge plus a fast-forward push,
  which the orchestrator can do while the task is open. After `finish` it is
  the operator's call (a new task, or by hand).
- **A lower PR merged before `finish`.** No watch runs yet, so nothing
  retargets until `finish` starts the watches. The first poll then sees the
  merge and retargets. `open_pr` does not read the lower PR's state, so the
  orchestrator can still stack on a merged head; the retarget fixes that
  base at the first poll after `finish`.
- **The plan must be in every head's history.** The plan check runs at each
  tip, so a `sb/<task>-<name>` branch that does not descend from the plan
  commit is refused on worker wakes. This is the intended behavior. The prompt
  says to stack branches on the planned branch.
- **Eval instances** capture one PR per task (`ComposeCapture`). A stack is
  refused there with a plain reason. Capturing stacks is a follow-up.
- **Agents' own-PR gh access** (`agent_gh.OwnPr`) stays the bottom PR. Giving
  each agent its own head's PR is a follow-up.
- **Migration number 29** may collide with another open branch. The entry is
  fenced, and renumbering it is mechanical.
- **`gh pr edit` is Core's first PR write after `create`.** It is one fixed
  argv shape (`pr edit <n> --repo <slug> --base=<default>`), called only from
  the merge hook for a PR of the merged PR's own stack.
