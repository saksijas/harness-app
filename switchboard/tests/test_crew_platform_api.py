"""088 T8: the Crew desk API (`/api/crew-platform/*`).

Ways it can fail, written down before the code (AGENTS.md):
1. the inbox runs crew.py, or a warm read takes 500 ms or more;
2. groups come out in the wrong order, or an item lands in the wrong group;
3. the badge counts another person's asks, a skipped ask, or open T1/decided;
4. another person's slice carries actions (it is read-only);
5. a rule POST answers inline, or its job records no `crew_platform.ruled`;
6. a double click starts a second rule job (two Linear comments);
7. a bulk request with a T2 id rules anything at all;
8. a skipped ask stays hidden after it changes, or comes back before.
"""

import asyncio
import time

import httpx
import pytest
from fastapi import FastAPI

from switchboard.config import CrewPlatformSettings
from switchboard.core import crew_platform_store as store
from switchboard.core import job_store
from switchboard.core.crew_platform import NeedItem, NeedsDoc, RuleResult, WhoAmI
from switchboard.web.api import api_router
from tests.test_stream import H

ME = "Mustafa"


def item(kind, ask, person=ME, **kw):
    base = {
        "person": person, "issue": f"NEW-{ask}", "kind": kind,
        "question": f"q {ask}?", "askId": ask, "title": f"title {ask}",
        "default": None if kind == "T2" else "no",
    }  # fmt: skip
    return NeedItem.model_validate({**base, **kw})


def doc(*items, unread=()):
    return NeedsDoc.model_validate(
        {
            "asOf": "2026-11-17T15:00:00Z", "since": "2026-11-16T22:00:00Z",
            "nextSitting": "2026-11-17T22:00:00Z",
            "items": [i.model_dump(by_alias=True) for i in items],
            "unread": list(unread),
        }
    )  # fmt: skip


class FakePlatform:
    def __init__(self):
        self.needs_calls = 0
        self.rules: list[tuple] = []
        self.gate: asyncio.Event | None = None
        self.next_doc: NeedsDoc | None = None
        self.person: str | None = ME  # 088 R2: whoami

    async def needs(self, person, open_=True):
        self.needs_calls += 1
        return self.next_doc or doc()

    async def rule(self, ask_id, answer, default=False, subject=None):
        # 088 R2: (ask, answer, "default" or "in-writing")
        self.rules.append((ask_id, answer, "default" if default else "in-writing"))
        if self.gate is not None:
            await self.gate.wait()
        return RuleResult(linear="ok", slack="posted", ruling="r1", line="line")

    async def whoami(self):  # 088 R2
        if self.person is None:
            raise RuntimeError("host: credential SLACK_USER_TOKEN")
        return WhoAmI(userId="U1", person=self.person)


@pytest.fixture
async def world(harness, config):
    config.settings.crew_platform = CrewPlatformSettings(
        enabled=True, repo=config.repos[0].alias, person=ME
    )
    platform = FakePlatform()
    harness.manager.crew_platform = platform
    app = FastAPI()
    app.include_router(api_router(harness.manager), prefix="/api")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://sb", headers=H
    ) as client:
        yield client, harness.core, platform


def seed(core, *items, unread=()):
    store.save_snapshot(core, core.now(), doc(*items, unread=unread), None)


async def settle(core, job_id, tries=300):
    for _ in range(tries):
        job = job_store.get(core, job_id)
        if job.status in ("done", "failed"):
            return job
        await asyncio.sleep(0.01)
    raise AssertionError(f"job {job_id} did not finish")


def ids(group):
    return [a["ask_id"] for a in group]


async def test_inbox_groups_order_and_badge_count(world):
    client, core, platform = world
    seed(
        core,
        item("decided", "d1", askId=None),
        item("T1", "o1"),
        item("alarm", "a1", askId=None, default=None),
        item("T1-unreadable", "u1"),
        item("T2", "t2a"),
        item("T1-past", "p1"),
        item("T2", "t2b", person="Ana"),
        item("T2", "t2c"),
        unread=["the alarms: unreadable"],
    )
    r = await client.get("/api/crew-platform/inbox")
    assert r.status_code == 200, r.text
    got = r.json()
    assert list(got["groups"]) == ["t2", "past_due", "open", "alarms", "decided"]
    g = got["groups"]
    assert ids(g["t2"]) == ["t2a", "t2c"]
    assert ids(g["past_due"]) == ["u1", "p1"]
    assert ids(g["open"]) == ["o1"]
    assert [a["issue"] for a in g["alarms"]] == ["NEW-a1"]
    assert [a["issue"] for a in g["decided"]] == ["NEW-d1"]
    assert got["badge"] == 2 + 2 + 1  # T2 + past due + alarms, mine only
    assert got["person"] == ME and got["mine"] is True
    assert got["people"] == ["Ana", ME]
    assert got["unread"] == ["the alarms: unreadable"]
    assert got["as_of"] and got["next_sitting"] and got["stale_since"] is None
    assert got["refreshing"] is False
    t2a, t2c = g["t2"]
    # 088 R2: no rec, forward or reverse
    assert t2a["actions"] == t2c["actions"] == ["answer", "skip"]  # no default
    assert "rec" not in t2c
    assert g["past_due"][0]["actions"] == ["default", "answer", "skip"]
    assert g["decided"][0]["actions"] == []
    assert g["alarms"][0]["actions"] == []
    assert platform.needs_calls == 0  # a read never runs crew.py


