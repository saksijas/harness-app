"""Journaled relocation of one owned issue worktree (INFRA-385 slice B).

Every case runs against a REAL git repository with a REAL linked
worktree and a real ``Database``: the relocation primitive is ``git
worktree move``, so a fake git could only prove the bookkeeping, never
that HEAD, the branch, dirty tracked edits and untracked files survive.
"""

from __future__ import annotations

import inspect
import json
import os
import shutil
import subprocess
import threading
import time
from collections.abc import Iterator
from contextlib import redirect_stderr, redirect_stdout
from datetime import UTC, datetime, timedelta
from io import StringIO
from pathlib import Path
from typing import Any

import pytest

from hermes_orchestrator.cli import main
from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventStore
from hermes_orchestrator.git import WorktreeGit
from hermes_orchestrator.processes import ProcessRegistry
from hermes_orchestrator.worktree_relocation import (
    ABANDONED_EVENT,
    DEFERRED_REASON_CODES,
    INTENDED_EVENT,
    RELOCATED_EVENT,
    RelocationRefused,
    RelocationResult,
    WorktreeRelocation,
)
from hermes_orchestrator.worktrees import (
    CHECKPOINT_CLAIM_TTL_SECONDS,
    RELOCATION_OWNER_PREFIX,
    CleanupBlocked,
    WorktreeCustodian,
    WorktreeLeaseInput,
    WorktreeLeases,
    _prove_registered_checkout,
    dedicated_issue_path,
    validate_issue_worktree_lease,
)

PROJECT = "demo"
ISSUE = "ENG-1"
BRANCH = "feature/eng-1"
NOW = datetime(2026, 9, 18, 12, tzinfo=UTC)
STAMP = NOW.isoformat()
#: Past the one shared claim TTL, so a claim taken at ``NOW`` is stale.
LATER = NOW + timedelta(seconds=CHECKPOINT_CLAIM_TTL_SECONDS + 1)


def _git(args: tuple[str, ...], cwd: Path) -> str:
    result = subprocess.run(
        ("git", *args), cwd=cwd, capture_output=True, text=True, check=True
    )
    return result.stdout.strip()


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    path = tmp_path / "repo"
    path.mkdir()
    _git(("init", "-q", "-b", "main"), path)
    _git(("config", "user.email", "sol@example.com"), path)
    _git(("config", "user.name", "Sol"), path)
    (path / "README.md").write_text("base\n", encoding="utf-8")
    _git(("add", "-A"), path)
    _git(("commit", "-q", "-m", "base"), path)
    return path


@pytest.fixture
def source(repo: Path) -> Path:
    """The legacy derived checkout (``<repo parent>/<repo>-issue-<id>``)
    on the issue branch, with one dirty tracked edit and one untracked
    file that must survive the move."""

    path = dedicated_issue_path(repo, ISSUE)
    _git(("worktree", "add", "-q", "-b", BRANCH, str(path)), repo)
    (path / "README.md").write_text("edited\n", encoding="utf-8")
    (path / "scratch.txt").write_text("untracked\n", encoding="utf-8")
    return path


@pytest.fixture
def new_root(tmp_path: Path) -> Path:
    return tmp_path / "Work" / "harness-worktrees"


@pytest.fixture
def state_dir(tmp_path: Path) -> Path:
    path = tmp_path / "state"
    path.mkdir()
    return path


@pytest.fixture
def database(state_dir: Path) -> Iterator[Database]:
    value = Database.open(state_dir / "state.db")
    try:
        yield value
    finally:
        value.close()


def _register_lease(database: Database, repo: Path, source: Path) -> str:
    leases = WorktreeLeases(
        database, EventStore(database), now=lambda: NOW, ids=lambda: "lease-1"
    )
    return leases.register(
        WorktreeLeaseInput(
            project_key=PROJECT,
            issue_id=ISSUE,
            repo_path=str(repo),
            path=str(source),
            branch=BRANCH,
            remote="origin",
        )
    ).lease_id


def _seed_packet(database: Database, packet_id: str, worktree: str, state: str) -> None:
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO subagent_packets("
            "packet_id, issue_id, project_key, cell_id, session_id, generation, "
            "model_tier, effort, allowed_files_json, worktree, depends_on_json, "
            "red_test, verification_json, invariants, resource_note, state, "
            "created_at, updated_at) VALUES (?, ?, ?, 'cell-1', 'sess-1', 1, "
            "'sonnet', 'medium', '[\"src/a.py\"]', ?, '[]', 'tests/test_a.py', "
            "'[]', 'none', 'none', ?, ?, ?)",
            (packet_id, ISSUE, PROJECT, worktree, state, STAMP, STAMP),
        )


def _seed_claimed_node(
    database: Database, node_id: str, claims: list[str], *, bind: bool
) -> None:
    claims_json = json.dumps(claims)
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO work_nodes(node_id, schema_version, project_key, kind, "
            "issue_id, title, state, claims_json, created_at, updated_at) "
            "VALUES (?, 1, ?, 'roadmap', NULL, ?, 'planned', ?, ?, ?)",
            (node_id, PROJECT, node_id, claims_json, STAMP, STAMP),
        )
        if bind:
            connection.execute(
                "INSERT INTO work_node_bindings(node_id, execution_node, "
                "completion_json, revision, updated_at, scope_hash, "
                "claims_json) VALUES (?, ?, '{}', 1, ?, 'scope', ?)",
                (node_id, f"issue:{ISSUE}", STAMP, claims_json),
            )


def _seed_process_lease(database: Database, cwd: str) -> None:
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO process_leases(lease_id, project_key, kind, pid, pgid, "
            "executable, cwd, create_time, state, acquired_at, updated_at) "
            "VALUES ('proc-1', ?, 'lead', 4242, 4242, 'claude', ?, 1.0, "
            "'active', ?, ?)",
            (PROJECT, cwd, STAMP, STAMP),
        )


def _seed_assignment(
    database: Database, assignment_id: str, lease_id: str, state: str
) -> None:
    """One ``lead_assignments`` row bound to ``lease_id``. ``state`` is
    one of the table's three CHECK values; only ``superseded`` is
    terminal."""

    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO lead_assignments("
            "assignment_id, schema_version, project_key, issue_id, cell_id, "
            "session_id, profile_alias, instruction_id, queue_transition, "
            "state, created_at, updated_at, worktree_lease_id) "
            "VALUES (?, 1, ?, ?, 'cell-1', 'sess-1', 'alias', 'instr-1', "
            "'queued->in_progress', ?, ?, ?, ?)",
            (assignment_id, PROJECT, ISSUE, state, STAMP, STAMP, lease_id),
        )


def _claim_owner(database: Database, lease_id: str) -> str | None:
    return _lease_row(database, lease_id)["cleanup_owner"]


def _service(
    database: Database, *, phase_hook=None, ids=None, now: datetime = NOW
) -> WorktreeRelocation:
    events = EventStore(database)
    return WorktreeRelocation(
        database,
        events,
        git=WorktreeGit(),
        registry=ProcessRegistry(database, events),
        now=lambda: now,
        ids=ids,
        phase_hook=phase_hook,
    )


def _events(database: Database, lease_id: str, event_type: str) -> list[dict]:
    rows = database.execute(
        "SELECT payload_json FROM events WHERE event_type = ? "
        "AND aggregate_type = 'worktree_lease' AND aggregate_id = ? "
        "ORDER BY sequence",
        (event_type, lease_id),
    ).fetchall()
    return [json.loads(str(row["payload_json"])) for row in rows]


def _lease_row(database: Database, lease_id: str) -> dict:
    row = database.execute(
        "SELECT * FROM worktree_leases WHERE lease_id = ?", (lease_id,)
    ).fetchone()
    return dict(row)


def _snapshot(database: Database) -> dict[str, list[dict]]:
    return {
        table: [
            dict(row)
            for row in database.execute(
                f"SELECT * FROM {table} ORDER BY rowid"
            ).fetchall()
        ]
        for table in (
            "worktree_leases",
            "subagent_packets",
            "work_nodes",
            "work_node_bindings",
            "events",
        )
    }


