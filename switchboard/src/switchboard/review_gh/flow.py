"""055 Task 5: the review conversation on GitHub (spec 2026-11-03-055).

Behind `review.github_conversation` (off: every entry point returns at
once, no gh call, no row). Core, never an agent, writes to GitHub.

- `on_verdict` (a composed review agent's `verdict`): posts the verdict as
  a COMMENT review on the task's PR, once per (PR, reviewed SHA). On a
  recheck it first resolves the threads the reviewer accepts and replies
  with its follow-ups. A `changes` verdict wakes the builder with the open
  findings, or past the round cap asks the operator one question; an
  `approve` with nothing open sends the PR to crew's captain check.
- `advance` (a conversation pass: the builder idles, a composed push, a PR
  watcher pass): reads the PR's items, records the builder's answers and
  the operator's comments (findings), and once every open finding is
  answered at a moved head sends the same reviewer the recheck.
- `finish_block`: `finish(pr)` waits while findings are open.
"""

from __future__ import annotations

import asyncio
import logging
import re
import weakref
from dataclasses import dataclass, field
from typing import Any

from switchboard.compose import agents, notebook, questions, records
from switchboard.config import Config
from switchboard.core import knobs, process_demands
from switchboard.core.github import GitHubAuth, GitHubError, Runner, github_auth
from switchboard.core.service import Core
from switchboard.prwatch import gh_reads
from switchboard.prwatch.gh_reads import GhItem
from switchboard.review_gh import gh as rgh
from switchboard.review_gh import store, text
from switchboard.review_gh.store import Finding, Round

log = logging.getLogger(__name__)

WAKE_KIND = "compose.review_conversation"
CAP_OPTIONS = [
    "Fix it on GitHub myself",
    "Merge with the open threads",
    "Stop the task",
]
_FINDING_MARK = re.compile(r"switchboard:finding n=(\d+)")


@dataclass
class _Binding:
    manager: Any
    config: Config
    runner: Runner
    locks: dict[str, asyncio.Lock] = field(default_factory=dict)


_BINDINGS: weakref.WeakKeyDictionary[Core, _Binding] = weakref.WeakKeyDictionary()


def bind(core: Core, manager: Any, config: Config, runner: Runner) -> None:
    _BINDINGS[core] = _Binding(manager, config, runner)


def on(config: Config) -> bool:
    return bool(config.settings.review.github_conversation)


def _bound(core: Core) -> tuple[_Binding, GitHubAuth] | None:
    b = _BINDINGS.get(core)
    if b is None or not on(b.config):
        return None
    auth = github_auth(b.config)
    return None if auth is None else (b, auth)


def _lock(b: _Binding, task_id: str) -> asyncio.Lock:
    return b.locks.setdefault(task_id, asyncio.Lock())


@dataclass(frozen=True)
class _Pr:
    slug: str
    number: int
    url: str


def _pr(core: Core, config: Config, task_id: str) -> _Pr | None:
    """The task's bottom PR on its repo's GitHub (D1)."""
    try:
        c = records.get(core, task_id)
        slug = config.repo(core.get_task(task_id).repo).github
    except Exception:
        return None
    if c.pr_number is None or not slug:
        return None
    url = c.pr_url or f"https://github.com/{slug}/pull/{c.pr_number}"
    return _Pr(str(slug), int(c.pr_number), url)


def _line(core: Core, task_id: str, line: str) -> None:
    with core.tx():
        notebook.core_line_tx(core, task_id, line)


def _wake(b: _Binding, task_id: str, line: str) -> None:
    waker = getattr(b.manager, "compose_waker", None)
    if waker is not None:
        waker.invariant(task_id, WAKE_KIND, line)
    else:
        _line(b.manager.core, task_id, line)


def cap(core: Core, config: Config) -> int:
    return int(knobs.value(core, config.settings, "review.github_rounds"))


# --- the verdict ----------------------------------------------------------------


# 069 Task 2: the head a review agent's verdict is about (the loop guard's H)
def _reviewed(last: Round | None, agent: records.Agent) -> str | None:
    """A pending recheck's head, else the agent's checkout."""
    if last is not None and last.state == "recheck" and last.recheck_head:
        return last.recheck_head
    return agent.checkout_ref


