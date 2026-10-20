"""M4S Task 11: daemon egress wiring (spec §5.3-§5.5, §13; plan Task 11).

Each run gets its role's egress: on a server a network namespace (`sb-ro`,
or `sb-b-<alias>` for a delivery repo's builders) whose only exit is the
namespace proxy, checked ready at every session open; on a laptop the Claude
Bash sandbox limited to the run's hosts. The root side (the launcher, the
units, egress-setup) is Task 10's: here it is tested at the argv, env and
file level only, never with real root or namespaces.

Failure modes, written before the code:
1. a server build run of a delivery repo (one with a `validation` block)
   does not get `sb-b-<alias>`, or its hosts miss a model host or the repo's
   host, or its Bash sandbox gets anything but the repo's hosts;
2. a read-only run (plan, review, stack review) on a server gets a builder
   namespace, a repo host or sandbox domains; an unknown capability is
   treated as build (it must be read-only: fail closed);
3. a server build run on a repo without a validation block, or with no or
   an unknown repo, gets a builder namespace instead of `sb-ro`;
4. `sandbox.network_allowed_domains` reaches a read-only role's sandbox or
   any namespace's hosts (spec §5.4 lists model and repo hosts only);
5. a laptop run carries SB_EGRESS_NS or a proxy port; `egress.mode: off`
   (laptop only) changes what the sandbox got before M4S;
6. the sha the daemon expects differs from the header `egress render`
   writes for the same config (every run refused, or a stale one passes);
7. `check_ready` passes with no namespace, no hosts file, no or an
   unreadable or garbled `<ns>.sha256`, or a stale sha; its refusal lacks
   the exact fix line or is not an `egress` refusal; it touches anything on a
   laptop;
8. a namespace name outside `^sb-(ro|b-[a-z0-9][a-z0-9-]{0,23})$` (an alias
   with uppercase, `_`, `.`, a leading `-`, 25 characters, a newline);
   `namespaces_for` silently drops a delivery repo whose alias cannot name a
   namespace, or refuses one without a validation block;
9. `render` is not byte-stable (order, a missing final newline), its header
   sha is not the sha of the lines after it (egress-setup recomputes it with
   `tail -n +2 | sha256sum`), a line fails the proxy's hostname rule, or it
   writes anything but hostnames; `write_staging` deletes the file of a
   namespace that left the config, writes a mode looser than 0640, leaves a
   temp file, or writes through a symlink planted at a target;
10. a server Claude run whose namespace is missing constructs a client (the
    CLI would start in the host namespace), or fails `crash` instead of
    `egress` with the fix; the retry after egress-setup still refuses;
11. the Claude options miss SB_EGRESS_NS on a server or carry it on a laptop;
    the sandbox misses `httpProxyPort: 3128` on a server or carries it on a
    laptop; the daemon passes a proxy variable (only the launcher sets
    those); a runtime built without egress wiring changes its options;
12. a resumed session skips the check;
13. Codex: the hop env misses SB_EGRESS_NS on a server or carries it on a
    laptop; a refused run spawns the app-server;
14. the orchestrator brain, an account probe or `account login` runs without
    SB_EGRESS_NS=sb-ro on a server; the fingerprint call (no network) is sent
    through a namespace; the app's brain factory drops the plan;
15. the run detail does not show the run's tools and egress (or a run
    without an egress event is a 500);
16. the Telegram bot token file is readable by sandboxed Bash (Task 4's
    finding: in `core_secrets`, not in `Config.sandbox_deny_read`).
"""

import asyncio
import hashlib
import json
import os
import stat
from pathlib import Path
from types import SimpleNamespace
from typing import Any, ClassVar

import pytest

from switchboard.config import (
    AccountConfig,
    Config,
    DeliverySettings,
    EgressSettings,
    RepoConfig,
    RepoEgress,
    SandboxConfig,
    Settings,
    ValidationCommand,
    ValidationConfig,
)
from switchboard.core import capacity, repo_guard
from switchboard.core.runs import RunManager
from switchboard.core.service import Core
from switchboard.core.store import connect
from switchboard.egress import proxy
from switchboard.egress.hosts import DEFAULT_MODEL_HOSTS, validate_hosts
from switchboard.egress.render import (
    NS_RE,
    RO_NS,
    content_sha256,
    namespaces_for,
    ns_for_repo,
    render,
    write_staging,
)
from switchboard.runtimes.base import RunRefused, RunSpec
from switchboard.runtimes.claude import ClaudeRuntime
from switchboard.runtimes.egress import (
    EGRESS_EVENT,
    EGRESS_NS_ENV,
    FIX,
    INSTALLED_DIR,
    NETNS_DIR,
    PROXY_PORT,
    EgressNotReady,
    EgressPlan,
    RunEgress,
    check_ready,
    hop_env,
    plan_for,
    proxy_port,
)
from tests.test_worktrees import make_repo

MODEL = tuple(sorted({h for hosts in DEFAULT_MODEL_HOSTS.values() for h in hosts}))
PROXY_VARS = (
    "HTTPS_PROXY",
    "HTTP_PROXY",
    "https_proxy",
    "http_proxy",
    "NO_PROXY",
    "no_proxy",
    "ALL_PROXY",
    "all_proxy",
)
WRAPPERS = Path("/usr/local/libexec/switchboard")


