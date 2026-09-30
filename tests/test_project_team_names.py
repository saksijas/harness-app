"""INFRA-519/INFRA-526 (INFRA-400 slice 5): ``project_teams`` state and
column names.

Every reader accepts both the old (``fable_bound`` / ``sol_bound``) and
the role-named (``builder_bound`` / ``reviewer_bound``) state spellings,
in state A and state B alike. State A (INFRA-519, merged) writers
stored the old spelling, because migration 0058's CHECK admitted only
that. State B (INFRA-526, this candidate): migration 0135 widened the
CHECK and writers now mint the role name directly. Tests that plant a
state directly with ``PRAGMA ignore_check_constraints`` on a separate
connection still exercise both spellings as stored history: legacy rows
written before this candidate are never rewritten, so a state-A reader
must keep working on them.

INFRA-526's rollback is a forward revert, not an inverse migration:
once 0135 applies the live schema is 135, and a state-A binary
(migrations max 134) is refused outright by the schema gate
(``activation.py``/``reconcile.py``) -- it can never run against this
database. The supported rollback keeps 0135 live and reverts only
``MINTED_BOUND_STATES`` to its state-A mapping, proven below on a
database actually migrated to 135 with the flip monkeypatched back,
exercising the real writer entry points and readers.
"""

from __future__ import annotations

import ast
import re
import sqlite3
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path

import pytest

from hermes_orchestrator import project_team_names
from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventStore
from hermes_orchestrator.project_decommission import (
    DecommissionEvidence,
    DecommissionRefused,
    decommission_project,
    project_is_decommissioned,
)
from hermes_orchestrator.project_team_names import (
    BUILDER_BOUND,
    LIVE_TEAM_STATES,
    MINTED_BOUND_STATES,
    READY,
    REVIEWER_BOUND,
    canonical_team_state,
    is_live_team_state,
    minted_team_state,
    team_state_spellings,
)
from hermes_orchestrator.project_teams import (
    REVIEWER_REQUIRED_MODEL,
    REVIEWER_REQUIRED_PROVIDER,
    ProjectTeam,
    ProjectTeamService,
    StaleTeamMember,
)
from hermes_orchestrator.remote.profile_rollout import ProfileRolloutService
from hermes_orchestrator.reviewer_seats import (
    builder_profile_aliases,
    builder_session_ids,
)
from hermes_orchestrator.role_bindings import RoleBindingsConfig

NOW = datetime(2026, 9, 23, 12, tzinfo=UTC)
NOW_ISO = NOW.isoformat()
SRC = Path(__file__).resolve().parents[1] / "src" / "hermes_orchestrator"

#: (builder half-bound, reviewer half-bound) as each binary stores them.
SPELLINGS = {
    "legacy": ("fable_bound", "sol_bound"),
    "role": ("builder_bound", "reviewer_bound"),
}


@pytest.fixture
def db_path(tmp_path: Path) -> Path:
    return tmp_path / "state.db"


@pytest.fixture
def database(db_path: Path) -> Iterator[Database]:
    value = Database.open(db_path)
    try:
        yield value
    finally:
        value.close()


@pytest.fixture
def teams(database: Database) -> ProjectTeamService:
    return ProjectTeamService(database, now=lambda: NOW)


def _seed_cell(database: Database, cell_id: str, project_key: str) -> None:
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO project_cells(cell_id, project_key, state, "
            "profile_alias, session_id, created_at, updated_at, lane_role) "
            "VALUES (?, ?, 'active', 'max-c', ?, ?, ?, 'development')",
            (cell_id, project_key, f"sess-{cell_id}", NOW_ISO, NOW_ISO),
        )


def _seed_channel(database: Database, project_key: str, thread_id: str) -> None:
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO reviewer_channels(project_key, thread_id, generation, "
            "state, integration_branch, model, provider, model_verified_at, "
            "created_at, updated_at) "
            "VALUES (?, ?, 1, 'ready', 'main', ?, ?, ?, ?, ?)",
            (
                project_key,
                thread_id,
                REVIEWER_REQUIRED_MODEL,
                REVIEWER_REQUIRED_PROVIDER,
                NOW_ISO,
                NOW_ISO,
                NOW_ISO,
            ),
        )


