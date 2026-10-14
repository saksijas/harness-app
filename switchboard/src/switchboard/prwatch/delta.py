"""Delta re-review: a draft stack review after other people's commits (P2
Task 8; CC9). Off by default (`pr_watch.delta_enabled`).

When commits that are not fixes land on a watched PR, Core creates one
*draft* stack review for it and tells the operator, with a "Start review"
button. It never starts one itself ("deliveries start only from the
operator"). `maybe_delta` runs after every successful poll pass and decides
by gates, all of which must pass:

1. `delta_enabled`.
2. The PR's repo is registered (the stack review needs it).
3. The head moved since the newer of: the head Switchboard's own publication
   pushed for this PR (a delivery or fix push is never a delta), and the head
   last delta-reviewed (kv `pr_watch.delta.head.<watch_id>`). A watch with
   neither has no baseline: the head seen now becomes it, nothing is queued.
4. The head has been still for `delta_quiet_minutes`.
5. Fewer than `delta_max_per_day` drafts were queued today (UTC; kv
   `pr_watch.delta.count.<date>`).
6. No live stack review for this PR (an unstarted draft, or a running one).
7. The commits since the baseline that are `new` (not a merge, not a fix)
   add at least `delta_min_new_lines` lines. This is the only gate that
   reads GitHub, so it runs last.

A comment-fix commit is recognised by `classify_commit`: its message names a
review comment (`C<gh_id>`), or every hunk of it lies within
`delta_fix_margin_lines` of a line a review comment is anchored on.

A failed read or an over-long range (the compare cap) queues nothing: the
next pass tries again.
"""

import asyncio
import json
import logging
import re
import weakref
from datetime import datetime
from typing import Literal

from switchboard.config import Config, PrWatchSettings
from switchboard.core.github import GitHubAuth, Runner, run_cmd
from switchboard.core.service import Core
from switchboard.core.store import iso
from switchboard.prwatch import gh_reads, notices, store
from switchboard.prwatch.gh_reads import COMPARE_CAP, CommitInfo, ReadError
from switchboard.prwatch.store import WatchRow
from switchboard.workflow.stack import intake as stack_intake
from switchboard.workflow.stack import records as stack_records
from switchboard.workflow.stack import urls as stack_urls
from switchboard.workflow.stack.types import PrRef, StackRefused

log = logging.getLogger(__name__)

Kind = Literal["merge", "fix", "new"]
Outcome = Literal["off", "skip", "queued"]

START_LABEL = "Start review"
HUNK = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@", re.MULTILINE)

_CONFIGS: "weakref.WeakKeyDictionary[Core, Config]" = weakref.WeakKeyDictionary()


def bind(core: Core, config: Config) -> None:
    """The daemon's config (the registered repos) for `maybe_delta`."""
    _CONFIGS[core] = config


def start_data(watch_id: str) -> str:
    """The Start review button's callback data (Task 4 answers it)."""
    return f"pw:delta:{watch_id}"


def head_key(watch_id: str) -> str:
    return f"pr_watch.delta.head.{watch_id}"


def draft_key(watch_id: str) -> str:
    """kv: the draft stack review's task id the Start review button starts."""
    return f"pr_watch.delta.draft.{watch_id}"


def compared_key(watch_id: str) -> str:
    """kv: the last head whose new lines were counted (below the minimum)."""
    return f"pr_watch.delta.compared.{watch_id}"


def count_key(day: str) -> str:
    return f"pr_watch.delta.count.{day}"


# --- classification (pure) -----------------------------------------------------


def _hunks(patch: str) -> list[tuple[int, int]]:
    """The (first, last) new-file line of each hunk of a unified diff."""
    out = []
    for m in HUNK.finditer(patch):
        start = int(m.group(1))
        length = 1 if m.group(2) is None else int(m.group(2))
        out.append((start, start + max(length, 1) - 1))
    return out


def _within(hunk: tuple[int, int], line: int, margin: int) -> bool:
    return hunk[0] - margin <= line <= hunk[1] + margin


