"""``jobs migrate-launchd``: move the extra launch agents into the daemon
(INFRA-559).

Three launchd jobs besides the daemon's own existed on the operator host:

* ``com.josystem.usage-census`` becomes the scheduled job ``usage-census``
  in ``config/jobs.yaml``, with the plist's own ``ProgramArguments``,
  ``StartInterval``/``StartCalendarInterval``, ``WorkingDirectory`` and
  ``EnvironmentVariables``.
* ``com.josystem.hermes-operations`` (``serve-console``) becomes the
  supervised ``console`` entry, with the plist's own command.
* ``com.josystem.token-cost`` becomes the scheduled job ``token-cost``
  with the plist's own daily ``StartCalendarInterval`` (23:51). Its
  command is the launcher's ``token-cost --record`` subcommand (the
  INFRA-439 ``token_cost`` module), not the plist's retired script, so it
  runs as a child process with a timeout like every other job.
* The INFRA-555 ``token-census`` job (daily 23:55, the launcher's
  ``token-census`` subcommand) is added with them; it has no plist. An
  existing ``token-census`` entry is kept as the operator wrote it.

Every command runs through the installed launcher with the live config
root and state dir (:class:`HarnessCommand`), and the CLI refuses
``jobs_config_root_unproven`` before any effect unless ``--repo-root`` is
the config root that launcher -- and so the daemon -- loads.

``--dry-run`` reads and reports; it writes nothing and runs no
``launchctl`` command that changes anything (it probes nothing either).
``--apply`` first computes the whole plan (every plist/config refusal
happens before any effect), then for each plist still in LaunchAgents
boots the label out (``launchctl bootout``, skipped when ``launchctl
print`` proves it is not loaded) and moves the plist to
``<state_dir>/jobs/launchd-retired/``, and only when every label is
retired writes ``config/jobs.yaml``. So a partial failure never leaves a
config entry beside a still-loaded launchd job (runtime activation
restarts the daemon on every merge, which would then run both). The plan
reads each plist from LaunchAgents or, once moved, from the retired
directory, so a re-run after a partial failure converges on the same
entries. Plist keys other than ``ProgramArguments``/``Program``, the
schedule, ``WorkingDirectory`` and ``EnvironmentVariables`` (for example
``KeepAlive``, ``RunAtLoad``, ``StandardOutPath``) are dropped, not
refused; each step lists them under ``dropped`` (token-cost also drops
its ``ProgramArguments``: the launcher subcommand replaces the script).
``launchctl`` is always an injected runner, so tests never reach the real launchd.
"""

from __future__ import annotations

import os
import plistlib
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from hermes_orchestrator.background_jobs import (
    JOBS_CONFIG_FILENAME,
    BackgroundJobConfig,
    ConsoleSupervisionConfig,
    JobsConfig,
    JobsConfigError,
    jobs_config_document,
    load_jobs_config,
)
from hermes_orchestrator.integrity_check import (
    INTEGRITY_CHECK_DAILY_AT,
    INTEGRITY_CHECK_JOB_NAME,
)
from hermes_orchestrator.stall_surface import (
    STALL_SUMMARY_RELATIVE_PATH,
    STALL_SURFACE_INTERVAL_SECONDS,
    STALL_SURFACE_JOB_NAME,
)

CENSUS_LABEL = "com.josystem.usage-census"
CENSUS_JOB_NAME = "usage-census"
OPERATIONS_LABEL = "com.josystem.hermes-operations"
TOKEN_COST_LABEL = "com.josystem.token-cost"
TOKEN_COST_JOB_NAME = "token-cost"
#: INFRA-555: the per-task cost census, scheduled after token-cost.
TOKEN_CENSUS_JOB_NAME = "token-census"
TOKEN_CENSUS_DAILY_AT = "23:55"
DEFAULT_TOKEN_COST_WINDOW = "24"
MIGRATED_LABELS = (CENSUS_LABEL, OPERATIONS_LABEL, TOKEN_COST_LABEL)
RETIRED_DIRNAME = "launchd-retired"
#: The plist keys a migrated entry carries; every other key is dropped
#: (and reported) -- the daemon supervises, logs and schedules itself.
CARRIED_KEYS = frozenset(
    {
        "Label",
        "ProgramArguments",
        "Program",
        "StartInterval",
        "StartCalendarInterval",
        "WorkingDirectory",
        "EnvironmentVariables",
    }
)

