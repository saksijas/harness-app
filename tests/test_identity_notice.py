"""INFRA-406 S3: the passive duplicate-identity notice.

Every test runs the REAL daemon credential-maintenance tick
(``cli._daemon_credential_renewal_tick``) over ``tmp_path`` against
obviously synthetic login documents. No real config directory, no
Keychain, no credential store, no ``claude`` binary and no subprocess
is ever reached -- one test installs guards that fail if any of that is
attempted.
"""

from __future__ import annotations

import asyncio
import json
import threading
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from hermes_orchestrator.db import Database
from hermes_orchestrator.identity_notice import (
    IDENTITY_DUPLICATE_CATEGORY,
    NOTICE_RAISED_EVENT,
    NOTICE_RESOLVED_BY,
    NOTICE_RESOLVED_EVENT,
    duplicate_identities,
    notice_duplicate_identities,
)
from hermes_orchestrator.operator_decisions import (
    NON_GATING_DECISION_CATEGORIES,
    OperatorDecisions,
    issue_has_gating_pending_decision,
)
from hermes_orchestrator.profiles import ProfileRegistry, load_launch_profiles

ALIASES = ("max-a", "max-b", "max-c", "max-d")

#: Obviously fake identity strings. None of them may appear in ANY
#: event, decision column, log line or exception -- see
#: ``test_no_identity_string_ever_leaves_the_process``.
SHARED_UUID = "fake-account-uuid-shared-1111"
OTHER_UUID = "fake-account-uuid-other-2222"
THIRD_UUID = "fake-account-uuid-third-3333"
FOURTH_UUID = "fake-account-uuid-fourth-5555"
FAKE_EMAIL = "fake-person@example.invalid"
FAKE_ORG = "fake-organization-id-4444"
IDENTITY_STRINGS = (
    SHARED_UUID,
    OTHER_UUID,
    THIRD_UUID,
    FOURTH_UUID,
    FAKE_EMAIL,
    FAKE_ORG,
)


def _write_login(directory: Path, account_uuid: str | None) -> Path:
    """Write (or, with ``None``, remove) one synthetic login document."""

    directory.mkdir(parents=True, exist_ok=True)
    document = directory / ".claude.json"
    if account_uuid is None:
        document.unlink(missing_ok=True)
        return document
    document.write_text(
        json.dumps(
            {
                "hasCompletedOnboarding": True,
                "oauthAccount": {
                    "accountUuid": account_uuid,
                    "emailAddress": FAKE_EMAIL,
                    "organizationUuid": FAKE_ORG,
                },
            }
        ),
        encoding="utf-8",
    )
    return document


