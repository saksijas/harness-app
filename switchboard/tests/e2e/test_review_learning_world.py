"""Review-outcome learning Task 4, the E2E world (spec 2026-11-04-review-
outcome-learning Tests): a 055 review conversation on the real daemon
(ComposeWorld), the fake gh and the fake runtimes, where one finding is
fixed, one withdrawn and one late. Never real GitHub, never the real crew.

Failure modes, written before the code (AGENTS.md):
1. the disagreed finding the reviewer dropped is not `withdrawn`, or the
   one first raised in round 2 on a file round 1 already saw is not `late`;
2. the merge does not re-record the conversation (or duplicates it);
3. the metrics are wrong, or the nightly batch does not carry them to crew;
4. the brief does not list the withdrawn and late findings with the PR;
5. anything edits a review instruction (a rule file of the protocol
   manifest) or opens a protocol review.
"""

import hashlib
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

from switchboard.compose import records
from switchboard.jobs import crew_jobs
from switchboard.review_gh import brief, flow, learn
from tests.crew_fixtures import fake_crew
from tests.e2e import m4_harness
from tests.e2e.m4_harness import write_world_artifact
from tests.e2e.test_review_conversation_world import SLUG, Pr, world

ARTIFACT = "review_learning"
REPO_ROOT = Path(__file__).resolve().parents[3]
FINDINGS = [
    {"severity": "Important", "path": "app/login.py", "line": 2,
     "text": "login() never checks the password"},
    {"severity": "Minor", "path": "app/util.py", "line": 1,
     "text": "rename helper to something clearer"},
]  # fmt: skip
LATE = {"severity": "Important", "path": "app/util.py", "line": 2,
        "text": "helper() swallows every error"}  # fmt: skip


def _rule_files() -> dict[str, str]:
    """The protocol manifest's rule files (054), by digest."""
    import yaml

    manifest = yaml.safe_load((REPO_ROOT / "docs/protocol/protocol.yaml").read_text())
    paths = ["docs/protocol/protocol.yaml"] + [r["path"] for r in manifest["rules"]]
    return {p: hashlib.sha256((REPO_ROOT / p).read_bytes()).hexdigest() for p in paths}


def opened(w) -> Pr:
    """055's `opened`, with two files in the first push."""
    t = w.open_composed("Add login", "Add login, tested")
    b = w.spawn(t, "build", "claude")
    w.agents.commit(b, {
        "app/login.py": "def login(user, password):\n    return True\n",
        "app/util.py": "def helper():\n    try:\n        pass\n    except Exception:\n"
                       "        pass\n",
    })  # fmt: skip
    got = w.brain_user_wake(
        f"publish {t}",
        calls=[
            ("push_branch", {"task": t, "agent_id": b}),
            ("open_pr", {"task": t, "title": "Login", "body": "b"}),
        ],
    )
    assert not got["is_error"], got
    pr = w.prs()[-1]
    branch = w.call(records.get, w.core, t).branch
    state = w.gh_state()
    state.setdefault("pr_reads", {})[f"{SLUG}#{pr['number']}"] = {
        "number": pr["number"], "url": pr["url"], "state": "OPEN",
        "headRefOid": w.remote_sha(branch), "live_head": branch,
        "baseRefName": "main", "headRefName": branch,
        "author": {"login": "sb-bot"}, "isDraft": False,
        "isCrossRepository": False, "mergedAt": None, "issue_comments": [],
        "review_comments": [], "reviews": [], "checks": "none",
    }  # fmt: skip
    w.set_gh(**{k: v for k, v in state.items() if k != "calls"})
    r = w.spawn(t, "review", "claude", checkout_ref=w.remote_sha(branch))
    return Pr(w, t, b, r, pr["number"])


