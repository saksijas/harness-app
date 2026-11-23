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
) -> dict[str, Any]:
    """One PR as GraphQL's `search` returns it. `reviews` is login -> state."""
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
                    "author": {"login": who},
                    "state": state,
                    "submittedAt": "2026-11-23T09:00:00Z",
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


def finish(w: Any, task_id: str) -> None:
    """The task ended with a PR (what the compose finish path writes)."""

    def go() -> None:
        with w.core.tx():
            compose_records.update_tx(w.core, task_id, finished_outcome="pr")

    w.call(go)


def refresh_again(w: Any) -> dict:
    """One more snapshot fetch, waited for (it settles the finished Runs)."""
    assert w.call(w.snap.refresh) is True, w.snap.last_error
    return w.get()


def section(w: Any, name: str) -> None:
    """One section of the shared my_prs_run artifact."""
    import json
    import os

    path = ARTIFACTS / "my_prs_run.e2e.json"
    mine = json.loads(json.dumps(w.transcript.steps, sort_keys=True))
    data = json.loads(path.read_text()) if path.exists() else {}
    if os.environ.get("SWITCHBOARD_UPDATE_ARTIFACTS") == "1":
        data[name] = mine
        path.write_text(json.dumps(data, sort_keys=True, indent=2) + "\n")
    assert name in data, f"no {name}: run with SWITCHBOARD_UPDATE_ARTIFACTS=1"
    assert data[name] == mine, f"{name} differs from the committed artifact"


# end 090 Task 3
