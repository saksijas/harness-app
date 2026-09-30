"""Trusted verification runner and receipt tests (INFRA-186)."""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path

import pytest

from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventStore
from hermes_orchestrator.impact_testing import TESTMON_DATA_FILENAME
from hermes_orchestrator.verifier import (
    BASELINE_ROLE,
    CANDIDATE_ROLE,
    BaselineRun,
    Verifier,
)

NOW = datetime(2026, 8, 30, 12, tzinfo=UTC)
GATE_ID = "demo-gate"
PASS_COMMAND = "python3 -c \"print('1 passed')\""
PASS_COMMAND_EXTRA_WHITESPACE = "python3    -c   \"print('1 passed')\""
OTHER_COMMAND = "python3 -c \"print('2 passed')\""
FAIL_COMMAND = "python3 -c \"import sys; sys.exit(1)\""


def git(checkout: Path, *args: str) -> None:
    subprocess.run(
        ("git", "-C", str(checkout), *args),
        check=True,
        capture_output=True,
        env={
            "GIT_AUTHOR_NAME": "t",
            "GIT_AUTHOR_EMAIL": "t@example.invalid",
            "GIT_COMMITTER_NAME": "t",
            "GIT_COMMITTER_EMAIL": "t@example.invalid",
            "PATH": "/usr/bin:/bin:/opt/homebrew/bin:/usr/local/bin",
            "HOME": str(checkout),
        },
    )


def build_repo(root: Path) -> Path:
    """A tiny real git repo with a tracked README/pyproject and an
    UNTRACKED uv.lock (so editing the lock file never shows up in
    ``git diff HEAD``, isolating dependency staleness from tree
    staleness)."""

    repo = root / "repo"
    repo.mkdir()
    (repo / "pyproject.toml").write_text("[project]\nname = 'demo'\n")
    (repo / "README.md").write_text("hello\n")
    (repo / "uv.lock").write_text("version = 1\n")
    git(repo, "init", "-q")
    git(repo, "add", "pyproject.toml", "README.md")
    git(repo, "commit", "-qm", "init")
    return repo


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    return build_repo(tmp_path)


@pytest.fixture
def database(tmp_path: Path) -> Iterator[Database]:
    value = Database.open(tmp_path / "state.db")
    try:
        yield value
    finally:
        value.close()


@pytest.fixture
def verifier(database: Database, tmp_path: Path) -> Verifier:
    return Verifier(
        database,
        events=EventStore(database),
        state_dir=tmp_path / "state",
        now=lambda: NOW,
    )


def receipt_count(database: Database) -> int:
    return int(database.scalar("SELECT count(*) FROM verification_receipts"))


def test_identical_runs_on_an_unchanged_tree_reuse_the_same_receipt(
    verifier: Verifier, repo: Path, database: Database
) -> None:
    first = verifier.run_verified(repo, gate_id=GATE_ID, command=PASS_COMMAND)
    second = verifier.run_verified(repo, gate_id=GATE_ID, command=PASS_COMMAND)

    assert first.receipt_id == second.receipt_id
    assert receipt_count(database) == 1
    assert first.exit_code == 0
    assert first.test_counts == {"passed": 1}


def test_two_candidates_with_an_identical_tree_never_collapse_to_one_receipt(
    verifier: Verifier, repo: Path, database: Database
) -> None:
    """Sol's evidenced defect, reproduced directly: candidate B is an
    empty commit on top of candidate A -- a different SHA, the IDENTICAL
    tree, dirty state, dependencies and runner. Before this correction the
    receipt content-addressed to the SAME id (``same_tree=True``,
    ``same_receipt=True``); now the two candidates are two distinct rows
    with two distinct ``verification_receipt.recorded`` events."""

    first = verifier.run_verified(repo, gate_id=GATE_ID, command=PASS_COMMAND)

    git(repo, "commit", "--allow-empty", "-qm", "candidate b")
    second = verifier.run_verified(repo, gate_id=GATE_ID, command=PASS_COMMAND)

    assert first.tree_hash == second.tree_hash
    assert first.candidate_sha != second.candidate_sha
    assert first.receipt_id != second.receipt_id
    assert receipt_count(database) == 2
    assert recorded_event_count(database) == 2


def recorded_event_count(database: Database) -> int:
    return int(
        database.scalar(
            "SELECT count(*) FROM events "
            "WHERE event_type='verification_receipt.recorded'"
        )
    )


def test_identical_reruns_record_exactly_one_receipt_and_one_recorded_event(
    verifier: Verifier, repo: Path, database: Database
) -> None:
    """INFRA-339 packet 4: ``run_verified`` used ``INSERT OR IGNORE`` for
    the receipt row but unconditionally appended
    ``verification_receipt.recorded`` -- an identical green rerun kept the
    same receipt_id while the recorded-event count went 1 -> 2. The event
    is now appended only when this call's own insert actually inserted."""

    first = verifier.run_verified(repo, gate_id=GATE_ID, command=PASS_COMMAND)
    assert recorded_event_count(database) == 1

    second = verifier.run_verified(repo, gate_id=GATE_ID, command=PASS_COMMAND)
    assert second.receipt_id == first.receipt_id
    assert receipt_count(database) == 1
    assert recorded_event_count(database) == 1

    # A third replay changes nothing further either.
    third = verifier.run_verified(repo, gate_id=GATE_ID, command=PASS_COMMAND)
    assert third.receipt_id == first.receipt_id
    assert receipt_count(database) == 1
    assert recorded_event_count(database) == 1


def test_a_fresh_receipt_validates_true(verifier: Verifier, repo: Path) -> None:
    receipt = verifier.run_verified(repo, gate_id=GATE_ID, command=PASS_COMMAND)

    outcome = verifier.validate(
        receipt.receipt_id, cwd=repo, gate_id=GATE_ID, command=PASS_COMMAND
    )

    assert outcome == (True, "fresh")


def test_a_forged_row_fails_signature_validation(
    verifier: Verifier, repo: Path, database: Database
) -> None:
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO verification_receipts("
            "receipt_id, schema_version, gate_id, command, tree_hash, "
            "dirty_patch_hash, dependency_hash, runner_fingerprint, "
            "exit_code, test_counts, duration_seconds, output_hash, "
            "signature, created_at) "
            "VALUES ('forged', 1, ?, ?, 'deadbeef', '', 'cafe', 'runner', "
            "0, '{}', 0.1, 'output', 'not-a-real-signature', ?)",
            (GATE_ID, PASS_COMMAND, NOW.isoformat()),
        )

    outcome = verifier.validate(
        "forged", cwd=repo, gate_id=GATE_ID, command=PASS_COMMAND
    )

    assert outcome == (False, "signature invalid")


def test_validate_reports_unknown_receipt(verifier: Verifier, repo: Path) -> None:
    outcome = verifier.validate(
        "does-not-exist", cwd=repo, gate_id=GATE_ID, command=PASS_COMMAND
    )

    assert outcome == (False, "unknown receipt")


def test_a_new_commit_makes_the_receipt_stale(
    verifier: Verifier, repo: Path
) -> None:
    receipt = verifier.run_verified(repo, gate_id=GATE_ID, command=PASS_COMMAND)

    (repo / "README.md").write_text("changed\n")
    git(repo, "add", "README.md")
    git(repo, "commit", "-qm", "change")

    outcome = verifier.validate(
        receipt.receipt_id, cwd=repo, gate_id=GATE_ID, command=PASS_COMMAND
    )

    assert outcome == (False, "stale: tree changed")


