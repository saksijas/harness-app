"""The shared `world` fixture for M4 delivery tests (Task 11b; Tasks 12,
13a, 13b, 14, 15, 16 and the E2E harness of Task 18 build on it).

Use it in a test module with

    from tests import workflow_fixtures

    world = workflow_fixtures.world

(a plain assignment: an imported fixture name trips ruff's F811 at every
test that takes `world` as an argument).

A `World` is a real Core + RunManager + DeliveryEngine (with the real
`AgentSteps` of Task 11b) over a real git repository, with fakes only at
the external boundaries:

- `FakeRuntime` for `claude` and `codex` (`world.claude`, `world.codex`);
  accounts `claude-a`, `claude-b` (Claude) and `codex-a` (Codex);
- the seeded personas (Planner/claude, Builder/claude, Reviewer/codex):
  `world.personas == {"plan": id, "build": id, "review": id}`;
  `world.persona(name, role=, runtime=, capability=, preferred_accounts=)`
  creates another one and returns its id;
- the repo `app` (`world.repo`, a RepoConfig with `github="octo/app"`) is a
  clone of the bare "GitHub" remote `world.bare`, reached through `insteadOf`
  in Switchboard's own `<state>/git/remote.gitconfig`; `world.src` is an
  upstream working copy (`world.push_upstream(path, text, msg)` lands a
  commit on the remote's `main`); HOME is a temp dir;
- the fake `gh` of Task 6 (`world.github`, a GitHubAuth; state in
  `world.gh_dir/fake_state.json` with `login: sb-bot`; `world.gh_state()`,
  `world.set_gh(**over)`);
- an injected clock (`world.clock.now`, `world.clock.tick(seconds)`) used by
  Core, and an injected monotonic (`world.monotonic`) used by the engine;
- a Telegram stand-in: a RunManager listener recording `(kind, data)` in
  `world.notified` (`world.kinds()` lists the kinds), registered BEFORE the
  engine's listener, as `app.py` does (Task 11b review M9); `world.notices`
  records the message ids the engine posted through `notify_operator`;
- busy-workspace re-kicks never fire on their own: `engine.busy_retry_seconds`
  is a day (Task 11b review M9). `await world.fire_busy_timers()` fires
  every pending one now and settles (a test that meets WorkspaceBusy frees
  the holder, then calls it).

Driving a delivery:

- `world.deliver(title=, body=, personas=)` -> `Delivery(task_id, wf_id,
  first_step_id)`: a `deliver` task, its workflow, admitted at the remote's
  `main` (fetched into Core's target ref first);
- `await world.advance(wf_id)`: `engine.advance` + `settle()` (every kicked
  background task finished);
- `world.view(wf_id)`, `world.open_step(wf_id)`, `world.question(wf_id)`,
  `world.step(step_id)`, `world.run_of(step_id)`;
- `await world.answer(question_id, {...})`: through `manager.answer`, then
  `settle()`;
- `world.agent`: the scripted agent. It only acts when the test says so:
  `workspace(step_id)`, `write(step_id, name, content)`,
  `write_plan(step_id, ...)`, `write_build(step_id, ...)`,
  `write_verdict(step_id, body)`, `commit(step_id, path, text, msg)`,
  `await finish(step_id, summary)` (the run's turn ends: `turn_finished`,
  which notifies `run_idle`; the engine listener kicks `advance`; then
  `settle()`), `prompt(step_id)` (the text the run was started, resumed or
  sent with last);
- `world.fake_core_steps()` installs stand-ins for the Core steps that are
  not built yet (freeze: a candidate row measured with plain git; validate:
  a passed validation row and the review step's input), written with raw
  SQL; Tasks 14 and 15 replace them with the real runners.

Later tasks append helpers at the END of this file only, each in its own
fenced block (`# M4 Task <n>` ... `# end M4 Task <n>`), as module functions
or by assigning methods to `World` (an end-of-file merge conflict is
resolved by keeping both blocks).
"""

import asyncio
import contextlib
import hashlib
import json
import subprocess
from collections.abc import AsyncIterator, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from switchboard.config import AccountConfig, Config, RepoConfig, Settings
from switchboard.core import capacity, persona_seed, persona_store
from switchboard.core.github import GitHubAuth
from switchboard.core.models import Run
from switchboard.core.personas import PersonaSpec
from switchboard.core.runs import RunManager
from switchboard.core.service import Core
from switchboard.core.store import connect, new_id
from switchboard.runtimes.fake import FakeRuntime
from switchboard.workflow import gitops, outputs, records, transitions
from switchboard.workflow.engine import DeliveryEngine
from switchboard.workflow.records import Step, WorkflowView
from tests.fakes import install_fake_gh
from tests.test_worktrees import _ENV, git, make_repo

FAKE_GH = Path(__file__).parent / "fakes" / "fake_gh.py"
GIT_ID = ["-c", "user.email=t@t", "-c", "user.name=t"]
DIGEST = "sha256:" + "e" * 64


class Clock:
    """The injected wall clock (Core) and monotonic clock (the engine)."""

    def __init__(self) -> None:
        self.now = datetime(2026, 10, 5, 9, 0, tzinfo=UTC)
        self.mono = 1000.0

    def __call__(self) -> datetime:
        return self.now

    def monotonic(self) -> float:
        return self.mono

    def tick(self, seconds: float) -> None:
        self.now += timedelta(seconds=seconds)
        self.mono += seconds


@dataclass(frozen=True)
class Delivery:
    task_id: str
    wf_id: str
    first_step_id: str


def _git_in(cwd: Path, *args: str) -> str:
    return git(*args, cwd=cwd)


def commit_file(cwd: Path, name: str, text: str, msg: str) -> str:
    (cwd / name).parent.mkdir(parents=True, exist_ok=True)
    (cwd / name).write_text(text)
    _git_in(cwd, "add", "-A")
    _git_in(cwd, *GIT_ID, "commit", "-q", "-m", msg)
    return _git_in(cwd, "rev-parse", "HEAD")


class Agent:
    """The scripted agent: writes outputs and ends turns when told to."""

    def __init__(self, world: "World") -> None:
        self.w = world

    def workspace(self, step_id: str) -> Path:
        step = records.get_step(self.w.core, step_id)
        assert step.workspace_id, f"step {step_id} has no workspace yet"
        return Path(records.get_workspace(self.w.core, step.workspace_id).path)

    def out_dir(self, step_id: str) -> Path:
        return self.workspace(step_id) / outputs.out_dir_rel(step_id)

    def write(self, step_id: str, name: str, content: str | bytes | dict) -> Path:
        path = self.out_dir(step_id) / name
        path.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(content, dict):
            content = json.dumps(content)
        if isinstance(content, str):
            content = content.encode()
        path.write_bytes(content)
        return path

    def write_plan(
        self,
        step_id: str,
        *,
        summary: str = "Add a health endpoint.",
        criteria: tuple[str, ...] = ("GET /health answers 200",),
        risks: tuple[str, ...] = (),
        md: str = "# Plan\n\n1. Add the route.\n2. Test it.\n",
    ) -> None:
        self.write(
            step_id,
            "plan.json",
            {
                "schema": "switchboard.plan/1",
                "step_id": step_id,
                "plan_file": "plan.md",
                "summary_plain": summary,
                "acceptance_criteria": list(criteria),
                "risks": list(risks),
                "open_decisions": [],
            },
        )
        self.write(step_id, "plan.md", md)

    def write_build(
        self,
        step_id: str,
        *,
        summary: str = "Added the endpoint and its test.",
        addressed: list[dict] | None = None,
        blockers: list[str] | None = None,
        head: str | None = None,
    ) -> None:
        self.write(
            step_id,
            "build.json",
            {
                "schema": "switchboard.build/1",
                "step_id": step_id,
                "summary_plain": summary,
                "claimed_head_sha": head,
                "tests_run": [],
                "addressed": addressed or [],
                "blockers": blockers or [],
            },
        )

    def write_verdict(self, step_id: str, body: dict) -> None:
        self.write(step_id, "verdict.json", body)

    def commit(self, step_id: str, name: str, text: str, msg: str) -> str:
        return commit_file(self.workspace(step_id), name, text, msg)

    async def finish(self, step_id: str, summary: str = "done") -> Run:
        """The step's run ends its turn (`turn_finished` -> `run_idle`)."""
        run = self.w.run_of(step_id)
        assert run is not None, f"step {step_id} has no run"
        await self.w.manager.turn_finished(run.id, summary)
        await self.w.settle()
        return self.w.core.get_run(run.id)

    def runtime(self, run: Run) -> FakeRuntime:
        return self.w.runtimes[run.runtime]

    def prompt(self, step_id: str) -> str:
        """The last text the step's run got (start, resume or send)."""
        run = self.w.run_of(step_id)
        assert run is not None
        rt = self.runtime(run)
        texts = [(p, "start") for s, p in rt.started if s.run_id == run.id]
        texts += [(p, "resume") for s, p in rt.resumed if s.run_id == run.id]
        texts += [(t, "send") for rid, t, _ in rt.sent if rid == run.id]
        assert texts, f"run {run.id} got no prompt"
        return texts[-1][0]


class FakeFreeze:
    """Stand-in freeze (until Task 14): a candidate row for the build
    worktree's HEAD, measured with plain git, then the validate step."""

    def __init__(self, world: "World") -> None:
        self.w = world
        self.calls: list[str] = []

    async def run(self, view: WorkflowView, step: Step) -> None:
        self.calls.append(step.id)
        core = self.w.core
        build = next(
            w
            for w in reversed(records.live_workspaces(core, view.task.id))
            if w.kind == "build"
        )
        head = await asyncio.to_thread(_git_in, Path(build.path), "rev-parse", "HEAD")
        tree = await asyncio.to_thread(
            _git_in, Path(build.path), "rev-parse", "HEAD^{tree}"
        )
        cand = self.w.insert_candidate(view, step, head_sha=head, tree_sha=tree)
        transitions.close_and_next(
            core, step.id, "succeeded", "validate", input={"candidate_id": cand}
        )


