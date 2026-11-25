"""The PR watcher's poll pass (P2 Task 3; 017 items 1-3, CC1).

Code alone polls GitHub: the `pr_watch` job (every 60 s) runs `poll_due`,
which passes over each due watch one at a time. One pass, in order:

1. `pr_state`. MERGED or CLOSED: stop the watch with that reason, notify
   once, run the merge hook (`merge_next.on_merged`) for a merge, then the
   stack hook (`restack.on_ended`: a composed stack's next PR). Done.
2. Past `deadline_at`: stop `timeout`, notify once. Done.
3. `pr_items`, every page of all three endpoints. The first successful pass
   of a manual watch records what is there as the baseline (no notice); a
   delivery watch takes no baseline (R17). Later, new items by
   anyone but Switchboard's gh login make one `comments:<digest>` notice
   (sha1 over the sorted `kind:gh_id` keys: ids of the three endpoints may
   collide, so no max id is used).
   Items are tracked by id, never by a time window, so a comment dated
   before the last poll is still new.
4. A moved head is stored with `head_seen_at` and checks `unknown`.
5. `pr_checks` + `classify_checks`: "none" is `waiting` until
   `checks_grace_minutes` after the head was seen, then `none` with one
   `no_ci:<head7>` notice; failed and passed notify once per head.
6. Success: errors cleared, next poll `poll_seconds` out.

Every read happens before any write, so a failed read (`ReadError`, a
page-2 failure included) writes nothing of the pass: it counts an error and
backs off (`backoff_minutes`), and at `max_consecutive_errors` parks the
watch with one notice. A rate limit (`RateLimited`) only moves the next poll
to the reset; it is never an error and never parks.

Later tasks hook in at the marked call sites after a successful pass (Task
7 queues judgements, Task 8 the delta re-review).
"""

import asyncio
import hashlib
import json
import logging
import re
import weakref
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Literal

from switchboard.config import PrWatchSettings
from switchboard.core.github import GitHubAuth, GitHubError, Runner, run_cmd
from switchboard.core.models import agent_title
from switchboard.core.service import Core
from switchboard.core.store import iso
from switchboard.prwatch import (
    delta,  # P2 Task 8
    gh_reads,
    merge_next,
    notices,
    store,
)
from switchboard.prwatch.gh_reads import (
    ChecksRead,
    GhItem,
    PrState,
    RateLimited,
    ReadError,
)
from switchboard.prwatch.store import WatchRow

log = logging.getLogger(__name__)

PollOutcome = Literal["ok", "stopped", "error", "rate_limited", "parked"]

EVERY = timedelta(seconds=60)
FAILED_NAMES_MAX = 5
CHECK_NAME_MAX = 60
REWATCH_LABEL = "Re-watch"


def rewatch_data(watch_id: str) -> str:
    """The Re-watch button's callback data (Task 4 answers it)."""
    from switchboard.prwatch import actions  # P2 final: the shared callback shape

    return actions.callback("rewatch", watch_id)


@dataclass
class _Binding:
    settings: Callable[[], PrWatchSettings]
    auth: GitHubAuth | None
    runner: Runner
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)


_BINDINGS: "weakref.WeakKeyDictionary[Core, _Binding]" = weakref.WeakKeyDictionary()
_LOGINS: "weakref.WeakKeyDictionary[Core, str]" = weakref.WeakKeyDictionary()


def bind(
    core: Core,
    *,
    settings: Callable[[], PrWatchSettings],
    auth: GitHubAuth | None,
    runner: Runner = run_cmd,
) -> None:
    """The daemon's watcher for `core` (what `poll_one` uses)."""
    _BINDINGS[core] = _Binding(settings, auth, runner)
    _LOGINS.pop(core, None)


async def poll_due(
    core: Core,
    settings: PrWatchSettings,
    auth: GitHubAuth | None,
    *,
    now: datetime,
    runner: Runner = run_cmd,
) -> list[str]:
    """One pass over every due watch, one at a time; their ids."""
    if not settings.enabled or auth is None:
        return []
    # P2 final: a parked watch past its deadline is stopped `timeout`
    for parked in store.parked_past_deadline(core.conn, now):
        try:
            _timed_out(core, parked, settings, now)
        except Exception:
            log.exception("timing out parked watch %s failed", parked.id)
    # end P2 final
    polled: list[str] = []
    for watch in store.due_watches(core.conn, now):
        # P2 final: one watch can never stop the others
        try:
            await _locked(core, watch.id, settings, auth, runner, now, force=False)
        except Exception:
            log.exception("polling watch %s failed", watch.id)
            try:
                _failed(core, watch, settings, "failed", now)
            except Exception:
                log.exception("recording the failure of watch %s failed", watch.id)
        # end P2 final
        polled.append(watch.id)
    # 071: the operator's Merge presses, after the watches' pass
    from switchboard.prwatch import merge_lane

    try:
        await merge_lane.drive_due(core, settings, auth, now=now, runner=runner)
    except Exception:
        log.exception("driving the merge lane failed")
    # end 071
    return polled


