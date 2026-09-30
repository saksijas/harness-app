"""INFRA-605 slice A: ``tools rehearse plan`` through the real CLI.

Every test drives ``cli.main`` against a tmp state database (migrated
to 0143) and a tmp git checkout shaped like PR2's rehearsal: phase 1
restores the base and applies the Prisma-style migration directories
(an append-only set, with ``migration_lock.toml`` excluded), milestones
are pinned after phases 1, 5 and 10, and phase 12 is final.

Milestone rows are written the way a run records them: keyed from a
plan of the tree they were built on, with a succeeded ``rehearsal_runs``
row, distinct ids and real timestamps. The plan itself never writes.
"""

from __future__ import annotations

import hashlib
import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

from hermes_orchestrator.cli import main
from hermes_orchestrator.db import Database
from hermes_orchestrator.milestone_store import identity_digest
from hermes_orchestrator.refusals import REFUSALS
from hermes_orchestrator.rehearsal import applied_digest, canonical_applied

ISSUE = "ENG-605"
MANIFEST_NAME = "demo-rehearsal"
REPO = Path(__file__).resolve().parents[1]

APPLY = ["pnpm", "exec", "prisma", "migrate", "deploy"]
REGENERATE = ["pnpm", "run", "db:generate:types"]
PINNED = (1, 5, 10)
PHASES = 12


def _phase_name(number: int) -> str:
    return "restore-stage" if number == 1 else f"phase-{number:02d}"


def _manifest_text(*, tool_versions: str = "[]") -> str:
    lines = [
        "version: 1",
        f"name: {MANIFEST_NAME}",
        "store: {backend: postgres-template, namespace: jo_demo, "
        "connection_env: DATABASE_URL}",
        "base: {kind: dump, path: /nonexistent/base.dump, "
        "digest_file: base.dump.sha256}",
        "envelope:",
        "  tree: [package.json]",
        f"  tool_versions: {tool_versions}",
        '  chain_key_version: "harness-rehearsal v1"',
        "append_only:",
        "  db_migrations:",
        "    tree: prisma/migrations",
        "    exclude: [migration_lock.toml]",
        f"    apply: {{argv: {json.dumps(APPLY)}}}",
        f"    then: [{json.dumps(REGENERATE)}]",
        "budget: {max_total_gib: 60, min_free_gib: 40, keep_last: 4, "
        "full_run_estimate_seconds: 1560}",
        "phases:",
    ]
    for number in range(1, PHASES + 1):
        name = _phase_name(number)
        lines.append(f"  - name: {name}")
        if number == 1:
            lines.append("    argv: [sh, scripts/hydrate.sh]")
            lines.append(
                "    inputs: {tree: [scripts/hydrate.sh], append_only: [db_migrations]}"
            )
            lines.append("    cost: 900")
        else:
            lines.append(f"    argv: [pnpm, run, 'db:{name}']")
            lines.append(f"    inputs: {{tree: [scripts/{name}.ts]}}")
            lines.append("    cost: 40")
        if number in PINNED:
            lines.append("    milestone: true")
        if number == PHASES:
            lines.append("    final: true")
    return "\n".join(lines) + "\n"


def _git(checkout: Path, *argv: str) -> str:
    return subprocess.run(
        [
            "git",
            "-c",
            "user.name=Rehearsal Test",
            "-c",
            "user.email=rehearsal@example.invalid",
            "-C",
            str(checkout),
            *argv,
        ],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def _migration(checkout: Path, name: str, sql: str) -> None:
    folder = checkout / "prisma" / "migrations" / name
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "migration.sql").write_text(sql, encoding="utf-8")


@pytest.fixture
def checkout(tmp_path: Path) -> Path:
    root = tmp_path / "jo-loans-issue-ENG-605"
    (root / "scripts").mkdir(parents=True)
    (root / "package.json").write_text('{"name": "demo"}\n', encoding="utf-8")
    (root / "base.dump.sha256").write_text("ab" * 32 + "  base.dump\n")
    (root / "scripts" / "hydrate.sh").write_text("pg_restore base.dump\n")
    # phase-07's input is absent on purpose: recorded as missing, not refused.
    for number in range(2, PHASES + 1):
        if number != 7:
            name = _phase_name(number)
            (root / "scripts" / f"{name}.ts").write_text(f"// {name} v1\n")
    _migration(root, "20260901000000_init", "CREATE TABLE loans (id int);\n")
    _migration(root, "20260915000000_rates", "CREATE TABLE rates (id int);\n")
    (root / "prisma" / "migrations" / "migration_lock.toml").write_text(
        'provider = "postgresql"\n'
    )
    _git(root, "init", "-q", "-b", "main")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "base")
    return root


