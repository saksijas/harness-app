"""INFRA-406 interim (operator decision D-O1, option b): the accounts'
STORED logins live in ``~/.claude-accounts/<x>`` registered ``canonical``
in ``config/accounts.yaml``; seats keep launching on ``~/.claude-max-<x>``
(``config/profiles.yaml``). These tests load the SHIPPED
``config/accounts.example.yaml`` (home directory pointed at a temp dir)
and drive the real entry points -- the ``account_switch`` CLI and service,
the response watchdog's tick, the renewal owner's tick and
``verify-account`` -- over the repo's store fakes and a real migrated
SQLite database.

Every test that drives a credential store ends on
:func:`_assert_stored_logins_safe` (or ``_stored_login_writes == []``):
no harness write ever targeted a stored-login directory, except the one
sanctioned case the renewal tests name explicitly (the same account's
own complete, natively refreshed login). The configuration tests -- the
shipped example yaml, the case-variant overlap, the per-tick diagnostic
and the launcher passthroughs -- compose no store at all, so that
assertion does not apply to them.
"""

# ruff: noqa: F811 - pytest fixtures imported from the suites they extend
from __future__ import annotations

import asyncio
import functools
import json
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

import hermes_orchestrator.cli as cli_module
import tests.test_response_watchdog as watchdog_suite
from hermes_orchestrator.account_switch import (
    AccountSwitch,
    AccountSwitchRefused,
    _identity_fingerprint,
    main,
    open_switch_for_cell,
)
from hermes_orchestrator.cli import _journal_stored_login_config_finding
from hermes_orchestrator.db import Database
from hermes_orchestrator.profiles import (
    ACCOUNTS_CONFIG_ABSENT,
    ACCOUNTS_CONFIG_INVALID,
    AccountRegistry,
    ProfileRegistry,
    stored_login_config_finding,
)
from tests.test_account_switch import (
    ALL_FAKE_SECRETS,
    CANON_A_IDENTITY,
    CANON_A_REFRESH,
    CANON_A_TOKEN,
    CANON_A_UUID,
    CANON_B_REFRESH,
    CANON_B_TOKEN,
    CANON_B_UUID,
    LOGIN_M_REFRESH,
    LOGIN_M_TOKEN,
    LOGIN_M_UUID,
    NOW,
    SEAT_C_ON_A_TOKEN,
    SEAT_D_ON_B_TOKEN,
    SESSION_ID,
    FakeBarrier,
    FakeCredentialStore,
    StoreBackedIdentity,
    _all_event_text,
    _credential,
    _dest_credential,
    _event_count,
    _make_switch,
    _payloads,
    _seat_credential,
    _seed_capacity_observation,
    _seed_switchable_cell,
    _succeeding_barrier,
    _token_identities,
    _write_login_artifact,
    database,  # noqa: F401 - pytest fixture
    registry,  # noqa: F401 - pytest fixture
)
from tests.test_response_watchdog import (
    bindings,  # noqa: F401 - pytest fixture
    cell_service,  # noqa: F401 - pytest fixture
    queue,  # noqa: F401 - pytest fixture
)

EXAMPLE = Path(__file__).resolve().parents[1] / "config" / "accounts.example.yaml"
ALIASES = ("max-a", "max-b", "max-c", "max-d", "max-e")
DUPLICATE_LOGIN_TOKEN = "second-login-of-account-a-access-FAKE"
DUPLICATE_LOGIN_REFRESH = "second-login-of-account-a-refresh-FAKE"


def _load_shipped_accounts(tmp_path: Path, seats: ProfileRegistry) -> AccountRegistry:
    """The shipped example, verbatim, with ``~`` pointed at ``tmp_path``
    and written beside the fixture's ``profiles.yaml`` -- loaded through
    the production loader, so the option (b) layout under test is exactly
    what the operator copies."""

    text = EXAMPLE.read_text(encoding="utf-8").replace("~/", f"{tmp_path}/")
    path = tmp_path / "accounts.yaml"
    path.write_text(text, encoding="utf-8")
    return AccountRegistry.load(path, seats=seats)


def _stored_login_dirs(accounts: AccountRegistry) -> list[str]:
    return [str(account.config_dir) for account in accounts.accounts]


def _harness_writes_to_stored_logins(
    store: FakeCredentialStore, accounts: AccountRegistry
) -> list[tuple[str, str]]:
    """Every mutating store-port call the harness made whose TARGET is a
    stored-login directory (or anything inside one)."""

    roots = _stored_login_dirs(accounts)

    def _inside(target: str) -> bool:
        return any(target == root or target.startswith(root + "/") for root in roots)

    return [
        ("write_access_only", target)
        for target, _ in store.write_calls
        if _inside(target)
    ] + [
        ("restore_preserved", target)
        for target, _ in store.restore_calls
        if _inside(target)
    ]


def _assert_stored_logins_safe(
    store: FakeCredentialStore,
    accounts: AccountRegistry,
    before: dict[str, Any],
    database: Database,
) -> None:
    assert _harness_writes_to_stored_logins(store, accounts) == []
    assert {d: store.read(Path(d)) for d in _stored_login_dirs(accounts)} == before
    text = _all_event_text(database)
    for secret in (*ALL_FAKE_SECRETS, DUPLICATE_LOGIN_TOKEN, DUPLICATE_LOGIN_REFRESH):
        assert secret not in text


