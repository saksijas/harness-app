"""Pure launchd service specs, plist rendering, and newsyslog generation."""

import plistlib
import re
import shlex
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import PurePosixPath

LOOPBACK_HOST = "127.0.0.1"

_LABEL_NAMESPACE = "com.josystem.hermes"
_THROTTLE_FLOOR = 30
_PORT_MIN = 1024
_PORT_MAX = 65535
_FORBIDDEN_MARKERS = ("token", "password", "api_key", "secret", "keychain", "signing")

_ORCHESTRATOR_LABEL = "com.josystem.hermes-orchestrator"
_OPERATIONS_LABEL = "com.josystem.hermes-operations"
_PHOTON_LABEL = "com.josystem.hermes-photon"

# A non-empty label suffix must start with a dash and stay lowercase
# alphanumeric-with-dashes so the appended label still satisfies the
# ``_LABEL_NAMESPACE`` prefix rule and is safe to embed in a plist
# filename and a launchctl label argument.
LABEL_SUFFIX_PATTERN = re.compile(r"^-[a-z0-9][a-z0-9-]{0,40}$")


def _validate_label_suffix(label_suffix: str) -> None:
    if label_suffix == "":
        return
    if not LABEL_SUFFIX_PATTERN.fullmatch(label_suffix):
        raise ValueError(
            "label_suffix must be empty or match "
            f"{LABEL_SUFFIX_PATTERN.pattern!r} (got {label_suffix!r})"
        )


# The supervised jobs' public labels: the activation apply protocol
# restarts and health-verifies BOTH as one fleet.
ORCHESTRATOR_LABEL = _ORCHESTRATOR_LABEL
OPERATIONS_LABEL = _OPERATIONS_LABEL
# The opt-in Photon command gateway job (INFRA-179): installed as its
# own single-service fleet, never as part of the standard inventory,
# because it can only run where the Photon Keychain allowlist, project
# credential and sidecar are provisioned. It is activation-bound like
# the other two, so activation apply restarts it WHEN it is loaded.
PHOTON_LABEL = _PHOTON_LABEL
# Mirrors ``remote.photon_sidecar.DEFAULT_SIDECAR_PORT`` (distinct from
# Hermes Agent's own sidecar on 8789); kept literal here so this module
# stays free of the remote package.
DEFAULT_PHOTON_SIDECAR_PORT = 8790

BOOTSTRAP_FILENAME = "hermes-bootstrap"

# launchd provides a minimal environment; the rendered bootstrap pins
# the operator PATH the runtime needs (claude, uv, codex, git).
BOOTSTRAP_PATH = (
    "/Applications/Codex.app/Contents/Resources:"
    "$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:"
    "/usr/bin:/bin:/usr/sbin:/sbin"
)

# The `harness` launcher (INFRA-341): a single durable operator entry
# point installed at ~/.local/bin/harness, rendered and installed through
# deploy exactly like `hermes-bootstrap`. Running it ensures both Hermes
# services are up and the one cmux startup workspace (coordinator beside
# the browser operations console) is created/adopted/restored and
# focused. It never starts or resumes anything the operator explicitly
# stopped: it only proves the two launchd jobs are loaded and the
# console answers over HTTP, then hands off to the durable bootstrap,
# which itself honours the durable system_operating_state.
HARNESS_FILENAME = "harness"

# Bounded health wait: this many attempts at this interval (seconds)
# before the harness gives up and reports a clear, non-zero-exit
# failure rather than handing control to a console that never came up.
_HARNESS_HEALTH_ATTEMPTS = 20
_HARNESS_HEALTH_INTERVAL_SECONDS = 0.5

# Sol correction a2dcdd61, packet 1: the launcher must never call the
# fence-taking ``orchestrator-workspace ensure``, which fails with
# "workspace lifecycle fence is held" against the running daemon's own
# ``daemon.lock``. It hands off instead to the NON-MUTATING
# ``orchestrator-workspace focus``, which reads the daemon-committed
# binding without the fence, waits up to this many seconds for the
# daemon's own reconciliation to commit one, focuses it exactly once,
# and exits non-zero otherwise.
_HARNESS_FOCUS_WAIT_SECONDS = 90

