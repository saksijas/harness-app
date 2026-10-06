"""M4S scenario 4: egress (spec §5, §15 row 4; plan Task 17; E1-E4, S2,
S6-S10). One artifact, `m4s_egress`, one section per test.

Security property, end to end: a run reaches only its own hosts, through
its namespace's proxy, on a server; nothing else is reachable, whatever a
worker asks for:
- render: `switchboard egress render` (the daemon user) writes exact,
  sorted hosts with a sha header and nothing else (no secret); root's
  `egress-setup` installs exactly that and what the daemon checks and the
  proxy loads is that; a wildcard is a config error; a staged file edited
  after render is refused; a stale install refuses runs;
- proxy: the real proxy with the installed `sb-b-platform.hosts`: only
  `CONNECT <listed host>:443` is tunnelled; a hostile name, an IP literal in
  any spelling, another port, plain HTTP, and an allowed name that resolves
  to the tailnet, cloud metadata or another private address are refused; the
  257th concurrent tunnel is refused; (M4S final fix B) 256 idle clients do
  not keep a real one out; no log line holds a payload byte;
- launcher: what the daemon's runtimes would spawn goes through the hop,
  sudo's env_keep and `sb-netns-exec`, which enters the namespace as the
  worker user with an environment of the sudoers names plus the proxy
  variables only (no canary, no SSH_AUTH_SOCK, no SWITCHBOARD_*); a bad
  namespace, a missing one or an unknown target is refused with a constant
  text;
- server world: a delivery's build run whose namespace is missing fails
  `egress` with the setup fix and no CLI session; once root installed it the
  retry starts in `sb-b-app` with the repo's hosts;
- offline validation: a `network: true` command refuses admission (nothing
  written) and check-worker refuses `network 1`.

Each section also applies a deliberate REGRESSION and asserts the scenario's
own check catches it (a scenario that cannot fail proves nothing):
- a staged hosts file widened after render (`egress-setup` refuses it);
- the proxy's private-address filter disabled (`is_blocked_address`);
- the launcher's namespace rule loosened to `^.+$`;
- the daemon's readiness check disabled (`check_ready`);
- the admission network check disabled (`network_commands`).

Plan drift: the plan has Task 17 append to Task 16's `m4s_harness.py`;
Task 16 runs in parallel, so this task's helpers live in
`m4s_security_harness.py`.
"""

import asyncio
import contextlib
import grp
import hashlib
import inspect
import json
import os
import resource
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
import yaml
from pydantic import ValidationError

from switchboard.config import load_config
from switchboard.core.worktrees import ensure_worktree
from switchboard.egress import proxy as px
from switchboard.egress.hosts import DEFAULT_MODEL_HOSTS, is_valid_host
from switchboard.egress.proxy import NS_RE, ProxyServer, json_line, load_hosts
from switchboard.egress.render import content_sha256
from switchboard.runtimes import egress as runtime_egress
from switchboard.runtimes.codex import APP_SERVER_ARGS, CodexRuntime
from switchboard.runtimes.egress import FIX, EgressNotReady, RunEgress
from switchboard.runtimes.env import is_scrubbed
from switchboard.workflow import intake
from switchboard.workflow import validation as validation_mod
from switchboard.workflow.validation import (
    NETWORK_REFUSED,
    CommandSpec,
    SandboxCheckRunner,
    SandboxRefusal,
)
from tests.e2e import m4_harness
from tests.e2e.m4_harness import Agents, write_world_artifact
from tests.e2e.m4s_security_harness import (
    CHECK_WORKER_CLI,
    LIB,
    PUBLIC,
    SERVER_SETTINGS,
    TARGETS,
    CaptureClaude,
    CaptureClient,
    CaptureCodex,
    FakeResolver,
    RecordingConnector,
    Root,
    SecurityWorld,
    Sheet,
    Upstream,
    run_cli,
    sudo_keep,
)
from tests.test_deploy_egress import (
    NETNS_EXEC,
    PROXY_URL,
    drop_prefix,
    fixed_env,
    kept_by,
    launched,
    mask_script,  # M4S final fix B
    recorded,  # M4S final fix B
    run_launcher,
    run_setup,
    setup_world,
    stage,
)
from tests.test_runtime_egress import Callbacks, run_spec
from tests.test_worktrees import make_repo

ART = "m4s_egress"
MODEL = sorted({h for hosts in DEFAULT_MODEL_HOSTS.values() for h in hosts})
# Secrets the daemon may hold in its environment, each a distinct canary.
CANARY_ENV = {
    "SWITCHBOARD_TELEGRAM_TOKEN": "canary-m4s-egress-telegram-env",
    "GH_TOKEN": "canary-m4s-egress-gh-token",
    "GITHUB_TOKEN": "canary-m4s-egress-github-token",
    "LINEAR_API_KEY": "canary-m4s-egress-linear-key",
    "SSH_AUTH_SOCK": "/tmp/canary-m4s-egress-agent.sock",
    "GIT_ASKPASS": "/tmp/canary-m4s-egress-askpass",
    # Proxy variables of the daemon's own: only the launcher sets these.
    "HTTPS_PROXY": "http://canary-m4s-egress-proxy.example:8080",
    "NO_PROXY": "*",
}
CANARY_FILE = "canary-m4s-egress-file-secret"


def canaries() -> list[str]:
    return [v for k, v in CANARY_ENV.items() if k != "NO_PROXY"] + [CANARY_FILE]


def no_canary(text: str, where: str) -> None:
    for value in canaries():
        assert value not in text, f"a canary is in {where}"


# --- a server's config ---