def make_config(
    tmp_path: Path,
    *,
    server: bool = False,
    mode: str = "auto",
    extras: tuple[str, ...] = (),
    repos: list[RepoConfig] | None = None,
) -> Config:
    settings: dict[str, Any] = {
        "db_path": tmp_path / "state" / "sb.db",
        "worktree_root": tmp_path / "worktrees",
        "tailscale_login": "me@example.com",
        "dashboard_dir": tmp_path / "no-dashboard",
        "sandbox": SandboxConfig(network_allowed_domains=list(extras)),
        "egress": EgressSettings(mode=mode),
    }
    if server:
        settings.update(
            worker_user="sbworker",
            worker_cli=WRAPPERS / "worker-cli",
            codex_worker_user="sbcodex",
            codex_worker_cli=WRAPPERS / "codex-worker-cli",
            delivery=DeliverySettings(check_worker_cli=WRAPPERS / "check-worker-cli"),
        )
    checks = ValidationConfig(commands=[ValidationCommand(name="tests", run=["true"])])
    if repos is None:
        repos = [
            RepoConfig(
                alias="platform",
                path=tmp_path / "platform",
                validation=checks,
                egress=RepoEgress(hosts=["pypi.org"]),
            ),
            # No validation block: never delivered, so no builder namespace.
            RepoConfig(
                alias="docs",
                path=tmp_path / "docs",
                egress=RepoEgress(hosts=["registry.npmjs.org"]),
            ),
            RepoConfig(alias="app", path=tmp_path / "app", validation=checks),
        ]
    return Config(
        settings=Settings(**settings),
        accounts=[
            AccountConfig(
                alias="claude-a", provider="claude", config_dir=tmp_path / "ca"
            ),
            AccountConfig(
                alias="codex-a", provider="codex", config_dir=tmp_path / "xa"
            ),
        ],
        repos=repos,
    )


def checks() -> ValidationConfig:
    return ValidationConfig(commands=[ValidationCommand(name="tests", run=["true"])])


def install(
    root: Path,
    config: Config,
    ns: str,
    *,
    sha: str | None = None,
    sha_file: bool = True,
    hosts_file: bool = True,
    namespace: bool = True,
) -> tuple[Path, Path]:
    """What egress-setup and switchboard-netns@ leave on a host, in temp
    dirs: `<installed>/<ns>.hosts` and `.sha256`, and `<netns>/<ns>`."""
    installed, netns = root / "egress", root / "netns"
    installed.mkdir(parents=True, exist_ok=True)
    netns.mkdir(parents=True, exist_ok=True)
    text = render(config)[f"{ns}.hosts"]
    if hosts_file:
        (installed / f"{ns}.hosts").write_text(text)
    if sha_file:
        header = text.splitlines()[0].split()[-1]
        (installed / f"{ns}.sha256").write_text(f"{sha or header}\n")
    if namespace:
        (netns / ns).touch()
    return installed, netns


def run_spec(tmp_path: Path, capability: str = "build", **kw: Any) -> RunSpec:
    wt = tmp_path / "wt"
    wt.mkdir(exist_ok=True)
    fields: dict[str, Any] = {
        "run_id": "r1",
        "cwd": wt,
        "config_dir": tmp_path / "ca",
        "model": None,
        "session_id": None,
        "auto_allow_commands": (),
        "capability": capability,
        "repo_alias": "platform",
    }
    fields.update(kw)
    return RunSpec(**fields)


class Capture:
    """A capturing Claude client factory: records options, never connects
    to anything."""

    instances: ClassVar[list["Capture"]] = []

    def __init__(self, options: Any) -> None:
        self.options = options
        self.inbox: asyncio.Queue[Any] = asyncio.Queue()
        Capture.instances.append(self)

    async def connect(self) -> None:
        pass

    async def disconnect(self) -> None:
        await self.inbox.put(None)

    async def query(self, prompt: str) -> None:
        pass

    async def interrupt(self) -> None:
        pass

    async def receive_messages(self):
        while (msg := await self.inbox.get()) is not None:
            yield msg


class Callbacks:
    def __init__(self) -> None:
        self.events: list[tuple[Any, ...]] = []

    async def activity(self, run_id: str) -> None: ...

    async def session_started(self, run_id: str, sid: str) -> None:
        self.events.append(("session", sid))

    async def message(self, run_id: str, text: str) -> None:
        self.events.append(("message", text))

    async def tool_use(
        self, run_id: str, tool: str, tool_input: Any, tool_id=None
    ) -> None: ...

    async def question(self, run_id: str, kind: str, body: Any) -> Any:
        return {}

    async def turn_finished(self, run_id: str, summary: str) -> None:
        self.events.append(("finished", summary))

    async def failed(self, run_id: str, kind: str, detail: str) -> None:
        self.events.append(("failed", kind, detail))

    async def record_runtime_event(
        self, run_id: str, event_kind: str, data: dict[str, Any]
    ) -> None:
        self.events.append(("event", event_kind, data))


def claude_runtime(config: Config, root: Path) -> tuple[ClaudeRuntime, Callbacks]:
    Capture.instances.clear()
    rt = ClaudeRuntime.for_config(
        config,
        client_factory=Capture,
        egress=RunEgress(
            config, installed_dir=root / "egress", netns_dir=root / "netns"
        ),
    )
    cb = Callbacks()
    rt.callbacks = cb
    return rt, cb


# --- plan_for: which egress a run gets (1-6) ---------------------------------