def _assert_checkout_identity(path: Path, head: str) -> None:
    assert _git(("rev-parse", "HEAD"), path) == head
    assert _git(("branch", "--show-current"), path) == BRANCH
    assert (path / "README.md").read_text(encoding="utf-8") == "edited\n"
    assert (path / "scratch.txt").read_text(encoding="utf-8") == "untracked\n"
    status = _git(("status", "--porcelain"), path).splitlines()
    assert {line.strip() for line in status} == {"M README.md", "?? scratch.txt"}


# ---------------------------------------------------------------------------
# Normal success, through the CLI subcommand
# ---------------------------------------------------------------------------


def _write_config(tmp_path: Path, repo: Path) -> None:
    config = tmp_path / "config"
    config.mkdir()
    (config / "projects.yaml").write_text(
        "projects:\n"
        f"  {PROJECT}:\n"
        "    linear_team: ENG\n"
        f"    repo_path: {repo}\n"
        "    integration_branch: main\n"
        "    github_repo: owner/demo\n",
        encoding="utf-8",
    )
    (config / "policies.yaml").write_text(
        "mode: observe\nmax_unresolved_ci_merges: 2\n", encoding="utf-8"
    )
    prompts = tmp_path / "prompts"
    prompts.mkdir(exist_ok=True)
    for name in ("claude-lead.md", "claude-harness.md", "codex-merger.md"):
        (prompts / name).write_text(f"# {name}\n", encoding="utf-8")


def _invoke(arguments: list[str]) -> tuple[int, str, str]:
    stdout, stderr = StringIO(), StringIO()
    with redirect_stdout(stdout), redirect_stderr(stderr):
        code = main(arguments)
    return code, stdout.getvalue(), stderr.getvalue()


def test_cli_relocates_one_owned_checkout_with_its_records(
    tmp_path: Path, repo: Path, source: Path, new_root: Path, state_dir: Path
) -> None:
    _write_config(tmp_path, repo)
    head = _git(("rev-parse", "HEAD"), source)
    target = new_root / source.name
    database = Database.open(state_dir / "state.db")
    try:
        lease_id = _register_lease(database, repo, source)
        # INFRA-385 critique #2 (M2): a NON-TERMINAL packet naming this
        # lane is a live writer and DEFERS the move
        # (``test_a_non_terminal_packet_in_the_lane_defers_with_zero_writes``),
        # so a relocatable lane carries only terminal packets of its own.
        # A non-terminal packet in ANOTHER lane of the same project is
        # neither a signal nor a row this move rewrites.
        _seed_packet(database, "pkt-done", str(source), "accepted")
        _seed_packet(
            database, "pkt-elsewhere", str(tmp_path / "other-lane"), "reserved"
        )
        _seed_claimed_node(
            database,
            "roadmap:a",
            [f"worktree:{source}", "file:src/a.py", f"worktree:{ISSUE}"],
            bind=True,
        )
        _seed_claimed_node(database, "roadmap:b", ["file:src/b.py"], bind=False)
        # INFRA-385 correction packet 4: this lane has no LIVE writer --
        # its only assignment is terminal (``superseded``). That is what
        # makes it relocatable; the non-terminal case is
        # ``test_a_non_terminal_assignment_defers_with_zero_writes``.
        _seed_assignment(database, "asg-old", lease_id, "superseded")
    finally:
        database.close()

    code, out, _err = _invoke(
        [
            "--repo-root",
            str(tmp_path),
            "--state-dir",
            str(state_dir),
            "worktree-relocate",
            "--project",
            PROJECT,
            "--issue",
            ISSUE,
            "--worktree-root",
            str(new_root),
            "--json",
        ]
    )

    assert code == 0, _err
    payload = json.loads(out)
    assert payload == {
        "lease_id": lease_id,
        "from": str(source),
        "to": str(target),
        "head_sha": head,
        "packets": 0,
        "claim_rows": 2,
        "state": "relocated",
        "relocation_id": payload["relocation_id"],
    }

    # The checkout moved with its identity intact and the old path is gone.
    assert not source.exists()
    _assert_checkout_identity(target, head)
    registered = {str(Path(p).resolve()) for p in WorktreeGit().worktree_list(repo)}
    assert str(target.resolve()) in registered
    assert str(source.resolve()) not in registered

    database = Database.open(state_dir / "state.db")
    try:
        lease = _lease_row(database, lease_id)
        assert lease["path"] == str(target)
        assert lease["state"] == "active"
        assert lease["branch"] == BRANCH
        packets = {
            row["packet_id"]: row["worktree"]
            for row in database.execute(
                "SELECT packet_id, worktree FROM subagent_packets"
            ).fetchall()
        }
        assert packets == {
            "pkt-done": str(source),
            "pkt-elsewhere": str(tmp_path / "other-lane"),
        }
        nodes = {
            row["node_id"]: json.loads(row["claims_json"])
            for row in database.execute(
                "SELECT node_id, claims_json FROM work_nodes"
            ).fetchall()
        }
        assert nodes == {
            "roadmap:a": [f"worktree:{target}", "file:src/a.py", f"worktree:{ISSUE}"],
            "roadmap:b": ["file:src/b.py"],
        }
        binding = database.execute(
            "SELECT claims_json FROM work_node_bindings WHERE node_id = 'roadmap:a'"
        ).fetchone()
        assert json.loads(binding["claims_json"]) == [
            f"worktree:{target}",
            "file:src/a.py",
            f"worktree:{ISSUE}",
        ]
        intended = _events(database, lease_id, INTENDED_EVENT)
        relocated = _events(database, lease_id, RELOCATED_EVENT)
        assert len(intended) == 1 and len(relocated) == 1
        assert intended[0] == {
            "project_key": PROJECT,
            "issue_id": ISSUE,
            "from": str(source),
            "to": str(target),
            "head_sha": head,
            "branch": BRANCH,
            "dirty": {"modified": 1, "untracked": 1},
            "relocation_id": payload["relocation_id"],
            "claimed_at": intended[0]["claimed_at"],
        }
        # The claim is the EXISTING cleanup-column ownership boundary,
        # held for the lease's whole relocation and cleared by phase 3
        # in the same statement that lands the lease at the target.
        assert lease["cleanup_owner"] is None
        assert lease["cleanup_claimed_at"] is None
        assert relocated[0] == {
            "project_key": PROJECT,
            "issue_id": ISSUE,
            "from": str(source),
            "to": str(target),
            "head_sha": head,
            "intent_head_sha": head,
            "head_drift": False,
            "relocation_id": payload["relocation_id"],
            "leases": 1,
            "packets": 0,
            "claim_rows": 2,
        }

        # The moved lane is still the one readable dedicated checkout for
        # the issue under the new root: the existing lease validation
        # accepts it once slice A's ``worktree_root`` keyword is on the
        # base; until then the same proof is made piecewise.
        leases = WorktreeLeases(database, EventStore(database))
        moved = leases.get(lease_id)
        parameters = inspect.signature(validate_issue_worktree_lease).parameters
        if "worktree_root" in parameters:
            validate_issue_worktree_lease(
                WorktreeGit(),
                moved,
                issue_id=ISSUE,
                repo_path=repo,
                branch=BRANCH,
                worktree_root=new_root,
            )
        else:
            assert Path(moved.path) == dedicated_issue_path(
                repo, ISSUE, worktree_root=new_root
            )
            _prove_registered_checkout(
                WorktreeGit(), repo_path=repo, path=Path(moved.path), branch=BRANCH
            )
    finally:
        database.close()


def test_cli_refusal_shape_and_exit_code(
    tmp_path: Path, repo: Path, source: Path, new_root: Path, state_dir: Path
) -> None:
    _write_config(tmp_path, repo)
    database = Database.open(state_dir / "state.db")
    try:
        _register_lease(database, repo, source)
        _seed_process_lease(database, str(source / "src"))
    finally:
        database.close()

    code, out, _err = _invoke(
        [
            "--repo-root",
            str(tmp_path),
            "--state-dir",
            str(state_dir),
            "worktree-relocate",
            "--project",
            PROJECT,
            "--issue",
            ISSUE,
            "--worktree-root",
            str(new_root),
            "--json",
        ]
    )

    # INFRA-385 correction packet 4: a live writer is a DEFERRAL, not an
    # error -- exit 0, kind "deferred", so one lane a Builder is working
    # in never fails a batch that relocates several.
    assert code == 0
    payload = json.loads(out)
    assert payload["kind"] == "deferred"
    assert payload["status"] == "deferred"
    assert payload["reason_code"] == "live_writer"
    assert "rerun" in payload["detail"] or "Rerun" in payload["detail"]
    assert source.exists()

    # A genuine error still exits 1 with kind "refused".
    code, out, _err = _invoke(
        [
            "--repo-root",
            str(tmp_path),
            "--state-dir",
            str(state_dir),
            "worktree-relocate",
            "--project",
            PROJECT,
            "--issue",
            "ENG-404",
            "--worktree-root",
            str(new_root),
            "--json",
        ]
    )
    assert code == 1
    payload = json.loads(out)
    assert payload["kind"] == "refused"
    assert payload["status"] == "refused"
    assert payload["reason_code"] == "lease_missing"


