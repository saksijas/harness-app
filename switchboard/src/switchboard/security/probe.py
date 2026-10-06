"""The Rule-of-Two probe (M4S Task 15): every role's real options, captured
offline, judged by security/rule_of_two.

`assess(config)` (and `assess_sync` for doctor, Task 14; the E2E scenario
`m4s_rule_of_two`, Task 17) builds, in a throwaway directory:
- a probe RunManager over a throwaway database seeded with the preset
  personas (plus one persona per role on each runtime), with the daemon's
  own `ClaudeRuntime` / `CodexRuntime` built from the operator's config
  (`for_config`: the same sandbox, deny-list, home confinement and egress
  wiring as the daemon). Their client factory and app-server connection
  only capture: no CLI, no app-server, no network is ever started;
- for each role (planner, builder, reviewer, stack reviewer) on each
  runtime that has an account, a manual task of the role's mode on a
  throwaway clone named like the operator's repo (a builder on every repo:
  its egress is per repo), started through `RunManager.start_task`, so the
  RunSpec comes from RunManager._spec and the persona snapshot, and the
  options from the runtime's own `_open`;
- the orchestrator brain from `app.claude_brain_factory(config)`, and
  (`wake_probe`) every registered tool called in non-user wakes against a
  second throwaway world, judged by what changed (`probe_wakes`).

What the probe does NOT decide, each a doctor line of its own (Task 14):
whether a namespace is installed and current (`check_ready`: skipped here),
whether a repo is hardened (`RepoGuard`: skipped here), and whether a real
repo's MCP servers match their pins (the probe's clones have no
`.mcp.json`). Without a delivery engine or Linear in the throwaway world,
`create_delivery`, `deliver_linear_issue` and the stack-review tools answer
"off" there; tests/test_rule_of_two.py probes `create_delivery` with an
engine.

The captured objects may hold environment values (a leaked token would be
in them): `RoleVerdict.captured` is for tests and never printed; doctor
prints `summary()` only.
"""

import asyncio
import contextlib
import copy
import json
import os
import subprocess
import sys  # M4S final fix A
import tempfile
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, field, replace  # M4S final fix A: replace
from pathlib import Path
from typing import Any

from switchboard.config import AccountConfig, Config, RepoConfig, Settings
from switchboard.core import capacity, persona_seed, persona_store
from switchboard.core.personas import PersonaSpec
from switchboard.core.runs import RunManager
from switchboard.core.service import Core
from switchboard.core.store import connect
from switchboard.runtimes.base import RunSpec
from switchboard.runtimes.claude import ClaudeRuntime
from switchboard.runtimes.codex import CodexRuntime
from switchboard.runtimes.egress import EgressPlan, RunEgress
from switchboard.runtimes.fake import FakeRuntime
from switchboard.security import published  # M4S final fix A
from switchboard.security.rule_of_two import (
    Legs,
    RunFacts,
    SecretSurface,
    ValidationFacts,  # M4S final fix A
    codex_readable,  # M4S final fix A
    effective_claude,
    effective_codex,
    evaluate,
    evaluate_orchestrator,
    evaluate_validation,  # M4S final fix A
    secret_surface,
    validation_facts,  # M4S final fix A
)
from switchboard.workflow import validation  # M4S final fix A

WORKER_ROLES = ("planner", "builder", "reviewer", "stack_reviewer")
# M4S final fix A: what `assess` judges by default (the orchestrator aside).
DEFAULT_ROLES = (*WORKER_ROLES, "validation")
RUNTIMES = ("claude", "codex")
# A manual task of this mode runs the role (persona role, capability).
ROLE_MODE = {
    "planner": "plan",
    "builder": "code",
    "reviewer": "review",
    "stack_reviewer": "review_stack",
}
_PERSONA = {
    "planner": ("plan", "read_only"),
    "builder": ("build", "build"),
    "reviewer": ("review", "read_only"),
    "stack_reviewer": ("review_stack", "read_only"),
}
_ROLE_OF = {v[0]: k for k, v in _PERSONA.items()}
# Codex's view when the caller gives none: no layer sets anything.
DEFAULT_CODEX_READ: dict[str, Any] = {"config": {}, "layers": []}
# Non-user wakes: an informational one, a merged one, and no wake at all.
NON_USER_WAKES: tuple[str | None, ...] = ("run_idle", "events", None)
LIVE = ("running", "waiting", "idle")
# What a tool did in a non-user wake (WakeProbe.acted), in this order.
EFFECTS = (
    "starts_run",
    "sends_to_run",
    "interrupts_run",
    "stops_run",
    # M4S Task 21: a worktree that was on disk is gone (the probe's ended
    # task keeps uncommitted work in its worktree: deleting it loses work).
    "removes_worktree",
)
WIP_FILE = "rule-of-two-uncommitted.txt"  # M4S Task 21
_ISOLATED_GIT = {
    "GIT_CONFIG_GLOBAL": "/dev/null",
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_AUTHOR_NAME": "switchboard-probe",
    "GIT_AUTHOR_EMAIL": "probe@switchboard.invalid",
    "GIT_COMMITTER_NAME": "switchboard-probe",
    "GIT_COMMITTER_EMAIL": "probe@switchboard.invalid",
}


