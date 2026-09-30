"""Verify the native-agent baseline library (INFRA-305).

Covers manifest load/validate/digest, read-only configuration
fingerprint capture against a real migrated ``Database`` (the same
fixture style as ``tests/test_role_packages.py`` and
``tests/test_attribution_source.py``), and the append-only JSONL trial
ledger's matched-pair lookup and insufficient-evidence rule.
"""

from __future__ import annotations

import dataclasses
import json
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
import yaml

from hermes_orchestrator.baseline import (
    BaselineManifest,
    ComparisonRule,
    ConfigurationFingerprint,
    DuplicateRepeatSlot,
    FingerprintImportRejected,
    FingerprintRegistry,
    FixtureContextConflict,
    RegisteredFingerprint,
    TaskFixture,
    TrialBudget,
    TrialLedger,
    TrialRecord,
    capture_fingerprint,
    capture_provenance,
    comparison_key,
    fingerprint_digest,
    held_out_digest,
    load_manifest,
    manifest_digest,
    task_fixture_digest,
    validate_manifest,
)
from hermes_orchestrator.db import Database

_REPO_ROOT = Path(__file__).resolve().parent.parent
_EXAMPLE_MANIFEST_PATH = _REPO_ROOT / "config" / "baseline.example.yaml"
_ALLOWED_REPOSITORIES = frozenset({"Jo-Solutions-Engineering/harness"})
_HEX_SHA = "a" * 40


@pytest.fixture
def database(tmp_path: Path) -> Iterator[Database]:
    value = Database.open(tmp_path / "state.db")
    try:
        yield value
    finally:
        value.close()


def _make_task(**overrides: object) -> TaskFixture:
    fields: dict[str, object] = {
        "task_id": "task-1",
        "title": "A resettable task",
        "repository": "Jo-Solutions-Engineering/harness",
        "start_commit": _HEX_SHA,
        "environment": {"PYTHON_VERSION": "3.13"},
        "dependency_lock": "pyproject.toml",
        "acceptance": ("uv run pytest -q",),
        "reset_procedure": ("git checkout " + _HEX_SHA, "git clean -fd"),
        "known_nondeterminism": ("host memory pressure",),
        "difficulty": "small",
        "split": "development",
        "source_issue": "INFRA-305",
        "capability_notes": (),
    }
    fields.update(overrides)
    return TaskFixture(**fields)  # type: ignore[arg-type]


def _make_manifest(
    tasks: tuple[TaskFixture, ...], *, split_frozen_at: str | None = None
) -> BaselineManifest:
    return BaselineManifest(
        name="test-manifest",
        created_at="2026-09-13T00:00:00+00:00",
        split_frozen_at=split_frozen_at,
        budget=TrialBudget(
            max_wall_seconds=3600, max_total_tokens=100_000, max_human_interventions=1
        ),
        tasks=tasks,
        insufficient_evidence_rule="20 completions or 14 days, else insufficient.",
    )


class TestExampleManifest:
    def test_loads_and_validates(self) -> None:
        manifest = load_manifest(_EXAMPLE_MANIFEST_PATH)
        reasons = validate_manifest(
            manifest, allowed_repositories=_ALLOWED_REPOSITORIES
        )
        assert reasons == ()
        assert len(manifest.tasks) == 3
        assert manifest.split_frozen_at is None
        splits = {task.split for task in manifest.tasks}
        assert splits == {"development", "held_out"}

    def test_digest_stable_across_reload(self) -> None:
        first = load_manifest(_EXAMPLE_MANIFEST_PATH)
        second = load_manifest(_EXAMPLE_MANIFEST_PATH)
        assert manifest_digest(first) == manifest_digest(second)
        assert held_out_digest(first) == held_out_digest(second)

    def test_held_out_digest_changes_only_for_held_out_edits(self) -> None:
        manifest = load_manifest(_EXAMPLE_MANIFEST_PATH)
        baseline_held_out = held_out_digest(manifest)
        baseline_manifest = manifest_digest(manifest)

        dev_tasks = [t for t in manifest.tasks if t.split == "development"]
        held_out_tasks = [t for t in manifest.tasks if t.split == "held_out"]

        edited_dev_task = dataclasses.replace(dev_tasks[0], title="edited title")
        with_dev_edit = _make_manifest(
            tuple([edited_dev_task, dev_tasks[1], *held_out_tasks]),
            split_frozen_at=manifest.split_frozen_at,
        )
        assert held_out_digest(with_dev_edit) == baseline_held_out
        assert manifest_digest(with_dev_edit) != baseline_manifest

        edited_held_out_task = dataclasses.replace(
            held_out_tasks[0], title="edited held-out title"
        )
        with_held_out_edit = _make_manifest(
            tuple([*dev_tasks, edited_held_out_task]),
            split_frozen_at=manifest.split_frozen_at,
        )
        assert held_out_digest(with_held_out_edit) != baseline_held_out
        assert manifest_digest(with_held_out_edit) != baseline_manifest


class TestValidateManifestRefusals:
    def test_duplicate_task_id(self) -> None:
        manifest = _make_manifest(
            (_make_task(task_id="dup"), _make_task(task_id="dup"))
        )
        reasons = validate_manifest(manifest)
        assert any("duplicate task_id" in reason for reason in reasons)

    def test_missing_acceptance(self) -> None:
        manifest = _make_manifest((_make_task(acceptance=()),))
        reasons = validate_manifest(manifest)
        assert any("no acceptance commands" in reason for reason in reasons)

    def test_missing_reset_procedure(self) -> None:
        manifest = _make_manifest((_make_task(reset_procedure=()),))
        reasons = validate_manifest(manifest)
        assert any("no reset_procedure steps" in reason for reason in reasons)

    def test_bad_start_commit(self) -> None:
        manifest = _make_manifest((_make_task(start_commit="not-hex"),))
        reasons = validate_manifest(manifest)
        assert any("40 lowercase hex" in reason for reason in reasons)

    def test_bad_start_commit_wrong_length(self) -> None:
        manifest = _make_manifest((_make_task(start_commit="a" * 39),))
        reasons = validate_manifest(manifest)
        assert any("40 lowercase hex" in reason for reason in reasons)

    def test_bad_difficulty(self) -> None:
        manifest = _make_manifest((_make_task(difficulty="huge"),))
        reasons = validate_manifest(manifest)
        assert any("invalid difficulty" in reason for reason in reasons)

    def test_bad_split(self) -> None:
        manifest = _make_manifest((_make_task(split="bogus"),))
        reasons = validate_manifest(manifest)
        assert any("invalid split" in reason for reason in reasons)

    def test_frozen_manifest_missing_a_split(self) -> None:
        manifest = _make_manifest(
            (_make_task(split="development"),),
            split_frozen_at="2026-09-13T00:00:00+00:00",
        )
        reasons = validate_manifest(manifest)
        assert any("has no tasks in split" in reason for reason in reasons)

    def test_unfrozen_manifest_missing_a_split_is_fine(self) -> None:
        manifest = _make_manifest((_make_task(split="development"),))
        reasons = validate_manifest(manifest)
        assert reasons == ()

    def test_disallowed_repository(self) -> None:
        manifest = _make_manifest((_make_task(repository="someone/else"),))
        reasons = validate_manifest(
            manifest, allowed_repositories=_ALLOWED_REPOSITORIES
        )
        assert any("not in the allowed repository set" in reason for reason in reasons)

    def test_disallowed_repository_skipped_when_not_passed(self) -> None:
        manifest = _make_manifest((_make_task(repository="someone/else"),))
        reasons = validate_manifest(manifest)
        assert reasons == ()

    def test_valid_manifest_has_no_reasons(self) -> None:
        manifest = _make_manifest((_make_task(),))
        assert validate_manifest(manifest) == ()


def _seed_active_runtime(database: Database, *, git_sha: str) -> None:
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO runtime_activations("
            "activation_id, schema_version, generation, binary_path, "
            "checkout_root, git_sha, database_schema, state, reason, "
            "activated_at, updated_at) VALUES "
            "('act-1', 1, 1, '/bin/hermes', '/checkout', ?, ?, 'active', "
            "NULL, 't0', 't0')",
            (git_sha, database.schema_version()),
        )


def _seed_role_package_snapshot(
    database: Database, *, content_hash: str, package_id: str
) -> None:
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO role_package_snapshots("
            "content_hash, package_id, role, canonical_json, created_at"
            ") VALUES (?, ?, 'harness', '{}', 't0')",
            (content_hash, package_id),
        )


def _write_config(repo_root: Path, name: str, document: dict[str, object]) -> None:
    config_dir = repo_root / "config"
    config_dir.mkdir(parents=True, exist_ok=True)
    (config_dir / name).write_text(yaml.safe_dump(document), encoding="utf-8")


def _three_task_manifest(*, held_out_task: str | None) -> BaselineManifest:
    """Three same-id tasks (``task-1``..``task-3``); ``held_out_task``
    names the one relabelled ``held_out`` (``None`` -> all development).
    Used to build two manifests that differ only in a split label, the
    exact shape Sol review c2d3c500 (reviewed commit 689588e) found could
    launder development-only evidence as held-out."""

    tasks = tuple(
        _make_task(
            task_id=f"task-{i}",
            split="held_out" if f"task-{i}" == held_out_task else "development",
        )
        for i in range(1, 4)
    )
    return _make_manifest(tasks)


