"""080 end to end (spec 2026-11-12-080-review-postfilter-design): the review
post-filter on both review surfaces, each on its real daemon.

- `pr_review`: the 077 PR reviewer (077's World and fakes; `postfilter: true`
  in pr-review.yaml). A nit and a duplicate are dropped before the
  verifiers; a path-less finding is anchored at its first evidence step.
- `cc4_*`: a composed task's review agent (ComposeWorld; `review.pipeline`
  and `review.postfilter` on). Nits and duplicates are dropped, a path-less
  finding is anchored from its text, and a code change with no findings is
  sent back once for the 3 most likely defects; a docs-only one is not.

Ways it can fail, written before the code:
1. a real finding is dropped as a nit ("unit", "init" in its text);
2. dedupe keeps the weaker of a pair, or merges findings that share a file;
3. a nit or a duplicate still costs a verifier call (077);
4. a derived anchor points outside the repository;
5. the zero-finding pass loops, fires on a docs-only change, or fires when
   the verdict has findings;
6. with the flags off anything changes (test_cc4_review_pipeline.py and
   test_pr_review.py run with them off, artifacts unchanged);
7. a `post-filter` drop is read by `pr-review learn` as a verifier refute."""

from __future__ import annotations

import json
from collections.abc import Callable

from switchboard.compose import review_pipeline as rp
from tests.e2e import pr_review_fakes as fx
from tests.e2e.compose_harness import ComposeWorld
from tests.e2e.m4_harness import World, write_world_artifact
from tests.e2e.test_cc4_review_pipeline import (
    ITEMS,
    checked,
    lines,
    reviewed,
    verdict_lines,
)
from tests.e2e.test_pr_review import (  # noqa: F401 (the fixture)
    THREAD,
    mention,
    pr_factory,
    runs,
    serve,
)

ARTIFACT = "080_review_postfilter"


# --- 077: the PR reviewer ---------------------------------------------------


def test_pr_review_drops_nits_and_duplicates_before_verifying(
    pr_factory: Callable[..., tuple[World, fx.PrReviewFakes]],  # noqa: F811
) -> None:
    w, fakes = pr_factory(extra="postfilter: true\n")
    nit = fx.finding(
        title="Nit: name the floor constant",
        severity="non-blocking",
        category="correctness",
        lenderExample=None,
    )
    twin = fx.finding(severity="non-blocking")  # F3: the same title as F2
    unanchored = fx.finding(
        title="The unit test for the floor never runs init()",
        severity="non-blocking",
        category="test-gap",
        path=None,
        line=None,
        lenderExample=None,
    )
    # fix round 1: a blocking finding titled "Nit:" is kept (and verified)
    severe_nit = fx.finding(
        title="Nit: the retry loop never ends",
        category="correctness",
        lenderExample=None,
    )
    found = fx.candidates(nit, fx.finding(), twin, unanchored, severe_nit)
    fakes.models.respond(
        reviewer=[{"structured": found}],
        verifier=[{"structured": fx.CONFIRMED}],
    )
    mention(fakes, f"please review <{fx.PR_URL}>", ts=THREAD)
    serve(w, 1)

    # 3 three verifier calls, not five: the nit and the twin cost none
    roles = [r["role"] for r in fakes.models.records()]
    assert roles == ["reviewer", "verifier", "verifier", "verifier"], roles
    [record] = runs(w)
    coverage = json.loads(record["coverage_json"])
    filtered = [d for d in coverage["dropped"] if d["source"] == "post-filter"]
    assert [(d["id"], d["reason"]) for d in filtered] == [
        ("F1", "nit"),
        ("F3", "duplicate of F2"),
    ], filtered
    # 2 the blocking one of the pair survives; 1 "unit"/"init" is not a nit;
    # 4 the path-less finding is anchored in the repo, so it is inline
    [posted] = fakes.gh.posted
    where = sorted((c["path"], c["line"]) for c in posted["comments"])
    assert where == [("src/pricing/fee.ts", 3)] * 3, where
    findings = json.loads(record["findings_json"])
    got = sorted((f["severity"], f["title"]) for f in findings)
    assert got == [
        ("blocking", severe_nit["title"]),
        ("blocking", fx.finding()["title"]),
        ("non-blocking", unanchored["title"]),
    ], got
    w.record(
        "1 nit and duplicate dropped before the verifiers; anchored inline",
        models=roles,
        post_filter=[(d["id"], d["reason"]) for d in filtered],
        inline=where,
        findings=got,
    )
    write_world_artifact(w, ARTIFACT, "pr_review")


# --- CC4: the task review -------------------------------------------------------


def world(tmp_path, monkeypatch) -> ComposeWorld:
    w = ComposeWorld(tmp_path, monkeypatch)
    w.edit_settings(review={"pipeline": True, "postfilter": True})
    w.start()
    return w