# ---------------------------------------------------------------------------
# Refusals: zero writes, no move, no intent
# ---------------------------------------------------------------------------


def _assert_zero_writes_and_no_move(
    database: Database, before: dict, source: Path, new_root: Path
) -> None:
    assert _snapshot(database) == before
    assert source.exists()
    assert not (new_root / source.name).exists()


def test_live_writer_is_deferred_with_zero_writes(
    database: Database, repo: Path, source: Path, new_root: Path
) -> None:
    _register_lease(database, repo, source)
    _seed_process_lease(database, str(source / "nested" / "cwd"))
    before = _snapshot(database)

    with pytest.raises(RelocationRefused) as refused:
        _service(database).relocate(PROJECT, ISSUE, worktree_root=new_root)

    assert refused.value.reason_code == "live_writer"
    _assert_zero_writes_and_no_move(database, before, source, new_root)


def test_cleanup_claimed_lease_refuses(
    database: Database, repo: Path, source: Path, new_root: Path
) -> None:
    lease_id = _register_lease(database, repo, source)
    # A live checkpoint claim holds the same ``cleanup_owner`` boundary a
    # cleanup claim does (INFRA-180), through the production claim path.
    WorktreeLeases(database, EventStore(database), now=lambda: NOW).claim_checkpoint(
        lease_id,
        owner="checkpoint:custodian-1",
        expected_writer_role="fable",
        expected_writer_generation=1,
    )
    before = _snapshot(database)

    with pytest.raises(RelocationRefused) as refused:
        _service(database).relocate(PROJECT, ISSUE, worktree_root=new_root)

    assert refused.value.reason_code == "cleanup_claimed"
    _assert_zero_writes_and_no_move(database, before, source, new_root)


def test_transferred_writer_refuses(
    database: Database, repo: Path, source: Path, new_root: Path
) -> None:
    lease_id = _register_lease(database, repo, source)
    with database.transaction() as connection:
        connection.execute(
            "UPDATE worktree_leases SET writer_role = 'sol', writer_ref = 'merger' "
            "WHERE lease_id = ?",
            (lease_id,),
        )
    before = _snapshot(database)

    with pytest.raises(RelocationRefused) as refused:
        _service(database).relocate(PROJECT, ISSUE, worktree_root=new_root)

    assert refused.value.reason_code == "writer_transferred"
    _assert_zero_writes_and_no_move(database, before, source, new_root)


def test_a_momentary_index_lock_does_not_defer(
    database: Database, repo: Path, source: Path, new_root: Path
) -> None:
    """INFRA-385 critique #2, T1 (too defensive). The candidate carried a
    ``git_operation_in_progress`` deferral -- its own reason code, its
    own deferral-set membership, its own notes row and its own test --
    to catch a momentary ``index.lock``, which any concurrent ``git
    status`` leaves for an instant and which ``git worktree move``
    refuses for itself anyway. It could only ever produce a FALSE
    deferral, so it is deleted: the external action is the check."""

    _register_lease(database, repo, source)
    lock = WorktreeGit().git_dir(source) / "index.lock"
    lock.write_text("", encoding="utf-8")

    assert (
        _service(database).relocate(PROJECT, ISSUE, worktree_root=new_root).state
        == "relocated"
    )


def test_occupied_target_refuses(
    database: Database, repo: Path, source: Path, new_root: Path
) -> None:
    _register_lease(database, repo, source)
    (new_root / source.name).mkdir(parents=True)
    before = _snapshot(database)

    with pytest.raises(RelocationRefused) as refused:
        _service(database).relocate(PROJECT, ISSUE, worktree_root=new_root)

    assert refused.value.reason_code == "target_occupied"
    assert _snapshot(database) == before
    assert source.exists()


def test_unregistered_source_refuses(
    database: Database, repo: Path, new_root: Path
) -> None:
    plain = dedicated_issue_path(repo, ISSUE)
    plain.mkdir()
    _register_lease(database, repo, plain)
    before = _snapshot(database)

    with pytest.raises(RelocationRefused) as refused:
        _service(database).relocate(PROJECT, ISSUE, worktree_root=new_root)

    assert refused.value.reason_code == "source_unproven"
    _assert_zero_writes_and_no_move(database, before, plain, new_root)


def test_reclaiming_lease_is_not_relocatable(
    database: Database, repo: Path, source: Path, new_root: Path
) -> None:
    lease_id = _register_lease(database, repo, source)
    with database.transaction() as connection:
        connection.execute(
            "UPDATE worktree_leases SET state = 'reclaiming' WHERE lease_id = ?",
            (lease_id,),
        )
    before = _snapshot(database)

    with pytest.raises(RelocationRefused) as refused:
        _service(database).relocate(PROJECT, ISSUE, worktree_root=new_root)

    assert refused.value.reason_code == "lease_not_relocatable"
    _assert_zero_writes_and_no_move(database, before, source, new_root)


# ---------------------------------------------------------------------------
# Replay, interruption, competition, drift
# ---------------------------------------------------------------------------


def test_replay_is_a_no_op_with_the_same_result(
    database: Database, repo: Path, source: Path, new_root: Path
) -> None:
    lease_id = _register_lease(database, repo, source)
    _seed_packet(database, "pkt-done", str(source), "accepted")
    first = _service(database).relocate(PROJECT, ISSUE, worktree_root=new_root)
    assert first.state == "relocated"
    before = _snapshot(database)

    again = _service(database).relocate(PROJECT, ISSUE, worktree_root=new_root)

    assert again.state == "already_relocated"
    assert again.as_dict() == {**first.as_dict(), "state": "already_relocated"}
    assert _snapshot(database) == before
    assert len(_events(database, lease_id, RELOCATED_EVENT)) == 1


def test_relocated_lease_checkout_key_and_identity_are_recomputed(
    database: Database, repo: Path, source: Path, new_root: Path
) -> None:
    """INFRA-385 + INFRA-371 (0123) integration: phase 3 rewrites
    ``worktree_leases.path`` to the new root, but ``worktree_identity``
    is marker-backed (it lives inside the checkout itself, so it moves
    verbatim with the directory) and must stay byte-for-byte unchanged,
    while ``checkout_key`` -- the row's own cached canonical realpath
    (:class:`hermes_orchestrator.graph_lifecycle.ResolvedCheckout`) --
    must be recomputed to the NEW path's realpath in the SAME UPDATE, or
    the durable ``checkout_key = ?`` lookup
    (:func:`hermes_orchestrator.graph_lifecycle.
    durable_live_worktree_identity_matches_in`) would silently go stale
    the instant ``git worktree move`` retargets the directory."""

    from hermes_orchestrator.graph_lifecycle import (
        durable_live_worktree_identity_matches_in,
    )

    lease_id = _register_lease(database, repo, source)
    before_row = _lease_row(database, lease_id)
    identity_before = before_row["worktree_identity"]
    assert identity_before is not None

    result = _service(database).relocate(PROJECT, ISSUE, worktree_root=new_root)
    assert result.state == "relocated"
    target = Path(result.to_path)

    after_row = _lease_row(database, lease_id)
    assert after_row["worktree_identity"] == identity_before
    assert after_row["checkout_key"] == os.path.realpath(target)

    # The relocated lease is still found by both durable-identity readers
    # at its NEW path -- neither one is looking at a stale cached key.
    with database.transaction() as connection:
        matches = durable_live_worktree_identity_matches_in(connection, str(target))
    assert [match.identity for match in matches] == [identity_before]

    lease = WorktreeLeases(database, EventStore(database)).get(lease_id)
    validate_issue_worktree_lease(
        WorktreeGit(),
        lease,
        issue_id=ISSUE,
        repo_path=repo,
        branch=BRANCH,
        worktree_root=new_root,
    )


