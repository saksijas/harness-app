"""M4S Task 11: the egress namespaces and their hosts files (spec §5.3, §5.4).

`switchboard egress render` (Task 10's CLI) writes these files as the daemon
user into the staging dir. `deploy/egress-setup` (root) re-validates them and
installs `/etc/switchboard/egress/<ns>.hosts` (root:sbproxy 0640, read by
that namespace's proxy) plus a world-readable `<ns>.sha256`, which the daemon
compares at every session open (runtimes/egress.check_ready).

Namespaces:
- `sb-ro`: every read-only role, the orchestrator brain, account probes and
  logins. Hosts: the union of `egress.model_hosts`.
- `sb-b-<alias>`: one per repo with a `validation` block (a delivery repo),
  for that repo's build runs. Hosts: the model hosts plus the repo's
  `egress.hosts`. A repo without a validation block has none: its manual
  build runs use `sb-ro` (plan Decisions).
- (Connectors Task 7) `sb-mcp`: sessions with subscription connectors that
  are not a delivery repo's build run (the orchestrator's own session, an
  opted-in repo's planner). Only when `connectors:` lists a connector.
  Hosts: the model hosts plus `connectors.hosts` of each runtime with a
  connector listed. A repo with `connectors: true` adds the same hosts to
  its `sb-b-<alias>`. `sb-ro` never changes.

A hosts file is the line `# sha256 <hex>`, then one host per line, sorted,
each ending in `\\n`. `<hex>` is the sha256 of every byte after the header
line, which is what `tail -n +2 FILE | sha256sum` prints, so egress-setup can
recompute it without importing this package. The `namespaces` file lists
the namespaces, sorted, one per line, with no header. Nothing but hostnames
and namespace names is ever written (no path, no secret: E3).
"""

import hashlib
import os
import tempfile
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from switchboard.egress.hosts import is_valid_host

# The one namespace-name rule, the proxy's (Task 7; `fullmatch`):
# `sb-(ro|mcp|b-[a-z0-9][a-z0-9-]{0,23})`. deploy/sb-netns-exec and
# egress-setup check the same in bash (Task 10 pins theirs to NS_RE.pattern).
from switchboard.egress.proxy import NS_RE

RO_NS = "sb-ro"
MCP_NS = "sb-mcp"  # Connectors Task 7
BUILDER_PREFIX = "sb-b-"
HOSTS_SUFFIX = ".hosts"
NAMESPACES_FILE = "namespaces"
HEADER = "# sha256 "
FILE_MODE = 0o640
ALIAS_FIX = (
    "give the repo an alias of lowercase letters, digits and '-' (at most "
    "24 characters, not starting with '-') in repos.yaml"
)


def ns_for_repo(alias: str) -> str:
    """`sb-b-<alias>`; ValueError when the alias cannot name a namespace
    (NS_RE, the proxy's and the launcher's rule)."""
    if not isinstance(alias, str) or not NS_RE.fullmatch(BUILDER_PREFIX + alias):
        shown = alias[:64] if isinstance(alias, str) else type(alias).__name__
        raise ValueError(
            f"repo alias {shown!r} cannot name an egress namespace "
            f"(sb-b-<alias>): {ALIAS_FIX}"
        )
    return BUILDER_PREFIX + alias


def has_builder_namespace(repo: Any) -> bool:
    """A delivery repo (a `validation` block) gets `sb-b-<alias>`."""
    return repo is not None and repo.validation is not None


def model_hosts(config: Any) -> tuple[str, ...]:
    return tuple(config.settings.egress.all_model_hosts())


def builder_hosts(config: Any, repo: Any) -> tuple[str, ...]:
    """What a builder namespace's proxy allows: model hosts plus the repo's
    (Connectors Task 7: plus the connector hosts when the repo opted in)."""
    extra = connector_hosts(config) if getattr(repo, "connectors", False) else ()
    return tuple(sorted({*model_hosts(config), *repo.egress.hosts, *extra}))


