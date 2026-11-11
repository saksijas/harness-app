"""The merge lane (071; spec 2026-11-10-071-merge-lane-design): the
operator presses Merge once on a reviewed task PR, and Core carries it in.

Agents never merge: nothing here is a tool, and only `press` (the
operator's API call) starts a request. One press binds one head. Core merges
only that head, or a head it made from it by merging main in (its own
`update-branch`, whose new head's first parent is the bound head). No rule
is ever bypassed: GitHub's answer is final, Core waits on it or stops.

`drive_due` runs from the `pr_watch` job (every 60 s), after the watches'
pass, one request at a time under one lock. Every read comes first; a pass
then writes with a compare-and-set on the request's state and head, so a
cancel or a concurrent pass wins. The Harness merge-incident model
(reference/harness/docs/merge-and-ci/merge-unknown-outcome.md): `attempted`
is committed before the merge call; an answer Core cannot classify is a wait
for one lease, never a failure, and the next pass reconciles from GitHub; a
permanent refusal is bounded (a 405 at once, a 403 or 422 the second time
at the same head). gh's stderr never reaches a row, an event or the
operator: only fixed phrases and the HTTP status.

Every surface reads `view` (the latest request of a watch): "Merging…",
"⚠ Merge blocked · <reason>" once a live request is older than
`merge_blocked_minutes`, or "Merge stopped: <detail>". The first blocked
sighting and every stop are one notice each.
"""

import asyncio
import logging
import os
import re
import sqlite3
import weakref
from dataclasses import dataclass, fields
from datetime import datetime, timedelta
from typing import Any, Literal

from switchboard.config import PrWatchSettings
from switchboard.core.github import (
    GH_BASE_ENVS,
    CmdResult,
    GitHubAuth,
    GitHubError,
    Runner,
    run_cmd,
)
from switchboard.core.service import Core, NotFound
from switchboard.core.store import iso, new_id
from switchboard.prwatch import actions, gh_reads, notices, store
from switchboard.prwatch.gh_reads import MergeView, RateLimited, ReadError
from switchboard.prwatch.store import WatchRow

log = logging.getLogger(__name__)

LIVE = ("waiting", "updating", "attempted", "queued")
ORDER = ("squash", "merge", "rebase")  # the first one allowed is used
MERGE_TIMEOUT_SECONDS = 60.0
REVIEW_NEEDED = ("REVIEW_REQUIRED", "CHANGES_REQUESTED")

Reason = Literal["checks", "review", "behind", "github"]
LABELS = {
    "checks": "checks",
    "review": "review",
    "behind": "behind",
    "github": "GitHub",
}

# The press's refusals (each writes nothing)
OFF = "The merge lane is off (pr_watch.merge_lane)."
NOT_REVIEWED = (
    "Only a Switchboard task's reviewed PR can be merged from here; merge it on GitHub."
)
NOT_READ = "The PR has not been read yet. Check it now, then try again."
UNDER_WAY = "A merge of this PR is already under way at another head; cancel it first."
NOTHING_TO_CANCEL = "There is no merge of this PR under way."
SENT = "The merge was already sent to GitHub; it can't be called back from here."

# Waits (reason, detail)
CHECKS = "Waiting for the required checks."
REVIEW = "Waiting for a required review on GitHub."
DRAFT = "The PR is a draft on GitHub."
UPDATING = "Merging main into the PR."
CONFLICT = "The PR conflicts with main: resolve it on the branch."
UNREAD = "GitHub could not be read; trying again."
FINISHING = "GitHub is finishing the merge."
QUEUED = "In the merge queue."
UNSETTLED = "GitHub has not worked out whether the PR can merge yet."
# Stops
HEAD_MOVED = (
    "The PR's branch moved after your Merge; press Merge again for the new head."
)
CLOSED = "The PR was closed without merging."
CANCELLED = "Cancelled."
NO_METHOD = "The repository allows no merge method Core may use."


