"""Durable provisional execution authority for a replacement lead's first turn.

INFRA-184 (reopened 2026-09-09). The replacement's first turn must plan and
BEGIN execution, but ``ProjectCellService.rotate`` only swaps
``project_cells`` and ``worker_bindings`` to the replacement in
``_finalize_transfer`` -- AFTER that first turn. Without a durable record,
the replacement would be editing, committing, or launching children while
the incumbent is still the exact durable foreground owner, and a
work-context lookup for the replacement would refuse (or, worse, be
answered by prompt wording alone). Prompt wording is never authorization.

A :class:`HandoffExecutionPermit` is that record: issued atomically before
the replacement is launched, bound to the handoff id, the replacement
session/profile, the incumbent session, the cell's current active worker
binding generation, the bound package, the cell's current open work claim
and live assignment, and the exact worktree lease (project, issue, writer,
path, branch) and its pre-action HEAD. The incumbent stays current but
frozen at its safe boundary. Every provisional gate -- work-context, the
PreToolUse first-turn gate, and consumption -- re-proves all of those
bindings (:func:`prove_permit_in`) and fails closed on any drift. On a
supported observed action plus structured acknowledgement the permit is
consumed in the SAME transaction that transfers the cell; on a provider
cap, a launch failure, an acknowledge-only turn, or an unbacked
self-report it is revoked and the incumbent and submitted handoff stay
reusable. Recovery of an acknowledged-but-untransferred rotation consumes
the already-acknowledged permit without re-running the action.

A permit with no leased worktree never grants file authority: file tools
are refused outright and only explicitly supported non-file transitions
(a positively classified Hermes transition, a packet-bound child launch)
may count.
"""

from __future__ import annotations

import re
import shlex
import sqlite3
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from hermes_orchestrator import command_aliases, command_names
from hermes_orchestrator.claude import (
    GIT_CHECKPOINT_COMMANDS,
    HERMES_MUTATING_TRANSITIONS,
    LEAD_WRITE_TOOLS,
    ClaudeEvent,
    hermes_subcommand,
)
from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventInput, EventStore
from hermes_orchestrator.package_binding import bound_package_in
from hermes_orchestrator.worktrees import ATTACHABLE_LEASE_STATES
from hermes_orchestrator.writer_roles import (
    BUILDER_WRITER,
    canonical_writer_role,
)

#: How long a first-turn permit stays valid for acknowledgement. Long enough
#: for a real plan-and-execute turn, short enough that a wedged replacement
#: cannot hold provisional authority over a frozen incumbent indefinitely.
DEFAULT_PERMIT_TTL = timedelta(minutes=45)
#: The cell states in which an incumbent still owns a live cell (mirrors
#: ``cells._ACTIVE_CELL_STATES``, restated here because ``cells`` imports
#: this module). A rotating incumbent is normally ``handoff_required``.
_LIVE_CELL_STATES = ("starting", "active", "handoff_required", "paused")
#: The lease writer role a first-turn permit may bind: the cell's own lane,
#: never a Sol review checkout mid-candidate.
LEASE_WRITER_ROLE = BUILDER_WRITER
ISSUED_EVENT = "handoff_permit.issued"
CONSUMED_EVENT = "handoff_permit.consumed"
REVOKED_EVENT = "handoff_permit.revoked"
ACTION_EVENT = "handoff_permit.action_admitted"
#: Tools the PreToolUse first-turn gate rules on. Read-only tools are not
#: matched by the hook at all.
GATED_TOOLS = frozenset({*LEAD_WRITE_TOOLS, "Bash", "Agent"})
_PACKET_MARKER_FIELDS = ("description", "name")
_WRITE_PATH_FIELDS: dict[str, tuple[str, ...]] = {
    "Edit": ("file_path",),
    "MultiEdit": ("file_path",),
    "Write": ("file_path",),
    "NotebookEdit": ("notebook_path", "file_path"),
}

HeadReader = Callable[[Path], str | None]
#: The one read a provisional turn may run through Bash: the stable
#: launcher's ``work-context`` for the replacement's OWN raw session.
PROVISIONAL_READ_COMMAND = "work-context"


class PermitRefused(ValueError):
    """A permit could not be issued, proven, consumed, or matched; nothing
    was written."""


def _utc_now() -> datetime:
    return datetime.now(UTC)


@dataclass(frozen=True, slots=True)
class PermitWorktree:
    """The exact leased worktree a permit binds the first turn to."""

    lease_id: str
    issue_id: str
    path: str
    branch: str


@dataclass(frozen=True, slots=True)
class HandoffExecutionPermit:
    """One durable first-turn execution permit."""

    permit_id: str
    handoff_id: str
    cell_id: str
    project_key: str
    incumbent_session_id: str
    replacement_session_id: str
    replacement_profile_alias: str
    binding_id: str | None
    binding_generation: int | None
    package_hash: str | None
    work_claim_id: str | None
    assignment_id: str | None
    worktree_lease_id: str | None
    lease_issue_id: str | None
    worktree_path: str | None
    branch: str | None
    head_sha: str | None
    state: str
    issued_at: str
    expires_at: str
    consumed_at: str | None
    revoked_at: str | None
    revoke_reason: str | None
    first_action_at: str | None
    first_action_tool: str | None
    first_action_ref: str | None

    def as_dict(self) -> dict[str, Any]:
        return {
            "permit_id": self.permit_id,
            "handoff_id": self.handoff_id,
            "cell_id": self.cell_id,
            "project_key": self.project_key,
            "incumbent_session_id": self.incumbent_session_id,
            "replacement_session_id": self.replacement_session_id,
            "replacement_profile_alias": self.replacement_profile_alias,
            "binding_id": self.binding_id,
            "binding_generation": self.binding_generation,
            "package_hash": self.package_hash,
            "work_claim_id": self.work_claim_id,
            "assignment_id": self.assignment_id,
            "worktree_lease_id": self.worktree_lease_id,
            "lease_issue_id": self.lease_issue_id,
            "worktree_path": self.worktree_path,
            "branch": self.branch,
            "head_sha": self.head_sha,
            "state": self.state,
            "issued_at": self.issued_at,
            "expires_at": self.expires_at,
            "consumed_at": self.consumed_at,
            "revoked_at": self.revoked_at,
            "revoke_reason": self.revoke_reason,
            "first_action_at": self.first_action_at,
            "first_action_tool": self.first_action_tool,
            "first_action_ref": self.first_action_ref,
        }

    def is_live(self, now: datetime) -> bool:
        """Active and not yet expired at ``now``."""

        return self.state == "active" and datetime.fromisoformat(self.expires_at) > now

    @property
    def worktree(self) -> PermitWorktree | None:
        if (
            self.worktree_lease_id is None
            or self.lease_issue_id is None
            or self.worktree_path is None
            or self.branch is None
        ):
            return None
        return PermitWorktree(
            lease_id=self.worktree_lease_id,
            issue_id=self.lease_issue_id,
            path=self.worktree_path,
            branch=self.branch,
        )


@dataclass(frozen=True, slots=True)
class _ProvenBindings:
    """What the cell's durable rows say right now, on one connection."""

    binding_id: str | None
    binding_generation: int | None
    package_hash: str | None
    work_claim_id: str | None
    assignment_id: str | None


