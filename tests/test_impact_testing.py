"""Impact-driven test selection and SHA-bound evidence reuse (INFRA-315).

Mirrors ``tests/test_verifier.py``: real temp git repositories so tree
hashes are genuine, and a fake, injected pytest/gate ``run`` callable
for the fast unit tests. The acceptance measurements that must not be
faked -- "a genuinely green full seed produces a valid, genuinely
reduced selection" and the end-to-end ordinary-change measurement --
run REAL ``pytest-testmon`` over a small real fixture project (see
``real_project`` / ``RealPytestRunner`` below), never a hand-written
sentinel baseline.
"""

from __future__ import annotations

import dataclasses
import json
import os
import sqlite3
import subprocess
import sys
import threading
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from hermes_orchestrator import impact_testing as it
from hermes_orchestrator.command_permits import CommandPermits, PermitTimeout
from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventStore
from hermes_orchestrator.verifier import Verifier

NOW = datetime(2026, 9, 12, 12, tzinfo=UTC)

GIT_ENV = {
    "GIT_AUTHOR_NAME": "t",
    "GIT_AUTHOR_EMAIL": "t@example.invalid",
    "GIT_COMMITTER_NAME": "t",
    "GIT_COMMITTER_EMAIL": "t@example.invalid",
    "PATH": "/usr/bin:/bin:/opt/homebrew/bin:/usr/local/bin",
}


# --------------------------------------------------------------------
# fixtures: a real temp git repo, a fake subprocess runner, real
# Verifier/CommandPermits over a temp state dir.
# --------------------------------------------------------------------


def git(checkout: Path, *args: str) -> None:
    subprocess.run(
        ("git", "-C", str(checkout), *args),
        check=True,
        capture_output=True,
        env={**GIT_ENV, "HOME": str(checkout)},
    )


def git_out(checkout: Path, *args: str) -> str:
    completed = subprocess.run(
        ("git", "-C", str(checkout), *args),
        check=True,
        capture_output=True,
        text=True,
        env={**GIT_ENV, "HOME": str(checkout)},
    )
    return completed.stdout.strip()


def build_repo(root: Path) -> Path:
    """A tiny real git repo shaped enough to compute every identity
    field: a tracked pyproject.toml, one migration, one config yaml,
    one prompt, one test file, and an UNTRACKED uv.lock (mirroring
    test_verifier.py's isolation of dependency staleness from tree
    staleness; uv.lock is bound by ``dependency_hash`` either way, so
    it is never "unbound untracked input")."""

    repo = root / "repo"
    repo.mkdir()
    (repo / "pyproject.toml").write_text("[project]\nname = 'demo'\n")
    (repo / "README.md").write_text("hello\n")
    (repo / "uv.lock").write_text("version = 1\n")

    migrations = repo / "src" / "hermes_orchestrator" / "migrations"
    migrations.mkdir(parents=True)
    (migrations / "0001_init.sql").write_text("CREATE TABLE t(id INTEGER);\n")
    (repo / "src" / "hermes_orchestrator" / "lane_intent.py").write_text(
        "def lane():\n    return 1\n"
    )

    config_dir = repo / "config"
    config_dir.mkdir()
    (config_dir / "policies.yaml").write_text("throughput: {}\n")

    prompts_dir = repo / "prompts"
    prompts_dir.mkdir()
    (prompts_dir / "claude-lead.md").write_text("# lead\n")

    tests_dir = repo / "tests"
    tests_dir.mkdir()
    (tests_dir / "test_sample.py").write_text("def test_sample():\n    assert True\n")

    git(repo, "init", "-q")
    git(
        repo,
        "add",
        "pyproject.toml",
        "README.md",
        "src",
        "config",
        "prompts",
        "tests",
    )
    git(repo, "commit", "-qm", "init")
    return repo


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    return build_repo(tmp_path)


@pytest.fixture
def database(tmp_path: Path) -> Iterator[Database]:
    value = Database.open(tmp_path / "state.db")
    try:
        yield value
    finally:
        value.close()


#: Shared by ``write_coverage`` and ``touch_test_execution`` so a
#: ``.testmondata`` either one touches always has the full real-ish
#: shape ``read_coverage_facts`` (including its C01 provenance-digest
#: join) reads: real testmon's own ``id``s never get reused once a
#: row for a test name is deleted and reinserted (a genuine rerun does
#: exactly that -- verified empirically against real pytest-testmon),
#: so both helpers use ``AUTOINCREMENT`` to reproduce that guarantee.
_COVERAGE_SCHEMA_SQL = (
    "CREATE TABLE IF NOT EXISTS metadata"
    "(dataid TEXT PRIMARY KEY, data TEXT);"
    "CREATE TABLE IF NOT EXISTS environment"
    "(id INTEGER PRIMARY KEY, environment_name TEXT, "
    "system_packages TEXT, python_version TEXT);"
    "CREATE TABLE IF NOT EXISTS test_execution"
    "(id INTEGER PRIMARY KEY AUTOINCREMENT, test_name TEXT, duration REAL);"
    "CREATE TABLE IF NOT EXISTS file_fp"
    "(id INTEGER PRIMARY KEY AUTOINCREMENT, filename TEXT, "
    "method_checksums BLOB, fsha TEXT);"
    "CREATE TABLE IF NOT EXISTS test_execution_file_fp"
    "(test_execution_id INTEGER, fingerprint_id INTEGER);"
)


def write_coverage(
    repo: Path, executions: int = 8, packages: str = "demo 1.0"
) -> None:
    """A plausible testmon coverage database: the fake runner never
    invokes real pytest-testmon, so the side effect a real
    ``--testmon-noselect`` seeding run has (a populated
    ``.testmondata``) is written here instead. ``read_coverage_facts``
    reads exactly these tables. Every call fully replaces the recorded
    rows (a genuine reseed), each with its own fresh, never-reused
    fingerprint -- the same "provenance identity" a real, once-only
    authoritative run has."""

    connection = sqlite3.connect(repo / it.TESTMON_DATA_FILENAME)
    try:
        connection.executescript(_COVERAGE_SCHEMA_SQL)
        connection.execute("DELETE FROM environment")
        connection.execute("DELETE FROM test_execution")
        connection.execute("DELETE FROM file_fp")
        connection.execute("DELETE FROM test_execution_file_fp")
        connection.execute(
            "INSERT INTO environment(id, environment_name, system_packages, "
            "python_version) VALUES (1, 'default', ?, '3.13.12')",
            (packages,),
        )
        # Node ids as testmon records them: "<test file>::<test>",
        # relative to the repo root.
        files = [
            path.relative_to(repo).as_posix()
            for path in sorted((repo / "tests").rglob("test_*.py"))
        ] or ["tests/test_sample.py"]
        test_ids = [
            connection.execute(
                "INSERT INTO test_execution(test_name, duration) VALUES (?, ?)",
                (f"{files[index % len(files)]}::test_{index}", 0.001),
            ).lastrowid
            for index in range(executions)
        ]
        fingerprint_ids = [
            connection.execute(
                "INSERT INTO file_fp(filename, method_checksums, fsha) "
                "VALUES (?, ?, ?)",
                (
                    f"file_{index}.py",
                    f"checksums-{index}".encode(),
                    f"fsha-{index}",
                ),
            ).lastrowid
            for index in range(executions)
        ]
        connection.executemany(
            "INSERT INTO test_execution_file_fp(test_execution_id, "
            "fingerprint_id) VALUES (?, ?)",
            list(zip(test_ids, fingerprint_ids, strict=True)),
        )
        connection.commit()
    finally:
        connection.close()


def touch_test_execution(
    repo: Path, nodes: list[str], packages: str = "demo 1.0"
) -> None:
    """Simulate the one real side effect a genuinely complete
    ``--testmon-noselect`` run has on rows it actually (re)executes:
    every name in ``nodes`` gets a freshly written (never-reused id)
    execution row with a real duration and its own fingerprint, mirror
    ing testmon's own delete-then-reinsert. Unlike ``write_coverage``,
    rows for OTHER names are left untouched -- so a caller that omits
    some names can simulate a run that never actually re-executed
    them (INFRA-315 third review round, C02's ``FakeRunner`` default)."""

    connection = sqlite3.connect(repo / it.TESTMON_DATA_FILENAME)
    try:
        connection.executescript(_COVERAGE_SCHEMA_SQL)
        if connection.execute("SELECT COUNT(*) FROM environment").fetchone()[0] == 0:
            connection.execute(
                "INSERT INTO environment(id, environment_name, system_packages, "
                "python_version) VALUES (1, 'default', ?, '3.13.12')",
                (packages,),
            )
        for index, node in enumerate(nodes):
            connection.execute(
                "DELETE FROM test_execution_file_fp WHERE test_execution_id IN "
                "(SELECT id FROM test_execution WHERE test_name = ?)",
                (node,),
            )
            connection.execute(
                "DELETE FROM test_execution WHERE test_name = ?", (node,)
            )
            test_id = connection.execute(
                "INSERT INTO test_execution(test_name, duration) VALUES (?, ?)",
                (node, 0.001 + index * 0.0001),
            ).lastrowid
            fingerprint_id = connection.execute(
                "INSERT INTO file_fp(filename, method_checksums, fsha) "
                "VALUES (?, ?, ?)",
                (node.split("::", 1)[0], f"checksums-{node}".encode(), f"fsha-{node}"),
            ).lastrowid
            connection.execute(
                "INSERT INTO test_execution_file_fp(test_execution_id, "
                "fingerprint_id) VALUES (?, ?)",
                (test_id, fingerprint_id),
            )
        connection.commit()
    finally:
        connection.close()


class FakeRunner:
    """Records every invocation and returns scripted (or a default
    passing) ``CompletedProcess``, exactly the kind of test double
    ``tests/test_verifier.py`` injects as ``Verifier``'s ``run``. A
    scripted entry may carry a side effect, standing in for what the
    real subprocess would write while it runs."""

    def __init__(self, repo: Path | None = None) -> None:
        self.calls: list[list[str]] = []
        self.collect_calls: list[list[str]] = []
        self.env_at_call: list[str | None] = []
        self._script: list[tuple[int, str, Any]] = []
        self._repo = repo
        #: node ids the canned collection probe reports; ``None`` means
        #: "derive them from the test files on disk".
        self.collected: list[str] | None = None
        #: node ids the EFFECTIVE (configured) probe reports, when it
        #: should differ from the non-narrowed reference.
        self.effective_collected: list[str] | None = None
        #: When true (the default), an unscripted, exit-0 authoritative
        #: full-gate call writes coverage marking every REFERENCE node
        #: as freshly (re)executed -- the ordinary "a full run really
        #: happened" case almost every test wants for free, mirroring
        #: what a real ``--testmon-noselect`` run does. A test proving
        #: C02's narrowed-execution refusal sets this ``False`` and
        #: drives ``touch_test_execution`` itself instead.
        self.auto_coverage: bool = True

    def push(self, returncode: int, output: str, side_effect: Any = None) -> None:
        self._script.append((returncode, output, side_effect))

    def _reference_nodes(self) -> list[str]:
        if self.collected is not None:
            return list(self.collected)
        root = self._repo
        assert root is not None
        return [
            f"{path.relative_to(root).as_posix()}::test_x"
            for path in sorted((root / "tests").rglob("test_*.py"))
        ]

    def _collection_output(self, argv: list[str]) -> str:
        narrowed = "-o" not in argv
        if narrowed and self.effective_collected is not None:
            nodes = list(self.effective_collected)
        else:
            nodes = self._reference_nodes()
        return "\n".join([*nodes, "", f"{len(nodes)} tests collected in 0.01s", ""])

    def __call__(
        self, argv: list[str], **kwargs: object
    ) -> subprocess.CompletedProcess[str]:
        if "--collect-only" in argv:
            self.collect_calls.append(list(argv))
            return subprocess.CompletedProcess(
                argv, 0, stdout=self._collection_output(argv), stderr=""
            )
        self.calls.append(list(argv))
        environment = kwargs.get("env") or os.environ
        self.env_at_call.append(environment.get("PYTEST_ADDOPTS"))  # type: ignore[union-attr]
        if self._script:
            returncode, output, side_effect = self._script.pop(0)
        else:
            returncode, output, side_effect = 0, "1 passed", None
        if side_effect is not None:
            side_effect()
        elif (
            self.auto_coverage
            and returncode == 0
            and self._repo is not None
            and argv == ["uv", "run", "pytest", "-q"]
        ):
            touch_test_execution(self._repo, self._reference_nodes())
        return subprocess.CompletedProcess(argv, returncode, stdout=output, stderr="")


@pytest.fixture
def fake_run(repo: Path) -> FakeRunner:
    return FakeRunner(repo)


@pytest.fixture
def verifier(database: Database, tmp_path: Path, fake_run: FakeRunner) -> Verifier:
    return Verifier(
        database,
        events=EventStore(database),
        state_dir=tmp_path / "state",
        run=fake_run,
        now=lambda: NOW,
    )


@pytest.fixture
def permits(tmp_path: Path) -> CommandPermits:
    return CommandPermits(tmp_path / "permits")


@pytest.fixture
def runner(
    repo: Path,
    verifier: Verifier,
    database: Database,
    permits: CommandPermits,
    fake_run: FakeRunner,
) -> it.ImpactRunner:
    return it.ImpactRunner(
        repo,
        verifier=verifier,
        database=database,
        permits=permits,
        session_id="test-session",
        run=fake_run,
        now=lambda: NOW,
    )


def _seed(
    runner: it.ImpactRunner, fake_run: FakeRunner, *, passed: int = 3
) -> it.SeedOutcome:
    def _write_coverage() -> None:
        write_coverage(runner.repo_root, executions=passed)
        # `write_coverage`'s `executions` count is an independent knob
        # (many callers use it to test count-based checks), decoupled
        # from how many real test files this repo actually has -- but
        # C02's execution-completeness proof requires every node the
        # REFERENCE collection probe found to look freshly executed.
        # Touch those too so `_seed` stays green regardless of how
        # many test files a given test added to `repo`.
        touch_test_execution(runner.repo_root, fake_run._reference_nodes())

    fake_run.push(0, f"{passed} passed", _write_coverage)
    outcome = runner.seed()
    assert outcome.seeded is True, outcome.reasons
    return outcome


