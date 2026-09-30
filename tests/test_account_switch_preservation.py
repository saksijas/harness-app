"""INFRA-535 part B: a STALE preserved credential under a seat's account
key is retired and replaced under a durable receipt instead of refusing
the switch, and an unproven one still refuses, zero-write, naming the
clearing command (``account-switch retire-preserved``).

Every case runs through the real entry points -- ``AccountSwitch.execute``
/ ``resume`` and the CLI ``main`` -- over the same in-memory doubles and
temp directories the rest of the account-switch suite uses (never a real
keychain item or profile directory)."""

from __future__ import annotations

import contextlib
import json
import sqlite3
from collections.abc import Iterator
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest

from hermes_orchestrator.account_switch import (
    AccountSwitchRefused,
    _live_version,
    main,
)
from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventInput, EventStore
from hermes_orchestrator.profiles import ProfileRegistry
from tests.test_account_switch import (
    DEST_IDENTITY,
    NOW,
    SEAT_IDENTITY,
    SEAT_TOKEN,
    SESSION_ID,
    FakeBarrier,
    FakeCredentialStore,
    _dest_credential,
    _first_switch_a_to_b,
    _identity_after_first_switch,
    _make_switch,
    _seat_credential,
    _seed_capacity_observation,
    _seed_switchable_cell,
    _sequential_store,
    _succeeding_barrier,
    _switch,
)
from tests.test_account_switch import registry as _registry_fixture

RETIRED = "account_preservation.retired"

# Distinct, obviously-fake credential material per case; every item
# carries a real ``expiresAt`` (epoch ms) so the receipt's Date-bearing
# fields are exercised.
STALE_NO_GRANT = {
    "accessToken": "stale-access-no-grant-FAKE-0101",
    "expiresAt": int((NOW - timedelta(days=3)).timestamp() * 1000),
}
STALE_COMPLETE = {
    "accessToken": "stale-access-complete-FAKE-0201",
    "refreshToken": "stale-refresh-complete-FAKE-0202",
    "expiresAt": int((NOW - timedelta(days=2)).timestamp() * 1000),
}
COMPETING_ITEM = {
    "accessToken": "competing-access-FAKE-0301",
    "refreshToken": "competing-refresh-FAKE-0302",
    "expiresAt": int((NOW + timedelta(hours=1)).timestamp() * 1000),
}
MIRROR_VERSION_ACCESS = "harness-mirror-access-FAKE-0401"
PRIOR_SWITCH_ID = "0e5d7c2a-1b1f-4c55-9d7e-4a4f0c9b0001"
LINEAGE_SWITCH_ID = "0e5d7c2a-1b1f-4c55-9d7e-4a4f0c9b0002"
HOLDER_SWITCH_ID = "0e5d7c2a-1b1f-4c55-9d7e-4a4f0c9b0003"


@pytest.fixture
def database(tmp_path: Path) -> Iterator[Database]:
    value = Database.open(tmp_path / "state.db")
    try:
        yield value
    finally:
        value.close()


@pytest.fixture
def registry(tmp_path: Path) -> ProfileRegistry:
    return _registry_fixture.__wrapped__(tmp_path)


def _key() -> str:
    key = SEAT_IDENTITY.fingerprint()
    assert key is not None
    return key


def _world(
    database: Database, registry: ProfileRegistry, store: FakeCredentialStore
) -> tuple[int, Any]:
    generation = _seed_switchable_cell(database, profile_alias="max-a")
    _seed_capacity_observation(
        database, "max-b", state="available", observed_at=NOW - timedelta(minutes=5)
    )
    switch = _make_switch(
        database,
        registry,
        credential_store=store,
        barrier=_succeeding_barrier(
            registry.get("max-a").config_dir, registry.get("max-b").config_dir
        ),
    )
    return generation, switch


def _store(registry: ProfileRegistry, cls: type = FakeCredentialStore) -> Any:
    return cls(
        {
            registry.get("max-a").config_dir: _seat_credential(),
            registry.get("max-b").config_dir: _dest_credential(),
        }
    )


async def _execute(switch: Any, generation: int) -> Any:
    return await switch.execute(
        cell_id="cell-demo",
        session_id=SESSION_ID,
        worker_generation=generation,
        source_alias="max-a",
        destination_alias="max-b",
    )