async def poll_one(
    core: Core, watch_id: str, *, now: datetime, force: bool = False
) -> PollOutcome:
    """One pass over one watch with the daemon's watcher. `force` ignores
    `next_poll_at` ("check now"). A parked or stopped watch is not polled."""
    b = _BINDINGS.get(core)
    if b is None or b.auth is None:
        raise LookupError("the PR watcher is not running (no GitHub login)")
    # P2 final: "check now" honors the switch too
    if not b.settings().enabled:
        raise LookupError("the PR watcher is switched off (pr_watch.enabled)")
    # end P2 final
    return await _locked(core, watch_id, b.settings(), b.auth, b.runner, now, force)


async def _locked(
    core: Core,
    watch_id: str,
    settings: PrWatchSettings,
    auth: GitHubAuth,
    runner: Runner,
    now: datetime,
    force: bool,
) -> PollOutcome:
    b = _BINDINGS.get(core)
    if b is None:
        return await _poll(core, watch_id, settings, auth, runner, now, force)
    async with b.lock:  # the job and "check now" never pass over a watch at once
        return await _poll(core, watch_id, settings, auth, runner, now, force)


@dataclass(frozen=True)
class _Reads:
    pr: PrState
    items: list[GhItem]
    login: str
    checks: ChecksRead


async def _poll(
    core: Core,
    watch_id: str,
    s: PrWatchSettings,
    auth: GitHubAuth,
    runner: Runner,
    now: datetime,
    force: bool,
) -> PollOutcome:
    w = store.get_watch(core.conn, watch_id)
    if w is None or w.state == "stopped":
        return "stopped"
    if w.state == "parked":
        return "parked"
    if not force and w.next_poll_at > iso(now):
        return "ok"
    try:
        pr = await gh_reads.pr_state(auth, w.slug, w.number, runner=runner)
        if pr.state in ("MERGED", "CLOSED"):
            return await _ended(core, w, pr, now, auth=auth, runner=runner)
        if iso(now) >= w.deadline_at:
            return _timed_out(core, w, s, now)
        items = await gh_reads.pr_items(auth, w.slug, w.number, runner=runner)
        login = await _login(core, auth, runner)
        checks = await gh_reads.pr_checks(auth, w.slug, w.number, runner=runner)
    except RateLimited as exc:
        return _rate_limited(core, w, exc, now)
    except ReadError as exc:
        return _failed(core, w, s, exc.kind, now)
    outcome = _record(core, w, s, _Reads(pr, items, login, checks), now)
    if outcome == "ok":
        # P2 Task 7
        from switchboard.prwatch import judge

        try:
            await judge.queue_after_pass(core, w.id, s, auth, now=now, runner=runner)
        except Exception:
            log.exception("queueing a judgement for watch %s failed", w.id)
        # end P2 Task 7
        # P2 Task 8
        await delta.maybe_delta(core, w, now=now, settings=s, auth=auth, runner=runner)
        # end P2 Task 8
        # 055 Task 5: the operator's comments and the builder's answers
        from switchboard.review_gh import flow as review_flow

        await review_flow.on_watch_pass(core, w, items)
        # end 055 Task 5
        # 091 Task 5: a native task's PR wakes its session
        from switchboard.native import wakes as native_wakes

        try:
            await native_wakes.on_watch_pass(
                core, None, w, pr, items, checks, auth=auth, runner=runner
            )
        except Exception:
            log.exception("the native wakes of watch %s failed", w.id)
        # end 091 Task 5
        # 073 Human QA: a tester's `/qa pass` or `/qa fail`
        from switchboard.compose import qa

        await qa.on_watch_pass(core, w, items)
        # end 073
        # 013 D5: an approved plan task's PR starts its dependents
        from switchboard.compose import plan_run

        await plan_run.on_review_pass(core, w.url, items)
        # end 013
        # stacked PRs review M1: a retarget a lower PR's merge left pending
        from switchboard.prwatch import restack

        try:
            await restack.retry_on_pass(core, w, pr, auth=auth, runner=runner, now=now)
        except Exception:
            log.exception("the pending retarget of watch %s failed", w.id)
        # 081: the CI watcher's step (per-check rows, saved logs, holds)
        from switchboard.prwatch import ci_watch

        try:
            await ci_watch.run_step(core, w.id, auth=auth, runner=runner, now=now)
        except Exception:
            log.exception("the CI step of watch %s failed", w.id)
        # end 081
        # 091 Task 8: a native draft PR that became ready pings its reviewers
        from switchboard.native import review_ping

        try:
            await review_ping.on_watch_pass(core, w, pr)
        except Exception:
            log.exception("the native review ping of watch %s failed", w.id)
        # end 091 Task 8
    return outcome


