"""Journaled, reversible configuration adoption (INFRA-276)."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import socket
import subprocess
import threading
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from hermes_orchestrator.activation import RuntimeActivator
from hermes_orchestrator.config import effective_config_snapshot, load_settings
from hermes_orchestrator.config_adoption import (
    REASON_INTERRUPTED_BEFORE_MUTATION,
    REASON_RECOVERY_REQUIRED,
    REASON_TARGET_CLAIMED,
    REASON_TARGET_DIVERGED,
    ConfigAdopter,
    ConfigAdoptionFailed,
    ConfigAdoptionRefused,
)
from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventStore

NOW = datetime(2026, 8, 30, 12, tzinfo=UTC)
HERMES_BINARY = Path("/bin/hermes")


@pytest.fixture
def database(tmp_path: Path) -> Iterator[Database]:
    value = Database.open(tmp_path / "state.db")
    try:
        yield value
    finally:
        value.close()


def git(checkout: Path, *args: str) -> None:
    """Real git in a tmp_path repo, never touching the operator's git config."""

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


def current_head(checkout: Path) -> str:
    return subprocess.run(
        ("git", "-C", str(checkout), "rev-parse", "HEAD"),
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def build_target(tmp_path: Path, *, name: str = "target") -> Path:
    """A live, mutable config repo: clean adoptable baseline, one dirty
    unrelated tracked file, one untracked unrelated file, and a
    git-ignored local overlay -- everything except the adopted path(s)
    must survive an adoption byte-for-byte."""

    target = tmp_path / name
    config = target / "config"
    config.mkdir(parents=True)
    (config / "projects.yaml").write_text(
        "projects:\n"
        "  agent-orchestration:\n"
        "    linear_team: ENG\n"
        f"    repo_path: {target}\n"
        "    integration_branch: main\n"
        "    github_repo: owner/agent-orchestration\n",
        encoding="utf-8",
    )
    (config / "policies.yaml").write_text(
        "mode: observe\nmax_unresolved_ci_merges: 2\n", encoding="utf-8"
    )
    (config / "playbooks.yaml").write_text("steps: []\n", encoding="utf-8")
    (target / ".gitignore").write_text(
        "config/policies.local.yaml\n", encoding="utf-8"
    )
    git(target, "init", "-q")
    git(target, "add", "-A")
    git(target, "commit", "-qm", "init")

    # A dirty tracked file UNRELATED to any adopted path -- must be
    # tolerated and must survive untouched.
    (config / "playbooks.yaml").write_text("steps: [noop]\n", encoding="utf-8")
    # An untracked file UNRELATED to any adopted path -- same.
    (config / "roles.yaml").write_text("projects: {}\n", encoding="utf-8")
    # A git-ignored local overlay -- same.
    (config / "policies.local.yaml").write_text(
        "context_prepare_percent: 65\n", encoding="utf-8"
    )
    return target


def build_source(
    tmp_path: Path,
    name: str,
    *,
    schema: int,
    config_files: dict[str, str] | None = None,
) -> Path:
    """A minimal, activatable checkout carrying the given config files."""

    checkout = tmp_path / name
    migrations = checkout / "src" / "hermes_orchestrator" / "migrations"
    migrations.mkdir(parents=True)
    for version in (1, schema):
        (migrations / f"{version:04d}_x.sql").write_text("-- x\n")
    (checkout / "pyproject.toml").write_text("[project]\nname='x'\n")
    for relative, content in (config_files or {}).items():
        path = checkout / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    git(checkout, "init", "-q")
    git(checkout, "add", "-A")
    git(checkout, "commit", "-qm", "init")
    return checkout


SOURCE_POLICIES_YAML = (
    "experiments:\n"
    "  agent-orchestration:\n"
    "    experiment_id: infra-262-lane-intent\n"
    "    variant_id: treatment\n"
    "throughput:\n"
    "  rehearsal_database: template-clone\n"
)


def build_activated_source(
    database: Database,
    tmp_path: Path,
    activator: RuntimeActivator,
    *,
    name: str = "source",
    config_files: dict[str, str] | None = None,
) -> Path:
    files = {"config/policies.yaml": SOURCE_POLICIES_YAML}
    if config_files:
        files.update(config_files)
    source = build_source(
        tmp_path, name, schema=database.schema_version(), config_files=files
    )
    activator.activate(checkout_root=source, binary_path=HERMES_BINARY)
    return source


def make_activator(database: Database) -> RuntimeActivator:
    return RuntimeActivator(database, events=EventStore(database), now=lambda: NOW)


def confirming_kickstart(
    activator: RuntimeActivator,
    source: Path,
    target: Path,
    state_dir: Path,
    pids: Iterator[int],
) -> object:
    def kickstart() -> None:
        activator.confirm_startup(
            checkout_root=source,
            binary_path=HERMES_BINARY,
            pid=next(pids),
            effective_config=effective_config_snapshot(
                load_settings(target, state_dir)
            ),
        )

    return kickstart


def journal_row(database: Database, adoption_id: str) -> dict[str, object]:
    row = database.execute(
        "SELECT * FROM config_adoptions WHERE adoption_id = ?", (adoption_id,)
    ).fetchone()
    assert row is not None
    return dict(row)


def events_of(database: Database, event_type: str) -> list[dict[str, object]]:
    rows = database.execute(
        "SELECT payload_json FROM events WHERE event_type = ?", (event_type,)
    ).fetchall()
    return [json.loads(row["payload_json"]) for row in rows]


class TestHappyPath:
    def test_adopting_one_file_leaves_everything_else_byte_identical(
        self, database: Database, tmp_path: Path
    ) -> None:
        target = build_target(tmp_path)
        activator = make_activator(database)
        source = build_activated_source(database, tmp_path, activator)
        state_dir = tmp_path / "state"

        before_policies = (target / "config/policies.yaml").read_bytes()
        before_playbooks = (target / "config/playbooks.yaml").read_bytes()
        before_roles = (target / "config/roles.yaml").read_bytes()
        before_local = (target / "config/policies.local.yaml").read_bytes()

        pids = iter(range(9001, 9010))
        adopter = ConfigAdopter(
            activator,
            database,
            target_root=target,
            state_dir=state_dir,
            kickstart=confirming_kickstart(activator, source, target, state_dir, pids),
            now=lambda: NOW,
            sleep=lambda _seconds: None,
            verify_timeout_seconds=0.0,
        )

        report = adopter.adopt(
            runtime_sha=current_head(source),
            generation=None,
            paths=["config/policies.yaml"],
        )

        assert report.state == "verified"
        assert report.reason is None
        assert report.verified_pid == 9001

        after_policies = (target / "config/policies.yaml").read_bytes()
        source_policies = (source / "config/policies.yaml").read_bytes()
        assert after_policies == source_policies
        assert after_policies != before_policies

        assert (target / "config/playbooks.yaml").read_bytes() == before_playbooks
        assert (target / "config/roles.yaml").read_bytes() == before_roles
        assert (
            target / "config/policies.local.yaml"
        ).read_bytes() == before_local

        assert report.read_back is not None
        assert report.read_back["policy"]["experiments"]["agent-orchestration"] == {
            "experiment_id": "infra-262-lane-intent",
            "variant_id": "treatment",
        }

        settings_after = load_settings(target, state_dir)
        assert settings_after.policy.context_prepare_percent == 65
        assert "agent-orchestration" in settings_after.policy.experiments

        row = journal_row(database, report.adoption_id)
        assert row["state"] == "verified"
        before_hashes = json.loads(str(row["before_hashes_json"]))
        after_hashes = json.loads(str(row["after_hashes_json"]))
        assert before_hashes == {"config/policies.yaml": sha256(before_policies)}
        assert after_hashes == {"config/policies.yaml": sha256(source_policies)}

        backup_file = (
            state_dir
            / "backups"
            / f"config-adopt-{report.adoption_id}"
            / "config"
            / "policies.yaml"
        )
        assert backup_file.read_bytes() == before_policies

        verified_events = events_of(database, "config_adoption.verified")
        assert len(verified_events) == 1
        assert verified_events[0]["generation"] == report.generation


class TestValidationRefusals:
    def test_an_injected_load_failure_is_refused(
        self, database: Database, tmp_path: Path
    ) -> None:
        target = build_target(tmp_path)
        activator = make_activator(database)
        source = build_activated_source(database, tmp_path, activator)
        state_dir = tmp_path / "state"
        before = (target / "config/policies.yaml").read_bytes()

        def raising_load(repo_root: Path, state_dir: Path | None = None) -> object:
            raise ValueError("injected validation failure")

        adopter = ConfigAdopter(
            activator,
            database,
            target_root=target,
            state_dir=state_dir,
            kickstart=lambda: None,
            load=raising_load,  # type: ignore[arg-type]
            now=lambda: NOW,
            sleep=lambda _s: None,
            verify_timeout_seconds=0.0,
        )

        with pytest.raises(ConfigAdoptionRefused, match="injected validation"):
            adopter.adopt(
                runtime_sha=current_head(source),
                generation=None,
                paths=["config/policies.yaml"],
            )

        assert (target / "config/policies.yaml").read_bytes() == before
        assert not (state_dir / "backups").exists()
        rows = database.execute(
            "SELECT state FROM config_adoptions"
        ).fetchall()
        assert [str(row["state"]) for row in rows] == ["refused"]

    def test_an_unregistered_experiment_project_is_refused(
        self, database: Database, tmp_path: Path
    ) -> None:
        target = build_target(tmp_path)
        activator = make_activator(database)
        source = build_activated_source(
            database,
            tmp_path,
            activator,
            config_files={
                "config/policies.yaml": (
                    "experiments:\n"
                    "  ghost-project:\n"
                    "    experiment_id: some-experiment\n"
                    "    variant_id: treatment\n"
                )
            },
        )
        state_dir = tmp_path / "state"
        before = (target / "config/policies.yaml").read_bytes()
        adopter = ConfigAdopter(
            activator,
            database,
            target_root=target,
            state_dir=state_dir,
            kickstart=lambda: None,
            now=lambda: NOW,
            sleep=lambda _s: None,
            verify_timeout_seconds=0.0,
        )

        with pytest.raises(ConfigAdoptionRefused, match="unregistered project"):
            adopter.adopt(
                runtime_sha=current_head(source),
                generation=None,
                paths=["config/policies.yaml"],
            )

        assert (target / "config/policies.yaml").read_bytes() == before

    def test_an_invalid_version2_topology_is_refused(
        self, database: Database, tmp_path: Path
    ) -> None:
        target = build_target(tmp_path)
        activator = make_activator(database)
        broken_topology = (
            "version: 2\n"
            "templates:\n"
            "  merger:\n"
            "    kind: merger\n"
            "    purpose: Bounded merger/reviewer\n"
            "    runtime: codex\n"
            "    model: gpt-5.6-sol\n"
            "    role_package: bounded-merger-v1\n"
            "    wake_route: none\n"
            "assignments:\n"
            "  - project: ghost-project\n"
            "    role: merger\n"
            "    required: true\n"
            "    lane_role: merger\n"
        )
        source = build_activated_source(
            database,
            tmp_path,
            activator,
            config_files={"config/roles.yaml": broken_topology},
        )
        # The target's roles.yaml starts untracked (build_target); commit
        # it here so this test exercises the topology refusal rather than
        # the (already covered) dirty-adopted-path refusal.
        git(target, "add", "config/roles.yaml")
        git(target, "commit", "-qm", "track roles")
        state_dir = tmp_path / "state"
        before = (target / "config/roles.yaml").read_bytes()
        adopter = ConfigAdopter(
            activator,
            database,
            target_root=target,
            state_dir=state_dir,
            kickstart=lambda: None,
            now=lambda: NOW,
            sleep=lambda _s: None,
            verify_timeout_seconds=0.0,
        )

        with pytest.raises(ConfigAdoptionRefused, match="topology"):
            adopter.adopt(
                runtime_sha=current_head(source),
                generation=None,
                paths=["config/roles.yaml"],
            )

        assert (target / "config/roles.yaml").read_bytes() == before

    def test_an_unknown_provider_profile_reference_is_refused(
        self, database: Database, tmp_path: Path
    ) -> None:
        target = build_target(tmp_path)
        (target / "config/profiles.yaml").write_text(
            "profiles:\n"
            "  - alias: max-a\n"
            "    config_dir: /tmp/max-a\n"
            "  - alias: max-b\n"
            "    config_dir: /tmp/max-b\n"
            "  - alias: max-c\n"
            "    config_dir: /tmp/max-c\n"
            "  - alias: max-d\n"
            "    config_dir: /tmp/max-d\n",
            encoding="utf-8",
        )
        activator = make_activator(database)
        source = build_activated_source(
            database,
            tmp_path,
            activator,
            config_files={
                "config/providers.yaml": "default_max_alias: max-zzz\n"
            },
        )
        state_dir = tmp_path / "state"
        adopter = ConfigAdopter(
            activator,
            database,
            target_root=target,
            state_dir=state_dir,
            kickstart=lambda: None,
            now=lambda: NOW,
            sleep=lambda _s: None,
            verify_timeout_seconds=0.0,
        )

        with pytest.raises(ConfigAdoptionRefused, match="providers"):
            adopter.adopt(
                runtime_sha=current_head(source),
                generation=None,
                paths=["config/providers.yaml"],
            )

        assert not (target / "config/providers.yaml").exists()


class TestSourceMismatch:
    def test_a_wrong_runtime_sha_is_refused(
        self, database: Database, tmp_path: Path
    ) -> None:
        target = build_target(tmp_path)
        activator = make_activator(database)
        build_activated_source(database, tmp_path, activator)
        state_dir = tmp_path / "state"
        adopter = ConfigAdopter(
            activator,
            database,
            target_root=target,
            state_dir=state_dir,
            kickstart=lambda: None,
            now=lambda: NOW,
            sleep=lambda _s: None,
            verify_timeout_seconds=0.0,
        )

        with pytest.raises(ConfigAdoptionRefused, match="does not match"):
            adopter.adopt(
                runtime_sha="0" * 40,
                generation=None,
                paths=["config/policies.yaml"],
            )

    def test_a_wrong_generation_is_refused(
        self, database: Database, tmp_path: Path
    ) -> None:
        target = build_target(tmp_path)
        activator = make_activator(database)
        source = build_activated_source(database, tmp_path, activator)
        state_dir = tmp_path / "state"
        adopter = ConfigAdopter(
            activator,
            database,
            target_root=target,
            state_dir=state_dir,
            kickstart=lambda: None,
            now=lambda: NOW,
            sleep=lambda _s: None,
            verify_timeout_seconds=0.0,
        )

        with pytest.raises(ConfigAdoptionRefused, match="generation"):
            adopter.adopt(
                runtime_sha=current_head(source),
                generation=999,
                paths=["config/policies.yaml"],
            )

    def test_an_advanced_checkout_head_is_refused(
        self, database: Database, tmp_path: Path
    ) -> None:
        target = build_target(tmp_path)
        activator = make_activator(database)
        source = build_activated_source(database, tmp_path, activator)
        original_head = current_head(source)
        (source / "pyproject.toml").write_text("[project]\nname='y'\n")
        git(source, "add", "-A")
        git(source, "commit", "-qm", "advance")
        state_dir = tmp_path / "state"
        adopter = ConfigAdopter(
            activator,
            database,
            target_root=target,
            state_dir=state_dir,
            kickstart=lambda: None,
            now=lambda: NOW,
            sleep=lambda _s: None,
            verify_timeout_seconds=0.0,
        )

        with pytest.raises(ConfigAdoptionRefused, match="observed sha"):
            adopter.adopt(
                runtime_sha=original_head,
                generation=None,
                paths=["config/policies.yaml"],
            )


class TestAllowlistAndDirtyTarget:
    def test_a_modified_adopted_path_is_refused(
        self, database: Database, tmp_path: Path
    ) -> None:
        target = build_target(tmp_path)
        (target / "config/policies.yaml").write_text(
            "mode: observe\nmax_unresolved_ci_merges: 2\n# edited\n",
            encoding="utf-8",
        )
        activator = make_activator(database)
        source = build_activated_source(database, tmp_path, activator)
        state_dir = tmp_path / "state"
        adopter = ConfigAdopter(
            activator,
            database,
            target_root=target,
            state_dir=state_dir,
            kickstart=lambda: None,
            now=lambda: NOW,
            sleep=lambda _s: None,
            verify_timeout_seconds=0.0,
        )

        with pytest.raises(ConfigAdoptionRefused, match="dirty") as refusal:
            adopter.plan(
                runtime_sha=current_head(source),
                generation=None,
                paths=["config/policies.yaml"],
            )

        # INFRA-417: the refusal names its own clearing commands.
        message = str(refusal.value)
        assert f"`git -C {target} add -- config/policies.yaml && " in message
        assert "commit -m 'adopted config' -- config/policies.yaml`" in message
        # `git restore` is never offered: adoption does not commit in the
        # target, so restoring the path would discard every verified
        # adoption of it, not just the hand edit.
        assert "restore" not in message
        assert message.endswith("then rerun")

    def test_a_hand_deleted_tracked_target_file_is_refused(
        self, database: Database, tmp_path: Path
    ) -> None:
        """Correction c4d82b8f: the ``before_hashes[path] is not None``
        guard on the own-write exemption is load-bearing and was
        untested.

        A tracked target file deleted by hand has no before-hash at all.
        ``own_writes.get(path)`` is also ``None`` for any path the
        journal does not carry, so WITHOUT that guard the exemption
        compares ``None == None``, takes itself, and the deletion --
        which ``git status`` reports as ``D`` -- is never refused:
        adoption would quietly recreate the file and journal the delete
        away. With it, the deletion is dirt on a CHANGING path and is
        refused with its own clearing command.
        """

        target = build_target(tmp_path)
        (target / "config/policies.yaml").unlink()
        activator = make_activator(database)
        source = build_activated_source(database, tmp_path, activator)
        state_dir = tmp_path / "state"
        adopter = ConfigAdopter(
            activator,
            database,
            target_root=target,
            state_dir=state_dir,
            kickstart=lambda: None,
            now=lambda: NOW,
            sleep=lambda _s: None,
            verify_timeout_seconds=0.0,
        )

        with pytest.raises(ConfigAdoptionRefused, match="dirty") as refusal:
            adopter.plan(
                runtime_sha=current_head(source),
                generation=None,
                paths=["config/policies.yaml"],
            )

        message = str(refusal.value)
        assert "config/policies.yaml is dirty" in message
        assert "D config/policies.yaml" in message
        assert f"`git -C {target} add -- config/policies.yaml && " in message
        assert message.endswith("then rerun")
        # Nothing was planned or written: the file is still deleted and
        # the journal is empty.
        assert not (target / "config/policies.yaml").exists()
        assert (
            database.execute(
                "SELECT COUNT(*) AS n FROM config_adoptions"
            ).fetchone()["n"]
            == 0
        )

    def test_an_untracked_file_at_the_adopted_path_is_refused(
        self, database: Database, tmp_path: Path
    ) -> None:
        target = build_target(tmp_path)
        (target / "config/extra.yaml").write_text("x: 1\n", encoding="utf-8")
        activator = make_activator(database)
        source = build_activated_source(
            database,
            tmp_path,
            activator,
            config_files={"config/extra.yaml": "x: 2\n"},
        )
        state_dir = tmp_path / "state"
        adopter = ConfigAdopter(
            activator,
            database,
            target_root=target,
            state_dir=state_dir,
            kickstart=lambda: None,
            now=lambda: NOW,
            sleep=lambda _s: None,
            verify_timeout_seconds=0.0,
        )

        with pytest.raises(ConfigAdoptionRefused, match="dirty"):
            adopter.plan(
                runtime_sha=current_head(source),
                generation=None,
                paths=["config/extra.yaml"],
            )

    def test_an_untracked_path_with_identical_bytes_is_still_refused(
        self, database: Database, tmp_path: Path
    ) -> None:
        """Critique MINOR-1: identical bytes mean nothing can be LOST, but
        they are no reason to journal as adopted a path the target does
        not track -- a `git clean -fd` there deletes it. Untracked is
        refused whether or not the bytes change."""

        target = build_target(tmp_path)
        (target / "config/extra.yaml").write_text("x: 2\n", encoding="utf-8")
        activator = make_activator(database)
        source = build_activated_source(
            database,
            tmp_path,
            activator,
            config_files={"config/extra.yaml": "x: 2\n"},
        )
        state_dir = tmp_path / "state"
        adopter = ConfigAdopter(
            activator,
            database,
            target_root=target,
            state_dir=state_dir,
            kickstart=lambda: None,
            now=lambda: NOW,
            sleep=lambda _s: None,
            verify_timeout_seconds=0.0,
        )

        with pytest.raises(ConfigAdoptionRefused, match="dirty"):
            adopter.plan(
                runtime_sha=current_head(source),
                generation=None,
                paths=["config/extra.yaml"],
            )

    def test_a_later_changing_adoption_is_not_blocked_by_the_adopters_own_write(
        self, database: Database, tmp_path: Path
    ) -> None:
        """INFRA-417: adoption never commits in the target, so the path a
        ``verified`` adoption wrote is dirty against the target's HEAD.
        That dirt is the adopter's own journaled, backed-up write -- the
        NEXT adoption that changes the path's bytes must not refuse it."""

        target = build_target(tmp_path)
        activator = make_activator(database)
        state_dir = tmp_path / "state"
        pids = iter(range(9001, 9010))

        def adopter_for(source: Path) -> ConfigAdopter:
            return ConfigAdopter(
                activator,
                database,
                target_root=target,
                state_dir=state_dir,
                kickstart=confirming_kickstart(
                    activator, source, target, state_dir, pids
                ),
                now=lambda: NOW,
                sleep=lambda _seconds: None,
                verify_timeout_seconds=0.0,
            )

        first_source = build_activated_source(database, tmp_path, activator)
        first = adopter_for(first_source).adopt(
            runtime_sha=current_head(first_source),
            generation=None,
            paths=["config/policies.yaml"],
        )
        assert first.state == "verified"

        second_source = build_activated_source(
            database,
            tmp_path,
            activator,
            name="source2",
            config_files={
                "config/policies.yaml": SOURCE_POLICIES_YAML
                + "mode: observe\n"
            },
        )
        second = adopter_for(second_source).adopt(
            runtime_sha=current_head(second_source),
            generation=None,
            paths=["config/policies.yaml"],
        )

        assert second.state == "verified"
        assert second.adoption_id != first.adoption_id
        assert (target / "config/policies.yaml").read_bytes() == (
            second_source / "config/policies.yaml"
        ).read_bytes()

    def test_an_earlier_adoptions_own_write_is_not_refused_dirty_later(
        self, database: Database, tmp_path: Path
    ) -> None:
        """Critique MAJOR-1: ``own_writes`` must be resolved PER PATH.
        Adopt {a, b}, then adopt {a} alone, then adopt {a, b} again: ``b``
        still carries the bytes the FIRST verified adoption wrote, which
        is the adopter's own journaled write, so the third adoption must
        not refuse it as dirt."""

        target = build_target(tmp_path)
        (target / "config/second.yaml").write_text("note: zero\n", encoding="utf-8")
        git(target, "add", "-A")
        git(target, "commit", "-qm", "second")
        activator = make_activator(database)
        state_dir = tmp_path / "state"
        pids = iter(range(9001, 9010))

        def adopter_for(source: Path) -> ConfigAdopter:
            return ConfigAdopter(
                activator,
                database,
                target_root=target,
                state_dir=state_dir,
                kickstart=confirming_kickstart(
                    activator, source, target, state_dir, pids
                ),
                now=lambda: NOW,
                sleep=lambda _seconds: None,
                verify_timeout_seconds=0.0,
            )

        first_source = build_activated_source(
            database,
            tmp_path,
            activator,
            config_files={"config/second.yaml": "note: one\n"},
        )
        first = adopter_for(first_source).adopt(
            runtime_sha=current_head(first_source),
            generation=None,
            paths=["config/policies.yaml", "config/second.yaml"],
        )
        assert first.state == "verified"

        second_source = build_activated_source(
            database,
            tmp_path,
            activator,
            name="source2",
            config_files={
                "config/policies.yaml": SOURCE_POLICIES_YAML + "mode: observe\n",
                "config/second.yaml": "note: one\n",
            },
        )
        second = adopter_for(second_source).adopt(
            runtime_sha=current_head(second_source),
            generation=None,
            paths=["config/policies.yaml"],
        )
        assert second.state == "verified"

        third_source = build_activated_source(
            database,
            tmp_path,
            activator,
            name="source3",
            config_files={
                "config/policies.yaml": SOURCE_POLICIES_YAML + "mode: observe\n",
                "config/second.yaml": "note: two\n",
            },
        )
        third = adopter_for(third_source).adopt(
            runtime_sha=current_head(third_source),
            generation=None,
            paths=["config/policies.yaml", "config/second.yaml"],
        )

        assert third.state == "verified"
        assert (target / "config/second.yaml").read_text(
            encoding="utf-8"
        ) == "note: two\n"

    @pytest.mark.parametrize("same_source", [True, False])
    def test_a_hand_edit_on_top_of_an_adopted_file_is_still_refused_dirty(
        self, database: Database, tmp_path: Path, same_source: bool
    ) -> None:
        """INFRA-417: only the adopter's OWN bytes are exempt. A hand edit
        made after a ``verified`` adoption refuses ``dirty`` with zero
        writes -- whether the same source is re-applied (never answered
        "already adopted") or a newer one is."""

        target = build_target(tmp_path)
        activator = make_activator(database)
        state_dir = tmp_path / "state"
        pids = iter(range(9001, 9010))
        kickstarts: list[str] = []
        source = build_activated_source(database, tmp_path, activator)

        def adopter_for(checkout: Path) -> ConfigAdopter:
            confirm = confirming_kickstart(
                activator, checkout, target, state_dir, pids
            )

            def kickstart() -> None:
                kickstarts.append(checkout.name)
                confirm()  # type: ignore[operator]

            return ConfigAdopter(
                activator,
                database,
                target_root=target,
                state_dir=state_dir,
                kickstart=kickstart,
                now=lambda: NOW,
                sleep=lambda _seconds: None,
                verify_timeout_seconds=0.0,
            )

        first = adopter_for(source).adopt(
            runtime_sha=current_head(source),
            generation=None,
            paths=["config/policies.yaml"],
        )
        assert first.state == "verified"
        assert kickstarts == ["source"]

        edited = (target / "config/policies.yaml").read_bytes() + b"# by hand\n"
        (target / "config/policies.yaml").write_bytes(edited)
        if not same_source:
            source = build_activated_source(
                database,
                tmp_path,
                activator,
                name="source2",
                config_files={
                    "config/policies.yaml": SOURCE_POLICIES_YAML
                    + "mode: observe\n"
                },
            )
        rows_before = database.execute(
            "SELECT COUNT(*) AS n FROM config_adoptions WHERE state != 'refused'"
        ).fetchone()["n"]

        with pytest.raises(ConfigAdoptionRefused, match="dirty") as refusal:
            adopter_for(source).adopt(
                runtime_sha=current_head(source),
                generation=None,
                paths=["config/policies.yaml"],
            )

        assert "already adopted" not in str(refusal.value)
        assert (target / "config/policies.yaml").read_bytes() == edited
        assert kickstarts == ["source"]
        assert (
            database.execute(
                "SELECT COUNT(*) AS n FROM config_adoptions "
                "WHERE state != 'refused'"
            ).fetchone()["n"]
            == rows_before
        )

    def test_a_local_override_path_is_refused(
        self, database: Database, tmp_path: Path
    ) -> None:
        target = build_target(tmp_path)
        activator = make_activator(database)
        source = build_activated_source(database, tmp_path, activator)
        state_dir = tmp_path / "state"
        adopter = ConfigAdopter(
            activator,
            database,
            target_root=target,
            state_dir=state_dir,
            kickstart=lambda: None,
            now=lambda: NOW,
            sleep=lambda _s: None,
            verify_timeout_seconds=0.0,
        )

        with pytest.raises(ConfigAdoptionRefused, match="local"):
            adopter.plan(
                runtime_sha=current_head(source),
                generation=None,
                paths=["config/policies.local.yaml"],
            )

    def test_a_path_outside_config_is_refused(
        self, database: Database, tmp_path: Path
    ) -> None:
        target = build_target(tmp_path)
        activator = make_activator(database)
        source = build_activated_source(database, tmp_path, activator)
        state_dir = tmp_path / "state"
        adopter = ConfigAdopter(
            activator,
            database,
            target_root=target,
            state_dir=state_dir,
            kickstart=lambda: None,
            now=lambda: NOW,
            sleep=lambda _s: None,
            verify_timeout_seconds=0.0,
        )

        with pytest.raises(ConfigAdoptionRefused, match="allowlist"):
            adopter.plan(
                runtime_sha=current_head(source),
                generation=None,
                paths=["pyproject.toml"],
            )

    def test_a_path_with_dotdot_is_refused(
        self, database: Database, tmp_path: Path
    ) -> None:
        target = build_target(tmp_path)
        activator = make_activator(database)
        source = build_activated_source(database, tmp_path, activator)
        state_dir = tmp_path / "state"
        adopter = ConfigAdopter(
            activator,
            database,
            target_root=target,
            state_dir=state_dir,
            kickstart=lambda: None,
            now=lambda: NOW,
            sleep=lambda _s: None,
            verify_timeout_seconds=0.0,
        )

        with pytest.raises(ConfigAdoptionRefused, match="normalized"):
            adopter.plan(
                runtime_sha=current_head(source),
                generation=None,
                paths=["config/../secrets.yaml"],
            )

    def test_an_empty_allowlist_is_refused(
        self, database: Database, tmp_path: Path
    ) -> None:
        target = build_target(tmp_path)
        activator = make_activator(database)
        source = build_activated_source(database, tmp_path, activator)
        state_dir = tmp_path / "state"
        adopter = ConfigAdopter(
            activator,
            database,
            target_root=target,
            state_dir=state_dir,
            kickstart=lambda: None,
            now=lambda: NOW,
            sleep=lambda _s: None,
            verify_timeout_seconds=0.0,
        )

        with pytest.raises(ConfigAdoptionRefused, match="no paths"):
            adopter.plan(
                runtime_sha=current_head(source), generation=None, paths=[]
            )


class TestRollback:
    def test_a_failed_restart_rolls_back_and_proves_the_prior_config(
        self, database: Database, tmp_path: Path
    ) -> None:
        target = build_target(tmp_path)
        activator = make_activator(database)
        source = build_activated_source(database, tmp_path, activator)
        state_dir = tmp_path / "state"
        before_policies = (target / "config/policies.yaml").read_bytes()

        calls = {"n": 0}
        pids = iter(range(9101, 9110))

        def kickstart() -> None:
            calls["n"] += 1
            if calls["n"] == 1:
                raise RuntimeError("supervisor refused restart")
            activator.confirm_startup(
                checkout_root=source,
                binary_path=HERMES_BINARY,
                pid=next(pids),
                effective_config=effective_config_snapshot(
                    load_settings(target, state_dir)
                ),
            )

        adopter = ConfigAdopter(
            activator,
            database,
            target_root=target,
            state_dir=state_dir,
            kickstart=kickstart,
            now=lambda: NOW,
            sleep=lambda _s: None,
            verify_timeout_seconds=0.0,
        )

        report = adopter.adopt(
            runtime_sha=current_head(source),
            generation=None,
            paths=["config/policies.yaml"],
        )

        assert report.state == "rolled_back"
        assert calls["n"] == 2
        assert (target / "config/policies.yaml").read_bytes() == before_policies
        assert sha256(
            (target / "config/policies.yaml").read_bytes()
        ) == report.before_hashes["config/policies.yaml"]
        assert report.read_back is not None
        assert (
            report.read_back["hashes"]["config/policies.yaml"]
            == report.before_hashes["config/policies.yaml"]
        )

        row = journal_row(database, report.adoption_id)
        assert row["state"] == "rolled_back"
        rolled_back_events = events_of(database, "config_adoption.rolled_back")
        assert len(rolled_back_events) == 1

    def test_a_stale_read_back_rolls_back(
        self, database: Database, tmp_path: Path
    ) -> None:
        target = build_target(tmp_path)
        activator = make_activator(database)
        source = build_activated_source(database, tmp_path, activator)
        state_dir = tmp_path / "state"

        stale_snapshot = effective_config_snapshot(load_settings(target, state_dir))
        calls = {"n": 0}
        pids = iter(range(9201, 9210))

        def kickstart() -> None:
            calls["n"] += 1
            if calls["n"] == 1:
                activator.confirm_startup(
                    checkout_root=source,
                    binary_path=HERMES_BINARY,
                    pid=next(pids),
                    effective_config=stale_snapshot,
                )
                return
            activator.confirm_startup(
                checkout_root=source,
                binary_path=HERMES_BINARY,
                pid=next(pids),
                effective_config=effective_config_snapshot(
                    load_settings(target, state_dir)
                ),
            )

        adopter = ConfigAdopter(
            activator,
            database,
            target_root=target,
            state_dir=state_dir,
            kickstart=kickstart,
            now=lambda: NOW,
            sleep=lambda _s: None,
            verify_timeout_seconds=0.0,
        )

        report = adopter.adopt(
            runtime_sha=current_head(source),
            generation=None,
            paths=["config/policies.yaml"],
        )

        assert report.state == "rolled_back"
        assert "read-back" in (report.reason or "")

    def test_a_missing_read_back_rolls_back(
        self, database: Database, tmp_path: Path
    ) -> None:
        target = build_target(tmp_path)
        activator = make_activator(database)
        source = build_activated_source(database, tmp_path, activator)
        state_dir = tmp_path / "state"
        calls = {"n": 0}
        pids = iter(range(9301, 9310))

        def kickstart() -> None:
            calls["n"] += 1
            if calls["n"] == 1:
                activator.confirm_startup(
                    checkout_root=source, binary_path=HERMES_BINARY, pid=next(pids)
                )
                return
            activator.confirm_startup(
                checkout_root=source,
                binary_path=HERMES_BINARY,
                pid=next(pids),
                effective_config=effective_config_snapshot(
                    load_settings(target, state_dir)
                ),
            )

        adopter = ConfigAdopter(
            activator,
            database,
            target_root=target,
            state_dir=state_dir,
            kickstart=kickstart,
            now=lambda: NOW,
            sleep=lambda _s: None,
            verify_timeout_seconds=0.0,
        )

        report = adopter.adopt(
            runtime_sha=current_head(source),
            generation=None,
            paths=["config/policies.yaml"],
        )

        assert report.state == "rolled_back"
        assert "no configuration read-back" in (report.reason or "")

    def test_a_kickstart_that_never_confirms_times_out_and_rolls_back(
        self, database: Database, tmp_path: Path
    ) -> None:
        target = build_target(tmp_path)
        activator = make_activator(database)
        source = build_activated_source(database, tmp_path, activator)
        state_dir = tmp_path / "state"
        calls = {"n": 0}
        pids = iter(range(9401, 9410))

        def kickstart() -> None:
            calls["n"] += 1
            if calls["n"] == 1:
                return  # never confirms
            activator.confirm_startup(
                checkout_root=source,
                binary_path=HERMES_BINARY,
                pid=next(pids),
                effective_config=effective_config_snapshot(
                    load_settings(target, state_dir)
                ),
            )

        adopter = ConfigAdopter(
            activator,
            database,
            target_root=target,
            state_dir=state_dir,
            kickstart=kickstart,
            now=lambda: NOW,
            sleep=lambda _s: None,
            verify_timeout_seconds=0.0,
        )

        report = adopter.adopt(
            runtime_sha=current_head(source),
            generation=None,
            paths=["config/policies.yaml"],
        )

        assert report.state == "rolled_back"
        assert calls["n"] == 2


class TestAmbiguous:
    def test_a_failed_rollback_restart_is_ambiguous(
        self, database: Database, tmp_path: Path
    ) -> None:
        target = build_target(tmp_path)
        activator = make_activator(database)
        source = build_activated_source(database, tmp_path, activator)
        state_dir = tmp_path / "state"

        def kickstart() -> None:
            raise RuntimeError("supervisor always refuses")

        adopter = ConfigAdopter(
            activator,
            database,
            target_root=target,
            state_dir=state_dir,
            kickstart=kickstart,
            now=lambda: NOW,
            sleep=lambda _s: None,
            verify_timeout_seconds=0.0,
        )

        with pytest.raises(ConfigAdoptionFailed, match=r"ambiguous|failed"):
            adopter.adopt(
                runtime_sha=current_head(source),
                generation=None,
                paths=["config/policies.yaml"],
            )

        row = database.execute(
            "SELECT state FROM config_adoptions ORDER BY created_at DESC, "
            "rowid DESC LIMIT 1"
        ).fetchone()
        assert str(row["state"]) == "ambiguous"


class TestPlanIsPure:
    def test_plan_never_journals_or_touches_files(
        self, database: Database, tmp_path: Path
    ) -> None:
        target = build_target(tmp_path)
        activator = make_activator(database)
        source = build_activated_source(database, tmp_path, activator)
        state_dir = tmp_path / "state"
        before = (target / "config/policies.yaml").read_bytes()
        adopter = ConfigAdopter(
            activator,
            database,
            target_root=target,
            state_dir=state_dir,
            kickstart=lambda: None,
            now=lambda: NOW,
            sleep=lambda _s: None,
            verify_timeout_seconds=0.0,
        )

        plan = adopter.plan(
            runtime_sha=current_head(source),
            generation=None,
            paths=["config/policies.yaml"],
        )

        assert plan.changed == ("config/policies.yaml",)
        rows = database.execute("SELECT COUNT(*) AS n FROM config_adoptions").fetchone()
        assert rows["n"] == 0
        assert (target / "config/policies.yaml").read_bytes() == before
        assert not (state_dir / "backups").exists()


def _insert_adoption_row(
    database: Database,
    plan: object,
    *,
    adoption_id: str,
    state: str,
    backup_hashes: dict[str, str] | None = None,
    created_at: str = "2026-08-30T11:00:00+00:00",
) -> None:
    """Build a nonterminal (or terminal) journal row DIRECTLY, exactly as
    a real interrupted adoption would have left it, without ever
    running :meth:`ConfigAdopter.adopt` (Sol correction 9c58ced3,
    packet 2's crash-recovery tests)."""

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
                plan.source_sha,  # type: ignore[attr-defined]
                plan.generation,  # type: ignore[attr-defined]
                plan.source_root,  # type: ignore[attr-defined]
                plan.target_root,  # type: ignore[attr-defined]
                json.dumps(list(plan.paths)),  # type: ignore[attr-defined]
                json.dumps(plan.before_hashes),  # type: ignore[attr-defined]
                json.dumps(plan.after_hashes),  # type: ignore[attr-defined]
                json.dumps(plan.preserved_hashes),  # type: ignore[attr-defined]
                state,
                None,
                None,
                None if backup_hashes is None else json.dumps(backup_hashes),
                None,
                created_at,
                created_at,
            ),
        )