async def _interim_world(
    tmp_path: Path,
    database: Database,
    registry: ProfileRegistry,
) -> dict[str, Any]:
    """Option (b) in miniature. Launch dirs ``.claude-max-<x>``: seat
    ``max-a`` runs account S on its own login, ``max-c``/``max-d`` run
    accounts A/B on their own logins. Stored logins
    ``.claude-accounts/max-c`` / ``max-d`` hold SEPARATE complete logins
    of those same accounts A/B (same alias text, different directory and
    grant -- the shape the operator creates). Enrolled through the
    production ``verify_alias``."""

    accounts = _load_shipped_accounts(tmp_path, registry)
    c_dir = accounts.config_dir("canonical", "max-c")
    d_dir = accounts.config_dir("canonical", "max-d")
    _write_login_artifact(c_dir, CANON_A_UUID)
    _write_login_artifact(d_dir, CANON_B_UUID)
    _write_login_artifact(registry.get("max-c").config_dir, CANON_A_UUID)
    _write_login_artifact(registry.get("max-d").config_dir, CANON_B_UUID)
    store = FakeCredentialStore(
        {
            registry.get("max-a").config_dir: _seat_credential(),
            registry.get("max-b").config_dir: _dest_credential(),
            registry.get("max-c").config_dir: _credential(
                SEAT_C_ON_A_TOKEN, "seat-c-refresh-FAKE"
            ),
            registry.get("max-d").config_dir: _credential(
                SEAT_D_ON_B_TOKEN, "seat-d-refresh-FAKE"
            ),
            c_dir: _credential(CANON_A_TOKEN, CANON_A_REFRESH),
            d_dir: _credential(CANON_B_TOKEN, CANON_B_REFRESH),
        }
    )
    identity = StoreBackedIdentity(store, _token_identities())
    generation = _seed_switchable_cell(database, profile_alias="max-a")
    for alias in ("max-b", "max-c", "max-d"):
        _seed_capacity_observation(
            database, alias, state="available", observed_at=NOW - timedelta(minutes=5)
        )
    enrol = _make_switch(
        database,
        registry,
        credential_store=store,
        barrier=FakeBarrier(),
        account_identity=identity,
        accounts=accounts,
    )
    for kind, alias in (
        ("canonical", "max-c"),
        ("canonical", "max-d"),
        ("seat", "max-c"),
        ("seat", "max-d"),
    ):
        assert (await enrol.verify_alias(kind, alias)).reason == "first_verification"
    before = {d: store.read(Path(d)) for d in _stored_login_dirs(accounts)}
    return {
        "accounts": accounts,
        "store": store,
        "identity": identity,
        "generation": generation,
        "before": before,
        "c_dir": c_dir,
        "d_dir": d_dir,
    }


def _factory(
    world: dict[str, Any],
    database: Database,
    registry: ProfileRegistry,
    *,
    nonce: str,
    barrier: FakeBarrier,
) -> Any:
    def build(_args: Any) -> AccountSwitch:
        return _make_switch(
            database,
            registry,
            credential_store=world["store"],
            barrier=barrier,
            account_identity=world["identity"],
            accounts=world["accounts"],
            nonce=nonce,
        )

    return build


def _last_json(capsys: pytest.CaptureFixture[str]) -> dict[str, Any]:
    return json.loads(capsys.readouterr().out.strip().splitlines()[-1])


# --------------------------------------------------------------------------
# Configuration: the shipped example and the one diagnostic.
# --------------------------------------------------------------------------


def test_shipped_example_registers_five_stored_logins_apart_from_launch_dirs(
    tmp_path: Path,
    registry: ProfileRegistry,
) -> None:
    accounts = _load_shipped_accounts(tmp_path, registry)

    assert tuple(account.alias for account in accounts.accounts) == ALIASES
    for alias in ALIASES:
        stored = accounts.config_dir("canonical", alias)
        assert stored == tmp_path / ".claude-accounts" / alias
        assert accounts.kind_of(stored) == "canonical"
        assert accounts.kind_of(stored / "nested") == "canonical"
    for profile in registry.profiles:
        assert profile.config_dir == tmp_path / f".claude-{profile.alias}"
        assert accounts.kind_of(profile.config_dir) == "seat"
    assert stored_login_config_finding(tmp_path) is None


