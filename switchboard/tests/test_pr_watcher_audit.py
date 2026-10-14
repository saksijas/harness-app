"""P2 Task 10: the PR watcher audit, over synthetic transcripts.

Ways it can fail, written before the code:
1. a session with one `gh pr view` is counted as a watcher, or a loop with
   `sleep` is missed; three plain reads inside 30 min are missed, three
   reads spread over hours are counted;
2. a flaw label is missing (hides errors, first page only, no stop on merge,
   misses inline comments) or appears on the clean watcher;
3. the cost counts a repeated record of one message twice, or includes turns
   after the last watcher call;
4. the markdown holds a token, a $HOME path or command text;
5. the CLI needs a config or the state dir, or writes where it was not told.
"""

import json
import os
import shutil
from datetime import UTC, datetime
from pathlib import Path

import pytest

from switchboard.tools import cache_ttl, pr_watcher_audit
from tests.e2e.m4s_security_harness import run_cli

FIXTURES = Path(__file__).parent / "fixtures" / "pr_audit"
SINCE = datetime(2026, 10, 1, tzinfo=UTC)
TURN_USD = (100 * 2.0 + 1000 * 2.0 * 1.25 + 10000 * 0.2) / 1e6  # sonnet-5-5


@pytest.fixture
def root(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", "/home/fixture")
    dest = tmp_path / "projects"
    shutil.copytree(FIXTURES, dest)
    for f in dest.glob("*.jsonl"):
        os.utime(f, (SINCE.timestamp() + 86400 * 20,) * 2)
    return dest


def run(root):
    return pr_watcher_audit.audit([root], since=SINCE, prices=cache_ttl.price)


def test_counts_labels_and_dollars(root):
    report = run(root)
    assert report.sessions == 3
    by_id = {w.session: w for w in report.watchers}
    assert sorted(by_id) == ["aaaaaaaa", "bbbbbbbb"]
    assert by_id["aaaaaaaa"].flaws == []
    assert by_id["aaaaaaaa"].calls == 2
    assert by_id["aaaaaaaa"].usd == pytest.approx(3 * TURN_USD)
    assert by_id["bbbbbbbb"].flaws == [
        "hides_errors",
        "first_page_only",
        "no_stop_on_merge",
        "misses_inline_comments",
    ]
    assert by_id["bbbbbbbb"].usd == pytest.approx(2 * TURN_USD)
    assert report.usd == pytest.approx(5 * TURN_USD)
    assert report.flaw_counts["hides_errors"] == 1
    assert report.flaw_counts.get("since_window", 0) == 0


def write_session(root, name, calls):
    recs = []
    for i, (ts, cmd) in enumerate(calls):
        block = {
            "type": "tool_use",
            "id": f"t{i}",
            "name": "Bash",
            "input": {"command": cmd},
        }
        recs.append(
            {
                "type": "assistant",
                "timestamp": ts,
                "message": {
                    "id": f"m{i}",
                    "model": "claude-sonnet-5-5",
                    "content": [block],
                    "usage": {"input_tokens": 1},
                },
            }
        )
    path = root / name
    path.write_text("".join(json.dumps(r) + "\n" for r in recs))
    os.utime(path, (SINCE.timestamp() + 86400 * 20,) * 2)


def test_three_reads_in_thirty_minutes_make_a_watcher(root):
    gh = "gh pr checks 9"
    write_session(root, "dddddddd.jsonl", [
        ("2026-10-10T13:00:00Z", gh), ("2026-10-10T13:10:00Z", gh),
        ("2026-10-10T13:29:00Z", gh)])  # fmt: skip
    write_session(root, "eeeeeeee.jsonl", [
        ("2026-10-10T13:00:00Z", gh), ("2026-10-10T15:00:00Z", gh),
        ("2026-10-10T17:00:00Z", gh)])  # fmt: skip
    ids = {w.session for w in run(root).watchers}
    assert "dddddddd" in ids and "eeeeeeee" not in ids


def test_since_window_and_early_stop_and_other_labels(root):
    write_session(root, "ffffffff.jsonl", [
        ("2026-10-10T13:00:00Z",
         "until gh pr checks 9 --watch | grep -q success; do sleep 5; done; exit 0"),
        ("2026-10-10T13:01:00Z", "gh api repos/o/r/pulls/9/comments?since=2026-10-10")
    ])  # fmt: skip
    write_session(root, "gggggggg.jsonl", [
        ("2026-10-10T13:00:00Z",
         "while sleep 5; do gh pr checks 9 --json state | grep -q success"
         " && exit 0; done")
    ])  # fmt: skip
    flaws = {w.session: w.flaws for w in run(root).watchers}
    assert "since_window" in flaws["ffffffff"]
    assert "checks_only" not in flaws["ffffffff"]
    assert "first_page_only" in flaws["ffffffff"]
    assert "stops_early" in flaws["gggggggg"]
    assert "checks_only" in flaws["gggggggg"]


def test_markdown_holds_no_token_path_or_command(root):
    md = pr_watcher_audit.render_markdown(run(root))
    assert "aaaaaaaa" in md and "hides_errors" in md
    for bad in ("ghp_", "/home/fixture", "gh pr", "gh api", "sleep", str(Path.home())):
        assert bad not in md
    assert pr_watcher_audit.redact(
        "x ghp_abcdefghijklmnopqrstuvwxyz0123 /home/fixture/a"
    ) == ("x [redacted] [redacted]/a")


def test_cli_needs_no_config_and_writes_where_told(root, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    code, out, _ = run_cli(
        "audit", "pr-watchers", "--root", str(root), "--days", "100000", "--out", "-"
    )
    assert code == 0 and "aaaaaaaa" in out and "bbbbbbbb" in out
    target = tmp_path / "r" / "audit.md"
    code, out, _ = run_cli(
        "audit",
        "pr-watchers",
        "--root",
        str(root),
        "--days",
        "100000",
        "--out",
        str(target),
    )
    assert code == 0 and target.read_text().startswith("# PR watcher audit")
