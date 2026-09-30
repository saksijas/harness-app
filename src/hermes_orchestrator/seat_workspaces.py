"""Immutable managed-Seat launch/workspace authority (INFRA-319)."""

from __future__ import annotations

import json
import os
import shlex
import uuid
from collections.abc import Callable, Iterable
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime

from hermes_orchestrator.channel_trust import (
    argv_template_match,
    same_channel_entry,
)
from hermes_orchestrator.cmux import (
    managed_claude_argv,
    resume_command_after_managed_env_prefix,
)
from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventInput, EventStore
from hermes_orchestrator.process_identity import (
    ProcessCandidate,
    surface_owns_process,
)


@dataclass(frozen=True, slots=True)
class SeatWorkspaceAuthority:
    authority_id: str
    project_key: str
    cell_id: str
    session_id: str
    profile_alias: str
    binding_id: str
    surface_generation: int
    worker_generation: int
    package_hash: str
    workspace_uuid: str
    surface_uuid: str
    anchor_id: str
    executable_path: str
    launch_id: str
    seat_pid: int
    process_create_time: float
    canonical_cwd: str


def _canonical(value: str) -> str:
    return os.path.realpath(value)


def _launch_command_matches_anchor(
    command: str,
    *,
    executable_path: str,
    launch_argv_template_json: str,
    session_id: str,
) -> bool:
    """Prove a launch command is the anchor's exact managed seat identity."""

    try:
        tokens = shlex.split(command)
        template = tuple(json.loads(launch_argv_template_json))
    except (TypeError, ValueError, json.JSONDecodeError):
        return False
    argv = resume_command_after_managed_env_prefix(tokens)
    argv = managed_claude_argv(argv or ())
    if not argv or not template:
        return False
    if argv[0] not in {"claude", executable_path}:
        return False
    normalized = (executable_path, *argv[1:])
    return argv_template_match(normalized, template, session_id=session_id) is not None


def _launch_owns_candidate(row: object, candidate: ProcessCandidate) -> bool:
    """Does this managed launch row POSITIVELY prove it produced exactly
    this live process, in exactly this workspace? (INFRA-319, Sol
    correction C09.)

    Two independent facts must line up, and neither may be manufactured
    from the candidate being authorized:

    * ``launch_cwd`` -- the workspace the launch itself ran in -- is
      frozen CANONICALLY at the launch boundary
      (``record_managed_launch``) and compared as stored, never
      re-resolved here. That is what keeps a launch path that was a
      symlink from being retargeted at a foreign workspace before the
      first reconciliation and dragging authority along with it: the
      frozen real path is the launch's own fact, and a process running
      anywhere else simply is not in it. A launch row that owns no
      workspace (NULL: recorded before migration 0093, or by an
      adoption that established none) proves nothing and refuses.
    * ``launch_pid``/``launch_create_time`` -- the process incarnation
      the launch CAUSALLY established (``associate_seat_pid``, from a
      positively proven live root under this exact active binding) --
      must both be recorded and must be the SAME incarnation: equal pid
      AND equal OS creation time. Sol correction C09 round 2: a launch
      that established no incarnation at all authorizes NOTHING, even
      when its workspace and the exact session argv match. A pid alone
      is a reusable integer, so a recycled equal pid with a different
      creation time, a pid recorded without its creation time, a
      different pid, and an unrecorded incarnation all refuse.
    """

    if candidate.cwd is None or candidate.create_time is None:
        return False
    launch_cwd = row["launch_cwd"]  # type: ignore[index]
    if launch_cwd is None or str(launch_cwd) != _canonical(str(candidate.cwd)):
        return False
    launch_pid = row["launch_pid"]  # type: ignore[index]
    launch_create_time = row["launch_create_time"]  # type: ignore[index]
    return (
        launch_pid is not None
        and launch_create_time is not None
        and int(launch_pid) == int(candidate.pid)
        and abs(float(launch_create_time) - float(candidate.create_time)) <= 1e-3
    )


