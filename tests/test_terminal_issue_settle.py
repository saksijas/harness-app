"""INFRA-531: one terminal-issue settle chokepoint.

Two kinds of proof live here:

* a source guard: every write of ``admitted_issues.state`` in
  ``src/hermes_orchestrator`` either writes a literal non-terminal state
  or sits in a function that calls ``settle_terminal_issue_in``;
* entry-point proofs against the real sqlite schema: a Done written
  through ``QueueService.transition`` (merge settlement, acceptance and
  Linear reconcile all land in its shared ``_apply_transition``) or
  ``QueueService.complete`` settles every open record of the issue in
  the same transaction, a replay writes nothing, and the settle refuses
  a non-terminal or foreign issue with zero writes.

The cleanup-pass sweep (``WorktreeLeases.settle_done_issues``) is proven
through ``WorktreeCustodian.reclaim_requested`` in
``tests/test_worktrees.py``, next to the INFRA-471 tests it widens.
"""

from __future__ import annotations

import ast
import json
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from hermes_orchestrator.db import Database
from hermes_orchestrator.domain import AdmissionRequest, IssueState
from hermes_orchestrator.events import EventStore
from hermes_orchestrator.queue import (
    TERMINAL_ISSUE_STATES,
    QueueService,
    TerminalIssueNotSettleable,
    settle_terminal_issue_in,
)
from hermes_orchestrator.work_claims import WorkClaims
from hermes_orchestrator.worktrees import WorktreeLeases
from tests.test_queue import _bind_manual, _plan_rework_packet

SRC = Path(__file__).resolve().parents[1] / "src" / "hermes_orchestrator"
SETTLE = "settle_terminal_issue_in"

# -- the source guard -------------------------------------------------------

_WRITE_SQL = re.compile(
    r"\b(UPDATE|INSERT\s+(?:OR\s+\w+\s+)?INTO|REPLACE\s+INTO)\s+admitted_issues\b",
    re.IGNORECASE,
)
_STATE_ASSIGN = re.compile(r"(?<![\w.])state\s*=\s*(\?|'[^']*')", re.IGNORECASE)


def _sql_text(node: ast.AST) -> tuple[str, list[ast.AST]] | None:
    """The SQL text of a literal (implicit concatenation, ``+`` chains
    and f-strings included) and the nodes it was built from."""

    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value, [node]
    if isinstance(node, ast.JoinedStr):
        parts = [
            value.value if isinstance(value, ast.Constant) else "{}"
            for value in node.values
        ]
        return "".join(parts), [node]
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left, right = _sql_text(node.left), _sql_text(node.right)
        if left is None or right is None:
            return None
        return left[0] + right[0], left[1] + right[1]
    return None


def _state_parameter_index(sql: str) -> tuple[int | None, str | None]:
    """``(index of the ? bound to state, None)`` or ``(None, literal)``.

    ``(None, None)`` means the statement never writes ``state``."""

    kind = _WRITE_SQL.search(sql)
    assert kind is not None
    if kind.group(1).upper() == "UPDATE":
        set_clause = re.split(r"\bWHERE\b", sql, maxsplit=1, flags=re.IGNORECASE)[0]
        match = _STATE_ASSIGN.search(set_clause)
        if match is None:
            return None, None
        if match.group(1) != "?":
            return None, match.group(1).strip("'")
        return set_clause[: match.start()].count("?"), None
    columns = re.search(r"admitted_issues\s*\(([^)]*)\)", sql, re.IGNORECASE)
    values = re.search(r"\bVALUES\s*\(([^)]*)\)", sql, re.IGNORECASE)
    assert columns is not None and values is not None, sql
    names = [name.strip() for name in columns.group(1).split(",")]
    slots = [slot.strip() for slot in values.group(1).split(",")]
    if "state" not in names:
        return None, None
    slot = slots[names.index("state")]
    if slot != "?":
        return None, slot.strip("'")
    return slots[: names.index("state")].count("?"), None


def _is_non_terminal_literal(node: ast.AST) -> bool:
    if isinstance(node, ast.Constant):
        return isinstance(node.value, str) and node.value not in TERMINAL_ISSUE_STATES
    # ``IssueState.<MEMBER>.value``
    if (
        isinstance(node, ast.Attribute)
        and node.attr == "value"
        and isinstance(node.value, ast.Attribute)
        and isinstance(node.value.value, ast.Name)
        and node.value.value.id == "IssueState"
    ):
        member = getattr(IssueState, node.value.attr, None)
        return member is not None and member.value not in TERMINAL_ISSUE_STATES
    return False


