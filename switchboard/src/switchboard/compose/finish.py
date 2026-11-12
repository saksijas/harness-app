"""`finish(task, outcome, pr_url)` ends a composed task (031 Task 5; B-R5,
B-R30). Three outcomes:

- `pr`: the plan check (`publish.checked_tip`, B-R25) at the task branch's
  GitHub tip, then `verify_pr` (that branch, that head, not a draft unless
  compose.finish_accepts_draft (067, on by default), not a
  fork, no second PR; the task's own PR when it has one). One `pr.ready`
  interrupt with Core's notice; the task closes `done` and the PR watch
  starts, which later raises `pr.merged`. A task with a stack of PRs
  (stacked PRs) finishes with `pr_urls`, exactly its stack bottom first:
  each PR checked so at its own head and recorded base, one notice listing
  them, one watch each. 073: with the repo's `qa` set, `compose.qa.gate`
  first asks its tester and the finish waits for their pass;
- `answered`: a task that needed no PR. Refused while an agent is live (stop
  them first); one Unread `compose.answered_done`; the task closes `done`;
- `cancelled`: the task closes `cancelled`. A pending question of the task
  is dismissed on the operator's message (`question.dismissed`), and refuses
  every other wake (QUESTION_OPEN).

`pr` and `answered` are refused with QUESTION_OPEN on every wake while a
question of the task is pending.

The tool writes the outcome in one transaction, then `complete` carries it
out: the workflow's end, the agents stopped (their child tasks closed, rows
`stopped`), the task closed, the watch. `complete` is idempotent: it is also
`ComposeKind.finish`, which the engine reaches through `decide`'s
`Finish(outcome)` when a crash came between the write and the close.
Correction 1 (vd_2751d66eeae0/p1): once `complete` has made the workflow
terminal, `decide` never runs again, so `ComposeKind.recover` replays it at
startup for every task `unfinished` lists (a close that failed, a daemon
that stopped): the task closed, its agents stopped, its PR watched.
"""

import asyncio
import logging  # 031 Task 5 correction 1
import weakref
from typing import Any

from switchboard import attention_store
from switchboard.attention import Event
from switchboard.compose import publish, records
from switchboard.config import Config
from switchboard.core.github import Runner
from switchboard.core.service import Core
from switchboard.orchestrator import operator_ask
from switchboard.orchestrator.repo_tools import Refused
from switchboard.prwatch import gh_reads, notices
from switchboard.workflow import control, pr_verify, transitions
from switchboard.workflow import records as wrecords

OUTCOMES = ("pr", "answered", "cancelled")
QUESTION_OPEN = "the operator's question is open: wait for the answer"
ANSWERED_KIND = "compose.answered_done"  # attention.UNREAD_KINDS
STOP_FIRST = (
    "task {id} still has live agents ({ids}): stop them first, then finish(answered)"
)
_ENDS = {"pr": "delivered", "answered": "completed"}  # cancelled: the close's
log = logging.getLogger(__name__)  # 031 Task 5 correction 1
_LOCKS: "weakref.WeakKeyDictionary[Core, dict[str, asyncio.Lock]]" = (
    weakref.WeakKeyDictionary()
)