def _row(row: object) -> SeatWorkspaceAuthority:
    return SeatWorkspaceAuthority(
        authority_id=str(row["authority_id"]),  # type: ignore[index]
        project_key=str(row["project_key"]),  # type: ignore[index]
        cell_id=str(row["cell_id"]),  # type: ignore[index]
        session_id=str(row["session_id"]),  # type: ignore[index]
        profile_alias=str(row["profile_alias"]),  # type: ignore[index]
        binding_id=str(row["binding_id"]),  # type: ignore[index]
        surface_generation=int(row["surface_generation"]),  # type: ignore[index]
        worker_generation=int(row["worker_generation"]),  # type: ignore[index]
        package_hash=str(row["package_hash"]),  # type: ignore[index]
        workspace_uuid=str(row["workspace_uuid"]),  # type: ignore[index]
        surface_uuid=str(row["surface_uuid"]),  # type: ignore[index]
        anchor_id=str(row["anchor_id"]),  # type: ignore[index]
        executable_path=str(row["executable_path"]),  # type: ignore[index]
        launch_id=str(row["launch_id"]),  # type: ignore[index]
        seat_pid=int(row["seat_pid"]),  # type: ignore[index]
        process_create_time=float(row["process_create_time"]),  # type: ignore[index]
        canonical_cwd=str(row["canonical_cwd"]),  # type: ignore[index]
    )


def _equivalent_active_anchor(reader: object, anchor_id: str) -> str | None:
    """Follow only recorded, same-identity/content trust rebinds.

    An ordinary capture or retirement does not carry workspace authority.
    Rebinds already prove the launch template and content in their own
    transaction; this read additionally requires every identity/content field
    to remain identical along a unique, acyclic path to the active anchor.
    """
    seen: set[str] = set()
    unchanged = (
        "cell_id",
        "session_id",
        "profile_alias",
        "surface_uuid",
        "entry_owner_uid",
        "entry_sha256",
        "dist_tree_sha256",
        "manifest_name",
        "manifest_version",
        "prompt_pattern",
    )
    while anchor_id not in seen:
        seen.add(anchor_id)
        prior = reader.execute(  # type: ignore[attr-defined]
            "SELECT * FROM channel_trust_anchors WHERE anchor_id = ?",
            (anchor_id,),
        ).fetchone()
        if prior is None:
            return None
        if prior["state"] == "active":
            return anchor_id
        successors = reader.execute(  # type: ignore[attr-defined]
            "SELECT a.* FROM channel_trust_anchors a JOIN events e "
            "ON e.aggregate_id = a.anchor_id "
            "WHERE e.aggregate_type = 'channel_trust_anchor' "
            "AND e.event_type = 'channel_trust_anchor.rebound' "
            "AND json_extract(e.payload_json, '$.predecessor_anchor_id') = ?",
            (anchor_id,),
        ).fetchall()
        if len(successors) != 1:
            return None
        successor = successors[0]
        if any(prior[key] != successor[key] for key in unchanged):
            return None
        # INFRA-394: the channel entry is the one identity field a rebind
        # legitimately re-spells -- the rebind records the channel's
        # current ``server:harness-control`` while an anchor captured
        # before the rename holds ``server:hermes-control``. Compared
        # through the one canonicalisation it is the same identity and
        # still carries workspace authority; any other entry still
        # breaks the chain.
        if not same_channel_entry(prior["channel_entry"], successor["channel_entry"]):
            return None
        anchor_id = str(successor["anchor_id"])
    return None


