"""Opt-in live checklist of Phase 2b (GitHub issues intake), P2b Task 11.
Skipped by default (`addopts = -m 'not live'`) and without a scratch repo.

    SWITCHBOARD_LIVE_GH_REPO=owner/scratch SWITCHBOARD_LIVE_GH_CONFIRM=owner/scratch \\
        uv run pytest -m live tests/live/test_p2b_live.py -s -rs

`SWITCHBOARD_LIVE_GH_REPO` must name a SCRATCH repository you own and do not
mind filling with test issues, branches and merged pull requests: these tests
create and close issues, push branches, open and merge PRs. gh uses its own
login (set `SWITCHBOARD_LIVE_GH_CONFIG_DIR` to use another gh config dir).
`SWITCHBOARD_LIVE_GH_CONFIRM` must equal the slug or every test skips.
Issues and branches are closed or deleted at the end, but the merged
`sb-live/*.txt` files REMAIN on the default branch.
Everything the test creates carries the label `sb-live`.

What each item checks (the plan's Task 11, Step 2):

- L1: the real stderr of a 404 and a 401, and that `classify_gh_failure`
  reads each one right. The rate limit cannot be provoked without spending
  the account's quota, so L1c is a skip that says how to record it when it
  happens (grep a real daemon log or `gh api` output for "rate limit").
- L2: the `since`, `assignee` and `labels` filters of `list_updated`.
- L3: `events` with `labeled` and the `actor`.
- L4: the comment POST through `--input`, then listing it back.
- L5: `Closes #N` closes the issue on a merge to the default branch, and does
  not on a merge to another base.
- L6: whether `Fixes:#N` (no space) closes an issue (a minor deferred from
  Task 5: the closing-words regex must match what GitHub matches).

Real output only goes into the execution record. Each test prints one
`LIVE-RECORD {json}` line with what it saw; a result that differs from what
the code assumes is an open item or a fix with the fake changed to match,
never a fake adjusted on its own.
"""

import base64
import json
import os
import subprocess
import time
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from switchboard.core.github import GitHubAuth
from switchboard.github_issues.api import IssuesApi
from switchboard.prwatch.gh_reads import RateLimited, ReadError, classify_gh_failure

pytestmark = pytest.mark.live

REPO_ENV = "SWITCHBOARD_LIVE_GH_REPO"
CONFIG_ENV = "SWITCHBOARD_LIVE_GH_CONFIG_DIR"
CONFIRM_ENV = "SWITCHBOARD_LIVE_GH_CONFIRM"
LABEL = "sb-live"


def _slug() -> str:
    value = os.environ.get(REPO_ENV)
    if not value:
        pytest.skip(f"{REPO_ENV} is not set (a scratch repo, owner/name)")
    if os.environ.get(CONFIRM_ENV) != value:
        pytest.skip(f"{CONFIRM_ENV} must equal {value} (these tests merge PRs)")
    return value


def _env(**extra: str) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GH_")}
    if os.environ.get(CONFIG_ENV):
        env["GH_CONFIG_DIR"] = os.environ[CONFIG_ENV]
    env.update(extra)
    return env


def gh(*args: str, stdin: str | None = None, **env: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["gh", *args],
        input=stdin,
        capture_output=True,
        text=True,
        env=_env(**env),
        timeout=60,
    )


def gh_json(*args: str, stdin: str | None = None) -> dict | list:
    r = gh(*args, stdin=stdin)
    assert r.returncode == 0, (args, r.stderr)
    return json.loads(r.stdout)


def record(item: str, **facts: object) -> None:
    print("LIVE-RECORD " + json.dumps({"item": item, **facts}, sort_keys=True))


def api() -> IssuesApi:
    d = os.environ.get(CONFIG_ENV) or str(Path.home() / ".config" / "gh")
    return IssuesApi(GitHubAuth("gh", Path(d)))


