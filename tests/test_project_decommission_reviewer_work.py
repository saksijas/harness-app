"""INFRA-331 correction: reviewer wake and verdict work must block a
project decommission, and a decommissioned project must refuse new
reviewer work created by a racing producer.

Every fixture/helper below is reused from ``tests/test_project_decommission``
(owned by the lead) rather than reimplemented -- ``seed_empty_duo`` seeds
the exact same ready empty duo the refusal-matrix tests there seed, and
``_decommission``/``_snapshot``/``_rows`` drive and inspect it the same
way ``test_refuses_non_terminal_review`` does.
"""

# ruff: noqa: F811 -- the ``database``/``flow`` fixtures are imported by
# name from the modules that define them so pytest can see them; every
# test function's same-named parameter is that fixture request, not a
# real redefinition (the same convention as
# ``tests/test_wake_admission_deadline.py``).

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest

from hermes_orchestrator.codex_merger import CodexMerger
from hermes_orchestrator.config import ProjectConfig
from hermes_orchestrator.db import Database
from hermes_orchestrator.manifests import read_manifest_snapshot
from hermes_orchestrator.merger_turns import SubmissionRejected
from hermes_orchestrator.project_decommission import (
    WAKE_NONTERMINAL_STATES,
    WAKE_TERMINAL_STATES,
    DecommissionRefused,
)
from tests.integration.test_fable_ready_acceptance import ProductionShapedFlow
from tests.test_codex_merger import PROMPT_PATH, FakeRpc, wake_fixture
from tests.test_merger_turns import _submission, flow  # noqa: F401 (fixture)
from tests.test_project_decommission import (
    NOW,
    SeededDuo,
    _decommission,
    _rows,
    _snapshot,
    database,  # noqa: F401 (fixture)
    seed_empty_duo,
)

# --- (1) nonterminal reviewer wakes each refuse, zero writes -------------


def _seed_wake(
    database: Database,
    *,
    project_key: str,
    event_id: str,
    state: str,
    candidate_sha: str,
) -> None:
    """One schema-shaped ``wake_deliveries`` row -- every NOT NULL column
    filled with a plausible value, exactly like ``codex_merger.py``'s own
    writers would leave it, distinct ``candidate_sha`` per row so the
    ``(project_key, status, candidate_sha)`` unique index never collides."""

    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO wake_deliveries("
            "project_key, event_id, status, issue_id, candidate_sha, "
            "base_sha, branch, manifest_path, manifest_digest, "
            "manifest_device, manifest_inode, manifest_size, "
            "manifest_mtime_ns, manifest_mode, state, thread_id, "
            "generation, attempts, created_at, updated_at) VALUES "
            "(?, ?, 'FABLE_READY', ?, ?, ?, 'feature/x', 'manifest.json', "
            "'digest', 1, 1, 1, 1, 420, ?, NULL, NULL, 0, ?, ?)",
            (
                project_key,
                event_id,
                f"{event_id}-issue",
                candidate_sha,
                "b" * 40,
                state,
                NOW,
                NOW,
            ),
        )


@pytest.mark.parametrize("state", WAKE_NONTERMINAL_STATES)
def test_refuses_nonterminal_reviewer_wake(database: Database, state: str) -> None:
    """Pending, claimed, delivered, admitted, review_held, and retryable
    stalled reviewer wakes each refuse with zero writes (WAKE_NONTERMINAL_
    STATES is exactly this enumerated set -- see the constant's derivation
    comment in ``project_decommission.py``)."""

    duo = seed_empty_duo(database)
    event_id = f"evt-wake-{state}"
    _seed_wake(
        database,
        project_key=duo.project_key,
        event_id=event_id,
        state=state,
        candidate_sha=f"sha-{state}".ljust(40, "0"),
    )
    before = _snapshot(database)
    before_wakes = _rows(database, "wake_deliveries")

    with pytest.raises(DecommissionRefused) as excinfo:
        _decommission(database, duo)

    assert excinfo.value.reason_code == "REMAINING_WORK"
    matches = [
        blocker
        for blocker in excinfo.value.blockers
        if blocker.kind == "reviewer_wake" and blocker.identity == event_id
    ]
    assert len(matches) == 1, excinfo.value.blockers
    assert state in matches[0].detail
    assert _snapshot(database) == before
    assert _rows(database, "wake_deliveries") == before_wakes


# --- (2) an unresolved submitted verdict without a reviews row refuses ---


def test_refuses_unresolved_submitted_verdict(database: Database) -> None:
    duo = seed_empty_duo(database)
    event_id = "evt-verdict-live"
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO submitted_verdicts(event_id, project_key, "
            "issue_id, candidate_sha, reviewed_thread_id, "
            "reviewed_generation, verdict_json, state, created_at, "
            "updated_at) VALUES (?, ?, ?, ?, ?, 1, '{}', 'submitted', "
            "?, ?)",
            (
                event_id,
                duo.project_key,
                duo.issue_id,
                "c" * 40,
                duo.thread_id,
                NOW,
                NOW,
            ),
        )
    before = _snapshot(database)
    before_verdicts = _rows(database, "submitted_verdicts")

    with pytest.raises(DecommissionRefused) as excinfo:
        _decommission(database, duo)

    assert excinfo.value.reason_code == "REMAINING_WORK"
    matches = [
        blocker
        for blocker in excinfo.value.blockers
        if blocker.kind == "verdict" and blocker.identity == event_id
    ]
    assert len(matches) == 1, excinfo.value.blockers
    # No ``reviews`` row exists for this event at all -- the verdict is
    # unresolved on its own, not merely pending an unrelated review.
    assert (
        database.execute(
            "SELECT 1 FROM reviews WHERE event_id = ?", (event_id,)
        ).fetchone()
        is None
    )
    assert _snapshot(database) == before
    assert _rows(database, "submitted_verdicts") == before_verdicts


