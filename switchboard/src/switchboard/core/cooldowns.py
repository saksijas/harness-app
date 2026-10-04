"""Cooldowns from provider reset times: weekly vs 5-hour vs other (M3c Task 4).

Sources:
- Claude: the 429 text only (`5-hour limit reached ∙ resets 3pm
  (Europe/Berlin)`, `Weekly limit reached ∙ resets Oct 9, 9am`, the legacy
  `Claude AI usage limit reached|<epoch>`). Switchboard never reads the
  account's token, so there is no usage endpoint to ask.
- Codex: a fresh `account/rateLimits/read` probe names the exhausted window
  and its exact reset time (`limit_from_probe`).

Rules:
- A kind that cannot be told apart is `other`, never guessed as weekly.
- A provider time with no zone is the operator's local zone (the daemon's),
  then converted to UTC; every stored time is UTC (`account_state.utc_iso`).
- A usable provider time is clamped to [now + 1 minute, now + 8 days]. A
  past, absurd (beyond ABSURD) or unparseable time falls back by kind:
  weekly 7 days, session 1 hour, other 30 minutes (the M1 value).
- `apply_limit` only extends: a shorter limit never shortens a standing one.
"""

import os
import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta, tzinfo
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from switchboard.core import account_state as st
from switchboard.core.account_state import Kind, ProbeResult, UsageWindow
from switchboard.core.service import Core

MIN_COOLDOWN = timedelta(minutes=1)
MAX_COOLDOWN = timedelta(days=8)
# Beyond this a provider time is not a reset time (a year-2100 epoch, a
# month-day months away): the kind's fallback, not an 8-day lockout.
ABSURD = timedelta(days=31)
# A month-day this recently past is a stale time, not next year's date.
_RECENTLY_PAST = timedelta(days=31)
FALLBACK: dict[str, timedelta] = {
    "weekly": timedelta(days=7),
    "session": timedelta(hours=1),
    "other": timedelta(minutes=30),
}
_REASON_MAX = 200

_EPOCH = re.compile(r"\|\s*(\d{9,12})\b")
_CLOCK = re.compile(
    r"\bresets?\s+(?:at\s+)?"
    r"(?:(?P<mon>[A-Za-z]{3,9})\.?\s+(?P<day>\d{1,2})(?:st|nd|rd|th)?,?\s+(?:at\s+)?)?"
    r"(?P<h>\d{1,2})(?::(?P<m>\d{1,2}))?\s*(?P<ap>am|pm)\b"
    r"(?:\s*\((?P<tz>[^()]{1,64})\))?",
    re.I,
)
_WEEKLY = re.compile(r"\bweekly\b|\b7[- ]day\b|\bseven[- ]day\b|\bper week\b", re.I)
_SESSION = re.compile(r"\b5[- ]hour\b|\bfive[- ]hour\b|\bsession limit\b", re.I)
# A "rate limit" that is really an expired or missing login (M3c Global
# Constraints: decide auth vs limit before any cooldown).
_AUTH = re.compile(
    r"not logged in|please (?:run )?/login|log ?in again|"
    r"(?:oauth |access |auth(?:entication)? )?token (?:has )?(?:expired|been revoked)|"
    r"invalid (?:api|x-api) key|authentication_error|invalid_grant",
    re.I,
)


@dataclass(frozen=True)
class Limit:
    kind: Kind
    until: datetime | None
    reason: str


def _aware(when: datetime, what: str) -> datetime:
    if when.tzinfo is None or when.utcoffset() is None:
        raise ValueError(f"{what} must be timezone-aware")
    return when


def local_zone() -> tzinfo:
    """The operator's zone: `TZ` when it names a zone, else the system zone
    (/etc/localtime), else the current local offset."""
    name = os.environ.get("TZ", "").lstrip(":")
    if name:
        try:
            return ZoneInfo(name)
        except (ZoneInfoNotFoundError, ValueError, OSError):
            pass
    try:
        target = str(Path("/etc/localtime").resolve())
        if "zoneinfo/" in target:
            return ZoneInfo(target.split("zoneinfo/", 1)[1])
    except (ZoneInfoNotFoundError, ValueError, OSError):
        pass
    return datetime.now().astimezone().tzinfo or UTC


def looks_like_auth(text: str) -> bool:
    """The failure text says the login expired or is missing."""
    return bool(_AUTH.search(text or ""))


def _kind(text: str) -> Kind:
    if _WEEKLY.search(text):
        return "weekly"
    if _SESSION.search(text):
        return "session"
    return "other"


