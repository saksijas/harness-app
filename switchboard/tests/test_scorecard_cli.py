"""054 Task 1: `switchboard scorecard [--day D] [--json]` (scorecard_cli.py).

Failure modes, written before the code (AGENTS.md):
1. the CLI's text is not `scorecard.text` of the same day;
2. `--json` is not the scorecard's fields, or `--day` is ignored;
3. a bad day or a missing database is a traceback, not one line and exit 2.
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
    core = Core(connect(tmp_path / "sb.db"))
    gate.record(core, "G2", "pass", evidence_url=PR, by="operator", via="web")
    core.conn.close()
    assert cli.main(["scorecard", "--config", str(cfg)]) == 0
    out = capsys.readouterr().out
    assert out.startswith("Scorecard ") and "Gate 1/8" in out
    assert (
        cli.main(["scorecard", "--json", "--day", "2026-01-01", "--config", str(cfg)])
        == 0
    )
    doc = json.loads(capsys.readouterr().out)
    assert doc["day"] == "2026-01-01"
    assert (doc["gate_passed"], doc["gate_total"]) == (0, 8)  # recorded later
    assert doc["metrics"]["switchboard.gate_total"] == 8


def test_bad_day_and_no_database(tmp_path, capsys):
    cfg = write_config(tmp_path)
    assert cli.main(["scorecard", "--config", str(cfg)]) == 2
    assert "no database" in capsys.readouterr().err
    Core(connect(tmp_path / "sb.db")).conn.close()
    assert cli.main(["scorecard", "--day", "yesterday", "--config", str(cfg)]) == 2
    assert "YYYY-MM-DD" in capsys.readouterr().err