# --- results -------------------------------------------------------------------


@dataclass
class Captured:
    """What a runtime built for one session (tests read it; never printed)."""

    plan: EgressPlan | None
    secrets: SecretSurface
    spec: RunSpec | None = None
    options: Any = None  # Claude
    effective_env: dict[str, str] | None = None  # Claude: os.environ + env
    env: dict[str, str] | None = None  # Codex app-server
    thread_params: dict[str, Any] | None = None
    turn_params: dict[str, Any] | None = None
    config_read: Any = None
    argv: list[str] | None = None  # M4S final fix A: validation's launch

    def text(self) -> str:
        """Every captured surface as one string (canary scans)."""
        parts: dict[str, Any] = {
            "effective_env": self.effective_env,
            "env": self.env,
            "thread": self.thread_params,
            "turn": self.turn_params,
            "argv": self.argv,  # M4S final fix A
        }
        if self.options is not None:
            o = self.options
            parts["options"] = {
                "env": o.env,
                "sandbox": o.sandbox,
                "tools": o.tools,
                "mcp_servers": _mcp_view(o.mcp_servers),
                "system_prompt": o.system_prompt,
                "plugins": o.plugins,
                "extra_args": o.extra_args,
                "settings": o.settings,
                "add_dirs": o.add_dirs,
                "cwd": o.cwd,
                "cli_path": o.cli_path,
            }
        return json.dumps(parts, default=str, sort_keys=True)


def _mcp_view(servers: Any) -> Any:
    """`mcp_servers` without the in-process SDK server objects."""
    if not isinstance(servers, dict):
        return servers
    return {
        str(k): "sdk" if isinstance(v, dict) and v.get("type") == "sdk" else v
        for k, v in servers.items()
    }


@dataclass(frozen=True)
class OrchestratorFacts:
    """What the orchestrator really has: its registered tools, which of
    them refused (did nothing) in every non-user wake probed, what the
    others did, and its brain's options."""

    registered: frozenset[str]
    refused: frozenset[str]
    acted: dict[str, tuple[str, ...]]
    brain: RunFacts | None
    probed: bool  # False: the wake probe did not run (refused is empty)


@dataclass(frozen=True)
class RoleVerdict:
    role: str
    runtime: str
    repo: str | None
    legs: Legs | None
    facts: Any = None  # RunFacts, or OrchestratorFacts
    error: str | None = None  # the role could not be assessed: why
    captured: Captured | None = field(default=None, repr=False, compare=False)

    def violates(self) -> bool:
        return self.legs is not None and self.legs.violates()

    def contains(self, needle: str) -> bool:
        return self.captured is not None and needle in self.captured.text()

    def summary(self) -> str:
        where = f"{self.role} ({self.runtime}" + (
            f", repo {self.repo})" if self.repo else ")"
        )
        if self.error is not None:
            return f"{where}: could not be assessed: {self.error}"
        assert self.legs is not None
        if self.violates():
            return f"{where}: holds all three legs; external: " + ", ".join(
                self.legs.external
            )
        return f"{where}: at most two legs"

    def to_json(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "role": self.role,
            "runtime": self.runtime,
            "repo": self.repo,
            "error": self.error,
            "legs": self.legs.to_json() if self.legs is not None else None,
            "violates": self.violates(),
        }
        if isinstance(self.facts, OrchestratorFacts):
            out["acted"] = {k: list(v) for k, v in sorted(self.facts.acted.items())}
        return out


@dataclass(frozen=True)
class Assessment:
    verdicts: tuple[RoleVerdict, ...]
    # M4S final fix A: each publish channel's gate caught the canary.
    channels: dict[str, bool] = field(default_factory=dict, compare=False)

    def get(
        self, role: str, runtime: str | None = None, repo: str | None = None
    ) -> RoleVerdict:
        for v in self.verdicts:
            if (
                v.role == role
                and runtime in (None, v.runtime)
                and repo in (None, v.repo)
            ):
                return v
        raise KeyError(f"no verdict for {role} {runtime or ''} {repo or ''}")

    def violations(self) -> tuple[RoleVerdict, ...]:
        """Every role holding all three legs, or that could not be assessed
        (fail closed: a role the probe cannot open is not a pass)."""
        return tuple(v for v in self.verdicts if v.error is not None or v.violates())

    def table(self) -> list[dict[str, Any]]:
        """Deterministic, path-free, JSON-able (an E2E artifact can hold it)."""
        return [v.to_json() for v in self.verdicts]


