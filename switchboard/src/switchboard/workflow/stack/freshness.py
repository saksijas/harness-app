"""Is a snapshot still what GitHub has? (M4b spec §8.1)

`check` asks GitHub (`gh pr view` only, through `github_read`) for every PR
of the snapshot and compares heads and bases: a moved head or a retargeted
base is `stale`; any GitHub or parse failure is `unknown`, never `current`.
`merge` keeps stale sticky. `refresh` is the read path (cached
`freshness_cache_seconds`, a forced "Check now" spaced `check_min_seconds`,
never while the review runs).

What is recorded is Switchboard-made: PR numbers, field names, SHAs and
branch names GitHub reported (validated by `github_read.branch_ok`), never
gh's stderr (it can hold token-looking text) or PR titles.
"""

import math
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from switchboard.core.github import GitHubError
from switchboard.workflow import records
from switchboard.workflow.stack import github_read
from switchboard.workflow.stack import records as srec
from switchboard.workflow.stack import transitions as stx
from switchboard.workflow.stack.types import PrMeta, SnapshotPrRow, SnapshotRow

STALE_FIELDS = ("head", "base")


@dataclass(frozen=True)
class Freshness:
    status: str  # current | stale | unknown
    changes: tuple[dict[str, Any], ...]
    checked_at: str


def compare(prs: Sequence[SnapshotPrRow], metas: Sequence[PrMeta]) -> list[dict]:
    """What changed per PR (bottom first): head, base, state."""
    out: list[dict[str, Any]] = []
    for p, m in zip(prs, metas, strict=True):
        if m.head_sha != p.head_sha:
            out.append({"pr": p.number, "field": "head", "was": p.head_sha,
                        "now": m.head_sha})  # fmt: skip
        if m.base_ref != p.base_ref:
            out.append({"pr": p.number, "field": "base", "was": p.base_ref,
                        "now": m.base_ref})  # fmt: skip
        if m.state != p.state:
            out.append({"pr": p.number, "field": "state", "was": p.state,
                        "now": m.state})  # fmt: skip
    return out


def merge(old: SnapshotRow, new: Freshness) -> Freshness:
    """Stale is sticky (U13): a later current or unknown never hides it."""
    if old.freshness == "stale" and new.status != "stale":
        return Freshness("stale", old.changes, new.checked_at)
    return new


async def check(engine: Any, snap: SnapshotRow) -> Freshness:
    """Ask GitHub now (no cache, no write)."""
    now = engine.core.now()
    if engine.github is None:
        return Freshness(
            "unknown", ({"field": "github", "now": "not configured"},), now
        )
    prs = srec.snapshot_prs(engine.core, snap.id)
    slug = srec.get_review(engine.core, snap.review_id).repo_slug
    try:
        metas = await github_read.pr_views(
            engine.github, slug, [p.number for p in prs], runner=engine.gh_runner
        )
    except (GitHubError, OSError, ValueError) as exc:
        # GhUncertain / GhFailed are GitHubErrors; the message may carry
        # gh's stderr, so only the kind of failure is kept.
        what = type(exc).__name__
        return Freshness("unknown", ({"field": "error", "now": what},), now)
    changes = compare(prs, metas)
    stale = any(c["field"] in STALE_FIELDS for c in changes)
    return Freshness("stale" if stale else "current", tuple(changes), now)


async def refresh(engine: Any, ss_id: str, *, force: bool = False) -> SnapshotRow:
    """On read (cached) and on "Check now" (`force`, still spaced). A
    running review is not checked: its finish checks it."""
    core, cfg = engine.core, engine.config.settings.stack_review
    snap = srec.get_snapshot(core, ss_id)
    wf = records.get_workflow(core, snap.workflow_id)
    if wf.status not in records.TERMINAL:
        return snap
    age = _age(core.now(), snap.checked_at)
    limit = cfg.check_min_seconds if force else cfg.freshness_cache_seconds
    if age is not None and age < limit:
        return snap
    fresh = await check(engine, snap)
    snap = srec.get_snapshot(core, ss_id)  # a check may have landed meanwhile
    fresh = merge(snap, fresh)
    stx.set_freshness(
        core, ss_id, status=fresh.status, changes=fresh.changes,
        checked_at=fresh.checked_at,
    )  # fmt: skip
    return srec.get_snapshot(core, ss_id)


def check_wait(engine: Any, snap: SnapshotRow) -> int:
    """M4b final fix 10: whole seconds until a forced check of `snap` would
    ask GitHub (0: now)."""
    cfg = engine.config.settings.stack_review
    age = _age(engine.core.now(), snap.checked_at)
    if age is None or age >= cfg.check_min_seconds:
        return 0
    return max(1, math.ceil(cfg.check_min_seconds - age))


def _age(now: str, then: str | None) -> float | None:
    if then is None:
        return None
    try:
        return (
            datetime.fromisoformat(now) - datetime.fromisoformat(then)
        ).total_seconds()
    except ValueError:
        return None