def _write_backup_files(backup_dir: Path, target: Path, paths: tuple[str, ...]) -> None:
    """Mirror ``ConfigAdopter._write_backup``'s per-file copy, built
    directly for a synthetic crash-recovery fixture."""

    for path in paths:
        source_path = target / path
        if not source_path.is_file():
            continue
        dest = backup_dir / path
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(source_path.read_bytes())


class TestSingleWriterClaim:
    """Sol correction 9c58ced3, packet 1."""

    def test_a_target_edit_after_plan_before_apply_refuses_target_diverged(
        self, database: Database, tmp_path: Path
    ) -> None:
        target = build_target(tmp_path)
        activator = make_activator(database)
        source = build_activated_source(database, tmp_path, activator)
        state_dir = tmp_path / "state"
        before_policies = (target / "config/policies.yaml").read_bytes()
        source_policies = (source / "config/policies.yaml").read_bytes()

        adopter = ConfigAdopter(
            activator,
            database,
            target_root=target,
            state_dir=state_dir,
            kickstart=lambda: None,
            now=lambda: NOW,
            sleep=lambda _s: None,
            verify_timeout_seconds=0.0,
        )

        # Simulate a concurrent edit landing between plan() (called
        # internally by adopt()) and the backup/replace step: tamper
        # with the target right after the claim is acquired, which is
        # exactly the window the revalidation-under-the-claim step
        # must close.
        real_acquire_claim = adopter._acquire_claim

        def tampering_acquire_claim(adoption_id: str, **kwargs: object) -> object:
            (target / "config/policies.yaml").write_text(
                "mode: observe\nmax_unresolved_ci_merges: 2\n# tampered\n",
                encoding="utf-8",
            )
            return real_acquire_claim(adoption_id, **kwargs)

        adopter._acquire_claim = tampering_acquire_claim  # type: ignore[method-assign]

        with pytest.raises(ConfigAdoptionRefused, match=REASON_TARGET_DIVERGED):
            adopter.adopt(
                runtime_sha=current_head(source),
                generation=None,
                paths=["config/policies.yaml"],
            )

        current = (target / "config/policies.yaml").read_bytes()
        assert current != before_policies  # the tamper landed
        assert current != source_policies  # but was never overwritten
        assert not (state_dir / "backups").exists()

        row = database.execute(
            "SELECT state, reason FROM config_adoptions ORDER BY rowid DESC LIMIT 1"
        ).fetchone()
        assert row["state"] == "refused"
        assert REASON_TARGET_DIVERGED in str(row["reason"])

    def test_a_live_claim_from_another_owner_refuses_target_claimed(
        self, database: Database, tmp_path: Path
    ) -> None:
        target = build_target(tmp_path)
        activator = make_activator(database)
        source = build_activated_source(database, tmp_path, activator)
        state_dir = tmp_path / "state"
        before_policies = (target / "config/policies.yaml").read_bytes()

        target_root = str(target.expanduser().resolve(strict=False))
        with database.transaction() as connection:
            connection.execute(
                "INSERT INTO config_adoption_claims("
                "target_root, adoption_id, execution_id, owner_pid, "
                "owner_host, claimed_at, expires_at, released_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, NULL)",
                (
                    target_root,
                    "other-live-adoption",
                    "other-execution",
                    999999,
                    "some-other-host.invalid",
                    NOW.isoformat(),
                    "2026-08-30T13:00:00+00:00",  # still live
                ),
            )

        adopter = ConfigAdopter(
            activator,
            database,
            target_root=target,
            state_dir=state_dir,
            kickstart=lambda: None,
            now=lambda: NOW,
            sleep=lambda _s: None,
            verify_timeout_seconds=0.0,
        )

        with pytest.raises(ConfigAdoptionRefused, match=REASON_TARGET_CLAIMED):
            adopter.adopt(
                runtime_sha=current_head(source),
                generation=None,
                paths=["config/policies.yaml"],
            )

        assert (target / "config/policies.yaml").read_bytes() == before_policies
        row = database.execute(
            "SELECT state, reason FROM config_adoptions ORDER BY rowid DESC LIMIT 1"
        ).fetchone()
        assert row["state"] == "refused"
        assert REASON_TARGET_CLAIMED in str(row["reason"])
        assert "other-live-adoption" in str(row["reason"])

    def test_an_expired_claim_is_recovered_and_adoption_proceeds(
        self, database: Database, tmp_path: Path
    ) -> None:
        target = build_target(tmp_path)
        activator = make_activator(database)
        source = build_activated_source(database, tmp_path, activator)
        state_dir = tmp_path / "state"

        target_root = str(target.expanduser().resolve(strict=False))
        with database.transaction() as connection:
            connection.execute(
                "INSERT INTO config_adoption_claims("
                "target_root, adoption_id, execution_id, owner_pid, "
                "owner_host, claimed_at, expires_at, released_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, NULL)",
                (
                    target_root,
                    "stale-expired-adoption",
                    "stale-execution",
                    999999,
                    socket.gethostname(),
                    "2020-01-01T00:00:00+00:00",
                    "2020-01-01T00:05:00+00:00",  # long expired
                ),
            )

        pids = iter(range(9501, 9510))
        adopter = ConfigAdopter(
            activator,
            database,
            target_root=target,
            state_dir=state_dir,
            kickstart=confirming_kickstart(activator, source, target, state_dir, pids),
            now=lambda: NOW,
            sleep=lambda _s: None,
            verify_timeout_seconds=0.0,
        )

        report = adopter.adopt(
            runtime_sha=current_head(source),
            generation=None,
            paths=["config/policies.yaml"],
        )

        assert report.state == "verified"
        recovered_events = events_of(database, "config_adoption.claim_recovered")
        assert len(recovered_events) == 1
        assert recovered_events[0]["stale_adoption_id"] == "stale-expired-adoption"

    def test_a_dead_owner_pid_on_the_same_host_is_recovered(
        self, database: Database, tmp_path: Path
    ) -> None:
        target = build_target(tmp_path)
        activator = make_activator(database)
        source = build_activated_source(database, tmp_path, activator)
        state_dir = tmp_path / "state"

        finished = subprocess.Popen(("/bin/sh", "-c", "exit 0"))
        finished.wait()
        dead_pid = finished.pid

        target_root = str(target.expanduser().resolve(strict=False))
        with database.transaction() as connection:
            connection.execute(
                "INSERT INTO config_adoption_claims("
                "target_root, adoption_id, execution_id, owner_pid, "
                "owner_host, claimed_at, expires_at, released_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, NULL)",
                (
                    target_root,
                    "dead-owner-adoption",
                    "dead-execution",
                    dead_pid,
                    socket.gethostname(),
                    NOW.isoformat(),
                    "2026-08-30T13:00:00+00:00",  # NOT expired
                ),
            )

        pids = iter(range(9601, 9610))
        adopter = ConfigAdopter(
            activator,
            database,
            target_root=target,
            state_dir=state_dir,
            kickstart=confirming_kickstart(activator, source, target, state_dir, pids),
            now=lambda: NOW,
            sleep=lambda _s: None,
            verify_timeout_seconds=0.0,
        )

        report = adopter.adopt(
            runtime_sha=current_head(source),
            generation=None,
            paths=["config/policies.yaml"],
        )

        assert report.state == "verified"
        recovered_events = events_of(database, "config_adoption.claim_recovered")
        assert len(recovered_events) == 1
        assert recovered_events[0]["stale_adoption_id"] == "dead-owner-adoption"

    def test_backup_bytes_hash_exactly_to_the_journaled_before_hashes(
        self, database: Database, tmp_path: Path
    ) -> None:
        target = build_target(tmp_path)
        activator = make_activator(database)
        source = build_activated_source(database, tmp_path, activator)
        state_dir = tmp_path / "state"
        before_policies = (target / "config/policies.yaml").read_bytes()

        pids = iter(range(9701, 9710))
        adopter = ConfigAdopter(
            activator,
            database,
            target_root=target,
            state_dir=state_dir,
            kickstart=confirming_kickstart(activator, source, target, state_dir, pids),
            now=lambda: NOW,
            sleep=lambda _s: None,
            verify_timeout_seconds=0.0,
        )

        report = adopter.adopt(
            runtime_sha=current_head(source),
            generation=None,
            paths=["config/policies.yaml"],
        )

        assert report.state == "verified"
        assert report.backup_hashes == {
            "config/policies.yaml": sha256(before_policies)
        }
        assert report.claim_owner == f"{os.getpid()}@{socket.gethostname()}"

        row = journal_row(database, report.adoption_id)
        backup_hashes = json.loads(str(row["backup_hashes_json"]))
        assert backup_hashes == {"config/policies.yaml": sha256(before_policies)}
        assert row["claim_owner"] == report.claim_owner

        backup_file = (
            state_dir
            / "backups"
            / f"config-adopt-{report.adoption_id}"
            / "config"
            / "policies.yaml"
        )
        assert sha256(backup_file.read_bytes()) == backup_hashes["config/policies.yaml"]