class Scratch:
    """The scratch repo: a label, issues, branches and PRs that are cleaned up."""

    def __init__(self, slug: str) -> None:
        self.slug = slug
        self.issues: list[int] = []
        self.branches: list[str] = []
        self.run = uuid.uuid4().hex[:8]
        self.me = str(gh_json("api", "user")["login"])  # type: ignore[index]
        gh("api", "--method", "POST", f"repos/{slug}/labels", "-f", f"name={LABEL}")
        meta = gh_json("api", f"repos/{slug}")
        self.default = str(meta["default_branch"])  # type: ignore[index]

    def issue(
        self,
        title: str,
        *,
        labels: list[str] | None = None,
        assignee: str | None = None,
    ) -> int:
        body: dict = {"title": f"{title} [{self.run}]", "body": "sb live checklist"}
        if labels:
            body["labels"] = labels
        if assignee:
            body["assignees"] = [assignee]
        made = gh_json(
            "api", "--method", "POST", f"repos/{self.slug}/issues",
            "--input", "-", stdin=json.dumps(body),
        )  # fmt: skip
        n = int(made["number"])  # type: ignore[index]
        self.issues.append(n)
        return n

    def state(self, n: int) -> dict:
        got = gh_json("api", f"repos/{self.slug}/issues/{n}")
        return {"state": got["state"], "state_reason": got.get("state_reason")}  # type: ignore[index]

    def branch(self, name: str, base: str | None = None) -> str:
        base = base or self.default
        sha = gh_json("api", f"repos/{self.slug}/git/ref/heads/{base}")["object"]["sha"]  # type: ignore[index]
        r = gh(
            "api", "--method", "POST", f"repos/{self.slug}/git/refs",
            "-f", f"ref=refs/heads/{name}", "-f", f"sha={sha}",
        )  # fmt: skip
        assert r.returncode == 0, r.stderr
        self.branches.append(name)
        return name

    def commit_file(self, branch: str, path: str, message: str) -> None:
        content = base64.b64encode(f"{uuid.uuid4()}\n".encode()).decode()
        r = gh(
            "api", "--method", "PUT", f"repos/{self.slug}/contents/{path}",
            "-f", f"message={message}", "-f", f"content={content}",
            "-f", f"branch={branch}",
        )  # fmt: skip
        assert r.returncode == 0, r.stderr

    def pr_merged(
        self, head: str, base: str, body: str, *, commit_message: str | None = None
    ) -> int:
        made = gh_json(
            "api", "--method", "POST", f"repos/{self.slug}/pulls",
            "--input", "-",
            stdin=json.dumps({"title": f"sb live {self.run}", "head": head,
                              "base": base, "body": body}),
        )  # fmt: skip
        number = int(made["number"])  # type: ignore[index]
        merge: dict = {"merge_method": "merge"}
        if commit_message:
            merge["commit_message"] = commit_message
        for _ in range(10):  # GitHub computes mergeability for a moment
            r = gh(
                "api", "--method", "PUT", f"repos/{self.slug}/pulls/{number}/merge",
                "--input", "-", stdin=json.dumps(merge),
            )  # fmt: skip
            if r.returncode == 0:
                return number
            time.sleep(2)
        raise AssertionError(r.stderr)

    def settle(self, n: int, want: str, seconds: float = 20) -> dict:
        """The issue's state once GitHub has processed the merge (closing is
        asynchronous): `want` as soon as seen, else the last state."""
        end = time.monotonic() + seconds
        st = self.state(n)
        while st["state"] != want and time.monotonic() < end:
            time.sleep(2)
            st = self.state(n)
        return st

    def cleanup(self) -> None:
        for n in self.issues:
            gh("api", "--method", "PATCH", f"repos/{self.slug}/issues/{n}",
               "-f", "state=closed")  # fmt: skip
        for b in self.branches:
            gh("api", "--method", "DELETE", f"repos/{self.slug}/git/refs/heads/{b}")


@pytest.fixture
def scratch():
    s = Scratch(_slug())
    try:
        yield s
    finally:
        s.cleanup()


# --- L1: the real stderr ------------------------------------------------------


def test_l1a_404_stderr(scratch):
    r = gh("api", f"repos/{scratch.slug}/issues/999999")
    assert r.returncode != 0
    err = classify_gh_failure(r.returncode, r.stderr)
    record("L1a 404", exit=r.returncode, stderr=r.stderr.strip())
    assert isinstance(err, ReadError) and err.kind == "not_found", r.stderr


def test_l1b_401_stderr(tmp_path):
    _slug()  # opt in with the rest of the checklist
    r = gh("api", "user", GH_TOKEN="ghp_" + "0" * 36, GH_CONFIG_DIR=str(tmp_path))
    assert r.returncode != 0
    err = classify_gh_failure(r.returncode, r.stderr)
    record("L1b 401", exit=r.returncode, stderr=r.stderr.strip())
    assert isinstance(err, ReadError) and err.kind == "auth", r.stderr


def test_l1c_rate_limit_stderr():
    pytest.skip(
        "a rate limit cannot be provoked without exhausting the account's "
        "quota. Record it when it happens: run the failing `gh api` call, "
        "paste its stderr into the execution record and check "
        "`classify_gh_failure` returns RateLimited for it"
    )
    assert RateLimited  # keeps the import honest


# --- L2: the list filters -----------------------------------------------------