def reviewed_head(core: Core, config: Config, agent: records.Agent) -> str | None:
    """The head `agent`'s verdict reviews, as `_post` posts it."""
    pr = _pr(core, config, agent.task_id)
    last = store.latest_round(core.conn, pr.slug, pr.number) if pr else None
    return _reviewed(last, agent)


# end 069 Task 2


# 070 (spec 2026-11-10-070 D2, D3): one check for both review gates
def process_pass(core: Core, task_id: str, body: dict[str, Any]) -> list[str]:
    """The demands' kinds when `body` passes as process demands only
    (core/process_demands.passes) and, with the conversation on, it leaves
    no earlier finding open (each one in `accept`); else []."""
    kinds = process_demands.passes(body)
    b = _BINDINGS.get(core)
    if not kinds or b is None or not on(b.config):
        return kinds
    pr = _pr(core, b.config, task_id)
    if pr is None:
        return kinds
    want = set(body.get("accept") or [])
    still = store.findings(core.conn, pr.slug, pr.number, open_only=True)
    return [] if any(f.n not in want for f in still) else kinds


# end 070


async def on_verdict(
    core: Core, agent: records.Agent, body: dict[str, Any],
    admits: list[str] | None = None,
) -> str:  # fmt: skip
    """Post the review agent's verdict (see the module docstring); the note
    Core adds to the agent's tool answer ("" with the flow off). Never
    raises. 029 D5: an approve with `admits` is posted flagged, with no
    `verdict:` line: no captain, no builder wake (round state `done`)."""
    bound = _bound(core)
    if bound is None:
        return ""
    # 076b: a plan task's review is Core's, before that task's PR opens (the
    # task's PR here is another plan task's): plan_run acts on it
    from switchboard.compose import plan_graph

    if plan_graph.of_reviewer(core, agent.agent_id) is not None:
        return ""
    # end 076b
    b, auth = bound
    try:
        pr = _pr(core, b.config, agent.task_id)
        if pr is None:
            why = "review not posted on GitHub: the task has no PR yet"
            _line(core, agent.task_id, f"{agent.agent_id} {why}")
            return " Not posted on GitHub: the task has no PR yet."
        async with _lock(b, agent.task_id):
            return await _post(b, auth, core, agent, body, pr, admits or [])
    except Exception:
        log.exception("the review of %s was not posted", agent.agent_id)
        return " Core could not post it on GitHub."