class TestRecoveryRequired:
    """Sol correction 9c58ced3, packet 2 (wiring item a)."""

    def test_plan_refuses_while_a_nonterminal_row_exists_and_recover_unblocks_it(
        self, database: Database, tmp_path: Path
    ) -> None:
        target = build_target(tmp_path)
        activator = make_activator(database)
        source = build_activated_source(database, tmp_path, activator)
        state_dir = tmp_path / "state"

        adopter = ConfigAdopter(
            activator,
            database,
            target_root=target,
            state_dir=state_dir,
            kickstart=lambda: None,
            now=lambda: NOW,
            sleep=lambda _s: None,
            verify_timeout_seconds=0.0,
        )
        plan = adopter.plan(
            runtime_sha=current_head(source),
            generation=None,
            paths=["config/policies.yaml"],
        )
        _insert_adoption_row(
            database, plan, adoption_id="stuck-adoption", state="validated"
        )

        with pytest.raises(ConfigAdoptionRefused, match=REASON_RECOVERY_REQUIRED):
            adopter.plan(
                runtime_sha=current_head(source),
                generation=None,
                paths=["config/policies.yaml"],
            )

        reports = adopter.recover()
        assert len(reports) == 1
        assert reports[0].state == "refused"

        # Settled: a fresh plan() no longer refuses.
        adopter.plan(
            runtime_sha=current_head(source),
            generation=None,
            paths=["config/policies.yaml"],
        )