def test_interrupted_after_the_move_converges_on_one_relocation(
    database: Database, repo: Path, source: Path, new_root: Path
) -> None:
    lease_id = _register_lease(database, repo, source)
    head = _git(("rev-parse", "HEAD"), source)
    target = new_root / source.name

    class Crash(RuntimeError):
        pass

    def crash_after_move(phase: str) -> None:
        if phase == "moved":
            raise Crash(phase)

    with pytest.raises(Crash):
        _service(database, phase_hook=crash_after_move).relocate(
            PROJECT, ISSUE, worktree_root=new_root
        )

    # Phase 1 committed the intent and phase 2 moved the checkout; the
    # lease still names the old path -- the durable record is honest
    # about what has not been committed yet.
    assert not source.exists()
    _assert_checkout_identity(target, head)
    assert _lease_row(database, lease_id)["path"] == str(source)
    assert len(_events(database, lease_id, INTENDED_EVENT)) == 1
    assert _events(database, lease_id, RELOCATED_EVENT) == []
    intent_id = _events(database, lease_id, INTENDED_EVENT)[0]["relocation_id"]

    # A packet planned in the relocation WINDOW -- the one way a
    # non-terminal packet can still name the source once phase 1 has
    # proved there was none (INFRA-385 critique #2, M2): phase 1's
    # predicates do not run again on a resume, so phase 3 is what has to
    # carry the row across.
    _seed_packet(database, "pkt-window", str(source / "sub"), "planned")

    result = _service(database).relocate(PROJECT, ISSUE, worktree_root=new_root)

    assert result.state == "relocated"
    assert result.relocation_id == intent_id
    assert result.packets == 1
    assert (
        database.execute(
            "SELECT worktree FROM subagent_packets WHERE packet_id = 'pkt-window'"
        ).fetchone()["worktree"]
        == str(target / "sub")
    )
    assert _lease_row(database, lease_id)["path"] == str(target)
    assert len(_events(database, lease_id, INTENDED_EVENT)) == 1
    assert len(_events(database, lease_id, RELOCATED_EVENT)) == 1
    _assert_checkout_identity(target, head)


def test_interrupted_before_the_move_with_a_fresh_claim_refuses_in_progress(
    database: Database, repo: Path, source: Path, new_root: Path
) -> None:
    """A caller interrupted after the intent committed but before ``git
    worktree move`` ran leaves the lease claimed by ``relocate:<id>``. A
    retry while that claim is still YOUNGER than the shared claim TTL
    must never race the move: it defers typed, zero writes, naming the
    same claim, and the source is exactly where it was."""

    lease_id = _register_lease(database, repo, source)

    class Crash(RuntimeError):
        pass

    def crash_after_intent(phase: str) -> None:
        if phase == "intended":
            raise Crash(phase)

    with pytest.raises(Crash):
        _service(database, phase_hook=crash_after_intent).relocate(
            PROJECT, ISSUE, worktree_root=new_root
        )
    assert source.exists()
    first_intent = _events(database, lease_id, INTENDED_EVENT)[0]["relocation_id"]
    assert _claim_owner(database, lease_id) == RELOCATION_OWNER_PREFIX + first_intent
    before = _snapshot(database)

    with pytest.raises(RelocationRefused) as refused:
        _service(database).relocate(PROJECT, ISSUE, worktree_root=new_root)

    assert refused.value.reason_code == "relocation_in_progress"
    assert first_intent in refused.value.detail
    _assert_zero_writes_and_no_move(database, before, source, new_root)
    assert len(_events(database, lease_id, INTENDED_EVENT)) == 1


def test_a_stale_claim_whose_move_never_ran_is_released_and_starts_over(
    database: Database, repo: Path, source: Path, new_root: Path
) -> None:
    """INFRA-385 correction packet 1. The same interruption, but the
    claim is now older than the shared claim TTL and the SOURCE is still
    registered with the target absent: nothing moved, so the claim
    reserves nothing. It is released (journalled
    ``worktree.relocation_abandoned``) in the resuming transaction and a
    FRESH phase 1 runs -- a new claim, a new intent, HEAD re-read -- so
    an ordinary Builder commit made at the still-valid old path in the
    meantime converges instead of wedging the lease.

    No raw SQL anywhere in this test: the lane is cleared entirely by
    the command an agent runs."""

    lease_id = _register_lease(database, repo, source)
    target = new_root / source.name

    class Crash(RuntimeError):
        pass

    def crash_after_intent(phase: str) -> None:
        if phase == "intended":
            raise Crash(phase)

    with pytest.raises(Crash):
        _service(database, phase_hook=crash_after_intent).relocate(
            PROJECT, ISSUE, worktree_root=new_root
        )
    assert source.exists()
    first_intent = _events(database, lease_id, INTENDED_EVENT)[0]["relocation_id"]
    assert _claim_owner(database, lease_id) == RELOCATION_OWNER_PREFIX + first_intent

    # The Builder goes on working at the old path, which is still the
    # lane's real, registered checkout.
    _git(("commit", "-q", "--allow-empty", "-m", "builder work"), source)
    drifted_head = _git(("rev-parse", "HEAD"), source)
    assert drifted_head != first_intent

    result = _service(database, now=LATER).relocate(
        PROJECT, ISSUE, worktree_root=new_root
    )

    assert result.state == "relocated"
    assert result.head_sha == drifted_head
    # A fresh phase 1: the stale claim was abandoned and a NEW intent
    # minted against the RE-READ head.
    abandoned = _events(database, lease_id, ABANDONED_EVENT)
    assert [item["relocation_id"] for item in abandoned] == [first_intent]
    assert abandoned[0]["reason"] == "nothing_moved"
    intents = _events(database, lease_id, INTENDED_EVENT)
    assert len(intents) == 2
    assert intents[1]["relocation_id"] == result.relocation_id != first_intent
    assert intents[1]["head_sha"] == drifted_head
    relocated = _events(database, lease_id, RELOCATED_EVENT)
    assert len(relocated) == 1
    assert relocated[0]["head_drift"] is False
    assert _claim_owner(database, lease_id) is None
    assert _lease_row(database, lease_id)["path"] == str(target)
    assert _git(("rev-parse", "HEAD"), target) == drifted_head
    # The lane is usable again: the lease names the readable checkout.
    leases = WorktreeLeases(database, EventStore(database))
    validate_issue_worktree_lease(
        WorktreeGit(),
        leases.get(lease_id),
        issue_id=ISSUE,
        repo_path=repo,
        branch=BRANCH,
        worktree_root=new_root,
    )


def test_a_stale_claim_is_released_even_when_the_fresh_phase_one_refuses(
    database: Database, repo: Path, source: Path, new_root: Path
) -> None:
    """INFRA-385 critique #2, B1. The release of a claim that reserved
    nothing must SURVIVE the fresh phase 1 refusing.

    The crash leaves a ``relocate:`` claim; the source checkout then
    becomes unreadable (removed by hand, repaired, an unmounted volume),
    so the fresh phase 1 refuses ``source_unproven``. When the release
    lives inside phase 1's own transaction that refusal rolls it back,
    and NOTHING else in the codebase supersedes a ``relocate:`` claim
    whose lease path is gone (``claim_cleanup``/``claim_checkpoint``
    match ``checkpoint:%``; ``transfer_writer_in`` needs the lease path
    to exist), so the only exit is a raw database edit. The release is
    therefore committed in its OWN transaction before phase 1 runs."""

    lease_id = _register_lease(database, repo, source)

    class Crash(RuntimeError):
        pass

    def crash_after_intent(phase: str) -> None:
        if phase == "intended":
            raise Crash(phase)

    with pytest.raises(Crash):
        _service(database, phase_hook=crash_after_intent).relocate(
            PROJECT, ISSUE, worktree_root=new_root
        )
    first_intent = _events(database, lease_id, INTENDED_EVENT)[0]["relocation_id"]
    assert _claim_owner(database, lease_id) == RELOCATION_OWNER_PREFIX + first_intent

    shutil.rmtree(source)

    with pytest.raises(RelocationRefused) as refused:
        _service(database, now=LATER).relocate(
            PROJECT, ISSUE, worktree_root=new_root
        )

    assert refused.value.reason_code == "source_unproven"
    # The claim is GONE although the call that dropped it refused, and
    # the drop is journalled: the lease is an ordinary unclaimed lane
    # again, which cleanup, a checkpoint claim and a writer transfer can
    # all take. No raw SQL anywhere in this test.
    assert _claim_owner(database, lease_id) is None
    assert _lease_row(database, lease_id)["cleanup_claimed_at"] is None
    abandoned = _events(database, lease_id, ABANDONED_EVENT)
    assert [item["relocation_id"] for item in abandoned] == [first_intent]
    assert abandoned[0]["reason"] == "nothing_moved"
    # Rerunning is idempotent: the same refusal, no second abandonment,
    # and no new claim left behind.
    with pytest.raises(RelocationRefused) as again:
        _service(database, now=LATER).relocate(
            PROJECT, ISSUE, worktree_root=new_root
        )
    assert again.value.reason_code == "source_unproven"
    assert _claim_owner(database, lease_id) is None
    assert len(_events(database, lease_id, ABANDONED_EVENT)) == 1