@pytest.fixture
def manifest(tmp_path: Path) -> Path:
    path = tmp_path / "rehearsals" / "demo.yaml"
    path.parent.mkdir()
    path.write_text(_manifest_text(), encoding="utf-8")
    return path


@pytest.fixture
def state(tmp_path: Path) -> Path:
    state_dir = tmp_path / "state"
    Database.open(state_dir / "state.db").close()
    return state_dir


def _state_fingerprint(state_dir: Path) -> dict[str, str]:
    """The database file and its WAL content. A ``mode=ro`` reader of a
    WAL database may create an EMPTY ``-wal`` and a ``-shm`` index; that
    is SQLite's reader bookkeeping, not a write, so an absent WAL and an
    empty one fingerprint alike and ``-shm`` is not compared."""

    def digest(path: Path) -> str:
        data = path.read_bytes() if path.exists() else b""
        return hashlib.sha256(data).hexdigest()

    return {
        "state.db": digest(state_dir / "state.db"),
        "state.db-wal": digest(state_dir / "state.db-wal"),
    }


def _cli(
    capsys: pytest.CaptureFixture[str],
    state_dir: Path,
    *argv: str,
    repo_root: Path | None = None,
) -> tuple[int, dict[str, Any]]:
    root = repo_root if repo_root is not None else state_dir.parent
    code = main(
        [
            "--repo-root",
            str(root),
            "--state-dir",
            str(state_dir),
            "tools",
            "rehearse",
            "plan",
            *argv,
            "--json",
        ]
    )
    out = capsys.readouterr().out.strip().splitlines()
    return code, json.loads(out[-1]) if out else {}


def _plan(
    capsys: pytest.CaptureFixture[str], state_dir: Path, manifest: Path, checkout: Path
) -> dict[str, Any]:
    code, payload = _cli(
        capsys,
        state_dir,
        ISSUE,
        "--manifest",
        str(manifest),
        "--checkout",
        str(checkout),
    )
    assert code == 0, payload
    return payload


def _applied_at(payload: dict[str, Any], phase_index: int) -> dict[str, Any]:
    names = [phase["name"] for phase in payload["chain"]["phases"]]
    return {
        name: tuple(tuple(entry) for entry in spec["entries"])
        for name, spec in payload["append_only"].items()
        if names.index(spec["owner"]) <= phase_index
    }


def _record(
    state_dir: Path,
    payload: dict[str, Any],
    *,
    phase_index: int,
    milestone_id: str,
    created_at: str,
    kind: str = "milestone",
    state: str = "ready",
    applied: dict[str, Any] | None = None,
) -> None:
    """Write the run and milestone rows a ``rehearse run`` of the tree
    ``payload`` was planned on would leave after ``phase_index``."""

    applied = _applied_at(payload, phase_index) if applied is None else applied
    phase = payload["chain"]["phases"][phase_index]
    run_id = f"run-{milestone_id}"
    database = Database.open(state_dir / "state.db")
    try:
        with database.transaction() as connection:
            connection.execute(
                "INSERT INTO rehearsal_runs(run_id, manifest_name, "
                "manifest_digest, project_key, issue_id, checkout, head_sha, "
                "mode, state, verdict, wall_seconds, estimated_full_seconds, "
                "started_at, finished_at) VALUES (?, ?, ?, 'demo', ?, ?, ?, "
                "'refresh', 'succeeded', 'pass', 812.5, 1560, ?, ?)",
                (
                    run_id,
                    MANIFEST_NAME,
                    payload["manifest"]["digest"],
                    "ENG-600",
                    payload["checkout"],
                    payload["head_sha"],
                    created_at.replace("T1", "T0", 1),
                    created_at,
                ),
            )
            connection.execute(
                "INSERT INTO rehearsal_milestones(milestone_id, manifest_name, "
                "kind, phase_index, phase_name, chain_key, applied_json, "
                "applied_digest, base_digest, head_sha, run_id, backend_ref, "
                "size_bytes, state, created_at, updated_at) VALUES (?, ?, ?, "
                "?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    milestone_id,
                    MANIFEST_NAME,
                    kind,
                    phase_index,
                    phase["name"],
                    phase["key"],
                    canonical_applied(applied),
                    applied_digest(applied),
                    payload["chain"]["base_digest"],
                    payload["head_sha"],
                    run_id,
                    # C's backend_ref(): ``<ns>_milestone_<NN 0-based>_<identity>``.
                    f"jo_demo_milestone_{phase_index:02d}_"
                    + identity_digest(
                        phase_index=phase_index,
                        key=phase["key"],
                        applied=applied,
                        base_digest=payload["chain"]["base_digest"],
                    ),
                    7_300_000_000,
                    state,
                    created_at,
                    created_at,
                ),
            )
    finally:
        database.close()