def test_an_uncommitted_edit_makes_the_receipt_stale(
    verifier: Verifier, repo: Path
) -> None:
    receipt = verifier.run_verified(repo, gate_id=GATE_ID, command=PASS_COMMAND)

    (repo / "README.md").write_text("dirty\n")

    outcome = verifier.validate(
        receipt.receipt_id, cwd=repo, gate_id=GATE_ID, command=PASS_COMMAND
    )

    assert outcome == (False, "stale: tree changed")


def test_a_different_candidate_with_an_identical_tree_makes_the_receipt_stale(
    verifier: Verifier, repo: Path
) -> None:
    """INFRA-339 packet 3 (Sol correction 03f54358): an empty commit is a
    genuinely different candidate SHA over the SAME tree -- ``validate``
    must report this distinctly from "stale: tree changed" rather than
    treating the two candidates as interchangeable."""

    receipt = verifier.run_verified(repo, gate_id=GATE_ID, command=PASS_COMMAND)

    git(repo, "commit", "--allow-empty", "-qm", "candidate b")

    outcome = verifier.validate(
        receipt.receipt_id, cwd=repo, gate_id=GATE_ID, command=PASS_COMMAND
    )

    assert outcome == (False, "stale: candidate changed")


def test_an_edited_dependency_lockfile_makes_the_receipt_stale(
    verifier: Verifier, repo: Path
) -> None:
    receipt = verifier.run_verified(repo, gate_id=GATE_ID, command=PASS_COMMAND)

    # uv.lock is untracked in this fixture, so this edit is invisible to
    # `git diff HEAD` and cannot change tree_hash or dirty_patch_hash.
    (repo / "uv.lock").write_text("version = 2\n")

    outcome = verifier.validate(
        receipt.receipt_id, cwd=repo, gate_id=GATE_ID, command=PASS_COMMAND
    )

    assert outcome == (False, "stale: dependencies changed")


def test_a_different_command_makes_the_receipt_stale(
    verifier: Verifier, repo: Path
) -> None:
    receipt = verifier.run_verified(repo, gate_id=GATE_ID, command=PASS_COMMAND)

    outcome = verifier.validate(
        receipt.receipt_id, cwd=repo, gate_id=GATE_ID, command=OTHER_COMMAND
    )

    assert outcome == (False, "stale: command changed")


def test_extra_whitespace_in_the_command_is_not_a_change(
    verifier: Verifier, repo: Path
) -> None:
    receipt = verifier.run_verified(repo, gate_id=GATE_ID, command=PASS_COMMAND)

    outcome = verifier.validate(
        receipt.receipt_id,
        cwd=repo,
        gate_id=GATE_ID,
        command=PASS_COMMAND_EXTRA_WHITESPACE,
    )

    assert outcome == (True, "fresh")


