"""The headless eval instance (P3 Task 3; 008 draft §2 Option B).

`EvalInstance` is the real daemon (`app.build`: Core, RunManager, the
delivery engine and its listeners, recovery) run in-process from the
checkout under test, on its own state dir, with no HTTP server and three
boundaries swapped:

1. the remote: the repos are eval clones (`mirror.prepare_repo`) and
   `<state>/git/remote.gitconfig` maps `https://github.com/` onto the
   mirrors, which hold only `start_sha`'s ancestors;
2. GitHub: `LoginOnlyGh` answers `gh api user` and refuses everything
   else; `gh_cli` is a script that refuses and logs, for any call that
   does not go through the engine's runner;
3. publish: `engine.runners["publish"]` is `EvalCapture`.

The config is built from the live one: accounts, runtimes, budget (or the
eval's) and egress are kept. Its state dir, worktree root and gh dir are
the instance's; Telegram, Linear, the orchestrator, operator event hooks,
the PR watcher (and its judge, delta and merge hook), web auth and push
are off. The only intake source it adds is `EvalSource`. Its ports come
from `eval_port_range`, which never overlaps the live `port_range` (each
database sees only its own leases).

031 Task 12 (F21, B-R23): `workflow="b"` makes the instance compose: the
orchestrator on (the real `ClaudeBrain`, or the injected `brain_factory`)
with `compose.enabled` and `compose.intake` off, and no connectors (an eval
writes nothing to Linear or Notion); its cwd, attachments and mockups are
under the state dir like every other path. Its composed tasks' pushes, PR
and finish land in `compose.publish.CAPTURES[core]` (a `ComposeCapture` on
`capture_dir`). A Deliver instance is unchanged.

Ruling R5: evals run in laptop mode only for now (a live config with
`worker_user` or `codex_worker_user` is refused). Ruling R9: in laptop mode
Codex's sandbox has no read restriction, so the instance runs Claude
workers only: no `codex` runtime is registered (the Codex accounts stay in
the config, so their dirs stay in Claude's deny list) and the eval
database's Codex personas are switched to Claude. Laptop-mode Claude can
still read files outside the workspace that home confinement allows (a
live repo outside $HOME, the set itself); `eval_forbidden_paths` lists
what an eval must never touch, for the runner to flag a contaminated run.

Ways this could publish or touch live state, written down before the code:
1. a path left pointing at live state (db, worktrees, validation logs,
   graph saves, repos file): every one is set or cleared here;
2. a feature that talks to the world turned on by the live config
   (Telegram, Linear, orchestrator, hooks, PR watcher): each switched off;
3. a gh call that bypasses the engine's runner: `gh_cli` refuses;
4. a git remote call reaching github.com: the URL is rewritten to a local
   mirror before git resolves any host;
5. the instance left running after an error: `__aexit__` always runs the
   lifespan's teardown and closes the database (and a failing `build()`
   closes the database it opened);
6. a state dir that is, holds or sits inside live state (the live db's
   dir, the live worktree root, a live repo): refused before anything is
   written;
7. the eval leasing a port the live daemon leased: separate ranges.
"""

import json
import logging
import os
import stat
from collections.abc import Mapping, MutableMapping, Sequence
from datetime import datetime
from pathlib import Path
from typing import Any

from switchboard.config import BudgetSettings, Config, RepoConfig, Settings
from switchboard.core.github import CmdResult
from switchboard.core.store import iso
from switchboard.evals import mirror
from switchboard.evals.capture import EvalCapture
from switchboard.workflow import intake

log = logging.getLogger(__name__)

LAPTOP_ONLY = "evals run in laptop mode only for now"
LOGIN = "switchboard-eval"
LOGIN_ARGS = ["api", "user"]
REFUSED = "the eval instance never calls GitHub (only the login check)"
GH_REFUSED_SCRIPT = """#!/bin/sh
printf '%s\\n' "$*" >> "{log}"
echo "{msg}" >&2
exit 97
"""


class LoginOnlyGh:
    """The engine's gh runner in an eval: `gh api user` answers a fixed
    login; every other call is recorded, logged as an error and fails."""

    def __init__(self) -> None:
        self.calls: list[list[str]] = []

    async def __call__(
        self, argv: Sequence[str], env: Mapping[str, str], timeout: float
    ) -> CmdResult:
        args = [str(a) for a in argv[1:]]
        self.calls.append(args)
        if args == LOGIN_ARGS:
            return CmdResult(0, json.dumps({"login": LOGIN}), "")
        log.error("eval instance refused gh %s", " ".join(args)[:200])
        return CmdResult(1, "", REFUSED)


