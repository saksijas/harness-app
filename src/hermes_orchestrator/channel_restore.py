"""``restore-channel``: ONE command that gives a managed seat its
harness-control channel back (INFRA-297, simplified by INFRA-475).

A seat can come back without its channel after a host reboot, a cmux
crash, or a hand ``claude --resume``. In each case it runs a plain
resume with no ``--mcp-config``, so Claude Code hosts no sidecar. Claude
Code only hosts an MCP sidecar from its own launch configuration, so the
one recovery is to relaunch the SAME session in the surface it is
running in, with the canonical channel-bearing command Harness composes
from durable state (``managed_launches``). Nothing cmux stores for the
surface is read.

Preconditions: the session has an active lead binding, the session is
alive, and it has no active children. Nothing else is required. Each
remaining refusal names the one command that clears it
(:attr:`RestoreChannelRefused.clear`):

* ``no_active_lead`` -- no active lead binding for the cell or session;
* ``seat_not_alive`` / ``seat_ambiguous`` -- no live ``claude`` root
  names the session, or two unrelated ones do;
* ``seat_outside_cmux`` -- the session runs outside every cmux surface;
* ``seat_nested`` -- the only live root runs under another ``claude``
  (a child or tool call, never a seat);
* ``surface_held`` -- the session was found in a surface another active
  binding (the Coordinator, another lead, a Builder seat) holds;
* ``no_managed_launch_command`` / ``managed_launch_command_invalid`` --
  Harness never recorded a relaunchable launch for this session, or the
  recorded one targets another state dir or profile, or its cwd is gone;
* ``executable_missing`` -- the launch's ``claude`` does not resolve;
* ``runtime_entry_unusable`` / ``regeneration_failed`` -- the ACTIVE
  runtime's sidecar entry cannot be anchored or configured;
* ``sidecar_drifted`` -- the ACTIVE runtime's sidecar no longer matches
  the seal ``runtime-activate`` recorded for its generation (INFRA-496);
* ``binding_changed`` -- the binding moved while this ran;
* ``rehome_root_unproven`` -- rehome-lead only;
* the restart machinery's own ``children_active``,
  ``restart_in_progress``, ``claim_lost``, ``managed_env_unavailable``,
  and ``system_held``.

An already-active registration is not a refusal. The command reports
:class:`ChannelAlreadyActive` and changes nothing.

**Relink, no respawn (INFRA-577).** When the session has NO active lead
binding but its newest one is ``stale`` or ``lost`` (a restart lost the
seat while it kept running) -- a Builder or a Reviewer seat alike --
:meth:`RestoreChannel.relink` re-proves that exact seat and re-activates
its own binding at the surface it runs in now
(:meth:`CmuxSurfaceBindings.relink_live_seat`). Nothing is relaunched:
the seat's sidecar carries its generation in a fixed environment
variable and registers again by itself once the binding is active. The
proof is exact identity -- classic evidence for this binding and
session, and a prior registration at this binding's generation whose
``seat_pid`` is the single live root -- and ``seat_unconfirmed`` refuses
anything less, with nothing written but the refusal's own journal
event. A replay while the re-registration is still pending waits for it
instead of respawning; a replay after it landed is
:class:`ChannelAlreadyActive`.

How it runs:

1. **Find the seat by session.** Resolve the live ``claude`` root for
   the session, then find the cmux surface that owns that pid by
   searching cmux's process accounting, starting at the bound workspace.
   cmux re-mints workspace and surface UUIDs when it restores, so the
   stored UUIDs are only a starting point. When the session is found in
   another surface, the binding follows it
   (:meth:`CmuxSurfaceBindings.follow_live_surface`).
2. **Compose the command.** Take the session's newest durable managed
   launch. Normalize its executable and channel entry, and point its
   ``--mcp-config`` at the canonical config path.
3. **Relaunch.** :class:`lead_restart.RestartStalledLead` does this under
   its atomic no-active-children claim, with the stall detector off.
   Under that claim, :meth:`RestoreChannel._regenerate_and_compose`
   first re-checks that the binding did not move. It then re-captures
   the cell's trust anchor if the anchor does not describe exactly this
   launch. The anchor is advisory (recorded, never a refusal):
   ``restore-channel`` is the operator's trust decision for the ACTIVE
   runtime's own sidecar -- provided that sidecar still matches the
   content seal ``runtime-activate`` recorded for the active generation
   (INFRA-496; a generation activated before the seal existed keeps the
   path-only check). Finally it regenerates the config, proves the
   config field by field, and proves the INFRA-394 pair: the regenerated
   config's sole ``mcpServers`` key must be the name the command loads.
4. **Verify.** The restart's causal reconnect proof requires a NEW
   registration whose ``seat_pid`` is the relaunched root. The
   code-owned trust gate confirms the development-channel dialog for the
   relaunched process, and exactly one direct-child sidecar must be the
   verifying peer (``sidecar_unique``).

The sidecar registration checks in the hub (capability, direct-parent
seat ownership, entry) are the security boundary. This module does not
touch them.
"""

from __future__ import annotations

import asyncio
import dataclasses
import hashlib
import json
import os
import shlex
import shutil
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

import psutil
import yaml

from hermes_orchestrator.channel_hub import (
    ChannelCapabilities,
    ChannelLauncher,
    channel_registration_status,
    hub_socket_path,
)
from hermes_orchestrator.channel_names import (
    control_env_matches,
    is_channel_entry,
    sole_control_server,
)
from hermes_orchestrator.channel_trust import (
    APPROVED_PROMPT_PATTERN,
    ChannelTrustAnchor,
    ChannelTrustAnchors,
    TrustVerdict,
    _dist_tree_sha256,
    _read_manifest,
    _require_no_symlinks,
    argv_template_match,
    same_channel_entry,
)
from hermes_orchestrator.cmux import (
    CmuxControlPort,
    CmuxError,
    CmuxSurfaceRef,
    RespawnCommandRefused,
    managed_claude_argv,
    managed_route_prefix_length,
    parse_seat_credential_prefix,
    resume_command_after_managed_env_prefix,
)
from hermes_orchestrator.cmux_surfaces import (
    CHANNEL_ENTRY,
    RELINKED_EVENT,
    ChannelTrustConfirmer,
    CmuxBinding,
    CmuxBindingConflict,
    CmuxSurfaceBindings,
    CmuxSurfaceHeld,
    TrustWatchExpired,
    TrustWatchRefused,
    _managed_hooks_disabled,
    compose_managed_resume_command,
    locate_seat_surface,
    registration_proves_seat,
    unattributed_live_bindings,
)
from hermes_orchestrator.command_names import CLI_LAUNCHER
from hermes_orchestrator.command_names import argv as command_argv
from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventInput, EventStore
from hermes_orchestrator.lead_rehome import canonical_launch_cwd, custody_snapshot
from hermes_orchestrator.lead_restart import (
    EvidenceSource,
    ManagedLaunchEvidenceBuilder,
    ManagedLaunchRecorder,
    RestartRefused,
    RestartReport,
    RestartStalledLead,
    RootProbe,
)
from hermes_orchestrator.process_identity import (
    MANAGED_SEARCH_PATH,
    ProcessCandidate,
    claude_tokens_same_executable,
    default_processes,
    guarded_kill,
    names_seat_session,
    scan_claude_roots,
    surface_owned_pids,
    surface_owns_process,
)
from hermes_orchestrator.seat_remedies import start_lane_command


def _shown_command(process: ProcessCandidate) -> str:
    """The command line up to the session selector; a prompt after it is
    never shown."""

    argv = tuple(process.argv)
    shown = argv[:3]
    for index, token in enumerate(argv[:-1]):
        if token in {"--resume", "--session-id"}:
            shown = argv[: index + 2]
            break
    return shlex.join(shown) + (" ..." if len(shown) < len(argv) else "")


def _process_label(process: ProcessCandidate) -> str:
    """One process named so an operator cannot mistake it for another
    (critique M2): pid, start time, cwd, and the command line up to the
    session selector. The rest of the argv (a prompt) is never shown."""

    command = _shown_command(process)
    started = (
        "an unreadable start time"
        if process.create_time is None
        else datetime.fromtimestamp(process.create_time, tz=UTC).isoformat(
            timespec="seconds"
        )
    )
    cwd = "" if not process.cwd else f", cwd {process.cwd}"
    return f"pid {process.pid} (started {started}{cwd}, `{command}`)"


def _kill_after_check(process: ProcessCandidate) -> str:
    if process.create_time is not None:
        # INFRA-465's shared wording: pid, start time and command, and
        # the kill only while ``ps`` still shows them.
        return guarded_kill(
            [(int(process.pid), float(process.create_time), _shown_command(process))]
        )
    return (
        f"only if `ps -o lstart=,command= -p {process.pid}` still shows that "
        f"start time and command: `kill {process.pid}`"
    )


#: Every reason :class:`RestoreChannelRefused` can carry. The first
#: block is this module's own; the rest are ``lead_restart``'s, raised
#: through the shared restart claim and respawn.
OWN_REFUSAL_REASONS = (
    "no_active_lead",
    "seat_unconfirmed",
    "seat_not_alive",
    "seat_ambiguous",
    "seat_outside_cmux",
    "cmux_unavailable",
    "seat_nested",
    "surface_held",
    "no_managed_launch_command",
    "managed_launch_command_invalid",
    "executable_missing",
    "runtime_entry_unusable",
    "sidecar_drifted",
    "regeneration_failed",
    "binding_changed",
    "rehome_root_unproven",
)
RESTORE_CHANNEL_REFUSAL_REASONS = (
    *OWN_REFUSAL_REASONS,
    "children_active",
    "restart_in_progress",
    "claim_lost",
    "managed_env_unavailable",
    "system_held",
    "resume_command_unreadable",
    "resume_command_missing",
    "resume_command_invalid",
    "seat_moved",
    # INFRA-587: shared with ``lead_restart.REFUSAL_REASONS``.
    "grant_pending_relaunch",
)