async def _login(core: Core, auth: GitHubAuth, runner: Runner) -> str:
    """Switchboard's own gh login (its comments are never "new"), read once."""
    login = _LOGINS.get(core)
    if login is not None:
        return login
    from switchboard.workflow.github_pr import gh_login

    try:
        login = await gh_login(auth, runner=runner)
    except GitHubError as exc:
        raise ReadError("failed", "could not read Switchboard's GitHub login") from exc
    _LOGINS[core] = login
    core.set_kv(store.LOGIN_KV, login)  # P2 final: the open-item count reads it
    return login


# --- writes (one transaction each; notices posted after the commit) ----------


def _title(core: Core, w: WatchRow) -> str:
    if w.task_id is None:
        return w.slug
    from switchboard.workflow import records

    try:
        task = core.get_task(w.task_id)
    except Exception:
        return w.slug
    source = records.task_source(core, task.id)
    return agent_title(task, source.source if source is not None else None)


def _text(w: WatchRow, line: str) -> str:
    return f"{line}\n{w.url}"


def _live(core: Core, w: WatchRow, *, parked_ok: bool = False) -> bool:
    """Inside the pass's transaction: still watching (an operator stop or a
    concurrent pass wins)."""
    now_row = store.get_watch(core.conn, w.id)
    return now_row is not None and (
        now_row.state == "watching" or (parked_ok and now_row.state == "parked")
    )


def _other_live(core: Core, w: WatchRow) -> bool:
    """Another watch of `w`'s task is live (a stack's other PR, stacked PRs)."""
    row = core.conn.execute(
        "SELECT 1 FROM pr_watches WHERE task_id = ? AND id != ? AND state != 'stopped'",
        (w.task_id, w.id),
    ).fetchone()
    return row is not None


async def _ended(
    core: Core,
    w: WatchRow,
    pr: PrState,
    now: datetime,
    *,
    auth: GitHubAuth | None = None,  # stacked PRs Task 4
    runner: Runner = run_cmd,
) -> PollOutcome:
    merged = pr.state == "MERGED"
    reason: store.StopReason = "merged" if merged else "closed"
    native = _native(core, w)  # 091 Task 5
    title = _title(core, w)
    line = (
        f"PR #{w.number} merged ({title}); stopped watching it."
        if merged
        else f"PR #{w.number} closed without merging ({title}); stopped watching it."
    )
    with core.tx():
        if not _live(core, w):
            return "stopped"
        core.conn.execute(
            "UPDATE pr_watches SET pr_state = ?, last_poll_at = ?, updated_at = ?"
            " WHERE id = ?",
            (pr.state, iso(now), iso(now), w.id),
        )
        store.stop_watch_tx(core.conn, w.id, reason, now)
        # Pair Task 4: the PR ended: its task's items are over
        # stacked PRs: only once no other watch of the task is live
        if w.task_id is not None and not _other_live(core, w):
            from switchboard import attention_store

            attention_store.close_for_task_tx(core, w.task_id, f"pr {reason}")
        # end Pair Task 4
        # 075 Task 1: the merged or closed notice is recorded after the close,
        # so it stays open as the task's unread news until the operator looks
        message_id = notices.notify_once_tx(core, w.id, reason, _text(w, line), now=now)
    notices.post(core, message_id)
    if merged:
        stopped = store.get_watch(core.conn, w.id)
        assert stopped is not None
        try:
            # 091 Task 5: a native plan PR is the session's, never draft tasks
            if not native:
                await merge_next.on_merged(core, stopped, now=now)
        except Exception:
            log.exception("the merge hook failed for watch %s", w.id)
        # review-outcome learning Task 2: the conversation's outcomes at merge
        from switchboard.review_gh import flow as review_flow

        await review_flow.on_merged(core, w.slug, w.number)
        # end review-outcome learning Task 2
        # 013 D5, D6: a merged plan task's PR starts (or restacks) dependents
        from switchboard.compose import plan_run

        if not native:  # 091 Task 5
            await plan_run.on_merged(core, w.url)
        # end 013
    # 091 Task 5: the merge or close wakes the native session
    if native:
        from switchboard.native import wakes as native_wakes

        try:
            await native_wakes.on_ended(core, w, pr)
        except Exception:
            log.exception("the native end of watch %s failed", w.id)
    # end 091 Task 5
    # stacked PRs Task 4: the next PR of a composed stack is retargeted
    if auth is not None:
        from switchboard.prwatch import restack

        try:
            await restack.on_ended(core, w, pr, auth=auth, runner=runner, now=now)
        except Exception:
            log.exception("the stack hook failed for watch %s", w.id)
    # end stacked PRs Task 4
    return "stopped"


