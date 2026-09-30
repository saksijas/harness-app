"""Fail-closed install/uninstall/status command plans for generated services."""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import subprocess
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Literal, Protocol

from hermes_orchestrator.deploy.launchd import (
    BOOTSTRAP_FILENAME,
    HARNESS_FILENAME,
    ServiceSpec,
    render_newsyslog_conf,
    render_plist,
    standard_inventory,
)
from hermes_orchestrator.deploy.tailscale import (
    UnsafeTailscaleState,
    funnel_status_argv,
    serve_enable_argv,
    serve_reset_argv,
    serve_status_argv,
    verify_serve_status,
)

_COMMAND_TIMEOUT_SECONDS = 30.0
# `tailscale funnel status` may only report an empty or unconfigured state;
# anything else is treated as uncertain and refuses fail-closed.
_FUNNEL_OFF_MARKERS = frozenset({"", "no serve config"})
# `launchctl error 113` is the documented "Could not find specified service"
# outcome; it is the only nonzero code accepted as proven absence.
_LAUNCHCTL_NOT_FOUND_RETURNCODE = 113
# Terminal journal states need no recovery; everything else is an unresolved
# ownership claim from a prior attempt.
_TERMINAL_JOURNAL_STATES = frozenset({"unapplied", "compensated", "installed"})
# The one journal code no CommandStep carries: derived log-ownership
# entries recorded by execute_plan on terminal success (see
# CommandStep.derived_resources).
DERIVED_LOG_CODE = "mutate_install_log"
_JOURNAL_STATES = frozenset({"claimed", "applied", "residual"}) | (
    _TERMINAL_JOURNAL_STATES
)
# Existence probes whose per-resource outcome execute_plan records so a
# later step guarded_by this code can be skipped on proven absence.
_EXISTENCE_PROBE_CODES = frozenset(
    {
        "probe_bootstrap_exists",
        "probe_harness_exists",
        "probe_plist_exists",
        "probe_label_state",
        "probe_log_exists",
    }
)
# Sol correction a2dcdd61, packet 4: the two owning-fleet launcher mutate
# codes whose paired probe (``probe_bootstrap_state``/``probe_harness_state``)
# accepts EITHER absence OR presence with the exact rendered identity --
# unlike every other mutate step in this module, whose paired probe only
# ever proceeds from proven absence. A launcher mutation of these codes may
# therefore be a content-idempotent reinstall over an already-identical
# preexisting file, so compensating it can never unconditionally ``rm`` the
# path: see ``_journal_record``'s ``launcher_pre_existing`` and
# ``_compensate``/``_recover_prior_attempt``'s use of the journaled
# ``pre_existing`` evidence.
_LAUNCHER_MUTATE_CODES = frozenset(
    {"mutate_install_bootstrap", "mutate_install_harness"}
)
# The paired probe code for each launcher mutate code above, whose argv's
# last element is the exact same path as the mutate step's own ``resource``.
_LAUNCHER_PROBE_CODES = frozenset({"probe_bootstrap_state", "probe_harness_state"})


@dataclass(frozen=True, slots=True)
class CommandStep:
    """One externally observable command; never executed by planners.

    ``reconcile_argv`` is a read-only post-state probe run when the mutation
    itself fails: rc==0 means the mutation partially applied and must be
    compensated. ``resource`` names what the mutation claims ownership of.

    ``identity`` is the durable identity of the exact content this step
    applies (the SHA-256 digest of the plist bytes), computed purely at plan
    time and persisted into the journal alongside the applied state.
    Recovery re-reads the current identity through ``identity_argv`` and
    compensates only on an exact match; ``identity_source_path`` (loaded
    launchd jobs only) is the plist path the reconcile probe's output must
    reference for the present job to be attributable to this installation.

    ``guarded_by``, paired with ``resource``, names an earlier probe's
    ``code`` in this same plan: when that probe (run against the same
    ``resource``) proved absence, :func:`execute_plan` skips this step
    entirely rather than running it.

    ``journal_identity`` (``probe_label_state``, ``probe_bootstrap_identity``,
    ``probe_plist_identity``, and ``probe_log_exists``) is the install
    journal's persisted identity for this step's ``resource``, i.e. the
    ownership evidence a currently present file, loaded label, or log
    path must be checked against: ``None`` means the journal holds no
    claim over this exact resource at all, which fail-closed
    classification treats as "unowned" rather than as absence — a
    present resource is never removed on path or byte content alone.

    ``derived_resources`` (``mutate_bootstrap`` only) names resources this
    step's success is durable evidence for, but that the step itself
    never creates or touches (a service's stdout/stderr log paths,
    written later by launchd when the job first runs): once the whole
    plan completes, :func:`execute_plan` journals each of them as an
    ``installed`` entry carrying this step's own ``identity``, so a
    later uninstall can prove log ownership from the journal even
    though no install mutation ever wrote to those paths.
    """

    argv: tuple[str, ...]
    kind: Literal["probe", "mutate"]
    code: str
    compensation_argv: tuple[str, ...] | None = None
    compensation_code: str | None = None
    reconcile_argv: tuple[str, ...] | None = None
    reconcile_code: str | None = None
    resource: str | None = None
    identity: str | None = None
    identity_argv: tuple[str, ...] | None = None
    identity_code: str | None = None
    identity_source_path: str | None = None
    guarded_by: str | None = None
    journal_identity: str | None = None
    derived_resources: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class RunResult:
    """Outcome of one command as observed through a runner.

    ``synthesized`` marks a result the runner fabricated because the command
    never produced one (timeout or spawn failure); such a result can prove
    nothing about system state.
    """

    returncode: int
    stdout: str
    stderr: str
    synthesized: bool = False


class CommandRunner(Protocol):
    """Boundary through which every external command is executed."""

    def run(self, argv: Sequence[str], *, timeout: float) -> RunResult: ...


