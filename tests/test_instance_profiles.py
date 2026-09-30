"""INFRA-513 (INFRA-282 operations 1-4): versioned instance development
profiles, their scoped rollouts, and the effective revision recorded on
each launched worker.

The owner operations are driven through ``InstanceProfiles`` (the service
the ``profile_apply``/``profile_retry``/``profile_revert`` Hermes command
handlers compose; the console journey through those handlers lives in
``tests/remote/test_profile_rollout_apply.py``). Launches are driven
through the production ``SeatPackageBinder.bind_seat``/``bind_seat_in``
over a real ``RolePackageStore`` and ``Settings``; the effective side is
read back through ``role_reconcile.observe_roles``.
"""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest

from hermes_orchestrator.config import PolicyConfig, Settings
from hermes_orchestrator.db import Database
from hermes_orchestrator.instance_profiles import (
    InstanceProfiles,
    ProfileRefused,
    parse_document,
    revision_id_for,
)
from hermes_orchestrator.role_bindings import (
    ProjectRoleBindings,
    RoleBindingOverride,
    RoleBindingsConfig,
)
from hermes_orchestrator.role_packages import RolePackageStore
from hermes_orchestrator.role_reconcile import observe_roles
from hermes_orchestrator.seat_packages import (
    REVIEW_CONTRACT_PROMPT_FILE,
    SeatPackageBinder,
)

REPO_ROOT = Path(__file__).resolve().parents[1]

ALPHA_CELL = "6f1c2d3e-4a5b-4c6d-8e7f-0a1b2c3d4e51"
ZETA_CELL = "7a2b3c4d-5e6f-4a7b-9c8d-1e2f3a4b5c62"
ZETA_THREAD = "019b1c2d-3e4f-7a50-8b61-2c3d4e5f6a73"
ALPHA_THREAD = "019b9f8e-7d6c-7b5a-a493-8c7b6a5f4e84"


def _roles() -> RoleBindingsConfig:
    return RoleBindingsConfig(
        projects={
            "alpha": ProjectRoleBindings(
                implementer=RoleBindingOverride(model="opus"),
                merger=RoleBindingOverride(runtime="claude-code", model="opus"),
            ),
            "zeta": ProjectRoleBindings(
                merger=RoleBindingOverride(runtime="claude-code", model="opus"),
            ),
        }
    )


def _repo(root: Path) -> Path:
    prompts = root / "prompts"
    prompts.mkdir(parents=True, exist_ok=True)
    for name in ("claude-lead.md", "claude-merger.md", "codex-merger.md"):
        (prompts / name).write_text(f"# {name}\nrole prompt\n", encoding="utf-8")
    (prompts / REVIEW_CONTRACT_PROMPT_FILE).write_text(
        "# review contract\n", encoding="utf-8"
    )
    config = root / "config"
    config.mkdir(parents=True, exist_ok=True)
    shutil.copy(REPO_ROOT / "config" / "model-tiers.yaml", config / "model-tiers.yaml")
    return root


def _settings(root: Path) -> Settings:
    return Settings(
        repo_root=root,
        state_dir=root / "state",
        projects={},
        policy=PolicyConfig(),
        roles=_roles(),
    )


def _prompt(name: str, *, repo_root: Path, state_dir: Path) -> Path:
    return repo_root / "prompts" / name


class Instance:
    """One fixture Harness instance: its own state database and config."""

    def __init__(self, root: Path) -> None:
        self.root = _repo(root)
        self.database = Database.open(root / "state.db")
        self.settings = _settings(root)
        self.profiles = InstanceProfiles(
            self.database,
            roles=self.settings.roles,
            known_projects=("alpha", "zeta"),
            model_tiers_path=root / "config" / "model-tiers.yaml",
        )
        self.binder = SeatPackageBinder(
            RolePackageStore(self.database),
            settings=self.settings,
            prompt_resolver=_prompt,
        )

    def changes(self) -> int:
        return self.database._connection.total_changes

    def package(self, seat_id: str, generation: int) -> dict:
        row = self.database.execute(
            "SELECT canonical_json FROM role_package_snapshots JOIN "
            "seat_package_bindings USING (content_hash) "
            "WHERE seat_id = ? AND generation = ?",
            (seat_id, generation),
        ).fetchone()
        assert row is not None
        return json.loads(str(row[0]))["binding"]

    def events(self, event_type: str) -> list[dict]:
        return [
            json.loads(str(row[0]))
            for row in self.database.execute(
                "SELECT payload_json FROM events WHERE event_type = ? "
                "ORDER BY sequence",
                (event_type,),
            ).fetchall()
        ]


@pytest.fixture
def instance(tmp_path: Path):
    item = Instance(tmp_path / "instance-a")
    try:
        yield item
    finally:
        item.database.close()


