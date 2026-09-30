"""INFRA-406 slice A: seat-private store layout + seeding.

Everything here runs in temp directories against an in-memory store
double. Every credential value is an obviously fake placeholder. The
account (stored-login) side of the double REFUSES writes, and every test
asserts none was attempted.
"""

from __future__ import annotations

import asyncio
import json
import os
import threading
import time
from collections.abc import Iterator, Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from hermes_orchestrator.account_switch import (
    SecurityCommandCredentialStore,
    _grant_version,
    _live_version,
)
from hermes_orchestrator.db import Database
from hermes_orchestrator.profiles import (
    SEAT_ROOT_OVERLAPS_ACCOUNT_DIR,
    ProfileBootstrap,
    ProfileConfig,
    ProfileRegistry,
    SeatLayoutError,
    SeatStoreLayout,
)
from hermes_orchestrator.seat_store import (
    AGGREGATE_TYPE,
    SEEDED_EVENT,
    SKIPPED_EVENT,
    SeatStoreSeed,
    SeedRefusal,
    SeedStatus,
)

NOW = datetime(2026, 9, 20, 12, 0, tzinfo=UTC)

FAKE_ACCESS = "fake-access-token-a1"
FAKE_ACCESS_2 = "fake-access-token-a2"
FAKE_REFRESH = "fake-refresh-grant-a"
FAKE_UUID_A = "fake-account-uuid-a"
FAKE_UUID_B = "fake-account-uuid-b"
FAKE_EMAIL = "fake-person@example.invalid"
# Obviously fake values placed under the ``.claude.json`` keys an
# account document may carry but a seat must never receive.
FAKE_MCP_ENV_SECRET = "fake-mcp-server-env-secret"
FAKE_PRIMARY_API_KEY = "fake-primary-api-key"
FAKE_APPROVED_KEY = "fake-approved-api-key-hash"
# The same shapes one level down, under ``projects[<dir>]``.
FAKE_PROJECT_MCP_SECRET = "fake-project-mcp-env-secret"
FAKE_ALLOWED_TOOL = "FakeTool(fake-approval)"
FAKE_PROMPT_HISTORY = "fake prompt history line"
NEVER_COPIED = (
    FAKE_MCP_ENV_SECRET,
    FAKE_PRIMARY_API_KEY,
    FAKE_APPROVED_KEY,
    FAKE_PROJECT_MCP_SECRET,
    FAKE_ALLOWED_TOOL,
    FAKE_PROMPT_HISTORY,
)
SECRET_LOOKING = (
    FAKE_ACCESS,
    FAKE_ACCESS_2,
    FAKE_REFRESH,
    FAKE_UUID_A,
    FAKE_UUID_B,
    FAKE_EMAIL,
    "fake-access-token-b1",
    "fake-refresh-grant-b",
    *NEVER_COPIED,
)


def _login(access: str = FAKE_ACCESS, refresh: str | None = FAKE_REFRESH) -> dict:
    credential: dict[str, Any] = {
        "accessToken": access,
        "expiresAt": 1_790_000_000_000,
        "scopes": ["user:inference"],
        "subscriptionType": "max",
    }
    if refresh is not None:
        credential["refreshToken"] = refresh
        credential["refreshTokenExpiresAt"] = 1_800_000_000_000
    return credential


class GuardedStore:
    """In-memory ``CredentialStorePort`` double. ``account_write_attempts``
    counts every mutating call aimed at a directory outside the seat root
    (each also raises): the stored login is never written."""

    def __init__(self, seat_root: Path, initial: Mapping[Path, dict[str, Any]]) -> None:
        self._seat_root = seat_root
        self.items: dict[str, dict[str, Any]] = {
            str(path): dict(value) for path, value in initial.items()
        }
        self.write_calls: list[str] = []
        self.account_write_attempts = 0
        self.before_write: Any = None

    def read(self, config_dir: Path) -> dict[str, Any] | None:
        value = self.items.get(str(config_dir))
        return dict(value) if value is not None else None

    def _guard(self, config_dir: Path) -> None:
        if not Path(config_dir).is_relative_to(self._seat_root):
            self.account_write_attempts += 1
            raise AssertionError("a stored login was written")

    def write_access_only(
        self, config_dir: Path, credential: Mapping[str, Any]
    ) -> None:
        self._guard(config_dir)
        if self.before_write is not None:
            self.before_write()
        self.items[str(config_dir)] = {
            key: value
            for key, value in credential.items()
            if key not in ("refreshToken", "refreshTokenExpiresAt")
        }
        self.write_calls.append(str(config_dir))

    def preserve(self, config_dir: Path, account_key: str) -> None:
        self._guard(config_dir)
        raise AssertionError("seeding never preserves")

    def read_preserved(self, account_key: str) -> None:
        raise AssertionError("seeding never reads a preserved item")

    def restore_preserved(self, config_dir: Path, account_key: str) -> None:
        self._guard(config_dir)
        raise AssertionError("seeding never restores")

    def delete_preserved(self, account_key: str) -> None:
        raise AssertionError("seeding never deletes")


class World:
    """Two slots/accounts (``max-a``, ``max-b``) in a temp tree."""

    def __init__(self, tmp_path: Path, database: Database) -> None:
        self.database = database
        self.accounts_root = tmp_path / "accounts"
        self.seat_root = tmp_path / "seats"
        self.slots = ProfileRegistry(
            tuple(
                ProfileConfig(alias, self.accounts_root / alias)
                for alias in ("max-a", "max-b")
            )
        )
        for alias, uuid_value in (("max-a", FAKE_UUID_A), ("max-b", FAKE_UUID_B)):
            directory = self.account_dir(alias)
            (directory / "projects" / "-repo" / "memory").mkdir(parents=True)
            (directory / "plugins").mkdir()
            (directory / ".claude.json").write_text(
                json.dumps(
                    {
                        "hasCompletedOnboarding": True,
                        "theme": "dark",
                        "projects": {
                            "/repo": {
                                "hasTrustDialogAccepted": True,
                                # Everything Claude Code also keeps
                                # PER PROJECT under ``projects``.
                                "mcpServers": {
                                    "some-server": {
                                        "command": "some-binary",
                                        "env": {
                                            "SOME_TOKEN": FAKE_PROJECT_MCP_SECRET
                                        },
                                    }
                                },
                                "allowedTools": [FAKE_ALLOWED_TOOL],
                                "history": [{"display": FAKE_PROMPT_HISTORY}],
                            }
                        },
                        "cachedUsageUtilization": {"accountUuid": uuid_value},
                        "oauthAccount": {
                            "accountUuid": uuid_value,
                            "emailAddress": FAKE_EMAIL,
                        },
                        # Everything below is what a real account
                        # document may also hold and a seat must not.
                        "mcpServers": {
                            "some-server": {
                                "command": "some-binary",
                                "env": {"SOME_TOKEN": FAKE_MCP_ENV_SECRET},
                            }
                        },
                        "primaryApiKey": FAKE_PRIMARY_API_KEY,
                        "customApiKeyResponses": {
                            "approved": [FAKE_APPROVED_KEY]
                        },
                        "someKeyClaudeCodeAddsLater": "unknown",
                    }
                ),
                encoding="utf-8",
            )
        self.layout = SeatStoreLayout(
            self.slots, enabled=True, seat_root=self.seat_root
        )
        self.store = GuardedStore(
            self.layout.seat_root,
            {
                self.account_dir("max-a"): _login(),
                self.account_dir("max-b"): _login(
                    "fake-access-token-b1", "fake-refresh-grant-b"
                ),
            },
        )
        self.seeder = SeatStoreSeed(database, self.layout, self.store)
        self._account_snapshot = self.account_tree()

    def account_dir(self, alias: str) -> Path:
        return self.accounts_root / alias

    def seat_dir(self, alias: str) -> Path:
        return self.layout.for_slot(alias).config_dir

    def seed(self, slot: str = "max-a", account: str = "max-a", seeder=None):
        return asyncio.run((seeder or self.seeder).seed(slot, account, now=NOW))

    def bind_a_completed_switch(self, slot: str = "max-a") -> None:
        """The durable row a COMPLETED account switch leaves on a seat --
        ``account_switch.bound``. It is the POSITIVE proof of another
        owner the seed's ownership rule reads (critique of ``6c3a5d3d``,
        F2), so a test that means "a switch owns this store" must
        journal it; an access-only store with no such row is one the
        seed adopts."""

        from hermes_orchestrator.events import EventInput

        with self.database.transaction() as connection:
            self.seeder._events.append(
                connection,
                EventInput(
                    event_type="account_switch.bound",
                    aggregate_type="account_switch",
                    aggregate_id=f"switch-{slot}",
                    payload={"seat_alias": slot, "destination_alias": "max-b"},
                ),
            )

    def events(self) -> list[dict[str, Any]]:
        with self.database.transaction() as connection:
            rows = connection.execute(
                "SELECT payload_json FROM events WHERE event_type=? ORDER BY sequence",
                (SEEDED_EVENT,),
            ).fetchall()
        return [json.loads(row[0]) for row in rows]

    def skips(self) -> list[dict[str, Any]]:
        with self.database.transaction() as connection:
            rows = connection.execute(
                "SELECT payload_json FROM events WHERE event_type=? ORDER BY sequence",
                (SKIPPED_EVENT,),
            ).fetchall()
        return [json.loads(row[0]) for row in rows]

    def all_event_text(self) -> str:
        with self.database.transaction() as connection:
            rows = connection.execute(
                "SELECT event_type, aggregate_id, payload_json FROM events"
            ).fetchall()
        return "\n".join("|".join(str(part) for part in row) for row in rows)

    def account_tree(self) -> dict[str, bytes | None]:
        """Every path under the account directories with file bytes --
        the byte-identical proof for the filesystem half."""

        tree: dict[str, bytes | None] = {}
        for path in sorted(self.accounts_root.rglob("*")):
            tree[str(path)] = path.read_bytes() if path.is_file() else None
        return tree

    def assert_accounts_untouched(self) -> None:
        assert self.store.account_write_attempts == 0
        assert self.account_tree() == self._account_snapshot
        assert self.store.items[str(self.account_dir("max-a"))] in (
            _login(),
            _login(FAKE_ACCESS_2),
        )


@pytest.fixture
def database(tmp_path: Path) -> Iterator[Database]:
    value = Database.open(tmp_path / "state.db")
    try:
        yield value
    finally:
        value.close()


@pytest.fixture
def world(tmp_path: Path, database: Database) -> Iterator[World]:
    value = World(tmp_path, database)
    yield value
    # EVERY test: the stored logins were never written.
    assert value.store.account_write_attempts == 0
    assert value.account_tree() == value._account_snapshot


def test_for_slot_names_the_private_dir_and_the_keychain_service(world: World) -> None:
    paths = world.layout.for_slot("max-a")
    assert world.layout.enabled
    assert paths.config_dir == world.layout.seat_root / "max-a"
    assert paths.slot_dir == world.account_dir("max-a")
    # The same derivation the production store uses for its item name.
    assert paths.keychain_service == SecurityCommandCredentialStore._service(
        paths.config_dir
    )
    assert world.seeder.is_private(paths.config_dir)
    assert not world.seeder.is_private(world.account_dir("max-a"))


def test_seed_normal(world: World) -> None:
    result = world.seed()

    assert result.status is SeedStatus.SEEDED and result.ok
    assert result.store_written and result.dir_changed and not result.replay
    assert result.config_dir == world.seat_dir("max-a")
    seat_item = world.store.items[str(world.seat_dir("max-a"))]
    assert seat_item["accessToken"] == FAKE_ACCESS
    assert "refreshToken" not in seat_item
    assert "refreshTokenExpiresAt" not in seat_item
    assert world.events() == [
        {
            "slot_alias": "max-a",
            "account_alias": "max-a",
            # Correction 2f9d56fb packet 2: where the complete credential
            # of the account this mirror belongs to actually lives -- the
            # fact an account switch AWAY from a seeded seat needs.
            "stored_login_dir": str(world.account_dir("max-a")),
            "credential_grant_version": _grant_version(_login()),
            "mirror_version": _live_version(seat_item),
            "expires_at": "2026-09-21T14:13:20+00:00",
            "store_written": True,
            "dir_changed": True,
        }
    ]
    assert result.credential_grant_version == _grant_version(_login())