def refused_text(status: int | None) -> str:
    return (
        f"GitHub refused the merge (HTTP {status})."
        if status
        else ("GitHub refused the merge.")
    )


@dataclass(frozen=True)
class Request:
    id: str
    watch_id: str
    task_id: str
    slug: str
    number: int
    decided_head: str
    head: str
    state: str
    reason: str | None
    detail: str | None
    method: str | None
    attempts: int
    refusals: int
    updated_from: str | None
    lease_until: str | None
    merge_sha: str | None
    requested_at: str
    requested_by: str
    via: str
    updated_at: str
    ended_at: str | None

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> "Request":
        return cls(**{f.name: row[f.name] for f in fields(cls)})


def get(conn: sqlite3.Connection, request_id: str) -> Request | None:
    row = conn.execute(
        "SELECT * FROM merge_requests WHERE id = ?", (request_id,)
    ).fetchone()
    return Request.from_row(row) if row else None


def live_for(conn: sqlite3.Connection, watch_id: str) -> Request | None:
    row = conn.execute(
        "SELECT * FROM merge_requests WHERE watch_id = ? AND state IN"
        " ('waiting', 'updating', 'attempted', 'queued')",
        (watch_id,),
    ).fetchone()
    return Request.from_row(row) if row else None


def latest_for(conn: sqlite3.Connection, watch_id: str) -> Request | None:
    row = conn.execute(
        "SELECT * FROM merge_requests WHERE watch_id = ?"
        " ORDER BY requested_at DESC, rowid DESC LIMIT 1",
        (watch_id,),
    ).fetchone()
    return Request.from_row(row) if row else None


def _event(core: Core, r: Request | str, kind: str, **data: Any) -> None:
    core._event("merge_request", r if isinstance(r, str) else r.id, kind, **data)


# --- the press ---------------------------------------------------------------


def refusal(core: Core, w: WatchRow) -> str | None:
    """Why `w`'s PR cannot be pressed now (None: it can). The one check of
    every surface: a live watch of a Switchboard task whose composed row
    finished `pr` (the review gate passed and Core published it), read OPEN
    with a head."""
    from switchboard.compose import records

    if w.state == "stopped":
        return actions.STOPPED
    if w.task_id is None:
        return NOT_REVIEWED
    try:
        c = records.get(core, w.task_id)
    except NotFound:
        return NOT_REVIEWED
    if c.finished_outcome != "pr":
        return NOT_REVIEWED
    if w.pr_state is not None and w.pr_state != "OPEN":
        return actions.REFUSALS["pr_not_open"]
    if not w.head_sha:
        return NOT_READ
    return None


def allowed(core: Core, settings: PrWatchSettings, w: WatchRow) -> bool:
    """The Merge button shows: the lane is on, the PR can be pressed, and no
    press of it is live."""
    return (
        settings.merge_lane
        and refusal(core, w) is None
        and live_for(core.conn, w.id) is None
    )


def press(
    core: Core,
    settings: PrWatchSettings,
    watch_id: str,
    head_sha: str,
    *,
    by: str = "operator",
    via: str = "dashboard",
) -> tuple[Request, bool]:
    """The operator's Merge of the PR at `head_sha` (the head they saw). The
    request and True when new; the live one and False for the same press
    again. ActionError for every refusal, with nothing written."""
    if not settings.merge_lane:
        raise actions.ActionError(OFF)
    now = core.clock()
    with core.tx():
        w = store.get_watch(core.conn, watch_id)
        if w is None:
            raise actions.ActionError(actions.GONE, status=404)
        if (why := refusal(core, w)) is not None:
            raise actions.ActionError(why)
        live = live_for(core.conn, watch_id)
        if live is not None:
            if head_sha in (live.decided_head, live.head):
                return live, False
            raise actions.ActionError(UNDER_WAY)
        if head_sha != w.head_sha:
            raise actions.ActionError(actions.REFUSALS["head_moved"])
        rid, stamp = new_id("mr"), iso(now)
        assert w.task_id is not None  # refusal() checked it
        core.conn.execute(
            "INSERT INTO merge_requests (id, watch_id, task_id, slug, number,"
            " decided_head, head, state, requested_at, requested_by, via,"
            " updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, 'waiting', ?, ?, ?, ?)",
            (rid, w.id, w.task_id, w.slug, w.number, head_sha, head_sha, stamp,
             by, via, stamp),
        )  # fmt: skip
        _event(core, rid, "merge_lane.pressed", watch_id=w.id, head=head_sha, by=by,
               via=via)  # fmt: skip
    r = get(core.conn, rid)
    assert r is not None
    return r, True


