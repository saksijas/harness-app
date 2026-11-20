"""Account health, fingerprint, usage and cooldown state (Core is the only writer).

Every setter changes one row and writes its event in the same `core.tx()`.
Fingerprints are the first 16 hex characters of a sha256 (never a token);
anything else is refused before a write, so a credential handed in by mistake
never reaches the table or an event.
"""

import json
import logging
import math
import re
from collections.abc import Collection, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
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
    # P1 Task 5: when this window was last measured (None: an old row; its
    # age then falls back to `accounts.usage_at`).
    # compare=False: a reading is equal to the same reading seen later.
    seen_at: datetime | None = field(default=None, compare=False)
    # final-fix 2: the Claude `rate_limit_type` a reading came from (the three
    # weekly types share one kind; a newer reading of the same type replaces
    # it, another type only when fuller). None: a probe or an old row.
    source: str | None = field(default=None, compare=False)


@dataclass(frozen=True)
class ProbeResult:
    status: Literal["ok", "auth", "error"]
    detail: str
    fingerprint: str | None = None
    plan: str | None = None
    email: str | None = None  # account emails: the login's email, when known
    windows: tuple[UsageWindow, ...] = ()
    limit_reached: bool = False
    # M3c Task 3 fix: the fingerprint an older derivation gave for the same
    # reply (Codex: the rateLimits `accountId`). A stored baseline equal to it
    # is moved to `fingerprint` once, silently, instead of flagging drift.
    legacy_fingerprint: str | None = None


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
                "seen_at": utc_iso(w.seen_at) if w.seen_at else None,  # P1 Task 5
                "source": w.source,  # final-fix 2
            }
            for w in windows
        ]
    )


# M3c Task 5 fixes: a stored used_percent that is not a number would crash
# selection (or a bool would read as 0/1 %); such a window is dropped.
_NOT_A_PERCENT = object()


def usage_percent(value: Any) -> Any:
    """`value` as an int percent, None when unknown, or `_NOT_A_PERCENT`.
    A finite float is truncated like the probes do (`int(usedPercent)`)."""
    if value is None:
        return None
    if isinstance(value, bool):
        return _NOT_A_PERCENT
    if isinstance(value, int):
        return value
    if isinstance(value, float) and math.isfinite(value):
        return int(value)
    return _NOT_A_PERCENT


def is_percent(value: Any) -> bool:
    """Whether `value` is a usable used_percent: an int that is not a bool."""
    return isinstance(value, int) and not isinstance(value, bool)


# end M3c Task 5 fixes


def _load(text: str | None, alias: str = "") -> tuple[UsageWindow, ...]:
    """A malformed reading yields no usage for that row (and a warning), so
    one bad row never breaks `list_states` for every account. A window whose
    used_percent is not a number is dropped on its own (M3c Task 5 fixes)."""
    if not text:
        return ()
    try:
        windows = []
        for d in json.loads(text):
            pct = usage_percent(d["used_percent"])
            if pct is _NOT_A_PERCENT:
                log.warning("account %s: ignoring a non-numeric used_percent", alias)
                continue
            resets = datetime.fromisoformat(d["resets_at"]) if d["resets_at"] else None
            seen = d.get("seen_at")  # P1 Task 5: absent in older rows
            seen_at = datetime.fromisoformat(seen) if seen else None
            source = d.get("source")
            source = source if isinstance(source, str) else None
            windows.append(UsageWindow(d["kind"], pct, resets, seen_at, source))
        return tuple(windows)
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
    """An unchanged (health, detail) only moves `health_at` and writes no
    event (M3c Task 3), so the health ticker does not flood the event log."""
    detail = detail[:_DETAIL_MAX]
    cur = get_state(core, alias)  # KeyError for an unknown alias, before a write
    if (cur.health, cur.health_detail) == (health, detail):
        with core.tx():
            core.conn.execute(
                "UPDATE accounts SET health_at = ? WHERE alias = ?",
                (core.now(), alias),
            )
        return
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
    # P1 Task 5: a window without its own time was measured now.
    stamp = datetime.fromisoformat(core.now())
    windows = [replace(w, seen_at=w.seen_at or stamp) for w in windows]
    usage_json = _dump(windows)  # a naive resets_at is refused before the tx
    with core.tx():
        cur = core.conn.execute(
            "UPDATE accounts SET usage_json = ?, usage_at = ? WHERE alias = ?",
            (usage_json, core.now(), alias),
        )
        if cur.rowcount != 1:
            raise KeyError(alias)