async def finish(
    engine: Any,
    core: Core,
    config: Config,
    runner: Runner,
    wake: Any,
    task_id: str,
    outcome: str,
    pr_url: str | None,
    pr_urls: list[str] | None = None,  # stacked PRs
) -> str:
    """End the task with `outcome` (see the module docstring); the plain
    result. Refused; ValueError for a bad outcome or a missing pr_url."""
    if outcome not in OUTCOMES:
        raise ValueError(f"outcome must be one of {', '.join(OUTCOMES)}")
    c = publish.open_task(core, task_id)
    pending = wrecords.pending_question(core, c.workflow_id) if c.workflow_id else None
    dismiss = outcome == "cancelled" and operator_ask.asked(wake)
    if pending is not None and not dismiss:
        raise Refused(QUESTION_OPEN)
    if outcome == "answered":
        live = records.agents(core, task_id, live_only=True)
        if live:
            ids = ", ".join(a.agent_id for a in live)
            raise Refused(STOP_FIRST.format(id=task_id, ids=ids))
        with core.tx():
            records.update_tx(core, task_id, finished_outcome="answered")
            core._event("task", task_id, "compose.finished", outcome="answered")
            attention_store.record_tx(
                core,
                Event(ANSWERED_KIND, f"answered_done:{task_id}", task_id, core.clock()),
            )
        await complete(engine, task_id)
        return "finished: answered"
    if outcome == "cancelled":
        with core.tx():
            if pending is not None:  # the operator's message (dismiss)
                control.record_dismissed_tx(
                    core, pending.id, by="orchestrator", via="orchestrator",
                    message_id=wake.message_id,
                )  # fmt: skip
            records.update_tx(core, task_id, finished_outcome="cancelled")
            from switchboard.compose import qa  # 073: an open ask is withdrawn

            qa.withdraw_tx(core, task_id)
            core._event("task", task_id, "compose.finished", outcome="cancelled")
        await complete(engine, task_id)
        return "finished: cancelled"
    return await _finish_pr(engine, core, config, runner, wake, c, pr_url, pr_urls)


async def _finish_pr(
    engine: Any,
    core: Core,
    config: Config,
    runner: Runner,
    wake: Any,
    c: records.ComposedTask,
    pr_url: str | None,
    pr_urls: list[str] | None = None,
) -> str:
    task_id = c.task_id
    # 055 Task 5 (D11): the review conversation's open findings first
    from switchboard.review_gh import flow as review_flow

    if (block := review_flow.finish_block(core, config, task_id)) is not None:
        raise Refused(block)
    # end 055 Task 5
    # stacked PRs: `pr_urls`, bottom first, is the whole recorded stack
    urls = list(pr_urls) if pr_urls else [pr_url] if pr_url else []
    if not urls:
        raise ValueError(
            "pr_url (or pr_urls, bottom first) is required with outcome pr"
        )
    pr_url = urls[0]
    stack = [p for p in records.pr_stack(core, task_id) if p.recorded]
    if len(stack) > 1 and urls != [p.url for p in stack]:
        listed = ", ".join(p.url for p in stack)
        raise Refused(
            f"not finished: task {task_id} has a stack of {len(stack)} PRs; finish "
            f"with pr_urls, bottom first: [{listed}]"
        )
    if len(urls) > 1 and len(stack) <= 1:
        raise Refused(f"not finished: task {task_id} has one PR; finish with it")
    # end stacked PRs
    # 031 Task 12: an eval instance's PR is its capture's (F21): the same
    # checks against it, no GitHub read
    if publish.capture_for(core) is not None:
        tip, check = await publish.captured_pr(core, config, wake, c, pr_url)
        checks = [(pr_url, tip, check)]
    else:
        try:
            _, number = gh_reads.parse_pr_url(pr_url)
        except ValueError:
            raise Refused(f"{pr_url[:200]!r} is not a pull request link") from None
        if c.pr_number is not None and number != c.pr_number:
            raise Refused(
                f"not finished: task {task_id}'s PR is #{c.pr_number}; finish with it"
            )
        repo = publish._repo(config, core, task_id)
        # stacked PRs: each PR at its own head and base (one PR: the branch)
        heads = [(p.head, p.base) for p in stack] or [(str(c.branch), None)]
        checks = []
        from switchboard.compose import plan_graph  # 013 D7

        for url, (branch, base) in zip(urls, heads, strict=True):
            # 013 D7: a plan task's PR that merged already is not read again
            done = plan_graph.of_pr(core, url)
            if done is not None and done.state == "merged":
                sha = str(done.head_sha or "")
                ok = pr_verify.PrCheck(True, None, done.pr_number, sha)
                checks.append((url, sha, ok))
                continue
            # end 013
            auth, tip = await publish.checked_tip(
                core, config, wake, task_id, repo, branch, action="finish"
            )
            draft = None if config.settings.compose.finish_accepts_draft else False
            check = await pr_verify.verify_pr(
                gh_reads.GhReads(auth, runner), repo_slug=str(repo.github),
                branch=branch, head_sha=tip, pr_url=url, base=base,
                draft=draft,  # 067
            )  # fmt: skip
            if not check.ok:
                where = f" (PR {url})" if len(urls) > 1 else ""
                raise Refused(f"not finished: {check.problem}{where}")
            checks.append((url, tip, check))
        # end stacked PRs
    # end 031 Task 12
    _, tip, check = checks[0]
    if not check.ok:
        raise Refused(f"not finished: {check.problem}")
    # 073 Human QA: the repo's tester checks the PR before the operator merges
    from switchboard.compose import qa

    if (waiting := await qa.gate(engine, core, config, runner, c, checks)) is not None:
        return waiting
    # end 073
    task = core.get_task(task_id)
    text = f"PR ready for review: {task.title}\n{pr_url}"
    extra: dict[str, Any] = {}
    if len(checks) > 1:  # stacked PRs: one notice lists the stack in order
        lines = "\n".join(f"{i}. {u}" for i, (u, _, _) in enumerate(checks, 1))
        text = f"PRs ready for review, a stack (bottom first): {task.title}\n{lines}"
        extra["stack"] = [
            {"url": u, "number": k.number, "head_sha": s} for u, s, k in checks
        ]
    # 067 finish drafts: a draft stays one; marking it ready is the operator's
    if config.settings.compose.finish_accepts_draft:
        text += "\nA draft stays a draft: mark it ready to send it to review."
    # end 067
    text += qa.ready_line(core, task_id, [s for _, s, _ in checks])  # 073
    buttons = merge_buttons(config, task_id, tip, len(checks))  # 086 T5
    with core.tx():
        # one PR per task: finish's own write wins against a parallel one
        if records.get(core, task_id).finished_outcome:
            raise Refused(f"task {task_id} is finished already")
        records.update_tx(
            core, task_id, finished_outcome="pr", pr_url=pr_url, pr_number=check.number
        )
        channel = "telegram" if notices.bound(core) else "web"
        mid = core._record_message_tx("core_to_user", channel, text, kind="notice")
        attention_store.record_tx(
            core,
            Event("pr.ready", f"pr_ready:{c.workflow_id}", task_id, core.clock()),
            message_id=mid,
        )
        core._event(
            "task", task_id, "compose.finished", outcome="pr", url=pr_url,
            number=check.number, head_sha=tip, notice_message_id=mid, **extra,
        )  # fmt: skip
    notices.post(core, mid, buttons)  # 086 T5: Merge, when on
    await complete(engine, task_id)
    return "finished: PR verified"