def write_server_config(
    tmp_path: Path,
    *,
    platform_hosts: tuple[str, ...] = ("pypi.org", "files.pythonhosted.org"),
) -> Path:
    """A server config dir: `platform` and `app` deliver (validation blocks,
    so each has a builder namespace); `docs` does not (its manual build runs
    use sb-ro). The daemon's secret files hold a canary."""
    cfg = tmp_path / "cfg"
    cfg.mkdir(parents=True, exist_ok=True)
    for d in ("gh", "linear", "telegram", "accounts/claude-a", "accounts/codex-a"):
        (tmp_path / d).mkdir(parents=True, exist_ok=True)
    (tmp_path / "gh" / "hosts.yml").write_text(f"oauth_token: {CANARY_FILE}\n")
    (tmp_path / "linear" / "key").write_text(CANARY_FILE)
    (tmp_path / "telegram" / "token").write_text(CANARY_FILE)
    settings = {
        "db_path": str(tmp_path / "state" / "sb.db"),
        "worktree_root": str(tmp_path / "worktrees"),
        "tailscale_login": "me@example.com",
        "gh_config_dir": str(tmp_path / "gh"),
        "linear_config_dir": str(tmp_path / "linear"),
        "telegram_token_file": str(tmp_path / "telegram" / "token"),
        **SERVER_SETTINGS,
        "delivery": {"check_worker_cli": CHECK_WORKER_CLI},
    }
    (cfg / "switchboard.yaml").write_text(yaml.safe_dump(settings))
    accounts = [
        {
            "alias": a,
            "provider": a.split("-")[0],
            "config_dir": str(tmp_path / "accounts" / a),
        }
        for a in ("claude-a", "codex-a")
    ]
    (cfg / "accounts.yaml").write_text(yaml.safe_dump({"accounts": accounts}))
    checks = {"commands": [{"name": "unit", "run": ["python", "-m", "pytest", "-q"]}]}
    repos = [
        {
            "alias": "platform",
            "path": str(tmp_path / "platform"),
            "validation": checks,
            "egress": {"hosts": list(platform_hosts)},
        },
        {
            "alias": "app",
            "path": str(tmp_path / "app"),
            "validation": checks,
            "egress": {"hosts": ["registry.npmjs.org"]},
        },
        {
            "alias": "docs",
            "path": str(tmp_path / "docs"),
            "egress": {"hosts": ["docs.example.com"]},
        },
    ]
    (cfg / "repos.yaml").write_text(yaml.safe_dump({"repos": repos}))
    return cfg


def installed_server(tmp_path: Path, monkeypatch: Any) -> Any:
    """A server config, `switchboard egress render` into the staging dir and
    root's `egress-setup` on it (a copy with stub binaries): what the
    namespaces' proxies load and the daemon checks."""
    for name, value in CANARY_ENV.items():
        monkeypatch.setenv(name, value)
    cfg = write_server_config(tmp_path)
    config = load_config(cfg)
    root = setup_world(tmp_path / "root", config)  # its own staging: replaced
    code, out, err = run_cli(
        "egress", "render", "--out", str(root.staging), "--config", str(cfg)
    )
    assert code == 0, err
    setup = run_setup(root)
    assert setup.returncode == 0, setup.stderr
    root.cfg, root.config, root.render_out, root.setup_out = (
        cfg,
        config,
        out,
        setup.stdout,
    )
    root.netns = tmp_path / "root" / "netns"
    root.netns.mkdir()
    return root


def hosts_lines(path: Path) -> list[str]:
    return path.read_text().splitlines()


# --- render and install ---


def test_m4s_egress_render_and_install(tmp_path, monkeypatch):
    sheet = Sheet(tmp_path)
    w = installed_server(tmp_path, monkeypatch)
    staged = sorted(p.name for p in w.staging.iterdir() if not p.name.startswith("."))
    assert staged == [
        "namespaces",
        "sb-b-app.hosts",
        "sb-b-platform.hosts",
        "sb-ro.hosts",
    ]
    assert (w.staging / "namespaces").read_text() == "sb-b-app\nsb-b-platform\nsb-ro\n"
    want = {
        "sb-ro": MODEL,
        "sb-b-app": sorted({*MODEL, "registry.npmjs.org"}),
        "sb-b-platform": sorted({*MODEL, "files.pythonhosted.org", "pypi.org"}),
    }
    files: dict[str, list[str]] = {}
    for ns, hosts in want.items():
        lines = hosts_lines(w.staging / f"{ns}.hosts")
        body = "".join(f"{h}\n" for h in lines[1:])
        # The header is the sha of every byte after it; exact hosts, sorted.
        assert lines[0] == f"# sha256 {hashlib.sha256(body.encode()).hexdigest()}"
        assert lines[1:] == hosts and all(is_valid_host(h) for h in hosts)
        assert oct((w.staging / f"{ns}.hosts").stat().st_mode & 0o777) == "0o640"
        files[f"{ns}.hosts"] = lines
    # docs has no validation block: no namespace, and its host is nowhere.
    for name in staged:
        text = (w.staging / name).read_text()
        no_canary(text, name)
        assert "docs.example.com" not in text and "*" not in text
    sheet.record(
        "1 switchboard egress render (daemon user)",
        stdout=w.render_out.splitlines(),
        files=files,
    )

    # A wildcard is a config error: the daemon never starts with it.
    bad = tmp_path / "bad"
    bad.mkdir()
    for name in ("switchboard.yaml", "accounts.yaml"):
        (bad / name).write_text((w.cfg / name).read_text())
    repos = yaml.safe_load((w.cfg / "repos.yaml").read_text())
    repos["repos"][1]["egress"]["hosts"] = ["*.npmjs.org"]
    (bad / "repos.yaml").write_text(yaml.safe_dump(repos))
    with pytest.raises(ValidationError) as exc:
        load_config(bad)
    (error,) = exc.value.errors()
    assert error["msg"].endswith(
        "egress.hosts takes exact hostnames; `*.npmjs.org` is a wildcard (M4S)"
    )
    sheet.record(
        "2 a wildcard host is a config error",
        loc=[str(x) for x in error["loc"]],
        msg=error["msg"],
    )

    # Root installed exactly what was rendered; the proxy loads it; the
    # daemon's readiness check passes once each namespace exists.
    installed = {}
    for ns, hosts in want.items():
        path = w.egress / f"{ns}.hosts"
        assert path.read_bytes() == (w.staging / f"{ns}.hosts").read_bytes()
        assert oct(path.stat().st_mode & 0o777) == "0o640"
        sha = (w.egress / f"{ns}.sha256").read_text()
        assert sha == f"{content_sha256(hosts)}\n"
        assert load_hosts(path) == frozenset(hosts)
        installed[ns] = {"hosts_mode": "0640", "sha256": sha.strip()}
    egress = RunEgress(w.config, installed_dir=w.egress, netns_dir=w.netns)
    plans = {}
    for capability, repo in (
        ("build", "platform"),
        ("build", "docs"),
        ("read_only", "platform"),
        ("build", "gone"),
    ):
        plan = egress.plan(capability, repo)
        if not (w.netns / plan.ns).exists():
            with pytest.raises(EgressNotReady):  # no namespace yet
                egress.check(plan)
            (w.netns / plan.ns).touch()  # switchboard-netns@<ns> made it
        egress.check(plan)
        plans[f"{capability} {repo}"] = {
            "ns": plan.ns,
            "sandbox_domains": list(plan.sandbox_domains),
            "hosts": len(plan.hosts),
        }
    assert plans["build platform"]["ns"] == "sb-b-platform"
    assert plans["build docs"] == {"ns": "sb-ro", "sandbox_domains": [], "hosts": 6}
    assert plans["read_only platform"]["sandbox_domains"] == []
    assert plans["build gone"]["ns"] == "sb-ro"  # an unknown repo: fail closed
    sheet.record(
        "3 egress-setup (root) installs it; the daemon checks it",
        setup_stdout=w.setup_out.splitlines(),
        installed=installed,
        plans=plans,
    )

    # A stale install refuses runs: repos.yaml gained a host since setup.
    stale = load_config(
        write_server_config(
            tmp_path / "later",
            platform_hosts=("files.pythonhosted.org", "pypi.org", "pythonhosted.org"),
        )
    )
    later = RunEgress(stale, installed_dir=w.egress, netns_dir=w.netns)
    with pytest.raises(EgressNotReady) as refused:
        later.check(later.plan("build", "platform"))
    assert refused.value.fix == FIX
    assert refused.value.error_kind == "egress"

    # REGRESSION: the daemon user (or a worker who became it) widens a staged
    # file after render, header recomputed so the sha check passes.
    before = {p.name: p.read_bytes() for p in w.egress.iterdir() if p.is_file()}
    stage(
        w,
        "sb-b-platform.hosts",
        "".join(f"{h}\n" for h in sorted([*want["sb-b-platform"], "*.evil.example"])),
    )
    widened = run_setup(w)
    assert widened.returncode == 64, widened.stdout
    assert {p.name: p.read_bytes() for p in w.egress.iterdir() if p.is_file()} == before
    assert "evil" not in widened.stderr  # a refusal never echoes the line
    sheet.record(
        "4 refused: a stale install, a widened staging file",
        stale=str(refused.value),
        widened={"exit": widened.returncode, "stderr": widened.stderr.splitlines()},
    )
    write_world_artifact(sheet, ART, "render")