def test_a_changed_runner_fingerprint_makes_the_receipt_stale(
    verifier: Verifier, repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    receipt = verifier.run_verified(repo, gate_id=GATE_ID, command=PASS_COMMAND)

    monkeypatch.setattr("hermes_orchestrator.verifier.RUNNER_VERSION", 999)

    outcome = verifier.validate(
        receipt.receipt_id, cwd=repo, gate_id=GATE_ID, command=PASS_COMMAND
    )

    assert outcome == (False, "stale: runner or environment changed")


def test_a_failing_command_records_its_exit_code_and_validate_refuses_it(
    verifier: Verifier, repo: Path
) -> None:
    receipt = verifier.run_verified(repo, gate_id=GATE_ID, command=FAIL_COMMAND)

    assert receipt.exit_code == 1

    outcome = verifier.validate(
        receipt.receipt_id, cwd=repo, gate_id=GATE_ID, command=FAIL_COMMAND
    )

    assert outcome == (False, "receipt records a failing run")


def test_find_fresh_returns_none_on_a_changed_tree_and_the_receipt_otherwise(
    verifier: Verifier, repo: Path
) -> None:
    receipt = verifier.run_verified(repo, gate_id=GATE_ID, command=PASS_COMMAND)

    found = verifier.find_fresh(repo, gate_id=GATE_ID, command=PASS_COMMAND)
    assert found is not None
    assert found.receipt_id == receipt.receipt_id

    (repo / "README.md").write_text("changed\n")
    git(repo, "add", "README.md")
    git(repo, "commit", "-qm", "change")

    assert verifier.find_fresh(repo, gate_id=GATE_ID, command=PASS_COMMAND) is None


def test_the_signing_key_is_created_once_with_restrictive_permissions(
    verifier: Verifier, repo: Path, tmp_path: Path
) -> None:
    verifier.run_verified(repo, gate_id=GATE_ID, command=PASS_COMMAND)

    key_path = tmp_path / "state" / "verifier.key"
    assert key_path.exists()
    mode = key_path.stat().st_mode & 0o777
    assert mode == 0o600
    key_bytes = bytes.fromhex(key_path.read_text().strip())
    assert len(key_bytes) == 32


# --- validate_for_tree (INFRA-186 P9: the any-agent transition validator) ---


def test_validate_for_tree_is_fresh_on_an_unchanged_tree_without_a_command(
    verifier: Verifier, repo: Path
) -> None:
    receipt = verifier.run_verified(repo, gate_id=GATE_ID, command=PASS_COMMAND)

    outcome = verifier.validate_for_tree(
        receipt.receipt_id, cwd=repo, gate_id=GATE_ID
    )

    assert outcome == (True, "fresh")


def test_validate_for_tree_reports_gate_mismatch(
    verifier: Verifier, repo: Path
) -> None:
    receipt = verifier.run_verified(repo, gate_id=GATE_ID, command=PASS_COMMAND)

    outcome = verifier.validate_for_tree(
        receipt.receipt_id, cwd=repo, gate_id="some-other-gate"
    )

    assert outcome == (False, "gate mismatch")


def test_validate_for_tree_is_stale_on_a_tree_change(
    verifier: Verifier, repo: Path
) -> None:
    receipt = verifier.run_verified(repo, gate_id=GATE_ID, command=PASS_COMMAND)

    (repo / "README.md").write_text("changed\n")
    git(repo, "add", "README.md")
    git(repo, "commit", "-qm", "change")

    outcome = verifier.validate_for_tree(
        receipt.receipt_id, cwd=repo, gate_id=GATE_ID
    )

    assert outcome == (False, "stale: tree changed")


def test_validate_for_tree_reports_a_forged_row_invalid(
    verifier: Verifier, repo: Path, database: Database
) -> None:
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO verification_receipts("
            "receipt_id, schema_version, gate_id, command, tree_hash, "
            "dirty_patch_hash, dependency_hash, runner_fingerprint, "
            "exit_code, test_counts, duration_seconds, output_hash, "
            "signature, created_at) "
            "VALUES ('forged-for-tree', 1, ?, ?, 'deadbeef', '', 'cafe', "
            "'runner', 0, '{}', 0.1, 'output', 'not-a-real-signature', ?)",
            (GATE_ID, PASS_COMMAND, NOW.isoformat()),
        )

    outcome = verifier.validate_for_tree(
        "forged-for-tree", cwd=repo, gate_id=GATE_ID
    )

    assert outcome == (False, "signature invalid")


def test_validate_for_tree_refuses_a_failing_run(
    verifier: Verifier, repo: Path
) -> None:
    receipt = verifier.run_verified(repo, gate_id=GATE_ID, command=FAIL_COMMAND)

    outcome = verifier.validate_for_tree(
        receipt.receipt_id, cwd=repo, gate_id=GATE_ID
    )

    assert outcome == (False, "receipt records a failing run")


def test_validate_for_tree_reports_unknown_receipt(
    verifier: Verifier, repo: Path
) -> None:
    outcome = verifier.validate_for_tree(
        "does-not-exist", cwd=repo, gate_id=GATE_ID
    )

    assert outcome == (False, "unknown receipt")


# --- authorized gate specifications (Sol reviewer Critical finding 1) ---


def test_the_candidate_full_gate_is_the_only_authorized_gate_by_default() -> None:
    from hermes_orchestrator.verifier import AUTHORIZED_GATES

    assert AUTHORIZED_GATES == {"candidate-full-gate": "uv run pytest -q"}


def test_an_unauthorized_command_for_the_candidate_full_gate_is_refused(
    verifier: Verifier, repo: Path, database: Database
) -> None:
    with pytest.raises(ValueError):
        verifier.run_verified(repo, gate_id="candidate-full-gate", command="true")

    assert receipt_count(database) == 0


def test_an_authorized_gate_produces_a_fresh_receipt_for_its_exact_command(
    verifier: Verifier, repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "hermes_orchestrator.verifier.AUTHORIZED_GATES",
        {"fake-full-gate": PASS_COMMAND},
    )

    receipt = verifier.run_verified(
        repo, gate_id="fake-full-gate", command=PASS_COMMAND
    )

    outcome = verifier.validate_for_tree(
        receipt.receipt_id, cwd=repo, gate_id="fake-full-gate"
    )

    assert outcome == (True, "fresh")


def test_extra_whitespace_in_an_authorized_command_still_matches(
    verifier: Verifier, repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "hermes_orchestrator.verifier.AUTHORIZED_GATES",
        {"fake-full-gate": PASS_COMMAND},
    )

    receipt = verifier.run_verified(
        repo, gate_id="fake-full-gate", command=PASS_COMMAND_EXTRA_WHITESPACE
    )

    assert receipt.exit_code == 0


def test_validate_for_tree_rejects_a_receipt_when_the_authorized_command_changes(
    verifier: Verifier, repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "hermes_orchestrator.verifier.AUTHORIZED_GATES",
        {"fake-full-gate": PASS_COMMAND},
    )
    receipt = verifier.run_verified(
        repo, gate_id="fake-full-gate", command=PASS_COMMAND
    )

    monkeypatch.setattr(
        "hermes_orchestrator.verifier.AUTHORIZED_GATES",
        {"fake-full-gate": OTHER_COMMAND},
    )

    outcome = verifier.validate_for_tree(
        receipt.receipt_id, cwd=repo, gate_id="fake-full-gate"
    )

    assert outcome[0] is False
    assert outcome[1] in ("stale: command not authorized", "signature invalid")


def test_changing_the_authorized_gate_specification_invalidates_earlier_receipts(
    verifier: Verifier, repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "hermes_orchestrator.verifier.AUTHORIZED_GATES",
        {"fake-full-gate": PASS_COMMAND},
    )
    receipt = verifier.run_verified(
        repo, gate_id="fake-full-gate", command=PASS_COMMAND
    )
    fresh = verifier.validate_for_tree(
        receipt.receipt_id, cwd=repo, gate_id="fake-full-gate"
    )
    assert fresh == (True, "fresh")

    monkeypatch.setattr(
        "hermes_orchestrator.verifier.AUTHORIZED_GATES",
        {"fake-full-gate": OTHER_COMMAND},
    )

    outcome = verifier.validate_for_tree(
        receipt.receipt_id, cwd=repo, gate_id="fake-full-gate"
    )

    assert outcome[0] is False


def test_receipt_ids_for_gate_orders_newest_first(
    verifier: Verifier, repo: Path
) -> None:
    first = verifier.run_verified(repo, gate_id=GATE_ID, command=PASS_COMMAND)

    (repo / "README.md").write_text("changed\n")
    git(repo, "add", "README.md")
    git(repo, "commit", "-qm", "change")
    second = verifier.run_verified(repo, gate_id=GATE_ID, command=PASS_COMMAND)

    assert verifier.receipt_ids_for_gate(GATE_ID) == (
        second.receipt_id,
        first.receipt_id,
    )
    assert verifier.receipt_ids_for_gate("no-such-gate") == ()


# --------------------------------------------------------------------
# attestation without tree freshness, and the effective-environment
# guard on an authorized gate (INFRA-315 review C01/C02).
# --------------------------------------------------------------------


def test_validate_attested_proves_a_green_run_without_asserting_where(
    verifier: Verifier, repo: Path
) -> None:
    receipt = verifier.run_verified(repo, gate_id=GATE_ID, command=PASS_COMMAND)

    (repo / "README.md").write_text("moved on\n")
    git(repo, "add", "README.md")
    git(repo, "commit", "-qm", "move on")

    # Freshness against the CURRENT tree is gone ...
    assert verifier.validate_for_tree(receipt.receipt_id, cwd=repo, gate_id=GATE_ID)[
        0
    ] is False
    # ... but the receipt is still an attested green run of that gate.
    assert verifier.validate_attested(receipt.receipt_id, gate_id=GATE_ID) == (
        True,
        "attested",
    )


def test_validate_attested_rejects_unknown_tampered_failed_and_other_gates(
    verifier: Verifier, repo: Path, database: Database
) -> None:
    assert verifier.validate_attested("nope", gate_id=GATE_ID) == (
        False,
        "unknown receipt",
    )

    failing = verifier.run_verified(repo, gate_id=GATE_ID, command=FAIL_COMMAND)
    assert verifier.validate_attested(failing.receipt_id, gate_id=GATE_ID) == (
        False,
        "receipt records a failing run",
    )

    green = verifier.run_verified(repo, gate_id=GATE_ID, command=PASS_COMMAND)
    assert verifier.validate_attested(green.receipt_id, gate_id="other-gate") == (
        False,
        "gate mismatch",
    )

    with database.transaction() as connection:
        connection.execute(
            "UPDATE verification_receipts SET signature = ? WHERE receipt_id = ?",
            ("00" * 32, green.receipt_id),
        )
    assert verifier.validate_attested(green.receipt_id, gate_id=GATE_ID) == (
        False,
        "signature invalid",
    )


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("PYTEST_ADDOPTS", "-k smoke"),
        ("PYTEST_ADDOPTS", "--lf"),
        ("PYTEST_PLUGINS", "sitecustomize"),
        ("PYTEST_DISABLE_PLUGIN_AUTOLOAD", "1"),
    ],
)
def test_an_authorized_gate_refuses_an_environment_that_narrows_collection(
    verifier: Verifier,
    repo: Path,
    database: Database,
    monkeypatch: pytest.MonkeyPatch,
    name: str,
    value: str,
) -> None:
    """The authorized command's text cannot establish a full collection
    on its own; the environment it runs under is part of what it means."""

    monkeypatch.setattr(
        "hermes_orchestrator.verifier.AUTHORIZED_GATES",
        {"authorized-gate": PASS_COMMAND},
    )
    monkeypatch.setenv(name, value)

    with pytest.raises(ValueError, match=name):
        verifier.run_verified(
            repo, gate_id="authorized-gate", command=PASS_COMMAND
        )

    assert receipt_count(database) == 0


