import os  # M3c final review
import shlex  # M3c final review
from collections.abc import Collection, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from switchboard.config import AccountConfig, Config
from switchboard.core import account_state as st
from switchboard.core import host_pressure  # 016 salvage
from switchboard.core.account_state import utc_iso
from switchboard.core.account_status import account_status  # M3c final review
from switchboard.core.models import ACTIVE_RUN_STATUSES, Task
from switchboard.core.service import Core

_ACTIVE = ",".join(f"'{s}'" for s in ACTIVE_RUN_STATUSES)
# M3c Task 3: a login the health monitor flagged (the same account under two
# aliases, or an alias re-logged into another account) is never picked; it
# needs the operator (`fix:` in health_detail).
FLAGGED_HEALTH = ("duplicate", "drift")
# Fix accounts-live: the reason sync_accounts switches a removed alias off
# with, and the one it records when the alias is put back.
REMOVED = "not in config"
BACK = "back in config"
_FLAGGED = ",".join(f"'{h}'" for h in FLAGGED_HEALTH)
# end M3c Task 3


def sync_accounts(core: Core, accounts: list[AccountConfig]) -> None:
    """Upsert configured accounts; keep usable/cooldown; disable removed ones.

    The upsert names only the config columns, so M3c state (health,
    fingerprint, disabled, typed cooldown, usage) survives every sync.

    An account removed from accounts.yaml must not be picked again (its
    config_dir is unknown). Fix accounts-live: put back, it is usable again
    when that removal is what switched it off (its latest switch-off reason
    is REMOVED); a run's or the health monitor's switch-off stays.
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
        # Fix accounts-live: undo only this sync's own switch-off.
        for a in accounts:
            row = core.conn.execute(
                "SELECT usable FROM accounts WHERE alias = ?", (a.alias,)
            ).fetchone()
            if not row["usable"] and _removed(core, a.alias):
                core.conn.execute(
                    "UPDATE accounts SET usable = 1 WHERE alias = ?", (a.alias,)
                )
                core._event("account", a.alias, "account.usable", reason=BACK)
        # end Fix accounts-live
        marks = ",".join("?" for _ in aliases)
        gone = core.conn.execute(
            f"SELECT alias FROM accounts WHERE usable = 1 AND alias NOT IN ({marks})",
            aliases,
        ).fetchall()
        for row in gone:
            core.conn.execute(
                "UPDATE accounts SET usable = 0 WHERE alias = ?", (row["alias"],)
            )
            core._event("account", row["alias"], "account.unusable", reason=REMOVED)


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
# M3c Task 5 fixes: how far in the future a reading may be (clock skew)
# before it counts as stale.
USAGE_SKEW = timedelta(minutes=5)
# The longest `waiting_note` (the API and orchestrator tools return it).
NOTE_MAX = 400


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


# P1 Task 6: replaces M3c Task 5's `_fresh_windows`, which judged every
# window by `accounts.usage_at`.
def _fresh_windows(s: st.AccountState, now: datetime) -> list[st.UsageWindow]:
    """The usage windows that still say something: read at most USAGE_FRESH
    ago, and whose window has not reset yet. The age is the window's own
    (`seen_at`; a row from before windows carried one falls back to
    `usage_at`), so a fresh session reading does not vouch for an old weekly
    percent."""
    out = []
    for w in s.usage:
        # M3c Task 5 fixes: None is unknown; a non-int ("93", True) is dropped
        # here too, so a state built outside `_load` cannot crash selection.
        if not st.is_percent(w.used_percent):
            continue
        at = w.seen_at or _parse(s.usage_at)
        if at is None:
            continue
        if at.tzinfo is None:
            at = at.replace(tzinfo=UTC)
        if now - at > USAGE_FRESH:
            continue
        # M3c Task 5 fixes: a reading from the future (beyond clock skew) is stale.
        if at - now > USAGE_SKEW:
            continue
        resets = w.resets_at
        if resets is not None and resets.tzinfo is None:
            resets = resets.replace(tzinfo=UTC)
        if resets is None or resets > now:
            out.append(w)
    return out


# end P1 Task 6


def _until(text: str) -> str:
    """A cooldown end for a reason line, always with its date (UTC), so a
    weekly cooldown never reads as a time of day.

    M3c Task 5 fixes: the date is there even when the end is today. A
    today-only short form changed the text at UTC midnight, and the
    `task.no_capacity` dedupe compares reason text, so every long cooldown
    wrote one extra event a day."""
    at = _parse(text)
    if at is None:
        return text
    return f"{at.astimezone(UTC):%Y-%m-%d %H:%M}Z"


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


def _cooling_reason(s: st.AccountState, now: datetime) -> str | None:
    """The account's standing cooldown as a reason, or None. (077 Task 6:
    split out of `_wait_reason` so review failover shares it.)"""
    # fullaccess accounts (was a string compare): a cooldown whose end has
    # passed is over, compared as times; an unreadable one still refuses.
    end = _parse(s.cooldown_until)
    if s.cooldown_until and (end is None or end > now):
        # end fullaccess accounts
        kind = s.cooldown_kind or "rate"
        return f"{kind} cooldown until {_until(s.cooldown_until)}"
    return None


def _wait_reason(s: st.AccountState, active: int, now: datetime) -> str | None:
    """Why a switched-on account cannot take a run right now, or None."""
    if (cooling := _cooling_reason(s, now)) is not None:
        return cooling
    if active >= s.max_runs:
        return f"busy {active}/{s.max_runs}"
    return None


# 077 Task 6: review failover (pr_review/logins.py). A review call takes no
# run slot, so active runs and max_runs are not part of these.
@dataclass(frozen=True)
class Hold:
    """Why an account cannot take a review call now. `until` is when it
    frees itself (a cooldown's end); None when it needs the operator or a
    login, or its cooldown end is unreadable."""

    reason: str
    until: datetime | None


def review_hold(core: Core, alias: str) -> Hold | None:
    """The account's hold for a review call, or None when it can take one:
    switched off (`_off_reason`: disabled, logged out, flagged login), a
    login a review found dead (health `auth` on a usable account), or
    cooling down. Never active runs or max_runs."""
    try:
        s = st.get_state(core, alias)
    except KeyError:
        return Hold("not a Switchboard account", None)
    off = _off_reason(core, s)
    if off is not None:
        return Hold(off, None)
    if s.health == "auth":
        return Hold(f"needs login: {s.health_detail or 'not logged in'}", None)
    cooling = _cooling_reason(s, core.clock())
    if cooling is not None:
        return Hold(cooling, _parse(s.cooldown_until))
    return None


def unusable_reason(core: Core, alias: str) -> str | None:
    """Why `alias` cannot take a review call now (`review_hold`), or None."""
    hold = review_hold(core, alias)
    return hold.reason if hold else None


# end 077 Task 6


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
    ignore_busy: bool = False,  # orchestrator failover: it takes no run slot
    lent_runs: Collection[str] = (),  # P2c final fix (R13)
) -> Selection:
    """The account a new `provider` run should use, and why the others
    cannot. Per account, in order: operator-disabled, not usable, flagged
    login, cooling down, at max_runs, then fresh usage at or above
    `skip_percent`. Among the accounts that can run: the first `preferred`
    one (M3b persona order), else the least used (unknown usage is 0), ties
    by alias. Over-limit accounts run only when no other account can. An
    `exclude`d alias is skipped without a refusal row (Task 7).
    `ignore_busy` leaves max_runs out of the checks (the orchestrator takes
    no run slot). `lent_runs` are waiting parents lending their account to
    their own helper (R13): they are idle, so they are not counted."""
    now = core.clock()
    counts = {
        r["account"]: int(r["n"])
        for r in core.conn.execute(
            f"SELECT account, COUNT(*) AS n FROM runs WHERE status IN ({_ACTIVE})"
            " GROUP BY account"
        )
    }
    # P2c final fix (R13)
    for run_id in lent_runs:
        row = core.conn.execute(
            f"SELECT account FROM runs WHERE id = ? AND status IN ({_ACTIVE})",
            (run_id,),
        ).fetchone()
        if row is not None and counts.get(row["account"], 0) > 0:
            counts[row["account"]] -= 1
    # end P2c final fix
    refusals: list[Refusal] = []
    cool: list[tuple[str, int]] = []
    hot: dict[str, tuple[int, Refusal]] = {}
    for s in st.list_states(core):
        if s.provider != provider or s.alias in exclude:
            continue
        reason = _off_reason(core, s) or _wait_reason(
            s, 0 if ignore_busy else counts.get(s.alias, 0), now
        )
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


# fullaccess accounts
@dataclass(frozen=True)
class Choice:
    """`choose_account`'s answer: the runtime and its `selection` (alias None:
    wait; then `selection` is the first tier's, whose refusals say why),
    `relaxed`: picked with the `avoid`ed accounts allowed back, and `why`:
    the refusals of the tiers tried before it (why the persona's runtime and
    an independent account were not taken)."""

    runtime: str
    selection: Selection
    relaxed: bool = False
    why: tuple[Refusal, ...] = ()


def choose_account(
    core: Core,
    runtimes: Sequence[str],
    preferred: Sequence[str] = (),
    *,
    skip_percent: int = 90,
    exclude: Collection[str] = (),
    avoid: Collection[str] = (),
    lent_runs: Collection[str] = (),
) -> Choice:
    """`select_account` over fallback tiers: each of `runtimes` in order
    (the persona's first) with `avoid` left out (reviewer independence),
    then each again with `avoid` allowed (the builder's account; the run
    starts a fresh session there). The first tier with an account under the
    usage limit wins; when every tier's account is over it, the first tier
    that had one runs (usage is a preference). One runtime and no `avoid`:
    exactly `select_account`."""
    tiers = [(rt, False) for rt in runtimes]
    if avoid:
        tiers += [(rt, True) for rt in runtimes]
    first: Selection | None = None
    backup: Choice | None = None
    why: dict[str, Refusal] = {}
    for rt, relaxed in tiers:
        sel = select_account(
            core,
            rt,
            preferred,
            skip_percent=skip_percent,
            exclude={*exclude} if relaxed else {*exclude, *avoid},
            lent_runs=lent_runs,
        )
        if first is None:
            first = sel
        if sel.alias is None:
            why.update((r.alias, r) for r in sel.refusals if r.alias not in why)
            continue
        got = Choice(rt, sel, relaxed, tuple(why.values()))
        if not sel.over_limit:
            return got
        backup = backup or got
    if backup is not None:
        return backup
    assert first is not None, "choose_account needs a runtime"
    return Choice(runtimes[0], first, False, first.refusals)


# end fullaccess accounts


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


def waiting_note(
    core: Core,
    provider: str,
    *,
    skip_percent: int = 90,
    config_hint: str | None = None,
) -> str:
    """Why a task for `provider` that was asked to start now is queued
    instead (M3b final review P1): no usable account is capacity, not a
    refusal, so the caller is told it waits rather than retrying. M3c Task 5
    fixes: a waiting note ends with each account's refusal reason, and the
    whole note is at most NOTE_MAX characters.

    M3c final review: selection uses the operator's `usage_skip_percent`;
    when every account is switched off, the note gives each one's
    `account_status` label (as `account list` and the dashboard show it) and
    one runnable command: `account enable <alias>` for a disabled account,
    else the first account's own fix, with `--config` (`config_hint`)."""
    sel = select_account(core, provider, skip_percent=skip_percent)
    if not has_usable_account(core, provider):
        note = (
            f"queued: waiting for a usable account; every {provider} account is "
            "disabled, logged out or a flagged login"
        ) + _switched_off_help(core, provider, config_hint)
    elif sel.alias is None:
        note = (
            f"queued: waiting for a usable account; every {provider} account is "
            "cooling down or busy"
        )
    else:
        return "no free capacity; it starts when a slot frees"
    why = "; ".join(f"{r.alias}: {r.reason}" for r in sel.refusals)
    if why:
        note = f"{note}. Why: {why}"
    return note if len(note) <= NOTE_MAX else note[: NOTE_MAX - 3] + "..."


# M3c final review
def config_hint_of(config: Config) -> str | None:
    """The `--config` value fix lines carry (what app.build passes the API
    and the health monitor): the absolute config dir, None when built in
    code."""
    return os.path.abspath(config.config_dir) if config.config_dir else None


def _switched_off_help(core: Core, provider: str, config_hint: str | None) -> str:
    """` (claude-a: disabled, claude-b: login changed). fix one: `...`;
    `switchboard account list --config ...` shows every fix`. Rows left by
    an alias removed from accounts.yaml are left out (their fix would
    refuse the alias); they still show under "Why"."""
    now = core.clock()
    shown = [
        (s.alias, account_status(s, now, config_hint))
        for s in st.list_states(core)
        if s.provider == provider and not (not s.usable and _removed(core, s.alias))
    ]
    if not shown:
        return ""
    labels = ", ".join(f"{alias}: {status.label}" for alias, status in shown)
    fixes = [status.fix for _, status in shown if status.label == "disabled"]
    fixes += [status.fix for _, status in shown if status.fix]
    flag = f" --config {shlex.quote(config_hint)}" if config_hint else ""
    every = f"`switchboard account list{flag}` shows every fix"
    one = f"fix one: `{fixes[0]}`; " if fixes else ""
    return f" ({labels}). {one}{every}"


def _removed(core: Core, alias: str) -> bool:
    return st.last_unusable_reason(core, alias) == REMOVED


# end M3c final review


def has_global_slot(
    core: Core, max_concurrent: int, *, background: bool = False
) -> bool:
    """A run slot is free, and host memory allows a new start (016 salvage:
    red holds every start, yellow `background` work)."""
    if host_pressure.holds(core, background=background):
        return False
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