class SubprocessRunner:
    """Real list-argv execution; constructed only behind explicit --execute."""

    def run(self, argv: Sequence[str], *, timeout: float) -> RunResult:
        try:
            completed = subprocess.run(
                list(argv),
                capture_output=True,
                text=True,
                timeout=timeout,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as error:
            return RunResult(
                returncode=1, stdout="", stderr=str(error), synthesized=True
            )
        return RunResult(
            returncode=completed.returncode,
            stdout=completed.stdout,
            stderr=completed.stderr,
        )


@dataclass(frozen=True, slots=True)
class ExecutionReport:
    """Ordered (step code, returncode) records plus the stop disposition.

    ``compensations`` records the rollback commands run after a refusal, in
    the order they ran (reverse completion order of this attempt's
    mutations); any compensation that itself failed is named in
    ``residual_codes`` as unresolved residual state.
    """

    records: tuple[tuple[str, int], ...]
    completed: bool
    refusal_code: str | None
    compensations: tuple[tuple[str, int], ...] = ()
    residual_codes: tuple[str, ...] = ()


def _rendered_plist(rendered_dir: PurePosixPath, spec: ServiceSpec) -> str:
    return str(rendered_dir / f"{spec.label}.plist")


def _installed_plist(launch_agents_dir: PurePosixPath, spec: ServiceSpec) -> str:
    return str(launch_agents_dir / f"{spec.label}.plist")


def plan_install(
    inventory: Sequence[ServiceSpec],
    *,
    rendered_dir: PurePosixPath,
    launch_agents_dir: PurePosixPath,
    uid: int,
    console_port: int,
    bootstrap_target: PurePosixPath | None = None,
    bootstrap_identity: str | None = None,
    manage_serve: bool = True,
    bootstrap_owner: bool = True,
    harness_target: PurePosixPath | None = None,
    harness_identity: str | None = None,
    harness_owner: bool = True,
) -> tuple[CommandStep, ...]:
    """Plan every command this install attempt may run.

    ``manage_serve`` gates only the serve/funnel state probes: tailnet
    exposure belongs exclusively to the standard (unsuffixed) fleet, so a
    secondary fleet installed under a ``label_suffix`` must never own or
    even observe it (``manage_serve=False`` omits ``probe_serve_state_pre``
    and ``probe_funnel_state`` entirely). Every other probe and mutation,
    including ``probe_bootstrap_state``, is unaffected. With the default
    ``True`` the returned plan is byte-identical to a plan built without
    this parameter at all.

    ``bootstrap_owner`` (Sol correction 17db1dc8, packet 2): the shared
    bootstrap launcher at ``bootstrap_target`` is owned by exactly one
    fleet -- the standard fleet -- never by two independent fleet
    journals claiming the same removable resource. With the default
    ``True`` a plan with a ``bootstrap_target`` behaves exactly as before
    (``probe_bootstrap_state`` followed by ``mutate_install_bootstrap``,
    which claims and can (re)install the launcher). With ``False`` (a
    non-owning fleet, e.g. Photon) the plan never installs or claims the
    launcher: it emits only a read-only ``probe_bootstrap_shared`` probe
    proving the launcher already exists with the exact expected content
    -- refusing ``bootstrap_missing`` when it is absent (a non-owning
    fleet has no bootstrap of its own to fall back to installing) and
    ``bootstrap_conflict`` when its content differs -- and never a
    ``mutate`` step, so :func:`expected_ownership_claims` records no
    ownership claim over the bootstrap resource for a non-owning fleet's
    journal at all.

    ``harness_target``/``harness_identity``/``harness_owner`` (INFRA-341)
    mirror the bootstrap parameters above exactly, for the second owned
    launcher installed at ``harness_target`` (``~/.local/bin/harness`` in
    production): an owning fleet's plan proves the launcher absent or
    already exactly its own content (``probe_harness_state``) and then
    (re)installs it (``mutate_install_harness``); a non-owning fleet
    never installs, claims, or removes it, emitting only a read-only
    ``probe_harness_shared`` proof that the launcher another fleet
    installed already exists with the exact expected content. With
    ``harness_target`` left ``None`` (the default) the plan is
    byte-identical to one built without these parameters at all.

    Preflight ordering (Sol correction a2dcdd61, packet 4): both owning-
    fleet launcher probes (``probe_bootstrap_state`` and
    ``probe_harness_state``) run BEFORE either owning-fleet launcher
    mutation (``mutate_install_bootstrap`` and ``mutate_install_harness``)
    -- indeed before every mutate step this function emits. A harness
    conflict discovered by ``probe_harness_state`` therefore refuses
    ``harness_conflict`` with zero commands run against the filesystem or
    launchd, including the bootstrap's own ``cp``: a preexisting bootstrap
    is left byte-for-byte untouched rather than being reinstalled and then
    compensated (removed) once the later harness conflict is discovered.
    A refusal that surfaces only after a launcher mutation DID run (e.g. a
    later plist/label refusal, with both launchers content-idempotently
    reinstalled over identical preexisting bytes) is handled by
    :func:`execute_plan`'s compensation, not by this ordering: compensating
    a content-idempotent reinstall never deletes the path, since doing so
    would strand a launcher that predates this installation entirely --
    see ``_LAUNCHER_MUTATE_CODES`` there.
    """
    del console_port  # serve exposure moved to plan_serve_enable
    steps: list[CommandStep] = []
    if bootstrap_target is not None and bootstrap_identity is None:
        raise ValueError("a bootstrap install requires its plan-time identity")
    if harness_target is not None and harness_identity is None:
        raise ValueError("a harness install requires its plan-time identity")
    for spec in inventory:
        # With a bootstrap in the plan, the entrypoint proof runs the
        # RENDERED bootstrap (the exact bytes about to be installed),
        # so every probe still precedes every mutation.
        entry = (
            str(rendered_dir / BOOTSTRAP_FILENAME)
            if bootstrap_target is not None
            else str(spec.program_arguments[0])
        )
        steps.append(
            CommandStep(
                argv=(entry, spec.entrypoint_subcommand, "--help"),
                kind="probe",
                code="probe_entrypoint",
            )
        )
    for spec in inventory:
        steps.append(
            CommandStep(
                argv=("plutil", "-lint", _rendered_plist(rendered_dir, spec)),
                kind="probe",
                code="probe_plutil_lint",
            )
        )
    # Ownership rule: this attempt may only mutate resources proven ABSENT
    # here; anything pre-existing is unowned and refuses fail-closed.
    for spec in inventory:
        steps.append(
            CommandStep(
                argv=("test", "-e", _installed_plist(launch_agents_dir, spec)),
                kind="probe",
                code="probe_plist_absent",
            )
        )
    for spec in inventory:
        steps.append(
            CommandStep(
                argv=("launchctl", "print", f"gui/{uid}/{spec.label}"),
                kind="probe",
                code="probe_label_absent",
            )
        )
    if manage_serve:
        steps.append(
            CommandStep(serve_status_argv(), kind="probe", code="probe_serve_state_pre")
        )
        steps.append(
            CommandStep(funnel_status_argv(), kind="probe", code="probe_funnel_state")
        )
    # Sol correction a2dcdd61, packet 4: EVERY potentially refusing probe --
    # both launcher probes included -- must run before the first mutate_*
    # step (preflight), so a harness conflict discovered only after the
    # bootstrap step is BOTH probed AND already reinstalled can never
    # happen: the two owning-fleet mutate steps below are appended only
    # once both launcher probes above them have already had their chance
    # to refuse. A late harness conflict therefore performs zero cp/rm/
    # launchctl mutations and leaves a preexisting bootstrap byte-for-byte
    # untouched. With no ``harness_target`` configured this reproduces the
    # prior ordering byte-for-byte (the harness block below is a no-op).
    bootstrap_mutate: CommandStep | None = None
    if bootstrap_target is not None:
        installed_bootstrap = str(bootstrap_target)
        if bootstrap_owner:
            # Content-idempotent ownership: absent installs; present with
            # the exact rendered identity is already ours and reinstalls
            # the same bytes; any other content refuses fail-closed so a
            # failed attempt can never clobber a prior operable bootstrap.
            steps.append(
                CommandStep(
                    argv=("shasum", "-a", "256", installed_bootstrap),
                    kind="probe",
                    code="probe_bootstrap_state",
                    identity=bootstrap_identity,
                )
            )
            bootstrap_mutate = CommandStep(
                argv=(
                    "cp",
                    str(rendered_dir / BOOTSTRAP_FILENAME),
                    installed_bootstrap,
                ),
                kind="mutate",
                code="mutate_install_bootstrap",
                compensation_argv=("rm", installed_bootstrap),
                compensation_code="compensate_remove_bootstrap",
                reconcile_argv=("test", "-e", installed_bootstrap),
                reconcile_code="reconcile_install_bootstrap",
                resource=installed_bootstrap,
                identity=bootstrap_identity,
                identity_argv=("shasum", "-a", "256", installed_bootstrap),
                identity_code="identity_install_bootstrap",
            )
        else:
            # A non-owning fleet (e.g. Photon) never installs, claims, or
            # removes the shared bootstrap launcher -- ownership belongs
            # to the standard fleet alone (Sol correction 17db1dc8). This
            # read-only probe only proves the launcher this fleet's jobs
            # will exec already exists with the exact expected content;
            # it is never a ``mutate`` step, so no journal claim over the
            # bootstrap resource is ever recorded for this fleet.
            steps.append(
                CommandStep(
                    argv=("shasum", "-a", "256", installed_bootstrap),
                    kind="probe",
                    code="probe_bootstrap_shared",
                    identity=bootstrap_identity,
                )
            )
    harness_mutate: CommandStep | None = None
    if harness_target is not None:
        installed_harness = str(harness_target)
        if harness_owner:
            # Mirrors the owning-fleet bootstrap block above exactly:
            # content-idempotent ownership over the second launcher.
            steps.append(
                CommandStep(
                    argv=("shasum", "-a", "256", installed_harness),
                    kind="probe",
                    code="probe_harness_state",
                    identity=harness_identity,
                )
            )
            harness_mutate = CommandStep(
                argv=(
                    "cp",
                    str(rendered_dir / HARNESS_FILENAME),
                    installed_harness,
                ),
                kind="mutate",
                code="mutate_install_harness",
                compensation_argv=("rm", installed_harness),
                compensation_code="compensate_remove_harness",
                reconcile_argv=("test", "-e", installed_harness),
                reconcile_code="reconcile_install_harness",
                resource=installed_harness,
                identity=harness_identity,
                identity_argv=("shasum", "-a", "256", installed_harness),
                identity_code="identity_install_harness",
            )
        else:
            # A non-owning fleet never installs, claims, or removes the
            # harness launcher -- ownership belongs to the standard
            # fleet alone, exactly like the shared bootstrap.
            steps.append(
                CommandStep(
                    argv=("shasum", "-a", "256", installed_harness),
                    kind="probe",
                    code="probe_harness_shared",
                    identity=harness_identity,
                )
            )
    # Both probes above (bootstrap's and harness's) have now had their
    # chance to refuse; only now do their owning-fleet mutations run.
    if bootstrap_mutate is not None:
        steps.append(bootstrap_mutate)
    if harness_mutate is not None:
        steps.append(harness_mutate)
    for spec in inventory:
        installed = _installed_plist(launch_agents_dir, spec)
        # The exact bytes this plan installs are pure renderer output, so
        # their digest is knowable at plan time without any IO; it becomes
        # the durable identity recovery must match before compensating.
        identity = hashlib.sha256(render_plist(spec)).hexdigest()
        steps.append(
            CommandStep(
                argv=("cp", _rendered_plist(rendered_dir, spec), installed),
                kind="mutate",
                code="mutate_install_plist",
                compensation_argv=("rm", installed),
                compensation_code="compensate_remove_plist",
                reconcile_argv=("test", "-e", installed),
                reconcile_code="reconcile_install_plist",
                resource=installed,
                identity=identity,
                identity_argv=("shasum", "-a", "256", installed),
                identity_code="identity_install_plist",
            )
        )
        steps.append(
            CommandStep(
                argv=("launchctl", "bootstrap", f"gui/{uid}", installed),
                kind="mutate",
                code="mutate_bootstrap",
                compensation_argv=(
                    "launchctl",
                    "bootout",
                    f"gui/{uid}/{spec.label}",
                ),
                compensation_code="compensate_bootout",
                reconcile_argv=(
                    "launchctl",
                    "print",
                    f"gui/{uid}/{spec.label}",
                ),
                reconcile_code="reconcile_bootstrap",
                resource=f"gui/{uid}/{spec.label}",
                identity=identity,
                identity_argv=("shasum", "-a", "256", installed),
                identity_code="identity_bootstrap",
                identity_source_path=installed,
                # Durable evidence, recorded only once the whole plan
                # completes, that THIS install is what created the job
                # writing these log paths — the installer itself never
                # creates them (launchd does, on first run).
                derived_resources=tuple(str(path) for path in spec.log_paths),
            )
        )
    return tuple(steps)


def plan_serve_enable(*, console_port: int) -> tuple[CommandStep, ...]:
    """Guarded tailnet-only serve enable; unsafe outcomes self-compensate."""
    return (
        CommandStep(serve_status_argv(), kind="probe", code="probe_serve_state_pre"),
        CommandStep(funnel_status_argv(), kind="probe", code="probe_funnel_state"),
        CommandStep(
            serve_enable_argv(console_port),
            kind="mutate",
            code="mutate_serve_enable",
            compensation_argv=serve_reset_argv(),
            compensation_code="compensate_serve_reset",
        ),
        CommandStep(serve_status_argv(), kind="probe", code="probe_serve_state_post"),
    )


def plan_uninstall(
    inventory: Sequence[ServiceSpec],
    *,
    launch_agents_dir: PurePosixPath,
    uid: int,
    console_port: int,
    rendered_dir: PurePosixPath,
    bootstrap_target: PurePosixPath | None = None,
    bootstrap_identity: str | None = None,
    journal_terminal: bool = True,
    owned_identities: Mapping[str, str] | None = None,
    manage_serve: bool = True,
    bootstrap_owner: bool = True,
    harness_target: PurePosixPath | None = None,
    harness_identity: str | None = None,
    harness_owner: bool = True,
) -> tuple[CommandStep, ...]:
    """Plan a full-reversal uninstall: every probe before every mutation.

    Order: the install journal must be resolved (``journal_terminal``),
    then the bootstrap's ownership is proven (an existence probe followed
    by a content-identity probe, skipped by :func:`execute_plan` once
    existence proves absence); then, per service in reverse start order,
    the property list's existence and content identity are proven, the
    currently loaded label's *ownership* is proven (``probe_label_state``),
    and each of its log paths' *ownership* is proven (``probe_log_exists``)
    — all before a single mutation runs. Only then: serve reset
    (``manage_serve``), each service in reverse start order (bootout,
    remove plist, remove logs), the bootstrap, and finally the journal.

    ``owned_identities`` is the install journal's ``resource -> identity``
    map for this attempt's own ``installed`` entries (``cli`` loads it;
    a missing or unreadable journal means an empty mapping — NO ownership
    evidence, never "terminal and owned"). The journal is the sole
    authority for every removal below: a present resource is removed only
    when the journal names that exact resource with an identity that
    matches both the plan's own rendered identity and the resource's live
    content; missing journal evidence for a present resource always
    refuses rather than removing by path or content match alone.

    The bootstrap's and each plist's content-identity probe
    (``probe_bootstrap_identity``, ``probe_plist_identity``) compares the
    live digest against BOTH the journal's identity for that exact
    resource (``journal_identity``) and the plan's own rendered identity
    (``identity``): a present resource with no journal entry at all
    refuses ``bootstrap_unowned`` / ``plist_unowned``; a present resource
    whose journal identity disagrees with the rendered identity, or whose
    live digest disagrees with either, refuses ``bootstrap_conflict`` /
    ``plist_foreign`` — a stale or foreign journal entry can never
    authorize removal merely because the file on disk happens to match
    today's render.

    ``probe_label_state`` runs ``launchctl print`` for each service's
    label and classifies it the same way install recovery already
    classifies a loaded job's ownership: rc 113 proves the label absent,
    so the paired ``mutate_bootout`` is skipped
    (:attr:`CommandStep.guarded_by`) as a proven-absent owned resource
    rather than run; rc 0 proves the label loaded, and it may be booted
    out only once ALL of the following hold, checked in this order — (1)
    the journal records an identity for this exact ``gui/<uid>/<label>``
    resource at all, or the command refuses ``label_unowned``; (2) the
    loaded job is backed by exactly the owned installed plist path
    (:func:`_job_backed_by`, the same exact-path rule install recovery
    uses), or the command refuses ``label_foreign``; (3) that plist's
    current identity (the same value the paired ``probe_plist_identity``
    step verifies) matches the journaled identity, or the command refuses
    ``plist_foreign``. Any other rc is undecidable and refuses
    ``label_uncertain``. A label is never booted out on presence or
    backing path alone — ownership must be proven from the same journal
    that recorded the install.

    ``probe_log_exists`` (``test -e`` on each service's stdout/stderr log
    path) is the sole gate for ``mutate_remove_log``: an absent log is
    skipped (nothing to remove); a present log is removed only when the
    journal names that exact log path (recorded as a ``derived_resources``
    entry alongside the owning ``mutate_bootstrap`` step — see
    :attr:`CommandStep.derived_resources` and :func:`execute_plan`) with
    an identity matching the same service's already-proven plist
    identity, or the command refuses ``log_unowned``; a journal entry
    whose identity disagrees refuses ``log_foreign``. A log file present
    at the configured path with no journal evidence that this install
    created the job writing it is never deleted by path alone.

    Absence of the bootstrap, a plist, or a log is never a refusal
    (idempotent: nothing left to remove); an uncertain existence or
    identity probe (permission or I/O failure) refuses ``*_uncertain``
    rather than being read as absence; a foreign or modified resource
    refuses ``bootstrap_conflict`` / ``plist_foreign`` / ``log_foreign``.
    ``bootstrap_target`` and ``bootstrap_identity`` are optional together
    (a programming error to pass only one).

    ``manage_serve=False`` omits ``mutate_serve_reset`` entirely — a
    secondary fleet under a ``label_suffix`` must never reset the
    standard fleet's serve state. With every parameter at its default,
    the returned plan is byte-identical to a plan built without any of
    them at all, except for the always-present journal removal.

    ``bootstrap_owner`` (Sol correction 17db1dc8, packet 2): mirrors
    :func:`plan_install`'s parameter of the same name. With the default
    ``True`` a plan with a ``bootstrap_target`` behaves exactly as
    before. With ``False`` (a non-owning fleet, e.g. Photon) the
    bootstrap is entirely out of scope for this uninstall: neither
    ``probe_bootstrap_exists``/``probe_bootstrap_identity`` nor
    ``mutate_remove_bootstrap`` is ever emitted, regardless of whether
    ``bootstrap_target``/``bootstrap_identity`` are given — a non-owning
    fleet's uninstall must never remove the launcher another fleet still
    depends on.

    ``harness_target``/``harness_identity``/``harness_owner`` (INFRA-341)
    mirror the bootstrap parameters above exactly, for the second owned
    launcher: an owning fleet's uninstall proves ownership the same way
    (``probe_harness_exists`` then ``probe_harness_identity``, checked
    against both the journal's recorded identity and this plan's own
    rendered identity) before ``mutate_remove_harness`` may run; a
    non-owning fleet never emits any harness probe or mutation at all.
    """
    del console_port  # reversal always resets serve state entirely
    if bootstrap_target is not None and bootstrap_identity is None:
        raise ValueError("a bootstrap uninstall requires its expected identity")
    if harness_target is not None and harness_identity is None:
        raise ValueError("a harness uninstall requires its expected identity")
    owned = dict(owned_identities) if owned_identities is not None else {}
    steps: list[CommandStep] = []
    if not journal_terminal:
        # A prior attempt's journal still has a non-terminal (claimed,
        # applied, or residual) entry: refuse before touching anything
        # else, the same way a fresh install attempt would.
        steps.append(
            CommandStep(argv=("false",), kind="probe", code="journal_unresolved")
        )
    bootstrap_resource = (
        str(bootstrap_target)
        if bootstrap_target is not None and bootstrap_owner
        else None
    )
    if bootstrap_resource is not None:
        steps.append(
            CommandStep(
                argv=("test", "-e", bootstrap_resource),
                kind="probe",
                code="probe_bootstrap_exists",
                resource=bootstrap_resource,
            )
        )
        steps.append(
            CommandStep(
                argv=("shasum", "-a", "256", bootstrap_resource),
                kind="probe",
                code="probe_bootstrap_identity",
                identity=bootstrap_identity,
                resource=bootstrap_resource,
                guarded_by="probe_bootstrap_exists",
                journal_identity=owned.get(bootstrap_resource),
            )
        )
    harness_resource = (
        str(harness_target) if harness_target is not None and harness_owner else None
    )
    if harness_resource is not None:
        steps.append(
            CommandStep(
                argv=("test", "-e", harness_resource),
                kind="probe",
                code="probe_harness_exists",
                resource=harness_resource,
            )
        )
        steps.append(
            CommandStep(
                argv=("shasum", "-a", "256", harness_resource),
                kind="probe",
                code="probe_harness_identity",
                identity=harness_identity,
                resource=harness_resource,
                guarded_by="probe_harness_exists",
                journal_identity=owned.get(harness_resource),
            )
        )
    plist_paths = {
        spec.label: _installed_plist(launch_agents_dir, spec) for spec in inventory
    }
    label_resources = {spec.label: f"gui/{uid}/{spec.label}" for spec in inventory}
    for spec in reversed(inventory):
        installed = plist_paths[spec.label]
        label_resource = label_resources[spec.label]
        # Pure renderer output, exactly as plan_install derives the
        # identity it persists for mutate_install_plist and mutate_bootstrap.
        identity = hashlib.sha256(render_plist(spec)).hexdigest()
        steps.append(
            CommandStep(
                argv=("test", "-e", installed),
                kind="probe",
                code="probe_plist_exists",
                resource=installed,
            )
        )
        steps.append(
            CommandStep(
                argv=("shasum", "-a", "256", installed),
                kind="probe",
                code="probe_plist_identity",
                identity=identity,
                resource=installed,
                guarded_by="probe_plist_exists",
                journal_identity=owned.get(installed),
            )
        )
        steps.append(
            CommandStep(
                argv=("launchctl", "print", label_resource),
                kind="probe",
                code="probe_label_state",
                resource=label_resource,
                identity=identity,
                identity_source_path=installed,
                journal_identity=owned.get(label_resource),
            )
        )
        for log_path in spec.log_paths:
            log_resource = str(log_path)
            steps.append(
                CommandStep(
                    argv=("test", "-e", log_resource),
                    kind="probe",
                    code="probe_log_exists",
                    resource=log_resource,
                    # The identity that must match: the same plist-content
                    # digest the paired probe_plist_identity step already
                    # proved for this service, journaled as a derived
                    # resource alongside mutate_bootstrap's own record.
                    identity=identity,
                    journal_identity=owned.get(log_resource),
                )
            )
    if manage_serve:
        steps.append(
            CommandStep(serve_reset_argv(), kind="mutate", code="mutate_serve_reset")
        )
    for spec in reversed(inventory):
        installed = plist_paths[spec.label]
        label_resource = label_resources[spec.label]
        steps.append(
            CommandStep(
                argv=("launchctl", "bootout", label_resource),
                kind="mutate",
                code="mutate_bootout",
                resource=label_resource,
                guarded_by="probe_label_state",
            )
        )
        steps.append(
            CommandStep(
                argv=("rm", "-f", installed),
                kind="mutate",
                code="mutate_remove_plist",
                resource=installed,
                guarded_by="probe_plist_exists",
            )
        )
        for log_path in spec.log_paths:
            log_resource = str(log_path)
            steps.append(
                CommandStep(
                    argv=("rm", "-f", log_resource),
                    kind="mutate",
                    code="mutate_remove_log",
                    resource=log_resource,
                    guarded_by="probe_log_exists",
                )
            )
    if bootstrap_resource is not None:
        steps.append(
            CommandStep(
                argv=("rm", "-f", bootstrap_resource),
                kind="mutate",
                code="mutate_remove_bootstrap",
                resource=bootstrap_resource,
                guarded_by="probe_bootstrap_exists",
            )
        )
    if harness_resource is not None:
        steps.append(
            CommandStep(
                argv=("rm", "-f", harness_resource),
                kind="mutate",
                code="mutate_remove_harness",
                resource=harness_resource,
                guarded_by="probe_harness_exists",
            )
        )
    steps.append(
        CommandStep(
            argv=(
                "rm",
                "-f",
                str(PurePosixPath(rendered_dir) / "install-journal.json"),
            ),
            kind="mutate",
            code="mutate_remove_journal",
        )
    )
    return tuple(steps)


def plan_status(
    inventory: Sequence[ServiceSpec],
    *,
    uid: int,
    console_port: int,
    bootstrap_target: PurePosixPath | None = None,
    rendered_dir: PurePosixPath | None = None,
    manage_serve: bool = True,
    bootstrap_owner: bool = True,
    harness_target: PurePosixPath | None = None,
    harness_owner: bool = True,
) -> tuple[CommandStep, ...]:
    """Plan every read-only probe a status check may run.

    ``bootstrap_target`` and ``rendered_dir``, when given, add purely
    informational absence probes (``probe_bootstrap_absent``,
    ``probe_journal_absent``) so a full uninstall can be verified to have
    left no residue; each service's ``probe_log_absent`` pair is always
    present, driven only by the inventory. None of these three codes, nor
    ``probe_service_status``'s ordinary "not loaded" outcome, ever
    refuses — presence or absence is reported, not enforced, exactly like
    ``launchctl print``'s documented not-found code already means "not
    installed" rather than an error. Omitting both optional parameters
    reproduces the exact probe set from before they existed, except for
    the always-present log-absence probes.

    ``manage_serve`` gates only the serve/funnel state probes: tailnet
    exposure is exclusively the standard (unsuffixed) fleet's, so status for
    a secondary fleet installed under a ``label_suffix`` never observes it
    (``manage_serve=False`` omits ``probe_serve_state_pre`` and
    ``probe_funnel_state`` entirely).

    ``bootstrap_owner`` (Sol correction 17db1dc8, packet 2): with the
    default ``True`` a ``bootstrap_target`` status probe is coded
    ``probe_bootstrap_absent`` exactly as before. With ``False`` (a
    non-owning fleet, e.g. Photon) the same read-only existence probe is
    coded ``probe_bootstrap_shared_absent`` instead, so a status report
    can tell a reader the bootstrap is shared infrastructure this fleet
    does not own, never implying this fleet's uninstall would remove it.
    Like every other status probe, neither code ever refuses.

    ``harness_target``/``harness_owner`` (INFRA-341) mirror the bootstrap
    parameters above exactly, for the second owned launcher: an owning
    fleet's read-only existence probe is coded ``probe_harness_absent``;
    a non-owning fleet's is coded ``probe_harness_shared_absent``. Like
    every other status probe, neither code ever refuses.
    """
    del console_port  # status only reads; verification uses the pre-state rule
    steps: list[CommandStep] = [
        CommandStep(
            argv=("launchctl", "print", f"gui/{uid}/{spec.label}"),
            kind="probe",
            code="probe_service_status",
        )
        for spec in inventory
    ]
    if bootstrap_target is not None:
        steps.append(
            CommandStep(
                argv=("shasum", "-a", "256", str(bootstrap_target)),
                kind="probe",
                code=(
                    "probe_bootstrap_absent"
                    if bootstrap_owner
                    else "probe_bootstrap_shared_absent"
                ),
            )
        )
    if harness_target is not None:
        steps.append(
            CommandStep(
                argv=("shasum", "-a", "256", str(harness_target)),
                kind="probe",
                code=(
                    "probe_harness_absent"
                    if harness_owner
                    else "probe_harness_shared_absent"
                ),
            )
        )
    for spec in inventory:
        for log_path in spec.log_paths:
            steps.append(
                CommandStep(
                    argv=("test", "-e", str(log_path)),
                    kind="probe",
                    code="probe_log_absent",
                )
            )
    if rendered_dir is not None:
        steps.append(
            CommandStep(
                argv=(
                    "test",
                    "-e",
                    str(PurePosixPath(rendered_dir) / "install-journal.json"),
                ),
                kind="probe",
                code="probe_journal_absent",
            )
        )
    if manage_serve:
        steps.append(
            CommandStep(serve_status_argv(), kind="probe", code="probe_serve_state_pre")
        )
        steps.append(
            CommandStep(funnel_status_argv(), kind="probe", code="probe_funnel_state")
        )
    return tuple(steps)


def _identity_probe_refusal(
    step: CommandStep, result: RunResult, mismatch_code: str
) -> str | None:
    """Install-time identity classification (``probe_bootstrap_state``).

    This single probe stands in for both existence and identity: a
    nonzero ``shasum`` means nothing is there yet, so an install may
    proceed to write it. An exact digest match against the plan-time
    identity is also ours to (re)install; anything else refuses
    fail-closed and leaves the resource untouched.
    """
    if result.returncode != 0:
        return None
    observed = result.stdout.split()[0] if result.stdout.split() else ""
    if observed == step.identity:
        return None
    return mismatch_code


def _shared_launcher_refusal(
    step: CommandStep, result: RunResult, *, missing_code: str, conflict_code: str
) -> str | None:
    """Install-time classification for a non-owning fleet's shared-launcher
    probe (``probe_bootstrap_shared``, ``probe_harness_shared``).

    Unlike the owning fleet's own identity probe (which may install
    absent bytes), a non-owning fleet (e.g. Photon) has no launcher of
    its own to fall back to installing: an absent or otherwise
    unprovable launcher always refuses ``missing_code`` rather than
    being read as "safe to proceed from". Present with the exact
    plan-time identity is fine; any other content refuses
    ``conflict_code``, the same code the owning fleet's own identity
    probe uses for a foreign or stale launcher.
    """
    observed = _observed_sha256(result)
    if observed is None:
        return missing_code
    if observed != step.identity:
        return conflict_code
    return None


def _shared_bootstrap_refusal(step: CommandStep, result: RunResult) -> str | None:
    """Install-time classification for ``probe_bootstrap_shared``."""
    return _shared_launcher_refusal(
        step,
        result,
        missing_code="bootstrap_missing",
        conflict_code="bootstrap_conflict",
    )


def _owned_identity_refusal(
    step: CommandStep,
    result: RunResult,
    unowned_code: str,
    mismatch_code: str,
    uncertain_code: str,
) -> str | None:
    """Uninstall-time identity classification, run only once existence is
    already proven present (see ``guarded_by``): a nonzero result, a
    synthesized one, or unparseable output is undecidable content, never
    absence, and refuses ``uncertain_code``.

    Presence is never itself ownership evidence: with no journal entry
    for this exact resource (``step.journal_identity is None``) the
    command refuses ``unowned_code`` regardless of what the file
    contains — a byte-identical file at an expected path must never be
    read as "ours" absent a journal claim. Only once the journal *does*
    name this resource is the live digest checked against BOTH the
    journal's own recorded identity and the plan's rendered identity;
    either disagreeing refuses ``mismatch_code``, and only an exact
    three-way match is ever treated as owned.
    """
    observed = _observed_sha256(result)
    if observed is None:
        return uncertain_code
    if step.journal_identity is None:
        return unowned_code
    if observed != step.identity or observed != step.journal_identity:
        return mismatch_code
    return None


def _label_ownership_refusal(step: CommandStep, result: RunResult) -> str | None:
    """Uninstall-time bootout classification for ``probe_label_state``.

    A proven-absent label (``launchctl print`` rc 113) is nothing to
    refuse over — the paired ``mutate_bootout`` is skipped instead via
    ``guarded_by``. A present label may be booted out only once every
    ownership check passes, in this order: the journal must hold an
    identity for this exact label resource at all (``label_unowned``
    otherwise — presence is never itself evidence of ownership); the
    loaded job must be backed by exactly the owned installed plist path
    (``label_foreign`` otherwise, the same exact-path rule install
    recovery already applies via :func:`_job_backed_by`); and that
    plist's current identity (already verified against the plan's own
    render output by the paired ``probe_plist_identity`` step) must
    match what the journal recorded at install (``plist_foreign``
    otherwise). Anything but a documented present/absent code is
    undecidable and refuses ``label_uncertain`` rather than guessing.
    """
    outcome = _classify_absence_probe(step.argv, result)
    if outcome == "absent":
        return None
    if outcome == "uncertain":
        return "label_uncertain"
    if step.journal_identity is None:
        return "label_unowned"
    if step.identity_source_path is not None and not _job_backed_by(
        result.stdout, step.identity_source_path
    ):
        return "label_foreign"
    if step.journal_identity != step.identity:
        return "plist_foreign"
    return None


def _log_ownership_refusal(step: CommandStep, result: RunResult) -> str | None:
    """Uninstall-time classification for ``probe_log_exists``.

    Logs are never content-verifiable (launchd appends to them; there is
    no rendered byte pattern to hash against), so ownership rests solely
    on the install journal's ``derived_resources`` entry for this exact
    log path (see :attr:`CommandStep.derived_resources` and
    :func:`execute_plan`). An absent log (``test -e`` rc 1) is nothing to
    refuse over — the paired ``mutate_remove_log`` is skipped instead via
    ``guarded_by``. A present log may be removed only once the journal
    holds an identity for this exact log resource (``log_unowned``
    otherwise — presence at the configured path is never itself
    evidence) AND that identity matches the same service's
    already-proven plist identity (``log_foreign`` otherwise: a stale or
    foreign journal entry). Anything but a documented present/absent
    outcome is undecidable and refuses ``log_uncertain`` rather than
    guessing.
    """
    outcome = _classify_absence_probe(step.argv, result)
    if outcome == "absent":
        return None
    if outcome == "uncertain":
        return "log_uncertain"
    if step.journal_identity is None:
        return "log_unowned"
    if step.journal_identity != step.identity:
        return "log_foreign"
    return None


def _step_refusal(
    step: CommandStep, result: RunResult, *, console_port: int
) -> str | None:
    if step.code in {"probe_serve_state_pre", "probe_serve_state_post"}:
        raw = result.stdout if result.returncode == 0 else None
        try:
            verify_serve_status(
                raw,
                console_port=console_port,
                allow_absent=step.code == "probe_serve_state_pre",
            )
        except UnsafeTailscaleState as error:
            return error.code
        return None
    if step.code == "probe_funnel_state":
        if result.returncode != 0:
            return "funnel_state_uncertain"
        normalized = result.stdout.strip().lower().rstrip(".")
        if normalized not in _FUNNEL_OFF_MARKERS:
            return "funnel_state_uncertain"
        return None
    if step.code == "probe_bootstrap_state":
        return _identity_probe_refusal(step, result, "bootstrap_conflict")
    if step.code == "probe_bootstrap_shared":
        return _shared_bootstrap_refusal(step, result)
    if step.code == "probe_bootstrap_exists":
        outcome = _classify_absence_probe(step.argv, result)
        return "bootstrap_uncertain" if outcome == "uncertain" else None
    if step.code == "probe_bootstrap_identity":
        return _owned_identity_refusal(
            step,
            result,
            "bootstrap_unowned",
            "bootstrap_conflict",
            "bootstrap_uncertain",
        )
    if step.code == "probe_harness_state":
        return _identity_probe_refusal(step, result, "harness_conflict")
    if step.code == "probe_harness_shared":
        return _shared_launcher_refusal(
            step,
            result,
            missing_code="harness_missing",
            conflict_code="harness_conflict",
        )
    if step.code == "probe_harness_exists":
        outcome = _classify_absence_probe(step.argv, result)
        return "harness_uncertain" if outcome == "uncertain" else None
    if step.code == "probe_harness_identity":
        return _owned_identity_refusal(
            step,
            result,
            "harness_unowned",
            "harness_conflict",
            "harness_uncertain",
        )
    if step.code == "probe_plist_exists":
        outcome = _classify_absence_probe(step.argv, result)
        return "plist_uncertain" if outcome == "uncertain" else None
    if step.code == "probe_plist_identity":
        return _owned_identity_refusal(
            step, result, "plist_unowned", "plist_foreign", "plist_uncertain"
        )
    if step.code == "probe_label_state":
        return _label_ownership_refusal(step, result)
    if step.code == "probe_log_exists":
        return _log_ownership_refusal(step, result)
    if step.code == "probe_plist_absent":
        outcome = _classify_absence_probe(step.argv, result)
        if outcome == "present":
            return "plist_preexisting"
        if outcome == "absent":
            return None
        return "plist_state_uncertain"
    if step.code == "probe_label_absent":
        outcome = _classify_absence_probe(step.argv, result)
        if outcome == "present":
            return "label_already_loaded"
        if outcome == "absent":
            return None
        return "label_state_uncertain"
    if step.code == "probe_service_status":
        # Status only reports; "not loaded" (launchctl's documented 113)
        # is exactly as valid an outcome as "loaded" and never refuses.
        outcome = _classify_absence_probe(step.argv, result)
        if outcome == "uncertain":
            return "service_status_uncertain"
        return None
    if step.code in {
        "probe_bootstrap_absent",
        "probe_bootstrap_shared_absent",
        "probe_harness_absent",
        "probe_harness_shared_absent",
        "probe_log_absent",
        "probe_journal_absent",
    }:
        # Purely informational presence/absence checks for status; the
        # executed record carries the answer, but neither outcome — nor
        # an unrecognized one — ever blocks a status read.
        return None
    if result.returncode != 0:
        return step.code
    return None


def _classify_absence_probe(
    argv: Sequence[str], result: RunResult
) -> Literal["present", "absent", "uncertain"]:
    """Three-way, structural outcome of an existence probe.

    rc 0 proves presence (stdout is never parsed for values). Only the
    documented not-found code of each command proves absence; a runner-
    synthesized failure (timeout/spawn error mapped to rc 1) would otherwise
    collide with `test -e`'s not-found rc 1, so it and every other outcome
    (permission, unavailable domain, malformed invocation) are uncertainty.
    """
    if result.returncode == 0:
        return "present"
    if result.synthesized:
        return "uncertain"
    first_two = tuple(argv[:2])
    if first_two == ("test", "-e") and result.returncode == 1:
        return "absent"
    if (
        first_two == ("launchctl", "print")
        and result.returncode == _LAUNCHCTL_NOT_FOUND_RETURNCODE
    ):
        return "absent"
    return "uncertain"


class UnrecoverableJournal(Exception):
    """A prior-attempt journal cannot be trusted; refuse before any command."""

    code = "journal_unrecoverable"


class ForeignJournal(Exception):
    """The journal names a claim this exact plan could never have recorded.

    Structurally valid is not the same as ours: a well-formed entry whose
    code, resource, or identity is not one this deployment's own install
    plan emits grants itself nothing. Refuse before any command runs.
    """

    code = "journal_foreign_entries"


class MutationJournal(Protocol):
    """Durable write-ahead record of this attempt's ownership claims."""

    def record(
        self,
        *,
        code: str,
        resource: str,
        state: str,
        identity: str | None = None,
        pre_existing: bool | None = None,
    ) -> None: ...

    def load(self) -> tuple[dict[str, str], ...]: ...

    def clear(self) -> None: ...


class FileMutationJournal:
    """Ownership journal rewritten whole on every state transition.

    Content is only a list of ``{"code", "resource", "state"}`` entries
    plus an optional ``identity`` content digest for applied resources
    (paths, labels, static codes, and hashes — never any sensitive value),
    plus an optional ``pre_existing`` ``"true"``/``"false"`` marker (Sol
    correction a2dcdd61, packet 4) recorded only for the two launcher
    mutate codes (``mutate_install_bootstrap``, ``mutate_install_harness``)
    whose paired probe may proceed from EITHER absence or an already-
    identical preexisting file: ``"true"`` means this exact attempt's
    mutation was a content-idempotent reinstall over bytes that already
    matched before it ran, so compensating it must never delete the path
    -- see ``_compensate`` and ``_recover_prior_attempt``. So an
    interrupted attempt leaves enough evidence to reconcile safely. Every
    write goes to a temp file and lands via ``os.replace`` after fsync: a
    crash can never leave a truncated journal, and the write-ahead ordering
    guarantees the journal never claims less than reality. The containing
    directory is also fsynced after the replace, so the rename itself is
    durable and the write-ahead claim survives a system crash, not just a
    process crash.
    """

    def __init__(self, path: Path) -> None:
        self._path = path
        self._entries: list[dict[str, str]] = []

    def load(self) -> tuple[dict[str, str], ...]:
        """Strictly parse a prior attempt's journal, if one exists.

        Anything that is not exactly a list of unique
        ``{"code", "resource", "state"}`` string entries with known states
        (plus at most an optional string ``identity`` and an optional
        ``pre_existing`` of exactly ``"true"`` or ``"false"``) is untrusted
        evidence: raise rather than guess.
        """
        if not self._path.exists():
            return ()
        try:
            raw = json.loads(self._path.read_text())
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            raise UnrecoverableJournal from None
        if not isinstance(raw, list):
            raise UnrecoverableJournal
        seen: set[tuple[str, str]] = set()
        for entry in raw:
            if (
                not isinstance(entry, dict)
                or set(entry) - {"identity", "pre_existing"}
                != {"code", "resource", "state"}
                or not all(isinstance(value, str) for value in entry.values())
                or entry["state"] not in _JOURNAL_STATES
                or entry.get("pre_existing") not in (None, "true", "false")
            ):
                raise UnrecoverableJournal
            key = (entry["code"], entry["resource"])
            if key in seen:
                raise UnrecoverableJournal
            seen.add(key)
        self._entries = [dict(entry) for entry in raw]
        return tuple(dict(entry) for entry in self._entries)

    def clear(self) -> None:
        self._entries = []
        self._write()

    def forget(self, *, code: str, resource: str) -> None:
        """Remove a single ``(code, resource)`` entry, if present.

        Used only to undo a claim this exact attempt wrote ahead and then
        never finalized, when there was no earlier entry to restore
        instead -- never to drop evidence of a claim that succeeded.
        """
        self._entries = [
            entry
            for entry in self._entries
            if not (entry["code"] == code and entry["resource"] == resource)
        ]
        self._write()

    def record(
        self,
        *,
        code: str,
        resource: str,
        state: str,
        identity: str | None = None,
        pre_existing: bool | None = None,
    ) -> None:
        pre_existing_value = (
            None if pre_existing is None else ("true" if pre_existing else "false")
        )
        for entry in self._entries:
            if entry["code"] == code and entry["resource"] == resource:
                entry["state"] = state
                if identity is not None:
                    entry["identity"] = identity
                if pre_existing_value is not None:
                    entry["pre_existing"] = pre_existing_value
                break
        else:
            new_entry = {"code": code, "resource": resource, "state": state}
            if identity is not None:
                new_entry["identity"] = identity
            if pre_existing_value is not None:
                new_entry["pre_existing"] = pre_existing_value
            self._entries.append(new_entry)
        self._write()

    def _write(self) -> None:
        temp_path = self._path.with_name(self._path.name + ".tmp")
        with open(temp_path, "w", encoding="utf-8") as handle:
            handle.write(json.dumps(self._entries, indent=2) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_path, self._path)
        # The rename is only durable once the directory entry pointing at
        # it is itself fsynced; otherwise a crash right after os.replace
        # can still lose the rename on some filesystems.
        dir_fd = os.open(self._path.parent, os.O_RDONLY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)


@dataclass(frozen=True, slots=True)
class JournalEvidence:
    """One consolidated read of the on-disk install journal.

    Both the terminal-state gate (``terminal``) and the per-resource
    ownership evidence (``owned``) come from the exact same
    :meth:`FileMutationJournal.load` call, so the two decisions can never
    disagree about what the journal currently says. ``present`` is
    whether a journal file exists at all (a missing journal is trivially
    ``terminal=True`` with an empty ``owned`` mapping — NO ownership
    evidence, never "terminal and owned"). ``unresolved`` names the raw
    entries, if any, that are not yet in a terminal state — empty exactly
    when ``terminal`` is ``True``.

    A malformed journal is never represented by this type at all: the
    loader raises :class:`UnrecoverableJournal` instead, so a caller must
    refuse ``journal_unrecoverable`` before any command runs rather than
    silently downgrading corruption into "unresolved" or "no evidence".
    """

    present: bool
    terminal: bool
    owned: Mapping[str, str]
    unresolved: tuple[Mapping[str, str], ...] = ()


def journal_is_terminal(entries: Sequence[dict[str, str]]) -> bool:
    """Whether every recorded journal entry is resolved (or there are none).

    Callers (the uninstall CLI path) load the journal themselves via
    :class:`FileMutationJournal` and pass the result here to decide
    ``plan_uninstall``'s ``journal_terminal`` argument; an empty sequence
    (no journal file, or an already-cleared one) is trivially terminal.
    """
    return all(entry["state"] in _TERMINAL_JOURNAL_STATES for entry in entries)


def expected_ownership_claims(
    steps: Sequence[CommandStep],
) -> dict[tuple[str, str], str | None]:
    """Every ``(code, resource) -> identity`` claim this exact plan can record.

    Derived from the same :func:`plan_install` steps the deployment runs:
    each mutate step's own ``(code, resource, identity)`` plus, for every
    ``derived_resources`` entry, the ``DERIVED_LOG_CODE`` claim carrying
    the owning step's identity -- exactly what :func:`execute_plan`
    journals on terminal success. Nothing outside this mapping is ever an
    ownership claim, whatever a journal file says.
    """

    claims: dict[tuple[str, str], str | None] = {}
    for step in steps:
        if step.kind != "mutate" or step.resource is None:
            continue
        claims[(step.code, step.resource)] = step.identity
        for derived in step.derived_resources:
            claims[(DERIVED_LOG_CODE, derived)] = step.identity
    return claims


def validate_journal_claims(
    entries: Sequence[Mapping[str, str]],
    expected: Mapping[tuple[str, str], str | None],
    *,
    require_plan_identity: bool,
) -> None:
    """Refuse any loaded journal entry the exact install plan never emits.

    Every entry, in every state, must name an expected ``(code,
    resource)`` pair, and one resource may be claimed under one code only
    (never last-write-wins across codes). With ``require_plan_identity``
    an ``installed`` entry must also carry an identity, and any identity
    present must be the exact identity this plan computes for that claim.
    Both callers pass ``True``: uninstall evidence, where the journal is
    the sole authority for teardown, and install recovery, where an
    unresolved ``applied`` entry authorizes compensating a present
    resource -- a digest the journal supplies about itself is never
    trusted; only the plan's own identity is (Sol correction b683d638).
    A journal left by a differently rendered prior attempt is therefore
    foreign and refuses for operator resolution rather than being
    recovered against. Anything refused raises :class:`ForeignJournal`
    before a single command runs; the journal file itself is never
    modified here.
    """

    owners: dict[str, str] = {}
    for entry in entries:
        code = entry["code"]
        resource = entry["resource"]
        key = (code, resource)
        if key not in expected:
            raise ForeignJournal
        if owners.setdefault(resource, code) != code:
            raise ForeignJournal
        if not require_plan_identity:
            continue
        identity = entry.get("identity")
        if entry["state"] == "installed" and identity is None:
            raise ForeignJournal
        if identity is not None and identity != expected[key]:
            raise ForeignJournal


def load_journal_evidence(
    journal_path: Path, steps: Sequence[CommandStep]
) -> JournalEvidence:
    """One consolidated, plan-validated read of the on-disk install journal.

    A missing journal is trivially terminal with NO ownership evidence.
    A malformed one raises :class:`UnrecoverableJournal`; a well-formed
    one whose claims are not exactly those ``steps`` (the deployment's own
    :func:`plan_install` output) can record raises :class:`ForeignJournal`.
    Only then are the terminal gate and the ``installed`` ownership map
    derived, from that same single load.
    """

    if not journal_path.exists():
        return JournalEvidence(present=False, terminal=True, owned={}, unresolved=())
    entries = FileMutationJournal(journal_path).load()
    validate_journal_claims(
        entries, expected_ownership_claims(steps), require_plan_identity=True
    )
    unresolved = tuple(
        entry for entry in entries if entry["state"] not in _TERMINAL_JOURNAL_STATES
    )
    owned = {
        entry["resource"]: entry["identity"]
        for entry in entries
        if entry["state"] == "installed"
    }
    return JournalEvidence(
        present=True,
        terminal=not unresolved,
        owned=owned,
        unresolved=unresolved,
    )


def _journal_record(
    journal: MutationJournal | None,
    step: CommandStep,
    state: str,
    *,
    launcher_pre_existing: Mapping[str, bool] | None = None,
) -> None:
    if journal is not None and step.resource is not None:
        # Identity lands in the same atomic journal write that marks the
        # resource applied, so ownership evidence is never durable without
        # the identity needed to verify it later.
        pre_existing = None
        if (
            step.code in _LAUNCHER_MUTATE_CODES
            and launcher_pre_existing is not None
            and state in {"claimed", "applied"}
        ):
            # Recorded write-ahead, alongside the state it describes, so
            # a crash leaves this exact attempt's pre-state durable for a
            # later process's compensation decision (see _compensate and
            # _recover_prior_attempt) -- never re-derived from a fresh
            # probe, which could observe a DIFFERENT current state.
            pre_existing = launcher_pre_existing.get(step.resource, False)
        journal.record(
            code=step.code,
            resource=step.resource,
            state=state,
            identity=step.identity if state == "applied" else None,
            pre_existing=pre_existing,
        )


def _observed_sha256(result: RunResult) -> str | None:
    """The digest a ``shasum -a 256`` probe proved, or None.

    Anything but rc==0 from a real (non-synthesized) run with a leading
    64-hex-digit token is no evidence of the current content's identity.
    """
    if result.returncode != 0 or result.synthesized:
        return None
    tokens = result.stdout.split()
    if not tokens:
        return None
    digest = tokens[0].lower()
    if len(digest) != 64 or any(c not in "0123456789abcdef" for c in digest):
        return None
    return digest


def _compensate(
    ledger: Sequence[CommandStep],
    runner: CommandRunner,
    journal: MutationJournal | None,
    *,
    launcher_pre_existing: Mapping[str, bool] | None = None,
) -> tuple[tuple[tuple[str, int], ...], tuple[str, ...]]:
    """Run compensations for completed mutations in reverse completion order.

    Sol correction a2dcdd61, packet 4: a launcher mutate step
    (``_LAUNCHER_MUTATE_CODES``) whose resource was already present with
    the exact rendered identity BEFORE this attempt's own mutation ran
    (``launcher_pre_existing``) is a content-idempotent reinstall -- the
    bytes on disk right now are exactly the bytes that were there before
    this attempt began. Compensating it by removing the path would strand
    a launcher that predates this installation entirely, so no command
    runs for it at all: the journal entry is simply marked terminal.
    """
    compensations: list[tuple[str, int]] = []
    residual_codes: list[str] = []
    for step in reversed(ledger):
        if step.compensation_argv is None or step.compensation_code is None:
            continue
        if (
            step.code in _LAUNCHER_MUTATE_CODES
            and launcher_pre_existing is not None
            and step.resource is not None
            and launcher_pre_existing.get(step.resource, False)
        ):
            _journal_record(journal, step, "compensated")
            continue
        result = runner.run(step.compensation_argv, timeout=_COMMAND_TIMEOUT_SECONDS)
        compensations.append((step.compensation_code, result.returncode))
        if result.returncode != 0:
            residual_codes.append(step.compensation_code)
        _journal_record(
            journal,
            step,
            "compensated" if result.returncode == 0 else "residual",
        )
    return tuple(compensations), tuple(residual_codes)


def _job_backed_by(print_stdout: str, source_path: str) -> bool:
    """Whether ``launchctl print`` output proves the job's backing plist.

    Requires an exact ``path = <source_path>`` line (whitespace-stripped),
    never a substring hit: a foreign job loaded from a path that merely
    contains the owned path must not pass. An unexpected output format
    proves nothing and fails closed.
    """
    return any(
        line.strip() == f"path = {source_path}" for line in print_stdout.splitlines()
    )


def _verify_present_identity(
    step: CommandStep,
    probe: RunResult,
    expected: str | None,
    runner: CommandRunner,
    records: list[tuple[str, int]],
    residual_codes: list[str],
) -> str | None:
    """Prove a present resource's CURRENT identity matches ``expected``.

    ``expected`` is always the plan's own computed digest for this step
    (never a value merely read back from the journal). Returns ``None`` on
    an exact match; otherwise ``"journal_identity_uncertain"``, having
    already appended the residual code the caller must preserve.

    Shared by both :func:`_recover_prior_attempt` call sites that must
    prove current-on-disk identity before terminalizing a present resource
    without running its mutation or compensation: an ``applied`` entry
    compensating a completed mutation, and a ``claimed`` launcher entry
    whose ``pre_existing`` write-ahead marker crashed before its own copy
    ever ran (Sol correction 5f9650ac, packet 2). A missing/unreadable
    digest, an untrusted loaded-job backing path, or a mismatch are all
    equally unverifiable and refuse fail-closed.
    """
    if expected is None or step.identity_argv is None or step.identity_code is None:
        # No plan identity to check against (a legacy/foreign-era applied
        # record) or no way to probe one at all: whatever is present now
        # cannot be proven to be the resource this attempt applied.
        residual_codes.append(step.reconcile_code)
        return "journal_identity_uncertain"
    if step.identity_source_path is not None and not _job_backed_by(
        probe.stdout, step.identity_source_path
    ):
        # The loaded job is not backed by the owned installation: an
        # operator-managed job under the same label must never be treated
        # as ours on label presence alone.
        residual_codes.append(step.reconcile_code)
        return "journal_identity_uncertain"
    identity_probe = runner.run(step.identity_argv, timeout=_COMMAND_TIMEOUT_SECONDS)
    records.append((step.identity_code, identity_probe.returncode))
    if _observed_sha256(identity_probe) != expected:
        # The current content is not (provably) the expected identity --
        # an operator replacement at the same path, or (for a claimed
        # pre-existing launcher) tampering during the crash window. Leave
        # both the resource and the entry untouched and refuse.
        residual_codes.append(step.identity_code)
        return "journal_identity_uncertain"
    return None


def _recover_prior_attempt(
    steps: Sequence[CommandStep],
    runner: CommandRunner,
    journal: MutationJournal,
    records: list[tuple[str, int]],
    compensations: list[tuple[str, int]],
    residual_codes: list[str],
) -> str | None:
    """Resolve a prior attempt's journal before any fresh command runs.

    Every entry is validated against the plan's exact ownership claims --
    code, resource and identity (anything else is foreign and refuses with
    zero commands run) -- then unresolved claims are probed newest-first:
    proven absent claims resolve as unapplied. A
    claimed entry is pre-mutation intent only, recorded write-ahead before
    the mutation ran, and can never authorize compensation of a currently
    present resource — presence alone is not ownership evidence. An applied
    entry proves THIS attempt applied that resource, but says nothing about
    whatever occupies the path or label NOW: the present resource is
    compensated only when the entry's persisted identity exactly matches the
    probed current identity (and, for a loaded job, the reconcile probe
    shows it backed by the owned plist path). A claimed or residual entry
    found present, or an applied entry whose current identity is missing,
    unprovable, or different, is left exactly as recorded, for operator
    resolution, and refuses. Uncertainty or a failed compensation also
    preserves the entry as residual and refuses. A fresh attempt may begin
    only once every entry is terminal.

    Sol correction 5f9650ac, packet 2: the one exception to "a claimed
    entry is pre-mutation intent only" is a launcher mutate code
    (``_LAUNCHER_MUTATE_CODES``) whose write-ahead marker also carries
    ``pre_existing=true`` -- the crash landed in the window between that
    write-ahead claim and the copy it describes, which never ran. Presence
    alone still proves nothing (the marker is not re-derived, trusted, or
    used to authorize anything by itself), so the resource's CURRENT
    identity must first be proven to exactly match the plan's own digest
    for that step (:func:`_verify_present_identity`) before the claim may
    be terminalized -- and even then only as a no-op (no copy, no
    removal): a mismatch or unverifiable identity falls through to the
    same ``journal_identity_uncertain`` refusal as everywhere else. A
    claimed entry without ``pre_existing=true`` (including one for an
    initially absent launcher) keeps the unconditional
    ``journal_claim_uncertain`` refusal above.
    """
    try:
        entries = journal.load()
    except UnrecoverableJournal as error:
        return error.code
    if not entries:
        return None
    # Every entry -- terminal or not -- must be a claim this exact plan
    # can record; a well-formed foreign journal refuses with zero commands.
    try:
        validate_journal_claims(
            entries, expected_ownership_claims(steps), require_plan_identity=True
        )
    except ForeignJournal as error:
        return error.code
    unresolved = [
        entry for entry in entries if entry["state"] not in _TERMINAL_JOURNAL_STATES
    ]
    steps_by_claim = {
        (step.code, step.resource): step
        for step in steps
        if step.kind == "mutate" and step.resource is not None
    }
    matched: list[tuple[dict[str, str], CommandStep]] = []
    for entry in unresolved:
        step = steps_by_claim.get((entry["code"], entry["resource"]))
        if (
            step is None
            or step.reconcile_argv is None
            or step.reconcile_code is None
            or step.compensation_argv is None
            or step.compensation_code is None
        ):
            return "journal_foreign_entries"
        matched.append((entry, step))
    for entry, step in reversed(matched):
        probe = runner.run(step.reconcile_argv, timeout=_COMMAND_TIMEOUT_SECONDS)
        records.append((step.reconcile_code, probe.returncode))
        outcome = _classify_absence_probe(step.reconcile_argv, probe)
        if outcome == "absent":
            journal.record(
                code=entry["code"], resource=entry["resource"], state="unapplied"
            )
            continue
        if outcome == "uncertain":
            # Never compensate what cannot be proven applied; the claim
            # stays on record for the operator and the next attempt.
            journal.record(
                code=entry["code"], resource=entry["resource"], state="residual"
            )
            residual_codes.append(step.reconcile_code)
            return "journal_recovery_uncertain"
        if entry["state"] != "applied":
            if not (
                entry["state"] == "claimed"
                and step.code in _LAUNCHER_MUTATE_CODES
                and entry.get("pre_existing") == "true"
            ):
                # Proven present, but this attempt never proved it applied
                # that resource: a claimed (or already-residual) entry is
                # pre-mutation intent only, so presence alone can never
                # authorize compensating it. Leave the entry exactly as
                # recorded — nothing is written to the journal — for the
                # operator to resolve.
                residual_codes.append(step.reconcile_code)
                return "journal_claim_uncertain"
            # Sol correction 5f9650ac, packet 2: this claimed launcher
            # mutation crashed in the write-ahead window BEFORE its own
            # copy ever ran. The write-ahead marker records that the
            # launcher already held the plan's exact bytes before this
            # attempt began, but the marker alone proves nothing about
            # what is on disk NOW -- only an exact match against the
            # plan's own identity (below) proves the untouched
            # pre-existing launcher is still there, byte for byte.
            refusal = _verify_present_identity(
                step, probe, step.identity, runner, records, residual_codes
            )
            if refusal is not None:
                return refusal
            # Exact match: terminalize the claim without running the copy
            # (or anything else) against the file at all -- never delete
            # or rewrite a launcher that predates this installation -- and
            # let the fresh plan below continue past it.
            records.append((f"{step.reconcile_code}_converged", 0))
            journal.record(
                code=entry["code"], resource=entry["resource"], state="compensated"
            )
            continue
        # The identity a present resource must match is the PLAN's own
        # (validate_journal_claims proved the entry's persisted identity
        # equals it), never a digest read back from the journal alone.
        expected = step.identity if entry.get("identity") is not None else None
        refusal = _verify_present_identity(
            step, probe, expected, runner, records, residual_codes
        )
        if refusal is not None:
            return refusal
        if step.code in _LAUNCHER_MUTATE_CODES and entry.get("pre_existing") == "true":
            # Sol correction a2dcdd61, packet 4: the crashed attempt's own
            # write-ahead record proves ITS mutation was a content-
            # idempotent reinstall over bytes that already matched before
            # it ran (just proven, above, to still match now). Removing
            # the path would strand a launcher that predates this whole
            # installation; nothing needs to run.
            journal.record(
                code=entry["code"], resource=entry["resource"], state="compensated"
            )
            continue
        compensation = runner.run(
            step.compensation_argv, timeout=_COMMAND_TIMEOUT_SECONDS
        )
        compensations.append((step.compensation_code, compensation.returncode))
        if compensation.returncode != 0:
            journal.record(
                code=entry["code"], resource=entry["resource"], state="residual"
            )
            residual_codes.append(step.compensation_code)
            return "journal_recovery_failed"
        journal.record(
            code=entry["code"], resource=entry["resource"], state="compensated"
        )
    journal.clear()
    return None


def execute_plan(
    steps: Sequence[CommandStep],
    runner: CommandRunner,
    *,
    console_port: int,
    journal: MutationJournal | None = None,
) -> ExecutionReport:
    records: list[tuple[str, int]] = []
    recovery_compensations: list[tuple[str, int]] = []
    recovery_residuals: list[str] = []
    if journal is not None:
        # A prior attempt's journal must be terminally clean before this
        # attempt runs anything; preflight would otherwise refuse on our own
        # leftover resources and mask recovery forever.
        recovery_refusal = _recover_prior_attempt(
            steps,
            runner,
            journal,
            records,
            recovery_compensations,
            recovery_residuals,
        )
        if recovery_refusal is not None:
            return ExecutionReport(
                records=tuple(records),
                completed=False,
                refusal_code=recovery_refusal,
                compensations=tuple(recovery_compensations),
                residual_codes=tuple(recovery_residuals),
            )
    ledger: list[CommandStep] = []
    reconcile_residuals: list[str] = []
    existence: dict[tuple[str, str], str] = {}
    # Sol correction a2dcdd61, packet 4: keyed by the launcher path (the
    # probe's own argv last element, identical to the paired mutate step's
    # ``resource``), True means that path already held the exact rendered
    # identity BEFORE this attempt's mutation ran -- a content-idempotent
    # reinstall a later compensation must never delete. Populated before
    # the corresponding mutate step is ever reached, since every probe now
    # precedes every mutate step in this plan (see plan_install).
    launcher_pre_existing: dict[str, bool] = {}
    for step in steps:
        if (
            step.guarded_by is not None
            and step.resource is not None
            and existence.get((step.guarded_by, step.resource)) == "absent"
        ):
            # A prior existence probe already proved this resource absent:
            # nothing to identify or remove, so skip rather than run.
            continue
        if step.kind == "mutate":
            # Write-ahead: the claim is durable before the mutation runs.
            _journal_record(
                journal, step, "claimed", launcher_pre_existing=launcher_pre_existing
            )
        result = runner.run(step.argv, timeout=_COMMAND_TIMEOUT_SECONDS)
        records.append((step.code, result.returncode))
        if step.code in _EXISTENCE_PROBE_CODES and step.resource is not None:
            existence[(step.code, step.resource)] = _classify_absence_probe(
                step.argv, result
            )
        if step.code in _LAUNCHER_PROBE_CODES:
            launcher_pre_existing[step.argv[-1]] = result.returncode == 0
        refusal = _step_refusal(step, result, console_port=console_port)
        if refusal is not None:
            if (
                step.kind == "mutate"
                and step.reconcile_argv is not None
                and step.reconcile_code is not None
            ):
                # The failed command may have partially applied; decide from
                # post-state, not the return code. Preflight proved prior
                # absence, so compensating restores the exact prior state.
                reconcile = runner.run(
                    step.reconcile_argv, timeout=_COMMAND_TIMEOUT_SECONDS
                )
                records.append((step.reconcile_code, reconcile.returncode))
                outcome = _classify_absence_probe(step.reconcile_argv, reconcile)
                if outcome == "present":
                    _journal_record(
                        journal,
                        step,
                        "applied",
                        launcher_pre_existing=launcher_pre_existing,
                    )
                    # Appended last so its compensation runs first below.
                    ledger.append(step)
                elif outcome == "absent":
                    _journal_record(journal, step, "unapplied")
                else:
                    # Uncertain post-state: keep the ownership claim and
                    # never compensate what cannot be proven applied.
                    _journal_record(journal, step, "residual")
                    reconcile_residuals.append(step.reconcile_code)
            compensations, residual_codes = _compensate(
                ledger, runner, journal, launcher_pre_existing=launcher_pre_existing
            )
            return ExecutionReport(
                records=tuple(records),
                completed=False,
                refusal_code=refusal,
                compensations=tuple(recovery_compensations) + compensations,
                residual_codes=tuple(reconcile_residuals) + residual_codes,
            )
        if step.kind == "mutate":
            _journal_record(
                journal, step, "applied", launcher_pre_existing=launcher_pre_existing
            )
            ledger.append(step)
    for step in ledger:
        # Terminal success: a later attempt must never mistake a completed
        # installation for an interrupted one and tear it down.
        _journal_record(journal, step, "installed")
        if journal is not None:
            # Durable log ownership: recorded only now, alongside the
            # owning step's own terminal record, so a plan that fails
            # before reaching here (and is therefore compensated, never
            # "installed") never leaves a dangling ownership claim over
            # log paths the installer itself never touched.
            for derived_resource in step.derived_resources:
                journal.record(
                    code=DERIVED_LOG_CODE,
                    resource=derived_resource,
                    state="installed",
                    identity=step.identity,
                )
    return ExecutionReport(
        records=tuple(records),
        completed=True,
        refusal_code=None,
        compensations=tuple(recovery_compensations),
    )


HARNESS_INSTALL_CODE = "mutate_install_harness"


@dataclass(frozen=True, slots=True)
class HarnessInstallReport:
    """Outcome of :func:`install_harness_launcher` (INFRA-603).

    ``outcome`` is ``installed`` (target was absent), ``upgraded`` (an
    allowed prior identity was atomically replaced), ``unchanged`` (the
    target already holds the plan identity and the journal already
    records it: zero writes), ``converged`` (the target already holds the
    plan identity but the journal did not say so yet -- e.g. a crash
    between the replace and the journal write -- so only the journal is
    written), or ``refused`` (``refusal_code`` set; zero writes to the
    target). With ``applied`` false nothing at all was written and the
    outcome is what an apply would do.
    """

    outcome: Literal["installed", "upgraded", "unchanged", "converged", "refused"]
    refusal_code: str | None
    target: str
    identity: str
    previous_identity: str | None
    applied: bool


def _observe_regular_file(path: Path) -> tuple[str | None, str | None]:
    """``(sha256-or-None-when-absent, refusal-code-or-None)``, never following
    a symlink: replacing a symlink would silently change what it means."""
    import stat

    try:
        status = os.lstat(path)
    except FileNotFoundError:
        return None, None
    except OSError:
        return None, "harness_uncertain"
    if not stat.S_ISREG(status.st_mode):
        return None, "harness_not_regular_file"
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest(), None
    except OSError:
        return None, "harness_uncertain"


def install_harness_launcher(
    *,
    target: Path,
    content: bytes,
    journal_path: Path,
    fleet_steps: Sequence[CommandStep],
    replaceable_identities: frozenset[str] = frozenset(),
    apply: bool = True,
) -> HarnessInstallReport:
    """Install or upgrade ONLY the ``harness`` launcher (INFRA-603).

    The full :func:`plan_install` refuses on an already-installed fleet
    (``plist_preexisting``/``label_already_loaded``) and its recovery
    clears the journal, so it cannot upgrade the launcher of a live
    fleet. This operation touches nothing but ``target`` and the
    ``mutate_install_harness`` entry of the fleet's install journal: no
    launchctl, no plist, no serve, so it can never restart the daemon.

    Identity rule (compare-and-set): the live target must be absent, the
    plan identity (replay), a digest in ``replaceable_identities`` (the
    legacy kickstart shim and the prior Harness rendering), or the
    identity an ``installed`` journal entry records for this exact claim
    -- never one recorded by a ``claimed`` or otherwise non-terminal
    entry, which is evidence of an attempt, not of what is on disk.
    Anything else refuses ``harness_conflict``; a symlink or non-regular
    file refuses ``harness_not_regular_file``. The new bytes land through a
    temp file in the target's directory and ``os.replace``, after the
    live digest is re-read and found unchanged. The journal claim is
    written ahead (``claimed``) and finalized (``installed`` with the
    plan identity) after the replace, so a crash in between converges on
    the next run: the target then already holds the plan identity and
    only the journal is finalized.

    Refusals before any write: ``harness_target_not_absolute`` (a relative
    ``target``), ``harness_target_parent_missing`` (``target``'s directory
    does not exist), ``journal_unrecoverable`` (malformed),
    ``journal_foreign_entries`` (the target is claimed under another
    code, or a different harness path is claimed), ``journal_unresolved``
    (another install attempt's claims are not terminal), ``journal_busy``
    (another harness install holds the lock). Every refusal, before or
    after the claim, writes nothing: a refusal that follows the claim
    (``harness_write_failed``, ``harness_changed_concurrently``) restores
    the journal to exactly what it held before this call -- removing the
    claim entirely if there was no earlier entry, or putting the earlier
    entry back byte-for-byte otherwise.

    The lock (``apply`` only) serialises harness-only runs against each
    other; it is not taken by :func:`execute_plan`, so a full install or
    uninstall must not run concurrently with a harness-only run.
    """
    import fcntl
    import stat

    identity = hashlib.sha256(content).hexdigest()
    resource = str(target)
    expected = expected_ownership_claims(fleet_steps)
    if expected.get((HARNESS_INSTALL_CODE, resource)) != identity:
        raise ValueError("the fleet plan does not own this harness target/identity")

    def report(
        outcome: Literal["installed", "upgraded", "unchanged", "converged", "refused"],
        previous: str | None,
        refusal: str | None = None,
    ) -> HarnessInstallReport:
        return HarnessInstallReport(
            outcome=outcome,
            refusal_code=refusal,
            target=resource,
            identity=identity,
            previous_identity=previous,
            applied=apply,
        )

    if not target.is_absolute():
        return report("refused", None, "harness_target_not_absolute")
    if not target.parent.is_dir():
        return report("refused", None, "harness_target_parent_missing")
    if not journal_path.parent.is_dir():
        return report("refused", None, "rendered_dir_missing")
    with contextlib.ExitStack() as stack:
        if apply:
            lock_handle = stack.enter_context(
                open(
                    journal_path.with_name(journal_path.name + ".lock"),
                    "a",
                    encoding="utf-8",
                )
            )
            try:
                fcntl.flock(lock_handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return report("refused", None, "journal_busy")
        journal = FileMutationJournal(journal_path)
        try:
            entries = journal.load()
        except UnrecoverableJournal as error:
            return report("refused", None, error.code)
        entry: dict[str, str] | None = None
        for candidate in entries:
            is_harness_code = candidate["code"] == HARNESS_INSTALL_CODE
            if is_harness_code != (candidate["resource"] == resource):
                return report("refused", None, ForeignJournal.code)
            if is_harness_code:
                entry = candidate
            elif candidate["state"] not in _TERMINAL_JOURNAL_STATES:
                return report("refused", None, "journal_unresolved")
        previous, refusal = _observe_regular_file(target)
        if refusal is not None:
            return report("refused", previous, refusal)
        allowed = set(replaceable_identities)
        if (
            entry is not None
            and entry.get("state") == "installed"
            and entry.get("identity") is not None
        ):
            allowed.add(entry["identity"])
        if previous == identity:
            if (
                entry is not None
                and entry["state"] == "installed"
                and entry.get("identity") == identity
            ):
                return report("unchanged", previous)
            if apply:
                journal.record(
                    code=HARNESS_INSTALL_CODE,
                    resource=resource,
                    state="installed",
                    identity=identity,
                )
            return report("converged", previous)
        if previous is not None and previous not in allowed:
            return report("refused", previous, "harness_conflict")
        outcome: Literal["installed", "upgraded"] = (
            "installed" if previous is None else "upgraded"
        )
        if not apply:
            return report(outcome, previous)
        journal.record(
            code=HARNESS_INSTALL_CODE,
            resource=resource,
            state="claimed",
            pre_existing=False,
        )
        temp_path = target.with_name(f".{target.name}.install-tmp")
        try:
            stale_status = os.lstat(temp_path)
        except OSError:
            pass
        else:
            # A stale temp file from a prior crash: only ever remove a
            # regular file or the symlink itself (never follow it into
            # removing whatever it points at). Anything else (e.g. a
            # directory planted at this name) is left for O_EXCL below to
            # refuse.
            if stat.S_ISREG(stale_status.st_mode) or stat.S_ISLNK(stale_status.st_mode):
                with contextlib.suppress(FileNotFoundError):
                    os.unlink(temp_path)
        try:
            descriptor = os.open(
                temp_path,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                0o755,
            )
            try:
                os.write(descriptor, content)
                os.fchmod(descriptor, 0o755)
                os.fsync(descriptor)
            finally:
                os.close(descriptor)
            current, current_refusal = _observe_regular_file(target)
            if current_refusal is not None or current != previous:
                temp_path.unlink(missing_ok=True)
                _restore_harness_entry(journal, entry, resource)
                return report(
                    "refused",
                    previous,
                    current_refusal or "harness_changed_concurrently",
                )
            os.replace(temp_path, target)
            dir_fd = os.open(target.parent, os.O_RDONLY)
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
        except OSError:
            temp_path.unlink(missing_ok=True)
            if _observe_regular_file(target)[0] != identity:
                _restore_harness_entry(journal, entry, resource)
                return report("refused", previous, "harness_write_failed")
        journal.record(
            code=HARNESS_INSTALL_CODE,
            resource=resource,
            state="installed",
            identity=identity,
        )
        return report(outcome, previous)


def _restore_harness_entry(
    journal: FileMutationJournal, entry: Mapping[str, str] | None, resource: str
) -> None:
    """Put the harness journal entry back to exactly what it was before a
    write that never landed (the target is provably unchanged): dropping
    the claim entirely when there was no earlier entry, rather than
    fabricating an ``unapplied`` one that would wedge the journal (a
    refusal must write nothing), or restoring the earlier entry's state,
    identity, and ``pre_existing`` verbatim otherwise."""
    if entry is None:
        journal.forget(code=HARNESS_INSTALL_CODE, resource=resource)
        return
    journal.record(
        code=HARNESS_INSTALL_CODE,
        resource=resource,
        state=entry["state"],
        identity=entry.get("identity"),
        pre_existing=(
            None if "pre_existing" not in entry else entry["pre_existing"] == "true"
        ),
    )


def _render_runbook(inventory: Sequence[ServiceSpec], *, console_port: int) -> str:
    start_order = ", ".join(spec.label for spec in inventory)
    stop_order = ", ".join(spec.label for spec in reversed(inventory))
    enable_command = " ".join(serve_enable_argv(console_port))
    labels = [spec.label for spec in inventory]
    launchctl_prints = "\n".join(
        f"- `launchctl print gui/<uid>/{label}`" for label in labels
    )
    return (
        "# Operator activation runbook\n"
        "\n"
        "Canonical terms: the operations console described below is the canonical\n"
        "Console component; `com.josystem.hermes-orchestrator` is the daemon's\n"
        "(Core's) launchd job, and `com.josystem.hermes-operations` is the\n"
        "Console's launchd job. Every command and label below keeps its current\n"
        "name verbatim. See\n"
        "`docs/superpowers/specs/2026-09-08-harness-canonical-contract.md` Section 2\n"
        "(Console). This file is generated (see the comment above); a future\n"
        "regeneration of `render_runbook` should carry this line forward.\n"
        "\n"
        "Everything in this directory is a generated artifact: nothing was\n"
        "installed, loaded, or started. Activation is an explicit, reversible\n"
        "operator sequence performed with the commands below, in order.\n"
        "\n"
        "Funnel must never be enabled. The operations console is exposed to\n"
        f"the tailnet only, from loopback http://127.0.0.1:{console_port}\n"
        "behind Tailscale Serve. Every activating command refuses to change\n"
        "anything when the observed Tailscale state is not provably safe, and\n"
        "a failed attempt rolls back its own completed changes in reverse\n"
        "order.\n"
        "\n"
        "Direct local access is a different path and needs no sign-in. A\n"
        "browser ON THIS HOST opening\n"
        f"http://127.0.0.1:{console_port}/ (or http://localhost:{console_port}/)\n"
        "reaches the console immediately: no login page, no access code, no\n"
        "manual cookie step, and nothing carried in the URL.\n"
        "\n"
        "READ THIS BEFORE YOU FORWARD ANYTHING. The trade that buys the\n"
        f"sign-in-free console: ANYTHING that reaches 127.0.0.1:{console_port}\n"
        "with a loopback Host header and no forwarding header has FULL\n"
        "CONSOLE AUTHORITY -- every action the console offers -- and presents\n"
        "NO CREDENTIAL AT ALL. That is not only your browser. It is any other\n"
        "macOS user account on this machine; a Docker container reaching\n"
        "host.docker.internal; an `ssh -R` or `ssh -L` forward; socat; nginx\n"
        "`proxy_pass` (it rewrites Host and adds no forwarding header);\n"
        "`tailscale serve --tcp` or `--tls-terminated-tcp` (raw TCP, no\n"
        "headers at all); and the harness's own worker agents with one\n"
        "`curl` command. NEVER forward, proxy, tunnel or publish this port.\n"
        "No code can tell a relay apart from a local caller: once a relay\n"
        "rewrites Host and sets no forwarding header, its request is\n"
        "byte-identical to a local browser's, and this rule will and must\n"
        "accept it.\n"
        "\n"
        "What changed: every one of those callers previously had to present\n"
        "the access code. A process running as THIS macOS user could already\n"
        "read the stored code and so lost nothing; other macOS users,\n"
        "sandboxed apps, containers, and agent processes whose policy blocks\n"
        "the credential store could not read it before and no longer need\n"
        "it. That is a real new exposure, accepted deliberately.\n"
        "\n"
        "The supported remote path is `tailscale serve` in HTTP proxy mode\n"
        f"(the http://127.0.0.1:{console_port} backend in step 5), which\n"
        "always adds forwarding headers and so always lands on /login. The\n"
        "enable command in step 5 inspects the observed serve state and\n"
        "refuses the raw-TCP forward shapes and Funnel outright.\n"
        "\n"
        "A request counts as local only when every signal agrees -- the\n"
        "connection's peer is a loopback address, the Host header is exactly\n"
        f"127.0.0.1:{console_port} or localhost:{console_port}, and NO\n"
        "forwarding header (X-Forwarded-*, Forwarded, Via, Tailscale-*,\n"
        "CDN-Loop, X-Real-IP and their siblings) is present. Tailscale Serve\n"
        "reverse-proxies the tailnet into this same loopback backend and\n"
        "passes the caller's own Host header through unchanged, so a tailnet\n"
        f"client that sends Host: 127.0.0.1:{console_port} PASSES the Host\n"
        "check. The forwarding-header check ALONE is what refuses tailnet\n"
        "traffic and keeps today's policy unchanged. A tailnet browser fails\n"
        "the Host check as well, because it addresses this machine by its\n"
        "tailnet name -- but do not rely on that. Any relay that strips,\n"
        "drops or never adds a forwarding header hands every caller behind\n"
        "it the full local console. The rule covers the browser console\n"
        "only -- the /api routes still refuse an unauthenticated read, local\n"
        "or not (step 4 below).\n"
        "\n"
        "A tailnet session that signs in at /login still opens the\n"
        "dashboard -- the Host check above decides sign-in-free access, not\n"
        "whether the dashboard is reachable at all -- but it renders\n"
        "read-only: no edit controls, and the task-edit JSON API issues it\n"
        "no cross-site-request forgery guard. Only a request that also\n"
        "passes the local check renders the dashboard editable.\n"
        "\n"
        f"Start order: {start_order}.\n"
        f"Stop order: {stop_order}.\n"
        "\n"
        "## Activate (in this order)\n"
        "\n"
        "1. Run `hermes-orchestrator remote-auth-init`. The remote\n"
        "   application credential is displayed exactly once; store it in a\n"
        "   secure credential manager on the phone.\n"
        "2. Run `hermes-orchestrator deploy-render ...` and review every\n"
        "   artifact (the launchd property lists and serve-plan.json).\n"
        "   Optionally install hermes-newsyslog.conf into /etc/newsyslog.d\n"
        "   (requires sudo) for bounded log rotation.\n"
        "3. Install and start the local services:\n"
        "   `hermes-orchestrator deploy-install ... --execute`. Probes gate\n"
        "   every mutation: entrypoint availability, plutil -lint, the\n"
        "   tailnet-only serve state, and funnel-off verification. A failed\n"
        "   attempt rolls back the changes it completed.\n"
        "4. Verify locally:\n"
        f"   `curl http://127.0.0.1:{console_port}/healthz` returns 200;\n"
        f"   `curl -i http://127.0.0.1:{console_port}/api/status` returns\n"
        "   401 (the authentication boundary is intact).\n"
        "5. Enable tailnet-only exposure:\n"
        "   `hermes-orchestrator deploy-serve-enable ... --execute`, which\n"
        f"   runs exactly `{enable_command}`.\n"
        "   Funnel is never enabled; an unsafe post-enable state is\n"
        "   automatically reverted before the command reports failure.\n"
        "6. Inspect `tailscale serve status --json`: exactly one loopback\n"
        f"   backend http://127.0.0.1:{console_port}, and Funnel off\n"
        "   everywhere.\n"
        "7. On the phone via MagicDNS: open the tailnet HTTPS URL and\n"
        "   authenticate at /login with the saved credential.\n"
        "8. To disable remote access run `tailscale serve reset`; the local\n"
        "   launchd jobs keep running. Full teardown is\n"
        "   `hermes-orchestrator deploy-uninstall ... --execute`: every\n"
        "   probe runs before any mutation, and removal of every resource —\n"
        "   the bootstrap, each property list, each service's stdout/stderr\n"
        "   logs, and each loaded label — requires durable evidence from\n"
        "   the install journal that THIS install owns the exact resource,\n"
        "   never merely that something occupies the expected path or\n"
        "   happens to match today's rendered bytes. The install journal\n"
        "   must be resolved first; the bootstrap and each property list\n"
        "   must be proven absent, or present with an identity the journal\n"
        "   records for that exact resource that also matches the current\n"
        "   render and the live file; a present resource with no matching\n"
        "   journal entry refuses rather than being treated as already\n"
        "   ours. A loaded label is booted out only once it is proven to\n"
        "   be backed by exactly its owned property list at the identity\n"
        "   the install journal recorded for it; a label already proven\n"
        "   absent is skipped, and a foreign or unevidenced label refuses\n"
        "   and is preserved rather than booted out. A present log file is\n"
        "   removed only once the install journal records that exact log\n"
        "   path — evidence captured durably at install time, alongside\n"
        "   the job that writes it — with an identity matching that\n"
        "   service's proven property-list identity; a log with no such\n"
        "   evidence is preserved, never deleted by path alone. Only once\n"
        "   every probe above has passed is serve state reset; only then\n"
        "   are both jobs booted out and their property lists and log\n"
        "   files removed in reverse start order, the bootstrap is\n"
        "   removed, and the install journal is removed once every\n"
        "   recorded entry is terminal. Missing ownership evidence for any\n"
        "   resource, a foreign or modified resource, an unprovable\n"
        "   identity, or an unresolved journal refuses before touching\n"
        "   anything — including the serve reset — and leaves every\n"
        "   resource untouched.\n"
        "\n"
        "## Status\n"
        "\n"
        "- `hermes-orchestrator deploy-status ... --execute`\n"
        f"{launchctl_prints}\n"
        "- `tailscale serve status --json`\n"
        "- `tailscale funnel status` (must report nothing enabled)\n"
        "\n"
        "## Recovery\n"
        "\n"
        "- `tailscale serve reset` reverts all serve configuration at any\n"
        "  time; local services keep running.\n"
        "- Every executed install records its ownership claims in\n"
        "  install-journal.json (inside the rendered directory) before each\n"
        "  change, and the content identity (a SHA-256 digest of the exact\n"
        "  property list bytes) alongside every applied resource. After a\n"
        "  refusal or an interruption, re-run\n"
        "  `hermes-orchestrator deploy-install ... --execute`: the journal\n"
        "  is validated first, each recorded claim is probed, resources the\n"
        "  journal proves this attempt applied are compensated exactly —\n"
        "  only after the recorded identity matches what is currently\n"
        "  present — and provably absent ones are marked unapplied. A fresh\n"
        "  attempt begins only once every recorded claim is resolved.\n"
        "- A merely claimed resource is never removed: if something now\n"
        "  exists at a claimed path or label without applied evidence, the\n"
        "  command refuses and preserves the claim so you can determine\n"
        "  ownership by hand before retrying.\n"
        "- A replacement is never removed either: if the file at an applied\n"
        "  path no longer matches the recorded identity, or the job under\n"
        "  an applied label is not backed by the owned property list, the\n"
        "  command refuses, preserves the resource and the journal entry,\n"
        "  and leaves ownership for you to determine by hand.\n"
        "- When a probe or compensation cannot prove the state, the command\n"
        "  refuses and preserves the unresolved entries as residual;\n"
        "  inspect those resources by hand before retrying.\n"
        "- A malformed or unrecognized journal refuses before any command\n"
        "  runs; investigate it manually and never delete it until the\n"
        "  listed resources have been confirmed safe.\n"
        "- `hermes-orchestrator deploy-uninstall ... --execute` restores the\n"
        "  pre-install state for every resource this install owns: both\n"
        "  property lists and the labels they load, the installed\n"
        "  bootstrap, the install journal, and the two services' log\n"
        "  files. Removal of EVERY one of those resources — not only a\n"
        "  loaded label's bootout — requires durable evidence from the\n"
        "  install journal that this installation owns the exact resource;\n"
        "  a resource is never removed merely because it occupies an\n"
        "  expected path or happens to match the currently rendered bytes.\n"
        "  Every probe — the journal, then the bootstrap's and each\n"
        "  property list's existence and content identity, then each\n"
        "  service's loaded-label ownership and each of its log paths'\n"
        "  ownership — runs before any mutation, including the serve\n"
        "  reset. Absence proceeds (nothing to remove, and a label or log\n"
        "  already proven absent is skipped without ever being booted out\n"
        "  or deleted); a present bootstrap or property list must match\n"
        "  the journal's own recorded identity for that exact resource AND\n"
        "  the identity this install applies AND the live content, or the\n"
        "  command refuses — `bootstrap_unowned` / `plist_unowned` when\n"
        "  the journal holds no entry for a present resource at all, or\n"
        "  `bootstrap_conflict` / `plist_foreign` when the journal, the\n"
        "  render, or the live file disagree — and preserves it for you to\n"
        "  resolve by hand. A loaded label is booted out only once the\n"
        "  install journal holds an identity for it, the job is backed by\n"
        "  exactly the owned property list path, and that list's current\n"
        "  identity matches what the journal recorded; otherwise the\n"
        "  command refuses (`label_unowned` with no recorded identity,\n"
        "  `label_foreign` when the backing path differs, `plist_foreign`\n"
        "  when the identity differs) and never boots the label out by\n"
        "  presence or label name alone. A present log file is removed\n"
        "  only once the install journal records that exact log path\n"
        "  (captured durably at install time, never inferred from the\n"
        "  path alone) with an identity matching that service's proven\n"
        "  property-list identity; otherwise the command refuses\n"
        "  `log_unowned` (no journal entry) or `log_foreign` (a\n"
        "  disagreeing one) and preserves the log. A probe that can prove\n"
        "  neither absence nor identity also refuses (`bootstrap_uncertain`,\n"
        "  `plist_uncertain`, `label_uncertain`, or `log_uncertain`) rather\n"
        "  than guessing. An unresolved install journal refuses\n"
        "  `journal_unresolved`, and a malformed one refuses\n"
        "  `journal_unrecoverable`, before anything is touched.\n"
        "  `deploy-status ... --execute` afterward proves the absence of\n"
        "  every owned resource it can still probe.\n"
    )


#: Documented placeholder paths for the checked-in operator runbook
#: (docs/operations/remote-access.md); never used for a real install.
_CANONICAL_BINARY = PurePosixPath("/usr/local/bin/hermes-orchestrator")
_CANONICAL_CONFIG_REPO = PurePosixPath("/path/to/hermes-orchestrator")
_CANONICAL_STATE_DIR = PurePosixPath("/Users/you/.local/share/hermes-orchestrator")
_CANONICAL_LOG_DIR = PurePosixPath("/Users/you/Library/Logs/hermes-orchestrator")
_CANONICAL_CONSOLE_PORT = 8787

#: Prepended verbatim (followed by a blank line) only when rendering the
#: checked-in doc; never passed when rendering OPERATOR.md into a real
#: deploy-render output directory.
GENERATED_DOC_BANNER = (
    "<!-- Generated by hermes_orchestrator.deploy.lifecycle.render_runbook "
    "from canonical_inventory(); do not hand-edit, regenerate instead. -->"
)


def canonical_inventory() -> tuple[ServiceSpec, ServiceSpec]:
    """The documented placeholder inventory rendered into the checked-in
    operator runbook (docs/operations/remote-access.md); never used for
    a real install."""

    return standard_inventory(
        binary=_CANONICAL_BINARY,
        config_repo=_CANONICAL_CONFIG_REPO,
        state_dir=_CANONICAL_STATE_DIR,
        log_dir=_CANONICAL_LOG_DIR,
        console_port=_CANONICAL_CONSOLE_PORT,
    )


def render_runbook(
    inventory: Sequence[ServiceSpec], *, console_port: int, banner: str | None = None
) -> str:
    """Public entry point over the pure runbook renderer.

    ``banner``, when given, is prepended verbatim followed by a blank
    line; it exists only so the checked-in doc
    (docs/operations/remote-access.md) can carry a generated-file
    notice. Artifacts written by :func:`render_artifacts` never pass it.
    """

    body = _render_runbook(inventory, console_port=console_port)
    if banner is None:
        return body
    return f"{banner}\n\n{body}"


def render_artifacts(
    inventory: Sequence[ServiceSpec],
    output_dir: Path,
    *,
    console_port: int,
    bootstrap: str | None = None,
    harness: str | None = None,
) -> tuple[Path, ...]:
    output_dir.mkdir(parents=True, exist_ok=True)
    paths: list[Path] = []
    if bootstrap is not None:
        bootstrap_path = output_dir / BOOTSTRAP_FILENAME
        bootstrap_path.write_text(bootstrap, encoding="utf-8")
        # cp preserves the source mode, so the executable bit installs
        # with the file and no separate chmod mutation is needed.
        bootstrap_path.chmod(0o755)
        paths.append(bootstrap_path)
    if harness is not None:
        harness_path = output_dir / HARNESS_FILENAME
        harness_path.write_text(harness, encoding="utf-8")
        harness_path.chmod(0o755)
        paths.append(harness_path)
    for spec in inventory:
        plist_path = output_dir / f"{spec.label}.plist"
        plist_path.write_bytes(render_plist(spec))
        paths.append(plist_path)
    conf_path = output_dir / "hermes-newsyslog.conf"
    conf_path.write_text(render_newsyslog_conf(inventory))
    paths.append(conf_path)
    serve_plan_path = output_dir / "serve-plan.json"
    serve_plan_path.write_text(
        json.dumps(
            {
                "backend": f"http://127.0.0.1:{console_port}",
                "enable": list(serve_enable_argv(console_port)),
                "status": list(serve_status_argv()),
                "reset": list(serve_reset_argv()),
                "funnel_status": list(funnel_status_argv()),
            },
            indent=2,
        )
        + "\n"
    )
    paths.append(serve_plan_path)
    runbook_path = output_dir / "OPERATOR.md"
    runbook_path.write_text(_render_runbook(inventory, console_port=console_port))
    paths.append(runbook_path)
    return tuple(paths)