def test_a_server_build_run_of_a_delivery_repo_gets_its_namespace(tmp_path):  # 1
    cfg = make_config(tmp_path, server=True)
    plan = plan_for("build", cfg.repo("platform"), cfg)
    hosts = tuple(sorted({*MODEL, "pypi.org"}))
    assert plan == EgressPlan(
        mode="netns",
        ns="sb-b-platform",
        hosts=hosts,
        sandbox_domains=("pypi.org",),
        hosts_sha256=content_sha256(hosts),
    )
    assert hop_env(plan) == {EGRESS_NS_ENV: "sb-b-platform"}
    assert EGRESS_NS_ENV == "SB_EGRESS_NS"
    assert proxy_port(plan) == PROXY_PORT == 3128
    # A delivery repo with no hosts of its own: model hosts only, no domains.
    app = plan_for("build", cfg.repo("app"), cfg)
    assert (app.ns, app.hosts, app.sandbox_domains) == ("sb-b-app", MODEL, ())


@pytest.mark.parametrize("capability", ["read_only", "plan", "review", ""])
@pytest.mark.parametrize("repo", ["platform", "docs", "app", None])
def test_a_server_read_only_run_gets_sb_ro_and_model_hosts_only(
    tmp_path, capability, repo
):  # 2
    cfg = make_config(tmp_path, server=True, extras=("github.com",))
    plan = plan_for(capability, cfg.repo(repo) if repo else None, cfg)
    assert (plan.mode, plan.ns, plan.hosts, plan.sandbox_domains) == (
        "netns",
        RO_NS,
        MODEL,
        (),
    )
    assert plan.hosts_sha256 == content_sha256(MODEL)
    assert hop_env(plan) == {EGRESS_NS_ENV: "sb-ro"}


def test_a_server_build_run_without_a_builder_namespace_uses_sb_ro(tmp_path):  # 3
    cfg = make_config(tmp_path, server=True)
    # Manual runs on a repo without a validation block (plan Decisions).
    docs = plan_for("build", cfg.repo("docs"), cfg)
    assert (docs.ns, docs.hosts, docs.sandbox_domains) == (RO_NS, MODEL, ())
    assert plan_for("build", None, cfg) == docs
    egress = RunEgress(cfg)
    assert egress.plan("build", "nope") == docs  # a repo that left the config
    assert egress.plan("build", None) == docs
    assert egress.plan("build", "platform").ns == "sb-b-platform"


def test_the_global_sandbox_list_reaches_builder_sandboxes_only(tmp_path):  # 4
    cfg = make_config(tmp_path, server=True, extras=("github.com",))
    build = plan_for("build", cfg.repo("platform"), cfg)
    assert build.sandbox_domains == ("pypi.org", "github.com")
    assert "github.com" not in build.hosts  # the namespace: spec §5.4 only
    assert plan_for("read_only", cfg.repo("platform"), cfg).sandbox_domains == ()
    for hosts in namespaces_for(cfg).values():
        assert "github.com" not in hosts
    lap = make_config(tmp_path, extras=("github.com",))
    assert plan_for("build", lap.repo("platform"), lap).sandbox_domains == (
        "pypi.org",
        "github.com",
    )
    assert plan_for("read_only", lap.repo("platform"), lap).sandbox_domains == ()


def test_a_laptop_run_gets_sandbox_domains_and_no_namespace(tmp_path):  # 5
    cfg = make_config(tmp_path)
    build = plan_for("build", cfg.repo("platform"), cfg)
    assert build == EgressPlan(
        mode="laptop",
        ns=None,
        hosts=("pypi.org",),
        sandbox_domains=("pypi.org",),
        hosts_sha256=content_sha256(("pypi.org",)),
    )
    assert hop_env(build) == {} and proxy_port(build) is None
    # No namespaces on a laptop: a validation block does not matter.
    assert plan_for("build", cfg.repo("docs"), cfg).sandbox_domains == (
        "registry.npmjs.org",
    )
    ro = plan_for("read_only", cfg.repo("platform"), cfg)
    assert (ro.mode, ro.ns, ro.sandbox_domains) == ("laptop", None, ())
    assert hop_env(ro) == {} and hop_env(None) == {} and proxy_port(None) is None


def test_egress_mode_off_keeps_the_pre_m4s_sandbox(tmp_path):  # 5
    cfg = make_config(tmp_path, mode="off", extras=("pypi.org",))
    for capability in ("build", "read_only"):
        plan = plan_for(capability, cfg.repo("docs"), cfg)
        # Before M4S every run's sandbox got network_allowed_domains.
        assert (plan.mode, plan.ns, plan.sandbox_domains) == (
            "off",
            None,
            ("pypi.org",),
        )
        assert hop_env(plan) == {} and proxy_port(plan) is None


def test_the_daemon_expects_the_sha_egress_render_writes(tmp_path):  # 6
    cfg = make_config(tmp_path, server=True)
    files = render(cfg)
    for capability, repo, ns in (
        ("build", "platform", "sb-b-platform"),
        ("build", "app", "sb-b-app"),
        ("read_only", "platform", "sb-ro"),
        ("build", "docs", "sb-ro"),
    ):
        plan = plan_for(capability, cfg.repo(repo), cfg)
        assert plan.ns == ns
        header = files[f"{ns}.hosts"].splitlines()[0]
        assert header == f"# sha256 {plan.hosts_sha256}"
        assert plan.hosts == namespaces_for(cfg)[ns]


# --- check_ready (7) ------------------------------------------------------


