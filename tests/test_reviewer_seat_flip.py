"""Flipping a project's Reviewer from a Codex thread to a Claude seat
(INFRA-393), through the real entry points.

Every test runs ``hermes_orchestrator.cli.main`` (``reviewer-seat
register|rotate|bind``, ``roles status``, ``review-context``,
``packet-fetch``, ``submit-review``) and the production daemon tick
(``cli._run_daemon``) against one migrated SQLite database that starts
the way both live projects are today: a READY reviewer channel owned by
a CODEX thread at generation 5, with a ready project pair naming it.

Identities are distinct and linked throughout: the Builder cell
``cell-flow-provenance`` on profile ``max-a`` (the cell whose
implementer package the candidate's provenance names), the Codex thread
``thr-codex-demo``, and the operator-launched Claude reviewer session on
profile ``max-d`` registered as the interim seat ``reviewer-seat:demo``.
Every Codex RPC client method raises.
"""

from __future__ import annotations

import asyncio
import json
import shlex
import threading
from collections.abc import Awaitable, Callable, Iterator
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest

from hermes_orchestrator.codex_rpc import CodexRpcClient
from hermes_orchestrator.config import Settings, load_settings
from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventStore
from hermes_orchestrator.execution_occupancy import active_workers
from hermes_orchestrator.lead_intake import LeadIntakePoll
from hermes_orchestrator.merger_turns import SubmissionRejected
from hermes_orchestrator.project_teams import (
    REVIEWER_REQUIRED_MODEL,
    REVIEWER_REQUIRED_PROVIDER,
    ProjectTeamService,
)
from hermes_orchestrator.response_watchdog import _seat_snapshot_on
from hermes_orchestrator.reviewer_seats import (
    ReviewerSeatRefused,
    ReviewerSeatRegistry,
    reviewer_seat_cell_id,
)
from hermes_orchestrator.role_packages import (
    RolePackageSource,
    RolePackageStore,
    resolve_snapshot,
)
from hermes_orchestrator.settlement import REVOKED_FOR_REWORK
from tests.integration.test_fable_ready_acceptance import (
    FLOW_SEAT,
    NOW,
    REPOSITORY,
    SHA_A,
    SHA_B,
)
from tests.seat_review_flow import SeatShapedFlow
from tests.test_cli import invoke

PROJECT = "demo"
CODEX_THREAD = "thr-codex-demo"
CODEX_GENERATION = 5
BUILDER_SESSION = "b0b0b0b0-0000-4000-8000-00000000b11d"
BUILDER_PROFILE = "max-a"
REVIEWER_SESSION = "5e5510a1-0000-4000-8000-00000000c0de"
REVIEWER_SESSION_2 = "5e5510a1-0000-4000-8000-00000000c0df"
REVIEWER_PROFILE = "max-d"
SEAT_CELL = reviewer_seat_cell_id(PROJECT)
NOW_ISO = NOW.isoformat()

_ROLES_V2 = """\
version: 2
templates:
  orchestrator:
    kind: orchestrator
    purpose: Global portfolio orchestrator
    runtime: hermes
    model: gpt-5.6-sol
    visible_panel: true
    role_package: portfolio-orchestrator-v1
    wake_route: orchestrator-surface
  implementer:
    kind: implementer
    purpose: Project lead
    runtime: claude-code
    model: fable
    visible_panel: true
    role_package: project-implementer-v1
    wake_route: channel
  claude-merger:
    kind: merger
    purpose: Bounded merger/reviewer on Claude Code
    runtime: claude-code
    model: claude-fable-5-1
    visible_panel: true
    role_package: bounded-merger-v1
    wake_route: none
defaults:
  implementer: implementer
  merger: claude-merger
assignments:
  - project: null
    role: orchestrator
    required: true
    lane_role: orchestrator
  - project: demo
    role: implementer
    required: true
    lane_role: development
  - project: demo
    role: claude-merger
    required: true
    lane_role: merger
"""


# -- composition --------------------------------------------------------------


@pytest.fixture(autouse=True)
def _codex_is_gone(monkeypatch: pytest.MonkeyPatch) -> None:
    """Codex is permanently unavailable: any use of its RPC client, from
    anywhere, fails the test."""

    def _forbidden(*args: object, **kwargs: object) -> None:
        raise AssertionError("a Codex RPC call was attempted")

    for name in ("start", "request", "notifications", "close"):
        monkeypatch.setattr(CodexRpcClient, name, _forbidden)


@pytest.fixture
def repo(tmp_path: Path) -> tuple[Path, Path]:
    """``(repo_root, state_dir)``: a version-2 topology whose ``demo``
    merger assignment points at a ``kind: merger`` template on
    claude-code -- the edit the runbook prescribes."""

    root = tmp_path / "root"
    state_dir = tmp_path / "state"
    config = root / "config"
    config.mkdir(parents=True)
    state_dir.mkdir()
    (config / "projects.yaml").write_text(
        "projects:\n"
        f"  {PROJECT}:\n"
        "    linear_team: infrastructure\n"
        f"    repo_path: {state_dir / 'repo'}\n"
        "    integration_branch: main\n"
        f"    github_repo: {REPOSITORY}\n"
        "    ci: none\n",
        encoding="utf-8",
    )
    (config / "policies.yaml").write_text("mode: observe\n", encoding="utf-8")
    (config / "roles.yaml").write_text(_ROLES_V2, encoding="utf-8")
    prompts = root / "prompts"
    prompts.mkdir()
    source = Path(__file__).parent.parent / "prompts"
    for name in ("claude-merger.md", "review-contract.md"):
        (prompts / name).write_text(
            (source / name).read_text(encoding="utf-8"), encoding="utf-8"
        )
    for name in ("claude-lead.md", "codex-merger.md"):
        (prompts / name).write_text(f"# {name}\n", encoding="utf-8")
    return root, state_dir


@pytest.fixture
def settings(repo: tuple[Path, Path]) -> Settings:
    loaded = load_settings(*repo)
    assert loaded.topology is not None and loaded.topology_error is None
    assert loaded.roles.resolve(PROJECT, "merger").runtime == "claude-code"
    return loaded


@pytest.fixture
def flow(repo: tuple[Path, Path], settings: Settings) -> Iterator[SeatShapedFlow]:
    """The production-shaped Claude merge flow over the CLI's own state
    database, seeded as a live project is today (see module docstring)."""

    harness = SeatShapedFlow(repo[1], settings=settings, coordinator_actions=True)
    try:
        _seed_builder(harness.database)
        _seed_codex_pair(harness.database)
        yield harness
    finally:
        harness.close()


def _seed_builder(database: Database) -> None:
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO project_cells(cell_id, project_key, state, "
            "profile_alias, session_id, created_at, updated_at, lane_role) "
            "VALUES (?, ?, 'active', ?, ?, ?, ?, 'development')",
            (FLOW_SEAT, PROJECT, BUILDER_PROFILE, BUILDER_SESSION, NOW_ISO, NOW_ISO),
        )
        connection.execute(
            "INSERT INTO worker_bindings(binding_id, cell_id, generation, "
            "session_id, profile_alias, state, bound_at) "
            "VALUES (?, ?, 1, ?, ?, 'active', ?)",
            (f"wb-{FLOW_SEAT}-1", FLOW_SEAT, BUILDER_SESSION, BUILDER_PROFILE, NOW_ISO),
        )


def _seed_codex_pair(database: Database) -> None:
    """A proven READY Codex channel at generation 5 and the ready pair
    naming it -- bound through the pair service's own legacy path."""

    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO reviewer_channels(project_key, thread_id, generation, "
            "state, integration_branch, model, provider, model_verified_at, "
            "created_at, updated_at) VALUES (?, ?, ?, 'ready', 'main', ?, ?, ?, ?, ?)",
            (
                PROJECT,
                CODEX_THREAD,
                CODEX_GENERATION,
                REVIEWER_REQUIRED_MODEL,
                REVIEWER_REQUIRED_PROVIDER,
                NOW_ISO,
                NOW_ISO,
                NOW_ISO,
            ),
        )
    # The Codex merger's own role package at its channel key, as the
    # daemon's seat adoption binds it for every live project.
    RolePackageStore(database).bind(
        CODEX_THREAD,
        CODEX_GENERATION,
        resolve_snapshot(
            RolePackageSource(
                package_id="bounded-merger-v1",
                role="merger",
                instructions="review and merge",
                required_skills=(),
                optional_skills=(),
                goal="one review at a time",
                policy={},
                binding={"runtime": "codex", "model": REVIEWER_REQUIRED_MODEL},
            )
        ),
    )
    legacy = ProjectTeamService(database, now=lambda: NOW)
    team = legacy.reserve(PROJECT, repo_path="/repo", integration_branch="main")
    team = legacy.bind_fable(
        PROJECT,
        expected_generation=team.generation,
        cell_id=FLOW_SEAT,
        session_id=BUILDER_SESSION,
        profile_alias=BUILDER_PROFILE,
    )
    team = legacy.bind_sol(
        PROJECT,
        expected_generation=team.generation,
        thread_id=CODEX_THREAD,
        sol_generation=CODEX_GENERATION,
        model=REVIEWER_REQUIRED_MODEL,
        provider=REVIEWER_REQUIRED_PROVIDER,
    )
    assert team.state == "ready"


# -- helpers ------------------------------------------------------------------


def _cli(repo: tuple[Path, Path], *arguments: str) -> Any:
    root, state_dir = repo
    return invoke(["--repo-root", str(root), "--state-dir", str(state_dir), *arguments])


def _json(result: Any) -> dict[str, Any]:
    assert result.stdout, result.output
    payload = json.loads(result.stdout)
    assert isinstance(payload, dict)
    return payload


def _register(
    repo: tuple[Path, Path],
    *,
    session: str = REVIEWER_SESSION,
    profile: str = REVIEWER_PROFILE,
    extra: tuple[str, ...] = (),
) -> Any:
    return _cli(
        repo,
        "reviewer-seat",
        "register",
        "--project",
        PROJECT,
        "--session",
        session,
        "--profile",
        profile,
        *extra,
        "--json",
    )


def _seat(
    repo: tuple[Path, Path],
    action: str,
    *,
    session: str = REVIEWER_SESSION,
    generation: int = 1,
) -> Any:
    return _cli(
        repo,
        "reviewer-seat",
        action,
        "--project",
        PROJECT,
        "--session",
        session,
        "--expected-generation",
        str(generation),
        "--json",
    )


def _everything(database: Database) -> dict[str, list[tuple[Any, ...]]]:
    """Every whole row of every table -- ``events`` included, so its
    total is part of the comparison."""

    tables = [
        str(row["name"])
        for row in database.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' "
            "AND name NOT LIKE 'sqlite_%' ORDER BY name"
        ).fetchall()
    ]
    return {
        table: [
            tuple(row)
            for row in database.execute(
                f'SELECT * FROM "{table}" ORDER BY rowid'
            ).fetchall()
        ]
        for table in tables
    }


#: The single watermark row ``EventStore.append`` itself advances with
#: EVERY appended event (``work_graph_repair``): derived from ``events``,
#: never a write of the operation under test. Whole-database equality
#: (the zero-write assertions) still covers it.
_EVENT_STORE_BOOKKEEPING = frozenset({"work_graph_repair"})


def _changed(before: dict[str, Any], after: dict[str, Any]) -> set[str]:
    return {
        table for table in after if after[table] != before.get(table)
    } - _EVENT_STORE_BOOKKEEPING


def _event_types(database: Database, after_sequence: int = 0) -> list[str]:
    return [
        str(row["event_type"])
        for row in database.execute(
            "SELECT event_type FROM events WHERE sequence > ? ORDER BY sequence",
            (after_sequence,),
        ).fetchall()
    ]


def _last_sequence(database: Database) -> int:
    return int(database.scalar("SELECT COALESCE(MAX(sequence), 0) FROM events"))


def _channel(database: Database) -> tuple[str, int, str, bool]:
    row = database.execute(
        "SELECT thread_id, generation, state, model_verified_at "
        "FROM reviewer_channels WHERE project_key = ?",
        (PROJECT,),
    ).fetchone()
    return (
        str(row["thread_id"]),
        int(row["generation"]),
        str(row["state"]),
        row["model_verified_at"] is not None,
    )


def _live_pair(database: Database) -> tuple[str | None, int | None, str, int]:
    row = database.execute(
        "SELECT sol_thread_id, sol_generation, state, generation FROM project_teams "
        "WHERE project_key = ? AND state != 'superseded'",
        (PROJECT,),
    ).fetchone()
    return (
        row["sol_thread_id"],
        row["sol_generation"],
        str(row["state"]),
        int(row["generation"]),
    )


def _merger_status(repo: tuple[Path, Path]) -> str:
    result = _cli(repo, "roles", "status", "--project", PROJECT, "--json")
    assert result.exit_code == 0, result.output
    (merger,) = [
        role
        for role in _json(result)["roles"]
        if role["kind"] == "merger" and role["project_key"] == PROJECT
    ]
    return f"{merger['status']} | {merger['reason']}"


def _wake(database: Database, event_id: str) -> Any:
    return database.execute(
        "SELECT * FROM wake_deliveries WHERE event_id = ?", (event_id,)
    ).fetchone()


def _packets(database: Database) -> list[tuple[str, str, str]]:
    return [
        (str(row["state"]), str(row["seat_id"]), str(row["session_id"]))
        for row in database.execute(
            "SELECT state, seat_id, session_id FROM seat_packets ORDER BY rowid"
        ).fetchall()
    ]


def _decisions(database: Database) -> list[tuple[str, str, str]]:
    return [
        (str(row["status"]), str(row["requesting_role"]), str(row["paused_scope"]))
        for row in database.execute(
            "SELECT status, requesting_role, paused_scope FROM operator_decisions "
            "WHERE category = 'coordinator_action' ORDER BY rowid"
        ).fetchall()
    ]


async def _emit(harness: SeatShapedFlow, issue: str, sha: str, pr_number: int) -> Any:
    harness.stage(issue, sha, pr_number=pr_number)
    return await harness.emitter.emit(
        PROJECT, issue, verification=(("uv run pytest -q", "passed"),)
    )


def _hold_by_codex(database: Database, event_id: str, *, state: str) -> None:
    """Reshape one registered wake into a shape the retired Codex
    binding left behind: ``delivered`` to the thread with no verdict,
    ``claimed`` by an in-flight Codex delivery, or ``dispatched``
    (pending under a Codex dispatch receipt)."""

    receipt = (
        "dispatch_key = 'codex-dispatch-key', dispatch_thread_id = ?, "
        "dispatch_generation = ?, dispatched_at = ?, input_digest = 'digest'"
    )
    with database.transaction() as connection:
        if state == "delivered":
            connection.execute(
                "UPDATE wake_deliveries SET state = 'delivered', thread_id = ?, "
                f"generation = ?, {receipt} WHERE event_id = ?",
                (
                    CODEX_THREAD,
                    CODEX_GENERATION,
                    CODEX_THREAD,
                    CODEX_GENERATION,
                    NOW_ISO,
                    event_id,
                ),
            )
        elif state == "claimed":
            connection.execute(
                "UPDATE wake_deliveries SET state = 'claimed', "
                "claim_token = 'codex-claim', "
                "claim_expires_at = '2099-01-01T00:00:00+00:00' WHERE event_id = ?",
                (event_id,),
            )
        else:
            connection.execute(
                f"UPDATE wake_deliveries SET {receipt} WHERE event_id = ?",
                (CODEX_THREAD, CODEX_GENERATION, NOW_ISO, event_id),
            )


async def _tick(harness: SeatShapedFlow) -> None:
    """ONE production maintenance tick on a freshly composed daemon."""

    from hermes_orchestrator.cli import _run_daemon
    from tests.test_supervisor import FakeService

    await _run_daemon(
        FakeService(),
        once=True,
        interval=60,
        merge_flow=harness.flow(),
        projects=(PROJECT,),
        database=harness.database,
    )


# -- 3. reviewer-seat register ------------------------------------------------


def test_register_creates_only_the_seat_binding_and_replay_writes_nothing(
    repo: tuple[Path, Path], flow: SeatShapedFlow
) -> None:
    before = _everything(flow.database)
    sequence = _last_sequence(flow.database)

    result = _register(repo)

    assert result.exit_code == 0, result.output
    assert _json(result) == {
        "project": PROJECT,
        "cell_id": SEAT_CELL,
        "generation": 1,
        "session": REVIEWER_SESSION,
        "profile": REVIEWER_PROFILE,
        "created": True,
        "resolved_decisions": [],
    }
    after = _everything(flow.database)
    # One worker binding and its two journal entries; no cell, lease,
    # surface, package, channel or team row.
    assert _changed(before, after) == {"worker_bindings", "events"}
    (binding,) = [row for row in after["worker_bindings"] if SEAT_CELL in row]
    row = flow.database.execute(
        "SELECT cell_id, generation, session_id, profile_alias, state "
        "FROM worker_bindings WHERE cell_id = ?",
        (SEAT_CELL,),
    ).fetchone()
    assert tuple(row) == (SEAT_CELL, 1, REVIEWER_SESSION, REVIEWER_PROFILE, "active")
    assert binding is not None
    assert _event_types(flow.database, sequence) == [
        "worker_binding.bound",
        "reviewer_seat.registered",
    ]

    replay = _register(repo)

    assert replay.exit_code == 0, replay.output
    assert _json(replay)["created"] is False
    assert _json(replay)["generation"] == 1
    assert _everything(flow.database) == after