@dataclass(frozen=True, slots=True)
class ToolDecision:
    """The first-turn gate's ruling on one tool use."""

    allowed: bool
    reason: str | None = None
    #: A sanitized reference recorded as the permit's first admitted
    #: action when this tool use positively counts as beginning work.
    counted_ref: str | None = None
    counted_tool: str | None = None
    #: For an admitted push, the exact (remote, branch) it named.
    push_target: tuple[str, str] | None = None


def _row_to_permit(row: sqlite3.Row) -> HandoffExecutionPermit:
    generation = row["binding_generation"]
    return HandoffExecutionPermit(
        permit_id=str(row["permit_id"]),
        handoff_id=str(row["handoff_id"]),
        cell_id=str(row["cell_id"]),
        project_key=str(row["project_key"]),
        incumbent_session_id=str(row["incumbent_session_id"]),
        replacement_session_id=str(row["replacement_session_id"]),
        replacement_profile_alias=str(row["replacement_profile_alias"]),
        binding_id=row["binding_id"],
        binding_generation=int(generation) if generation is not None else None,
        package_hash=row["package_hash"],
        work_claim_id=row["work_claim_id"],
        assignment_id=row["assignment_id"],
        worktree_lease_id=row["worktree_lease_id"],
        lease_issue_id=row["lease_issue_id"],
        worktree_path=row["worktree_path"],
        branch=row["branch"],
        head_sha=row["head_sha"],
        state=str(row["state"]),
        issued_at=str(row["issued_at"]),
        expires_at=str(row["expires_at"]),
        consumed_at=row["consumed_at"],
        revoked_at=row["revoked_at"],
        revoke_reason=row["revoke_reason"],
        first_action_at=row["first_action_at"],
        first_action_tool=row["first_action_tool"],
        first_action_ref=row["first_action_ref"],
    )


# -- proofs ------------------------------------------------------------


def _prove_cell_owner(
    connection: Any, *, cell_id: str, incumbent_session_id: str
) -> None:
    cell = connection.execute(
        "SELECT session_id, state FROM project_cells WHERE cell_id = ?",
        (cell_id,),
    ).fetchone()
    if cell is None or str(cell["state"]) not in _LIVE_CELL_STATES:
        raise PermitRefused(f"cell {cell_id} is not live")
    if str(cell["session_id"]) != incumbent_session_id:
        raise PermitRefused(
            f"cell {cell_id} is owned by session {cell['session_id']}, "
            f"not the incumbent {incumbent_session_id}"
        )


def _current_bindings(
    connection: Any,
    *,
    cell_id: str,
    incumbent_session_id: str,
    work_claim_id: str | None,
) -> _ProvenBindings:
    """Read the cell's active worker binding, bound package, the named open
    work claim, and the incumbent's live assignment for that claim's
    issue -- refusing a binding that names anyone but the incumbent and a
    claim that is not the cell's own open claim."""

    binding = connection.execute(
        "SELECT binding_id, generation, session_id FROM worker_bindings "
        "WHERE cell_id = ? AND state = 'active'",
        (cell_id,),
    ).fetchone()
    binding_id: str | None = None
    generation: int | None = None
    if binding is not None:
        if str(binding["session_id"]) != incumbent_session_id:
            raise PermitRefused(
                f"cell {cell_id}'s active worker binding names session "
                f"{binding['session_id']}, not the incumbent"
            )
        binding_id = str(binding["binding_id"])
        generation = int(binding["generation"])
    package = bound_package_in(connection, cell_id)
    package_hash = package.package_hash if package is not None else None
    assignment_id: str | None = None
    if work_claim_id is not None:
        claim = connection.execute(
            "SELECT issue_id, cell_id, state FROM work_claims WHERE claim_id = ?",
            (work_claim_id,),
        ).fetchone()
        if (
            claim is None
            or str(claim["cell_id"]) != cell_id
            or str(claim["state"]) != "active"
        ):
            raise PermitRefused(
                f"work claim {work_claim_id} is not cell {cell_id}'s open claim"
            )
        assignment = _live_assignment_row(
            connection,
            issue_id=str(claim["issue_id"]),
            incumbent_session_id=incumbent_session_id,
            cell_id=cell_id,
        )
        if assignment is not None:
            assignment_id = str(assignment["assignment_id"])
    else:
        # A permit bound to NO claim must find that no open claim has
        # appeared on the cell: null never means unrestricted.
        appeared = connection.execute(
            "SELECT claim_id FROM work_claims WHERE cell_id = ? AND state = 'active' "
            "ORDER BY opened_at DESC, rowid DESC LIMIT 1",
            (cell_id,),
        ).fetchone()
        if appeared is not None:
            raise PermitRefused(
                f"cell {cell_id} opened work claim {appeared['claim_id']} that the "
                "permit does not bind"
            )
    return _ProvenBindings(
        binding_id=binding_id,
        binding_generation=generation,
        package_hash=package_hash,
        work_claim_id=work_claim_id,
        assignment_id=assignment_id,
    )


def _live_assignment_row(
    connection: Any, *, issue_id: str, incumbent_session_id: str, cell_id: str
) -> Any | None:
    return connection.execute(
        "SELECT assignment_id, work_claim_id, package_hash, seat_generation, "
        "worktree_lease_id, state, session_id, cell_id, issue_id "
        "FROM lead_assignments WHERE issue_id = ? AND session_id = ? "
        "AND cell_id = ? AND state != 'superseded' "
        "ORDER BY created_at DESC, rowid DESC LIMIT 1",
        (issue_id, incumbent_session_id, cell_id),
    ).fetchone()


def _prove_assignment(connection: Any, permit: HandoffExecutionPermit) -> None:
    """The EXACT assignment row a claim-bound permit recorded must still be
    live for the incumbent on this cell, and every binding that row itself
    carries -- work claim, package, seat generation, worktree lease -- must
    still agree with the permit's; a permit that recorded no assignment
    must find that none appeared."""

    if permit.work_claim_id is None:
        return
    if permit.assignment_id is None:
        claim = connection.execute(
            "SELECT issue_id FROM work_claims WHERE claim_id = ?",
            (permit.work_claim_id,),
        ).fetchone()
        appeared = (
            _live_assignment_row(
                connection,
                issue_id=str(claim["issue_id"]),
                incumbent_session_id=permit.incumbent_session_id,
                cell_id=permit.cell_id,
            )
            if claim is not None
            else None
        )
        if appeared is not None:
            raise PermitRefused(
                f"assignment {appeared['assignment_id']} appeared for claim "
                f"{permit.work_claim_id} that the permit does not bind"
            )
        return
    row = connection.execute(
        "SELECT assignment_id, work_claim_id, package_hash, seat_generation, "
        "worktree_lease_id, state, session_id, cell_id "
        "FROM lead_assignments WHERE assignment_id = ?",
        (permit.assignment_id,),
    ).fetchone()
    if (
        row is None
        or str(row["state"]) == "superseded"
        or str(row["session_id"]) != permit.incumbent_session_id
        or str(row["cell_id"]) != permit.cell_id
    ):
        raise PermitRefused(
            f"the live assignment for claim {permit.work_claim_id} is no longer "
            f"the bound {permit.assignment_id}"
        )
    generation = row["seat_generation"]
    checks = (
        ("work_claim_id", row["work_claim_id"], permit.work_claim_id),
        ("package_hash", row["package_hash"], permit.package_hash),
        (
            "seat_generation",
            int(generation) if generation is not None else None,
            permit.binding_generation,
        ),
        ("worktree_lease_id", row["worktree_lease_id"], permit.worktree_lease_id),
    )
    for name, recorded, bound in checks:
        if recorded is not None and recorded != bound:
            raise PermitRefused(
                f"assignment {permit.assignment_id}'s {name} {recorded!r} no longer "
                f"agrees with the permit's {bound!r}"
            )


