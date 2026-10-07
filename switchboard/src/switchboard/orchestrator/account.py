"""Which Claude account the orchestrator wakes on (orchestrator failover).

`orchestrator_account` (switchboard.yaml) is the account it prefers. At each
wake `OrchestratorAccounts.choose` keeps it while it is usable and not cooling
down; otherwise another usable Claude account is chosen the way a run's is
(`capacity.select_account`, ignoring `max_runs`: the orchestrator takes no run
slot). When the preferred account is ready again the next wake returns to it.
A Codex account is never chosen, and no credential is touched: only the
session transcript is copied (core/session_move.py, as for a run's "retry on
another account").

kv keys: `ACCOUNT_KEY` is the account the orchestrator last used (Settings and
doctor show it); `SESSION_ACCOUNT_KEY` is the account whose config dir holds
the user's session transcript (SESSION_KEY in agent.py).
"""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime

from switchboard.config import AccountConfig, Config
from switchboard.core import account_state as st
from switchboard.core import capacity, session_move
from switchboard.core.service import Core
from switchboard.core.store import iso

ACCOUNT_KEY = "orchestrator.account"
SESSION_ACCOUNT_KEY = "orchestrator.session_account"


@dataclass(frozen=True)
class Choice:
    """`alias` is the account to wake on, None when no Claude account is
    ready; then `until` is when the first one comes back (None: none will
    without the operator)."""

    alias: str | None
    until: datetime | None = None


def _parse(text: str | None) -> datetime | None:
    if not text:
        return None
    try:
        at = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return at if at.tzinfo else at.replace(tzinfo=UTC)


def clock_text(at: datetime, now: datetime) -> str:
    """`21:30` for a time today, else `Oct 08 21:30` (local time)."""
    local, today = at.astimezone(), now.astimezone()
    if local.date() == today.date():
        return f"{local:%H:%M}"
    return f"{local:%b %d %H:%M}"


class OrchestratorAccounts:
    def __init__(
        self,
        core: Core,
        config: Config,
        apply: Callable[[AccountConfig], None],
    ) -> None:
        self.core = core
        self.config = config
        self.apply = apply  # point the brain at this account

    def primary(self) -> str:
        return self.config.orchestrator_account_config().alias

    def account(self, alias: str) -> AccountConfig:
        for a in self.config.accounts:
            if a.alias == alias and a.provider == "claude":
                return a
        raise KeyError(alias)

    def current(self) -> str:
        """The account the orchestrator last used (the preferred one until
        its first wake)."""
        return self.core.get_kv(ACCOUNT_KEY) or self.primary()

    def _claude(self) -> dict[str, st.AccountState]:
        names = {a.alias for a in self.config.accounts if a.provider == "claude"}
        return {s.alias: s for s in st.list_states(self.core) if s.alias in names}

    def _cooling(self, s: st.AccountState) -> datetime | None:
        now = self.core.clock()
        if s.cooldown_until and s.cooldown_until > iso(now):
            return _parse(s.cooldown_until)
        return None

    def ready(self, s: st.AccountState) -> bool:
        """Usable, not flagged, not cooling down (busy does not matter)."""
        return capacity._off_reason(self.core, s) is None and not self._cooling(s)

    def choose(self) -> Choice:
        states = self._claude()
        primary = self.primary()
        p = states.get(primary)
        if p is not None and self.ready(p):
            return Choice(primary)
        sel = capacity.select_account(
            self.core, "claude", exclude={primary}, ignore_busy=True
        )
        if sel.alias is not None and sel.alias in states:
            return Choice(sel.alias)
        cooling = [
            at for s in states.values() if (at := self._cooling(s)) is not None
            if capacity._off_reason(self.core, s) is None
        ]  # fmt: skip
        return Choice(None, min(cooling, default=None))

    def why_not(self, alias: str) -> tuple[str, str]:
        """(chat words, journal reason) for an account that cannot be used."""
        s = self._claude().get(alias)
        if s is None:
            return "is not a configured Claude account", "not configured"
        if (until := self._cooling(s)) is not None:
            now = self.core.clock()
            return (
                f"is at its limit until {clock_text(until, now)}",
                f"{s.cooldown_kind or 'rate'} cooldown until {iso(until)}",
            )
        off = capacity._off_reason(self.core, s)
        if off:
            return f"is unavailable ({off})", off
        return "is ready", "ready"

    async def move(self, session_id: str, old: str, new: str) -> None:
        """Copy the user's session transcript between the two accounts'
        config dirs (raises session_move's errors; the caller starts a fresh
        session instead)."""
        await session_move.move_claude_session(
            self.config, self.account(old), self.account(new), session_id
        )

    def record_switch(self, old: str, new: str, reason: str) -> None:
        """Journal `orchestrator.account_switched` and remember the account,
        in one transaction: a restart in between repeats neither."""
        with self.core.tx() as conn:
            self.core._event(
                "orchestrator",
                "orchestrator",
                "orchestrator.account_switched",
                **{"from": old, "to": new, "reason": reason},
            )
            conn.execute(
                "INSERT INTO kv (key, value, updated_at) VALUES (?,?,?)"
                " ON CONFLICT(key) DO UPDATE SET value = excluded.value,"
                " updated_at = excluded.updated_at",
                (ACCOUNT_KEY, new, self.core.now()),
            )