# -- the review gate a Reviewer seat is never bound without --------------------
# Reviewer correction 7aab5ce7 (packet 1) on INFRA-398. ``hooks-install``
# iterates ``config/profiles.yaml``; the live ``agent-orchestration``
# Reviewer ran on an alias that file never listed, so the one seat the
# Ponytail gate exists for was the one seat without it. The seat-bind
# boundary is what now refuses that, whatever the install set covered.


def _write_profiles(repo: tuple[Path, Path]) -> dict[str, Path]:
    """``config/profiles.yaml`` as a host carries it -- the ONE alias ->
    launch config directory map there is -- with one real, empty
    directory per alias (no settings.json at all yet, exactly like a
    profile that has never been through ``hooks-install``)."""

    root, state_dir = repo
    directories = {
        alias: state_dir / "profiles" / alias
        for alias in (BUILDER_PROFILE, "max-b", "max-c", REVIEWER_PROFILE)
    }
    for directory in directories.values():
        directory.mkdir(parents=True, exist_ok=True)
    (root / "config" / "profiles.yaml").write_text(
        "profiles:\n"
        + "".join(
            f"  - alias: {alias}\n    config_dir: {directory}\n"
            for alias, directory in directories.items()
        ),
        encoding="utf-8",
    )
    return directories


def _install_hooks(repo: tuple[Path, Path]) -> Any:
    """The clearing command the refusal names, run for real: the stable
    launcher the hooks bind to, then ``hooks-install``."""

    _, state_dir = repo
    launcher = state_dir / "bin" / "hermes-orchestrator"
    launcher.parent.mkdir(parents=True, exist_ok=True)
    launcher.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    launcher.chmod(0o755)
    return _cli(repo, "hooks-install")


def test_register_refuses_a_profile_whose_settings_lack_the_review_gate(
    repo: tuple[Path, Path], flow: SeatShapedFlow
) -> None:
    """A seat bound to an ungated profile is not a Reviewer, it is an
    ungated Claude holding the Reviewer's channel. ``reviewer-seat
    register`` refuses it with zero writes and names the whole repair;
    running that repair -- the real ``hooks-install`` -- clears it.
    """

    directories = _write_profiles(repo)
    before = _everything(flow.database)

    refused = _register(repo)

    assert refused.exit_code == 1, refused.output
    payload = _json(refused)
    assert payload["refused"] == "review_gate_missing"
    assert str(directories[REVIEWER_PROFILE] / "settings.json") in payload["detail"]
    assert "hermes-orchestrator hooks-install" in payload["detail"]
    assert f"hooks-verify --profile {REVIEWER_PROFILE}" in payload["detail"]
    assert _everything(flow.database) == before

    installed = _install_hooks(repo)

    assert installed.exit_code == 0, installed.output
    gated = _register(repo)
    assert gated.exit_code == 0, gated.output
    assert (_json(gated)["profile"], _json(gated)["created"]) == (
        REVIEWER_PROFILE,
        True,
    )


def test_a_seat_on_a_de_gated_profile_is_never_re_confirmed(
    repo: tuple[Path, Path], flow: SeatShapedFlow
) -> None:
    """The check runs before the first write on the REPLAY path too: a
    profile hand-edited back to ungated after the seat was registered
    cannot be re-confirmed as that seat, and the refusal still writes
    nothing."""

    directories = _write_profiles(repo)
    assert _install_hooks(repo).exit_code == 0
    assert _register(repo).exit_code == 0
    settings_path = directories[REVIEWER_PROFILE] / "settings.json"
    settings = json.loads(settings_path.read_text(encoding="utf-8"))
    settings["hooks"]["PreToolUse"] = [
        entry
        for entry in settings["hooks"]["PreToolUse"]
        if entry.get("matcher") != "Bash"
    ]
    settings_path.write_text(json.dumps(settings), encoding="utf-8")
    after = _everything(flow.database)

    replay = _register(repo)

    assert replay.exit_code == 1, replay.output
    assert _json(replay)["refused"] == "review_gate_missing"
    assert _everything(flow.database) == after


def test_an_unlisted_profile_is_refused_with_the_listing_repair(
    repo: tuple[Path, Path], flow: SeatShapedFlow
) -> None:
    """Critique F8: the refusal the live ungated Reviewer actually hits.
    An alias outside ``config/profiles.yaml`` is refused ``profile_unknown``
    long before ``review_gate_missing`` -- so it carries the same repair,
    in the ONE spelling ``hooks-install``'s own finding uses."""

    from hermes_orchestrator.reviewer_seats import review_gate_listing_repair

    _write_profiles(repo)
    before = _everything(flow.database)

    refused = _register(repo, profile="max-e")

    assert refused.exit_code == 1, refused.output
    payload = _json(refused)
    assert payload["refused"] == "profile_unknown"
    assert review_gate_listing_repair("max-e") in payload["detail"]
    assert "- alias: max-e" in payload["detail"]
    assert "hooks-verify --profile max-e" in payload["detail"]
    assert _everything(flow.database) == before


def test_a_de_gated_profile_cannot_be_bound_or_rotated_onto(
    repo: tuple[Path, Path], flow: SeatShapedFlow
) -> None:
    """Critique F6: ``bind``/``rotate`` re-prove the Builder-account rule
    for a seat bound without ``register``; the gate is re-proven with it.
    A profile gated at registration and hand-de-gated afterwards cannot
    have the Reviewer channel rotated onto it either, and the refusal
    writes nothing."""

    directories = _write_profiles(repo)
    assert _install_hooks(repo).exit_code == 0
    assert _register(repo).exit_code == 0
    settings_path = directories[REVIEWER_PROFILE] / "settings.json"
    settings = json.loads(settings_path.read_text(encoding="utf-8"))
    settings["hooks"]["PreToolUse"] = [
        entry
        for entry in settings["hooks"]["PreToolUse"]
        if entry.get("matcher") != "Bash"
    ]
    settings_path.write_text(json.dumps(settings), encoding="utf-8")
    before = _everything(flow.database)

    refused = _seat(repo, "rotate")

    assert refused.exit_code == 1, refused.output
    payload = _json(refused)
    assert payload["refused"] == "review_gate_missing"
    assert "hermes-orchestrator hooks-install" in payload["detail"]
    assert f"hooks-verify --profile {REVIEWER_PROFILE}" in payload["detail"]
    assert _everything(flow.database) == before

    # The named repair clears it, on the same command.
    assert _install_hooks(repo).exit_code == 0
    assert _seat(repo, "rotate").exit_code == 0


@pytest.mark.parametrize(
    ("session", "profile", "extra", "reason"),
    [
        (BUILDER_SESSION, REVIEWER_PROFILE, (), "builder_session"),
        (REVIEWER_SESSION, BUILDER_PROFILE, (), "builder_profile_shared"),
        (REVIEWER_SESSION, "Not An Alias", (), "profile_invalid"),
        (
            REVIEWER_SESSION,
            REVIEWER_PROFILE,
            ("--expected-generation", "1"),
            "seat_generation_stale",
        ),
    ],
)
def test_register_refusals_write_nothing(
    repo: tuple[Path, Path],
    flow: SeatShapedFlow,
    session: str,
    profile: str,
    extra: tuple[str, ...],
    reason: str,
) -> None:
    before = _everything(flow.database)

    result = _register(repo, session=session, profile=profile, extra=extra)

    assert result.exit_code == 1, result.output
    assert _json(result)["refused"] == reason
    assert _everything(flow.database) == before


def test_register_refuses_a_session_another_cell_owns_and_an_occupied_seat(
    repo: tuple[Path, Path], flow: SeatShapedFlow
) -> None:
    other = "0c0c0c0c-0000-4000-8000-00000000ce11"
    with flow.database.transaction() as connection:
        connection.execute(
            "INSERT INTO worker_bindings(binding_id, cell_id, generation, "
            "session_id, profile_alias, state, bound_at) "
            "VALUES ('wb-other', 'cell-other', 2, ?, 'max-c', 'active', ?)",
            (other, NOW_ISO),
        )
    assert _register(repo).exit_code == 0
    before = _everything(flow.database)

    elsewhere = _register(repo, session=other)
    occupied = _register(repo, session=REVIEWER_SESSION_2)
    stale = _register(
        repo, session=REVIEWER_SESSION_2, extra=("--expected-generation", "7")
    )
    conflict = _register(repo, profile="max-c")

    assert _json(elsewhere)["refused"] == "session_managed_elsewhere"
    assert _json(occupied)["refused"] == "seat_occupied"
    assert _json(stale)["refused"] == "seat_generation_stale"
    assert _json(conflict)["refused"] == "seat_profile_conflict"
    assert [r.exit_code for r in (elsewhere, occupied, stale, conflict)] == [1] * 4
    assert _everything(flow.database) == before


def test_register_replaces_a_restarted_reviewer_session_by_compare_and_swap(
    repo: tuple[Path, Path], flow: SeatShapedFlow
) -> None:
    assert _register(repo).exit_code == 0

    swapped = _register(
        repo, session=REVIEWER_SESSION_2, extra=("--expected-generation", "1")
    )

    assert swapped.exit_code == 0, swapped.output
    assert (_json(swapped)["generation"], _json(swapped)["created"]) == (2, True)
    rows = flow.database.execute(
        "SELECT generation, session_id, state FROM worker_bindings "
        "WHERE cell_id = ? ORDER BY generation",
        (SEAT_CELL,),
    ).fetchall()
    assert [tuple(row) for row in rows] == [
        (1, REVIEWER_SESSION, "retired"),
        (2, REVIEWER_SESSION_2, "active"),
    ]


def test_two_connections_registering_the_seat_have_one_winner(
    repo: tuple[Path, Path], flow: SeatShapedFlow
) -> None:
    path = repo[1] / "state.db"
    barrier = threading.Barrier(2)
    outcomes: dict[str, str] = {}

    def _attempt(session: str) -> None:
        database = Database.open(path)
        try:
            registry = ReviewerSeatRegistry(database, EventStore(database))
            barrier.wait(timeout=10)
            try:
                registry.register(
                    PROJECT, session_id=session, profile_alias=REVIEWER_PROFILE
                )
                outcomes[session] = "registered"
            except ReviewerSeatRefused as error:
                outcomes[session] = error.reason
        finally:
            database.close()

    threads = [
        threading.Thread(target=_attempt, args=(session,))
        for session in (REVIEWER_SESSION, REVIEWER_SESSION_2)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)

    assert sorted(outcomes.values()) == ["registered", "seat_occupied"]
    assert (
        flow.database.scalar(
            "SELECT COUNT(*) FROM worker_bindings WHERE cell_id = ?", (SEAT_CELL,)
        )
        == 1
    )


# -- INFRA-494: register rebinds a stale, seat-routed channel ----------------
#
# The live incident (2026-09-22, restart onto fresh Reviewer sessions): a
# project's register created a new worker generation that happened to equal
# the channel's own current generation ("AO's new worker generation equalled
# its existing channel generation (3/3)"), while the channel's journaled
# BoundSeat still named the OLD session at an OLDER worker generation.
# ``seat_matches_channel`` correctly refused ``seat_generation_stale`` on
# every delivery -- register never rebinds the channel by itself -- and a
# manual ``reviewer-seat rotate`` was the only way to clear it. The
# reproduction below builds the identical shape (a replacement registration
# whose NEW worker generation coincides with the channel's CURRENT
# generation) through the real ``reviewer-seat register`` CLI command.