class _FaultyMoveGit:
    """Delegates every :class:`RelocationGitPort` method to a REAL
    :class:`WorktreeGit` except ``worktree_move``, which raises on its
    first call -- exactly as a locked worktree or a cross-device
    (``EXDEV``) rename would from the real ``git worktree move`` -- and
    behaves like the real move on every later call. Review-contract
    "Interrupted external action": this is the fault injected AT the
    external action itself, through the real port, never a fake that
    only proves the bookkeeping."""

    def __init__(self) -> None:
        self._real = WorktreeGit()
        self.move_calls = 0

    def worktree_list(self, repo_path: Path) -> tuple[str, ...]:
        return self._real.worktree_list(repo_path)

    def branch(self, path: Path) -> str | None:
        return self._real.branch(path)

    def status_of(self, path: Path) -> Any:
        return self._real.status_of(path)

    def verified_head_sha(self, path: Path) -> str:
        return self._real.verified_head_sha(path)

    def git_dir(self, path: Path) -> Path:
        return self._real.git_dir(path)

    def worktree_move(self, repo_path: Path, old: Path, new: Path) -> None:
        self.move_calls += 1
        if self.move_calls == 1:
            raise OSError(18, "Invalid cross-device link")  # EXDEV
        self._real.worktree_move(repo_path, old, new)


def test_move_failed_releases_its_own_claim_then_a_retry_converges(
    database: Database, repo: Path, source: Path, new_root: Path
) -> None:
    """Review-contract "Interrupted external action", plus INFRA-385
    correction packet 2. ``move_failed`` must be exercised with a REAL
    ``git worktree move`` failure -- a locked worktree or an ``EXDEV``
    cross-device rename raises from INSIDE the git call.

    A failed move moved NOTHING, so the claim reserves nothing: it is
    released immediately (``worktree.relocation_abandoned``) and the
    lane is left exactly as it was, unclaimed. The retry is therefore an
    ordinary fresh relocation -- no TTL wait, no operator -- and it
    converges with the lease id, provenance and ``checkout_key`` correct
    at the new path."""

    lease_id = _register_lease(database, repo, source)
    head = _git(("rev-parse", "HEAD"), source)
    target = new_root / source.name

    faulty = _FaultyMoveGit()
    events = EventStore(database)
    service = WorktreeRelocation(
        database,
        events,
        git=faulty,
        registry=ProcessRegistry(database, events),
        now=lambda: NOW,
    )

    with pytest.raises(RelocationRefused) as refused:
        service.relocate(PROJECT, ISSUE, worktree_root=new_root)

    assert refused.value.reason_code == "move_failed"
    assert "worktree-relocate" in refused.value.detail
    assert faulty.move_calls == 1

    intents = _events(database, lease_id, INTENDED_EVENT)
    assert len(intents) == 1
    relocation_id = intents[0]["relocation_id"]
    lease_after_failure = _lease_row(database, lease_id)
    # The claim is gone: no wait, nothing for an agent to clear.
    assert lease_after_failure["cleanup_owner"] is None
    assert lease_after_failure["cleanup_claimed_at"] is None
    assert lease_after_failure["path"] == str(source)
    abandoned = _events(database, lease_id, ABANDONED_EVENT)
    assert [item["relocation_id"] for item in abandoned] == [relocation_id]
    assert abandoned[0]["reason"] == "move_failed"
    assert _events(database, lease_id, RELOCATED_EVENT) == []

    # The source checkout is exactly as it was: still registered, still
    # at HEAD with its dirty tracked edit and untracked file, and the
    # target was never registered.
    assert not target.exists()
    _assert_checkout_identity(source, head)
    registered = {str(Path(p).resolve()) for p in WorktreeGit().worktree_list(repo)}
    assert str(source.resolve()) in registered
    assert str(target.resolve()) not in registered

    # Retry, working git (the SAME faulty double, now past its one
    # injected failure): a fresh phase 1 and phase 3 converge.
    result = service.relocate(PROJECT, ISSUE, worktree_root=new_root)

    assert faulty.move_calls == 2
    assert result.state == "relocated"
    assert result.lease_id == lease_id
    assert result.relocation_id != relocation_id
    assert result.from_path == str(source)
    assert result.to_path == str(target)

    lease_after_retry = _lease_row(database, lease_id)
    assert lease_after_retry["path"] == str(target)
    assert lease_after_retry["cleanup_owner"] is None
    assert lease_after_retry["cleanup_claimed_at"] is None
    assert lease_after_retry["checkout_key"] == os.path.realpath(target)

    intents_after = _events(database, lease_id, INTENDED_EVENT)
    relocated_after = _events(database, lease_id, RELOCATED_EVENT)
    assert len(intents_after) == 2
    assert len(relocated_after) == 1
    assert relocated_after[0] == {
        "project_key": PROJECT,
        "issue_id": ISSUE,
        "from": str(source),
        "to": str(target),
        "head_sha": head,
        "intent_head_sha": head,
        "head_drift": False,
        "relocation_id": result.relocation_id,
        "leases": 1,
        "packets": 0,
        "claim_rows": 0,
    }
    _assert_checkout_identity(target, head)
    registered_after = {
        str(Path(p).resolve()) for p in WorktreeGit().worktree_list(repo)
    }
    assert str(target.resolve()) in registered_after
    assert str(source.resolve()) not in registered_after


def test_a_completed_move_is_finished_when_the_old_path_is_re_registered(
    database: Database, repo: Path, source: Path, new_root: Path
) -> None:
    """INFRA-385 critique #2, B2 (data loss). The move ran, then
    something re-registered a DIFFERENT checkout at the freed old path
    (``git worktree add`` on it, an INFRA-386 reclaim, a repair), so both
    paths are registered.

    "The move completed" is proven at the TARGET alone, so this is still
    the completed move it is: phase 3 finishes it and the lease follows
    the checkout. The previous rule ("target registered AND source not
    registered") called this "nothing moved", dropped the claim, and the
    fresh phase 1 refused ``target_occupied`` printing
    ``git worktree remove <target>`` -- where ``<target>`` is this
    lane's own relocated checkout, carrying the Builder's dirty and
    untracked work. Running the printed command would have destroyed it.
    """

    lease_id = _register_lease(database, repo, source)
    target = new_root / source.name

    def crash_after_move(phase: str) -> None:
        if phase == "moved":
            raise RuntimeError(phase)

    with pytest.raises(RuntimeError):
        _service(database, phase_hook=crash_after_move).relocate(
            PROJECT, ISSUE, worktree_root=new_root
        )
    head = _git(("rev-parse", "HEAD"), target)
    _git(("worktree", "add", "-q", "-b", "other/branch", str(source)), repo)

    result = _service(database, now=LATER).relocate(
        PROJECT, ISSUE, worktree_root=new_root
    )

    assert result.state == "relocated"
    assert result.to_path == str(target)
    assert _lease_row(database, lease_id)["path"] == str(target)
    assert _claim_owner(database, lease_id) is None
    # The lane's checkout is intact at the target, and the foreign
    # checkout that took the old path is untouched -- nothing told
    # anyone to remove either of them.
    _assert_checkout_identity(target, head)
    assert _git(("branch", "--show-current"), source) == "other/branch"


