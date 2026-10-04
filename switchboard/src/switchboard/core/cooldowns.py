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

M3c Task 4 fixes:
- Per-kind ceiling (CEILING): a session end more than 5 h (+ SKEW_SLACK)
  ahead is skew and clamps to 5 h; weekly and other keep the 8-day max.
- A wall-clock reset just past (within JUST_PAST) is now + 1 minute, not the
  same time tomorrow.
- A probe window whose reset already passed is not exhausted; windows rank
  by their resolved end (`resolve_until`), not the raw reset time.
- A message naming both windows takes the kind nearest the word "limit".
- Also read: "resets on Oct 9" (midnight), weekdays ("resets Thu 9am"), zone
  abbreviations (ZONE_ABBREVIATIONS), 13-digit millisecond epochs.
- Escalation: a limit with no provider time arriving less than
  ESCALATE_WITHIN after the previous limit cooldown ended doubles that
  cooldown's length (at least the kind's fallback, at most its ceiling).
- An HTTP 429 is never `auth` by its text alone (`text_says_auth`).
"""

import json
import os
import re
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta, tzinfo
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
# M3c Task 4 fixes: per-kind ceiling, skew slack, just-past, escalation.
CEILING: dict[str, timedelta] = {
    "weekly": MAX_COOLDOWN,
    "session": timedelta(hours=5),
    "other": MAX_COOLDOWN,
}
SKEW_SLACK = timedelta(minutes=10)
JUST_PAST = timedelta(minutes=5)
ESCALATE_WITHIN = timedelta(hours=1)
ZONE_ABBREVIATIONS: dict[str, str] = {
    "CEST": "Europe/Berlin",
    "CET": "Europe/Berlin",
    "PST": "America/Los_Angeles",
    "PDT": "America/Los_Angeles",
    "EST": "America/New_York",
    "EDT": "America/New_York",
    "UTC": "UTC",
    "GMT": "UTC",
    "BST": "Europe/London",
}
_WEEKDAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")

_EPOCH = re.compile(r"\|\s*(\d{9,13})\b")
_CLOCK = re.compile(
    r"\bresets?\s+(?:on\s+)?(?:at\s+)?"
    r"(?:(?P<wd>mon|tue|wed|thu|fri|sat|sun)(?:day|sday|nesday|rsday|urday)?\b"
    r"\.?,?\s*(?:at\s+)?)?"
    r"(?:(?P<mon>[A-Za-z]{3,9})\.?\s+(?P<day>\d{1,2})(?:st|nd|rd|th)?\b,?\s*"
    r"(?:at\s+)?)?"
    r"(?:(?P<h>\d{1,2})(?::(?P<m>\d{1,2}))?\s*(?P<ap>am|pm)\b)?"
    r"(?:\s*\((?P<tz>[^()]{1,64})\)|\s+(?P<abbr>"
    + "|".join(ZONE_ABBREVIATIONS)
    + r")\b)?",
    re.I,
)
_WEEKLY = re.compile(r"\bweekly\b|\b7[- ]day\b|\bseven[- ]day\b|\bper week\b", re.I)
_SESSION = re.compile(r"\b5[- ]hour\b|\bfive[- ]hour\b|\bsession limit\b", re.I)
_LIMIT_WORD = re.compile(r"\blimit\b", re.I)
_HTTP_429 = re.compile(r"\b429\b")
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


def text_says_auth(text: str) -> bool:
    """M3c Task 4 fixes: the text alone reads as a login problem. An HTTP 429
    is a rate limit even when it mentions /login ("if you switched plans")."""
    return looks_like_auth(text) and not _HTTP_429.search(text or "")


def _gap(a: re.Match[str], b: re.Match[str]) -> int:
    if a.end() <= b.start():
        return b.start() - a.end()
    if b.end() <= a.start():
        return a.start() - b.end()
    return 0


def _kind(text: str) -> Kind:
    weekly = list(_WEEKLY.finditer(text))
    session = list(_SESSION.finditer(text))
    if weekly and session:
        # M3c Task 4 fixes: both named ("5-hour limit reached · weekly usage
        # 80%"): the one nearest the word "limit"; a tie or no such word is
        # weekly (the longer, safer guess).
        anchors = list(_LIMIT_WORD.finditer(text))
        if anchors:

            def near(ms: list[re.Match[str]]) -> int:
                return min(_gap(m, a) for m in ms for a in anchors)

            return "session" if near(session) < near(weekly) else "weekly"
        return "weekly"
    if weekly:
        return "weekly"
    if session:
        return "session"
    return "other"


def _zone(m: re.Match[str], local: tzinfo | None) -> tzinfo:
    """ZoneInfoNotFoundError / ValueError / OSError for an unknown zone."""
    name = (m["tz"] or m["abbr"] or "").strip()
    if not name:
        return local or local_zone()
    return ZoneInfo(ZONE_ABBREVIATIONS.get(name.upper(), name))


def _clock_time(text: str, now: datetime, local: tzinfo | None) -> datetime | None:
    m = next((c for c in _CLOCK.finditer(text) if c["h"] or c["mon"] or c["wd"]), None)
    if m is None:
        return None
    hour, minute = 0, 0  # a date or weekday with no time: its midnight
    if m["h"]:
        hour12, minute = int(m["h"]), int(m["m"] or 0)
        if not 1 <= hour12 <= 12 or minute > 59:
            return None
        hour = hour12 % 12 + (12 if m["ap"].lower() == "pm" else 0)
    try:
        tz = _zone(m, local)
    except (ZoneInfoNotFoundError, ValueError, OSError):
        return None  # an unknown zone: no guess, the kind's fallback
    here = now.astimezone(tz)
    soon = now.astimezone(UTC) + MIN_COOLDOWN

    def on(day: date) -> datetime:
        # Wall-clock arithmetic in the zone: DST is honoured.
        return datetime(day.year, day.month, day.day, hour, minute, tzinfo=tz)

    try:
        if m["mon"]:
            month = datetime.strptime(m["mon"][:3].title(), "%b").month
            at = datetime(here.year, month, int(m["day"]), hour, minute, tzinfo=tz)
            if here - JUST_PAST < at <= here:
                return soon  # M3c Task 4 fixes: it is resetting now
            if at <= here:
                if here - at <= _RECENTLY_PAST:
                    return None  # a stale time, not next year's
                at = at.replace(year=at.year + 1)
        else:
            ahead = 0
            if m["wd"]:
                ahead = (_WEEKDAYS.index(m["wd"][:3].lower()) - here.weekday()) % 7
            at = on(here.date() + timedelta(days=ahead))
            if here - JUST_PAST < at <= here:
                # M3c Task 4 fixes: "resets 3pm" read at 15:00:20 is now,
                # not tomorrow's 3pm.
                return soon
            if at <= here:
                at = on(here.date() + timedelta(days=7 if m["wd"] else 1))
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
        raw = epoch.group(1)
        try:
            # M3c Task 4 fixes: 13 digits are milliseconds.
            seconds = int(raw) / 1000 if len(raw) == 13 else int(raw)
            when = datetime.fromtimestamp(seconds, UTC)
        except (OverflowError, OSError, ValueError):
            when = None
        return Limit(kind, when, reason)
    return Limit(kind, _clock_time(text, now, local), reason)


def limit_from_probe(result: ProbeResult, now: datetime) -> Limit | None:
    """The limit a successful probe reports at `now`, or None when nothing
    is exhausted. M3c Task 4 fixes: a window whose reset time already passed
    is not exhausted, and with several exhausted windows the one whose
    cooldown (`resolve_until`) ends last wins, so an untimed weekly beats a
    timed session and an absurd session time never beats a real weekly."""
    if result.status != "ok":
        return None
    _aware(now, "now")
    full = [w for w in result.windows if (w.used_percent or 0) >= 100]
    if not full:
        if result.limit_reached:
            return Limit("other", None, "provider reports the limit is reached")
        return None
    live = [w for w in full if w.resets_at is None or w.resets_at > now]
    if not live:
        return None  # every full window has already reset

    def ends(w: UsageWindow) -> datetime:
        return resolve_until(Limit(w.kind, w.resets_at, ""), now)

    pick = max(live, key=ends)
    return Limit(pick.kind, pick.resets_at, f"{pick.kind} window at 100%")


def resolve_until(limit: Limit, now: datetime) -> datetime:
    """The stored cooldown end (UTC) for `limit` at `now`."""
    _aware(now, "now")
    now = now.astimezone(UTC)
    if limit.until is not None:
        until = _aware(limit.until, "a provider time").astimezone(UTC)
        if now < until <= now + ABSURD:
            ceiling = CEILING[limit.kind]
            if until > now + ceiling + SKEW_SLACK:
                return now + ceiling  # M3c Task 4 fixes: skew, not a reset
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


def _last_length(core: Core, alias: str) -> timedelta | None:
    """The length of the alias's latest limit cooldown (from its event's
    time to its `until`), or None."""
    row = core.conn.execute(
        "SELECT at, data_json FROM events WHERE subject_type = 'account'"
        " AND subject_id = ? AND kind = 'account.cooldown' ORDER BY id DESC LIMIT 1",
        (alias,),
    ).fetchone()
    if row is None:
        return None
    try:
        at = datetime.fromisoformat(row["at"])
        until = datetime.fromisoformat(json.loads(row["data_json"])["until"])
        if at.tzinfo is None:
            at = at.replace(tzinfo=UTC)
        if until.tzinfo is None:
            until = until.replace(tzinfo=UTC)
        length = until - at
    except (ValueError, KeyError, TypeError, AttributeError):
        return None
    return length if length > timedelta(0) else None


def _escalated(core: Core, alias: str, limit: Limit, now: datetime) -> datetime:
    """M3c Task 4 fixes: `resolve_until`, except that a limit with no
    provider time arriving under ESCALATE_WITHIN after the last limit
    cooldown ended gets twice that cooldown (fallback .. kind's ceiling)."""
    plain = resolve_until(limit, now)
    if limit.until is not None:
        return plain
    standing = _standing(core, alias)
    if standing is None or not now - ESCALATE_WITHIN < standing <= now:
        return plain
    last = _last_length(core, alias)
    if last is None:
        return plain
    now = now.astimezone(UTC)
    return max(plain, min(now + 2 * last, now + CEILING[limit.kind]))


def apply_limit(core: Core, alias: str, limit: Limit) -> datetime:
    """Store the cooldown for `limit`; it only ever extends. A standing
    cooldown that ends later is kept as is (kind and reason too). Returns
    the effective end."""
    now = core.clock()
    until = _escalated(core, alias, limit, now)
    standing = _standing(core, alias)
    if standing is not None and standing >= until:
        return standing
    st.set_typed_cooldown(core, alias, until, limit.kind, limit.reason)
    return until
