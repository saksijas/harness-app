"""088 T9: approving a PR verdict from the Crew desk (spec §6).

Ways it can fail, written down before the code (AGENTS.md):
1. a person not listed for the PR's class in `.github/verdict-classes.json`
   (read from origin/staging) approves anyway, or sees the button;
2. the PR's head moved since the operator looked and the approval still posts;
3. the approval runs under the agents' gh login (`gh_config_dir`) instead of
   `crew_platform.gh_config_dir` or the daemon user's own login;
4. the review body is not exactly `verdict: <class> (<Name>, in writing)`,
   the name from whoami (088 R2), never config; with no name read, nothing
   posts;
5. a verdict can be approved in bulk, or from Telegram;
6. the inbox read runs git or gh to decide whether to show the button;
7. a double click posts two approvals.
8. (088 T10) the confirm dialog's PR details (title, head sha, diff stat) are
   read by gh during the inbox read, read for another person's slice, or lost
   when one refresh's `gh pr view` fails.
"""

import asyncio
import json

import httpx
import pytest
from fastapi import FastAPI

from switchboard.channels import crew_cards
from switchboard.config import CrewPlatformSettings
from switchboard.core import crew_verdicts
from switchboard.core.github import CmdResult
from switchboard.jobs import crew_platform_jobs
from switchboard.web.api import api_router
from tests.test_crew_platform_api import FakePlatform, doc, item, seed, settle
from tests.test_stream import H

ME = "Mustafa"
HEAD = "abc1234def5678abc1234def5678abc1234def56"
CLASSES = {
    "about": "who may give each class's verdict",
    "classes": [
        {"key": "money-path", "paths": ["packages/sizer/**"], "labels": [],
         "people": ["saksijas", "unclerom"]},
        {"key": "security", "paths": ["packages/auth/**"], "labels": [],
         "people": ["mz3"]},
    ],
}  # fmt: skip


class FakeGh:
    """The gh/git runner: answers by argv and records every call."""

    def __init__(self, head=HEAD, login="saksijas", classes=CLASSES):
        self.head = head
        self.login = login
        self.classes = classes
        self.calls: list[tuple[list[str], dict[str, str]]] = []
        self.gate: asyncio.Event | None = None
        self.view_code = 0  # 088 T10

    def argv(self, needle):
        return [a for a, _ in self.calls if needle in a]

    async def __call__(self, argv, env, timeout):
        argv = list(argv)
        self.calls.append((argv, dict(env)))
        if "show" in argv:
            return CmdResult(0, json.dumps(self.classes), "")
        if argv[1:3] == ["api", "user"]:
            return CmdResult(0, f"{self.login}\n", "")
        if argv[1:3] == ["pr", "view"]:
            if self.view_code:  # 088 T10
                return CmdResult(self.view_code, "", "HTTP 502")
            body = {"headRefOid": self.head, "title": "Sizer: cap the LTV",
                    "additions": 12, "deletions": 3, "changedFiles": 2}  # fmt: skip
            return CmdResult(0, json.dumps(body), "")
        if argv[1:3] == ["pr", "review"]:
            if self.gate is not None:
                await self.gate.wait()
            return CmdResult(0, "", "")
        return CmdResult(1, "", f"unexpected {argv}")


def verdict_item(cls="money-path", sha="abc1234", pr=7, person=ME):
    return item(
        "T2", f"v{pr}{cls}", person=person, pr=pr,
        subject=f"NEW-9 #{pr} at {sha} {cls}",
    )  # fmt: skip


@pytest.fixture
async def world(harness, config, tmp_path):
    config.settings.crew_platform = CrewPlatformSettings(
        enabled=True, repo=config.repos[0].alias, person=ME,
        gh_config_dir=tmp_path / "mine-gh",
    )  # fmt: skip
    config.settings.gh_config_dir = tmp_path / "agents-gh"
    config.repos[0].github = "jo-solutions/platform"
    gh = FakeGh()
    harness.manager.gh_runner = gh
    harness.manager.crew_platform = FakePlatform()
    app = FastAPI()
    app.include_router(api_router(harness.manager), prefix="/api")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://sb", headers=H
    ) as client:
        yield client, harness.core, gh, config, app


async def read_access(core, config, gh, platform=None):
    """What the refresh job stores: the classes, your gh login and your name."""
    await crew_verdicts.refresh_access(core, config, gh, platform or FakePlatform())


def test_verdict_classes_and_can_approve():
    classes = crew_verdicts.parse_classes(json.dumps(CLASSES))
    assert classes == {"money-path": ["saksijas", "unclerom"], "security": ["mz3"]}
    assert crew_verdicts.can_approve(classes, "money-path", "saksijas")
    assert crew_verdicts.can_approve(classes, "money path", "SaksiJas")
    assert not crew_verdicts.can_approve(classes, "security", "saksijas")
    assert not crew_verdicts.can_approve(classes, "unknown", "saksijas")
    assert not crew_verdicts.can_approve(classes, "money-path", None)


