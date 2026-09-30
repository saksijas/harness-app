"""Durable runtime activation with safe rollback (INFRA-195)."""

from __future__ import annotations

import os
import subprocess
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path

import pytest

from hermes_orchestrator.activation import (
    ActivationRefused,
    RuntimeActivator,
    RuntimePruneReport,
    _npm_sidecar_build,
    checkout_migration_max,
    prune_runtimes,
    retained_runtime_shas,
)
from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventStore
from hermes_orchestrator.orchestrator_workspace import ProcessRecord

NOW = datetime(2026, 8, 30, 12, tzinfo=UTC)


@pytest.fixture
def database(tmp_path: Path) -> Iterator[Database]:
    value = Database.open(tmp_path / "state.db")
    try:
        yield value
    finally:
        value.close()


@pytest.fixture(autouse=True)
def _fake_default_sidecar_build(monkeypatch: pytest.MonkeyPatch) -> None:
    """Materialization builds dist from the exported candidate source.

    Tests never run node tooling: the production npm builder is
    replaced with a deterministic fake whose output matches the fresh
    build ``add_fake_sidecar`` seeds into checkouts. Tests exercising
    the build contract itself inject their own builder explicitly.
    """

    def fake_build(sidecar: Path, **_kwargs: object) -> None:
        entry = sidecar / "dist" / "src" / "main.js"
        entry.parent.mkdir(parents=True, exist_ok=True)
        entry.write_bytes(b"// sidecar\n")

    monkeypatch.setattr(
        "hermes_orchestrator.activation._npm_sidecar_build", fake_build
    )


@pytest.fixture
def activator(database: Database) -> RuntimeActivator:
    return RuntimeActivator(
        database, events=EventStore(database), now=lambda: NOW
    )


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


def build_checkout(
    root: Path, *, schema: int, include_sidecar: bool = True
) -> Path:
    checkout = root / "checkout"
    migrations = checkout / "src" / "hermes_orchestrator" / "migrations"
    migrations.mkdir(parents=True)
    for version in (1, schema):
        (migrations / f"{version:04d}_x.sql").write_text("-- x\n")
    (checkout / "pyproject.toml").write_text("[project]\nname='x'\n")
    # Real sidecar builds (``dist/``) are gitignored, so a checkout that
    # later re-runs ``git add -A`` (as several tests do, to advance the
    # commit) must never pick it up either.
    (checkout / ".gitignore").write_text(
        "channels/hermes-control/dist/\n", encoding="utf-8"
    )
    git(checkout, "init", "-q")
    git(checkout, "add", "-A")
    git(checkout, "commit", "-qm", "init")
    if include_sidecar:
        add_fake_sidecar(checkout)
    return checkout


def add_fake_sidecar(checkout: Path, *, content: bytes = b"// sidecar\n") -> Path:
    """Materialize a fake built hermes-control sidecar under ``checkout``.

    The real sidecar build (``dist/``) is compiled JS output that Git
    never tracks, so it is written directly to the filesystem rather
    than committed — matching how the real checkout carries it.
    """

    sidecar = checkout / "channels" / "hermes-control"
    entry = sidecar / "dist" / "src" / "main.js"
    entry.parent.mkdir(parents=True, exist_ok=True)
    entry.write_bytes(content)
    (sidecar / "PROTOCOL.md").write_text("# protocol\n", encoding="utf-8")
    return entry


def test_a_clean_matched_checkout_activates_with_full_identity(
    database: Database, activator: RuntimeActivator, tmp_path: Path
) -> None:
    checkout = build_checkout(tmp_path, schema=database.schema_version())

    activation = activator.activate(
        checkout_root=checkout, binary_path=Path("/usr/local/bin/hermes")
    )

    assert activation.state == "active"
    assert activation.generation == 1
    assert len(activation.git_sha) == 40
    assert activation.checkout_root == str(checkout)
    assert activation.binary_path == "/usr/local/bin/hermes"
    assert activation.database_schema == database.schema_version()
    assert activator.current() == activation


def test_a_new_activation_supersedes_the_prior_one(
    database: Database, activator: RuntimeActivator, tmp_path: Path
) -> None:
    checkout = build_checkout(tmp_path, schema=database.schema_version())
    first = activator.activate(
        checkout_root=checkout, binary_path=Path("/bin/a")
    )
    second = activator.activate(
        checkout_root=checkout, binary_path=Path("/bin/b")
    )

    assert second.generation == first.generation + 1
    current = activator.current()
    assert current is not None
    assert current.activation_id == second.activation_id
    superseded = database.scalar(
        "SELECT state FROM runtime_activations WHERE activation_id = ?",
        (first.activation_id,),
    )
    assert str(superseded) == "superseded"


def test_a_dirty_checkout_is_refused_and_rolls_back_safely(
    database: Database, activator: RuntimeActivator, tmp_path: Path
) -> None:
    checkout = build_checkout(tmp_path, schema=database.schema_version())
    good = activator.activate(
        checkout_root=checkout, binary_path=Path("/bin/a")
    )
    (checkout / "src" / "hermes_orchestrator" / "extra.py").write_text("x\n")

    with pytest.raises(ActivationRefused, match="untracked"):
        activator.activate(checkout_root=checkout, binary_path=Path("/bin/b"))

    # The safe rollback: the prior activation is still the active one,
    # and the failed attempt is a durable record.
    current = activator.current()
    assert current is not None
    assert current.activation_id == good.activation_id
    failed = database.scalar(
        "SELECT COUNT(*) FROM runtime_activations WHERE state = 'failed'"
    )
    assert failed == 1


def test_a_schema_mismatched_checkout_is_refused(
    database: Database, activator: RuntimeActivator, tmp_path: Path
) -> None:
    checkout = build_checkout(
        tmp_path, schema=database.schema_version() + 5
    )

    with pytest.raises(ActivationRefused, match="mismatched"):
        activator.activate(checkout_root=checkout, binary_path=Path("/bin/a"))

    assert activator.current() is None


def test_a_stale_binary_without_git_is_refused(
    database: Database, activator: RuntimeActivator, tmp_path: Path
) -> None:
    checkout = tmp_path / "not-a-repo"
    checkout.mkdir()

    with pytest.raises(ActivationRefused, match="git HEAD"):
        activator.activate(checkout_root=checkout, binary_path=Path("/bin/a"))


def test_an_exported_artifact_refusal_names_the_supported_invocation(
    database: Database, activator: RuntimeActivator, tmp_path: Path
) -> None:
    """INFRA-506: runtime-activate run from the ACTIVE runtime artifact
    says where to run it from instead of only "no readable git HEAD"."""

    artifact = tmp_path / "runtimes" / ("a" * 40)
    artifact.mkdir(parents=True)
    (artifact / "RUNTIME_SHA").write_text("a" * 40 + "\n", encoding="ascii")

    with pytest.raises(ActivationRefused) as refusal:
        activator.activate(checkout_root=artifact, binary_path=Path("/bin/a"))

    message = str(refusal.value)
    assert "no readable git HEAD" in message
    assert "<state-dir>/checkouts/<sha>" in message
    assert "--repo-root" in message


def test_checkout_migration_max_reads_filename_prefixes(
    tmp_path: Path,
) -> None:
    migrations = tmp_path / "src" / "hermes_orchestrator" / "migrations"
    migrations.mkdir(parents=True)
    (migrations / "0001_a.sql").write_text("-- a\n")
    (migrations / "0042_b.sql").write_text("-- b\n")
    (migrations / "notes.txt").write_text("ignored\n")

    assert checkout_migration_max(tmp_path) == 42
    assert checkout_migration_max(tmp_path / "missing") == 0


class TestApplyProtocol:
    """Journaled apply with proven process rollback (Sol 032cd4a5)."""

    @staticmethod
    def build(
        database: Database, tmp_path: Path, name: str, *, schema: int
    ) -> Path:
        checkout = tmp_path / name
        migrations = checkout / "src" / "hermes_orchestrator" / "migrations"
        migrations.mkdir(parents=True)
        for version in (1, schema):
            (migrations / f"{version:04d}_x.sql").write_text("-- x\n")
        (checkout / "pyproject.toml").write_text("[project]\nname='x'\n")
        git(checkout, "init", "-q")
        git(checkout, "add", "-A")
        git(checkout, "commit", "-qm", "init")
        return checkout

    @staticmethod
    def applier_for(
        database: Database, kickstart: object
    ) -> tuple[RuntimeActivator, object]:
        from hermes_orchestrator.activation import ActivationApplier

        activator = RuntimeActivator(database, events=EventStore(database))
        applier = ActivationApplier(
            activator,
            database,
            kickstart=kickstart,  # type: ignore[arg-type]
            sleep=lambda _seconds: None,
            verify_timeout_seconds=0.0,
        )
        return activator, applier

    def journal_state(self, database: Database) -> str:
        return str(
            database.scalar(
                "SELECT state FROM activation_applies "
                "ORDER BY created_at DESC, rowid DESC LIMIT 1"
            )
        )

    def test_a_healthy_apply_is_journaled_and_verified(
        self, database: Database, tmp_path: Path
    ) -> None:
        checkout = self.build(
            database, tmp_path, "co-a", schema=database.schema_version()
        )
        holder: dict[str, object] = {}

        def kickstart() -> None:
            # The freshly supervised daemon proves itself durably.
            holder["activator"].confirm_startup(  # type: ignore[attr-defined]
                checkout_root=checkout,
                binary_path=Path("/bin/hermes"),
                pid=4242,
            )

        activator, applier = self.applier_for(database, kickstart)
        holder["activator"] = activator

        report = applier.apply(  # type: ignore[attr-defined]
            checkout_root=checkout, binary_path=Path("/bin/hermes")
        )

        assert report.state == "verified"
        assert report.verified_pid == 4242
        assert self.journal_state(database) == "verified"
        current = activator.current()
        assert current is not None
        assert current.generation == report.target_generation

    def test_a_dead_new_runtime_rolls_back_with_proof(
        self, database: Database, tmp_path: Path
    ) -> None:
        checkout_a = self.build(
            database, tmp_path, "co-a", schema=database.schema_version()
        )
        checkout_b = self.build(
            database, tmp_path, "co-b", schema=database.schema_version()
        )
        holder: dict[str, object] = {}
        kicks: list[int] = []

        def kickstart() -> None:
            kicks.append(1)
            if len(kicks) == 1:
                return  # the new runtime never comes up
            # The rollback restart proves the restored identity.
            holder["activator"].confirm_startup(  # type: ignore[attr-defined]
                checkout_root=checkout_a,
                binary_path=Path("/bin/a"),
                pid=777,
            )

        activator, applier = self.applier_for(database, kickstart)
        holder["activator"] = activator
        prior = activator.activate(
            checkout_root=checkout_a, binary_path=Path("/bin/a")
        )

        report = applier.apply(  # type: ignore[attr-defined]
            checkout_root=checkout_b, binary_path=Path("/bin/b")
        )

        assert report.state == "rolled_back"
        assert len(kicks) == 2
        assert self.journal_state(database) == "rolled_back"
        # INFRA-506: the reason names the failing probe -- what was
        # asked for, what came back, and the timeout.
        assert report.reason is not None
        assert "health probe waited 0s" in report.reason
        assert "daemon.started with activation_generation=" in report.reason
        assert "daemon.started: none since" in report.reason
        journaled = str(
            database.scalar(
                "SELECT reason FROM activation_applies "
                "ORDER BY created_at DESC, rowid DESC LIMIT 1"
            )
        )
        assert "restored prior identity" in journaled
        assert "failed: health probe waited 0s" in journaled
        current = activator.current()
        assert current is not None
        assert current.checkout_root == str(checkout_a)
        assert current.git_sha == prior.git_sha
        assert current.generation > prior.generation

    def test_an_unprovable_rollback_is_ambiguous_and_fails_closed(
        self, database: Database, tmp_path: Path
    ) -> None:
        from hermes_orchestrator.activation import ApplyFailed

        checkout_a = self.build(
            database, tmp_path, "co-a", schema=database.schema_version()
        )
        checkout_b = self.build(
            database, tmp_path, "co-b", schema=database.schema_version()
        )
        activator, applier = self.applier_for(
            database, lambda: None
        )
        activator.activate(
            checkout_root=checkout_a, binary_path=Path("/bin/a")
        )

        with pytest.raises(ApplyFailed, match="ambiguous"):
            applier.apply(  # type: ignore[attr-defined]
                checkout_root=checkout_b, binary_path=Path("/bin/b")
            )

        assert self.journal_state(database) == "ambiguous"

    def test_a_refused_target_journals_and_never_touches_the_process(
        self, database: Database, tmp_path: Path
    ) -> None:
        checkout = tmp_path / "not-a-repo"
        checkout.mkdir()
        kicks: list[int] = []
        _activator, applier = self.applier_for(
            database, lambda: kicks.append(1)
        )

        with pytest.raises(ActivationRefused):
            applier.apply(  # type: ignore[attr-defined]
                checkout_root=checkout, binary_path=Path("/bin/a")
            )

        assert kicks == []
        assert self.journal_state(database) == "refused"


