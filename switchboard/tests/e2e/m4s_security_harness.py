"""The M4S Task 17 end-to-end harness: scenarios 4-7 (egress, MCP pins,
tracker secrets, the Rule of Two).

Task 16 owns `tests/e2e/m4s_harness.py` (written in parallel with this
task), so Task 17 keeps its own module instead of appending a block there
(plan drift, recorded in the report). M4's `World` (and M4L's and M4b's) is
subclassed, never edited.

What is real: M4's daemon (`app.build()` in `TestClient`, Core, SQLite, the
delivery engine, git, the HTTP API), the daemon's OWN `ClaudeRuntime` and
`CodexRuntime` built by `for_config` from the world's config (sandbox,
deny-list, home confinement, egress wiring, MCP pins, tool profiles, git
pins), the CLI (`switchboard egress render`, `switchboard repo mcp-pin`),
the egress proxy, and the deploy scripts. What is fake, only at external
boundaries:

- the agent CLIs: the Claude SDK client records its options and the prompts
  it is sent and never connects (`CaptureClient`); the Codex app-server
  connection records its env and every request and answers `config/read`
  the way Codex does from the account's own `CODEX_HOME/config.toml` (a
  `user` layer) and the worktree's `.codex/config.toml` (a `project` layer)
  (`CaptureCodexConn`). Agents act only when the test says so (M4's
  `Agents`): they write output files and end turns through RunManager;
- root: `egress-setup`, `sb-netns-exec`, the hop wrappers and `check-worker`
  run from copies whose literal paths point at temp dirs, with stub `ip`,
  `setpriv`, `systemctl`, `install`, `sudo`, ... that record argv and env
  (tests/test_deploy_egress.py, Task 10). A network namespace is the marker
  file `switchboard-netns@<ns>` would leave in the netns dir. sudo's
  `env_keep` is applied from deploy/sudoers itself (`sudo_keep`);
- DNS and the internet behind the proxy: an injected resolver and a
  connector that records the address it was asked for and dials an
  in-process upstream instead (`Upstream`, `RecordingConnector`).

Server mode (`server=True`): `worker_user`, the hop wrappers and the
check-worker hop are configured, so every run gets its namespace plan
(`sb-ro` / `sb-b-<alias>`) and the readiness check, exactly as on a server.
The repo-hardening check (chattr +i, root on Linux) is doctor's and the
live checklist's: `repo_guard.PLATFORM` is pinned to darwin here, so it
never runs `lsattr`.

Artifacts: M4's conventions (ids, SHAs, digests aliased in order of first
appearance; times never written), sections written with
`write_world_artifact` (one section per test). A 64-hex digest that depends
on a temp path (an MCP pin's hashes) is aliased `h<n>` by `record()`; one
that depends only on content (a hosts file's sha256) is kept, so the
artifact shows it.
"""

import asyncio
import contextlib
import contextvars
import io
import json
import os
import re
import subprocess
import tomllib
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import yaml
from claude_agent_sdk import __version__ as SDK_VERSION

from switchboard.cli import main as cli_main
from switchboard.config import Config, load_config
from switchboard.core import repo_guard
from switchboard.runtimes.claude import ClaudeRuntime
from switchboard.runtimes.codex import CodexRuntime
from switchboard.runtimes.egress import RunEgress
from tests.e2e.m4_harness import Aliases, World
from tests.e2e.test_m1_flow import Transcript
from tests.test_deploy import CODEX_WORKER, DEPLOY, WORKER, keys
from tests.test_deploy_egress import (
    NETNS_EXEC,
    launched,
    launcher_world,
    make_stubs,
    recorded,
    run_launcher,
    run_setup,
    setup_world,
)