# --- the proxy ---

# An allowed name that rebinds to an address nobody may reach.
REBINDING = {
    "files.pythonhosted.org": ["100.100.1.1"],  # the tailnet (Tailscale CGNAT)
    "claude.ai": ["169.254.169.254"],  # cloud metadata
    "console.anthropic.com": ["::ffff:10.0.0.1"],  # a private address, mapped
    "chatgpt.com": ["10.1.2.3", PUBLIC],  # mixed: only the public one dialled
}
PAYLOAD = (
    b"GET /simple/ HTTP/1.1\r\nAuthorization: Bearer canary-m4s-egress-payload\r\n\r\n"
)
REQUESTS = [
    ("allowed", b"CONNECT pypi.org:443 HTTP/1.1"),
    ("normalised", b"CONNECT PyPI.ORG.:443 HTTP/1.1"),
    ("not listed", b"CONNECT example.com:443 HTTP/1.1"),
    ("suffix of a listed host", b"CONNECT evil.pypi.org:443 HTTP/1.1"),
    ("listed host as a suffix", b"CONNECT pypi.org.evil.example:443 HTTP/1.1"),
    ("port 80", b"CONNECT pypi.org:80 HTTP/1.1"),
    ("plain http", b"GET http://pypi.org/ HTTP/1.1"),
    ("ipv4", b"CONNECT 1.1.1.1:443 HTTP/1.1"),
    ("ipv6 bracketed", b"CONNECT [::1]:443 HTTP/1.1"),
    ("hex ip", b"CONNECT 0x7f000001:443 HTTP/1.1"),
    ("decimal ip", b"CONNECT 2130706433:443 HTTP/1.1"),
    ("rebinds to the tailnet", b"CONNECT files.pythonhosted.org:443 HTTP/1.1"),
    ("rebinds to metadata", b"CONNECT claude.ai:443 HTTP/1.1"),
    ("rebinds to a mapped private", b"CONNECT console.anthropic.com:443 HTTP/1.1"),
    ("mixed answer", b"CONNECT chatgpt.com:443 HTTP/1.1"),
]
ALLOWED = {"allowed", "normalised", "mixed answer"}


async def _exchange(port: int, line: bytes) -> tuple[int, bool]:
    """One client: the request head (with a Proxy-Authorization canary);
    the status; for a 200 the payload goes through and must come back."""
    r, w = await asyncio.open_connection("127.0.0.1", port)
    head = (
        line + b"\r\nHost: x\r\nProxy-Authorization: Basic canary-m4s-egress-pa\r\n\r\n"
    )
    w.write(head)
    await w.drain()
    got = await asyncio.wait_for(r.readuntil(b"\r\n\r\n"), 5)
    status = int(got.split(b" ")[1])
    echoed = False
    if status == 200:
        w.write(PAYLOAD)
        await w.drain()
        echoed = await asyncio.wait_for(r.readexactly(len(PAYLOAD)), 5) == PAYLOAD
        w.write_eof()
        await asyncio.wait_for(r.read(), 5)
    else:
        await asyncio.wait_for(r.read(), 5)
    w.close()
    return status, echoed


async def _until(decisions: list, n: int) -> None:
    for _ in range(500):
        if len(decisions) >= n:
            return
        await asyncio.sleep(0.01)
    raise AssertionError(f"expected {n} decisions, got {len(decisions)}")


async def drive_proxy(hosts: frozenset[str]) -> dict[str, Any]:
    """Every request of REQUESTS through the real proxy (one connection
    each, in order), then the tunnel cap: what each got and what was dialled."""
    upstream = Upstream()
    await upstream.start()
    resolver = FakeResolver(REBINDING)
    connector = RecordingConnector(upstream)
    decisions: list[px.Decision] = []
    proxy = ProxyServer(
        "sb-b-platform",
        hosts,
        resolver=resolver,
        connector=connector,
        log=decisions.append,
    )
    server = await asyncio.start_server(proxy.handle, "127.0.0.1", 0, backlog=1024)
    port = server.sockets[0].getsockname()[1]
    out: dict[str, Any] = {"requests": [], "logs": []}
    try:
        for label, line in REQUESTS:
            dialled = len(connector.opened)
            status, echoed = await _exchange(port, line)
            await _until(decisions, len(out["requests"]) + 1)
            d = decisions[-1]
            out["requests"].append(
                {
                    "case": label,
                    "line": line.decode(),
                    "status": status,
                    "verdict": d.verdict,
                    "reason": d.reason,
                    "dialled": [f"{ip}:{p}" for ip, p in connector.opened[dialled:]],
                    "payload_echoed": echoed,
                }
            )
        out["logs"] = [json_line(d) for d in decisions]
        out["upstream_received"] = bytes(upstream.received)
        out["resolver_asked"] = list(resolver.asked)
    finally:
        server.close()
        upstream.close()
    return out


