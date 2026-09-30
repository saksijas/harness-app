"""Durable operator pauses that hold a project's admitted work.

INFRA-234: the remote console's ``pause``/``resume`` intents were
defined at the strict boundary (``hermes_tools.PauseCommand`` /
``ResumeCommand``) with no handler wired to real state, so an operator
who sent one got ``intent_unavailable`` -- an unexecutable intent
pretending to be a control surface. This module is the durable state
those intents act on: a row in ``project_pauses`` exists iff the
project is currently paused (see migration ``0064_project_pauses``),
so pausing and resuming are simple insert/delete operations rather
than a flag with a history of transitions to reconcile.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventInput, EventStore

#: INFRA-591: the requester recorded on a pause the daemon takes because
#: a configured project's ``repo_path`` is missing. Only a pause with
#: this actor is lifted automatically when the path returns; an
#: operator's (or an archive's) pause is never touched.
PROJECT_PATH_PAUSE_ACTOR = "daemon:project-path"


def project_path_missing_reason(path: Path) -> str:
    return (
        f"project_path_missing: {path} does not exist; resumes "
        "automatically when the path returns"
    )


@dataclass(frozen=True, slots=True)
class ProjectPathReconciliation:
    """What one :meth:`ProjectPauses.reconcile_project_paths` pass changed."""

    paused: tuple[str, ...] = ()
    resumed: tuple[str, ...] = ()


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _require(value: str, field_name: str) -> str:
    if not value or not value.strip():
        raise ValueError(f"{field_name} must not be blank")
    return value


class ProjectArchived(ValueError):
    """INFRA-353: the project is archived, so its wind-down pause is not
    lifted by a plain resume -- from any surface (console action, CLI
    intent, dashboard). Restore it first (which keeps the pause), then
    resume. Raised before any write."""

    refusal = "project_archived"

    def __init__(self, project_key: str) -> None:
        super().__init__("project_archived")
        self.project_key = project_key


@dataclass(frozen=True, slots=True)
class ProjectPause:
    """One durable record of an operator holding a project's work."""

    project_key: str
    reason: str
    actor: str
    paused_at: str

    def as_dict(self) -> dict[str, object]:
        return {
            "project_key": self.project_key,
            "reason": self.reason,
            "actor": self.actor,
            "paused_at": self.paused_at,
        }

    def describe(self) -> str:
        """The ONE human sentence every read surface prints for this
        pause (INFRA-410).

        The graph's ``wait_reason``, a paused node's ``parked_reason``,
        the dashboard's idle note and ``work-graph show`` all render
        this exact string, so an operator reading any two of them sees
        the same reason, requester and instant -- never two phrasings
        of one durable row.
        """

        return (
            f"paused ({self.reason}, requested by {self.actor} "
            f"at {self.paused_at})"
        )


def read_pause(
    reader: Database | sqlite3.Connection, project_key: str
) -> ProjectPause | None:
    """``project_key``'s live pause row, or ``None`` when it is not
    paused -- a pure read, on the caller's own connection/snapshot.

    INFRA-410: the graph snapshot needs the pause at exactly the cut it
    derives everything else from, and it has no ``EventStore`` (a graph
    read never journals), so this is a plain function rather than a
    method on :class:`ProjectPauses`. ``reader`` is anything with
    ``execute`` returning ``sqlite3.Row``s -- a
    :class:`~hermes_orchestrator.db.Database`, a savepoint-scoped
    reader, or a raw connection already inside a caller's transaction.
    """

    row = reader.execute(
        "SELECT project_key, reason, actor, paused_at "
        "FROM project_pauses WHERE project_key = ?",
        (project_key,),
    ).fetchone()
    if row is None:
        return None
    return ProjectPause(
        project_key=str(row["project_key"]),
        reason=str(row["reason"]),
        actor=str(row["actor"]),
        paused_at=str(row["paused_at"]),
    )