def _measure(runner: it.ImpactRunner) -> None:
    """Prove collection for the runner's CURRENT state through the
    execution path -- mirroring what ``seed``/``full``/``impact``
    themselves do under the shared permit. ``plan`` (dry, read-only)
    is no longer allowed to do this on its own (INFRA-315 third review
    round, C04), so a test that changes the tree and then calls
    ``plan`` directly for a state nothing has executed collection
    under yet must measure it explicitly first, exactly as a real
    caller would via ``impact``."""

    runner._ensure_collection()


def _rewrite_baseline(repo: Path, **overrides: Any) -> it.Baseline:
    baseline = it.load_baseline(repo)
    assert baseline is not None
    replaced = dataclasses.replace(baseline, **overrides)
    it.save_baseline(repo, replaced)
    return replaced


def _insert_active_generation(database: Database, generation: int) -> None:
    with database.transaction() as connection:
        connection.execute("DELETE FROM runtime_activations WHERE state = 'active'")
        connection.execute(
            "INSERT INTO runtime_activations("
            "activation_id, schema_version, generation, binary_path, "
            "checkout_root, git_sha, database_schema, state, reason, "
            "activated_at, updated_at) VALUES (?, 1, ?, ?, ?, ?, 1, "
            "'active', NULL, ?, ?)",
            (
                f"activation-{generation}",
                generation,
                "/bin/hermes-orchestrator",
                "/checkout",
                "deadbeef",
                NOW.isoformat(),
                NOW.isoformat(),
            ),
        )


# --------------------------------------------------------------------
# the mandatory safety map: every target file must exist in THIS repo
# --------------------------------------------------------------------


def test_every_safety_map_test_file_exists_in_this_repository() -> None:
    project_root = Path(__file__).resolve().parents[1]
    missing = [
        test_file
        for spec in it.SAFETY_MAP.values()
        for test_file in spec.tests
        if not (project_root / test_file).is_file()
    ]
    assert missing == []


@pytest.mark.parametrize(
    ("changed_path", "expected_class", "expected_test"),
    [
        (
            "src/hermes_orchestrator/codex_queue.py",
            "subprocess",
            "tests/test_codex_queue.py",
        ),
        ("src/hermes_orchestrator/db.py", "database", "tests/test_db.py"),
        (
            "src/hermes_orchestrator/migrations/0090_x.sql",
            "database",
            "tests/test_migration_gate.py",
        ),
        ("src/hermes_orchestrator/cli.py", "cli", "tests/test_cli.py"),
        (
            "src/hermes_orchestrator/activation.py",
            "runtime",
            "tests/test_activation.py",
        ),
        (
            "src/hermes_orchestrator/launch_packages.py",
            "runtime",
            "tests/test_launch_packages.py",
        ),
        (
            "src/hermes_orchestrator/codex_merger.py",
            "wake",
            "tests/test_codex_merger.py",
        ),
        (
            "src/hermes_orchestrator/wake_routes.py",
            "wake",
            "tests/test_wake_admission_deadline.py",
        ),
        ("config/policies.yaml", "config", "tests/test_config.py"),
        ("prompts/claude-lead.md", "config", "tests/test_config.py"),
        ("pyproject.toml", "config", "tests/test_config.py"),
    ],
)
def test_mandatory_map_expansion_per_change_class(
    changed_path: str, expected_class: str, expected_test: str
) -> None:
    project_root = Path(__file__).resolve().parents[1]
    expansion = it.safety_expansion(project_root, [changed_path])

    assert expected_class in expansion.classes
    assert expected_test in expansion.test_files
    assert expansion.missing == ()


def test_a_path_matching_no_class_adds_nothing() -> None:
    project_root = Path(__file__).resolve().parents[1]
    expansion = it.safety_expansion(project_root, ["README.md"])

    assert expansion.classes == ()
    assert expansion.test_files == ()


# --------------------------------------------------------------------
# C05: wake/review, real subprocess surfaces, dynamic template inputs
# --------------------------------------------------------------------


@pytest.mark.parametrize(
    ("changed_path", "expected_class", "expected_test"),
    [
        ("src/hermes_orchestrator/reviews.py", "review", "tests/test_reviews.py"),
        (
            "src/hermes_orchestrator/review_intake.py",
            "review",
            "tests/test_review_intake.py",
        ),
        (
            "src/hermes_orchestrator/lead_wakes.py",
            "review",
            "tests/test_lead_wakes.py",
        ),
        (
            "src/hermes_orchestrator/cmux_surfaces.py",
            "subprocess",
            "tests/test_cmux_surfaces.py",
        ),
        ("src/hermes_orchestrator/cmux.py", "subprocess", "tests/test_cmux.py"),
    ],
)
def test_c05_wake_review_and_subprocess_surfaces_have_mandatory_targets(
    changed_path: str, expected_class: str, expected_test: str
) -> None:
    project_root = Path(__file__).resolve().parents[1]
    expansion = it.safety_expansion(project_root, [changed_path])

    assert expected_class in expansion.classes
    assert expected_test in expansion.test_files


@pytest.mark.parametrize(
    "changed_path",
    [
        "src/hermes_orchestrator/cmux_surfaces.py",
        "src/hermes_orchestrator/lead_wakes.py",
        "src/hermes_orchestrator/reviewer_fix.py",
    ],
)
def test_c05_real_subprocess_surfaces_fall_back_to_full(
    runner: it.ImpactRunner,
    fake_run: FakeRunner,
    repo: Path,
    verifier: Verifier,
    database: Database,
    changed_path: str,
) -> None:
    """Attribution for a module that really spawns processes cannot be
    established from coverage, so it is a blind spot -- detected from
    the source itself, not from a hand-maintained list."""

    project_root = Path(__file__).resolve().parents[1]
    source = (project_root / changed_path).read_text(encoding="utf-8")
    target = repo / changed_path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(source, encoding="utf-8")
    git(repo, "add", changed_path)
    git(repo, "commit", "-qm", "add surface")
    _seed(runner, fake_run)

    (repo / changed_path).write_text(source + "\n# touched\n", encoding="utf-8")
    plan = it.build_plan(repo, verifier, database, [changed_path])

    assert plan.action == "full-suite"
    assert any("coverage blind spot" in reason for reason in plan.reasons)


def test_c05_remote_html_template_change_forces_full(
    runner: it.ImpactRunner,
    fake_run: FakeRunner,
    repo: Path,
    verifier: Verifier,
    database: Database,
) -> None:
    templates = repo / "src" / "hermes_orchestrator" / "remote" / "templates"
    templates.mkdir(parents=True)
    (templates / "base.html").write_text("<html>{{ body }}</html>\n")
    git(repo, "add", "src")
    git(repo, "commit", "-qm", "templates")
    _seed(runner, fake_run)

    (templates / "base.html").write_text("<html>{{ other }}</html>\n")
    changed = "src/hermes_orchestrator/remote/templates/base.html"
    plan = it.build_plan(repo, verifier, database, [changed])

    assert plan.action == "full-suite"
    assert any("dynamic template input" in reason for reason in plan.reasons)


def test_c05_templates_are_part_of_the_applicability_digest(
    runner: it.ImpactRunner,
    fake_run: FakeRunner,
    repo: Path,
    verifier: Verifier,
    database: Database,
) -> None:
    """An UNDECLARED template edit still invalidates the baseline."""

    templates = repo / "src" / "hermes_orchestrator" / "remote" / "templates"
    templates.mkdir(parents=True)
    (templates / "base.html").write_text("<html>{{ body }}</html>\n")
    git(repo, "add", "src")
    git(repo, "commit", "-qm", "templates")
    _seed(runner, fake_run)

    (templates / "base.html").write_text("<html>{{ other }}</html>\n")

    plan = it.build_plan(repo, verifier, database, [])

    assert plan.action == "full-suite"
    assert any(
        "config/prompt/template digest changed" in reason for reason in plan.reasons
    )


