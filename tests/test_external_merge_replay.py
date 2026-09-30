"""External merge receipts converge across independent reconciler connections."""

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier
from typing import Any

import pytest

from hermes_orchestrator.db import Database
from hermes_orchestrator.github import (
    GitHubError,
    MergeCandidateOwned,
    MergeEffect,
    MergeEffectJournal,
)

REQUEST = {
    "repository": "j-paterson/demo",
    "number": 14,
    "sha": "1" * 40,
    "head_ref": "feature/demo",
    "base": "main",
    "merge_method": "squash",
}
RESPONSE = {"merged": True, "sha": "2" * 40}


@pytest.mark.parametrize("conflicting", [False, True])
def test_concurrent_external_receipts_recheck_same_effect_identity(
    tmp_path: Path, conflicting: bool
) -> None:
    path = tmp_path / "state.db"
    Database.open(path).close()
    barrier = Barrier(2)

    class SynchronizedJournal(MergeEffectJournal):
        first_read = True

        def get(self, effect_id: str) -> MergeEffect | None:
            result = super().get(effect_id)
            if self.first_read:
                self.first_read = False
                assert result is None
                barrier.wait(timeout=10)
            return result

    requests = [REQUEST, dict(REQUEST, base="other") if conflicting else REQUEST]

    def record(request: dict[str, Any]) -> MergeEffect | GitHubError:
        db = Database.open(path)
        try:
            try:
                return SynchronizedJournal(db).record_external(
                    "same-effect", request=request, response=RESPONSE
                )
            except GitHubError as error:
                return error
        finally:
            db.close()

    with ThreadPoolExecutor(max_workers=2) as workers:
        results = list(workers.map(record, requests))
    errors = [result for result in results if isinstance(result, GitHubError)]
    if conflicting:
        assert len(errors) == 1
        assert type(errors[0]) is GitHubError
        assert "different request" in str(errors[0])
    else:
        assert not errors
        assert results[0] == results[1]

    db = Database.open(path)
    try:
        journal = MergeEffectJournal(db)
        original = journal.get("same-effect")
        assert original is not None
        assert db.scalar("SELECT COUNT(*) FROM github_merge_effects") == 1
        assert db.scalar("SELECT COUNT(*) FROM github_merge_effect_inclusions") == 0
        writes = db.scalar("SELECT total_changes()")
        assert (
            journal.record_external(
                "same-effect", request=original.request, response=RESPONSE
            )
            == original
        )
        with pytest.raises(MergeCandidateOwned):
            journal.record_external(
                "different-effect", request=original.request, response=RESPONSE
            )
        assert db.scalar("SELECT total_changes()") == writes
        assert journal.get("same-effect") == original
    finally:
        db.close()
