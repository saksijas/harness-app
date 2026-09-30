"""INFRA-353: register, start, pause, archive and restore projects from the
dashboard, over the existing lifecycle owners.

This module owns two things and composes the rest:

* ``project_registrations`` -- the durable fact that an operator added a
  project (``source='dashboard'``) or connected one already declared in
  ``projects.yaml`` (``source='config'``), with its repository,
  integration branch and optional Linear project / development profile.
  Archiving flips ``state`` to ``archived``; nothing is ever deleted.
* ``project_operations`` -- one row per browser request, keyed by the
  idempotency key the form was rendered with. Every local operation
  commits its state change, its operation row and its event in ONE
  ``BEGIN IMMEDIATE``. Worker startup is an external effect, so it is two
  commits: the request (``accepted`` + ``project.start_requested``), then
  the observed result (``observed``/``failed`` + ``project.start_*``).

Everything else is reused, not re-implemented: pause and resume are
:class:`~hermes_orchestrator.project_pauses.ProjectPauses`' own
``pause_in``/``resume_in`` on the same connection; archive's "active
work" is INFRA-331's :func:`~hermes_orchestrator.project_decommission.
remaining_work_blockers` plus the live team and cells; worker startup is
the existing ``start-lane`` command (composed by the console as a
subprocess, see ``remote/project_console.py``). Archive is the existing
project wind-down (a pause) plus leaving the active list; retiring the
duo stays the separate INFRA-331 ``project-decommission`` command, which
needs operator evidence this surface does not have. No repository,
worktree, branch or Linear object is touched by any operation here.

INFRA-615: archive refuses (``active_work``, zero writes) while the
project has an open Harness pull request (:func:`open_harness_pull_requests`)
or running work (``remaining_work_blockers``, which already covers what a
live seat is doing), naming the next command; an idle live seat does not
block and is not stopped; restore lifts the
pause archive itself took, so the project is ticked and dispatched again.
``archived`` is also the daemon's and the dashboard projection's "not an
active project" (:func:`archived_project_keys`); the CLI entry point is
``project archive``/``project unarchive``.

Refusals raise :class:`ProjectRegistryRefused` with a typed
``reason_code`` and write nothing.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import subprocess
import uuid
from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal, Protocol

from hermes_orchestrator import command_names
from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventInput, EventStore
from hermes_orchestrator.project_decommission import (
    LIVE_CELL_STATES,
    LIVE_TEAM_STATES,
    DecommissionBlocker,
    decommission_status,
    remaining_work_blockers,
)
from hermes_orchestrator.project_pauses import (
    PROJECT_PATH_PAUSE_ACTOR,
    ProjectArchived,
    ProjectPause,
    ProjectPauses,
    read_pause,
)

PROJECT_REGISTERED_EVENT = "project.registered"
PROJECT_ARCHIVED_EVENT = "project.archived"
PROJECT_RESTORED_EVENT = "project.restored"
PROJECT_START_REQUESTED_EVENT = "project.start_requested"
PROJECT_START_OBSERVED_EVENT = "project.start_observed"
PROJECT_START_FAILED_EVENT = "project.start_failed"

#: The pause reason archive records through the existing pause owner.
ARCHIVE_PAUSE_REASON = "archived from the dashboard"

_PROJECT_KEY = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")
_LINEAR_PROJECT = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_ISSUE_ID = re.compile(r"^[A-Z][A-Z0-9]*-[0-9]+$")
_IDEMPOTENCY_KEY = re.compile(r"^[A-Za-z0-9_-]{16,128}$")

OperationKind = Literal[
    "register", "start_workers", "pause", "resume", "archive", "restore"
]


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _placeholders(values: Collection[object]) -> str:
    return ", ".join("?" for _ in values)


class ProjectRegistryRefused(Exception):
    """Refused with ZERO durable writes. ``reason_code`` is one of:
    ``invalid_project_key``, ``invalid_repository``, ``invalid_branch``,
    ``invalid_linear_project``, ``unknown_profile``, ``invalid_issue``,
    ``invalid_idempotency_key``, ``duplicate_project``, ``config_mismatch``,
    ``unknown_project``, ``archived``, ``not_archived``, ``active_work``,
    ``stale_revision``,
    ``preview_stale``, ``not_paused``, ``already_paused``,
    ``not_in_desired_configuration``, ``start_in_flight``,
    ``idempotency_key_conflict``, ``unknown_operation``."""

    def __init__(
        self, reason_code: str, detail: str, *, operation_id: str | None = None
    ) -> None:
        super().__init__(f"{reason_code}: {detail}")
        self.reason_code = reason_code
        self.detail = detail
        #: The operation a refusal points at (``start_in_flight``).
        self.operation_id = operation_id


class ConfiguredProject(Protocol):
    """The two fields of ``config.ProjectConfig`` this module compares."""

    @property
    def repo_path(self) -> Path: ...

    @property
    def integration_branch(self) -> str: ...


class RepositoryProbe(Protocol):
    def repository_root(self, path: Path) -> Path | None: ...

    def branch_exists(self, root: Path, branch: str) -> bool: ...


class GitRepositoryProbe:
    """Read-only git checks. Never fetches, creates or changes anything."""

    def __init__(self, *, timeout_seconds: float = 10.0) -> None:
        self._timeout = timeout_seconds

    def _git(self, *args: str) -> subprocess.CompletedProcess[str] | None:
        try:
            return subprocess.run(
                ["git", *args],
                capture_output=True,
                text=True,
                timeout=self._timeout,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            return None

    def repository_root(self, path: Path) -> Path | None:
        done = self._git("-C", str(path), "rev-parse", "--show-toplevel")
        if done is None or done.returncode != 0 or not done.stdout.strip():
            return None
        return Path(done.stdout.strip()).resolve()

    def branch_exists(self, root: Path, branch: str) -> bool:
        checked = self._git("check-ref-format", "--branch", branch)
        if checked is None or checked.returncode != 0:
            return False
        for ref in (f"refs/heads/{branch}", f"refs/remotes/origin/{branch}"):
            done = self._git(
                "-C", str(root), "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}"
            )
            if done is not None and done.returncode == 0:
                return True
        return False


@dataclass(frozen=True, slots=True)
class RegistrationRequest:
    project_key: str
    repo_path: str
    integration_branch: str
    linear_project: str | None = None
    profile_alias: str | None = None

    def normalized(self) -> RegistrationRequest:
        return RegistrationRequest(
            project_key=self.project_key.strip(),
            repo_path=self.repo_path.strip(),
            integration_branch=self.integration_branch.strip(),
            linear_project=(self.linear_project or "").strip() or None,
            profile_alias=(self.profile_alias or "").strip() or None,
        )


@dataclass(frozen=True, slots=True)
class ProjectRegistration:
    project_key: str
    source: str
    repo_path: str
    integration_branch: str
    linear_project: str | None
    profile_alias: str | None
    state: str
    revision: int
    registered_at: str
    updated_at: str
    archived_at: str | None

    def as_dict(self) -> dict[str, object]:
        return {
            "project_key": self.project_key,
            "source": self.source,
            "repo_path": self.repo_path,
            "integration_branch": self.integration_branch,
            "linear_project": self.linear_project,
            "profile_alias": self.profile_alias,
            "state": self.state,
            "revision": self.revision,
            "registered_at": self.registered_at,
            "archived_at": self.archived_at,
        }


@dataclass(frozen=True, slots=True)
class ProjectOperation:
    operation_id: str
    idempotency_key: str
    kind: str
    project_key: str
    state: str
    result: dict[str, Any]
    requested_by: str
    created_at: str
    updated_at: str
    #: True when this call returned an operation an earlier request with
    #: the same idempotency key already created (nothing was written).
    replayed: bool = False
    #: The start-lane child driving an ``accepted`` start, if recorded.
    driver_pid: int | None = None


@dataclass(frozen=True, slots=True)
class StartOutcome:
    """What the start-lane effect actually reported."""

    observed: bool
    code: str
    detail: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class ProjectListing:
    project_key: str
    configured: bool
    registration: ProjectRegistration | None
    pause: ProjectPause | None
    team_generation: int | None
    team_state: str | None
    live_cells: int
    decommissioned: bool
    #: The DESIRED configuration's values when the project is configured
    #: (projects.yaml is the registry the runtime reads); the dashboard
    #: row's values only for a project that is not configured.
    repo_path: str | None
    integration_branch: str | None
    #: Fields where the dashboard row disagrees with the configuration
    #: (e.g. after a config adoption changed the branch).
    drift: tuple[str, ...] = ()

    @property
    def archived(self) -> bool:
        return self.registration is not None and self.registration.state == "archived"

    @property
    def revision(self) -> int:
        return 0 if self.registration is None else self.registration.revision


@dataclass(frozen=True, slots=True)
class LiveCell:
    cell_id: str
    lane_role: str
    state: str


@dataclass(frozen=True, slots=True)
class ArchivePreview:
    project_key: str
    revision: int
    configured: bool
    paused: bool
    team_generation: int | None
    team_state: str | None
    live_cells: tuple[LiveCell, ...]
    blockers: tuple[DecommissionBlocker, ...]
    digest: str
    #: INFRA-615: the project's open Harness pull requests, from the
    #: publication ledger (:func:`open_harness_pull_requests`).
    open_pull_requests: tuple[DecommissionBlocker, ...] = ()

    @property
    def active_work(self) -> tuple[DecommissionBlocker, ...]:
        """INFRA-615: every reason archive refuses -- open Harness pull
        requests and running work -- empty when the project can be
        archived.

        A live seat is not itself a reason: a current lead never leaves
        its live states on its own, and what it is doing (a claimed
        issue, a started child, a pending wake, a packet) is already a
        ``remaining_work_blockers`` item. An idle seat is reported in
        :attr:`effects` as not stopped (INFRA-353)."""

        return self.open_pull_requests + self.blockers

    @property
    def next_command(self) -> str:
        """What to run before archive can succeed (INFRA-615)."""

        steps = []
        issues = [item.identity for item in self.blockers if item.kind == "issue"]
        if any(item.kind != "issue" for item in self.active_work):
            # The refusal itself is the one listing of every blocker kind
            # (lease, claim, child, wake, packet, pull request...); board
            # shows issues and seats only.
            steps.append(
                "let its pull requests and running work finish (`"
                + command_names.render(
                    "project", "archive", self.project_key, "--json"
                )
                + "` lists every blocker under blockers; `"
                + command_names.render("explain", "issue", "<issue_id>")
                + "` names the next step of the issue each belongs to)"
            )
        if issues:
            # A queued, blocked or paused issue never finishes on its own
            # (a paused project dispatches nothing), so it is cancelled in
            # Linear or settled explicitly.
            steps.append(
                "cancel each admitted issue in Linear or settle it with `"
                + command_names.render(
                    "issue", "complete", issues[0], "--evidence", "<reason>"
                )
                + "` ("
                + ", ".join(issues)
                + ")"
            )
        return (
            "; ".join(steps)
            + "; then rerun `"
            + command_names.render("project", "archive", self.project_key)
            + "`"
        )

    @property
    def effects(self) -> tuple[str, ...]:
        """The exact wind-down effect, one sentence per fact."""

        lines = [
            (
                "The project stays paused (it already is)."
                if self.paused
                else "The project is paused through the existing project "
                "pause: no queued work is dispatched to it, and restore "
                "lifts that pause again."
            ),
            "It leaves the active project list and the daemon's per-project "
            "ticks; its registration, events, work graph, reviews and "
            "history are kept.",
            "No repository, worktree, branch or Linear project/issue is deleted.",
        ]
        active = self.active_work
        if active:
            lines.append(
                f"Archive is refused while {len(active)} open Harness pull "
                "request(s) or running work item(s) remain: "
                + self.next_command
                + "."
            )
        else:
            lines.append("No open pull requests or running work.")
        if self.live_cells:
            lines.append(
                f"{len(self.live_cells)} live seat(s) ("
                + ", ".join(
                    f"{cell.lane_role} {cell.cell_id}" for cell in self.live_cells
                )
                + ") are NOT stopped by archive; an idle seat does not "
                "block it."
            )
        if self.team_generation is not None:
            lines.append(
                f"Team generation {self.team_generation} ({self.team_state}) "
                "is not retired. Retiring the duo is the separate INFRA-331 "
                "project-decommission command, which requires "
                + (
                    f"these {len(self.blockers)} blocker(s) to clear first, "
                    if self.blockers
                    else "no remaining work (none now), "
                )
                + "the project's removal from projects.yaml/roles.yaml, a "
                "runtime checkpoint, a cleanup receipt and a fold destination."
            )
        return tuple(lines)


#: What makes a dashboard-registered project part of the desired
#: configuration: the only supported path onto the live config repository.
ADOPT_INSTRUCTION = (
    "not in desired configuration: merge its projects.yaml/roles.yaml entries, "
    "then run `"
    + command_names.render(
        "config-adopt",
        "--runtime-sha",
        "<active sha>",
        "--path",
        "config/projects.yaml",
        "--path",
        "config/roles.yaml",
        "--apply",
    )
    + "`"
)


def _desired_values(
    config: ConfiguredProject | None, registration: ProjectRegistration | None
) -> tuple[str | None, str | None, tuple[str, ...]]:
    """Repository and branch to display (the configuration's when it
    declares the project) and the fields the dashboard row disagrees on."""

    if config is None:
        if registration is None:
            return None, None, ()
        return registration.repo_path, registration.integration_branch, ()
    repo = str(Path(config.repo_path).resolve())
    branch = config.integration_branch
    drift: list[str] = []
    if registration is not None:
        if str(Path(registration.repo_path).resolve()) != repo:
            drift.append("repo_path")
        if registration.integration_branch != branch:
            drift.append("integration_branch")
    return repo, branch, tuple(drift)


def pid_alive(pid: int) -> bool:
    """True unless ``pid`` is definitively gone (a permission error means
    it exists under another user)."""

    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def project_is_archived(reader: Any, project_key: str) -> bool:
    """Whether ``project_key`` is archived -- the one read every surface
    that could restart an archived project's work consults (the pause
    owner's resume, ``start-lane``, the dashboard start)."""

    row = reader.execute(
        "SELECT 1 FROM project_registrations WHERE project_key = ? "
        "AND state = 'archived'",
        (project_key,),
    ).fetchone()
    return row is not None