_CLI = CLI_LAUNCHER


class RestoreChannelRefused(RuntimeError):
    """One precondition failed and nothing was relaunched. ``clear`` is
    the one command that clears it."""

    def __init__(self, reason: str, detail: str, clear: str | None = None) -> None:
        self.reason = reason
        self.detail = detail
        self.clear = clear
        message = f"restore-channel refused ({reason}): {detail}"
        if clear:
            message += f"; clear with: {clear}"
        super().__init__(message)


def restore_channel_command(project_key: str, session_id: str) -> list[str]:
    """The argv of the CLI subcommand this transition names as its own
    ``next_command`` (mirrors ``adopt_hooks_command``)."""

    return command_argv(
        "restore-channel", "--project", project_key, "--session", session_id
    )


@dataclass(frozen=True, slots=True)
class RestoreChannelReport:
    """The restart's own report plus this transition's proofs."""

    restart: RestartReport
    #: Exactly one direct child of the verified seat pid carries the
    #: canonical entry and it is the verifying registration's peer.
    #: ``None`` when the restart itself did not verify.
    sidecar_unique: bool | None
    #: INFRA-300: the code-owned trust gate's verdict for the relaunched
    #: seat's development-channel confirmation dialog -- ``None`` when
    #: the dialog never appeared within the gate's window.
    trust_confirmed: bool | None
    trust_receipt_operation_id: str | None
    trust_first_failure: str | None
    #: INFRA-300 lifecycle: how the watcher ended (one of
    #: :data:`TRUST_WATCH_OUTCOMES`) and, for ``failed``, the exception
    #: that ended it -- an explicit diagnostic, never a silent ``None``.
    trust_watch_outcome: str
    trust_confirm_error: str | None
    canonical_entry_path: str
    config_path: str
    surface_generation: int
    worker_generation: int | None
    resume_command: str
    #: The surface the seat was relaunched in (INFRA-475: found by
    #: session, so it can differ from what the binding stored before).
    workspace_uuid: str
    surface_uuid: str

    def as_payload(self) -> dict[str, object]:
        payload: dict[str, object] = dataclasses.asdict(self.restart)
        payload.update(
            sidecar_unique=self.sidecar_unique,
            trust_confirmed=self.trust_confirmed,
            trust_receipt_operation_id=self.trust_receipt_operation_id,
            trust_first_failure=self.trust_first_failure,
            trust_watch_outcome=self.trust_watch_outcome,
            trust_confirm_error=self.trust_confirm_error,
            canonical_entry_path=self.canonical_entry_path,
            config_path=self.config_path,
            surface_generation=self.surface_generation,
            worker_generation=self.worker_generation,
            resume_command=self.resume_command,
            workspace_uuid=self.workspace_uuid,
            surface_uuid=self.surface_uuid,
        )
        return payload



@dataclass(frozen=True, slots=True)
class ChannelAlreadyActive:
    """The seat already has an active registration, so nothing was done.
    This is the goal state, reported as success."""

    cell_id: str
    session_id: str
    registration_id: str | None
    #: INFRA-577: the surface an unattributed binding was pointed at on
    #: the way (``None``: nothing moved).
    followed_surface_uuid: str | None = None

    def as_payload(self) -> dict[str, object]:
        payload: dict[str, object] = {
            "already_active": True,
            "cell_id": self.cell_id,
            "session_id": self.session_id,
            "registration_id": self.registration_id,
        }
        if self.followed_surface_uuid is not None:
            payload["followed_surface_uuid"] = self.followed_surface_uuid
        return payload


@dataclass(frozen=True, slots=True)
class ChannelRelinked:
    """A live seat's own binding was re-activated at the surface it runs
    in now, without a respawn (INFRA-577). ``registration_id`` is the
    seat's re-registration at the binding's generation, or ``None`` when
    it had not landed inside the wait. ``replay`` marks a rerun that
    found the relink already done and only waited."""

    cell_id: str
    session_id: str
    binding_id: str
    lane_role: str
    generation: int
    seat_pid: int
    previous_state: str
    workspace_uuid: str
    surface_uuid: str
    registration_id: str | None
    replay: bool = False

    @property
    def registered(self) -> bool:
        return self.registration_id is not None

    def as_payload(self) -> dict[str, object]:
        payload: dict[str, object] = dataclasses.asdict(self)
        payload.update(relinked=True, respawned=False, registered=self.registered)
        return payload


#: How often a relink polls for the seat's own re-registration. The
#: sidecar retries a refused registration every 60 s at most.
RELINK_POLL_SECONDS = 2.0
#: How long a relink that has not re-registered is still waited on by a
#: rerun (INFRA-577): five of the sidecar's 60 s retries. After it -- or
#: once a refusal or a ``channel.blocked`` receipt for the seat lands
#: after the relink -- a rerun is an ordinary ``restore-channel``.
RELINK_PENDING_SECONDS = 300.0


#: The one development-channel flag a managed launch carries.
_DEV_CHANNEL_FLAG = "--dangerously-load-development-channels"


def _canonical_channel_argv(argv: tuple[str, ...]) -> tuple[str, ...]:
    """``argv`` with every accepted development-channel entry token
    rewritten to the canonical :data:`CHANNEL_ENTRY`.

    INFRA-394 (Reviewer correction, packet 1). ``server:<name>`` is
    resolved by Claude Code against the ``mcpServers`` KEY of the
    ``--mcp-config`` it was given, and the config ``restore-channel``
    regenerates always declares ``CHANNEL_SERVER_NAME``. A command
    stored before the rename therefore has to be brought onto the
    canonical spelling before it is respawned, or the relaunched seat
    silently comes up with no control channel. Only a token that is
    ALREADY an accepted entry (:func:`is_channel_entry`) and only where
    the flag is immediately consuming it is rewritten, so nothing else
    in the durable command is touched; an unrecognised ``server:<name>``
    is left alone and still refuses downstream."""

    tokens = list(argv)
    for index in range(len(tokens) - 1):
        if tokens[index] == _DEV_CHANNEL_FLAG and is_channel_entry(tokens[index + 1]):
            tokens[index + 1] = CHANNEL_ENTRY
    return tuple(tokens)


def loaded_control_server_name(command: str) -> str | None:
    """The MCP server NAME ``command``'s single development-channel
    entry loads (``server:harness-control`` -> ``harness-control``), or
    ``None`` when it carries no accepted entry or more than one.

    This is the name Claude Code looks up in the ``--mcp-config``'s
    ``mcpServers`` map, so it is the value that must equal the
    regenerated config's sole key."""

    try:
        tokens = shlex.split(command)
    except ValueError:
        return None
    entries = [
        tokens[index + 1]
        for index in range(len(tokens) - 1)
        if tokens[index] == _DEV_CHANNEL_FLAG
    ]
    if len(entries) != 1 or not is_channel_entry(entries[0]):
        return None
    return entries[0].split(":", 1)[1]


def resume_command_loads_exactly(command: str, config_path: Path) -> bool:
    """True when ``command`` carries exactly one ``--mcp-config`` whose
    value is exactly ``config_path`` and exactly one
    ``--dangerously-load-development-channels server:harness-control``
    (or its accepted legacy spelling, INFRA-394) -- the shape
    ``cmux_surfaces.classic_channel_command`` composes. Any other config
    path (``/tmp/<session>.mcp.json`` included) fails."""

    try:
        tokens = shlex.split(command)
    except ValueError:
        return False
    configs = [
        tokens[index + 1]
        for index in range(len(tokens) - 1)
        if tokens[index] == "--mcp-config"
    ]
    channels = [
        tokens[index + 1]
        for index in range(len(tokens) - 1)
        if tokens[index] == _DEV_CHANNEL_FLAG
    ]
    return (
        configs == [str(config_path)]
        and len(channels) == 1
        and is_channel_entry(channels[0])
    )


def config_matches(
    document: object,
    *,
    state_dir: Path,
    project_key: str,
    cell_id: str,
    session_id: str,
    profile_alias: str,
    surface_generation: int,
    canonical_entry_path: str,
    capability_path: Path,
) -> str | None:
    """Why ``document`` is NOT the Harness-generated control-channel
    config for exactly this identity (``None`` when it is): exactly one
    server named ``harness-control`` (or, INFRA-394, its accepted
    legacy spelling, so a config written before the rename still
    validates) of type stdio, an absolute executable ``node`` command,
    ``args`` exactly the canonical entry, and the seven control
    identity env values exactly as :meth:`ChannelLauncher.generate`
    writes them for the ACTIVE surface generation, with the capability
    file present."""

    if not isinstance(document, dict):
        return "config is not an object"
    sole = sole_control_server(document.get("mcpServers"))
    if sole is None:
        return "config does not declare exactly the control-channel server"
    _, server = sole
    if not isinstance(server, dict) or server.get("type") != "stdio":
        return "control-channel server is not a stdio server"
    command = Path(str(server.get("command", "")))
    if command.name != "node" or not command.is_absolute() or not command.is_file():
        return "control-channel command is not an absolute node binary"
    if list(server.get("args", [])) != [canonical_entry_path]:
        return "control-channel args are not exactly the canonical entry"
    expected_env = {
        "SOCKET": str(hub_socket_path(state_dir)),
        "PROJECT": project_key,
        "CELL": cell_id,
        "SESSION": session_id,
        "PROFILE": profile_alias,
        "GENERATION": str(surface_generation),
        "CAPABILITY_FILE": str(capability_path),
    }
    if not control_env_matches(server.get("env"), expected_env):
        return "control-channel env is not the canonical identity"
    if not capability_path.is_file():
        return "the capability file is missing"
    return None


