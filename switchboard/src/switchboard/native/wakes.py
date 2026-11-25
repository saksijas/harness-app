"""Wakes: what a parked native session is woken by (091 Task 5; spec
2026-11-25-091 §7.2, §7.3, §8).

The PR watcher's pass over a native task's PR (`prwatch/poller.py`) hands its
items, checks and merge state to `on_watch_pass`; a merge or close goes to
`on_ended`. Each event becomes one `native_wakes` row, at most one per (task,
key), so a second pass or a restart writes nothing new:

- a review (`review:<gh id>`) or a comment (`comment:<kind>:<gh id>`) by a
  login with an OWNER, MEMBER or COLLABORATOR association (read-only org
  members included: 091 final fix I7) or one of
  `native.agent_reviewers`, never by Switchboard's own login. Anything else
  is one `native.item_ignored` event and no wake;
- a person's approval of a plan PR (`approved:<number>`), which also records
  `plan_approved_at`/`plan_approved_by`; a plan PR merged before any approval
  writes the same key;
- failed checks on a head (`ci:<number>:<head7>`), a conflict on a head
  (`conflict:<number>:<head7>`, GitHub's mergeStateStatus DIRTY);
- an implementation PR merged or closed (`ended:<number>`);
- the operator's message (`op:<message id>`, `native.service.message`).

`deliver_due` (the `native_wakes` job, every 30 s, and the end of a native
session's turn) joins a task's undelivered wakes, oldest first, into one
message and sends it into the task's session when its run is idle (a stopped
or done run is resumed first). A send that fails leaves every wake
undelivered and notes `native.wake_deferred` with the reason.
"""

import asyncio
import hashlib
import logging
import weakref
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from switchboard.config import Config
from switchboard.core.service import Core
from switchboard.native import store

log = logging.getLogger(__name__)

BODY_MAX = 4000
CUT = "… (cut; read the rest at the link)"
JOIN = "\n\n---\n\n"
EVERY = timedelta(seconds=30)

WRITERS = frozenset({"OWNER", "MEMBER", "COLLABORATOR"})
IGNORED = "native.item_ignored"
ADDED = "native.wake_added"
DELIVERED = "native.woken"
DEFERRED = "native.wake_deferred"
CLOSED = "native.closed"
REASON_MAX = 300
MERGED_BY = "merged"  # plan_approved_by of a plan PR merged before an approval

_STATE_WORDS = {
    "APPROVED": "approved",
    "CHANGES_REQUESTED": "changes requested",
    "COMMENTED": "commented",
}
_ANCHORS = {
    "review": "pullrequestreview-",
    "issue_comment": "issuecomment-",
    "review_comment": "discussion_r",
}


@dataclass
class _Binding:
    manager: Any
    config: Config


_BINDINGS: "weakref.WeakKeyDictionary[Core, _Binding]" = weakref.WeakKeyDictionary()
_LOCKS: "weakref.WeakKeyDictionary[Core, asyncio.Lock]" = weakref.WeakKeyDictionary()


def bind(core: Core, manager: Any, config: Config) -> None:
    """The daemon's manager and config for the poller's calls."""
    _BINDINGS[core] = _Binding(manager, config)


def bound_config(core: Core) -> Config | None:
    b = _BINDINGS.get(core)
    return b.config if b is not None else None


# --- texts ---------------------------------------------------------------------------


def _cut(body: str) -> str:
    body = body.strip()
    return body if len(body) <= BODY_MAX else body[:BODY_MAX] + CUT


def _with_body(line: str, body: str) -> str:
    body = _cut(body)
    return f"{line}\n\n{body}" if body else line


def _link(url: str, item: Any) -> str:
    return f"{url}#{_ANCHORS.get(item.kind, '')}{item.gh_id}"


def _head7(sha: str | None) -> str:
    return (sha or "")[:7]


# --- the watcher's pass ------------------------------------------------------------


@dataclass(frozen=True)
class _Wake:
    key: str
    kind: str
    text: str