def cancel(core: Core, watch_id: str) -> Request:
    """Stop the live press (`cancelled`). Refused once the merge was sent
    (attempted or queued): GitHub may still land it."""
    now = core.clock()
    with core.tx():
        actions.watch_or_gone(core, watch_id)
        r = live_for(core.conn, watch_id)
        if r is None:
            raise actions.ActionError(NOTHING_TO_CANCEL)
        if r.state in ("attempted", "queued"):
            raise actions.ActionError(SENT)
        _end_tx(core, r, now, "stopped", reason="cancelled", detail=CANCELLED)
    got = get(core.conn, r.id)
    assert got is not None
    return got


# --- what every surface shows ------------------------------------------------


def blocked(r: Request, settings: PrWatchSettings, now: datetime) -> bool:
    if r.state not in LIVE:
        return False
    since = datetime.fromisoformat(r.requested_at)
    return now - since >= timedelta(minutes=settings.merge_blocked_minutes)


def view(core: Core, settings: PrWatchSettings, w: WatchRow) -> dict[str, Any]:
    """The watch's merge fields for the API: `head_sha`, `merge_allowed`, and
    `merge` (the latest press, or None)."""
    r = latest_for(core.conn, w.id)
    merge = None
    if r is not None:
        merge = {
            "id": r.id,
            "state": r.state,
            "blocked": blocked(r, settings, core.clock()),
            "reason": r.reason,
            "detail": r.detail,
            "cancellable": r.state in ("waiting", "updating"),
        }
    return {
        "head_sha": w.head_sha,
        "merge_allowed": allowed(core, settings, w),
        "merge": merge,
    }


# --- Core's three GitHub writes ----------------------------------------------

_S = r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+"
_SHA = r"[0-9a-f]{40}"
_WRITES = (
    re.compile(
        rf"^api -X PUT repos/{_S}/pulls/[0-9]+/merge -f sha={_SHA}"
        r" -f merge_method=(squash|merge|rebase)$"
    ),
    re.compile(
        rf"^api -X PUT repos/{_S}/pulls/[0-9]+/update-branch"
        rf" -f expected_head_sha={_SHA}$"
    ),
    re.compile(rf"^pr merge [0-9]+ --repo {_S} --match-head-commit {_SHA}$"),
)


async def _write(auth: GitHubAuth, args: list[str], runner: Runner) -> CmdResult:
    """One allowlisted write (ValueError before anything runs otherwise)."""
    if not any(p.match(" ".join(args)) for p in _WRITES):
        raise ValueError("merge lane: write not allowlisted")
    base = {k: os.environ[k] for k in GH_BASE_ENVS if k in os.environ}
    return await runner([auth.gh, *args], auth.env(base), MERGE_TIMEOUT_SECONDS)


Kind = Literal["sent", "wait", "refused", "bounded"]
_STATUS_RE = re.compile(r"\bhttp (\d{3})\b")
_RATE = ("rate limit", "abuse detection")
_SELF_CLEARING = ("already in progress", "base branch was modified")


@dataclass(frozen=True)
class Outcome:
    kind: Kind
    status: int | None = None