def _plant_state(db_path: Path, project_key: str, generation: int, state: str) -> None:
    """Restate one row the way a binary of either spelling would have."""

    connection = sqlite3.connect(db_path)
    try:
        connection.execute("PRAGMA ignore_check_constraints = ON")
        cursor = connection.execute(
            "UPDATE project_teams SET state = ? "
            "WHERE project_key = ? AND generation = ?",
            (state, project_key, generation),
        )
        assert cursor.rowcount == 1
        connection.commit()
    finally:
        connection.close()


def _builder_bound(
    teams: ProjectTeamService, database: Database, db_path: Path, spelling: str
) -> ProjectTeam:
    _seed_cell(database, "cell-1", "demo")
    team = teams.reserve("demo", repo_path="/repo/demo", integration_branch="main")
    team = teams.bind_fable(
        "demo",
        expected_generation=team.generation,
        cell_id="cell-1",
        session_id="sess-cell-1",
        profile_alias="max-c",
    )
    _plant_state(db_path, "demo", team.generation, SPELLINGS[spelling][0])
    team = teams.live_team("demo")
    assert team is not None
    return team


def _reviewer_bound(
    teams: ProjectTeamService, database: Database, db_path: Path, spelling: str
) -> ProjectTeam:
    _seed_channel(database, "demo", "thread-1")
    team = teams.reserve("demo", repo_path="/repo/demo", integration_branch="main")
    team = teams.bind_sol(
        "demo",
        expected_generation=team.generation,
        thread_id="thread-1",
        sol_generation=1,
        model=REVIEWER_REQUIRED_MODEL,
        provider=REVIEWER_REQUIRED_PROVIDER,
    )
    _plant_state(db_path, "demo", team.generation, SPELLINGS[spelling][1])
    team = teams.live_team("demo")
    assert team is not None
    return team


def _stored_states(database: Database) -> list[tuple[int, str]]:
    return [
        (int(row["generation"]), str(row["state"]))
        for row in database.execute(
            "SELECT generation, state FROM project_teams ORDER BY generation"
        ).fetchall()
    ]


# -- the naming layer ----------------------------------------------------------


def test_both_spellings_canonicalize_to_role_names() -> None:
    assert canonical_team_state("fable_bound") == BUILDER_BOUND
    assert canonical_team_state("sol_bound") == REVIEWER_BOUND
    assert canonical_team_state("builder_bound") == BUILDER_BOUND
    assert canonical_team_state("reviewer_bound") == REVIEWER_BOUND
    assert canonical_team_state(READY) == READY
    for spelling in (*SPELLINGS["legacy"], *SPELLINGS["role"]):
        assert spelling in LIVE_TEAM_STATES
        assert is_live_team_state(spelling)
    assert not is_live_team_state("superseded")
    assert not is_live_team_state("retired")
    assert team_state_spellings([BUILDER_BOUND]) == ("builder_bound", "fable_bound")


def test_state_b_mints_the_role_named_spelling() -> None:
    assert MINTED_BOUND_STATES == {
        BUILDER_BOUND: BUILDER_BOUND,
        REVIEWER_BOUND: REVIEWER_BOUND,
    }
    assert minted_team_state(BUILDER_BOUND) == BUILDER_BOUND
    assert minted_team_state(REVIEWER_BOUND) == REVIEWER_BOUND
    assert minted_team_state(READY) == READY


def test_the_live_check_admits_the_minted_spelling(database: Database) -> None:
    """Migration 0135 (INFRA-526) widened the CHECK so a role-named
    state -- what state B now mints -- inserts cleanly, alongside the
    legacy spelling migration 0058 already admitted. A genuinely
    invalid state is still refused."""

    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO project_teams(project_key, generation, state, "
            "repo_path, integration_branch, created_at, updated_at) "
            "VALUES ('demo', 1, 'builder_bound', '/repo', 'main', ?, ?)",
            (NOW_ISO, NOW_ISO),
        )
        connection.execute(
            "INSERT INTO project_teams(project_key, generation, state, "
            "repo_path, integration_branch, created_at, updated_at) "
            "VALUES ('other', 1, 'reviewer_bound', '/repo', 'main', ?, ?)",
            (NOW_ISO, NOW_ISO),
        )
        connection.execute(
            "INSERT INTO project_teams(project_key, generation, state, "
            "repo_path, integration_branch, created_at, updated_at) "
            "VALUES ('legacy', 1, 'fable_bound', '/repo', 'main', ?, ?)",
            (NOW_ISO, NOW_ISO),
        )

    with pytest.raises(sqlite3.IntegrityError), database.transaction() as connection:
        connection.execute(
            "INSERT INTO project_teams(project_key, generation, state, "
            "repo_path, integration_branch, created_at, updated_at) "
            "VALUES ('bogus', 1, 'not_a_real_state', '/repo', 'main', ?, ?)",
            (NOW_ISO, NOW_ISO),
        )