def test_the_fix_line_and_the_installed_paths():  # 7
    assert FIX == (
        "run `sudo /usr/local/libexec/switchboard/egress-setup` after "
        "`switchboard egress render`"
    )
    assert Path("/etc/switchboard/egress") == INSTALLED_DIR
    assert Path("/run/netns") == NETNS_DIR


@pytest.mark.parametrize(
    ("setup", "why"),
    [
        ({"namespace": False}, "not installed"),
        ({"hosts_file": False}, "no hosts file"),
        ({"sha_file": False}, "not installed"),
        ({"sha": "0" * 64}, "hosts changed"),
        ({"sha": "garbage"}, "hosts changed"),
    ],
)
def test_check_ready_refuses_a_namespace_that_is_not_ready(tmp_path, setup, why):  # 7
    cfg = make_config(tmp_path, server=True)
    plan = plan_for("build", cfg.repo("platform"), cfg)
    installed, netns = install(tmp_path, cfg, "sb-b-platform", **setup)
    with pytest.raises(EgressNotReady) as info:
        check_ready(plan, installed, netns)
    exc = info.value
    assert isinstance(exc, RunRefused) and exc.error_kind == "egress"
    assert exc.fix == FIX and FIX in str(exc)
    assert why in exc.reason and "sb-b-platform" in exc.reason


def test_check_ready_refuses_with_nothing_installed(tmp_path):  # 7
    cfg = make_config(tmp_path, server=True)
    plan = plan_for("read_only", None, cfg)
    with pytest.raises(EgressNotReady, match="sb-ro"):
        check_ready(plan, tmp_path / "none", tmp_path / "none")


def test_check_ready_refuses_an_unreadable_sha_file(tmp_path):  # 7
    cfg = make_config(tmp_path, server=True)
    plan = plan_for("read_only", None, cfg)
    installed, netns = install(tmp_path, cfg, "sb-ro", sha_file=False)
    (installed / "sb-ro.sha256").mkdir()  # not a file
    with pytest.raises(EgressNotReady, match="cannot be read"):
        check_ready(plan, installed, netns)


def test_check_ready_passes_a_current_namespace(tmp_path):  # 7
    cfg = make_config(tmp_path, server=True)
    plan = plan_for("build", cfg.repo("platform"), cfg)
    installed, netns = install(tmp_path, cfg, "sb-b-platform")
    assert check_ready(plan, installed, netns) is None
    # sha256sum's own output form (`<hex>  -`) is accepted too.
    (installed / "sb-b-platform.sha256").write_text(f"{plan.hosts_sha256}  -\n")
    assert check_ready(plan, installed, netns) is None
    # A repo host added since the last render: refused until re-installed.
    cfg.repos[0] = cfg.repos[0].model_copy(
        update={"egress": RepoEgress(hosts=["pypi.org", "files.pythonhosted.org"])}
    )
    stale = plan_for("build", cfg.repo("platform"), cfg)
    with pytest.raises(EgressNotReady, match="hosts changed"):
        check_ready(stale, installed, netns)


def test_check_ready_is_a_no_op_on_a_laptop(tmp_path):  # 7
    for mode in ("auto", "off"):
        cfg = make_config(tmp_path, mode=mode)
        for capability in ("build", "read_only"):
            plan = plan_for(capability, cfg.repo("platform"), cfg)
            assert check_ready(plan, tmp_path / "nothing", tmp_path / "nothing") is None
    assert not (tmp_path / "nothing").exists()


# --- namespace names (8) --------------------------------------------------


def test_the_namespace_pattern_is_the_proxys_and_the_launchers():  # 8
    from switchboard.egress import proxy

    # One rule (Task 7's): the proxy refuses any other --ns, and
    # deploy/sb-netns-exec and egress-setup check exactly this (spec §5.3).
    assert NS_RE is proxy.NS_RE
    # Connectors Task 7: and sb-mcp, the connector sessions' namespace
    assert "^" + NS_RE.pattern + "$" == r"^sb-(ro|mcp|b-[a-z0-9][a-z0-9-]{0,23})$"
    assert NS_RE.fullmatch(RO_NS)
    assert NS_RE.fullmatch("sb-mcp") and not NS_RE.fullmatch("sb-mcpx")


@pytest.mark.parametrize("alias", ["platform", "a", "x-1", "0ab", "a" * 24])
def test_ns_for_repo_names_a_builder_namespace(alias):  # 8
    ns = ns_for_repo(alias)
    assert ns == f"sb-b-{alias}" and NS_RE.fullmatch(ns)


@pytest.mark.parametrize(
    "alias",
    ["Bad_Alias", "UPPER", "a_b", "x.y", "-x", "", "a" * 25, "a/b", "x\n", "ro\0"],
)
def test_ns_for_repo_refuses_an_alias_that_cannot_name_a_namespace(alias):  # 8
    with pytest.raises(ValueError, match="egress namespace"):
        ns_for_repo(alias)


def test_namespaces_for_skips_non_delivery_repos_and_names_bad_aliases(tmp_path):  # 8
    cfg = make_config(tmp_path, server=True)
    assert list(namespaces_for(cfg)) == ["sb-b-app", "sb-b-platform", "sb-ro"]
    cfg.repos.append(RepoConfig(alias="Odd.Docs", path=tmp_path / "o"))  # no checks
    assert list(namespaces_for(cfg)) == ["sb-b-app", "sb-b-platform", "sb-ro"]
    cfg.repos.append(
        RepoConfig(alias="Bad_Alias", path=tmp_path / "b", validation=checks())
    )
    with pytest.raises(ValueError, match="Bad_Alias"):
        namespaces_for(cfg)
    with pytest.raises(ValueError, match="Bad_Alias"):
        render(cfg)
    # Its build runs are refused (egress), never run in another namespace.
    with pytest.raises(EgressNotReady, match="Bad_Alias") as info:
        plan_for("build", cfg.repo("Bad_Alias"), cfg)
    assert "alias" in info.value.fix
    # Its read-only runs and every other repo's runs are unaffected.
    assert plan_for("read_only", cfg.repo("Bad_Alias"), cfg).ns == RO_NS
    assert plan_for("build", cfg.repo("platform"), cfg).ns == "sb-b-platform"