async def _post(
    b: _Binding, auth: GitHubAuth, core: Core, agent: records.Agent,
    body: dict[str, Any], pr: _Pr, admits: list[str],
) -> str:  # fmt: skip
    conn, slug, number = core.conn, pr.slug, pr.number
    last = store.latest_round(conn, slug, number)
    sha = _reviewed(last, agent)  # 069 Task 2: shared with reviewed_head
    if not sha or not re.fullmatch(r"[0-9a-f]{40}", sha):
        _line(core, agent.task_id, f"{agent.agent_id} review not posted: no commit")
        return " Not posted on GitHub: Core does not know the reviewed commit."
    if store.round_at(conn, slug, number, sha) is not None:
        return f" Already posted on PR #{number} at {sha[:7]}: nothing posted."
    verdict = "approve" if body.get("kind") == "approve" else "changes"
    # 070 D3: process demands only (nothing real left open) count as passed
    if verdict == "changes" and process_pass(core, agent.task_id, body):
        verdict = "approve"
    demands, real = process_demands.split(list(body.get("findings") or []))
    # end 070
    round_ = (last.round + 1) if last is not None else 1
    # follow-ups first: those findings stay open
    ups = {u["n"]: u["text"] for u in body.get("followups") or []}
    for n, said in ups.items():
        f = store.finding(conn, slug, number, n)
        if f is None or f.state == "accepted":
            continue
        reply = text.core_reply(f"Follow-up on finding {n}: {said}")
        try:
            if f.comment_id is not None:
                await rgh.reply(
                    auth, slug, number, f.comment_id, reply, runner=b.runner
                )
            else:
                await rgh.issue_comment(auth, slug, number, reply, runner=b.runner)
        except GitHubError as exc:
            _line(core, agent.task_id, f"follow-up on #{n} not posted ({exc})")
        with core.tx():
            store.set_finding_tx(core, slug, number, n, state="open", answer_kind=None,
                                 answer_sha=None, answer_text=None)  # fmt: skip
    # accepted: the numbers given, and every open one on an approve
    want = set(body.get("accept") or [])
    still = store.findings(conn, slug, number, open_only=True)
    if verdict == "approve":
        want |= {f.n for f in still}
    accepted: list[Finding] = []
    for f in still:
        if f.n not in want or f.n in ups:
            continue
        if f.comment_id is not None:
            try:
                await rgh.resolve_thread(
                    auth, slug, number, f.comment_id, runner=b.runner
                )
            except GitHubError as exc:
                _line(core, agent.task_id, f"thread of #{f.n} not resolved ({exc})")
        with core.tx():
            store.set_finding_tx(core, slug, number, f.n, state="accepted")
        accepted.append(f)
    # new findings
    fresh: list[Finding] = []
    declined: list[tuple[str, str]] = []  # 070 D3: (kind, text)
    with core.tx():
        # 070 D3: a process demand is stored declined, never open or inline
        for item, d in demands:
            store.add_finding_tx(
                core, slug=slug, number=number, n=store.next_n(conn, slug, number),
                task_id=agent.task_id, source="reviewer",
                severity=item["severity"], path=item.get("path"),
                line=item.get("line"), text=item["text"], round=round_,
                state="accepted", answer_kind="process",
                answer_text=process_demands.reason(d),
            )  # fmt: skip
            declined.append((d.kind, item["text"]))
        # end 070
        for item in real:
            fresh.append(
                store.add_finding_tx(
                    core, slug=slug, number=number, n=store.next_n(conn, slug, number),
                    task_id=agent.task_id, source="reviewer",
                    severity=item["severity"], path=item.get("path"),
                    line=item.get("line"), text=item["text"], round=round_,
                )
            )  # fmt: skip
    if fresh and verdict == "approve":
        verdict = "changes"  # an approve that adds findings is not one
    open_now = store.findings(conn, slug, number, open_only=True)
    from switchboard.compose import review_fallback  # 038 D8

    review = text.review_body(
        str(body.get("text") or ""), open_now, accepted, verdict, sha, round_,
        note=review_fallback.note(core, agent.agent_id),
        admits=admits if verdict == "approve" else None,
        declined=declined,  # 070 D3
    )  # fmt: skip
    inline = [
        {"path": f.path, "line": f.line, "body": text.inline_body(f)}
        for f in fresh
        if f.path and f.line
    ]
    try:
        rid, _ = await rgh.post_review(
            auth, slug, number, sha=sha, body=review, comments=inline,
            marker=text.review_marker(sha), runner=b.runner,
        )  # fmt: skip
    except GitHubError as exc:
        _line(
            core,
            agent.task_id,
            f"Core could not post the review on PR #{number}: {exc}",
        )
        return f" Core could not post it on PR #{number}."
    try:
        items = await gh_reads.pr_items(auth, slug, number, runner=b.runner)
    except GitHubError:
        items = []
    changes = store.changes_rounds(conn, slug, number) + (verdict == "changes")
    capped = verdict == "changes" and changes > cap(core, b.config)
    state = "approved" if verdict == "approve" else "capped" if capped else "builder"
    flagged = bool(admits) and verdict == "approve"
    if flagged:
        state = "done"  # 029 D5: not a clean approve: no captain
    with core.tx():
        if last is not None:
            store.set_round_tx(core, last.id, state="done")
        rnd = store.add_round_tx(
            core, task_id=agent.task_id, slug=slug, number=number, round=round_,
            reviewed_sha=sha, verdict=verdict, review_id=rid,
            reviewer_agent=agent.agent_id, state=state,
        )  # fmt: skip
        for it in items:
            if it.kind == "review_comment" and it.in_reply_to is None:
                m = _FINDING_MARK.search(it.body)
                if m and text.is_core(it.body):
                    store.set_finding_tx(
                        core, slug, number, int(m[1]), comment_id=it.gh_id
                    )
            if last is None or text.is_core(it.body):  # round 1: the baseline
                store.mark_seen_tx(core, slug, number, f"{it.kind}:{it.gh_id}")
        notebook.core_line_tx(
            core, agent.task_id,
            f"PR #{number} review round {round_}: verdict {verdict}"
            f"{' (admits a failure)' if flagged else ''} at {sha[:7]},"
            f" {len(open_now)} open finding(s), {len(accepted)} accepted"
            + (f", {len(declined)} process demand(s) declined" if declined else ""),
        )  # fmt: skip
    # review-outcome learning Task 2 (spec D3): the conversation ended
    ended = "flagged" if flagged else state if state in ("approved", "capped") else None
    if ended is not None:
        from switchboard.review_gh import learn

        await learn.record_quietly(core, b.config, slug, number, ended)
    # end review-outcome learning Task 2
    await _after(b, auth, core, rnd, pr)
    said = f" Core posted it on PR #{number} (round {round_}, {verdict} at {sha[:7]})."
    if declined:  # 070 D3
        said += f" {len(declined)} process demand(s) declined (070): never blocking."
    return said