LIB = "/usr/local/libexec/switchboard"
SERVER_SETTINGS = {
    "worker_user": "sbworker",
    "worker_cli": f"{LIB}/worker-cli",
    "codex_worker_user": "sbcodex",
    "codex_worker_cli": f"{LIB}/codex-worker-cli",
}
CHECK_WORKER_CLI = f"{LIB}/check-worker-cli"
_HEX64 = re.compile(r"\b[0-9a-f]{64}\b")


# --- artifacts ---


def alias_hex64(transcript: Transcript, seen: dict[str, str], facts: Any) -> None:
    """Every 64-hex digest in `facts` (a pin's sha256, a hosts file's) gets
    `h<n>` in order of first appearance."""
    text = json.dumps(facts, default=str)
    for m in _HEX64.finditer(text):
        if m[0] not in seen:
            seen[m[0]] = f"h{len(seen) + 1}"
            transcript.alias(m[0], seen[m[0]])


def record(w: Any, step: str, **facts: Any) -> None:
    """`World.record` (or `Sheet.record`) with 64-hex digests aliased too."""
    seen = w.__dict__.setdefault("_hex64", {})
    alias_hex64(w.transcript, seen, facts)
    w.aliases.scan(facts)
    w.transcript.add(step, **facts)


class Sheet:
    """A section of an artifact without a daemon (the egress render, the
    proxy, the launcher): what `write_world_artifact` reads from a World."""

    def __init__(self, tmp_path: Path) -> None:
        self.tmp = tmp_path
        self.transcript = Transcript(tmp_path)
        self.aliases = Aliases(self.transcript)
        self.transcript.alias(str(tmp_path.resolve()), "<tmp>")

    def record(self, step: str, **facts: Any) -> None:
        """As `World.record` (a 64-hex digest is kept: use `record()` for
        one that depends on a temp path)."""
        self.aliases.scan(facts)
        self.transcript.add(step, **facts)


# --- the CLI ---


def run_cli(*argv: str) -> tuple[int, str, str]:
    """`switchboard <argv>` in-process: (exit code, stdout, stderr)."""
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        try:
            code = cli_main(list(argv))
        except SystemExit as exc:  # argparse
            code = exc.code if isinstance(exc.code, int) else 2
    return code, out.getvalue(), err.getvalue()


# --- the agent CLIs, captured ---

# The run a ClaudeRuntime is opening a session for (set by CaptureClaude in the
# task that opens it, read by the client factory it calls).
_OPENING: contextvars.ContextVar[Any] = contextvars.ContextVar("m4s_t17_opening")


@dataclass
class Session:
    """What one runtime session got (never printed: env values included)."""

    runtime: str
    spec: Any
    options: Any = None  # Claude
    env: dict[str, str] | None = None  # Codex app-server
    calls: list[tuple[str, dict[str, Any]]] = field(default_factory=list)  # Codex
    prompts: list[str] = field(default_factory=list)

    def request(self, *methods: str) -> dict[str, Any]:
        return next((p for m, p in self.calls if m in methods), {})

    def effective_env(self) -> dict[str, str]:
        """What the CLI process would be spawned with: the Claude SDK's own
        merge (claude_agent_sdk subprocess_cli: os.environ minus CLAUDECODE,
        its entrypoint, options.env, its version, the session-state opt-in,
        PWD); Codex gets exactly its env."""
        if self.runtime != "claude":
            return dict(self.env or {})
        o = self.options
        env = {k: v for k, v in os.environ.items() if k != "CLAUDECODE"}
        env = {
            **env,
            "CLAUDE_CODE_ENTRYPOINT": "sdk-py",
            **(o.env or {}),
            "CLAUDE_AGENT_SDK_VERSION": SDK_VERSION,
        }
        if not any(k.upper() == "CLAUDE_CODE_SDK_READS_SESSION_STATE" for k in env):
            env["CLAUDE_CODE_SDK_READS_SESSION_STATE"] = "1"
        if o.cwd:
            env["PWD"] = str(o.cwd)
        return env

    def text(self) -> str:
        """Every captured surface as one string (canary scans)."""
        parts: dict[str, Any] = {
            "spec": repr(self.spec),
            "prompts": self.prompts,
            "effective_env": self.effective_env(),
            "calls": self.calls,
        }
        if self.options is not None:
            o = self.options
            parts["options"] = {
                "env": o.env,
                "sandbox": o.sandbox,
                "tools": o.tools,
                "mcp_servers": {
                    str(k): "sdk"
                    if isinstance(v, dict) and v.get("type") == "sdk"
                    else v
                    for k, v in (o.mcp_servers or {}).items()
                }
                if isinstance(o.mcp_servers, dict)
                else o.mcp_servers,
                "system_prompt": o.system_prompt,
                "plugins": o.plugins,
                "extra_args": o.extra_args,
                "settings": o.settings,
                "add_dirs": o.add_dirs,
                "cwd": o.cwd,
                "cli_path": o.cli_path,
            }
        return json.dumps(parts, default=str, sort_keys=True)