# --- render and write_staging (9) -----------------------------------------


def test_render_is_byte_stable_sorted_and_self_hashed(tmp_path):  # 9
    cfg = make_config(tmp_path, server=True)
    files = render(cfg)
    assert files == render(cfg)
    assert list(files) == [
        "namespaces",
        "sb-b-app.hosts",
        "sb-b-platform.hosts",
        "sb-ro.hosts",
    ]
    assert files["namespaces"] == "sb-b-app\nsb-b-platform\nsb-ro\n"
    for name, text in files.items():
        assert text.endswith("\n") and "\r" not in text, name
        if name == "namespaces":
            assert all(NS_RE.fullmatch(line) for line in text.splitlines())
            continue
        header, _, body = text.partition("\n")
        hex_ = header.removeprefix("# sha256 ")
        assert len(hex_) == 64 and header == f"# sha256 {hex_}"
        # What egress-setup recomputes: `tail -n +2 FILE | sha256sum`.
        assert hashlib.sha256(body.encode()).hexdigest() == hex_
        lines = body.splitlines()
        assert lines == sorted(set(lines))
        # Every line passes the one hostname validator unchanged.
        assert validate_hosts(lines, name) == lines
    assert "pypi.org" in files["sb-b-platform.hosts"]
    assert "pypi.org" not in files["sb-ro.hosts"] + files["sb-b-app.hosts"]
    assert "registry.npmjs.org" not in "".join(files.values())  # docs: no checks
    # Repo order in repos.yaml does not change a byte.
    cfg.repos.reverse()
    assert render(cfg) == files


def test_render_refuses_a_namespace_with_no_host(tmp_path):  # 9
    cfg = make_config(tmp_path, server=True)
    cfg.settings.egress = EgressSettings(model_hosts={"claude": [], "codex": []})
    with pytest.raises(ValueError, match="sb-b-app would allow no host"):
        render(cfg)


def test_render_writes_hostnames_only(tmp_path):  # 9
    cfg = make_config(tmp_path, server=True)
    cfg.settings.gh_config_dir = tmp_path / "canary-gh"
    cfg.settings.telegram_token_file = tmp_path / "canary-tg"
    cfg.settings.linear_config_dir = tmp_path / "canary-linear"
    text = "".join(render(cfg).values())
    assert "canary" not in text and str(tmp_path) not in text


def test_write_staging_writes_0640_atomically_and_never_deletes(tmp_path):  # 9
    cfg = make_config(tmp_path, server=True)
    out = tmp_path / "staging"
    old_umask = os.umask(0o002)
    try:
        written = write_staging(cfg, out)
    finally:
        os.umask(old_umask)
    files = render(cfg)
    assert written == [out / name for name in files]
    for name, text in files.items():
        path = out / name
        assert path.read_text() == text
        assert stat.S_IMODE(path.stat().st_mode) == 0o640, name
    # What each namespace's proxy loads (Task 7's load_hosts, which refuses a
    # file it cannot read exactly) is that namespace's hosts.
    for ns, hosts in namespaces_for(cfg).items():
        assert proxy.load_hosts(out / f"{ns}.hosts") == frozenset(hosts), ns
        assert proxy.NS_RE.fullmatch(ns)
    # A repo leaves the config: its hosts file stays (never deleted); the
    # namespaces list no longer names it (egress-setup prints it "no longer
    # wanted ... (left in place)").
    app_text = (out / "sb-b-app.hosts").read_text()
    cfg.repos[:] = [r for r in cfg.repos if r.alias != "app"]
    write_staging(cfg, out)
    assert (out / "sb-b-app.hosts").read_text() == app_text
    assert (out / "namespaces").read_text() == "sb-b-platform\nsb-ro\n"
    assert sorted(p.name for p in out.iterdir()) == [
        "namespaces",
        "sb-b-app.hosts",
        "sb-b-platform.hosts",
        "sb-ro.hosts",
    ]


def test_write_staging_replaces_a_planted_symlink_instead_of_following_it(
    tmp_path,
):  # 9
    cfg = make_config(tmp_path, server=True)
    out = tmp_path / "staging"
    out.mkdir()
    victim = tmp_path / "victim"
    victim.write_text("keep")
    (out / "sb-ro.hosts").symlink_to(victim)
    (out / ".sb-ro.hosts.tmp").symlink_to(victim)
    write_staging(cfg, out)
    assert victim.read_text() == "keep"
    assert not (out / "sb-ro.hosts").is_symlink()
    assert (out / "sb-ro.hosts").read_text() == render(cfg)["sb-ro.hosts"]


# --- the Claude runtime (10-12) -------------------------------------------


