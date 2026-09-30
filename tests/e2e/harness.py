"""INFRA-580: the end-to-end CLI harness.

One :class:`E2EHarness` per test: a disposable config root (projects,
policies, prompts, a real git project with a bare ``origin``), a
disposable state directory copied from a migrated template database, and
recording fakes installed only at true external boundaries (see
``tests/e2e/fakes.py``). Every step is a real ``hermes_orchestrator.cli.
main(argv)`` call through :meth:`E2EHarness.run_cli`, which returns the
exit code, stdout (parsed JSON when ``--json``), stderr and the durable
database diff since the previous call, and appends one entry to the
scenario transcript. :meth:`E2EHarness.write_artifact` writes that
transcript as the scenario's verifiable, repeatable end-of-run artifact.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
from collections.abc import Mapping
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import dataclass, field
from io import StringIO
from pathlib import Path
from typing import Any

from hermes_orchestrator.cli import main

#: The one registered project every scenario runs against.
PROJECT = "demo"
GITHUB_REPO = "owner/demo"
INTEGRATION_BRANCH = "main"

#: The prompts directory this checkout ships.
SHIPPED_PROMPTS = Path(__file__).resolve().parents[2] / "prompts"

#: The live lead seat :meth:`E2EHarness.seed_live_lead_seat` arranges.
LEAD_CELL = "cell-demo"
LEAD_SESSION = "11111111-2222-4333-8444-555555555555"
LEAD_PROFILE = "max-c"
LEAD_PACKAGE_HASH = "c0ffee00" * 8
ARRANGE_STAMP = "2026-08-30T12:00:00+00:00"

#: Columns whose VALUES are part of the deterministic digest (everything
#: else -- ids, timestamps, paths, hashes -- varies run to run and is
#: digested only as "this column changed").
_STABLE_VALUE_COLUMNS = frozenset(
    {"state", "event_type", "aggregate_type", "role", "writer_role", "verdict"}
)

Row = dict[str, Any]

#: Pinned commit dates: every commit the scenario makes (the fixture's,
#: the lead's, the fake GitHub merge) gets a run-independent sha.
GIT_DATE_ENV = {
    "GIT_AUTHOR_DATE": "2026-08-30T12:00:00+00:00",
    "GIT_COMMITTER_DATE": "2026-08-30T12:00:00+00:00",
}


def git(cwd: Path, *arguments: str) -> str:
    """Run real git in a disposable repository (never the surrounding one)."""

    return subprocess.run(
        ("git", *arguments),
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
        env={**os.environ, **GIT_DATE_ENV},
    ).stdout.strip()


# --- the durable-state diff ---------------------------------------------


def snapshot(database_path: Path) -> dict[str, dict[int, Row]]:
    """Every row of every table, keyed by ``rowid``, read-only."""

    connection = sqlite3.connect(f"file:{database_path}?mode=ro", uri=True)
    connection.row_factory = sqlite3.Row
    try:
        tables = [
            str(row[0])
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' "
                "AND name NOT LIKE 'sqlite_%' ORDER BY name"
            )
        ]
        result: dict[str, dict[int, Row]] = {}
        for table in tables:
            rows = connection.execute(
                f'SELECT rowid AS "__rowid__", * FROM "{table}"'
            ).fetchall()
            result[table] = {
                int(row["__rowid__"]): {
                    key: row[key]
                    for key in row.keys()  # noqa: SIM118 - sqlite3.Row iterates values
                    if key != "__rowid__"
                }
                for row in rows
            }
        return result
    finally:
        connection.close()


@dataclass(frozen=True)
class TableDiff:
    inserted: tuple[Row, ...] = ()
    updated: tuple[tuple[Row, Row], ...] = ()
    deleted: tuple[Row, ...] = ()

    def __bool__(self) -> bool:
        return bool(self.inserted or self.updated or self.deleted)


@dataclass(frozen=True)
class DbDiff:
    """Rows inserted/updated/deleted per table between two snapshots."""

    tables: Mapping[str, TableDiff]

    @classmethod
    def between(
        cls, before: dict[str, dict[int, Row]], after: dict[str, dict[int, Row]]
    ) -> DbDiff:
        tables: dict[str, TableDiff] = {}
        for table in sorted(set(before) | set(after)):
            old = before.get(table, {})
            new = after.get(table, {})
            diff = TableDiff(
                inserted=tuple(new[key] for key in sorted(new.keys() - old.keys())),
                updated=tuple(
                    (old[key], new[key])
                    for key in sorted(new.keys() & old.keys())
                    if old[key] != new[key]
                ),
                deleted=tuple(old[key] for key in sorted(old.keys() - new.keys())),
            )
            if diff:
                tables[table] = diff
        return cls(tables)

    def __getitem__(self, table: str) -> TableDiff:
        return self.tables.get(table, TableDiff())

    def inserted(self, table: str) -> tuple[Row, ...]:
        return self[table].inserted

    def updated(self, table: str) -> tuple[tuple[Row, Row], ...]:
        return self[table].updated

    def event_types(self) -> list[str]:
        """The ``events`` rows this step appended, in append order."""

        return [str(row["event_type"]) for row in self.inserted("events")]

    @property
    def empty(self) -> bool:
        return not self.tables

    def shape(self) -> dict[str, Any]:
        """The run-independent summary the artifact digests: per table,
        counts, the changed column names of every update, and the values
        of the few lifecycle columns (``state``, ``event_type`` ...) that
        do not vary run to run."""

        def stable(row: Row) -> dict[str, Any]:
            return {
                key: row[key] for key in sorted(row) if key in _STABLE_VALUE_COLUMNS
            }

        shaped: dict[str, Any] = {}
        for table, diff in self.tables.items():
            shaped[table] = {
                "inserted": [stable(row) for row in diff.inserted],
                "updated": [
                    {
                        "changed": sorted(
                            key for key in after if before.get(key) != after[key]
                        ),
                        **{
                            f"after.{key}": value
                            for key, value in stable(after).items()
                            if before.get(key) != value
                        },
                    }
                    for before, after in diff.updated
                ],
                "deleted": len(diff.deleted),
            }
        return shaped


# --- one CLI step -------------------------------------------------------


@dataclass(frozen=True)
class CliRun:
    argv: tuple[str, ...]
    exit_code: int
    stdout: str
    stderr: str
    json: Any
    diff: DbDiff

    @property
    def output(self) -> str:
        return self.stdout + self.stderr

    @property
    def refusal_code(self) -> str | None:
        """The registered refusal code a ``--json`` payload (stdout, or the
        one-line stderr refusal ``cli.main`` prints) carries, if any."""

        for candidate in (self.json, _last_json_line(self.stderr)):
            if isinstance(candidate, Mapping):
                refusal = candidate.get("refusal")
                if isinstance(refusal, Mapping) and refusal.get("code"):
                    return str(refusal["code"])
                if isinstance(candidate.get("code"), str):
                    return str(candidate["code"])
        return None


def _last_json_line(text: str) -> Any:
    for line in reversed(text.strip().splitlines()):
        try:
            return json.loads(line)
        except ValueError:
            continue
    return None


def _digest(value: Any) -> str:
    canonical = json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


# --- the harness --------------------------------------------------------


@dataclass
class E2EHarness:
    """A disposable harness installation driven only through the CLI."""

    root: Path
    fakes: Any
    transcript: list[dict[str, Any]] = field(default_factory=list)
    _last: dict[str, dict[int, Row]] | None = None
    _calls_seen: dict[str, int] = field(default_factory=dict)
    _aliases: dict[str, str] = field(default_factory=dict)

    @property
    def repo_root(self) -> Path:
        """The config root the CLI reads (``--repo-root``)."""

        return self.root / "harness"

    @property
    def state_dir(self) -> Path:
        return self.root / "state"

    @property
    def database_path(self) -> Path:
        return self.state_dir / "state.db"

    @property
    def project_repo(self) -> Path:
        """The registered project's own checkout (``repo_path``)."""

        return self.root / "project"

    @property
    def origin(self) -> Path:
        return self.root / "origin.git"

    # -- setup ------------------------------------------------------------

    @classmethod
    def create(cls, root: Path, *, template_db: Path, fakes: Any) -> E2EHarness:
        harness = cls(root=root, fakes=fakes)
        harness._write_config_root()
        harness._create_project_repository()
        harness.state_dir.mkdir(parents=True)
        shutil.copyfile(template_db, harness.database_path)
        harness._last = snapshot(harness.database_path)
        return harness

    def _write_config_root(self) -> None:
        config = self.repo_root / "config"
        config.mkdir(parents=True)
        (config / "projects.yaml").write_text(
            "projects:\n"
            f"  {PROJECT}:\n"
            "    linear_team: ENG\n"
            f"    repo_path: {self.project_repo}\n"
            f"    integration_branch: {INTEGRATION_BRANCH}\n"
            f"    github_repo: {GITHUB_REPO}\n",
            encoding="utf-8",
        )
        # Linear routing (the projection target ids the recording
        # GraphQL fake reports; ``tests/test_linear.RecordingLinearTransport``).
        (config / "linear.yaml").write_text(
            "assignee_ids: {operator: user-operator, ryan: user-ryan}\n"
            "teams:\n"
            "  ENG:\n"
            "    team_id: team-engineering\n"
            "    status_ids:\n"
            "      Todo: state-todo\n"
            "      In Development: state-development\n"
            "      Review: state-review\n"
            "      QA: state-qa\n"
            "      Done: state-done\n",
            encoding="utf-8",
        )
        (config / "policies.yaml").write_text(
            "mode: observe\nmax_unresolved_ci_merges: 2\n", encoding="utf-8"
        )
        # INFRA-214/304: a missing prompt asset fails launch/merger
        # composition closed (and the packaged review contract is embedded
        # in every seat package), so the config root carries the SHIPPED
        # prompts, exactly as a checkout does.
        shutil.copytree(SHIPPED_PROMPTS, self.repo_root / "prompts")

    def _create_project_repository(self) -> None:
        subprocess.run(
            ("git", "init", "--bare", "-b", INTEGRATION_BRANCH, str(self.origin)),
            check=True,
            capture_output=True,
        )
        repository = self.project_repo
        repository.mkdir()
        git(repository, "init", "-b", INTEGRATION_BRANCH)
        git(repository, "config", "user.email", "e2e@example.com")
        git(repository, "config", "user.name", "E2E")
        (repository / "README.md").write_text("demo\n", encoding="utf-8")
        git(repository, "add", "README.md")
        git(repository, "commit", "-m", "initial")
        git(repository, "remote", "add", "origin", str(self.origin))
        git(repository, "push", "-u", "origin", INTEGRATION_BRANCH)

    # -- arranged preconditions ------------------------------------------

    def seed_live_lead_seat(self) -> None:
        """Arrange what the daemon's deploy + lead launch leave behind:
        one active runtime activation and one live, package-bound lead
        seat (cell, profile lease, worker binding, seat package) for
        :data:`PROJECT`.

        No CLI command creates these: the activation row is written by a
        launchd deploy, and the seat by ``ProjectCellService`` dispatch,
        which launches Claude in a cmux workspace under a pooled profile.
        Driving that needs fake cmux/Claude/profile-pool adapters this
        slice does not build, so the rows are seeded exactly as the
        existing ``target-issue`` CLI tests seed them
        (``tests/test_cli._seed_target_issue_fixture``) and the step is
        recorded in the transcript as an ``arrange`` entry."""

        connection = sqlite3.connect(self.database_path)
        try:
            schema = connection.execute(
                "SELECT MAX(version) FROM schema_migrations"
            ).fetchone()[0]
            stamp = ARRANGE_STAMP
            connection.execute(
                "INSERT INTO runtime_activations(activation_id, schema_version, "
                "generation, binary_path, checkout_root, git_sha, database_schema, "
                "state, reason, activated_at, updated_at) VALUES "
                "('activation-e2e', 1, 1, '/bin/hermes-orchestrator', ?, "
                "'e2e0000000000000000000000000000000000000', ?, 'active', NULL, ?, ?)",
                (str(self.repo_root), schema, stamp, stamp),
            )
            connection.execute(
                "INSERT INTO project_cells(cell_id, project_key, state, "
                "profile_alias, session_id, created_at, updated_at) "
                "VALUES (?, ?, 'active', ?, ?, ?, ?)",
                (LEAD_CELL, PROJECT, LEAD_PROFILE, LEAD_SESSION, stamp, stamp),
            )
            connection.execute(
                "INSERT INTO profile_leases(profile_alias, project_key, state, "
                "acquired_at) VALUES (?, ?, 'active', ?)",
                (LEAD_PROFILE, PROJECT, stamp),
            )
            connection.execute(
                "INSERT INTO worker_bindings(binding_id, cell_id, generation, "
                "session_id, profile_alias, state, bound_at) "
                "VALUES (?, ?, 1, ?, ?, 'active', ?)",
                (f"binding-{LEAD_CELL}", LEAD_CELL, LEAD_SESSION, LEAD_PROFILE, stamp),
            )
            connection.execute(
                "INSERT INTO role_package_snapshots(content_hash, package_id, role, "
                "canonical_json, created_at) "
                "VALUES (?, 'project-implementer-v1', 'implementer', '{}', ?)",
                (LEAD_PACKAGE_HASH, stamp),
            )
            connection.execute(
                "INSERT INTO seat_package_bindings(seat_id, generation, "
                "content_hash, bound_at) VALUES (?, 1, ?, ?)",
                (LEAD_CELL, LEAD_PACKAGE_HASH, stamp),
            )
            connection.commit()
        finally:
            connection.close()
        self.mark(
            "seed-live-lead-seat",
            detail="deploy activation + live lead seat (no fake cmux/Claude launch)",
        )

    def converge_project_team(self) -> None:
        """Arrange the daemon's pair reconciliation: run the REAL
        ``runtime.reconcile_project_teams`` over the live lead cell and
        the reviewer channel ``candidate submit`` created, so the
        project's Fable/Sol pair reaches ``ready``.

        Production runs this only inside ``open_runtime(enable_live=
        True)`` (the ``daemon`` command in ``mode: active``), which also
        starts cmux seating and the scheduler -- no one-shot CLI command
        converges a pair. The members are read from the durable rows the
        CLI steps already wrote; the Sol bind re-derives its model proof
        from the channel row itself (``_channel_is_proven``)."""

        from types import SimpleNamespace

        from hermes_orchestrator.config import load_settings
        from hermes_orchestrator.db import Database
        from hermes_orchestrator.project_teams import ProjectTeamService
        from hermes_orchestrator.runtime import reconcile_project_teams

        settings = load_settings(self.repo_root, self.state_dir)
        database = Database.open(self.database_path)
        try:

            def active_cell(project_key: str) -> Any:
                row = database.execute(
                    "SELECT cell_id, session_id, profile_alias FROM project_cells "
                    "WHERE project_key = ? AND state = 'active'",
                    (project_key,),
                ).fetchone()
                return None if row is None else SimpleNamespace(**dict(row))

            def read_channel(project_key: str) -> Any:
                row = database.execute(
                    "SELECT thread_id, generation, state, model, provider "
                    "FROM reviewer_channels WHERE project_key = ?",
                    (project_key,),
                ).fetchone()
                return None if row is None else SimpleNamespace(**dict(row))

            reconcile_project_teams(
                ProjectTeamService(
                    database,
                    merger_binding=lambda project_key: settings.roles.resolve(
                        project_key, "merger"
                    ),
                ),
                cells=SimpleNamespace(active_cell=active_cell),
                merger_channels=read_channel,
                model_proven=lambda project_key: True,
                projects=settings.projects,
            )
        finally:
            database.close()
        self.mark(
            "converge-project-team",
            detail="runtime.reconcile_project_teams (daemon-only pass)",
        )

    def lead_commit_and_push(self, lane: Path, filename: str, content: str) -> str:
        """The lead's own work in its lane: a real commit, pushed to the
        bare ``origin``. Returns the pushed sha."""

        (lane / filename).write_text(content, encoding="utf-8")
        git(lane, "add", filename)
        git(
            lane,
            "-c",
            "user.email=lead@example.com",
            "-c",
            "user.name=Lead",
            "commit",
            "-m",
            f"add {filename}",
        )
        branch = git(lane, "branch", "--show-current")
        git(lane, "push", "-u", "origin", branch)
        self.mark("lead-work", detail=f"commit {filename} + push {branch}")
        return git(lane, "rev-parse", "HEAD")

    # -- driving ----------------------------------------------------------

    def run_cli(self, *argv: str, step: str | None = None, stdin: str = "") -> CliRun:
        """Run ``hermes-orchestrator <argv>`` in-process through ``main``.

        ``--repo-root``/``--state-dir`` are prepended. Returns the exit
        code, stdout (parsed when ``--json`` was passed and stdout is one
        JSON document), stderr, and the database diff since the previous
        ``run_cli`` (or since the template copy, for the first one).
        """

        import sys

        full = [
            "--repo-root",
            str(self.repo_root),
            "--state-dir",
            str(self.state_dir),
            *argv,
        ]
        stdout = StringIO()
        stderr = StringIO()
        saved_stdin = sys.stdin
        sys.stdin = StringIO(stdin)
        try:
            with redirect_stdout(stdout), redirect_stderr(stderr):
                exit_code = main(full)
        except SystemExit as error:
            exit_code = int(error.code) if isinstance(error.code, int) else 1
        finally:
            sys.stdin = saved_stdin
        out = stdout.getvalue()
        parsed: Any = None
        # ``--json`` payloads, and the commands that always print one JSON
        # document (``submit-review``), parse; human output stays None.
        if out.strip():
            try:
                parsed = json.loads(out)
            except ValueError:
                parsed = None
        after = snapshot(self.database_path)
        diff = DbDiff.between(self._last or {}, after)
        self._last = after
        run = CliRun(tuple(full), exit_code, out, stderr.getvalue(), parsed, diff)
        self._record(step or argv[0], run)
        return run

    def mark(self, step: str, *, detail: str) -> None:
        """Record a test-side action (the lead's own git work, a fixture
        stand-in for a missing fake) in the transcript, and re-baseline the
        diff so it is never attributed to the next CLI step."""

        after = snapshot(self.database_path)
        diff = DbDiff.between(self._last or {}, after)
        self._last = after
        self.transcript.append(
            {
                "step": step,
                "kind": "arrange",
                "detail": detail,
                "boundary_calls": self._new_boundary_calls(),
                "db_diff": diff.shape(),
                "db_diff_digest": _digest(diff.shape()),
            }
        )

    def _new_boundary_calls(self) -> dict[str, Any]:
        """The external calls the fakes recorded since the previous step."""

        fresh: dict[str, Any] = {}
        for name, calls in self.fakes.calls().items():
            seen = self._calls_seen.get(name, 0)
            if isinstance(calls, int):
                count, delta = calls, calls - seen
            else:
                count, delta = (
                    len(calls),
                    [
                        list(call) if isinstance(call, tuple) else call
                        for call in calls[seen:]
                    ],
                )
            self._calls_seen[name] = count
            if delta:
                fresh[name] = delta
        return fresh

    def _normalize(self, value: str) -> str:
        return value.replace(str(self.root), "<root>")

    def alias(self, value: str, placeholder: str) -> str:
        """Name a run-variable value (a random id, a wall-clock-stamped
        event id) so the artifact records ``placeholder`` in its place.
        Returns ``value`` so a test can alias where it reads."""

        self._aliases[str(value)] = placeholder
        return value

    def _aliased(self, value: Any) -> Any:
        if isinstance(value, str):
            # Longest first: an event id embeds a sha and is embedded in a
            # review id, and the longest match must win.
            for raw in sorted(self._aliases, key=len, reverse=True):
                value = value.replace(raw, self._aliases[raw])
            return value
        if isinstance(value, Mapping):
            return {key: self._aliased(item) for key, item in value.items()}
        if isinstance(value, (list, tuple)):
            return [self._aliased(item) for item in value]
        return value

    def _record(self, step: str, run: CliRun) -> None:
        shape = run.diff.shape()
        self.transcript.append(
            {
                "step": step,
                "kind": "cli",
                "argv": [self._normalize(part) for part in run.argv],
                "exit_code": run.exit_code,
                "refusal_code": run.refusal_code,
                "json_keys": (
                    sorted(run.json) if isinstance(run.json, Mapping) else None
                ),
                "boundary_calls": self._new_boundary_calls(),
                "db_diff": shape,
                "db_diff_digest": _digest(shape),
            }
        )

    # -- durable reads ----------------------------------------------------

    def query(self, sql: str, parameters: tuple[Any, ...] = ()) -> list[Row]:
        connection = sqlite3.connect(f"file:{self.database_path}?mode=ro", uri=True)
        connection.row_factory = sqlite3.Row
        try:
            return [dict(row) for row in connection.execute(sql, parameters)]
        finally:
            connection.close()

    def scalar(self, sql: str, parameters: tuple[Any, ...] = ()) -> Any:
        rows = self.query(sql, parameters)
        return next(iter(rows[0].values())) if rows else None

    # -- the artifact -----------------------------------------------------

    def artifact(self) -> dict[str, Any]:
        steps = self._aliased(self.transcript)
        return {
            "artifact": "hermes-orchestrator e2e transcript",
            "version": 1,
            "aliases": sorted(set(self._aliases.values())),
            "steps": steps,
            "digest": _digest(steps),
        }

    def write_artifact(self, name: str) -> Path:
        """Write the transcript under the test's tmp dir; return its path."""

        path = self.root / f"{name}.e2e.json"
        path.write_text(
            json.dumps(self.artifact(), sort_keys=True, indent=2, default=str) + "\n",
            encoding="utf-8",
        )
        return path