def _prove_lease(
    connection: Any, *, project_key: str, worktree: PermitWorktree
) -> None:
    lease = connection.execute(
        "SELECT project_key, issue_id, writer_role, path, branch, state "
        "FROM worktree_leases WHERE lease_id = ?",
        (worktree.lease_id,),
    ).fetchone()
    if (
        lease is None
        or str(lease["state"]) not in ATTACHABLE_LEASE_STATES
        or str(lease["project_key"]) != project_key
        or str(lease["issue_id"]) != worktree.issue_id
        or canonical_writer_role(lease["writer_role"]) != LEASE_WRITER_ROLE
        or str(lease["path"]) != worktree.path
        or str(lease["branch"]) != worktree.branch
    ):
        raise PermitRefused(
            f"worktree lease {worktree.lease_id} is not the attachable "
            f"fable lease of {project_key}/{worktree.issue_id} at "
            f"{worktree.path} on {worktree.branch}"
        )


def _prove_head(permit: HandoffExecutionPermit, head_reader: HeadReader | None) -> None:
    """The bound HEAD must be EXACTLY the checkout's HEAD whenever a reader
    is supplied. An attempted action never relaxes this: only a COMPLETED
    checkpoint, recorded by the PostToolUse hook, rebinds the head
    (:meth:`HandoffExecutionPermits.rebind_head_in`). A reader that
    cannot read the checkout refuses (never a guessed head)."""

    if permit.head_sha is None or head_reader is None or permit.worktree_path is None:
        return
    try:
        current = head_reader(Path(permit.worktree_path))
    except Exception as error:
        raise PermitRefused(
            f"leased checkout HEAD could not be read: {error}"
        ) from error
    if current != permit.head_sha:
        raise PermitRefused(
            f"leased checkout HEAD {current} is no longer the bound pre-action "
            f"head {permit.head_sha}"
        )


def prove_permit_in(
    connection: Any,
    permit: HandoffExecutionPermit,
    *,
    head_reader: HeadReader | None = None,
) -> None:
    """Re-prove every identity ``permit`` was issued against, on the
    caller's connection, or raise :class:`PermitRefused`.

    The cell must still be live and owned by the incumbent; the recorded
    worker binding must still be the cell's active binding at the same
    generation (and a cell bound to none must still have none); the
    recorded package must still be the bound package (or still none);
    the recorded open claim must still be open on this cell and its
    live assignment unchanged; the recorded lease must still be the
    attachable ``fable`` lease of this project/issue at the same path and
    branch; and, until the gate admits the first action, the checkout
    HEAD must still be the bound pre-action head. Expiry is NOT judged
    here: callers that need liveness check :meth:`HandoffExecutionPermit.
    is_live` first.
    """

    _prove_cell_owner(
        connection,
        cell_id=permit.cell_id,
        incumbent_session_id=permit.incumbent_session_id,
    )
    current = _current_bindings(
        connection,
        cell_id=permit.cell_id,
        incumbent_session_id=permit.incumbent_session_id,
        work_claim_id=permit.work_claim_id,
    )
    if (
        current.binding_id != permit.binding_id
        or current.binding_generation != permit.binding_generation
    ):
        raise PermitRefused(
            f"cell {permit.cell_id}'s active worker binding is "
            f"{current.binding_id} at generation {current.binding_generation}, "
            f"not the bound {permit.binding_id} at {permit.binding_generation}"
        )
    if current.package_hash != permit.package_hash:
        raise PermitRefused(
            f"cell {permit.cell_id}'s bound package is {current.package_hash}, "
            f"not the bound {permit.package_hash}"
        )
    _prove_assignment(connection, permit)
    worktree = permit.worktree
    if worktree is not None:
        _prove_lease(connection, project_key=permit.project_key, worktree=worktree)
    _prove_head(permit, head_reader)


# -- tool authorization --------------------------------------------------


def _packet_marker(tool_input: object) -> str | None:
    from hermes_orchestrator.claude import _PACKET_MARKER

    if not isinstance(tool_input, dict):
        return None
    for field in _PACKET_MARKER_FIELDS:
        text = tool_input.get(field)
        if isinstance(text, str) and (match := _PACKET_MARKER.search(text)):
            return match.group(1)
    return None


def _same_path(left: str, right: str) -> bool:
    try:
        return Path(left).resolve(strict=False) == Path(right).resolve(strict=False)
    except OSError:
        return False


def _leased_relative_path(
    permit: HandoffExecutionPermit, raw_path: object, *, cwd: str | None
) -> tuple[str | None, str | None]:
    """(lease-relative path, refusal): the write's path must resolve
    strictly inside the permit's leased worktree."""

    if permit.worktree_path is None:
        return None, "no leased worktree is bound; file writes are not authorized"
    if not isinstance(raw_path, str) or not raw_path.strip():
        return None, "file path is missing; cannot prove it is leased"
    base = Path(cwd) if cwd else Path(permit.worktree_path)
    candidate = Path(raw_path)
    if not candidate.is_absolute():
        candidate = base / candidate
    try:
        resolved = candidate.resolve(strict=False)
        lease_root = Path(permit.worktree_path).resolve(strict=False)
    except OSError as error:
        return None, f"file path could not be resolved: {error}"
    if resolved != lease_root and lease_root not in resolved.parents:
        return None, (
            f"file path {resolved} is outside the leased worktree {lease_root}"
        )
    relative = resolved.relative_to(lease_root)
    return str(relative) if str(relative) != "." else ".", None


#: The launcher's option vocabulary, EXACT spellings only, keyed by
#: subcommand ("" = the global options that precede the subcommand). Each
#: option maps to whether it takes a value. This mirrors ``cli._parser()``
#: -- argparse resolves abbreviations (``--state-d``, ``--repo-r``,
#: ``--sess``) to these full names, so anything not spelled exactly here
#: is refused before it can reach the parser. A test pins this table to
#: the real parser so the two cannot drift.
#: INFRA-600 (correction a34949b5, packet 2): ``candidate`` is the
#: ``issue submit`` leaf (either spelling resolves to this key), and it
#: and ``candidate-ready`` take the real parser's ``--correction``. The
#: path options stay global-only: the hidden copies every nested parser
#: carries are refused after the subcommand.
LAUNCHER_OPTION_VOCABULARY: dict[str, dict[str, bool]] = {
    "": {"--repo-root": True, "--state-dir": True},
    "work-context": {"--session": True},
    "candidate-ready": {
        "--blocker": True,
        "--correction": True,
        "--json": False,
        "--project": True,
        "--status": True,
        "--verified": True,
    },
    "candidate": {"--correction": True, "--json": False},
    "target-issue": {
        "--assignment-kind": True,
        "--branch": True,
        "--cell": True,
        "--instruction": True,
        "--json": False,
        "--lane": True,
        "--project": True,
        "--session": True,
    },
}
#: Options that may legitimately repeat (argparse ``append``).
_REPEATABLE_OPTIONS = frozenset({"--verified"})


