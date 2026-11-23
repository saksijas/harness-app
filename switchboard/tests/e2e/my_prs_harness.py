"""The 090 My PRs end-to-end harness.

`MyPrsWorld` is `ComposeWorld` with `my_prs.repo: app` (or off), and the fake
gh answering the GraphQL PR search from `my_prs` in its state. Later 090 tasks
add the Slack transport stub and the Run helpers in fenced blocks.

Ways this harness could make a scenario lie, written down before the code:
1. the search node differs from what GitHub returns (`search_node` writes
   exactly the shape the query asks for; a field the query never asks for is
   not in it);
2. a read is counted by the world and not by the fake gh (the count is the
   fake's own `my_prs_calls`);
3. the world refreshes by itself (the snapshot is filled only by `refresh`,
   which waits for the fetch the daemon runs).
"""

from pathlib import Path
from typing import Any

from tests.e2e.compose_harness import ComposeWorld


def search_node(
    number: int,
    *,
    title: str | None = None,
    draft: bool = False,
    head: str | None = None,
    base: str = "main",
    decision: str | None = None,
    reviews: dict[str, str] | None = None,
    requested: list[str] | None = None,
    ci: str | None = None,
    merge: str = "CLEAN",
    mergeable: str = "MERGEABLE",
    paths: list[str] | None = None,
    sha: str | None = None,  # 090 Task 3: the head a real PR has
    submitted: str = "2026-11-23T09:00:00Z",  # 090 final fix: the reviews' time
) -> dict[str, Any]:
    """One PR as GraphQL's `search` returns it. `reviews` is login -> state; a
    login ending in `[bot]` is a Bot author, any other a User."""
    return {
        "number": number,
        "title": title or f"PR {number}",
        "url": f"https://github.com/octo/app/pull/{number}",
        "isDraft": draft,
        "headRefName": head or f"feature/{number}",
        "baseRefName": base,
        "headRefOid": sha or f"{number:040x}",
        "reviewDecision": decision,
        "mergeable": mergeable,
        "mergeStateStatus": merge,
        "latestReviews": {
            "nodes": [
                {
                    # 090 final fix: the author's type, as the query asks
                    "author": {
                        "__typename": "Bot" if who.endswith("[bot]") else "User",
                        "login": who,
                    },
                    "state": state,
                    "submittedAt": submitted,
                }
                for who, state in (reviews or {}).items()
            ]
        },
        "reviewRequests": {
            "nodes": [{"requestedReviewer": {"login": who}} for who in requested or []]
        },
        "commits": {
            "nodes": [
                {"commit": {"statusCheckRollup": None if ci is None else {"state": ci}}}
            ]
        },
        "files": {"nodes": [{"path": p} for p in paths or ["app/login.py"]]},
    }


class MyPrsWorld(ComposeWorld):
    def __init__(
        self,
        tmp_path: Path,
        monkeypatch: Any,
        *,
        repo: str | None = "app",
        **kw: Any,
    ) -> None:
        super().__init__(tmp_path, monkeypatch, **kw)
        if repo is not None:
            self.edit_settings(my_prs={"repo": repo})

    # --- the fake gh's search ----------------------------------------------------

    def set_search(self, *nodes: dict[str, Any]) -> None:
        self.set_gh(my_prs=list(nodes))

    def search_calls(self) -> list[dict[str, Any]]:
        return list(self.gh_state().get("my_prs_calls", []))

    # --- the page ----------------------------------------------------------------

    @property
    def snap(self) -> Any:
        return self.app.state.snapshots["my_prs"]

    def get(self, status: int = 200) -> Any:
        r = self.api("GET", "/api/my-prs")
        assert r.status_code == status, f"{r.status_code}: {r.text}"
        return r.json()

    def refresh(self) -> dict:
        """The first fill (a first read starts it, as the page does), waited
        for: exactly one fetch. The page."""
        self.get()
        self.call(self.snap.settled)
        assert self.snap.last_error is None, self.snap.last_error
        out = self.get()
        assert (out["refreshing"], out["as_of"] is not None) == (False, True)
        return out


