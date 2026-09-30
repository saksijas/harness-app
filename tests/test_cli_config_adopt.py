"""INFRA-276: the ``config-adopt`` CLI surface fails closed by default."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from tests.test_cli import base_arguments, invoke

_SHA = "c72e90217114c997c153de2298fb0833db24eca1"


def _config_bytes(repo_root: Path) -> dict[str, bytes]:
    return {
        path.name: path.read_bytes()
        for path in sorted((repo_root / "config").iterdir())
        if path.is_file()
    }


def test_config_adopt_requires_exactly_one_mode(
    configured_repo: tuple[Path, Path],
) -> None:
    result = invoke(
        [
            *base_arguments(configured_repo),
            "config-adopt",
            "--runtime-sha",
            _SHA,
            "--path",
            "config/policies.yaml",
        ]
    )
    assert result.exit_code == 2
    assert "--plan" in result.stderr and "--apply" in result.stderr

    both = invoke(
        [
            *base_arguments(configured_repo),
            "config-adopt",
            "--runtime-sha",
            _SHA,
            "--path",
            "config/policies.yaml",
            "--plan",
            "--apply",
        ]
    )
    assert both.exit_code == 2


def test_config_adopt_refuses_without_an_active_runtime(
    configured_repo: tuple[Path, Path],
) -> None:
    """No active activation means no immutable source of truth: both
    the plan and the apply refuse, and the target is never touched."""

    repo_root, _state_dir = configured_repo
    before = _config_bytes(repo_root)

    for mode in ("--plan", "--apply"):
        result = invoke(
            [
                *base_arguments(configured_repo),
                "config-adopt",
                "--runtime-sha",
                _SHA,
                "--path",
                "config/policies.yaml",
                mode,
                "--json",
            ]
        )
        assert result.exit_code == 1, result.output
        payload = json.loads(result.stdout)
        assert payload["state"] == "refused"
        assert payload["applied"] is False
        assert "activation" in payload["reason"]
        assert _config_bytes(repo_root) == before


def _seed_nonterminal_row(repo_root: Path, state_dir: Path) -> None:
    """Build a nonterminal ``config_adoptions`` row DIRECTLY in the state
    database, exactly as a real interrupted adoption would have left it
    (INFRA-276 packet 2, Sol correction 9c58ced3) -- no live runtime or
    kickstart involved anywhere in this helper."""

    from hermes_orchestrator.config import config_file_hashes
    from hermes_orchestrator.db import Database

    target_root = str(repo_root.expanduser().resolve(strict=False))
    all_hashes = config_file_hashes(Path(target_root))
    adopted = "config/policies.yaml"
    before_hashes = {adopted: all_hashes[adopted]}
    preserved_hashes = {p: h for p, h in all_hashes.items() if p != adopted}

    database = Database.open(state_dir / "state.db")
    try:
        with database.transaction() as connection:
            connection.execute(
                "INSERT INTO config_adoptions("
                "adoption_id, source_sha, generation, source_root, "
                "target_root, paths_json, before_hashes_json, "
                "after_hashes_json, preserved_hashes_json, state, "
                "reason, read_back_json, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    "seeded-stuck-adoption",
                    _SHA,
                    0,
                    str(repo_root),
                    target_root,
                    json.dumps([adopted]),
                    json.dumps(before_hashes),
                    json.dumps(before_hashes),
                    json.dumps(preserved_hashes),
                    "validated",
                    None,
                    None,
                    "2026-08-30T11:00:00+00:00",
                    "2026-08-30T11:00:00+00:00",
                ),
            )
    finally:
        database.close()


def test_config_adopt_refuses_recovery_required_while_a_nonterminal_row_exists(
    configured_repo: tuple[Path, Path],
) -> None:
    """--plan (and --apply) refuse with RECOVERY_REQUIRED while any
    nonterminal adoption row exists for --repo-root (INFRA-276 packet 2,
    wiring item (a))."""

    repo_root, state_dir = configured_repo
    _seed_nonterminal_row(repo_root, state_dir)

    result = invoke(
        [
            *base_arguments(configured_repo),
            "config-adopt",
            "--runtime-sha",
            _SHA,
            "--path",
            "config/policies.yaml",
            "--plan",
            "--json",
        ]
    )
    assert result.exit_code == 1, result.output
    payload = json.loads(result.stdout)
    assert payload["state"] == "refused"
    assert "RECOVERY_REQUIRED" in payload["reason"]


def test_config_adopt_recover_settles_a_nonterminal_row(
    configured_repo: tuple[Path, Path],
) -> None:
    """--recover settles the nonterminal row (never mutated the target,
    so it is refused/INTERRUPTED_BEFORE_MUTATION), unblocking a
    subsequent --plan (INFRA-276 packet 2, wiring item (b))."""

    repo_root, state_dir = configured_repo
    before = _config_bytes(repo_root)
    _seed_nonterminal_row(repo_root, state_dir)

    result = invoke(
        [
            *base_arguments(configured_repo),
            "config-adopt",
            "--runtime-sha",
            _SHA,
            "--path",
            "config/policies.yaml",
            "--recover",
            "--json",
        ]
    )
    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert payload["recovered"] is True
    assert payload["count"] == 1
    assert payload["reports"][0]["adoption_id"] == "seeded-stuck-adoption"
    assert payload["reports"][0]["state"] == "refused"
    assert "INTERRUPTED_BEFORE_MUTATION" in (payload["reports"][0]["reason"] or "")
    assert _config_bytes(repo_root) == before

    # Idempotent: a second --recover finds nothing left to settle.
    again = invoke(
        [
            *base_arguments(configured_repo),
            "config-adopt",
            "--runtime-sha",
            _SHA,
            "--path",
            "config/policies.yaml",
            "--recover",
            "--json",
        ]
    )
    assert again.exit_code == 0, again.output
    again_payload = json.loads(again.stdout)
    assert again_payload["count"] == 0

    # Settled: --plan no longer refuses with RECOVERY_REQUIRED (it still
    # refuses in this fixture -- no active runtime -- but for a
    # different reason).
    follow_up = invoke(
        [
            *base_arguments(configured_repo),
            "config-adopt",
            "--runtime-sha",
            _SHA,
            "--path",
            "config/policies.yaml",
            "--plan",
            "--json",
        ]
    )
    assert follow_up.exit_code == 1, follow_up.output
    follow_up_payload = json.loads(follow_up.stdout)
    assert "RECOVERY_REQUIRED" not in follow_up_payload["reason"]
    assert "activation" in follow_up_payload["reason"]


# --- Sol correction e8ea916c, packet 2: recovery reachable without ----------
# --- validating the partially adopted live settings -------------------------


def _seed_interrupted_multi_file_adoption(
    repo_root: Path, state_dir: Path, tmp_path: Path
) -> tuple[str, dict[str, bytes], Path]:
    """Seed a durable ``config_adoptions`` row + backup for an adoption
    of ``config/policies.yaml`` and ``config/projects.yaml`` (sorted
    order) interrupted between the two: ``policies.yaml`` was already
    replaced by content referencing a brand-new project, but
    ``projects.yaml`` was NOT -- so the live target is invalid for
    ``load_settings`` (``policy.experiments references unregistered
    project(s): new-project``), exactly the reproduction in evidence
    for Sol correction e8ea916c, packet 2.

    Returns ``(adoption_id, original_bytes_by_path, runtime_checkout)``.
    """

    from hermes_orchestrator.db import Database
    from tests.test_config_adoption import build_source

    adopted = ("config/policies.yaml", "config/projects.yaml")
    original = {path: (repo_root / path).read_bytes() for path in adopted}

    new_policies = original["config/policies.yaml"] + (
        b"experiments:\n"
        b"  new-project:\n"
        b"    experiment_id: exp-1\n"
        b"    variant_id: treatment\n"
    )
    new_projects = original["config/projects.yaml"] + (
        "  new-project:\n"
        "    linear_team: ENG\n"
        f"    repo_path: {repo_root}\n"
        "    integration_branch: main\n"
        "    github_repo: owner/new-project\n"
    ).encode()
    after = {"config/policies.yaml": new_policies, "config/projects.yaml": new_projects}

    # The interruption: policies.yaml WAS replaced, projects.yaml was not.
    (repo_root / "config/policies.yaml").write_bytes(new_policies)
    assert (repo_root / "config/projects.yaml").read_bytes() == original[
        "config/projects.yaml"
    ]

    database = Database.open(state_dir / "state.db")
    schema = database.schema_version()
    adoption_id = "interrupted-multi-file"
    target_root = str(repo_root.expanduser().resolve(strict=False))
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO config_adoptions("
            "adoption_id, source_sha, generation, source_root, "
            "target_root, paths_json, before_hashes_json, "
            "after_hashes_json, preserved_hashes_json, state, "
            "reason, read_back_json, backup_hashes_json, claim_owner, "
            "created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                adoption_id,
                "0" * 40,
                1,
                str(tmp_path / "source"),
                target_root,
                json.dumps(list(adopted)),
                json.dumps(
                    {p: _sha256(original[p]) for p in adopted}
                ),
                json.dumps({p: _sha256(after[p]) for p in adopted}),
                json.dumps({}),
                "applied",
                None,
                None,
                None,
                None,
                "2026-08-30T11:00:00+00:00",
                "2026-08-30T11:00:00+00:00",
            ),
        )
    backup_dir = state_dir / "backups" / f"config-adopt-{adoption_id}"
    for path in adopted:
        dest = backup_dir / path
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(original[path])
    database.close()

    runtime_checkout = build_source(tmp_path, "runtime-source", schema=schema)
    return adoption_id, original, runtime_checkout


def _sha256(data: bytes) -> str:
    import hashlib

    return hashlib.sha256(data).hexdigest()


def _confirming_fleet_kickstart(
    repo_root: Path, state_dir: Path, runtime_checkout: Path
) -> object:
    """A ``_fleet_kickstart`` stand-in that confirms startup for both
    verify services against the LIVE target -- exercised only AFTER
    recovery has restored it, so this always reads whatever is on disk
    at call time."""

    from hermes_orchestrator.activation import RuntimeActivator
    from hermes_orchestrator.config import effective_config_snapshot, load_settings
    from hermes_orchestrator.db import Database
    from hermes_orchestrator.events import EventStore
    from tests.test_config_adoption import HERMES_BINARY

    def kickstart() -> tuple[str, ...]:
        database = Database.open(state_dir / "state.db")
        try:
            activator = RuntimeActivator(database, events=EventStore(database))
            snapshot = effective_config_snapshot(load_settings(repo_root, state_dir))
            for service in ("daemon", "console"):
                activator.confirm_startup(
                    checkout_root=runtime_checkout,
                    binary_path=HERMES_BINARY,
                    pid=4242,
                    service=service,
                    effective_config=snapshot,
                )
        finally:
            database.close()
        return ("daemon", "console")

    return kickstart


def test_config_adopt_recover_reaches_backups_despite_an_invalid_live_target(
    configured_repo: tuple[Path, Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Sol correction e8ea916c, packet 2: a multi-file adoption
    interrupted between ``config/policies.yaml`` and
    ``config/projects.yaml`` leaves the live target invalid for
    ``load_settings``. ``config-adopt --recover`` must reach the
    durable backups and restore them WITHOUT ever calling
    ``load_settings`` first."""

    import hermes_orchestrator.cli as cli_module

    repo_root, state_dir = configured_repo
    adoption_id, original, runtime_checkout = _seed_interrupted_multi_file_adoption(
        repo_root, state_dir, tmp_path
    )

    monkeypatch.setattr(
        cli_module,
        "_fleet_kickstart",
        _confirming_fleet_kickstart(repo_root, state_dir, runtime_checkout),
    )

    def _raise_if_called(*_args: object, **_kwargs: object) -> None:
        raise AssertionError(
            "load_settings must never run against the live target before "
            "--recover restores it"
        )

    monkeypatch.setattr(cli_module, "load_settings", _raise_if_called)

    result = invoke(
        [
            *base_arguments((repo_root, state_dir)),
            "config-adopt",
            "--recover",
            "--json",
        ]
    )

    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert payload["count"] == 1
    assert payload["reports"][0]["adoption_id"] == adoption_id
    assert payload["reports"][0]["state"] == "rolled_back"

    assert (repo_root / "config/policies.yaml").read_bytes() == original[
        "config/policies.yaml"
    ]
    assert (repo_root / "config/projects.yaml").read_bytes() == original[
        "config/projects.yaml"
    ]


