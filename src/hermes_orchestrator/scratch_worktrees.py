"""Builder scratch checkouts under a project's owned scratch root.

INFRA-428 slice C introduced ``scratch-worktree add``: create ONE checkout
under :attr:`ProjectConfig.scratch_worktree_root`, then journal one
``worktree.cleanup_candidate`` event naming it, so the existing untracked
cleanup sweep inventories and reclaims it. INFRA-384 moves that one
implementation here so the CLI and the CI settlement tick (which
materializes one checkout per correction with CI failure groups,
INFRA-585) call the same code.

Order is always create, then nominate. A crash in between leaves a real
checkout with no nomination; :func:`ensure_scratch_worktree` (the tick's
entry) finds the existing checkout on its next run, reuses it, and writes
the missing nomination, so replay converges on one checkout and one
nomination.
"""

from __future__ import annotations

import json
import os
import shlex
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from hermes_orchestrator import command_names
from hermes_orchestrator.events import EventInput, EventStore
from hermes_orchestrator.git import GitError, WorktreeBranchHeld, WorktreeGit
from hermes_orchestrator.worktrees import (
    HOLDER_REPORT_COMMAND,
    CheckoutProofRefused,
    IssueWorktreeRefused,
    _prove_registered_checkout,
    branch_holder_kind,
    holder_disposition_hint,
)

#: The aggregate type every untracked-checkout event uses (the sweep's
#: candidate set reads it).
UNTRACKED_AGGREGATE_TYPE = "worktree_untracked"
CLEANUP_CANDIDATE_EVENT = "worktree.cleanup_candidate"


class ScratchWorktreeConflict(GitError):
    """An existing path is not a checkout of the expected branch, so it
    cannot be reused. Nothing is created or journaled."""


@dataclass(frozen=True, slots=True)
class ScratchWorktree:
    path: Path
    branch: str
    head_sha: str
    #: True when this call created the branch (not only the checkout).
    created_branch: bool
    #: True when the checkout already existed on ``branch`` (a replay).
    reused: bool
    #: True when this call wrote the nomination event.
    nominated: bool


def _validated_child_path(root: Path, name: str, *, noun: str) -> Path:
    """``<root>/<name>``, or ``ValueError`` when ``name`` is not a single
    plain path segment. Shared by :func:`scratch_worktree_path` and
    :func:`artifact_dir_path` (INFRA-558 correction 1b6bfb08 packet 4):
    the two had byte-identical bodies, differing only in ``noun``."""

    if not name or name != Path(name).name or name in {".", ".."}:
        raise ValueError(
            f"{noun} name {name!r} must be ONE plain path segment (no "
            "'/', no '..'); it is joined onto the project's "
            f"{noun.split()[0]} root and never escapes it"
        )
    return root / name


def scratch_worktree_path(root: Path, name: str) -> Path:
    """``<root>/<name>``, or ``ValueError`` when ``name`` is not a single
    plain path segment."""

    return _validated_child_path(root, name, noun="scratch worktree")


def artifact_dir_path(root: Path, name: str) -> Path:
    """``<root>/<name>``, or ``ValueError`` when ``name`` is not a single
    plain path segment.

    Same shape and validation as :func:`scratch_worktree_path`
    (INFRA-428 slice C), reused for ``artifact-dir`` (INFRA-558): the
    directory name is joined onto the project's artifact root and never
    escapes it.
    """

    return _validated_child_path(root, name, noun="artifact directory")


def create_scratch_checkout(
    git: WorktreeGit,
    *,
    repo_path: Path,
    integration_branch: str,
    path: Path,
    branch: str,
    start_point: str | None,
) -> tuple[bool, str]:
    """Run ``git worktree add`` for ``path`` on ``branch``.

    Checks out ``branch`` when it exists locally; otherwise creates it at
    ``start_point``, which defaults to the FETCHED
    ``origin/<integration_branch>`` (the start point
    ``prepare_issue_worktree`` uses). Answers ``(created_branch,
    head_sha)``. Raises ``WorktreeBranchHeld``/``GitError``/``OSError``
    unchanged; git itself refuses a populated path.
    """

    if git.local_branch_exists(repo_path, branch):
        path.parent.mkdir(parents=True, exist_ok=True)
        git.worktree_add_branch(repo_path, path, branch)
        created_branch = False
    else:
        if start_point is None:
            git.fetch(repo_path, "origin", integration_branch)
            start_point = f"origin/{integration_branch}"
        path.parent.mkdir(parents=True, exist_ok=True)
        git.worktree_add_new_branch(repo_path, path, branch, start_point)
        created_branch = True
    return created_branch, git.head_sha(path)