#: ``launchctl print`` exit status for "could not find service".
LAUNCHCTL_NOT_LOADED = 113
LAUNCHCTL_TIMEOUT_SECONDS = 90
#: A daily job's default timeout, and the margin an interval job's
#: default timeout leaves before its next slot.
DAILY_TIMEOUT_SECONDS = 3600
INTERVAL_TIMEOUT_MARGIN_SECONDS = 60

_SECRET_MARKERS = ("token", "password", "secret", "api_key", "apikey", "keychain")

#: ``argv -> exit status``; production runs ``/bin/launchctl``.
LaunchctlRunner = Callable[[Sequence[str]], int]


@dataclass(frozen=True, slots=True)
class HarnessCommand:
    """How a migrated job runs harness code: the installed launcher (it
    execs the ACTIVE runtime) with the live config root and state dir."""

    launcher: Path
    repo_root: Path
    state_dir: Path

    def argv(self, *words: str) -> tuple[str, ...]:
        return (
            str(self.launcher),
            "--repo-root",
            str(self.repo_root),
            "--state-dir",
            str(self.state_dir),
            *words,
        )


def prove_config_root(repo_root: Path, launcher_root: str | None) -> Path:
    """``repo_root`` when it is the config root the installed launcher
    (and so the daemon) loads and has a ``config/`` directory; else one of
    three refusals, split (INFRA-559 follow-up) so each names a clear
    that actually clears it rather than re-raising the same refusal:

    * ``jobs_launcher_unrendered`` -- the launcher has no PROJECT= line
      at all, so no root can be compared; only re-rendering the launcher
      (``deploy-install --execute``) gives it one.
    * ``jobs_config_dir_missing`` -- the launcher's root is ``repo_root``
      already, it just has no ``config/`` yet; creating that directory
      clears it, a plain retry of ``migrate-launchd`` would not.
    * ``jobs_config_root_unproven`` -- the launcher names a different,
      real root; re-running with ``--repo-root`` set to it clears it.

    Runs before any effect."""

    requested = repo_root.expanduser().resolve(strict=False)
    if launcher_root is None:
        raise JobsMigrationRefused(
            "jobs_launcher_unrendered",
            "the installed launcher has no PROJECT= line, so the daemon's "
            "config root is unknown; nothing was run, moved or written",
        )
    live = Path(launcher_root).expanduser().resolve(strict=False)
    if requested != live:
        raise JobsMigrationRefused(
            "jobs_config_root_unproven",
            f"--repo-root {requested} is not the daemon's config root {live} "
            "(the launcher's PROJECT=); nothing was run, moved or written",
        )
    if not (live / "config").is_dir():
        raise JobsMigrationRefused(
            "jobs_config_dir_missing",
            f"{live / 'config'} does not exist; nothing was run, moved or "
            "written",
        )
    return live


class JobsMigrationRefused(RuntimeError):
    """A typed refusal; see :mod:`hermes_orchestrator.refusals`."""

    def __init__(self, code: str, detail: str) -> None:
        super().__init__(f"{code}: {detail}")
        self.code = code
        self.detail = detail


