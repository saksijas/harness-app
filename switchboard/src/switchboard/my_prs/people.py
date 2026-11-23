"""090 Task 4: the Slack people directory and the GitHub-login to Slack map.

The directory is `users.list` (all pages, bots and deleted users left out). The
token's scopes are the `x-oauth-scopes` header of `auth.test`; Ping is off
unless all of `REQUIRED_SCOPES` are there. A GitHub login maps to a Slack
person by a saved pick first (`slack_people`), then by an exact email match
against the GitHub user's public email. The token is never returned or logged.
"""

import os
from typing import Any

from pydantic import BaseModel, Field

from switchboard.channels.slack import SlackApi, SlackTransport
from switchboard.core.github import GH_BASE_ENVS, GitHubAuth, Runner
from switchboard.core.service import Core
from switchboard.core.store import iso

REQUIRED_SCOPES = ("im:write", "users:read", "users:read.email")
TIMEOUT_SECONDS = 30.0
PAGES_MAX = 50  # 200 a page: 10 000 people is more than a workspace has


class Person(BaseModel):
    id: str
    name: str
    display: str
    email: str | None = None
    first_name: str


class Scopes(BaseModel):
    ok: bool
    missing: list[str] = Field(default_factory=list)


def _person(m: dict[str, Any]) -> Person | None:
    if not isinstance(m.get("id"), str) or m.get("deleted") or m.get("is_bot"):
        return None
    if m.get("id") == "USLACKBOT":
        return None
    profile = m.get("profile") if isinstance(m.get("profile"), dict) else {}
    name = str(m.get("name") or "")
    real = str(m.get("real_name") or profile.get("real_name") or "")
    display = str(profile.get("display_name") or real or name)
    email = profile.get("email")
    first = (
        str(profile.get("first_name") or "") or (real or display or name).split(" ")[0]
    )
    return Person(
        id=m["id"],
        name=name,
        display=display,
        email=email if isinstance(email, str) and email else None,
        first_name=first,
    )


async def directory(api: SlackApi) -> list[Person]:
    """Everyone in the workspace who is a person, all pages."""
    out: list[Person] = []
    cursor: str | None = None
    for _page in range(PAGES_MAX):
        payload: dict[str, Any] = {"limit": 200}
        if cursor:
            payload["cursor"] = cursor
        data = await api.call("users.list", **payload)
        for m in data.get("members") or []:
            if isinstance(m, dict) and (p := _person(m)) is not None:
                out.append(p)
        cursor = (data.get("response_metadata") or {}).get("next_cursor") or None
        if not cursor:
            break
    return out


async def scopes(token: str | None, transport: SlackTransport) -> Scopes:
    """The scopes the token has, from `auth.test`'s `x-oauth-scopes`. No token,
    an `ok: false` reply (invalid_auth) or a transport that cannot return
    headers: none are known, so all are missing. A failed call (a blip)
    raises SlackError: the caller keeps its last good value."""
    everything = Scopes(ok=False, missing=list(REQUIRED_SCOPES))
    call = getattr(transport, "call_with_headers", None)
    if not token or call is None:
        return everything
    data, headers = await call("auth.test", token, {})  # SlackError: a blip, raised
    if not data.get("ok"):
        return everything
    have = {s.strip() for s in (headers.get("x-oauth-scopes") or "").split(",")}
    missing = [s for s in REQUIRED_SCOPES if s not in have]
    return Scopes(ok=not missing, missing=missing)


def saved(core: Core, login: str) -> str | None:
    row = core.conn.execute(
        "SELECT slack_user_id FROM slack_people WHERE github_login = ?", (login,)
    ).fetchone()
    return row[0] if row else None


def match(
    core: Core, login: str, directory: list[Person], gh_email: str | None
) -> Person | None:
    """The saved pick (while that person is still in the directory), then an
    exact email match (case-insensitive), then none."""
    by_id = {p.id: p for p in directory}
    if (sid := saved(core, login)) is not None and sid in by_id:
        return by_id[sid]
    if gh_email:
        want = gh_email.strip().lower()
        for p in directory:
            if p.email and p.email.strip().lower() == want:
                return p
    return None


def remember(core: Core, login: str, slack_user_id: str) -> None:
    with core.tx() as conn:
        conn.execute(
            "INSERT INTO slack_people(github_login, slack_user_id, set_at)"
            " VALUES (?, ?, ?) ON CONFLICT(github_login) DO UPDATE SET"
            " slack_user_id = excluded.slack_user_id, set_at = excluded.set_at",
            (login, slack_user_id, iso(core.clock())),
        )


async def gh_email(auth: GitHubAuth, login: str, runner: Runner) -> str | None:
    """The user's public email on GitHub, None when it has none or gh failed
    (a failure is not remembered by the caller)."""
    base = {k: os.environ[k] for k in GH_BASE_ENVS if k in os.environ}
    args = ["api", f"users/{login}", "--jq", ".email"]
    res = await runner([auth.gh, *args], auth.env(base), TIMEOUT_SECONDS)
    if res.timed_out or res.code != 0:
        raise OSError("gh could not read the user")
    text = res.out.strip()
    return None if text in ("", "null") else text
