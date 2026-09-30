"""INFRA-560 slice A: the console's read-only board/explain/projects JSON
read surface.

Every read here reuses the SAME projection functions the ``harness
board``/``explain issue`` CLI commands already render --
``explain.build_board``/``explain.explain_issue`` -- over one
``Database.read_snapshot()`` cut, the same committed-cut boundary
``DatabaseProjectionSource`` already reads the live dashboard projection
through. There is no second work-graph projection here.
``ProjectRegistry.list_projects``/``archive_preview`` back the project
list and archive-preview reads, over the SAME registry
``remote/project_console.py`` (INFRA-353) and the INFRA-560 slice B write
API use -- one registry, one durable source of truth.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from hermes_orchestrator import background_jobs, explain
from hermes_orchestrator.db import Database
from hermes_orchestrator.project_registry import (
    ProjectListing,
    ProjectOperation,
    ProjectRegistry,
    ProjectRegistryRefused,
)

#: How many recent operations each project listing carries -- the same
#: default ``ProjectRegistry.operations_for``/the HTML project detail page
#: already use.
_OPERATIONS_LIMIT = 20

#: The only ``ProjectOperation.result`` keys the project list carries: the
#: start's validated issue id, its typed outcome code and its effect state
#: (``pending``/``observed``/``failed``). Every other result field --
#: notably a start's ``detail``, which can echo start-lane output -- never
#: leaves the registry here, as ``project_console.REFUSAL_TEXT``'s own
#: rule says ("The refusal's own ``detail`` ... never renders").
_OPERATION_RESULT_KEYS = ("issue", "code", "effect")


def _operation_dict(operation: ProjectOperation) -> dict[str, Any]:
    return {
        "operation_id": operation.operation_id,
        "kind": operation.kind,
        "project_key": operation.project_key,
        "state": operation.state,
        "observed": operation.state == "observed",
        "result": {
            key: operation.result[key]
            for key in _OPERATION_RESULT_KEYS
            if key in operation.result
        },
        "requested_by": operation.requested_by,
        "created_at": operation.created_at,
        "updated_at": operation.updated_at,
    }


def _project_dict(
    item: ProjectListing, operations: Sequence[ProjectOperation]
) -> dict[str, Any]:
    registration = item.registration
    return {
        "key": item.project_key,
        # No separate display name exists in the domain model
        # (``config.ProjectConfig`` has no ``name`` field, only the
        # registered/configured ``project_key`` and an operator short id
        # used for seat titles) -- the project's own key IS its name.
        "name": item.project_key,
        "repo_path": item.repo_path,
        "integration_branch": item.integration_branch,
        "state": "archived" if item.archived else "active",
        "revision": item.revision,
        "configured": item.configured,
        "linear_project": None if registration is None else registration.linear_project,
        "drift": list(item.drift),
        "operations": [_operation_dict(operation) for operation in operations],
    }


@dataclass(frozen=True)
class BoardApi:
    """The read surface ``GET /dashboard/api/board``, ``/explain/{id}``,
    ``/projects`` and ``/projects/{key}/archive-preview`` are built over.

    ``database`` backs ``build_board``/``explain_issue`` through one
    ``read_snapshot()`` cut per call -- the same durable read boundary
    ``DatabaseProjectionSource`` already uses for the live dashboard
    projection, never a second sqlite connection and never a second
    projection. ``slot_limit`` is ``execution_occupancy.
    configured_slot_limit`` bound to this runtime's settings -- the SAME
    resolver the ``board``/``explain`` CLI commands read
    (``cli._orientation_slot_limits``). ``project_keys`` is this
    console's configured project list (``tuple(github_repos)``, the same
    set ``DatabaseProjectionSource``/``_ConsoleStatusSource`` already
    key off) -- a board or explain request naming a project outside it
    is an unknown project (404), never an empty-but-200 board.
    ``registry``, when wired (INFRA-353's ``ProjectConsole.registry``,
    the SAME registry the slice B write API acts on), backs the project
    list and archive-preview reads; ``None`` means those two routes
    refuse closed. ``jobs_config_dir`` is the ``config`` directory whose
    ``jobs.yaml`` the daemon loads (INFRA-559) and ``state_dir`` the
    directory job logs live under; each ``None`` leaves that part out of
    the jobs read (no ``configured`` marking, no ``log_path``).
    """

    database: Database
    slot_limit: Callable[[str], int]
    project_keys: Callable[[], Sequence[str]]
    registry: ProjectRegistry | None = None
    jobs_config_dir: Path | None = None
    state_dir: Path | None = None
    now: Callable[[], datetime] = lambda: datetime.now(UTC)

    def board(self, project_key: str) -> dict[str, Any] | None:
        """``explain.build_board(...).as_dict()`` for one configured
        project, or ``None`` for a project outside ``project_keys()``
        (the route refuses 404 ``unknown_project``)."""

        if project_key not in self.project_keys():
            return None
        with self.database.read_snapshot() as reader:
            board = explain.build_board(
                reader,
                project_key,
                now=self.now(),
                slot_limit=self.slot_limit(project_key),
            )
        return board.as_dict()

    def explain_issue(self, issue_id: str) -> dict[str, Any] | None:
        """``explain.explain_issue(...).as_dict()``, or ``None`` when the
        issue names no known admission/claim/lease/review row at all, or
        belongs to a project outside ``project_keys()`` (the route refuses
        404 ``unknown_issue`` either way -- this console does not answer
        for another project's issues)."""

        with self.database.read_snapshot() as reader:
            project_key = explain.issue_project(reader, issue_id)
            if project_key is None or project_key not in self.project_keys():
                return None
            explanation = explain.explain_issue(
                reader,
                issue_id,
                now=self.now(),
                slot_limit=self.slot_limit(project_key),
            )
        return explanation.as_dict()

    def projects(self) -> list[dict[str, Any]] | None:
        """Every configured or registered project, or ``None`` when no
        registry is wired (the route refuses 503
        ``projects_unavailable``)."""

        if self.registry is None:
            return None
        return [
            _project_dict(
                item,
                self.registry.operations_for(
                    item.project_key, limit=_OPERATIONS_LIMIT
                ),
            )
            for item in self.registry.list_projects()
        ]

    def jobs(self) -> dict[str, Any]:
        """Every INFRA-559 ``background_jobs`` row through
        ``background_jobs.read_job_rows`` -- the read the ``board`` CLI
        renders, over one ``read_snapshot()`` cut -- with the rows
        ``jobs.yaml`` no longer names marked ``configured: false`` (via
        ``configured_job_names``, as ``board`` does). ``jobs_error`` is the
        jobs.yaml load error, if any."""

        configured: frozenset[str] | None = None
        error: str | None = None
        if self.jobs_config_dir is not None:
            configured, error = background_jobs.configured_job_names(
                self.jobs_config_dir
            )
        with self.database.read_snapshot() as reader:
            rows = background_jobs.read_job_rows(
                reader, state_dir=self.state_dir, configured=configured
            )
        if self.jobs_config_dir is not None and error is None:
            error = background_jobs.unconfigured_rows_note(
                self.jobs_config_dir, rows
            )
        return {"jobs": [row.as_dict() for row in rows], "jobs_error": error}

    def archive_preview(self, project_key: str) -> dict[str, Any] | None:
        """The INFRA-353 archive wind-down preview, or ``None`` for an
        unknown project (the registry's own ``unknown_project`` refusal)
        or when no registry is wired -- the route tells the two apart by
        checking ``registry`` itself (503 ``projects_unavailable`` vs 404
        ``unknown_project``)."""

        if self.registry is None:
            return None
        try:
            preview = self.registry.archive_preview(project_key)
        except ProjectRegistryRefused as refusal:
            if refusal.reason_code == "unknown_project":
                return None
            raise
        return {
            "project_key": preview.project_key,
            "revision": preview.revision,
            "configured": preview.configured,
            "paused": preview.paused,
            "team_generation": preview.team_generation,
            "team_state": preview.team_state,
            "live_cells": [
                {
                    "cell_id": cell.cell_id,
                    "lane_role": cell.lane_role,
                    "state": cell.state,
                }
                for cell in preview.live_cells
            ],
            "blockers": [blocker.as_dict() for blocker in preview.blockers],
            # INFRA-615: archive refuses while any of these remain.
            "open_pull_requests": [
                blocker.as_dict() for blocker in preview.open_pull_requests
            ],
            "active_work": [blocker.as_dict() for blocker in preview.active_work],
            "next_command": preview.next_command,
            "digest": preview.digest,
            "effects": list(preview.effects),
        }