class _Repo:
    """A configured repo whose four aliases hold synthetic documents."""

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

    def login(self, alias: str, account_uuid: str | None) -> Path:
        """The alias's ``config/profiles.yaml`` document -- the ONE
        directory it has, and therefore its STORED login."""

        return _write_login(self.repo_root / alias, account_uuid)

    def other_directory_login(self, alias: str, account_uuid: str | None) -> Path:
        """A login document in a directory ``config/profiles.yaml`` does
        NOT register for this alias. Correction 3875c832 F1: the scan
        reads one directory per alias, so this one is never compared."""

        return _write_login(self.repo_root / "elsewhere" / alias, account_uuid)

    def identity_tick(self) -> Any:
        """The REAL notice step of the maintenance tick, on its own --
        exactly what the daemon calls."""

        from hermes_orchestrator import cli as cli_module

        return asyncio.run(
            cli_module._identity_notice_tick(
                self.database,
                self.settings(),
                force=True,
                profiles=self.launch_profiles(),
            )
        )

    def settings(self) -> Any:
        from hermes_orchestrator.config import load_settings

        return load_settings(self.repo_root, self.state_dir)

    def profiles(self) -> Any:
        return ProfileRegistry.load(self.repo_root / "config" / "profiles.yaml")

    def launch_profiles(self) -> Any:
        """What the daemon tick loads ONCE and hands to every step."""

        return load_launch_profiles(self.repo_root / "config" / "profiles.yaml")

    def stored_login(self, alias: str, account_uuid: str | None) -> Path:
        """The alias's STORED login with the layout enabled: its
        ``config/accounts.yaml`` canonical directory."""

        return _write_login(self.canonical_root / alias, account_uuid)

    def seat_login(self, alias: str, account_uuid: str | None) -> Path:
        """The alias's SEAT-PRIVATE launch document with the layout
        enabled -- the one an account switch rewrites, so it must never
        be compared."""

        directory = self.launch_profiles().layout.launch_dir(alias)
        assert directory.is_relative_to(self.repo_root / "seats")
        return _write_login(directory, account_uuid)

    def enable_seats(self) -> list[Any]:
        """Enable ``config/seats.yaml`` with stored logins in
        ``config/accounts.yaml``, and replace ONLY the seat-store re-seed
        step of the daemon tick with a recorder: the real re-seed writes
        seat-private credential stores, which no test may reach. Every
        other step of the daemon tick -- including the identity notice
        and the one ``load_launch_profiles`` it shares -- runs for real.
        Answers the list of ``profiles`` the re-seed step was handed."""

        from hermes_orchestrator import cli as cli_module

        (self.repo_root / "config" / "seats.yaml").write_text(
            "enabled: true\n"
            f"seat_root: {self.repo_root / 'seats'}\n"
            "stored_logins: accounts\n",
            encoding="utf-8",
        )
        handed: list[Any] = []

        async def recording_seed(*args: Any, **kwargs: Any) -> list[Any]:
            handed.append(kwargs.get("profiles"))
            return []

        self._monkeypatch.setattr(cli_module, "_seat_store_seed_tick", recording_seed)
        layout = self.launch_profiles().layout
        assert layout.enabled and layout.refusal is None
        return handed

    def tick(self) -> None:
        """One REAL daemon maintenance tick, interval gate re-armed."""

        from hermes_orchestrator import cli as cli_module

        self._monkeypatch.setattr(
            cli_module, "_last_identity_notice_at", None, raising=False
        )
        asyncio.run(
            cli_module._daemon_credential_renewal_tick(self.database, self.settings())
        )

    def notices(self) -> list[dict[str, Any]]:
        rows = self.database.execute(
            "SELECT * FROM operator_decisions ORDER BY rowid"
        ).fetchall()
        return [dict(row) for row in rows]

    def events(self) -> list[tuple[str, str]]:
        return [
            (str(row[0]), str(row[1]))
            for row in self.database.execute(
                "SELECT event_type, aggregate_type FROM events ORDER BY sequence"
            ).fetchall()
        ]


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[_Repo]:
    from hermes_orchestrator import cli as cli_module
    from tests.test_runtime import active_repo

    repo_root, state_dir = active_repo(tmp_path)
    # A loadable config/accounts.yaml: the daemon tick's stored-login
    # configuration diagnostic then finds nothing and journals nothing,
    # so every write in these tests is the notice's own.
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
    # INFRA-456's identity-change notice is a separate step of the same
    # tick with its own tests (tests/test_stored_login_drift.py); these
    # tests pin INFRA-416's rows and journal entries alone.
    monkeypatch.setattr(cli_module, "_stored_login_drift_tick", no_renewal)
    monkeypatch.setattr(
        cli_module, "_last_journaled_config_finding", None, raising=False
    )
    monkeypatch.setattr(
        cli_module, "_last_journaled_seats_finding", None, raising=False
    )
    database = Database.open(state_dir / "state.db")
    value = _Repo(repo_root, state_dir, database, monkeypatch)
    for alias in ALIASES:
        (repo_root / alias).mkdir(exist_ok=True)
    try:
        yield value
    finally:
        database.close()


def _dump(database: Database) -> dict[str, list[tuple[object, ...]]]:
    from tests.decision_gate_support import full_dump

    return full_dump(database)


# -- 1. nothing to say, nothing written ----------------------------------


def test_four_separate_accounts_write_nothing_across_two_ticks(
    repo: _Repo, capsys: Any
) -> None:
    """The ordinary state. Every alias is its own account, so two real
    maintenance ticks leave every row of every table exactly as it was
    and journal not one event."""

    for alias, account in zip(
        ALIASES,
        (SHARED_UUID, OTHER_UUID, THIRD_UUID, "fake-account-uuid-d-5555"),
        strict=True,
    ):
        repo.login(alias, account)
    before = _dump(repo.database)

    repo.tick()
    repo.tick()

    assert _dump(repo.database) == before
    assert repo.notices() == []
    assert repo.events() == []
    assert capsys.readouterr().err == ""


def test_an_absent_or_malformed_document_is_skipped_in_silence(
    repo: _Repo,
) -> None:
    """No document, an unreadable one, half a document: the pass still
    runs on whatever the registry names and says nothing. An
    alias with no identity is simply not compared -- three aliases
    without one are NOT a duplicate group."""

    repo.login("max-a", SHARED_UUID)
    repo.login("max-b", None)  # never logged in
    (repo.repo_root / "max-c" / ".claude.json").write_text(
        "{not json at all", encoding="utf-8"
    )
    (repo.repo_root / "max-d" / ".claude.json").write_text(
        json.dumps({"hasCompletedOnboarding": True}), encoding="utf-8"
    )
    before = _dump(repo.database)

    repo.tick()

    assert duplicate_identities(repo.profiles()) == ()
    assert _dump(repo.database) == before
    assert repo.notices() == []


# -- 1b. ONE directory per alias: nothing else is ever compared ----------


