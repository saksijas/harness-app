"""052 Task 1: the crew adapter (core/crew.py) against the fake crew.

Ways it can fail, written before the code:
1. a refusal (exit 2) is taken for crew being down, or the reverse;
2. a hanging crew blocks the daemon past timeout_s;
3. the daemon's environment (tokens) leaks into crew's;
4. output the parser does not know is read as "all clear";
5. join's session id is not found in its output, or the hook gets installed.

052 v1.1: crew speaks `--json` (crew#6); STATUS is crew v1.1's
`crew status --json` shape (crew README "JSON output").
"""

# ruff: noqa: E501 (STATUS is crew's JSON, one object per line)

import os

import pytest

from switchboard.config import CrewSettings
from switchboard.core import crew
from tests.crew_fixtures import fake_crew

STATUS = {
    "ok": True, "version": 1,
    "drain": {"by": "saksijas", "at": "2026-11-03T20:00:00+00:00", "reason": "night: late"},
    "stop_all": None, "stop_all_file": "/x/.crew/stop-all", "wip_scope": "lane", "wip_cap": 2,
    "sessions": [
        {"id": "builder-00a1b2", "role": "builder", "account": "main",
         "repo": "saksijas/harness-app", "state": "live", "wip": 1, "cap": 2,
         "claims": [12], "lane": "builder@main", "seen_at": "2026-11-03T20:00:00+00:00"},
        {"id": "reviewer-00c3d4", "role": "reviewer", "account": None, "repo": None,
         "state": "live", "wip": 0, "cap": 2, "claims": [], "lane": "reviewer@-",
         "seen_at": "2026-11-03T20:00:00+00:00"},
    ],
    "lanes": [{"lane": "builder@main", "role": "builder", "account": "main", "wip": 1, "cap": 2}],
    "captain": [
        {"position": 1, "number": 45, "repo": "saksijas/harness-app",
         "reason": "migration: switchboard/src/switchboard/core/migrations.py",
         "migration": True, "head": "crew/45", "base": "main"},
        {"position": 2, "number": 47, "repo": "saksijas/harness-app",
         "reason": "stacked on crew/12", "migration": False, "head": "x", "base": "crew/12"},
    ],
}  # fmt: skip


@pytest.fixture
def fake(tmp_path):
    return fake_crew(tmp_path)


@pytest.fixture
def c(fake):
    return crew.Crew(fake.settings)


def test_parse_status_reads_flags_sessions_and_captain():
    s = crew.parse_status(STATUS)
    assert s.drain == crew.Flag("saksijas", "2026-11-03T20:00:00+00:00", "night: late")
    assert s.stop_all is None
    assert [(x.id, x.role, x.account, x.wip, x.cap, x.lane) for x in s.sessions] == [
        ("builder-00a1b2", "builder", "main", 1, 2, "builder@main"),
        ("reviewer-00c3d4", "reviewer", "-", 0, 2, "reviewer@-"),
    ]
    assert s.lanes == [crew.Lane("builder@main", "builder", "main", 1, 2)]
    assert s.wip_scope == "lane" and s.stop_all_file == "/x/.crew/stop-all"
    assert s.captain[0] == crew.CaptainItem(
        1, 45, "saksijas/harness-app",
        "migration: switchboard/src/switchboard/core/migrations.py", True,
    )  # fmt: skip
    assert s.captain[1].reason == "stacked on crew/12"


def test_unparseable_status_is_unavailable():
    with pytest.raises(crew.CrewUnavailable, match="could not read"):
        crew.parse_status({"ok": True, "version": 2})
    bad = {**STATUS, "sessions": [{**STATUS["sessions"][0], "wip": "one"}]}
    with pytest.raises(crew.CrewUnavailable):
        crew.parse_status(bad)
    with pytest.raises(crew.CrewUnavailable):
        crew.parse_status({k: v for k, v in STATUS.items() if k != "captain"})


async def test_status_through_the_binary(fake, c):
    fake.set(stop_all={"by": "saksijas", "at": "t", "reason": ""})
    s = await c.status()
    assert s.drain is None and s.stop_all == crew.Flag("saksijas", "t", None)
    assert s.stop_all_file == str(fake.flag_file)
    assert fake.commands()[-1] == ["status", "--json"]
    fake.set(garbage=True)
    with pytest.raises(crew.CrewUnavailable, match="could not read"):
        await c.status()


async def test_check_allowed_and_refused_with_codes(fake, c):
    got = await c.check("builder", "main")
    assert got == crew.Check("lane", "builder@main", 0, 2)
    assert fake.commands()[-1] == [
        "check",
        "--role",
        "builder",
        "--account",
        "main",
        "--json",
    ]
    fake.set(sessions=[{"id": "b1", "role": "builder", "account": "main", "wip": 2}])
    with pytest.raises(crew.CrewRefusal) as e:
        await c.check("builder", "main")
    assert e.value.code == "wip_cap" and str(e.value).startswith(
        "2 PRs waiting in lane builder@main"
    )
    assert (await c.check()).lane is None  # no lane: the flags only
    fake.set(drain={"by": "op", "at": "t", "reason": ""})
    with pytest.raises(crew.CrewRefusal) as e:
        await c.check()
    assert e.value.code == "drain"


