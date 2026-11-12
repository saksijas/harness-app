"""086 T7: an end-to-end monitor of the notification pipeline (spec §7).

The monitor reads the pipeline's own records (R45): `attention_items` (and
their `outcome`, migration 51), the pending questions, and the heartbeats
the Telegram channel writes in kv (`channels/telegram.py`: the last good
poll, the last good send, the start of the current run of failed sends and
its status class). The only synthetic traffic is the operator's "Send a
test" (`send_test`), which goes through the real gate and the real outbox.

The checks and their thresholds are fixed here, with no settings (R47):

- configured: no token or chat id: "Telegram is off" (info, never a failure;
  every Telegram check is skipped);
- reading: polls have failed for over READ_MAX (a run of failed polls
  began that long ago, and the last good poll is older); the words give the
  last good poll's age;
- sending: a run of failed sends began more than SEND_MAX ago and nothing was
  sent since;
- unsent: an interrupt decided live, open, never sent, older than UNSENT_MAX,
  whose task the operator is not watching (Telegram holds it while they do,
  and sends it when they leave the task);
- unrouted: a pending, operator-facing question older than UNROUTED_MAX with
  no attention item;
- rejected: an item `rejected` or `dropped` in the last REJECTED_WINDOW (warn);
- monitor: the `notify_watch` job has not run for MONITOR_MAX (R50).

`health` computes the status on read (the API's GET); the job (`run_job`,
every EVERY) records `notify.health_changed` on each change of the overall
status and posts one Telegram notice on a change to `fail`, only while the
sending check passes: a broken Telegram is never reported through Telegram
(R48). The dashboard banner is the channel that does not depend on it.
"""

from __future__ import annotations

import json
import logging
import weakref
from collections.abc import Callable
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta
from typing import Any, Literal

from switchboard import attention_store
from switchboard.attention import Event
from switchboard.attention_store import Presence
from switchboard.channels.render import operator_facing
from switchboard.core.service import Core
from switchboard.core.store import iso

log = logging.getLogger(__name__)

EVERY = timedelta(seconds=60)
JOB = "notify_watch"
READ_MAX = timedelta(minutes=3)
SEND_MAX = timedelta(minutes=2)
UNSENT_MAX = timedelta(minutes=10)
UNROUTED_MAX = timedelta(minutes=2)
REJECTED_WINDOW = timedelta(hours=24)
MONITOR_MAX = timedelta(minutes=5)
TEST_EVERY = timedelta(minutes=1)
NOTICE_EVERY = timedelta(hours=1)  # at most one fail notice an hour
NOTICE_AT_KEY = "notify.notice.last_at"
TEST_WAIT = timedelta(seconds=60)  # "Not sent after 60 s"

STATE_KEY = "notify.health"  # {status, checks: {id: [status, since]}}
LAST_TEST_KEY = "notify.test.last"  # the item id of the last test
TEST_KIND = "notify.test"
TEST_TEXT = "Switchboard test: notifications reach you."
NOTICE_TEXT = (
    "Switchboard: notifications are not going out: {words}. Check them: {link}"
)
POLL_OK_KEY = "notify.telegram.poll_ok_at"
POLL_ERROR_AT_KEY = "notify.telegram.poll_error_at"
SEND_OK_KEY = "notify.telegram.send_ok_at"
SEND_ERROR_AT_KEY = "notify.telegram.send_error_at"
SEND_ERROR_KEY = "notify.telegram.send_error"

Status = Literal["ok", "info", "warn", "fail"]


@dataclass(frozen=True)
class Check:
    id: str
    status: Status
    words: str
    since: str | None = None


@dataclass(frozen=True)
class LastTest:
    item_id: str
    at: str
    sent_at: str | None
    seconds: float | None  # from the request to Telegram's answer
    outcome: str | None
    late: bool  # not sent after TEST_WAIT


