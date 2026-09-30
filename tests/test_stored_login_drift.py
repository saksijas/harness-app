"""INFRA-456: a stored login whose identity changes without a deliberate
login raises one deduplicated, non-gating decision; a deliberate login
raises none.

Every test runs the REAL daemon credential-maintenance tick
(``cli._daemon_credential_renewal_tick``) over ``tmp_path`` against
schema-shaped, obviously synthetic login documents (distinct account
UUIDs, Date-bearing ``profileFetchedAt`` stamps). The deliberate login
is journaled through the REAL ``AccountSwitch.verify_alias`` (what
``verify-account`` runs) over the fake credential store and fake native
client ``tests/test_account_switch.py`` already pins -- never a real
Keychain, profile directory or ``claude``.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Iterator
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest

from hermes_orchestrator import account_switch
from hermes_orchestrator.account_switch import (
    ClaudePromptTurnIdentity,
    _identity_fingerprint,
)
from hermes_orchestrator.db import Database
from hermes_orchestrator.operator_decisions import (
    LANELESS_DECISION_CATEGORIES,
    NON_GATING_DECISION_CATEGORIES,
    OperatorDecisions,
    issue_has_gating_pending_decision,
)
from hermes_orchestrator.profiles import ProfileRegistry, load_launch_profiles
from hermes_orchestrator.stored_login_drift import (
    BASELINE_EVENT,
    CHANGE_EVENT,
    DELIBERATE_LOGIN_EVENT,
    IDENTITY_CHANGED_CATEGORY,
    NOTICE_ISSUE_ID,
    NOTICE_RESOLVED_BY,
    NOTICE_RESOLVED_EVENT,
)
from tests.test_account_switch import (
    _TURN_OK,
    DEST_REFRESH,
    DEST_TOKEN,
    NOW,
    FakeBarrier,
    FakeCredentialStore,
    StoreBackedIdentity,
    _credential,
    _make_switch,
    _NativeClientTurnCommand,
    _token_identities,
)

ALIASES = ("max-a", "max-b", "max-c", "max-d")

#: Obviously fake identity strings; none may reach a decision row, a
#: raised entry or stderr (only their 16-hex fingerprints reach this
#: module's own journal events, the ``account_alias.bound`` shape).
A_UUID = "fake-account-uuid-a-1111"
B_UUID = "fake-account-uuid-b-2222"
C_UUID = "fake-account-uuid-c-3333"
D_UUID = "fake-account-uuid-d-4444"
E_UUID = "fake-account-uuid-e-5555"
F_UUID = "fake-account-uuid-f-6666"
FAKE_EMAIL = "fake-person@example.invalid"
FAKE_ORG = "fake-organization-id-7777"
IDENTITY_STRINGS = (A_UUID, B_UUID, C_UUID, D_UUID, E_UUID, F_UUID, FAKE_EMAIL)

#: Date-bearing stamps (epoch ms, the native client's shape).
OLD_STAMP = (NOW - timedelta(days=3)).timestamp() * 1000
FRESH_STAMP = (NOW - timedelta(minutes=1)).timestamp() * 1000


def _write_login(directory: Path, account_uuid: str | None, stamp: float) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    document = directory / ".claude.json"
    if account_uuid is None:
        document.unlink(missing_ok=True)
        return
    document.write_text(
        json.dumps(
            {
                "hasCompletedOnboarding": True,
                "oauthAccount": {
                    "accountUuid": account_uuid,
                    "emailAddress": FAKE_EMAIL,
                    "organizationUuid": FAKE_ORG,
                    "profileFetchedAt": stamp,
                },
            }
        ),
        encoding="utf-8",
    )


class _Repo:
    def __init__(
        self,
        repo_root: Path,
        state_dir: Path,
        database: Database,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        self.repo_root = repo_root
        self.state_dir = state_dir
        self.database = database
        self._monkeypatch = monkeypatch
        self.canonical_root = repo_root / "canonical"

    def login(
        self, alias: str, account_uuid: str | None, stamp: float = OLD_STAMP
    ) -> Path:
        """The alias's ``config/profiles.yaml`` document (its stored login
        while ``config/seats.yaml`` is absent)."""

        directory = self.repo_root / alias
        _write_login(directory, account_uuid, stamp)
        return directory

    def settings(self) -> Any:
        from hermes_orchestrator.config import load_settings

        return load_settings(self.repo_root, self.state_dir)

    def seats(self) -> ProfileRegistry:
        return ProfileRegistry.load(self.repo_root / "config" / "profiles.yaml")

    def tick(self) -> None:
        """One REAL daemon maintenance tick, interval gates re-armed."""

        from hermes_orchestrator import cli as cli_module

        for name in ("_last_identity_notice_at", "_last_stored_login_drift_at"):
            self._monkeypatch.setattr(cli_module, name, None, raising=False)
        asyncio.run(
            cli_module._daemon_credential_renewal_tick(self.database, self.settings())
        )

    def verify_account(
        self,
        alias: str,
        token: str,
        owner_uuid: str,
        registry: ProfileRegistry | None = None,
    ) -> Any:
        """The REAL ``verify-account --kind seat --alias <alias>`` service
        entry point after a native ``/login``: the directory's store holds
        the new account's credential, the fake native client maps its
        token to ``owner_uuid``. Answers the verification."""

        seats = registry if registry is not None else self.seats()
        directory = seats.get(alias).config_dir
        store = FakeCredentialStore({directory: _credential(token, DEST_REFRESH)})
        client = _NativeClientTurnCommand(
            _TURN_OK, store=store, owners={token: owner_uuid}
        )
        switch = _make_switch(
            self.database,
            seats,
            credential_store=store,
            barrier=FakeBarrier(),
            account_identity=StoreBackedIdentity(store, _token_identities()),
            identity_turn=ClaudePromptTurnIdentity(client),
            now_factory=lambda: NOW.replace(microsecond=750_000),
        )
        return asyncio.run(switch.verify_alias("seat", alias))

    def decisions(self) -> list[dict[str, Any]]:
        return [
            dict(row)
            for row in self.database.execute(
                "SELECT * FROM operator_decisions WHERE category = ? ORDER BY rowid",
                (IDENTITY_CHANGED_CATEGORY,),
            ).fetchall()
        ]

    def events(self, *types: str) -> list[dict[str, Any]]:
        rows = self.database.execute(
            "SELECT * FROM events ORDER BY sequence"
        ).fetchall()
        found = []
        for row in rows:
            if types and row["event_type"] not in types:
                continue
            event = dict(row)
            event["payload"] = json.loads(str(row["payload_json"]))
            found.append(event)
        return found

    def baselines(self, alias: str) -> list[dict[str, Any]]:
        return [
            event["payload"]
            for event in self.events(BASELINE_EVENT)
            if event["aggregate_id"] == alias
        ]


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[_Repo]:
    from hermes_orchestrator import cli as cli_module
    from tests.test_runtime import active_repo

    repo_root, state_dir = active_repo(tmp_path)
    lines = ["accounts:"]
    for alias in ALIASES:
        directory = tmp_path / "canonical" / alias
        directory.mkdir(parents=True, exist_ok=True)
        lines.append(f"  - {{alias: {alias}, config_dir: {directory}}}")
    (repo_root / "config" / "accounts.yaml").write_text(
        "\n".join(lines) + "\n", encoding="utf-8"
    )

    async def no_renewal(*args: Any, **kwargs: Any) -> Any:
        return None

    monkeypatch.setattr(cli_module, "_credential_renewal_tick", no_renewal)
    for name in ("_last_journaled_config_finding", "_last_journaled_seats_finding"):
        monkeypatch.setattr(cli_module, name, None, raising=False)
    database = Database.open(state_dir / "state.db")
    value = _Repo(repo_root, state_dir, database, monkeypatch)
    for alias, account in zip(ALIASES, (A_UUID, C_UUID, D_UUID, E_UUID), strict=True):
        value.login(alias, account)
    try:
        yield value
    finally:
        database.close()


def _dump(database: Database) -> dict[str, list[tuple[object, ...]]]:
    from tests.decision_gate_support import full_dump

    return full_dump(database)


def _assert_no_identity_leaves(repo: _Repo, capsys: Any) -> None:
    """No raw identity in any row of any table or on stderr; and no
    fingerprint in a decision row or anything but this module's own two
    journal events (and the pre-existing ``account_alias.bound``)."""

    dump = json.dumps(_dump(repo.database), default=str)
    for identity in IDENTITY_STRINGS:
        assert identity not in dump
    stderr = capsys.readouterr().err
    assert not any(identity in stderr for identity in IDENTITY_STRINGS)
    fingerprints = [_identity_fingerprint(value) for value in IDENTITY_STRINGS]
    for row in repo.decisions():
        text = json.dumps(row, default=str)
        assert not any(fingerprint in text for fingerprint in fingerprints)
    for event in repo.events():
        if event["event_type"] in (
            BASELINE_EVENT,
            CHANGE_EVENT,
            DELIBERATE_LOGIN_EVENT,
        ):
            continue
        text = json.dumps(event["payload"])
        assert not any(fingerprint in text for fingerprint in fingerprints)


# -- acceptance 2: every alias gets a durable identity, once ------------------


def test_first_sight_records_one_baseline_per_alias_and_replay_writes_nothing(
    repo: _Repo,
) -> None:
    repo.tick()

    for alias, account in zip(ALIASES, (A_UUID, C_UUID, D_UUID, E_UUID), strict=True):
        assert repo.baselines(alias) == [
            {
                "alias": alias,
                "config_dir_fingerprint": account_switch._config_dir_fingerprint(
                    repo.repo_root / alias
                ),
                "account_uuid_fingerprint": _identity_fingerprint(account),
                "reason": "first_seen",
            }
        ]
    assert repo.decisions() == []
    settled = _dump(repo.database)

    repo.tick()
    repo.tick()

    assert _dump(repo.database) == settled


def test_an_unreadable_document_is_no_news(repo: _Repo) -> None:
    """Missing, malformed or identity-less: no baseline, no notice."""

    repo.login("max-b", None)
    (repo.repo_root / "max-c" / ".claude.json").write_text("{nope", encoding="utf-8")
    (repo.repo_root / "max-d" / ".claude.json").write_text(
        json.dumps({"oauthAccount": {"profileFetchedAt": OLD_STAMP}}),
        encoding="utf-8",
    )

    repo.tick()

    assert [event["aggregate_id"] for event in repo.events(BASELINE_EVENT)] == ["max-a"]
    assert repo.decisions() == []


# -- acceptance 1 + 3: a deliberate login raises nothing ----------------------


def test_a_deliberate_login_is_not_flagged(repo: _Repo, capsys: Any) -> None:
    """The operator's ``/login`` of another account (fresh stamp), then
    ``verify-account`` -- the journaled deliberate login. The tick moves
    the baseline to the bound account and raises nothing, and replays
    write nothing."""

    repo.tick()
    repo.login("max-a", B_UUID, stamp=FRESH_STAMP)
    verified = repo.verify_account("max-a", DEST_TOKEN, B_UUID)
    assert verified.account_uuid_fingerprint == _identity_fingerprint(B_UUID)
    binding = repo.events(DELIBERATE_LOGIN_EVENT)[-1]

    repo.tick()

    assert repo.decisions() == []
    assert repo.events(CHANGE_EVENT) == []
    assert repo.baselines("max-a")[-1] == {
        "alias": "max-a",
        "config_dir_fingerprint": account_switch._config_dir_fingerprint(
            repo.repo_root / "max-a"
        ),
        "account_uuid_fingerprint": _identity_fingerprint(B_UUID),
        "reason": "deliberate_login",
        "binding_event_id": binding["event_id"],
    }
    settled = _dump(repo.database)
    repo.tick()
    assert _dump(repo.database) == settled
    _assert_no_identity_leaves(repo, capsys)


def test_a_binding_of_another_directory_explains_nothing(repo: _Repo) -> None:
    """A deliberate login is per DIRECTORY: ``max-b`` verified onto the
    account ``max-a`` silently changed to does not explain ``max-a``."""

    repo.tick()
    repo.login("max-b", B_UUID, stamp=FRESH_STAMP)
    repo.verify_account("max-b", DEST_TOKEN, B_UUID)
    repo.login("max-a", B_UUID, stamp=FRESH_STAMP)

    repo.tick()

    assert [row["request_key"].split(":")[1] for row in repo.decisions()] == ["max-a"]


# -- acceptance 3 + 4: a silent swap is flagged exactly once -----------------


def test_a_silent_identity_swap_is_flagged_once(repo: _Repo, capsys: Any) -> None:
    repo.tick()
    baseline = repo.events(BASELINE_EVENT)[0]
    repo.login("max-a", B_UUID, stamp=FRESH_STAMP)  # no login event behind it

    repo.tick()

    decisions = repo.decisions()
    assert len(decisions) == 1
    notice = decisions[0]
    assert notice["status"] == "pending"
    assert notice["request_key"] == (
        f"{IDENTITY_CHANGED_CATEGORY}:max-a:{baseline['event_id']}"
    )
    assert notice["issue_id"] == NOTICE_ISSUE_ID
    assert "max-a" in notice["question"]
    assert "verify-account --kind seat --alias max-a" in notice["recommendation"]
    raised = repo.events("operator_decision.raised")
    change = repo.events(CHANGE_EVENT)
    assert [event["aggregate_id"] for event in raised] == [notice["decision_id"]]
    assert [event["payload"] for event in change] == [
        {
            "alias": "max-a",
            "config_dir_fingerprint": baseline["payload"]["config_dir_fingerprint"],
            "account_uuid_fingerprint": _identity_fingerprint(B_UUID),
            "decision_id": notice["decision_id"],
        }
    ]
    # The baseline did NOT move: the change is unexplained.
    assert len(repo.baselines("max-a")) == 1
    settled = _dump(repo.database)

    repo.tick()
    repo.tick()

    assert _dump(repo.database) == settled
    _assert_no_identity_leaves(repo, capsys)


def test_the_notice_gates_nothing_and_wakes_nothing(repo: _Repo) -> None:
    assert IDENTITY_CHANGED_CATEGORY in NON_GATING_DECISION_CATEGORIES
    assert IDENTITY_CHANGED_CATEGORY in LANELESS_DECISION_CATEGORIES
    repo.tick()
    repo.login("max-a", B_UUID)
    repo.tick()

    assert len(repo.decisions()) == 1
    assert not issue_has_gating_pending_decision(repo.database, NOTICE_ISSUE_ID)


# -- acceptance 4: the clearing step --------------------------------------------


def test_verify_account_clears_the_notice_and_a_later_swap_is_news(
    repo: _Repo,
) -> None:
    repo.tick()
    repo.login("max-a", B_UUID, stamp=FRESH_STAMP)
    repo.tick()
    raised = repo.decisions()[0]

    # The clearing command the notice names, run by the operator.
    repo.verify_account("max-a", DEST_TOKEN, B_UUID)
    repo.tick()

    cleared = repo.decisions()
    assert len(cleared) == 1
    assert cleared[0]["decision_id"] == raised["decision_id"]
    assert (cleared[0]["status"], cleared[0]["answer"]) == ("approved", "cleared")
    resolved = repo.events(NOTICE_RESOLVED_EVENT)
    assert len(resolved) == 1
    assert resolved[0]["payload"]["resolved_by"] == NOTICE_RESOLVED_BY
    assert resolved[0]["aggregate_id"] == raised["decision_id"]
    assert [entry["reason"] for entry in repo.baselines("max-a")] == [
        "first_seen",
        "deliberate_login",
    ]
    settled = _dump(repo.database)
    repo.tick()
    assert _dump(repo.database) == settled

    # A later silent swap is a NEW change against the NEW baseline.
    repo.login("max-a", F_UUID)
    repo.tick()

    decisions = repo.decisions()
    assert len(decisions) == 2
    assert decisions[1]["status"] == "pending"
    assert decisions[1]["request_key"] != raised["request_key"]


def test_undoing_the_swap_resolves_the_notice(repo: _Repo) -> None:
    repo.tick()
    repo.login("max-a", B_UUID)
    repo.tick()
    repo.login("max-a", A_UUID)

    repo.tick()

    [notice] = repo.decisions()
    assert (notice["status"], notice["answer"]) == ("approved", "cleared")
    assert len(repo.baselines("max-a")) == 1
    assert len(repo.events(NOTICE_RESOLVED_EVENT)) == 1


def test_an_unreadable_document_never_cures_a_pending_notice(repo: _Repo) -> None:
    repo.tick()
    repo.login("max-a", B_UUID)
    repo.tick()
    settled = _dump(repo.database)

    repo.login("max-a", None)
    repo.tick()

    assert _dump(repo.database) == settled
    assert repo.decisions()[0]["status"] == "pending"


def test_an_operator_answer_acknowledges_only_the_change_it_described(
    repo: _Repo,
) -> None:
    """Answered while the change still stands: the baseline moves to the
    account the notice OBSERVED (B). A second change (F) that landed
    before the answer is not absorbed -- it is its own notice."""

    repo.tick()
    repo.login("max-a", B_UUID)
    repo.tick()
    first = repo.decisions()[0]
    repo.login("max-a", F_UUID)
    repo.tick()
    assert len(repo.decisions()) == 1  # still the one pending notice

    OperatorDecisions(repo.database).resolve(
        str(first["decision_id"]),
        status="approved",
        answer="mine",
        source_message="operator: I logged max-a in to that account",
    )
    repo.tick()

    baselines = repo.baselines("max-a")
    assert [entry["reason"] for entry in baselines] == [
        "first_seen",
        "operator_acknowledged",
    ]
    assert baselines[-1]["account_uuid_fingerprint"] == _identity_fingerprint(B_UUID)
    assert baselines[-1]["decision_id"] == first["decision_id"]
    decisions = repo.decisions()
    assert [row["status"] for row in decisions] == ["approved", "pending"]
    assert decisions[0]["answer"] == "mine"  # the operator's answer, untouched
    settled = _dump(repo.database)
    repo.tick()
    assert _dump(repo.database) == settled


def test_an_answer_on_an_undone_change_moves_nothing(repo: _Repo) -> None:
    repo.tick()
    repo.login("max-a", B_UUID)
    repo.tick()
    notice = repo.decisions()[0]
    repo.login("max-a", A_UUID)
    OperatorDecisions(repo.database).resolve(
        str(notice["decision_id"]),
        status="rejected",
        answer="not mine; restored",
        source_message="operator: restored max-a",
    )
    settled = _dump(repo.database)

    repo.tick()

    assert _dump(repo.database) == settled
    assert len(repo.baselines("max-a")) == 1


# -- seats.yaml enabled: the canonical stored login, never the seat store -----


def test_with_seats_enabled_the_canonical_stored_login_is_compared(
    repo: _Repo, monkeypatch: pytest.MonkeyPatch
) -> None:
    from hermes_orchestrator import cli as cli_module

    (repo.repo_root / "config" / "seats.yaml").write_text(
        "enabled: true\n"
        f"seat_root: {repo.repo_root / 'seats'}\n"
        "stored_logins: accounts\n",
        encoding="utf-8",
    )

    async def no_seed(*args: Any, **kwargs: Any) -> list[Any]:
        return []

    monkeypatch.setattr(cli_module, "_seat_store_seed_tick", no_seed)
    layout = load_launch_profiles(repo.repo_root / "config" / "profiles.yaml").layout
    for alias, account in zip(ALIASES, (A_UUID, C_UUID, D_UUID, E_UUID), strict=True):
        _write_login(repo.canonical_root / alias, account, OLD_STAMP)
        _write_login(layout.launch_dir(alias), account, OLD_STAMP)
    repo.tick()
    # An intended switch rewrites the SEAT-PRIVATE launch document only.
    _write_login(layout.launch_dir("max-b"), B_UUID, FRESH_STAMP)
    repo.tick()
    assert repo.decisions() == []

    _write_login(repo.canonical_root / "max-a", B_UUID, FRESH_STAMP)
    repo.tick()

    [notice] = repo.decisions()
    assert "verify-account --kind canonical --alias max-a" in notice["recommendation"]
    assert "--reassign" in notice["recommendation"]
    assert repo.events(BASELINE_EVENT)[0]["payload"]["config_dir_fingerprint"] == (
        account_switch._config_dir_fingerprint(repo.canonical_root / "max-a")
    )


# -- passive ---------------------------------------------------------------------


def test_the_tick_is_passive(repo: _Repo, monkeypatch: pytest.MonkeyPatch) -> None:
    """No subprocess, no credential store, no Keychain, no native turn:
    detection reads documents and the journal only."""

    import os
    import pty
    import subprocess

    from hermes_orchestrator import cli as cli_module
    from hermes_orchestrator import keychain

    repo.tick()
    repo.login("max-a", B_UUID)

    def forbidden(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("the identity-change notice must stay passive")

    for module, name in (
        (subprocess, "Popen"),
        (subprocess, "run"),
        (subprocess, "call"),
        (subprocess, "check_output"),
        (os, "system"),
        (os, "fork"),
        (pty, "fork"),
        (asyncio, "create_subprocess_exec"),
        (asyncio, "create_subprocess_shell"),
        (account_switch.SecurityCommandCredentialStore, "read"),
        (account_switch.SecurityCommandCredentialStore, "write_access_only"),
        (account_switch.AccountSwitch, "execute"),
        (account_switch.AccountSwitch, "verify_alias"),
        (keychain.Keychain, "read"),
    ):
        monkeypatch.setattr(module, name, forbidden)
    for name in dir(os):
        if name.startswith(("exec", "spawn", "posix_spawn")):
            monkeypatch.setattr(os, name, forbidden)

    report = asyncio.run(
        cli_module._stored_login_drift_tick(repo.database, repo.settings(), force=True)
    )

    assert len(report.raised) == 1


def test_the_deliberate_login_event_is_the_one_binding_writer(repo: _Repo) -> None:
    assert DELIBERATE_LOGIN_EVENT == account_switch._ALIAS_BOUND


def test_two_concurrent_passes_on_two_connections_write_once(repo: _Repo) -> None:
    """Every write re-plans inside its own ``BEGIN IMMEDIATE``: two
    passes racing on first sight AND on a swap converge on one baseline
    per alias and one notice."""

    import threading

    from hermes_orchestrator.stored_login_drift import notice_identity_changes

    seats = repo.seats()

    def race() -> None:
        start = threading.Barrier(2)
        errors: list[BaseException] = []

        def run() -> None:
            connection = Database.open(repo.state_dir / "state.db")
            try:
                start.wait(timeout=10)
                notice_identity_changes(connection, seats)
            except BaseException as error:  # pragma: no cover - failure path
                errors.append(error)
            finally:
                connection.close()

        threads = [threading.Thread(target=run) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=30)
        assert errors == []

    race()
    assert len(repo.events(BASELINE_EVENT)) == len(ALIASES)
    repo.login("max-a", B_UUID)
    race()
    assert len(repo.decisions()) == 1
    assert len(repo.events(CHANGE_EVENT)) == 1


# -- critique 1: a layout where no verify-account kind binds the directory ---


def _enable_seats(repo: _Repo, monkeypatch: pytest.MonkeyPatch, source: str) -> Any:
    from hermes_orchestrator import cli as cli_module

    lines = ["enabled: true\n", f"seat_root: {repo.repo_root / 'seats'}\n"]
    if source:
        lines.append(f"stored_logins: {source}\n")
    (repo.repo_root / "config" / "seats.yaml").write_text(
        "".join(lines), encoding="utf-8"
    )

    async def no_seed(*args: Any, **kwargs: Any) -> list[Any]:
        return []

    monkeypatch.setattr(cli_module, "_seat_store_seed_tick", no_seed)
    loaded = load_launch_profiles(repo.repo_root / "config" / "profiles.yaml")
    assert loaded.layout.enabled and loaded.layout.refusal is None
    return loaded


def test_with_stored_logins_in_profiles_the_named_step_clears_the_notice(
    repo: _Repo, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``config/seats.yaml`` enabled with the default ``stored_logins:
    profiles``: the stored login is the ``profiles.yaml`` directory, but
    ``verify-account --kind seat`` binds the seat-private LAUNCH
    directory -- so it can never clear this notice, and the notice does
    not name it. The step it names (approving it through the real
    ``hermes-command``) clears it, and nothing is raised again."""

    from tests.test_cli import base_arguments, invoke

    loaded = _enable_seats(repo, monkeypatch, "")
    repo.tick()
    repo.login("max-a", B_UUID, stamp=FRESH_STAMP)
    repo.tick()

    [notice] = repo.decisions()
    for text in (notice["recommendation"], notice["facts_json"]):
        assert "verify-account --kind" not in text
    assert "apply_operator_decision" in notice["recommendation"]
    assert '"status": "approved"' in notice["recommendation"]

    # What --kind seat WOULD bind here: the launch directory, which
    # explains nothing about the stored login.
    launch = loaded.registry
    _write_login(launch.get("max-a").config_dir, B_UUID, FRESH_STAMP)
    repo.verify_account("max-a", DEST_TOKEN, B_UUID, registry=launch)
    repo.tick()
    assert [row["status"] for row in repo.decisions()] == ["pending"]

    # The named step: approve it, exactly as the notice spells it.
    arguments = base_arguments((repo.repo_root, repo.state_dir))
    payload = {
        "intent": "apply_operator_decision",
        "decision_id": notice["decision_id"],
        "status": "approved",
        "answer": "mine",
        "source_message": "operator: that login was mine",
    }
    result = invoke([*arguments, "hermes-command", "--json", json.dumps(payload)])
    assert result.exit_code == 0, result.stderr
    repo.tick()

    assert [row["status"] for row in repo.decisions()] == ["approved"]
    assert [entry["reason"] for entry in repo.baselines("max-a")] == [
        "first_seen",
        "operator_acknowledged",
    ]
    settled = _dump(repo.database)
    repo.tick()
    assert _dump(repo.database) == settled