def archived_project_keys(reader: Any) -> frozenset[str]:
    """INFRA-615: every archived project key, one read. The daemon's
    per-project ticks and the dashboard projection subtract this from the
    configured projects, so an archived project is not an active one."""

    return frozenset(
        str(row[0])
        for row in reader.execute(
            "SELECT project_key FROM project_registrations WHERE state = 'archived'"
        ).fetchall()
    )


def active_project_keys(reader: Any, project_keys: Collection[str]) -> tuple[str, ...]:
    """``project_keys`` in order, without the archived ones."""

    archived = archived_project_keys(reader)
    return tuple(key for key in project_keys if key not in archived)


#: A publication that has not settled into a merge or a refusal.
_OPEN_PUBLICATION_STATES = (
    "pending",
    "attempted",
    "published",
    "awaiting_integration_binding",
)


def open_harness_pull_requests(
    reader: Any, project_key: str
) -> tuple[DecommissionBlocker, ...]:
    """INFRA-615: the project's open Harness pull requests, from what the
    Harness itself recorded -- never a GitHub call.

    A candidate publication (``candidate_pull_requests``) is open while
    it is in flight or published, unless its pull request merged (a
    ``merge_settlements`` row ``merged``/``settled`` or a ``merged``
    review) or its issue is terminal (``done``/``cancelled``, the
    supported way to set aside a pull request that was closed unmerged).
    Its issue is the one its reviews name, or the one of the candidate
    event that first caused it (``first_event_id``, the ``wake_deliveries``
    row's issue) -- the latter needs no ``pr_number``, so a publication
    stuck ``pending``/``attempted`` for a finished issue never blocks. A
    live aggregate designation (``aggregate_pull_requests``, state not
    ``closed``) is open too.
    """

    rows = reader.execute(
        "SELECT c.publication_id, c.state, c.pr_number, w.issue_id "
        "FROM candidate_pull_requests c "
        "LEFT JOIN wake_deliveries w ON w.project_key = c.project_key "
        "AND w.event_id = c.first_event_id "
        f"WHERE c.project_key = ? AND c.state IN "
        f"({_placeholders(_OPEN_PUBLICATION_STATES)}) "
        "AND NOT EXISTS (SELECT 1 FROM admitted_issues a "
        "WHERE a.issue_id = w.issue_id AND a.state IN ('done', 'cancelled')) "
        "AND NOT EXISTS (SELECT 1 FROM merge_settlements s "
        "WHERE s.project_key = c.project_key AND s.pr_number = c.pr_number "
        "AND s.state IN ('merged', 'settled')) "
        "AND NOT EXISTS (SELECT 1 FROM reviews r "
        "LEFT JOIN admitted_issues a ON a.issue_id = r.issue_id "
        "WHERE r.project_key = c.project_key AND r.pr_number = c.pr_number "
        "AND (r.state = 'merged' OR a.state IN ('done', 'cancelled'))) "
        "ORDER BY c.created_at, c.publication_id",
        (project_key, *_OPEN_PUBLICATION_STATES),
    ).fetchall()
    found: list[DecommissionBlocker] = []
    for row in rows:
        detail = f"open Harness pull request ({row['state']})"
        if row["issue_id"] is not None:
            # A live publication clears when its pull request merges or
            # its issue is settled/cancelled; explain names the step,
            # including the publication's own recovery when it is stuck.
            detail += (
                f" for {row['issue_id']}: `"
                + command_names.render("explain", "issue", str(row["issue_id"]))
                + "` names its next step; settling or cancelling "
                + str(row["issue_id"])
                + " clears it"
            )
        found.append(
            DecommissionBlocker(
                "pull_request",
                f"#{row['pr_number']}"
                if row["pr_number"] is not None
                else str(row["publication_id"]),
                detail,
            )
        )
    for row in reader.execute(
        "SELECT pr_number, state FROM aggregate_pull_requests "
        "WHERE project_key = ? AND state != 'closed'",
        (project_key,),
    ).fetchall():
        found.append(
            DecommissionBlocker(
                "pull_request",
                f"#{row['pr_number']}",
                f"open Harness aggregate pull request ({row['state']})",
            )
        )
    return tuple(found)