def _capture(
    database: Database, tmp_path: Path, manifest: BaselineManifest
) -> ConfigurationFingerprint:
    repo_root = tmp_path / "repo"
    _write_config(repo_root, "policies.yaml", {"mode": "observe"})
    _write_config(repo_root, "model-tiers.yaml", {"tiers": {}})
    return capture_fingerprint(
        database, repo_root, manifest, native_agent={"model": "sonnet"}
    )


def _capture_and_register(
    database: Database, tmp_path: Path, manifest: BaselineManifest
) -> tuple[ConfigurationFingerprint, FingerprintRegistry]:
    fingerprint = _capture(database, tmp_path, manifest)
    registry = FingerprintRegistry(tmp_path / "fingerprints.jsonl")
    registry.register(fingerprint)
    return fingerprint, registry


def _fingerprint_document(
    fingerprint: ConfigurationFingerprint,
    *,
    digest: str | None = None,
) -> dict[str, object]:
    """The full fingerprint document ``baseline-fingerprint --json``
    prints for ``fingerprint`` (Sol review 19c37b81, reviewed commit
    455e52c): the comparison-key fields plus ``provenance`` and,
    optionally, a stated ``digest`` -- exactly the shape
    ``FingerprintRegistry.import_fingerprint`` accepts. Built here from
    :func:`comparison_key`/:func:`capture_provenance` directly (the same
    fields ``cli._baseline_fingerprint_payload`` reports) rather than
    importing the CLI module, since this is a pure-library test file."""

    payload: dict[str, object] = dict(comparison_key(fingerprint))
    if digest is not None:
        payload["digest"] = digest
    payload["provenance"] = dict(capture_provenance(fingerprint))
    return payload


class TestCaptureFingerprint:
    def _manifest(self) -> BaselineManifest:
        return _make_manifest((_make_task(),))

    def _native_agent(self) -> dict[str, object]:
        return {"model": "sonnet", "effort": "medium", "tool_access": ["bash", "edit"]}

    def test_captures_present_deterministic_digests(
        self, database: Database, tmp_path: Path
    ) -> None:
        repo_root = tmp_path / "repo"
        _write_config(repo_root, "policies.yaml", {"mode": "observe"})
        _write_config(repo_root, "model-tiers.yaml", {"tiers": {"sonnet": {}}})
        _seed_active_runtime(database, git_sha=_HEX_SHA)
        _seed_role_package_snapshot(database, content_hash="h1", package_id="p1")

        fixed_now = lambda: datetime(2026, 9, 13, tzinfo=UTC)  # noqa: E731

        fp1 = capture_fingerprint(
            database,
            repo_root,
            self._manifest(),
            native_agent=self._native_agent(),
            now=fixed_now,
        )
        fp2 = capture_fingerprint(
            database,
            repo_root,
            self._manifest(),
            native_agent=self._native_agent(),
            now=fixed_now,
        )

        assert isinstance(fp1, ConfigurationFingerprint)
        assert fp1.runtime_git_sha == _HEX_SHA
        assert fp1.role_packages == (("p1", "h1"),)
        assert fp1.policy_hash is not None
        assert fp1.model_tiers_digest is not None
        assert "config/policies.yaml" in fp1.harness_config_digests
        assert "config/model-tiers.yaml" in fp1.harness_config_digests
        assert fingerprint_digest(fp1) == fingerprint_digest(fp2)

    def test_no_active_runtime_row_is_none(
        self, database: Database, tmp_path: Path
    ) -> None:
        repo_root = tmp_path / "repo"
        _write_config(repo_root, "policies.yaml", {"mode": "observe"})
        _write_config(repo_root, "model-tiers.yaml", {"tiers": {}})

        fp = capture_fingerprint(
            database,
            repo_root,
            self._manifest(),
            native_agent=self._native_agent(),
        )
        assert fp.runtime_git_sha is None
        assert fp.role_packages == ()

    def test_fingerprint_changes_when_config_file_changes(
        self, database: Database, tmp_path: Path
    ) -> None:
        repo_root = tmp_path / "repo"
        _write_config(repo_root, "policies.yaml", {"mode": "observe"})
        _write_config(repo_root, "model-tiers.yaml", {"tiers": {"sonnet": {}}})
        _seed_active_runtime(database, git_sha=_HEX_SHA)

        fixed_now = lambda: datetime(2026, 9, 13, tzinfo=UTC)  # noqa: E731
        fp_before = capture_fingerprint(
            database,
            repo_root,
            self._manifest(),
            native_agent=self._native_agent(),
            now=fixed_now,
        )

        _write_config(repo_root, "policies.yaml", {"mode": "active"})
        fp_after = capture_fingerprint(
            database,
            repo_root,
            self._manifest(),
            native_agent=self._native_agent(),
            now=fixed_now,
        )

        assert fingerprint_digest(fp_before) != fingerprint_digest(fp_after)
        assert (
            fp_before.harness_config_digests["config/policies.yaml"]
            != fp_after.harness_config_digests["config/policies.yaml"]
        )
        assert fp_before.policy_hash != fp_after.policy_hash
        # The unrelated file's digest is untouched.
        assert (
            fp_before.harness_config_digests["config/model-tiers.yaml"]
            == fp_after.harness_config_digests["config/model-tiers.yaml"]
        )


class TestComparisonIdentity:
    """ffeb367f C01: ``captured_at`` is provenance, not part of the
    comparison key, and the shared ``TrialBudget`` is bound into the
    comparison key -- see ``comparison_key``/``capture_provenance`` and
    the corrected ``fingerprint_digest``."""

    def _manifest(self, budget: TrialBudget | None = None) -> BaselineManifest:
        manifest = _make_manifest((_make_task(),))
        if budget is not None:
            manifest = dataclasses.replace(manifest, budget=budget)
        return manifest

    def _native_agent(self) -> dict[str, object]:
        return {"model": "sonnet"}

    def test_independent_captures_at_different_times_match(
        self, database: Database, tmp_path: Path
    ) -> None:
        repo_root = tmp_path / "repo"
        _write_config(repo_root, "policies.yaml", {"mode": "observe"})
        _write_config(repo_root, "model-tiers.yaml", {"tiers": {}})
        manifest = self._manifest()

        fp1 = capture_fingerprint(
            database,
            repo_root,
            manifest,
            native_agent=self._native_agent(),
            now=lambda: datetime(2026, 1, 1, tzinfo=UTC),
        )
        fp2 = capture_fingerprint(
            database,
            repo_root,
            manifest,
            native_agent=self._native_agent(),
            now=lambda: datetime(2026, 6, 1, tzinfo=UTC),
        )

        assert fp1.captured_at != fp2.captured_at
        assert fingerprint_digest(fp1) == fingerprint_digest(fp2)
        assert (
            capture_provenance(fp1)["captured_at"]
            != capture_provenance(fp2)["captured_at"]
        )

    @pytest.mark.parametrize(
        "overrides",
        [
            {"max_wall_seconds": 1},
            {"max_total_tokens": 1},
            {"max_human_interventions": 5},
        ],
    )
    def test_budget_change_invalidates_matching(
        self, database: Database, tmp_path: Path, overrides: dict[str, int]
    ) -> None:
        repo_root = tmp_path / "repo"
        _write_config(repo_root, "policies.yaml", {"mode": "observe"})
        _write_config(repo_root, "model-tiers.yaml", {"tiers": {}})
        base_budget = TrialBudget(
            max_wall_seconds=3600, max_total_tokens=100_000, max_human_interventions=1
        )
        changed_budget = dataclasses.replace(base_budget, **overrides)
        fixed_now = lambda: datetime(2026, 1, 1, tzinfo=UTC)  # noqa: E731

        fp_before = capture_fingerprint(
            database,
            repo_root,
            self._manifest(base_budget),
            native_agent=self._native_agent(),
            now=fixed_now,
        )
        fp_after = capture_fingerprint(
            database,
            repo_root,
            self._manifest(changed_budget),
            native_agent=self._native_agent(),
            now=fixed_now,
        )

        assert fp_before.budget != fp_after.budget
        assert fingerprint_digest(fp_before) != fingerprint_digest(fp_after)

    def test_comparison_key_excludes_captured_at_includes_budget(
        self, database: Database, tmp_path: Path
    ) -> None:
        repo_root = tmp_path / "repo"
        fp = capture_fingerprint(
            database,
            repo_root,
            self._manifest(),
            native_agent=self._native_agent(),
        )
        key = comparison_key(fp)
        assert "captured_at" not in key
        assert key["budget"] == {
            "max_wall_seconds": 3600,
            "max_total_tokens": 100_000,
            "max_human_interventions": 1,
        }


def _record(
    *,
    trial_id: str,
    task_id: str = "task-1",
    arm: str = "native",
    fingerprint_digest: str = "fp-1",
    started_at: str,
    ended_at: str | None = None,
    outcome: str = "completed",
    total_tokens: int | None = 1000,
    wall_seconds: float | None = 60.0,
    capability_mismatch: tuple[str, ...] = (),
    repeat: int = 0,
    task_fixture_digest: str | None = None,
) -> TrialRecord:
    return TrialRecord(
        trial_id=trial_id,
        task_id=task_id,
        arm=arm,  # type: ignore[arg-type]
        fingerprint_digest=fingerprint_digest,
        started_at=started_at,
        ended_at=ended_at,
        outcome=outcome,  # type: ignore[arg-type]
        human_interventions=0,
        total_tokens=total_tokens,
        wall_seconds=wall_seconds,
        notes=(),
        capability_mismatch=capability_mismatch,
        repeat=repeat,
        task_fixture_digest=task_fixture_digest,
    )