@dataclass(frozen=True, slots=True)
class BashTargets:
    """The proven targets a provisional Bash command may name.

    ``launchers``: exact absolute paths of the stable launcher (a bare
    ``hermes-orchestrator`` is also accepted); any other executable path
    is refused. ``repo_roots``/``state_dirs``: the only values
    ``--repo-root``/``--state-dir`` may carry. Empty sets refuse every
    explicit value of that flag (a bare launcher invocation needs none).
    ``option_vocabulary`` overrides :data:`LAUNCHER_OPTION_VOCABULARY`
    (the gate derives it from the real parser).
    """

    launchers: frozenset[str] = frozenset()
    repo_roots: frozenset[str] = frozenset()
    state_dirs: frozenset[str] = frozenset()
    option_vocabulary: Mapping[str, Mapping[str, bool]] | None = None
    #: The ONE push target a provisional turn may name: the lease's own
    #: remote and branch. ``None`` refuses every push before execution.
    push_remote: str | None = None
    push_branch: str | None = None


@dataclass(frozen=True, slots=True)
class BashRuling:
    allowed: bool
    counted: str | None = None
    reason: str | None = None
    #: The exact (remote, branch) an admitted push names, carried into
    #: PostToolUse so completion is proven against that same target.
    push_target: tuple[str, str] | None = None


def classify_provisional_bash(
    command: object,
    *,
    session_id: str,
    lease_path: str | None,
    targets: BashTargets | None = None,
) -> BashRuling:
    """Rule on one Bash command for a provisional (first-turn) process.

    Bash is BLOCKED except for an exact allowlist, and EVERY segment of a
    chained command (``&&``, ``||``, ``;``, ``|``, newlines) must be
    allowed on its own -- ``rm /etc/x; git commit`` is refused as a whole.
    Allowed segments:

    * ``hermes-orchestrator work-context --session <this raw session>``:
      the stable work-context read for the replacement's own identity
      (never another session's), not counted as an action;
    * ``hermes-orchestrator <transition>`` for a supported owned
      transition (``HERMES_MUTATING_TRANSITIONS``), counted;
    * under a bound lease only: ``git add``, ``git commit``, ``git push``
      (``commit``/``push`` counted as a checkpoint), and ``cd`` to the
      leased worktree itself. Without a lease no git command is allowed.

    Every segment is also refused when it carries any shell metacharacter
    (``$``, backticks, ``<``/``>`` redirection, ``(``/``)``/``{``/``}``
    substitution and grouping, ``~``/``*``/``?``/``[``/``]`` expansion,
    ``!``, backslash escapes, a single ``|`` or ``&``, ``#``), quoted or
    not, and git is held to an exact checkpoint vocabulary: no global
    options (``-c``/``-C``/``--git-dir`` can inject config or aliases), no
    force or hook-bypassing flags. A command that is not a string, cannot
    be tokenized, or contains any other segment is refused.
    """

    if not isinstance(command, str) or not command.strip():
        return BashRuling(False, reason="Bash command is empty or not a string")
    counted: str | None = None
    admitted_push: tuple[str, str] | None = None
    segments = [part.strip() for part in _PROVISIONAL_SEPARATOR.split(command)]
    if any(not part for part in segments):
        return BashRuling(False, reason="empty segment in a chained command")
    for position, segment in enumerate(segments):
        is_last = position == len(segments) - 1
        unsafe = _UNSAFE_SHELL_CHARS.search(segment)
        if unsafe is not None:
            return BashRuling(
                False,
                reason=(
                    f"segment {segment!r} contains shell metacharacter "
                    f"{unsafe.group(0)!r}: expansion, substitution, redirection, "
                    "pipes, globs, and backgrounding are refused"
                ),
            )
        try:
            tokens = shlex.split(segment, posix=True)
        except ValueError:
            return BashRuling(False, reason=f"segment {segment!r} cannot be parsed")
        if not tokens:
            continue
        executable = tokens[0]
        program = executable.rsplit("/", 1)[-1]
        # INFRA-394: "is this our launcher" is ``command_names.is_launcher``
        # (``hermes-orchestrator`` only until stage 5 -- bare ``harness`` is
        # the daemon-restarting bring-up script on seats); WHICH absolute
        # paths are trusted is ``targets.launchers``, the stable launcher.
        if "/" in executable and not (
            command_names.is_launcher(executable)
            and targets is not None
            and executable in targets.launchers
        ):
            return BashRuling(
                False,
                reason=(
                    f"segment {segment!r}: executable path {executable!r} is not a "
                    "trusted launcher; only bare commands or the stable launcher "
                    "are allowed"
                ),
            )
        if command_names.is_launcher(executable):
            refusal = _refuse_hermes_argv(tokens[1:], targets)
            if refusal is not None:
                return BashRuling(False, reason=f"segment {segment!r}: {refusal}")
            subcommand = hermes_subcommand(tokens[1:])
            if subcommand == PROVISIONAL_READ_COMMAND:
                if not _names_session(tokens, session_id):
                    return BashRuling(
                        False,
                        reason=(
                            f"segment {segment!r} must name --session exactly once, "
                            f"for this session ({session_id}) only"
                        ),
                    )
                continue
            if subcommand in HERMES_MUTATING_TRANSITIONS:
                if not is_last:
                    return BashRuling(
                        False,
                        reason=(
                            f"segment {segment!r}: a counted transition must be "
                            "the last segment so the command's own status is its "
                            "status"
                        ),
                    )
                if "--json" not in tokens:
                    return BashRuling(
                        False,
                        reason=f"segment {segment!r}: a counted transition must "
                        "run with --json so its completion can be proven",
                    )
                counted = command_names.command_ref(subcommand)
                continue
            return BashRuling(
                False,
                reason=(
                    f"segment {segment!r}: hermes-orchestrator {subcommand!r} is "
                    "not an allowed provisional command"
                ),
            )
        if program == "git":
            if lease_path is None:
                return BashRuling(
                    False,
                    reason=f"segment {segment!r}: no leased worktree is bound; git "
                    "checkpoints are not authorized",
                )
            refusal, subcommand, push_target = _rule_git_argv(tokens[1:], targets)
            if refusal is not None:
                return BashRuling(False, reason=f"segment {segment!r}: {refusal}")
            if subcommand in GIT_CHECKPOINT_COMMANDS:
                if not is_last:
                    return BashRuling(
                        False,
                        reason=(
                            f"segment {segment!r}: a checkpoint must be the last "
                            "segment so the command's own status is its status"
                        ),
                    )
                counted = f"git {subcommand}"
                admitted_push = push_target
            continue
        if program == "cd":
            if (
                lease_path is not None
                and len(tokens) == 2
                and _same_path(tokens[1], lease_path)
            ):
                continue
            return BashRuling(
                False,
                reason=f"segment {segment!r}: cd is only allowed into the leased "
                "worktree",
            )
        return BashRuling(
            False,
            reason=f"segment {segment!r}: {program!r} is not an allowed provisional "
            "command",
        )
    return BashRuling(True, counted=counted, push_target=admitted_push)


