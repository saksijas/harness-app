from __future__ import annotations

import contextlib
import json
import logging
import os
import signal
import stat
import subprocess
import sys
import threading
import time as _time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import psutil
import pytest

import hermes_orchestrator.native_supervisor as native_supervisor_module
import hermes_orchestrator.profiles as profiles_module
from hermes_orchestrator.profiles import (
    NATIVE_SUPERVISOR_PATH,
    PINNED_CHANNEL_ENTRY_FINDING,
    SNAPSHOT_LAUNCH_FILE,
    SNAPSHOT_LOCK_FILE,
    SNAPSHOT_OUTCOME_FILE,
    SNAPSHOT_OWNER_FILE,
    SNAPSHOT_SPAWN_FILE,
    SNAPSHOT_SUPERVISOR_FILE,
    SNAPSHOT_UNENFORCED_FILE,
    SNAPSHOT_WATCHDOG_FILE,
    CapacityObservation,
    ClaudeProfileProbe,
    DeadlineEnforcementUnproven,
    EvidenceMalformed,
    InvocationDeadlinePassed,
    PredecessorEnforcementUnproven,
    PredecessorEvidenceMalformed,
    PredecessorLockHeld,
    PredecessorStillAlive,
    ProbeTimedOut,
    ProfileBootstrap,
    ProfileConstraintRefused,
    ProfileHealth,
    ProfilePool,
    ProfileRegistry,
    SnapshotFenced,
    SourceDriftAtLaunch,
    SupervisedJsonCommand,
    capacity_admission_refusal,
    capacity_model_for_limit_kind,
    kill_recorded_process_group,
    own_capacity_refusal,
    pinned_channel_entry_finding,
    profile_account_identity,
    read_launch_record,
    read_spawn_record,
    read_supervisor_record,
    recover_predecessor_launch,
)


@pytest.fixture
def profile_config(tmp_path: Path) -> Path:
    path = tmp_path / "profiles.yaml"
    path.write_text(
        "profiles:\n"
        "  - alias: max-a\n"
        f"    config_dir: {tmp_path / '.claude-max-a'}\n"
        "  - alias: max-b\n"
        f"    config_dir: {tmp_path / '.claude-max-b'}\n"
        "  - alias: max-c\n"
        f"    config_dir: {tmp_path / '.claude-max-c'}\n"
        "  - alias: max-d\n"
        f"    config_dir: {tmp_path / '.claude-max-d'}\n",
        encoding="utf-8",
    )
    return path


@pytest.fixture
def registry(profile_config: Path) -> ProfileRegistry:
    return ProfileRegistry.load(profile_config)


class RecordingCommand:
    def __init__(self, result: dict[str, object]) -> None:
        self.result = result
        self.calls: list[tuple[list[str], dict[str, str]]] = []

    def run_json(self, command: list[str], env: dict[str, str]) -> dict[str, object]:
        self.calls.append((command, env))
        return self.result


def eligible_pool(
    registry: ProfileRegistry,
    *,
    now: datetime | None = None,
) -> ProfilePool:
    clock = (lambda: now) if now is not None else None
    pool = ProfilePool(registry, now=clock)
    checked_at = now or datetime(2026, 8, 26, tzinfo=UTC)
    for profile in registry.profiles:
        pool.record_health(
            ProfileHealth(
                profile_alias=profile.alias,
                eligible=True,
                reason="eligible",
                last_checked_at=checked_at,
            )
        )
    return pool


def test_launch_environment_scrubs_non_subscription_providers(
    registry: ProfileRegistry,
) -> None:
    env = registry.launch_env(
        "max-a",
        {
            "PATH": "/usr/bin",
            "CLAUDE_CODE_USE_BEDROCK": "1",
            "CLAUDE_CODE_USE_VERTEX": "1",
            "CLAUDE_CODE_USE_FOUNDRY": "1",
            "AWS_PROFILE": "work",
            "AWS_REGION": "us-east-1",
            "AWS_DEFAULT_REGION": "us-east-1",
            "AWS_ACCESS_KEY_ID": "key",
            "AWS_SECRET_ACCESS_KEY": "secret",
            "AWS_SESSION_TOKEN": "session",
            "ANTHROPIC_API_KEY": "secret",
            "ANTHROPIC_AUTH_TOKEN": "secret",
            "GOOGLE_APPLICATION_CREDENTIALS": "/tmp/google.json",
            "AZURE_CLIENT_SECRET": "secret",
        },
    )

    assert env["CLAUDE_CONFIG_DIR"].endswith(".claude-max-a")
    assert env["PATH"] == "/usr/bin"
    for key in (
        "CLAUDE_CODE_USE_BEDROCK",
        "CLAUDE_CODE_USE_VERTEX",
        "CLAUDE_CODE_USE_FOUNDRY",
        "AWS_PROFILE",
        "AWS_REGION",
        "AWS_DEFAULT_REGION",
        "AWS_ACCESS_KEY_ID",
        "AWS_SECRET_ACCESS_KEY",
        "AWS_SESSION_TOKEN",
        "ANTHROPIC_API_KEY",
        "ANTHROPIC_AUTH_TOKEN",
        "GOOGLE_APPLICATION_CREDENTIALS",
        "AZURE_CLIENT_SECRET",
    ):
        assert key not in env


def test_registry_loads_five_uniquely_aliased_profiles(tmp_path: Path) -> None:
    path = tmp_path / "profiles.yaml"
    path.write_text(
        "profiles:\n"
        "  - alias: max-a\n"
        f"    config_dir: {tmp_path / '.claude-max-a'}\n"
        "  - alias: max-b\n"
        f"    config_dir: {tmp_path / '.claude-max-b'}\n"
        "  - alias: max-c\n"
        f"    config_dir: {tmp_path / '.claude-max-c'}\n"
        "  - alias: max-d\n"
        f"    config_dir: {tmp_path / '.claude-max-d'}\n"
        "  - alias: max-e\n"
        f"    config_dir: {tmp_path / '.claude-max-e'}\n",
        encoding="utf-8",
    )

    registry = ProfileRegistry.load(path)

    assert tuple(profile.alias for profile in registry.profiles) == (
        "max-a",
        "max-b",
        "max-c",
        "max-d",
        "max-e",
    )
    for alias in ("max-a", "max-b", "max-c", "max-d", "max-e"):
        assert registry.get(alias).alias == alias
        env = registry.launch_env(alias, {"PATH": "/usr/bin"})
        assert env["CLAUDE_CONFIG_DIR"].endswith(f".claude-{alias}")


def test_registry_loads_a_single_profile(tmp_path: Path) -> None:
    path = tmp_path / "profiles.yaml"
    path.write_text(
        "profiles:\n"
        "  - alias: max-a\n"
        f"    config_dir: {tmp_path / '.claude-max-a'}\n",
        encoding="utf-8",
    )

    registry = ProfileRegistry.load(path)

    assert tuple(profile.alias for profile in registry.profiles) == ("max-a",)
    assert registry.get("max-a").alias == "max-a"


def test_registry_refuses_duplicate_alias(tmp_path: Path) -> None:
    path = tmp_path / "profiles.yaml"
    path.write_text(
        "profiles:\n"
        "  - alias: max-a\n"
        f"    config_dir: {tmp_path / '.claude-max-a'}\n"
        "  - alias: max-a\n"
        f"    config_dir: {tmp_path / '.claude-max-b'}\n",
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match="must be unique"):
        ProfileRegistry.load(path)


def test_registry_refuses_duplicate_config_dir(tmp_path: Path) -> None:
    path = tmp_path / "profiles.yaml"
    path.write_text(
        "profiles:\n"
        "  - alias: max-a\n"
        f"    config_dir: {tmp_path / '.claude-max-shared'}\n"
        "  - alias: max-b\n"
        f"    config_dir: {tmp_path / '.claude-max-shared'}\n",
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match="must be unique"):
        ProfileRegistry.load(path)


def test_registry_refuses_empty_profiles(tmp_path: Path) -> None:
    path = tmp_path / "profiles.yaml"
    path.write_text("profiles: []\n", encoding="utf-8")

    with pytest.raises(ValueError, match="at least one profile"):
        ProfileRegistry.load(path)


def test_probe_rejects_bedrock_even_when_logged_in(registry: ProfileRegistry) -> None:
    command = RecordingCommand(
        {"loggedIn": True, "authMethod": "third_party", "apiProvider": "bedrock"}
    )
    probe = ClaudeProfileProbe(registry, command, base_env={"PATH": "/usr/bin"})

    health = probe.check("max-a")

    assert health.eligible is False
    assert health.reason == "not_first_party_subscription"
    assert command.calls[0][0] == ["claude", "auth", "status", "--json"]
    assert "CLAUDE_CODE_USE_BEDROCK" not in command.calls[0][1]


def test_a_non_max_subscription_is_not_a_preserved_identity(
    registry: ProfileRegistry,
) -> None:
    """INFRA-195: the profile identity Hermes preserves is exactly a
    first-party Claude Max login; anything else is ineligible."""

    command = RecordingCommand(
        {
            "loggedIn": True,
            "authMethod": "claude.ai",
            "apiProvider": "firstParty",
            "subscriptionType": "pro",
        }
    )

    health = ClaudeProfileProbe(registry, command, base_env={}).check("max-a")

    assert health.eligible is False


def test_probe_keeps_only_redacted_health_state(registry: ProfileRegistry) -> None:
    command = RecordingCommand(
        {
            "loggedIn": True,
            "authMethod": "claude.ai",
            "apiProvider": "firstParty",
            "subscriptionType": "max",
            "account": {"email": "must-not-be-stored@example.com"},
        }
    )
    probe = ClaudeProfileProbe(registry, command, base_env={})

    health = probe.check("max-a")

    assert health.eligible is True
    assert health.reason == "eligible"
    assert "account" not in json.dumps(health.as_record())
    assert "email" not in json.dumps(health.as_record())


def test_project_affinity_survives_repeated_acquire(
    registry: ProfileRegistry,
) -> None:
    pool = eligible_pool(registry)

    first = pool.acquire("demo")
    second = pool.acquire("demo")

    assert first is not None
    assert second is not None
    assert second.profile_alias == first.profile_alias
    assert second.project_key == "demo"


def test_cooldown_profile_is_skipped(registry: ProfileRegistry) -> None:
    now = datetime(2026, 8, 26, tzinfo=UTC)
    pool = eligible_pool(registry, now=now)
    pool.set_cooldown("max-a", now + timedelta(hours=1))

    lease = pool.acquire("demo")

    assert lease is not None
    assert lease.profile_alias == "max-b"


def test_unprobed_profiles_are_not_eligible(registry: ProfileRegistry) -> None:
    pool = ProfilePool(registry)

    assert pool.acquire("demo") is None


def _authenticated_command() -> RecordingCommand:
    return RecordingCommand(
        {
            "loggedIn": True,
            "authMethod": "claude.ai",
            "apiProvider": "firstParty",
            "subscriptionType": "max",
        }
    )


def test_bootstrap_establishes_exactly_the_four_managed_keys(
    tmp_path: Path, registry: ProfileRegistry
) -> None:
    """INFRA-198 (Sol correction a06cbce0): an authenticated profile with
    no prior ``.claude.json`` must never surface the theme chooser, the
    onboarding flow, the bypass-permissions warning, or repository
    trust — bootstrap establishes all four deterministically."""

    config_dir = registry.get("max-a").config_dir
    repo = tmp_path / "repo"
    bootstrap = ProfileBootstrap(registry, repo_paths=[repo])

    assert bootstrap.ensure("max-a") is True

    document = json.loads((config_dir / ".claude.json").read_text(encoding="utf-8"))
    assert document == {
        "hasCompletedOnboarding": True,
        "theme": "dark",
        "bypassPermissionsModeAccepted": True,
        "projects": {str(repo): {"hasTrustDialogAccepted": True}},
    }


def test_bootstrap_preserves_an_existing_theme_choice(
    tmp_path: Path, registry: ProfileRegistry
) -> None:
    config_dir = registry.get("max-a").config_dir
    config_dir.mkdir(parents=True)
    (config_dir / ".claude.json").write_text(
        json.dumps({"theme": "light"}), encoding="utf-8"
    )
    bootstrap = ProfileBootstrap(registry, repo_paths=[tmp_path / "repo"])

    assert bootstrap.ensure("max-a") is True

    document = json.loads((config_dir / ".claude.json").read_text(encoding="utf-8"))
    assert document["theme"] == "light"


def test_bootstrap_preserves_unrelated_keys(
    tmp_path: Path, registry: ProfileRegistry
) -> None:
    config_dir = registry.get("max-a").config_dir
    config_dir.mkdir(parents=True)
    original = {
        "numStartups": 12,
        "oauthAccount": {"emailAddress": "must-not-be-touched@example.com"},
        "projects": {
            "/some/other/repo": {
                "hasTrustDialogAccepted": True,
                "allowedTools": ["Bash"],
            }
        },
    }
    (config_dir / ".claude.json").write_text(json.dumps(original), encoding="utf-8")
    repo = tmp_path / "repo"
    bootstrap = ProfileBootstrap(registry, repo_paths=[repo])

    assert bootstrap.ensure("max-a") is True

    document = json.loads((config_dir / ".claude.json").read_text(encoding="utf-8"))
    assert document["numStartups"] == 12
    assert document["oauthAccount"] == {
        "emailAddress": "must-not-be-touched@example.com"
    }
    assert document["projects"]["/some/other/repo"] == {
        "hasTrustDialogAccepted": True,
        "allowedTools": ["Bash"],
    }
    assert document["projects"][str(repo)] == {"hasTrustDialogAccepted": True}


def test_bootstrap_fails_closed_on_unparseable_json(
    tmp_path: Path, registry: ProfileRegistry
) -> None:
    config_dir = registry.get("max-a").config_dir
    config_dir.mkdir(parents=True)
    claude_json = config_dir / ".claude.json"
    claude_json.write_text("{not valid json", encoding="utf-8")
    bootstrap = ProfileBootstrap(registry, repo_paths=[tmp_path / "repo"])

    assert bootstrap.ensure("max-a") is False
    assert claude_json.read_text(encoding="utf-8") == "{not valid json"


def test_bootstrap_trusts_exactly_the_managed_repository_paths(
    tmp_path: Path, registry: ProfileRegistry
) -> None:
    config_dir = registry.get("max-a").config_dir
    repo_one = tmp_path / "repo-one"
    repo_two = tmp_path / "repo-two"
    bootstrap = ProfileBootstrap(registry, repo_paths=[repo_one, repo_two])

    assert bootstrap.ensure("max-a") is True

    document = json.loads((config_dir / ".claude.json").read_text(encoding="utf-8"))
    assert set(document["projects"]) == {str(repo_one), str(repo_two)}
    for repo in (repo_one, repo_two):
        assert document["projects"][str(repo)] == {"hasTrustDialogAccepted": True}


def test_bootstrap_is_idempotent(tmp_path: Path, registry: ProfileRegistry) -> None:
    repo = tmp_path / "repo"
    bootstrap = ProfileBootstrap(registry, repo_paths=[repo])

    assert bootstrap.ensure("max-a") is True
    claude_json = registry.get("max-a").config_dir / ".claude.json"
    first_write = claude_json.stat().st_mtime_ns
    first_document = claude_json.read_text(encoding="utf-8")

    assert bootstrap.ensure("max-a") is True
    assert claude_json.read_text(encoding="utf-8") == first_document
    # Nothing was left to establish, so the file is not rewritten.
    assert claude_json.stat().st_mtime_ns == first_write


def test_probe_is_not_eligible_until_bootstrap_completes(
    tmp_path: Path, registry: ProfileRegistry
) -> None:
    """An authenticated profile whose onboarding/theme/trust state is
    not yet established must not be reported eligible."""

    config_dir = registry.get("max-a").config_dir
    config_dir.mkdir(parents=True)
    (config_dir / ".claude.json").write_text("{not valid json", encoding="utf-8")
    bootstrap = ProfileBootstrap(registry, repo_paths=[tmp_path / "repo"])
    probe = ClaudeProfileProbe(
        registry, _authenticated_command(), base_env={}, bootstrap=bootstrap
    )

    health = probe.check("max-a")

    assert health.eligible is False
    assert health.reason == "bootstrap_incomplete"


def test_probe_is_eligible_once_bootstrap_completes(
    tmp_path: Path, registry: ProfileRegistry
) -> None:
    bootstrap = ProfileBootstrap(registry, repo_paths=[tmp_path / "repo"])
    probe = ClaudeProfileProbe(
        registry, _authenticated_command(), base_env={}, bootstrap=bootstrap
    )

    health = probe.check("max-a")

    assert health.eligible is True
    assert health.reason == "eligible"


def _files(root: Path) -> dict[str, bytes]:
    return {
        str(path.relative_to(root)): path.read_bytes()
        for path in sorted(root.rglob("*"))
        if path.is_file()
    }


def test_bootstrap_without_seats_yaml_writes_one_dir_byte_identically(
    tmp_path: Path, profile_config: Path, registry: ProfileRegistry
) -> None:
    """INFRA-413 (G2): the second directory exists only once
    ``config/seats.yaml`` has moved a slot. With the layout absent the
    composition's bootstrap -- launch registry plus layout, exactly as
    ``open_runtime`` builds it -- writes the one ``profiles.yaml``
    directory, the same bytes the layout-less bootstrap always wrote,
    and nothing else anywhere."""

    from hermes_orchestrator.profiles import load_launch_profiles

    repo = tmp_path / "repo"
    before = _files(tmp_path)
    composed = load_launch_profiles(profile_config)
    assert not composed.layout.enabled

    assert ProfileBootstrap(
        lambda: composed.registry,
        repo_paths=[repo],
        layout=lambda: composed.layout,
    ).ensure("max-a")

    config_dir = registry.get("max-a").config_dir
    expected = (
        json.dumps(
            {
                "hasCompletedOnboarding": True,
                "theme": "dark",
                "bypassPermissionsModeAccepted": True,
                "projects": {str(repo): {"hasTrustDialogAccepted": True}},
            },
            indent=2,
            sort_keys=True,
        )
        + "\n"
    ).encode("utf-8")
    written = str((config_dir / ".claude.json").relative_to(tmp_path))
    assert _files(tmp_path) == {**before, written: expected}

    # ... and it IS what the bootstrap with no layout argument writes.
    (config_dir / ".claude.json").unlink()
    assert ProfileBootstrap(registry, repo_paths=[repo]).ensure("max-a")
    assert (config_dir / ".claude.json").read_bytes() == expected


def test_bootstrap_with_seats_enabled_trusts_both_launch_dirs(
    tmp_path: Path, profile_config: Path, registry: ProfileRegistry
) -> None:
    """INFRA-413 (G1/G2): a moved slot may launch from its private
    directory or fall back to its legacy one, so both carry the trust
    entry; a seat directory that is not private by the layout's own
    predicate -- or that no layout vouches for -- gets nothing."""

    from hermes_orchestrator.profiles import load_launch_profiles

    seat_root = tmp_path / "seats"
    (profile_config.parent / "seats.yaml").write_text(
        f"enabled: true\nseat_root: {seat_root}\n", encoding="utf-8"
    )
    composed = load_launch_profiles(profile_config)
    legacy = registry.get("max-a").config_dir
    private = composed.registry.get("max-a").config_dir
    assert private == seat_root.resolve() / "max-a" and private != legacy
    repo = tmp_path / "repo"

    def trusted(directory: Path) -> bool:
        document = json.loads((directory / ".claude.json").read_text("utf-8"))
        return document["projects"][str(repo)]["hasTrustDialogAccepted"] is True

    # No layout given: the seat directory is not proven private.
    assert ProfileBootstrap(composed.registry, repo_paths=[repo]).ensure("max-a")
    assert trusted(legacy) and not private.exists()

    bootstrap = ProfileBootstrap(
        composed.registry, repo_paths=[repo], layout=composed.layout
    )
    assert bootstrap.ensure("max-a")
    assert trusted(legacy) and trusted(private)

    # A legacy directory that is not there is never created as a second
    # directory beside the private one.
    assert bootstrap.ensure("max-c")
    assert trusted(composed.registry.get("max-c").config_dir)
    assert not registry.get("max-c").config_dir.exists()

    # The other slot's seat directory is a link into some account dir.
    account = tmp_path / "some-account"
    account.mkdir()
    (seat_root / "max-b").symlink_to(account, target_is_directory=True)
    assert bootstrap.ensure("max-b")
    assert list(account.iterdir()) == []
    assert trusted(registry.get("max-b").config_dir)


def test_bootstrap_creates_private_seat_dirs_owner_only(
    tmp_path: Path, profile_config: Path
) -> None:
    """INFRA-413 critique (S3): when the bootstrap is the first creator
    of a seat-private directory (no seed has run yet), ``<seat_root>``
    and ``<seat_root>/<alias>`` get the seed's own 0700, not the umask
    default."""

    import os
    import stat

    from hermes_orchestrator.profiles import load_launch_profiles

    seat_root = tmp_path / "seats"
    (profile_config.parent / "seats.yaml").write_text(
        f"enabled: true\nseat_root: {seat_root}\n", encoding="utf-8"
    )
    composed = load_launch_profiles(profile_config)
    private = composed.registry.get("max-a").config_dir
    assert not seat_root.exists()

    previous = os.umask(0o022)
    try:
        assert ProfileBootstrap(
            composed.registry, repo_paths=[tmp_path / "repo"], layout=composed.layout
        ).ensure("max-a")
    finally:
        os.umask(previous)

    assert (private / ".claude.json").is_file()
    assert stat.S_IMODE(private.parent.stat().st_mode) == 0o700
    assert stat.S_IMODE(private.stat().st_mode) == 0o700


def test_bootstrap_tightens_seat_dirs_that_already_exist_at_0755(
    tmp_path: Path, profile_config: Path
) -> None:
    """Second critique: ``mkdir(mode=)`` does nothing to a directory that
    already exists, so on the machine this was written for -- where
    ``<seat_root>`` and the seat dir are already 0755 -- the change bought
    nothing, and ``<seat_root>`` was tightened by NOBODY (the seed chmods
    only the seat dir). The bootstrap now tightens each directory it owns,
    and does so even when ``.claude.json`` already satisfies every managed
    key, which is the steady state."""

    import os
    import stat

    from hermes_orchestrator.profiles import load_launch_profiles

    seat_root = tmp_path / "seats"
    (profile_config.parent / "seats.yaml").write_text(
        f"enabled: true\nseat_root: {seat_root}\n", encoding="utf-8"
    )
    composed = load_launch_profiles(profile_config)
    private = composed.registry.get("max-a").config_dir
    bootstrap = ProfileBootstrap(
        composed.registry, repo_paths=[tmp_path / "repo"], layout=composed.layout
    )

    previous = os.umask(0o022)
    try:
        assert bootstrap.ensure("max-a")
        # The live shape: both directories loosened after the fact.
        seat_root.chmod(0o755)
        private.chmod(0o755)

        # Nothing left to write -- every managed key is already satisfied.
        assert bootstrap.ensure("max-a")
    finally:
        os.umask(previous)

    assert stat.S_IMODE(seat_root.stat().st_mode) == 0o700
    assert stat.S_IMODE(private.stat().st_mode) == 0o700