class EvalSource:
    """The eval instance's intake source: a task's brief, no write-back."""

    name = "eval"
    secret_envs: tuple[str, ...] = ()

    def secret_dirs(self, config: Config) -> tuple[Path, ...]:
        return ()

    def capture(
        self,
        *,
        title: str,
        repo: str,
        brief: str,
        now: datetime,
        external_ref: str | None = None,
    ) -> intake.Brief:
        at = iso(now)
        line = intake.BriefMessage(
            "eval", "user_to_orch", "eval", at, brief[: intake.MAX_CHARS]
        )
        return intake.Brief(
            source="eval",
            external_ref=external_ref,
            title=intake._title(title),
            request=brief[: intake.BODY_BUDGET],
            transcript=(line,),
            repo=repo,
            captured_at=at,
        )

    async def on_delivered(self, task: Any, receipt: dict) -> None:
        """Nothing: an eval delivery is captured, never announced."""


def _gh_refused(state_dir: Path) -> Path:
    bin_dir = state_dir / "bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    script = bin_dir / "gh-refused"
    script.write_text(
        GH_REFUSED_SCRIPT.format(log=state_dir / "gh-refused.log", msg=REFUSED)
    )
    script.chmod(stat.S_IRWXU)
    return script


def eval_config(
    live: Config,
    *,
    state_dir: Path,
    repos: list[RepoConfig],
    budget: BudgetSettings | None = None,
    workflow: str = "deliver",  # 031 Task 12
) -> Config:
    """The eval instance's Config, built from the live one (see the module
    docstring). Blocking: makes the instance's dirs."""
    state_dir = state_dir.absolute()
    gh_dir = state_dir / "gh"
    gh_dir.mkdir(parents=True, exist_ok=True)
    gh_dir.chmod(stat.S_IRWXU)
    s = live.settings
    data = s.model_dump()
    data.update(
        db_path=state_dir / "sb.db",
        # the eval leases from eval_port_range; the live range becomes its
        # "other" range, so the two stay apart in the eval's own validation
        port_range=s.eval_port_range,
        eval_port_range=s.port_range,
        worktree_root=state_dir / "worktrees",
        repos_file=None,
        gh_config_dir=gh_dir,
        gh_cli=_gh_refused(state_dir),
        telegram_chat_id=None,
        telegram_token_file=None,
        linear_config_dir=None,
        orchestrator_enabled=False,
        auth=None,
        push=None,
        hooks={**data["hooks"], "events": []},
        pr_watch={
            **data["pr_watch"],
            "enabled": False,
            "auto_watch_deliveries": False,
            "judge_enabled": False,
            "delta_enabled": False,
            "merge_next_enabled": False,
        },
        delivery={**data["delivery"], "validation_log_dir": None, "graph_saves": None},
        # P2b x P3 (ruling P3-R6): an eval instance never polls or comments on
        # GitHub issues, globally or per repo.
        github_issues={**data["github_issues"], "enabled": False},
        # end P2b x P3
        # P2c x P3: no helper agents in an eval run, so results stay
        # deterministic (the measured worker works alone).
        helpers={**data["helpers"], "enabled": False},
        # end P2c x P3
        # fullaccess: an eval instance never runs in full-access mode (its
        # agents and its validation keep the sandbox), so scores stay
        # comparable across hosts and over time
        full_access=False,
        # end fullaccess
        # skip permissions: not overridden (the operator's choice: eval runs
        # inherit `skip_permissions`, on by default), so scores from before
        # the switch are not comparable with scores under it
    )
    if budget is not None:
        data["budget"] = budget.model_dump()
    # 031 Task 12: B composes; nothing of it talks to the world
    if workflow == "b":
        data.update(
            orchestrator_enabled=True,
            compose={**data["compose"], "enabled": True, "intake": False},
            connectors={**data["connectors"], "claude": [], "codex": []},
        )
    # end 031 Task 12
    settings = Settings.model_validate(data)
    # P2b x P3
    # fullaccess: full_access too (a repo's own `true` would beat the global)
    repos = [
        r.model_copy(update={"github_issues": False, "full_access": False})
        for r in repos
    ]
    # end P2b x P3
    return Config(settings=settings, accounts=list(live.accounts), repos=list(repos))


def _inside(path: Path, root: Path) -> bool:
    return path == root or root in path.parents


