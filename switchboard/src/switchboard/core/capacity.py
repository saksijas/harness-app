from collections.abc import Collection, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from switchboard.config import AccountConfig
from switchboard.core import account_state as st
from switchboard.core.account_state import utc_iso
from switchboard.core.models import ACTIVE_RUN_STATUSES, Task
from switchboard.core.service import Core
from switchboard.core.store import iso

_ACTIVE = ",".join(f"'{s}'" for s in ACTIVE_RUN_STATUSES)
# M3c Task 3: a login the health monitor flagged (the same account under two
# aliases, or an alias re-logged into another account) is never picked; it
# needs the operator (`fix:` in health_detail).
FLAGGED_HEALTH = ("duplicate", "drift")
_FLAGGED = ",".join(f"'{h}'" for h in FLAGGED_HEALTH)
# end M3c Task 3


def sync_accounts(core: Core, accounts: list[AccountConfig]) -> None:
    """Upsert configured accounts; keep usable/cooldown; disable removed ones.

    The upsert names only the config columns, so M3c state (health,
    fingerprint, disabled, typed cooldown, usage) survives every sync.

    An account removed from accounts.yaml must not be picked again (its
    config_dir is unknown). Re-adding it later needs `switchboard account
    enable`, like any other unusable account.
    """
    aliases = [a.alias for a in accounts]
    with core.tx():
        for a in accounts:
            core.conn.execute(
                "INSERT INTO accounts (alias, provider, config_dir, max_runs)"
                " VALUES (?,?,?,?) ON CONFLICT(alias) DO UPDATE SET"
                " provider = excluded.provider, config_dir = excluded.config_dir,"
                " max_runs = excluded.max_runs",
                (a.alias, a.provider, str(a.config_dir), a.max_runs),
            )
        marks = ",".join("?" for _ in aliases)
        gone = core.conn.execute(
            f"SELECT alias FROM accounts WHERE usable = 1 AND alias NOT IN ({marks})",
            aliases,
        ).fetchall()
        for row in gone:
            core.conn.execute(
                "UPDATE accounts SET usable = 0 WHERE alias = ?", (row["alias"],)
            )
            core._event(
                "account", row["alias"], "account.unusable", reason="not in config"
            )


def pick_account(
    core: Core, provider: str, preferred: Sequence[str] = ()
) -> str | None:
    """Kept for callers that need no reasons (M3c Task 5): the alias
    `select_account` chooses. An unknown, unusable, operator-disabled, flagged
    (duplicate or drift login), cooling-down or full preferred account is
    skipped, never waited for."""
    return select_account(core, provider, preferred).alias


# M3c Task 5: usage-aware selection with refusal reasons.
# A usage reading older than this is no longer evidence of anything.
USAGE_FRESH = timedelta(hours=6)


@dataclass(frozen=True)
class Refusal:
    alias: str
    reason: str


@dataclass(frozen=True)
class Selection:
    """`alias` is the account to run on (None: wait). `refusals` are the
    provider's accounts that cannot run now, with why. `eligible` is every
    account that could run, in preference order (`alias` first; Task 7 offers
    the rest). `over_limit` names the eligible accounts that are over the
    usage limit; it is set only when every account that could run is over
    it, and then the least used of them runs anyway: usage is a preference,
    never a refusal on its own."""

    alias: str | None
    refusals: tuple[Refusal, ...]
    eligible: tuple[str, ...] = ()
    over_limit: tuple[Refusal, ...] = ()


def _parse(text: str | None) -> datetime | None:
    """A stored time as an aware datetime; None when absent or unreadable
    (one bad row must not break selection for every account)."""
    if not text:
        return None
    try:
        at = datetime.fromisoformat(text)
    except ValueError:
        return None
    return at if at.tzinfo else at.replace(tzinfo=UTC)