async def test_l2_filters(scratch):
    a = scratch.issue("filter plain")
    b = scratch.issue("filter labelled", labels=[LABEL])
    c = scratch.issue("filter assigned", labels=[LABEL], assignee=scratch.me)
    client = api()
    since = datetime.now(UTC) - timedelta(minutes=10)
    stamp = since.strftime("%Y-%m-%dT%H:%M:%SZ")

    everything = await client.list_updated(
        scratch.slug, label=None, assignee=None, since=stamp
    )
    labelled = await client.list_updated(
        scratch.slug, label=LABEL, assignee=None, since=stamp
    )
    assigned = await client.list_updated(
        scratch.slug, label=LABEL, assignee=scratch.me, since=stamp
    )
    future = (datetime.now(UTC) + timedelta(minutes=10)).strftime("%Y-%m-%dT%H:%M:%SZ")
    later = await client.list_updated(
        scratch.slug, label=None, assignee=None, since=future
    )
    got = lambda listed: sorted(i.number for i in listed.issues)  # noqa: E731
    record(
        "L2 filters",
        made={"plain": a, "labelled": b, "assigned": c},
        since=got(everything),
        labels=got(labelled),
        assignee_and_label=got(assigned),
        since_in_the_future=got(later),
    )
    assert {a, b, c} <= set(got(everything))
    assert {b, c} <= set(got(labelled)) and a not in got(labelled)
    assert c in got(assigned) and b not in got(assigned)
    assert got(later) == []


# --- L3: label events ---------------------------------------------------------


async def test_l3_events_labeled_actor(scratch):
    n = scratch.issue("events")
    r = gh("api", "--method", "POST", f"repos/{scratch.slug}/issues/{n}/labels",
           "-f", f"labels[]={LABEL}")  # fmt: skip
    assert r.returncode == 0, r.stderr
    events = await api().label_events(scratch.slug, n)
    record("L3 events", events=[repr(e) for e in events or []], me=scratch.me)
    assert events, "no label event"
    labeled = [e for e in events if e.event == "labeled"]
    assert labeled and labeled[-1].actor == scratch.me, events


# --- L4: the comment POST -----------------------------------------------------


async def test_l4_comment_post_and_list_back(scratch):
    n = scratch.issue("comment")
    body = f"**Switchboard** live check {scratch.run}\n\n<!-- switchboard:op test -->"
    client = api()
    made = await client.create_comment(scratch.slug, n, body)
    listed = await client.comments(scratch.slug, n)
    record(
        "L4 comment",
        created=repr(made),
        listed=[c.body for c in listed],
        by_input_file=True,
    )
    assert [c.body for c in listed] == [body]
    assert listed[0].id == made.id


# --- L5 and L6: closing words -------------------------------------------------


def test_l5_closes_on_default_but_not_on_another_base(scratch):
    on_default = scratch.issue("closes on default")
    elsewhere = scratch.issue("closes on another base")
    feature = scratch.branch(f"sb-live-{scratch.run}-a")
    scratch.commit_file(feature, f"sb-live/{scratch.run}-a.txt", "live a")
    scratch.pr_merged(feature, scratch.default, f"Closes #{on_default}")

    other = scratch.branch(f"sb-live-{scratch.run}-base")
    feature2 = scratch.branch(f"sb-live-{scratch.run}-b")
    scratch.commit_file(feature2, f"sb-live/{scratch.run}-b.txt", "live b")
    scratch.pr_merged(feature2, other, f"Closes #{elsewhere}")

    closed = scratch.settle(on_default, "closed")
    still = scratch.settle(elsewhere, "closed", seconds=10)
    record("L5 Closes", default_base=closed, other_base=still)
    assert closed["state"] == "closed"
    assert still["state"] == "open"


def test_l6_fixes_without_a_space(scratch):
    """No assertion: this records what GitHub does with `Fixes:#N` so the
    closing-words regex can be checked against it (deferred from Task 5)."""
    in_body = scratch.issue("Fixes:#N in the PR body")
    in_commit = scratch.issue("Fixes:#N in the merge commit message")
    spaced = scratch.issue("Fixes #N control (with a space)")
    for n, field, text in (
        (in_body, "body", f"Fixes:#{in_body}"),
        (in_commit, "commit", f"Fixes:#{in_commit}"),
        (spaced, "body", f"Fixes #{spaced}"),
    ):
        branch = scratch.branch(f"sb-live-{scratch.run}-f{n}")
        scratch.commit_file(branch, f"sb-live/{scratch.run}-f{n}.txt", "live fixes")
        scratch.pr_merged(
            branch,
            scratch.default,
            text if field == "body" else "no closing word here",
            commit_message=text if field == "commit" else None,
        )
    seen = {
        "pr_body_Fixes:#N": scratch.settle(in_body, "closed"),
        "merge_commit_Fixes:#N": scratch.settle(in_commit, "closed"),
        "control_Fixes #N": scratch.settle(spaced, "closed"),
    }
    record("L6 Fixes:#N", **seen)