def test_only_the_registered_directory_of_each_alias_is_read(repo: _Repo) -> None:
    """Correction 3875c832 F1, as it stands on ``main``: the scan reads
    the ONE directory ``config/profiles.yaml`` registers for an alias
    and no other. Four aliases hold four distinct accounts there, while
    a second directory per alias -- the shape a historical or
    seat-private document would take -- holds one shared account. There
    is nothing to notice, because nothing but the registered directory
    is read; a notice raised off an unregistered document could name no
    command that would cure it."""

    for alias, account in zip(
        ALIASES, (SHARED_UUID, OTHER_UUID, THIRD_UUID, FOURTH_UUID), strict=True
    ):
        repo.login(alias, account)
        repo.other_directory_login(alias, SHARED_UUID)
    before = _dump(repo.database)

    assert duplicate_identities(repo.profiles()) == ()
    report = repo.identity_tick()

    assert report.raised == () and report.resolved == ()
    assert _dump(repo.database) == before
    assert repo.notices() == []
    assert repo.events() == []


def test_the_registered_directories_alone_decide_the_group(repo: _Repo) -> None:
    """The mirror. ``max-a`` and ``max-b`` share one account in their
    REGISTERED directories -> exactly one notice naming those two,
    however many unregistered documents happen to agree with each other
    (here all four name a fifth account)."""

    for alias, account in zip(
        ALIASES, (SHARED_UUID, SHARED_UUID, OTHER_UUID, THIRD_UUID), strict=True
    ):
        repo.login(alias, account)
        repo.other_directory_login(alias, FOURTH_UUID)

    repo.identity_tick()

    notices = repo.notices()
    assert len(notices) == 1
    assert notices[0]["request_key"] == f"{IDENTITY_DUPLICATE_CATEGORY}:max-a,max-b"
    assert notices[0]["status"] == "pending"


# -- 1c. seats.yaml enabled: the DAEMON tick compares STORED logins ------


def test_an_intended_switch_raises_nothing_through_the_daemon_tick(
    repo: _Repo, capsys: Any
) -> None:
    """The state an INTENDED account switch leaves with the seat layout
    enabled: seat ``max-b``'s seat-private launch document names
    ``max-d``'s account, while every STORED login stays distinct. The
    daemon's own maintenance tick compares stored logins only
    (``registry_for_stored_logins``), never the launch registry
    ``load_launch_profiles(...).registry`` answers -- so there is no
    duplicate, and nothing at all is written. The vestigial
    ``profiles.yaml`` directories all holding one historical login is
    the second trigger of the same class, and it is not read either."""

    handed = repo.enable_seats()
    for alias, account in zip(
        ALIASES, (SHARED_UUID, OTHER_UUID, THIRD_UUID, FOURTH_UUID), strict=True
    ):
        repo.stored_login(alias, account)
        repo.seat_login(alias, account)
        repo.login(alias, SHARED_UUID)
    repo.seat_login("max-b", FOURTH_UUID)
    # The launch registry really does see a duplicate: this is the
    # registry the tick must NOT read.
    assert duplicate_identities(repo.launch_profiles().registry) != ()
    before = _dump(repo.database)

    repo.tick()

    assert len(handed) == 1 and handed[0] is not None
    assert _dump(repo.database) == before
    assert repo.notices() == []
    assert repo.events() == []
    assert capsys.readouterr().err == ""


def test_two_stored_logins_on_one_account_are_one_notice_through_the_daemon_tick(
    repo: _Repo,
) -> None:
    """The mirror, through the same daemon tick with the layout enabled:
    ``max-a`` and ``max-b`` share one STORED account -> exactly one
    notice, ``credential_identity_duplicate:max-a,max-b``, however the
    seat-private launch documents disagree (here every seat is switched
    onto a distinct account) and whatever the vestigial ``profiles.yaml``
    directories hold (here all four name one account)."""

    repo.enable_seats()
    for alias, stored, seat in zip(
        ALIASES,
        (SHARED_UUID, SHARED_UUID, OTHER_UUID, THIRD_UUID),
        (FOURTH_UUID, OTHER_UUID, THIRD_UUID, SHARED_UUID),
        strict=True,
    ):
        repo.stored_login(alias, stored)
        repo.seat_login(alias, seat)
        repo.login(alias, FOURTH_UUID)
    assert duplicate_identities(repo.launch_profiles().registry) == ()

    repo.tick()
    repo.tick()

    notices = repo.notices()
    assert [row["request_key"] for row in notices] == [
        f"{IDENTITY_DUPLICATE_CATEGORY}:max-a,max-b"
    ]
    assert notices[0]["status"] == "pending"
    assert [event for event, _ in repo.events()] == [NOTICE_RAISED_EVENT]


# -- 2 & 3. one decision per distinct duplicate --------------------------