# 091 Task 5
def _native(core: Core, w: WatchRow) -> bool:
    """`w` watches a native task's PR: its comments, CI and merge wake the
    session instead of notifying the operator (spec 2026-11-25-091 §8)."""
    from switchboard.native import store as native_store

    return native_store.pr_for(core, w.slug, w.number) is not None


# end 091 Task 5


def _timed_out(
    core: Core, w: WatchRow, s: PrWatchSettings, now: datetime
) -> PollOutcome:
    line = (
        f"Stopped watching PR #{w.number} ({_title(core, w)}): no merge or close"
        f" within {s.deadline_days} days."
    )
    with core.tx():
        if not _live(core, w, parked_ok=True):
            return "stopped"
        store.stop_watch_tx(core.conn, w.id, "timeout", now)
        message_id = notices.notify_once_tx(
            core, w.id, "timeout", _text(w, line), now=now
        )
        # Pair Task 21: the watch is over: the task's PR items close (its
        # timeout notice, on its way to Telegram, closes once sent)
        if w.task_id is not None:
            from switchboard import attention_store

            attention_store.close_watch_items_tx(core, w.task_id, "watch timed out")
        # end Pair Task 21
    notices.post(core, message_id)
    return "stopped"


def _rate_limited(
    core: Core, w: WatchRow, exc: RateLimited, now: datetime
) -> PollOutcome:
    with core.tx():
        if not _live(core, w):
            return "stopped"
        core.conn.execute(
            "UPDATE pr_watches SET next_poll_at = ?, last_error = 'rate_limited',"
            " updated_at = ? WHERE id = ?",
            (iso(exc.retry_at), iso(now), w.id),
        )
        store._event(
            core.conn, now, w.id, "pr_watch.rate_limited", retry_at=iso(exc.retry_at)
        )
    return "rate_limited"


def _failed(
    core: Core, w: WatchRow, s: PrWatchSettings, kind: str, now: datetime
) -> PollOutcome:
    errors = w.errors + 1
    parking = errors >= s.max_consecutive_errors
    backoff = s.backoff_minutes[min(errors - 1, 3, len(s.backoff_minutes) - 1)]
    message_id = None
    with core.tx():
        if not _live(core, w):
            return "stopped"
        core.conn.execute(
            "UPDATE pr_watches SET errors = ?, last_error = ?, next_poll_at = ?,"
            " state = ?, updated_at = ? WHERE id = ?",
            (
                errors, kind, iso(now + timedelta(minutes=backoff)),
                "parked" if parking else "watching", iso(now), w.id,
            ),
        )  # fmt: skip
        store._event(core.conn, now, w.id, "pr_watch.error", error=kind, errors=errors)
        if parking:
            store._event(core.conn, now, w.id, "pr_watch.parked", errors=errors)
            line = (
                f"Paused watching PR #{w.number} ({_title(core, w)}) after"
                f" {errors} failed reads in a row (last: {kind})."
                " Re-watch to try again."
            )
            message_id = notices.notify_once_tx(
                core, w.id, f"parked:{errors}@{iso(now)}",
                _text(w, line), now=now,
            )  # fmt: skip
    if parking:
        notices.post(core, message_id, [(REWATCH_LABEL, rewatch_data(w.id))])
        return "parked"
    return "error"


_UNSAFE = re.compile(r"[^\w .:/()+-]")


def _check_name(name: str) -> str:
    return _UNSAFE.sub("", name)[:CHECK_NAME_MAX].strip() or "(unnamed)"