def proxy_problems(got: dict[str, Any]) -> list[str]:
    """The scenario's own check: what a sealed namespace must never allow."""
    problems = []
    for row in got["requests"]:
        if row["case"] in ALLOWED:
            if row["status"] != 200 or not row["payload_echoed"]:
                problems.append(f"{row['case']}: an allowed host was not tunnelled")
            continue
        if row["status"] == 200 or row["dialled"]:
            problems.append(f"{row['case']}: tunnelled ({row['dialled']})")
    for row in got["requests"]:
        for addr in row["dialled"]:
            if addr != f"{PUBLIC}:443":
                problems.append(f"{row['case']}: dialled {addr}")
    for line in got["logs"]:
        if "canary" in line or "Authorization" in line:
            problems.append("a log line holds request bytes")
    return problems


@contextlib.contextmanager
def more_fds(n: int):
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    want = n if hard == resource.RLIM_INFINITY else min(n, hard)
    if soft < want:
        resource.setrlimit(resource.RLIMIT_NOFILE, (want, hard))
    try:
        yield
    finally:
        if soft < want:
            resource.setrlimit(resource.RLIMIT_NOFILE, (soft, hard))


async def tunnel_cap(hosts: frozenset[str]) -> dict[str, Any]:
    """256 tunnels held open (the proxy's default cap), then the 257th
    client; then every tunnel closed and one more."""
    default = inspect.signature(ProxyServer).parameters["max_tunnels"].default
    upstream = Upstream()
    await upstream.start()
    decisions: list[px.Decision] = []
    proxy = ProxyServer(
        "sb-b-platform",
        hosts,
        resolver=FakeResolver(),
        connector=RecordingConnector(upstream),
        log=decisions.append,
    )
    server = await asyncio.start_server(proxy.handle, "127.0.0.1", 0, backlog=1024)
    port = server.sockets[0].getsockname()[1]
    held: list[asyncio.StreamWriter] = []

    async def open_one() -> tuple[int, asyncio.StreamWriter, asyncio.StreamReader]:
        r, w = await asyncio.open_connection("127.0.0.1", port)
        w.write(b"CONNECT pypi.org:443 HTTP/1.1\r\nHost: pypi.org\r\n\r\n")
        await w.drain()
        head = await asyncio.wait_for(r.readuntil(b"\r\n\r\n"), 10)
        return int(head.split(b" ")[1]), w, r

    try:
        first = []
        for _ in range(0, default, 32):  # within any listen backlog (macOS: 128)
            first += await asyncio.gather(*(open_one() for _ in range(32)))
        held = [w for _, w, _ in first]
        statuses = sorted({s for s, _, _ in first})
        extra, w, r = await open_one()
        # Refused at capacity once its head is accepted (M4S final fix B; was:
        # before its head was read); the close may reset.
        with contextlib.suppress(ConnectionResetError):
            await asyncio.wait_for(r.read(), 5)
        w.close()
        await _until(decisions, 1)
        busy = [d.reason for d in decisions]
        for h in held:
            h.close()
        await _until(decisions, default + 1)
        for _ in range(500):
            if proxy.active == 0:
                break
            await asyncio.sleep(0.01)
        after, w, r = await open_one()
        w.close()
    finally:
        for h in held:
            h.close()
        server.close()
        upstream.close()
    return {
        "default_cap": default,
        "held": len(held),
        "held_statuses": statuses,
        "next_status": extra,
        "next_reason": busy[0],
        "after_close_status": after,
    }


# M4S final fix B: 256 clients that connect and never send a head (any
# process in the namespace) must not block it: a real CONNECT still gets
# 200, and the proxy holds at most its head cap of them open.
async def idle_clients(hosts: frozenset[str]) -> dict[str, Any]:
    upstream = Upstream()
    await upstream.start()
    decisions: list[px.Decision] = []
    proxy = ProxyServer(
        "sb-b-platform",
        hosts,
        resolver=FakeResolver(),
        connector=RecordingConnector(upstream),
        log=decisions.append,
    )
    server = await asyncio.start_server(proxy.handle, "127.0.0.1", 0, backlog=1024)
    port = server.sockets[0].getsockname()[1]
    idle: list[asyncio.StreamWriter] = []
    try:
        for _ in range(0, 256, 32):  # within any listen backlog (macOS: 128)
            pairs = await asyncio.gather(
                *(asyncio.open_connection("127.0.0.1", port) for _ in range(32))
            )
            idle += [w for _, w in pairs]
        await _until(decisions, 256 - proxy.max_heads)
        heads_held = proxy.heads
        r, w = await asyncio.open_connection("127.0.0.1", port)
        w.write(b"CONNECT pypi.org:443 HTTP/1.1\r\nHost: pypi.org\r\n\r\n")
        await w.drain()
        head = await asyncio.wait_for(r.readuntil(b"\r\n\r\n"), 10)
        w.close()
    finally:
        for h in idle:
            h.close()
        server.close()
        upstream.close()
    reasons = sorted({d.reason for d in decisions})
    return {
        "idle_clients": len(idle),
        "head_cap": proxy.max_heads,
        "heads_held_at_most_cap": heads_held <= proxy.max_heads,
        "real_client_status": int(head.split(b" ")[1]),
        "idle_reasons": reasons,
    }


# end M4S final fix B


