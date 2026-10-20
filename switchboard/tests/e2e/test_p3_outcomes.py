"""P3 Task 8: prompt-digest labels on runs and review outcomes at read time.

Ways it can fail, written before the code:
1. a run's `run.created` event carries no digest (or an empty one), so an
   outcome cannot be traced to the prompts that produced it;
2. the digest does not change when a prompt file, `prompting.py` or a persona
   row changes (every prompt edit would share one score), or changes when
   nothing did (noise);
3. a finding is counted as fixed when the builder disputed it and the
   re-review dropped it (a dismissed finding read as a win), or one still open
   is counted as fixed;
4. a finding of a verdict that never went into a correction is counted as
   posted (an approved review has none, and a stale verdict never reached the
   builder);
5. an operator override (the cap question answered `publish_draft`) is read as
   still open;
6. the table or CLI writes to the live database, or mislabels runs made before
   the digest existed.
"""

import json
import shutil
from datetime import UTC, datetime

from switchboard.evals import digests, outcomes
from switchboard.workflow import records
from tests.e2e.m4_harness import (
    CHANGE,
    QUEUE_PY,
    Agents,
    World,
    open_run,
    packet,
    to_build,
)
from tests.e2e.m4s_security_harness import run_cli

P1 = packet("p1", "core/queue.py", (3, 4), "An unlocked task must answer 202.")
P2 = packet("p2", "tests/test_queue.py", (1, 2), "The test imports a private name.")
P3 = packet("p3", "core/queue.py", (1, 2), "The module has no docstring.")
FIXED_QUEUE_PY = QUEUE_PY + "\n\nUNLOCKED = 202\n"


def _suffixes(rows: list[dict]) -> list[list[str]]:
    return [[r["finding"].split("/")[-1], r["outcome"]] for r in rows]


def test_digest_changes_with_prompt_files(tmp_path):
    """Scenario: the digest follows prompt files and prompting.py only."""
    wf = tmp_path / "workflow"
    (wf / "prompts").mkdir(parents=True)
    shutil.copy(digests._WORKFLOW / "prompts" / "build-v1.md", wf / "prompts")
    (wf / "prompting.py").write_text("X = 1\n")
    base = digests.prompt_files_digest(workflow_dir=wf)
    assert base == digests.prompt_files_digest(workflow_dir=wf)
    (wf / "prompts" / "build-v1.md").write_text("changed\n")
    edited = digests.prompt_files_digest(workflow_dir=wf)
    assert edited != base
    (wf / "prompting.py").write_text("X = 2\n")
    assert digests.prompt_files_digest(workflow_dir=wf) != edited
    assert digests.prompt_files_digest().startswith("sha256:")
    # a persona never enters the prompt digest, only its own digest
    assert digests.persona_digest("a") != digests.persona_digest("b")


def test_since_bounds_the_read(tmp_path, monkeypatch):
    """Scenario: an old verdict outside the window is not read; a naive
    timestamp row does not raise."""
    w = World(tmp_path, monkeypatch)
    w.start()
    try:
        a = Agents(w)
        seen: set[str] = set()
        _, brun = to_build(w, a, seen)
        a.build(brun, files=CHANGE, message="queue: 409 for a locked task")
        a.finish(brun)
        _, rrun = open_run(w, "review", seen)
        a.review(rrun, verdict="corrections_required", packets=[P1])
        a.finish(rrun)
        open_run(w, "build", seen)
        conn = w.core.conn
        vid = conn.execute("SELECT id FROM verdicts").fetchone()["id"]
        assert len(w.call(outcomes.review_outcomes, w.core, since=None)) == 1
        # naive stored timestamp, inside the window: still read, no TypeError
        conn.execute("UPDATE verdicts SET created_at = '2026-10-10T10:00:00'")
        since = datetime(2026, 10, 1, tzinfo=UTC)
        assert len(w.call(outcomes.review_outcomes, w.core, since=since)) == 1
        naive = datetime(2026, 10, 1)
        assert len(w.call(outcomes.review_outcomes, w.core, since=naive)) == 1
        # an old verdict outside the window is dropped
        conn.execute("UPDATE verdicts SET created_at = '2026-01-01T10:00:00+00:00'")
        assert w.call(outcomes.review_outcomes, w.core, since=since) == []
        assert vid
        w.record("since bounds the read", old_dropped=True, naive_row_read=True)
    finally:
        w.stop()
    w.write_artifact("p3_outcomes_since")