def test_two_aliases_on_one_account_raise_exactly_one_notice(
    repo: _Repo,
) -> None:
    """The incident, in miniature. Three ticks, one pending decision --
    the pending-``request_key`` unique index is the whole dedup -- and
    it names both aliases and the commands that clear it."""

    repo.login("max-a", SHARED_UUID)
    repo.login("max-b", SHARED_UUID)
    repo.login("max-c", OTHER_UUID)
    repo.login("max-d", THIRD_UUID)

    repo.tick()
    after_first = _dump(repo.database)
    repo.tick()
    repo.tick()

    notices = repo.notices()
    assert len(notices) == 1
    notice = notices[0]
    assert notice["status"] == "pending"
    assert notice["category"] == IDENTITY_DUPLICATE_CATEGORY
    assert notice["request_key"] == f"{IDENTITY_DUPLICATE_CATEGORY}:max-a,max-b"
    assert "max-a, max-b" in notice["question"]
    assert "max-c" not in notice["question"]
    # Final critique, B-1: only what changes a STORED login is named.
    assert "/login" in notice["recommendation"]
    assert "stored-login" in notice["recommendation"].lower()
    assert "deliberate" in notice["recommendation"]
    for text in (notice["question"], notice["recommendation"]):
        assert "verify-account" not in text
        assert "seat-store reseed" not in text
    # Nothing at all changed on the second and third ticks.
    assert _dump(repo.database) == after_first
    # Correction 3875c832 packet 2a: the raise journals exactly one
    # entry -- and the second and third ticks add none (above).
    assert repo.events() == [(NOTICE_RAISED_EVENT, "operator_decision")]


def test_three_aliases_on_one_account_are_one_notice_naming_all_three(
    repo: _Repo,
) -> None:
    """The operator's real incident: three aliases, one account, so
    "five subscriptions" were three. ONE decision, not three pairs."""

    for alias in ("max-a", "max-b", "max-c"):
        repo.login(alias, SHARED_UUID)
    repo.login("max-d", OTHER_UUID)

    repo.tick()

    notices = repo.notices()
    assert len(notices) == 1
    assert notices[0]["request_key"] == (
        f"{IDENTITY_DUPLICATE_CATEGORY}:max-a,max-b,max-c"
    )
    for alias in ("max-a", "max-b", "max-c"):
        assert alias in notices[0]["question"]
    assert "max-d" not in notices[0]["question"]


def test_two_separate_duplicates_are_two_notices(repo: _Repo) -> None:
    """One decision per DISTINCT duplicate, not one per tick and not one
    for all of them together."""

    repo.login("max-a", SHARED_UUID)
    repo.login("max-b", SHARED_UUID)
    repo.login("max-c", OTHER_UUID)
    repo.login("max-d", OTHER_UUID)

    repo.tick()
    repo.tick()

    keys = sorted(str(notice["request_key"]) for notice in repo.notices())
    assert keys == [
        f"{IDENTITY_DUPLICATE_CATEGORY}:max-a,max-b",
        f"{IDENTITY_DUPLICATE_CATEGORY}:max-c,max-d",
    ]


# -- 4. an agent clears it; a recurrence is a new notice ------------------


def test_a_growing_group_never_resolves_the_old_notice_as_gone(
    repo: _Repo,
) -> None:
    """Final critique, B-2: {a, b} -> {a, b, c} used to resolve the
    {a, b} notice with "no longer name one account" while a and b still
    shared. It now stays pending beside the new group's notice, and both
    resolve -- truthfully -- once the aliases really hold separate
    logins."""

    repo.login("max-a", SHARED_UUID)
    repo.login("max-b", SHARED_UUID)
    repo.login("max-c", OTHER_UUID)
    repo.tick()
    repo.login("max-c", SHARED_UUID)
    repo.tick()

    grown = {notice["request_key"]: notice["status"] for notice in repo.notices()}
    assert grown == {
        f"{IDENTITY_DUPLICATE_CATEGORY}:max-a,max-b": "pending",
        f"{IDENTITY_DUPLICATE_CATEGORY}:max-a,max-b,max-c": "pending",
    }
    # Two raises, two journal entries, no resolution yet.
    assert repo.events() == [(NOTICE_RAISED_EVENT, "operator_decision")] * 2

    repo.login("max-b", OTHER_UUID)
    repo.login("max-c", THIRD_UUID)
    repo.tick()

    assert [notice["answer"] for notice in repo.notices()] == ["cleared", "cleared"]
    assert repo.events() == [
        (NOTICE_RAISED_EVENT, "operator_decision"),
        (NOTICE_RAISED_EVENT, "operator_decision"),
        (NOTICE_RESOLVED_EVENT, "operator_decision"),
        (NOTICE_RESOLVED_EVENT, "operator_decision"),
    ]


