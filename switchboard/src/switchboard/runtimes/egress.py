"""M4S Task 11: the egress a run gets, its readiness check and the hop env
(spec §5.3-§5.5; audit 1c, 5b, 5d).

Server mode (`worker_user` set):
- a build run of a delivery repo (a `validation` block) runs in
  `sb-b-<alias>`; every other run (read-only roles, manual build runs on a
  repo without validation, the orchestrator brain, account probes and
  logins) runs in `sb-ro` (egress/render.py);
- before every session open the daemon checks that the namespace exists and
  that the hosts installed for it are the ones `egress render` would write
  now (`<ns>.sha256`, world-readable, written by egress-setup). Otherwise the
  run fails `egress` with the fix line and no CLI process starts: in the
  host namespace the nft backstop would drop its traffic anyway;
- the daemon names the namespace to the sudo hop (`worker-cli`,
  `codex-worker-cli`) through SB_EGRESS_NS only. The root launcher
  (deploy/sb-netns-exec, Task 10) enters it and sets the proxy variables;
  the daemon never passes a proxy variable;
- the Claude Bash sandbox gets the run's hosts and the namespace proxy as its
  upstream (`httpProxyPort`).

Laptop: no namespace and no proxy. The Claude Bash sandbox is the only limit
(best effort, spec §5.5): the repo's hosts for builders, none for anyone
else. `egress.mode: off` (laptop only) keeps the pre-M4S sandbox list.

The proxy's endpoint (Task 7's listener; Task 10's socket unit
`ListenStream=127.0.0.1:3128`) is the one seam with the proxy: PROXY_HOST
and PROXY_PORT below. Nothing here imports the proxy.
"""

import asyncio
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from switchboard.egress import render
from switchboard.runtimes.base import RunRefused, RunSpec

EGRESS_NS_ENV = "SB_EGRESS_NS"
# Where egress-setup installs `<ns>.hosts` / `<ns>.sha256`, and where
# `ip netns add` mounts namespaces. Fixed on a server; tests pass temp dirs
# (RunEgress, check_ready).
INSTALLED_DIR = Path("/etc/switchboard/egress")
NETNS_DIR = Path("/run/netns")
PROXY_HOST = "127.0.0.1"
PROXY_PORT = 3128
# On the run's timeline (a runtime event: RunManager.record_runtime_event
# accepts only `run.runtime.*`): {mode, ns, hosts_sha256}.
EGRESS_EVENT = "run.runtime.egress"
FIX = (
    "run `sudo /usr/local/libexec/switchboard/egress-setup` after "
    "`switchboard egress render`"
)
_MAX_SHA_FILE = 256

Mode = Literal["netns", "laptop", "off"]

# Pair Task 8: what a Pair author reaches besides its repo's hosts: GitHub
# (push, the PR) and Linear (the ticket); the model hosts come with the plan.
PAIR_AUTHOR_HOSTS = (
    "github.com",
    "api.github.com",
    "uploads.github.com",
    "codeload.github.com",
    "api.linear.app",
)
# end Pair Task 8
# agents gh: what a run with gh (RunSpec.gh, laptop only) reaches besides its
# own hosts: the API and the Actions log download. Confirmed live on
# 2026-10-23 (`GH_DEBUG=api gh run view <id> --log-failed`, gh 2.74.2): the
# logs endpoint on api.github.com redirects to results-receiver; nothing
# further. Named hosts only: never a `*.blob.core.windows.net` wildcard (an
# exfil channel). A missing host makes --log-failed fail in the sandbox,
# visibly.
AGENT_GH_HOSTS = (
    "github.com",
    "api.github.com",
    "results-receiver.actions.githubusercontent.com",
)
# end agents gh


class EgressNotReady(RunRefused):
    """The run's namespace is missing or its installed hosts are stale (or
    its repo alias cannot name one): the run fails `egress`."""

    error_kind = "egress"


@dataclass(frozen=True)
class EgressPlan:
    mode: Mode
    ns: str | None  # None on a laptop
    # What the namespace proxy allows (server), or the sandbox domains
    # (laptop: there is no proxy).
    hosts: tuple[str, ...]
    # The Claude Bash sandbox's allowedDomains: the repo's hosts (and
    # sandbox.network_allowed_domains) for builders, () for every other role.
    sandbox_domains: tuple[str, ...]
    hosts_sha256: str  # egress/render.content_sha256(hosts)

    def event_data(self) -> dict[str, Any]:
        return {"mode": self.mode, "ns": self.ns, "hosts_sha256": self.hosts_sha256}


