"""Blocking vs gated (Harness #1225, proposed by the sizer owner after
jo-loans #5637): ``blocking`` means the author has a commit to make;
``gated`` means the merge waits on something no commit clears (a
hand-written sign-off, a named verdict, a holding question). A fixer agent
read a missing sign-off reported as "1 blocking" as a bug and looped for 5
rounds (23 reviews).

Mirrors Harness ``tests/test_pr_review_gated.py`` (with neutral fixture
logins), plus the gate re-check's refusals (:mod:`gatecheck`), the release
tag read, and 077's own marker spellings."""

from __future__ import annotations

import json
from types import SimpleNamespace

from switchboard.pr_review.findings import Finding, normalize_candidates
from switchboard.pr_review.gatecheck import (
    normalize_gate_check,
    recheck_release,
    release_waits,
)
from switchboard.pr_review.github import (
    ExistingReview,
    GhGitHub,
    GhResult,
    GitHubError,
    PrRef,
    PullRequest,
)
from switchboard.pr_review.prompts import _reviewers
from switchboard.pr_review.render import status_marker
from switchboard.pr_review.review import load_reviewers
from switchboard.pr_review.shadow import harness_status
from switchboard.pr_review.status import Gate, canonical_status, final_status, gates
from switchboard.pr_review.worker import VERDICT_EVENTS

REF = PrRef("o", "r", 1)


def finding(severity: str, *, fix: str = "f", title: str = "t") -> Finding:
    return Finding(
        id="F1",
        severity=severity,  # type: ignore[arg-type]
        category="pricing",
        title=title,
        body="b",
        path=None,
        line=None,
        evidence=("e",),
        fix=fix,
    )


SIGNOFF = finding(
    "gated",
    title="Parent DAG has no handwritten Sizer-team sign-off",
    fix="Cleared by owner-a or owner-c writing the Sizer sign-off by hand.",
)


def status(**kw: object) -> tuple[str, tuple[str, ...]]:
    args: dict[str, object] = {
        "findings": (),
        "model_verdict": "ready",
        "not_verified": (),
        "cost_known": True,
        "unverified_blocking": (),
        "closure_unavailable": False,
    }
    args.update(kw)
    return final_status(**args)  # type: ignore[arg-type]


def pull(**kw: object) -> PullRequest:
    fields: dict[str, object] = {
        "ref": REF,
        "title": "t",
        "body": "",
        "author": "a",
        "head_sha": "h",
        "base_sha": "b",
        "head_ref": "x",
        "base_ref": "main",
        "state": "open",
    }
    fields.update(kw)
    return PullRequest(**fields)  # type: ignore[arg-type]


def test_a_missing_signoff_alone_is_gated_not_blocking() -> None:
    # jo-loans #5637: the header read "1 blocking" for a sign-off.
    result, reasons = status(findings=(SIGNOFF,), model_verdict="gated")
    assert result == "gated"
    assert not any("blocking finding" in r for r in reasons)
    assert any("1 gated item(s)" in r and "1 not requested" in r for r in reasons)


def test_blocking_outranks_gates() -> None:
    result, _ = status(
        findings=(SIGNOFF, finding("blocking")),
        escalations=("Verdict class: migration. Adds a column.",),
    )
    assert result == "changes-needed"


def test_nothing_open_is_ready() -> None:
    assert status(findings=(finding("non-blocking"),))[0] == "ready"


def test_a_gate_is_requested_when_it_names_an_asked_login() -> None:
    [gate] = gates(
        findings=(SIGNOFF,), escalations=(), not_verified=(), asked=("owner-a",)
    )
    assert gate.kind == "sign-off" and gate.requested
    assert gate.text == (
        "F1: Parent DAG has no handwritten Sizer-team sign-off. Cleared by "
        "owner-a or owner-c writing the Sizer sign-off by hand."
    )
    [gate] = gates(
        findings=(SIGNOFF,), escalations=(), not_verified=(), asked=("owner-a-bot",)
    )
    assert not gate.requested  # a whole login, not a prefix