#: The ONLY chaining a provisional turn may use: ``&&``, so a failed
#: segment aborts the chain and the command's own status reflects the
#: counted (last) segment. ``;`` and newlines would let a failed
#: checkpoint hide behind a later successful segment; a single ``|`` or
#: ``&`` is refused as a metacharacter.
_PROVISIONAL_SEPARATOR = re.compile(r"&&")
#: Anything that lets the shell expand, substitute, redirect, glob, pipe,
#: background, or escape: refused outright, quoted or not.
_UNSAFE_SHELL_CHARS = re.compile(r"[$`<>(){}\[\]~*?!\\|&#;\n\r]")
_GIT_ADD_FLAGS = frozenset({"-A", "--all", "-u", "--update"})
_GIT_COMMIT_VALUE_FLAGS = frozenset({"-m", "--message"})
_GIT_COMMIT_FLAGS = frozenset({"-a", "--all"})
_GIT_PUSH_FLAGS = frozenset({"-u", "--set-upstream"})
_SAFE_REF = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]*$")
_SAFE_RELATIVE_PATH = re.compile(r"^[A-Za-z0-9._][A-Za-z0-9._/-]*$")


def _refuse_hermes_argv(argv: list[str], targets: BashTargets | None) -> str | None:
    """Every option must be an EXACT member of the launcher's vocabulary
    for its position -- global options before the subcommand, that
    subcommand's own options after it -- so argparse abbreviations
    (``--state-d``, ``--repo-r``, ``--sess``), unknown options, and
    ``-h``/``--help`` are refused. No option may repeat except the
    repeatable ones, and ``--repo-root``/``--state-dir`` may only name
    the proven targets."""

    vocabulary = (
        targets.option_vocabulary
        if targets is not None and targets.option_vocabulary is not None
        else LAUNCHER_OPTION_VOCABULARY
    )
    scope = vocabulary.get("", {})
    seen: dict[str, int] = {}
    index = 0
    subcommand: str | None = None
    #: End of the resolved command words (``issue submit``). An option
    #: argparse accepts between them (``issue --repo-root R submit``) is
    #: checked like any other -- against the leaf's vocabulary and the
    #: proven targets -- never skipped as part of the command's name.
    words_end = 0
    while index < len(argv):
        token = argv[index]
        if index < words_end and not token.startswith("-"):
            index += 1
            continue
        if token.startswith("-"):
            name, _, inline = token.partition("=")
            takes_value = scope.get(name)
            if takes_value is None:
                return f"option {token!r} is not an exact launcher option here"
            value: str | None = inline if _ else None
            if takes_value and value is None:
                if index + 1 >= len(argv) or argv[index + 1].startswith("-"):
                    return f"option {name} requires a value"
                value = argv[index + 1]
                index += 1
            if not takes_value and value is not None:
                return f"option {name} takes no value"
            seen[name] = seen.get(name, 0) + 1
            if seen[name] > 1 and name not in _REPEATABLE_OPTIONS:
                return f"option {name} may not be repeated"
            if name == "--repo-root" and (
                targets is None or value not in targets.repo_roots
            ):
                return f"--repo-root {value!r} is not the proven repository target"
            if name == "--state-dir" and (
                targets is None or value not in targets.state_dirs
            ):
                return f"--state-dir {value!r} is not the proven state target"
        elif subcommand is None:
            # INFRA-582 slice 2: a noun-verb spelling (``issue claim``) is
            # checked against its old name's vocabulary; its verb words
            # are consumed with it.
            resolved = command_aliases.resolve_words(argv[index:])
            subcommand, consumed = resolved if resolved is not None else (token, 1)
            if subcommand not in vocabulary:
                return f"subcommand {token!r} is not an allowed provisional command"
            scope = vocabulary[subcommand]
            seen = {}
            words_end = index + consumed
        index += 1
    if subcommand is None:
        return "no subcommand"
    return None


def _rule_git_argv(
    argv: list[str], targets: BashTargets | None = None
) -> tuple[str | None, str | None, tuple[str, str] | None]:
    """(refusal, subcommand): the subcommand must come FIRST (no global
    flags such as ``-c``/``-C``/``--git-dir``, which can inject config or
    aliases), and only the checkpoint vocabulary is allowed: ``add`` with
    ``-A/--all/-u/--update/.``/relative paths, ``commit`` with
    ``-m/--message <text>`` and ``-a/--all``, ``push`` with
    ``-u/--set-upstream`` plus a remote and branch name. Force, no-verify,
    hooks, exec, and every other flag are refused."""

    if not argv or argv[0].startswith("-"):
        return "git global options are not allowed before the subcommand", None, None
    subcommand, rest = argv[0], argv[1:]
    if subcommand == "add":
        for token in rest:
            if token in _GIT_ADD_FLAGS or token == ".":
                continue
            if token.startswith("-") or ".." in token.split("/"):
                return f"git add argument {token!r} is not allowed", None, None
            if not _SAFE_RELATIVE_PATH.match(token):
                return f"git add path {token!r} is not a safe relative path", None, None
        return None, subcommand, None
    if subcommand == "commit":
        index = 0
        saw_message = False
        while index < len(rest):
            token = rest[index]
            if token in _GIT_COMMIT_VALUE_FLAGS:
                if index + 1 >= len(rest) or rest[index + 1].startswith("-"):
                    return "git commit -m requires a message", None, None
                saw_message = True
                index += 2
                continue
            if token.startswith("--message="):
                saw_message = True
                index += 1
                continue
            if token in _GIT_COMMIT_FLAGS:
                index += 1
                continue
            return f"git commit argument {token!r} is not allowed", None, None
        if not saw_message:
            return "git commit requires an explicit -m message", None, None
        return None, subcommand, None
    if subcommand == "push":
        positional: list[str] = []
        for token in rest:
            if token in _GIT_PUSH_FLAGS:
                continue
            if token.startswith("-") or not _SAFE_REF.match(token):
                return f"git push argument {token!r} is not allowed", None, None
            positional.append(token)
        if len(positional) != 2:
            return "git push requires exactly a remote and a branch", None, None
        remote, branch = positional
        # Sol correction 8c3a3a84 packet 2: a push is admitted ONLY to the
        # lease's own remote and branch, the exact target its completion
        # is later proven against. Any other remote or branch is refused
        # before execution.
        if (
            targets is None
            or targets.push_remote is None
            or targets.push_branch is None
            or remote != targets.push_remote
            or branch != targets.push_branch
        ):
            expected = (
                f"{targets.push_remote} {targets.push_branch}"
                if targets is not None and targets.push_remote is not None
                else "no proven push target"
            )
            return (
                f"git push {remote} {branch} is not the leased push target "
                f"({expected})",
                None,
                None,
            )
        return None, subcommand, (remote, branch)
    return f"git {subcommand!r} is not an allowed provisional command", None, None


def _names_session(tokens: list[str], session_id: str) -> bool:
    """Exactly one ``--session`` and it names ``session_id``: a duplicate
    (whose later value could decide the effective target) refuses."""

    values: list[str] = []
    for index, token in enumerate(tokens):
        if token == "--session" and index + 1 < len(tokens):
            values.append(tokens[index + 1])
        elif token.startswith("--session="):
            values.append(token.split("=", 1)[1])
    return len(values) == 1 and values[0] == session_id


