"""repolish Task 18: notices are their own message kind (spec §13.2, R10).

Ways it can fail, written before the test:
1. old rows read back without kind (None), new chat rows stay None;
2. a notice recorded twice with Telegram on;
3. an orchestrator reply recorded as a notice;
4. a notice's markup reaching the API unescaped is fine (it is text), but the
   browser flow (Task 26) checks no element is created from it;
5. the migration breaks an existing database (rows written before it).
"""

import json
import os
import sqlite3

from switchboard.core import migrations
from switchboard.core.store import SCHEMA
from tests.e2e.m4_harness import ARTIFACTS
from tests.e2e.rp_harness import RPNoticeWorld

CANARY = 'Account claude-a needs a login <img src=x onerror="alert(1)">'


def _conversation(w: RPNoticeWorld) -> list[list]:
    r = w.api("GET", "/api/conversation?limit=50")
    msgs = r.json()["messages"]
    return [[m["direction"], m["channel"], m["kind"], m["text"][:40]] for m in msgs]


def _run(tmp_path, monkeypatch, telegram: bool) -> dict:
    root = tmp_path / ("tg" if telegram else "web")
    w = RPNoticeWorld(root, monkeypatch, telegram=telegram)
    w.start()
    try:
        w.send_notice(CANARY)
        w.orchestrator_reply("Here is the summary.")
        w.warn_user("The orchestrator session was reset.")
        return {"conversation": _conversation(w), "rows": w.message_rows()}
    finally:
        w.stop()


def _old_database() -> dict:
    """A database at version 11 with a message row: it migrates and the old
    row reads back with kind None."""
    conn = sqlite3.connect(":memory:", isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    older = [m for m in migrations.MIGRATIONS if m[0] <= 11]
    migrations.migrate(conn, older)
    conn.execute(
        "INSERT INTO messages (id, direction, channel, text, question_id, created_at)"
        " VALUES ('m1','orch_to_user','web','old',NULL,'2026-01-01T00:00:00+00:00')"
    )
    migrations.migrate(conn)
    row = conn.execute("SELECT id, kind FROM messages").fetchone()
    return {
        "old_row": [row["id"], row["kind"]],
        "version_ok": migrations.schema_version(conn) >= 12,
    }


def test_rp_notices(tmp_path, monkeypatch):
    out = {
        "web": _run(tmp_path, monkeypatch, False),
        "telegram": _run(tmp_path, monkeypatch, True),
        "migration": _old_database(),
    }
    for name in ("web", "telegram"):
        side = out[name]
        kinds = [row[2] for row in side["conversation"]]
        assert kinds.count("notice") == 2, side
        assert kinds.count(None) == 1, side
        assert len(side["rows"]) == 3, side  # nothing recorded twice
    assert {r[1] for r in out["web"]["rows"]} == {"web"}
    assert {r[1] for r in out["telegram"]["rows"]} == {"telegram"}
    assert out["migration"] == {"old_row": ["m1", None], "version_ok": True}
    rendered = json.dumps(out, indent=2, sort_keys=True) + "\n"
    path = ARTIFACTS / "rp_notices.e2e.json"
    if os.environ.get("SWITCHBOARD_UPDATE_ARTIFACTS") == "1":
        path.write_text(rendered)
    assert path.read_text() == rendered