def _clock_time(text: str, now: datetime, local: tzinfo | None) -> datetime | None:
    m = _CLOCK.search(text)
    if m is None:
        return None
    hour12, minute = int(m["h"]), int(m["m"] or 0)
    if not 1 <= hour12 <= 12 or minute > 59:
        return None
    try:
        tz = ZoneInfo(m["tz"].strip()) if m["tz"] else (local or local_zone())
    except (ZoneInfoNotFoundError, ValueError, OSError):
        return None  # an unknown zone: no guess, the kind's fallback
    here = now.astimezone(tz)
    hour = hour12 % 12 + (12 if m["ap"].lower() == "pm" else 0)
    try:
        if m["mon"]:
            month = datetime.strptime(m["mon"][:3].title(), "%b").month
            at = datetime(here.year, month, int(m["day"]), hour, minute, tzinfo=tz)
            if at <= here:
                if here - at <= _RECENTLY_PAST:
                    return None  # a stale time, not next year's
                at = at.replace(year=at.year + 1)
        else:
            at = datetime(here.year, here.month, here.day, hour, minute, tzinfo=tz)
            if at <= here:
                # Wall-clock arithmetic in the zone: DST is honoured.
                nxt = here.date() + timedelta(days=1)
                at = datetime(nxt.year, nxt.month, nxt.day, hour, minute, tzinfo=tz)
    except ValueError:  # "Feb 30", a month name that is not one
        return None
    return at.astimezone(UTC)


def parse_limit_text(text: str, now: datetime, local: tzinfo | None = None) -> Limit:
    """Classify a rate-limit message and read its reset time. Never raises
    for any text; `until` is None when the text has no usable time. `local`
    is the zone of a time given without one (default: `local_zone()`)."""
    _aware(now, "now")
    text = text or ""
    kind = _kind(text)
    reason = " ".join(text.split())[:_REASON_MAX] or "rate limited"
    epoch = _EPOCH.search(text)
    if epoch:
        if kind == "other":
            kind = "session"  # the legacy "usage limit reached|<epoch>" is 5-hour
        try:
            when = datetime.fromtimestamp(int(epoch.group(1)), UTC)
        except (OverflowError, OSError, ValueError):
            when = None
        return Limit(kind, when, reason)
    return Limit(kind, _clock_time(text, now, local), reason)


def limit_from_probe(result: ProbeResult) -> Limit | None:
    """The limit a successful probe reports, or None when nothing is
    exhausted. With several exhausted windows the one that resets last wins;
    a window with no reset time is ranked by its kind's fallback (weekly
    over session over other), so an untimed weekly beats a timed session."""
    if result.status != "ok":
        return None
    full = [w for w in result.windows if (w.used_percent or 0) >= 100]
    if not full:
        if result.limit_reached:
            return Limit("other", None, "provider reports the limit is reached")
        return None
    timed = [w for w in full if w.resets_at is not None]
    untimed = [w for w in full if w.resets_at is None]
    pick: UsageWindow | None = max(
        timed, key=lambda w: w.resets_at or datetime.min, default=None
    )
    longest = max(untimed, key=lambda w: FALLBACK[w.kind], default=None)
    if longest is not None and (
        pick is None or FALLBACK[longest.kind] > FALLBACK[pick.kind]
    ):
        pick = longest
    assert pick is not None
    return Limit(pick.kind, pick.resets_at, f"{pick.kind} window at 100%")


def resolve_until(limit: Limit, now: datetime) -> datetime:
    """The stored cooldown end (UTC) for `limit` at `now`."""
    _aware(now, "now")
    now = now.astimezone(UTC)
    if limit.until is not None:
        until = _aware(limit.until, "a provider time").astimezone(UTC)
        if now < until <= now + ABSURD:
            return min(max(until, now + MIN_COOLDOWN), now + MAX_COOLDOWN)
    return now + FALLBACK[limit.kind]


def _standing(core: Core, alias: str) -> datetime | None:
    raw = st.get_state(core, alias).cooldown_until
    if not raw:
        return None
    try:
        when = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if when.tzinfo is None:  # a pre-M3c value: Core always wrote UTC
        when = when.replace(tzinfo=UTC)
    return when.astimezone(UTC)


def apply_limit(core: Core, alias: str, limit: Limit) -> datetime:
    """Store the cooldown for `limit`; it only ever extends. A standing
    cooldown that ends later is kept as is (kind and reason too). Returns
    the effective end."""
    now = core.clock()
    until = resolve_until(limit, now)
    standing = _standing(core, alias)
    if standing is not None and standing >= until:
        return standing
    st.set_typed_cooldown(core, alias, until, limit.kind, limit.reason)
    return until