class FakeValidate:
    """Stand-in validate (until Task 14): a passed validation, then the
    review step with the binding (and `rereview_of` when the candidate
    answers an earlier verdict, if a test sets `self.rereview_of`)."""

    def __init__(self, world: "World") -> None:
        self.w = world
        self.calls: list[str] = []
        self.rereview_of: str | None = None

    async def run(self, view: WorkflowView, step: Step) -> None:
        self.calls.append(step.id)
        core = self.w.core
        cand = records.get_candidate(core, step.input["candidate_id"])
        vid = self.w.insert_validation(cand.id)
        inp: dict[str, Any] = {
            "candidate_id": cand.id,
            "validation_id": vid,
            "binding": {
                "repository": view.task.repo,
                "branch": cand.branch,
                "reviewed_sha": cand.head_sha,
                "base_sha": cand.base_sha,
                "evidence_digest": DIGEST,
            },
        }
        if self.rereview_of:
            inp["rereview_of"] = self.rereview_of
        transitions.close_and_next(core, step.id, "succeeded", "review", input=inp)


class World:
    def __init__(
        self,
        tmp: Path,
        config: Config,
        clock: Clock,
        *,
        github: GitHubAuth,
        gh_dir: Path,
        src: Path,
        bare: Path,
    ) -> None:
        self.tmp, self.config, self.clock = tmp, config, clock
        self.github, self.gh_dir, self.src, self.bare = github, gh_dir, src, bare
        self.repo = config.repos[0]
        self.core = Core(connect(config.settings.db_path), clock=clock)
        capacity.sync_accounts(self.core, config.accounts)
        persona_seed.seed_personas(self.core)
        self.claude, self.codex = FakeRuntime(), FakeRuntime()
        self.runtimes = {"claude": self.claude, "codex": self.codex}
        self.manager = RunManager(self.core, config, self.runtimes)
        self.claude.callbacks = self.codex.callbacks = self.manager
        self.notices: list[str] = []
        self.monotonic = clock.monotonic
        self.engine = DeliveryEngine(
            self.core,
            self.manager,
            config,
            github=self.github,
            check_runner=None,
            monotonic=clock.monotonic,
            notify_operator=self.notices.append,
        )
        # Task 11b review M9: no busy re-kick fires on a real timer in a
        # test; `fire_busy_timers()` fires them on demand.
        self.engine.busy_retry_seconds = 86_400.0
        self.manager.workflow_guard = self.engine
        self.notified: list[tuple[str, dict]] = []

        async def telegram(kind: str, data: dict) -> None:
            self.notified.append((kind, data))

        # Task 11b review M9: Telegram first, then the engine (as app.py).
        self.manager.listeners.append(telegram)
        self.manager.listeners.append(self.engine.listener)
        by_name = {p.name: p.id for p in persona_store.list_personas(self.core)}
        self.personas = {
            "plan": by_name["Planner"],
            "build": by_name["Builder"],
            "review": by_name["Reviewer"],
        }
        self.agent = Agent(self)

    # --- reading --------------------------------------------------------

    def kinds(self) -> list[str]:
        return [k for k, _ in self.notified]

    def view(self, wf_id: str) -> WorkflowView:
        return records.load_view(self.core, wf_id)

    def open_step(self, wf_id: str) -> Step | None:
        return records.open_step(self.core, wf_id)

    def step(self, step_id: str) -> Step:
        return records.get_step(self.core, step_id)

    def steps(self, wf_id: str) -> list[Step]:
        return records.steps_of(self.core, wf_id)

    def question(self, wf_id: str):
        return records.pending_question(self.core, wf_id)

    def run_of(self, step_id: str) -> Run | None:
        return records.run_for_step(self.core, step_id)

    def gh_state(self) -> dict:
        return json.loads((self.gh_dir / "fake_state.json").read_text())

    def set_gh(self, **over: Any) -> None:
        state = self.gh_state()
        state.update(over)
        (self.gh_dir / "fake_state.json").write_text(json.dumps(state))

    # --- acting ---------------------------------------------------------

    def persona(
        self,
        name: str,
        *,
        role: str,
        runtime: str,
        capability: str,
        preferred_accounts: tuple[str, ...] = (),
    ) -> str:
        spec = PersonaSpec(
            name=name,
            role=role,  # type: ignore[arg-type]
            runtime=runtime,  # type: ignore[arg-type]
            capability=capability,  # type: ignore[arg-type]
            preferred_accounts=list(preferred_accounts),
        )
        return persona_store.create_persona(self.core, spec).id

    def remote_main(self) -> str:
        return subprocess.run(
            ["git", "rev-parse", "main"],
            cwd=self.bare,
            capture_output=True,
            text=True,
            check=True,
            env=_ENV,
        ).stdout.strip()

    def push_upstream(self, name: str, text: str, msg: str) -> str:
        sha = commit_file(self.src, name, text, msg)
        subprocess.run(
            ["git", "push", "-q", str(self.bare), "HEAD:main"],
            cwd=self.src,
            check=True,
            capture_output=True,
            env=_ENV,
        )
        return sha

    def deliver(
        self,
        *,
        title: str = "Add a health endpoint",
        body: str = "**You** (telegram): please add GET /health",
        personas: dict[str, str] | None = None,
        cycle_cap: int = 5,
    ) -> Delivery:
        """A `deliver` task and its workflow, admitted at the remote's main
        (fetched into Core's target ref, as Task 12's start does)."""
        auth = gitops.remote_auth(self.github, self.config.settings.db_path.parent)
        start = gitops.fetch_target(auth, self.repo, "octo/app", "main").target_sha
        task = self.core.create_task(
            title, "app", body=body, mode="code", workflow="deliver"
        )
        wf = transitions.create_workflow(
            self.core,
            task_id=task.id,
            personas=personas or dict(self.personas),
            cycle_cap=cycle_cap,
            branch=f"sb/{task.id}",
            base_ref="main",
            repo_slug="octo/app",
        )
        first = transitions.admit(
            self.core, wf, by="operator", via="api", start_sha=start, message_id=None
        )
        return Delivery(task.id, wf, first)

    async def settle(self) -> None:
        await self.engine.settle()

    async def advance(self, wf_id: str) -> None:
        await self.engine.advance(wf_id)
        await self.settle()

    async def fire_busy_timers(self) -> None:
        """Fire every pending busy-workspace re-kick now, then settle."""
        timers = self.engine._busy_timers
        for wf_id, timer in list(timers.items()):
            timer.cancel()
            timers.pop(wf_id, None)
            self.engine.kick(wf_id)
        await self.settle()

    async def answer(self, question_id: str, body: dict, *, by: str = "user") -> Any:
        q = await self.manager.answer(question_id, body, via="api", by=by)
        await self.settle()
        return q

    def fake_core_steps(self) -> SimpleNamespace:
        freeze, validate = FakeFreeze(self), FakeValidate(self)
        self.engine.runners["freeze"] = freeze
        self.engine.runners["validate"] = validate
        return SimpleNamespace(freeze=freeze, validate=validate)

    # --- raw rows (until Task 14's writers exist) ---------------------------

    def insert_candidate(
        self, view: WorkflowView, step: Step, *, head_sha: str, tree_sha: str
    ) -> str:
        core, wf = self.core, view.workflow
        seq = len(records.candidates_of(core, wf.id)) + 1
        cid = new_id("cd")
        now = core.now()
        with core.tx():
            core.conn.execute(
                "INSERT INTO candidates (id, workflow_id, step_id, seq, branch,"
                " head_sha, tree_sha, base_sha, target_ref, target_sha,"
                " changed_json, files_changed, insertions, deletions, status,"
                " created_at, updated_at) VALUES"
                " (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '[]', 1, 1, 0, 'frozen', ?, ?)",
                (
                    cid,
                    wf.id,
                    step.id,
                    seq,
                    wf.branch,
                    head_sha,
                    tree_sha,
                    wf.start_sha,
                    "refs/switchboard/target/main",
                    wf.start_sha,
                    now,
                    now,
                ),
            )
        return cid

    def insert_validation(self, candidate_id: str) -> str:
        core = self.core
        vid = "va_" + hashlib.sha256(candidate_id.encode()).hexdigest()[:12]
        attempt = len(records.validations_of(core, candidate_id)) + 1
        if attempt > 1:
            vid = new_id("va")
        with core.tx():
            core.conn.execute(
                "INSERT INTO validations (id, candidate_id, attempt, status,"
                " config_digest, evidence_digest, started_at, finished_at)"
                " VALUES (?, ?, ?, 'passed', ?, ?, ?, ?)",
                (
                    vid,
                    candidate_id,
                    attempt,
                    "sha256:" + "c" * 64,
                    DIGEST,
                    core.now(),
                    core.now(),
                ),
            )
        return vid


def _run(*args: str, cwd: Path | None = None) -> None:
    subprocess.run(list(args), cwd=cwd, check=True, capture_output=True, env=_ENV)