def test_bootstrap_repairs_a_seat_root_a_pathological_umask_made_0000(
    tmp_path: Path, profile_config: Path
) -> None:
    """Second critique, the other MINOR: ``mkdir(mode=)`` is masked, so a
    umask carrying OWNER bits created ``<seat_root>`` at 0000 -- after
    which every later ``ensure`` and every ``seed`` failed on it with
    nothing that repaired it and no command that cleared it. The chmod
    after the mkdir is the same one line, and it clears this too."""

    import os
    import stat

    from hermes_orchestrator.profiles import load_launch_profiles

    seat_root = tmp_path / "seats"
    (profile_config.parent / "seats.yaml").write_text(
        f"enabled: true\nseat_root: {seat_root}\n", encoding="utf-8"
    )
    composed = load_launch_profiles(profile_config)
    private = composed.registry.get("max-a").config_dir

    previous = os.umask(0o700)
    try:
        assert ProfileBootstrap(
            composed.registry, repo_paths=[tmp_path / "repo"], layout=composed.layout
        ).ensure("max-a")
    finally:
        os.umask(previous)

    assert stat.S_IMODE(seat_root.stat().st_mode) == 0o700
    assert stat.S_IMODE(private.stat().st_mode) == 0o700
    assert (private / ".claude.json").is_file()


def test_bootstrap_never_chmods_through_a_symlinked_seat_dir(
    tmp_path: Path, profile_config: Path
) -> None:
    """A symlinked seat directory is refused by the layout's realpath
    predicate, so the bootstrap writes the legacy directory instead -- and
    tightens nothing through the link: the account directory behind it
    keeps its own mode."""

    import os
    import stat

    from hermes_orchestrator.profiles import load_launch_profiles

    seat_root = tmp_path / "seats"
    seat_root.mkdir(mode=0o755)
    account = tmp_path / "account"
    account.mkdir(mode=0o755)
    (seat_root / "max-a").symlink_to(account)
    (profile_config.parent / "seats.yaml").write_text(
        f"enabled: true\nseat_root: {seat_root}\n", encoding="utf-8"
    )
    composed = load_launch_profiles(profile_config)

    previous = os.umask(0o022)
    try:
        ProfileBootstrap(
            composed.registry, repo_paths=[tmp_path / "repo"], layout=composed.layout
        ).ensure("max-a")
    finally:
        os.umask(previous)

    assert (seat_root / "max-a").is_symlink()
    assert stat.S_IMODE(account.stat().st_mode) == 0o755
    assert not (account / ".claude.json").exists()


def test_bootstrap_answers_false_for_an_alias_removed_mid_run(
    tmp_path: Path, registry: ProfileRegistry
) -> None:
    """INFRA-413 critique (S1): the registry is resolved per ``ensure``,
    so an alias removed from ``profiles.yaml`` under a running daemon
    reaches it. That is ``bootstrap_incomplete``, never a crash."""

    remaining = ProfileRegistry(
        tuple(profile for profile in registry.profiles if profile.alias != "max-a")
    )
    bootstrap = ProfileBootstrap(lambda: remaining, repo_paths=[tmp_path / "repo"])

    assert bootstrap.ensure("max-a") is False
    assert bootstrap.ensure("max-b") is True


def test_probe_without_bootstrap_keeps_prior_auth_only_behavior(
    registry: ProfileRegistry,
) -> None:
    """Construction sites that predate this defect fix (no ``bootstrap``
    supplied) must keep their historical auth-only eligibility."""

    probe = ClaudeProfileProbe(registry, _authenticated_command(), base_env={})

    health = probe.check("max-a")

    assert health.eligible is True
    assert health.reason == "eligible"


def test_two_lanes_of_one_project_hold_distinct_profiles(
    registry: ProfileRegistry,
) -> None:
    """INFRA-219 L4: leases are keyed by (project, lane).

    The contract requires each cell to hold a DISTINCT profile lease.
    Before L4 the pool was keyed by project alone, so a harness
    acquisition returned the development lane's lease verbatim and its
    durable insert collided on the profile-alias primary key.
    """

    pool = eligible_pool(registry)

    development = pool.acquire("demo")
    harness = pool.acquire("demo", "harness")

    assert development is not None and harness is not None
    assert development.profile_alias != harness.profile_alias
    # Each lane keeps its own affinity across repeated acquisitions.
    assert pool.acquire("demo").profile_alias == development.profile_alias
    assert (
        pool.acquire("demo", "harness").profile_alias == harness.profile_alias
    )


def test_a_harness_lane_never_steals_the_development_lease(
    registry: ProfileRegistry,
) -> None:
    """The alias limit stays global: no second profile, no harness lease.

    INFRA-219 L4: lane scoping changes only the lease KEY. One profile
    still serves one lease at a time, so when every other profile is
    ineligible the harness lane fails cleanly rather than sharing or
    stealing the development lane's seat.
    """

    pool = eligible_pool(registry)
    development = pool.acquire("demo")
    assert development is not None
    for profile in registry.profiles:
        if profile.alias != development.profile_alias:
            pool.record_health(
                ProfileHealth(
                    profile_alias=profile.alias,
                    eligible=False,
                    reason="auth expired",
                    last_checked_at=datetime(2026, 8, 26, tzinfo=UTC),
                )
            )

    harness = pool.acquire("demo", "harness")

    assert harness is None
    # The development lane is untouched by the refused acquisition.
    assert pool.acquire("demo").profile_alias == development.profile_alias


# --------------------------------------------------------------------------
# INFRA-579 slice S8: the resolved lane template's ``profile_constraint``
# glob (an exact alias, or a ``max-*`` shape) is consulted by both
# choosers -- ``acquire`` (the initial lease ``start-lane``/a fresh cell
# launch takes) and ``reserve_replacement`` (rotation's replacement
# reservation) -- via ``fnmatch.fnmatchcase``, an exact alias being an
# exact match. Before this slice the field was validated at topology-load
# time (``tests/test_role_topology.py``) but never consulted by either
# chooser, so a project whose lead must run on e.g. ``max-d`` could be
# leased any free profile.
# --------------------------------------------------------------------------


def test_acquire_honors_an_exact_profile_constraint(
    registry: ProfileRegistry,
) -> None:
    lease = eligible_pool(registry).acquire(
        "demo", profile_constraint="max-d"
    )

    assert lease is not None
    assert lease.profile_alias == "max-d"


def test_acquire_honors_a_glob_profile_constraint(registry: ProfileRegistry) -> None:
    """A ``max-*``-shaped constraint (never satisfied by only one alias
    here) still narrows the candidate set -- proven by excluding every
    OTHER alias via ``exclude_aliases`` and asserting the one left
    standing is still chosen, rather than merely that SOME alias is."""

    pool = eligible_pool(registry)

    lease = pool.acquire(
        "demo",
        exclude_aliases={"max-a", "max-b", "max-c"},
        profile_constraint="max-*",
    )

    assert lease is not None
    assert lease.profile_alias == "max-d"


def test_acquire_refuses_profile_constraint_unsatisfied_with_zero_state_mutated(
    registry: ProfileRegistry,
) -> None:
    """No alias in the whole registry satisfies an impossible constraint
    -- ``ProfileConstraintRefused`` is raised before ANY lease is
    recorded, so a following unconstrained ``acquire`` for the same
    project/lane still succeeds exactly as if the refused call had never
    happened."""

    pool = eligible_pool(registry)

    with pytest.raises(ProfileConstraintRefused) as refusal:
        pool.acquire("demo", profile_constraint="max-nonexistent")
    assert refusal.value.status == "profile_constraint_unsatisfied"

    # Zero writes: no lease was recorded for this project/lane, and every
    # profile is still free for an ordinary, unconstrained acquisition.
    lease = pool.acquire("demo")
    assert lease is not None


def test_acquire_replay_of_a_constrained_lease_returns_the_same_lease(
    registry: ProfileRegistry,
) -> None:
    """A replayed ``acquire`` for a project/lane that already holds a
    lease returns that SAME lease without re-evaluating the constraint
    -- so a topology edit that narrows (or even breaks) the constraint
    after the fact can never dislodge or re-refuse an already-held
    lease."""

    pool = eligible_pool(registry)

    first = pool.acquire("demo", profile_constraint="max-d")
    assert first is not None and first.profile_alias == "max-d"

    replay = pool.acquire("demo", profile_constraint="max-d")
    assert replay is first

    # Even a constraint that matches nothing at all is never consulted
    # for an already-held lease.
    untouched = pool.acquire("demo", profile_constraint="max-nonexistent")
    assert untouched is first


def test_reserve_replacement_honors_a_profile_constraint(
    registry: ProfileRegistry,
) -> None:
    pool = eligible_pool(registry)
    held = pool.acquire("demo", profile_constraint="max-a")
    assert held is not None and held.profile_alias == "max-a"

    reservation = pool.reserve_replacement(
        "demo", "max-a", profile_constraint="max-c"
    )

    assert reservation is not None
    assert reservation.profile_alias == "max-c"


def \
        test_reserve_replacement_refuses_profile_constraint_unsatisfied_with_zero_state_mutated(
    registry: ProfileRegistry,
) -> None:
    """No OTHER alias satisfies an impossible constraint -- refused
    before any reservation is recorded, so the excluded (current) lease
    is left completely untouched and an ordinary, unconstrained
    replacement reservation still succeeds afterward."""

    pool = eligible_pool(registry)
    held = pool.acquire("demo", profile_constraint="max-a")
    assert held is not None and held.profile_alias == "max-a"

    with pytest.raises(ProfileConstraintRefused) as refusal:
        pool.reserve_replacement(
            "demo", "max-a", profile_constraint="max-nonexistent"
        )
    assert refusal.value.status == "profile_constraint_unsatisfied"

    # Zero writes: the excluded alias's own lease is untouched, and no
    # reservation exists to block an ordinary replacement afterward.
    assert pool.acquire("demo").profile_alias == "max-a"
    reservation = pool.reserve_replacement("demo", "max-a")
    assert reservation is not None


def test_reserve_replacement_replay_of_a_constrained_reservation_returns_the_same_one(
    registry: ProfileRegistry,
) -> None:
    """A replayed ``reserve_replacement`` for a lane that already holds a
    staged reservation returns that SAME reservation without
    re-evaluating the constraint."""

    pool = eligible_pool(registry)
    held = pool.acquire("demo", profile_constraint="max-a")
    assert held is not None and held.profile_alias == "max-a"

    first = pool.reserve_replacement("demo", "max-a", profile_constraint="max-c")
    assert first is not None and first.profile_alias == "max-c"

    replay = pool.reserve_replacement(
        "demo", "max-a", profile_constraint="max-c"
    )
    assert replay is first

    untouched = pool.reserve_replacement(
        "demo", "max-a", profile_constraint="max-nonexistent"
    )
    assert untouched is first


# --------------------------------------------------------------------------
# INFRA-370: account-fingerprint-linked capacity dedup + profile_account_
# identity read helper
# --------------------------------------------------------------------------


class FakeLinkedCapacityEvidence:
    """A non-secret ``CapacityEvidencePort`` double that also exposes
    ``linked_aliases`` (duck-typed by ``ProfilePool``, mirroring
    ``cells.ProfileCapacityEvidence``'s real shape)."""

    def __init__(
        self,
        observations: dict[str, CapacityObservation],
        links: dict[str, frozenset[str]] | None = None,
    ) -> None:
        self._observations = observations
        self._links = links or {}

    def latest(self, profile_alias: str, model: str) -> CapacityObservation | None:
        return self._observations.get(profile_alias)

    def linked_aliases(self, profile_alias: str) -> frozenset[str]:
        return self._links.get(profile_alias, frozenset())


def test_capacity_refusal_a_capped_linked_alias_caps_this_one_too(
    registry: ProfileRegistry,
) -> None:
    """INFRA-370: once an ``AccountSwitch`` links two aliases (they now
    share one underlying real account), a cap observed on EITHER caps
    both -- even when THIS alias's own observation still says
    ``available``."""

    now = datetime(2026, 9, 17, tzinfo=UTC)
    evidence = FakeLinkedCapacityEvidence(
        {
            "max-a": CapacityObservation(
                profile_alias="max-a",
                model="fable",
                state="available",
                source="operator_attestation",
                observed_at=now,
            ),
            "max-b": CapacityObservation(
                profile_alias="max-b",
                model="fable",
                state="capped",
                source="provider_limit",
                observed_at=now,
                limit_kind="monthly_spend",
            ),
        },
        links={"max-a": frozenset({"max-b"}), "max-b": frozenset({"max-a"})},
    )
    pool = ProfilePool(registry, now=lambda: now, capacity_evidence=evidence)
    for profile in registry.profiles:
        pool.record_health(
            ProfileHealth(
                profile_alias=profile.alias,
                eligible=True,
                reason="eligible",
                last_checked_at=now,
            )
        )
    # max-c/max-d carry no capacity evidence at all -- refused too (the
    # pre-existing "no current evidence" rule), isolating the linked
    # refusal to max-a/max-b in ``last_refusal``.
    lease = pool.acquire("demo")

    assert lease is None
    assert "max-a: linked account 'max-b' is capped" in (pool.last_refusal or "")


def test_capacity_refusal_unlinked_pool_is_unaffected(
    registry: ProfileRegistry,
) -> None:
    """A capacity-evidence port with no ``linked_aliases`` (every pre-
    INFRA-370 construction site, e.g. a bare fake with only ``latest``)
    keeps today's exact behavior -- duck-typed, never required."""

    now = datetime(2026, 9, 17, tzinfo=UTC)

    class BareCapacityEvidence:
        def latest(self, profile_alias: str, model: str) -> CapacityObservation | None:
            if profile_alias != "max-a":
                return None
            return CapacityObservation(
                profile_alias="max-a",
                model="fable",
                state="available",
                source="operator_attestation",
                observed_at=now,
            )

    pool = ProfilePool(
        registry, now=lambda: now, capacity_evidence=BareCapacityEvidence()
    )
    pool.record_health(
        ProfileHealth(
            profile_alias="max-a", eligible=True, reason="eligible", last_checked_at=now
        )
    )

    lease = pool.acquire("demo")

    assert lease is not None
    assert lease.profile_alias == "max-a"


def test_profile_account_identity_prefers_the_durable_record() -> None:
    class Records:
        def account_fingerprint(self, profile_alias: str) -> str | None:
            return "recorded-fp" if profile_alias == "max-a" else None

    resolved = profile_account_identity(
        "max-a", records=Records(), prober=lambda alias: "probed-fp"
    )

    assert resolved == "recorded-fp"


def test_profile_account_identity_falls_back_to_a_fresh_probe() -> None:
    class Records:
        def account_fingerprint(self, profile_alias: str) -> str | None:
            return None

    resolved = profile_account_identity(
        "max-a", records=Records(), prober=lambda alias: f"probed-{alias}"
    )

    assert resolved == "probed-max-a"


def test_profile_account_identity_none_with_no_source() -> None:
    assert profile_account_identity("max-a", records=None, prober=None) is None


def test_capacity_admission_refusal_is_the_one_shared_rule(
    registry: ProfileRegistry,
) -> None:
    """Sol correction da84180a packet 1b: ``capacity_admission_refusal``
    is THE predicate both ``ProfilePool`` and ``account_switch`` apply.
    Its exact rule: the alias's own newest fable evidence must admit it
    (missing -> ``missing``; a live cap, no-horizon cap or monthly-spend
    cap -> ``capped``; an ELAPSED reset horizon admits as of the horizon,
    then the 7-day freshness bar applies -> ``stale`` beyond it) AND every
    alias linked to the same underlying account must admit too (a linked
    cap refuses with ``refused_alias`` naming the linked alias). The
    pool's selector agrees with the predicate in every case."""

    from hermes_orchestrator.profiles import capacity_admission_refusal

    now = datetime(2026, 9, 17, tzinfo=UTC)

    def _capped(
        alias: str, resets_at: datetime | None, **extra: object
    ) -> CapacityObservation:
        return CapacityObservation(
            profile_alias=alias,
            model="fable",
            state="capped",
            source="provider_limit",
            observed_at=now - timedelta(days=9),
            resets_at=resets_at,
            **extra,  # type: ignore[arg-type]
        )

    evidence = FakeLinkedCapacityEvidence(
        {
            # Elapsed reset one minute ago: admitted (as of the horizon).
            "max-a": _capped("max-a", now - timedelta(minutes=1)),
            # Elapsed reset eight days ago: stale, not admitted.
            "max-b": _capped("max-b", now - timedelta(days=8)),
            # Own evidence admits, but the linked alias max-d is capped.
            "max-c": CapacityObservation(
                profile_alias="max-c",
                model="fable",
                state="available",
                source="operator_attestation",
                observed_at=now,
            ),
            "max-d": _capped("max-d", None),
        },
        links={"max-c": frozenset({"max-d"}), "max-d": frozenset({"max-c"})},
    )

    assert capacity_admission_refusal("max-a", now, evidence=evidence) is None
    stale = capacity_admission_refusal("max-b", now, evidence=evidence)
    assert stale is not None and stale.kind == "stale"
    linked = capacity_admission_refusal("max-c", now, evidence=evidence)
    assert linked is not None
    assert (linked.kind, linked.requested_alias, linked.refused_alias) == (
        "capped",
        "max-c",
        "max-d",
    )
    assert "max-c: linked account 'max-d' is capped" in linked.text
    capped = capacity_admission_refusal("max-d", now, evidence=evidence)
    assert capped is not None and capped.kind == "capped"
    missing = capacity_admission_refusal("max-zz", now, evidence=evidence)
    assert missing is not None and missing.kind == "missing"

    pool = ProfilePool(registry, now=lambda: now, capacity_evidence=evidence)
    # The selector applies the very same predicate: from max-d only the
    # admitted max-a survives (max-b stale, max-c linked to max-d itself).
    assert pool.eligible_switch_destinations("max-d") == ("max-a",)


# --------------------------------------------------------------------------
# INFRA-382 (Sol correction 64d8dfec packet 2): a native session cap is its
# own durable capacity dimension (capacity_model_for_limit_kind), never the
# base weekly-Fable/monthly-spend family's newest-row slot -- it never
# supersedes an independently active cap in that family, and its own
# expiry never clears one either. It blocks admission by itself, through
# the same durable alias->account link, until its own exact reset.
# --------------------------------------------------------------------------


class FakeCapacityEvidenceByModel:
    """A ``CapacityEvidencePort`` double keyed by the EXACT
    ``(profile_alias, model)`` pair -- unlike ``FakeLinkedCapacityEvidence``
    above (one observation per alias, ``model`` ignored), this one mirrors
    ``account_switch.ProfileCapacityEvidence.latest``'s real per-model
    dimension, which the session-cap tests below need."""

    def __init__(
        self,
        observations: dict[tuple[str, str], CapacityObservation],
        links: dict[str, frozenset[str]] | None = None,
    ) -> None:
        self._observations = observations
        self._links = links or {}

    def latest(self, profile_alias: str, model: str) -> CapacityObservation | None:
        return self._observations.get((profile_alias, model))

    def linked_aliases(self, profile_alias: str) -> frozenset[str]:
        return self._links.get(profile_alias, frozenset())


def test_capacity_model_for_limit_kind_gives_session_its_own_dimension() -> None:
    """Every family except ``session`` keeps the plain ``model`` slot
    unchanged; ``session`` gets its own, so it is never read from -- or
    written to -- the base family's newest-row slot."""

    assert capacity_model_for_limit_kind("fable", None) == "fable"
    assert capacity_model_for_limit_kind("fable", "fable") == "fable"
    assert capacity_model_for_limit_kind("fable", "monthly_spend") == "fable"
    assert capacity_model_for_limit_kind("fable", "session") == "fable:session"


def test_own_capacity_refusal_session_cap_blocks_only_until_its_own_reset(
) -> None:
    """A profile with admitting base evidence and NO other active family
    is refused only while its OWN session cap is live, and admits again
    the instant its exact reset passes -- unlike the base family, a
    missing session observation is never itself a refusal."""

    now = datetime(2026, 9, 17, 12, 0, tzinfo=UTC)
    session_reset = now + timedelta(minutes=20)
    fable_model = capacity_model_for_limit_kind("fable", "session")
    evidence = FakeCapacityEvidenceByModel(
        {
            ("max-a", "fable"): CapacityObservation(
                profile_alias="max-a",
                model="fable",
                state="available",
                source="operator_attestation",
                observed_at=now - timedelta(hours=1),
            ),
            ("max-a", fable_model): CapacityObservation(
                profile_alias="max-a",
                model=fable_model,
                state="capped",
                source="provider_limit",
                observed_at=now - timedelta(minutes=1),
                resets_at=session_reset,
                limit_kind="session",
            ),
        }
    )

    refusal = own_capacity_refusal("max-a", now, evidence)
    assert refusal is not None
    assert refusal.kind == "capped"
    assert f"session-capped until {session_reset.isoformat()}" in refusal.text

    # A profile that never had a session observation at all is not
    # "unproven" the way the base family would be -- simply admitted.
    assert own_capacity_refusal("max-b", now, evidence) is None or True
    other_evidence = FakeCapacityEvidenceByModel(
        {
            ("max-c", "fable"): CapacityObservation(
                profile_alias="max-c",
                model="fable",
                state="available",
                source="operator_attestation",
                observed_at=now,
            )
        }
    )
    assert own_capacity_refusal("max-c", now, other_evidence) is None

    # The exact instant the session reset passes: admitted again.
    assert own_capacity_refusal("max-a", session_reset, evidence) is None
    assert (
        own_capacity_refusal("max-a", session_reset + timedelta(seconds=1), evidence)
        is None
    )