async def test_verdict_classes_read_from_origin_staging(tmp_path):
    gh = FakeGh()
    got = await crew_verdicts.verdict_classes(tmp_path, runner=gh)
    assert got["security"] == ["mz3"]
    ((argv, _env),) = gh.calls
    assert argv == [
        "git", "-C", str(tmp_path), "show",
        "origin/staging:.github/verdict-classes.json",
    ]  # fmt: skip


async def test_not_listed_403(world):
    client, core, gh, config, _ = world
    seed(core, verdict_item("money-path", pr=7), verdict_item("security", pr=8))
    await read_access(core, config, gh)
    calls = len(gh.calls)
    got = (await client.get("/api/crew-platform/inbox")).json()
    by_pr = {a["pr"]: a["actions"] for a in got["groups"]["t2"]}
    assert by_pr == {7: ["verdict"], 8: []}  # only the class you are listed for
    assert len(gh.calls) == calls  # the read ran neither git nor gh
    r = await client.post(
        "/api/crew-platform/verdict",
        json={"pr": 8, "cls": "security", "seen_sha": "abc1234"},
    )
    assert r.status_code == 403, r.text
    assert "security" in r.json()["detail"]
    assert gh.argv("review") == []


async def test_no_access_read_yet_403(world):
    client, core, gh, _config, _ = world
    seed(core, verdict_item())
    got = (await client.get("/api/crew-platform/inbox")).json()
    assert got["groups"]["t2"][0]["actions"] == []
    r = await client.post(
        "/api/crew-platform/verdict",
        json={"pr": 7, "cls": "money-path", "seen_sha": "abc1234"},
    )
    assert r.status_code == 403
    assert gh.calls == []


async def test_sha_moved_refused_no_review(world):
    client, core, gh, config, _ = world
    seed(core, verdict_item())
    await read_access(core, config, gh)
    gh.head = "fff0000" + HEAD[7:]
    r = await client.post(
        "/api/crew-platform/verdict",
        json={"pr": 7, "cls": "money-path", "seen_sha": "abc1234"},
    )
    assert r.status_code == 202, r.text
    job = await settle(core, r.json()["job_id"])
    assert job.status == "done", job.error
    assert job.result["ok"] is False
    assert job.result["reason"] == "The PR changed since you looked."
    assert gh.argv("view") and gh.argv("review") == []
    events = core.events_for("crew_platform", "pr:7")
    assert [e["kind"] for e in events] == ["crew_platform.verdict"]
    assert events[0]["ok"] is False


async def test_approve_body_and_login_env(world, tmp_path):
    client, core, gh, config, _ = world
    seed(core, verdict_item())
    await read_access(core, config, gh)
    r = await client.post(
        "/api/crew-platform/verdict",
        json={"pr": 7, "cls": "money-path", "seen_sha": "abc1234"},
    )
    assert r.status_code == 202, r.text
    job = await settle(core, r.json()["job_id"])
    assert job.status == "done", job.error
    assert job.result == {
        "ok": True, "reason": None, "title": "Sizer: cap the LTV", "head": HEAD,
    }  # fmt: skip
    (review,) = gh.argv("review")
    assert review[1:] == [
        "pr", "review", "7", "--repo", "jo-solutions/platform", "--approve",
        "--body", "verdict: money-path (Mustafa, in writing)",
    ]  # fmt: skip
    gh_envs = [env for argv, env in gh.calls if argv[0] != "git"]
    assert gh_envs and all(
        e.get("GH_CONFIG_DIR") == str(tmp_path / "mine-gh") for e in gh_envs
    )
    assert all(str(tmp_path / "agents-gh") not in json.dumps(e) for _, e in gh.calls)
    # with crew_platform.gh_config_dir unset: the daemon user's own login,
    # never the agents' gh_config_dir
    env = crew_verdicts.gh_env(CrewPlatformSettings())
    assert "GH_CONFIG_DIR" not in env and "GH_TOKEN" not in env
    assert env.get("PATH")


async def test_double_click_one_approval(world):
    client, core, gh, config, _ = world
    seed(core, verdict_item())
    await read_access(core, config, gh)
    gh.gate = asyncio.Event()
    body = {"pr": 7, "cls": "money-path", "seen_sha": "abc1234"}
    first = await client.post("/api/crew-platform/verdict", json=body)
    assert first.status_code == 202, first.text
    await asyncio.sleep(0.02)
    second = await client.post("/api/crew-platform/verdict", json=body)
    assert second.status_code == 409
    gh.gate.set()
    await settle(core, first.json()["job_id"])
    assert len(gh.argv("review")) == 1