def _apply(
    instance: Instance,
    model: str,
    *,
    scope: str = "future_workers",
    expected: str | None = None,
    key: str = "key-1",
):
    return instance.profiles.apply(
        scope=scope,
        document={"implementer": {"model": model}},
        expected_revision=expected,
        idempotency_key=key,
        requested_by="operator-test",
    )


# ---------------------------------------------------------------------------
# Operation 3: validate


@pytest.mark.parametrize(
    ("scope", "document", "code", "field"),
    [
        (
            "future_workers",
            {"implementer": {"runtime": "codex", "model": "opus"}},
            "unsupported_runtime_change",
            "implementer.runtime",
        ),
        (
            "future_workers",
            {"implementer": {"provider": "openrouter"}},
            "unsupported_provider_change",
            "implementer.provider",
        ),
        ("future_workers", {"merger": {"model": "opus"}}, "unsupported_role", "merger"),
        (
            "new_duo_pairs",
            {"orchestrator": {"model": "opus"}},
            "unsupported_role",
            "orchestrator",
        ),
        (
            "orchestrator_replacement",
            {"implementer": {"model": "opus"}},
            "unsupported_role",
            "implementer",
        ),
        (
            "orchestrator_replacement",
            {"orchestrator": {"model": "opus"}},
            "orchestrator_unconfigured",
            "orchestrator",
        ),
        ("everyone", {"implementer": {"model": "opus"}}, "unknown_scope", "scope"),
        (
            "future_workers",
            {"implementer": {"model": "gpt 5 <x>"}},
            "invalid_model",
            "implementer.model",
        ),
        (
            "future_workers",
            {"implementer": {"model": "fable-next"}},
            "unknown_model",
            "implementer.model",
        ),
        (
            "future_workers",
            {"projects": {"omega": {"implementer": {"model": "sonnet"}}}},
            "unknown_project",
            "projects.omega.implementer",
        ),
        ("future_workers", {}, "empty_profile", "document"),
        ("future_workers", {"implementer": {}}, "empty_override", "implementer"),
    ],
)
def test_validate_returns_typed_issues_and_writes_nothing(
    instance: Instance, scope: str, document: dict, code: str, field: str
) -> None:
    before = instance.changes()
    report = instance.profiles.validate(scope, document)
    assert not report.valid
    assert report.revision_id is None
    assert (code, field) in {(item.code, item.field) for item in report.issues}
    assert instance.changes() == before
    # The refused apply of the same document writes nothing either.
    with pytest.raises(ProfileRefused) as refused:
        instance.profiles.apply(
            scope=scope,
            document=document,
            expected_revision=None,
            idempotency_key="refused",
            requested_by="operator-test",
        )
    assert refused.value.code == "invalid_profile"
    assert instance.changes() == before


def test_validate_rejects_an_unparseable_document(instance: Instance) -> None:
    with pytest.raises(ProfileRefused) as refused:
        instance.profiles.validate("future_workers", {"implementer": {"cpu": 4}})
    assert refused.value.code == "invalid_document"


def test_valid_document_names_its_content_revision(instance: Instance) -> None:
    report = instance.profiles.validate(
        "future_workers",
        {
            "implementer": {"model": "sonnet"},
            "projects": {"alpha": {"implementer": {"model": "haiku"}}},
        },
    )
    assert report.valid
    assert report.revision_id == revision_id_for(
        parse_document(
            {
                "projects": {"alpha": {"implementer": {"model": "haiku"}}},
                "implementer": {"model": "sonnet"},
            }
        )
    )


# ---------------------------------------------------------------------------
# Operations 1 and 4: versioned revision, apply, replay, CAS


def test_apply_records_revision_rollout_and_event(instance: Instance) -> None:
    outcome = _apply(instance, "sonnet")
    assert outcome.code == "applied"
    rollout = outcome.rollout
    assert rollout.scope == "future_workers"
    assert rollout.state == "pending"
    assert rollout.previous_revision_id is None
    assert rollout.revision_id == revision_id_for(
        parse_document({"implementer": {"model": "sonnet"}})
    )
    assert instance.profiles.current("future_workers") == rollout
    assert instance.profiles.current("new_duo_pairs") is None
    stored = instance.profiles.overlay(rollout.revision_id)
    assert stored is not None and stored.implementer.model == "sonnet"
    [event] = instance.events("profile_rollout.applied")
    assert event["rollout_id"] == rollout.rollout_id
    assert event["revision_id"] == rollout.revision_id