def active_seat_workspace_authorities(
    reader: object, *, cell_id: str, session_id: str
) -> tuple[SeatWorkspaceAuthority, ...]:
    """Authorities still bound to the exact current cell/seat generation."""

    rows = reader.execute(  # type: ignore[attr-defined]
        "SELECT a.*, b.workspace_uuid AS current_workspace "
        "FROM seat_workspace_authorities a "
        "JOIN project_cells c ON c.cell_id = a.cell_id "
        "JOIN cmux_surface_bindings b ON b.binding_id = a.binding_id "
        "JOIN worker_bindings w ON w.cell_id = a.cell_id "
        "AND w.session_id = a.session_id AND w.state = 'active' "
        "JOIN seat_package_bindings p ON p.seat_id = a.cell_id "
        "AND p.generation = a.worker_generation "
        "JOIN channel_trust_anchors t ON t.anchor_id = a.anchor_id "
        "WHERE a.cell_id = ? AND a.session_id = ? "
        "AND c.project_key = a.project_key AND c.session_id = a.session_id "
        "AND c.profile_alias = a.profile_alias "
        "AND c.state IN ('starting','active','draining') "
        "AND b.role = 'lead' AND b.state = 'active' "
        "AND b.cell_id = a.cell_id AND b.session_id = a.session_id "
        "AND b.project_key = a.project_key AND b.profile_alias = a.profile_alias "
        "AND b.generation = a.surface_generation "
        "AND b.surface_uuid = a.surface_uuid "
        "AND w.profile_alias = a.profile_alias "
        "AND w.generation = a.worker_generation AND p.content_hash = a.package_hash "
        "AND t.cell_id = a.cell_id AND t.session_id = a.session_id "
        "AND t.profile_alias = a.profile_alias AND t.workspace_uuid = a.workspace_uuid "
        "AND t.surface_uuid = a.surface_uuid",
        (cell_id, session_id),
    ).fetchall()
    authorities = []
    for row in rows:
        authority = _row(row)
        anchor_id = _equivalent_active_anchor(reader, authority.anchor_id)
        effective_anchor = (
            reader.execute(
                "SELECT workspace_uuid FROM channel_trust_anchors WHERE anchor_id = ?",
                (anchor_id,),
            ).fetchone()
            if anchor_id is not None
            else None
        )
        if (
            effective_anchor is not None
            and effective_anchor[0] == row["current_workspace"]
        ):
            # The stored row remains immutable. Its effective anchor follows
            # the proven rebind chain; a process successor records this current
            # anchor along with its own newly observed process incarnation.
            authorities.append(
                replace(
                    authority,
                    anchor_id=anchor_id,
                    workspace_uuid=row["current_workspace"],
                )
            )
    return tuple(authorities)


def observed_executable_matches(candidate: ProcessCandidate, expected: str) -> bool:
    """Is the live process's ACTUAL OS executable the anchored one?
    (INFRA-319, Sol correction C11.)

    ``argv[0]`` is only what the process was started with, so a foreign
    binary that merely shares the ``claude`` basename is invisible
    there. The comparison is therefore against
    :attr:`ProcessCandidate.executable` -- ``psutil.Process.exe()`` --
    canonicalized on both sides, which is exactly what makes a
    legitimate managed shim work: the anchored ``~/.local/bin/claude``
    symlink and the installed version it points at resolve to the same
    real file and so are PROVEN equivalent, while a retargeted symlink
    (anchored executable drift) resolves somewhere else and stops
    matching. Unreadable evidence (``None``) is a refusal, never a
    match: this identity fails closed.
    """

    return candidate.executable is not None and _canonical(
        str(candidate.executable)
    ) == _canonical(expected)


def authority_matches_anchored_executable(
    authority: SeatWorkspaceAuthority, anchored_executable: str | None
) -> bool:
    """Does the CURRENTLY anchored executable still resolve to the exact
    real file this authority froze? (INFRA-319, Sol correction C11
    round 2.)

    :func:`observed_executable_matches` proves the LIVE process has not
    been substituted; this proves the other half -- that the anchor
    itself has not been retargeted underneath it. Without it a managed
    ``claude`` symlink could be repointed at a different installed
    version after the authority froze, and a seat still running the old
    real file would keep passing every boundary although it is no
    longer the anchored executable at all. An anchor with no executable
    token (``None``) proves nothing and refuses: this fails closed.
    """

    return (
        anchored_executable is not None
        and _canonical(str(anchored_executable)) == authority.executable_path
    )


def authority_matches_candidate(
    authority: SeatWorkspaceAuthority, candidate: ProcessCandidate
) -> bool:
    """Is this live process the exact incarnation this authority owns?

    Pid AND creation time (a recycled pid is a different process), the
    canonical working directory, and -- Sol correction C11 -- the
    process's actual OS executable against the executable this
    authority froze. Applied identically at the initial reconciliation
    and at every later boundary that re-proves a seat, so a
    same-basename substitution can never inherit an authority's trust.
    """

    return (
        candidate.create_time is not None
        and authority.seat_pid == int(candidate.pid)
        and abs(authority.process_create_time - float(candidate.create_time)) <= 1e-3
        and candidate.cwd is not None
        and _canonical(str(candidate.cwd)) == authority.canonical_cwd
        and observed_executable_matches(candidate, authority.executable_path)
    )


