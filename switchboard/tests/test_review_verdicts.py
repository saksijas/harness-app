"""M4 Task 14: Core's verdict checks, correction sets and Core-made packets
(`workflow/review.py`, pure; `exists_at` is a lambda over a set).

Failure modes, written down before the code:
(1) a verdict naming another `reviewed_sha`, `base_sha`, `evidence_digest`,
    `branch`, `repository` or `step_id` (a stale or foreign verdict) is
    accepted, or "corrected" by Core, or rejected without the expected value
    the follow-up must show;
(2) `approved` with packets, or `corrections_required` with nothing to
    correct, is accepted;
(3) a packet naming a file that does not exist at the reviewed SHA (checked
    at the binding's SHA, never the verdict's own), a packet with no file
    whose evidence cites no path, or duplicate packet ids are accepted;
(4) a re-review that skips a prior packet, names one twice, invents one,
    opens a new packet outside the delta without `regression_of` (or with a
    `regression_of` outside the delta), or approves while leaving a prior
    packet unresolved is accepted; a first review that claims to resolve
    packets is accepted;
(5) unresolved prior packets are dropped from the next correction set, or
    lose their refs; new packets get unstable refs (not `vd_…/pN`);
(6) a validation packet is made for an advisory or passed command, or lacks
    the command, exit code, tail and the exact required test;
(7) the agent-config revert packet does not name the paths or has a ref the
    correction prompt and `addressed` checks refuse.
"""

import re

import pytest

from switchboard.workflow import review
from switchboard.workflow.records import Receipt, Step
from switchboard.workflow.schemas import PACKET_REF_RE

BIND = {
    "repository": "app",
    "branch": "sb/t_1",
    "reviewed_sha": "a" * 40,
    "base_sha": "b" * 40,
    "evidence_digest": "sha256:" + "e" * 64,
}
STEP = Step(
    "st_r", "wf_1", 7, "review", "initial", "running", "r_1", "ws_1", "cd_1",
    {"binding": BIND}, None, 0, None, "now", None, None,
)  # fmt: skip


def packet(**over):
    p = {
        "id": "p1",
        "severity": "Critical",
        "file": "core/runs.py",
        "line_start": 3,
        "line_end": 4,
        "regression_of": None,
        "evidence": "core/runs.py:3 races",
        "acceptance_criterion": "a",
        "required_correction": "c",
        "required_tests": ["E2E"],
        "summary_plain": "Race.",
    }
    p.update(over)
    return p


def verdict(**over):
    body = {
        "schema": "switchboard.verdict/1",
        "step_id": "st_r",
        **BIND,
        "verdict": "corrections_required",
        "summary_plain": "s",
        "contract_checks": [],
        "packets": [packet()],
        "resolved": [],
        "notes": [],
    }
    body.update(over)
    return body


FILES = {("a" * 40, "core/runs.py"), ("a" * 40, "core/new.py")}


def check(body, **kw):
    return review.check_verdict(
        STEP,
        body,
        prior=kw.get("prior"),
        prior_set=kw.get("prior_set", []),
        delta=kw.get("delta", []),
        exists_at=lambda sha, p: (sha, p) in FILES,
    )


def test_a_matching_verdict_has_no_problems():
    assert check(verdict()) == []
    assert check(verdict(verdict="approved", packets=[])) == []


@pytest.mark.parametrize(
    "field, value",
    [
        ("reviewed_sha", "c" * 40),
        ("base_sha", "c" * 40),
        ("evidence_digest", "sha256:" + "f" * 64),
        ("branch", "sb/other"),
        ("repository", "lib"),
        ("step_id", "st_old"),
    ],
)
def test_binding_mismatch_is_rejected_with_the_expected_value(field, value):
    problems = check(verdict(**{field: value}))
    assert problems and (BIND.get(field) or "st_r") in problems[0]
    assert field in problems[0] and value in problems[0]


def test_a_foreign_verdict_files_are_checked_at_the_binding_sha():
    # The verdict claims another SHA where nope.py exists: still checked at
    # the binding's reviewed_sha, never at the verdict's.
    body = verdict(reviewed_sha="c" * 40, packets=[packet(file="nope.py")])
    problems = review.check_verdict(
        STEP, body, prior=None, prior_set=[], delta=[],
        exists_at=lambda sha, p: sha == "a" * 40 and p == "core/runs.py",
    )  # fmt: skip
    assert any("nope.py" in x and "a" * 40 in x for x in problems)


def test_approved_with_packets_and_missing_file():
    assert any("approved" in x for x in check(verdict(verdict="approved")))
    p = packet(file="nope.py")
    assert any("nope.py" in x for x in check(verdict(packets=[p])))


def test_corrections_required_needs_something_to_correct():
    problems = check(verdict(packets=[]))
    assert any("at least one packet" in x for x in problems)


def test_packet_rules():
    no_file_no_path = packet(
        file=None, line_start=None, line_end=None, evidence="it is missing"
    )
    cites = packet(
        id="p2", file=None, line_start=None, line_end=None,
        evidence="no test covers core/runs.py:12",
    )  # fmt: skip
    problems = check(verdict(packets=[no_file_no_path, cites]))
    assert len(problems) == 1 and "p1" in problems[0] and "evidence" in problems[0]
    dup = check(verdict(packets=[packet(), packet()]))
    assert any("unique" in x or "more than once" in x for x in dup)
    backwards = check(verdict(packets=[packet(line_start=9, line_end=3)]))
    assert any("line_start" in x for x in backwards)


