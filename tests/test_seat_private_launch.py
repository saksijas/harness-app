"""INFRA-406 S1: seats launch from their own config directory.

Every test runs in ``tmp_path`` against an in-memory credential-store
double whose values are obviously fake. No real config directory, no
Keychain, no ``claude`` binary and no account switch is ever reached.
"""

from __future__ import annotations

import asyncio
import json
import threading
from collections.abc import Iterator, Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from hermes_orchestrator.cmux_surfaces import (
    CmuxLeadSeater,
    CmuxSurfaceBindings,
    RegistryProfileDirectory,
)
from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventInput, EventStore
from hermes_orchestrator.profiles import (
    SEAT_ROOT_OVERLAPS_ACCOUNT_DIR,
    SEATS_CONFIG_INVALID,
    SEATS_STORED_LOGIN_UNRESOLVED,
    AccountRegistry,
    ProfileRegistry,
    load_launch_profiles,
    registry_for_launch,
    seats_config_finding,
)
from hermes_orchestrator.seat_capacity import prove_seat_root
from hermes_orchestrator.seat_store import (
    SEEDED_EVENT,
    SeedResult,
    SeedStatus,
    build_seat_store_seed,
    launch_seeder,
)
from tests.test_cmux_surfaces import LEAD, SESSION, FakePort, demo_seat
from tests.test_seat_capacity import (
    _authorize_default_seat,
    _live_root,
    _which_for,
    seed_cell,
    seed_profile_lease,
)

NOW = datetime(2026, 9, 21, 12, 0, tzinfo=UTC)

FAKE_ACCESS = "fake-access-token-a1"
FAKE_REFRESH = "fake-refresh-grant-a"
FAKE_UUID = "fake-account-uuid-a"
FAKE_EMAIL = "fake-person@example.invalid"
SECRET_LOOKING = (FAKE_ACCESS, FAKE_REFRESH, FAKE_UUID, FAKE_EMAIL)

ALIASES = ("max-a", "max-b")
#: The four slots ``tests.test_runtime.active_repo`` configures.
RUNTIME_ALIASES = ("max-a", "max-b", "max-c", "max-d")


def _login(access: str = FAKE_ACCESS, refresh: str | None = FAKE_REFRESH) -> dict:
    credential: dict[str, Any] = {
        "accessToken": access,
        "expiresAt": 1_790_000_000_000,
        "subscriptionType": "max",
    }
    if refresh is not None:
        credential["refreshToken"] = refresh
        credential["refreshTokenExpiresAt"] = 1_800_000_000_000
    return credential


class FakeStore:
    """In-memory ``CredentialStorePort`` double. Any mutating call aimed
    outside the seat root is a test failure: a stored login is read
    only."""

    def __init__(self, seat_root: Path, initial: Mapping[Path, dict[str, Any]]) -> None:
        self._seat_root = seat_root
        self.items: dict[str, dict[str, Any]] = {
            str(path): dict(value) for path, value in initial.items()
        }
        self.write_calls: list[str] = []

    def read(self, config_dir: Path) -> dict[str, Any] | None:
        value = self.items.get(str(config_dir))
        return dict(value) if value is not None else None

    def write_access_only(
        self, config_dir: Path, credential: Mapping[str, Any]
    ) -> None:
        assert Path(config_dir).is_relative_to(self._seat_root), (
            "a seed wrote outside the seat root"
        )
        self.items[str(config_dir)] = {
            key: value
            for key, value in credential.items()
            if key not in ("refreshToken", "refreshTokenExpiresAt")
        }
        self.write_calls.append(str(config_dir))


def write_config(
    tmp_path: Path, *, seats: str | None = None, accounts: bool = False
) -> Path:
    """``config/profiles.yaml`` for two slots, plus optional
    ``seats.yaml``/``accounts.yaml``. Returns the config directory."""

    config = tmp_path / "config"
    config.mkdir(exist_ok=True)
    lines = ["profiles:"]
    for alias in ALIASES:
        directory = tmp_path / alias
        directory.mkdir(exist_ok=True)
        (directory / "projects").mkdir(exist_ok=True)
        (directory / ".claude.json").write_text(
            json.dumps(
                {
                    "hasCompletedOnboarding": True,
                    "oauthAccount": {
                        "accountUuid": FAKE_UUID,
                        "emailAddress": FAKE_EMAIL,
                    },
                }
            ),
            encoding="utf-8",
        )
        lines.append(f"  - {{alias: {alias}, config_dir: {directory}}}")
    (config / "profiles.yaml").write_text("\n".join(lines) + "\n", encoding="utf-8")
    if accounts:
        entries = ["accounts:"]
        for alias in ALIASES:
            directory = tmp_path / "accounts" / alias
            directory.mkdir(parents=True, exist_ok=True)
            entries.append(f"  - {{alias: {alias}, config_dir: {directory}}}")
        (config / "accounts.yaml").write_text(
            "\n".join(entries) + "\n", encoding="utf-8"
        )
    if seats is not None:
        (config / "seats.yaml").write_text(seats, encoding="utf-8")
    return config


def enabled_seats(tmp_path: Path) -> str:
    return f"enabled: true\nseat_root: {tmp_path / 'seats'}\n"


@pytest.fixture
def database(tmp_path: Path) -> Iterator[Database]:
    value = Database.open(tmp_path / "state.db")
    try:
        yield value
    finally:
        value.close()


@pytest.fixture
def bindings(database: Database) -> CmuxSurfaceBindings:
    counter = iter(range(1, 100))
    return CmuxSurfaceBindings(
        database=database,
        events=EventStore(database),
        now=lambda: NOW,
        ids=lambda: f"binding-{next(counter)}",
    )


@pytest.fixture
def trusted_claude(tmp_path: Path) -> Path:
    """The one executable the seat-root proof trusts; never executed."""

    path = tmp_path / "trusted-bin" / "claude"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/sh\n", encoding="utf-8")
    return path


@pytest.fixture
def store(tmp_path: Path) -> FakeStore:
    return FakeStore(
        tmp_path / "seats",
        {tmp_path / alias: _login() for alias in ALIASES},
    )


# -- composition ---------------------------------------------------------


def test_absent_seats_yaml_is_exactly_todays_behaviour(tmp_path: Path) -> None:
    """The rollback state and the pre-INFRA-406 state are the same one:
    with no ``config/seats.yaml`` the composed registry IS the
    ``profiles.yaml`` registry, launch env and all."""

    config = write_config(tmp_path)
    plain = ProfileRegistry.load(config / "profiles.yaml")

    composed = load_launch_profiles(config / "profiles.yaml")

    assert not composed.layout.enabled
    assert composed.finding is None
    assert [
        (profile.alias, profile.config_dir, profile.legacy_config_dir)
        for profile in composed.registry.profiles
    ] == [(profile.alias, profile.config_dir, None) for profile in plain.profiles]
    assert composed.registry.launch_env("max-a", {}) == plain.launch_env("max-a", {})
    # The live-process proof therefore has exactly one acceptable dir.
    assert RegistryProfileDirectory(composed.registry).launch_dirs("max-a") == (
        tmp_path / "max-a",
    )


def test_seats_yaml_moves_every_slot_onto_its_own_directory(tmp_path: Path) -> None:
    config = write_config(tmp_path, seats=enabled_seats(tmp_path), accounts=True)

    composed = load_launch_profiles(config / "profiles.yaml")

    assert composed.layout.enabled and composed.finding is None
    private = tmp_path / "seats" / "max-a"
    assert composed.registry.get("max-a").config_dir == private
    assert composed.registry.get("max-a").legacy_config_dir == tmp_path / "max-a"
    assert composed.registry.launch_env("max-a", {})["CLAUDE_CONFIG_DIR"] == str(
        private
    )
    # The slot registry keeps naming the profiles.yaml directories, so
    # the seed still reads the stored login from the right place.
    assert composed.slots.get("max-a").config_dir == tmp_path / "max-a"
    assert composed.layout.account_dir("max-a") == tmp_path / "max-a"
    # There is no third store family: the private directory simply IS
    # the registered seat directory of INFRA-388's two kinds.
    accounts = AccountRegistry.load(
        config / "accounts.yaml", seats=composed.registry
    )
    assert accounts.kind_of(private) == "seat"
    assert accounts.kind_of(tmp_path / "accounts" / "max-a") == "canonical"
    assert accounts.config_dir("seat", "max-a") == private


def test_an_unusable_seats_yaml_never_gates_a_launch(tmp_path: Path) -> None:
    """Both unusable states -- a malformed file and a seat_root that
    overlaps an account directory -- leave every seat launching from its
    profiles.yaml directory (the previous, working behaviour) and report
    one non-gating finding in the same shape as the stored-login one."""

    config = write_config(tmp_path, seats="enabled: yes-please\n")
    composed = load_launch_profiles(config / "profiles.yaml")

    assert composed.finding is not None
    assert composed.finding["finding"] == SEATS_CONFIG_INVALID
    assert "delete" in composed.finding["clears_with"]
    assert not composed.layout.enabled
    assert composed.registry.get("max-a").config_dir == tmp_path / "max-a"
    assert seats_config_finding(config) == composed.finding

    (config / "seats.yaml").write_text(
        f"enabled: true\nseat_root: {tmp_path / 'max-a' / 'inside'}\n",
        encoding="utf-8",
    )
    overlapping = load_launch_profiles(config / "profiles.yaml")

    assert overlapping.finding is not None
    assert overlapping.finding["finding"] == SEAT_ROOT_OVERLAPS_ACCOUNT_DIR
    assert overlapping.registry.get("max-a").config_dir == tmp_path / "max-a"
    assert registry_for_launch(overlapping.slots, overlapping.layout) is (
        overlapping.slots
    )