class TestConfirmStartup:
    def test_bootstrap_activates_and_journals_the_start(
        self, database: Database, tmp_path: Path
    ) -> None:
        checkout = TestApplyProtocol.build(
            database, tmp_path, "co-a", schema=database.schema_version()
        )
        activator = RuntimeActivator(database, events=EventStore(database))

        confirmed = activator.confirm_startup(
            checkout_root=checkout, binary_path=Path("/bin/a"), pid=101
        )

        assert confirmed is not None
        assert confirmed.checkout_root == str(checkout)
        started = database.execute(
            "SELECT payload_json FROM events "
            "WHERE event_type = 'daemon.started'"
        ).fetchall()
        assert len(started) == 1

    def test_a_mismatched_daemon_never_self_activates(
        self, database: Database, tmp_path: Path
    ) -> None:
        """A daemon running foreign code must not supersede the active
        activation — that would silently undo a rollback."""

        checkout_a = TestApplyProtocol.build(
            database, tmp_path, "co-a", schema=database.schema_version()
        )
        checkout_b = TestApplyProtocol.build(
            database, tmp_path, "co-b", schema=database.schema_version()
        )
        activator = RuntimeActivator(database, events=EventStore(database))
        active = activator.activate(
            checkout_root=checkout_a, binary_path=Path("/bin/a")
        )

        confirmed = activator.confirm_startup(
            checkout_root=checkout_b, binary_path=Path("/bin/b"), pid=102
        )

        assert confirmed is None
        current = activator.current()
        assert current is not None
        assert current.activation_id == active.activation_id