async def test_no_bulk_route(world):
    _client, _core, _gh, _config, app = world
    paths = {
        (route.path, method)
        for route in app.routes
        for method in getattr(route, "methods", ()) or ()
        if "verdict" in route.path
    }
    assert paths == {("/api/crew-platform/verdict", "POST")}
    # the bulk rule never takes a verdict either: it is a T2 ask
    # and Telegram's card for a verdict is a link, no buttons
    _text, buttons = crew_cards.card(verdict_item(), "http://sb")
    assert buttons == []


async def test_refresh_reads_access_only_with_a_verdict_ask(world):
    _client, core, gh, config, _ = world
    platform = FakePlatform()
    platform.next_doc = doc(item("T2", "t2a"))
    await crew_platform_jobs.refresh(core, core.clock(), config, platform, gh_runner=gh)
    assert gh.calls == []  # no verdict ask: nothing to read
    platform.next_doc = doc(verdict_item())
    await crew_platform_jobs.refresh(core, core.clock(), config, platform, gh_runner=gh)
    classes, login = crew_verdicts.access(core)
    assert login == "saksijas" and "money-path" in classes
    # a failed read keeps the last good access
    gh.classes = None
    gh.login = ""
    await crew_platform_jobs.refresh(core, core.clock(), config, platform, gh_runner=gh)
    assert crew_verdicts.access(core) == (classes, login)


# 088 T10
async def test_refresh_stores_verdict_pr_details(world):
    client, core, gh, config, _ = world
    platform = FakePlatform()
    platform.next_doc = doc(
        verdict_item(), verdict_item("security", pr=8, person="Ana")
    )
    await crew_platform_jobs.refresh(core, core.clock(), config, platform, gh_runner=gh)
    views = gh.argv("view")
    assert [v[3] for v in views] == ["7"]  # your slice only
    assert views[0][4:] == [
        "--repo", "jo-solutions/platform",
        "--json", "title,headRefOid,additions,deletions,changedFiles",
    ]  # fmt: skip
    calls = len(gh.calls)
    got = (await client.get("/api/crew-platform/inbox")).json()
    assert len(gh.calls) == calls  # the read ran no gh
    expected = {
        "pr": 7, "cls": "money-path", "sha": "abc1234",
        "title": "Sizer: cap the LTV", "head_sha": HEAD,
        "additions": 12, "deletions": 3, "changed_files": 2,
    }  # fmt: skip
    (mine,) = got["groups"]["t2"]
    assert mine["verdict"] == expected
    theirs = (await client.get("/api/crew-platform/inbox?person=Ana")).json()
    # another person's verdict: the class and PR from the ask, no details
    assert theirs["groups"]["t2"][0]["verdict"] == {
        "pr": 8, "cls": "security", "sha": "abc1234", "title": None,
        "head_sha": None, "additions": None, "deletions": None, "changed_files": None,
    }  # fmt: skip
    # a failed `gh pr view` keeps the last good details
    gh.view_code = 1
    await crew_platform_jobs.refresh(core, core.clock(), config, platform, gh_runner=gh)
    got = (await client.get("/api/crew-platform/inbox")).json()
    assert got["groups"]["t2"][0]["verdict"] == expected
    # a plain T2 ask has no verdict
    platform.next_doc = doc(item("T2", "t2a"))
    await crew_platform_jobs.refresh(core, core.clock(), config, platform, gh_runner=gh)
    got = (await client.get("/api/crew-platform/inbox")).json()
    assert got["groups"]["t2"][0]["verdict"] is None


# end 088 T10


# 088 R2: the review body's name is whoami's, stored by the refresh
async def test_review_body_names_whoami_never_config(world):
    client, core, gh, config, _ = world
    seed(core, verdict_item())
    nobody = FakePlatform()
    nobody.person = None  # whoami fails: no name is read
    await read_access(core, config, gh, nobody)
    assert crew_verdicts.name(core) is None
    body = {"pr": 7, "cls": "money-path", "seen_sha": "abc1234"}
    r = await client.post("/api/crew-platform/verdict", json=body)
    assert r.status_code == 409
    assert gh.argv("review") == []
    other = FakePlatform()
    other.person = "Dhaval"  # config says Mustafa; Slack says Dhaval
    await read_access(core, config, gh, other)
    await read_access(core, config, gh, nobody)  # a failed whoami keeps it
    assert crew_verdicts.name(core) == "Dhaval"
    r = await client.post("/api/crew-platform/verdict", json=body)
    assert r.status_code == 202, r.text
    await settle(core, r.json()["job_id"])
    (review,) = gh.argv("review")
    assert review[-1] == "verdict: money-path (Dhaval, in writing)"
