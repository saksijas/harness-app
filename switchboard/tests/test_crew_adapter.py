"""052 Task 1: the crew adapter (core/crew.py) against the fake crew.

Ways it can fail, written before the code:
1. a refusal (exit 2) is taken for crew being down, or the reverse;
2. a hanging crew blocks the daemon past timeout_s;
3. the daemon's environment (tokens) leaks into crew's;
4. a status format the parser does not know is read as "all clear";
5. join's session id is not found in its output, or the hook gets installed.
"""

# ruff: noqa: E501 (STATUS is crew's output, byte for byte)

import os

import pytest

from switchboard.config import CrewSettings
from switchboard.core import crew
from tests.crew_fixtures import fake_crew

STATUS = """drain: ON (by saksijas at 2026-11-03T20:00:00+00:00): night: late
stop-all: off

sessions:
  builder-00a1b2   builder  main       saksijas/harness-app     WIP 1/2  claims #12  seen 2026-11-03T20:00:00+00:00
  reviewer-00c3d4  reviewer -          -                        WIP 0/2  claims -  seen 2026-11-03T20:00:00+00:00

captain queue (2):
  1. #45 saksijas/harness-app  migration: switchboard/src/switchboard/core/migrations.py
  2. #47 saksijas/harness-app  stacked on crew/12

sizing: no tick yet

knob trial: none running
"""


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
    assert [(x.id, x.role, x.account, x.wip, x.cap) for x in s.sessions] == [
        ("builder-00a1b2", "builder", "main", 1, 2),
        ("reviewer-00c3d4", "reviewer", "-", 0, 2),
    ]
    assert s.captain[0] == crew.CaptainItem(
        1, 45, "saksijas/harness-app",
        "migration: switchboard/src/switchboard/core/migrations.py",
    )  # fmt: skip
    assert s.captain[1].reason == "stacked on crew/12"


def test_unparseable_status_is_unavailable():
    with pytest.raises(crew.CrewUnavailable, match="could not read"):
        crew.parse_status("this is not crew status output\n")
    bad_row = STATUS.replace("WIP 1/2", "WIP one")
    with pytest.raises(crew.CrewUnavailable):
        crew.parse_status(bad_row)


async def test_status_through_the_binary(fake, c):
    fake.set(stop_all={"by": "saksijas", "at": "t", "reason": ""})
    s = await c.status()
    assert s.drain is None and s.stop_all == crew.Flag("saksijas", "t", None)
    fake.set(garbage=True)
    with pytest.raises(crew.CrewUnavailable):
        await c.status()


async def test_join_returns_the_session_without_the_hook(fake, c):
    sid = await c.join("builder", "main", "saksijas/harness-app")
    assert sid == "builder-000001"
    argv = fake.commands()[-1]
    assert argv[:1] == ["join"] and "--no-install" in argv
    assert argv[argv.index("--role") + 1] == "builder"
    assert argv[argv.index("--account") + 1] == "main"


async def test_refusal_is_not_unavailable(fake, c):
    sid = await c.join("builder", "main", "o/r")
    fake.set(refuse={"claim": "2 PRs waiting: review or restack one (`crew status`)"})
    with pytest.raises(crew.CrewRefusal) as got:
        await c.claim(sid, 12, "o/r", "sb/t1")
    assert str(got.value) == "2 PRs waiting: review or restack one (`crew status`)"
    call = fake.calls()[-1]
    assert call["session"] == sid
    assert call["argv"] == ["claim", "12", "--repo", "o/r", "--branch", "sb/t1"]


async def test_broken_and_missing_are_unavailable(fake, c, tmp_path):
    fake.set(broken=True)
    with pytest.raises(crew.CrewUnavailable, match="exit 1"):
        await c.drain("x")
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
    assert calls[-1]["argv"] == ["stop", "--reason", "done"]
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
    fake.set(captain=[{"number": 45, "repo": "o/r", "reason": "migration: m.py"}])
    assert await c.captain() == [crew.CaptainItem(1, 45, "o/r", "migration: m.py")]


def test_version_sync(fake, c):
    assert c.version_sync() == "crew 0.1.0"