class TestTrialLedger:
    def test_append_and_records_round_trip(self, tmp_path: Path) -> None:
        """ffeb367f C02: ``append`` now assigns a 1-based ``repeat``
        ordinal when the caller omits it, so compare against the record
        it actually returns/stores, not the caller's pre-append value."""
        ledger = TrialLedger(tmp_path / "ledger.jsonl")
        record = _record(trial_id="t1", started_at="2026-01-01T00:00:00+00:00")
        stored = ledger.append(record)
        assert stored.repeat == 1
        records = ledger.records()
        assert records == (stored,)

    def test_records_empty_when_no_file(self, tmp_path: Path) -> None:
        ledger = TrialLedger(tmp_path / "missing.jsonl")
        assert ledger.records() == ()

    def test_matched_pairs(self, tmp_path: Path) -> None:
        """ffeb367f C02: ``matched_pairs`` now returns ``MatchedPair``
        objects (with a ``repeat`` ordinal and ``classification``), and
        ``unmatched`` reports the leftover attempt instead of it simply
        being excluded."""
        ledger = TrialLedger(tmp_path / "ledger.jsonl")
        native = ledger.append(
            _record(
                trial_id="n1",
                arm="native",
                task_id="task-1",
                fingerprint_digest="fp-1",
                started_at="2026-01-01T00:00:00+00:00",
            )
        )
        harness = ledger.append(
            _record(
                trial_id="h1",
                arm="harness",
                task_id="task-1",
                fingerprint_digest="fp-1",
                started_at="2026-01-01T01:00:00+00:00",
            )
        )
        unmatched_record = ledger.append(
            _record(
                trial_id="n2",
                arm="native",
                task_id="task-2",
                fingerprint_digest="fp-2",
                started_at="2026-01-01T02:00:00+00:00",
            )
        )

        pairs = ledger.matched_pairs()
        assert len(pairs) == 1
        pair = pairs[0]
        assert pair.task_id == "task-1"
        assert pair.fingerprint_digest == "fp-1"
        assert pair.repeat == 1
        assert pair.native == native
        assert pair.harness == harness
        assert pair.classification == "controlled"
        assert pair.reasons == ()

        unmatched = ledger.unmatched()
        assert len(unmatched) == 1
        assert unmatched[0].record == unmatched_record
        assert "harness" in unmatched[0].reason

    def test_two_repeats_per_arm_produce_two_controlled_pairs(
        self, tmp_path: Path
    ) -> None:
        """ffeb367f C02: repeats no longer overwrite each other, and a
        failed repeat with known costs is still a controlled pair."""
        ledger = TrialLedger(tmp_path / "ledger.jsonl")
        ledger.append(
            _record(
                trial_id="n1",
                arm="native",
                outcome="completed",
                started_at="2026-01-01T00:00:00+00:00",
            )
        )
        ledger.append(
            _record(
                trial_id="h1",
                arm="harness",
                outcome="completed",
                started_at="2026-01-01T01:00:00+00:00",
            )
        )
        ledger.append(
            _record(
                trial_id="n2",
                arm="native",
                outcome="failed",
                started_at="2026-01-01T02:00:00+00:00",
            )
        )
        ledger.append(
            _record(
                trial_id="h2",
                arm="harness",
                outcome="failed",
                started_at="2026-01-01T03:00:00+00:00",
            )
        )

        pairs = ledger.matched_pairs()
        assert [pair.repeat for pair in pairs] == [1, 2]
        assert all(pair.classification == "controlled" for pair in pairs)
        failed_pair = pairs[1]
        assert failed_pair.native.outcome == "failed"
        assert failed_pair.native.total_tokens == 1000
        assert failed_pair.native.wall_seconds == 60.0
        assert ledger.unmatched() == ()

    def test_unequal_repeat_counts_retain_unmatched(self, tmp_path: Path) -> None:
        """ffeb367f C02: an extra native repeat with no harness
        counterpart is retained by ``unmatched``, not dropped, and it
        never replaces the prior matched repeat."""
        ledger = TrialLedger(tmp_path / "ledger.jsonl")
        ledger.append(_record(trial_id="n1", arm="native", started_at="t0"))
        ledger.append(_record(trial_id="h1", arm="harness", started_at="t1"))
        extra = ledger.append(_record(trial_id="n2", arm="native", started_at="t2"))

        pairs = ledger.matched_pairs()
        assert len(pairs) == 1
        assert pairs[0].repeat == 1

        unmatched = ledger.unmatched()
        assert len(unmatched) == 1
        assert unmatched[0].record == extra
        assert unmatched[0].record.repeat == 2

    def test_capability_mismatch_pair_is_classified_not_controlled(
        self, tmp_path: Path
    ) -> None:
        """ffeb367f C02: a capability-mismatched arm is qualified rather
        than paired as an ordinary controlled comparison."""
        ledger = TrialLedger(tmp_path / "ledger.jsonl")
        ledger.append(
            _record(
                trial_id="n1",
                arm="native",
                started_at="t0",
                capability_mismatch=("no sandboxed filesystem",),
            )
        )
        ledger.append(_record(trial_id="h1", arm="harness", started_at="t1"))

        pairs = ledger.matched_pairs()
        assert len(pairs) == 1
        assert pairs[0].classification == "capability_mismatch"
        assert any(
            "no sandboxed filesystem" in reason for reason in pairs[0].reasons
        )

    def test_incomplete_pair_when_outcome_running(self, tmp_path: Path) -> None:
        """ffeb367f C02: a still-running side makes the pair
        ``incomplete``, not a controlled comparison."""
        ledger = TrialLedger(tmp_path / "ledger.jsonl")
        ledger.append(
            _record(
                trial_id="n1",
                arm="native",
                started_at="t0",
                outcome="running",
                total_tokens=None,
                wall_seconds=None,
            )
        )
        ledger.append(_record(trial_id="h1", arm="harness", started_at="t1"))

        pairs = ledger.matched_pairs()
        assert pairs[0].classification == "incomplete"
        assert any("running" in reason for reason in pairs[0].reasons)

    def test_incomplete_pair_when_costs_unknown(self, tmp_path: Path) -> None:
        """ffeb367f C02: a final outcome with unknown cost fields is
        ``incomplete``, not ``controlled`` -- costs are unknown."""
        ledger = TrialLedger(tmp_path / "ledger.jsonl")
        ledger.append(
            _record(
                trial_id="n1",
                arm="native",
                started_at="t0",
                outcome="completed",
                total_tokens=None,
            )
        )
        ledger.append(_record(trial_id="h1", arm="harness", started_at="t1"))

        pairs = ledger.matched_pairs()
        assert pairs[0].classification == "incomplete"
        assert any("total_tokens" in reason for reason in pairs[0].reasons)

    def test_summary_by_split_and_difficulty(self, tmp_path: Path) -> None:
        manifest = _make_manifest(
            (
                _make_task(
                    task_id="small-dev", difficulty="small", split="development"
                ),
                _make_task(task_id="large-held", difficulty="large", split="held_out"),
            )
        )
        ledger = TrialLedger(tmp_path / "ledger.jsonl")
        ledger.append(
            _record(
                trial_id="t1",
                task_id="small-dev",
                started_at="2026-01-01T00:00:00+00:00",
                outcome="completed",
            )
        )
        ledger.append(
            _record(
                trial_id="t2",
                task_id="large-held",
                started_at="2026-01-02T00:00:00+00:00",
                outcome="failed",
            )
        )

        summary = ledger.summary(manifest)
        assert summary.total == 2
        assert summary.outcome_counts == {"completed": 1, "failed": 1}
        assert summary.by_split["development"] == {"completed": 1}
        assert summary.by_split["held_out"] == {"failed": 1}
        assert summary.by_difficulty["small"] == {"completed": 1}
        assert summary.by_difficulty["large"] == {"failed": 1}

    def test_summary_without_manifest_buckets_as_unknown(self, tmp_path: Path) -> None:
        ledger = TrialLedger(tmp_path / "ledger.jsonl")
        ledger.append(
            _record(trial_id="t1", started_at="2026-01-01T00:00:00+00:00")
        )
        summary = ledger.summary()
        assert summary.by_split == {"unknown": {"completed": 1}}
        assert summary.by_difficulty == {"unknown": {"completed": 1}}

    def test_checkpoint_not_reached_at_19_completions(self, tmp_path: Path) -> None:
        """Renamed/adjusted for ffeb367f C03: ``evidence_sufficient`` no
        longer follows the checkpoint at all -- it needs controlled
        pairs -- but the 19th single-arm completion should also not
        reach the checkpoint itself."""
        ledger = TrialLedger(tmp_path / "ledger.jsonl")
        base = datetime(2026, 1, 1, tzinfo=UTC)
        for i in range(19):
            ledger.append(
                _record(
                    trial_id=f"t{i}",
                    started_at=(base + timedelta(minutes=i)).isoformat(),
                    outcome="completed",
                )
            )
        summary = ledger.summary()
        assert summary.completed_count == 19
        assert summary.checkpoint_reached is False
        assert summary.evidence_sufficient is False

    def test_twenty_single_arm_completions_reach_checkpoint_but_insufficient(
        self, tmp_path: Path
    ) -> None:
        """ffeb367f C03: 20 single-arm (native-only) completions reach
        the evaluation checkpoint but are not a controlled comparison --
        ``evidence_sufficient`` must stay ``False`` and ``gaps`` must say
        why (required test: "twenty single-arm ... completions do not
        automatically become sufficient")."""
        ledger = TrialLedger(tmp_path / "ledger.jsonl")
        base = datetime(2026, 1, 1, tzinfo=UTC)
        for i in range(20):
            ledger.append(
                _record(
                    trial_id=f"t{i}",
                    started_at=(base + timedelta(minutes=i)).isoformat(),
                    outcome="completed",
                )
            )
        summary = ledger.summary()
        assert summary.completed_count == 20
        assert summary.checkpoint_reached is True
        assert summary.evidence_sufficient is False
        assert summary.coverage["controlled_pairs"] == 0
        assert any("controlled pairs" in gap for gap in summary.gaps)
        assert summary.safety_controls_note == (
            "absence of a rare failure never justifies removing its control"
        )

    def test_twenty_incomplete_pairs_do_not_satisfy_sufficiency(
        self, tmp_path: Path
    ) -> None:
        """ffeb367f C03: matched pairs that are all still ``running``
        (evidence-incomplete) must not satisfy the comparison rule even
        though 20 deliveries were recorded (required test:
        "twenty ... evidence-incomplete completions do not automatically
        become sufficient")."""
        ledger = TrialLedger(tmp_path / "ledger.jsonl")
        base = datetime(2026, 1, 1, tzinfo=UTC)
        for i in range(10):
            started = (base + timedelta(minutes=2 * i)).isoformat()
            ledger.append(
                _record(
                    trial_id=f"n{i}",
                    arm="native",
                    started_at=started,
                    outcome="running",
                    total_tokens=None,
                    wall_seconds=None,
                )
            )
            ledger.append(
                _record(
                    trial_id=f"h{i}",
                    arm="harness",
                    started_at=started,
                    outcome="running",
                    total_tokens=None,
                    wall_seconds=None,
                )
            )
        summary = ledger.summary()
        assert summary.total == 20
        assert summary.coverage["controlled_pairs"] == 0
        assert summary.coverage["incomplete_pairs"] == 10
        assert summary.evidence_sufficient is False

    def test_checkpoint_not_reached_at_13_day_span(self, tmp_path: Path) -> None:
        ledger = TrialLedger(tmp_path / "ledger.jsonl")
        start = datetime(2026, 1, 1, tzinfo=UTC)
        end = start + timedelta(days=13)
        ledger.append(_record(trial_id="t1", started_at=start.isoformat()))
        ledger.append(
            _record(trial_id="t2", task_id="task-2", started_at=end.isoformat())
        )
        summary = ledger.summary()
        assert summary.completed_count < 20
        assert summary.span_days == pytest.approx(13.0)
        assert summary.checkpoint_reached is False
        assert summary.evidence_sufficient is False

    def test_two_failed_unmatched_attempts_over_14_days_remain_insufficient(
        self, tmp_path: Path
    ) -> None:
        """Required test (ffeb367f C03): two failed, unmatched attempts
        spanning 14 days reach the checkpoint but remain insufficient --
        there is no controlled comparison at all, just two single-arm
        failures."""
        ledger = TrialLedger(tmp_path / "ledger.jsonl")
        start = datetime(2026, 1, 1, tzinfo=UTC)
        end = start + timedelta(days=14)
        ledger.append(
            _record(trial_id="t1", started_at=start.isoformat(), outcome="failed")
        )
        ledger.append(
            _record(
                trial_id="t2",
                task_id="task-2",
                started_at=end.isoformat(),
                outcome="failed",
            )
        )
        summary = ledger.summary()
        assert summary.completed_count == 0
        assert summary.span_days == pytest.approx(14.0)
        assert summary.checkpoint_reached is True
        assert summary.evidence_sufficient is False
        assert summary.coverage["unmatched_attempts"] == 2
        assert summary.coverage["controlled_pairs"] == 0

    def test_controlled_dataset_reports_sufficiency_independent_of_checkpoint(
        self, database: Database, tmp_path: Path
    ) -> None:
        """Required test (ffeb367f C03): a controlled matched dataset
        that meets the comparison rule reports sufficiency, coverage, and
        uncertainty on its own terms -- even while the 20-delivery/
        14-day checkpoint has *not* been reached (every trial here is
        ``failed``, so ``completed_count`` stays 0, and all trials share
        one minute, so ``span_days`` stays far under 14).

        Sol review 19c37b81 (reviewed commit 455e52c): records are now
        linked via a genuine capture/register/append(registry=...) path
        rather than a hand-set ``task_fixture_digest=`` field -- setting
        that field directly without going through a registry is exactly
        the "prepopulated TrialRecord field as proof" pattern the review
        found could launder unverified evidence as verified.
        """
        manifest = _make_manifest(
            (
                _make_task(task_id="t-dev-1", split="development"),
                _make_task(task_id="t-dev-2", split="development"),
                _make_task(task_id="t-held-1", split="held_out"),
            )
        )
        fingerprint, registry = _capture_and_register(database, tmp_path, manifest)
        digest = fingerprint_digest(fingerprint)
        expected_digest = task_fixture_digest(manifest)
        ledger = TrialLedger(tmp_path / "ledger.jsonl")
        base = datetime(2026, 1, 1, tzinfo=UTC)
        # 10 controlled pairs (>= ComparisonRule().min_controlled_pairs)
        # across 3 tasks, with 3 of them on the held_out split (>=
        # ComparisonRule().min_pairs_per_split["held_out"]).
        pair_task_ids = (
            ["t-dev-1"] * 4 + ["t-dev-2"] * 3 + ["t-held-1"] * 3
        )
        # Every record's fingerprint_digest names the genuinely captured
        # and registered fingerprint -- append(registry=registry) links
        # its task_fixture_digest from the registry itself, and
        # summary(manifest, registry=registry) verifies it via
        # registry.verify, not from any field the caller set.
        for i, task_id in enumerate(pair_task_ids):
            started = (base + timedelta(seconds=i)).isoformat()
            ledger.append(
                _record(
                    trial_id=f"n{i}",
                    arm="native",
                    task_id=task_id,
                    fingerprint_digest=digest,
                    started_at=started,
                    outcome="failed",
                ),
                registry=registry,
            )
            ledger.append(
                _record(
                    trial_id=f"h{i}",
                    arm="harness",
                    task_id=task_id,
                    fingerprint_digest=digest,
                    started_at=started,
                    outcome="failed",
                ),
                registry=registry,
            )

        summary = ledger.summary(manifest, registry=registry)

        assert summary.completed_count == 0
        assert summary.checkpoint_reached is False
        assert summary.evidence_sufficient is True
        assert summary.gaps == ()
        assert summary.context["expected_task_fixture_digest"] == expected_digest
        assert summary.context["verified_records"] == 20
        assert summary.context["mismatched_context_records"] == 0
        assert summary.context["unverified_records"] == 0
        assert summary.coverage["controlled_pairs"] == 10
        assert summary.coverage["tasks_covered"] == (
            "t-dev-1",
            "t-dev-2",
            "t-held-1",
        )
        assert summary.coverage["pairs_by_split"]["held_out"] == 3
        assert summary.coverage["pairs_by_split"]["development"] == 7
        assert summary.coverage["failures_by_arm"] == {"native": 10, "harness": 10}
        controlled = summary.uncertainty["controlled"]
        assert controlled["completion_rate"]["native"]["n"] == 10
        assert controlled["completion_rate"]["native"]["rate"] == 0.0
        assert controlled["wall_seconds"]["native"]["n"] == 10
        assert controlled["wall_seconds"]["native"]["mean"] == pytest.approx(60.0)
        assert controlled["total_tokens"]["harness"]["n"] == 10

        all_attempts = summary.uncertainty["all_attempts"]
        assert all_attempts["completion_rate"]["native"]["n"] == 10
        assert all_attempts["completion_rate"]["native"]["rate"] == 0.0
        assert all_attempts["capability_mismatch"] == 0
        assert all_attempts["unmatched"] == 0
        assert all_attempts["invalid"] == 0

    def test_summary_default_rule_matches_comparison_rule_defaults(self) -> None:
        rule = ComparisonRule()
        assert rule.min_controlled_pairs == 10
        assert rule.min_tasks == 3
        assert rule.min_pairs_per_split == {"development": 0, "held_out": 3}
        assert rule.require_complete_costs is True