def classify_commit(
    c: CommitInfo, anchors: list[tuple[str, int]], keys: set[str], margin: int
) -> Kind:
    """`merge` for a merge commit; `fix` when the message names a review
    comment key or every hunk of every file lies near an anchor of that file;
    else `new`. A file without a patch (binary, too large) or without hunks
    is never a fix by overlap."""
    if c.parents > 1:
        return "merge"
    if any(re.search(rf"(?<!\w){re.escape(k)}(?!\w)", c.message) for k in keys):
        return "fix"
    if not c.files:
        return "new"
    for path, patch in c.files:
        hunks = _hunks(patch) if patch else []
        if not hunks:
            return "new"
        lines = [line for p, line in anchors if p == path]
        if not all(any(_within(h, line, margin) for line in lines) for h in hunks):
            return "new"
    return "fix"


def added_lines(c: CommitInfo) -> int:
    return sum(
        1
        for _, patch in c.files
        for ln in (patch or "").splitlines()
        if ln.startswith("+") and not ln.startswith("+++")
    )


# --- the decision --------------------------------------------------------------


def _pushed_head(core: Core, url: str) -> tuple[str, str] | None:
    """(head sha, time) of the newest head a Switchboard publication pushed
    for this PR: the PR receipts naming its URL, and the pushes of the same
    workflows."""
    rows = core.conn.execute(
        "SELECT workflow_id, kind, receipt_json FROM publication_ops"
        " WHERE state = 'succeeded' AND receipt_json IS NOT NULL"
        " AND kind IN ('pr', 'push')"
    ).fetchall()
    receipts = [
        (r["workflow_id"], r["kind"], json.loads(r["receipt_json"])) for r in rows
    ]
    ours = {wf for wf, kind, rc in receipts if kind == "pr" and rc.get("url") == url}
    found = []
    for wf, kind, rc in receipts:
        if wf not in ours:
            continue
        sha = rc.get("head_sha") if kind == "pr" else rc.get("sha")
        if isinstance(sha, str) and sha:
            found.append((str(rc.get("at") or ""), sha))
    if not found:
        return None
    at, sha = max(found)
    return sha, at


def _delta_head(core: Core, watch_id: str) -> tuple[str, str] | None:
    raw = core.get_kv(head_key(watch_id))
    if not raw:
        return None
    sha, _, at = raw.partition(" ")
    return sha, at


def _baseline(core: Core, w: WatchRow) -> str | None:
    """The head already accounted for, or None when there is none."""
    known = [h for h in (_pushed_head(core, w.url), _delta_head(core, w.id)) if h]
    return max(known, key=lambda h: h[1])[0] if known else None


def _live_review(core: Core, w: WatchRow) -> bool:
    from switchboard.workflow import records as wf_records

    for review in stack_records.reviews_page(core, limit=200):
        if review.repo_slug.casefold() != w.slug.casefold():
            continue
        if w.number not in {int(p["number"]) for p in review.prs}:
            continue
        if review.draft_task_id is not None:
            return True
        snap = stack_records.latest_snapshot(core, review.id)
        if snap is None:
            continue
        wf = wf_records.get_workflow(core, snap.workflow_id)
        if wf.status not in wf_records.TERMINAL:
            return True
    return False


def _anchors(core: Core, watch_id: str) -> tuple[list[tuple[str, int]], set[str]]:
    rows = core.conn.execute(
        "SELECT path, line, gh_id FROM pr_watch_items WHERE watch_id = ?",
        (watch_id,),
    ).fetchall()
    anchors = [(r["path"], int(r["line"])) for r in rows if r["path"] and r["line"]]
    return anchors, {f"C{r['gh_id']}" for r in rows}


async def maybe_delta(
    core: Core,
    watch: WatchRow,
    *,
    now: datetime,
    settings: PrWatchSettings,
    auth: GitHubAuth,
    runner: Runner = run_cmd,
) -> Outcome:
    """The gates above, in an order that reads GitHub last. `off` only when
    the feature is off; every other refusal is `skip`. Never raises."""
    if not settings.delta_enabled:
        return "off"
    try:
        return await _decide(core, watch, now, settings, auth, runner)
    except Exception:
        log.exception("the delta re-review failed for watch %s", watch.id)
        return "skip"


