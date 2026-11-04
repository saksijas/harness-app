"""052 Task 4: Telegram /drain, /undrain, /stopall, /stopall off.

Ways it can fail: crew off answers as if it acted; a control is not recorded
as the operator via Telegram; /stopall does not interrupt; a bad argument
stops everything; crew down is silent; the help does not list them."""

import pytest

from switchboard.channels.telegram import HELP
from tests.crew_fixtures import fake_crew
from tests.telegram_fakes import CHAT, make_env


@pytest.fixture
def fake(tmp_path):
    return fake_crew(tmp_path / "crew")


async def say(env, text, uid=1):
    msg = {"message_id": 5 + uid, "chat": {"id": CHAT, "type": "private"},
           "from": {"id": CHAT}, "text": text}  # fmt: skip
    env.api.sent.clear()
    await env.channel.handle_update({"update_id": uid, "message": msg})
    await env.channel.flush()
    [sent] = env.api.sent
    return sent["text"]


async def test_off(tmp_path, config, fake):
    env = make_env(tmp_path, config)
    assert await say(env, "/drain") == "crew is off (crew.enabled: false)."
    assert fake.calls() == []
    assert "/drain [reason], /undrain, /stopall" in HELP


async def test_controls(tmp_path, config, fake):
    config.settings.crew = fake.settings
    env = make_env(tmp_path, config)
    run = await env.manager.start_task(env.core.create_task("T", "app").id)
    assert await say(env, "/drain going to bed", 1) == "drain is on: no new claims"
    assert fake.state["drain"]["reason"] == "going to bed"
    assert await say(env, "/undrain", 2) == "drain is off"
    assert (await say(env, "/stopall now", 3)).startswith("Use /stopall")
    assert fake.state.get("stop_all") is None
    assert (await say(env, "/stopall", 4)).startswith("stop-all is on")
    assert env.fake.interrupted == [run.id]
    assert await say(env, "/stopall off", 5) == "stop-all is off"
    ev = env.core.events_for("crew", "fleet")
    assert [e["action"] for e in ev] == ["drain", "undrain", "stop_all", "stop_all_off"]
    assert {e["via"] for e in ev} == {"telegram"}
    fake.set(broken=True)
    assert (await say(env, "/drain", 6)).startswith("Not done: crew unavailable")