class TestSlotIdentityAndPopulations:
    """Sol review e6af3889 (reviewed commit b641822): ``_by_repeat_slot``
    still overwrote collisions, explicit duplicate ``repeat`` values were
    accepted, legacy ``repeat == 0`` records collided with each other,
    and ``summary`` blended a descriptive all-attempts completion rate
    with the controlled-pairs population. These tests cover Sol's three
    required tests: duplicate/legacy slots cannot hide earlier attempts
    or costs; concurrent automatic ordinal assignment cannot overwrite an
    attempt; and controlled vs. all-attempt rates are reported
    separately rather than blended.
    """

    def test_explicit_duplicate_repeat_is_refused_and_earlier_attempt_survives(
        self, tmp_path: Path
    ) -> None:
        """Required test: "Explicit duplicate repeat slots and legacy
        repeat-zero ledgers cannot hide earlier failures/costs" (the
        explicit half)."""

        ledger = TrialLedger(tmp_path / "ledger.jsonl")
        first = ledger.append(
            _record(
                trial_id="n1",
                arm="native",
                started_at="2026-01-01T00:00:00+00:00",
                outcome="failed",
                total_tokens=500,
                wall_seconds=30.0,
                repeat=1,
            )
        )
        assert first.repeat == 1
        assert first.repeat_source == "explicit"

        with pytest.raises(DuplicateRepeatSlot) as excinfo:
            ledger.append(
                _record(
                    trial_id="n2",
                    arm="native",
                    started_at="2026-01-01T01:00:00+00:00",
                    outcome="completed",
                    repeat=1,
                )
            )
        assert excinfo.value.existing == first

        # Nothing was written by the refused append -- the earlier
        # failed attempt and its costs are untouched.
        records = ledger.records()
        assert records == (first,)
        assert records[0].outcome == "failed"
        assert records[0].total_tokens == 500
        assert records[0].wall_seconds == 30.0

        harness = ledger.append(
            _record(
                trial_id="h1",
                arm="harness",
                started_at="2026-01-01T02:00:00+00:00",
                repeat=1,
            )
        )

        pairs = ledger.matched_pairs()
        assert len(pairs) == 1
        assert pairs[0].native == first
        assert pairs[0].harness == harness
        assert pairs[0].native.outcome == "failed"
        assert pairs[0].classification == "controlled"
        assert ledger.unmatched() == ()

    def test_legacy_repeat_zero_ledger_assigns_ordinals_on_read_without_hiding(
        self, tmp_path: Path
    ) -> None:
        """Required test: "Explicit duplicate repeat slots and legacy
        repeat-zero ledgers cannot hide earlier failures/costs" (the
        legacy half). Three rows are hand-written WITHOUT a ``repeat`` or
        ``repeat_source`` field, matching the pre-ordinal on-disk format:
        failed-native, retry-native, harness. Independent probe from
        Sol's evidence: pairs must return only the FAILED native repeat
        (paired with harness), and the retry native must show up in
        ``unmatched`` rather than disappearing."""

        ledger_path = tmp_path / "ledger.jsonl"

        def _legacy_line(
            *,
            trial_id: str,
            arm: str,
            started_at: str,
            outcome: str,
            total_tokens: int | None,
            wall_seconds: float | None,
        ) -> str:
            payload = {
                "trial_id": trial_id,
                "task_id": "task-1",
                "arm": arm,
                "fingerprint_digest": "fp-1",
                "started_at": started_at,
                "ended_at": None,
                "outcome": outcome,
                "human_interventions": 0,
                "total_tokens": total_tokens,
                "wall_seconds": wall_seconds,
                "notes": [],
                "capability_mismatch": [],
                # Deliberately no "repeat"/"repeat_source" keys -- the
                # pre-ordinal on-disk format this ledger must still read.
            }
            return json.dumps(payload)

        lines = [
            _legacy_line(
                trial_id="n-failed",
                arm="native",
                started_at="2026-01-01T00:00:00+00:00",
                outcome="failed",
                total_tokens=500,
                wall_seconds=30.0,
            ),
            _legacy_line(
                trial_id="n-retry",
                arm="native",
                started_at="2026-01-01T01:00:00+00:00",
                outcome="completed",
                total_tokens=900,
                wall_seconds=45.0,
            ),
            _legacy_line(
                trial_id="h1",
                arm="harness",
                started_at="2026-01-01T02:00:00+00:00",
                outcome="completed",
                total_tokens=1000,
                wall_seconds=60.0,
            ),
        ]
        ledger_path.write_text("\n".join(lines) + "\n", encoding="utf-8")

        ledger = TrialLedger(ledger_path)
        records = ledger.records()
        by_trial = {record.trial_id: record for record in records}
        assert by_trial["n-failed"].repeat == 1
        assert by_trial["n-failed"].repeat_source == "legacy"
        assert by_trial["n-retry"].repeat == 2
        assert by_trial["n-retry"].repeat_source == "legacy"
        assert by_trial["h1"].repeat == 1
        assert by_trial["h1"].repeat_source == "legacy"

        pairs = ledger.matched_pairs()
        assert len(pairs) == 1
        assert pairs[0].repeat == 1
        assert pairs[0].native.trial_id == "n-failed"
        assert pairs[0].native.outcome == "failed"
        assert pairs[0].classification == "controlled"

        unmatched = ledger.unmatched()
        assert len(unmatched) == 1
        assert unmatched[0].record.trial_id == "n-retry"
        assert ledger.invalid() == ()

    def test_on_disk_collision_excluded_from_pairs_and_reported_invalid(
        self, tmp_path: Path
    ) -> None:
        """Required test: an on-disk collision (two explicit repeat-1
        native rows, e.g. written by an older build) is not silently
        dropped or paired: ``invalid()`` lists both, ``matched_pairs``
        excludes that slot, and ``summary`` counts ``invalid_slots`` and
        mentions it in ``gaps``."""

        ledger_path = tmp_path / "ledger.jsonl"

        def _line(
            *, trial_id: str, arm: str, repeat: int, started_at: str
        ) -> str:
            payload = {
                "trial_id": trial_id,
                "task_id": "task-1",
                "arm": arm,
                "fingerprint_digest": "fp-1",
                "started_at": started_at,
                "ended_at": None,
                "outcome": "completed",
                "human_interventions": 0,
                "total_tokens": 1000,
                "wall_seconds": 60.0,
                "notes": [],
                "capability_mismatch": [],
                "repeat": repeat,
                "repeat_source": "explicit",
            }
            return json.dumps(payload)

        lines = [
            _line(
                trial_id="n1a",
                arm="native",
                repeat=1,
                started_at="2026-01-01T00:00:00+00:00",
            ),
            _line(
                trial_id="n1b",
                arm="native",
                repeat=1,
                started_at="2026-01-01T01:00:00+00:00",
            ),
            _line(
                trial_id="h1",
                arm="harness",
                repeat=1,
                started_at="2026-01-01T02:00:00+00:00",
            ),
        ]
        ledger_path.write_text("\n".join(lines) + "\n", encoding="utf-8")

        ledger = TrialLedger(ledger_path)

        invalid = ledger.invalid()
        assert len(invalid) == 1
        assert invalid[0].reason == "duplicate_repeat_slot"
        assert {record.trial_id for record in invalid[0].records} == {
            "n1a",
            "n1b",
        }

        records = ledger.records()
        assert {record.trial_id for record in records} == {"n1a", "n1b", "h1"}

        assert ledger.matched_pairs() == ()

        unmatched = ledger.unmatched()
        assert len(unmatched) == 1
        assert unmatched[0].record.trial_id == "h1"

        summary = ledger.summary()
        assert summary.coverage["invalid_slots"] == 2
        assert any("duplicate-repeat-slot" in gap for gap in summary.gaps)
        assert summary.evidence_sufficient is False

    def test_concurrent_automatic_ordinal_assignment_does_not_collide(
        self, tmp_path: Path
    ) -> None:
        """Required test: "Concurrent automatic ordinal assignment cannot
        silently overwrite attempts in pairing." Eight threads append
        ``repeat=0`` native records for the same key concurrently under
        the ledger's exclusive file lock; every ordinal must be distinct
        and every record must survive."""

        ledger = TrialLedger(tmp_path / "ledger.jsonl")

        def _append(index: int) -> TrialRecord:
            return ledger.append(
                _record(
                    trial_id=f"n{index}",
                    arm="native",
                    started_at=f"2026-01-01T00:00:{index:02d}+00:00",
                )
            )

        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(_append, range(8)))

        assert sorted(result.repeat for result in results) == list(range(1, 9))
        assert all(result.repeat_source == "assigned" for result in results)

        records = ledger.records()
        assert len(records) == 8
        assert sorted(record.repeat for record in records) == list(range(1, 9))
        assert len({record.trial_id for record in records}) == 8

        for index in range(8):
            ledger.append(
                _record(
                    trial_id=f"h{index}",
                    arm="harness",
                    started_at=f"2026-01-01T01:00:{index:02d}+00:00",
                    repeat=index + 1,
                )
            )

        pairs = ledger.matched_pairs()
        assert len(pairs) == 8
        assert ledger.unmatched() == ()

    def test_controlled_and_all_attempt_rates_are_reported_separately(
        self, tmp_path: Path
    ) -> None:
        """Required test: "Ten successful controlled pairs plus ten
        capability-mismatched failures yield equal controlled completion
        rates and separately labeled all-attempt rates." Matches Sol's
        probe: blended, the old code reported native 50% vs. harness
        100%; separated, ``controlled`` shows 100% for both arms (n=10
        each) while ``all_attempts.native`` shows 50% (n=20)."""

        ledger = TrialLedger(tmp_path / "ledger.jsonl")
        base = datetime(2026, 1, 1, tzinfo=UTC)

        for i in range(10):
            started = (base + timedelta(seconds=i)).isoformat()
            ledger.append(
                _record(
                    trial_id=f"n{i}",
                    arm="native",
                    task_id=f"task-{i}",
                    fingerprint_digest="fp-1",
                    started_at=started,
                    outcome="completed",
                )
            )
            ledger.append(
                _record(
                    trial_id=f"h{i}",
                    arm="harness",
                    task_id=f"task-{i}",
                    fingerprint_digest="fp-1",
                    started_at=started,
                    outcome="completed",
                )
            )

        for i in range(10, 20):
            started = (base + timedelta(seconds=i)).isoformat()
            ledger.append(
                _record(
                    trial_id=f"nm{i}",
                    arm="native",
                    task_id=f"task-{i}",
                    fingerprint_digest="fp-1",
                    started_at=started,
                    outcome="failed",
                    capability_mismatch=("no sandboxed filesystem",),
                )
            )

        summary = ledger.summary()

        controlled = summary.uncertainty["controlled"]
        assert controlled["completion_rate"]["native"]["n"] == 10
        assert controlled["completion_rate"]["native"]["rate"] == 1.0
        assert controlled["completion_rate"]["harness"]["n"] == 10
        assert controlled["completion_rate"]["harness"]["rate"] == 1.0

        all_attempts = summary.uncertainty["all_attempts"]
        assert all_attempts["completion_rate"]["native"]["n"] == 20
        assert all_attempts["completion_rate"]["native"]["rate"] == pytest.approx(0.5)
        assert all_attempts["completion_rate"]["harness"]["n"] == 10
        assert all_attempts["completion_rate"]["harness"]["rate"] == 1.0
        assert all_attempts["capability_mismatch"] == 10
        assert all_attempts["unmatched"] == 10
        assert all_attempts["invalid"] == 0

        assert summary.coverage["controlled_pairs"] == 10
        assert summary.coverage["unmatched_attempts"] == 10