def nominate_scratch_checkout(
    database: Any,
    *,
    project_key: str,
    issue_id: str | None,
    path: Path,
    branch: str,
    head_sha: str | None,
    source: str,
    details: Mapping[str, Any] | None = None,
) -> None:
    """Journal the ``worktree.cleanup_candidate`` event for ``path``.

    The nominated spelling is the realpath, the spelling git registers
    (the sweep matches candidates against ``git worktree list``)."""

    nominated = str(path.resolve())
    with database.transaction() as connection:
        EventStore(database).append(
            connection,
            EventInput(
                event_type=CLEANUP_CANDIDATE_EVENT,
                aggregate_type=UNTRACKED_AGGREGATE_TYPE,
                aggregate_id=nominated,
                payload={
                    "project_key": project_key,
                    "issue_id": issue_id,
                    "path": nominated,
                    "branch": branch,
                    "head_sha": head_sha,
                    "source": source,
                    **dict(details or {}),
                },
            ),
        )


def scratch_checkout_nominated(
    database: Any, path: Path, *, source: str | None = None
) -> bool:
    """Whether a cleanup nomination already names ``path`` (and, when
    ``source`` is given, was journaled with that ``source``)."""

    sql = (
        "SELECT 1 FROM events WHERE event_type = ? AND aggregate_type = ? "
        "AND aggregate_id = ?"
    )
    params: tuple[Any, ...] = (
        CLEANUP_CANDIDATE_EVENT,
        UNTRACKED_AGGREGATE_TYPE,
        str(path.resolve()),
    )
    if source is not None:
        sql += " AND json_extract(payload_json, '$.source') = ?"
        params += (source,)
    row = database.execute(sql + " LIMIT 1", params).fetchone()
    return row is not None


#: Suffix of the nomination ``source`` journaled for a path that could not
#: be reused: it makes the path visible to the cleanup sweep and the
#: operator report without the caller's own reclaim evidence (``details``),
#: so a foreign checkout at that path is never removed on the caller's
#: behalf -- only on the ordinary sweep's integration evidence.
CONFLICT_SOURCE_SUFFIX = ".conflict"


@dataclass(frozen=True, slots=True)
class PreparedScratchCheckout:
    """The git half of :func:`ensure_scratch_worktree`
    (:func:`prepare_scratch_checkout`): what is on disk now, before the
    nomination is journaled."""

    path: Path
    branch: str
    head_sha: str | None
    created_branch: bool
    reused: bool
    #: True when an empty directory an interrupted ``git worktree add``
    #: left behind was pruned and removed before the create.
    recovered: bool
    #: Why an existing path cannot be reused, or ``None``.
    conflict: str | None
    #: The checkout already holding ``branch`` when the create was
    #: refused for it (``WorktreeBranchHeld``); ``conflict`` is then git's
    #: refusal and nothing exists at ``path``.
    holder: Path | None = None


def scratch_remove_command(project_key: str, name: str) -> str:
    """The ``scratch-worktree remove`` command line for ``name``."""

    return command_names.render(
        "scratch-worktree",
        "remove",
        "--project",
        shlex.quote(project_key),
        "--name",
        shlex.quote(name),
    )