def _sidecar_children(
    scanned: Iterable[ProcessCandidate],
    *,
    canonical_entry_path: str,
    session_id: str,
    seat_pid: int | None = None,
) -> list[ProcessCandidate]:
    """Scanned processes carrying the canonical entry whose parent
    names this exact session (or, when ``seat_pid`` is given, whose
    parent IS that pid)."""

    table = list(scanned)
    by_pid: dict[int, list[ProcessCandidate]] = {}
    for candidate in table:
        by_pid.setdefault(int(candidate.pid), []).append(candidate)
    found: list[ProcessCandidate] = []
    for candidate in table:
        argv = tuple(str(token) for token in candidate.argv)
        if canonical_entry_path not in argv:
            continue
        parents = by_pid.get(int(candidate.ppid), [])
        if seat_pid is not None:
            if int(candidate.ppid) == seat_pid:
                found.append(candidate)
            continue
        if len(parents) == 1 and names_seat_session(
            tuple(str(token) for token in parents[0].argv), session_id
        ):
            found.append(candidate)
    return found



#: INFRA-300: every way the trust-confirm watcher can end. ``not_started``
#: -- the respawn never happened, so no watcher ever existed; ``confirmed``
#: / ``refused`` -- the gate's own verdict; ``absent`` -- the gate saw no
#: dialog (an already-trusted launch, or none within the window);
#: ``cancelled`` -- the restart's window closed (registration verified,
#: timed out, refused, or raised) while the watcher was still pending, so
#: it was cancelled and joined; ``expired`` -- the shared deadline passed
#: inside the gate (before or during its bounded final read), so no key
#: went out; ``identity_drift`` -- the active lead binding no longer is
#: the one this restore measured and claimed (checked before the watcher
#: starts and again at the gate's final boundary), so no key went out and
#: nothing was rebound; ``failed`` -- the watcher raised.
TRUST_WATCH_OUTCOMES = (
    "not_started",
    "confirmed",
    "refused",
    "absent",
    "cancelled",
    "expired",
    "identity_drift",
    "failed",
)


class TrustWatchIdentityDrift(RuntimeError):
    """The active lead binding is not the one this restore froze."""


@dataclasses.dataclass(frozen=True, slots=True)
class TrustWatch:
    """How one run's trust-confirm watcher ended (INFRA-300)."""

    outcome: str
    verdict: TrustVerdict | None = None
    error: str | None = None


class _ConfirmOnRespawnPort:
    """The cmux port the restart machinery drives, with one seam after
    the real ``respawn_surface`` returns: the trust-confirm watcher
    starts. Every other operation is the wrapped port's own."""

    def __init__(self, port: CmuxControlPort, on_respawned: Callable[[], None]):
        self._port = port
        self._on_respawned = on_respawned

    async def respawn_surface(self, ref: object, command: str) -> None:
        await self._port.respawn_surface(ref, command)  # type: ignore[arg-type]
        self._on_respawned()

    def __getattr__(self, name: str) -> object:
        return getattr(self._port, name)


class _SeatReadiness:
    """The restore's two-phase seat readiness proof for the trust gate
    (``cmux_surfaces.SeatReadiness``): the awaitable cmux attribution
    read, then the synchronous proof over it on the calling thread."""

    def __init__(self, restore: RestoreChannel) -> None:
        self._restore = restore

    def attribution(self) -> Awaitable[tuple[object, ...]]:
        return self._restore._surface_attribution()

    def prove(self, surfaces: Iterable[object]) -> bool:
        return self._restore._seat_process_ready(surfaces)



@dataclass(frozen=True, slots=True)
class _Plan:
    """Everything decided before the claim, consumed under it."""

    cell_id: str
    session_id: str
    project_key: str
    profile_alias: str
    binding_id: str
    surface_generation: int
    worker_generation: int | None
    workspace_uuid: str
    surface_uuid: str
    incumbent_pid: int
    config_path: Path
    resume_command: str
    claude_argv: tuple[str, ...]
    wrapper_settings_retired: bool
    rehome_cwd: str | None
    rehome_custody: str | None
    #: INFRA-577: the clear that seats a new session for this seat
    #: (``RestoreChannel._reseat_clear``: a Reviewer's is its lane).
    reseat: str = ""


def _same_ref(left: CmuxSurfaceRef, right: CmuxSurfaceRef) -> bool:
    return (
        left.workspace_uuid.lower() == right.workspace_uuid.lower()
        and left.surface_uuid.lower() == right.surface_uuid.lower()
    )


def _point_config(argv: tuple[str, ...], config_path: Path) -> tuple[str, ...] | None:
    """``argv`` with its single ``--mcp-config`` value set to the canonical
    ``config_path`` (Harness owns that path; a stored command naming an
    older one is rewritten, never refused). ``None`` when the argv
    carries no ``--mcp-config`` or more than one."""

    tokens = list(argv)
    slots = [
        index + 1
        for index in range(len(tokens) - 1)
        if tokens[index] == "--mcp-config"
    ]
    if len(slots) != 1:
        return None
    tokens[slots[0]] = str(config_path)
    return tuple(tokens)