def test_seat_directory_contents_copy_versus_symlink(world: World) -> None:
    world.seed()
    seat = world.seat_dir("max-a")
    account = world.account_dir("max-a")

    assert stat_mode(seat) == 0o700
    artifact = seat / ".claude.json"
    assert artifact.is_file() and not artifact.is_symlink()
    assert stat_mode(artifact) == 0o600
    document = json.loads(artifact.read_text(encoding="utf-8"))
    # Starts without onboarding / trust prompts, names the account the
    # mirror names, and carries no other process's usage reading.
    assert document["hasCompletedOnboarding"] is True
    # Slice A copied ``projects`` here; it no longer does (finding 4 of
    # the second critique -- the per-project sub-document carries MCP
    # env, tool approvals and prompt history). Folder trust for the
    # managed repo paths is ``ProfileBootstrap``'s write, proven by
    # ``test_the_seat_gets_its_folder_trust_from_profile_bootstrap``.
    assert "projects" not in document
    assert document["oauthAccount"]["accountUuid"] == FAKE_UUID_A
    assert "cachedUsageUtilization" not in document

    for name in ("projects", "plugins"):
        link = seat / name
        assert link.is_symlink()
        assert Path(os.readlink(link)) == account / name
        assert link.resolve().is_dir()  # the target exists
    # --resume / auto-memory paths resolve through the link.
    assert (seat / "projects" / "-repo" / "memory").is_dir()
    # The slot has no skills directory: nothing to share, so the seat gets
    # a private one and NOTHING is created inside the account directory.
    assert (seat / "skills").is_dir() and not (seat / "skills").is_symlink()
    assert not (account / "skills").exists()
    assert not (seat / "settings.json").exists()  # the hook installer's job


def stat_mode(path: Path) -> int:
    return path.stat().st_mode & 0o777


def test_the_seat_document_is_an_allow_list_not_a_copy(world: World) -> None:
    """Finding 7: the seat's ``.claude.json`` carries exactly the keys a
    seat needs. An MCP server's env, an API key and its approvals stay in
    the account document, and so does any key the client adds later."""

    world.seed()
    path = world.seat_dir("max-a") / ".claude.json"
    document = json.loads(path.read_text(encoding="utf-8"))

    assert set(document) == {
        "hasCompletedOnboarding",
        "theme",
        "oauthAccount",
    }
    assert "someKeyClaudeCodeAddsLater" not in document
    # The scanner over the document AS WRITTEN TO DISK.
    on_disk = path.read_text(encoding="utf-8")
    for secret in NEVER_COPIED:
        assert secret not in on_disk
    # ... and the account's own document still has all of it.
    account = json.loads(
        (world.account_dir("max-a") / ".claude.json").read_text(encoding="utf-8")
    )
    assert account["primaryApiKey"] == FAKE_PRIMARY_API_KEY


def test_the_seat_document_carries_no_per_project_sub_document(
    world: World,
) -> None:
    """Second critique, finding 4: the allow-list used to copy
    ``projects`` wholesale, and ``projects[<dir>]`` is where Claude Code
    keeps the per-project ``mcpServers`` (with ``env``), the tool
    approvals and the prompt ``history`` -- the identical shapes the
    top-level allow-list exists to keep out, one level down."""

    world.seed()
    path = world.seat_dir("max-a") / ".claude.json"
    document = json.loads(path.read_text(encoding="utf-8"))

    assert "projects" not in document
    on_disk = path.read_text(encoding="utf-8")
    for secret in (
        FAKE_PROJECT_MCP_SECRET,
        FAKE_ALLOWED_TOOL,
        FAKE_PROMPT_HISTORY,
    ):
        assert secret not in on_disk
    # ... and the account's own document still holds every one of them.
    account = json.loads(
        (world.account_dir("max-a") / ".claude.json").read_text(encoding="utf-8")
    )
    entry = account["projects"]["/repo"]
    assert entry["mcpServers"]["some-server"]["env"]["SOME_TOKEN"] == (
        FAKE_PROJECT_MCP_SECRET
    )
    assert entry["allowedTools"] == [FAKE_ALLOWED_TOOL]


def test_the_seat_gets_its_folder_trust_from_profile_bootstrap(
    world: World,
) -> None:
    """The one ``projects`` entry a seat needs is written for the seat's
    OWN directory by the existing bootstrap path, which every production
    composition runs against the launch registry -- so dropping
    ``projects`` from the allow-list costs the seat nothing."""

    world.seed()
    seat = world.seat_dir("max-a")
    launch_registry = ProfileRegistry(
        (ProfileConfig("max-a", seat),)
    )

    assert ProfileBootstrap(
        launch_registry, repo_paths=(Path("/repo"),)
    ).ensure("max-a")

    document = json.loads((seat / ".claude.json").read_text(encoding="utf-8"))
    assert document["projects"]["/repo"]["hasTrustDialogAccepted"] is True
    assert document["bypassPermissionsModeAccepted"] is True
    # Still nothing from the account's per-project sub-document.
    for secret in (
        FAKE_PROJECT_MCP_SECRET,
        FAKE_ALLOWED_TOOL,
        FAKE_PROMPT_HISTORY,
    ):
        assert secret not in (seat / ".claude.json").read_text(encoding="utf-8")


def test_reseed_same_version_is_a_zero_write_replay(world: World) -> None:
    world.seed()
    seat = world.seat_dir("max-a")
    before = {
        str(path): (path.lstat().st_ino, path.lstat().st_mtime_ns)
        for path in [seat, *seat.iterdir()]
    }

    again = world.seed()

    assert again.status is SeedStatus.SEEDED and again.replay
    assert not again.store_written and not again.dir_changed
    assert world.store.write_calls == [str(seat)]
    assert len(world.events()) == 1
    assert before == {
        str(path): (path.lstat().st_ino, path.lstat().st_mtime_ns)
        for path in [seat, *seat.iterdir()]
    }


def test_reseed_after_the_stored_login_advanced(world: World) -> None:
    world.seed()
    # The account's own native client renewed its login (not the runtime).
    world.store.items[str(world.account_dir("max-a"))] = _login(FAKE_ACCESS_2)

    result = world.seed()

    assert result.store_written and not result.dir_changed and not result.replay
    seat_item = world.store.items[str(world.seat_dir("max-a"))]
    assert seat_item["accessToken"] == FAKE_ACCESS_2
    assert "refreshToken" not in seat_item
    versions = [event["credential_grant_version"] for event in world.events()]
    assert versions == [
        _grant_version(_login()),
        _grant_version(_login(FAKE_ACCESS_2)),
    ]


def test_reseed_keeps_the_seats_own_login_artifact(world: World) -> None:
    world.seed()
    artifact = world.seat_dir("max-a") / ".claude.json"
    document = json.loads(artifact.read_text(encoding="utf-8"))
    document["oauthAccount"]["profileFetchedAt"] = 1_789_000_000_000
    document["cachedUsageUtilization"] = {"accountUuid": FAKE_UUID_A}
    # What the seat's own client / ``ProfileBootstrap`` writes there
    # (the seed no longer copies the account's ``projects`` at all).
    document["projects"] = {"/other": {"hasTrustDialogAccepted": True}}
    artifact.write_text(json.dumps(document), encoding="utf-8")

    result = world.seed()

    assert result.replay
    assert json.loads(artifact.read_text(encoding="utf-8")) == document


def test_reseed_for_another_account_moves_identity_only(world: World) -> None:
    world.seed("max-a", "max-a")
    artifact = world.seat_dir("max-a") / ".claude.json"
    document = json.loads(artifact.read_text(encoding="utf-8"))
    document["cachedUsageUtilization"] = {"accountUuid": FAKE_UUID_A}
    # What the seat's own client / ``ProfileBootstrap`` writes there
    # (the seed no longer copies the account's ``projects`` at all).
    document["projects"] = {"/other": {"hasTrustDialogAccepted": True}}
    artifact.write_text(json.dumps(document), encoding="utf-8")

    result = world.seed("max-a", "max-b")

    assert result.store_written and result.dir_changed
    after = json.loads(artifact.read_text(encoding="utf-8"))
    assert after["oauthAccount"]["accountUuid"] == FAKE_UUID_B
    assert "cachedUsageUtilization" not in after
    assert "/other" in after["projects"]  # the seat's own state survives
    seat_item = world.store.items[str(world.seat_dir("max-a"))]
    assert seat_item["accessToken"] == "fake-access-token-b1"
    assert [event["account_alias"] for event in world.events()] == ["max-a", "max-b"]
    # Same slot lineage: the links still point at the SLOT's directories.
    assert Path(os.readlink(world.seat_dir("max-a") / "projects")) == (
        world.account_dir("max-a") / "projects"
    )


def test_crash_between_directory_and_store_write_converges(world: World) -> None:
    def crash() -> None:
        raise RuntimeError("simulated crash before the store write")

    world.store.before_write = crash
    with pytest.raises(RuntimeError):
        world.seed()
    seat = world.seat_dir("max-a")
    assert seat.is_dir() and str(seat) not in world.store.items
    assert world.events() == []

    world.store.before_write = None
    result = world.seed()

    assert result.status is SeedStatus.SEEDED
    assert result.store_written and not result.dir_changed
    assert world.store.items[str(seat)]["accessToken"] == FAKE_ACCESS
    assert len(world.events()) == 1