@dataclass(frozen=True)
class Health:
    status: Literal["ok", "warn", "fail"]
    checks: list[Check]
    last_test: LastTest | None
    job_last_run: str | None

    def first_failing(self) -> Check | None:
        return next((c for c in self.checks if c.status == "fail"), None)

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


# A failure stamped at the same instant as a good beat came after it: a good
# beat that ends a run of failures is always written (the channel's
# `_poll_failing` / `_send_failing`), at a later time on a moving clock.


def _dt(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        return None


def _minutes(delta: timedelta) -> int:
    return max(0, int(delta.total_seconds() // 60))


def _plural(n: int, one: str, many: str) -> str:
    return f"{n} {one if n == 1 else many}"


# --- the checks -----------------------------------------------------------------


def _reading(
    core: Core, now: datetime, alive: Callable[[], bool] | None = None
) -> Check:
    """Polls have failed for over READ_MAX: a run of failed polls began that
    long ago and no poll went through since. (A hung poll is a failed one:
    the client's read timeout ends it.)"""
    if alive is not None and not alive():
        words = "Telegram replies are not being read (the reader stopped)"
        return Check("reading", "fail", words)
    at = _dt(core.get_kv(POLL_OK_KEY))
    err = _dt(core.get_kv(POLL_ERROR_AT_KEY))
    failing = err is not None and (at is None or err >= at)
    if failing and err is not None and now - err > READ_MAX:
        if at is None:
            words = "Telegram replies are not being read (never read)"
        else:
            n = _minutes(now - at)
            words = f"Telegram replies are not being read (last read {n} min ago)"
        return Check("reading", "fail", words)
    return Check("reading", "ok", "Telegram replies are being read")


def _sending(core: Core, now: datetime) -> Check:
    ok = _dt(core.get_kv(SEND_OK_KEY))
    err = _dt(core.get_kv(SEND_ERROR_AT_KEY))
    failing = err is not None and (ok is None or err >= ok)
    if failing and err is not None and now - err > SEND_MAX:
        cls = core.get_kv(SEND_ERROR_KEY) or "error"
        return Check("sending", "fail", f"Telegram sends are failing ({cls})")
    return Check("sending", "ok", "Telegram sends go out")


def _unsent(core: Core, presence: Presence, now: datetime) -> Check:
    items = attention_store.unsent_older_than(core, now - UNSENT_MAX)
    # held while the operator watches the task: sent when they leave it
    stuck = [
        i for i in items if not (i.task_id is not None and presence.focused(i.task_id))
    ]
    if stuck:
        n = len(stuck)
        return Check(
            "unsent", "fail",
            f"{_plural(n, 'notification', 'notifications')} not sent for over 10 min",
        )  # fmt: skip
    return Check("unsent", "ok", "Nothing is waiting to be sent")


def _unrouted(core: Core, now: datetime) -> Check:
    cutoff = now - UNROUTED_MAX
    n = 0
    for q in core.all_pending_questions():
        made = _dt(q.created_at)
        if made is None or made >= cutoff or not operator_facing(q):
            continue
        if attention_store.item_for_key(core, attention_store.question_key(q)) is None:
            n += 1
    if n:
        return Check(
            "unrouted", "fail",
            f"{_plural(n, 'question', 'questions')} never reached the notifier",
        )  # fmt: skip
    return Check("unrouted", "ok", "Every question reached the notifier")


def _rejected(core: Core, now: datetime) -> Check:
    row = core.conn.execute(
        "SELECT COUNT(*) AS n, SUM(outcome = 'dropped') AS dropped"
        " FROM attention_items WHERE created_at >= ?"
        " AND outcome IN ('rejected', 'dropped')",
        (iso(now - REJECTED_WINDOW),),
    ).fetchone()
    n, dropped = int(row["n"]), int(row["dropped"] or 0)
    if n:
        words = f"Telegram refused {_plural(n, 'message', 'messages')} today"
        if dropped:
            words += f" ({dropped} dropped, re-sent at the next restart)"
        return Check("rejected", "warn", words)
    return Check("rejected", "ok", "Telegram refused nothing today")


def _monitor(
    job_last_run: str | None, now: datetime, started: datetime | None
) -> Check:
    """The job ran within MONITOR_MAX, counted from the later of its last run
    and this daemon's start (a restart or a sleep is no stopped monitor).
    Never run: it runs at the daemon's first tick; nothing to judge yet."""
    at = _dt(job_last_run)
    if at is not None and started is not None:
        at = max(at, started)
    if at is not None and now - at > MONITOR_MAX:
        return Check("monitor", "fail", "The notification monitor is not running")
    return Check("monitor", "ok", "The notification monitor is running")


def last_test(core: Core, now: datetime) -> LastTest | None:
    item_id = core.get_kv(LAST_TEST_KEY)
    if not item_id:
        return None
    row = core.conn.execute(
        "SELECT created_at, sent_at, outcome FROM attention_items WHERE id = ?",
        (item_id,),
    ).fetchone()
    if row is None:
        return None
    made, sent = _dt(row["created_at"]), _dt(row["sent_at"])
    seconds = round((sent - made).total_seconds(), 1) if made and sent else None
    late = sent is None and made is not None and now - made > TEST_WAIT
    return LastTest(
        item_id, row["created_at"], row["sent_at"], seconds, row["outcome"], late
    )


def _since(core: Core, checks: list[Check], now: datetime) -> list[Check]:
    """Each check's `since`: when the job last saw it change to this status
    (now when the job has not seen this status yet)."""
    state = _state(core)
    seen = state.get("checks", {}) if isinstance(state, dict) else {}
    out = []
    for c in checks:
        prev = seen.get(c.id)
        since = prev[1] if isinstance(prev, list) and prev[0] == c.status else iso(now)
        out.append(Check(c.id, c.status, c.words, since))
    return out


# The daemon's start and its Telegram reader (app.py binds them), per Core
_STARTED: weakref.WeakKeyDictionary[Core, datetime] = weakref.WeakKeyDictionary()
_READER: weakref.WeakKeyDictionary[Core, Callable[[], bool]] = (
    weakref.WeakKeyDictionary()
)


def mark_started(core: Core, at: datetime) -> None:
    _STARTED[core] = at


def bind_reader(core: Core, alive: Callable[[], bool]) -> None:
    """`alive()`: the channel's poll task has not ended."""
    _READER[core] = alive


def health(
    core: Core,
    presence: Presence,
    now: datetime,
    *,
    configured: bool,
    in_job: bool = False,
) -> Health:
    """The checks now. `configured`: the daemon has a Telegram token and chat
    id (`RunManager.telegram_configured`). `in_job`: the monitor job itself
    asks, so the monitor is running by definition (its `last_run` is stamped
    only after its body)."""
    job_last_run = core.get_kv(f"jobs.{JOB}.last_run")
    checks: list[Check]
    if not configured:
        checks = [Check("configured", "info", "Telegram is off")]
    else:
        checks = [
            Check("configured", "ok", "Telegram is on"),
            _reading(core, now, _READER.get(core)),
            _sending(core, now),
            _unsent(core, presence, now),
            _unrouted(core, now),
            _rejected(core, now),
        ]
    checks.append(
        Check("monitor", "ok", "The notification monitor is running")
        if in_job
        else _monitor(job_last_run, now, _STARTED.get(core))
    )
    statuses = {c.status for c in checks}
    overall: Literal["ok", "warn", "fail"] = (
        "fail" if "fail" in statuses else "warn" if "warn" in statuses else "ok"
    )
    return Health(
        overall,
        _since(core, checks, now),
        last_test(core, now) if configured else None,
        job_last_run,
    )


# --- the job ---------------------------------------------------------------------


def _state(core: Core) -> dict[str, Any]:
    raw = core.get_kv(STATE_KEY)
    if not raw:
        return {}
    try:
        got = json.loads(raw)
    except ValueError:
        return {}
    return got if isinstance(got, dict) else {}


def run_job(
    core: Core,
    now: datetime,
    *,
    presence: Presence,
    configured: bool,
    base_url: str,
    post: Callable[[str], None] | None = None,
) -> Health | None:
    """One pass: record a change of the overall status (`notify.health_changed`)
    and, on a change to `fail` while sends still go out, post one Telegram
    notice (`post(text)`; the daemon's notice path). The body is wrapped
    (R50): a failure is logged and recorded (`notify.watch_failed`), and the
    job's `last_run` still moves; a job that stops running is the `monitor`
    check's `fail`."""
    try:
        return _run(core, now, presence, configured, base_url, post)
    except Exception as exc:
        log.exception("the notification monitor failed")
        try:
            core.record_event(
                "notify", "telegram", "notify.watch_failed",
                error=type(exc).__name__,
            )  # fmt: skip
        except Exception:
            log.exception("could not record the notification monitor's failure")
        return None


def _run(
    core: Core,
    now: datetime,
    presence: Presence,
    configured: bool,
    base_url: str,
    post: Callable[[str], None] | None,
) -> Health:
    h = health(core, presence, now, configured=configured, in_job=True)
    before = _state(core).get("status")
    # the first pass ever is no change unless it already finds a problem
    if before != h.status and not (before is None and h.status == "ok"):
        failing = [c.id for c in h.checks if c.status == "fail"]
        core.record_event(
            "notify", "telegram", "notify.health_changed",
            before=before, status=h.status, failing=failing,
        )  # fmt: skip
        first = h.first_failing()
        sending = next((c for c in h.checks if c.id == "sending"), None)
        if (
            h.status == "fail"
            and before != "fail"
            and configured
            and post is not None
            and first is not None
            and (sending is None or sending.status != "fail")
            and not _noticed_within(core, now)
        ):
            link = f"{base_url.rstrip('/')}/app/settings/integrations"
            try:
                core.set_kv(NOTICE_AT_KEY, iso(now))
                post(NOTICE_TEXT.format(words=first.words, link=link))
            except Exception:
                log.exception("could not post the notification monitor's notice")
    core.set_kv(
        STATE_KEY,
        json.dumps(
            {
                "status": h.status,
                "checks": {c.id: [c.status, c.since] for c in h.checks},
            },
            sort_keys=True,
        ),
    )
    return h


def _noticed_within(core: Core, now: datetime) -> bool:
    """A fail notice went out less than NOTICE_EVERY ago (one an hour)."""
    at = _dt(core.get_kv(NOTICE_AT_KEY))
    return at is not None and now - at < NOTICE_EVERY


# --- "Send a test" ---------------------------------------------------------------


class TooSoon(Exception):
    pass


def send_test(core: Core) -> str:
    """Record a task-less `notify.test` interrupt with its `core_to_user`
    message, through `attention_store.record_tx`, and hand it to the notice
    path (`prwatch.notices.post`): the real gate and the real outbox. At most
    one per TEST_EVERY (TooSoon). Returns the item id."""
    from switchboard.prwatch import notices

    now = core.clock()
    with core.tx():
        prev = core.get_kv(LAST_TEST_KEY)
        if prev:
            row = core.conn.execute(
                "SELECT created_at FROM attention_items WHERE id = ?", (prev,)
            ).fetchone()
            made = _dt(row["created_at"]) if row else None
            if made is not None and now - made < TEST_EVERY:
                raise TooSoon()
        channel = "telegram" if notices.bound(core) else "web"
        message_id = core._record_message_tx(
            "core_to_user", channel, TEST_TEXT, kind="notice"
        )
        item = attention_store.record_tx(
            core,
            Event(TEST_KIND, f"notify_test:{message_id}", None, now),
            message_id=message_id,
        )
        core.set_kv_tx(LAST_TEST_KEY, item.id)
    notices.post(core, message_id)
    return item.id