def test_clearing_the_duplicate_resolves_the_notice_and_a_recurrence_raises_a_new_one(
    repo: _Repo,
) -> None:
    """The clearing route is a native ``/login`` in the alias's
    stored-login directory, which leaves that alias's document naming
    another account. The next tick
    then finds no duplicate and resolves the pending decision the same
    way ``coordinator_actions`` resolves an action whose blocker was
    cured -- pending-only compare-and-swap, no wake, no new mechanism.
    A later recurrence is a NEW decision, not a resurrected one."""

    repo.login("max-a", SHARED_UUID)
    repo.login("max-b", SHARED_UUID)
    repo.tick()
    raised = repo.notices()[0]

    # What an operator/agent command leaves behind: max-b's document
    # now names its own account.
    repo.login("max-b", OTHER_UUID)
    repo.tick()

    cleared = repo.notices()
    assert len(cleared) == 1
    assert cleared[0]["decision_id"] == raised["decision_id"]
    assert cleared[0]["status"] == "approved"
    assert cleared[0]["answer"] == "cleared"
    assert cleared[0]["applied_at"] is not None
    # Resolved rows leave the partial unique index free, so the same
    # duplicate happening again raises a fresh decision.
    repo.login("max-b", SHARED_UUID)
    repo.tick()

    notices = repo.notices()
    assert len(notices) == 2
    assert notices[1]["status"] == "pending"
    assert notices[1]["decision_id"] != raised["decision_id"]
    assert notices[1]["request_key"] == raised["request_key"]


def test_an_operators_own_answer_is_never_re_raised(repo: _Repo) -> None:
    """Correction 3875c832 packet 1: the operator answers "yes,
    deliberate" while the aliases keep sharing -- a PERMITTED
    configuration, and today's live one (four aliases, one stored
    login). This test used to assert the opposite of its own name
    (statuses ``['approved', 'pending']``): the resolved row left the
    pending index free, so EVERY following tick filed another decision
    for the same answered condition, forever.

    Now exactly ONE row survives N ticks: the key's newest resolved row
    carries an operator answer other than ``cleared``, so the question
    has been answered and is never asked again. The answered row itself
    is never mutated, and no further journal entry is appended.
    """

    repo.login("max-a", SHARED_UUID)
    repo.login("max-b", SHARED_UUID)
    repo.tick()
    answered = repo.notices()[0]
    OperatorDecisions(repo.database).resolve(
        str(answered["decision_id"]),
        status="approved",
        answer="deliberate",
        source_message="operator: these two lanes share one subscription",
    )
    settled = _dump(repo.database)

    for _ in range(5):
        repo.tick()

    notices = repo.notices()
    assert len(notices) == 1
    assert notices[0]["decision_id"] == answered["decision_id"]
    assert notices[0]["status"] == "approved"
    assert notices[0]["answer"] == "deliberate"
    # Five more ticks wrote nothing at all: no row, no journal entry.
    assert _dump(repo.database) == settled
    assert repo.events() == [(NOTICE_RAISED_EVENT, "operator_decision")]


def test_raising_a_notice_journals_exactly_one_entry(repo: _Repo) -> None:
    """Correction 3875c832 packet 2a (acceptance 1, "one journal entry
    and one pending decision naming both"): the raise used to call
    ``OperatorDecisions.raise_request`` directly and journal NOTHING, so
    a notice existed with no entry behind it. It now goes through
    ``raise_request_in`` and appends one ``operator_decision.raised``
    entry -- ``decision_inbox.raised_event``, the same shape every other
    raised decision gets -- in the SAME transaction as the row."""

    repo.login("max-a", SHARED_UUID)
    repo.login("max-b", SHARED_UUID)

    repo.tick()

    pending = [notice for notice in repo.notices() if notice["status"] == "pending"]
    assert len(pending) == 1
    events = [
        dict(event)
        for event in repo.database.execute(
            "SELECT * FROM events ORDER BY sequence"
        ).fetchall()
    ]
    assert [event["event_type"] for event in events] == [NOTICE_RAISED_EVENT]
    assert events[0]["aggregate_type"] == "operator_decision"
    assert events[0]["aggregate_id"] == pending[0]["decision_id"]
    assert events[0]["correlation_id"] == pending[0]["request_key"]
    payload = json.loads(str(events[0]["payload_json"]))
    assert payload["category"] == IDENTITY_DUPLICATE_CATEGORY
    assert payload["issue_id"] == pending[0]["issue_id"]
    # Coordinates only: no identity, no fingerprint, no alias list.
    assert not any(
        identity in json.dumps(payload) for identity in IDENTITY_STRINGS
    )


def test_a_group_that_changes_leaves_exactly_one_pending_notice(
    repo: _Repo,
) -> None:
    """Correction 3875c832 packet 2c: {a, b} -> {a, b, c} -> c leaves.

    The old guard kept a pending key while ANY TWO of its aliases still
    shared, so the {a, b, c} notice stayed pending forever beside
    {a, b} -- two pending decisions for ONE condition, the second one
    still naming max-c. A pending key now survives only while its
    aliases are a SUBSET of a current group; {a, b, c} is not, so it
    resolves, truthfully, as the condition it named is over."""

    repo.login("max-a", SHARED_UUID)
    repo.login("max-b", SHARED_UUID)
    repo.tick()
    repo.login("max-c", SHARED_UUID)
    repo.tick()
    grown = sorted(
        str(notice["request_key"])
        for notice in repo.notices()
        if notice["status"] == "pending"
    )
    assert grown == [
        f"{IDENTITY_DUPLICATE_CATEGORY}:max-a,max-b",
        f"{IDENTITY_DUPLICATE_CATEGORY}:max-a,max-b,max-c",
    ]

    repo.login("max-c", OTHER_UUID)
    repo.tick()

    notices = {
        str(notice["request_key"]): (notice["status"], notice["answer"])
        for notice in repo.notices()
    }
    assert notices == {
        f"{IDENTITY_DUPLICATE_CATEGORY}:max-a,max-b": ("pending", None),
        f"{IDENTITY_DUPLICATE_CATEGORY}:max-a,max-b,max-c": ("approved", "cleared"),
    }
    # A further tick is a no-op: one pending notice for the one
    # condition that is still true.
    before = _dump(repo.database)
    repo.tick()
    assert _dump(repo.database) == before