def test_crash_between_store_write_and_event_converges(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Correction 2f9d56fb packet 3: the store write and its event are one
    transaction, so a failing journal write ROLLS BACK (and fails the
    seed) instead of being swallowed. The external store write is not
    transactional, so it stays -- and the next seed recognizes exactly
    the mirror it was about to write as its own, rewrites nothing, and
    journals the event that never committed."""

    def crash(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("simulated crash before the event")

    with monkeypatch.context() as patch:
        patch.setattr(world.seeder._events, "append", crash)
        with pytest.raises(RuntimeError):
            world.seed()
    assert world.events() == []
    assert world.store.items[str(world.seat_dir("max-a"))]["accessToken"] == (
        FAKE_ACCESS
    )

    result = world.seed()

    # Nothing left to write in the store or directory, but the journal
    # did not yet name this identity -- so it does now, exactly once.
    assert not result.store_written and not result.dir_changed and not result.replay
    assert [event["store_written"] for event in world.events()] == [False]
    assert world.seed().replay
    assert len(world.events()) == 1


def test_competing_seeds_for_one_slot_both_leave_a_valid_store(
    world: World, tmp_path: Path
) -> None:
    """Two processes (two connections) seed one slot at the same time.

    Correction 2f9d56fb packet 3 made the credential write and its event
    ONE transaction, so the two no longer interleave inside each other's
    store write: they SERIALIZE on the state database's single writer,
    the second waits for the first's commit and then finds the mirror
    already current. Both leave a valid store, neither leaves a
    temporary file behind, and the journal names one grant version.
    """

    results: list[Any] = []
    started = threading.Barrier(2)

    def other_process() -> None:
        other_database = Database.open(tmp_path / "state.db")
        try:
            other = SeatStoreSeed(other_database, world.layout, world.store)
            started.wait(timeout=30)
            results.append(world.seed(seeder=other))
        finally:
            other_database.close()

    def slow_write() -> None:
        # Long enough that the other connection provably meets the held
        # write lock rather than tidily following it.
        time.sleep(0.2)

    world.store.before_write = slow_write
    thread = threading.Thread(target=other_process)
    thread.start()
    try:
        started.wait(timeout=30)
        first = world.seed()
    finally:
        thread.join(timeout=60)
    assert not thread.is_alive()

    assert first.status is SeedStatus.SEEDED
    assert [result.status for result in results] == [SeedStatus.SEEDED]
    seat = world.seat_dir("max-a")
    assert world.store.items[str(seat)] == {
        key: value
        for key, value in _login().items()
        if key not in ("refreshToken", "refreshTokenExpiresAt")
    }
    document = json.loads((seat / ".claude.json").read_text(encoding="utf-8"))
    assert document["oauthAccount"]["accountUuid"] == FAKE_UUID_A
    assert (seat / "projects").is_symlink()
    assert not [path for path in seat.iterdir() if path.name.endswith(".tmp")]
    events = world.events()
    assert 1 <= len(events) <= 2
    assert {event["credential_grant_version"] for event in events} == {
        _grant_version(_login())
    }
    world.store.before_write = None
    assert world.seed().replay


@pytest.mark.parametrize(
    "stored",
    [None, {}, {"refreshToken": FAKE_REFRESH}],
    ids=["no-item", "blank-item", "no-access-token"],
)
def test_account_login_missing_refuses_with_zero_writes(
    world: World, stored: dict[str, Any] | None
) -> None:
    key = str(world.account_dir("max-a"))
    if stored is None:
        del world.store.items[key]
    else:
        world.store.items[key] = stored

    result = world.seed()

    assert result.status is SeedStatus.REFUSED and not result.ok
    assert result.refusal is SeedRefusal.ACCOUNT_LOGIN_MISSING
    assert "log that account in" in result.detail  # names what clears it
    assert not world.seat_root.exists()
    assert world.store.write_calls == []
    assert world.events() == [] and world.all_event_text() == ""


def test_overlapping_seat_root_refuses_with_zero_writes(
    world: World, tmp_path: Path
) -> None:
    layout = SeatStoreLayout(
        world.slots, enabled=True, seat_root=world.account_dir("max-a") / "seats"
    )
    seeder = SeatStoreSeed(world.database, layout, world.store)

    result = world.seed(seeder=seeder)

    assert result.status is SeedStatus.REFUSED
    assert result.refusal is SeedRefusal.SEAT_ROOT_OVERLAPS_ACCOUNT_DIR
    assert result.refusal.value == SEAT_ROOT_OVERLAPS_ACCOUNT_DIR
    assert "config/seats.yaml" in result.detail
    assert world.store.write_calls == [] and world.events() == []
    with pytest.raises(SeatLayoutError):
        layout.for_slot("max-a")
    assert not seeder.is_private(world.account_dir("max-a") / "seats" / "max-a")


def test_a_symlinked_seat_directory_refuses_with_zero_writes(world: World) -> None:
    """Rule 1 survives a hostile path: ``<seat_root>/<alias>`` pointing
    into an account directory is refused before the first write, and the
    account directory is byte-identical afterwards."""

    account = world.account_dir("max-b")
    world.seat_root.mkdir(parents=True)
    os.symlink(account, world.seat_root / "max-a", target_is_directory=True)
    before = sorted(str(path) for path in account.rglob("*"))

    result = world.seed()

    assert result.status is SeedStatus.REFUSED and not result.ok
    assert result.refusal is SeedRefusal.SEAT_DIR_NOT_PRIVATE
    assert "seat-store reseed --alias max-a" in result.detail
    # Zero writes anywhere: no store call, no event, and the account
    # directory's listing and bytes are exactly what they were.
    assert world.store.write_calls == []
    assert world.events() == [] and world.all_event_text() == ""
    assert sorted(str(path) for path in account.rglob("*")) == before
    assert world.account_tree() == world._account_snapshot
    # ... and the check is the layout's own realpath rule.
    assert not world.seeder.is_private(world.seat_root / "max-a")


def test_a_preexisting_seat_directory_is_forced_to_0700(world: World) -> None:
    seat = world.seat_dir("max-a")
    seat.mkdir(parents=True)
    seat.chmod(0o755)

    result = world.seed()

    assert result.status is SeedStatus.SEEDED and result.dir_changed
    assert stat_mode(seat) == 0o700


def test_disabled_layout_seeds_nothing(world: World) -> None:
    seeder = SeatStoreSeed(
        world.database, SeatStoreLayout.disabled(world.slots), world.store
    )

    result = world.seed(seeder=seeder)

    assert result.status is SeedStatus.DISABLED and result.ok
    assert not world.seat_root.exists()
    assert world.store.write_calls == [] and world.events() == []


def test_seed_repairs_a_damaged_seat_directory(world: World) -> None:
    """The seat store is disposable: whatever the previous tenant's
    MIRROR left behind, the next seed repairs it -- there is no refusal
    state. (A complete credential a human logged in is the one exception:
    see ``test_seed_never_overwrites_a_login_a_human_left``.)"""

    world.seed()
    seat = world.seat_dir("max-a")
    account = world.account_dir("max-a")
    (seat / ".claude.json").unlink()
    os.symlink(account / ".claude.json", seat / ".claude.json")  # shared: wrong
    (seat / "projects").unlink()
    os.symlink(world.account_dir("max-b") / "projects", seat / "projects")
    (seat / "plugins").unlink()
    os.symlink(seat / "gone", seat / "plugins")  # dangling, target still exists
    # The stored login rotated, so this seat's own mirror (the one the
    # first seed above wrote and journaled) is now stale and due a
    # rewrite. Correction 2f9d56fb packet 1: a mirror this seed did NOT
    # write is a different case entirely -- see
    # ``test_the_seed_never_reverts_a_mirror_it_did_not_write``.
    world.store.items[str(world.account_dir("max-a"))] = _login(FAKE_ACCESS_2)

    result = world.seed()

    assert result.store_written and result.dir_changed
    assert (seat / ".claude.json").is_file()
    assert not (seat / ".claude.json").is_symlink()
    assert Path(os.readlink(seat / "projects")) == account / "projects"
    assert Path(os.readlink(seat / "plugins")) == account / "plugins"
    seat_item = world.store.items[str(seat)]
    assert seat_item["accessToken"] == FAKE_ACCESS_2
    assert "refreshToken" not in seat_item
    assert world.seed().replay


def test_seed_never_overwrites_a_login_a_human_left(world: World) -> None:
    """The operator rule: a manual ``/login`` in the pane is honored and
    never reverted. A seat store holding a COMPLETE credential (a refresh
    grant) is left alone -- zero writes of any kind, even when the stored
    login's grant version differs -- until someone asks for it to be
    replaced."""

    world.seed()
    seat = world.seat_dir("max-a")
    before = json.loads((seat / ".claude.json").read_text(encoding="utf-8"))
    # Exactly what that seed left in the store: this seat's own mirror.
    mine = dict(world.store.items[str(seat)])
    # A human logged this pane in: complete credential, different grant.
    human = _login("fake-access-token-b1", FAKE_REFRESH)
    world.store.items[str(seat)] = dict(human)
    world.store.write_calls.clear()
    events_before = len(world.events())

    result = world.seed()

    assert result.status is SeedStatus.LOGIN_PRESENT and result.ok
    assert result.login_preserved
    assert not result.store_written and not result.dir_changed
    assert result.config_dir == seat
    assert "--replace-login" in result.detail
    assert world.store.items[str(seat)] == human
    assert world.store.write_calls == []
    assert len(world.events()) == events_before
    assert json.loads((seat / ".claude.json").read_text(encoding="utf-8")) == before

    # The seed's OWN access-only mirror, gone stale because the stored
    # login rotated, is refreshed as usual -- that is the maintenance
    # tick's whole job (correction 2f9d56fb packet 1 removes the
    # overwrite path for foreign mirrors, not for this one).
    world.store.items[str(seat)] = dict(mine)
    world.store.items[str(world.account_dir("max-a"))] = _login(FAKE_ACCESS_2)
    seeded = world.seed()
    assert seeded.status is SeedStatus.SEEDED and seeded.store_written
    assert not seeded.login_preserved
    assert world.store.items[str(seat)]["accessToken"] == FAKE_ACCESS_2
    world.store.items[str(world.account_dir("max-a"))] = _login()

    # The repair command replaces a human login deliberately, once.
    world.store.items[str(seat)] = dict(human)
    world.store.write_calls.clear()
    replaced = asyncio.run(
        world.seeder.seed("max-a", "max-a", now=NOW, replace_login=True)
    )
    assert replaced.status is SeedStatus.SEEDED and replaced.store_written
    assert not replaced.login_preserved
    assert world.store.items[str(seat)]["accessToken"] == FAKE_ACCESS
    assert "refreshToken" not in world.store.items[str(seat)]
    assert world.store.write_calls == [str(seat)]
    assert len(world.events()) == events_before + 2


def test_no_secret_looking_value_is_journaled_or_returned(world: World) -> None:
    results = [world.seed("max-a", "max-a"), world.seed("max-a", "max-b")]
    world.store.items[str(world.account_dir("max-b"))] = {}
    results.append(world.seed("max-b", "max-b"))

    seeded_documents = "\n".join(
        (world.seat_dir(alias) / ".claude.json").read_text(encoding="utf-8")
        for alias in ("max-a", "max-b")
        if (world.seat_dir(alias) / ".claude.json").is_file()
    )
    haystack = world.all_event_text() + "\n".join(repr(result) for result in results)
    assert len(world.events()) == 2
    # The seeded documents on disk carry the seeded account's identity
    # and NOTHING else that looks like a secret.
    assert seeded_documents
    for secret in (*NEVER_COPIED, FAKE_ACCESS, FAKE_ACCESS_2, FAKE_REFRESH):
        assert secret not in seeded_documents
    for secret in SECRET_LOOKING:
        assert secret not in haystack


def test_settings_installer_seam_and_async_store_write(world: World) -> None:
    installed: list[Path] = []

    class AsyncWriteStore(GuardedStore):
        async def write_access_only(  # type: ignore[override]
            self, config_dir: Path, credential: Mapping[str, Any]
        ) -> None:
            GuardedStore.write_access_only(self, config_dir, credential)

    store = AsyncWriteStore(world.layout.seat_root, {})
    store.items = world.store.items
    seeder = SeatStoreSeed(
        world.database, world.layout, store, settings_installer=installed.append
    )

    result = world.seed(seeder=seeder)

    assert result.store_written
    assert installed == [world.seat_dir("max-a")]
    assert store.account_write_attempts == 0
    assert store.items[str(world.seat_dir("max-a"))]["accessToken"] == FAKE_ACCESS


def test_two_threads_sharing_one_directory_never_collide(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Final critique, A-6: the detached startup seed and a
    launch-boundary seed of the same alias run in ONE process, and the
    shared-directory link's temporary name carried only the pid, so one
    side could raise ``FileExistsError``. Both threads are held at the
    ``symlink`` call so they are provably inside the window together."""

    target = tmp_path / "slot" / "projects"
    target.mkdir(parents=True)
    link = tmp_path / "seat" / "projects"
    link.parent.mkdir()
    barrier = threading.Barrier(2, timeout=10)
    real_symlink = os.symlink

    def held_symlink(*args: Any, **kwargs: Any) -> None:
        barrier.wait()
        real_symlink(*args, **kwargs)

    monkeypatch.setattr(os, "symlink", held_symlink)
    errors: list[BaseException] = []

    def share() -> None:
        try:
            SeatStoreSeed._ensure_shared(link, target)
        except BaseException as error:  # reported below
            errors.append(error)

    threads = [threading.Thread(target=share) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(15)

    assert errors == []
    assert os.readlink(link) == str(target)
    assert sorted(path.name for path in link.parent.iterdir()) == ["projects"]


# --------------------------------------------------------------------------
# INFRA-413 correction 2f9d56fb: the seed vs. everything else that may own a
# seat store. These run the REAL account switch and the REAL startup pass --
# the shapes the pre-review probes reproduced -- not hand-made stand-ins.
# --------------------------------------------------------------------------


def test_the_seed_never_reverts_a_mirror_it_did_not_write(world: World) -> None:
    """Packet 1. A seat store holding an access-only mirror this seed did
    not write belongs to somebody else (the only other writer is a
    completed account switch, whose ``refresh_mirror`` keeps it fresh).
    There is no overwrite path left for it at all: zero credential
    writes, zero directory writes, and the decision recorded once."""

    world.seed()
    seat = world.seat_dir("max-a")
    document_before = (seat / ".claude.json").read_bytes()
    # What a completed switch onto max-b leaves in this seat's store --
    # the mirror AND the ``account_switch.bound`` row that says who owns
    # it (critique F2: the seed honors a POSITIVE claim, never the mere
    # absence of a record of its own).
    switched = _login("fake-access-token-b1", refresh=None)
    world.bind_a_completed_switch()
    world.store.items[str(seat)] = dict(switched)
    world.store.write_calls.clear()

    result = world.seed()

    assert result.status is SeedStatus.SWITCHED and result.ok
    assert result.launches_private  # the seat RUNS from this directory
    assert not result.store_written and not result.dir_changed
    assert "--replace-login" in result.detail
    assert world.store.items[str(seat)] == switched
    assert world.store.write_calls == []
    # The seat's own identity document is not rewritten to the account
    # this seed would have copied.
    assert (seat / ".claude.json").read_bytes() == document_before
    skipped = world.skips()
    assert [entry["reason"] for entry in skipped] == ["switched"]
    assert skipped[0]["live_version"] == _live_version(switched)
    assert skipped[0]["declined_version"] == _live_version(_login())
    assert not any(FAKE_REFRESH in str(entry) for entry in skipped)

    # Every later tick says nothing new about the same state.
    assert world.seed().status is SeedStatus.SWITCHED
    assert len(world.skips()) == 1

    # The ONE clearing command hands the slot back to its own account.
    replaced = asyncio.run(
        world.seeder.seed("max-a", "max-a", now=NOW, replace_login=True)
    )
    assert replaced.status is SeedStatus.SEEDED and replaced.store_written
    assert world.store.items[str(seat)]["accessToken"] == FAKE_ACCESS


def test_the_seed_event_type_is_the_one_the_account_switch_reads(
    world: World,
) -> None:
    """``account_switch`` cannot import ``seat_store`` (the dependency runs
    the other way), so it names the seed's event by its literal. Prove the
    two strings are the same one, or packet 2's lookup silently finds
    nothing."""

    from hermes_orchestrator import account_switch

    assert account_switch._SEAT_STORE_SEEDED == SEEDED_EVENT
    assert account_switch._SEAT_STORE_AGGREGATE == AGGREGATE_TYPE
    world.seed()
    assert account_switch._latest_seed_for_seat(world.database, "max-a") == (
        world.events()[-1]
    )


@pytest.fixture
def switch_world(database: Database, tmp_path: Path) -> Any:
    """The seat-private world ``tests/test_account_switch.py`` composes for
    a real :class:`AccountSwitch`, with the stored logins (``stored_logins:
    profiles`` -- the ``profiles.yaml`` directories) carrying the login
    artifact a stored login really has."""

    from tests.test_account_switch import _ALIAS_LOGIN_UUID, _write_login_artifact
    from tests.test_account_switch import seat_private_world as _world_factory

    world = _world_factory.__wrapped__(tmp_path)
    for alias, account_uuid in _ALIAS_LOGIN_UUID.items():
        _write_login_artifact(world.legacy(alias), account_uuid)
    return world


def _switch_layout(tmp_path: Path) -> Any:
    from hermes_orchestrator.profiles import load_launch_profiles

    return load_launch_profiles(tmp_path / "config" / "profiles.yaml").layout


def test_a_completed_account_switch_survives_the_maintenance_seed(
    database: Database, switch_world: Any, tmp_path: Path
) -> None:
    """Packet 1, end to end. A real switch moves max-a's seat onto max-b;
    the maintenance seed pass then runs over every slot, exactly as the
    daemon's tick does. The seat must still run max-b -- the seed used to
    put max-a's stored login back, silently reverting the switch -- and
    the switch's own mirror bookkeeping must still agree with the store."""

    from datetime import timedelta

    from hermes_orchestrator.seat_store import seed_every_slot
    from tests.test_account_switch import (
        DEST_TOKEN,
        SESSION_ID,
        FakeCredentialStore,
        _dest_credential,
        _make_switch,
        _seat_credential,
        _seed_capacity_observation,
        _seed_switchable_cell,
        _succeeding_barrier,
    )
    from tests.test_account_switch import (
        NOW as SWITCH_NOW,
    )

    world = switch_world
    generation = _seed_switchable_cell(database, profile_alias="max-a")
    _seed_capacity_observation(
        database,
        "max-b",
        state="available",
        observed_at=SWITCH_NOW - timedelta(minutes=5),
    )
    seat_config, destination_config = world.private("max-a"), world.private("max-b")
    stored_a = dict(_seat_credential(), accessToken="fake-stored-login-token-a")
    store = FakeCredentialStore(
        {
            seat_config: _seat_credential(),
            destination_config: _dest_credential(),
            world.legacy("max-a"): stored_a,
        }
    )
    switch = _make_switch(
        database,
        world.registry,
        credential_store=store,
        barrier=_succeeding_barrier(seat_config, destination_config),
        accounts=world.accounts,
    )
    outcome = asyncio.run(
        switch.execute(
            cell_id="cell-demo",
            session_id=SESSION_ID,
            worker_generation=generation,
            source_alias="max-a",
            destination_alias="max-b",
        )
    )
    assert outcome.ok and outcome.phase == "completed"
    assert store.read(seat_config)["accessToken"] == DEST_TOKEN

    seeder = SeatStoreSeed(database, _switch_layout(tmp_path), store)
    results = asyncio.run(seed_every_slot(seeder, ("max-a",), now=NOW))

    assert [result.status for result in results] == [SeedStatus.SWITCHED]
    assert not results[0].store_written
    assert store.read(seat_config)["accessToken"] == DEST_TOKEN
    # And the switch that owns the mirror still finds exactly what it
    # wrote there, so its own refresh path keeps working.
    refreshed = asyncio.run(switch.refresh_mirror(outcome.switch_id))
    assert refreshed.ok and refreshed.phase == "mirror_current"
    # The stored login was never written by any of it.
    assert store.read(world.legacy("max-a")) == stored_a


def test_a_switch_away_from_a_seat_the_seed_populated_completes(
    database: Database, switch_world: Any, tmp_path: Path
) -> None:
    """Packet 2. The source seat is populated by the REAL seed -- an
    access-only mirror of max-a's stored login, which is the only shape a
    seat-private slot ever has before its first switch. Switching away
    from it used to refuse ``source_credential_unavailable``, because only
    a completed switch could say where the account's complete credential
    lives; the seed's own journal entry says it just as well."""

    from datetime import timedelta

    from hermes_orchestrator.account_switch import _live_version as live_version
    from tests.test_account_switch import (
        DEST_TOKEN,
        SESSION_ID,
        FakeCredentialStore,
        _dest_credential,
        _make_switch,
        _seat_credential,
        _seed_capacity_observation,
        _seed_switchable_cell,
        _succeeding_barrier,
    )
    from tests.test_account_switch import (
        NOW as SWITCH_NOW,
    )

    world = switch_world
    generation = _seed_switchable_cell(database, profile_alias="max-a")
    _seed_capacity_observation(
        database,
        "max-b",
        state="available",
        observed_at=SWITCH_NOW - timedelta(minutes=5),
    )
    seat_config, destination_config = world.private("max-a"), world.private("max-b")
    stored_a = _seat_credential()
    store = FakeCredentialStore(
        {
            # The stored login of max-a (complete, with its refresh grant)
            # and the destination seat. NOTHING in max-a's seat store:
            # the seed is what fills it.
            world.legacy("max-a"): stored_a,
            destination_config: _dest_credential(),
        }
    )
    seeded = asyncio.run(
        SeatStoreSeed(database, _switch_layout(tmp_path), store).seed(
            "max-a", "max-a", now=NOW
        )
    )
    assert seeded.status is SeedStatus.SEEDED and seeded.config_dir == seat_config
    assert "refreshToken" not in store.read(seat_config)

    switch = _make_switch(
        database,
        world.registry,
        credential_store=store,
        barrier=_succeeding_barrier(seat_config, destination_config),
        accounts=world.accounts,
    )
    outcome = asyncio.run(
        switch.execute(
            cell_id="cell-demo",
            session_id=SESSION_ID,
            worker_generation=generation,
            source_alias="max-a",
            destination_alias="max-b",
        )
    )

    assert outcome.ok and outcome.phase == "completed"
    assert store.read(seat_config)["accessToken"] == DEST_TOKEN
    # The seed's write and the switch's adoption write, both into the
    # seat-private directory and nowhere else.
    assert {path for path, _ in store.write_calls} == {str(seat_config)}
    assert store.read(world.legacy("max-a")) == stored_a
    # Critique of 6c3a5d3d, F4: rule 3b COPIES NOTHING. The account's one
    # refresh grant stays in its stored login (INFRA-388: one holder per
    # grant), so nothing is preserved under the seat's account key and
    # the preserved vault is untouched -- the candidate used to copy the
    # complete credential there, and a rollback then wrote it into the
    # seat store.
    assert store.preserve_calls == []
    assert store.read_preserved(live_version(stored_a)) is None
    adopted = next(
        event
        for event in switch._switch_events(outcome.switch_id)
        if event.event_type == "account_switch.store_adopted"
    )
    assert adopted.payload["full_credential_source"] == "stored_login:max-a"
    assert adopted.payload.get("preserved_credential_version") is None


def test_the_startup_seed_pass_journals_one_event_per_seeded_alias(
    tmp_path: Path,
) -> None:
    """Packet 3. ``open_runtime`` runs the first seed pass on a helper
    thread (``_run_to_completion``), and the state database's connection
    belongs to the thread that opened it -- so every statement the seed's
    journal write issued raised ``ProgrammingError``, ``seed_every_slot``
    turned it into a refused result for that slot, and the pass wrote four
    seat stores and journaled nothing. The pass now opens its own
    connection on its own thread: one event per seeded alias, in the same
    transaction as the store write it describes."""

    from hermes_orchestrator.config import load_settings
    from hermes_orchestrator.runtime import open_runtime
    from tests.test_runtime import EligibleProfileCommand, FakeKeychain, active_repo
    from tests.test_seat_private_launch import RUNTIME_ALIASES, FakeStore
    from tests.test_seat_private_launch import _login as _runtime_login

    repo_root, state_dir = active_repo(tmp_path)
    seat_root = tmp_path / "seats"
    (repo_root / "config" / "seats.yaml").write_text(
        f"enabled: true\nseat_root: {seat_root}\n", encoding="utf-8"
    )
    store = FakeStore(
        seat_root, {tmp_path / alias: _runtime_login() for alias in RUNTIME_ALIASES}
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
        written = sorted(
            Path(path).name for path in store.items if str(seat_root) in path
        )
        rows = runtime.database.execute(
            "SELECT aggregate_id, COUNT(*) FROM events WHERE event_type=? "
            "GROUP BY aggregate_id ORDER BY aggregate_id",
            (SEEDED_EVENT,),
        ).fetchall()
    finally:
        runtime.close()

    assert written == sorted(RUNTIME_ALIASES)
    assert [(str(row[0]), row[1]) for row in rows] == [
        (alias, 1) for alias in sorted(RUNTIME_ALIASES)
    ]


# --------------------------------------------------------------------------
# Critique of `6c3a5d3d` -- F1, F2, F3, F8 (the seed's ownership rule).
# --------------------------------------------------------------------------


def test_a_skip_never_shadows_the_seeds_own_seeded_event(world: World) -> None:
    """F1 (blocker). ``_owns_seat_store`` used to read the newest
    seat-store event of EITHER type, so one ``seat_store.seed_skipped``
    shadowed the ``seat_store.seeded`` that records this seed's own
    mirror: the seed then refused a store whose live version is EXACTLY
    the ``mirror_version`` its own event names, answered ``switched``,
    and never refreshed that slot again -- while the detail text blamed
    a completed account switch. The slot's access token then expired and
    the seat could not launch.

    A completed switch IS bound to this seat here, so the adoption
    clause (F2) cannot rescue it: only reading the newest
    ``seat_store.seeded`` can."""

    seat = world.seat_dir("max-a")
    world.seed()
    own_mirror = dict(world.store.items[str(seat)])
    world.bind_a_completed_switch()

    # A switch moves the seat onto max-b; the seed skips it, and that
    # skip is now the slot's newest seat-store event.
    world.store.items[str(seat)] = _login("fake-access-token-b1", refresh=None)
    assert world.seed().status is SeedStatus.SWITCHED
    assert [entry["reason"] for entry in world.skips()] == ["switched"]

    # The slot is handed back -- the store again holds exactly the mirror
    # the newest ``seat_store.seeded`` RECORDED -- and the stored login
    # rotates, so that mirror is now stale and must be refreshed.
    world.store.items[str(seat)] = own_mirror
    world.store.items[str(world.account_dir("max-a"))] = _login(FAKE_ACCESS_2)

    result = world.seed()

    assert result.status is SeedStatus.SEEDED and result.store_written
    assert world.store.items[str(seat)]["accessToken"] == FAKE_ACCESS_2
    assert len(world.events()) == 2
    assert world.events()[-1]["mirror_version"] == _live_version(
        _login(FAKE_ACCESS_2)
    )


def test_a_crash_then_a_rotation_still_converges(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """F2 (major), the crash-then-rotate shape. Packet 3's own window --
    a store write that landed with its event rolled back -- converged
    only while the stored login had not rotated in between. One rotation
    and the store matched neither the live mirror nor any journaled one,
    so the seed answered ``switched`` FOREVER and the seat stayed pinned
    to the pre-crash token.

    Nothing claims this seat (no ``account_switch.bound``), so the seed
    adopts it."""

    seat = world.seat_dir("max-a")
    world.seed()
    world.store.items[str(world.account_dir("max-a"))] = _login(FAKE_ACCESS_2)

    def crash(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("simulated crash before the event")

    with monkeypatch.context() as patch:
        patch.setattr(world.seeder._events, "append", crash)
        with pytest.raises(RuntimeError):
            world.seed()
    assert world.store.items[str(seat)]["accessToken"] == FAKE_ACCESS_2
    assert [event["mirror_version"] for event in world.events()] == [
        _live_version(_login())
    ]

    # The stored login rotates ONCE MORE before the next pass.
    world.store.items[str(world.account_dir("max-a"))] = _login("fake-access-token-a3")

    result = world.seed()

    assert result.status is SeedStatus.SEEDED and result.store_written
    assert world.store.items[str(seat)]["accessToken"] == "fake-access-token-a3"
    assert world.skips() == []


def test_an_unclaimed_access_only_store_is_adopted_and_journaled(
    world: World,
) -> None:
    """F2, the DEPLOYED shape: every seat store the pre-correction
    startup pass wrote, and the INFRA-406 interim shape, journaled
    nothing ever. Once the stored login rotated, such a store was
    ``switched`` for good -- and because the seed would not journal a
    store it thought it did not own, the SWITCH side stayed refused too
    (F5a): the two fail-closed states fed each other.

    Nothing claims the seat, so the seed adopts it and journals which
    account it mirrors -- which is exactly what an account switch away
    from that seat needs."""

    seat = world.seat_dir("max-a")
    world.store.items[str(seat)] = {
        key: value
        for key, value in _login().items()
        if key not in ("refreshToken", "refreshTokenExpiresAt")
    }
    world.store.items[str(world.account_dir("max-a"))] = _login(FAKE_ACCESS_2)

    result = world.seed()

    assert result.status is SeedStatus.SEEDED and result.store_written
    assert world.store.items[str(seat)]["accessToken"] == FAKE_ACCESS_2
    events = world.events()
    assert len(events) == 1
    assert events[0]["account_alias"] == "max-a"
    assert events[0]["stored_login_dir"] == str(world.account_dir("max-a"))

    # And a store a completed switch DOES claim is still never adopted.
    world.bind_a_completed_switch()
    world.store.items[str(seat)] = _login("fake-access-token-b1", refresh=None)
    world.store.write_calls.clear()

    assert world.seed().status is SeedStatus.SWITCHED
    assert world.store.write_calls == []


def test_the_store_write_never_holds_the_state_databases_writer(
    world: World, tmp_path: Path
) -> None:
    """F3 (major). The seed held ``BEGIN IMMEDIATE`` -- the state
    database's single writer -- across the external ``security``
    keychain write, which is bounded by 30 s, exactly
    ``db.DEFAULT_BUSY_TIMEOUT_MS``. Hook gates wait
    ``HOOK_GATE_BUSY_TIMEOUT_MS`` (5 s) and refuse CLOSED on ``database
    is locked``, and the startup pass is only WAIT-bounded, so a stuck
    seed kept that lock after ``open_runtime`` had returned.

    A competing writer with a 150 ms busy timeout must get through while
    the seed's store write is in flight."""

    import sqlite3

    outcome: list[str] = []
    in_the_write = threading.Event()

    def slow_write() -> None:
        in_the_write.set()
        time.sleep(1.0)

    world.store.before_write = slow_write

    def competing_writer() -> None:
        in_the_write.wait(timeout=30)
        connection = sqlite3.connect(str(tmp_path / "state.db"), timeout=0.15)
        try:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute("SELECT COUNT(*) FROM events")
            connection.execute("COMMIT")
            outcome.append("committed")
        except sqlite3.OperationalError as error:
            outcome.append(f"OperationalError: {error}")
        finally:
            connection.close()

    thread = threading.Thread(target=competing_writer)
    thread.start()
    try:
        result = world.seed()
    finally:
        thread.join(timeout=30)
    world.store.before_write = None

    assert not thread.is_alive()
    assert outcome == ["committed"]
    assert result.status is SeedStatus.SEEDED and result.store_written
    # The event still landed, in its own short transaction.
    assert len(world.events()) == 1


def test_a_human_login_is_journaled_like_every_other_skip(world: World) -> None:
    """F8. ``SWITCHED`` journaled a deduplicated
    ``seat_store.seed_skipped``; ``LOGIN_PRESENT`` -- the same "honored,
    zero credential writes" decision -- journaled nothing, so a human
    ``/login`` that pins a slot forever was invisible in the journal."""

    seat = world.seat_dir("max-a")
    world.seed()
    world.store.items[str(seat)] = _login("fake-access-token-human", FAKE_REFRESH)
    world.store.write_calls.clear()

    result = world.seed()

    assert result.status is SeedStatus.LOGIN_PRESENT
    assert world.store.write_calls == []
    skips = world.skips()
    assert [entry["reason"] for entry in skips] == ["login_present"]
    assert skips[0]["slot_alias"] == "max-a"
    assert skips[0]["live_version"] == _live_version(
        _login("fake-access-token-human", FAKE_REFRESH)
    )
    # The stored login is not even READ on this path, so there is no
    # declined mirror to name.
    assert skips[0]["declined_version"] is None
    assert not any(FAKE_REFRESH in str(entry) for entry in skips)

    # Deduplicated exactly like the switched skip: every later tick says
    # nothing new about the same state.
    assert world.seed().status is SeedStatus.LOGIN_PRESENT
    assert len(world.skips()) == 1

    # A DIFFERENT login is a different state and is said once more.
    world.store.items[str(seat)] = _login("fake-access-token-human-2", FAKE_REFRESH)
    assert world.seed().status is SeedStatus.LOGIN_PRESENT
    assert len(world.skips()) == 2


# --------------------------------------------------------------------------
# Critique of `6c3a5d3d` -- F4, F5a and packet 2's refusal branches (Q5).
# --------------------------------------------------------------------------


def _switch_pieces(database: Database, world: Any) -> Any:
    """The real switch composition packet 2 runs through, with max-a's
    seat store EMPTY: the seed is what fills it."""

    from datetime import timedelta

    from tests.test_account_switch import NOW as SWITCH_NOW
    from tests.test_account_switch import (
        FakeCredentialStore,
        _dest_credential,
        _seat_credential,
        _seed_capacity_observation,
        _seed_switchable_cell,
    )

    generation = _seed_switchable_cell(database, profile_alias="max-a")
    _seed_capacity_observation(
        database,
        "max-b",
        state="available",
        observed_at=SWITCH_NOW - timedelta(minutes=5),
    )
    stored_a = _seat_credential()
    store = FakeCredentialStore(
        {
            world.legacy("max-a"): stored_a,
            world.private("max-b"): _dest_credential(),
        }
    )
    return generation, store, stored_a


def _execute_switch(database: Database, world: Any, store: Any) -> Any:
    from tests.test_account_switch import _make_switch, _succeeding_barrier

    switch = _make_switch(
        database,
        world.registry,
        credential_store=store,
        barrier=_succeeding_barrier(world.private("max-a"), world.private("max-b")),
        accounts=world.accounts,
    )
    return switch


def test_a_switch_from_a_seat_no_seed_journaled_names_its_clearing_command(
    database: Database, switch_world: Any, tmp_path: Path
) -> None:
    """F5a (major). A seat store holding an access-only mirror that no
    ``seat_store.seeded`` names -- the INFRA-406 interim shape, and every
    store the pre-correction startup pass wrote -- refused
    ``source_credential_unavailable`` naming NO clearing command, which
    the operator rule forbids. It is also the state F1/F2 made
    permanent, because the seed would not journal a store it thought it
    did not own.

    The refusal now names the command, and with F2 that command (and the
    maintenance tick, which runs it) actually clears it."""

    from hermes_orchestrator.account_switch import (
        AccountSwitchRefused,
        open_switch_for_cell,
    )
    from hermes_orchestrator.seat_store import seed_every_slot
    from tests.test_account_switch import DEST_TOKEN, SESSION_ID

    world = switch_world
    generation, store, stored_a = _switch_pieces(database, world)
    seat_config = world.private("max-a")
    # A STALE access-only mirror nobody journaled.
    store._stores[str(seat_config)] = {
        key: value
        for key, value in dict(stored_a, accessToken="fake-stale-mirror-a").items()
        if key not in ("refreshToken", "refreshTokenExpiresAt")
    }
    switch = _execute_switch(database, world, store)
    writes_before = list(store.write_calls)

    with pytest.raises(AccountSwitchRefused) as excinfo:
        asyncio.run(
            switch.execute(
                cell_id="cell-demo",
                session_id=SESSION_ID,
                worker_generation=generation,
                source_alias="max-a",
                destination_alias="max-b",
            )
        )

    assert excinfo.value.reason == "source_credential_unavailable"
    detail = str(excinfo.value)
    assert "seat-store reseed --alias max-a" in detail
    assert "--replace-login" in detail
    assert "SEAT_STORE_SEED_INTERVAL_SECONDS" in detail
    assert store.write_calls == writes_before  # zero writes
    # The refused switch is given up explicitly, exactly as an operator
    # would before running the command the refusal names.
    open_id = open_switch_for_cell(database, "cell-demo")
    assert open_id is not None
    asyncio.run(
        switch.abandon(open_id, by="operator", reason="clearing the refusal")
    )

    # The named command clears it: one maintenance pass ADOPTS the
    # unclaimed store and journals which account it mirrors ...
    results = asyncio.run(
        seed_every_slot(
            SeatStoreSeed(database, _switch_layout(tmp_path), store),
            ("max-a",),
            now=NOW,
        )
    )
    assert [result.status for result in results] == [SeedStatus.SEEDED]
    assert results[0].store_written

    # ... and the switch away then completes.
    outcome = asyncio.run(
        switch.execute(
            cell_id="cell-demo",
            session_id=SESSION_ID,
            worker_generation=generation,
            source_alias="max-a",
            destination_alias="max-b",
        )
    )
    assert outcome.ok and outcome.phase == "completed"
    assert store.read(seat_config)["accessToken"] == DEST_TOKEN
    assert store.read(world.legacy("max-a")) == stored_a
    assert store.preserve_calls == []


@pytest.mark.parametrize("damage", ["incomplete", "rotated"])
def test_rule_3b_refuses_a_stored_login_that_cannot_prove_the_seat(
    database: Database, switch_world: Any, tmp_path: Path, damage: str
) -> None:
    """Packet 2's refusal branches, which had no test at all (Q5).

    ``incomplete``: the stored login no longer holds a refresh grant, so
    there is no complete credential for the seat's account anywhere.
    ``rotated``: it holds a DIFFERENT credential version than the seat
    store, so it no longer proves which account the mirror belongs to --
    and that refusal names ``--replace-login`` as the escalation for a
    store a plain reseed may not adopt (F5b).

    Both are zero-write, and the stored login is byte-identical after.

    The fourth branch the critique lists -- "the seed event no longer
    names this alias" -- is GONE: rule 3b used to re-read the same
    lookup its source alias came from and refuse if it had changed
    (F11). Only a ``profiles.yaml`` edit between two phases of one
    switch could do that, which every other path in this module treats
    as reconfiguration."""

    from hermes_orchestrator.account_switch import AccountSwitchRefused
    from tests.test_account_switch import SESSION_ID

    world = switch_world
    generation, store, stored_a = _switch_pieces(database, world)
    seeded = asyncio.run(
        SeatStoreSeed(database, _switch_layout(tmp_path), store).seed(
            "max-a", "max-a", now=NOW
        )
    )
    assert seeded.status is SeedStatus.SEEDED
    if damage == "incomplete":
        store._stores[str(world.legacy("max-a"))] = {
            key: value
            for key, value in stored_a.items()
            if key not in ("refreshToken", "refreshTokenExpiresAt")
        }
    else:
        store._stores[str(world.legacy("max-a"))] = dict(
            stored_a, accessToken="fake-rotated-stored-login-a"
        )
    stored_after = dict(store.read(world.legacy("max-a")))
    switch = _execute_switch(database, world, store)
    writes_before = list(store.write_calls)

    with pytest.raises(AccountSwitchRefused) as excinfo:
        asyncio.run(
            switch.execute(
                cell_id="cell-demo",
                session_id=SESSION_ID,
                worker_generation=generation,
                source_alias="max-a",
                destination_alias="max-b",
            )
        )

    assert excinfo.value.reason == "source_credential_unavailable"
    detail = str(excinfo.value)
    if damage == "incomplete":
        assert "no complete credential" in detail
        assert str(world.legacy("max-a")) in detail  # where to log in
    else:
        assert "has rotated since this seat was seeded" in detail
        assert "seat-store reseed --alias max-a" in detail
        # F5b: a plain reseed clears this only while the seat store is
        # one the seed may adopt; the escalation is named here.
        assert "--replace-login" in detail
    # Zero writes anywhere, and nothing preserved.
    assert store.write_calls == writes_before
    assert store.preserve_calls == []
    assert store.read(world.legacy("max-a")) == stored_after


def test_rule_3b_copies_nothing_and_its_rollback_re_mirrors_access_only(
    database: Database, switch_world: Any, tmp_path: Path
) -> None:
    """F4 (major, lead decision). Rule 3b used to COPY a complete
    credential -- refresh grant included -- out of the stored login into
    the account-keyed preserved item, and a rollback then wrote that
    complete credential into the SEAT store. The account's grant then
    existed in two stores, the seat renewed natively and could rotate
    the stored login the operator rule protects, and the seat was
    ``LOGIN_PRESENT`` to the seed for good.

    Rule 3b now takes the rule-2 shape: it proves the version, writes
    NOTHING, and the rollback re-mirrors the stored login ACCESS-ONLY --
    so no canonical grant is ever duplicated (INFRA-388: one holder per
    grant) and the seat ends as a mirror the seed owns again."""

    from hermes_orchestrator.account_switch import AccountSwitchRefused
    from hermes_orchestrator.account_switch import _live_version as live_version
    from tests.test_account_switch import SESSION_ID, FakeBarrier, _make_switch

    world = switch_world
    generation, store, stored_a = _switch_pieces(database, world)
    seat_config = world.private("max-a")
    asyncio.run(
        SeatStoreSeed(database, _switch_layout(tmp_path), store).seed(
            "max-a", "max-a", now=NOW
        )
    )
    mirror = dict(store.read(seat_config))
    assert "refreshToken" not in mirror

    switch = _make_switch(
        database,
        world.registry,
        credential_store=store,
        barrier=FakeBarrier(inference_sequence=["capped", "capped", "capped"]),
        accounts=world.accounts,
    )
    with pytest.raises(AccountSwitchRefused) as excinfo:
        asyncio.run(
            switch.execute(
                cell_id="cell-demo",
                session_id=SESSION_ID,
                worker_generation=generation,
                source_alias="max-a",
                destination_alias="max-b",
            )
        )

    assert excinfo.value.reason == "barrier_failed"
    switch_id = excinfo.value.switch_id
    assert switch_id is not None
    receipt = next(
        event.payload
        for event in reversed(switch._switch_events(switch_id))
        if event.event_type == "account_switch.rolled_back"
    )
    assert receipt["restore_source"] == "stored_login:max-a"
    assert receipt["restored_credential_version"] == live_version(stored_a)

    # NOTHING was preserved: the grant stayed in exactly one store.
    assert store.preserve_calls == []
    assert store.restore_calls == []
    assert store.read_preserved(live_version(stored_a)) is None
    # The seat holds an ACCESS-ONLY mirror again -- never the grant --
    # so it is not LOGIN_PRESENT to the seed.
    restored = store.read(seat_config)
    assert "refreshToken" not in restored and "refreshTokenExpiresAt" not in restored
    assert restored == mirror
    # The stored login was read and never written.
    assert store.read(world.legacy("max-a")) == stored_a
    assert str(world.legacy("max-a")) not in {path for path, _ in store.write_calls}

    # And the seed owns the seat again: the next pass is a plain replay.
    after = asyncio.run(
        SeatStoreSeed(database, _switch_layout(tmp_path), store).seed(
            "max-a", "max-a", now=NOW
        )
    )
    assert after.status is SeedStatus.SEEDED and not after.store_written


# -- correction 1d541f3b ---------------------------------------------------
#
# Packet 1: a seat the seed populated can be switched away from REPEATEDLY
# (a -> b, then b -> c), exactly like one populated by hand. Packet 2: the
# documented hand-back (``seat-store reseed --alias X --replace-login``)
# ends the binding the completed switch holds, so a later switch away is
# accepted instead of refusing ``source_account_changed`` for good.

C_TOKEN = "c-access-token-FAKE-0009"
C_REFRESH = "c-refresh-token-FAKE-0010"


def _seeded_switch_world(
    database: Database, world: Any, tmp_path: Path, aliases: tuple[str, ...]
) -> Any:
    """``aliases`` each seeded by the REAL seed from its own stored login
    -- an access-only mirror with no refresh grant, which is the only
    shape a seat-private slot has before its first switch and the one the
    deployed maintenance tick produces for every slot."""

    from datetime import timedelta

    from hermes_orchestrator.seat_store import seed_every_slot
    from tests.test_account_switch import NOW as SWITCH_NOW
    from tests.test_account_switch import (
        FakeCredentialStore,
        _dest_credential,
        _seat_credential,
        _seed_capacity_observation,
        _seed_switchable_cell,
    )

    generation = _seed_switchable_cell(database, profile_alias="max-a")
    for alias in ("max-b", "max-c"):
        _seed_capacity_observation(
            database,
            alias,
            state="available",
            observed_at=SWITCH_NOW - timedelta(minutes=5),
        )
    stored = {
        "max-a": _seat_credential(),
        "max-b": _dest_credential(),
        "max-c": dict(
            _dest_credential(), accessToken=C_TOKEN, refreshToken=C_REFRESH
        ),
    }
    store = FakeCredentialStore(
        {world.legacy(alias): stored[alias] for alias in stored}
    )
    seeder = SeatStoreSeed(database, _switch_layout(tmp_path), store)
    results = asyncio.run(seed_every_slot(seeder, aliases, now=NOW))
    assert [result.status for result in results] == [SeedStatus.SEEDED] * len(
        aliases
    )
    for alias in aliases:
        assert "refreshToken" not in store.read(world.private(alias))
    return generation, store, seeder, stored


def _switch_for(
    database: Database,
    world: Any,
    store: Any,
    source: str,
    destination: str,
    *,
    nonce: str = "nonce-1",
) -> Any:
    """``nonce`` identifies the ATTEMPT: a second switch between the same
    two aliases on the same cell is a different switch and needs its own
    (the switch id is derived from the linkage plus the nonce)."""

    from tests.test_account_switch import _make_switch, _succeeding_barrier

    return _make_switch(
        database,
        world.registry,
        credential_store=store,
        barrier=_succeeding_barrier(
            world.private(source), world.private(destination)
        ),
        accounts=world.accounts,
        nonce=nonce,
    )


def _switch_from_a_seat_running(
    database: Database,
    world: Any,
    store: Any,
    destination: str,
    identity: Any,
    *,
    nonce: str = "nonce-1",
) -> Any:
    """The composition for a SECOND switch of max-a: the seat now runs the
    account its first switch moved it onto, so the identity double answers
    that account for the seat's own directory (what a live
    ``claude auth status`` in that pane would say)."""

    from tests.test_account_switch import (
        _ALIAS_IDENTITY,
        FakeAccountIdentity,
        _make_switch,
        _succeeding_barrier,
    )

    identities = {
        str(world.registry.get(alias).config_dir): alias_identity
        for alias, alias_identity in _ALIAS_IDENTITY.items()
    }
    identities[str(world.private("max-a"))] = identity
    return _make_switch(
        database,
        world.registry,
        credential_store=store,
        barrier=_succeeding_barrier(
            world.private("max-a"), world.private(destination)
        ),
        accounts=world.accounts,
        account_identity=FakeAccountIdentity(identities),
        nonce=nonce,
    )


def test_a_seeded_seat_can_be_switched_away_from_twice(
    database: Database, switch_world: Any, tmp_path: Path
) -> None:
    """Packet 1. max-a -> max-b completes, and the SAME seat then
    switches to max-c -- the sequence a rotating seat actually performs.

    Was: with a ``bound`` row present the source's complete credential was
    resolved from that row's destination PROFILE store, which under seat
    stores holds only an access-only mirror, so the second switch refused
    ``source_credential_unavailable`` naming no clearing command. A
    hand-populated seat (``test_probe_413d4c``'s control, and the
    ``seat_private_world`` tests) switched again and again, so nothing saw
    it. The destination slot's own seed record names where that account's
    complete credential is stored, and rule 3b reads it -- copying
    nothing, exactly as it does for a seat with no completed switch."""

    from hermes_orchestrator.account_switch import (
        STORED_LOGIN_SOURCE_KIND,
        _latest_bound_for_seat,
    )
    from tests.test_account_switch import (
        DEST_ACCOUNT_UUID,
        DEST_IDENTITY,
        DEST_TOKEN,
        SESSION_ID,
        _write_login_artifact,
    )

    world = switch_world
    generation, store, _seeder, stored = _seeded_switch_world(
        database, world, tmp_path, ("max-a", "max-b", "max-c")
    )
    seat_config = world.private("max-a")

    first = asyncio.run(
        _switch_for(database, world, store, "max-a", "max-b").execute(
            cell_id="cell-demo",
            session_id=SESSION_ID,
            worker_generation=generation,
            source_alias="max-a",
            destination_alias="max-b",
        )
    )
    assert first.ok and first.phase == "completed"
    assert store.read(seat_config)["accessToken"] == DEST_TOKEN
    # What the live process leaves behind in the seat it now runs.
    _write_login_artifact(seat_config, DEST_ACCOUNT_UUID)

    second_switch = _switch_from_a_seat_running(
        database, world, store, "max-c", DEST_IDENTITY
    )
    second = asyncio.run(
        second_switch.execute(
            cell_id="cell-demo",
            session_id=SESSION_ID,
            worker_generation=generation,
            source_alias="max-a",
            destination_alias="max-c",
        )
    )

    assert second.ok and second.phase == "completed"
    assert store.read(seat_config)["accessToken"] == C_TOKEN
    # The source of max-b's account's complete credential is max-b's
    # STORED login, resolved from max-b's own seed record -- and, like
    # every other rule-3b switch, nothing is copied: the grant stays in
    # the one store that holds it (INFRA-388).
    verified = next(
        event.payload
        for event in second_switch._switch_events(second.switch_id)
        if event.event_type == "account_switch.destination_verified"
    )
    assert verified["full_credential_source_kind"] == STORED_LOGIN_SOURCE_KIND
    assert verified["full_credential_source_alias"] == "max-b"
    assert verified["full_credential_source_dir"] == str(world.legacy("max-b"))
    adopted = next(
        event.payload
        for event in second_switch._switch_events(second.switch_id)
        if event.event_type == "account_switch.store_adopted"
    )
    assert adopted["full_credential_source"] == "stored_login:max-b"
    assert store.preserve_calls == []
    # Every stored login was read and never written, and only the
    # seat-private directories were written at all.
    for alias in ("max-a", "max-b", "max-c"):
        assert store.read(world.legacy(alias)) == stored[alias]
    assert {path for path, _ in store.write_calls} <= {
        str(world.private(alias)) for alias in ("max-a", "max-b", "max-c")
    }
    # The seat is bound to its newest destination, so a THIRD switch
    # would resolve max-c's stored login the same way.
    assert _latest_bound_for_seat(database, "max-a")["destination_alias"] == "max-c"


def test_a_second_switch_names_the_command_that_clears_an_unseeded_destination(
    database: Database, switch_world: Any, tmp_path: Path
) -> None:
    """Packet 1's refusal branch. The seat runs the account of a
    destination whose own store is an access-only mirror NO
    ``seat_store.seeded`` names (the INFRA-406 interim shape of that
    slot): there is no record of where that account's complete credential
    is stored, so the switch refuses with zero writes -- and names the
    command that clears it, which one real seed pass then does."""

    from hermes_orchestrator.account_switch import (
        AccountSwitchRefused,
        open_switch_for_cell,
    )
    from hermes_orchestrator.seat_store import seed_every_slot
    from tests.test_account_switch import (
        DEST_ACCOUNT_UUID,
        DEST_IDENTITY,
        SESSION_ID,
        _write_login_artifact,
    )

    world = switch_world
    generation, store, seeder, _stored = _seeded_switch_world(
        database, world, tmp_path, ("max-a", "max-c")
    )
    # max-b is the INTERIM shape: an access-only mirror of its stored
    # login that no seed journaled.
    store._stores[str(world.private("max-b"))] = {
        key: value
        for key, value in store.read(world.legacy("max-b")).items()
        if key not in ("refreshToken", "refreshTokenExpiresAt")
    }
    seat_config = world.private("max-a")
    asyncio.run(
        _switch_for(database, world, store, "max-a", "max-b").execute(
            cell_id="cell-demo",
            session_id=SESSION_ID,
            worker_generation=generation,
            source_alias="max-a",
            destination_alias="max-b",
        )
    )
    _write_login_artifact(seat_config, DEST_ACCOUNT_UUID)
    second = _switch_from_a_seat_running(
        database, world, store, "max-c", DEST_IDENTITY
    )
    writes_before = list(store.write_calls)

    with pytest.raises(AccountSwitchRefused) as excinfo:
        asyncio.run(
            second.execute(
                cell_id="cell-demo",
                session_id=SESSION_ID,
                worker_generation=generation,
                source_alias="max-a",
                destination_alias="max-c",
            )
        )

    assert excinfo.value.reason == "source_credential_unavailable"
    detail = str(excinfo.value)
    assert "seat-store reseed --alias max-b" in detail
    assert "--replace-login" in detail
    assert store.write_calls == writes_before  # zero writes
    open_id = open_switch_for_cell(database, "cell-demo")
    assert open_id is not None
    asyncio.run(
        second.abandon(open_id, by="operator", reason="clearing the refusal")
    )

    # The named command clears it: one pass ADOPTS max-b's unclaimed
    # store (nothing binds max-b as a SEAT) and journals which account it
    # mirrors -- and the switch away then completes.
    results = asyncio.run(seed_every_slot(seeder, ("max-b",), now=NOW))
    assert [result.status for result in results] == [SeedStatus.SEEDED]
    outcome = asyncio.run(
        second.execute(
            cell_id="cell-demo",
            session_id=SESSION_ID,
            worker_generation=generation,
            source_alias="max-a",
            destination_alias="max-c",
        )
    )
    assert outcome.ok and outcome.phase == "completed"
    assert store.read(seat_config)["accessToken"] == C_TOKEN
    assert store.preserve_calls == []


def test_the_documented_hand_back_releases_the_seats_binding(
    database: Database, switch_world: Any, tmp_path: Path
) -> None:
    """Packet 2. ``seat-store reseed --alias max-a --replace-login`` is
    the hand-back the operations table sanctions for a switched seat. It
    put max-a's own login back in the seat while the seat's newest
    ``account_switch.bound`` row still named max-b, so every later switch
    away from max-a refused ``source_account_changed`` -- with no command
    that cleared it, and ``--replace-login`` itself the sanctioned path
    into it.

    The seed now journals ONE ``account_switch.handed_back`` on the
    switch that held the seat, in the same transaction as its own
    ``seat_store.seeded``, and the newest-bound lookup treats it as
    terminating the binding."""

    from hermes_orchestrator.account_switch import (
        HANDED_BACK_EVENT,
        AccountSwitch,
        _latest_bound_for_seat,
    )
    from hermes_orchestrator.seat_store import seed_every_slot
    from tests.test_account_switch import DEST_TOKEN, SEAT_TOKEN, SESSION_ID

    world = switch_world
    generation, store, seeder, stored = _seeded_switch_world(
        database, world, tmp_path, ("max-a", "max-b", "max-c")
    )
    seat_config = world.private("max-a")
    first = asyncio.run(
        _switch_for(database, world, store, "max-a", "max-b").execute(
            cell_id="cell-demo",
            session_id=SESSION_ID,
            worker_generation=generation,
            source_alias="max-a",
            destination_alias="max-b",
        )
    )
    assert first.ok and store.read(seat_config)["accessToken"] == DEST_TOKEN
    assert _latest_bound_for_seat(database, "max-a") is not None

    handed = asyncio.run(
        seeder.seed("max-a", "max-a", now=NOW, replace_login=True)
    )

    assert handed.status is SeedStatus.SEEDED and handed.handed_back
    assert store.read(seat_config)["accessToken"] == SEAT_TOKEN
    # ONE event, on the switch that held the seat, naming what it
    # supersedes and the seed write that replaced the mirror.
    rows = database.execute(
        "SELECT aggregate_id, payload_json FROM events WHERE event_type=?",
        (HANDED_BACK_EVENT,),
    ).fetchall()
    assert len(rows) == 1
    payload = json.loads(rows[0][1])
    assert rows[0][0] == first.switch_id
    assert payload["seat_alias"] == "max-a"
    assert payload["destination_alias"] == "max-b"
    assert payload["superseded_bound_event_id"]
    assert payload["seed_event_id"]
    # Nothing binds the seat any more -- for the switch's own readers ...
    assert _latest_bound_for_seat(database, "max-a") is None
    assert (
        AccountSwitch._mirror_owner_for(database, "max-a", "max-b") is None
    )
    # ... and for the seed's ownership rule, which owns the store again.
    replay = asyncio.run(seed_every_slot(seeder, ("max-a",), now=NOW))
    assert [result.status for result in replay] == [SeedStatus.SEEDED]
    assert not replay[0].store_written and not replay[0].handed_back
    assert (
        database.execute(
            "SELECT count(*) FROM events WHERE event_type=?",
            (HANDED_BACK_EVENT,),
        ).fetchone()[0]
        == 1
    )

    # And the switch away that used to be refused for good completes.
    outcome = asyncio.run(
        _switch_for(database, world, store, "max-a", "max-c").execute(
            cell_id="cell-demo",
            session_id=SESSION_ID,
            worker_generation=generation,
            source_alias="max-a",
            destination_alias="max-c",
        )
    )
    assert outcome.ok and outcome.phase == "completed"
    assert store.read(seat_config)["accessToken"] == C_TOKEN
    assert store.preserve_calls == []
    for alias in ("max-a", "max-b", "max-c"):
        assert store.read(world.legacy(alias)) == stored[alias]


def test_a_plain_reseed_of_a_switched_seat_hands_nothing_back(
    world: World,
) -> None:
    """The other half of packet 2's rule: only a seed that actually WRITES
    its own account's mirror over the seat ends the binding. A plain
    reseed of a switched seat is still honored (``switched``, zero
    credential writes), so the completed switch keeps owning its mirror
    and ``refresh_mirror`` keeps it fresh."""

    from hermes_orchestrator.account_switch import (
        HANDED_BACK_EVENT,
        _latest_bound_for_seat,
    )

    world.seed()
    world.store.items[str(world.seat_dir("max-a"))] = _login(
        "fake-access-token-b1", refresh=None
    )
    world.bind_a_completed_switch("max-a")

    result = world.seed()

    assert result.status is SeedStatus.SWITCHED and not result.handed_back
    assert _latest_bound_for_seat(world.database, "max-a") is not None
    assert (
        world.database.execute(
            "SELECT count(*) FROM events WHERE event_type=?",
            (HANDED_BACK_EVENT,),
        ).fetchone()[0]
        == 0
    )
    world.assert_accounts_untouched()


def test_the_rollback_of_a_second_switch_re_mirrors_the_destinations_stored_login(
    database: Database, switch_world: Any, tmp_path: Path
) -> None:
    """Packet 1's rollback half. The seat runs max-b's account, so the
    read-only store a rollback re-mirrors it from is MAX-B's stored
    login, named by max-b's own seed record -- not max-a's, which holds
    another account entirely. The slot that record belongs to is derived
    from the seat's newest ``bound`` row at every time it is needed
    (verification, the rollback's source, and that rollback's positive
    proof), so all three answer the same directory."""

    from hermes_orchestrator.account_switch import AccountSwitchRefused
    from hermes_orchestrator.account_switch import _live_version as live_version
    from tests.test_account_switch import (
        _ALIAS_IDENTITY,
        DEST_ACCOUNT_UUID,
        DEST_IDENTITY,
        DEST_TOKEN,
        SESSION_ID,
        FakeAccountIdentity,
        FakeBarrier,
        _make_switch,
        _write_login_artifact,
    )

    world = switch_world
    generation, store, _seeder, stored = _seeded_switch_world(
        database, world, tmp_path, ("max-a", "max-b", "max-c")
    )
    seat_config = world.private("max-a")
    first = asyncio.run(
        _switch_for(database, world, store, "max-a", "max-b").execute(
            cell_id="cell-demo",
            session_id=SESSION_ID,
            worker_generation=generation,
            source_alias="max-a",
            destination_alias="max-b",
        )
    )
    assert first.ok
    mirror_of_b = dict(store.read(seat_config))
    _write_login_artifact(seat_config, DEST_ACCOUNT_UUID)
    identities = {
        str(world.registry.get(alias).config_dir): identity
        for alias, identity in _ALIAS_IDENTITY.items()
    }
    identities[str(seat_config)] = DEST_IDENTITY
    second = _make_switch(
        database,
        world.registry,
        credential_store=store,
        barrier=FakeBarrier(inference_sequence=["capped", "capped", "capped"]),
        accounts=world.accounts,
        account_identity=FakeAccountIdentity(identities),
    )

    with pytest.raises(AccountSwitchRefused) as excinfo:
        asyncio.run(
            second.execute(
                cell_id="cell-demo",
                session_id=SESSION_ID,
                worker_generation=generation,
                source_alias="max-a",
                destination_alias="max-c",
            )
        )

    assert excinfo.value.reason == "barrier_failed"
    receipt = next(
        event.payload
        for event in reversed(second._switch_events(excinfo.value.switch_id))
        if event.event_type == "account_switch.rolled_back"
    )
    assert receipt["restore_source"] == "stored_login:max-b"
    assert receipt["restored_credential_version"] == live_version(stored["max-b"])
    intent = next(
        event.payload
        for event in second._switch_events(excinfo.value.switch_id)
        if event.event_type == "account_switch.rollback_intended"
    )
    assert intent["restore_source_dir"] == str(world.legacy("max-b"))
    # The seat holds max-b's ACCESS-ONLY mirror again -- the account it
    # was running -- and nothing was preserved or copied anywhere.
    restored = store.read(seat_config)
    assert restored["accessToken"] == DEST_TOKEN and "refreshToken" not in restored
    assert restored == mirror_of_b
    assert store.preserve_calls == [] and store.restore_calls == []
    for alias in ("max-a", "max-b", "max-c"):
        assert store.read(world.legacy(alias)) == stored[alias]


def _a_pending_rollback_over_a_hand_back(
    database: Database, world: Any, tmp_path: Path
) -> tuple[Any, Any, Any, str, int, dict[str, Any]]:
    """INFRA-466's state, built exactly as the AO Reviewer's delta-5
    probe (``test_probe_413d5b``) builds it:

    1. max-a -> max-b completes, so the seat runs max-b's account from an
       access-only mirror a completed switch owns;
    2. max-a -> max-c adopts the seat store and then fails its barrier;
       its rollback's restore write RAISES (a keychain failure), so the
       switch refuses ``rollback_restore_failed`` with the rollback
       intent left PENDING and the switch OPEN;
    3. the operator hands the seat back to its own account with the one
       command the operations table sanctions for a switched seat --
       ``seat-store reseed --alias max-a --replace-login`` -- which
       rewrites the seat store and journals ``account_switch.handed_back``.

    Returns ``(store, second_switch, switch_id, generation, stored)``."""

    from hermes_orchestrator.account_switch import (
        AccountSwitchRefused,
        open_switch_for_cell,
    )
    from tests.test_account_switch import (
        _ALIAS_IDENTITY,
        DEST_ACCOUNT_UUID,
        DEST_IDENTITY,
        SESSION_ID,
        FakeAccountIdentity,
        FakeBarrier,
        _make_switch,
        _write_login_artifact,
    )

    generation, store, seeder, stored = _seeded_switch_world(
        database, world, tmp_path, ("max-a", "max-b", "max-c")
    )
    seat_config = world.private("max-a")
    first = asyncio.run(
        _switch_for(database, world, store, "max-a", "max-b").execute(
            cell_id="cell-demo",
            session_id=SESSION_ID,
            worker_generation=generation,
            source_alias="max-a",
            destination_alias="max-b",
        )
    )
    assert first.ok and first.phase == "completed"
    # The seat now RUNS max-b: its login artifact and its live identity
    # both name that account.
    _write_login_artifact(seat_config, DEST_ACCOUNT_UUID)
    identities = {
        str(world.registry.get(alias).config_dir): identity
        for alias, identity in _ALIAS_IDENTITY.items()
    }
    identities[str(seat_config)] = DEST_IDENTITY
    second = _make_switch(
        database,
        world.registry,
        credential_store=store,
        barrier=FakeBarrier(inference_sequence=["capped", "capped", "capped"]),
        accounts=world.accounts,
        account_identity=FakeAccountIdentity(identities),
    )

    # The rollback's own restore write is the one that fails: this
    # switch's FIRST seat write is its adoption, the second the restore.
    original = store.write_access_only
    seat_writes = {"n": 0}

    def flaky(config_dir: Path, credential: Mapping[str, Any]) -> None:
        if str(config_dir) == str(seat_config):
            seat_writes["n"] += 1
            if seat_writes["n"] == 2:
                raise OSError("simulated keychain failure on the rollback restore")
        original(config_dir, credential)

    store.write_access_only = flaky  # type: ignore[method-assign]
    try:
        with pytest.raises(AccountSwitchRefused) as excinfo:
            asyncio.run(
                second.execute(
                    cell_id="cell-demo",
                    session_id=SESSION_ID,
                    worker_generation=generation,
                    source_alias="max-a",
                    destination_alias="max-c",
                )
            )
    finally:
        store.write_access_only = original  # type: ignore[method-assign]
    assert excinfo.value.reason == "rollback_restore_failed"
    switch_id = open_switch_for_cell(database, "cell-demo")
    assert switch_id is not None

    handed = asyncio.run(seeder.seed("max-a", "max-a", now=NOW, replace_login=True))
    assert handed.status is SeedStatus.SEEDED and handed.handed_back
    return store, second, switch_id, generation, stored


def test_a_hand_back_over_a_pending_rollback_is_cleared_by_abandon(
    database: Database, switch_world: Any, tmp_path: Path
) -> None:
    """INFRA-466 (the AO Reviewer's delta-5 probe, as a permanent test).

    ``seat-store reseed --alias max-a --replace-login`` over a switch
    whose rollback is PENDING used to strand the cell for good:
    ``abandon`` and ``resume`` both refused ``rollback_restore_failed``
    on every retry (the rollback's positive proof resolved the seat's own
    slot, which the hand-back had just pointed back at max-a), and every
    new switch on the cell was refused ``switch_in_progress`` -- the
    fail-closed-with-no-exit shape the operator forbids, on the
    credential path used by hand most.

    Now ONE predicate -- a ``handed_back`` newer than this switch's own
    mirror write -- answers for ``abandon``, ``resume`` and
    ``_complete_rollback``. ``abandon`` journals the pending rollback as
    SUPERSEDED with not one credential-store call, the switch closes,
    and the cell takes a new switch."""

    from hermes_orchestrator.account_switch import (
        HANDED_BACK_EVENT,
        open_switch_for_cell,
    )
    from tests.test_account_switch import SEAT_TOKEN, SESSION_ID

    world = switch_world
    store, second, switch_id, generation, stored = (
        _a_pending_rollback_over_a_hand_back(database, world, tmp_path)
    )
    seat_config = world.private("max-a")
    # The hand-back put max-a's own access-only mirror back in the seat.
    assert store.read(seat_config)["accessToken"] == SEAT_TOKEN
    stores_before = {key: dict(value) for key, value in store._stores.items()}
    writes_before = list(store.write_calls)

    outcome = asyncio.run(
        second.abandon(switch_id, by="operator", reason="handed back by the operator")
    )

    assert outcome.ok and outcome.phase == "abandoned" and not outcome.replay
    # The rollback is ENDED as superseded, naming the hand-back it yields
    # to -- and nothing was restored, because there is nothing to restore.
    receipt = next(
        event.payload
        for event in reversed(second._switch_events(switch_id))
        if event.event_type == "account_switch.rolled_back"
    )
    assert receipt["reason"] == "superseded_by_hand_back"
    assert receipt["restore_source"] == "stored_login:max-b"
    assert receipt["restored_credential_version"] is None
    assert receipt["already_restored"] is False
    hand_back_event_id = database.execute(
        "SELECT event_id FROM events WHERE event_type=? ORDER BY sequence DESC LIMIT 1",
        (HANDED_BACK_EVENT,),
    ).fetchone()[0]
    assert receipt["superseding_hand_back_event_id"] == str(hand_back_event_id)
    assert receipt["hand_back_account_alias"] == "max-a"
    # ZERO writes to any store: every store is byte-identical.
    assert store.write_calls == writes_before
    assert store.preserve_calls == [] and store.restore_calls == []
    assert store._stores == stores_before
    for alias in ("max-a", "max-b", "max-c"):
        assert store.read(world.legacy(alias)) == stored[alias]
    # The switch is closed ...
    assert open_switch_for_cell(database, "cell-demo") is None
    # ... abandoning it again is the zero-write replay ...
    replay = asyncio.run(second.abandon(switch_id, by="operator", reason="again"))
    assert replay.ok and replay.replay and store._stores == stores_before
    # ... and the cell takes a NEW switch, which completes.
    again = asyncio.run(
        _switch_for(
            database, world, store, "max-a", "max-c", nonce="nonce-after-hand-back"
        ).execute(
            cell_id="cell-demo",
            session_id=SESSION_ID,
            worker_generation=generation,
            source_alias="max-a",
            destination_alias="max-c",
        )
    )
    assert again.ok and again.phase == "completed"
    assert store.read(seat_config)["accessToken"] == C_TOKEN


def test_resume_over_a_hand_back_names_abandon_as_the_clearing_command(
    database: Database, switch_world: Any, tmp_path: Path
) -> None:
    """INFRA-466: ``resume`` in the same state must not answer
    ``rollback_restore_failed`` for ever with no exit. It refuses the
    typed ``superseded_by_hand_back``, writes nothing, leaves the switch
    exactly as it found it -- and NAMES ``account-switch abandon`` as the
    command that clears it (which this test then runs)."""

    from hermes_orchestrator.account_switch import (
        AccountSwitchRefused,
        open_switch_for_cell,
    )

    world = switch_world
    store, second, switch_id, _generation, _stored = (
        _a_pending_rollback_over_a_hand_back(database, world, tmp_path)
    )
    stores_before = {key: dict(value) for key, value in store._stores.items()}
    writes_before = list(store.write_calls)

    with pytest.raises(AccountSwitchRefused) as excinfo:
        asyncio.run(second.resume(switch_id))

    assert excinfo.value.reason == "superseded_by_hand_back"
    detail = str(excinfo.value)
    assert f"account-switch abandon --switch-id {switch_id}" in detail
    assert "--replace-login" in detail  # what got the cell here
    assert store.write_calls == writes_before and store._stores == stores_before
    assert open_switch_for_cell(database, "cell-demo") == switch_id
    # The named command clears it.
    outcome = asyncio.run(
        second.abandon(switch_id, by="operator", reason="the refusal named this")
    )
    assert outcome.ok and outcome.phase == "abandoned"
    assert open_switch_for_cell(database, "cell-demo") is None
    assert store._stores == stores_before


def test_a_rotated_destination_names_the_owners_refresh_mirror(
    database: Database, switch_world: Any, tmp_path: Path
) -> None:
    """INFRA-466 (the delta-5 probe's minor item). max-a runs max-b's
    account; max-b's stored login rotates (the hourly native refresh) and
    the maintenance tick refreshes max-b's OWN seat store, so the mirror
    max-a carries no longer matches it. The second switch's rule-3b proof
    then refuses -- and it used to name ``seat-store reseed --alias max-a
    [--replace-login]``, neither of which clears it: a plain reseed
    answers ``switched`` (a completed switch owns that store) and
    ``--replace-login`` HANDS THE SEAT BACK instead of refreshing it.

    The clearing is the OWNER's ``refresh-mirror``, then ``abandon`` and
    a new switch -- which is what the refusal now names, and what this
    test runs."""

    from hermes_orchestrator.account_switch import (
        AccountSwitchRefused,
        open_switch_for_cell,
    )
    from hermes_orchestrator.seat_store import seed_every_slot
    from tests.test_account_switch import (
        DEST_ACCOUNT_UUID,
        DEST_IDENTITY,
        SESSION_ID,
        _write_login_artifact,
    )

    world = switch_world
    generation, store, seeder, stored = _seeded_switch_world(
        database, world, tmp_path, ("max-a", "max-b", "max-c")
    )
    seat_config = world.private("max-a")
    owner = _switch_for(database, world, store, "max-a", "max-b")
    first = asyncio.run(
        owner.execute(
            cell_id="cell-demo",
            session_id=SESSION_ID,
            worker_generation=generation,
            source_alias="max-a",
            destination_alias="max-b",
        )
    )
    assert first.ok
    _write_login_artifact(seat_config, DEST_ACCOUNT_UUID)
    rotated = dict(stored["max-b"], accessToken="dest-b-rotated-FAKE-0009")
    store._stores[str(world.legacy("max-b"))] = rotated
    tick = asyncio.run(seed_every_slot(seeder, ("max-b",), now=NOW))
    assert [result.status for result in tick] == [SeedStatus.SEEDED]
    second = _switch_from_a_seat_running(
        database, world, store, "max-c", DEST_IDENTITY
    )
    writes_before = list(store.write_calls)

    with pytest.raises(AccountSwitchRefused) as excinfo:
        asyncio.run(
            second.execute(
                cell_id="cell-demo",
                session_id=SESSION_ID,
                worker_generation=generation,
                source_alias="max-a",
                destination_alias="max-c",
            )
        )

    assert excinfo.value.reason == "source_credential_unavailable"
    detail = str(excinfo.value)
    open_id = open_switch_for_cell(database, "cell-demo")
    assert open_id is not None
    assert f"refresh-mirror --switch-id {first.switch_id}" in detail
    assert f"abandon --switch-id {open_id}" in detail
    # NOT the reseed, which cannot clear this one.
    assert "seat-store reseed" not in detail and "--replace-login" not in detail
    assert store.write_calls == writes_before  # zero writes
    # The named sequence clears it: the owner re-mirrors the seat ...
    refreshed = asyncio.run(owner.refresh_mirror(first.switch_id))
    assert refreshed.ok
    assert store.read(seat_config)["accessToken"] == "dest-b-rotated-FAKE-0009"
    # ... the refused switch is abandoned, and a new one completes.
    asyncio.run(second.abandon(open_id, by="operator", reason="the refusal named this"))
    assert open_switch_for_cell(database, "cell-demo") is None
    third = _switch_from_a_seat_running(
        database, world, store, "max-c", DEST_IDENTITY, nonce="nonce-after-refresh"
    )
    outcome = asyncio.run(
        third.execute(
            cell_id="cell-demo",
            session_id=SESSION_ID,
            worker_generation=generation,
            source_alias="max-a",
            destination_alias="max-c",
        )
    )
    assert outcome.ok and outcome.phase == "completed"
    assert store.read(seat_config)["accessToken"] == C_TOKEN
    for alias in ("max-a", "max-b", "max-c"):
        assert store.read(world.legacy(alias)) == (
            rotated if alias == "max-b" else stored[alias]
        )