class TestFixtureContextVerification:
    """Sol review c2d3c500 (reviewed commit 689588e): ``summary`` used to
    trust whatever manifest it was handed, checking only that recorded
    task ids appeared in it -- never that the manifest's actual fixture
    content (in particular, its development/held-out splits) was what
    the records' ``fingerprint_digest`` was captured against. Independent
    probe: a genuine fingerprint captured under a development-only
    manifest A, replayed against a manifest B with the same task ids but
    one task relabelled ``held_out``, made twelve development-only pairs
    read as sufficient held-out evidence even though not one trial ever
    used B. ``task_fixture_digest``/``FingerprintRegistry``/
    ``TrialRecord.task_fixture_digest`` close that gap by binding fixture
    context to the record at append time, and ``summary`` only credits
    ``verified`` records toward split-based sufficiency.
    """

    def test_mismatched_manifest_cannot_launder_development_evidence_as_held_out(
        self, database: Database, tmp_path: Path
    ) -> None:
        manifest_a = _three_task_manifest(held_out_task=None)
        fingerprint_a, registry = _capture_and_register(database, tmp_path, manifest_a)
        digest_a = fingerprint_digest(fingerprint_a)

        ledger = TrialLedger(tmp_path / "ledger.jsonl")
        base = datetime(2026, 1, 1, tzinfo=UTC)
        # Twelve controlled pairs (24 records) over the three
        # development-only tasks of manifest A, each bound (via the
        # registry) to A's own fixture context.
        task_ids = ["task-1", "task-2", "task-3"] * 4
        for i, task_id in enumerate(task_ids):
            started = (base + timedelta(seconds=i)).isoformat()
            ledger.append(
                _record(
                    trial_id=f"n{i}",
                    arm="native",
                    task_id=task_id,
                    fingerprint_digest=digest_a,
                    started_at=started,
                    outcome="completed",
                ),
                registry=registry,
            )
            ledger.append(
                _record(
                    trial_id=f"h{i}",
                    arm="harness",
                    task_id=task_id,
                    fingerprint_digest=digest_a,
                    started_at=started,
                    outcome="completed",
                ),
                registry=registry,
            )

        summary_a = ledger.summary(manifest=manifest_a, registry=registry)
        assert summary_a.context["verified_records"] == 24
        assert summary_a.context["mismatched_context_records"] == 0
        assert summary_a.context["unverified_records"] == 0
        # Insufficient: manifest A has no held-out task at all.
        assert summary_a.evidence_sufficient is False
        assert any("held_out pairs" in gap for gap in summary_a.gaps)

        manifest_b = _three_task_manifest(held_out_task="task-1")
        assert task_fixture_digest(manifest_a) != task_fixture_digest(manifest_b)

        summary_b = ledger.summary(manifest=manifest_b, registry=registry)
        # Not one trial actually used manifest B's fixture content: every
        # record is bound to A's digest, which no longer matches.
        assert summary_b.context["expected_task_fixture_digest"] == (
            task_fixture_digest(manifest_b)
        )
        assert summary_b.context["verified_records"] == 0
        assert summary_b.context["mismatched_context_records"] == 24
        assert summary_b.context["context_cohorts"] == {
            task_fixture_digest(manifest_a): 24
        }
        assert summary_b.coverage["mismatched_context_records"] == 24
        assert summary_b.coverage["unverified_records"] == 0
        assert summary_b.evidence_sufficient is False
        assert any("fixture context" in gap for gap in summary_b.gaps)
        # Raw pairing/coverage stays a truthful, unfiltered fact about
        # the ledger regardless of which manifest summary() is given --
        # it is the sufficiency determination that fails closed, not the
        # reported pair count.
        assert summary_b.coverage["controlled_pairs"] == 12

    def test_verified_manifest_still_produces_the_same_sufficiency_result(
        self, database: Database, tmp_path: Path
    ) -> None:
        """Verified matching manifest/fingerprint context still produces
        the same CLI/library sufficiency result (Sol test 2's library
        half -- CLI parity is asserted separately by the CLI agent)."""

        manifest = _three_task_manifest(held_out_task="task-3")
        fingerprint, registry = _capture_and_register(database, tmp_path, manifest)
        digest = fingerprint_digest(fingerprint)

        ledger = TrialLedger(tmp_path / "ledger.jsonl")
        base = datetime(2026, 1, 1, tzinfo=UTC)
        # Twelve pairs: four apiece over the two development tasks, four
        # over the genuine held-out task.
        task_ids = ["task-1"] * 4 + ["task-2"] * 4 + ["task-3"] * 4
        for i, task_id in enumerate(task_ids):
            started = (base + timedelta(seconds=i)).isoformat()
            ledger.append(
                _record(
                    trial_id=f"n{i}",
                    arm="native",
                    task_id=task_id,
                    fingerprint_digest=digest,
                    started_at=started,
                    outcome="completed",
                ),
                registry=registry,
            )
            ledger.append(
                _record(
                    trial_id=f"h{i}",
                    arm="harness",
                    task_id=task_id,
                    fingerprint_digest=digest,
                    started_at=started,
                    outcome="completed",
                ),
                registry=registry,
            )

        summary = ledger.summary(manifest=manifest, registry=registry)
        assert summary.evidence_sufficient is True
        assert summary.gaps == ()
        assert summary.context["verified_records"] == len(ledger.records())
        assert summary.context["mismatched_context_records"] == 0
        assert summary.context["unverified_records"] == 0
        assert summary.coverage["pairs_by_split"]["held_out"] == 4
        assert summary.coverage["pairs_by_split"]["development"] == 8

    def test_known_fingerprint_with_conflicting_override_is_refused(
        self, database: Database, tmp_path: Path
    ) -> None:
        """Sol review 19c37b81 (reviewed commit 455e52c), required test
        1: a known registered fingerprint A plus a conflicting
        ``--task-fixture-digest`` (manifest B's) is refused at the
        library boundary (``TrialLedger.append``) -- and a raw on-disk
        row claiming B's digest under fingerprint A (bypassing append
        entirely, as an older build or hand-edited file might) still
        cannot be classified verified under manifest B: ``summary``
        looks the fingerprint up in the registry, never trusting the
        row's own field.
        """

        manifest_a = _three_task_manifest(held_out_task=None)
        fingerprint_a, registry = _capture_and_register(
            database, tmp_path, manifest_a
        )
        digest_a = fingerprint_digest(fingerprint_a)
        manifest_b = _three_task_manifest(held_out_task="task-1")
        digest_b_fixture = task_fixture_digest(manifest_b)
        assert digest_b_fixture != fingerprint_a.task_fixture_digest

        ledger = TrialLedger(tmp_path / "ledger.jsonl")
        before = ledger.records()
        with pytest.raises(FixtureContextConflict):
            ledger.append(
                _record(
                    trial_id="n1",
                    arm="native",
                    task_id="task-1",
                    fingerprint_digest=digest_a,
                    started_at="2026-01-01T00:00:00+00:00",
                    task_fixture_digest=digest_b_fixture,
                ),
                registry=registry,
            )
        assert ledger.records() == before

        # A raw on-disk row bypassing append entirely, hand-claiming
        # manifest B's fixture digest under fingerprint A's digest.
        raw_record = TrialRecord(
            trial_id="raw1",
            task_id="task-1",
            arm="native",
            fingerprint_digest=digest_a,
            started_at="2026-01-01T00:00:00+00:00",
            ended_at=None,
            outcome="completed",
            human_interventions=0,
            total_tokens=1000,
            wall_seconds=60.0,
            notes=(),
            capability_mismatch=(),
            repeat=1,
            repeat_source="explicit",
            task_fixture_digest=digest_b_fixture,
            task_fixture_source="attested",
        )
        raw_ledger_path = tmp_path / "raw-ledger.jsonl"
        raw_ledger_path.write_text(
            json.dumps(raw_record.as_dict()) + "\n", encoding="utf-8"
        )
        raw_ledger = TrialLedger(raw_ledger_path)

        summary_b = raw_ledger.summary(manifest=manifest_b, registry=registry)
        assert summary_b.context["verified_records"] == 0
        assert summary_b.context["mismatched_context_records"] == 1
        assert summary_b.evidence_sufficient is False