async def test_a_server_claude_run_without_its_namespace_never_builds_a_client(
    tmp_path,
):  # 10
    cfg = make_config(tmp_path, server=True)
    rt, cb = claude_runtime(cfg, tmp_path)
    with pytest.raises(EgressNotReady) as info:
        await rt.start(run_spec(tmp_path), "go")
    assert Capture.instances == []  # no client, so no CLI process
    assert rt.has_session("r1") is False
    assert info.value.error_kind == "egress" and FIX in str(info.value)
    assert not [e for e in cb.events if e[0] == "event"]  # nothing recorded


async def test_the_run_manager_fails_an_unready_run_as_egress_then_retries(
    tmp_path, monkeypatch
):  # 10
    monkeypatch.setattr(repo_guard, "PLATFORM", "darwin")  # no chattr check
    cfg = make_config(tmp_path, server=True)
    make_repo(cfg.repo("platform").path)
    core = Core(connect(tmp_path / "db.sqlite"))
    capacity.sync_accounts(core, cfg.accounts)
    rt, _ = claude_runtime(cfg, tmp_path)
    manager = RunManager(core, cfg, {"claude": rt})
    rt.callbacks = manager
    task = core.create_task("Build it", "platform")
    run = await manager.start_task(task.id)
    assert run is not None and Capture.instances == []
    q = core.pending_question_for(run.id)
    assert q is not None and q.kind == "failure"
    assert q.body["error_kind"] == "egress"  # never "crash"
    assert "sb-b-platform" in q.body["detail"] and FIX in q.body["detail"]
    # A retry before egress-setup ran is refused the same way (the resume
    # path), still without a client.
    await manager.answer(q.id, {"action": "retry"}, via="web")
    for _ in range(100):
        q = core.pending_question_for(run.id)
        if q is not None:
            break
        await asyncio.sleep(0.01)
    assert q is not None and q.body["error_kind"] == "egress"
    assert FIX in q.body["detail"] and Capture.instances == []
    # The operator runs egress render + egress-setup, then retries.
    install(tmp_path, cfg, "sb-b-platform")
    await manager.answer(q.id, {"action": "retry"}, via="web")
    for _ in range(100):
        if Capture.instances:
            break
        await asyncio.sleep(0.01)
    [client] = Capture.instances
    assert client.options.env[EGRESS_NS_ENV] == "sb-b-platform"
    assert core.get_run(run.id).status == "running"
    assert manager.egress_of(run.id) == {
        "mode": "netns",
        "ns": "sb-b-platform",
        "hosts_sha256": plan_for("build", cfg.repo("platform"), cfg).hosts_sha256,
    }
    await rt.close(run.id)
    core.conn.close()


async def test_server_claude_options_carry_the_hop_env_and_the_proxy_port(
    tmp_path,
):  # 11
    cfg = make_config(tmp_path, server=True)
    install(tmp_path, cfg, "sb-b-platform")
    install(tmp_path, cfg, "sb-ro")
    rt, cb = claude_runtime(cfg, tmp_path)
    await rt.start(run_spec(tmp_path), "go")
    opts = Capture.instances[-1].options
    assert opts.env[EGRESS_NS_ENV] == "sb-b-platform"
    assert opts.sandbox["network"] == {
        "allowedDomains": ["pypi.org"],
        "httpProxyPort": 3128,
    }
    assert not [v for v in PROXY_VARS if v in opts.env]  # the launcher's job
    plan = plan_for("build", cfg.repo("platform"), cfg)
    assert ("event", EGRESS_EVENT, plan.event_data()) in cb.events
    assert plan.event_data() == {
        "mode": "netns",
        "ns": "sb-b-platform",
        "hosts_sha256": plan.hosts_sha256,
    }
    await rt.close("r1")
    # A read-only run of the same repo: sb-ro, no domains, same proxy.
    await rt.start(run_spec(tmp_path, "read_only", run_id="r2"), "go")
    ro = Capture.instances[-1].options
    assert ro.env[EGRESS_NS_ENV] == "sb-ro"
    assert ro.sandbox["network"] == {"allowedDomains": [], "httpProxyPort": 3128}
    await rt.close("r2")


async def test_laptop_claude_options_have_domains_and_no_hop(tmp_path):  # 11
    cfg = make_config(tmp_path)
    rt, cb = claude_runtime(cfg, tmp_path)
    await rt.start(run_spec(tmp_path), "go")
    opts = Capture.instances[-1].options
    assert EGRESS_NS_ENV not in opts.env
    assert opts.sandbox["network"] == {"allowedDomains": ["pypi.org"]}
    assert ("event", EGRESS_EVENT, {"mode": "laptop", "ns": None,
            "hosts_sha256": content_sha256(("pypi.org",))}) in cb.events  # fmt: skip
    await rt.close("r1")
    await rt.start(run_spec(tmp_path, "read_only", run_id="r2"), "go")
    assert Capture.instances[-1].options.sandbox["network"] == {"allowedDomains": []}
    await rt.close("r2")


def test_a_runtime_without_egress_wiring_keeps_its_options(tmp_path):  # 11
    sandbox = SandboxConfig(network_allowed_domains=["pypi.org"])
    rt = ClaudeRuntime(client_factory=Capture, sandbox=sandbox)
    assert rt.egress is None
    iso = rt.isolation(tmp_path / "ca", None)
    assert iso["sandbox"]["network"] == {"allowedDomains": ["pypi.org"]}
    assert EGRESS_NS_ENV not in iso["env"]
    # for_config wires the daemon's egress (installed by egress-setup).
    cfg = make_config(tmp_path, server=True)
    wired = ClaudeRuntime.for_config(cfg).egress
    assert wired is not None and wired.config is cfg
    assert (wired.installed_dir, wired.netns_dir) == (INSTALLED_DIR, NETNS_DIR)