def classify_merge(res: CmdResult) -> Outcome:
    """A merge (or update-branch, or enqueue) call's answer (spec D5):
    `sent` (exit 0); `refused` (a 405 that is not "in progress": GitHub
    acted on nothing and will not); `bounded` (a 403 that is not a rate
    limit, a 422: once more after a lease, then stop); every other answer is
    a `wait` (a timeout, a 5xx, a 429, a rate limit, a 409, no status)."""
    if res.timed_out:
        return Outcome("wait")
    if res.code == 0:
        return Outcome("sent")
    low = res.err.lower()
    m = _STATUS_RE.search(low)
    status = int(m.group(1)) if m else None
    if any(t in low for t in _RATE) or any(t in low for t in _SELF_CLEARING):
        return Outcome("wait", status)
    if status == 405:
        return Outcome("refused", status)
    if status in (403, 422):
        return Outcome("bounded", status)
    return Outcome("wait", status)


# --- the drive ---------------------------------------------------------------

_LOCKS: "weakref.WeakKeyDictionary[Core, asyncio.Lock]" = weakref.WeakKeyDictionary()


def _cas_tx(core: Core, r: Request, now: datetime, **cols: Any) -> bool:
    """Inside `core.tx()`: update `r` only while it is still the row this
    pass read (a cancel or a concurrent pass wins). State and head alone
    repeat (attempted, waiting, attempted again at one head), so the lease,
    the counts and `updated_at` are compared too: `attempts` grows with
    every merge call, so a stale pass can neither clear a fresh lease nor
    send a second call for one attempt."""
    cols["updated_at"] = iso(now)
    sets = ", ".join(f"{k} = ?" for k in cols)
    cur = core.conn.execute(
        f"UPDATE merge_requests SET {sets} WHERE id = ? AND state = ? AND head = ?"
        " AND attempts = ? AND refusals = ? AND lease_until IS ? AND updated_at = ?",
        (*cols.values(), r.id, r.state, r.head, r.attempts, r.refusals,
         r.lease_until, r.updated_at),
    )  # fmt: skip
    return cur.rowcount == 1


def _cas(
    core: Core,
    r: Request,
    now: datetime,
    *,
    event: tuple[str, dict[str, Any]] | None = None,
    **cols: Any,
) -> Request | None:
    """`_cas_tx` and, when it wrote, `event` in the same transaction."""
    with core.tx():
        if not _cas_tx(core, r, now, **cols):
            return None
        if event is not None:
            _event(core, r, event[0], **event[1])
    return get(core.conn, r.id)


def _wait(
    core: Core, r: Request, now: datetime, reason: Reason, detail: str, **cols: Any
) -> None:
    if r.reason == reason and r.detail == detail and not cols:
        return
    _cas(core, r, now, reason=reason, detail=detail, **cols)


def _end_tx(
    core: Core,
    r: Request,
    now: datetime,
    state: Literal["merged", "stopped"],
    *,
    reason: str | None,
    detail: str | None,
    merge_sha: str | None = None,
) -> str | None:
    """Inside `core.tx()`: end `r`; a stop's notice id (posted after the
    commit), or None."""
    ended = dict(merge_sha=merge_sha, lease_until=None, ended_at=iso(now))
    if not _cas_tx(core, r, now, state=state, reason=reason, detail=detail, **ended):
        return None
    _event(core, r, f"merge_lane.{state}", reason=reason, head=r.head,
           merge_sha=merge_sha)  # fmt: skip
    if state != "stopped" or reason == "cancelled":
        return None
    text = f"Merge stopped: PR #{r.number} ({_title(core, r)}). {detail}"
    return notices.notify_once_tx(
        core, r.watch_id, f"merge_stopped:{r.id}", _with_url(core, r, text), now=now
    )


def _end(core: Core, r: Request, now: datetime, state: Literal["merged", "stopped"],
         **kw: Any) -> None:  # fmt: skip
    with core.tx():
        message_id = _end_tx(core, r, now, state, **kw)
    notices.post(core, message_id)


def _title(core: Core, r: Request) -> str:
    from switchboard.prwatch import poller

    w = store.get_watch(core.conn, r.watch_id)
    return poller._title(core, w) if w is not None else r.slug