async def test_other_person_has_no_actions(world):
    client, core, _ = world
    seed(core, item("T2", "t2a"), item("T1-past", "p9", person="Ana"))
    got = (await client.get("/api/crew-platform/inbox?person=Ana")).json()
    assert got["mine"] is False and got["person"] == "Ana"
    assert ids(got["groups"]["past_due"]) == ["p9"]
    assert got["groups"]["t2"] == []
    every = [a for grp in got["groups"].values() for a in grp]
    assert every and all(a["actions"] == [] for a in every)
    assert got["badge"] == 1  # still only my slice


async def test_rule_returns_202_and_records_event(world):
    client, core, platform = world
    seed(core, item("T1-past", "p1"))
    r = await client.post(
        "/api/crew-platform/rule",
        json={"ask_id": "p1", "answer": "", "how": "default"},
    )
    assert r.status_code == 202, r.text
    job = await settle(core, r.json()["job_id"])
    assert job.status == "done", job.error
    assert platform.rules == [("p1", "", "default")]  # 088 R2: crew's default
    events = core.events_for("crew_platform", "p1")
    assert [e["kind"] for e in events] == ["crew_platform.ruled"]
    assert events[0]["ok"] is True
    assert platform.needs_calls == 1  # the job refreshes afterwards


async def test_double_submit_one_job(world):
    client, core, platform = world
    seed(core, item("T2", "t2a"))
    platform.gate = asyncio.Event()
    body = {"ask_id": "t2a", "answer": "yes", "how": "in-writing"}
    first = await client.post("/api/crew-platform/rule", json=body)
    assert first.status_code == 202, first.text
    await asyncio.sleep(0.02)
    second = await client.post("/api/crew-platform/rule", json=body)
    assert second.status_code == 409, second.text
    platform.gate.set()
    await settle(core, first.json()["job_id"])
    assert platform.rules == [("t2a", "yes", "in-writing")]
    t2_default = await client.post(
        "/api/crew-platform/rule",
        json={"ask_id": "t2a", "answer": "", "how": "default"},
    )
    assert t2_default.status_code == 422


async def test_bulk_with_t2_422_nothing_run(world):
    client, core, platform = world
    seed(core, item("T1-past", "p1"), item("T2", "t2a"), item("T1", "o1"))
    r = await client.post(
        "/api/crew-platform/rule/bulk", json={"ask_ids": ["p1", "t2a"]}
    )
    assert r.status_code == 422
    assert r.json()["detail"] == "A T2 ask is answered one at a time."
    await asyncio.sleep(0.02)
    assert platform.rules == []
    assert job_store.find_open(core, "crew_platform.rule", "p1") is None
    ok = await client.post(
        "/api/crew-platform/rule/bulk", json={"ask_ids": ["p1", "o1"]}
    )
    assert ok.status_code == 202, ok.text
    job = await settle(core, ok.json()["job_id"])
    assert job.status == "done", job.error
    assert platform.rules == [("p1", "no", "in-writing"), ("o1", "no", "in-writing")]


async def test_skip_hides_until_changed(world):
    client, core, _ = world
    seed(core, item("T1-past", "p1"), item("T1", "o1"))
    r = await client.post("/api/crew-platform/skip", json={"ask_id": "p1"})
    assert r.status_code == 204, r.text
    got = (await client.get("/api/crew-platform/inbox")).json()
    assert ids(got["groups"]["past_due"]) == [] and got["badge"] == 0
    events = core.events_for("crew_platform", "p1")
    assert [e["kind"] for e in events] == ["crew_platform.skipped"]
    seed(core, item("T1-past", "p1", question="q p1, reworded?"), item("T1", "o1"))
    got = (await client.get("/api/crew-platform/inbox")).json()
    assert ids(got["groups"]["past_due"]) == ["p1"]
    gone = await client.post("/api/crew-platform/skip", json={"ask_id": "nope"})
    assert gone.status_code == 404


async def test_refresh_is_a_job(world):
    client, core, platform = world
    platform.next_doc = doc(item("T2", "fresh"))
    r = await client.post("/api/crew-platform/refresh")
    assert r.status_code == 202, r.text
    await settle(core, r.json()["job_id"])
    got = (await client.get("/api/crew-platform/inbox")).json()
    assert ids(got["groups"]["t2"]) == ["fresh"]


async def test_warm_read_under_500ms(world):
    client, core, platform = world
    kinds = ("T2", "T1-past", "T1-unreadable", "T1", "decided")
    seed(core, *(item(kinds[n % 5], f"k{n}") for n in range(400)))
    for n in range(300):
        store.skip(core, f"k{n}", "old-marker")
    await client.get("/api/crew-platform/inbox")  # warm
    t0 = time.perf_counter()
    r = await client.get("/api/crew-platform/inbox")
    took = time.perf_counter() - t0
    assert r.status_code == 200
    assert took < 0.5, f"warm read took {took * 1000:.0f} ms"
    assert platform.needs_calls == 0
