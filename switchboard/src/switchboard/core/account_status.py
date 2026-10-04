"""One human status and one fix command per account (CLI list/check and the dashboard).

Pure: no probe, no write. The fix commands use the same words as the health
monitor's notices (`switchboard account login <alias>`, `switchboard account
check <alias> --accept-login`), so the operator sees one command everywhere.
"""

from dataclasses import dataclass
from datetime import UTC, datetime

from switchboard.core.account_state import AccountState


@dataclass(frozen=True)
class AccountStatus:
    label: str
    fix: str | None


def _cmd(text: str, hint: str | None) -> str:
    return f"switchboard {text}" + (f" --config {hint}" if hint else "")


def _cooling_until(s: AccountState, now: datetime) -> datetime | None:
    if not s.cooldown_until:
        return None
    try:
        until = datetime.fromisoformat(s.cooldown_until)
    except ValueError:
        return None
    # Stored as UTC (account_state.utc_iso); an older naive value is UTC too.
    until = until if until.tzinfo else until.replace(tzinfo=UTC)
    return until if until > now else None


def account_status(
    s: AccountState, now: datetime, config_hint: str | None = None
) -> AccountStatus:
    """Priority: disabled > needs login > duplicate > drift > cooling >
    probe error > ready. `fix` is a ready-to-run command, None when ready."""
    a = s.alias
    if s.disabled:
        return AccountStatus("disabled", _cmd(f"account enable {a}", config_hint))
    if not s.usable or s.health == "auth":
        return AccountStatus("needs login", _cmd(f"account login {a}", config_hint))
    if s.health == "duplicate":
        return AccountStatus("duplicate login", _cmd(f"account login {a}", config_hint))
    if s.health == "drift":
        return AccountStatus(
            "login changed", _cmd(f"account check {a} --accept-login", config_hint)
        )
    until = _cooling_until(s, now)
    if until is not None:
        kind = s.cooldown_kind or "other"
        return AccountStatus(
            f"cooling ({kind}) until {until.astimezone(UTC):%b %d %H:%M}Z",
            _cmd(f"account enable {a}", config_hint),
        )
    if s.health == "error":
        return AccountStatus("probe error", _cmd(f"account check {a}", config_hint))
    return AccountStatus("ready", None)