def test_c05_a_missing_mandatory_target_forces_full(
    runner: it.ImpactRunner,
    fake_run: FakeRunner,
    repo: Path,
    verifier: Verifier,
    database: Database,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A matched class whose mandatory target does not exist in this
    checkout cannot be silently dropped: the coverage it was supposed
    to guarantee is simply unavailable, so the run is not reduced."""

    monkeypatch.setitem(
        it.SAFETY_MAP,
        "database",
        it.SafetyClass(
            triggers=("src/hermes_orchestrator/db.py",),
            tests=("tests/test_nonexistent_target.py",),
        ),
    )
    _seed(runner, fake_run)

    plan = it.build_plan(repo, verifier, database, ["src/hermes_orchestrator/db.py"])

    assert plan.action == "full-suite"
    assert any("mandatory safety target missing" in reason for reason in plan.reasons)


# --------------------------------------------------------------------
# seeding: only a green run seeds; PYTEST_ADDOPTS scoped to that call
# --------------------------------------------------------------------


def test_seed_runs_the_byte_identical_authorized_command(
    runner: it.ImpactRunner, fake_run: FakeRunner
) -> None:
    _seed(runner, fake_run)

    assert fake_run.calls == [["uv", "run", "pytest", "-q"]]


def test_seed_scopes_pytest_addopts_to_only_the_seeding_subprocess(
    runner: it.ImpactRunner, fake_run: FakeRunner, repo: Path
) -> None:
    assert os.environ.get("PYTEST_ADDOPTS") is None

    _seed(runner, fake_run)
    assert fake_run.env_at_call == ["--testmon-noselect"]
    # Scoped: unset again once `seed` returns.
    assert os.environ.get("PYTEST_ADDOPTS") is None

    # A second, unrelated subprocess call (impact's testmon run) does
    # NOT see PYTEST_ADDOPTS from seeding.
    fake_run.push(0, "0 passed")
    runner.impact([])
    assert fake_run.env_at_call[-1] is None


def test_a_failing_seed_run_does_not_write_a_baseline(
    runner: it.ImpactRunner, fake_run: FakeRunner, repo: Path
) -> None:
    fake_run.push(1, "1 failed")

    outcome = runner.seed()

    assert outcome.seeded is False
    assert it.load_baseline(repo) is None


def test_seed_records_the_seeding_sha_and_receipt_id(
    runner: it.ImpactRunner, fake_run: FakeRunner, repo: Path
) -> None:
    outcome = _seed(runner, fake_run)

    baseline = it.load_baseline(repo)
    assert baseline is not None
    assert baseline.receipt_id == outcome.receipt.receipt_id
    assert baseline.seeding_sha == it._git(repo, "rev-parse", "HEAD").strip()
    assert baseline.pytest_addopts == "--testmon-noselect"


# --------------------------------------------------------------------
# C01: the baseline is only as good as the attested seed evidence
# --------------------------------------------------------------------


def test_c01_unknown_receipt_forces_full(
    runner: it.ImpactRunner,
    fake_run: FakeRunner,
    repo: Path,
    verifier: Verifier,
    database: Database,
) -> None:
    _seed(runner, fake_run)
    _rewrite_baseline(repo, receipt_id="measurement-only-not-a-gate-receipt")

    plan = it.build_plan(repo, verifier, database, [])

    assert plan.action == "full-suite"
    assert any("unknown receipt" in reason for reason in plan.reasons)


def test_c01_a_tampered_receipt_forces_full(
    runner: it.ImpactRunner,
    fake_run: FakeRunner,
    repo: Path,
    verifier: Verifier,
    database: Database,
) -> None:
    outcome = _seed(runner, fake_run)

    with database.transaction() as connection:
        connection.execute(
            "UPDATE verification_receipts SET signature = ? WHERE receipt_id = ?",
            ("00" * 32, outcome.receipt.receipt_id),
        )

    plan = it.build_plan(repo, verifier, database, [])

    assert plan.action == "full-suite"
    assert any("signature invalid" in reason for reason in plan.reasons)


def test_c01_a_receipt_recording_a_failing_run_forces_full(
    runner: it.ImpactRunner,
    fake_run: FakeRunner,
    repo: Path,
    verifier: Verifier,
    database: Database,
) -> None:
    _seed(runner, fake_run)
    fake_run.push(1, "1 failed")
    failing = verifier.run_verified(repo, gate_id=it.GATE_ID, command=it.FULL_COMMAND)
    _rewrite_baseline(repo, receipt_id=failing.receipt_id)

    plan = it.build_plan(repo, verifier, database, [])

    assert plan.action == "full-suite"
    assert any("failing run" in reason for reason in plan.reasons)


def test_c01_an_unsupported_baseline_schema_forces_full(
    runner: it.ImpactRunner,
    fake_run: FakeRunner,
    repo: Path,
    verifier: Verifier,
    database: Database,
) -> None:
    _seed(runner, fake_run)
    _rewrite_baseline(repo, schema_version=999)

    plan = it.build_plan(repo, verifier, database, [])

    assert plan.action == "full-suite"
    assert any("unsupported baseline schema" in reason for reason in plan.reasons)


def test_c01_an_unrelated_seed_sha_forces_full(
    runner: it.ImpactRunner,
    fake_run: FakeRunner,
    repo: Path,
    verifier: Verifier,
    database: Database,
) -> None:
    _seed(runner, fake_run)
    tree = git_out(repo, "rev-parse", "HEAD^{tree}")
    orphan = git_out(repo, "commit-tree", tree, "-m", "unrelated")
    _rewrite_baseline(repo, seeding_sha=orphan)

    plan = it.build_plan(repo, verifier, database, [])

    assert plan.action == "full-suite"
    assert any("not an ancestor" in reason for reason in plan.reasons)


def test_c01_an_unknown_seed_sha_forces_full(
    runner: it.ImpactRunner,
    fake_run: FakeRunner,
    repo: Path,
    verifier: Verifier,
    database: Database,
) -> None:
    _seed(runner, fake_run)
    _rewrite_baseline(repo, seeding_sha="0" * 40)

    plan = it.build_plan(repo, verifier, database, [])

    assert plan.action == "full-suite"
    assert any("seed commit" in reason for reason in plan.reasons)


def test_c01_a_receipt_for_another_tree_forces_full(
    runner: it.ImpactRunner,
    fake_run: FakeRunner,
    repo: Path,
    verifier: Verifier,
    database: Database,
) -> None:
    """The seeding receipt must bind the seeding commit's own tree --
    a green receipt from some other tree proves nothing about the
    coverage this baseline claims to describe."""

    _seed(runner, fake_run)
    (repo / "README.md").write_text("later\n")
    git(repo, "add", "README.md")
    git(repo, "commit", "-qm", "later")
    fake_run.push(0, "3 passed")
    other = verifier.run_verified(repo, gate_id=it.GATE_ID, command=it.FULL_COMMAND)
    _rewrite_baseline(repo, receipt_id=other.receipt_id)

    plan = it.build_plan(repo, verifier, database, [])

    assert plan.action == "full-suite"
    assert any("does not bind the seeding commit" in reason for reason in plan.reasons)


def test_c01_partial_seeding_options_force_full(
    runner: it.ImpactRunner,
    fake_run: FakeRunner,
    repo: Path,
    verifier: Verifier,
    database: Database,
) -> None:
    _seed(runner, fake_run)
    _rewrite_baseline(repo, pytest_addopts="--testmon-noselect -k not slow")

    plan = it.build_plan(repo, verifier, database, [])

    assert plan.action == "full-suite"
    assert any("seeding options" in reason for reason in plan.reasons)


def test_c01_empty_coverage_forces_full(
    runner: it.ImpactRunner,
    fake_run: FakeRunner,
    repo: Path,
    verifier: Verifier,
    database: Database,
) -> None:
    _seed(runner, fake_run)
    (repo / it.TESTMON_DATA_FILENAME).write_bytes(b"")

    plan = it.build_plan(repo, verifier, database, [])

    assert plan.action == "full-suite"
    assert any("coverage evidence" in reason for reason in plan.reasons)


def test_c01_corrupt_coverage_forces_full(
    runner: it.ImpactRunner,
    fake_run: FakeRunner,
    repo: Path,
    verifier: Verifier,
    database: Database,
) -> None:
    _seed(runner, fake_run)
    (repo / it.TESTMON_DATA_FILENAME).write_bytes(b"not a sqlite database at all")

    plan = it.build_plan(repo, verifier, database, [])

    assert plan.action == "full-suite"
    assert any("coverage evidence" in reason for reason in plan.reasons)


def test_c01_replaced_coverage_forces_full(
    runner: it.ImpactRunner,
    fake_run: FakeRunner,
    repo: Path,
    verifier: Verifier,
    database: Database,
) -> None:
    """A structurally valid coverage database collected under a
    DIFFERENT environment is not the one the attested seed produced."""

    _seed(runner, fake_run)
    write_coverage(repo, executions=11, packages="something else 9.9")

    plan = it.build_plan(repo, verifier, database, [])

    assert plan.action == "full-suite"
    assert any("coverage evidence replaced" in reason for reason in plan.reasons)


def test_c01_shrunken_coverage_forces_full(
    runner: it.ImpactRunner,
    fake_run: FakeRunner,
    repo: Path,
    verifier: Verifier,
    database: Database,
) -> None:
    """Coverage that now records fewer test executions than the seed
    did is a partial collection, not the seeded one."""

    _seed(runner, fake_run)
    write_coverage(repo, executions=1)

    plan = it.build_plan(repo, verifier, database, [])

    assert plan.action == "full-suite"
    assert any("coverage evidence incomplete" in reason for reason in plan.reasons)


def test_c01_missing_coverage_forces_full(
    runner: it.ImpactRunner,
    fake_run: FakeRunner,
    repo: Path,
    verifier: Verifier,
    database: Database,
) -> None:
    _seed(runner, fake_run)
    (repo / it.TESTMON_DATA_FILENAME).unlink()

    plan = it.build_plan(repo, verifier, database, [])

    assert plan.action == "full-suite"
    assert any("coverage evidence missing" in reason for reason in plan.reasons)


def test_c01_a_green_run_that_collected_no_coverage_does_not_seed(
    runner: it.ImpactRunner, fake_run: FakeRunner, repo: Path
) -> None:
    """A green full run whose coverage database records fewer test
    executions than the run reported passing did not actually collect
    complete coverage (e.g. the plugin never loaded)."""

    fake_run.push(0, "9 passed", lambda: write_coverage(repo, executions=2))

    outcome = runner.seed()

    assert outcome.seeded is False
    assert any("coverage evidence incomplete" in reason for reason in outcome.reasons)
    assert it.load_baseline(repo) is None


def test_c01_a_failed_reseed_cannot_leave_the_old_baseline_in_place(
    runner: it.ImpactRunner, fake_run: FakeRunner, repo: Path
) -> None:
    _seed(runner, fake_run)
    assert it.load_baseline(repo) is not None
    (repo / "README.md").write_text("moved on\n")
    git(repo, "add", "README.md")
    git(repo, "commit", "-qm", "moved on")

    fake_run.push(1, "1 failed", lambda: write_coverage(repo, executions=1))
    outcome = runner.seed()

    assert outcome.seeded is False
    assert it.load_baseline(repo) is None


def test_c01_an_interrupted_reseed_cannot_leave_the_old_baseline_in_place(
    runner: it.ImpactRunner, fake_run: FakeRunner, repo: Path
) -> None:
    _seed(runner, fake_run)
    (repo / "README.md").write_text("moved on\n")
    git(repo, "add", "README.md")
    git(repo, "commit", "-qm", "moved on")

    def explode() -> None:
        raise KeyboardInterrupt

    fake_run.push(0, "3 passed", explode)
    with pytest.raises(KeyboardInterrupt):
        runner.seed()

    assert it.load_baseline(repo) is None


def test_c01_an_identity_change_during_seeding_does_not_seed(
    runner: it.ImpactRunner, fake_run: FakeRunner, repo: Path
) -> None:
    def move_underneath() -> None:
        write_coverage(repo, executions=3)
        (repo / "config" / "policies.yaml").write_text("throughput: {moved: true}\n")

    fake_run.push(0, "3 passed", move_underneath)

    outcome = runner.seed()

    assert outcome.seeded is False
    assert any("identity changed during seeding" in r for r in outcome.reasons)
    assert it.load_baseline(repo) is None


# --------------------------------------------------------------------
# named-file-first ordering (Builder loop step 1 before step 2)
# --------------------------------------------------------------------


def test_focused_runs_only_the_named_file_with_testmon_noselect(
    runner: it.ImpactRunner, fake_run: FakeRunner
) -> None:
    fake_run.push(0, "1 passed")

    result = runner.focused("tests/test_sample.py")

    assert result.returncode == 0
    assert fake_run.calls == [
        ["uv", "run", "pytest", "-q", "--testmon-noselect", "tests/test_sample.py"]
    ]


def test_focused_runs_before_impact_when_the_builder_loop_calls_both(
    runner: it.ImpactRunner, fake_run: FakeRunner
) -> None:
    _seed(runner, fake_run)
    fake_run.calls.clear()

    fake_run.push(0, "1 passed")  # focused
    runner.focused("tests/test_sample.py")

    fake_run.push(0, "0 passed")  # impact's testmon run
    runner.impact([])

    assert fake_run.calls[0] == [
        "uv",
        "run",
        "pytest",
        "-q",
        "--testmon-noselect",
        "tests/test_sample.py",
    ]
    assert fake_run.calls[1] == ["uv", "run", "pytest", "-q", "--testmon"]


# --------------------------------------------------------------------
# impact: testmon argv construction + safety-map second invocation
# --------------------------------------------------------------------


def test_impact_selected_runs_testmon_then_a_second_safety_invocation(
    runner: it.ImpactRunner, fake_run: FakeRunner, repo: Path
) -> None:
    # Every mandatory target of the matched class must exist in the
    # SEEDED baseline's test-file set -- one missing would (correctly)
    # fail closed instead, and adding a file only afterward would trip
    # the "test-file set changed" reason.
    targets = it.SAFETY_MAP["subprocess"].tests
    for target in targets:
        (repo / target).write_text("def test_x():\n    pass\n")
    (repo / "src" / "hermes_orchestrator" / "codex_queue.py").write_text(
        "def queue():\n    return 1\n"
    )
    git(repo, "add", "tests", "src")
    git(repo, "commit", "-qm", "queue")
    _seed(runner, fake_run)
    fake_run.calls.clear()

    fake_run.push(0, "0 passed")  # testmon selection
    fake_run.push(0, f"{len(targets)} passed")  # safety-map invocation

    outcome = runner.impact(["src/hermes_orchestrator/codex_queue.py"])

    assert outcome.plan.action == "impact-selected"
    assert outcome.plan.safety_classes == ("subprocess",)
    assert outcome.plan.safety_test_files == tuple(sorted(targets))
    assert fake_run.calls == [
        ["uv", "run", "pytest", "-q", "--testmon"],
        ["uv", "run", "pytest", "-q", "--testmon-noselect", *sorted(targets)],
    ]


def test_impact_with_no_safety_files_runs_only_the_testmon_invocation(
    runner: it.ImpactRunner, fake_run: FakeRunner
) -> None:
    _seed(runner, fake_run)
    fake_run.calls.clear()
    fake_run.push(0, "0 passed")

    outcome = runner.impact([])

    assert outcome.plan.action == "impact-selected"
    assert outcome.plan.safety_test_files == ()
    assert fake_run.calls == [["uv", "run", "pytest", "-q", "--testmon"]]


# --------------------------------------------------------------------
# exact evidence reuse / changed-SHA invalidation (C02)
# --------------------------------------------------------------------


def test_full_reuses_a_fresh_receipt_with_zero_further_runs(
    runner: it.ImpactRunner, fake_run: FakeRunner
) -> None:
    fake_run.push(0, "5 passed")
    first = runner.full()
    assert first.reused is False
    assert first.attested is True
    assert len(fake_run.calls) == 1

    second = runner.full()

    assert second.reused is True
    assert second.receipt.receipt_id == first.receipt.receipt_id
    assert len(fake_run.calls) == 1  # no additional run


def test_a_changed_sha_invalidates_reuse_and_runs_exactly_once_more(
    runner: it.ImpactRunner, fake_run: FakeRunner, repo: Path
) -> None:
    fake_run.push(0, "5 passed")
    first = runner.full()
    assert len(fake_run.calls) == 1

    (repo / "README.md").write_text("changed\n")
    git(repo, "add", "README.md")
    git(repo, "commit", "-qm", "change")

    fake_run.push(0, "5 passed")
    second = runner.full()

    assert second.reused is False
    assert second.receipt.receipt_id != first.receipt.receipt_id
    assert len(fake_run.calls) == 2


def test_c02_a_same_tree_different_sha_requires_new_gate_evidence(
    runner: it.ImpactRunner, fake_run: FakeRunner, repo: Path
) -> None:
    """An empty commit leaves the tree hash identical, so the receipt
    still looks "fresh" to the tree-bound validator -- but it is not
    evidence for THIS candidate SHA."""

    fake_run.push(0, "5 passed")
    first = runner.full()

    git(repo, "commit", "-q", "--allow-empty", "-m", "same tree, new sha")
    assert git_out(repo, "rev-parse", "HEAD^{tree}") == first.receipt.tree_hash

    fake_run.push(0, "5 passed")
    second = runner.full()

    assert second.reused is False
    assert len(fake_run.calls) == 2


def test_c02_a_reviewer_fix_sha_requires_new_gate_evidence(
    runner: it.ImpactRunner, fake_run: FakeRunner, repo: Path
) -> None:
    fake_run.push(0, "5 passed")
    runner.full()

    (repo / "src" / "hermes_orchestrator" / "lane_intent.py").write_text(
        "def lane():\n    return 2\n"
    )
    git(repo, "add", "src")
    git(repo, "commit", "-qm", "reviewer fix")

    fake_run.push(0, "5 passed")
    second = runner.full()

    assert second.reused is False
    assert len(fake_run.calls) == 2


@pytest.mark.parametrize("scenario", ["runtime", "package"])
def test_c02_identity_changes_prevent_reuse_even_at_the_same_tree(
    repo: Path,
    verifier: Verifier,
    database: Database,
    permits: CommandPermits,
    fake_run: FakeRunner,
    scenario: str,
) -> None:
    runner = it.ImpactRunner(
        repo,
        verifier=verifier,
        database=database,
        permits=permits,
        session_id="test-session",
        run=fake_run,
        now=lambda: NOW,
    )
    _insert_active_generation(database, 1)
    fake_run.push(0, "5 passed")
    runner.full()
    tree_before = git_out(repo, "rev-parse", "HEAD^{tree}")

    if scenario == "runtime":
        # Active runtime generation: nothing in the receipt binds it.
        _insert_active_generation(database, 2)
    else:
        # Resolved package set (uv.lock is untracked in this fixture,
        # so the git tree genuinely does not move).
        (repo / "uv.lock").write_text("version = 2\n")

    assert git_out(repo, "rev-parse", "HEAD^{tree}") == tree_before

    fake_run.push(0, "5 passed")
    second = runner.full()

    assert second.reused is False
    assert len(fake_run.calls) == 2


@pytest.mark.parametrize(
    "untracked",
    [
        "config/extra.yaml",
        "src/hermes_orchestrator/migrations/0002_more.sql",
        "tests/test_new.py",
        "src/hermes_orchestrator/sneaky.py",
    ],
)
def test_c02_unbound_untracked_inputs_refuse_the_full_gate(
    runner: it.ImpactRunner, fake_run: FakeRunner, repo: Path, untracked: str
) -> None:
    """Relevant untracked inputs change what the suite does while the
    git tree is unchanged, so a receipt taken here would claim an
    applicability it cannot have."""

    fake_run.push(0, "5 passed")
    runner.full()
    (repo / untracked).write_text("# unbound\n")

    with pytest.raises(it.GateRefused, match="untracked"):
        runner.full()

    assert len(fake_run.calls) == 1


def test_c02_a_receipt_with_no_recorded_applicability_is_never_reused(
    repo: Path,
    verifier: Verifier,
    database: Database,
    permits: CommandPermits,
    fake_run: FakeRunner,
) -> None:
    """Ambiguous applicability (a green receipt nobody recorded an
    identity for) is not evidence for this environment."""

    verifier.run_verified(repo, gate_id=it.GATE_ID, command=it.FULL_COMMAND)
    runner = it.ImpactRunner(
        repo,
        verifier=verifier,
        database=database,
        permits=permits,
        session_id="test-session",
        run=fake_run,
        now=lambda: NOW,
    )

    fake_run.push(0, "5 passed")
    outcome = runner.full()

    assert outcome.reused is False
    assert len(fake_run.calls) == 2  # the unattested one, then this gate


def test_c02_an_identity_mismatch_never_returns_the_mismatched_receipt(
    repo: Path,
    verifier: Verifier,
    database: Database,
    permits: CommandPermits,
    fake_run: FakeRunner,
) -> None:
    runner = it.ImpactRunner(
        repo,
        verifier=verifier,
        database=database,
        permits=permits,
        session_id="test-session",
        run=fake_run,
        now=lambda: NOW,
    )
    _insert_active_generation(database, 1)
    fake_run.push(0, "5 passed")
    stale = runner.full()

    _insert_active_generation(database, 2)
    fake_run.push(0, "6 passed")
    fresh = runner.full()

    assert fresh.reused is False
    # Same tree, same command, same output would collide; the run under
    # the new identity is a genuinely new execution, and the returned
    # receipt is the one this gate produced, never the stale one.
    assert fresh.receipt.test_counts == {"passed": 6}
    assert fresh.receipt.receipt_id != stale.receipt.receipt_id
    attestations = it.load_attestations(repo)
    assert attestations[fresh.receipt.receipt_id]["runtime_generation"] == 2


def test_c02_untracked_relevant_source_refuses_the_full_gate(
    runner: it.ImpactRunner, fake_run: FakeRunner, repo: Path
) -> None:
    """An untracked module is bound by nothing in the receipt (not the
    tree hash, not the dirty patch), so a run over it can never be
    reusable full-suite success."""

    (repo / "src" / "hermes_orchestrator" / "sneaky.py").write_text("X = 1\n")

    with pytest.raises(it.GateRefused, match="untracked"):
        runner.full()

    assert fake_run.calls == []


@pytest.mark.parametrize(
    "addopts", ["-k not slow", "-m smoke", "--lf", "--testmon", "-x --ff"]
)
def test_c02_inherited_selection_options_refuse_the_full_gate(
    runner: it.ImpactRunner,
    fake_run: FakeRunner,
    monkeypatch: pytest.MonkeyPatch,
    addopts: str,
) -> None:
    """``FULL_COMMAND``'s text alone cannot establish a full collection
    if the environment narrows it."""

    monkeypatch.setenv("PYTEST_ADDOPTS", addopts)

    with pytest.raises(it.GateRefused, match="PYTEST_ADDOPTS"):
        runner.full()

    assert fake_run.calls == []


def test_c02_an_identity_change_during_the_gate_is_not_attested(
    runner: it.ImpactRunner, fake_run: FakeRunner, repo: Path, database: Database
) -> None:
    def move_underneath() -> None:
        _insert_active_generation(database, 7)

    fake_run.push(0, "5 passed", move_underneath)

    with pytest.raises(it.GateRefused, match="identity changed"):
        runner.full()

    assert it.load_attestations(repo) == {}


def test_c02_a_failing_full_run_is_not_attested(
    runner: it.ImpactRunner, fake_run: FakeRunner, repo: Path
) -> None:
    fake_run.push(1, "1 failed, 4 passed")

    outcome = runner.full()

    assert outcome.attested is False
    assert outcome.receipt.exit_code != 0
    assert it.load_attestations(repo) == {}


def test_c02_a_run_that_reported_no_tests_is_not_attested(
    runner: it.ImpactRunner, fake_run: FakeRunner, repo: Path
) -> None:
    """Exit 0 with nothing collected is a partial (or empty) execution,
    never a full-gate success."""

    fake_run.push(0, "no tests ran in 0.01s")

    outcome = runner.full()

    assert outcome.attested is False
    assert it.load_attestations(repo) == {}


# --------------------------------------------------------------------
# every uncertain-baseline fallback reason
# --------------------------------------------------------------------


def test_fallback_reason_missing_baseline(
    runner: it.ImpactRunner, repo: Path, verifier: Verifier, database: Database
) -> None:
    plan = it.build_plan(repo, verifier, database, [])

    assert plan.action == "full-suite"
    assert any("baseline missing" in reason for reason in plan.reasons)


def test_fallback_reason_dependency_hash_changed(
    runner: it.ImpactRunner,
    fake_run: FakeRunner,
    repo: Path,
    verifier: Verifier,
    database: Database,
) -> None:
    _seed(runner, fake_run)

    (repo / "uv.lock").write_text("version = 2\n")  # untracked: tree stays clean

    plan = it.build_plan(repo, verifier, database, [])

    assert plan.action == "full-suite"
    assert any("dependency hash changed" in reason for reason in plan.reasons)


def test_fallback_reason_migrations_changed(
    runner: it.ImpactRunner,
    fake_run: FakeRunner,
    repo: Path,
    verifier: Verifier,
    database: Database,
) -> None:
    _seed(runner, fake_run)

    migration = repo / "src" / "hermes_orchestrator" / "migrations" / "0002_more.sql"
    migration.write_text("CREATE TABLE u(id INTEGER);\n")

    changed = ["src/hermes_orchestrator/migrations/0002_more.sql"]
    plan = it.build_plan(repo, verifier, database, changed)

    assert plan.action == "full-suite"
    assert any("migrations path changed" in reason for reason in plan.reasons)
    assert any("migrations digest changed" in reason for reason in plan.reasons)


def test_fallback_reason_config_digest_changed(
    runner: it.ImpactRunner,
    fake_run: FakeRunner,
    repo: Path,
    verifier: Verifier,
    database: Database,
) -> None:
    _seed(runner, fake_run)

    (repo / "config" / "policies.yaml").write_text("throughput: {changed: true}\n")

    plan = it.build_plan(repo, verifier, database, ["config/policies.yaml"])

    assert plan.action == "full-suite"
    assert any(
        "config/prompt/template digest changed" in reason for reason in plan.reasons
    )


def test_fallback_reason_test_file_set_changed(
    runner: it.ImpactRunner,
    fake_run: FakeRunner,
    repo: Path,
    verifier: Verifier,
    database: Database,
) -> None:
    _seed(runner, fake_run)

    (repo / "tests" / "test_extra.py").write_text("def test_extra():\n    pass\n")
    git(repo, "add", "tests/test_extra.py")
    git(repo, "commit", "-qm", "add test")

    plan = it.build_plan(repo, verifier, database, [])

    assert plan.action == "full-suite"
    assert any(
        "test-file set changed (collection changed)" in reason
        for reason in plan.reasons
    )


def test_fallback_reason_dirty_worktree_beyond_declared_change(
    runner: it.ImpactRunner,
    fake_run: FakeRunner,
    repo: Path,
    verifier: Verifier,
    database: Database,
) -> None:
    _seed(runner, fake_run)

    (repo / "README.md").write_text("dirty\n")
    (repo / "pyproject.toml").write_text("[project]\nname = 'demo2'\n")

    # Only README.md is declared; pyproject.toml is undeclared dirt.
    plan = it.build_plan(repo, verifier, database, ["README.md"])

    assert plan.action == "full-suite"
    assert any(
        "dirty worktree beyond declared change" in reason and "pyproject.toml" in reason
        for reason in plan.reasons
    )


def test_declared_dirt_only_does_not_trip_the_dirty_worktree_reason(
    runner: it.ImpactRunner,
    fake_run: FakeRunner,
    repo: Path,
    verifier: Verifier,
    database: Database,
) -> None:
    _seed(runner, fake_run)

    (repo / "README.md").write_text("dirty\n")

    plan = it.build_plan(repo, verifier, database, ["README.md"])

    assert not any("dirty worktree" in reason for reason in plan.reasons)


def test_fallback_reason_coverage_blind_spot(
    runner: it.ImpactRunner,
    fake_run: FakeRunner,
    repo: Path,
    verifier: Verifier,
    database: Database,
) -> None:
    _seed(runner, fake_run)

    plan = it.build_plan(
        repo, verifier, database, ["src/hermes_orchestrator/command_permits.py"]
    )

    assert plan.action == "full-suite"
    assert any("coverage blind spot" in reason for reason in plan.reasons)


def test_fallback_reason_generated_artifact_changed(
    runner: it.ImpactRunner,
    fake_run: FakeRunner,
    repo: Path,
    verifier: Verifier,
    database: Database,
) -> None:
    _seed(runner, fake_run)

    plan = it.build_plan(repo, verifier, database, ["dist/wheel-1.0-py3.whl"])

    assert plan.action == "full-suite"
    assert any("generated artifact changed" in reason for reason in plan.reasons)


def test_fallback_reason_runtime_generation_mismatch(
    runner: it.ImpactRunner,
    fake_run: FakeRunner,
    repo: Path,
    verifier: Verifier,
    database: Database,
) -> None:
    _insert_active_generation(database, 1)
    _seed(runner, fake_run)

    _insert_active_generation(database, 2)

    plan = it.build_plan(repo, verifier, database, [])

    assert plan.action == "full-suite"
    assert any(
        "runtime activation generation changed" in reason for reason in plan.reasons
    )


def test_runtime_generation_none_when_no_database_is_given(
    runner: it.ImpactRunner, fake_run: FakeRunner, repo: Path, verifier: Verifier
) -> None:
    identity = it.build_identity(repo, verifier, database=None)

    assert identity.runtime_generation is None


# --------------------------------------------------------------------
# C04: the change set is DERIVED, not taken on the caller's word
# --------------------------------------------------------------------


def test_c04_a_committed_blind_spot_change_omitted_from_changed_still_forces_full(
    runner: it.ImpactRunner,
    fake_run: FakeRunner,
    repo: Path,
    verifier: Verifier,
    database: Database,
) -> None:
    cli = repo / "src" / "hermes_orchestrator" / "cli.py"
    cli.write_text("def main():\n    return 0\n")
    git(repo, "add", "src")
    git(repo, "commit", "-qm", "add cli")
    _seed(runner, fake_run)

    cli.write_text("def main():\n    return 1\n")
    git(repo, "add", "src")
    git(repo, "commit", "-qm", "change cli")

    # The caller declares only an innocuous path.
    plan = it.build_plan(repo, verifier, database, ["README.md"])

    assert plan.action == "full-suite"
    assert "src/hermes_orchestrator/cli.py" in plan.changed
    assert any("coverage blind spot" in reason for reason in plan.reasons)


def test_c04_an_added_test_function_forces_full(
    runner: it.ImpactRunner,
    fake_run: FakeRunner,
    repo: Path,
    verifier: Verifier,
    database: Database,
) -> None:
    _seed(runner, fake_run)

    (repo / "tests" / "test_sample.py").write_text(
        "def test_sample():\n    assert True\n\n\ndef test_extra():\n    assert True\n"
    )

    plan = it.build_plan(repo, verifier, database, ["tests/test_sample.py"])

    assert plan.action == "full-suite"
    assert any("collection identity changed" in reason for reason in plan.reasons)


def test_c04_new_parametrization_forces_full(
    runner: it.ImpactRunner,
    fake_run: FakeRunner,
    repo: Path,
    verifier: Verifier,
    database: Database,
) -> None:
    _seed(runner, fake_run)

    (repo / "tests" / "test_sample.py").write_text(
        "import pytest\n\n\n"
        '@pytest.mark.parametrize("value", [1, 2, 3])\n'
        "def test_sample(value):\n    assert value\n"
    )

    plan = it.build_plan(repo, verifier, database, ["tests/test_sample.py"])

    assert plan.action == "full-suite"
    assert any("collection identity changed" in reason for reason in plan.reasons)


def test_c04_an_edit_that_changes_no_test_identity_is_still_selectable(
    runner: it.ImpactRunner,
    fake_run: FakeRunner,
    repo: Path,
    verifier: Verifier,
    database: Database,
) -> None:
    """Collection identity is the collected tests, not file bytes: an
    assertion edit inside an existing test does not force FULL."""

    _seed(runner, fake_run)

    (repo / "tests" / "test_sample.py").write_text(
        "def test_sample():\n    assert 1 + 1 == 2\n"
    )
    _measure(runner)

    plan = runner.plan(["tests/test_sample.py"])

    assert plan.action == "impact-selected"


def test_c04_an_untracked_conftest_forces_full(
    runner: it.ImpactRunner,
    fake_run: FakeRunner,
    repo: Path,
    verifier: Verifier,
    database: Database,
) -> None:
    _seed(runner, fake_run)

    (repo / "tests" / "conftest.py").write_text(
        "import pytest\n\n\n@pytest.fixture\ndef thing():\n    return 1\n"
    )

    plan = it.build_plan(repo, verifier, database, ["tests/conftest.py"])

    assert plan.action == "full-suite"
    assert any("collection identity changed" in reason for reason in plan.reasons)


def test_c04_an_unparseable_test_file_forces_full(
    runner: it.ImpactRunner,
    fake_run: FakeRunner,
    repo: Path,
    verifier: Verifier,
    database: Database,
) -> None:
    _seed(runner, fake_run)

    (repo / "tests" / "test_sample.py").write_text("def test_sample(:\n")

    plan = it.build_plan(repo, verifier, database, ["tests/test_sample.py"])

    assert plan.action == "full-suite"
    assert any("collection identity changed" in reason for reason in plan.reasons)


def test_c04_a_path_outside_the_repository_forces_full(
    runner: it.ImpactRunner,
    fake_run: FakeRunner,
    repo: Path,
    verifier: Verifier,
    database: Database,
    tmp_path: Path,
) -> None:
    _seed(runner, fake_run)

    outside = tmp_path / "elsewhere" / "thing.py"
    plan = it.build_plan(repo, verifier, database, [str(outside)])

    assert plan.action == "full-suite"
    assert any("outside the repository" in reason for reason in plan.reasons)


def test_c04_an_unknown_declared_path_forces_full(
    runner: it.ImpactRunner,
    fake_run: FakeRunner,
    repo: Path,
    verifier: Verifier,
    database: Database,
) -> None:
    _seed(runner, fake_run)

    plan = it.build_plan(repo, verifier, database, ["src/hermes_orchestrator/ghost.py"])

    assert plan.action == "full-suite"
    assert any("unknown change path" in reason for reason in plan.reasons)


def test_c04_an_undeclared_untracked_input_forces_full(
    runner: it.ImpactRunner,
    fake_run: FakeRunner,
    repo: Path,
    verifier: Verifier,
    database: Database,
) -> None:
    _seed(runner, fake_run)

    (repo / "src" / "hermes_orchestrator" / "sneaky.py").write_text("X = 1\n")

    plan = it.build_plan(repo, verifier, database, [])

    assert plan.action == "full-suite"
    assert any("untracked input" in reason for reason in plan.reasons)


def test_c04_a_fully_proven_ordinary_change_is_impact_selected(
    runner: it.ImpactRunner,
    fake_run: FakeRunner,
    repo: Path,
    verifier: Verifier,
    database: Database,
) -> None:
    _seed(runner, fake_run)

    (repo / "src" / "hermes_orchestrator" / "lane_intent.py").write_text(
        "def lane():\n    return 2\n"
    )
    _measure(runner)

    plan = runner.plan(["src/hermes_orchestrator/lane_intent.py"])

    assert plan.action == "impact-selected"
    assert plan.reasons == ()
    assert plan.changed == ("src/hermes_orchestrator/lane_intent.py",)


# --------------------------------------------------------------------
# C03: one shared execution custody for every suite entry point
# --------------------------------------------------------------------


def _hold_permit(permits: CommandPermits) -> tuple[threading.Event, threading.Thread]:
    acquired = threading.Event()
    release = threading.Event()

    def hold() -> None:
        with permits.acquire(
            "pytest-full",
            session_id="other-seat",
            command=["uv", "run", "pytest", "-q"],
            timeout_seconds=20,
        ):
            acquired.set()
            release.wait(timeout=20)

    thread = threading.Thread(target=hold)
    thread.start()
    assert acquired.wait(timeout=10)
    return release, thread


@pytest.mark.parametrize("entry_point", ["full", "seed", "focused", "impact"])
def test_c03_a_held_permit_blocks_every_suite_entry_point(
    repo: Path,
    verifier: Verifier,
    database: Database,
    permits: CommandPermits,
    fake_run: FakeRunner,
    entry_point: str,
) -> None:
    release, thread = _hold_permit(permits)
    try:
        waiting = it.ImpactRunner(
            repo,
            verifier=verifier,
            database=database,
            permits=permits,
            session_id="waiting-seat",
            run=fake_run,
            now=lambda: NOW,
            full_timeout_seconds=0.2,
        )

        with pytest.raises(PermitTimeout, match="pytest-full"):
            if entry_point == "full":
                waiting.full()
            elif entry_point == "seed":
                waiting.seed()
            elif entry_point == "focused":
                waiting.focused("tests/test_sample.py")
            else:
                waiting.impact([])

        assert fake_run.calls == []  # no second suite runner ever entered
    finally:
        release.set()
        thread.join(timeout=5)


def test_c03_seed_holds_the_permit_across_coverage_and_baseline_publication(
    repo: Path,
    verifier: Verifier,
    database: Database,
    permits: CommandPermits,
    fake_run: FakeRunner,
    tmp_path: Path,
) -> None:
    """Nothing else can enter while the suite is writing .testmondata
    or while the sidecar is being published."""

    observed: list[str] = []
    rival = CommandPermits(tmp_path / "permits")

    def probe() -> None:
        write_coverage(repo, executions=3)
        try:
            with rival.acquire(
                "pytest-full",
                session_id="rival",
                command=["uv", "run", "pytest", "-q"],
                timeout_seconds=0.2,
            ):
                observed.append("entered")
        except PermitTimeout:
            observed.append("blocked")

    runner = it.ImpactRunner(
        repo,
        verifier=verifier,
        database=database,
        permits=permits,
        session_id="seat",
        run=fake_run,
        now=lambda: NOW,
    )
    fake_run.push(0, "3 passed", probe)

    outcome = runner.seed()

    assert outcome.seeded is True
    assert observed == ["blocked"]


def test_c03_a_repeated_seed_for_unchanged_evidence_does_not_rerun(
    runner: it.ImpactRunner, fake_run: FakeRunner, repo: Path
) -> None:
    _seed(runner, fake_run)
    assert len(fake_run.calls) == 1

    second = runner.seed()

    assert second.seeded is True
    assert second.reused is True
    assert len(fake_run.calls) == 1


def test_c03_an_invalid_seed_is_reseeded_rather_than_trusted(
    runner: it.ImpactRunner, fake_run: FakeRunner, repo: Path
) -> None:
    _seed(runner, fake_run)
    (repo / it.TESTMON_DATA_FILENAME).write_bytes(b"")

    fake_run.push(0, "3 passed", lambda: write_coverage(repo, executions=3))
    recovered = runner.seed()

    assert recovered.reused is False
    assert recovered.seeded is True
    assert len(fake_run.calls) == 2


def test_c03_seed_and_full_serialize_and_reuse_the_matching_result(
    repo: Path,
    verifier: Verifier,
    database: Database,
    permits: CommandPermits,
    fake_run: FakeRunner,
    tmp_path: Path,
) -> None:
    """A seat waiting on the permit for the full gate reuses the
    receipt the seeding seat produced while it waited -- one
    authoritative suite for the two entry points, not two."""

    other_acquired = threading.Event()
    first_lookup_done = threading.Event()
    other_done = threading.Event()

    class _SignalingVerifier(Verifier):
        lookups = 0

        def find_fresh(self, cwd: Path, *, gate_id: str, command: str) -> Any:
            found = super().find_fresh(cwd, gate_id=gate_id, command=command)
            type(self).lookups += 1
            if type(self).lookups == 1:
                assert found is None
                first_lookup_done.set()
            return found

    waiting_verifier = _SignalingVerifier(
        database,
        events=EventStore(database),
        state_dir=tmp_path / "state",
        run=fake_run,
        now=lambda: NOW,
    )

    def other_seat() -> None:
        other_database = Database.open(database.path)
        other_run = FakeRunner(repo)
        other_verifier = Verifier(
            other_database,
            events=EventStore(other_database),
            state_dir=tmp_path / "state",
            run=other_run,
            now=lambda: NOW,
        )
        other_runner = it.ImpactRunner(
            repo,
            verifier=other_verifier,
            database=other_database,
            permits=permits,
            session_id="other-seat",
            run=other_run,
            now=lambda: NOW,
        )

        def seeding_subprocess() -> None:
            # Runs while this seat holds the permit `seed` took: the
            # waiting seat can only be queueing behind it.
            write_coverage(repo, executions=5)
            other_acquired.set()
            assert first_lookup_done.wait(timeout=20)

        other_run.push(0, "5 passed", seeding_subprocess)
        outcome = other_runner.seed()
        assert outcome.seeded is True, outcome.reasons
        other_database.close()
        other_done.set()

    thread = threading.Thread(target=other_seat)
    thread.start()
    assert other_acquired.wait(timeout=10)

    waiting_runner = it.ImpactRunner(
        repo,
        verifier=waiting_verifier,
        database=database,
        permits=permits,
        session_id="waiting-seat",
        run=fake_run,
        now=lambda: NOW,
        full_timeout_seconds=20,
    )

    outcome = waiting_runner.full()
    thread.join(timeout=20)

    assert other_done.is_set()
    assert outcome.reused is True
    assert outcome.waited_for_permit is True
    assert fake_run.calls == []  # the waiting caller never ran the suite itself


def test_a_receipt_produced_while_waiting_is_reused_not_rerun(
    repo: Path,
    verifier: Verifier,
    database: Database,
    permits: CommandPermits,
    fake_run: FakeRunner,
    tmp_path: Path,
) -> None:
    other_holder_acquired = threading.Event()
    first_lookup_done = threading.Event()
    other_released = threading.Event()

    other_fake_run = FakeRunner(repo)
    other_fake_run.push(0, "5 passed")

    class _SignalingVerifier(Verifier):
        """The waiting seat's verifier: signals once its FIRST
        ``find_fresh`` (the pre-permit lookup) has returned empty, so
        the other seat produces its receipt only after that lookup --
        the ordering under test, established deterministically rather
        than by a timing margin."""

        lookups = 0

        def find_fresh(self, cwd: Path, *, gate_id: str, command: str) -> Any:
            found = super().find_fresh(cwd, gate_id=gate_id, command=command)
            type(self).lookups += 1
            if type(self).lookups == 1:
                assert found is None
                first_lookup_done.set()
            return found

    waiting_verifier = _SignalingVerifier(
        database,
        events=EventStore(database),
        state_dir=tmp_path / "state",
        run=fake_run,
        now=lambda: NOW,
    )

    def other_seat() -> None:
        # A second connection to the SAME sqlite file / state dir, as
        # a second live seat producing the receipt would use --
        # Database's sqlite3 connection is bound to the thread that
        # opened it, so it must be opened (and closed) HERE, inside
        # this thread.
        other_database = Database.open(database.path)
        other_verifier = Verifier(
            other_database,
            events=EventStore(other_database),
            state_dir=tmp_path / "state",
            run=other_fake_run,
            now=lambda: NOW,
        )
        with permits.acquire(
            "pytest-full",
            session_id="other-seat",
            command=["uv", "run", "pytest", "-q"],
            timeout_seconds=20,
        ):
            other_holder_acquired.set()
            # Only once the waiting seat has looked for a receipt and
            # found none does this seat produce one -- so the waiter
            # can only ever see it from inside the permit.
            assert first_lookup_done.wait(timeout=20)
            identity = it.build_identity(repo, other_verifier, other_database)
            receipt = other_verifier.run_verified(
                repo, gate_id=it.GATE_ID, command=it.FULL_COMMAND
            )
            it.record_attestation(repo, receipt, identity)
        other_database.close()
        other_released.set()

    other_thread = threading.Thread(target=other_seat)
    other_thread.start()
    assert other_holder_acquired.wait(timeout=10)

    waiting_runner = it.ImpactRunner(
        repo,
        verifier=waiting_verifier,
        database=database,
        permits=permits,
        session_id="waiting-seat",
        run=fake_run,
        now=lambda: NOW,
        full_timeout_seconds=20,
    )

    outcome = waiting_runner.full()
    other_thread.join(timeout=20)

    assert other_released.is_set()
    assert _SignalingVerifier.lookups == 2  # once before, once inside the permit
    assert outcome.reused is True
    assert outcome.waited_for_permit is True
    assert fake_run.calls == []  # the waiting caller never ran the suite itself


# --------------------------------------------------------------------
# plan: dry run only, never executes anything
# --------------------------------------------------------------------


def test_plan_never_invokes_the_run_callable(
    runner: it.ImpactRunner, fake_run: FakeRunner
) -> None:
    runner.plan(["src/hermes_orchestrator/cli.py"])

    assert fake_run.calls == []


def test_plan_reports_impact_selected_when_nothing_is_stale(
    runner: it.ImpactRunner, fake_run: FakeRunner
) -> None:
    _seed(runner, fake_run)

    computed = runner.plan([])

    assert computed.action == "impact-selected"
    assert computed.reasons == ()


# --------------------------------------------------------------------
# REAL pytest-testmon acceptance: a genuinely green full seed, a
# genuinely reduced selection, measured end to end -- no hand-written
# sentinel baseline anywhere in this section.
# --------------------------------------------------------------------


REAL_MODULES = {
    "lane_intent": "def lane():\n    return 1\n",
    "reviews": "def review():\n    return 'review'\n",
    "review_intake": "def intake():\n    return 'intake'\n",
    "review_drift": "def drift():\n    return 'drift'\n",
    "reviewer_fix": "def fix():\n    return 'fix'\n",
    "lead_wakes": "def wake():\n    return 'wake'\n",
}


def build_real_project(root: Path) -> Path:
    """A small, REAL pytest project laid out like this repository, so a
    genuine ``pytest-testmon`` seed and selection can be measured."""

    repo = root / "fixture"
    package = repo / "src" / "hermes_orchestrator"
    package.mkdir(parents=True)
    (repo / "tests").mkdir()
    (package / "migrations").mkdir()
    (package / "migrations" / "0001_init.sql").write_text("CREATE TABLE t(id INT);\n")
    (repo / "config").mkdir()
    (repo / "config" / "policies.yaml").write_text("throughput: {}\n")
    (repo / "prompts").mkdir()
    (repo / "prompts" / "claude-lead.md").write_text("# lead\n")
    (repo / "pyproject.toml").write_text("[project]\nname = 'fixture'\n")
    (repo / ".gitignore").write_text(
        ".testmondata\n.testmon-baseline.json\n.testmon-fullgate.json\n"
        ".testmon-collection.json\n"
        ".pytest_cache/\n__pycache__/\nuv.lock\n"
    )
    (package / "__init__.py").write_text("")
    (repo / "conftest.py").write_text(
        "import pathlib\nimport sys\n\n"
        'sys.path.insert(0, str(pathlib.Path(__file__).parent / "src"))\n'
    )
    for name, body in REAL_MODULES.items():
        (package / f"{name}.py").write_text(body)
        function = body.split("(")[0].removeprefix("def ")
        (repo / "tests" / f"test_{name}.py").write_text(
            f"from hermes_orchestrator.{name} import {function}\n\n\n"
            f"def test_{name}():\n    assert {function}() is not None\n"
        )

    git(repo, "init", "-q")
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "init")
    return repo


class RealPytestRunner:
    """Executes the gate argv for real. ``uv run`` is only a launcher,
    so it is substituted by this interpreter (which is the project venv
    carrying pytest-testmon); the receipt still binds the byte-identical
    authorized command string, and every pytest flag, plugin and
    environment variable under test is genuinely applied."""

    def __init__(self) -> None:
        self.calls: list[list[str]] = []
        self.outputs: list[str] = []
        #: invoked while an authoritative suite run is in flight.
        self.while_running: Any = None

    @property
    def suite_calls(self) -> list[list[str]]:
        """Authoritative suite runs only -- collection probes excluded."""

        return [call for call in self.calls if "--collect-only" not in call]

    def __call__(
        self, argv: list[str], **kwargs: object
    ) -> subprocess.CompletedProcess[str]:
        assert argv[:3] == ["uv", "run", "pytest"]
        self.calls.append(list(argv))
        if self.while_running is not None and "--collect-only" not in argv:
            self.while_running()
        completed = subprocess.run(
            [sys.executable, "-m", "pytest", *argv[3:]],
            cwd=str(kwargs["cwd"]),
            env=kwargs.get("env"),  # type: ignore[arg-type]
            capture_output=True,
            text=True,
            check=False,
        )
        self.outputs.append(completed.stdout + completed.stderr)
        return completed


@pytest.fixture
def real_project(tmp_path: Path) -> Path:
    return build_real_project(tmp_path)


@pytest.fixture
def real_state_dir(tmp_path: Path) -> Path:
    """Laid out exactly as ``hermes-impact --state-dir`` expects, so the
    same evidence is readable through the CLI entry point."""

    state_dir = tmp_path / "impact-state"
    state_dir.mkdir()
    return state_dir


def _build_real_runner(
    real_project: Path,
    real_state_dir: Path,
    *,
    on_permit_acquired: Any = None,
) -> it.ImpactRunner:
    real_run = RealPytestRunner()
    real_database = Database.open(real_state_dir / "state.db")
    verifier = Verifier(
        real_database,
        events=EventStore(real_database),
        state_dir=real_state_dir,
        run=real_run,
        now=lambda: NOW,
    )
    runner = it.ImpactRunner(
        real_project,
        verifier=verifier,
        database=real_database,
        permits=CommandPermits(real_state_dir / "permits"),
        session_id="real-seat",
        run=real_run,
        now=lambda: NOW,
        on_permit_acquired=on_permit_acquired,
    )
    runner.real_run = real_run  # type: ignore[attr-defined]
    runner.real_database = real_database  # type: ignore[attr-defined]
    return runner


@pytest.fixture
def real_runner(
    real_project: Path, real_state_dir: Path
) -> Iterator[it.ImpactRunner]:
    runner = _build_real_runner(real_project, real_state_dir)
    try:
        yield runner
    finally:
        runner.real_database.close()  # type: ignore[attr-defined]


def test_c01_a_genuinely_green_real_seed_produces_a_valid_selection(
    real_runner: it.ImpactRunner, real_project: Path
) -> None:
    """The acceptance measurement, with no substitutions: a real full
    ``pytest`` run under real ``pytest-testmon`` seeds the baseline,
    and the baseline then validates for a genuinely reduced selection."""

    outcome = real_runner.seed()

    assert outcome.seeded is True, outcome.reasons
    assert outcome.receipt.exit_code == 0
    assert outcome.receipt.test_counts == {"passed": len(REAL_MODULES)}
    baseline = it.load_baseline(real_project)
    assert baseline is not None
    assert baseline.receipt_id == outcome.receipt.receipt_id
    # Real coverage, really collected by testmon for every test.
    facts = it.read_coverage_facts(real_project)
    assert facts is not None
    assert facts.test_executions == len(REAL_MODULES)

    assert real_runner.plan([]).action == "impact-selected"


def test_c05_end_to_end_ordinary_change_reports_selection_and_mandatory_coverage(
    real_runner: it.ImpactRunner, real_project: Path
) -> None:
    """The honest end-to-end measurement asked for by C05: one ordinary
    change, through the same validated path the CLI uses, reporting
    both what testmon selected and what the mandatory map added."""

    seed_outcome = real_runner.seed()
    assert seed_outcome.seeded is True, seed_outcome.reasons
    seeded_tests = seed_outcome.receipt.test_counts["passed"]

    # An ordinary, non-blind-spot source change.
    module = real_project / "src" / "hermes_orchestrator" / "lane_intent.py"
    module.write_text("def lane():\n    return 1 + 0\n")

    ordinary = real_runner.impact(["src/hermes_orchestrator/lane_intent.py"])

    assert ordinary.plan.action == "impact-selected"
    assert ordinary.plan.safety_classes == ()
    assert ordinary.testmon is not None
    assert ordinary.testmon.returncode == 0
    # Genuinely reduced: exactly the one test covering the changed
    # module, out of the whole seeded suite.
    assert ordinary.testmon.test_counts["passed"] == 1 < seeded_tests
    assert ordinary.safety is None

    # A change class the mandatory map covers: selection PLUS the
    # mandatory targets, all of which exist in this fixture.
    module.write_text("def lane():\n    return 1\n")
    review = real_project / "src" / "hermes_orchestrator" / "reviews.py"
    review.write_text("def review():\n    return 'reviewed'\n")

    mandatory = real_runner.impact(["src/hermes_orchestrator/reviews.py"])

    assert mandatory.plan.action == "impact-selected"
    assert mandatory.plan.safety_classes == ("review",)
    assert mandatory.safety is not None
    assert mandatory.safety.returncode == 0
    assert mandatory.safety.test_counts["passed"] == len(
        mandatory.plan.safety_test_files
    )


def test_c05_the_cli_path_reports_the_same_decision_it_executes(
    real_runner: it.ImpactRunner,
    real_project: Path,
    real_state_dir: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The measurement above is reported honestly by the CLI itself:
    `hermes-impact plan` over the same evidence, through the same
    ``_build_runner`` path a seat uses, decides identically."""

    assert real_runner.seed().seeded is True
    review = real_project / "src" / "hermes_orchestrator" / "reviews.py"
    review.write_text("def review():\n    return 'reviewed'\n")
    # Measure this state's collection once through the EXECUTION path
    # (the CLI would do the same, via `impact`, by invoking
    # `uv run pytest --collect-only`, which no temp fixture can
    # provide) -- `plan` itself is dry and no longer measures anything
    # (INFRA-315 third review round, C04); the CLI then decides from
    # the recorded evidence, which is the point under test.
    _measure(real_runner)
    assert real_runner.plan(["src/hermes_orchestrator/reviews.py"]).action == (
        "impact-selected"
    )

    code = it.main(
        [
            "--repo-root",
            str(real_project),
            "--state-dir",
            str(real_state_dir),
            "--json",
            "plan",
            "--changed",
            "src/hermes_orchestrator/reviews.py",
        ]
    )

    assert code == 0
    reported = json.loads(capsys.readouterr().out)
    assert reported["action"] == "impact-selected"
    assert reported["safety_classes"] == ["review"]
    assert reported["changed"] == ["src/hermes_orchestrator/reviews.py"]


# --------------------------------------------------------------------
# Round 2: coverage identity, effective configuration, one suite per
# SHA across entry points, and the effective collected-node identity.
# All four are measured on the REAL pytest-testmon fixture project.
# --------------------------------------------------------------------


PARAMETRIZED_TEST = """import pytest

CASES = [1]


@pytest.mark.parametrize("case", CASES)
def test_cases(case):
    assert case
"""


def _replace_coverage_test_names(project: Path) -> None:
    """Swap every recorded test identity for a foreign one, keeping the
    environment metadata and the row count byte-identical -- exactly the
    substitution a stale or someone else's coverage database would make
    invisible to an environment-and-count check."""

    connection = sqlite3.connect(project / it.TESTMON_DATA_FILENAME)
    try:
        connection.execute(
            "UPDATE test_execution SET test_name = "
            "'other/test_foreign.py::test_' || id"
        )
        connection.commit()
    finally:
        connection.close()


def test_r2_c01_foreign_coverage_with_identical_environment_forces_full(
    real_runner: it.ImpactRunner, real_project: Path
) -> None:
    assert real_runner.seed().seeded is True
    assert real_runner.plan([]).action == "impact-selected"

    before = it.read_coverage_facts(real_project)
    assert before is not None
    _replace_coverage_test_names(real_project)
    after = it.read_coverage_facts(real_project)
    assert after is not None
    # Same environment, same count: only the identities moved.
    assert after.environment_digest == before.environment_digest
    assert after.test_executions == before.test_executions

    plan = real_runner.plan([])

    assert plan.action == "full-suite"
    assert any("coverage evidence" in reason for reason in plan.reasons)


def test_r2_c01_legitimate_selective_updates_stay_selectable(
    real_runner: it.ImpactRunner, real_project: Path
) -> None:
    """testmon rewrites its own records on every selective run; that
    must not be mistaken for replaced coverage."""

    assert real_runner.seed().seeded is True
    module = real_project / "src" / "hermes_orchestrator" / "lane_intent.py"
    module.write_text("def lane():\n    return 1 + 0\n")

    outcome = real_runner.impact(["src/hermes_orchestrator/lane_intent.py"])
    assert outcome.plan.action == "impact-selected"
    assert outcome.testmon is not None and outcome.testmon.returncode == 0

    assert real_runner.plan(["src/hermes_orchestrator/lane_intent.py"]).action == (
        "impact-selected"
    )


# --------------------------------------------------------------------
# Round 3: coverage provenance bound to the authoritative run (C01),
# completeness bound to actual execution (C02), and collection
# freshness for ignored/generated inputs with a purely-observational
# dry `plan` (C04). All measured on the REAL pytest-testmon fixture.
# --------------------------------------------------------------------


def _rename_coverage_test_functions(project: Path, suffix: str = "_foreign") -> None:
    """Append ``suffix`` to every recorded test's FUNCTION name while
    leaving its file path untouched -- unlike
    ``_replace_coverage_test_names`` (round 2), this substitution keeps
    every recorded test's file inside ``identity.test_files``, so the
    "foreign test files" check alone cannot see it; only a provenance
    check bound to the actual recorded identities can (INFRA-315 third
    review round, C01)."""

    connection = sqlite3.connect(project / it.TESTMON_DATA_FILENAME)
    try:
        rows = connection.execute("SELECT id, test_name FROM test_execution").fetchall()
        for row_id, test_name in rows:
            file_part, _, rest = test_name.partition("::")
            connection.execute(
                "UPDATE test_execution SET test_name = ? WHERE id = ?",
                (f"{file_part}::{rest}{suffix}", row_id),
            )
        connection.commit()
    finally:
        connection.close()


def test_r3_c01_seed_readopts_rejected_foreign_names(
    real_runner: it.ImpactRunner, real_project: Path
) -> None:
    """Required test (a): seed, replace recorded test names within
    existing test-file paths, then seed again -- the rejected database
    must not become selectable through reused evidence without valid
    provenance."""

    first = real_runner.seed()
    assert first.seeded is True

    _rename_coverage_test_functions(real_project)
    plan = real_runner.plan([])
    assert plan.action == "full-suite"
    assert any("coverage evidence" in reason for reason in plan.reasons)

    # seed() must neither silently re-adopt the tampered database (the
    # bug: `reused=True`, no second suite, plan flips back to
    # impact-selected) nor leave it in place -- it regenerates.
    second = real_runner.seed()

    assert second.seeded is True
    assert second.reused is False
    assert len(real_runner.real_run.suite_calls) == 2  # type: ignore[attr-defined]

    facts = it.read_coverage_facts(real_project)
    baseline = it.load_baseline(real_project)
    assert facts is not None and baseline is not None
    assert baseline.coverage_tests_digest == facts.tests_digest
    assert baseline.coverage_provenance_digest == facts.provenance_digest
    assert real_runner.plan([]).action == "impact-selected"


def _rotate_coverage_dependency_data(project: Path) -> None:
    """Rotate every fingerprint's ``fsha`` among the OTHER recorded
    fingerprints: every value stays a real, previously-written fsha
    (nothing is corrupted), but each is now paired with the wrong
    test's dependency data -- same names, same environment, same row
    count, out-of-band (no execution this module witnessed produced
    it)."""

    connection = sqlite3.connect(project / it.TESTMON_DATA_FILENAME)
    try:
        rows = connection.execute(
            "SELECT id, fsha FROM file_fp ORDER BY id"
        ).fetchall()
        ids = [row[0] for row in rows]
        fshas = [row[1] for row in rows]
        rotated = [*fshas[1:], fshas[0]]
        connection.executemany(
            "UPDATE file_fp SET fsha = ? WHERE id = ?",
            list(zip(rotated, ids, strict=True)),
        )
        connection.commit()
    finally:
        connection.close()


def test_r3_c01_reused_receipt_cannot_adopt_replaced_dependency_coverage(
    real_runner: it.ImpactRunner, real_project: Path
) -> None:
    """Required test (b): coverage replacement retaining names,
    environment and count, but changing the per-test dependency
    ("fingerprint") data, must not pass as the authoritative seed via
    receipt reuse."""

    first = real_runner.seed()
    assert first.seeded is True
    before = it.read_coverage_facts(real_project)
    assert before is not None

    _rotate_coverage_dependency_data(real_project)

    after = it.read_coverage_facts(real_project)
    assert after is not None
    assert after.tests_digest == before.tests_digest
    assert after.test_executions == before.test_executions
    assert after.environment_digest == before.environment_digest
    assert after.provenance_digest != before.provenance_digest

    second = real_runner.seed()

    assert second.seeded is True
    assert second.reused is False
    assert len(real_runner.real_run.suite_calls) == 2  # type: ignore[attr-defined]


# --------------------------------------------------------------------
# Round 4: coverage provenance bound in the SELECTION path (C01),
# seed() requiring proven execution before publication (C02), and
# ignored/generated inputs bound beyond tests/ (C04).
# --------------------------------------------------------------------


def test_r4_c01_changed_dependency_coverage_remains_selectable(
    real_runner: it.ImpactRunner, real_project: Path
) -> None:
    """Required test (a): seed, replace dependency/fingerprint data
    while retaining names/environment/count, then call plan and impact
    WITHOUT reseeding -- replacement coverage is rejected rather than
    selected. (Named after Sol's isolated probe,
    ``test_changed_dependency_coverage_remains_selectable``, which
    showed the opposite -- ``plan([])`` staying ``impact-selected``.)"""

    outcome = real_runner.seed()
    assert outcome.seeded is True

    _rotate_coverage_dependency_data(real_project)

    plan = real_runner.plan([])
    assert plan.action == "full-suite"
    assert any(
        "dependency/fingerprint data" in reason for reason in plan.reasons
    )

    impacted = real_runner.impact([])
    assert impacted.plan.action == "full-suite"
    assert impacted.full is not None
    # impact() fell back to full() rather than trusting the tampered
    # coverage for SELECTION -- full()'s own evidence (the receipt +
    # attestation) is a separate, still-valid claim untouched by the
    # tamper, so it is correctly reused rather than rerun.
    assert impacted.full.reused is True
    assert len(real_runner.real_run.suite_calls) == 1  # type: ignore[attr-defined]


def test_r4_c01_supported_selective_execution_advances_provenance(
    real_runner: it.ImpactRunner, real_project: Path
) -> None:
    """Required test (b): a legitimate supported selective execution
    (this module's own ``impact()``) updates its provenance through a
    proven transition and remains selectable; direct out-of-band
    replacement does not."""

    assert real_runner.seed().seeded is True
    baseline_before = it.load_baseline(real_project)
    assert baseline_before is not None

    module = real_project / "src" / "hermes_orchestrator" / "lane_intent.py"
    module.write_text("def lane():\n    return 1 + 0\n")

    outcome = real_runner.impact(["src/hermes_orchestrator/lane_intent.py"])
    assert outcome.plan.action == "impact-selected"
    assert outcome.testmon is not None and outcome.testmon.returncode == 0

    # The witnessed selective run advanced the RECORDED provenance --
    # not by exempting the change, but by proving it through custody.
    baseline_after = it.load_baseline(real_project)
    assert baseline_after is not None
    facts = it.read_coverage_facts(real_project)
    assert facts is not None
    assert baseline_after.coverage_provenance_digest == facts.provenance_digest
    assert baseline_after.coverage_provenance_digest != (
        baseline_before.coverage_provenance_digest
    )
    assert real_runner.plan(["src/hermes_orchestrator/lane_intent.py"]).action == (
        "impact-selected"
    )

    # A direct, out-of-band replacement of that same (now current)
    # provenance is never selectable, whatever it contains.
    _rotate_coverage_dependency_data(real_project)
    plan = real_runner.plan(["src/hermes_orchestrator/lane_intent.py"])
    assert plan.action == "full-suite"
    assert any(
        "dependency/fingerprint data" in reason for reason in plan.reasons
    )


# --------------------------------------------------------------------
# Round 5: coverage provenance revalidated under the SAME custody that
# runs the selector and publishes (impact()'s permit wait), and the
# same witnessed-transition discipline extended to focused().
# --------------------------------------------------------------------


def _delete_dependency_links(project: Path, test_name_prefix: str) -> None:
    """Remove every dependency/fingerprint link testmon recorded for
    tests whose name starts with ``test_name_prefix`` -- names,
    environment and the test_execution row COUNT are all untouched;
    only what those tests depend on is gone, out of band."""

    connection = sqlite3.connect(project / it.TESTMON_DATA_FILENAME)
    try:
        connection.execute(
            "DELETE FROM test_execution_file_fp WHERE test_execution_id IN "
            "(SELECT id FROM test_execution WHERE test_name LIKE ?)",
            (f"{test_name_prefix}%",),
        )
        connection.commit()
    finally:
        connection.close()


def test_r5_c01_permit_wait_replacement_gets_blessed(
    real_project: Path, real_state_dir: Path
) -> None:
    """Required test (a): a deterministic permit-wait boundary replaces
    dependency links (preserving names/environment/count) exactly when
    the permit is acquired -- the waiting ``impact()`` call must not
    select or bless the replacement, including the untouched
    ``lead_wakes`` test whose severed links would otherwise survive
    its selected run untouched (testmon would not have rerun it)."""

    setup_runner = _build_real_runner(real_project, real_state_dir)
    try:
        assert setup_runner.seed().seeded is True
        module = real_project / "src" / "hermes_orchestrator" / "lane_intent.py"
        module.write_text("def lane():\n    return 1 + 0\n")
        # Prove collection for this new (dirty) state through the
        # execution path first, so the ONLY permit `impact()` below
        # actually acquires is the revalidation-and-selector one this
        # correction targets -- not an incidental collection-measuring
        # one first.
        _measure(setup_runner)
    finally:
        setup_runner.real_database.close()  # type: ignore[attr-defined]

    before = it.read_coverage_facts(real_project)
    baseline_before = it.load_baseline(real_project)
    assert before is not None and baseline_before is not None

    tampered_facts: list[Any] = [None]

    def _tamper_at_permit_acquisition() -> None:
        if tampered_facts[0] is not None:
            return
        _delete_dependency_links(real_project, "tests/test_lead_wakes.py::")
        # Captured RIGHT HERE -- the exact moment the permit is
        # acquired -- rather than inferred from timing around the
        # (black-box, possibly-falls-back-to-full) `impact()` call
        # below, which may itself rewrite `.testmondata` again before
        # returning.
        tampered_facts[0] = it.read_coverage_facts(real_project)

    runner = _build_real_runner(
        real_project, real_state_dir, on_permit_acquired=_tamper_at_permit_acquisition
    )
    try:
        outcome = runner.impact(["src/hermes_orchestrator/lane_intent.py"])
    finally:
        runner.real_database.close()  # type: ignore[attr-defined]

    tampered = tampered_facts[0]
    assert tampered is not None
    # Preserved, exactly as the reviewed attack shape requires.
    assert tampered.tests_digest == before.tests_digest
    assert tampered.environment_digest == before.environment_digest
    assert tampered.test_executions == before.test_executions
    # Moved -- this is the replacement `_advance_baseline_provenance`
    # must never bless.
    assert tampered.provenance_digest != before.provenance_digest

    # Revalidated under the permit: never selected, never blessed.
    assert outcome.plan.action == "full-suite"
    assert outcome.testmon is None
    assert outcome.safety is None
    assert outcome.full is not None
    baseline_after = it.load_baseline(real_project)
    assert baseline_after is not None
    assert baseline_after.coverage_provenance_digest != tampered.provenance_digest

    # The full-suite fallback genuinely re-ran everything (including
    # lead_wakes) and re-established a valid, selectable baseline.
    recovery_runner = _build_real_runner(real_project, real_state_dir)
    try:
        assert recovery_runner.plan(
            ["src/hermes_orchestrator/lane_intent.py"]
        ).action == "impact-selected"
    finally:
        recovery_runner.real_database.close()  # type: ignore[attr-defined]


def test_r5_c01_focused_update_preserves_impact_selection(
    real_runner: it.ImpactRunner, real_project: Path
) -> None:
    """Required test (b): a valid seed plus an ordinary source change
    followed by a successful ``focused(test_file)`` then ``impact``
    retains safe selection rather than forcing a new full suite solely
    because the focused run's own coverage update went unrecorded."""

    assert real_runner.seed().seeded is True
    module = real_project / "src" / "hermes_orchestrator" / "lane_intent.py"
    module.write_text("def lane():\n    return 1 + 0\n")

    focused_run = real_runner.focused("tests/test_lane_intent.py")
    assert focused_run.returncode == 0

    outcome = real_runner.impact(["src/hermes_orchestrator/lane_intent.py"])

    assert outcome.plan.action == "impact-selected"
    assert outcome.full is None
    assert outcome.testmon is not None and outcome.testmon.returncode == 0


def test_r5_c01_focused_from_untrusted_coverage_does_not_bless_it(
    real_runner: it.ImpactRunner, real_project: Path
) -> None:
    """Required test (c), first half: focused execution starting from
    already-untrusted coverage must not bless it."""

    assert real_runner.seed().seeded is True
    baseline_before = it.load_baseline(real_project)
    assert baseline_before is not None

    _rotate_coverage_dependency_data(real_project)

    focused_run = real_runner.focused("tests/test_lane_intent.py")
    assert focused_run.returncode == 0

    baseline_after = it.load_baseline(real_project)
    assert baseline_after is not None
    assert baseline_after.coverage_provenance_digest == (
        baseline_before.coverage_provenance_digest
    )

    plan = real_runner.plan([])
    assert plan.action == "full-suite"
    assert any("dependency/fingerprint data" in reason for reason in plan.reasons)


def test_r5_c01_unchanged_trusted_and_ordinary_impact_transitions_remain_valid(
    real_runner: it.ImpactRunner, real_project: Path
) -> None:
    """Required test (c), second half: unchanged trusted coverage and
    an ordinary, uninterrupted ``impact`` transition both remain
    valid."""

    assert real_runner.seed().seeded is True
    assert real_runner.plan([]).action == "impact-selected"

    module = real_project / "src" / "hermes_orchestrator" / "lane_intent.py"
    module.write_text("def lane():\n    return 1 + 0\n")

    outcome = real_runner.impact(["src/hermes_orchestrator/lane_intent.py"])

    assert outcome.plan.action == "impact-selected"
    assert outcome.full is None
    assert outcome.testmon is not None and outcome.testmon.returncode == 0
    assert real_runner.plan(["src/hermes_orchestrator/lane_intent.py"]).action == (
        "impact-selected"
    )


def test_r2_c02_tracked_config_narrowing_cannot_attest_a_full_gate(
    real_runner: it.ImpactRunner, real_project: Path
) -> None:
    """A tracked ``addopts`` that deselects most of the suite makes the
    authorized command's text a lie about what ran."""

    (real_project / "pyproject.toml").write_text(
        "[project]\nname = 'fixture'\n\n"
        "[tool.pytest.ini_options]\n"
        'addopts = "-k test_lane_intent"\n'
    )
    git(real_project, "add", "pyproject.toml")
    git(real_project, "commit", "-qm", "narrow the suite")

    with pytest.raises(it.GateRefused, match="narrows"):
        real_runner.full()

    assert it.load_attestations(real_project) == {}
    assert real_runner.real_run.suite_calls == []  # type: ignore[attr-defined]


def test_r2_c02_testpaths_narrowing_cannot_attest_a_full_gate(
    real_runner: it.ImpactRunner, real_project: Path
) -> None:
    (real_project / "pyproject.toml").write_text(
        "[project]\nname = 'fixture'\n\n"
        "[tool.pytest.ini_options]\n"
        'testpaths = ["tests/test_reviews.py"]\n'
    )
    git(real_project, "add", "pyproject.toml")
    git(real_project, "commit", "-qm", "narrow testpaths")

    with pytest.raises(it.GateRefused, match="narrows"):
        real_runner.full()

    assert it.load_attestations(real_project) == {}


def test_r2_c02_a_real_non_narrowed_fixture_still_attests_and_reuses(
    real_runner: it.ImpactRunner, real_project: Path
) -> None:
    first = real_runner.full()

    assert first.attested is True
    assert first.reused is False
    assert first.receipt.test_counts["passed"] == len(REAL_MODULES)

    second = real_runner.full()

    assert second.reused is True
    assert second.receipt.receipt_id == first.receipt.receipt_id
    assert len(real_runner.real_run.suite_calls) == 1  # type: ignore[attr-defined]


def test_r3_c02_execution_narrowed_after_full_collection_cannot_attest(
    real_runner: it.ImpactRunner, real_project: Path
) -> None:
    """Required test (a): a tracked collection policy that exposes the
    full set at collect-only but deselects nodes during execution
    cannot mint reusable full-suite success."""

    conftest = real_project / "conftest.py"
    conftest.write_text(
        conftest.read_text()
        + "\n\n"
        "def pytest_collection_modifyitems(config, items):\n"
        "    if config.option.collectonly:\n"
        "        return\n"
        "    keep = items[:1]\n"
        "    deselected = items[1:]\n"
        "    config.hook.pytest_deselected(items=deselected)\n"
        "    items[:] = keep\n"
    )
    git(real_project, "add", "conftest.py")
    git(real_project, "commit", "-qm", "narrow execution only, not collection")

    outcome = real_runner.full()

    # Both collect-only probes see every node (the hook no-ops for
    # them), so this is never refused up front; only one node actually
    # executes, so it must never be blessed as a full-suite success.
    assert outcome.attested is False
    assert it.load_attestations(real_project) == {}

    again = real_runner.full()

    assert again.attested is False
    assert again.reused is False
    assert len(real_runner.real_run.suite_calls) == 2  # type: ignore[attr-defined]


def test_r3_c02_a_complete_run_with_skip_and_xfail_still_attests(
    real_runner: it.ImpactRunner, real_project: Path
) -> None:
    """Required test (b): a genuinely complete authoritative run still
    attests and reuses, with skip/xfail handled explicitly rather than
    requiring every node to pass."""

    extra = real_project / "tests" / "test_skip_xfail.py"
    extra.write_text(
        "import pytest\n\n\n"
        "@pytest.mark.skip(reason='demo')\n"
        "def test_skipped():\n    assert True\n\n\n"
        "@pytest.mark.xfail(reason='demo')\n"
        "def test_expected_failure():\n    assert False\n"
    )
    git(real_project, "add", "tests/test_skip_xfail.py")
    git(real_project, "commit", "-qm", "add skip/xfail tests")

    outcome = real_runner.full()

    assert outcome.attested is True, it.load_attestations(real_project)
    assert outcome.reused is False
    assert outcome.receipt.test_counts["passed"] == len(REAL_MODULES)

    again = real_runner.full()

    assert again.reused is True
    assert again.receipt.receipt_id == outcome.receipt.receipt_id
    assert len(real_runner.real_run.suite_calls) == 1  # type: ignore[attr-defined]


def _add_narrowing_execution_hook(project: Path) -> None:
    """A tracked ``pytest_collection_modifyitems`` hook that no-ops for
    either collect-only probe (so nothing looks narrowed BEFORE the
    authoritative run) but deselects all but one node during real
    execution."""

    conftest = project / "conftest.py"
    conftest.write_text(
        conftest.read_text()
        + "\n\n"
        "def pytest_collection_modifyitems(config, items):\n"
        "    if config.option.collectonly:\n"
        "        return\n"
        "    keep = items[:1]\n"
        "    deselected = items[1:]\n"
        "    config.hook.pytest_deselected(items=deselected)\n"
        "    items[:] = keep\n"
    )
    git(project, "add", "conftest.py")
    git(project, "commit", "-qm", "narrow execution only, not collection")


def test_r4_c02_narrowed_seed_publishes_no_selectable_baseline(
    real_runner: it.ImpactRunner, real_project: Path
) -> None:
    """Required test (a): seed with a tracked hook that shows six nodes
    to collection but executes only one -- seeded=False, no usable
    baseline, and plan cannot select; a repeat seed cannot reuse the
    rejected evidence."""

    _add_narrowing_execution_hook(real_project)

    outcome = real_runner.seed()

    assert outcome.seeded is False
    assert any("execution" in reason for reason in outcome.reasons)
    assert it.load_baseline(real_project) is None
    assert it.load_attestations(real_project) == {}

    plan = real_runner.plan([])
    assert plan.action == "full-suite"

    again = real_runner.seed()

    assert again.seeded is False
    assert len(real_runner.real_run.suite_calls) == 2  # type: ignore[attr-defined]


def test_r4_c02_a_complete_seed_with_skip_and_xfail_publishes_and_reuses(
    real_runner: it.ImpactRunner, real_project: Path
) -> None:
    """Required test (b): a complete seed, including legitimate
    skip/xfail outcomes, still publishes and supports ordinary
    full/seed reuse."""

    extra = real_project / "tests" / "test_skip_xfail.py"
    extra.write_text(
        "import pytest\n\n\n"
        "@pytest.mark.skip(reason='demo')\n"
        "def test_skipped():\n    assert True\n\n\n"
        "@pytest.mark.xfail(reason='demo')\n"
        "def test_expected_failure():\n    assert False\n"
    )
    git(real_project, "add", "tests/test_skip_xfail.py")
    git(real_project, "commit", "-qm", "add skip/xfail tests")

    outcome = real_runner.seed()

    assert outcome.seeded is True, outcome.reasons
    assert it.load_baseline(real_project) is not None
    assert real_runner.plan([]).action == "impact-selected"

    reseeded = real_runner.seed()
    assert reseeded.seeded is True
    assert reseeded.reused is True

    full_outcome = real_runner.full()
    assert full_outcome.reused is True
    assert full_outcome.receipt.receipt_id == outcome.receipt.receipt_id
    assert len(real_runner.real_run.suite_calls) == 1  # type: ignore[attr-defined]


def test_r2_c03_full_then_seed_runs_one_authoritative_suite(
    real_runner: it.ImpactRunner, real_project: Path
) -> None:
    """The gate collects the baseline as it runs, so the seed that
    follows at the same unchanged SHA adopts that evidence."""

    outcome = real_runner.full()
    assert outcome.attested is True

    seeded = real_runner.seed()

    assert seeded.seeded is True
    assert seeded.reused is True
    assert seeded.receipt.receipt_id == outcome.receipt.receipt_id
    assert len(real_runner.real_run.suite_calls) == 1  # type: ignore[attr-defined]
    assert real_runner.plan([]).action == "impact-selected"


def test_r2_c03_seed_then_full_still_runs_one_authoritative_suite(
    real_runner: it.ImpactRunner, real_project: Path
) -> None:
    seeded = real_runner.seed()
    assert seeded.seeded is True

    outcome = real_runner.full()

    assert outcome.reused is True
    assert outcome.receipt.receipt_id == seeded.receipt.receipt_id
    assert len(real_runner.real_run.suite_calls) == 1  # type: ignore[attr-defined]


def test_r2_c03_a_repeated_seed_still_reuses(
    real_runner: it.ImpactRunner, real_project: Path
) -> None:
    assert real_runner.seed().seeded is True

    again = real_runner.seed()

    assert again.seeded is True
    assert again.reused is True
    assert len(real_runner.real_run.suite_calls) == 1  # type: ignore[attr-defined]


def test_r2_c03_a_concurrent_full_before_seed_runs_one_authoritative_suite(
    real_project: Path, real_state_dir: Path, tmp_path: Path
) -> None:
    full_running = threading.Event()
    seed_may_proceed = threading.Event()
    failures: list[BaseException] = []

    def gate_seat() -> None:
        database = Database.open(real_state_dir / "state.db")
        real_run = RealPytestRunner()
        real_run.while_running = lambda: (
            full_running.set(),
            seed_may_proceed.wait(timeout=30),
        )
        runner = it.ImpactRunner(
            real_project,
            verifier=Verifier(
                database,
                events=EventStore(database),
                state_dir=real_state_dir,
                run=real_run,
                now=lambda: NOW,
            ),
            database=database,
            permits=CommandPermits(real_state_dir / "permits"),
            session_id="gate-seat",
            run=real_run,
            now=lambda: NOW,
            full_timeout_seconds=30,
        )
        try:
            assert runner.full().attested is True
            assert len(real_run.suite_calls) == 1
        except BaseException as error:  # pragma: no cover - reported below
            failures.append(error)
        finally:
            database.close()

    thread = threading.Thread(target=gate_seat)
    thread.start()
    assert full_running.wait(timeout=30)

    seeding_database = Database.open(real_state_dir / "state.db")
    seeding_run = RealPytestRunner()
    seeding_runner = it.ImpactRunner(
        real_project,
        verifier=Verifier(
            seeding_database,
            events=EventStore(seeding_database),
            state_dir=real_state_dir,
            run=seeding_run,
            now=lambda: NOW,
        ),
        database=seeding_database,
        permits=CommandPermits(real_state_dir / "permits"),
        session_id="seeding-seat",
        run=seeding_run,
        now=lambda: NOW,
        full_timeout_seconds=30,
    )
    try:
        seed_may_proceed.set()
        outcome = seeding_runner.seed()
    finally:
        thread.join(timeout=30)
        seeding_database.close()

    assert failures == []
    assert outcome.seeded is True
    assert outcome.reused is True
    # The seeding seat never ran an authoritative suite of its own.
    assert seeding_run.suite_calls == []


def _seed_with_parametrized_file(runner: it.ImpactRunner, project: Path) -> None:
    (project / "tests" / "test_cases.py").write_text(PARAMETRIZED_TEST)
    git(project, "add", "tests/test_cases.py")
    git(project, "commit", "-qm", "parametrized cases")
    outcome = runner.seed()
    assert outcome.seeded is True, outcome.reasons


def test_r2_c04_parameter_values_from_a_module_constant_change_collection(
    real_runner: it.ImpactRunner, real_project: Path
) -> None:
    """The decorator source is identical; only the constant it names
    moved, and with it the set of nodes pytest actually collects."""

    _seed_with_parametrized_file(real_runner, real_project)
    assert real_runner.plan([]).action == "impact-selected"

    cases = real_project / "tests" / "test_cases.py"
    cases.write_text(PARAMETRIZED_TEST.replace("CASES = [1]", "CASES = [1, 2]"))
    git(real_project, "add", "tests/test_cases.py")
    git(real_project, "commit", "-qm", "another case")

    plan = real_runner.plan([])

    assert plan.action == "full-suite"
    assert any("collected-node identity" in reason for reason in plan.reasons)


def test_r2_c04_an_unchanged_provable_collection_still_selects(
    real_runner: it.ImpactRunner, real_project: Path
) -> None:
    _seed_with_parametrized_file(real_runner, real_project)

    module = real_project / "src" / "hermes_orchestrator" / "lane_intent.py"
    module.write_text("def lane():\n    return 1 + 0\n")
    # Required test (c), C04: an explicit measurement under the
    # execution path still permits selection for unchanged, proven
    # inputs -- `plan` itself would otherwise see this new (dirty)
    # state as UNMEASURED and fail closed to FULL.
    _measure(real_runner)

    plan = real_runner.plan(["src/hermes_orchestrator/lane_intent.py"])

    assert plan.action == "impact-selected"
    assert plan.reasons == ()


def test_r3_c04_ignored_generated_parameter_source_cannot_reuse_old_collection(
    real_runner: it.ImpactRunner, real_project: Path
) -> None:
    """Required test (a): an ignored/generated parameter source adds a
    collected node without tracked changes -- planning cannot reuse the
    old node identity to select."""

    (real_project / ".gitignore").write_text(
        (real_project / ".gitignore").read_text() + "tests/cases.txt\n"
    )
    (real_project / "tests" / "cases.txt").write_text("1\n")
    (real_project / "tests" / "test_generated_cases.py").write_text(
        "import pathlib\n\nimport pytest\n\n"
        "CASES = [\n"
        "    int(line)\n"
        "    for line in (pathlib.Path(__file__).parent / 'cases.txt')\n"
        "    .read_text()\n"
        "    .split()\n"
        "]\n\n\n"
        '@pytest.mark.parametrize("case", CASES)\n'
        "def test_case(case):\n    assert case\n"
    )
    git(real_project, "add", ".gitignore", "tests/test_generated_cases.py")
    git(real_project, "commit", "-qm", "add a generated-parameter test")

    outcome = real_runner.seed()
    assert outcome.seeded is True, outcome.reasons
    assert real_runner.plan([]).action == "impact-selected"

    # No tracked change at all: only the ignored parameter source.
    (real_project / "tests" / "cases.txt").write_text("1\n2\n")

    plan = real_runner.plan([])

    assert plan.action == "full-suite"
    assert any("collected-node identity" in reason for reason in plan.reasons)

    # The execution path proves it: a fresh measurement really does
    # see the new node, and selection resumes once it is proven.
    _measure(real_runner)
    reproven = real_runner.plan([])
    assert reproven.action == "full-suite"
    assert any(
        "stale baseline: collected-node identity changed" in reason
        for reason in reproven.reasons
    )


def test_r4_c04_root_level_ignored_parameters_keep_cached_collection(
    real_runner: it.ImpactRunner, real_project: Path
) -> None:
    """Required test (a): the ORIGINAL ignored root-level ``cases.txt``
    parametrization (the exact location Sol's isolated probe used, and
    the round-3 fix did not cover since it moved the source under
    ``tests/``) gains a node with no tracked change -- plan and impact
    cannot trust the prior cached node identity."""

    (real_project / ".gitignore").write_text(
        (real_project / ".gitignore").read_text() + "cases.txt\n"
    )
    (real_project / "cases.txt").write_text("1\n")
    (real_project / "tests" / "test_root_generated_cases.py").write_text(
        "import pathlib\n\nimport pytest\n\n"
        "ROOT = pathlib.Path(__file__).resolve().parents[1]\n"
        "CASES = [int(line) for line in (ROOT / 'cases.txt').read_text().split()]\n"
        "\n\n"
        '@pytest.mark.parametrize("case", CASES)\n'
        "def test_case(case):\n    assert case\n"
    )
    git(real_project, "add", ".gitignore", "tests/test_root_generated_cases.py")
    git(real_project, "commit", "-qm", "add a root-level generated-parameter test")

    outcome = real_runner.seed()
    assert outcome.seeded is True, outcome.reasons
    assert real_runner.plan([]).action == "impact-selected"

    # No tracked change at all: only the ignored ROOT-level cases.txt.
    (real_project / "cases.txt").write_text("1\n2\n")

    plan = real_runner.plan([])
    assert plan.action == "full-suite"
    assert any("collected-node identity" in reason for reason in plan.reasons)

    impacted = real_runner.impact([])
    assert impacted.plan.action == "full-suite"
    assert impacted.full is not None


def test_r4_c04_generated_input_outside_tests_gets_fail_closed_treatment(
    real_runner: it.ImpactRunner, real_project: Path
) -> None:
    """Required test (b): an ignored generated input outside
    ``tests/``, such as ``build/cases.json``, receives the same
    fail-closed treatment; unchanged proven inputs remain usable."""

    (real_project / ".gitignore").write_text(
        (real_project / ".gitignore").read_text() + "build/\n"
    )
    (real_project / "build").mkdir()
    (real_project / "build" / "cases.json").write_text("[1]\n")
    (real_project / "tests" / "test_build_generated_cases.py").write_text(
        "import json\nimport pathlib\n\nimport pytest\n\n"
        "ROOT = pathlib.Path(__file__).resolve().parents[1]\n"
        "CASES = json.loads((ROOT / 'build' / 'cases.json').read_text())\n\n\n"
        '@pytest.mark.parametrize("case", CASES)\n'
        "def test_case(case):\n    assert case\n"
    )
    git(real_project, "add", ".gitignore", "tests/test_build_generated_cases.py")
    git(real_project, "commit", "-qm", "add a build-generated-parameter test")

    outcome = real_runner.seed()
    assert outcome.seeded is True, outcome.reasons

    # Unchanged proven inputs remain usable.
    assert real_runner.plan([]).action == "impact-selected"

    # No tracked change at all: only the ignored build/cases.json.
    (real_project / "build" / "cases.json").write_text("[1, 2]\n")

    plan = real_runner.plan([])
    assert plan.action == "full-suite"
    assert any("collected-node identity" in reason for reason in plan.reasons)


def test_r3_c04_dry_plan_never_executes_or_writes_collection_cache(
    runner: it.ImpactRunner, fake_run: FakeRunner, repo: Path
) -> None:
    """Required test (b) [round 3] / (c) [round 4]: a dry-plan cache
    miss launches no pytest/import/hook execution and writes no
    collection cache -- checked against every subprocess call
    `FakeRunner` records, collection calls included, not just the
    authoritative-run ones. Also covers the round-4 widened,
    whole-repository ignored-file scan: it is a plain ``git`` call
    ``plan`` already made before (via ``relevant_untracked``), never
    routed through the injected ``run`` callable, so a root-level or
    ``build/``-level ignored file changes nothing about this
    guarantee."""

    (repo / "cases.txt").write_text("1\n")
    (repo / "build").mkdir()
    (repo / "build" / "cases.json").write_text("[1]\n")
    (repo / ".gitignore").write_text("cases.txt\nbuild/\n")

    plan = runner.plan([])

    assert plan.action == "full-suite"
    assert any("baseline missing" in reason for reason in plan.reasons)
    assert fake_run.calls == []
    assert fake_run.collect_calls == []
    assert not (repo / it.COLLECTION_FILENAME).exists()

    # A baseline now exists, but for an OLDER state: a dirty change
    # moves to a new, as-yet-unmeasured state, and dry `plan` must
    # report that honestly -- never by measuring it itself.
    _seed(runner, fake_run)
    fake_run.calls.clear()
    fake_run.collect_calls.clear()
    (repo / "src" / "hermes_orchestrator" / "lane_intent.py").write_text(
        "def lane():\n    return 2\n"
    )

    plan = runner.plan(["src/hermes_orchestrator/lane_intent.py"])

    assert plan.action == "full-suite"
    assert any(
        "collected-node identity not measured for this state" in reason
        for reason in plan.reasons
    )
    assert fake_run.calls == []
    assert fake_run.collect_calls == []

    # And once more for a state whose ONLY change is one of those
    # root-/build-level ignored files -- the exact round-4 scenario --
    # still without ever touching the injected `run` callable.
    fake_run.calls.clear()
    fake_run.collect_calls.clear()
    (repo / "src" / "hermes_orchestrator" / "lane_intent.py").write_text(
        "def lane():\n    return 1\n"
    )
    (repo / "cases.txt").write_text("1\n2\n")

    plan = runner.plan([])

    assert plan.action == "full-suite"
    assert fake_run.calls == []
    assert fake_run.collect_calls == []