def _append(database: Database, event: EventInput) -> int:
    with database.transaction() as connection:
        return EventStore(database).append(connection, event).sequence


def _receipts(database: Database) -> list[dict[str, Any]]:
    rows = database.execute(
        "SELECT payload_json FROM events WHERE event_type = ? ORDER BY sequence",
        (RETIRED,),
    ).fetchall()
    return [json.loads(str(row["payload_json"])) for row in rows]


def _seed_provenance(database: Database, key: str, item: dict[str, Any]) -> int:
    """A prior switch on ANOTHER seat (max-c, logged into the same
    account) journaled ``item`` as the vault item under ``key``."""

    return _append(
        database,
        EventInput(
            event_type="account_switch.store_adopted",
            aggregate_type="account_switch",
            aggregate_id=PRIOR_SWITCH_ID,
            payload={
                "seat_alias": "max-c",
                "destination_alias": "max-d",
                "account_key": key,
                "preserved_credential_version": _live_version(item),
                "before_credential_version": _live_version(item),
                "after_credential_version": _live_version(
                    {"accessToken": "max-d-mirror-FAKE-0501"}
                ),
                "full_credential_source": "seat_store",
            },
        ),
    )


def _seed_seat_held_mirror(database: Database) -> int:
    """Seat max-a's store is journaled holding a harness mirror (a
    version other than its current login) -- the evidence that its
    current complete credential arrived later, by a login."""

    return _append(
        database,
        EventInput(
            event_type="account_switch.store_adopted",
            aggregate_type="account_switch",
            aggregate_id=LINEAGE_SWITCH_ID,
            payload={
                "seat_alias": "max-a",
                "destination_alias": "max-d",
                "account_key": "0000000000000000",
                "preserved_credential_version": None,
                "before_credential_version": _live_version(_seat_credential()),
                "after_credential_version": _live_version(
                    {"accessToken": MIRROR_VERSION_ACCESS}
                ),
                "full_credential_source": "seat_store",
            },
        ),
    )


def _event_count(database: Database) -> int:
    return int(database.scalar("SELECT count(*) FROM events"))


# -- stale: no refresh grant -------------------------------------------------


@pytest.mark.asyncio
async def test_preserved_item_without_refresh_grant_is_retired_and_begin_proceeds(
    database: Database, registry: ProfileRegistry
) -> None:
    store = _store(registry)
    store._preserved[_key()] = dict(STALE_NO_GRANT)
    generation, switch = _world(database, registry, store)

    outcome = await _execute(switch, generation)

    assert outcome.ok is True and outcome.phase == "completed"
    assert store.read_preserved(_key()) == _seat_credential()
    assert store.delete_preserved_calls == [_key()]
    [receipt] = _receipts(database)
    assert receipt["cause"] == "no_refresh_grant"
    assert receipt["account_key"] == _key()
    assert receipt["source_alias"] == "max-a"
    assert receipt["switch_id"] == outcome.switch_id
    assert receipt["retired_credential_version"] == _live_version(STALE_NO_GRANT)
    assert receipt["retired_credential_complete"] is False
    assert receipt["retired_expires_at"] == (NOW - timedelta(days=3)).isoformat()
    assert receipt["replacement_credential_version"] == _live_version(
        _seat_credential()
    )
    assert receipt["replacement_expires_at"] == (NOW + timedelta(hours=6)).isoformat()
    for secret in ("stale-access-no-grant-FAKE-0101", SEAT_TOKEN):
        assert secret not in json.dumps(receipt)


@pytest.mark.asyncio
async def test_rule_three_retires_an_incomplete_item_for_the_source_profile(
    database: Database, registry: ProfileRegistry
) -> None:
    """A seat running an access-only mirror used to refuse forever when
    the vault item under the mirrored account had no refresh grant
    (rule 2); it now falls through to rule 3, which retires it in favour
    of the source profile's verified complete credential."""

    store = _sequential_store(registry)
    generation = await _first_switch_a_to_b(database, registry, store)
    dest_key = DEST_IDENTITY.fingerprint()
    assert dest_key is not None
    store._preserved[dest_key] = dict(STALE_NO_GRANT)

    second = await _switch(
        database,
        registry,
        store=store,
        account_identity=_identity_after_first_switch(registry),
        generation=generation,
        destination="max-c",
        nonce="second",
    )

    assert second.phase == "completed"
    assert store.read_preserved(dest_key) == _dest_credential()
    [receipt] = _receipts(database)
    assert receipt["cause"] == "no_refresh_grant"
    assert receipt["source_alias"] == "max-b"
    assert receipt["account_key"] == dest_key