def _digest(payload: Mapping[str, Any]) -> str:
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode()).hexdigest()


def _registration(row: sqlite3.Row | None) -> ProjectRegistration | None:
    if row is None:
        return None
    return ProjectRegistration(
        project_key=str(row["project_key"]),
        source=str(row["source"]),
        repo_path=str(row["repo_path"]),
        integration_branch=str(row["integration_branch"]),
        linear_project=row["linear_project"],
        profile_alias=row["profile_alias"],
        state=str(row["state"]),
        revision=int(row["revision"]),
        registered_at=str(row["registered_at"]),
        updated_at=str(row["updated_at"]),
        archived_at=row["archived_at"],
    )


def _operation(row: sqlite3.Row, *, replayed: bool = False) -> ProjectOperation:
    return ProjectOperation(
        operation_id=str(row["operation_id"]),
        idempotency_key=str(row["idempotency_key"]),
        kind=str(row["kind"]),
        project_key=str(row["project_key"]),
        state=str(row["state"]),
        result=json.loads(str(row["result_json"])),
        requested_by=str(row["requested_by"]),
        created_at=str(row["created_at"]),
        updated_at=str(row["updated_at"]),
        replayed=replayed,
        driver_pid=None if row["driver_pid"] is None else int(row["driver_pid"]),
    )