async def test_a_resumed_claude_session_is_checked_again(tmp_path):  # 12
    cfg = make_config(tmp_path, server=True)
    installed, _ = install(tmp_path, cfg, "sb-b-platform")
    rt, _cb = claude_runtime(cfg, tmp_path)
    await rt.start(run_spec(tmp_path), "go")
    await rt.close("r1")
    (installed / "sb-b-platform.sha256").write_text("0" * 64 + "\n")  # stale
    with pytest.raises(EgressNotReady, match="hosts changed"):
        await rt.resume(run_spec(tmp_path, session_id="s-1"), "again")
    assert len(Capture.instances) == 1


# --- Codex (13) -------------------------------------------------------------


def codex_runtime(tmp_path: Path, config: Config) -> tuple[Any, Any, list[dict]]:
    from tests.test_codex_runtime import make

    _fake, rt, _cb, _spec = make(tmp_path, {})
    rt.egress = RunEgress(
        config, installed_dir=tmp_path / "egress", netns_dir=tmp_path / "netns"
    )
    cb = Callbacks()
    rt.callbacks = cb
    seen: list[dict] = []
    real = rt._connection

    def spy(spec, env, session, capabilities):
        seen.append(dict(env))
        return real(spec, env, session, capabilities)

    rt._connection = spy
    return rt, cb, seen


def codex_spec(tmp_path: Path, capability: str = "build") -> RunSpec:
    return run_spec(
        tmp_path,
        capability,
        cwd=tmp_path / "wt",
        config_dir=tmp_path / "acct",
        git_dir=tmp_path / "repo" / ".git",
        runtime="codex",
    )


async def test_a_server_codex_run_names_its_namespace_to_the_hop(tmp_path):  # 13
    cfg = make_config(tmp_path, server=True)
    install(tmp_path, cfg, "sb-b-platform")
    rt, cb, seen = codex_runtime(tmp_path, cfg)
    await rt.start(codex_spec(tmp_path), "go")
    await rt.close("r1")
    [env] = seen
    assert env[EGRESS_NS_ENV] == "sb-b-platform"
    assert not [v for v in PROXY_VARS if v in env]
    assert ("event", EGRESS_EVENT, plan_for("build", cfg.repo("platform"), cfg)
            .event_data()) in cb.events  # fmt: skip


async def test_an_unready_codex_run_never_spawns_the_app_server(tmp_path):  # 13
    cfg = make_config(tmp_path, server=True)
    install(tmp_path, cfg, "sb-ro", namespace=False)
    rt, _cb, seen = codex_runtime(tmp_path, cfg)
    with pytest.raises(EgressNotReady, match="sb-ro"):
        await rt.start(codex_spec(tmp_path, "read_only"), "go")
    assert seen == [] and rt.has_session("r1") is False
    assert not (tmp_path / "wt" / ".switchboard").exists()  # nothing prepared


async def test_a_laptop_codex_run_has_no_hop_env(tmp_path):  # 13
    cfg = make_config(tmp_path)
    rt, _cb, seen = codex_runtime(tmp_path, cfg)
    await rt.start(codex_spec(tmp_path), "go")
    await rt.close("r1")
    [env] = seen
    assert EGRESS_NS_ENV not in env


def test_the_codex_runtime_for_config_is_wired(tmp_path):  # 13
    from switchboard.runtimes.codex import CodexRuntime

    cfg = make_config(tmp_path, server=True)
    rt = CodexRuntime.for_config(cfg, {"PATH": "/b"})
    assert rt.egress is not None and rt.egress.config is cfg
    # env_for is unchanged (the hop env is added per run, in _open).
    assert EGRESS_NS_ENV not in rt.env_for(tmp_path / "xa")


# --- the brain, probes and logins: sb-ro (14) ------------------------------


@pytest.mark.parametrize("server", [True, False])
def test_the_orchestrator_brain_runs_in_sb_ro_on_a_server(tmp_path, server):  # 14
    from switchboard.app import claude_brain_factory
    from switchboard.orchestrator.claude_brain import ClaudeBrain
    from switchboard.orchestrator.tools import OrchestratorTools

    cfg = make_config(tmp_path, server=server, extras=("pypi.org",))
    core = Core(connect(tmp_path / "brain.sqlite"))
    manager = RunManager(core, cfg, {})

    async def send(text: str) -> None:
        pass

    brain = claude_brain_factory(cfg)(OrchestratorTools(manager, send))
    assert isinstance(brain, ClaudeBrain)
    opts = brain.options(None)
    if server:
        assert opts.env[EGRESS_NS_ENV] == "sb-ro"
        assert opts.sandbox["network"] == {"allowedDomains": [], "httpProxyPort": 3128}
    else:
        assert EGRESS_NS_ENV not in opts.env
        assert opts.sandbox["network"] == {"allowedDomains": []}
    core.conn.close()