# -- writers (normal success) ------------------------------------------------


def test_bind_writes_the_minted_spelling(
    teams: ProjectTeamService, database: Database
) -> None:
    _seed_cell(database, "cell-1", "demo")
    _seed_channel(database, "other", "thread-9")
    demo = teams.reserve("demo", repo_path="/repo/demo", integration_branch="main")
    other = teams.reserve("other", repo_path="/repo/other", integration_branch="main")

    demo = teams.bind_fable(
        "demo",
        expected_generation=demo.generation,
        cell_id="cell-1",
        session_id="sess-cell-1",
        profile_alias="max-c",
    )
    other = teams.bind_sol(
        "other",
        expected_generation=other.generation,
        thread_id="thread-9",
        sol_generation=1,
        model=REVIEWER_REQUIRED_MODEL,
        provider=REVIEWER_REQUIRED_PROVIDER,
    )

    assert demo.state == "builder_bound"
    assert other.state == "reviewer_bound"


# -- forward-revert rollback ---------------------------------------------------

#: The state-A (INFRA-519) legacy mapping ``MINTED_BOUND_STATES`` held
#: before this candidate flipped it to mint the role name directly.
_STATE_A_MINTED_BOUND_STATES = {
    BUILDER_BOUND: "fable_bound",
    REVIEWER_BOUND: "sol_bound",
}