@dataclass(frozen=True, slots=True)
class LabelStep:
    label: str
    plist: str
    #: ``job`` (a scheduled entry), ``console`` or ``absent`` (no plist
    #: in LaunchAgents or the retired directory).
    action: str
    entry: Mapping[str, Any] | None = None
    #: Filled by apply: ``booted_out``, ``not_loaded``, ``retired_to:<path>``
    #: or ``already_retired``.
    effects: tuple[str, ...] = ()
    #: Where the plist was read: ``launch_agents`` (still to retire),
    #: ``retired`` (moved by an earlier apply) or ``absent``.
    location: str = "launch_agents"
    #: Plist keys the entry does not carry (see :data:`CARRIED_KEYS`).
    dropped: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class MigrationPlan:
    config_path: str
    config_changed: bool
    config_after: Mapping[str, Any]
    steps: tuple[LabelStep, ...]
    applied: bool = False
    launchctl: tuple[tuple[str, ...], ...] = field(default=())
    #: Entries with no plist (INFRA-555 ``token-census``): each is
    #: ``{name, status: added|kept, entry}``.
    added: tuple[Mapping[str, Any], ...] = ()

    def as_dict(self) -> dict[str, Any]:
        return {
            "applied": self.applied,
            "config_path": self.config_path,
            "config_changed": self.config_changed,
            "config_after": dict(self.config_after),
            "steps": [
                {
                    "label": step.label,
                    "plist": step.plist,
                    "action": step.action,
                    "entry": None if step.entry is None else dict(step.entry),
                    "effects": list(step.effects),
                    "location": step.location,
                    "dropped": list(step.dropped),
                }
                for step in self.steps
            ],
            "launchctl": [list(argv) for argv in self.launchctl],
            "added": [dict(item) for item in self.added],
        }


def _read_plist(path: Path) -> dict[str, Any]:
    try:
        with path.open("rb") as stream:
            document = plistlib.load(stream)
    except (OSError, plistlib.InvalidFileException, ValueError) as error:
        raise JobsMigrationRefused(
            "launchd_plist_unsupported", f"{path}: unreadable plist ({error})"
        ) from error
    if not isinstance(document, dict):
        raise JobsMigrationRefused(
            "launchd_plist_unsupported", f"{path}: plist root is not a dict"
        )
    return document


def _command(path: Path, document: Mapping[str, Any]) -> tuple[str, ...]:
    argv = document.get("ProgramArguments")
    if not argv and isinstance(document.get("Program"), str):
        argv = [document["Program"]]
    if not isinstance(argv, list) or not argv or not all(
        isinstance(word, str) for word in argv
    ):
        raise JobsMigrationRefused(
            "launchd_plist_unsupported", f"{path}: no ProgramArguments"
        )
    return tuple(argv)


def _environment(path: Path, document: Mapping[str, Any]) -> dict[str, str]:
    raw = document.get("EnvironmentVariables") or {}
    if not isinstance(raw, dict):
        raise JobsMigrationRefused(
            "launchd_plist_unsupported", f"{path}: EnvironmentVariables not a dict"
        )
    for key in raw:
        if any(marker in str(key).lower() for marker in _SECRET_MARKERS):
            raise JobsMigrationRefused(
                "launchd_plist_unsupported",
                f"{path}: environment key {key!r} looks secret-bearing; "
                "config/jobs.yaml never carries secrets",
            )
    return {str(key): str(value) for key, value in raw.items()}


def _schedule(path: Path, document: Mapping[str, Any]) -> dict[str, Any]:
    interval = document.get("StartInterval")
    calendar = document.get("StartCalendarInterval")
    if isinstance(interval, int) and calendar is None:
        return {
            "interval_seconds": interval,
            "timeout_seconds": max(60, interval - INTERVAL_TIMEOUT_MARGIN_SECONDS),
        }
    if (
        interval is None
        and isinstance(calendar, dict)
        and set(calendar) == {"Hour", "Minute"}
    ):
        return {
            "daily_at": f"{int(calendar['Hour']):02d}:{int(calendar['Minute']):02d}",
            "timeout_seconds": DAILY_TIMEOUT_SECONDS,
        }
    raise JobsMigrationRefused(
        "launchd_plist_unsupported",
        f"{path}: schedule is neither a StartInterval nor a daily "
        "StartCalendarInterval {Hour, Minute}",
    )


def _optional(document: Mapping[str, Any]) -> dict[str, Any]:
    extra: dict[str, Any] = {}
    directory = document.get("WorkingDirectory")
    if isinstance(directory, str):
        extra["working_directory"] = directory
    return extra


def _token_cost_window(argv: Sequence[str]) -> str:
    """The retired script's window argument (``token-cost.py 24
    --record``), else the INFRA-439 default."""

    for word in argv[1:]:
        try:
            float(word)
        except ValueError:
            continue
        return word
    return DEFAULT_TOKEN_COST_WINDOW