def test_absent_or_overlapping_accounts_config_is_reported_and_never_refuses(
    tmp_path: Path,
    database: Database,
    registry: ProfileRegistry,
    capsys: pytest.CaptureFixture[str],
) -> None:
    settings = SimpleNamespace(repo_root=tmp_path)
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "profiles.yaml").write_text(
        (tmp_path / "profiles.yaml").read_text(encoding="utf-8"), encoding="utf-8"
    )
    accounts_path = tmp_path / "config" / "accounts.yaml"
    events_before = _event_count(database)

    absent = _journal_stored_login_config_finding(database, settings)  # type: ignore[arg-type]

    assert absent is not None and absent["finding"] == ACCOUNTS_CONFIG_ABSENT
    assert str(accounts_path) in absent["clears_with"]
    assert _event_count(database) == events_before + 1

    # A launch directory that is ALSO registered canonical.
    accounts_path.write_text(
        "accounts:\n"
        "  - alias: max-a\n"
        f"    config_dir: {registry.get('max-a').config_dir}\n",
        encoding="utf-8",
    )
    overlap = _journal_stored_login_config_finding(database, settings)  # type: ignore[arg-type]
    assert overlap is not None and overlap["finding"] == ACCOUNTS_CONFIG_INVALID
    assert "overlaps seat profile 'max-a'" in overlap["detail"]
    rows = database.execute(
        "SELECT payload_json FROM events WHERE event_type = "
        "'account_stores.config_finding' ORDER BY sequence"
    ).fetchall()
    assert [json.loads(str(row["payload_json"]))["finding"] for row in rows] == [
        ACCOUNTS_CONFIG_ABSENT,
        ACCOUNTS_CONFIG_INVALID,
    ]

    # ``audit-stores`` prints the same finding; an unloadable file is a
    # receipt, never a traceback from the composition.
    def never_built(_args: Any) -> AccountSwitch:
        raise AssertionError("an unloadable accounts.yaml must not be composed")

    code = main(["--repo-root", str(tmp_path), "audit-stores"], factory=never_built)
    receipt = _last_json(capsys)
    assert code == 1 and receipt["ok"] is False
    assert receipt["config_finding"]["finding"] == ACCOUNTS_CONFIG_INVALID

    # Corrected: the diagnostic clears itself, nothing else to run.
    accounts_path.write_text(
        EXAMPLE.read_text(encoding="utf-8").replace("~/", f"{tmp_path}/"),
        encoding="utf-8",
    )
    events_before = _event_count(database)
    assert _journal_stored_login_config_finding(database, settings) is None  # type: ignore[arg-type]
    assert _event_count(database) == events_before
    store = FakeCredentialStore({})
    code = main(
        ["--repo-root", str(tmp_path), "audit-stores", "--kind", "canonical"],
        factory=lambda _args: _make_switch(
            database,
            registry,
            credential_store=store,
            barrier=FakeBarrier(),
            accounts=AccountRegistry.load(accounts_path, seats=registry),
        ),
    )
    receipt = _last_json(capsys)
    assert code == 0 and receipt["config_finding"] is None
    assert [s["alias"] for s in receipt["stores"]] == list(ALIASES)
    assert store.write_calls == [] and store.restore_calls == []


def test_case_variant_spelling_of_a_launch_directory_is_an_overlap(
    tmp_path: Path,
    registry: ProfileRegistry,
) -> None:
    seat_dir = registry.get("max-a").config_dir
    seat_dir.mkdir(parents=True, exist_ok=True)
    variant = seat_dir.with_name(seat_dir.name.upper())
    if variant == seat_dir or not variant.exists():
        pytest.skip("case-sensitive filesystem: a case variant is another path")
    accounts_path = tmp_path / "accounts.yaml"
    accounts_path.write_text(
        f"accounts:\n  - alias: max-a\n    config_dir: {variant}\n",
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match="overlaps seat profile 'max-a'"):
        AccountRegistry.load(accounts_path, seats=registry)


def test_maintenance_tick_journals_an_invalid_accounts_config_once(
    tmp_path: Path,
    database: Database,
    registry: ProfileRegistry,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = SimpleNamespace(repo_root=tmp_path)
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "profiles.yaml").write_text(
        (tmp_path / "profiles.yaml").read_text(encoding="utf-8"), encoding="utf-8"
    )
    accounts_path = tmp_path / "config" / "accounts.yaml"
    renewal_ticks: list[str] = []

    async def fake_renewal_tick(_database: Any, _settings: Any) -> str:
        renewal_ticks.append("tick")
        return "report"

    monkeypatch.setattr(cli_module, "_credential_renewal_tick", fake_renewal_tick)
    monkeypatch.setattr(cli_module, "_last_journaled_config_finding", None)

    def tick() -> object:
        return asyncio.run(
            cli_module._daemon_credential_renewal_tick(database, settings)  # type: ignore[arg-type]
        )

    def findings() -> list[str]:
        rows = database.execute(
            "SELECT payload_json FROM events WHERE event_type = "
            "'account_stores.config_finding' ORDER BY sequence"
        ).fetchall()
        return [json.loads(str(row["payload_json"]))["finding"] for row in rows]

    # A valid file journals nothing, tick after tick.
    accounts_path.write_text(
        EXAMPLE.read_text(encoding="utf-8").replace("~/", f"{tmp_path}/"),
        encoding="utf-8",
    )
    assert tick() == "report" and tick() == "report"
    assert findings() == []

    # Edited into an overlap with no restart: exactly ONE event.
    valid_text = accounts_path.read_text(encoding="utf-8")
    accounts_path.write_text(
        "accounts:\n"
        "  - alias: max-a\n"
        f"    config_dir: {registry.get('max-a').config_dir}\n",
        encoding="utf-8",
    )
    tick()
    tick()
    assert findings() == [ACCOUNTS_CONFIG_INVALID]

    # Fixed: nothing further is journaled; the memory just resets, so the
    # same mistake made again is reported again.
    accounts_path.write_text(valid_text, encoding="utf-8")
    tick()
    assert findings() == [ACCOUNTS_CONFIG_INVALID]
    accounts_path.write_text("accounts: []\n", encoding="utf-8")
    tick()
    tick()
    assert findings() == [ACCOUNTS_CONFIG_INVALID, ACCOUNTS_CONFIG_INVALID]
    # The diagnostic never stands in the way of the renewal step itself.
    assert len(renewal_ticks) == 7


