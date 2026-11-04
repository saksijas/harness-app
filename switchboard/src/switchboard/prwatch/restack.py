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

Each notice is claimed once per (watch, next PR) (`notify_once_tx`), so a
second pass changes nothing. Core never edits a PR outside the stack.

Review M1: a read of the next PR that fails (a rate limit too) is not an
edit that failed. Before the edit it records `compose.pr_retarget_pending`
and says nothing; the next PR's own watch retries after its next successful
pass (`retry_on_pass`, also after a restart: the event and the watch
persist). A read back after the edit that fails is pending the same way.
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
RETARGET_PENDING = "compose.pr_retarget_pending"  # review M1: a read failed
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


def _row_of(core: Core, w: WatchRow) -> records.StackPr | None:
    """The stack row of the watched PR: by its task and number (a watch the
    operator started by hand and Core adopted keeps its own URL text), else
    by URL."""
    if w.task_id is not None:
        for p in records.pr_rows(core, w.task_id):
            if p.number == w.number:
                return p
    return records.stack_pr_of(core, w.url)


def pending_of(core: Core, row: records.StackPr) -> dict | None:
    """The retarget of `row`'s PR still to do (its newest retarget event is
    `RETARGET_PENDING`), or None."""
    last = None
    for e in core.events_for("task", row.task_id):
        if e["kind"] in (RETARGET_PENDING, RETARGETED, RETARGET_FAILED) and (
            e.get("number") == row.number
        ):
            last = e
    return last if last is not None and last["kind"] == RETARGET_PENDING else None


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
    row = _row_of(core, w)
    if row is None:
        return
    # 013: a plan's stack is a tree: every PR on the merged head moves
    for up in ups_of(core, row):
        await _on_ended_one(core, w, pr, row, up, auth=auth, runner=runner, now=now)


def ups_of(core: Core, row: records.StackPr) -> list[records.StackPr]:
    """013: every stack PR above `row` based on its head (a linear stack:
    `next_of`'s one)."""
    return [
        p for p in records.pr_rows(core, row.task_id)
        if p.position > row.position and p.base == row.head and p.number is not None
    ]  # fmt: skip


async def _on_ended_one(
    core: Core,
    w: WatchRow,
    pr: PrState,
    row: records.StackPr,
    up: records.StackPr,
    *,
    auth: GitHubAuth,
    runner: Runner,
    now: datetime,
) -> None:
    if pr.state != "MERGED":
        line = (
            f"PR #{w.number} closed without merging; PR #{up.number} still "
            f"targets {row.head}."
        )
        _notify(core, w.id, up, line, now=now)
        return
    try:
        number = int(up.number or 0)
        now_pr = await gh_reads.pr_state(auth, w.slug, number, runner=runner)
    except GitHubError as exc:  # a read (a rate limit too): nothing edited yet
        _pending(core, up, target=pr.base_ref, below=w.number, why=str(exc))
        return
    await _retarget(
        core, w.slug, up, now_pr, pr.base_ref, w.number, w.id,
        auth=auth, runner=runner, now=now,
    )  # fmt: skip


async def retry_on_pass(
    core: Core,
    w: WatchRow,
    pr: PrState,
    *,
    auth: GitHubAuth,
    runner: Runner,
    now: datetime,
) -> None:
    """After a successful pass over a stack PR's own watch (`pr`, its fresh
    read): the retarget its lower PR's merge left pending, if any."""
    row = _row_of(core, w)
    if row is None or row.number is None or (p := pending_of(core, row)) is None:
        return
    await _retarget(
        core, w.slug, row, pr, str(p["target"]), int(p["below"]), w.id,
        auth=auth, runner=runner, now=now,
    )  # fmt: skip


def _pending(
    core: Core, up: records.StackPr, *, target: str, below: int, why: str
) -> None:
    """The read failed before any edit: the next PR's own later pass (or the
    next start's) retries; no notice yet."""
    with core.tx():
        core._event(
            "task", up.task_id, RETARGET_PENDING, number=up.number, base=up.base,
            target=target, below=below, why=why[:200],
        )  # fmt: skip


async def _retarget(
    core: Core,
    slug: str,
    up: records.StackPr,
    now_pr: PrState,
    target: str,
    below: int,
    watch_id: str,
    *,
    auth: GitHubAuth,
    runner: Runner,
    now: datetime,
) -> None:
    """Move `up` (read now as `now_pr`) to `target`; one notice."""
    if now_pr.state != "OPEN":
        if pending_of(core, up) is not None:  # nothing left to retarget
            with core.tx():
                core._event(
                    "task", up.task_id, RETARGET_FAILED, number=up.number,
                    base=up.base, target=target, below=below,
                    problem=f"the PR is {now_pr.state.lower()}",
                )  # fmt: skip
        return
    by = "github"
    if now_pr.base_ref != target:
        by = "core"
        try:
            await github_pr.edit_pr_base(
                auth, slug=slug, number=int(up.number or 0), base=target,
                runner=runner,
            )  # fmt: skip
        except (GitHubError, ValueError) as exc:
            problem = f"Core's edit failed ({str(exc)[:200]})"
            return _failed(core, up, target, below, watch_id, problem, now=now)
        try:
            now_pr = await gh_reads.pr_state(
                auth, slug, int(up.number or 0), runner=runner
            )
        except GitHubError as exc:  # edited; the check of it waits a pass
            _pending(core, up, target=target, below=below, why=f"read back: {exc}")
            return
        if now_pr.base_ref != target:
            problem = f"GitHub still shows the base {now_pr.base_ref}"
            return _failed(core, up, target, below, watch_id, problem, now=now)
    with core.tx():
        records.set_pr_base_tx(core, up.task_id, up.position, target)
        core._event(
            "task", up.task_id, RETARGETED, number=up.number, base_before=up.base,
            base=target, below=below, by=by,
        )  # fmt: skip
    how = "GitHub moved it" if by == "github" else "Core moved it"
    note = SQUASH_NOTE.format(below=below, number=up.number, head=up.head, base=target)
    from switchboard.compose import plan_run  # 013 D6: the exact --onto

    note += plan_run.onto_hint(core, up.url, target)
    line = f"PR #{up.number} now targets {target} (PR #{below} merged; {how}). {note}"
    _notify(core, watch_id, up, line, now=now)


def _failed(
    core: Core,
    up: records.StackPr,
    target: str,
    below: int,
    watch_id: str,
    problem: str,
    *,
    now: datetime,
) -> None:
    with core.tx():
        core._event(
            "task", up.task_id, RETARGET_FAILED, number=up.number, base=up.base,
            target=target, below=below, problem=problem,
        )  # fmt: skip
    line = (
        f"Retarget PR #{up.number} to {target} by hand: PR #{below} merged and "
        f"{problem}."
    )
    _notify(core, watch_id, up, line, now=now)


def _notify(
    core: Core, watch_id: str, up: records.StackPr, line: str, *, now: datetime
) -> None:
    with core.tx():
        mid = notices.notify_once_tx(
            core, watch_id, f"restack:{up.number}", f"{line}\n{up.url}", now=now
        )
    notices.post(core, mid)