# -- stale: superseded by a later login ---------------------------------------


@pytest.mark.asyncio
async def test_item_superseded_by_a_later_login_is_retired(
    database: Database, registry: ProfileRegistry
) -> None:
    store = _store(registry)
    store._preserved[_key()] = dict(STALE_COMPLETE)
    provenance = _seed_provenance(database, _key(), STALE_COMPLETE)
    lineage = _seed_seat_held_mirror(database)
    assert lineage > provenance
    generation, switch = _world(database, registry, store)

    outcome = await _execute(switch, generation)

    assert outcome.ok is True and outcome.phase == "completed"
    assert store.read_preserved(_key()) == _seat_credential()
    [receipt] = _receipts(database)
    assert receipt["cause"] == "superseded_by_later_login"
    assert receipt["retired_credential_complete"] is True
    assert receipt["retired_provenance_sequence"] == provenance
    assert receipt["source_lineage_sequence"] == lineage


@pytest.mark.asyncio
async def test_lineage_older_than_the_preservation_proves_nothing(
    database: Database, registry: ProfileRegistry
) -> None:
    """Order is the evidence: a mirror journaled BEFORE the item was
    preserved does not show the seat's login is newer -- refuse."""

    store = _store(registry)
    store._preserved[_key()] = dict(STALE_COMPLETE)
    _seed_seat_held_mirror(database)
    _seed_provenance(database, _key(), STALE_COMPLETE)
    generation, switch = _world(database, registry, store)

    with pytest.raises(AccountSwitchRefused) as excinfo:
        await _execute(switch, generation)

    assert excinfo.value.reason == "preserved_credential_conflict"
    assert store.read_preserved(_key()) == STALE_COMPLETE
    assert _receipts(database) == []


# -- the only complete credential: refuse, name the clearing command ---------


@pytest.mark.asyncio
async def test_unproven_complete_item_refuses_zero_writes_naming_retire_preserved(
    database: Database, registry: ProfileRegistry
) -> None:
    store = _store(registry)
    store._preserved[_key()] = dict(STALE_COMPLETE)
    generation, switch = _world(database, registry, store)

    with pytest.raises(AccountSwitchRefused) as excinfo:
        await _execute(switch, generation)

    refusal = excinfo.value
    assert refusal.reason == "preserved_credential_conflict"
    assert "account-switch retire-preserved --alias max-a" in str(refusal)
    assert refusal.switch_id is not None
    assert f"resume --switch-id {refusal.switch_id}" in str(refusal)
    assert store.read_preserved(_key()) == STALE_COMPLETE
    assert store.write_calls == []
    assert store.delete_preserved_calls == []
    assert _receipts(database) == []

    # The refusal itself is zero-write: resuming re-refuses and journals
    # nothing, touches no store.
    before = _event_count(database)
    with pytest.raises(AccountSwitchRefused) as again:
        await switch.resume(refusal.switch_id)
    assert again.value.reason == "preserved_credential_conflict"
    assert _event_count(database) == before
    assert store.write_calls == [] and store.delete_preserved_calls == []

    # The named clearing command (its CLI wrapper is covered below):
    # fresh causal verification, an operator receipt, the vault replaced.
    retirement = await switch.retire_preserved(
        "max-a", by="test-operator", reason="seat logged in after the item"
    )
    assert retirement.replaced is True and retirement.cause == "operator_verified"
    assert store.read_preserved(_key()) == _seat_credential()
    [receipt] = _receipts(database)
    assert receipt["cause"] == "operator_verified"
    assert receipt["by"] == "test-operator"
    assert receipt["account_uuid_fingerprint"]
    assert receipt["switch_id"] is None

    # Replay: nothing to retire, zero new events or deletes.
    before = _event_count(database)
    replay = await switch.retire_preserved(
        "max-a", by="test-operator", reason="seat logged in after the item"
    )
    assert replay.replay is True and replay.receipt_event_id is None
    assert _event_count(database) == before
    assert store.delete_preserved_calls == [_key()]

    # The switch now continues from durable state.
    outcome = await switch.resume(refusal.switch_id)
    assert outcome.ok is True and outcome.phase == "completed"