# --------------------------------------------------------------------------
# Account switch: CLI begin / refresh-mirror / rollback, stored-login
# destination.
# --------------------------------------------------------------------------


def test_cli_switch_refresh_and_rollback_never_write_a_stored_login(
    tmp_path: Path,
    database: Database,
    registry: ProfileRegistry,
    capsys: pytest.CaptureFixture[str],
) -> None:
    world = asyncio.run(_interim_world(tmp_path, database, registry))
    store, accounts = world["store"], world["accounts"]
    seat_dir = registry.get("max-a").config_dir
    begin = [
        "begin",
        "--cell-id",
        "cell-demo",
        "--session-id",
        SESSION_ID,
        "--worker-generation",
        str(world["generation"]),
        "--source-alias",
        "max-a",
        "--destination-kind",
        "canonical",
    ]

    def run(argv: list[str], **kwargs: Any) -> int:
        return main(argv, factory=_factory(world, database, registry, **kwargs))

    # 1. adopt from stored login max-c (account A).
    code = run(
        [*begin, "--destination-alias", "max-c"],
        nonce="one",
        barrier=_succeeding_barrier(seat_dir, world["c_dir"]),
    )
    adopted = _last_json(capsys)
    assert code == 0 and adopted["phase"] == "completed"
    assert store.read(seat_dir)["accessToken"] == CANON_A_TOKEN
    assert "refreshToken" not in store.read(seat_dir)
    _assert_stored_logins_safe(store, accounts, world["before"], database)

    # 2. account A's own client rotates its stored login (a NATIVE write,
    # not the harness); ``refresh-mirror`` follows it into the seat only.
    rotated = {**store.read(world["c_dir"]), "accessToken": "a-rotated-access-FAKE"}
    store._stores[str(world["c_dir"])] = dict(rotated)
    world["identity"]._by_token["a-rotated-access-FAKE"] = CANON_A_IDENTITY
    world["before"][str(world["c_dir"])] = dict(rotated)
    code = run(
        ["refresh-mirror", "--switch-id", adopted["switch_id"]],
        nonce="refresh",
        barrier=FakeBarrier(),
    )
    refreshed = _last_json(capsys)
    assert code == 0 and refreshed["phase"] == "mirror_refreshed"
    assert store.read(seat_dir)["accessToken"] == "a-rotated-access-FAKE"
    _assert_stored_logins_safe(store, accounts, world["before"], database)

    # 3. a switch onto stored login max-d fails its barrier: the rollback
    # re-mirrors stored login max-c into the SEAT, access-only.
    code = run(
        [*begin, "--destination-alias", "max-d"],
        nonce="two",
        barrier=FakeBarrier(inference_sequence=["capped", "capped", "capped"]),
    )
    refused = _last_json(capsys)
    assert code == 1 and refused["reason"] == "barrier_failed"
    assert refused["terminal"] == "abandoned"
    receipt = _payloads(database, refused["switch_id"], "account_switch.rolled_back")
    assert receipt[-1]["restore_source"] == "canonical:max-c"
    assert store.read(seat_dir)["accessToken"] == "a-rotated-access-FAKE"
    assert "refreshToken" not in store.read(seat_dir)
    assert {target for target, _ in store.write_calls} == {str(seat_dir)}
    assert open_switch_for_cell(database, "cell-demo") is None
    _assert_stored_logins_safe(store, accounts, world["before"], database)
    assert "a-rotated-access-FAKE" not in _all_event_text(database)


@pytest.mark.asyncio
async def test_the_write_guard_refuses_every_stored_login_directory(
    tmp_path: Path,
    database: Database,
    registry: ProfileRegistry,
) -> None:
    """The one predicate in front of all six mutating store calls of
    ``AccountSwitch``, against the shipped layout: every stored-login
    directory (and anything inside it) is refused; every launch
    directory is writable."""

    world = await _interim_world(tmp_path, database, registry)
    switch = _make_switch(
        database,
        registry,
        credential_store=world["store"],
        barrier=FakeBarrier(),
        account_identity=world["identity"],
        accounts=world["accounts"],
    )
    events_before = _event_count(database)

    for stored in _stored_login_dirs(world["accounts"]):
        for target in (Path(stored), Path(stored) / "backups"):
            with pytest.raises(AccountSwitchRefused) as excinfo:
                switch._assert_writable_seat_store(target)
            assert excinfo.value.reason == "canonical_store_protected"
    for profile in registry.profiles:
        switch._assert_writable_seat_store(profile.config_dir)

    assert _event_count(database) == events_before
    _assert_stored_logins_safe(
        world["store"], world["accounts"], world["before"], database
    )