class TestCrashRecovery:
    """Sol correction 9c58ced3, packet 2."""

    def test_a_crash_after_backup_before_any_replace_settles_as_refused(
        self, database: Database, tmp_path: Path
    ) -> None:
        target = build_target(tmp_path)
        activator = make_activator(database)
        source = build_activated_source(database, tmp_path, activator)
        state_dir = tmp_path / "state"

        planner = ConfigAdopter(
            activator,
            database,
            target_root=target,
            state_dir=state_dir,
            kickstart=lambda: None,
            now=lambda: NOW,
            sleep=lambda _s: None,
            verify_timeout_seconds=0.0,
        )
        plan = planner.plan(
            runtime_sha=current_head(source),
            generation=None,
            paths=["config/policies.yaml"],
        )

        adoption_id = "crash-after-backup"
        backup_dir = state_dir / "backups" / f"config-adopt-{adoption_id}"
        _write_backup_files(backup_dir, target, plan.paths)
        # Crash happened AFTER the backup but BEFORE 'applied' was ever
        # journaled (which now happens BEFORE the replace loop) -- the
        # row is still 'validated' and the target was never touched.
        _insert_adoption_row(database, plan, adoption_id=adoption_id, state="validated")

        def must_not_restart() -> None:
            raise AssertionError(
                "recovery of a never-mutated adoption must never restart"
            )

        recoverer = ConfigAdopter(
            activator,
            database,
            target_root=target,
            state_dir=state_dir,
            kickstart=must_not_restart,
            now=lambda: NOW,
            sleep=lambda _s: None,
            verify_timeout_seconds=0.0,
        )
        reports = recoverer.recover()

        assert len(reports) == 1
        assert reports[0].state == "refused"
        assert REASON_INTERRUPTED_BEFORE_MUTATION in (reports[0].reason or "")
        row = journal_row(database, adoption_id)
        assert row["state"] == "refused"
        assert recoverer.recover() == ()

    def test_a_crash_between_two_replacements_restores_and_rolls_back(
        self, database: Database, tmp_path: Path
    ) -> None:
        target = build_target(tmp_path)
        git(target, "add", "config/playbooks.yaml")
        git(target, "commit", "-qm", "track playbooks")
        activator = make_activator(database)
        source = build_activated_source(
            database,
            tmp_path,
            activator,
            config_files={"config/playbooks.yaml": "steps: [adopted]\n"},
        )
        state_dir = tmp_path / "state"
        before_policies = (target / "config/policies.yaml").read_bytes()
        before_playbooks = (target / "config/playbooks.yaml").read_bytes()

        planner = ConfigAdopter(
            activator,
            database,
            target_root=target,
            state_dir=state_dir,
            kickstart=lambda: None,
            now=lambda: NOW,
            sleep=lambda _s: None,
            verify_timeout_seconds=0.0,
        )
        plan = planner.plan(
            runtime_sha=current_head(source),
            generation=None,
            paths=["config/policies.yaml", "config/playbooks.yaml"],
        )

        adoption_id = "crash-mid-replace"
        backup_dir = state_dir / "backups" / f"config-adopt-{adoption_id}"
        _write_backup_files(backup_dir, target, plan.paths)
        backup_hashes = {
            path: sha256((backup_dir / path).read_bytes()) for path in plan.paths
        }
        # The FIRST replacement (policies.yaml) completed; the SECOND
        # (playbooks.yaml) never started.
        (target / "config/policies.yaml").write_bytes(
            (source / "config/policies.yaml").read_bytes()
        )
        _insert_adoption_row(
            database,
            plan,
            adoption_id=adoption_id,
            state="applied",
            backup_hashes=backup_hashes,
        )

        pids = iter(range(9951, 9960))
        recoverer = ConfigAdopter(
            activator,
            database,
            target_root=target,
            state_dir=state_dir,
            kickstart=confirming_kickstart(activator, source, target, state_dir, pids),
            now=lambda: NOW,
            sleep=lambda _s: None,
            verify_timeout_seconds=0.0,
        )
        reports = recoverer.recover()

        assert len(reports) == 1
        assert reports[0].state == "rolled_back"
        assert (target / "config/policies.yaml").read_bytes() == before_policies
        assert (target / "config/playbooks.yaml").read_bytes() == before_playbooks
        row = journal_row(database, adoption_id)
        assert row["state"] == "rolled_back"
        assert recoverer.recover() == ()

    def test_a_crash_after_all_replacements_restores_and_rolls_back(
        self, database: Database, tmp_path: Path
    ) -> None:
        target = build_target(tmp_path)
        git(target, "add", "config/playbooks.yaml")
        git(target, "commit", "-qm", "track playbooks")
        activator = make_activator(database)
        source = build_activated_source(
            database,
            tmp_path,
            activator,
            config_files={"config/playbooks.yaml": "steps: [adopted]\n"},
        )
        state_dir = tmp_path / "state"
        before_policies = (target / "config/policies.yaml").read_bytes()
        before_playbooks = (target / "config/playbooks.yaml").read_bytes()

        planner = ConfigAdopter(
            activator,
            database,
            target_root=target,
            state_dir=state_dir,
            kickstart=lambda: None,
            now=lambda: NOW,
            sleep=lambda _s: None,
            verify_timeout_seconds=0.0,
        )
        plan = planner.plan(
            runtime_sha=current_head(source),
            generation=None,
            paths=["config/policies.yaml", "config/playbooks.yaml"],
        )

        adoption_id = "crash-after-applied"
        backup_dir = state_dir / "backups" / f"config-adopt-{adoption_id}"
        _write_backup_files(backup_dir, target, plan.paths)
        backup_hashes = {
            path: sha256((backup_dir / path).read_bytes()) for path in plan.paths
        }
        for path in plan.paths:
            (target / path).write_bytes((source / path).read_bytes())
        _insert_adoption_row(
            database,
            plan,
            adoption_id=adoption_id,
            state="applied",
            backup_hashes=backup_hashes,
        )

        pids = iter(range(9961, 9970))
        recoverer = ConfigAdopter(
            activator,
            database,
            target_root=target,
            state_dir=state_dir,
            kickstart=confirming_kickstart(activator, source, target, state_dir, pids),
            now=lambda: NOW,
            sleep=lambda _s: None,
            verify_timeout_seconds=0.0,
        )
        reports = recoverer.recover()

        assert len(reports) == 1
        assert reports[0].state == "rolled_back"
        assert (target / "config/policies.yaml").read_bytes() == before_policies
        assert (target / "config/playbooks.yaml").read_bytes() == before_playbooks

    def test_a_crash_after_restart_with_no_proof_settles_ambiguous_and_restores_bytes(
        self, database: Database, tmp_path: Path
    ) -> None:
        target = build_target(tmp_path)
        git(target, "add", "config/playbooks.yaml")
        git(target, "commit", "-qm", "track playbooks")
        activator = make_activator(database)
        source = build_activated_source(
            database,
            tmp_path,
            activator,
            config_files={"config/playbooks.yaml": "steps: [adopted]\n"},
        )
        state_dir = tmp_path / "state"
        before_policies = (target / "config/policies.yaml").read_bytes()
        before_playbooks = (target / "config/playbooks.yaml").read_bytes()

        planner = ConfigAdopter(
            activator,
            database,
            target_root=target,
            state_dir=state_dir,
            kickstart=lambda: None,
            now=lambda: NOW,
            sleep=lambda _s: None,
            verify_timeout_seconds=0.0,
        )
        plan = planner.plan(
            runtime_sha=current_head(source),
            generation=None,
            paths=["config/policies.yaml", "config/playbooks.yaml"],
        )

        adoption_id = "crash-after-restart"
        backup_dir = state_dir / "backups" / f"config-adopt-{adoption_id}"
        _write_backup_files(backup_dir, target, plan.paths)
        backup_hashes = {
            path: sha256((backup_dir / path).read_bytes()) for path in plan.paths
        }
        for path in plan.paths:
            (target / path).write_bytes((source / path).read_bytes())
        _insert_adoption_row(
            database,
            plan,
            adoption_id=adoption_id,
            state="restarted",
            backup_hashes=backup_hashes,
        )

        recoverer = ConfigAdopter(
            activator,
            database,
            target_root=target,
            state_dir=state_dir,
            kickstart=lambda: None,  # never confirms -- proof never lands
            now=lambda: NOW,
            sleep=lambda _s: None,
            verify_timeout_seconds=0.0,
        )
        with pytest.raises(ConfigAdoptionFailed):
            recoverer.recover()

        assert (target / "config/policies.yaml").read_bytes() == before_policies
        assert (target / "config/playbooks.yaml").read_bytes() == before_playbooks
        row = journal_row(database, adoption_id)
        assert row["state"] == "ambiguous"

    def test_recover_with_no_nonterminal_rows_returns_empty(
        self, database: Database, tmp_path: Path
    ) -> None:
        target = build_target(tmp_path)
        activator = make_activator(database)
        state_dir = tmp_path / "state"
        adopter = ConfigAdopter(
            activator,
            database,
            target_root=target,
            state_dir=state_dir,
            kickstart=lambda: None,
            now=lambda: NOW,
            sleep=lambda _s: None,
            verify_timeout_seconds=0.0,
        )
        assert adopter.recover() == ()