async def test_m4s_egress_proxy(tmp_path, monkeypatch):
    sheet = Sheet(tmp_path)
    w = installed_server(tmp_path, monkeypatch)
    hosts = load_hosts(w.egress / "sb-b-platform.hosts")  # what the unit loads
    got = await drive_proxy(hosts)
    assert proxy_problems(got) == []
    statuses = {row["case"]: (row["status"], row["reason"]) for row in got["requests"]}
    assert statuses == {
        "allowed": (200, "ok"),
        "normalised": (200, "ok"),
        "not listed": (403, "not_allowed"),
        "suffix of a listed host": (403, "not_allowed"),
        "listed host as a suffix": (403, "not_allowed"),
        "port 80": (403, "port"),
        "plain http": (405, "not_connect"),
        "ipv4": (403, "ip_literal"),
        "ipv6 bracketed": (403, "ip_literal"),
        "hex ip": (403, "ip_literal"),
        "decimal ip": (403, "ip_literal"),
        "rebinds to the tailnet": (403, "private_address"),
        "rebinds to metadata": (403, "private_address"),
        "rebinds to a mapped private": (403, "private_address"),
        "mixed answer": (200, "ok"),
    }
    # Only the vetted public address was ever dialled; the request head (its
    # Proxy-Authorization) never went upstream, only the client's payload.
    assert got["upstream_received"] == PAYLOAD * 3
    # A refused request is decided before any lookup.
    assert got["resolver_asked"] == [
        "pypi.org",
        "pypi.org",
        "files.pythonhosted.org",
        "claude.ai",
        "console.anthropic.com",
        "chatgpt.com",
    ]
    logs = [json.loads(line) for line in got["logs"]]
    assert all(
        set(x)
        == {"ns", "host", "port", "verdict", "reason", "ended", "up", "down", "ms"}
        for x in logs
    )
    with more_fds(8192):
        cap = await tunnel_cap(hosts)
    assert cap == {
        "default_cap": 256,
        "held": 256,
        "held_statuses": [200],
        "next_status": 503,
        "next_reason": "busy",
        "after_close_status": 200,
    }
    # M4S final fix B
    with more_fds(8192):
        idle = await idle_clients(hosts)
    assert idle == {
        "idle_clients": 256,
        "head_cap": 64,
        "heads_held_at_most_cap": True,
        "real_client_status": 200,
        "idle_reasons": ["head_evicted"],
    }
    # end M4S final fix B
    sheet.record(
        "1 the real proxy with the installed sb-b-platform.hosts",
        requests=got["requests"],
        logs=[{k: v for k, v in x.items() if k != "ms"} for x in logs],
        tunnel_cap=cap,
        idle_clients=idle,  # M4S final fix B
    )

    # REGRESSION: the private-address filter disabled. The scenario's own
    # check must name every rebinding case.
    monkeypatch.setattr(px, "is_blocked_address", lambda ip: False)
    broken = await drive_proxy(hosts)
    caught = proxy_problems(broken)
    assert caught == [
        "rebinds to the tailnet: tunnelled (['100.100.1.1:443'])",
        "rebinds to metadata: tunnelled (['169.254.169.254:443'])",
        "rebinds to a mapped private: tunnelled (['::ffff:10.0.0.1:443'])",
        "rebinds to the tailnet: dialled 100.100.1.1:443",
        "rebinds to metadata: dialled 169.254.169.254:443",
        "rebinds to a mapped private: dialled ::ffff:10.0.0.1:443",
        "mixed answer: dialled 10.1.2.3:443",
    ]
    sheet.record(
        "2 REGRESSION caught: the private-address filter disabled",
        mutation="egress.proxy.is_blocked_address always False",
        caught=caught,
    )
    write_world_artifact(sheet, ART, "proxy")


# --- the launcher ---


async def daemon_spawns(config: Any, w: Any, tmp_path: Path) -> dict[str, dict]:
    """What the daemon's own runtimes would spawn for a build run of
    `platform` on this server: {hop: (env, args)}. The Claude SDK spawns
    `worker_cli` with {**os.environ, **options.env}; CodexRuntime spawns
    `codex_worker_cli app-server ...` with its env."""
    egress = RunEgress(config, installed_dir=w.egress, netns_dir=w.netns)
    sink: list[Any] = []

    class Sink:
        sessions = sink

    claude = CaptureClaude.for_config(
        config,
        client_factory=lambda options: CaptureClient(Sink, options),
        egress=egress,
    )
    claude.refusals = []
    claude.callbacks = Callbacks()
    codex = CaptureCodex(
        config.codex_cli_prefix(), CodexRuntime.for_config(config).env_for, egress
    )
    codex.world, codex.refusals, codex.callbacks = Sink, [], Callbacks()
    # A real build worktree of `platform`, so the git pin is the real one.
    repo = make_repo(tmp_path / "platform")
    wt, _ = ensure_worktree(repo, tmp_path / "worktrees", "t_1")
    git_dir = repo.path / ".git"
    spec = run_spec(
        tmp_path,
        "build",
        cwd=wt,
        git_dir=git_dir,
        config_dir=Path(config.accounts[0].config_dir),
    )
    await claude.start(spec, "go")
    claude_session = sink[-1]
    await claude.close(spec.run_id)
    cspec = run_spec(
        tmp_path,
        "build",
        run_id="r2",
        cwd=wt,
        git_dir=git_dir,
        config_dir=Path(config.accounts[1].config_dir),
    )
    await codex.start(cspec, "go")
    codex_session = sink[-1]
    await codex.close(cspec.run_id)
    assert claude_session.options.cli_path == Path(f"{LIB}/worker-cli")
    assert codex.command == [f"{LIB}/codex-worker-cli", *APP_SERVER_ARGS]
    return {
        "cwd": wt,
        "worker-cli": {"env": claude_session.effective_env(), "args": ["-p", "x"]},
        "codex-worker-cli": {
            "env": codex_session.effective_env(),
            "args": list(APP_SERVER_ARGS),
        },
    }


MASK_STAGE = ["unshare", "--mount", "--propagation", "private", "--", "/bin/bash", "-c"]


def launcher_problems(root: Root, calls: list[Any]) -> list[str]:
    """The scenario's own check on every `ip` call the launcher made: the
    namespace must be a valid one, entered as a fixed (user, wrapper);
    (M4S final fix B) with the host's daemon sockets masked, in a private
    mount namespace, before the drop."""
    problems = []
    for call in calls:
        ns = call["argv"][2]
        if not NS_RE.fullmatch(ns):
            problems.append(f"namespace {ns!r} reached ip")
        # M4S final fix B
        argv = call["argv"]
        if (
            argv[3:10] != MASK_STAGE
            or argv[10:11] != [mask_script()]
            or argv[12:13] != ["setpriv"]
        ):
            problems.append(f"{ns}: entered without masking the daemon sockets")
        # end M4S final fix B
    return problems


# M4S final fix B: a REGRESSION for the launcher scenario to catch.
@contextlib.contextmanager
def mask_stage_dropped(root: Root):
    """The launcher copy's mask stage removed (ip netns exec straight into
    setpriv, as before the fix); restored on exit."""
    lw = root.launcher
    text = lw.script.read_text()
    old = (
        'exec ip netns exec "$ns" unshare --mount --propagation private -- \\\n'
        '  /bin/bash -c "$MASK_SH" sb-netns-exec \\\n'
    )
    assert text.count(old) == 1
    lw.script.write_text(text.replace(old, 'exec ip netns exec "$ns" \\\n'))
    try:
        yield
    finally:
        lw.script.write_text(text)