def _ignored_before(core: Core, task_id: str, key: str) -> bool:
    row = core.conn.execute(
        "SELECT 1 FROM events WHERE subject_type = 'task' AND subject_id = ?"
        " AND kind = ? AND json_extract(data_json, '$.key') = ? LIMIT 1",
        (task_id, IGNORED, key),
    ).fetchone()
    return row is not None


def _failed_checks(core: Core, slug: str, checks: Any) -> list[str]:
    """The names of the failed checks (the repo's ignored checks dropped), or
    [] when the checks did not fail."""
    from switchboard.prwatch import ci_watch, gh_reads

    read, only_ignored = ci_watch.drop_ignored(core, slug, checks)
    if only_ignored or gh_reads.classify_checks(read) != "failed":
        return []
    from switchboard.prwatch.poller import _check_name  # 091 final fix (minor)

    judged = read.required or read.all
    names = [_check_name(c.name) for c in judged if c.bucket in ("fail", "cancel")]
    return list(dict.fromkeys(names))


async def on_watch_pass(
    core: Core,
    config: Config | None,
    w: Any,
    pr: Any,
    items: list[Any],
    checks: Any,
    *,
    auth: Any = None,
    runner: Any = None,
) -> None:
    """The watcher's pass over `w` read `pr`, `items` and `checks`: the wakes
    they make for the native task whose PR it is (nothing for any other PR).
    With `auth`, the PR's merge state is read for a conflict."""
    from switchboard.prwatch import store as prwatch_store

    row = store.pr_for(core, w.slug, w.number)
    if row is None:
        return
    config = config if config is not None else bound_config(core)
    agents = set(config.settings.native.agent_reviewers) if config else set()
    task_id, url = row.task_id, row.url
    own = prwatch_store.own_login(core.conn)
    head7 = _head7(pr.head_sha)
    merge_state = None
    if auth is not None:
        from switchboard.prwatch import gh_reads

        kw = {"runner": runner} if runner is not None else {}
        try:
            view = await gh_reads.merge_view(auth, w.slug, w.number, **kw)
            if view.head_sha == pr.head_sha:
                merge_state = view.merge_state
        except Exception:
            log.exception("reading the merge state of %s failed", url)
    wakes: list[_Wake] = []
    ignored: list[tuple[str, Any]] = []
    # fix 1: a person's plan approval is their newest verdict in the pass
    verdicts: dict[str, str] = {}
    bodies: dict[str, str] = {}  # 091 final fix (minor): the approval's body
    approved_by: str | None = None
    ordered = sorted(items, key=lambda i: (i.created_at or "", i.gh_id))
    for it in ordered:
        if own and it.author == own:
            continue  # the daemon's own reply
        if pr.author and it.author == pr.author:
            continue  # fix 1: the session's own (it opened the PR)
        key = (
            f"review:{it.gh_id}" if it.kind == "review"
            else f"comment:{it.kind}:{it.gh_id}"
        )  # fmt: skip
        if it.association not in WRITERS and it.author not in agents:
            ignored.append((key, it))
            continue
        if it.kind == "review":
            state = (it.review_state or "").upper()
            if state not in _STATE_WORDS:
                continue  # PENDING, DISMISSED: nothing to read
            if state == "APPROVED":
                if row.role != "plan":
                    continue  # an approval of an implementation PR: no wake
                person = it.author not in agents and not it.author.endswith("[bot]")
                if person:
                    verdicts[it.author] = state
                    bodies[it.author] = it.body or ""
                    continue
            if state == "CHANGES_REQUESTED":
                verdicts[it.author] = state
            line = (
                f"Review on {url} by {it.author} ({_STATE_WORDS[state]}):"
                f" {_link(url, it)}"
            )
            wakes.append(_Wake(key, "review", _with_body(line, it.body)))
        else:
            line = f"Comment on {url} by {it.author}: {_link(url, it)}"
            wakes.append(_Wake(key, "comment", _with_body(line, it.body)))
    approved_by = next((a for a, v in verdicts.items() if v == "APPROVED"), None)
    if approved_by is not None:
        text = _with_body(
            f"Plan approved by {approved_by}. Start building.",
            bodies.get(approved_by, ""),
        )  # 091 final fix (minor): as other review wakes do
        wakes.append(_Wake(f"approved:{w.number}", "approved", text))
    failed = _failed_checks(core, w.slug, checks)
    if failed and head7:
        text = f"CI failed on {url}: {', '.join(failed)}"
        wakes.append(_Wake(f"ci:{w.number}:{head7}", "ci", text))
    if merge_state == "DIRTY" and head7:
        text = f"{url} conflicts with {pr.base_ref}"
        wakes.append(_Wake(f"conflict:{w.number}:{head7}", "conflict", text))
    with core.tx():
        if approved_by is not None:
            store.set_plan_approved_tx(core, task_id, approved_by)
        added = _add_tx(core, task_id, wakes)
        for key, it in ignored:
            if not _ignored_before(core, task_id, key):
                core._event(
                    "task", task_id, IGNORED, key=key, url=url, author=it.author,
                    association=it.association,
                )  # fmt: skip
    # 091 Task 6: the notices this pass earns (never fail the pass)
    try:
        _notices(core, row, w, pr, approved_by, added)
    except Exception:
        log.exception("the native notices of %s failed", url)
    # end 091 Task 6