class ProjectRegistry:
    """The project owner's registration and lifecycle operations."""

    def __init__(
        self,
        database: Database,
        *,
        events: EventStore,
        configured: Callable[[], Mapping[str, ConfiguredProject]],
        known_profiles: Callable[[], Collection[str]] = lambda: (),
        probe: RepositoryProbe | None = None,
        pauses: ProjectPauses | None = None,
        now: Callable[[], datetime] | None = None,
        ids: Callable[[], str] | None = None,
    ) -> None:
        self._database = database
        self._events = events
        self._configured = configured
        self._known_profiles = known_profiles
        self._probe = probe or GitRepositoryProbe()
        self._now = now or _utc_now
        self._pauses = pauses or ProjectPauses(database, events=events, now=self._now)
        self._ids = ids or (lambda: uuid.uuid4().hex)

    # ------------------------------------------------------------------
    # Reads
    # ------------------------------------------------------------------

    def registration(self, project_key: str) -> ProjectRegistration | None:
        return _registration(
            self._database.execute(
                "SELECT * FROM project_registrations WHERE project_key = ?",
                (project_key,),
            ).fetchone()
        )

    def list_projects(self, query: str = "") -> list[ProjectListing]:
        """Every configured or registered project, sorted by key. Archived
        projects are included (``listing.archived``); the caller decides
        whether they belong in its view."""

        configured = dict(self._configured())
        needle = query.strip().lower()
        listings: list[ProjectListing] = []
        with self._database.read_snapshot() as reader:
            rows = {
                str(row["project_key"]): _registration(row)
                for row in reader.execute(
                    "SELECT * FROM project_registrations"
                ).fetchall()
            }
            for key in sorted(set(configured) | set(rows)):
                registration = rows.get(key)
                config = configured.get(key)
                repo, branch, drift = _desired_values(config, registration)
                haystack = " ".join(
                    str(value)
                    for value in (
                        key,
                        repo,
                        branch,
                        registration.linear_project if registration else None,
                        registration.profile_alias if registration else None,
                    )
                    if value
                ).lower()
                if needle and needle not in haystack:
                    continue
                team = reader.execute(
                    f"SELECT generation, state FROM project_teams "
                    f"WHERE project_key = ? AND state IN "
                    f"({_placeholders(LIVE_TEAM_STATES)}) "
                    "ORDER BY generation DESC LIMIT 1",
                    (key, *LIVE_TEAM_STATES),
                ).fetchone()
                cells = int(
                    reader.execute(
                        f"SELECT count(*) FROM project_cells WHERE project_key = ? "
                        f"AND state IN ({_placeholders(LIVE_CELL_STATES)})",
                        (key, *LIVE_CELL_STATES),
                    ).fetchone()[0]
                )
                listings.append(
                    ProjectListing(
                        project_key=key,
                        configured=config is not None,
                        registration=registration,
                        pause=read_pause(reader, key),
                        team_generation=None if team is None else int(team[0]),
                        team_state=None if team is None else str(team[1]),
                        live_cells=cells,
                        decommissioned=decommission_status(reader, key) is not None,
                        repo_path=repo,
                        integration_branch=branch,
                        drift=drift,
                    )
                )
        return listings

    def operation(self, operation_id: str) -> ProjectOperation | None:
        row = self._database.execute(
            "SELECT * FROM project_operations WHERE operation_id = ?",
            (operation_id,),
        ).fetchone()
        return None if row is None else _operation(row)

    def operations_for(
        self, project_key: str, *, limit: int = 20
    ) -> list[ProjectOperation]:
        return [
            _operation(row)
            for row in self._database.execute(
                "SELECT * FROM project_operations WHERE project_key = ? "
                "ORDER BY created_at DESC, rowid DESC LIMIT ?",
                (project_key, limit),
            ).fetchall()
        ]

    def archive_preview(self, project_key: str) -> ArchivePreview:
        with self._database.read_snapshot() as reader:
            return self._preview_in(reader, project_key)

    # ------------------------------------------------------------------
    # Register
    # ------------------------------------------------------------------

    def register_replay(
        self, request: RegistrationRequest, *, idempotency_key: str
    ) -> ProjectOperation | None:
        """The operation this exact request already created, or ``None``
        (a read; ``idempotency_key_conflict`` for a reused key)."""

        request = request.normalized()
        digest = self._request_digest("register", request.project_key, _asdict(request))
        return self._replay(None, idempotency_key, digest)

    def validate_registration(self, request: RegistrationRequest) -> Path:
        """The read-only checks (key shape, git probe, Linear id shape,
        profile) with no database access, so a caller may run them off
        the connection's thread. Returns the repository root."""

        return self._validate_registration(request.normalized())

    def register(
        self,
        request: RegistrationRequest,
        *,
        idempotency_key: str,
        actor: str,
        validated_root: Path | None = None,
    ) -> ProjectOperation:
        """Record that the operator added a project, or connected one
        already declared in ``projects.yaml``.

        ``projects.yaml`` (``Settings.projects``) stays the one registry
        the runtime reads; it changes only through a reviewed commit plus
        ``config-adopt``, which a console form cannot drive. This row is
        the operator's durable request and audit record: a project absent
        from the configuration is shown as such, with the adoption step.

        Validation runs before the transaction (``validated_root`` is the
        result of :meth:`validate_registration` a caller already ran); the
        duplicate check and every write run inside it. Registration never
        starts a worker.
        """

        request = request.normalized()
        digest = self._request_digest("register", request.project_key, _asdict(request))
        replay = self._replay(None, idempotency_key, digest)
        if replay is not None:
            return replay
        root = (
            validated_root
            if validated_root is not None
            else self._validate_registration(request)
        )
        config = dict(self._configured()).get(request.project_key)
        source = "dashboard"
        if config is not None:
            same_repo = Path(config.repo_path).resolve() == root
            if not same_repo or config.integration_branch != request.integration_branch:
                raise ProjectRegistryRefused(
                    "config_mismatch",
                    f"project {request.project_key!r} is already declared in "
                    "projects.yaml with a different repository or integration "
                    "branch; connect it with the configured values",
                )
            source = "config"
        stamp = self._now().isoformat()
        with self._database.transaction() as connection:
            replay = self._replay(connection, idempotency_key, digest)
            if replay is not None:
                return replay
            existing = _registration(
                connection.execute(
                    "SELECT * FROM project_registrations WHERE project_key = ?",
                    (request.project_key,),
                ).fetchone()
            )
            if existing is not None:
                raise ProjectRegistryRefused(
                    "duplicate_project",
                    f"project {request.project_key!r} is already registered "
                    f"({existing.state})"
                    + ("; restore it instead" if existing.state == "archived" else ""),
                )
            connection.execute(
                "INSERT INTO project_registrations(project_key, source, repo_path, "
                "integration_branch, linear_project, profile_alias, state, "
                "revision, registered_at, updated_at, archived_at) "
                "VALUES (?, ?, ?, ?, ?, ?, 'active', 1, ?, ?, NULL)",
                (
                    request.project_key,
                    source,
                    str(root),
                    request.integration_branch,
                    request.linear_project,
                    request.profile_alias,
                    stamp,
                    stamp,
                ),
            )
            registration = _registration(
                connection.execute(
                    "SELECT * FROM project_registrations WHERE project_key = ?",
                    (request.project_key,),
                ).fetchone()
            )
            assert registration is not None
            result = {
                "registration": registration.as_dict(),
                "configured": config is not None,
                "workers_started": False,
                "linear_project_verified": False,
            }
            if config is None:
                result["next_step"] = ADOPT_INSTRUCTION
            return self._record(
                connection,
                kind="register",
                project_key=request.project_key,
                idempotency_key=idempotency_key,
                digest=digest,
                state="observed",
                result=result,
                actor=actor,
                event_type=PROJECT_REGISTERED_EVENT,
            )

    def _validate_registration(self, request: RegistrationRequest) -> Path:
        if not _PROJECT_KEY.match(request.project_key):
            raise ProjectRegistryRefused(
                "invalid_project_key",
                "project key must be 1-63 lowercase letters, digits or '-'",
            )
        path = Path(request.repo_path).expanduser()
        if not request.repo_path or not path.is_absolute():
            raise ProjectRegistryRefused(
                "invalid_repository", "repository path must be absolute"
            )
        if not path.is_dir():
            raise ProjectRegistryRefused(
                "invalid_repository", "repository path is not an existing directory"
            )
        root = self._probe.repository_root(path)
        if root is None or root != path.resolve():
            raise ProjectRegistryRefused(
                "invalid_repository",
                "repository path is not the root of a git work tree",
            )
        if not request.integration_branch or not self._probe.branch_exists(
            root, request.integration_branch
        ):
            raise ProjectRegistryRefused(
                "invalid_branch",
                "integration branch does not exist locally or on origin",
            )
        if request.linear_project is not None and not _LINEAR_PROJECT.match(
            request.linear_project
        ):
            raise ProjectRegistryRefused(
                "invalid_linear_project", "Linear project must be an id or slug"
            )
        if request.profile_alias is not None:
            known = set(self._known_profiles())
            if request.profile_alias not in known:
                raise ProjectRegistryRefused(
                    "unknown_profile",
                    "development profile is not one of the configured profiles",
                )
        return root

    # ------------------------------------------------------------------
    # Pause / resume (the existing pause owner, same transaction)
    # ------------------------------------------------------------------

    def pause(
        self, project_key: str, *, idempotency_key: str, actor: str
    ) -> ProjectOperation:
        digest = self._request_digest("pause", project_key, {})
        with self._database.transaction() as connection:
            replay = self._replay(connection, idempotency_key, digest)
            if replay is not None:
                return replay
            self._require_known_in(connection, project_key)
            existing = read_pause(connection, project_key)
            # INFRA-591: a daemon path pause is not "already paused" from
            # the operator's point of view -- ``pause_in`` below takes it
            # over (same transaction, one ``project.paused`` event) so
            # the dashboard's pause always lands, exactly like the CLI
            # ``pause`` intent and the remote console's.
            if existing is not None and existing.actor != PROJECT_PATH_PAUSE_ACTOR:
                raise ProjectRegistryRefused(
                    "already_paused", f"project {project_key!r} is already paused"
                )
            pause = self._pauses.pause_in(
                connection, project_key, reason="paused from the dashboard", actor=actor
            )
            return self._record(
                connection,
                kind="pause",
                project_key=project_key,
                idempotency_key=idempotency_key,
                digest=digest,
                state="observed",
                result={"paused": True, "pause": pause.as_dict()},
                actor=actor,
            )

    def resume(
        self, project_key: str, *, idempotency_key: str, actor: str
    ) -> ProjectOperation:
        digest = self._request_digest("resume", project_key, {})
        with self._database.transaction() as connection:
            replay = self._replay(connection, idempotency_key, digest)
            if replay is not None:
                return replay
            self._require_known_in(connection, project_key)
            try:
                lifted = self._pauses.resume_in(connection, project_key, actor=actor)
            except ProjectArchived:
                raise ProjectRegistryRefused(
                    "archived", f"project {project_key!r} is archived; restore it first"
                ) from None
            if lifted is None:
                raise ProjectRegistryRefused(
                    "not_paused", f"project {project_key!r} is not paused"
                )
            return self._record(
                connection,
                kind="resume",
                project_key=project_key,
                idempotency_key=idempotency_key,
                digest=digest,
                state="observed",
                result={
                    "paused": False,
                    "lifted": lifted.as_dict(),
                    "workers_started": False,
                },
                actor=actor,
            )

    # ------------------------------------------------------------------
    # Archive / restore
    # ------------------------------------------------------------------

    def archive(
        self,
        project_key: str,
        *,
        expected_revision: int,
        preview_digest: str,
        idempotency_key: str,
        actor: str,
    ) -> ProjectOperation:
        """Wind the project down and remove it from the active view.

        Bound to the preview the operator saw: the registration revision
        and the digest of the active work/wind-down effect must both
        still match, else ``stale_revision``/``preview_stale`` with zero
        writes. The effect is the existing pause plus ``archived``; live
        workers are not stopped and the duo is not decommissioned.
        """

        digest = self._request_digest(
            "archive",
            project_key,
            {"expected_revision": expected_revision, "preview": preview_digest},
        )
        stamp = self._now().isoformat()
        with self._database.transaction() as connection:
            replay = self._replay(connection, idempotency_key, digest)
            if replay is not None:
                return replay
            registration = self._require_known_in(connection, project_key)
            revision = 0 if registration is None else registration.revision
            if registration is not None and registration.state == "archived":
                raise ProjectRegistryRefused(
                    "archived", f"project {project_key!r} is already archived"
                )
            if revision != expected_revision:
                raise ProjectRegistryRefused(
                    "stale_revision",
                    f"registration revision is {revision}, not {expected_revision}",
                )
            preview = self._preview_in(connection, project_key)
            active = preview.active_work
            if active:
                raise ProjectRegistryRefused(
                    "active_work",
                    f"project {project_key!r} still has "
                    + ", ".join(f"{b.kind} {b.identity}" for b in active[:10])
                    + (f" and {len(active) - 10} more" if len(active) > 10 else "")
                    + "; next: "
                    + preview.next_command,
                )
            if preview.digest != preview_digest:
                raise ProjectRegistryRefused(
                    "preview_stale",
                    "the project's active work changed since the preview; "
                    "review the new wind-down effect",
                )
            if registration is None:
                config = dict(self._configured())[project_key]
                connection.execute(
                    "INSERT INTO project_registrations(project_key, source, "
                    "repo_path, integration_branch, linear_project, profile_alias, "
                    "state, revision, registered_at, updated_at, archived_at) "
                    "VALUES (?, 'config', ?, ?, NULL, NULL, 'archived', 1, ?, ?, ?)",
                    (
                        project_key,
                        str(config.repo_path),
                        config.integration_branch,
                        stamp,
                        stamp,
                        stamp,
                    ),
                )
            else:
                updated = connection.execute(
                    "UPDATE project_registrations SET state = 'archived', "
                    "revision = revision + 1, updated_at = ?, archived_at = ? "
                    "WHERE project_key = ? AND revision = ? AND state = 'active'",
                    (stamp, stamp, project_key, expected_revision),
                )
                if updated.rowcount != 1:  # pragma: no cover - guarded above
                    raise ProjectRegistryRefused("stale_revision", "revision moved")
            was_paused = preview.paused
            self._pauses.pause_in(
                connection, project_key, reason=ARCHIVE_PAUSE_REASON, actor=actor
            )
            result = {
                "archived": True,
                "paused": True,
                "pause_already_present": was_paused,
                "team_generation": preview.team_generation,
                "decommissioned": False,
                "workers_stopped": False,
                "deleted": [],
            }
            return self._record(
                connection,
                kind="archive",
                project_key=project_key,
                idempotency_key=idempotency_key,
                digest=digest,
                state="observed",
                result=result,
                actor=actor,
                event_type=PROJECT_ARCHIVED_EVENT,
            )

    def restore(
        self,
        project_key: str,
        *,
        expected_revision: int,
        idempotency_key: str,
        actor: str,
    ) -> ProjectOperation:
        """Return an archived project to the active view. The pause archive
        took is lifted (INFRA-615) so the daemon ticks and dispatches it
        again; an operator's own earlier pause stays. Nothing is started."""

        digest = self._request_digest(
            "restore", project_key, {"expected_revision": expected_revision}
        )
        stamp = self._now().isoformat()
        with self._database.transaction() as connection:
            replay = self._replay(connection, idempotency_key, digest)
            if replay is not None:
                return replay
            registration = _registration(
                connection.execute(
                    "SELECT * FROM project_registrations WHERE project_key = ?",
                    (project_key,),
                ).fetchone()
            )
            if registration is None:
                raise ProjectRegistryRefused(
                    "unknown_project", f"project {project_key!r} is not registered"
                )
            if registration.state != "archived":
                raise ProjectRegistryRefused(
                    "not_archived", f"project {project_key!r} is not archived"
                )
            updated = connection.execute(
                "UPDATE project_registrations SET state = 'active', "
                "revision = revision + 1, updated_at = ?, archived_at = NULL "
                "WHERE project_key = ? AND revision = ? AND state = 'archived'",
                (stamp, project_key, expected_revision),
            )
            if updated.rowcount != 1:
                raise ProjectRegistryRefused(
                    "stale_revision",
                    f"registration revision is {registration.revision}, "
                    f"not {expected_revision}",
                )
            # INFRA-615: undo exactly what archive did -- lift the pause
            # archive itself took (its reason), never an operator's own
            # pause that was already there when it archived.
            pause = read_pause(connection, project_key)
            resumed = False
            if pause is not None and pause.reason == ARCHIVE_PAUSE_REASON:
                self._pauses.resume_in(connection, project_key, actor=actor)
                resumed = True
            paused = read_pause(connection, project_key) is not None
            return self._record(
                connection,
                kind="restore",
                project_key=project_key,
                idempotency_key=idempotency_key,
                digest=digest,
                state="observed",
                result={
                    "archived": False,
                    "paused": paused,
                    "resumed": resumed,
                    "workers_started": False,
                    "configured": project_key in dict(self._configured()),
                },
                actor=actor,
                event_type=PROJECT_RESTORED_EVENT,
            )

    # ------------------------------------------------------------------
    # Worker startup (external effect: request, then observed result)
    # ------------------------------------------------------------------

    def request_start(
        self,
        project_key: str,
        *,
        issue_id: str | None,
        idempotency_key: str,
        actor: str,
    ) -> ProjectOperation:
        """Commit an ``accepted`` start request; the caller then runs the
        effect and reports it through :meth:`record_start_result`.

        A replay returns the same operation (still ``accepted`` if its
        result was never recorded -- the caller re-drives it; start-lane
        adopts a live cell, so a re-drive never duplicates one).
        """

        issue = (issue_id or "").strip() or None
        if issue is not None and not _ISSUE_ID.match(issue):
            raise ProjectRegistryRefused(
                "invalid_issue", "issue must look like ABC-123"
            )
        digest = self._request_digest("start_workers", project_key, {"issue": issue})
        with self._database.transaction() as connection:
            replay = self._replay(connection, idempotency_key, digest)
            if replay is not None:
                return replay
            registration = self._require_known_in(connection, project_key)
            if registration is not None and registration.state == "archived":
                raise ProjectRegistryRefused(
                    "archived", f"project {project_key!r} is archived; restore it first"
                )
            if project_key not in dict(self._configured()):
                raise ProjectRegistryRefused(
                    "not_in_desired_configuration",
                    f"project {project_key!r} is registered but not declared in "
                    "the loaded projects.yaml/roles.yaml; workers can only start "
                    "for a configured project",
                )
            in_flight = connection.execute(
                "SELECT operation_id FROM project_operations WHERE project_key = ? "
                "AND kind = 'start_workers' AND state = 'accepted' LIMIT 1",
                (project_key,),
            ).fetchone()
            if in_flight is not None:
                raise ProjectRegistryRefused(
                    "start_in_flight",
                    "a worker start for this project is already accepted",
                    operation_id=str(in_flight["operation_id"]),
                )
            return self._record(
                connection,
                kind="start_workers",
                project_key=project_key,
                idempotency_key=idempotency_key,
                digest=digest,
                state="accepted",
                result={"issue": issue, "effect": "pending"},
                actor=actor,
                event_type=PROJECT_START_REQUESTED_EVENT,
            )

    def record_start_driver(self, operation_id: str, pid: int) -> None:
        """Record the start-lane child now driving an ``accepted`` start
        (one CAS; a settled operation is left untouched)."""

        with self._database.transaction() as connection:
            connection.execute(
                "UPDATE project_operations SET driver_pid = ?, updated_at = ? "
                "WHERE operation_id = ? AND kind = 'start_workers' "
                "AND state = 'accepted'",
                (pid, self._now().isoformat(), operation_id),
            )

    def require_drivable(self, operation: ProjectOperation) -> None:
        """Refuse ``start_in_flight`` while the recorded start-lane child
        of this operation is still alive -- a console that died without
        reaping it must not launch a second one beside it."""

        pid = operation.driver_pid
        if pid is not None and pid_alive(pid):
            raise ProjectRegistryRefused(
                "start_in_flight",
                f"start-lane (pid {pid}) is still running for this operation",
                operation_id=operation.operation_id,
            )

    def record_start_result(
        self, operation_id: str, outcome: StartOutcome
    ) -> ProjectOperation:
        """Record what the effect reported: ``accepted -> observed|failed``
        once. A second report for an already-settled operation writes
        nothing and returns the settled row."""

        stamp = self._now().isoformat()
        with self._database.transaction() as connection:
            row = connection.execute(
                "SELECT * FROM project_operations WHERE operation_id = ? "
                "AND kind = 'start_workers'",
                (operation_id,),
            ).fetchone()
            if row is None:
                raise ProjectRegistryRefused(
                    "unknown_operation", "no such worker-start operation"
                )
            current = _operation(row)
            if current.state != "accepted":
                return current
            state = "observed" if outcome.observed else "failed"
            result = {
                **current.result,
                "effect": state,
                "code": outcome.code,
                "detail": dict(outcome.detail),
            }
            connection.execute(
                "UPDATE project_operations SET state = ?, result_json = ?, "
                "updated_at = ? WHERE operation_id = ? AND state = 'accepted'",
                (state, json.dumps(result, sort_keys=True), stamp, operation_id),
            )
            self._events.append(
                connection,
                EventInput(
                    event_type=(
                        PROJECT_START_OBSERVED_EVENT
                        if outcome.observed
                        else PROJECT_START_FAILED_EVENT
                    ),
                    aggregate_type="project",
                    aggregate_id=current.project_key,
                    actor=current.requested_by,
                    correlation_id=operation_id,
                    payload={
                        "operation_id": operation_id,
                        "project_key": current.project_key,
                        "code": outcome.code,
                    },
                ),
            )
            updated = connection.execute(
                "SELECT * FROM project_operations WHERE operation_id = ?",
                (operation_id,),
            ).fetchone()
            return _operation(updated)

    # ------------------------------------------------------------------
    # Internals
    # ------------------------------------------------------------------

    def _require_known_in(
        self, connection: sqlite3.Connection, project_key: str
    ) -> ProjectRegistration | None:
        registration = _registration(
            connection.execute(
                "SELECT * FROM project_registrations WHERE project_key = ?",
                (project_key,),
            ).fetchone()
        )
        if registration is None and project_key not in dict(self._configured()):
            raise ProjectRegistryRefused(
                "unknown_project", f"project {project_key!r} is not known"
            )
        return registration

    def _preview_in(self, reader: Any, project_key: str) -> ArchivePreview:
        registration = _registration(
            reader.execute(
                "SELECT * FROM project_registrations WHERE project_key = ?",
                (project_key,),
            ).fetchone()
        )
        configured = project_key in dict(self._configured())
        if registration is None and not configured:
            raise ProjectRegistryRefused(
                "unknown_project", f"project {project_key!r} is not known"
            )
        cells = tuple(
            LiveCell(str(row[0]), str(row[1]), str(row[2]))
            for row in reader.execute(
                f"SELECT cell_id, lane_role, state FROM project_cells "
                f"WHERE project_key = ? AND state IN "
                f"({_placeholders(LIVE_CELL_STATES)}) "
                "ORDER BY created_at ASC, rowid ASC",
                (project_key, *LIVE_CELL_STATES),
            ).fetchall()
        )
        sessions = [
            str(row[0])
            for row in reader.execute(
                f"SELECT session_id FROM project_cells WHERE project_key = ? "
                f"AND session_id IS NOT NULL AND state IN "
                f"({_placeholders(LIVE_CELL_STATES)})",
                (project_key, *LIVE_CELL_STATES),
            ).fetchall()
        ]
        blockers = remaining_work_blockers(
            reader,
            project_key=project_key,
            live_sessions=sessions,
            live_cells=[cell.cell_id for cell in cells],
        )
        team = reader.execute(
            f"SELECT generation, state FROM project_teams WHERE project_key = ? "
            f"AND state IN ({_placeholders(LIVE_TEAM_STATES)}) "
            "ORDER BY generation DESC LIMIT 1",
            (project_key, *LIVE_TEAM_STATES),
        ).fetchone()
        open_prs = open_harness_pull_requests(reader, project_key)
        paused = read_pause(reader, project_key) is not None
        revision = 0 if registration is None else registration.revision
        generation = None if team is None else int(team[0])
        team_state = None if team is None else str(team[1])
        digest = _digest(
            {
                "project_key": project_key,
                "revision": revision,
                "paused": paused,
                "team": [generation, team_state],
                "cells": [[c.cell_id, c.lane_role, c.state] for c in cells],
                "blockers": [[b.kind, b.identity, b.detail] for b in blockers],
                "pull_requests": [[b.identity, b.detail] for b in open_prs],
            }
        )
        return ArchivePreview(
            project_key=project_key,
            revision=revision,
            configured=configured,
            paused=paused,
            team_generation=generation,
            team_state=team_state,
            live_cells=cells,
            blockers=blockers,
            digest=digest,
            open_pull_requests=open_prs,
        )

    @staticmethod
    def _request_digest(kind: str, project_key: str, body: Mapping[str, Any]) -> str:
        return _digest({"kind": kind, "project_key": project_key, "body": dict(body)})

    def _replay(
        self,
        connection: sqlite3.Connection | None,
        idempotency_key: str,
        digest: str,
    ) -> ProjectOperation | None:
        if not _IDEMPOTENCY_KEY.match(idempotency_key or ""):
            raise ProjectRegistryRefused(
                "invalid_idempotency_key", "idempotency key is missing or malformed"
            )
        reader = connection if connection is not None else self._database
        row = reader.execute(
            "SELECT * FROM project_operations WHERE idempotency_key = ?",
            (idempotency_key,),
        ).fetchone()
        if row is None:
            return None
        if str(row["request_digest"]) != digest:
            raise ProjectRegistryRefused(
                "idempotency_key_conflict",
                "this idempotency key was already used for a different request",
            )
        return _operation(row, replayed=True)

    def _record(
        self,
        connection: sqlite3.Connection,
        *,
        kind: OperationKind,
        project_key: str,
        idempotency_key: str,
        digest: str,
        state: str,
        result: dict[str, Any],
        actor: str,
        event_type: str | None = None,
    ) -> ProjectOperation:
        operation_id = self._ids()
        stamp = self._now().isoformat()
        connection.execute(
            "INSERT INTO project_operations(operation_id, idempotency_key, kind, "
            "project_key, request_digest, state, result_json, requested_by, "
            "created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                operation_id,
                idempotency_key,
                kind,
                project_key,
                digest,
                state,
                json.dumps(result, sort_keys=True),
                actor,
                stamp,
                stamp,
            ),
        )
        if event_type is not None:
            self._events.append(
                connection,
                EventInput(
                    event_type=event_type,
                    aggregate_type="project",
                    aggregate_id=project_key,
                    actor=actor,
                    correlation_id=operation_id,
                    payload={
                        "operation_id": operation_id,
                        "project_key": project_key,
                        "kind": kind,
                        "state": state,
                    },
                ),
            )
        row = connection.execute(
            "SELECT * FROM project_operations WHERE operation_id = ?",
            (operation_id,),
        ).fetchone()
        return _operation(row)


def _asdict(request: RegistrationRequest) -> dict[str, Any]:
    return {
        "project_key": request.project_key,
        "repo_path": request.repo_path,
        "integration_branch": request.integration_branch,
        "linear_project": request.linear_project,
        "profile_alias": request.profile_alias,
    }
