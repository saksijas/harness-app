"""Pair Task 4 (noise fix 2): the Miner merges findings that share a pattern
key (spec §6.4 #2; the audit's 24 Improve deliveries).

The P5a world (the real daemon, synthetic transcripts in a temporary root)
mines through `miner.mine` and stores through `miner.store_findings`, the
two steps the `improve_miner` job runs.

Ways it can fail, written down before the code:
1. ten sessions that each look around without changing anything make ten
   findings, because each read-only run's shape names its own top tools;
2. mining again with more such sessions makes another finding, or drops the
   sessions already counted, or counts a re-mined session twice;
3. the merge is too wide: a different kind of pattern joins the read-only
   finding instead of making its own;
4. a finding the operator already dismissed or started is changed by a
   later mine (it must stay as it is).
"""

import json
from datetime import timedelta
from typing import Any

from switchboard.improve import miner, store
from switchboard.tools import cache_ttl
from tests.e2e.m4_harness import write_world_artifact
from tests.e2e.p5a_harness import ImproveWorld
from tests.e2e.test_p5a_miner import Claude, _write

ARTIFACT = "improve_merge"
# Read-only commands the Miner labels by name; each session's run leads with
# a different pair, so its shape ("read-only: <top 3>") differs. `{f}` is
# the session's own file.
LOOKS = [
    "ls -la src", "cat {f}.py", "grep -rn x src", "find . -name '*.py'",
    "sed -n 1,20p {f}.py", "git log --oneline -n 5", "git branch -a",
    "git remote -v", "git status --short", "git diff --stat",
]  # fmt: skip


def readonly_session(w: ImproveWorld, n: int) -> None:
    """A session of 16 read-only commands and no edit (one read-only run)."""
    sid = f"{n:x}" * 8
    s = Claude(sid[:8] + "-0000-4000-8000-000000000000", w.clock() - timedelta(hours=1))
    f = "mod" + "abcdefghijklm"[n]  # a file of its own: no shared first read
    first, second = LOOKS[n % len(LOOKS)], LOOKS[(n + 1) % len(LOOKS)]
    first, second = first.format(f=f), second.format(f=f)
    for _ in range(8):
        s.bash(first).bash(second)
    _write(w, sid, s.events)


def retry_session(w: ImproveWorld) -> None:
    """Another kind of pattern: the same failing call three times."""
    s = Claude("f0f0f0f0-0000-4000-8000-000000000000", w.clock() - timedelta(hours=1))
    for _ in range(3):
        s.bash("uv run pytest -q tests/test_a.py -x", error="Exit code 1")
    _write(w, "retry", s.events)


def mine(w: ImproveWorld) -> int:
    since = w.clock() - timedelta(days=w.config.settings.improve.transcript_days)
    report = miner.mine([w.transcripts_dir], since=since, prices=cache_ttl.price)
    return w.call(miner.store_findings, w.core, report, now=w.clock())


def findings(w: ImproveWorld) -> list[dict[str, Any]]:
    out = []
    for row in w.findings():
        ev = json.loads(row["evidence_json"])
        out.append({"pattern": ev["pattern"], "state": row["state"],
                    "sessions": ev["sessions"], "ids": ev["session_ids"],
                    "occurrences": ev["occurrences"]})  # fmt: skip
    return out


def test_ten_readonly_sessions_make_one_finding(tmp_path, monkeypatch):
    w = ImproveWorld(tmp_path, monkeypatch)
    w.start()
    try:
        for n in range(10):
            readonly_session(w, n)
        assert mine(w) == 1
        [f] = findings(w)
        assert f["pattern"] == "readonly_run"
        assert f["sessions"] == 10 and len(set(f["ids"])) == 10
        assert f["occurrences"] == 10 * 16
        w.record("1 ten read-only sessions: one finding", findings=findings(w))

        # two more sessions: the same finding grows; the ten are not recounted
        for n in range(10, 12):
            readonly_session(w, n)
        assert mine(w) == 0
        [f] = findings(w)
        assert f["sessions"] == 12 and f["occurrences"] == 12 * 16
        w.record("2 two more: the same finding", findings=findings(w))

        # positive control: another kind of pattern is a finding of its own
        retry_session(w)
        assert mine(w) == 1
        assert sorted(f["pattern"] for f in findings(w)) == [
            "readonly_run", "retry_loop",
        ]  # fmt: skip
        w.record("3 a new pattern: a new finding", findings=findings(w))

        # a dismissed finding is left as it is
        [ro] = [r for r in w.findings() if "readonly_run" in r["evidence_json"]]

        def dismiss() -> None:
            with w.core.tx():
                store.set_state_tx(w.core.conn, ro["id"], "dismissed", now=w.clock())

        w.call(dismiss)
        readonly_session(w, 12)
        assert mine(w) == 0
        [after] = [f for f in findings(w) if f["pattern"] == "readonly_run"]
        assert after["state"] == "dismissed" and after["sessions"] == 12
        w.record("4 dismissed stays as it is", findings=findings(w))
        write_world_artifact(w, ARTIFACT, "readonly")
    finally:
        w.stop()
