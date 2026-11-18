"""088 T7: the refresh job, what it sends, and the Telegram card buttons."""

from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from switchboard.config import CrewPlatformSettings
from switchboard.core import crew_platform_store as store
from switchboard.core import sittings
from switchboard.core.crew_platform import (
    CrewPlatformError,
    NeedItem,
    NeedsDoc,
)
from switchboard.core.service import Core
from switchboard.core.store import connect
from switchboard.jobs import crew_platform_jobs as jobs
from switchboard.prwatch import notices
from tests.telegram_fakes import CHAT, make_env

ET = sittings.ET
DAY = (2026, 11, 17)  # a Tuesday


def at(h, mi=0):
    return datetime(*DAY, h, mi, tzinfo=ET)


def item(kind="T2", ask="c-1", **kw):
    base = {
        "person": "Mustafa", "issue": "JO-1", "kind": kind, "question": "Ship it?",
        "askId": ask, "default": "no" if kind != "T2" else None,
    }  # fmt: skip
    return NeedItem.model_validate({**base, **kw})


def doc(*items, unread=()):
    return NeedsDoc.model_validate(
        {
            "asOf": "2026-11-17T10:00:00Z", "since": "2026-11-16T10:00:00Z",
            "nextSitting": "2026-11-17T22:00:00Z",
            "items": [i.model_dump(by_alias=True) for i in items],
            "unread": list(unread),
        }
    )  # fmt: skip


class FakePlatform:
    def __init__(self, *docs):
        self.docs = list(docs)
        self.calls = []

    async def needs(self, person, open_=True):
        self.calls.append(person)
        got = self.docs.pop(0) if len(self.docs) > 1 else self.docs[0]
        if isinstance(got, Exception):
            raise got
        return got


@pytest.fixture
def world(tmp_path):
    now = [at(11)]
    core = Core(connect(tmp_path / "db.sqlite"), clock=lambda: now[0])
    posted = []
    notices.bind_poster(core, lambda mid, buttons: posted.append((mid, buttons)))
    config = SimpleNamespace(
        settings=SimpleNamespace(
            base_url="https://box.ts.net",
            crew_platform=CrewPlatformSettings(
                enabled=True, repo="platform", person="Mustafa"
            ),
            db_path=Path(tmp_path / "sb.db"),
        )
    )
    return SimpleNamespace(core=core, now=now, posted=posted, config=config)


def cards(w):
    return [m for m, _b in w.posted if "Ship it?" in w.core.get_message(m).text]


async def run(w, platform, when):
    w.now[0] = when
    await jobs.refresh(w.core, when, w.config, platform)


async def test_refresh_saves_and_sends_once(world):
    # deliberate change (088 T8 follow-up): every slice is read, so the desk
    # can show anyone's; only the configured person's goes to Telegram
    platform = FakePlatform(doc(item(), item(ask="c-2", person="Dhaval")))
    await run(world, platform, at(11))
    await run(world, platform, at(11, 10))
    assert platform.calls == [None, None]
    assert len(cards(world)) == 1
    assert store.mark_sent(world.core, "c-2", "T2")  # Dhaval's: never sent
    assert store.latest(world.core)[0].items[0].ask_id == "c-1"


async def test_partial_snapshot_sends_nothing(world):
    platform = FakePlatform(doc(item(), unread=["the alarms: unreadable"]))
    await run(world, platform, at(11))
    assert world.posted == []
    assert store.latest(world.core)[0].unread == ["the alarms: unreadable"]
    assert store.mark_sent(world.core, "c-1", "T2")  # still unsent


async def test_quiet_holds_until_0600(world):
    platform = FakePlatform(doc(item()))
    await run(world, platform, at(23, 30))
    await run(world, platform, at(5, 50))
    assert world.posted == []
    await run(world, platform, at(6, 0))
    assert len(cards(world)) == 1


