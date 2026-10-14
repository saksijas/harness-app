"""P2 Task 8: the table for `classify_commit`, written for the pure rule."""

import pytest

from switchboard.prwatch.delta import classify_commit
from switchboard.prwatch.gh_reads import CommitInfo


def hunk(start: int, length: int = 1) -> str:
    return f"@@ -{start},{length} +{start},{length} @@\n+x\n"


def commit(files, message="work", parents=1) -> CommitInfo:
    return CommitInfo("a" * 40, message, parents, tuple(files))


ANCHORS = [("core/queue.py", 30)]
KEYS = {"C123"}


@pytest.mark.parametrize(
    ("c", "want"),
    [
        (commit([("core/queue.py", hunk(300))], parents=2), "merge"),
        (commit([("other.py", hunk(1))], message="fix C123"), "fix"),
        (commit([("other.py", hunk(1))], message="fix C1234"), "new"),
        (commit([("other.py", hunk(1))], message="aC123 and C123b"), "new"),
        (commit([("core/queue.py", hunk(42))]), "fix"),  # 12 away
        (commit([("core/queue.py", hunk(43))]), "new"),  # 13 away
        (commit([("core/queue.py", hunk(18))]), "fix"),  # 12 below
        (commit([("core/queue.py", hunk(17))]), "new"),
        (commit([("core/queue.py", hunk(28, 5))]), "fix"),  # covers the anchor
        (commit([("core/queue.py", hunk(31) + hunk(300))]), "new"),  # one far hunk
        (commit([("core/queue.py", hunk(31)), ("core/other.py", hunk(31))]), "new"),
        (commit([("core/queue.py", None)]), "new"),  # binary or too large
        (commit([("core/queue.py", "")]), "new"),
        (commit([]), "new"),
    ],
)
def test_classify_commit(c, want):
    assert classify_commit(c, ANCHORS, KEYS, 12) == want


def test_an_anchor_without_a_line_is_never_a_fix():
    assert classify_commit(commit([("core/queue.py", hunk(30))]), [], KEYS, 12) == "new"