def _fresh_windows(s: st.AccountState, now: datetime) -> list[st.UsageWindow]:
    """The usage windows that still say something: from a reading at most
    USAGE_FRESH old, and whose window has not reset yet."""
    at = _parse(s.usage_at)
    if at is None or now - at > USAGE_FRESH:
        return []
    out = []
    for w in s.usage:
        if w.used_percent is None:
            continue
        resets = w.resets_at
        if resets is not None and resets.tzinfo is None:
            resets = resets.replace(tzinfo=UTC)
        if resets is None or resets > now:
            out.append(w)
    return out


def _until(text: str, now: datetime) -> str:
    """A cooldown end for a reason line: the time when it is today (UTC),
    else the date too, so a weekly cooldown never reads as a time of day."""
    at = _parse(text)
    if at is None:
        return text
    at = at.astimezone(UTC)
    if at.date() == now.astimezone(UTC).date():
        return f"{at:%H:%M}Z"
    return f"{at:%Y-%m-%d %H:%M}Z"


def _off_reason(core: Core, s: st.AccountState) -> str | None:
    """Why the account is switched off (operator, login, flagged login), or
    None. These are exactly the accounts `has_usable_account` leaves out."""
    if s.disabled:
        return "disabled by operator"
    if not s.usable:
        if s.health == "auth":
            return f"needs login: {s.health_detail or 'not logged in'}"
        why = st.last_unusable_reason(core, s.alias)
        if why == "":  # a run failed with an auth error (RunManager.failed)
            return "needs login: a run failed to authenticate"
        return f"unusable: {why or 'switched off'}"
    if s.health in FLAGGED_HEALTH:
        return s.health_detail or s.health
    return None


def _wait_reason(s: st.AccountState, active: int, now: datetime) -> str | None:
    """Why a switched-on account cannot take a run right now, or None."""
    # Compared as strings, like the M1 query: every stored time is UTC ISO
    # (account_state.utc_iso), and an unreadable one still refuses.
    if s.cooldown_until and s.cooldown_until > iso(now):
        kind = s.cooldown_kind or "rate"
        return f"{kind} cooldown until {_until(s.cooldown_until, now)}"
    if active >= s.max_runs:
        return f"busy {active}/{s.max_runs}"
    return None


def _ordered(candidates: list[tuple[str, int]], preferred: Sequence[str]) -> list[str]:
    """Preferred aliases first (persona order), then least used, then alias."""
    names = {alias for alias, _ in candidates}
    first = list(dict.fromkeys(a for a in preferred if a in names))
    rest = sorted((used, alias) for alias, used in candidates if alias not in first)
    return first + [alias for _, alias in rest]


def select_account(
    core: Core,
    provider: str,
    preferred: Sequence[str] = (),
    *,
    skip_percent: int = 90,
    exclude: Collection[str] = (),
) -> Selection:
    """The account a new `provider` run should use, and why the others
    cannot. Per account, in order: operator-disabled, not usable, flagged
    login, cooling down, at max_runs, then fresh usage at or above
    `skip_percent`. Among the accounts that can run: the first `preferred`
    one (M3b persona order), else the least used (unknown usage is 0), ties
    by alias. Over-limit accounts run only when no other account can. An
    `exclude`d alias is skipped without a refusal row (Task 7)."""
    now = core.clock()
    counts = {
        r["account"]: int(r["n"])
        for r in core.conn.execute(
            f"SELECT account, COUNT(*) AS n FROM runs WHERE status IN ({_ACTIVE})"
            " GROUP BY account"
        )
    }
    refusals: list[Refusal] = []
    cool: list[tuple[str, int]] = []
    hot: dict[str, tuple[int, Refusal]] = {}
    for s in st.list_states(core):
        if s.provider != provider or s.alias in exclude:
            continue
        reason = _off_reason(core, s) or _wait_reason(s, counts.get(s.alias, 0), now)
        if reason:
            refusals.append(Refusal(s.alias, reason))
            continue
        windows = _fresh_windows(s, now)
        top = max(windows, key=lambda w: w.used_percent or 0, default=None)
        used = (top.used_percent or 0) if top else 0
        if top is not None and used >= skip_percent:
            why = f"{top.kind} usage {used}% (limit {skip_percent}%)"
            hot[s.alias] = (used, Refusal(s.alias, why))
        else:
            cool.append((s.alias, used))
    over: tuple[Refusal, ...] = ()
    if cool:
        refusals.extend(r for _, r in hot.values())
        order = _ordered(cool, preferred)
    else:
        order = _ordered([(a, used) for a, (used, _) in hot.items()], preferred)
        over = tuple(hot[a][1] for a in order)
    refusals.sort(key=lambda r: r.alias)
    return Selection(order[0] if order else None, tuple(refusals), tuple(order), over)


