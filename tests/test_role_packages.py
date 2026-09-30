"""Immutable role-package snapshots and seat bindings (INFRA-215).

Design doc: docs/superpowers/specs/2026-09-06-role-runtime-experimentation-
design.md, section "Assignable role packages". Harness resolves a role's
instructions/skills/goal/policy/binding into one immutable content-hashed
snapshot, and a seat generation binds to exactly one such snapshot for its
lifetime so a later outcome analysis can attribute a seat generation to
the exact package that produced it.
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest

from hermes_orchestrator.db import Database
from hermes_orchestrator.role_packages import (
    PROVENANCE_MISSING,
    PROVENANCE_PARTIAL,
    REQUIRED_IMPLEMENTER_PROVENANCE,
    AttributionContext,
    AttributionIncomplete,
    CandidateAttribution,
    CandidateProvenance,
    ProvenanceIncomplete,
    RolePackageConflict,
    RolePackageSnapshot,
    RolePackageSource,
    RolePackageStore,
    SeatPackageBinding,
    continuation_seat_id,
    implementer_provenance_blocker,
    load_source,
    policy_hash,
    require_implementer_provenance_in,
    resolve_snapshot,
)


@pytest.fixture
def database(tmp_path: Path) -> Iterator[Database]:
    value = Database.open(tmp_path / "state.db")
    try:
        yield value
    finally:
        value.close()


@pytest.fixture
def store(database: Database) -> RolePackageStore:
    return RolePackageStore(database)


def _source(**overrides: object) -> RolePackageSource:
    defaults: dict[str, object] = {
        "package_id": "pr2-implementer-v3",
        "role": "implementer",
        "instructions": "# Implementer\n\nDo the work.",
        "required_skills": ("project-context", "focused-verification"),
        "optional_skills": ("parallel-slicing",),
        "goal": "Deliver PR2 continuously.",
        "policy": {"max_slices": 6, "batch": {"size": 3, "hold_seconds": 900}},
        "binding": {
            "runtime": "claude-code",
            "model": "fable",
            "capabilities": ["subagents"],
        },
    }
    defaults.update(overrides)
    return RolePackageSource(**defaults)  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# Migration
# ---------------------------------------------------------------------------


def test_migration_creates_role_package_tables(database: Database) -> None:
    names = {
        str(row["name"])
        for row in database.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'"
        ).fetchall()
    }
    assert "role_package_snapshots" in names
    assert "seat_package_bindings" in names


# ---------------------------------------------------------------------------
# resolve_snapshot: determinism and hash sensitivity
# ---------------------------------------------------------------------------


def test_resolve_snapshot_is_deterministic() -> None:
    first = resolve_snapshot(_source())
    second = resolve_snapshot(_source())
    assert first.content_hash == second.content_hash
    assert first.canonical_json == second.canonical_json


def test_canonical_json_is_compact_sorted_and_schema_tagged() -> None:
    snapshot = resolve_snapshot(_source())
    assert snapshot.canonical_json.startswith('{"binding"')  # "b" sorts first
    assert ", " not in snapshot.canonical_json  # compact separators
    assert ": " not in snapshot.canonical_json
    assert '"schema":1' in snapshot.canonical_json


def test_hash_changes_with_instruction_text() -> None:
    base = resolve_snapshot(_source())
    changed = resolve_snapshot(
        _source(instructions="# Implementer\n\nDo the work now.")
    )
    assert base.content_hash != changed.content_hash


def test_hash_changes_with_skill_order() -> None:
    # Skills are an ordered manifest: later entries can refine or override
    # earlier ones, so reordering the same skill set is a behavior change
    # and must produce a different content hash, not merely a different
    # displayed list.
    base = resolve_snapshot(_source(required_skills=("a", "b")))
    reordered = resolve_snapshot(_source(required_skills=("b", "a")))
    assert base.content_hash != reordered.content_hash


def test_hash_changes_with_goal() -> None:
    base = resolve_snapshot(_source())
    changed = resolve_snapshot(_source(goal="Deliver PR2 continuously, faster."))
    assert base.content_hash != changed.content_hash


def test_hash_changes_with_policy_value() -> None:
    base = resolve_snapshot(_source())
    changed = resolve_snapshot(
        _source(policy={"max_slices": 7, "batch": {"size": 3, "hold_seconds": 900}})
    )
    assert base.content_hash != changed.content_hash


def test_hash_changes_with_binding_value() -> None:
    base = resolve_snapshot(_source())
    changed = resolve_snapshot(
        _source(
            binding={
                "runtime": "codex",
                "model": "fable",
                "capabilities": ["subagents"],
            }
        )
    )
    assert base.content_hash != changed.content_hash


def test_hash_is_insensitive_to_mapping_key_order() -> None:
    # A caller's dict/YAML-loader key order must not perturb the hash --
    # only the represented content matters.
    base = resolve_snapshot(
        _source(policy={"max_slices": 6, "batch": {"size": 3, "hold_seconds": 900}})
    )
    reordered = resolve_snapshot(
        _source(policy={"batch": {"hold_seconds": 900, "size": 3}, "max_slices": 6})
    )
    assert base.content_hash == reordered.content_hash


# ---------------------------------------------------------------------------
# provider (INFRA-215 Slice A: alternate-provider canary)
# ---------------------------------------------------------------------------


def test_provider_less_source_hash_is_unchanged_from_before_the_field_existed() -> (
    None
):
    """Regression fixture: this exact hash was computed against
    ``_source()`` (provider unset) BEFORE ``RolePackageSource.provider``
    existed. Adding the field, and hashing it only when set, must never
    perturb a provider-less source's hash -- every seat-package snapshot
    ever bound before this slice must keep resolving to this same
    content hash.
    """

    snapshot = resolve_snapshot(_source())

    assert (
        snapshot.content_hash
        == "f3af9fc2525e3df825da77c83953cfacd36746350887224acb8935d6c601b914"
    )
    assert '"provider"' not in snapshot.canonical_json


def test_provider_defaults_to_none_and_does_not_appear_in_the_hashed_material() -> (
    None
):
    source = _source()
    assert source.provider is None

    snapshot = resolve_snapshot(source)
    assert '"provider"' not in snapshot.canonical_json


def test_hash_changes_when_provider_is_set() -> None:
    without_provider = resolve_snapshot(_source())
    with_provider = resolve_snapshot(_source(provider="copilot"))

    assert without_provider.content_hash != with_provider.content_hash
    assert '"provider":"copilot"' in with_provider.canonical_json


def test_hash_changes_with_provider_value() -> None:
    base = resolve_snapshot(_source(provider="copilot"))
    changed = resolve_snapshot(_source(provider="openrouter"))
    assert base.content_hash != changed.content_hash


def test_provider_is_deterministic_alongside_other_binding_values() -> None:
    first = resolve_snapshot(_source(provider="copilot"))
    second = resolve_snapshot(_source(provider="copilot"))
    assert first.content_hash == second.content_hash
    assert first.canonical_json == second.canonical_json


def test_resolve_snapshot_rejects_unknown_role() -> None:
    with pytest.raises(ValueError):
        resolve_snapshot(_source(role="reviewer"))


# ---------------------------------------------------------------------------
# RolePackageStore.store: idempotent, immutable
# ---------------------------------------------------------------------------


def test_store_is_idempotent_and_never_updates(
    database: Database, store: RolePackageStore
) -> None:
    snapshot = resolve_snapshot(_source())
    first = store.store(snapshot)
    second = store.store(snapshot)
    assert first == second == snapshot

    rows = database.execute(
        "SELECT content_hash, package_id, role, canonical_json, created_at "
        "FROM role_package_snapshots WHERE content_hash = ?",
        (snapshot.content_hash,),
    ).fetchall()
    assert len(rows) == 1
    assert str(rows[0]["canonical_json"]) == snapshot.canonical_json


def test_stored_snapshot_is_readable_by_hash(store: RolePackageStore) -> None:
    snapshot = resolve_snapshot(_source())
    store.store(snapshot)
    fetched = store.snapshot(snapshot.content_hash)
    assert fetched == snapshot


def test_snapshot_reader_returns_none_for_unknown_hash(store: RolePackageStore) -> None:
    assert store.snapshot("0" * 64) is None


# ---------------------------------------------------------------------------
# RolePackageStore.bind: idempotent, conflict-safe
# ---------------------------------------------------------------------------


def test_bind_is_idempotent(store: RolePackageStore) -> None:
    snapshot = resolve_snapshot(_source())
    first = store.bind("seat-1", 1, snapshot)
    second = store.bind("seat-1", 1, snapshot)
    assert first == second


def test_bind_returns_seat_package_binding(store: RolePackageStore) -> None:
    snapshot = resolve_snapshot(_source())
    binding = store.bind("seat-1", 1, snapshot)
    assert isinstance(binding, SeatPackageBinding)
    assert binding.seat_id == "seat-1"
    assert binding.generation == 1
    assert binding.content_hash == snapshot.content_hash
    assert binding.bound_at


def test_bind_conflict_raises_and_leaves_original_binding_untouched(
    store: RolePackageStore,
) -> None:
    original = resolve_snapshot(_source())
    conflicting = resolve_snapshot(
        _source(instructions="# Implementer\n\nDo it differently.")
    )
    assert original.content_hash != conflicting.content_hash

    bound = store.bind("seat-1", 1, original)

    with pytest.raises(RolePackageConflict):
        store.bind("seat-1", 1, conflicting)

    assert store.bound("seat-1", 1) == bound
    # The rejected rebind must not leave the conflicting package's own
    # snapshot behind either -- the whole attempt changes nothing.
    assert store.snapshot(conflicting.content_hash) is None


def test_bound_returns_none_when_unbound(store: RolePackageStore) -> None:
    assert store.bound("seat-1", 1) is None


def test_new_generation_may_bind_a_new_hash(store: RolePackageStore) -> None:
    first_snapshot = resolve_snapshot(_source())
    second_snapshot = resolve_snapshot(_source(goal="Deliver PR2, revised policy."))

    store.bind("seat-1", 1, first_snapshot)
    second_binding = store.bind("seat-1", 2, second_snapshot)

    assert store.bound("seat-1", 1).content_hash == first_snapshot.content_hash  # type: ignore[union-attr]
    assert second_binding.content_hash == second_snapshot.content_hash


def test_history_is_ordered_by_generation(store: RolePackageStore) -> None:
    snapshot_a = resolve_snapshot(_source())
    snapshot_b = resolve_snapshot(_source(goal="Deliver PR2, variant B."))
    snapshot_c = resolve_snapshot(_source(goal="Deliver PR2, variant C."))

    # Bind out of order to prove history() sorts rather than relying on
    # insertion order.
    store.bind("seat-1", 3, snapshot_c)
    store.bind("seat-1", 1, snapshot_a)
    store.bind("seat-1", 2, snapshot_b)

    history = store.history("seat-1")
    assert [entry.generation for entry in history] == [1, 2, 3]
    assert [entry.content_hash for entry in history] == [
        snapshot_a.content_hash,
        snapshot_b.content_hash,
        snapshot_c.content_hash,
    ]


def test_history_is_empty_for_unknown_seat(store: RolePackageStore) -> None:
    assert store.history("no-such-seat") == []


def test_history_scopes_by_seat_id(store: RolePackageStore) -> None:
    snapshot = resolve_snapshot(_source())
    store.bind("seat-1", 1, snapshot)
    assert store.history("seat-2") == []


# ---------------------------------------------------------------------------
# load_source: builds a RolePackageSource from files, per the spec's YAML
# ---------------------------------------------------------------------------


def test_load_source_reads_instruction_and_goal_files(tmp_path: Path) -> None:
    (tmp_path / "prompts" / "roles").mkdir(parents=True)
    (tmp_path / "goals").mkdir()
    instructions_path = tmp_path / "prompts" / "roles" / "implementer.md"
    goal_path = tmp_path / "goals" / "continuous-project-delivery.md"
    instructions_path.write_text("# Implementer\n\nOwn the slices.", encoding="utf-8")
    goal_path.write_text("Ship PR2 continuously.", encoding="utf-8")

    source = load_source(
        tmp_path,
        package_id="pr2-implementer-v3",
        role="implementer",
        instructions_path="prompts/roles/implementer.md",
        skills={
            "required": ["project-context", "focused-verification"],
            "optional": ["parallel-slicing"],
        },
        goal_path="goals/continuous-project-delivery.md",
        policy={"max_slices": 6},
        binding={"runtime": "claude-code", "model": "fable"},
    )

    assert source.package_id == "pr2-implementer-v3"
    assert source.role == "implementer"
    assert source.instructions == "# Implementer\n\nOwn the slices."
    assert source.goal == "Ship PR2 continuously."
    assert source.required_skills == ("project-context", "focused-verification")
    assert source.optional_skills == ("parallel-slicing",)
    assert source.policy == {"max_slices": 6}
    assert source.binding == {"runtime": "claude-code", "model": "fable"}


def test_load_source_defaults_optional_skills_to_empty(tmp_path: Path) -> None:
    instructions_path = tmp_path / "instructions.md"
    goal_path = tmp_path / "goal.md"
    instructions_path.write_text("instructions", encoding="utf-8")
    goal_path.write_text("goal", encoding="utf-8")

    source = load_source(
        tmp_path,
        package_id="bounded-merger-v2",
        role="merger",
        instructions_path="instructions.md",
        skills={"required": ["independent-review", "ci-repair"]},
        goal_path="goal.md",
        policy={},
        binding={},
    )
    assert source.optional_skills == ()


def test_existing_binding_is_unaffected_when_the_source_file_later_changes(
    tmp_path: Path, store: RolePackageStore
) -> None:
    instructions_path = tmp_path / "instructions.md"
    goal_path = tmp_path / "goal.md"
    instructions_path.write_text("v1 instructions", encoding="utf-8")
    goal_path.write_text("v1 goal", encoding="utf-8")

    source = load_source(
        tmp_path,
        package_id="pr2-implementer-v3",
        role="implementer",
        instructions_path="instructions.md",
        skills={"required": ["project-context"]},
        goal_path="goal.md",
        policy={},
        binding={},
    )
    snapshot = resolve_snapshot(source)
    binding = store.bind("seat-1", 1, snapshot)

    # A caller edits the instruction file on disk after the seat is bound.
    instructions_path.write_text(
        "v2 instructions -- totally different", encoding="utf-8"
    )

    reread_source = load_source(
        tmp_path,
        package_id="pr2-implementer-v3",
        role="implementer",
        instructions_path="instructions.md",
        skills={"required": ["project-context"]},
        goal_path="goal.md",
        policy={},
        binding={},
    )
    reread_snapshot = resolve_snapshot(reread_source)

    # The file change produces a new hash on the next resolve...
    assert reread_snapshot.content_hash != snapshot.content_hash
    # ...but the seat's existing binding is untouched: it still points at
    # the exact package it was provisioned with.
    assert store.bound("seat-1", 1) == binding
    assert store.bound("seat-1", 1).content_hash == snapshot.content_hash  # type: ignore[union-attr]


# ---------------------------------------------------------------------------
# Dataclass shape sanity
# ---------------------------------------------------------------------------


def test_snapshot_is_a_frozen_dataclass_like_value() -> None:
    snapshot = resolve_snapshot(_source())
    assert isinstance(snapshot, RolePackageSnapshot)
    with pytest.raises(Exception):  # noqa: B017 - either FrozenInstanceError or AttributeError
        snapshot.content_hash = "x"  # type: ignore[misc]


# ---------------------------------------------------------------------------
# Candidate attribution (INFRA-215 Task 2, narrowed)
# ---------------------------------------------------------------------------


def test_migration_creates_candidate_attributions_table(database: Database) -> None:
    names = {
        str(row["name"])
        for row in database.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'"
        ).fetchall()
    }
    assert "candidate_attributions" in names


def test_policy_hash_is_deterministic_and_key_order_insensitive() -> None:
    first = policy_hash({"experiment": "pr2", "max_slices": 6})
    second = policy_hash({"max_slices": 6, "experiment": "pr2"})
    assert first == second

    different = policy_hash({"max_slices": 7, "experiment": "pr2"})
    assert different != first


def test_record_attribution_returns_the_submitted_candidate_sha(
    database: Database, store: RolePackageStore
) -> None:
    with database.transaction() as connection:
        recorded = store.record_attribution(
            connection,
            candidate_sha="c" * 40,
            project_key="demo",
            issue_id="ENG-9",
            context=None,
            implementer_seat=None,
            merger_seat=None,
        )
    assert recorded.as_dict()["candidate_sha"] == "c" * 40


def test_record_attribution_without_context_leaves_nullable_fields_none(
    database: Database, store: RolePackageStore
) -> None:
    with database.transaction() as connection:
        recorded = store.record_attribution(
            connection,
            candidate_sha="c" * 40,
            project_key="demo",
            issue_id="ENG-9",
            context=None,
            implementer_seat=None,
            merger_seat=None,
        )
    assert isinstance(recorded, CandidateAttribution)
    assert recorded.candidate_sha == "c" * 40
    assert recorded.project_key == "demo"
    assert recorded.issue_id == "ENG-9"
    assert recorded.software_revision is None
    assert recorded.policy_hash is None
    assert recorded.experiment_id is None
    assert recorded.variant_id is None
    assert recorded.implementer_package_hash is None
    assert recorded.merger_package_hash is None
    assert recorded.recorded_at


def test_record_attribution_without_a_provenance_row_ignores_context_and_bound_seats(
    database: Database, store: RolePackageStore
) -> None:
    """INFRA-215 (legacy-unknown): with NO ``candidate_provenance`` row
    for this candidate, ``context`` and REAL, bound seats are still
    never used -- there is no trustworthy historical evidence of what
    produced this candidate, so every origin field is recorded
    ``None`` and ``attribution_source`` is ``'unknown'``, exactly as
    if none of these arguments had been supplied at all."""

    implementer_snapshot = resolve_snapshot(_source(role="implementer"))
    merger_snapshot = resolve_snapshot(
        _source(
            package_id="bounded-merger-v2",
            role="merger",
            required_skills=("independent-review",),
            optional_skills=(),
        )
    )
    store.bind("implementer-seat-1", 1, implementer_snapshot)
    store.bind("merger-seat-1", 1, merger_snapshot)

    policy = {"experiment": "pr2-throughput", "max_slices": 6}
    context = AttributionContext(
        software_revision="a1b2c3d",
        policy=policy,
        experiment_id="exp-pr2-throughput",
        variant_id="variant-b",
    )

    with database.transaction() as connection:
        recorded = store.record_attribution(
            connection,
            candidate_sha="d" * 40,
            project_key="demo",
            issue_id="ENG-10",
            context=context,
            implementer_seat=("implementer-seat-1", 1),
            merger_seat=("merger-seat-1", 1),
        )

    assert recorded.attribution_source == "unknown"
    assert recorded.software_revision is None
    assert recorded.policy_hash is None
    assert recorded.experiment_id is None
    assert recorded.variant_id is None
    assert recorded.implementer_package_hash is None
    assert recorded.merger_package_hash is None


def test_record_attribution_without_a_provenance_row_ignores_an_unbound_seat_too(
    database: Database, store: RolePackageStore
) -> None:
    """Same legacy-unknown shape as the bound-seat case above --
    whether a supplied seat happens to be bound or not is irrelevant,
    because seats are never even looked up on this path."""

    with database.transaction() as connection:
        recorded = store.record_attribution(
            connection,
            candidate_sha="e" * 40,
            project_key="demo",
            issue_id="ENG-11",
            context=None,
            implementer_seat=("never-bound-seat", 1),
            merger_seat=None,
        )
    assert recorded.attribution_source == "unknown"
    assert recorded.implementer_package_hash is None
    assert recorded.merger_package_hash is None


def test_record_attribution_is_idempotent(
    database: Database, store: RolePackageStore
) -> None:
    with database.transaction() as connection:
        first = store.record_attribution(
            connection,
            candidate_sha="f" * 40,
            project_key="demo",
            issue_id="ENG-12",
            context=None,
            implementer_seat=None,
            merger_seat=None,
        )
    with database.transaction() as connection:
        second = store.record_attribution(
            connection,
            candidate_sha="f" * 40,
            project_key="demo",
            issue_id="ENG-12",
            context=None,
            implementer_seat=None,
            merger_seat=None,
        )
    assert first == second

    rows = database.execute(
        "SELECT * FROM candidate_attributions WHERE candidate_sha = ?",
        ("f" * 40,),
    ).fetchall()
    assert len(rows) == 1


def test_record_attribution_without_a_provenance_row_never_conflicts_on_context_alone(
    database: Database, store: RolePackageStore
) -> None:
    """INFRA-215 (legacy-unknown): the legacy path is now fully
    deterministic per key -- it reads nothing but the absence of a
    ``candidate_provenance`` row -- so recording the SAME key twice
    with DIFFERENT ``context`` values can never conflict; both resolve
    to the identical all-``None``/``'unknown'`` shape."""

    original = AttributionContext(
        software_revision="a1b2c3d",
        policy=None,
        experiment_id=None,
        variant_id=None,
    )
    conflicting = AttributionContext(
        software_revision="zzzzzzz",
        policy=None,
        experiment_id=None,
        variant_id=None,
    )
    with database.transaction() as connection:
        recorded = store.record_attribution(
            connection,
            candidate_sha="a" * 40,
            project_key="demo",
            issue_id="ENG-13",
            context=original,
            implementer_seat=None,
            merger_seat=None,
        )

    with database.transaction() as connection:
        second = store.record_attribution(
            connection,
            candidate_sha="a" * 40,
            project_key="demo",
            issue_id="ENG-13",
            context=conflicting,
            implementer_seat=None,
            merger_seat=None,
        )

    assert second == recorded
    assert store.attribution("a" * 40, "demo", "ENG-13") == recorded


def test_record_attribution_conflicts_across_a_provenance_transition(
    database: Database, store: RolePackageStore
) -> None:
    """A genuine conflict on ``record_attribution`` still exists: a
    candidate already attributed ``'unknown'`` (no provenance row at
    the time) that later gains a ``candidate_provenance`` row resolves
    DIFFERENTLY on a second call -- that second call must still raise
    rather than silently overwrite the original ``'unknown'`` record."""

    with database.transaction() as connection:
        recorded = store.record_attribution(
            connection,
            candidate_sha="a" * 40,
            project_key="demo",
            issue_id="ENG-13",
            context=None,
            implementer_seat=None,
            merger_seat=None,
        )
    assert recorded.attribution_source == "unknown"

    implementer_snapshot, merger_snapshot = _bound_snapshots(store)
    with database.transaction() as connection:
        store.record_provenance_in(
            connection,
            candidate_sha="a" * 40,
            project_key="demo",
            issue_id="ENG-13",
            event_id="evt-13",
            implementer_seat_id="cell-1",
            implementer_generation=1,
            implementer_package_hash=implementer_snapshot.content_hash,
            merger_thread_id="thr_sol",
            merger_generation=1,
            merger_package_hash=merger_snapshot.content_hash,
            software_revision="a1b2c3d",
            policy_hash="deadbeef",
            experiment_id="exp-1",
            variant_id="variant-a",
        )

        with pytest.raises(RolePackageConflict):
            store.record_attribution(
                connection,
                candidate_sha="a" * 40,
                project_key="demo",
                issue_id="ENG-13",
                context=None,
                implementer_seat=None,
                merger_seat=None,
            )

    assert store.attribution("a" * 40, "demo", "ENG-13") == recorded


def test_attribution_reader_returns_none_for_unknown_key(
    store: RolePackageStore,
) -> None:
    assert store.attribution("0" * 40, "demo", "ENG-404") is None


def test_attributions_for_project_lists_recorded_rows(
    database: Database, store: RolePackageStore
) -> None:
    with database.transaction() as connection:
        store.record_attribution(
            connection,
            candidate_sha="b" * 40,
            project_key="demo",
            issue_id="ENG-14",
            context=None,
            implementer_seat=None,
            merger_seat=None,
        )
    with database.transaction() as connection:
        store.record_attribution(
            connection,
            candidate_sha="c" * 40,
            project_key="other",
            issue_id="ENG-15",
            context=None,
            implementer_seat=None,
            merger_seat=None,
        )

    demo_rows = store.attributions_for_project("demo")
    assert [row.candidate_sha for row in demo_rows] == ["b" * 40]
    assert store.attributions_for_project("no-such-project") == []


def test_candidate_attribution_as_dict_shape() -> None:
    attribution = CandidateAttribution(
        candidate_sha="c" * 40,
        project_key="demo",
        issue_id="ENG-9",
        software_revision=None,
        policy_hash=None,
        experiment_id=None,
        variant_id=None,
        implementer_package_hash=None,
        merger_package_hash=None,
        attribution_source="unknown",
        recorded_at="2026-09-06T00:00:00+00:00",
    )
    assert attribution.as_dict() == {
        "candidate_sha": "c" * 40,
        "project_key": "demo",
        "issue_id": "ENG-9",
        "software_revision": None,
        "policy_hash": None,
        "experiment_id": None,
        "variant_id": None,
        "implementer_package_hash": None,
        "merger_package_hash": None,
        "attribution_source": "unknown",
        "recorded_at": "2026-09-06T00:00:00+00:00",
    }


# ---------------------------------------------------------------------------
# Candidate provenance (INFRA-215, prospective capture)
# ---------------------------------------------------------------------------


def test_migration_creates_candidate_provenance_table(database: Database) -> None:
    names = {
        str(row["name"])
        for row in database.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'"
        ).fetchall()
    }
    assert "candidate_provenance" in names


def _bound_snapshots(
    store: RolePackageStore,
) -> tuple[RolePackageSnapshot, RolePackageSnapshot]:
    implementer_snapshot = resolve_snapshot(_source(role="implementer"))
    merger_snapshot = resolve_snapshot(
        _source(
            package_id="bounded-merger-v2",
            role="merger",
            required_skills=("independent-review",),
            optional_skills=(),
        )
    )
    store.bind("cell-1", 1, implementer_snapshot)
    store.bind("thr_sol", 1, merger_snapshot)
    return implementer_snapshot, merger_snapshot


def test_record_provenance_is_captured_when_every_identity_resolves(
    database: Database, store: RolePackageStore
) -> None:
    implementer_snapshot, merger_snapshot = _bound_snapshots(store)
    with database.transaction() as connection:
        recorded = store.record_provenance_in(
            connection,
            candidate_sha="a" * 40,
            project_key="demo",
            issue_id="ENG-9",
            event_id="evt-1",
            implementer_seat_id="cell-1",
            implementer_generation=1,
            implementer_package_hash=implementer_snapshot.content_hash,
            merger_thread_id="thr_sol",
            merger_generation=1,
            merger_package_hash=merger_snapshot.content_hash,
            software_revision="a1b2c3d",
            policy_hash="deadbeef",
            experiment_id="exp-1",
            variant_id="variant-a",
        )
    assert recorded.capture_state == "captured"
    assert recorded.implementer_package_hash == implementer_snapshot.content_hash
    assert recorded.merger_package_hash == merger_snapshot.content_hash
    assert recorded.experiment_id == "exp-1"
    assert recorded.variant_id == "variant-a"
    assert store.provenance("a" * 40, "demo", "ENG-9") == recorded


def test_record_provenance_is_partial_when_software_revision_is_missing(
    database: Database, store: RolePackageStore
) -> None:
    """Every one of the ten fields is required for ``'captured'`` --
    not just the six seat/package identity fields."""

    implementer_snapshot, merger_snapshot = _bound_snapshots(store)
    with database.transaction() as connection:
        recorded = store.record_provenance_in(
            connection,
            candidate_sha="z" * 40,
            project_key="demo",
            issue_id="ENG-90",
            event_id="evt-90",
            implementer_seat_id="cell-1",
            implementer_generation=1,
            implementer_package_hash=implementer_snapshot.content_hash,
            merger_thread_id="thr_sol",
            merger_generation=1,
            merger_package_hash=merger_snapshot.content_hash,
            software_revision=None,
            policy_hash="deadbeef",
            experiment_id="exp-1",
            variant_id="variant-a",
        )
    assert recorded.capture_state == "partial"


def test_record_provenance_is_partial_when_merger_identity_is_missing(
    database: Database, store: RolePackageStore
) -> None:
    implementer_snapshot, _ = _bound_snapshots(store)
    with database.transaction() as connection:
        recorded = store.record_provenance_in(
            connection,
            candidate_sha="b" * 40,
            project_key="demo",
            issue_id="ENG-10",
            event_id="evt-2",
            implementer_seat_id="cell-1",
            implementer_generation=1,
            implementer_package_hash=implementer_snapshot.content_hash,
            merger_thread_id=None,
            merger_generation=None,
            merger_package_hash=None,
        )
    assert recorded.capture_state == "partial"
    assert recorded.merger_package_hash is None


def test_record_provenance_is_a_noop_for_identical_values(
    database: Database, store: RolePackageStore
) -> None:
    implementer_snapshot, merger_snapshot = _bound_snapshots(store)
    with database.transaction() as connection:
        first = store.record_provenance_in(
            connection,
            candidate_sha="c" * 40,
            project_key="demo",
            issue_id="ENG-11",
            event_id="evt-3",
            implementer_seat_id="cell-1",
            implementer_generation=1,
            implementer_package_hash=implementer_snapshot.content_hash,
            merger_thread_id="thr_sol",
            merger_generation=1,
            merger_package_hash=merger_snapshot.content_hash,
        )
        second = store.record_provenance_in(
            connection,
            candidate_sha="c" * 40,
            project_key="demo",
            issue_id="ENG-11",
            event_id="evt-3",
            implementer_seat_id="cell-1",
            implementer_generation=1,
            implementer_package_hash=implementer_snapshot.content_hash,
            merger_thread_id="thr_sol",
            merger_generation=1,
            merger_package_hash=merger_snapshot.content_hash,
        )
    assert first == second


def test_record_provenance_conflict_raises_and_leaves_original_untouched(
    database: Database, store: RolePackageStore
) -> None:
    """A genuinely DIFFERENT implementer identity for the same candidate
    sha is still refused outright -- INFRA-340 narrows the conflict
    predicate to identity, but never removes it."""

    implementer_snapshot, merger_snapshot = _bound_snapshots(store)
    other_implementer_snapshot = resolve_snapshot(
        _source(package_id="pr2-implementer-v4")
    )
    store.bind("cell-2", 1, other_implementer_snapshot)
    with database.transaction() as connection:
        original = store.record_provenance_in(
            connection,
            candidate_sha="d" * 40,
            project_key="demo",
            issue_id="ENG-12",
            event_id="evt-4",
            implementer_seat_id="cell-1",
            implementer_generation=1,
            implementer_package_hash=implementer_snapshot.content_hash,
            merger_thread_id="thr_sol",
            merger_generation=1,
            merger_package_hash=merger_snapshot.content_hash,
        )
        with pytest.raises(RolePackageConflict):
            store.record_provenance_in(
                connection,
                candidate_sha="d" * 40,
                project_key="demo",
                issue_id="ENG-12",
                event_id="evt-4-different",
                implementer_seat_id="cell-2",
                implementer_generation=1,
                implementer_package_hash=other_implementer_snapshot.content_hash,
                merger_thread_id="thr_sol",
                merger_generation=1,
                merger_package_hash=merger_snapshot.content_hash,
            )
    assert store.provenance("d" * 40, "demo", "ENG-12") == original


def test_record_provenance_same_identity_new_event_is_an_attempt_not_a_conflict(
    database: Database, store: RolePackageStore
) -> None:
    """INFRA-340 (same-SHA retry regression): a fresh emission of the
    SAME candidate sha by the SAME implementer seat -- e.g. an
    operator's ``candidate submit`` retry after the orchestrator's own
    runtime advanced -- is a new delivery ATTEMPT, not a conflict. The
    original provenance stays canonical and unchanged; the retry's
    event id and attempt-scoped context are recorded additively."""

    implementer_snapshot, merger_snapshot = _bound_snapshots(store)
    with database.transaction() as connection:
        original = store.record_provenance_in(
            connection,
            candidate_sha="3219040cf4ebf0a9b8ab58599f5d866ecbb555c0",
            project_key="demo",
            issue_id="INFRA-346",
            event_id="fable_ready-infra-346-3219040cf4eb-20260915T074443",
            implementer_seat_id="cell-1",
            implementer_generation=1,
            implementer_package_hash=implementer_snapshot.content_hash,
            merger_thread_id="thr_sol",
            merger_generation=1,
            merger_package_hash=merger_snapshot.content_hash,
            software_revision="c90655a",
            policy_hash="deadbeef",
            experiment_id="exp-1",
            variant_id="variant-a",
        )

        retried = store.record_provenance_in(
            connection,
            candidate_sha="3219040cf4ebf0a9b8ab58599f5d866ecbb555c0",
            project_key="demo",
            issue_id="INFRA-346",
            event_id="fable_ready-infra-346-3219040cf4eb-20260915T081430",
            implementer_seat_id="cell-1",
            implementer_generation=1,
            implementer_package_hash=implementer_snapshot.content_hash,
            merger_thread_id="thr_sol",
            merger_generation=1,
            merger_package_hash=merger_snapshot.content_hash,
            software_revision="fc677d6",
            policy_hash="deadbeef",
            experiment_id="exp-1",
            variant_id="variant-a",
        )

    # The canonical row is unchanged -- never rewritten to the retry's
    # event id or software revision.
    assert retried == original
    assert original.event_id == (
        "fable_ready-infra-346-3219040cf4eb-20260915T074443"
    )
    assert original.software_revision == "c90655a"
    assert store.provenance(
        "3219040cf4ebf0a9b8ab58599f5d866ecbb555c0", "demo", "INFRA-346"
    ) == original

    attempts = store.attempts(
        "3219040cf4ebf0a9b8ab58599f5d866ecbb555c0", "demo", "INFRA-346"
    )
    assert [attempt.event_id for attempt in attempts] == [
        "fable_ready-infra-346-3219040cf4eb-20260915T074443",
        "fable_ready-infra-346-3219040cf4eb-20260915T081430",
    ]
    assert attempts[0].software_revision == "c90655a"
    assert attempts[1].software_revision == "fc677d6"


def test_record_provenance_attempt_is_idempotent_for_the_same_event(
    database: Database, store: RolePackageStore
) -> None:
    implementer_snapshot, merger_snapshot = _bound_snapshots(store)
    with database.transaction() as connection:
        store.record_provenance_in(
            connection,
            candidate_sha="e" * 40,
            project_key="demo",
            issue_id="ENG-77",
            event_id="evt-77",
            implementer_seat_id="cell-1",
            implementer_generation=1,
            implementer_package_hash=implementer_snapshot.content_hash,
            merger_thread_id="thr_sol",
            merger_generation=1,
            merger_package_hash=merger_snapshot.content_hash,
        )
        # A genuine replay of the exact same event: identical resolved
        # values, same event id -- the no-op branch -- must not grow
        # the attempt history.
        store.record_provenance_in(
            connection,
            candidate_sha="e" * 40,
            project_key="demo",
            issue_id="ENG-77",
            event_id="evt-77",
            implementer_seat_id="cell-1",
            implementer_generation=1,
            implementer_package_hash=implementer_snapshot.content_hash,
            merger_thread_id="thr_sol",
            merger_generation=1,
            merger_package_hash=merger_snapshot.content_hash,
        )
    assert len(store.attempts("e" * 40, "demo", "ENG-77")) == 1


def test_attempts_orders_by_rowid_when_recorded_at_ties(
    database: Database,
) -> None:
    """``RolePackageStore.attempts``' read invariant (INFRA-340 Sol
    correction e64b01cc): migration 0107's backfill and a fast-clock
    retry can legitimately share an identical ``recorded_at`` --
    ``attempts()`` orders by ``recorded_at ASC, rowid ASC``, so the
    EARLIER-inserted row is always returned first even when timestamps
    collide. This is what keeps a backfilled original capture ahead of
    any later attempt on an upgraded database."""

    from datetime import UTC, datetime

    frozen = datetime(2026, 9, 15, tzinfo=UTC)
    store = RolePackageStore(database, now=lambda: frozen)
    implementer_snapshot, merger_snapshot = _bound_snapshots(store)
    with database.transaction() as connection:
        store.record_provenance_in(
            connection,
            candidate_sha="f" * 40,
            project_key="demo",
            issue_id="ENG-88",
            event_id="evt-original",
            implementer_seat_id="cell-1",
            implementer_generation=1,
            implementer_package_hash=implementer_snapshot.content_hash,
            merger_thread_id="thr_sol",
            merger_generation=1,
            merger_package_hash=merger_snapshot.content_hash,
        )
        store.record_provenance_in(
            connection,
            candidate_sha="f" * 40,
            project_key="demo",
            issue_id="ENG-88",
            event_id="evt-retry",
            implementer_seat_id="cell-1",
            implementer_generation=1,
            implementer_package_hash=implementer_snapshot.content_hash,
            merger_thread_id="thr_sol",
            merger_generation=1,
            merger_package_hash=merger_snapshot.content_hash,
            software_revision="advanced",
        )

    attempts = store.attempts("f" * 40, "demo", "ENG-88")
    assert attempts[0].recorded_at == attempts[1].recorded_at == frozen.isoformat()
    assert [attempt.event_id for attempt in attempts] == [
        "evt-original",
        "evt-retry",
    ]


def test_record_provenance_standalone_wrapper_opens_its_own_transaction(
    store: RolePackageStore,
) -> None:
    implementer_snapshot, merger_snapshot = _bound_snapshots(store)
    recorded = store.record_provenance(
        candidate_sha="e" * 40,
        project_key="demo",
        issue_id="ENG-13",
        event_id="evt-5",
        implementer_seat_id="cell-1",
        implementer_generation=1,
        implementer_package_hash=implementer_snapshot.content_hash,
        merger_thread_id="thr_sol",
        merger_generation=1,
        merger_package_hash=merger_snapshot.content_hash,
        software_revision="a1b2c3d",
        policy_hash="deadbeef",
        experiment_id="exp-1",
        variant_id="variant-a",
    )
    assert recorded.capture_state == "captured"
    assert store.provenance("e" * 40, "demo", "ENG-13") == recorded


def test_provenance_reader_returns_none_for_unknown_key(
    store: RolePackageStore,
) -> None:
    assert store.provenance("f" * 40, "demo", "ENG-99") is None


# ---------------------------------------------------------------------------
# Attribution prefers provenance over legacy inference (INFRA-215)
# ---------------------------------------------------------------------------


def test_record_attribution_prefers_a_captured_provenance_row(
    database: Database, store: RolePackageStore
) -> None:
    implementer_snapshot, merger_snapshot = _bound_snapshots(store)
    # A different implementer/merger snapshot bound to a DIFFERENT seat,
    # to prove the legacy ``implementer_seat``/``merger_seat`` arguments
    # below are ignored outright once a provenance row exists.
    decoy_snapshot = resolve_snapshot(_source(package_id="decoy-v1"))
    store.bind("decoy-seat", 1, decoy_snapshot)

    with database.transaction() as connection:
        store.record_provenance_in(
            connection,
            candidate_sha="a" * 40,
            project_key="demo",
            issue_id="ENG-20",
            event_id="evt-20",
            implementer_seat_id="cell-1",
            implementer_generation=1,
            implementer_package_hash=implementer_snapshot.content_hash,
            merger_thread_id="thr_sol",
            merger_generation=1,
            merger_package_hash=merger_snapshot.content_hash,
            software_revision="emitted-sha",
            policy_hash="emitted-policy-hash",
            experiment_id="exp-emitted",
            variant_id="variant-emitted",
        )
        # A DIFFERENT, drifted review-time context -- must be ignored
        # outright for every one of software_revision/policy/experiment/
        # variant, exactly like the decoy seats above are ignored for
        # the two package hashes.
        drifted_context = AttributionContext(
            software_revision="review-time-sha",
            policy={"drifted": True},
            experiment_id="exp-drifted",
            variant_id="variant-drifted",
        )
        recorded = store.record_attribution(
            connection,
            candidate_sha="a" * 40,
            project_key="demo",
            issue_id="ENG-20",
            context=drifted_context,
            implementer_seat=("decoy-seat", 1),
            merger_seat=("decoy-seat", 1),
        )

    assert recorded.attribution_source == "provenance"
    assert recorded.implementer_package_hash == implementer_snapshot.content_hash
    assert recorded.merger_package_hash == merger_snapshot.content_hash
    assert recorded.implementer_package_hash != decoy_snapshot.content_hash
    assert recorded.software_revision == "emitted-sha"
    assert recorded.policy_hash == "emitted-policy-hash"
    assert recorded.experiment_id == "exp-emitted"
    assert recorded.variant_id == "variant-emitted"


def test_record_attribution_without_a_provenance_row_stays_unknown(
    database: Database, store: RolePackageStore
) -> None:
    with database.transaction() as connection:
        recorded = store.record_attribution(
            connection,
            candidate_sha="b" * 40,
            project_key="demo",
            issue_id="ENG-21",
            context=None,
            implementer_seat=None,
            merger_seat=None,
        )
    assert recorded.attribution_source == "unknown"


def test_record_attribution_refuses_a_partial_provenance_row(
    database: Database, store: RolePackageStore
) -> None:
    implementer_snapshot, _ = _bound_snapshots(store)
    with database.transaction() as connection:
        store.record_provenance_in(
            connection,
            candidate_sha="c" * 40,
            project_key="demo",
            issue_id="ENG-22",
            event_id="evt-22",
            implementer_seat_id="cell-1",
            implementer_generation=1,
            implementer_package_hash=implementer_snapshot.content_hash,
            merger_thread_id=None,
            merger_generation=None,
            merger_package_hash=None,
        )
        with pytest.raises(AttributionIncomplete):
            store.record_attribution(
                connection,
                candidate_sha="c" * 40,
                project_key="demo",
                issue_id="ENG-22",
                context=None,
                implementer_seat=None,
                merger_seat=None,
            )
    # The refusal never recorded a candidate_attributions row at all --
    # a null/ambiguous producer identity is never persisted as if it
    # were trustworthy.
    assert store.attribution("c" * 40, "demo", "ENG-22") is None


def test_record_attribution_refuses_a_captured_row_with_an_ambiguous_null_hash(
    database: Database, store: RolePackageStore
) -> None:
    """Defensive: even if a ``candidate_provenance`` row's own
    ``capture_state`` were somehow ``'captured'`` while a package hash
    is null (never possible through ``record_provenance_in`` itself,
    which computes ``capture_state`` from exactly this nullability),
    ``record_attribution`` refuses on the null hash directly rather
    than trusting the stored label."""

    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO candidate_provenance("
            "project_key, issue_id, candidate_sha, event_id, "
            "implementer_seat_id, implementer_generation, "
            "implementer_package_hash, merger_thread_id, merger_generation, "
            "merger_package_hash, software_revision, policy_hash, "
            "capture_state, captured_at) VALUES ("
            "'demo', 'ENG-23', ?, 'evt-23', 'cell-1', 1, NULL, "
            "'thr_sol', 1, NULL, NULL, NULL, 'captured', 't0')",
            ("d" * 40,),
        )
        with pytest.raises(AttributionIncomplete):
            store.record_attribution(
                connection,
                candidate_sha="d" * 40,
                project_key="demo",
                issue_id="ENG-23",
                context=None,
                implementer_seat=None,
                merger_seat=None,
            )
    assert store.attribution("d" * 40, "demo", "ENG-23") is None


def test_candidate_provenance_as_dict_shape() -> None:
    provenance = CandidateProvenance(
        candidate_sha="a" * 40,
        project_key="demo",
        issue_id="ENG-9",
        event_id="evt-1",
        implementer_seat_id=None,
        implementer_generation=None,
        implementer_package_hash=None,
        merger_thread_id=None,
        merger_generation=None,
        merger_package_hash=None,
        software_revision=None,
        policy_hash=None,
        experiment_id=None,
        variant_id=None,
        capture_state="partial",
        captured_at="2026-09-06T00:00:00+00:00",
    )
    assert provenance.as_dict() == {
        "candidate_sha": "a" * 40,
        "project_key": "demo",
        "issue_id": "ENG-9",
        "event_id": "evt-1",
        "implementer_seat_id": None,
        "implementer_generation": None,
        "implementer_package_hash": None,
        "merger_thread_id": None,
        "merger_generation": None,
        "merger_package_hash": None,
        "software_revision": None,
        "policy_hash": None,
        "experiment_id": None,
        "variant_id": None,
        "capture_state": "partial",
        "captured_at": "2026-09-06T00:00:00+00:00",
    }


# --- INFRA-293: the typed implementer-provenance gate ------------------------


def _record(store: RolePackageStore, sha: str, **fields: object) -> None:
    store.record_provenance(
        candidate_sha=sha,
        project_key="demo",
        issue_id="ENG-9",
        event_id=f"evt-{sha[:6]}",
        **fields,  # type: ignore[arg-type]
    )


def _complete_fields(store: RolePackageStore) -> dict[str, object]:
    implementer = resolve_snapshot(_source(role="implementer"))
    merger = resolve_snapshot(
        _source(package_id="bounded-merger-v2", role="merger")
    )
    store.bind("cell-1", 3, implementer)
    store.bind("thr_sol", 1, merger)
    return {
        "implementer_seat_id": "cell-1",
        "implementer_generation": 3,
        "implementer_package_hash": implementer.content_hash,
        "merger_thread_id": "thr_sol",
        "merger_generation": 1,
        "merger_package_hash": merger.content_hash,
        "software_revision": "a1b2c3d",
        "policy_hash": "p" * 64,
        "experiment_id": "exp-1",
        "variant_id": "variant-a",
    }


def test_provenance_gate_passes_a_fully_captured_candidate(
    database: Database, store: RolePackageStore
) -> None:
    _record(store, "a" * 40, **_complete_fields(store))

    assert (
        implementer_provenance_blocker(
            database, project_key="demo", issue_id="ENG-9", candidate_sha="a" * 40
        )
        is None
    )


@pytest.mark.parametrize("dropped", REQUIRED_IMPLEMENTER_PROVENANCE)
def test_provenance_gate_blocks_a_partial_candidate_naming_the_missing_field(
    database: Database, store: RolePackageStore, dropped: str
) -> None:
    """INFRA-293: the incident shape -- a durable row whose immutable
    implementer identity is incomplete -- is a typed ``provenance_partial``
    blocker that names exactly the absent field(s) and the one supported
    recovery, and it raises at any boundary that requires the gate."""

    fields = _complete_fields(store)
    fields[dropped] = None
    _record(store, "b" * 40, **fields)

    blocker = implementer_provenance_blocker(
        database, project_key="demo", issue_id="ENG-9", candidate_sha="b" * 40
    )

    assert blocker is not None
    assert blocker.reason_code == PROVENANCE_PARTIAL
    assert blocker.capture_state == "partial"
    assert blocker.missing_fields == (dropped,)
    assert "successor candidate" in blocker.recovery
    assert blocker.as_dict()["missing_fields"] == [dropped]
    with (
        database.transaction() as connection,
        pytest.raises(ProvenanceIncomplete) as raised,
    ):
        require_implementer_provenance_in(
            connection, project_key="demo", issue_id="ENG-9", candidate_sha="b" * 40
        )
    assert raised.value.reason_code == PROVENANCE_PARTIAL
    assert raised.value.blocker == blocker


def test_provenance_gate_blocks_the_incident_row_with_every_implementer_field_null(
    database: Database, store: RolePackageStore
) -> None:
    """The live INFRA-276 shape: ``capture_state = partial`` with all three
    implementer fields NULL."""

    _record(store, "c" * 40, software_revision="a1b2c3d")

    blocker = implementer_provenance_blocker(
        database, project_key="demo", issue_id="ENG-9", candidate_sha="c" * 40
    )

    assert blocker is not None
    assert blocker.reason_code == PROVENANCE_PARTIAL
    assert blocker.missing_fields == REQUIRED_IMPLEMENTER_PROVENANCE


def test_provenance_gate_blocks_a_rowless_candidate_at_every_boundary(
    database: Database, store: RolePackageStore
) -> None:
    """Sol correction fdcbbeb4 C01: absence is not evidence of a safe
    legacy exception. No row at all is the typed ``provenance_missing``
    blocker whether or not the caller asks for a row explicitly."""

    for require_row in (False, True):
        blocker = implementer_provenance_blocker(
            database,
            project_key="demo",
            issue_id="ENG-9",
            candidate_sha="d" * 40,
            require_row=require_row,
        )
        assert blocker is not None
        assert blocker.reason_code == PROVENANCE_MISSING
        assert blocker.capture_state is None
        assert blocker.missing_fields == REQUIRED_IMPLEMENTER_PROVENANCE
        assert "successor candidate" in blocker.recovery


def test_provenance_gate_never_mutates_the_write_once_row(
    database: Database, store: RolePackageStore
) -> None:
    _record(store, "e" * 40)
    before = store.provenance("e" * 40, "demo", "ENG-9")

    implementer_provenance_blocker(
        database, project_key="demo", issue_id="ENG-9", candidate_sha="e" * 40
    )

    assert store.provenance("e" * 40, "demo", "ENG-9") == before
    assert database.scalar("SELECT count(*) FROM candidate_provenance") == 1



def test_store_in_writes_through_the_callers_transaction(
    store: RolePackageStore, database: Database
) -> None:
    """INFRA-304: a caller that must record a package identity atomically
    with the durable fact naming it persists the snapshot through its OWN
    transaction. The write is visible inside that transaction, commits
    with it, and is idempotent exactly like :meth:`store`."""

    snapshot = resolve_snapshot(_source())

    with database.transaction() as connection:
        returned = store.store_in(connection, snapshot)
        assert returned == snapshot
        # Visible to the caller's own transaction before it commits.
        assert connection.execute(
            "SELECT count(*) FROM role_package_snapshots WHERE content_hash = ?",
            (snapshot.content_hash,),
        ).fetchone()[0] == 1
        # Idempotent: the same hash twice writes one row.
        store.store_in(connection, snapshot)

    assert store.snapshot(snapshot.content_hash) == snapshot
    assert database.scalar(
        "SELECT count(*) FROM role_package_snapshots WHERE content_hash = ?",
        (snapshot.content_hash,),
    ) == 1


def test_store_in_rolls_back_with_the_callers_transaction(
    store: RolePackageStore, database: Database
) -> None:
    """The snapshot is not durable unless the caller's transaction commits
    -- the whole point of the connection-scoped form."""

    snapshot = resolve_snapshot(_source(package_id="rolled-back-v1"))

    with (
        pytest.raises(RuntimeError),
        database.transaction() as connection,
    ):
        store.store_in(connection, snapshot)
        raise RuntimeError("caller fails after the package write")

    assert store.snapshot(snapshot.content_hash) is None


# ---------------------------------------------------------------------------
# Continuation lineage (INFRA-304, Sol correction ce7bed08)
# ---------------------------------------------------------------------------


def test_continuation_seat_id_cannot_collide_with_a_launch_seat_id() -> None:
    """The lineage id is derived, never a bare durable identifier, so an
    appended continuation binding can never shadow or pre-empt the next
    REAL seat generation of the same cell/thread."""

    lineage = continuation_seat_id("cell-1", 3)

    assert lineage != "cell-1"
    assert lineage.startswith("cell-1@3")
    assert "#" in lineage
    # Every generation of one seat has its OWN lineage.
    assert continuation_seat_id("cell-1", 4) != lineage


def test_operative_is_the_launch_binding_until_a_continuation_adopts(
    store: RolePackageStore,
) -> None:
    """Normal success (nothing adopted yet): a generation operates under
    exactly the package it was launched with, and asking wrote nothing."""

    launch = resolve_snapshot(_source())
    store.bind("cell-1", 1, launch)

    operative = store.operative("cell-1", 1)

    assert operative is not None
    assert operative.content_hash == launch.content_hash
    assert operative.seat_id == "cell-1"
    assert store.continuation_history("cell-1", 1) == []


def test_operative_is_none_for_a_genuinely_unbound_seat(
    store: RolePackageStore,
) -> None:
    assert store.operative("cell-unbound", 7) is None
    assert store.continuation_history("cell-unbound", 7) == []


def test_adopt_continuation_appends_without_rewriting_the_launch_binding(
    store: RolePackageStore, database: Database
) -> None:
    """Normal success: the adopted package becomes operative as an
    APPENDED successor, while the launch binding stays byte-identical --
    and the next real generation's own namespace is left free."""

    launch = resolve_snapshot(_source())
    launch_binding = store.bind("cell-1", 1, launch)
    adopted = resolve_snapshot(_source(instructions="# Implementer\n\nNew rules."))

    with database.transaction() as connection:
        result = store.adopt_continuation_in(connection, "cell-1", 1, adopted)

    assert result.content_hash == adopted.content_hash
    assert store.operative("cell-1", 1).content_hash == adopted.content_hash
    # The launch binding is untouched, including its original timestamp.
    still = store.bound("cell-1", 1)
    assert still == launch_binding
    assert still.content_hash == launch.content_hash
    # Nothing was written into the seat's own generation namespace, so a
    # later rotation to generation 2 is still free to bind whatever it
    # resolves.
    assert store.bound("cell-1", 2) is None
    assert store.history("cell-1") == [launch_binding]
    # The snapshot itself is durably resolvable at the identity recorded.
    assert store.snapshot(adopted.content_hash) is not None
    # The lineage records exactly one adoption.
    assert [
        binding.content_hash for binding in store.continuation_history("cell-1", 1)
    ] == [adopted.content_hash]