async def test_failed_refresh_keeps_last_snapshot(world):
    platform = FakePlatform(
        doc(item()), CrewPlatformError("host: credential SLACK_USER_TOKEN", 2)
    )
    await run(world, platform, at(11))
    await run(world, platform, at(11, 10))
    snap, _as_of, stale = store.latest(world.core)
    assert snap.items[0].ask_id == "c-1"
    assert stale is not None


# 088 R1
async def test_protocol_changed_saves_failed_snapshot(world, tmp_path):
    import shutil
    import sys

    from switchboard.core.crew_platform import CrewPlatform

    repo = tmp_path / "platform"
    (repo / "scripts" / "crew").mkdir(parents=True)
    fake = Path(__file__).parent / "fixtures" / "fake_crew_contract.py"
    shutil.copy(fake, repo / "scripts" / "crew" / "crew.py")
    (repo / ".fake_crew.json").write_text('{"missing": ["need_asks"]}')
    settings = CrewPlatformSettings(python=Path(sys.executable))
    plat = CrewPlatform(settings, repo, tmp_path / "state")
    await run(world, plat, at(11))
    row = world.core.conn.execute(
        "SELECT ok, reason FROM crew_needs_snapshots ORDER BY id DESC LIMIT 1"
    ).fetchone()
    assert (row["ok"], row["reason"]) == (0, "protocol changed: need_asks")
    assert world.posted == []
    assert not (repo / ".fake_called").exists()


# end 088 R1


async def test_sitting_summary_once_per_sitting(world):
    platform = FakePlatform(doc(item(), item("T1-past", "c-2"), item("decided", "c-3")))
    await run(world, platform, at(10, 5))
    await run(world, platform, at(10, 20))
    texts = [
        world.core.get_message(mid).text
        for mid, _b in world.posted
        if "open Crew desk" in world.core.get_message(mid).text
        and "T2 ·" in world.core.get_message(mid).text
    ]
    assert len(texts) == 1
    assert texts[0].startswith("Mustafa: 1 T2 · 1 T1 · 1 decided · open Crew desk")
    assert texts[0].endswith("\nhttps://box.ts.net/crew/asks")  # 089: the asks moved
    await run(world, platform, at(17, 5))
    assert sum("T2 ·" in world.core.get_message(m).text for m, _ in world.posted) == 2


def cw_update(verb, ask, message_id=100):
    return {
        "update_id": 1,
        "callback_query": {
            "id": "cb1", "from": {"id": CHAT}, "data": f"cw:{verb}:{ask}",
            "message": {
                "message_id": message_id, "chat": {"id": CHAT, "type": "private"}
            },
        },
    }  # fmt: skip


async def test_callback_def_on_t2_refused(tmp_path, config):
    env = make_env(tmp_path, config)
    store.save_snapshot(env.core, env.core.now(), doc(item("T2", "c-9")), None)
    started = []
    env.core.start_job = lambda *a, **k: started.append(a)
    await env.channel.handle_update(cw_update("def", "c-9"))
    assert env.api.acks == [("cb1", "A T2 ask has no default")]
    assert started == []


# 088 R2 (R1 follow-up): an alarm or a decided line has no ask comment id;
# it gets a key from its text, so an alarm reaches Telegram once
async def test_alarm_without_ask_id_sent_once(world):
    alarm = item("alarm", None, question="alarm · not-restarted: b1", default=None)
    other = item("alarm", None, question="alarm · not-restarted: b2", default=None)
    platform = FakePlatform(doc(alarm, other))
    await run(world, platform, at(11))
    await run(world, platform, at(11, 10))
    texts = [world.core.get_message(m).text for m, _b in world.posted]
    assert sum("not-restarted: b1" in t for t in texts) == 1
    assert sum("not-restarted: b2" in t for t in texts) == 1
    from switchboard.channels import crew_cards

    key = crew_cards.ask_key(alarm)
    assert key.startswith("alarm:") and len(key) == len("alarm:") + 12
    assert key == crew_cards.ask_key(alarm.model_copy())  # stable
    assert crew_cards.ask_key(other) != key