def _reuse_conflict(
    git: WorktreeGit,
    *,
    project_key: str,
    repo_path: Path,
    path: Path,
    branch: str,
    start_point: str,
) -> str | None:
    """Why the existing ``path`` is not a reusable checkout of ``branch``,
    naming the command that clears that cause, or ``None`` when it is
    reusable.

    Reusable is what an issue lane's existing checkout must prove
    (:func:`~hermes_orchestrator.worktrees._prove_registered_checkout`: a
    registered worktree of ``repo_path`` on ``branch``) plus a clean
    status. Each cause names one command; running it lets the next
    attempt reuse or create the checkout:

    * ``unregistered directory`` -- ``scratch-worktree remove`` (which
      removes an unregistered directory at a path the harness itself
      refused as a CI group checkout);
    * ``wrong branch`` -- ``git switch`` the checkout onto ``branch``;
    * ``dirty checkout`` -- commit the work onto ``branch``, or drop it.
    """

    where = shlex.quote(str(path))
    try:
        _prove_registered_checkout(git, repo_path=repo_path, path=path, branch=branch)
        status = git.status_of(path)
    except CheckoutProofRefused as refused:
        if refused.cause == "unregistered":
            return (
                f"unregistered directory: {path} exists but is not a "
                f"registered worktree of {repo_path}. Clear it with "
                f"`{scratch_remove_command(project_key, path.name)}`"
            )
        if git.local_branch_exists(repo_path, branch):
            switch = f"git -C {where} switch {shlex.quote(branch)}"
        else:
            switch = (
                f"git -C {where} switch -c {shlex.quote(branch)} "
                f"{shlex.quote(start_point)}"
            )
        return (
            f"wrong branch: {path} is a registered worktree of {repo_path} "
            f"but not on {branch!r}. Clear it with `{switch}`"
        )
    except (IssueWorktreeRefused, GitError) as error:
        report = HOLDER_REPORT_COMMAND.format(project=shlex.quote(project_key))
        return (
            f"unreadable checkout: {path} could not be read ({error}); "
            f"`{report}` shows what holds it"
        )
    if not status.clean:
        return (
            f"dirty checkout: {path} is on {branch!r} but has uncommitted "
            f"work. Keep it with `git -C {where} add -A && git -C {where} "
            "commit -m 'Keep uncommitted group checkout work'`, or drop it "
            f"with `git -C {where} reset --hard && git -C {where} clean -fd`"
        )
    return None


def prepare_scratch_checkout(
    git: WorktreeGit,
    *,
    repo_path: Path,
    integration_branch: str,
    path: Path,
    branch: str,
    start_point: str | None,
    project_key: str,
) -> PreparedScratchCheckout:
    """Create ``path`` on ``branch``, or find it already there. Git only:
    never touches the database, so it may run in a worker thread.

    * An existing path is reused only when it is a registered worktree
      of ``repo_path``, on ``branch``, with a clean status (a replay, or
      a crash after the create).
    * An EMPTY directory is what an interrupted ``git worktree add``
      leaves: ``git worktree prune`` drops any stale registration, the
      directory is removed and the create runs again.
    * Any other existing path is answered as a ``conflict``; nothing is
      changed. The caller journals the nomination before refusing, so the
      cleanup sweep still sees the path.
    """

    recovered = False
    if path.exists() or path.is_symlink():
        empty = path.is_dir() and not path.is_symlink() and not any(path.iterdir())
        if not empty:
            conflict = _reuse_conflict(
                git,
                project_key=project_key,
                repo_path=repo_path,
                path=path,
                branch=branch,
                start_point=start_point or f"origin/{integration_branch}",
            )
            if conflict is not None:
                return PreparedScratchCheckout(
                    path=path,
                    branch=branch,
                    head_sha=None,
                    created_branch=False,
                    reused=False,
                    recovered=False,
                    conflict=conflict,
                )
            return PreparedScratchCheckout(
                path=path,
                branch=branch,
                head_sha=git.head_sha(path),
                created_branch=False,
                reused=True,
                recovered=False,
                conflict=None,
            )
        git.worktree_prune(repo_path)
        path.rmdir()
        recovered = True
    created_branch, head_sha = create_scratch_checkout(
        git,
        repo_path=repo_path,
        integration_branch=integration_branch,
        path=path,
        branch=branch,
        start_point=start_point,
    )
    return PreparedScratchCheckout(
        path=path,
        branch=branch,
        head_sha=head_sha,
        created_branch=created_branch,
        reused=False,
        recovered=recovered,
        conflict=None,
    )


def record_scratch_checkout(
    database: Any,
    prepared: PreparedScratchCheckout,
    *,
    project_key: str,
    issue_id: str | None,
    source: str,
    details: Mapping[str, Any] | None = None,
) -> ScratchWorktree:
    """The database half of :func:`ensure_scratch_worktree`: journal the
    missing nomination (once per path and ``source``), or -- for a path
    that could not be reused -- one ``<source>.conflict`` nomination
    carrying no reclaim ``details`` and then
    :class:`ScratchWorktreeConflict`. Runs on the database's own thread."""

    nominated = False
    if prepared.conflict is not None:
        conflict_source = source + CONFLICT_SOURCE_SUFFIX
        if not scratch_checkout_nominated(
            database, prepared.path, source=conflict_source
        ):
            nominate_scratch_checkout(
                database,
                project_key=project_key,
                issue_id=issue_id,
                path=prepared.path,
                branch=prepared.branch,
                head_sha=None,
                source=conflict_source,
                details={"conflict": prepared.conflict},
            )
        raise ScratchWorktreeConflict(prepared.conflict)
    if not scratch_checkout_nominated(database, prepared.path, source=source):
        nominate_scratch_checkout(
            database,
            project_key=project_key,
            issue_id=issue_id,
            path=prepared.path,
            branch=prepared.branch,
            head_sha=prepared.head_sha,
            source=source,
            details=details,
        )
        nominated = True
    assert prepared.head_sha is not None
    return ScratchWorktree(
        path=prepared.path,
        branch=prepared.branch,
        head_sha=prepared.head_sha,
        created_branch=prepared.created_branch,
        reused=prepared.reused,
        nominated=nominated,
    )