class TestRepoRootIdentity:
    """Sol correction 9c58ced3, packet 3."""

    def test_a_byte_identical_read_back_from_a_different_repo_root_rolls_back(
        self, database: Database, tmp_path: Path
    ) -> None:
        target = build_target(tmp_path)
        activator = make_activator(database)
        source = build_activated_source(database, tmp_path, activator)
        state_dir = tmp_path / "state"
        before_policies = (target / "config/policies.yaml").read_bytes()

        calls = {"n": 0}
        pids = iter(range(9801, 9810))

        def kickstart() -> None:
            calls["n"] += 1
            if calls["n"] == 1:
                # A byte-identical config tree, but read back from a
                # DIFFERENT repository root -- proves nothing about
                # which repo the daemon actually loaded from.
                decoy = tmp_path / "decoy"
                shutil.copytree(target, decoy)
                activator.confirm_startup(
                    checkout_root=source,
                    binary_path=HERMES_BINARY,
                    pid=next(pids),
                    effective_config=effective_config_snapshot(
                        load_settings(decoy, state_dir)
                    ),
                )
                return
            activator.confirm_startup(
                checkout_root=source,
                binary_path=HERMES_BINARY,
                pid=next(pids),
                effective_config=effective_config_snapshot(
                    load_settings(target, state_dir)
                ),
            )

        adopter = ConfigAdopter(
            activator,
            database,
            target_root=target,
            state_dir=state_dir,
            kickstart=kickstart,
            now=lambda: NOW,
            sleep=lambda _s: None,
            verify_timeout_seconds=0.0,
        )

        report = adopter.adopt(
            runtime_sha=current_head(source),
            generation=None,
            paths=["config/policies.yaml"],
        )

        assert report.state == "rolled_back"
        assert "repo_root" in (report.reason or "")
        assert (target / "config/policies.yaml").read_bytes() == before_policies