def test_repeated_apply_converges_without_writes(instance: Instance) -> None:
    first = _apply(instance, "sonnet")
    before = instance.changes()
    # Same key, same request: the stored rollout, nothing new.
    replayed = _apply(instance, "sonnet", key="key-1")
    assert replayed.code == "replayed"
    assert replayed.rollout == first.rollout
    assert instance.changes() == before
    # A new key naming the revision already in effect converges too: no
    # rollout and no event, only the key's no-op journal row.
    unchanged = _apply(
        instance, "sonnet", expected=first.rollout.revision_id, key="key-2"
    )
    assert unchanged.code == "unchanged"
    assert unchanged.rollout == first.rollout
    assert instance.changes() == before + 1
    assert instance.database.scalar(
        "SELECT count(*) FROM profile_noop_applies WHERE idempotency_key = 'key-2'"
    ) == 1
    before = instance.changes()
    # Neither key can be reused for a different request.
    with pytest.raises(ProfileRefused) as refused:
        _apply(instance, "haiku", key="key-1")
    assert refused.value.code == "idempotency_key_conflict"
    with pytest.raises(ProfileRefused) as refused:
        _apply(instance, "haiku", expected=first.rollout.revision_id, key="key-2")
    assert refused.value.code == "idempotency_key_conflict"
    assert instance.changes() == before
    assert instance.database.scalar("SELECT count(*) FROM profile_rollouts") == 1
    assert len(instance.events("profile_rollout.applied")) == 1


def test_unchanged_apply_replays_unchanged_after_a_competing_apply(
    instance: Instance,
) -> None:
    """Correction 3e61578c packet 4: ``unchanged`` is a durable replay."""

    first = _apply(instance, "sonnet", key="key-first")
    noop = _apply(
        instance, "sonnet", expected=first.rollout.revision_id, key="key-noop"
    )
    assert noop.code == "unchanged"
    competing = _apply(
        instance, "haiku", expected=first.rollout.revision_id, key="key-rival"
    )
    assert competing.code == "applied"
    before = instance.changes()
    replay = _apply(
        instance, "sonnet", expected=first.rollout.revision_id, key="key-noop"
    )
    assert replay.code == "unchanged"
    assert replay.rollout == noop.rollout
    assert instance.changes() == before
    # Without the journal the same request under a NEW key is stale.
    with pytest.raises(ProfileRefused) as refused:
        _apply(
            instance, "sonnet", expected=first.rollout.revision_id, key="key-late"
        )
    assert refused.value.code == "stale_revision"
    assert instance.changes() == before


def test_stale_expected_revision_refuses_with_zero_writes(instance: Instance) -> None:
    first = _apply(instance, "sonnet")
    before = instance.changes()
    with pytest.raises(ProfileRefused) as refused:
        _apply(instance, "haiku", expected=None, key="key-2")
    assert refused.value.code == "stale_revision"
    assert instance.changes() == before
    second = _apply(instance, "haiku", expected=first.rollout.revision_id, key="key-2")
    assert second.code == "applied"
    assert second.rollout.previous_revision_id == first.rollout.revision_id


def test_competing_applies_one_wins_the_compare_and_set(
    instance: Instance, tmp_path: Path
) -> None:
    other = Database.open(tmp_path / "instance-a" / "state.db")
    try:
        rival = InstanceProfiles(
            other, roles=instance.settings.roles, known_projects=("alpha",)
        )
        # Both read the base configuration; the first commit wins.
        won = _apply(instance, "sonnet")
        with pytest.raises(ProfileRefused) as refused:
            rival.apply(
                scope="future_workers",
                document={"implementer": {"model": "haiku"}},
                expected_revision=None,
                idempotency_key="rival",
                requested_by="operator-test",
            )
        assert refused.value.code == "stale_revision"
        assert rival.current("future_workers") == won.rollout
    finally:
        other.close()


def test_pending_rollout_survives_restart(tmp_path: Path) -> None:
    item = Instance(tmp_path / "instance-a")
    try:
        applied = _apply(item, "sonnet").rollout
    finally:
        item.database.close()
    reopened = Instance(tmp_path / "instance-a")
    try:
        assert reopened.profiles.current("future_workers") == applied
        assert applied.state == "pending"
        # And the restarted instance converges on the same request.
        assert _apply(reopened, "sonnet").code == "replayed"
    finally:
        reopened.database.close()


def test_two_instances_are_isolated(tmp_path: Path) -> None:
    a = Instance(tmp_path / "instance-a")
    b = Instance(tmp_path / "instance-b")
    try:
        _apply(a, "sonnet")
        assert b.profiles.current("future_workers") is None
        b.binder.bind_seat(ALPHA_CELL, 1, "alpha", "implementer")
        assert "profile_revision" not in b.package(ALPHA_CELL, 1)
        assert b.package(ALPHA_CELL, 1)["model"] == "opus"
    finally:
        a.database.close()
        b.database.close()


# ---------------------------------------------------------------------------
# Retry and revert