# INFRA-603: SHA-256 of the exact hand-written ``~/.local/bin/harness``
# shim the operator installed on 2026-09-14 (382 bytes, a regular file,
# never rendered by deploy and never recorded in the install journal).
# It runs ``launchctl kickstart -k gui/$uid/com.josystem.hermes-orchestrator``
# (or bootstraps that plist) on EVERY invocation whatever its arguments,
# so ``harness credential list`` restarted the daemon. It is the one
# foreign content ``deploy-install --harness-only`` may replace; any other
# unknown content still refuses ``harness_conflict``.
LEGACY_KICKSTART_HARNESS_SHA256 = (
    "64097de1c809b2c0821e4abb71cd808f933d36d0d14becf32468f382cbcbd719"
)


def render_harness(
    *,
    bootstrap: PurePosixPath,
    orchestrator_label: str,
    operations_label: str,
    launch_agents_dir: PurePosixPath,
    console_port: int = 8787,
    dispatch_args: bool = True,
) -> str:
    """Render the durable ``harness`` launcher script.

    INFRA-603: with any argument at all (``dispatch_args``, the default)
    the script's first command is ``exec "<bootstrap>" "$@"`` -- the CLI,
    with no ``launchctl``, ``curl`` or ``id`` call -- so ``harness --help``
    and ``harness credential list`` never touch launchd. Only a bare
    ``harness`` runs the bring-up described below, byte-for-byte the
    INFRA-341 body. ``dispatch_args=False`` renders that INFRA-341 script
    exactly (no dispatch block); it exists only so an install can
    recognise that prior rendering as an owned, replaceable identity.

    For each service, in dependency order (orchestrator, then
    operations): if its label is already loaded, ``launchctl kickstart``
    it WITHOUT ``-k`` -- a no-op against an already-running job, and a
    plain start for one that is loaded but stopped, so a healthy running
    daemon is never killed; if it is not loaded, ``launchctl bootstrap``
    it from its installed plist in ``launch_agents_dir``. Each of these
    calls fails fast: a non-zero ``launchctl`` exit is propagated
    verbatim (``exit "$status"``) with a clear stderr line naming the
    label and the step (kickstart or bootstrap) before any further
    command runs, rather than being silently overwritten by the next
    command's own status.

    Once both services have been ensured, the script waits (bounded:
    ``_HARNESS_HEALTH_ATTEMPTS`` tries at ``_HARNESS_HEALTH_INTERVAL_SECONDS``
    apart) for the operations console's real HTTP boundary
    (``http://127.0.0.1:<console_port>/healthz``) to answer exactly 200,
    and exits non-zero with a clear message if it never does.

    A 200 from ``/healthz`` alone cannot distinguish both jobs being
    genuinely operable from a stale or unrelated process answering the
    same port, so after the health wait the script runs a real
    postcondition against each label: ``launchctl print
    gui/$user_id/<label>`` must both succeed and show the job actually
    running (``state = running`` with a ``pid = <n>`` -- the exact
    fields ``launchctl print`` reports on this macOS for a running job).
    This never kills or restarts a job (no ``-k``, no extra
    kickstart/bootstrap) -- it only observes; a job that fails this
    check exits the script non-zero with a clear message before any
    hand-off.

    Only once both jobs are proven operable does it hand off -- via
    ``exec``, through the worktree-independent bootstrap -- to the
    NON-MUTATING ``orchestrator-workspace focus --wait
    _HARNESS_FOCUS_WAIT_SECONDS --json``. Because this is an ``exec``,
    the launcher's own exit status and stdout become exactly this
    command's: whatever JSON it prints on success or failure is the
    last thing the launcher prints, and its exit code is the launcher's
    exit code. This command reads the daemon-committed workspace
    binding without taking the mutating workspace lifecycle fence
    (``ensure`` takes that fence and fails against the running daemon's
    own ``daemon.lock`` with "workspace lifecycle fence is held"), waits
    up to that many seconds for the daemon's own reconciliation to
    commit one, focuses it exactly once, and exits non-zero otherwise.
    The launcher never calls ``orchestrator-workspace ensure``.

    It never runs ``system-resume`` and never touches project pauses:
    the daemon itself honours the durable system_operating_state, and an
    operator sees held/paused state (and how to resume) in the
    operations console, not in this script. No token, cookie, or secret
    ever appears in this script, its arguments, or anything it prints.
    """
    if not _PORT_MIN <= console_port <= _PORT_MAX:
        raise UnsafeServiceSpec("port_out_of_range")
    ensure_calls = "\n".join(
        f'ensure_running "{label}" "{launch_agents_dir / f"{label}.plist"}"'
        for label in (orchestrator_label, operations_label)
    )
    postcondition_calls = "\n".join(
        f'require_operable "{label}"'
        for label in (orchestrator_label, operations_label)
    )
    healthz_url = f"http://127.0.0.1:{console_port}/healthz"
    dispatch = (
        (
            "# Any argument: run the CLI through the bootstrap; launchd is\n"
            "# never touched. Only a bare `harness` runs the bring-up below.\n"
            'if [ "$#" -gt 0 ]; then\n'
            f'  exec {shlex.quote(str(bootstrap))} "$@"\n'
            "fi\n"
        )
        if dispatch_args
        else ""
    )
    return (
        "#!/bin/sh\n"
        "# Rendered by hermes-orchestrator deploy-render; installed by\n"
        "# deploy-install. Do not edit by hand.\n"
        f"{dispatch}"
        f"export PATH={BOOTSTRAP_PATH}\n"
        # Resolved through the fixed PATH just exported (never the
        # inherited one) so a stub placed at $HOME/.local/bin -- the one
        # writable, test-controllable directory in that fixed list --
        # can intercept these calls under test; production resolves the
        # exact same real binaries every time, from the same hardened,
        # script-controlled PATH.
        "user_id=$(id -u)\n"
        "\n"
        "ensure_running() {\n"
        '  label="$1"\n'
        '  plist="$2"\n'
        '  service="gui/$user_id/$label"\n'
        '  if launchctl print "$service" >/dev/null 2>&1; then\n'
        "    # Loaded already: kickstart with no -k starts a stopped job\n"
        "    # and is a no-op against one that is already running.\n"
        '    launchctl kickstart "$service"\n'
        "    status=$?\n"
        '    if [ "$status" -ne 0 ]; then\n'
        '      echo "harness: launchctl kickstart failed for $label '
        '(exit $status)" >&2\n'
        '      exit "$status"\n'
        "    fi\n"
        "  else\n"
        '    launchctl bootstrap "gui/$user_id" "$plist"\n'
        "    status=$?\n"
        '    if [ "$status" -ne 0 ]; then\n'
        '      echo "harness: launchctl bootstrap failed for $label '
        '(exit $status)" >&2\n'
        '      exit "$status"\n'
        "    fi\n"
        "  fi\n"
        "}\n"
        "\n"
        "require_operable() {\n"
        '  label="$1"\n'
        '  service="gui/$user_id/$label"\n'
        '  output=$(launchctl print "$service" 2>/dev/null)\n'
        "  status=$?\n"
        '  if [ "$status" -ne 0 ]; then\n'
        '    echo "harness: $label is not loaded after startup '
        '(launchctl print $service exited $status)" >&2\n'
        "    exit 1\n"
        "  fi\n"
        "  if ! printf '%s\\n' \"$output\" | "
        "/usr/bin/grep -Eq 'state = running'; then\n"
        '    echo "harness: $label is not running after startup '
        '(launchctl print $service showed no running state)" >&2\n'
        "    exit 1\n"
        "  fi\n"
        "  if ! printf '%s\\n' \"$output\" | "
        "/usr/bin/grep -Eq 'pid = [0-9]+'; then\n"
        '    echo "harness: $label has no running pid after startup '
        '(launchctl print $service showed no pid)" >&2\n'
        "    exit 1\n"
        "  fi\n"
        "}\n"
        "\n"
        "wait_healthy() {\n"
        "  attempt=0\n"
        f'  while [ "$attempt" -lt {_HARNESS_HEALTH_ATTEMPTS} ]; do\n'
        '    code=$(curl -s -o /dev/null -w "%{http_code}" '
        f'"{healthz_url}" 2>/dev/null)\n'
        '    if [ "$code" = "200" ]; then\n'
        "      return 0\n"
        "    fi\n"
        "    attempt=$((attempt + 1))\n"
        f"    sleep {_HARNESS_HEALTH_INTERVAL_SECONDS}\n"
        "  done\n"
        "  return 1\n"
        "}\n"
        "\n"
        f"{ensure_calls}\n"
        "\n"
        "if ! wait_healthy; then\n"
        '  echo "harness: operations console never became healthy at '
        f'{healthz_url}" >&2\n'
        "  exit 1\n"
        "fi\n"
        "\n"
        f"{postcondition_calls}\n"
        "\n"
        f"exec {bootstrap} orchestrator-workspace focus "
        f"--wait {_HARNESS_FOCUS_WAIT_SECONDS} --json\n"
    )


