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
are off. The only intake source it adds is `EvalSource`.

Ways this could publish or touch live state, written down before the code:
1. a path left pointing at live state (db, worktrees, validation logs,
   graph saves, repos file): every one is set or cleared here;
2. a feature that talks to the world turned on by the live config
   (Telegram, Linear, orchestrator, hooks, PR watcher): each switched off;
3. a gh call that bypasses the engine's runner: `gh_cli` refuses;
4. a git remote call reaching github.com: the URL is rewritten to a local
   mirror before git resolves any host;
5. the instance left running after an error: `__aexit__` always runs the
   lifespan's teardown and closes the database.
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
    )
    if budget is not None:
        data["budget"] = budget.model_dump()
    settings = Settings.model_validate(data)
    return Config(settings=settings, accounts=list(live.accounts), repos=list(repos))


class EvalInstance:
    """`async with EvalInstance(live, state_dir=..., repos=[...]) as inst:`
    the daemon runs headless until the block ends. `repos` come from
    `mirror.prepare_repo(..., state_dir)` (same state dir). The keyword
    boundaries after `budget` are `app.build`'s (tests inject fakes; None:
    the real ones)."""

    def __init__(
        self,
        config: Config,
        *,
        state_dir: Path,
        repos: list[RepoConfig],
        budget: BudgetSettings | None = None,
        runtimes: dict[str, Any] | None = None,
        check_runner: Any | None = None,
        monotonic: Any | None = None,
        process_probe: Any | None = None,
        environ: MutableMapping[str, str] | None = None,
    ) -> None:
        self.live = config
        self.state_dir = state_dir.absolute()
        self.repos = repos
        self.budget = budget
        self._build = {
            "runtimes": runtimes,
            "check_runner": check_runner,
            "monotonic": monotonic,
            "process_probe": process_probe,
            "environ": os.environ if environ is None else environ,
        }
        self.gh = LoginOnlyGh()
        self.source = EvalSource()
        self.capture_dir = self.state_dir / "captures"
        self.config: Config | None = None
        self.app: Any = None
        self.manager: Any = None
        self.core: Any = None
        self.engine: Any = None
        self._lifespan: Any = None

    async def __aenter__(self) -> "EvalInstance":
        from switchboard.app import build

        live_db = self.live.settings.db_path.absolute()
        if self.state_dir in (live_db.parent, *live_db.parents):
            raise ValueError(
                f"the eval state dir {self.state_dir} holds the live database"
            )
        self.config = eval_config(
            self.live, state_dir=self.state_dir, repos=self.repos, budget=self.budget
        )
        mirror.write_remote_gitconfig(self.state_dir)
        self.app, self.manager = build(self.config, gh_runner=self.gh, **self._build)
        self.core = self.manager.core
        self.engine = self.app.state.engine
        self.engine.runners["publish"] = EvalCapture(self.engine, self.capture_dir)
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