class ProjectPauses:
    """Pause and resume projects, durably and idempotently."""

    def __init__(
        self,
        database: Database,
        *,
        events: EventStore,
        now: Callable[[], datetime] | None = None,
    ) -> None:
        self._database = database
        self._events = events
        self._now = now or _utc_now

    def pause_in(
        self,
        connection: sqlite3.Connection,
        project_key: str,
        *,
        reason: str,
        actor: str,
    ) -> ProjectPause:
        """Pause a project inside the caller's transaction, idempotently.

        A project already paused by a durable-equivalent requester is
        returned unchanged -- neither its recorded reason/actor/timestamp
        nor the event log is touched -- so a retried pause request never
        produces a second ``project.paused`` event.

        INFRA-591: the one exception is TAKEOVER -- an existing row whose
        actor is :data:`PROJECT_PATH_PAUSE_ACTOR` (the daemon's own
        missing-path hold) is rewritten in place, in this same
        transaction, when a different actor pauses the same project.
        That row's reason and actor become the new caller's, and one more
        ``project.paused`` event is journaled for them. Without this, an
        operator's (or an archive's) pause taken while the daemon's path
        pause is active would keep ``actor=daemon:project-path`` and the
        next tick's ``reconcile_project_paths`` would auto-lift it as
        soon as the path returned -- silently dropping a hold the
        operator (or ``restore``) promised would stay.
        """

        _require(project_key, "project_key")
        _require(reason, "reason")
        _require(actor, "actor")

        existing = read_pause(connection, project_key)
        takeover = (
            existing is not None
            and existing.actor == PROJECT_PATH_PAUSE_ACTOR
            and actor != PROJECT_PATH_PAUSE_ACTOR
        )
        if existing is not None and not takeover:
            return existing

        stamp = self._now().isoformat()
        if takeover:
            connection.execute(
                "UPDATE project_pauses SET reason = ?, actor = ?, paused_at = ? "
                "WHERE project_key = ?",
                (reason, actor, stamp, project_key),
            )
        else:
            connection.execute(
                "INSERT INTO project_pauses(project_key, reason, actor, paused_at) "
                "VALUES (?, ?, ?, ?)",
                (project_key, reason, actor, stamp),
            )
        self._events.append(
            connection,
            EventInput(
                event_type="project.paused",
                aggregate_type="project",
                aggregate_id=project_key,
                actor=actor,
                payload={"project_key": project_key, "reason": reason},
            ),
        )
        return ProjectPause(
            project_key=project_key, reason=reason, actor=actor, paused_at=stamp
        )

    def pause(
        self, project_key: str, *, reason: str, actor: str
    ) -> ProjectPause:
        """Standalone wrapper around :meth:`pause_in` for callers with no
        open transaction of their own."""

        with self._database.transaction() as connection:
            return self.pause_in(
                connection, project_key, reason=reason, actor=actor
            )

    def resume_in(
        self,
        connection: sqlite3.Connection,
        project_key: str,
        *,
        actor: str,
    ) -> ProjectPause | None:
        """Resume a project inside the caller's transaction.

        Deletes the live pause row exactly once and journals
        ``project.resumed``; a project that was not paused is left
        untouched and nothing is journaled -- ``None`` tells the caller
        there was no pause to lift. An archived project (INFRA-353)
        refuses with :class:`ProjectArchived` and zero writes.
        """

        _require(project_key, "project_key")
        _require(actor, "actor")

        # Lazy: project_registry composes this module.
        from hermes_orchestrator.project_registry import project_is_archived

        if project_is_archived(connection, project_key):
            raise ProjectArchived(project_key)
        pause = read_pause(connection, project_key)
        if pause is None:
            return None

        connection.execute(
            "DELETE FROM project_pauses WHERE project_key = ?", (project_key,)
        )
        self._events.append(
            connection,
            EventInput(
                event_type="project.resumed",
                aggregate_type="project",
                aggregate_id=project_key,
                actor=actor,
                payload={"project_key": project_key, "reason": pause.reason},
            ),
        )
        return pause

    def resume(self, project_key: str, *, actor: str) -> ProjectPause | None:
        """Standalone wrapper around :meth:`resume_in` for callers with
        no open transaction of their own."""

        with self._database.transaction() as connection:
            return self.resume_in(connection, project_key, actor=actor)

    def is_paused(self, project_key: str) -> bool:
        return read_pause(self._database, project_key) is not None

    def active(self) -> list[ProjectPause]:
        rows = self._database.execute(
            "SELECT project_key, reason, actor, paused_at FROM project_pauses "
            "ORDER BY paused_at ASC"
        ).fetchall()
        return [
            ProjectPause(
                project_key=str(row["project_key"]),
                reason=str(row["reason"]),
                actor=str(row["actor"]),
                paused_at=str(row["paused_at"]),
            )
            for row in rows
        ]

    def paused_projects(self) -> frozenset[str]:
        return frozenset(pause.project_key for pause in self.active())

    def reconcile_project_paths(
        self, repo_paths: Mapping[str, Path]
    ) -> ProjectPathReconciliation:
        """INFRA-591: hold exactly the projects whose path is missing.

        A configured project whose ``repo_path`` is not a directory is
        paused on its own (actor :data:`PROJECT_PATH_PAUSE_ACTOR`, one
        ``project.paused`` event), so the daemon keeps every other
        project running instead of refusing to start. When the path is
        back, that pause -- and only a pause with that actor -- is
        lifted (one ``project.resumed`` event); no hand step. An
        existing pause of any other actor is left as it is either way.
        A steady state (still missing and paused, or present and not
        path-paused) writes nothing, so every tick may call this.
        """

        paused: list[str] = []
        resumed: list[str] = []
        for project_key, path in sorted(repo_paths.items()):
            present = path.is_dir()
            current = read_pause(self._database, project_key)
            if not present and current is None:
                with self._database.transaction() as connection:
                    if read_pause(connection, project_key) is None:
                        self.pause_in(
                            connection,
                            project_key,
                            reason=project_path_missing_reason(path),
                            actor=PROJECT_PATH_PAUSE_ACTOR,
                        )
                        paused.append(project_key)
            elif (
                present
                and current is not None
                and current.actor == PROJECT_PATH_PAUSE_ACTOR
            ):
                try:
                    with self._database.transaction() as connection:
                        again = read_pause(connection, project_key)
                        if again is not None and (
                            again.actor == PROJECT_PATH_PAUSE_ACTOR
                        ):
                            self.resume_in(
                                connection,
                                project_key,
                                actor=PROJECT_PATH_PAUSE_ACTOR,
                            )
                            resumed.append(project_key)
                except ProjectArchived:
                    # An archived project stays paused until it is
                    # restored; its own resume path lifts the pause.
                    continue
        return ProjectPathReconciliation(paused=tuple(paused), resumed=tuple(resumed))