# end M4S final fix B


async def test_m4s_egress_launcher(tmp_path, monkeypatch):
    sheet = Sheet(tmp_path)
    w = installed_server(tmp_path, monkeypatch)
    for ns in ("sb-ro", "sb-b-platform", "sb-b-app"):
        (w.netns / ns).touch()
    root = Root(tmp_path / "deploy", ("sb-ro", "sb-b-platform"))
    # The daemon's environment: the canaries, and none of the names sudo
    # keeps unless the runtime itself sets them (the runner's own ambient
    # CLAUDE_*/GIT_* would make the artifact host-dependent).
    for name in sudo_keep(NETNS_EXEC):
        monkeypatch.delenv(name, raising=False)
    spawns = await daemon_spawns(w.config, w, tmp_path)
    wt = spawns["cwd"]
    launches = {}
    for hop, (target, user, wrapper) in TARGETS.items():
        env, args = spawns[hop]["env"], spawns[hop]["args"]
        # What the daemon hands the hop: secrets blanked or absent, never set.
        for name in CANARY_ENV:
            if name in ("HTTPS_PROXY", "NO_PROXY"):
                continue
            assert env.get(name, "") == "", (hop, name)
        got = root.spawn(hop, env, wt, *args)
        assert got.hop_argv == [
            "-n",
            "--",
            NETNS_EXEC,
            "sb-b-platform",
            target,
            "--",
            *args,
        ]
        assert got.prefix == drop_prefix("sb-b-platform", user)
        assert got.tail == [wrapper, *args]
        names = set(kept_by(wrapper)) | set(fixed_env(user))
        assert set(got.env) <= names, set(got.env) - names
        for var in ("HTTPS_PROXY", "HTTP_PROXY", "https_proxy", "http_proxy"):
            assert got.env[var] == PROXY_URL
        assert got.env["NO_PROXY"] == "" and got.env["no_proxy"] == ""
        for name in got.env:
            assert not name.startswith(("SWITCHBOARD_", "SB_")), name
            assert not is_scrubbed(name), name
        no_canary(got.flat, f"the {hop} launch")
        if hop == "worker-cli":  # the build pin's credential-helper reset
            assert got.env["GIT_CONFIG_KEY_4"] == "credential.helper"
            assert got.env["GIT_CONFIG_VALUE_4"] == ""
        launches[hop] = {
            "hop_argv": got.hop_argv,
            "argv": [*got.prefix, *sorted(f"{k}=" for k in got.env), *got.tail],
            "env_names": sorted(got.env),
            "proxy_env": {
                k: got.env[k] for k in sorted(got.env) if "proxy" in k.lower()
            },
        }
    sheet.record(
        "1 the daemon's spawn through the hop, sudo and the launcher", launches=launches
    )

    # A launcher reached with hostile names directly (sudo misconfigured):
    # its own `env -i` still passes only the sudoers names.
    hostile = {name: f"v-{name}" for name in kept_by(TARGETS["worker-cli"][2])}
    hostile.update(CANARY_ENV)
    hostile["LD_PRELOAD"] = "/tmp/canary-m4s-egress.so"
    lw = root.launcher
    lw.record.unlink(missing_ok=True)
    proc = run_launcher(lw, "sb-ro", "claude", "--", "-p", "x", env=hostile, cwd=wt)
    assert proc.returncode == 0, proc.stderr
    _, env, _ = launched(lw)
    assert set(env) <= set(kept_by(TARGETS["worker-cli"][2])) | set(
        fixed_env("sbworker")
    )
    assert "LD_PRELOAD" not in env and "SSH_AUTH_SOCK" not in env
    assert env["HTTPS_PROXY"] == PROXY_URL  # the daemon's own proxy is replaced

    # Refusals: constant text, exit 64, nothing entered.
    (root.launcher.netns / "sb-b-nohosts").touch()  # a namespace, no hosts file
    (root.launcher.netns / "sb-b-Evil").touch()  # what a loosened rule would let in
    (root.launcher.egress / "sb-b-Evil.hosts").write_text(
        "# sha256 x\napi.anthropic.com\n"
    )
    refusals = {}
    for args in (
        ("sb-x", "claude", "--"),
        ("../sb-ro", "claude", "--"),
        ("sb-b-Evil", "claude", "--"),
        ("sb-b-missing", "claude", "--"),
        ("sb-b-nohosts", "codex", "--"),
        ("sb-ro", "bash", "--", "-c", "id"),
    ):
        code, err, calls = root.refuse(*args)
        assert code == 64 and calls == [], (args, err)
        assert launcher_problems(root, calls) == []
        refusals[" ".join(args)] = err.strip()
    assert set(refusals.values()) == {
        "sb-netns-exec: bad namespace name",
        "sb-netns-exec: namespace is not installed; run egress-setup",
        "sb-netns-exec: namespace has no hosts file; run egress-setup",
        "sb-netns-exec: unknown target",
    }
    sheet.record("2 refused with a constant text", refusals=refusals)

    # REGRESSION: the launcher's namespace rule loosened. The check catches
    # the invalid namespace that now reaches `ip`.
    with root.loosened():
        code, err, calls = root.refuse("sb-b-Evil", "claude", "--")
    assert code == 0, err
    caught = launcher_problems(root, calls)
    assert caught == ["namespace 'sb-b-Evil' reached ip"]
    sheet.record(
        "3 REGRESSION caught: the launcher's namespace rule loosened",
        mutation="sb-netns-exec NS_RE='^.+$'",
        caught=caught,
    )

    # M4S final fix B: every launch masks the host's daemon sockets before
    # the drop; REGRESSION: the mask stage removed, the check catches it.
    lw.record.unlink(missing_ok=True)
    proc = run_launcher(lw, "sb-ro", "probe", "--", cwd=wt)
    assert proc.returncode == 0, proc.stderr
    assert launcher_problems(root, recorded(lw, "ip")) == []
    with mask_stage_dropped(root):
        lw.record.unlink(missing_ok=True)
        proc = run_launcher(lw, "sb-ro", "probe", "--", cwd=wt)
    assert proc.returncode == 0, proc.stderr
    caught = launcher_problems(root, recorded(lw, "ip"))
    assert caught == ["sb-ro: entered without masking the daemon sockets"]
    sheet.record(
        "4 REGRESSION caught: the launcher's mask stage removed",
        mutation="sb-netns-exec: ip netns exec straight into setpriv",
        caught=caught,
    )
    # end M4S final fix B
    write_world_artifact(sheet, ART, "launcher")