def _plan(
    mode: Mode, ns: str | None, hosts: tuple[str, ...], domains: tuple[str, ...]
) -> EgressPlan:
    return EgressPlan(mode, ns, hosts, domains, render.content_sha256(hosts))


def plan_for(
    capability: str,
    repo: Any,
    config: Any,
    *,
    pair_role: str | None = None,  # Pair Task 8
    connectors: bool = False,  # Connectors Task 7
    gh: bool = False,  # agents gh: the run has gh (RunSpec.gh)
) -> EgressPlan:
    """The egress of a run of `capability` on `repo` (None: no repo). Only
    `build` is a builder: anything else is read-only (fail closed, as
    `decide` and `profile_for`). Raises EgressNotReady for a server build
    run of a delivery repo whose alias cannot name a namespace.
    `connectors` (Connectors Task 7): the session loads subscription
    connectors: on a server it runs in `sb-mcp` unless it is a delivery
    repo's build run (its `sb-b-<alias>` holds the connector hosts too).
    Nothing changes on a laptop: the CLI makes the connector calls, not the
    Bash sandbox. `gh` (agents gh): AGENT_GH_HOSTS join the laptop's (and
    mode off's) sandbox domains; a server never has gh (full access is
    laptop-only), so nothing changes there."""
    s = config.settings
    builder = capability == "build"
    extras = tuple(s.sandbox.network_allowed_domains)
    # Pair Task 8: only the author gets GitHub and Linear (the reviewer is a
    # read-only role: no domains). On a server the namespace's installed hosts
    # stay what `egress render` wrote (the sha check); pair mode is off on a
    # server until its per-task namespaces exist (config.py).
    pair = PAIR_AUTHOR_HOSTS if pair_role == "author" else ()
    # end Pair Task 8
    if gh and not s.worker_user:  # agents gh
        pair = tuple(dict.fromkeys((*pair, *AGENT_GH_HOSTS)))
    if s.egress.mode == "off":  # laptop only (config load refuses it on servers)
        both = tuple(dict.fromkeys((*extras, *pair)))  # Pair Task 8
        return _plan("off", None, both, both)
    domains: tuple[str, ...] = ()
    if builder and repo is not None:
        # Spec §12: network_allowed_domains is added to every builder run.
        domains = tuple(dict.fromkeys((*repo.egress.hosts, *extras)))
    elif builder:
        domains = extras
    domains = tuple(dict.fromkeys((*domains, *pair)))  # Pair Task 8
    if not s.worker_user:
        return _plan("laptop", None, domains, domains)
    if builder and render.has_builder_namespace(repo):
        try:
            ns = render.ns_for_repo(repo.alias)
        except ValueError as exc:
            raise EgressNotReady(str(exc).split(": ", 1)[0], render.ALIAS_FIX) from exc
        return _plan("netns", ns, render.builder_hosts(config, repo), domains)
    # Connectors Task 7: model and connector hosts, no sandbox domain (as
    # sb-ro: a manual build run without validation reaches no repo host).
    if connectors and render.has_mcp_namespace(config):
        return _plan("netns", render.MCP_NS, render.mcp_hosts(config), ())
    # end Connectors Task 7
    # sb-ro: model hosts only, so the sandbox gets nothing either (a manual
    # build run on a repo without validation could reach no repo host).
    return _plan("netns", render.RO_NS, render.model_hosts(config), ())


def _installed_sha(path: Path, ns: str) -> str:
    try:
        with path.open("rb") as f:
            raw = f.read(_MAX_SHA_FILE)
    except FileNotFoundError:
        raise EgressNotReady(
            f"the egress namespace {ns} is not installed (no {path.name})", FIX
        ) from None
    except OSError:
        raise EgressNotReady(
            f"the installed sha of egress namespace {ns} cannot be read", FIX
        ) from None
    words = raw.decode("ascii", "replace").split()
    return words[0] if words else ""