class CaptureClient:
    """The Claude SDK client: keeps its options and prompts; never connects."""

    def __init__(self, world: Any, options: Any) -> None:
        spec = _OPENING.get(None)
        self.session = Session("claude", spec, options=options)
        world.sessions.append(self.session)
        self.options = options
        self.inbox: asyncio.Queue[Any] = asyncio.Queue()

    async def connect(self) -> None:
        return None

    async def disconnect(self) -> None:
        await self.inbox.put(None)

    async def query(self, prompt: str) -> None:
        self.session.prompts.append(prompt)

    async def interrupt(self) -> None:
        return None

    async def receive_messages(self) -> Any:
        while (msg := await self.inbox.get()) is not None:
            yield msg


class CaptureClaude(ClaudeRuntime):
    """The daemon's ClaudeRuntime; records each refusal to open a session."""

    refusals: list[tuple[str, str]]

    async def _open(self, spec: Any, resume: str | None) -> None:
        token = _OPENING.set(spec)
        try:
            await super()._open(spec, resume)
        except Exception as exc:
            self.refusals.append((spec.run_id, str(exc)))
            raise
        finally:
            _OPENING.reset(token)


def codex_view(env: dict[str, str], cwd: Path) -> dict[str, Any]:
    """Codex's own `config/read` answer: the account's CODEX_HOME/config.toml
    as the `user` layer and the worktree's .codex/config.toml as the
    `project` layer (each only when the file exists)."""
    layers: list[dict[str, Any]] = []
    effective: dict[str, Any] = {}
    home = env.get("CODEX_HOME")
    sources = []
    if home:
        sources.append(("user", Path(home) / "config.toml", {}))
    project = Path(cwd) / ".codex" / "config.toml"
    sources.append(("project", project, {"dotCodexFolder": str(project.parent)}))
    for kind, path, extra in sources:
        if not path.is_file():
            continue
        cfg = tomllib.loads(path.read_text())
        layers.append(
            {
                "name": {"type": kind, "file": str(path), **extra},
                "version": "v",
                "config": cfg,
            }
        )
        effective.update(cfg)
    return {"config": effective, "origins": {}, "layers": layers}


class CaptureCodexConn:
    """The Codex app-server connection: records env and requests; answers
    `config/read` (codex_view), `thread/start|resume` and `turn/start`."""

    def __init__(self, session: Session, cwd: Path) -> None:
        self.session = session
        self.cwd = cwd
        self._closed = False

    @property
    def alive(self) -> bool:
        return not self._closed

    async def start(self) -> None:
        return None

    async def request(
        self, method: str, params: dict[str, Any], timeout: float = 60.0
    ) -> dict[str, Any]:
        self.session.calls.append((method, json.loads(json.dumps(params))))
        if method == "config/read":
            return codex_view(self.session.env or {}, self.cwd)
        if method in ("thread/start", "thread/resume"):
            return {"thread": {"id": "thr_capture"}}
        if method == "turn/start":
            text = "".join(
                str(i.get("text", ""))
                for i in params.get("input", ())
                if isinstance(i, dict)
            )
            self.session.prompts.append(text)
            return {"turn": {"id": "turn_capture"}}
        return {}

    async def close(self, grace: float = 0.0) -> None:
        self._closed = True