def test_an_authorized_gate_accepts_coverage_collection_that_deselects_nothing(
    verifier: Verifier, repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "hermes_orchestrator.verifier.AUTHORIZED_GATES",
        {"authorized-gate": PASS_COMMAND},
    )

    receipt = verifier.run_verified(
        repo,
        gate_id="authorized-gate",
        command=PASS_COMMAND,
        env={"PATH": "/usr/bin:/bin", "PYTEST_ADDOPTS": "--testmon-noselect"},
    )

    assert receipt.exit_code == 0
    assert receipt.test_counts == {"passed": 1}


def test_an_unauthorized_gate_is_not_constrained_by_the_environment(
    verifier: Verifier, repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The guard belongs to gates whose command is fixed in trusted
    code; an ad-hoc gate id was never making that claim."""

    monkeypatch.setenv("PYTEST_ADDOPTS", "-k smoke")

    receipt = verifier.run_verified(repo, gate_id=GATE_ID, command=PASS_COMMAND)

    assert receipt.exit_code == 0


# --- reusable baseline evidence (INFRA-304 packet 2, Sol f522683d) ---------
#
# Baseline evidence rides the EXISTING verification-receipt path: the
# receipt row carries the runner's measured facts, and the evidence
# document (base identity, selection, failure signatures, raw counts,
# candidate comparison) is persisted as the JSON payload of one event on
# that same receipt aggregate. These tests drive ``run_verified`` and
# ``baseline_lookup`` -- the production producer and the production
# consumer -- never a helper of their own.

BASE_SUMMARY = (
    "PASSED tests/test_ok.py::test_ok",
    "FAILED tests/test_flaky.py::test_env - AssertionError: assert 1 == 2",
    "1 failed, 1 passed, 1 skipped in 0.10s",
)
CHANGED_SIGNATURE_SUMMARY = (
    "PASSED tests/test_ok.py::test_ok",
    "FAILED tests/test_flaky.py::test_env - ValueError: connection refused",
    "1 failed, 1 passed, 1 skipped in 0.10s",
)
NEW_FAILURE_SUMMARY = (
    "PASSED tests/test_ok.py::test_ok",
    "FAILED tests/test_flaky.py::test_env - AssertionError: assert 1 == 2",
    "FAILED tests/test_new.py::test_regressed - AssertionError: assert 3 == 4",
    "2 failed, 1 passed, 1 skipped in 0.10s",
)
SELECTION = ("tests",)
SUMMARY_FILE = "summary.txt"
# One fixed command for every run in these tests: the command and the
# selection are part of what a baseline matches on, so a candidate MUST
# run the identical command. It reads an UNTRACKED file, which lets the
# run's own output differ between base and candidate without changing the
# command, the tree, the dirty patch or the dependency fingerprint -- the
# runner still parses only its own measurement of its own subprocess.
BASE_COMMAND = (
    "python3 -c \"import pathlib; "
    "print(pathlib.Path('summary.txt').read_text())\""
)


def write_summary(repo: Path, lines: tuple[str, ...]) -> None:
    (repo / SUMMARY_FILE).write_text("\n".join(lines) + "\n")


def head_sha(checkout: Path) -> str:
    completed = subprocess.run(
        ("git", "-C", str(checkout), "rev-parse", "HEAD"),
        check=True,
        capture_output=True,
        text=True,
    )
    return completed.stdout.strip()


@pytest.fixture
def baseline_repo(repo: Path) -> Path:
    """The base commit a baseline is recorded against: a failing test's
    own module plus an unrelated one a candidate can touch instead."""

    (repo / "tests").mkdir()
    (repo / "tests" / "test_flaky.py").write_text("# the baseline failure\n")
    (repo / "module.py").write_text("value = 1\n")
    git(repo, "add", "tests/test_flaky.py", "module.py")
    git(repo, "commit", "-qm", "base")
    return repo


#: Exactly the tables real pytest-testmon creates and populates while it
#: collects coverage, and exactly the rows
#: ``impact_testing.coverage_dependencies`` reads back.
_IMPACT_SCHEMA_SQL = (
    "CREATE TABLE IF NOT EXISTS test_execution"
    "(id INTEGER PRIMARY KEY AUTOINCREMENT, test_name TEXT, duration REAL);"
    "CREATE TABLE IF NOT EXISTS file_fp"
    "(id INTEGER PRIMARY KEY AUTOINCREMENT, filename TEXT, "
    "method_checksums BLOB, fsha TEXT);"
    "CREATE TABLE IF NOT EXISTS test_execution_file_fp"
    "(test_execution_id INTEGER, fingerprint_id INTEGER);"
)


def write_impact_evidence(
    repo: Path, exercised: Mapping[str, Sequence[str]]
) -> None:
    """The dependency/impact evidence ``impact_testing`` ALREADY records:
    testmon's own rows saying which source files each test node was
    fingerprinted against. These tests never invoke real pytest-testmon,
    so the side effect a real coverage-collecting run has on
    ``.testmondata`` is written here instead -- the verifier still reads
    it through the production ``coverage_dependencies`` accessor, and
    nothing here is a second store."""

    connection = sqlite3.connect(repo / TESTMON_DATA_FILENAME)
    try:
        connection.executescript(_IMPACT_SCHEMA_SQL)
        for test_id, paths in exercised.items():
            execution_id = connection.execute(
                "INSERT INTO test_execution(test_name, duration) VALUES (?, ?)",
                (test_id, 0.001),
            ).lastrowid
            for path in paths:
                fingerprint_id = connection.execute(
                    "INSERT INTO file_fp(filename, method_checksums, fsha) "
                    "VALUES (?, ?, ?)",
                    (path, f"checksums-{test_id}-{path}".encode(), f"fsha-{path}"),
                ).lastrowid
                connection.execute(
                    "INSERT INTO test_execution_file_fp(test_execution_id, "
                    "fingerprint_id) VALUES (?, ?)",
                    (execution_id, fingerprint_id),
                )
        connection.commit()
    finally:
        connection.close()


def record_baseline(
    verifier: Verifier,
    repo: Path,
    *,
    summary: tuple[str, ...] = BASE_SUMMARY,
    env: Mapping[str, str] | None = None,
) -> str:
    write_summary(repo, summary)
    receipt = verifier.run_verified(
        repo,
        gate_id=GATE_ID,
        command=BASE_COMMAND,
        env=env,
        baseline=BaselineRun(role=BASELINE_ROLE, selection=SELECTION),
    )
    return receipt.receipt_id


def record_candidate(
    verifier: Verifier,
    repo: Path,
    base: str,
    *,
    summary: tuple[str, ...] = BASE_SUMMARY,
    env: Mapping[str, str] | None = None,
) -> str:
    write_summary(repo, summary)
    receipt = verifier.run_verified(
        repo,
        gate_id=GATE_ID,
        command=BASE_COMMAND,
        env=env,
        baseline=BaselineRun(
            role=CANDIDATE_ROLE, selection=SELECTION, base_sha=base
        ),
    )
    return receipt.receipt_id


@contextmanager
def replacement_worker(database_path: Path, state_dir: Path) -> Iterator[Verifier]:
    """A REPLACEMENT worker: a brand-new Database, EventStore and Verifier
    over the same durable state, holding nothing in memory from the run
    that recorded the evidence."""

    replacement = Database.open(database_path)
    try:
        yield Verifier(
            replacement,
            events=EventStore(replacement),
            state_dir=state_dir,
            now=lambda: NOW,
        )
    finally:
        replacement.close()


def test_baseline_evidence_records_base_identity_selection_signatures_counts(
    verifier: Verifier, baseline_repo: Path
) -> None:
    base = head_sha(baseline_repo)

    receipt_id = record_baseline(verifier, baseline_repo)

    evidence = verifier.baseline_evidence(receipt_id)
    assert evidence is not None
    receipt = verifier.get(receipt_id)
    # Exact base identity: the sha the run actually executed on, measured
    # by the runner itself rather than declared by the caller.
    assert evidence.base_sha == base == receipt.candidate_sha
    assert evidence.command == receipt.command
    assert evidence.selection == SELECTION
    # The environment fingerprint is the receipt's own, not a second one.
    assert evidence.dependency_hash == receipt.dependency_hash
    assert evidence.runner_fingerprint == receipt.runner_fingerprint
    # Raw counts, including the skips the attested ``test_counts`` does
    # not carry.
    assert evidence.counts == {"passed": 1, "failed": 1, "skipped": 1}
    # One signature per failure: the test id AND the assertion text.
    assert [signature.as_dict() for signature in evidence.failures] == [
        {
            "test_id": "tests/test_flaky.py::test_env",
            "path": "tests/test_flaky.py",
            "message": "AssertionError: assert 1 == 2",
        }
    ]
    assert evidence.reuse == "evidence_only"
    assert evidence.comparison is None


def test_a_replacement_worker_resolves_an_exact_match_to_counts_and_comparison(
    verifier: Verifier, baseline_repo: Path, database: Database, tmp_path: Path
) -> None:
    """The packet's first required test. Baseline evidence is recorded,
    the worker that recorded it is REPLACED by new objects over the same
    database, and an exact match on base sha, command, test selection,
    dependency hash and runner fingerprint returns the raw counts and the
    candidate comparison from the existing verification artifacts --
    nothing is re-run and no second store is consulted."""

    base = head_sha(baseline_repo)
    # The dependency/impact evidence that makes the baseline failure's
    # irrelevance to this candidate PROVEN rather than assumed: it
    # exercises its own module, not the one the candidate changes.
    write_impact_evidence(
        baseline_repo, {"tests/test_flaky.py::test_env": ("tests/test_flaky.py",)}
    )
    baseline_receipt = record_baseline(verifier, baseline_repo)
    # The candidate: a commit whose changes touch NOTHING the baseline
    # failure exercises, still carrying that same failure.
    (baseline_repo / "module.py").write_text("value = 2\n")
    git(baseline_repo, "add", "module.py")
    git(baseline_repo, "commit", "-qm", "candidate")
    candidate_receipt = record_candidate(verifier, baseline_repo, base)
    candidate_sha = head_sha(baseline_repo)
    database.close()

    with replacement_worker(tmp_path / "state.db", tmp_path / "state") as worker:
        result = worker.baseline_lookup(
            base_sha=base,
            command=BASE_COMMAND,
            selection=SELECTION,
            cwd=baseline_repo,
            candidate_sha=candidate_sha,
        )

    assert result["status"] == "baseline_match"
    assert result["baseline"]["receipt_id"] == baseline_receipt
    # The raw counts and the stored signatures, from the recorded artifact.
    assert result["baseline"]["counts"] == {"passed": 1, "failed": 1, "skipped": 1}
    assert result["baseline"]["failures"] == [
        {
            "test_id": "tests/test_flaky.py::test_env",
            "path": "tests/test_flaky.py",
            "message": "AssertionError: assert 1 == 2",
        }
    ]
    # The candidate comparison, computed from those stored signatures.
    assert result["candidate"]["receipt_id"] == candidate_receipt
    assert result["candidate"]["candidate_sha"] == candidate_sha
    assert result["candidate"]["comparison"]["new_failures"] == []
    assert result["candidate"]["comparison"]["resolved_failures"] == []
    assert result["candidate"]["comparison"]["unchanged_failures"] == [
        "tests/test_flaky.py::test_env"
    ]
    assert result["candidate"]["comparison"]["baseline_counts"] == {
        "passed": 1,
        "failed": 1,
        "skipped": 1,
    }
    assert result["candidate"]["comparison"]["candidate_counts"] == {
        "passed": 1,
        "failed": 1,
        "skipped": 1,
    }
    assert result["reuse"] == "reusable"
    assert result["reason"] == ""


def test_touched_behavior_refuses_reuse_and_names_the_reason(
    verifier: Verifier, baseline_repo: Path, database: Database, tmp_path: Path
) -> None:
    """The packet's second required test, case one: the candidate changes
    the very module the baseline failure exercises, so the failure may be
    the candidate's own -- it is investigated, never carried."""

    base = head_sha(baseline_repo)
    record_baseline(verifier, baseline_repo)
    (baseline_repo / "tests" / "test_flaky.py").write_text("# rewritten\n")
    git(baseline_repo, "add", "tests/test_flaky.py")
    git(baseline_repo, "commit", "-qm", "touch the failing module")
    candidate_receipt = record_candidate(verifier, baseline_repo, base)

    candidate_sha = head_sha(baseline_repo)
    recorded = verifier.baseline_evidence(candidate_receipt)
    assert recorded is not None
    assert recorded.changed_paths == ("tests/test_flaky.py",)
    assert recorded.reuse == "investigation_required"
    assert recorded.reason == "touched_behavior"
    database.close()

    with replacement_worker(tmp_path / "state.db", tmp_path / "state") as worker:
        result = worker.baseline_lookup(
            base_sha=base,
            command=BASE_COMMAND,
            selection=SELECTION,
            cwd=baseline_repo,
            candidate_sha=candidate_sha,
        )
    assert result["status"] == "baseline_match"
    assert result["reuse"] == "investigation_required"
    assert result["reason"] == "touched_behavior"
    assert "tests/test_flaky.py" in result["detail"]


# --- candidate identity, impact evidence, execution environment -----------
#
# INFRA-304, Sol correction ce7bed08. Each of these drives the production
# producer (``run_verified``) and the production consumer
# (``baseline_lookup``) over durable state a replaced worker re-reads.

SERVICE_SUMMARY = (
    "PASSED tests/test_ok.py::test_ok",
    "FAILED tests/test_service.py::test_behaviour - AssertionError: assert 1 == 2",
    "1 failed, 1 passed in 0.10s",
)


@pytest.fixture
def service_repo(repo: Path) -> Path:
    """A base commit with production code and the test that exercises it
    in separate files, whose names do NOT coincide as paths: the
    intersection ``src/service.py`` / ``tests/test_service.py`` is
    exactly what filename-only inference cannot see."""

    (repo / "src").mkdir()
    (repo / "tests").mkdir()
    (repo / "src" / "service.py").write_text("def behaviour():\n    return 1\n")
    (repo / "tests" / "test_service.py").write_text("# exercises src/service.py\n")
    (repo / "module.py").write_text("value = 1\n")
    git(repo, "add", "src/service.py", "tests/test_service.py", "module.py")
    git(repo, "commit", "-qm", "base")
    return repo


def newest_candidate_sha(database: Database) -> str:
    """The candidate sha of the NEWEST recorded candidate evidence
    document -- i.e. what a lookup that took "the newest candidate for
    this baseline" would have answered about."""

    row = database.execute(
        "SELECT json_extract(payload_json, '$.candidate_sha') AS sha FROM events "
        "WHERE event_type='verification_receipt.baseline_evidence' "
        "AND json_extract(payload_json, '$.role')='candidate' "
        "ORDER BY sequence DESC LIMIT 1"
    ).fetchone()
    return str(row["sha"])


def test_each_candidate_resolves_only_its_own_comparison(
    verifier: Verifier, baseline_repo: Path, database: Database, tmp_path: Path
) -> None:
    """Sol's first required test. Two candidates are recorded against ONE
    baseline with OPPOSITE reuse outcomes; the worker that recorded them
    is replaced; and a lookup for each exact candidate sha returns that
    candidate's own stored comparison -- regardless of which of them was
    journaled last. Naming no candidate at all returns the baseline
    evidence alone, never somebody's comparison."""

    base = head_sha(baseline_repo)
    write_impact_evidence(
        baseline_repo, {"tests/test_flaky.py::test_env": ("tests/test_flaky.py",)}
    )
    record_baseline(verifier, baseline_repo)

    # Candidate one changes a module the baseline failure does not
    # exercise: its comparison is reusable.
    (baseline_repo / "module.py").write_text("value = 2\n")
    git(baseline_repo, "add", "module.py")
    git(baseline_repo, "commit", "-qm", "candidate one")
    first_sha = head_sha(baseline_repo)
    first_receipt = record_candidate(verifier, baseline_repo, base)

    # Candidate two edits the failing test's own module: its comparison
    # refuses. It is journaled LAST, so it is what a newest-wins read
    # would hand back for either question.
    (baseline_repo / "tests" / "test_flaky.py").write_text("# rewritten\n")
    git(baseline_repo, "add", "tests/test_flaky.py")
    git(baseline_repo, "commit", "-qm", "candidate two")
    second_sha = head_sha(baseline_repo)
    second_receipt = record_candidate(verifier, baseline_repo, base)

    assert first_sha != second_sha
    assert first_receipt != second_receipt
    assert newest_candidate_sha(database) == second_sha
    database.close()

    with replacement_worker(tmp_path / "state.db", tmp_path / "state") as worker:
        query: dict[str, object] = {
            "base_sha": base,
            "command": BASE_COMMAND,
            "selection": SELECTION,
            "cwd": baseline_repo,
        }
        first = worker.baseline_lookup(**query, candidate_sha=first_sha)  # type: ignore[arg-type]
        second = worker.baseline_lookup(**query, candidate_sha=second_sha)  # type: ignore[arg-type]
        unnamed = worker.baseline_lookup(**query)  # type: ignore[arg-type]

    # The older candidate still answers about ITSELF, not about the
    # newest one recorded against the same baseline.
    assert first["candidate"]["candidate_sha"] == first_sha
    assert first["candidate"]["receipt_id"] == first_receipt
    assert first["reuse"] == "reusable"
    assert first["reason"] == ""

    assert second["candidate"]["candidate_sha"] == second_sha
    assert second["candidate"]["receipt_id"] == second_receipt
    assert second["reuse"] == "investigation_required"
    assert second["reason"] == "touched_behavior"

    # Two opposite verdicts over one baseline, each bound to its own sha.
    assert first["baseline"]["receipt_id"] == second["baseline"]["receipt_id"]

    # No candidate named: baseline evidence, and nothing that could be
    # mistaken for a verdict about the candidate under review.
    assert unnamed["status"] == "baseline_match"
    assert unnamed["candidate"] is None
    assert unnamed["reuse"] == "evidence_only"
    assert unnamed["reason"] == "no_candidate_comparison"
    assert unnamed["baseline"]["counts"] == {"passed": 1, "failed": 1, "skipped": 1}


def test_a_candidate_with_no_recorded_comparison_resolves_to_none(
    verifier: Verifier, baseline_repo: Path, database: Database, tmp_path: Path
) -> None:
    """The other half of binding the read to an identity: a candidate
    that recorded nothing against this baseline gets no comparison at
    all -- never the one another candidate recorded."""

    base = head_sha(baseline_repo)
    record_baseline(verifier, baseline_repo)
    git(baseline_repo, "commit", "--allow-empty", "-qm", "candidate")
    record_candidate(verifier, baseline_repo, base)
    database.close()

    with replacement_worker(tmp_path / "state.db", tmp_path / "state") as worker:
        result = worker.baseline_lookup(
            base_sha=base,
            command=BASE_COMMAND,
            selection=SELECTION,
            cwd=baseline_repo,
            candidate_sha="b" * 40,
        )

    assert result["status"] == "baseline_match"
    assert result["candidate"] is None
    assert result["reuse"] == "investigation_required"
    assert result["reason"] == "no_candidate_comparison"
    assert "b" * 40 in result["detail"]


@pytest.mark.parametrize("evidence", ["linked", "absent"])
def test_changing_exercised_production_behavior_refuses_reuse(
    verifier: Verifier,
    service_repo: Path,
    database: Database,
    tmp_path: Path,
    evidence: str,
) -> None:
    """Sol's second required test. The baseline failure is in
    ``tests/test_service.py``; the candidate changes the behavior that
    test exercises in ``src/service.py`` and edits no test at all.

    ``linked``: the dependency/impact evidence records that test as
    exercising ``src/service.py``, so reuse is refused as
    ``touched_behavior``. ``absent``: no dependency evidence exists for
    the failing test at all, so relevance is unproven -- NOT disproven --
    and reuse is refused as ``relevance_unproven``. Filename-only
    inference answered neither: ``src/service.py`` and
    ``tests/test_service.py`` are not equal, contain one another, or
    share a name."""

    base = head_sha(service_repo)
    if evidence == "linked":
        write_impact_evidence(
            service_repo,
            {"tests/test_service.py::test_behaviour": ("src/service.py",)},
        )
    record_baseline(verifier, service_repo, summary=SERVICE_SUMMARY)

    (service_repo / "src" / "service.py").write_text(
        "def behaviour():\n    return 2\n"
    )
    git(service_repo, "add", "src/service.py")
    git(service_repo, "commit", "-qm", "change the exercised behavior")
    candidate_sha = head_sha(service_repo)
    candidate_receipt = record_candidate(
        verifier, service_repo, base, summary=SERVICE_SUMMARY
    )

    expected = "touched_behavior" if evidence == "linked" else "relevance_unproven"
    recorded = verifier.baseline_evidence(candidate_receipt)
    assert recorded is not None
    # The test file itself was never touched -- only production code.
    assert recorded.changed_paths == ("src/service.py",)
    assert recorded.reuse == "investigation_required"
    assert recorded.reason == expected
    comparison = recorded.comparison or {}
    if evidence == "linked":
        assert comparison["touched_paths"] == ["src/service.py"]
        assert comparison["unproven_failures"] == []
        assert comparison["dependency_evidence"] == "present"
    else:
        assert comparison["touched_paths"] == []
        assert comparison["unproven_failures"] == [
            "tests/test_service.py::test_behaviour"
        ]
        assert comparison["dependency_evidence"] == "absent"
    database.close()

    with replacement_worker(tmp_path / "state.db", tmp_path / "state") as worker:
        result = worker.baseline_lookup(
            base_sha=base,
            command=BASE_COMMAND,
            selection=SELECTION,
            cwd=service_repo,
            candidate_sha=candidate_sha,
            case="tests/test_service.py::test_behaviour",
        )

    assert result["status"] == "baseline_match"
    assert result["reuse"] == "investigation_required"
    assert result["reason"] == expected
    # The pre-existing failure is never reported as carryable.
    assert result["case"]["status"] == "investigation_required"
    assert result["case"]["reason"] == expected


def test_a_different_execution_environment_refuses_reuse(
    verifier: Verifier, baseline_repo: Path, database: Database, tmp_path: Path
) -> None:
    """Sol's third required test. Otherwise identical baseline and
    candidate runs -- same base, same command, same selection, same
    lockfile, same runner -- executed under DIFFERENT relevant execution
    environment values. The candidate's recorded comparison refuses as
    ``changed_environment``, and so does a replacement worker's lookup
    measuring the candidate's environment. The refusal comes from the
    hashed values themselves; no caller ever labels an environment."""

    base = head_sha(baseline_repo)
    write_impact_evidence(
        baseline_repo, {"tests/test_flaky.py::test_env": ("tests/test_flaky.py",)}
    )
    baseline_env = {**os.environ, "HERMES_VERIFIER_PROFILE": "baseline"}
    candidate_env = {**os.environ, "HERMES_VERIFIER_PROFILE": "candidate"}

    baseline_receipt = record_baseline(verifier, baseline_repo, env=baseline_env)
    git(baseline_repo, "commit", "--allow-empty", "-qm", "candidate")
    candidate_sha = head_sha(baseline_repo)
    candidate_receipt = record_candidate(
        verifier, baseline_repo, base, env=candidate_env
    )

    recorded_baseline = verifier.baseline_evidence(baseline_receipt)
    recorded = verifier.baseline_evidence(candidate_receipt)
    assert recorded_baseline is not None
    assert recorded is not None
    # Everything the receipt itself binds is IDENTICAL: the refusal is
    # the execution environment and nothing else.
    assert recorded.dependency_hash == recorded_baseline.dependency_hash
    assert recorded.runner_fingerprint == recorded_baseline.runner_fingerprint
    assert recorded.command == recorded_baseline.command
    assert (
        recorded.environment_fingerprint
        != recorded_baseline.environment_fingerprint
    )
    assert recorded.reuse == "investigation_required"
    assert recorded.reason == "changed_environment"
    assert "environment_fingerprint" in recorded.detail
    database.close()

    with replacement_worker(tmp_path / "state.db", tmp_path / "state") as worker:
        query: dict[str, object] = {
            "base_sha": base,
            "command": BASE_COMMAND,
            "selection": SELECTION,
            "cwd": baseline_repo,
            "candidate_sha": candidate_sha,
        }
        # The replacement worker running in the CANDIDATE's environment:
        # the baseline it found was not measured here.
        under_candidate = worker.baseline_lookup(**query, env=candidate_env)  # type: ignore[arg-type]
        # And in the BASELINE's environment: the baseline matches, and
        # the candidate's own stored comparison still refuses.
        under_baseline = worker.baseline_lookup(**query, env=baseline_env)  # type: ignore[arg-type]

    assert under_candidate["status"] == "baseline_match"
    assert under_candidate["reuse"] == "investigation_required"
    assert under_candidate["reason"] == "changed_environment"
    assert under_candidate["mismatch_field"] == "environment_fingerprint"
    assert under_candidate["candidate"] is None

    assert under_baseline["reuse"] == "investigation_required"
    assert under_baseline["reason"] == "changed_environment"
    assert under_baseline["candidate"]["candidate_sha"] == candidate_sha


def test_a_changed_environment_refuses_reuse_and_names_the_reason(
    verifier: Verifier, baseline_repo: Path, database: Database, tmp_path: Path
) -> None:
    """Case two: the same base, command and selection, but a different
    locked dependency set. The baseline no longer describes the run, so
    it is neither reused by the recorded comparison nor resolvable by a
    replacement worker measuring the new environment."""

    base = head_sha(baseline_repo)
    record_baseline(verifier, baseline_repo)
    git(baseline_repo, "commit", "--allow-empty", "-qm", "candidate")
    # uv.lock is untracked in this fixture, so the dependency fingerprint
    # changes while the tree and the changed-path set do not.
    (baseline_repo / "uv.lock").write_text("version = 2\n")
    candidate_receipt = record_candidate(verifier, baseline_repo, base)

    recorded = verifier.baseline_evidence(candidate_receipt)
    assert recorded is not None
    assert recorded.changed_paths == ()
    assert recorded.reuse == "investigation_required"
    assert recorded.reason == "changed_environment"
    assert "dependency_hash" in recorded.detail
    database.close()

    with replacement_worker(tmp_path / "state.db", tmp_path / "state") as worker:
        result = worker.baseline_lookup(
            base_sha=base,
            command=BASE_COMMAND,
            selection=SELECTION,
            cwd=baseline_repo,
        )
    assert result["status"] == "no_matching_baseline"
    assert result["mismatch_field"] == "dependency_hash"
    assert result["reuse"] == "investigation_required"


def test_a_changed_failure_signature_refuses_reuse_and_names_the_reason(
    verifier: Verifier, baseline_repo: Path, database: Database, tmp_path: Path
) -> None:
    """Case three: the same test id still fails, but with a DIFFERENT
    assertion/error text. Same id is not the same failure."""

    base = head_sha(baseline_repo)
    record_baseline(verifier, baseline_repo)
    git(baseline_repo, "commit", "--allow-empty", "-qm", "candidate")
    record_candidate(verifier, baseline_repo, base, summary=CHANGED_SIGNATURE_SUMMARY)
    candidate_sha = head_sha(baseline_repo)
    database.close()

    with replacement_worker(tmp_path / "state.db", tmp_path / "state") as worker:
        result = worker.baseline_lookup(
            base_sha=base,
            command=BASE_COMMAND,
            selection=SELECTION,
            cwd=baseline_repo,
            candidate_sha=candidate_sha,
        )
    assert result["reuse"] == "investigation_required"
    assert result["reason"] == "changed_signature"
    assert "tests/test_flaky.py::test_env" in result["detail"]
    comparison = result["candidate"]["comparison"]
    assert comparison["changed_signatures"] == ["tests/test_flaky.py::test_env"]
    assert comparison["unchanged_failures"] == []


def test_a_new_failure_refuses_reuse_and_names_the_reason(
    verifier: Verifier, baseline_repo: Path, database: Database, tmp_path: Path
) -> None:
    """Case four: a failure the baseline does not carry. The candidate is
    investigated; the pre-existing failure beside it is not a licence."""

    base = head_sha(baseline_repo)
    record_baseline(verifier, baseline_repo)
    git(baseline_repo, "commit", "--allow-empty", "-qm", "candidate")
    record_candidate(verifier, baseline_repo, base, summary=NEW_FAILURE_SUMMARY)
    candidate_sha = head_sha(baseline_repo)
    database.close()

    with replacement_worker(tmp_path / "state.db", tmp_path / "state") as worker:
        result = worker.baseline_lookup(
            base_sha=base,
            command=BASE_COMMAND,
            selection=SELECTION,
            cwd=baseline_repo,
            candidate_sha=candidate_sha,
            case="tests/test_new.py::test_regressed",
        )
    assert result["reuse"] == "investigation_required"
    assert result["reason"] == "new_failure"
    assert "tests/test_new.py::test_regressed" in result["detail"]
    assert result["candidate"]["comparison"]["new_failures"] == [
        "tests/test_new.py::test_regressed"
    ]
    # The new failure is never reported as pre-existing.
    assert result["case"]["status"] == "investigation_required"
    assert result["case"]["reason"] == "new_failure"


def test_an_unexecuted_case_stays_unknown_rather_than_passing_or_pre_existing(
    verifier: Verifier, baseline_repo: Path, database: Database, tmp_path: Path
) -> None:
    """Case five: a case the baseline never ran. It is ``unknown`` --
    never ``passing`` and never ``pre_existing_failure`` -- while the
    cases the baseline DID execute read as exactly what it measured."""

    base = head_sha(baseline_repo)
    record_baseline(verifier, baseline_repo)
    git(baseline_repo, "commit", "--allow-empty", "-qm", "candidate")
    record_candidate(verifier, baseline_repo, base)
    candidate_sha = head_sha(baseline_repo)
    database.close()

    statuses = {}
    with replacement_worker(tmp_path / "state.db", tmp_path / "state") as worker:
        for case in (
            "tests/test_never_ran.py::test_absent",
            "tests/test_ok.py::test_ok",
            "tests/test_flaky.py::test_env",
        ):
            statuses[case] = worker.baseline_lookup(
                base_sha=base,
                command=BASE_COMMAND,
                selection=SELECTION,
                cwd=baseline_repo,
                candidate_sha=candidate_sha,
                case=case,
            )["case"]

    assert statuses["tests/test_never_ran.py::test_absent"]["status"] == "unknown"
    assert statuses["tests/test_ok.py::test_ok"]["status"] == "passing"
    assert (
        statuses["tests/test_flaky.py::test_env"]["status"] == "pre_existing_failure"
    )


@pytest.mark.parametrize(
    ("field", "overrides"),
    [
        ("base_sha", {"base_sha": "0" * 40}),
        ("command", {"command": OTHER_COMMAND}),
        ("selection", {"selection": ("tests", "-k", "smoke")}),
        ("dependency_hash", {"dependency_hash": "f" * 64}),
        ("runner_fingerprint", {"runner_fingerprint": "e" * 64}),
    ],
)
def test_a_mismatch_on_any_bound_field_reports_which_field_differed(
    verifier: Verifier,
    baseline_repo: Path,
    field: str,
    overrides: dict[str, object],
) -> None:
    """Reuse is exact or it is nothing: no nearest-neighbour baseline is
    ever returned, and the refusal names the field that differed."""

    base = head_sha(baseline_repo)
    record_baseline(verifier, baseline_repo)
    query: dict[str, object] = {
        "base_sha": base,
        "command": BASE_COMMAND,
        "selection": SELECTION,
        "cwd": baseline_repo,
    }
    query.update(overrides)

    result = verifier.baseline_lookup(**query)  # type: ignore[arg-type]

    assert result["status"] == "no_matching_baseline"
    assert result["mismatch_field"] == field
    assert result["reason"] == "no_matching_baseline"
    assert result["reuse"] == "investigation_required"
    assert result["baseline"] is None


def test_baseline_evidence_is_never_a_skip_or_xfail_list(
    verifier: Verifier, baseline_repo: Path
) -> None:
    """The output is evidence. Nothing recorded here is, or can be read
    as, a deselection argument for the next run."""

    receipt_id = record_baseline(verifier, baseline_repo)

    evidence = verifier.baseline_evidence(receipt_id)
    assert evidence is not None
    rendered = json.dumps(evidence.payload)
    assert "deselect" not in rendered
    assert "xfail" not in evidence.payload
    assert not {"skip", "skips", "skip_list", "xfail_list"} & set(evidence.payload)


def test_an_identical_rerun_records_no_second_evidence_event(
    verifier: Verifier, baseline_repo: Path, database: Database
) -> None:
    """An identical rerun resolves to the identical content-addressed
    receipt; its evidence is identical too, so nothing is journaled again
    and the durable repair watermark does not move for a replay."""

    first = record_baseline(verifier, baseline_repo)
    second = record_baseline(verifier, baseline_repo)

    assert first == second
    assert (
        int(
            database.scalar(
                "SELECT count(*) FROM events "
                "WHERE event_type='verification_receipt.baseline_evidence'"
            )
        )
        == 1
    )


def test_tampered_evidence_is_refused_rather_than_resolved(
    verifier: Verifier, baseline_repo: Path, database: Database
) -> None:
    """A hand-edited evidence payload was never signed by this runner's
    key, so it resolves to nothing at all -- exactly as a hand-inserted
    receipt row does."""

    base = head_sha(baseline_repo)
    record_baseline(verifier, baseline_repo)
    row = database.execute(
        "SELECT sequence, payload_json FROM events "
        "WHERE event_type='verification_receipt.baseline_evidence'"
    ).fetchone()
    document = json.loads(str(row["payload_json"]))
    document["counts"] = {"passed": 999}
    with database.transaction() as connection:
        connection.execute(
            "UPDATE events SET payload_json = ? WHERE sequence = ?",
            (json.dumps(document, sort_keys=True), int(row["sequence"])),
        )

    result = verifier.baseline_lookup(
        base_sha=base,
        command=BASE_COMMAND,
        selection=SELECTION,
        cwd=baseline_repo,
    )

    assert result["status"] == "no_matching_baseline"
    assert result["mismatch_field"] == "base_sha"


def unrelated_commit(checkout: Path) -> str:
    """A real, resolvable commit that is NOT an ancestor of HEAD."""

    completed = subprocess.run(
        ("git", "-C", str(checkout), "commit-tree", "HEAD^{tree}", "-m", "unrelated"),
        check=True,
        capture_output=True,
        text=True,
        env={
            "GIT_AUTHOR_NAME": "t",
            "GIT_AUTHOR_EMAIL": "t@example.invalid",
            "GIT_COMMITTER_NAME": "t",
            "GIT_COMMITTER_EMAIL": "t@example.invalid",
            "PATH": "/usr/bin:/bin:/opt/homebrew/bin:/usr/local/bin",
            "HOME": str(checkout),
        },
    )
    return completed.stdout.strip()


@pytest.mark.parametrize("base_kind", ["unresolvable", "not-an-ancestor"])
def test_a_candidate_with_an_unusable_declared_base_is_refused(
    verifier: Verifier, baseline_repo: Path, database: Database, base_kind: str
) -> None:
    """Fail closed BEFORE the command runs: an unresolvable or unrelated
    base would make the comparison meaningless, so no run happens and no
    receipt is recorded."""

    record_baseline(verifier, baseline_repo)
    before = receipt_count(database)
    if base_kind == "unresolvable":
        base, expected = "0" * 40, "does not resolve"
    else:
        base, expected = unrelated_commit(baseline_repo), "ancestor"

    with pytest.raises(ValueError, match=expected):
        verifier.run_verified(
            baseline_repo,
            gate_id=GATE_ID,
            command=BASE_COMMAND,
            baseline=BaselineRun(
                role=CANDIDATE_ROLE, selection=SELECTION, base_sha=base
            ),
        )

    assert receipt_count(database) == before