def check_ready(
    plan: EgressPlan,
    installed_dir: Path = INSTALLED_DIR,
    netns_dir: Path = NETNS_DIR,
) -> None:
    """Server: the namespace exists (`<netns_dir>/<ns>`), its hosts file is
    installed (stat only: it is root:sbproxy 0640) and `<ns>.sha256` equals
    `plan.hosts_sha256`; else EgressNotReady with the fix line. A laptop (or
    mode off): nothing to check. Blocking file IO: run it in a thread."""
    if plan.mode != "netns" or plan.ns is None:
        return
    ns = plan.ns
    if not (netns_dir / ns).exists():
        raise EgressNotReady(f"the egress namespace {ns} is not installed", FIX)
    if not (installed_dir / f"{ns}{render.HOSTS_SUFFIX}").exists():
        raise EgressNotReady(f"the egress namespace {ns} has no hosts file", FIX)
    if _installed_sha(installed_dir / f"{ns}.sha256", ns) != plan.hosts_sha256:
        raise EgressNotReady(
            f"the egress hosts changed for {ns} (repos.yaml or egress.model_hosts "
            "since the last egress-setup)",
            FIX,
        )


def hop_env(plan: EgressPlan | None) -> dict[str, str]:
    """{SB_EGRESS_NS: ns} on a server (read by worker-cli and
    codex-worker-cli, never passed to a CLI: the launcher's `env -i` drops
    it); {} on a laptop."""
    if plan is None or plan.mode != "netns" or plan.ns is None:
        return {}
    return {EGRESS_NS_ENV: plan.ns}


def proxy_port(plan: EgressPlan | None) -> int | None:
    """The Claude sandbox's upstream proxy port: the namespace proxy on a
    server, None (the CLI's own filtering proxy) on a laptop."""
    if plan is None or plan.mode != "netns":
        return None
    return PROXY_PORT


@dataclass(frozen=True)
class RunEgress:
    """The daemon's egress wiring for runs of one config (ClaudeRuntime and
    CodexRuntime `.egress`, set by `for_config`). Holds the Config itself:
    `reload_repos` updates its repo list in place, so a run of a repo added
    or changed later gets its current hosts."""

    config: Any
    installed_dir: Path = INSTALLED_DIR
    netns_dir: Path = NETNS_DIR

    def plan(
        self,
        capability: str,
        repo_alias: str | None,
        pair_role: str | None = None,  # Pair Task 8
        connectors: bool = False,  # Connectors Task 7
        gh: bool = False,  # agents gh
    ) -> EgressPlan:
        repo = None
        if repo_alias is not None:
            # An alias that left the config: no repo, so sb-ro (fail closed).
            repo = next((r for r in self.config.repos if r.alias == repo_alias), None)
        # Connectors Task 7: a connector run (never a Pair run, RunManager)
        if connectors:
            kw = {"gh": True} if gh else {}  # agents gh
            return plan_for(capability, repo, self.config, connectors=True, **kw)
        # end Connectors Task 7
        if gh:  # agents gh: only then the keyword (patched plan_for)
            return plan_for(capability, repo, self.config, gh=True)
        if pair_role is None:  # every pre-Pair caller (and patched plan_for)
            return plan_for(capability, repo, self.config)
        return plan_for(capability, repo, self.config, pair_role=pair_role)

    def check(self, plan: EgressPlan) -> None:
        check_ready(plan, self.installed_dir, self.netns_dir)


async def egress_for_run(
    egress: RunEgress | None, callbacks: Any, spec: RunSpec
) -> EgressPlan | None:
    """The checked plan for opening `spec`'s session, recorded on the run's
    timeline (EGRESS_EVENT); None for a runtime without egress wiring
    (tests). Raises EgressNotReady before anything is spawned. Called at
    every open (start, resume, retry)."""
    if egress is None:
        return None
    if spec.connectors:  # Connectors Task 7
        kw = {"gh": True} if spec.gh is not None else {}  # agents gh
        plan = egress.plan(spec.capability, spec.repo_alias, connectors=True, **kw)
    elif spec.gh is not None:  # agents gh (never a Pair run: RunSpec)
        plan = egress.plan(spec.capability, spec.repo_alias, gh=True)
    else:
        plan = egress.plan(  # the event loop's
            spec.capability,
            spec.repo_alias,
            # Pair Task 8; 031 Task 10: a composed agent gets the plain
            # hosts of its capability, never the author's (R-A)
            None if spec.compose_child else spec.pair_role,
        )
    await asyncio.to_thread(egress.check, plan)
    # Test recorders written before M4 Task 13a may lack it; RunManager has it.
    record = getattr(callbacks, "record_runtime_event", None)
    if record is not None:
        await record(spec.run_id, EGRESS_EVENT, plan.event_data())
    return plan