def restored_seat_boundary(
    reader: object,
    *,
    cell_id: str,
    session_id: str,
    candidate: ProcessCandidate,
    surface_pids: frozenset[int],
    processes: Iterable[ProcessCandidate],
    pid_exists: Callable[[int], bool] | None,
) -> bool:
    """Prove a replacement in the bound surface after a closed channel.

    cmux's fresh ownership is required in addition to the exact-session
    root proof performed by the caller. Both previously registered
    processes must be absent; an unreadable or recycled identity refuses.
    A process already present before closure cannot establish a boundary.
    """
    prior = reader.execute(  # type: ignore[attr-defined]
        "SELECT state, closed_at, close_reason, seat_pid, peer_pid "
        "FROM channel_registrations WHERE cell_id = ? AND session_id = ? "
        "ORDER BY connected_at DESC, rowid DESC LIMIT 1",
        (cell_id, session_id),
    ).fetchone()
    if (
        prior is None
        or prior["state"] == "active"
        or prior["closed_at"] is None
        or prior["close_reason"]
        not in {
            "hub_lost",
            "hub_stopped",
            "disconnected",
            "superseded",
            "replaced_dead",
        }
        or prior["seat_pid"] is None
        or prior["peer_pid"] is None
        or candidate.create_time is None
        or pid_exists is None
        or not surface_owns_process(candidate, surface_pids)
    ):
        return False
    try:
        closed_at = datetime.fromisoformat(str(prior["closed_at"]))
        if closed_at.tzinfo is None:
            return False
        closed = closed_at.timestamp()
        if pid_exists(int(prior["seat_pid"])) or pid_exists(int(prior["peer_pid"])):
            return False
    except Exception:
        return False
    live = {int(item.pid) for item in processes}
    return (
        float(candidate.create_time) > closed
        and int(prior["seat_pid"]) not in live
        and int(prior["peer_pid"]) not in live
    )


