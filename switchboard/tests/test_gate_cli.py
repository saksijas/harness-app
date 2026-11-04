"""034 Task 4: `switchboard gate [--json]` (gate_cli.py; spec 2026-11-03-034).

Failure modes, written before the code (AGENTS.md):
1. the CLI's text differs from Telegram's (one text form, `gate.text`);
2. `--json` is not the API's shape;
3. a missing database is a traceback instead of one line and exit 2.
"""

import json

from switchboard import cli
from switchboard.core import gate
from switchboard.core.service import Core
from switchboard.core.store import connect
from tests.test_cli import write_config

PR = "https://github.com/octo/app/pull/7"


def test_text_and_json(tmp_path, capsys):
    cfg = write_config(tmp_path)
    db = tmp_path / "sb.db"
    core = Core(connect(db))
    gate.record(core, "G2", "pass", evidence_url=PR, by="operator", via="web")
    expected = gate.text(core)
    core.conn.close()
    assert cli.main(["gate", "--config", str(cfg)]) == 0
    out = capsys.readouterr().out
    assert out.strip() == expected
    assert out.startswith("Gate 1/8 (not passed)")
    assert "✓ G2 Chat sessions: pass" in out and PR in out
    assert "· G1 Jam round trip on a real repo: not recorded" in out
    assert "Interrupts today: 0 (target ≤ 5)" in out
    assert cli.main(["gate", "--json", "--config", str(cfg)]) == 0
    doc = json.loads(capsys.readouterr().out)
    assert (doc["passed"], doc["total"]) == (1, 8)
    assert doc["interrupts"]["target"] == 5


def test_no_database(tmp_path, capsys):
    cfg = write_config(tmp_path)
    assert cli.main(["gate", "--config", str(cfg)]) == 2
    assert "no database" in capsys.readouterr().err