async def _after(
    b: _Binding, auth: GitHubAuth, core: Core, rnd: Round, pr: _Pr
) -> None:
    open_now = store.findings(core.conn, pr.slug, pr.number, open_only=True)
    if rnd.state == "approved":
        await _captain(b, core, rnd, pr)
    elif rnd.state == "capped":
        await _ask_operator(b, core, rnd, pr, open_now)
    elif rnd.state == "builder":
        note = text.builder_note(pr.slug, pr.number, pr.url, rnd.round,
                                 rnd.reviewed_sha, open_now)  # fmt: skip
        await _to_builder(b, core, rnd.task_id, note, len(open_now), pr)


async def _captain(b: _Binding, core: Core, rnd: Round, pr: _Pr) -> None:
    from switchboard.core import crew_link

    link = crew_link.for_config(core, b.config)
    if link is None:
        return
    note = await link.captain_enqueue(pr.number, pr.slug)
    _line(
        core, rnd.task_id, f"PR #{pr.number} approved at {rnd.reviewed_sha[:7]}: {note}"
    )


async def _ask_operator(
    b: _Binding, core: Core, rnd: Round, pr: _Pr, open_now: list[Finding]
) -> None:
    question = text.cap_question(pr.number, pr.url, open_now)
    try:
        with core.tx():
            questions.raise_ask_tx(
                core, rnd.task_id, question=question, options=list(CAP_OPTIONS),
                why=f"the builder had its {cap(core, b.config)} review round(s)",
                recommendation="Read the open threads on GitHub and decide",
            )  # fmt: skip
    except ValueError as exc:
        _line(
            core,
            rnd.task_id,
            f"PR #{pr.number}: review rounds used up; not asked ({exc})",
        )


def _builder(core: Core, task_id: str) -> records.Agent | None:
    live = [a for a in records.agents(core, task_id, live_only=True)
            if a.capability == "build"]  # fmt: skip
    return live[-1] if live else None


async def _to_builder(
    b: _Binding, core: Core, task_id: str, note: str, count: int, pr: _Pr
) -> bool:
    builder = _builder(core, task_id)
    if builder is None:
        _wake(b, task_id, f"No live build agent to answer {count} review finding(s)"
              f" on PR #{pr.number}: spawn or re-brief one")  # fmt: skip
        return False
    try:
        await agents.message(b.manager, core, builder.agent_id, note)
    except Exception as exc:
        log.warning("the builder %s was not woken: %s", builder.agent_id, exc)
        _wake(b, task_id, f"Builder {builder.agent_id} could not be sent {count}"
              f" review finding(s) on PR #{pr.number}")  # fmt: skip
        return False
    _line(core, task_id, f"Builder {builder.agent_id} asked to answer {count}"
          f" finding(s) on PR #{pr.number}")  # fmt: skip
    return True


# --- a conversation pass ----------------------------------------------------------


async def advance(
    core: Core, task_id: str, *, items: list[GhItem] | None = None
) -> None:
    """A conversation pass (see the module docstring). Never raises."""
    bound = _bound(core)
    if bound is None:
        return
    b, auth = bound
    try:
        pr = _pr(core, b.config, task_id)
        if pr is None or store.latest_round(core.conn, pr.slug, pr.number) is None:
            return
        async with _lock(b, task_id):
            await _pass(b, auth, core, task_id, pr, items)
    except Exception:
        log.exception("the review conversation pass of %s failed", task_id)


async def on_watch_pass(core: Core, watch: Any, items: list[GhItem]) -> None:
    """The PR watcher read `items` of a watched PR: a pass on its task."""
    if _bound(core) is None:
        return
    rnd = store.latest_round(core.conn, watch.slug, watch.number)
    if rnd is not None:
        await advance(core, rnd.task_id, items=items)