def render_bootstrap(
    *,
    uv_binary: PurePosixPath,
    config_repo: PurePosixPath,
    state_dir: PurePosixPath,
) -> str:
    """Render the durable, worktree-independent launchd entry script.

    The script reads the derived ACTIVE pointer the activator maintains
    beside the immutable runtime artifacts (the WAL state database is
    not shell-readable; runtime-exec re-resolves the durable ledger
    read-only anyway) and execs the CLI from that artifact; with no
    activation yet, the durable config clone is the bootstrap fallback.
    It never references any disposable issue worktree.
    """

    return (
        "#!/bin/sh\n"
        "# Rendered by hermes-orchestrator deploy-render; installed by\n"
        "# deploy-install. Do not edit by hand.\n"
        f"export PATH={BOOTSTRAP_PATH}\n"
        f'ACTIVE=$(cat "{state_dir}/runtimes/ACTIVE" 2>/dev/null || true)\n'
        f'PROJECT="{config_repo}"\n'
        'if [ -n "$ACTIVE" ] && [ -f "$ACTIVE/pyproject.toml" ]; then\n'
        '  PROJECT="$ACTIVE"\n'
        "fi\n"
        f'exec {uv_binary} run --project "$PROJECT" hermes-orchestrator '
        '"$@"\n'
    )