def ensure_scratch_worktree(
    database: Any,
    git: WorktreeGit,
    *,
    project_key: str,
    repo_path: Path,
    integration_branch: str,
    path: Path,
    branch: str,
    start_point: str | None,
    issue_id: str | None,
    source: str,
    details: Mapping[str, Any] | None = None,
) -> ScratchWorktree:
    """Materialize ``path`` on ``branch`` and nominate it, idempotently:
    :func:`prepare_scratch_checkout` then :func:`record_scratch_checkout`.
    Never runs inside a database transaction of the caller."""

    prepared = prepare_scratch_checkout(
        git,
        repo_path=repo_path,
        integration_branch=integration_branch,
        path=path,
        branch=branch,
        start_point=start_point,
        project_key=project_key,
    )
    return record_scratch_checkout(
        database,
        prepared,
        project_key=project_key,
        issue_id=issue_id,
        source=source,
        details=details,
    )


#: The nomination ``source`` of a CI failure group's checkout.
GROUP_CHECKOUT_SOURCE = "ci_failure_group"
#: Packet states after which a group checkout holds no more work.
TERMINAL_PACKET_STATES = ("accepted", "rejected", "failed")


class GroupCheckoutMaterializer:
    """INFRA-384: the CI settlement tick's group checkout materializer.

    :meth:`prepare` is the git work (run in a worker thread; it never
    touches the database, whose connection is bound to the event-loop
    thread) and :meth:`record` the nomination (on the loop thread). A
    group checkout always starts from the lane branch the planner named;
    it never fetches or falls back to the integration branch."""

    def __init__(
        self,
        database: Any,
        git: WorktreeGit,
        projects: Mapping[str, Any],
        *,
        state_dir: Path | None = None,
    ) -> None:
        self._database = database
        self._git = git
        self._projects = projects
        self._state_dir = state_dir

    def prepare(self, checkout: Any) -> PreparedScratchCheckout:
        if not checkout.start_point:
            raise ValueError(
                f"group checkout {checkout.path} names no start point; "
                "refusing to fall back to the integration branch"
            )
        project = self._projects[checkout.project_key]
        try:
            return prepare_scratch_checkout(
                self._git,
                repo_path=project.repo_path,
                integration_branch=project.integration_branch,
                path=checkout.path,
                branch=checkout.branch,
                start_point=checkout.start_point,
                project_key=checkout.project_key,
            )
        except WorktreeBranchHeld as held:
            # Who holds the branch is read from the database, so the
            # clearing route is chosen in ``record`` on the loop thread.
            return PreparedScratchCheckout(
                path=checkout.path,
                branch=checkout.branch,
                head_sha=None,
                created_branch=False,
                reused=False,
                recovered=False,
                conflict=f"held branch: {held}",
                holder=held.holder,
            )

    def record(
        self, checkout: Any, prepared: PreparedScratchCheckout
    ) -> ScratchWorktree:
        if prepared.holder is not None:
            # Nothing exists at the path, so nothing is nominated; the
            # refusal names the route ``scratch-worktree add`` names for
            # the same holder.
            project = self._projects[checkout.project_key]
            kind = branch_holder_kind(
                self._database,
                project,
                prepared.holder,
                git=self._git,
                state_dir=self._state_dir,
                projects=self._projects,
            )
            raise ScratchWorktreeConflict(
                f"{prepared.conflict} "
                + holder_disposition_hint(
                    checkout.project_key,
                    prepared.holder,
                    repo_path=project.repo_path,
                    holder_kind=kind,
                )
            )
        return record_scratch_checkout(
            self._database,
            prepared,
            project_key=checkout.project_key,
            issue_id=checkout.issue_id,
            source=GROUP_CHECKOUT_SOURCE,
            # INFRA-585: the checkout is the correction's, shared by
            # every group packet of it, so the nomination names the
            # correction only; :func:`group_checkout_settled` reads the
            # packets planned in it from ``subagent_packets``.
            details={"correction_id": checkout.correction_id},
        )

    def materialized(self, checkout: Any) -> bool:
        """INFRA-585: whether the correction's shared checkout is already
        on disk under this tick's own nomination, so a further group of
        the same correction is planned in it without re-proving it. The
        re-proof would refuse it as a ``dirty checkout`` while a sibling
        group's child is mid-work there. The evidence is the one the
        planner's gate reads (the ``ci_failure_group`` nomination of this
        path) plus the directory itself: a checkout the cleanup sweep
        has since removed is created again. Loop thread only."""

        # An empty directory an interrupted ``git worktree add`` (or a
        # sweep removal) left at the nominated path is not a checkout:
        # fall through to ``prepare``, which recovers it.
        return (
            (checkout.path / ".git").exists()
            and scratch_checkout_nominated(
                self._database, checkout.path, source=GROUP_CHECKOUT_SOURCE
            )
        )