def _with_url(core: Core, r: Request, text: str) -> str:
    w = store.get_watch(core.conn, r.watch_id)
    return f"{text}\n{w.url}" if w is not None else text


def _lease_live(r: Request, now: datetime) -> bool:
    return r.lease_until is not None and iso(now) < r.lease_until


async def drive_due(
    core: Core,
    settings: PrWatchSettings,
    auth: GitHubAuth | None,
    *,
    now: datetime,
    runner: Runner = run_cmd,
) -> list[str]:
    """One pass over every live press, oldest first; their ids. Then the
    first "Merge blocked" sighting of each is notified once."""
    if not settings.merge_lane or auth is None:
        return []
    lock = _LOCKS.setdefault(core, asyncio.Lock())
    driven: list[str] = []
    async with lock:
        rows = core.conn.execute(
            "SELECT id FROM merge_requests WHERE state IN"
            " ('waiting', 'updating', 'attempted', 'queued')"
            " ORDER BY requested_at, rowid"
        ).fetchall()
        for row in rows:
            try:
                await drive_one(core, row["id"], settings, auth, now=now, runner=runner)
            except Exception:
                log.exception("driving merge request %s failed", row["id"])
            driven.append(row["id"])
            r = get(core.conn, row["id"])
            if r is not None and blocked(r, settings, now):
                _notify_blocked(core, r, now)
    return driven


def _notify_blocked(core: Core, r: Request, now: datetime) -> None:
    label = LABELS.get(r.reason or "github", "GitHub")
    text = f"⚠ Merge blocked · {label}: PR #{r.number} ({_title(core, r)})."
    if r.detail:
        text += f" {r.detail}"
    with core.tx():
        message_id = notices.notify_once_tx(
            core, r.watch_id, f"merge_blocked:{r.id}", _with_url(core, r, text),
            now=now,
        )  # fmt: skip
    notices.post(core, message_id)


async def drive_one(
    core: Core,
    request_id: str,
    s: PrWatchSettings,
    auth: GitHubAuth,
    *,
    now: datetime,
    runner: Runner = run_cmd,
) -> None:
    """One pass over one live press (spec D4)."""
    r = get(core.conn, request_id)
    if r is None or r.state not in LIVE:
        return
    try:
        v = await gh_reads.merge_view(auth, r.slug, r.number, runner=runner)
    except (ReadError, RateLimited):
        return _wait(core, r, now, "github", UNREAD)
    if v.state == "MERGED":
        return await _merged(core, r, now, auth, runner)
    if v.state == "CLOSED":
        return _end(core, r, now, "stopped", reason="closed", detail=CLOSED)
    if v.head_sha != r.head:
        carried = await _carry(core, r, v, now, auth, runner)
        if carried is None:
            return
        r = carried
    if r.state in ("attempted", "updating", "queued"):
        if r.state == "attempted" and (detail := _refused(core, r)) is not None:
            # GitHub's committed answer to this attempt was a final refusal
            # (the pass that got it never read the PR again): stop, no call.
            return _end(core, r, now, "stopped", reason="refused", detail=detail)
        if r.state == "queued" or _lease_live(r, now):
            reason: Reason = "behind" if r.state == "updating" else "github"
            text = {"queued": QUEUED, "updating": UPDATING}.get(r.state, FINISHING)
            return _wait(core, r, now, reason, text)
        # The lease ended with the PR still open at this head: nothing landed.
        nxt = _cas(core, r, now, state="waiting", lease_until=None)
        if nxt is None:
            return
        r = nxt
    if v.is_draft:
        return _wait(core, r, now, "review", DRAFT)
    if v.merge_state == "BEHIND":
        return await _update(core, r, now, s, auth, runner)
    if v.merge_state == "DIRTY":
        return _wait(core, r, now, "behind", CONFLICT)
    if v.merge_state == "BLOCKED":
        if v.review_decision in REVIEW_NEEDED:
            return _wait(core, r, now, "review", REVIEW)
        return _wait(core, r, now, "checks", CHECKS)
    if v.merge_state not in ("CLEAN", "HAS_HOOKS", "UNSTABLE"):
        return _wait(core, r, now, "github", UNSETTLED)
    try:
        checks = await gh_reads.pr_checks(auth, r.slug, r.number, runner=runner)
    except (ReadError, RateLimited):
        return _wait(core, r, now, "github", UNREAD)
    # Only the required checks gate (GitHub merges an UNSTABLE PR); a
    # cancelled run is waited on like a pending one (Harness 249).
    if {c.bucket for c in checks.required} & {"pending", "fail", "cancel"}:
        return _wait(core, r, now, "checks", CHECKS)
    await _merge(core, r, v, now, s, auth, runner)