def _record_pinned(state_dir: Path, payload: dict[str, Any]) -> None:
    for number, stamp in zip(
        PINNED,
        ("2026-09-29T14:03:11Z", "2026-09-29T14:09:47Z", "2026-09-29T14:16:02Z"),
        strict=True,
    ):
        _record(
            state_dir,
            payload,
            phase_index=number - 1,
            milestone_id=f"ms-{number:02d}-{payload['head_sha'][:8]}",
            created_at=stamp,
        )


def _change_phase_10(checkout: Path) -> None:
    (checkout / "scripts" / "phase-10.ts").write_text("// phase-10 v2\n")
    _git(checkout, "commit", "-qam", "change phase 10")


# -- schema -------------------------------------------------------------------


def test_migration_0143_creates_the_rehearsal_ledger(tmp_path: Path) -> None:
    database = Database.open(tmp_path / "state.db")
    try:
        assert database.schema_version() >= 143
        tables = {
            row[0]
            for row in database.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            )
        }
    finally:
        database.close()
    assert {"rehearsal_runs", "rehearsal_milestones"} <= tables


# -- normal success -----------------------------------------------------------


def test_a_tree_with_no_milestone_plans_a_full_run_from_the_base(
    capsys, state: Path, manifest: Path, checkout: Path
) -> None:
    before = _state_fingerprint(state)
    payload = _plan(capsys, state, manifest, checkout)

    assert payload["verdict"] == "full"
    assert payload["resume_from"] is None
    assert payload["head_sha"] == _git(checkout, "rev-parse", "HEAD")
    assert payload["manifest"]["name"] == MANIFEST_NAME
    run = payload["phases_to_run"]
    assert [phase["index"] for phase in run] == list(range(PHASES))
    # Pinned phases save; phase 12 is final and never saves.
    assert [phase["index"] + 1 for phase in run if phase["save_milestone"]] == [
        1,
        5,
        10,
    ]
    assert payload["estimated_seconds"] == payload["full_cost_seconds"] == 900 + 11 * 40
    assert payload["full_run_estimate_seconds"] == 1560
    # The lock file is excluded from the append-only set; entries are ordered.
    entries = payload["append_only"]["db_migrations"]
    assert entries["owner"] == "restore-stage"
    assert [entry[0] for entry in entries["entries"]] == [
        "20260901000000_init",
        "20260915000000_rates",
    ]
    # A missing phase input is recorded, not refused.
    missing = {p["name"]: p["missing_inputs"] for p in payload["chain"]["phases"]}
    assert missing["phase-07"] == ["scripts/phase-07.ts"]
    assert missing["phase-08"] == []
    assert len({p["key"] for p in payload["chain"]["phases"]}) == PHASES
    assert _state_fingerprint(state) == before


def test_a_matching_green_is_green_current(
    capsys, state: Path, manifest: Path, checkout: Path
) -> None:
    payload = _plan(capsys, state, manifest, checkout)
    _record_pinned(state, payload)
    _record(
        state,
        payload,
        phase_index=PHASES - 1,
        milestone_id=f"green-{payload['head_sha'][:8]}",
        created_at="2026-09-29T14:21:40Z",
        kind="green",
    )

    again = _plan(capsys, state, manifest, checkout)

    assert again["verdict"] == "green_current"
    assert again["resume_from"]["kind"] == "green"
    assert again["resume_from"]["head_sha"] == payload["head_sha"]
    assert again["phases_to_run"] == []
    assert again["estimated_seconds"] == 0
    assert again["milestones_considered"] == 4