# 086 T5 (R31, R32)
def merge_buttons(
    config: Config, task_id: str, tip: str, prs: int
) -> list[notices.Button]:
    """The "PR ready" notice's Merge button, with telegram.merge_button and
    the merge lane on, for a task with one PR: `mg:<task id>:<head>`, the
    full head finish verified (the tap presses that head and no other).
    No button otherwise (a stack is merged from the dashboard)."""
    s = config.settings
    if not (s.telegram.merge_button and s.pr_watch.merge_lane) or prs != 1:
        return []
    from switchboard.channels.telegram import MERGE_DATA

    data = f"mg:{task_id}:{tip}"
    if len(data.encode()) > 64 or MERGE_DATA.fullmatch(data) is None:
        # an odd head (a SHA-256 one is 82 bytes): no button, the finish goes on
        log.warning(
            "no Merge button for task %s: callback data of %d bytes",
            task_id, len(data.encode()),
        )  # fmt: skip
        return []
    return [("Merge", data)]


# end 086 T5


async def complete(engine: Any, task_id: str, *, wait: bool = True) -> None:
    """Carry out the recorded outcome: the workflow's end (`delivered` for a
    PR, `completed` for an answer; a cancel's comes with the close), every
    agent stopped, the task closed, the PR watched. Idempotent, one at a
    time per task; nothing without a recorded outcome. `wait=False` (the
    engine, which holds the workflow's lock): nothing when a completion is
    already running, since that one's close needs the workflow's lock."""
    core = engine.core
    lock = _LOCKS.setdefault(core, {}).setdefault(task_id, asyncio.Lock())
    if not wait and lock.locked():
        return
    async with lock:
        c = records.get(core, task_id)
        outcome = c.finished_outcome
        if outcome not in OUTCOMES:
            return
        if c.workflow_id is not None and outcome in _ENDS:
            with core.tx():
                transitions.set_status_tx(
                    core, c.workflow_id, _ENDS[outcome],
                    expect=("active", "waiting_operator"),
                    reason=f"composed task finished: {outcome}",
                )  # fmt: skip
        await stop_agents(engine, task_id)
        task = core.get_task(task_id)
        if task.status not in publish.CLOSED:
            status = "cancelled" if outcome == "cancelled" else "done"
            task = await engine.manager.close_task(task_id, status)
        # 031 Task 13 (F25, R5): the post-delivery call Deliver makes: the
        # intake source's write-back kick, once, and an Improve finding done.
        # Before the watch (vd_b899eb1865bf/p2): the watch is what ends
        # `unfinished`, so hooks that failed or were cut short by a stop
        # leave no watch, and the next start replays the whole completion
        if outcome == "pr" and c.workflow_id is not None:
            try:
                await engine.finish_delivered(c.workflow_id)
            except Exception:
                log.exception("the delivered hooks of composed task %s failed", task_id)
                return  # no watch: recover() replays it at the next start
        # end 031 Task 13
        # stacked PRs: every PR of the stack is watched
        if outcome == "pr":
            for url in pr_urls_of(core, c):
                engine.watch_pr_of(task, url)