def test_open_runtime_composes_the_directories_seats_yaml_names(
    tmp_path: Path,
) -> None:
    """The real daemon composition (``runtime.open_runtime``): with
    seats.yaml the profile probe and the bootstrap run against the
    seat-private directories, and without it against the legacy ones.
    Nothing here touches a credential store."""

    from hermes_orchestrator.config import load_settings
    from hermes_orchestrator.runtime import open_runtime
    from tests.test_runtime import EligibleProfileCommand, FakeKeychain, active_repo

    repo_root, state_dir = active_repo(tmp_path)
    seat_root = tmp_path / "seats"
    (repo_root / "config" / "seats.yaml").write_text(
        f"enabled: true\nseat_root: {seat_root}\n", encoding="utf-8"
    )
    settings = load_settings(repo_root, state_dir)
    probe = EligibleProfileCommand()
    fake_store = FakeStore(
        seat_root,
        {tmp_path / alias: _login() for alias in RUNTIME_ALIASES},
    )

    runtime = open_runtime(
        settings,
        enable_live=True,
        profile_command=probe,
        keychain=FakeKeychain(),
        base_env={},
        seat_store=fake_store,
    )
    try:
        assert sorted(probe.config_dirs) == [
            str(seat_root / alias) for alias in ("max-a", "max-b", "max-c", "max-d")
        ]
        # INFRA-406 amendment (b): the existing bootstrap/hook installer
        # iterate the SAME registry, so the private directories are
        # created and populated with no code of their own.
        for alias in ("max-a", "max-b", "max-c", "max-d"):
            document = json.loads(
                (seat_root / alias / ".claude.json").read_text(encoding="utf-8")
            )
            assert document["hasCompletedOnboarding"] is True
            assert not (tmp_path / alias).exists()
    finally:
        runtime.close()

    (repo_root / "config" / "seats.yaml").unlink()
    rolled_back = EligibleProfileCommand()
    runtime = open_runtime(
        load_settings(repo_root, state_dir),
        enable_live=True,
        profile_command=rolled_back,
        keychain=FakeKeychain(),
        base_env={},
        seat_store=fake_store,
    )
    try:
        assert sorted(rolled_back.config_dirs) == [
            str(tmp_path / alias) for alias in ("max-a", "max-b", "max-c", "max-d")
        ]
    finally:
        runtime.close()