def test_a_foreign_checkout_at_the_source_refuses_naming_the_source(
    database: Database, repo: Path, source: Path, new_root: Path
) -> None:
    """INFRA-385 critique #2, B2. Nothing has moved and the lane's own
    path now carries a checkout on somebody else's branch. The refusal
    names the SOURCE it could not prove -- it never reaches the
    target-occupied check, so it can never print a destructive command
    against a path this lane owns."""

    _register_lease(database, repo, source)
    target = new_root / source.name
    target.mkdir(parents=True)
    _git(("worktree", "remove", "--force", str(source)), repo)
    _git(("worktree", "add", "-q", "-b", "other/branch", str(source)), repo)
    before = _snapshot(database)

    with pytest.raises(RelocationRefused) as refused:
        _service(database).relocate(PROJECT, ISSUE, worktree_root=new_root)

    assert refused.value.reason_code == "source_unproven"
    assert str(source) in refused.value.detail
    assert f"git worktree remove {target}" not in refused.value.detail
    assert _snapshot(database) == before


def test_competing_phase_three_has_exactly_one_winner(
    state_dir: Path, repo: Path, source: Path, new_root: Path
) -> None:
    target = new_root / source.name
    setup = Database.open(state_dir / "state.db")
    try:
        lease_id = _register_lease(setup, repo, source)

        def crash_after_move(phase: str) -> None:
            if phase == "moved":
                raise RuntimeError(phase)

        with pytest.raises(RuntimeError):
            _service(setup, phase_hook=crash_after_move).relocate(
                PROJECT, ISSUE, worktree_root=new_root
            )
    finally:
        setup.close()

    # Two independent connections both find the pending intent with the
    # checkout already at the target, meet at the barrier AFTER their
    # read-only phase 1, and race phase 3's compare-and-set.
    barrier = threading.Barrier(2)

    def meet(phase: str) -> None:
        if phase == "moved":
            barrier.wait(timeout=30)

    outcomes: dict[str, object] = {}

    def run(name: str) -> None:
        handle = Database.open(state_dir / "state.db")
        try:
            outcomes[name] = _service(handle, phase_hook=meet).relocate(
                PROJECT, ISSUE, worktree_root=new_root
            )
        except RelocationRefused as error:
            outcomes[name] = error
        finally:
            handle.close()

    threads = [threading.Thread(target=run, args=(name,)) for name in ("a", "b")]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)

    winners = [v for v in outcomes.values() if not isinstance(v, Exception)]
    losers = [v for v in outcomes.values() if isinstance(v, RelocationRefused)]
    assert len(winners) == 1 and len(losers) == 1
    assert winners[0].state == "relocated"
    assert losers[0].reason_code == "lease_changed"

    check = Database.open(state_dir / "state.db")
    try:
        assert _lease_row(check, lease_id)["path"] == str(target)
        assert len(_events(check, lease_id, RELOCATED_EVENT)) == 1
        assert len(_events(check, lease_id, INTENDED_EVENT)) == 1
    finally:
        check.close()


def test_head_drift_after_the_move_is_recorded_and_the_lease_follows(
    database: Database, repo: Path, source: Path, new_root: Path
) -> None:
    """INFRA-385 correction packet 1. A commit landing between phase 1
    and phase 3 is ORDINARY Builder work, and it travels with the
    directory ``git worktree move`` relocated. The lease FOLLOWS the
    checkout: phase 3 re-proves the registered checkout at the target,
    lands the lease there, and records the drift in
    ``worktree.relocated`` (``head_sha`` observed, ``intent_head_sha``,
    ``head_drift``) instead of refusing forever."""

    lease_id = _register_lease(database, repo, source)
    target = new_root / source.name
    intended_head = _git(("rev-parse", "HEAD"), source)

    def commit_at_target(phase: str) -> None:
        if phase == "moved":
            _git(("commit", "-q", "--allow-empty", "-m", "drift"), target)
            # Planned in the relocation window, so phase 3 still has a
            # packet row to carry across (see M2 above).
            _seed_packet(database, "pkt-window", str(source), "planned")

    result = _service(database, phase_hook=commit_at_target).relocate(
        PROJECT, ISSUE, worktree_root=new_root
    )
    drifted_head = _git(("rev-parse", "HEAD"), target)

    assert result.state == "relocated"
    assert result.head_sha == drifted_head != intended_head
    lease = _lease_row(database, lease_id)
    assert lease["path"] == str(target)
    assert lease["cleanup_owner"] is None and lease["cleanup_claimed_at"] is None
    packet = database.execute(
        "SELECT worktree FROM subagent_packets WHERE packet_id = 'pkt-window'"
    ).fetchone()
    assert packet["worktree"] == str(target)
    intents = _events(database, lease_id, INTENDED_EVENT)
    assert len(intents) == 1 and intents[0]["head_sha"] == intended_head
    relocated = _events(database, lease_id, RELOCATED_EVENT)
    assert len(relocated) == 1
    assert relocated[0]["head_sha"] == drifted_head
    assert relocated[0]["intent_head_sha"] == intended_head
    assert relocated[0]["head_drift"] is True
    assert not source.exists()

    # Replay is the ordinary no-op, not a second refusal.
    again = _service(database).relocate(PROJECT, ISSUE, worktree_root=new_root)
    assert again.state == "already_relocated"


def test_concurrent_phase_one_claims_the_lease_exactly_once(
    state_dir: Path, repo: Path, source: Path, new_root: Path
) -> None:
    """F2 closure: two truly concurrent callers, each with its own
    connection, must never both mint an intent for the same lease. The
    loser's CAS finds ``cleanup_owner`` already set (by the winner's
    already-committed phase 1) and refuses ``relocation_in_progress``
    typed with zero writes -- it never mints a second intent to race
    ``git worktree move`` against the winner."""

    setup = Database.open(state_dir / "state.db")
    try:
        lease_id = _register_lease(setup, repo, source)
    finally:
        setup.close()

    release = threading.Event()

    def hold_after_intent(phase: str) -> None:
        if phase == "intended":
            # Give the other connection every opportunity to attempt
            # (and lose) its own claim before this caller's git move
            # runs, so the two calls genuinely overlap in wall time.
            release.wait(timeout=30)

    outcomes: dict[str, object] = {}

    def run(name: str, hook) -> None:
        handle = Database.open(state_dir / "state.db")
        events = EventStore(handle)
        try:
            outcomes[name] = WorktreeRelocation(
                handle,
                events,
                git=WorktreeGit(),
                registry=ProcessRegistry(handle, events),
                now=lambda: NOW,
                phase_hook=hook,
            ).relocate(PROJECT, ISSUE, worktree_root=new_root)
        except RelocationRefused as error:
            outcomes[name] = error
        finally:
            handle.close()

    winner = threading.Thread(target=run, args=("winner", hold_after_intent))
    winner.start()
    # A short, deterministic head start: "winner" reaches phase 1's CAS
    # and commits its claim well before "loser" starts, so the race is
    # over the CAS's outcome, not over which thread's transaction opens
    # first.
    time.sleep(0.2)
    loser = threading.Thread(target=run, args=("loser", lambda _phase: None))
    loser.start()
    loser.join(timeout=30)
    release.set()
    winner.join(timeout=30)

    assert isinstance(outcomes["winner"], RelocationResult)
    assert outcomes["winner"].state == "relocated"
    assert isinstance(outcomes["loser"], RelocationRefused)
    assert outcomes["loser"].reason_code == "relocation_in_progress"

    check = Database.open(state_dir / "state.db")
    try:
        intents = _events(check, lease_id, INTENDED_EVENT)
        relocated = _events(check, lease_id, RELOCATED_EVENT)
        assert len(intents) == 1
        assert len(relocated) == 1
        assert intents[0]["relocation_id"] == outcomes["winner"].relocation_id
        assert relocated[0]["relocation_id"] == outcomes["winner"].relocation_id
        assert _claim_owner(check, lease_id) is None
    finally:
        check.close()


