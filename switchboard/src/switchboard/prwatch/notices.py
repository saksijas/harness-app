"""One operator notice per watch condition (P2 Task 3).

`pr_watch_notices(watch_id, key)` is the dedupe: a notice is recorded only
when its row is new, in the same transaction as the row, and posted after
the commit. A restart, a re-poll or a second caller never sends a condition
twice. The message is a `core_to_user` row of kind `notice` (Telegram when
the daemon has a poster, else the web messages), like `send_notice`.

Delivery is at most once: the post is queued in memory after the commit, so
a daemon that stops before Telegram takes it loses that send. The row stays
in the web messages; `resend_undelivered` re-sends it at the next start only
when it is newer than the newest stamped Telegram row of its direction, and
then without its buttons.

Notice text is Core's own: `agent_title`, numbers, short SHAs and check
names. Comment and review bodies never reach a notice (M4L ruling D2).
"""

import logging
import weakref
from collections.abc import Callable, Sequence
from datetime import datetime

from switchboard.core.service import Core
from switchboard.core.store import iso

log = logging.getLogger(__name__)

Button = tuple[str, str]  # (label, callback data)
Poster = Callable[[str, list[Button]], None]  # (message id, buttons)

_POSTERS: "weakref.WeakKeyDictionary[Core, Poster]" = weakref.WeakKeyDictionary()


def bind_poster(core: Core, poster: Poster | None) -> None:
    """The daemon's way to send a recorded row (None: web only)."""
    if poster is None:
        _POSTERS.pop(core, None)
    else:
        _POSTERS[core] = poster


def notify_once_tx(
    core: Core, watch_id: str, key: str, text: str, *, now: datetime
) -> str | None:
    """Inside `core.tx()`: claim (watch_id, key) and record the notice row.
    Returns the message id to post after the commit, or None when this
    condition was already notified."""
    if not core.conn.in_transaction:
        raise AssertionError("notify_once_tx needs core.tx()")
    cur = core.conn.execute(
        "INSERT OR IGNORE INTO pr_watch_notices (watch_id, key, at) VALUES (?, ?, ?)",
        (watch_id, key, iso(now)),
    )
    if cur.rowcount == 0:
        return None
    channel = "telegram" if core in _POSTERS else "web"
    message_id = core._record_message_tx("core_to_user", channel, text, kind="notice")
    core.conn.execute(
        "UPDATE pr_watch_notices SET message_id = ? WHERE watch_id = ? AND key = ?",
        (message_id, watch_id, key),
    )
    return message_id


# P2b Task 6
def record_notice_tx(core: Core, text: str) -> str:
    """Inside `core.tx()`: record one operator notice row (`core_to_user`,
    kind `notice`, on Telegram when the daemon has a poster, else the web)
    and return its id; the caller dedupes and `post`s it after the commit."""
    if not core.conn.in_transaction:
        raise AssertionError("record_notice_tx needs core.tx()")
    channel = "telegram" if core in _POSTERS else "web"
    return core._record_message_tx("core_to_user", channel, text, kind="notice")


# end P2b Task 6


def post(core: Core, message_id: str | None, buttons: Sequence[Button] = ()) -> None:
    """After the commit: hand a recorded notice to the channel. Never raises."""
    poster = _POSTERS.get(core)
    if message_id is None or poster is None:
        return
    try:
        # P2 Task 4: a notice posted without buttons gets its condition's own
        # (comments, checks_failed); the others pass theirs.
        if not buttons:
            buttons = _default_buttons(core, message_id)
        # end P2 Task 4
        poster(message_id, list(buttons))
    except Exception:
        log.exception("posting the PR watch notice %s failed", message_id)


def notify_once(
    core: Core,
    watch_id: str,
    key: str,
    text: str,
    *,
    buttons: Sequence[Button] = (),
) -> bool:
    """Record and send `text` once per (watch, condition key). True when it
    was new (and so sent)."""
    with core.tx():
        message_id = notify_once_tx(core, watch_id, key, text, now=core.clock())
    post(core, message_id, buttons)
    return message_id is not None


# P2 Task 4
def _default_buttons(core: Core, message_id: str) -> list[Button]:
    row = core.conn.execute(
        "SELECT watch_id, key FROM pr_watch_notices WHERE message_id = ?",
        (message_id,),
    ).fetchone()
    if row is None:
        return []
    from switchboard.prwatch import actions

    return actions.notice_buttons(core, row["watch_id"], row["key"])


# end P2 Task 4
