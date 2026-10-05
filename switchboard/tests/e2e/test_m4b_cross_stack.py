"""M4b scenario 5 (plan Task 17, spec §7): a cross-stack finding.

The three per-PR reviews approve; the combined reviewer then writes four
wrong verdicts in turn, each rejected with a follow-up naming the expected
value, and a fifth, valid one with a `stack` packet over #11 and #13.

Failure modes, written down first:
(1) a `stack` packet naming one PR accepted (it is a `pr` finding);
(2) a packet on a file that does not exist at the top of the stack
    accepted;
(3) a `pr` packet whose commit is another PR's accepted (a finding blamed
    on the wrong PR's commit);
(4) a line range past the end of the file at the reviewed SHA accepted;
(5) a rejection that does not tell the run what is expected, or that is
    not sent to the same run (a new run, a lost follow-up);
(6) the valid finding stored with the wrong scope, PRs, reviewed SHA or
    commit, or shown under a PR rather than the cross-stack block;
(7) an export without the cross-stack block, with #12 not "No blocking
    findings", or a `?pr=12` export that leaks other sections;
(8) agent-written finding text live in the export (HTML, mention, link,
    issue reference);
(9) anything written to GitHub;
(10) two runs give different artifacts.
"""

import re

from tests.e2e.m4_harness import rejected_problems
from tests.e2e.m4b_harness import (
    StackAgents,
    StackWorld,
    export_md,
    get_stack,
    inert_problems,
    lock_packet,
    post_stack,
)

# Agent-written finding text that would be live Markdown if pasted raw.
EVIL_SUMMARY = (
    "Routes bypass the queue lock @octocat <img src=x onerror=alert(1)>"
    " see https://evil.example/x fixes #999"
)


def stack_packet(**over):
    """A `stack` packet over #11 and #13 on `api/routes.py` 4-9."""
    return lock_packet(
        **{
            "id": "p2",
            "scope": "stack",
            "pr_number": 13,
            "prs": [11, 13],
            "commit": "@COMMIT_13_1@",
            "file": "api/routes.py",
            "line_start": 4,
            "line_end": 9,
            "evidence": "api/routes.py:9 calls with_lock around nothing",
            "acceptance_criterion": "the push happens inside the lock",
            "required_correction": "push inside with_lock",
            "required_tests": ["E2E: concurrent POST /queue"],
            "summary_plain": EVIL_SUMMARY,
            **over,
        }
    )


# (label, packet overrides) of the four wrong verdicts, in order, and what
# each one's single problem must say.
WRONG = (
    ("a: stack packet naming one PR", lambda: stack_packet(prs=[13]),
     "a stack packet names at least two PRs of this stack in prs"),
    ("b: stack packet on a missing file", lambda: stack_packet(file="api/nope.py"),
     "`api/nope.py` does not exist at @TOP@"),
    ("c: #12 packet with #11's commit", lambda: lock_packet(commit="@COMMIT_11_1@"),
     "commit @COMMIT_11_1@ is not in @BASE_12@..@HEAD_12@"),
    ("d: stack packet past the end", lambda: stack_packet(line_end=40),
     "`api/routes.py` has 11 lines at @TOP@; line 40 is past the end"),
)  # fmt: skip