def authorize_tool(
    permit: HandoffExecutionPermit,
    *,
    tool_name: str,
    tool_input: object,
    cwd: str | None,
    packet_admissible: Callable[[str], bool] | None = None,
    bash_targets: BashTargets | None = None,
) -> ToolDecision:
    """Rule on one tool use BEFORE it runs (the PreToolUse first-turn gate).

    * The process cwd must be exactly the leased worktree when one is
      bound. With no leased worktree, file tools are refused outright and
      only explicitly supported non-file transitions may proceed.
    * A write tool's path must resolve inside the leased worktree
      (counted as the first action, referenced by its lease-relative
      path).
    * ``Bash`` is blocked except the exact provisional allowlist
      (:func:`classify_provisional_bash`), every chained segment judged
      on its own; a transition or checkpoint segment counts.
    * ``Agent`` must be packet-bound, and -- when ``packet_admissible`` is
      supplied -- that packet must be admissible for the permit's own
      provisional identity (planned or reserved on the permit's cell)
      before it counts; an unbound or foreign launch is refused.
    """

    if permit.worktree_path is not None and (
        cwd is None or not _same_path(cwd, permit.worktree_path)
    ):
        return ToolDecision(
            False,
            f"process cwd {cwd!r} is not the leased worktree {permit.worktree_path!r}",
        )
    if tool_name in LEAD_WRITE_TOOLS:
        raw = None
        if isinstance(tool_input, dict):
            for field in _WRITE_PATH_FIELDS[tool_name]:
                if isinstance(tool_input.get(field), str):
                    raw = tool_input[field]
                    break
        relative, refusal = _leased_relative_path(permit, raw, cwd=cwd)
        if refusal is not None:
            return ToolDecision(False, refusal)
        return ToolDecision(True, counted_ref=relative, counted_tool=tool_name)
    if tool_name == "Bash":
        command = tool_input.get("command") if isinstance(tool_input, dict) else None
        ruling = classify_provisional_bash(
            command,
            session_id=permit.replacement_session_id,
            lease_path=permit.worktree_path,
            targets=bash_targets,
        )
        if not ruling.allowed:
            return ToolDecision(False, ruling.reason)
        return ToolDecision(
            True,
            counted_ref=ruling.counted,
            counted_tool="Bash",
            push_target=ruling.push_target,
        )
    if tool_name == "Agent":
        packet = _packet_marker(tool_input)
        if packet is None:
            return ToolDecision(
                False, "child launches under a first-turn permit must be packet-bound"
            )
        if packet_admissible is not None and not packet_admissible(packet):
            return ToolDecision(
                False,
                f"packet:{packet} is not admissible for this permit's cell "
                f"{permit.cell_id}",
            )
        return ToolDecision(True, counted_ref=f"packet:{packet}", counted_tool="Agent")
    return ToolDecision(True)


def action_refusal(
    permit: HandoffExecutionPermit,
    event: ClaudeEvent,
    *,
    cwd: Path | str | None,
) -> str | None:
    """Why an OBSERVED stream action may NOT count under ``permit``, or
    ``None``. The post-hoc counterpart of :func:`authorize_tool`: a write
    must sit inside the leased worktree (and a permit with no leased
    worktree never counts a write); non-file actions carry no path."""

    if event.action_tool is None or event.action_tool_use_id is None:
        return "not an observed executable action"
    if event.action_tool not in LEAD_WRITE_TOOLS:
        return None
    summary = event.action_summary or ""
    if summary.endswith("…"):
        return "write path is truncated; cannot prove it is leased"
    _relative, refusal = _leased_relative_path(
        permit, summary, cwd=str(cwd) if cwd is not None else None
    )
    return refusal


# -- store -------------------------------------------------------------


