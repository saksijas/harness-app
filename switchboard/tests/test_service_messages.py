"""Messages, kv bookkeeping and generic events.

Failure modes pinned here:
1. a Telegram reply cannot be traced back to its question;
2. the same external id in another channel matches;
3. an unknown direction is stored silently;
4. same-second messages come back in random order;
5. an M1 database lacks the kv table;
6. set_kv does not overwrite.
"""

import sqlite3

import pytest

from switchboard.core.service import Core, NotFound
from switchboard.core.store import connect


def test_record_and_find_messages(core: Core) -> None:
    m = core.record_message("core_to_user", "telegram", "Colour?", question_id="q_1")
    assert m.external_id is None and m.question_id == "q_1"
    core.set_message_external_id(m.id, "101")
    assert core.message_by_external_id("telegram", "101") == core.get_message(m.id)
    assert core.message_by_external_id("web", "101") is None
    found = core.question_message("q_1", "telegram")
    assert found is not None and found.id == m.id
    assert core.question_message("q_1", "web") is None


def test_unknown_direction_is_rejected(core: Core) -> None:
    with pytest.raises(ValueError, match="direction"):
        core.record_message("orch_to_usr", "telegram", "x")
    assert core.recent_messages() == []


def test_external_id_for_missing_message(core: Core) -> None:
    with pytest.raises(NotFound):
        core.set_message_external_id("m_nope", "1")
    with pytest.raises(NotFound):
        core.get_message("m_nope")


def test_recent_messages_newest_first(core: Core) -> None:
    a = core.record_message("user_to_orch", "telegram", "a")
    b = core.record_message("orch_to_user", "telegram", "b")
    assert [m.id for m in core.recent_messages()] == [b.id, a.id]
    assert [m.id for m in core.recent_messages(limit=1)] == [b.id]


def test_kv_upsert_delete_and_reconnect(tmp_path) -> None:
    core = Core(connect(tmp_path / "db.sqlite"))
    assert core.get_kv("k") is None
    core.set_kv("k", "1")
    core.set_kv("k", "2")
    core.conn.close()
    core = Core(connect(tmp_path / "db.sqlite"))
    assert core.get_kv("k") == "2"
    core.set_kv("k", None)
    assert core.get_kv("k") is None
    core.set_kv("missing", None)  # deleting nothing is fine


def test_record_event(core: Core) -> None:
    core.record_event(
        "orchestrator", "orchestrator", "orchestrator.session_reset", reason="x"
    )
    [event] = core.events_for("orchestrator", "orchestrator")
    assert event["kind"] == "orchestrator.session_reset" and event["reason"] == "x"


def test_m1_database_gains_kv(tmp_path) -> None:
    path = tmp_path / "m1.sqlite"
    old = sqlite3.connect(path)
    old.execute(
        "CREATE TABLE messages (id TEXT PRIMARY KEY, direction TEXT NOT NULL,"
        " channel TEXT NOT NULL, text TEXT NOT NULL, question_id TEXT,"
        " external_id TEXT, created_at TEXT NOT NULL)"
    )
    old.commit()
    old.close()
    core = Core(connect(path))
    core.set_kv("telegram.offset", "9")
    assert core.get_kv("telegram.offset") == "9"
