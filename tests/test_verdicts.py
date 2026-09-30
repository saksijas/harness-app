"""Verify strict structured review verdict and correction packet parsing.

INFRA-217: the reviewer document carries no ``pr_number`` anywhere —
PR identity is discovered from GitHub by the submission path and
stamped onto the parsed verdict via :meth:`ReviewVerdict.with_pr_number`.
A document still carrying the retired field fails the strict key check.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from hermes_orchestrator.verdicts import (
    ADMINISTRATIVE_CONDITIONS,
    IDLE_TERMINAL_REPORT,
    LEGACY_IDLE_TERMINAL_REPORTS,
    VERDICT_LABELS,
    CorrectionPacket,
    ReviewVerdict,
    VerdictBinding,
    VerdictError,
    administrative_condition_reason,
    normalize_verdict,
    parse_administrative_condition_reason,
    parse_turn_report,
    parse_verdict,
    settlement_ready_verdict_json,
)

SCHEMAS = Path(__file__).parent.parent / "schemas"
SHA = "a" * 40
OTHER_SHA = "b" * 40


def packet(**overrides: Any) -> dict[str, Any]:
    value: dict[str, Any] = {
        "severity": "Important",
        "repository": "j-paterson/demo",
        "branch": "feature/eng-9",
        "reviewed_sha": SHA,
        "evidence": "delivery claims success on a replaced thread",
        "acceptance_criterion": "stale CAS must fail closed",
        "required_correction": "bind recording to thread id and generation",
        "required_tests": ["test_old_thread_success_is_never_claimed"],
    }
    value.update(overrides)
    return value


def verdict(**overrides: Any) -> dict[str, Any]:
    value: dict[str, Any] = {
        "verdict": "corrections_required",
        "repository": "j-paterson/demo",
        "branch": "feature/eng-9",
        "reviewed_sha": SHA,
        "packets": [packet()],
    }
    value.update(overrides)
    return value


def binding(**overrides: Any) -> VerdictBinding:
    fields: dict[str, Any] = {
        "repository": "j-paterson/demo",
        "branch": "feature/eng-9",
        "reviewed_sha": SHA,
    }
    fields.update(overrides)
    return VerdictBinding(**fields)


def test_parses_a_corrections_required_verdict() -> None:
    parsed = parse_verdict(json.dumps(verdict()), expected=binding())

    assert isinstance(parsed, ReviewVerdict)
    assert parsed.verdict == "corrections_required"
    assert parsed.packets == (
        CorrectionPacket(
            severity="Important",
            repository="j-paterson/demo",
            branch="feature/eng-9",
            pr_number=0,
            reviewed_sha=SHA,
            evidence="delivery claims success on a replaced thread",
            acceptance_criterion="stale CAS must fail closed",
            required_correction=(
                "bind recording to thread id and generation"
            ),
            required_tests=("test_old_thread_success_is_never_claimed",),
        ),
    )


def test_parses_an_approved_verdict_without_packets() -> None:
    parsed = parse_verdict(
        json.dumps(verdict(verdict="approved", packets=[])),
        expected=binding(),
    )
    assert parsed.verdict == "approved"
    assert parsed.packets == ()


def test_findings_always_force_corrections_required() -> None:
    with pytest.raises(VerdictError, match="corrections_required"):
        parse_verdict(
            json.dumps(verdict(verdict="approved")), expected=binding()
        )
    with pytest.raises(VerdictError, match="packet"):
        parse_verdict(
            json.dumps(verdict(packets=[])), expected=binding()
        )


def test_rejects_malformed_documents() -> None:
    for text in ("not json", '"a string"', "[]"):
        with pytest.raises(VerdictError):
            parse_verdict(text, expected=binding())
    with pytest.raises(VerdictError, match="verdict"):
        parse_verdict(
            json.dumps(verdict(verdict="maybe", packets=[])),
            expected=binding(),
        )
    with pytest.raises(VerdictError, match="surprise"):
        parse_verdict(json.dumps(verdict(surprise=True)), expected=binding())
    missing = verdict()
    del missing["packets"]
    with pytest.raises(VerdictError, match="packets"):
        parse_verdict(json.dumps(missing), expected=binding())


def test_documents_carrying_the_retired_pr_number_are_rejected() -> None:
    # INFRA-217: pr_number is no longer reviewer-supplied; the strict
    # key check rejects it in the envelope and in every packet.
    with pytest.raises(VerdictError, match="pr_number"):
        parse_verdict(json.dumps(verdict(pr_number=7)), expected=binding())
    document = verdict(packets=[packet(pr_number=7)])
    with pytest.raises(VerdictError, match="pr_number"):
        parse_verdict(json.dumps(document), expected=binding())


def test_with_pr_number_stamps_envelope_and_packets() -> None:
    parsed = parse_verdict(json.dumps(verdict()), expected=binding())
    assert parsed.pr_number == 0
    assert parsed.packets[0].pr_number == 0

    stamped = parsed.with_pr_number(14)
    assert stamped.pr_number == 14
    assert all(entry.pr_number == 14 for entry in stamped.packets)
    # Everything else is untouched, and the original is not mutated.
    assert stamped.reviewed_sha == parsed.reviewed_sha
    assert parsed.pr_number == 0


@pytest.mark.parametrize(
    "override",
    [
        {"severity": "Minor"},
        {"reviewed_sha": "abc"},
        {"evidence": ""},
        {"required_tests": []},
        {"required_tests": [""]},
        {"unexpected": "field"},
    ],
)
def test_rejects_invalid_correction_packets(override: dict[str, Any]) -> None:
    document = verdict(packets=[packet(**override)])
    with pytest.raises(VerdictError):
        parse_verdict(json.dumps(document), expected=binding())


def test_rejects_stale_or_foreign_verdicts() -> None:
    for override, expectation in (
        ({"repository": "j-paterson/other"}, "repository"),
        ({"branch": "feature/other"}, "branch"),
        ({"reviewed_sha": "b" * 40}, "reviewed_sha"),
    ):
        document = verdict(**override)
        with pytest.raises(VerdictError, match=expectation):
            parse_verdict(json.dumps(document), expected=binding())


def test_rejects_packets_that_disagree_with_the_envelope() -> None:
    for override in (
        {"repository": "j-paterson/other"},
        {"branch": "feature/other"},
        {"reviewed_sha": "b" * 40},
    ):
        document = verdict(packets=[packet(**override)])
        with pytest.raises(VerdictError, match="admitted candidate"):
            parse_verdict(json.dumps(document), expected=binding())


def test_verdict_carries_the_admitted_candidate_binding() -> None:
    parsed = parse_verdict(json.dumps(verdict()), expected=binding())
    assert parsed.repository == "j-paterson/demo"
    assert parsed.branch == "feature/eng-9"
    assert parsed.pr_number == 0
    assert parsed.reviewed_sha == SHA


def test_canonical_labels_normalize_to_durable_values() -> None:
    # INFRA-200: ACCEPT, ACCEPT_WITH_REVIEWER_FIX, and REWORK_REQUIRED
    # all normalize to the durable value already recorded in state.
    assert normalize_verdict("ACCEPT") == ("approved", {"label": "ACCEPT"})
    assert normalize_verdict("ACCEPT_WITH_REVIEWER_FIX") == (
        "approved",
        {"label": "ACCEPT_WITH_REVIEWER_FIX", "reviewer_fix": True},
    )
    assert normalize_verdict("REWORK_REQUIRED") == (
        "corrections_required",
        {"label": "REWORK_REQUIRED"},
    )
    assert VERDICT_LABELS == {
        "ACCEPT": "approved",
        "ACCEPT_WITH_REVIEWER_FIX": "approved",
        "REWORK_REQUIRED": "corrections_required",
    }

    # The durable values already recorded in state normalize to
    # themselves, unchanged, so every existing read path keeps working.
    assert normalize_verdict("approved") == ("approved", {"label": "approved"})
    assert normalize_verdict("corrections_required") == (
        "corrections_required",
        {"label": "corrections_required"},
    )

    with pytest.raises(VerdictError, match="unknown verdict"):
        normalize_verdict("REJECTED")


def test_parse_verdict_accepts_canonical_labels() -> None:
    # INFRA-200: parse_verdict itself — the actual inbound entry point
    # a submitted Sol verdict goes through — must accept the three
    # canonical labels, not just normalize_verdict in isolation.
    accept = parse_verdict(
        json.dumps(verdict(verdict="ACCEPT", packets=[])),
        expected=binding(),
    )
    assert accept.verdict == "approved"
    accept_payload = json.loads(accept.verdict_json)
    assert accept_payload["verdict"] == "approved"
    assert accept_payload["label"] == "ACCEPT"
    assert "reviewer_fix" not in accept_payload

    fix = parse_verdict(
        json.dumps(verdict(verdict="ACCEPT_WITH_REVIEWER_FIX", packets=[])),
        expected=binding(),
    )
    assert fix.verdict == "approved"
    fix_payload = json.loads(fix.verdict_json)
    assert fix_payload["verdict"] == "approved"
    assert fix_payload["label"] == "ACCEPT_WITH_REVIEWER_FIX"
    assert fix_payload["reviewer_fix"] is True

    rework = parse_verdict(
        json.dumps(verdict(verdict="REWORK_REQUIRED")), expected=binding()
    )
    assert rework.verdict == "corrections_required"
    rework_payload = json.loads(rework.verdict_json)
    assert rework_payload["verdict"] == "corrections_required"
    assert rework_payload["label"] == "REWORK_REQUIRED"
    assert "reviewer_fix" not in rework_payload

    # Every field the strict envelope requires survives the merge, and
    # the packets themselves parse exactly as with a durable-value
    # document.
    assert rework.packets == parse_verdict(
        json.dumps(verdict(verdict="corrections_required")),
        expected=binding(),
    ).packets
    assert rework_payload["repository"] == "j-paterson/demo"
    assert rework_payload["branch"] == "feature/eng-9"
    assert rework_payload["reviewed_sha"] == SHA

    # An unknown label still fails closed exactly as before.
    with pytest.raises(VerdictError, match="unknown verdict"):
        parse_verdict(
            json.dumps(verdict(verdict="REJECTED", packets=[])),
            expected=binding(),
        )


def test_reviewer_fix_label_is_retained_in_verdict_json() -> None:
    # No schema change: parse_verdict merges normalize_verdict's marker
    # into the SAME envelope dict it already parsed — no field is
    # dropped or renamed — and exposes it as ReviewVerdict.verdict_json,
    # the exact payload a caller persists into
    # submitted_verdicts.verdict_json to retain the original label.
    document = verdict(verdict="ACCEPT_WITH_REVIEWER_FIX", packets=[])
    parsed = parse_verdict(json.dumps(document), expected=binding())

    assert parsed.verdict == "approved"
    stored = json.loads(parsed.verdict_json)
    assert stored["verdict"] == "approved"
    assert stored["label"] == "ACCEPT_WITH_REVIEWER_FIX"
    assert stored["reviewer_fix"] is True
    assert stored["repository"] == document["repository"]
    assert stored["branch"] == document["branch"]
    assert stored["reviewed_sha"] == document["reviewed_sha"]
    assert stored["packets"] == document["packets"]

    # REWORK_REQUIRED retains its label with no reviewer_fix marker.
    rework = parse_verdict(
        json.dumps(verdict(verdict="REWORK_REQUIRED")), expected=binding()
    )
    rework_stored = json.loads(rework.verdict_json)
    assert rework_stored["label"] == "REWORK_REQUIRED"
    assert "reviewer_fix" not in rework_stored

    # Existing durable-value documents parse exactly as before: the
    # marker's label merely restates the verdict, with no reviewer_fix
    # key added — a no-op merge in substance.
    plain = parse_verdict(json.dumps(verdict()), expected=binding())
    plain_stored = json.loads(plain.verdict_json)
    assert plain_stored["verdict"] == "corrections_required"
    assert plain_stored["label"] == "corrections_required"
    assert "reviewer_fix" not in plain_stored


def test_idle_terminal_report_is_exact_and_leaves_no_continuation() -> None:
    report = "Review queue empty — waiting for the next assignment."
    assert report == IDLE_TERMINAL_REPORT

    idle = parse_turn_report(report, expected=binding())
    assert idle is None

    idle = parse_turn_report(f"  {report}\n", expected=binding())
    assert idle is None

    parsed = parse_turn_report(json.dumps(verdict()), expected=binding())
    assert isinstance(parsed, ReviewVerdict)


def test_legacy_idle_token_still_parses_as_idle() -> None:
    """A Merger thread provisioned under the previous generation still
    reports the old ``BLOCKED_ON_EXTERNAL_INTAKE`` terminal token; it
    must keep parsing as idle (no verdict) for migration compatibility,
    exact match only, whitespace trimmed."""

    assert frozenset({"BLOCKED_ON_EXTERNAL_INTAKE"}) == LEGACY_IDLE_TERMINAL_REPORTS

    idle = parse_turn_report("BLOCKED_ON_EXTERNAL_INTAKE", expected=binding())
    assert idle is None

    idle = parse_turn_report(
        "  BLOCKED_ON_EXTERNAL_INTAKE\n", expected=binding()
    )
    assert idle is None


def test_forbidden_pause_and_advisory_reports_fail_closed() -> None:
    with pytest.raises(VerdictError, match="forbidden"):
        parse_turn_report("PAUSED_NO_ELIGIBLE_WORK", expected=binding())
    with pytest.raises(VerdictError):
        parse_turn_report(
            "Review queue empty — waiting for the next assignment. "
            "I will keep checking.",
            expected=binding(),
        )
    with pytest.raises(VerdictError):
        parse_turn_report(
            "still waiting for eligible work", expected=binding()
        )
    with pytest.raises(VerdictError):
        # The legacy token is recognized only as an exact match -- it
        # must not become a free-text idle escape hatch either.
        parse_turn_report(
            "BLOCKED_ON_EXTERNAL_INTAKE and still checking",
            expected=binding(),
        )


def test_schema_files_mirror_the_typed_contract() -> None:
    verdict_schema = json.loads(
        (SCHEMAS / "review-verdict.json").read_text(encoding="utf-8")
    )
    packet_schema = json.loads(
        (SCHEMAS / "correction-packet.json").read_text(encoding="utf-8")
    )

    assert verdict_schema["properties"]["verdict"]["enum"] == [
        "approved",
        "corrections_required",
    ]
    assert verdict_schema["additionalProperties"] is False
    assert set(verdict_schema["required"]) == {
        "verdict",
        "repository",
        "branch",
        "reviewed_sha",
        "packets",
    }
    assert "pr_number" not in verdict_schema["properties"]
    assert packet_schema["properties"]["severity"]["enum"] == [
        "Critical",
        "Important",
    ]
    assert packet_schema["additionalProperties"] is False
    assert "pr_number" not in packet_schema["properties"]
    # INFRA-623: summary_plain is the one optional packet property.
    assert set(packet_schema["required"]) == set(
        packet_schema["properties"]
    ) - {"summary_plain"}


# -- INFRA-340 Sol correction e64b01cc: the typed administrative marker --


def test_administrative_condition_is_none_by_default() -> None:
    parsed = parse_verdict(json.dumps(verdict()), expected=binding())
    assert parsed.administrative_condition is None


def test_administrative_condition_missing_pull_request_is_parsed() -> None:
    document = verdict(administrative_condition="missing_pull_request")
    parsed = parse_verdict(json.dumps(document), expected=binding())

    assert parsed.administrative_condition == "missing_pull_request"
    assert parsed.verdict == "corrections_required"
    # It rides along in verdict_json -- the exact payload persisted
    # into submitted_verdicts.verdict_json -- so a settlement re-parse
    # of the durable row recovers it too.
    stored = json.loads(parsed.verdict_json)
    assert stored["administrative_condition"] == "missing_pull_request"


def test_administrative_condition_rejects_unknown_values() -> None:
    document = verdict(administrative_condition="the_dog_ate_my_pull_request")
    with pytest.raises(VerdictError, match="administrative_condition"):
        parse_verdict(json.dumps(document), expected=binding())


def test_administrative_condition_requires_corrections_required() -> None:
    # An approved verdict has nothing to mark administrative -- the
    # typed field is refused outright rather than silently ignored.
    document = verdict(
        verdict="approved", packets=[], administrative_condition="missing_pull_request"
    )
    with pytest.raises(VerdictError, match="administrative_condition"):
        parse_verdict(json.dumps(document), expected=binding())


def test_administrative_condition_survives_with_pr_number() -> None:
    document = verdict(administrative_condition="missing_pull_request")
    parsed = parse_verdict(json.dumps(document), expected=binding())
    stamped = parsed.with_pr_number(9)
    assert stamped.administrative_condition == "missing_pull_request"


def test_administrative_conditions_is_a_closed_vocabulary() -> None:
    assert ADMINISTRATIVE_CONDITIONS == ("missing_pull_request",)


def test_administrative_condition_reason_round_trips() -> None:
    reason = administrative_condition_reason("missing_pull_request")
    assert reason == "administrative_condition:missing_pull_request"
    assert parse_administrative_condition_reason(reason) == "missing_pull_request"

    with pytest.raises(VerdictError, match="administrative condition"):
        administrative_condition_reason("not_a_real_condition")


@pytest.mark.parametrize(
    "reason",
    [
        None,
        "",
        "correction packets returned to lead",
        "administrative_condition:",
        "administrative_condition:not_a_real_condition",
        "totally free text mentioning administrative_condition:missing_pull_request",
    ],
)
def test_parse_administrative_condition_reason_never_infers_from_free_text(
    reason: str | None,
) -> None:
    # The ONLY value this ever returns non-None for is an EXACT,
    # whole-string match of the fixed prefix plus a closed-vocabulary
    # condition -- never a substring match or any other inference over
    # reviewer-authored or operator-authored free text.
    assert parse_administrative_condition_reason(reason) is None


# ---- INFRA-283 slice D: ReviewVerdict.from_wire / from_stored ----------


def test_from_wire_parses_every_verdict_kind_with_distinct_identities() -> None:
    """``ReviewVerdict.from_wire`` is now the ONE place a wire verdict
    document is turned into the stable internal form -- ``parse_verdict``
    is a thin alias for it (asserted below). Schema-shaped fixtures with
    distinct repository/branch/reviewed_sha per verdict kind.
    """

    corrections_binding = binding(
        repository="j-paterson/alpha",
        branch="feature/infra-283-d",
        reviewed_sha=SHA,
    )
    corrections_document = verdict(
        repository="j-paterson/alpha",
        branch="feature/infra-283-d",
        reviewed_sha=SHA,
        packets=[
            packet(
                repository="j-paterson/alpha",
                branch="feature/infra-283-d",
                reviewed_sha=SHA,
            )
        ],
    )
    from_wire = ReviewVerdict.from_wire(
        json.dumps(corrections_document), expected=corrections_binding
    )
    assert from_wire == parse_verdict(
        json.dumps(corrections_document), expected=corrections_binding
    )
    assert from_wire.verdict == "corrections_required"
    assert from_wire.repository == "j-paterson/alpha"
    assert from_wire.reviewed_sha == SHA
    assert len(from_wire.packets) == 1

    approved_binding = binding(
        repository="j-paterson/beta",
        branch="release/infra-283-d",
        reviewed_sha=OTHER_SHA,
    )
    approved_document = verdict(
        verdict="approved",
        repository="j-paterson/beta",
        branch="release/infra-283-d",
        reviewed_sha=OTHER_SHA,
        packets=[],
    )
    approved = ReviewVerdict.from_wire(
        json.dumps(approved_document), expected=approved_binding
    )
    assert approved == parse_verdict(
        json.dumps(approved_document), expected=approved_binding
    )
    assert approved.verdict == "approved"
    assert approved.repository == "j-paterson/beta"
    assert approved.reviewed_sha == OTHER_SHA
    assert approved.packets == ()

    # Distinct identities never collide.
    assert from_wire.repository != approved.repository
    assert from_wire.reviewed_sha != approved.reviewed_sha


def test_from_wire_rejects_malformed_wire_input() -> None:
    with pytest.raises(VerdictError, match="not valid JSON"):
        ReviewVerdict.from_wire("not json", expected=binding())


def test_from_stored_round_trips_a_durable_document_of_every_kind() -> None:
    """The stored-form accessor: ``ReviewVerdict.from_stored`` re-derives
    the exact same :class:`ReviewVerdict` from the durable
    ``verdict_json`` a first :meth:`ReviewVerdict.from_wire` parse
    produced -- one corrections_required verdict (with a packet) and one
    approved verdict (with none), each at its own distinct
    repository/branch/reviewed_sha -- exactly as
    ``MergerTurnService._settle_wake`` and
    ``ReviewService.recover_submitted_verdict`` rely on for settlement.
    """

    corrections_binding = binding(
        repository="j-paterson/gamma",
        branch="feature/eng-500",
        reviewed_sha=SHA,
    )
    corrections_document = verdict(
        repository="j-paterson/gamma",
        branch="feature/eng-500",
        reviewed_sha=SHA,
        packets=[
            packet(
                repository="j-paterson/gamma",
                branch="feature/eng-500",
                reviewed_sha=SHA,
            )
        ],
    )
    first = ReviewVerdict.from_wire(
        json.dumps(corrections_document), expected=corrections_binding
    )
    stored = ReviewVerdict.from_stored(
        first.verdict_json, expected=corrections_binding
    )
    assert stored == first
    assert stored.verdict == "corrections_required"
    # By construction, identical to the two-step sequence every migrated
    # call site (``_settle_wake``, ``recover_submitted_verdict``) used to
    # spell out inline.
    assert stored == ReviewVerdict.from_wire(
        settlement_ready_verdict_json(first.verdict_json),
        expected=corrections_binding,
    )

    approved_binding = binding(
        repository="j-paterson/delta",
        branch="release/eng-501",
        reviewed_sha=OTHER_SHA,
    )
    approved_document = verdict(
        verdict="approved",
        repository="j-paterson/delta",
        branch="release/eng-501",
        reviewed_sha=OTHER_SHA,
        packets=[],
    )
    first_approved = ReviewVerdict.from_wire(
        json.dumps(approved_document), expected=approved_binding
    )
    stored_approved = ReviewVerdict.from_stored(
        first_approved.verdict_json, expected=approved_binding
    )
    assert stored_approved == first_approved
    assert stored_approved.verdict == "approved"

    # The two kinds never cross-contaminate identity.
    assert stored.reviewed_sha != stored_approved.reviewed_sha
    assert stored.repository != stored_approved.repository


def test_from_stored_collapses_a_canonical_label_to_its_durable_value() -> None:
    # A document originally submitted under a canonical reviewer-facing
    # label (INFRA-200) is durably stored with that label riding along
    # under ``label``. Re-deriving it through the stored-form accessor
    # -- exactly what settlement does -- reads the durable value, not
    # the original label: ``settlement_ready_verdict_json`` strips the
    # marker rather than restoring it (that restoration is
    # ``_original_label_verdict_json``'s distinct job, for duplicate-
    # submission identity comparison, not settlement).
    document = verdict(verdict="ACCEPT_WITH_REVIEWER_FIX", packets=[])
    first = ReviewVerdict.from_wire(json.dumps(document), expected=binding())
    assert json.loads(first.verdict_json)["label"] == "ACCEPT_WITH_REVIEWER_FIX"

    stored = ReviewVerdict.from_stored(first.verdict_json, expected=binding())
    assert stored.verdict == "approved"
    assert json.loads(stored.verdict_json)["label"] == "approved"
    assert "reviewer_fix" not in json.loads(stored.verdict_json)


def test_from_stored_rejects_a_document_that_does_not_parse() -> None:
    with pytest.raises(VerdictError, match="not valid JSON"):
        ReviewVerdict.from_stored("not json", expected=binding())


def test_packet_summary_plain_is_optional_and_validated() -> None:
    from hermes_orchestrator.verdicts import PACKET_KEYS, _parse_packet

    base = {
        "severity": "Critical",
        "repository": "j-paterson/demo",
        "branch": "feature/eng-9",
        "reviewed_sha": "a" * 40,
        "evidence": "src/a.py:1",
        "acceptance_criterion": "passes",
        "required_correction": "fix",
        "required_tests": ["t"],
    }
    assert set(base) == PACKET_KEYS
    assert _parse_packet(base).summary_plain is None
    assert _parse_packet({**base, "summary_plain": "Plain."}).summary_plain == "Plain."
    for bad in ("", "  ", 3):
        with pytest.raises(VerdictError, match="summary_plain"):
            _parse_packet({**base, "summary_plain": bad})
    with pytest.raises(VerdictError, match="bogus"):
        _parse_packet({**base, "bogus": "x"})