async def test_captain_check(fake, c):
    got = await c.captain_check(45, "o/r")
    assert got == crew.CaptainCheck(45, "o/r", False, False, [], False, False)
    fake.set(captain_rules={"46": ["migration: m.py"]})
    got = await c.captain_check(46, "o/r", enqueue=True)
    assert (
        got.captain
        and got.migration
        and got.enqueued
        and got.reasons == ["migration: m.py"]
    )
    assert fake.commands()[-1] == [
        "captain",
        "check",
        "46",
        "--repo",
        "o/r",
        "--enqueue",
        "--json",
    ]
    assert [q.number for q in await c.captain()] == [46]


async def test_join_returns_the_session_without_the_hook(fake, c):
    sid = await c.join("builder", "main", "saksijas/harness-app")
    assert sid == "builder-000001"
    argv = fake.commands()[-1]
    assert argv[:1] == ["join"] and "--no-install" in argv
    assert argv[argv.index("--role") + 1] == "builder"
    assert argv[argv.index("--account") + 1] == "main"


async def test_refusal_is_not_unavailable(fake, c):
    sid = await c.join("builder", "main", "o/r")
    fake.set(refuse={"claim": "#12 is claimed by session builder-9"})
    with pytest.raises(crew.CrewRefusal) as got:
        await c.claim(sid, 12, "o/r", "sb/t1")
    assert str(got.value) == "#12 is claimed by session builder-9"
    call = fake.calls()[-1]
    assert call["session"] == sid
    assert call["argv"] == [
        "claim",
        "12",
        "--repo",
        "o/r",
        "--branch",
        "sb/t1",
        "--json",
    ]


async def test_broken_and_missing_are_unavailable(fake, c, tmp_path):
    fake.set(broken=True)
    with pytest.raises(crew.CrewUnavailable, match="exit 1"):
        await c.drain("x")
    fake.set(broken=False, unavailable=True)  # crew v1.1 exit 3: cannot decide
    with pytest.raises(crew.CrewUnavailable, match=r"exit 3.*store unavailable"):
        await c.check("builder", "main")
    fake.set(unavailable=False)
    gone = crew.Crew(CrewSettings(enabled=True, bin=tmp_path / "nope"))
    with pytest.raises(crew.CrewUnavailable, match="cannot run"):
        await gone.status()


async def test_timeout_kills_and_is_unavailable(fake):
    fake.set(hang=True)
    c = crew.Crew(CrewSettings(**{**fake.config, "timeout_s": 0.5}))
    import time

    t0 = time.monotonic()
    with pytest.raises(crew.CrewUnavailable, match="timed out"):
        await c.status()
    assert time.monotonic() - t0 < 5


async def test_env_is_only_the_five_names(fake, c, monkeypatch):
    monkeypatch.setenv("SWITCHBOARD_TELEGRAM_TOKEN", "secret")
    monkeypatch.setenv("GH_CONFIG_DIR", "/tmp/gh")
    await c.status()
    sid = await c.join("reviewer", "main", "o/r")
    await c.stop(sid, "done")
    calls = fake.calls()
    allowed = {"PATH", "HOME", "GH_CONFIG_DIR", "CREW_HOME", "CREW_SESSION"}
    # the fake's interpreter adds its own (macOS __CF_USER_TEXT_ENCODING,
    # PEP 538's LC_CTYPE); everything else is what the adapter passed
    for call in calls:
        mine = {k for k in call["env"] if not k.startswith("__")} - {"LC_CTYPE"}
        assert mine <= allowed, mine
        assert "SWITCHBOARD_TELEGRAM_TOKEN" not in call["env"]
    assert calls[0]["session"] is None
    assert calls[-1]["session"] == sid
    assert calls[-1]["argv"] == ["stop", "--reason", "done", "--json"]
    assert "HOME" in os.environ


async def test_controls_and_captain(fake, c):
    assert "drain is on" in await c.drain("night")
    assert fake.state["drain"]["reason"] == "night"
    await c.undrain()
    await c.stop_all()
    assert fake.state["stop_all"]
    await c.stop_all(off=True)
    assert fake.state["stop_all"] is None
    assert await c.captain() == []
    fake.set(captain=[{"number": 45, "repo": "o/r", "reason": "migration: m.py",
                       "migration": True}])  # fmt: skip
    assert await c.captain() == [
        crew.CaptainItem(1, 45, "o/r", "migration: m.py", True)
    ]


def test_version_sync(fake, c):
    assert c.version_sync() == "crew 0.1.2"
    fake.set(version="crew 0.1.1")  # 054 v1.2: pins, trials, rules, --batch
    with pytest.raises(
        crew.CrewUnavailable, match=r"too old: Switchboard needs crew v1\.2"
    ):
        c.version_sync()


