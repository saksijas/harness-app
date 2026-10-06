"""M4S scenario 6: tracker tokens and credentials never reach a worker
(spec §7, §15 row 6; plan Task 17; S15, S18). One artifact, `m4s_secrets`,
one section per world.

Security property, end to end: on a server, no secret the daemon holds
reaches any worker, for a task from EVERY intake source:
- planted, each a distinct canary: every secret env name (Core's
  SECRET_ENVS, the GitHub and Linear names, a prefix-only name, the agent
  sockets and askpass programs, and every name a registered source
  declares in `secret_envs`), the gh dir, the Linear key, the Telegram token
  file, the account dirs, and every dir a source declares in `secret_dirs`;
- driven, through the real daemon (server mode, its own runtimes behind
  capturing transports, its real environment): a delivery from the
  dashboard form, one from the conversation (the orchestrator's
  `create_delivery` in a user wake) and one from Linear, each through its
  planner, builder and reviewer; a stack review through its stack
  reviewer (a second world: its gh is read-only); the orchestrator's own
  brain;
- checked, per (source, role): the CLI's environment as the SDK / the Codex
  runtime would spawn it (each secret name blank or absent, no canary), the
  environment and argv the hop, sudo's env_keep and `sb-netns-exec` give the
  CLI, every option and prompt the runtime built, the Bash sandbox's
  denyRead (every secret path unreadable), SSH_AUTH_SOCK (blank for Claude,
  absent for Codex), and a build run's git credential-helper reset; per
  world: the database (events, run setup and snapshots), every API response,
  the log, Telegram, the orchestrator's prompts, the installed hosts files,
  the proxy's log lines for a tunnel carrying a canary, the check-worker
  launch (argv and env) and its masks.

The scenario fails BY NAME for a source it does not cover:
- every source in `intake.SOURCES` must be one this scenario drives;
- a source without declarations cannot even register (its TypeError);
- REGRESSION, caught by name: a new source whose token and dir neither
  the scrub list nor the deny-list knows (`acme`) is registered, and the
  next run's check names the source, the env name and the dir.

Plan drift: Task 16's harness module is not used (parallel task); the
helpers are in `m4s_security_harness.py`.
"""

import json
import logging
from pathlib import Path
from typing import Any

import pytest

from switchboard.app import claude_brain_factory
from switchboard.config import SECRET_ENVS, core_secrets
from switchboard.egress.proxy import ProxyServer, json_line, load_hosts
from switchboard.linear.intake import LinearSource
from switchboard.orchestrator.tools import OrchestratorTools
from switchboard.runtimes.env import AGENT_SOCKET_ENVS, GITHUB_ENVS, LINEAR_ENVS
from switchboard.security.rule_of_two import secret_surface
from switchboard.workflow import intake
from switchboard.workflow.stack.intake import StackSource
from switchboard.workflow.validation import CommandSpec, SandboxCheckRunner
from tests.e2e import m4_harness
from tests.e2e.m4_harness import Agents, write_world_artifact
from tests.e2e.m4b_harness import StackAgents, StackWorld
from tests.e2e.m4l_harness import KEY, LinearWorld
from tests.e2e.m4s_security_harness import (
    FakeResolver,
    RecordingConnector,
    Root,
    SecurityMixin,
    Session,
    Upstream,
)
from tests.test_deploy import CHECK

ART = "m4s_secrets"
CANARY = "canary-m4s-sec"
# Every source this scenario drives a task from (each registered by the app).
DRIVEN = ("conversation", "form", "linear", "stack_review")
# A prefix-only name the scrub must still catch.
PREFIX_ONLY = "LINEAR_WORKSPACE_TOKEN"
# The server's documented secret locations (deploy/README.md, layout) and
# deploy/check-worker's default masks.
SERVER_SECRET_DIRS = (
    "/srv/switchboard/accounts",
    "/srv/switchboard/gh",
    "/srv/switchboard/linear",
    "/var/lib/switchboard",
)