# P1 Task 5: a Claude rate-limit event reports one window; keep the others.
def merge_usage(core: Core, alias: str, windows: Sequence[UsageWindow]) -> None:
    """Record `windows` over the stored reading: a stored window of another
    kind (and one not yet reset) is kept, one of the same kind is replaced."""
    with core.tx():
        row = core.conn.execute(
            "SELECT usage_json, usage_at FROM accounts WHERE alias = ?", (alias,)
        ).fetchone()
        if row is None:
            raise KeyError(alias)
        now = datetime.fromisoformat(core.now())
        stored = [
            w
            for w in _load(row["usage_json"], alias)
            if w.resets_at is None or w.resets_at.astimezone(UTC) > now
        ]
        # final-fix 3: a legacy window (no seen_at) was measured at the row's
        # usage_at; stamp it so a merge never makes it look fresh.
        old_at = None
        if row["usage_at"]:
            try:
                old_at = datetime.fromisoformat(row["usage_at"])
            except ValueError:
                old_at = None
        stored = [
            replace(w, seen_at=old_at) if w.seen_at is None and old_at else w
            for w in stored
        ]
        kept = [w for w in stored if w.kind not in {x.kind for x in windows}]
        # a kept window keeps its own seen_at; a new one was measured now
        stamped = []
        for w in windows:
            w = replace(w, seen_at=now)
            if w.kind == "weekly":
                # final-fix 2: the three weekly types share a kind. A newer
                # reading of the same type replaces; another type only when
                # fuller (the fullest window is the binding one).
                cur = next((x for x in stored if x.kind == "weekly"), None)
                if (
                    cur is not None
                    and cur.source != w.source
                    and (w.used_percent or 0) < (cur.used_percent or 0)
                ):
                    stamped.append(cur)
                    continue
            stamped.append(w)
        usage_json = _dump([*kept, *stamped])
        core.conn.execute(
            "UPDATE accounts SET usage_json = ?, usage_at = ? WHERE alias = ?",
            (usage_json, core.now(), alias),
        )


def window_age(core: Core, alias: str, kind: Kind, now: datetime) -> timedelta | None:
    """How old the stored `kind` window of `alias` is: its own `seen_at`, or
    `accounts.usage_at` for a row written before windows carried one. None:
    no such window (or no time at all)."""
    s = get_state(core, alias)
    for w in s.usage:
        if w.kind == kind:
            return reading_age(w, s.usage_at, now)
    return None


def reading_age(
    w: UsageWindow, usage_at: str | None, now: datetime
) -> timedelta | None:
    seen = w.seen_at
    if seen is None and usage_at:
        try:
            seen = datetime.fromisoformat(usage_at)
        except ValueError:
            return None
    if seen is None:
        return None
    if seen.tzinfo is None:
        seen = seen.replace(tzinfo=UTC)
    return max(timedelta(0), now - seen)


# end P1 Task 5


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


# M3c Task 3: usable flag with a reason, and the reason of the last switch-off.
def set_usable(core: Core, alias: str, usable: bool, reason: str = "") -> None:
    _update(
        core,
        alias,
        "usable = ?",
        (int(usable),),
        "account.usable" if usable else "account.unusable",
        reason=reason[:_REASON_MAX],
    )


# M4R final fix P (P7): a limit and a logout are different: a limit ends
# (`cooldown_until`), a logout needs `switchboard account login`.
def logged_out(state: AccountState) -> bool:
    """The account is switched off as unusable. Only a login problem does
    that: `set_usable(..., False)` is called for the health monitor's
    LOGGED_OUT and `capacity.mark_unusable` for a run's `auth` failure (the
    operator's `disable` is the separate `disabled` flag). A cooldown alone
    is a limit, not a logout."""
    return not state.usable


