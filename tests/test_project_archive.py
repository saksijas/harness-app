"""INFRA-615: ``project archive|unarchive`` through the real CLI handler,
and the daemon's per-project ticks skipping an archived project."""

from __future__ import annotations

import asyncio
import json
import re
import shlex
from pathlib import Path
from types import SimpleNamespace

from hermes_orchestrator.cli import _run_daemon
from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventStore
from hermes_orchestrator.project_registry import ProjectRegistry
from tests.test_cli import base_arguments, invoke
from tests.test_supervisor import FakeService

NOW = "2026-09-29T12:00:00+00:00"


def _counts(state_dir: Path) -> tuple[int, ...]:
    database = Database.open(state_dir / "state.db")
    try:
        return tuple(
            int(database.scalar(f"SELECT count(*) FROM {table}"))
            for table in (
                "project_registrations",
                "project_operations",
                "events",
                "project_pauses",
            )
        )
    finally:
        database.close()


def _state(state_dir: Path) -> str | None:
    database = Database.open(state_dir / "state.db")
    try:
        value = database.scalar(
            "SELECT state FROM project_registrations WHERE project_key = 'demo'"
        )
        return None if value is None else str(value)
    finally:
        database.close()


def _run(configured_repo: tuple[Path, Path], *words: str) -> tuple[int, dict]:
    result = invoke([*base_arguments(configured_repo), *words, "--json"])
    return result.exit_code, json.loads(result.stdout)


def test_archive_then_unarchive_through_the_cli(
    configured_repo: tuple[Path, Path],
) -> None:
    _, state_dir = configured_repo
    invoke([*base_arguments(configured_repo), "init"])

    code, payload = _run(configured_repo, "project", "archive", "demo")
    assert code == 0, payload
    assert payload["changed"] is True and payload["state"] == "archived"
    assert payload["result"]["archived"] is True
    assert _state(state_dir) == "archived"

    # Replay: already archived is a no-op with zero writes.
    before = _counts(state_dir)
    code, payload = _run(configured_repo, "project", "archive", "demo")
    assert code == 0 and payload["changed"] is False
    assert _counts(state_dir) == before

    code, payload = _run(configured_repo, "project", "unarchive", "demo")
    assert code == 0 and payload["changed"] is True
    assert payload["state"] == "active" and payload["result"]["paused"] is False
    assert _state(state_dir) == "active"

    before = _counts(state_dir)
    code, payload = _run(configured_repo, "project", "unarchive", "demo")
    assert code == 0 and payload["changed"] is False
    assert _counts(state_dir) == before


def test_human_output_names_the_undo_command(
    configured_repo: tuple[Path, Path],
) -> None:
    invoke([*base_arguments(configured_repo), "init"])
    result = invoke([*base_arguments(configured_repo), "project", "archive", "demo"])
    assert result.exit_code == 0
    assert "project unarchive demo" in result.stdout


def _rows(state_dir: Path) -> tuple[object, ...]:
    """The whole registration and pause rows plus the event count: what a
    refused archive must leave exactly as it found."""

    database = Database.open(state_dir / "state.db")
    try:
        return (
            [
                tuple(row)
                for row in database.execute(
                    "SELECT * FROM project_registrations ORDER BY project_key"
                ).fetchall()
            ],
            [
                tuple(row)
                for row in database.execute(
                    "SELECT * FROM project_pauses ORDER BY project_key"
                ).fetchall()
            ],
            int(database.scalar("SELECT count(*) FROM events")),
            int(database.scalar("SELECT count(*) FROM project_operations")),
        )
    finally:
        database.close()


def _seed(state_dir: Path, *statements: tuple[str, tuple[object, ...]]) -> None:
    database = Database.open(state_dir / "state.db")
    try:
        with database.transaction() as connection:
            for sql, params in statements:
                connection.execute(sql, params)
    finally:
        database.close()


_LEAD = (
    "INSERT INTO project_cells(cell_id, project_key, state, profile_alias, "
    "session_id, created_at, updated_at, lane_role) VALUES ('cell-1', 'demo', "
    "'active', 'p', 's-1', ?, ?, 'development')",
    (NOW, NOW),
)


def _publication(
    publication_id: str, state: str, pr_number: int | None, first_event_id: str
) -> tuple[str, tuple[object, ...]]:
    return (
        "INSERT INTO candidate_pull_requests(publication_id, project_key, "
        "repository, head_ref, head_sha, base_ref, first_event_id, state, "
        "pr_number, request_json, created_at, updated_at) VALUES "
        "(?, 'demo', 'owner/demo', ?, 'sha', 'main', ?, ?, ?, '{}', ?, ?)",
        (
            publication_id,
            f"feature/{publication_id}",
            first_event_id,
            state,
            pr_number,
            NOW,
            NOW,
        ),
    )