class TestMandatoryRollbackReadBack:
    """Sol correction 9c58ced3, packets 4 and 5."""

    def test_a_rollback_restart_without_effective_config_is_ambiguous_never_rolled_back(
        self, database: Database, tmp_path: Path
    ) -> None:
        target = build_target(tmp_path)
        activator = make_activator(database)
        source = build_activated_source(database, tmp_path, activator)
        state_dir = tmp_path / "state"
        before_policies = (target / "config/policies.yaml").read_bytes()

        calls = {"n": 0}
        pids = iter(range(9901, 9910))

        def kickstart() -> None:
            calls["n"] += 1
            if calls["n"] == 1:
                raise RuntimeError("supervisor refused restart")
            # The rollback restart "succeeds" but the startup event is
            # a legacy/malformed one carrying no effective_config at
            # all -- this must NEVER be accepted as a proven rollback.
            activator.confirm_startup(
                checkout_root=source, binary_path=HERMES_BINARY, pid=next(pids)
            )

        adopter = ConfigAdopter(
            activator,
            database,
            target_root=target,
            state_dir=state_dir,
            kickstart=kickstart,
            now=lambda: NOW,
            sleep=lambda _s: None,
            verify_timeout_seconds=0.0,
        )

        with pytest.raises(ConfigAdoptionFailed):
            adopter.adopt(
                runtime_sha=current_head(source),
                generation=None,
                paths=["config/policies.yaml"],
            )

        # The bytes ARE restored -- the restore happens before the
        # proof is even checked -- but the state must be 'ambiguous',
        # never a successful 'rolled_back'.
        assert (target / "config/policies.yaml").read_bytes() == before_policies

        row = database.execute(
            "SELECT state, reason FROM config_adoptions ORDER BY rowid DESC LIMIT 1"
        ).fetchone()
        assert row["state"] == "ambiguous"
        assert "effective_config" in str(row["reason"])


class TestExecutionOwnership:
    """Sol correction e8ea916c, packet 1: the single-writer claim is
    owned by the EXECUTION (one ``ConfigAdopter`` instance's run), never
    by the adoption_id it happens to be working on."""

    def test_recovery_refuses_target_claimed_for_same_adoption_id_other_execution(
        self,
        database: Database,
        tmp_path: Path,
    ) -> None:
        """The bug this closes: the OLD claim check compared
        adoption_id, so a recovery pass working the SAME adoption_id a
        still-live writer holds slipped straight past it. Comparing
        execution_id instead refuses it -- typed, with zero effect on
        the row or the files."""

        target = build_target(tmp_path)
        activator = make_activator(database)
        source = build_activated_source(database, tmp_path, activator)
        state_dir = tmp_path / "state"

        planner = ConfigAdopter(
            activator,
            database,
            target_root=target,
            state_dir=state_dir,
            kickstart=lambda: None,
            now=lambda: NOW,
            sleep=lambda _s: None,
            verify_timeout_seconds=0.0,
        )
        plan = planner.plan(
            runtime_sha=current_head(source),
            generation=None,
            paths=["config/policies.yaml"],
        )
        adoption_id = "same-adoption-both-sides"
        _insert_adoption_row(database, plan, adoption_id=adoption_id, state="applied")

        target_root = str(target.expanduser().resolve(strict=False))
        with database.transaction() as connection:
            connection.execute(
                "INSERT INTO config_adoption_claims("
                "target_root, adoption_id, execution_id, owner_pid, "
                "owner_host, claimed_at, expires_at, released_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, NULL)",
                (
                    target_root,
                    adoption_id,
                    "other-execution",
                    os.getpid(),
                    socket.gethostname(),
                    NOW.isoformat(),
                    "2026-08-30T13:00:00+00:00",  # still live
                ),
            )

        before_policies = (target / "config/policies.yaml").read_bytes()

        def must_not_restart() -> None:
            raise AssertionError(
                "must never restart while another execution holds the claim"
            )

        recoverer = ConfigAdopter(
            activator,
            database,
            target_root=target,
            state_dir=state_dir,
            kickstart=must_not_restart,
            now=lambda: NOW,
            sleep=lambda _s: None,
            verify_timeout_seconds=0.0,
        )

        with pytest.raises(ConfigAdoptionRefused, match=REASON_TARGET_CLAIMED):
            recoverer.recover()

        assert (target / "config/policies.yaml").read_bytes() == before_policies
        row = journal_row(database, adoption_id)
        assert row["state"] == "applied"  # untouched by the refused attempt

    def test_recovery_finds_the_row_already_terminal_under_the_claim_and_does_nothing(
        self, database: Database, tmp_path: Path
    ) -> None:
        """The row settles (by another execution, or an earlier
        iteration of this same ``recover()`` loop) strictly between the
        unlocked initial lookup and this claim acquisition. Re-read
        atomically, on the same connection that just took the claim --
        recovery must do nothing, not restore a row someone else
        already resolved."""

        target = build_target(tmp_path)
        activator = make_activator(database)
        source = build_activated_source(database, tmp_path, activator)
        state_dir = tmp_path / "state"

        planner = ConfigAdopter(
            activator,
            database,
            target_root=target,
            state_dir=state_dir,
            kickstart=lambda: None,
            now=lambda: NOW,
            sleep=lambda _s: None,
            verify_timeout_seconds=0.0,
        )
        plan = planner.plan(
            runtime_sha=current_head(source),
            generation=None,
            paths=["config/policies.yaml"],
        )
        adoption_id = "settled-elsewhere"
        _insert_adoption_row(database, plan, adoption_id=adoption_id, state="applied")

        def must_not_restart() -> None:
            raise AssertionError(
                "must never restart a row that already settled"
            )

        recoverer = ConfigAdopter(
            activator,
            database,
            target_root=target,
            state_dir=state_dir,
            kickstart=must_not_restart,
            now=lambda: NOW,
            sleep=lambda _s: None,
            verify_timeout_seconds=0.0,
        )

        real_acquire_claim = recoverer._acquire_claim

        def flipping_acquire_claim(adoption_id_arg: str, **kwargs: object) -> object:
            # Simulate another execution settling the row strictly
            # between the initial (unlocked) nonterminal lookup and
            # this claim acquisition.
            with database.transaction() as connection:
                connection.execute(
                    "UPDATE config_adoptions SET state = 'verified' "
                    "WHERE adoption_id = ?",
                    (adoption_id_arg,),
                )
            return real_acquire_claim(adoption_id_arg, **kwargs)

        recoverer._acquire_claim = flipping_acquire_claim  # type: ignore[method-assign]

        reports = recoverer.recover()

        assert reports == ()
        row = journal_row(database, adoption_id)
        assert row["state"] == "verified"  # left exactly as it was flipped to

    def test_a_plan_to_claim_race_refuses_until_the_dead_writer_is_recovered(
        self, database: Database, tmp_path: Path
    ) -> None:
        """A plans while nothing is nonterminal. B claims, journals
        through 'applied', and dies before its first replace (a live
        claim on this host with a now-dead pid, and a nonterminal
        'applied' row -- exactly what a hard kill leaves). A's adopt()
        may take over B's dead claim, but must then discover B's own
        nonterminal row -- atomically, under that very claim -- and
        refuse rather than silently overwrite it. Only after B is
        recovered can A proceed."""

        target = build_target(tmp_path)
        activator = make_activator(database)
        source = build_activated_source(database, tmp_path, activator)
        state_dir = tmp_path / "state"

        a = ConfigAdopter(
            activator,
            database,
            target_root=target,
            state_dir=state_dir,
            kickstart=lambda: None,
            now=lambda: NOW,
            sleep=lambda _s: None,
            verify_timeout_seconds=0.0,
        )
        # A plans first -- nothing nonterminal exists yet.
        b_plan = a.plan(
            runtime_sha=current_head(source),
            generation=None,
            paths=["config/policies.yaml"],
        )

        # B claims and journals through 'applied', then "dies" before
        # its first file replacement.
        finished = subprocess.Popen(("/bin/sh", "-c", "exit 0"))
        finished.wait()
        dead_pid = finished.pid
        target_root = str(target.expanduser().resolve(strict=False))
        with database.transaction() as connection:
            connection.execute(
                "INSERT INTO config_adoption_claims("
                "target_root, adoption_id, execution_id, owner_pid, "
                "owner_host, claimed_at, expires_at, released_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, NULL)",
                (
                    target_root,
                    "b-adoption",
                    "b-execution",
                    dead_pid,
                    socket.gethostname(),
                    NOW.isoformat(),
                    "2026-08-30T13:00:00+00:00",  # not expired, but dead
                ),
            )
        _insert_adoption_row(
            database, b_plan, adoption_id="b-adoption", state="applied"
        )

        with pytest.raises(ConfigAdoptionRefused, match=REASON_RECOVERY_REQUIRED):
            a.adopt(
                runtime_sha=current_head(source),
                generation=None,
                paths=["config/policies.yaml"],
            )

        # B's row is untouched by A's refused attempt.
        assert journal_row(database, "b-adoption")["state"] == "applied"

        # A cannot simply retry -- recovery is still required.
        with pytest.raises(ConfigAdoptionRefused, match=REASON_RECOVERY_REQUIRED):
            a.plan(
                runtime_sha=current_head(source),
                generation=None,
                paths=["config/policies.yaml"],
            )

        # Recovering B settles it (B never actually replaced anything).
        backup_dir = state_dir / "backups" / "config-adopt-b-adoption"
        _write_backup_files(backup_dir, target, b_plan.paths)

        pids = iter(range(9701, 9710))
        recoverer = ConfigAdopter(
            activator,
            database,
            target_root=target,
            state_dir=state_dir,
            kickstart=confirming_kickstart(activator, source, target, state_dir, pids),
            now=lambda: NOW,
            sleep=lambda _s: None,
            verify_timeout_seconds=0.0,
        )
        reports = recoverer.recover()
        assert len(reports) == 1
        assert reports[0].adoption_id == "b-adoption"
        assert reports[0].state == "rolled_back"

        # B settled: A can now adopt.
        pids_for_a = iter(range(9711, 9720))
        a_confirmed = ConfigAdopter(
            activator,
            database,
            target_root=target,
            state_dir=state_dir,
            kickstart=confirming_kickstart(
                activator, source, target, state_dir, pids_for_a
            ),
            now=lambda: NOW,
            sleep=lambda _s: None,
            verify_timeout_seconds=0.0,
        )
        report = a_confirmed.adopt(
            runtime_sha=current_head(source),
            generation=None,
            paths=["config/policies.yaml"],
        )
        assert report.state == "verified"