def state_dir_problem(live: Config, state_dir: Path) -> str | None:
    """Why `state_dir` may not hold an eval instance (None: it may)."""
    state_dir = state_dir.resolve()
    s = live.settings
    live_state = s.db_path.resolve().parent
    if _inside(live_state, state_dir):
        return f"the eval state dir {state_dir} holds the live database"
    worktree_root = s.worktree_root.resolve()
    if _inside(state_dir, worktree_root):
        return f"the eval state dir {state_dir} is inside the live worktree root"
    for repo in live.repos:
        path = repo.path.resolve()
        if _inside(state_dir, path) or _inside(path, state_dir):
            return (
                f"the eval state dir {state_dir} is inside or holds the live repo "
                f"{repo.alias} ({path})"
            )
    return None


def claude_only_personas(core: Any) -> list[str]:
    """Ruling R9: every Codex persona of the eval database switched to Claude
    (runtime default model, no preferred accounts); the names switched."""
    from switchboard.core import persona_store

    switched = []
    for p in persona_store.list_personas(core):
        if p.runtime == "codex":
            persona_store.patch_persona(
                core,
                p.id,
                {"runtime": "claude", "model": None, "effort": None,
                 "preferred_accounts": []},
            )  # fmt: skip
            switched.append(p.name)
    return switched


