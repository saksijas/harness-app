"""One Slack ping per reviewer when a native PR is ready (091 Task 8; spec
2026-11-25-091 §9.1).

The My PRs ping (090: `my_prs/ping.py`) does the sending: a DM as the
operator, a `pr_pings` row per send. This caller adds its own rule, one ping
per reviewer per PR, ever: any earlier ok `pr_pings` row for (repo, number,
Slack user) ends it (the My PRs page's 4-hour repeat window is not used).
Nothing is retried and nothing asks: no token, missing scopes, no Slack match
for a login or a Slack failure is `native.ping_skipped` with a reason.

Triggers: `native/prs.record` for a PR recorded ready, and `on_watch_pass`
(the PR watcher's pass) for a recorded draft that is no longer one.
"""

import asyncio
import contextlib
import dataclasses
import logging
import weakref
from typing import Any

from switchboard.core.service import Core

log = logging.getLogger(__name__)

PINGED = "native.pinged"
SKIPPED = "native.ping_skipped"
_MANAGERS: "weakref.WeakKeyDictionary[Core, weakref.ReferenceType[Any]]" = (
    weakref.WeakKeyDictionary()
)
_locks: dict[tuple[str, int], asyncio.Lock] = {}  # one PR's pings at a time


def bind(manager: Any) -> None:
    """The daemon's RunManager for its core (what the watch pass uses)."""
    _MANAGERS[manager.core] = weakref.ref(manager)


def _skip(core: Core, task_id: str, login: str, reason: str) -> None:
    core.record_event("task", task_id, SKIPPED, login=login, reason=reason)


def _already(core: Core, repo: str, number: int, uid: str) -> bool:
    return (
        core.conn.execute(
            "SELECT 1 FROM pr_pings WHERE repo = ? AND number = ?"
            " AND slack_user_id = ? AND ok = 1 LIMIT 1",
            (repo, number, uid),
        ).fetchone()
        is not None
    )


async def on_pr_ready(manager: Any, pr: Any) -> list[str]:
    """DM each reviewer of `pr`'s task once; the logins pinged."""
    from switchboard.native import store

    core, config = manager.core, manager.config
    if not config.settings.native.ping_reviewers:
        return []
    native = store.for_task(core, pr.task_id)
    if native is None or not native.reviewers:
        return []
    task = core.get_task(pr.task_id)
    lock = _locks.setdefault((task.repo, pr.number), asyncio.Lock())
    async with lock:
        return await _ping(manager, pr, task, native.reviewers)


async def _ping(
    manager: Any, pr: Any, task: Any, reviewers: tuple[str, ...]
) -> list[str]:
    from switchboard.channels.slack import HttpxSlackTransport, SlackApi
    from switchboard.core import crew_platform_keys
    from switchboard.core.github import github_auth
    from switchboard.my_prs import people as slack_people
    from switchboard.my_prs import ping as my_ping
    from switchboard.my_prs.models import PingIn, PrRow
    from switchboard.prwatch import gh_reads

    core, config = manager.core, manager.config

    def skip_all(reason: str) -> list[str]:
        for login in reviewers:
            _skip(core, pr.task_id, login, reason)
        return []

    token = crew_platform_keys.resolve(config.settings.crew_platform).values.get(
        "SLACK_USER_TOKEN"
    )
    if not token:
        return skip_all("no_slack_token")
    transport = getattr(manager, "slack_transport", None) or HttpxSlackTransport()
    try:
        have = await slack_people.scopes(token, transport)
        if not have.ok:
            return skip_all("missing_scopes")
        directory = await slack_people.directory(SlackApi(token, transport))
    except Exception as exc:  # a Slack read of any kind is a skip, not a crash
        log.warning("native review ping: Slack not readable (%s)", type(exc).__name__)
        return skip_all("slack_error")
    api = SlackApi(token, transport)
    auth = github_auth(config)
    title = pr.title or task.title
    row = PrRow(
        number=pr.number, title=title, url=pr.url, draft=False,
        head=task.branch or "", base="", head_sha="", bucket="review_needed",
        kind="docs" if pr.role == "plan" else "code", review="review_needed",
        ci="not_run", merge="mergeable", requested=list(reviewers), changes_by=[],
    )  # fmt: skip
    done: list[str] = []
    for login in reviewers:
        email = None
        if auth is not None and not slack_people.saved(core, login):
            with contextlib.suppress(OSError):
                email = await slack_people.gh_email(auth, login, gh_reads.run_cmd)
        person = slack_people.match(core, login, directory, email)
        if person is None:
            _skip(core, pr.task_id, login, "no_slack_match")
            continue
        if _already(core, task.repo, pr.number, person.id):
            _skip(core, pr.task_id, login, "already_pinged")
            continue
        # a PR title is anyone's text: no live Slack markup in the note
        note = my_ping._escape(title)
        body = PingIn(slack_user_ids=[person.id], note=note, confirm=True)
        try:
            [res] = await my_ping.send(core, api, row, directory, body, repo=task.repo)
        except Exception as exc:  # a Slack failure is the reviewer's skip
            log.exception("native review ping of %s failed", login)
            _skip(core, pr.task_id, login, f"slack_error: {type(exc).__name__}")
            continue
        if res.ok:
            core.record_event("task", pr.task_id, PINGED, login=login, number=pr.number)
            done.append(login)
        else:
            _skip(core, pr.task_id, login, f"slack_error: {res.error}"[:200])
    return done


async def on_watch_pass(core: Core, w: Any, pr: Any) -> None:
    """The watcher read `pr` (a `PrState`) of watch `w`: a recorded draft
    that is no longer one is ready, once; its reviewers are pinged."""
    from switchboard.native import store

    row = store.pr_for(core, w.slug, w.number)
    if row is None or not row.draft or pr.is_draft:
        return
    with core.tx():
        store.set_draft_tx(core, row.slug, row.number, False)
    ref = _MANAGERS.get(core)
    manager = ref() if ref is not None else None
    if manager is None:
        _skip(core, row.task_id, "*", "no_manager")
        return
    await on_pr_ready(manager, dataclasses.replace(row, draft=False))


async def ping_safely(manager: Any, pr: Any) -> None:
    """`on_pr_ready` for a background task: it never raises."""
    try:
        await on_pr_ready(manager, pr)
    except Exception:
        log.exception("native review ping of PR %s failed", pr.url)