class TestCompleteInventoryRevalidation:
    """Sol correction e8ea916c, packet 3: the pre-mutation check
    compares the COMPLETE current config/ inventory, not just
    previously known paths."""

    def test_an_added_local_override_after_plan_refuses_target_diverged(
        self, database: Database, tmp_path: Path
    ) -> None:
        target = build_target(tmp_path)
        activator = make_activator(database)
        source = build_activated_source(database, tmp_path, activator)
        state_dir = tmp_path / "state"

        adopter = ConfigAdopter(
            activator,
            database,
            target_root=target,
            state_dir=state_dir,
            kickstart=lambda: None,
            now=lambda: NOW,
            sleep=lambda _s: None,
            verify_timeout_seconds=0.0,
        )

        real_acquire_claim = adopter._acquire_claim

        def adding_acquire_claim(adoption_id: str, **kwargs: object) -> object:
            (target / "config/providers.local.yaml").write_text(
                "default_max_alias: max-a\n", encoding="utf-8"
            )
            return real_acquire_claim(adoption_id, **kwargs)

        adopter._acquire_claim = adding_acquire_claim  # type: ignore[method-assign]

        with pytest.raises(
            ConfigAdoptionRefused, match=REASON_TARGET_DIVERGED
        ) as excinfo:
            adopter.adopt(
                runtime_sha=current_head(source),
                generation=None,
                paths=["config/policies.yaml"],
            )

        assert "config/providers.local.yaml" in str(excinfo.value)
        assert not (state_dir / "backups").exists()
        assert (target / "config/providers.local.yaml").read_bytes() == (
            b"default_max_alias: max-a\n"
        )
        row = database.execute(
            "SELECT state, reason FROM config_adoptions ORDER BY rowid DESC LIMIT 1"
        ).fetchone()
        assert row["state"] == "refused"

    def test_a_newly_added_providers_yaml_after_plan_refuses_target_diverged(
        self, database: Database, tmp_path: Path
    ) -> None:
        target = build_target(tmp_path)
        activator = make_activator(database)
        source = build_activated_source(database, tmp_path, activator)
        state_dir = tmp_path / "state"

        adopter = ConfigAdopter(
            activator,
            database,
            target_root=target,
            state_dir=state_dir,
            kickstart=lambda: None,
            now=lambda: NOW,
            sleep=lambda _s: None,
            verify_timeout_seconds=0.0,
        )

        real_acquire_claim = adopter._acquire_claim

        def adding_acquire_claim(adoption_id: str, **kwargs: object) -> object:
            (target / "config/providers.yaml").write_text(
                "default_max_alias: max-a\n", encoding="utf-8"
            )
            return real_acquire_claim(adoption_id, **kwargs)

        adopter._acquire_claim = adding_acquire_claim  # type: ignore[method-assign]

        with pytest.raises(
            ConfigAdoptionRefused, match=REASON_TARGET_DIVERGED
        ) as excinfo:
            adopter.adopt(
                runtime_sha=current_head(source),
                generation=None,
                paths=["config/policies.yaml"],
            )

        assert "config/providers.yaml" in str(excinfo.value)
        assert not (state_dir / "backups").exists()

    def test_a_preserved_path_deleted_after_plan_refuses_target_diverged(
        self, database: Database, tmp_path: Path
    ) -> None:
        target = build_target(tmp_path)
        activator = make_activator(database)
        source = build_activated_source(database, tmp_path, activator)
        state_dir = tmp_path / "state"
        before_playbooks = (target / "config/playbooks.yaml").read_bytes()

        adopter = ConfigAdopter(
            activator,
            database,
            target_root=target,
            state_dir=state_dir,
            kickstart=lambda: None,
            now=lambda: NOW,
            sleep=lambda _s: None,
            verify_timeout_seconds=0.0,
        )

        real_acquire_claim = adopter._acquire_claim

        def deleting_acquire_claim(adoption_id: str, **kwargs: object) -> object:
            (target / "config/playbooks.yaml").unlink()
            return real_acquire_claim(adoption_id, **kwargs)

        adopter._acquire_claim = deleting_acquire_claim  # type: ignore[method-assign]

        with pytest.raises(
            ConfigAdoptionRefused, match=REASON_TARGET_DIVERGED
        ) as excinfo:
            adopter.adopt(
                runtime_sha=current_head(source),
                generation=None,
                paths=["config/policies.yaml"],
            )

        assert "config/playbooks.yaml" in str(excinfo.value)
        assert not (target / "config/playbooks.yaml").exists()
        assert not (state_dir / "backups").exists()
        row = database.execute(
            "SELECT state, reason FROM config_adoptions ORDER BY rowid DESC LIMIT 1"
        ).fetchone()
        assert row["state"] == "refused"
        assert REASON_TARGET_DIVERGED in str(row["reason"])
        # Restore for hygiene -- not required by the adopter, just so a
        # later test in the same session never sees a half-deleted tree
        # if tmp_path were ever reused (it isn't, but this is cheap).
        (target / "config/playbooks.yaml").write_bytes(before_playbooks)


class _Clock:
    """A mutable, injectable ``now`` source shared between two
    :class:`ConfigAdopter` instances -- one execution can advance it
    past the other's claim expiry from inside a hook, deterministically,
    with no real sleeping."""

    def __init__(self, start: datetime) -> None:
        self.current = start

    def __call__(self) -> datetime:
        return self.current

    def advance(self, seconds: float) -> None:
        self.current = self.current + timedelta(seconds=seconds)