# --- historical terminal records are preserved, never blockers -----------


def test_terminal_reviewer_work_never_blocks(database: Database) -> None:
    """The complement of (1)/(2): WAKE_TERMINAL_STATES and a settled
    verdict are historical evidence, not remaining work -- decommission
    succeeds despite them, and the rows are untouched (preserved), not
    rewritten."""

    duo = seed_empty_duo(database)
    for index, state in enumerate(WAKE_TERMINAL_STATES):
        _seed_wake(
            database,
            project_key=duo.project_key,
            event_id=f"evt-terminal-{state}",
            state=state,
            candidate_sha=f"term-{index}".ljust(40, "0"),
        )
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO submitted_verdicts(event_id, project_key, "
            "issue_id, candidate_sha, reviewed_thread_id, "
            "reviewed_generation, verdict_json, state, created_at, "
            "updated_at) VALUES ('evt-settled', ?, ?, ?, ?, 1, '{}', "
            "'settled', ?, ?)",
            (duo.project_key, duo.issue_id, "d" * 40, duo.thread_id, NOW, NOW),
        )
    before_wakes = _rows(database, "wake_deliveries")
    before_verdicts = _rows(database, "submitted_verdicts")

    outcome = _decommission(database, duo)

    assert outcome.kind == "decommissioned"
    assert _rows(database, "wake_deliveries") == before_wakes
    assert _rows(database, "submitted_verdicts") == before_verdicts


# --- (3a) codex_merger fence: decommission commits first -----------------


def test_register_wake_refuses_after_decommission(
    database: Database, tmp_path: Path
) -> None:
    """The other branch of the race: the decommission's receipt already
    committed, so ``CodexMerger.register_wake``'s ``project_is_
    decommissioned`` guard refuses the very first durable row a producer
    would create for this event -- zero writes to ``wake_deliveries``."""

    duo: SeededDuo = seed_empty_duo(database, project_key="rt")
    outcome = _decommission(database, duo)
    assert outcome.kind == "decommissioned"

    merger = CodexMerger(
        rpc=FakeRpc(),
        database=database,
        projects={
            "rt": ProjectConfig(
                linear_team="infrastructure",
                repo_path=Path("/repo/rt"),
                integration_branch="main",
                github_repo="j-paterson/rt",
            )
        },
        prompt_file=PROMPT_PATH,
        now=lambda: datetime(2026, 9, 14, tzinfo=UTC),
    )
    root = tmp_path / "wake-manifests"
    event = wake_fixture(root)
    snapshot = read_manifest_snapshot(
        Path(event.manifest_path), root=root, expected_digest=event.manifest_digest
    )

    registration = merger.register_wake("rt", event, manifest=snapshot)

    assert registration.state == "project_decommissioned"
    assert (
        database.execute(
            "SELECT COUNT(*) FROM wake_deliveries WHERE project_key = 'rt'"
        ).fetchone()[0]
        == 0
    )


# --- (3b) merger_turns fence: decommission commits first -----------------


@pytest.mark.asyncio
async def test_persist_submission_refuses_after_decommission(
    flow: ProductionShapedFlow,
) -> None:
    """Driven the way ``tests/test_merger_turns.py`` drives verdict
    submission (``flow.stage`` + ``flow.emitter.emit`` +
    ``flow.turns.submit_review``): every earlier gate (ready channel,
    outstanding admitted/delivered wake, implementer provenance) is
    satisfied, so this proves the refusal comes from ``_persist_
    submission``'s own decommission guard, not an earlier one.

    The project is put into exactly the durable state ``project_is_
    decommissioned`` checks -- a ``project_teams`` row at ``state =
    'retired'`` with no live row for the project -- inserted directly
    rather than via the full ``decommission_project`` transition, since
    ``ProductionShapedFlow`` never seeds ``project_teams`` for its
    ``demo`` project and driving the whole transition through this
    unrelated fixture would need its own cells/leases/activation
    scaffolding well past the ~80 line budget for no added proof: the
    fence under test consults exactly this predicate.
    """

    await flow.merger.ensure_thread("demo")
    issue, sha, number = "ENG-9", "a1" * 20, 14
    branch = flow.stage(issue, sha, pr_number=number)
    emitted = await flow.emitter.emit("demo", issue, verification=(("t", "ok"),))

    with flow.database.transaction() as connection:
        connection.execute(
            "INSERT INTO project_teams(project_key, generation, state, "
            "repo_path, integration_branch, created_at, updated_at) "
            "VALUES ('demo', 1, 'retired', '/repo/demo', 'main', ?, ?)",
            (NOW, NOW),
        )

    with pytest.raises(SubmissionRejected):
        await flow.turns.submit_review(
            "demo",
            **_submission(
                emitted.event.event_id, issue, sha, flow.verdict(sha, branch, number)
            ),
        )

    assert (
        flow.database.execute(
            "SELECT 1 FROM submitted_verdicts WHERE event_id = ?",
            (emitted.event.event_id,),
        ).fetchone()
        is None
    )