def _poster(core: Core) -> Any:
    b = _BINDINGS.get(core)
    return getattr(b.manager, "notify_operator", None) if b is not None else None


# 091 Task 6
def _notices(
    core: Core, row: store.NativePr, w: Any, pr: Any, approved_by: str | None,
    added: list[str],
) -> None:  # fmt: skip
    """After a pass: a draft that turned ready is "PR opened", a plan approved
    by a person is "Plan approved by ...; building", and the phase turning
    Ready to merge is "Ready to merge". Each is once per (PR, kind)."""
    from switchboard.native import prs as native_prs
    from switchboard.native import status

    post = _poster(core)
    if row.draft and not pr.is_draft:
        native_prs.opened(core, post, row)
    if approved_by is not None and f"approved:{w.number}" in added:
        status.plan_approved(core, post, row, approved_by)
    if row.role == "implementation" and pr.state == "OPEN":
        p = status.phase(core, row.task_id)
        if p is not None and p.label == "Ready to merge":
            for line in p.prs:  # every open implementation PR, once each
                if line.role == "implementation" and line.state == "OPEN":
                    number = line.url.rsplit("/", 1)[-1]
                    status.notify_once(
                        core, post, row.task_id, status.READY_TO_MERGE, number,
                        f"Ready to merge: {line.url}",
                    )  # fmt: skip


# end 091 Task 6


def _add_tx(core: Core, task_id: str, wakes: list[_Wake]) -> list[str]:
    added = []
    for wk in wakes:
        if store.add_wake_tx(core, task_id, key=wk.key, kind=wk.kind, text=wk.text):
            core._event("task", task_id, ADDED, key=wk.key, wake_kind=wk.kind)
            added.append(wk.key)
    return added


async def on_ended(core: Core, w: Any, pr: Any) -> None:
    """The native PR of `w` merged or closed: a plan PR merged before any
    approval starts the build; any other end is an `ended:` wake."""
    row = store.pr_for(core, w.slug, w.number)
    if row is None:
        return
    merged = pr.state == "MERGED"
    task_id, url = row.task_id, row.url
    if merged and row.role == "plan":
        text = f"Plan PR {url} merged. Start building."
        with core.tx():
            native = store.for_task(core, task_id)
            if native is not None and native.plan_approved_at is None:
                store.set_plan_approved_tx(core, task_id, MERGED_BY)
            _add_tx(core, task_id, [_Wake(f"approved:{w.number}", "approved", text)])
        # 091 Task 6: a plan merged before any approval starts the build
        try:
            from switchboard.native import status

            status.plan_approved(core, _poster(core), row, "the merge")
        except Exception:
            log.exception("the plan-approved notice of %s failed", url)
        # end 091 Task 6
        return
    text = f"{url} merged" if merged else f"{url} closed without merge"
    with core.tx():
        _add_tx(core, task_id, [_Wake(f"ended:{w.number}", "ended", text)])


