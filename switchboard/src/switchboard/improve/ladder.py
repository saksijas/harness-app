"""The ladder of trust, per category (033, spec §6). Derived from the
signals, never stored: a dismissal steps a category down by itself.

A category is a proposal kind. Each proposal is one decision once it is
decided: `clean` (started, its PR merged as-is), `unclean` (merged after
changes, or closed), `dismissed` (dismissed, skipped in the digest, or an
auto-started one whose task was cancelled or whose PR was closed). Started
and still open: not a decision yet.

Earned: among the decisions after the latest dismissal, the last `window`
are all there and at least `needed` of them are clean.

Ways it could fail, written down before the code:
1. earned with fewer than `window` decisions, or with an open PR counted;
2. a dismissal does not step it down (the window still holds 9 clean);
3. an auto-started proposal the operator stopped counts as unclean, not as
   a dismissal;
4. `may_auto_start` lets through a kind the operator must confirm, a grant
   idea, a `prefs` proposal, a repo with `auto_approve_plan`, one over the
   weekly cap, or anything with `auto_start` off.
"""

from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

from switchboard.improve.signals import PR_OUTCOMES, Signal

NEVER_AUTO_KINDS = ("prompt", "instructions")  # proposals.UNMEASURED
RUNGS = {1: "remember", 2: "re-rank", 3: "propose", 4: "earned"}


@dataclass(frozen=True)
class Decision:
    finding_id: str
    at: str
    outcome: str  # clean | unclean | dismissed


def decisions(signals: Iterable[Signal]) -> dict[str, list[Decision]]:
    """Each category's decisions, oldest first (one per proposal)."""
    signals = list(signals)
    pr = {s.finding_id: s for s in signals if s.kind in PR_OUTCOMES and s.finding_id}
    per: dict[str, Decision] = {}
    category: dict[str, str] = {}
    for s in signals:
        if s.finding_id is None or s.kind not in ("started", "dismissed", "skipped"):
            continue
        category[s.finding_id] = s.category
        if s.kind in ("dismissed", "skipped"):
            per[s.finding_id] = Decision(s.finding_id, s.at, "dismissed")
            continue
        got = pr.get(s.finding_id)
        if got is None:
            per.pop(s.finding_id, None)  # started, still open
            continue
        if got.kind == "merged_clean":
            outcome = "clean"
        elif got.kind == "closed" and s.auto:
            outcome = "dismissed"  # the operator stopped what Core started
        else:
            outcome = "unclean"
        per[s.finding_id] = Decision(s.finding_id, got.at, outcome)
    out: dict[str, list[Decision]] = {}
    for fid, d in per.items():
        out.setdefault(category[fid], []).append(d)
    for ds in out.values():
        ds.sort(key=lambda d: d.at)
    return out


def window_of(ds: list[Decision], window: int) -> list[Decision]:
    """The last `window` decisions after the latest dismissal."""
    last = max((i for i, d in enumerate(ds) if d.outcome == "dismissed"), default=-1)
    return ds[last + 1 :][-window:]


def earned(ds: list[Decision], *, window: int, needed: int) -> bool:
    tail = window_of(ds, window)
    return len(tail) == window and sum(d.outcome == "clean" for d in tail) >= needed


def rung(ds: list[Decision], *, window: int, needed: int) -> int:
    """1 remember (no decision yet), 2 re-rank (decisions adjust the score),
    3 propose (a full window of history, not earned), 4 earned."""
    if earned(ds, window=window, needed=needed):
        return 4
    if len(ds) >= window:
        return 3
    return 2 if ds else 1


def may_auto_start(
    settings: Any,
    *,
    finding: Any,
    category_earned: bool,
    repo_auto_approves: bool,
    started_this_week: int,
    grant_offer: bool,
) -> str | None:
    """Why Core may not start `finding` by itself, or None. A refusal writes
    nothing; the operator can always Start it."""
    if not settings.auto_start:
        return "improve.auto_start is off"
    if finding["state"] != "new":
        return f"the proposal is {finding['state']}"
    if finding["source"] == "prefs":
        return "a proposed prompt or checklist change is the operator's to start"
    if finding["kind"] in NEVER_AUTO_KINDS:
        return f"a {finding['kind']} change needs the operator's second confirmation"
    if grant_offer:
        return "a grant idea is applied by the operator (Make this grant)"
    if not category_earned:
        return f"kind {finding['kind']} has not earned auto-start"
    if repo_auto_approves:
        return "the repo auto-approves plans, so the plan gate would be skipped"
    if started_this_week >= settings.auto_start_per_week:
        return f"{started_this_week} proposals were auto-started this week (the cap)"
    return None
