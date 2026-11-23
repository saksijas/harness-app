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
) -> dict[str, Any]:
    """One PR as GraphQL's `search` returns it. `reviews` is login -> state."""
    return {
        "number": number,
        "title": title or f"PR {number}",
        "url": f"https://github.com/octo/app/pull/{number}",
        "isDraft": draft,
        "headRefName": head or f"feature/{number}",
        "baseRefName": base,
        "headRefOid": f"{number:040x}",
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