def _record(
    core: Core, pr: _Pr, task_id: str, rnd: Round, items: list[GhItem]
) -> list[Finding]:
    """Record the unseen items (one transaction); the operator's findings,
    new or reopened."""
    conn, slug, number = core.conn, pr.slug, pr.number
    raised: list[Finding] = []
    with core.tx():
        for it in sorted(items, key=lambda i: (i.created_at, i.gh_id)):
            key = f"{it.kind}:{it.gh_id}"
            if store.seen(conn, slug, number, key):
                continue
            store.mark_seen_tx(core, slug, number, key)
            if it.kind == "review" and not it.body.strip():
                continue
            # 073 Human QA: a tester's `/qa` answer is compose/qa.py's
            from switchboard.compose import qa

            if it.kind == "issue_comment" and qa.answer(it.body) is not None:
                continue
            # end 073
            if text.is_core(it.body):
                m = _FINDING_MARK.search(it.body)
                if it.kind == "review_comment" and it.in_reply_to is None and m:
                    store.set_finding_tx(
                        core, slug, number, int(m[1]), comment_id=it.gh_id
                    )
                continue
            thread = None
            if it.kind == "review_comment" and it.in_reply_to is not None:
                row = conn.execute(
                    "SELECT n FROM gh_review_findings WHERE slug = ? AND number = ?"
                    " AND comment_id = ?",
                    (slug, number, it.in_reply_to),
                ).fetchone()
                thread = store.finding(conn, slug, number, row["n"]) if row else None
            ans = text.parse_answer(it.body)
            if ans is not None:
                f = thread or store.finding(conn, slug, number, ans.n)
                if f is not None and f.state != "accepted":
                    store.set_finding_tx(
                        core, slug, number, f.n, state="answered", answer_kind=ans.kind,
                        answer_sha=ans.sha, answer_text=ans.text,
                    )  # fmt: skip
                continue
            said = text.one_line(it.body, 600)
            if thread is not None:  # the operator joins a finding's thread
                store.set_finding_tx(
                    core, slug, number, thread.n, state="open", answer_kind=None,
                    answer_sha=None, answer_text=None,
                    text=f"{thread.text[:300]} | operator: {said}"[:1000],
                )  # fmt: skip
                got = store.finding(conn, slug, number, thread.n)
            else:
                root = it.kind == "review_comment" and it.in_reply_to is None
                got = store.add_finding_tx(
                    core, slug=slug, number=number, n=store.next_n(conn, slug, number),
                    task_id=task_id, source="operator", severity="operator",
                    path=it.path if root else None, line=it.line if root else None,
                    text=said or "(no text)", round=rnd.round,
                    comment_id=it.gh_id if root else None,
                )  # fmt: skip
            assert got is not None
            raised.append(got)
    return raised


async def _pass(
    b: _Binding, auth: GitHubAuth, core: Core, task_id: str, pr: _Pr,
    items: list[GhItem] | None,
) -> None:  # fmt: skip
    conn, slug, number = core.conn, pr.slug, pr.number
    if items is None:
        try:
            items = await gh_reads.pr_items(auth, slug, number, runner=b.runner)
        except GitHubError as exc:
            log.info("review conversation of %s: no read (%s)", task_id, exc)
            return
    rnd = store.latest_round(conn, slug, number)
    assert rnd is not None
    raised = _record(core, pr, task_id, rnd, items)
    if raised:
        await _operator_findings(b, auth, core, task_id, pr, rnd, raised)
        rnd = store.latest_round(conn, slug, number)
        assert rnd is not None
    if rnd.state != "builder":
        return
    open_now = store.findings(conn, slug, number, open_only=True)
    if not open_now or any(f.state != "answered" for f in open_now):
        return
    try:
        head = (await gh_reads.pr_state(auth, slug, number, runner=b.runner)).head_sha
    except GitHubError as exc:
        log.info("review conversation of %s: no head (%s)", task_id, exc)
        return
    deltas = any(f.answer_kind == "delta" for f in open_now)
    if deltas and head == rnd.reviewed_sha:
        key = f"review_gh.waiting.{rnd.id}"
        if core.get_kv(key) is None:
            core.set_kv(key, "1")
            _line(core, task_id, f"PR #{number}: the builder answered every finding;"
                  " the recheck waits for the push of its fixes")  # fmt: skip
        return
    if rnd.recheck_head == head:
        return  # one recheck per (round, head)
    await _recheck(b, core, task_id, pr, rnd, head, open_now)