class HandoffExecutionPermits:
    """Issue, prove, consume, revoke, and read first-turn execution permits."""

    def __init__(
        self,
        database: Database,
        *,
        events: EventStore | None = None,
        now: Callable[[], datetime] = _utc_now,
        permit_ids: Callable[[], str] | None = None,
        ttl: timedelta = DEFAULT_PERMIT_TTL,
    ) -> None:
        self._database = database
        self._events = events
        self._now = now
        self._permit_ids = permit_ids or (lambda: uuid.uuid4().hex)
        self._ttl = ttl

    # -- reads ---------------------------------------------------------

    def get(self, permit_id: str) -> HandoffExecutionPermit:
        row = self._database.execute(
            "SELECT * FROM handoff_execution_permits WHERE permit_id = ?",
            (permit_id,),
        ).fetchone()
        if row is None:
            raise KeyError(permit_id)
        return _row_to_permit(row)

    def for_handoff(self, handoff_id: str) -> list[HandoffExecutionPermit]:
        """Every permit ever issued for ``handoff_id``, newest first, in
        ANY state -- recovery must see a revoked or consumed permit, never
        mistake it for "no permit"."""

        rows = self._database.execute(
            "SELECT * FROM handoff_execution_permits WHERE handoff_id = ? "
            "ORDER BY issued_at DESC, rowid DESC",
            (handoff_id,),
        ).fetchall()
        return [_row_to_permit(row) for row in rows]

    def active_for_cell(self, cell_id: str) -> HandoffExecutionPermit | None:
        """The cell's one ``active`` permit (expired or not), if any."""

        row = self._database.execute(
            "SELECT * FROM handoff_execution_permits "
            "WHERE cell_id = ? AND state = 'active'",
            (cell_id,),
        ).fetchone()
        return _row_to_permit(row) if row is not None else None

    def live_for_replacement(
        self,
        session_id: str,
        *,
        cell_id: str | None = None,
        head_reader: HeadReader | None = None,
    ) -> HandoffExecutionPermit | None:
        return live_permit_for_replacement(
            self._database,
            session_id,
            cell_id=cell_id,
            now=self._now(),
            head_reader=head_reader,
        )

    # -- transitions ---------------------------------------------------

    def issue(
        self,
        *,
        handoff_id: str,
        cell_id: str,
        project_key: str,
        incumbent_session_id: str,
        replacement_session_id: str,
        replacement_profile_alias: str,
        worktree: PermitWorktree | None,
        head_sha: str | None,
        work_claim_id: str | None = None,
    ) -> HandoffExecutionPermit:
        """Issue the permit atomically, proving every bound identity first.

        Refuses (zero writes) unless: the cell is live and owned by the
        incumbent; the handoff exists for this cell and is still
        ``submitted``; the cell's active worker binding (when one exists)
        names the incumbent; the named work claim (when given) is this
        cell's open claim; and the named worktree lease (when given) is the
        attachable ``fable`` lease of this project and the claim's issue at
        that path and branch. Exactly idempotent: a prior ``active`` permit
        for this (handoff, replacement session, profile) is returned only
        when every freshly proven binding -- worker binding, package,
        claim, assignment, lease, head -- equals what it recorded; any
        other prior ``active`` permit for the cell is revoked as
        superseded in the same transaction and a fresh one issued.
        """

        now = self._now()
        stamp = now.isoformat()
        with self._database.transaction() as connection:
            _prove_cell_owner(
                connection, cell_id=cell_id, incumbent_session_id=incumbent_session_id
            )
            handoff = connection.execute(
                "SELECT cell_id, state FROM handoffs WHERE handoff_id = ?",
                (handoff_id,),
            ).fetchone()
            if handoff is None or str(handoff["cell_id"]) != cell_id:
                raise PermitRefused(
                    f"handoff {handoff_id} does not belong to {cell_id}"
                )
            if str(handoff["state"]) != "submitted":
                raise PermitRefused(
                    f"handoff {handoff_id} is {handoff['state']}, not submitted"
                )
            proven = _current_bindings(
                connection,
                cell_id=cell_id,
                incumbent_session_id=incumbent_session_id,
                work_claim_id=work_claim_id,
            )
            if worktree is not None:
                if work_claim_id is not None:
                    claim_issue = connection.execute(
                        "SELECT issue_id FROM work_claims WHERE claim_id = ?",
                        (work_claim_id,),
                    ).fetchone()
                    if claim_issue is None or str(claim_issue["issue_id"]) != (
                        worktree.issue_id
                    ):
                        raise PermitRefused(
                            f"worktree lease {worktree.lease_id} is for issue "
                            f"{worktree.issue_id}, not the open claim's issue"
                        )
                _prove_lease(connection, project_key=project_key, worktree=worktree)
            existing = connection.execute(
                "SELECT * FROM handoff_execution_permits "
                "WHERE cell_id = ? AND state = 'active'",
                (cell_id,),
            ).fetchone()
            if existing is not None:
                prior = _row_to_permit(existing)
                if (
                    prior.handoff_id == handoff_id
                    and prior.replacement_session_id == replacement_session_id
                    and prior.replacement_profile_alias == replacement_profile_alias
                    and prior.incumbent_session_id == incumbent_session_id
                    and prior.binding_id == proven.binding_id
                    and prior.binding_generation == proven.binding_generation
                    and prior.package_hash == proven.package_hash
                    and prior.work_claim_id == proven.work_claim_id
                    and prior.assignment_id == proven.assignment_id
                    and prior.worktree == worktree
                    and prior.head_sha == head_sha
                    and prior.is_live(now)
                ):
                    return prior
                self._transition(
                    connection,
                    prior.permit_id,
                    to_state="revoked",
                    stamp=stamp,
                    reason=(
                        f"superseded by a new permit for handoff {handoff_id} "
                        "with different bindings"
                    ),
                )
            permit_id = self._permit_ids()
            connection.execute(
                "INSERT INTO handoff_execution_permits("
                "permit_id, handoff_id, cell_id, project_key, "
                "incumbent_session_id, replacement_session_id, "
                "replacement_profile_alias, binding_id, binding_generation, "
                "package_hash, work_claim_id, assignment_id, worktree_lease_id, "
                "lease_issue_id, worktree_path, branch, head_sha, state, "
                "issued_at, expires_at"
                ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, "
                "'active', ?, ?)",
                (
                    permit_id,
                    handoff_id,
                    cell_id,
                    project_key,
                    incumbent_session_id,
                    replacement_session_id,
                    replacement_profile_alias,
                    proven.binding_id,
                    proven.binding_generation,
                    proven.package_hash,
                    proven.work_claim_id,
                    proven.assignment_id,
                    worktree.lease_id if worktree is not None else None,
                    worktree.issue_id if worktree is not None else None,
                    worktree.path if worktree is not None else None,
                    worktree.branch if worktree is not None else None,
                    head_sha,
                    stamp,
                    (now + self._ttl).isoformat(),
                ),
            )
            self._journal(
                connection,
                ISSUED_EVENT,
                permit_id,
                {
                    "handoff_id": handoff_id,
                    "cell_id": cell_id,
                    "incumbent_session_id": incumbent_session_id,
                    "replacement_session_id": replacement_session_id,
                    "replacement_profile_alias": replacement_profile_alias,
                    "binding_generation": proven.binding_generation,
                    "package_hash": proven.package_hash,
                    "work_claim_id": proven.work_claim_id,
                    "assignment_id": proven.assignment_id,
                    "worktree_lease_id": (
                        worktree.lease_id if worktree is not None else None
                    ),
                    "head_sha": head_sha,
                },
            )
        return self.get(permit_id)

    def rebind_head_in(
        self, connection: sqlite3.Connection, permit_id: str, *, head_sha: str
    ) -> HandoffExecutionPermit:
        """After a COMPLETED checkpoint (PostToolUse), bind the permit to the
        checkout's observed new HEAD so exact HEAD reproof continues from
        there. Only an active permit with a bound lease rebinds."""

        row = connection.execute(
            "SELECT * FROM handoff_execution_permits WHERE permit_id = ?",
            (permit_id,),
        ).fetchone()
        if row is None:
            raise PermitRefused(f"permit {permit_id} does not exist")
        permit = _row_to_permit(row)
        if permit.state != "active":
            raise PermitRefused(f"permit {permit_id} is {permit.state}, not active")
        if permit.worktree_path is None:
            raise PermitRefused(f"permit {permit_id} binds no leased worktree")
        connection.execute(
            "UPDATE handoff_execution_permits SET head_sha = ? "
            "WHERE permit_id = ? AND state = 'active'",
            (head_sha, permit_id),
        )
        self._journal(
            connection,
            "handoff_permit.head_rebound",
            permit_id,
            {"from": permit.head_sha, "to": head_sha},
        )
        refreshed = connection.execute(
            "SELECT * FROM handoff_execution_permits WHERE permit_id = ?",
            (permit_id,),
        ).fetchone()
        return _row_to_permit(refreshed)

    def record_action_in(
        self,
        connection: sqlite3.Connection,
        permit_id: str,
        *,
        tool: str,
        ref: str,
    ) -> HandoffExecutionPermit:
        """Record the first action that COMPLETED under the permit (the
        PostToolUse hook; PreToolUse only authorizes). Idempotent: only the
        first is kept. A non-active permit refuses."""

        row = connection.execute(
            "SELECT * FROM handoff_execution_permits WHERE permit_id = ?",
            (permit_id,),
        ).fetchone()
        if row is None:
            raise PermitRefused(f"permit {permit_id} does not exist")
        permit = _row_to_permit(row)
        if permit.state != "active":
            raise PermitRefused(f"permit {permit_id} is {permit.state}, not active")
        if permit.first_action_at is not None:
            return permit
        stamp = self._now().isoformat()
        connection.execute(
            "UPDATE handoff_execution_permits SET first_action_at = ?, "
            "first_action_tool = ?, first_action_ref = ? "
            "WHERE permit_id = ? AND state = 'active' AND first_action_at IS NULL",
            (stamp, tool, ref[:200], permit_id),
        )
        self._journal(
            connection, ACTION_EVENT, permit_id, {"tool": tool, "ref": ref[:200]}
        )
        refreshed = connection.execute(
            "SELECT * FROM handoff_execution_permits WHERE permit_id = ?",
            (permit_id,),
        ).fetchone()
        return _row_to_permit(refreshed)

    def record_action(
        self, permit_id: str, *, tool: str, ref: str
    ) -> HandoffExecutionPermit:
        with self._database.transaction() as connection:
            return self.record_action_in(connection, permit_id, tool=tool, ref=ref)

    def consume_in(
        self,
        connection: sqlite3.Connection,
        permit_id: str,
        *,
        handoff_id: str,
        cell_id: str,
        incumbent_session_id: str,
        replacement_session_id: str,
        replacement_profile_alias: str,
    ) -> HandoffExecutionPermit:
        """Consume the permit on the caller's OPEN transfer transaction.

        The exact handoff, cell, incumbent, replacement session and profile
        must match, and :func:`prove_permit_in` must pass on this same
        connection; any mismatch, or a permit that is not ``active``,
        raises :class:`PermitRefused` so the caller's whole transfer rolls
        back. Expiry is not re-checked here: timeliness was proven when
        the acknowledgement was accepted, and an acknowledged permit must
        be consumable by recovery without re-running the action.
        """

        row = connection.execute(
            "SELECT * FROM handoff_execution_permits WHERE permit_id = ?",
            (permit_id,),
        ).fetchone()
        if row is None:
            raise PermitRefused(f"permit {permit_id} does not exist")
        permit = _row_to_permit(row)
        if permit.state != "active":
            raise PermitRefused(f"permit {permit_id} is {permit.state}, not active")
        if (
            permit.handoff_id != handoff_id
            or permit.cell_id != cell_id
            or permit.incumbent_session_id != incumbent_session_id
            or permit.replacement_session_id != replacement_session_id
            or permit.replacement_profile_alias != replacement_profile_alias
        ):
            raise PermitRefused(
                f"permit {permit_id} was issued for a different handoff, cell, "
                "incumbent, or replacement identity"
            )
        prove_permit_in(connection, permit)
        stamp = self._now().isoformat()
        self._transition(connection, permit_id, to_state="consumed", stamp=stamp)
        self._journal(
            connection,
            CONSUMED_EVENT,
            permit_id,
            {
                "handoff_id": handoff_id,
                "cell_id": cell_id,
                "replacement_session_id": replacement_session_id,
            },
        )
        refreshed = connection.execute(
            "SELECT * FROM handoff_execution_permits WHERE permit_id = ?",
            (permit_id,),
        ).fetchone()
        return _row_to_permit(refreshed)

    def revoke(self, permit_id: str, *, reason: str) -> HandoffExecutionPermit:
        """Revoke an ``active`` permit; any other state is returned unchanged."""

        with self._database.transaction() as connection:
            self.revoke_in(connection, permit_id, reason=reason)
        return self.get(permit_id)

    def revoke_in(
        self, connection: sqlite3.Connection, permit_id: str, *, reason: str
    ) -> bool:
        """Revoke an ``active`` permit inside the caller's transaction
        (INFRA-302: a renewal revokes the expired permit and issues its
        replacement atomically). Returns whether the state changed."""

        stamp = self._now().isoformat()
        changed = self._transition(
            connection, permit_id, to_state="revoked", stamp=stamp, reason=reason
        )
        if changed:
            self._journal(connection, REVOKED_EVENT, permit_id, {"reason": reason})
        return changed

    # -- internals -----------------------------------------------------

    @staticmethod
    def _transition(
        connection: sqlite3.Connection,
        permit_id: str,
        *,
        to_state: str,
        stamp: str,
        reason: str | None = None,
    ) -> bool:
        if to_state == "consumed":
            cursor = connection.execute(
                "UPDATE handoff_execution_permits SET state = 'consumed', "
                "consumed_at = ? WHERE permit_id = ? AND state = 'active'",
                (stamp, permit_id),
            )
        else:
            cursor = connection.execute(
                "UPDATE handoff_execution_permits SET state = 'revoked', "
                "revoked_at = ?, revoke_reason = ? "
                "WHERE permit_id = ? AND state = 'active'",
                (stamp, reason, permit_id),
            )
        if to_state == "consumed" and cursor.rowcount != 1:
            raise PermitRefused(f"permit {permit_id} could not be consumed")
        return cursor.rowcount == 1

    def _journal(
        self,
        connection: sqlite3.Connection,
        event_type: str,
        permit_id: str,
        payload: dict[str, Any],
    ) -> None:
        if self._events is None:
            return
        self._events.append(
            connection,
            EventInput(
                event_type=event_type,
                aggregate_type="handoff_permit",
                aggregate_id=permit_id,
                payload=payload,
            ),
        )