def test_the_tick_marks_its_own_resolution_as_the_daemons(repo: _Repo) -> None:
    """An automatic resolution must be distinguishable from an
    operator's answer. The compare-and-swap can only ever record the
    ``operator`` actor, so the tick marks itself the way
    ``coordinator_actions.resolve_cured_merger_actions_in`` does: the
    fixed ``cleared`` answer plus ONE resolved event carrying
    ``resolved_by`` -- and no identity of any kind."""

    repo.login("max-a", SHARED_UUID)
    repo.login("max-b", SHARED_UUID)
    repo.tick()
    repo.login("max-b", OTHER_UUID)
    repo.tick()

    row = repo.notices()[0]
    assert row["status"] == "approved"
    assert row["answer"] == "cleared"
    events = [
        dict(event)
        for event in repo.database.execute(
            "SELECT * FROM events ORDER BY sequence"
        ).fetchall()
    ]
    assert [event["event_type"] for event in events] == [
        NOTICE_RAISED_EVENT,
        NOTICE_RESOLVED_EVENT,
    ]
    assert events[1]["aggregate_type"] == "operator_decision"
    assert events[1]["aggregate_id"] == row["decision_id"]
    assert events[1]["correlation_id"] == row["request_key"]
    payload = json.loads(str(events[1]["payload_json"]))
    assert payload["resolved_by"] == NOTICE_RESOLVED_BY
    assert payload["answer"] == "cleared"


def test_an_operators_own_answer_journals_no_resolved_event(repo: _Repo) -> None:
    """The marker is the TICK's alone: an operator answering in the
    inbox leaves no ``resolved_by`` anywhere. The only entry is the
    raise's own."""

    repo.login("max-a", SHARED_UUID)
    repo.login("max-b", SHARED_UUID)
    repo.tick()
    OperatorDecisions(repo.database).resolve(
        str(repo.notices()[0]["decision_id"]),
        status="approved",
        answer="deliberate",
        source_message="operator: these two lanes share one subscription",
    )

    assert repo.events() == [(NOTICE_RAISED_EVENT, "operator_decision")]


def test_an_unreadable_document_is_no_news_and_never_a_cure(repo: _Repo) -> None:
    """A transient read failure (the native client rewriting
    ``.claude.json`` in place, a re-seed, an EACCES) must never look
    like a cure: resolution needs POSITIVE evidence that every alias
    the notice names was read and no longer shares an identity.
    Otherwise the notice flaps resolved/re-raised, one new durable row
    per flap."""

    repo.login("max-a", SHARED_UUID)
    document = repo.login("max-b", SHARED_UUID)
    repo.tick()
    raised = repo.notices()[0]
    original = document.read_text(encoding="utf-8")

    # Truncated mid-write.
    document.write_text('{"oauthAccount": {"accou', encoding="utf-8")
    repo.tick()
    repo.tick()
    assert [(row["decision_id"], row["status"]) for row in repo.notices()] == [
        (raised["decision_id"], "pending")
    ]

    # Unreadable, where the platform honours the mode.
    document.write_text(original, encoding="utf-8")
    document.chmod(0o000)
    try:
        document.read_text(encoding="utf-8")
    except OSError:
        repo.tick()
        assert [(row["decision_id"], row["status"]) for row in repo.notices()] == [
            (raised["decision_id"], "pending")
        ]
    document.chmod(0o600)

    # Restored IDENTICAL: still the same single pending row.
    assert document.read_text(encoding="utf-8") == original
    repo.tick()
    assert [(row["decision_id"], row["status"]) for row in repo.notices()] == [
        (raised["decision_id"], "pending")
    ]

    # Genuinely cured: resolved, exactly once.
    repo.login("max-b", OTHER_UUID)
    repo.tick()
    repo.tick()
    notices = repo.notices()
    assert len(notices) == 1
    assert notices[0]["status"] == "approved"
    assert notices[0]["answer"] == "cleared"


# -- 5. two concurrent ticks ---------------------------------------------


