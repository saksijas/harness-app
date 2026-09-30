"""INFRA-335: CLI tests for ``work-graph return-scope``.

Exercises ``hermes_orchestrator.cli._work_graph_return_scope`` end to end
through ``main(...)``, with ``_open_merge_flow`` monkeypatched to the
real production-shaped flow (built by
``tests.test_graph_same_scope._build_flow``) exactly like the existing
``ci-repair-escalate`` CLI tests do, and
``hermes_orchestrator.graph_same_scope._observe_with_git`` monkeypatched
in place of a real git checkout.

INFRA-343: ``return_same_scope_in`` composes its ``LeadAssignments`` and
``WorkClaims`` collaborators from the review service when the caller
passes none, so the REAL ``cli.py`` entry point is exercised end to end
here with no wrapper: the return publishes the Builder assignment and
opens the claim in the same transaction.
"""

from __future__ import annotations

import json
import types
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import dataclass
from io import StringIO
from pathlib import Path
from typing import Any

import pytest

import hermes_orchestrator.cli as cli_module
import hermes_orchestrator.graph_same_scope as graph_same_scope_module
from hermes_orchestrator.cli import main
from hermes_orchestrator.domain import IssueState
from tests.integration.test_fable_ready_acceptance import SHA_A
from tests.test_graph_same_scope import (
    EVIDENCE_SHA256,
    EVIDENCE_TEXT,
    ISSUE,
    PROJECT,
    SHA_B,
    _build_flow,
    _dump,
    _transfer_to_sol,
)

# --- minimal CLI harness (copied from tests/test_cli.py to avoid an
# import of that ~30k-line module) ------------------------------------


@dataclass(frozen=True)
class CliResult:
    exit_code: int
    stdout: str
    stderr: str

    @property
    def output(self) -> str:
        return self.stdout + self.stderr


def invoke(arguments: list[str]) -> CliResult:
    stdout = StringIO()
    stderr = StringIO()
    try:
        with redirect_stdout(stdout), redirect_stderr(stderr):
            exit_code = main(arguments)
    except SystemExit as error:
        exit_code = int(error.code)
    return CliResult(exit_code, stdout.getvalue(), stderr.getvalue())


def base_arguments(configured_repo: tuple[Path, Path]) -> list[str]:
    repo_root, state_dir = configured_repo
    return ["--repo-root", str(repo_root), "--state-dir", str(state_dir)]


# --- fixture wiring ------------------------------------------------------


def _namespace(built: Any) -> Any:
    return types.SimpleNamespace(
        reviews=built.flow.reviews,
        outbox=built.flow.outbox,
        database=built.flow.database,
    )


def _patch_flow(monkeypatch: pytest.MonkeyPatch, built: Any) -> None:
    monkeypatch.setattr(
        cli_module, "_open_merge_flow", lambda settings, runtime: _namespace(built)
    )


def _patch_observe(monkeypatch: pytest.MonkeyPatch, head: str, clean: bool) -> None:
    monkeypatch.setattr(
        graph_same_scope_module,
        "_observe_with_git",
        lambda _path: (head, clean),
    )


def _argv(
    configured_repo: tuple[Path, Path],
    built: Any,
    evidence_file: Path,
    *,
    writer_generation: int,
    idempotency_key: str,
    thread: str | None = None,
    generation: int | None = None,
    project: str = PROJECT,
    issue: str = ISSUE,
    node_id: str | None = None,
    review_id: str | None = None,
    lease_id: str | None = None,
    evidence_sha256: str = EVIDENCE_SHA256,
    required_tests: tuple[str, ...] = ("tests/test_fee_evidence.py::test_retained",),
    reason: str = "production-shape defect found by roadmap verification",
    correction: str = "add regression coverage for the fee-evidence drop",
) -> list[str]:
    argv = [
        *base_arguments(configured_repo),
        "work-graph",
        "return-scope",
        "--project",
        project,
        "--issue",
        issue,
        "--node-id",
        node_id or built.node_id,
        "--review-id",
        review_id or built.review_id,
        "--lease-id",
        lease_id or built.lease_id,
        "--writer-generation",
        str(writer_generation),
    ]
    argv += ["--thread", thread if thread is not None else built.thread_id]
    argv += [
        "--generation",
        str(generation if generation is not None else built.generation),
    ]
    argv += [
        "--evidence-file",
        str(evidence_file),
        "--evidence-sha256",
        evidence_sha256,
        "--reason",
        reason,
        "--correction",
        correction,
    ]
    for test in required_tests:
        argv += ["--required-test", test]
    argv += ["--idempotency-key", idempotency_key, "--json"]
    return argv


def _write_evidence(tmp_path: Path) -> Path:
    evidence_file = tmp_path / "evidence.txt"
    evidence_file.write_text(EVIDENCE_TEXT, encoding="utf-8")
    return evidence_file


# --- 7. happy path + replay -----------------------------------------------