def test_review_learning_world(tmp_path, monkeypatch):
    before = _rule_files()
    w = world(tmp_path, monkeypatch)
    try:
        p = opened(w)

        # round 1: two findings
        p.verdict("changes", text="Two problems.", findings=FINDINGS)
        roots = p.roots()
        # the builder fixes #1 (login.py only) and disagrees with #2
        fix = w.agents.commit(
            p.b, {"app/login.py": "def login(user, pw):\n    return check(pw)\n"}
        )
        p.add("review_comment", f"delta #1 at {fix[:7]}: checks it now",
              in_reply_to=roots[0]["gh_id"])  # fmt: skip
        p.add("review_comment", "disagree #2: helper is the project's own name",
              in_reply_to=roots[1]["gh_id"])  # fmt: skip
        p.push()
        # round 2: the reviewer accepts both, and only now sees util.py's bug
        said = p.verdict("changes", text="One more.", accept=[1, 2], findings=[LATE])
        assert "round 2" in said, said
        late_root = next(
            c for c in p.roots() if c["line"] == 2 and c["path"] == "app/util.py"
        )
        fix2 = w.agents.commit(p.b, {"app/util.py": "def helper():\n    return None\n"})
        p.add("review_comment", f"delta #3 at {fix2[:7]}: raises now",
              in_reply_to=late_root["gh_id"])  # fmt: skip
        p.push()
        said = p.verdict("approve", text="All good.")
        assert "round 3" in said, said
        rows = w.rows(
            "SELECT n, outcome, resolution, late_basis, reviewer_runtime, ended,"
            " file_kind, pr_url FROM review_outcomes ORDER BY n"
        )
        assert [(r["n"], r["outcome"]) for r in rows] == [
            (1, "fixed"), (2, "withdrawn"), (3, "late"),
        ]  # fmt: skip
        assert rows[2]["resolution"] == "fixed" and rows[2]["late_basis"] == "git"
        assert {r["reviewer_runtime"] for r in rows} == {"claude"}
        assert {r["ended"] for r in rows} == {"approved"}
        w.record("1 approve: fixed, withdrawn, late",
                 outcomes=[[r["n"], r["outcome"]] for r in rows])  # fmt: skip

        # the merge re-records the conversation, once
        w.call(flow.on_merged, w.core, SLUG, p.n)
        rows = w.rows("SELECT n, ended FROM review_outcomes ORDER BY n")
        assert [(r["n"], r["ended"]) for r in rows] == [
            (1, "merged"), (2, "merged"), (3, "merged"),
        ]  # fmt: skip
        conv = w.rows(
            "SELECT rounds, merged, reviewer_runtime FROM review_conversations"
        )
        assert conv == [{"rounds": 3, "merged": 1, "reviewer_runtime": "claude"}]
        w.record("2 the merge re-records once", conversations=len(conv))

        # the metrics, and the nightly batch to the fake crew
        today = w.call(lambda: w.core.clock().astimezone(UTC).date())
        m = w.call(learn.metrics, w.core, today)
        assert m["switchboard.review.findings"] == 3
        assert m["switchboard.review.fp_rate"] == round(1 / 3, 4)
        assert m["switchboard.review.miss_rate.claude"] == round(1 / 3, 4)
        assert m["switchboard.review.rounds_per_pr"] == 3
        assert "switchboard.review.tokens_per_merged_pr" in m
        fake = fake_crew(tmp_path / "crew")
        evening = datetime(today.year, today.month, today.day, 23, tzinfo=UTC)
        got = w.call(crew_jobs.report_scorecard, w.core, evening,
                     SimpleNamespace(crew=fake.settings))  # fmt: skip
        assert got == [], got
        sent = fake.metrics(today.isoformat())
        assert sent["switchboard.review.fp_rate"] == round(1 / 3, 4)
        assert sent["switchboard.review.miss_rate"] == round(1 / 3, 4)
        ours = sorted(k for k in sent if k.startswith("switchboard.review."))
        w.record("3 the nightly batch carries them", sent=ours)

        # the brief lists them with the PR
        b = w.call(brief.build, w.core)
        text = brief.markdown(b)
        assert b["withdrawn"][0]["pattern"] == "Minor on code"
        assert b["late"][0]["pattern"] == "Important on code"
        url = w.rows("SELECT pr_url FROM review_outcomes LIMIT 1")[0]["pr_url"]
        assert f"[PR #{p.n}]({url}) finding #2" in text
        assert f"[PR #{p.n}]({url}) finding #3" in text
        assert brief.NOTE in text
        w.record("4 the brief", withdrawn=b["withdrawn"][0]["pattern"],
                 late=b["late"][0]["pattern"])  # fmt: skip

        # nothing edits review instructions
        assert _rule_files() == before
        assert w.rows("SELECT * FROM protocol_reviews") == []
        w.record("5 no instruction changed", rule_files=len(before))
        write_world_artifact(w, ARTIFACT, "learning")
    finally:
        w.stop()


def test_artifact_is_json():
    import json

    data = json.loads((m4_harness.ARTIFACTS / f"{ARTIFACT}.e2e.json").read_text())
    assert set(data["worlds"]) == {"learning"}