async def _operator_findings(
    b: _Binding, auth: GitHubAuth, core: Core, task_id: str, pr: _Pr, rnd: Round,
    raised: list[Finding],
) -> None:  # fmt: skip
    nums = ", ".join(f"#{f.n}" for f in raised)
    _line(
        core,
        task_id,
        f"PR #{pr.number}: the operator's comment(s) are finding(s) {nums}",
    )
    if rnd.state in ("approved", "done"):
        with core.tx():
            store.set_round_tx(core, rnd.id, state="builder")
    if rnd.state == "capped":
        return  # the operator owns the PR now
    note = text.builder_note(pr.slug, pr.number, pr.url, rnd.round,
                             rnd.reviewed_sha, raised)  # fmt: skip
    if _builder(core, task_id) is not None:
        await _to_builder(b, core, task_id, note, len(raised), pr)
        return
    # no builder (the task finished): crew's merge check must still see them
    lines = "\n".join(text.finding_line(f) for f in raised)
    try:
        await rgh.issue_comment(auth, pr.slug, pr.number, text.core_reply(lines),
                                runner=b.runner)  # fmt: skip
    except GitHubError as exc:
        _line(core, task_id, f"PR #{pr.number}: findings {nums} not listed ({exc})")


async def _recheck(
    b: _Binding, core: Core, task_id: str, pr: _Pr, rnd: Round, head: str,
    answered: list[Finding],
) -> None:  # fmt: skip
    note = text.recheck_note(pr.number, rnd.round + 1, rnd.reviewed_sha, head, answered)
    reviewer = None
    if rnd.reviewer_agent:
        try:
            reviewer = records.agent(core, rnd.reviewer_agent)
        except records.NotFound:
            reviewer = None
    try:
        if reviewer is None or reviewer.state in records.ENDED_STATES:
            reviewer = await _respawn(b, core, task_id, reviewer, head)
        await agents.message(b.manager, core, reviewer.agent_id, note)
    except Exception as exc:
        log.warning("the recheck of PR #%s was not sent: %s", pr.number, exc)
        _wake(b, task_id, f"PR #{pr.number}: the recheck could not reach a reviewer"
              f" ({str(exc)[:120]}): spawn a review agent at {head[:7]}")  # fmt: skip
        return
    with core.tx():
        store.set_round_tx(core, rnd.id, state="recheck", recheck_head=head,
                           reviewer_agent=reviewer.agent_id)  # fmt: skip
        notebook.core_line_tx(
            core, task_id,
            f"PR #{pr.number}: {reviewer.agent_id} rechecks the deltas at {head[:7]}",
        )  # fmt: skip


async def _respawn(
    b: _Binding, core: Core, task_id: str, old: records.Agent | None, head: str
) -> records.Agent:
    """A review agent in place of the ended one (050's respawn, at `head`)."""
    if old is None:
        raise ValueError("the reviewer is unknown")
    brief = (core.get_task(old.agent_id).body or "").strip() or "Review the PR."
    return await agents.spawn(
        b.manager, core, b.config, task_id, brief=brief[: agents.BRIEF_MAX],
        runtime=old.runtime, capability="review", account=old.account,
        checkout_ref=head,
    )  # fmt: skip


async def on_merged(core: Core, slug: str, number: int) -> None:
    """Review-outcome learning (spec D3): the PR merged: its conversation's
    outcomes are recorded again, ended `merged`. Never raises."""
    b = _BINDINGS.get(core)
    if b is None or not on(b.config):
        return
    from switchboard.review_gh import learn

    await learn.record_quietly(core, b.config, slug, number, "merged")


# --- finish -----------------------------------------------------------------------


def finish_block(core: Core, config: Config, task_id: str) -> str | None:
    """Why `finish(pr)` waits (D11), or None."""
    if not on(config):
        return None
    pr = _pr(core, config, task_id)
    if pr is None:
        return None
    rnd = store.latest_round(core.conn, pr.slug, pr.number)
    if rnd is None or rnd.state == "capped":
        return None
    open_now = store.findings(core.conn, pr.slug, pr.number, open_only=True)
    if not open_now and rnd.state != "recheck":
        return None
    return (
        f"not finished: {len(open_now)} review finding(s) are open on PR #{pr.number}"
        f" (round {rnd.round}, {rnd.state}): wait for the builder's answers and the"
        " recheck"
    )