def test_revert_returns_to_the_previous_revision_once(instance: Instance) -> None:
    first = _apply(instance, "sonnet").rollout
    second = _apply(instance, "haiku", expected=first.revision_id, key="key-2").rollout
    before = instance.changes()
    with pytest.raises(ProfileRefused) as refused:
        instance.profiles.revert(first.rollout_id, requested_by="operator-test")
    assert refused.value.code == "rollout_not_current"
    assert instance.changes() == before

    reverted = instance.profiles.revert(second.rollout_id, requested_by="operator-test")
    assert reverted.code == "reverted"
    assert reverted.rollout.revision_id == first.revision_id
    assert reverted.rollout.reverts_rollout_id == second.rollout_id
    assert instance.profiles.current("future_workers") == reverted.rollout
    before = instance.changes()
    again = instance.profiles.revert(second.rollout_id, requested_by="operator-test")
    assert again.code == "replayed" and again.rollout == reverted.rollout
    assert instance.changes() == before

    # Reverting the first-ever rollout of a scope returns it to base.
    duo = _apply(instance, "sonnet", scope="new_duo_pairs", key="duo").rollout
    to_base = instance.profiles.revert(duo.rollout_id, requested_by="operator-test")
    assert to_base.rollout.revision_id is None
    assert len(instance.events("profile_rollout.reverted")) == 2


def test_retry_re_evaluates_without_relaunching(instance: Instance) -> None:
    rollout = _apply(instance, "sonnet").rollout
    before = instance.changes()
    assert instance.profiles.retry(rollout.rollout_id, requested_by="t").code == (
        "unchanged"
    )
    assert instance.changes() == before

    tiers = instance.root / "config" / "model-tiers.yaml"
    original = tiers.read_text(encoding="utf-8")
    tiers.write_text(original.replace('model: "sonnet"', 'model: "sonnet-4"'))
    failed = instance.profiles.retry(rollout.rollout_id, requested_by="t")
    assert failed.code == "retried"
    assert failed.rollout.state == "failed"
    assert failed.rollout.failure_reason == "unknown_model"

    tiers.write_text(original)
    recovered = instance.profiles.retry(rollout.rollout_id, requested_by="t")
    assert recovered.rollout.state == "pending"
    assert recovered.rollout.failure_reason is None
    assert len(instance.events("profile_rollout.retried")) == 2
    # No launch happened: nothing was bound.
    assert instance.database.scalar("SELECT count(*) FROM seat_package_bindings") == 0

    with pytest.raises(ProfileRefused) as refused:
        instance.profiles.retry(999, requested_by="t")
    assert refused.value.code == "unknown_rollout"


# ---------------------------------------------------------------------------
# Operation 2: the effective revision recorded on each launch


def _seed_lane(
    database: Database, cell_id: str, project_key: str, generation: int, bound_at: str
) -> None:
    with database.transaction() as c:
        c.execute(
            "INSERT OR IGNORE INTO project_cells(cell_id, project_key, state, "
            "profile_alias, session_id, created_at, updated_at, lane_role) "
            "VALUES (?, ?, 'active', 'max-a', ?, ?, ?, 'development')",
            (cell_id, project_key, f"s-{cell_id[:6]}", bound_at, bound_at),
        )
        c.execute(
            "UPDATE worker_bindings SET state = 'retired' WHERE cell_id = ?",
            (cell_id,),
        )
        c.execute(
            "UPDATE cmux_surface_bindings SET state = 'stale' WHERE cell_id = ?",
            (cell_id,),
        )
        c.execute(
            "INSERT INTO worker_bindings(binding_id, cell_id, generation, "
            "session_id, profile_alias, state, bound_at) "
            "VALUES (?, ?, ?, ?, 'max-a', 'active', ?)",
            (
                f"wb-{cell_id[:6]}-{generation}",
                cell_id,
                generation,
                f"s-{cell_id[:6]}-{generation}",
                bound_at,
            ),
        )
        c.execute(
            "INSERT INTO cmux_surface_bindings(binding_id, role, project_key, "
            "cell_id, session_id, profile_alias, workspace_uuid, surface_uuid, "
            "generation, state, created_at, updated_at, lane_role) VALUES "
            "(?, 'lead', ?, ?, ?, 'max-a', 'ws', ?, ?, 'active', ?, ?, "
            "'development')",
            (
                f"sb-{cell_id[:6]}-{generation}",
                project_key,
                cell_id,
                f"s-{cell_id[:6]}-{generation}",
                f"surface-{generation}",
                generation,
                bound_at,
                bound_at,
            ),
        )


def _observed(instance: Instance, project_key: str, lane: str = "development"):
    [role] = [
        item
        for item in observe_roles(instance.database, [project_key])
        if item.lane_role == lane
    ]
    return role