# 090 Task 3: Run, the re-request, the fake gh's PR reads and requested_reviewers
from switchboard.compose import records as compose_records  # noqa: E402
from tests.e2e.m4_harness import ARTIFACTS, SLUG, git  # noqa: E402


def open_pr(w: Any, head: str = "feature/login") -> Any:
    """A PR on the remote the New task form can read (as test_pr_form_continue)."""
    pr = w.gh_open_pr(head=head)
    git("update-ref", f"refs/pull/{pr.number}/head", pr.sha, cwd=w.bare)
    return pr


def changes_requested(pr: Any, **kw: Any) -> dict[str, Any]:
    kw.setdefault("reviews", {"ana": "CHANGES_REQUESTED", "bo": "CHANGES_REQUESTED"})
    return search_node(
        pr.number, head=pr.head, sha=pr.sha, decision="CHANGES_REQUESTED",
        title="Login by a person", **kw,
    )  # fmt: skip


def set_pull(w: Any, number: int, *, state: str = "open", head: str) -> None:
    pulls = dict(w.gh_state().get("my_prs_pulls") or {})
    pulls[f"{SLUG}#{number}"] = {"state": state, "head": head}
    w.set_gh(my_prs_pulls=pulls)


def posts(w: Any) -> list[dict]:
    return list(w.gh_state().get("my_prs_posts", []))


def finish(w: Any, task_id: str, outcome: str = "pr") -> None:
    """The task ended with `outcome` (what the compose finish path writes: `pr`,
    or `cancelled` for a Stop, the cap's Stop included)."""

    def go() -> None:
        with w.core.tx():
            compose_records.update_tx(w.core, task_id, finished_outcome=outcome)

    w.call(go)


# 090 final fix: the settle is the daemon's own job, not part of the fetch
def settle_job(w: Any) -> None:
    """One round of the daemon's jobs (what `jobs_forever` runs every 5 min),
    waited for. It reads no page."""
    w.call(w.app.state.snapshots.run_jobs)


def refresh_again(w: Any) -> dict:
    """One settle round, then one more snapshot fetch, waited for."""
    settle_job(w)
    assert w.call(w.snap.refresh) is True, w.snap.last_error
    return w.get()


# end 090 final fix


def section(w: Any, name: str, file: str = "my_prs_run") -> None:
    """One section of a shared artifact (my_prs_run unless told)."""
    import json
    import os

    path = ARTIFACTS / f"{file}.e2e.json"
    mine = json.loads(json.dumps(w.transcript.steps, sort_keys=True))
    data = json.loads(path.read_text()) if path.exists() else {}
    if os.environ.get("SWITCHBOARD_UPDATE_ARTIFACTS") == "1":
        data[name] = mine
        path.write_text(json.dumps(data, sort_keys=True, indent=2) + "\n")
    assert name in data, f"no {name}: run with SWITCHBOARD_UPDATE_ARTIFACTS=1"
    assert data[name] == mine, f"{name} differs from the committed artifact"


# end 090 Task 3