def _factory(switch: Any) -> Any:
    def factory(args: Any) -> Any:
        return switch

    return factory


def _cli_retire(factory: Any) -> int:
    return main(
        [
            "retire-preserved",
            "--alias",
            "max-a",
            "--by",
            "test-operator",
            "--reason",
            "seat logged in again; vault item predates it",
        ],
        factory=factory,
    )


def test_cli_retire_preserved_prints_a_non_secret_receipt(
    database: Database,
    registry: ProfileRegistry,
    capsys: pytest.CaptureFixture[str],
) -> None:
    store = _store(registry)
    store._preserved[_key()] = dict(STALE_COMPLETE)
    switch = _make_switch(
        database, registry, credential_store=store, barrier=FakeBarrier()
    )

    assert _cli_retire(_factory(switch)) == 0
    printed = json.loads(capsys.readouterr().out.strip())
    assert printed["ok"] is True
    assert printed["replaced"] is True and printed["replay"] is False
    assert printed["cause"] == "operator_verified"
    assert printed["account_fingerprint"] == _key()
    assert "stale-access-complete-FAKE-0201" not in json.dumps(printed)

    assert _cli_retire(_factory(switch)) == 0
    replay = json.loads(capsys.readouterr().out.strip())
    assert replay["replaced"] is False and replay["replay"] is True


def test_cli_retire_preserved_refuses_an_access_only_seat(
    database: Database,
    registry: ProfileRegistry,
    capsys: pytest.CaptureFixture[str],
) -> None:
    store = FakeCredentialStore(
        {registry.get("max-a").config_dir: {"accessToken": "mirror-only-FAKE-0601"}}
    )
    store._preserved[_key()] = dict(STALE_COMPLETE)
    switch = _make_switch(
        database, registry, credential_store=store, barrier=FakeBarrier()
    )
    before = _event_count(database)

    assert _cli_retire(_factory(switch)) == 1
    printed = json.loads(capsys.readouterr().out.strip())
    assert printed["reason"] == "source_credential_unavailable"
    assert store.read_preserved(_key()) == STALE_COMPLETE
    assert _event_count(database) == before


# -- an open switch's rollback source is never retired -------------------------


@pytest.mark.asyncio
async def test_item_an_open_switch_would_restore_refuses_naming_that_switch(
    database: Database, registry: ProfileRegistry
) -> None:
    store = _store(registry)
    store._preserved[_key()] = dict(STALE_NO_GRANT)
    _append(
        database,
        EventInput(
            event_type="account_switch.begun",
            aggregate_type="account_switch",
            aggregate_id=HOLDER_SWITCH_ID,
            payload={
                "cell_id": "cell-other",
                "session_id": "22222222-2222-4222-8222-222222222222",
                "worker_generation": 1,
                "source_alias": "max-c",
                "destination_alias": "max-d",
                "destination_kind": "seat",
            },
        ),
    )
    _append(
        database,
        EventInput(
            event_type="account_switch.store_adopt_intended",
            aggregate_type="account_switch",
            aggregate_id=HOLDER_SWITCH_ID,
            payload={
                "seat_alias": "max-c",
                "account_key": _key(),
                "preserved_credential_version": _live_version(STALE_NO_GRANT),
            },
        ),
    )
    generation, switch = _world(database, registry, store)

    with pytest.raises(AccountSwitchRefused) as excinfo:
        await _execute(switch, generation)

    assert excinfo.value.reason == "preserved_credential_conflict"
    assert f"resume --switch-id {HOLDER_SWITCH_ID}" in str(excinfo.value)
    assert f"abandon --switch-id {HOLDER_SWITCH_ID}" in str(excinfo.value)
    assert store.read_preserved(_key()) == STALE_NO_GRANT
    assert _receipts(database) == []


# -- interrupted between the receipt and the vault write ----------------------