def test_human_output_names_the_resume_point(
    capsys, state: Path, manifest: Path, checkout: Path
) -> None:
    payload = _plan(capsys, state, manifest, checkout)
    _record_pinned(state, payload)
    _change_phase_10(checkout)

    code = main(
        [
            "--repo-root",
            str(state.parent),
            "--state-dir",
            str(state),
            "tools",
            "rehearse",
            "plan",
            ISSUE,
            "--manifest",
            str(manifest),
            "--checkout",
            str(checkout),
        ]
    )

    out = capsys.readouterr().out
    assert code == 0
    assert "resume: from phase 5 (phase-05)" in out
    assert "run 7 phases: phase-06" in out


# -- replay -------------------------------------------------------------------


def test_replaying_the_plan_is_a_no_op(
    capsys, state: Path, manifest: Path, checkout: Path
) -> None:
    baseline = _plan(capsys, state, manifest, checkout)
    _record_pinned(state, baseline)
    _change_phase_10(checkout)
    before = _state_fingerprint(state)

    first = _plan(capsys, state, manifest, checkout)
    second = _plan(capsys, state, manifest, checkout)

    assert first == second
    assert _state_fingerprint(state) == before
    assert first["verdict"] == "resume"


# -- stale or mismatched keys --------------------------------------------------


def test_a_phase_10_change_resumes_from_the_phase_5_milestone(
    capsys, state: Path, manifest: Path, checkout: Path
) -> None:
    baseline = _plan(capsys, state, manifest, checkout)
    _record_pinned(state, baseline)
    _change_phase_10(checkout)

    payload = _plan(capsys, state, manifest, checkout)

    assert payload["verdict"] == "resume"
    assert payload["resume_from"]["phase_index"] == 4
    assert payload["resume_from"]["milestone_id"].startswith("ms-05-")
    assert payload["tails"] == {"db_migrations": []}
    assert payload["tail_commands"] == []
    assert [phase["index"] + 1 for phase in payload["phases_to_run"]] == list(
        range(6, PHASES + 1)
    )
    assert payload["estimated_seconds"] == 7 * 40
    # Keys before the change are unchanged; phase 10 onwards differ.
    old = [phase["key"] for phase in baseline["chain"]["phases"]]
    new = [phase["key"] for phase in payload["chain"]["phases"]]
    assert old[:9] == new[:9]
    assert all(a != b for a, b in zip(old[9:], new[9:], strict=True))


def test_an_added_migration_plus_phase_10_change_resumes_before_phase_10(
    capsys, state: Path, manifest: Path, checkout: Path
) -> None:
    """The 1ALL-3736 acceptance: a branch that adds a schema migration and
    changes a phase-10 part resumes from a milestone before phase 10 and
    applies only the new migration, instead of rebuilding from the base."""

    baseline = _plan(capsys, state, manifest, checkout)
    _record_pinned(state, baseline)
    _migration(checkout, "20260928000000_offers", "ALTER TABLE loans ADD x int;\n")
    _change_phase_10(checkout)

    payload = _plan(capsys, state, manifest, checkout)

    assert payload["verdict"] == "resume"
    assert payload["resume_from"]["phase_index"] == 4
    assert payload["tails"] == {"db_migrations": ["20260928000000_offers"]}
    assert payload["tail_commands"] == [APPLY, REGENERATE]
    assert payload["phases_to_run"][0]["index"] == 5


def test_an_added_migration_alone_resumes_from_the_last_milestone(
    capsys, state: Path, manifest: Path, checkout: Path
) -> None:
    baseline = _plan(capsys, state, manifest, checkout)
    _record_pinned(state, baseline)
    _migration(checkout, "20260928000000_offers", "ALTER TABLE loans ADD x int;\n")

    payload = _plan(capsys, state, manifest, checkout)

    assert payload["resume_from"]["phase_index"] == 9
    assert payload["tails"] == {"db_migrations": ["20260928000000_offers"]}
    assert [phase["name"] for phase in payload["phases_to_run"]] == [
        "phase-11",
        "phase-12",
    ]