def test_two_concurrent_ticks_on_two_connections_raise_one_row(
    repo: _Repo,
) -> None:
    """The partial unique index on pending ``request_key`` is the whole
    concurrency story: the loser's insert fails and
    ``raise_request`` returns the winner's row."""

    repo.login("max-a", SHARED_UUID)
    repo.login("max-b", SHARED_UUID)
    profiles = repo.profiles()
    start = threading.Barrier(2)
    errors: list[BaseException] = []

    def run() -> None:
        connection = Database.open(repo.state_dir / "state.db")
        try:
            start.wait(timeout=10)
            notice_duplicate_identities(connection, profiles)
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
    assert len(repo.notices()) == 1


# -- the INFRA-402 non-gating seams --------------------------------------


def test_the_category_is_registered_non_gating(repo: _Repo) -> None:
    assert IDENTITY_DUPLICATE_CATEGORY in NON_GATING_DECISION_CATEGORIES

    repo.login("max-a", SHARED_UUID)
    repo.login("max-b", SHARED_UUID)
    repo.tick()
    notice = repo.notices()[0]

    assert (
        issue_has_gating_pending_decision(repo.database, str(notice["issue_id"]))
        is False
    )


@pytest.mark.asyncio
async def test_a_pending_notice_never_holds_dispatch(tmp_path: Path) -> None:
    """Through the REAL ``ProjectCellService.dispatch``, the seam
    INFRA-402's own tests use: with this notice pending, dispatch
    proceeds and writes exactly what it writes with no decision."""

    from hermes_orchestrator.profiles import ProfileRegistry
    from tests.test_cells import _infra_402_dispatch_run

    path = tmp_path / "profiles.yaml"
    path.write_text(
        "profiles:\n"
        + "".join(
            f"  - {{alias: {alias}, config_dir: {tmp_path / alias}}}\n"
            for alias in ALIASES
        ),
        encoding="utf-8",
    )
    registry = ProfileRegistry.load(path)

    baseline = await _infra_402_dispatch_run(
        tmp_path / "a", registry, category="absent"
    )
    informed = await _infra_402_dispatch_run(
        tmp_path / "b", registry, category=IDENTITY_DUPLICATE_CATEGORY
    )

    assert baseline[0][0] == "working"
    assert "awaiting_operator_decision" not in informed[0]
    assert informed[0] == baseline[0]
    assert informed[1] == baseline[1] == 1
    assert informed[2] == baseline[2]
    assert informed[3] == baseline[3]


@pytest.mark.parametrize("command", ["submit", "ready"])
def test_a_pending_notice_never_holds_candidate_publication(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, command: str
) -> None:
    """The other INFRA-402 seam, through the real CLI: both candidate
    publication entry points publish with this notice pending."""

    from tests.test_cli import _infra_402_publication_run

    baseline = _infra_402_publication_run(
        tmp_path / "a", monkeypatch, command=command, category="absent"
    )
    informed = _infra_402_publication_run(
        tmp_path / "b",
        monkeypatch,
        command=command,
        category=IDENTITY_DUPLICATE_CATEGORY,
    )

    assert baseline["exit_codes"] == [0, 0], baseline["stderr"]
    assert informed["exit_codes"] == [0, 0], informed["stderr"]
    assert all(
        "awaiting operator decision" not in text
        for text in informed["stderr"]  # type: ignore[union-attr]
    )
    for key in ("payloads", "deliveries", "manifests", "shape"):
        assert informed[key] == baseline[key], key


# -- 6. no identity string ever leaves the process -----------------------


def test_no_identity_string_ever_leaves_the_process(repo: _Repo, capsys: Any) -> None:
    """Scanner. Every decision column, every event payload, every log
    line and every exception text is searched for the fixture's fake
    email, account uuid and organization id."""

    for alias in ("max-a", "max-b", "max-c"):
        repo.login(alias, SHARED_UUID)
    repo.login("max-d", OTHER_UUID)

    repo.tick()
    repo.login("max-c", THIRD_UUID)
    repo.tick()

    haystack: list[str] = []
    for table in ("operator_decisions", "events"):
        for row in repo.database.execute(f'SELECT * FROM "{table}"').fetchall():
            haystack.extend(str(value) for value in tuple(row))
    captured = capsys.readouterr()
    haystack.extend((captured.out, captured.err))
    try:
        raise RuntimeError(str(repo.notices()))
    except RuntimeError as error:  # the exception text of our own data
        haystack.append(repr(error))
    blob = "\n".join(haystack)

    assert repo.notices()  # the scan had something to scan
    for secret in IDENTITY_STRINGS:
        assert secret not in blob
    # Nor the fingerprint: it is a grouping key inside one function and
    # earns nothing durable, so it reaches no column and no event.
    from hermes_orchestrator.account_switch import _identity_fingerprint

    for secret in IDENTITY_STRINGS:
        assert _identity_fingerprint(secret) not in blob


# -- 7. passive: no subprocess, no credential store ----------------------