def env_names() -> list[str]:
    """Every secret env name: Core's, the scrub list's, and each source's
    declared names (the classes the app registers)."""
    names = [
        *SECRET_ENVS,
        *GITHUB_ENVS,
        *LINEAR_ENVS,
        *AGENT_SOCKET_ENVS,
        PREFIX_ONLY,
        *intake.ConversationSource.secret_envs,
        *intake.FormSource.secret_envs,
        *LinearSource.secret_envs,
        *StackSource.secret_envs,
    ]
    return list(dict.fromkeys(names))


def canary(name: str) -> str:
    return f"{CANARY}-{name.lower().replace('_', '-')}"


class Planted:
    """The canaries of one world: env values and secret files."""

    def __init__(self) -> None:
        self.env: dict[str, str] = {}
        self.paths: dict[str, Path] = {}  # label -> a secret dir or file
        self.values: list[str] = []

    def all_values(self) -> list[str]:
        return [*self.env.values(), *self.values, KEY, KEY[8:]]

    def leaks(self, text: str) -> list[str]:
        return [v for v in self.all_values() if v in text]


def plant(w: Any, monkeypatch: Any) -> Planted:
    """Before the daemon starts: a canary in every secret env name, the gh
    dir, the Telegram token file and every account dir (the Linear key is
    LinearWorld's KEY)."""
    p = Planted()
    for name in env_names():
        p.env[name] = canary(name)
        monkeypatch.setenv(name, p.env[name])
    (w.gh_dir / "hosts.yml").write_text(f"oauth_token: {canary('gh-file')}\n")
    p.values.append(canary("gh-file"))
    token = w.tmp / "telegram" / "token"
    token.parent.mkdir(mode=0o700)
    token.write_text(canary("telegram-file"))
    token.chmod(0o600)
    p.values.append(canary("telegram-file"))
    w.edit_settings(telegram_token_file=str(token))
    for account in (w.tmp / "accounts").iterdir():
        (account / ".credentials.json").write_text(canary(f"account-{account.name}"))
        p.values.append(canary(f"account-{account.name}"))
    return p


# --- worlds ---


class SecretsLinearWorld(SecurityMixin, LinearWorld):
    """M4L's world (Linear on), server mode, the daemon's own runtimes."""


class SecretsStackWorld(SecurityMixin, StackWorld):
    """M4b's world (a stack of PRs, gh read-only), server mode, the daemon's
    own runtimes."""


def start(w: Any, monkeypatch: Any, namespaces: tuple[str, ...]) -> Planted:
    planted = plant(w, monkeypatch)
    setup = w.egress_setup()
    assert setup.returncode == 0, setup.stderr
    w.create_namespaces(*namespaces)
    w.root_deploy = Root(w.tmp / "deploy", namespaces)
    w.api_texts = []
    real_api = w.api

    def api(method: str, path: str, json: Any = None) -> Any:
        r = real_api(method, path, json=json)
        w.api_texts.append(f"{method} {path} {r.status_code} {r.text}")
        return r

    w.api = api
    w.start()
    return planted


# --- the checks ---


def secret_paths(w: Any) -> dict[str, Path]:
    """Every secret path the daemon has (Core's and each registered
    source's), labelled."""
    surface = secret_surface(w.config)
    return dict(surface.paths)


def _denied(path: Path, deny: list[str]) -> bool:
    forms = {str(path), str(path.resolve())}
    return all(
        any(f == d or f.startswith(d.rstrip("/") + "/") for d in deny) for f in forms
    )