class TestUnverifiedAndMixedFixtureCohorts:
    """Sol test 3: unavailable provenance and mixed manifest cohorts
    remain explicitly unverified or separated, never silently
    relabelled."""

    def test_unverified_records_are_excluded_and_reported_not_relabelled(
        self, tmp_path: Path
    ) -> None:
        manifest = _three_task_manifest(held_out_task="task-3")
        ledger = TrialLedger(tmp_path / "ledger.jsonl")
        base = datetime(2026, 1, 1, tzinfo=UTC)
        # No registry consulted at append time: every record's
        # task_fixture_digest stays None, even though outcomes/costs
        # alone would otherwise form a clean, rule-satisfying dataset.
        task_ids = ["task-1"] * 4 + ["task-2"] * 4 + ["task-3"] * 4
        for i, task_id in enumerate(task_ids):
            started = (base + timedelta(seconds=i)).isoformat()
            ledger.append(
                _record(
                    trial_id=f"n{i}",
                    arm="native",
                    task_id=task_id,
                    started_at=started,
                    outcome="completed",
                )
            )
            ledger.append(
                _record(
                    trial_id=f"h{i}",
                    arm="harness",
                    task_id=task_id,
                    started_at=started,
                    outcome="completed",
                )
            )

        summary = ledger.summary(manifest=manifest)
        assert summary.context["verified_records"] == 0
        assert summary.context["unverified_records"] == 24
        assert summary.context["mismatched_context_records"] == 0
        assert summary.coverage["unverified_records"] == 24
        assert summary.evidence_sufficient is False
        assert any(
            "no verified fixture context" in gap for gap in summary.gaps
        )
        # The raw pairing fact is still reported, not hidden.
        assert summary.coverage["controlled_pairs"] == 12

    def test_mixed_fixture_cohorts_are_reported_separately_not_relabelled(
        self, database: Database, tmp_path: Path
    ) -> None:
        """Sol review 19c37b81 (reviewed commit 455e52c): the mismatched
        cohort here is now a SECOND genuinely registered fingerprint
        (not a hand-set ``task_fixture_digest=`` field on an unregistered
        fingerprint) -- classification comes from ``registry.verify``,
        keyed strictly by ``fingerprint_digest``, never from whatever a
        record's own field happens to claim."""

        manifest = _three_task_manifest(held_out_task="task-3")
        fingerprint, registry = _capture_and_register(database, tmp_path, manifest)
        digest = fingerprint_digest(fingerprint)
        expected = task_fixture_digest(manifest)

        # A second, genuinely different manifest/fingerprint registered
        # in the SAME registry -- its fixture digest disagrees with
        # `manifest`'s, so records bound to it classify "mismatched",
        # never "unknown".
        other_manifest = _three_task_manifest(held_out_task=None)
        other_fingerprint = _capture(database, tmp_path, other_manifest)
        other_digest_fp = registry.register(other_fingerprint)
        other_digest = task_fixture_digest(other_manifest)
        assert other_digest != expected

        ledger = TrialLedger(tmp_path / "ledger.jsonl")
        base = datetime(2026, 1, 1, tzinfo=UTC)

        # Cohort 1 (verified): twelve pairs genuinely captured under
        # `manifest`, four of them on its held-out task.
        task_ids = ["task-1"] * 4 + ["task-2"] * 4 + ["task-3"] * 4
        for i, task_id in enumerate(task_ids):
            started = (base + timedelta(seconds=i)).isoformat()
            ledger.append(
                _record(
                    trial_id=f"n{i}",
                    arm="native",
                    task_id=task_id,
                    fingerprint_digest=digest,
                    started_at=started,
                    outcome="completed",
                ),
                registry=registry,
            )
            ledger.append(
                _record(
                    trial_id=f"h{i}",
                    arm="harness",
                    task_id=task_id,
                    fingerprint_digest=digest,
                    started_at=started,
                    outcome="completed",
                ),
                registry=registry,
            )

        # Cohort 2 (mismatched): four more pairs genuinely bound to the
        # OTHER registered fingerprint context, which happens to reuse
        # task-1's id.
        for i in range(4):
            started = (base + timedelta(minutes=1, seconds=i)).isoformat()
            ledger.append(
                _record(
                    trial_id=f"on{i}",
                    arm="native",
                    task_id="task-1",
                    fingerprint_digest=other_digest_fp,
                    started_at=started,
                    outcome="completed",
                ),
                registry=registry,
            )
            ledger.append(
                _record(
                    trial_id=f"oh{i}",
                    arm="harness",
                    task_id="task-1",
                    fingerprint_digest=other_digest_fp,
                    started_at=started,
                    outcome="completed",
                ),
                registry=registry,
            )

        summary = ledger.summary(manifest=manifest, registry=registry)

        assert summary.context["expected_task_fixture_digest"] == expected
        assert summary.context["verified_records"] == 24
        assert summary.context["mismatched_context_records"] == 8
        assert summary.context["context_cohorts"] == {other_digest: 8}
        assert summary.coverage["context_cohorts"] == {other_digest: 8}
        # Raw pairing counts both cohorts -- the mismatched one is
        # reported, never merged into or hidden by the verified one.
        assert summary.coverage["controlled_pairs"] == 16
        assert any("fixture context" in gap for gap in summary.gaps)
        # The verified cohort alone already satisfies the rule (12
        # pairs, 4 held-out, 3 tasks) -- only the mismatched-cohort gap
        # should be present, proving the filtering (not a coincidental
        # shortfall) is what is being exercised.
        assert not any("held_out pairs" in gap for gap in summary.gaps)
        assert not any(
            gap.endswith(f"(rule needs {ComparisonRule().min_controlled_pairs})")
            for gap in summary.gaps
        )
        assert summary.evidence_sufficient is False

    def test_unknown_fingerprint_with_bare_digest_is_attested_never_verified(
        self, database: Database, tmp_path: Path
    ) -> None:
        """Sol review 19c37b81 (reviewed commit 455e52c), required test
        2: an unknown/elsewhere fingerprint plus only a bare
        ``task_fixture_digest`` override is stored (``append`` does not
        refuse it -- the registry has no contradictory claim to defend),
        but marked ``task_fixture_source="attested"`` and can never be
        labelled ``verified`` -- with no linked provenance, ``summary``
        reports it ``unverified`` and it cannot make evidence sufficient
        under the manifest whose digest it merely claims."""

        manifest = _three_task_manifest(held_out_task="task-3")
        expected = task_fixture_digest(manifest)
        # A registry that knows a completely unrelated fingerprint --
        # `bare_digest` below is never registered under it.
        _, registry = _capture_and_register(
            database, tmp_path, _three_task_manifest(held_out_task=None)
        )

        ledger = TrialLedger(tmp_path / "ledger.jsonl")
        base = datetime(2026, 1, 1, tzinfo=UTC)
        task_ids = ["task-1"] * 4 + ["task-2"] * 4 + ["task-3"] * 4
        stored: list[TrialRecord] = []
        for i, task_id in enumerate(task_ids):
            started = (base + timedelta(seconds=i)).isoformat()
            stored.append(
                ledger.append(
                    _record(
                        trial_id=f"n{i}",
                        arm="native",
                        task_id=task_id,
                        fingerprint_digest="fp-elsewhere",
                        started_at=started,
                        outcome="completed",
                        task_fixture_digest=expected,
                    ),
                    registry=registry,
                )
            )
            stored.append(
                ledger.append(
                    _record(
                        trial_id=f"h{i}",
                        arm="harness",
                        task_id=task_id,
                        fingerprint_digest="fp-elsewhere",
                        started_at=started,
                        outcome="completed",
                        task_fixture_digest=expected,
                    ),
                    registry=registry,
                )
            )

        assert all(record.task_fixture_source == "attested" for record in stored)
        assert all(record.task_fixture_digest == expected for record in stored)

        summary = ledger.summary(manifest=manifest, registry=registry)
        assert summary.context["verified_records"] == 0
        assert summary.context["unverified_records"] == 24
        assert summary.context["mismatched_context_records"] == 0
        assert summary.context["attested_records"] == 24
        assert summary.coverage["attested_records"] == 24
        assert summary.evidence_sufficient is False
        assert any("no verified fixture context" in gap for gap in summary.gaps)
        # The raw pairing fact is still reported, not hidden.
        assert summary.coverage["controlled_pairs"] == 12

    def test_summary_without_registry_leaves_claimed_digest_unverified(
        self, tmp_path: Path
    ) -> None:
        """Sol review 19c37b81 (reviewed commit 455e52c), required test
        4 (second half): ``summary`` given no ``registry`` at all leaves
        every record unverified -- even when a record's own field
        already claims the exact digest ``summary`` expects -- because
        there is nothing independent to check that claim against."""

        manifest = _three_task_manifest(held_out_task="task-3")
        expected = task_fixture_digest(manifest)
        ledger = TrialLedger(tmp_path / "ledger.jsonl")
        base = datetime(2026, 1, 1, tzinfo=UTC)
        task_ids = ["task-1"] * 4 + ["task-2"] * 4 + ["task-3"] * 4
        for i, task_id in enumerate(task_ids):
            started = (base + timedelta(seconds=i)).isoformat()
            ledger.append(
                _record(
                    trial_id=f"n{i}",
                    arm="native",
                    task_id=task_id,
                    started_at=started,
                    outcome="completed",
                    task_fixture_digest=expected,
                )
            )
            ledger.append(
                _record(
                    trial_id=f"h{i}",
                    arm="harness",
                    task_id=task_id,
                    started_at=started,
                    outcome="completed",
                    task_fixture_digest=expected,
                )
            )

        summary = ledger.summary(manifest=manifest)  # no registry=
        assert summary.context["verified_records"] == 0
        assert summary.context["unverified_records"] == 24
        assert summary.evidence_sufficient is False
        assert summary.coverage["controlled_pairs"] == 12