def test_the_notice_is_passive(repo: _Repo, monkeypatch: pytest.MonkeyPatch) -> None:
    """A guard on every way out of the process: any subprocess, any
    credential-store read/write and any Keychain use fails the test.
    The notice reads login DOCUMENTS and nothing else."""

    import os
    import pty
    import subprocess

    from hermes_orchestrator import account_switch, keychain
    from hermes_orchestrator import cli as cli_module

    repo.login("max-a", SHARED_UUID)
    repo.login("max-b", SHARED_UUID)
    settings = repo.settings()
    profiles = repo.launch_profiles()

    def forbidden(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("the duplicate-identity notice must stay passive")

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
        (keychain.Keychain, "read"),
    ):
        monkeypatch.setattr(module, name, forbidden)
    # Every remaining way to start a process: os.exec*/os.spawn*.
    for name in dir(os):
        if name.startswith(("exec", "spawn", "posix_spawn")):
            monkeypatch.setattr(os, name, forbidden)

    asyncio.run(
        cli_module._identity_notice_tick(
            repo.database, settings, force=True, profiles=profiles
        )
    )

    assert len(repo.notices()) == 1


def test_the_tick_is_interval_limited(repo: _Repo) -> None:
    """``IDENTITY_NOTICE_INTERVAL_SECONDS``: a second call inside the
    interval does nothing at all."""

    from hermes_orchestrator import cli as cli_module

    repo.login("max-a", SHARED_UUID)
    repo.login("max-b", SHARED_UUID)
    settings = repo.settings()

    first = asyncio.run(
        cli_module._identity_notice_tick(repo.database, settings, force=True)
    )
    second = asyncio.run(cli_module._identity_notice_tick(repo.database, settings))

    assert len(first.raised) == 1
    assert second.raised == () and second.resolved == ()
    assert len(repo.notices()) == 1


# -- the inbox route an operator answers it through ----------------------


def test_the_operator_can_answer_the_notice_in_the_inbox(repo: _Repo) -> None:
    """The notice belongs to no lane: its cell/session name the
    maintenance tick, not a live turn. Resolving it through the REAL
    ``DecisionInbox`` therefore records the answer and wakes nothing
    (the INFRA-339 Merger precedent), and a later ``reconcile`` sweep
    over the resolved rows -- including one the tick resolved by itself
    -- rebuilds no wake and raises nothing."""

    from tests.test_decision_inbox import build_inbox

    repo.login("max-a", SHARED_UUID)
    repo.login("max-b", SHARED_UUID)
    repo.tick()
    inbox = build_inbox(repo.database)
    pending = inbox.next()
    assert pending is not None

    result = inbox.resolve(
        pending.decision_id,
        status="approved",
        answer="deliberate",
        source_message="operator: these two lanes share one subscription",
    )

    assert result.wake_id is None and result.woke is False
    assert inbox.count() == 0
    # And one the TICK resolved by itself, swept by reconcile.
    repo.login("max-b", SHARED_UUID)
    repo.tick()
    repo.login("max-b", OTHER_UUID)
    repo.tick()
    assert inbox.reconcile() == 0
    assert repo.database.scalar("SELECT COUNT(*) FROM lead_terminal_wakes") == 0


def test_the_notice_is_listed_and_answered_without_a_project_filter(
    repo: _Repo,
) -> None:
    """The route an operator actually types (docs:
    ``docs/infra-416-candidate-notes.md``). The notice belongs
    to no configured project -- its project key is the constant
    ``credential-stores`` inbox coordinate -- so the UNFILTERED
    ``pending_operator_decisions`` lists it and ``apply_operator_decision``
    answers it, while a per-project listing steps over it."""

    from tests.test_cli import base_arguments, invoke

    repo.login("max-a", SHARED_UUID)
    repo.login("max-b", SHARED_UUID)
    repo.tick()
    arguments = base_arguments((repo.repo_root, repo.state_dir))

    def command(payload: dict[str, Any]) -> dict[str, Any]:
        result = invoke([*arguments, "hermes-command", "--json", json.dumps(payload)])
        assert result.exit_code == 0, result.stderr
        return dict(json.loads(result.stdout)["state"])

    listed = command({"intent": "pending_operator_decisions"})
    assert [item["category"] for item in listed["decisions"]] == [
        IDENTITY_DUPLICATE_CATEGORY
    ]
    decision_id = str(listed["decisions"][0]["decision_id"])
    scoped = command(
        {"intent": "pending_operator_decisions", "project_key": "demo"}
    )
    assert scoped["decisions"] == []

    answered = command(
        {
            "intent": "apply_operator_decision",
            "decision_id": decision_id,
            "status": "approved",
            "answer": "deliberate",
            "source_message": "operator: these two lanes share one subscription",
        }
    )

    assert answered["status"] == "approved"
    assert answered["woke"] is False and answered["wake_id"] is None
    assert command({"intent": "pending_operator_decisions"})["decisions"] == []
    row = repo.notices()[0]
    assert row["answer"] == "deliberate"