PRIOR = [{"ref": "vd_000000000001/p1"}, {"ref": "vd_000000000001/p2"}]


def resolved(*pairs):
    return [{"packet_id": r, "status": s, "note": ""} for r, s in pairs]


def test_rereview_must_resolve_every_prior_packet_and_stay_in_the_delta():
    body = verdict(resolved=resolved(("vd_000000000001/p1", "resolved")))
    problems = check(body, prior=object(), prior_set=PRIOR, delta=["other.py"])
    assert any("vd_000000000001/p2" in x for x in problems)  # not resolved
    assert any("delta" in x for x in problems)  # p1 file not in the delta


def test_rereview_duplicates_unknown_and_regression_of():
    body = verdict(
        packets=[packet(file="core/new.py", regression_of="core/runs.py")],
        resolved=resolved(
            ("vd_000000000001/p1", "resolved"),
            ("vd_000000000001/p1", "unresolved"),
            ("vd_000000000001/p2", "resolved"),
            ("vd_000000000009/p1", "resolved"),
        ),
    )
    problems = check(body, prior=object(), prior_set=PRIOR, delta=["core/runs.py"])
    assert any("more than once" in x and "vd_000000000001/p1" in x for x in problems)
    assert any("vd_000000000009/p1" in x for x in problems)
    # regression_of names a delta file: the new packet itself is in scope.
    assert not any("delta" in x for x in problems)
    outside = verdict(
        packets=[packet(file="core/new.py", regression_of="core/elsewhere.py")],
        resolved=resolved(
            ("vd_000000000001/p1", "resolved"), ("vd_000000000001/p2", "resolved")
        ),
    )
    problems = check(outside, prior=object(), prior_set=PRIOR, delta=["core/runs.py"])
    assert any("delta" in x and "core/runs.py" in x for x in problems)


def test_rereview_with_only_unresolved_prior_packets_is_corrections():
    body = verdict(
        packets=[],
        resolved=resolved(
            ("vd_000000000001/p1", "unresolved"), ("vd_000000000001/p2", "resolved")
        ),
    )
    assert check(body, prior=object(), prior_set=PRIOR, delta=[]) == []
    approve = dict(body, verdict="approved")
    problems = check(approve, prior=object(), prior_set=PRIOR, delta=[])
    assert any("unresolved" in x for x in problems)


def test_a_first_review_resolves_nothing():
    body = verdict(resolved=resolved(("vd_000000000001/p1", "resolved")))
    assert any("resolved" in x for x in check(body))


def test_correction_set_carries_unresolved_prior_packets():
    prior_set = [
        {
            "ref": "vd_000000000001/p1",
            "summary_plain": "old",
            "carried": False,
            "severity": "Important",
        }
    ]
    body = verdict(resolved=resolved(("vd_000000000001/p1", "unresolved")))
    s = review.correction_set("vd_000000000002", body, prior_set=prior_set)
    assert [(p["ref"], p["carried"]) for p in s] == [
        ("vd_000000000002/p1", False),
        ("vd_000000000001/p1", True),
    ]
    assert s[1]["summary_plain"] == "old"
    assert all(re.fullmatch(PACKET_REF_RE, p["ref"]) for p in s)


def receipt(seq, name, required, status, exit_code, timed_out=False):
    return Receipt(
        f"rc_{seq}", "va_0123456789ab", seq, name, ["uv", "run", "pytest", "-q"],
        ".", required, False, status, exit_code, timed_out, 1000, "sha256:x", 10,
        "E   assert 1 == 2", {}, "r", "now", "now",
    )  # fmt: skip


def test_validation_packets_one_per_failed_required():
    packets = review.validation_packets(
        "va_0123456789ab",
        [
            receipt(1, "unit", True, "failed", 1),
            receipt(2, "lint", False, "failed", 1),
            receipt(3, "web", True, "passed", 0),
            receipt(4, "slow", True, "failed", None, timed_out=True),
        ],
    )
    assert [p["ref"] for p in packets] == ["va_0123456789ab/c1", "va_0123456789ab/c4"]
    p = packets[0]
    assert (p["ref"], p["severity"], p["required_tests"]) == (
        "va_0123456789ab/c1",
        "Critical",
        ["uv run pytest -q"],
    )
    assert "exited 1" in p["evidence"] and "assert 1 == 2" in p["evidence"]
    assert "without weakening it" in p["required_correction"]
    assert "timed out" in packets[1]["evidence"]
    assert all(re.fullmatch(PACKET_REF_RE, p["ref"]) for p in packets)


def test_agent_config_packet_names_the_paths():
    p = review.agent_config_packet("q_0123456789ab", [".codex/config.toml"])
    assert p["ref"] == "q_0123456789ab/c1" and re.fullmatch(PACKET_REF_RE, p["ref"])
    assert ".codex/config.toml" in p["required_correction"]
    assert p["severity"] == "Critical" and p["required_tests"]


def test_binding_for_names_the_candidate_and_its_validation():
    from types import SimpleNamespace as NS

    view = NS(task=NS(repo="app"))
    cand = NS(branch="sb/t_1", head_sha="a" * 40, base_sha="b" * 40)
    va = NS(evidence_digest="sha256:" + "e" * 64)
    assert review.binding_for(view, cand, va) == BIND