def test_config_adopt_recover_settles_ambiguous_without_a_startup_proof(
    configured_repo: tuple[Path, Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Same interrupted adoption, but the restart itself fails (a
    supervisor refusal, never reaching ``_await_services`` -- kept
    fast rather than exercising the real 60s poll timeout): recovery
    still restores the exact prior bytes -- reachable before
    ``load_settings`` runs -- but, lacking any proof the restored
    config was ever loaded, settles ``ambiguous`` rather than a
    silently accepted ``rolled_back``."""

    import hermes_orchestrator.cli as cli_module

    repo_root, state_dir = configured_repo
    adoption_id, original, _runtime_checkout = _seed_interrupted_multi_file_adoption(
        repo_root, state_dir, tmp_path
    )

    def refusing_kickstart() -> tuple[str, ...]:
        raise RuntimeError("supervisor refused restart")

    monkeypatch.setattr(cli_module, "_fleet_kickstart", refusing_kickstart)

    result = invoke(
        [
            *base_arguments((repo_root, state_dir)),
            "config-adopt",
            "--recover",
            "--json",
        ]
    )

    assert result.exit_code == 1, result.output
    payload = json.loads(result.stdout)
    assert payload["recovered"] is False
    assert payload["reports"][0]["state"] == "ambiguous"
    assert adoption_id in (payload["reports"][0]["reason"] or "")

    # The bytes ARE restored even though the outcome is ambiguous --
    # recovery restores before it ever checks for proof.
    assert (repo_root / "config/policies.yaml").read_bytes() == original[
        "config/policies.yaml"
    ]
    assert (repo_root / "config/projects.yaml").read_bytes() == original[
        "config/projects.yaml"
    ]


def test_reconcile_recovers_config_adoptions_before_load_settings_validates(
    configured_repo: tuple[Path, Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The same interrupted adoption, reached through ``reconcile``:
    recovery runs and restores the backups BEFORE ``load_settings``
    ever sees the still-invalid live target; only afterwards does the
    normal reconcile proceed against the restored, valid settings."""

    import hermes_orchestrator.cli as cli_module
    from hermes_orchestrator.config import load_settings as real_load_settings

    repo_root, state_dir = configured_repo
    adoption_id, original, runtime_checkout = _seed_interrupted_multi_file_adoption(
        repo_root, state_dir, tmp_path
    )

    monkeypatch.setattr(
        cli_module,
        "_fleet_kickstart",
        _confirming_fleet_kickstart(repo_root, state_dir, runtime_checkout),
    )

    def guarded_load_settings(root: Path, state: Path | None = None) -> object:
        # The target is still in its INTERRUPTED shape (policies.yaml
        # already references new-project, projects.yaml does not yet)
        # exactly when load_settings would raise -- proving this is
        # never called until recovery has restored it.
        live_policies = (repo_root / "config/policies.yaml").read_bytes()
        live_projects = (repo_root / "config/projects.yaml").read_bytes()
        if b"new-project" in live_policies and b"new-project" not in live_projects:
            raise AssertionError(
                "load_settings ran against the still-interrupted target "
                "before reconcile's early recovery pass restored it"
            )
        return real_load_settings(root, state)

    monkeypatch.setattr(cli_module, "load_settings", guarded_load_settings)

    result = invoke(
        [*base_arguments((repo_root, state_dir)), "reconcile", "--json"]
    )

    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    recovered = payload["config_adoptions_recovered"]
    assert len(recovered) == 1
    assert recovered[0]["adoption_id"] == adoption_id
    assert recovered[0]["state"] == "rolled_back"
    assert payload["completed"] is True

    assert (repo_root / "config/policies.yaml").read_bytes() == original[
        "config/policies.yaml"
    ]
    assert (repo_root / "config/projects.yaml").read_bytes() == original[
        "config/projects.yaml"
    ]


# --- INFRA-417: adopting the committed claude-merger topology -------------

_LIVE_PROJECTS = (
    "agent-orchestration",
    "harness-runtime-environments",
    "harness-delivery-migration",
    "harness-lab",
    "pr2-reboot",
)


def _committed_roles_text() -> str:
    path = Path(__file__).resolve().parents[1] / "config" / "roles.yaml"
    return path.read_text(encoding="utf-8")


def _codex_era_roles_text() -> str:
    """The committed topology as the config root's own git HEAD still has
    it: every merger on the Codex template."""

    return (
        _committed_roles_text()
        .replace("  merger: claude-merger\n", "  merger: merger\n")
        .replace("    role: claude-merger\n", "    role: merger\n")
    )


def _build_config_root(tmp_path: Path, *, hand_flipped: bool) -> Path:
    """A config root shaped like the daemon's, never the real one: a git
    repository whose HEAD tracks the Codex-era ``config/roles.yaml`` and
    git-ignores its project/profile registries. ``hand_flipped`` leaves
    the claude-merger edit UNCOMMITTED in the work tree, which is exactly
    how the live root was flipped."""

    from tests.test_config_adoption import git

    root = tmp_path / "config-root"
    config = root / "config"
    config.mkdir(parents=True)
    (config / "projects.yaml").write_text(
        "projects:\n"
        + "".join(
            f"  {alias}:\n"
            "    linear_team: ENG\n"
            f"    repo_path: {root}\n"
            "    integration_branch: main\n"
            f"    github_repo: owner/{alias}\n"
            for alias in _LIVE_PROJECTS
        ),
        encoding="utf-8",
    )
    (config / "profiles.yaml").write_text(
        f"profiles:\n  - alias: max-d\n    config_dir: {root / 'claude-max-d'}\n",
        encoding="utf-8",
    )
    (config / "policies.yaml").write_text("mode: observe\n", encoding="utf-8")
    (config / "roles.yaml").write_text(_codex_era_roles_text(), encoding="utf-8")
    (root / ".gitignore").write_text(
        "config/projects.yaml\nconfig/profiles.yaml\n", encoding="utf-8"
    )
    git(root, "init", "-q")
    git(root, "add", "-A")
    git(root, "commit", "-qm", "init")
    if hand_flipped:
        (config / "roles.yaml").write_text(_committed_roles_text(), encoding="utf-8")
    return root


@pytest.mark.parametrize("hand_flipped", [True, False])
def test_config_adopt_journals_the_committed_roles_once_and_is_idempotent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, hand_flipped: bool
) -> None:
    """INFRA-417: one supported command lands main's ``config/roles.yaml``
    on the config root with exactly one ``config_adoption.verified`` event
    -- whether the root still carries the Codex-era file or an operator
    already hand-flipped it (uncommitted, byte-identical to main) -- and
    running the same command again changes, journals and restarts nothing.
    """

    import hermes_orchestrator.cli as cli_module
    from hermes_orchestrator.activation import RuntimeActivator
    from hermes_orchestrator.config import effective_config_snapshot, load_settings
    from hermes_orchestrator.db import Database
    from hermes_orchestrator.events import EventStore
    from tests.test_config_adoption import (
        HERMES_BINARY,
        build_source,
        current_head,
    )

    root = _build_config_root(tmp_path, hand_flipped=hand_flipped)
    state_dir = tmp_path / "state"
    database = Database.open(state_dir / "state.db")
    try:
        source = build_source(
            tmp_path,
            "artifact",
            schema=database.schema_version(),
            config_files={"config/roles.yaml": _committed_roles_text()},
        )
        RuntimeActivator(database, events=EventStore(database)).activate(
            checkout_root=source, binary_path=HERMES_BINARY
        )
    finally:
        database.close()

    restarts: list[int] = []

    def _restart_the_fleet() -> tuple[str, ...]:
        restarts.append(1)
        fleet = Database.open(state_dir / "state.db")
        try:
            activator = RuntimeActivator(fleet, events=EventStore(fleet))
            for service in ("daemon", "console"):
                activator.confirm_startup(
                    checkout_root=source,
                    binary_path=HERMES_BINARY,
                    pid=4170 + len(restarts),
                    service=service,
                    effective_config=effective_config_snapshot(
                        load_settings(root, state_dir)
                    ),
                )
        finally:
            fleet.close()
        return ("daemon", "console")

    monkeypatch.setattr(cli_module, "_fleet_kickstart", _restart_the_fleet)

    def _adopt(mode: str) -> dict[str, object]:
        result = invoke(
            [
                "--repo-root",
                str(root),
                "--state-dir",
                str(state_dir),
                "config-adopt",
                "--runtime-sha",
                current_head(source),
                "--path",
                "config/roles.yaml",
                mode,
                "--json",
            ]
        )
        assert result.exit_code == 0, result.output
        return json.loads(result.stdout)

    def _verified_events() -> int:
        reader = Database.open(state_dir / "state.db")
        try:
            return int(
                reader.execute(
                    "SELECT COUNT(*) AS n FROM events "
                    "WHERE event_type = 'config_adoption.verified'"
                ).fetchone()["n"]
            )
        finally:
            reader.close()

    plan = _adopt("--plan")
    assert plan["changed"] == ([] if hand_flipped else ["config/roles.yaml"])

    first = _adopt("--apply")
    assert first["state"] == "verified"
    assert first["applied"] is True
    assert (root / "config" / "roles.yaml").read_text(
        encoding="utf-8"
    ) == _committed_roles_text()
    assert len(restarts) == 1
    assert _verified_events() == 1

    second = _adopt("--apply")
    assert second["state"] == "verified"
    assert second["adoption_id"] == first["adoption_id"]
    assert second["reason"] == "already adopted; nothing was changed or restarted"
    assert len(restarts) == 1
    assert _verified_events() == 1
    assert _adopt("--plan")["changed"] == []