def test_no_rollout_keeps_package_hashes_byte_identical(instance: Instance) -> None:
    baseline = instance.binder.bind_seat(ALPHA_CELL, 1, "alpha", "implementer")
    assert baseline is not None
    assert "profile_revision" not in instance.package(ALPHA_CELL, 1)
    rollout = _apply(instance, "sonnet").rollout
    reverted = instance.profiles.revert(rollout.rollout_id, requested_by="t")
    assert reverted.rollout.revision_id is None
    # A scope returned to the base configuration binds the exact
    # pre-profile package again.
    again = instance.binder.bind_seat(ALPHA_CELL, 3, "alpha", "implementer")
    assert again is not None and again.content_hash == baseline.content_hash


def test_future_workers_revision_is_recorded_on_new_launches_only(
    instance: Instance,
) -> None:
    _seed_lane(
        instance.database, ALPHA_CELL, "alpha", 1, "2026-09-23T08:00:00.000000+00:00"
    )
    instance.binder.bind_seat(ALPHA_CELL, 1, "alpha", "implementer")
    rollout = _apply(instance, "sonnet").rollout

    # The running generation is not relabelled: it still observes opus
    # with no revision, and a continuation keeps its launched package.
    old = _observed(instance, "alpha")
    assert (old.generation, old.model, old.profile_revision) == (1, "opus", None)
    state = instance.binder.adoption_state("alpha", "implementer", ALPHA_CELL, 1)
    assert state.desired_content_hash == state.launch_content_hash

    # The next generation launches on the revision and records it.
    _seed_lane(
        instance.database, ALPHA_CELL, "alpha", 2, "2026-09-23T09:00:00.000000+00:00"
    )
    bound = instance.binder.bind_seat(ALPHA_CELL, 2, "alpha", "implementer")
    assert bound is not None
    package = instance.package(ALPHA_CELL, 2)
    assert package["model"] == "sonnet"
    assert package["profile_revision"] == rollout.revision_id
    new = _observed(instance, "alpha")
    assert (new.generation, new.model, new.profile_revision) == (
        2,
        "sonnet",
        rollout.revision_id,
    )
    # The preview a rotation preflight freezes names the same revision.
    preview = instance.binder.preview_snapshot("alpha", "implementer")
    assert preview is not None and preview.content_hash == bound.content_hash
    # A later apply leaves generation 2's recorded revision untouched.
    _apply(instance, "haiku", expected=rollout.revision_id, key="key-2")
    assert _observed(instance, "alpha").profile_revision == rollout.revision_id


def test_new_duo_pairs_pin_one_revision_for_both_members(instance: Instance) -> None:
    # alpha already has a live duo; zeta is commissioned after the apply.
    with instance.database.transaction() as c:
        c.execute(
            "INSERT INTO project_teams(project_key, generation, state, "
            "repo_path, integration_branch, fable_generation, fable_cell_id, "
            "sol_thread_id, sol_generation, created_at, updated_at) VALUES "
            "('alpha', 1, 'ready', '/fixture/alpha', 'main', 1, ?, ?, 1, "
            "'2026-09-20T00:00:00+00:00', '2026-09-20T00:00:00+00:00')",
            (ALPHA_CELL, ALPHA_THREAD),
        )
    duo = _apply(instance, "sonnet", scope="new_duo_pairs").rollout

    # Commissioning zeta: the Builder launches first (no team yet) ...
    with instance.database.transaction() as c:
        instance.binder.bind_seat_in(c, ZETA_CELL, 1, "zeta", "implementer")
    assert instance.package(ZETA_CELL, 1)["profile_revision"] == duo.revision_id
    assert instance.package(ZETA_CELL, 1)["model"] == "sonnet"
    pin = instance.database.execute(
        "SELECT rollout_id, revision_id FROM profile_duo_pins "
        "WHERE project_key = 'zeta'"
    ).fetchone()
    assert tuple(pin) == (duo.rollout_id, duo.revision_id)
    # ... the team is reserved and the Builder bound, then the reviewer
    # launches under the same pinned revision.
    with instance.database.transaction() as c:
        c.execute(
            "INSERT INTO project_teams(project_key, generation, state, "
            "repo_path, integration_branch, fable_generation, fable_cell_id, "
            "created_at, updated_at) VALUES ('zeta', 1, 'fable_bound', "
            "'/fixture/zeta', 'main', 1, ?, '2026-09-23T10:00:00+00:00', "
            "'2026-09-23T10:00:00+00:00')",
            (ZETA_CELL,),
        )
    instance.binder.bind_seat(ZETA_THREAD, 1, "zeta", "merger")
    assert instance.package(ZETA_THREAD, 1)["profile_revision"] == duo.revision_id

    # The existing duo is not a new pair: its members launch as before.
    instance.binder.bind_seat(ALPHA_THREAD, 2, "alpha", "merger")
    assert "profile_revision" not in instance.package(ALPHA_THREAD, 2)
    instance.binder.bind_seat(ALPHA_CELL, 2, "alpha", "implementer")
    assert instance.package(ALPHA_CELL, 2)["model"] == "opus"