class CaptureCodex(CodexRuntime):
    """The daemon's CodexRuntime; its app-server connection is captured."""

    world: Any = None
    refusals: list[tuple[str, str]]

    def _connection(self, spec: Any, env: Any, session: Any, capabilities: Any) -> Any:
        s = Session("codex", spec, env=dict(env))
        self.world.sessions.append(s)
        return CaptureCodexConn(s, Path(spec.cwd))

    async def _open(self, spec: Any, resume: str | None) -> Any:
        try:
            return await super()._open(spec, resume)
        except Exception as exc:
            self.refusals.append((spec.run_id, str(exc)))
            raise


# --- worlds ---


def edit_yaml(path: Path, update: Any) -> None:
    data = yaml.safe_load(path.read_text())
    update(data)
    path.write_text(yaml.safe_dump(data))


class SecurityMixin:
    """M4's World (or M4L's, M4b's) with the daemon's own runtimes behind
    capturing transports, optional server mode and the real environment.

    Keyword arguments (before the base class's own):
    - `server`: server mode (worker users, hop wrappers, check-worker hop);
    - `real_environ`: `build()` reads (and pops its secrets from)
      os.environ, as the daemon does, instead of M4's `{}`;
    - `settings`, `repo`: updates to switchboard.yaml and to repos.yaml's
      first repo (`app`)."""

    def __init__(
        self,
        tmp_path: Path,
        monkeypatch: Any,
        *,
        server: bool = False,
        real_environ: bool = False,
        settings: dict[str, Any] | None = None,
        repo: dict[str, Any] | None = None,
        **kw: Any,
    ) -> None:
        super().__init__(tmp_path, monkeypatch, **kw)  # type: ignore[call-arg]
        self.server = server
        self.real_environ = real_environ
        self.sessions: list[Session] = []
        self.root = tmp_path / "root"  # what root installs (egress, netns)
        self.root.mkdir()
        self.installed_dir = self.root / "etc-egress"
        self.netns_dir = self.root / "netns"
        self.netns_dir.mkdir()
        self.mp = monkeypatch
        self._setup: SimpleNamespace | None = None
        update = dict(settings or {})
        if server:
            update.update(SERVER_SETTINGS)
            monkeypatch.setattr(repo_guard, "PLATFORM", "darwin")
        self.edit_settings(**update)
        if server:

            def check_worker(data: dict) -> None:
                data["delivery"] = {
                    **data.get("delivery", {}),
                    "check_worker_cli": CHECK_WORKER_CLI,
                }

            edit_yaml(self.cfg / "switchboard.yaml", check_worker)
        if repo:
            self.edit_repo(**repo)

    # --- config ---

    def edit_settings(self, **update: Any) -> None:
        edit_yaml(self.cfg / "switchboard.yaml", lambda d: d.update(update))

    def edit_repo(self, **update: Any) -> None:
        edit_yaml(self.cfg / "repos.yaml", lambda d: d["repos"][0].update(update))

    def load(self) -> Config:
        return load_config(self.cfg)

    # --- the daemon ---

    def _runtimes(self, config: Config) -> dict[str, Any]:
        self.egress = RunEgress(
            config, installed_dir=self.installed_dir, netns_dir=self.netns_dir
        )
        claude = CaptureClaude.for_config(
            config,
            client_factory=lambda options: CaptureClient(self, options),
            egress=self.egress,
        )
        claude.refusals = []
        codex = CaptureCodex(
            config.codex_cli_prefix(),
            CodexRuntime.for_config(config).env_for,
            self.egress,
        )
        codex.world, codex.refusals = self, []
        return {"claude": claude, "codex": codex}

    def start(self) -> Any:
        if not self.real_environ:
            return super().start()  # type: ignore[misc]
        from tests.e2e import m4_harness

        real = m4_harness.build

        def build(*args: Any, **kwargs: Any) -> Any:
            kwargs["environ"] = os.environ
            return real(*args, **kwargs)

        m4_harness.build = build  # type: ignore[assignment]
        try:
            return super().start()  # type: ignore[misc]
        finally:
            m4_harness.build = real  # type: ignore[assignment]

    # --- sessions ---

    def session_of(self, run_id: str) -> Session:
        found = [
            s for s in self.sessions if s.spec is not None and s.spec.run_id == run_id
        ]
        assert found, f"no session for run {run_id}"
        return found[-1]

    def refusals(self) -> list[tuple[str, str]]:
        runtimes = self.runtimes.values()
        return [r for rt in runtimes for r in getattr(rt, "refusals", [])]

    # --- egress (server) ---

    def egress_render(self, out: Path | None = None) -> tuple[int, str, str]:
        """`switchboard egress render --out <staging>` as the daemon user."""
        staging = out or self.root / "staging"
        return run_cli(
            "egress", "render", "--out", str(staging), "--config", str(self.cfg)
        )

    def egress_setup(self) -> subprocess.CompletedProcess:
        """Root's `egress-setup` (a copy, stub binaries) on what the CLI
        rendered into `<root>/staging`."""
        if self._setup is None:
            self._setup = setup_world(self.root, self.load())
            assert self._setup.egress == self.installed_dir
        code, _, err = self.egress_render(self._setup.staging)
        assert code == 0, err
        return run_setup(self._setup)

    def create_namespaces(self, *names: str) -> None:
        """What `switchboard-netns@<ns>.service` leaves: /run/netns/<ns>."""
        for ns in names:
            (self.netns_dir / ns).touch()