def _calls_settle(function: ast.AST) -> bool:
    for node in ast.walk(function):
        if isinstance(node, ast.Call):
            target = node.func
            name = (
                target.attr
                if isinstance(target, ast.Attribute)
                else getattr(target, "id", None)
            )
            if name == SETTLE:
                return True
    return False


def terminal_state_write_violations(source: str, filename: str) -> list[str]:
    """Every write of ``admitted_issues.state`` in ``source`` that can put
    a terminal state without its function calling the settle."""

    tree = ast.parse(source, filename)
    parents: dict[ast.AST, ast.AST] = {}
    for parent in ast.walk(tree):
        for child in ast.iter_child_nodes(parent):
            parents[child] = parent
    docstrings = {
        id(node.value)
        for node in ast.walk(tree)
        if isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant)
    }

    def enclosing_function(node: ast.AST) -> ast.AST | None:
        while node in parents:
            node = parents[node]
            if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
                return node
        return None

    violations: list[str] = []
    consumed: set[int] = set()
    for call in ast.walk(tree):
        if not isinstance(call, ast.Call) or not call.args:
            continue
        found = _sql_text(call.args[0])
        if found is None or _WRITE_SQL.search(found[0]) is None:
            continue
        sql, nodes = found
        consumed.update(id(node) for node in nodes)
        where = f"{filename}:{call.lineno}"
        index, literal = _state_parameter_index(sql)
        if index is None and literal is None:
            continue
        if literal is not None:
            if literal not in TERMINAL_ISSUE_STATES:
                continue
            safe = False
        else:
            parameters = call.args[1] if len(call.args) > 1 else None
            safe = (
                isinstance(parameters, ast.Tuple | ast.List)
                and index is not None
                and index < len(parameters.elts)
                and _is_non_terminal_literal(parameters.elts[index])
            )
        if safe:
            continue
        function = enclosing_function(call)
        if function is None or not _calls_settle(function):
            violations.append(
                f"{where}: admitted_issues.state may be written terminal "
                f"without {SETTLE}"
            )
    for node in ast.walk(tree):
        found = _sql_text(node)
        if (
            found is None
            or id(node) in consumed
            or id(node) in docstrings
            or _WRITE_SQL.search(found[0]) is None
        ):
            continue
        if isinstance(parents.get(node), ast.BinOp):
            continue  # a piece of a chain; the chain itself is checked
        violations.append(
            f"{filename}:{node.lineno}: admitted_issues write SQL the guard "
            "cannot bind to its parameters (pass it inline to execute)"
        )
    return violations


def test_no_terminal_state_write_bypasses_the_settle() -> None:
    """The chokepoint guard (INFRA-531): a new writer of a terminal
    ``admitted_issues.state`` fails here until it settles."""

    violations: list[str] = []
    writes = 0
    for path in sorted(SRC.rglob("*.py")):
        source = path.read_text(encoding="utf-8")
        writes += len(_WRITE_SQL.findall(source))
        violations.extend(
            terminal_state_write_violations(source, str(path.relative_to(SRC)))
        )
    assert violations == []
    # The guard actually saw the known writers (queue, cells,
    # followup_unwind, issue_targeting), not an empty tree.
    assert writes >= 7


@pytest.mark.parametrize(
    "source",
    [
        # a variable state, no settle
        "def f(c, s):\n"
        "    c.execute('UPDATE admitted_issues SET state = ?, updated_at = ? '\n"
        "              'WHERE issue_id = ?', (s.value, 1, 'X'))\n",
        # the Done literal, no settle
        "def f(c):\n"
        "    c.execute('UPDATE admitted_issues SET updated_at = ?, state = ? '\n"
        "              'WHERE issue_id = ?', (1, IssueState.DONE.value, 'X'))\n",
        # a raw SQL literal
        "def f(c):\n"
        "    c.execute(\"UPDATE admitted_issues SET state = 'done' WHERE 1\")\n",
        # an insert straight into done
        "def f(c):\n"
        "    c.execute('INSERT INTO admitted_issues(issue_id, state) '\n"
        "              'VALUES (?, ?)', ('X', 'done'))\n",
        # SQL held in a variable the guard cannot bind
        "def f(c):\n"
        "    sql = 'UPDATE admitted_issues SET state = ? WHERE issue_id = ?'\n"
        "    c.execute(sql, ('queued', 'X'))\n",
    ],
)
def test_the_guard_catches_a_bypassing_writer(source: str) -> None:
    assert terminal_state_write_violations(source, "synthetic.py")