@pytest.mark.parametrize("server", [True, False])
async def test_account_probes_and_logins_run_in_sb_ro_on_a_server(
    tmp_path, monkeypatch, server
):  # 14
    from switchboard.account_cli import login_command
    from switchboard.core import account_health
    from switchboard.core.account_health import AccountProber, CmdResult

    cfg = make_config(tmp_path, server=server)
    want = {EGRESS_NS_ENV: "sb-ro"} if server else {}
    calls: list[tuple[list[str], dict[str, str]]] = []

    def ns_of(env: dict[str, str]) -> dict[str, str]:
        return {k: v for k, v in env.items() if k == EGRESS_NS_ENV}

    async def runner(argv, env, timeout):
        calls.append((list(argv), dict(env)))
        if "--sb-fingerprint" in argv:
            return CmdResult(0, "uuid-9\n", "")
        return CmdResult(0, json.dumps({"loggedIn": True}), "")

    prober = AccountProber(cfg, runner)
    await prober.probe(cfg.accounts[0])
    status = next(c for c in calls if "auth" in c[0])
    assert ns_of(status[1]) == want
    if server:  # the fingerprint needs no network: the direct sudo line
        fp = next(c for c in calls if "--sb-fingerprint" in c[0])
        assert EGRESS_NS_ENV not in fp[1]
    seen: dict[str, Any] = {}

    class Conn:
        def __init__(self, command, env, cwd, **kw):
            seen["env"] = dict(env)

        async def start(self):
            raise account_health.CodexUnavailable("cannot start codex")

        async def close(self, grace=0.0):
            pass

    monkeypatch.setattr(account_health, "CodexConnection", Conn)
    await prober.probe(cfg.accounts[1])
    assert ns_of(seen["env"]) == want
    for acct in cfg.accounts:
        _argv, env = login_command(cfg, acct, prober)
        assert ns_of(env) == want


# --- the run detail (15) ----------------------------------------------------


def test_the_run_detail_shows_tools_and_egress(tmp_path, config):  # 15
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from switchboard.core.persona_seed import seed_personas
    from switchboard.runtimes.fake import FakeRuntime
    from switchboard.runtimes.tool_profiles import READ_ONLY_TOOLS
    from switchboard.web.api import api_router, install_error_handlers

    make_repo(config.repos[0].path)
    core = Core(connect(tmp_path / "db.sqlite"))
    seed_personas(core)
    capacity.sync_accounts(core, config.accounts)
    fake = FakeRuntime()
    manager = RunManager(core, config, {"claude": fake})
    fake.callbacks = manager
    app = FastAPI()
    install_error_handlers(app)
    app.include_router(api_router(manager), prefix="/api")
    client = TestClient(app)
    h = {"Tailscale-User-Login": "me@example.com"}
    t = client.post(
        "/api/tasks",
        headers=h,
        json={"title": "Plan", "repo": "app", "mode": "plan", "start": True},
    ).json()
    run_id = client.get(f"/api/tasks/{t['id']}", headers=h).json()["runs"][0]["id"]
    d = client.get(f"/api/runs/{run_id}", headers=h).json()
    assert d["setup"]["tools"] == list(READ_ONLY_TOOLS)
    assert d["setup"]["egress"] is None  # the fake runtime records none
    core.record_event("run", run_id, EGRESS_EVENT, mode="netns", ns="sb-ro",
                      hosts_sha256="a" * 64)  # fmt: skip
    d = client.get(f"/api/runs/{run_id}", headers=h).json()
    assert d["setup"]["egress"] == {
        "mode": "netns",
        "ns": "sb-ro",
        "hosts_sha256": "a" * 64,
    }
    # A garbled event is shown as none, never a 500.
    core.record_event("run", run_id, EGRESS_EVENT, mode=7)
    r = client.get(f"/api/runs/{run_id}", headers=h)
    assert r.status_code == 200 and r.json()["setup"]["egress"] is None
    core.conn.close()


# --- the Telegram token file (16) -------------------------------------------


def test_the_telegram_token_file_is_denied_to_sandboxed_commands(tmp_path):  # 16
    cfg = make_config(tmp_path)
    before = cfg.sandbox_deny_read()
    real = tmp_path / "real-secrets"
    real.mkdir()
    (tmp_path / "secrets").symlink_to(real)
    token = tmp_path / "secrets" / "telegram.token"
    cfg.settings.telegram_token_file = token
    deny = cfg.sandbox_deny_read()
    assert token in deny and token.resolve() in deny  # and its real path
    assert deny[: len(before)] == before  # appended; the rest is unchanged
    rt = ClaudeRuntime.for_config(cfg, client_factory=Capture)
    denied = rt.isolation(tmp_path / "ca", None)["sandbox"]["filesystem"]["denyRead"]
    assert str(token) in denied
    cfg.settings.telegram_token_file = None
    assert cfg.sandbox_deny_read() == before


def test_the_core_secrets_are_all_denied_to_sandboxed_commands(tmp_path):  # 16
    from switchboard.config import core_secrets

    cfg = make_config(tmp_path)
    cfg.settings.gh_config_dir = tmp_path / "gh"
    cfg.settings.linear_config_dir = tmp_path / "linear"
    cfg.settings.telegram_token_file = tmp_path / "tg" / "token"
    _envs, paths = core_secrets(cfg)
    assert set(paths) <= set(cfg.sandbox_deny_read())


def test_namespace_helpers_read_nothing_but_hosts(tmp_path):  # 9, 14
    # A SimpleNamespace stands in for the settings a probe reads: the plan
    # needs only worker_user, egress and sandbox (no repo, no secret).
    s = SimpleNamespace(
        worker_user="sbworker",
        egress=EgressSettings(),
        sandbox=SandboxConfig(),
    )
    plan = plan_for("read_only", None, SimpleNamespace(settings=s, repos=[]))
    assert (plan.ns, plan.hosts) == (RO_NS, MODEL)