# end M3c Task 5


def has_usable_account(core: Core, provider: str) -> bool:
    """Whether `provider` has an account that is not switched off (unusable,
    operator-disabled, or a duplicate / drifted login). A cooling down or full
    account still counts: that is capacity, worth waiting for. Either way the
    task waits queued; this only picks the note that says why."""
    row = core.conn.execute(
        "SELECT 1 FROM accounts WHERE provider = ? AND usable = 1 AND disabled = 0"
        f" AND health NOT IN ({_FLAGGED}) LIMIT 1",
        (provider,),
    ).fetchone()
    return row is not None


def waiting_note(core: Core, provider: str) -> str:
    """Why a task for `provider` that was asked to start now is queued
    instead (M3b final review P1): no usable account is capacity, not a
    refusal, so the caller is told it waits rather than retrying."""
    if not has_usable_account(core, provider):
        return (
            f"queued: waiting for a usable account; every {provider} account is "
            "disabled, logged out or a flagged login (enable one with "
            "`switchboard account enable`, or fix the login its health names)"
        )
    if pick_account(core, provider) is None:
        return (
            f"queued: waiting for a usable account; every {provider} account is "
            "cooling down or busy"
        )
    return "no free capacity; it starts when a slot frees"


def has_global_slot(core: Core, max_concurrent: int) -> bool:
    row = core.conn.execute(
        f"SELECT COUNT(*) AS n FROM runs WHERE status IN ({_ACTIVE})"
    ).fetchone()
    return int(row["n"]) < max_concurrent


def next_queued_task(core: Core) -> Task | None:
    tasks = core.list_tasks(("queued",))
    return tasks[0] if tasks else None


def set_cooldown(core: Core, alias: str, until: datetime) -> None:
    """UNUSED since M3c Task 4: every cooldown write goes through
    `cooldowns.apply_limit`, which only extends; this one replaces any
    standing cooldown (it could shorten a weekly one). Kept, not deleted.

    The M1 untyped cooldown: clears any typed kind, so it reads as `other`
    (see account_state.set_typed_cooldown for weekly/session). Stored as UTC;
    a naive `until` is refused before the write."""
    stamp = utc_iso(until)
    with core.tx():
        core.conn.execute(
            "UPDATE accounts SET cooldown_until = ?, cooldown_kind = NULL,"
            " cooldown_reason = NULL WHERE alias = ?",
            (stamp, alias),
        )
        core._event("account", alias, "account.cooldown", until=stamp)


def mark_unusable(core: Core, alias: str) -> None:
    with core.tx():
        core.conn.execute("UPDATE accounts SET usable = 0 WHERE alias = ?", (alias,))
        core._event("account", alias, "account.unusable")


def enable_account(core: Core, alias: str) -> None:
    """Operator reset: make the account pickable again (usable, not disabled,
    no cooldown of any kind). Health and fingerprint are left to the probes."""
    with core.tx():
        cur = core.conn.execute(
            "UPDATE accounts SET usable = 1, disabled = 0, cooldown_until = NULL,"
            " cooldown_kind = NULL, cooldown_reason = NULL WHERE alias = ?",
            (alias,),
        )
        if cur.rowcount != 1:
            raise KeyError(alias)
        core._event("account", alias, "account.enabled")