class TestCriticalSectionAgainstTakeover:
    """Correction 7d428819: the ownership check and every filesystem
    effect (a replace, a restore, or an unlink) are ONE critical
    section against claim takeover, serialized through the claims
    table's write lock (``BEGIN IMMEDIATE``) -- never two separate
    steps a suspended execution could straddle."""

    def test_suspension_before_apply_effect_loses_ownership_to_recovery(
        self, database: Database, tmp_path: Path
    ) -> None:
        """A fences through 'applied' and is about to open the replace
        transaction for its only path; suspended right there -- BEFORE
        that transaction even opens -- it lets a second execution's
        recovery take over the now-expired claim and roll the target
        back to its pre-adoption bytes. A resumes and must find its own
        ownership check refuse without ever touching the file, and the
        final durable state must be exactly B's proven outcome."""

        target = build_target(tmp_path)
        activator = make_activator(database)
        source = build_activated_source(database, tmp_path, activator)
        state_dir = tmp_path / "state"
        before_policies = (target / "config/policies.yaml").read_bytes()

        clock = _Clock(NOW)
        b_reports: list[object] = []

        def before_effect(path: str) -> None:
            # A still holds a live claim at this point; push the shared
            # clock past its lease so a second execution can recover.
            clock.advance(1000.0)
            b_database = Database.open(database.path)
            try:
                b_activator = make_activator(b_database)
                b_adopter = ConfigAdopter(
                    b_activator,
                    b_database,
                    target_root=target,
                    state_dir=state_dir,
                    kickstart=confirming_kickstart(
                        b_activator,
                        source,
                        target,
                        state_dir,
                        iter(range(9950, 9960)),
                    ),
                    now=clock,
                    sleep=lambda _s: None,
                    verify_timeout_seconds=0.0,
                )
                b_reports.extend(b_adopter.recover())
            finally:
                b_database.close()

        a = ConfigAdopter(
            activator,
            database,
            target_root=target,
            state_dir=state_dir,
            kickstart=confirming_kickstart(
                activator, source, target, state_dir, iter(range(9930, 9940))
            ),
            now=clock,
            sleep=lambda _s: None,
            verify_timeout_seconds=0.0,
            before_effect=before_effect,
        )

        with pytest.raises(ConfigAdoptionFailed):
            a.adopt(
                runtime_sha=current_head(source),
                generation=None,
                paths=["config/policies.yaml"],
            )

        assert len(b_reports) == 1
        assert b_reports[0].state == "rolled_back"  # type: ignore[attr-defined]

        # A never mutated the file after losing ownership: the target
        # holds exactly B's restored, pre-adoption bytes.
        assert (target / "config/policies.yaml").read_bytes() == before_policies

        rows = database.execute("SELECT state FROM config_adoptions").fetchall()
        assert [str(row["state"]) for row in rows] == ["rolled_back"]

    def test_suspension_before_restore_effect_covers_restore_and_unlink(
        self, database: Database, tmp_path: Path
    ) -> None:
        """The same ordering, for A rolling back a LIVE apply that
        replaced one existing file and created a brand new one. A's own
        kickstart fails, forcing the rollback; A genuinely restores the
        first path (still holding its claim) and is suspended right
        before opening the restore transaction for the second -- past
        its lease -- letting a second execution's recovery finish the
        job for BOTH paths. A's resumed restore must refuse without
        touching anything, and the final files -- one restored, one
        unlinked -- must match B's durable, proven rollback."""

        target = build_target(tmp_path)
        activator = make_activator(database)
        source = build_activated_source(
            database,
            tmp_path,
            activator,
            config_files={"config/newthing.yaml": "new: true\n"},
        )
        state_dir = tmp_path / "state"
        before_policies = (target / "config/policies.yaml").read_bytes()

        clock = _Clock(NOW)
        b_reports: list[object] = []
        calls = {"n": 0}

        def before_effect(path: str) -> None:
            calls["n"] += 1
            # paths sort as ("config/newthing.yaml", "config/policies.yaml"):
            # calls 1-2 are the apply/replace phase; call 3 is the
            # restore (unlink) of newthing.yaml -- let it really happen,
            # A still owns the claim; call 4 is about to restore
            # policies.yaml -- suspend HERE, before that critical
            # section opens.
            if calls["n"] != 4:
                return
            clock.advance(1000.0)
            b_database = Database.open(database.path)
            try:
                b_activator = make_activator(b_database)
                b_adopter = ConfigAdopter(
                    b_activator,
                    b_database,
                    target_root=target,
                    state_dir=state_dir,
                    kickstart=confirming_kickstart(
                        b_activator,
                        source,
                        target,
                        state_dir,
                        iter(range(9970, 9980)),
                    ),
                    now=clock,
                    sleep=lambda _s: None,
                    verify_timeout_seconds=0.0,
                )
                b_reports.extend(b_adopter.recover())
            finally:
                b_database.close()

        def failing_kickstart() -> None:
            raise RuntimeError("supervisor refuses to restart")

        a = ConfigAdopter(
            activator,
            database,
            target_root=target,
            state_dir=state_dir,
            kickstart=failing_kickstart,
            now=clock,
            sleep=lambda _s: None,
            verify_timeout_seconds=0.0,
            before_effect=before_effect,
        )

        with pytest.raises(ConfigAdoptionFailed):
            a.adopt(
                runtime_sha=current_head(source),
                generation=None,
                paths=["config/newthing.yaml", "config/policies.yaml"],
            )

        assert calls["n"] == 4  # A itself restored (unlinked) the first path
        assert len(b_reports) == 1
        assert b_reports[0].state == "rolled_back"  # type: ignore[attr-defined]

        # The unlink path: it never existed before adoption, and does
        # not exist now -- whether A's own unlink or B's idempotent one.
        assert not (target / "config/newthing.yaml").exists()
        # The restore path: back to its exact pre-adoption bytes, from
        # B's recovery -- A never got to touch it after losing ownership.
        assert (target / "config/policies.yaml").read_bytes() == before_policies

        rows = database.execute("SELECT state FROM config_adoptions").fetchall()
        assert [str(row["state"]) for row in rows] == ["rolled_back"]

    def test_takeover_blocks_on_the_same_transaction_until_the_effect_commits(
        self, database: Database, tmp_path: Path
    ) -> None:
        """A's ownership check has already passed for its only path and
        the filesystem mutation has not run yet -- both still inside the
        SAME ``BEGIN IMMEDIATE`` transaction. A second execution's claim
        acquisition, started concurrently on its own thread against its
        own ``Database``/connection, must BLOCK on that very SQLite
        write lock: it must not have acquired -- or even been refused --
        before A's transaction commits. Only once A commits does B's
        attempt unblock and observe A's (still live) claim."""

        target = build_target(tmp_path)
        activator = make_activator(database)
        source = build_activated_source(database, tmp_path, activator)
        state_dir = tmp_path / "state"

        b_started = threading.Event()
        b_finished = threading.Event()
        b_outcome: dict[str, object] = {}
        threads: list[threading.Thread] = []

        def run_b() -> None:
            b_database = Database.open(database.path)
            try:
                b_activator = make_activator(b_database)
                b_adopter = ConfigAdopter(
                    b_activator,
                    b_database,
                    target_root=target,
                    state_dir=state_dir,
                    kickstart=lambda: None,
                    now=lambda: NOW,
                    sleep=lambda _s: None,
                    verify_timeout_seconds=0.0,
                )
                b_started.set()
                try:
                    b_adopter._acquire_claim("b-takeover-attempt")
                    b_outcome["result"] = "acquired"
                except ConfigAdoptionRefused as refusal:
                    b_outcome["result"] = "refused"
                    b_outcome["reason"] = str(refusal)
                # Whichever way the claim attempt resolved, B's own
                # BEGIN IMMEDIATE could not even START until A's effect
                # transaction released the write lock -- which only
                # happens after A's file mutation was committed. Read
                # the file NOW, still inside this same window, to prove
                # the effect completed atomically before B could act.
                b_outcome["policies_bytes"] = (
                    target / "config/policies.yaml"
                ).read_bytes()
            finally:
                b_finished.set()
                b_database.close()

        def inside_effect(path: str) -> None:
            thread = threading.Thread(target=run_b, daemon=True)
            threads.append(thread)
            thread.start()
            assert b_started.wait(timeout=2.0), "B's takeover attempt never started"
            # A is still inside its own effect transaction here (the
            # write lock is held): B must be blocked acquiring SQLite's
            # write lock, not merely slow to decide.
            assert not b_finished.wait(timeout=0.3), (
                "B's takeover completed while A still held the effect's "
                "transaction open -- the two are not serialized"
            )

        a = ConfigAdopter(
            activator,
            database,
            target_root=target,
            state_dir=state_dir,
            kickstart=confirming_kickstart(
                activator, source, target, state_dir, iter(range(9990, 9999))
            ),
            now=lambda: NOW,
            sleep=lambda _s: None,
            verify_timeout_seconds=0.0,
            inside_effect=inside_effect,
        )

        report = a.adopt(
            runtime_sha=current_head(source),
            generation=None,
            paths=["config/policies.yaml"],
        )
        assert report.state == "verified"

        assert threads, "A never reached the effect's critical section"
        threads[0].join(timeout=5.0)
        assert b_finished.is_set()  # B proceeded once A's effect committed

        # B's outcome depends only on whether A had already released its
        # (still-terminal-pending) claim by the time B's blocked
        # BEGIN IMMEDIATE finally ran -- a race this correction does not
        # need to settle one way or the other. Either legitimate outcome
        # proves B was never refused with a stale/wrong reason and never
        # deadlocked or errored.
        assert b_outcome["result"] in ("acquired", "refused")
        if b_outcome["result"] == "refused":
            assert REASON_TARGET_CLAIMED in str(b_outcome.get("reason", ""))

        # The load-bearing proof: by the time B's transaction could even
        # begin, A's file mutation had already committed -- the effect
        # completed atomically before B could act, regardless of which
        # way the claim-ownership race above landed.
        source_policies = (source / "config/policies.yaml").read_bytes()
        assert b_outcome["policies_bytes"] == source_policies


class TestLiveReadSubtreesAreOutsideTheInventory:
    """INFRA-618 (critique finding 2): ``config/memory/`` and
    ``config/review-checklists/`` are read live and never loaded by the
    daemon, so a ``memory write`` (or a checklist append) landing between
    adoption apply and read-back must not roll the adoption back, mark it
    ambiguous or refuse it as target_diverged."""

    def test_a_memory_write_mid_adoption_leaves_the_adoption_hashes_alone(
        self, database: Database, tmp_path: Path
    ) -> None:
        from hermes_orchestrator.config_adoption import LIVE_READ_CONFIG_PREFIXES
        from hermes_orchestrator.operator_memory import (
            MEMORY_ROOT,
            template,
            write_memory,
        )
        from hermes_orchestrator.seat_packages import CHECKLIST_ROOT

        expected_prefixes = (f"{MEMORY_ROOT}/", f"{CHECKLIST_ROOT}/")
        assert expected_prefixes == LIVE_READ_CONFIG_PREFIXES
        target = build_target(tmp_path)
        git(target, "config", "user.email", "t@example.invalid")
        git(target, "config", "user.name", "t")
        git(target, "config", "commit.gpgsign", "false")
        checklist = target / "config/review-checklists/agent-orchestration.md"
        checklist.parent.mkdir(parents=True)
        checklist.write_text("- one\n", encoding="utf-8")
        assert write_memory(target, "implementer", template()).commit
        activator = make_activator(database)
        source = build_activated_source(database, tmp_path, activator)
        state_dir = tmp_path / "state"
        pids = iter(range(9101, 9110))
        confirm = confirming_kickstart(activator, source, target, state_dir, pids)
        edited = template().replace("## Inbox", "## Inbox\n\n- mid-adoption")

        def writing_kickstart() -> None:
            # Between apply and read-back: the memory changes, a checklist
            # line is appended, and a new project memory file appears.
            write_memory(target, "implementer", edited)
            write_memory(target, "merger", template(), project_key="demo")
            checklist.write_text("- one\n- two\n", encoding="utf-8")
            confirm()  # type: ignore[operator]

        adopter = ConfigAdopter(
            activator,
            database,
            target_root=target,
            state_dir=state_dir,
            kickstart=writing_kickstart,
            now=lambda: NOW,
            sleep=lambda _seconds: None,
            verify_timeout_seconds=0.0,
        )
        real_acquire_claim = adopter._acquire_claim

        def writing_acquire_claim(adoption_id: str, **kwargs: object) -> object:
            # Between plan and mutation: the pre-mutation inventory check.
            write_memory(target, "orchestrator", template())
            return real_acquire_claim(adoption_id, **kwargs)

        adopter._acquire_claim = writing_acquire_claim  # type: ignore[method-assign]

        report = adopter.adopt(
            runtime_sha=current_head(source),
            generation=None,
            paths=["config/policies.yaml"],
        )

        assert report.state == "verified", report.reason
        row = journal_row(database, report.adoption_id)
        preserved = json.loads(str(row["preserved_hashes_json"]))
        assert preserved
        assert not [
            path for path in preserved if path.startswith(LIVE_READ_CONFIG_PREFIXES)
        ]
        assert "config/playbooks.yaml" in preserved
        assert (target / "config/memory/implementer.md").read_text(
            encoding="utf-8"
        ) == edited