# --------------------------------------------------------------------------
# Watchdog-started switch (``destination_kind`` defaults to ``seat``).
# --------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "screen",
    [
        pytest.param(watchdog_suite.MONTHLY_SPEND_SCREEN, id="monthly_spend"),
        # INFRA-382: the native session-cap footer is the family this
        # lane newly accepts as the watchdog's own limit (it recorded
        # ``uncertain`` before), so it is the one NEW trigger that can
        # reach ``AccountSwitch.execute``. It must write the seat store
        # and nothing else, exactly like the base family above.
        pytest.param(
            watchdog_suite._INFRA_402_PANE_HEAD
            + watchdog_suite.INFRA_402_SESSION_BANNER
            + watchdog_suite._INFRA_402_PANE_TAIL,
            id="session",
        ),
        # INFRA-382 (critique F10): the parametrization above is a bare
        # column-zero banner, i.e. the TRAILING-BANNER path, which
        # ``docs/operations/provider-caps.md`` records does not classify
        # a realistic live capped pane. The shape that DOES occur live is
        # the captured native auto-continue footer, so the one new
        # trigger is proved on it too -- otherwise the store-write proof
        # never runs on the screen production actually sees.
        pytest.param(
            (
                Path(__file__).parent
                / "fixtures/watchdog/session-limit-with-agent-footer.txt"
            ).read_text(),
            id="session_footer_fixture",
        ),
    ],
)
async def test_watchdog_started_switch_never_writes_a_stored_login(
    tmp_path: Path,
    database: Database,
    registry: ProfileRegistry,
    bindings: Any,
    cell_service: Any,
    monkeypatch: pytest.MonkeyPatch,
    screen: str,
) -> None:
    accounts = _load_shipped_accounts(tmp_path, registry)
    stored = {
        accounts.config_dir("canonical", alias): _credential(
            f"stored-{alias}-access-FAKE", f"stored-{alias}-refresh-FAKE"
        )
        for alias in ALIASES
    }
    store = FakeCredentialStore(
        {
            registry.get("max-a").config_dir: _seat_credential(),
            registry.get("max-b").config_dir: _dest_credential(),
            **stored,
        }
    )
    before = {d: store.read(Path(d)) for d in _stored_login_dirs(accounts)}
    # The watchdog suite's own composition, with the account registry the
    # production ``build_response_watchdog`` hands its AccountSwitch.
    monkeypatch.setattr(
        watchdog_suite,
        "_make_switch",
        functools.partial(_make_switch, accounts=accounts),
    )
    watchdog_suite._seed_seat(database)
    watchdog_suite._seed_control_delivery(
        database,
        event_id="evt-406",
        operation_id="4" * 32,
        published_at=watchdog_suite.PAST_PUBLISHED_AT,
    )
    _seed_capacity_observation(
        database, "max-b", state="available", observed_at=NOW - timedelta(hours=1)
    )
    port = watchdog_suite.FakePort(screen=screen, alive=True)
    watchdog = watchdog_suite._make_watchdog(
        database,
        registry,
        bindings=bindings,
        port=port,
        cells=cell_service,
        credential_store=store,
        barrier=_succeeding_barrier(
            registry.get("max-a").config_dir, registry.get("max-b").config_dir
        ),
    )

    for _ in range(3):  # limit -> switched -> retry_nudged
        await watchdog.tick()

    bound = database.execute(
        "SELECT payload_json FROM events WHERE event_type = 'account_switch.bound'"
    ).fetchall()
    assert len(bound) == 1
    payload = json.loads(str(bound[0]["payload_json"]))
    assert payload["seat_alias"] == "max-a"
    assert (payload["destination_kind"], payload["destination_alias"]) == (
        "seat",
        "max-b",
    )
    assert {target for target, _ in store.write_calls} == {
        str(registry.get("max-a").config_dir)
    }
    assert len(port.envelopes) == 1
    _assert_stored_logins_safe(store, accounts, before, database)
    for alias in ALIASES:
        assert f"stored-{alias}-access-FAKE" not in _all_event_text(database)


# --------------------------------------------------------------------------
# Enrolment: ``verify-account --kind canonical``.
# --------------------------------------------------------------------------