def test_unreadable_revision_fails_the_rollout_and_launches_base(
    instance: Instance,
) -> None:
    rollout = _apply(instance, "sonnet").rollout
    with instance.database.transaction() as c:
        c.execute("UPDATE profile_revisions SET document_json = '{\"implementer\":1}'")
    instance.binder.bind_seat(ALPHA_CELL, 1, "alpha", "implementer")
    package = instance.package(ALPHA_CELL, 1)
    assert "profile_revision" not in package
    assert package["model"] == "opus"
    failed = instance.profiles.current("future_workers")
    assert (failed.state, failed.failure_reason) == ("failed", "revision_unreadable")
    assert failed.rollout_id == rollout.rollout_id
    instance.binder.bind_seat(ALPHA_CELL, 2, "alpha", "implementer")
    assert len(instance.events("profile_rollout.failed")) == 1


def test_back_fill_never_claims_a_revision(instance: Instance) -> None:
    _seed_lane(
        instance.database, ALPHA_CELL, "alpha", 1, "2026-09-23T08:00:00.000000+00:00"
    )
    _apply(instance, "sonnet")
    report = instance.binder.adopt_active_seats(instance.database)
    assert report.adopted
    package = instance.package(ALPHA_CELL, 1)
    assert "profile_revision" not in package
    assert package["model"] == "opus"


def test_roles_status_and_dashboard_desired_follow_the_selected_revision(
    instance: Instance,
) -> None:
    from datetime import UTC, datetime

    from hermes_orchestrator.dashboard_sources import BatchProvider
    from hermes_orchestrator.role_reconcile import reconcile_roles
    from hermes_orchestrator.role_topology import topology_from_legacy_defaults

    topology = topology_from_legacy_defaults(["alpha"])
    stamp = datetime.now(UTC).isoformat()
    _seed_lane(instance.database, ALPHA_CELL, "alpha", 1, stamp)
    rollout = _apply(instance, "sonnet").rollout
    instance.binder.bind_seat(ALPHA_CELL, 1, "alpha", "implementer")
    view = reconcile_roles(
        instance.database, topology, project_keys=["alpha"], now=datetime.now(UTC)
    )
    [row] = [
        item
        for item in view.roles
        if item.project_key == "alpha" and item.lane_role == "development"
    ]
    assert row.desired["model"] == "sonnet"
    assert row.observed is not None and row.observed["model"] == "sonnet"
    assert "model:" not in row.reason

    batches = BatchProvider(instance.database, roles=instance.settings.roles)
    bindings = batches._role_bindings("alpha")
    assert bindings is not None
    assert bindings["implementer"]["model"] == "sonnet"
    # Reverting returns the desired side to the configuration; the worker
    # launched on the revision now reads as drift, never as adopted.
    instance.profiles.revert(rollout.rollout_id, requested_by="t")
    assert batches._role_bindings("alpha")["implementer"]["model"] == "opus"
    view = reconcile_roles(
        instance.database, topology, project_keys=["alpha"], now=datetime.now(UTC)
    )
    [row] = [
        item
        for item in view.roles
        if item.project_key == "alpha" and item.lane_role == "development"
    ]
    assert row.desired["model"] == "fable"
    assert "model: desired fable observed sonnet" in row.reason


# ---------------------------------------------------------------------------
# Pre-submit critique fixes


def _team(instance: Instance, project_key: str, cell_id: str) -> None:
    """A duo whose Builder is already bound (not a new pair any more)."""

    with instance.database.transaction() as c:
        c.execute(
            "INSERT INTO project_teams(project_key, generation, state, "
            "repo_path, integration_branch, fable_generation, fable_cell_id, "
            "created_at, updated_at) VALUES (?, 1, 'fable_bound', "
            "'/fixture/team', 'main', 1, ?, '2026-09-23T10:00:00+00:00', "
            "'2026-09-23T10:00:00+00:00')",
            (project_key, cell_id),
        )


def test_new_duo_reverted_to_base_does_not_override_future_workers(
    instance: Instance,
) -> None:
    future = _apply(instance, "sonnet", key="future").rollout
    duo = _apply(instance, "haiku", scope="new_duo_pairs", key="duo").rollout
    instance.profiles.revert(duo.rollout_id, requested_by="t")

    # A duo commissioned now resolves future_workers, not base.
    instance.binder.bind_seat(ZETA_CELL, 1, "zeta", "implementer")
    package = instance.package(ZETA_CELL, 1)
    assert package["profile_revision"] == future.revision_id
    assert package["model"] == "sonnet"
    _team(instance, "zeta", ZETA_CELL)
    instance.binder.bind_seat(ZETA_THREAD, 1, "zeta", "merger")
    assert instance.package(ZETA_THREAD, 1)["profile_revision"] == future.revision_id


