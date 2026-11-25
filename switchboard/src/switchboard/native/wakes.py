"""Wakes: what a parked native session is woken by (091 Task 5; spec
2026-11-25-091 §7.2, §7.3, §8).

The PR watcher's pass over a native task's PR (`prwatch/poller.py`) hands its
items, checks and merge state to `on_watch_pass`; a merge or close goes to
`on_ended`. Each event becomes one `native_wakes` row, at most one per (task,
key), so a second pass or a restart writes nothing new:

- a review (`review:<gh id>`) or a comment (`comment:<kind>:<gh id>`) by a
  login with write access (OWNER, MEMBER, COLLABORATOR) or one of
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
    judged = read.required or read.all
    names = [c.name for c in judged if c.bucket in ("fail", "cancel")]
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
    approved_by: str | None = None
    for it in sorted(items, key=lambda i: (i.created_at or "", i.gh_id)):
        if own and it.author == own:
            continue  # the session's own reply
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
                    if approved_by is None:
                        approved_by = it.author
                    continue
            line = (
                f"Review on {url} by {it.author} ({_STATE_WORDS[state]}):"
                f" {_link(url, it)}"
            )
            wakes.append(_Wake(key, "review", _with_body(line, it.body)))
        else:
            line = f"Comment on {url} by {it.author}: {_link(url, it)}"
            wakes.append(_Wake(key, "comment", _with_body(line, it.body)))
    if approved_by is not None:
        text = f"Plan approved by {approved_by}. Start building."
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
        _add_tx(core, task_id, wakes)
        for key, it in ignored:
            if not _ignored_before(core, task_id, key):
                core._event(
                    "task", task_id, IGNORED, key=key, url=url, author=it.author,
                    association=it.association,
                )  # fmt: skip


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
    with core.tx():
        if merged and row.role == "plan":
            text = f"Plan PR {url} merged. Start building."
            native = store.for_task(core, task_id)
            if native is not None and native.plan_approved_at is None:
                store.set_plan_approved_tx(core, task_id, MERGED_BY)
            _add_tx(core, task_id, [_Wake(f"approved:{w.number}", "approved", text)])
            return
        text = f"{url} merged" if merged else f"{url} closed without merge"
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


async def _deliver(manager: Any, task_id: str, *, running_ok: bool = False) -> bool:
    core = manager.core
    task = core.get_task(task_id)
    if task.status in ("done", "cancelled", "queued"):
        return False
    wakes = store.undelivered(core, task_id)
    if not wakes:
        return False
    runs = core.list_runs(task_id=task_id)  # newest first
    run = runs[0] if runs else None
    if run is None:
        return False
    live = ("running", "starting") if running_ok else ()
    if run.status not in ("idle", "stopped", "done", *live):
        return False  # running or waiting: it takes them when idle
    keys = [wk.key for wk in wakes]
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
        reason = str(exc) or type(exc).__name__
        log.warning("wakes of native task %s deferred: %s", task_id, reason)
        _note_deferred(core, task_id, reason, keys)
        return False
    with core.tx():
        store.deliver_tx(core, [wk.id for wk in wakes], target.id)
        store.unpark_tx(core, task_id)
        core._event("task", task_id, DELIVERED, run_id=target.id, keys=keys)
    return True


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
                if await _deliver(manager, task_id):
                    woken.append(task_id)
            except Exception:
                log.exception("delivering the wakes of %s failed", task_id)
    return woken


async def deliver_now(manager: Any, task_id: str) -> bool:
    """The task's wakes into its session now, a running session included (in
    queue mode, read when its turn ends): the operator's own message."""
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
    """The task parked with nothing left: every recorded implementation PR
    merged or closed, at least one merged (a `direct` task: no open PR), no
    wake undelivered, and it waits on no one."""
    from switchboard.prwatch import store as prwatch_store

    if "operator" in row.waiting_on or store.undelivered(core, row.task_id):
        return False
    ended: dict[int, str | None] = {}
    prs = store.prs(core, row.task_id)
    for p in prs:
        watch = prwatch_store.watch_for_pr(core.conn, p.slug, p.number)
        ended[p.number] = (
            watch.pr_state
            if watch is not None and watch.pr_state in ("MERGED", "CLOSED")
            else None
        )
    if row.direct:
        return all(ended.values()) and not row.waiting_on
    impl = [p for p in prs if p.role == "implementation"]
    if not impl or not all(ended[p.number] for p in impl):
        return False
    return any(ended[p.number] == "MERGED" for p in impl)


async def close_if_done(manager: Any, task_id: str, run_id: str) -> bool:
    core = manager.core
    row = store.for_task(core, task_id)
    if row is None or not closable(core, row):
        return False
    core.record_event("task", task_id, CLOSED, run_id=run_id)
    await manager.close_task(task_id, "done")
    return True
