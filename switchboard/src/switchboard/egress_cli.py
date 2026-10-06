"""M4S Task 10: `switchboard egress render|status|proxy` (spec §5.3, §5.4,
§13).

- `render [--out DIR]`, as the daemon user: writes the staging files
  (egress/render.write_staging) into DIR, else `egress.staging_dir`, else
  /srv/switchboard/egress-staging (the dir deploy/egress-setup reads by
  default), and names the root step that installs them. Only root widens
  an allowlist: `sudo /usr/local/libexec/switchboard/egress-setup`
  re-checks every byte and installs. On a laptop there are no namespaces:
  it says so and exits 0.
- `status`: per namespace the daemon wants, whether a run would start in it
  now (runtimes/egress.check_ready: the namespace, the installed hosts file
  and its sha against what `render` writes now) and the state of its proxy
  socket (`systemctl is-active`); installed namespaces no longer wanted.
  Exit 1 when any is not ready. Laptop: best effort, exit 0.
- `proxy --ns NS --hosts FILE (--systemd-socket | --listen HOST:PORT)`:
  Task 7's proxy (egress/proxy.run). cli.main dispatches it before any
  config is loaded: it runs as sbproxy, which cannot read the config and
  needs none (deploy/switchboard-egress@.service).

Task 14 (doctor) reuses `namespace_status`, `unwanted`, `probe_argv`,
`probe_problems`, PROBE_EXPECTED and PROBE_CHECKS.
"""

import argparse
import json
import os
import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from switchboard.config import add_config_argument
from switchboard.egress import proxy, render
from switchboard.runtimes.egress import (
    FIX,
    INSTALLED_DIR,
    NETNS_DIR,
    EgressNotReady,
    EgressPlan,
    check_ready,
)

# deploy/egress-setup's STAGING literal (a test pins the two equal).
DEFAULT_STAGING = Path("/srv/switchboard/egress-staging")
SETUP = "/usr/local/libexec/switchboard/egress-setup"
LAUNCHER = "/usr/local/libexec/switchboard/sb-netns-exec"
SERVER_ONLY = (
    "egress namespaces are for server mode (worker_user is not set): nothing "
    "to render. On a laptop the Claude Bash sandbox is the only egress limit "
    "(best effort): a builder reaches its repo's egress.hosts, other roles "
    "none."
)
LAPTOP_STATUS = (
    "egress: laptop mode, best effort: no namespaces and no proxy; the Claude "
    "Bash sandbox limits a builder to its repo's egress.hosts and every other "
    "role to none (the CLI's own traffic and Codex are not limited)."
)
OFF_STATUS = (
    "egress: egress.mode off (laptop only): the Claude Bash sandbox keeps "
    "sandbox.network_allowed_domains for every run, as before M4S."
)
# deploy/egress-probe's output for a sealed namespace (doctor's `egress
# probe` line, live checklist L4), and what each key checks.
PROBE_EXPECTED = {
    "allowed_connect": "200",
    "denied_connect": "403",
    "direct_tcp": "blocked",
    "resolver": "blocked",
    "udp_dns": "blocked",
}
PROBE_CHECKS = {
    "allowed_connect": "CONNECT api.anthropic.com:443 through the proxy",
    "denied_connect": "CONNECT example.com:443 refused by the proxy",
    "direct_tcp": "direct TCP to 1.1.1.1:443",
    "resolver": "name resolution inside the namespace",
    "udp_dns": "UDP to 1.1.1.1:53",
}
# M4S final fix B (C2): the host's daemons answer over Unix sockets, which a
# network namespace does not isolate; deploy/sb-netns-exec masks /run.
PROBE_EXPECTED |= {"dbus_socket": "blocked", "resolved_socket": "blocked"}
PROBE_CHECKS |= {
    "dbus_socket": "connect to the system D-Bus socket /run/dbus/system_bus_socket",
    "resolved_socket": (
        "a query on systemd-resolved's socket /run/systemd/resolve/io.systemd.Resolve"
    ),
}
# end M4S final fix B


def add_parsers(sub: argparse._SubParsersAction) -> None:
    egress = sub.add_parser(
        "egress", help="per-role network namespaces and their proxies (server)"
    )
    esub = egress.add_subparsers(dest="egress_command", required=True)
    rend = esub.add_parser(
        "render",
        help="write the namespaces' hosts files for egress-setup (daemon user)",
    )
    rend.add_argument(
        "--out",
        type=Path,
        default=None,
        help=f"default: egress.staging_dir, else {DEFAULT_STAGING}",
    )
    add_config_argument(rend)
    status = esub.add_parser(
        "status", help="namespaces, installed hosts, drift and proxy sockets"
    )
    add_config_argument(status)
    prox = esub.add_parser(
        "proxy",
        help="the allowlisting proxy of one namespace (run by systemd as sbproxy)",
    )
    proxy.add_arguments(prox)


def run_proxy(args: argparse.Namespace) -> int:
    """`egress proxy`: no config (cli.main calls this before loading one)."""
    return proxy.run(args)


def run(args: argparse.Namespace, config: Any) -> int:
    if args.egress_command == "proxy":
        return run_proxy(args)
    if args.egress_command == "render":
        return _render(args, config)
    return _status(config)


def staging_dir(config: Any) -> Path:
    return config.settings.egress.staging_dir or DEFAULT_STAGING


def setup_command(config: Any, out: Path | None = None) -> str:
    """The root step that installs what `render` wrote into `out` (default:
    the configured staging dir)."""
    where = Path(os.path.abspath(out if out is not None else staging_dir(config)))
    if where == DEFAULT_STAGING:
        return f"sudo {SETUP}"
    return f"sudo {SETUP} --staging {where}"