class RestoreChannel:
    """See the module docstring for the exact contract."""

    def __init__(
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
        port: CmuxControlPort,
        *,
        state_dir: Path,
        rehome: bool = False,
        repo_root: Path | None = None,
        launcher: ChannelLauncher,
        capabilities: ChannelCapabilities,
        anchors: ChannelTrustAnchors,
        evidence_source: EvidenceSource,
        children: object,
        root_probe: RootProbe,
        now: Callable[[], datetime],
        sleep: Callable[[float], Awaitable[None]],
        confirmer: ChannelTrustConfirmer | None = None,
        search_path: str | None = None,
        processes: Callable[[], Iterable[ProcessCandidate]] = default_processes,
        pid_exists: Callable[[int], bool] = psutil.pid_exists,
        managed_launch_recorder: ManagedLaunchRecorder | None = None,
        managed_launch_evidence: ManagedLaunchEvidenceBuilder | None = None,
        lease_seconds: float = 60.0,
        renewal_interval_seconds: float = 15.0,
        clock: Callable[[], float] | None = None,
        seat_credential_prefix: Callable[[str], tuple[str, ...] | None] | None = None,
    ) -> None:
        self._database = database
        # INFRA-587: a granted cell whose recorded launch predates its
        # grant is restored BEHIND its seat-credential wrapper, so a
        # restore never drifts a granted seat off its grant.
        self._seat_credential_prefix = seat_credential_prefix
        self._bindings = bindings
        self._port = port
        self._state_dir = state_dir
        self._rehome = rehome
        self._command_name = "rehome-lead" if rehome else "restore-channel"
        self._repo_root = repo_root
        self._launcher = launcher
        self._capabilities = capabilities
        self._anchors = anchors
        self._root_probe = root_probe
        self._now = now
        self._sleep = sleep
        self._search_path = search_path or MANAGED_SEARCH_PATH
        self._processes = processes
        self._pid_exists = pid_exists
        self._lease_seconds = lease_seconds
        self._events = EventStore(database)
        self._plan: _Plan | None = None
        self._confirmer = confirmer
        self._confirm_task: asyncio.Task[TrustVerdict | None] | None = None
        self._watch_wait_seconds = 0
        self._watch_refusal: TrustWatch | None = None
        self._anchor_after: ChannelTrustAnchor | None = None
        self._compose_refusal: RestoreChannelRefused | None = None
        #: The planned workspace's surfaces, read under the claim just
        #: before the final seat check (``_read_planned_workspace``).
        self._final_surfaces: tuple[object, ...] = ()
        #: How the most recent ``run``'s watcher ended -- readable even
        #: when that run raised, so every terminal path is auditable.
        self.last_trust_watch: TrustWatch | None = None
        self._restart = RestartStalledLead(
            database,
            bindings,
            # INFRA-300: the respawn is observed so the code-owned trust
            # gate starts watching the relaunched surface for the
            # development-channel dialog the moment it is relaunched.
            _ConfirmOnRespawnPort(port, self._start_trust_confirm),
            evidence_source=evidence_source,
            children=children,  # type: ignore[arg-type]
            # The command the restart machinery validates and respawns
            # is composed by THIS transition under the restart claim;
            # the seat's own cmux resume binding is never read.
            resume_reader=lambda _ref: self._regenerate_and_compose(),
            # INFRA-475 (correction c230cc9a, packet 1): the seat is
            # re-proved under the claim, immediately before the respawn:
            # a fresh cmux read of the planned workspace, then the
            # planned root in the planned surface. Restore and rehome.
            respawn_prepare=self._read_planned_workspace,
            before_respawn=self._final_seat_check,
            expected_incumbent=lambda: (
                self._plan.incumbent_pid if self._plan is not None else None
            ),
            planned_launch_cwd=lambda: (
                self._plan.rehome_cwd if self._plan is not None else None
            ),
            root_probe=root_probe,
            now=now,
            sleep=sleep,
            lease_seconds=lease_seconds,
            renewal_interval_seconds=renewal_interval_seconds,
            # INFRA-475: a channel-less seat usually looks stalled too;
            # the stall detector is not this command's business.
            require_stalled=None,
            managed_launch_recorder=managed_launch_recorder,
            managed_launch_evidence=managed_launch_evidence,
            # The restart's reconnect wait and the trust watcher share
            # one elapsed deadline (Sol correction ff1fe964, packet 1).
            clock=clock,
        )

    # -- clearing commands ----------------------------------------------

    def _rerun(self, project_key: str, session_id: str) -> str:
        return shlex.join(
            [
                _CLI,
                self._command_name,
                "--project",
                project_key,
                "--session",
                session_id,
            ]
        )

    def _cmux_clear(self, project_key: str, session_id: str) -> str:
        return (
            f"`{self._rerun(project_key, session_id)}` once `cmux list-workspaces` "
            "answers (the seat itself is untouched)"
        )

    def _restart_clear(self, reason: str, plan: _Plan | None) -> str | None:
        if plan is None:
            return None
        rerun = self._rerun(plan.project_key, plan.session_id)
        if reason == "children_active":
            return (
                f"`{_CLI} child-stop --session {plan.session_id} --child <id>` for "
                f"each child listed (or let them finish), then `{rerun}`"
            )
        if reason in {"restart_in_progress", "claim_lost"}:
            return (
                f"`{rerun}` again once the other attempt's claim expires "
                f"(at most {int(self._lease_seconds)} s)"
            )
        if reason == "system_held":
            return f"`{_CLI} system-resume --reason <why>`, then `{rerun}`"
        if reason == "resume_command_invalid":
            return (
                "the session's newest `managed_launches` command (cell "
                f"{plan.cell_id}) does not compose into a valid resume command; "
                f"{plan.reseat or f'`{_CLI} rotate-lead --cell {plan.cell_id}`'} "
                "seats the lead with a freshly recorded launch"
            )
        if reason == "managed_env_unavailable":
            return (
                "fix `cli` in config/cmux.yaml and the profile binding for "
                f"{plan.profile_alias!r} in config/profiles.yaml, then `{rerun}`"
            )
        return f"`{rerun}`"

    def _refuse(self, reason: str, detail: str, clear: str | None = None) -> None:
        raise RestoreChannelRefused(reason, detail, clear)

    def _journal_refusal(self, cell_id: str, refusal: RestoreChannelRefused) -> None:
        """Every refusal is durable evidence (before INFRA-475 the
        pre-claim ones were only printed, so they could not be counted)."""

        try:
            with self._database.transaction() as connection:
                self._events.append(
                    connection,
                    EventInput(
                        event_type="channel_restore.refused",
                        aggregate_type="project_cell",
                        aggregate_id=cell_id,
                        payload={
                            "command": self._command_name,
                            "reason": refusal.reason,
                            "detail": refusal.detail[:400],
                            "clear": refusal.clear,
                        },
                    ),
                )
        except Exception:  # never mask the refusal itself
            pass

    # -- the seat, found by session ---------------------------------------

    def _reseat_clear(
        self, binding: CmuxBinding, root: ProcessCandidate | None = None
    ) -> str:
        """The command that seats a NEW session for this binding's seat:
        a Builder is rotated; a Reviewer seat is relaunched by its lane.

        INFRA-577: ``start-lane --lane review`` leaves a LIVE Reviewer
        seat alone (``ReviewSeatRecovery.recover`` answers
        ``seat_alive``), and no command replaces a live one, so while
        ``root`` -- the seat's live process -- runs, the clear is to quit
        exactly that process first."""

        if binding.lane_role != "review":
            return f"`{_CLI} rotate-lead --cell {binding.cell_id}`"
        command = start_lane_command(str(binding.project_key), prefix=f"{_CLI} ")
        if root is None:
            return f"`{command}`"
        return (
            f"quit the live Reviewer {_process_label(root)} "
            f"({_kill_after_check(root)}) -- start-lane leaves a running "
            f"Reviewer seat alone -- then `{command}`"
        )

    def _live_root(
        self, *, cell_id: str, session_id: str, reseat: str | None = None
    ) -> ProcessCandidate:
        root = self._root_probe(session_id)
        if root is True:
            try:
                pids = sorted(
                    int(candidate.pid)
                    for candidate in scan_claude_roots(
                        session_id, processes=self._processes
                    )
                )
            except Exception:  # the pids are only a hint
                pids = []
            self._refuse(
                "seat_ambiguous",
                f"more than one unrelated live claude process resumes session "
                f"{session_id!r} (pids {pids})",
                "quit every copy but the one in the seat's cmux surface "
                "(`kill <pid>`), then rerun",
            )
        if root is None or getattr(root, "pid", None) is None:
            self._refuse(
                "seat_not_alive",
                f"no live claude process resumes session {session_id!r}",
                reseat or f"`{_CLI} rotate-lead --cell {cell_id}`",
            )
        return root  # type: ignore[return-value]

    async def _live_surface(
        self,
        binding: CmuxBinding,
        root: ProcessCandidate,
        *,
        reseat: str | None = None,
    ) -> CmuxSurfaceRef:
        """The cmux surface whose process tree contains ``root``, found
        through cmux's own process accounting. The bound workspace is
        tried first, then every live workspace. A workspace cmux cannot
        list (the stored UUID after a cmux restore) is skipped."""

        rotate = reseat or f"`{_CLI} rotate-lead --cell {binding.cell_id}`"
        # INFRA-475 critique B1, check 1: a claude under another claude
        # is that claude's child or tool call, never a seat. Following
        # it would respawn the enclosing seat's surface. The locator is
        # the one the restart reconciler uses (INFRA-577).
        lookup = await locate_seat_surface(
            self._port,
            root,
            session_id=str(binding.session_id),
            bound_workspace_uuid=str(binding.workspace_uuid),
            processes=self._processes(),
        )
        outer = lookup.outer
        if outer is not None:
            self._refuse(
                "seat_nested",
                f"the only live claude resuming session {binding.session_id!r} "
                f"(pid {root.pid}) runs under another claude (pid {outer.pid}), "
                "so it is a child or tool call, not the seat",
                f"let {_process_label(root)} finish, or quit it "
                f"({_kill_after_check(root)}), then {rotate}",
            )
        if lookup.ref is not None:
            return lookup.ref
        listed, answered = lookup.listed, lookup.answered
        if not listed or answered == 0:
            self._refuse(
                "cmux_unavailable",
                f"cmux did not answer while looking for session "
                f"{binding.session_id!r} (pid {root.pid}): "
                + (
                    "`cmux list-workspaces` failed"
                    if not listed
                    else "no workspace could be read"
                ),
                self._cmux_clear(str(binding.project_key), str(binding.session_id)),
            )
        self._refuse(
            "seat_outside_cmux",
            f"session {binding.session_id!r} runs as pid {root.pid}, which no "
            "cmux surface owns",
            f"quit {_process_label(root)} ({_kill_after_check(root)}), "
            f"then {rotate}",
        )
        raise AssertionError("unreachable")

    # -- the command, from durable state ------------------------------------

    def _which_claude(self, name: str) -> str | None:
        return shutil.which(name, path=self._search_path)

    def _resolve_executable(
        self, token: str, *, rerun: str, rotate: str, providers: Path | None = None
    ) -> str:
        if token == "claude":
            resolved = shutil.which(token, path=self._search_path)
        elif Path(token).is_absolute() and Path(token).name == "claude":
            resolved = token
        else:
            resolved = None
        if not (
            resolved
            and Path(resolved).is_absolute()
            and Path(resolved).is_file()
            and os.access(resolved, os.X_OK)
        ):
            self._refuse(
                "executable_missing",
                f"the launch executable {token!r} does not resolve to an "
                "executable claude file on the managed search path",
                self._executable_clear(
                    token, rerun=rerun, rotate=rotate, providers=providers
                ),
            )
        return str(resolved)

    def _executable_clear(
        self, token: str, *, rerun: str, rotate: str, providers: Path | None
    ) -> str:
        """Correction c230cc9a, packet 2: the fix, not a bare rerun that
        fails identically."""

        if providers is not None:
            return (
                f"fix `claude_executable` in {providers} so it names an "
                f"installed claude, then {rerun}"
            )
        if token == "claude":
            return (
                "install claude so `claude` resolves on the managed PATH "
                f"({self._search_path}), then {rerun}"
            )
        return (
            f"reinstall claude at {token} (the path the session's "
            f"`managed_launches` row names), then {rerun}; or {rotate} to "
            "record a fresh launch"
        )

    def _route_executable(
        self,
        remainder: tuple[str, ...],
        *,
        profile_alias: str,
        rerun: str,
        rotate: str,
    ) -> str:
        from hermes_orchestrator.profiles import ProfileRegistry
        from hermes_orchestrator.provider_routes import (
            ProviderRoutes,
            resolve_executable,
        )

        wrapper = remainder[0]
        if not Path(wrapper).is_file() or not os.access(wrapper, os.X_OK):
            self._refuse(
                "executable_missing",
                f"the route wrapper {wrapper!r} is not an installed executable",
                f"`{_CLI} runtime-activate`, then {rerun}",
            )
        config = Path(remainder[2]) / "config"
        try:
            routes = ProviderRoutes.load(
                config / "providers.yaml",
                ProfileRegistry.load(config / "profiles.yaml"),
            )
            routes.route(profile_alias)
            executable = resolve_executable(routes)
        except (OSError, ValueError, yaml.YAMLError) as error:
            self._refuse(
                "executable_missing",
                f"the route for profile {profile_alias!r} does not resolve a "
                f"claude executable ({error})",
                f"fix {config / 'providers.yaml'}, then {rerun}",
            )
        return self._resolve_executable(
            executable,
            rerun=rerun,
            rotate=rotate,
            providers=config / "providers.yaml",
        )

    def _plan_launch(
        self, binding: CmuxBinding, *, incumbent_pid: int, reseat: str | None = None
    ) -> _Plan:
        cell_id = str(binding.cell_id)
        session_id = str(binding.session_id)
        project_key = str(binding.project_key)
        profile_alias = str(binding.profile_alias)
        rerun = f"`{self._rerun(project_key, session_id)}`"
        rotate = reseat or f"`{_CLI} rotate-lead --cell {cell_id}`"
        row = self._database.execute(
            "SELECT command, launch_cwd FROM managed_launches WHERE cell_id = ? "
            "AND session_id = ? AND command IS NOT NULL "
            "ORDER BY (generation = ?) DESC, launched_at DESC, rowid DESC LIMIT 1",
            (cell_id, session_id, int(binding.generation)),
        ).fetchone()
        if row is None:
            self._refuse(
                "no_managed_launch_command",
                f"Harness never recorded a launch command for session {session_id!r}",
                rotate,
            )
        try:
            command = compose_managed_resume_command(
                str(row["command"]), session_id, {}
            )
        except RespawnCommandRefused as error:
            self._refuse("managed_launch_command_invalid", str(error), rotate)
        tokens = tuple(shlex.split(command))
        remainder = resume_command_after_managed_env_prefix(tokens)
        if remainder is None:
            self._refuse(
                "managed_launch_command_invalid",
                "the recorded launch command's managed env prefix is malformed",
                rotate,
            )
        prefix = tokens[: len(tokens) - len(remainder)]
        # INFRA-587: a granted seat's launch starts with the closed
        # seat-credential wrapper. A stored one must name this harness
        # and this cell, or the restore refuses; it is then replaced by
        # the freshly composed wrapper (the current grant's event id and
        # this runtime's interpreter), kept verbatim only when there is
        # no resolver to compose one.
        stored_credential = parse_seat_credential_prefix(remainder)
        if stored_credential is not None and (
            stored_credential.state_dir != str(self._state_dir)
            or stored_credential.cell_id != cell_id
        ):
            self._refuse(
                "managed_launch_command_invalid",
                "the recorded launch's credential wrapper names another "
                "state dir or cell",
                rotate,
            )
        credential: tuple[str, ...] = ()
        if stored_credential is not None:
            credential = tuple(remainder[: stored_credential.length])
            remainder = remainder[stored_credential.length :]
        if self._seat_credential_prefix is not None:
            try:
                fresh = tuple(self._seat_credential_prefix(cell_id) or ())
            except Exception as error:  # fail closed, typed
                self._refuse(
                    "grant_pending_relaunch",
                    f"the cell's account grant could not be read ({error})"[:300],
                    rotate,
                )
            # Composed by ``self._seat_credential_prefix`` from this same
            # ``self._state_dir`` and ``cell_id``: it already names them.
            credential = fresh or credential
        prefix = (*prefix, *credential)
        route_length = managed_route_prefix_length(remainder)
        if route_length is not None:
            # The route wrapper names the harness (state dir) and the
            # account (profile) the seat runs as; neither may change
            # under a relaunch (INFRA-406: a wrong profile is a wrong
            # account).
            if remainder[4] != str(self._state_dir):
                self._refuse(
                    "managed_launch_command_invalid",
                    f"the recorded launch runs against state dir {remainder[4]!r}, "
                    f"not {str(self._state_dir)!r}",
                    rotate,
                )
            if remainder[7] != profile_alias:
                self._refuse(
                    "managed_launch_command_invalid",
                    f"the recorded launch routes profile {remainder[7]!r}, but the "
                    f"seat is bound to {profile_alias!r}",
                    rotate,
                )
            if route_length == 11 and not Path(remainder[9]).is_dir():
                self._refuse(
                    "managed_launch_command_invalid",
                    f"the recorded launch cwd {remainder[9]!r} no longer exists",
                    f"`{_CLI} rehome-lead --project {project_key} "
                    f"--session {session_id}`",
                )
            executable = self._route_executable(
                remainder, profile_alias=profile_alias, rerun=rerun, rotate=rotate
            )
            args = remainder[route_length:]
        else:
            argv = managed_claude_argv(remainder)
            if argv is None:
                self._refuse(
                    "managed_launch_command_invalid",
                    "the recorded launch command is not a claude launch",
                    rotate,
                )
            executable = self._resolve_executable(
                argv[0], rerun=rerun, rotate=rotate
            )
            args = argv[1:]
        # Keep the anchored spelling of the SAME executable, so an anchor
        # that already describes this launch stays valid (no re-capture).
        # INFRA-579 S4: the spelling may be bare ``claude`` (a migrated
        # template keeps the live spelling), so it is compared through
        # the shared managed-executable resolver over this restore's own
        # search path, never ``realpath`` of a bare name.
        anchor = self._anchors.active_for_cell(cell_id)
        token = executable
        if anchor is not None and anchor.launch_argv_template:
            anchored = str(anchor.launch_argv_template[0])
            if claude_tokens_same_executable(
                anchored, executable, which=self._which_claude
            ):
                token = anchored
        config_path = self._launcher.config_path_for(session_id)
        # INFRA-394: the channel entry is normalized to the canonical
        # spelling HERE, so the argv that is anchored and the argv that
        # is respawned are one string; the config path is Harness's own.
        claude_argv = _point_config(
            _canonical_channel_argv((token, *args)), config_path
        )
        if claude_argv is None:
            self._refuse(
                "managed_launch_command_invalid",
                "the recorded launch command does not carry exactly one "
                "--mcp-config",
                rotate,
            )
        if route_length is not None:
            resume_command = shlex.join(
                [*prefix, *remainder[:route_length], *claude_argv[1:]]
            )
        else:
            resume_command = shlex.join([*prefix, *claude_argv])
        rehome_cwd = None
        if self._rehome:
            rehome_cwd = canonical_launch_cwd(
                self._database,
                cell_id=cell_id,
                session_id=session_id,
                generation=int(binding.generation),
                pid_exists=self._pid_exists,
            )
            if rehome_cwd is None or self._repo_root is None:
                self._refuse(
                    "rehome_root_unproven",
                    "the seat's canonical launch root is unproven",
                    "`"
                    + shlex.join(restore_channel_command(project_key, session_id))
                    + "` (restores the channel in place)",
                )
            resume_command = shlex.join(
                [
                    *prefix,
                    str(self._state_dir / "bin" / "hermes-orchestrator"),
                    "--repo-root",
                    str(self._repo_root),
                    "--state-dir",
                    str(self._state_dir),
                    "claude-launch",
                    "--route",
                    profile_alias,
                    "--cwd",
                    rehome_cwd,
                    "--",
                    *claude_argv[1:],
                ]
            )
        if not resume_command_loads_exactly(resume_command, config_path):
            self._refuse(
                "managed_launch_command_invalid",
                "the composed command does not load exactly the canonical config "
                "plus one harness-control development channel",
                rotate,
            )
        worker = self._database.execute(
            "SELECT generation FROM worker_bindings WHERE cell_id = ? "
            "AND session_id = ? AND state = 'active' ORDER BY generation DESC LIMIT 1",
            (cell_id, session_id),
        ).fetchone()
        return _Plan(
            cell_id=cell_id,
            session_id=session_id,
            project_key=project_key,
            profile_alias=profile_alias,
            binding_id=str(binding.binding_id),
            surface_generation=int(binding.generation),
            worker_generation=None if worker is None else int(worker["generation"]),
            workspace_uuid=str(binding.workspace_uuid),
            surface_uuid=str(binding.surface_uuid),
            incumbent_pid=incumbent_pid,
            config_path=config_path,
            resume_command=resume_command,
            claude_argv=claude_argv,
            wrapper_settings_retired=_managed_hooks_disabled(self._database, binding),
            rehome_cwd=rehome_cwd,
            rehome_custody=(
                custody_snapshot(self._database, cell_id) if self._rehome else None
            ),
            reseat=rotate,
        )

    # -- under the restart claim -------------------------------------------

    def _binding_drift(self, plan: _Plan) -> str | None:
        binding = self._bindings.active_lead(plan.cell_id)
        if binding is None:
            return "the lead binding is no longer active"
        expected = {
            "binding_id": plan.binding_id,
            "session_id": plan.session_id,
            "profile_alias": plan.profile_alias,
            "workspace_uuid": plan.workspace_uuid,
            "surface_uuid": plan.surface_uuid,
            "generation": plan.surface_generation,
        }
        for name, planned in expected.items():
            if str(getattr(binding, name)) != str(planned):
                return f"{name} changed while the restore ran"
        return None

    def _anchor_mismatch(
        self, anchor: ChannelTrustAnchor, plan: _Plan, active_entry: Path
    ) -> str | None:
        """Why ``anchor`` does not describe exactly this launch, or
        ``None``. A mismatch is a reason to re-capture, never a refusal."""

        if anchor.canonical_entry_path != str(active_entry):
            return "the anchor names another runtime's sidecar entry"
        if (
            anchor.session_id != plan.session_id
            or anchor.profile_alias != plan.profile_alias
            or anchor.workspace_uuid != plan.workspace_uuid
            or anchor.surface_uuid != plan.surface_uuid
        ):
            return "the anchor names another seat identity or surface"
        if anchor.prompt_pattern is None:
            return "the anchor carries no prompt evidence"
        package_root = active_entry.parents[2]
        try:
            _require_no_symlinks(active_entry, package_root)
            stat = active_entry.stat()
            entry_sha256 = hashlib.sha256(active_entry.read_bytes()).hexdigest()
            dist_tree_sha256 = _dist_tree_sha256(package_root)
            manifest = _read_manifest(package_root)
        except Exception as error:  # re-capture re-measures
            return f"the anchored entry could not be re-measured ({error})"
        if (
            int(stat.st_uid) != anchor.entry_owner_uid
            or entry_sha256 != anchor.entry_sha256
            or dist_tree_sha256 != anchor.dist_tree_sha256
            or manifest != (anchor.manifest_name, anchor.manifest_version)
            or not same_channel_entry(anchor.channel_entry, CHANNEL_ENTRY)
        ):
            return "the sidecar content changed since the anchor was captured"
        if (
            argv_template_match(
                plan.claude_argv,
                anchor.launch_argv_template,
                session_id=plan.session_id,
                wrapper_settings_retired=plan.wrapper_settings_retired,
            )
            is None
        ):
            return "the launch argv no longer matches the anchor's template"
        return None

    def _outside_active_runtime(self, active_entry: Path) -> str | None:
        """Why ``active_entry`` is not under the checkout root of the
        DB's active ``runtime_activations`` row, or ``None``."""

        row = self._database.execute(
            "SELECT generation, checkout_root FROM runtime_activations "
            "WHERE state = 'active'"
        ).fetchone()
        if row is None or not row["checkout_root"]:
            return (
                f"the sidecar entry {str(active_entry)!r} cannot be anchored: "
                "no runtime generation is active"
            )
        root = os.path.realpath(str(row["checkout_root"]))
        entry = os.path.realpath(str(active_entry))
        if os.path.commonpath([root, entry]) != root:
            return (
                f"the sidecar entry {str(active_entry)!r} is not inside the "
                f"active runtime generation {int(row['generation'])} "
                f"({str(row['checkout_root'])!r}); the runtimes/ACTIVE pointer "
                "disagrees with the database"
            )
        return None

    def _sidecar_drift(self, active_entry: Path) -> str | None:
        """INFRA-496: why the on-disk sidecar no longer matches the seal
        ``runtime-activate`` recorded for the ACTIVE generation, or
        ``None``. A generation activated before the seal existed (its
        ``runtime_activation.active`` event carries no ``sidecar_seal``)
        keeps the path-only check, so existing seats still restore."""

        row = self._database.execute(
            "SELECT e.payload_json FROM runtime_activations r "
            "JOIN events e ON e.aggregate_type = 'runtime_activation' "
            "AND e.aggregate_id = r.activation_id "
            "AND e.event_type = 'runtime_activation.active' "
            "WHERE r.state = 'active' ORDER BY e.sequence DESC LIMIT 1"
        ).fetchone()
        seal = None if row is None else json.loads(row["payload_json"]).get(
            "sidecar_seal"
        )
        if not seal:
            return None
        package_root = active_entry.parents[2]
        # M2 (INFRA-496 critic follow-up): no package_root equality check
        # here -- _outside_active_runtime already proved active_entry (and
        # so package_root, its grandparent) sits under the DB's ACTIVE
        # checkout root before this method is ever called.
        try:
            observed = _dist_tree_sha256(package_root)
        except OSError as error:
            return f"the sealed sidecar could not be re-measured ({error})"
        if observed != seal["tree_sha256"]:
            return (
                f"the sidecar files under {str(package_root)!r} changed since "
                f"activation (tree sha256 {seal['tree_sha256'][:12]} recorded, "
                f"{observed[:12]} on disk)"
            )
        return None

    def _settle_anchor(self, plan: _Plan, active_entry: Path) -> ChannelTrustAnchor:
        """The cell's anchor for exactly this launch. The current one is
        kept when it already fits; otherwise it is retired and a fresh
        one captured for the ACTIVE runtime's entry and this launch argv,
        with the code-owned approved prompt pattern. Running this command
        is the operator's trust decision (INFRA-475: the anchor is
        advisory, never a refusal)."""

        rerun = f"`{self._rerun(plan.project_key, plan.session_id)}`"
        anchor = self._anchors.active_for_cell(plan.cell_id)
        why = (
            "the cell has no active anchor"
            if anchor is None
            else self._anchor_mismatch(anchor, plan, active_entry)
        )
        if anchor is not None and why is None:
            return anchor
        # Critique D1: re-capture only a sidecar inside the DB's ACTIVE
        # runtime generation. An ACTIVE pointer moved anywhere else (a
        # temp dir) is not the active runtime's own sidecar.
        outside = self._outside_active_runtime(active_entry)
        if outside is not None:
            self._refuse(
                "runtime_entry_unusable",
                outside,
                f"`{_CLI} runtime-activate`, then {rerun}",
            )
        # INFRA-496: nor a sidecar that drifted from its activation seal.
        # Re-activating re-seals the bytes on disk: that is the
        # operator's deliberate decision, never this command's.
        drift = self._sidecar_drift(active_entry)
        if drift is not None:
            self._refuse(
                "sidecar_drifted",
                drift,
                f"`{_CLI} runtime-activate` re-seals whatever bytes are on "
                "disk (the drift returns); for a clean sidecar, remove "
                "`runtimes/<sha>` first so activation rebuilds it, or "
                f"activate a different sha -- then {rerun}",
            )
        try:
            captured = self._anchors.capture(
                replacing=None if anchor is None else anchor.anchor_id,
                cell_id=plan.cell_id,
                profile_alias=plan.profile_alias,
                entry_path=active_entry,
                package_root=active_entry.parents[2],
                channel_entry=CHANNEL_ENTRY,
                launch_argv_template=plan.claude_argv,
                workspace_uuid=plan.workspace_uuid,
                surface_uuid=plan.surface_uuid,
                session_id=plan.session_id,
                prompt_pattern=APPROVED_PROMPT_PATTERN,
            )
        except Exception as error:  # named refusal below
            self._refuse(
                "runtime_entry_unusable",
                f"the active runtime's sidecar entry {str(active_entry)!r} could "
                f"not be anchored ({str(error)[:300]})",
                f"`{_CLI} runtime-activate`, then {rerun}",
            )
        self._journal(
            plan,
            "channel_restore.anchor_recaptured",
            f"{why}; {None if anchor is None else anchor.anchor_id} -> "
            f"{captured.anchor_id}",
        )
        return captured

    def _regenerate_and_compose(self) -> str | None:
        """Called by the restart machinery AFTER its exclusive claim. Any
        refusal is kept in ``_compose_refusal`` and ``run`` raises it
        under its own name; the restart only sees ``None`` and relaunches
        nothing."""

        plan = self._plan
        if plan is None:
            return None
        try:
            return self._compose_under_claim(plan)
        except RestoreChannelRefused as refusal:
            # Journaled once, as ``channel_restore.refused``, by ``run``.
            self._compose_refusal = refusal
            return None

    def _compose_under_claim(self, plan: _Plan) -> str:
        rerun = f"`{self._rerun(plan.project_key, plan.session_id)}`"
        drift = self._binding_drift(plan)
        if drift is not None:
            self._refuse("binding_changed", drift, rerun)
        active_entry = Path(self._launcher.sidecar_entry)
        anchor = self._settle_anchor(plan, active_entry)
        self._anchor_after = anchor
        regenerate = f"`{_CLI} runtime-activate`, then {rerun}"
        try:
            written = self._launcher.generate(
                project_key=plan.project_key,
                cell_id=plan.cell_id,
                session_id=plan.session_id,
                profile_alias=plan.profile_alias,
                generation=plan.surface_generation,
            )
            document = json.loads(Path(written).read_text(encoding="utf-8"))
        except (OSError, ValueError) as error:
            self._refuse("regeneration_failed", str(error), regenerate)
        mismatch = config_matches(
            document,
            state_dir=self._state_dir,
            project_key=plan.project_key,
            cell_id=plan.cell_id,
            session_id=plan.session_id,
            profile_alias=plan.profile_alias,
            surface_generation=plan.surface_generation,
            canonical_entry_path=anchor.canonical_entry_path,
            capability_path=self._capabilities.path_for(plan.session_id),
        )
        if Path(written) != plan.config_path or mismatch is not None:
            self._refuse(
                "regeneration_failed",
                mismatch or f"generator wrote {str(written)!r}",
                regenerate,
            )
        # INFRA-394 (Reviewer correction, packet 1): the config and the
        # command are checked as a PAIR. Claude Code resolves
        # ``server:<name>`` by the config's ``mcpServers`` KEY, so a
        # config keyed ``harness-control`` respawned by a command that
        # loads ``server:hermes-control`` would come up with no control
        # channel. Proved immediately before the respawn.
        loaded = loaded_control_server_name(plan.resume_command)
        sole = sole_control_server(document.get("mcpServers"))
        if sole is None or loaded is None or sole[0] != loaded:
            self._refuse(
                "regeneration_failed",
                "the regenerated config declares "
                f"{None if sole is None else sole[0]!r} but the respawn command "
                f"loads {loaded!r}",
                regenerate,
            )
        self._journal(plan, "channel_restore.config_regenerated", "regenerated")
        return plan.resume_command

    async def _read_planned_workspace(self, _ref: object) -> None:
        """cmux's process accounting for the planned workspace, read
        under the claim for :meth:`_final_seat_check`. A read that fails
        refuses: the seat cannot be re-proved, so nothing is killed."""

        plan = self._plan
        self._final_surfaces = ()
        if plan is None:
            return
        try:
            self._final_surfaces = tuple(
                await self._port.workspace_processes(plan.workspace_uuid)
            )
        except CmuxError as error:
            self._refuse(
                "cmux_unavailable",
                f"cmux could not list workspace {plan.workspace_uuid!r} under the "
                f"restart claim ({error}), so the seat cannot be re-proved",
                self._cmux_clear(plan.project_key, plan.session_id),
            )

    def _seat_moved(self, plan: _Plan) -> str | None:
        """Why the seat is no longer exactly the one planned: the only
        live root for the session must still be the planned pid, and cmux
        must still attribute it to the planned surface (critique of
        63e78032: the plan was proved once, before the claim)."""

        try:
            root = self._root_probe(plan.session_id)
        except Exception as error:  # unprovable is moved
            return f"the session's live root could not be read ({error})"
        if root is True:
            return (
                f"more than one live claude now resumes session {plan.session_id!r}"
            )
        pid = getattr(root, "pid", None)
        if root is None or pid is None:
            return f"no live claude resumes session {plan.session_id!r} any more"
        if int(pid) != plan.incumbent_pid:
            return (
                f"session {plan.session_id!r} now runs as pid {pid}, not the "
                f"planned pid {plan.incumbent_pid}"
            )
        owned = surface_owned_pids(self._final_surfaces, surface_uuid=plan.surface_uuid)
        if not surface_owns_process(root, owned):
            return (
                f"cmux no longer attributes pid {pid} to surface "
                f"{plan.surface_uuid!r} (it holds pids {sorted(owned)})"
            )
        return None

    def _final_seat_check(self, _ref: object) -> None:
        plan = self._plan
        if plan is None:
            self._refuse("binding_changed", "the restore plan is missing")
        rerun = f"`{self._rerun(plan.project_key, plan.session_id)}`"
        drift = self._binding_drift(plan)
        if (
            drift is None
            and self._rehome
            and custody_snapshot(self._database, plan.cell_id) != plan.rehome_custody
        ):
            drift = "rehome_custody changed under the claim"
        if drift is not None:
            self._refuse("binding_changed", drift, rerun)
        moved = self._seat_moved(plan)
        if moved is not None:
            self._refuse("seat_moved", moved, rerun)

    def _journal(self, plan: _Plan, event_type: str, detail: str) -> None:
        with self._database.transaction() as connection:
            self._events.append(
                connection,
                EventInput(
                    event_type=event_type,
                    aggregate_type="project_cell",
                    aggregate_id=plan.cell_id,
                    payload={
                        "session_id": plan.session_id,
                        "config_path": str(plan.config_path),
                        "surface_generation": plan.surface_generation,
                        "worker_generation": plan.worker_generation,
                        "detail": detail,
                    },
                ),
            )

    # -- the dialog gate ------------------------------------------------------

    def _frozen_identity_drift(self, plan: _Plan) -> str | None:
        """The watcher and its one Enter are bound to the seat this
        restore relaunched: the same binding at the same surface, and the
        anchor this restore settled. Nothing else is re-proved."""

        drift = self._binding_drift(plan)
        if drift is not None:
            return drift
        anchor = self._anchors.active_for_cell(plan.cell_id)
        if anchor is None or (
            self._anchor_after is not None
            and anchor.anchor_id != self._anchor_after.anchor_id
        ):
            return "the active trust anchor changed after the respawn"
        return None

    async def _surface_attribution(self) -> tuple[object, ...]:
        """cmux's process accounting for the relaunched surface's
        workspace -- the awaitable phase of :class:`_SeatReadiness`, run
        under the gate's remaining shared budget."""

        plan = self._plan
        if plan is None:
            return ()
        return tuple(await self._port.workspace_processes(plan.workspace_uuid))

    def _seat_process_ready(self, surfaces: Iterable[object] = ()) -> bool:
        """The relaunched seat is in the process table: one live claude
        root resumes the session, it is not the incumbent, and cmux
        attributes it to the relaunched surface."""

        plan = self._plan
        if plan is None:
            return False
        try:
            root = self._root_probe(plan.session_id)
        except Exception:  # not ready
            return False
        pid = getattr(root, "pid", None)
        if root is True or pid is None or int(pid) == plan.incumbent_pid:
            return False
        return surface_owns_process(
            root, surface_owned_pids(surfaces, surface_uuid=plan.surface_uuid)
        )

    def _require_frozen_identity(self) -> None:
        plan = self._plan
        if plan is None:
            raise TrustWatchIdentityDrift("the restore is no longer active")
        drift = self._frozen_identity_drift(plan)
        if drift is not None:
            raise TrustWatchIdentityDrift(drift)

    def _start_trust_confirm(self) -> None:
        plan = self._plan
        if self._confirmer is None or plan is None:
            return
        drift = self._frozen_identity_drift(plan)
        if drift is not None:
            self._watch_refusal = TrustWatch(outcome="identity_drift", error=drift)
            return
        binding = self._bindings.active_lead(plan.cell_id)
        assert binding is not None
        self._confirm_task = asyncio.get_running_loop().create_task(
            self._confirmer.confirm_seat(
                binding,
                wait_seconds=self._watch_wait_seconds,
                allow_rebind=False,
                effect_guard=self._require_frozen_identity,
                ready=_SeatReadiness(self),
            )
        )

    async def _settle_trust_watch(self) -> TrustWatch:
        """Join the watcher on EVERY exit from the restart. A watcher
        still pending when the restart's window closes is cancelled and
        joined; cancellation only lands at the watcher's own awaits, so
        nothing here presses a key."""

        task, self._confirm_task = self._confirm_task, None
        refusal, self._watch_refusal = self._watch_refusal, None
        if task is None:
            watch = refusal or TrustWatch(outcome="not_started")
        else:
            if not task.done():
                task.cancel()
            try:
                verdict = await task
            except asyncio.CancelledError:
                if not task.cancelled():
                    raise
                watch = TrustWatch(outcome="cancelled")
            except TrustWatchExpired as error:
                watch = TrustWatch(outcome="expired", error=str(error)[:400])
            except TrustWatchRefused as error:
                watch = TrustWatch(outcome="identity_drift", error=str(error)[:400])
            except Exception as error:  # reported explicitly
                watch = TrustWatch(
                    outcome="failed",
                    error=f"{type(error).__name__}: {str(error)[:400]}",
                )
            else:
                if verdict is None:
                    watch = TrustWatch(outcome="absent")
                else:
                    watch = TrustWatch(
                        outcome="confirmed" if verdict.confirmed else "refused",
                        verdict=verdict,
                    )
        self.last_trust_watch = watch
        return watch

    # -- the one entry point ------------------------------------------------

    # -- relink: a live seat's own binding, no respawn (INFRA-577) -------

    def _pending_relink(
        self, binding: CmuxBinding, root: ProcessCandidate
    ) -> ChannelRelinked | None:
        """The relink this active binding is still waiting on: its newest
        ``relinked`` event names this generation, this surface and the
        live root's pid, and the newest registration is still the one
        the relink proved against (no re-registration since).

        The wait is bounded: a relink older than
        :data:`RELINK_PENDING_SECONDS`, or one after which a
        ``channel_restore`` refusal was journaled for the cell or the
        hub published a ``channel.blocked`` receipt for the seat, is no
        longer pending -- the rerun is an ordinary restore."""

        row = self._database.execute(
            "SELECT sequence, occurred_at, payload_json FROM events "
            "WHERE event_type = ? "
            "AND aggregate_type = 'cmux_binding' AND aggregate_id = ? "
            "ORDER BY sequence DESC LIMIT 1",
            (RELINKED_EVENT, binding.binding_id),
        ).fetchone()
        if row is None:
            return None
        try:
            relinked_at = datetime.fromisoformat(str(row["occurred_at"]))
        except ValueError:
            return None
        if relinked_at.tzinfo is None:
            relinked_at = relinked_at.replace(tzinfo=UTC)
        if (self._now() - relinked_at).total_seconds() > RELINK_PENDING_SECONDS:
            return None
        refused_since = self._database.execute(
            "SELECT 1 FROM events WHERE event_type = 'channel_restore.refused' "
            "AND aggregate_type = 'project_cell' AND aggregate_id = ? "
            "AND sequence > ? LIMIT 1",
            (binding.cell_id, int(row["sequence"])),
        ).fetchone()
        blocked_since = self._database.execute(
            "SELECT 1 FROM control_operations WHERE kind = 'channel.blocked' "
            "AND cell_id = ? AND session_id = ? AND created_at > ? LIMIT 1",
            (binding.cell_id, binding.session_id, str(row["occurred_at"])),
        ).fetchone()
        if refused_since is not None or blocked_since is not None:
            return None
        payload = json.loads(str(row["payload_json"]))
        registration = self._bindings.newest_registration(binding)
        if (
            registration is None
            or str(registration["registration_id"])
            != str(payload.get("registration_id"))
            or payload.get("seat_pid") != getattr(root, "pid", None)
            or payload.get("generation") != binding.generation
            or not _same_ref(
                CmuxSurfaceRef(
                    workspace_uuid=str(payload.get("workspace_uuid")),
                    surface_uuid=str(payload.get("surface_uuid")),
                ),
                binding.ref,
            )
        ):
            return None
        return ChannelRelinked(
            cell_id=str(binding.cell_id),
            session_id=str(binding.session_id),
            binding_id=binding.binding_id,
            lane_role=binding.lane_role,
            generation=binding.generation,
            seat_pid=int(payload["seat_pid"]),
            previous_state=str(payload.get("previous_state")),
            workspace_uuid=binding.workspace_uuid,
            surface_uuid=binding.surface_uuid,
            registration_id=None,
        )

    async def _await_registration(
        self, binding: CmuxBinding, *, wait_seconds: int
    ) -> str | None:
        """The seat's own re-registration at this binding's generation,
        polled for up to ``wait_seconds``; ``None`` when it did not land.
        Reads only."""

        attempts = max(1, int(wait_seconds / RELINK_POLL_SECONDS))
        for attempt in range(attempts + 1):
            status = channel_registration_status(
                self._database,
                cell_id=str(binding.cell_id),
                session_id=str(binding.session_id),
            )
            if status.active and status.generation == binding.generation:
                return status.registration_id
            if attempt < attempts:
                await self._sleep(RELINK_POLL_SECONDS)
        return None

    async def relink(
        self, binding_id: str, *, wait_seconds: int = 60
    ) -> ChannelRelinked | ChannelAlreadyActive:
        """Re-activate a ``stale``/``lost`` lead binding -- a Builder's or
        a Reviewer seat's -- whose session is still running, at the
        surface it runs in now, and wait for its sidecar to register
        again. Never respawns. See the module docstring."""

        binding = self._bindings.get(binding_id)
        try:
            return await self._relink(binding, wait_seconds=wait_seconds)
        except RestoreChannelRefused as refusal:
            self._journal_refusal(str(binding.cell_id), refusal)
            raise

    async def _relink(
        self, binding: CmuxBinding, *, wait_seconds: int
    ) -> ChannelRelinked | ChannelAlreadyActive:
        cell_id = str(binding.cell_id)
        session_id = str(binding.session_id)
        project_key = str(binding.project_key)
        rerun = f"`{self._rerun(project_key, session_id)}`"
        reseat = self._reseat_clear(binding)
        if binding.role == "lead" and binding.session_id and binding.state == "active":
            # A replay: the relink already landed. Its registration is
            # either active (nothing to do) or still pending (wait on it,
            # never respawn); any other active binding is not this
            # relink's to touch.
            status = channel_registration_status(
                self._database, cell_id=cell_id, session_id=session_id
            )
            if status.active:
                return ChannelAlreadyActive(
                    cell_id=cell_id,
                    session_id=session_id,
                    registration_id=status.registration_id,
                )
            root = self._live_root(
                cell_id=cell_id, session_id=session_id, reseat=reseat
            )
            pending = self._pending_relink(binding, root)
            if pending is not None:
                return dataclasses.replace(
                    pending,
                    registration_id=await self._await_registration(
                        binding, wait_seconds=wait_seconds
                    ),
                    replay=True,
                )
        if (
            binding.role != "lead"
            or not binding.session_id
            or binding.state not in ("stale", "lost")
        ):
            self._refuse(
                "binding_changed",
                f"binding {binding.binding_id} is {binding.state}, not a "
                "stale or lost lead binding with a session",
                rerun,
            )
        # The live root first: every refusal below names the process to
        # quit when only a new seat clears it (INFRA-577, I3).
        root = self._live_root(cell_id=cell_id, session_id=session_id, reseat=reseat)
        unproven = self._reseat_clear(binding, root)
        if not self._bindings.is_classic(binding.binding_id, session_id):
            self._refuse(
                "seat_unconfirmed",
                f"binding {binding.binding_id} (session {session_id!r}) has no "
                "classic-seat evidence, so no prior channel trust to carry",
                unproven,
            )
        registration = self._bindings.newest_registration(binding)
        if registration is None or registration["seat_pid"] is None:
            self._refuse(
                "seat_unconfirmed",
                f"session {session_id!r} never registered a seat pid for cell "
                f"{cell_id!r}, so its live process cannot be proven to be the seat",
                unproven,
            )
        if not registration_proves_seat(
            registration,
            binding,
            seat_pid=root.pid,
            seat_started=root.create_time,
        ):
            self._refuse(
                "seat_unconfirmed",
                f"the live claude root of session {session_id!r} (pid {root.pid}) "
                "is not the seat the binding's last registration recorded (seat "
                f"pid {registration['seat_pid']}, generation "
                f"{registration['generation']}, registered "
                f"{registration['connected_at']}; binding generation "
                f"{binding.generation})",
                unproven,
            )
        target = await self._live_surface(binding, root, reseat=unproven)
        try:
            relinked = self._bindings.relink_live_seat(
                binding.binding_id,
                target,
                seat_pid=int(root.pid),
                seat_started=root.create_time,
                reason=f"{self._command_name}: the live seat runs in this surface",
            )
        except CmuxSurfaceHeld as error:
            self._refuse(
                "surface_held",
                f"session {session_id!r} (pid {root.pid}) was found in a "
                f"surface another seat holds: {error}",
                f"quit {_process_label(root)} ({_kill_after_check(root)}), "
                f"then {reseat}",
            )
        except CmuxBindingConflict as error:
            self._refuse("binding_changed", str(error), rerun)
        return ChannelRelinked(
            cell_id=cell_id,
            session_id=session_id,
            binding_id=relinked.binding_id,
            lane_role=relinked.lane_role,
            generation=relinked.generation,
            seat_pid=int(root.pid),
            previous_state=binding.state,
            workspace_uuid=relinked.workspace_uuid,
            surface_uuid=relinked.surface_uuid,
            registration_id=await self._await_registration(
                relinked, wait_seconds=wait_seconds
            ),
        )

    async def _follow(
        self, binding: CmuxBinding, root: ProcessCandidate, *, reseat: str
    ) -> CmuxBinding:
        """Point the active ``binding`` at the surface ``root`` runs in
        now (``follow_live_surface``), refusing with a typed clear when
        it cannot be found or is another seat's. The binding's own
        surface is recorded as attributed again."""

        session_id = str(binding.session_id)
        target = await self._live_surface(binding, root, reseat=reseat)
        if _same_ref(target, binding.ref):
            self._bindings.note_surface_attributed(
                binding.binding_id,
                reason=f"{self._command_name}: the session runs in its surface",
            )
            return binding
        try:
            return self._bindings.follow_live_surface(
                binding.binding_id,
                target,
                reason=f"{self._command_name}: the session runs in this surface",
            )
        except CmuxSurfaceHeld as error:
            # Critique B1, check 2: the session was found inside
            # another seat's surface; that seat is never respawned.
            self._refuse(
                "surface_held",
                f"session {session_id!r} (pid {root.pid}) was found in a "
                f"surface another seat holds: {error}",
                f"quit {_process_label(root)} ({_kill_after_check(root)}), "
                f"then {reseat}",
            )
        except CmuxBindingConflict as error:
            self._refuse(
                "binding_changed",
                str(error),
                f"`{self._rerun(str(binding.project_key), session_id)}`",
            )
        raise AssertionError("unreachable")

    async def run(
        self, cell_id: str, *, wait_seconds: int = 60
    ) -> RestoreChannelReport | ChannelAlreadyActive | ChannelRelinked:
        try:
            return await self._run(cell_id, wait_seconds=wait_seconds)
        except RestoreChannelRefused as refusal:
            self._journal_refusal(cell_id, refusal)
            raise

    async def _run(
        self, cell_id: str, *, wait_seconds: int
    ) -> RestoreChannelReport | ChannelAlreadyActive | ChannelRelinked:
        self._plan = None
        self._anchor_after = None
        self._compose_refusal = None
        self._confirm_task = None
        self._watch_refusal = None
        self._watch_wait_seconds = int(wait_seconds)
        binding = self._bindings.active_lead(cell_id)
        if binding is None or not binding.session_id or not binding.project_key:
            self._refuse(
                "no_active_lead",
                f"no active lead binding with a session for cell {cell_id!r}",
                f"`{_CLI} rotate-lead --cell {cell_id}`",
            )
        assert binding is not None and binding.session_id is not None
        session_id = str(binding.session_id)
        reseat = self._reseat_clear(binding)
        status = channel_registration_status(
            self._database, cell_id=cell_id, session_id=session_id
        )
        if status.active:
            # INFRA-577: a restart kept this live seat's binding active
            # on a surface that is gone (``board`` fences it): point it
            # at the surface the seat runs in now. Nothing is respawned.
            followed = None
            if binding.binding_id in {
                str(row["binding_id"])
                for row in unattributed_live_bindings(self._database)
            }:
                binding = await self._follow(
                    binding,
                    self._live_root(
                        cell_id=cell_id, session_id=session_id, reseat=reseat
                    ),
                    reseat=reseat,
                )
                followed = binding.surface_uuid
            return ChannelAlreadyActive(
                cell_id=cell_id,
                session_id=session_id,
                registration_id=status.registration_id,
                followed_surface_uuid=followed,
            )
        root = self._live_root(cell_id=cell_id, session_id=session_id, reseat=reseat)
        pending = None if self._rehome else self._pending_relink(binding, root)
        if pending is not None:
            # INFRA-577: a rerun of a relink whose re-registration has not
            # landed yet waits for it; respawning would restart a seat
            # that was just proven live.
            return dataclasses.replace(
                pending,
                registration_id=await self._await_registration(
                    binding, wait_seconds=wait_seconds
                ),
                replay=True,
            )
        binding = await self._follow(binding, root, reseat=reseat)
        plan = self._plan_launch(
            binding,
            incumbent_pid=int(root.pid),
            reseat=self._reseat_clear(binding, root),
        )
        self._plan = plan
        try:
            report = await self._restart.run(cell_id, wait_seconds=wait_seconds)
        except RestartRefused as error:
            if self._compose_refusal is not None:
                raise self._compose_refusal from error
            raise RestoreChannelRefused(
                error.reason,
                error.detail,
                self._restart_clear(error.reason, plan),
            ) from error
        finally:
            self._plan = None
            watch = await self._settle_trust_watch()
            if watch.outcome == "failed":
                self._journal(
                    plan, "channel_restore.trust_confirm_failed", str(watch.error)
                )
            elif watch.outcome in {"expired", "identity_drift"}:
                self._journal(
                    plan,
                    "channel_restore.trust_watch_refused",
                    f"{watch.outcome}: {watch.error}",
                )
        verdict = watch.verdict
        entry = (
            self._anchor_after.canonical_entry_path
            if self._anchor_after is not None
            else str(self._launcher.sidecar_entry)
        )
        sidecar_unique: bool | None = None
        if report.verified and report.verified_seat_pid is not None:
            try:
                after = list(self._processes())
            except Exception:  # proves nothing
                after = []
            children = _sidecar_children(
                after,
                canonical_entry_path=entry,
                session_id=session_id,
                seat_pid=int(report.verified_seat_pid),
            )
            sidecar_unique = (
                len(children) == 1
                and report.verified_peer_pid is not None
                and int(children[0].pid) == int(report.verified_peer_pid)
            )
        return RestoreChannelReport(
            restart=report,
            sidecar_unique=sidecar_unique,
            trust_confirmed=None if verdict is None else verdict.confirmed,
            trust_receipt_operation_id=(
                None if verdict is None else verdict.receipt_operation_id
            ),
            trust_first_failure=None if verdict is None else verdict.first_failure,
            trust_watch_outcome=watch.outcome,
            trust_confirm_error=watch.error,
            canonical_entry_path=entry,
            config_path=str(plan.config_path),
            surface_generation=plan.surface_generation,
            worker_generation=plan.worker_generation,
            resume_command=plan.resume_command,
            workspace_uuid=plan.workspace_uuid,
            surface_uuid=plan.surface_uuid,
        )