# 090 Task 4: the fake Slack transport and the people snapshot
class FakeSlack:
    """`users.list` (cursor pages of raw members) and `auth.test` (the scopes
    in an `x-oauth-scopes` header). The token it was called with is kept as
    a fact (`tokens`), never in an artifact."""

    def __init__(self, pages: list[list[dict[str, Any]]], scopes: str) -> None:
        self.pages, self.scopes = pages, scopes
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.tokens: set[str] = set()
        self.fail_auth = False  # auth.test fails like a dropped connection
        self.missing_users: set[str] = set()  # 090 Task 5: conversations.open fails
        self.posted: list[dict[str, Any]] = []  # 090 Task 5: chat.postMessage payloads
        self.ts = 0  # 090 Task 5
        self.delay = 0.0  # 090 Task 5 fix 1: chat.postMessage yields this long

    async def call(self, method: str, token: str, payload: Any) -> dict[str, Any]:
        return (await self.call_with_headers(method, token, payload))[0]

    async def call_with_headers(
        self, method: str, token: str, payload: Any
    ) -> tuple[dict[str, Any], dict[str, str]]:
        self.calls.append((method, dict(payload)))
        self.tokens.add(token)
        if method == "auth.test":
            if self.fail_auth:
                from switchboard.channels.slack import SlackError

                raise SlackError("auth.test: ConnectError", retryable=True)
            return {"ok": True, "user_id": "UME"}, {"x-oauth-scopes": self.scopes}
        if method == "conversations.open":  # 090 Task 5
            uid = payload["users"]
            if uid in self.missing_users:
                return {"ok": False, "error": "user_not_found"}, {}
            return {"ok": True, "channel": {"id": f"D{uid}"}}, {}
        if method == "chat.postMessage":  # 090 Task 5
            if self.delay:
                import asyncio

                await asyncio.sleep(self.delay)
            self.posted.append({**payload, "token_seen": token in self.tokens})
            self.ts += 1
            return {"ok": True, "ts": f"1700000000.{self.ts:06d}"}, {}
        assert method == "users.list", method
        cursor = payload.get("cursor")
        index = 0 if not cursor else int(cursor.removeprefix("c"))
        more = index + 1 < len(self.pages)
        return {
            "ok": True,
            "members": self.pages[index],
            "response_metadata": {"next_cursor": f"c{index + 1}" if more else ""},
        }, {}

    def count(self, method: str) -> int:
        return sum(1 for m, _ in self.calls if m == method)


def member(
    uid: str,
    name: str,
    email: str | None = None,
    *,
    bot: bool = False,
    deleted: bool = False,
    real: str | None = None,
) -> dict[str, Any]:
    """One raw `users.list` member."""
    profile: dict[str, Any] = {"real_name": real or name.title(), "display_name": name}
    if email:
        profile["email"] = email
    return {
        "id": uid, "name": name, "real_name": real or name.title(),
        "is_bot": bot, "deleted": deleted, "profile": profile,
    }  # fmt: skip


ALL_SCOPES = "im:write,users:read,users:read.email,chat:write"


def people_get(w: Any, status: int = 200) -> Any:
    r = w.api("GET", "/api/my-prs/people")
    assert r.status_code == status, f"{r.status_code}: {r.text}"
    return r.json()


def people_refresh(w: Any) -> dict:
    """One people fetch, waited for (the first read starts it)."""
    snap = w.app.state.snapshots["my_prs_people"]
    people_get(w)
    w.call(snap.settled)
    assert snap.last_error is None, snap.last_error
    return people_get(w)


def people_again(w: Any) -> dict:
    """One more people fetch (the refresher's), waited for."""
    snap = w.app.state.snapshots["my_prs_people"]
    w.call(snap.refresh)
    return people_get(w)


def email_calls(w: Any) -> list[str]:
    return list(w.gh_state().get("my_prs_email_calls", []))


# end 090 Task 4


# 090 Task 5: Ping
def ping_world(w: Any, *numbers: int, requested: list[str] | None = None) -> None:
    """Review-needed PRs on the page and the people read (the picker's state)."""
    w.set_search(*(search_node(n, requested=requested or ["ana"]) for n in numbers))
    w.refresh()
    people_refresh(w)


def ping_post(w: Any, number: int, ids: list[str], **body: Any) -> Any:
    return w.api(
        "POST", f"/api/my-prs/{number}/ping", json={"slack_user_ids": ids, **body}
    )


def pings(w: Any) -> list[dict[str, Any]]:
    return [
        dict(r)
        for r in w.rows(
            "SELECT number, slack_user_id, ts, ok, error FROM pr_pings ORDER BY rowid"
        )
    ]


# end 090 Task 5