def pr_urls_of(core: Core, c: records.ComposedTask) -> list[str]:
    """The finished task's PRs to watch: its stack, bottom first (one PR:
    composed_tasks.pr_url)."""
    urls = [p.url for p in records.pr_stack(core, c.task_id) if p.recorded]
    if not urls and c.pr_url:
        urls = [c.pr_url]
    return urls


# end stacked PRs


# 031 Task 5 correction 1 (vd_2751d66eeae0/p1)
def unfinished(core: Core) -> list[str]:
    """Composed tasks whose outcome is recorded but not carried out: the
    task still open, an agent still live or its child task open, or a PR
    outcome whose task has no watch. By task id."""
    marks = ", ".join("?" * len(OUTCOMES))
    live = ", ".join("?" * len(records.LIVE_STATES))
    rows = core.conn.execute(
        "SELECT c.task_id FROM composed_tasks c JOIN tasks t ON t.id = c.task_id"
        f" WHERE c.finished_outcome IN ({marks}) AND ("
        "   t.status NOT IN ('done', 'cancelled')"
        "   OR EXISTS (SELECT 1 FROM compose_agents a JOIN tasks k"
        "     ON k.id = a.agent_id WHERE a.task_id = c.task_id"
        f"     AND (a.state IN ({live}) OR k.status NOT IN ('done', 'cancelled')))"
        "   OR (c.finished_outcome = 'pr' AND c.pr_url IS NOT NULL"
        "     AND NOT EXISTS (SELECT 1 FROM pr_watches w WHERE w.task_id = c.task_id))"
        # stacked PRs: a PR of the stack with no watch
        "   OR (c.finished_outcome = 'pr' AND EXISTS (SELECT 1 FROM compose_prs p"
        "     WHERE p.task_id = c.task_id AND NOT EXISTS (SELECT 1 FROM pr_watches w"
        "     WHERE w.task_id = c.task_id AND w.number = p.number)))"
        ") ORDER BY c.task_id",
        (*OUTCOMES, *records.LIVE_STATES),
    ).fetchall()
    return [r[0] for r in rows]


async def recover(engine: Any) -> None:
    """Startup: `complete` for every `unfinished` task; one that fails is
    logged and replayed at the next start."""
    for task_id in unfinished(engine.core):
        try:
            await complete(engine, task_id)
        except Exception:
            log.exception("completing the finish of composed task %s failed", task_id)


# end 031 Task 5 correction 1


async def stop_agents(engine: Any, task_id: str) -> None:
    """Every agent of the task ends: its child task closed (its run stopped,
    its worktree released) and a live row set `stopped`."""
    core = engine.core
    for agent in records.agents(core, task_id):
        child = core.get_task(agent.agent_id)
        if child.status not in publish.CLOSED:
            await engine.manager.close_task(agent.agent_id, "cancelled")
        if agent.state in records.LIVE_STATES:
            with core.tx():
                records.set_agent_state_tx(core, agent.agent_id, "stopped")