def completed_action_provenance(permit: HandoffExecutionPermit) -> str | None:
    """The durable provenance of the permit's first COMPLETED action, as
    recorded by the PostToolUse hook -- ``None`` until one completed."""

    if (
        permit.first_action_at is None
        or not permit.first_action_tool
        or not permit.first_action_ref
    ):
        return None
    return (
        f"{permit.first_action_tool}: {permit.first_action_ref} "
        f"(completed {permit.first_action_at}; permit {permit.permit_id})"
    )


def resolve_live_permit(
    database: Database,
    session_id: str,
    *,
    cell_id: str | None = None,
    now: datetime | None = None,
    head_reader: HeadReader | None = None,
) -> tuple[HandoffExecutionPermit | None, str | None]:
    """(permit, refusal) for the permit naming ``session_id`` as the
    replacement: the permit when exactly one ``active`` row matches, is
    unexpired, and :func:`prove_permit_in` passes; otherwise ``None``
    plus the reason. The reason is ``None`` -- an ordinary session no
    gate touches -- ONLY when no permit row of any state names the
    session, or its newest permit was consumed and the session is now
    the cell's current durable owner. A revoked or expired first-turn
    permit, or a consumed one whose ownership later moved, keeps every
    provisional gate closed rather than letting the session pass as
    ordinary.
    """

    moment = now if now is not None else _utc_now()
    if cell_id is not None:
        rows = database.execute(
            "SELECT * FROM handoff_execution_permits "
            "WHERE replacement_session_id = ? AND cell_id = ? "
            "ORDER BY issued_at DESC, rowid DESC",
            (session_id, cell_id),
        ).fetchall()
    else:
        rows = database.execute(
            "SELECT * FROM handoff_execution_permits "
            "WHERE replacement_session_id = ? ORDER BY issued_at DESC, rowid DESC",
            (session_id,),
        ).fetchall()
    if not rows:
        return None, None
    permits = [_row_to_permit(row) for row in rows]
    active = [permit for permit in permits if permit.state == "active"]
    if len(active) > 1:
        return None, "more than one active permit names this session"
    if not active:
        # A session that was EVER a first-turn replacement is never an
        # ordinary session again until it is the cell's current durable
        # owner: a consumed permit whose transfer committed lets it pass
        # as the owner; a revoked one (or a consumed one whose ownership
        # later moved) keeps every gate closed.
        latest = permits[0]
        owner = database.execute(
            "SELECT 1 FROM project_cells WHERE cell_id = ? AND session_id = ? "
            "AND state IN ('starting', 'active', 'handoff_required', 'paused')",
            (latest.cell_id, session_id),
        ).fetchone()
        if latest.state == "consumed" and owner is not None:
            return None, None
        if latest.state == "consumed":
            return None, (
                f"permit {latest.permit_id} was consumed but session {session_id} "
                f"is not cell {latest.cell_id}'s current owner"
            )
        return None, (
            f"permit {latest.permit_id} was revoked "
            f"({latest.revoke_reason or 'no reason recorded'})"
        )
    permit = active[0]
    if not permit.is_live(moment):
        return None, f"permit {permit.permit_id} expired at {permit.expires_at}"
    try:
        prove_permit_in(database, permit, head_reader=head_reader)
    except PermitRefused as error:
        return None, f"permit {permit.permit_id} no longer proves: {error}"
    return permit, None


def live_permit_for_replacement(
    database: Database,
    session_id: str,
    *,
    cell_id: str | None = None,
    now: datetime | None = None,
    head_reader: HeadReader | None = None,
) -> HandoffExecutionPermit | None:
    """The live, fully re-proven permit naming ``session_id`` as the
    replacement, or ``None`` (fail closed on any drift)."""

    permit, _reason = resolve_live_permit(
        database, session_id, cell_id=cell_id, now=now, head_reader=head_reader
    )
    return permit