def test_a_blocked_store_cannot_stall_daemon_composition(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Second critique, finding 1: the startup seed pass runs with
    ``daemon.lock`` held, and a wedged Keychain makes every read take its
    full 30 s bound. ``open_runtime`` waits for the pass only up to
    ``STARTUP_SEED_TIMEOUT_SECONDS`` -- the thread is a daemon thread and
    the tick re-seeds -- and the pass, finished or not, spends the tick's
    budget so the first tick does not immediately read again."""

    import time as time_module

    from hermes_orchestrator import cli as cli_module
    from hermes_orchestrator import runtime as runtime_module
    from hermes_orchestrator.config import load_settings
    from tests.test_runtime import EligibleProfileCommand, FakeKeychain, active_repo

    repo_root, state_dir = active_repo(tmp_path)
    seat_root = tmp_path / "seats"
    (repo_root / "config" / "seats.yaml").write_text(
        f"enabled: true\nseat_root: {seat_root}\n", encoding="utf-8"
    )
    released = threading.Event()

    class BlockedStore(FakeStore):
        def read(self, config_dir: Path) -> dict[str, Any] | None:
            released.wait(30)
            return super().read(config_dir)

    store = BlockedStore(
        seat_root, {tmp_path / alias: _login() for alias in RUNTIME_ALIASES}
    )
    monkeypatch.setattr(runtime_module, "STARTUP_SEED_TIMEOUT_SECONDS", 0.5)
    monkeypatch.setattr(cli_module, "_last_seat_store_seed_at", None)
    errors: list[str] = []
    monkeypatch.setattr(
        runtime_module.sys, "stderr", _Collector(errors), raising=False
    )

    started = time_module.monotonic()
    runtime = runtime_module.open_runtime(
        load_settings(repo_root, state_dir),
        enable_live=True,
        profile_command=EligibleProfileCommand(),
        keychain=FakeKeychain(),
        base_env={},
        seat_store=store,
    )
    elapsed = time_module.monotonic() - started
    try:
        assert elapsed < 10  # not four slots x two 30 s reads
        assert any("startup seed pass did not finish" in line for line in errors)
        # The first maintenance tick is a no-op rather than 2N more reads.
        tick_database = Database.open(tmp_path / "tick.db")
        try:
            assert (
                asyncio.run(
                    cli_module._seat_store_seed_tick(
                        tick_database, load_settings(repo_root, state_dir)
                    )
                )
                == []
            )
        finally:
            tick_database.close()
    finally:
        released.set()
        runtime.close()


class _Collector:
    """A stderr double that keeps the lines written to it."""

    def __init__(self, lines: list[str]) -> None:
        self._lines = lines

    def write(self, text: str) -> int:
        self._lines.append(text)
        return len(text)

    def flush(self) -> None:
        return None


def _runtime_repo(
    tmp_path: Path, *, cmux: bool = False, seats: bool = True
) -> tuple[Path, Path, Path]:
    """``active_repo`` plus (optionally) seats.yaml, plus the stable
    launcher every installed hook binds to. Returns
    ``(repo_root, state_dir, seat_root)``."""

    from tests.test_runtime import active_repo

    repo_root, state_dir = active_repo(tmp_path)
    seat_root = tmp_path / "seats"
    if seats:
        (repo_root / "config" / "seats.yaml").write_text(
            f"enabled: true\nseat_root: {seat_root}\n", encoding="utf-8"
        )
    if cmux:
        (repo_root / "config" / "cmux.yaml").write_text(
            "cli:\n  - /apps/cmux\n", encoding="utf-8"
        )
    launcher = state_dir / "bin" / "hermes-orchestrator"
    launcher.parent.mkdir(parents=True, exist_ok=True)
    launcher.write_text("#!/bin/sh\n", encoding="utf-8")
    launcher.chmod(0o755)
    return repo_root, state_dir, seat_root


def _subagent_gate_commands(settings_path: Path) -> list[str]:
    """Every PreToolUse-on-``Agent`` command in a settings.json."""

    document = json.loads(settings_path.read_text(encoding="utf-8"))
    return [
        hook.get("command", "")
        for entry in document.get("hooks", {}).get("PreToolUse", [])
        if entry.get("matcher") == "Agent"
        for hook in entry.get("hooks", [])
    ]


@pytest.mark.asyncio
async def test_a_private_seat_carries_the_harness_hooks_before_it_launches(
    tmp_path: Path,
) -> None:
    """Critique finding 1. ``hooks-install`` only ever visits the
    directories it is run against, so a seat that MOVED to a private
    directory used to come up with no settings.json at all: no Stop
    hook, no PreToolUse subagent gate, and a launch record whose
    settings hash was ``None``. The production composition now installs
    the same managed hooks as part of every seed."""

    from hermes_orchestrator.config import load_settings
    from hermes_orchestrator.managed_launches import settings_sha256
    from hermes_orchestrator.runtime import open_runtime
    from tests.test_runtime import EligibleProfileCommand, FakeKeychain

    repo_root, state_dir, seat_root = _runtime_repo(tmp_path, cmux=True)
    store = FakeStore(
        seat_root, {tmp_path / alias: _login() for alias in RUNTIME_ALIASES}
    )
    runtime = open_runtime(
        load_settings(repo_root, state_dir),
        enable_live=True,
        profile_command=EligibleProfileCommand(),
        keychain=FakeKeychain(),
        base_env={},
        seat_store=store,
    )
    try:
        installed = seat_root / "max-a" / "settings.json"
        # The startup seed pass ran BEFORE the profile probe, so every
        # private directory already carries the hooks.
        assert installed.is_file()
        [gate] = _subagent_gate_commands(installed)
        assert "subagent-gate" in gate
        assert gate.startswith(str(state_dir / "bin" / "hermes-orchestrator"))

        # ... and so does a launch through the REAL composed seater,
        # whose only double is the external cmux port.
        assert runtime.cells is not None
        seater = runtime.cells._surfaces  # the composed CmuxLeadSeater
        assert seater is not None
        port = FakePort(next_refs=[LEAD])
        seater._port = port
        installed.unlink()  # the hooks are re-installed by the seed

        bound = await seater.ensure(**demo_seat())

        assert bound is not None
        [created] = port.created
        assert created["env"]["CLAUDE_CONFIG_DIR"] == str(seat_root / "max-a")
        assert _subagent_gate_commands(installed)
        # The launch-time settings hash names a file that EXISTS.
        assert settings_sha256(installed) is not None
        recorded = runtime.database.scalar(
            "SELECT settings_sha256 FROM managed_launches "
            "ORDER BY rowid DESC LIMIT 1"
        )
        assert recorded == settings_sha256(installed)
    finally:
        runtime.close()


def test_stored_logins_accounts_is_validated_per_alias(tmp_path: Path) -> None:
    """Critique finding 5 / answer 7. ``stored_logins: accounts`` reads
    each stored login from the config/accounts.yaml canonical directory.
    An alias that file does not register has NO stored login to copy, so
    it keeps its profiles.yaml directory (never a private directory
    nothing can seed) and is named once in a non-gating finding."""

    config = write_config(
        tmp_path,
        seats=enabled_seats(tmp_path) + "stored_logins: accounts\n",
        accounts=True,
    )
    # Drop one alias from the account registry.
    kept = tmp_path / "accounts" / "max-a"
    (config / "accounts.yaml").write_text(
        f"accounts:\n  - {{alias: max-a, config_dir: {kept}}}\n",
        encoding="utf-8",
    )

    composed = load_launch_profiles(config / "profiles.yaml")

    assert composed.layout.enabled  # still enabled for everyone else
    assert composed.layout.stored_login_unresolved == ("max-b",)
    assert composed.finding is not None
    assert composed.finding["finding"] == SEATS_STORED_LOGIN_UNRESOLVED
    assert "max-b" in composed.finding["detail"]
    assert "max-b" in composed.finding["clears_with"]
    # The resolvable alias launches private against its canonical dir...
    assert composed.registry.get("max-a").config_dir == tmp_path / "seats" / "max-a"
    assert composed.layout.account_dir("max-a") == tmp_path / "accounts" / "max-a"
    # ... and the unresolved one keeps its legacy directory.
    assert composed.registry.get("max-b").config_dir == tmp_path / "max-b"
    assert composed.layout.launch_dir("max-b") == tmp_path / "max-b"


# -- the launch boundary -------------------------------------------------


def _seater(
    database: Database,
    bindings: CmuxSurfaceBindings,
    port: FakePort,
    tmp_path: Path,
    store: FakeStore,
    *,
    seats: str | None,
    settings_installer: Any | None = None,
) -> tuple[CmuxLeadSeater, Any]:
    composed = load_launch_profiles(
        write_config(tmp_path, seats=seats) / "profiles.yaml"
    )
    seater = CmuxLeadSeater(
        bindings=bindings,
        port=port,
        project_paths={"demo": tmp_path / "repo"},
        profile_dirs=RegistryProfileDirectory(composed.registry),
        seat_store=launch_seeder(
            database,
            composed.layout,
            store=store,
            now=lambda: NOW,
            settings_installer=settings_installer,
        ),
        environ={},
    )
    return seater, composed


class _Installer:
    """A ``settings_installer`` double: records the directories it was
    asked about and answers whether it installed anything (``False`` is
    the real "no stable launcher is deployed" answer)."""

    def __init__(self, *, installs: bool = True) -> None:
        self.calls: list[Path] = []
        self._installs = installs

    def __call__(self, config_dir: Path) -> bool:
        self.calls.append(config_dir)
        if self._installs:
            (config_dir / "settings.json").write_text("{}", encoding="utf-8")
        return self._installs


def _seeded_events(database: Database) -> list[dict[str, Any]]:
    rows = database.execute(
        "SELECT payload_json FROM events WHERE event_type=? ORDER BY sequence",
        (SEEDED_EVENT,),
    ).fetchall()
    return [json.loads(row[0]) for row in rows]


@pytest.mark.asyncio
async def test_a_launch_uses_and_seeds_the_private_directory(
    database: Database,
    bindings: CmuxSurfaceBindings,
    tmp_path: Path,
    store: FakeStore,
) -> None:
    port = FakePort(next_refs=[LEAD])
    seater, _composed = _seater(
        database, bindings, port, tmp_path, store, seats=enabled_seats(tmp_path)
    )

    bound = await seater.ensure(**demo_seat())

    assert bound is not None
    private = tmp_path / "seats" / "max-a"
    [created] = port.created
    assert created["env"]["CLAUDE_CONFIG_DIR"] == str(private)
    # The seed ran at the launch boundary: the directory exists, its
    # ``projects`` is shared with the slot, and the seat's own store item
    # is an access-only mirror -- never the refresh grant.
    assert private.is_dir()
    assert (private / "projects").resolve() == (tmp_path / "max-a" / "projects")
    assert store.write_calls == [str(private)]
    assert store.items[str(private)]["accessToken"] == FAKE_ACCESS
    assert "refreshToken" not in store.items[str(private)]
    assert store.items[str(tmp_path / "max-a")] == _login()
    assert len(_seeded_events(database)) == 1


@pytest.mark.asyncio
async def test_a_relaunch_reuses_the_same_private_directory(
    database: Database,
    bindings: CmuxSurfaceBindings,
    tmp_path: Path,
    store: FakeStore,
) -> None:
    """Rotation/restart of a seat that is already private: the same
    directory, and an idempotent seed that writes nothing the second
    time."""

    second = LEAD.__class__(workspace_uuid="ws-2", surface_uuid="sf-2")
    port = FakePort(next_refs=[LEAD, second])
    seater, _ = _seater(
        database, bindings, port, tmp_path, store, seats=enabled_seats(tmp_path)
    )

    await seater.ensure(**demo_seat())
    await seater.ensure(**demo_seat(session_id="99999999-9999-9999-9999-999999999999"))

    private = str(tmp_path / "seats" / "max-a")
    assert [created["env"]["CLAUDE_CONFIG_DIR"] for created in port.created] == [
        private,
        private,
    ]
    assert store.write_calls == [private]  # the second seed was a replay
    assert len(_seeded_events(database)) == 1


@pytest.mark.asyncio
async def test_without_seats_yaml_a_launch_is_byte_identical(
    database: Database,
    bindings: CmuxSurfaceBindings,
    tmp_path: Path,
    store: FakeStore,
) -> None:
    """The rollback proof: no seats.yaml, so the launch env names the
    profiles.yaml directory, the seed touches nothing at all, and the
    unconditional launch-boundary call leaves no residue."""

    port = FakePort(next_refs=[LEAD])
    seater, _ = _seater(database, bindings, port, tmp_path, store, seats=None)

    await seater.ensure(**demo_seat())

    [created] = port.created
    assert created["env"]["CLAUDE_CONFIG_DIR"] == str(tmp_path / "max-a")
    assert store.write_calls == []
    assert _seeded_events(database) == []
    assert not (tmp_path / "seats").exists()


@pytest.mark.asyncio
async def test_a_seat_that_kept_its_own_login_still_gets_its_hooks(
    database: Database,
    bindings: CmuxSurfaceBindings,
    tmp_path: Path,
    store: FakeStore,
) -> None:
    """Second critique, finding 5: ``login_present`` returned before the
    settings installer ran, so exactly the seats a human had logged in
    launched with no Stop hook and no subagent gate. "Zero writes" means
    zero CREDENTIAL writes."""

    installer = _Installer()
    port = FakePort(next_refs=[LEAD])
    seater, _ = _seater(
        database,
        bindings,
        port,
        tmp_path,
        store,
        seats=enabled_seats(tmp_path),
        settings_installer=installer,
    )
    private = tmp_path / "seats" / "max-a"
    private.mkdir(parents=True)
    # A human ran /login in that pane: a COMPLETE credential.
    store.items[str(private)] = _login()

    await seater.ensure(**demo_seat())

    [created] = port.created
    assert created["env"]["CLAUDE_CONFIG_DIR"] == str(private)
    assert installer.calls == [private]
    assert (private / "settings.json").is_file()
    assert store.write_calls == []  # the login is honored, untouched


@pytest.mark.asyncio
async def test_an_account_with_no_stored_login_keeps_its_legacy_dir(
    database: Database,
    bindings: CmuxSurfaceBindings,
    tmp_path: Path,
    store: FakeStore,
) -> None:
    """Second critique, finding 5: ``account_login_missing`` left the
    slot launching PRIVATE anyway -- an empty, hookless, logged-out
    directory -- where ``stored_login_unresolved`` already fell back. It
    now behaves the same way: today's directory, with today's hooks."""

    installer = _Installer()
    port = FakePort(next_refs=[LEAD])
    seater, _ = _seater(
        database,
        bindings,
        port,
        tmp_path,
        store,
        seats=enabled_seats(tmp_path),
        settings_installer=installer,
    )
    store.items.pop(str(tmp_path / "max-a"))  # never logged in / logged out

    await seater.ensure(**demo_seat())

    [created] = port.created
    assert created["env"]["CLAUDE_CONFIG_DIR"] == str(tmp_path / "max-a")
    assert not (tmp_path / "seats" / "max-a").exists()
    assert store.write_calls == []
    assert _seeded_events(database) == []


@pytest.mark.asyncio
async def test_a_seat_with_no_launcher_to_hook_keeps_its_legacy_dir(
    database: Database,
    bindings: CmuxSurfaceBindings,
    tmp_path: Path,
    store: FakeStore,
) -> None:
    """Second critique, finding 6: with no stable launcher deployed the
    installer installed nothing and the seed still answered ``seeded``,
    so every private seat came up hookless and looked fine. The alias
    keeps its legacy directory for the launch instead (parity with
    today), and the state is reported."""

    installer = _Installer(installs=False)
    port = FakePort(next_refs=[LEAD])
    seater, _ = _seater(
        database,
        bindings,
        port,
        tmp_path,
        store,
        seats=enabled_seats(tmp_path),
        settings_installer=installer,
    )

    await seater.ensure(**demo_seat())

    [created] = port.created
    assert created["env"]["CLAUDE_CONFIG_DIR"] == str(tmp_path / "max-a")
    assert installer.calls == [tmp_path / "seats" / "max-a"]


def _launch_facts(database: Database) -> tuple[str | None, str | None]:
    """The newest ``managed_launches`` row: (settings hash, command)."""

    row = database.execute(
        "SELECT settings_sha256, command FROM managed_launches "
        "ORDER BY rowid DESC LIMIT 1"
    ).fetchone()
    return row[0], row[1]


@pytest.mark.parametrize(
    "broken", ["symlinked_seat_dir", "seed_raises", "overlap_on_second_read"]
)
@pytest.mark.asyncio
async def test_every_unhealthy_seed_launches_from_the_legacy_dir(
    database: Database,
    bindings: CmuxSurfaceBindings,
    tmp_path: Path,
    store: FakeStore,
    trusted_claude: Path,
    monkeypatch: pytest.MonkeyPatch,
    broken: str,
) -> None:
    """Final critique, A-1: only SOME refusal sites named a fallback, so
    a symlinked ``<seat_root>/<alias>`` -- and any exception inside the
    seed -- still launched from the private path, hookless and logged
    out. The launch seeder now decides once: private only when seeded
    (or holding its own login) AND hooked; everything else launches from
    the slot's own directory exactly as it does today. The env, the
    recorded launch and the later seat-root proof all agree."""

    from hermes_orchestrator.managed_launches import settings_sha256
    from hermes_orchestrator.seat_store import SeatStoreSeed

    installer = _Installer()
    port = FakePort(next_refs=[LEAD])
    seater, composed = _seater(
        database,
        bindings,
        port,
        tmp_path,
        store,
        seats=enabled_seats(tmp_path),
        settings_installer=installer,
    )
    legacy = tmp_path / "max-a"
    (legacy / "settings.json").write_text('{"legacy": true}', encoding="utf-8")
    private = tmp_path / "seats" / "max-a"
    elsewhere = tmp_path / "elsewhere"
    if broken == "symlinked_seat_dir":
        elsewhere.mkdir()
        private.parent.mkdir()
        private.symlink_to(elsewhere, target_is_directory=True)
    elif broken == "seed_raises":

        async def explode(self: Any, *args: Any, **kwargs: Any) -> Any:
            raise RuntimeError("injected seed failure")

        monkeypatch.setattr(SeatStoreSeed, "seed", explode)
    else:
        # The launch resolved a private directory; the seed's own read of
        # the layout then refuses it (seat_root now overlaps a slot dir).
        overlapping = load_launch_profiles(
            write_config(
                tmp_path, seats=f"enabled: true\nseat_root: {tmp_path}\n"
            )
            / "profiles.yaml"
        ).layout
        assert overlapping.refusal is not None
        seater._seat_store = launch_seeder(
            database,
            overlapping,
            store=store,
            now=lambda: NOW,
            settings_installer=installer,
        )
    seat_cwd = tmp_path / "worktree"
    seat_cwd.mkdir()
    seed_cell(database)
    seed_profile_lease(database)

    bound = await seater.ensure(**demo_seat())

    assert bound is not None
    [created] = port.created
    assert created["env"]["CLAUDE_CONFIG_DIR"] == str(legacy)
    recorded_hash, recorded_command = _launch_facts(database)
    assert recorded_hash == settings_sha256(legacy / "settings.json")
    assert recorded_command is not None and str(private) not in recorded_command
    # Zero writes: no store write, no hook install, nothing seeded, and
    # nothing at all behind the symlink.
    assert store.write_calls == []
    assert installer.calls == []
    assert _seeded_events(database) == []
    if broken == "symlinked_seat_dir":
        assert list(elsewhere.iterdir()) == []
    else:
        assert not private.exists()
    _authorize_default_seat(
        database, seat_cwd=seat_cwd, generation=bound.generation
    )
    assert (
        _prove(database, composed.registry, legacy, trusted_claude, seat_cwd)
        is not None
    )


@pytest.mark.asyncio
async def test_a_healthy_seed_still_launches_private(
    database: Database,
    bindings: CmuxSurfaceBindings,
    tmp_path: Path,
    store: FakeStore,
    trusted_claude: Path,
) -> None:
    """The other side of the A-1 rule: seeded and hooked = private, and
    the recorded launch and the seat-root proof name that directory."""

    from hermes_orchestrator.managed_launches import settings_sha256

    installer = _Installer()
    port = FakePort(next_refs=[LEAD])
    seater, composed = _seater(
        database,
        bindings,
        port,
        tmp_path,
        store,
        seats=enabled_seats(tmp_path),
        settings_installer=installer,
    )
    private = tmp_path / "seats" / "max-a"
    seat_cwd = tmp_path / "worktree"
    seat_cwd.mkdir()
    seed_cell(database)
    seed_profile_lease(database)

    bound = await seater.ensure(**demo_seat())

    assert bound is not None
    [created] = port.created
    assert created["env"]["CLAUDE_CONFIG_DIR"] == str(private)
    assert installer.calls == [private]
    recorded_hash, _command = _launch_facts(database)
    assert recorded_hash == settings_sha256(private / "settings.json")
    _authorize_default_seat(
        database, seat_cwd=seat_cwd, generation=bound.generation
    )
    assert (
        _prove(database, composed.registry, private, trusted_claude, seat_cwd)
        is not None
    )


def test_a_seat_with_no_launcher_to_hook_is_reported_once(
    database: Database, capsys: Any
) -> None:
    """Finding 6 rides the finding-8 dedupe: one event and one stderr
    line per alias when the state STARTS, and one when it clears."""

    from hermes_orchestrator import cli as cli_module

    cli_module._last_seat_store_seed_refusals.clear()
    hookless = SeedResult(
        SeedStatus.SEEDED, "max-a", "max-a", settings_installed=False
    )
    hooked = SeedResult(
        SeedStatus.SEEDED, "max-a", "max-a", settings_installed=True
    )
    try:
        for results in ([hookless], [hookless], [hooked]):
            cli_module._journal_seat_store_seed_results(database, results)
    finally:
        cli_module._last_seat_store_seed_refusals.clear()

    findings = _seed_findings(database)
    assert [finding["state"] for finding in findings] == ["refused", "recovered"]
    assert findings[0]["refusal"] == cli_module.SETTINGS_NOT_INSTALLED
    assert "deploy-install" in findings[0]["detail"]
    stderr = capsys.readouterr().err
    assert stderr.count("seat-store max-a:") == 2


@pytest.mark.parametrize("enabled_first", [False, True])
@pytest.mark.asyncio
async def test_one_launch_uses_one_layout_resolution(
    database: Database,
    bindings: CmuxSurfaceBindings,
    tmp_path: Path,
    store: FakeStore,
    enabled_first: bool,
) -> None:
    """Second critique, finding 3: an editor save of ``seats.yaml``
    landing BETWEEN the launch boundary's own resolution and the seed's
    used to split one launch across two layouts -- the env and the
    settings hash describing one directory while the other was seeded
    (or, the other way round, a private directory launched with nothing
    in it). The seed is now given the directory the caller resolved, so
    whichever read lands first, the launch touches exactly one."""

    config = write_config(tmp_path, seats=None)
    disabled = load_launch_profiles(config / "profiles.yaml")
    (config / "seats.yaml").write_text(enabled_seats(tmp_path), encoding="utf-8")
    enabled = load_launch_profiles(config / "profiles.yaml")
    answers = [enabled, disabled] if enabled_first else [disabled, enabled]

    def resolve() -> Any:
        return answers.pop(0) if answers else enabled

    port = FakePort(next_refs=[LEAD])
    seater = CmuxLeadSeater(
        bindings=bindings,
        port=port,
        project_paths={"demo": tmp_path / "repo"},
        profile_dirs=RegistryProfileDirectory(lambda: resolve().registry),
        seat_store=launch_seeder(
            database, lambda: resolve().layout, store=store, now=lambda: NOW
        ),
        environ={},
    )

    bound = await seater.ensure(**demo_seat())

    assert bound is not None
    [created] = port.created
    # The two reads disagreed, so the launch keeps the directory that is
    # logged in and hooked today -- never a private one nothing seeded.
    assert created["env"]["CLAUDE_CONFIG_DIR"] == str(tmp_path / "max-a")
    assert store.write_calls == []
    assert not (tmp_path / "seats" / "max-a").exists()


def test_a_half_written_seats_yaml_keeps_the_last_resolved_layout(
    tmp_path: Path,
) -> None:
    """Second critique, finding 3: ``load_launch_profiles`` never raises
    for an unreadable ``seats.yaml`` -- it ANSWERS a disabled layout plus
    a ``seats_config_invalid`` finding -- so an ``except`` fallback would
    have fired for nothing. The use-time resolver keeps the last value
    that resolved, and a deliberate, VALID rollback still takes."""

    from hermes_orchestrator.runtime import use_time_launch_profiles

    config = write_config(tmp_path, seats=enabled_seats(tmp_path))
    composed = load_launch_profiles(config / "profiles.yaml")
    current = use_time_launch_profiles(config / "profiles.yaml", composed)

    assert current().layout.enabled

    # An editor save in progress: truncated YAML.
    (config / "seats.yaml").write_text("enabled: tr", encoding="utf-8")
    mid_save = load_launch_profiles(config / "profiles.yaml")

    assert mid_save.finding is not None
    assert mid_save.finding["finding"] == SEATS_CONFIG_INVALID
    assert not mid_save.layout.enabled  # what the loader itself answers
    assert current().layout.enabled  # ... and what a launch keeps using

    # The save completes: the new, valid value takes at the next call.
    (config / "seats.yaml").write_text("enabled: false\n", encoding="utf-8")

    assert not current().layout.enabled


# -- the live-process proof (no forced restarts) -------------------------


def _prove(
    database: Database,
    registry: Any,
    running_on: Path,
    trusted: Path,
    seat_cwd: Path,
) -> object:
    """``registry`` is either a ProfileRegistry or an already-built
    ``launch_dirs`` resolver (the daemon's own, use-time one)."""

    launch_dirs = (
        registry
        if callable(registry)
        else RegistryProfileDirectory(registry).launch_dirs
    )
    return prove_seat_root(
        database,
        cell_id="cell-demo",
        session_id=SESSION,
        profile_alias="max-a",
        generation=1,
        root=_live_root(cwd=str(seat_cwd)),
        profile_dirs=launch_dirs,
        environ=lambda pid: {"CLAUDE_CONFIG_DIR": str(running_on)},
        which=_which_for(trusted),
    )


def test_a_seat_started_before_the_change_still_proves_its_root(
    database: Database,
    bindings: CmuxSurfaceBindings,
    tmp_path: Path,
    store: FakeStore,
    trusted_claude: Path,
) -> None:
    """The whole migration mechanism: a seat already running on its old
    directory keeps proving, so nothing has to restart or reseat it, and
    a seat on its new private directory proves too. Another alias's
    directory still refuses."""

    seat_cwd = tmp_path / "worktree"
    seat_cwd.mkdir()
    seed_cell(database)
    seed_profile_lease(database)
    binding = bindings.bind_lead(
        project_key="demo",
        cell_id="cell-demo",
        session_id=SESSION,
        profile_alias="max-a",
        ref=LEAD,
    )
    _authorize_default_seat(database, seat_cwd=seat_cwd, generation=binding.generation)
    registry = load_launch_profiles(
        write_config(tmp_path, seats=enabled_seats(tmp_path)) / "profiles.yaml"
    ).registry

    legacy = _prove(database, registry, tmp_path / "max-a", trusted_claude, seat_cwd)
    private = _prove(
        database, registry, tmp_path / "seats" / "max-a", trusted_claude, seat_cwd
    )
    foreign = _prove(
        database, registry, tmp_path / "seats" / "max-b", trusted_claude, seat_cwd
    )

    assert legacy is not None and private is not None
    assert foreign is None
    # Proving is read-only: the old seat is neither reseeded nor moved.
    assert store.write_calls == []
    assert not (tmp_path / "seats").exists()


@pytest.mark.asyncio
async def test_seats_yaml_written_while_the_daemon_runs_takes_effect_at_the_next_launch(
    tmp_path: Path,
    database: Database,
    bindings: CmuxSurfaceBindings,
    trusted_claude: Path,
) -> None:
    """Critique findings 2/3. A managed launch execs ``claude-launch
    --route <alias>``, which re-reads ``config/seats.yaml`` ITSELF. When
    the daemon bound one layout at composition, a seats.yaml written
    while it ran produced launches on private directories the daemon had
    not seeded and whose seat root it then refused to prove. The daemon
    now resolves the layout at USE time, so the two always agree and no
    restart is needed."""

    from hermes_orchestrator.config import load_settings
    from hermes_orchestrator.runtime import open_runtime
    from tests.test_runtime import EligibleProfileCommand, FakeKeychain

    repo_root, state_dir, seat_root = _runtime_repo(tmp_path, cmux=True, seats=False)
    store = FakeStore(
        seat_root, {tmp_path / alias: _login() for alias in RUNTIME_ALIASES}
    )
    probe = EligibleProfileCommand()
    runtime = open_runtime(
        load_settings(repo_root, state_dir),
        enable_live=True,
        profile_command=probe,
        keychain=FakeKeychain(),
        base_env={},
        seat_store=store,
    )
    try:
        # Composed with no seats.yaml: the legacy model, untouched.
        assert sorted(probe.config_dirs) == [
            str(tmp_path / alias) for alias in RUNTIME_ALIASES
        ]
        assert not seat_root.exists()
        assert runtime.cells is not None
        seater = runtime.cells._surfaces
        profile_dirs = seater._profile_dirs
        assert profile_dirs.launch_dirs("max-a") == (tmp_path / "max-a",)

        # The operator writes the file. No restart, no signal.
        (repo_root / "config" / "seats.yaml").write_text(
            f"enabled: true\nseat_root: {seat_root}\n", encoding="utf-8"
        )

        port = FakePort(next_refs=[LEAD])
        seater._port = port
        bound = await seater.ensure(**demo_seat())

        assert bound is not None
        private = seat_root / "max-a"
        [created] = port.created
        # The next launch agrees with what the wrapper will re-derive...
        assert created["env"]["CLAUDE_CONFIG_DIR"] == str(private)
        # ... and it was seeded: a login mirror AND the Harness hooks.
        assert store.write_calls == [str(private)]
        assert store.items[str(private)]["accessToken"] == FAKE_ACCESS
        assert "refreshToken" not in store.items[str(private)]
        assert _subagent_gate_commands(private / "settings.json")

        # The live-process proof follows the same use-time resolution,
        # so this seat proves its root with no restart -- and a seat
        # still running on the legacy directory proves too.
        seat_cwd = tmp_path / "worktree"
        seat_cwd.mkdir()
        seed_cell(database)
        seed_profile_lease(database)
        legacy_binding = bindings.bind_lead(
            project_key="demo",
            cell_id="cell-demo",
            session_id=SESSION,
            profile_alias="max-a",
            ref=LEAD,
        )
        _authorize_default_seat(
            database, seat_cwd=seat_cwd, generation=legacy_binding.generation
        )
        assert profile_dirs.launch_dirs("max-a") == (private, tmp_path / "max-a")
        assert (
            _prove(
                database, profile_dirs.launch_dirs, private, trusted_claude, seat_cwd
            )
            is not None
        )
        assert (
            _prove(
                database,
                profile_dirs.launch_dirs,
                tmp_path / "max-a",
                trusted_claude,
                seat_cwd,
            )
            is not None
        )
        # Nothing moved a running seat: no close, no relaunch.
        assert port.closed == []
        assert len(port.created) == 1
    finally:
        runtime.close()


@pytest.mark.asyncio
async def test_enabling_seats_mid_run_trusts_the_private_dir_before_the_launch(
    tmp_path: Path,
) -> None:
    """Final critique, A-5. ``projects`` is deliberately not copied into
    a seat's ``.claude.json``; the folder-trust entry is written by
    ``ProfileBootstrap``. Bound to the registry composed at start-up it
    kept writing trust into the LEGACY directory after seats.yaml was
    written under a running daemon, while the next launch went private
    -- onto a document with no trust entry, i.e. a seat stopped on the
    folder-trust dialog. The bootstrap now resolves the registry at use
    time, so the entry is in the private document BEFORE the launch."""

    from hermes_orchestrator.config import load_settings
    from hermes_orchestrator.runtime import open_runtime
    from tests.test_runtime import EligibleProfileCommand, FakeKeychain

    repo_root, state_dir, seat_root = _runtime_repo(tmp_path, cmux=True, seats=False)
    store = FakeStore(
        seat_root, {tmp_path / alias: _login() for alias in RUNTIME_ALIASES}
    )
    runtime = open_runtime(
        load_settings(repo_root, state_dir),
        enable_live=True,
        profile_command=EligibleProfileCommand(),
        keychain=FakeKeychain(),
        base_env={},
        seat_store=store,
    )
    try:
        assert runtime.cells is not None
        seater = runtime.cells._surfaces
        assert not seat_root.exists()
        (repo_root / "config" / "seats.yaml").write_text(
            f"enabled: true\nseat_root: {seat_root}\n", encoding="utf-8"
        )
        private = seat_root / "max-a"
        at_launch: list[dict[str, Any]] = []
        port = FakePort(next_refs=[LEAD])
        port.on_create = lambda _title: at_launch.append(
            json.loads((private / ".claude.json").read_text(encoding="utf-8"))
        )
        seater._port = port

        bound = await seater.ensure(**demo_seat())

        assert bound is not None
        [created] = port.created
        assert created["env"]["CLAUDE_CONFIG_DIR"] == str(private)
        [document] = at_launch
        trusted = {
            Path(path).resolve()
            for path, entry in document["projects"].items()
            if entry.get("hasTrustDialogAccepted") is True
        }
        assert Path(created["cwd"]).resolve() in trusted
        # The bootstrap made the directory first; the seed that followed
        # kept its document, mirrored the login and tightened the mode.
        assert document["hasCompletedOnboarding"] is True
        assert store.write_calls == [str(private)]
        assert stat_mode(private) == 0o700
    finally:
        runtime.close()


def stat_mode(path: Path) -> int:
    import stat

    return stat.S_IMODE(path.stat().st_mode)


def _tree(directory: Path) -> dict[str, bytes]:
    """Every file under ``directory`` (relative name -> bytes)."""

    return {
        str(path.relative_to(directory)): path.read_bytes()
        for path in sorted(directory.rglob("*"))
        if path.is_file()
    }


def _trusted(document: dict[str, Any]) -> set[Path]:
    return {
        Path(path).resolve()
        for path, entry in document.get("projects", {}).items()
        if entry.get("hasTrustDialogAccepted") is True
    }


@pytest.mark.asyncio
async def test_bootstrap_never_writes_through_a_symlinked_seat_dir(
    tmp_path: Path,
) -> None:
    """INFRA-413, gap G1. The auth probe runs ``ProfileBootstrap`` BEFORE
    the seed's privacy check, and it used to write ``.claude.json`` into
    ``<seat_root>/<alias>`` whatever that was -- THROUGH a symlink, into
    an account directory. It now asks the seed's own predicate
    (``SeatStoreLayout.is_private``) first; a directory that fails it
    gets nothing, and the trust entry goes where that launch actually
    runs (final critique, A-1): the slot's legacy directory."""

    from hermes_orchestrator.config import load_settings
    from hermes_orchestrator.runtime import open_runtime
    from tests.test_runtime import EligibleProfileCommand, FakeKeychain

    repo_root, state_dir, seat_root = _runtime_repo(tmp_path, cmux=True)
    account = tmp_path / "some-account"
    account.mkdir()
    (account / ".claude.json").write_text(
        json.dumps({"oauthAccount": {"accountUuid": "synthetic-uuid"}}),
        encoding="utf-8",
    )
    (account / "notes.txt").write_text("synthetic\n", encoding="utf-8")
    before = _tree(account)
    seat_root.mkdir()
    (seat_root / "max-a").symlink_to(account, target_is_directory=True)
    legacy = tmp_path / "max-a"
    store = FakeStore(
        seat_root, {tmp_path / alias: _login() for alias in RUNTIME_ALIASES}
    )

    runtime = open_runtime(
        load_settings(repo_root, state_dir),
        enable_live=True,
        profile_command=EligibleProfileCommand(),
        keychain=FakeKeychain(),
        base_env={},
        seat_store=store,
    )
    try:
        # The start-up probe/bootstrap pass already ran against it.
        assert _tree(account) == before
        assert runtime.cells is not None
        seater = runtime.cells._surfaces
        at_launch: list[dict[str, Any]] = []
        port = FakePort(next_refs=[LEAD])
        port.on_create = lambda _title: at_launch.append(
            json.loads((legacy / ".claude.json").read_text(encoding="utf-8"))
        )
        seater._port = port

        bound = await seater.ensure(**demo_seat())

        assert bound is not None
        [created] = port.created
        assert created["env"]["CLAUDE_CONFIG_DIR"] == str(legacy)
        [document] = at_launch
        assert Path(created["cwd"]).resolve() in _trusted(document)
        # Same names, same bytes: nothing was added, replaced or left
        # behind (no temp file) in the account directory.
        assert _tree(account) == before
        assert sorted(path.name for path in account.iterdir()) == [
            ".claude.json",
            "notes.txt",
        ]
        assert str(seat_root / "max-a") not in store.write_calls
        # A healthy slot beside it is untouched by the rule.
        assert _trusted(
            json.loads(
                (seat_root / "max-b" / ".claude.json").read_text(encoding="utf-8")
            )
        )
    finally:
        runtime.close()


@pytest.mark.asyncio
async def test_a_legacy_fallback_launch_finds_its_folder_trust(
    tmp_path: Path,
) -> None:
    """INFRA-413, gap G2. Seats enabled, but this alias has no stored
    login (``account_login_missing``), so its launch falls back to the
    legacy directory. The bootstrap wrote trust only into the private
    directory, so a lane path the legacy document did not already carry
    met the folder-trust dialog -- a seat registered alive and silently
    dead. Trust is now kept in BOTH directories the alias may launch
    from, so it is in the legacy document BEFORE the launch."""

    from hermes_orchestrator.config import load_settings
    from hermes_orchestrator.runtime import open_runtime
    from tests.test_runtime import EligibleProfileCommand, FakeKeychain

    repo_root, state_dir, seat_root = _runtime_repo(tmp_path, cmux=True)
    store = FakeStore(
        seat_root,
        {
            tmp_path / alias: _login()
            for alias in RUNTIME_ALIASES
            if alias != "max-a"  # never logged in / logged out
        },
    )
    runtime = open_runtime(
        load_settings(repo_root, state_dir),
        enable_live=True,
        profile_command=EligibleProfileCommand(),
        keychain=FakeKeychain(),
        base_env={},
        seat_store=store,
    )
    try:
        legacy = tmp_path / "max-a"
        # A legacy document from before the lane's path was configured:
        # the operator's own keys, no trust entry for it.
        legacy.mkdir(exist_ok=True)
        (legacy / ".claude.json").write_text(
            json.dumps({"theme": "light", "projects": {}}), encoding="utf-8"
        )
        assert runtime.cells is not None
        seater = runtime.cells._surfaces
        at_launch: list[dict[str, Any]] = []
        port = FakePort(next_refs=[LEAD])
        port.on_create = lambda _title: at_launch.append(
            json.loads((legacy / ".claude.json").read_text(encoding="utf-8"))
        )
        seater._port = port

        bound = await seater.ensure(**demo_seat())

        assert bound is not None
        [created] = port.created
        assert created["env"]["CLAUDE_CONFIG_DIR"] == str(legacy)
        assert store.write_calls.count(str(seat_root / "max-a")) == 0
        [document] = at_launch
        assert Path(created["cwd"]).resolve() in _trusted(document)
        assert document["theme"] == "light"
    finally:
        runtime.close()


class SeedDependentProbe:
    """A ``claude auth status`` double that answers honestly: a config
    directory that was never seeded holds no login, so it reports
    logged out -- exactly what the live probe would report."""

    def __init__(self) -> None:
        self.config_dirs: list[str] = []

    def run_json(self, command: list[str], env: dict[str, str]) -> dict[str, object]:
        directory = Path(env["CLAUDE_CONFIG_DIR"])
        self.config_dirs.append(str(directory))
        if not (directory / ".claude.json").is_file():
            return {"loggedIn": False, "authMethod": None, "apiProvider": None}
        return {
            "loggedIn": True,
            "authMethod": "claude.ai",
            "apiProvider": "firstParty",
            "subscriptionType": "max",
        }


def test_the_first_start_after_enabling_seats_without_waiting_for_a_tick(
    tmp_path: Path,
) -> None:
    """Critique finding C8 (ordering). The profile probe and bootstrap
    run against the seat-private directories, so on the first start
    after seats.yaml is written they used to find every one of them
    empty and report every alias ineligible -- no Builder could seat
    until the first maintenance tick (5 minutes) had run. The startup
    seed pass now runs first."""

    from hermes_orchestrator.config import load_settings
    from hermes_orchestrator.runtime import open_runtime
    from tests.test_runtime import FakeKeychain

    repo_root, state_dir, seat_root = _runtime_repo(tmp_path)
    store = FakeStore(
        seat_root, {tmp_path / alias: _login() for alias in RUNTIME_ALIASES}
    )
    probe = SeedDependentProbe()

    runtime = open_runtime(
        load_settings(repo_root, state_dir),
        enable_live=True,
        profile_command=probe,
        keychain=FakeKeychain(),
        base_env={},
        seat_store=store,
    )
    try:
        assert sorted(probe.config_dirs) == [
            str(seat_root / alias) for alias in RUNTIME_ALIASES
        ]
        assert [health.profile_alias for health in runtime.profile_health] == list(
            RUNTIME_ALIASES
        )
        assert all(health.eligible for health in runtime.profile_health)
    finally:
        runtime.close()


@pytest.mark.asyncio
async def test_rollback_with_a_private_seat_running_launches_and_kills_nothing(
    tmp_path: Path,
    database: Database,
    trusted_claude: Path,
) -> None:
    """Critique gap (e) / answer Q4. Deleting config/seats.yaml is the
    rollback, and a seat already RUNNING on its private directory is
    simply left alone: the seat-root proof stops answering (so there is
    no capacity observation and no supplementary pid association) but
    nothing treats that as a dead seat, and two more ticks launch no
    duplicate and close nothing."""

    from hermes_orchestrator.config import load_settings
    from hermes_orchestrator.runtime import open_runtime
    from tests.test_runtime import EligibleProfileCommand, FakeKeychain

    repo_root, state_dir, seat_root = _runtime_repo(tmp_path, cmux=True)
    store = FakeStore(
        seat_root, {tmp_path / alias: _login() for alias in RUNTIME_ALIASES}
    )
    runtime = open_runtime(
        load_settings(repo_root, state_dir),
        enable_live=True,
        profile_command=EligibleProfileCommand(),
        keychain=FakeKeychain(),
        base_env={},
        seat_store=store,
    )
    try:
        assert runtime.cells is not None
        seater = runtime.cells._surfaces
        profile_dirs = seater._profile_dirs
        port = FakePort(next_refs=[LEAD])
        seater._port = port
        bound = await seater.ensure(**demo_seat())
        private = seat_root / "max-a"
        assert bound is not None
        assert port.created[0]["env"]["CLAUDE_CONFIG_DIR"] == str(private)

        # The rollback.
        writes_before = list(store.write_calls)
        (repo_root / "config" / "seats.yaml").unlink()

        assert profile_dirs.launch_dirs("max-a") == (tmp_path / "max-a",)
        seat_cwd = tmp_path / "worktree"
        seat_cwd.mkdir()
        seed_cell(database)
        seed_profile_lease(database)
        _authorize_default_seat(database, seat_cwd=seat_cwd, generation=1)
        # No proof for the private directory the seat is still running
        # on -- no capacity observation, no pid association, and NOT a
        # dead-seat signal (nothing reads a missing proof that way).
        assert (
            _prove(
                database, profile_dirs.launch_dirs, private, trusted_claude, seat_cwd
            )
            is None
        )

        # Two more ticks: no relaunch, no close, and the binding stands.
        for _ in range(2):
            again = await seater.ensure(**demo_seat())
            assert again is not None and again.binding_id == bound.binding_id
        assert len(port.created) == 1
        assert port.closed == []
        assert store.write_calls == writes_before  # nothing reseeded
        state = runtime.database.scalar(
            "SELECT state FROM cmux_surface_bindings WHERE binding_id = ?",
            (bound.binding_id,),
        )
        assert state == "active"
    finally:
        runtime.close()


# -- the repair command and the maintenance step -------------------------


@pytest.fixture
def cli_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Any]:
    """A configured repo whose CLI compositions seed through the store
    double instead of the real Keychain-backed store."""

    from hermes_orchestrator import cli as cli_module
    from hermes_orchestrator.config import load_settings
    from hermes_orchestrator.seat_store import SeatStoreSeed
    from tests.test_runtime import active_repo

    repo_root, state_dir = active_repo(tmp_path)
    seat_root = tmp_path / "seats"
    aliases = ("max-a", "max-b", "max-c", "max-d")
    for alias in aliases:
        (tmp_path / alias).mkdir(exist_ok=True)
    fake = FakeStore(seat_root, {tmp_path / alias: _login() for alias in aliases})
    monkeypatch.setattr(
        cli_module,
        "build_seat_store_seed",
        lambda database, layout, **kwargs: SeatStoreSeed(database, layout, fake),
    )
    monkeypatch.setattr(cli_module, "_last_seat_store_seed_at", None, raising=False)
    monkeypatch.setattr(
        cli_module, "_last_journaled_seats_finding", None, raising=False
    )

    def enable() -> None:
        (repo_root / "config" / "seats.yaml").write_text(
            f"enabled: true\nseat_root: {seat_root}\n", encoding="utf-8"
        )

    def enable_with_accounts(missing: str) -> Path:
        """``stored_logins: accounts`` with ``missing`` left out of
        config/accounts.yaml. Returns the canonical accounts root."""

        root = tmp_path / "canonical"
        lines = ["accounts:"]
        for alias in aliases:
            if alias == missing:
                continue
            directory = root / alias
            directory.mkdir(parents=True, exist_ok=True)
            fake.items[str(directory)] = _login()
            lines.append(f"  - {{alias: {alias}, config_dir: {directory}}}")
        (repo_root / "config" / "accounts.yaml").write_text(
            "\n".join(lines) + "\n", encoding="utf-8"
        )
        (repo_root / "config" / "seats.yaml").write_text(
            f"enabled: true\nseat_root: {seat_root}\n"
            "stored_logins: accounts\n",
            encoding="utf-8",
        )
        return root

    yield type(
        "CliRepo",
        (),
        {
            "repo_root": repo_root,
            "state_dir": state_dir,
            "seat_root": seat_root,
            "store": fake,
            "aliases": aliases,
            "enable": staticmethod(enable),
            "enable_with_accounts": staticmethod(enable_with_accounts),
            "settings": staticmethod(lambda: load_settings(repo_root, state_dir)),
        },
    )


def test_seat_store_reseed_refuses_an_unknown_alias(cli_repo: Any) -> None:
    """Correction 2f9d56fb packet 4. ``--alias`` is typed by a human (or
    an agent) at a repair prompt, so a typo is an ordinary refusal, not a
    crash: the layout's ``for_slot`` raises a bare ``ValueError`` for an
    alias that is not a slot -- a caller bug by its own contract -- which
    used to reach the operator as a traceback out of ``main``."""

    from tests.test_cli import invoke

    arguments = [
        "--repo-root",
        str(cli_repo.repo_root),
        "--state-dir",
        str(cli_repo.state_dir),
    ]
    cli_repo.enable()

    refused = invoke([*arguments, "seat-store", "reseed", "--alias", "max-z"])

    assert refused.exit_code == 1
    assert "Traceback" not in refused.stdout + refused.stderr
    assert "unknown_alias" in refused.stdout
    assert "not a slot in config/profiles.yaml" in refused.stdout
    # The refusal names what DOES exist, so the next command is obvious.
    assert "max-a" in refused.stdout
    # One line, the shape every other seat-store refusal prints.
    assert len(refused.stdout.strip().splitlines()) == 1
    # Zero writes: no seat directory and no store item was created for it.
    assert not (cli_repo.seat_root / "max-z").exists()
    assert str(cli_repo.seat_root / "max-z") not in cli_repo.store.items

    payload = json.loads(
        invoke(
            [*arguments, "seat-store", "reseed", "--alias", "max-z", "--json"]
        ).stdout
    )
    assert payload["error"] == "unknown_alias"
    assert payload["alias"] == "max-z"
    assert payload["known_aliases"] == list(cli_repo.aliases)


def test_seat_store_reseed_is_the_one_repair_command(cli_repo: Any) -> None:
    from tests.test_cli import invoke

    arguments = ["--repo-root", str(cli_repo.repo_root), "--state-dir",
                 str(cli_repo.state_dir)]

    # Disabled: nothing to reseed, and the message says so.
    disabled = invoke([*arguments, "seat-store", "reseed", "--alias", "max-a"])
    assert disabled.exit_code == 2
    assert "profiles.yaml directory" in disabled.stdout

    cli_repo.enable()
    seeded = invoke([*arguments, "seat-store", "reseed", "--alias", "max-a", "--json"])
    payload = json.loads(seeded.stdout)

    assert seeded.exit_code == 0
    assert payload["status"] == SeedStatus.SEEDED
    assert payload["config_dir"] == str(cli_repo.seat_root / "max-a")
    assert payload["store_written"] is True and payload["login_preserved"] is False

    # Run again: idempotent, and nothing is written twice.
    again = json.loads(
        invoke(
            [*arguments, "seat-store", "reseed", "--alias", "max-a", "--json"]
        ).stdout
    )
    assert again["replay"] is True and again["store_written"] is False

    # A login a human left in the pane is honored...
    cli_repo.store.items[str(cli_repo.seat_root / "max-a")] = _login(
        "fake-access-token-b1", FAKE_REFRESH
    )
    honored = invoke([*arguments, "seat-store", "reseed", "--alias", "max-a", "--json"])
    honored_payload = json.loads(honored.stdout)
    assert honored.exit_code == 0
    assert honored_payload["status"] == SeedStatus.LOGIN_PRESENT
    assert honored_payload["store_written"] is False
    assert "--replace-login" in honored_payload["detail"]

    # ... until the operator asks for the slot back.
    replaced = json.loads(
        invoke(
            [
                *arguments,
                "seat-store",
                "reseed",
                "--alias",
                "max-a",
                "--replace-login",
                "--json",
            ]
        ).stdout
    )
    assert replaced["status"] == SeedStatus.SEEDED and replaced["store_written"] is True
    assert (
        cli_repo.store.items[str(cli_repo.seat_root / "max-a")]["accessToken"]
        == FAKE_ACCESS
    )

    haystack = "\n".join(
        (
            seeded.stdout,
            honored.stdout,
            seeded.stderr,
            honored.stderr,
            json.dumps(payload),
        )
    )
    for secret in SECRET_LOOKING:
        assert secret not in haystack


def test_seat_store_reseed_replace_login_journals_the_hand_back(
    cli_repo: Any,
) -> None:
    """Correction 1d541f3b packet 2, through the real CLI. A completed
    account switch owns max-a's seat store (the durable
    ``account_switch.bound`` row a bind leaves, with the mirror that
    switch wrote in the store). A plain reseed is honored and changes
    nothing; ``--replace-login`` -- the hand-back the operations table
    sanctions -- writes the slot's own login back AND journals the one
    ``account_switch.handed_back`` that ends the binding, so a later
    switch away from the seat is no longer refused
    ``source_account_changed`` for good.
    """

    from hermes_orchestrator.account_switch import (
        HANDED_BACK_EVENT,
        _latest_bound_for_seat,
    )
    from tests.test_cli import invoke

    cli_repo.enable()
    arguments = [
        "--repo-root",
        str(cli_repo.repo_root),
        "--state-dir",
        str(cli_repo.state_dir),
    ]
    seat_dir = cli_repo.seat_root / "max-a"
    first = invoke([*arguments, "seat-store", "reseed", "--alias", "max-a"])
    assert first.exit_code == 0

    # What a completed switch onto max-b leaves on the seat: its
    # access-only mirror of max-b's credential, and the durable bound row.
    cli_repo.store.items[str(seat_dir)] = {
        "accessToken": "fake-access-token-b1",
        "expiresAt": int((NOW.timestamp() + 6 * 3600) * 1000),
        "scopes": ["user:inference"],
        "subscriptionType": "max",
    }
    database = Database.open(cli_repo.state_dir / "state.db")
    try:
        with database.transaction() as connection:
            bound = EventStore(database).append(
                connection,
                EventInput(
                    event_type="account_switch.bound",
                    aggregate_type="account_switch",
                    aggregate_id="switch-max-a-to-max-b",
                    occurred_at=NOW.isoformat(),
                    payload={
                        "seat_alias": "max-a",
                        "destination_alias": "max-b",
                        "destination_kind": "seat",
                        "account_fingerprint": "fake-account-fingerprint-b",
                        "account_uuid_fingerprint": "fake-uuid-fingerprint-b",
                        "credential_version": "fake-version-b",
                    },
                ),
            )
        assert _latest_bound_for_seat(database, "max-a") is not None

        # A plain reseed is honored: the switch still owns its mirror.
        honored = json.loads(
            invoke(
                [*arguments, "seat-store", "reseed", "--alias", "max-a", "--json"]
            ).stdout
        )
        assert honored["status"] == SeedStatus.SWITCHED
        assert honored["handed_back"] is False
        assert honored["store_written"] is False
        assert "--replace-login" in honored["detail"]
        assert _latest_bound_for_seat(database, "max-a") is not None

        handed = invoke(
            [
                *arguments,
                "seat-store",
                "reseed",
                "--alias",
                "max-a",
                "--replace-login",
                "--json",
            ]
        )
        payload = json.loads(handed.stdout)
        assert handed.exit_code == 0
        assert payload["status"] == SeedStatus.SEEDED
        assert payload["store_written"] is True and payload["handed_back"] is True
        assert cli_repo.store.items[str(seat_dir)]["accessToken"] == FAKE_ACCESS

        rows = database.execute(
            "SELECT aggregate_id, payload_json FROM events WHERE event_type=?",
            (HANDED_BACK_EVENT,),
        ).fetchall()
        assert len(rows) == 1
        journaled = json.loads(rows[0][1])
        assert rows[0][0] == "switch-max-a-to-max-b"
        assert journaled["seat_alias"] == "max-a"
        assert journaled["destination_alias"] == "max-b"
        assert journaled["superseded_bound_event_id"] == bound.event_id
        assert journaled["seed_event_id"]
        # The binding is over for every reader of the newest-bound lookup.
        assert _latest_bound_for_seat(database, "max-a") is None

        # Idempotent: running it again ends nothing a second time.
        again = json.loads(
            invoke(
                [
                    *arguments,
                    "seat-store",
                    "reseed",
                    "--alias",
                    "max-a",
                    "--replace-login",
                    "--json",
                ]
            ).stdout
        )
        assert again["handed_back"] is False and again["replay"] is True
        assert (
            database.execute(
                "SELECT count(*) FROM events WHERE event_type=?",
                (HANDED_BACK_EVENT,),
            ).fetchone()[0]
            == 1
        )
    finally:
        database.close()

    haystack = "\n".join((handed.stdout, handed.stderr, json.dumps(payload)))
    for secret in (FAKE_REFRESH, FAKE_UUID, FAKE_EMAIL):
        assert secret not in haystack


def test_the_maintenance_step_seeds_every_slot_on_an_interval(cli_repo: Any) -> None:
    from hermes_orchestrator import cli as cli_module

    cli_repo.enable()
    settings = cli_repo.settings()
    database = Database.open(cli_repo.state_dir / "state.db")
    try:
        first = asyncio.run(cli_module._seat_store_seed_tick(database, settings))
        second = asyncio.run(cli_module._seat_store_seed_tick(database, settings))
        forced = asyncio.run(
            cli_module._seat_store_seed_tick(database, settings, force=True)
        )
    finally:
        database.close()

    assert [result.slot_alias for result in first] == [
        "max-a",
        "max-b",
        "max-c",
        "max-d",
    ]
    assert all(result.status is SeedStatus.SEEDED for result in first)
    assert cli_repo.store.write_calls == [
        str(cli_repo.seat_root / alias)
        for alias in ("max-a", "max-b", "max-c", "max-d")
    ]
    assert second == []  # rate-limited within the interval
    assert all(result.replay for result in forced)  # idempotent


def test_a_disabled_or_broken_seats_yaml_makes_the_tick_a_no_op(
    cli_repo: Any,
) -> None:
    from hermes_orchestrator import cli as cli_module

    database = Database.open(cli_repo.state_dir / "state.db")
    settings = cli_repo.settings()
    try:
        assert asyncio.run(cli_module._seat_store_seed_tick(database, settings)) == []
        (cli_repo.repo_root / "config" / "seats.yaml").write_text(
            "nonsense: true\n", encoding="utf-8"
        )
        assert (
            asyncio.run(
                cli_module._seat_store_seed_tick(database, settings, force=True)
            )
            == []
        )
        # The finding is journaled ONCE per process while it persists.
        first = cli_module._journal_seats_config_finding(database, settings)
        second = cli_module._journal_seats_config_finding(database, settings)
        rows = database.execute(
            "SELECT payload_json FROM events WHERE event_type=?",
            ("seat_stores.config_finding",),
        ).fetchall()
    finally:
        database.close()

    assert first is not None and first == second
    assert first["finding"] == SEATS_CONFIG_INVALID
    assert len(rows) == 1
    assert cli_repo.store.write_calls == []


def test_stored_logins_accounts_end_to_end_with_one_alias_missing(
    cli_repo: Any,
) -> None:
    """Finding 5, through the CLI. Every registered alias seeds from its
    canonical directory; the one config/accounts.yaml does not register
    refuses with a typed, actionable reason and keeps its legacy
    directory -- and the repair command still works for the others."""

    from hermes_orchestrator import cli as cli_module
    from tests.test_cli import invoke

    canonical = cli_repo.enable_with_accounts("max-d")
    arguments = [
        "--repo-root", str(cli_repo.repo_root),
        "--state-dir", str(cli_repo.state_dir),
    ]
    settings = cli_repo.settings()
    database = Database.open(cli_repo.state_dir / "state.db")
    try:
        results = asyncio.run(cli_module._seat_store_seed_tick(database, settings))
    finally:
        database.close()

    by_alias = {result.slot_alias: result for result in results}
    assert [by_alias[alias].status for alias in ("max-a", "max-b", "max-c")] == (
        [SeedStatus.SEEDED] * 3
    )
    assert by_alias["max-d"].status is SeedStatus.REFUSED
    assert str(by_alias["max-d"].refusal) == SEATS_STORED_LOGIN_UNRESOLVED
    assert "config/accounts.yaml" in by_alias["max-d"].detail
    # The mirrors came from the CANONICAL directories, and max-d's
    # private directory was never made.
    assert cli_repo.store.write_calls == [
        str(cli_repo.seat_root / alias) for alias in ("max-a", "max-b", "max-c")
    ]
    assert cli_repo.store.items[str(canonical / "max-a")] == _login()
    assert not (cli_repo.seat_root / "max-d").exists()

    refused = invoke([*arguments, "seat-store", "reseed", "--alias", "max-d", "--json"])
    assert refused.exit_code == 1
    assert json.loads(refused.stdout)["refusal"] == SEATS_STORED_LOGIN_UNRESOLVED
    assert SEATS_STORED_LOGIN_UNRESOLVED in refused.stderr  # the finding, once
    repaired = invoke(
        [*arguments, "seat-store", "reseed", "--alias", "max-b", "--json"]
    )
    assert repaired.exit_code == 0
    assert json.loads(repaired.stdout)["status"] == SeedStatus.SEEDED

    for secret in SECRET_LOOKING:
        assert secret not in refused.stdout + refused.stderr


def _seed_findings(database: Database) -> list[dict[str, Any]]:
    rows = database.execute(
        "SELECT payload_json FROM events WHERE event_type=? ORDER BY sequence",
        ("seat_stores.seed_finding",),
    ).fetchall()
    return [json.loads(row[0]) for row in rows]


def test_a_persistent_seed_refusal_is_reported_once_and_once_on_recovery(
    cli_repo: Any, monkeypatch: pytest.MonkeyPatch, capsys: Any
) -> None:
    """Finding 8. The tick discarded every ``SeedResult``, so a slot
    that kept failing to seed was invisible until someone ran
    ``audit-stores``; reporting it every tick would be a flood. One
    event and one stderr line when an alias starts refusing, one when it
    recovers, nothing in between -- and the launch profiles are read
    ONCE per tick, not twice."""

    from hermes_orchestrator import cli as cli_module

    cli_repo.enable()
    monkeypatch.setattr(
        cli_module, "_last_seat_store_seed_refusals", {}, raising=False
    )
    loads: list[Path] = []
    real_load = cli_module.load_launch_profiles

    def counting_load(path: Path, **kwargs: Any) -> Any:
        loads.append(path)
        return real_load(path, **kwargs)

    monkeypatch.setattr(cli_module, "load_launch_profiles", counting_load)

    async def no_renewal(*args: Any, **kwargs: Any) -> Any:
        return None

    monkeypatch.setattr(cli_module, "_credential_renewal_tick", no_renewal)
    # max-b's account has no stored login at all.
    stored = cli_repo.store.items.pop(str(cli_repo.repo_root / "max-b"))
    settings = cli_repo.settings()
    database = Database.open(cli_repo.state_dir / "state.db")
    try:
        for _ in range(3):
            monkeypatch.setattr(cli_module, "_last_seat_store_seed_at", None)
            asyncio.run(
                cli_module._daemon_credential_renewal_tick(database, settings)
            )
        refusals = _seed_findings(database)
        loads_while_refusing = len(loads)

        # The operator logs that account in; the next tick recovers it.
        cli_repo.store.items[str(cli_repo.repo_root / "max-b")] = stored
        monkeypatch.setattr(cli_module, "_last_seat_store_seed_at", None)
        asyncio.run(cli_module._daemon_credential_renewal_tick(database, settings))
        recovered = _seed_findings(database)
    finally:
        database.close()

    assert [finding["slot_alias"] for finding in refusals] == ["max-b"]
    assert refusals[0]["state"] == "refused"
    assert refusals[0]["refusal"] == "account_login_missing"
    assert len(recovered) == 2
    assert recovered[1] == {
        "slot_alias": "max-b",
        "state": "recovered",
        "previous_refusal": "account_login_missing",
    }
    # One load of config/profiles.yaml + config/seats.yaml per tick.
    assert loads_while_refusing == 3
    stderr = capsys.readouterr().err
    assert stderr.count("seat-store max-b:") == 2
    for secret in SECRET_LOOKING:
        assert secret not in stderr


def test_no_identity_value_reaches_an_event_a_receipt_or_an_error(
    database: Database, tmp_path: Path, store: FakeStore
) -> None:
    """Nothing this slice writes -- events, results, findings, exception
    text -- may carry a token, an email or an account id."""

    config = write_config(tmp_path, seats=enabled_seats(tmp_path))
    composed = load_launch_profiles(config / "profiles.yaml")
    seeder = build_seat_store_seed(database, composed.layout, store=store)

    def _seed(alias: str) -> Any:
        # Exactly what the launch boundary passes: the directory it
        # already resolved for this alias.
        return asyncio.run(
            seeder.seed(
                alias,
                alias,
                now=NOW,
                config_dir=composed.layout.launch_dir(alias),
            )
        )

    results = [_seed(alias) for alias in ALIASES]
    store.items.pop(str(tmp_path / "max-b"))
    results.append(_seed("max-b"))
    errors: list[str] = []
    try:
        _seed("max-z")
    except ValueError as error:
        errors.append(str(error))
    (config / "seats.yaml").write_text(
        f"enabled: true\nseat_root: {tmp_path / 'max-a'}\n", encoding="utf-8"
    )
    finding = seats_config_finding(config)

    rows = database.execute(
        "SELECT event_type, aggregate_id, payload_json FROM events"
    ).fetchall()
    haystack = "\n".join(
        [
            *("|".join(str(part) for part in row) for row in rows),
            *(repr(result) for result in results),
            *errors,
            json.dumps(finding),
        ]
    )

    assert errors and finding is not None
    for secret in SECRET_LOOKING:
        assert secret not in haystack


def test_a_managed_route_can_never_carry_stored_login(tmp_path: Path) -> None:
    """INFRA-406 second critique, finding 9 (critique F8): the operator's
    own ``claude`` resolves the STORED login with ``claude-launch
    --stored-login``, and a managed seat must never be launched that way
    -- it would put the seat on the account's own directory. The
    validated route grammar already makes it unreachable; this freezes
    it."""

    from hermes_orchestrator.cmux import managed_route_prefix_length

    state_dir = tmp_path / "state"
    repo_root = tmp_path / "repo"
    launcher = str(state_dir / "bin" / "hermes-orchestrator")
    base = [
        launcher,
        "--repo-root",
        str(repo_root),
        "--state-dir",
        str(state_dir),
        "claude-launch",
        "--route",
        "max-a",
    ]
    tail = ["claude", "--dangerously-skip-permissions"]

    assert managed_route_prefix_length([*base, "--", *tail]) == 9
    assert managed_route_prefix_length(
        [*base, "--cwd", str(repo_root), "--", *tail]
    ) == 11
    # The same command with the operator's flag is not a managed route.
    assert managed_route_prefix_length([*base, "--stored-login", "--", *tail]) is None
    assert (
        managed_route_prefix_length(
            [*base, "--stored-login", "--cwd", str(repo_root), "--", *tail]
        )
        is None
    )


def test_the_real_composition_is_inert_without_seats_yaml(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """INFRA-406 second critique, finding 10: the rollback proof with NO
    injected store double. With ``config/seats.yaml`` absent the real
    daemon composition must not read a credential, run a subprocess,
    start the seed thread, write a seat directory or journal an event."""

    from hermes_orchestrator import account_switch as account_switch_module
    from hermes_orchestrator import runtime as runtime_module
    from hermes_orchestrator.config import load_settings
    from tests.test_runtime import EligibleProfileCommand, FakeKeychain, active_repo

    repo_root, state_dir = active_repo(tmp_path)
    assert not (repo_root / "config" / "seats.yaml").exists()

    def _no_store_read(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("a credential store was read")

    def _no_subprocess(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("a subprocess was run")

    def _no_thread(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("the startup seed pass was started")

    monkeypatch.setattr(
        account_switch_module.SecurityCommandCredentialStore, "read", _no_store_read
    )
    monkeypatch.setattr(account_switch_module.subprocess, "run", _no_subprocess)
    monkeypatch.setattr(runtime_module, "_run_to_completion", _no_thread)

    runtime = runtime_module.open_runtime(
        load_settings(repo_root, state_dir),
        enable_live=True,
        profile_command=EligibleProfileCommand(),
        keychain=FakeKeychain(),
        base_env={},
    )
    runtime.close()

    assert not (tmp_path / "seats").exists()
    for alias in RUNTIME_ALIASES:
        assert not (tmp_path / alias / "settings.json").exists()
    database = Database.open(state_dir / "state.db")
    try:
        rows = database.execute(
            "SELECT event_type FROM events WHERE aggregate_type LIKE 'seat_store%'"
        ).fetchall()
    finally:
        database.close()
    assert rows == []


def test_seat_store_reseed_refuses_an_unreadable_store_without_a_traceback(
    cli_repo: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Critique of ``6c3a5d3d``, F7. Packet 4 typed the refusal for a
    typo'd ``--alias`` only. Every other way the seed can fail still left
    a traceback out of ``main`` -- and the one that matters is a
    seat-store item that does not decode as JSON, because
    ``--replace-login`` reads the store BEFORE it checks the flag, so
    that state had no repair command at all. One typed refusal, exit 1,
    naming the next step -- with ``--replace-login`` too."""

    from tests.test_cli import invoke

    arguments = [
        "--repo-root",
        str(cli_repo.repo_root),
        "--state-dir",
        str(cli_repo.state_dir),
    ]
    cli_repo.enable()

    def unreadable(self: Any, config_dir: Path) -> None:
        raise ValueError("credential store item did not decode as JSON")

    monkeypatch.setattr(type(cli_repo.store), "read", unreadable, raising=False)

    for extra in ([], ["--replace-login"]):
        refused = invoke(
            [*arguments, "seat-store", "reseed", "--alias", "max-a", *extra]
        )
        assert refused.exit_code == 1
        assert "Traceback" not in refused.stdout + refused.stderr
        assert "seed_failed" in refused.stdout
        assert "ValueError" in refused.stdout
        assert "seat-store reseed --alias max-a" in refused.stdout
        assert len(refused.stdout.strip().splitlines()) == 1

    payload = json.loads(
        invoke(
            [*arguments, "seat-store", "reseed", "--alias", "max-a", "--json"]
        ).stdout
    )
    assert payload["error"] == "seed_failed"
    assert payload["alias"] == "max-a"
    assert payload["failure"] == "ValueError"
    assert "seat-store reseed --alias max-a" in payload["clears_with"]
    # The store's own message never reaches the receipt -- only the
    # failure CLASS -- and nothing was written.
    assert "did not decode" not in json.dumps(payload)
    assert not (cli_repo.seat_root / "max-a").exists()


# -- INFRA-434 S1 (invariant I2): a seed never writes a canonical store --


def _canonical_tree(tmp_path: Path) -> list[tuple[str, bytes | None]]:
    root = tmp_path / "accounts"
    return [
        (str(path), path.read_bytes() if path.is_file() else None)
        for path in sorted(root.rglob("*"))
    ]


@pytest.mark.parametrize(
    ("seat_root", "explicit_dir", "refusal"),
    [
        # seats.yaml's seat_root IS a canonical directory
        ("accounts/max-a", None, "seat_root_overlaps_account_dir"),
        # ... lies inside one
        ("accounts/max-a/seats", None, "seat_root_overlaps_account_dir"),
        # ... contains every canonical directory
        ("accounts", None, "seat_root_overlaps_account_dir"),
        # a usable layout, but the launch hands the seed a canonical dir
        ("seats", "accounts/max-a", "seat_dir_not_private"),
    ],
)
def test_the_seed_refuses_every_path_the_registry_classifies_canonical(
    tmp_path: Path,
    database: Database,
    seat_root: str,
    explicit_dir: str | None,
    refusal: str,
) -> None:
    """INFRA-434 S1 through the production composition
    (``load_launch_profiles`` reading ``profiles.yaml``, ``accounts.yaml``
    and ``seats.yaml``, then ``build_seat_store_seed``): whenever the seed
    would write a directory ``config/accounts.yaml`` classifies as
    canonical, it refuses typed before its first read -- zero store
    writes, zero events, the canonical directories byte-identical."""

    config = write_config(
        tmp_path,
        seats=(
            f"enabled: true\nseat_root: {tmp_path / seat_root}\n"
            "stored_logins: accounts\n"
        ),
        accounts=True,
    )
    accounts = AccountRegistry.load(config / "accounts.yaml")
    composed = load_launch_profiles(config / "profiles.yaml")
    store = FakeStore(
        tmp_path / "nowhere",  # any write at all fails the test
        {tmp_path / "accounts" / alias: _login() for alias in ALIASES},
    )
    seeder = build_seat_store_seed(database, composed.layout, store=store)
    target = (
        tmp_path / explicit_dir
        if explicit_dir is not None
        else tmp_path / seat_root / "max-a"
    )
    assert accounts.kind_of(target) == "canonical"  # the premise
    tree_before = _canonical_tree(tmp_path)

    result = asyncio.run(
        seeder.seed(
            "max-a",
            "max-a",
            now=NOW,
            config_dir=target if explicit_dir is not None else None,
        )
    )

    assert result.status is SeedStatus.REFUSED
    assert result.refusal is not None and result.refusal.value == refusal
    assert store.write_calls == []
    assert int(database.scalar("SELECT count(*) FROM events")) == 0
    assert _canonical_tree(tmp_path) == tree_before
