"""``adopt-hooks``: the supported transition for a HEALTHY, not-yet-
adopted managed classic lead (INFRA-291, reviewer correction packet 4).

``lane_intent.py``'s ``recover-existing`` resolution names
``restart-stalled-lead`` only for a genuinely, corroborated-stalled
Seat -- its own corroborated-stall guard refuses (``not_stalled``) a
healthy one outright, and correctly so: a healthy Seat is not
malfunctioning, it simply has never been PROVEN to be running the
merged managed hook registration (see ``hook_adoption.py``). Before
this module, a healthy-not-adopted Seat had NO supported transition at
all -- ``lane_intent.py`` recommended the one operation guaranteed to
refuse it.

:class:`AdoptHooks` closes that gap by reusing
:class:`hermes_orchestrator.lead_restart.RestartStalledLead`'s EXACT
child-first claim, lease, resume-read/validate, respawn, and
reconnect-verification machinery -- configured with
``require_stalled=False`` (the corroborated-stall check is INVERTED:
it refuses a Seat the detector DOES corroborate stalled, since that
one must go through ``restart-stalled-lead`` instead) -- so every
safety guard restart-stalled-lead applies is preserved verbatim, never
weakened, for this transition too. On top of that shared machinery,
this module adds the two preconditions specific to "adopt hooks for an
already-healthy Seat":

    * already adopted -- refuses ``already_adopted`` (nothing to do,
      never a destructive no-op respawn); and
    * the managed settings.json itself does not verify -- refuses
      ``settings_invalid`` (the operator must run ``hooks-install``
      first; a relaunch of a structurally broken settings file can
      never fix it).

A successful, causally-verified respawn durably records its own
``managed_launches`` row (via ``lead_restart.RestartStalledLead``'s
``managed_launch_recorder`` -- the SAME production factory
``restart-stalled-lead`` itself uses) before reading adoption back, so
``AdoptHooksReport.hooks_adopted`` reflects genuine causal proof for
THIS exact respawn, never an inherited claim from before.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from datetime import datetime

from hermes_orchestrator import command_names
from hermes_orchestrator.cmux import CmuxControlPort
from hermes_orchestrator.cmux_surfaces import CmuxSurfaceBindings
from hermes_orchestrator.db import Database
from hermes_orchestrator.hook_adoption import SETTINGS_INVALID
from hermes_orchestrator.lead_restart import (
    EvidenceSource,
    HookAdoptionProbe,
    ManagedLaunchEvidenceBuilder,
    ManagedLaunchRecorder,
    RestartRefused,
    RestartReport,
    RestartStalledLead,
    ResumeReader,
    RootProbe,
)

#: The closed set of reasons :class:`AdoptHooksRefused` can carry.
#: ``seat_is_stalled`` and every reason from ``children_active``
#: onward are exactly ``lead_restart.REFUSAL_REASONS``' own -- reused
#: verbatim (never reimplemented) from the shared
#: ``RestartStalledLead`` machinery this operation configures.
ADOPT_HOOKS_REFUSAL_REASONS = (
    "no_active_lead",
    "already_adopted",
    "settings_invalid",
    "seat_is_stalled",
    "children_active",
    "restart_in_progress",
    "resume_command_unreadable",
    "resume_command_missing",
    "resume_command_invalid",
    "claim_lost",
    # INFRA-330: inherited verbatim from ``lead_restart.REFUSAL_REASONS``
    # -- ``AdoptHooks`` shares ``RestartStalledLead``'s exact respawn
    # call and its gate (checked immediately before that respawn), so a
    # durably wound-down/off/blocked/resuming system refuses this
    # relaunch the same way, with the same reason and detail.
    "system_held",
    # INFRA-587: inherited from ``lead_restart.REFUSAL_REASONS`` -- a
    # granted cell whose stored command cannot carry its wrapper.
    "grant_pending_relaunch",
)


class AdoptHooksRefused(RuntimeError):
    """One ordered precondition failed; nothing was terminated.

    ``reason`` is one of :data:`ADOPT_HOOKS_REFUSAL_REASONS`.
    """

    def __init__(self, reason: str, detail: str) -> None:
        self.reason = reason
        self.detail = detail
        super().__init__(f"adopt-hooks refused ({reason}): {detail}")


def adopt_hooks_command(project_key: str, session_id: str) -> list[str]:
    """The argv of the CLI subcommand this transition names as its own
    ``next_command``: named here so a caller (e.g. ``lane_intent``) can
    cite it without hardcoding the CLI's own flag names."""

    return [
        command_names.CLI_LAUNCHER,
        "adopt-hooks",
        "--project",
        project_key,
        "--session",
        session_id,
    ]


class AdoptHooks:
    """Causally-verified relaunch for a HEALTHY, not-yet-adopted
    managed Seat -- see the module docstring for the exact contract."""

    def __init__(
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
        port: CmuxControlPort,
        *,
        evidence_source: EvidenceSource,
        children: object,
        resume_reader: ResumeReader,
        root_probe: RootProbe,
        now: Callable[[], datetime],
        sleep: Callable[[float], Awaitable[None]],
        hook_adoption_probe: HookAdoptionProbe,
        managed_launch_recorder: ManagedLaunchRecorder | None = None,
        managed_launch_evidence: ManagedLaunchEvidenceBuilder | None = None,
        lease_seconds: float = 60.0,
        renewal_interval_seconds: float = 15.0,
        seat_credential_prefix: Callable[[str], tuple[str, ...] | None] | None = None,
    ) -> None:
        self._bindings = bindings
        self._hook_adoption_probe = hook_adoption_probe
        # ``children``/``LeadChildTracker`` is typed loosely here
        # (``object``) purely to avoid an import cycle with
        # ``lead_children`` at module load time; ``RestartStalledLead``
        # itself pins the real type.
        self._restart = RestartStalledLead(
            database,
            bindings,
            port,
            evidence_source=evidence_source,
            children=children,  # type: ignore[arg-type]
            resume_reader=resume_reader,
            root_probe=root_probe,
            now=now,
            sleep=sleep,
            lease_seconds=lease_seconds,
            renewal_interval_seconds=renewal_interval_seconds,
            hook_adoption_probe=hook_adoption_probe,
            require_stalled=False,
            managed_launch_recorder=managed_launch_recorder,
            managed_launch_evidence=managed_launch_evidence,
            seat_credential_prefix=seat_credential_prefix,
        )

    async def run(self, cell_id: str, *, wait_seconds: int = 60) -> RestartReport:
        binding = self._bindings.active_lead(cell_id)
        if binding is None or not binding.session_id or not binding.project_key:
            raise AdoptHooksRefused(
                "no_active_lead",
                f"no active lead binding with a session for cell {cell_id!r}",
            )
        # Reviewer correction (packet 4): the two preconditions
        # specific to THIS transition, checked before anything else --
        # neither a claim nor a child-safety check is ever taken for a
        # refusal decided here.
        state = self._hook_adoption_probe(binding.project_key, binding.session_id)
        if state.adopted:
            raise AdoptHooksRefused(
                "already_adopted",
                "hooks are already adopted for this Seat; nothing to do",
            )
        if state.reason == SETTINGS_INVALID:
            raise AdoptHooksRefused(
                "settings_invalid",
                "the managed settings.json does not verify "
                f"({state.settings_diagnostics!r}); run hooks-install first "
                "-- a relaunch cannot repair a structurally broken "
                "settings file",
            )
        try:
            return await self._restart.run(cell_id, wait_seconds=wait_seconds)
        except RestartRefused as error:
            raise AdoptHooksRefused(error.reason, error.detail) from error
