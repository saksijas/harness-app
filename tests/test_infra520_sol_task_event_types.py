"""INFRA-520 (INFRA-400 slice 6) state A, INFRA-527 state B: the
``sol_task_*``/
``sol_task_reconcile.*`` event and aggregate types, and the
``ExternalClose`` kind a project decommission mints for a Sol/reviewer
task retirement.

Rules proven here (see docs/infra-520-candidate-notes.md):

* The CANONICAL (role-named) constants never change; every reader
  compares through :func:`canonical_reviewer_task_event` /
  :func:`canonical_reviewer_task_aggregate` /
  :func:`canonical_reviewer_task_external_close_kind` -- never a raw
  literal -- and both spellings resolve to the same canonical value.
* Exactly THREE tables (``MINTED_REVIEWER_TASK_EVENTS``,
  ``MINTED_REVIEWER_TASK_AGGREGATES``,
  ``MINTED_REVIEWER_TASK_EXTERNAL_CLOSE_KINDS``) decide the spelling a
  FRESH row is minted with. State B (INFRA-527, as shipped): the
  role-named spelling, pinned here. State A (INFRA-520) minted the
  legacy spelling; rolling B back to A is a code-only revert of these
  three tables (no column carrying them has a CHECK constraint, so no
  migration is involved). The rollback is proven by monkeypatching the
  tables back to their state-A (legacy) values and driving the real
  production entry points (``SolTaskReconcile``, ``RetireDuplicateSolTask``,
  ``decommission_project``/``close_external``, ``read_task_evidence``),
  never a bare helper call: a rolled-back binary reads every row state
  B wrote, and state B reads every row state A wrote.
* No module outside ``events.py`` spells one of the ten banned OLD
  literals directly (a keyword argument, a comparison, or a container
  element) -- only :mod:`hermes_orchestrator.events`'s minted constants
  and the ``typing.Literal`` type declarations that must repeat the
  string by construction.
"""

# ruff: noqa: F811 -- the ``database``/``db``/``rpc`` fixtures are
# imported by name so pytest can see them; every test/helper function's
# same-named parameter is that fixture request, not a real redefinition.

from __future__ import annotations

import ast
import json
from pathlib import Path

import pytest

import hermes_orchestrator
from hermes_orchestrator import events
from hermes_orchestrator.codex_merger import MERGER_MODEL, MERGER_PROVIDER
from hermes_orchestrator.db import Database
from hermes_orchestrator.events import (
    REVIEWER_TASK_AGGREGATE,
    REVIEWER_TASK_AGGREGATE_ALIASES,
    REVIEWER_TASK_EVENT_ALIASES,
    REVIEWER_TASK_EXTERNAL_CLOSE_KIND,
    REVIEWER_TASK_EXTERNAL_CLOSE_KIND_ALIASES,
    REVIEWER_TASK_RECONCILE_AGGREGATE,
    REVIEWER_TASK_RECONCILE_COMPLETED_EVENT,
    REVIEWER_TASK_RECONCILE_REFUSED_EVENT,
    REVIEWER_TASK_RECONCILE_RETRY_PENDING_EVENT,
    REVIEWER_TASK_RETIRE_REFUSED_EVENT,
    REVIEWER_TASK_RETIRED_EVENT,
    REVIEWER_TASK_RETIREMENT_AGGREGATE,
    REVIEWER_TASK_RETIREMENT_INTENDED_EVENT,
    SOL_TASK_AGGREGATE,
    SOL_TASK_EXTERNAL_CLOSE_KIND,
    SOL_TASK_RECONCILE_AGGREGATE,
    SOL_TASK_RECONCILE_COMPLETED_EVENT,
    SOL_TASK_RECONCILE_REFUSED_EVENT,
    SOL_TASK_RECONCILE_RETRY_PENDING_EVENT,
    SOL_TASK_RETIRE_REFUSED_EVENT,
    SOL_TASK_RETIRED_EVENT,
    SOL_TASK_RETIREMENT_AGGREGATE,
    SOL_TASK_RETIREMENT_INTENDED_EVENT,
    EventStore,
    canonical_reviewer_task_aggregate,
    canonical_reviewer_task_event,
    canonical_reviewer_task_external_close_kind,
    is_reviewer_task_external_close_kind,
    minted_reviewer_task_aggregate,
    minted_reviewer_task_event,
    minted_reviewer_task_external_close_kind,
)
from hermes_orchestrator.project_decommission import (
    external_fence_target,
)
from hermes_orchestrator.project_teams import ProjectTeamService
from hermes_orchestrator.sol_task_reconcile import (
    RetireDuplicateSolTask,
    SolTaskReconcile,
)
from tests import task_evidence_fixtures as fx
from tests.test_codex_merger import FakeRpc, _merger_for
from tests.test_project_decommission import (
    _decommission,
    _event_types,
    database,  # noqa: F401
    seed_empty_duo,
)
from tests.test_project_decommission_external import (
    ALIVE,
    _external_items,
    _FakeArchiver,
    _FakeChannelLaunch,
    _FakeWorkspaceCloser,
    _receipt_row,
    _replay,
    _retirement_state,
)
from tests.test_project_teams import bind_ready, seed_channel
from tests.test_sol_task_reconcile import NOW
from tests.test_task_evidence import (
    _read,
    db,  # noqa: F401
)