def test_future_workers_reverted_to_base_keeps_the_duo_pin(
    instance: Instance,
) -> None:
    duo = _apply(instance, "haiku", scope="new_duo_pairs", key="duo").rollout
    instance.binder.bind_seat(ZETA_CELL, 1, "zeta", "implementer")
    assert instance.package(ZETA_CELL, 1)["profile_revision"] == duo.revision_id
    _team(instance, "zeta", ZETA_CELL)
    future = _apply(instance, "sonnet", key="future").rollout
    instance.profiles.revert(future.rollout_id, requested_by="t")

    # Replacing the duo's Builder resolves its pinned revision, not base.
    instance.binder.bind_seat(ZETA_CELL, 2, "zeta", "implementer")
    package = instance.package(ZETA_CELL, 2)
    assert package["profile_revision"] == duo.revision_id
    assert package["model"] == "haiku"


def test_rebinding_a_bound_generation_after_an_apply_keeps_its_package(
    instance: Instance,
) -> None:
    merger = instance.binder.bind_seat(ZETA_THREAD, 1, "zeta", "merger")
    builder = instance.binder.bind_seat(ALPHA_CELL, 1, "alpha", "implementer")
    assert merger is not None and builder is not None
    rollout = _apply(instance, "sonnet").rollout

    # A configure retry / crash recovery re-binds the same generation:
    # it resolves the revision that generation launched on (none), so
    # the write-once binding is an identical no-op, never a conflict.
    again = instance.binder.bind_seat(ZETA_THREAD, 1, "zeta", "merger")
    assert again is not None and again.content_hash == merger.content_hash
    with instance.database.transaction() as c:
        same = instance.binder.bind_seat_in(c, ALPHA_CELL, 1, "alpha", "implementer")
    assert same is not None and same.content_hash == builder.content_hash
    # A new generation still adopts the revision, and re-binding IT is
    # the same no-op.
    new = instance.binder.bind_seat(ALPHA_CELL, 2, "alpha", "implementer")
    assert new is not None
    assert instance.package(ALPHA_CELL, 2)["profile_revision"] == rollout.revision_id
    instance.profiles.revert(rollout.rollout_id, requested_by="t")
    replay = instance.binder.bind_seat(ALPHA_CELL, 2, "alpha", "implementer")
    assert replay is not None and replay.content_hash == new.content_hash


@pytest.mark.parametrize("scoped", [False, True])
def test_frozen_replacement_records_the_preflight_failure(
    instance: Instance, scoped: bool
) -> None:
    rollout = _apply(instance, "sonnet").rollout
    with instance.database.transaction() as c:
        c.execute("UPDATE profile_revisions SET document_json = '{\"implementer\":1}'")
    # Preflight freezes the base package (the revision no longer
    # resolves); the takeover binds that frozen hash.
    preview = instance.binder.preview_snapshot("alpha", "implementer")
    assert preview is not None
    RolePackageStore(instance.database).store(preview)
    assert instance.profiles.current("future_workers").state == "pending"
    if scoped:
        with instance.database.transaction() as c:
            instance.binder.bind_seat_in(
                c,
                ALPHA_CELL,
                2,
                "alpha",
                "implementer",
                content_hash=preview.content_hash,
            )
    else:
        instance.binder.bind_seat(
            ALPHA_CELL, 2, "alpha", "implementer", content_hash=preview.content_hash
        )
    assert "profile_revision" not in instance.package(ALPHA_CELL, 2)
    failed = instance.profiles.current("future_workers")
    assert failed.rollout_id == rollout.rollout_id
    assert (failed.state, failed.failure_reason) == ("failed", "revision_unreadable")
    assert len(instance.events("profile_rollout.failed")) == 1


def test_frozen_new_duo_launch_records_its_pin(instance: Instance) -> None:
    duo = _apply(instance, "haiku", scope="new_duo_pairs", key="duo").rollout
    preview = instance.binder.preview_snapshot("zeta", "implementer")
    assert preview is not None
    RolePackageStore(instance.database).store(preview)
    instance.binder.bind_seat(
        ZETA_CELL, 1, "zeta", "implementer", content_hash=preview.content_hash
    )
    assert instance.package(ZETA_CELL, 1)["profile_revision"] == duo.revision_id
    pin = instance.database.execute(
        "SELECT rollout_id, revision_id FROM profile_duo_pins "
        "WHERE project_key = 'zeta'"
    ).fetchone()
    assert tuple(pin) == (duo.rollout_id, duo.revision_id)