class _FlakyStore(FakeCredentialStore):
    """Fails the named vault call exactly once."""

    fail_once: str = ""

    def delete_preserved(self, account_key: str) -> None:
        if self.fail_once == "delete_preserved":
            self.fail_once = ""
            raise RuntimeError("credential store delete failed")
        super().delete_preserved(account_key)

    def preserve(self, config_dir: Path, account_key: str) -> None:
        if self.fail_once == "preserve" and account_key in self._preserved_missing():
            self.fail_once = ""
            raise RuntimeError("credential store write failed")
        super().preserve(config_dir, account_key)

    def _preserved_missing(self) -> set[str]:
        return {_key()} if _key() not in self._preserved else set()


@pytest.mark.asyncio
@pytest.mark.parametrize("fail_once", ["delete_preserved", "preserve"])
async def test_interrupted_retirement_converges_on_resume_with_one_receipt(
    database: Database, registry: ProfileRegistry, fail_once: str
) -> None:
    store = _store(registry, _FlakyStore)
    store.fail_once = fail_once
    store._preserved[_key()] = dict(STALE_NO_GRANT)
    generation, switch = _world(database, registry, store)

    with pytest.raises(AccountSwitchRefused) as excinfo:
        await _execute(switch, generation)

    assert excinfo.value.reason == "preserved_credential_conflict"
    assert len(_receipts(database)) == 1  # write-ahead: journaled first
    expected_vault = STALE_NO_GRANT if fail_once == "delete_preserved" else None
    assert store.read_preserved(_key()) == expected_vault

    outcome = await switch.resume(excinfo.value.switch_id)

    assert outcome.ok is True and outcome.phase == "completed"
    assert store.read_preserved(_key()) == _seat_credential()
    assert len(_receipts(database)) == 1  # replay reused it


# -- competing mutation between the receipt and the vault write -------------


class _CompetingStore(FakeCredentialStore):
    """Another writer replaces the vault item the moment a retirement
    receipt is journaled, before this attempt's vault write."""

    state_db: Path | None = None

    def _receipt_journaled(self) -> bool:
        assert self.state_db is not None
        with contextlib.closing(sqlite3.connect(self.state_db)) as connection:
            row = connection.execute(
                "SELECT count(*) FROM events WHERE event_type = ?", (RETIRED,)
            ).fetchone()
        return bool(row[0])

    def read_preserved(self, account_key: str) -> dict[str, Any] | None:
        if (
            self._preserved.get(account_key) == STALE_NO_GRANT
            and self._receipt_journaled()
        ):
            self._preserved[account_key] = dict(COMPETING_ITEM)
        return super().read_preserved(account_key)


@pytest.mark.asyncio
async def test_a_competing_vault_change_refuses_without_writing(
    database: Database, registry: ProfileRegistry, tmp_path: Path
) -> None:
    store = _store(registry, _CompetingStore)
    store.state_db = tmp_path / "state.db"
    store._preserved[_key()] = dict(STALE_NO_GRANT)
    generation, switch = _world(database, registry, store)

    with pytest.raises(AccountSwitchRefused) as excinfo:
        await _execute(switch, generation)

    assert excinfo.value.reason == "preserved_credential_conflict"
    assert "changed after its retirement was journaled" in str(excinfo.value)
    # Critique item 2: the refusal carries the switch and names its
    # clearing command.
    switch_id = excinfo.value.switch_id
    assert switch_id is not None
    assert (
        f"hermes-orchestrator account-switch resume --switch-id {switch_id}"
        in str(excinfo.value)
    )
    assert store.read_preserved(_key()) == COMPETING_ITEM
    assert store.delete_preserved_calls == []


# -- B1: the replacement is the credential whose account was verified -------

OTHER_LOGIN = {
    "accessToken": "other-account-login-access-FAKE-0701",
    "refreshToken": "other-account-login-refresh-FAKE-0702",
    "expiresAt": int((NOW + timedelta(hours=5)).timestamp() * 1000),
}
CHANGED_DETAIL = "no longer holds the exact credential version whose account"


class _SwappingStore(FakeCredentialStore):
    """A login to ANOTHER account lands in ``swap_dir`` between the
    caller's verification and the retirement: on the ``swap_at``-th
    ``read_preserved`` of ``swap_key`` -- the retirement's own first
    read, just before it re-reads the replacement."""

    swap_dir: Path | None = None
    swap_key: str = ""
    swap_at: int = 1
    _preserved_reads: int = 0

    def read_preserved(self, account_key: str) -> dict[str, Any] | None:
        if account_key == self.swap_key:
            self._preserved_reads += 1
            if self._preserved_reads == self.swap_at:
                assert self.swap_dir is not None
                self._stores[str(self.swap_dir)] = dict(OTHER_LOGIN)
        return super().read_preserved(account_key)