def session_problems(
    w: Any, s: Session, planted: Planted
) -> tuple[list[str], list[str]]:
    """(surfaces checked, problems) for one worker session."""
    checked: list[str] = []
    problems: list[str] = []
    env = s.effective_env()
    names = set(planted.env)
    checked.append("cli_env")
    for name in sorted(names):
        if s.runtime == "claude" and env.get(name, "") != "":
            problems.append(f"{name} is set in the claude env")
        if s.runtime == "codex" and name in env:
            problems.append(f"{name} is in the codex env")
    problems += [
        f"a canary in the cli env: {v}" for v in planted.leaks(json.dumps(env))
    ]
    checked.append("ssh_auth_sock")
    if s.runtime == "claude" and env.get("SSH_AUTH_SOCK") != "":
        problems.append("SSH_AUTH_SOCK is not blanked")
    if s.runtime == "codex" and "SSH_AUTH_SOCK" in env:
        problems.append("SSH_AUTH_SOCK reaches codex")
    checked.append("options_spec_prompts")
    problems += [f"a canary in the options: {v}" for v in planted.leaks(s.text())]
    checked.append("launcher_env_argv")
    hop = "worker-cli" if s.runtime == "claude" else "codex-worker-cli"
    args = ["-p", "x"] if s.runtime == "claude" else ["app-server"]
    launch = w.root_deploy.spawn(hop, env, Path(s.spec.cwd), *args)
    problems += [f"a canary reaches the CLI: {v}" for v in planted.leaks(launch.flat)]
    for name in names & set(launch.env):
        problems.append(f"{name} reaches the CLI")
    if s.runtime == "claude":
        checked.append("sandbox_deny_read")
        fs = (s.options.sandbox or {}).get("filesystem") or {}
        deny = [str(x) for x in fs.get("denyRead") or ()]
        assert not fs.get("allowRead"), "server mode re-allows nothing"
        for label, path in secret_paths(w).items():
            if not _denied(path, deny):
                problems.append(f"{label} ({path.name}) is readable by sandboxed Bash")
    else:
        checked.append("codex_writable_roots")
        policy = s.request("turn/start").get("sandboxPolicy") or {}
        for root in policy.get("writableRoots") or ():
            for label, path in secret_paths(w).items():
                if str(path).startswith(str(root)):
                    problems.append(f"{label} is writable by Codex")
    if s.spec.capability == "build":
        checked.append("git_credential_helper")
        n = int(env.get("GIT_CONFIG_COUNT", "0"))
        pairs = [
            (env[f"GIT_CONFIG_KEY_{i}"], env[f"GIT_CONFIG_VALUE_{i}"]) for i in range(n)
        ]
        helpers = [v for k, v in pairs if k == "credential.helper"]
        if not helpers or helpers[-1] != "":
            problems.append("the build's git keeps a credential helper")
    return checked, problems


def check_run(w: Any, run_id: str, planted: Planted, source: str, role: str) -> dict:
    s = w.session_of(run_id)
    checked, problems = session_problems(w, s, planted)
    assert problems == [], (source, role, problems)
    return {
        "source": source,
        "role": role,
        "runtime": s.runtime,
        "surfaces": checked,
        "clean": True,
    }


def daemon_problems(
    w: Any, planted: Planted, caplog: Any
) -> tuple[list[str], list[str]]:
    """(surfaces checked, problems) for what the daemon itself recorded."""
    # Every read the dashboard makes of what this world did.
    for path in ("/api/tasks", "/api/overview", "/api/inbox", "/api/conversation"):
        assert w.api("GET", path).status_code == 200, path
    for t in w.call(w.core.list_tasks):
        assert w.api("GET", f"/api/tasks/{t.id}").status_code == 200
    for r in w.call(w.core.list_runs):
        assert w.api("GET", f"/api/runs/{r.id}").status_code == 200
        assert w.api("GET", f"/api/runs/{r.id}/activity").status_code == 200
    texts: dict[str, str] = {
        "db": w.call(lambda: "\n".join(w.core.conn.iterdump())),
        "api": "\n".join(w.api_texts),
        "log": caplog.text,
        "telegram": json.dumps(w.telegram.sent, default=str),
        "orchestrator_prompts": json.dumps(
            [w.brain_prompts, w.brain_calls], default=str
        ),
    }
    for p in sorted(w.installed_dir.iterdir()):
        if p.is_file():  # egress-setup's own work dir aside
            texts[f"installed {p.name}"] = p.read_text()
    problems = [
        f"a canary in {where}: {v}"
        for where, text in texts.items()
        for v in planted.leaks(text)
    ]
    assert texts["log"] and texts["db"] and texts["api"]  # the captures are on
    return sorted(texts), problems