def test_register_rebinds_a_channel_stale_at_the_coincident_generation(
    repo: tuple[Path, Path],
    flow: SeatShapedFlow,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """A replacement registration whose new worker generation happens to
    equal the channel's current generation: register rebinds the channel
    onto the new session in the SAME transaction -- no follow-up
    ``reviewer-seat rotate`` -- and the next candidate is delivered to it
    and settles through ``submit-review`` (F1: the project PAIR moves
    with the channel too, so ``review_intake``'s pair-readiness check
    never refuses ``member_mismatch``/``stale_member`` behind a register
    that only moved the channel).
    """

    import hermes_orchestrator.cli as cli_module
    from hermes_orchestrator.reviewer_channel_store import (
        read_bound_seat,
        seat_matches_channel,
    )

    # A phantom retired worker binding at generation 4 -- an earlier seat
    # incarnation this test does not otherwise care about -- so the FIRST
    # real registration below lands at worker generation 5 (the cell's
    # next generation always continues from the highest one ever seen,
    # ``work_claims._bind_next_generation``), and the channel a rotation
    # from Codex mints for it (generation 6, independent of the worker
    # generation) can then coincide with a LATER replacement's worker
    # generation by ordinary arithmetic, not a contrived equality.
    with flow.database.transaction() as connection:
        connection.execute(
            "INSERT INTO worker_bindings(binding_id, cell_id, generation, "
            "session_id, profile_alias, state, bound_at, retired_at, "
            "retired_reason) VALUES (?, ?, 4, ?, ?, 'retired', ?, ?, "
            "'seed_phantom_generation')",
            (
                "wb-seed-phantom",
                SEAT_CELL,
                "5e5510a1-0000-4000-8000-00000000dead",
                REVIEWER_PROFILE,
                NOW_ISO,
                NOW_ISO,
            ),
        )

    registered = _register(repo)
    assert registered.exit_code == 0, registered.output
    assert _json(registered)["generation"] == 5

    rotated = _seat(repo, "rotate", generation=5)
    assert rotated.exit_code == 0, rotated.output
    assert _json(rotated)["generation"] == 6
    assert _channel(flow.database) == (SEAT_CELL, 6, "ready", True)
    bound_before = read_bound_seat(
        flow.database, PROJECT, thread_id=SEAT_CELL, channel_generation=6
    )
    assert bound_before is not None
    assert (bound_before.worker_generation, bound_before.session_id) == (
        5,
        REVIEWER_SESSION,
    )

    # The replacement: its NEW worker generation (6) is the channel's
    # CURRENT generation (6) -- the exact coincidence the incident
    # hypothesized as the cause. Register alone must still rebind it.
    swapped = _register(
        repo, session=REVIEWER_SESSION_2, extra=("--expected-generation", "5")
    )

    assert swapped.exit_code == 0, swapped.output
    assert (_json(swapped)["generation"], _json(swapped)["created"]) == (6, True)
    assert _json(swapped)["channel_rebound"] is True
    assert _json(swapped)["channel_generation"] == 7
    channel = _channel(flow.database)
    assert channel == (SEAT_CELL, 7, "ready", True)
    bound_after = read_bound_seat(
        flow.database, PROJECT, thread_id=SEAT_CELL, channel_generation=7
    )
    assert bound_after is not None
    assert (bound_after.worker_generation, bound_after.session_id) == (
        6,
        REVIEWER_SESSION_2,
    )
    assert seat_matches_channel(
        flow.database,
        PROJECT,
        thread_id=SEAT_CELL,
        channel_generation=7,
        cell_id=SEAT_CELL,
        worker_generation=6,
        session_id=REVIEWER_SESSION_2,
    )

    # Replay: the identical registration is a zero-write no-op on the
    # channel (still generation 7, still bound to the new session).
    replay = _register(
        repo, session=REVIEWER_SESSION_2, extra=("--expected-generation", "6")
    )
    assert replay.exit_code == 0, replay.output
    assert _json(replay)["created"] is False
    assert _json(replay)["channel_generation"] == 7
    assert _json(replay)["channel_rebound"] is False
    assert _channel(flow.database) == (SEAT_CELL, 7, "ready", True)

    # And the next delivery goes through, to the new session, with no
    # manual ``reviewer-seat rotate`` in between.
    _lease(flow.database, "ENG-12")
    ready = _candidate_ready(repo, flow, monkeypatch, "ENG-12", SHA_A, 17)
    assert ready.exit_code == 0, ready.output
    event_id = _json(ready)["event_id"]
    assert _wake(flow.database, event_id)["state"] == "pending"

    asyncio.run(_tick(flow))
    asyncio.run(_tick(flow))

    assert _packets(flow.database) == [("published", SEAT_CELL, REVIEWER_SESSION_2)]
    context = _json(
        _cli(repo, "review-context", "--session", REVIEWER_SESSION_2, "--json")
    )
    assert context["thread_id"] == SEAT_CELL
    assert context["generation"] == 7
    fetched = _cli(
        repo,
        "packet-fetch",
        "--session",
        REVIEWER_SESSION_2,
        "--packet",
        context["pending_packet"],
        "--json",
    )
    assert fetched.exit_code == 0, fetched.output
    assert event_id in fetched.stdout

    # F1: the pair moved with the channel. ``submit-review`` proves it --
    # without it, ``review_intake``'s ``teams.resolve(sol_generation=...)``
    # would refuse ``member_mismatch``/``stale_member`` here, since the
    # pair would still name the channel's PRIOR identity (generation 6).
    candidate = _json(
        _cli(repo, "review-context", "--session", REVIEWER_SESSION_2, "--json")
    )
    verdict_path = tmp_path / "verdict.json"
    verdict_path.write_text(
        flow.verdict(SHA_A, candidate["branch"], 17, defect=True), encoding="utf-8"
    )
    composed = flow.flow()
    monkeypatch.setattr(cli_module, "_open_merge_flow", lambda *_args: composed)

    settled = _cli(
        repo,
        "submit-review",
        "--project",
        PROJECT,
        "--issue",
        "ENG-12",
        "--event",
        event_id,
        "--candidate-sha",
        SHA_A,
        "--thread",
        SEAT_CELL,
        "--generation",
        "7",
        "--verdict",
        str(verdict_path),
    )

    assert settled.exit_code == 0, settled.output
    assert "corrections_required" in settled.stdout
    verdict_row = flow.database.execute(
        "SELECT reviewed_thread_id, reviewed_generation, state "
        "FROM submitted_verdicts WHERE event_id = ?",
        (event_id,),
    ).fetchone()
    assert tuple(verdict_row) == (SEAT_CELL, 7, "settled")
    live_pair = _live_pair(flow.database)
    assert (live_pair[0], live_pair[1]) == (SEAT_CELL, 7)


def test_register_refuses_a_stale_replacement_with_zero_writes(
    repo: tuple[Path, Path], flow: SeatShapedFlow
) -> None:
    """A replacement naming an ``--expected-generation`` OLDER than the
    seat's current active generation refuses ``seat_generation_stale``
    with zero writes -- the channel is never touched either, whether or
    not it was already seat-routed."""

    assert _register(repo).exit_code == 0
    assert _seat(repo, "rotate").exit_code == 0
    swapped = _register(
        repo, session=REVIEWER_SESSION_2, extra=("--expected-generation", "1")
    )
    assert swapped.exit_code == 0, swapped.output
    before = _everything(flow.database)

    stale = _register(
        repo,
        session="5e5510a1-0000-4000-8000-00000000f00d",
        extra=("--expected-generation", "1"),
    )

    assert stale.exit_code == 1, stale.output
    assert _json(stale)["refused"] == "seat_generation_stale"
    assert _everything(flow.database) == before


def test_register_replay_on_a_legacy_channel_never_rotates_or_requeues(
    repo: tuple[Path, Path], flow: SeatShapedFlow
) -> None:
    """F2: a seat-routed channel with NO journaled ``BoundSeat`` at all
    (a legacy, pre-journal row) whose generation already equals the
    ACTIVE worker binding's -- ``seat_matches_channel``'s own legacy
    fallback -- must not be treated as stale just because ``read_bound_seat``
    found nothing to compare. A same-session register replay against
    such a row is a genuine no-op: it must never rotate the channel (bump
    its generation) or requeue the live Reviewer's own in-flight wake --
    that would be a completely unforced double review.
    """

    assert _register(repo).exit_code == 0

    # A legacy, pre-journal channel row: seat-routed at generation 1 --
    # exactly the ACTIVE worker binding's own generation -- with no
    # ``reviewer_seat.bound``/``.rotated`` event naming it at all (a row
    # a pre-INFRA-393 migration or an out-of-band write could leave).
    with flow.database.transaction() as connection:
        connection.execute(
            "UPDATE reviewer_channels SET thread_id = ?, generation = 1, "
            "state = 'ready', model = ?, provider = ?, model_verified_at = ?, "
            "prior_thread_id = NULL, contract_version = NULL, updated_at = ? "
            "WHERE project_key = ?",
            (
                SEAT_CELL,
                # The one claude-merger role ``_ROLES_V2`` configures for
                # this project; ``CLAUDE_SEAT_PROVIDER``'s own fallback.
                "claude-fable-5-1",
                "anthropic",
                NOW_ISO,
                NOW_ISO,
                PROJECT,
            ),
        )
    from hermes_orchestrator.reviewer_channel_store import read_bound_seat

    assert (
        read_bound_seat(
            flow.database, PROJECT, thread_id=SEAT_CELL, channel_generation=1
        )
        is None
    )
    before = _everything(flow.database)

    replay = _register(repo)

    assert replay.exit_code == 0, replay.output
    assert _json(replay)["created"] is False
    assert _json(replay)["channel_generation"] == 1
    assert _json(replay)["channel_rebound"] is False
    assert _everything(flow.database) == before
    assert _channel(flow.database) == (SEAT_CELL, 1, "ready", True)


def test_register_with_no_channel_never_resolves_the_merger_binding(
    repo: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """F3: a project with no reviewer channel yet must never resolve --
    or refuse on -- the merger role's configuration at all; it is
    resolved only once a seat-routed channel is confirmed to exist and
    actually needs it (``SeatReviewerChannels.__init__`` validates the
    binding at construction, so constructing one at all is the tell).

    A malformed merger binding cannot reach ``settings.roles.resolve``
    at all -- ``RoleBinding`` itself validates model/runtime/capability
    shape at CONFIG LOAD time (``config.load_settings`` -> ``roles.
    validate_all()``, before any command runs), so a broken-but-loadable
    config to trip ``MergerBindingUnsupported``/``RoleRuntimeUnsupported``
    through does not exist. This proves the same thing more directly:
    ``validate_all()`` itself resolves the merger role for this project
    EXACTLY ONCE while loading settings; counting calls to ``resolve``
    proves ``reviewer-seat register`` makes no ADDITIONAL one for a
    project whose channel it never examines. Unlike every other test in
    this module, this one skips the ``flow``/``settings`` fixtures
    (which seed a live Codex channel) so the project genuinely has no
    ``reviewer_channels`` row.
    """

    from hermes_orchestrator.role_bindings import RoleBindingsConfig

    _root, state_dir = repo
    original_resolve = RoleBindingsConfig.resolve
    merger_calls: list[str | None] = []

    def _counting_resolve(
        self: RoleBindingsConfig, project_key: str | None, role: str
    ) -> Any:
        if role == "merger" and project_key == PROJECT:
            merger_calls.append(project_key)
        return original_resolve(self, project_key, role)

    monkeypatch.setattr(RoleBindingsConfig, "resolve", _counting_resolve)

    result = _register(repo)

    assert result.exit_code == 0, result.output
    # The ONE call ``load_settings``'s own ``validate_all()`` makes while
    # parsing ``config/roles.yaml`` -- never a second one from register.
    assert len(merger_calls) == 1, merger_calls
    payload = _json(result)
    assert payload["created"] is True
    # No seat-routed channel was ever found, so the INFRA-494 fields are
    # simply absent -- exactly the pre-INFRA-494 output shape.
    assert "channel_generation" not in payload
    assert "channel_rebound" not in payload
    database = Database.open(state_dir / "state.db")
    try:
        assert (
            database.scalar(
                "SELECT COUNT(*) FROM reviewer_channels WHERE project_key = ?",
                (PROJECT,),
            )
            == 0
        )
    finally:
        database.close()


def test_a_registered_seat_is_invisible_to_the_managed_lead_lifecycle(
    repo: tuple[Path, Path], flow: SeatShapedFlow
) -> None:
    """Capacity, dispatch/lead selection, intake offers, rotation and the
    response watchdog all key on ``project_cells``; a registration
    writes no such row, and each reader answers exactly as before."""

    database = flow.database

    def _lifecycle_view() -> dict[str, Any]:
        return {
            "active_workers": active_workers(database, project_key=PROJECT),
            "live_cells": [
                tuple(row)
                for row in database.execute(
                    "SELECT cell_id, session_id, lane_role, state FROM project_cells "
                    "WHERE project_key = ? ORDER BY cell_id",
                    (PROJECT,),
                ).fetchall()
            ],
            "leases": database.scalar("SELECT COUNT(*) FROM profile_leases"),
            "surfaces": database.scalar("SELECT COUNT(*) FROM cmux_surface_bindings"),
            "claims": database.scalar("SELECT COUNT(*) FROM work_claims"),
        }

    before = _lifecycle_view()

    assert _register(repo).exit_code == 0
    assert _seat(repo, "rotate").exit_code == 0

    assert _lifecycle_view() == before
    assert before["active_workers"].count == 0
    # ... while the Builder's own session IS offered that correction, so
    # the ``None`` below is the seat's invisibility, not an empty queue.
    assert [cell[0] for cell in before["live_cells"]] == [FLOW_SEAT]
    # Lead selection for dispatch and rotation: the project's one live
    # development cell is still the Builder, and no cell row exists for
    # the seat in ANY lane or state.
    assert (
        database.scalar(
            "SELECT COUNT(*) FROM project_cells WHERE cell_id = ? OR session_id = ?",
            (SEAT_CELL, REVIEWER_SESSION),
        )
        == 0
    )
    # Intake: the reviewer session is offered none of the project's lead
    # packets (corrections, assignments, control operations).
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO lead_corrections(correction_id, project_key, issue_id, "
            "source, repository, branch, pr_number, reviewed_sha, packets_json, "
            "state, created_at) VALUES (?, ?, 'ENG-1', 'claude_review', ?, "
            "'feature/eng-1', 1, ?, '[]', 'pending', ?)",
            ("c0" * 16, PROJECT, REPOSITORY, SHA_A, NOW_ISO),
        )
    poll = LeadIntakePoll(database=database)
    assert poll.next_offer(REVIEWER_SESSION) is None
    assert poll.next_offer(BUILDER_SESSION) is not None
    # The response watchdog acts only on a seat it can snapshot from the
    # cell row; for the registered reviewer there is none, so every
    # delivery addressed to it is a no-op for nudges and rotation.
    assert _seat_snapshot_on(database, SEAT_CELL, REVIEWER_SESSION) is None


# -- 1. rotate wires channel, package and pair in one transaction -------------


def test_rotate_moves_channel_package_and_pair_together(
    repo: tuple[Path, Path], flow: SeatShapedFlow
) -> None:
    assert _merger_status(repo).startswith("adopted") is False
    assert _register(repo).exit_code == 0
    sequence = _last_sequence(flow.database)

    result = _seat(repo, "rotate")

    assert result.exit_code == 0, result.output
    assert _json(result) == {
        "project": PROJECT,
        "thread_id": SEAT_CELL,
        "generation": CODEX_GENERATION + 1,
        "state": "ready",
        "contract_version": None,
        "model_verified": True,
        "team_generation": _live_pair(flow.database)[3],
        "team_state": "ready",
        "resolved_decisions": [],
        "admitted_unsettled_event_ids": [],
    }
    assert _channel(flow.database) == (SEAT_CELL, 6, "ready", True)
    # The pair's reviewer member is the channel's own (thread, channel
    # generation) -- never the seat's worker generation (1).
    assert _live_pair(flow.database)[:3] == (SEAT_CELL, 6, "ready")
    package = flow.database.execute(
        "SELECT r.role FROM seat_package_bindings AS p JOIN role_package_snapshots "
        "AS r ON r.content_hash = p.content_hash WHERE p.seat_id = ? "
        "AND p.generation = ?",
        (SEAT_CELL, 6),
    ).fetchone()
    assert package is not None and package["role"] == "merger"
    assert "reviewer_seat.rotated" in _event_types(flow.database, sequence)

    assert _merger_status(repo) == "adopted | identity matches"
    context = _cli(repo, "review-context", "--session", REVIEWER_SESSION, "--json")
    assert context.exit_code == 0, context.output
    assert (_json(context)["thread_id"], _json(context)["generation"]) == (SEAT_CELL, 6)
    # submit-review's pair-readiness check (review_intake): the ready
    # pair names exactly the channel a verdict will be submitted under.
    assert flow.teams is not None
    flow.teams.resolve(PROJECT, sol_thread_id=SEAT_CELL, sol_generation=6)

    # Replay: the identical command reports the same result, zero writes.
    settled = _everything(flow.database)
    replay = _seat(repo, "rotate")
    assert replay.exit_code == 0, replay.output
    assert _json(replay)["generation"] == 6
    assert _everything(flow.database) == settled


@pytest.mark.parametrize(
    ("arguments", "reason"),
    [
        ({"generation": 4}, "seat_generation_stale"),
        ({"session": "deadbeef-0000-4000-8000-000000000000"}, "seat_unbound"),
        ({"action": "bind"}, "stale_channel"),
    ],
)
def test_rotate_and_bind_refusals_write_nothing(
    repo: tuple[Path, Path],
    flow: SeatShapedFlow,
    arguments: dict[str, Any],
    reason: str,
) -> None:
    """A stale expected generation, an unregistered session, and ``bind``
    against a project that already has a channel (every live project:
    ``rotate`` is the supported move)."""

    assert _register(repo).exit_code == 0
    before = _everything(flow.database)

    result = _seat(repo, arguments.pop("action", "rotate"), **arguments)

    assert result.exit_code == 1, result.output
    assert _json(result)["refused"] == reason
    assert _everything(flow.database) == before


def _run_clear(repo: tuple[Path, Path], clear: str, **values: str) -> Any:
    """Run a refusal's rendered ``clear`` exactly as printed, with its
    ``<placeholder>``s filled in -- the INFRA-561 proof that the clear a
    refusal names really is the command that clears it."""

    for name, value in values.items():
        clear = clear.replace(f"<{name}>", value)
    assert "<" not in clear, clear
    words = shlex.split(clear)
    assert words[0] == "hermes-orchestrator"
    return _cli(repo, *words[1:], "--json")


def test_seat_unbound_clears_by_the_register_command_it_names(
    repo: tuple[Path, Path], flow: SeatShapedFlow
) -> None:
    """INFRA-561 correction b433f4cd packet 1: an unregistered session's
    rotate names ``reviewer-seat register``, the only command that creates
    the binding; running it clears the refusal and the rotate proceeds."""

    refused = _seat(repo, "rotate")

    assert refused.exit_code == 1, refused.output
    payload = _json(refused)
    assert payload["refused"] == "seat_unbound"
    clear = payload["refusal"]["clear"]
    assert "reviewer-seat register" in clear

    cleared = _run_clear(
        repo,
        clear,
        project=PROJECT,
        session=REVIEWER_SESSION,
        profile=REVIEWER_PROFILE,
    )

    assert cleared.exit_code == 0, cleared.output
    assert _json(cleared)["created"] is True
    assert "refusal" not in _json(cleared)
    rotated = _seat(repo, "rotate")
    assert rotated.exit_code == 0, rotated.output
    assert "refused" not in _json(rotated)


def test_seat_generation_stale_clears_by_re_reading_the_active_generation(
    repo: tuple[Path, Path], flow: SeatShapedFlow
) -> None:
    """The clear is a retry: the refusal detail names the seat's active
    generation, and re-running the same command with it succeeds -- the
    code is not raised again."""

    assert _register(repo).exit_code == 0

    refused = _seat(repo, "rotate", generation=4)

    payload = _json(refused)
    assert payload["refused"] == "seat_generation_stale"
    assert payload["refusal"]["clear"].startswith("retry after ")
    assert "reviewer-seat register|bind|rotate" in payload["refusal"]["clear"]
    active = int(payload["detail"].split("bound at generation ")[1].split(",")[0])
    assert active == 1

    rotated = _seat(repo, "rotate", generation=active)

    assert rotated.exit_code == 0, rotated.output
    assert "refused" not in _json(rotated)


def test_rotate_refuses_the_builder_session_and_the_builder_account(
    repo: tuple[Path, Path], flow: SeatShapedFlow
) -> None:
    # A reviewer binding created outside ``register`` on the Builder's
    # own account: held to the same separation rule.
    with flow.database.transaction() as connection:
        connection.execute(
            "INSERT INTO worker_bindings(binding_id, cell_id, generation, "
            "session_id, profile_alias, state, bound_at) "
            "VALUES ('wb-shared', 'cell-shared', 1, ?, ?, 'active', ?)",
            (REVIEWER_SESSION_2, BUILDER_PROFILE, NOW_ISO),
        )
    before = _everything(flow.database)

    own_cell = _seat(repo, "rotate", session=BUILDER_SESSION)
    shared = _seat(repo, "rotate", session=REVIEWER_SESSION_2)

    assert _json(own_cell)["refused"] == "self_review_refused"
    assert _json(shared)["refused"] == "builder_profile_shared"
    assert (own_cell.exit_code, shared.exit_code) == (1, 1)
    assert _everything(flow.database) == before


def test_a_stale_pair_member_rolls_the_whole_rotation_back(
    repo: tuple[Path, Path], flow: SeatShapedFlow
) -> None:
    """The pair names a reviewer member that is neither the channel the
    rotation starts from nor nothing: the pair refuses, and the channel
    move, the package binding and the requeue on the same transaction
    are rolled back with it."""

    assert _register(repo).exit_code == 0
    with flow.database.transaction() as connection:
        connection.execute(
            "UPDATE project_teams SET sol_generation = 4 "
            "WHERE project_key = ? AND state = 'ready'",
            (PROJECT,),
        )
    before = _everything(flow.database)

    result = _seat(repo, "rotate")

    assert result.exit_code == 1, result.output
    assert _json(result)["refused"] == "stale_member"
    assert _everything(flow.database) == before
    assert _channel(flow.database)[:2] == (CODEX_THREAD, CODEX_GENERATION)


def test_two_connections_rotating_have_one_winner(
    repo: tuple[Path, Path], flow: SeatShapedFlow, settings: Settings
) -> None:
    """Two seats race from the same Codex channel on two connections:
    the write lock serializes them, one commits, the other finds neither
    its expected channel nor its own result."""

    from hermes_orchestrator.agent_seat_port import SeatRef
    from hermes_orchestrator.codex_merger import StaleChannelError
    from hermes_orchestrator.reviewer_channel_store import SeatReviewerChannels

    assert _register(repo).exit_code == 0
    with flow.database.transaction() as connection:
        connection.execute(
            "INSERT INTO worker_bindings(binding_id, cell_id, generation, "
            "session_id, profile_alias, state, bound_at) "
            "VALUES ('wb-rival', 'cell-rival', 1, ?, 'max-c', 'active', ?)",
            (REVIEWER_SESSION_2, NOW_ISO),
        )
    path = repo[1] / "state.db"
    barrier = threading.Barrier(2)
    outcomes: dict[str, str] = {}

    def _attempt(cell: str, session: str) -> None:
        database = Database.open(path)
        try:
            channels = SeatReviewerChannels(
                database=database,
                projects={PROJECT: settings.projects[PROJECT]},
                merger_binding=lambda key: settings.roles.resolve(key, "merger"),
            )
            barrier.wait(timeout=10)
            try:
                channels.rotate_seat(
                    PROJECT,
                    expected_thread_id=CODEX_THREAD,
                    expected_generation=CODEX_GENERATION,
                    seat_ref=SeatRef(
                        "claude-code", PROJECT, "merger", cell, 1, session
                    ),
                )
                outcomes[cell] = "rotated"
            except StaleChannelError:
                outcomes[cell] = "stale_channel"
        finally:
            database.close()

    threads = [
        threading.Thread(target=_attempt, args=(SEAT_CELL, REVIEWER_SESSION)),
        threading.Thread(target=_attempt, args=("cell-rival", REVIEWER_SESSION_2)),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)

    assert sorted(outcomes.values()) == ["rotated", "stale_channel"]
    assert _channel(flow.database)[1:3] == (6, "ready")
    # The race above is the channel store's own compare-and-swap (what
    # two ``reviewer-seat rotate`` processes serialize on). Through the
    # CLI afterwards: the loser would now be rotating AWAY from the
    # winner while the pair still names the Codex member, so the pair
    # refuses it with zero writes; the winner's replay converges the
    # pair onto the channel it won.
    winner = next(cell for cell, outcome in outcomes.items() if outcome == "rotated")
    sessions = {SEAT_CELL: REVIEWER_SESSION, "cell-rival": REVIEWER_SESSION_2}
    loser = next(cell for cell in sessions if cell != winner)
    before = _everything(flow.database)

    refused = _seat(repo, "rotate", session=sessions[loser])

    assert refused.exit_code == 1, refused.output
    assert _json(refused)["refused"] == "stale_member"
    assert _everything(flow.database) == before

    converged = _seat(repo, "rotate", session=sessions[winner])

    assert converged.exit_code == 0, converged.output
    assert _channel(flow.database)[:3] == (winner, 6, "ready")
    assert _live_pair(flow.database)[:3] == (winner, 6, "ready")


def test_rotate_resumes_a_replacing_channel_and_converges_the_pair(
    repo: tuple[Path, Path], flow: SeatShapedFlow
) -> None:
    """Crash/resume. (a) An older runtime's two-step rotation died after
    ``begin_replacement``: the channel is ``replacing`` and the pair
    still names the Codex thread. (b) An older runtime's rotation
    committed the channel move but never re-bound the pair. The same
    command converges both, including the team."""

    assert _register(repo).exit_code == 0
    with flow.database.transaction() as connection:
        connection.execute(
            "UPDATE reviewer_channels SET state = 'replacing' WHERE project_key = ?",
            (PROJECT,),
        )

    resumed = _seat(repo, "rotate")

    assert resumed.exit_code == 0, resumed.output
    assert _channel(flow.database) == (SEAT_CELL, 6, "ready", True)
    assert _live_pair(flow.database)[:3] == (SEAT_CELL, 6, "ready")

    # (b): put the pair back on the Codex member, as if only the channel
    # half of that rotation had ever been written.
    with flow.database.transaction() as connection:
        connection.execute(
            "UPDATE project_teams SET sol_thread_id = ?, sol_generation = ? "
            "WHERE project_key = ? AND state = 'ready'",
            (CODEX_THREAD, CODEX_GENERATION, PROJECT),
        )
    channel_before = _everything(flow.database)["reviewer_channels"]

    converged = _seat(repo, "rotate")

    assert converged.exit_code == 0, converged.output
    assert _everything(flow.database)["reviewer_channels"] == channel_before
    assert _live_pair(flow.database)[:3] == (SEAT_CELL, 6, "ready")
    assert _merger_status(repo) == "adopted | identity matches"


# -- 2. wakes the Codex binding held ------------------------------------------


@pytest.mark.parametrize("held", ["delivered", "claimed", "dispatched"])
def test_rotate_hands_a_codex_held_wake_to_the_seat_exactly_once(
    repo: tuple[Path, Path], flow: SeatShapedFlow, held: str
) -> None:
    async def _stage() -> str:
        emitted = await _emit(flow, "ENG-10", SHA_A, 15)
        return str(emitted.event.event_id)

    event_id = asyncio.run(_stage())
    # The emit itself met an unbound seat; this test is about the wake
    # the Codex binding holds, so that action is resolved up front.
    with flow.database.transaction() as connection:
        connection.execute(
            "UPDATE operator_decisions SET status = 'approved', answer = 'retry'"
        )
    _hold_by_codex(flow.database, event_id, state=held)
    assert _register(repo).exit_code == 0
    sequence = _last_sequence(flow.database)

    assert _seat(repo, "rotate").exit_code == 0

    wake = _wake(flow.database, event_id)
    assert wake["state"] == "pending"
    for column in (
        "thread_id",
        "generation",
        "claim_token",
        "claim_expires_at",
        "dispatch_key",
        "dispatch_thread_id",
        "dispatch_generation",
        "admission_kind",
        "admission_proof_json",
    ):
        assert wake[column] is None, column
    requeued = [
        json.loads(str(row["payload_json"]))
        for row in flow.database.execute(
            "SELECT payload_json FROM events WHERE sequence > ? "
            "AND event_type = 'wake.requeued_for_seat_rotation'",
            (sequence,),
        ).fetchall()
    ]
    assert [(entry["event_id"], entry["prior_state"]) for entry in requeued] == [
        (event_id, held)
    ]

    asyncio.run(_tick(flow))
    asyncio.run(_tick(flow))

    assert _packets(flow.database) == [("published", SEAT_CELL, REVIEWER_SESSION)]
    dispatched = _wake(flow.database, event_id)
    assert (dispatched["dispatch_thread_id"], dispatched["dispatch_generation"]) == (
        SEAT_CELL,
        6,
    )


def _insert_verdict(
    database: Database,
    event_id: str,
    issue_id: str,
    sha: str,
    *,
    thread_id: str,
    generation: int,
    state: str,
) -> None:
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO submitted_verdicts(event_id, project_key, issue_id, "
            "candidate_sha, reviewed_thread_id, reviewed_generation, "
            "verdict_json, state, created_at, updated_at) VALUES "
            "(?, ?, ?, ?, ?, ?, '{}', ?, ?, ?)",
            (
                event_id,
                PROJECT,
                issue_id,
                sha,
                thread_id,
                generation,
                state,
                NOW_ISO,
                NOW_ISO,
            ),
        )


@pytest.mark.parametrize("settled_by", ["settled_verdict", "review", "settlement"])
def test_rotate_leaves_an_admitted_or_settled_wake_alone_and_reports_the_admitted(
    repo: tuple[Path, Path], flow: SeatShapedFlow, settled_by: str
) -> None:
    async def _stage() -> tuple[str, str]:
        first = await _emit(flow, "ENG-10", SHA_A, 15)
        second = await _emit(flow, "ENG-11", SHA_B, 16)
        return str(first.event.event_id), str(second.event.event_id)

    admitted_id, settled_id = asyncio.run(_stage())
    _hold_by_codex(flow.database, settled_id, state="delivered")
    with flow.database.transaction() as connection:
        connection.execute(
            "UPDATE wake_deliveries SET state = 'admitted', thread_id = ?, "
            "generation = ? WHERE event_id = ?",
            (CODEX_THREAD, CODEX_GENERATION, admitted_id),
        )
        if settled_by == "review":
            connection.execute(
                "INSERT INTO reviews(review_id, project_key, issue_id, event_id, "
                "repository, branch, pr_number, reviewed_sha, state, created_at, "
                "updated_at) VALUES ('rev-1', ?, 'ENG-11', ?, ?, "
                "'feature/eng-11', 16, ?, 'approved', ?, ?)",
                (PROJECT, settled_id, REPOSITORY, SHA_B, NOW_ISO, NOW_ISO),
            )
        elif settled_by == "settlement":
            connection.execute(
                "INSERT INTO merge_settlements(settlement_id, project_key, "
                "issue_id, event_id, repository, branch, pr_number, base_sha, "
                "candidate_sha, thread_id, thread_generation, manifest_version, "
                "path, state, created_at, updated_at) VALUES ('set-1', ?, "
                "'ENG-11', ?, ?, 'feature/eng-11', 16, ?, ?, ?, ?, 1, 'guarded', "
                "'recorded', ?, ?)",
                (
                    PROJECT,
                    settled_id,
                    REPOSITORY,
                    "4" * 40,
                    SHA_B,
                    CODEX_THREAD,
                    CODEX_GENERATION,
                    NOW_ISO,
                    NOW_ISO,
                ),
            )
    if settled_by == "settled_verdict":
        _insert_verdict(
            flow.database,
            settled_id,
            "ENG-11",
            SHA_B,
            thread_id=CODEX_THREAD,
            generation=CODEX_GENERATION,
            state="settled",
        )
    assert _register(repo).exit_code == 0
    before = [tuple(row) for row in _everything(flow.database)["wake_deliveries"]]
    verdicts = _everything(flow.database)["submitted_verdicts"]

    rotated = _seat(repo, "rotate")

    assert rotated.exit_code == 0, rotated.output
    assert _everything(flow.database)["wake_deliveries"] == before
    assert _everything(flow.database)["submitted_verdicts"] == verdicts
    # The admitted wake is settlement's; the operator is shown it.
    assert _json(rotated)["admitted_unsettled_event_ids"] == [admitted_id]


def test_rotate_requeues_a_delivered_wake_whose_verdict_was_never_settled(
    repo: tuple[Path, Path],
    flow: SeatShapedFlow,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """The first seat fetched the packet, the tick admitted it
    (``delivered``), and its verdict row was persisted but never settled
    (a crash in between, or an approval parked on an occupied PR slot).
    The seat is then replaced. The rotation hands the wake to the new
    seat all the same: one packet on the next tick -- the lingering
    ``submitted`` row blocks neither the release nor the new seat's
    ``submit-review``, which supersedes it and settles."""

    import hermes_orchestrator.cli as cli_module

    _lease(flow.database, "ENG-10")
    ready = _candidate_ready(repo, flow, monkeypatch, "ENG-10", SHA_A, 15)
    assert ready.exit_code == 0, ready.output
    event_id = _json(ready)["event_id"]
    assert _register(repo).exit_code == 0
    assert _seat(repo, "rotate").exit_code == 0
    asyncio.run(_tick(flow))
    context = _json(
        _cli(repo, "review-context", "--session", REVIEWER_SESSION, "--json")
    )
    fetched = _cli(
        repo,
        "packet-fetch",
        "--session",
        REVIEWER_SESSION,
        "--packet",
        context["pending_packet"],
        "--json",
    )
    assert fetched.exit_code == 0, fetched.output
    asyncio.run(_tick(flow))
    held = _wake(flow.database, event_id)
    assert (held["state"], held["thread_id"], held["generation"]) == (
        "delivered",
        SEAT_CELL,
        6,
    )
    assert held["admission_kind"] == "channel_receipt"
    _insert_verdict(
        flow.database,
        event_id,
        "ENG-10",
        SHA_A,
        thread_id=SEAT_CELL,
        generation=6,
        state="submitted",
    )

    # The reviewing session restarts: a new session takes the seat.
    # INFRA-494: register itself rebinds the stale channel in the same
    # transaction, so the watermark is taken before it -- the
    # ``reviewer_seat.rotated`` event this test proves may now be
    # register's own write rather than the explicit rotate below.
    sequence = _last_sequence(flow.database)
    swapped = _register(
        repo, session=REVIEWER_SESSION_2, extra=("--expected-generation", "1")
    )
    assert swapped.exit_code == 0, swapped.output
    rotated = _seat(repo, "rotate", session=REVIEWER_SESSION_2, generation=2)

    assert rotated.exit_code == 0, rotated.output
    assert _json(rotated)["generation"] == 7
    assert _json(rotated)["admitted_unsettled_event_ids"] == []
    (journaled,) = [
        json.loads(str(row["payload_json"]))
        for row in flow.database.execute(
            "SELECT payload_json FROM events WHERE sequence > ? "
            "AND event_type = 'reviewer_seat.rotated'",
            (sequence,),
        ).fetchall()
    ]
    assert journaled["requeued_event_ids"] == [event_id]
    requeued = _wake(flow.database, event_id)
    assert (requeued["state"], requeued["thread_id"], requeued["admission_kind"]) == (
        "pending",
        None,
        None,
    )

    # Exactly one packet to the new seat, however often the tick runs,
    # with the stale ``submitted`` row still lying there.
    asyncio.run(_tick(flow))
    asyncio.run(_tick(flow))
    assert _packets(flow.database) == [
        ("received", SEAT_CELL, REVIEWER_SESSION),
        ("published", SEAT_CELL, REVIEWER_SESSION_2),
    ]
    context = _json(
        _cli(repo, "review-context", "--session", REVIEWER_SESSION_2, "--json")
    )
    fetched = _cli(
        repo,
        "packet-fetch",
        "--session",
        REVIEWER_SESSION_2,
        "--packet",
        context["pending_packet"],
        "--json",
    )
    assert fetched.exit_code == 0, fetched.output
    candidate = _json(
        _cli(repo, "review-context", "--session", REVIEWER_SESSION_2, "--json")
    )
    verdict_path = tmp_path / "verdict.json"
    verdict_path.write_text(
        flow.verdict(SHA_A, candidate["branch"], 15, defect=True), encoding="utf-8"
    )
    composed = flow.flow()
    monkeypatch.setattr(cli_module, "_open_merge_flow", lambda *_args: composed)

    settled = _cli(
        repo,
        "submit-review",
        "--project",
        PROJECT,
        "--issue",
        "ENG-10",
        "--event",
        event_id,
        "--candidate-sha",
        SHA_A,
        "--thread",
        SEAT_CELL,
        "--generation",
        "7",
        "--verdict",
        str(verdict_path),
    )

    assert settled.exit_code == 0, settled.output
    assert _wake(flow.database, event_id)["state"] == "completed"
    verdict_row = flow.database.execute(
        "SELECT reviewed_thread_id, reviewed_generation, state "
        "FROM submitted_verdicts WHERE event_id = ?",
        (event_id,),
    ).fetchone()
    assert tuple(verdict_row) == (SEAT_CELL, 7, "settled")
    (correction,) = flow.outbox.pending(PROJECT)
    assert correction.issue_id == "ENG-10"


# -- 4. the pending seat_unbound coordinator action ---------------------------


def test_rotate_resolves_the_seat_unbound_action_and_the_next_tick_delivers(
    repo: tuple[Path, Path], flow: SeatShapedFlow
) -> None:
    """The normal flip order. The candidate is submitted while the
    channel still names the Codex thread: delivery refuses
    ``seat_unbound`` and files ONE coordinator action, and every later
    attempt refuses ``coordinator_action_pending``. ``reviewer-seat
    rotate`` cures the cause and resolves exactly that decision in its
    own transaction; the next daemon tick dispatches one packet."""

    async def _stage() -> Any:
        return await _emit(flow, "ENG-10", SHA_A, 15)

    emitted = asyncio.run(_stage())
    event_id = str(emitted.event.event_id)
    assert emitted.delivery.reason == "seat_unbound"
    assert _decisions(flow.database) == [("pending", "merger", event_id)]
    # An unrelated pending decision of another kind, and a Merger action
    # for a blocker no seat operation cures: both must be left alone.
    from hermes_orchestrator.coordinator_actions import (
        CoordinatorActionRequest,
        request_coordinator_action,
    )
    from hermes_orchestrator.lead_wakes import LeadTerminalWakes
    from hermes_orchestrator.operator_decisions import OperatorDecisions

    for role, blocker, work in (
        ("merger", "manifest_invalid", "evt-other"),
        ("builder", "graph_unavailable", "ENG-77"),
    ):
        request_coordinator_action(
            flow.database,
            decisions=OperatorDecisions(flow.database),
            inbox_wakes=LeadTerminalWakes(database=flow.database, events=flow.events),
            events=flow.events,
            request=CoordinatorActionRequest(
                project_key=PROJECT,
                issue_id="ENG-77",
                requesting_role=role,
                cell_id=FLOW_SEAT,
                session_id=BUILDER_SESSION,
                blocker_code=blocker,
                detail="unrelated",
                work_ref=work,
                suggested_next_action="unrelated",
            ),
        )

    # Registering alone leaves the channel on the Codex thread: nothing
    # is cured, and the tick still has nothing it may deliver.
    registered = _register(repo)
    assert _json(registered)["resolved_decisions"] == []
    asyncio.run(_tick(flow))
    held = _everything(flow.database)
    asyncio.run(_tick(flow))
    assert _everything(flow.database) == held
    assert _packets(flow.database) == []
    sequence = _last_sequence(flow.database)

    rotated = _seat(repo, "rotate")

    assert rotated.exit_code == 0, rotated.output
    (decision_id,) = _json(rotated)["resolved_decisions"]
    assert _decisions(flow.database) == [
        ("approved", "merger", event_id),
        ("pending", "merger", "evt-other"),
        ("pending", "builder", "ENG-77"),
    ]
    resolved = [
        json.loads(str(row["payload_json"])) | {"aggregate_id": row["aggregate_id"]}
        for row in flow.database.execute(
            "SELECT aggregate_id, payload_json FROM events WHERE sequence > ? "
            "AND event_type = 'coordinator_action.resolved'",
            (sequence,),
        ).fetchall()
    ]
    assert resolved == [
        {
            "project_key": PROJECT,
            "issue_id": "ENG-10",
            "requesting_role": "merger",
            "status": "approved",
            "work_ref": event_id,
            "blocker_code": "seat_unbound",
            "resolved_by": "reviewer-seat rotate",
            "aggregate_id": decision_id,
        }
    ]

    # Delivery resumes on the next tick with no operator step, once.
    asyncio.run(_tick(flow))
    asyncio.run(_tick(flow))
    assert _packets(flow.database) == [("published", SEAT_CELL, REVIEWER_SESSION)]

    # Replay of the rotate: nothing left to cure, nothing written.
    settled = _everything(flow.database)
    replay = _seat(repo, "rotate")
    assert _json(replay)["resolved_decisions"] == []
    assert _everything(flow.database) == settled


def test_a_refused_rotate_resolves_no_decision(
    repo: tuple[Path, Path], flow: SeatShapedFlow
) -> None:
    async def _stage() -> Any:
        return await _emit(flow, "ENG-10", SHA_A, 15)

    asyncio.run(_stage())
    assert _register(repo).exit_code == 0
    before = _everything(flow.database)

    refused = _seat(repo, "rotate", generation=9)

    assert _json(refused)["refused"] == "seat_generation_stale"
    assert _everything(flow.database) == before
    assert [status for status, _role, _scope in _decisions(flow.database)] == [
        "pending"
    ]


# -- 5. candidate-ready / candidate submit for a seat-routed project ----------


def _lease(database: Database, issue_id: str) -> None:
    """The live worktree lease ``candidate-ready`` resolves its lane from."""

    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO worktree_leases(lease_id, project_key, issue_id, "
            "repo_path, path, branch, remote, state, acquired_at, updated_at) "
            "VALUES (?, ?, ?, '/repo', ?, ?, 'origin', 'active', ?, ?)",
            (
                f"lease-{issue_id}",
                PROJECT,
                issue_id,
                f"/worktrees/{issue_id}",
                f"feature/{issue_id.lower()}",
                NOW_ISO,
                NOW_ISO,
            ),
        )


def _candidate_ready(
    repo: tuple[Path, Path],
    harness: SeatShapedFlow,
    monkeypatch: pytest.MonkeyPatch,
    issue_id: str,
    sha: str,
    pr_number: int,
) -> Any:
    """``hermes-orchestrator candidate-ready`` through ``cli.main`` over
    the harness's real seat flow. Only the git checkout is doubled: this
    harness stages a candidate through its git double, not a leased
    worktree, so ``emit`` runs without the lane argument."""

    import hermes_orchestrator.cli as cli_module

    harness.stage(issue_id, sha, pr_number=pr_number)
    composed = harness.flow()
    real_emitter = harness.emitter

    class _Emitter:
        async def emit(self, project_key: str, issue: str, **kwargs: Any) -> Any:
            kwargs.pop("resolved_lane")
            return await real_emitter.emit(project_key, issue, **kwargs)

    composed.emitter = _Emitter()  # type: ignore[assignment]
    monkeypatch.setattr(cli_module, "_open_merge_flow", lambda *_args: composed)
    return _cli(
        repo,
        "candidate-ready",
        issue_id,
        "--project",
        PROJECT,
        "--verified",
        "uv run pytest -q=passed",
        "--json",
    )


def test_candidate_ready_reports_each_seat_handoff_outcome_and_exits_zero(
    repo: tuple[Path, Path],
    flow: SeatShapedFlow,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from hermes_orchestrator.duo_check import (
        SEAT_HANDOFF_DISPATCHED,
        SEAT_HANDOFF_WAITING,
        _merger_is_seat,
        candidate_handoff_checks,
    )

    _lease(flow.database, "ENG-10")
    _lease(flow.database, "ENG-11")
    assert _merger_is_seat(flow.database, PROJECT) is False

    # 1. No seat yet (the channel still names the Codex thread): the wake
    # is registered and held by the typed wait.
    waiting = _candidate_ready(repo, flow, monkeypatch, "ENG-10", SHA_A, 15)

    assert waiting.exit_code == 0, waiting.output
    first = _json(waiting)
    assert (first["delivered"], first["delivery_reason"]) == (False, "seat_unbound")
    assert (first["handoff_verified"], first["handoff_outcome"]) == (
        True,
        SEAT_HANDOFF_WAITING,
    )
    event_a = first["event_id"]

    # 2. The seat is registered and rotated in; the tick dispatches A. A
    # replayed submission of A reads "dispatched".
    assert _register(repo).exit_code == 0
    assert _seat(repo, "rotate").exit_code == 0
    assert _merger_is_seat(flow.database, PROJECT) is True
    asyncio.run(_tick(flow))
    dispatched = _candidate_ready(repo, flow, monkeypatch, "ENG-10", SHA_A, 15)

    assert dispatched.exit_code == 0, dispatched.output
    assert _json(dispatched)["event_id"] == event_a
    assert _json(dispatched)["handoff_outcome"] == SEAT_HANDOFF_DISPATCHED
    assert "Handoff verified" not in dispatched.stdout  # JSON mode: no prose
    assert _packets(flow.database) == [("published", SEAT_CELL, REVIEWER_SESSION)]

    # 3. A second candidate is queued behind the one-at-a-time holder.
    queued = _candidate_ready(repo, flow, monkeypatch, "ENG-11", SHA_B, 16)

    assert queued.exit_code == 0, queued.output
    second = _json(queued)
    assert second["handoff_outcome"] == f"queued behind {event_a}"
    assert second["delivered"] is False
    assert len(_packets(flow.database)) == 1
    submitted, admitted = candidate_handoff_checks(
        flow.database,
        project_key=PROJECT,
        issue_id="ENG-11",
        candidate_sha=SHA_B,
        seat_routed=True,
    )
    # duo-check stays honest: queued is a verified handoff, not an
    # admission.
    assert (submitted.status, admitted.status) == ("PASS", "FAIL")
    assert admitted.evidence is not None
    assert admitted.evidence["handoff_outcome"] == f"queued behind {event_a}"

    # 4. The Reviewer fetches A and the tick commits its admission.
    context = _json(
        _cli(repo, "review-context", "--session", REVIEWER_SESSION, "--json")
    )
    fetched = _cli(
        repo,
        "packet-fetch",
        "--session",
        REVIEWER_SESSION,
        "--packet",
        context["pending_packet"],
        "--json",
    )
    assert fetched.exit_code == 0, fetched.output
    asyncio.run(_tick(flow))
    admitted_replay = _candidate_ready(repo, flow, monkeypatch, "ENG-10", SHA_A, 15)

    assert admitted_replay.exit_code == 0, admitted_replay.output
    assert _json(admitted_replay)["handoff_outcome"] == "admitted"
    assert _wake(flow.database, event_a)["admission_kind"] == "channel_receipt"


def test_candidate_ready_exits_one_for_a_real_seat_handoff_failure(
    repo: tuple[Path, Path],
    flow: SeatShapedFlow,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The seat is bound and nothing holds it, yet the packet write
    fails: the wake is registered but neither dispatched, queued nor
    waiting for a seat -- a real failure, exit 1, outcome ``null``."""

    _lease(flow.database, "ENG-10")
    assert _register(repo).exit_code == 0
    assert _seat(repo, "rotate").exit_code == 0

    def _broken(*args: object, **kwargs: object) -> None:
        raise RuntimeError("seat packet store unavailable")

    monkeypatch.setattr(flow.seat_port, "deliver", _broken)

    result = _candidate_ready(repo, flow, monkeypatch, "ENG-10", SHA_A, 15)

    assert result.exit_code == 1, result.output
    payload = _json(result)
    assert payload["delivery_reason"] == "seat_delivery_failed"
    assert (payload["handoff_verified"], payload["handoff_outcome"]) == (False, None)
    # The submission itself is complete; it is the handoff that failed.
    assert [check["status"] for check in payload["handoff_checks"]] == ["PASS", "FAIL"]
    assert _packets(flow.database) == []


# -- 6. the runbook, executed literally ---------------------------------------

RUNBOOK = Path(__file__).parent.parent / "docs/operations/reviewer-seat.md"


def _runbook_commands() -> list[list[str]]:
    """Every ``hermes-orchestrator`` command block of the runbook's
    "The flip procedure" section, in document order, as argument lists
    (backslash continuations joined, placeholders left in place)."""

    import re
    import shlex

    text = RUNBOOK.read_text(encoding="utf-8")
    section = text.split("\n## The flip procedure\n", 1)[1].split("\n## ", 1)[0]
    commands: list[list[str]] = []
    for block in re.findall(r"```bash\n(.*?)```", section, flags=re.DOTALL):
        words = shlex.split(block.replace("\\\n", " "))
        assert words[0] == "hermes-orchestrator", block
        commands.append(words[1:])
    return commands


def test_the_runbook_states_the_gate_rollout_and_who_clears_a_blocked_seat() -> None:
    """Reviewer correction 7aab5ce7 (packet 1): the runbook must say the
    two things an operator cannot derive from the code -- how to gate a
    Reviewer on a profile ``config/profiles.yaml`` does not list, and
    that a fully blocked review seat cannot run its own clearing command.
    """

    section = (
        RUNBOOK.read_text(encoding="utf-8")
        .split("\n## The Ponytail review gate on a Claude Reviewer seat\n", 1)[1]
        .split("\n## ", 1)[0]
    )

    # (a) the rollout for a hand-launched Reviewer outside profiles.yaml.
    assert "does not list" in section
    for step in (
        "add that\nalias and its `config_dir` to `config/profiles.yaml` first",
        "`hermes-orchestrator hooks-install`",
        "hooks-verify --profile ALIAS",
    ):
        assert step in section, step
    # (b) the seat-bind refusal, with its typed reason.
    assert "`review_gate_missing`" in section
    # (c) who clears a fully blocked seat -- never the seat itself.
    assert "not the blocked seat" in section
    assert "`HARNESS_LANE_ROLE`\nunset" in section
    assert "exits 2, including `runtime-activate` itself" in section


def test_the_runbook_command_sequence_flips_a_codex_project_end_to_end(
    repo: tuple[Path, Path],
    flow: SeatShapedFlow,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """``docs/operations/reviewer-seat.md``, run as written.

    Start: a READY Codex channel at generation 5 with a candidate
    ``delivered`` to the Codex thread and no verdict (the live
    ``pr2-reboot`` shape), plus a second candidate submitted after the
    topology edit. End: the Claude seat has settled a
    ``corrections_required`` verdict on the first and been handed the
    second. Every Codex RPC client method raises (``_codex_is_gone``).
    """

    import hermes_orchestrator.cli as cli_module

    commands = _runbook_commands()
    assert [tuple(words[:2]) for words in commands] == [
        ("roles", "validate"),
        ("reviewer-seat", "register"),
        ("reviewer-seat", "rotate"),
        ("roles", "status"),
        ("review-context", "--session"),
        ("packet-fetch", "--session"),
        ("submit-review", "--project"),
    ]
    validate, register, rotate, status, context, fetch, submit = commands
    values = {
        "<project_key>": PROJECT,
        "<session-id>": REVIEWER_SESSION,
        "<profile-alias>": REVIEWER_PROFILE,
    }

    def _run(words: list[str]) -> Any:
        missing = [
            word for word in words if word.startswith("<") and word not in values
        ]
        assert not missing, missing
        return _cli(repo, *[values.get(word, word) for word in words])

    # -- the starting state --------------------------------------------------
    _lease(flow.database, "ENG-10")
    _lease(flow.database, "ENG-11")
    held = _candidate_ready(repo, flow, monkeypatch, "ENG-10", SHA_A, 15)
    assert held.exit_code == 0, held.output
    event_a = _json(held)["event_id"]
    pulls_a = (flow.github.open_pulls, dict(flow.github.full_pulls))
    # ... as the Codex thread left it: delivered at generation 5, no
    # verdict, and no coordinator action (Codex took the delivery).
    with flow.database.transaction() as connection:
        connection.execute("DELETE FROM lead_terminal_wakes")
        connection.execute("DELETE FROM operator_decisions")
    _hold_by_codex(flow.database, event_a, state="delivered")
    # A second candidate, submitted after the topology edit and before
    # any seat exists: a verified handoff. It is queued behind the held
    # one AND has no seat; the missing seat is what the operator must
    # fix, so that is the outcome named.
    queued = _candidate_ready(repo, flow, monkeypatch, "ENG-11", SHA_B, 16)
    assert queued.exit_code == 0, queued.output
    assert _json(queued)["delivery_reason"] == "candidate_queued"
    assert _json(queued)["handoff_outcome"] == "waiting for a Reviewer seat"
    event_b = _json(queued)["event_id"]
    flow.github.open_pulls = (*pulls_a[0], *flow.github.open_pulls)
    flow.github.full_pulls = {**pulls_a[1], **flow.github.full_pulls}
    assert _channel(flow.database) == (CODEX_THREAD, 5, "ready", True)

    # -- step 1: the topology is valid ---------------------------------------
    assert _run(validate).exit_code == 0

    # -- step 2: register ----------------------------------------------------
    registered = _run(register)
    assert registered.exit_code == 0, registered.output
    values["<seat-generation>"] = str(_json(registered)["generation"])
    assert _json(registered)["cell_id"] == SEAT_CELL

    # -- step 3: rotate ------------------------------------------------------
    rotated = _run(rotate)
    assert rotated.exit_code == 0, rotated.output
    assert (_json(rotated)["thread_id"], _json(rotated)["generation"]) == (SEAT_CELL, 6)
    assert _wake(flow.database, event_a)["state"] == "pending"
    assert _wake(flow.database, event_a)["thread_id"] is None

    # -- step 4: verify ------------------------------------------------------
    (merger,) = [
        role for role in _json(_run(status))["roles"] if role["kind"] == "merger"
    ]
    assert (merger["status"], merger["reason"]) == ("adopted", "identity matches")
    verified = _json(_run(context))
    assert (verified["thread_id"], verified["generation"]) == (SEAT_CELL, 6)
    assert verified["pending_packet"] is None
    values["<seat-cell>"] = verified["thread_id"]
    values["<channel-generation>"] = str(verified["generation"])

    # -- step 5: the Reviewer loop -------------------------------------------
    asyncio.run(_tick(flow))  # the daemon dispatches the requeued head
    asyncio.run(_tick(flow))
    assert _packets(flow.database) == [("published", SEAT_CELL, REVIEWER_SESSION)]
    values["<packet-id>"] = _json(_run(context))["pending_packet"]
    fetched = _run(fetch)
    assert fetched.exit_code == 0, fetched.output
    assert fetched.stdout.startswith("Harness Claude Merger contract ")
    assert event_a in fetched.stdout
    candidate = _json(_run(context))
    assert (candidate["event"], candidate["issue"], candidate["candidate_sha"]) == (
        event_a,
        "ENG-10",
        SHA_A,
    )
    verdict_path = tmp_path / "verdict.json"
    verdict_path.write_text(
        flow.verdict(SHA_A, candidate["branch"], 15, defect=True), encoding="utf-8"
    )
    values |= {
        "<issue_id>": candidate["issue"],
        "<event_id>": candidate["event"],
        "<candidate_sha>": candidate["candidate_sha"],
        "<verdict-file>": str(verdict_path),
    }
    composed = flow.flow()
    monkeypatch.setattr(cli_module, "_open_merge_flow", lambda *_args: composed)

    settled = _run(submit)

    assert settled.exit_code == 0, settled.output
    assert "corrections_required" in settled.stdout
    wake_a = _wake(flow.database, event_a)
    assert (wake_a["state"], wake_a["admission_kind"]) == (
        "completed",
        "channel_receipt",
    )
    verdict_row = flow.database.execute(
        "SELECT reviewed_thread_id, reviewed_generation, state "
        "FROM submitted_verdicts WHERE event_id = ?",
        (event_a,),
    ).fetchone()
    assert tuple(verdict_row) == (SEAT_CELL, 6, "settled")
    (correction,) = flow.outbox.pending(PROJECT)
    # INFRA-524 (INFRA-400 slice 3, state B): the label no longer varies
    # with the project's merger runtime (claude-code here); every fresh
    # correction mints the role-named spelling.
    assert (correction.source, correction.issue_id) == ("review", "ENG-10")
    # The queued candidate is handed to the seat next, with no operator
    # step: by the settle itself or by the following tick.
    asyncio.run(_tick(flow))
    asyncio.run(_tick(flow))
    assert _json(_run(context))["pending_packet"] is not None
    wake_b = _wake(flow.database, event_b)
    assert (wake_b["dispatch_thread_id"], wake_b["dispatch_generation"]) == (
        SEAT_CELL,
        6,
    )
    assert [state for state, _cell, _session in _packets(flow.database)] == [
        "received",
        "published",
    ]


# -- 7. INFRA-397: a GENUINELY admitted wake, reached through production ------


def _admit_through_production(
    repo: tuple[Path, Path],
    flow: SeatShapedFlow,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> str:
    """Leave the project with one wake that is really ``admitted``.

    Nothing here fabricates a state. ``candidate-ready`` emits, the
    rotation seats the Claude reviewer, the daemon tick delivers,
    ``packet-fetch`` and ``review-context`` are the seat's own reads, and
    ``submit-review`` approves. Admission happens where it always
    happens -- inside ``MergerTurnService._settle_wake``, behind the
    durable ``submitted_verdicts`` row -- and the very next settlement
    step, ``GitHub.discover_pull_request``, is made to fail once. That is
    the documented failure shape (``merger_turns.py``: "a GitHubError
    here propagates ... the submitted row stays 'submitted' and recovery
    resumes it"), and it is the ONLY way production reaches ``admitted``
    with an unsettled verdict.

    Returns the event id, with the wake ``admitted`` at ``(seat, 6)`` and
    its verdict row ``submitted`` at the same binding.
    """

    import hermes_orchestrator.cli as cli_module
    from hermes_orchestrator.github import GitHubError

    _lease(flow.database, "ENG-10")
    ready = _candidate_ready(repo, flow, monkeypatch, "ENG-10", SHA_A, 15)
    assert ready.exit_code == 0, ready.output
    event_id = str(_json(ready)["event_id"])
    assert _register(repo).exit_code == 0
    assert _seat(repo, "rotate").exit_code == 0
    asyncio.run(_tick(flow))
    context = _json(
        _cli(repo, "review-context", "--session", REVIEWER_SESSION, "--json")
    )
    fetched = _cli(
        repo,
        "packet-fetch",
        "--session",
        REVIEWER_SESSION,
        "--packet",
        context["pending_packet"],
        "--json",
    )
    assert fetched.exit_code == 0, fetched.output
    asyncio.run(_tick(flow))
    held = _wake(flow.database, event_id)
    assert (held["state"], held["thread_id"], held["generation"]) == (
        "delivered",
        SEAT_CELL,
        6,
    )
    candidate = _json(
        _cli(repo, "review-context", "--session", REVIEWER_SESSION, "--json")
    )
    verdict_path = tmp_path / "verdict.json"
    verdict_path.write_text(
        flow.verdict(SHA_A, candidate["branch"], 15), encoding="utf-8"
    )
    composed = flow.flow()
    monkeypatch.setattr(cli_module, "_open_merge_flow", lambda *_args: composed)
    # The first discovery is ``submit_review``'s own pre-persistence
    # eligibility read; the second is the settlement's, immediately after
    # admission. Only the second fails.
    discovered = flow.github.discover_pull_request(
        REPOSITORY, branch=candidate["branch"], head_sha=SHA_A
    )
    calls = {"n": 0}

    def _flaky(*_args: Any, **_kwargs: Any) -> Any:
        calls["n"] += 1
        if calls["n"] == 1:
            return discovered
        return GitHubError("GitHub pull-request read returned status 502")

    flow.github.discover_override = _flaky
    with pytest.raises(GitHubError):
        _cli(
            repo,
            "submit-review",
            "--project",
            PROJECT,
            "--issue",
            "ENG-10",
            "--event",
            event_id,
            "--candidate-sha",
            SHA_A,
            "--thread",
            SEAT_CELL,
            "--generation",
            "6",
            "--verdict",
            str(verdict_path),
        )
    flow.github.discover_override = None
    admitted = _wake(flow.database, event_id)
    assert (admitted["state"], admitted["thread_id"], admitted["generation"]) == (
        "admitted",
        SEAT_CELL,
        6,
    )
    assert tuple(
        flow.database.execute(
            "SELECT state, reviewed_thread_id, reviewed_generation "
            "FROM submitted_verdicts WHERE event_id = ?",
            (event_id,),
        ).fetchone()
    ) == ("submitted", SEAT_CELL, 6)
    return event_id


def test_rotate_never_touches_a_genuinely_admitted_wake_and_reports_it(
    repo: tuple[Path, Path],
    flow: SeatShapedFlow,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """``admitted`` is NOT "the Reviewer is reading the packet".

    Its only writer is ``CodexMerger.admit_wake``, reached only from
    ``MergerTurnService._settle_wake`` once a durable
    ``submitted_verdicts`` row exists -- so it means a SETTLEMENT IS IN
    FLIGHT, past the admission compare-and-swap and its durable binding.
    Requeueing it would race a settlement that never re-reads the wake
    state, re-offer a candidate about to be merged, and leave the new
    seat's ``submit-review`` refused on the verdict row's primary key.

    So the rotation leaves the whole row alone, journals no requeue, and
    names the event in ``admitted_unsettled_event_ids`` -- the report's
    real meaning: an in-flight settlement the rotation walked past. The
    managed lane's relaunch reads the same list from the same store and
    leaves the same row alone (``tests/test_review_seat_lane.py::
    test_an_admitted_wake_is_named_in_the_relaunch_event``).
    """

    event_id = _admit_through_production(repo, flow, monkeypatch, tmp_path)
    before = tuple(_wake(flow.database, event_id))
    verdicts = _everything(flow.database)["submitted_verdicts"]
    # INFRA-494: register itself now rebinds the channel onto the
    # replacement session in the same transaction (the channel is
    # seat-routed and stale), so the sequence watermark is taken BEFORE
    # register -- the ``reviewer_seat.rotated`` event it journals is
    # what this test is proving, whichever command actually commits it.
    sequence = _last_sequence(flow.database)
    swapped = _register(
        repo, session=REVIEWER_SESSION_2, extra=("--expected-generation", "1")
    )
    assert swapped.exit_code == 0, swapped.output

    rotated = _seat(repo, "rotate", session=REVIEWER_SESSION_2, generation=2)

    assert rotated.exit_code == 0, rotated.output
    assert _json(rotated)["generation"] == 7
    assert _json(rotated)["admitted_unsettled_event_ids"] == [event_id]
    assert tuple(_wake(flow.database, event_id)) == before
    assert _everything(flow.database)["submitted_verdicts"] == verdicts
    # INFRA-494: register's own compare-and-swap (``worker_binding.
    # retired``/``.bound``, ``reviewer_seat.registered``) now precedes
    # the channel rebind it performs in the same transaction
    # (``reviewer_seat.rotated``) -- the explicit ``reviewer-seat
    # rotate`` above finds the channel already on this seat and writes
    # nothing further.
    assert _event_types(flow.database, sequence) == [
        "worker_binding.retired",
        "worker_binding.bound",
        "reviewer_seat.registered",
        "reviewer_seat.rotated",
    ]
    (journaled,) = [
        json.loads(str(row["payload_json"]))
        for row in flow.database.execute(
            "SELECT payload_json FROM events WHERE sequence > ? "
            "AND event_type = 'reviewer_seat.rotated'",
            (sequence,),
        ).fetchall()
    ]
    assert journaled["requeued_event_ids"] == []


def test_the_rotated_seat_is_re_offered_the_in_flight_candidate_and_settles_it(
    repo: tuple[Path, Path],
    flow: SeatShapedFlow,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """INFRA-397's real question: the process that was settling is gone.

    The verdict was submitted and admitted by seat generation 6, and the
    seat was then replaced; the channel is at 7. Nothing finishes that
    settlement on its own, and that is DELIBERATE -- two independent Sol
    fences refuse, both so a RETIRED reviewer's approval can never merge:

    * ``MergerTurnService._settle_wake`` (``merger_turns.py``, Sol
      743338e2) compares the persisted submission's reviewed binding
      against the live ready channel and returns the non-settling
      ``stale_submission`` outcome;
    * behind it, ``ReviewService._stale_settlement_reason``
      (``reviews.py``, Sol 165f5ee6 packet 3) fences the durable
      ``merge_settlements`` row the same way.

    Both stay exactly as they are. The escape they both name -- "until a
    fresh generation-bound submission re-approves the candidate" -- is
    the supported clearing path, and what INFRA-397 adds is the only
    thing that was missing: the new seat is TOLD. One review packet is
    dispatched to the binding that is live now, carrying the reason; the
    seat fetches it, re-reviews, and its ``submit-review`` supersedes the
    stale row through ``_supersede_submission`` and settles the same
    event to a real merge. No requeue, no wake-state change, no fence
    touched.
    """

    import hermes_orchestrator.cli as cli_module

    event_id = _admit_through_production(repo, flow, monkeypatch, tmp_path)
    swapped = _register(
        repo, session=REVIEWER_SESSION_2, extra=("--expected-generation", "1")
    )
    assert swapped.exit_code == 0, swapped.output
    rotated = _seat(repo, "rotate", session=REVIEWER_SESSION_2, generation=2)
    assert rotated.exit_code == 0, rotated.output
    assert _json(rotated)["admitted_unsettled_event_ids"] == [event_id]
    assert _channel(flow.database)[1] == 7
    before = _everything(flow.database)
    wake_before = tuple(_wake(flow.database, event_id))
    sequence = _last_sequence(flow.database)

    # The production maintenance tick, on a freshly composed daemon --
    # exactly what runs with no App Server at all.
    asyncio.run(_tick(flow))

    # Exactly one new packet, addressed to the NEW session. The wake row
    # is byte-for-byte what it was -- still ``admitted``, still holding
    # its dispatch receipt and (for an aggregate member) its durable
    # ``stack_aggregate_*`` admission binding -- and so is the verdict
    # row; nothing was merged, and no fence was crossed.
    assert _changed(before, _everything(flow.database)) == {
        "seat_packets",
        "channel_events",
        "events",
    }
    assert tuple(_wake(flow.database, event_id)) == wake_before
    assert _wake(flow.database, event_id)["state"] == "admitted"
    assert _everything(flow.database)["submitted_verdicts"] == (
        before["submitted_verdicts"]
    )
    assert _packets(flow.database) == [
        ("received", SEAT_CELL, REVIEWER_SESSION),
        ("published", SEAT_CELL, REVIEWER_SESSION_2),
    ]
    assert _event_types(flow.database, sequence) == ["wake_admission.requested"]
    # Critique 2 M-1: the journal says what actually happened. This path
    # writes no dispatch receipt, and the wake's existing one still names
    # the RETIRED binding, so it must not claim a redelivery under a
    # receipt; ``re_review`` is what distinguishes it.
    reoffer = json.loads(
        str(
            flow.database.scalar(
                "SELECT payload_json FROM events WHERE sequence > ? "
                "AND event_type = 'wake_admission.requested'",
                (sequence,),
            )
        )
    )
    assert (reoffer["re_review"], reoffer["redelivered_under_receipt"]) == (
        True,
        False,
    )
    assert flow.github.merge_calls == []

    # The new seat's own read now names the packet it must fetch.
    context = _json(
        _cli(repo, "review-context", "--session", REVIEWER_SESSION_2, "--json")
    )
    packet_id = context["pending_packet"]
    assert packet_id is not None

    # A second tick re-offers nothing: the dispatch key is a pure
    # function of (project, event, thread, generation, body), so the
    # port's own dedup makes it a zero-write no-op, and the settlement
    # behind it is still fenced.
    paced = _everything(flow.database)
    asyncio.run(_tick(flow))
    assert _changed(paced, _everything(flow.database)) == set()

    # The packet carries the candidate's identity at the LIVE generation
    # and says why it is being re-offered.
    fetched = _cli(
        repo, "packet-fetch", "--session", REVIEWER_SESSION_2, "--packet", packet_id
    )
    assert fetched.exit_code == 0, fetched.output
    assert fetched.stdout.startswith("Harness Claude Merger contract ")
    assert "re-review" in fetched.stdout.lower()
    assert f"event={event_id}" in fetched.stdout
    assert "generation=7" in fetched.stdout
    assert SHA_A in fetched.stdout

    # The clearing path, now reachable with no operator step at all.
    verdict_path = tmp_path / "reapproved.json"
    verdict_path.write_text(
        flow.verdict(SHA_A, "feature/eng-10", 15), encoding="utf-8"
    )
    settled = flow.flow()
    monkeypatch.setattr(cli_module, "_open_merge_flow", lambda *_args: settled)

    result = _cli(
        repo,
        "submit-review",
        "--project",
        PROJECT,
        "--issue",
        "ENG-10",
        "--event",
        event_id,
        "--candidate-sha",
        SHA_A,
        "--thread",
        SEAT_CELL,
        "--generation",
        "7",
        "--verdict",
        str(verdict_path),
    )

    assert result.exit_code == 0, result.output
    assert _wake(flow.database, event_id)["state"] == "completed"
    # ONE review row for the event, settled, superseded onto generation 7.
    assert (
        int(
            flow.database.scalar(
                "SELECT COUNT(*) FROM reviews WHERE event_id = ?", (event_id,)
            )
        )
        == 1
    )
    assert tuple(
        flow.database.execute(
            "SELECT state, reviewed_thread_id, reviewed_generation "
            "FROM submitted_verdicts WHERE event_id = ?",
            (event_id,),
        ).fetchone()
    ) == ("settled", SEAT_CELL, 7)
    assert [str(row["state"]) for row in flow.database.execute(
        "SELECT state FROM merge_settlements WHERE event_id = ?", (event_id,)
    ).fetchall()] == ["settled"]
    assert len(flow.github.merge_calls) == 1

    # The retired seat's own late submit is refused, zero-write.
    final = _everything(flow.database)
    late = _cli(
        repo,
        "submit-review",
        "--project",
        PROJECT,
        "--issue",
        "ENG-10",
        "--event",
        event_id,
        "--candidate-sha",
        SHA_A,
        "--thread",
        SEAT_CELL,
        "--generation",
        "6",
        "--verdict",
        str(verdict_path),
    )
    assert late.exit_code == 1, late.output
    assert _changed(final, _everything(flow.database)) == set()


def test_a_merely_slow_settlement_is_never_re_offered_to_its_own_seat(
    repo: tuple[Path, Path],
    flow: SeatShapedFlow,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """The double-review hazard, fenced: NO rotation, just a slow merge.

    The wake is ``admitted`` and its verdict is bound to the seat that is
    STILL the live one, so ``merger_turns._submission_binding_is_live``
    holds -- the same predicate ``_settle_wake`` settles on -- and the
    re-offer never fires, however many ticks run while the external step
    keeps failing. The candidate is never handed to a second reviewer
    while its own settlement is in flight.
    """

    from hermes_orchestrator.github import GitHubError

    event_id = _admit_through_production(repo, flow, monkeypatch, tmp_path)
    assert _channel(flow.database)[1] == 6
    # The settlement is merely slow: its next external step keeps
    # failing, exactly as it did the first time.
    flow.github.discover_override = lambda *_a, **_k: GitHubError(
        "GitHub pull-request read returned status 502"
    )
    before = _everything(flow.database)
    sequence = _last_sequence(flow.database)

    for _ in range(3):
        asyncio.run(_tick(flow))

    # Every durable row is byte-for-byte what it was; only the driver's
    # own repeated failure report is appended.
    assert _changed(before, _everything(flow.database)) == {"events"}
    assert _wake(flow.database, event_id)["state"] == "admitted"
    assert _packets(flow.database) == [("received", SEAT_CELL, REVIEWER_SESSION)]
    assert set(_event_types(flow.database, sequence)) == {"merger.seat_tick_failed"}
    assert flow.github.merge_calls == []
    assert (
        _json(_cli(repo, "review-context", "--session", REVIEWER_SESSION, "--json"))[
            "pending_packet"
        ]
        is None
    )

    # And the service call itself, asked directly, answers "nothing to
    # re-offer" with no write at all.
    quiet = _everything(flow.database)
    composed = flow.flow()
    outstanding = composed.turns.outstanding_wake(PROJECT)
    assert outstanding is not None
    assert (outstanding[0].event_id, outstanding[1]) == (event_id, "admitted")
    assert (
        composed.turns.reoffer_stale_admitted_wake(
            PROJECT, outstanding[0], outstanding[1]
        )
        is None
    )
    assert _changed(quiet, _everything(flow.database)) == set()


def _settle_blocked_inside_the_merge(
    repo: tuple[Path, Path],
    flow: SeatShapedFlow,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    *,
    during: Callable[[str], Awaitable[None]],
    continue_after: bool = False,
    suspend_in: str = "complete_review",
) -> str:
    """The second production seam beside :func:`_admit_through_production`:
    the settling process is SUSPENDED inside the merge step, ALIVE, not
    raised out of it.

    Everything up to ``submit-review`` is identical -- ``candidate-
    ready``, ``reviewer-seat register|rotate``, the daemon tick,
    ``packet-fetch``, ``review-context``, a real approve document. The
    one difference is where it stops: ``ReviewService.complete_review``,
    the step that persists the verdict and drives the merge, is wrapped
    so that the settlement hands control to ``during`` INSIDE it. At
    that moment the wake is genuinely ``admitted``, its verdict row is
    ``submitted``, and the process that owns the settlement is still on
    the stack with nothing of its own written yet -- the exact state
    ``_admit_through_production`` cannot produce, because a raised
    ``GitHubError`` leaves a DEAD settling process behind.

    ``during`` receives the event id. Afterwards the settlement is left
    unfinished (it raises out of the wrapped step), so the wake stays
    ``admitted`` for the caller's final assertions.

    ``continue_after`` is the other half of the same seam: instead of
    raising, the suspended settlement RESUMES into the real
    ``complete_review`` with whatever ``during`` changed underneath it.
    That is the live-old-process shape -- the one the fences, not a dead
    stack, have to handle.

    ``suspend_in="merge_drive"`` moves the suspension point one layer
    down, into ``ReviewService._drive_merge``. By then the verdict is
    recorded and the settlement has been CLAIMED -- it is ``merging``,
    the state ``reviews.py`` deliberately exempts from the
    settlement-claim fence -- and the settlement always resumes.
    """

    import hermes_orchestrator.cli as cli_module
    from hermes_orchestrator.github import GitHubError

    _lease(flow.database, "ENG-10")
    ready = _candidate_ready(repo, flow, monkeypatch, "ENG-10", SHA_A, 15)
    assert ready.exit_code == 0, ready.output
    event_id = str(_json(ready)["event_id"])
    assert _register(repo).exit_code == 0
    assert _seat(repo, "rotate").exit_code == 0
    asyncio.run(_tick(flow))
    context = _json(
        _cli(repo, "review-context", "--session", REVIEWER_SESSION, "--json")
    )
    assert (
        _cli(
            repo,
            "packet-fetch",
            "--session",
            REVIEWER_SESSION,
            "--packet",
            context["pending_packet"],
            "--json",
        ).exit_code
        == 0
    )
    asyncio.run(_tick(flow))
    candidate = _json(
        _cli(repo, "review-context", "--session", REVIEWER_SESSION, "--json")
    )
    verdict_path = tmp_path / "blocked-verdict.json"
    verdict_path.write_text(
        flow.verdict(SHA_A, candidate["branch"], 15), encoding="utf-8"
    )
    composed = flow.flow()
    monkeypatch.setattr(cli_module, "_open_merge_flow", lambda *_args: composed)

    resume = composed.reviews.complete_review

    async def _blocked(*args: Any, **kwargs: Any) -> Any:
        # Still inside ``_settle_wake``: admitted, verdict submitted, no
        # review row, no merge -- and the caller's rotation and ticks run
        # here, with this settlement's frame still on the stack.
        await during(event_id)
        if continue_after:
            return await resume(*args, **kwargs)
        raise GitHubError("the settling process never came back")

    monkeypatch.setattr(composed.reviews, "complete_review", _blocked)
    submit = (
        repo,
        "submit-review",
        "--project",
        PROJECT,
        "--issue",
        "ENG-10",
        "--event",
        event_id,
        "--candidate-sha",
        SHA_A,
        "--thread",
        SEAT_CELL,
        "--generation",
        "6",
        "--verdict",
        str(verdict_path),
    )
    if suspend_in == "merge_drive":
        monkeypatch.setattr(composed.reviews, "complete_review", resume)
        drive = composed.reviews._drive_merge

        async def _suspended(*args: Any, **kwargs: Any) -> Any:
            await during(event_id)
            return await drive(*args, **kwargs)

        monkeypatch.setattr(composed.reviews, "_drive_merge", _suspended)
        _cli(*submit)
        return event_id
    if continue_after:
        _cli(*submit)
        return event_id
    with pytest.raises(GitHubError):
        _cli(*submit)
    return event_id


def test_a_settlement_still_running_elsewhere_waits_out_the_submission_grace(
    repo: tuple[Path, Path],
    flow: SeatShapedFlow,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Critique 2 C-2: the re-offer must inherit the grace that already
    protects a live settlement.

    ``SeatReviewDriver`` settles an outstanding wake only once the newest
    ``submitted`` verdict is older than ``settle_grace`` -- the system's
    existing "another process may still be settling this" guard. The
    re-offer arm sat ABOVE it, so a rotation landing while a settlement
    was still running (an operator ``reviewer-seat rotate``, or the
    managed lane relaunching a seat a liveness probe wrongly called dead)
    handed the candidate to a second reviewer while the first process was
    mid-flight. Here the settling process is genuinely suspended inside
    the merge step for the whole test: inside the grace NOTHING is
    written; only once the grace has elapsed -- with that process still
    not finished, which is all this guard can ever know -- is the one
    re-offer made.
    """

    from hermes_orchestrator.claude_merger_delivery import (
        seat_ref_from_active_binding,
    )
    from hermes_orchestrator.merger_session import SeatReviewDriver

    # The driver's own clock. The harness stamps ``submitted_verdicts``
    # at the fixed ``NOW``, so ``now`` is the age of the submission.
    clock = {"now": NOW + timedelta(seconds=5)}
    seen: list[tuple[str, str | None]] = []

    async def _during(event_id: str) -> None:
        composed = flow.flow()
        driver = SeatReviewDriver(
            composed,
            (PROJECT,),
            seat_ref_for=seat_ref_from_active_binding(
                composed.merger, flow.database, runtime="claude-code"
            ),
            events=EventStore(flow.database),
            database=flow.database,
            now=lambda: clock["now"],
        )
        assert _wake(flow.database, event_id)["state"] == "admitted"
        # The restart sweep this process's first tick always does.
        first = await driver.tick()
        assert first[0].action == "recovered", first

        # The seat is replaced WHILE that settlement is suspended.
        swapped = _register(
            repo, session=REVIEWER_SESSION_2, extra=("--expected-generation", "1")
        )
        assert swapped.exit_code == 0, swapped.output
        rotated = _seat(repo, "rotate", session=REVIEWER_SESSION_2, generation=2)
        assert rotated.exit_code == 0, rotated.output
        assert _json(rotated)["admitted_unsettled_event_ids"] == [event_id]
        assert _channel(flow.database)[1] == 7
        before = _everything(flow.database)

        # Inside the grace: the settlement may still be running, so the
        # candidate is not re-offered and nothing at all is written.
        waiting = (await driver.tick())[-1]
        seen.append((waiting.action, waiting.reason))
        assert _changed(before, _everything(flow.database)) == set()
        assert _packets(flow.database) == [
            ("received", SEAT_CELL, REVIEWER_SESSION)
        ]
        assert (
            _json(
                _cli(repo, "review-context", "--session", REVIEWER_SESSION_2, "--json")
            )["pending_packet"]
            is None
        )

        # Past the grace, with the old process STILL not finished:
        # exactly one re-offer to the seat that holds the channel now.
        clock["now"] = NOW + timedelta(seconds=120)
        offered = (await driver.tick())[-1]
        seen.append((offered.action, offered.reason))
        assert _packets(flow.database) == [
            ("received", SEAT_CELL, REVIEWER_SESSION),
            ("published", SEAT_CELL, REVIEWER_SESSION_2),
        ]
        assert _wake(flow.database, event_id)["state"] == "admitted"
        assert _everything(flow.database)["submitted_verdicts"] == (
            before["submitted_verdicts"]
        )
    event_id = _settle_blocked_inside_the_merge(
        repo, flow, monkeypatch, tmp_path, during=_during
    )

    assert seen == [
        ("waiting", "settlement_in_grace"),
        ("reoffered", "stale_submission"),
    ]
    # The suspended settlement never merged and never wrote a review.
    assert flow.github.merge_calls == []
    assert flow.database.execute("SELECT 1 FROM reviews").fetchone() is None
    assert _wake(flow.database, event_id)["state"] == "admitted"


def test_a_fenced_settlement_leaves_the_candidate_supersedable(
    repo: tuple[Path, Path],
    flow: SeatShapedFlow,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """The live-old-process half of critique 2 C-2 (i).

    The grace only buys time; it cannot end the old settlement. When the
    rotation lands while that settlement is suspended inside the merge
    and the process then RESUMES, ``merge_approved``'s settlement-claim
    fence answers ``stale_settlement`` -- correctly, the retired seat's
    approval must not merge. What must NOT happen is that the refusal
    also consumes the candidate: the one supported escape is the new
    seat's own ``submit-review`` superseding the stale row, and that
    needs the verdict row still ``submitted`` and the wake still
    ``admitted``.
    """

    before: dict[str, Any] = {}

    async def _during(event_id: str) -> None:
        assert _wake(flow.database, event_id)["state"] == "admitted"
        swapped = _register(
            repo, session=REVIEWER_SESSION_2, extra=("--expected-generation", "1")
        )
        assert swapped.exit_code == 0, swapped.output
        rotated = _seat(repo, "rotate", session=REVIEWER_SESSION_2, generation=2)
        assert rotated.exit_code == 0, rotated.output
        assert _json(rotated)["admitted_unsettled_event_ids"] == [event_id]
        assert _channel(flow.database)[1] == 7
        before.update(_everything(flow.database))

    event_id = _settle_blocked_inside_the_merge(
        repo, flow, monkeypatch, tmp_path, during=_during, continue_after=True
    )

    # The retired seat's approval did not merge -- that fence is right.
    assert flow.github.merge_calls == []
    # Zero-write, whole database: the fence moved ahead of
    # ``record_verdict``, so the retired seat's settlement leaves no
    # ``reviews`` row, no settlement and no queue transition for the
    # replacement seat's verdict to collide with.
    assert _changed(before, _everything(flow.database)) == set()
    # ...and it left the candidate exactly where the escape needs it.
    assert _wake(flow.database, event_id)["state"] == "admitted"
    submitted = flow.database.execute(
        "SELECT state, reviewed_generation FROM submitted_verdicts "
        "WHERE event_id = ?",
        (event_id,),
    ).fetchone()
    assert (str(submitted["state"]), int(submitted["reviewed_generation"])) == (
        "submitted",
        6,
    )

    # The escape itself: the seat that holds the channel now supersedes
    # the stale row through the ordinary production entry point.
    fresh = tmp_path / "fresh-verdict.json"
    branch = flow.stage("ENG-10", SHA_A, pr_number=15)
    fresh.write_text(flow.verdict(SHA_A, branch, 15), encoding="utf-8")
    settled = _cli(
        repo,
        "submit-review",
        "--project",
        PROJECT,
        "--issue",
        "ENG-10",
        "--event",
        event_id,
        "--candidate-sha",
        SHA_A,
        "--thread",
        SEAT_CELL,
        "--generation",
        "7",
        "--verdict",
        str(fresh),
    )
    assert settled.exit_code == 0, settled.output
    assert len(flow.github.merge_calls) == 1
    assert _wake(flow.database, event_id)["state"] == "completed"
    assert (
        str(
            flow.database.scalar(
                "SELECT state FROM submitted_verdicts WHERE event_id = ?",
                (event_id,),
            )
        )
        == "settled"
    )


def test_the_managed_lane_relaunch_reaches_the_same_re_offer(
    repo: tuple[Path, Path],
    flow: SeatShapedFlow,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """The automatic lane, not the operator's hands.

    ``ReviewSeatRecovery`` relaunches a DEAD managed Reviewer seat
    through the same ``SeatReviewerChannels.rotate_seat_in`` that
    ``reviewer-seat rotate`` commits (``review_seat_lane`` module
    docstring, step 4), so the candidate whose settlement the dead seat
    had in flight is left exactly as it was and merely NAMED in
    ``admitted_unsettled_event_ids``. The very next ``SeatReviewDriver``
    tick re-offers it to the relaunched seat -- the same one packet, the
    same untouched wake -- with no operator step anywhere in between.
    """

    from hermes_orchestrator.profiles import (
        ProfileHealth,
        ProfilePool,
        ProfileRegistry,
    )
    from hermes_orchestrator.review_seat_lane import ReviewSeatRecovery
    from tests.test_review_seat_lane import (
        FakeProcesses,
        FakeSeater,
        seed_managed_launch,
    )

    event_id = _admit_through_production(repo, flow, monkeypatch, tmp_path)
    # The seat that submitted the verdict was a MANAGED one, and it died
    # while its settlement was in flight.
    seed_managed_launch(
        flow.database,
        cell_id=SEAT_CELL,
        session_id=REVIEWER_SESSION,
        profile_alias=REVIEWER_PROFILE,
    )
    processes = FakeProcesses()
    processes.answers[REVIEWER_SESSION] = False
    seater = FakeSeater(flow.database)
    profiles_path = tmp_path / "lane-profiles.yaml"
    profiles_path.write_text(
        "profiles:\n"
        f"  - alias: {BUILDER_PROFILE}\n"
        f"    config_dir: {tmp_path / '.claude-builder'}\n"
        f"  - alias: {REVIEWER_PROFILE}\n"
        f"    config_dir: {tmp_path / '.claude-reviewer'}\n",
        encoding="utf-8",
    )
    registry = ProfileRegistry.load(profiles_path)
    pool = ProfilePool(registry, now=lambda: NOW)
    for profile in registry.profiles:
        pool.record_health(
            ProfileHealth(
                profile_alias=profile.alias,
                eligible=True,
                reason="eligible",
                last_checked_at=NOW,
            )
        )
    sessions = iter(
        f"22222222-0000-4000-8000-{index:012d}" for index in range(1, 10)
    )
    recovery = ReviewSeatRecovery(
        database=flow.database,
        events=EventStore(flow.database),
        channels=flow.merger,
        teams=ProjectTeamService(
            flow.database,
            now=lambda: NOW,
            merger_binding=lambda key: settings.roles.resolve(key, "merger"),
        ),
        seats=ReviewerSeatRegistry(
            flow.database, EventStore(flow.database), now=lambda: NOW
        ),
        profiles=pool,
        launcher=seater,
        merger_runtime=lambda key: str(settings.roles.resolve(key, "merger").runtime),
        project_keys=(PROJECT,),
        worker_alive=processes,
        now=lambda: NOW,
        ids=lambda: next(sessions),
    )
    wake_before = tuple(_wake(flow.database, event_id))
    verdicts_before = _everything(flow.database)["submitted_verdicts"]

    outcome = asyncio.run(recovery.recover(PROJECT))

    assert outcome.status == "relaunched", outcome
    assert outcome.admitted_unsettled_event_ids == (event_id,)
    assert tuple(_wake(flow.database, event_id)) == wake_before
    assert _channel(flow.database)[1] == 7
    relaunched = str(seater.calls[0]["session_id"])

    # The very next driver tick, with no operator anywhere.
    asyncio.run(_tick(flow))

    assert tuple(_wake(flow.database, event_id)) == wake_before
    assert _everything(flow.database)["submitted_verdicts"] == verdicts_before
    assert _packets(flow.database) == [
        ("received", SEAT_CELL, REVIEWER_SESSION),
        ("published", SEAT_CELL, relaunched),
    ]
    assert (
        _json(_cli(repo, "review-context", "--session", relaunched, "--json"))[
            "pending_packet"
        ]
        is not None
    )
    assert flow.github.merge_calls == []


def test_rotate_requeues_a_wake_the_dead_seat_had_only_fetched_and_the_new_seat_settles(
    repo: tuple[Path, Path],
    flow: SeatShapedFlow,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """The genuinely stranded "Reviewer died mid-read" state -- which is
    ``delivered``, not ``admitted``.

    The seat fetched the packet through ``packet-fetch`` and then went
    away with no verdict anywhere: no ``submitted_verdicts`` row, no
    review, no settlement. The FIRST requeue arm already handles it. The
    rotation hands it back exactly once, the next ticks dispatch exactly
    one packet to the new seat, and that seat fetches, submits and
    settles the same event end to end -- every step a real command.
    """

    import hermes_orchestrator.cli as cli_module

    _lease(flow.database, "ENG-10")
    ready = _candidate_ready(repo, flow, monkeypatch, "ENG-10", SHA_A, 15)
    assert ready.exit_code == 0, ready.output
    event_id = str(_json(ready)["event_id"])
    assert _register(repo).exit_code == 0
    assert _seat(repo, "rotate").exit_code == 0
    asyncio.run(_tick(flow))
    context = _json(
        _cli(repo, "review-context", "--session", REVIEWER_SESSION, "--json")
    )
    fetched = _cli(
        repo,
        "packet-fetch",
        "--session",
        REVIEWER_SESSION,
        "--packet",
        context["pending_packet"],
        "--json",
    )
    assert fetched.exit_code == 0, fetched.output
    asyncio.run(_tick(flow))
    held = _wake(flow.database, event_id)
    assert (held["state"], held["generation"]) == ("delivered", 6)
    assert flow.database.execute("SELECT 1 FROM submitted_verdicts").fetchone() is None

    # INFRA-494: register itself rebinds the stale channel in the same
    # transaction, so the watermark is taken before it -- the requeue
    # this test proves may now land during register rather than the
    # explicit rotate below.
    sequence = _last_sequence(flow.database)
    swapped = _register(
        repo, session=REVIEWER_SESSION_2, extra=("--expected-generation", "1")
    )
    assert swapped.exit_code == 0, swapped.output
    rotated = _seat(repo, "rotate", session=REVIEWER_SESSION_2, generation=2)

    assert rotated.exit_code == 0, rotated.output
    assert _json(rotated)["admitted_unsettled_event_ids"] == []
    requeued = _wake(flow.database, event_id)
    assert requeued["state"] == "pending"
    for column in ("thread_id", "generation", "dispatch_key", "admission_kind"):
        assert requeued[column] is None, column
    assert (
        _event_types(flow.database, sequence).count("wake.requeued_for_seat_rotation")
        == 1
    )

    # Exactly one packet to the new seat, however often the tick runs.
    asyncio.run(_tick(flow))
    asyncio.run(_tick(flow))
    assert _packets(flow.database) == [
        ("received", SEAT_CELL, REVIEWER_SESSION),
        ("published", SEAT_CELL, REVIEWER_SESSION_2),
    ]
    context = _json(
        _cli(repo, "review-context", "--session", REVIEWER_SESSION_2, "--json")
    )
    assert (
        _cli(
            repo,
            "packet-fetch",
            "--session",
            REVIEWER_SESSION_2,
            "--packet",
            context["pending_packet"],
            "--json",
        ).exit_code
        == 0
    )
    candidate = _json(
        _cli(repo, "review-context", "--session", REVIEWER_SESSION_2, "--json")
    )
    verdict_path = tmp_path / "verdict.json"
    verdict_path.write_text(
        flow.verdict(SHA_A, candidate["branch"], 15), encoding="utf-8"
    )
    composed = flow.flow()
    monkeypatch.setattr(cli_module, "_open_merge_flow", lambda *_args: composed)

    settled = _cli(
        repo,
        "submit-review",
        "--project",
        PROJECT,
        "--issue",
        "ENG-10",
        "--event",
        event_id,
        "--candidate-sha",
        SHA_A,
        "--thread",
        SEAT_CELL,
        "--generation",
        "7",
        "--verdict",
        str(verdict_path),
    )

    assert settled.exit_code == 0, settled.output
    assert _wake(flow.database, event_id)["state"] == "completed"
    assert tuple(
        flow.database.execute(
            "SELECT state, reviewed_thread_id, reviewed_generation "
            "FROM submitted_verdicts WHERE event_id = ?",
            (event_id,),
        ).fetchone()
    ) == ("settled", SEAT_CELL, 7)


def test_a_merging_settlement_lands_while_the_new_seat_rejects(
    repo: tuple[Path, Path],
    flow: SeatShapedFlow,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Critique 2 C-2 (ii): the ``merging`` window, and INFRA-412's close
    of the open limit it left behind.

    A settlement already past its claim is ``merging``, and
    ``reviews.py`` deliberately exempts that state from the
    settlement-claim fence: its previous owner may have crossed the
    GitHub boundary before crashing, so it must be allowed to finish and
    reconcile. That exemption is load-bearing and is NOT touched.

    What this pins, end to end:

    * inside the window the replacement seat's ``corrections_required``
      refuses TYPED, with zero writes -- the pre-rotation approval's
      settlement is claimed, so there is nothing to revoke yet;
    * the retired seat's merge does NOT land: ``_drive_merge``'s own
      final pre-mutation revalidation sees the replaced binding, refuses,
      and releases the settlement back to ``recorded``;
    * the replacement seat's very next ``submit-review`` -- the ordinary
      one, through the CLI -- then SETTLES: the surviving approval is
      reopened to ``corrections_required`` against its OWN pull request
      15, the correction reaches the lead, the settlement is revoked so
      the fenced approval can never resume, and the wake completes.

    Before INFRA-412 that last step was impossible: the corrections
    settlement bound the no-discovery sentinel ``pr_number`` 0 while the
    surviving ``reviews`` row was bound to pull request 15, so
    ``record_verdict_in`` raised a bare ``ValueError`` out of the CLI in
    a stable loop with no clearing command.
    """

    observed: dict[str, Any] = {}

    async def _during(event_id: str) -> None:
        # Past the claim: this is the state fence 2 exempts.
        observed["settlement"] = str(
            flow.database.scalar(
                "SELECT state FROM merge_settlements ORDER BY rowid LIMIT 1"
            )
        )
        swapped = _register(
            repo, session=REVIEWER_SESSION_2, extra=("--expected-generation", "1")
        )
        assert swapped.exit_code == 0, swapped.output
        assert _seat(
            repo, "rotate", session=REVIEWER_SESSION_2, generation=2
        ).exit_code == 0
        observed["branch"] = branch = flow.stage("ENG-10", SHA_A, pr_number=15)
        quiet = _everything(flow.database)
        # The CLI's own ``asyncio.run`` cannot nest inside this frame, so
        # the replacement seat's submission goes through the same service
        # method ``submit-review`` calls, with the same arguments.
        with pytest.raises(SubmissionRejected) as raised:
            await flow.flow().turns.submit_review(
                PROJECT,
                issue_id="ENG-10",
                event_id=event_id,
                candidate_sha=SHA_A,
                reviewed_thread_id=SEAT_CELL,
                reviewed_generation=7,
                verdict_json=flow.verdict(SHA_A, branch, 15, defect=True),
            )
        observed["reject"] = str(raised.value)
        observed["reject_changed"] = _changed(quiet, _everything(flow.database))
        observed["reject_verdict"] = flow.database.execute(
            "SELECT state, reviewed_generation FROM submitted_verdicts "
            "WHERE event_id = ?",
            (event_id,),
        ).fetchone()[:]
        observed["corrections"] = len(flow.outbox.pending(PROJECT))
        observed["wake_after_reject"] = str(_wake(flow.database, event_id)["state"])

    event_id = _settle_blocked_inside_the_merge(
        repo, flow, monkeypatch, tmp_path, during=_during, suspend_in="merge_drive"
    )

    # Inside the window: a TYPED refusal, not a traceback, and nothing
    # written anywhere -- the approval's settlement is still claimed, so
    # the rework's revoke CAS refuses and rolls the whole transaction
    # back. The seat simply retries, which is what the driver tick does.
    assert observed["settlement"] == "merging"
    assert observed["reject"].startswith("rework refused: ")
    assert "unclaimed, unmerged recorded settlement" in observed["reject"]
    assert "settles automatically once the in-flight claim is released" in (
        observed["reject"]
    )
    assert "re-running the IDENTICAL submit-review is safe" in observed["reject"]
    # The ONLY durable trace is ``submit-review``'s own supersession of
    # the prior submitted row, which runs before the settlement and is
    # unrelated to it; the settlement transaction itself wrote nothing.
    assert observed["reject_changed"] == {"submitted_verdicts"}
    assert observed["reject_verdict"] == ("submitted", 7)
    assert observed["corrections"] == 0
    assert observed["wake_after_reject"] == "admitted"
    # ...and the merge the critique expected to land does NOT: the
    # exempted ``merging`` settlement resumes into ``_drive_merge``,
    # whose own final pre-mutation revalidation sees the replaced
    # binding and refuses, releasing the settlement back to
    # ``recorded``. So there is no "merged pull request plus a
    # changes-requested correction" end state here.
    assert flow.github.merge_calls == []
    assert str(
        flow.database.scalar("SELECT state FROM merge_settlements")
    ) == "recorded"
    assert _wake(flow.database, event_id)["state"] == "admitted"

    # The retry, through the ordinary command, with the settlement now
    # released. INFRA-412: this is the step that used to be impossible.
    verdict_path = tmp_path / "reject-verdict.json"
    verdict_path.write_text(
        flow.verdict(SHA_A, str(observed["branch"]), 15, defect=True),
        encoding="utf-8",
    )
    settled = _cli(
        repo,
        "submit-review",
        "--project",
        PROJECT,
        "--issue",
        "ENG-10",
        "--event",
        event_id,
        "--candidate-sha",
        SHA_A,
        "--thread",
        SEAT_CELL,
        "--generation",
        "7",
        "--verdict",
        str(verdict_path),
    )

    assert settled.exit_code == 0, settled.output
    # The correction is recorded against the review's OWN pull request,
    # never the no-discovery sentinel 0.
    assert flow.database.execute(
        "SELECT state, pr_number, merge_sha FROM reviews"
    ).fetchone()[:] == ("corrections_required", 15, None)
    (correction,) = flow.outbox.pending(PROJECT)
    assert correction.issue_id == "ENG-10"
    # The fenced approval is now permanently unresumable, the wake is
    # released on the ordinary corrections path, and the stale approval
    # never merged anything at any point.
    state, reason = flow.database.execute(
        "SELECT state, reason FROM merge_settlements"
    ).fetchone()[:]
    assert state == "failed"
    assert str(reason).startswith(REVOKED_FOR_REWORK)
    assert _wake(flow.database, event_id)["state"] == "completed"
    assert flow.database.execute(
        "SELECT state, reviewed_generation FROM submitted_verdicts "
        "WHERE event_id = ?",
        (event_id,),
    ).fetchone()[:] == ("settled", 7)
    assert flow.github.merge_calls == []


def test_a_rejection_of_an_already_merged_review_reports_the_truth(
    repo: tuple[Path, Path],
    flow: SeatShapedFlow,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """INFRA-412 critique 2, finding 2: the merged-but-not-yet-settled
    window.

    Between ``_settle_proven`` writing ``reviews.state = 'merged'`` and
    ``mark_settled`` (milliseconds, or up to the 300 s lease after a
    crash) the wake is still outstanding and the settlement still
    claimed. A replacement seat's rejection then reaches
    ``record_verdict_in``'s REPLAY arm, which returns the merged row
    untouched. The kind ``merged`` was always truthful; the reason used
    to claim "correction packets returned to lead" with no correction
    anywhere, and a ``review.returned`` marker was written for a return
    that never happened. The merged row is the ONE fabricated fact.
    """

    observed: dict[str, Any] = {}

    async def _during(event_id: str) -> None:
        swapped = _register(
            repo, session=REVIEWER_SESSION_2, extra=("--expected-generation", "1")
        )
        assert swapped.exit_code == 0, swapped.output
        assert _seat(
            repo, "rotate", session=REVIEWER_SESSION_2, generation=2
        ).exit_code == 0
        branch = flow.stage("ENG-10", SHA_A, pr_number=15)
        with flow.database.transaction() as connection:
            connection.execute(
                "UPDATE reviews SET state = 'merged', merge_sha = ?", (SHA_A,)
            )
        observed["settlement"] = str(
            flow.database.scalar("SELECT state FROM merge_settlements")
        )
        outcome = await flow.flow().turns.submit_review(
            PROJECT,
            issue_id="ENG-10",
            event_id=event_id,
            candidate_sha=SHA_A,
            reviewed_thread_id=SEAT_CELL,
            reviewed_generation=7,
            verdict_json=flow.verdict(SHA_A, branch, 15, defect=True),
        )
        observed["outcome"] = (outcome.kind, outcome.reason)
        observed["corrections"] = len(flow.outbox.pending(PROJECT))
        observed["lead_corrections"] = int(
            flow.database.scalar("SELECT COUNT(*) FROM lead_corrections")
        )
        observed["returned_markers"] = int(
            flow.database.scalar(
                "SELECT COUNT(*) FROM events WHERE event_type = 'review.returned'"
            )
        )
        observed["review"] = str(
            flow.database.scalar("SELECT state FROM reviews")
        )

    _settle_blocked_inside_the_merge(
        repo, flow, monkeypatch, tmp_path, during=_during, suspend_in="merge_drive"
    )

    assert observed["settlement"] == "merging"
    assert observed["outcome"] == (
        "merged",
        "review is already merged; the corrections verdict was not applied",
    )
    assert observed["review"] == "merged"
    assert observed["corrections"] == 0
    assert observed["lead_corrections"] == 0
    assert observed["returned_markers"] == 0


def test_a_rejection_after_the_fence_refuses_a_genuinely_different_candidate(
    repo: tuple[Path, Path],
    flow: SeatShapedFlow,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """INFRA-412's other half: the identity comparison is NOT relaxed.

    Binding the surviving review row's own ``pr_number`` instead of the
    no-discovery sentinel 0 must not let a verdict settle against a row
    that is bound to a genuinely different candidate. Production can no
    longer diverge a stored row from its own manifest (that was the
    sentinel bug), so the divergence is introduced here directly -- the
    ONE fabricated fact in this test -- and the refusal is then proven
    the same way every other refusal on this branch is: typed, and whole-
    database zero-write.
    """

    async def _during(event_id: str) -> None:
        swapped = _register(
            repo, session=REVIEWER_SESSION_2, extra=("--expected-generation", "1")
        )
        assert swapped.exit_code == 0, swapped.output
        assert _seat(
            repo, "rotate", session=REVIEWER_SESSION_2, generation=2
        ).exit_code == 0

    event_id = _settle_blocked_inside_the_merge(
        repo, flow, monkeypatch, tmp_path, during=_during, suspend_in="merge_drive"
    )
    branch = flow.stage("ENG-10", SHA_A, pr_number=15)
    assert flow.github.merge_calls == []
    # The surviving approval now names a DIFFERENT reviewed candidate.
    with flow.database.transaction() as connection:
        connection.execute(
            "UPDATE reviews SET reviewed_sha = ?", (SHA_B,)
        )
    quiet = _everything(flow.database)

    verdict_path = tmp_path / "mismatched-verdict.json"
    verdict_path.write_text(
        flow.verdict(SHA_A, branch, 15, defect=True), encoding="utf-8"
    )
    refused = _cli(
        repo,
        "submit-review",
        "--project",
        PROJECT,
        "--issue",
        "ENG-10",
        "--event",
        event_id,
        "--candidate-sha",
        SHA_A,
        "--thread",
        SEAT_CELL,
        "--generation",
        "7",
        "--verdict",
        str(verdict_path),
    )

    assert refused.exit_code == 1
    assert "rework refused" in refused.output
    # The refusal states its disposition, like its ``SettlementConflict``
    # sibling: the agent is told the transaction wrote nothing, which is
    # what the whole-database assertion below proves.
    assert "nothing was written and the submission stays outstanding" in (
        refused.output
    )
    # As above: the supersession of the prior submitted row is
    # ``submit-review``'s own pre-settlement write. The settlement
    # transaction -- review row, correction, settlement, wake -- wrote
    # nothing at all.
    assert _changed(quiet, _everything(flow.database)) == {"submitted_verdicts"}
    assert flow.database.execute(
        "SELECT state FROM submitted_verdicts WHERE event_id = ?", (event_id,)
    ).fetchone()[0] == "submitted"
    assert _wake(flow.database, event_id)["state"] == "admitted"
    assert flow.github.merge_calls == []


def test_an_approval_inside_the_merging_window_is_not_consumed_and_merges_once(
    repo: tuple[Path, Path],
    flow: SeatShapedFlow,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """INFRA-412 correction 6eed9164 packet 1: the APPROVE arm.

    The mirror of ``test_a_merging_settlement_lands_while_the_new_seat_
    rejects``. The replacement seat submits an APPROVAL of the same
    candidate while the retired generation's settlement is still
    ``merging`` under a live claim. ``complete_review``'s re-bind
    compare-and-set declines a claimed settlement on purpose, so the
    settlement is still bound to the RETIRED generation when
    ``merge_approved`` fails to take the claim.

    Before this correction that refusal came back as a bare
    ``deferred``, which ``_is_settling_outcome`` counts as settling:
    the submitted verdict was written terminally and the wake was
    completed, while the claim holder's own pre-mutation revalidation
    refused and released the settlement back to ``recorded`` -- still
    stale. End state: wake completed, verdict settled, review approved
    and UNMERGED, and nothing could move it (an identical resubmit
    replayed the stored ``deferred``; ``merge-settle --project`` and
    ``--review`` both answered ``stale_settlement``; daemon ticks
    changed nothing). That is the issue Outcome inverted.

    Now the claim-held-elsewhere arm answers with the SAME non-settling
    ``stale_settlement`` the pre-mutation fence returns whenever the
    stored binding is not the live ready channel, so BOTH rows stay as
    ``_settle_wake`` found them and the ordinary maintenance tick --
    with no resubmit at all -- re-drives the already-recorded approval
    once the window has closed: the re-bind lands on the now
    ``recorded`` settlement, and the merge happens exactly once.
    """

    observed: dict[str, Any] = {}

    async def _during(event_id: str) -> None:
        swapped = _register(
            repo, session=REVIEWER_SESSION_2, extra=("--expected-generation", "1")
        )
        assert swapped.exit_code == 0, swapped.output
        assert _seat(
            repo, "rotate", session=REVIEWER_SESSION_2, generation=2
        ).exit_code == 0
        branch = flow.stage("ENG-10", SHA_A, pr_number=15)
        observed["settlement"] = str(
            flow.database.scalar("SELECT state FROM merge_settlements")
        )
        quiet = _everything(flow.database)
        outcome = await flow.flow().turns.submit_review(
            PROJECT,
            issue_id="ENG-10",
            event_id=event_id,
            candidate_sha=SHA_A,
            reviewed_thread_id=SEAT_CELL,
            reviewed_generation=7,
            verdict_json=flow.verdict(SHA_A, branch, 15),
        )
        observed["outcome"] = (outcome.kind, outcome.reason)
        observed["changed"] = _changed(quiet, _everything(flow.database))
        observed["merge_calls"] = len(flow.github.merge_calls)

    event_id = _settle_blocked_inside_the_merge(
        repo, flow, monkeypatch, tmp_path, during=_during, suspend_in="merge_drive"
    )

    # Inside the window: the refusal is the stale-binding one, and it is
    # NOT a merge -- the claim was never taken, so nothing crossed the
    # GitHub boundary under it.
    assert observed["settlement"] == "merging"
    assert observed["outcome"][0] == "stale_settlement"
    assert "no longer match the ready reviewer channel" in observed["outcome"][1]
    assert observed["merge_calls"] == 0
    # The ONLY durable trace is ``submit-review``'s own supersession of
    # the prior submitted row, which runs before the settlement.
    assert observed["changed"] == {"submitted_verdicts"}

    # The window has closed: the claim holder's revalidation released
    # the settlement back to ``recorded``, still bound to the retired
    # generation 6 -- and the submission is still outstanding, which is
    # exactly what the issue Outcome requires.
    assert _wake(flow.database, event_id)["state"] == "admitted"
    assert flow.database.execute(
        "SELECT state, reviewed_generation FROM submitted_verdicts "
        "WHERE event_id = ?",
        (event_id,),
    ).fetchone()[:] == ("submitted", 7)
    assert [
        row[:]
        for row in flow.database.execute(
            "SELECT state, thread_generation FROM merge_settlements"
        ).fetchall()
    ] == [("recorded", 6)]
    assert flow.github.merge_calls == []

    # ONE ordinary maintenance tick, no resubmit: the same verdict
    # re-binds the settlement to the live generation and merges.
    asyncio.run(_tick(flow))

    assert len(flow.github.merge_calls) == 1
    assert _wake(flow.database, event_id)["state"] == "completed"
    assert flow.database.execute(
        "SELECT state FROM submitted_verdicts WHERE event_id = ?", (event_id,)
    ).fetchone()[0] == "settled"
    assert [
        row[:]
        for row in flow.database.execute(
            "SELECT state, thread_generation FROM merge_settlements"
        ).fetchall()
    ] == [("settled", 7)]
    assert str(flow.database.scalar("SELECT state FROM reviews")) == "merged"
    assert len(flow.outbox.pending(PROJECT)) == 0

    # EXACTLY once: further ticks are replays that merge nothing more.
    asyncio.run(_tick(flow))
    asyncio.run(_tick(flow))
    assert len(flow.github.merge_calls) == 1