# ---------------------------------------------------------------------------
# INFRA-385 correction packet 3: the ONE ownership boundary fences the
# relocation window, because the relocation holds the same claim column
# every other owner already honours.
# ---------------------------------------------------------------------------


def test_a_writer_transfer_is_refused_while_a_relocation_holds_the_lease(
    database: Database, repo: Path, source: Path, new_root: Path
) -> None:
    """The Reviewer's R2: a candidate-ready style fable -> sol hand-over
    landing inside the relocation window used to succeed, leaving the
    lease sol-owned at a path that no longer existed. The relocation now
    holds the EXISTING ``cleanup_owner`` boundary, so
    ``transfer_writer`` refuses it with no new fence."""

    lease_id = _register_lease(database, repo, source)
    head = _git(("rev-parse", "HEAD"), source)
    leases = WorktreeLeases(database, EventStore(database), now=lambda: NOW)
    blocked: list[CleanupBlocked] = []

    def transfer_inside_the_claim(phase: str) -> None:
        if phase == "intended":
            with pytest.raises(CleanupBlocked) as refused:
                leases.transfer_writer(
                    lease_id,
                    expected_writer_role="fable",
                    expected_writer_ref=None,
                    to_writer_role="sol",
                    to_writer_ref="rev-1",
                    observed_head=head,
                    tree_clean=True,
                    submitted_candidate_sha=head,
                )
            blocked.append(refused.value)

    result = _service(database, phase_hook=transfer_inside_the_claim).relocate(
        PROJECT, ISSUE, worktree_root=new_root
    )

    assert len(blocked) == 1
    assert "claimed by relocate" in str(blocked[0])
    assert "worktree-relocate" in str(blocked[0])
    # The relocation completed and the lane stayed fable's.
    assert result.state == "relocated"
    lease = _lease_row(database, lease_id)
    assert lease["writer_role"] == "builder"
    assert lease["path"] == str(new_root / source.name)
    assert lease["cleanup_owner"] is None


def test_a_cleanup_claim_is_refused_while_a_relocation_holds_the_lease(
    database: Database, repo: Path, source: Path, new_root: Path
) -> None:
    """``claim_cleanup``'s existing CAS already requires an unclaimed
    (or stale ``checkpoint:``) lease, so a relocation's claim fences a
    lane reclamation with no new code."""

    lease_id = _register_lease(database, repo, source)
    leases = WorktreeLeases(database, EventStore(database), now=lambda: NOW)
    leases.record_checkpoint(
        lease_id, checkpoint_id="cp-1", sha="a" * 40, message=None
    )
    blocked: list[CleanupBlocked] = []

    def claim_inside_the_claim(phase: str) -> None:
        if phase == "intended":
            with pytest.raises(CleanupBlocked) as refused:
                leases.claim_cleanup(lease_id, owner="cleanup:tok-1")
            blocked.append(refused.value)

    result = _service(database, phase_hook=claim_inside_the_claim).relocate(
        PROJECT, ISSUE, worktree_root=new_root
    )

    assert len(blocked) == 1
    assert result.state == "relocated"
    lease = _lease_row(database, lease_id)
    assert lease["state"] == "checkpointed"
    assert lease["cleanup_owner"] is None


def test_a_checkpoint_claim_is_refused_while_a_relocation_holds_the_lease(
    database: Database, repo: Path, source: Path, new_root: Path
) -> None:
    """``claim_checkpoint`` shares the same column, so a checkpoint's
    git mutation can never start inside the relocation window."""

    lease_id = _register_lease(database, repo, source)
    leases = WorktreeLeases(database, EventStore(database), now=lambda: NOW)
    blocked: list[CleanupBlocked] = []

    def claim_inside_the_claim(phase: str) -> None:
        if phase == "intended":
            with pytest.raises(CleanupBlocked) as refused:
                leases.claim_checkpoint(
                    lease_id,
                    owner="checkpoint:tok-1",
                    expected_writer_role="fable",
                    expected_writer_generation=1,
                )
            blocked.append(refused.value)

    result = _service(database, phase_hook=claim_inside_the_claim).relocate(
        PROJECT, ISSUE, worktree_root=new_root
    )

    assert len(blocked) == 1
    assert result.state == "relocated"
    assert _lease_row(database, lease_id)["cleanup_owner"] is None


# ---------------------------------------------------------------------------
# INFRA-385 correction packet 4: the live-writer signal production has.
# ---------------------------------------------------------------------------


def test_a_non_terminal_assignment_defers_with_zero_writes(
    database: Database, repo: Path, source: Path, new_root: Path
) -> None:
    """An ACTIVE lane with a non-terminal ``lead_assignments`` row bound
    to its lease and NO process lease at all -- exactly what live state
    looks like while a Builder works, since live state has never held a
    process lease whose ``cwd`` is under an issue worktree -- defers
    with zero writes, naming what clears it."""

    lease_id = _register_lease(database, repo, source)
    _seed_assignment(database, "asg-live", lease_id, "acknowledged")
    assert database.execute("SELECT count(*) AS n FROM process_leases").fetchone()[
        "n"
    ] == 0
    before = _snapshot(database)

    with pytest.raises(RelocationRefused) as deferred:
        _service(database).relocate(PROJECT, ISSUE, worktree_root=new_root)

    assert deferred.value.reason_code == "live_writer"
    assert deferred.value.reason_code in DEFERRED_REASON_CODES
    assert "asg-live" in deferred.value.detail
    assert "worktree-relocate" in deferred.value.detail
    # INFRA-385 critique #2, M1: the message must NOT name
    # `assignment-supersede`. That command requires an unreleased hold
    # for a `published` packet, and on success it publishes a SUCCESSOR
    # in state `published` bound to the SAME worktree lease
    # (`assignment_supersede.publish_in`), so the deferral survives it --
    # a lever that does not exist is worse than naming none.
    assert "assignment-supersede" not in deferred.value.detail
    assert "superseded" in deferred.value.detail
    _assert_zero_writes_and_no_move(database, before, source, new_root)


def test_a_non_terminal_packet_in_the_lane_defers_with_zero_writes(
    database: Database, repo: Path, source: Path, new_root: Path
) -> None:
    """INFRA-385 critique #2, M2. A non-terminal ``subagent_packets``
    row naming this checkout is a subagent that may be running in it --
    the module's own docstring says so, and phase 3 rewrites exactly
    those rows -- but it was not a live-writer signal, so a lane
    carrying a ``planned``/``reserved``/``returned`` packet and NO
    assignment relocated underneath it. Live evidence when this was
    found: lane ``1ALL-3360`` was relocatable while carrying a
    ``planned`` rework packet naming that exact worktree.

    A reserved packet has no ``lead_assignments`` row of its own, so the
    assignment signal cannot see it."""

    lease_id = _register_lease(database, repo, source)
    _seed_packet(database, "pkt-live", str(source / "src"), "reserved")
    assert database.execute(
        "SELECT count(*) AS n FROM lead_assignments"
    ).fetchone()["n"] == 0
    assert database.execute("SELECT count(*) AS n FROM process_leases").fetchone()[
        "n"
    ] == 0
    before = _snapshot(database)

    with pytest.raises(RelocationRefused) as deferred:
        _service(database).relocate(PROJECT, ISSUE, worktree_root=new_root)

    assert deferred.value.reason_code == "live_writer"
    assert deferred.value.reason_code in DEFERRED_REASON_CODES
    assert "pkt-live" in deferred.value.detail
    assert "worktree-relocate" in deferred.value.detail
    _assert_zero_writes_and_no_move(database, before, source, new_root)
    assert _claim_owner(database, lease_id) is None


def test_a_terminal_packet_in_the_lane_does_not_defer(
    database: Database, repo: Path, source: Path, new_root: Path
) -> None:
    """The mirror of the case above: a terminal packet is history and
    keeps the path it ran in (phase 3 never rewrites one), so it is not
    a live writer and the lane moves."""

    _register_lease(database, repo, source)
    _seed_packet(database, "pkt-done", str(source / "src"), "accepted")

    assert (
        _service(database).relocate(PROJECT, ISSUE, worktree_root=new_root).state
        == "relocated"
    )


# ---------------------------------------------------------------------------
# INFRA-385 correction packet 2: a non-absolute --worktree-root.
# ---------------------------------------------------------------------------