class TestFingerprintRegistry:
    def test_register_is_idempotent_and_get_digests_round_trip(
        self, database: Database, tmp_path: Path
    ) -> None:
        manifest = _make_manifest((_make_task(),))
        fingerprint = _capture(database, tmp_path, manifest)
        registry = FingerprintRegistry(tmp_path / "fingerprints.jsonl")

        digest_first = registry.register(fingerprint)
        digest_second = registry.register(fingerprint)
        assert digest_first == digest_second == fingerprint_digest(fingerprint)
        assert registry.digests() == (digest_first,)

        registered = registry.get(digest_first)
        assert isinstance(registered, RegisteredFingerprint)
        assert registered.digest == digest_first
        assert registered.task_fixture_digest == fingerprint.task_fixture_digest
        assert dict(registered.comparison_key) == dict(comparison_key(fingerprint))

        assert registry.get("unknown-digest") is None

    def test_register_two_fingerprints_digests_lists_both(
        self, database: Database, tmp_path: Path
    ) -> None:
        manifest_a = _three_task_manifest(held_out_task=None)
        manifest_b = _three_task_manifest(held_out_task="task-1")
        registry = FingerprintRegistry(tmp_path / "fingerprints.jsonl")

        digest_a = registry.register(_capture(database, tmp_path, manifest_a))
        digest_b = registry.register(_capture(database, tmp_path, manifest_b))

        assert digest_a != digest_b
        assert set(registry.digests()) == {digest_a, digest_b}

    def test_append_fills_task_fixture_digest_only_when_registry_knows_it(
        self, database: Database, tmp_path: Path
    ) -> None:
        """Sol review 19c37b81 (reviewed commit 455e52c), required test
        1 (direct-append half): the previous revision's ``explicit``
        case here asserted that a caller-supplied digest contradicting a
        KNOWN fingerprint's registered context was preserved
        unconditionally -- exactly the bug the review found ("the
        library test at tests/test_baseline.py:1666-1677 currently
        enshrines overwriting known context"). It now must raise
        :class:`FixtureContextConflict` and write nothing."""

        manifest = _make_manifest((_make_task(),))
        fingerprint = _capture(database, tmp_path, manifest)
        registry = FingerprintRegistry(tmp_path / "fingerprints.jsonl")
        known_digest = registry.register(fingerprint)

        ledger = TrialLedger(tmp_path / "ledger.jsonl")

        known = ledger.append(
            _record(
                trial_id="n1",
                arm="native",
                fingerprint_digest=known_digest,
                started_at="2026-01-01T00:00:00+00:00",
            ),
            registry=registry,
        )
        assert known.task_fixture_digest == fingerprint.task_fixture_digest
        assert known.task_fixture_source == "registry"

        unknown = ledger.append(
            _record(
                trial_id="n2",
                arm="native",
                fingerprint_digest="fp-unknown",
                started_at="2026-01-01T01:00:00+00:00",
            ),
            registry=registry,
        )
        assert unknown.task_fixture_digest is None
        assert unknown.task_fixture_source is None

        # A caller-supplied digest that CONTRADICTS a known fingerprint's
        # registered context is refused -- nothing is written. This is
        # the previously-enshrined-wrong case (Sol review 19c37b81).
        before = ledger.records()
        with pytest.raises(FixtureContextConflict):
            ledger.append(
                _record(
                    trial_id="n3",
                    arm="native",
                    fingerprint_digest=known_digest,
                    started_at="2026-01-01T02:00:00+00:00",
                    task_fixture_digest="caller-supplied",
                ),
                registry=registry,
            )
        assert ledger.records() == before

        # A caller-supplied digest that MATCHES the registered context is
        # accepted and stored registry-sourced (not merely echoed back).
        matching = ledger.append(
            _record(
                trial_id="n3b",
                arm="native",
                fingerprint_digest=known_digest,
                started_at="2026-01-01T02:30:00+00:00",
                task_fixture_digest=fingerprint.task_fixture_digest,
            ),
            registry=registry,
        )
        assert matching.task_fixture_digest == fingerprint.task_fixture_digest
        assert matching.task_fixture_source == "registry"

        # An unknown fingerprint plus a bare digest is accepted (no
        # registered context to contradict) but marked "attested", never
        # "registry" (required test 2's direct-append half).
        attested = ledger.append(
            _record(
                trial_id="n3c",
                arm="native",
                fingerprint_digest="fp-unknown",
                started_at="2026-01-01T02:45:00+00:00",
                task_fixture_digest="bare-digest",
            ),
            registry=registry,
        )
        assert attested.task_fixture_digest == "bare-digest"
        assert attested.task_fixture_source == "attested"

        # No registry given at all: stays unverified, same as before
        # this correction.
        no_registry = ledger.append(
            _record(
                trial_id="n4",
                arm="native",
                fingerprint_digest=known_digest,
                started_at="2026-01-01T03:00:00+00:00",
            )
        )
        assert no_registry.task_fixture_digest is None
        assert no_registry.task_fixture_source is None

        # No registry given at all, with a bare caller digest: stored
        # "attested" -- consistent whether or not a registry happens to
        # be passed, since there is nothing to link against either way.
        no_registry_attested = ledger.append(
            _record(
                trial_id="n5",
                arm="native",
                fingerprint_digest=known_digest,
                started_at="2026-01-01T03:30:00+00:00",
                task_fixture_digest="bare-digest-2",
            )
        )
        assert no_registry_attested.task_fixture_digest == "bare-digest-2"
        assert no_registry_attested.task_fixture_source == "attested"

    def test_verify_returns_verified_mismatched_unknown(
        self, database: Database, tmp_path: Path
    ) -> None:
        manifest = _make_manifest((_make_task(),))
        fingerprint = _capture(database, tmp_path, manifest)
        registry = FingerprintRegistry(tmp_path / "fingerprints.jsonl")
        digest = registry.register(fingerprint)

        assert registry.verify(digest, fingerprint.task_fixture_digest) == "verified"
        assert registry.verify(digest, "some-other-digest") == "mismatched"
        assert registry.verify("never-registered", "anything") == "unknown"

    def test_import_fingerprint_links_elsewhere_capture_and_rejects_tampering(
        self, database: Database, tmp_path: Path
    ) -> None:
        """Sol review 19c37b81 (reviewed commit 455e52c), required test
        3: importing the full fingerprint document an elsewhere capture
        printed (via ``baseline-fingerprint --json``, mirrored here by
        :func:`_fingerprint_document`) links its provenance so records
        under it verify; a tampered document (stated digest disagreeing
        with the recomputed one) is rejected."""

        manifest = _three_task_manifest(held_out_task="task-1")
        fingerprint = _capture(database, tmp_path, manifest)
        digest = fingerprint_digest(fingerprint)
        document = _fingerprint_document(fingerprint, digest=digest)

        registry = FingerprintRegistry(tmp_path / "fingerprints.jsonl")
        imported_digest = registry.import_fingerprint(document)
        assert imported_digest == digest
        registered = registry.get(digest)
        assert registered is not None
        assert registered.task_fixture_digest == fingerprint.task_fixture_digest

        # Idempotent, like register().
        assert registry.import_fingerprint(document) == digest
        assert registry.digests() == (digest,)

        # Records under the imported digest verify under this manifest --
        # the "local capture/register/record path still verifies" half
        # of required test 3.
        ledger = TrialLedger(tmp_path / "ledger.jsonl")
        recorded = ledger.append(
            _record(
                trial_id="n1",
                arm="native",
                fingerprint_digest=digest,
                started_at="2026-01-01T00:00:00+00:00",
            ),
            registry=registry,
        )
        assert recorded.task_fixture_source == "registry"
        ledger.append(
            _record(
                trial_id="h1",
                arm="harness",
                fingerprint_digest=digest,
                started_at="2026-01-01T00:00:01+00:00",
            ),
            registry=registry,
        )
        summary = ledger.summary(manifest=manifest, registry=registry)
        assert summary.context["verified_records"] == 2
        assert summary.context["mismatched_context_records"] == 0
        assert summary.context["unverified_records"] == 0

        # A tampered document (stated digest disagrees with the digest
        # recomputed from its own comparison-key fields) is rejected,
        # and nothing is written for it.
        tampered = dict(document)
        tampered["digest"] = "not-the-real-digest"
        other_registry = FingerprintRegistry(tmp_path / "other-fingerprints.jsonl")
        with pytest.raises(FingerprintImportRejected):
            other_registry.import_fingerprint(tampered)
        assert other_registry.digests() == ()

        # A document missing a required comparison-key field is also
        # rejected.
        truncated = dict(document)
        del truncated["policy_hash"]
        with pytest.raises(FingerprintImportRejected):
            other_registry.import_fingerprint(truncated)

        # A document with no digest at all is accepted (nothing stated
        # to disagree with) and recomputes/registers correctly.
        no_digest = dict(document)
        del no_digest["digest"]
        recomputed = other_registry.import_fingerprint(no_digest)
        assert recomputed == digest