def test_archive_of_a_project_whose_only_live_cell_is_an_idle_lead_succeeds(
    configured_repo: tuple[Path, Path],
) -> None:
    """Correction 34d6b4ce packet 2 (option b): a current lead with no
    claim, no started child and no pending wake does not block archive,
    and archive does not stop it."""

    _, state_dir = configured_repo
    invoke([*base_arguments(configured_repo), "init"])
    _seed(state_dir, _LEAD)

    code, payload = _run(configured_repo, "project", "archive", "demo")

    assert code == 0, payload
    assert payload["changed"] is True and payload["state"] == "archived"
    assert payload["result"]["workers_stopped"] is False
    assert _state(state_dir) == "archived"
    database = Database.open(state_dir / "state.db")
    try:
        assert (
            database.scalar("SELECT state FROM project_cells WHERE cell_id = 'cell-1'")
            == "active"
        )
    finally:
        database.close()


def test_archive_refuses_a_lead_holding_a_claim_with_zero_writes(
    configured_repo: tuple[Path, Path],
) -> None:
    _, state_dir = configured_repo
    invoke([*base_arguments(configured_repo), "init"])
    _seed(
        state_dir,
        _LEAD,
        (
            "INSERT INTO work_claims(claim_id, project_key, issue_id, cell_id, "
            "role, state, opened_at, updated_at) VALUES ('claim-1', 'demo', "
            "'DEMO-1', 'cell-1', 'development', 'active', ?, ?)",
            (NOW, NOW),
        ),
        _publication("pub-1", "published", 12, "ev"),
    )
    before = _rows(state_dir)

    code, payload = _run(configured_repo, "project", "archive", "demo")

    assert code == 1
    assert payload["refused"] == "active_work"
    assert "claim claim-1" in payload["detail"]
    assert "pull_request #12" in payload["detail"]
    assert "seat" not in {b["kind"] for b in payload["blockers"]}
    assert "project archive demo --json" in payload["detail"]
    assert "board" not in payload["detail"]
    assert {(b["kind"], b["identity"]) for b in payload["blockers"]} >= {
        ("claim", "claim-1"),
        ("pull_request", "#12"),
    }
    assert _rows(state_dir) == before
    assert _state(state_dir) is None


def test_the_refusal_names_a_command_that_lists_every_blocker_kind(
    configured_repo: tuple[Path, Path],
) -> None:
    """Correction 34d6b4ce packet 3: the command the active_work refusal
    names lists the lease, claim and pull request blockers (board lists
    none of them)."""

    _, state_dir = configured_repo
    invoke([*base_arguments(configured_repo), "init"])
    _seed(
        state_dir,
        _LEAD,
        (
            "INSERT INTO work_claims(claim_id, project_key, issue_id, cell_id, "
            "role, state, opened_at, updated_at) VALUES ('claim-1', 'demo', "
            "'DEMO-1', 'cell-1', 'development', 'active', ?, ?)",
            (NOW, NOW),
        ),
        (
            "INSERT INTO worktree_leases(lease_id, project_key, issue_id, "
            "repo_path, path, branch, remote, state, acquired_at, updated_at) "
            "VALUES ('lease-1', 'demo', 'DEMO-1', '/r', '/r/wt', 'feature/x', "
            "'origin', 'active', ?, ?)",
            (NOW, NOW),
        ),
        _publication("pub-1", "pending", None, "ev"),
    )
    before = _rows(state_dir)

    result = invoke([*base_arguments(configured_repo), "project", "archive", "demo"])

    assert result.exit_code == 1
    named = re.findall(r"`([^`]*project archive[^`]*--json)`", result.stdout)
    assert named, result.stdout
    words = shlex.split(named[0])
    verb = words.index("project")
    listed = invoke([*base_arguments(configured_repo), *words[verb:]])
    assert listed.exit_code == 1
    kinds = {b["kind"] for b in json.loads(listed.stdout)["blockers"]}
    assert kinds >= {"lease", "claim", "pull_request"}
    assert _rows(state_dir) == before


def test_a_stuck_publication_of_a_done_issue_does_not_block_archive(
    configured_repo: tuple[Path, Path],
) -> None:
    """Correction 34d6b4ce packet 3: a publication stuck pending with no
    pull request number, whose own candidate event's issue is done, never
    blocks archive."""

    _, state_dir = configured_repo
    invoke([*base_arguments(configured_repo), "init"])
    _seed(
        state_dir,
        (
            "INSERT INTO admitted_issues(issue_id, project_key, priority, "
            "state) VALUES ('DEMO-2', 'demo', 2, 'done')",
            (),
        ),
        (
            "INSERT INTO wake_deliveries(project_key, event_id, status, "
            "issue_id, candidate_sha, base_sha, branch, manifest_path, "
            "manifest_digest, manifest_device, manifest_inode, manifest_size, "
            "manifest_mtime_ns, manifest_mode, state, attempts, created_at, "
            "updated_at) VALUES ('demo', 'ev-2', 'ready', 'DEMO-2', 'sha', "
            "'base', 'feature/pub-2', '/m', 'd', 1, 1, 1, 1, 420, "
            "'completed', 1, ?, ?)",
            (NOW, NOW),
        ),
        _publication("pub-2", "pending", None, "ev-2"),
    )

    code, payload = _run(configured_repo, "project", "archive", "demo")

    assert code == 0, payload
    assert _state(state_dir) == "archived"


