"""INFRA-608: a manual ``/login`` in a seat is adopted as the seat's grant.

Driven through the real entry points: the census pass
(``cli.main(["usage-census", ...])``, :mod:`tests.test_usage_census`'s
schema-shaped world -- every store a file under ``tmp_path``, the process
list and HTTP fakes), ``cli.main(["status", ...])`` and the launch
wrapper ``seat_credential_exec`` reading the real state database. No test
runs ``claude`` or ``security`` or touches a real seat, Keychain item or
live database.
"""

from __future__ import annotations

import io
import json
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
import yaml

from hermes_orchestrator import seat_login_adoption
from hermes_orchestrator.account_credentials import (
    CREDENTIAL_UNAVAILABLE_EXIT,
    GRANT_EVENT,
    OAUTH_TOKEN_ENV,
    current_grant,
    grant_event,
    seat_credential_exec,
)
from hermes_orchestrator.account_switch import _config_dir_fingerprint
from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventInput, EventStore
from hermes_orchestrator.keychain import KeychainItemMissing
from hermes_orchestrator.seat_login_adoption import (
    ADOPTED_EVENT,
    OBSERVED_EVENT,
    DatabaseGrantAdoption,
)
from tests.test_cli import invoke
from tests.test_usage_census import World, _census, _ports

PROJECT = "demo"


@pytest.fixture
def world(tmp_path: Path) -> World:
    value = World(tmp_path.resolve())
    # What ``status`` needs of a config root, beside the census's own
    # profiles.yaml / accounts.yaml.
    (value.config / "projects.yaml").write_text(
        "projects:\n"
        f"  {PROJECT}:\n"
        "    linear_team: ENG\n"
        f"    repo_path: {value.root}\n"
        "    integration_branch: main\n"
        "    github_repo: owner/demo\n",
        encoding="utf-8",
    )
    (value.config / "policies.yaml").write_text(
        "mode: observe\nmax_unresolved_ci_merges: 2\n", encoding="utf-8"
    )
    return value


def _grant(world: World, **fields: Any) -> str:
    fields.setdefault("project_key", PROJECT)
    fields.setdefault("cell_id", None)
    fields.setdefault("target", "role")
    fields.setdefault("previous_account_alias", None)
    with world.database.transaction() as connection:
        record = EventStore(world.database).append(connection, grant_event(**fields))
    return record.event_id