def reconcile_existing_seat_workspace(
    database: Database,
    *,
    events: EventStore,
    project_key: str,
    cell_id: str,
    session_id: str,
    profile_alias: str,
    binding_id: str,
    surface_generation: int,
    worker_generation: int,
    package_hash: str,
    workspace_uuid: str,
    surface_uuid: str,
    anchor_id: str,
    executable_path: str,
    candidate: ProcessCandidate,
    restored_surface_pids: frozenset[int] = frozenset(),
    processes: Iterable[ProcessCandidate] = (),
    pid_exists: Callable[[int], bool] | None = None,
    ids: Callable[[], str] | None = None,
    now: Callable[[], datetime] | None = None,
) -> SeatWorkspaceAuthority | None:
    """Reconcile one already-running Seat from exact durable owner evidence.

    The caller has already narrowed the process table to one exact-session,
    anchor-executable candidate with readable lineage.  This transaction
    revalidates every durable identity and requires one unambiguous managed
    launch that POSITIVELY OWNS this candidate -- its recorded workspace
    and, when it established one, its causal process incarnation
    (:func:`_launch_owns_candidate`) -- before recording the authority.
    For restore-channel only, fresh cmux surface ownership and a closed
    registration whose old processes are absent can prove a replacement.
    Its cwd must still equal the historical launch's frozen cwd, and that
    launch must have recorded a now-absent process incarnation. This creates
    a new authority row; it never rewrites the historical launch.
    Nothing the candidate merely exhibits (its current cwd, its creation
    time, its executable) is ever promoted into authority on its own:
    unresolved provenance refuses with no write at all.
    """

    if candidate.cwd is None or candidate.create_time is None:
        return None
    # Sol correction C11: the anchor's executable is never persisted as
    # though it had been observed. The live process must actually BE
    # running the anchored executable before any authority names it.
    if not observed_executable_matches(candidate, executable_path):
        return None
    processes = tuple(processes)
    restored = (
        restored_seat_boundary(
            database,
            cell_id=cell_id,
            session_id=session_id,
            candidate=candidate,
            surface_pids=restored_surface_pids,
            processes=processes,
            pid_exists=pid_exists,
        )
        if restored_surface_pids
        else False
    )
    authority_id = (ids or (lambda: uuid.uuid4().hex))()
    stamp = (now or (lambda: datetime.now(UTC)))().isoformat()
    canonical_cwd = _canonical(str(candidate.cwd))
    canonical_executable = _canonical(executable_path)
    with database.transaction() as connection:
        existing = active_seat_workspace_authorities(
            connection, cell_id=cell_id, session_id=session_id
        )
        exact = [
            item for item in existing if authority_matches_candidate(item, candidate)
        ]
        if len(exact) == 1:
            return exact[0]
        predecessors = connection.execute(
            "SELECT * FROM seat_workspace_authorities "
            "WHERE cell_id = ? AND session_id = ?",
            (cell_id, session_id),
        ).fetchall()
        prior_authority = None
        if predecessors:
            if not existing or not restored or pid_exists is None:
                return None
            # Retry after an interrupted restore can see an authority for
            # the now-dead predecessor (including a retired runtime anchor).
            # Never inherit across a different binding, workspace, package,
            # executable, or a still-live/recycled process identity.
            try:
                for authority in existing:
                    prior = asdict(authority)
                    if (
                        str(prior["binding_id"]) != binding_id
                        or str(prior["project_key"]) != project_key
                        or str(prior["profile_alias"]) != profile_alias
                        or str(prior["workspace_uuid"]) != workspace_uuid
                        or str(prior["surface_uuid"]) != surface_uuid
                        or int(prior["surface_generation"]) != surface_generation
                        or int(prior["worker_generation"]) != worker_generation
                        or str(prior["package_hash"]) != package_hash
                        or str(prior["canonical_cwd"]) != canonical_cwd
                        or str(prior["executable_path"]) != canonical_executable
                        or float(prior["process_create_time"])
                        >= float(candidate.create_time)
                        or pid_exists(int(prior["seat_pid"]))
                    ):
                        return None
            except Exception:
                return None
            prior_authority = max(existing, key=lambda item: item.process_create_time)
        evidence = connection.execute(
            "SELECT ml.launch_id, ml.command, ml.launch_cwd, ml.launch_pid, "
            "ml.launch_create_time, t.launch_argv_template_json "
            "FROM managed_launches ml "
            "JOIN project_cells c ON c.cell_id = ml.cell_id "
            "JOIN cmux_surface_bindings b ON b.binding_id = ? "
            "JOIN worker_bindings w ON w.cell_id = ml.cell_id "
            "AND w.session_id = ml.session_id AND w.state = 'active' "
            "JOIN seat_package_bindings p ON p.seat_id = ml.cell_id "
            "AND p.generation = w.generation "
            "JOIN channel_trust_anchors t ON t.anchor_id = ? "
            "WHERE ml.cell_id = ? AND ml.session_id = ? AND ml.generation = ? "
            "AND (ml.seat_pid IS NULL OR ml.seat_pid = ? OR ?) "
            "AND ml.command IS NOT NULL AND c.project_key = ? "
            "AND c.session_id = ? AND c.profile_alias = ? "
            "AND c.state IN ('starting','active','draining') "
            "AND b.role = 'lead' AND b.state = 'active' AND b.cell_id = ? "
            "AND b.session_id = ? AND b.project_key = ? AND b.profile_alias = ? "
            "AND b.generation = ? AND b.workspace_uuid = ? AND b.surface_uuid = ? "
            "AND w.profile_alias = ? AND w.generation = ? AND p.content_hash = ? "
            "AND t.cell_id = ? AND t.session_id = ? AND t.profile_alias = ? "
            "AND t.workspace_uuid = ? AND t.surface_uuid = ? AND t.state = 'active' "
            "AND ml.launched_at = (SELECT max(newest.launched_at) "
            "FROM managed_launches newest WHERE newest.cell_id = ml.cell_id "
            "AND newest.session_id = ml.session_id "
            "AND newest.generation = ml.generation)",
            (
                binding_id,
                anchor_id,
                cell_id,
                session_id,
                surface_generation,
                int(candidate.pid),
                int(restored),
                project_key,
                session_id,
                profile_alias,
                cell_id,
                session_id,
                project_key,
                profile_alias,
                surface_generation,
                workspace_uuid,
                surface_uuid,
                profile_alias,
                worker_generation,
                package_hash,
                cell_id,
                session_id,
                profile_alias,
                workspace_uuid,
                surface_uuid,
            ),
        ).fetchall()
        if len(evidence) != 1:
            return None
        command = str(evidence[0]["command"])
        if restored:
            # Resolve the supported route wrapper exactly as restore-channel
            # does before proving the anchored launch template.
            from hermes_orchestrator.cmux_surfaces import compose_managed_resume_command

            try:
                command = compose_managed_resume_command(command, session_id, {})
            except ValueError:
                return None
        if not _launch_command_matches_anchor(
            command,
            executable_path=executable_path,
            launch_argv_template_json=str(evidence[0]["launch_argv_template_json"]),
            session_id=session_id,
        ):
            return None
        # Sol correction C09: the launch's own durable facts must prove
        # this exact process in this exact workspace. Nothing observed
        # on the candidate may stand in for that evidence.
        if not _launch_owns_candidate(evidence[0], candidate):
            launch = dict(evidence[0])
            # A verified process successor already has immutable workspace
            # authority. Some historical restart receipts omitted launch
            # incarnation fields; preserve that proven authority across reboot
            # instead of treating the incomplete receipt as its revocation.
            if prior_authority is not None and all(
                launch[key] is None
                for key in ("launch_cwd", "launch_pid", "launch_create_time")
            ):
                launch = dict(
                    launch,
                    launch_cwd=prior_authority.canonical_cwd,
                    launch_pid=prior_authority.seat_pid,
                    launch_create_time=prior_authority.process_create_time,
                )
            if not (
                restored
                and restored_seat_boundary(
                    connection,
                    cell_id=cell_id,
                    session_id=session_id,
                    candidate=candidate,
                    surface_pids=restored_surface_pids,
                    processes=processes,
                    pid_exists=pid_exists,
                )
                and pid_exists is not None
                and launch["launch_cwd"] == canonical_cwd
                and launch["launch_pid"] is not None
                and launch["launch_create_time"] is not None
                and int(launch["launch_pid"]) not in {int(p.pid) for p in processes}
                and float(candidate.create_time) > float(launch["launch_create_time"])
            ):
                return None
            try:
                if pid_exists(int(launch["launch_pid"])):
                    return None
            except Exception:
                return None
        launch_id = str(evidence[0]["launch_id"])
        connection.execute(
            "INSERT INTO seat_workspace_authorities(authority_id, project_key, "
            "cell_id, session_id, profile_alias, binding_id, surface_generation, "
            "worker_generation, package_hash, workspace_uuid, surface_uuid, "
            "anchor_id, executable_path, launch_id, seat_pid, process_create_time, "
            "observed_cwd, canonical_cwd, reconciled_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                authority_id,
                project_key,
                cell_id,
                session_id,
                profile_alias,
                binding_id,
                surface_generation,
                worker_generation,
                package_hash,
                workspace_uuid,
                surface_uuid,
                anchor_id,
                canonical_executable,
                launch_id,
                int(candidate.pid),
                float(candidate.create_time),
                str(candidate.cwd),
                canonical_cwd,
                stamp,
            ),
        )
        events.append(
            connection,
            EventInput(
                event_type="seat.workspace_authority_reconciled",
                aggregate_type="project_cell",
                aggregate_id=cell_id,
                payload={
                    "authority_id": authority_id,
                    "project_key": project_key,
                    "session_id": session_id,
                    "binding_id": binding_id,
                    "launch_id": launch_id,
                    "seat_pid": int(candidate.pid),
                    "process_create_time": float(candidate.create_time),
                    "canonical_cwd": canonical_cwd,
                },
            ),
        )
    return next(
        (
            item
            for item in active_seat_workspace_authorities(
                database, cell_id=cell_id, session_id=session_id
            )
            if item.authority_id == authority_id
        ),
        None,
    )