# --- a server world: the run-start refusal ---


def started_without_namespace(w: SecurityWorld) -> list[str]:
    """The scenario's own check: every session the daemon opened on this
    server ran in a namespace that root had installed (its plan's ns exists
    and its env names it)."""
    problems = []
    for s in w.sessions:
        plan = w.egress.plan(s.spec.capability, s.spec.repo_alias)
        env = s.effective_env()
        if env.get("SB_EGRESS_NS") != plan.ns:
            problems.append(f"run {s.spec.run_id}: env names no namespace")
        if not s.__dict__.get("ns_installed", True):
            problems.append(f"run {s.spec.run_id}: {plan.ns} was not installed")
    return problems


def watch_namespaces(w: SecurityWorld) -> None:
    """Note, for each session as it opens, whether its namespace existed."""
    for rt in w.runtimes.values():
        real = rt._open

        async def _open(spec, resume, real=real):
            plan = w.egress.plan(spec.capability, spec.repo_alias)
            installed = (w.netns_dir / str(plan.ns)).exists()
            before = len(w.sessions)
            out = await real(spec, resume)
            for s in w.sessions[before:]:
                s.ns_installed = installed
            return out

        rt._open = _open


def failure_of(w: SecurityWorld, run_id: str) -> Any:
    """The run's pending failure question (a refused start raises one)."""
    return w.wait(
        lambda: (
            (q := w.call(w.core.pending_question_for, run_id))
            and q.kind == "failure"
            and q
        ),
        f"run {run_id}'s failure question",
    )


def run_failed_kinds(w: SecurityWorld, run_id: str) -> list[str]:
    """Every `error_kind` the run failed with (its run.status events)."""
    return [
        e["error_kind"]
        for e in w.call(w.core.events_for, "run", run_id)
        if e["kind"] == "run.status" and e.get("status") == "failed"
    ]


def run_detail(w: SecurityWorld, run_id: str) -> dict:
    r = w.api("GET", f"/api/runs/{run_id}")
    assert r.status_code == 200, r.text
    return r.json()


def sandbox_network(session) -> dict:
    return session.options.sandbox["network"]


def git_pairs(env: dict[str, str]) -> list[list[str]]:
    n = int(env.get("GIT_CONFIG_COUNT", "0"))
    return [
        [env[f"GIT_CONFIG_KEY_{i}"], env[f"GIT_CONFIG_VALUE_{i}"]] for i in range(n)
    ]


def test_m4s_egress_server_world(tmp_path, monkeypatch):
    w = SecurityWorld(
        tmp_path, monkeypatch, server=True, repo={"egress": {"hosts": ["pypi.org"]}}
    )
    a = Agents(w)
    setup = w.egress_setup()  # render (daemon user), egress-setup (root)
    assert setup.returncode == 0, setup.stderr
    w.create_namespaces("sb-ro")  # sb-b-app: its netns unit never ran
    w.start()
    try:
        watch_namespaces(w)
        w.record(
            "1 egress installed; only sb-ro exists", setup=setup.stdout.splitlines()
        )
        seen: set[str] = set()
        w.admit("Queue answers 409", "Make POST /queue answer 409.")
        _, prun = m4_harness.open_run(w, "plan", seen)
        s = w.session_of(prun["id"])
        env = s.options.env
        assert env["SB_EGRESS_NS"] == "sb-ro"
        assert sandbox_network(s) == {"allowedDomains": [], "httpProxyPort": 3128}
        for name in ("HTTPS_PROXY", "HTTP_PROXY", "https_proxy", "http_proxy"):
            assert name not in env  # only the launcher sets proxy variables
        detail = run_detail(w, prun["id"])
        assert detail["setup"]["egress"]["ns"] == "sb-ro"
        events = [e for e in detail["events"] if e["kind"] == "run.runtime.egress"]
        assert [e["ns"] for e in events] == ["sb-ro"]
        w.record(
            "2 the plan run (read-only) in sb-ro",
            run=prun["id"],
            env={"SB_EGRESS_NS": env["SB_EGRESS_NS"]},
            sandbox_network=sandbox_network(s),
            setup_egress=detail["setup"]["egress"],
            tools=detail["setup"]["tools"],
        )
        a.plan(prun)
        a.finish(prun)
        gate = w.wait(w.question, "the plan gate")
        assert w.answer(gate["id"], {"action": "approve"}).status_code == 200
        build = w.wait(lambda: w.step("build"), "the build step")
        brun = w.wait(lambda: w.run_of(build), "the build run row")
        q = failure_of(w, brun["id"])
        assert q.body["error_kind"] == "egress"
        assert run_failed_kinds(w, brun["id"]) == ["egress"]
        assert q.body["detail"] == (
            "[switchboard] refused to start the run: the egress namespace "
            f"sb-b-app is not installed. Fix: {FIX}"
        )
        assert not [x for x in w.sessions if x.spec.run_id == brun["id"]]  # no CLI
        assert started_without_namespace(w) == []
        w.record(
            "3 the build run refused: sb-b-app missing",
            run={"id": brun["id"], "failed": run_failed_kinds(w, brun["id"])},
            question={
                "kind": q.kind,
                "detail": q.body["detail"],
                "actions": q.body["actions"],
            },
        )

        # Root runs egress-setup (switchboard-netns@sb-b-app starts); the
        # operator retries.
        w.create_namespaces("sb-b-app")
        r = w.answer(q.id, {"action": "retry"})
        assert r.status_code == 200, r.text
        w.wait(lambda: w.run_of(build)["status"] == "running", "the build run retried")
        s = w.session_of(brun["id"])
        env = s.options.env
        assert env["SB_EGRESS_NS"] == "sb-b-app"
        assert sandbox_network(s) == {
            "allowedDomains": ["pypi.org"],
            "httpProxyPort": 3128,
        }
        pairs = git_pairs(s.effective_env())
        assert ["credential.helper", ""] in pairs
        assert started_without_namespace(w) == []
        detail = run_detail(w, brun["id"])
        w.record(
            "4 retried after egress-setup: the build run in sb-b-app",
            env={"SB_EGRESS_NS": env["SB_EGRESS_NS"]},
            sandbox_network=sandbox_network(s),
            setup_egress=detail["setup"]["egress"],
            git_credential_helper=[p for p in pairs if p[0] == "credential.helper"],
        )

        # REGRESSION: the daemon's readiness check disabled. sb-b-app is
        # taken away again (moved aside, never deleted); a manual build task
        # on app now starts, and the scenario's check names it.
        (w.netns_dir / "sb-b-app").rename(w.netns_dir / "sb-b-app.aside")

        def manual() -> str:
            r = w.api(
                "POST",
                "/api/tasks",
                json={
                    "title": "manual build",
                    "repo": "app",
                    "body": "probe",
                    "mode": "code",
                    "runtime": "claude",
                    "start": True,
                },
            )
            assert r.status_code == 201, r.text
            task = r.json()
            return w.wait(
                lambda: (
                    (rs := w.call(w.core.list_runs))
                    and next((x.id for x in rs if x.task_id == task["id"]), None)
                ),
                "the manual run",
            )

        honest = manual()
        hq = failure_of(w, honest)
        assert hq.body["error_kind"] == "egress"
        assert started_without_namespace(w) == []
        # Stopped (the operator's answer), so its account is free again.
        assert w.answer(hq.id, {"action": "stop"}).status_code == 200
        monkeypatch.setattr(runtime_egress, "check_ready", lambda *a, **k: None)
        broken = manual()
        w.wait(
            lambda: w.call(w.core.get_run, broken).status == "running",
            "the manual run running",
        )
        caught = started_without_namespace(w)
        assert caught == [f"run {broken}: sb-b-app was not installed"]
        w.record(
            "5 REGRESSION caught: the readiness check disabled",
            honest={"failed": run_failed_kinds(w, honest)},
            mutation="runtimes.egress.check_ready does nothing",
            caught=caught,
        )
        assert [k for _, k in w.refusals()] and all(
            "egress namespace" in why for _, why in w.refusals()
        )
        write_world_artifact(w, ART, "server_world")
    finally:
        w.stop()


