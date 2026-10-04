"""Account health, fingerprint, usage and cooldown state (Core is the only writer).

Every setter changes one row and writes its event in the same `core.tx()`.
Fingerprints are the first 16 hex characters of a sha256 (never a token);
anything else is refused before a write, so a credential handed in by mistake
never reaches the table or an event.
"""

import json
import logging
import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal

from switchboard.core.service import Core
from switchboard.core.store import iso

log = logging.getLogger(__name__)
Kind = Literal["session", "weekly", "other"]
Health = Literal["unknown", "ok", "auth", "error", "duplicate", "drift"]

FINGERPRINT_LEN = 16
_HEX = re.compile(r"[0-9a-f]{16,64}")
_DETAIL_MAX = 300
_REASON_MAX = 200


@dataclass(frozen=True)
class UsageWindow:
    kind: Kind
    used_percent: int | None
    resets_at: datetime | None


@dataclass(frozen=True)
class ProbeResult:
    status: Literal["ok", "auth", "error"]
    detail: str
    fingerprint: str | None = None
    plan: str | None = None
    windows: tuple[UsageWindow, ...] = ()
    limit_reached: bool = False


@dataclass(frozen=True)
class AccountState:
    alias: str
    provider: str
    config_dir: str
    max_runs: int
    usable: bool
    disabled: bool
    health: str
    health_detail: str | None
    health_at: str | None
    fingerprint: str | None
    drift_fingerprint: str | None
    cooldown_until: str | None
    cooldown_kind: str | None
    cooldown_reason: str | None
    usage: tuple[UsageWindow, ...]
    usage_at: str | None


def utc_iso(when: datetime) -> str:
    """`when` as a UTC ISO string. Cooldowns are compared as strings against
    `core.now()` (UTC), so every stored time must be UTC: a "-04:00" value
    would otherwise expire hours early. A naive time has no defined offset
    and is refused (ValueError) before any write."""
    if when.tzinfo is None or when.utcoffset() is None:
        raise ValueError("a stored time must be timezone-aware")
    return iso(when.astimezone(UTC))


def _dump(windows: Sequence[UsageWindow]) -> str:
    return json.dumps(
        [
            {
                "kind": w.kind,
                "used_percent": w.used_percent,
                "resets_at": utc_iso(w.resets_at) if w.resets_at else None,
            }
            for w in windows
        ]
    )


def _load(text: str | None, alias: str = "") -> tuple[UsageWindow, ...]:
    """A malformed reading yields no usage for that row (and a warning), so
    one bad row never breaks `list_states` for every account."""
    if not text:
        return ()
    try:
        return tuple(
            UsageWindow(
                d["kind"],
                d["used_percent"],
                datetime.fromisoformat(d["resets_at"]) if d["resets_at"] else None,
            )
            for d in json.loads(text)
        )
    except (ValueError, KeyError, TypeError):
        log.warning("account %s: ignoring malformed usage_json", alias)
        return ()


def _state(row: Any) -> AccountState:
    return AccountState(
        alias=row["alias"],
        provider=row["provider"],
        config_dir=row["config_dir"],
        max_runs=int(row["max_runs"]),
        usable=bool(row["usable"]),
        disabled=bool(row["disabled"]),
        health=row["health"],
        health_detail=row["health_detail"],
        health_at=row["health_at"],
        fingerprint=row["fingerprint"],
        drift_fingerprint=row["drift_fingerprint"],
        cooldown_until=row["cooldown_until"],
        cooldown_kind=row["cooldown_kind"],
        cooldown_reason=row["cooldown_reason"],
        usage=_load(row["usage_json"], row["alias"]),
        usage_at=row["usage_at"],
    )


def get_state(core: Core, alias: str) -> AccountState:
    row = core.conn.execute(
        "SELECT * FROM accounts WHERE alias = ?", (alias,)
    ).fetchone()
    if row is None:
        raise KeyError(alias)
    return _state(row)


def list_states(core: Core) -> list[AccountState]:
    rows = core.conn.execute("SELECT * FROM accounts ORDER BY alias").fetchall()
    return [_state(r) for r in rows]


def _update(
    core: Core, alias: str, sets: str, args: tuple, event: str, **data: Any
) -> None:
    with core.tx():
        cur = core.conn.execute(
            f"UPDATE accounts SET {sets} WHERE alias = ?", (*args, alias)
        )
        if cur.rowcount != 1:
            raise KeyError(alias)
        core._event("account", alias, event, **data)


def record_health(core: Core, alias: str, health: Health, detail: str) -> None:
    detail = detail[:_DETAIL_MAX]
    _update(
        core,
        alias,
        "health = ?, health_detail = ?, health_at = ?",
        (health, detail, core.now()),
        "account.health",
        health=health,
        detail=detail,
    )


def record_usage(core: Core, alias: str, windows: Sequence[UsageWindow]) -> None:
    # A usage reading is a measurement, not a transition: no event row.
    usage_json = _dump(windows)  # a naive resets_at is refused before the tx
    with core.tx():
        cur = core.conn.execute(
            "UPDATE accounts SET usage_json = ?, usage_at = ? WHERE alias = ?",
            (usage_json, core.now(), alias),
        )
        if cur.rowcount != 1:
            raise KeyError(alias)


def _fingerprint(value: str) -> str:
    if not _HEX.fullmatch(value):
        # Never echo the value: it may be a credential passed by mistake.
        raise ValueError("a fingerprint is 16-64 lowercase hex characters")
    return value[:FINGERPRINT_LEN]


def set_fingerprint(
    core: Core, alias: str, fingerprint: str, *, drift: bool = False
) -> None:
    """drift=True records a login that differs from the baseline and leaves
    the baseline alone; drift=False sets (or accepts) the baseline."""
    fp = _fingerprint(fingerprint)
    if drift:
        _update(
            core, alias, "drift_fingerprint = ?", (fp,), "account.drift", fingerprint=fp
        )
    else:
        _update(
            core,
            alias,
            "fingerprint = ?, drift_fingerprint = NULL",
            (fp,),
            "account.fingerprint",
            fingerprint=fp,
        )


def set_disabled(core: Core, alias: str, disabled: bool, reason: str = "") -> None:
    _update(
        core,
        alias,
        "disabled = ?",
        (int(disabled),),
        "account.disabled" if disabled else "account.undisabled",
        reason=reason[:_REASON_MAX],
    )


def set_typed_cooldown(
    core: Core, alias: str, until: datetime, kind: Kind, reason: str
) -> None:
    stamp = utc_iso(until)
    reason = reason[:_REASON_MAX]
    _update(
        core,
        alias,
        "cooldown_until = ?, cooldown_kind = ?, cooldown_reason = ?",
        (stamp, kind, reason),
        "account.cooldown",
        until=stamp,
        # Not `kind`: Core.events_for merges data under the event's own kind.
        cooldown_kind=kind,
        reason=reason,
    )