# end M4R final fix P


def last_unusable_reason(core: Core, alias: str) -> str | None:
    """The `reason` of the alias's latest `account.unusable` event ("" when
    it had none, e.g. a run that failed with `auth`); None when there is no
    such event."""
    row = core.conn.execute(
        "SELECT data_json FROM events WHERE subject_type = 'account'"
        " AND subject_id = ? AND kind = 'account.unusable' ORDER BY id DESC LIMIT 1",
        (alias,),
    ).fetchone()
    if row is None:
        return None
    try:
        reason = json.loads(row["data_json"]).get("reason", "")
    except (ValueError, AttributeError):
        return ""
    return reason if isinstance(reason, str) else ""


# end M3c Task 3


# Fix accounts-live: what a probe last said about the login, and when.
VERDICTS = ("ok", "auth", "duplicate", "drift")


def last_verdict(conn: Any, alias: str) -> tuple[str, str] | None:
    """(health, at) of the last probe verdict on the login (not `error`, not
    `unknown`): the row itself while it holds one (`health_at` moves on
    every check), else the latest such `account.health` event (when that
    verdict was recorded). None: no probe ever said anything. Takes a plain
    sqlite3 connection, so doctor can read a read-only one."""
    row = conn.execute(
        "SELECT health, health_at FROM accounts WHERE alias = ?", (alias,)
    ).fetchone()
    if row is None:
        return None
    if row[0] in VERDICTS and row[1]:
        return row[0], row[1]
    for data, at in conn.execute(
        "SELECT data_json, at FROM events WHERE subject_type = 'account'"
        " AND subject_id = ? AND kind = 'account.health' ORDER BY id DESC",
        (alias,),
    ):
        try:
            health = json.loads(data).get("health")
        except (ValueError, AttributeError):
            continue
        if health in VERDICTS:
            return health, at
    return None


# end Fix accounts-live


# M3c final fixes: an `auth` probe replaces a `duplicate` / `drift` health, so
# the flag survives a logout only in the event log.
def pending_flag(core: Core, alias: str) -> str | None:
    """`duplicate` or `drift` when that is the alias's latest recorded login
    verdict (its latest `account.health` event other than `auth` / `error`,
    which say nothing about whose login it is), else None. `accept_drift`
    writes `unknown`, and a verified login `ok`, so both clear it."""
    rows = core.conn.execute(
        "SELECT data_json FROM events WHERE subject_type = 'account'"
        " AND subject_id = ? AND kind = 'account.health' ORDER BY id DESC",
        (alias,),
    )
    for row in rows:
        try:
            health = json.loads(row["data_json"]).get("health")
        except (ValueError, AttributeError):
            continue
        if health in ("auth", "error"):
            continue
        return health if health in ("duplicate", "drift") else None
    return None


# end M3c final fixes


# M3c final fixes
class LoginHeld(ValueError):
    """The pending login is another configured alias's baseline."""

    def __init__(self, alias: str, holder: str) -> None:
        super().__init__(f"{alias}'s new login is the login of {holder}")
        self.alias, self.holder = alias, holder