async def _decide(
    core: Core,
    watch: WatchRow,
    now: datetime,
    s: PrWatchSettings,
    auth: GitHubAuth,
    runner: Runner,
) -> Outcome:
    w = store.get_watch(core.conn, watch.id)
    config = _CONFIGS.get(core)
    if w is None or w.state != "watching" or w.head_sha is None or config is None:
        return "skip"
    owner, name = w.slug.split("/", 1)
    ref = PrRef(owner, name, w.number, w.url)
    try:
        # gate 2 (runs git, so off the event loop)
        repo, slug = await asyncio.to_thread(stack_urls.repo_for, config, [ref])
    except StackRefused:
        return "skip"
    base = _baseline(core, w)
    if base is None:  # no baseline: this head is where we start
        _remember(core, w.id, w.head_sha, now)
        return "skip"
    if base == w.head_sha:
        return "skip"
    seen = datetime.fromisoformat(w.head_seen_at) if w.head_seen_at else now
    if (now - seen).total_seconds() < s.delta_quiet_minutes * 60:
        return "skip"
    day = now.strftime("%Y-%m-%d")
    if int(core.get_kv(count_key(day)) or 0) >= s.delta_max_per_day:
        return "skip"
    if _live_review(core, w):
        return "skip"
    if core.get_kv(compared_key(w.id)) == w.head_sha:
        return "skip"  # already read, and below the minimum
    try:
        commits = await gh_reads.compare(auth, w.slug, base, w.head_sha, runner=runner)
    except ReadError:
        return "skip"
    anchors, keys = _anchors(core, w.id)
    lines = sum(
        added_lines(c)
        for c in commits
        if classify_commit(c, anchors, keys, s.delta_fix_margin_lines) == "new"
    )
    if len(commits) >= COMPARE_CAP:  # the rest was not read: it counts as new code
        lines = max(lines, s.delta_min_new_lines)
    if lines < s.delta_min_new_lines:
        core.set_kv(compared_key(w.id), w.head_sha)
        return "skip"
    ids, runtimes = stack_intake.resolve_personas_static(
        core, stack_intake.DEFAULT_PERSONAS
    )
    adm = stack_intake.StackAdmission(repo, slug, (ref,), ids, runtimes)
    return _queue(core, adm, w, lines, day, now)


def _remember(core: Core, watch_id: str, sha: str, now: datetime) -> None:
    core.set_kv(head_key(watch_id), f"{sha} {iso(now)}")


def _queue(
    core: Core,
    adm: stack_intake.StackAdmission,
    w: WatchRow,
    lines: int,
    day: str,
    now: datetime,
) -> Outcome:
    """The draft, the baseline, the cap charge, the event and the notice in
    ONE transaction: a failure anywhere leaves none of them."""
    assert w.head_sha is not None
    text = (
        f"{lines} new line(s) landed on PR #{w.number} ({_name(core, w)}) after the"
        f" last review. A draft stack review is waiting.\n{w.url}"
    )
    with core.tx():
        created = stack_intake.draft_in_tx(core, adm, by="pr_watch", via="delta")
        core.conn.execute(
            "INSERT INTO kv (key, value, updated_at) VALUES (?, ?, ?)"
            " ON CONFLICT(key) DO UPDATE SET value = excluded.value,"
            " updated_at = excluded.updated_at",
            (head_key(w.id), f"{w.head_sha} {iso(now)}", iso(now)),
        )
        core.conn.execute(
            "INSERT INTO kv (key, value, updated_at) VALUES (?, ?, ?)"
            " ON CONFLICT(key) DO UPDATE SET value = excluded.value,"
            " updated_at = excluded.updated_at",
            (draft_key(w.id), created.task_id, iso(now)),
        )  # Task 4's button handler starts this draft
        total = int(core.get_kv(count_key(day)) or 0) + 1
        core.conn.execute(
            "INSERT INTO kv (key, value, updated_at) VALUES (?, ?, ?)"
            " ON CONFLICT(key) DO UPDATE SET value = excluded.value,"
            " updated_at = excluded.updated_at",
            (count_key(day), str(total), iso(now)),
        )
        store._event(
            core.conn, now, w.id, "pr_watch.delta",
            review=created.review_id, head_sha=w.head_sha, lines=lines,
        )  # fmt: skip
        message_id = notices.notify_once_tx(
            core, w.id, f"delta:{w.head_sha[:7]}", text, now=now
        )
    notices.post(core, message_id, [(START_LABEL, start_data(w.id))])
    return "queued"


def _name(core: Core, w: WatchRow) -> str:
    from switchboard.prwatch.poller import _title

    return _title(core, w)