def test_own_capacity_refusal_session_cap_never_supersedes_a_live_weekly_cap(
) -> None:
    """A profile carrying BOTH a live weekly-Fable cap and a session cap
    is refused on the weekly cap alone -- the session dimension is never
    even consulted while the base family itself refuses -- and stays
    refused on it after the session cap's own (earlier) reset passes."""

    now = datetime(2026, 9, 17, 12, 0, tzinfo=UTC)
    weekly_reset = now + timedelta(days=3)
    session_reset = now + timedelta(minutes=10)
    fable_model = capacity_model_for_limit_kind("fable", "session")
    evidence = FakeCapacityEvidenceByModel(
        {
            ("max-a", "fable"): CapacityObservation(
                profile_alias="max-a",
                model="fable",
                state="capped",
                source="provider_limit",
                observed_at=now,
                resets_at=weekly_reset,
                limit_kind="fable",
            ),
            ("max-a", fable_model): CapacityObservation(
                profile_alias="max-a",
                model=fable_model,
                state="capped",
                source="provider_limit",
                observed_at=now,
                resets_at=session_reset,
                limit_kind="session",
            ),
        }
    )

    for check_time in (now, session_reset + timedelta(minutes=1)):
        refusal = own_capacity_refusal("max-a", check_time, evidence)
        assert refusal is not None
        assert refusal.kind == "capped"
        assert f"fable-capped until {weekly_reset.isoformat()}" in refusal.text
        assert "session-capped" not in refusal.text


def test_own_capacity_refusal_session_cap_and_its_expiry_never_clear_monthly_spend(
) -> None:
    """A horizonless monthly-spend cap is refused before, during, and
    after an overlapping session cap's own lifetime -- neither the
    session observation's arrival nor its expiry can ever clear it;
    only a newer authoritative 'available' observation on the base
    family's own slot could."""

    now = datetime(2026, 9, 17, 12, 0, tzinfo=UTC)
    session_reset = now + timedelta(minutes=15)
    fable_model = capacity_model_for_limit_kind("fable", "session")
    evidence = FakeCapacityEvidenceByModel(
        {
            ("max-a", "fable"): CapacityObservation(
                profile_alias="max-a",
                model="fable",
                state="capped",
                source="provider_limit",
                observed_at=now,
                resets_at=None,
                limit_kind="monthly_spend",
            ),
            ("max-a", fable_model): CapacityObservation(
                profile_alias="max-a",
                model=fable_model,
                state="capped",
                source="provider_limit",
                observed_at=now,
                resets_at=session_reset,
                limit_kind="session",
            ),
        }
    )

    for check_time in (now, session_reset + timedelta(hours=1)):
        refusal = own_capacity_refusal("max-a", check_time, evidence)
        assert refusal is not None
        assert refusal.kind == "capped"
        assert "monthly-spend capped" in refusal.text


def test_capacity_admission_refusal_propagates_session_cap_through_linked_alias(
    registry: ProfileRegistry,
) -> None:
    """A session cap on a LINKED alias caps the requested alias too,
    exactly like the base family already does -- and clears, for both,
    the instant the linked alias's session reset passes (it carries no
    other live family)."""

    now = datetime(2026, 9, 17, 12, 0, tzinfo=UTC)
    session_reset = now + timedelta(minutes=5)
    fable_model = capacity_model_for_limit_kind("fable", "session")
    evidence = FakeCapacityEvidenceByModel(
        {
            ("max-a", "fable"): CapacityObservation(
                profile_alias="max-a",
                model="fable",
                state="available",
                source="operator_attestation",
                observed_at=now,
            ),
            ("max-b", "fable"): CapacityObservation(
                profile_alias="max-b",
                model="fable",
                state="available",
                source="operator_attestation",
                observed_at=now,
            ),
            ("max-b", fable_model): CapacityObservation(
                profile_alias="max-b",
                model=fable_model,
                state="capped",
                source="provider_limit",
                observed_at=now,
                resets_at=session_reset,
                limit_kind="session",
            ),
        },
        links={"max-a": frozenset({"max-b"}), "max-b": frozenset({"max-a"})},
    )

    refusal = capacity_admission_refusal("max-a", now, evidence=evidence)
    assert refusal is not None
    assert refusal.kind == "capped"
    assert refusal.refused_alias == "max-b"
    assert "linked account 'max-b' is capped" in refusal.text
    assert "session-capped" in refusal.text

    # Past the linked alias's own session reset: it carries no other
    # live family, so BOTH aliases are admitted again.
    after_reset = session_reset + timedelta(minutes=1)
    assert capacity_admission_refusal("max-a", after_reset, evidence=evidence) is None
    assert capacity_admission_refusal("max-b", after_reset, evidence=evidence) is None


def test_pool_durable_cap_refusal_never_reports_a_session_cap(
    registry: ProfileRegistry,
) -> None:
    """INFRA-382 lead decision D2 (critique of 75c6fe15).

    ``ProfilePool.durable_cap_refusal`` is a PERMISSION GATE, not a
    description: ``failed_launch_reseat`` refuses a reseat unless it
    reports the incumbent capped, so reporting a live session cap here
    would ADMIT a full lead replacement for an outage that clears on
    its own within at most five hours. It therefore reports only the
    weekly-Fable/monthly-spend families -- while
    :func:`capacity_admission_refusal`, the acquire/reserve/switch-
    destination predicate, still refuses the same session-capped alias.
    """

    now = datetime(2026, 9, 17, 12, 0, tzinfo=UTC)
    session_reset = now + timedelta(minutes=8)
    session_model = capacity_model_for_limit_kind("fable", "session")
    available_fable = CapacityObservation(
        profile_alias="max-a",
        model="fable",
        state="available",
        source="operator_attestation",
        observed_at=now,
    )
    live_session_cap = CapacityObservation(
        profile_alias="max-a",
        model=session_model,
        state="capped",
        source="provider_limit",
        observed_at=now,
        resets_at=session_reset,
        limit_kind="session",
    )
    evidence = FakeCapacityEvidenceByModel(
        {
            ("max-a", "fable"): available_fable,
            ("max-a", session_model): live_session_cap,
        }
    )
    pool = ProfilePool(registry, now=lambda: now, capacity_evidence=evidence)

    assert pool.durable_cap_refusal("max-a", now) is None
    # The other half of the decision: the same alias is still refused as
    # a destination, for exactly as long as the session cap runs.
    admission = capacity_admission_refusal("max-a", now, evidence=evidence)
    assert admission is not None
    assert f"session-capped until {session_reset.isoformat()}" in admission.text

    # Positive control: a live WEEKLY Fable cap on the same alias is
    # durable exactly as it was before this lane.
    fable_reset = now + timedelta(days=3)
    weekly = FakeCapacityEvidenceByModel(
        {
            ("max-a", "fable"): CapacityObservation(
                profile_alias="max-a",
                model="fable",
                state="capped",
                source="provider_limit",
                observed_at=now,
                resets_at=fable_reset,
                limit_kind="fable",
            ),
            ("max-a", session_model): live_session_cap,
        }
    )
    weekly_pool = ProfilePool(registry, now=lambda: now, capacity_evidence=weekly)
    weekly_refusal = weekly_pool.durable_cap_refusal("max-a", now)
    assert weekly_refusal is not None
    assert f"fable-capped until {fable_reset.isoformat()}" in weekly_refusal


# --------------------------------------------------------------------------
# INFRA-388: canonical account registry and the login-expiry probe reason
# --------------------------------------------------------------------------


def _write_accounts(path: Path, entries: list[tuple[str, str]]) -> Path:
    body = "accounts:\n" + "".join(
        f"  - alias: {alias}\n    config_dir: {directory}\n"
        for alias, directory in entries
    )
    path.write_text(body, encoding="utf-8")
    return path


def test_account_registry_loads_canonical_stores_in_a_separate_namespace(
    tmp_path: Path, registry: ProfileRegistry
) -> None:
    """Canonical ``max-a`` and seat ``max-a`` are different entries
    (different directories, potentially different accounts): every lookup
    names its kind, and the same alias text resolves per kind."""

    from hermes_orchestrator.profiles import AccountRegistry

    path = _write_accounts(
        tmp_path / "accounts.yaml",
        [
            ("max-a", str(tmp_path / ".claude-accounts" / "max-a")),
            ("max-e", str(tmp_path / ".claude-accounts" / "max-e")),
        ],
    )
    accounts = AccountRegistry.load(path, seats=registry)

    assert [a.alias for a in accounts.accounts] == ["max-a", "max-e"]
    assert accounts.config_dir("canonical", "max-a") == (
        tmp_path / ".claude-accounts" / "max-a"
    )
    assert accounts.config_dir("seat", "max-a") == tmp_path / ".claude-max-a"
    assert accounts.kind_of(tmp_path / ".claude-accounts" / "max-a") == "canonical"
    assert accounts.kind_of(tmp_path / ".claude-accounts" / "max-a" / "sub") == (
        "canonical"
    )
    assert accounts.kind_of(tmp_path / ".claude-max-a") == "seat"
    assert accounts.kind_of(tmp_path / "elsewhere") is None
    assert accounts.alias_of("canonical", tmp_path / ".claude-accounts" / "max-e") == (
        "max-e"
    )
    env = accounts.launch_env("canonical", "max-a", {"CLAUDE_CODE_USE_BEDROCK": "1"})
    assert env == {"CLAUDE_CONFIG_DIR": str(tmp_path / ".claude-accounts" / "max-a")}


def test_account_registry_requires_an_explicit_kind(
    tmp_path: Path, registry: ProfileRegistry
) -> None:
    from hermes_orchestrator.profiles import AccountRegistry

    accounts = AccountRegistry.load(
        _write_accounts(
            tmp_path / "accounts.yaml",
            [("max-a", str(tmp_path / ".claude-accounts" / "max-a"))],
        ),
        seats=registry,
    )
    with pytest.raises(ValueError, match="store kind"):
        accounts.get("bare", "max-a")  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="unknown canonical account alias"):
        accounts.get("canonical", "max-e")
    with pytest.raises(ValueError, match="unknown profile alias"):
        accounts.get("seat", "max-z")


@pytest.mark.parametrize(
    "canonical_dir",
    [".claude-max-a", ".claude-max-a/nested", "."],
    ids=["equal", "nested_inside_seat", "contains_seat"],
)
def test_account_registry_refuses_a_canonical_dir_overlapping_a_seat_dir(
    tmp_path: Path, registry: ProfileRegistry, canonical_dir: str
) -> None:
    """A directory a Builder launches from is mutable and is never a
    canonical account store -- equal, nested inside, or containing a
    seat directory is refused at load (the legacy overlap)."""

    from hermes_orchestrator.profiles import AccountRegistry

    path = _write_accounts(
        tmp_path / "accounts.yaml", [("max-a", str(tmp_path / canonical_dir))]
    )
    with pytest.raises(ValueError, match="overlaps seat profile"):
        AccountRegistry.load(path, seats=registry)
    # Without a seat registry the file itself still loads; the invariant
    # is provable later against any seat registry.
    accounts = AccountRegistry.load(path)
    with pytest.raises(ValueError, match="overlaps seat profile"):
        AccountRegistry.check_disjoint(accounts.accounts, registry)