def test_gates_keep_reading_order() -> None:
    found = gates(
        findings=(SIGNOFF,),
        escalations=("New Button look", "Verdict class: security. New action."),
        not_verified=("Holds: prod count unknown", "plain item"),
    )
    assert [g.kind for g in found] == ["call", "verdict class", "sign-off", "holds"]


def test_legacy_names_are_still_read() -> None:
    assert canonical_status("needs-human") == "gated"
    assert canonical_status("merge-ready") == "ready"
    assert canonical_status("needs-changes") == "changes-needed"
    assert canonical_status("incomplete") == "incomplete"
    assert VERDICT_EVENTS["merge-ready"] == VERDICT_EVENTS["ready"] == "APPROVE"
    assert VERDICT_EVENTS["needs-changes"] == "REQUEST_CHANGES"
    assert "gated" not in VERDICT_EVENTS and "needs-human" not in VERDICT_EVENTS
    raw = {"verdict": "needs-human", "findings": [], "escalations": []}
    assert normalize_candidates(raw).verdict == "gated"
    # A legacy model verdict that agrees adds no disagreement note.
    _, reasons = status(findings=(SIGNOFF,), model_verdict="needs-human")
    assert not any("disagreed" in r for r in reasons)


def test_shadow_reads_a_harness_body_under_either_name() -> None:
    # 077's shadow compares Harness's posted status with its own: a Harness
    # review from before the split still agrees.
    assert harness_status("**Status:** `needs-human` · 0 blocking") == "gated"
    assert harness_status("**Status:** `gated` · 0 blocking") == "gated"


def test_the_model_may_return_a_gated_finding() -> None:
    raw = {
        "verdict": "gated",
        "findings": [
            {
                "severity": "gated",
                "category": "pricing",
                "title": "New concept lacks Sizer sign-off",
                "summaryPlain": "s",
                "body": "b",
                "path": None,
                "line": None,
                "evidence": ["a.ts:1"],
                "fix": "owner-a signs off by hand",
                "lenderExample": None,
                "priorId": None,
            }
        ],
    }
    [only] = normalize_candidates(raw).findings
    assert only.severity == "gated"


def review(author: str, body: str) -> ExistingReview:
    return ExistingReview(id=1, author=author, body=body, url="u")


def test_reviewers_leave_out_the_author_and_this_bot() -> None:
    github = SimpleNamespace(
        reviews=lambda ref: (
            review("pr-author", "my own note"),
            review("operator", "🤖 Harness review\n<!-- harness-pr-review sha=x -->"),
            review("operator", "🤖 review\n<!-- switchboard-pr-review sha=x -->"),
            review("owner-b", "LGTM"),
            review("owner-b", "again"),
        )
    )
    assert load_reviewers(github, REF, "pr-author") == ("owner-b",)


def test_a_failed_read_asks_nobody() -> None:
    def fail(ref: PrRef) -> tuple[ExistingReview, ...]:
        raise GitHubError("boom")

    assert load_reviewers(SimpleNamespace(reviews=fail), REF, "a") == ()


def test_asked_merges_requested_and_reviewers() -> None:
    pr = pull(
        requested_reviewers=("owner-a", "o/sizer-team"),
        reviewers=("owner-a", "owner-d"),
    )
    assert pr.asked == ("owner-a", "o/sizer-team", "owner-d")


def test_pull_reads_requested_reviewers_and_teams() -> None:
    data = {
        "title": "t",
        "body": None,
        "user": {"login": "a"},
        "head": {"sha": "h", "ref": "x"},
        "base": {"sha": "b", "ref": "main"},
        "state": "open",
        "merged": False,
        "requested_reviewers": [{"login": "owner-b"}, {}],
        "requested_teams": [{"slug": "sizer-team"}],
    }
    github = GhGitHub(lambda argv, stdin=None: GhResult(0, json.dumps(data), ""))
    pr = github.pull(REF)
    assert pr.requested_reviewers == ("owner-b", "o/sizer-team")


