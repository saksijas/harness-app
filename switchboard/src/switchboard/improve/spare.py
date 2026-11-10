"""The spare-quota gate shared by every model step of the improvement helpers
(P5a Tasks 4, 6, 9): labelling, Scout's start and UX judging all ask
`spare_reason` before spending, and `estimate_usd` sizes the call.

A step may run only when the account's weekly quota is about to expire unused
(`spare_quota.window_open`), no delivery waits, and this week's spend, the
recorded rows plus the live cost of a Scout still running, stays under
`improve.max_usd_per_week` with the call added.
"""

from datetime import datetime

from switchboard.config import ImproveSettings
from switchboard.core import account_state
from switchboard.core.service import Core
from switchboard.improve import scout, store, study  # 032 Task 3: study
from switchboard.jobs.spare_quota import delivery_waiting, window_open


def spare_reason(
    core: Core,
    settings: ImproveSettings,
    alias: str | None,
    now: datetime,
    est: float,
) -> str | None:
    """Why a model step on account `alias` may not run now, or None when it may."""
    if alias is None:
        return "no account"
    # 056 Task 3: the budget mode sizes the window (frugal: closed)
    from switchboard.core import spend

    limits = spend.window_limits(spend.mode(core))
    if limits is None:
        return "budget mode frugal"
    lead, max_used = limits
    # end 056 Task 3
    weekly = next(
        (w for w in account_state.get_state(core, alias).usage if w.kind == "weekly"),
        None,
    )
    age = account_state.window_age(core, alias, "weekly", now)
    if weekly is None or not window_open(
        now, weekly.resets_at, weekly.used_percent, age,
        lead=lead, max_used=max_used,  # 056 Task 3
    ):  # fmt: skip
        return "no spare quota"
    if delivery_waiting(core):
        return "delivery waiting"
    spent = store.week_spend(core.conn, store.week_of(now))
    spent += scout.pending_scout_usage(core)  # a running Scout is not recorded yet
    spent += study.pending_usage(core)  # 032 Task 3: nor a running study
    if spent + est > settings.max_usd_per_week:
        return "weekly cap"
    return None


def estimate_usd(prompt: str, images: int) -> float:
    """A rough cost of one call, for the cap check and for a call that comes
    back without usage: ~4 characters a token at $3 per million in, about
    1,600 tokens an image, 2,000 tokens out at $15 per million."""
    return (len(prompt) / 4 + images * 1600) * 3e-6 + 2000 * 15e-6