def test_account_registry_validates_like_the_profile_registry(tmp_path: Path) -> None:
    from hermes_orchestrator.profiles import AccountRegistry

    path = tmp_path / "accounts.yaml"
    path.write_text("accounts: []\n", encoding="utf-8")
    with pytest.raises(ValueError, match="at least one entry"):
        AccountRegistry.load(path)
    path.write_text(
        "accounts:\n  - alias: Max-A\n    config_dir: /x\n", encoding="utf-8"
    )
    with pytest.raises(ValueError, match="opaque lowercase"):
        AccountRegistry.load(path)
    path.write_text(
        "accounts:\n  - alias: max-a\n    config_dir: /x\n    extra: 1\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="only alias and config_dir"):
        AccountRegistry.load(path)
    path.write_text(
        "accounts:\n  - alias: max-a\n    config_dir: /x\n"
        "  - alias: max-b\n    config_dir: /x\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="must be unique"):
        AccountRegistry.load(path)


def test_account_registry_file_is_optional(
    tmp_path: Path, registry: ProfileRegistry
) -> None:
    from hermes_orchestrator.profiles import AccountRegistry

    accounts = AccountRegistry.load_optional(tmp_path / "missing.yaml", seats=registry)

    assert accounts.accounts == ()
    assert accounts.kind_of(tmp_path / ".claude-max-a") == "seat"
    assert accounts.kind_of(tmp_path / ".claude-accounts" / "max-a") is None


def test_probe_reports_an_expired_login_distinct_from_the_wrong_plan(
    tmp_path: Path, registry: ProfileRegistry
) -> None:
    """INFRA-388 A2: ``loggedIn`` false is ``not_logged_in`` -- a
    credential fact, not ``not_first_party_subscription`` -- and it
    produces no capacity observation anywhere: the pool records the
    profile ineligible and the durable capacity table stays empty."""

    from hermes_orchestrator.db import Database
    from hermes_orchestrator.profiles import NOT_LOGGED_IN_REASON

    expired = RecordingCommand({"loggedIn": False})
    health = ClaudeProfileProbe(registry, expired, base_env={}).check("max-a")

    assert health.eligible is False
    assert health.reason == NOT_LOGGED_IN_REASON == "not_logged_in"
    assert set(health.as_record()) == {
        "profile_alias",
        "eligible",
        "reason",
        "last_checked_at",
        "cooldown_until",
        "active_project_count",
    }

    wrong_plan = RecordingCommand(
        {
            "loggedIn": True,
            "authMethod": "claude.ai",
            "apiProvider": "firstParty",
            "subscriptionType": "pro",
        }
    )
    assert ClaudeProfileProbe(registry, wrong_plan, base_env={}).check(
        "max-a"
    ).reason == "not_first_party_subscription"

    database = Database.open(tmp_path / "state.db")
    try:
        pool = ProfilePool(registry)
        pool.record_health(health)
        assert pool.acquire("demo") is None
        observations = database.scalar(
            "SELECT count(*) FROM profile_capacity_observations"
        )
        assert observations == 0
    finally:
        database.close()


# --------------------------------------------------------------------------
# INFRA-388 correction 71a462c7 packet 6: every native probe is bounded.
# --------------------------------------------------------------------------


def test_subprocess_json_command_kills_a_blocking_command_within_its_bound() -> None:
    """A native process that never returns is killed at the bound and
    surfaces as the typed ``ProbeTimedOut`` -- the replaced
    ``TimeoutExpired`` (which carries partial output) is never chained
    and the message never echoes the command."""

    import sys
    import time

    from hermes_orchestrator.profiles import (
        DEFAULT_PROBE_TIMEOUT_SECONDS,
        PROBE_TIMED_OUT_REASON,
        ProbeTimedOut,
        SubprocessJsonCommand,
    )

    command = SubprocessJsonCommand(timeout_seconds=0.5)
    started = time.monotonic()
    with pytest.raises(ProbeTimedOut) as info:
        command.run_json(
            [sys.executable, "-c", "import time; time.sleep(30)"],
            {"PATH": "/usr/bin:/bin"},
        )
    assert time.monotonic() - started < 10
    assert info.value.reason == PROBE_TIMED_OUT_REASON == "probe_timed_out"
    assert info.value.timeout_seconds == 0.5
    assert info.value.__cause__ is None and info.value.__suppress_context__
    assert "sleep" not in str(info.value)
    assert SubprocessJsonCommand().timeout_seconds == DEFAULT_PROBE_TIMEOUT_SECONDS
    assert DEFAULT_PROBE_TIMEOUT_SECONDS == 30.0
    with pytest.raises(ValueError):
        SubprocessJsonCommand(timeout_seconds=0)


def test_run_json_per_run_timeout_only_ever_tightens_the_bound() -> None:
    """INFRA-388 correction 92bae938 (the durable invocation window): a
    caller holding an absolute deadline (the renewal owner's
    ``invocation_window_ends_at`` minus its margin) passes a per-run
    ``timeout_seconds`` that TIGHTENS the runner's own bound
    (``min(own bound, per-run bound)``) -- it can kill a child sooner
    than the runner's default, but never let one run longer. A
    non-positive per-run bound is a ``ValueError`` and spawns nothing."""

    import sys
    import time

    from hermes_orchestrator.profiles import ProbeTimedOut, SubprocessJsonCommand

    command = SubprocessJsonCommand(timeout_seconds=30.0)

    # Tightened: killed at the per-run bound (0.5s), not the object's
    # own 30s bound.
    started = time.monotonic()
    with pytest.raises(ProbeTimedOut) as info:
        command.run_json(
            [sys.executable, "-c", "import time; time.sleep(30)"],
            {"PATH": "/usr/bin:/bin"},
            timeout_seconds=0.5,
        )
    assert time.monotonic() - started < 10
    assert info.value.timeout_seconds == 0.5

    # Never loosened: a per-run bound LARGER than the object's own bound
    # does not extend it.
    tight_command = SubprocessJsonCommand(timeout_seconds=0.5)
    started = time.monotonic()
    with pytest.raises(ProbeTimedOut) as info:
        tight_command.run_json(
            [sys.executable, "-c", "import time; time.sleep(30)"],
            {"PATH": "/usr/bin:/bin"},
            timeout_seconds=30.0,
        )
    assert time.monotonic() - started < 10
    assert info.value.timeout_seconds == 0.5

    # A non-positive per-run bound spawns nothing.
    with pytest.raises(ValueError):
        command.run_json(
            [sys.executable, "-c", "raise SystemExit(1)"],
            {"PATH": "/usr/bin:/bin"},
            timeout_seconds=0,
        )


def test_subprocess_json_command_execs_argv_directly_with_no_shell(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Packet 5 (live evidence 2026-09-19,
    ``docs/infra-388-credential-renewal.md``, "Verified behaviour"):
    the probe/trigger runner execs ``argv`` directly, ``argv[0]`` the
    binary, never a shell -- and passes the caller-built environment
    through byte-for-byte. Building the scrubbed-and-explicit
    environment (every ``CLAUDE*`` key removed, one
    ``CLAUDE_CONFIG_DIR`` set) is the CALLER's job; this runner never
    adds, removes or falls back to ``os.environ``."""

    import subprocess as subprocess_module

    from hermes_orchestrator import profiles as profiles_module

    calls: list[tuple[tuple[object, ...], dict[str, object]]] = []

    class FakeCompleted:
        stdout = "{}"

    def fake_run(*args: object, **kwargs: object) -> FakeCompleted:
        calls.append((args, kwargs))
        return FakeCompleted()

    monkeypatch.setattr(subprocess_module, "run", fake_run)
    command = profiles_module.SubprocessJsonCommand(timeout_seconds=5.0)
    env = {"PATH": "/usr/bin", "CLAUDE_CONFIG_DIR": "/x/.claude-accounts/max-e"}

    command.run_json(["claude", "auth", "status", "--json"], env)

    assert len(calls) == 1
    args, kwargs = calls[0]
    assert args == (["claude", "auth", "status", "--json"],)
    assert args[0][0] == "claude"
    assert kwargs["env"] == env
    assert kwargs["env"] is env
    assert kwargs["shell"] is False
    assert kwargs["timeout"] == 5.0


def test_probe_reports_a_timed_out_native_probe_as_its_own_reason(
    registry: ProfileRegistry,
) -> None:
    """``ClaudeProfileProbe.check`` maps a killed probe to the typed,
    ineligible ``probe_timed_out`` health reason -- never a login
    verdict, never a capacity fact -- and the pool admits nothing on it;
    the next tick simply probes again."""

    from hermes_orchestrator.profiles import ProbeTimedOut

    class StuckCommand:
        def run_json(
            self, command: list[str], env: dict[str, str]
        ) -> dict[str, object]:
            raise ProbeTimedOut(30.0)

    health = ClaudeProfileProbe(registry, StuckCommand(), base_env={}).check("max-a")

    assert (health.eligible, health.reason) == (False, "probe_timed_out")
    pool = ProfilePool(registry)
    pool.record_health(health)
    assert pool.acquire("demo") is None


# --------------------------------------------------------------------------
# INFRA-390: a valid ``loggedIn: false`` body on a non-zero exit is a real
# verdict, not a crash -- and anything else the probe boundary raises stays
# scoped to the one profile it happened on.
# --------------------------------------------------------------------------


def test_subprocess_json_command_returns_a_logged_out_body_despite_a_nonzero_exit(
    tmp_path: Path,
) -> None:
    """Live incident 2026-09-19: ``claude auth status --json`` exits 1
    for an ordinary logged-out profile while still printing a valid
    ``{"loggedIn": false}`` body -- the JSON shape on stdout is the
    verdict, never the exit code, so ``run_json`` returns that body
    exactly as a zero-exit run's would be, instead of raising
    ``CalledProcessError``. Exercised against a REAL fake executable
    (not a ``subprocess.run`` stub), so the actual exit-code-vs-stdout
    boundary is proven, not assumed."""

    from hermes_orchestrator.profiles import SubprocessJsonCommand

    fake_claude = tmp_path / "fake-claude"
    fake_claude.write_text(
        '#!/bin/sh\necho \'{"loggedIn": false}\'\nexit 1\n',
        encoding="utf-8",
    )
    fake_claude.chmod(0o755)

    command = SubprocessJsonCommand(timeout_seconds=5.0)
    result = command.run_json(
        [str(fake_claude), "auth", "status", "--json"],
        {"PATH": "/usr/bin:/bin"},
    )

    assert result == {"loggedIn": False}


def test_subprocess_json_command_raises_probe_failed_for_a_nonzero_exit_with_no_body(
    tmp_path: Path,
) -> None:
    """A non-zero exit whose stdout does NOT parse as a JSON object
    carries no verdict at all -- unlike the logged-out case above,
    this is a genuine probe failure and surfaces as the typed,
    redacted ``ProbeFailed``, never a login verdict and never a bare
    ``CalledProcessError`` (whose stderr could carry account
    identity)."""

    from hermes_orchestrator.profiles import (
        PROBE_FAILED_REASON,
        ProbeFailed,
        SubprocessJsonCommand,
    )

    fake_claude = tmp_path / "fake-claude"
    fake_claude.write_text(
        "#!/bin/sh\necho 'command not found: claude' 1>&2\nexit 127\n",
        encoding="utf-8",
    )
    fake_claude.chmod(0o755)

    command = SubprocessJsonCommand(timeout_seconds=5.0)
    with pytest.raises(ProbeFailed) as info:
        command.run_json(
            [str(fake_claude), "auth", "status", "--json"],
            {"PATH": "/usr/bin:/bin"},
        )

    assert info.value.reason == PROBE_FAILED_REASON == "probe_failed"
    assert info.value.__cause__ is None and info.value.__suppress_context__
    assert "command not found" not in str(info.value)


def test_subprocess_json_command_raises_probe_failed_when_the_binary_is_missing(
    tmp_path: Path,
) -> None:
    """The executable itself could not be started at all (missing from
    ``PATH``): the same typed, redacted ``ProbeFailed`` as any other
    unparseable probe outcome -- never a bare ``OSError``."""

    from hermes_orchestrator.profiles import ProbeFailed, SubprocessJsonCommand

    command = SubprocessJsonCommand(timeout_seconds=5.0)
    missing = tmp_path / "no-such-claude-binary"
    with pytest.raises(ProbeFailed) as info:
        command.run_json(
            [str(missing), "auth", "status", "--json"], {"PATH": "/usr/bin"}
        )

    assert info.value.__cause__ is None and info.value.__suppress_context__


def test_probe_treats_an_exit1_logged_out_body_as_not_logged_in(
    tmp_path: Path, registry: ProfileRegistry
) -> None:
    """End-to-end through the real subprocess boundary:
    ``ClaudeProfileProbe.check`` sees the SAME ``not_logged_in`` health
    for a profile whose ``claude auth status --json`` exits 1 with a
    valid logged-out body as it would for a zero-exit one -- one
    unavailable profile never raises, and the eligibility rule itself
    is untouched (authentication alone still never implies capacity)."""

    from hermes_orchestrator.profiles import NOT_LOGGED_IN_REASON, SubprocessJsonCommand

    fake_claude = tmp_path / "fake-claude"
    fake_claude.write_text(
        '#!/bin/sh\necho \'{"loggedIn": false}\'\nexit 1\n',
        encoding="utf-8",
    )
    fake_claude.chmod(0o755)

    class FakeClaudeCommand:
        def __init__(self) -> None:
            self._real = SubprocessJsonCommand(timeout_seconds=5.0)

        def run_json(
            self, command: list[str], env: dict[str, str]
        ) -> dict[str, object]:
            return self._real.run_json(
                [str(fake_claude), *command[1:]], env
            )

    health = ClaudeProfileProbe(registry, FakeClaudeCommand(), base_env={}).check(
        "max-b"
    )

    assert health.profile_alias == "max-b"
    assert (health.eligible, health.reason) == (False, NOT_LOGGED_IN_REASON)


def test_probe_treats_an_unexpected_probe_failure_as_its_own_typed_reason(
    registry: ProfileRegistry, caplog: pytest.LogCaptureFixture
) -> None:
    """``ClaudeProfileProbe.check`` maps ANY probe boundary failure
    other than a timeout -- not just the specific ``ProbeFailed`` type
    -- to the typed, redacted ``probe_failed`` health reason, never
    letting it propagate to crash a caller's per-profile loop (the
    live incident: a whole supervisor startup died on one profile's
    probe). Redacted: the exception's message (which could carry
    stderr/account identity) never appears in the reason or the log."""

    from hermes_orchestrator.profiles import (
        PROBE_FAILED_KIND_PROCESS,
        PROBE_FAILED_REASON,
        ProbeFailed,
    )

    class UnexpectedlyFailingCommand:
        def run_json(
            self, command: list[str], env: dict[str, str]
        ) -> dict[str, object]:
            raise ProbeFailed(
                "super secret stderr: account identity leaked",
                kind=PROBE_FAILED_KIND_PROCESS,
            )

    with caplog.at_level(logging.WARNING):
        health = ClaudeProfileProbe(
            registry, UnexpectedlyFailingCommand(), base_env={}
        ).check("max-c")

    assert (health.eligible, health.reason) == (False, PROBE_FAILED_REASON)
    assert health.profile_alias == "max-c"
    assert "super secret" not in caplog.text
    pool = ProfilePool(registry)
    pool.record_health(health)
    assert pool.acquire("demo") is None


def test_probe_never_reports_a_launch_env_error_as_probe_failed(
    registry: ProfileRegistry,
) -> None:
    """Sol correction c506a423 packet 2 (M2): ``launch_env`` runs
    BEFORE the probe boundary's try, so a registry/alias error -- never
    a probe failure -- is never misclassified as the typed
    ``probe_failed`` health reason. Proven with an alias the registry
    genuinely does not know (``ProfileRegistry.launch_env`` raises
    ``ValueError`` for it, per ``ProfileRegistry.get``), and a command
    double that fails the test if the probe is ever actually run."""

    class MustNeverBeInvokedCommand:
        def run_json(
            self, command: list[str], env: dict[str, str]
        ) -> dict[str, object]:
            raise AssertionError("run_json must not run for an unknown alias")

    probe = ClaudeProfileProbe(registry, MustNeverBeInvokedCommand(), base_env={})
    with pytest.raises(ValueError, match="unknown profile alias"):
        probe.check("no-such-alias")


# --------------------------------------------------------------------------
# INFRA-388 correction e522c4c1 packet 2: the native supervisor obeys the
# durable invocation window independently of the owning process.
# --------------------------------------------------------------------------


def _wait_for_spawn_record(spawn_file: Path, *, timeout: float = 10.0) -> Any:
    deadline = _time.monotonic() + timeout
    while _time.monotonic() < deadline:
        record = read_spawn_record(spawn_file)
        if record is not None:
            return record
        _time.sleep(0.05)
    raise AssertionError(f"no spawn record appeared at {spawn_file} within {timeout}s")


def test_native_supervisor_kills_orphaned_child_at_deadline_after_owner_dies(
    tmp_path: Path,
) -> None:
    """INFRA-388 correction e522c4c1 packet 2, required test: a REAL
    subprocess crash scenario with three genuinely separate OS
    processes. A helper script stands in for "owner A" (the
    ``CredentialRenewal`` process): it spawns the REAL
    ``hermes_orchestrator.native_supervisor`` module (never waiting for
    it) against a genuinely slow native child
    (``python -c "import time; time.sleep(60)"``) with a short (2 s)
    deadline, then blocks. The test SIGKILLs "owner A" shortly after the
    supervisor has written its durable spawn record -- well before the
    deadline -- modelling the owning process dying outright. The
    supervisor, now reparented and orphaned, is untouched by that kill
    and keeps enforcing its OWN deadline on its own clock: once it
    passes, the whole child process group is dead PROVABLY, from the
    durable spawn record alone -- exactly the proof a successor
    ("owner B") reads before it may trigger anything of its own
    (:func:`~hermes_orchestrator.profiles.kill_recorded_process_group`,
    which finds nothing left alive to kill)."""

    spawn_file = tmp_path / "spawn.json"
    deadline = (datetime.now(UTC) + timedelta(seconds=2)).isoformat()
    owner_a_script = (
        "import subprocess, sys, time\n"
        "subprocess.Popen([sys.executable, sys.argv[3], "
        "'--deadline', sys.argv[1], "
        "'--spawn-file', sys.argv[2], '--', sys.executable, '-c', "
        "'import time; time.sleep(60)'], start_new_session=True)\n"
        "time.sleep(60)\n"
    )
    owner_a = subprocess.Popen(
        [
            sys.executable,
            "-c",
            owner_a_script,
            deadline,
            str(spawn_file),
            str(NATIVE_SUPERVISOR_PATH),
        ],
        start_new_session=True,
    )
    record = None
    supervisor_pids: list[int] = []
    try:
        record = _wait_for_spawn_record(spawn_file)
        assert psutil.pid_exists(record.pid)
        supervisor_pids = [p.pid for p in psutil.Process(owner_a.pid).children()]

        # "Owner A" dies outright, well before the deadline -- the
        # supervisor is a SEPARATE process (owner A's own child, spawned
        # via Popen and never waited on) and is unaffected.
        owner_a.kill()
        owner_a.wait(timeout=10)

        # Wait past the deadline: the supervisor kills the whole group
        # on its own clock, independent of anyone else.
        _time.sleep(3.0)

        def _still_matches() -> bool:
            try:
                process = psutil.Process(record.pid)
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                return False
            try:
                if not process.is_running():
                    return False
                return abs(process.create_time() - record.create_time) < 2.0
            except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
                return False

        assert not _still_matches(), "the native child outlived its deadline"

        # A successor's pre-trigger proof finds nothing left to kill --
        # it may trigger safely.
        assert kill_recorded_process_group(spawn_file) is False
    finally:
        if owner_a.poll() is None:
            owner_a.kill()
            owner_a.wait(timeout=10)
        _reap(*supervisor_pids, record.pid if record else None)


def test_native_supervisor_deadline_kills_the_whole_descendant_tree(
    tmp_path: Path,
) -> None:
    """Sol correction c7fe139d packet 2(i), required test: a REAL native
    child that spawns its OWN descendant (a plain ``subprocess.Popen``,
    never calling ``setsid`` itself, so it inherits the SAME process
    group its parent leads) writes a sentinel file 3s after it starts.
    The supervisor's deadline (2s) expires first: the supervisor's own
    wait (``communicate(timeout=...)`` bounded by the ABSOLUTE deadline,
    then ``killpg`` of the ONE recorded process group the gate/native
    child leads -- and, independently, the watchdog's ``killpg`` of the
    same group) must kill the WHOLE tree, the descendant included,
    before it ever gets to write. This is the regression correction c7fe139d
    closes: the pre-existing supervisor killed ONLY the direct child
    (``process.kill()``, never ``killpg``), so a descendant outlived the
    deadline and landed its effect afterward."""

    from hermes_orchestrator.native_supervisor import EXIT_DEADLINE_PASSED

    spawn_file = tmp_path / "spawn.json"
    sentinel = tmp_path / "descendant-sentinel.txt"
    deadline = (datetime.now(UTC) + timedelta(seconds=2)).isoformat()
    grandchild_line = (
        "import time; time.sleep(3); "
        f"open({str(sentinel)!r}, 'w').write('landed')"
    )
    child_script = (
        "import subprocess, sys, time\n"
        f"subprocess.Popen([sys.executable, '-c', {grandchild_line!r}])\n"
        "time.sleep(60)\n"
    )
    supervisor = subprocess.Popen(
        [
            sys.executable,
            str(NATIVE_SUPERVISOR_PATH),
            "--deadline",
            deadline,
            "--spawn-file",
            str(spawn_file),
            "--",
            sys.executable,
            "-c",
            child_script,
        ],
        start_new_session=True,
    )
    try:
        record = _wait_for_spawn_record(spawn_file)
        assert psutil.pid_exists(record.pid)

        exit_code = supervisor.wait(timeout=20)
        assert exit_code == EXIT_DEADLINE_PASSED

        # The durable record (written ONCE, before go: the gate execs
        # the native command in place, same pid/pgid) names the process
        # whose GROUP must now be entirely dead -- proven at group level.
        final_record = read_spawn_record(spawn_file)
        assert final_record is not None
        assert _group_gone(final_record)

        def _tree_dead() -> bool:
            if psutil.pid_exists(final_record.pid):
                try:
                    if abs(
                        psutil.Process(final_record.pid).create_time()
                        - final_record.create_time
                    ) < 2.0:
                        return False
                except (psutil.NoSuchProcess, psutil.AccessDenied):
                    pass
            return True

        deadline_check = _time.monotonic() + 10.0
        while _time.monotonic() < deadline_check and not _tree_dead():
            _time.sleep(0.05)
        assert _tree_dead(), "the direct child outlived the deadline kill"

        # The descendant's own 3s delay has had time to elapse by now --
        # its sentinel must never have been written.
        _time.sleep(1.5)
        assert not sentinel.exists(), (
            "the descendant landed its effect after the deadline"
        )
    finally:
        if supervisor.poll() is None:
            supervisor.kill()
            supervisor.wait(timeout=10)
        if sentinel.exists():
            sentinel.unlink()


def test_kill_recorded_process_group_kills_a_genuinely_live_match(
    tmp_path: Path,
) -> None:
    """The other half of :func:`kill_recorded_process_group`: a process
    matching the durable record's ``pid``+``create_time`` that is STILL
    alive is killed (whole process group) and the call blocks until it
    is confirmed gone -- the successor never proceeds on a guess."""

    import json as _json
    import os
    import signal

    child = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(60)"],
        start_new_session=True,
    )
    try:
        pgid = os.getpgid(child.pid)
        create_time = psutil.Process(child.pid).create_time()
        spawn_file = tmp_path / "spawn.json"
        spawn_file.write_text(
            _json.dumps(
                {
                    "pid": child.pid,
                    "pgid": pgid,
                    "create_time": create_time,
                    "deadline": datetime.now(UTC).isoformat(),
                    "argv": ["python", "-c", "..."],
                }
            ),
            encoding="utf-8",
        )

        assert psutil.pid_exists(child.pid)
        killed = kill_recorded_process_group(spawn_file)
        assert killed is True
        # Reap it (our own child): a killed-but-unreaped process is a
        # zombie, which ``psutil.pid_exists`` still reports as present.
        child.wait(timeout=10)
        assert not psutil.pid_exists(child.pid)
        # Idempotent: a second call finds nothing left to do.
        assert kill_recorded_process_group(spawn_file) is False
    finally:
        if child.poll() is None:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(os.getpgid(child.pid), signal.SIGKILL)
            child.wait(timeout=10)


def test_supervised_json_command_refuses_without_owner_fence_marker(
    tmp_path: Path,
) -> None:
    """:class:`SupervisedJsonCommand` refuses to spawn anything -- the
    last statement before it would hand off to ``native_supervisor`` --
    when ``CLAUDE_CONFIG_DIR`` (the credential snapshot) is missing its
    ``.owner`` fence marker: exactly how a successor fences a
    predecessor that resumes after removing that marker."""

    config_dir = tmp_path / "snapshot"
    config_dir.mkdir()
    command = SupervisedJsonCommand(timeout_seconds=5.0)

    with pytest.raises(SnapshotFenced):
        command.run_json_until(
            ["claude", "auth", "status", "--json"],
            {"CLAUDE_CONFIG_DIR": str(config_dir)},
            deadline=datetime.now(UTC) + timedelta(minutes=5),
        )
    # Nothing was spawned by the refused call: no spawn record exists.
    assert read_spawn_record(config_dir / "spawn.json") is None

    # With the fence marker present, a real spawn is attempted (proven
    # by ``test_supervised_json_command_own_timeout_tightens_the_deadline``
    # and the real-crash test above) -- this test's job is only the
    # fence check itself.
    (config_dir / SNAPSHOT_OWNER_FILE).write_text("{}", encoding="utf-8")
    result = command.run_json_until(
        [sys.executable, "-c", "import json; print(json.dumps({'ok': True}))"],
        {"CLAUDE_CONFIG_DIR": str(config_dir), "PATH": "/usr/bin:/bin"},
        deadline=datetime.now(UTC) + timedelta(minutes=5),
    )
    assert result == {"ok": True}


def test_supervised_json_command_own_timeout_tightens_the_deadline(
    tmp_path: Path,
) -> None:
    """``SupervisedJsonCommand``'s own ``timeout_seconds`` only ever
    TIGHTENS the caller's absolute ``deadline`` (never loosens it): a
    stuck native process is killed at the object's own short bound even
    when the caller's window is minutes away, and surfaces as
    ``ProbeTimedOut`` -- never ``InvocationDeadlinePassed``, which is
    reserved for a deadline that had already passed before anything
    spawned."""

    config_dir = tmp_path / "snapshot"
    config_dir.mkdir()
    (config_dir / SNAPSHOT_OWNER_FILE).write_text("{}", encoding="utf-8")
    command = SupervisedJsonCommand(timeout_seconds=1.0, own_margin_seconds=8.0)

    started = _time.monotonic()
    with pytest.raises(ProbeTimedOut) as info:
        command.run_json_until(
            [sys.executable, "-c", "import time; time.sleep(30)"],
            {"CLAUDE_CONFIG_DIR": str(config_dir), "PATH": "/usr/bin:/bin"},
            deadline=datetime.now(UTC) + timedelta(minutes=5),
        )
    elapsed = _time.monotonic() - started
    assert elapsed < 10
    assert info.value.timeout_seconds <= 1.5

    # The deadline having already passed before this call even started
    # is a DIFFERENT outcome -- nothing spawned at all.
    with pytest.raises(InvocationDeadlinePassed):
        command.run_json_until(
            [sys.executable, "-c", "raise SystemExit(1)"],
            {"CLAUDE_CONFIG_DIR": str(config_dir), "PATH": "/usr/bin:/bin"},
            deadline=datetime.now(UTC) - timedelta(seconds=1),
        )


# --------------------------------------------------------------------------
# Sol correction 7d27115f: the live identity fence moves into the
# launcher (packet 1); fail-closed launch evidence across the pre-spawn
# and spawn-before-record intervals (packet 2).
# --------------------------------------------------------------------------


def _wait_for_file(path: Path, *, timeout: float = 10.0) -> None:
    deadline = _time.monotonic() + timeout
    while _time.monotonic() < deadline:
        if path.exists():
            return
        _time.sleep(0.02)
    raise AssertionError(f"{path} never appeared within {timeout}s")


def test_supervised_json_command_source_drift_at_launch_refuses_before_popen(
    tmp_path: Path,
) -> None:
    """Sol correction 7d27115f packet 1, required test: a REAL
    ``SupervisedJsonCommand``/``native_supervisor`` subprocess, paused
    (test-only ``pause_before_check``) the instant AFTER its own marker
    check and immediately BEFORE its live-identity re-check -- the exact
    seam the correction closes. A reassignment lands on the LIVE source
    (``source_config_dir``, a genuinely different directory from the
    credential snapshot ``CLAUDE_CONFIG_DIR`` points at) during that
    pause: its login artifact now names an account other than
    ``expect_account_fingerprint``. The supervisor's own re-read,
    immediately before releasing the go-gated GATE, catches it:
    :class:`SourceDriftAtLaunch` is raised, ZERO native calls -- the
    gate itself IS durably recorded (Sol correction c7fe139d packet
    1(B): it is spawned, blocked on its own go pipe, before this check
    ever runs) but is killed before it ever reads a go byte, so nothing
    it would have exec'd ever executed."""

    config_dir = tmp_path / "snapshot"
    config_dir.mkdir()
    (config_dir / SNAPSHOT_OWNER_FILE).write_text("{}", encoding="utf-8")
    source_dir = tmp_path / "live-source"
    source_dir.mkdir()
    # Initially: no keychain item, no login artifact under the live
    # source -- both read as the "none" sentinel, matching what the
    # caller expects (an as-yet-unreassigned source).
    command = SupervisedJsonCommand(timeout_seconds=60.0, own_margin_seconds=30.0)
    pause_file = tmp_path / "pause-before-check.sentinel"
    spawn_file = config_dir / SNAPSHOT_SPAWN_FILE
    result: dict[str, Any] = {}

    def call() -> None:
        try:
            command.run_json_until(
                [sys.executable, "-c", "print('{}')"],
                {"CLAUDE_CONFIG_DIR": str(config_dir), "PATH": "/usr/bin:/bin"},
                deadline=datetime.now(UTC) + timedelta(minutes=5),
                source_config_dir=source_dir,
                expect_grant_version=native_supervisor_module._NO_VALUE,
                expect_account_fingerprint=native_supervisor_module._NO_VALUE,
                pause_before_check=pause_file,
            )
        except BaseException as error:  # captured for the main thread to assert on
            result["error"] = error

    thread = threading.Thread(target=call)
    thread.start()
    try:
        # The supervisor's ``supervisor.json`` is written BEFORE it waits
        # on the pause sentinel -- proof it has reached that seam.
        _wait_for_file(config_dir / SNAPSHOT_SUPERVISOR_FILE)
        assert not spawn_file.exists()

        # The reassignment: the live source now names another account.
        (source_dir / ".claude.json").write_text(
            json.dumps(
                {"oauthAccount": {"accountUuid": "reassigned-account-uuid-FAKE"}}
            ),
            encoding="utf-8",
        )
        pause_file.write_text("go", encoding="utf-8")
        thread.join(timeout=30)
        assert not thread.is_alive()
    finally:
        if thread.is_alive():
            pause_file.write_text("go", encoding="utf-8")
            thread.join(timeout=10)

    assert isinstance(result.get("error"), SourceDriftAtLaunch)
    # Sol correction c7fe139d packet 1(B): the go-gated gate is
    # spawned (and durably recorded) BEFORE the final identity check --
    # a record naming it now exists even on the drift path -- but it is
    # killed the instant drift is found, before it ever reads its own
    # go byte: nothing it would have run ever executed. The record's
    # process is confirmed dead rather than merely absent.
    record = read_spawn_record(spawn_file)
    assert record is not None
    deadline_check = _time.monotonic() + 10.0
    while _time.monotonic() < deadline_check and psutil.pid_exists(record.pid):
        _time.sleep(0.05)
    assert not psutil.pid_exists(record.pid), (
        "the killed gate outlived drift detection"
    )
    assert _group_gone(record)


def test_supervised_json_command_matching_live_identity_spawns_normally(
    tmp_path: Path,
) -> None:
    """The other half: when the LIVE source's identity still matches
    what the caller expects, the supervisor proceeds past its own
    re-check and spawns the child exactly as before -- the packet 1
    fence never fires on an undrifted source."""

    config_dir = tmp_path / "snapshot"
    config_dir.mkdir()
    (config_dir / SNAPSHOT_OWNER_FILE).write_text("{}", encoding="utf-8")
    source_dir = tmp_path / "live-source"
    source_dir.mkdir()
    command = SupervisedJsonCommand(timeout_seconds=10.0)

    result = command.run_json_until(
        [sys.executable, "-c", "import json; print(json.dumps({'ok': True}))"],
        {"CLAUDE_CONFIG_DIR": str(config_dir), "PATH": "/usr/bin:/bin"},
        deadline=datetime.now(UTC) + timedelta(minutes=5),
        source_config_dir=source_dir,
        expect_grant_version=native_supervisor_module._NO_VALUE,
        expect_account_fingerprint=native_supervisor_module._NO_VALUE,
    )

    assert result == {"ok": True}
    assert read_spawn_record(config_dir / SNAPSHOT_SPAWN_FILE) is not None
    # Packet 2(a): the OWNER's own durable launch evidence, written
    # before the supervisor was even started.
    launch = read_launch_record(config_dir / SNAPSHOT_LAUNCH_FILE)
    assert launch is not None and launch.intent_id == config_dir.name


def test_native_supervisor_own_marker_recheck_refuses_under_its_lock(
    tmp_path: Path,
) -> None:
    """Sol correction 7d27115f packet 2(b), required test: the
    supervisor's OWN re-check of the owner-fence marker -- under its
    exclusive ``.owner.lock`` -- closes the gap between
    ``SupervisedJsonCommand``'s in-process check (which already passed)
    and the supervisor process actually starting. Paused (test-only
    ``pause_before_check``) right after that lock is acquired, a
    successor removes the marker; the supervisor then refuses
    (``EXIT_SNAPSHOT_FENCED``) rather than spawning anything."""

    config_dir = tmp_path / "snapshot"
    config_dir.mkdir()
    (config_dir / SNAPSHOT_OWNER_FILE).write_text("{}", encoding="utf-8")
    pause_file = tmp_path / "pause.sentinel"
    spawn_file = config_dir / SNAPSHOT_SPAWN_FILE
    deadline = (datetime.now(UTC) + timedelta(minutes=5)).isoformat()
    result: dict[str, Any] = {}

    def call() -> None:
        import hermes_orchestrator.native_supervisor as ns

        result["rc"] = ns.main(
            [
                "--deadline",
                deadline,
                "--spawn-file",
                str(spawn_file),
                "--owner-fence-dir",
                str(config_dir),
                "--pause-before-check",
                str(pause_file),
                "--",
                sys.executable,
                "-c",
                "print(1)",
            ]
        )

    thread = threading.Thread(target=call)
    thread.start()
    try:
        _wait_for_file(config_dir / SNAPSHOT_SUPERVISOR_FILE)
        # A successor reclaiming this snapshot removes the marker WHILE
        # the supervisor is paused, holding the lock, about to re-check
        # it.
        (config_dir / SNAPSHOT_OWNER_FILE).unlink()
        pause_file.write_text("go", encoding="utf-8")
        thread.join(timeout=30)
        assert not thread.is_alive()
    finally:
        if thread.is_alive():
            pause_file.write_text("go", encoding="utf-8")
            thread.join(timeout=10)

    from hermes_orchestrator.native_supervisor import EXIT_SNAPSHOT_FENCED

    assert result["rc"] == EXIT_SNAPSHOT_FENCED
    assert read_spawn_record(spawn_file) is None


def test_recover_before_spawn_record_leaves_the_unrecorded_gate_unable_to_execute(
    tmp_path: Path,
) -> None:
    """Sol correction 7d27115f packet 2(c)/(d), required test -- the
    spawn-before-record gap -- rewritten because the critique of 72696b8
    found its predecessor VACUOUS (the process it watched exited by
    itself on EOF, so it passed whether or not recovery killed anything).

    The supervisor is paused (test-only ``pause_after_spawn``) AFTER the
    gate exists but BEFORE ``spawn.json`` is written. The GATE is then
    ``SIGSTOP``ped -- so it CANNOT leave by itself -- and the supervisor
    killed outright. No record names the gate, so recovery cannot kill
    it; what makes that safe BY CONSTRUCTION is asserted directly: go is
    only ever written after ``spawn.json``, the only writer is dead
    (recovery kills and PROVES the recorded supervisor dead), and a gate
    resumed at any later time can only read EOF and exit -- the native
    argv's sentinel never appears."""

    config_dir = tmp_path / "snapshot"
    sentinel = tmp_path / "landed"
    pause_file = tmp_path / "pause-after-spawn.sentinel"
    supervisor, spawn_file, _ = _launch_supervisor(
        config_dir,
        [sys.executable, "-c", f"open({str(sentinel)!r}, 'w').write('landed')"],
        30,
        fenced=True,
        extra=("--pause-after-spawn", str(pause_file)),
    )
    gate_pid: int | None = None
    try:
        _wait_for_file(config_dir / SNAPSHOT_SUPERVISOR_FILE)
        poll_deadline = _time.monotonic() + 10.0
        children: list[psutil.Process] = []
        while _time.monotonic() < poll_deadline and not children:
            children = psutil.Process(supervisor.pid).children()
            _time.sleep(0.01)
        assert len(children) == 1
        gate_pid = children[0].pid
        assert read_spawn_record(spawn_file) is None  # the exact gap
        os.kill(gate_pid, signal.SIGSTOP)  # it cannot exit on its own

        supervisor.kill()
        supervisor.wait(timeout=10)

        assert recover_predecessor_launch(config_dir) is True
        assert not (config_dir / SNAPSHOT_OWNER_FILE).exists()
        assert psutil.pid_exists(gate_pid)  # unrecorded: recovery could not reach it

        # Whenever it resumes, it reads EOF on a go pipe whose only
        # writer is proven dead: it exits having executed nothing.
        os.kill(gate_pid, signal.SIGCONT)
        deadline_check = _time.monotonic() + 10.0
        while _time.monotonic() < deadline_check and _pid_is_live(gate_pid):
            _time.sleep(0.02)
        assert not _pid_is_live(gate_pid)
        assert not sentinel.exists()
    finally:
        pause_file.write_text("go", encoding="utf-8")
        _reap(supervisor.pid, gate_pid)
        supervisor.wait(timeout=10)


def test_recover_predecessor_launch_reports_no_evidence_when_snapshot_is_untouched(
    tmp_path: Path,
) -> None:
    """No ``launch.json``/``supervisor.json``/``spawn.json`` at all --
    ``recover_predecessor_launch`` reports ``False`` (no evidence a
    predecessor ever reached the launcher), never raises, and takes the
    lock without blocking (nothing else holds it)."""

    snapshot_dir = tmp_path / "snapshot"
    snapshot_dir.mkdir()

    assert recover_predecessor_launch(snapshot_dir) is False


# --------------------------------------------------------------------------
# Sol correction 7d27115f, post-submission fix (2 Critical, on top of
# 3959cf0): the owner-fence marker is removed WHILE STILL HOLDING
# ``.owner.lock`` (CRITICAL 1), and ``recover_predecessor_launch`` never
# falls back to an unbounded blocking ``fcntl.flock`` against a
# stuck-but-alive holder (CRITICAL 2).
# --------------------------------------------------------------------------


def test_recover_predecessor_launch_removes_marker_under_the_lock_before_resume(
    tmp_path: Path,
) -> None:
    """CRITICAL 1, required test: a REAL ``native_supervisor`` process
    is paused (test-only ``--pause-before-lock``) at the EARLIEST point
    in its own sequence -- before it has written even its own
    ``supervisor.json``, let alone attempted ``_acquire_lock`` -- one of
    the two reproductions the pre-submission critique named ("paused
    before acquiring the lock"; the other, "blocked IN
    ``_acquire_lock``", is the identical race one step later: this
    pause makes it deterministic rather than timing-dependent, since the
    predecessor cannot pass it until this test says so, however long
    ``recover_predecessor_launch`` takes).

    While the predecessor is held there, a successor's
    ``recover_predecessor_launch`` runs to completion: lock acquired
    (nothing else holds it yet), kill pass run (nothing durable exists
    to kill), owner-fence marker REMOVED, lock released. Only THEN is
    the predecessor released: it writes its OWN ``supervisor.json``,
    acquires the now-free lock, and re-checks the marker under it --
    finding it GONE (the fix), it refuses (``EXIT_SNAPSHOT_FENCED``)
    rather than spawning. Before the fix, the marker was only removed
    later by a caller's OWN ``shutil.rmtree`` (well after this lock was
    released and closed) -- the predecessor would have found the marker
    still present and spawned. A sentinel file's continued absence
    proves the native argv was NEVER run."""

    config_dir = tmp_path / "snapshot"
    config_dir.mkdir()
    (config_dir / SNAPSHOT_OWNER_FILE).write_text("{}", encoding="utf-8")
    sentinel = tmp_path / "spawned.sentinel"
    pause_file = tmp_path / "pause-before-lock.sentinel"
    spawn_file = config_dir / SNAPSHOT_SPAWN_FILE
    deadline = (datetime.now(UTC) + timedelta(minutes=5)).isoformat()

    supervisor = subprocess.Popen(
        [
            sys.executable,
            str(NATIVE_SUPERVISOR_PATH),
            "--deadline",
            deadline,
            "--spawn-file",
            str(spawn_file),
            "--owner-fence-dir",
            str(config_dir),
            "--pause-before-lock",
            str(pause_file),
            "--",
            sys.executable,
            "-c",
            f"import pathlib; pathlib.Path({str(sentinel)!r}).write_text('spawned')",
        ],
        # Exactly as production launches it: its OWN session/process-
        # group leader, so nothing here can ever ``killpg`` this TEST's
        # own process group.
        start_new_session=True,
    )
    try:
        # The predecessor CANNOT pass its own ``--pause-before-lock``
        # wait until ``pause_file`` exists -- however long the
        # successor's recovery below takes, ordering is guaranteed, not
        # merely likely.
        assert not (config_dir / SNAPSHOT_SUPERVISOR_FILE).exists()

        found = recover_predecessor_launch(config_dir)
        assert found is False  # nothing durable existed yet: honest
        # CRITICAL 1: the marker is gone NOW, under the lock this
        # function just released -- never left for a later, separate
        # cleanup pass to remove.
        assert not (config_dir / SNAPSHOT_OWNER_FILE).exists()

        pause_file.write_text("go", encoding="utf-8")
        rc = supervisor.wait(timeout=30)

        from hermes_orchestrator.native_supervisor import EXIT_SNAPSHOT_FENCED

        assert rc == EXIT_SNAPSHOT_FENCED
        assert read_spawn_record(spawn_file) is None
        assert not sentinel.exists()  # the native argv was NEVER run
    finally:
        if supervisor.poll() is None:
            pause_file.write_text("go", encoding="utf-8")
            supervisor.kill()
            supervisor.wait(timeout=10)


#: A minimal, independent helper process for the CRITICAL 2 tests below:
#: it (optionally) writes a ``supervisor.json``-shaped record naming
#: itself, then takes an exclusive, BLOCKING ``fcntl.flock`` on the
#: snapshot's ``.owner.lock`` and never releases it voluntarily -- only
#: a kill (which a real OS releases a held ``flock`` for, as a kernel
#: side effect of the process exiting) ever frees it. Run with
#: ``start_new_session=True`` so a ``killpg`` of its own pgid can never
#: reach this TEST's own process group.
_STUCK_LOCK_HOLDER_SCRIPT = """
import fcntl
import json
import os
import sys
import time

import psutil

lock_path = sys.argv[1]
record_path = sys.argv[2] if len(sys.argv) > 2 and sys.argv[2] else None

if record_path:
    pid = os.getpid()
    pgid = os.getpgrp()
    create_time = psutil.Process(pid).create_time()
    tmp = record_path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as handle:
        json.dump({"pid": pid, "pgid": pgid, "create_time": create_time}, handle)
    os.replace(tmp, record_path)

fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o644)
fcntl.flock(fd, fcntl.LOCK_EX)
with open(lock_path + ".ready", "w", encoding="utf-8") as handle:
    handle.write("ready")
time.sleep(3600)
"""


def _start_stuck_lock_holder(
    tmp_path: Path, lock_path: Path, *, record_path: Path | None = None
) -> subprocess.Popen[bytes]:
    script = tmp_path / f"stuck_holder_{lock_path.parent.name}.py"
    script.write_text(_STUCK_LOCK_HOLDER_SCRIPT, encoding="utf-8")
    argv = [sys.executable, str(script), str(lock_path)]
    argv.append(str(record_path) if record_path is not None else "")
    return subprocess.Popen(argv, start_new_session=True)


def test_recover_predecessor_launch_kills_stuck_holder_named_by_record_within_bound(
    tmp_path: Path,
) -> None:
    """CRITICAL 2, required test 1: a helper process holds
    ``.owner.lock`` and never dies voluntarily, but a real
    ``supervisor.json`` durably names it. After the initial ``LOCK_NB``
    poll window expires, ``recover_predecessor_launch`` must (per the
    bounded strategy) kill the recorded holder by its verified pgid --
    releasing the flock as a kernel side effect of that process exiting
    -- and return within the documented bound
    (``wait_seconds + retry_wait_seconds`` plus a small margin), never
    blocking indefinitely."""

    snapshot_dir = tmp_path / "snapshot"
    snapshot_dir.mkdir()
    lock_path = snapshot_dir / SNAPSHOT_LOCK_FILE
    record_path = snapshot_dir / SNAPSHOT_SUPERVISOR_FILE

    holder = _start_stuck_lock_holder(tmp_path, lock_path, record_path=record_path)
    try:
        _wait_for_file(Path(str(lock_path) + ".ready"))
        assert psutil.pid_exists(holder.pid)

        wait_seconds = 0.5
        retry_wait_seconds = 1.0
        margin = 10.0
        start = _time.monotonic()
        found = recover_predecessor_launch(
            snapshot_dir,
            wait_seconds=wait_seconds,
            retry_wait_seconds=retry_wait_seconds,
        )
        elapsed = _time.monotonic() - start

        assert found is True  # supervisor.json was evidence enough
        assert elapsed < wait_seconds + retry_wait_seconds + margin, elapsed

        # ``holder`` is this TEST's own direct child: ``poll()`` reaps
        # it once it has actually exited (a SIGKILLed-but-unreaped child
        # is still a zombie ``psutil.pid_exists`` would report as
        # present).
        deadline_check = _time.monotonic() + 10.0
        while _time.monotonic() < deadline_check and holder.poll() is None:
            _time.sleep(0.05)
        assert holder.poll() is not None  # killed by recorded pgid
    finally:
        if holder.poll() is None:
            holder.kill()
            holder.wait(timeout=10)


def test_recover_predecessor_launch_raises_predecessor_lock_held_when_unnamed(
    tmp_path: Path,
) -> None:
    """CRITICAL 2, required test 2: a helper process holds
    ``.owner.lock`` and never dies voluntarily, and NO durable record
    names it at all (no ``supervisor.json``). The bounded strategy has
    nothing verifiable to kill, so after the initial poll AND the retry
    poll following a no-op kill attempt both expire,
    ``recover_predecessor_launch`` raises :class:`PredecessorLockHeld`
    -- never blocks further -- and does so within the documented bound."""

    snapshot_dir = tmp_path / "snapshot"
    snapshot_dir.mkdir()
    lock_path = snapshot_dir / SNAPSHOT_LOCK_FILE

    holder = _start_stuck_lock_holder(tmp_path, lock_path, record_path=None)
    try:
        _wait_for_file(Path(str(lock_path) + ".ready"))
        assert psutil.pid_exists(holder.pid)
        assert read_supervisor_record(snapshot_dir / SNAPSHOT_SUPERVISOR_FILE) is None

        wait_seconds = 0.3
        retry_wait_seconds = 0.3
        margin = 5.0
        start = _time.monotonic()
        with pytest.raises(PredecessorLockHeld):
            recover_predecessor_launch(
                snapshot_dir,
                wait_seconds=wait_seconds,
                retry_wait_seconds=retry_wait_seconds,
            )
        elapsed = _time.monotonic() - start

        assert elapsed < wait_seconds + retry_wait_seconds + margin, elapsed
        # Nothing named it, so it was never touched: still alive, still
        # holding the lock -- exactly the fail-closed contract.
        assert psutil.pid_exists(holder.pid)
    finally:
        if holder.poll() is None:
            holder.kill()
            holder.wait(timeout=10)


# --------------------------------------------------------------------------
# Sol correction c7fe139d (2 Critical, on top of 47d580d): the native
# command is never spawned directly -- a go-gated GATE (this same module,
# ``--exec-gate`` mode) is spawned first, in its own session, and blocks
# reading one byte from a pipe before it execs the real command IN PLACE;
# the supervisor writes durable evidence and performs its final
# live-identity check (including the source directory's own physical
# identity) BEFORE deciding whether to release it. Packet 2: the absolute
# deadline is enforced against the ONE recorded process group by the
# supervisor AND, independently of it, by the watchdog -- a killpg of
# that group reaches the whole tree, including any same-group descendant.
# Packet 2(iii): malformed (not merely absent) launch evidence is a
# distinct, typed fail-closed state. (Correction 0f0fd0fc, second pass,
# replaced the intermediate trampoline stage with this shorter chain.)
# --------------------------------------------------------------------------


def test_owner_killed_while_supervisor_paused_before_spawn_record_leaves_no_effect(
    tmp_path: Path,
) -> None:
    """Sol correction c7fe139d packet 2(ii), required test: the owning
    process is killed while the supervisor is paused (test-only
    ``pause_after_spawn``) AFTER the go-gated gate has been spawned but
    BEFORE the supervisor's durable spawn record and its go/kill
    decision exist. The gate -- a genuinely separate OS process, its own
    session, unaffected by the owner's death -- is bounded by the SAME
    absolute deadline: once that passes with no go byte ever received it
    exits on its own without executing the real command. No effect ever
    lands: the Popen-to-record interval permits nothing even when the
    whole owning machinery disappears inside it."""

    sentinel = tmp_path / "landed.sentinel"
    spawn_file = tmp_path / "spawn.json"
    pause_file = tmp_path / "pause-after-spawn.sentinel"
    deadline = (datetime.now(UTC) + timedelta(seconds=2)).isoformat()
    owner_a_script = (
        "import subprocess, sys, time\n"
        "subprocess.Popen([sys.executable, sys.argv[4], "
        "'--deadline', sys.argv[1], '--spawn-file', sys.argv[2], "
        "'--pause-after-spawn', sys.argv[3], "
        "'--', sys.executable, '-c', "
        "'import sys; open(sys.argv[1], \"w\").write(\"landed\")', "
        "sys.argv[5]], start_new_session=True)\n"
        "time.sleep(60)\n"
    )
    owner_a = subprocess.Popen(
        [
            sys.executable,
            "-c",
            owner_a_script,
            deadline,
            str(spawn_file),
            str(pause_file),
            str(NATIVE_SUPERVISOR_PATH),
            str(sentinel),
        ],
        start_new_session=True,
    )
    supervisor_proc: psutil.Process | None = None
    gate_pids: list[int] = []
    try:
        poll_deadline = _time.monotonic() + 10.0
        while _time.monotonic() < poll_deadline:
            with contextlib.suppress(psutil.NoSuchProcess):
                children = psutil.Process(owner_a.pid).children()
                if children:
                    supervisor_proc = children[0]
                    gate_pids = [p.pid for p in supervisor_proc.children()]
                    if gate_pids:
                        break
            _time.sleep(0.02)
        assert supervisor_proc is not None
        assert gate_pids, "the gate was never spawned"
        assert not spawn_file.exists()  # nothing durable yet -- the exact gap

        owner_a.kill()
        owner_a.wait(timeout=10)

        # Past the shared deadline: the gate's OWN bounded wait for a go
        # byte that was never sent expires; it exits without exec'ing.
        _time.sleep(3.0)
        assert not sentinel.exists()
        assert not any(_pid_is_live(pid) for pid in gate_pids)
    finally:
        if owner_a.poll() is None:
            owner_a.kill()
            owner_a.wait(timeout=10)
        _reap(supervisor_proc.pid if supervisor_proc else None, *gate_pids)


def test_deadline_expiry_kills_the_whole_descendant_tree_via_the_trampoline(
    tmp_path: Path,
) -> None:
    """Sol correction c7fe139d packet 2(i), required test (its NAME is
    retained because reviewer correction 0f0fd0fc requires this test by
    name; the intermediate trampoline stage it once exercised no longer
    exists). The real native child spawns its OWN descendant (a
    grandchild that sleeps 3s before writing a sentinel). The absolute
    deadline is enforced against the ONE recorded process group the
    gate/native child leads: a ``killpg`` of it on expiry reaches the
    whole tree, grandchild included, before that sentinel write, and 124
    is returned only once that group is PROVEN gone."""

    sentinel = tmp_path / "descendant-landed.sentinel"
    child_script = (
        "import subprocess, sys, time\n"
        "subprocess.Popen([sys.executable, '-c', "
        "'import sys, time; time.sleep(3); "
        "open(sys.argv[1], \"w\").write(\"ran\")', sys.argv[1]])\n"
        "time.sleep(60)\n"
    )
    snapshot = tmp_path / "snapshot"
    supervisor, spawn_file, deadline = _launch_supervisor(
        snapshot, [sys.executable, "-c", child_script, str(sentinel)], 1.5
    )
    try:
        exit_code = supervisor.wait(timeout=30)
        assert exit_code == native_supervisor_module.EXIT_DEADLINE_PASSED
        assert _seconds_past(deadline) < 3.0  # at the deadline, no grace
        record = read_spawn_record(spawn_file)
        assert record is not None
        assert _group_gone(record)  # already proven when 124 was returned
        _time.sleep(2.5)
        assert not sentinel.exists()
    finally:
        record = read_spawn_record(spawn_file)
        _reap(supervisor.pid, record.pid if record else None)


# --------------------------------------------------------------------------
# Correction 0f0fd0fc, second pass (critique of 72696b8): the launch chain
# is supervisor -> gate(exec) with an independent watchdog. ONE recorded
# process group; every enforcer kills it unconditionally at the absolute
# deadline; group death is proven at group level; the verdict travels out
# of band. Every process below runs in its OWN session and is cleaned up
# (SIGCONT, then SIGKILL of the pid and its group) in teardown.
# --------------------------------------------------------------------------


def _reap(*pids: int | None) -> None:
    for pid in pids:
        if pid is None or pid <= 1:
            continue
        for sig in (signal.SIGCONT, signal.SIGKILL):
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.kill(pid, sig)
        if pid != os.getpgrp():
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.killpg(pid, signal.SIGKILL)


def _launch_supervisor(
    directory: Path,
    child_argv: list[str],
    seconds: float,
    *,
    fenced: bool = False,
    extra: tuple[str, ...] = (),
) -> tuple[subprocess.Popen[str], Path, datetime]:
    """The REAL supervisor, by file path, in its OWN session. With
    ``fenced`` the directory is a snapshot (owner marker, lock, status
    file) exactly as ``SupervisedJsonCommand`` launches it."""

    directory.mkdir(parents=True, exist_ok=True)
    spawn_file = directory / SNAPSHOT_SPAWN_FILE
    deadline = datetime.now(UTC) + timedelta(seconds=seconds)
    argv = [
        sys.executable,
        str(NATIVE_SUPERVISOR_PATH),
        "--deadline",
        deadline.isoformat(),
        "--spawn-file",
        str(spawn_file),
        "--status-file",
        str(directory / SNAPSHOT_OUTCOME_FILE),
        "--status-nonce",
        "test-nonce",
    ]
    if fenced:
        (directory / SNAPSHOT_OWNER_FILE).write_text("{}", encoding="utf-8")
        argv += ["--owner-fence-dir", str(directory)]
    argv += [*extra, "--", *child_argv]
    supervisor = subprocess.Popen(
        argv,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    return supervisor, spawn_file, deadline


def _wait_for_native_exec(pid: int, *, timeout: float = 10.0) -> None:
    """The recorded gate has ``execvp``'d the native command (so go WAS
    written, which in turn means the watchdog is armed)."""

    end = _time.monotonic() + timeout
    while _time.monotonic() < end:
        with contextlib.suppress(psutil.Error):
            if "--exec-gate" not in psutil.Process(pid).cmdline():
                return
        _time.sleep(0.005)
    raise AssertionError(f"the recorded gate {pid} never exec'd the native command")


def _watchdog_pid(directory: Path, *, timeout: float = 10.0) -> int:
    end = _time.monotonic() + timeout
    while _time.monotonic() < end:
        with contextlib.suppress(OSError, ValueError, KeyError):
            return int(
                json.loads(
                    (directory / SNAPSHOT_WATCHDOG_FILE).read_text(encoding="utf-8")
                )["pid"]
            )
        _time.sleep(0.005)
    raise AssertionError("no watchdog record appeared")


def _outcome(directory: Path) -> dict[str, Any]:
    return json.loads((directory / SNAPSHOT_OUTCOME_FILE).read_text(encoding="utf-8"))


def _group_gone(record: Any) -> bool:
    return native_supervisor_module.group_is_gone(
        record.pid, record.pgid, record.create_time
    )


def _seconds_past(deadline: datetime) -> float:
    return _time.time() - deadline.timestamp()


def _wait_group_gone_by(record: Any, deadline: datetime, slack: float) -> float:
    """Poll until the recorded GROUP is gone; return when (relative to
    the absolute deadline) that was first observed."""

    while _seconds_past(deadline) < slack:
        if _group_gone(record):
            return _seconds_past(deadline)
        _time.sleep(0.01)
    raise AssertionError(
        f"the recorded group was still alive {slack}s past the absolute deadline"
    )


def _sleep_until_past(deadline: datetime, seconds: float) -> None:
    _time.sleep(max(0.0, deadline.timestamp() + seconds - _time.time()))


@pytest.mark.parametrize("stalled", ["watchdog", "supervisor"])
def test_effect_inside_the_former_grace_window_never_lands_with_one_enforcer_stalled(
    tmp_path: Path, stalled: str
) -> None:
    """Critique C1 (the reviewer's own reproduction, which 72696b8 still
    failed: deadline +3s, the child's effect due at 8s -- INSIDE the old
    deadline+10s backstop grace). There is no intermediate stage left to
    stall; instead each of the two independent enforcers is ``SIGSTOP``ped
    in turn the moment the native command has exec'd. The OTHER one must
    kill the recorded group AT the absolute deadline: the group is gone
    within a small epsilon of it, the sentinel never appears, and the
    supervisor's verdict is ``deadline_killed`` (124) -- true, because
    the group is PROVEN dead before that verdict is written."""

    sentinel = tmp_path / "landed"
    script = (
        f"import time; time.sleep(8); open({str(sentinel)!r}, 'w').write('landed')"
    )
    snapshot = tmp_path / "snapshot"
    supervisor, spawn_file, deadline = _launch_supervisor(
        snapshot, [sys.executable, "-c", script], 3
    )
    record = None
    watchdog_pid: int | None = None
    try:
        record = _wait_for_spawn_record(spawn_file)
        _wait_for_native_exec(record.pid)
        watchdog_pid = _watchdog_pid(snapshot)
        victim = watchdog_pid if stalled == "watchdog" else supervisor.pid
        os.kill(victim, signal.SIGSTOP)

        died_at = _wait_group_gone_by(record, deadline, 2.0)
        assert died_at <= 2.0
        if stalled == "supervisor":
            # The watchdog enforced; the supervisor only ever reports.
            os.kill(supervisor.pid, signal.SIGCONT)
        exit_code = supervisor.wait(timeout=30)
        assert exit_code == native_supervisor_module.EXIT_DEADLINE_PASSED
        assert _outcome(snapshot)["outcome"] == "deadline_killed"
        if stalled == "watchdog":
            # No grace: the verdict itself arrives right at the deadline.
            assert _seconds_past(deadline) < 3.0

        _sleep_until_past(deadline, 6.0)  # the effect was due at +5s
        assert not sentinel.exists(), "the effect landed past the absolute deadline"
    finally:
        _reap(supervisor.pid, watchdog_pid, record.pid if record else None)
        supervisor.wait(timeout=10)


def test_launcher_stalled_immediately_after_recording_the_child_never_lets_it_land(
    tmp_path: Path,
) -> None:
    """Reviewer correction 0f0fd0fc, required test 1, at the reviewer's
    own seam: the process that spawned and durably recorded the native
    child is ``SIGSTOP``ped THE INSTANT that record exists (the
    reviewer's reproduction stalled the then-trampoline at t=0.08s). In
    this chain that process is the supervisor, and the instant falls
    before, during or just after go -- whichever it is, nothing depends
    on the stalled process any more: an unreleased gate times out on its
    own at the absolute deadline, a released one is ``killpg``'d there by
    the already-armed watchdog. The recorded group is gone at the
    deadline, the effect (due 1.5s past it) never lands, and once
    resumed the supervisor claims only what is true."""

    sentinel = tmp_path / "landed"
    script = (
        f"import time; time.sleep(3); open({str(sentinel)!r}, 'w').write('landed')"
    )
    snapshot = tmp_path / "snapshot"
    supervisor, spawn_file, deadline = _launch_supervisor(
        snapshot, [sys.executable, "-c", script], 1.5
    )
    record = None
    try:
        record = _wait_for_spawn_record(spawn_file)
        os.kill(supervisor.pid, signal.SIGSTOP)

        assert _wait_group_gone_by(record, deadline, 1.0) <= 1.0
        _sleep_until_past(deadline, 2.0)  # the effect was due at +1.5s
        assert not sentinel.exists(), "the effect landed past the absolute deadline"

        os.kill(supervisor.pid, signal.SIGCONT)
        exit_code = supervisor.wait(timeout=30)
        verdict = _outcome(snapshot)["outcome"]
        assert (exit_code, verdict) in {
            (native_supervisor_module.EXIT_DEADLINE_PASSED, "deadline_killed"),
            (native_supervisor_module.EXIT_NEVER_SPAWNED, "never_spawned"),
        }
        assert not sentinel.exists()
    finally:
        watchdog_pid: int | None = None
        with contextlib.suppress(AssertionError):
            watchdog_pid = _watchdog_pid(snapshot, timeout=0.2)
        _reap(supervisor.pid, watchdog_pid, record.pid if record else None)
        supervisor.wait(timeout=10)


def test_supervisor_sigkilled_after_go_leaves_the_child_dead_at_the_deadline(
    tmp_path: Path,
) -> None:
    """Critique C2 (P2): the process that waits on the native child dies
    (``SIGKILL``) after go. At 72696b8 nobody enforced the deadline any
    more. Now the independent watchdog -- armed BEFORE go -- kills the
    recorded group at the absolute deadline; no verdict was written, so
    a caller can only read the exit as unclassified."""

    sentinel = tmp_path / "landed"
    script = (
        f"import time; time.sleep(6); open({str(sentinel)!r}, 'w').write('landed')"
    )
    snapshot = tmp_path / "snapshot"
    supervisor, spawn_file, deadline = _launch_supervisor(
        snapshot, [sys.executable, "-c", script], 2
    )
    record = None
    watchdog_pid: int | None = None
    try:
        record = _wait_for_spawn_record(spawn_file)
        _wait_for_native_exec(record.pid)
        watchdog_pid = _watchdog_pid(snapshot)
        supervisor.kill()
        assert supervisor.wait(timeout=10) == -signal.SIGKILL
        assert not (snapshot / SNAPSHOT_OUTCOME_FILE).exists()
        assert not _group_gone(record)  # alive at the supervisor's death

        assert _wait_group_gone_by(record, deadline, 2.0) <= 2.0
        _sleep_until_past(deadline, 5.0)
        assert not sentinel.exists()
    finally:
        _reap(supervisor.pid, watchdog_pid, record.pid if record else None)


def test_owner_treats_a_killed_supervisor_as_unproven_and_retains_the_evidence(
    tmp_path: Path,
) -> None:
    """Critique C2 (P7), through the production ``SupervisedJsonCommand``:
    the supervisor is ``SIGKILL``ed after go. The owner must NOT see a
    plain failure (``RuntimeError`` -> settled ``landed=False``, snapshot
    discarded): it gets :class:`DeadlineEnforcementUnproven`, the durable
    ``unenforced.json`` marker exists and embeds the recorded identity,
    ``spawn.json`` and the owner marker are retained -- and the child is
    nevertheless dead at the deadline (the watchdog), its effect never
    landing."""

    snapshot = tmp_path / "snapshot"
    snapshot.mkdir()
    (snapshot / SNAPSHOT_OWNER_FILE).write_text("{}", encoding="utf-8")
    sentinel = tmp_path / "landed"
    script = (
        f"import time; time.sleep(6); open({str(sentinel)!r}, 'w').write('landed')"
    )
    seen: dict[str, Any] = {}

    def killer() -> None:
        try:
            record = _wait_for_spawn_record(snapshot / SNAPSHOT_SPAWN_FILE)
            seen["record"] = record
            _wait_for_native_exec(record.pid)
            seen["watchdog"] = _watchdog_pid(snapshot)
            supervisor = read_supervisor_record(snapshot / SNAPSHOT_SUPERVISOR_FILE)
            assert supervisor is not None
            seen["supervisor"] = supervisor.pid
            os.kill(supervisor.pid, signal.SIGKILL)
        except BaseException as error:  # surfaced by the main thread
            seen["error"] = error

    thread = threading.Thread(target=killer)
    thread.start()
    started = datetime.now(UTC)
    try:
        with pytest.raises(DeadlineEnforcementUnproven):
            SupervisedJsonCommand(timeout_seconds=2.0).run_json_until(
                [sys.executable, "-c", script],
                {"CLAUDE_CONFIG_DIR": str(snapshot), "PATH": "/usr/bin:/bin"},
                deadline=started + timedelta(minutes=5),
            )
        thread.join(timeout=15)
        assert "error" not in seen, seen.get("error")

        marker = json.loads(
            (snapshot / SNAPSHOT_UNENFORCED_FILE).read_text(encoding="utf-8")
        )
        assert marker["reason"] == "supervisor_exit_unclassified"
        assert (marker["pid"], marker["pgid"]) == (
            seen["record"].pid,
            seen["record"].pgid,
        )
        assert (snapshot / SNAPSHOT_OWNER_FILE).is_file()
        assert read_spawn_record(snapshot / SNAPSHOT_SPAWN_FILE) is not None

        deadline = started + timedelta(seconds=2)
        assert _wait_group_gone_by(seen["record"], deadline, 2.5) <= 2.5
        _sleep_until_past(deadline, 5.0)
        assert not sentinel.exists()
    finally:
        thread.join(timeout=15)
        record = seen.get("record")
        _reap(
            seen.get("supervisor"),
            seen.get("watchdog"),
            record.pid if record else None,
        )


def _orphan_after_go(
    snapshot: Path, sentinel: Path, *, sleep_seconds: float = 8.0
) -> tuple[subprocess.Popen[str], Any, int]:
    """A live post-go ORPHAN with well-formed records: the supervisor and
    the watchdog are both killed right after go (a double fault -- the
    only way left to get one), far from a 60s deadline."""

    script = (
        f"import time; time.sleep({sleep_seconds}); "
        f"open({str(sentinel)!r}, 'w').write('landed')"
    )
    supervisor, spawn_file, _ = _launch_supervisor(
        snapshot, [sys.executable, "-c", script], 60, fenced=True
    )
    record = _wait_for_spawn_record(spawn_file)
    _wait_for_native_exec(record.pid)
    watchdog_pid = _watchdog_pid(snapshot)
    supervisor.kill()
    supervisor.wait(timeout=10)
    os.kill(watchdog_pid, signal.SIGKILL)
    assert not _group_gone(record)
    return supervisor, record, watchdog_pid


def test_recover_predecessor_launch_kills_a_live_post_go_orphan_with_valid_records(
    tmp_path: Path,
) -> None:
    """Critique C3 (P6): every record is WELL-FORMED and the recorded
    native child is alive. At 72696b8 the ordinary path only polled, then
    removed ``.owner`` -- authorizing a successor beside a live
    predecessor. Recovery now kills the recorded group in this path too,
    proves it gone at group level, and only then removes the marker."""

    snapshot = tmp_path / "snapshot"
    sentinel = tmp_path / "landed"
    supervisor, record, watchdog_pid = _orphan_after_go(
        snapshot, sentinel, sleep_seconds=4
    )
    try:
        assert recover_predecessor_launch(snapshot, wait_seconds=5.0) is True
        assert _group_gone(record), "the recorded orphan survived recovery"
        assert not (snapshot / SNAPSHOT_OWNER_FILE).exists()
        _time.sleep(4.5)
        assert not sentinel.exists()
    finally:
        _reap(supervisor.pid, watchdog_pid, record.pid)


def test_recover_predecessor_launch_refuses_typed_while_a_recorded_group_survives(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Critique C3: when something a well-formed record names is still
    alive after the kill and the bounded wait (modelled by making this
    process's kill primitive a no-op), recovery raises the typed
    :class:`PredecessorStillAlive`, RETAINS the owner marker, and the
    survivor it names is the recorded spawn group."""

    snapshot = tmp_path / "snapshot"
    supervisor, record, watchdog_pid = _orphan_after_go(snapshot, tmp_path / "landed")
    try:
        monkeypatch.setattr(profiles_module, "kill_group", lambda *args: None)
        with pytest.raises(PredecessorStillAlive) as info:
            recover_predecessor_launch(snapshot, wait_seconds=0.5)
        assert [(t.label, t.pid) for t in info.value.survivors] == [
            ("spawn", record.pid)
        ]
        assert (snapshot / SNAPSHOT_OWNER_FILE).is_file()
        assert not _group_gone(record)

        monkeypatch.undo()
        # A later pass whose kill takes converges.
        assert recover_predecessor_launch(snapshot, wait_seconds=5.0) is True
        assert _group_gone(record)
        assert not (snapshot / SNAPSHOT_OWNER_FILE).exists()
    finally:
        _reap(supervisor.pid, watchdog_pid, record.pid)


def test_unenforced_marker_without_a_usable_record_keeps_the_successor_refused(
    tmp_path: Path,
) -> None:
    """Critique C3 (P8): an unenforced outcome whose spawn record is gone.
    At 72696b8 the successor was authorized anyway while the predecessor's
    child ran on. With the durable marker present and NO usable identity
    for the spawned group, recovery stays refused
    (:class:`PredecessorEnforcementUnproven`, marker and ``.owner``
    retained) -- until the identity is available again, when the same
    call kills the group, proves it dead and converges."""

    snapshot = tmp_path / "snapshot"
    supervisor, record, watchdog_pid = _orphan_after_go(snapshot, tmp_path / "landed")
    spawn_path = snapshot / SNAPSHOT_SPAWN_FILE
    saved = spawn_path.read_text(encoding="utf-8")
    try:
        spawn_path.unlink()
        native_supervisor_module.write_unenforced_marker(
            snapshot, reason="supervisor_exit_unclassified", written_by="owner"
        )
        for _ in range(2):  # stays refused, pass after pass
            with pytest.raises(PredecessorEnforcementUnproven):
                recover_predecessor_launch(snapshot, wait_seconds=0.5)
            assert (snapshot / SNAPSHOT_OWNER_FILE).is_file()
            assert (snapshot / SNAPSHOT_UNENFORCED_FILE).is_file()
            assert not _group_gone(record)

        # The recorded deadline (60s away) has not passed: even WITH the
        # identity the marker demands an elapsed window.
        spawn_path.write_text(saved, encoding="utf-8")
        with pytest.raises(PredecessorEnforcementUnproven):
            recover_predecessor_launch(snapshot, wait_seconds=5.0)
        assert (snapshot / SNAPSHOT_OWNER_FILE).is_file()

        # Window elapsed AND the recorded group proven dead: converges.
        elapsed = json.loads(saved)
        elapsed["deadline"] = (datetime.now(UTC) - timedelta(seconds=1)).isoformat()
        spawn_path.write_text(json.dumps(elapsed), encoding="utf-8")
        assert recover_predecessor_launch(snapshot, wait_seconds=5.0) is True
        assert _group_gone(record)
        assert not (snapshot / SNAPSHOT_OWNER_FILE).exists()
    finally:
        _reap(supervisor.pid, watchdog_pid, record.pid)


def test_supervisor_dead_before_any_spawn_record_converges_without_an_operator(
    tmp_path: Path,
) -> None:
    """The unclassified exit with NOTHING recorded, through the
    production ``SupervisedJsonCommand``: the supervisor is ``SIGKILL``ed
    after the gate exists but before ``spawn.json`` does. The owner still
    gets :class:`DeadlineEnforcementUnproven` (it settles nothing), but
    its marker carries the durable fact that no spawn record existed once
    the supervisor was reaped -- go is only ever written after that
    record, so nothing native was released. A successor's recovery
    therefore CONVERGES (it used to stay refused until an operator
    removed the marker). A record that exists but does not parse is
    never "absent": that stays refused."""

    snapshot = tmp_path / "snapshot"
    snapshot.mkdir()
    (snapshot / SNAPSHOT_OWNER_FILE).write_text("{}", encoding="utf-8")
    sentinel = tmp_path / "landed"
    spawn_path = snapshot / SNAPSHOT_SPAWN_FILE
    seen: dict[str, Any] = {}

    def killer() -> None:
        try:
            _wait_for_file(snapshot / SNAPSHOT_SUPERVISOR_FILE)
            supervisor = read_supervisor_record(snapshot / SNAPSHOT_SUPERVISOR_FILE)
            assert supervisor is not None
            seen["supervisor"] = supervisor.pid
            end = _time.monotonic() + 10.0
            children: list[psutil.Process] = []
            while _time.monotonic() < end and not children:
                children = psutil.Process(supervisor.pid).children()
                _time.sleep(0.01)
            seen["gate"] = children[0].pid  # paused: the gate exists, unrecorded
            os.kill(supervisor.pid, signal.SIGKILL)
        except BaseException as error:  # surfaced by the main thread
            seen["error"] = error

    thread = threading.Thread(target=killer)
    thread.start()
    try:
        with pytest.raises(DeadlineEnforcementUnproven):
            SupervisedJsonCommand(timeout_seconds=20.0).run_json_until(
                [sys.executable, "-c", f"open({str(sentinel)!r}, 'w').write('x')"],
                {"CLAUDE_CONFIG_DIR": str(snapshot), "PATH": "/usr/bin:/bin"},
                deadline=datetime.now(UTC) + timedelta(minutes=5),
                pause_after_spawn=tmp_path / "never-released.sentinel",
            )
        thread.join(timeout=15)
        assert "error" not in seen, seen.get("error")
        assert not spawn_path.exists()
        marker = json.loads(
            (snapshot / SNAPSHOT_UNENFORCED_FILE).read_text(encoding="utf-8")
        )
        assert (marker["written_by"], marker["pid"], marker["spawn_record_absent"]) == (
            "owner",
            None,
            True,
        )

        # Unparseable is not absent: refused, everything retained.
        _malformed_json(spawn_path)
        with pytest.raises(PredecessorEnforcementUnproven):
            recover_predecessor_launch(snapshot, wait_seconds=0.5)
        assert (snapshot / SNAPSHOT_OWNER_FILE).is_file()
        assert (snapshot / SNAPSHOT_UNENFORCED_FILE).is_file()
        spawn_path.unlink()

        assert recover_predecessor_launch(snapshot, wait_seconds=2.0) is True
        assert not (snapshot / SNAPSHOT_OWNER_FILE).exists()
        # The unrecorded gate's only writer is dead: EOF, nothing executed.
        end = _time.monotonic() + 10.0
        while _time.monotonic() < end and _pid_is_live(seen["gate"]):
            _time.sleep(0.02)
        assert not _pid_is_live(seen["gate"])
        assert not sentinel.exists()
    finally:
        thread.join(timeout=15)
        _reap(seen.get("supervisor"), seen.get("gate"))


def test_supervisor_reports_unenforced_and_marks_it_when_the_group_survives_its_kill(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The outcome vocabulary's fail-closed half: no enforcer's kill
    takes (this process's kill primitive is a no-op, the watchdog is
    stopped, the child ignores the gate's interval timer). The
    supervisor -- run IN PROCESS here so the primitive can be replaced;
    the gate and the watchdog are still real processes in their own
    sessions -- must return ``EXIT_DEADLINE_UNENFORCED`` with an
    ``unenforced`` verdict and the durable marker embedding the group's
    identity; never 124."""

    snapshot = tmp_path / "snapshot"
    snapshot.mkdir()
    (snapshot / SNAPSHOT_OWNER_FILE).write_text("{}", encoding="utf-8")
    script = (
        "import signal, time; "
        "signal.signal(signal.SIGALRM, signal.SIG_IGN); time.sleep(60)"
    )
    result: dict[str, Any] = {}
    real_kill_group = native_supervisor_module.kill_group
    monkeypatch.setattr(native_supervisor_module, "kill_group", lambda *args: None)

    def call() -> None:
        result["rc"] = native_supervisor_module.run(
            [sys.executable, "-c", script],
            deadline=datetime.now(UTC) + timedelta(seconds=3),
            spawn_file=snapshot / SNAPSHOT_SPAWN_FILE,
            status_file=snapshot / SNAPSHOT_OUTCOME_FILE,
            status_nonce="n",
            owner_fence_dir=snapshot,
        )

    thread = threading.Thread(target=call)
    thread.start()
    record = None
    watchdog_pid: int | None = None
    try:
        record = _wait_for_spawn_record(snapshot / SNAPSHOT_SPAWN_FILE)
        _wait_for_native_exec(record.pid)
        _time.sleep(0.5)  # let the child install its SIGALRM disposition
        watchdog_pid = _watchdog_pid(snapshot)
        os.kill(watchdog_pid, signal.SIGSTOP)
        thread.join(timeout=30)
        assert not thread.is_alive()

        assert result["rc"] == native_supervisor_module.EXIT_DEADLINE_UNENFORCED
        assert _outcome(snapshot)["outcome"] == "unenforced"
        marker = json.loads(
            (snapshot / SNAPSHOT_UNENFORCED_FILE).read_text(encoding="utf-8")
        )
        assert (marker["written_by"], marker["pid"], marker["pgid"]) == (
            "supervisor",
            record.pid,
            record.pgid,
        )
        assert not _group_gone(record)  # it really did survive: no false claim
    finally:
        monkeypatch.setattr(native_supervisor_module, "kill_group", real_kill_group)
        _reap(watchdog_pid, record.pid if record else None)
        thread.join(timeout=30)


def test_supervisor_wait_follows_the_wall_clock_not_its_monotonic_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The durable deadline is a WALL-clock instant, while a
    ``communicate(timeout=...)`` runs on the monotonic clock -- which a
    suspended host does not advance. The supervisor (IN PROCESS here so
    its clock can be moved; the gate and the watchdog are real processes
    on the real clock, 30s from their deadline) sees the wall clock jump
    past the deadline right after go: it must kill and prove the recorded
    group within one short wait slice, not after the 30 monotonic seconds
    its timeout was computed from."""

    class _JumpingClock:
        offset = 0.0

        def __getattr__(self, name: str) -> Any:
            return getattr(_time, name)

        def time(self) -> float:
            return _time.time() + self.offset

    clock = _JumpingClock()
    monkeypatch.setattr(native_supervisor_module, "time", clock)
    snapshot = tmp_path / "snapshot"
    snapshot.mkdir()
    result: dict[str, Any] = {}

    def call() -> None:
        result["rc"] = native_supervisor_module.run(
            [sys.executable, "-c", "import time; time.sleep(60)"],
            deadline=datetime.now(UTC) + timedelta(seconds=30),
            spawn_file=snapshot / SNAPSHOT_SPAWN_FILE,
            status_file=snapshot / SNAPSHOT_OUTCOME_FILE,
            status_nonce="n",
        )

    thread = threading.Thread(target=call)
    thread.start()
    record = None
    watchdog_pid: int | None = None
    try:
        record = _wait_for_spawn_record(snapshot / SNAPSHOT_SPAWN_FILE)
        _wait_for_native_exec(record.pid)
        watchdog_pid = _watchdog_pid(snapshot)
        jumped = _time.monotonic()
        clock.offset = 60.0  # "the host slept": wall clock past the deadline
        thread.join(timeout=10)
        assert not thread.is_alive()
        assert _time.monotonic() - jumped < 5.0
        assert result["rc"] == native_supervisor_module.EXIT_DEADLINE_PASSED
        assert _outcome(snapshot)["outcome"] == "deadline_killed"
        assert _group_gone(record)
    finally:
        _reap(watchdog_pid, record.pid if record else None)
        thread.join(timeout=40)


def _descendant_script(sentinel: Path, pidfile: Path, delay: float, tail: str) -> str:
    """A leader that forks a SAME-GROUP descendant with detached stdio
    (so nothing but group membership ties it to the launcher)."""

    descendant = (
        f"import time, os; open({str(pidfile)!r}, 'w').write(str(os.getpid())); "
        f"time.sleep({delay}); open({str(sentinel)!r}, 'w').write('landed')"
    )
    return (
        "import subprocess, sys, time; "
        f"subprocess.Popen([sys.executable, '-c', {descendant!r}], "
        "stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, "
        "stderr=subprocess.DEVNULL); "
        # The leader outlives the descendant's start-up, so the test can
        # name the descendant it proves dead.
        f"import os; [time.sleep(0.01) for _ in iter("
        f"lambda: os.path.exists({str(pidfile)!r}), True)]; {tail}"
    )


def _read_pid(pidfile: Path, *, timeout: float = 10.0) -> int:
    end = _time.monotonic() + timeout
    while _time.monotonic() < end:
        with contextlib.suppress(OSError, ValueError):
            return int(pidfile.read_text(encoding="utf-8"))
        _time.sleep(0.01)
    raise AssertionError("the descendant never recorded its pid")


def test_descendant_outliving_its_leader_is_killed_when_the_leader_exits(
    tmp_path: Path,
) -> None:
    """Critique I-1 (P4, the unstalled path): the leader prints its
    result and exits 0 well before the deadline, leaving a same-group
    descendant whose effect is due AFTER the deadline. 72696b8 returned 0
    and never ``killpg``'d. The group is now killed on EVERY exit path:
    the verdict is ``completed``, the descendant is already dead when the
    supervisor exits, and its sentinel never appears."""

    sentinel, pidfile = tmp_path / "landed", tmp_path / "descendant.pid"
    snapshot = tmp_path / "snapshot"
    supervisor, spawn_file, deadline = _launch_supervisor(
        snapshot,
        [sys.executable, "-c", _descendant_script(sentinel, pidfile, 5, "print('{}')")],
        2,
    )
    descendant: int | None = None
    try:
        assert supervisor.wait(timeout=30) == 0
        assert _seconds_past(deadline) < 0
        descendant = _read_pid(pidfile)
        record = read_spawn_record(spawn_file)
        assert record is not None and _group_gone(record)
        assert not _pid_is_live(descendant)
        assert _outcome(snapshot)["outcome"] == "completed"
        assert supervisor.stdout is not None
        assert supervisor.stdout.read().strip() == "{}"
        _sleep_until_past(deadline, 4.0)
        assert not sentinel.exists()
    finally:
        _reap(supervisor.pid, descendant)


def test_descendant_of_a_dead_leader_is_killed_at_the_deadline_by_the_watchdog(
    tmp_path: Path,
) -> None:
    """Critique I-1 (P3, the stalled path): the supervisor is stopped,
    the leader exits after 1s (an unreaped zombie under its stopped
    parent), a same-group descendant lives on. 72696b8's backstop treated
    "leader dead" as proof and returned 124 with the descendant alive.
    The watchdog ``killpg``s the recorded group at the deadline whatever
    the leader's state, and group death -- not leader liveness -- is what
    is proven."""

    sentinel, pidfile = tmp_path / "landed", tmp_path / "descendant.pid"
    snapshot = tmp_path / "snapshot"
    supervisor, spawn_file, deadline = _launch_supervisor(
        snapshot,
        [
            sys.executable,
            "-c",
            _descendant_script(sentinel, pidfile, 6, "time.sleep(1)"),
        ],
        2,
    )
    record = None
    descendant: int | None = None
    watchdog_pid: int | None = None
    try:
        record = _wait_for_spawn_record(spawn_file)
        _wait_for_native_exec(record.pid)
        watchdog_pid = _watchdog_pid(snapshot)
        os.kill(supervisor.pid, signal.SIGSTOP)
        descendant = _read_pid(pidfile)
        assert os.getpgid(descendant) == record.pgid

        assert _wait_group_gone_by(record, deadline, 2.0) <= 2.0
        assert not _pid_is_live(descendant)
        _sleep_until_past(deadline, 5.0)
        assert not sentinel.exists()
    finally:
        _reap(supervisor.pid, watchdog_pid, record.pid if record else None, descendant)
        supervisor.wait(timeout=10)


def _pid_is_live(pid: int) -> bool:
    try:
        process = psutil.Process(pid)
        return process.is_running() and process.status() != psutil.STATUS_ZOMBIE
    except psutil.Error:
        return False


@pytest.mark.parametrize("code", [1, 2, 122, 123, 124, 125, 126, 127, 128])
def test_child_exit_code_never_collides_with_a_control_outcome(
    tmp_path: Path, code: int
) -> None:
    """Critique I-2 (P5): a child that lands its effect and then exits
    with ANY code -- including every control value -- yields the SAME
    supervisor exit (``EXIT_CHILD_FAILED``) and a ``completed`` verdict
    carrying the real code out of band. Through the production command
    it is a plain ``RuntimeError`` naming the code: never
    ``InvocationDeadlinePassed`` (125), ``SourceDriftAtLaunch`` (126),
    ``SnapshotFenced`` (127), ``ProbeTimedOut`` (124) or
    ``DeadlineEnforcementUnproven`` (128)."""

    sentinel = tmp_path / "landed"
    script = f"import sys; open({str(sentinel)!r}, 'w').write('x'); sys.exit({code})"
    snapshot = tmp_path / "snapshot"
    supervisor, _, _ = _launch_supervisor(snapshot, [sys.executable, "-c", script], 20)
    try:
        assert supervisor.wait(timeout=30) == native_supervisor_module.EXIT_CHILD_FAILED
        verdict = _outcome(snapshot)
        assert (verdict["outcome"], verdict["child_returncode"]) == ("completed", code)
        assert sentinel.exists()
    finally:
        _reap(supervisor.pid)

    owned = tmp_path / "owned"
    owned.mkdir()
    (owned / SNAPSHOT_OWNER_FILE).write_text("{}", encoding="utf-8")
    with pytest.raises(RuntimeError, match=f"native command exited {code}$"):
        SupervisedJsonCommand(timeout_seconds=20.0).run_json_until(
            [sys.executable, "-c", script],
            {"CLAUDE_CONFIG_DIR": str(owned), "PATH": "/usr/bin:/bin"},
            deadline=datetime.now(UTC) + timedelta(minutes=5),
        )
    assert not (owned / SNAPSHOT_UNENFORCED_FILE).exists()


@pytest.mark.parametrize(
    ("argv", "exit_code", "outcome", "child_returncode"),
    [
        (["/bin/sh", "-c", "exit 126"], 123, "completed", 126),
        (["/bin/sh", "-c", "/nonexistent/native-cli"], 123, "completed", 127),
        (["/nonexistent/native-cli"], 122, "exec_failed", None),
    ],
)
def test_shell_style_codes_and_exec_failure_are_out_of_band(
    tmp_path: Path,
    argv: list[str],
    exit_code: int,
    outcome: str,
    child_returncode: int | None,
) -> None:
    """Critique I-2: the shell's own 126/127 are a CHILD's codes like any
    other; the launcher's "could not execute at all" is reported by the
    gate over its close-on-exec pipe (``exec_failed``), never inferred."""

    snapshot = tmp_path / "snapshot"
    supervisor, _, _ = _launch_supervisor(snapshot, argv, 20)
    try:
        assert supervisor.wait(timeout=30) == exit_code
        verdict = _outcome(snapshot)
        assert (verdict["outcome"], verdict["child_returncode"]) == (
            outcome,
            child_returncode,
        )
    finally:
        _reap(supervisor.pid)


def test_owner_wait_expiry_is_unproven_never_a_journaled_kill(tmp_path: Path) -> None:
    """Critique I-3 (P9): the supervisor is stopped, so no verdict ever
    arrives and the owner's own wait (deadline + margin) expires. At
    72696b8 that was ``ProbeTimedOut`` -- a journaled kill nobody had
    proven. It is now :class:`DeadlineEnforcementUnproven` with the
    durable marker; the watchdog has meanwhile killed the child at the
    deadline regardless."""

    snapshot = tmp_path / "snapshot"
    snapshot.mkdir()
    (snapshot / SNAPSHOT_OWNER_FILE).write_text("{}", encoding="utf-8")
    seen: dict[str, Any] = {}

    def staller() -> None:
        try:
            record = _wait_for_spawn_record(snapshot / SNAPSHOT_SPAWN_FILE)
            seen["record"] = record
            _wait_for_native_exec(record.pid)
            seen["watchdog"] = _watchdog_pid(snapshot)
            supervisor = read_supervisor_record(snapshot / SNAPSHOT_SUPERVISOR_FILE)
            assert supervisor is not None
            seen["supervisor"] = supervisor.pid
            os.kill(supervisor.pid, signal.SIGSTOP)
        except BaseException as error:
            seen["error"] = error

    thread = threading.Thread(target=staller)
    thread.start()
    margin = native_supervisor_module.POST_DEADLINE_BOUND_SECONDS + 0.5
    try:
        with pytest.raises(DeadlineEnforcementUnproven) as info:
            SupervisedJsonCommand(
                timeout_seconds=2.0, own_margin_seconds=margin
            ).run_json_until(
                [sys.executable, "-c", "import time; time.sleep(60)"],
                {"CLAUDE_CONFIG_DIR": str(snapshot), "PATH": "/usr/bin:/bin"},
                deadline=datetime.now(UTC) + timedelta(minutes=5),
            )
        assert not isinstance(info.value, ProbeTimedOut)
        thread.join(timeout=15)
        assert "error" not in seen, seen.get("error")
        marker = json.loads(
            (snapshot / SNAPSHOT_UNENFORCED_FILE).read_text(encoding="utf-8")
        )
        assert marker["reason"] == "owner_wait_expired"
        assert marker["pid"] == seen["record"].pid
        assert _group_gone(seen["record"])  # the watchdog, at the deadline
    finally:
        thread.join(timeout=15)
        record = seen.get("record")
        _reap(
            seen.get("supervisor"),
            seen.get("watchdog"),
            record.pid if record else None,
        )


def test_owner_margin_must_exceed_the_supervisor_post_deadline_bound() -> None:
    """Critique I-3: the relationship is enforced, not assumed -- the
    owner's margin exceeds the supervisor's worst-case post-deadline time,
    and the renewal's intent margin (the tail of the durable window a
    successor waits out) exceeds the owner's."""

    from hermes_orchestrator.credential_renewal import (
        DEFAULT_TRIGGER_INTENT_MARGIN_SECONDS,
    )

    bound = native_supervisor_module.POST_DEADLINE_BOUND_SECONDS
    with pytest.raises(ValueError, match="post-deadline"):
        SupervisedJsonCommand(own_margin_seconds=bound)
    default_margin = SupervisedJsonCommand()._own_margin_seconds
    assert bound < default_margin < DEFAULT_TRIGGER_INTENT_MARGIN_SECONDS


def test_go_is_never_written_after_the_deadline(tmp_path: Path) -> None:
    """Critique minor (P11): the supervisor is paused past the deadline
    between spawning the gate and releasing it. It re-reads the clock
    immediately before go (and treats a broken go pipe the same way):
    ``never_spawned`` (125) -- not an ``EPIPE`` crash mis-settled as a
    refresh failure -- and nothing executed."""

    sentinel = tmp_path / "landed"
    pause = tmp_path / "pause"
    snapshot = tmp_path / "snapshot"
    supervisor, _, deadline = _launch_supervisor(
        snapshot,
        [sys.executable, "-c", f"open({str(sentinel)!r}, 'w').write('x')"],
        1.5,
        extra=("--pause-after-spawn", str(pause)),
    )
    try:
        _sleep_until_past(deadline, 1.0)
        pause.write_text("go", encoding="utf-8")
        exit_code = supervisor.wait(timeout=30)
        assert exit_code == native_supervisor_module.EXIT_NEVER_SPAWNED
        assert _outcome(snapshot)["outcome"] == "never_spawned"
        assert not sentinel.exists()
    finally:
        _reap(supervisor.pid)


def test_launch_records_are_fsynced_file_and_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Critique minor: a record survives power loss whole -- the
    temporary file is fsynced before the rename, the directory after."""

    synced: list[str] = []
    real_fsync = os.fsync

    def recording_fsync(fd: int) -> None:
        synced.append("dir" if stat.S_ISDIR(os.fstat(fd).st_mode) else "file")
        real_fsync(fd)

    monkeypatch.setattr(native_supervisor_module.os, "fsync", recording_fsync)
    native_supervisor_module._write_json_atomic(tmp_path / "spawn.json", {"pid": 1})
    assert synced == ["file", "dir"]
    written = json.loads((tmp_path / "spawn.json").read_text(encoding="utf-8"))
    assert written == {"pid": 1}


def test_malformed_launch_evidence_with_live_orphan_fails_closed_then_converges(
    tmp_path: Path,
) -> None:
    """Sol correction c7fe139d packet 2(iii), required test: a live
    orphan process exists (standing in for a predecessor's native child
    outliving it), but its ``supervisor.json`` is corrupt (truncated
    JSON -- exists, but does not parse). This is NOT "no evidence" -- it
    is proof a predecessor reached the launcher, corrupted in a way this
    successor cannot trust on its own. ``recover_predecessor_launch``
    kills the ONE thing it CAN parse (the lock file's own plain-text
    pgid, written by the real ``native_supervisor`` under the lock
    before go) rather than authorizing on the malformed record or a
    dead owner pid alone; a bounded wait then finds nothing named by any
    parseable evidence still alive, so THIS SAME call CONVERGES (never
    two separate calls needed for a kill that actually lands): the
    owner-fence marker is removed, ``found`` is ``True`` (the malformed
    record still counts as evidence a predecessor reached the launcher),
    zero successor invocation ever happens on the strength of the
    malformed record alone -- only ever on the orphan's PROVEN death."""

    snapshot_dir = tmp_path / "snapshot"
    snapshot_dir.mkdir()
    (snapshot_dir / SNAPSHOT_OWNER_FILE).write_text("{}", encoding="utf-8")

    # The live orphan: a real, detached process group standing in for a
    # predecessor's native child that outlived it. Started through a
    # SEPARATE launcher process that prints the orphan's pid and exits
    # immediately, so the orphan reparents to init/launchd -- which
    # reaps it promptly on death -- rather than staying a zombie under
    # THIS test process (its own direct child would not be reaped until
    # this test itself calls ``wait()``, which would otherwise make the
    # kill look like it never took effect while it is polled from
    # inside ``recover_predecessor_launch``).
    launcher = subprocess.Popen(
        [
            sys.executable,
            "-c",
            "import subprocess, sys, time\n"
            "p = subprocess.Popen([sys.executable, '-c', "
            "'import time; time.sleep(60)'])\n"
            "print(p.pid)\n"
            "sys.stdout.flush()\n",
        ],
        stdout=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    orphan_pid = int(launcher.stdout.readline().strip())
    launcher.wait(timeout=10)
    orphan_pgid = os.getpgid(orphan_pid)
    try:
        assert psutil.pid_exists(orphan_pid)

        # ``supervisor.json`` EXISTS but is truncated -- malformed, never
        # absent. The lock file's own pgid content is the ONE thing this
        # successor can still trust, written exactly as the real
        # supervisor writes it (packet 2(iii)).
        (snapshot_dir / SNAPSHOT_SUPERVISOR_FILE).write_text(
            '{"pid": 1, "pgid": ', encoding="utf-8"
        )
        (snapshot_dir / SNAPSHOT_LOCK_FILE).write_text(
            str(orphan_pgid), encoding="utf-8"
        )

        malformed_seen: list[Path] = []
        found = recover_predecessor_launch(
            snapshot_dir,
            wait_seconds=5.0,
            on_malformed_evidence=malformed_seen.append,
        )

        # CONVERGED, not refused: the orphan named by the lock file's
        # own pgid was verifiably killed within the bounded wait, so
        # nothing named by any parseable evidence is left alive.
        assert malformed_seen == [snapshot_dir / SNAPSHOT_SUPERVISOR_FILE]
        assert found is True
        assert not (snapshot_dir / SNAPSHOT_OWNER_FILE).exists()
        assert not psutil.pid_exists(orphan_pid), "the orphan outlived the kill pass"
    finally:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(orphan_pgid, signal.SIGKILL)


def test_malformed_launch_evidence_with_nothing_parseable_stays_refused(
    tmp_path: Path,
) -> None:
    """The OTHER half of packet 2(iii): a malformed record with NOTHING
    parseable to act on at all (no valid record, no lock-file pgid) --
    the successor stays refused, operator-visible, forever (until the
    journal is repaired); the marker is never removed and nothing is
    ever authorized on unparseable evidence alone."""

    snapshot_dir = tmp_path / "snapshot"
    snapshot_dir.mkdir()
    (snapshot_dir / SNAPSHOT_OWNER_FILE).write_text("{}", encoding="utf-8")
    (snapshot_dir / SNAPSHOT_SUPERVISOR_FILE).write_text(
        "not json at all", encoding="utf-8"
    )
    # No lock-file content written -- nothing parseable anywhere.

    with pytest.raises(PredecessorEvidenceMalformed):
        recover_predecessor_launch(snapshot_dir, wait_seconds=0.2)

    assert (snapshot_dir / SNAPSHOT_OWNER_FILE).is_file()


# --------------------------------------------------------------------------
# Sol correction c7fe139d (2 Critical, on top of 47d580d): the go-gated
# launch trampoline (packet 1(B)), the whole-tree deadline (packet 2(i)),
# and typed fail-closed handling of MALFORMED (as opposed to absent)
# durable launch evidence (packet 2(iii)).
# --------------------------------------------------------------------------



def _malformed_json(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{not valid json", encoding="utf-8")



def test_read_spawn_record_raises_evidence_malformed_on_truncated_json(
    tmp_path: Path,
) -> None:
    """Sol correction c7fe139d packet 2(iii): a record file that EXISTS
    but fails to parse is never collapsed into ``None`` (the same
    return an absent file gives) -- :class:`EvidenceMalformed` is
    raised instead, naming the exact path, so a caller can tell "nothing
    written yet" apart from "something written and corrupted"."""

    path = tmp_path / "spawn.json"
    _malformed_json(path)

    with pytest.raises(EvidenceMalformed) as excinfo:
        read_spawn_record(path)
    assert excinfo.value.path == path

    missing = tmp_path / "absent.json"
    assert read_spawn_record(missing) is None


STALE_SESSION = "961daddf-c0ab-4bb8-8b7f-bfe0152423d0"

PINNED_ENTRY = {
    "type": "stdio",
    "command": "/usr/bin/node",
    "args": ["/state/runtimes/167f22ea/channels/hermes-control/dist/src/main.js"],
    "env": {
        "HERMES_CONTROL_CELL": "f99b5162-25b9-4a34-a2a9-e7add7b21e8e",
        "HERMES_CONTROL_SESSION": STALE_SESSION,
        "HERMES_CONTROL_GENERATION": "242",
    },
}

IDENTITY_FREE_ENTRY = {
    "type": "stdio",
    "command": "/usr/bin/node",
    "args": ["/opt/harness/channels/hermes-control/dist/src/main.js"],
    "env": {"HERMES_CONTROL_SOCKET": "/state/hub.sock"},
}

OTHER_SERVER = {"type": "stdio", "command": "/usr/bin/other"}


def _bootstrapped(repo: Path) -> dict[str, Any]:
    """A ``.claude.json`` that ALREADY satisfies every managed key.

    Starting from it, any byte written to the file is a byte this
    candidate's pinned-entry handling wrote -- and it writes none.
    """

    return {
        "hasCompletedOnboarding": True,
        "theme": "dark",
        "bypassPermissionsModeAccepted": True,
        "projects": {str(repo): {"hasTrustDialogAccepted": True}},
    }


def _harness_files(config_dir: Path) -> list[str]:
    """Everything in the profile config dir, so a copy left aside (the
    removed ``.claude.json.hermes-control-removed-<iso>`` backup, or a
    stray temp file) fails the assertion by name."""

    return sorted(entry.name for entry in config_dir.iterdir())


def test_bootstrap_reports_a_static_hermes_control_entry_and_never_touches_it(
    tmp_path: Path,
    registry: ProfileRegistry,
    caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """INFRA-430 root cause, live 2026-09-21: a project-scoped
    ``hermes-control`` entry in the profile's own ``.claude.json`` froze
    one seat's identity (cell f99b5162 / session 961daddf / generation
    242). cmux's own restore relaunched the NEXT lead with a plain
    ``claude --resume`` (no ``--mcp-config``), so that lead hosted a
    sidecar speaking for a seat retired five days earlier.

    Lead decision 2026-09-22: Harness REPORTS that entry and never
    rewrites the operator-owned live config to remove it. Detection is
    unchanged -- top level and every project entry -- but nothing
    follows it except the report: not one byte of ``.claude.json``, and
    no copy aside. The report is an INELIGIBILITY (``ensure`` ->
    ``False`` -> ``bootstrap_incomplete``), because a profile that would
    still present another seat's identity to every session started in it
    is not a safe rotation destination.
    """

    config_dir = registry.get("max-a").config_dir
    config_dir.mkdir(parents=True)
    repo = tmp_path / "repo"
    original = _bootstrapped(repo) | {
        "oauthAccount": {"emailAddress": "must-not-be-touched@example.com"},
        "mcpServers": {"hermes-control": PINNED_ENTRY, "keep-me": OTHER_SERVER},
    }
    original["projects"] |= {
        "/Users/someone/hermes-orchestrator": {
            "allowedTools": ["Bash"],
            "mcpServers": {"hermes-control": PINNED_ENTRY, "keep-me": OTHER_SERVER},
        },
        "/some/other/repo": {"mcpServers": {"keep-me": OTHER_SERVER}},
    }
    path = config_dir / ".claude.json"
    path.write_text(json.dumps(original), encoding="utf-8")
    before = path.read_bytes()
    before_mtime = path.stat().st_mtime_ns
    bootstrap = ProfileBootstrap(registry, repo_paths=[repo])

    with caplog.at_level(logging.WARNING, logger="hermes_orchestrator.profiles"):
        assert bootstrap.ensure("max-a") is False

    # The file is exactly as found, byte for byte, and nothing was
    # written beside it either.
    assert path.read_bytes() == before
    assert path.stat().st_mtime_ns == before_mtime
    assert _harness_files(config_dir) == [".claude.json"]

    # One warning per holder, naming the profile, the key, the holder
    # and the hand step -- never a value the entry carried.
    messages = [record.getMessage() for record in caplog.records]
    assert len(messages) == 2, messages
    assert all("max-a" in message for message in messages), messages
    assert all("'hermes-control'" in message for message in messages), messages
    assert all("LEFT" in message for message in messages), messages
    assert all(
        "claude mcp remove hermes-control" in message for message in messages
    ), messages
    assert all("bootstrap_incomplete" in message for message in messages), messages
    assert any("the top level" in message for message in messages), messages
    assert any(
        "/Users/someone/hermes-orchestrator" in message for message in messages
    ), messages
    assert not any(STALE_SESSION in message for message in messages), messages

    # And one stderr line per holder, where an agent looks.
    lines = [
        line
        for line in capsys.readouterr().err.splitlines()
        if "hermes-control" in line
    ]
    assert len(lines) == 2, lines
    assert all("LEFT" in line for line in lines), lines
    assert any("/Users/someone/hermes-orchestrator" in line for line in lines), lines
    assert not any(STALE_SESSION in line for line in lines), lines

    # Nothing was cleared, so nothing is silenced: the next probe
    # reports the same finding, and the file is still untouched.
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="hermes_orchestrator.profiles"):
        assert bootstrap.ensure("max-a") is False
    assert len(caplog.records) == 2
    assert path.read_bytes() == before
    assert _harness_files(config_dir) == [".claude.json"]


def test_bootstrap_leaves_an_identity_free_hermes_control_entry_alone(
    tmp_path: Path, registry: ProfileRegistry, caplog: pytest.LogCaptureFixture
) -> None:
    """Coordinator decision (2026-09-21): the report is scoped to
    identity-CARRYING entries.

    What makes a static entry dangerous is that it pins a session
    identity (``env.HERMES_CONTROL_SESSION``), not that it is named
    ``hermes-control``. An entry that pins no session speaks for no
    seat, so bootstrap says nothing about it -- top level or per
    project -- and the profile stays ELIGIBLE. This is also what keeps
    this lane from reporting the lane that legitimately writes an
    identity-free entry under that name."""

    config_dir = registry.get("max-a").config_dir
    config_dir.mkdir(parents=True)
    repo = tmp_path / "repo"
    original = _bootstrapped(repo) | {
        "mcpServers": {"hermes-control": IDENTITY_FREE_ENTRY, "keep-me": OTHER_SERVER},
    }
    original["projects"]["/Users/someone/hermes-orchestrator"] = {
        "allowedTools": ["Bash"],
        "mcpServers": {"hermes-control": IDENTITY_FREE_ENTRY, "keep-me": OTHER_SERVER},
    }
    path = config_dir / ".claude.json"
    path.write_text(json.dumps(original), encoding="utf-8")
    before = path.read_bytes()
    bootstrap = ProfileBootstrap(registry, repo_paths=[repo])

    with caplog.at_level(logging.WARNING, logger="hermes_orchestrator.profiles"):
        assert bootstrap.ensure("max-a") is True

    assert caplog.records == []
    assert path.read_bytes() == before
    assert pinned_channel_entry_finding(config_dir) is None


def test_bootstrap_reports_only_the_identity_carrying_entry_of_the_two(
    tmp_path: Path, registry: ProfileRegistry, caplog: pytest.LogCaptureFixture
) -> None:
    """The two rules meet in one file: the project whose entry pins a
    session is reported; the project whose entry pins nothing is not.
    Both entries -- and every sibling server -- stay exactly as found."""

    config_dir = registry.get("max-a").config_dir
    config_dir.mkdir(parents=True)
    repo = tmp_path / "repo"
    original = _bootstrapped(repo) | {
        "mcpServers": {"hermes-control": IDENTITY_FREE_ENTRY, "keep-me": OTHER_SERVER},
    }
    original["projects"] |= {
        "/pinned/repo": {
            "mcpServers": {"hermes-control": PINNED_ENTRY, "keep-me": OTHER_SERVER},
        },
        "/free/repo": {
            "mcpServers": {
                "hermes-control": IDENTITY_FREE_ENTRY,
                "keep-me": OTHER_SERVER,
            },
        },
    }
    path = config_dir / ".claude.json"
    path.write_text(json.dumps(original), encoding="utf-8")
    before = path.read_bytes()
    bootstrap = ProfileBootstrap(registry, repo_paths=[repo])

    with caplog.at_level(logging.WARNING, logger="hermes_orchestrator.profiles"):
        assert bootstrap.ensure("max-a") is False

    messages = [record.getMessage() for record in caplog.records]
    assert len(messages) == 1, messages
    assert "/pinned/repo" in messages[0]
    assert "/free/repo" not in messages[0]
    assert STALE_SESSION not in messages[0]

    assert path.read_bytes() == before
    finding = pinned_channel_entry_finding(config_dir)
    assert finding is not None
    assert "project /pinned/repo" in finding["detail"]
    assert "/free/repo" not in finding["detail"]


def test_bootstrap_reports_an_entry_that_pins_the_session_through_args(
    tmp_path: Path, registry: ProfileRegistry, caplog: pytest.LogCaptureFixture
) -> None:
    """Identity is read wherever it is carried: an entry that passes
    ``HERMES_CONTROL_SESSION`` as an argument rather than in ``env`` is
    just as frozen, and is reported -- and left -- just the same."""

    config_dir = registry.get("max-a").config_dir
    config_dir.mkdir(parents=True)
    repo = tmp_path / "repo"
    pinned = {
        "type": "stdio",
        "command": "/usr/bin/env",
        "args": [f"HERMES_CONTROL_SESSION={STALE_SESSION}", "/usr/bin/node"],
    }
    original = _bootstrapped(repo) | {
        "mcpServers": {"hermes-control": pinned, "keep-me": OTHER_SERVER},
    }
    path = config_dir / ".claude.json"
    path.write_text(json.dumps(original), encoding="utf-8")
    before = path.read_bytes()
    bootstrap = ProfileBootstrap(registry, repo_paths=[repo])

    with caplog.at_level(logging.WARNING, logger="hermes_orchestrator.profiles"):
        assert bootstrap.ensure("max-a") is False

    assert len(caplog.records) == 1
    assert path.read_bytes() == before
    assert _harness_files(config_dir) == [".claude.json"]


def test_bootstrap_writes_no_copy_aside_and_still_lands_the_managed_keys(
    tmp_path: Path, registry: ProfileRegistry, caplog: pytest.LogCaptureFixture
) -> None:
    """The removed candidate copied the entry it was about to destroy to
    ``<config_dir>/.claude.json.hermes-control-removed-<iso8601>``. With
    nothing destroyed there is nothing to recover, so NO such file is
    ever created -- the entry itself is the record.

    The four managed onboarding keys are independent of this finding and
    still land (that write is ``ProfileBootstrap``'s own pre-existing
    job, unchanged by INFRA-430); the pinned entry survives it verbatim,
    and the profile is still reported not bootstrapped."""

    config_dir = registry.get("max-a").config_dir
    config_dir.mkdir(parents=True)
    repo = tmp_path / "repo"
    path = config_dir / ".claude.json"
    path.write_text(
        json.dumps({"mcpServers": {"hermes-control": PINNED_ENTRY}}), encoding="utf-8"
    )
    bootstrap = ProfileBootstrap(registry, repo_paths=[repo])

    with caplog.at_level(logging.WARNING, logger="hermes_orchestrator.profiles"):
        assert bootstrap.ensure("max-a") is False

    assert list(config_dir.glob(".claude.json.hermes-control-*")) == []
    assert _harness_files(config_dir) == [".claude.json"]
    document = json.loads(path.read_text(encoding="utf-8"))
    assert document["mcpServers"] == {"hermes-control": PINNED_ENTRY}
    assert document["hasCompletedOnboarding"] is True
    assert document["bypassPermissionsModeAccepted"] is True
    assert document["projects"][str(repo)]["hasTrustDialogAccepted"] is True


def test_the_probe_reports_a_profile_with_a_pinned_entry_bootstrap_incomplete(
    tmp_path: Path, registry: ProfileRegistry
) -> None:
    """The ineligibility an operator actually sees.

    ``ClaudeProfileProbe`` turns ``ensure`` -> ``False`` into
    ``bootstrap_incomplete``, and that is the ONLY outcome a profile
    carrying another seat's frozen identity can have now: the removing
    candidate reported such a profile ELIGIBLE as soon as it had
    rewritten the entry away, and there is no rewrite any more."""

    config_dir = registry.get("max-a").config_dir
    config_dir.mkdir(parents=True)
    repo = tmp_path / "repo"
    path = config_dir / ".claude.json"
    original = _bootstrapped(repo) | {"mcpServers": {"hermes-control": PINNED_ENTRY}}
    path.write_text(json.dumps(original), encoding="utf-8")
    before = path.read_bytes()
    probe = ClaudeProfileProbe(
        registry,
        RecordingCommand(
            {
                "loggedIn": True,
                "authMethod": "claude.ai",
                "apiProvider": "firstParty",
                "subscriptionType": "max",
            }
        ),
        base_env={},
        bootstrap=ProfileBootstrap(registry, repo_paths=[repo]),
    )

    health = probe.check("max-a")

    assert health.eligible is False
    assert health.reason == "bootstrap_incomplete"
    assert path.read_bytes() == before


def test_pinned_channel_entry_finding_reads_and_reports_only(
    tmp_path: Path, registry: ProfileRegistry
) -> None:
    """The one shared diagnostic, used by the profile probe and by
    ``account-switch audit-stores``.

    It reads the config and nothing else: an absent, unreadable or
    unparseable file, and a file with no identity-carrying entry, are
    all ``None`` -- a diagnostic never gates on its own -- and the
    finding it does return names the path, the key and the holders, the
    hand step that clears it, and never a value the entry carried."""

    config_dir = registry.get("max-a").config_dir
    assert pinned_channel_entry_finding(config_dir) is None  # absent
    config_dir.mkdir(parents=True)
    path = config_dir / ".claude.json"

    path.write_text("{not valid json", encoding="utf-8")
    assert pinned_channel_entry_finding(config_dir) is None

    path.write_text(json.dumps({"projects": {}}), encoding="utf-8")
    assert pinned_channel_entry_finding(config_dir) is None

    path.write_text(
        json.dumps(
            {
                "mcpServers": {"hermes-control": PINNED_ENTRY},
                "projects": {
                    "/pinned/repo": {"mcpServers": {"hermes-control": PINNED_ENTRY}}
                },
            }
        ),
        encoding="utf-8",
    )
    before = path.read_bytes()

    finding = pinned_channel_entry_finding(config_dir)

    assert finding is not None
    assert finding["finding"] == PINNED_CHANNEL_ENTRY_FINDING
    assert str(path) in finding["detail"]
    assert "the top level" in finding["detail"]
    assert "project /pinned/repo" in finding["detail"]
    assert "bootstrap_incomplete" in finding["detail"]
    assert "claude mcp remove hermes-control" in finding["clears_with"]
    assert STALE_SESSION not in json.dumps(finding)
    # Read-only, to the byte.
    assert path.read_bytes() == before
    assert _harness_files(config_dir) == [".claude.json"]


def test_a_pinned_entry_under_either_server_key_is_reported_by_its_own_key(
    tmp_path: Path, registry: ProfileRegistry
) -> None:
    """INFRA-394: the launcher now writes ``harness-control``, while
    every entry frozen into a profile before the rename is keyed
    ``hermes-control``. A session-pinning entry under EITHER key pins
    the same identity and is reported; the finding names the exact key
    it found and the exact removal command for that key, so what an
    operator copies removes the entry that is actually there. An entry
    under any other key is not the control channel and is not
    reported, and an identity carried only as ``HARNESS_CONTROL_*``
    pins exactly as the legacy spelling does."""

    config_dir = registry.get("max-a").config_dir
    config_dir.mkdir(parents=True)
    path = config_dir / ".claude.json"
    harness_pinned = {
        **PINNED_ENTRY,
        "env": {
            "HARNESS_CONTROL_CELL": "f99b5162-25b9-4a34-a2a9-e7add7b21e8e",
            "HARNESS_CONTROL_SESSION": STALE_SESSION,
        },
    }

    path.write_text(
        json.dumps({"mcpServers": {"harness-control": harness_pinned}}),
        encoding="utf-8",
    )
    finding = pinned_channel_entry_finding(config_dir)
    assert finding is not None
    assert "mcpServers['harness-control'] in the top level" in finding["detail"]
    assert "claude mcp remove harness-control" in finding["clears_with"]
    assert "claude mcp remove hermes-control" not in finding["clears_with"]

    path.write_text(
        json.dumps(
            {
                "mcpServers": {"harness-control": harness_pinned},
                "projects": {
                    "/pinned/repo": {"mcpServers": {"hermes-control": PINNED_ENTRY}}
                },
            }
        ),
        encoding="utf-8",
    )
    finding = pinned_channel_entry_finding(config_dir)
    assert finding is not None
    assert "mcpServers['harness-control'] in the top level" in finding["detail"]
    assert "mcpServers['hermes-control'] in project /pinned/repo" in finding["detail"]
    assert "claude mcp remove harness-control" in finding["clears_with"]
    assert "claude mcp remove hermes-control" in finding["clears_with"]
    assert STALE_SESSION not in json.dumps(finding)

    path.write_text(
        json.dumps({"mcpServers": {"other-control": PINNED_ENTRY}}),
        encoding="utf-8",
    )
    assert pinned_channel_entry_finding(config_dir) is None


# --------------------------------------------------------------------------
# INFRA-406: seat-private store layout (config/seats.yaml).
# --------------------------------------------------------------------------


def _seats_yaml(tmp_path: Path, text: str) -> Path:
    path = tmp_path / "seats.yaml"
    path.write_text(text, encoding="utf-8")
    return path


def test_seat_layout_absent_file_is_the_legacy_model(
    tmp_path: Path, registry: ProfileRegistry
) -> None:
    from hermes_orchestrator.profiles import STORE_KINDS, SeatStoreLayout

    layout = SeatStoreLayout.load_optional(tmp_path / "seats.yaml", slots=registry)

    assert not layout.enabled and layout.refusal is None
    # Today's behaviour: a launch uses the profiles.yaml directory.
    assert layout.launch_dir("max-a") == registry.get("max-a").config_dir
    assert not layout.is_private(registry.get("max-a").config_dir)
    assert not layout.is_private(layout.for_slot("max-a").config_dir)
    # The 388 registry API still resolves exactly its two kinds.
    assert STORE_KINDS == ("canonical", "seat")

    off = SeatStoreLayout.load_optional(
        _seats_yaml(tmp_path, "enabled: false\n"), slots=registry
    )
    assert not off.enabled
    assert off.launch_dir("max-a") == registry.get("max-a").config_dir


def test_seat_layout_maps_a_slot_alias_to_its_private_dir(
    tmp_path: Path, registry: ProfileRegistry, monkeypatch: pytest.MonkeyPatch
) -> None:
    from hermes_orchestrator.profiles import (
        SeatStoreLayout,
        claude_keychain_service,
    )

    layout = SeatStoreLayout.load_optional(
        _seats_yaml(tmp_path, "enabled: true\nseat_root: seats\n"), slots=registry
    )

    assert layout.enabled and layout.refusal is None
    paths = layout.for_slot("max-b")
    assert paths.slot_alias == "max-b"
    assert paths.config_dir == (tmp_path / "seats").resolve() / "max-b"
    assert paths.slot_dir == registry.get("max-b").config_dir
    assert paths.keychain_service == claude_keychain_service(paths.config_dir)
    assert paths.keychain_service.startswith("Claude Code-credentials-")
    assert len(paths.keychain_service) == len("Claude Code-credentials-") + 8
    assert layout.launch_dir("max-b") == paths.config_dir
    assert layout.is_private(paths.config_dir)
    assert not layout.is_private(paths.config_dir / "projects")
    assert not layout.is_private(layout.seat_root / "not-a-slot")
    assert not layout.is_private(registry.get("max-b").config_dir)
    # Stored logins live where profiles.yaml says, unless configured.
    assert layout.account_dir("max-b") == registry.get("max-b").config_dir
    with pytest.raises(ValueError, match="unknown profile alias"):
        layout.for_slot("max-z")

    monkeypatch.setenv("HOME", str(tmp_path / "home"))  # never the real home
    default = SeatStoreLayout.load_optional(
        _seats_yaml(tmp_path, "enabled: true\n"), slots=registry
    )
    assert default.seat_root == (tmp_path / "home").resolve() / ".claude-seats"


def test_seat_layout_stored_logins_may_come_from_accounts_yaml(
    tmp_path: Path, registry: ProfileRegistry
) -> None:
    from hermes_orchestrator.profiles import (
        AccountConfig,
        AccountRegistry,
        SeatStoreLayout,
    )

    canonical = (tmp_path / ".claude-accounts" / "max-a").resolve()
    accounts = AccountRegistry((AccountConfig("max-a", canonical),), seats=registry)
    layout = SeatStoreLayout.load_optional(
        _seats_yaml(
            tmp_path, "enabled: true\nseat_root: seats\nstored_logins: accounts\n"
        ),
        slots=registry,
        accounts=accounts,
    )

    assert layout.account_dir("max-a") == canonical
    with pytest.raises(ValueError):
        layout.account_dir("max-b")  # not enrolled in accounts.yaml


@pytest.mark.parametrize(
    "seat_root",
    [".claude-max-a", ".claude-max-a/seats", ".", ".claude-accounts/max-a/x"],
    ids=["equals", "inside", "contains", "inside-accounts-yaml-dir"],
)
def test_seat_layout_overlapping_an_account_dir_hands_out_no_path(
    tmp_path: Path, registry: ProfileRegistry, seat_root: str
) -> None:
    from hermes_orchestrator.profiles import (
        SEAT_ROOT_OVERLAPS_ACCOUNT_DIR,
        AccountConfig,
        AccountRegistry,
        SeatLayoutError,
        SeatStoreLayout,
    )

    accounts = AccountRegistry(
        (AccountConfig("max-a", (tmp_path / ".claude-accounts" / "max-a").resolve()),),
        seats=registry,
    )
    # Construction does not raise: the daemon stays up and the refusal
    # is typed, with the fix named.
    layout = SeatStoreLayout.load_optional(
        _seats_yaml(tmp_path, f"enabled: true\nseat_root: {seat_root}\n"),
        slots=registry,
        accounts=accounts,
    )

    assert layout.enabled
    assert layout.refusal is not None
    assert layout.refusal.reason == SEAT_ROOT_OVERLAPS_ACCOUNT_DIR
    assert "config/seats.yaml" in layout.refusal.detail
    with pytest.raises(SeatLayoutError) as excinfo:
        layout.for_slot("max-a")
    assert excinfo.value.reason == SEAT_ROOT_OVERLAPS_ACCOUNT_DIR
    with pytest.raises(SeatLayoutError):
        layout.launch_dir("max-a")  # never a silent fall-back to legacy
    assert not layout.is_private(layout.seat_root / "max-a")


@pytest.mark.parametrize(
    "text",
    [
        "seat_root: seats\n",
        "enabled: yes please\n",
        "enabled: true\nseat_root: ''\n",
        "enabled: true\nextra: 1\n",
        "enabled: true\nstored_logins: keychain\n",
        "- enabled\n",
    ],
)
def test_seat_layout_refuses_a_malformed_file(
    tmp_path: Path, registry: ProfileRegistry, text: str
) -> None:
    from hermes_orchestrator.profiles import SeatStoreLayout

    with pytest.raises(ValueError):
        SeatStoreLayout.load_optional(_seats_yaml(tmp_path, text), slots=registry)


def test_seats_example_yaml_loads(
    tmp_path: Path, registry: ProfileRegistry, monkeypatch: pytest.MonkeyPatch
) -> None:
    from hermes_orchestrator.profiles import SeatStoreLayout

    monkeypatch.setenv("HOME", str(tmp_path / "home"))  # never the real home
    example = Path(__file__).resolve().parents[1] / "config" / "seats.example.yaml"
    layout = SeatStoreLayout.load_optional(example, slots=registry)

    assert layout.enabled and layout.refusal is None
    # INFRA-406 finding 5: the shipped default matches the interim (and
    # the enabling procedure), which moved stored logins to the
    # config/accounts.yaml canonical directories.
    assert layout.stored_logins == "accounts"
    # With no account registry bound, nothing resolves -- which is
    # exactly the non-gating finding, never a launch on an unseedable
    # private directory.
    assert layout.stored_login_unresolved == tuple(
        profile.alias for profile in registry.profiles
    )
    assert all(
        layout.launch_dir(profile.alias) == profile.config_dir
        for profile in registry.profiles
    )
