from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from hermes_orchestrator.cli import _parser, main
from hermes_orchestrator.codex_merger import AdmissionProof
from hermes_orchestrator.db import Database
from hermes_orchestrator.duo_check import (
    ProbeResult,
    candidate_handoff_checks,
    check_duo,
    probe_merger_task,
    seat_not_bound_remedy,
)
from hermes_orchestrator.events import EventStore
from hermes_orchestrator.reviewer_seats import ReviewerSeatRegistry
from tests.test_reviewer_seat_flip import PROJECT as SEAT_PROJECT
from tests.test_reviewer_seat_flip import (
    REVIEWER_PROFILE,
    REVIEWER_SESSION_2,
    SEAT_CELL,
    _cli,
    _json,
    _register,
    _seat,
)
from tests.test_reviewer_seat_flip import flow as _seat_flow_fixture
from tests.test_reviewer_seat_flip import repo as _seat_repo_fixture
from tests.test_reviewer_seat_flip import settings as _seat_settings_fixture

#: Correction c4d82b8f: the seat-remedy tests below drive the REAL
#: ``reviewer-seat`` CLI, so they need that module's repo/state fixtures.
#: pytest resolves a fixture by its module-level name, so they are
#: rebound here rather than redefined. Only fixtures and helpers are
#: imported -- never a ``test_*`` name, which would re-collect the host
#: module's tests.
flow = _seat_flow_fixture
repo = _seat_repo_fixture
settings = _seat_settings_fixture

PROJECT = "demo"
ISSUE = "ENG-9"
CANDIDATE = "a" * 40
SESSION = "11111111-2222-4333-8444-555555555555"
THREAD = "thread-sol"
STAMP = datetime(2026, 9, 14, tzinfo=UTC).isoformat()


def test_duo_check_parser_requires_full_sha_and_bounded_timeout() -> None:
    args = _parser().parse_args(
        [
            "duo-check",
            "--project",
            PROJECT,
            "--issue",
            ISSUE,
            "--candidate",
            CANDIDATE,
            "--require",
            "reviewer-admitted",
            "--timeout",
            "3",
            "--json",
        ]
    )
    assert (args.command, args.project, args.issue_id, args.candidate) == (
        "duo-check",
        PROJECT,
        ISSUE,
        CANDIDATE,
    )
    assert args.required_stage == "reviewer-admitted"
    assert args.timeout == 3.0
    assert args.json

    for invalid in (
        ["--candidate", "abc"],
        ["--timeout", "0"],
        ["--timeout", "31"],
    ):
        with pytest.raises(SystemExit) as refused:
            _parser().parse_args(["duo-check", "--project", PROJECT, *invalid])
        assert refused.value.code == 2