def _merge_job(
    jobs: dict[str, BackgroundJobConfig], candidate: BackgroundJobConfig
) -> None:
    existing = jobs.get(candidate.name)
    if existing is not None and existing != candidate:
        raise JobsMigrationRefused(
            "jobs_entry_conflict",
            f"config/jobs.yaml already has a different {candidate.name!r} entry",
        )
    jobs[candidate.name] = candidate


def token_census_job(harness: HarnessCommand) -> BackgroundJobConfig:
    """INFRA-555's daily census, run through the launcher."""

    return BackgroundJobConfig(
        name=TOKEN_CENSUS_JOB_NAME,
        command=harness.argv(
            "token-census",
            "--out",
            str(harness.state_dir / "usage" / "token-latest.md"),
            "--db",
            str(harness.state_dir / "state.db"),
            "--projects-config",
            str(harness.repo_root / "config" / "projects.yaml"),
        ),
        daily_at=TOKEN_CENSUS_DAILY_AT,
        timeout_seconds=DAILY_TIMEOUT_SECONDS,
    )


def stall_surface_job(harness: HarnessCommand) -> BackgroundJobConfig:
    """INFRA-578's stall surface, run through the launcher like every
    other harness job. No plist exists for it (it never was a launchd
    job); it is added the same way the INFRA-555 census was."""

    return BackgroundJobConfig(
        name=STALL_SURFACE_JOB_NAME,
        command=harness.argv(
            "stall-surface",
            "--out",
            str(harness.state_dir / STALL_SUMMARY_RELATIVE_PATH),
            "--db",
            str(harness.state_dir / "state.db"),
        ),
        interval_seconds=STALL_SURFACE_INTERVAL_SECONDS,
        timeout_seconds=max(
            60, STALL_SURFACE_INTERVAL_SECONDS - INTERVAL_TIMEOUT_MARGIN_SECONDS
        ),
    )


def integrity_check_job(harness: HarnessCommand) -> BackgroundJobConfig:
    """INFRA-616's daily full ``PRAGMA integrity_check``, moved off the
    startup path (startup runs ``quick_check``). No plist exists for it;
    it is added the same way the INFRA-555 census was."""

    return BackgroundJobConfig(
        name=INTEGRITY_CHECK_JOB_NAME,
        command=harness.argv(
            "tools",
            "integrity-check",
            "--db",
            str(harness.state_dir / "state.db"),
        ),
        daily_at=INTEGRITY_CHECK_DAILY_AT,
        timeout_seconds=DAILY_TIMEOUT_SECONDS,
    )