def test_outcomes_and_labels(tmp_path, monkeypatch):
    w = World(tmp_path, monkeypatch)
    w.start()
    try:
        a = Agents(w)
        seen: set[str] = set()
        _, brun = to_build(w, a, seen)
        a.build(brun, files=CHANGE, message="queue: 409 for a locked task")
        a.finish(brun)
        _, rrun = open_run(w, "review", seen)
        a.review(rrun, verdict="corrections_required", packets=[P1, P2, P3])
        a.finish(rrun)

        # 1. every agent run carries both labels on its run.created event
        labels = []
        for run_id in (brun["id"], rrun["id"]):
            row = w.core.conn.execute(
                "SELECT data_json FROM events WHERE subject_id = ?"
                " AND kind = 'run.created'",
                (run_id,),
            ).fetchone()
            labels.append(json.loads(row["data_json"]))
        for d in labels:
            assert d["prompt_digest"].startswith("sha256:")
            assert d["persona_digest"].startswith("sha256:")
        persona = w.core.get_run(rrun["id"]).persona_json
        assert labels[1]["prompt_digest"] == digests.prompt_files_digest()
        assert labels[1]["persona_digest"] == digests.persona_digest(persona)
        assert labels[0]["persona_digest"] != labels[1]["persona_digest"]
        # R4: different personas, one prompt digest
        assert labels[0]["prompt_digest"] == labels[1]["prompt_digest"]

        # 2. nothing is posted until the verdict went into a correction (it
        # has: the correction build is open)
        _, crun = open_run(w, "build", seen)
        vd1 = w.call(
            records.verdicts_of,
            w.core,
            w.call(records.candidates_of, w.core, w.wf_id)[0].id,
        )[0]
        refs = [f"{vd1.id}/p1", f"{vd1.id}/p2", f"{vd1.id}/p3"]
        rows = w.call(outcomes.review_outcomes, w.core, since=None)
        assert _suffixes(rows) == [["p1", "posted"], ["p2", "posted"], ["p3", "posted"]]
        assert {r["prompt_digest"] for r in rows} == {labels[1]["prompt_digest"]}

        # 3. p1 fixed, p2 disputed, p3 claimed fixed; the re-review resolves
        # p1 and p2 and leaves p3 unresolved -> a second correction.
        a.build(
            crun,
            files={"core/queue.py": FIXED_QUEUE_PY},
            message="queue: name the unlocked status",
            addressed=[
                {"packet_id": refs[0], "status": "fixed", "note": "named it"},
                {"packet_id": refs[1], "status": "disputed", "note": "public name"},
                {"packet_id": refs[2], "status": "fixed", "note": "docstring"},
            ],
        )
        a.finish(crun)
        _, r2run = open_run(w, "review", seen)
        resolved = [
            {"packet_id": refs[0], "status": "resolved", "note": ""},
            {"packet_id": refs[1], "status": "resolved", "note": "dispute accepted"},
            {"packet_id": refs[2], "status": "unresolved", "note": "still missing"},
        ]
        a.review(r2run, verdict="corrections_required", packets=[], resolved=resolved)
        a.finish(r2run)
        # gate: the same unresolved blocker after two rounds is a stuck
        # question now (stuck_repeat, Pair Task 2), not a second correction;
        # p3 is carried into it and stays open
        stuck = w.wait(
            lambda: w.call(
                lambda: w.core.conn.execute(
                    "SELECT body_json FROM workflow_questions WHERE workflow_id = ?"
                    " AND kind = 'failure' AND status = 'pending'",
                    (w.wf_id,),
                ).fetchone()
            ),
            "the stuck question",
        )
        body = json.loads(stuck["body_json"])
        assert body["error_kind"] == "stuck_repeat"
        assert [p["id"] for p in body["packets"]] == [refs[2]]
        rows = w.call(outcomes.review_outcomes, w.core, since=None)
        assert _suffixes(rows) == [
            ["p1", "fixed"],
            ["p2", "dismissed"],  # the re-review dropped what the builder disputed
            ["p3", "posted"],  # still open: it went to a second correction
        ]
        table = outcomes.by_prompt(rows)
        counts = [(t["posted"], t["fixed"], t["dismissed"], t["total"]) for t in table]
        assert counts == [(1, 1, 1, 3)]

        # 4. `since` in the future drops every finding
        later = datetime(2030, 1, 1, tzinfo=UTC)
        assert w.call(outcomes.review_outcomes, w.core, since=later) == []

        # 5. the CLI prints the table from a read-only connection
        before = w.core.conn.execute("PRAGMA data_version").fetchone()[0]
        code, out, err = run_cli(
            "eval", "outcomes", "--since", "3650d", "--config", str(w.cfg)
        )
        assert (code, err) == (0, ""), (out, err)
        lines = out.splitlines()
        assert lines[0].split() == [
            *["prompt", "digest", "posted", "fixed", "dismissed", "total"]
        ]
        assert lines[1].split()[1:] == ["1", "1", "1", "3"]
        assert lines[1].startswith(labels[1]["prompt_digest"][:23])
        assert w.core.conn.execute("PRAGMA data_version").fetchone()[0] == before
        code, _, err = run_cli(
            "eval", "outcomes", "--since", "soon", "--config", str(w.cfg)
        )
        assert code == 2 and "--since" in err

        # 6. an operator override: p3's cap question answered publish_draft
        # reads as dismissed; a pre-label run is "unlabelled".
        w.core.conn.execute(
            "INSERT INTO workflow_questions (id, workflow_id, kind, body_json,"
            " status, answer_json, created_at) VALUES ('q_x', ?, 'failure', ?,"
            " 'answered', ?, '2026-10-05T10:00:00+00:00')",
            (
                w.wf_id,
                json.dumps(
                    {
                        "plan": {
                            "publish_draft": {
                                "input": {"unresolved": [{"ref": refs[2]}]}
                            }
                        }
                    }
                ),
                json.dumps({"action": "publish_draft"}),
            ),
        )
        w.core.conn.execute(
            "UPDATE events SET data_json = '{}' WHERE subject_id = ?"
            " AND kind = 'run.created'",
            (rrun["id"],),
        )
        rows = w.call(outcomes.review_outcomes, w.core, since=None)
        assert _suffixes(rows)[2] == ["p3", "dismissed"]
        assert {r["prompt_digest"] for r in rows} == {outcomes.UNLABELLED}

        w.record(
            "labels and outcomes",
            run_labels=[sorted(d) for d in labels],
            prompt_digest_is_prompt_files_digest=True,
            outcomes=[*_suffixes(rows[:2]), ["p3", "dismissed (operator override)"]],
            table_before_override=[1, 1, 1, 3],
            cli_header=lines[0].split(),
        )
    finally:
        w.stop()
    w.write_artifact("p3_outcomes")