def test_runtime_exec_resolves_the_active_checkout(
    database: Database, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The supervised entry point execs the daemon from the durable
    active activation, falling back to the configured repo root only
    when nothing was ever activated."""

    import argparse

    from hermes_orchestrator import cli as cli_module

    captured: dict[str, object] = {}
    monkeypatch.setattr(
        cli_module.os,
        "execvp",
        lambda file, argv: captured.update(file=file, argv=list(argv)),
    )
    arguments = argparse.Namespace(
        state_dir=tmp_path, repo_root=tmp_path / "stable", interval=30
    )

    assert cli_module._runtime_exec(arguments) == 1
    argv = captured["argv"]
    assert argv[argv.index("--project") + 1] == str(tmp_path / "stable")

    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO runtime_activations("
            "activation_id, schema_version, generation, binary_path, "
            "checkout_root, git_sha, database_schema, state, reason, "
            "activated_at, updated_at) VALUES ('act-1', 1, 1, '/bin/h', "
            "?, ?, 44, 'active', NULL, 't0', 't0')",
            (str(tmp_path / "live"), "f" * 40),
        )

    assert cli_module._runtime_exec(arguments) == 1
    argv = captured["argv"]
    assert argv[argv.index("--project") + 1] == str(tmp_path / "live")
    assert argv[argv.index("--repo-root") + 1] == str(tmp_path / "stable")
    assert argv[-2:] == ["--interval", "30"]


class TestFullIdentityConfirmation:
    """Sol 70e2dcf7: startup confirms only the complete identity."""

    def activate_at(
        self, database: Database, checkout: Path
    ) -> tuple[RuntimeActivator, object]:
        activator = RuntimeActivator(database, events=EventStore(database))
        activation = activator.activate(
            checkout_root=checkout, binary_path=Path("/bin/hermes")
        )
        return activator, activation

    def test_the_exact_recorded_identity_confirms(
        self, database: Database, tmp_path: Path
    ) -> None:
        checkout = build_checkout(tmp_path, schema=database.schema_version())
        activator, activation = self.activate_at(database, checkout)

        confirmed = activator.confirm_startup(
            checkout_root=checkout,
            binary_path=Path("/bin/hermes"),
            pid=1,
        )

        assert confirmed is not None
        assert confirmed.activation_id == activation.activation_id  # type: ignore[attr-defined]

    def test_an_advanced_head_at_the_same_path_fails_confirmation(
        self, database: Database, tmp_path: Path
    ) -> None:
        """The live worktree is mutable: changed code at the same path
        must never confirm an obsolete generation."""

        checkout = build_checkout(tmp_path, schema=database.schema_version())
        activator, _activation = self.activate_at(database, checkout)
        (checkout / "pyproject.toml").write_text("[project]\nname='y'\n")
        git(checkout, "add", "-A")
        git(checkout, "commit", "-qm", "advance")

        confirmed = activator.confirm_startup(
            checkout_root=checkout,
            binary_path=Path("/bin/hermes"),
            pid=2,
        )

        assert confirmed is None

    def test_a_changed_binary_path_fails_confirmation(
        self, database: Database, tmp_path: Path
    ) -> None:
        checkout = build_checkout(tmp_path, schema=database.schema_version())
        activator, _activation = self.activate_at(database, checkout)

        assert (
            activator.confirm_startup(
                checkout_root=checkout,
                binary_path=Path("/somewhere/else"),
                pid=3,
            )
            is None
        )

    def test_a_changed_database_schema_fails_confirmation(
        self, database: Database, tmp_path: Path
    ) -> None:
        checkout = build_checkout(tmp_path, schema=database.schema_version())
        activator, _activation = self.activate_at(database, checkout)
        with database.transaction() as connection:
            connection.execute(
                "INSERT INTO schema_migrations(version, applied_at) "
                "VALUES (9999, CURRENT_TIMESTAMP)"
            )

        assert (
            activator.confirm_startup(
                checkout_root=checkout,
                binary_path=Path("/bin/hermes"),
                pid=4,
            )
            is None
        )


class TestImmutableArtifacts:
    """Sol 70e2dcf7: activations run immutable exported artifacts."""

    def test_activate_artifact_exports_and_marks_the_exact_commit(
        self, database: Database, tmp_path: Path
    ) -> None:
        from hermes_orchestrator.activation import materialize_artifact

        checkout = build_checkout(tmp_path, schema=database.schema_version())
        state_dir = tmp_path / "state"
        activator = RuntimeActivator(database, events=EventStore(database))

        activation = activator.activate_artifact(
            source_checkout=checkout, state_dir=state_dir
        )

        artifact = Path(activation.checkout_root)
        assert artifact == state_dir / "runtimes" / activation.git_sha
        assert (artifact / "RUNTIME_SHA").read_text().strip() == (
            activation.git_sha
        )
        assert (artifact / "pyproject.toml").exists()
        assert activation.binary_path == str(
            artifact / ".venv" / "bin" / "hermes-orchestrator"
        )
        # Materialization is idempotent for the same commit.
        again = materialize_artifact(
            state_dir=state_dir,
            checkout_root=checkout,
            git_sha=activation.git_sha,
        )
        assert again == artifact

    def test_activation_seals_the_sidecar_read_only_with_its_hashes(
        self, database: Database, tmp_path: Path
    ) -> None:
        """INFRA-496: ``runtime-activate`` records the sidecar's content
        hash for the generation and makes its files read-only; a plain
        checkout activation (bootstrap) records no seal and chmods
        nothing."""

        import json

        from hermes_orchestrator.channel_trust import _dist_tree_sha256

        checkout = build_checkout(tmp_path, schema=database.schema_version())
        state_dir = tmp_path / "state"
        activator = RuntimeActivator(database, events=EventStore(database))

        activation = activator.activate_artifact(
            source_checkout=checkout, state_dir=state_dir
        )

        package = Path(activation.checkout_root) / "channels" / "hermes-control"
        files = [path for path in package.rglob("*") if path.is_file()]
        assert {path.name for path in files} >= {"main.js", "PROTOCOL.md"}
        for path in files:
            assert path.stat().st_mode & 0o222 == 0, path
        assert os.access(package / "dist" / "src", os.W_OK)
        payload = json.loads(
            database.scalar(
                "SELECT payload_json FROM events WHERE event_type = "
                "'runtime_activation.active' AND aggregate_id = ?",
                (activation.activation_id,),
            )
        )
        assert payload["sidecar_seal"] == {
            "package_root": str(package),
            "tree_sha256": _dist_tree_sha256(package),
        }

        plain = activator.activate(
            checkout_root=checkout, binary_path=Path("/usr/local/bin/hermes")
        )
        plain_payload = json.loads(
            database.scalar(
                "SELECT payload_json FROM events WHERE event_type = "
                "'runtime_activation.active' AND aggregate_id = ?",
                (plain.activation_id,),
            )
        )
        assert plain_payload["sidecar_seal"] is None
        source_entry = (
            checkout / "channels" / "hermes-control" / "dist" / "src" / "main.js"
        )
        assert os.access(source_entry, os.W_OK)

    def test_materialize_artifact_copies_the_sidecar_build_byte_identical(
        self, database: Database, tmp_path: Path
    ) -> None:
        """INFRA-197: the daemon can only launch the hermes-control
        sidecar from an artifact that actually carries the build."""

        from hermes_orchestrator.activation import materialize_artifact

        checkout = build_checkout(tmp_path, schema=database.schema_version())
        state_dir = tmp_path / "state"
        head = subprocess.run(
            ("git", "-C", str(checkout), "rev-parse", "HEAD"),
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()

        artifact = materialize_artifact(
            state_dir=state_dir, checkout_root=checkout, git_sha=head
        )

        source_entry = (
            checkout / "channels" / "hermes-control" / "dist" / "src" / "main.js"
        )
        artifact_entry = (
            artifact / "channels" / "hermes-control" / "dist" / "src" / "main.js"
        )
        assert artifact_entry.read_bytes() == source_entry.read_bytes()
        source_protocol = (
            checkout / "channels" / "hermes-control" / "PROTOCOL.md"
        )
        artifact_protocol = (
            artifact / "channels" / "hermes-control" / "PROTOCOL.md"
        )
        assert artifact_protocol.read_bytes() == source_protocol.read_bytes()

    def test_materialize_artifact_without_a_sidecar_build_is_refused(
        self, database: Database, tmp_path: Path
    ) -> None:
        """A source checkout that never built the sidecar must refuse
        materialization rather than silently produce an artifact that
        will later fail to launch the channel (channel.blocked)."""

        from hermes_orchestrator.activation import materialize_artifact

        checkout = build_checkout(
            tmp_path, schema=database.schema_version(), include_sidecar=False
        )
        state_dir = tmp_path / "state"
        head = subprocess.run(
            ("git", "-C", str(checkout), "rev-parse", "HEAD"),
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()

        with pytest.raises(ActivationRefused, match="sidecar"):
            materialize_artifact(
                state_dir=state_dir, checkout_root=checkout, git_sha=head
            )

        # A refused materialization never leaves a complete artifact
        # behind: no RUNTIME_SHA marker, no partial staging directory.
        target = state_dir / "runtimes" / head
        assert not target.exists()
        assert list((state_dir / "runtimes").glob(".*")) == []

    def test_rollback_survives_the_source_worktree_moving(
        self, database: Database, tmp_path: Path
    ) -> None:
        import shutil

        checkout = build_checkout(tmp_path, schema=database.schema_version())
        state_dir = tmp_path / "state"
        activator = RuntimeActivator(database, events=EventStore(database))
        prior = activator.activate_artifact(
            source_checkout=checkout, state_dir=state_dir
        )
        (checkout / "pyproject.toml").write_text("[project]\nname='y'\n")
        git(checkout, "add", "-A")
        git(checkout, "commit", "-qm", "advance")
        activator.activate_artifact(
            source_checkout=checkout, state_dir=state_dir
        )
        shutil.rmtree(checkout)  # the disposable worktree disappears

        restored = activator.reactivate(prior)

        assert restored.checkout_root == prior.checkout_root
        assert restored.git_sha == prior.git_sha
        current = activator.current()
        assert current is not None
        assert current.activation_id == restored.activation_id

    def test_a_rollback_with_a_missing_sidecar_records_a_null_seal(
        self, database: Database, tmp_path: Path
    ) -> None:
        """M1 (INFRA-496 critic follow-up): a rollback reinstates a
        generation that already ran once, so a seal failure on that
        path (its artifact's sidecar directory is gone) must not block
        reinstating it -- it records ``sidecar_seal: null`` instead of
        refusing. Forward activation still fails closed (see
        ``test_a_forward_activation_with_a_missing_sidecar_fails_closed``)."""

        import json
        import shutil

        checkout = build_checkout(tmp_path, schema=database.schema_version())
        state_dir = tmp_path / "state"
        activator = RuntimeActivator(database, events=EventStore(database))
        prior = activator.activate_artifact(
            source_checkout=checkout, state_dir=state_dir
        )
        (checkout / "pyproject.toml").write_text("[project]\nname='y'\n")
        git(checkout, "add", "-A")
        git(checkout, "commit", "-qm", "advance")
        activator.activate_artifact(
            source_checkout=checkout, state_dir=state_dir
        )
        shutil.rmtree(Path(prior.checkout_root) / "channels" / "hermes-control")

        restored = activator.reactivate(prior)

        assert restored.checkout_root == prior.checkout_root
        assert restored.git_sha == prior.git_sha
        current = activator.current()
        assert current is not None
        assert current.activation_id == restored.activation_id
        payload = json.loads(
            database.scalar(
                "SELECT payload_json FROM events WHERE event_type = "
                "'runtime_activation.active' AND aggregate_id = ?",
                (restored.activation_id,),
            )
        )
        assert payload["sidecar_seal"] is None

    def test_a_forward_activation_with_a_missing_sidecar_fails_closed(
        self, database: Database, tmp_path: Path
    ) -> None:
        """M5 (INFRA-496 critic follow-up): unlike a rollback, a
        forward activation whose seal fails (its freshly materialized
        artifact's sidecar directory is gone) is a durable ``failed``
        attempt, and the prior generation stays active."""

        import shutil

        checkout = build_checkout(tmp_path, schema=database.schema_version())
        state_dir = tmp_path / "state"
        activator = RuntimeActivator(database, events=EventStore(database))
        prior = activator.activate_artifact(
            source_checkout=checkout, state_dir=state_dir
        )
        (checkout / "pyproject.toml").write_text("[project]\nname='y'\n")
        git(checkout, "add", "-A")
        git(checkout, "commit", "-qm", "advance")

        def _drop_sidecar(artifact: Path) -> None:
            shutil.rmtree(artifact / "channels" / "hermes-control")

        with pytest.raises(ActivationRefused, match="sidecar"):
            activator.activate_artifact(
                source_checkout=checkout,
                state_dir=state_dir,
                prepare=_drop_sidecar,
            )

        current = activator.current()
        assert current is not None
        assert current.activation_id == prior.activation_id
        failed = database.execute(
            "SELECT state, reason FROM runtime_activations "
            "WHERE state = 'failed'"
        ).fetchone()
        assert failed is not None
        assert "sidecar" in failed["reason"]

    def test_a_schema_advancing_rollback_fails_closed(
        self, database: Database, tmp_path: Path
    ) -> None:
        checkout = build_checkout(tmp_path, schema=database.schema_version())
        state_dir = tmp_path / "state"
        activator = RuntimeActivator(database, events=EventStore(database))
        prior = activator.activate_artifact(
            source_checkout=checkout, state_dir=state_dir
        )
        with database.transaction() as connection:
            connection.execute(
                "INSERT INTO schema_migrations(version, applied_at) "
                "VALUES (9999, CURRENT_TIMESTAMP)"
            )

        with pytest.raises(ActivationRefused, match="database snapshot"):
            activator.reactivate(prior)

    def test_a_schema_advancing_target_is_refused_before_migration(
        self, database: Database, tmp_path: Path
    ) -> None:
        """A target carrying migrations beyond the live schema is
        refused before anything irreversible; the journal records the
        refusal and no process is touched."""

        from hermes_orchestrator.activation import ActivationApplier

        checkout = build_checkout(
            tmp_path, schema=database.schema_version() + 3
        )
        state_dir = tmp_path / "state"
        kicks: list[int] = []
        activator = RuntimeActivator(database, events=EventStore(database))
        applier = ActivationApplier(
            activator,
            database,
            kickstart=lambda: kicks.append(1),
            sleep=lambda _s: None,
            verify_timeout_seconds=0.0,
        )

        with pytest.raises(ActivationRefused, match="mismatched"):
            applier.apply(
                checkout_root=checkout, artifact_state_dir=state_dir
            )

        assert kicks == []
        state = database.scalar(
            "SELECT state FROM activation_applies "
            "ORDER BY created_at DESC, rowid DESC LIMIT 1"
        )
        assert str(state) == "refused"

    def test_a_failed_artifact_target_restores_the_prior_artifact(
        self, database: Database, tmp_path: Path
    ) -> None:
        """Distinct target failure causes a supervised restart with an
        exact prior-identity proof before rollback is recorded."""

        from hermes_orchestrator.activation import ActivationApplier

        checkout = build_checkout(tmp_path, schema=database.schema_version())
        state_dir = tmp_path / "state"
        activator = RuntimeActivator(database, events=EventStore(database))
        prior = activator.activate_artifact(
            source_checkout=checkout, state_dir=state_dir
        )
        (checkout / "pyproject.toml").write_text("[project]\nname='y'\n")
        git(checkout, "add", "-A")
        git(checkout, "commit", "-qm", "advance")
        kicks: list[int] = []

        def kickstart() -> None:
            kicks.append(1)
            if len(kicks) == 1:
                return  # the distinct new artifact never comes up
            activator.confirm_startup(
                checkout_root=Path(prior.checkout_root),
                binary_path=Path(prior.binary_path),
                pid=555,
            )

        applier = ActivationApplier(
            activator,
            database,
            kickstart=kickstart,
            sleep=lambda _s: None,
            verify_timeout_seconds=0.0,
        )

        report = applier.apply(
            checkout_root=checkout, artifact_state_dir=state_dir
        )

        assert report.state == "rolled_back"
        assert len(kicks) == 2
        current = activator.current()
        assert current is not None
        assert current.checkout_root == prior.checkout_root
        assert current.git_sha == prior.git_sha


def test_activation_maintains_the_derived_active_pointer(
    database: Database, tmp_path: Path
) -> None:
    """The shell bootstrap reads runtimes/ACTIVE; every artifact
    activation and rollback refreshes it atomically."""

    checkout = build_checkout(tmp_path, schema=database.schema_version())
    state_dir = tmp_path / "state"
    activator = RuntimeActivator(database, events=EventStore(database))

    prior = activator.activate_artifact(
        source_checkout=checkout, state_dir=state_dir
    )
    pointer = state_dir / "runtimes" / "ACTIVE"
    assert pointer.read_text().strip() == prior.checkout_root

    (checkout / "pyproject.toml").write_text("[project]\nname='y'\n")
    git(checkout, "add", "-A")
    git(checkout, "commit", "-qm", "advance")
    fresh = activator.activate_artifact(
        source_checkout=checkout, state_dir=state_dir
    )
    assert pointer.read_text().strip() == fresh.checkout_root

    activator.reactivate(prior)
    assert pointer.read_text().strip() == prior.checkout_root


class TestFleetCoherence:
    """Sol 3be95878: ledger, pointer, and supervised fleet move as one."""

    def test_a_ledger_failure_leaves_the_pointer_on_the_prior_artifact(
        self, database: Database, tmp_path: Path
    ) -> None:
        """An injected activation-ledger failure after artifact
        preparation must leave ACTIVE naming the prior artifact, so no
        service can ever resolve the uncommitted target."""

        checkout = build_checkout(tmp_path, schema=database.schema_version())
        state_dir = tmp_path / "state"
        events = EventStore(database)
        activator = RuntimeActivator(database, events=events)
        prior = activator.activate_artifact(
            source_checkout=checkout, state_dir=state_dir
        )
        (checkout / "pyproject.toml").write_text("[project]\nname='y'\n")
        git(checkout, "add", "-A")
        git(checkout, "commit", "-qm", "advance")

        class ExplodingEvents:
            def append(self, connection, event):  # type: ignore[no-untyped-def]
                if event.event_type == "runtime_activation.active":
                    raise RuntimeError("ledger write refused")
                return events.append(connection, event)

        broken = RuntimeActivator(
            database,
            events=ExplodingEvents(),  # type: ignore[arg-type]
        )

        with pytest.raises(RuntimeError, match="ledger write refused"):
            broken.activate_artifact(
                source_checkout=checkout, state_dir=state_dir
            )

        pointer = state_dir / "runtimes" / "ACTIVE"
        assert pointer.read_text().strip() == prior.checkout_root
        current = activator.current()
        assert current is not None
        assert current.activation_id == prior.activation_id

    def test_a_pointer_publish_failure_restores_the_prior_activation(
        self,
        database: Database,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        checkout = build_checkout(tmp_path, schema=database.schema_version())
        state_dir = tmp_path / "state"
        activator = RuntimeActivator(database, events=EventStore(database))
        prior = activator.activate_artifact(
            source_checkout=checkout, state_dir=state_dir
        )
        (checkout / "pyproject.toml").write_text("[project]\nname='y'\n")
        git(checkout, "add", "-A")
        git(checkout, "commit", "-qm", "advance")

        def refuse_pointer(_artifact: Path) -> None:
            raise OSError("disk said no")

        monkeypatch.setattr(
            RuntimeActivator, "_write_active_pointer", staticmethod(refuse_pointer)
        )
        with pytest.raises(ActivationRefused, match="prior activation was restored"):
            activator.activate_artifact(
                source_checkout=checkout, state_dir=state_dir
            )
        monkeypatch.undo()

        current = activator.current()
        assert current is not None
        assert current.activation_id == prior.activation_id
        pointer = state_dir / "runtimes" / "ACTIVE"
        assert pointer.read_text().strip() == prior.checkout_root
        failed = database.scalar(
            "SELECT COUNT(*) FROM runtime_activations "
            "WHERE state = 'failed' AND reason LIKE '%pointer%'"
        )
        assert failed == 1

    @staticmethod
    def fleet_applier(
        database: Database, activator: RuntimeActivator, kickstart
    ):
        from hermes_orchestrator.activation import ActivationApplier

        return ActivationApplier(
            activator,
            database,
            kickstart=kickstart,
            sleep=lambda _s: None,
            verify_timeout_seconds=0.0,
            verify_services=("daemon", "console"),
        )

    def confirm_both(
        self, activator: RuntimeActivator, root: Path, binary: Path
    ) -> None:
        activator.confirm_startup(
            checkout_root=root, binary_path=binary, pid=100, service="daemon"
        )
        activator.confirm_startup(
            checkout_root=root,
            binary_path=binary,
            pid=101,
            service="console",
            bootstrap=False,
        )

    def test_a_verified_apply_requires_both_services_on_the_target(
        self, database: Database, tmp_path: Path
    ) -> None:
        checkout = build_checkout(tmp_path, schema=database.schema_version())
        state_dir = tmp_path / "state"
        activator = RuntimeActivator(database, events=EventStore(database))

        def kickstart() -> None:
            active = activator.current()
            assert active is not None
            self.confirm_both(
                activator,
                Path(active.checkout_root),
                Path(active.binary_path),
            )

        applier = self.fleet_applier(database, activator, kickstart)
        report = applier.apply(
            checkout_root=checkout, artifact_state_dir=state_dir
        )

        assert report.state == "verified"

    def test_an_operations_failure_rolls_both_services_back(
        self, database: Database, tmp_path: Path
    ) -> None:
        """The daemon proves the target but the console never does:
        the whole fleet rolls back to the prior activation, and the
        rollback itself is verified on both services."""

        checkout = build_checkout(tmp_path, schema=database.schema_version())
        state_dir = tmp_path / "state"
        activator = RuntimeActivator(database, events=EventStore(database))
        prior = activator.activate_artifact(
            source_checkout=checkout, state_dir=state_dir
        )
        (checkout / "pyproject.toml").write_text("[project]\nname='y'\n")
        git(checkout, "add", "-A")
        git(checkout, "commit", "-qm", "advance")
        kicks: list[int] = []

        def kickstart() -> None:
            kicks.append(1)
            active = activator.current()
            assert active is not None
            root = Path(active.checkout_root)
            binary = Path(active.binary_path)
            if len(kicks) == 1:
                # Only the daemon comes up on the target generation.
                activator.confirm_startup(
                    checkout_root=root,
                    binary_path=binary,
                    pid=200,
                    service="daemon",
                )
                return
            self.confirm_both(activator, root, binary)

        applier = self.fleet_applier(database, activator, kickstart)
        report = applier.apply(
            checkout_root=checkout, artifact_state_dir=state_dir
        )

        assert report.state == "rolled_back"
        assert len(kicks) == 2
        current = activator.current()
        assert current is not None
        assert current.git_sha == prior.git_sha

    def test_an_unverifiable_fleet_rollback_is_ambiguous(
        self, database: Database, tmp_path: Path
    ) -> None:
        from hermes_orchestrator.activation import ApplyFailed

        checkout = build_checkout(tmp_path, schema=database.schema_version())
        state_dir = tmp_path / "state"
        activator = RuntimeActivator(database, events=EventStore(database))
        activator.activate_artifact(
            source_checkout=checkout, state_dir=state_dir
        )
        (checkout / "pyproject.toml").write_text("[project]\nname='y'\n")
        git(checkout, "add", "-A")
        git(checkout, "commit", "-qm", "advance")

        def kickstart() -> None:
            active = activator.current()
            assert active is not None
            # The console never reports on either generation.
            activator.confirm_startup(
                checkout_root=Path(active.checkout_root),
                binary_path=Path(active.binary_path),
                pid=300,
                service="daemon",
            )

        applier = self.fleet_applier(database, activator, kickstart)
        with pytest.raises(ApplyFailed, match="ambiguous"):
            applier.apply(
                checkout_root=checkout, artifact_state_dir=state_dir
            )

    def test_serve_console_refuses_a_mismatched_identity(
        self, database: Database, tmp_path: Path, capsys
    ) -> None:
        import argparse
        from types import SimpleNamespace

        from hermes_orchestrator import cli as cli_module

        checkout = build_checkout(tmp_path, schema=database.schema_version())
        activator = RuntimeActivator(database, events=EventStore(database))
        activator.activate(
            checkout_root=checkout, binary_path=Path("/bin/other")
        )
        arguments = argparse.Namespace(host="127.0.0.1", port=8787)
        from hermes_orchestrator.config import PolicyConfig

        settings = SimpleNamespace(
            state_dir=tmp_path,
            projects={},
            repo_root=tmp_path,
            policy=PolicyConfig(),
        )

        code = cli_module._serve_console(arguments, settings)  # type: ignore[arg-type]

        assert code == 1
        assert "does not match the active activation" in (
            capsys.readouterr().err
        )
        journaled = database.execute(
            "SELECT payload_json FROM events "
            "WHERE event_type = 'console.started'"
        ).fetchall()
        assert len(journaled) == 1


class TestSidecarBuildContract:
    """Operator scope correction 344b2274: the materialized dist is
    built from the exported candidate source by an injected builder;
    the mutable checkout's dist is never packaged."""

    @staticmethod
    def head(checkout: Path) -> str:
        return subprocess.run(
            ("git", "-C", str(checkout), "rev-parse", "HEAD"),
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()

    def test_a_stale_checkout_dist_is_never_packaged(
        self, database: Database, tmp_path: Path
    ) -> None:
        """The exported candidate source is built and that build's
        output is materialized; the checkout's own (stale) dist bytes
        are ignored entirely."""

        from hermes_orchestrator.activation import materialize_artifact

        checkout = build_checkout(tmp_path, schema=database.schema_version())
        # Tracked sidecar build inputs at the candidate commit.
        entry = checkout / "channels" / "hermes-control" / "src" / "main.ts"
        entry.parent.mkdir(parents=True, exist_ok=True)
        entry.write_text("export const version = 2\n", encoding="utf-8")
        git(checkout, "add", "-A")
        git(checkout, "commit", "-qm", "sidecar source")
        # The mutable checkout dist is stale relative to that source.
        add_fake_sidecar(checkout, content=b"// stale local build\n")
        built_from: list[Path] = []

        def build(sidecar: Path, **_kwargs: object) -> None:
            built_from.append(sidecar)
            source = (sidecar / "src" / "main.ts").read_text(encoding="utf-8")
            out = sidecar / "dist" / "src" / "main.js"
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_text("// built\n" + source, encoding="utf-8")

        state_dir = tmp_path / "state"
        artifact = materialize_artifact(
            state_dir=state_dir,
            checkout_root=checkout,
            git_sha=self.head(checkout),
            build_sidecar=build,
        )

        packaged = (
            artifact / "channels" / "hermes-control" / "dist" / "src" / "main.js"
        ).read_text(encoding="utf-8")
        assert packaged == "// built\nexport const version = 2\n"
        assert packaged.encode() != b"// stale local build\n"
        # The build ran exactly once, against the exported candidate
        # source under the state directory — never the mutable checkout.
        assert len(built_from) == 1
        assert not str(built_from[0]).startswith(str(checkout))
        assert str(built_from[0]).startswith(str(state_dir))

    def test_a_failed_candidate_build_aborts_before_activation(
        self, database: Database, tmp_path: Path
    ) -> None:
        """A candidate-side build failure records a durable failed
        attempt and leaves the prior activation (and its derived ACTIVE
        pointer) untouched — the existing safe-rollback pattern."""

        checkout = build_checkout(tmp_path, schema=database.schema_version())
        state_dir = tmp_path / "state"
        activator = RuntimeActivator(database, events=EventStore(database))
        prior = activator.activate_artifact(
            source_checkout=checkout, state_dir=state_dir
        )
        (checkout / "pyproject.toml").write_text("[project]\nname='y'\n")
        git(checkout, "add", "-A")
        git(checkout, "commit", "-qm", "advance")

        def broken_build(sidecar: Path, **_kwargs: object) -> None:
            raise RuntimeError("tsc exited 2")

        failing = RuntimeActivator(
            database,
            events=EventStore(database),
            sidecar_build=broken_build,
        )
        with pytest.raises(ActivationRefused, match="sidecar build"):
            failing.activate_artifact(
                source_checkout=checkout, state_dir=state_dir
            )

        # The prior activation stays active; the refusal is durable.
        current = activator.current()
        assert current is not None
        assert current.activation_id == prior.activation_id
        failed = database.scalar(
            "SELECT COUNT(*) FROM runtime_activations WHERE state = 'failed'"
        )
        assert failed == 1
        # No artifact — complete or partial — exists for the failed
        # candidate, and the ACTIVE pointer still names the prior one.
        assert not (state_dir / "runtimes" / self.head(checkout)).exists()
        pointer = state_dir / "runtimes" / "ACTIVE"
        assert pointer.read_text().strip() == prior.checkout_root

    def test_npm_sidecar_build_disables_audit_and_fund(
        self, tmp_path: Path
    ) -> None:
        """INFRA-241: a bulk audit request inside ``npm ci`` stalled
        activation for 5+ minutes. Both the argv flags and the
        equivalent env vars turn audit/fund network work off, while
        install semantics (still ``npm ci``, still the exact lockfile),
        the build step, and the bounded per-step timeout are
        unchanged."""

        sidecar = tmp_path / "sidecar"
        sidecar.mkdir()
        calls: list[dict[str, object]] = []

        def recorded_run(
            argv: tuple[str, ...], **kwargs: object
        ) -> subprocess.CompletedProcess[str]:
            calls.append({"argv": tuple(argv), **kwargs})
            return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

        _npm_sidecar_build(sidecar, run=recorded_run)

        assert [call["argv"] for call in calls] == [
            ("npm", "ci", "--no-audit", "--no-fund"),
            ("npm", "run", "build"),
        ]
        for call in calls:
            assert call["cwd"] == str(sidecar)
            # The bounded per-step timeout is unchanged by this fix.
            assert call["timeout"] == 600
            assert call["check"] is False
            env = call["env"]
            assert env is not None
            assert env["NPM_CONFIG_AUDIT"] == "false"
            assert env["NPM_CONFIG_FUND"] == "false"
            # The real environment is carried through (PATH etc.), not
            # replaced by a stripped-down one.
            assert env.get("PATH") == os.environ.get("PATH")

    def test_npm_sidecar_build_step_failure_still_surfaces_detail(
        self, tmp_path: Path
    ) -> None:
        """The existing refusal-with-detail behavior for a failing
        build step is unchanged by the argv/env fix."""

        sidecar = tmp_path / "sidecar"
        sidecar.mkdir()

        def failing_run(
            argv: tuple[str, ...], **_kwargs: object
        ) -> subprocess.CompletedProcess[str]:
            return subprocess.CompletedProcess(
                argv, 1, stdout="", stderr="tsc exited 2"
            )

        with pytest.raises(ActivationRefused, match="tsc exited 2"):
            _npm_sidecar_build(sidecar, run=failing_run)


class TestFleetRestartExceptions:
    """Sol ff45468d: every partial fleet-restart failure enters the
    same journaled rollback protocol as a missing health proof."""

    @staticmethod
    def setup_fleet(
        database: Database, tmp_path: Path
    ) -> tuple[RuntimeActivator, Path, Path, object]:
        activator = RuntimeActivator(database, events=EventStore(database))
        checkout = build_checkout(tmp_path, schema=database.schema_version())
        state_dir = tmp_path / "state"
        prior = activator.activate_artifact(
            source_checkout=checkout, state_dir=state_dir
        )
        (checkout / "pyproject.toml").write_text("[project]\nname='y'\n")
        git(checkout, "add", "-A")
        git(checkout, "commit", "-qm", "advance")
        return activator, checkout, state_dir, prior

    @staticmethod
    def confirm_fleet(activator: RuntimeActivator) -> None:
        active = activator.current()
        assert active is not None
        for pid, service in ((900, "daemon"), (901, "console")):
            activator.confirm_startup(
                checkout_root=Path(active.checkout_root),
                binary_path=Path(active.binary_path),
                pid=pid,
                service=service,
                bootstrap=False,
            )

    def applier(self, database, activator, kickstart):
        return TestFleetCoherence.fleet_applier(
            database, activator, kickstart
        )

    def last_state(self, database: Database) -> str:
        return str(
            database.scalar(
                "SELECT state FROM activation_applies "
                "ORDER BY created_at DESC, rowid DESC LIMIT 1"
            )
        )

    def test_a_partial_target_restart_rolls_the_fleet_back(
        self, database: Database, tmp_path: Path
    ) -> None:
        """The daemon kickstarted but the operations restart raised:
        both services restart onto the prior generation and the apply
        records rolled_back."""

        activator, checkout, state_dir, prior = self.setup_fleet(
            database, tmp_path
        )
        kicks: list[int] = []

        def kickstart() -> None:
            kicks.append(1)
            if len(kicks) == 1:
                active = activator.current()
                assert active is not None
                activator.confirm_startup(
                    checkout_root=Path(active.checkout_root),
                    binary_path=Path(active.binary_path),
                    pid=800,
                    service="daemon",
                    bootstrap=False,
                )
                raise RuntimeError("operations kickstart refused")
            self.confirm_fleet(activator)

        report = self.applier(database, activator, kickstart).apply(
            checkout_root=checkout, artifact_state_dir=state_dir
        )

        assert report.state == "rolled_back"
        assert len(kicks) == 2
        current = activator.current()
        assert current is not None
        assert current.git_sha == prior.git_sha  # type: ignore[attr-defined]
        assert self.last_state(database) == "rolled_back"

    def test_a_total_target_restart_failure_restores_the_prior(
        self, database: Database, tmp_path: Path
    ) -> None:
        activator, checkout, state_dir, prior = self.setup_fleet(
            database, tmp_path
        )
        kicks: list[int] = []

        def kickstart() -> None:
            kicks.append(1)
            if len(kicks) == 1:
                raise RuntimeError("launchctl refused entirely")
            self.confirm_fleet(activator)

        report = self.applier(database, activator, kickstart).apply(
            checkout_root=checkout, artifact_state_dir=state_dir
        )

        assert report.state == "rolled_back"
        current = activator.current()
        assert current is not None
        assert current.git_sha == prior.git_sha  # type: ignore[attr-defined]

    def test_a_failed_rollback_restart_is_ambiguous(
        self, database: Database, tmp_path: Path
    ) -> None:
        from hermes_orchestrator.activation import ApplyFailed

        activator, checkout, state_dir, _prior = self.setup_fleet(
            database, tmp_path
        )

        def kickstart() -> None:
            raise RuntimeError("launchctl always refuses")

        with pytest.raises(ApplyFailed, match="ambiguous"):
            self.applier(database, activator, kickstart).apply(
                checkout_root=checkout, artifact_state_dir=state_dir
            )

        assert self.last_state(database) == "ambiguous"

    def test_incomplete_prior_proofs_after_target_failure_are_ambiguous(
        self, database: Database, tmp_path: Path
    ) -> None:
        from hermes_orchestrator.activation import ApplyFailed

        activator, checkout, state_dir, _prior = self.setup_fleet(
            database, tmp_path
        )
        kicks: list[int] = []

        def kickstart() -> None:
            kicks.append(1)
            if len(kicks) == 1:
                raise RuntimeError("target restart refused")
            active = activator.current()
            assert active is not None
            # Only the daemon proves the restored generation.
            activator.confirm_startup(
                checkout_root=Path(active.checkout_root),
                binary_path=Path(active.binary_path),
                pid=810,
                service="daemon",
                bootstrap=False,
            )

        with pytest.raises(ApplyFailed, match="ambiguous"):
            self.applier(database, activator, kickstart).apply(
                checkout_root=checkout, artifact_state_dir=state_dir
            )

        assert self.last_state(database) == "ambiguous"

    def test_every_post_activation_exception_ends_terminal(
        self, database: Database, tmp_path: Path, monkeypatch
    ) -> None:
        """Even an unexpected internal failure after activation leaves
        activation_applies terminal, never activated or restarted."""

        from hermes_orchestrator.activation import ApplyFailed

        activator, checkout, state_dir, _prior = self.setup_fleet(
            database, tmp_path
        )
        applier = self.applier(database, activator, lambda: None)
        monkeypatch.setattr(
            applier,
            "_await_services",
            lambda *_a, **_k: (_ for _ in ()).throw(
                OSError("verification substrate failed")
            ),
        )

        with pytest.raises(ApplyFailed, match="ambiguous"):
            applier.apply(
                checkout_root=checkout, artifact_state_dir=state_dir
            )

        assert self.last_state(database) == "ambiguous"

    def test_activation_kickstart_skips_photon_when_proven_not_loaded(
        self, database: Database, tmp_path: Path
    ) -> None:
        """INFRA-179 packet 3: a kickstart that proves Photon is NOT
        loaded (launchctl print rc 113) returns no extra services; the
        apply verifies only the base daemon/console set and succeeds
        without ever requiring a photon-gateway start proof."""

        activator, checkout, state_dir, _prior = self.setup_fleet(
            database, tmp_path
        )

        def kickstart() -> tuple[str, ...]:
            self.confirm_fleet(activator)
            return ()

        report = self.applier(database, activator, kickstart).apply(
            checkout_root=checkout, artifact_state_dir=state_dir
        )

        assert report.state == "verified"

    def test_activation_kickstart_requires_photon_verification_when_proven_loaded(
        self, database: Database, tmp_path: Path
    ) -> None:
        """INFRA-179 packet 3: a kickstart that proves Photon loaded
        (rc 0) adds ``"photon-gateway"`` to the services THIS apply
        must verify -- the daemon and console prove out on the target
        generation but Photon never itself reports started, so the
        whole fleet (Photon included) still rolls back."""

        activator, checkout, state_dir, prior = self.setup_fleet(
            database, tmp_path
        )
        kicks: list[int] = []

        def kickstart() -> tuple[str, ...]:
            kicks.append(1)
            active = activator.current()
            assert active is not None
            root = Path(active.checkout_root)
            binary = Path(active.binary_path)
            for pid, service in ((900, "daemon"), (901, "console")):
                activator.confirm_startup(
                    checkout_root=root,
                    binary_path=binary,
                    pid=pid,
                    service=service,
                    bootstrap=False,
                )
            if len(kicks) == 1:
                # Target generation: Photon proves loaded but never
                # itself reports started.
                return ("photon-gateway",)
            # Rollback generation: Photon proves loaded AND reports
            # started, so the rollback fully verifies.
            activator.confirm_startup(
                checkout_root=root,
                binary_path=binary,
                pid=902,
                service="photon-gateway",
                bootstrap=False,
            )
            return ("photon-gateway",)

        report = self.applier(database, activator, kickstart).apply(
            checkout_root=checkout, artifact_state_dir=state_dir
        )

        assert report.state == "rolled_back"
        assert len(kicks) == 2
        current = activator.current()
        assert current is not None
        assert current.git_sha == prior.git_sha  # type: ignore[attr-defined]

    def test_activation_kickstart_verifies_photon_when_proven_loaded(
        self, database: Database, tmp_path: Path
    ) -> None:
        """The positive case: Photon proven loaded AND its own started
        proof lands on the target generation -- the apply verifies."""

        activator, checkout, state_dir, _prior = self.setup_fleet(
            database, tmp_path
        )

        def kickstart() -> tuple[str, ...]:
            active = activator.current()
            assert active is not None
            root = Path(active.checkout_root)
            binary = Path(active.binary_path)
            for pid, service in (
                (900, "daemon"),
                (901, "console"),
                (902, "photon-gateway"),
            ):
                activator.confirm_startup(
                    checkout_root=root,
                    binary_path=binary,
                    pid=pid,
                    service=service,
                    bootstrap=False,
                )
            return ("photon-gateway",)

        report = self.applier(database, activator, kickstart).apply(
            checkout_root=checkout, artifact_state_dir=state_dir
        )

        assert report.state == "verified"

    def test_activation_kickstart_fails_closed_on_ambiguous_photon_inspection(
        self, database: Database, tmp_path: Path
    ) -> None:
        """INFRA-179 packet 3: a kickstart that cannot prove Photon
        loaded or not loaded (``PhotonInspectionAmbiguous``) must never
        let the apply report success with a possibly still-loaded,
        stale Photon gateway running -- it rides the SAME
        failure/rollback path as any other kickstart exception."""

        from hermes_orchestrator.activation import PhotonInspectionAmbiguous

        activator, checkout, state_dir, prior = self.setup_fleet(
            database, tmp_path
        )
        kicks: list[int] = []

        def kickstart() -> tuple[str, ...]:
            kicks.append(1)
            if len(kicks) == 1:
                raise PhotonInspectionAmbiguous(
                    "launchctl print returned an unproven code 1"
                )
            self.confirm_fleet(activator)
            return ()

        report = self.applier(database, activator, kickstart).apply(
            checkout_root=checkout, artifact_state_dir=state_dir
        )

        assert report.state == "rolled_back"
        assert len(kicks) == 2
        current = activator.current()
        assert current is not None
        assert current.git_sha == prior.git_sha  # type: ignore[attr-defined]

    def test_activation_ambiguous_photon_inspection_during_rollback_is_ambiguous(
        self, database: Database, tmp_path: Path
    ) -> None:
        """When even the rollback kickstart cannot prove Photon's
        state, the whole apply is ambiguous -- never a successful
        report -- exactly like any other rollback-restart failure."""

        from hermes_orchestrator.activation import (
            ApplyFailed,
            PhotonInspectionAmbiguous,
        )

        activator, checkout, state_dir, _prior = self.setup_fleet(
            database, tmp_path
        )

        def kickstart() -> tuple[str, ...]:
            raise PhotonInspectionAmbiguous("launchctl print timed out")

        with pytest.raises(ApplyFailed, match="ambiguous"):
            self.applier(database, activator, kickstart).apply(
                checkout_root=checkout, artifact_state_dir=state_dir
            )

        assert self.last_state(database) == "ambiguous"


class TestEffectiveConfigReadBack:
    """INFRA-276: the startup proof carries the process's own config
    read-back so a configuration adoption verifies the supervised
    generation from the process itself."""

    def test_confirm_startup_journals_the_effective_config(
        self, database: Database, tmp_path: Path
    ) -> None:
        checkout = TestApplyProtocol.build(
            database, tmp_path, "co-a", schema=database.schema_version()
        )
        activator = RuntimeActivator(
            database, events=EventStore(database), now=lambda: NOW
        )
        snapshot = {
            "schema_version": 1,
            "hashes": {"config/policies.yaml": "ab" * 32},
            "policy": {"mode": "active", "experiments": {}},
            "topology": {"version": None, "error": None},
        }

        confirmed = activator.confirm_startup(
            checkout_root=checkout,
            binary_path=Path("/bin/a"),
            pid=7,
            effective_config=snapshot,
        )

        assert confirmed is not None
        proof = activator.find_service_start(
            "daemon", generation=confirmed.generation, since=NOW.isoformat()
        )
        assert proof is not None
        assert proof["effective_config"] == snapshot

    def test_a_startup_without_a_read_back_records_none(
        self, database: Database, tmp_path: Path
    ) -> None:
        checkout = TestApplyProtocol.build(
            database, tmp_path, "co-a", schema=database.schema_version()
        )
        activator = RuntimeActivator(
            database, events=EventStore(database), now=lambda: NOW
        )

        confirmed = activator.confirm_startup(
            checkout_root=checkout, binary_path=Path("/bin/a"), pid=8
        )

        assert confirmed is not None
        proof = activator.find_service_start(
            "daemon", generation=confirmed.generation, since=NOW.isoformat()
        )
        assert proof is not None
        assert proof["effective_config"] is None


class TestRuntimePrune:
    """INFRA-585 S4: class E -- bounded ``runtimes/<sha>`` retention.

    Every activation here runs the real entry point
    (``RuntimeActivator.activate_artifact``), never :func:`prune_runtimes`
    as a bypass: the prune this class proves is the one that fires
    automatically once an activation is recorded active
    (``activation.py``'s ``_commit_active_artifact``).
    """

    @staticmethod
    def _activate_five(
        database: Database, tmp_path: Path, *, keep_generations: int = 2
    ) -> tuple[RuntimeActivator, Path, list[object]]:
        checkout = build_checkout(tmp_path, schema=database.schema_version())
        state_dir = tmp_path / "state"
        activator = RuntimeActivator(
            database,
            events=EventStore(database),
            now=lambda: NOW,
            keep_generations=keep_generations,
        )
        generations = [
            activator.activate_artifact(source_checkout=checkout, state_dir=state_dir)
        ]
        for index in range(4):
            (checkout / "pyproject.toml").write_text(f"[project]\nname='y{index}'\n")
            git(checkout, "add", "-A")
            git(checkout, "commit", "-qm", f"advance {index}")
            _age_runtime_markers(state_dir / "runtimes")
            generations.append(
                activator.activate_artifact(
                    source_checkout=checkout, state_dir=state_dir
                )
            )
        return activator, state_dir, generations

    def test_normal_keeps_active_plus_k_prior_generations(
        self, database: Database, tmp_path: Path
    ) -> None:
        activator, state_dir, generations = self._activate_five(
            database, tmp_path, keep_generations=2
        )

        runtimes = state_dir / "runtimes"
        remaining = {p.name for p in runtimes.iterdir() if p.name != "ACTIVE"}
        kept_shas = {generation.git_sha for generation in generations[-3:]}
        assert remaining == kept_shas
        assert len(remaining) == 3
        report = activator.last_runtime_prune
        assert report is not None
        assert isinstance(report, RuntimePruneReport)
        # ``last_runtime_prune`` only reports what THIS pass removed --
        # generation 0 was already removed by an earlier activation's
        # pass (once the window slid past it), so by generation 5 only
        # generation 1 is still on disk to remove. What matters is the
        # end state: both superseded-beyond-the-window generations are
        # gone, and every removal this or any prior pass reported is
        # one of them.
        removed_shas = {sha for sha, _reason in report.removed}
        assert removed_shas <= {generations[0].git_sha, generations[1].git_sha}
        assert not (runtimes / generations[0].git_sha).exists()
        assert not (runtimes / generations[1].git_sha).exists()

    def test_replay_removes_nothing_and_writes_nothing(
        self, database: Database, tmp_path: Path
    ) -> None:
        _activator, state_dir, _generations = self._activate_five(
            database, tmp_path, keep_generations=2
        )
        runtimes = state_dir / "runtimes"
        before = {p.name for p in runtimes.iterdir()}
        before_count = database.scalar("SELECT COUNT(*) FROM runtime_activations")

        report = prune_runtimes(database, runtimes_dir=runtimes, keep_generations=2)

        assert report.removed == ()
        after = {p.name for p in runtimes.iterdir()}
        assert after == before
        assert (
            database.scalar("SELECT COUNT(*) FROM runtime_activations") == before_count
        )

    def test_rollback_finds_the_prior_generation_after_pruning(
        self, database: Database, tmp_path: Path
    ) -> None:
        activator, _state_dir, generations = self._activate_five(
            database, tmp_path, keep_generations=2
        )
        prior = generations[-2]  # the immediately prior generation

        restored = activator.reactivate(prior)

        assert restored.git_sha == prior.git_sha
        current = activator.current()
        assert current is not None
        assert current.activation_id == restored.activation_id

    def test_an_interrupted_removal_is_finished_on_the_next_pass(
        self, database: Database, tmp_path: Path
    ) -> None:
        _activator, state_dir, _generations = self._activate_five(
            database, tmp_path, keep_generations=2
        )
        runtimes = state_dir / "runtimes"
        leftover_sha = "9" * 40
        trash = runtimes / f".{leftover_sha}.rm-99999"
        trash.mkdir()
        (trash / "partial").write_text("x")

        report = prune_runtimes(database, runtimes_dir=runtimes, keep_generations=2)

        assert leftover_sha in report.finished
        assert not trash.exists()

    def test_active_generation_is_never_removed(
        self, database: Database, tmp_path: Path
    ) -> None:
        activator, state_dir, _generations = self._activate_five(
            database, tmp_path, keep_generations=2
        )
        runtimes = state_dir / "runtimes"
        active = activator.current()
        assert active is not None

        # keep_generations=0 called directly still must never remove the
        # ACTIVE generation -- the active-state check is unconditional,
        # not merely a side effect of a positive keep window.
        report = prune_runtimes(database, runtimes_dir=runtimes, keep_generations=0)

        assert (runtimes / active.git_sha).is_dir()
        assert active.git_sha not in {sha for sha, _reason in report.removed}

    def test_a_dir_with_a_mismatched_marker_is_never_removed(
        self, database: Database, tmp_path: Path
    ) -> None:
        _activator, state_dir, _generations = self._activate_five(
            database, tmp_path, keep_generations=2
        )
        runtimes = state_dir / "runtimes"
        foreign_sha = "f" * 40
        foreign = runtimes / foreign_sha
        foreign.mkdir()
        (foreign / "RUNTIME_SHA").write_text(("0" * 40) + "\n", encoding="ascii")

        report = prune_runtimes(database, runtimes_dir=runtimes, keep_generations=2)

        assert foreign.is_dir()
        assert foreign_sha not in {sha for sha, _reason in report.removed}
        assert any(sha == foreign_sha for sha, _reason in report.kept)

    def test_a_dir_with_no_marker_at_all_is_never_removed(
        self, database: Database, tmp_path: Path
    ) -> None:
        _activator, state_dir, _generations = self._activate_five(
            database, tmp_path, keep_generations=2
        )
        runtimes = state_dir / "runtimes"
        foreign_sha = "e" * 40
        (runtimes / foreign_sha).mkdir()

        report = prune_runtimes(database, runtimes_dir=runtimes, keep_generations=2)

        assert (runtimes / foreign_sha).is_dir()
        assert foreign_sha not in {sha for sha, _reason in report.removed}

    def test_a_dir_a_live_process_argv_names_is_kept_in_use(
        self, database: Database, tmp_path: Path
    ) -> None:
        """A daemon, sidecar, or seat hook launched from an older
        generation can still be running when a fresh one activates.
        Python lazy-imports modules, so removing ``runtimes/<sha>`` out
        from under such a process could crash it later -- it is kept
        ``"in_use"`` instead, even though nothing else protects it."""

        _activator, state_dir, _generations = self._activate_five(
            database, tmp_path, keep_generations=2
        )
        runtimes = state_dir / "runtimes"
        orphan_sha = "d" * 40
        orphan = runtimes / orphan_sha
        orphan.mkdir()
        (orphan / "RUNTIME_SHA").write_text(orphan_sha + "\n", encoding="ascii")
        binary = orphan / ".venv" / "bin" / "hermes-orchestrator"

        def live_process_under_orphan() -> tuple[ProcessRecord, ...]:
            return (ProcessRecord(pid=4242, ppid=1, command=f"{binary} daemon"),)

        report = prune_runtimes(
            database,
            runtimes_dir=runtimes,
            keep_generations=2,
            process_table=live_process_under_orphan,
            grace_seconds=0,
        )

        assert orphan.is_dir()
        assert orphan_sha not in {sha for sha, _reason in report.removed}
        assert (orphan_sha, "in_use") in report.kept

    def test_a_failed_process_scan_removes_nothing(
        self, database: Database, tmp_path: Path
    ) -> None:
        """The scan is the only thing standing between a superseded
        generation and removal -- if it cannot be trusted, nothing in
        this pass is removed, fail-closed, and every directory that was
        a removal candidate is reported ``"process_scan_unavailable"``."""

        _activator, state_dir, _generations = self._activate_five(
            database, tmp_path, keep_generations=2
        )
        runtimes = state_dir / "runtimes"
        orphan_sha = "c" * 40
        orphan = runtimes / orphan_sha
        orphan.mkdir()
        (orphan / "RUNTIME_SHA").write_text(orphan_sha + "\n", encoding="ascii")
        before = {p.name for p in runtimes.iterdir()}

        def failing_scan() -> tuple[ProcessRecord, ...]:
            raise OSError("ps unavailable")

        report = prune_runtimes(
            database,
            runtimes_dir=runtimes,
            keep_generations=2,
            process_table=failing_scan,
            grace_seconds=0,
        )

        assert report.removed == ()
        assert {p.name for p in runtimes.iterdir()} == before
        assert (orphan_sha, "process_scan_unavailable") in report.kept

    def test_retained_runtime_shas_always_includes_the_prior(
        self, database: Database, tmp_path: Path
    ) -> None:
        _activator, state_dir, generations = self._activate_five(
            database, tmp_path, keep_generations=1
        )

        retained = retained_runtime_shas(
            database, runtimes_dir=state_dir / "runtimes", keep_generations=1
        )

        assert retained == {generations[-1].git_sha, generations[-2].git_sha}


LAUNCHD = (ProcessRecord(pid=1, ppid=0, command="/sbin/launchd"),)


def _age_runtime_markers(runtimes: Path, *, seconds: float = 7200.0) -> None:
    """Every existing ``runtimes/<sha>/RUNTIME_SHA`` backdated past the
    materialisation grace: the generations were activated hours apart,
    so only the one being (re)materialized now is inside the grace."""

    if not runtimes.is_dir():
        return
    for marker in runtimes.glob("*/RUNTIME_SHA"):
        old = marker.stat().st_mtime - seconds
        os.utime(marker, (old, old))


def _seed_runtime(runtimes: Path, sha: str) -> Path:
    target = runtimes / sha
    target.mkdir(parents=True)
    (target / "RUNTIME_SHA").write_text(sha + "\n", encoding="ascii")
    return target


def _seed_generations(database: Database, runtimes: Path, shas: list[str]) -> None:
    """``runtime_activations`` rows exactly as ``_record_attempt`` writes
    them: the last sha ACTIVE, every earlier one superseded."""

    with database.transaction() as connection:
        for generation, sha in enumerate(shas, start=1):
            connection.execute(
                "INSERT INTO runtime_activations(activation_id, schema_version, "
                "generation, binary_path, checkout_root, git_sha, "
                "database_schema, state, reason, activated_at, updated_at) "
                "VALUES (?, 1, ?, '/bin/h', ?, ?, 1, ?, NULL, 't', 't')",
                (
                    f"a{generation}",
                    generation,
                    str(runtimes / sha),
                    sha,
                    "active" if generation == len(shas) else "superseded",
                ),
            )
    for sha in shas:
        _seed_runtime(runtimes, sha)


class TestRuntimePruneKeepDecision:
    """INFRA-585 S4 critique: class E decides on INFRA-298's keep-set
    (``runtime.inventory_runtimes`` + ``runtime_keep_set_decision``) plus
    in-flight applies, never a second, weaker one."""

    SHAS = ("a" * 40, "b" * 40, "c" * 40)
    IN_FLIGHT = "d" * 40

    def seeded(self, database: Database, tmp_path: Path) -> Path:
        runtimes = tmp_path / "state" / "runtimes"
        _seed_generations(database, runtimes, list(self.SHAS))
        return runtimes

    def test_a_materialized_runtime_an_intended_apply_names_is_kept(
        self, database: Database, tmp_path: Path
    ) -> None:
        """The critic's repro: an in-flight activation has written
        RUNTIME_SHA and renamed into place but ``prepare`` has not
        finished, so no ledger row names it yet. The intended apply row
        alone (no grace) keeps it; the generation beyond the window
        still goes."""

        runtimes = self.seeded(database, tmp_path)
        in_flight = _seed_runtime(runtimes, self.IN_FLIGHT)
        with database.transaction() as connection:
            connection.execute(
                "INSERT INTO activation_applies(apply_id, target_checkout, "
                "prior_generation, target_generation, state, reason, "
                "created_at, updated_at) VALUES (?, ?, 3, NULL, 'intended', "
                "NULL, 't', 't')",
                (
                    f"activate:{self.IN_FLIGHT}",
                    str(tmp_path / "state" / "checkouts" / self.IN_FLIGHT),
                ),
            )

        report = prune_runtimes(
            database,
            runtimes_dir=runtimes,
            keep_generations=1,
            process_table=lambda: LAUNCHD,
            grace_seconds=0,
        )

        assert in_flight.is_dir()
        assert (self.IN_FLIGHT, "apply_in_flight") in report.kept
        assert {sha for sha, _reason in report.removed} == {self.SHAS[0]}
        assert (runtimes / self.SHAS[1]).is_dir()  # immediate rollback

    def test_a_just_materialized_runtime_without_an_apply_is_kept(
        self, database: Database, tmp_path: Path
    ) -> None:
        """A plain ``runtime-activate`` journals no apply row; the
        materialisation grace covers its prepare -> commit window, and
        an abandoned one is reclaimed once the grace has passed."""

        runtimes = self.seeded(database, tmp_path)
        in_flight = _seed_runtime(runtimes, self.IN_FLIGHT)

        report = prune_runtimes(
            database,
            runtimes_dir=runtimes,
            keep_generations=2,
            process_table=lambda: LAUNCHD,
        )
        assert in_flight.is_dir()
        assert (self.IN_FLIGHT, "materialized, not yet activated") in report.kept

        old = in_flight.stat().st_mtime - 7200
        os.utime(in_flight / "RUNTIME_SHA", (old, old))
        report = prune_runtimes(
            database,
            runtimes_dir=runtimes,
            keep_generations=2,
            process_table=lambda: LAUNCHD,
        )
        assert not in_flight.exists()
        assert self.IN_FLIGHT in {sha for sha, _reason in report.removed}

    def test_a_real_apply_keeps_its_artifact_through_a_concurrent_prune(
        self, database: Database, tmp_path: Path
    ) -> None:
        """End to end: a prune (daemon yellow pass, ``worktree-cleanup
        --now``) running while ``ActivationApplier.apply`` is inside
        ``prepare`` leaves the not-yet-active artifact alone."""

        from hermes_orchestrator.activation import ActivationApplier

        checkout = build_checkout(tmp_path, schema=database.schema_version())
        state_dir = tmp_path / "state"
        activator = RuntimeActivator(database, events=EventStore(database))
        activator.activate_artifact(source_checkout=checkout, state_dir=state_dir)
        (checkout / "pyproject.toml").write_text("[project]\nname='y'\n")
        git(checkout, "add", "-A")
        git(checkout, "commit", "-qm", "advance")
        survived: list[bool] = []

        def prepare(artifact: Path) -> None:
            prune_runtimes(
                database,
                runtimes_dir=artifact.parent,
                keep_generations=1,
                process_table=lambda: LAUNCHD,
                grace_seconds=0,
            )
            survived.append(artifact.is_dir())

        def kickstart() -> None:
            active = activator.current()
            assert active is not None
            activator.confirm_startup(
                checkout_root=Path(active.checkout_root),
                binary_path=Path(active.binary_path),
                pid=100,
            )

        applier = ActivationApplier(
            activator,
            database,
            kickstart=kickstart,
            sleep=lambda _s: None,
            verify_timeout_seconds=0.0,
        )
        report = applier.apply(
            checkout_root=checkout, artifact_state_dir=state_dir, prepare=prepare
        )

        assert survived == [True]
        assert report.state == "verified"

    def test_a_prune_failure_inside_activation_still_journals_activated(
        self,
        database: Database,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from hermes_orchestrator import activation as activation_module
        from hermes_orchestrator.activation import ActivationApplier

        checkout = build_checkout(tmp_path, schema=database.schema_version())
        state_dir = tmp_path / "state"
        activator = RuntimeActivator(database, events=EventStore(database))
        states: list[str] = []

        def raising_prune(*_args: object, **_kwargs: object) -> RuntimePruneReport:
            raise FileNotFoundError("a concurrent pruner removed it")

        monkeypatch.setattr(activation_module, "prune_runtimes", raising_prune)

        def kickstart() -> None:
            states.append(
                str(
                    database.scalar(
                        "SELECT state FROM activation_applies "
                        "ORDER BY created_at DESC, rowid DESC LIMIT 1"
                    )
                )
            )
            active = activator.current()
            assert active is not None
            activator.confirm_startup(
                checkout_root=Path(active.checkout_root),
                binary_path=Path(active.binary_path),
                pid=100,
            )

        applier = ActivationApplier(
            activator,
            database,
            kickstart=kickstart,
            sleep=lambda _s: None,
            verify_timeout_seconds=0.0,
        )
        report = applier.apply(checkout_root=checkout, artifact_state_dir=state_dir)

        assert states == ["activated"]
        assert report.state == "verified"
        assert report.runtime_prune is not None
        assert report.runtime_prune.error is not None
        assert "FileNotFoundError" in report.runtime_prune.error

    def test_prune_itself_never_raises(
        self,
        database: Database,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from hermes_orchestrator import activation as activation_module

        runtimes = self.seeded(database, tmp_path)

        def broken_plan(*_args: object, **_kwargs: object) -> None:
            raise OSError("scandir failed")

        monkeypatch.setattr(activation_module, "_runtime_keep_plan", broken_plan)

        report = prune_runtimes(database, runtimes_dir=runtimes, keep_generations=1)

        assert report.removed == ()
        assert report.error == "OSError: scandir failed"

    def test_a_concurrent_removal_of_the_same_dir_is_a_no_op(
        self, database: Database, tmp_path: Path
    ) -> None:
        """Two pruners on one directory: the other wins the rename right
        after this pass re-checked it; this pass records nothing and
        raises nothing."""

        runtimes = self.seeded(database, tmp_path)
        victim = runtimes / self.SHAS[0]

        def rival_wins() -> tuple[ProcessRecord, ...]:
            if victim.exists():
                victim.rename(runtimes / f".{self.SHAS[0]}.rm-1-rival")
            return LAUNCHD

        report = prune_runtimes(
            database,
            runtimes_dir=runtimes,
            keep_generations=1,
            process_table=rival_wins,
            grace_seconds=0,
        )

        assert report.error is None
        assert report.removed == ()
        assert not victim.exists()
        # The rival's trash is finished by the next pass.
        again = prune_runtimes(
            database,
            runtimes_dir=runtimes,
            keep_generations=1,
            process_table=lambda: LAUNCHD,
        )
        assert self.SHAS[0] in again.finished
        assert not (runtimes / f".{self.SHAS[0]}.rm-1-rival").exists()

    def test_trust_anchor_and_process_lease_runtimes_are_kept(
        self, database: Database, tmp_path: Path
    ) -> None:
        import psutil

        shas = ["1" * 40, "2" * 40, *self.SHAS]
        runtimes = tmp_path / "state" / "runtimes"
        _seed_generations(database, runtimes, shas)
        anchored, leased = runtimes / shas[0], runtimes / shas[1]
        me = psutil.Process(os.getpid())
        with database.transaction() as connection:
            connection.execute(
                "INSERT INTO channel_trust_anchors(anchor_id, cell_id, "
                "profile_alias, canonical_entry_path, entry_owner_uid, "
                "entry_sha256, dist_tree_sha256, manifest_name, "
                "manifest_version, channel_entry, build_mtime, "
                "launch_argv_template_json, workspace_uuid, surface_uuid, "
                "session_id, prompt_pattern, state, created_at, retired_at) "
                "VALUES ('anchor-1', 'cell-1', 'lead', ?, 501, 'e', 'd', "
                "'hermes-control', '1.0.0', 'dist/src/main.js', 't', '[]', "
                "'w', 's', 'sess', NULL, 'active', 't', NULL)",
                (str(anchored / "channels/hermes-control/dist/src/main.js"),),
            )
            connection.execute(
                "INSERT INTO process_leases(lease_id, worker_id, project_key, "
                "kind, pid, pgid, executable, cwd, create_time, state, "
                "last_signal, stop_checkpoint_id, stop_reason, exit_code, "
                "acquired_at, updated_at) VALUES ('lease-1', NULL, 'infra', "
                "'daemon', ?, ?, '/bin/h', ?, ?, 'active', NULL, NULL, NULL, "
                "NULL, 't', 't')",
                (os.getpid(), os.getpgid(0), str(leased), me.create_time()),
            )

        report = prune_runtimes(
            database,
            runtimes_dir=runtimes,
            keep_generations=1,
            process_table=lambda: LAUNCHD,
            grace_seconds=0,
        )

        kept = dict(report.kept)
        assert anchored.is_dir() and "referenced" in kept[shas[0]]
        assert leased.is_dir() and "live_process" in kept[shas[1]]
        assert {sha for sha, _reason in report.removed} == {self.SHAS[0]}

    def test_prune_residue_is_not_an_unexpected_dotfile(
        self, database: Database, tmp_path: Path
    ) -> None:
        from hermes_orchestrator.runtime import inventory_runtimes

        runtimes = self.seeded(database, tmp_path)
        trash = runtimes / f".{'9' * 40}.rm-4242-deadbeef"
        trash.mkdir()

        reasons = {
            observation.path: observation.unknown_reason
            for observation in inventory_runtimes(tmp_path / "state", database)
        }

        assert reasons[str(trash)] == "prune_residue"
        assert "unexpected_dotfile" not in reasons.values()


def test_configured_keep_generations_reaches_the_activation_prune(
    tmp_path: Path,
) -> None:
    """``policy.runtime_retention.keep_generations: 5`` from a real config
    root is what every CLI-built activator prunes by (INFRA-585 S4
    critique): seven activations leave the active generation plus five."""

    from hermes_orchestrator.cli import _runtime_activator
    from hermes_orchestrator.config import load_settings

    config_root = tmp_path / "config-root"
    (config_root / "config").mkdir(parents=True)
    (config_root / "config/projects.yaml").write_text(
        "projects:\n"
        "  demo:\n"
        "    linear_team: ENG\n"
        f"    repo_path: {config_root}\n"
        "    integration_branch: main\n"
        "    github_repo: owner/demo\n",
        encoding="utf-8",
    )
    (config_root / "config/policies.yaml").write_text(
        "mode: observe\nruntime_retention:\n  keep_generations: 5\n",
        encoding="utf-8",
    )
    state_dir = tmp_path / "state"
    settings = load_settings(config_root, state_dir)
    database = Database.open(tmp_path / "state.db")
    try:
        checkout = build_checkout(tmp_path, schema=database.schema_version())
        activator = _runtime_activator(database, settings)
        generations = [
            activator.activate_artifact(source_checkout=checkout, state_dir=state_dir)
        ]
        for index in range(6):
            (checkout / "pyproject.toml").write_text(f"[project]\nname='z{index}'\n")
            git(checkout, "add", "-A")
            git(checkout, "commit", "-qm", f"advance {index}")
            _age_runtime_markers(state_dir / "runtimes")
            generations.append(
                activator.activate_artifact(
                    source_checkout=checkout, state_dir=state_dir
                )
            )
    finally:
        database.close()

    runtimes = state_dir / "runtimes"
    remaining = {path.name for path in runtimes.iterdir() if path.name != "ACTIVE"}
    assert remaining == {generation.git_sha for generation in generations[-6:]}


class TestRuntimePruneCorrection9c01:
    """Correction 9c01fce3 packet 3 -- through ``activate_artifact``."""

    def test_reactivating_an_old_sha_keeps_its_reused_artifact_through_prepare(
        self, database: Database, tmp_path: Path
    ) -> None:
        """A previously activated sha OUTSIDE the keep window is activated
        again (a plain ``runtime-activate`` / rollback to an old sha, no
        apply row). ``materialize_artifact`` reuses its artifact and
        refreshes the marker; a prune running inside ``prepare`` (a
        concurrent pressure pass) must not remove it just because a
        ledger row once activated that sha."""

        checkout = build_checkout(tmp_path, schema=database.schema_version())
        state_dir = tmp_path / "state"
        activator = RuntimeActivator(
            database, events=EventStore(database), keep_generations=1
        )
        first = activator.activate_artifact(
            source_checkout=checkout, state_dir=state_dir
        )
        for index in range(2):
            (checkout / "pyproject.toml").write_text(f"[project]\nname='r{index}'\n")
            git(checkout, "add", "-A")
            git(checkout, "commit", "-qm", f"advance {index}")
            activator.activate_artifact(source_checkout=checkout, state_dir=state_dir)
        runtimes = state_dir / "runtimes"
        # Still on disk (inside the grace at the last prune), outside the
        # window of the active generation plus one.
        assert (runtimes / first.git_sha).is_dir()
        _age_runtime_markers(runtimes)
        git(checkout, "checkout", "-q", first.git_sha)
        survived: list[bool] = []

        def prepare(artifact: Path) -> None:
            report = prune_runtimes(
                database,
                runtimes_dir=artifact.parent,
                keep_generations=1,
                process_table=lambda: LAUNCHD,
            )
            assert first.git_sha not in {sha for sha, _reason in report.removed}
            survived.append(artifact.is_dir())

        again = activator.activate_artifact(
            source_checkout=checkout, state_dir=state_dir, prepare=prepare
        )

        assert survived == [True]
        assert again.git_sha == first.git_sha
        current = activator.current()
        assert current is not None and current.git_sha == first.git_sha
        assert (runtimes / first.git_sha).is_dir()
        # Packet 6(c): the activation's own prune outcome is journaled.
        journaled = [
            str(row["event_type"])
            for row in database.execute(
                "SELECT event_type FROM events WHERE aggregate_type = "
                "'runtime_activation' AND event_type = "
                "'runtime_activation.runtimes_pruned'"
            ).fetchall()
        ]
        assert len(journaled) == 4

    def test_a_sha_reactivated_twice_does_not_use_up_the_window(
        self, database: Database, tmp_path: Path
    ) -> None:
        """Ledger: 1, 2, 3, then A three times (the active sha re-activated
        twice). With ``keep_generations=2`` the window is A plus TWO
        DISTINCT superseded shas (3 and 2); only 1 is removable."""

        active = "a" * 40
        shas = ["1" * 40, "2" * 40, "3" * 40, active, active, active]
        runtimes = tmp_path / "state" / "runtimes"
        with database.transaction() as connection:
            for generation, sha in enumerate(shas, start=1):
                connection.execute(
                    "INSERT INTO runtime_activations(activation_id, "
                    "schema_version, generation, binary_path, checkout_root, "
                    "git_sha, database_schema, state, reason, activated_at, "
                    "updated_at) VALUES (?, 1, ?, '/bin/h', ?, ?, 1, ?, NULL, "
                    "'t', 't')",
                    (
                        f"a{generation}",
                        generation,
                        str(runtimes / sha),
                        sha,
                        "active" if generation == len(shas) else "superseded",
                    ),
                )
        for sha in dict.fromkeys(shas):
            _seed_runtime(runtimes, sha)

        report = prune_runtimes(
            database,
            runtimes_dir=runtimes,
            keep_generations=2,
            process_table=lambda: LAUNCHD,
            grace_seconds=0,
        )

        assert {sha for sha, _reason in report.removed} == {"1" * 40}
        for kept in (active, "3" * 40, "2" * 40):
            assert (runtimes / kept).is_dir()
        assert retained_runtime_shas(
            database, runtimes_dir=runtimes, keep_generations=2, grace_seconds=0
        ) >= {active, "3" * 40, "2" * 40}