# --- delivery ----------------------------------------------------------------------


class _Deferred(Exception):
    """The session cannot take the wakes now; the next tick tries again."""


def _limited(core: Core, alias: str | None, now: datetime) -> str | None:
    """Why `alias` cannot take a turn now (its usage limit), else None."""
    from switchboard.core import account_state

    if not alias:
        return None
    raw = account_state.get_state(core, alias).cooldown_until
    if not raw:
        return None
    try:
        until = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if until.tzinfo is None:
        until = until.replace(tzinfo=now.tzinfo)
    if until <= now:
        return None
    return f"account {alias} is at its usage limit until {raw}"


def _note_deferred(core: Core, task_id: str, reason: str, keys: list[str]) -> None:
    """One `native.wake_deferred` per reason in a row (a tick that fails the
    same way again adds nothing)."""
    reason = reason[:REASON_MAX]
    last = core.conn.execute(
        "SELECT kind, json_extract(data_json, '$.reason') AS reason FROM events"
        " WHERE subject_type = 'task' AND subject_id = ? AND kind IN (?, ?)"
        " ORDER BY id DESC LIMIT 1",
        (task_id, DEFERRED, DELIVERED),
    ).fetchone()
    if last is not None and last["kind"] == DEFERRED and last["reason"] == reason:
        return
    core.record_event("task", task_id, DEFERRED, reason=reason, keys=keys)


SENT, WAITING, DEFERRED_OUTCOME = "sent", "queued", "deferred"
OPERATOR_STOPPED = "the session was stopped by the operator: start it again to deliver"


def _last_status(core: Core, run_id: str) -> dict[str, Any]:
    """The run's newest `run.status` event's data ({} when none)."""
    events = [e for e in core.events_for("run", run_id) if e["kind"] == "run.status"]
    return events[-1] if events else {}


def _defer(core: Core, task_id: str, reason: str, keys: list[str]) -> tuple[str, str]:
    log.warning("wakes of native task %s deferred: %s", task_id, reason)
    _note_deferred(core, task_id, reason, keys)
    return DEFERRED_OUTCOME, reason[:REASON_MAX]


async def _deliver(
    manager: Any, task_id: str, *, running_ok: bool = False
) -> tuple[str, str]:
    """(SENT | WAITING | DEFERRED_OUTCOME, reason). With `running_ok` (the
    operator's own message) a running session takes the operator wakes now,
    in queue mode; every other wake waits for its idle."""
    core = manager.core
    task = core.get_task(task_id)
    if task.status in ("done", "cancelled", "queued"):
        return WAITING, ""
    wakes = store.undelivered(core, task_id)
    if not wakes:
        return WAITING, ""
    runs = core.list_runs(task_id=task_id)  # newest first
    run = runs[0] if runs else None
    if run is None:
        return WAITING, ""
    keys = [wk.key for wk in wakes]
    # fix 1: a failed run waits on its failure question; a run the operator
    # or the orchestrator stopped is never resumed by a wake
    if run.status == "failed":
        why = _last_status(core, run.id).get("error_kind") or "failed"
        return _defer(
            core, task_id,
            f"the session failed ({why}): start it again to deliver", keys,
        )  # fmt: skip
    if run.status == "stopped" and _last_status(core, run.id).get("by") in (
        "operator",
        "orchestrator",
    ):
        return _defer(core, task_id, OPERATOR_STOPPED, keys)
    if run.status in ("running", "starting"):
        # fix 1: only the operator's own words reach a working session
        wakes = [wk for wk in wakes if wk.kind == "operator"] if running_ok else []
        if not wakes:
            return WAITING, ""
        keys = [wk.key for wk in wakes]
    elif run.status not in ("idle", "stopped", "done"):
        return WAITING, ""  # waiting: it takes them when idle
    # fix 2: under crew's stop-all only the operator's own words reach a run
    # (RunManager.send): those go alone, the others wait
    crew = getattr(manager, "crew", None)
    if crew is not None and crew.stop_all_on:
        mine = [wk for wk in wakes if wk.kind == "operator"]
        if mine:
            wakes, keys = mine, [wk.key for wk in mine]
    text = JOIN.join(wk.text for wk in wakes)
    source = "operator" if all(wk.kind == "operator" for wk in wakes) else "core"
    try:
        target = run
        if run.status in ("stopped", "done"):
            got = await manager.resume_stopped(run.id)
            if got is None:
                raise _Deferred("queued for capacity")
            target = got
        elif run.status == "idle" and (
            why := _limited(core, run.account, core.clock())
        ):
            raise _Deferred(why)
        await manager.send(target.id, text, source=source)
        after = core.get_run(target.id)
        if after.status in ("failed", "stopped", "done"):
            raise _Deferred(f"the session could not take the message ({after.status})")
    except Exception as exc:
        return _defer(core, task_id, str(exc) or type(exc).__name__, keys)
    with core.tx():
        store.deliver_tx(core, [wk.id for wk in wakes], target.id)
        store.unpark_tx(core, task_id)
        core._event("task", task_id, DELIVERED, run_id=target.id, keys=keys)
    return SENT, ""