async def _merged(
    core: Core, r: Request, now: datetime, auth: GitHubAuth, runner: Runner
) -> None:
    try:
        sha = await gh_reads.pr_merge_sha(auth, r.slug, r.number, runner=runner)
    except (ReadError, RateLimited):
        sha = None  # the merge is the fact; its commit is a detail
    _end(core, r, now, "merged", reason=None, detail=None, merge_sha=sha)


async def _carry(
    core: Core,
    r: Request,
    v: MergeView,
    now: datetime,
    auth: GitHubAuth,
    runner: Runner,
) -> Request | None:
    """The head moved. Core's own merge of main (requested from `r.head`, the
    new head a two-parent commit whose first parent is `r.head`) carries the
    press over; any other move stops it. The carried request, or None."""
    if r.state == "updating" and r.updated_from == r.head:
        try:
            parents = await gh_reads.commit_parents(
                auth, r.slug, v.head_sha, runner=runner
            )
        except (ReadError, RateLimited):
            _wait(core, r, now, "github", UNREAD)
            return None
        if len(parents) == 2 and parents[0] == r.head:
            with core.tx():
                if not _cas_tx(core, r, now, head=v.head_sha, state="waiting",
                               lease_until=None, refusals=0):  # fmt: skip
                    return None
                _event(core, r, "merge_lane.carried", from_head=r.head,
                       head=v.head_sha)  # fmt: skip
            return get(core.conn, r.id)
    _end(core, r, now, "stopped", reason="head_moved", detail=HEAD_MOVED)
    return None


def _lease(s: PrWatchSettings, now: datetime) -> str:
    return iso(now + timedelta(minutes=s.merge_lease_minutes))


async def _update(
    core: Core,
    r: Request,
    now: datetime,
    s: PrWatchSettings,
    auth: GitHubAuth,
    runner: Runner,
) -> None:
    """BEHIND: ask GitHub to merge main into the PR, head-guarded. The
    request is `updating` from `r.head` before the call; whatever the answer,
    the next read tells (a new head carries the press, see `_carry`)."""
    lease = _lease(s, now)
    nxt = _cas(core, r, now, state="updating", updated_from=r.head,
               lease_until=lease, reason="behind", detail=UPDATING,
               event=("merge_lane.update_sent", {"head": r.head}))  # fmt: skip
    if nxt is None:
        return
    args = ["api", "-X", "PUT", f"repos/{r.slug}/pulls/{r.number}/update-branch",
            "-f", f"expected_head_sha={r.head}"]  # fmt: skip
    out = classify_merge(await _write(auth, args, runner))
    if out.kind in ("refused", "bounded"):  # a conflict, or not behind any more
        _cas(core, nxt, now, state="waiting", lease_until=None, reason="behind",
             detail=CONFLICT)  # fmt: skip