def plan_migration(
    *,
    config_dir: Path,
    launch_agents_dir: Path,
    harness: HarnessCommand,
    retired_dir: Path | None = None,
) -> tuple[MigrationPlan, JobsConfig]:
    """Read the plists (from LaunchAgents, else from ``retired_dir``) and
    ``config/jobs.yaml``; write nothing."""

    try:
        current = load_jobs_config(config_dir)
    except JobsConfigError as error:
        raise JobsMigrationRefused("jobs_config_invalid", str(error)) from error
    jobs = {job.name: job for job in current.jobs}
    console = current.console
    steps: list[LabelStep] = []
    for label in MIGRATED_LABELS:
        path = launch_agents_dir / f"{label}.plist"
        location = "launch_agents"
        if not path.exists():
            retired = None if retired_dir is None else retired_dir / path.name
            if retired is None or not retired.exists():
                steps.append(LabelStep(label, str(path), "absent", location="absent"))
                continue
            path, location = retired, "retired"
        document = _read_plist(path)
        dropped = tuple(sorted(str(key) for key in document if key not in CARRIED_KEYS))
        command = _command(path, document)
        if label == TOKEN_COST_LABEL:
            # The plist's script is retired with it; the job runs the
            # launcher's ``token-cost --record`` on the plist's schedule.
            candidate = BackgroundJobConfig.model_validate(
                {
                    "name": TOKEN_COST_JOB_NAME,
                    "command": harness.argv(
                        "token-cost",
                        "--record",
                        "--window-hours",
                        _token_cost_window(command),
                    ),
                    **_schedule(path, document),
                }
            )
            _merge_job(jobs, candidate)
            dropped = tuple(
                sorted(
                    str(key)
                    for key in document
                    if key not in {"Label", "StartInterval", "StartCalendarInterval"}
                )
            )
            steps.append(
                LabelStep(
                    label,
                    str(path),
                    "job",
                    candidate.model_dump(mode="json", exclude_defaults=True),
                    location=location,
                    dropped=dropped,
                )
            )
            continue
        environment = _environment(path, document)
        if label == CENSUS_LABEL:
            candidate = BackgroundJobConfig.model_validate(
                {
                    "name": CENSUS_JOB_NAME,
                    "command": command,
                    **_schedule(path, document),
                    **_optional(document),
                    **({"environment": environment} if environment else {}),
                }
            )
            _merge_job(jobs, candidate)
            entry = candidate.model_dump(mode="json", exclude_defaults=True)
            steps.append(
                LabelStep(
                    label, str(path), "job", entry, location=location, dropped=dropped
                )
            )
        else:
            candidate_console = ConsoleSupervisionConfig.model_validate(
                {
                    "command": command,
                    **_optional(document),
                    **({"environment": environment} if environment else {}),
                }
            )
            if console is not None and console.command != candidate_console.command:
                raise JobsMigrationRefused(
                    "jobs_entry_conflict",
                    "config/jobs.yaml already has a different console entry",
                )
            console = console or candidate_console
            entry = console.model_dump(mode="json", exclude_defaults=True)
            steps.append(
                LabelStep(
                    label,
                    str(path),
                    "console",
                    entry,
                    location=location,
                    dropped=dropped,
                )
            )
    # INFRA-555: no plist exists for the census; an entry the operator
    # already wrote is kept as is.
    census = jobs.get(TOKEN_CENSUS_JOB_NAME)
    status = "kept"
    if census is None:
        census = jobs[TOKEN_CENSUS_JOB_NAME] = token_census_job(harness)
        status = "added"
    # INFRA-578: the stall surface has no plist either; same rule.
    stalls = jobs.get(STALL_SURFACE_JOB_NAME)
    stalls_status = "kept"
    if stalls is None:
        stalls = jobs[STALL_SURFACE_JOB_NAME] = stall_surface_job(harness)
        stalls_status = "added"
    # INFRA-616: the full integrity check has no plist either; same rule.
    integrity = jobs.get(INTEGRITY_CHECK_JOB_NAME)
    integrity_status = "kept"
    if integrity is None:
        integrity = jobs[INTEGRITY_CHECK_JOB_NAME] = integrity_check_job(harness)
        integrity_status = "added"
    added = (
        {
            "name": TOKEN_CENSUS_JOB_NAME,
            "status": status,
            "entry": census.model_dump(mode="json", exclude_defaults=True),
        },
        {
            "name": STALL_SURFACE_JOB_NAME,
            "status": stalls_status,
            "entry": stalls.model_dump(mode="json", exclude_defaults=True),
        },
        {
            "name": INTEGRITY_CHECK_JOB_NAME,
            "status": integrity_status,
            "entry": integrity.model_dump(mode="json", exclude_defaults=True),
        },
    )
    after = JobsConfig(jobs=tuple(jobs.values()), console=console)
    plan = MigrationPlan(
        config_path=str(config_dir / JOBS_CONFIG_FILENAME),
        config_changed=after != current,
        config_after=jobs_config_document(after),
        steps=tuple(steps),
        added=added,
    )
    return plan, after


def _write_config(path: Path, config: JobsConfig) -> None:
    text = (
        "# INFRA-559: jobs the daemon schedules and supervises. Written by\n"
        "# `jobs migrate-launchd --apply`; the daemon reads it at start.\n"
        + yaml.safe_dump(jobs_config_document(config), sort_keys=False)
    )
    temporary = path.with_suffix(".yaml.tmp")
    temporary.write_text(text, encoding="utf-8")
    temporary.replace(path)