def _server(config: Any) -> bool:
    s = config.settings
    return bool(s.worker_user) and s.egress.mode != "off"


def _render(args: argparse.Namespace, config: Any) -> int:
    if not _server(config):
        print(SERVER_ONLY)
        return 0
    out = args.out if args.out is not None else staging_dir(config)
    try:
        spaces = render.namespaces_for(config)
        render.write_staging(config, out)
    except ValueError as exc:
        print(f"egress render refused: {exc}", file=sys.stderr)
        return 1
    except OSError as exc:
        print(
            f"cannot write the staging dir {out}: {exc.strerror or exc}. "
            f"fix (root): install -d -o switchboard -g switchboard -m 0750 {out}",
            file=sys.stderr,
        )
        return 1
    print(f"wrote the egress staging files to {out}:")
    width = max(len(ns) for ns in spaces)
    for ns, hosts in spaces.items():
        sha = render.content_sha256(hosts)
        print(f"  {ns:<{width}}  {len(hosts)} hosts  sha256 {sha[:12]}")
    print(f"next, as root: {setup_command(config, out)}")
    return 0


def socket_state(unit: str) -> str:
    """`systemctl is-active <unit>`'s word (active, inactive, failed, ...),
    or "unknown" without systemctl."""
    try:
        proc = subprocess.run(
            ["systemctl", "is-active", unit],
            capture_output=True,
            text=True,
            timeout=10,
        )
    except (OSError, subprocess.TimeoutExpired):
        return "unknown"
    return proc.stdout.strip()[:32] or "unknown"


@dataclass(frozen=True)
class NamespaceStatus:
    ns: str
    hosts: int
    sha256: str  # what `egress render` writes now (the daemon's expectation)
    problem: str | None  # check_ready's reason; None: a run would start
    socket: str  # switchboard-egress@<ns>.socket, `systemctl is-active`

    @property
    def ok(self) -> bool:
        return self.problem is None and self.socket == "active"


def namespace_status(
    config: Any,
    *,
    installed_dir: Path | None = None,
    netns_dir: Path | None = None,
    is_active: Callable[[str], str] | None = None,
) -> list[NamespaceStatus]:
    """One row per namespace the daemon wants (render.namespaces_for),
    sorted. ValueError for a delivery repo whose alias cannot name one."""
    installed = installed_dir if installed_dir is not None else INSTALLED_DIR
    netns = netns_dir if netns_dir is not None else NETNS_DIR
    active = is_active if is_active is not None else socket_state
    rows: list[NamespaceStatus] = []
    for ns, hosts in render.namespaces_for(config).items():
        plan = EgressPlan("netns", ns, hosts, (), render.content_sha256(hosts))
        try:
            check_ready(plan, installed, netns)
            problem = None
        except EgressNotReady as exc:
            problem = exc.reason
        sock = active(f"switchboard-egress@{ns}.socket")
        rows.append(NamespaceStatus(ns, len(hosts), plan.hosts_sha256, problem, sock))
    return rows


def unwanted(config: Any, installed_dir: Path | None = None) -> list[str]:
    """Namespaces installed (a `<ns>.hosts` or `<ns>.sha256`) that the
    config no longer wants, sorted; egress-setup leaves them in place."""
    installed = installed_dir if installed_dir is not None else INSTALLED_DIR
    try:
        names = os.listdir(installed)
    except OSError:
        return []
    wanted = set(render.namespaces_for(config))
    found = set()
    for name in names:
        stem, dot, suffix = name.rpartition(".")
        if dot and suffix in ("hosts", "sha256") and render.NS_RE.fullmatch(stem):
            found.add(stem)
    return sorted(found - wanted)


def _status(config: Any) -> int:
    if not config.settings.worker_user:
        print(OFF_STATUS if config.settings.egress.mode == "off" else LAPTOP_STATUS)
        return 0
    try:
        rows = namespace_status(config)
        gone = unwanted(config)
    except ValueError as exc:
        print(f"egress status: {exc}", file=sys.stderr)
        return 1
    print("egress namespaces (server):")
    width = max(len(r.ns) for r in rows)
    for r in rows:
        verdict = "ready" if r.problem is None else f"NOT READY: {r.problem}"
        print(
            f"  {r.ns:<{width}}  {r.hosts} hosts  sha256 {r.sha256[:12]}  "
            f"{verdict}  socket {r.socket}"
        )
    for ns in gone:
        print(f"  no longer wanted: {ns} (left in place)")
    if all(r.ok for r in rows):
        return 0
    print(f"fix: {FIX}")
    custom = setup_command(config)
    if custom != f"sudo {SETUP}":
        print(f"  with this server's staging dir: {custom}")
    return 1


def probe_argv(ns: str) -> list[str]:
    """What doctor runs as root for its `egress probe` line (Task 14)."""
    if not isinstance(ns, str) or not render.NS_RE.fullmatch(ns):
        raise ValueError("not an egress namespace name")
    return [LAUNCHER, ns, "probe", "--"]


def probe_problems(stdout: str) -> list[str]:
    """[] when deploy/egress-probe's JSON line shows the namespace sealed;
    else one line per failed check (values cut short: never trusted)."""
    lines = [ln for ln in stdout.splitlines() if ln.strip()]
    try:
        got = json.loads(lines[-1]) if lines else None
    except ValueError:
        got = None
    if not isinstance(got, dict):
        return ["the egress probe printed no JSON result"]
    problems = []
    for key, want in PROBE_EXPECTED.items():
        have = got.get(key)
        if have != want:
            shown = repr(have)[:40]
            problems.append(f"{PROBE_CHECKS[key]}: got {shown}, expected {want!r}")
    return problems