@pytest.mark.parametrize(
    "source",
    [
        "def f(c):\n"
        "    c.execute('UPDATE admitted_issues SET state = ?, updated_at = ? '\n"
        "              'WHERE issue_id = ? AND state = ?',\n"
        "              (IssueState.QUEUED.value, 1, 'X', 'done'))\n",
        "def f(c, s):\n"
        "    c.execute('UPDATE admitted_issues SET state = ? WHERE issue_id = ?',\n"
        "              (s.value, 'X'))\n"
        "    settle_terminal_issue_in(c)\n",
        "def f(c):\n"
        "    c.execute('UPDATE admitted_issues SET priority = ? WHERE state = ?',\n"
        "              (1, 'done'))\n",
    ],
)
def test_the_guard_accepts_a_non_terminal_or_settling_writer(source: str) -> None:
    assert terminal_state_write_violations(source, "synthetic.py") == []


# -- entry points against the real schema ------------------------------------

ISSUE = "ENG-531"
OTHER = "ENG-532"
NODE = "roadmap:eng-531"
CORRECTION = "corr-531"
PACKET = f"rework:{CORRECTION}"
LEASE = f"lease-{ISSUE}"


class Clock:
    def __init__(self) -> None:
        self.value = datetime(2026, 8, 26, 9, 0, tzinfo=UTC)

    def now(self) -> datetime:
        self.value += timedelta(seconds=1)
        return self.value


@pytest.fixture
def database(tmp_path: Path):
    value = Database.open(tmp_path / "state.db")
    try:
        yield value
    finally:
        value.close()


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def claims(database: Database, clock: Clock) -> WorkClaims:
    ids = iter(f"claim-531-{n}" for n in range(1, 50))
    return WorkClaims(
        database, events=EventStore(database), ids=lambda: next(ids), now=clock.now
    )


@pytest.fixture
def queue(database: Database, clock: Clock, claims: WorkClaims) -> QueueService:
    service = QueueService(
        database=database,
        events=EventStore(database),
        registered_projects={"demo"},
        now=clock.now,
        claims=claims,
    )
    service.worktree_leases = WorktreeLeases(
        database, EventStore(database), now=clock.now
    )
    return service


def _admit(queue: QueueService, issue_id: str, instruction_id: str) -> None:
    queue.admit(
        AdmissionRequest(
            issue_id=issue_id,
            project_key="demo",
            linear_priority=2,
            admitted_by="operator",
            instruction_id=instruction_id,
            dependency_ready=True,
        )
    )
    queue.transition(
        issue_id, IssueState.IN_DEVELOPMENT, actor="operator", reason="started"
    )


def _open_records(
    database: Database, tmp_path: Path, queue: QueueService, claims: WorkClaims
) -> str:
    """An in-development issue holding one of every record the settle
    owns, each under its own id: an active claim, a planned rework
    packet, a live lease (``lease-ENG-531``) and a bound roadmap node.
    A second issue holds its own claim, which must survive."""

    _admit(queue, ISSUE, "chat-531")
    _admit(queue, OTHER, "chat-532")
    _plan_rework_packet(database, tmp_path, issue_id=ISSUE, correction_id=CORRECTION)
    _bind_manual(database, node_id=NODE, issue_id=ISSUE)
    claim = claims.open(
        project_key="demo", issue_id=ISSUE, cell_id="cell-dev", role="development"
    )
    claims.open(
        project_key="demo", issue_id=OTHER, cell_id="cell-dev", role="development"
    )
    return claim.claim_id


def _scalar(database: Database, sql: str, *params: object) -> object:
    return database.scalar(sql, params)


def _assert_settled(database: Database, claim_id: str) -> None:
    assert (
        _scalar(database, "SELECT state FROM work_claims WHERE claim_id = ?", claim_id)
        == "closed"
    )
    assert (
        _scalar(
            database,
            "SELECT state FROM subagent_packets WHERE packet_id = ?",
            PACKET,
        )
        == "rejected"
    )
    assert (
        _scalar(database, "SELECT state FROM work_nodes WHERE node_id = ?", NODE)
        == "done"
    )
    assert (
        _scalar(
            database,
            "SELECT cleanup_requested_at IS NOT NULL FROM worktree_leases "
            "WHERE lease_id = ?",
            LEASE,
        )
        == 1
    )
    # INFRA-596: the issue's open correction resolves in the same
    # transaction as the done write, with a recorded reason -- it no
    # longer clutters explain, packets or the board.
    assert (
        _scalar(
            database,
            "SELECT state FROM lead_corrections WHERE correction_id = ?",
            CORRECTION,
        )
        == "resolved"
    )
    # The unrelated issue's claim is untouched.
    assert (
        _scalar(
            database,
            "SELECT count(*) FROM work_claims WHERE issue_id = ? AND state = 'active'",
            OTHER,
        )
        == 1
    )