# Connectors Task 7
def connector_hosts(config: Any) -> tuple[str, ...]:
    """`connectors.hosts` of every runtime with a connector listed."""
    return tuple(config.settings.connectors.hosts_of(("claude", "codex")))


def mcp_hosts(config: Any) -> tuple[str, ...]:
    """What `sb-mcp`'s proxy allows: the model hosts plus connector_hosts."""
    return tuple(sorted({*model_hosts(config), *connector_hosts(config)}))


def has_mcp_namespace(config: Any) -> bool:
    return bool(config.settings.connectors.any())


# end Connectors Task 7


def namespaces_for(config: Any) -> dict[str, tuple[str, ...]]:
    """{namespace: sorted hosts}, sorted by name: `sb-ro`, `sb-mcp` when a
    connector is listed, and one builder namespace per delivery repo.
    ValueError naming every delivery repo whose alias cannot name a
    namespace (doctor reports it, Task 14)."""
    out: dict[str, tuple[str, ...]] = {RO_NS: model_hosts(config)}
    if has_mcp_namespace(config):  # Connectors Task 7
        out[MCP_NS] = mcp_hosts(config)
    bad: list[str] = []
    for repo in config.repos:
        if not has_builder_namespace(repo):
            continue
        try:
            ns = ns_for_repo(repo.alias)
        except ValueError:
            bad.append(repr(repo.alias[:64]))
            continue
        out[ns] = builder_hosts(config, repo)
    if bad:
        raise ValueError(
            f"repo alias {', '.join(bad)} cannot name an egress namespace "
            f"(sb-b-<alias>): {ALIAS_FIX}"
        )
    return dict(sorted(out.items()))


def hosts_body(hosts: Iterable[str]) -> str:
    return "".join(f"{h}\n" for h in hosts)


def content_sha256(hosts: Iterable[str]) -> str:
    """The sha256 of a hosts file's body (the lines after its header)."""
    return hashlib.sha256(hosts_body(hosts).encode("ascii")).hexdigest()


def hosts_file(hosts: tuple[str, ...]) -> str:
    for host in hosts:  # validated at config load; checked again (E3)
        if not is_valid_host(host):
            raise ValueError(f"not an exact hostname: {host[:80]!r}")
    return f"{HEADER}{content_sha256(hosts)}\n{hosts_body(hosts)}"


def render(config: Any) -> dict[str, str]:
    """{file name: content}, sorted by name: `namespaces` and one
    `<ns>.hosts` per namespace. Byte-identical for the same config.
    ValueError for a namespace with no host (the proxy refuses such a file:
    `egress.model_hosts` emptied)."""
    spaces = namespaces_for(config)
    files = {NAMESPACES_FILE: "".join(f"{ns}\n" for ns in spaces)}
    for ns, hosts in spaces.items():
        if not hosts:
            raise ValueError(
                f"egress namespace {ns} would allow no host: egress.model_hosts "
                "must list the model and login hosts"
            )
        files[ns + HOSTS_SUFFIX] = hosts_file(hosts)
    return dict(sorted(files.items()))


def write_staging(config: Any, out_dir: Path) -> list[Path]:
    """Write `render(config)` into `out_dir` (created if missing), each file
    0640 through a temp file and a rename, so egress-setup never reads half
    a file and a symlink planted at a name is replaced, never followed.
    Never deletes: a namespace that left the config keeps its file (the
    `namespaces` list no longer names it). The written paths, sorted."""
    files = render(config)
    out_dir.mkdir(parents=True, exist_ok=True)
    written: list[Path] = []
    for name, text in files.items():
        target = out_dir / name
        # A fresh name (O_EXCL): nothing planted is opened or followed.
        fd, tmp = tempfile.mkstemp(dir=out_dir, prefix=f".{name}.", suffix=".tmp")
        with os.fdopen(fd, "w", encoding="ascii", newline="") as f:
            os.fchmod(f.fileno(), FILE_MODE)  # whatever the umask
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, target)
        written.append(target)
    return written