class UnsafeServiceSpec(Exception):
    """A service specification violated a safety invariant; static code only."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@dataclass(frozen=True, slots=True)
class LoopbackListener:
    """A loopback-only TCP listener; the host is always ``LOOPBACK_HOST``."""

    port: int

    def __post_init__(self) -> None:
        if not _PORT_MIN <= self.port <= _PORT_MAX:
            raise UnsafeServiceSpec("port_out_of_range")


@dataclass(frozen=True, slots=True, kw_only=True)
class ServiceSpec:
    """A validated launchd service specification; construction fails closed."""

    label: str
    program_arguments: tuple[str, ...]
    working_directory: PurePosixPath
    log_dir: PurePosixPath
    listener: LoopbackListener | None
    depends_on: tuple[str, ...] = ()
    throttle_seconds: int = 30
    entrypoint_subcommand: str

    def __post_init__(self) -> None:
        if not self.label.startswith(_LABEL_NAMESPACE):
            raise UnsafeServiceSpec("label_outside_namespace")
        if (
            not self.program_arguments
            or not PurePosixPath(self.program_arguments[0]).is_absolute()
        ):
            raise UnsafeServiceSpec("program_not_absolute")
        if self.throttle_seconds < _THROTTLE_FLOOR:
            raise UnsafeServiceSpec("throttle_below_floor")
        if self.listener is not None:
            quadruple = ("--host", LOOPBACK_HOST, "--port", str(self.listener.port))
            arguments = self.program_arguments
            windows = (
                arguments[index : index + 4] for index in range(len(arguments) - 3)
            )
            if quadruple not in windows:
                raise UnsafeServiceSpec("non_loopback_bind")
        for argument in self.program_arguments:
            lowered = argument.lower()
            if any(marker in lowered for marker in _FORBIDDEN_MARKERS):
                raise UnsafeServiceSpec("environment_forbidden")
        if not self.log_dir.is_absolute():
            raise UnsafeServiceSpec("log_path_outside_log_dir")
        for log_path in (self.stdout_path, self.stderr_path):
            if log_path.parent != self.log_dir:
                raise UnsafeServiceSpec("log_path_outside_log_dir")

    @property
    def stdout_path(self) -> PurePosixPath:
        return self.log_dir / f"{self.label}.out.log"

    @property
    def stderr_path(self) -> PurePosixPath:
        return self.log_dir / f"{self.label}.err.log"

    @property
    def log_paths(self) -> tuple[PurePosixPath, PurePosixPath]:
        """Both log files this service owns, in the order launchd writes."""
        return (self.stdout_path, self.stderr_path)


def render_plist(spec: ServiceSpec) -> bytes:
    """Serialize the spec to launchd plist bytes with exactly the safe key set."""
    return plistlib.dumps(
        {
            "Label": spec.label,
            "ProgramArguments": list(spec.program_arguments),
            "WorkingDirectory": str(spec.working_directory),
            "RunAtLoad": True,
            "KeepAlive": {"SuccessfulExit": False},
            "ThrottleInterval": spec.throttle_seconds,
            "ProcessType": "Background",
            "ExitTimeOut": 15,
            "StandardOutPath": str(spec.stdout_path),
            "StandardErrorPath": str(spec.stderr_path),
            "SoftResourceLimits": {"NumberOfFiles": 256},
        }
    )


def standard_inventory(
    *,
    binary: PurePosixPath,
    config_repo: PurePosixPath,
    state_dir: PurePosixPath,
    log_dir: PurePosixPath,
    console_port: int = 8787,
    label_suffix: str = "",
) -> tuple[ServiceSpec, ServiceSpec]:
    """Return the two Hermes service specs in dependency order.

    ``label_suffix``, when non-empty, is appended to both launchd labels
    and to the operations job's ``depends_on`` link, so a second,
    distinct fleet (e.g. for a live install/rollback proof) can be
    installed alongside the standard one without label collisions. It
    must be empty or match ``LABEL_SUFFIX_PATTERN`` so the appended
    label still satisfies the namespace rule enforced in
    ``ServiceSpec.__post_init__``. The empty default renders byte-
    identical output to the pre-suffix behavior.
    """
    _validate_label_suffix(label_suffix)
    orchestrator_label = _ORCHESTRATOR_LABEL + label_suffix
    operations_label = _OPERATIONS_LABEL + label_suffix
    common = (
        str(binary),
        "--repo-root",
        str(config_repo),
        "--state-dir",
        str(state_dir),
    )
    orchestrator = ServiceSpec(
        label=orchestrator_label,
        # The externally supervised job resolves the durable active
        # runtime activation and execs the daemon from that exact
        # checkout (INFRA-195): launchd owns the process lifetime,
        # while which code runs is decided by the validated activation
        # ledger, never by which pane or worktree launched something.
        program_arguments=(*common, "runtime-exec", "--interval", "30"),
        working_directory=state_dir,
        log_dir=log_dir,
        listener=None,
        entrypoint_subcommand="runtime-exec",
    )
    operations = ServiceSpec(
        label=operations_label,
        program_arguments=(
            *common,
            "serve-console",
            "--host",
            LOOPBACK_HOST,
            "--port",
            str(console_port),
        ),
        working_directory=state_dir,
        log_dir=log_dir,
        listener=LoopbackListener(port=console_port),
        depends_on=(orchestrator_label,),
        entrypoint_subcommand="serve-console",
    )
    return (orchestrator, operations)


def photon_inventory(
    *,
    binary: PurePosixPath,
    config_repo: PurePosixPath,
    state_dir: PurePosixPath,
    log_dir: PurePosixPath,
    sidecar_port: int = DEFAULT_PHOTON_SIDECAR_PORT,
    label_suffix: str = "",
) -> tuple[ServiceSpec]:
    """Return the opt-in, single-service Photon command gateway fleet.

    The job runs ``photon-gateway --enable-commands`` through the same
    worktree-independent bootstrap as the standard fleet, so launchd
    owns its lifetime while the activation ledger decides which
    checkout runs. The gateway exits non-zero whenever its own sidecar
    stops (``photon-gateway stopped: sidecar_stopped``) and on every
    startup refusal, and the rendered ``KeepAlive.SuccessfulExit=false``
    plist restarts it after ``ThrottleInterval``; that is the whole
    production lifecycle this fleet adds. It is deliberately NOT part of
    :func:`standard_inventory`: a host without the Photon Keychain
    allowlist, project credential and sidecar would only crash-loop it.

    The gateway spawns its sidecar on loopback ``sidecar_port`` by
    construction (``remote.photon_sidecar.SidecarLaunchPlan``); the job
    itself binds nothing, so ``listener`` stays ``None`` and the port is
    range-checked here. This fleet never observes or owns Tailscale
    serve state (``manage_serve=False`` in the lifecycle plans) and
    never installs the generic Hermes Agent conversational gateway.
    """
    _validate_label_suffix(label_suffix)
    if not _PORT_MIN <= sidecar_port <= _PORT_MAX:
        raise UnsafeServiceSpec("port_out_of_range")
    photon = ServiceSpec(
        label=_PHOTON_LABEL + label_suffix,
        program_arguments=(
            str(binary),
            "--repo-root",
            str(config_repo),
            "--state-dir",
            str(state_dir),
            "photon-gateway",
            "--enable-commands",
            "--sidecar-port",
            str(sidecar_port),
        ),
        working_directory=state_dir,
        log_dir=log_dir,
        listener=None,
        entrypoint_subcommand="photon-gateway",
    )
    return (photon,)


def ordered_labels(inventory: Sequence[ServiceSpec]) -> tuple[str, ...]:
    """Topological start order (stop order is the reverse); fails closed."""
    labels = [spec.label for spec in inventory]
    if len(set(labels)) != len(labels):
        raise UnsafeServiceSpec("duplicate_label")
    known = set(labels)
    for spec in inventory:
        for dependency in spec.depends_on:
            if dependency not in known:
                raise UnsafeServiceSpec("unknown_dependency")
    remaining = {spec.label: set(spec.depends_on) for spec in inventory}
    ordered: list[str] = []
    while remaining:
        ready = [
            label for label in labels if label in remaining and not remaining[label]
        ]
        if not ready:
            raise UnsafeServiceSpec("dependency_cycle")
        for label in ready:
            ordered.append(label)
            del remaining[label]
        for dependencies in remaining.values():
            dependencies.difference_update(ready)
    return tuple(ordered)


def render_newsyslog_conf(inventory: Sequence[ServiceSpec]) -> str:
    """Render one bounded-rotation newsyslog line per service log file."""
    lines = []
    for spec in inventory:
        for log_path in spec.log_paths:
            lines.append(f"{log_path} 640 5 10240 * J")
    return "\n".join(lines) + "\n"