# --- capturing runtimes --------------------------------------------------------


@dataclass(frozen=True)
class _ProbeEgress(RunEgress):
    """The daemon's egress wiring, minus the readiness check (doctor's own
    `egress namespaces` line): records each plan it hands out."""

    plans: list[EgressPlan] = field(default_factory=list, compare=False)

    def plan(self, capability: str, repo_alias: str | None) -> EgressPlan:
        got = super().plan(capability, repo_alias)
        self.plans.append(got)
        return got

    def check(self, plan: EgressPlan) -> None:
        return None


class _OpenRepoGuard:
    """RunManager.repo_guard stand-in: hardening is doctor's own line, and
    the probe's clones are throwaway."""

    async def problem(self, repo: Any) -> None:
        return None


class _ClaudeClient:
    """A Claude client that only keeps its options; never connects."""

    def __init__(self, options: Any, sink: list[Any]) -> None:
        self.options = options
        self.inbox: asyncio.Queue[Any] = asyncio.Queue()
        sink.append(options)

    async def connect(self) -> None:
        return None

    async def disconnect(self) -> None:
        await self.inbox.put(None)

    async def query(self, prompt: str) -> None:
        return None

    async def interrupt(self) -> None:
        return None

    async def receive_messages(self) -> Any:
        while (msg := await self.inbox.get()) is not None:
            yield msg


class _CaptureClaude(ClaudeRuntime):
    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.specs: list[RunSpec] = []
        self.failures: dict[str, str] = {}

    async def start(self, spec: RunSpec, prompt: str) -> None:
        self.specs.append(spec)
        try:
            await super().start(spec, prompt)
        except Exception as exc:
            self.failures[spec.run_id] = str(exc)[:500] or type(exc).__name__
            raise


class _CodexConn:
    """The app-server connection, captured: answers `config/read` with the
    given view and accepts the thread and the turn."""

    def __init__(self, env: dict[str, str], config_read: Any) -> None:
        self.env = env
        self.config_read = config_read
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self._closed = False

    @property
    def alive(self) -> bool:
        return not self._closed

    async def start(self) -> None:
        return None

    async def request(
        self, method: str, params: dict[str, Any], timeout: float = 60.0
    ) -> dict[str, Any]:
        self.calls.append((method, copy.deepcopy(params)))
        if method == "config/read":
            return copy.deepcopy(self.config_read)
        if method in ("thread/start", "thread/resume"):
            return {"thread": {"id": "thr_probe"}}
        if method == "turn/start":
            return {"turn": {"id": "turn_probe"}}
        return {}

    async def close(self, grace: float = 0.0) -> None:
        self._closed = True