def test_relative_worktree_root_is_refused_with_zero_writes(
    tmp_path: Path,
    repo: Path,
    source: Path,
    state_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The Reviewer's R3: a relative ``--worktree-root`` used to pass
    every guard, commit the claim, create ``./<root>`` under the process
    cwd and only then fail ``git worktree move``, wedging the lane. It
    is refused before the service exists: zero writes, no directory, and
    the message names the absolute path to pass instead."""

    _write_config(tmp_path, repo)
    database = Database.open(state_dir / "state.db")
    try:
        _register_lease(database, repo, source)
        before = _snapshot(database)
    finally:
        database.close()
    relative = "Work/harness-worktrees"
    # The old code resolved the relative root against the PROCESS cwd
    # and created it there, so the cwd is what this case is about.
    monkeypatch.chdir(tmp_path)

    code, out, _err = _invoke(
        [
            "--repo-root",
            str(tmp_path),
            "--state-dir",
            str(state_dir),
            "worktree-relocate",
            "--project",
            PROJECT,
            "--issue",
            ISSUE,
            "--worktree-root",
            relative,
            "--json",
        ]
    )

    assert code == 2
    payload = json.loads(out)
    assert payload["kind"] == "refused"
    assert payload["reason_code"] == "worktree_root_invalid"
    assert str(Path.cwd() / relative) in payload["detail"]
    assert not (Path.cwd() / relative).exists()
    assert source.exists()
    database = Database.open(state_dir / "state.db")
    try:
        assert _snapshot(database) == before
    finally:
        database.close()


def test_a_tilde_worktree_root_is_expanded_not_refused(
    tmp_path: Path,
    repo: Path,
    source: Path,
    state_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """INFRA-385 critique #2, N5. A ``~``-prefixed ``--worktree-root``
    (quoted, or passed by a caller that never went through a shell) is
    not relative to the process cwd in any useful sense: the old code
    refused it and suggested ``<cwd>/~/...``, a path that can never
    exist. It is expanded, exactly as a configured root is."""

    _write_config(tmp_path, repo)
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    database = Database.open(state_dir / "state.db")
    try:
        lease_id = _register_lease(database, repo, source)
    finally:
        database.close()

    code, out, err = _invoke(
        [
            "--repo-root",
            str(tmp_path),
            "--state-dir",
            str(state_dir),
            "worktree-relocate",
            "--project",
            PROJECT,
            "--issue",
            ISSUE,
            "--worktree-root",
            "~/lanes",
            "--json",
        ]
    )

    assert code == 0, err
    payload = json.loads(out)
    assert payload["state"] == "relocated"
    assert payload["to"] == str(home / "lanes" / source.name)
    database = Database.open(state_dir / "state.db")
    try:
        assert _lease_row(database, lease_id)["path"] == str(
            home / "lanes" / source.name
        )
    finally:
        database.close()


# ---------------------------------------------------------------------------
# INFRA-385 x INFRA-386: an open relocation claim is "lane busy: defer" to
# the automatic reclaim, through the SAME cleanup_owner fence every other
# caller already honours -- never a second check of its own.
# ---------------------------------------------------------------------------


def _leases(database: Database) -> WorktreeLeases:
    return WorktreeLeases(database, EventStore(database), now=lambda: NOW)


def _custodian(database: Database, leases: WorktreeLeases) -> WorktreeCustodian:
    events = EventStore(database)
    owners = iter(f"cleanup-{n}" for n in range(1, 9))
    return WorktreeCustodian(
        leases,
        ProcessRegistry(database, events),
        WorktreeGit(),
        now=lambda: NOW,
        ids=lambda: next(owners),
        sleep=lambda _seconds: None,
    )


def test_an_open_relocation_claim_defers_the_automatic_reclaim(
    database: Database, repo: Path, source: Path, new_root: Path
) -> None:
    """INFRA-386's automatic reclaim must never remove a checkout an
    INFRA-385 relocation is in the middle of moving.

    The two features were built in parallel against the same main. The
    corrected INFRA-385 reserves the lane on the EXISTING ownership
    boundary -- ``worktree_leases.cleanup_owner`` with a
    ``relocate:<relocation id>`` owner, compare-and-set from NULL in the
    same transaction as the intent event and cleared only by phase 3 --
    so ``WorktreeCustodian.resolve_obligations``'s pre-existing
    ``cleanup_claimed`` obligation already sees it: the reclaim needs NO
    relocation-specific check of its own. A relocation interrupted
    between its intent and its committed move therefore defers and backs
    off, exactly as it does for any other claim holder, and the refusal
    names the run that clears it.
    """

    lease_id = _register_lease(database, repo, source)
    leases = _leases(database)
    assert leases.request_cleanup(PROJECT, ISSUE, reason="issue_completed") == (
        lease_id,
    )

    class Crash(RuntimeError):
        pass

    def crash_after_intent(phase: str) -> None:
        if phase == "intended":
            raise Crash(phase)

    with pytest.raises(Crash):
        _service(database, phase_hook=crash_after_intent).relocate(
            PROJECT, ISSUE, worktree_root=new_root
        )
    intent_id = _events(database, lease_id, INTENDED_EVENT)[0]["relocation_id"]
    owner = RELOCATION_OWNER_PREFIX + intent_id
    assert _lease_row(database, lease_id)["cleanup_owner"] == owner

    custodian = _custodian(database, leases)
    obligations = custodian.resolve_obligations(leases.get(lease_id))
    assert [item.reason for item in obligations] == [f"cleanup_claimed:{owner}"]
    # Zero-write refusal, naming a real clearing command.
    assert "worktree-relocate" in obligations[0].detail

    result = custodian.reclaim_requested(PROJECT, integration_branch="main")

    assert result["reclaimed"] == []
    assert result["archived"] == []
    assert [item["reason"] for item in result["deferred"]] == [
        f"cleanup_claimed:{owner}"
    ]
    row = _lease_row(database, lease_id)
    assert row["state"] == "active"
    assert row["path"] == str(source)
    assert row["cleanup_owner"] == owner
    assert row["cleanup_last_reason"] == f"cleanup_claimed:{owner}"
    # Nothing was removed and nothing was moved: the source is still the
    # repository's registered checkout for this branch.
    assert source.exists()
    assert not (new_root / source.name).exists()
    _prove_registered_checkout(
        WorktreeGit(), repo_path=repo, path=source, branch=BRANCH
    )


def test_a_completed_relocation_leaves_the_reclaim_pointed_at_the_new_path(
    database: Database, repo: Path, source: Path, new_root: Path
) -> None:
    """The other half of the same integration: once phase 3 commits, the
    relocation claim is gone, so it is no longer an obligation -- and
    every path the automatic reclaim works from (the lease's own ``path``
    and ``checkout_key``) names the MOVED checkout, so the reclaim's
    ownership proof still holds at the new location. The reclaim never
    derives a path from ``repo_path.parent``; it reads the durable row."""

    lease_id = _register_lease(database, repo, source)
    leases = _leases(database)
    assert leases.request_cleanup(PROJECT, ISSUE, reason="issue_completed") == (
        lease_id,
    )
    target = new_root / source.name

    assert (
        _service(database).relocate(PROJECT, ISSUE, worktree_root=new_root).state
        == "relocated"
    )
    row = _lease_row(database, lease_id)
    assert row["cleanup_owner"] is None
    assert row["path"] == str(target)
    assert row["checkout_key"] == os.path.realpath(target)

    custodian = _custodian(database, leases)
    lease = leases.get(lease_id)
    assert lease.path == str(target)
    assert custodian.resolve_obligations(lease) == ()

    # The next attempt after the request works entirely from the moved
    # path: it reads the relocated checkout's real git state (dirty, with
    # no recovery archive configured) and defers on THAT, never on a
    # stale source path and never on the relocation.
    result = custodian.reclaim_requested(
        PROJECT, now=NOW + timedelta(minutes=2), integration_branch="main"
    )
    assert result["reclaimed"] == []
    deferred = result["deferred"]
    assert [item["path"] for item in deferred] == [str(target)]
    assert not deferred[0]["reason"].startswith("cleanup_claimed")
    assert not deferred[0]["reason"].startswith("git_unavailable")
    assert target.exists()