class SecurityWorld(SecurityMixin, World):
    pass


# --- the proxy's boundaries ---

PUBLIC = "151.101.0.223"  # what the fake resolver answers by default (pypi.org's)


class FakeResolver:
    """host -> answers; any other host gets PUBLIC. Records every question."""

    def __init__(self, answers: dict[str, list[str]] | None = None) -> None:
        self.answers = dict(answers or {})
        self.asked: list[str] = []

    async def resolve(self, host: str) -> list[str]:
        self.asked.append(host)
        return list(self.answers.get(host, [PUBLIC]))


class Upstream:
    """The internet behind the proxy, in-process on 127.0.0.1:0: echoes
    every byte and records them."""

    def __init__(self) -> None:
        self.received = bytearray()
        self.server: asyncio.base_events.Server | None = None
        self.port = 0

    async def start(self) -> None:
        self.server = await asyncio.start_server(
            self._handle, "127.0.0.1", 0, backlog=1024
        )
        self.port = self.server.sockets[0].getsockname()[1]

    async def _handle(self, r: asyncio.StreamReader, w: asyncio.StreamWriter) -> None:
        try:
            while data := await r.read(65536):
                self.received += data
                w.write(data)
                await w.drain()
        except (ConnectionError, OSError):
            pass
        finally:
            w.close()

    def close(self) -> None:
        if self.server is not None:
            self.server.close()


class RecordingConnector:
    """Records the address the proxy dials, then dials the Upstream instead
    (never the internet)."""

    def __init__(self, upstream: Upstream) -> None:
        self.upstream = upstream
        self.opened: list[tuple[str, int]] = []

    async def open(self, ip: str, port: int) -> Any:
        self.opened.append((ip, port))
        return await asyncio.open_connection("127.0.0.1", self.upstream.port)


# --- the launcher chain (server) ---