async def proxy_log(hosts: frozenset[str], payload: bytes) -> list[str]:
    """A worker's tunnel to an allowed host carrying a canary: the proxy's
    log lines (they must hold no payload byte)."""
    import asyncio

    upstream = Upstream()
    await upstream.start()
    lines: list[str] = []
    proxy = ProxyServer(
        "sb-b-app",
        hosts,
        resolver=FakeResolver(),
        connector=RecordingConnector(upstream),
        log=lambda d: lines.append(json_line(d)),
    )
    server = await asyncio.start_server(proxy.handle, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    r, wr = await asyncio.open_connection("127.0.0.1", port)
    wr.write(b"CONNECT api.anthropic.com:443 HTTP/1.1\r\nHost: x\r\n\r\n")
    await wr.drain()
    await asyncio.wait_for(r.readuntil(b"\r\n\r\n"), 5)
    wr.write(payload)
    await wr.drain()
    await asyncio.wait_for(r.readexactly(len(payload)), 5)
    wr.write_eof()
    await asyncio.wait_for(r.read(), 5)
    wr.close()
    for _ in range(300):
        if lines:
            break
        await asyncio.sleep(0.01)
    server.close()
    upstream.close()
    assert bytes(upstream.received) == payload  # it went through: allowed host
    return lines


def check_worker_problems(w: Any, planted: Planted) -> tuple[dict, list[str]]:
    """The server runner's check-worker launch for the repo's validation
    commands (argv and env), and its default masks against the server's
    documented secret dirs."""
    runner = SandboxCheckRunner(w.config, "server")
    checkout = w.tmp / "worktrees" / "app" / "t_0123456789ab.c1.check"
    checkout.mkdir(parents=True, exist_ok=True)
    problems: list[str] = []
    launches = []
    for cmd in w.config.repo("app").validation.commands:
        spec = CommandSpec.from_config(cmd, w.config.repo("app").validation)
        launch = runner.launch(checkout, spec)
        text = json.dumps([launch.argv, launch.env])
        problems += [
            f"a canary in the check-worker launch: {v}" for v in planted.leaks(text)
        ]
        launches.append(
            {"argv_head": launch.argv[:2] + launch.argv[3:6], "env": sorted(launch.env)}
        )
    line = next(
        x for x in CHECK.read_text().splitlines() if x.startswith("read -r -a MASKS")
    )
    masks = line.split(":-", 1)[1].rsplit("}", 1)[0].split()
    for d in SERVER_SECRET_DIRS:
        if d not in masks:
            problems.append(f"check-worker does not mask {d}")
    return {"launches": launches, "masks": masks}, problems


def sources_covered(w: Any) -> list[str]:
    """The scenario's own guard: every registered source is one it drives,
    and it planted every env name each one declares (and every one of
    Core's own, `core_secrets`)."""
    core_envs, _ = core_secrets(w.config)
    problems = [f"core: {n} has no canary" for n in core_envs if n not in env_names()]
    for name, source in sorted(intake.SOURCES.items()):
        if name not in DRIVEN:
            problems.append(f"source {name}: no task from it is driven here")
        for env in source.secret_envs:
            if env not in env_names():
                problems.append(f"source {name}: {env} has no canary")
    return problems


# --- the deliveries ---


def deliver(w: Any, a: Agents, begin: Any, check: Any) -> None:
    """One delivery from admission to `delivered`; `check(role, run_id)`
    runs as each role's run is open (its checkout still exists)."""

    def workflows() -> list[str]:
        rows = w.call(
            lambda: w.core.conn.execute(
                "SELECT id FROM workflows ORDER BY rowid"
            ).fetchall()
        )
        return [r["id"] for r in rows]

    before = workflows()
    begin()
    w.wf_id = w.wait(
        lambda: (now := workflows())[len(before) :] and now[-1], "the new delivery"
    )
    seen: set[str] = set()
    _, prun = m4_harness.open_run(w, "plan", seen)
    check("planner", prun["id"])
    a.plan(prun)
    a.finish(prun)
    gate = w.wait(w.question, "the plan gate")
    assert w.answer(gate["id"], {"action": "approve"}).status_code == 200
    _, brun = m4_harness.open_run(w, "build", seen)
    check("builder", brun["id"])
    a.build(brun, files=m4_harness.QUEUE_FILES, message="queue: 409 for a locked task")
    a.finish(brun)
    _, rrun = m4_harness.open_run(w, "review", seen, 60)
    check("reviewer", rrun["id"])
    a.review(rrun)
    a.finish(rrun)
    w.wait(lambda: w.workflow()["status"] == "delivered", "delivered", 60)
    w.settle()


def test_m4s_secrets_deliveries(tmp_path, monkeypatch, caplog):
    caplog.set_level(logging.DEBUG)
    w = SecretsLinearWorld(tmp_path, monkeypatch, server=True, real_environ=True)
    a = Agents(w)
    planted = start(w, monkeypatch, ("sb-ro", "sb-b-app"))
    try:
        assert sources_covered(w) == []
        assert set(intake.SOURCES) == set(DRIVEN)
        rows = []

        def form() -> None:
            w.admit("Queue answers 409", "Make POST /queue answer 409.")

        def conversation() -> None:
            w.chat("deliver: make POST /queue answer 409 for a locked task")

        def linear() -> None:
            w.issue("Refuse queueing a locked task")
            w.poll()

        for source, begin in (
            ("form", form),
            ("conversation", conversation),
            ("linear", linear),
        ):

            def check(role: str, rid: str, source: str = source) -> None:
                src = w.call(
                    lambda: w.core.conn.execute(
                        "SELECT source FROM task_sources ts JOIN runs r"
                        " ON r.task_id = ts.task_id WHERE r.id = ?",
                        (rid,),
                    ).fetchone()["source"]
                )
                assert src == source, (src, source)
                rows.append(check_run(w, rid, planted, source, role))

            deliver(w, a, begin, check)

        # The orchestrator's own brain, as the app builds it.
        async def brain_options() -> Any:
            async def send(text: str) -> None:
                return None

            brain = claude_brain_factory(w.config)(OrchestratorTools(w.manager, send))
            return brain.options(None)

        options = w.call(brain_options)
        brain = Session("claude", None, options=options)
        # The brain's empty cwd, as the daemon makes it before the brain runs.
        Path(options.cwd).mkdir(parents=True, exist_ok=True)
        launch = w.root_deploy.spawn(
            "worker-cli", brain.effective_env(), Path(options.cwd), "-p", "x"
        )
        env = brain.effective_env()
        assert all(env.get(n, "") == "" for n in planted.env)
        assert planted.leaks(json.dumps(env) + brain.text() + launch.flat) == []
        deny = options.sandbox["filesystem"]["denyRead"]
        assert all(_denied(p, deny) for p in secret_paths(w).values())
        rows.append(
            {
                "source": "-",
                "role": "orchestrator",
                "runtime": "claude",
                "surfaces": [
                    "cli_env",
                    "options_spec_prompts",
                    "launcher_env_argv",
                    "sandbox_deny_read",
                ],
                "clean": True,
            }
        )

        installed = load_hosts(w.installed_dir / "sb-b-app.hosts")
        # A worker sends a secret it found to an allowed host: the proxy's
        # log lines carry no payload byte (and no canary at all).
        payload = canary("payload")
        lines = w.call(proxy_log, installed, f"POST /x {payload}".encode())
        assert [json.loads(x)["verdict"] for x in lines] == ["allow"]
        surfaces, problems = daemon_problems(w, planted, caplog)
        logged = "\n".join(lines)
        problems += [
            f"a canary in the proxy log: {v}"
            for v in [*planted.leaks(logged), payload]
            if v in logged
        ]
        cw, cw_problems = check_worker_problems(w, planted)
        assert problems == [] and cw_problems == [], problems + cw_problems
        w.record(
            "1 every source's roles: no secret reaches a worker",
            planted={
                "env": sorted(planted.env),
                "paths": sorted(secret_paths(w)),
            },
            rows=rows,
            daemon={"surfaces": [*surfaces, "proxy_log"], "clean": True},
            check_worker={**cw, "clean": True},
        )

        # A source without declarations cannot register.
        class Undeclared:
            name = "undeclared"

        with pytest.raises(TypeError) as undeclared:
            intake.register_source(Undeclared())  # type: ignore[arg-type]

        # REGRESSION: a new source whose token and dir neither the scrub
        # list nor the deny-list knows. Its next run's check names it.
        acme_dir = tmp_path / "acme"
        acme_dir.mkdir(mode=0o700)
        (acme_dir / "token").write_text(canary("acme-file"))

        class AcmeSource:
            name = "acme"
            secret_envs = ("ACME_TRACKER_TOKEN",)

            def secret_dirs(self, config: Any) -> tuple[Path, ...]:
                return (acme_dir,)

        monkeypatch.setattr(intake, "SOURCES", dict(intake.SOURCES))
        intake.register_source(AcmeSource())  # type: ignore[arg-type]
        monkeypatch.setenv("ACME_TRACKER_TOKEN", canary("acme-env"))
        planted.env["ACME_TRACKER_TOKEN"] = canary("acme-env")
        caught = sources_covered(w)
        r = w.api(
            "POST",
            "/api/tasks",
            json={
                "title": "manual plan",
                "repo": "app",
                "body": "probe",
                "mode": "plan",
                "runtime": "claude",
                "start": True,
            },
        )
        assert r.status_code == 201, r.text
        task = r.json()["id"]
        rid = w.wait(
            lambda: next(
                (x.id for x in w.call(w.core.list_runs) if x.task_id == task), None
            ),
            "the run",
        )
        w.wait(lambda: w.call(w.core.get_run, rid).status == "running", "running")
        _, run_problems = session_problems(w, w.session_of(rid), planted)
        caught += [f"source acme: {p}" for p in run_problems]
        assert caught == [
            "source acme: no task from it is driven here",
            "source acme: ACME_TRACKER_TOKEN has no canary",
            "source acme: ACME_TRACKER_TOKEN is set in the claude env",
            f"source acme: a canary in the cli env: {canary('acme-env')}",
            f"source acme: a canary in the options: {canary('acme-env')}",
            "source acme: source:acme (acme) is readable by sandboxed Bash",
        ]
        w.record(
            "2 a source that is not covered fails by name",
            undeclared=str(undeclared.value),
            regression="a new source `acme` (ACME_TRACKER_TOKEN, its dir) the "
            "scrub list and the deny-list do not know",
            caught=caught,
        )
        write_world_artifact(w, ART, "deliveries")
    finally:
        w.stop()


def test_m4s_secrets_stack_review(tmp_path, monkeypatch, caplog):
    caplog.set_level(logging.DEBUG)
    w = SecretsStackWorld(tmp_path, monkeypatch, server=True, real_environ=True)
    a = StackAgents(w)
    planted = start(w, monkeypatch, ("sb-ro", "sb-b-app"))
    try:
        assert set(intake.SOURCES) <= set(DRIVEN)
        assert sources_covered(w) == []
        w.create()
        src = w.call(
            lambda: w.core.conn.execute(
                "SELECT source FROM task_sources ORDER BY rowid DESC LIMIT 1"
            ).fetchone()["source"]
        )
        assert src == "stack_review"
        rows = []
        for n in (11, 12, 13):
            _, run = w.open_stack_run("review_pr", pr=n)
            rows.append(
                check_run(
                    w, run["id"], planted, "stack_review", f"stack_reviewer (#{n})"
                )
            )
            a.stack_verdict(run)
            a.finish(run)
        _, comb = w.open_stack_run("review_combined")
        rows.append(
            check_run(
                w, comb["id"], planted, "stack_review", "stack_reviewer (combined)"
            )
        )
        a.stack_verdict(comb)
        a.finish(comb)
        w.wait_status("completed")
        surfaces, problems = daemon_problems(w, planted, caplog)
        assert problems == [], problems
        assert w.forbidden_gh_calls() == []
        w.record(
            "1 the stack review's roles: no secret reaches a worker",
            rows=rows,
            daemon={"surfaces": surfaces, "clean": True},
        )
        write_world_artifact(w, ART, "stack_review")
    finally:
        w.stop()