# M3c Task 6: the operator's `switchboard account check <alias> --accept-login`.
def accept_drift(
    core: Core, alias: str, *, configured: Collection[str] | None = None
) -> None:
    """Make the pending (drifted) login the alias's baseline. ValueError when
    there is none: a check without a pending change accepts nothing. Health
    goes to `unknown` (out of `capacity.FLAGGED_HEALTH`) until the next
    probe, which the CLI runs at once; that probe still flags a duplicate.
    M3c Task 6 fixes: the row is read and both writes (baseline, health) are
    made in one transaction, so a failure never leaves half of it.
    M3c final fixes: LoginHeld (nothing written) when the pending login is
    the baseline of another account of the same provider (among
    `configured`, when given): accepting it would make two aliases spend
    one quota."""
    detail = "login change accepted; run account check"
    with core.tx():
        row = core.conn.execute(
            "SELECT provider, drift_fingerprint FROM accounts WHERE alias = ?",
            (alias,),
        ).fetchone()
        if row is None:
            raise KeyError(alias)
        fp = row["drift_fingerprint"]
        if not fp:
            raise ValueError(f"{alias} has no login change to accept")
        fp = _fingerprint(fp)
        # M3c final fixes: refused inside the transaction, before any write.
        # Fix accounts-live: only an alias that holds the login now (its
        # baseline, and its latest check saw no other login) refuses it, so
        # swapped logins can each be accepted.
        holders = core.conn.execute(
            "SELECT alias FROM accounts WHERE alias != ? AND provider = ?"
            " AND fingerprint = ? AND (drift_fingerprint IS NULL"
            " OR drift_fingerprint = ?) ORDER BY alias",
            (alias, row["provider"], fp, fp),
        ).fetchall()
        for h in holders:
            if configured is None or h["alias"] in configured:
                raise LoginHeld(alias, h["alias"])
        core.conn.execute(
            "UPDATE accounts SET fingerprint = ?, drift_fingerprint = NULL,"
            " health = 'unknown', health_detail = ?, health_at = ? WHERE alias = ?",
            (fp, detail, core.now(), alias),
        )
        # The same two events set_fingerprint and record_health write.
        core._event("account", alias, "account.fingerprint", fingerprint=fp)
        core._event("account", alias, "account.health", health="unknown", detail=detail)


# end M3c Task 6


# M3c Task 6 fixes: the operator's `switchboard account enable`, narrower than
# capacity.enable_account (which the run manager tests and older callers
# keep using unchanged).
ENABLE_BLOCKED_HEALTH = ("auth", "duplicate", "drift")


def operator_enable(
    core: Core, alias: str, *, clear_cooldown: bool = False, logged_out: str
) -> list[str]:
    """Clear what `account disable` set (the operator flag) and a run's
    usable switch-off, in one transaction. Never makes usable an account
    whose health is in ENABLE_BLOCKED_HEALTH or that the health monitor
    switched off as logged out (last switch-off reason `logged_out`): those
    need their own fix. A cooldown is cleared only with `clear_cooldown`.
    Returns what was cleared ("disabled", "usable", "cooldown")."""
    with core.tx():
        row = core.conn.execute(
            "SELECT usable, disabled, health, cooldown_until FROM accounts"
            " WHERE alias = ?",
            (alias,),
        ).fetchone()
        if row is None:
            raise KeyError(alias)
        cleared: list[str] = []
        sets: list[str] = []
        if row["disabled"]:
            cleared.append("disabled")
            sets.append("disabled = 0")
        if (
            not row["usable"]
            and row["health"] not in ENABLE_BLOCKED_HEALTH
            and last_unusable_reason(core, alias) != logged_out
        ):
            cleared.append("usable")
            sets.append("usable = 1")
        if clear_cooldown and row["cooldown_until"] is not None:
            cleared.append("cooldown")
            sets.append(
                "cooldown_until = NULL, cooldown_kind = NULL, cooldown_reason = NULL"
            )
        if sets:
            core.conn.execute(
                f"UPDATE accounts SET {', '.join(sets)} WHERE alias = ?", (alias,)
            )
            core._event("account", alias, "account.enabled", cleared=cleared)
    return cleared


# end M3c Task 6 fixes


# Account emails: the email of each account's login, as its last ok probe
# gave it (kv `account.email.<alias>`; the dashboard shows it). A probe with
# no email and a logged-out account keep the last one.
def email_of(core: Core, alias: str) -> str | None:
    return core.get_kv(f"account.email.{alias}") or None


def set_email(core: Core, alias: str, email: str) -> None:
    email = email.strip()[:254]
    if email and email_of(core, alias) != email:
        core.set_kv(f"account.email.{alias}", email)