SOURCE_ROOT = Path(hermes_orchestrator.__file__).resolve().parent
OWNER_MODULE = "events.py"


@pytest.fixture
def rpc() -> FakeRpc:
    return FakeRpc()

#: The ten OLD (model-named) literals no module but ``events.py`` may
#: spell directly -- derived from the alias tables themselves so this
#: test can never drift from what :mod:`hermes_orchestrator.events`
#: actually mints.
BANNED_LITERALS = (
    frozenset(REVIEWER_TASK_EVENT_ALIASES)
    | frozenset(REVIEWER_TASK_AGGREGATE_ALIASES)
    | frozenset(REVIEWER_TASK_EXTERNAL_CLOSE_KIND_ALIASES)
)


class _BannedLiteralFinder(ast.NodeVisitor):
    """Every bare string constant equal to a banned literal, anywhere in
    the module, EXCEPT inside a ``typing.Literal[...]`` subscript (a
    type declaration must repeat the string by construction -- it is
    not a runtime comparison or write)."""

    def __init__(self) -> None:
        self.hits: list[tuple[int, str]] = []

    def visit_Subscript(self, node: ast.Subscript) -> None:
        is_type_literal = (
            isinstance(node.value, ast.Name) and node.value.id == "Literal"
        ) or (isinstance(node.value, ast.Attribute) and node.value.attr == "Literal")
        if is_type_literal:
            return
        self.generic_visit(node)

    def visit_Constant(self, node: ast.Constant) -> None:
        if isinstance(node.value, str) and node.value in BANNED_LITERALS:
            self.hits.append((node.lineno, node.value))


def _scan(path: Path) -> list[tuple[int, str]]:
    finder = _BannedLiteralFinder()
    finder.visit(ast.parse(path.read_text(encoding="utf-8")))
    return finder.hits


def test_no_raw_sol_task_literal_outside_the_canonicalizing_helper() -> None:
    """A new raw ``"sol_task..."``/``"sol_task_reconcile..."`` literal
    anywhere but ``events.py`` fails here until it is routed through a
    ``minted_reviewer_task_*`` helper (writer) or a
    ``canonical_reviewer_task_*``/``is_reviewer_task_external_close_kind``
    helper (reader)."""

    offenders: dict[str, list[tuple[int, str]]] = {}
    for path in sorted(SOURCE_ROOT.rglob("*.py")):
        module = str(path.relative_to(SOURCE_ROOT))
        if module == OWNER_MODULE:
            continue
        hits = _scan(path)
        if hits:
            offenders[module] = hits
    assert offenders == {}


