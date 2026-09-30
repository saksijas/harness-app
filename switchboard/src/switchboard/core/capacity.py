from datetime import datetime

from switchboard.config import AccountConfig
from switchboard.core.models import ACTIVE_RUN_STATUSES, Task
from switchboard.core.service import Core
from switchboard.core.store import iso

_ACTIVE = ",".join(f"'{s}'" for s in ACTIVE_RUN_STATUSES)


def sync_accounts(core: Core, accounts: list[AccountConfig]) -> None:
    with core.tx():
        for a in accounts:
            core.conn.execute(
                "INSERT INTO accounts (alias, provider, config_dir, max_runs)"
                " VALUES (?,?,?,?) ON CONFLICT(alias) DO UPDATE SET"
                " provider = excluded.provider, config_dir = excluded.config_dir,"
                " max_runs = excluded.max_runs",
                (a.alias, a.provider, str(a.config_dir), a.max_runs),
            )


def pick_account(core: Core, provider: str) -> str | None:
    row = core.conn.execute(
        f"""
        SELECT a.alias FROM accounts a
        WHERE a.provider = ? AND a.usable = 1
          AND (a.cooldown_until IS NULL OR a.cooldown_until <= ?)
          AND (SELECT COUNT(*) FROM runs r
               WHERE r.account = a.alias AND r.status IN ({_ACTIVE})) < a.max_runs
        ORDER BY a.alias LIMIT 1
        """,
        (provider, core.now()),
    ).fetchone()
    return row["alias"] if row else None


def has_global_slot(core: Core, max_concurrent: int) -> bool:
    row = core.conn.execute(
        f"SELECT COUNT(*) AS n FROM runs WHERE status IN ({_ACTIVE})"
    ).fetchone()
    return int(row["n"]) < max_concurrent


def next_queued_task(core: Core) -> Task | None:
    tasks = core.list_tasks(("queued",))
    return tasks[0] if tasks else None


def set_cooldown(core: Core, alias: str, until: datetime) -> None:
    with core.tx():
        core.conn.execute(
            "UPDATE accounts SET cooldown_until = ? WHERE alias = ?",
            (iso(until), alias),
        )
        core._event("account", alias, "account.cooldown", until=iso(until))


def mark_unusable(core: Core, alias: str) -> None:
    with core.tx():
        core.conn.execute("UPDATE accounts SET usable = 0 WHERE alias = ?", (alias,))
        core._event("account", alias, "account.unusable")