class GroupCheckoutProvisioner:
    """INFRA-585 correction 9c01fce3 packet 4: create a correction's
    shared group checkout lazily, at the first reservation of a group
    packet planned in it, instead of eagerly on the CI settlement tick.

    The planner names the checkout path and pre-mints its identity
    (:func:`~hermes_orchestrator.graph_lifecycle.premint_worktree_identity`)
    without creating anything. This is ``SubagentPackets.
    checkout_provisioner``: called with the packet before the
    reservation transaction, it answers ``False`` (reservation unchanged)
    for every packet that is not a ``rework:<id>:<key>`` group packet
    planned at exactly its correction's :meth:`~hermes_orchestrator.
    lead_outbox.LeadCorrectionOutbox.group_checkout` path -- the lane
    packet, a direct packet, a pre-INFRA-585 per-group checkout. For a
    group packet it reuses the checkout already on disk under this
    source's nomination, or runs :meth:`GroupCheckoutMaterializer.
    prepare` and ``record`` (:func:`ensure_scratch_worktree` semantics:
    reuse, recover an empty directory, or create at the same path, which
    also recreates one the cleanup sweep removed), and answers ``True``
    so the reservation proves the created checkout's identity equals the
    packet's. It raises ``PacketCheckoutUnprovisioned`` when the checkout
    is missing and cannot be created."""

    def __init__(
        self,
        database: Any,
        materializer: GroupCheckoutMaterializer,
        *,
        scratch_root: Callable[[str], Path],
    ) -> None:
        self._database = database
        self._materializer = materializer
        self._scratch_root = scratch_root

    def __call__(self, packet: Any) -> bool:
        # Deferred: ``lead_outbox`` imports this module, and
        # ``subagent_packets`` is composed by modules ``worktrees``
        # reaches.
        from hermes_orchestrator.lead_outbox import (
            UNRESOLVED_CORRECTION_STATES,
            GroupCheckoutRefused,
            LeadCorrectionOutbox,
            rework_correction_id,
            rework_packet_id,
        )
        from hermes_orchestrator.subagent_packets import (
            CHECKOUT_UNPROVISIONED,
            PacketCheckoutUnprovisioned,
        )

        packet_id = str(packet.packet_id)
        correction_id = rework_correction_id(packet_id)
        if correction_id is None or packet_id == rework_packet_id(correction_id):
            return False
        group_key = packet_id[len(rework_packet_id(correction_id)) + 1 :]
        worktree = str(packet.worktree)
        outbox = LeadCorrectionOutbox(
            database=self._database,
            events=EventStore(self._database),
            project_for_issue=lambda _issue: str(packet.project_key),
            scratch_root=self._scratch_root,
        )
        try:
            correction = outbox.get(correction_id)
        except KeyError:
            return False
        try:
            checkout = outbox.group_checkout(correction, group_key)
        except GroupCheckoutRefused as refused:
            if os.path.lexists(worktree):
                return False
            raise PacketCheckoutUnprovisioned(
                f"{CHECKOUT_UNPROVISIONED}: packet {packet_id!r} checkout "
                f"{worktree!r} is missing and "
                f"cannot be created: {refused.code}: {refused.detail}"
            ) from refused
        if checkout is None or os.path.realpath(checkout.path) != os.path.realpath(
            worktree
        ):
            return False
        if self._materializer.materialized(checkout):
            return True
        if correction.state not in UNRESOLVED_CORRECTION_STATES:
            raise PacketCheckoutUnprovisioned(
                f"{CHECKOUT_UNPROVISIONED}: packet {packet_id!r} checkout "
                f"{worktree!r} is missing and "
                f"correction {correction_id} is {correction.state}; no "
                "checkout is created for a settled correction"
            )
        try:
            prepared = self._materializer.prepare(checkout)
            self._materializer.record(checkout, prepared)
        except (GitError, OSError, ValueError) as error:
            raise PacketCheckoutUnprovisioned(
                f"{CHECKOUT_UNPROVISIONED}: packet {packet_id!r} checkout "
                f"{worktree!r} could not be "
                f"created: {error}"
            ) from error
        return True


