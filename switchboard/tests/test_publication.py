"""What is left of Deliver's publication (031 Task 14): the PR body file
lives in the daemon-owned, private `<state dir>/publication/`. The publish
step's tests (the journal, the SHA push, create-or-adopt, reconciliation,
"delivered") went with Deliver; a composed task's publication is
tests/e2e/test_compose_publish.py's.
"""

from pathlib import Path

from switchboard.workflow import publication


def test_body_dir_is_private(tmp_path: Path):
    path = publication.body_path(tmp_path / "state", "op_1")
    assert path.parent == tmp_path / "state" / "publication"
    assert (path.parent.stat().st_mode & 0o777) == 0o700