def test_m4b_cross_stack(tmp_path, monkeypatch):
    w = StackWorld(tmp_path, monkeypatch, delivery={"output_retries": 4})
    before = w.remote.refs()
    w.start()
    a = StackAgents(w)
    try:
        resp = post_stack(w, [11, 12, 13])
        assert resp.status_code == 201, resp.text
        snap = resp.json()["snapshot"]
        for n in (11, 12, 13):
            _, run = w.open_stack_run("review_pr", pr=n)
            a.stack_verdict(run)
            a.finish(run)
        step, run = w.open_stack_run("review_combined")
        tokens = a._tokens(snap["id"])

        followups = []
        for k, (label, packet, expected) in enumerate(WRONG, 1):
            a.stack_verdict(run, packets=[packet()])
            a.finish(run)
            problems = rejected_problems(w, step["id"])
            assert len(problems) == k, problems
            want = a.resolve(expected, tokens)
            assert len(problems[-1]) == 1 and want in problems[-1][0], problems[-1]
            sent = [t for rid, t, _ in w.fake("claude").sent if rid == run["id"]]
            assert len(sent) == k and want in sent[-1]  # (5) same run
            assert w.stack_step("review_combined", state="running")["id"] == step["id"]
            followups.append([label, problems[-1][0]])
        w.record("rejected", followups=followups)

        a.stack_verdict(run, packets=[stack_packet()])  # (e) valid
        a.finish(run)
        w.wait_status("completed")
        assert len(w.fake("claude").started) == 4  # no new run for the retries

        done = get_stack(w)
        s = done["snapshot"]
        assert s["freshness"] == "current"
        assert all(p["findings"] == [] for p in s["prs"])  # (6)
        assert [p["verdict"] for p in s["prs"]] == ["approved"] * 3
        assert s["combined"]["verdict"] == "corrections_required"
        (f,) = s["combined"]["findings"]
        assert (f["scope"], f["prs"], f["pr_number"]) == ("stack", [11, 13], 13)
        assert f["reviewed_sha"] == s["top_head_sha"] == w.remote.sha(13)
        assert f["commit_sha"] == w.remote.commits(13)[0]
        top = s["top_head_sha"]
        assert f["permalink"] == (
            f"https://github.com/octo/app/blob/{top}/api/routes.py#L4-L9"
        )
        assert f["commit_url"] == (
            f"https://github.com/octo/app/commit/{f['commit_sha']}"
        )
        assert f["summary_plain"] == EVIL_SUMMARY  # data, for the dashboard

        md = export_md(w)  # (7)
        cross = md.split("### Cross-stack", 1)[1]
        assert "**Changes suggested**: 1 important." in cross
        assert f"PRs #11, #13 `api/routes.py:4-9` in `{f['commit_sha'][:7]}`" in cross
        sec12 = md.split("### PR [#12]", 1)[1].split("### PR [#13]", 1)[0]
        assert "**No blocking findings.**" in sec12
        # Drift (as built, Task 8): the export carries the finding's
        # location and short commit as inert code spans, not live permalink
        # or commit links (ruling S5: a permalink carries an agent-chosen
        # path); those links are in the API (asserted above).
        assert "/blob/" not in md and "/commit/" not in md
        # The checker itself sees raw agent text as live (not vacuous).
        assert len(inert_problems(EVIL_SUMMARY + " ![i](https://evil.example)")) == 6
        assert inert_problems(md) == [], inert_problems(md)  # (8)
        assert "#999" not in md and all(
            "evil" not in u for u in re.findall(r"\]\(([^)]*)\)", md)
        )

        only12 = export_md(w, "?pr=12")
        assert "### PR [#12]" in only12
        assert "### PR [#11]" not in only12 and "### PR [#13]" not in only12
        assert "### Cross-stack" not in only12 and "### Notes" not in only12
        assert inert_problems(only12) == []
        assert (
            w.api(
                "GET", f"/api/stack-reviews/{w.review_id()}/export.md?pr=99"
            ).status_code
            == 404
        )

        shapes = w.gh_call_shapes()  # (9)
        assert set(shapes) <= {"pr view", "auth git-credential", "api user"}, shapes
        assert w.forbidden_gh_calls() == []
        assert w.remote_refs_unchanged() and w.remote.refs() == before
        w.record(
            "completed",
            combined_finding=[f["scope"], f["prs"], f["pr_number"], f["commit_sha"],
                              f["reviewed_sha"], f["permalink"], f["commit_url"]],
            export=md.splitlines(),
            export_pr12=only12.splitlines(),
            export_inert=True,
            **w.stack_facts(),
        )  # fmt: skip
        w.write_artifact("m4b_cross_stack")  # (10)
    finally:
        w.stop()
