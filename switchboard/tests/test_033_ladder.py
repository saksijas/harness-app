"""033 rung 4 (spec §6): a category earns auto-start with 9 clean of its
last 10 decisions; one dismissal steps it back down; every refusal holds."""

from types import SimpleNamespace

import pytest

from switchboard.config import ImproveSettings
from switchboard.improve import ladder
from switchboard.improve.ladder import Decision
from switchboard.improve.signals import Signal

W, N = 10, 9


def _ds(*outcomes: str) -> list[Decision]:
    return [
        Decision(f"f{i}", f"2026-11-{i + 1:02d}", o) for i, o in enumerate(outcomes)
    ]


def test_nine_clean_of_ten_earns_and_eight_does_not() -> None:
    assert ladder.earned(_ds(*["clean"] * 9, "unclean"), window=W, needed=N)
    assert not ladder.earned(
        _ds(*["clean"] * 8, "unclean", "unclean"), window=W, needed=N
    )
    assert not ladder.earned(_ds(*["clean"] * 9), window=W, needed=N)  # 9 decided


def test_one_dismissal_steps_the_category_down() -> None:
    earned = ["clean"] * 10
    assert ladder.earned(_ds(*earned), window=W, needed=N)
    assert not ladder.earned(_ds(*earned, "dismissed"), window=W, needed=N)
    # ... until a whole new window after it
    back = _ds(*earned, "dismissed", *["clean"] * 9)
    assert not ladder.earned(back, window=W, needed=N)
    assert ladder.earned(_ds(*earned, "dismissed", *["clean"] * 10), window=W, needed=N)


def test_the_rungs() -> None:
    assert ladder.rung([], window=W, needed=N) == 1
    assert ladder.rung(_ds("clean"), window=W, needed=N) == 2
    assert ladder.rung(_ds(*["unclean"] * 10), window=W, needed=N) == 3
    assert ladder.rung(_ds(*["clean"] * 10), window=W, needed=N) == 4


def _sig(kind, fid, at, auto=False, category="ui") -> Signal:
    return Signal(kind, category, at, {}, True, finding_id=fid, auto=auto)


def test_decisions_from_signals() -> None:
    got = ladder.decisions(
        [
            _sig("started", "a", "1"),
            _sig("merged_clean", "a", "5"),
            _sig("started", "b", "2"),
            _sig("merged_changed", "b", "6"),
            _sig("started", "c", "3"),  # still open: not a decision
            _sig("dismissed", "d", "4"),
            _sig("skipped", "e", "7"),
            _sig("started", "f", "3", auto=True),
            _sig("closed", "f", "8", auto=True),
            _sig("started", "g", "3"),
            _sig("closed", "g", "9"),
        ]
    )
    assert [(d.finding_id, d.outcome) for d in got["ui"]] == [
        ("d", "dismissed"),
        ("a", "clean"),
        ("b", "unclean"),
        ("e", "dismissed"),
        ("f", "dismissed"),
        ("g", "unclean"),
    ]


def _row(**kw):
    row = {"state": "new", "source": "scout", "kind": "ui", **kw}
    return row


def _may(settings=None, **kw):
    s = settings or ImproveSettings(auto_start=True)
    args = dict(
        finding=_row(),
        category_earned=True,
        repo_auto_approves=False,
        started_this_week=0,
        grant_offer=False,
    )
    args.update(kw)
    return ladder.may_auto_start(s, **args)


def test_auto_start_is_off_by_default() -> None:
    assert ImproveSettings().auto_start is False
    assert _may(ImproveSettings()) == "improve.auto_start is off"


def test_an_earned_new_proposal_may_auto_start() -> None:
    assert _may() is None


@pytest.mark.parametrize(
    ("kw", "why"),
    [
        ({"category_earned": False}, "not earned"),
        ({"finding": _row(kind="prompt")}, "second confirmation"),
        ({"finding": _row(kind="instructions")}, "second confirmation"),
        ({"finding": _row(source="prefs", kind="ui")}, "operator's to start"),
        ({"finding": _row(state="dismissed")}, "is dismissed"),
        ({"grant_offer": True}, "Make this grant"),
        ({"repo_auto_approves": True}, "plan gate would be skipped"),
        ({"started_this_week": 2}, "the cap"),
    ],
)
def test_each_refusal(kw, why) -> None:
    got = _may(**kw)
    assert got is not None and why in got


def test_needed_over_window_is_a_config_error() -> None:
    with pytest.raises(ValueError, match="auto_start_needed"):
        ImproveSettings(auto_start_window=5, auto_start_needed=9)


def test_settings_namespace_is_enough() -> None:
    s = SimpleNamespace(auto_start=True, auto_start_per_week=1)
    assert (
        ladder.may_auto_start(
            s,
            finding=_row(),
            category_earned=True,
            repo_auto_approves=False,
            started_this_week=1,
            grant_offer=False,
        )
        is not None
    )
