"""INFRA-551: the post-merge A/B comparison of a project's newest merge.

After a merge lands on a project's integration branch the harness runs
the project's configured comparison (``ProjectConfig.post_merge_ab``):
``capture_argv`` produces the candidate arm in a dedicated checkout of
the merged sha, then ``diff_argv`` compares it against the reference
arm. The comparison never gates a merge -- it runs AFTER the merge, in a
detached child process, off the daemon tick.

State lives in the CI ledger's own journal: every event is on aggregate
``ci_merge_ledger`` / ``<merge_sha>`` (the ledger row's identity), so
there is no second ledger and no migration.

* ``ci_window.post_merge_ab_started`` -- a run was claimed
  (event id ``event:post_merge_ab.started:<run_id>``);
* ``ci_window.post_merge_ab_finished`` -- its result was recorded
  (``event:post_merge_ab.finished:<run_id>``; ``passed``, ``regressed``
  or ``errored``);
* ``ci_window.post_merge_ab_retry_granted`` -- ``post-merge-ab-retry``
  reset an exhausted merge's attempts;
* ``ci_window.post_merge_ab_attempts_exhausted`` -- journalled once per
  (merge, grant) when the attempts run out; ``explain``/``stuck`` show
  it as a project fence until a grant or a newer merge lifts it.

A finished event also records ``contains``: the failed older merges the
run's head is proven (``git merge-base --is-ancestor``) to contain, for
a ``passed`` run only. INFRA-550's named-check rule reads it: a newer
head supersedes an A/B regression only once its own run passed AND
contains the failed merge.

A regression moves the merge's ledger row to ``failed`` with provider
``post_merge_ab`` (:meth:`CiWindow.prove_post_merge_ab_regression_in` +
:meth:`CiWindow.record_origin_failure_in`) in the SAME transaction as the
finished event, so the ordinary CI settlement tick registers the CI
repair for it -- Reviewer fix when bounded, Builder otherwise -- exactly
like any other CI failure. ``PostMergeAbStep.failure_recorded`` names the
rows moved to ``failed``; the tick sets ``routed`` only for those with a
registered repair. An errored run (crash, timeout, no regression
JSON) is never a regression: it is retried, bounded by
``max_attempts``, then refused with ``post_merge_ab_attempts_exhausted``
until ``post-merge-ab-retry`` grants more.

One run at a time host-wide (the state database is one host's): a claim
is refused while any started run has no finished event, and every step
settles every project's runs -- including one whose config was removed
(recorded, never routed) -- so no run holds the slot past its lease.

A new run starts only while the system executes
(``system_winddown.execution_allowed``) and no host memory pressure
holds new children (``resources.host_pressure_hold``); otherwise the
step reports ``held`` (``paused`` / ``host_pressure``) and writes
nothing -- a wait the next eligible tick ends on its own. Settling a
run that is already running is never held.

The detached child is a ``processes.ProcessRegistry`` lease of kind
``post_merge_ab`` (the runtime applier's precedent,
``post_merge.PostMergeAdvance._bind_spawned_applier``): the lease and
its ``ci_window.post_merge_ab_spawned`` binding commit in one
transaction right after ``Popen``, the capture and diff commands run in
the wrapper's own process group, and a lease-expired run is stopped
through the registry's identity-checked ``request_stop`` -- by any
runner, a restarted one included. ``result.json`` stays the handoff.
Run as ``python -m hermes_orchestrator.post_merge_ab <spec.json>`` this
module is the child: it checks the sha out, runs both commands under one
deadline, and writes ``result.json`` atomically.
"""

from __future__ import annotations

import contextlib
import dataclasses
import json
import os
import signal
import subprocess
import sys
import time
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import psutil

from hermes_orchestrator import resources, system_winddown
from hermes_orchestrator.ci_window import POST_MERGE_AB_FINISHED
from hermes_orchestrator.circleci import sanitize_text
from hermes_orchestrator.config import PolicyConfig, PostMergeAbConfig, ProjectConfig
from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventInput, EventStore
from hermes_orchestrator.processes import (
    ACTIVE_STATES,
    ProcessLease,
    ProcessLeaseInput,
    ProcessRegistry,
    StopBlocked,
)

STARTED = "ci_window.post_merge_ab_started"
FINISHED = POST_MERGE_AB_FINISHED
RETRY_GRANTED = "ci_window.post_merge_ab_retry_granted"
#: The run's process-lease binding: journalled in the SAME transaction
#: as the ``ProcessRegistry`` lease row, so neither exists without the
#: other (``event:post_merge_ab.spawned:<run_id>``).
SPAWNED = "ci_window.post_merge_ab_spawned"
#: The ``process_leases.kind`` of the detached child.
LEASE_KIND = "post_merge_ab"
#: Journalled once per ``(merge, retry grant)`` when the newest merge's
#: attempts are exhausted; ``explain``/``stuck`` surface it as a fence
#: until ``post-merge-ab-retry`` grants more (or a newer merge lands).
EXHAUSTED = "ci_window.post_merge_ab_attempts_exhausted"
AGGREGATE = "ci_merge_ledger"

CODE_ATTEMPTS_EXHAUSTED = "post_merge_ab_attempts_exhausted"
CODE_NOT_CONFIGURED = "post_merge_ab_not_configured"
CODE_NOT_EXHAUSTED = "post_merge_ab_not_exhausted"

#: ``PostMergeAbStep.held``: a new run waits (nothing is written) while
#: system execution is wound down, or while host memory pressure holds
#: new children. The next eligible tick starts it; nothing clears it.
HELD_PAUSED = "paused"
HELD_HOST_PRESSURE = "host_pressure"