class EvalInstance:
    """`async with EvalInstance(live, state_dir=..., repos=[...]) as inst:`
    the daemon runs headless until the block ends. `repos` come from
    `mirror.prepare_repo(..., state_dir)` (same state dir); `accept_dirs`
    are the hidden overlays of the tasks it runs (for
    `eval_forbidden_paths`). The keyword boundaries after `accept_dirs` are
    `app.build`'s (tests inject fakes; None: the real ones). An injected
    `codex` runtime is dropped (R9)."""

    def __init__(
        self,
        config: Config,
        *,
        state_dir: Path,
        repos: list[RepoConfig],
        budget: BudgetSettings | None = None,
        accept_dirs: Sequence[Path] = (),
        runtimes: dict[str, Any] | None = None,
        check_runner: Any | None = None,
        monotonic: Any | None = None,
        process_probe: Any | None = None,
        environ: MutableMapping[str, str] | None = None,
        # 031 Task 12
        workflow: str = "deliver",
        brain_factory: Any | None = None,
        # end 031 Task 12
    ) -> None:
        self.live = config
        self.workflow = workflow  # 031 Task 12
        self._turns = 0  # 031 Task 12: orchestrator turns running
        self.state_dir = state_dir.absolute()
        self.repos = repos
        self.budget = budget
        self.accept_dirs = [Path(d).absolute() for d in accept_dirs]
        self._runtimes = runtimes
        self._build = {
            "check_runner": check_runner,
            "monotonic": monotonic,
            "process_probe": process_probe,
            "environ": os.environ if environ is None else environ,
        }
        # 031 Task 12: B's orchestrator; None builds the real ClaudeBrain
        if brain_factory is not None:
            self._build["brain_factory"] = brain_factory
        # end 031 Task 12
        self.gh = LoginOnlyGh()
        self.source = EvalSource()
        self.capture_dir = self.state_dir / "captures"
        self.config: Config | None = None
        self.app: Any = None
        self.manager: Any = None
        self.core: Any = None
        self.engine: Any = None
        self.switched_personas: list[str] = []
        self._lifespan: Any = None

    def _claude_runtimes(self, config: Config) -> dict[str, Any]:
        """R9: Claude only. Production builds the Claude runtime here (and
        the health prober build() would have made), never Codex's."""
        if self._runtimes is not None:
            return {k: v for k, v in self._runtimes.items() if k != "codex"}
        from switchboard.core.account_health import AccountProber
        from switchboard.runtimes.claude import ClaudeRuntime

        self._build["prober"] = AccountProber(config)
        return {"claude": ClaudeRuntime.for_config(config)}

    async def __aenter__(self) -> "EvalInstance":
        from switchboard.app import build

        s = self.live.settings
        if s.worker_user or s.codex_worker_user:
            raise ValueError(f"{LAPTOP_ONLY} (worker_user is set)")
        if problem := state_dir_problem(self.live, self.state_dir):
            raise ValueError(problem)
        self.config = eval_config(
            self.live, state_dir=self.state_dir, repos=self.repos, budget=self.budget,
            workflow=self.workflow,  # 031 Task 12
        )  # fmt: skip
        mirror.write_remote_gitconfig(self.state_dir)
        opened: list[Any] = []
        try:
            self.app, self.manager = build(
                self.config,
                self._claude_runtimes(self.config),
                gh_runner=self.gh,
                on_core=opened.append,
                **self._build,
            )
        except BaseException:
            for core in opened:
                core.conn.close()
            raise
        self.core = self.manager.core
        self.engine = self.app.state.engine
        self.engine.runners["publish"] = EvalCapture(self.engine, self.capture_dir)
        # 031 Task 12: B's publishes are captured too (F21), and its
        # orchestrator's turns are counted (`orchestrator_busy`)
        if self.workflow == "b":
            from switchboard.compose import publish

            publish.CAPTURES[self.core] = publish.ComposeCapture(self.capture_dir)
            self._count_turns(self.app.state.orchestrator)
        # end 031 Task 12
        try:
            self.switched_personas = claude_only_personas(self.core)
        except BaseException:
            self.core.conn.close()
            raise
        intake.register_source(self.source)
        self._lifespan = self.app.router.lifespan_context(self.app)
        try:
            await self._lifespan.__aenter__()
        except BaseException:
            intake.unregister_source(self.source)
            self.core.conn.close()
            raise
        return self

    async def __aexit__(self, *exc: Any) -> None:
        try:
            await self._lifespan.__aexit__(*exc)
        finally:
            intake.unregister_source(self.source)
            self.core.conn.close()

    async def admit(
        self,
        *,
        title: str,
        repo: str,
        brief: str,
        external_ref: str | None = None,
        personas: intake.DeliveryPersonas | None = None,
    ) -> intake.Admitted:
        """A delivery from an eval task's brief, admitted and started."""
        captured = self.source.capture(
            title=title,
            repo=repo,
            brief=brief,
            now=self.core.clock(),
            external_ref=external_ref,
        )
        return await intake.admit_delivery(
            self.engine,
            captured,
            personas=personas or intake.DeliveryPersonas(),
            admitted_by="operator",
            via="eval",
            start=True,
        )

    # 031 Task 12
    def _count_turns(self, orchestrator: Any) -> None:
        """Wrap the orchestrator's `handle` (one wake's whole turn) so the
        instance knows when a turn runs."""
        inner = orchestrator.handle

        async def handle(event: Any) -> None:
            self._turns += 1
            try:
                await inner(event)
            finally:
                self._turns -= 1

        orchestrator.handle = handle

    def orchestrator_busy(self) -> bool:
        """A turn of the orchestrator runs, or a wake waits for one. The eval
        operator answers only between turns, as the operator reading a
        question would: an answer inside the turn that asked it would end
        that turn with nothing open."""
        orchestrator = self.app.state.orchestrator
        return self._turns > 0 or not orchestrator.queue.empty()

    async def admit_composed(
        self,
        *,
        title: str,
        repo: str,
        brief: str,
        external_ref: str | None = None,
    ) -> Any:
        """A composed task from an eval task's brief (B-R3: the eval
        operator started it), not started: `wake_composed` composes it."""
        from switchboard.compose import admit

        captured = self.source.capture(
            title=title,
            repo=repo,
            brief=brief,
            now=self.core.clock(),
            external_ref=external_ref,
        )
        assert self.config is not None
        return admit.admit_composed(
            self.core, self.config, title=title, repo=repo, goal=brief,
            started_by="operator", origin="eval", brief=captured, via="eval",
        )  # fmt: skip

    async def wake_composed(self, task_id: str, brief: str) -> str:
        """The one operator message that composes the task, recorded and
        handed to the orchestrator as the chat's messages are; its id."""
        text = f"Compose task {task_id}: {brief}"
        row = self.core.record_message("user_to_orch", "eval", text)
        await self.app.state.orchestrator.user_message(text, row.id)
        return row.id

    # end 031 Task 12


def eval_forbidden_paths(instance: EvalInstance) -> list[Path]:
    """What an eval run must never reference (R9): the live repos, the live
    state dir and worktree root, and the tasks' hidden `accept/` dirs, each
    with its resolved form when that differs. The runner (Task 5) flags a
    run whose events or tool calls name one of them as contaminated."""
    s = instance.live.settings
    paths = [
        *(r.path for r in instance.live.repos),
        s.db_path.parent,
        s.worktree_root,
        *instance.accept_dirs,
    ]
    out: list[Path] = []
    for p in paths:
        a = Path(p).absolute()
        out += [a] if a.resolve() == a else [a, a.resolve()]
    return list(dict.fromkeys(out))