def test_a_rewritten_migration_in_the_prefix_resumes_from_the_base(
    capsys, state: Path, manifest: Path, checkout: Path
) -> None:
    baseline = _plan(capsys, state, manifest, checkout)
    _record_pinned(state, baseline)
    _migration(checkout, "20260901000000_init", "CREATE TABLE loans (id bigint);\n")

    payload = _plan(capsys, state, manifest, checkout)

    assert payload["verdict"] == "full"
    assert payload["resume_from"] is None
    assert payload["phases_to_run"][0]["name"] == "restore-stage"


def test_an_envelope_change_invalidates_every_milestone(
    capsys, state: Path, manifest: Path, checkout: Path
) -> None:
    baseline = _plan(capsys, state, manifest, checkout)
    _record_pinned(state, baseline)
    (checkout / "package.json").write_text('{"name": "demo", "v": 2}\n')

    assert _plan(capsys, state, manifest, checkout)["verdict"] == "full"


def test_non_ready_rows_are_skipped_and_the_longest_prefix_wins(
    capsys, state: Path, manifest: Path, checkout: Path
) -> None:
    baseline = _plan(capsys, state, manifest, checkout)
    # Phase 10: a matching key, but not ready (a save in progress / stale).
    _record(
        state,
        baseline,
        phase_index=9,
        milestone_id="ms-10-tmp",
        created_at="2026-09-29T15:02:13Z",
        state="tmp",
    )
    # Phase 5: the same key twice, built on a one- and a two-entry prefix.
    full_prefix = _applied_at(baseline, 4)
    short_prefix = {"db_migrations": full_prefix["db_migrations"][:1]}
    _record(
        state,
        baseline,
        phase_index=4,
        milestone_id="ms-05-short",
        created_at="2026-09-28T09:41:55Z",
        applied=short_prefix,
    )
    _record(
        state,
        baseline,
        phase_index=4,
        milestone_id="ms-05-long",
        created_at="2026-09-29T11:12:30Z",
        applied=full_prefix,
    )
    # A phase-1 milestone recorded on a different migration history.
    _record(
        state,
        baseline,
        phase_index=0,
        milestone_id="ms-01-other-history",
        created_at="2026-09-27T08:00:04Z",
        applied={"db_migrations": (("20260801000000_legacy", "cd" * 32),)},
    )
    _migration(checkout, "20260928000000_offers", "ALTER TABLE loans ADD x int;\n")

    payload = _plan(capsys, state, manifest, checkout)

    assert payload["resume_from"]["milestone_id"] == "ms-05-long"
    assert payload["tails"] == {"db_migrations": ["20260928000000_offers"]}
    assert payload["milestones_considered"] == 3


def test_a_running_run_is_reported(
    capsys, state: Path, manifest: Path, checkout: Path
) -> None:
    baseline = _plan(capsys, state, manifest, checkout)
    database = Database.open(state / "state.db")
    try:
        with database.transaction() as connection:
            connection.execute(
                "INSERT INTO rehearsal_runs(run_id, manifest_name, "
                "manifest_digest, issue_id, checkout, head_sha, mode, state, "
                "started_at) VALUES ('run-lane-7f3a', ?, ?, 'ENG-611', ?, ?, "
                "'lane', 'running', '2026-09-29T16:44:08Z')",
                (
                    MANIFEST_NAME,
                    baseline["manifest"]["digest"],
                    baseline["checkout"],
                    baseline["head_sha"],
                ),
            )
    finally:
        database.close()

    payload = _plan(capsys, state, manifest, checkout)

    assert [run["run_id"] for run in payload["active_runs"]] == ["run-lane-7f3a"]


# -- project resolution -------------------------------------------------------


