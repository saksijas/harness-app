"""Restart a genuinely stalled classic lead through its own exact
stored resume command -- never a bare respawn.

INFRA-261 (operator-corrected contract; supersedes a rejected packet
that carried an atomic seat-swap protocol, a capability framework, and
policy ceremony -- none of that is here). One supported operation,
:class:`RestartStalledLead`, runs an ordered sequence of preconditions
before touching anything:

1. The cell names an active lead binding (``bindings.active_lead``).
2. That lead has no managed child still active AND no other restart is
   already in flight for it -- proven and claimed atomically, in one
   transaction, by ``lead_children.LeadChildTracker
   .acquire_restart_claim`` (child-first; INFRA-261 packet 1, Sol
   corrections 520a8ff2 and b0e470e9). A concurrent managed-child start
   (``LeadChildTracker.child_started``) that races this claim always
   loses to whichever side commits first: it either sees the active
   child and refuses ``children_active``, or the claim was already
   inserted and it refuses the child start instead -- never both
   admitted. A second concurrent restart attempt for the SAME session
   refuses ``restart_in_progress`` before any I/O. The claim is a
   RENEWABLE OWNER LEASE, not a fixed-duration hold: a background
   heartbeat renews it every ``renewal_interval_seconds`` for as long
   as this attempt holds it (across evidence collection, the resume
   read, the respawn, and the entire reconnect wait), and a dead
   owner's abandoned lease is recovered -- never merely aged out -- by
   the next acquisition once its own ``expires_at`` has passed. A
   lease lost before the respawn is ever issued refuses
   ``claim_lost``; lost after, it is instead journaled in an
   unverified outcome (the respawn already happened and cannot be
   undone). The claim is released, with an outcome, on every exit path
   after it is acquired.
3. The existing corroborated stall detector
   (``stalls.StallDetector.evaluate``) proves the exact lead is
   genuinely stalled -- elapsed time alone is never enough.
4. The surface's OWN already-stored resume metadata (``cmux surface
   resume get --json``, read by ``read_surface_resume``/a
   caller-supplied ``resume_reader``) names an explicit, valid
   ``claude --resume <this session>`` command. There is no
   reconstruction fallback: no command-building helper from
   ``cmux_surfaces`` (or anywhere else) is ever called from this
   module, so a missing or invalid stored command refuses before
   anything is terminated.
5. ``cmux.CmuxControlPort.respawn_surface`` is invoked with that exact
   stored command -- the only respawn this module ever calls; the bare
   pane-respawn subcommand with no explicit command never runs here.
6. Reconnection is proven ONLY by a fresh ACTIVE ``channel_registrations``
   row CAUSALLY correlated to the RESTARTED BINDING'S OWN post-respawn
   incarnation -- same ``cell_id``, same ``session_id``, same
   ``generation``, a ``registration_id`` absent from the pre-respawn
   snapshot, a non-null ``peer_pid`` AND a non-null ``seat_pid`` (the
   registering sidecar's own OS process and its recorded DIRECT PARENT
   -- the role-owning claude root; either NULL never verifies -- fail
   closed), whose ``seat_pid`` equals the pid of the live claude root
   THIS operation itself observes immediately AFTER the respawn, and
   differs from the pid of whatever root it observed immediately
   BEFORE the respawn (the incumbent, when known) -- observed within a
   bounded wait (INFRA-261 packet 2, Sol correction 96edd345,
   superseding a pid-novelty-against-history rule that migration
   0072's own NULL-filled historical rows made trivially satisfiable
   immediately after a schema upgrade: a delayed incumbent whose
   pre-upgrade row never carried a pid at all would reconnect with its
   unchanged pid now first recorded, which is trivially "absent" from
   an empty historical set). Timestamps are diagnostic only: there is
   no "connected after the respawn returned" requirement, so a
   legitimate replacement that registers WHILE the respawn command is
   still in flight still verifies. A live ``claude`` process naming the
   session (``process_identity.live_claude_root``) is the very signal
   verification now correlates against -- genuine ambiguity (two
   unrelated live roots) is never treated as a match either way.

The very first precondition that fails raises :class:`RestartRefused`
after journaling exactly one ``lead_restart.refused`` event; the cmux
port is never called on a refusal. A refusal before the claim is
acquired (``no_active_lead``, ``children_active``,
``restart_in_progress``) journals only that one event. A refusal after
the claim is acquired (``not_stalled``, ``resume_command_*``,
``claim_lost``) also journals the claim's own
``lead_restart.claim_acquired`` and ``lead_restart.claim_released``
events, bracketing the refusal.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import shlex
import subprocess
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, NoReturn

from hermes_orchestrator.cmux import (
    _RESPAWN_COMMAND,
    CmuxControlPort,
    CmuxSurfaceRef,
    apply_seat_credential,
    managed_claude_argv,
    managed_resume_env_prefix,
    resume_command_after_managed_env_prefix,
)
from hermes_orchestrator.cmux_surfaces import CmuxBinding, CmuxSurfaceBindings
from hermes_orchestrator.codex_seat import seat_exec_session
from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventInput, EventStore
from hermes_orchestrator.hook_adoption import HookAdoptionState, observe_hook_adoption
from hermes_orchestrator.lead_children import (
    ChildFirstRefused,
    LeadChildTracker,
    RestartClaimHeld,
)
from hermes_orchestrator.process_identity import ClaudeRootAmbiguous, live_claude_root
from hermes_orchestrator.profiles import ProfileRegistry
from hermes_orchestrator.stalls import StallDetector, StallEvidence
from hermes_orchestrator.system_winddown import execution_allowed, system_hold

#: The closed set of reasons :class:`RestartRefused` can carry -- one
#: exact refused precondition, never a free-text classification.
#:
#: ``claim_lost`` (INFRA-261 packet 1, Sol correction b0e470e9): the
#: renewable owner lease was lost -- a heartbeat renewal returned
#: ``False`` -- before ``respawn_surface`` was ever awaited. A loss
#: AFTER respawn is never a refusal (the surface was already
#: terminated and relaunched); it is instead journaled in the
#: unverified outcome, since raising here would discard a respawn that
#: already happened.
REFUSAL_REASONS = (
    "no_active_lead",
    "children_active",
    "restart_in_progress",
    "not_stalled",
    "resume_command_unreadable",
    "resume_command_missing",
    "resume_command_invalid",
    "claim_lost",
    # Reviewer correction (5c86b7d6 packet 3): a ``managed_launch_
    # evidence`` builder is configured but the managed environment
    # cannot be proven for this exact respawn -- no profile binding to
    # resolve settings.json from, or the configured cmux CLI is not a
    # safe absolute path a prefix can be built from. Refused BEFORE
    # the respawn is ever issued: sending the old plain command while
    # claiming the managed env would be exactly the reviewer's
    # reproduction.
    "managed_env_unavailable",
    # Reviewer correction (packet 4): the ``adopt-hooks`` transition
    # (``hook_relaunch.AdoptHooks``) shares this exact class,
    # configured with ``require_stalled=False`` -- the corroborated-
    # stall check is INVERTED for it (adopt-hooks is for a HEALTHY
    # Seat only; a genuinely stalled one must go through
    # restart-stalled-lead instead), so it can refuse this reason
    # where ``RestartStalledLead`` itself would refuse ``not_stalled``.
    "seat_is_stalled",
    # INFRA-330: the durable system operating state is not "on" --
    # winding down, off, blocked, or resuming -- at the last check
    # immediately before the respawn. Never a free-text classification;
    # ``detail`` carries ``system_winddown.system_hold``'s exact reason.
    "system_held",
    # INFRA-475 (correction c230cc9a, packet 1): a caller that planned
    # against one exact incumbent root (``expected_incumbent``) found a
    # different root, several, or none at the last pre-respawn look.
    # The surface may now hold something else; nothing is respawned.
    "seat_moved",
    # INFRA-587: the cell has an account grant, but the stored resume
    # command cannot be put behind its seat-credential wrapper (it is
    # behind a different cell's wrapper, the grant could not be read,
    # or the wrapped command no longer validates). Nothing is respawned:
    # a granted seat never silently relaunches on its stored login.
    "grant_pending_relaunch",
)

EvidenceSource = Callable[[CmuxBinding], StallEvidence]
ResumeReader = Callable[[CmuxSurfaceRef], str | None]
RootProbe = Callable[[str], object | None]
Sleeper = Callable[[float], Awaitable[None]]
NowFn = Callable[[], datetime]
#: INFRA-291 (slice D): the read-back this operation takes AFTER a
#: causally-verified respawn -- a proven reconnection only proves the
#: SAME process came back, never that it loaded the merged
#: settings.json. ``None`` (the default everywhere this operation is
#: constructed without it) skips the read-back entirely, leaving the
#: pre-slice-D ``verified``/``unverified`` outcomes exactly as they
#: were.
HookAdoptionProbe = Callable[[str, str], HookAdoptionState]


@dataclass(frozen=True, slots=True)
class ManagedLaunchEvidence:
    """Launch-time evidence captured ONCE, before a respawn is ever
    issued, and threaded UNCHANGED into both the respawn itself and
    the post-verification recorder (reviewer correction, 5c86b7d6
    packet 3).

    ``settings_sha256``/``env`` are exactly what
    :func:`production_managed_launch_evidence` read/built at that one
    moment -- never re-read or regenerated afterward, even if the
    respawn's reconnect wait takes a while and something rewrites
    settings.json in the meantime. ``command`` is the EXACT resume
    command this evidence produced and that was actually handed to
    ``respawn_surface`` -- so the durable ``managed_launches`` row this
    evidence becomes can never claim an env flag that was not also
    literally present in the command actually sent.
    """

    settings_sha256: str | None
    env: Mapping[str, str]
    command: str
    launch_cwd: str | None = None


#: Reviewer correction (5c86b7d6 packet 3): resolves the settings hash
#: and managed env THIS exact (cell, session, generation) would launch
#: with, right now -- called BEFORE the respawn is ever issued, so its
#: result can be frozen into one :class:`ManagedLaunchEvidence` (with
#: the exact command then built from it) rather than each being
#: independently reconstructed at different times. ``None`` means the
#: evidence could not be resolved (e.g. no binding row names a
#: profile) -- the caller fails closed rather than respawning with an
#: unproven environment.
ManagedLaunchEvidenceBuilder = Callable[
    [str, str, int], "tuple[str | None, Mapping[str, str]] | None"
]
#: Reviewer correction (packet 4, extended by 5c86b7d6 packet 3): called
#: ``(cell_id, session_id, generation, seat_pid, evidence)`` right
#: after a causally-verified respawn -- the durable ``managed_launches``
#: write for THIS actual launched incarnation, so a later
#: ``observe_hook_adoption`` read-back has real causal evidence rather
#: than ``LAUNCH_NOT_RECORDED``. ``evidence`` is the SAME
#: :class:`ManagedLaunchEvidence` captured before the respawn --this
#: recorder never re-reads or regenerates anything, it only durably
#: writes what it is given. ``None`` (the default) records nothing --
#: pre-packet-4 callers are unaffected; ``evidence`` being ``None``
#: (no evidence builder configured) also records nothing.
ManagedLaunchRecorder = Callable[
    [str, str, int, "int | None", "ManagedLaunchEvidence | None"], None
]


def _root_pid(root: object) -> int | None:
    """The candidate's OS pid, or ``None`` for BOTH "no root" (``None``)
    and genuine ambiguity (``True``, the sentinel :func:`default_root_probe`
    returns) -- neither is ever a single, live, positively-identified
    claude root a registration's ``seat_pid`` could be correlated
    against (INFRA-261 packet 2, Sol correction 96edd345). A production
    ``RootProbe`` returns a :class:`process_identity.ProcessCandidate`
    (which carries a real ``pid``), ``None``, or ``True`` -- ``getattr``
    already returns ``None`` for the ``True`` case since ``bool`` has no
    ``pid`` attribute, but the ``is True`` check is kept explicit so the
    exclusion reads directly from this function rather than relying on
    that incidental fact.
    """

    if root is None or root is True:
        return None
    return getattr(root, "pid", None)


class RestartRefused(RuntimeError):
    """One ordered precondition failed; nothing was terminated.

    ``reason`` is one of :data:`REFUSAL_REASONS`. Raised only after the
    single ``lead_restart.refused`` event for this attempt is durably
    journaled -- the caller never needs to journal the refusal itself.
    """

    def __init__(self, reason: str, detail: str) -> None:
        self.reason = reason
        self.detail = detail
        super().__init__(f"restart-stalled-lead refused ({reason}): {detail}")


@dataclass(frozen=True, slots=True)
class RestartReport:
    """The durable outcome of one ``restart-stalled-lead`` attempt that
    passed every precondition and reached a respawn.

    ``verified_registration_id`` (INFRA-261 packet 2, Sol correction
    520a8ff2) is the exact ``channel_registrations.registration_id``
    that proved reconnection -- ``None`` when unverified. It defaults
    to ``None`` and is placed last so existing positional/keyword
    construction of this dataclass (e.g. in CLI tests) that predates
    this field keeps working unchanged.

    ``verified_peer_pid`` (INFRA-261 packet 2, Sol correction
    b0e470e9) is that same verifying row's ``peer_pid`` -- the OS pid
    of the sidecar process THIS restart's own respawn launched. ``None``
    when unverified. Also defaulted and placed last for the identical
    backward-compatibility reason.

    ``verified_seat_pid`` (INFRA-261 packet 2, Sol correction 96edd345)
    is that same verifying row's ``seat_pid`` -- the pid of the live
    claude root this operation observed immediately AFTER the respawn,
    which the verifying registration's own recorded parent pid was
    proven to equal. This is the POSITIVE causal evidence that replaced
    the peer-pid-novelty-against-history rule (which migration 0072's
    own NULL-filled historical rows made trivially satisfiable right
    after a schema upgrade). ``None`` when unverified. Defaulted and
    placed LAST so existing positional/keyword construction of this
    dataclass that predates this field keeps working unchanged.

    ``hooks_adopted``/``hook_adoption_reason``/``hook_adoption_diagnostics``
    (INFRA-291, slice D) are the READ-BACK taken right after a causally
    verified reconnection, through an injected ``hook_adoption_probe``
    -- ``verified=True`` proves only that the SAME process came back;
    it never proves that process is running the merged managed
    settings.json. ``hooks_adopted`` stays ``None`` when no probe was
    configured (the pre-slice-D default): this restart is unchanged
    from before and makes no claim about hook adoption either way.
    When a probe IS configured and reconnection verified but
    ``hooks_adopted`` comes back ``False``, ``verified`` itself still
    reports ``True`` (the reconnection proof stands -- it is a
    DIFFERENT, orthogonal fact than hook adoption) and the run is
    journaled under the distinct ``lead_restart.verified_hooks_not_adopted``
    event rather than ``lead_restart.verified``, so a caller can never
    mistake "the Seat came back" for "the Seat is running the hooks we
    just merged." All three default to a not-checked value and are
    placed last for the same backward-compatibility reason as the
    fields above.
    """

    cell_id: str
    session_id: str
    generation: int
    diagnosis_reason: str
    command_sha256: str
    respawned_at: str
    verified: bool
    verified_at: str | None
    process_seen: bool
    verified_registration_id: str | None = None
    verified_peer_pid: int | None = None
    verified_seat_pid: int | None = None
    hooks_adopted: bool | None = None
    hook_adoption_reason: str | None = None
    hook_adoption_diagnostics: tuple[str, ...] = ()


def default_root_probe(session_id: str) -> object | None:
    """The production ``root_probe``: ``process_identity.live_claude_root``.

    Genuine ambiguity (two UNRELATED live ``claude`` roots naming the
    same session) is treated exactly the way every other caller in
    this codebase treats it -- "cannot tell, assume alive" (see
    ``process_identity``'s own module docstring) -- rather than
    crashing this operation on an edge case neither the stall
    detector's corroboration nor the reconnect-verification loop can
    usefully act on any differently from "alive". The sentinel
    ``True`` this returns on ambiguity NEVER verifies a reconnection
    (INFRA-261 packet 2, Sol correction 96edd345): it carries no
    ``pid`` a registration's ``seat_pid`` could ever be positively
    correlated against, so it is treated identically to "no root at
    all" by the verification loop below -- "alive, but which one" is
    never good enough to attribute a launch to.
    """

    try:
        return live_claude_root(session_id)
    except ClaudeRootAmbiguous:
        return True


def production_evidence_source(
    database: Database,
    *,
    root_probe: RootProbe,
    inactivity_seconds: int = 900,
    now: NowFn | None = None,
) -> EvidenceSource:
    """The production ``evidence_source``: reuses
    ``stalls.StallDetector``'s existing corroboration contract with
    only the passive signals this operation can cheaply observe.

    ``process_alive`` comes from ``root_probe`` finding a live
    ``claude`` root for the binding's session. ``output_activity`` is
    True only when ``channel_registrations``/``channel_events`` show
    SOME activity for the session inside ``inactivity_seconds`` (a
    connect, a close, or a channel event created/updated recently all
    count) -- False when there is no such activity at all, or the
    newest of it is already outside the window. ``resource_activity``
    is hardcoded True: no cheap resource signal is wired for this
    operation. By ``StallDetector.evaluate``'s own corroboration rule
    (inactivity alone is never enough; it needs either a dead process
    or neither output nor resource activity), that hardcoded True
    means a live process can only be diagnosed genuinely stalled here
    through ``process_alive=False`` -- conservative by construction,
    which is exactly what "prove the exact lead is already classified
    genuinely stalled" requires.
    """

    clock = now or (lambda: datetime.now(UTC))

    def _newest_activity(session_id: str) -> datetime | None:
        stamps: list[str] = []
        registration_row = database.execute(
            "SELECT MAX(connected_at) AS newest FROM channel_registrations "
            "WHERE session_id = ?",
            (session_id,),
        ).fetchone()
        if registration_row is not None and registration_row["newest"]:
            stamps.append(str(registration_row["newest"]))
        event_row = database.execute(
            "SELECT MAX(updated_at) AS newest FROM channel_events "
            "WHERE session_id = ?",
            (session_id,),
        ).fetchone()
        if event_row is not None and event_row["newest"]:
            stamps.append(str(event_row["newest"]))
        if not stamps:
            return None
        return max(datetime.fromisoformat(stamp) for stamp in stamps)

    def _evidence(binding: CmuxBinding) -> StallEvidence:
        session_id = binding.session_id
        if not session_id:
            raise ValueError("an active lead binding must carry a session_id")
        moment = clock()
        newest = _newest_activity(session_id)
        baseline = newest if newest is not None else datetime.fromisoformat(
            binding.created_at
        )
        elapsed = max(int((moment - baseline).total_seconds()), 0)
        return StallEvidence(
            no_material_change_seconds=elapsed,
            process_alive=root_probe(session_id) is not None,
            output_activity=newest is not None and elapsed < inactivity_seconds,
            resource_activity=True,
        )

    return _evidence


def production_hook_adoption_probe(
    database: Database, profile_registry: ProfileRegistry
) -> HookAdoptionProbe:
    """The production ``hook_adoption_probe``: wraps
    ``hook_adoption.observe_hook_adoption`` against the live database
    and the deployed :class:`ProfileRegistry`, so
    :class:`RestartStalledLead` can read back, right after a
    causally-verified respawn, whether the reconnected Seat is
    actually running the managed hook registration -- reconnection
    proof alone never answers that question."""

    def _probe(project_key: str, session_id: str) -> HookAdoptionState:
        return observe_hook_adoption(
            database,
            project_key=project_key,
            session_id=session_id,
            profile_registry_or_settings_path=profile_registry,
        )

    return _probe


def _managed_launch_binding(
    database: Database,
    profile_registry: ProfileRegistry,
    *,
    cell_id: str,
    session_id: str,
    generation: int,
) -> tuple[Path, str | None] | None:
    """The profile config directory and the lane role of this exact
    (cell, session, generation)'s lead binding, or ``None`` when no
    binding row names a profile -- shared by both the evidence builder
    and (indirectly, through it) the recorder, so the two can never
    resolve a different profile or lane for the same launch."""

    row = database.execute(
        "SELECT profile_alias, lane_role FROM cmux_surface_bindings "
        "WHERE role = 'lead' AND cell_id = ? AND session_id = ? "
        "AND generation = ? ORDER BY rowid DESC LIMIT 1",
        (cell_id, session_id, generation),
    ).fetchone()
    if row is None or row["profile_alias"] is None:
        return None
    return profile_registry.get(str(row["profile_alias"])).config_dir, row["lane_role"]


def production_managed_launch_evidence(
    database: Database,
    profile_registry: ProfileRegistry,
    *,
    cmux_cli: str | None,
    auto_compact_window: int | None = None,
) -> ManagedLaunchEvidenceBuilder:
    """The production ``managed_launch_evidence`` builder (reviewer
    correction 5c86b7d6 packet 3): reads the profile's settings.json
    bytes and builds its managed launch env EXACTLY ONCE, at the
    moment this is called -- BEFORE the respawn it is evidence for --
    resolving the seat's profile config directory the same way
    ``production_hook_adoption_probe`` resolves its settings path.

    ``cmux_cli`` is the caller's own configured ``settings.cmux.cli[0]``
    -- an absolute path, always available whenever ``restart-stalled-
    lead``/``adopt-hooks`` can run at all (both refuse before this
    point when ``settings.cmux`` is not configured) -- so the managed
    env prefix this evidence supports building is never left to an
    inherited-environment PATH fallback the way an ordinary hook
    invocation's own ``${CMUX_CLAUDE_HOOK_CMUX_BIN:-cmux}`` shell
    expansion is.

    ``auto_compact_window`` is the caller's own configured
    ``settings.policy.lead_context_ceiling_tokens`` (INFRA-436),
    threaded for exactly the reason ``lane_role`` is: the respawn
    REPLACES the stored command's managed env prefix with the one built
    here (``RestartStalledLead``), so a ceiling this builder does not
    rebuild is stripped off the seat by its own restart -- and
    ``restart-stalled-lead`` fires on a STALLED, i.e. context-heavy,
    lead, which is exactly where the ceiling has to hold. It is
    re-derived from the CURRENT policy rather than read back off the
    stored command, so the supported clearing command (policy ``0``)
    takes effect on this path and on ``restore-channel``, which
    respawns through this same builder. ``None`` -- no caller named a
    ceiling -- keeps the pre-INFRA-436 behaviour exactly.
    """

    from hermes_orchestrator.cmux_surfaces import _managed_launch_env
    from hermes_orchestrator.managed_launches import settings_sha256

    def _evidence(
        cell_id: str, session_id: str, generation: int
    ) -> tuple[str | None, Mapping[str, str]] | None:
        binding = _managed_launch_binding(
            database,
            profile_registry,
            cell_id=cell_id,
            session_id=session_id,
            generation=generation,
        )
        if binding is None:
            return None
        config_dir, lane_role = binding
        digest = settings_sha256(config_dir / "settings.json")
        # INFRA-398: the binding row's own durable lane, as
        # ``adopt_prior_seat`` records it -- a respawned review seat
        # keeps ``HARNESS_LANE_ROLE`` and so keeps its review gate.
        env = _managed_launch_env(
            config_dir,
            cmux_cli=cmux_cli,
            environ=dict(os.environ),
            lane_role=lane_role,
            # INFRA-436: the CURRENT policy ceiling, for the same
            # reason -- the prefix built here REPLACES the stored one,
            # so omitting this would strip the ceiling off every
            # restarted seat.
            auto_compact_window=auto_compact_window,
        )
        return digest, env

    return _evidence


def production_managed_launch_recorder(database: Database) -> ManagedLaunchRecorder:
    """The production ``managed_launch_recorder``: durably records the
    ``managed_launches`` row for a causally-verified respawn
    (``RestartStalledLead``'s own success path, or ``AdoptHooks``'s),
    from the EXACT ``evidence`` its caller captured before the respawn
    -- never re-reading settings.json or rebuilding the env itself
    (reviewer correction 5c86b7d6 packet 3).

    Best-effort by construction (the caller wraps this in
    ``suppress(Exception)``): a durable, already-causally-verified
    respawn must never be undone by a failure to record its OWN launch
    metadata. Records nothing when ``evidence`` is ``None`` (no
    evidence builder was configured, or it could not resolve one) --
    there is nothing causally proven to record.
    """

    from hermes_orchestrator.managed_launches import record_managed_launch

    def _record(
        cell_id: str,
        session_id: str,
        generation: int,
        seat_pid: int | None,
        evidence: ManagedLaunchEvidence | None,
    ) -> None:
        if evidence is None:
            return
        launch_cwd = None
        launch_pid = None
        launch_create_time = None
        if evidence.launch_cwd is not None:
            root = default_root_probe(session_id)
            observed_cwd = getattr(root, "cwd", None)
            observed_birth = getattr(root, "create_time", None)
            if (
                seat_pid is not None
                and _root_pid(root) == seat_pid
                and observed_cwd is not None
                and observed_birth is not None
                and os.path.realpath(observed_cwd) == evidence.launch_cwd
                and os.path.realpath(evidence.launch_cwd) == evidence.launch_cwd
            ):
                launch_cwd = evidence.launch_cwd
                launch_pid = seat_pid
                launch_create_time = float(observed_birth)
        record_managed_launch(
            database,
            cell_id=cell_id,
            session_id=session_id,
            generation=generation,
            settings_sha256=evidence.settings_sha256,
            env=evidence.env,
            command=evidence.command,
            seat_pid=seat_pid,
            launch_cwd=launch_cwd,
            launch_pid=launch_pid,
            launch_create_time=launch_create_time,
        )

    return _record


class SurfaceResumeUnreadable(RuntimeError):
    """``read_surface_resume``/a CLI resume reader could not obtain or
    parse cmux's stored resume metadata for one surface."""


CliRunner = Callable[[list[str]], "subprocess.CompletedProcess[str]"]


def _default_cli_runner(
    timeout_seconds: float, env: Mapping[str, str] | None
) -> CliRunner:
    def _run(argv: list[str]) -> subprocess.CompletedProcess[str]:
        merged_env = None if env is None else {**os.environ, **env}
        return subprocess.run(
            argv,
            capture_output=True,
            text=True,
            timeout=timeout_seconds,
            env=merged_env,
            check=False,
        )

    return _run


def _command_from_resume_payload(payload: object) -> str | None:
    """Extract the single restart command line from one ``cmux surface
    resume get --json`` payload, parsed defensively: the stored
    binding may carry the command either as a shell-style string
    (``set --shell "..."``) or as an argv vector (``set -- argv...``),
    and may nest it under a wrapping key. Missing/null/empty in every
    shape means "nothing is stored" (``None``, never an error) --
    :func:`~hermes_orchestrator.lead_restart.RestartStalledLead` turns
    that into ``resume_command_missing``.
    """

    if payload is None:
        return None
    if isinstance(payload, str):
        text = payload.strip()
        return text or None
    if not isinstance(payload, dict):
        raise SurfaceResumeUnreadable(
            "cmux surface resume get returned an unexpected JSON shape: "
            f"{type(payload).__name__}"
        )
    candidate: dict[str, Any] = payload
    for nested_key in ("resume", "binding", "resume_binding"):
        nested = candidate.get(nested_key)
        if isinstance(nested, dict):
            candidate = nested
            break
    for key in ("shell", "command", "cmd"):
        value = candidate.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    for key in ("argv", "args"):
        value = candidate.get(key)
        if isinstance(value, list) and value:
            return shlex.join(str(token) for token in value)
    return None


def build_cli_resume_reader(
    cli_argv: Sequence[str],
    *,
    timeout_seconds: float = 20.0,
    base_env: Mapping[str, str] | None = None,
    runner: CliRunner | None = None,
) -> ResumeReader:
    """A production ``resume_reader`` over the live cmux CLI's already
    -stored resume metadata.

    Speaks exactly ``cmux surface resume get --json --workspace <ws>
    --surface <surf>`` -- the ONLY subcommand this reader (or any
    caller of it) may use; ``set``/``clear`` are never invoked from
    here, and ``show`` (an operator-inspection superset) is not used
    either. The stored JSON shape is not pinned to one field name
    (learned from ``cmux surface resume get --help``, which documents
    ``set``'s two input forms -- a single ``--shell`` command or a
    ``-- <argv...>`` vector -- but not ``get``'s exact output keys;
    this reader never called ``get``/``show`` against a live
    workspace), so the payload is parsed defensively by
    :func:`_command_from_resume_payload`. A CLI failure, a timeout, or
    unparsable JSON raises :class:`SurfaceResumeUnreadable`; the
    caller turns that into ``resume_command_unreadable``.
    """

    run = runner or _default_cli_runner(timeout_seconds, base_env)

    def _read(ref: CmuxSurfaceRef) -> str | None:
        argv = [
            *cli_argv,
            "surface",
            "resume",
            "get",
            "--json",
            "--workspace",
            ref.workspace_uuid,
            "--surface",
            ref.surface_uuid,
        ]
        try:
            result = run(argv)
        except (OSError, subprocess.TimeoutExpired) as error:
            raise SurfaceResumeUnreadable(
                f"cmux surface resume get failed to run: {error}"
            ) from error
        if result.returncode != 0:
            raise SurfaceResumeUnreadable(
                f"cmux surface resume get exited {result.returncode}: "
                f"{(result.stderr or '').strip()[:300]}"
            )
        text = (result.stdout or "").strip()
        if not text:
            return None
        try:
            payload = json.loads(text)
        except json.JSONDecodeError as error:
            raise SurfaceResumeUnreadable(
                f"cmux surface resume get returned invalid JSON: {error}"
            ) from error
        return _command_from_resume_payload(payload)

    return _read


def _is_claude_launch_token(token: str) -> bool:
    """The launch token grammar: the bare ``claude`` the managed launch
    composes, or (INFRA-299) an ABSOLUTE ``.../claude`` path --
    ``restore-channel`` normalizes the respawn argv's first token to the
    anchored absolute executable only after proving, through the
    code-owned managed search path, that the bare token resolves to
    exactly that executable. This is grammar, never trust: a relative
    path or any other basename still refuses."""

    if token == "claude":
        return True
    path = Path(token)
    return path.is_absolute() and path.name == "claude"


def _validate_resume_command(command: str, session_id: str) -> bool:
    """One bounded printable line, an OPTIONAL leading managed-env
    prefix, then a ``claude`` launch (bare, or the anchored absolute
    executable -- see :func:`_is_claude_launch_token`) naming exactly
    this session's ``--resume`` pair.

    Reuses -- imports, never reimplements -- ``cmux.CmuxControlPort
    .respawn_surface``'s own ``_RESPAWN_COMMAND`` bound, so this check
    and the port's own validation can never drift apart. Checked BEFORE
    any termination, never left to fail inside the port.

    Reviewer correction (5c86b7d6 packet 3): the resume-command grammar
    now ALSO accepts an optional leading
    ``env CMUX_CLAUDE_HOOKS_DISABLED=1 CMUX_CLAUDE_HOOK_CMUX_BIN=<path>``
    prefix -- exactly ``cmux.resume_command_after_managed_env_prefix``'s
    own grammar, imported rather than reimplemented so the two can
    never drift apart. Anything else with a leading ``env`` token
    (missing/extra/reordered variables, an unsafe bin path) refuses;
    a command with no ``env`` prefix at all validates exactly as
    before this correction.
    """

    if _RESPAWN_COMMAND.fullmatch(command) is None:
        return False
    try:
        tokens = shlex.split(command)
    except ValueError:
        return False
    remainder = resume_command_after_managed_env_prefix(tokens)
    if remainder is None:
        return False
    # Codex seats: the stored command is the Harness launcher running
    # ``codex-seat-exec`` for exactly this seat, which resolves the
    # native Codex session to resume at exec time.
    if seat_exec_session(remainder) is not None:
        return seat_exec_session(remainder) == session_id
    remainder = managed_claude_argv(remainder)
    if not remainder or not _is_claude_launch_token(remainder[0]):
        return False
    return any(
        remainder[index] == "--resume" and remainder[index + 1] == session_id
        for index in range(len(remainder) - 1)
    )


class RestartStalledLead:
    """Restart one proven-stalled classic lead through its exact
    stored resume command; see the module docstring for the ordered
    precondition sequence."""

    def __init__(
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
        port: CmuxControlPort,
        *,
        detector: StallDetector = StallDetector(),  # noqa: B008 -- contract-fixed signature; StallDetector is stateless
        evidence_source: EvidenceSource,
        children: LeadChildTracker,
        resume_reader: ResumeReader,
        root_probe: RootProbe,
        now: NowFn,
        sleep: Sleeper,
        lease_seconds: float = 60.0,
        renewal_interval_seconds: float = 15.0,
        hook_adoption_probe: HookAdoptionProbe | None = None,
        require_stalled: bool | None = True,
        managed_launch_recorder: ManagedLaunchRecorder | None = None,
        managed_launch_evidence: ManagedLaunchEvidenceBuilder | None = None,
        clock: Callable[[], float] | None = None,
        resume_prepare: Callable[[CmuxSurfaceRef], Awaitable[None]] | None = None,
        before_respawn: Callable[[CmuxSurfaceRef], None] | None = None,
        respawn_prepare: Callable[[CmuxSurfaceRef], Awaitable[None]] | None = None,
        planned_launch_cwd: Callable[[], str | None] | None = None,
        expected_incumbent: Callable[[], int | None] | None = None,
        seat_credential_prefix: Callable[[str], tuple[str, ...] | None] | None = None,
    ) -> None:
        # INFRA-300 (Sol correction ff1fe964, packet 1): the reconnect
        # wait is ONE elapsed deadline on this monotonic clock, taken
        # right after the respawn -- not a count of sleeps. Anything
        # that blocks this loop's thread between polls (a composed
        # trust gate's bounded final read) consumes that same budget
        # instead of being followed by the remaining count of polls.
        # The ``wait_seconds`` poll count still bounds the loop, so a
        # constant test clock reproduces the sleep-counted behavior.
        self._clock = clock if clock is not None else time.monotonic
        # INFRA-261 packet 1 (Sol correction b0e470e9): the restart
        # claim is a renewable owner lease held across this whole
        # operation -- ``lease_seconds`` is passed to every
        # acquire/renew call, and a background heartbeat renews it
        # every ``renewal_interval_seconds`` for as long as the claim
        # is held (see ``run``). The renewal cadence must stay well
        # inside the lease, or an ordinary scheduling delay between
        # renewals could let the lease lapse on its own.
        if not renewal_interval_seconds < lease_seconds:
            raise ValueError(
                "renewal_interval_seconds "
                f"({renewal_interval_seconds!r}) must be strictly less "
                f"than lease_seconds ({lease_seconds!r})"
            )
        self._database = database
        self._bindings = bindings
        self._port = port
        self._detector = detector
        self._evidence_source = evidence_source
        self._children = children
        self._resume_reader = resume_reader
        self._resume_prepare = resume_prepare
        self._respawn_prepare = respawn_prepare
        self._before_respawn = before_respawn
        self._planned_launch_cwd = planned_launch_cwd
        self._expected_incumbent = expected_incumbent
        self._root_probe = root_probe
        self._now = now
        self._sleep = sleep
        self._lease_seconds = lease_seconds
        self._renewal_interval_seconds = renewal_interval_seconds
        self._hook_adoption_probe = hook_adoption_probe
        # Reviewer correction (packet 4): ``require_stalled=False`` is
        # the ``AdoptHooks`` configuration -- the corroborated-stall
        # check below is INVERTED (refuses a Seat the detector DOES
        # corroborate stalled, since that must go through
        # ``restart-stalled-lead`` instead) rather than removed; a
        # genuinely stalled Seat can never reach ``adopt-hooks``'s
        # respawn either way, so ``not_stalled`` is never "weakened".
        self._require_stalled = require_stalled
        self._managed_launch_recorder = managed_launch_recorder
        # Reviewer correction (5c86b7d6 packet 3): resolved BEFORE the
        # respawn (see ``run``) into one frozen ``ManagedLaunchEvidence``
        # -- never re-resolved afterward.
        self._managed_launch_evidence = managed_launch_evidence
        # INFRA-587: a granted cell's respawn goes through its
        # seat-credential wrapper (``account_credentials.
        # seat_credential_prefix_for``); ``None`` leaves ``stored`` as read.
        self._seat_credential_prefix = seat_credential_prefix
        self._events = EventStore(database)

    def _with_seat_credential(self, cell_id: str, session_id: str, stored: str) -> str:
        """``stored`` behind the cell's seat-credential wrapper when the
        cell has an account grant (INFRA-587); unchanged otherwise."""

        if self._seat_credential_prefix is None:
            return stored
        try:
            wrapper = self._seat_credential_prefix(cell_id)
        except Exception as error:  # fail closed, typed
            self._refuse(
                cell_id,
                session_id=session_id,
                reason="grant_pending_relaunch",
                detail=f"the cell's account grant could not be read ({error})"[:300],
            )
        if not wrapper:
            return stored
        tokens = shlex.split(stored)
        remainder = resume_command_after_managed_env_prefix(tokens)
        assert remainder is not None  # ``stored`` already validated
        env_part = tokens[: len(tokens) - len(remainder)]
        wrapped = apply_seat_credential(remainder, wrapper)
        candidate = None if wrapped is None else shlex.join([*env_part, *wrapped])
        if candidate is None or not _validate_resume_command(candidate, session_id):
            self._refuse(
                cell_id,
                session_id=session_id,
                reason="grant_pending_relaunch",
                detail=(
                    "the cell has an account grant but its stored resume "
                    "command cannot be put behind the seat-credential "
                    "wrapper; relaunch it with rotate-lead"
                ),
            )
        return candidate

    async def _renew_claim_periodically(
        self,
        session_id: str,
        claim_token: str,
        cell_id: str,
        claim_state: dict[str, bool],
    ) -> None:
        """Heartbeat the restart claim's owner lease for as long as
        this attempt holds it -- the identical idiom
        ``lead_rotation.LeadRotation._renew_periodically`` uses for its
        own long-running claim, reusing the SAME injected ``sleep``
        seam the reconnect-wait loop below uses, so a test can drive
        both with one fake clock.

        Cancelled (from ``run``'s ``finally``, before the claim is
        released) once this attempt is done with it. A renewal that
        returns ``False`` means the claim was lost -- recovered by a
        competing acquisition because this owner failed to renew in
        time, or explicitly stolen/released by another tracker -- and
        this loop stops immediately; there is nothing left to renew.
        ``claim_state["lost"]`` is set so ``run`` can react (refuse
        before respawn, or note it in an already-in-flight attempt's
        unverified outcome).
        """

        while True:
            await self._sleep(self._renewal_interval_seconds)
            if not self._renew_claim(session_id, claim_token, cell_id, claim_state):
                return

    def _renew_claim(
        self,
        session_id: str,
        claim_token: str,
        cell_id: str,
        claim_state: dict[str, bool],
    ) -> bool:
        """One CAS renewal attempt against the claim's owner lease --
        shared by the periodic heartbeat tick above and the explicit
        safety renewal taken immediately before the destructive
        respawn call in :meth:`run`. Journals exactly one
        ``lead_restart.claim_renewed`` event on success; on loss, sets
        ``claim_state["lost"]`` (idempotent if called again after)."""

        renewed = self._children.renew_restart_claim(
            session_id, claim_token, lease_seconds=self._lease_seconds
        )
        if renewed:
            self._journal(
                "lead_restart.claim_renewed",
                cell_id=cell_id,
                payload={
                    "cell_id": cell_id,
                    "session_id": session_id,
                    "claim_token": claim_token,
                },
            )
        else:
            claim_state["lost"] = True
        return renewed

    def _journal(
        self, event_type: str, *, cell_id: str, payload: dict[str, Any]
    ) -> None:
        with self._database.transaction() as connection:
            self._events.append(
                connection,
                EventInput(
                    event_type=event_type,
                    aggregate_type="project_cell",
                    aggregate_id=cell_id,
                    payload=payload,
                ),
            )

    def _refuse(
        self,
        cell_id: str,
        *,
        session_id: str | None,
        reason: str,
        detail: str,
    ) -> NoReturn:
        self._journal(
            "lead_restart.refused",
            cell_id=cell_id,
            payload={"reason": reason, "detail": detail, "session_id": session_id},
        )
        raise RestartRefused(reason, detail)

    async def run(self, cell_id: str, *, wait_seconds: int = 60) -> RestartReport:
        binding = self._bindings.active_lead(cell_id)
        if binding is None or not binding.session_id:
            self._refuse(
                cell_id,
                session_id=None,
                reason="no_active_lead",
                detail=f"no active lead binding with a session for cell {cell_id!r}",
            )
        session_id = binding.session_id
        assert session_id is not None  # narrowed by the refusal above

        # INFRA-261 packet 1 (Sol correction 520a8ff2): the no-active-
        # children proof and the per-session restart claim are acquired
        # atomically, in one transaction, replacing the old bare
        # ``require_no_active_children`` read that left a window for a
        # child to start (and commit) between that read and the
        # destructive respawn below. Nothing is claimed on either
        # refusal, so neither needs a release. The claim is acquired as
        # a renewable owner lease (Sol correction b0e470e9) using this
        # attempt's own configured ``lease_seconds``.
        try:
            claim_token = self._children.acquire_restart_claim(
                session_id, cell_id=cell_id, lease_seconds=self._lease_seconds
            )
        except ChildFirstRefused as error:
            self._refuse(
                cell_id,
                session_id=session_id,
                reason="children_active",
                detail=str(error),
            )
        except RestartClaimHeld as error:
            self._refuse(
                cell_id,
                session_id=session_id,
                reason="restart_in_progress",
                detail=str(error),
            )

        self._journal(
            "lead_restart.claim_acquired",
            cell_id=cell_id,
            payload={
                "cell_id": cell_id,
                "session_id": session_id,
                "claim_token": claim_token,
            },
        )

        # INFRA-261 packet 1 (Sol correction b0e470e9): a background
        # heartbeat renews the claim's owner lease every
        # ``renewal_interval_seconds`` for as long as this attempt
        # holds it -- across evidence collection, the resume read, the
        # respawn itself, and the entire reconnect wait. Cancelled in
        # the ``finally`` below BEFORE the claim is released.
        # ``claim_state["lost"]`` is the single shared flag both this
        # heartbeat and the explicit pre-respawn renewal (below) set on
        # a lost lease.
        claim_state: dict[str, bool] = {"lost": False}
        heartbeat_task = asyncio.create_task(
            self._renew_claim_periodically(
                session_id, claim_token, cell_id, claim_state
            )
        )

        # Every exit path from here on releases the claim exactly once
        # -- a later refusal, an exception from ``respawn_surface`` (or
        # anything else unforeseen), or the normal verified/unverified
        # completion. ``outcome`` starts as the exception default and
        # is only ever narrowed to something more specific below.
        outcome = "failed"
        try:
            if self._require_stalled is None:
                # INFRA-475: ``restore-channel`` relaunches a seat that
                # lost its channel whether or not it also looks stalled
                # (a channel-less seat usually does), so the stall
                # detector is not consulted at all.
                diagnosis_reason = "not_evaluated"
            elif self._require_stalled:
                evidence = self._evidence_source(binding)
                diagnosis = self._detector.evaluate(evidence)
                if diagnosis is None:
                    self._refuse(
                        cell_id,
                        session_id=session_id,
                        reason="not_stalled",
                        detail=(
                            "the stall detector found no corroborated stall "
                            "for this lead"
                        ),
                    )
                diagnosis_reason = diagnosis.reason
            else:
                # AdoptHooks configuration: the INVERSE precondition --
                # a genuinely, corroborated-stalled Seat must go
                # through restart-stalled-lead, never adopt-hooks.
                diagnosis = self._detector.evaluate(self._evidence_source(binding))
                if diagnosis is not None:
                    self._refuse(
                        cell_id,
                        session_id=session_id,
                        reason="seat_is_stalled",
                        detail=(
                            "the stall detector corroborated a stall for "
                            f"this lead ({diagnosis.reason}); use "
                            "restart-stalled-lead instead of adopt-hooks"
                        ),
                    )
                diagnosis_reason = "healthy"

            if self._resume_prepare is not None:
                try:
                    await self._resume_prepare(binding.ref)
                except Exception as error:
                    self._refuse(
                        cell_id, session_id=session_id,
                        reason="resume_command_unreadable", detail=str(error),
                    )
                # The external read yielded control. Re-prove this exact
                # lease before the synchronous composer can mutate config,
                # capabilities, anchors, or workspace authority.
                if not self._renew_claim(session_id, claim_token, cell_id, claim_state):
                    self._refuse(
                        cell_id, session_id=session_id, reason="claim_lost",
                        detail="the restart claim was lost during resume preparation",
                    )
            try:
                stored = self._resume_reader(binding.ref)
            except Exception as error:
                self._refuse(
                    cell_id,
                    session_id=session_id,
                    reason="resume_command_unreadable",
                    detail=str(error),
                )
            if not stored:
                self._refuse(
                    cell_id,
                    session_id=session_id,
                    reason="resume_command_missing",
                    detail="cmux has no stored resume command for this surface",
                )
            if not _validate_resume_command(stored, session_id):
                self._refuse(
                    cell_id,
                    session_id=session_id,
                    reason="resume_command_invalid",
                    detail=(
                        f"stored resume command failed validation: {stored!r}"
                    )[:300],
                )
            stored = self._with_seat_credential(cell_id, session_id, stored)

            # INFRA-261 packet 2 (Sol correction 96edd345): the
            # pre-respawn snapshot of THIS exact incarnation (cell_id,
            # session_id, generation) is taken before the respawn is
            # even awaited -- every ``registration_id`` already
            # present (an incumbent, or one that races the in-flight
            # respawn command). There is no longer a pre-respawn
            # ``peer_pid`` snapshot: pid-novelty-against-history is
            # gone (migration 0072's own NULL-filled historical rows
            # made it trivially satisfiable right after a schema
            # upgrade). Verification below correlates POSITIVELY
            # against the live claude root this operation itself
            # observes, never against history and never on a
            # timestamp.
            pre_respawn_rows = self._database.execute(
                "SELECT registration_id FROM channel_registrations "
                "WHERE cell_id = ? AND session_id = ? AND generation = ?",
                (binding.cell_id, session_id, binding.generation),
            ).fetchall()
            pre_respawn_ids = {
                str(row["registration_id"]) for row in pre_respawn_rows
            }

            # INFRA-261 packet 1 (Sol correction b0e470e9): one last
            # explicit renewal immediately before the destructive,
            # irreversible respawn call -- refuses ``claim_lost``
            # rather than issuing a respawn this attempt may no longer
            # hold exclusive rights to. This is deterministic (no
            # background-heartbeat timing dependency): a claim already
            # stolen or released out from under this attempt (by a
            # competing recovery, or an operator) is caught here every
            # time, not merely when the heartbeat happens to have run.
            if not self._renew_claim(session_id, claim_token, cell_id, claim_state):
                self._refuse(
                    cell_id,
                    session_id=session_id,
                    reason="claim_lost",
                    detail=(
                        "the restart claim was lost before the respawn "
                        "could be issued"
                    ),
                )

            # INFRA-261 packet 2 (Sol correction 96edd345): the
            # INCUMBENT's live claude root, observed one last time
            # immediately BEFORE the destructive respawn -- the
            # negative half of the positive-correlation proof below. A
            # registration whose ``seat_pid`` matches THIS pid can
            # only be the incumbent reconnecting on its own, never the
            # replacement the respawn is about to launch, so it must
            # never verify even if it is otherwise a perfectly new row.
            incumbent_pid = _root_pid(self._root_probe(session_id))
            # Sol correction fe950d6b (Important): when the incumbent's
            # identity is UNPROVABLE at that one pre-respawn observation
            # (no root, or a genuinely ambiguous one), nothing observed
            # after the respawn can be told apart from a delayed
            # incumbent -- a post-respawn root/seat_pid match proves
            # only "some process for this session", never "the process
            # THIS respawn launched". The whole run therefore stays
            # unverified (fail closed); the respawn itself still
            # proceeds because every precondition above held.
            incumbent_unprovable = incumbent_pid is None
            if self._expected_incumbent is not None:
                # INFRA-475 (correction c230cc9a, packet 1): a caller
                # that planned against one exact root never respawns
                # over an unprovable or different one -- the surface
                # may now hold the operator's own process.
                expected = self._expected_incumbent()
                if incumbent_pid is None or incumbent_pid != expected:
                    self._refuse(
                        cell_id,
                        session_id=session_id,
                        reason="seat_moved",
                        detail=(
                            f"session {session_id!r} was planned as pid "
                            f"{expected}, but its live root is now "
                            + (
                                "unprovable (gone, or more than one)"
                                if incumbent_pid is None
                                else f"pid {incumbent_pid}"
                            )
                        ),
                    )

            # Reviewer correction (5c86b7d6 packet 3): the managed
            # environment is resolved EXACTLY ONCE here, immediately
            # before the destructive respawn -- never re-read or
            # regenerated afterward -- and, when it resolves, is always
            # applied to the ACTUAL command sent: an old plain stored
            # command is upgraded by prepending the managed prefix
            # built from THIS evidence (stripping any stale prefix of
            # its own first), so the respawned process and the launch
            # record this attempt later writes can never disagree
            # about what environment was actually carried. No
            # ``managed_launch_evidence`` builder configured (pre-
            # correction callers) leaves ``stored`` exactly as read,
            # unchanged.
            command_to_send = stored
            launch_evidence: ManagedLaunchEvidence | None = None
            if self._managed_launch_evidence is not None:
                resolved = self._managed_launch_evidence(
                    binding.cell_id, session_id, binding.generation
                )
                if resolved is None:
                    self._refuse(
                        cell_id,
                        session_id=session_id,
                        reason="managed_env_unavailable",
                        detail=(
                            "managed launch evidence (settings hash / "
                            "env) could not be resolved for this seat"
                        ),
                    )
                settings_hash, env = resolved
                prefix = managed_resume_env_prefix(env)
                if prefix is None:
                    self._refuse(
                        cell_id,
                        session_id=session_id,
                        reason="managed_env_unavailable",
                        detail=(
                            "a safe managed env prefix could not be "
                            "built from the configured cmux CLI -- "
                            "refusing to respawn without proof the "
                            "managed environment would be applied"
                        ),
                    )
                tokens = shlex.split(stored)
                remainder = resume_command_after_managed_env_prefix(tokens)
                # ``stored`` already passed ``_validate_resume_command``
                # above, so ``remainder`` is never ``None`` here.
                assert remainder is not None
                command_to_send = (
                    f"{prefix} {shlex.join(remainder)}" if remainder else prefix
                )
                launch_evidence = ManagedLaunchEvidence(
                    settings_sha256=settings_hash,
                    env=dict(env),
                    command=command_to_send,
                    launch_cwd=(
                        self._planned_launch_cwd()
                        if self._planned_launch_cwd is not None
                        else None
                    ),
                )

            if self._respawn_prepare is not None:
                # A fresh surface-ownership read may outlast this lease.
                # Re-establish exact claim ownership after the await,
                # before the final synchronous proof or any respawn.
                await self._respawn_prepare(binding.ref)
                if not self._renew_claim(session_id, claim_token, cell_id, claim_state):
                    self._refuse(
                        cell_id,
                        session_id=session_id,
                        reason="claim_lost",
                        detail="restart claim lost during final surface attribution",
                    )
            if self._before_respawn is not None:
                self._before_respawn(binding.ref)
                if not self._renew_claim(session_id, claim_token, cell_id, claim_state):
                    self._refuse(
                        cell_id,
                        session_id=session_id,
                        reason="claim_lost",
                        detail="restart claim lost before final respawn",
                    )
            # INFRA-330: refuse the destructive, irreversible respawn --
            # never merely diagnosis or evidence collection -- while the
            # system is durably wound down/off/blocked/resuming. Checked
            # as late as possible, alongside the claim's own last
            # renewal immediately above, so the widest window is
            # covered; ``AdoptHooks`` inherits this refusal verbatim
            # since it shares this exact respawn call. Zero-write for
            # the launch side: nothing has been seated, bound, or
            # launched yet.
            if not execution_allowed(self._database):
                self._refuse(
                    cell_id,
                    session_id=session_id,
                    reason="system_held",
                    detail=system_hold(self._database) or "",
                )

            await self._port.respawn_surface(binding.ref, command_to_send)

            # ``respawned_at``/``respawn_completed_at`` is stamped AFTER
            # the respawn command returns, purely as diagnostic
            # evidence -- verification itself never depends on it
            # (Sol correction b0e470e9 removed the timestamp gate
            # entirely; see the causal seat-pid correlation below).
            respawn_completed_at = self._now()
            respawned_at_iso = respawn_completed_at.isoformat()
            command_sha256 = hashlib.sha256(
                command_to_send.encode("utf-8")
            ).hexdigest()
            self._journal(
                "lead_restart.respawned",
                cell_id=cell_id,
                payload={
                    "cell_id": cell_id,
                    "session_id": session_id,
                    "generation": binding.generation,
                    "command_sha256": command_sha256,
                },
            )

            verified = False
            verified_at: str | None = None
            verified_registration_id: str | None = None
            verified_peer_pid: int | None = None
            verified_seat_pid: int | None = None
            replacement_pid: int | None = None
            # INFRA-291 (slice D): only ever populated below, and only
            # when reconnection itself verifies -- there is nothing to
            # read hook adoption back FOR when the reconnection proof
            # itself never landed.
            hook_adoption_state: HookAdoptionState | None = None
            reconnect_deadline = self._clock() + max(int(wait_seconds), 0)
            for _ in range(max(int(wait_seconds), 0)):
                # Sol correction f31336c4: the deadline is checked BEFORE
                # each interval's sleep, never after it -- a registration
                # that arrived during the interval (the window's last one
                # included) is always inspected below before the loop
                # can end, so a one-second window still verifies and a
                # longer one never loses its final interval.
                if self._clock() >= reconnect_deadline:
                    break
                await self._sleep(1.0)
                if incumbent_unprovable:
                    # Sol correction fe950d6b: no positive correlation
                    # is possible without a proven incumbent identity;
                    # keep waiting only so the bounded reconnect window
                    # and its diagnostics behave as before.
                    continue
                # INFRA-261 packet 2 (Sol correction 96edd345): the
                # REPLACEMENT's live claude root, observed fresh on
                # every poll -- a missing root, or a genuinely
                # ambiguous one (``_root_pid`` returns ``None`` for
                # both), means there is nothing to positively
                # correlate against yet, so this iteration cannot
                # verify anything no matter what rows exist.
                replacement_pid = _root_pid(self._root_probe(session_id))
                if replacement_pid is None:
                    continue
                if incumbent_pid is not None and replacement_pid == incumbent_pid:
                    # The "replacement" root is the SAME process this
                    # operation observed before the respawn -- the
                    # respawn has not genuinely produced a new root
                    # yet (or the probe is still seeing the incumbent
                    # some other way); nothing here can be the
                    # respawn's own launch.
                    continue
                # A row verifies iff it is active, an exact
                # cell/session/generation match, its registration_id
                # is absent from the pre-respawn snapshot, it carries
                # BOTH a peer_pid and a seat_pid (either NULL never
                # verifies -- fail closed), and that seat_pid equals
                # the live replacement root's own pid -- the positive
                # launch correlation that replaces pid-novelty-
                # against-history.
                rows = self._database.execute(
                    "SELECT registration_id, peer_pid, seat_pid "
                    "FROM channel_registrations "
                    "WHERE session_id = ? AND cell_id = ? AND generation = ? "
                    "AND state = 'active' AND peer_pid IS NOT NULL "
                    "AND seat_pid IS NOT NULL "
                    "ORDER BY connected_at ASC",
                    (session_id, binding.cell_id, binding.generation),
                ).fetchall()
                match = next(
                    (
                        row
                        for row in rows
                        if str(row["registration_id"]) not in pre_respawn_ids
                        and int(row["seat_pid"]) == replacement_pid
                    ),
                    None,
                )
                if match is not None:
                    verified = True
                    verified_at = self._now().isoformat()
                    verified_registration_id = str(match["registration_id"])
                    verified_peer_pid = int(match["peer_pid"])
                    verified_seat_pid = int(match["seat_pid"])
                    break

            process_seen = self._root_probe(session_id) is not None
            if claim_state["lost"]:
                # INFRA-261 packet 1 (Sol correction b0e470e9): the
                # claim was lost AFTER the respawn already happened --
                # too late to refuse, since terminating/relaunching the
                # surface cannot be undone. Report unverified (this
                # attempt is no longer provably exclusive, so any
                # apparent match cannot be trusted as causally this
                # attempt's own) and note the loss durably.
                verified = False
                verified_at = None
                verified_registration_id = None
                verified_peer_pid = None
                verified_seat_pid = None
                outcome = "unverified"
                self._journal(
                    "lead_restart.unverified",
                    cell_id=cell_id,
                    payload={
                        "cell_id": cell_id,
                        "session_id": session_id,
                        "generation": binding.generation,
                        "process_seen": process_seen,
                        "claim_lost": True,
                    },
                )
            elif verified:
                # Reviewer correction (packet 4): record the durable
                # ``managed_launches`` row for THIS causally-verified
                # incarnation BEFORE reading adoption back -- so the
                # read-back below has real causal evidence to compare
                # against instead of ``LAUNCH_NOT_RECORDED``. Best-
                # effort: an already-verified respawn must never be
                # undone by a failure to record its own launch
                # metadata.
                if self._managed_launch_recorder is not None:
                    with suppress(Exception):
                        self._managed_launch_recorder(
                            binding.cell_id,
                            session_id,
                            binding.generation,
                            verified_seat_pid,
                            launch_evidence,
                        )
                # INFRA-291 (slice D): reconnection is causally proven
                # at this point -- the SAME (or a correctly-launched
                # replacement) process is back. That proves nothing
                # about which hooks it is running, so when a probe is
                # configured, read that back for real before this
                # attempt is allowed to claim the plain ``verified``
                # outcome.
                if self._hook_adoption_probe is not None and binding.project_key:
                    hook_adoption_state = self._hook_adoption_probe(
                        binding.project_key, session_id
                    )
                if (
                    hook_adoption_state is not None
                    and not hook_adoption_state.adopted
                ):
                    outcome = "verified_hooks_not_adopted"
                    self._journal(
                        "lead_restart.verified_hooks_not_adopted",
                        cell_id=cell_id,
                        payload={
                            "cell_id": cell_id,
                            "session_id": session_id,
                            "generation": binding.generation,
                            "verified_at": verified_at,
                            "registration_id": verified_registration_id,
                            "peer_pid": verified_peer_pid,
                            "seat_pid": verified_seat_pid,
                            "hook_adoption_reason": hook_adoption_state.reason,
                            "hook_adoption_diagnostics": list(
                                hook_adoption_state.settings_diagnostics
                            ),
                        },
                    )
                else:
                    outcome = "verified"
                    self._journal(
                        "lead_restart.verified",
                        cell_id=cell_id,
                        payload={
                            "cell_id": cell_id,
                            "session_id": session_id,
                            "generation": binding.generation,
                            "verified_at": verified_at,
                            "registration_id": verified_registration_id,
                            "peer_pid": verified_peer_pid,
                            "seat_pid": verified_seat_pid,
                            "replacement_pid": replacement_pid,
                            "incumbent_pid": incumbent_pid,
                        },
                    )
            else:
                outcome = "unverified"
                # Diagnostic count (Sol correction 96edd345): how many
                # otherwise-new active registrations for this exact
                # incarnation failed to correlate -- a NULL peer_pid, a
                # NULL seat_pid, an ambiguous or missing post-respawn
                # root, or a seat_pid that only ever matched the
                # incumbent's own root -- so an operator reading the
                # journal can tell "nothing showed up" apart from
                # "something showed up but could not be attributed to
                # this restart". Since the poll loop above never found
                # a positive match, every otherwise-new active row for
                # this incarnation is, by definition, one of those
                # uncorrelated cases.
                current_rows = self._database.execute(
                    "SELECT registration_id FROM channel_registrations "
                    "WHERE session_id = ? AND cell_id = ? AND generation = ? "
                    "AND state = 'active'",
                    (session_id, binding.cell_id, binding.generation),
                ).fetchall()
                uncorrelated_registrations = sum(
                    1
                    for row in current_rows
                    if str(row["registration_id"]) not in pre_respawn_ids
                )
                self._journal(
                    "lead_restart.unverified",
                    cell_id=cell_id,
                    payload={
                        "cell_id": cell_id,
                        "session_id": session_id,
                        "generation": binding.generation,
                        "process_seen": process_seen,
                        "uncorrelated_registrations": uncorrelated_registrations,
                        "incumbent_identity_unprovable": incumbent_unprovable,
                    },
                )

            result = RestartReport(
                cell_id=cell_id,
                session_id=session_id,
                generation=binding.generation,
                diagnosis_reason=diagnosis_reason,
                command_sha256=command_sha256,
                respawned_at=respawned_at_iso,
                verified=verified,
                verified_at=verified_at,
                verified_registration_id=verified_registration_id,
                process_seen=process_seen,
                verified_peer_pid=verified_peer_pid,
                verified_seat_pid=verified_seat_pid,
                hooks_adopted=(
                    hook_adoption_state.adopted
                    if hook_adoption_state is not None
                    else None
                ),
                hook_adoption_reason=(
                    hook_adoption_state.reason
                    if hook_adoption_state is not None
                    else None
                ),
                hook_adoption_diagnostics=(
                    hook_adoption_state.settings_diagnostics
                    if hook_adoption_state is not None
                    else ()
                ),
            )
        except RestartRefused as error:
            outcome = f"refused:{error.reason}"
            raise
        finally:
            heartbeat_task.cancel()
            with suppress(asyncio.CancelledError):
                await heartbeat_task
            self._children.release_restart_claim(
                session_id, claim_token, outcome=outcome
            )
            self._journal(
                "lead_restart.claim_released",
                cell_id=cell_id,
                payload={
                    "cell_id": cell_id,
                    "session_id": session_id,
                    "claim_token": claim_token,
                    "outcome": outcome,
                },
            )

        return result
