"""Verify ``LiveAttributionSource`` (INFRA-215 wiring).

``CandidateEmitter``/``ReviewService`` accept ``implementer_seat``/
``attribution_context`` hooks, but ``build_merge_flow`` left them
unwired -- ``LiveAttributionSource`` is the real, durable-``Database``
implementation this task wires in. These tests exercise it directly,
against a real migrated ``Database`` (the same fixture style as
``tests/test_role_packages.py``), never a fake.
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest

from hermes_orchestrator.attribution_source import (
    ORDINARY_EXPERIMENT_ID,
    ORDINARY_VARIANT_ID,
    LiveAttributionSource,
)
from hermes_orchestrator.config import (
    PolicyConfig,
    ProjectConfig,
    ProjectExperiment,
    Settings,
    ThroughputPolicy,
)
from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventStore
from hermes_orchestrator.work_claims import WorkClaims, WorkerBindings


@pytest.fixture
def database(tmp_path: Path) -> Iterator[Database]:
    value = Database.open(tmp_path / "state.db")
    try:
        yield value
    finally:
        value.close()


@pytest.fixture
def events(database: Database) -> EventStore:
    return EventStore(database)


@pytest.fixture
def claims(database: Database, events: EventStore) -> WorkClaims:
    return WorkClaims(database, events=events)


@pytest.fixture
def bindings(database: Database, events: EventStore) -> WorkerBindings:
    return WorkerBindings(database, events=events)


def _settings(
    tmp_path: Path,
    *,
    projects: dict[str, ProjectConfig] | None = None,
    experiments: dict[str, ProjectExperiment] | None = None,
    **throughput_overrides: object,
) -> Settings:
    return Settings(
        repo_root=tmp_path,
        state_dir=tmp_path / "state",
        projects=projects or {},
        policy=PolicyConfig(
            throughput=ThroughputPolicy.model_validate(throughput_overrides),
            experiments=experiments or {},
        ),
    )


def _project(tmp_path: Path) -> ProjectConfig:
    return ProjectConfig(
        linear_team="ENG",
        repo_path=tmp_path,
        integration_branch="main",
        github_repo="owner/demo",
    )


def _insert_activation(
    database: Database, *, git_sha: str, state: str = "active"
) -> None:
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO runtime_activations("
            "activation_id, schema_version, generation, binary_path, "
            "checkout_root, git_sha, database_schema, state, reason, "
            "activated_at, updated_at) VALUES "
            "(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                f"activation-{git_sha}",
                1,
                1,
                "/bin/hermes",
                "/repo",
                git_sha,
                database.schema_version(),
                state,
                None,
                "2026-09-07T00:00:00+00:00",
                "2026-09-07T00:00:00+00:00",
            ),
        )


# --- implementer_seat -------------------------------------------------


def test_implementer_seat_resolves_the_one_dev_claim_and_its_binding(
    database: Database, claims: WorkClaims, bindings: WorkerBindings, tmp_path: Path
) -> None:
    claims.open(
        project_key="demo", issue_id="ENG-9", cell_id="cell-1", role="development"
    )
    binding = bindings.bind(
        cell_id="cell-1", session_id="sess-1", profile_alias="alias-1"
    )

    source = LiveAttributionSource(database, _settings(tmp_path))

    assert source.implementer_seat("demo", "ENG-9") == ("cell-1", binding.generation)


def test_implementer_seat_resolves_the_one_harness_claim_and_its_binding(
    database: Database, claims: WorkClaims, bindings: WorkerBindings, tmp_path: Path
) -> None:
    """INFRA-293 (Sol fdcbbeb4 C04): an authentic single HARNESS-lane
    producing claim with its active worker binding resolves exactly like
    a development-lane one -- attribution is derived from the one
    authentic producing claim, never restricted to a lane label."""

    claims.open(
        project_key="demo", issue_id="ENG-9", cell_id="cell-h", role="harness"
    )
    binding = bindings.bind(
        cell_id="cell-h", session_id="sess-h", profile_alias="alias-h"
    )

    source = LiveAttributionSource(database, _settings(tmp_path))

    assert source.implementer_seat("demo", "ENG-9") == ("cell-h", binding.generation)


def test_implementer_seat_is_none_with_a_development_and_a_harness_claim(
    database: Database, claims: WorkClaims, bindings: WorkerBindings, tmp_path: Path
) -> None:
    """Two producing claims of different lanes for one issue are ambiguous:
    never pick one."""

    claims.open(
        project_key="demo", issue_id="ENG-9", cell_id="cell-1", role="development"
    )
    claims.open(
        project_key="demo", issue_id="ENG-9", cell_id="cell-h", role="harness"
    )
    bindings.bind(cell_id="cell-1", session_id="sess-1", profile_alias="alias-1")
    bindings.bind(cell_id="cell-h", session_id="sess-h", profile_alias="alias-h")

    source = LiveAttributionSource(database, _settings(tmp_path))

    assert source.implementer_seat("demo", "ENG-9") is None


def test_implementer_seat_is_none_with_no_dev_claim(
    database: Database, claims: WorkClaims, bindings: WorkerBindings, tmp_path: Path
) -> None:
    source = LiveAttributionSource(database, _settings(tmp_path))

    assert source.implementer_seat("demo", "ENG-9") is None

    # A non-development claim for the same issue still does not count.
    claims.open(
        project_key="demo", issue_id="ENG-9", cell_id="cell-1", role="review"
    )
    assert source.implementer_seat("demo", "ENG-9") is None


def test_implementer_seat_is_none_with_two_dev_claims(
    database: Database, claims: WorkClaims, bindings: WorkerBindings, tmp_path: Path
) -> None:
    claims.open(
        project_key="demo", issue_id="ENG-9", cell_id="cell-1", role="development"
    )
    bindings.bind(cell_id="cell-1", session_id="sess-1", profile_alias="alias-1")
    claims.open(
        project_key="demo",
        issue_id="ENG-9",
        cell_id="cell-2",
        role="development",
        child_lane="second",
    )
    bindings.bind(cell_id="cell-2", session_id="sess-2", profile_alias="alias-2")

    source = LiveAttributionSource(database, _settings(tmp_path))

    assert source.implementer_seat("demo", "ENG-9") is None


def test_implementer_seat_is_none_with_no_active_binding(
    database: Database, claims: WorkClaims, tmp_path: Path
) -> None:
    claims.open(
        project_key="demo", issue_id="ENG-9", cell_id="cell-1", role="development"
    )

    source = LiveAttributionSource(database, _settings(tmp_path))

    assert source.implementer_seat("demo", "ENG-9") is None


def test_implementer_seat_is_none_for_a_different_project(
    database: Database, claims: WorkClaims, bindings: WorkerBindings, tmp_path: Path
) -> None:
    claims.open(
        project_key="demo", issue_id="ENG-9", cell_id="cell-1", role="development"
    )
    bindings.bind(cell_id="cell-1", session_id="sess-1", profile_alias="alias-1")

    source = LiveAttributionSource(database, _settings(tmp_path))

    assert source.implementer_seat("other", "ENG-9") is None


# --- attribution_context ------------------------------------------------


def test_attribution_context_reads_the_active_activation_and_ordinary_cohort(
    database: Database, tmp_path: Path
) -> None:
    _insert_activation(database, git_sha="a" * 40)

    source = LiveAttributionSource(database, _settings(tmp_path, max_slices=3))
    context = source.attribution_context()

    expected_policy = _settings(tmp_path, max_slices=3).policy.throughput.model_dump()
    assert context.software_revision == "a" * 40
    assert context.policy == expected_policy
    assert context.experiment_id == ORDINARY_EXPERIMENT_ID
    assert context.variant_id == ORDINARY_VARIANT_ID


def test_attribution_context_software_revision_is_none_with_no_activation(
    database: Database, tmp_path: Path
) -> None:
    source = LiveAttributionSource(database, _settings(tmp_path))
    context = source.attribution_context()

    assert context.software_revision is None
    assert context.experiment_id == ORDINARY_EXPERIMENT_ID
    assert context.variant_id == ORDINARY_VARIANT_ID


def test_attribution_context_ignores_a_superseded_activation(
    database: Database, tmp_path: Path
) -> None:
    _insert_activation(database, git_sha="b" * 40, state="superseded")

    source = LiveAttributionSource(database, _settings(tmp_path))
    context = source.attribution_context()

    assert context.software_revision is None


def test_attribution_context_experiment_hook_overrides_the_ordinary_cohort(
    database: Database, tmp_path: Path
) -> None:
    source = LiveAttributionSource(
        database,
        _settings(tmp_path),
        experiment=lambda: ("exp-42", "variant-b"),
    )
    context = source.attribution_context()

    assert context.experiment_id == "exp-42"
    assert context.variant_id == "variant-b"


def test_attribution_context_falls_back_to_ordinary_when_hook_returns_none(
    database: Database, tmp_path: Path
) -> None:
    source = LiveAttributionSource(
        database, _settings(tmp_path), experiment=lambda: None
    )
    context = source.attribution_context()

    assert context.experiment_id == ORDINARY_EXPERIMENT_ID
    assert context.variant_id == ORDINARY_VARIANT_ID


def test_attribution_context_injected_active_git_sha_is_used_verbatim(
    database: Database, tmp_path: Path
) -> None:
    source = LiveAttributionSource(
        database, _settings(tmp_path), active_git_sha=lambda: "injected-sha"
    )
    context = source.attribution_context()

    assert context.software_revision == "injected-sha"


# --- experiment_for / project-aware attribution_context (INFRA-215) -------


def test_experiment_for_returns_the_configured_cohort_for_a_project(
    database: Database, tmp_path: Path
) -> None:
    settings = _settings(
        tmp_path,
        projects={"demo": _project(tmp_path)},
        experiments={
            "demo": ProjectExperiment(
                experiment_id="pr2-throughput", variant_id="variant-a"
            )
        },
    )
    source = LiveAttributionSource(database, settings)

    assert source.experiment_for("demo") == ("pr2-throughput", "variant-a")


def test_experiment_for_returns_ordinary_for_an_unconfigured_project(
    database: Database, tmp_path: Path
) -> None:
    settings = _settings(tmp_path, projects={"demo": _project(tmp_path)})
    source = LiveAttributionSource(database, settings)

    assert source.experiment_for("demo") == (
        ORDINARY_EXPERIMENT_ID,
        ORDINARY_VARIANT_ID,
    )


def test_experiment_for_raises_for_an_unregistered_project(
    database: Database, tmp_path: Path
) -> None:
    source = LiveAttributionSource(database, _settings(tmp_path))

    with pytest.raises(ValueError, match="experiment_unknown_project"):
        source.experiment_for("no-such-project")


def test_attribution_context_with_project_key_uses_the_configured_cohort(
    database: Database, tmp_path: Path
) -> None:
    settings = _settings(
        tmp_path,
        projects={"demo": _project(tmp_path)},
        experiments={
            "demo": ProjectExperiment(
                experiment_id="pr2-throughput", variant_id="variant-a"
            )
        },
    )
    source = LiveAttributionSource(database, settings)

    context = source.attribution_context("demo")

    assert context.experiment_id == "pr2-throughput"
    assert context.variant_id == "variant-a"


def test_attribution_context_with_project_key_falls_back_to_ordinary(
    database: Database, tmp_path: Path
) -> None:
    settings = _settings(tmp_path, projects={"demo": _project(tmp_path)})
    source = LiveAttributionSource(database, settings)

    context = source.attribution_context("demo")

    assert context.experiment_id == ORDINARY_EXPERIMENT_ID
    assert context.variant_id == ORDINARY_VARIANT_ID


def test_attribution_context_with_project_key_ignores_the_hook_override(
    database: Database, tmp_path: Path
) -> None:
    """The injected ``experiment`` hook is a TEST-ONLY override of the
    legacy, non-project-aware path -- it never applies once a caller
    passes ``project_key``, even if one was wired in."""

    settings = _settings(
        tmp_path,
        projects={"demo": _project(tmp_path)},
        experiments={
            "demo": ProjectExperiment(
                experiment_id="pr2-throughput", variant_id="variant-a"
            )
        },
    )
    source = LiveAttributionSource(
        database, settings, experiment=lambda: ("hook-exp", "hook-variant")
    )

    context = source.attribution_context("demo")

    assert context.experiment_id == "pr2-throughput"
    assert context.variant_id == "variant-a"


def test_attribution_context_without_project_key_keeps_the_hook_or_ordinary_behavior(
    database: Database, tmp_path: Path
) -> None:
    """Legacy callers that never pass ``project_key`` are unaffected by
    ``policy.experiments`` -- the hook-or-ordinary behavior is
    unchanged."""

    settings = _settings(
        tmp_path,
        projects={"demo": _project(tmp_path)},
        experiments={
            "demo": ProjectExperiment(
                experiment_id="pr2-throughput", variant_id="variant-a"
            )
        },
    )
    source = LiveAttributionSource(
        database, settings, experiment=lambda: ("hook-exp", "hook-variant")
    )

    context = source.attribution_context()

    assert context.experiment_id == "hook-exp"
    assert context.variant_id == "hook-variant"


def test_attribution_context_for_binds_the_project(
    database: Database, tmp_path: Path
) -> None:
    settings = _settings(
        tmp_path,
        projects={
            "demo": _project(tmp_path),
            "other": _project(tmp_path),
        },
        experiments={
            "demo": ProjectExperiment(
                experiment_id="pr2-throughput", variant_id="variant-a"
            ),
            "other": ProjectExperiment(
                experiment_id="pr2-throughput", variant_id="variant-b"
            ),
        },
    )
    source = LiveAttributionSource(database, settings)

    demo_context = source.attribution_context_for("demo")
    other_context = source.attribution_context_for("other")

    assert demo_context().experiment_id == "pr2-throughput"
    assert demo_context().variant_id == "variant-a"
    assert other_context().variant_id == "variant-b"


def test_attribution_context_for_returns_a_fresh_callback_each_call(
    database: Database, tmp_path: Path
) -> None:
    """Each call reflects the LIVE resolver, not a value frozen at bind
    time -- reading ``settings.policy.experiments`` again on every
    invocation, exactly like the unbound ``attribution_context``
    re-reads the active git SHA each time it is called."""

    settings = _settings(tmp_path, projects={"demo": _project(tmp_path)})
    source = LiveAttributionSource(database, settings)
    bound = source.attribution_context_for("demo")

    assert bound().experiment_id == ORDINARY_EXPERIMENT_ID
    _insert_activation(database, git_sha="c" * 40)
    assert bound().software_revision == "c" * 40