def test_owner_module_mints_exactly_the_state_b_role_named_spellings() -> None:
    """Pins the LEGACY constants (fixed forever) and, separately, the
    MINTED tables' STATE B values -- the only three tables the flip
    (INFRA-527) changed, and only in ``events.py``: every canonical value
    now mints itself."""

    assert SOL_TASK_RECONCILE_COMPLETED_EVENT == "sol_task_reconcile.completed"
    assert SOL_TASK_RECONCILE_REFUSED_EVENT == "sol_task_reconcile.refused"
    assert SOL_TASK_RECONCILE_RETRY_PENDING_EVENT == "sol_task_reconcile.retry_pending"
    assert SOL_TASK_RETIRED_EVENT == "sol_task.retired"
    assert SOL_TASK_RETIREMENT_INTENDED_EVENT == "sol_task.retirement_intended"
    assert SOL_TASK_RETIRE_REFUSED_EVENT == "sol_task.retire_refused"
    assert SOL_TASK_RECONCILE_AGGREGATE == "sol_task_reconcile"
    assert SOL_TASK_AGGREGATE == "sol_task"
    assert SOL_TASK_RETIREMENT_AGGREGATE == "sol_task_retirement"
    assert SOL_TASK_EXTERNAL_CLOSE_KIND == "sol_task"

    assert dict(events.MINTED_REVIEWER_TASK_EVENTS) == {
        REVIEWER_TASK_RECONCILE_COMPLETED_EVENT: (
            REVIEWER_TASK_RECONCILE_COMPLETED_EVENT
        ),
        REVIEWER_TASK_RECONCILE_REFUSED_EVENT: REVIEWER_TASK_RECONCILE_REFUSED_EVENT,
        REVIEWER_TASK_RECONCILE_RETRY_PENDING_EVENT: (
            REVIEWER_TASK_RECONCILE_RETRY_PENDING_EVENT
        ),
        REVIEWER_TASK_RETIRED_EVENT: REVIEWER_TASK_RETIRED_EVENT,
        REVIEWER_TASK_RETIREMENT_INTENDED_EVENT: (
            REVIEWER_TASK_RETIREMENT_INTENDED_EVENT
        ),
        REVIEWER_TASK_RETIRE_REFUSED_EVENT: REVIEWER_TASK_RETIRE_REFUSED_EVENT,
    }
    assert dict(events.MINTED_REVIEWER_TASK_AGGREGATES) == {
        REVIEWER_TASK_RECONCILE_AGGREGATE: REVIEWER_TASK_RECONCILE_AGGREGATE,
        REVIEWER_TASK_AGGREGATE: REVIEWER_TASK_AGGREGATE,
        REVIEWER_TASK_RETIREMENT_AGGREGATE: REVIEWER_TASK_RETIREMENT_AGGREGATE,
    }
    assert dict(events.MINTED_REVIEWER_TASK_EXTERNAL_CLOSE_KINDS) == {
        REVIEWER_TASK_EXTERNAL_CLOSE_KIND: REVIEWER_TASK_EXTERNAL_CLOSE_KIND,
    }


def test_minted_helpers_return_the_role_named_spelling_in_state_b() -> None:
    """State B, as shipped: every ``minted_reviewer_task_*`` writer
    helper mints the role-named spelling -- regardless of which spelling
    of the canonical value it is called with -- and every minted value
    round-trips through its canonical helper unchanged."""

    assert minted_reviewer_task_event(REVIEWER_TASK_RECONCILE_COMPLETED_EVENT) == (
        REVIEWER_TASK_RECONCILE_COMPLETED_EVENT
    )
    assert minted_reviewer_task_event(SOL_TASK_RETIRED_EVENT) == (
        REVIEWER_TASK_RETIRED_EVENT
    )
    assert minted_reviewer_task_aggregate(REVIEWER_TASK_AGGREGATE) == (
        REVIEWER_TASK_AGGREGATE
    )
    assert minted_reviewer_task_aggregate(SOL_TASK_RECONCILE_AGGREGATE) == (
        REVIEWER_TASK_RECONCILE_AGGREGATE
    )
    assert minted_reviewer_task_external_close_kind() == (
        REVIEWER_TASK_EXTERNAL_CLOSE_KIND
    )
    for minted in events.MINTED_REVIEWER_TASK_EVENTS.values():
        assert canonical_reviewer_task_event(minted) == minted
    for minted in events.MINTED_REVIEWER_TASK_AGGREGATES.values():
        assert canonical_reviewer_task_aggregate(minted) == minted
    for minted in events.MINTED_REVIEWER_TASK_EXTERNAL_CLOSE_KINDS.values():
        assert canonical_reviewer_task_external_close_kind(minted) == minted