#: The child imports the SAME package as the parent: its own src root
#: is prepended to the child's ``PYTHONPATH``.
_SRC_ROOT = Path(__file__).resolve().parents[1]
#: Environment variables that would point git at a repository other
#: than the one rooted at the checkout; the child never passes them on.
_GIT_LOCATION_ENV = frozenset(
    {
        "GIT_DIR",
        "GIT_WORK_TREE",
        "GIT_INDEX_FILE",
        "GIT_COMMON_DIR",
        "GIT_OBJECT_DIRECTORY",
        "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    }
)

#: How long after an errored run the same merge is tried again.
RETRY_BACKOFF = timedelta(minutes=5)
#: Beyond the configured timeout, how long a run with no result file may
#: stay claimed before the parent records it errored ("runner lost").
LEASE_GRACE = timedelta(minutes=2)
#: Bound on the diff report kept in the journal.
_REPORT_LIMIT = 4000
#: Bound on the stdout read from the capture and diff commands when the
#: diff report is not written to ``{report_path}``. The report FILE is
#: read whole.
_STDOUT_LIMIT = 16 * 1024 * 1024
#: Bound on older merges named as covered by one run, and on the failed
#: merges a run checks it contains.
_COVERS_LIMIT = 50
#: The argv placeholders substituted into ``capture_argv``/``diff_argv``.
PLACEHOLDERS = ("{merge_sha}", "{checkout}", "{report_path}")
#: The documented line form of the capture's sha echo (the JSON form is
#: an object with a string ``"sha"``).
CAPTURED_SHA_PREFIX = "captured_sha="


class PostMergeAbRefused(Exception):
    """A typed post-merge A/B refusal; ``code`` is registered in
    :mod:`hermes_orchestrator.refusals`."""

    def __init__(self, message: str, *, code: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True, slots=True)
class PostMergeAbStep:
    """What one runner step did for one project."""

    #: ``(merge_sha, outcome)`` recorded this step (this project's).
    recorded: tuple[tuple[str, str], ...] = ()
    #: Merges whose ledger row a regression moved to ``failed`` this step.
    failure_recorded: tuple[str, ...] = ()
    #: Of those, the merges that have a registered CI repair after the
    #: settlement tick's ledger pass (set by ``CiSettlementTick``; the
    #: runner alone never claims a route).
    routed: tuple[str, ...] = ()
    #: The merge a run was started for this step.
    started: str | None = None
    #: A run already in flight (this project's or, host-wide, another's).
    running: str | None = None
    #: Older merges the started run covers (never run on their own).
    covers: tuple[str, ...] = ()
    #: ``(merge_sha, code)`` when the newest merge is refused a run.
    refusal: tuple[str, str] | None = None
    #: Why a run that would start now waits instead (``HELD_PAUSED`` /
    #: ``HELD_HOST_PRESSURE``); nothing was written for it.
    held: str | None = None


@dataclass(frozen=True, slots=True)
class _Run:
    run_id: str
    project_key: str
    merge_sha: str
    run_dir: Path
    deadline: datetime
    #: Older merges this run covers, newest first (never run on their own).
    covers: tuple[str, ...] = ()
    #: The newest older merge that had a run of its own (the range start).
    baseline: str | None = None
    #: Failed older merges the child checks the merge sha contains.
    ancestors: tuple[str, ...] = ()

    @classmethod
    def from_payload(cls, payload: Mapping[str, Any]) -> _Run:
        return cls(
            run_id=str(payload["run_id"]),
            project_key=str(payload["project_key"]),
            merge_sha=str(payload["merge_sha"]),
            run_dir=Path(payload["run_dir"]),
            deadline=datetime.fromisoformat(str(payload["deadline"])),
            covers=tuple(str(each) for each in payload.get("covers", ())),
            baseline=(
                None if payload.get("baseline") is None else str(payload["baseline"])
            ),
            ancestors=tuple(str(each) for each in payload.get("ancestors", ())),
        )


class PostMergeAbRunner:
    """Claims, spawns, and records post-merge A/B runs.

    :meth:`step` is synchronous and quick (no child is ever waited on),
    so the async settlement tick calls it inline.
    """

    def __init__(
        self,
        *,
        database: Database,
        window: Any,
        projects: Mapping[str, ProjectConfig],
        run_root: Path,
        now: Callable[[], datetime] | None = None,
        python: str | None = None,
        retry_backoff: timedelta = RETRY_BACKOFF,
        lease_grace: timedelta = LEASE_GRACE,
        processes: ProcessRegistry | None = None,
        host_policy: PolicyConfig | None = None,
    ) -> None:
        self._database = database
        self._events = EventStore(database)
        self._window = window
        self._projects = dict(projects)
        self._run_root = run_root
        self._now = now or (lambda: datetime.now(UTC))
        self._python = python or sys.executable
        self._retry_backoff = retry_backoff
        self._lease_grace = lease_grace
        #: The one process-identity mechanism: each run's wrapper is a
        #: ``post_merge_ab`` lease, stopped only through ``request_stop``.
        self._processes = processes or ProcessRegistry(database, self._events)
        #: ``resources.host_pressure_hold``'s policy (the daemon's).
        self._host_policy = host_policy
        #: Children this process spawned, by run id, reaped on later steps.
        self._children: dict[str, subprocess.Popen[bytes]] = {}
        #: Their lease ids, by run id (the durable binding is the
        #: ``SPAWNED`` event; this only saves a read when reaping).
        self._lease_ids: dict[str, str] = {}

    # -- the step ---------------------------------------------------------

    def step(self, project_key: str) -> PostMergeAbStep | None:
        """Settle this project's finished run, then start the next one.

        ``None`` for a project with no ``post_merge_ab`` (zero reads of
        the journal, zero writes).
        """

        project = self._projects.get(project_key)
        if project is None or project.post_merge_ab is None:
            return None
        self._reap()
        recorded: list[tuple[str, str]] = []
        failure_recorded: list[str] = []
        # Every in-flight run host-wide is settled here, not only this
        # project's: the one-run slot is host-wide, so a run of a project
        # that is never stepped (its post_merge_ab config was removed)
        # must still finish or lease-expire, or it would hold the slot
        # for every project forever.
        for run in self._running(None):
            outcome = self._settle(run)
            if outcome is None or run.project_key != project_key:
                continue
            recorded.append((run.merge_sha, outcome[0]))
            if outcome[1]:
                failure_recorded.append(run.merge_sha)
        start = self._maybe_start(project_key, project, project.post_merge_ab)
        return dataclasses.replace(
            start,
            recorded=tuple(recorded),
            failure_recorded=tuple(failure_recorded),
        )

    def join(self, timeout: float) -> None:
        """Wait up to ``timeout`` seconds for every child this process
        spawned (tests and shutdown; the daemon never calls it)."""

        end = time.monotonic() + timeout
        for child in list(self._children.values()):
            with contextlib.suppress(subprocess.TimeoutExpired):
                child.wait(timeout=max(0.0, end - time.monotonic()))
        self._reap()

    # -- reading the journal ----------------------------------------------

    def _running(self, project_key: str | None) -> list[_Run]:
        """Started runs with no finished event; every project's when
        ``project_key`` is ``None`` (the host-wide serialisation read)."""

        rows = self._database.execute(
            "SELECT s.aggregate_id, s.payload_json FROM events s "
            "WHERE s.event_type = ? AND s.aggregate_type = ? "
            "AND NOT EXISTS (SELECT 1 FROM events f WHERE f.event_id = "
            "'event:post_merge_ab.finished:' || "
            "json_extract(s.payload_json, '$.run_id')) "
            "ORDER BY s.sequence ASC",
            (STARTED, AGGREGATE),
        ).fetchall()
        runs: list[_Run] = []
        for row in rows:
            payload = json.loads(str(row["payload_json"]))
            if project_key is not None and payload["project_key"] != project_key:
                continue
            runs.append(_Run.from_payload(payload))
        return runs

    def _journal(
        self, connection: Any, project_key: str, merge_sha: str
    ) -> list[tuple[str, dict[str, Any], str]]:
        """This merge's A/B events, oldest first: (type, payload, at)."""

        rows = connection.execute(
            "SELECT event_type, payload_json, occurred_at FROM events "
            "WHERE aggregate_type = ? AND aggregate_id = ? "
            "AND event_type IN (?, ?, ?) ORDER BY sequence ASC",
            (AGGREGATE, merge_sha, STARTED, FINISHED, RETRY_GRANTED),
        ).fetchall()
        journal = []
        for row in rows:
            payload = json.loads(str(row["payload_json"]))
            if payload.get("project_key") == project_key:
                journal.append(
                    (str(row["event_type"]), payload, str(row["occurred_at"]))
                )
        return journal

    @staticmethod
    def _since_last_grant(
        journal: list[tuple[str, dict[str, Any], str]],
    ) -> list[tuple[str, dict[str, Any], str]]:
        last = max(
            (i for i, (kind, _, _) in enumerate(journal) if kind == RETRY_GRANTED),
            default=-1,
        )
        return journal[last + 1 :]

    def _target(self, connection: Any, project_key: str, branch: str) -> Any:
        """The newest merge on the integration branch: the only one run."""

        return connection.execute(
            "SELECT rowid, merge_sha FROM ci_merge_ledger "
            "WHERE project_key = ? AND integration_branch = ? "
            "ORDER BY rowid DESC LIMIT 1",
            (project_key, branch),
        ).fetchone()

    # -- starting a run ---------------------------------------------------

    def _maybe_start(
        self, project_key: str, project: ProjectConfig, config: PostMergeAbConfig
    ) -> PostMergeAbStep:
        """Claim and spawn the newest merge's run; the start fields of
        the step (``started``/``running``/``covers``/``refusal``/``held``).
        """

        now = self._now()
        run_id = uuid.uuid4().hex
        run_dir = self._run_root / run_id
        with self._database.transaction() as connection:
            target = self._target(connection, project_key, project.integration_branch)
            if target is None:
                return PostMergeAbStep()
            merge_sha = str(target["merge_sha"])
            busy = self._running(None)
            if busy:
                return PostMergeAbStep(running=busy[0].merge_sha)
            journal = self._since_last_grant(
                self._journal(connection, project_key, merge_sha)
            )
            finished = [p for kind, p, _ in journal if kind == FINISHED]
            if any(p["outcome"] in ("passed", "regressed") for p in finished):
                return PostMergeAbStep()
            attempts = sum(1 for kind, _, _ in journal if kind == STARTED)
            if attempts >= config.max_attempts:
                self._journal_exhausted(
                    connection, project_key, project, merge_sha, attempts, now
                )
                return PostMergeAbStep(refusal=(merge_sha, CODE_ATTEMPTS_EXHAUSTED))
            if finished:
                last_at = datetime.fromisoformat(
                    next(at for kind, _, at in reversed(journal) if kind == FINISHED)
                )
                if now < last_at + self._retry_backoff:
                    return PostMergeAbStep()
            # Only the START waits on these (a wait, not a refusal: no
            # write, and the next eligible tick starts the run). Every
            # settle above ran regardless.
            if not system_winddown.execution_allowed(connection):
                return PostMergeAbStep(held=HELD_PAUSED)
            if (
                resources.host_pressure_hold(
                    connection, now=now, policy=self._host_policy
                )
                is not None
            ):
                return PostMergeAbStep(held=HELD_HOST_PRESSURE)
            covers, baseline = self._covers(connection, project_key, project, target)
            ancestors = self._failed_ancestors(connection, project_key, project, target)
            deadline = now + timedelta(seconds=config.timeout_seconds)
            deadline += self._lease_grace
            self._events.append(
                connection,
                EventInput(
                    event_type=STARTED,
                    aggregate_type=AGGREGATE,
                    aggregate_id=merge_sha,
                    event_id=f"event:post_merge_ab.started:{run_id}",
                    occurred_at=now.isoformat(),
                    payload={
                        "project_key": project_key,
                        "merge_sha": merge_sha,
                        "integration_branch": project.integration_branch,
                        "run_id": run_id,
                        "attempt": attempts + 1,
                        "run_dir": str(run_dir),
                        "deadline": deadline.isoformat(),
                        "covers": list(covers),
                        "baseline": baseline,
                        "ancestors": list(ancestors),
                    },
                ),
            )
        run = _Run(
            run_id,
            project_key,
            merge_sha,
            run_dir,
            deadline,
            covers=covers,
            baseline=baseline,
            ancestors=ancestors,
        )
        failure = self._spawn(run, project, config)
        if failure is not None:
            self._record(run, {"outcome": "errored", "reason": failure})
            return PostMergeAbStep(covers=covers)
        return PostMergeAbStep(started=merge_sha, covers=covers)

    def _journal_exhausted(
        self,
        connection: Any,
        project_key: str,
        project: ProjectConfig,
        merge_sha: str,
        attempts: int,
        now: datetime,
    ) -> None:
        """Journal the exhaustion once per ``(merge, retry grant)``: the
        event id counts the merge's grants, so every later tick that
        reports the same refusal finds it and writes nothing."""

        grants = connection.execute(
            "SELECT COUNT(*) FROM events WHERE event_type = ? "
            "AND aggregate_type = ? AND aggregate_id = ? "
            "AND json_extract(payload_json, '$.project_key') = ?",
            (RETRY_GRANTED, AGGREGATE, merge_sha, project_key),
        ).fetchone()[0]
        event_id = f"event:post_merge_ab.exhausted:{project_key}:{merge_sha}:{grants}"
        if connection.execute(
            "SELECT 1 FROM events WHERE event_id = ?", (event_id,)
        ).fetchone():
            return
        self._events.append(
            connection,
            EventInput(
                event_type=EXHAUSTED,
                aggregate_type=AGGREGATE,
                aggregate_id=merge_sha,
                event_id=event_id,
                occurred_at=now.isoformat(),
                payload={
                    "project_key": project_key,
                    "merge_sha": merge_sha,
                    "integration_branch": project.integration_branch,
                    "attempts": attempts,
                    "grants": int(grants),
                    "code": CODE_ATTEMPTS_EXHAUSTED,
                },
            ),
        )

    def _failed_ancestors(
        self, connection: Any, project_key: str, project: ProjectConfig, target: Any
    ) -> tuple[str, ...]:
        """Older failed merges of the branch: the child records which of
        them the merge sha contains, so a PASSED run can prove it fixes
        them (``CiWindow._newer_head_passed_post_merge_ab``)."""

        rows = connection.execute(
            "SELECT merge_sha FROM ci_merge_ledger "
            "WHERE project_key = ? AND integration_branch = ? AND rowid < ? "
            "AND state = 'failed' ORDER BY rowid DESC LIMIT ?",
            (
                project_key,
                project.integration_branch,
                int(target["rowid"]),
                _COVERS_LIMIT,
            ),
        ).fetchall()
        return tuple(str(row["merge_sha"]) for row in rows)

    def _covers(
        self, connection: Any, project_key: str, project: ProjectConfig, target: Any
    ) -> tuple[tuple[str, ...], str | None]:
        """Older merges that never got a run of their own, newer than the
        newest one that did (the ``baseline``, returned too): the newest
        head's run covers them."""

        rows = connection.execute(
            "SELECT rowid, merge_sha FROM ci_merge_ledger "
            "WHERE project_key = ? AND integration_branch = ? AND rowid < ? "
            "ORDER BY rowid DESC LIMIT ?",
            (
                project_key,
                project.integration_branch,
                int(target["rowid"]),
                _COVERS_LIMIT,
            ),
        ).fetchall()
        covered: list[str] = []
        for row in rows:
            ran = connection.execute(
                "SELECT 1 FROM events WHERE event_type = ? AND aggregate_type = ? "
                "AND aggregate_id = ? "
                "AND json_extract(payload_json, '$.project_key') = ? LIMIT 1",
                (STARTED, AGGREGATE, str(row["merge_sha"]), project_key),
            ).fetchone()
            if ran is not None:
                return tuple(covered), str(row["merge_sha"])
            covered.append(str(row["merge_sha"]))
        return tuple(covered), None

    def _spawn(
        self, run: _Run, project: ProjectConfig, config: PostMergeAbConfig
    ) -> str | None:
        """Spawn the detached child and bind its lease; the errored
        reason when no run is left running, else ``None``.

        Only the steps up to and including ``Popen`` can fail with no
        child: an ``OSError`` there is a spawn failure. Once ``Popen``
        returned, a failure to bind the lease stops the exact new group
        (this process still holds its unreaped handle) before the run is
        recorded errored, so the slot never frees while a child runs.
        """

        spec = {
            "run_id": run.run_id,
            "merge_sha": run.merge_sha,
            "integration_branch": project.integration_branch,
            "checkout": str(config.checkout),
            "capture_argv": list(config.capture_argv),
            "diff_argv": list(config.diff_argv),
            "timeout_seconds": config.timeout_seconds,
            "output_root": config.output_root,
            "ancestors": list(run.ancestors),
        }
        spec_path = run.run_dir / "spec.json"
        inherited = os.environ.get("PYTHONPATH")
        env = {
            **os.environ,
            "PYTHONPATH": (
                str(_SRC_ROOT)
                if not inherited
                else str(_SRC_ROOT) + os.pathsep + inherited
            ),
        }
        try:
            run.run_dir.mkdir(parents=True, exist_ok=True)
            spec_path.write_text(json.dumps(spec, sort_keys=True))
            with (run.run_dir / "runner.log").open("ab") as log:
                child = subprocess.Popen(
                    [
                        self._python,
                        "-m",
                        "hermes_orchestrator.post_merge_ab",
                        str(spec_path),
                    ],
                    cwd=run.run_dir,
                    env=env,
                    stdin=subprocess.DEVNULL,
                    stdout=log,
                    stderr=subprocess.STDOUT,
                    start_new_session=True,
                )
        except OSError as error:
            return f"spawn failed: {type(error).__name__}: {error}"
        self._children[run.run_id] = child
        try:
            self._bind(run, child, config)
        except Exception as error:
            self._children.pop(run.run_id, None)
            _stop_unbound(child)
            return f"runner could not be registered: {type(error).__name__}"
        return None

    def _bind(
        self, run: _Run, child: subprocess.Popen[bytes], config: PostMergeAbConfig
    ) -> None:
        """Register the wrapper's lease and journal its binding in ONE
        transaction (``ProcessRegistry.register_on``, the runtime
        applier's shape): no crash leaves a lease without its binding or
        a binding naming no lease."""

        with self._database.transaction() as connection:
            lease = self._processes.register_on(
                connection,
                ProcessLeaseInput(
                    pid=int(child.pid),
                    pgid=int(child.pid),
                    project_key=run.project_key,
                    kind=LEASE_KIND,
                    worker_id=run.run_id,
                    executable=self._python,
                    cwd=str(config.checkout),
                ),
            )
            self._events.append(
                connection,
                EventInput(
                    event_type=SPAWNED,
                    aggregate_type=AGGREGATE,
                    aggregate_id=run.merge_sha,
                    event_id=f"event:post_merge_ab.spawned:{run.run_id}",
                    occurred_at=self._now().isoformat(),
                    payload={
                        "project_key": run.project_key,
                        "merge_sha": run.merge_sha,
                        "run_id": run.run_id,
                        "lease_id": lease.lease_id,
                        "pid": int(child.pid),
                    },
                ),
            )
        self._lease_ids[run.run_id] = lease.lease_id

    def _lease(self, run: _Run) -> ProcessLease | None:
        """The run's lease, from its journalled binding, only when the
        lease still names exactly this run (kind, run id, project)."""

        row = self._database.execute(
            "SELECT payload_json FROM events WHERE event_id = ?",
            (f"event:post_merge_ab.spawned:{run.run_id}",),
        ).fetchone()
        if row is None:
            return None
        lease_id = json.loads(str(row["payload_json"])).get("lease_id")
        try:
            lease = self._processes.get(str(lease_id))
        except KeyError:
            return None
        if (
            lease.kind != LEASE_KIND
            or lease.worker_id != run.run_id
            or lease.project_key != run.project_key
        ):
            return None
        return lease

    # -- recording a result -----------------------------------------------

    def _settle(self, run: _Run) -> tuple[str, bool] | None:
        """Record a finished run's result, or a lease-expired run as
        ``runner lost`` once the registry proved its tree stopped."""

        result_path = run.run_dir / "result.json"
        if result_path.exists():
            try:
                result = json.loads(result_path.read_text())
                if not isinstance(result, dict):
                    raise ValueError("result is not an object")
            except (OSError, ValueError) as error:
                result = {
                    "run_id": run.run_id,
                    "merge_sha": run.merge_sha,
                    "outcome": "errored",
                    "reason": f"unreadable result: {type(error).__name__}",
                }
            outcome = self._record(run, result)
            self._end_lease(run)
            return outcome
        if self._now() < run.deadline:
            return None
        lease = self._lease(run)
        if lease is not None and lease.state in ACTIVE_STATES:
            try:
                stop = self._processes.request_stop(
                    lease.lease_id, f"post_merge_ab.deadline:{run.run_id}"
                )
            except StopBlocked:
                return None
            if not stop.exited:
                # Not proven gone (another stopper owns it, or the kill
                # is unconfirmed): the slot stays held; a later step
                # retries the stop.
                return None
        child = self._children.pop(run.run_id, None)
        self._lease_ids.pop(run.run_id, None)
        if child is not None:
            # Proven exited above: a reap, not a wait (a ``pid_reused``
            # stop proved only that the pid is no longer this run's).
            with contextlib.suppress(subprocess.TimeoutExpired):
                child.wait(timeout=1)
        return self._record(
            run,
            {"outcome": "errored", "reason": "runner lost: no result by the lease"},
        )

    def _record(self, run: _Run, result: dict[str, Any]) -> tuple[str, bool] | None:
        """Record ``result`` for ``run``: exactly once per run id.

        The check (a started event, no finished event) and every write run
        in ONE immediate transaction, so a replayed result -- a second
        daemon, a restart, a result file read twice -- records nothing.
        Returns ``(outcome, failure_recorded)``. A regression of a project
        that no longer configures ``post_merge_ab`` is recorded but never
        moves the ledger row.
        """

        outcome = str(result.get("outcome", "errored"))
        reason = sanitize_text(str(result.get("reason", "")), 400)
        if (
            result.get("run_id", run.run_id) != run.run_id
            or result.get("merge_sha", run.merge_sha) != run.merge_sha
        ):
            outcome, reason = "errored", "result names another run or merge"
        elif (
            outcome in ("passed", "regressed")
            and result.get("head_sha") != run.merge_sha
        ):
            outcome, reason = "errored", "result head is not the merge sha"
        elif outcome not in ("passed", "regressed", "errored"):
            outcome, reason = "errored", f"unknown outcome {outcome[:40]!r}"
        report = result.get("report")
        contains = (
            [sha for sha in run.ancestors if sha in (result.get("contains") or ())]
            if outcome == "passed"
            else []
        )
        project = self._projects.get(run.project_key)
        configured = project is not None and project.post_merge_ab is not None
        if outcome == "regressed" and not configured:
            reason = (reason + "; " if reason else "") + (
                "not routed: the project no longer configures post_merge_ab"
            )
        failure_recorded = False
        with self._database.transaction() as connection:
            started = connection.execute(
                "SELECT 1 FROM events WHERE event_id = ?",
                (f"event:post_merge_ab.started:{run.run_id}",),
            ).fetchone()
            done = connection.execute(
                "SELECT 1 FROM events WHERE event_id = ?",
                (f"event:post_merge_ab.finished:{run.run_id}",),
            ).fetchone()
            if started is None or done is not None:
                return None
            if outcome == "regressed" and configured:
                proof = self._window.prove_post_merge_ab_regression_in(
                    connection,
                    run.project_key,
                    run.merge_sha,
                    reason=reason or "post-merge A/B diff reported a regression",
                    evidence=_regression_evidence(result, run),
                )
                if proof is not None:
                    failure_recorded = self._window.record_origin_failure_in(
                        connection, proof
                    )
            self._events.append(
                connection,
                EventInput(
                    event_type=FINISHED,
                    aggregate_type=AGGREGATE,
                    aggregate_id=run.merge_sha,
                    event_id=f"event:post_merge_ab.finished:{run.run_id}",
                    occurred_at=self._now().isoformat(),
                    payload={
                        "project_key": run.project_key,
                        "merge_sha": run.merge_sha,
                        "run_id": run.run_id,
                        "outcome": outcome,
                        "reason": reason,
                        "exit_code": result.get("exit_code"),
                        "timed_out": bool(result.get("timed_out", False)),
                        "report": _bounded_report(report),
                        # The ledger row moved to ``failed``; the CI repair
                        # is registered by the settlement pass after this.
                        "failure_recorded": failure_recorded,
                        # Failed older merges this PASSED run proved the
                        # merge contains (the supersede proof).
                        "contains": contains,
                        "covers": list(run.covers),
                        "baseline": run.baseline,
                    },
                ),
            )
        return outcome, failure_recorded

    # -- children ---------------------------------------------------------

    def _reap(self) -> None:
        """Reap exited children and record their lease's natural exit."""

        for run_id, child in list(self._children.items()):
            if child.poll() is None:
                continue
            del self._children[run_id]
            lease_id = self._lease_ids.pop(run_id, None)
            if lease_id is not None:
                with contextlib.suppress(StopBlocked, KeyError):
                    self._processes.mark_exited(
                        lease_id, exit_code=child.returncode
                    )

    def _end_lease(self, run: _Run) -> None:
        """After a run's result is recorded: end its lease -- a natural
        exit when the wrapper is gone, else an identity-checked stop."""

        lease = self._lease(run)
        if lease is None or lease.state not in ACTIVE_STATES:
            return
        child = self._children.pop(run.run_id, None)
        self._lease_ids.pop(run.run_id, None)
        if child is not None:
            with contextlib.suppress(subprocess.TimeoutExpired):
                child.wait(timeout=5)
        with contextlib.suppress(StopBlocked):
            if self._processes.snapshot(lease.lease_id).alive:
                self._processes.request_stop(
                    lease.lease_id, f"post_merge_ab.finished:{run.run_id}"
                )
            else:
                self._processes.mark_exited(
                    lease.lease_id,
                    exit_code=None if child is None else child.returncode,
                )

    # -- the clearing command ---------------------------------------------

    def grant_retry(self, project_key: str, merge_sha: str) -> dict[str, Any]:
        """``post-merge-ab-retry``: reset an exhausted merge's attempts.

        Refused, with zero writes, unless ``merge_sha`` is the project's
        newest merge and its attempts since the last grant are exhausted
        with no pass or regression. A replay after a grant that no run has
        used yet answers ``replayed`` and writes nothing.
        """

        project = self._projects.get(project_key)
        if project is None or project.post_merge_ab is None:
            raise PostMergeAbRefused(
                f"project {project_key!r} declares no post_merge_ab",
                code=CODE_NOT_CONFIGURED,
            )
        config = project.post_merge_ab
        with self._database.transaction() as connection:
            target = self._target(connection, project_key, project.integration_branch)
            journal = self._journal(connection, project_key, merge_sha)
            if journal and journal[-1][0] == RETRY_GRANTED:
                return {
                    "project_key": project_key,
                    "merge_sha": merge_sha,
                    "granted": False,
                    "replayed": True,
                }
            since = self._since_last_grant(journal)
            attempts = sum(1 for kind, _, _ in since if kind == STARTED)
            finished = [p for kind, p, _ in since if kind == FINISHED]
            if (
                target is None
                or str(target["merge_sha"]) != merge_sha
                or attempts < config.max_attempts
                or len(finished) < attempts
                or any(p["outcome"] != "errored" for p in finished)
            ):
                raise PostMergeAbRefused(
                    f"merge {merge_sha!r} of project {project_key!r} has no "
                    "exhausted post-merge A/B comparison",
                    code=CODE_NOT_EXHAUSTED,
                )
            self._events.append(
                connection,
                EventInput(
                    event_type=RETRY_GRANTED,
                    aggregate_type=AGGREGATE,
                    aggregate_id=merge_sha,
                    event_id=(
                        "event:post_merge_ab.retry_granted:"
                        f"{project_key}:{merge_sha}:{len(journal)}"
                    ),
                    occurred_at=self._now().isoformat(),
                    payload={
                        "project_key": project_key,
                        "merge_sha": merge_sha,
                        "attempts_cleared": attempts,
                    },
                ),
            )
        return {
            "project_key": project_key,
            "merge_sha": merge_sha,
            "granted": True,
            "replayed": False,
        }


def _bounded_report(report: Any) -> Any:
    if report is None:
        return None
    text = json.dumps(report, sort_keys=True, default=str)
    if len(text) <= _REPORT_LIMIT:
        return report
    return {"truncated": text[:_REPORT_LIMIT]}


def _regression_evidence(result: Mapping[str, Any], run: _Run) -> tuple[str, ...]:
    report = result.get("report")
    lines = [
        f"ab:diff exited {result.get('exit_code')} on the merged head",
        _range_line(run),
    ]
    if report is not None:
        lines.append(
            "diff report: " + json.dumps(report, sort_keys=True, default=str)[:600]
        )
    return tuple(lines)


def _range_line(run: _Run) -> str:
    """The merges one run covers: after the last merge with a run of its
    own (``baseline``) through the merged head, oldest first."""

    merges = [*reversed(run.covers), run.merge_sha]
    shown = ", ".join(sha[:12] for sha in merges[-12:])
    more = f"{len(merges) - 12} older and " if len(merges) > 12 else ""
    start = (
        f"after {run.baseline[:12]}"
        if run.baseline is not None
        else "from the first A/B run"
    )
    return (
        f"A/B covers {len(merges)} merge(s) {start} through "
        f"{run.merge_sha[:12]}: {more}{shown}"
    )


def _stop_unbound(child: subprocess.Popen[bytes]) -> None:
    """Stop a just-spawned child whose lease could not be bound: its
    whole group (it leads its own session), through the unreaped handle
    this process holds -- so the pid is still exactly that child. The
    runtime applier's ``_terminate_group`` for the same case."""

    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(child.pid, signal.SIGKILL)
    with contextlib.suppress(subprocess.TimeoutExpired):
        child.wait(timeout=5)


def _kill_tree(child: subprocess.Popen[bytes]) -> None:
    """SIGKILL a timed-out command and its descendants. The command runs
    in the wrapper's own group (the lease's), so a group signal would
    stop the wrapper too; its tree is read live through the unreaped
    handle instead, and every OTHER member of the wrapper's group is
    killed too -- a daemonised grandchild reparented away from the tree
    (``(sleep 9 &)``) stays in the group. Only the wrapper is spared."""

    try:
        root = psutil.Process(child.pid)
        members = [*root.children(recursive=True), root]
    except psutil.Error:
        members = []
    own_pid, own_group = os.getpid(), os.getpgid(0)
    for process in psutil.process_iter():
        with contextlib.suppress(psutil.Error, ProcessLookupError, PermissionError):
            # pid 0 (macOS kernel_task) would read as the CALLER's group.
            if (
                process.pid > 0
                and process.pid != own_pid
                and os.getpgid(process.pid) == own_group
            ):
                members.append(process)
    for member in members:
        with contextlib.suppress(psutil.Error):
            member.kill()


# -- the child ------------------------------------------------------------


class _Deadline(Exception):
    pass


def _run(
    argv: list[str],
    *,
    cwd: str,
    deadline: float,
    run_dir: Path,
    stdout: Any,
    env: Mapping[str, str],
) -> int:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise _Deadline
    with (run_dir / "commands.log").open("ab") as log:
        child = subprocess.Popen(
            argv,
            cwd=cwd,
            stdin=subprocess.DEVNULL,
            stdout=stdout if stdout is not None else log,
            stderr=log,
            env=dict(env),
        )
        try:
            return child.wait(timeout=remaining)
        except subprocess.TimeoutExpired:
            _kill_tree(child)
            child.wait()
            raise _Deadline from None


def _last_json_object(text: str) -> dict[str, Any] | None:
    """The last complete TOP-LEVEL JSON object in ``text``, which may be
    wrapped in other output (``pnpm`` banners, ``ELIFECYCLE`` lines)."""

    decoder = json.JSONDecoder()
    found: dict[str, Any] | None = None
    index = text.find("{")
    while index != -1:
        try:
            value, end = decoder.raw_decode(text, index)
        except ValueError:
            index = text.find("{", index + 1)
            continue
        if isinstance(value, dict):
            found = value
        index = text.find("{", end)
    return found


def _read_text(path: Path, limit: int | None = _STDOUT_LIMIT) -> str:
    with path.open("rb") as handle:
        data = handle.read() if limit is None else handle.read(limit)
    return data.decode("utf-8", errors="replace")


def _captured_sha(text: str) -> str | None:
    """The sha ``ab:capture`` says it captured: the last line
    ``captured_sha=<sha>``, else the ``"sha"`` of its last JSON object."""

    for line in reversed(text.splitlines()):
        line = line.strip()
        if line.startswith(CAPTURED_SHA_PREFIX):
            return line[len(CAPTURED_SHA_PREFIX) :].strip()
    report = _last_json_object(text)
    if report is not None and isinstance(report.get("sha"), str):
        return str(report["sha"])
    return None


def _regression_count(report: Any) -> int | None:
    """The contract's regression marker: an integer ``regressions``."""

    if not isinstance(report, dict):
        return None
    count = report.get("regressions")
    if isinstance(count, bool) or not isinstance(count, int):
        return None
    return count


def classify_diff(code: int, report: Any) -> tuple[str, str]:
    """``(outcome, reason)`` of one ``ab:diff`` exit and its report.

    A regression needs BOTH a non-zero exit and a report whose
    ``regressions`` count is above zero. A non-zero exit with an
    ``{"error": ...}`` report, with no report, or with a report that
    counts no regressions is ``errored`` -- never a regression. Exit 0 is
    a pass unless its report counts regressions (inconsistent: errored).
    """

    count = _regression_count(report)
    if code == 0:
        if count:
            return (
                "errored",
                f"ab:diff exited 0 but its report counts {count} regressions",
            )
        return "passed", "no regression"
    if not isinstance(report, dict):
        return "errored", f"ab:diff exited {code} without a JSON report"
    if "error" in report:
        detail = sanitize_text(str(report["error"]), 200)
        return "errored", f"ab:diff exited {code} with an error report: {detail}"
    if count is None or count <= 0:
        return "errored", f"ab:diff exited {code}; its report counts no regressions"
    return "regressed", f"post-merge A/B diff reported {count} regression(s)"


def run_spec(spec: Mapping[str, Any], run_dir: Path) -> dict[str, Any]:
    """Check ``merge_sha`` out, run capture then diff; the result dict."""

    merge_sha = str(spec["merge_sha"])
    checkout = str(spec["checkout"])
    deadline = time.monotonic() + float(spec["timeout_seconds"])
    # No inherited GIT_DIR/GIT_WORK_TREE/... may redirect git away from
    # the checkout this run verified.
    env = {
        **{k: v for k, v in os.environ.items() if k not in _GIT_LOCATION_ENV},
        "HERMES_AB_MERGE_SHA": merge_sha,
    }
    base: dict[str, Any] = {
        "run_id": spec["run_id"],
        "merge_sha": merge_sha,
        "head_sha": None,
    }
    report_path = run_dir / "diff-report.json"
    values = {
        "{merge_sha}": merge_sha,
        "{checkout}": checkout,
        "{report_path}": str(report_path),
    }
    uses_report_file = any("{report_path}" in word for word in spec["diff_argv"])

    def errored(reason: str, **extra: Any) -> dict[str, Any]:
        return {**base, "outcome": "errored", "reason": reason, **extra}

    def argv(words: list[str]) -> list[str]:
        out = []
        for word in words:
            for placeholder, value in values.items():
                word = word.replace(placeholder, value)
            out.append(word)
        return out

    def git(*words: str) -> int:
        return _run(
            ["git", *words],
            cwd=checkout,
            deadline=deadline,
            run_dir=run_dir,
            stdout=None,
            env=env,
        )

    def command(words: list[str], out_path: Path) -> int:
        with out_path.open("wb") as out:
            return _run(
                argv(words),
                cwd=checkout,
                deadline=deadline,
                run_dir=run_dir,
                stdout=out,
                env=env,
            )

    try:
        # Identity first, before ANY git mutation: the checkout must be
        # the root of its own worktree. A plain folder inside another
        # repository would otherwise have git walk up and force-checkout
        # and clean the ENCLOSING tree.
        toplevel = subprocess.run(
            ["git", "rev-parse", "--show-toplevel"],
            cwd=checkout,
            env=env,
            capture_output=True,
            text=True,
            timeout=max(1.0, deadline - time.monotonic()),
            check=False,
        )
        if (
            toplevel.returncode != 0
            or not toplevel.stdout.strip()
            or Path(toplevel.stdout.strip()).resolve() != Path(checkout).resolve()
        ):
            return errored(
                "the A/B checkout is not the root of its own git worktree; "
                "refusing to check out or clean"
            )
        if git("cat-file", "-e", f"{merge_sha}^{{commit}}") != 0:
            git("fetch", "--quiet", "origin", str(spec["integration_branch"]))
            if git("cat-file", "-e", f"{merge_sha}^{{commit}}") != 0:
                return errored("merge sha is not in the A/B checkout")
        if git("checkout", "--quiet", "--detach", "--force", merge_sha) != 0:
            return errored("checkout of the merge sha failed")
        # A dedicated checkout: untracked leftovers of an earlier run (a
        # half-written file) never leak into this one. IGNORED files are
        # kept (no ``-x``): the installed dependencies (node_modules/) and
        # the arms under the configured output root must survive. An
        # ignored build output can therefore persist between runs; the
        # capture command owns rebuilding it.
        clean = ["clean", "-fdq"]
        output_root = spec.get("output_root")
        if output_root:
            clean += ["-e", "/" + str(output_root).strip("/") + "/"]
        if git(*clean) != 0:
            return errored("git clean of the A/B checkout failed")
        head = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=checkout,
            capture_output=True,
            text=True,
            timeout=max(1.0, deadline - time.monotonic()),
            check=False,
        ).stdout.strip()
        if head != merge_sha:
            return errored("checkout head is not the merge sha")
        base["head_sha"] = head
        base["contains"] = [
            ancestor
            for ancestor in spec.get("ancestors", ())
            if git("merge-base", "--is-ancestor", str(ancestor), merge_sha) == 0
        ]
        capture_out = run_dir / "capture.stdout"
        code = command(list(spec["capture_argv"]), capture_out)
        if code != 0:
            return errored(f"ab:capture exited {code}", exit_code=code)
        captured = _captured_sha(_read_text(capture_out))
        if captured is None:
            return errored(
                "ab:capture did not echo the sha it captured "
                f'({CAPTURED_SHA_PREFIX}<sha> or a JSON object with "sha")'
            )
        if captured != merge_sha:
            return errored(
                f"ab:capture captured {sanitize_text(captured, 64)!r}, "
                "not the merge sha"
            )
        with contextlib.suppress(FileNotFoundError):
            report_path.unlink()
        diff_out = run_dir / "diff.stdout"
        code = command(list(spec["diff_argv"]), diff_out)
    except _Deadline:
        return errored("timed out", timed_out=True)
    except (OSError, subprocess.SubprocessError) as error:
        return errored(f"{type(error).__name__}: {error}")
    if uses_report_file:
        try:
            report: Any = json.loads(_read_text(report_path, None))
        except FileNotFoundError:
            report = None
        except ValueError:
            return errored(f"ab:diff exited {code}; its report file is not JSON")
    else:
        report = _last_json_object(_read_text(diff_out))
    outcome, reason = classify_diff(code, report)
    return {
        **base,
        "outcome": outcome,
        "reason": reason,
        "exit_code": code,
        "report": report,
    }


def main(argv: list[str]) -> int:
    spec_path = Path(argv[0])
    run_dir = spec_path.parent
    spec = json.loads(spec_path.read_text())
    try:
        result = run_spec(spec, run_dir)
    except Exception as error:  # the parent must always get a result
        result = {
            "run_id": spec.get("run_id"),
            "merge_sha": spec.get("merge_sha"),
            "outcome": "errored",
            "reason": f"runner crashed: {type(error).__name__}",
        }
    tmp = run_dir / "result.json.tmp"
    tmp.write_text(json.dumps(result, sort_keys=True, default=str))
    os.replace(tmp, run_dir / "result.json")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