async def _merge(
    core: Core,
    r: Request,
    v: MergeView,
    now: datetime,
    s: PrWatchSettings,
    auth: GitHubAuth,
    runner: Runner,
) -> None:
    """Spec D4.7 and D5: enqueue when the base has a merge queue, else merge
    with the first allowed method; `attempted` is committed first."""
    from switchboard.workflow import github_pr

    try:
        rules = (
            await github_pr.branch_rules(auth, r.slug, v.base_ref, runner=runner)
        ).rules
    except GitHubError:
        return _wait(core, r, now, "github", UNREAD)
    kinds = [x for x in rules if isinstance(x, dict)]
    queue = any(x.get("type") == "merge_queue" for x in kinds)
    method: str | None = None
    if not queue:
        try:
            repo = await gh_reads.merge_methods(auth, r.slug, runner=runner)
        except (ReadError, RateLimited):
            return _wait(core, r, now, "github", UNREAD)
        ruled: set[str] | None = None
        for x in kinds:
            if x.get("type") != "pull_request":
                continue
            got = (x.get("parameters") or {}).get("allowed_merge_methods")
            if isinstance(got, list):
                names = {str(m) for m in got}
                ruled = names if ruled is None else ruled & names
        method = next(
            (m for m in ORDER if repo.get(m) and (ruled is None or m in ruled)), None
        )
        if method is None:
            return _end(core, r, now, "stopped", reason="refused", detail=NO_METHOD)
    with core.tx():
        if not _cas_tx(core, r, now, state="attempted", attempts=r.attempts + 1,
                       lease_until=_lease(s, now), method=method or "queue",
                       reason="github", detail=FINISHING):  # fmt: skip
            return
        _event(core, r, "merge_lane.attempted", head=r.head, method=method or "queue",
               attempt=r.attempts + 1)  # fmt: skip
    nxt = get(core.conn, r.id)
    assert nxt is not None
    if queue:
        args = ["pr", "merge", str(r.number), "--repo", r.slug,
                "--match-head-commit", r.head]  # fmt: skip
    else:
        args = ["api", "-X", "PUT", f"repos/{r.slug}/pulls/{r.number}/merge",
                "-f", f"sha={r.head}", "-f", f"merge_method={method}"]  # fmt: skip
    out = classify_merge(await _write(auth, args, runner))
    data = {"answer": out.kind, "status": out.status, "attempt": nxt.attempts}
    answer = ("merge_lane.answer", data)
    if out.kind == "sent" and queue:
        _cas(core, nxt, now, state="queued", lease_until=None, detail=QUEUED,
             event=answer)  # fmt: skip
        return
    # The answer and its refusal count, before anything reads GitHub again:
    # a pass that loses the reread below (or a restart) finds them, and
    # `_refused` stops the press within its bound.
    with core.tx():
        _event(core, nxt, answer[0], **answer[1])
        if out.kind in ("refused", "bounded"):
            _cas_tx(core, nxt, now, refusals=nxt.refusals + 1)
    if out.kind == "wait":
        return  # stays attempted for the lease; the next pass reconciles
    nxt = get(core.conn, r.id)
    assert nxt is not None
    # sent, refused or bounded: read the PR once (a merge may have landed)
    try:
        after = await gh_reads.merge_view(auth, r.slug, r.number, runner=runner)
    except (ReadError, RateLimited):
        return
    if after.state == "MERGED":
        return await _merged(core, nxt, now, auth, runner)
    if after.state != "OPEN" or after.head_sha != r.head or nxt.state != "attempted":
        return  # the next pass reads it again
    if (detail := _refused(core, nxt)) is not None:
        _end(core, nxt, now, "stopped", reason="refused", detail=detail)


def _refused(core: Core, r: Request) -> str | None:
    """The stop's detail when GitHub's committed answer to `r`'s current
    attempt is final: a 405 at once, a 403 or 422 the second time at this
    head (`refusals`, committed with the answer). None otherwise."""
    for e in reversed(core.events_for("merge_request", r.id)):
        if e["kind"] != "merge_lane.answer":
            continue
        if e.get("attempt") != r.attempts:
            return None  # this attempt has no answer yet
        if e["answer"] == "refused" or (e["answer"] == "bounded" and r.refusals >= 2):
            return refused_text(e.get("status"))
        return None
    return None
