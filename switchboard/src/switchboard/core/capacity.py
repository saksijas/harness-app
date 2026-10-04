from collections.abc import Sequence
from datetime import datetime

from switchboard.config import AccountConfig
from switchboard.core.account_state import utc_iso
from switchboard.core.models import ACTIVE_RUN_STATUSES, Task
from switchboard.core.service import Core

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
    """The first eligible account in `preferred` order, else the first eligible
    by alias. An unknown, unusable, operator-disabled, flagged (duplicate or
    drift login), cooling-down or full preferred account is skipped, never
    waited for."""
    rows = core.conn.execute(
        f"""
        SELECT a.alias FROM accounts a
        WHERE a.provider = ? AND a.usable = 1 AND a.disabled = 0
          AND a.health NOT IN ({_FLAGGED})
          AND (a.cooldown_until IS NULL OR a.cooldown_until <= ?)
          AND (SELECT COUNT(*) FROM runs r
               WHERE r.account = a.alias AND r.status IN ({_ACTIVE})) < a.max_runs
        ORDER BY a.alias
        """,
        (provider, core.now()),
    ).fetchall()
    eligible = [r["alias"] for r in rows]
    for alias in preferred:
        if alias in eligible:
            return alias
    return eligible[0] if eligible else None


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