def group_checkout_provisioner(
    settings: Any, database: Any, *, git: WorktreeGit | None = None
) -> GroupCheckoutProvisioner:
    """INFRA-585 correction 9c01fce3 packet 4: the production
    :class:`GroupCheckoutProvisioner` over ``settings``: each project's
    own ``scratch_worktree_root`` (the root ``build_merge_flow``'s
    planner names checkouts under), its project map and state dir."""

    return GroupCheckoutProvisioner(
        database,
        GroupCheckoutMaterializer(
            database,
            git if git is not None else WorktreeGit(),
            settings.projects,
            state_dir=settings.state_dir,
        ),
        scratch_root=lambda key: settings.projects[key].scratch_worktree_root,
    )


def group_checkout_settled(database: Any, path: str) -> str | None:
    """INFRA-384: why the CI failure group checkout at ``path`` holds no
    more work, or ``None``.

    Only a path a ``source="ci_failure_group"`` nomination names
    qualifies. It is settled once its correction is no longer unresolved
    (``correction_resolved``), or once every group packet it holds is
    terminal (``packet_accepted``/``packet_rejected``/``packet_failed``,
    the state of the last one). The packets it holds are those planned
    in it (their ``checkout_key`` is the path's realpath, the spelling
    the nomination and ``git worktree list`` carry) plus any packet a
    nomination names: INFRA-585 shares one checkout per correction
    across all its groups and nominates it once, naming the correction
    only, while a pre-INFRA-585 per-group checkout's nomination names
    its one packet, so both shapes are judged by the same rule. A
    nominated packet with no row yet is not terminal. The group fix
    lives on in the checkout's branch, which removal keeps, and in the
    lead's cherry-pick onto the issue branch. So neither the checkout's
    start head nor integration containment (a squash merge never
    contains it) is the evidence here."""

    from hermes_orchestrator.execution_occupancy import ACTIVE_CORRECTION_STATES

    rows = database.execute(
        "SELECT payload_json FROM events WHERE event_type = ? AND "
        "aggregate_type = ? AND aggregate_id = ? ORDER BY sequence DESC",
        (CLEANUP_CANDIDATE_EVENT, UNTRACKED_AGGREGATE_TYPE, path),
    ).fetchall()
    correction_ids: list[str] = []
    packet_ids: list[str] = []
    for row in rows:
        try:
            payload = json.loads(str(row["payload_json"]))
        except ValueError:
            continue
        if not isinstance(payload, dict):
            continue
        if payload.get("source") != GROUP_CHECKOUT_SOURCE:
            continue
        correction_ids.append(str(payload.get("correction_id") or ""))
        if payload.get("packet_id"):
            packet_ids.append(str(payload["packet_id"]))
    if not correction_ids:
        return None
    states: dict[str, str | None] = dict.fromkeys(packet_ids)
    for packet in database.execute(
        "SELECT packet_id, state FROM subagent_packets WHERE checkout_key = ? "
        "ORDER BY rowid",
        (path,),
    ).fetchall():
        states[str(packet["packet_id"])] = str(packet["state"])
    for packet_id in packet_ids:
        if states[packet_id] is None:
            packet = database.execute(
                "SELECT state FROM subagent_packets WHERE packet_id = ?",
                (packet_id,),
            ).fetchone()
            states[packet_id] = None if packet is None else str(packet["state"])
    if states and all(state in TERMINAL_PACKET_STATES for state in states.values()):
        return f"packet_{list(states.values())[-1]}"
    for correction_id in dict.fromkeys(correction_ids):
        correction = database.execute(
            "SELECT state FROM lead_corrections WHERE correction_id = ?",
            (correction_id,),
        ).fetchone()
        if (
            correction is not None
            and str(correction["state"]) not in ACTIVE_CORRECTION_STATES
        ):
            return "correction_resolved"
    return None
