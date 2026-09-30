"""INFRA-518 (INFRA-400 slice 4): ``worktree_leases.writer_role`` is named
for the role (``builder`` / ``reviewer``), and every reader accepts the
pre-rename spelling (``fable`` / ``sol``) for ever.

Two halves:

* the helper contract in :mod:`hermes_orchestrator.writer_roles` (state
  A mints the legacy spelling; the flip is the ``MINTED_WRITER_ROLES``
  table);
* a source scan that fails if a raw writer-role comparison, a literal
  SQL predicate, or a literal minted spelling is reintroduced anywhere
  in ``src`` -- the same guard shape as ``test_command_surface_names``.
"""

from __future__ import annotations

import ast
import json
import re
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path

import pytest

from hermes_orchestrator import writer_roles
from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventStore
from hermes_orchestrator.worktrees import (
    CleanupBlocked,
    WorktreeLeaseInput,
    WorktreeLeases,
    WriterTransferRefused,
)
from hermes_orchestrator.writer_roles import (
    BUILDER_WRITER,
    RELINQUISHED_WRITER,
    REVIEWER_WRITER,
    WRITER_ROLES,
    canonical_writer_role,
    minted_writer_role,
    writer_role_spellings,
    writer_role_sql_in,
)
from tests.test_worktrees import _seed_live_development_seat

SRC = Path(__file__).resolve().parents[1] / "src" / "hermes_orchestrator"
HELPER_MODULE = SRC / "writer_roles.py"


# --------------------------------------------------------------------
# 1. The helper contract
# --------------------------------------------------------------------


@pytest.mark.parametrize(
    ("stored", "canonical"),
    [
        ("fable", BUILDER_WRITER),
        ("builder", BUILDER_WRITER),
        ("sol", REVIEWER_WRITER),
        ("reviewer", REVIEWER_WRITER),
        ("relinquished", RELINQUISHED_WRITER),
    ],
)
def test_both_spellings_canonicalize_to_the_role(stored: str, canonical: str) -> None:
    assert canonical_writer_role(stored) == canonical
    assert set(writer_role_spellings(stored)) == set(
        writer_role_spellings(canonical)
    )


def test_an_unknown_role_never_equals_a_role_and_matches_only_itself() -> None:
    assert canonical_writer_role("merger") == "merger"
    assert canonical_writer_role(None) is None
    assert "merger" not in WRITER_ROLES
    assert writer_role_spellings("merger") == ("merger", "merger")
    with pytest.raises(ValueError):
        minted_writer_role("merger")


def test_state_b_mints_the_role_named_spelling() -> None:
    """INFRA-525: state B (this table, as shipped now) mints the role
    name itself. B -> A rollback stays safe because state A's readers
    (:func:`canonical_writer_role`, :func:`writer_role_spellings`)
    already accept the role-named spelling -- they never changed."""

    assert dict(writer_roles.MINTED_WRITER_ROLES) == {
        BUILDER_WRITER: BUILDER_WRITER,
        REVIEWER_WRITER: REVIEWER_WRITER,
        RELINQUISHED_WRITER: RELINQUISHED_WRITER,
    }
    assert minted_writer_role(BUILDER_WRITER) == BUILDER_WRITER
    assert minted_writer_role("fable") == BUILDER_WRITER
    assert minted_writer_role(REVIEWER_WRITER) == REVIEWER_WRITER
    assert minted_writer_role(RELINQUISHED_WRITER) == RELINQUISHED_WRITER


