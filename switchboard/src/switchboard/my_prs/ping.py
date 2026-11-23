"""090 Task 5: Ping, a Slack DM sent as the operator to the people he picks.

One DM per person: `conversations.open`, then `chat.postMessage` with the
operator's user token. Every send is a `pr_pings` row and a `my_prs.pinged`
event (ids, outcome and the Slack error code; never the token, never the
text). A ping to the same person on the same PR under 4 h old is refused with
`Recent` unless the request confirms; that check runs over all ids before any
Slack call. A Slack error is the person's result, nothing is retried.
"""

import asyncio
from datetime import datetime, timedelta

from switchboard.channels.slack import SlackApi, SlackError
from switchboard.core.service import Core
from switchboard.core.store import new_id
from switchboard.my_prs import people as slack_people
from switchboard.my_prs.models import PingIn, PingResult, PrRow
from switchboard.my_prs.people import Person

EVENT = "my_prs.pinged"
REPEAT = timedelta(hours=4)
_locks: dict[tuple[str, int], asyncio.Lock] = {}  # one ping at a time per PR


class Recent(Exception):
    """A ping to this person on this PR is under 4 h old: the 409 text."""


def age_text(age: timedelta) -> str:
    minutes = max(0, int(age.total_seconds() // 60))
    return f"{minutes} min" if minutes < 60 else f"{minutes // 60} h"


def _escape(text: str) -> str:
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def message(person: Person | None, row: PrRow, note: str | None) -> str:
    first = (person.first_name or person.display) if person else "there"
    link = f"<{row.url}|#{row.number} {_escape(row.title)}>"
    text = f"Hi {first}, could you review {link}?"
    return f"{text}\n{note}" if note and note.strip() else text


def last_ok(core: Core, repo: str, number: int, user_id: str) -> datetime | None:
    row = core.conn.execute(
        "SELECT at FROM pr_pings WHERE repo = ? AND number = ? AND slack_user_id = ?"
        " AND ok = 1 ORDER BY at DESC LIMIT 1",
        (repo, number, user_id),
    ).fetchone()
    return datetime.fromisoformat(row[0]) if row else None


def check_recent(
    core: Core, repo: str, number: int, ids: list[str], people: list[Person]
) -> None:
    names = {p.id: p.first_name or p.display for p in people}
    for uid in ids:
        at = last_ok(core, repo, number, uid)
        if at is not None and (age := core.clock() - at) < REPEAT:
            raise Recent(f"Pinged {names.get(uid, uid)} {age_text(age)} ago")


def _record(core: Core, repo: str, row: PrRow, uid: str, res: PingResult) -> None:
    with core.tx() as conn:
        conn.execute(
            "INSERT INTO pr_pings(id, repo, number, slack_user_id, at, ts, ok, error)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                new_id("ping"), repo, row.number, uid, core.now(), res.ts,
                int(res.ok), res.error,
            ),
        )  # fmt: skip
        core._event(
            "my_pr", f"{repo}#{row.number}", EVENT,
            number=row.number, slack_user_id=uid, ok=res.ok, error=res.error,
        )  # fmt: skip


async def _send(
    core: Core,
    api: SlackApi,
    row: PrRow,
    people: list[Person],
    body: PingIn,
    *,
    repo: str,
) -> list[PingResult]:
    ids = list(dict.fromkeys(body.slack_user_ids))
    if not body.confirm:
        check_recent(core, repo, row.number, ids, people)
    for login, uid in body.remember.items():
        slack_people.remember(core, login, uid)
    by_id = {p.id: p for p in people}
    out: list[PingResult] = []
    for uid in ids:
        try:
            opened = await api.call("conversations.open", users=uid)
            channel = (opened.get("channel") or {}).get("id")
            if not channel:
                raise SlackError("conversations.open: no channel", retryable=False)
            posted = await api.call(
                "chat.postMessage",
                channel=channel,
                text=message(by_id.get(uid), row, body.note),
            )
            res = PingResult(slack_user_id=uid, ok=True, ts=posted.get("ts"))
        except SlackError as exc:
            res = PingResult(slack_user_id=uid, ok=False, error=str(exc))
        _record(core, repo, row, uid, res)
        out.append(res)
    return out


async def send(
    core: Core,
    api: SlackApi,
    row: PrRow,
    people: list[Person],
    body: PingIn,
    *,
    repo: str,
) -> list[PingResult]:
    """One ping at a time per PR: a second request waits, then its repeat check
    sees the first one's rows (a double click is one DM and one 409)."""
    lock = _locks.setdefault((repo, row.number), asyncio.Lock())
    async with lock:
        return await _send(core, api, row, people, body, repo=repo)