@pytest.mark.parametrize(
    ("old", "new"),
    sorted(REVIEWER_TASK_EVENT_ALIASES.items()),
)
def test_canonical_reviewer_task_event_maps_both_spellings_to_the_new_one(
    old: str, new: str
) -> None:
    assert canonical_reviewer_task_event(old) == new
    assert canonical_reviewer_task_event(new) == new


@pytest.mark.parametrize(
    ("old", "new"),
    sorted(REVIEWER_TASK_AGGREGATE_ALIASES.items()),
)
def test_canonical_reviewer_task_aggregate_maps_both_spellings_to_the_new_one(
    old: str, new: str
) -> None:
    assert canonical_reviewer_task_aggregate(old) == new
    assert canonical_reviewer_task_aggregate(new) == new


@pytest.mark.parametrize(
    ("old", "new"),
    sorted(REVIEWER_TASK_EXTERNAL_CLOSE_KIND_ALIASES.items()),
)
def test_canonical_external_close_kind_maps_both_spellings_to_the_new_one(
    old: str, new: str
) -> None:
    assert canonical_reviewer_task_external_close_kind(old) == new
    assert canonical_reviewer_task_external_close_kind(new) == new
    assert is_reviewer_task_external_close_kind(old)
    assert is_reviewer_task_external_close_kind(new)


def test_canonical_helpers_pass_through_unrelated_values() -> None:
    assert canonical_reviewer_task_event("activation.refused") == "activation.refused"
    assert canonical_reviewer_task_aggregate("cmux_surface") == "cmux_surface"
    assert (
        canonical_reviewer_task_external_close_kind("channel_launch")
        == "channel_launch"
    )
    assert not is_reviewer_task_external_close_kind("cmux_surface")
    assert not is_reviewer_task_external_close_kind("channel_launch")


# --- task_evidence: real entry point, both spellings -------------------


@pytest.mark.parametrize(
    ("event_type", "refusal", "attention"),
    [
        (SOL_TASK_RECONCILE_REFUSED_EVENT, True, True),
        (REVIEWER_TASK_RECONCILE_REFUSED_EVENT, True, True),
        (SOL_TASK_RECONCILE_RETRY_PENDING_EVENT, False, True),
        (REVIEWER_TASK_RECONCILE_RETRY_PENDING_EVENT, False, True),
    ],
)
def test_task_evidence_recognizes_either_sol_task_event_spelling(
    db: Database, event_type: str, refusal: bool, attention: bool
) -> None:
    """Drives the real production entry point (:func:`read_task_evidence`
    -> ``_Reader._history``/``_recovery``): an event of EITHER spelling
    tied to the task's history is recognized as a refusal/wait exactly
    the same as the currently-minted spelling. State-independent -- the
    legacy alias table never changes, so this holds in both states."""

    issue_id = "INFRA-8520"
    fx.admit(db, issue_id)
    fx.event(db, event_type, "sol_task_reconcile", issue_id)

    evidence = _read(db, issue_id)

    assert evidence.history[-1].event_type == event_type
    assert evidence.history[-1].attention is attention
    if refusal:
        assert evidence.recovery.last_refusal is not None
        assert evidence.recovery.last_refusal.event_type == event_type
    else:
        assert (
            evidence.recovery.last_refusal is None
            or evidence.recovery.last_refusal.event_type != event_type
        )


# --- project_decommission: real entry point, both ExternalClose kinds --


def _rewrite_kind(database: Database, project_key: str, *, old: str, new: str) -> None:
    """Simulate a persisted ``ExternalClose`` row minted under the
    other spelling by rewriting a REAL receipt's own JSON in place --
    the same ``external_json`` column :func:`close_external` itself
    reads."""

    decommission_id, external_json = _receipt_row(database, project_key)
    items = json.loads(external_json)
    rewritten = 0
    for item in items:
        if item["kind"] == old:
            item["kind"] = new
            rewritten += 1
    assert rewritten == 1, (old, items)
    with database.transaction() as connection:
        connection.execute(
            "UPDATE project_decommissions SET external_json = ? "
            "WHERE decommission_id = ?",
            (json.dumps(items), decommission_id),
        )