def test_state_a_can_be_simulated_by_monkeypatching_the_legacy_table(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The helper contract is symmetric: pointing
    :data:`writer_roles.MINTED_WRITER_ROLES` at the legacy spellings (what
    state A, INFRA-518, shipped) mints ``fable`` / ``sol`` again -- the
    ONE table decides everything :func:`minted_writer_role` returns."""

    monkeypatch.setattr(
        writer_roles, "MINTED_WRITER_ROLES", dict(writer_roles.LEGACY_WRITER_SPELLINGS)
    )
    assert minted_writer_role(BUILDER_WRITER) == "fable"
    assert minted_writer_role("sol") == "sol"
    assert minted_writer_role(REVIEWER_WRITER) == "sol"
    assert minted_writer_role(RELINQUISHED_WRITER) == "relinquished"


def test_the_sql_in_list_names_both_spellings() -> None:
    assert writer_role_sql_in(BUILDER_WRITER) == "('builder', 'fable')"
    assert writer_role_sql_in("sol") == "('reviewer', 'sol')"


# --------------------------------------------------------------------
# 2. Through the lease service: acquire, transfer and back, CAS
# --------------------------------------------------------------------

NOW = datetime(2026, 9, 23, 12, tzinfo=UTC)
SHA_A = "a" * 40


@pytest.fixture
def database(tmp_path: Path) -> Iterator[Database]:
    value = Database.open(tmp_path / "state.db")
    try:
        yield value
    finally:
        value.close()


@pytest.fixture
def leases(database: Database) -> WorktreeLeases:
    ids = iter(f"wt-{n}" for n in range(1, 50))
    return WorktreeLeases(
        database, EventStore(database), now=lambda: NOW, ids=lambda: next(ids)
    )


def _register(leases: WorktreeLeases) -> str:
    return leases.register(
        WorktreeLeaseInput(
            project_key="demo",
            issue_id="ENG-518",
            repo_path="/repo",
            path="/repo/.worktrees/eng-518",
            branch="feature/eng-518",
            remote="origin",
        )
    ).lease_id


def _stored(database: Database, lease_id: str) -> tuple[str, int]:
    row = database.execute(
        "SELECT writer_role, writer_generation FROM worktree_leases "
        "WHERE lease_id = ?",
        (lease_id,),
    ).fetchone()
    return str(row["writer_role"]), int(row["writer_generation"])


def _restore(database: Database, lease_id: str, spelling: str) -> None:
    """Stand in for a row the OTHER binary wrote (same role, other
    spelling, same generation)."""

    with database.transaction() as connection:
        connection.execute(
            "UPDATE worktree_leases SET writer_role = ? WHERE lease_id = ?",
            (spelling, lease_id),
        )


def _transfer_payloads(database: Database) -> list[dict[str, object]]:
    return [
        json.loads(row["payload_json"])
        for row in database.execute(
            "SELECT payload_json FROM events "
            "WHERE event_type = 'worktree.writer_transferred' ORDER BY rowid"
        ).fetchall()
    ]


@pytest.mark.parametrize(
    ("mint_legacy", "minted"), [(True, "fable"), (False, "builder")]
)
def test_acquire_writes_the_minted_spelling_explicitly(
    leases: WorktreeLeases,
    database: Database,
    monkeypatch: pytest.MonkeyPatch,
    mint_legacy: bool,
    minted: str,
) -> None:
    """The INSERT names ``writer_role`` itself (the column DEFAULT is still
    ``'fable'`` from migration 0063), so the flip is the one table."""

    monkeypatch.setattr(
        writer_roles,
        "MINTED_WRITER_ROLES",
        dict(writer_roles.LEGACY_WRITER_SPELLINGS)
        if mint_legacy
        else {role: role for role in WRITER_ROLES},
    )
    lease_id = _register(leases)
    assert _stored(database, lease_id) == (minted, 1)
    assert leases.get(lease_id).writer_role == minted


def test_state_b_mints_the_role_name_through_insert_transfer_and_relinquish(
    leases: WorktreeLeases,
    database: Database,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """State B: :data:`writer_roles.MINTED_WRITER_ROLES` flips to the role
    names. The lease INSERT, a transfer, and a relinquish each then mint
    ``'builder'`` / ``'reviewer'`` / ``'relinquished'`` -- and every CAS
    still matches a row stored in the legacy spelling, because the read
    side (:func:`writer_role_spellings`) never changed."""

    monkeypatch.setattr(
        writer_roles, "MINTED_WRITER_ROLES", {role: role for role in WRITER_ROLES}
    )

    lease_id = _register(leases)
    assert _stored(database, lease_id) == (BUILDER_WRITER, 1)
    assert leases.get(lease_id).writer_role == BUILDER_WRITER

    # A legacy row (the OTHER binary's spelling) is still matched by the
    # transfer CAS, and the journal records the spelling it moved FROM.
    _restore(database, lease_id, "fable")
    handed = leases.transfer_writer(
        lease_id,
        expected_writer_role="fable",
        expected_writer_ref=None,
        to_writer_role=REVIEWER_WRITER,
        to_writer_ref="thr-1:1",
        observed_head=SHA_A,
        tree_clean=True,
        submitted_candidate_sha=SHA_A,
    )
    assert handed.writer_role == REVIEWER_WRITER
    assert _stored(database, lease_id) == (REVIEWER_WRITER, 2)
    [transfer] = _transfer_payloads(database)
    assert transfer["from_writer_role"] == "fable"
    assert transfer["to_writer_role"] == REVIEWER_WRITER

    _restore(database, lease_id, "sol")
    returned = leases.transfer_writer(
        lease_id,
        expected_writer_role="sol",
        expected_writer_ref="thr-1:1",
        to_writer_role=BUILDER_WRITER,
        to_writer_ref=None,
        observed_head=SHA_A,
        tree_clean=True,
        clear_submitted_candidate=True,
    )
    assert returned.writer_role == BUILDER_WRITER
    assert _stored(database, lease_id) == (BUILDER_WRITER, 3)

    _seed_live_development_seat(
        database,
        issue_id="ENG-518",
        cell_id="cell-state-b-relinquish",
        session_id="session-state-b-relinquish",
    )
    _restore(database, lease_id, "fable")
    relinquished = leases.relinquish_writer(
        lease_id,
        expected_writer_generation=3,
        session_id="session-state-b-relinquish",
    )
    assert relinquished.writer_role == RELINQUISHED_WRITER
    assert _stored(database, lease_id) == (RELINQUISHED_WRITER, 4)


@pytest.mark.parametrize("builder_stored", ["fable", "builder"])
@pytest.mark.parametrize("reviewer_stored", ["sol", "reviewer"])
@pytest.mark.parametrize("caller", ["legacy", "role"])
def test_transfer_to_reviewer_and_back_across_spellings(
    leases: WorktreeLeases,
    database: Database,
    builder_stored: str,
    reviewer_stored: str,
    caller: str,
) -> None:
    """Every combination of stored spelling and caller spelling moves the
    lease; state B writes the role-name spelling; the journal records the
    stored spelling moved FROM and the minted one moved TO."""

    builder = "fable" if caller == "legacy" else BUILDER_WRITER
    reviewer = "sol" if caller == "legacy" else REVIEWER_WRITER
    lease_id = _register(leases)
    _restore(database, lease_id, builder_stored)

    handed = leases.transfer_writer(
        lease_id,
        expected_writer_role=builder,
        expected_writer_ref=None,
        to_writer_role=reviewer,
        to_writer_ref="thr-1:1",
        observed_head=SHA_A,
        tree_clean=True,
        submitted_candidate_sha=SHA_A,
    )
    assert handed.writer_role == "reviewer"
    assert _stored(database, lease_id) == ("reviewer", 2)

    _restore(database, lease_id, reviewer_stored)
    leases.prove_writer(
        lease_id, expected_writer_role=reviewer, submitted_candidate_sha=SHA_A
    )
    returned = leases.transfer_writer(
        lease_id,
        expected_writer_role=reviewer,
        expected_writer_ref="thr-1:1",
        to_writer_role=builder,
        to_writer_ref=None,
        observed_head=SHA_A,
        tree_clean=True,
        clear_submitted_candidate=True,
    )
    assert returned.writer_role == "builder"
    assert _stored(database, lease_id) == ("builder", 3)
    assert [
        (p["from_writer_role"], p["to_writer_role"], p["writer_generation"])
        for p in _transfer_payloads(database)
    ] == [(builder_stored, "reviewer", 2), (reviewer_stored, "builder", 3)]


@pytest.mark.parametrize("stored", ["fable", "builder"])
def test_a_transfer_to_the_role_already_held_refuses_in_either_spelling(
    leases: WorktreeLeases, database: Database, stored: str
) -> None:
    lease_id = _register(leases)
    _restore(database, lease_id, stored)
    before = _stored(database, lease_id)
    with pytest.raises(CleanupBlocked, match="already writer role"):
        leases.transfer_writer(
            lease_id,
            expected_writer_role=BUILDER_WRITER,
            expected_writer_ref=None,
            to_writer_role="fable",
            to_writer_ref=None,
            observed_head=SHA_A,
            tree_clean=True,
        )
    assert _stored(database, lease_id) == before
    assert _transfer_payloads(database) == []


@pytest.mark.parametrize("stored", ["sol", "reviewer"])
def test_the_wrong_role_refuses_in_either_spelling(
    leases: WorktreeLeases, database: Database, stored: str
) -> None:
    lease_id = _register(leases)
    _restore(database, lease_id, stored)
    with pytest.raises(WriterTransferRefused):
        leases.prove_writer(
            lease_id, expected_writer_role="fable", submitted_candidate_sha=None
        )
    with pytest.raises(CleanupBlocked, match="not the expected"):
        leases.transfer_writer(
            lease_id,
            expected_writer_role=BUILDER_WRITER,
            expected_writer_ref=None,
            to_writer_role=REVIEWER_WRITER,
            to_writer_ref="thr-1:1",
            observed_head=SHA_A,
            tree_clean=True,
            submitted_candidate_sha=SHA_A,
        )
    assert _stored(database, lease_id) == (stored, 1)


@pytest.mark.parametrize("stored", ["fable", "builder"])
@pytest.mark.parametrize("claimed_as", ["fable", "builder"])
def test_the_checkpoint_claim_cas_matches_either_spelling_at_its_generation(
    leases: WorktreeLeases, database: Database, stored: str, claimed_as: str
) -> None:
    """Competing mutation: the CAS is ``writer_role IN (both spellings)
    AND writer_generation = ?`` -- a claim taken at a generation another
    writer has since moved loses (zero writes), whatever the spelling;
    one at the live generation wins, whatever the spelling."""

    lease_id = _register(leases)
    _restore(database, lease_id, stored)
    with database.transaction() as connection:
        connection.execute(
            "UPDATE worktree_leases SET writer_generation = 2 WHERE lease_id = ?",
            (lease_id,),
        )
    before = dict(
        database.execute(
            "SELECT * FROM worktree_leases WHERE lease_id = ?", (lease_id,)
        ).fetchone()
    )

    with pytest.raises(CleanupBlocked, match="writer changed"):
        leases.claim_checkpoint(
            lease_id,
            owner="checkpoint:stale",
            expected_writer_role=claimed_as,
            expected_writer_generation=1,
        )
    after = database.execute(
        "SELECT * FROM worktree_leases WHERE lease_id = ?", (lease_id,)
    ).fetchone()
    assert dict(after) == before

    claimed = leases.claim_checkpoint(
        lease_id,
        owner="checkpoint:live",
        expected_writer_role=claimed_as,
        expected_writer_generation=2,
    )
    assert claimed.cleanup_owner == "checkpoint:live"
    assert claimed.writer_role == stored


# --------------------------------------------------------------------
# 3. The source scan
# --------------------------------------------------------------------

_ROLE_LITERALS = frozenset({"fable", "sol", "builder", "reviewer", "relinquished"})
#: A SQL predicate (not a SET) comparing writer_role with ``=``/``!=``,
#: or a literal role spelling written into SQL.
_SQL_PREDICATE = re.compile(
    r"(?:WHERE|AND|OR|ON)\s+(?:\w+\.)?writer_role\s*(?:=|!=|<>)", re.IGNORECASE
)
_SQL_LITERAL = re.compile(
    r"writer_role\s*(?:=|!=|<>|IN\s*\()\s*'(?:fable|sol|builder|reviewer)'",
    re.IGNORECASE,
)


def _names_writer_role(node: ast.AST) -> bool:
    """An expression that reads a writer role RAW: ``x.writer_role``,
    ``row["writer_role"]``, ``payload["to_writer_role"]``, a name like
    ``expected_writer_role``, ``writer[0]`` (``writer_of``'s tuple), or
    ``str(...)`` of any of those. ``canonical_writer_role(...)`` is the
    one sanctioned wrapper and never counts."""

    if isinstance(node, ast.Call):
        if isinstance(node.func, ast.Name) and node.func.id == "str":
            return any(_names_writer_role(arg) for arg in node.args)
        return False
    if isinstance(node, ast.Attribute):
        return node.attr.endswith("writer_role")
    if isinstance(node, ast.Name):
        return node.id.endswith("writer_role")
    if isinstance(node, ast.Subscript):
        key = node.slice
        if isinstance(key, ast.Constant) and isinstance(key.value, str):
            return key.value.endswith("writer_role")
        return (
            isinstance(node.value, ast.Name)
            and node.value.id == "writer"
            and isinstance(key, ast.Constant)
            and key.value == 0
        )
    return False


def _is_role_literal(node: ast.AST) -> bool:
    return isinstance(node, ast.Constant) and node.value in _ROLE_LITERALS


def _string_parts(node: ast.AST) -> list[str]:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return [node.value]
    if isinstance(node, ast.JoinedStr):
        return [
            part.value
            for part in node.values
            if isinstance(part, ast.Constant) and isinstance(part.value, str)
        ]
    return []


def _violations(path: Path) -> list[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    found: list[str] = []
    label = path.relative_to(SRC.parent) if path.is_relative_to(SRC.parent) else path

    def report(node: ast.AST, what: str) -> None:
        found.append(f"{label}:{node.lineno}: {what}")

    # A bare string statement is a docstring (prose), never executed SQL.
    prose = {
        id(node.value)
        for node in ast.walk(tree)
        if isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant)
    }
    for node in ast.walk(tree):
        if id(node) in prose:
            continue
        if isinstance(node, ast.Compare):
            operands = [node.left, *node.comparators]
            if all(
                isinstance(o, ast.Constant) and o.value is None
                for o in operands[1:]
            ):
                continue
            if any(_names_writer_role(o) for o in operands):
                report(node, "raw writer_role comparison")
            elif any(_is_role_literal(o) for o in operands) and any(
                "writer" in ast.unparse(o) for o in operands
            ):
                report(node, "writer compared with a literal role spelling")
        elif isinstance(node, ast.keyword) and node.arg:
            if node.arg.endswith("writer_role") and _is_role_literal(node.value):
                report(node.value, f"literal {node.arg}=")
            if (
                node.arg == "expected_writer"
                and isinstance(node.value, ast.Tuple)
                and node.value.elts
                and _is_role_literal(node.value.elts[0])
            ):
                report(node.value, "literal expected_writer role")
        elif isinstance(node, ast.Dict):
            for key, value in zip(node.keys, node.values, strict=True):
                if (
                    isinstance(key, ast.Constant)
                    and isinstance(key.value, str)
                    and key.value.endswith("writer_role")
                    and value is not None
                    and _is_role_literal(value)
                ):
                    report(value, f"literal {key.value!r} payload value")
        elif isinstance(node, ast.arguments):
            params = [*node.posonlyargs, *node.args]
            defaulted = params[len(params) - len(node.defaults) :]
            pairs = list(zip(defaulted, node.defaults, strict=True))
            pairs += [
                (arg, default)
                for arg, default in zip(
                    node.kwonlyargs, node.kw_defaults, strict=True
                )
                if default is not None
            ]
            for arg, default in pairs:
                if arg.arg.endswith("writer_role") and _is_role_literal(default):
                    report(default, f"literal default for {arg.arg}")
        for text in _string_parts(node):
            if _SQL_PREDICATE.search(text):
                report(node, "SQL writer_role = ... (use IN both spellings)")
            if _SQL_LITERAL.search(text):
                report(node, "SQL literal writer_role spelling")
    return found


def test_no_raw_writer_role_comparison_is_reintroduced() -> None:
    """Every reader compares a writer role through
    ``canonical_writer_role`` and every SQL predicate through both
    spellings; every written spelling comes from ``minted_writer_role``.
    Docstrings and comments are prose and are not scanned (ast drops
    comments; a docstring is never a Compare or an SQL predicate)."""

    violations: list[str] = []
    for path in sorted(SRC.rglob("*.py")):
        if path == HELPER_MODULE:
            continue
        violations.extend(_violations(path))
    assert violations == []


def test_the_scan_catches_each_reintroduced_shape(tmp_path: Path) -> None:
    """The guard is not vacuous: each shape it forbids is caught."""

    sample = tmp_path / "sample.py"
    body = '''
def f(lease, row, writer, payload, connection):
    a = lease.writer_role == "sol"
    b = str(row["writer_role"]) != "fable"
    c = writer[0] != "sol"
    d = payload["from_writer_role"] == "sol"
    e = lease.writer_role == other.writer_role
    connection.execute("SELECT 1 FROM worktree_leases WHERE writer_role = 'fable'")
    connection.execute("UPDATE worktree_leases SET x = 1 WHERE writer_role = ?")
    g(expected_writer_role="sol", to_writer_role="fable")
    h(expected_writer=("fable", 1))
    return {"to_writer_role": "fable"}


def k(expected_writer_role: str = "sol"):
    return canonical_writer_role(expected_writer_role) is None
'''
    sample.write_text(body, encoding="utf-8")
    found = _violations(sample)
    kinds = "\n".join(found)
    assert kinds.count("raw writer_role comparison") == 5
    assert "writer compared with a literal" not in kinds
    assert kinds.count("SQL writer_role = ...") == 2
    assert kinds.count("SQL literal writer_role spelling") == 1
    assert "literal expected_writer_role=" in kinds
    assert "literal to_writer_role=" in kinds
    assert "literal expected_writer role" in kinds
    assert "literal 'to_writer_role' payload value" in kinds
    assert "literal default for expected_writer_role" in kinds
