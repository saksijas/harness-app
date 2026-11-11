"""033 rung 2 (spec §4): the stars adjusted by the operator's accept and
dismiss rate per proposal kind."""

from switchboard.improve import rerank
from switchboard.improve.rerank import Rate
from switchboard.improve.signals import Signal


def _s(kind: str, category: str = "ui", auto: bool = False) -> Signal:
    return Signal(kind, category, "2026-11-01T00:00:00+00:00", {}, True, auto=auto)


def test_no_history_moves_nothing() -> None:
    assert rerank.shift(Rate()) == 0
    assert rerank.score(3, None) == 3.0
    assert rerank.score(3, Rate()) == 3.0


def test_one_decision_moves_less_than_ten() -> None:
    one, ten = rerank.shift(Rate(0, 1)), rerank.shift(Rate(0, 10))
    assert ten < one < 0
    assert rerank.shift(Rate(10, 0)) == -ten  # symmetric
    assert abs(ten) < rerank.MAX_SHIFT


def test_the_score_stays_in_one_to_five() -> None:
    assert rerank.score(5, Rate(50, 0)) == 5.0
    assert rerank.score(1, Rate(0, 50)) == 1.0
    assert 1.0 < rerank.score(3, Rate(0, 50)) < 3.0


def test_an_invalid_rating_has_no_score() -> None:
    for bad in (0, 6, "4", None, True, 4.5):
        assert rerank.score(bad, Rate(3, 0)) is None


def test_rates_count_the_operators_decisions_only() -> None:
    rates = rerank.kind_rates(
        [
            _s("started"),
            _s("started", auto=True),
            _s("dismissed"),
            _s("skipped"),
            _s("merged_clean"),
            _s("started", "doc"),
        ]
    )
    assert rates == {"ui": Rate(1, 2), "doc": Rate(1, 0)}


def test_a_dismissed_kind_ranks_below_a_started_one_of_the_same_stars() -> None:
    rates = {"ui": Rate(0, 6), "doc": Rate(6, 0)}
    rows = [
        {"kind": "ui", "evidence_json": '{"proposal": {"rating": 4}}'},
        {"kind": "doc", "evidence_json": '{"proposal": {"rating": 4}}'},
        {"kind": "copy", "evidence_json": '{"proposal": {"rating": 5}}'},
    ]
    assert [r["kind"] for r in rerank.ranked(rows, rates)] == ["copy", "doc", "ui"]