def _assert_refused_zero_write(
    refusal: AccountSwitchRefused,
    store: Any,
    key: str,
    item: dict[str, Any],
    database: Database,
) -> None:
    assert refusal.reason == "source_account_changed"
    assert CHANGED_DETAIL in str(refusal)
    assert store.read_preserved(key) == item
    assert store.delete_preserved_calls == []
    assert store.preserve_calls == []
    assert _receipts(database) == []


@pytest.mark.asyncio
async def test_rule_one_refuses_when_the_seat_store_changes_before_retirement(
    database: Database, registry: ProfileRegistry
) -> None:
    store = _store(registry, _SwappingStore)
    store.swap_dir = registry.get("max-a").config_dir
    store.swap_key = _key()
    store._preserved[_key()] = dict(STALE_NO_GRANT)
    generation, switch = _world(database, registry, store)

    with pytest.raises(AccountSwitchRefused) as excinfo:
        await _execute(switch, generation)

    refusal = excinfo.value
    _assert_refused_zero_write(refusal, store, _key(), STALE_NO_GRANT, database)
    assert refusal.origin == "seat"
    assert refusal.switch_id is not None
    cli = "hermes-orchestrator account-switch"
    assert f"{cli} resume --switch-id {refusal.switch_id}" in str(refusal)
    assert f"{cli} abandon --switch-id {refusal.switch_id}" in str(refusal)
    assert store.write_calls == []


@pytest.mark.asyncio
async def test_rule_three_refuses_when_the_source_store_changes_after_its_probe(
    database: Database, registry: ProfileRegistry
) -> None:
    store = _sequential_store(registry)
    generation = await _first_switch_a_to_b(database, registry, store)
    dest_key = DEST_IDENTITY.fingerprint()
    assert dest_key is not None
    store.__class__ = _SwappingStore
    store.swap_dir = registry.get("max-b").config_dir
    store.swap_key = dest_key
    # Rule 2 reads the vault once, then rule 3 reads the source store,
    # probes it, and the retirement's own vault read is the second.
    store.swap_at = 2
    store._preserved[dest_key] = dict(STALE_NO_GRANT)
    deletes_before = list(store.delete_preserved_calls)
    preserves_before = list(store.preserve_calls)

    with pytest.raises(AccountSwitchRefused) as excinfo:
        await _switch(
            database,
            registry,
            store=store,
            account_identity=_identity_after_first_switch(registry),
            generation=generation,
            destination="max-c",
            nonce="second",
        )

    refusal = excinfo.value
    assert refusal.reason == "source_account_changed"
    assert CHANGED_DETAIL in str(refusal)
    assert refusal.origin == "source"
    assert refusal.switch_id is not None
    assert f"resume --switch-id {refusal.switch_id}" in str(refusal)
    assert store.read_preserved(dest_key) == STALE_NO_GRANT
    assert store.delete_preserved_calls == deletes_before
    assert store.preserve_calls == preserves_before
    assert _receipts(database) == []


@pytest.mark.asyncio
async def test_retire_preserved_refuses_when_the_seat_store_changes_after_probe(
    database: Database, registry: ProfileRegistry
) -> None:
    store = _store(registry, _SwappingStore)
    store.swap_dir = registry.get("max-a").config_dir
    store.swap_key = _key()
    store.swap_at = 2  # ``before``, then the retirement's own read
    store._preserved[_key()] = dict(STALE_COMPLETE)
    switch = _make_switch(
        database, registry, credential_store=store, barrier=FakeBarrier()
    )
    before = _event_count(database)

    with pytest.raises(AccountSwitchRefused) as excinfo:
        await switch.retire_preserved(
            "max-a", by="test-operator", reason="seat logged in after the item"
        )

    refusal = excinfo.value
    _assert_refused_zero_write(refusal, store, _key(), STALE_COMPLETE, database)
    assert refusal.switch_id is None
    assert (
        "hermes-orchestrator account-switch retire-preserved --alias max-a"
        in str(refusal)
    )
    assert _event_count(database) == before


# -- correction 0aff0246 -------------------------------------------------------