def test_forward_revert_still_writes_and_reads_both_spellings(
    teams: ProjectTeamService,
    database: Database,
    db_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """INFRA-526's supported rollback is a forward revert, not an
    inverse migration: migration 0135 stays live (the CHECK stays
    widened) and only ``MINTED_BOUND_STATES`` reverts to its state-A
    mapping. Proved here on a database actually migrated to 135, with
    the flip monkeypatched back: the real writer entry points
    (``bind_fable``/``bind_sol``) store the legacy spelling again, and
    the real readers (``LIVE_TEAM_STATES``/``is_live_team_state`` and
    the ``project_teams`` lookup ``live_team``) still treat rows of
    both spellings as live."""

    assert database.schema_version() == 143
    monkeypatch.setattr(
        project_team_names, "MINTED_BOUND_STATES", _STATE_A_MINTED_BOUND_STATES
    )

    _seed_cell(database, "cell-1", "demo")
    demo = teams.reserve("demo", repo_path="/repo/demo", integration_branch="main")
    demo = teams.bind_fable(
        "demo",
        expected_generation=demo.generation,
        cell_id="cell-1",
        session_id="sess-cell-1",
        profile_alias="max-c",
    )
    assert demo.state == "fable_bound"

    _seed_channel(database, "other", "thread-9")
    other = teams.reserve("other", repo_path="/repo/other", integration_branch="main")
    other = teams.bind_sol(
        "other",
        expected_generation=other.generation,
        thread_id="thread-9",
        sol_generation=1,
        model=REVIEWER_REQUIRED_MODEL,
        provider=REVIEWER_REQUIRED_PROVIDER,
    )
    assert other.state == "sol_bound"

    for stored in ("fable_bound", "builder_bound", "sol_bound", "reviewer_bound"):
        assert stored in LIVE_TEAM_STATES
        assert is_live_team_state(stored)

    # A role-named row -- what a not-yet-reverted state-B writer minted
    # before this rollback -- is still read as live by the real
    # ``project_teams`` lookup, not just the naming-layer constants.
    _plant_state(db_path, "other", other.generation, "reviewer_bound")
    live = teams.live_team("other")
    assert live is not None and live.state == "reviewer_bound"


# -- readers across both spellings (upgrade, and after a forward-revert) -------


@pytest.mark.parametrize("spelling", sorted(SPELLINGS))
def test_reserve_and_resolve_read_a_builder_bound_team(
    teams: ProjectTeamService, database: Database, db_path: Path, spelling: str
) -> None:
    team = _builder_bound(teams, database, db_path, spelling)
    assert canonical_team_state(team.state) == BUILDER_BOUND

    again = teams.reserve("demo", repo_path="/repo/demo", integration_branch="main")
    assert again == team
    assert _stored_states(database) == [(1, SPELLINGS[spelling][0])]
    with pytest.raises(StaleTeamMember):
        teams.resolve("demo")


@pytest.mark.parametrize("spelling", sorted(SPELLINGS))
def test_bind_sol_completes_a_builder_bound_team(
    teams: ProjectTeamService, database: Database, db_path: Path, spelling: str
) -> None:
    team = _builder_bound(teams, database, db_path, spelling)
    _seed_channel(database, "demo", "thread-1")

    ready = teams.bind_sol(
        "demo",
        expected_generation=team.generation,
        thread_id="thread-1",
        sol_generation=1,
        model=REVIEWER_REQUIRED_MODEL,
        provider=REVIEWER_REQUIRED_PROVIDER,
    )

    assert ready.state == READY
    assert teams.resolve("demo", fable_cell_id="cell-1", sol_thread_id="thread-1")
    assert _stored_states(database) == [(1, READY)]


@pytest.mark.parametrize("spelling", sorted(SPELLINGS))
def test_bind_fable_completes_a_reviewer_bound_team(
    teams: ProjectTeamService, database: Database, db_path: Path, spelling: str
) -> None:
    team = _reviewer_bound(teams, database, db_path, spelling)
    assert canonical_team_state(team.state) == REVIEWER_BOUND
    _seed_cell(database, "cell-1", "demo")

    ready = teams.bind_fable(
        "demo",
        expected_generation=team.generation,
        cell_id="cell-1",
        session_id="sess-cell-1",
        profile_alias="max-c",
    )

    assert ready.state == READY
    assert _stored_states(database) == [(1, READY)]


@pytest.mark.parametrize("spelling", sorted(SPELLINGS))
def test_replace_reviewer_member_binds_a_builder_bound_team(
    teams: ProjectTeamService, database: Database, db_path: Path, spelling: str
) -> None:
    team = _builder_bound(teams, database, db_path, spelling)
    _seed_channel(database, "demo", "thread-1")

    with database.transaction() as connection:
        bound = teams.replace_reviewer_member(
            connection,
            "demo",
            thread_id="thread-1",
            generation=1,
            runtime="codex",
            model=REVIEWER_REQUIRED_MODEL,
            provider=REVIEWER_REQUIRED_PROVIDER,
            expected_previous=None,
        )

    assert bound is not None
    assert (bound.generation, bound.state) == (team.generation, READY)
    assert _stored_states(database) == [(1, READY)]


@pytest.mark.parametrize("spelling", sorted(SPELLINGS))
def test_replace_reviewer_member_successor_is_minted_in_the_role_spelling(
    teams: ProjectTeamService, database: Database, db_path: Path, spelling: str
) -> None:
    """A successor generation is written in the minted (role) spelling
    whatever spelling its predecessor carried; the predecessor is never
    rewritten beyond its own supersession."""

    _reviewer_bound(teams, database, db_path, spelling)
    with database.transaction() as connection:
        connection.execute(
            "UPDATE reviewer_channels SET thread_id = 'thread-2', generation = 2 "
            "WHERE project_key = 'demo'"
        )

    with database.transaction() as connection:
        bound = teams.replace_reviewer_member(
            connection,
            "demo",
            thread_id="thread-2",
            generation=2,
            runtime="codex",
            model=REVIEWER_REQUIRED_MODEL,
            provider=REVIEWER_REQUIRED_PROVIDER,
            expected_previous=("thread-1", 1),
        )

    assert bound is not None
    assert _stored_states(database) == [(1, "superseded"), (2, "reviewer_bound")]


@pytest.mark.parametrize("spelling", sorted(SPELLINGS))
def test_decommission_readers_treat_either_spelling_as_live(
    teams: ProjectTeamService, database: Database, db_path: Path, spelling: str
) -> None:
    team = _builder_bound(teams, database, db_path, spelling)
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO project_teams(project_key, generation, state, "
            "repo_path, integration_branch, created_at, updated_at) "
            "VALUES ('demo', 0, 'retired', '/repo', 'main', ?, ?)",
            (NOW_ISO, NOW_ISO),
        )
        assert project_is_decommissioned(connection, "demo") is False

    with pytest.raises(DecommissionRefused) as refused:
        decommission_project(
            database,
            events=EventStore(database),
            project_key="demo",
            expected_generation=team.generation,
            evidence=DecommissionEvidence(
                merge_checkpoint_sha="a" * 40,
                cleanup_receipt="evt-cleanup",
                fold_destination="other",
                fold_reference="INFRA-1",
            ),
            configured_projects=(),
            topology_projects=(),
        )
    # Past the live-team check: a role-named state is not ``NOT_LIVE``.
    assert refused.value.reason_code == "CHECKPOINT_UNPROVEN"


@pytest.mark.parametrize("spelling", sorted(SPELLINGS))
def test_builder_seat_reads_the_team_member_in_either_spelling(
    teams: ProjectTeamService, database: Database, db_path: Path, spelling: str
) -> None:
    _builder_bound(teams, database, db_path, spelling)
    with database.transaction() as connection:
        connection.execute("UPDATE project_cells SET state = 'retired'")

    with database.read_snapshot() as snap:
        assert builder_session_ids(snap, "demo") == frozenset({"sess-cell-1"})
        assert builder_profile_aliases(snap, "demo") == frozenset({"max-c"})


@pytest.mark.parametrize("spelling", sorted(SPELLINGS))
def test_profile_rollout_shows_the_duo_in_either_spelling(
    teams: ProjectTeamService, database: Database, db_path: Path, spelling: str
) -> None:
    _reviewer_bound(teams, database, db_path, spelling)

    view = ProfileRolloutService(database, roles=RoleBindingsConfig()).snapshot()

    (duo,) = view.duos
    assert (duo.project_key, duo.team_state) == ("demo", SPELLINGS[spelling][1])
    assert duo.implementer is None
    assert duo.reviewer is not None and duo.reviewer.seat_id == "thread-1"


# -- pattern guard -------------------------------------------------------------

_STATE_LITERAL = re.compile(r"\b(fable|sol|builder|reviewer)_bound\b")
_COLUMN_LITERAL = re.compile(
    r"\b(fable_(cell_id|session_id|profile_alias|generation)"
    r"|sol_(thread_id|generation|model|provider))\b"
)
_NAMES_MODULE = SRC / "project_team_names.py"


def _docstring_nodes(tree: ast.AST) -> set[int]:
    ids: set[int] = set()
    for node in ast.walk(tree):
        body = getattr(node, "body", None)
        if isinstance(body, list) and body:
            first = body[0]
            if (
                isinstance(first, ast.Expr)
                and isinstance(first.value, ast.Constant)
                and isinstance(first.value.value, str)
            ):
                ids.add(id(first.value))
    return ids


def raw_team_name_literals(root: Path) -> list[str]:
    """Every non-docstring string literal under ``root`` that names a
    ``project_teams`` bound state or member column outside the layer."""

    found: list[str] = []
    for path in sorted(root.rglob("*.py")):
        if path == _NAMES_MODULE:
            continue
        tree = ast.parse(path.read_text(), filename=str(path))
        docstrings = _docstring_nodes(tree)
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Constant)
                and isinstance(node.value, str)
                and id(node) not in docstrings
                and (
                    _STATE_LITERAL.search(node.value)
                    or _COLUMN_LITERAL.search(node.value)
                )
            ):
                found.append(f"{path.relative_to(root)}:{node.lineno}: {node.value!r}")
    return found


def test_no_raw_team_state_or_column_literal_outside_the_layer() -> None:
    assert raw_team_name_literals(SRC) == []


def test_the_guard_catches_a_new_raw_comparison(tmp_path: Path) -> None:
    (tmp_path / "reader.py").write_text(
        'def f(team):\n    return team.state == "sol_bound"\n'
    )
    (tmp_path / "sql.py").write_text('Q = "SELECT fable_cell_id FROM project_teams"\n')
    assert len(raw_team_name_literals(tmp_path)) == 2