def test_the_project_manifest_and_issue_worktree_are_used_by_default(
    capsys, tmp_path: Path, state: Path, manifest: Path, checkout: Path
) -> None:
    config_root = tmp_path / "harness"
    (config_root / "config").mkdir(parents=True)
    (config_root / "config" / "rehearsals").mkdir()
    (config_root / "config" / "rehearsals" / "demo.yaml").write_text(
        manifest.read_text()
    )
    (config_root / "config" / "policies.yaml").write_text("mode: observe\n")
    (config_root / "config" / "projects.yaml").write_text(
        "projects:\n"
        "  demo:\n"
        "    linear_team: ENG\n"
        f"    repo_path: {tmp_path / 'jo-loans'}\n"
        "    integration_branch: main\n"
        "    github_repo: owner/demo\n"
        "    rehearsal:\n"
        "      manifest: config/rehearsals/demo.yaml\n",
        encoding="utf-8",
    )

    code, payload = _cli(capsys, state, ISSUE, repo_root=config_root)

    assert code == 0, payload
    assert payload["project_key"] == "demo"
    assert payload["checkout"] == str(checkout.resolve())
    assert payload["manifest"]["path"] == str(
        (config_root / "config" / "rehearsals" / "demo.yaml").resolve()
    )
    assert payload["verdict"] == "full"