def test_duo_check_cli_needs_no_repository_configuration(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    import hermes_orchestrator.duo_check as duo_check_module

    state_dir = tmp_path / "state"
    database = Database.open(state_dir / "state.db")
    try:
        seed_identities(database)
    finally:
        database.close()
    monkeypatch.setattr(
        duo_check_module,
        "probe_builder_socket",
        lambda _path, project, timeout: passing_builder(project, timeout),
    )
    monkeypatch.setattr(duo_check_module, "probe_merger_task", passing_merger)

    exit_code = main(
        [
            "--repo-root",
            str(tmp_path / "not-a-repository"),
            "--state-dir",
            str(state_dir),
            "duo-check",
            "--project",
            PROJECT,
            "--timeout",
            "3",
            "--json",
        ]
    )

    assert exit_code == 0
    assert json.loads(capsys.readouterr().out)["green"] is True


def seed_identities(database: Database) -> None:
    package = '{"binding":{"runtime":"claude","model":"fable","provider":"anthropic"}}'
    merger_package = (
        '{"binding":{"runtime":"codex","model":"gpt-5.6-sol","provider":"openai"}}'
    )
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO role_package_snapshots(content_hash, package_id, role, "
            "canonical_json, created_at) VALUES ('fable-hash', 'fable-package', "
            "'implementer', ?, ?), ('sol-hash', 'sol-package', 'merger', ?, ?)",
            (package, STAMP, merger_package, STAMP),
        )
        connection.execute(
            "INSERT INTO project_cells(cell_id, project_key, state, profile_alias, "
            "session_id, created_at, updated_at, lane_role) VALUES "
            "('cell-fable', ?, 'active', 'max-d', ?, ?, ?, 'development')",
            (PROJECT, SESSION, STAMP, STAMP),
        )
        connection.execute(
            "INSERT INTO worker_bindings(binding_id, cell_id, generation, "
            "session_id, profile_alias, cmux_surface_uuid, state, bound_at) VALUES "
            "('worker-fable', 'cell-fable', 2, ?, 'max-d', 'surface-fable', "
            "'active', ?)",
            (SESSION, STAMP),
        )
        connection.execute(
            "INSERT INTO cmux_surface_bindings(binding_id, role, project_key, "
            "cell_id, session_id, profile_alias, workspace_uuid, surface_uuid, "
            "generation, state, created_at, updated_at, lane_role) VALUES "
            "('surface-binding', 'lead', ?, 'cell-fable', ?, 'max-d', "
            "'workspace-fable', 'surface-fable', 2, 'active', ?, ?, 'development')",
            (PROJECT, SESSION, STAMP, STAMP),
        )
        connection.execute(
            "INSERT INTO seat_package_bindings(seat_id, generation, content_hash, "
            "bound_at) VALUES ('cell-fable', 2, 'fable-hash', ?), "
            "(?, 1, 'sol-hash', ?)",
            (STAMP, THREAD, STAMP),
        )
        connection.execute(
            "INSERT INTO reviewer_channels(project_key, thread_id, generation, "
            "state, integration_branch, created_at, updated_at, model, provider, "
            "model_verified_at, contract_version) VALUES "
            "(?, ?, 1, 'ready', 'main', ?, ?, 'gpt-5.6-sol', 'openai', ?, 'fif-1')",
            (PROJECT, THREAD, STAMP, STAMP, STAMP),
        )


def seed_handoff(
    database: Database, *, reviewed: bool = False, state: str = "delivered"
) -> None:
    event = "event-ready"
    proof = AdmissionProof(
        kind="turn_item",
        project_key=PROJECT,
        event_id=event,
        issue_id=ISSUE,
        candidate_sha=CANDIDATE,
        thread_id=THREAD,
        generation=1,
        input_digest="input-digest",
        dispatch_key="dispatch-key",
        dispatched_at=STAMP,
        observed_at=STAMP,
        turn_id="turn-1",
        item_id="item-1",
        admitted_at=STAMP,
    ).as_json()
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO candidate_provenance(project_key, issue_id, candidate_sha, "
            "event_id, implementer_seat_id, implementer_generation, "
            "implementer_package_hash, merger_thread_id, merger_generation, "
            "merger_package_hash, software_revision, policy_hash, capture_state, "
            "captured_at) VALUES (?, ?, ?, ?, 'cell-fable', 2, 'fable-hash', ?, "
            "1, 'sol-hash', 'rev', 'policy', 'captured', ?)",
            (PROJECT, ISSUE, CANDIDATE, event, THREAD, STAMP),
        )
        connection.execute(
            "INSERT INTO wake_deliveries(project_key, event_id, status, issue_id, "
            "candidate_sha, base_sha, branch, manifest_path, manifest_digest, "
            "manifest_device, manifest_inode, manifest_size, manifest_mtime_ns, "
            "manifest_mode, state, thread_id, generation, attempts, created_at, "
            "updated_at, dispatch_key, dispatch_thread_id, dispatch_generation, "
            "dispatched_at, input_digest, admission_kind, admission_proof_json, "
            "admitted_at) VALUES (?, ?, 'fable_ready', ?, ?, ?, 'feature/demo', "
            "'/tmp/manifest', 'digest', 1, 2, 3, 4, 384, ?, ?, 1, 1, "
            "?, ?, 'dispatch-key', ?, 1, ?, 'input-digest', 'turn_item', ?, ?)",
            (
                PROJECT,
                event,
                ISSUE,
                CANDIDATE,
                "b" * 40,
                state,
                THREAD,
                STAMP,
                STAMP,
                THREAD,
                STAMP,
                proof,
                STAMP,
            ),
        )
        if reviewed:
            connection.execute(
                "INSERT INTO reviews(review_id, project_key, issue_id, event_id, "
                "repository, branch, pr_number, reviewed_sha, state, created_at, "
                "updated_at) VALUES ('review-1', ?, ?, ?, 'owner/repo', "
                "'feature/demo', 7, ?, 'approved', ?, ?)",
                (PROJECT, ISSUE, event, CANDIDATE, STAMP, STAMP),
            )


async def passing_builder(project: str, timeout: float) -> ProbeResult:
    assert project == PROJECT
    assert timeout == 3.0
    return ProbeResult(
        True,
        "builder ok",
        {"cell_id": "cell-fable", "session_id": SESSION, "generation": 2},
    )


async def passing_merger(
    thread: str, generation: int, model: str, provider: str, timeout: float
) -> ProbeResult:
    assert (thread, generation, model, provider, timeout) == (
        THREAD,
        1,
        "gpt-5.6-sol",
        "openai",
        3.0,
    )
    return ProbeResult(True, "merger ok", {"thread_id": THREAD, "generation": 1})


@pytest.mark.asyncio
async def test_exact_admitted_handoff_and_endpoint_probes_pass(
    tmp_path: Path,
) -> None:
    database = Database.open(tmp_path / "state.db")
    try:
        seed_identities(database)
        seed_handoff(database)
        report = await check_duo(
            database,
            state_dir=tmp_path,
            project_key=PROJECT,
            issue_id=ISSUE,
            candidate_sha=CANDIDATE,
            required_stage="reviewer-admitted",
            timeout=3.0,
            builder_probe=passing_builder,
            merger_probe=passing_merger,
        )
    finally:
        database.close()

    assert report.green
    assert [check.status for check in report.checks] == [
        "PASS",
        "PASS",
        "PASS",
        "PASS",
        "PASS",
        "FAIL",
    ]
    assert report.checks[-1].required is False


def test_candidate_postcondition_accepts_proven_delivered_state(tmp_path: Path) -> None:
    database = Database.open(tmp_path / "state.db")
    try:
        seed_identities(database)
        seed_handoff(database, state="delivered")
        submitted, admitted = candidate_handoff_checks(
            database,
            project_key=PROJECT,
            issue_id=ISSUE,
            candidate_sha=CANDIDATE,
        )
    finally:
        database.close()

    assert submitted.status == "PASS"
    assert admitted.status == "PASS"


@pytest.mark.asyncio
async def test_missing_exact_candidate_is_named_and_blocks_admission(
    tmp_path: Path,
) -> None:
    database = Database.open(tmp_path / "state.db")
    try:
        seed_identities(database)
        report = await check_duo(
            database,
            state_dir=tmp_path,
            project_key=PROJECT,
            issue_id=ISSUE,
            candidate_sha=CANDIDATE,
            required_stage="reviewer-admitted",
            timeout=3.0,
            builder_probe=passing_builder,
            merger_probe=passing_merger,
        )
    finally:
        database.close()

    assert not report.green
    by_name = {check.name: check for check in report.checks}
    assert by_name["candidate_submitted"].status == "FAIL"
    assert "candidate_not_submitted" in by_name["candidate_submitted"].detail
    assert by_name["reviewer_admitted"].status == "BLOCKED"


class FakeRpc:
    def __init__(self, result: dict[str, Any]) -> None:
        self.result = result
        self.started = False
        self.closed = False
        self.calls: list[tuple[str, dict[str, Any] | None, float]] = []

    async def start(self) -> None:
        self.started = True

    async def request(
        self, method: str, params: dict[str, Any] | None, timeout: float
    ) -> dict[str, Any]:
        self.calls.append((method, params, timeout))
        return self.result

    async def close(self) -> None:
        self.closed = True


@pytest.mark.asyncio
async def test_merger_probe_reads_exact_task_identity_and_closes() -> None:
    rpc = FakeRpc(
        {
            "thread": {
                "id": THREAD,
                "model": "gpt-5.6-sol",
                "modelProvider": "openai",
                "status": {"type": "idle"},
            }
        }
    )
    result = await probe_merger_task(
        THREAD,
        1,
        "gpt-5.6-sol",
        "openai",
        3.0,
        rpc_factory=lambda: rpc,
    )

    assert result.ok
    assert rpc.started and rpc.closed
    assert rpc.calls == [("thread/read", {"threadId": THREAD}, 3.0)]


@pytest.mark.asyncio
async def test_merger_probe_reports_observed_identity_mismatch() -> None:
    rpc = FakeRpc(
        {
            "thread": {
                "id": THREAD,
                "model": "gpt-6-astra",
                "modelProvider": "openai",
                "status": {"type": "idle"},
            }
        }
    )
    result = await probe_merger_task(
        THREAD,
        1,
        "gpt-5.6-sol",
        "openai",
        3.0,
        rpc_factory=lambda: rpc,
    )

    assert not result.ok
    assert "gpt-6-astra" in result.detail
    assert result.evidence == {
        "thread_id": THREAD,
        "generation": 1,
        "model": "gpt-6-astra",
        "provider": "openai",
    }
    assert rpc.closed


@pytest.mark.asyncio
async def test_malformed_admission_proof_cannot_make_handoff_green(
    tmp_path: Path,
) -> None:
    database = Database.open(tmp_path / "state.db")
    try:
        seed_identities(database)
        seed_handoff(database)
        with database.transaction() as connection:
            connection.execute(
                "UPDATE wake_deliveries SET admission_proof_json = '{}' "
                "WHERE project_key = ? AND event_id = 'event-ready'",
                (PROJECT,),
            )
        report = await check_duo(
            database,
            state_dir=tmp_path,
            project_key=PROJECT,
            issue_id=ISSUE,
            candidate_sha=CANDIDATE,
            required_stage="reviewer-admitted",
            timeout=3.0,
            builder_probe=passing_builder,
            merger_probe=passing_merger,
        )
    finally:
        database.close()

    assert not report.green
    admitted = next(
        check for check in report.checks if check.name == "reviewer_admitted"
    )
    assert admitted.status == "FAIL"


def test_skewed_dispatch_receipt_cannot_make_handoff_green(tmp_path: Path) -> None:
    database = Database.open(tmp_path / "state.db")
    try:
        seed_identities(database)
        seed_handoff(database)
        with database.transaction() as connection:
            connection.execute(
                "UPDATE wake_deliveries SET dispatch_key = 'another-dispatch' "
                "WHERE project_key = ? AND event_id = 'event-ready'",
                (PROJECT,),
            )
        _, admitted = candidate_handoff_checks(
            database,
            project_key=PROJECT,
            issue_id=ISSUE,
            candidate_sha=CANDIDATE,
        )
    finally:
        database.close()

    assert admitted.status == "FAIL"


@pytest.mark.parametrize(
    "mutation",
    (
        "UPDATE reviewer_channels SET state = 'retired' WHERE project_key = 'demo'",
        "UPDATE reviewer_channels SET state = 'uncertain' WHERE project_key = 'demo'",
        "UPDATE reviewer_channels SET model_verified_at = NULL "
        "WHERE project_key = 'demo'",
        "UPDATE reviewer_channels SET model = 'gpt-6-astra' WHERE project_key = 'demo'",
        "UPDATE seat_package_bindings SET content_hash = 'fable-hash' "
        "WHERE seat_id = 'thread-sol'",
    ),
)
def test_candidate_postcondition_rejects_invalid_current_merger_identity(
    tmp_path: Path, mutation: str
) -> None:
    database = Database.open(tmp_path / "state.db")
    try:
        seed_identities(database)
        seed_handoff(database)
        with database.transaction() as connection:
            connection.execute(mutation)
        submitted, admitted = candidate_handoff_checks(
            database,
            project_key=PROJECT,
            issue_id=ISSUE,
            candidate_sha=CANDIDATE,
        )
    finally:
        database.close()

    assert submitted.status == "PASS"
    assert admitted.status == "BLOCKED"


# --- INFRA-417: the Merger probe of a SEAT-routed project ----------------

SEAT_THREAD = f"reviewer-seat:{PROJECT}"
SEAT_SESSION = "99999999-2222-4333-8444-555555555555"


def _reroute_merger_to_a_seat(
    database: Database, *, bound: bool, worker_generation: int = 1
) -> None:
    """Turn ``seed_identities``' Codex merger into a claude-code SEAT: a
    ready channel on the seat's cell, bound to a claude-code merger
    package, with (``bound``) or without an active worker binding. A
    ``worker_generation`` other than the channel's 1 is a ROTATED seat the
    channel generation was never bound to."""

    seat_package = (
        '{"binding":{"runtime":"claude-code","model":"claude-fable-5-1",'
        '"provider":"anthropic"}}'
    )
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO role_package_snapshots(content_hash, package_id, role, "
            "canonical_json, created_at) VALUES ('seat-hash', 'seat-package', "
            "'merger', ?, ?)",
            (seat_package, STAMP),
        )
        connection.execute(
            "INSERT INTO seat_package_bindings(seat_id, generation, content_hash, "
            "bound_at) VALUES (?, 1, 'seat-hash', ?)",
            (SEAT_THREAD, STAMP),
        )
        connection.execute(
            "UPDATE reviewer_channels SET thread_id = ?, model = 'claude-fable-5-1', "
            "provider = 'anthropic' WHERE project_key = ?",
            (SEAT_THREAD, PROJECT),
        )
        connection.execute(
            "INSERT INTO worker_bindings(binding_id, cell_id, generation, "
            "session_id, profile_alias, cmux_surface_uuid, state, bound_at) VALUES "
            "('worker-seat', ?, ?, ?, 'max-a', NULL, ?, ?)",
            (
                SEAT_THREAD,
                worker_generation,
                SEAT_SESSION,
                "active" if bound else "retired",
                STAMP,
            ),
        )


def _duo_check_a_seat_project(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    *,
    bound: bool,
    worker_generation: int = 1,
) -> tuple[int, dict[str, Any]]:
    import hermes_orchestrator.duo_check as duo_check_module

    state_dir = tmp_path / "state"
    database = Database.open(state_dir / "state.db")
    try:
        seed_identities(database)
        _reroute_merger_to_a_seat(
            database, bound=bound, worker_generation=worker_generation
        )
    finally:
        database.close()
    monkeypatch.setattr(
        duo_check_module,
        "probe_builder_socket",
        lambda _path, project, timeout: passing_builder(project, timeout),
    )

    async def _no_app_server(*_args: object, **_kwargs: object) -> ProbeResult:
        raise AssertionError("a seat-routed Merger is never read via App Server")

    monkeypatch.setattr(duo_check_module, "probe_merger_task", _no_app_server)
    exit_code = main(
        [
            "--repo-root",
            str(tmp_path / "not-a-repository"),
            "--state-dir",
            str(state_dir),
            "duo-check",
            "--project",
            PROJECT,
            "--timeout",
            "3",
            "--json",
        ]
    )
    return exit_code, json.loads(capsys.readouterr().out)


def test_duo_check_is_green_for_a_seat_project_with_its_exact_seat_bound(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    exit_code, payload = _duo_check_a_seat_project(
        tmp_path, monkeypatch, capsys, bound=True
    )

    assert exit_code == 0
    assert payload["green"] is True
    round_trip = {check["name"]: check for check in payload["checks"]}["round_trip"]
    assert round_trip["status"] == "PASS"
    assert round_trip["evidence"]["merger"] == {
        "thread_id": SEAT_THREAD,
        "generation": 1,
        "session_id": SEAT_SESSION,
        "worker_generation": 1,
        "last_packet_fetched_at": None,
    }


def test_duo_check_names_the_remedy_commands_for_a_seat_project_with_no_bound_seat(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    exit_code, payload = _duo_check_a_seat_project(
        tmp_path, monkeypatch, capsys, bound=False
    )

    assert exit_code == 1
    assert payload["green"] is False
    round_trip = {check["name"]: check for check in payload["checks"]}["round_trip"]
    assert round_trip["status"] == "FAIL"
    assert "Merger: seat_unbound:" in round_trip["detail"]
    assert f"`start-lane --project {PROJECT} --lane review`" in round_trip["detail"]
    assert f"`reviewer-seat rotate --project {PROJECT} " in round_trip["detail"]
    # Correction c4d82b8f: ``bind`` is refused ``stale_channel`` in this
    # exact state, so it is never named.
    assert "reviewer-seat bind" not in round_trip["detail"]
    assert "App Server" not in round_trip["detail"]
    assert "probe failed" not in round_trip["detail"]


def test_duo_check_names_the_remedy_command_for_a_seat_project_with_a_stale_seat(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The active seat rotated to generation 2; channel generation 1 was
    never bound to it -- the typed ``seat_generation_stale`` a delivery
    would refuse with, never an App Server read."""

    exit_code, payload = _duo_check_a_seat_project(
        tmp_path, monkeypatch, capsys, bound=True, worker_generation=2
    )

    assert exit_code == 1
    assert payload["green"] is False
    round_trip = {check["name"]: check for check in payload["checks"]}["round_trip"]
    assert round_trip["status"] == "FAIL"
    assert "Merger: seat_generation_stale:" in round_trip["detail"]
    assert "channel generation 1" in round_trip["detail"]
    assert f"`start-lane --project {PROJECT} --lane review`" in round_trip["detail"]
    assert f"`reviewer-seat rotate --project {PROJECT} " in round_trip["detail"]
    assert "reviewer-seat bind" not in round_trip["detail"]
    assert "seat_unbound" not in round_trip["detail"]
    assert "App Server" not in round_trip["detail"]


@pytest.mark.asyncio
async def test_a_codex_routed_round_trip_is_unchanged_by_the_seat_probe(
    tmp_path: Path,
) -> None:
    database = Database.open(tmp_path / "state.db")
    try:
        seed_identities(database)
        report = await check_duo(
            database,
            state_dir=tmp_path,
            project_key=PROJECT,
            issue_id=None,
            candidate_sha=None,
            required_stage="endpoints",
            timeout=3.0,
            builder_probe=passing_builder,
            merger_probe=passing_merger,
        )
    finally:
        database.close()

    round_trip = report.checks[2].as_dict()
    assert round_trip["status"] == "PASS"
    assert round_trip["detail"] == (
        "both exact endpoint transports answered active probes"
    )
    assert round_trip["evidence"]["merger"] == {"thread_id": THREAD, "generation": 1}


def test_every_command_the_seat_remedy_names_parses() -> None:
    """Critique MAJOR-2: the seat refusals named ``reviewer-seat bind
    --project X --session <id>``, which argparse rejects -- ``--expected
    -generation`` is required. Every backticked command the remedy names
    must parse, with its placeholders filled in as an operator would.

    Correction c4d82b8f: parsing was never enough -- ``bind`` parses and
    is still refused ``stale_channel`` in both states. The remedy names
    ``rotate``; that it SUCCEEDS is proven against the real CLI by
    ``test_the_remedy_command_clears_a_stale_seat`` and
    ``test_the_remedy_commands_clear_an_unbound_seat``."""

    import re
    import shlex

    remedies = (
        seat_not_bound_remedy(PROJECT),
        seat_not_bound_remedy(PROJECT, session_id=SESSION, generation=2),
    )
    commands = [
        command
        for remedy in remedies
        for command in re.findall(r"`([^`]+)`", remedy)
    ]
    assert len(commands) == 5
    assert any("reviewer-seat rotate" in command for command in commands)
    assert not any("reviewer-seat bind" in command for command in commands)
    for command in commands:
        filled = (
            command.replace("<session-id>", SESSION)
            .replace("<alias>", "max-a")
            .replace("<that session's worker generation>", "1")
        )
        assert "<" not in filled, filled
        parsed = _parser().parse_args(shlex.split(filled))
        assert parsed is not None


# -- correction c4d82b8f: the named remedy must SUCCEED, not just parse ----
#
# ``test_every_command_the_seat_remedy_names_parses`` only proved argparse
# accepts the text. The Reviewer proved ``reviewer-seat bind`` is REFUSED
# ``stale_channel`` in both states the remedy was offered for: this probe
# only runs once ``merger_identity`` passed, which needs a ``ready``
# channel row, and ``bind_seat_in`` refuses any existing channel that is
# not already on the named seat. These tests run the remedy's own
# ``reviewer-seat`` commands through the real CLI -- every precondition,
# not just the parser -- and require the state to be CLEARED.

def _seat_probe(flow: Any) -> ProbeResult:
    """``probe_merger_seat`` over the project's live channel row."""

    from hermes_orchestrator.duo_check import probe_merger_seat

    channel = flow.database.execute(
        "SELECT thread_id, generation FROM reviewer_channels "
        "WHERE project_key = ?",
        (SEAT_PROJECT,),
    ).fetchone()
    return probe_merger_seat(
        flow.database,
        SEAT_PROJECT,
        str(channel["thread_id"]),
        int(channel["generation"]),
    )


def _active_generation(flow: Any) -> int:
    row = flow.database.execute(
        "SELECT generation FROM worker_bindings "
        "WHERE cell_id = ? AND state = 'active'",
        (SEAT_CELL,),
    ).fetchone()
    return int(row["generation"])


def _run_the_named_reviewer_seat_commands(
    repo: tuple[Path, Path], flow: Any, detail: str
) -> list[str]:
    """Run every ``reviewer-seat`` command the refusal detail names, in
    the order it names them, with the placeholders an operator fills in.
    Each one must exit 0: a named command that refuses is a defect."""

    import re
    import shlex

    commands = [
        command
        for command in re.findall(r"`([^`]+)`", detail)
        if command.startswith("reviewer-seat ")
    ]
    assert commands, detail
    for command in commands:
        filled = command.replace("<session-id>", REVIEWER_SESSION_2).replace(
            "<alias>", REVIEWER_PROFILE
        )
        if "<that session's worker generation>" in filled:
            # Read only once the earlier commands have run: in the
            # ``seat_unbound`` state the generation does not exist until
            # ``reviewer-seat register`` has created the binding.
            filled = filled.replace(
                "<that session's worker generation>", str(_active_generation(flow))
            )
        assert "<" not in filled, filled
        result = _cli(repo, *shlex.split(filled), "--json")
        assert result.exit_code == 0, (filled, result.output)
    return commands


def _register_leaving_channel_stale(
    flow: Any, *, session: str, profile: str = REVIEWER_PROFILE, generation: int
) -> None:
    """The worker-binding half only of ``reviewer-seat register``,
    through :class:`ReviewerSeatRegistry` directly rather than the
    ``reviewer-seat`` CLI.

    INFRA-494 made the CLI command rebind a stale, seat-routed channel
    onto the replacement session in the SAME transaction, so a channel
    left stale behind a re-registered seat can no longer be produced
    through ``reviewer-seat register`` itself -- the exact shape these
    two tests below exist to prove a remedy for. Calling the registry
    directly reproduces it the one way it can still occur: an operator
    or a script re-registering the seat without going through the CLI
    command that now self-heals.
    """

    registry = ReviewerSeatRegistry(flow.database, EventStore(flow.database))
    registry.register(
        SEAT_PROJECT,
        session_id=session,
        profile_alias=profile,
        expected_generation=generation,
    )


def test_the_remedy_command_clears_a_stale_seat(
    repo: tuple[Path, Path], flow: Any
) -> None:
    assert _register(repo).exit_code == 0
    assert _seat(repo, "rotate").exit_code == 0
    assert _seat_probe(flow).ok

    # A second session registered against the channel's cell -- NOT
    # through the CLI (INFRA-494 made that self-heal) -- so the ACTIVE
    # binding is no longer the seat this channel generation was bound to.
    _register_leaving_channel_stale(flow, session=REVIEWER_SESSION_2, generation=1)
    stale = _seat_probe(flow)
    assert not stale.ok
    assert stale.detail.startswith("seat_generation_stale")
    assert "reviewer-seat bind" not in stale.detail

    commands = _run_the_named_reviewer_seat_commands(repo, flow, stale.detail)

    assert commands == [
        f"reviewer-seat rotate --project {SEAT_PROJECT} --session "
        f"{REVIEWER_SESSION_2} --expected-generation 2"
    ]
    assert _seat_probe(flow).ok


def test_the_remedy_commands_clear_an_unbound_seat(
    repo: tuple[Path, Path], flow: Any
) -> None:
    assert _register(repo).exit_code == 0
    assert _seat(repo, "rotate").exit_code == 0
    with flow.database.transaction() as connection:
        connection.execute(
            "UPDATE worker_bindings SET state = 'retired' WHERE cell_id = ?",
            (SEAT_CELL,),
        )
    unbound = _seat_probe(flow)
    assert not unbound.ok
    assert unbound.detail.startswith("seat_unbound")
    assert "reviewer-seat bind" not in unbound.detail

    commands = _run_the_named_reviewer_seat_commands(repo, flow, unbound.detail)

    assert [command.split()[1] for command in commands] == ["register", "rotate"]
    assert _seat_probe(flow).ok


def test_the_refused_bind_is_why_the_remedy_names_rotate(
    repo: tuple[Path, Path], flow: Any
) -> None:
    """The Reviewer's own evidence, pinned: in the exact state the old
    text was offered for, ``reviewer-seat bind`` is refused
    ``stale_channel`` while ``rotate`` succeeds.

    INFRA-494 made the CLI ``reviewer-seat register`` self-heal this
    exact state, so it is reproduced through the registry directly
    (:func:`_register_leaving_channel_stale`) -- the ``bind``/``rotate``
    refusal shapes proven below are unaffected by that fix either way.
    """

    assert _register(repo).exit_code == 0
    assert _seat(repo, "rotate").exit_code == 0
    _register_leaving_channel_stale(flow, session=REVIEWER_SESSION_2, generation=1)
    assert _seat_probe(flow).detail.startswith("seat_generation_stale")

    refused = _seat(repo, "bind", session=REVIEWER_SESSION_2, generation=2)
    assert refused.exit_code == 1
    assert _json(refused)["refused"] == "stale_channel"
    assert not _seat_probe(flow).ok

    assert (
        _seat(repo, "rotate", session=REVIEWER_SESSION_2, generation=2).exit_code == 0
    )
    assert _seat_probe(flow).ok