@pytest.mark.asyncio
async def test_close_external_settles_an_injected_legacy_sol_task_kind_row(
    database: Database,
) -> None:
    duo = seed_empty_duo(database)
    _decommission(database, duo)
    _rewrite_kind(
        database,
        duo.project_key,
        old=REVIEWER_TASK_EXTERNAL_CLOSE_KIND,
        new=SOL_TASK_EXTERNAL_CLOSE_KIND,
    )

    archiver = _FakeArchiver()
    outcome = await _replay(
        database,
        duo,
        workspace_closer=_FakeWorkspaceCloser(),
        archive_task=archiver,
        channel_launch=_FakeChannelLaunch(),
        process_alive=ALIVE,
    )

    assert archiver.calls == [duo.thread_id]
    external = _external_items(database, duo.project_key)
    assert external[SOL_TASK_EXTERNAL_CLOSE_KIND]["state"] == "closed"
    assert outcome.state == "closed"
    assert _retirement_state(database, duo.project_key) == "archived"


def test_external_fence_target_is_identical_for_both_kind_spellings() -> None:
    assert is_reviewer_task_external_close_kind(SOL_TASK_EXTERNAL_CLOSE_KIND)
    assert is_reviewer_task_external_close_kind(REVIEWER_TASK_EXTERNAL_CLOSE_KIND)
    assert not is_reviewer_task_external_close_kind("cmux_surface")
    assert not is_reviewer_task_external_close_kind("channel_launch")
    assert external_fence_target(
        SOL_TASK_EXTERNAL_CLOSE_KIND, "thr-1"
    ) == external_fence_target(REVIEWER_TASK_EXTERNAL_CLOSE_KIND, "thr-1")


# --- state B writers, and the B -> A rollback proof ---------------------
#
# State B (INFRA-527) is the shipped default: the three MINTED tables mint
# the role-named spelling. Rolling back to state A is a code-only revert
# of those three tables (no CHECK constraint or migration is involved),
# simulated here by monkeypatching them back to their state-A (legacy)
# values -- nothing else. Every proof drives a REAL entry point:
#   (a) a state-B writer mints only role-named rows;
#   (b) a rolled-back (state-A) binary's real readers still settle/read
#       rows a state-B writer left behind, and its writers mint legacy
#       rows again;
#   (c) a state-B reader still recognizes OLD ``sol_task`` rows,
#       including a sealed ``ExternalClose`` receipt minted under A.


def _revert_to_state_a(monkeypatch: pytest.MonkeyPatch) -> None:
    """The ONE thing a B -> A rollback reverts: every MINTED_* table's
    values go back to the legacy spelling INFRA-520 shipped. Built from
    the (never-changing) ALIASES tables, inverted. Nothing else -- the
    ALIASES tables, the ``canonical_*`` helpers, every reader -- is
    touched, so this is exactly the code a revert of INFRA-527 runs."""

    def legacy(aliases: dict[str, str]) -> dict[str, str]:
        return {canonical: old for old, canonical in aliases.items()}

    monkeypatch.setattr(
        events, "MINTED_REVIEWER_TASK_EVENTS", legacy(dict(REVIEWER_TASK_EVENT_ALIASES))
    )
    monkeypatch.setattr(
        events,
        "MINTED_REVIEWER_TASK_AGGREGATES",
        legacy(dict(REVIEWER_TASK_AGGREGATE_ALIASES)),
    )
    monkeypatch.setattr(
        events,
        "MINTED_REVIEWER_TASK_EXTERNAL_CLOSE_KINDS",
        legacy(dict(REVIEWER_TASK_EXTERNAL_CLOSE_KIND_ALIASES)),
    )