async def deliver_due(manager: Any) -> list[str]:
    """Each native task with undelivered wakes whose session can take them
    now gets them as one message; the task ids woken. Never raises."""
    core = manager.core
    lock = _LOCKS.setdefault(core, asyncio.Lock())
    if lock.locked():
        return []  # a delivery is in flight; the next tick picks up the rest
    woken: list[str] = []
    async with lock:
        try:
            due = store.tasks_with_undelivered(core)
        except Exception:
            log.exception("reading the native wakes failed")
            return []
        for task_id in due:
            try:
                if (await _deliver(manager, task_id))[0] == SENT:
                    woken.append(task_id)
            except Exception:
                log.exception("delivering the wakes of %s failed", task_id)
    return woken


async def deliver_now(manager: Any, task_id: str) -> tuple[str, str]:
    """The operator's message now: an idle (or stopped) session takes every
    waiting wake, a running one only the operator's (queue mode, read when
    its turn ends). (SENT | WAITING | DEFERRED_OUTCOME, reason)."""
    lock = _LOCKS.setdefault(manager.core, asyncio.Lock())
    async with lock:
        return await _deliver(manager, task_id, running_ok=True)


def operator_key(core: Core, task_id: str, message_id: str, text: str) -> str:
    """`op:<message id>`; a second, different text under the same message id
    (the orchestrator sends two) gets its own key."""
    from switchboard.core.store import new_id

    if not message_id:
        return f"op:{new_id('m')}"
    key = f"op:{message_id}"
    have = store.wake(core, task_id, key)
    if have is None or have.text == text:
        return key
    return f"{key}:{hashlib.sha1(text.encode()).hexdigest()[:8]}"


# --- closing -----------------------------------------------------------------------


def closable(core: Core, row: store.NativeTask) -> bool:
    """The task parked with nothing left: no wake undelivered, it waits on no
    one, and it has at least one recorded implementation PR, none of them
    open and at least one merged, direct or not (fix 2: a plan PR, which may
    stay open for good, never counts)."""
    from switchboard.prwatch import store as prwatch_store

    if "operator" in row.waiting_on or store.undelivered(core, row.task_id):
        return False
    ended: list[str | None] = []
    for p in store.prs(core, row.task_id):
        if p.role != "implementation":
            continue
        watch = prwatch_store.watch_for_pr(core.conn, p.slug, p.number)
        ended.append(
            watch.pr_state
            if watch is not None and watch.pr_state in ("MERGED", "CLOSED")
            else None
        )
    return bool(ended) and all(ended) and "MERGED" in ended


async def close_if_done(manager: Any, task_id: str, run_id: str) -> bool:
    core = manager.core
    row = store.for_task(core, task_id)
    if row is None or not closable(core, row):
        return False
    core.record_event("task", task_id, CLOSED, run_id=run_id)
    await manager.close_task(task_id, "done")
    return True
