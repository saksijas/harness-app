"""015 Task 3 (W2): the starter review checklist carries Harness's recurring
defect classes and worked examples, and stays small enough for every
build and review agent's prompt (compose/review_docs.CAP)."""

from pathlib import Path

from switchboard.compose import review_docs

CHECKLIST = Path(__file__).resolve().parents[2] / "docs" / "review-checklist.md"


def test_the_checklist_has_the_recurring_classes_and_stays_small() -> None:
    text = CHECKLIST.read_text()
    for phrase in (
        "grep the old spelling",
        "one transaction",
        "compare-and-set",
        "Insert-or-ignore",
        "Identity by timestamp",
        "Delete keyed on the pair only",
        "every equivalent path",
        "named follow-up",
    ):
        assert phrase in text, phrase
    assert len(text.splitlines()) < 70
    assert len(text.encode()) < review_docs.CAP