def test_revert_to_state_a_restores_exactly_the_infra520_tables(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The rollback simulation is faithful: it yields exactly the three
    tables INFRA-520 (state A) shipped, keyed on the same canonical
    values state B uses."""

    state_b_keys = (
        set(events.MINTED_REVIEWER_TASK_EVENTS),
        set(events.MINTED_REVIEWER_TASK_AGGREGATES),
        set(events.MINTED_REVIEWER_TASK_EXTERNAL_CLOSE_KINDS),
    )
    _revert_to_state_a(monkeypatch)

    assert (
        set(events.MINTED_REVIEWER_TASK_EVENTS),
        set(events.MINTED_REVIEWER_TASK_AGGREGATES),
        set(events.MINTED_REVIEWER_TASK_EXTERNAL_CLOSE_KINDS),
    ) == state_b_keys
    assert events.MINTED_REVIEWER_TASK_EVENTS[REVIEWER_TASK_RETIRED_EVENT] == (
        SOL_TASK_RETIRED_EVENT
    )
    assert events.MINTED_REVIEWER_TASK_AGGREGATES[REVIEWER_TASK_AGGREGATE] == (
        SOL_TASK_AGGREGATE
    )
    assert minted_reviewer_task_external_close_kind() == SOL_TASK_EXTERNAL_CLOSE_KIND


@pytest.mark.asyncio
async def test_state_b_sol_task_reconcile_writes_role_named_rows(
    database: Database, rpc: FakeRpc
) -> None:
    """(a) State-B writer, real entry point: ``SolTaskReconcile.run`` --
    which writes both a reconcile-completed event AND (via the embedded
    duplicate retirement) a retired event/aggregate -- mints ONLY the
    role-named spelling."""

    project_key = "demo"
    merger = _merger_for(database, rpc, project_key)
    teams = ProjectTeamService(database, now=lambda: NOW)
    duplicate = "thr_dup"
    prior = "thr_prior"
    bind_ready(teams, database, project_key, thread_id=duplicate, sol_generation=1)
    rpc.set_thread_list(
        archived=False,
        pages=[
            {
                "data": [
                    {"id": duplicate, "name": f"Merger: {project_key}"},
                    {"id": prior, "name": f"Reviewer: {project_key}"},
                ]
            }
        ],
    )
    rpc.set_thread_list(archived=True, pages=[{"data": []}])

    reconcile = SolTaskReconcile(
        database, EventStore(database), merger, teams, now=lambda: NOW
    )
    report = await reconcile.run(project_key)

    assert report.outcome == "adopted"

    event_types = _event_types(database)
    assert event_types.count(REVIEWER_TASK_RECONCILE_COMPLETED_EVENT) == 1
    assert event_types.count(REVIEWER_TASK_RETIRED_EVENT) == 1
    assert SOL_TASK_RECONCILE_COMPLETED_EVENT not in event_types
    assert SOL_TASK_RETIRED_EVENT not in event_types

    aggregate_types = {
        str(row["aggregate_type"])
        for row in database.execute("SELECT aggregate_type FROM events").fetchall()
    }
    assert REVIEWER_TASK_RECONCILE_AGGREGATE in aggregate_types
    assert REVIEWER_TASK_AGGREGATE in aggregate_types
    assert SOL_TASK_RECONCILE_AGGREGATE not in aggregate_types
    assert SOL_TASK_AGGREGATE not in aggregate_types


def _seed_retirable_duplicate(
    database: Database, rpc: FakeRpc, project_key: str, duplicate: str
) -> RetireDuplicateSolTask:
    merger = _merger_for(database, rpc, project_key)
    seed_channel(
        database,
        project_key=project_key,
        thread_id=f"thr_current_{project_key}",
        generation=1,
        model=MERGER_MODEL,
        provider=MERGER_PROVIDER,
        model_verified_at=NOW.isoformat(),
    )
    rpc.set_thread_list(
        archived=False,
        pages=[{"data": [{"id": duplicate, "name": f"Merger: {project_key}"}]}],
    )
    rpc.set_thread_list(archived=True, pages=[{"data": []}])
    return RetireDuplicateSolTask(
        database,
        EventStore(database),
        merger,
        now=lambda: NOW,
        ids=lambda: f"ret-{project_key}",
    )


def _events_for(database: Database, aggregate_id: str) -> list[tuple[str, str]]:
    return [
        (str(row["event_type"]), str(row["aggregate_type"]))
        for row in database.execute(
            "SELECT event_type, aggregate_type FROM events "
            "WHERE aggregate_id = ? ORDER BY sequence",
            (aggregate_id,),
        ).fetchall()
    ]


@pytest.mark.asyncio
async def test_state_b_retire_duplicate_writes_a_role_named_row(
    database: Database, rpc: FakeRpc
) -> None:
    """(a) State-B writer, real entry point: ``RetireDuplicateSolTask.run``
    mints the role-named event/aggregate type."""

    retire = _seed_retirable_duplicate(database, rpc, "demo", "thr_dup")
    report = await retire.run("demo", thread_id="thr_dup")

    assert report.outcome == "retired"
    assert _event_types(database) == [REVIEWER_TASK_RETIRED_EVENT]
    assert _events_for(database, "thr_dup") == [
        (REVIEWER_TASK_RETIRED_EVENT, REVIEWER_TASK_AGGREGATE)
    ]


@pytest.mark.asyncio
async def test_rollback_to_state_a_mints_legacy_rows_beside_state_b_rows(
    database: Database, rpc: FakeRpc, monkeypatch: pytest.MonkeyPatch
) -> None:
    """(b) B -> A rollback through the real writer: a state-B binary
    retires one duplicate (role-named row); the code is reverted to
    state A and the SAME entry point retires another (legacy row). Both
    rows stay exactly as written (nothing rewritten), and they resolve
    to the same canonical identity -- a mixed history reads as one."""

    retire_b = _seed_retirable_duplicate(database, rpc, "proj-b", "thr_dup_b")
    assert (await retire_b.run("proj-b", thread_id="thr_dup_b")).outcome == "retired"

    _revert_to_state_a(monkeypatch)
    retire_a = _seed_retirable_duplicate(database, rpc, "proj-a", "thr_dup_a")
    assert (await retire_a.run("proj-a", thread_id="thr_dup_a")).outcome == "retired"

    written_by_b = _events_for(database, "thr_dup_b")
    written_by_a = _events_for(database, "thr_dup_a")
    assert written_by_b == [(REVIEWER_TASK_RETIRED_EVENT, REVIEWER_TASK_AGGREGATE)]
    assert written_by_a == [(SOL_TASK_RETIRED_EVENT, SOL_TASK_AGGREGATE)]
    for event_type, aggregate_type in written_by_a + written_by_b:
        assert canonical_reviewer_task_event(event_type) == REVIEWER_TASK_RETIRED_EVENT
        assert canonical_reviewer_task_aggregate(aggregate_type) == (
            REVIEWER_TASK_AGGREGATE
        )


@pytest.mark.asyncio
async def test_state_b_decommission_writes_role_named_event_and_kind(
    database: Database,
) -> None:
    """(a) State-B writer, real entry point: ``decommission_project``
    mints the role-named retirement-intended event, aggregate AND
    ``ExternalClose.kind``."""

    duo = seed_empty_duo(database)
    outcome = _decommission(database, duo)

    assert [item.kind for item in outcome.external] == [
        "channel_launch",
        "cmux_surface",
        REVIEWER_TASK_EXTERNAL_CLOSE_KIND,
    ]
    event_types = _event_types(database)
    assert REVIEWER_TASK_RETIREMENT_INTENDED_EVENT in event_types
    assert SOL_TASK_RETIREMENT_INTENDED_EVENT not in event_types
    aggregate_types = {
        str(row["aggregate_type"])
        for row in database.execute("SELECT aggregate_type FROM events").fetchall()
    }
    assert REVIEWER_TASK_RETIREMENT_AGGREGATE in aggregate_types
    assert SOL_TASK_RETIREMENT_AGGREGATE not in aggregate_types
    assert REVIEWER_TASK_EXTERNAL_CLOSE_KIND in _external_items(
        database, duo.project_key
    )


@pytest.mark.asyncio
async def test_rollback_to_state_a_settles_a_receipt_state_b_sealed(
    database: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """(b) B -> A rollback through the real reader: a state-B binary
    seals a decommission receipt carrying kind ``"reviewer_task"``; the
    code is reverted to state A before the external close runs, and
    ``close_external`` (fence target, ownership re-proof, archive,
    settlement) still settles it -- the receipt is never rewritten."""

    duo = seed_empty_duo(database)
    _decommission(database, duo)
    sealed = _receipt_row(database, duo.project_key)[1]
    assert REVIEWER_TASK_EXTERNAL_CLOSE_KIND in _external_items(
        database, duo.project_key
    )

    _revert_to_state_a(monkeypatch)
    assert minted_reviewer_task_external_close_kind() == SOL_TASK_EXTERNAL_CLOSE_KIND

    archiver = _FakeArchiver()
    settled = await _replay(
        database,
        duo,
        workspace_closer=_FakeWorkspaceCloser(),
        archive_task=archiver,
        channel_launch=_FakeChannelLaunch(),
        process_alive=ALIVE,
    )

    assert archiver.calls == [duo.thread_id]
    assert settled.state == "closed"
    assert _retirement_state(database, duo.project_key) == "archived"
    external = _external_items(database, duo.project_key)
    assert external[REVIEWER_TASK_EXTERNAL_CLOSE_KIND]["state"] == "closed"
    assert SOL_TASK_EXTERNAL_CLOSE_KIND not in external
    kinds = [item["kind"] for item in json.loads(sealed)]
    assert kinds == [
        item["kind"]
        for item in json.loads(_receipt_row(database, duo.project_key)[1])
    ]


@pytest.mark.parametrize("revert", [False, True], ids=["state_b", "rolled_back_a"])
@pytest.mark.parametrize(
    "event_type",
    [
        SOL_TASK_RECONCILE_REFUSED_EVENT,
        REVIEWER_TASK_RECONCILE_REFUSED_EVENT,
        SOL_TASK_RECONCILE_RETRY_PENDING_EVENT,
        REVIEWER_TASK_RECONCILE_RETRY_PENDING_EVENT,
    ],
)
def test_task_evidence_reads_either_spelling_in_either_state(
    db: Database, monkeypatch: pytest.MonkeyPatch, event_type: str, revert: bool
) -> None:
    """(b)+(c) through :func:`read_task_evidence`: in state B AND after
    a rollback to state A, a ``*_reconcile`` refusal/wait row of EITHER
    spelling is surfaced as attention -- the allowlists are built from
    the (never-changing) canonical constants, not the MINTED tables."""

    if revert:
        _revert_to_state_a(monkeypatch)

    issue_id = "INFRA-8527"
    fx.admit(db, issue_id)
    aggregate_type = minted_reviewer_task_aggregate(REVIEWER_TASK_RECONCILE_AGGREGATE)
    fx.event(db, event_type, aggregate_type, issue_id)

    evidence = _read(db, issue_id)

    assert evidence.history[-1].event_type == event_type
    assert evidence.history[-1].attention is True


@pytest.mark.asyncio
async def test_state_b_close_external_still_settles_an_old_sealed_sol_task_receipt(
    database: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """(c) A state-B reader still settles an OLD sealed ``ExternalClose``
    receipt with kind ``"sol_task"`` -- minted here by a REAL state-A
    writer (the tables reverted for the decommission only) -- exactly the
    kind of row every pre-INFRA-527 decommission left behind, and the
    kind :func:`external_fence_target`/``_reprove_external_ownership``/
    :func:`close_external` must keep settling forever."""

    duo = seed_empty_duo(database)
    with monkeypatch.context() as state_a:
        _revert_to_state_a(state_a)
        _decommission(database, duo)  # state A: mints kind "sol_task".
    # state B is restored here.
    assert SOL_TASK_EXTERNAL_CLOSE_KIND in _external_items(database, duo.project_key)
    assert SOL_TASK_RETIREMENT_INTENDED_EVENT in _event_types(database)

    archiver = _FakeArchiver()
    outcome = await _replay(
        database,
        duo,
        workspace_closer=_FakeWorkspaceCloser(),
        archive_task=archiver,
        channel_launch=_FakeChannelLaunch(),
        process_alive=ALIVE,
    )

    assert archiver.calls == [duo.thread_id]
    external = _external_items(database, duo.project_key)
    assert external[SOL_TASK_EXTERNAL_CLOSE_KIND]["state"] == "closed"
    assert REVIEWER_TASK_EXTERNAL_CLOSE_KIND not in external
    assert outcome.state == "closed"
    assert _retirement_state(database, duo.project_key) == "archived"