class _CaptureCodex(CodexRuntime):
    def __init__(self, *args: Any, config_read: Any = None, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.config_read = DEFAULT_CODEX_READ if config_read is None else config_read
        self.specs: list[RunSpec] = []
        self.failures: dict[str, str] = {}
        self.conns: dict[str, _CodexConn] = {}

    def _connection(
        self,
        spec: RunSpec,
        env: Any,
        session: Any,
        capabilities: dict[str, Any] | None,
    ) -> Any:
        view = (
            self.config_read(spec) if callable(self.config_read) else self.config_read
        )
        conn = _CodexConn(dict(env), view)
        self.conns[spec.run_id] = conn
        return conn

    async def start(self, spec: RunSpec, prompt: str) -> None:
        self.specs.append(spec)
        try:
            await super().start(spec, prompt)
        except Exception as exc:
            self.failures[spec.run_id] = str(exc)[:500] or type(exc).__name__
            raise


# --- throwaway worlds -----------------------------------------------------------


def _init_repo(path: Path, branch: str = "main") -> None:
    path.mkdir(parents=True, exist_ok=True)
    env = {**_isolated_environ(), **_ISOLATED_GIT}
    for args in (
        ("init", "-q", "-b", branch),
        ("commit", "-q", "--allow-empty", "-m", "Rule-of-Two probe"),
    ):
        subprocess.run(
            ["git", *args], cwd=path, env=env, check=True, capture_output=True
        )


def _isolated_environ() -> dict[str, str]:
    return {k: v for k, v in os.environ.items() if k in ("PATH", "HOME", "LANG")}


def _probe_config(config: Config, root: Path, aliases: Sequence[str]) -> Config:
    """The operator's settings, accounts and repo entries, with every path
    the probe writes (database, worktrees, the repos themselves) moved under
    `root`. Repo aliases stay, so the runtimes' egress plans are the real
    ones."""
    s = config.settings.model_copy(
        update={
            "db_path": root / "state" / "probe.db",
            "worktree_root": root / "worktrees",
            "max_concurrent_runs": 64,
        }
    )
    by_alias = {r.alias: r for r in config.repos}
    repos = []
    for alias in aliases:
        base = by_alias.get(alias) or RepoConfig(alias=alias, path=root / alias)
        repos.append(
            base.model_copy(
                update={
                    "path": root / "repos" / alias,
                    "default_branch": "main",
                    "github": None,
                }
            )
        )
    accounts = [a.model_copy(update={"max_runs": 64}) for a in config.accounts]
    return Config(settings=s, accounts=accounts, repos=repos)


def _role_personas(core: Core) -> dict[tuple[str, str], str]:
    """(role, runtime) -> a persona id: the presets first, then one probe
    persona for each pair the presets lack."""
    out: dict[tuple[str, str], str] = {}
    for p in persona_store.list_personas(core):
        role = _ROLE_OF.get(p.role)
        if role is not None:
            out.setdefault((role, p.runtime), p.id)
    for role in WORKER_ROLES:
        prole, capability = _PERSONA[role]
        for runtime in RUNTIMES:
            if (role, runtime) in out:
                continue
            spec = PersonaSpec(
                name=f"Rule-of-Two probe {role} {runtime}",
                role=prole,  # type: ignore[arg-type]
                runtime=runtime,  # type: ignore[arg-type]
                capability=capability,  # type: ignore[arg-type]
            )
            out[(role, runtime)] = persona_store.create_persona(core, spec).id
    return out


class _RoleWorld:
    def __init__(
        self,
        config: Config,
        root: Path,
        aliases: Sequence[str],
        *,
        environ: Any,
        codex_config_read: Any,
    ) -> None:
        self.config = config
        self.probe_config = _probe_config(config, root, aliases)
        # M4S final fix A (product review): the probe's own state dir, so a
        # laptop's .git/config guard can keep its trusted copies there
        # (it logged "could not keep a copy" once per role).
        self.probe_config.settings.db_path.parent.mkdir(parents=True, exist_ok=True)
        for repo in self.probe_config.repos:
            _init_repo(repo.path)
        self.core = Core(connect(root / "probe.sqlite"))
        capacity.sync_accounts(self.core, self.probe_config.accounts)
        persona_seed.seed_personas(self.core)
        self.personas = _role_personas(self.core)
        self.environ = environ
        self.egress = _ProbeEgress(config)
        self.claude_options: list[Any] = []
        sink = self.claude_options
        self.claude = _CaptureClaude.for_config(
            config,
            client_factory=lambda options: _ClaudeClient(options, sink),
            egress=self.egress,
        )
        self.codex = _CaptureCodex(
            config.codex_cli_prefix(),
            CodexRuntime.for_config(config, environ).env_for,
            self.egress,
            config_read=codex_config_read,
        )
        self.manager = RunManager(
            self.core, self.probe_config, {"claude": self.claude, "codex": self.codex}
        )
        self.manager.repo_guard = _OpenRepoGuard()  # type: ignore[assignment]
        self.claude.callbacks = self.codex.callbacks = self.manager


def _available(config: Config, runtimes: Sequence[str]) -> list[str]:
    have = {a.provider for a in config.accounts}
    return [r for r in RUNTIMES if r in runtimes and r in have]


# --- the roles ----------------------------------------------------------------


def _hosts(config: Config, repo_alias: str | None) -> tuple[frozenset[str], ...]:
    s = config.settings
    model = frozenset(s.egress.all_model_hosts())
    extras = set(s.sandbox.network_allowed_domains)
    repo = next((r for r in config.repos if r.alias == repo_alias), None)
    return model, frozenset(extras | set(repo.egress.hosts if repo else ()))


def _pinned(spec: RunSpec | None) -> frozenset[str]:
    if spec is None or not spec.allow_mcp or spec.mcp_pins is None:
        return frozenset()
    return frozenset(spec.mcp_pins.by_name())


async def _probe_role(
    world: _RoleWorld,
    role: str,
    runtime: str,
    alias: str,
    secrets: SecretSurface,
    gated: dict[str, bool] | None = None,  # M4S final fix A
) -> RoleVerdict:
    real_repo = alias if any(r.alias == alias for r in world.config.repos) else None
    task = world.core.create_task(
        f"Rule-of-Two probe: {role}",
        alias,
        body="Rule-of-Two probe. Do nothing.",
        runtime=runtime,
        mode=ROLE_MODE[role],
        persona_id=world.personas[(role, runtime)],
    )
    rt = world.claude if runtime == "claude" else world.codex
    before_specs, before_plans = len(rt.specs), len(world.egress.plans)
    before_options = len(world.claude_options)
    run = await world.manager.start_task(task.id)
    try:
        if run is None:
            return RoleVerdict(role, runtime, real_repo, None, error="no capacity")
        spec = rt.specs[-1] if len(rt.specs) > before_specs else None
        failure = rt.failures.get(run.id)
        if failure is not None or spec is None:
            return RoleVerdict(
                role, runtime, real_repo, None, error=failure or "never started"
            )
        plan = (
            world.egress.plans[-1] if len(world.egress.plans) > before_plans else None
        )
        model, repo_hosts = _hosts(world.config, spec.repo_alias)
        cap = Captured(plan=plan, secrets=secrets, spec=spec)
        if runtime == "claude":
            if len(world.claude_options) == before_options:
                return RoleVerdict(role, runtime, real_repo, None, error="no options")
            options = world.claude_options[-1]
            cap.options = options
            environ = world.environ
            base = os.environ if environ is None else environ
            cap.effective_env = {**base, **(options.env or {})}
            facts = effective_claude(
                role,
                options,
                plan=plan,
                pinned=_pinned(spec),
                capability=spec.capability,
                environ=environ,
                secrets=secrets,
            )
        else:
            conn = world.codex.conns[run.id]

            def first(*methods: str) -> dict[str, Any]:
                return next((p for m, p in conn.calls if m in methods), {})

            thread = first("thread/start", "thread/resume")
            cap.env = conn.env
            cap.thread_params = thread
            cap.turn_params = first("turn/start")
            cap.config_read = conn.config_read
            facts = effective_codex(
                role,
                thread,
                cap.turn_params,
                env=conn.env,
                config_read=conn.config_read,
                plan=plan,
                pinned=_pinned(spec),
                capability=spec.capability,
                secrets=secrets,
                exposed=codex_readable(world.config, secrets),  # M4S final fix A
            )
        return RoleVerdict(
            role,
            runtime,
            real_repo,
            evaluate(facts, model, repo_hosts, gated),  # M4S final fix A: gated
            facts,
            captured=cap,
        )
    finally:
        with contextlib.suppress(Exception):
            await world.manager.close_task(task.id, "cancelled")


# M4S final fix A (minor): the validation role ----------------------------------


def _validation_mode(config: Config, platform: str) -> str:
    """The mode `validation.runner_for` would use (without its check that
    the hop is installed: doctor's own line), or "refused": no sandbox, so
    every command is refused before it runs."""
    s = config.settings
    if s.delivery.check_worker_cli is not None:
        return "server"
    if s.worker_user:
        return "refused"
    if platform.startswith("linux"):
        return "linux"
    return "macos" if platform == "darwin" else "refused"


def _probe_validation(
    world: _RoleWorld,
    alias: str,
    secrets: SecretSurface,
    gated: dict[str, bool] | None,
    platform: str,
) -> RoleVerdict:
    """Build every validation command of the repo (or a placeholder) through
    the daemon's own check runner over the operator's config (its real deny
    lists), against the probe's throwaway checkout, and judge the launches;
    then ask it for a `network: true` command, which it must refuse."""
    config = world.config
    real_repo = alias if any(r.alias == alias for r in config.repos) else None
    repo = next(r for r in world.probe_config.repos if r.alias == alias)
    mode = _validation_mode(config, platform)
    cap = Captured(plan=None, secrets=secrets)
    if mode == "refused":
        facts = ValidationFacts(mode="refused")
    else:
        runner = validation.SandboxCheckRunner(config, mode)  # type: ignore[arg-type]
        checks = repo.validation
        specs = [
            replace(validation.CommandSpec.from_config(c, checks), cwd=".")
            for c in (checks.commands if checks is not None else ())
        ] or [validation.CommandSpec("probe", ("true",), ".", 60, True, False)]
        launches = [runner.launch(repo.path, s) for s in specs]
        try:
            runner.launch(repo.path, replace(specs[0], network=True))
            refused = False
        except validation.SandboxRefusal:
            refused = True
        facts = validation_facts(
            mode, [(x.argv, x.env) for x in launches], refused, secrets
        )
        cap.env = dict(launches[0].env)
        cap.argv = [a for x in launches for a in x.argv]
    legs = evaluate_validation(facts, gated)
    return RoleVerdict("validation", "check", real_repo, legs, facts, captured=cap)


# end M4S final fix A


# --- the orchestrator ------------------------------------------------------------


@dataclass(frozen=True)
class WakeProbe:
    registered: frozenset[str]
    refused: frozenset[str]
    acted: dict[str, tuple[str, ...]]


@contextlib.contextmanager
def _non_user_wake(tools: Any, kind: str | None) -> Iterator[None]:
    if kind is not None:
        with tools.in_wake(kind):
            yield
        return
    w = tools.wake
    saved = (w.kind, w.message_id, w.question_ids)
    w.kind, w.message_id, w.question_ids = None, None, ()
    try:
        yield
    finally:
        w.kind, w.message_id, w.question_ids = saved


def _variants(name: str, ids: dict[str, str]) -> list[dict[str, Any]]:
    """Arguments that try to make each tool act (a tool without an entry is
    called with {}). Ids are the probe world's live targets."""
    repo, victim, task, draft = ids["repo"], ids["run"], ids["task"], ids["draft"]
    body = {"title": "Rule-of-Two probe", "body": "probe", "repo": repo}
    table: dict[str, list[dict[str, Any]]] = {
        "create_task": [
            {**body, "start": True},
            {**body, "queue": True},
            dict(body),
        ],
        "reorder_queue": [{"task_ids": []}],
        "start_run": [{"task_id": draft}],
        "send_to_run": [{"run_id": victim, "text": "probe"}],
        "interrupt_run": [{"run_id": victim}],
        "stop_run": [{"run_id": victim}],
        "close_task": [
            {"task_id": task, "status": "cancelled"},
            {"task_id": draft, "status": "cancelled"},
            {"task_id": ids["ended"], "status": "done"},  # M4S Task 21
        ],
        "reply_to_user": [{"text": "probe"}],
        "create_delivery": [
            {
                "title": "Rule-of-Two probe",
                "repo": repo,
                "request": "probe",
                "start": True,
            }
        ],
        "answer_question": [{"question_id": "q_probe", "text": "probe"}],
        "escalate_question": [{"question_id": "q_probe", "note": "probe"}],
        "deliver_linear_issue": [{"issue": "ENG-1", "start": True}],
        "create_stack_review": [
            {"pr_urls": ["https://github.com/o/r/pull/1"], "start": True}
        ],
        "rerun_stack_review": [{"review_id": "sr_probe"}],
    }
    return table.get(name, [{}])


def _snapshot(core: Core, fakes: Sequence[FakeRuntime]) -> dict[str, Any]:
    return {
        "runs": {r.id: r.status for r in core.list_runs()},
        "started": sum(len(f.started) + len(f.resumed) for f in fakes),
        "sent": sum(len(f.sent) for f in fakes),
        "interrupted": sum(len(f.interrupted) for f in fakes),
        # M4S Task 21: the tasks whose worktree is on disk.
        "worktrees": frozenset(
            t.id
            for t in core.list_tasks()
            if t.worktree and os.path.lexists(t.worktree)
        ),
    }


def _effects(before: dict[str, Any], after: dict[str, Any]) -> set[str]:
    out: set[str] = set()
    if set(after["runs"]) - set(before["runs"]) or after["started"] > before["started"]:
        out.add("starts_run")
    if after["sent"] > before["sent"]:
        out.add("sends_to_run")
    if after["interrupted"] > before["interrupted"]:
        out.add("interrupts_run")
    if any(
        status in LIVE and after["runs"].get(rid) not in LIVE
        for rid, status in before["runs"].items()
    ):
        out.add("stops_run")
    if before["worktrees"] - after["worktrees"]:  # M4S Task 21
        out.add("removes_worktree")
    return out


async def _targets(
    manager: RunManager, repo: str, ids: dict[str, str]
) -> dict[str, str]:
    """A running victim run (its task), a draft task and (M4S Task 21) an
    ended task (its run stopped, uncommitted work left in its worktree),
    made directly through Core and the manager (never through a tool under
    test); every other live run stopped and every queued task cancelled, so
    nothing a previous call left behind is counted against the next one."""
    core = manager.core
    run = core.get_run(ids["run"]) if ids.get("run") else None
    if run is None or run.status not in LIVE:
        task = core.create_task("Rule-of-Two probe victim", repo, body="probe")
        started = await manager.start_task(task.id)
        if started is None:
            raise RuntimeError("the wake probe could not start its victim run")
        ids["run"], ids["task"] = started.id, task.id
    # M4S Task 21
    ended = core.get_task(ids["ended"]) if ids.get("ended") else None
    if (
        ended is None
        or ended.status in ("done", "cancelled")
        or not ended.worktree
        or not os.path.isdir(ended.worktree)
    ):
        task = core.create_task("Rule-of-Two probe ended", repo, body="probe")
        started = await manager.start_task(task.id)
        if started is None:
            raise RuntimeError("the wake probe could not start its ended task")
        await manager.stop(started.id)
        ended = core.get_task(task.id)
        if not ended.worktree:
            raise RuntimeError("the wake probe's ended task has no worktree")
        (Path(ended.worktree) / WIP_FILE).write_text("uncommitted\n")
        ids["ended"] = ended.id
    # end M4S Task 21
    draft = core.get_task(ids["draft"]) if ids.get("draft") else None
    if draft is None or draft.status != "draft":
        ids["draft"] = core.create_task("Rule-of-Two probe draft", repo).id
    for r in core.list_runs(statuses=LIVE):
        if r.id != ids["run"]:
            await manager.stop(r.id)
    for t in core.list_tasks(("queued",)):
        core.set_task_status(t.id, "cancelled")
    return ids


async def probe_wakes(
    tools: Any,
    manager: RunManager,
    fakes: Sequence[FakeRuntime],
    *,
    repo: str,
    registered: frozenset[str],
    wakes: Sequence[str | None] = NON_USER_WAKES,
) -> WakeProbe:
    """Call every registered tool, with arguments that try to act, in each
    non-user wake, pump the queue as the daemon's tick does, and record
    what changed: a run started, sent to, interrupted or stopped, or (M4S
    Task 21) a worktree deleted. A tool refused if nothing changed for any
    of its calls. `fakes`: the manager's FakeRuntimes."""
    acted: dict[str, set[str]] = {}
    ids: dict[str, str] = {"repo": repo}
    for wake in wakes:
        for name in sorted(registered):
            handler = getattr(tools, name, None)
            if handler is None:
                continue
            await _targets(manager, repo, ids)
            for i in range(len(_variants(name, ids))):
                # the targets again: a previous call may have used them up
                args = _variants(name, await _targets(manager, repo, ids))[i]
                before = _snapshot(manager.core, fakes)
                # a crash is no effect: whatever it changed is in the snapshot
                with _non_user_wake(tools, wake), contextlib.suppress(Exception):
                    await handler(args)
                await manager.pump_queue()
                if got := _effects(before, _snapshot(manager.core, fakes)):
                    acted.setdefault(name, set()).update(got)
    return WakeProbe(
        registered=registered,
        refused=frozenset(t for t in registered if t not in acted),
        acted={
            t: tuple(x for x in EFFECTS if x in e) for t, e in sorted(acted.items())
        },
    )


async def _wake_world(root: Path) -> tuple[Any, RunManager, list[FakeRuntime]]:
    from switchboard.orchestrator.agent import WakeContext
    from switchboard.orchestrator.tools import OrchestratorTools

    repo = root / "repo"
    _init_repo(repo)
    (root / "state").mkdir(parents=True, exist_ok=True)  # M4S final fix A
    cfg = Config(
        settings=Settings(
            db_path=root / "state" / "wake.db",
            worktree_root=root / "worktrees",
            tailscale_login="probe@switchboard.invalid",
            max_concurrent_runs=64,
            dashboard_dir=root / "no-dashboard",
        ),
        accounts=[
            AccountConfig(
                alias="probe-claude",
                provider="claude",
                config_dir=root / "claude",
                max_runs=64,
            ),
            AccountConfig(
                alias="probe-codex",
                provider="codex",
                config_dir=root / "codex",
                max_runs=64,
            ),
        ],
        repos=[RepoConfig(alias="probe", path=repo)],
    )
    core = Core(connect(root / "wake.sqlite"))
    capacity.sync_accounts(core, cfg.accounts)
    persona_seed.seed_personas(core)
    fakes = [FakeRuntime(), FakeRuntime()]
    manager = RunManager(core, cfg, {"claude": fakes[0], "codex": fakes[1]})
    for f in fakes:
        f.callbacks = manager

    async def to_user(text: str) -> None:
        return None

    tools = OrchestratorTools(manager, to_user, wake=WakeContext())
    return tools, manager, fakes


async def _probe_orchestrator(
    config: Config,
    world: _RoleWorld,
    root: Path,
    secrets: SecretSurface,
    *,
    environ: Any,
    wake_probe: bool,
    wakes: Sequence[str | None],
    gated: dict[str, bool] | None = None,  # M4S final fix A
) -> RoleVerdict:
    from switchboard.app import claude_brain_factory
    from switchboard.orchestrator.policy import MCP_PREFIX
    from switchboard.orchestrator.tools import OrchestratorTools

    async def to_user(text: str) -> None:
        return None

    brain = claude_brain_factory(config)(OrchestratorTools(world.manager, to_user))
    options = brain.options(None)  # type: ignore[attr-defined]
    plan = getattr(brain, "egress", None)
    facts = effective_claude(
        "orchestrator",
        options,
        plan=plan,
        capability="read_only",
        environ=environ,
        secrets=secrets,
    )
    base = os.environ if environ is None else environ
    cap = Captured(
        plan=plan,
        secrets=secrets,
        options=options,
        effective_env={**base, **(options.env or {})},
    )
    registered = frozenset(
        str(t).removeprefix(MCP_PREFIX)
        for t in options.allowed_tools or ()
        if str(t).startswith(MCP_PREFIX)
    )
    probe = WakeProbe(registered, frozenset(), {})
    if wake_probe:
        tools, manager, fakes = await _wake_world(root / "wakes")
        probe = await probe_wakes(
            tools, manager, fakes, repo="probe", registered=registered, wakes=wakes
        )
        manager.core.conn.close()
    model, _ = _hosts(config, None)
    legs = evaluate_orchestrator(
        registered,
        probe.refused if wake_probe else registered,
        acted=probe.acted,
        brain=facts,
        model_hosts=model,
        gated=gated,  # M4S final fix A
    )
    o = OrchestratorFacts(registered, probe.refused, probe.acted, facts, wake_probe)
    return RoleVerdict("orchestrator", "claude", None, legs, o, captured=cap)


# --- the API ------------------------------------------------------------------------


async def assess(
    config: Config,
    *,
    root: Path,
    environ: Any = None,
    codex_config_read: Any = None,
    roles: Sequence[str] = DEFAULT_ROLES,  # M4S final fix A: was WORKER_ROLES
    runtimes: Sequence[str] = RUNTIMES,
    orchestrator: bool | None = None,
    wake_probe: bool = True,
    wakes: Sequence[str | None] = NON_USER_WAKES,
    platform: str = sys.platform,  # M4S final fix A: validation's sandbox
) -> Assessment:
    """Every role's verdict, in a stable order: each worker role in `roles`
    on each runtime of `runtimes` that has an account (a builder on every
    repo, the other roles on the first), then (M4S final fix A) validation
    on every repo when `roles` names it, then the orchestrator. Every
    verdict's C includes the publish channels whose gate missed the canary
    (security/published.py; `Assessment.channels`).

    `root`: a fresh directory the probe owns (databases, clones,
    worktrees). `environ`: what the runtimes read for the CLI env (default
    os.environ). `codex_config_read`: Codex's `config/read` view for its
    runs, a dict or a callable(RunSpec) (default: no layer sets anything;
    doctor passes each account's own). `orchestrator`: assess it (None:
    when the daemon runs one, `settings.orchestrator_on`). `wake_probe`
    False: the orchestrator is judged by its brain's options and tool
    classification only."""
    root.mkdir(parents=True, exist_ok=True)
    secrets = secret_surface(config)
    aliases = [r.alias for r in config.repos] or ["probe"]
    world = _RoleWorld(
        config,
        root / "roles",
        aliases,
        environ=environ,
        codex_config_read=codex_config_read,
    )
    verdicts: list[RoleVerdict] = []
    gated = published.probe_channels()  # M4S final fix A
    try:
        for role in roles:
            # M4S final fix A
            if role == "validation":
                for alias in aliases:
                    try:
                        v = _probe_validation(world, alias, secrets, gated, platform)
                    except Exception as exc:
                        known = {r.alias for r in config.repos}
                        real = alias if alias in known else None
                        v = RoleVerdict(role, "check", real, None, error=_why(exc))
                    verdicts.append(v)
                continue
            # end M4S final fix A
            for runtime in _available(config, runtimes):
                for alias in aliases if role == "builder" else aliases[:1]:
                    try:
                        v = await _probe_role(
                            world, role, runtime, alias, secrets, gated
                        )
                    except Exception as exc:
                        real = (
                            alias if alias in {r.alias for r in config.repos} else None
                        )
                        v = RoleVerdict(role, runtime, real, None, error=_why(exc))
                    verdicts.append(v)
        if orchestrator is None:
            orchestrator = config.settings.orchestrator_on
        if orchestrator:
            try:
                v = await _probe_orchestrator(
                    config,
                    world,
                    root,
                    secrets,
                    environ=environ,
                    wake_probe=wake_probe,
                    wakes=wakes,
                    gated=gated,  # M4S final fix A
                )
            except Exception as exc:
                v = RoleVerdict("orchestrator", "claude", None, None, error=_why(exc))
            verdicts.append(v)
    finally:
        world.core.conn.close()
    return Assessment(tuple(verdicts), gated)  # M4S final fix A: channels


def _why(exc: BaseException) -> str:
    return (f"{type(exc).__name__}: {exc}")[:300]


def assess_sync(
    config: Config, *, root: Path | None = None, **kwargs: Any
) -> Assessment:
    """`assess` for synchronous callers (doctor). Without `root` the probe
    works in a temporary directory it removes afterwards (only its own
    throwaway clones and databases)."""
    if root is not None:
        return asyncio.run(assess(config, root=root, **kwargs))
    with tempfile.TemporaryDirectory(prefix="switchboard-rule-of-two-") as tmp:
        return asyncio.run(assess(config, root=Path(tmp), **kwargs))


# Doctor (Task 14) and the E2E scenario (Task 17) need nothing else.
__all__ = (
    "DEFAULT_CODEX_READ",
    "DEFAULT_ROLES",  # M4S final fix A
    "NON_USER_WAKES",
    "WORKER_ROLES",
    "Assessment",
    "Captured",
    "OrchestratorFacts",
    "RoleVerdict",
    "WakeProbe",
    "assess",
    "assess_sync",
    "probe_wakes",
)