def test_happy_path_then_replay(
    configured_repo: tuple[Path, Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    built = _build_flow(tmp_path)
    generation = _transfer_to_sol(built)
    _patch_flow(monkeypatch, built)
    _patch_observe(monkeypatch, SHA_A, True)
    evidence_file = _write_evidence(tmp_path)
    notified: list[Any] = []
    built.flow.outbox.subscribe(notified.append)

    argv = _argv(
        configured_repo,
        built,
        evidence_file,
        writer_generation=generation,
        idempotency_key="cli-return-1",
    )

    result = invoke(argv)
    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert payload["replayed"] is False
    correction_id = payload["correction_id"]

    review_state = built.flow.database.scalar(
        "SELECT state FROM reviews WHERE review_id = ?", (built.review_id,)
    )
    assert str(review_state) == "qa_rejected"
    assert built.flow.queue.get(ISSUE).state is IssueState.IN_DEVELOPMENT
    assert built.flow.linear.targets[-1][0:2] == (ISSUE, "In Development")
    pending_intents = int(
        built.flow.database.scalar(
            "SELECT count(*) FROM external_effects WHERE state = 'pending' "
            f"AND effect_id LIKE 'linear:{ISSUE}:qa-rejected:%'"
        )
    )
    assert pending_intents == 0
    lease_row = built.flow.database.execute(
        "SELECT writer_role FROM worktree_leases WHERE lease_id = ?",
        (built.lease_id,),
    ).fetchone()
    assert lease_row["writer_role"] == "builder"
    assert len(notified) == 1
    assert notified[0].correction_id == correction_id

    before = _dump(built.flow)
    replay = invoke(argv)
    assert replay.exit_code == 0, replay.output
    replay_payload = json.loads(replay.stdout)
    assert replay_payload["replayed"] is True
    assert replay_payload["correction_id"] == correction_id
    assert len(notified) == 1
    assert _dump(built.flow) == before


# --- 8. refusals through the CLI ------------------------------------------


def test_refuses_unknown_project(
    configured_repo: tuple[Path, Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    built = _build_flow(tmp_path)
    generation = _transfer_to_sol(built)
    _patch_flow(monkeypatch, built)
    _patch_observe(monkeypatch, SHA_A, True)
    evidence_file = _write_evidence(tmp_path)
    before = _dump(built.flow)

    argv = _argv(
        configured_repo,
        built,
        evidence_file,
        writer_generation=generation,
        idempotency_key="cli-unknown-project",
        project="does-not-exist",
    )
    result = invoke(argv)
    assert result.exit_code == 1
    assert "unknown project" in json.loads(result.stdout)["error"]
    assert _dump(built.flow) == before


def test_thread_without_generation_refused_by_cli(
    configured_repo: tuple[Path, Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    built = _build_flow(tmp_path)
    generation = _transfer_to_sol(built)
    _patch_flow(monkeypatch, built)
    _patch_observe(monkeypatch, SHA_A, True)
    evidence_file = _write_evidence(tmp_path)
    before = _dump(built.flow)

    argv = [
        *base_arguments(configured_repo),
        "work-graph",
        "return-scope",
        "--project",
        PROJECT,
        "--issue",
        ISSUE,
        "--node-id",
        built.node_id,
        "--review-id",
        built.review_id,
        "--lease-id",
        built.lease_id,
        "--writer-generation",
        str(generation),
        "--thread",
        built.thread_id,
        "--evidence-file",
        str(evidence_file),
        "--evidence-sha256",
        EVIDENCE_SHA256,
        "--reason",
        "some reason",
        "--correction",
        "some correction",
        "--required-test",
        "tests/test_fee_evidence.py::test_retained",
        "--idempotency-key",
        "cli-thread-no-gen",
        "--json",
    ]
    result = invoke(argv)
    assert result.exit_code == 2
    assert _dump(built.flow) == before


def test_missing_required_test_refused_by_cli(
    configured_repo: tuple[Path, Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    built = _build_flow(tmp_path)
    generation = _transfer_to_sol(built)
    _patch_flow(monkeypatch, built)
    _patch_observe(monkeypatch, SHA_A, True)
    evidence_file = _write_evidence(tmp_path)
    before = _dump(built.flow)

    argv = _argv(
        configured_repo,
        built,
        evidence_file,
        writer_generation=generation,
        idempotency_key="cli-no-required-test",
        required_tests=(),
    )
    result = invoke(argv)
    assert result.exit_code == 1
    assert "--required-test is required" in json.loads(result.stdout)["error"]
    assert _dump(built.flow) == before


def test_wrong_evidence_sha_refused_by_cli(
    configured_repo: tuple[Path, Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    built = _build_flow(tmp_path)
    generation = _transfer_to_sol(built)
    _patch_flow(monkeypatch, built)
    _patch_observe(monkeypatch, SHA_A, True)
    evidence_file = _write_evidence(tmp_path)
    before = _dump(built.flow)

    argv = _argv(
        configured_repo,
        built,
        evidence_file,
        writer_generation=generation,
        idempotency_key="cli-wrong-sha",
        evidence_sha256="0" * 64,
    )
    result = invoke(argv)
    assert result.exit_code == 1
    assert "does not match" in json.loads(result.stdout)["error"]
    assert _dump(built.flow) == before


def test_nonexistent_evidence_file_refused_by_cli(
    configured_repo: tuple[Path, Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    built = _build_flow(tmp_path)
    generation = _transfer_to_sol(built)
    _patch_flow(monkeypatch, built)
    _patch_observe(monkeypatch, SHA_A, True)
    before = _dump(built.flow)

    argv = _argv(
        configured_repo,
        built,
        tmp_path / "no-such-evidence.txt",
        writer_generation=generation,
        idempotency_key="cli-missing-evidence-file",
    )
    result = invoke(argv)
    assert result.exit_code == 1
    assert "could not read --evidence-file" in json.loads(result.stdout)["error"]
    assert _dump(built.flow) == before


def test_dirty_tree_refused_by_cli(
    configured_repo: tuple[Path, Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    built = _build_flow(tmp_path)
    generation = _transfer_to_sol(built)
    _patch_flow(monkeypatch, built)
    _patch_observe(monkeypatch, SHA_A, False)
    evidence_file = _write_evidence(tmp_path)
    before = _dump(built.flow)

    argv = _argv(
        configured_repo,
        built,
        evidence_file,
        writer_generation=generation,
        idempotency_key="cli-dirty-tree",
    )
    result = invoke(argv)
    assert result.exit_code == 1
    assert "not clean" in json.loads(result.stdout)["error"]
    assert _dump(built.flow) == before


def test_head_mismatch_refused_by_cli(
    configured_repo: tuple[Path, Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    built = _build_flow(tmp_path)
    generation = _transfer_to_sol(built)
    _patch_flow(monkeypatch, built)
    _patch_observe(monkeypatch, SHA_B, True)
    evidence_file = _write_evidence(tmp_path)
    before = _dump(built.flow)

    argv = _argv(
        configured_repo,
        built,
        evidence_file,
        writer_generation=generation,
        idempotency_key="cli-head-mismatch",
    )
    result = invoke(argv)
    assert result.exit_code == 1
    assert "not the reviewed" in json.loads(result.stdout)["error"]
    assert _dump(built.flow) == before


# --- 9. argparse -----------------------------------------------------------


def test_argparse_requires_thread_and_generation(
    configured_repo: tuple[Path, Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    built = _build_flow(tmp_path)
    generation = _transfer_to_sol(built)
    _patch_flow(monkeypatch, built)
    _patch_observe(monkeypatch, SHA_A, True)
    evidence_file = _write_evidence(tmp_path)
    before = _dump(built.flow)

    argv = [
        *base_arguments(configured_repo),
        "work-graph",
        "return-scope",
        "--project",
        PROJECT,
        "--issue",
        ISSUE,
        "--node-id",
        built.node_id,
        "--review-id",
        built.review_id,
        "--lease-id",
        built.lease_id,
        "--writer-generation",
        str(generation),
        "--evidence-file",
        str(evidence_file),
        "--evidence-sha256",
        EVIDENCE_SHA256,
        "--reason",
        "some reason",
        "--correction",
        "some correction",
        "--required-test",
        "tests/test_fee_evidence.py::test_retained",
        "--idempotency-key",
        "cli-argparse-missing",
        "--json",
    ]
    result = invoke(argv)
    assert result.exit_code == 2
    assert _dump(built.flow) == before


def test_argparse_rejects_an_operator_decision_flag(
    configured_repo: tuple[Path, Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    built = _build_flow(tmp_path)
    generation = _transfer_to_sol(built)
    _patch_flow(monkeypatch, built)
    _patch_observe(monkeypatch, SHA_A, True)
    evidence_file = _write_evidence(tmp_path)
    before = _dump(built.flow)

    argv = [
        *base_arguments(configured_repo),
        "work-graph",
        "return-scope",
        "--project",
        PROJECT,
        "--issue",
        ISSUE,
        "--node-id",
        built.node_id,
        "--review-id",
        built.review_id,
        "--lease-id",
        built.lease_id,
        "--writer-generation",
        str(generation),
        "--thread",
        built.thread_id,
        "--generation",
        str(built.generation),
        "--operator-decision",
        "some-decision",
        "--evidence-file",
        str(evidence_file),
        "--evidence-sha256",
        EVIDENCE_SHA256,
        "--reason",
        "some reason",
        "--correction",
        "some correction",
        "--required-test",
        "tests/test_fee_evidence.py::test_retained",
        "--idempotency-key",
        "cli-argparse-mutex",
        "--json",
    ]
    result = invoke(argv)
    assert result.exit_code == 2
    assert _dump(built.flow) == before