def apply_migration(
    *,
    config_dir: Path,
    launch_agents_dir: Path,
    state_dir: Path,
    harness: HarnessCommand,
    launchctl: LaunchctlRunner,
    uid: int | None = None,
) -> MigrationPlan:
    """Boot out and retire each plist still in LaunchAgents, then -- only
    once every label is retired -- write the entries."""

    retired_dir = state_dir / "jobs" / RETIRED_DIRNAME
    plan, after = plan_migration(
        config_dir=config_dir,
        launch_agents_dir=launch_agents_dir,
        harness=harness,
        retired_dir=retired_dir,
    )
    domain = f"gui/{os.getuid() if uid is None else uid}"
    ran: list[tuple[str, ...]] = []
    steps: list[LabelStep] = []
    for step in plan.steps:
        if step.location == "absent":
            steps.append(step)
            continue
        if step.location == "retired":
            steps.append(_with_effects(step, ("already_retired",)))
            continue
        effects: list[str] = []
        target = f"{domain}/{step.label}"
        probe = ("launchctl", "print", target)
        ran.append(probe)
        status = launchctl(probe)
        if status == 0:
            bootout = ("launchctl", "bootout", target)
            ran.append(bootout)
            code = launchctl(bootout)
            if code != 0:
                raise JobsMigrationRefused(
                    "launchctl_bootout_failed",
                    f"launchctl bootout {target} exited {code}; the plist is "
                    "left in place",
                )
            effects.append("booted_out")
        elif status == LAUNCHCTL_NOT_LOADED:
            effects.append("not_loaded")
        else:
            raise JobsMigrationRefused(
                "launchctl_bootout_failed",
                f"launchctl print {target} exited {status}; load state "
                "unproven, the plist is left in place",
            )
        destination = retired_dir / Path(step.plist).name
        try:
            retired_dir.mkdir(parents=True, exist_ok=True)
            Path(step.plist).replace(destination)
        except OSError as error:
            # The label is unloaded but its plist stays in LaunchAgents;
            # a re-run finds it not loaded (113) and moves it then.
            raise JobsMigrationRefused(
                "launchctl_bootout_failed",
                f"moving {step.plist} to {destination} failed ({error}); "
                f"{target} is unloaded and its plist is left in place",
            ) from error
        effects.append(f"retired_to:{destination}")
        steps.append(_with_effects(step, tuple(effects)))
    if plan.config_changed:
        _write_config(config_dir / JOBS_CONFIG_FILENAME, after)
    return MigrationPlan(
        config_path=plan.config_path,
        config_changed=plan.config_changed,
        config_after=plan.config_after,
        steps=tuple(steps),
        applied=True,
        launchctl=tuple(ran),
        added=plan.added,
    )


def _with_effects(step: LabelStep, effects: tuple[str, ...]) -> LabelStep:
    return LabelStep(
        step.label,
        step.plist,
        step.action,
        step.entry,
        effects,
        location=step.location,
        dropped=step.dropped,
    )


def run_launchctl(argv: Sequence[str]) -> int:
    """The production runner: ``/bin/launchctl`` with a bounded wait. A
    hung ``launchctl`` is the typed ``launchctl_bootout_failed`` refusal
    (load state unproven), never an unhandled exception."""

    import subprocess

    try:
        completed = subprocess.run(
            ["/bin/launchctl", *argv[1:]],
            check=False,
            capture_output=True,
            timeout=LAUNCHCTL_TIMEOUT_SECONDS,
        )
    except subprocess.TimeoutExpired as error:
        raise JobsMigrationRefused(
            "launchctl_bootout_failed",
            f"{' '.join(argv)} did not finish within "
            f"{LAUNCHCTL_TIMEOUT_SECONDS}s; load state unproven, the plist "
            "is left in place",
        ) from error
    except OSError as error:
        raise JobsMigrationRefused(
            "launchctl_bootout_failed",
            f"{' '.join(argv)} could not run ({error}); load state "
            "unproven, the plist is left in place",
        ) from error
    return completed.returncode