def _event_count(database: Database) -> int:
    return int(database.scalar("SELECT count(*) FROM events"))


def test_a_transition_to_done_settles_every_open_record_and_replays_as_nothing(
    database: Database, tmp_path: Path, queue: QueueService, claims: WorkClaims
) -> None:
    """The merge-settlement / acceptance / Linear-reconcile route: all of
    them write Done through ``transition``/``transition_if`` and land in
    ``_apply_transition``."""

    claim_id = _open_records(database, tmp_path, queue, claims)

    done = queue.transition(
        ISSUE, IssueState.DONE, actor="codex_merger", reason="merged 531"
    )

    assert done.state is IssueState.DONE
    _assert_settled(database, claim_id)
    assert (
        _scalar(
            database,
            "SELECT cleanup_reason FROM worktree_leases WHERE lease_id = ?",
            LEASE,
        )
        == "issue.done"
    )
    resolved_payload = _scalar(
        database,
        "SELECT payload_json FROM events WHERE event_type = "
        "'lead_correction.resolved' AND aggregate_id = ?",
        CORRECTION,
    )
    assert resolved_payload is not None
    assert json.loads(resolved_payload)["resolution_reason"] == "issue_terminal"
    before = _event_count(database)

    queue.transition(ISSUE, IssueState.DONE, actor="codex_merger", reason="merged 531")

    assert _event_count(database) == before


def test_complete_settles_every_open_record_and_replays_as_nothing(
    database: Database, tmp_path: Path, queue: QueueService, claims: WorkClaims
) -> None:
    claim_id = _open_records(database, tmp_path, queue, claims)

    queue.complete(ISSUE, reason="linear_completed", evidence="https://x/ENG-531")

    _assert_settled(database, claim_id)
    assert (
        _scalar(
            database,
            "SELECT cleanup_reason FROM worktree_leases WHERE lease_id = ?",
            LEASE,
        )
        == "issue.completed"
    )
    before = _event_count(database)

    queue.complete(ISSUE, reason="linear_completed", evidence="https://x/ENG-531")

    assert _event_count(database) == before


@pytest.mark.parametrize(
    ("issue_id", "project_key"),
    [(ISSUE, "demo"), (ISSUE, "other"), ("ENG-404", "demo")],
    ids=["not_terminal", "foreign_project", "unknown_issue"],
)
def test_the_settle_refuses_a_non_terminal_or_foreign_issue_with_zero_writes(
    database: Database,
    tmp_path: Path,
    queue: QueueService,
    claims: WorkClaims,
    issue_id: str,
    project_key: str,
) -> None:
    claim_id = _open_records(database, tmp_path, queue, claims)
    if project_key == "other":
        with database.transaction() as connection:
            connection.execute(
                "UPDATE admitted_issues SET state = 'done' WHERE issue_id = ?",
                (ISSUE,),
            )
    before = _event_count(database)

    with (
        pytest.raises(TerminalIssueNotSettleable),
        database.transaction() as connection,
    ):
        settle_terminal_issue_in(
            connection,
            EventStore(database),
            claims=claims,
            worktree_leases=queue.worktree_leases,
            project_key=project_key,
            issue_id=issue_id,
            now=datetime(2026, 8, 27, tzinfo=UTC),
            reason="issue.done",
            evidence="issue.done",
            cleanup_reason="issue.done",
        )

    assert _event_count(database) == before
    assert (
        _scalar(database, "SELECT state FROM work_claims WHERE claim_id = ?", claim_id)
        == "active"
    )
    assert (
        _scalar(
            database, "SELECT state FROM subagent_packets WHERE packet_id = ?", PACKET
        )
        == "planned"
    )


def test_the_settle_on_a_done_row_with_leftovers_settles_them_once(
    database: Database, tmp_path: Path, queue: QueueService, claims: WorkClaims
) -> None:
    """The leftover shape itself: a row already ``done`` (written before
    a settle step existed) still holding every record. One call settles
    all of them; the second returns an unchanged settlement."""

    claim_id = _open_records(database, tmp_path, queue, claims)
    with database.transaction() as connection:
        connection.execute(
            "UPDATE admitted_issues SET state = 'done' WHERE issue_id = ?", (ISSUE,)
        )

    def settle():
        with database.transaction() as connection:
            return settle_terminal_issue_in(
                connection,
                EventStore(database),
                claims=claims,
                worktree_leases=queue.worktree_leases,
                project_key="demo",
                issue_id=ISSUE,
                now=datetime(2026, 8, 27, tzinfo=UTC),
                reason="issue.done",
                evidence="issue.done",
                cleanup_reason="issue.done",
            )

    first = settle()

    assert first.closed_claims == (claim_id,)
    assert first.retired_packets == (PACKET,)
    assert first.cleanup_requested == (LEASE,)
    assert first.resolved_corrections == (CORRECTION,)
    _assert_settled(database, claim_id)
    before = _event_count(database)

    second = settle()

    assert not second.changed
    assert _event_count(database) == before