def test_apply_refuses_a_reserved_idempotency_key(instance: Instance) -> None:
    rollout = _apply(instance, "sonnet").rollout
    before = instance.changes()
    with pytest.raises(ProfileRefused) as refused:
        _apply(
            instance,
            "haiku",
            expected=rollout.revision_id,
            key=f"revert:{rollout.rollout_id}",
        )
    assert refused.value.code == "idempotency_key_reserved"
    assert instance.changes() == before
    # The later revert of that rollout still lands.
    reverted = instance.profiles.revert(rollout.rollout_id, requested_by="t")
    assert reverted.code == "reverted"


# ---------------------------------------------------------------------------
# Correction 3e61578c


def test_retry_and_launch_agree_on_whether_a_revision_resolves(
    instance: Instance,
) -> None:
    """Packet 0: the launch applies retry's own check (roles, projects,
    ``config/model-tiers.yaml``) and never adopts a rollout reported
    ``failed``; only retry recovers it."""

    rollout = _apply(instance, "sonnet").rollout
    tiers = instance.root / "config" / "model-tiers.yaml"
    original = tiers.read_text(encoding="utf-8")
    tiers.write_text(original.replace('model: "sonnet"', 'model: "sonnet-4"'))
    failed = instance.profiles.retry(rollout.rollout_id, requested_by="t")
    assert (failed.rollout.state, failed.rollout.failure_reason) == (
        "failed",
        "unknown_model",
    )
    instance.binder.bind_seat(ALPHA_CELL, 1, "alpha", "implementer")
    package = instance.package(ALPHA_CELL, 1)
    assert package["model"] == "opus"
    assert "profile_revision" not in package

    # Fixing the tiers without a retry: the rollout still reports failed,
    # so the launch still resolves the base configuration.
    tiers.write_text(original)
    instance.binder.bind_seat(ALPHA_CELL, 2, "alpha", "implementer")
    package = instance.package(ALPHA_CELL, 2)
    assert (package["model"], package.get("profile_revision")) == ("opus", None)
    assert instance.profiles.current("future_workers").state == "failed"

    recovered = instance.profiles.retry(rollout.rollout_id, requested_by="t")
    assert recovered.rollout.state == "pending"
    instance.binder.bind_seat(ALPHA_CELL, 3, "alpha", "implementer")
    package = instance.package(ALPHA_CELL, 3)
    assert (package["model"], package["profile_revision"]) == (
        "sonnet",
        rollout.revision_id,
    )

    # The other direction: a launch that finds the model gone records the
    # rollout failed, which is what retry then reports too.
    tiers.write_text(original.replace('model: "sonnet"', 'model: "sonnet-4"'))
    instance.binder.bind_seat(ALPHA_CELL, 4, "alpha", "implementer")
    assert "profile_revision" not in instance.package(ALPHA_CELL, 4)
    reported = instance.profiles.current("future_workers")
    assert (reported.state, reported.failure_reason) == ("failed", "unknown_model")
    assert (
        instance.profiles.retry(rollout.rollout_id, requested_by="t").code
        == "unchanged"
    )


def test_revert_ranks_at_the_rollout_it_restores(instance: Instance) -> None:
    """Packet 1 (a): reverting a later future_workers rollout restores the
    selection in effect before it; it does not outrank a duo pin applied
    in between."""

    first = _apply(instance, "sonnet", key="future-1").rollout
    duo = _apply(instance, "haiku", scope="new_duo_pairs", key="duo").rollout
    instance.binder.bind_seat(ZETA_CELL, 1, "zeta", "implementer")
    assert instance.package(ZETA_CELL, 1)["profile_revision"] == duo.revision_id
    _team(instance, "zeta", ZETA_CELL)
    later = _apply(
        instance, "fable", expected=first.revision_id, key="future-2"
    ).rollout
    # The later future_workers rollout outranks the pin ...
    instance.binder.bind_seat(ZETA_CELL, 2, "zeta", "implementer")
    assert instance.package(ZETA_CELL, 2)["profile_revision"] == later.revision_id

    # ... and reverting it restores the pin's precedence.
    reverted = instance.profiles.revert(later.rollout_id, requested_by="t")
    assert reverted.rollout.revision_id == first.revision_id
    instance.binder.bind_seat(ZETA_CELL, 3, "zeta", "implementer")
    package = instance.package(ZETA_CELL, 3)
    assert (package["model"], package["profile_revision"]) == (
        "haiku",
        duo.revision_id,
    )
    # A worker outside any duo pin (alpha already has a live team, so this
    # is not a new commission) resolves the restored revision.
    _team(instance, "alpha", ALPHA_CELL)
    instance.binder.bind_seat(ALPHA_CELL, 1, "alpha", "implementer")
    assert instance.package(ALPHA_CELL, 1)["profile_revision"] == first.revision_id