@pytest.fixture
async def world(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[World]:
    home = tmp_path / "home"
    home.mkdir()
    (home / ".gitconfig").write_text("")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("GIT_CONFIG_GLOBAL", raising=False)
    # The "GitHub" remote: a bare repo under remotes/octo/app.git.
    src = tmp_path / "src"
    make_repo(src)
    commit_file(src, "README.md", "app\n", "readme")
    remotes = tmp_path / "remotes"
    bare = remotes / "octo" / "app.git"
    bare.parent.mkdir(parents=True)
    _run("git", "clone", "-q", "--bare", str(src), str(bare))
    clone = tmp_path / "repo"
    _run("git", "clone", "-q", str(bare), str(clone))
    # The fake gh (Task 6).
    gh_dir = tmp_path / "ghdir"
    gh_dir.mkdir()
    exe = tmp_path / "gh"
    install_fake_gh(exe)
    state = {
        "login": "sb-bot",
        "prs": [],
        "next": 1,
        "fail": {},
        "calls": [],
        "branch_heads": {},
        "FAKE_GH_REMOTES": str(remotes),
    }
    (gh_dir / "fake_state.json").write_text(json.dumps(state))
    state_dir = tmp_path / "state"
    config = Config(
        settings=Settings(
            db_path=state_dir / "sb.db",
            worktree_root=tmp_path / "worktrees",
            tailscale_login="me@example.com",
            max_concurrent_runs=4,
            dashboard_dir=tmp_path / "no-dashboard",
            full_access=False,  # fullaccess: these deliveries pin the floor
            account_fallback=False,  # fullaccess accounts: the strict waits
        ),
        accounts=[
            AccountConfig(
                alias="claude-a", provider="claude", config_dir=tmp_path / "ca"
            ),
            AccountConfig(
                alias="claude-b", provider="claude", config_dir=tmp_path / "cb"
            ),
            AccountConfig(
                alias="codex-a", provider="codex", config_dir=tmp_path / "xa"
            ),
        ],
        repos=[RepoConfig(alias="app", path=clone, github="octo/app")],
    )
    # Switchboard's own remote gitconfig carries the E2E "GitHub" insteadOf.
    remote_cfg = gitops.remote_gitconfig(state_dir)
    with open(remote_cfg, "a") as cfg:
        cfg.write(f'[url "file://{remotes}/"]\n\tinsteadOf = https://github.com/\n')
    w = World(
        tmp_path,
        config,
        Clock(),
        github=GitHubAuth(str(exe), gh_dir),
        gh_dir=gh_dir,
        src=src,
        bare=bare,
    )
    try:
        yield w
    finally:
        await w.engine.stop()


# M4 Task 12
# Intake and admission helpers. `world.admittable()` gives the repo an empty
# `validation:` block (admission refuses a repo without one); `break_(what)`
# / `fix(what)` make one admission precondition fail and pass again:
#   no_validation     the repo has no `validation:` block
#   foreign_origin    .git/config's origin points at github.com/evil/app
#   no_github         no `github:` and an origin that is not a GitHub URL
#   no_codex_account  no Codex account in the config (the default Reviewer)
#   gh_logged_out     the fake gh fails `gh api user`
#   remote_gone       the bare "GitHub" remote is moved away (fetch fails)


def _t12_set_repo(self: World, **update: Any) -> RepoConfig:
    new = self.repo.model_copy(update=update)
    idx = next(n for n, r in enumerate(self.config.repos) if r.alias == new.alias)
    self.config.repos[idx] = new
    self.repo = new
    return new


def _t12_admittable(self: World) -> World:
    from switchboard.config import ValidationConfig

    _t12_set_repo(self, validation=ValidationConfig())
    return self


def _t12_origin(self: World, url: str) -> None:
    _run("git", "remote", "set-url", "origin", url, cwd=self.repo.path)


def _t12_break(self: World, what: str) -> None:
    saved: dict[str, Any] = self.__dict__.setdefault("_t12_saved", {})
    if what == "no_validation":
        _t12_set_repo(self, validation=None)
    elif what == "foreign_origin":
        _t12_origin(self, "https://github.com/evil/app.git")
    elif what == "no_github":
        _t12_set_repo(self, github=None)
    elif what == "no_codex_account":
        saved[what] = list(self.config.accounts)
        _t12_drop_account(self, "codex-a")
    elif what == "gh_logged_out":
        self.set_gh(fail={"user": "error"})
    elif what == "remote_gone":
        self.bare.rename(self.bare.with_name("app.gone"))
    else:
        raise ValueError(f"unknown breakage {what!r}")


def _t12_fix(self: World, what: str) -> None:
    saved: dict[str, Any] = self.__dict__.setdefault("_t12_saved", {})
    if what == "no_validation":
        _t12_admittable(self)
    elif what == "foreign_origin":
        _t12_origin(self, str(self.bare))
    elif what == "no_github":
        _t12_set_repo(self, github="octo/app")
    elif what == "no_codex_account":
        self.config.accounts[:] = saved.pop(what)
    elif what == "gh_logged_out":
        self.set_gh(fail={})
    elif what == "remote_gone":
        self.bare.with_name("app.gone").rename(self.bare)
    else:
        raise ValueError(f"unknown breakage {what!r}")


def _t12_drop_account(self: World, alias: str) -> None:
    """Remove a configured account in place (the manager and the engine hold
    the same Config)."""
    self.config.accounts[:] = [a for a in self.config.accounts if a.alias != alias]


World.set_repo = _t12_set_repo  # type: ignore[attr-defined]
World.admittable = _t12_admittable  # type: ignore[attr-defined]
World.break_ = _t12_break  # type: ignore[attr-defined]
World.fix = _t12_fix  # type: ignore[attr-defined]
World.drop_account = _t12_drop_account  # type: ignore[attr-defined]
World.remote_head = World.remote_main  # type: ignore[attr-defined]
# end M4 Task 12


# M4 Task 13a: routine questions. `routine_world(world)` installs the
# RoutineRouter (with `world.orchestrator_up`, default True) the daemon
# wires in app.build; the World methods below start step runs and drive
# the Telegram channel's restart path.
def routine_world(w: World) -> Any:
    from switchboard.workflow.routine import RoutineRouter

    w.orchestrator_up = True  # type: ignore[attr-defined]
    router = RoutineRouter(w.manager, lambda: w.orchestrator_up)  # type: ignore[attr-defined]
    w.manager.listeners.append(router.listener)
    w.routine_router = router  # type: ignore[attr-defined]
    return router


async def _routine_settle(self: World) -> None:
    """Every escalation the RoutineRouter scheduled has finished."""
    await asyncio.sleep(0)
    await self.routine_router.settle()  # type: ignore[attr-defined]


async def _start_step_run(
    self: World, runtime: str = "claude", *, step: str = "plan"
) -> Run:
    """A fresh step run: a plan step (Planner on `runtime`) or, with
    step="build", a build step. 031 Task 14: Deliver went with B, so the
    step is the test kind's (`_t14_step_run`), with the same personas."""
    personas = {}
    if runtime == "codex":
        personas["plan"] = self.persona(
            f"Codex planner {new_id('p')}",
            role="plan",
            runtime="codex",
            capability="read_only",
        )
    return await _t14_step_run(self, personas, step)


async def _spec_for_step_run(self: World, runtime: str) -> Any:
    run = await self.start_step_run(runtime)  # type: ignore[attr-defined]
    started = self.runtimes[runtime].started
    return next(s for s, _ in started if s.run_id == run.id)


async def _raise_routine_question(self: World, *, escalated: bool) -> Any:
    from switchboard.workflow import routine

    run = await self.start_step_run()  # type: ignore[attr-defined]
    asks = self.__dict__.setdefault("routine_asks", [])
    asks.append(self.claude.ask(run.id, "routine", {"question": "where?"}))
    await asyncio.sleep(0)
    q = self.core.pending_question_for(run.id)
    assert q is not None and q.kind == "routine"
    if escalated:
        q = await routine.escalate_routine(self.manager, q.id, "", by="orchestrator")
    return q


def telegram_channel(w: World) -> tuple[Any, Any]:
    """A real TelegramChannel over the fake Bot API (tests/telegram_fakes)."""
    from switchboard.channels.telegram import TelegramChannel
    from tests.telegram_fakes import BASE, CHAT, FakeApi

    api = FakeApi()

    async def no_sleep(_: float) -> None:
        return None

    channel = TelegramChannel(
        w.manager, api, chat_id=CHAT, base_url=BASE, sleep=no_sleep,
        monotonic=lambda: 0.0,
    )  # fmt: skip
    return channel, api


def _resend_after_restart(self: World) -> list[str]:
    """A fresh channel (empty outbox, as after a restart) runs
    `resend_undelivered`; the question ids it queued, in order."""
    channel, _ = telegram_channel(self)
    channel.resend_undelivered()
    queued: list[str] = []
    while not channel._outbox.empty():
        item = channel._outbox.get_nowait()
        if item.message_id is not None:
            qid = self.core.get_message(item.message_id).question_id
            if qid is not None:
                queued.append(qid)
    return queued


World.routine_settle = _routine_settle  # type: ignore[attr-defined]
World.start_step_run = _start_step_run  # type: ignore[attr-defined]
World.spec_for_step_run = _spec_for_step_run  # type: ignore[attr-defined]
World.raise_routine_question = _raise_routine_question  # type: ignore[attr-defined]
World.resend_after_restart = _resend_after_restart  # type: ignore[attr-defined]
# end M4 Task 13a


# M4 Task 13b: Codex step runs on the REAL CodexRuntime over the scripted
# app-server (tests/fakes/fake_codex_app_server.py). Server requests in a
# script's turn carry a `name` (the fake logs the client's reply under it):
# `world.wait_reply(fake, name)` waits for that reply,
# `world.method_not_found(fake, name)` says whether it was METHOD_NOT_FOUND.
# Call `await world.close_codex()` before the test ends.
async def _t13b_wait_until(cond: Any, what: str, timeout: float = 10.0) -> Any:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while loop.time() < deadline:
        if value := cond():
            return value
        await asyncio.sleep(0.02)
    raise AssertionError(f"timed out waiting for {what}")


async def _start_codex_step_run(self: World, fake: Any, *, step: str = "plan") -> Run:
    """A fresh delivery's step run on a real CodexRuntime over `fake`
    (`step="plan"`: a Codex Planner; `step="build"`: a Codex Builder after
    the plan step on the default Claude Planner was approved)."""
    from switchboard.runtimes.codex import CodexRuntime

    runtime = CodexRuntime(fake.command, lambda _config_dir: dict(fake.env))
    runtime.callbacks = self.manager
    self.__dict__.setdefault("_t13b_runtimes", []).append(runtime)
    self.runtimes["codex"] = runtime  # type: ignore[assignment]  # the manager's dict
    personas = {}
    if step == "plan":
        personas["plan"] = self.persona(
            f"Codex planner {new_id('p')}",
            role="plan",
            runtime="codex",
            capability="read_only",
        )
    else:
        personas["build"] = self.persona(
            f"Codex builder {new_id('p')}",
            role="build",
            runtime="codex",
            capability="build",
        )

    # 031 Task 14: the test kind's step (Deliver went with B); a turn's end
    # reads nothing (the run stays, as an unread Deliver step's did)
    async def keep_open(view: WorkflowView, step_: Step) -> None:
        return None

    _t14_run_kind(self).on_read = keep_open
    run = await _t14_step_run(self, personas, step)
    await _t13b_wait_until(lambda: fake.received("turn/start"), "the first turn")
    return run


async def _close_codex(self: World) -> None:
    for runtime in self.__dict__.get("_t13b_runtimes", []):
        for run_id in list(runtime._sessions):
            await runtime.close(run_id)


def _t13b_reply(fake: Any, name: str) -> dict | None:
    for record in fake.records():
        if record.get("reply") == name:
            return record["message"]
    return None


async def _wait_reply(fake: Any, name: str) -> dict:
    """The client's reply to the scripted server request `name`."""
    return await _t13b_wait_until(lambda: _t13b_reply(fake, name), f"a reply to {name}")


async def _method_not_found(fake: Any, name: str) -> bool:
    reply = await _wait_reply(fake, name)
    return (reply.get("error") or {}).get("code") == -32601


async def _wait_question(self: World, run_id: str, kind: str) -> Any:
    def pending() -> Any:
        q = self.core.pending_question_for(run_id)
        return q if q is not None and q.kind == kind else None

    return await _t13b_wait_until(pending, f"a {kind} question on {run_id}")


def _run_messages(self: World, run_id: str) -> str:
    """Every run note and agent message of the run, one per line."""
    return "\n".join(
        str(e.get("text", ""))
        for e in self.core.events_for("run", run_id)
        if e["kind"] == "run.message"
    )


def _routine_tool_events(self: World, run_id: str) -> list[dict]:
    return [
        e
        for e in self.core.events_for("run", run_id)
        if e["kind"] == "run.runtime.routine_tool"
    ]


World.start_codex_step_run = _start_codex_step_run  # type: ignore[attr-defined]
World.close_codex = _close_codex  # type: ignore[attr-defined]
World.wait_question = _wait_question  # type: ignore[attr-defined]
World.run_messages = _run_messages  # type: ignore[attr-defined]
World.routine_tool_events = _routine_tool_events  # type: ignore[attr-defined]
World.wait_reply = staticmethod(_wait_reply)  # type: ignore[attr-defined]
World.method_not_found = staticmethod(_method_not_found)  # type: ignore[attr-defined]
World.wait_until = staticmethod(_t13b_wait_until)  # type: ignore[attr-defined]
# end M4 Task 13b


# M4 Task 15
# Publication rows by raw SQL (plan review I14: not Task 14's writers).
# `world.publishable(...)` brings a delivery to an open publish step: a real
# build worktree on sb/<task> with the given files committed, a candidate at
# that commit, a passed validation with one required receipt and its digest,
# an accepted verdict bound to them, and (not_approved=True) the answered cap
# question the publish_draft input names. Pass `delivery=` to add another
# candidate to the same delivery (the earlier ones are superseded) and
# `from_sha=` to commit on top of another commit (a sibling candidate).


@dataclass(frozen=True)
class Publishable:
    delivery: Delivery
    wf_id: str
    task_id: str
    candidate_id: str
    seq: int
    head_sha: str
    base_sha: str
    step_id: str
    worktree: Path
    branch: str


def _t15_build_worktree(self: World, d: Delivery) -> Path:
    from switchboard.core import worktrees

    wf = records.get_workflow(self.core, d.wf_id)
    assert wf.start_sha is not None
    path, branch = worktrees.ensure_worktree_at(
        self.repo, self.config.settings.worktree_root, d.task_id, wf.start_sha
    )
    self.core.set_task_worktree(d.task_id, str(path), branch)
    live = records.live_workspaces(self.core, d.task_id)
    if not any(w.kind == "build" and Path(w.path) == path for w in live):
        transitions.add_workspace(
            self.core,
            task_id=d.task_id,
            kind="build",
            path=str(path),
            sha=wf.start_sha,
        )
    return path


def _t15_closed_step_tx(self: World, wf_id: str, kind: str) -> str:
    sid = transitions.insert_step_tx(self.core, wf_id, kind)
    transitions.cas_step_tx(self.core, sid, ("pending",), "succeeded")
    return sid


def _t15_publishable(
    self: World,
    *,
    delivery: Delivery | None = None,
    files: dict[str, str] | None = None,
    from_sha: str | None = None,
    status: str = "approved",
    verdict: str = "approved",
    validation_digest: str = DIGEST,
    not_approved: bool = False,
    unresolved: list[dict] | None = None,
    allowed_by: str | None = None,
) -> Publishable:
    core = self.core
    d = delivery or self.deliver()
    wf = records.get_workflow(core, d.wf_id)
    assert wf.start_sha is not None
    path = _t15_build_worktree(self, d)
    if from_sha is not None:
        _git_in(path, "reset", "-q", "--hard", from_sha)
    files = files or {"health.py": "def health():\n    return 200\n"}
    for name, text in files.items():
        (path / name).parent.mkdir(parents=True, exist_ok=True)
        (path / name).write_text(text)
    _git_in(path, "add", "-A")
    _git_in(path, *GIT_ID, "commit", "-q", "-m", f"add {', '.join(files)}")
    head = _git_in(path, "rev-parse", "HEAD")
    tree = _git_in(path, "rev-parse", "HEAD^{tree}")
    base = _git_in(path, "merge-base", head, wf.start_sha)
    changed = [
        {"path": p, "added": t.count("\n"), "deleted": 0, "untracked": False}
        for p, t in files.items()
    ]
    now = core.now()
    cid, vid, oid, vdid = new_id("cd"), new_id("va"), new_id("so"), new_id("vd")
    with core.tx():
        if (open_ := records.open_step(core, d.wf_id)) is not None:
            transitions.cas_step_tx(core, open_.id, (open_.state,), "superseded")
        freeze = _t15_closed_step_tx(self, d.wf_id, "freeze")
        seq = len(records.candidates_of(core, d.wf_id)) + 1
        core.conn.execute(
            "UPDATE candidates SET status = 'superseded' WHERE workflow_id = ?",
            (d.wf_id,),
        )
        core.conn.execute(
            "INSERT INTO candidates (id, workflow_id, step_id, seq, branch, head_sha,"
            " tree_sha, base_sha, target_ref, target_sha, changed_json,"
            " files_changed, insertions, deletions, agent_config_paths_json,"
            " status, created_at, updated_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?, ?)",
            (
                cid,
                d.wf_id,
                freeze,
                seq,
                wf.branch,
                head,
                tree,
                base,
                "refs/switchboard/target/main",
                wf.start_sha,
                json.dumps(changed),
                len(files),
                sum(c["added"] for c in changed),
                json.dumps(gitops.agent_config_paths(list(files))),
                status,
                now,
                now,
            ),
        )
        _t15_closed_step_tx(self, d.wf_id, "validate")
        attempt = len(records.validations_of(core, cid)) + 1
        core.conn.execute(
            "INSERT INTO validations (id, candidate_id, attempt, status,"
            " config_digest, evidence_digest, started_at, finished_at)"
            " VALUES (?, ?, ?, 'passed', ?, ?, ?, ?)",
            (vid, cid, attempt, "sha256:" + "c" * 64, validation_digest, now, now),
        )
        core.conn.execute(
            "INSERT INTO validation_receipts (id, validation_id, seq, name,"
            " argv_json, cwd, required, network, status, exit_code, timed_out,"
            " duration_ms, runner_json, started_at, finished_at)"
            " VALUES (?, ?, 1, 'unit', ?, '.', 1, 0, 'passed', 0, 0, 81000, '{}',"
            " ?, ?)",
            (new_id("rc"), vid, json.dumps(["uv", "run", "pytest", "-q"]), now, now),
        )
        review = _t15_closed_step_tx(self, d.wf_id, "review")
        core.conn.execute(
            "INSERT INTO step_outputs (id, step_id, kind, schema, author, status,"
            " body_json, sha256, created_at) VALUES (?, ?, 'verdict',"
            " 'switchboard.verdict/1', 'review', 'accepted', '{}', ?, ?)",
            (oid, review, "f" * 64, now),
        )
        core.conn.execute(
            "INSERT INTO verdicts (id, candidate_id, step_id, output_id, runtime,"
            " account, persona_id, verdict, reviewed_sha, base_sha,"
            " evidence_digest, status, packets_json, notes_json, summary_plain,"
            " created_at) VALUES (?, ?, ?, ?, 'codex', 'codex-a', ?, ?, ?, ?, ?,"
            " 'accepted', '[]', ?, 'Looks right; tests cover it.', ?)",
            (
                vdid,
                cid,
                review,
                oid,
                self.personas["review"],
                verdict,
                head,
                base,
                DIGEST,
                json.dumps([{"file": None, "line": None, "text": "nit: naming"}]),
                now,
            ),
        )
        inp: dict[str, Any] = {
            "candidate_id": cid,
            "verdict_id": vdid,
            "not_approved": False,
        }
        if not_approved:
            qid = new_id("q")
            core.conn.execute(
                "INSERT INTO workflow_questions (id, workflow_id, step_id, kind,"
                " body_json, status, answer_json, answered_by, answered_via,"
                " answered_at, created_at) VALUES (?, ?, ?, 'failure', ?,"
                " 'answered', ?, 'user', 'api', ?, ?)",
                (
                    qid,
                    d.wf_id,
                    review,
                    json.dumps(
                        {
                            "error_kind": "cap",
                            "actions": ["publish_draft", "manual", "cancel"],
                            "plan": {"publish_draft": {"next": "publish"}},
                        }
                    ),
                    json.dumps({"action": "publish_draft"}),
                    now,
                    now,
                ),
            )
            inp = {
                "candidate_id": cid,
                "not_approved": True,
                "unresolved": unresolved
                if unresolved is not None
                else [
                    {
                        "ref": "vd_000000000001/p1",
                        "severity": "Critical",
                        "file": "health.py",
                        "line_start": 1,
                        "line_end": 2,
                        "summary_plain": "health() ignores the database",
                    }
                ],
                "cap_question": qid,
                "agent_config_paths": gitops.agent_config_paths(list(files)),
                "agent_config_allowed_by": allowed_by,
            }
        step = transitions.insert_step_tx(core, d.wf_id, "publish", input=inp)
    return Publishable(
        delivery=d,
        wf_id=d.wf_id,
        task_id=d.task_id,
        candidate_id=cid,
        seq=seq,
        head_sha=head,
        base_sha=base,
        step_id=step,
        worktree=path,
        branch=wf.branch,
    )


def _t15_bare_sha(self: World, branch: str) -> str | None:
    res = subprocess.run(
        ["git", "--git-dir", str(self.bare), "rev-parse", "--verify", "-q",
         f"refs/heads/{branch}"],
        capture_output=True, text=True, env=_ENV,
    )  # fmt: skip
    return res.stdout.strip() if res.returncode == 0 else None


def _t15_push_to_bare(self: World, cwd: Path, sha: str, branch: str) -> None:
    """A push straight into the bare "GitHub" remote (not through Core)."""
    _run(
        "git", "push", "-q", "-f", str(self.bare), f"{sha}:refs/heads/{branch}", cwd=cwd
    )


def _t15_telegram_notices(self: World) -> list[str]:
    """The texts of the Core notices the engine posted (`notify_operator`)."""
    return [self.core.get_message(mid).text for mid in self.notices]


def _t15_prs(self: World) -> list[dict]:
    return list(self.gh_state()["prs"])


World.publishable = _t15_publishable  # type: ignore[attr-defined]
World.build_worktree = _t15_build_worktree  # type: ignore[attr-defined]
World.bare_sha = _t15_bare_sha  # type: ignore[attr-defined]
World.push_to_bare = _t15_push_to_bare  # type: ignore[attr-defined]
World.telegram_notices = property(_t15_telegram_notices)  # type: ignore[attr-defined]
World.prs = _t15_prs  # type: ignore[attr-defined]
# end M4 Task 15


# M4 Task 16: orchestrator helpers. `brief_of(task_id)` is the stored brief
# (task_sources), `workflow_of(task_id)` the task's workflow row, and
# `await raise_workflow_question()` a fresh delivery's plan gate question id
# (a workflow question: no run).
def _t16_brief_of(self: World, task_id: str) -> dict:
    source = records.task_source(self.core, task_id)
    assert source is not None, f"task {task_id} has no brief"
    return source.brief


def _t16_workflow_of(self: World, task_id: str) -> records.Workflow:
    wf = records.workflow_for_task(self.core, task_id)
    assert wf is not None, f"task {task_id} has no workflow"
    return wf


async def _t16_raise_workflow_question(self: World) -> str:
    """031 Task 14: the test kind's gate (was Deliver's plan gate)."""
    _t14_run_kind(self)
    _, wf, _ = kind_wf(self, first_step="stack_gate", title=f"gate {new_id('t')}")
    await self.advance(wf)
    q = self.question(wf)
    assert q is not None and q.run_id is None
    return q.id


World.brief_of = _t16_brief_of  # type: ignore[attr-defined]
World.workflow_of = _t16_workflow_of  # type: ignore[attr-defined]
World.raise_workflow_question = _t16_raise_workflow_question  # type: ignore[attr-defined]
# end M4 Task 16


# M4 final security review (I2): tools called directly by a test that models
# the user's own request run in a user-message wake (starts need one).
def user_wake_context() -> Any:
    from switchboard.orchestrator.agent import WakeContext

    return WakeContext(kind="user_message", message_id="m_test_user_wake")


# end M4 final security review (I2)


# M4L Task 7: the Linear poller's world. `linear_world` is M4's `world` (the
# repo `app` admittable, `linear_team: ENG`) plus a FakeLinear (users `me`
# = Mustafa, the key's user, and `ana` = Ana; teams ENG and OPS with the
# fake's default states; label `switchboard`) on the world's clock, a 0700
# key dir holding LINEAR_KEY, `web_base_url = https://sb.test`, and a
# LinearIntake on the world's engine. Notices go through M4's
# `notify_operator` (which records message ids in `world.notices`);
# `lw.notices` are their texts. Use it as
# `linear_world = workflow_fixtures.linear_world`.
LINEAR_KEY = "lin_api_" + "A" * 40


class SimulatedCrash(Exception):
    """Raised once by `LinearWorld.fail_once`: the process "died" there."""


class StubOutbox:
    """UNUSED since Task 8 merged (the seam below returns the real outbox):
    Task 7's stand-in for LinearOutbox (`pump(client) -> int`)."""

    def __init__(self) -> None:
        self.pumps = 0

    async def pump(self, client: Any) -> int:
        self.pumps += 1
        return 0


def linear_outbox(w: World) -> Any:
    # The one seam (was StubOutbox() until Task 8 merged).
    from switchboard.linear.outbox import LinearOutbox

    return LinearOutbox(w.core, w.config)


class LinearWorld:
    def __init__(self, w: World, monkeypatch: pytest.MonkeyPatch) -> None:
        import os

        from switchboard.linear import auth
        from switchboard.linear.intake import LinearIntake
        from tests.fakes.fake_linear import ME, FakeLinear

        self.w, self.core, self.clock = w, w.core, w.clock
        self._monkeypatch = monkeypatch
        self.me = ME
        self.T0 = w.clock.now
        w.admittable()  # type: ignore[attr-defined]
        w.set_repo(linear_team="ENG")  # type: ignore[attr-defined]
        self.key_dir = w.tmp / "linear"
        self.key_dir.mkdir(mode=0o700)
        os.chmod(self.key_dir, 0o700)
        auth.write_key(self.key_dir, LINEAR_KEY, stamp="t0")
        self._stamp = 0
        self._set(linear_config_dir=self.key_dir, web_base_url="https://sb.test")
        self.linear_fake = FakeLinear(clock=w.clock)
        self.linear_fake.add_user("me", "Mustafa", me=True)
        self.linear_fake.add_user("ana", "Ana")
        self.linear_fake.add_team("ENG")
        self.linear_fake.add_team("OPS")
        self.linear_fake.label("switchboard")
        self.outbox = linear_outbox(w)
        self.intake = LinearIntake(
            w.engine,
            transport=self.linear_fake.transport(key=LINEAR_KEY),
            outbox=self.outbox,
        )

    def _set(self, **update: Any) -> None:
        cfg = self.w.config
        cfg.settings = cfg.settings.model_copy(update=update)

    # --- Linear side ------------------------------------------------------

    def issue(
        self,
        title: str,
        *,
        team: str = "ENG",
        labelled_by: str | None = "me",
        assignee: str | None = "me",
        project: str | None = None,
        description: str = "",
        history_complete: bool = True,
        creator: str | None = "me",
    ) -> Any:
        """`labelled_by`: "me", "ana" (a history entry), "creation" (set when
        `creator` created the issue: no history entry) or None (no label)."""

        def who(h: str | None) -> Any:
            return self.me if h == "me" else h

        labels = () if labelled_by is None else ("switchboard",)
        by = None if labelled_by in (None, "creation") else who(labelled_by)
        return self.linear_fake.add_issue(
            team, title, assignee=who(assignee), labels=labels, labelled_by=by,
            project=project, description=description,
            history_complete=history_complete, creator=who(creator),
        )  # fmt: skip

    def write_key(self, key: str) -> None:
        from switchboard.linear import auth

        self._stamp += 1
        auth.write_key(self.key_dir, key, stamp=f"t{self._stamp}")
        self.linear_fake.accept_key(key)

    # --- Switchboard side -------------------------------------------------

    async def poll(self, *, force: bool = False) -> Any:
        st = await self.intake.poll_once(force=force)
        await self.w.settle()
        return st

    def row(self, issue_id: str) -> Any:
        from switchboard.linear import records as lrecords

        row = lrecords.get_issue(self.core, issue_id)
        assert row is not None, f"no linear_issues row for {issue_id}"
        return row

    def count(self, table: str) -> int:
        sql = f"SELECT COUNT(*) FROM {table}"
        return int(self.core.conn.execute(sql).fetchone()[0])

    def events(self, kind: str) -> list[dict]:
        rows = self.core.conn.execute(
            "SELECT subject_id, data_json FROM events WHERE kind = ? ORDER BY id",
            (kind,),
        )
        return [{"subject": r[0], **json.loads(r[1])} for r in rows]

    def steps(self) -> list[tuple]:
        rows = self.core.conn.execute(
            "SELECT id, kind, state FROM workflow_steps ORDER BY rowid"
        )
        return [tuple(r) for r in rows]

    def step(self, kind: str) -> Any:
        return next((s for s in self.steps() if s[1] == kind), None)

    def workflow(self, task_id: str | None = None) -> dict:
        if task_id is None:
            row = self.core.conn.execute(
                "SELECT * FROM workflows ORDER BY rowid DESC LIMIT 1"
            ).fetchone()
        else:
            row = self.core.conn.execute(
                "SELECT * FROM workflows WHERE task_id = ?", (task_id,)
            ).fetchone()
        assert row is not None
        return dict(row)

    async def cancel(self, task_id: str) -> None:
        await self.w.manager.close_task(task_id, "cancelled")
        await self.w.settle()

    def map_team(self, alias: str, key: str) -> None:
        assert alias == self.w.repo.alias
        self.w.set_repo(linear_team=key)  # type: ignore[attr-defined]

    def with_settings(self, **kw: Any) -> "LinearWorld":
        s = self.w.config.settings
        self._set(linear=s.linear.model_copy(update=kw))
        return self

    def without_telegram(self) -> "LinearWorld":
        self.w.engine.notify_operator = None
        return self

    @property
    def notices(self) -> list[str]:
        return self.w.telegram_notices  # type: ignore[attr-defined]

    def count_pumps(self) -> list[int]:
        """Count the outbox's pumps from now on (`[n]`), still pumping."""
        real, n = self.outbox.pump, [0]

        async def pump(client: Any) -> int:
            n[0] += 1
            return await real(client)

        self._monkeypatch.setattr(self.outbox, "pump", pump)
        return n

    async def approve_plan(self, task_id: str) -> None:
        """The plan run writes its plan and ends; the operator approves."""
        wf_id = self.workflow(task_id)["id"]
        step = self.w.open_step(wf_id)
        assert step is not None and step.kind == "plan"
        self.w.agent.write_plan(step.id)
        await self.w.agent.finish(step.id)
        q = self.w.question(wf_id)
        assert q is not None
        body = {"action": "approve", "plan_output_id": q.body["plan_output_id"]}
        await self.w.answer(q.id, body)

    def fail_once(self, module: Any, name: str) -> None:
        real = getattr(module, name)

        def boom(*args: Any, **kwargs: Any) -> Any:
            self._monkeypatch.setattr(module, name, real)
            raise SimulatedCrash(name)

        self._monkeypatch.setattr(module, name, boom)

    def own_comment(self, issue_id: str, task_id: str, body: str) -> str:
        """A comment Switchboard's outbox posted: its linear_ops row (as Task
        8 journals it) and the comment in Linear under that id."""
        from switchboard.linear import writeback

        op_key = f"comment:{issue_id}:plan_approved"
        # merge fix: ids are HMAC(install secret, op_key) since the wave-1 fixes
        cid = writeback.comment_uuid(op_key, writeback._install_secret(self.core))
        now = self.core.now()
        request = {"issue_id": issue_id, "comment_id": cid, "body": body}
        with self.core.tx():
            self.core.conn.execute(
                "INSERT INTO linear_ops (id, issue_id, task_id, kind, milestone,"
                " op_key, state, attempts, request_json, created_at, updated_at)"
                " VALUES (?, ?, ?, 'comment', 'plan_approved', ?, 'succeeded', 1,"
                " ?, ?, ?)",
                (new_id("lo"), issue_id, task_id, op_key, json.dumps(request),
                 now, now),
            )  # fmt: skip
        self.linear_fake.comment(issue_id, body, comment_id=cid)
        return cid

    def epoch_ms(self, seconds: float) -> int:
        return int((self.T0 + timedelta(seconds=seconds)).timestamp() * 1000)

    def iso(self, seconds: float) -> str:
        from switchboard.core.store import iso

        return iso(self.T0 + timedelta(seconds=seconds))


@pytest.fixture
async def linear_world(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[LinearWorld]:
    yield LinearWorld(world, monkeypatch)


# end M4L Task 7


# M4L Task 8
# `outbox_world`: M4's `world` brought to chosen workflow states by M4's own
# transitions, one `linear_issues` row per delivery and a `FakeLinear`
# (sharing the world's clock) holding the matching issues. A test module
# assigns BOTH fixtures (`outbox_world` requests `world`):
#
#     world = workflow_fixtures.world
#     outbox_world = workflow_fixtures.outbox_world
#
# `await w.delivery(at="gate"|"approved"|"delivered", team=, states=,
# write_state=, not_approved=)` -> `OutboxDelivery(task_id, wf_id, issue_id,
# identifier)`; `await w.pump()` runs `LinearOutbox.pump` with a fresh client;
# `w.op(t, kind, milestone)`, `w.ops(t)`, `w.op_events(t)`, `w.reopen()` (a
# new LinearOutbox on the same DB), `w.set_op(op_id, **columns)` (raw SQL: a
# crash or a corrupt row), `w.set_linear(**LinearSettings fields)`,
# `await w.cancel(t)`, `w.minutes_until(iso)`.
@dataclass(frozen=True)
class OutboxDelivery:
    task_id: str
    wf_id: str
    issue_id: str
    identifier: str


class OutboxWorld:
    KEY = "lin_api_outbox_world_test_key"

    def __init__(self, world: World) -> None:
        from switchboard.linear.outbox import LinearOutbox
        from tests.fakes.fake_linear import FakeLinear

        self.world, self.core, self.config = world, world.core, world.config
        self.clock = world.clock
        self.linear_fake = FakeLinear(clock=world.clock)
        self.linear_fake.add_user("me", "Mia Operator", me=True)
        self.transport = self.linear_fake.transport(self.KEY)
        self.outbox = LinearOutbox(self.core, self.config)

    def reopen(self) -> None:
        from switchboard.linear.outbox import LinearOutbox

        self.outbox = LinearOutbox(self.core, self.config)

    def set_linear(self, **update: Any) -> None:
        s = self.config.settings
        s.linear = s.linear.model_copy(update=update)

    async def pump(self) -> int:
        from switchboard.linear.client import LinearClient

        client = LinearClient(self.KEY, transport=self.transport)
        try:
            return await self.outbox.pump(client)
        finally:
            await client.aclose()

    async def delivery(
        self,
        *,
        at: str,
        team: str = "ENG",
        states: tuple[str, ...] | None = None,
        write_state: bool = True,
        not_approved: bool = False,
    ) -> OutboxDelivery:
        if at not in ("gate", "approved", "delivered"):
            raise ValueError(f"unknown delivery state {at!r}")
        w = self.world
        if not write_state:
            self.set_linear(write_state=False)
        if team not in self.linear_fake.teams:
            self.linear_fake.add_team(team, states)
        # 031 Task 14: a history delivery (Deliver went with B), brought to
        # `at` by its rows, as the engine left them
        d = w.history_delivery(title="Add a health endpoint")  # type: ignore[attr-defined]
        issue = self.linear_fake.add_issue(
            team, "Add a health endpoint", labels=("switchboard",)
        )
        now = self.core.now()
        with self.core.tx():
            self.core.conn.execute(
                "INSERT INTO linear_issues (issue_id, identifier, url, title,"
                " team_key, state_type, state_name, assigned_to_me, labelled,"
                " intake, task_id, repo, linear_updated_at, first_seen_at,"
                " updated_at) VALUES (?, ?, ?, ?, ?, 'unstarted', 'Todo', 1, 1,"
                " 'admitted', ?, 'app', ?, ?, ?)",
                (
                    issue.id,
                    issue.identifier,
                    issue.url,
                    issue.title,
                    team,
                    d.task_id,
                    now,
                    now,
                    now,
                ),
            )
        if at != "gate":
            w.history_to(d, at=at, not_approved=not_approved)  # type: ignore[attr-defined]
        return OutboxDelivery(d.task_id, d.wf_id, issue.id, issue.identifier)

    async def cancel(self, t: OutboxDelivery) -> None:
        await self.world.manager.close_task(t.task_id, "cancelled")
        await self.world.settle()

    def ops(self, t: OutboxDelivery) -> list[Any]:
        from switchboard.linear.outbox import ops_for_task

        return ops_for_task(self.core, t.task_id)

    def op(self, t: OutboxDelivery, kind: str, milestone: str) -> Any:
        found = [o for o in self.ops(t) if (o.kind, o.milestone) == (kind, milestone)]
        assert len(found) == 1, f"{kind}/{milestone}: {found}"
        return found[0]

    def op_events(self, t: OutboxDelivery) -> list[dict]:
        return [
            e
            for e in self.core.events_for("linear", t.issue_id)
            if e["kind"] == "linear.op"
        ]

    def set_op(self, op_id: str, **columns: Any) -> None:
        if "request" in columns:
            columns["request_json"] = json.dumps(columns.pop("request"), sort_keys=True)
        sets = ", ".join(f"{name} = ?" for name in columns)
        with self.core.tx():
            self.core.conn.execute(
                f"UPDATE linear_ops SET {sets} WHERE id = ?",
                (*columns.values(), op_id),
            )

    def minutes_until(self, at: str) -> float:
        return (datetime.fromisoformat(at) - self.clock.now).total_seconds() / 60


@pytest.fixture
async def outbox_world(world: World) -> OutboxWorld:
    return OutboxWorld(world)


# end M4L Task 8


# M4b Task 1: row-level helpers for stack tests. `make_task(core)` is a draft
# task on repo `app` (pass workflow="review_stack" for a stack review task);
# `core_db` (assign it: `core_db = workflow_fixtures.core_db`) is a migrated
# Core and its connection, without the world's git or runtimes.
def make_task(
    core: Core, *, workflow: str = "deliver", mode: str = "deliver", title: str = "t"
) -> str:
    # 031 Task 14: a Deliver task is history now (Core refuses a new one)
    if workflow == "deliver":
        return history_task(core, mode=mode, title=title)
    # end 031 Task 14
    return core.create_task(title, "app", mode=mode, workflow=workflow).id


# 031 Task 14
def history_task(
    core: Core,
    *,
    mode: str = "deliver",
    title: str = "t",
    repo: str = "app",
    body: str = "",
    origin: str | None = None,
    queued: bool = False,
    runtime: str = "claude",
    linear_id: str | None = None,
) -> str:
    """A task of a retired workflow kind (Deliver), written raw as an older
    daemon wrote it (Core._insert_task's row and `task.created` event): Core
    refuses to create one now, and its rows must still load."""
    task_id = new_id("t")
    with core.tx():
        pos = core._next_queue_pos() if queued else None
        core.conn.execute(
            "INSERT INTO tasks (id, title, body, repo, linear_id, status, queue_pos,"
            " phase, default_runtime, created_at, mode, persona_id, workflow)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, 'brainstorm', ?, ?, ?, NULL, 'deliver')",
            (task_id, title, body, repo, linear_id, "queued" if queued else "draft",
             pos, runtime, core.now(), mode),
        )  # fmt: skip
        core._event(
            "task", task_id, "task.created", title=title, queued=queued,
            mode=mode, persona_id=None, workflow="deliver",
            **({"origin": origin} if origin else {}),
        )  # fmt: skip
    return task_id


def create_history_task(
    core: Core,
    title: str,
    repo: str,
    *,
    body: str = "",
    mode: str = "code",
    origin: str | None = None,
    queued: bool = False,
    runtime: str = "claude",
    linear_id: str | None = None,
    workflow: str = "deliver",
) -> Any:
    """`core.create_task(..., workflow="deliver")` as an older daemon ran it
    (the seeders of the dashboard's worlds): the Task."""
    assert workflow == "deliver", workflow
    return core.get_task(
        history_task(
            core, mode=mode, title=title, repo=repo, body=body, origin=origin,
            queued=queued, runtime=runtime, linear_id=linear_id,
        )
    )  # fmt: skip


# end 031 Task 14


@pytest.fixture
def core_db(tmp_path: Path) -> tuple[Core, Any]:
    core = Core(connect(tmp_path / "db.sqlite"))
    return core, core.conn


# end M4b Task 1


# M4b Task 10: `stack_world` - M4's `world` whose bare "GitHub" remote holds
# the fixture stack of `tests/stack_fixtures.py` (#11 stack-a <- #12 stack-b
# <- #13 stack-c, with `refs/pull/<n>/head`), the fake gh answering
# `pr view` for those PRs (`read_only` on: anything else is recorded in
# `forbidden`), and `sw.admit(...)`, which writes a review, a task, a
# workflow and a measured snapshot through Task 9's transitions and admits
# it with `transitions.admit_tx` (Task 11's intake is not needed). Use it as
#
#     world = workflow_fixtures.world
#     stack_world = workflow_fixtures.stack_world
#
# `sw.verdict(step_id, ...)` builds a verdict bound to the step's input;
# `await sw.review(step_id, ...)` writes it and ends the run's turn;
# `sw.move(n)` pushes a new commit on PR n (its refs/pull head moves too).
@dataclass(frozen=True)
class StackAdmitted:
    review_id: str
    task_id: str
    wf_id: str
    snapshot_id: str
    first_step_id: str


class StackWorld:
    SLUG = "octo/app"

    def __init__(self, w: World, *, agent_config: bool = True) -> None:
        from tests import stack_fixtures

        self.w, self.core = w, w.core
        st = stack_fixtures.Stack(src=w.src, bare=w.bare, repo=w.repo)
        st.branch("stack-a", "main")
        st.commit("stack-a", {"api.py": "def api():\n    return 1\n"}, "a: add api")
        st.branch("stack-b", "stack-a")
        st.commit("stack-b", {"lock.py": "LOCK = 1\nUNLOCK = 0\n"}, "b: add lock")
        st.branch("stack-c", "stack-b")
        files = {"c.py": "c = 3\n"}
        if agent_config:
            files[".claude/settings.json"] = "{}\n"
        st.commit("stack-c", files, "c: add c")
        st.push()
        stack_fixtures.git("checkout", "-q", "main", cwd=w.src)
        self.stack = st
        prs = [
            {
                "number": n,
                "url": f"https://github.com/{self.SLUG}/pull/{n}",
                "repo": self.SLUG,
                "state": "OPEN",
                "isDraft": False,
                "author": {"login": "octocat"},
                "head": st.branches[n],
                "base": st.bases[n],
                "title": f"PR {n}",
                "body": f"Body of PR {n}.",
            }
            for n in st.branches
        ]
        w.set_gh(prs=prs, read_only=True)
        by_name = {p.name: p.id for p in persona_store.list_personas(self.core)}
        self.reviewer = by_name["Stack Reviewer"]

    @property
    def kind(self) -> Any:
        from switchboard.workflow import kinds

        return kinds.kind_for(self.w.engine, "review_stack")

    def head(self, number: int) -> str:
        return self.stack.sha(self.stack.branches[number])

    def move(self, number: int, files: dict[str, str] | None = None) -> str:
        """A new commit on PR `number`'s branch, pushed (refs/pull too)."""
        from tests import stack_fixtures

        branch = self.stack.branches[number]
        self.stack.commit(branch, files or {f"moved{number}.py": "x = 1\n"}, "moved")
        self.stack.push()
        stack_fixtures.git("checkout", "-q", "main", cwd=self.w.src)
        return self.head(number)

    def admit(
        self,
        *,
        prs: tuple[int, ...] = (11, 12, 13),
        personas: dict[str, str] | None = None,
        first_step: str | None = None,
    ) -> StackAdmitted:
        """Review, task, workflow and snapshot rows, admitted. `first_step`
        defaults to Task 11's choice: `stack_gate` when the snapshot has
        agent-config paths, else `review_pr` 1."""
        from switchboard.workflow.stack import snapshot
        from switchboard.workflow.stack import transitions as stx
        from switchboard.workflow.stack.types import PrRef
        from switchboard.workflow.stack.verdicts import SnapshotFacts, pr_step_input

        core, w = self.core, self.w
        ss = new_id("ss")
        metas = [m for m in self.stack.metas() if m.number in prs]
        heads, tips = self.stack.fetch(metas, ss)
        taken = snapshot.measure_stack(
            w.repo, self.SLUG, ss, metas, heads, tips, trusted=self.stack.trusted(ss)
        )
        personas = personas or {"pr": self.reviewer, "stack": self.reviewer}
        refs = [PrRef("octo", "app", m.number, m.url) for m in metas]
        title = f"Stack review: {self.SLUG} " + ", ".join(f"#{n}" for n in prs)
        task = core.create_task(
            title, "app", mode="review_stack", workflow="review_stack"
        )
        facts = SnapshotFacts.from_taken(taken)
        if first_step is None:
            first_step = "stack_gate" if taken.agent_config_paths else "review_pr"
        if first_step == "stack_gate":
            first_input: dict[str, Any] = {
                "snapshot_id": ss,
                "count": len(taken.prs),
                "paths": [
                    {"pr": p.number, "paths": list(p.agent_config_paths)}
                    for p in taken.prs
                    if p.agent_config_paths
                ],
            }
        else:
            first_input = pr_step_input(facts, 1)
        with core.tx():
            review_id = stx.create_review_tx(
                core, repo="app", slug=self.SLUG, refs=refs, personas=personas,
                by="operator", via="api",
            )  # fmt: skip
            wf_id = transitions.create_workflow_tx(
                core, task_id=task.id, personas=personas, cycle_cap=0, branch="",
                base_ref="", repo_slug=self.SLUG, kind="review_stack",
            )  # fmt: skip
            stx.insert_snapshot_tx(
                core, review_id=review_id, seq=1, task_id=task.id, wf_id=wf_id,
                taken=taken, max_body=8000,
            )  # fmt: skip
            first = transitions.admit_tx(
                core, wf_id, by="operator", via="api",
                start_sha=taken.combined_base_sha, message_id=None,
                first_step=first_step, first_input=first_input,
            )  # fmt: skip
        return StackAdmitted(review_id, task.id, wf_id, ss, first)

    def verdict(
        self,
        step_id: str,
        *,
        packets: list[dict] | None = None,
        notes: list[dict] | None = None,
        **over: Any,
    ) -> dict:
        binding = records.get_step(self.core, step_id).input["binding"]
        packets = packets or []
        return {
            "schema": "switchboard.stack_verdict/1",
            "step_id": step_id,
            **binding,
            "verdict": "corrections_required" if packets else "approved",
            "summary_plain": "Reviewed.",
            "contract_checks": [],
            "packets": packets,
            "notes": notes or [],
            **over,
        }

    async def review(self, step_id: str, body: dict | None = None, **kw: Any) -> None:
        self.w.agent.write_verdict(step_id, body or self.verdict(step_id, **kw))
        await self.w.agent.finish(step_id)

    def gh_calls(self, *prefix: str) -> list[list[str]]:
        calls = self.w.gh_state().get("calls", [])
        return [c for c in calls if c[: len(prefix)] == list(prefix)]


@pytest.fixture
async def stack_world(world: World) -> StackWorld:
    return StackWorld(world)


# end M4b Task 10


# 031 Task 14
# Deliver's recipe went with B, so the generic engine (its loop, questions,
# step-run starts, capacity waits, retries and closes) is driven through a
# test kind instead: `RunKind`, registered as `review_stack` by the
# `run_kind` fixture. Its steps are the real `AgentSteps` base (a real step
# run through `engine.start_step_run`, the adoption after a crash, the
# follow-ups), with one checkout per step (or `steps.workspace`, shared) and
# a read that closes the step to `kind.next[step.kind]`; a `stack_gate` step
# raises the stack kind's approval (allow opens `review_pr` 1).
#   kind_wf(world, first_step=)  a `review_stack` task and workflow, admitted
#                                with `first_step` (None: left a draft)
RUN_KIND = "tests.workflow_fixtures:RunKind"


class RunSteps:
    """Built lazily: `AgentSteps` imports the engine, and this module is
    imported by tests that never use a kind."""

    def __new__(cls, engine: Any, kind: "RunKind") -> Any:
        from switchboard.core.runs import StepLaunch
        from switchboard.workflow import kinds
        from switchboard.workflow.agent_steps import AgentSteps, _fresh_detached
        from switchboard.workflow.prompting import Composed

        class _RunSteps(AgentSteps):
            def __init__(self) -> None:
                super().__init__(engine)
                self.kind = kind
                self.workspace: Path | None = None
                self.raise_on_start: Exception | None = None

            async def start(self, view: WorkflowView, step: Step) -> None:
                kind.calls.append(("start", step.kind))
                if self.raise_on_start is not None:
                    raise self.raise_on_start
                await super().start(view, step)

            async def workspace_for(
                self, view: WorkflowView, step: Step
            ) -> tuple[str, Path]:
                sha = view.workflow.start_sha
                if self.workspace is not None:  # shared: a plain directory
                    path = self.workspace
                    path.mkdir(parents=True, exist_ok=True)
                    for ws in records.live_workspaces(self.core, view.task.id):
                        if Path(ws.path) == path:
                            return ws.id, path
                else:  # a real detached checkout, as a stack step's
                    root = Path(self.settings.worktree_root) / view.task.id
                    path = await asyncio.to_thread(
                        _fresh_detached, self.repo(view), root, step.id, sha,
                        git_config=None,
                    )  # fmt: skip
                return self._register(view.task.id, "review", path, sha, None), path

            def launch_for(
                self, view: WorkflowView, step: Step, ws_path: Path, **_: Any
            ) -> tuple[Any, Any]:
                from switchboard.core import persona_store
                from switchboard.workflow import engine as e
                from switchboard.workflow import prompting

                wf = view.workflow
                slot = e.PERSONA_SLOT.get(step.kind) or kinds.PERSONA_SLOTS[step.kind]
                # Core's routine line, as a composed step prompt carries it
                # (an unknown persona: the start's own refusal says so)
                try:
                    persona = persona_store.get_persona(self.core, wf.personas[slot])
                except Exception:
                    persona = None
                runtime = persona.runtime if persona is not None else ""
                on = self.routine(view, step, runtime)
                line = prompting.ROUTINE_ON if on else prompting.ROUTINE_OFF
                text = f"do the {step.kind}\n{line}"
                launch = StepLaunch(
                    step_id=step.id,
                    persona_id=wf.personas[slot],
                    # the world's personas: Planner, Builder, Reviewer
                    mode=e.STEP_MODE.get(step.kind, "review"),
                    workspace=ws_path,
                    branch=None,
                    prompt=text,
                    exclude_accounts=kind.exclude,
                )
                return launch, Composed(text, "test-v1", "0" * 64)

            async def read(self, view: WorkflowView, step: Step) -> None:
                kind.calls.append(("read", step.kind))
                if kind.on_read is not None:
                    await kind.on_read(view, step)
                    return
                run = records.run_for_step(self.core, step.id)
                assert run is not None
                with self.core.tx():
                    self.complete_tx(
                        view, step, run, outcome="succeeded",
                        next_kind=kind.next.get(step.kind),
                    )  # fmt: skip

        return _RunSteps()


class RunKind:
    """A workflow kind for engine tests: the stack kind's decide table over
    any step kind, with a scripted read and recorded calls."""

    name = "review_stack"

    def __init__(self, engine: Any) -> None:
        self.engine = engine
        self.calls: list[tuple] = []
        self.next: dict[str, str | None] = {}
        self.exclude: frozenset[str] = frozenset()
        self.on_read: Any = None  # async (view, step): instead of closing it
        self.recover_error: Exception | None = None
        self.action: Any = None  # step -> Action: overrides the table
        self.steps = RunSteps(engine, self)

    def decide(self, view: WorkflowView) -> Any:
        from switchboard.workflow import engine as e

        s, r = view.open_step, view.run
        if view.question is not None or view.workflow.status == "waiting_operator":
            return e.Wait("waiting for the operator")
        if s is None:
            last = view.last_step
            if last is not None and last.state == "failed":
                return e.RaiseFailure(last.id)
            return e.Finish("completed")
        if self.action is not None:
            return self.action(s)
        if s.kind == "stack_gate":
            return e.RaiseGate(s.id)
        if s.state == "pending":
            return e.StartAgentStep(s.id)
        if s.state == "waiting_capacity":
            return e.Wait("capacity")
        if r is None:
            return e.StartAgentStep(s.id)  # the start adopts a run with the step id
        if r.status in ("idle", "done"):
            return e.ReadOutput(s.id)
        if r.status == "stopped":
            return e.StepRunEnded(s.id, "stopped")
        if r.status == "failed":
            return e.Wait("the run's failure question")
        return e.Wait("working")

    async def raise_gate(self, view: WorkflowView, step: Step) -> None:
        """The stack kind's gate, shape only: allow opens `review_pr` 1."""
        from switchboard.workflow import questions

        self.calls.append(("gate", step.kind))
        core = self.engine.core
        body = {
            "gate": "stack_config",
            "actions": ["allow", "cancel"],
            "plan": {
                "allow": {
                    "next": "review_pr",
                    "purpose": "initial",
                    "input": {"position": 1, "count": 2},
                }
            },
        }
        with core.tx():
            if not transitions.cas_step_tx(
                core, step.id, ("pending", "running"), "running"
            ):
                return
            questions.raise_tx(
                core, wf_id=view.workflow.id, step_id=step.id, kind="approval",
                body=body,
            )  # fmt: skip
        await self.engine.notify_workflow_question(view.workflow.id)

    async def finish(self, view: WorkflowView, status: str) -> None:
        self.calls.append(("finish", status))
        transitions.set_status(
            self.engine.core, view.workflow.id, status, expect=("active",)
        )

    async def recover(self) -> None:
        self.calls.append(("recover",))
        if self.recover_error is not None:
            raise self.recover_error


@pytest.fixture
def run_kind(world: World, monkeypatch: pytest.MonkeyPatch) -> RunKind:
    from switchboard.workflow import kinds

    monkeypatch.setitem(kinds.KINDS, "review_stack", RUN_KIND)
    kind = kinds.kind_for(world.engine, "review_stack")
    assert isinstance(kind, RunKind)
    return kind


def kind_wf(
    world: World,
    *,
    first_step: str | None = "review_pr",
    title: str = "stack",
    personas: dict[str, str] | None = None,
) -> tuple[str, str, str | None]:
    """A `review_stack` task and workflow; admitted with `first_step` (None:
    left a draft). Returns (task_id, wf_id, first step id or None). Its
    personas: the stack slots and the world's plan, build and review ones
    (`personas` overrides them)."""
    core = world.core
    task = core.create_task(title, "app", mode="review", workflow="review_stack")
    reviewer = world.personas["review"]
    slots = {"pr": reviewer, "stack": reviewer, **world.personas}
    wf = transitions.create_workflow(
        core,
        task_id=task.id,
        personas={**slots, **(personas or {})},
        cycle_cap=0,
        branch="",
        base_ref="",
        repo_slug="octo/app",
        kind="review_stack",
    )
    if first_step is None:
        return task.id, wf, None
    step = transitions.admit(
        core,
        wf,
        by="operator",
        via="api",
        start_sha=world.remote_main(),
        message_id=None,
        first_step=first_step,
        first_input={"position": 1, "count": 2},
    )
    return task.id, wf, step


# end 031 Task 14


# 031 Task 14
# `world.history_delivery(title=)` -> Delivery: a Deliver task and workflow
# as an older daemon left them (the task written raw, the workflow admitted
# at the remote's main with its plan step), for the readers that still show
# a delivery's history. Nothing advances it: its kind is not built.
def _t14_history_delivery(
    self: World, *, title: str = "Add a health endpoint", status: str = "active"
) -> Delivery:
    task_id = history_task(self.core, title=title)
    wf = transitions.create_workflow(
        self.core,
        task_id=task_id,
        personas=dict(self.personas),
        cycle_cap=5,
        branch=f"sb/{task_id}",
        base_ref="main",
        repo_slug="octo/app",
    )
    first = transitions.admit(
        self.core, wf, by="operator", via="api", start_sha=self.remote_main(),
        message_id=None,
    )  # fmt: skip
    if status != "active":
        transitions.set_status(self.core, wf, status, expect=("active",))
    return Delivery(task_id, wf, first)


World.history_delivery = _t14_history_delivery  # type: ignore[attr-defined]
# end 031 Task 14


# 031 Task 14
# `world.history_to(d, at="approved"|"delivered", not_approved=)`: a history
# delivery brought to the state its write-back reads, as Deliver's engine
# left it (raw rows: its accepted plan approved; then a publishable
# candidate, its publish step closed with a succeeded `pr` op on the fake
# "GitHub" and the workflow `delivered`, the task done). No engine runs.
PR_NUMBER = 1  # the fake gh's first PR, as Deliver's publish step got


def _t14_history_to(
    self: World,
    d: Delivery,
    *,
    at: str,
    not_approved: bool = False,
    summary: str = "Add a health endpoint.",
    criteria: tuple[str, ...] = ("GET /health answers 200",),
) -> Any:
    """Returns the Publishable for `delivered`, else None."""
    if at not in ("approved", "delivered"):
        raise ValueError(f"unknown history state {at!r}")
    core = self.core
    if records.get_workflow(core, d.wf_id).approved_plan_id is None:
        _t14_approve(self, d, summary=summary, criteria=criteria)
    if at == "approved":
        return None
    return _t14_deliver(self, d, not_approved=not_approved)


def _t14_approve(
    self: World, d: Delivery, *, summary: str, criteria: tuple[str, ...]
) -> None:
    core = self.core
    with core.tx():
        out = transitions.record_output_tx(
            core, wf_id=d.wf_id, step_id=d.first_step_id, run_id=None,
            kind="plan", schema="switchboard.plan/1", author="agent",
            status="accepted",
            body={"summary_plain": summary, "acceptance_criteria": list(criteria)},
            text="# Plan\n\n1. Add the route.\n2. Test it.\n",
            sha256="e" * 64, problems=[], version=1,
        )  # fmt: skip
        transitions.close_and_next_tx(
            core, d.first_step_id, "succeeded", "build", output_id=out
        )
        transitions.set_approved_plan_tx(core, d.wf_id, out)


def _t14_deliver(self: World, d: Delivery, *, not_approved: bool) -> Any:
    core = self.core
    p = _t15_publishable(self, delivery=d, not_approved=not_approved)
    url = f"https://github.com/octo/app/pull/{PR_NUMBER}"
    receipt = {
        "kind": "pr", "number": PR_NUMBER, "url": url, "head_sha": p.head_sha,
        "draft": not_approved, "adopted": False, "not_approved": not_approved,
        "base_ref": "main",
    }  # fmt: skip
    publish = records.open_step(core, d.wf_id)
    with core.tx():
        op = transitions.insert_op_tx(
            core, wf_id=d.wf_id, candidate_id=p.candidate_id, kind="pr",
            op_key=f"pr:{d.wf_id}", request={},
        )  # fmt: skip
        transitions.cas_op_tx(core, op, ("pending",), "succeeded", receipt=receipt)
        if publish is not None:
            transitions.cas_step_tx(core, publish.id, records.OPEN_STATES, "succeeded")
        transitions.set_status_tx(core, d.wf_id, "delivered", expect=("active",))
        core._set_task_status_tx(d.task_id, "done")
    return p


World.history_to = _t14_history_to  # type: ignore[attr-defined]
# end 031 Task 14


# 031 Task 14
# `await composed_pr(world, task_id, number=1)`: a composed task finished
# with its PR, as `finish(outcome="pr")` records it once the PR verified (the
# outcome and the PR), carried out by the real `finish.complete` (workflow
# `delivered`, task done, the intake's write-back kick). Its write-back is
# the PR milestone: a composed task records no approved plan id.
async def composed_pr(world: World, task_id: str, number: int = 1) -> str:
    from switchboard.compose import finish
    from switchboard.compose import records as compose_records

    url = f"https://github.com/octo/app/pull/{number}"
    core = world.core
    with core.tx():
        compose_records.update_tx(
            core, task_id, finished_outcome="pr", pr_url=url, pr_number=number
        )
    await finish.complete(world.engine, task_id)
    await world.settle()
    return url


async def _t14_linear_pr_opened(self: Any, task_id: str, number: int = 1) -> str:
    """LinearWorld: the composed task of a Linear issue opened its PR."""
    return await composed_pr(self.w, task_id, number)


LinearWorld.pr_opened = _t14_linear_pr_opened  # type: ignore[attr-defined]
# end 031 Task 14


# 031 Task 14
# `_t14_step_run(world, personas, step)`: a step run of the test kind
# (registered in the world's engine: `_t14_run_kind`) for the tests that
# drove a Deliver plan or build step run.
def _t14_run_kind(self: World) -> "RunKind":
    kind = self.engine._kinds.get("review_stack")
    if kind is None:
        kind = RunKind(self.engine)
        self.engine._kinds["review_stack"] = kind
    assert isinstance(kind, RunKind), "a world's step runs are the test kind's"
    return kind


async def _t14_step_run(self: World, personas: dict[str, str], step: str) -> Run:
    _t14_run_kind(self)
    _, wf, first = kind_wf(
        self, first_step="plan", title=f"routine {new_id('t')}", personas=personas
    )
    assert first is not None
    if step == "build":
        first = transitions.close_and_next(self.core, first, "succeeded", "build")
        assert first is not None
    await self.advance(wf)
    run = self.run_of(first)
    assert run is not None, f"step {first} has no run"
    return run


# end 031 Task 14


# 035 (roadmap 019)
# `with world.hold_kicks():` the engine's background kicks (the listener's
# `run_idle` -> `advance`) are recorded, not started; on exit they start, in
# order, and the caller `await world.settle()`s. A test that drives a step's
# reader by hand after `turn_finished` holds the kick that `run_idle` sends,
# or the kicked `advance` reads the same output at the same time.
@contextlib.contextmanager
def _hold_kicks(self: World) -> Iterator[list[str]]:
    held: list[str] = []
    real = self.engine.kick

    def record(wf_id: str) -> None:
        held.append(wf_id)

    self.engine.kick = record  # type: ignore[method-assign]
    try:
        yield held
    finally:
        del self.engine.kick  # the class's method again
        assert self.engine.kick == real
        for wf_id in held:
            self.engine.kick(wf_id)


World.hold_kicks = _hold_kicks  # type: ignore[attr-defined]
# end 035 (roadmap 019)