OTHER_LOGIN_UUID = "other-login-account-uuid-FAKE-0801"


class _LoginAfterProbeStore(FakeCredentialStore):
    """A login to ANOTHER account lands in ``swap_dir`` after the seat
    probe verified its account and before retire-preserved's post-probe
    read: that read (the ``swap_at``-th of the directory) already returns
    the other account's complete credential, and the login artifact
    names the other account."""

    swap_dir: Path | None = None
    swap_at: int = 2
    _reads: int = 0

    def read(self, config_dir: Path) -> dict[str, Any] | None:
        if self.swap_dir is not None and str(config_dir) == str(self.swap_dir):
            self._reads += 1
            if self._reads == self.swap_at:
                self._stores[str(self.swap_dir)] = dict(OTHER_LOGIN)
                document = json.loads(
                    (self.swap_dir / ".claude.json").read_text(encoding="utf-8")
                )
                document["oauthAccount"] = {"accountUuid": OTHER_LOGIN_UUID}
                (self.swap_dir / ".claude.json").write_text(
                    json.dumps(document), encoding="utf-8"
                )
        return super().read(config_dir)


@pytest.mark.asyncio
async def test_retire_preserved_refuses_a_login_landing_between_probe_and_read(
    database: Database, registry: ProfileRegistry
) -> None:
    """Packet 2: the credential retire-preserved pins is read after the
    probe; the login artifact is re-snapshotted after that read, and a
    login to another account refuses ``source_account_changed`` before
    any receipt or vault write -- never another account's credential
    under this account's key."""

    store = _store(registry, _LoginAfterProbeStore)
    store.swap_dir = registry.get("max-a").config_dir
    store._preserved[_key()] = dict(STALE_COMPLETE)
    switch = _make_switch(
        database, registry, credential_store=store, barrier=FakeBarrier()
    )
    before = _event_count(database)

    with pytest.raises(AccountSwitchRefused) as excinfo:
        await switch.retire_preserved(
            "max-a", by="test-operator", reason="seat logged in after the item"
        )

    refusal = excinfo.value
    assert refusal.reason == "source_account_changed"
    assert refusal.origin == "seat" and refusal.switch_id is None
    assert "no longer names the account" in str(refusal)
    assert (
        "hermes-orchestrator account-switch retire-preserved --alias max-a"
        in str(refusal)
    )
    assert store.read_preserved(_key()) == STALE_COMPLETE
    assert store.delete_preserved_calls == [] and store.preserve_calls == []
    assert store.write_calls == []
    assert _receipts(database) == []
    assert _event_count(database) == before
    assert OTHER_LOGIN["refreshToken"] not in json.dumps(
        list(store._preserved.values())
    )


@pytest.mark.asyncio
async def test_retire_preserved_replaces_an_item_differing_only_in_metadata(
    database: Database, registry: ProfileRegistry
) -> None:
    """Packet 4: the vault item has the seat's exact tokens but other
    metadata. ``preserve`` compares the whole object, so the retirement
    must replace it (not stop at an equal grant); a second run is a
    zero-write replay."""

    store = _store(registry)
    metadata_only = {
        **_seat_credential(),
        "subscriptionType": "pro",
        "rateLimitTier": "default_claude_pro",
        "scopes": ["user:inference"],
    }
    store._preserved[_key()] = dict(metadata_only)
    switch = _make_switch(
        database, registry, credential_store=store, barrier=FakeBarrier()
    )

    retirement = await switch.retire_preserved(
        "max-a", by="test-operator", reason="subscription changed"
    )

    assert retirement.replaced is True and retirement.replay is False
    assert retirement.cause == "operator_verified"
    assert store.read_preserved(_key()) == _seat_credential()
    assert store.delete_preserved_calls == [_key()]
    [receipt] = _receipts(database)
    assert receipt["retired_grant_version"] == receipt["replacement_grant_version"]

    before = _event_count(database)
    preserves = list(store.preserve_calls)
    replay = await switch.retire_preserved(
        "max-a", by="test-operator", reason="subscription changed"
    )
    assert replay.replay is True and replay.receipt_event_id is None
    assert _event_count(database) == before
    assert store.delete_preserved_calls == [_key()]
    assert store.preserve_calls == preserves
    assert store.write_calls == []