def test_cc4_drops_nits_and_duplicates_and_anchors(tmp_path, monkeypatch):
    w = world(tmp_path, monkeypatch)
    try:
        t, r = reviewed(w)
        real = {"severity": "Critical", "path": "app/login.py", "line": 2,
                "text": "login() returns True for any password"}  # fmt: skip
        said = w.agents.tool(r, "verdict", {
            "kind": "changes", "text": "Problems.", "findings": [real],
            "checked": checked(*ITEMS),
        })  # fmt: skip
        assert said.startswith(rp.SECOND_PASS), said

        # the answer: the real one (proven), its twin (Important), a nit, and
        # a path-less one whose details start with file:line
        said = w.agents.tool(r, "verdict", {
            "kind": "changes", "text": "Three survive.",
            "findings": [
                {**real, "proven": True, "confidence": 0.9},
                {**real, "severity": "Important", "confidence": 0.8},
                {"severity": "Important", "path": "app/login.py", "line": 1,
                 "text": "Nit: the retry loop never ends", "confidence": 0.9},
                {"severity": "Minor", "text": "Nit: two blank lines",
                 "confidence": 0.9},
                {"severity": "Important", "plain": "The unit test never runs.",
                 "text": "app/login.py:1 init() skips the test", "confidence": 0.7},
            ],
        })  # fmt: skip
        assert "reported to the orchestrator" in said, said
        vl = verdict_lines(w, t, r)
        assert vl[-2:] == [
            f"{r} review pipeline: 2 passes, 3 kept, 0 dropped (confidence below"
            " 0.5), 0 capped at Important, 1 nit and 1 duplicate dropped",
            f"{r} review: changes",
        ], vl
        (res,) = w.events(kind=rp.RESULT)
        reasons = [x["reason"] for x in res["removed"]]
        assert reasons == ["nit", "duplicate"], res["removed"]
        summary = [x for k, x in lines(w, t) if k == "summary"][-1]
        assert "- Critical · app/login.py:2 — login() returns True" in summary
        assert "- Important · app/login.py:1 — The unit test never runs." in summary
        assert (
            "- Important · app/login.py:1 — Nit: the retry loop never ends" in summary
        )
        w.record("1 filtered", lines=vl[-2:], removed=reasons, summary=summary)
        write_world_artifact(w, ARTIFACT, "cc4_filter")
    finally:
        w.stop()


def test_cc4_zero_findings_on_code_asks_for_three_defects_once(tmp_path, monkeypatch):
    w = world(tmp_path, monkeypatch)
    try:
        t, r = reviewed(w)
        said = w.agents.tool(r, "verdict", {
            "kind": "approve", "text": "Fine.", "checked": checked(*ITEMS),
        })  # fmt: skip
        assert said.startswith(rp.ZERO_HEAD), said
        assert "3 most likely defects" in said and "not checked yet" not in said
        assert verdict_lines(w, t, r) == [
            f"{r} review: third pass (no findings on code, 0 items unchecked)"
        ]
        # 5 the answer is accepted as it is: never sent back again
        said = w.agents.tool(r, "verdict", {
            "kind": "approve", "text": "Checked three; none holds.",
            "checked": checked(*ITEMS),
        })  # fmt: skip
        assert "reported to the orchestrator" in said, said
        assert len(w.events(kind=rp.PASS)) == 1
        vl = verdict_lines(w, t, r)
        assert vl[-1] == f"{r} review: approve", vl
        w.record("1 zero findings on code: pass 3 once", told=said, lines=vl)
        write_world_artifact(w, ARTIFACT, "cc4_zero")
    finally:
        w.stop()


def test_cc4_all_refuted_in_pass_2_gets_the_zero_finding_ask(tmp_path, monkeypatch):
    w = world(tmp_path, monkeypatch)
    try:
        t, r = reviewed(w)
        weak = {"severity": "Important", "path": "app/login.py", "line": 2,
                "text": "login() may skip the password check"}  # fmt: skip
        said = w.agents.tool(r, "verdict", {
            "kind": "changes", "text": "One.", "findings": [weak],
            "checked": checked(*ITEMS),
        })  # fmt: skip
        assert said.startswith(rp.SECOND_PASS), said
        # the reviewer refutes its only finding: nothing is left on code
        said = w.agents.tool(r, "verdict", {
            "kind": "approve", "text": "Refuted it.", "checked": checked(*ITEMS),
        })  # fmt: skip
        assert said.startswith(rp.ZERO_HEAD), said
        assert "3 most likely defects" in said
        said = w.agents.tool(r, "verdict", {
            "kind": "approve", "text": "None of three holds.",
            "checked": checked(*ITEMS),
        })  # fmt: skip
        assert "reported to the orchestrator" in said, said
        assert [e["pass"] for e in w.events(kind=rp.PASS)] == [2, 3]
        vl = verdict_lines(w, t, r)
        assert vl[-1] == f"{r} review: approve", vl
        w.record("1 all refuted in pass 2: the zero-finding ask", lines=vl)
        write_world_artifact(w, ARTIFACT, "cc4_refuted")
    finally:
        w.stop()


def test_cc4_zero_findings_on_docs_is_accepted(tmp_path, monkeypatch):
    w = world(tmp_path, monkeypatch)
    try:
        task = w.open_composed("Docs", "Document login")
        b = w.spawn(task, "build", "claude")
        head = w.agents.commit(b, {"docs/login.md": "# Login\n\nHow.\n"})
        r = w.spawn(task, "review", "claude", checkout_ref=head)
        (tri,) = w.events(kind=rp.TRIAGE_EVENT)
        assert tri["buckets"] == ["docs"], tri
        said = w.agents.tool(r, "verdict", {
            "kind": "approve", "text": "Docs read well.",
            "checked": checked(*tri["items"]),
        })  # fmt: skip
        assert "reported to the orchestrator" in said, said
        assert w.events(kind=rp.PASS) == []
        w.record("1 docs only: accepted at once", lines=verdict_lines(w, task, r))
        write_world_artifact(w, ARTIFACT, "cc4_docs")
    finally:
        w.stop()