def _record(
    core: Core, w: WatchRow, s: PrWatchSettings, r: _Reads, now: datetime
) -> PollOutcome:
    pending: list[str | None] = []
    title = _title(core, w)
    head7 = r.pr.head_sha[:7]
    quiet = _native(core, w)  # 091 Task 5: no comment or CI notice
    with core.tx():
        if not _live(core, w):
            return "stopped"
        current = store.get_watch(core.conn, w.id)
        assert current is not None
        # P2 final (R17): a delivery watch takes no baseline; everything not
        # by Switchboard's own login is new on its first pass.
        baseline = current.last_poll_at is None and current.origin != "delivery"
        # end P2 final
        new = store.upsert_items_tx(
            core.conn, w.id, list(r.items), baseline=baseline, cap=s.body_cap_chars
        )
        if not baseline:
            fresh = set(new)
            theirs = [
                it
                for it in r.items
                if (it.kind, it.gh_id) in fresh and it.author != r.login
            ]
            if theirs and not quiet:  # 091 Task 5
                digest = _items_digest(theirs)
                line = (
                    f"{len(theirs)} new review comment(s) on PR #{w.number} ({title})"
                )
                pending.append(
                    notices.notify_once_tx(
                        core, w.id, f"comments:{digest}", _text(w, line), now=now
                    )
                )
        moved = r.pr.head_sha != current.head_sha
        head_seen_at = now if moved else _when(current.head_seen_at, now)
        # 081: the repo's ci.ignore_checks are not judged (CI watcher on)
        from switchboard.prwatch import ci_watch

        checks_read, only_ignored = ci_watch.drop_ignored(core, w.slug, r.checks)
        verdict = gh_reads.classify_checks(checks_read)
        if only_ignored:
            verdict = "passed"  # every check is ignored: nothing to wait on
        judged = checks_read.required or checks_read.all
        # end 081
        if verdict == "none":
            grace_end = head_seen_at + timedelta(minutes=s.checks_grace_minutes)
            checks = "waiting" if now < grace_end else "none"
            if checks == "none" and not quiet:  # 091 Task 5
                line = (
                    f"No CI reported on PR #{w.number} ({title}) at {head7}"
                    f" after {s.checks_grace_minutes} minutes."
                )
                pending.append(
                    notices.notify_once_tx(
                        core, w.id, f"no_ci:{head7}", _text(w, line), now=now
                    )
                )
        else:
            checks = verdict
        if verdict == "failed" and not quiet:  # 091 Task 5
            failing = [
                _check_name(c.name) for c in judged if c.bucket in ("fail", "cancel")
            ]
            names = ", ".join(failing[:FAILED_NAMES_MAX])
            if len(failing) > FAILED_NAMES_MAX:
                names += f" and {len(failing) - FAILED_NAMES_MAX} more"
            line = f"Checks failed on PR #{w.number} ({title}) at {head7}: {names}"
            pending.append(
                notices.notify_once_tx(
                    core, w.id, f"checks_failed:{head7}", _text(w, line), now=now
                )
            )
        elif verdict == "passed" and not quiet:  # 091 Task 5
            line = f"Checks passed on PR #{w.number} ({title}) at {head7}."
            # 081
            if only_ignored:
                line += " Only ignored checks ran (ci.ignore_checks)."
            # end 081
            pending.append(
                notices.notify_once_tx(
                    core, w.id, f"checks_passed:{head7}", _text(w, line), now=now
                )
            )
        checks_json = json.dumps(
            [[_check_name(c.name), c.bucket] for c in judged], separators=(",", ":")
        )
        core.conn.execute(
            "UPDATE pr_watches SET pr_state = ?, head_sha = ?, head_seen_at = ?,"
            " base_ref = ?, head_ref = ?, checks = ?, checks_json = ?, errors = 0,"
            " last_error = NULL, next_poll_at = ?, last_poll_at = ?, updated_at = ?"
            " WHERE id = ?",
            (
                r.pr.state, r.pr.head_sha, iso(head_seen_at), r.pr.base_ref,
                r.pr.head_ref, checks, checks_json,
                iso(now + timedelta(seconds=s.poll_seconds)), iso(now), iso(now),
                w.id,
            ),
        )  # fmt: skip
        if moved:
            store._event(core.conn, now, w.id, "pr_watch.head", head_sha=r.pr.head_sha)
    for message_id in pending:
        notices.post(core, message_id)
    return "ok"


def _items_digest(items: list[GhItem]) -> str:
    """The comments notice key: the first 12 hex of sha1 over the sorted
    `kind:gh_id` strings (ruling R8)."""
    keys = sorted(f"{it.kind}:{it.gh_id}" for it in items)
    return hashlib.sha1("\n".join(keys).encode()).hexdigest()[:12]


def _when(stamp: str | None, default: datetime) -> datetime:
    return datetime.fromisoformat(stamp) if stamp else default