def _pass(
    world: World, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> dict[str, Any]:
    ports = _ports(world)
    ports.grant_adoption = DatabaseGrantAdoption(world.db_path)
    document = _census(monkeypatch, capsys, world, ports)
    assert document["grant_adoptions"]["refused"] is None
    return document


def _rows(document: dict[str, Any]) -> list[dict[str, Any]]:
    return document["grant_adoptions"]["rows"]


def _journal(world: World) -> list[tuple[str, str]]:
    return [
        (str(row["event_type"]), str(row["event_id"]))
        for row in world.database.execute(
            "SELECT event_type, event_id FROM events ORDER BY sequence"
        ).fetchall()
    ]


def _decisions(world: World) -> list[dict[str, Any]]:
    return [
        dict(row)
        for row in world.database.execute(
            "SELECT decision_id, category, status, request_key, question "
            "FROM operator_decisions ORDER BY rowid"
        ).fetchall()
    ]


def _payloads(world: World, event_type: str) -> list[dict[str, Any]]:
    return [
        json.loads(str(row["payload_json"]))
        for row in world.database.execute(
            "SELECT payload_json FROM events WHERE event_type = ? ORDER BY sequence",
            (event_type,),
        ).fetchall()
    ]


def _builder_on_max_b(world: World, account: str = "b") -> str:
    """The builder cell runs in seat max-b (stored login ``b``) and the
    builder role is granted ``account``."""

    world.cell("cell-builder", "max-b", project=PROJECT)
    return _grant(world, role="builder", account_alias=account)


def test_a_manual_login_is_adopted_as_the_grant_within_one_pass_and_shown(
    world: World,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    original = _builder_on_max_b(world)
    first = _pass(world, monkeypatch, capsys)
    assert [row["outcome"] for row in _rows(first)] == ["matches_grant"]
    assert current_grant(world.database, "cell-builder").event_id == original

    world.login("max-b", "c")  # the operator's /login in the seat's pane
    document = _pass(world, monkeypatch, capsys)

    [row] = _rows(document)
    assert row["outcome"] == "adopted"
    assert (row["seat"], row["from"], row["to"]) == ("max-b", "b", "c")
    assert row["separation_violations"] == []
    grant = current_grant(world.database, "cell-builder")
    assert grant.account_alias == "c"
    assert grant.scope == "role"
    assert grant.event_id == row["grant_event_id"] != original
    assert grant.credential_source == "seat_login"
    [payload] = _payloads(world, GRANT_EVENT)[1:]
    assert payload["source"] == "manual_login"
    assert payload["seat"] == "max-b"
    assert payload["previous_account_alias"] == "b"
    assert str(world.seat_dir["max-b"]) not in json.dumps(payload)
    # The operator action: seat, time, from, to.
    [action] = _payloads(world, ADOPTED_EVENT)
    assert action["seat"] == "max-b"
    assert (action["from_account"], action["to_account"]) == ("b", "c")
    assert action["previous_grant_event_id"] == original
    actor = world.database.execute(
        "SELECT actor, occurred_at FROM events WHERE event_type = ?",
        (ADOPTED_EVENT,),
    ).fetchone()
    assert actor["actor"] == "operator"
    assert actor["occurred_at"] == row["adopted_at"]
    # No stored e-mail is journaled: only its digest.
    journaled = " ".join(
        str(row[0]) for row in world.database.execute("SELECT payload_json FROM events")
    )
    assert "@example.invalid" not in journaled.lower()
    assert _payloads(world, OBSERVED_EVENT)
    # The Coordinator's notice: one non-gating stored-login decision.
    [decision] = _decisions(world)
    assert decision["decision_id"] == row["decision_id"]
    assert decision["category"] == "credential_identity_changed"
    assert decision["status"] == "pending"
    assert "max-b" in decision["question"]
    assert "b -> c" in decision["question"]

    status = invoke(
        ["--repo-root", str(world.root), "--state-dir", str(world.state), "status"]
    )
    assert status.exit_code == 0, status.stderr
    assert "SEAT LOGIN ADOPTED: seat max-b (demo builder) grant b -> c" in (
        status.stdout
    )
    payload = json.loads(
        invoke(
            [
                "--repo-root",
                str(world.root),
                "--state-dir",
                str(world.state),
                "status",
                "--json",
            ]
        ).stdout
    )
    [shown] = payload["seat_login_adoptions"]
    assert shown["seat"] == "max-b"
    assert (shown["from_account"], shown["to_account"]) == ("b", "c")
    assert shown["adopted_at"] == row["adopted_at"]
    assert "login adopted" in (world.out / "latest.md").read_text()


def test_a_second_pass_with_the_same_login_writes_nothing(
    world: World,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _builder_on_max_b(world)
    _pass(world, monkeypatch, capsys)
    world.login("max-b", "c")
    _pass(world, monkeypatch, capsys)
    journal, decisions = _journal(world), _decisions(world)

    replay = _pass(world, monkeypatch, capsys)

    assert [row["outcome"] for row in _rows(replay)] == ["matches_grant"]
    assert _journal(world) == journal
    assert _decisions(world) == decisions


def test_a_login_that_predates_the_grant_is_never_adopted(
    world: World,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The operator granted ``a`` while max-b's folder still holds its
    older login ``b`` (the wrapper's token overrides it): no /login
    happened under the grant, so the operator's grant stands."""

    granted = _builder_on_max_b(world, account="a")

    first = _pass(world, monkeypatch, capsys)
    assert [row["outcome"] for row in _rows(first)] == ["baseline_recorded"]
    journal = _journal(world)
    second = _pass(world, monkeypatch, capsys)

    assert [row["outcome"] for row in _rows(second)] == ["login_predates_grant"]
    assert _journal(world) == journal
    assert current_grant(world.database, "cell-builder").event_id == granted
    assert _decisions(world) == []


def test_an_operator_grant_that_lands_first_wins_and_adoption_writes_nothing(
    world: World,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _builder_on_max_b(world)
    _pass(world, monkeypatch, capsys)
    world.login("max-b", "c")
    real_plan = seat_login_adoption._plan
    competing: dict[str, str] = {}

    def plan_then_operator_grants(executor: Any, **kwargs: Any) -> Any:
        planned = real_plan(executor, **kwargs)
        if not competing:
            # A second connection: the operator's `grant` commits between
            # the census's plan and its write transaction.
            other = Database.open(world.db_path)
            try:
                with other.transaction() as connection:
                    competing["id"] = (
                        EventStore(other)
                        .append(
                            connection,
                            grant_event(
                                project_key=PROJECT,
                                cell_id=None,
                                role="builder",
                                account_alias="d",
                                target="role",
                                previous_account_alias="b",
                            ),
                        )
                        .event_id
                    )
            finally:
                other.close()
        return planned

    monkeypatch.setattr(seat_login_adoption, "_plan", plan_then_operator_grants)
    journal_before = len(_journal(world))

    document = _pass(world, monkeypatch, capsys)

    [row] = _rows(document)
    assert (row["outcome"], row["reason"]) == ("refused", "grant_changed")
    assert current_grant(world.database, "cell-builder").event_id == competing["id"]
    assert len(_journal(world)) == journal_before + 1  # the operator's grant only
    assert _payloads(world, ADOPTED_EVENT) == []
    assert _decisions(world) == []
    # The next pass plans against the operator's grant: its first sight
    # records a baseline, so the operator's choice stands.
    monkeypatch.setattr(seat_login_adoption, "_plan", real_plan)
    after = _pass(world, monkeypatch, capsys)
    assert [row["outcome"] for row in _rows(after)] == ["baseline_recorded"]
    assert current_grant(world.database, "cell-builder").account_alias == "d"


def test_a_violated_separation_rule_is_reported_and_never_blocks(
    world: World,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    world.cell("cell-builder", "max-a", project=PROJECT)
    _grant(world, role="builder", account_alias="a")
    world.reviewer_seat(PROJECT, "max-b")
    _grant(
        world,
        role="reviewer",
        account_alias="b",
        separate_from=("builder",),
    )
    _pass(world, monkeypatch, capsys)
    world.login("max-b", "a")  # the Reviewer's seat logs into the Builder's account

    document = _pass(world, monkeypatch, capsys)

    [row] = [row for row in _rows(document) if row["seat"] == "max-b"]
    assert row["outcome"] == "adopted"
    assert row["separation_violations"] == [
        {"role": "builder", "account": "a", "rule": "own"}
    ]
    reviewer = current_grant(world.database, f"reviewer-seat:{PROJECT}")
    assert reviewer.account_alias == "a"
    assert reviewer.separate_from == ("builder",)
    [decision] = _decisions(world)
    facts = world.database.execute(
        "SELECT facts_json FROM operator_decisions WHERE decision_id = ?",
        (decision["decision_id"],),
    ).fetchone()[0]
    assert "separation rule broken" in facts
    status = invoke(
        ["--repo-root", str(world.root), "--state-dir", str(world.state), "status"]
    )
    assert "separation rule broken: shares with builder" in status.stdout


def test_an_unattributed_login_is_reported_and_writes_nothing(
    world: World,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _builder_on_max_b(world)
    _pass(world, monkeypatch, capsys)
    path = world.seat_dir["max-b"] / ".claude.json"
    document = json.loads(path.read_text())
    document["oauthAccount"]["emailAddress"] = "stranger@example.invalid"
    path.write_text(json.dumps(document))
    journal = _journal(world)

    result = _pass(world, monkeypatch, capsys)

    [row] = _rows(result)
    assert (row["outcome"], row["reason"]) == ("not_adoptable", "unknown_account")
    assert _journal(world) == journal


class _NoCredentials:
    def exists(self, alias: str) -> bool:
        return False

    def read(self, alias: str) -> str:
        raise KeychainItemMissing("not enrolled")

    def replace(self, alias: str, token: str) -> None:
        raise AssertionError("never written")


def test_the_relaunch_keeps_the_logged_in_account(
    world: World,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The adopted grant's account ``c`` has no enrolled token: in the
    seat it was adopted from, the wrapper launches with the seat's own
    stored login (no token set, an inherited one stripped); on any other
    seat it fails closed exactly like any grant."""

    _builder_on_max_b(world)
    _pass(world, monkeypatch, capsys)
    world.login("max-b", "c")
    _pass(world, monkeypatch, capsys)
    execs: list[tuple[str, dict[str, str]]] = []

    def launch(config_dir: Path) -> int:
        return seat_credential_exec(
            state_dir=world.state,
            cell_id="cell-builder",
            grant_id="ignored",
            command=["claude", "--session-id", "sess-cell-builder"],
            launch_id="launch-1",
            store=_NoCredentials(),
            environ={
                "CLAUDE_CONFIG_DIR": str(config_dir),
                OAUTH_TOKEN_ENV: "sk-ant-oat01-inherited-NEVER",
                "PATH": "/usr/bin",
            },
            execvpe=lambda file, argv, env: execs.append((file, dict(env))),
            stderr=io.StringIO(),
        )

    assert launch(world.seat_dir["max-b"]) == 0
    [(file, env)] = execs
    assert file == "claude"
    assert OAUTH_TOKEN_ENV not in env
    assert env["CLAUDE_CONFIG_DIR"] == str(world.seat_dir["max-b"])
    assert launch(world.seat_dir["max-c"]) == CREDENTIAL_UNAVAILABLE_EXIT
    assert len(execs) == 1


def test_grant_separate_from_is_recorded_and_listed(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    from hermes_orchestrator import account_credentials

    class Enrolled(_NoCredentials):
        def exists(self, alias: str) -> bool:
            return True

    monkeypatch.setattr(account_credentials, "KeychainAccountCredentials", Enrolled)
    base = ["--repo-root", str(world.root), "--state-dir", str(world.state)]
    world.reviewer_seat(PROJECT, "max-c")
    args = [
        *base,
        "grant",
        "--project",
        PROJECT,
        "--role",
        "reviewer",
        "--account",
        "c",
        "--separate-from",
        "builder",
        "--json",
    ]
    first = invoke(args)
    assert first.exit_code == 0, first.stdout + first.stderr
    assert json.loads(first.stdout)["separate_from"] == ["builder"]
    replay = invoke(args)
    assert json.loads(replay.stdout)["replay"] is True
    listed = json.loads(
        invoke([*base, "grant", "list", "--project", PROJECT, "--json"]).stdout
    )
    [grant] = listed["grants"]
    assert grant["separate_from"] == ["builder"]
    assert grant["source"] == "grant"


def test_no_committed_role_template_pins_a_specific_seat() -> None:
    """INFRA-608: the harness chooses the seat, the grant the account."""

    root = Path(__file__).resolve().parents[1] / "config"
    for name in ("roles.yaml", "roles.topology.example.yaml"):
        document = yaml.safe_load((root / name).read_text(encoding="utf-8"))
        for template, body in document["templates"].items():
            constraint = body.get("profile_constraint")
            assert constraint is None or "*" in constraint, (name, template)


def _decision_text(world: World) -> str:
    return " ".join(
        str(value)
        for row in world.database.execute("SELECT * FROM operator_decisions")
        for value in tuple(row)
    )


def _adopt_c_in_max_b(
    world: World,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    ports_hook: Any = None,
) -> dict[str, Any]:
    _builder_on_max_b(world)
    _pass(world, monkeypatch, capsys)
    world.login("max-b", "c")
    ports = _ports(world)
    if ports_hook is not None:
        ports_hook(ports)
    ports.grant_adoption = DatabaseGrantAdoption(world.db_path)
    return _census(monkeypatch, capsys, world, ports)


def test_an_unenrolled_adopted_account_says_the_grant_holds_only_on_this_seat(
    world: World,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    document = _adopt_c_in_max_b(world, monkeypatch, capsys)

    [row] = _rows(document)
    assert (row["outcome"], row["enrolled"]) == ("adopted", False)
    text = _decision_text(world)
    assert "holds only on seat max-b" in text
    assert "credential enroll --account c" in text
    assert "next relaunch keeps" not in text
    [action] = _payloads(world, ADOPTED_EVENT)
    assert action["enrolled"] is False
    status = invoke(
        ["--repo-root", str(world.root), "--state-dir", str(world.state), "status"]
    )
    assert "account c is not enrolled" in status.stdout


def test_an_enrolled_adopted_account_is_recorded_as_portable(
    world: World,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    def enrolled(ports: Any) -> None:
        ports.oauth_enrolled = lambda alias: alias == "c"

    document = _adopt_c_in_max_b(world, monkeypatch, capsys, enrolled)

    [row] = _rows(document)
    assert (row["outcome"], row["enrolled"]) == ("adopted", True)
    text = _decision_text(world)
    assert "NOT enrolled" not in text and "also holds if its role rotates" in text


def _begin_switch(world: World, source: str = "max-b") -> str:
    with world.database.transaction() as connection:
        record = EventStore(world.database).append(
            connection,
            EventInput(
                event_type="account_switch.begun",
                aggregate_type="account_switch",
                aggregate_id="switch-1",
                payload={
                    "cell_id": "cell-builder",
                    "session_id": "sess-cell-builder",
                    "worker_generation": 1,
                    "source_alias": source,
                    "destination_alias": "max-c",
                },
            ),
        )
    return record.event_id


def _quiet_after_not_adoptable(
    world: World,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    document: dict[str, Any],
    reason: str,
) -> None:
    [row] = _rows(document)
    assert (row["outcome"], row["reason"]) == ("not_adoptable", reason)
    assert current_grant(world.database, "cell-builder").account_alias == "b"
    assert _payloads(world, ADOPTED_EVENT) == []
    assert _decisions(world) == []
    journal = _journal(world)
    # The login is the new baseline: the next pass is quiet.
    again = _pass(world, monkeypatch, capsys)
    assert [r["outcome"] for r in _rows(again)] == ["login_predates_grant"]
    assert _journal(world) == journal
    # A later real /login (the switch, if any, is over) is adopted.
    if world.database.execute(
        "SELECT 1 FROM events WHERE event_type = 'account_switch.begun'"
    ).fetchone():
        with world.database.transaction() as connection:
            EventStore(world.database).append(
                connection,
                EventInput(
                    event_type="account_switch.abandoned",
                    aggregate_type="account_switch",
                    aggregate_id="switch-1",
                    payload={},
                ),
            )
    world.login("max-b", "d")
    later = _pass(world, monkeypatch, capsys)
    assert [r["outcome"] for r in _rows(later)] == ["adopted"]


def test_a_login_change_under_an_open_account_switch_is_not_adopted(
    world: World,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _builder_on_max_b(world)
    _pass(world, monkeypatch, capsys)
    _begin_switch(world)
    world.login("max-b", "c")  # the switch rewrote the seat store

    document = _pass(world, monkeypatch, capsys)

    _quiet_after_not_adoptable(
        world, monkeypatch, capsys, document, "account_switch_open"
    )


def test_a_login_change_bound_by_an_account_switch_is_not_adopted(
    world: World,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _builder_on_max_b(world)
    _pass(world, monkeypatch, capsys)
    world.login("max-b", "c")
    with world.database.transaction() as connection:
        EventStore(world.database).append(
            connection,
            EventInput(
                event_type="account_alias.bound",
                aggregate_type="account_alias",
                aggregate_id="account_alias:seat:max-b",
                payload={
                    "kind": "seat",
                    "alias": "max-b",
                    "account_uuid_fingerprint": "f" * 16,
                    "config_dir_fingerprint": _config_dir_fingerprint(
                        world.seat_dir["max-b"]
                    ),
                    "by": "account_switch",
                },
            ),
        )

    document = _pass(world, monkeypatch, capsys)

    _quiet_after_not_adoptable(
        world, monkeypatch, capsys, document, "account_switch_login"
    )


def test_a_login_change_that_shares_a_refresh_grant_with_the_seat_is_not_adopted(
    world: World,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _builder_on_max_b(world)
    _pass(world, monkeypatch, capsys)
    world.login("max-b", "c")
    # max-b holds a copy of c's canonical refresh grant (an account switch).
    world.canonical("c", expires=world.now - timedelta(minutes=1))
    world.seat_store("max-b", refresh=world.refresh("c"))
    world.http.grants[world.refresh("c")] = AssertionError("must not refresh")

    document = _pass(world, monkeypatch, capsys)

    account = {row["alias"]: row for row in document["accounts"]}["c"]
    assert account["status_detail"] == "seat max-b"
    [row] = _rows(document)
    assert (row["outcome"], row["reason"]) == ("not_adoptable", "grant_shared")
    assert current_grant(world.database, "cell-builder").account_alias == "b"
    assert _payloads(world, ADOPTED_EVENT) == []
    assert _decisions(world) == []


def test_a_seat_with_no_granted_live_cell_is_never_adopted(
    world: World,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    world.cell("cell-builder", "max-b", project=PROJECT)  # live, no grant
    _pass(world, monkeypatch, capsys)
    world.login("max-b", "c")

    document = _pass(world, monkeypatch, capsys)

    assert _rows(document) == []
    assert _payloads(world, ADOPTED_EVENT) == []


def test_the_revert_command_keeps_the_separation_rule(
    world: World,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    world.cell("cell-builder", "max-b", project=PROJECT)
    _grant(
        world,
        role="builder",
        account_alias="b",
        separate_from=("harness", "reviewer"),
    )
    _pass(world, monkeypatch, capsys)
    world.login("max-b", "c")

    [row] = _rows(_pass(world, monkeypatch, capsys))

    assert row["revert"].endswith(
        "--account b --separate-from harness --separate-from reviewer"
    )


def test_grant_account_converts_an_adopted_seat_login_grant_to_a_token_grant(
    world: World,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from hermes_orchestrator import account_credentials

    class Enrolled(_NoCredentials):
        def exists(self, alias: str) -> bool:
            return True

    _builder_on_max_b(world)
    _pass(world, monkeypatch, capsys)
    world.login("max-b", "c")
    _pass(world, monkeypatch, capsys)
    adopted = current_grant(world.database, "cell-builder")
    assert adopted.credential_source == "seat_login"
    monkeypatch.setattr(account_credentials, "KeychainAccountCredentials", Enrolled)
    args = [
        "--repo-root",
        str(world.root),
        "--state-dir",
        str(world.state),
        "grant",
        "--project",
        PROJECT,
        "--role",
        "builder",
        "--account",
        "c",
        "--json",
    ]

    first = json.loads(invoke(args).stdout)
    assert first["ok"] is True and first.get("replay") is not True
    converted = current_grant(world.database, "cell-builder")
    assert converted.account_alias == "c"
    assert converted.credential_source is None
    assert converted.event_id != adopted.event_id
    assert json.loads(invoke(args).stdout)["replay"] is True


def _drift_tick(world: World) -> Any:
    from hermes_orchestrator.profiles import ProfileRegistry
    from hermes_orchestrator.stored_login_drift import notice_identity_changes

    database = Database.open(world.db_path)
    try:
        return notice_identity_changes(
            database, ProfileRegistry.load(world.config / "profiles.yaml")
        )
    finally:
        database.close()


def _identity_notices(world: World) -> list[dict[str, Any]]:
    return [
        row
        for row in _decisions(world)
        if row["category"] == "credential_identity_changed"
    ]


def test_the_drift_tick_raises_nothing_for_an_adopted_login(
    world: World,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _builder_on_max_b(world)
    _drift_tick(world)  # trust on first use: the baselines
    _pass(world, monkeypatch, capsys)
    world.login("max-b", "c")

    document = _pass(world, monkeypatch, capsys)
    assert [row["outcome"] for row in _rows(document)] == ["adopted"]
    journal = _journal(world)
    report = _drift_tick(world)

    assert report.raised == () and report.already_pending == ()
    assert _journal(world) == journal  # the tick had nothing to write
    assert [row["status"] for row in _identity_notices(world)] == ["pending"]
    # The explained baseline moved through the drift module's own writer.
    [baseline] = [
        payload
        for payload in _payloads(world, "stored_login.identity_recorded")
        if payload["alias"] == "max-b" and payload["reason"] == "adopted_login"
    ]
    assert baseline["adoption_event_id"]


def test_a_drift_notice_raised_first_is_resolved_by_the_adoption(
    world: World,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _builder_on_max_b(world)
    _drift_tick(world)
    _pass(world, monkeypatch, capsys)
    world.login("max-b", "c")
    raised = _drift_tick(world)  # the tick sees the change before the census
    assert len(raised.raised) == 1
    [drift_notice] = _identity_notices(world)
    assert drift_notice["status"] == "pending"

    document = _pass(world, monkeypatch, capsys)

    [row] = _rows(document)
    assert row["outcome"] == "adopted"
    notices = {n["decision_id"]: n["status"] for n in _identity_notices(world)}
    assert notices[row["decision_id"]] == "pending"
    resolved = world.database.execute(
        "SELECT status, answer, source_message FROM operator_decisions "
        "WHERE decision_id = ?",
        (drift_notice["decision_id"],),
    ).fetchone()
    assert (resolved["status"], resolved["answer"]) == ("approved", "cleared")
    assert "seat_login.adopted" in resolved["source_message"]
    assert "account_alias.bound" not in resolved["source_message"]
    [resolution] = _payloads(world, "credential_identity_change_notice.resolved")
    assert (resolution["status"], resolution["answer"]) == ("approved", "cleared")
    assert resolution["why"] == resolved["source_message"]
    assert resolution["resolved_by"] == "usage census seat login adoption"
    assert sum(status == "pending" for status in notices.values()) == 1
    assert _drift_tick(world).raised == ()


def test_the_drift_module_reads_the_event_the_adoption_writes() -> None:
    from hermes_orchestrator import stored_login_drift

    assert stored_login_drift.ADOPTED_LOGIN_EVENT == ADOPTED_EVENT


def test_an_unreadable_identity_writes_nothing_and_the_next_pass_adopts_once(
    world: World,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _builder_on_max_b(world)
    _pass(world, monkeypatch, capsys)
    world.login("max-b", "c")
    # A partial write: the e-mail the census reads is there, the account
    # uuid the drift reader compares is not.
    path = world.seat_dir["max-b"] / ".claude.json"
    document = json.loads(path.read_text())
    del document["oauthAccount"]["accountUuid"]
    path.write_text(json.dumps(document))
    journal = _journal(world)

    result = _pass(world, monkeypatch, capsys)

    [row] = _rows(result)
    assert (row["outcome"], row["reason"]) == ("not_adoptable", "identity_unreadable")
    assert _journal(world) == journal
    assert _decisions(world) == []
    assert current_grant(world.database, "cell-builder").account_alias == "b"

    world.login("max-b", "c")  # the write settles
    later = _pass(world, monkeypatch, capsys)

    assert [r["outcome"] for r in _rows(later)] == ["adopted"]
    [action] = _payloads(world, ADOPTED_EVENT)
    assert action["account_uuid_fingerprint"]
    assert [d["status"] for d in _decisions(world)] == ["pending"]


def test_a_second_login_between_the_census_read_and_adoption_is_not_mixed(
    world: World,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from hermes_orchestrator.account_switch import _identity_fingerprint

    _builder_on_max_b(world)
    _pass(world, monkeypatch, capsys)
    world.login("max-b", "c")  # what the census reads
    inner = DatabaseGrantAdoption(world.db_path)

    class LoginLandsMidPass:
        def adopt(self, document: Any, seats: Any, oauth_enrolled: Any) -> Any:
            world.login("max-b", "d")  # a second /login after the census read
            return inner.adopt(document, seats, oauth_enrolled)

    ports = _ports(world)
    ports.grant_adoption = LoginLandsMidPass()
    journal = _journal(world)

    document = _census(monkeypatch, capsys, world, ports)

    [row] = _rows(document)
    assert (row["outcome"], row["reason"]) == (
        "not_adoptable",
        "identity_changed_during_pass",
    )
    assert _journal(world) == journal
    assert _decisions(world) == []

    later = _pass(world, monkeypatch, capsys)

    [adopted] = _rows(later)
    assert (adopted["outcome"], adopted["to"]) == ("adopted", "d")
    [action] = _payloads(world, ADOPTED_EVENT)
    uuid = json.loads((world.seat_dir["max-b"] / ".claude.json").read_text())[
        "oauthAccount"
    ]["accountUuid"]
    assert action["account_uuid_fingerprint"] == _identity_fingerprint(uuid)


def test_an_old_adoption_never_explains_a_later_silent_rewrite(
    world: World,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from hermes_orchestrator.operator_decisions import OperatorDecisions

    _builder_on_max_b(world)
    _drift_tick(world)
    _pass(world, monkeypatch, capsys)
    world.login("max-b", "c")
    assert [r["outcome"] for r in _rows(_pass(world, monkeypatch, capsys))] == [
        "adopted"
    ]
    assert _drift_tick(world).raised == ()
    # A change to d the operator acknowledges ("Mine").
    world.login("max-b", "d")
    [raised] = _drift_tick(world).raised
    [notice] = [
        n
        for n in _identity_notices(world)
        if n["request_key"] == raised and n["status"] == "pending"
    ]
    OperatorDecisions(world.database).resolve(
        notice["decision_id"],
        status="approved",
        answer="mine",
        source_message="operator: that login was mine",
    )
    assert _drift_tick(world).acknowledged == ("max-b",)
    # The store is silently rewritten back to the adopted account c.
    world.login("max-b", "c")

    report = _drift_tick(world)

    assert len(report.raised) == 1
    assert report.recorded == ()


def _race_setup(
    world: World,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _builder_on_max_b(world)
    _drift_tick(world)  # the drift baselines
    _pass(world, monkeypatch, capsys)  # the adoption baselines
    world.login("max-b", "c")


def _one_pending_notice_after_the_race(world: World) -> None:
    [adopted] = _payloads(world, ADOPTED_EVENT)
    assert adopted["to_account"] == "c"
    pending = [n for n in _identity_notices(world) if n["status"] == "pending"]
    assert [n["decision_id"] for n in pending] == [adopted["decision_id"]]
    assert _drift_tick(world).raised == ()
    assert [n["status"] for n in _identity_notices(world)].count("pending") == 1


def test_race_the_tick_commits_between_the_adoption_plan_and_its_commit(
    world: World,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from hermes_orchestrator.account_switch import ClaudeJsonUsageCache

    _race_setup(world, monkeypatch, capsys)
    original = ClaudeJsonUsageCache.read_login_identity
    ticks: list[Any] = []

    def identity_then_tick(self: Any, config_dir: Path) -> Any:
        identity = original(self, config_dir)
        # The adoption has planned ADOPTED on its own connection; the
        # tick, on a second connection, sees the change first and commits.
        ticks.append(_drift_tick(world))
        return identity

    monkeypatch.setattr(ClaudeJsonUsageCache, "read_login_identity", identity_then_tick)

    document = _pass(world, monkeypatch, capsys)

    assert [row["outcome"] for row in _rows(document)] == ["adopted"]
    [tick] = ticks
    assert len(tick.raised) == 1  # the tick's notice landed first ...
    [drift] = [n for n in _identity_notices(world) if n["request_key"] in tick.raised]
    assert drift["status"] == "approved"  # ... and the adoption resolved it
    _one_pending_notice_after_the_race(world)


def test_race_the_adoption_commits_between_the_tick_plan_and_its_commit(
    world: World,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from hermes_orchestrator import stored_login_drift
    from hermes_orchestrator.seat_login_adoption import SeatLogin, adopt_seat_logins
    from tests.test_usage_census import _email

    _race_setup(world, monkeypatch, capsys)
    original = stored_login_drift._plan
    fired: list[Any] = []

    def plan_then_adopt(executor: Any, alias: str, *args: Any) -> Any:
        plan = original(executor, alias, *args)
        if alias == "max-b" and not fired:
            fired.append(plan)
            # The tick planned outside its transaction; the adoption, on
            # a second connection, commits before the tick's write.
            database = Database.open(world.db_path)
            try:
                login = SeatLogin(
                    seat="max-b",
                    config_dir=world.seat_dir["max-b"],
                    email=_email("c").upper(),
                    account_alias="c",
                    attribution="attributed",
                    cells=("cell-builder",),
                )
                fired.append(adopt_seat_logins(database, [login], lambda _a: False))
            finally:
                database.close()
        return plan

    monkeypatch.setattr(stored_login_drift, "_plan", plan_then_adopt)

    report = _drift_tick(world)

    first_plan, rows = fired
    assert first_plan.action == "raise"  # the tick would have raised ...
    assert [row["outcome"] for row in rows] == ["adopted"]
    assert report.raised == ()  # ... but re-planned inside its transaction
    monkeypatch.setattr(stored_login_drift, "_plan", original)
    _one_pending_notice_after_the_race(world)