def test_the_shipped_harness_manifest_keys_this_repository(
    capsys, state: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The harness's own manifest loads and keys its migrations as an
    append-only set; its live-copy base is keyed by the store's current
    capture (``uncaptured`` in an empty store), so planning never opens the
    live state database. HOME is a tmp dir: the real store is never read."""

    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    code, payload = _cli(
        capsys,
        state,
        "INFRA-605",
        "--manifest",
        str(REPO / "config" / "rehearsals" / "hermes-orchestrator.yaml"),
        "--checkout",
        str(REPO),
    )

    assert code == 0, payload
    assert payload["manifest"]["name"] == "harness-state-rehearsal"
    assert payload["chain"]["base_digest"] == "live-copy:uncaptured"
    names = [
        entry[0] for entry in payload["append_only"]["state_migrations"]["entries"]
    ]
    assert "0143_rehearsal_milestones.sql" in names
    assert names == sorted(names)
    assert all(phase["missing_inputs"] == [] for phase in payload["chain"]["phases"])


# -- refusals -----------------------------------------------------------------


def _refused(
    capsys, state: Path, code_expected: str, *argv: str, repo_root: Path | None = None
) -> dict[str, Any]:
    before = _state_fingerprint(state)
    code, payload = _cli(capsys, state, ISSUE, *argv, repo_root=repo_root)
    assert code == 1
    assert payload["refused"] == code_expected
    assert payload["refusal"]["code"] == code_expected
    assert payload["refusal"]["clear"] == REFUSALS[code_expected].clear.format(
        issue=ISSUE
    )
    assert _state_fingerprint(state) == before
    return payload


def test_a_missing_manifest_file_refuses(
    capsys, tmp_path: Path, state: Path, checkout: Path
) -> None:
    payload = _refused(
        capsys,
        state,
        "rehearsal_manifest_missing",
        "--manifest",
        str(tmp_path / "absent.yaml"),
        "--checkout",
        str(checkout),
    )
    assert str(tmp_path / "absent.yaml") in payload["detail"]


def test_a_project_without_a_rehearsal_refuses_manifest_missing(
    capsys, configured_repo: tuple[Path, Path], state: Path, checkout: Path
) -> None:
    repo_root, _ = configured_repo
    payload = _refused(
        capsys,
        state,
        "rehearsal_manifest_missing",
        "--checkout",
        str(checkout),
        repo_root=repo_root,
    )
    assert "project demo" in payload["detail"]


@pytest.mark.parametrize(
    "text",
    [
        _manifest_text().replace("append_only: [db_migrations]", "append_only: []"),
        _manifest_text().replace(
            "    final: true", "    final: true\n    milestone: true"
        ),
        "phases: [unclosed\n",
    ],
    ids=["unowned-append-only-set", "final-and-pinned", "bad-yaml"],
)
def test_an_invalid_manifest_refuses(
    capsys, tmp_path: Path, state: Path, checkout: Path, text: str
) -> None:
    path = tmp_path / "invalid.yaml"
    path.write_text(text)
    _refused(
        capsys,
        state,
        "rehearsal_manifest_invalid",
        "--manifest",
        str(path),
        "--checkout",
        str(checkout),
    )


def test_a_missing_checkout_refuses(
    capsys, tmp_path: Path, state: Path, manifest: Path
) -> None:
    _refused(
        capsys,
        state,
        "rehearsal_checkout_missing",
        "--manifest",
        str(manifest),
        "--checkout",
        str(tmp_path / "no-such-worktree"),
    )


def test_a_missing_base_digest_refuses_input_unavailable(
    capsys, state: Path, manifest: Path, checkout: Path
) -> None:
    (checkout / "base.dump.sha256").unlink()
    payload = _refused(
        capsys,
        state,
        "rehearsal_input_unavailable",
        "--manifest",
        str(manifest),
        "--checkout",
        str(checkout),
    )
    assert "base.dump.sha256" in payload["detail"]


def test_a_missing_append_only_directory_refuses_input_unavailable(
    capsys, state: Path, manifest: Path, checkout: Path
) -> None:
    _git(checkout, "rm", "-rq", "prisma")
    payload = _refused(
        capsys,
        state,
        "rehearsal_input_unavailable",
        "--manifest",
        str(manifest),
        "--checkout",
        str(checkout),
    )
    assert "db_migrations" in payload["detail"]


def test_an_unrunnable_envelope_tool_refuses_input_unavailable(
    capsys, tmp_path: Path, state: Path, checkout: Path
) -> None:
    path = tmp_path / "tools.yaml"
    path.write_text(_manifest_text(tool_versions="[hermes-no-such-tool-605]"))
    _refused(
        capsys,
        state,
        "rehearsal_input_unavailable",
        "--manifest",
        str(path),
        "--checkout",
        str(checkout),
    )


def test_an_envelope_tool_version_is_part_of_the_key(
    capsys, tmp_path: Path, state: Path, manifest: Path, checkout: Path
) -> None:
    path = tmp_path / "git-tool.yaml"
    path.write_text(_manifest_text(tool_versions="[git]"))
    without = _plan(capsys, state, manifest, checkout)
    with_git = _plan(capsys, state, path, checkout)
    assert without["chain"]["envelope_key"] != with_git["chain"]["envelope_key"]


def test_a_gitignored_file_under_a_directory_input_never_moves_the_key(
    tmp_path: Path,
) -> None:
    """PR2's generated Prisma client sits, gitignored, inside the
    ``packages/database/src`` input: only files git lists are hashed."""

    from hermes_orchestrator.rehearsal import input_digest, listed_files

    root = tmp_path / "repo"
    (root / "src").mkdir(parents=True)
    (root / "src" / "schema.ts").write_text("export {}\n")
    (root / ".gitignore").write_text("src/generated/\n")
    _git(root, "init", "-q", "-b", "main")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "base")

    def digest() -> str:
        return input_digest(root, ["src"], listed=listed_files(root)).digest

    before = digest()
    (root / "src" / "generated").mkdir()
    (root / "src" / "generated" / "client.js").write_text("// generated\n")
    assert digest() == before
    # An untracked file git does not ignore is a real input change.
    (root / "src" / "new.ts").write_text("export {}\n")
    assert digest() != before
    # Outside git (the archive prune keys against) every file counts.
    assert listed_files(tmp_path) is None


def test_set_tail_extends_a_prefix_and_honours_companions() -> None:
    """INFRA-605 correction: a companion edit (schema.prisma) matches only
    when a new entry arrives with it; retention judges the same way."""

    from hermes_orchestrator.milestone_store import is_prefix
    from hermes_orchestrator.rehearsal import COMPANIONS_ENTRY, set_tail

    one, two = ("001_init", "a" * 64), ("002_rates", "b" * 64)
    old_schema, new_schema = (COMPANIONS_ENTRY, "c" * 64), (COMPANIONS_ENTRY, "d" * 64)

    # Unchanged, and a new entry with its schema edit: the tail.
    assert set_tail((one, old_schema), (one, old_schema)) == ()
    assert set_tail((one, old_schema), (one, two, new_schema)) == (two,)
    assert set_tail((one, old_schema), (one, two, old_schema)) == (two,)
    # A schema edit with no new entry, or a rewritten prefix: no match.
    assert set_tail((one, old_schema), (one, new_schema)) is None
    assert set_tail((one, two, old_schema), (one, old_schema)) is None
    assert set_tail((one,), (one, old_schema)) is None
    # A set without companions is the plain prefix rule.
    assert set_tail((one,), (one, two)) == (two,)
    assert set_tail((two,), (one, two)) is None
    assert is_prefix((one, old_schema), (one, two, new_schema))
    assert not is_prefix((one, old_schema), (one, new_schema))