def test_adopting_the_package_already_operative_writes_nothing(
    store: RolePackageStore, database: Database
) -> None:
    """Duplicate or replay: re-adopting what is already operative -- both
    the launch binding itself and an earlier continuation -- appends no
    second row and returns the same binding."""

    launch = resolve_snapshot(_source())
    launch_binding = store.bind("cell-1", 1, launch)

    with database.transaction() as connection:
        same = store.adopt_continuation_in(connection, "cell-1", 1, launch)
    assert same == launch_binding
    assert store.continuation_history("cell-1", 1) == []

    adopted = resolve_snapshot(_source(instructions="# Implementer\n\nNew rules."))
    with database.transaction() as connection:
        first = store.adopt_continuation_in(connection, "cell-1", 1, adopted)
    with database.transaction() as connection:
        replayed = store.adopt_continuation_in(connection, "cell-1", 1, adopted)

    assert replayed == first
    assert len(store.continuation_history("cell-1", 1)) == 1


def test_successive_continuations_append_in_order_newest_operative(
    store: RolePackageStore, database: Database
) -> None:
    """Follow-on lifecycle transition: a second adoption appends a second
    lineage generation, the newest is operative, and every earlier row
    survives unchanged."""

    launch = resolve_snapshot(_source())
    store.bind("cell-1", 1, launch)
    first = resolve_snapshot(_source(instructions="# one"))
    second = resolve_snapshot(_source(instructions="# two"))

    with database.transaction() as connection:
        store.adopt_continuation_in(connection, "cell-1", 1, first)
    with database.transaction() as connection:
        store.adopt_continuation_in(connection, "cell-1", 1, second)

    lineage = store.continuation_history("cell-1", 1)
    assert [binding.generation for binding in lineage] == [1, 2]
    assert [binding.content_hash for binding in lineage] == [
        first.content_hash,
        second.content_hash,
    ]
    assert store.operative("cell-1", 1).content_hash == second.content_hash
    assert store.bound("cell-1", 1).content_hash == launch.content_hash