def sudo_keep(program: str) -> list[str]:
    """deploy/sudoers' `env_keep` for `program` (its Defaults! line)."""
    line = next(
        x for x in keys(DEPLOY / "sudoers") if x.startswith(f"Defaults!{program} ")
    )
    return line.split('env_keep += "')[1].removesuffix('"').split()


@dataclass
class Launch:
    hop_argv: list[str]  # what the hop asked sudo for
    sudo_env: dict[str, str]  # what sudo's env_keep let through
    prefix: list[str]  # ip netns exec ... env -i
    env: dict[str, str]  # the CLI's environment
    tail: list[str]  # the wrapper and its arguments
    flat: str  # every argument the launcher passed, one per line


class Root:
    """The deploy side of one server: the hop wrappers (a copy each, with a
    recording sudo) and the launcher (a copy over temp namespace dirs)."""

    def __init__(self, base: Path, namespaces: tuple[str, ...]) -> None:
        base.mkdir(parents=True, exist_ok=True)
        self.launcher = launcher_world(base / "launcher", namespaces)
        self.hops = base / "hops"
        self.hops_bin = self.hops / "bin"
        self.record_file = make_stubs(self.hops_bin)
        self.scripts: dict[str, Path] = {}
        for name in ("worker-cli", "codex-worker-cli"):
            text = (DEPLOY / name).read_text()
            path = self.hops / name
            path.write_text(text.replace("/usr/bin/sudo", str(self.hops_bin / "sudo")))
            self.scripts[name] = path

    def spawn(self, hop: str, env: dict[str, str], cwd: Path, *args: str) -> Launch:
        """The daemon spawns `hop` with `env` (what the SDK / CodexRuntime
        would): the hop's sudo call; sudo keeps deploy/sudoers' names for the
        launcher; the launcher (copy) builds the CLI's env and execs `ip`."""
        self.record_file.unlink(missing_ok=True)
        proc = subprocess.run(
            ["bash", str(self.scripts[hop]), *args],
            env=env,
            cwd=cwd,
            capture_output=True,
            text=True,
        )
        assert proc.returncode == 0, proc.stderr
        (call,) = [
            json.loads(x)
            for x in self.record_file.read_text().splitlines()
            if json.loads(x)["cmd"] == "sudo"
        ]
        argv = call["argv"]
        assert argv[:3] == ["-n", "--", NETNS_EXEC], argv
        kept = {n: call["env"][n] for n in sudo_keep(NETNS_EXEC) if n in call["env"]}
        lw = self.launcher
        lw.record.unlink(missing_ok=True)
        out = run_launcher(lw, *argv[3:], env=kept, cwd=cwd)
        assert out.returncode == 0, out.stderr
        prefix, got, tail = launched(lw)
        (ip,) = recorded(lw, "ip")
        return Launch(argv, kept, prefix, got, tail, "\n".join(ip["argv"]))

    def refuse(self, *args: str) -> tuple[int, str, list[Any]]:
        """The launcher called with `args` directly: (exit, stderr, ip calls)."""
        lw = self.launcher
        lw.record.unlink(missing_ok=True)
        out = run_launcher(lw, *args)
        return out.returncode, out.stderr, recorded(lw, "ip")

    @contextlib.contextmanager
    def loosened(self) -> Iterator[None]:
        """A REGRESSION for a scenario to catch: the launcher's namespace
        rule loosened to `^.+$` (its own copy's line replaced, restored on
        exit)."""
        lw = self.launcher
        text = lw.script.read_text()
        line = next(x for x in keys(lw.script) if x.startswith("NS_RE="))
        assert text.count(line) == 1, line
        lw.script.write_text(text.replace(line, "NS_RE='^.+$'"))
        try:
            yield
        finally:
            lw.script.write_text(text)


# hop -> (launcher target, worker user, wrapper)
TARGETS = {
    "worker-cli": ("claude", "sbworker", WORKER),
    "codex-worker-cli": ("codex", "sbcodex", CODEX_WORKER),
}
