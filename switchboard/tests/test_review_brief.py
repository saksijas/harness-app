"""Review-outcome learning Task 3: the weekly brief (review_gh/brief.py,
review_cli.py, GET /api/review/learning; spec D7, D8).

Failure modes, written before the code (AGENTS.md):
1. the brief counts another week's rows;
2. the patterns are not grouped (severity on file kind) or have no PR link;
3. the brief suggests it changed an instruction (it never does);
4. a bad --week is accepted, or --out writes somewhere else;
5. an empty week divides by zero.
"""

from datetime import UTC, datetime

import pytest
from fastapi.testclient import TestClient

from switchboard.review_gh import brief

NOW = datetime(2026, 11, 4, 12, tzinfo=UTC)  # ISO week 2026-W45


def _row(core, number, n, outcome, kind, runtime, at="2026-11-03T10:00:00+00:00"):
    core.conn.execute(
        "INSERT INTO review_outcomes (slug, number, n, task_id, outcome,"
        " resolution, late, late_basis, severity, file_kind, source, path, text,"
        " round, reviewer_agent, reviewer_runtime, reviewer_account, fallback,"
        " ended, pr_url, recorded_at) VALUES ('o/r', ?, ?, 't', ?, ?, 0, 'git',"
        " 'Minor', ?, 'reviewer', 'a.py', ?, 1, 'a', ?, NULL, 0, 'merged', ?, ?)",
        (number, n, outcome, "fixed" if outcome == "late" else outcome, kind,
         f"text {number}.{n}", runtime, f"https://github.com/o/r/pull/{number}",
         at),
    )  # fmt: skip


def _seed(core):
    with core.tx():
        _row(core, 1, 1, "withdrawn", "test", "codex")
        _row(core, 1, 2, "withdrawn", "test", "codex")
        _row(core, 2, 1, "withdrawn", "code", "claude")
        _row(core, 2, 2, "late", "code", "claude")
        _row(core, 2, 3, "fixed", "code", "claude")
        _row(core, 3, 1, "withdrawn", "docs", "codex", at="2026-10-20T00:00:00+00:00")
        core.conn.execute(
            "INSERT INTO review_conversations (slug, number, task_id, rounds, ended,"
            " reviewer_runtime, review_tokens, merged, pr_url, recorded_at)"
            " VALUES ('o/r', 2, 't', 2, 'merged', 'claude', 500, 1, 'u',"
            " '2026-11-03T10:00:00+00:00')"
        )
    core.clock = lambda: NOW


def test_week_bounds():
    week, start, end = brief.week_bounds(None, NOW)
    assert week == "2026-W45" and start.isoformat().startswith("2026-11-02")
    assert (end - start).days == 7
    assert brief.week_bounds("2026-W44", NOW)[1].isoformat().startswith("2026-10-26")
    with pytest.raises(ValueError):
        brief.week_bounds("2026-45", NOW)


def test_brief_groups_and_links(core):
    _seed(core)
    got = brief.build(core)
    assert got["week"] == "2026-W45"
    assert got["counts"] == {
        "total": 5, "fixed": 1, "withdrawn": 3, "stood": 0, "late": 1,
    }  # fmt: skip
    top = got["withdrawn"][0]
    assert top["pattern"] == "Minor on test" and top["count"] == 2
    assert top["examples"][0]["pr_url"] == "https://github.com/o/r/pull/1"
    assert [p["pattern"] for p in got["late"]] == ["Minor on code"]
    assert got["runtimes"]["codex"]["fp_rate"] == 1.0
    assert got["runtimes"]["claude"]["miss_rate"] == round(1 / 3, 4)
    assert got["runtimes"]["claude"]["rounds_per_pr"] == 2.0
    assert got["runtimes"]["claude"]["tokens_per_merged_pr"] == 500
    text = brief.markdown(got)
    assert "# Review learning, 2026-W45" in text
    assert "https://github.com/o/r/pull/2" in text and "finding #2" in text
    assert brief.NOTE in text
    assert "docs" not in text.split("## Top late")[0].split("## Top withdrawn")[1]


def test_empty_week(core):
    core.clock = lambda: NOW
    got = brief.build(core)
    assert got["counts"]["total"] == 0 and got["runtimes"] == {}
    assert "No review conversation ended this week." in brief.markdown(got)


def test_cli_prints_and_writes(core, config, tmp_path, capsys, monkeypatch):
    from switchboard import review_cli

    _seed(core)
    monkeypatch.setattr("switchboard.grants_cli._core", lambda config: core)
    out = tmp_path / "docs" / "protocol" / "learning" / "2026-W45.md"
    cfg = ["--config", str(tmp_path / "c.yaml")]
    args = review_cli.parse(["learn", "--week", "2026-W45", "--out", str(out), *cfg])
    assert review_cli.run(args, config) == 0
    assert out.read_text().startswith("# Review learning, 2026-W45")
    assert "Minor on test" in capsys.readouterr().out
    bad = review_cli.parse(["learn", "--week", "W45", *cfg])
    assert review_cli.run(bad, config) == 2


def test_api(harness):
    from tests.test_spend_api import client_for
    from tests.test_stream import H

    _seed(harness.core)
    client: TestClient = client_for(harness.manager)
    got = client.get("/api/review/learning", params={"week": "2026-W45"}, headers=H)
    assert got.status_code == 200, got.text
    assert got.json()["counts"]["withdrawn"] == 3
    bad = client.get("/api/review/learning", params={"week": "x"}, headers=H)
    assert bad.status_code == 422