# -- the writer hand-back ------------------------------------------------------

CANDIDATE = "d" * 40


def _sol_lease(database: Database) -> None:
    """The issue's lease is Sol-held at ``CANDIDATE`` (a submitted
    candidate no review owns any more)."""

    with database.transaction() as connection:
        connection.execute(
            "UPDATE worktree_leases SET writer_role = 'sol', "
            "writer_ref = 'thread-sol-531', submitted_candidate_sha = ? "
            "WHERE lease_id = ?",
            (CANDIDATE, LEASE),
        )


def _writer(database: Database) -> tuple[object, object]:
    row = database.execute(
        "SELECT writer_role, submitted_candidate_sha FROM worktree_leases "
        "WHERE lease_id = ?",
        (LEASE,),
    ).fetchone()
    return row["writer_role"], row["submitted_candidate_sha"]


def _transfers(database: Database) -> int:
    return int(
        database.scalar(
            "SELECT count(*) FROM events WHERE event_type = "
            "'worktree.writer_transferred' AND aggregate_id = ?",
            (LEASE,),
        )
    )


@pytest.mark.parametrize("route", ["complete", "linear_cancel"])
def test_a_done_write_hands_a_sol_writer_back(
    database: Database,
    tmp_path: Path,
    queue: QueueService,
    claims: WorkClaims,
    route: str,
) -> None:
    """Operator completion and a Linear cancellation (a Done transition
    from ``linear_reconcile``) both return an unowned Sol writer to the
    Builder in the Done transaction; a replay transfers nothing."""

    _open_records(database, tmp_path, queue, claims)
    _sol_lease(database)

    def finish() -> None:
        if route == "complete":
            queue.complete(ISSUE, reason="operator", evidence="https://x/ENG-531")
        else:
            queue.transition(
                ISSUE,
                IssueState.DONE,
                actor="linear_reconcile",
                reason="linear status Canceled",
            )

    finish()

    assert _writer(database) == ("fable", None)
    assert _transfers(database) == 1
    before = _event_count(database)

    finish()

    assert _event_count(database) == before
    assert _transfers(database) == 1


@pytest.mark.parametrize("owner", ["merged_review", "ci_repair_custody"])
def test_a_done_write_leaves_an_owned_sol_writer_alone(
    database: Database,
    tmp_path: Path,
    queue: QueueService,
    claims: WorkClaims,
    owner: str,
) -> None:
    """A merged review of the candidate (its settlement returns the
    writer) or CI repair custody of the branch keeps the Sol writer; the
    rest of the settle still runs."""

    claim_id = _open_records(database, tmp_path, queue, claims)
    _sol_lease(database)
    stamp = "2026-08-26T09:00:00+00:00"
    with database.transaction() as connection:
        if owner == "merged_review":
            connection.execute(
                "INSERT INTO reviews(review_id, project_key, issue_id, event_id, "
                "repository, branch, pr_number, reviewed_sha, state, merge_sha, "
                "reason, projection_json, created_at, updated_at) VALUES "
                "('review:demo:wake-531', 'demo', ?, 'wake-531', 'org/repo', "
                "'feature/x', 14, ?, 'merged', ?, NULL, NULL, ?, ?)",
                (ISSUE, CANDIDATE, "e" * 40, stamp, stamp),
            )
        else:
            connection.execute(
                "INSERT INTO ci_repair_custody(project_key, custody_id, "
                "repository, pr_number, branch, base_branch, head_sha, "
                "aggregate_pr_number, aggregate_designation_revision, "
                "origin_merge_sha, unresolved_merge_sha, lineage_chain_json, "
                "state, merger_thread_id, merger_generation, bound_at, "
                "bound_by, updated_at) VALUES "
                "('demo', 'cust-531', 'org/repo', 14, 'feature/x', 'main', ?, "
                "8, 1, ?, ?, '[]', 'accepting', 'thread-sol-531', 1, ?, "
                "'merger', ?)",
                (CANDIDATE, "e" * 40, "e" * 40, stamp, stamp),
            )

    queue.complete(ISSUE, reason="operator", evidence="https://x/ENG-531")
    _assert_settled(database, claim_id)

    assert _writer(database) == ("sol", CANDIDATE)
    assert _transfers(database) == 0