def test_an_alias_missing_from_accounts_yaml_is_cleared_by_the_seat_kind(
    repo: _Repo, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``stored_logins: accounts`` with ``max-d`` absent from
    ``config/accounts.yaml``: its stored login falls back to the
    ``profiles.yaml`` directory, and so does its LAUNCH directory
    (``SeatStoreLayout.launch_dir`` keeps an unresolved alias there), so
    ``--kind seat`` binds exactly that directory -- the kind is derived
    from the real directories, never assumed -- and running it clears
    the notice."""

    (repo.repo_root / "config" / "accounts.yaml").write_text(
        "accounts:\n"
        + "".join(
            f"  - {{alias: {alias}, config_dir: {repo.canonical_root / alias}}}\n"
            for alias in ALIASES[:3]
        ),
        encoding="utf-8",
    )
    loaded = _enable_seats(repo, monkeypatch, "accounts")
    assert loaded.registry.get("max-d").config_dir == repo.repo_root / "max-d"
    for alias, account in zip(ALIASES[:3], (A_UUID, C_UUID, D_UUID), strict=True):
        _write_login(repo.canonical_root / alias, account, OLD_STAMP)
    repo.tick()
    repo.login("max-d", B_UUID, stamp=FRESH_STAMP)
    _write_login(repo.canonical_root / "max-a", F_UUID, FRESH_STAMP)
    repo.tick()

    by_alias = {row["request_key"].split(":")[1]: row for row in repo.decisions()}
    assert set(by_alias) == {"max-a", "max-d"}
    assert (
        "verify-account --kind canonical --alias max-a"
        in (by_alias["max-a"]["recommendation"])
    )
    assert (
        "verify-account --kind seat --alias max-d"
        in (by_alias["max-d"]["recommendation"])
    )

    repo.verify_account("max-d", DEST_TOKEN, B_UUID, registry=loaded.registry)
    repo.tick()

    by_alias = {row["request_key"].split(":")[1]: row for row in repo.decisions()}
    assert (by_alias["max-d"]["status"], by_alias["max-d"]["answer"]) == (
        "approved",
        "cleared",
    )
    assert by_alias["max-a"]["status"] == "pending"


# -- critique 2: "Not mine" never accepts the rejected account -------------------


def test_a_rejected_notice_keeps_the_baseline(repo: _Repo) -> None:
    repo.tick()
    repo.login("max-a", B_UUID)
    repo.tick()
    [notice] = repo.decisions()
    OperatorDecisions(repo.database).resolve(
        str(notice["decision_id"]),
        status="rejected",
        answer="not mine",
        source_message="operator: I did not log max-a in to that account",
    )
    repo.tick()

    # No acknowledgement: the baseline is still the original account.
    assert [entry["reason"] for entry in repo.baselines("max-a")] == ["first_seen"]
    assert [row["status"] for row in repo.decisions()] == ["rejected"]
    settled = _dump(repo.database)
    repo.tick()
    assert _dump(repo.database) == settled

    # Yet another account is news again (same baseline, a new row) ...
    repo.login("max-a", F_UUID)
    repo.tick()
    decisions = repo.decisions()
    assert [row["status"] for row in decisions] == ["rejected", "pending"]
    assert decisions[1]["request_key"] == notice["request_key"]
    # ... and restoring the original account resolves it.
    repo.login("max-a", A_UUID)
    repo.tick()
    assert [row["status"] for row in repo.decisions()] == ["rejected", "approved"]
    assert [entry["reason"] for entry in repo.baselines("max-a")] == ["first_seen"]


# -- critique 3: an unfinished account switch explains its destination --------


def test_an_open_switch_in_adoption_uncertain_raises_nothing(repo: _Repo) -> None:
    """The live shape of INFRA-370's stuck switch: seat ``max-a`` switched
    onto ``max-b``'s account through the production barrier, left open
    in ``adoption_uncertain`` (it binds only on completion). The seat's
    ``.claude.json`` then names the destination account (the native
    client's re-fetch). That is not a silent change: nothing is raised,
    nothing moves. Another account in the same seat still is one."""

    from hermes_orchestrator.account_switch import (
        AccountSwitchRefused,
        open_switch_for_cell,
    )
    from tests.test_account_switch import (
        DEST_ACCOUNT_UUID,
        SEAT_ACCOUNT_UUID,
        SESSION_ID,
        _dest_credential,
        _production_barrier,
        _seat_credential,
        _seed_capacity_observation,
        _seed_switchable_cell,
    )
    from tests.test_cmux_surfaces import FakePort

    repo.login("max-a", SEAT_ACCOUNT_UUID)
    repo.login("max-b", DEST_ACCOUNT_UUID)
    repo.tick()
    seats = repo.seats()
    generation = _seed_switchable_cell(repo.database, profile_alias="max-a")
    _seed_capacity_observation(
        repo.database,
        "max-b",
        state="available",
        observed_at=NOW - timedelta(minutes=5),
    )
    store = FakeCredentialStore(
        {
            seats.get("max-a").config_dir: _seat_credential(),
            seats.get("max-b").config_dir: _dest_credential(),
        }
    )
    port = FakePort()
    port.screen = "\n".join(["Hello there.", "", "\u276f ", "? for shortcuts"])
    barrier, _command = _production_barrier(port)
    switch = _make_switch(repo.database, seats, credential_store=store, barrier=barrier)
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
    assert excinfo.value.reason == "adoption_uncertain"
    assert open_switch_for_cell(repo.database, "cell-demo") is not None
    baselines_before = repo.baselines("max-a")

    repo.login("max-a", DEST_ACCOUNT_UUID, stamp=FRESH_STAMP)
    repo.tick()

    assert repo.decisions() == []
    assert repo.baselines("max-a") == baselines_before
    settled = _dump(repo.database)
    repo.tick()
    assert _dump(repo.database) == settled

    repo.login("max-a", F_UUID, stamp=FRESH_STAMP)
    repo.tick()
    assert len(repo.decisions()) == 1


# -- INFRA-587: the additive binding fields are not identity ------------------


def test_a_seat_verification_journals_the_additive_binding_fields(
    repo: _Repo,
) -> None:
    """INFRA-587: every ``account_alias.bound`` now carries
    ``account_alias``/``cell_id``/``session_id``; a seat verification
    knows none of them, so all are ``None``."""

    repo.tick()
    repo.login("max-a", B_UUID, stamp=FRESH_STAMP)
    repo.verify_account("max-a", DEST_TOKEN, B_UUID)

    payload = repo.events(DELIBERATE_LOGIN_EVENT)[-1]["payload"]

    assert (payload["account_alias"], payload["cell_id"], payload["session_id"]) == (
        None,
        None,
        None,
    )


@pytest.mark.parametrize(
    "extra",
    [
        {},  # a row written before INFRA-587
        {"account_alias": None, "cell_id": None, "session_id": None},
        {"account_alias": "not-an-account", "cell_id": "cell-x", "session_id": "s"},
    ],
    ids=["pre-587-row", "unknown-fields", "unrelated-fields"],
)
def test_the_additive_binding_fields_never_decide_a_deliberate_login(
    repo: _Repo, extra: dict[str, Any]
) -> None:
    """Old rows still parse, and the new keys are descriptive only: the
    same fingerprints explain the login (a ``deliberate_login`` baseline,
    no notice) whatever ``account_alias``/``cell_id``/``session_id`` say,
    and the baseline copies none of them."""

    from hermes_orchestrator.events import EventInput, EventStore

    repo.tick()
    repo.login("max-a", B_UUID, stamp=FRESH_STAMP)
    events = EventStore(repo.database)
    with repo.database.transaction() as connection:
        binding = events.append(
            connection,
            EventInput(
                event_type=DELIBERATE_LOGIN_EVENT,
                aggregate_type="account_alias",
                aggregate_id="account_alias:seat:max-a",
                payload={
                    "kind": "seat",
                    "alias": "max-a",
                    "account_uuid_fingerprint": _identity_fingerprint(B_UUID),
                    "account_fingerprint": None,
                    "config_dir_fingerprint": account_switch._config_dir_fingerprint(
                        repo.repo_root / "max-a"
                    ),
                    "reason": "verified_login",
                    "previous_account_uuid_fingerprint": None,
                    **extra,
                },
            ),
        )

    repo.tick()

    assert repo.decisions() == []
    assert repo.events(CHANGE_EVENT) == []
    assert repo.baselines("max-a")[-1] == {
        "alias": "max-a",
        "config_dir_fingerprint": account_switch._config_dir_fingerprint(
            repo.repo_root / "max-a"
        ),
        "account_uuid_fingerprint": _identity_fingerprint(B_UUID),
        "reason": "deliberate_login",
        "binding_event_id": binding.event_id,
    }