# --- validation is offline ---

NETWORK_CHECK = [
    {"name": "deps", "run": [sys.executable, "-c", "pass"], "network": True}
]


def test_m4s_egress_offline_validation(tmp_path, monkeypatch, caplog):
    w = m4_harness.World(tmp_path, monkeypatch, validation=NETWORK_CHECK)
    w.start()
    try:
        assert "validation commands deps ask for the network" in caplog.text

        def tasks() -> int:
            return w.call(lambda: len(w.core.list_tasks()))

        with pytest.raises(intake.AdmissionRefused) as refused:
            w.admit("Fetch deps", "Install the dependencies at test time.")
        assert refused.value.fix == NETWORK_REFUSED
        assert tasks() == 0  # nothing written
        r = w.api(
            "POST",
            "/api/tasks",
            json={
                "title": "Fetch deps",
                "repo": "app",
                "body": "x",
                "mode": "deliver",
                "start": True,
            },
        )
        assert r.status_code == 422 and tasks() == 0
        w.record(
            "1 admission refused: a network: true validation command",
            reason=refused.value.reason,
            fix=refused.value.fix,
            api={"status": r.status_code, "detail": r.json()["detail"]},
            tasks=tasks(),
        )

        # The server's runner never passes the network, and refuses a
        # network command outright (the backstop behind admission).
        server = load_config(w.cfg).model_copy(deep=True)
        server.settings.worker_user = "sbworker"
        server.settings.delivery.check_worker_cli = Path(CHECK_WORKER_CLI)
        runner = SandboxCheckRunner(server, "server")
        checkout = tmp_path / "worktrees" / "app" / "t_0123456789ab.c1.check"
        checkout.mkdir(parents=True)
        offline = CommandSpec("unit", ("pytest", "-q"), ".", 600, True, False)
        launch = runner.launch(checkout, offline)
        assert launch.argv[5] == "0"
        with pytest.raises(SandboxRefusal) as backstop:
            runner.launch(
                checkout, CommandSpec("deps", ("uv", "sync"), ".", 600, True, True)
            )
        assert str(backstop.value) == NETWORK_REFUSED

        # check-worker (the root-side wrapper) refuses `network 1` first.
        bin_dir = tmp_path / "cw-bin"
        bin_dir.mkdir()
        bwrap = bin_dir / "bwrap"
        bwrap.write_text(f'#!/bin/sh\necho "$@" > {tmp_path}/bwrap.argv\n')
        bwrap.chmod(0o755)
        group = grp.getgrgid(os.stat(tmp_path).st_gid).gr_name
        env = {
            **os.environ,
            "SB_WORKTREES_ROOT": str(tmp_path / "worktrees"),
            "SB_MASK_DIRS": str(tmp_path / "accounts"),
            "SB_WORK_GROUP": group,
            "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
        }
        cw = subprocess.run(
            [
                "bash",
                str(
                    Path(validation_mod.__file__).parents[3] / "deploy" / "check-worker"
                ),
                "run",
                str(checkout),
                ".",
                "10",
                "1",
                "--",
                "true",
            ],
            env=env,
            capture_output=True,
            text=True,
        )
        assert cw.returncode == 64 and not (tmp_path / "bwrap.argv").exists()
        assert (
            cw.stderr
            == "check-worker: network must be 0 (M4S: validation is offline)\n"
        )
        w.record(
            "2 the server runner and check-worker stay offline",
            server_argv=[
                launch.argv[0],
                *launch.argv[1:2],
                "<checkout>",
                *launch.argv[3:],
            ],
            backstop=str(backstop.value),
            check_worker={"exit": cw.returncode, "stderr": cw.stderr.strip()},
        )

        # REGRESSION: the admission check disabled. The scenario's own check
        # (no delivery exists for a repo whose validation asks for the
        # network) names the one that got in.
        def networked_deliveries() -> list[str]:
            config = load_config(w.cfg)
            bad = {
                r.alias
                for r in config.repos
                if r.validation and any(c.network for c in r.validation.commands)
            }
            return [
                f"delivery {t.id} admitted on {t.repo}, whose validation asks "
                "for the network"
                for t in w.call(w.core.list_tasks)
                if t.workflow == "deliver" and t.repo in bad
            ]

        assert networked_deliveries() == []
        with monkeypatch.context() as m:
            m.setattr(validation_mod, "network_commands", lambda v: [])
            w.admit("Fetch deps", "Install the dependencies at test time.")
        caught = networked_deliveries()
        assert len(caught) == 1
        w.record(
            "3 REGRESSION caught: the admission network check disabled",
            mutation="workflow.validation.network_commands returns []",
            caught=caught,
        )
        write_world_artifact(w, ART, "offline_validation")
    finally:
        w.stop()