def test_verify_account_binds_without_store_writes_and_refuses_a_duplicate_identity(
    tmp_path: Path,
    database: Database,
    registry: ProfileRegistry,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The live ``max-a``/``max-b``/``max-d`` problem, caught at
    enrolment: stored login ``max-b`` was logged in as the SAME account
    as stored login ``max-c`` -- refused ``canonical_uuid_already_bound``
    naming the holder, zero events, zero store writes."""

    world = asyncio.run(_interim_world(tmp_path, database, registry))
    store, accounts = world["store"], world["accounts"]
    b_dir = accounts.config_dir("canonical", "max-b")
    _write_login_artifact(b_dir, CANON_A_UUID)
    store._stores[str(b_dir)] = _credential(
        DUPLICATE_LOGIN_TOKEN, DUPLICATE_LOGIN_REFRESH
    )
    world["identity"]._by_token[DUPLICATE_LOGIN_TOKEN] = CANON_A_IDENTITY
    world["before"][str(b_dir)] = store.read(b_dir)
    build = _factory(world, database, registry, nonce="verify", barrier=FakeBarrier())
    events_before = _event_count(database)

    code = main(
        ["verify-account", "--kind", "canonical", "--alias", "max-b"], factory=build
    )
    refused = _last_json(capsys)

    assert code == 1 and refused["reason"] == "canonical_uuid_already_bound"
    assert "max-c" in refused["detail"]
    assert _event_count(database) == events_before

    code = main(
        ["verify-account", "--kind", "canonical", "--alias", "max-c"], factory=build
    )
    replay = _last_json(capsys)
    assert code == 0 and replay["replay"] is True
    assert replay["account_uuid_fingerprint"] == _identity_fingerprint(CANON_A_UUID)
    assert _event_count(database) == events_before
    assert store.write_calls == [] and store.restore_calls == []
    assert store.preserve_calls == []
    _assert_stored_logins_safe(store, accounts, world["before"], database)


def _event_rows(database: Database) -> list[tuple[Any, ...]]:
    rows = database.execute("SELECT * FROM events ORDER BY sequence").fetchall()
    return [tuple(row) for row in rows]


def _second_login_of_account_a(world: dict[str, Any]) -> None:
    """Stored login ``max-b`` is a separate login of account A -- the
    account stored login ``max-c`` is already enrolled for."""

    store, accounts = world["store"], world["accounts"]
    b_dir = accounts.config_dir("canonical", "max-b")
    _write_login_artifact(b_dir, CANON_A_UUID)
    store._stores[str(b_dir)] = _credential(
        DUPLICATE_LOGIN_TOKEN, DUPLICATE_LOGIN_REFRESH
    )
    world["identity"]._by_token[DUPLICATE_LOGIN_TOKEN] = CANON_A_IDENTITY
    world["before"][str(b_dir)] = store.read(b_dir)


def _without_alias(
    accounts: AccountRegistry, registry: ProfileRegistry, gone: str
) -> AccountRegistry:
    """``accounts.yaml`` after the operator removed (or renamed) ``gone``."""

    return AccountRegistry(
        tuple(a for a in accounts.accounts if a.alias != gone), seats=registry
    )


@pytest.mark.asyncio
async def test_an_alias_removed_from_accounts_yaml_no_longer_holds_its_account(
    tmp_path: Path, database: Database, registry: ProfileRegistry
) -> None:
    """Service: while ``max-c`` is registered it holds account A and
    ``max-b`` is refused with nothing written; once ``max-c`` is gone from
    the registry, ``max-b`` binds with no ``share_with``."""

    world = await _interim_world(tmp_path, database, registry)
    store, accounts = world["store"], world["accounts"]
    _second_login_of_account_a(world)

    def switch(current: AccountRegistry) -> AccountSwitch:
        return _make_switch(
            database,
            registry,
            credential_store=store,
            barrier=FakeBarrier(),
            account_identity=world["identity"],
            accounts=current,
        )

    rows_before = _event_rows(database)
    with pytest.raises(AccountSwitchRefused) as refused:
        await switch(accounts).verify_alias("canonical", "max-b")
    assert refused.value.reason == "canonical_uuid_already_bound"
    assert "max-c" in str(refused.value)
    assert _event_rows(database) == rows_before
    assert _event_count(database) == len(rows_before)

    bound = await switch(_without_alias(accounts, registry, "max-c")).verify_alias(
        "canonical", "max-b"
    )

    assert bound.reason == "first_verification" and bound.replay is False
    assert bound.account_uuid_fingerprint == _identity_fingerprint(CANON_A_UUID)
    assert _event_count(database) == len(rows_before) + 1
    assert store.write_calls == [] and store.restore_calls == []
    _assert_stored_logins_safe(store, accounts, world["before"], database)


def test_verify_account_cli_binds_once_the_old_holder_left_accounts_yaml(
    tmp_path: Path,
    database: Database,
    registry: ProfileRegistry,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The same through ``account-switch verify-account``: no
    ``--share-with`` naming an alias that no longer exists."""

    world = asyncio.run(_interim_world(tmp_path, database, registry))
    store, accounts = world["store"], world["accounts"]
    _second_login_of_account_a(world)
    argv = ["verify-account", "--kind", "canonical", "--alias", "max-b"]
    build = _factory(world, database, registry, nonce="held", barrier=FakeBarrier())
    rows_before = _event_rows(database)

    code = main(argv, factory=build)
    refused = _last_json(capsys)

    assert code == 1 and refused["reason"] == "canonical_uuid_already_bound"
    assert _event_rows(database) == rows_before

    world["accounts"] = _without_alias(accounts, registry, "max-c")
    build = _factory(world, database, registry, nonce="freed", barrier=FakeBarrier())
    code = main(argv, factory=build)
    bound = _last_json(capsys)

    assert code == 0 and bound["replay"] is False
    assert bound["account_uuid_fingerprint"] == _identity_fingerprint(CANON_A_UUID)
    assert _event_count(database) == len(rows_before) + 1
    assert store.write_calls == [] and store.restore_calls == []
    _assert_stored_logins_safe(store, accounts, world["before"], database)


def test_audit_stores_names_the_stored_logins_that_share_one_identity(
    tmp_path: Path,
    database: Database,
    registry: ProfileRegistry,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Step 1 of the two-directories procedure: ``audit-stores`` says
    WHICH stored logins are logged in as one account, by alias only."""

    world = asyncio.run(_interim_world(tmp_path, database, registry))
    _second_login_of_account_a(world)
    build = _factory(world, database, registry, nonce="audit", barrier=FakeBarrier())
    events_before = _event_count(database)

    code = main(["audit-stores", "--kind", "canonical"], factory=build)
    audit = _last_json(capsys)

    shares = {s["alias"]: s["shares_identity_with"] for s in audit["stores"]}
    assert code == 0
    assert shares == {
        "max-a": [],
        "max-b": ["max-c"],
        "max-c": ["max-b"],
        "max-d": [],
        "max-e": [],
    }
    for secret in (*ALL_FAKE_SECRETS, CANON_A_UUID, CANON_B_UUID):
        assert secret not in json.dumps(audit)
    assert _event_count(database) == events_before
    _assert_stored_logins_safe(
        world["store"], world["accounts"], world["before"], database
    )


def test_two_directories_on_one_account_are_repaired_with_the_runbook_commands(
    tmp_path: Path,
    database: Database,
    registry: ProfileRegistry,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The runbook's "two directories resolve to one account" procedure,
    flag for flag. ``max-c`` was enrolled FIRST but is the directory on
    the wrong account; ``max-b`` is correctly logged in as that account.
    The operator logs the right account into ``max-c``; ``--reassign
    --reason`` moves its binding; ``max-b`` then binds as it is."""

    world = asyncio.run(_interim_world(tmp_path, database, registry))
    store, accounts = world["store"], world["accounts"]
    _second_login_of_account_a(world)
    build = _factory(world, database, registry, nonce="repair", barrier=FakeBarrier())
    verify_b = ["verify-account", "--kind", "canonical", "--alias", "max-b"]

    assert main(verify_b, factory=build) == 1
    assert _last_json(capsys)["reason"] == "canonical_uuid_already_bound"

    # (2) the operator's own login into the WRONG directory, max-c.
    c_dir = world["c_dir"]
    _write_login_artifact(c_dir, LOGIN_M_UUID)
    store._stores[str(c_dir)] = _credential(LOGIN_M_TOKEN, LOGIN_M_REFRESH)
    world["before"][str(c_dir)] = store.read(c_dir)

    # (3) move the re-logged holder's binding.
    code = main(
        [
            "verify-account",
            "--kind",
            "canonical",
            "--alias",
            "max-c",
            "--reassign",
            "--reason",
            "max-c was logged in as the max-b account",
        ],
        factory=build,
    )
    moved = _last_json(capsys)
    assert code == 0 and moved["reason"] == "operator_reassign"
    assert moved["account_uuid_fingerprint"] == _identity_fingerprint(LOGIN_M_UUID)

    # (4) the other alias now binds with no further flag.
    assert main(verify_b, factory=build) == 0
    bound = _last_json(capsys)
    assert bound["reason"] == "first_verification"
    assert bound["account_uuid_fingerprint"] == _identity_fingerprint(CANON_A_UUID)

    assert main(["audit-stores", "--kind", "canonical"], factory=build) == 0
    audit = _last_json(capsys)
    assert all(s["shares_identity_with"] == [] for s in audit["stores"])
    assert store.write_calls == [] and store.restore_calls == []
    _assert_stored_logins_safe(store, accounts, world["before"], database)


def test_launcher_passthrough_forwards_the_repair_flags_unchanged(
    configured_repo: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    from tests.test_cli import base_arguments, invoke

    seen: list[list[str]] = []

    def capture(argv: list[str]) -> int:
        seen.append(list(argv))
        return 0

    monkeypatch.setattr("hermes_orchestrator.account_switch.main", capture)
    repair = [
        "verify-account",
        "--kind",
        "canonical",
        "--alias",
        "max-a",
        "--reassign",
        "--reason",
        "fake reason with spaces",
    ]

    result = invoke([*base_arguments(configured_repo), "account-switch", *repair])

    assert result.exit_code == 0
    assert seen and seen[0][-len(repair) :] == repair
    from hermes_orchestrator.account_switch import _build_arg_parser

    parsed = _build_arg_parser().parse_args(seen[0])
    assert parsed.command == "verify-account" and parsed.reassign is True
    assert parsed.reason == "fake reason with spaces" and parsed.alias == "max-a"


# --------------------------------------------------------------------------
# Renewal tick over a stored-login source: the ONE sanctioned write.
# --------------------------------------------------------------------------


def _stored_login_writes(world: dict[str, Any]) -> list[tuple[str, str]]:
    return _harness_writes_to_stored_logins(world["store"], world["accounts"])


@pytest.mark.asyncio
async def test_renewal_adopts_into_a_stored_login_only_its_own_complete_login(
    tmp_path: Path,
    database: Database,
    registry: ProfileRegistry,
) -> None:
    from tests.test_credential_renewal import (
        ROTATED_ACCESS,
        _assert_no_production_token_in_journal,
        _production_canonical_world,
    )

    world = await _production_canonical_world(database, registry, tmp_path)
    store, a_dir = world["store"], world["canonical_dir"]
    b_dir = world["accounts"].config_dir("canonical", "b")
    before_a, before_b = store.read(a_dir), store.read(b_dir)

    report = await world["renewal"].tick("demo")

    grant = report.grants[0]
    assert (grant.destination_kind, grant.outcome) == ("canonical", "completed")
    assert [s.outcome for s in grant.seats] == ["mirror_refreshed"]
    # Exactly one harness write reached a stored login: the adoption of
    # account A's own natively refreshed COMPLETE login into account A's
    # directory. Same refresh grant, new access token, nothing else.
    assert _stored_login_writes(world) == [("restore_preserved", str(a_dir))]
    assert store.read(a_dir) == {
        **before_a,
        "accessToken": ROTATED_ACCESS,
        "expiresAt": store.read(a_dir)["expiresAt"],
    }
    assert store.read(a_dir)["refreshToken"] == before_a["refreshToken"]
    assert store.read(b_dir) == before_b
    # The native turn itself ran on the private snapshot, never the
    # stored-login directory.
    assert world["native"].rotations and str(a_dir) not in world["native"].rotations
    seat = store.read(world["seat_dir"])
    assert seat["accessToken"] == ROTATED_ACCESS and "refreshToken" not in seat
    _assert_no_production_token_in_journal(database)


@pytest.mark.asyncio
async def test_renewal_never_adopts_an_access_only_credential_into_a_stored_login(
    tmp_path: Path,
    database: Database,
    registry: ProfileRegistry,
) -> None:
    from tests.test_credential_renewal import (
        _assert_no_production_token_in_journal,
        _production_canonical_world,
    )

    world = await _production_canonical_world(database, registry, tmp_path)
    store, a_dir = world["store"], world["canonical_dir"]
    before_a, seat_before = store.read(a_dir), store.read(world["seat_dir"])

    def drop_the_refresh_grant(snapshot_dir: str) -> None:
        store._stores[snapshot_dir].pop("refreshToken")

    world["native"].on_rotate = drop_the_refresh_grant

    report = await world["renewal"].tick("demo")

    assert [g.outcome for g in report.grants] == ["grant_refresh_failed"]
    assert _stored_login_writes(world) == []
    assert store.read(a_dir) == before_a
    assert store.read(world["seat_dir"]) == seat_before
    abandoned = [
        json.loads(str(row["payload_json"]))
        for row in database.execute(
            "SELECT payload_json FROM events WHERE event_type = "
            "'credential_renewal.trigger_abandoned'"
        ).fetchall()
    ]
    assert [p["cause"] for p in abandoned] == ["rotated_credential_incomplete"]
    _assert_no_production_token_in_journal(database)


@pytest.mark.asyncio
async def test_renewal_never_adopts_into_a_stored_login_now_naming_another_account(
    tmp_path: Path,
    database: Database,
    registry: ProfileRegistry,
) -> None:
    """The stored login's artifact is rewritten to another account DURING
    the turn while its Keychain item is still the old grant (a re-login
    whose item write has not landed yet). The access-version compare
    alone would have adopted account A's credential under that
    directory; the adoption now compares the whole validated source."""

    from tests.test_credential_renewal import (
        _assert_no_production_token_in_journal,
        _production_canonical_world,
    )

    world = await _production_canonical_world(database, registry, tmp_path)
    store, a_dir = world["store"], world["canonical_dir"]
    before_a, seat_before = store.read(a_dir), store.read(world["seat_dir"])

    def relogin_artifact_only(_snapshot_dir: str) -> None:
        _write_login_artifact(a_dir, "another-account-uuid-FAKE")

    world["native"].on_rotate = relogin_artifact_only

    report = await world["renewal"].tick("demo")

    assert [g.outcome for g in report.grants] == ["source_identity_changed"]
    assert _stored_login_writes(world) == []
    assert store.read(a_dir) == before_a
    assert store.read(world["seat_dir"]) == seat_before
    assert "another-account-uuid-FAKE" not in _all_event_text(database)
    _assert_no_production_token_in_journal(database)


# --------------------------------------------------------------------------
# The stable launcher reaches the same commands (``account-switch ...``).
# --------------------------------------------------------------------------


def test_launcher_account_switch_passthrough_reports_the_config_finding(
    configured_repo: tuple[Path, Path],
) -> None:
    from tests.test_cli import base_arguments, invoke, write_profiles

    repo_root, state_dir = configured_repo
    launch_dirs = write_profiles(repo_root, state_dir / "profiles")
    (repo_root / "config" / "accounts.yaml").write_text(
        f"accounts:\n  - alias: max-a\n    config_dir: {launch_dirs[0]}\n",
        encoding="utf-8",
    )

    result = invoke(
        [*base_arguments(configured_repo), "account-switch", "audit-stores"]
    )

    receipt = json.loads(result.stdout.strip().splitlines()[-1])
    assert result.exit_code == 1 and receipt["ok"] is False
    assert receipt["config_finding"]["finding"] == ACCOUNTS_CONFIG_INVALID
    assert (
        str(repo_root / "config" / "accounts.yaml")
        in (receipt["config_finding"]["clears_with"])
    )


def test_launcher_verify_account_on_an_invalid_accounts_config_is_a_receipt(
    configured_repo: tuple[Path, Path],
) -> None:
    from tests.test_cli import base_arguments, invoke, write_profiles

    repo_root, state_dir = configured_repo
    launch_dirs = write_profiles(repo_root, state_dir / "profiles")
    (repo_root / "config" / "accounts.yaml").write_text(
        f"accounts:\n  - alias: max-a\n    config_dir: {launch_dirs[0]}\n",
        encoding="utf-8",
    )

    result = invoke(
        [
            *base_arguments(configured_repo),
            "account-switch",
            "verify-account",
            "--kind",
            "canonical",
            "--alias",
            "max-a",
        ]
    )

    assert result.exit_code == 1
    assert "Traceback" not in result.stdout + (result.stderr or "")
    receipt = json.loads(result.stdout.strip().splitlines()[-1])
    assert receipt["ok"] is False
    assert receipt["config_finding"]["finding"] == ACCOUNTS_CONFIG_INVALID