def test_a_continuation_adoption_is_scoped_to_one_generation(
    store: RolePackageStore, database: Database
) -> None:
    """Stale input: an adoption for one generation never becomes another
    generation's operative package, even on the same seat."""

    launch = resolve_snapshot(_source())
    store.bind("cell-1", 1, launch)
    store.bind("cell-1", 2, launch)
    adopted = resolve_snapshot(_source(instructions="# only for generation 1"))

    with database.transaction() as connection:
        store.adopt_continuation_in(connection, "cell-1", 1, adopted)

    assert store.operative("cell-1", 1).content_hash == adopted.content_hash
    assert store.operative("cell-1", 2).content_hash == launch.content_hash


def test_adopt_continuation_refuses_an_empty_seat_or_zero_generation(
    store: RolePackageStore, database: Database
) -> None:
    adopted = resolve_snapshot(_source())
    with database.transaction() as connection:
        with pytest.raises(ValueError):
            store.adopt_continuation_in(connection, "", 1, adopted)
        with pytest.raises(ValueError):
            store.adopt_continuation_in(connection, "cell-1", 0, adopted)


def test_operative_in_sees_the_adoption_inside_the_open_transaction(
    store: RolePackageStore, database: Database
) -> None:
    """The adoption and the durable fact that records it commit together,
    so a caller reads its own write on its own connection before the
    transaction closes."""

    launch = resolve_snapshot(_source())
    store.bind("cell-1", 1, launch)
    adopted = resolve_snapshot(_source(instructions="# adopted"))

    with database.transaction() as connection:
        assert (
            store.operative_in(connection, "cell-1", 1).content_hash
            == launch.content_hash
        )
        assert store.bound_in(connection, "cell-1", 1).content_hash == (
            launch.content_hash
        )
        store.adopt_continuation_in(connection, "cell-1", 1, adopted)
        assert (
            store.operative_in(connection, "cell-1", 1).content_hash
            == adopted.content_hash
        )
        # The launch binding read is unchanged inside the same transaction.
        assert store.bound_in(connection, "cell-1", 1).content_hash == (
            launch.content_hash
        )