def test_the_prompt_lists_who_is_asked() -> None:
    # The #5507 replay: "I could not see the PR's requested reviewers".
    block = _reviewers(pull(requested_reviewers=("owner-b",)))
    assert "- Requested on GitHub: owner-b" in block
    assert "- Already reviewed as a person: none" in block
    assert "Report each gate once" in block


def test_the_status_line_is_written_under_this_builds_marker() -> None:
    assert status_marker("gated", 0, 2, 1) == (
        "<!-- switchboard-pr-review status=gated blocking=0 gated=2 "
        "gated-not-requested=1 legacy-status=needs-human -->"
    )
    assert "legacy-status=merge-ready" in status_marker("ready", 0, 0, 0)


# -- the gate re-check -----------------------------------------------------------

GATES = (
    Gate("sign-off", "F1: no sign-off. owner-a signs off.", True),
    Gate("call", "Release order: a v* tag must contain #4321. Owner: owner-a.", False),
)


def test_a_gate_cleared_without_evidence_stays_open() -> None:
    results = normalize_gate_check(
        {
            "gates": [
                {"gate": 1, "cleared": True, "evidence": "  "},
                {"gate": 2, "cleared": True, "evidence": "#4321 is in v1.2.0"},
            ]
        },
        GATES,
    )
    assert [r.cleared for r in results] == [False, True]


def test_a_skipped_unknown_or_repeated_gate_never_clears() -> None:
    results = normalize_gate_check(
        {
            "gates": [
                {"gate": 9, "cleared": True, "evidence": "made up"},
                {"gate": True, "cleared": True, "evidence": "a bool is not 1"},
                {"gate": 2, "cleared": False, "evidence": "not tagged"},
                {"gate": 2, "cleared": True, "evidence": "a second answer"},
            ]
        },
        GATES,
    )
    assert [(r.cleared, r.evidence) for r in results] == [
        (False, "no answer: stays open"),
        (False, "not tagged"),
    ]
    assert normalize_gate_check("not json", GATES)[0].cleared is False


def test_each_set_of_open_gates_posts_under_its_own_release() -> None:
    # One release posts a head once; the full review already used it.
    open_both = normalize_gate_check({}, GATES)
    one_cleared = normalize_gate_check(
        {"gates": [{"gate": 1, "cleared": True, "evidence": "signed"}]}, GATES
    )
    assert recheck_release("r1", open_both) != recheck_release("r1", one_cleared)
    assert recheck_release("r1", open_both) == recheck_release("r1", open_both)


def test_only_a_gate_naming_a_pr_and_a_tag_reads_tags() -> None:
    assert release_waits(GATES) == ((4321, "v*"),)
    assert release_waits((Gate("call", "Wait for #12 to merge.", False),)) == ()
    tagged = Gate("holds", "Holds: a release-* tag holding #7.", False)
    assert release_waits((tagged,)) == ((7, "release-*"),)


def test_tags_containing_reads_the_merge_commit_and_compares_tags() -> None:
    answers = {
        "repos/o/r/pulls/4321": {"merged": True, "merge_commit_sha": "abc"},
        "repos/o/r/tags?per_page=100": [
            {"name": "v1.2.0"},
            {"name": "nightly"},
            {"name": "v1.1.0"},
        ],
        "repos/o/r/compare/abc...v1.2.0": {"status": "ahead"},
        "repos/o/r/compare/abc...v1.1.0": {"status": "behind"},
    }
    asked: list[str] = []

    def runner(argv, stdin=None):
        asked.append(argv[-1])
        return GhResult(0, json.dumps(answers[argv[-1]]), "")

    merged, tags = GhGitHub(runner).tags_containing(PrRef("o", "r", 4321))
    assert (merged, tags) == ("abc", ("v1.2.0",))
    assert "repos/o/r/compare/abc...nightly" not in asked


def test_an_unmerged_pr_is_in_no_tag() -> None:
    def runner(argv, stdin=None):
        return GhResult(0, json.dumps({"merged": False}), "")

    assert GhGitHub(runner).tags_containing(PrRef("o", "r", 4321)) == (None, ())