def test_stop_all_file_follows_crew_home(fake, c, monkeypatch):
    assert c.stop_all_file() == fake.home / "stop-all"
    monkeypatch.setenv("HOME", "/h")
    home_default = crew.Crew(CrewSettings(enabled=True, bin=fake.bin))
    assert str(home_default.stop_all_file()) == "/h/.crew/stop-all"


# 054 Task 2: knobs and metrics (crew README "Client API", crew#5)
async def test_knob_register_get_and_lock(fake, c):
    await c.knob_register(
        "switchboard.tasks.retry_limit", 3, min=1, max=5,
        signal="switchboard.stops.error_failed", threshold=3, direction="down",
    )  # fmt: skip
    got = await c.knob_get("switchboard.tasks.retry_limit")
    assert got == {"name": "switchboard.tasks.retry_limit", "value": 3, "min": 1,
                   "max": 5, "choices": None, "pinned": False, "trial": None}  # fmt: skip
    argv = fake.commands()[0]
    assert argv[:3] == ["knob", "register", "switchboard.tasks.retry_limit"]
    assert argv[argv.index("--value") + 1] == "3"
    assert argv[argv.index("--signal") + 1] == "switchboard.stops.error_failed"
    assert fake.trial("switchboard.tasks.retry_limit", -1) == 2
    assert (await c.knob_get("switchboard.tasks.retry_limit"))["value"] == 2


async def test_knob_choices_and_refusals(fake, c):
    await c.knob_register("switchboard.m", "haiku", choices=["haiku", "sonnet"])
    assert (await c.knob_get("switchboard.m"))["choices"] == ["haiku", "sonnet"]
    with pytest.raises(crew.CrewRefusal) as bad:
        await c.knob_register("switchboard.x", 9, min=1, max=5)
    assert bad.value.code == "bad_knob"
    with pytest.raises(crew.CrewRefusal) as unknown:
        await c.knob_get("switchboard.nope")
    assert unknown.value.code == "unknown_knob"


async def test_pin_unpin_and_list(fake, c):
    """054 v1.2: crew's pin; a pin mid-trial ends it and reverts the value."""
    await c.knob_register("switchboard.n", 3, min=1, max=5)
    assert fake.trial("switchboard.n", +1) == 4
    got = await c.knob_get("switchboard.n")
    assert got["trial"]["outcome"] == "running" and got["trial"]["new_value"] == 4
    await c.knob_pin("switchboard.n", "held")
    got = (await c.knob_list())["switchboard.n"]
    assert got["pinned"] is True and got["value"] == 3
    assert got["trial"]["outcome"] == "ended" and got["trial"]["reason"] == "pinned"
    assert fake.trial("switchboard.n", +1) is None
    await c.knob_unpin("switchboard.n")
    assert (await c.knob_get("switchboard.n"))["pinned"] is False
    with pytest.raises(crew.CrewRefusal) as unknown:
        await c.knob_pin("switchboard.nope")
    assert unknown.value.code == "unknown_knob"


async def test_rules_register(fake, c):
    assert await c.rules_register(
        "switchboard", "octo/app", "docs/protocol/protocol.yaml"
    )
    assert not await c.rules_register(
        "switchboard", "octo/app", "docs/protocol/protocol.yaml"
    )
    assert fake.rules() == {"switchboard": {"repo": "octo/app",
                                            "manifest": "docs/protocol/protocol.yaml"}}  # fmt: skip
    with pytest.raises(crew.CrewRefusal) as bad:
        await c.rules_register("switchboard", "octo/app", "../x.yaml")
    assert bad.value.code == "bad_rules"


async def test_metric_put_batch(fake, c):
    n = await c.metric_put_batch(
        {"switchboard.gate_rate": 0.25, "switchboard.tokens_per_merged_pr": 1234567},
        day="2026-11-03",
    )
    assert n == 2
    assert fake.metrics("2026-11-03") == {"switchboard.gate_rate": 0.25,
                                          "switchboard.tokens_per_merged_pr": 1234567.0}  # fmt: skip
    (argv,) = [a for a in fake.commands() if a[:2] == ["metric", "put"]]
    assert argv == ["metric", "put", "--batch", "--json"]  # one call, stdin lines
    with pytest.raises(crew.CrewRefusal) as bad:
        await c.metric_put_batch({"switchboard.ok": 1, "crew.own": 1})
    assert bad.value.code == "bad_metric"
    assert fake.metrics("2026-11-03") == {"switchboard.gate_rate": 0.25,
                                          "switchboard.tokens_per_merged_pr": 1234567.0}  # fmt: skip


async def test_metric_put(fake, c):
    await c.metric_put("switchboard.gate_rate", 0.25, day="2026-11-03")
    await c.metric_put("switchboard.merged", 2)
    await c.metric_put("switchboard.tokens_per_merged_pr", 1234567)  # not 1.23457e+06
    assert fake.metrics("2026-11-03") == {"switchboard.gate_rate": 0.25,
                                          "switchboard.merged": 2.0,
                                          "switchboard.tokens_per_merged_pr": 1234567.0}  # fmt: skip
    with pytest.raises(crew.CrewRefusal):
        await c.metric_put("crew.own", 1)


# end 054 Task 2