def test_archive_refusal_for_a_queued_issue_names_the_clearing_command(
    configured_repo: tuple[Path, Path],
) -> None:
    _, state_dir = configured_repo
    invoke([*base_arguments(configured_repo), "init"])
    database = Database.open(state_dir / "state.db")
    try:
        with database.transaction() as connection:
            connection.execute(
                "INSERT INTO admitted_issues(issue_id, project_key, priority, "
                "state) VALUES ('DEMO-1', 'demo', 2, 'queued')"
            )
    finally:
        database.close()
    before = _counts(state_dir)

    code, payload = _run(configured_repo, "project", "archive", "demo")

    assert code == 1 and payload["refused"] == "active_work"
    assert "issue complete DEMO-1 --evidence" in payload["detail"]
    assert "cancel" in payload["detail"] and "in Linear" in payload["detail"]
    assert "pause the project" not in payload["detail"]
    assert _counts(state_dir) == before


def test_unarchive_names_the_resume_command_when_the_operator_pause_remains(
    configured_repo: tuple[Path, Path],
) -> None:
    _, state_dir = configured_repo
    invoke([*base_arguments(configured_repo), "init"])
    database = Database.open(state_dir / "state.db")
    try:
        registry = ProjectRegistry(
            database,
            events=EventStore(database),
            configured=lambda: {"demo": object()},
        )
        registry.pause("demo", idempotency_key="p" * 16, actor="cli:operator")
    finally:
        database.close()
    assert _run(configured_repo, "project", "archive", "demo")[0] == 0

    result = invoke([*base_arguments(configured_repo), "project", "unarchive", "demo"])

    assert result.exit_code == 0, result.stdout
    assert "hermes-command --json" in result.stdout
    assert '"intent": "resume"' in result.stdout and '"demo"' in result.stdout


def test_unarchive_of_a_configured_unregistered_project_is_a_noop(
    configured_repo: tuple[Path, Path],
) -> None:
    _, state_dir = configured_repo
    invoke([*base_arguments(configured_repo), "init"])
    before = _counts(state_dir)

    code, payload = _run(configured_repo, "project", "unarchive", "demo")

    assert code == 0, payload
    assert payload == {"project": "demo", "changed": False, "state": "active"}
    assert _counts(state_dir) == before


def test_unknown_project_is_refused_with_zero_writes(
    configured_repo: tuple[Path, Path],
) -> None:
    _, state_dir = configured_repo
    invoke([*base_arguments(configured_repo), "init"])
    before = _counts(state_dir)
    for verb in ("archive", "unarchive"):
        code, payload = _run(configured_repo, "project", verb, "nope")
        assert code == 1 and payload["refused"] == "unknown_project"
    assert _counts(state_dir) == before


class _Recorder:
    """Stands in for graph auto-admit and the lead wakes: records the
    project keys the daemon's per-project loop visits."""

    def __init__(self) -> None:
        self.seen: list[str] = []

    def tick(self, project_key: str) -> SimpleNamespace:
        self.seen.append(project_key)
        return SimpleNamespace(admitted=(), marked=(), held_first=())

    def commit_work_ready(self, project_key: str, **_: object) -> None:
        self.seen.append(f"wake:{project_key}")

    def commit_packets_released(self, project_key: str) -> None:
        pass

    def commit_slot_refill(self, project_key: str, **_: object) -> None:
        pass


def test_the_daemon_stops_ticking_an_archived_project_and_resumes_after_restore(
    tmp_path: Path,
) -> None:
    database = Database.open(tmp_path / "state.db")
    configured = {
        key: SimpleNamespace(repo_path=tmp_path, integration_branch="main")
        for key in ("alpha", "beta")
    }
    registry = ProjectRegistry(
        database,
        events=EventStore(database),
        configured=lambda: configured,  # type: ignore[arg-type,return-value]
    )
    recorder = _Recorder()

    def tick() -> list[str]:
        recorder.seen.clear()
        asyncio.run(
            _run_daemon(
                FakeService(),
                once=True,
                interval=60,
                projects=("alpha", "beta"),
                database=database,
                graph_auto_admit=recorder,  # type: ignore[arg-type]
                wakes=recorder,  # type: ignore[arg-type]
                slot_limits=lambda _key: 1,
            )
        )
        return list(recorder.seen)

    try:
        baseline = tick()
        assert "wake:alpha" in baseline and "wake:beta" in baseline

        preview = registry.archive_preview("beta")
        registry.archive(
            "beta",
            expected_revision=preview.revision,
            preview_digest=preview.digest,
            idempotency_key="k" * 24,
            actor="t",
        )
        archived = tick()
        assert "wake:alpha" in archived
        assert not any(key.endswith("beta") for key in archived)

        registry.restore(
            "beta", expected_revision=1, idempotency_key="r" * 24, actor="t"
        )
        restored = tick()
        assert "wake:beta" in restored
    finally:
        database.close()
