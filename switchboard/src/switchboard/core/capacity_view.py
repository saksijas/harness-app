"""One capacity view of every account (P1 Task 5, roadmap 007a): runtime,
state, usage windows, how old the reading is, cooldown. Telegram `/status`,
`GET /api/accounts` and the orchestrator's status snapshot all read this, and
Task 6's auto-move builds on it. Read-only: nothing here writes."""

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from switchboard.core import account_state as st
from switchboard.core import capacity
from switchboard.core.account_status import account_status
from switchboard.core.service import Core


@dataclass(frozen=True)
class AccountCapacity:
    alias: str
    runtime: str
    state: str  # the account_status label: ready, cooling (...), needs login ...
    windows: list[st.UsageWindow]
    usage_age_s: int | None  # None: no reading yet
    cooldown_until: datetime | None  # only while it is still in the future


def _utc(text: str | None) -> datetime | None:
    if not text:
        return None
    try:
        at = datetime.fromisoformat(text)
    except ValueError:
        return None
    return at if at.tzinfo else at.replace(tzinfo=UTC)


def capacity_view(core: Core, now: datetime) -> list[AccountCapacity]:
    """Every account Core knows (not those dropped from the config), sorted
    by runtime then alias. A reading is returned as stored, however old:
    `usage_age_s` says how far to trust it (`capacity.USAGE_FRESH`)."""
    out = []
    for s in st.list_states(core):
        if not s.usable and st.last_unusable_reason(core, s.alias) == capacity.REMOVED:
            continue
        read_at = _utc(s.usage_at)
        until = _utc(s.cooldown_until)
        out.append(
            AccountCapacity(
                alias=s.alias,
                runtime=s.provider,
                state=account_status(s, now).label,
                windows=list(s.usage),
                usage_age_s=(
                    max(0, int((now - read_at).total_seconds())) if read_at else None
                ),
                cooldown_until=until if until and until > now else None,
            )
        )
    return sorted(out, key=lambda a: (a.runtime, a.alias))


def capacity_dicts(core: Core, now: datetime) -> list[dict[str, Any]]:
    """The view as JSON-ready dicts (times as ISO UTC strings)."""
    return [
        {
            "alias": a.alias,
            "runtime": a.runtime,
            "state": a.state,
            "windows": [
                {
                    "kind": w.kind,
                    "used_percent": w.used_percent,
                    "resets_at": st.utc_iso(w.resets_at) if w.resets_at else None,
                }
                for w in a.windows
            ],
            "usage_age_s": a.usage_age_s,
            "cooldown_until": st.utc_iso(a.cooldown_until)
            if a.cooldown_until
            else None,
        }
        for a in capacity_view(core, now)
    ]
