"""What follows the end of a stacked PR (stacked PRs Task 4; spec
2026-10-29-stacked-prs §4).

The poller calls `on_ended` once, after the pass that saw a watched PR
merged or closed has stopped its watch and committed. When the PR is one of
a composed task's stack (`compose_prs`) and the next PR of the stack is
based on its head:

- merged: the next PR is moved to the merged PR's own base (the default
  branch for the bottom PR). When GitHub already moved it (it does when the
  merged head branch is deleted), Core only records it; else Core runs
  `github_pr.edit_pr_base` and reads the PR again. One notice says what
  happened: retargeted (with the squash note: Core never rebases or
  force-pushes), or "retarget it by hand" when the edit failed or the read
  still shows the old base (the row keeps its base);
- closed without merging: no edit, one notice that the next PR still
  targets the closed PR's head.

Each notice is claimed once per (merged watch, next PR) (`notify_once_tx`),
so a second pass changes nothing. Core never edits a PR outside the stack.
"""

import logging
from datetime import datetime

from switchboard.compose import records
from switchboard.core.github import GitHubAuth, GitHubError, Runner
from switchboard.core.service import Core
from switchboard.prwatch import gh_reads, notices
from switchboard.prwatch.gh_reads import PrState
from switchboard.prwatch.store import WatchRow
from switchboard.workflow import github_pr

log = logging.getLogger(__name__)

RETARGETED = "compose.pr_retargeted"
RETARGET_FAILED = "compose.pr_retarget_failed"
SQUASH_NOTE = (
    "If #{below} was squash-merged, #{number} still shows its commits until "
    "{head} merges {base}: a build agent merges {base} into it and push_branch "
    "pushes that (a fast-forward; Core never rebases or force-pushes)."
)


def next_of(core: Core, row: records.StackPr) -> records.StackPr | None:
    """The stack PR right above `row` and based on its head, or None."""
    for p in records.pr_rows(core, row.task_id):
        if p.position > row.position and p.base == row.head:
            return p
    return None


async def on_ended(
    core: Core,
    w: WatchRow,
    pr: PrState,
    *,
    auth: GitHubAuth,
    runner: Runner,
    now: datetime,
) -> None:
    """See the module docstring. Never raises for GitHub."""
    row = records.stack_pr_of(core, w.url)
    if row is None:
        return
    up = next_of(core, row)
    if up is None or up.number is None:
        return
    if pr.state != "MERGED":
        line = (
            f"PR #{w.number} closed without merging; PR #{up.number} still "
            f"targets {row.head}."
        )
        _notify(core, w, up, line, now=now)
        return
    target = pr.base_ref
    by = "github"
    problem = None
    try:
        now_pr = await gh_reads.pr_state(auth, w.slug, up.number, runner=runner)
        if now_pr.state != "OPEN":
            return
        if now_pr.base_ref != target:
            by = "core"
            await github_pr.edit_pr_base(
                auth, slug=w.slug, number=up.number, base=target, runner=runner
            )
            now_pr = await gh_reads.pr_state(auth, w.slug, up.number, runner=runner)
            if now_pr.base_ref != target:
                problem = f"GitHub still shows the base {now_pr.base_ref}"
    except (GitHubError, ValueError) as exc:
        problem = f"Core's edit failed ({str(exc)[:200]})"
    if problem is not None:
        with core.tx():
            core._event(
                "task", up.task_id, RETARGET_FAILED, number=up.number,
                base=up.base, target=target, below=w.number, problem=problem,
            )  # fmt: skip
        line = (
            f"Retarget PR #{up.number} to {target} by hand: PR #{w.number} merged "
            f"and {problem}."
        )
        _notify(core, w, up, line, now=now)
        return
    with core.tx():
        records.set_pr_base_tx(core, up.task_id, up.position, target)
        core._event(
            "task", up.task_id, RETARGETED, number=up.number, base_before=up.base,
            base=target, below=w.number, by=by,
        )  # fmt: skip
    how = "GitHub moved it" if by == "github" else "Core moved it"
    note = SQUASH_NOTE.format(
        below=w.number, number=up.number, head=up.head, base=target
    )
    line = (
        f"PR #{up.number} now targets {target} (PR #{w.number} merged; {how}). {note}"
    )
    _notify(core, w, up, line, now=now)


def _notify(
    core: Core, w: WatchRow, up: records.StackPr, line: str, *, now: datetime
) -> None:
    with core.tx():
        mid = notices.notify_once_tx(
            core, w.id, f"restack:{up.number}", f"{line}\n{up.url}", now=now
        )
    notices.post(core, mid)
