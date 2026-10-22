"""M4R Task 7: operator hooks (M4R spec §9; the outside reviewer's H1-H4,
decisions R16-R19).

Hooks come from operator config only (H4, R16): workspace hooks from
`repos.yaml` (`RepoConfig.hooks`), event hooks from `switchboard.yaml`
(`Settings.hooks.events`). Nothing here reads a hook from a repo file, an
API body, an orchestrator tool or the database: callers pass the config.

- `WorkspaceHookRunner.run_phase` runs one phase's hooks in config order,
  each in the validation sandbox (`validation.runner_for`: on a server
  `check-worker hook`, on a laptop the daemon's bwrap or sandbox-exec
  runner), offline, with the task's build worktree as the writable root.
  `before_publish` runs on the candidate's check checkout instead, through
  `check-worker run`, so it sees exactly what will be pushed. The phase stops
  at the first fatal failure. A sandbox that is missing, fails its preflight
  or cannot start is `infra`: fatal whatever the hook's flag (spec §9.4).
  A hook gets no agent input: its argv is the operator's, its environment
  the sandbox's fixed one plus SB_HOOK_PHASE, SB_TASK_ID and SB_REPO.
- `EventHookPool` runs event hooks as the daemon user, from a command that
  `check_command` accepts (at load, where a refusal is logged, and again
  before every run), with a fixed environment and one JSON object of
  Switchboard-written facts on stdin, in a bounded pool of background tasks
  that never delays the caller (`fire` only queues).
- Every hook that ran, or was refused, leaves one `hook_runs` row and one
  `hook.ran` event in one Core transaction, on the event loop. A hook's
  output is builder-influenced (it runs repo code, or a script reading its
  own token): its tail goes to the row only (the dashboard shows it fenced),
  redacted and at most 4 KiB. Events carry facts, never output, and nothing
  here reaches Telegram.

Subprocesses and file checks run off the event loop (asyncio subprocesses,
`asyncio.to_thread`); SQLite stays on it.
"""

import asyncio
import contextlib
import inspect
import json
import logging
import os
import pwd
import signal
import stat as stat_mod
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from switchboard.activity import redact
from switchboard.config import DEFAULT_FATAL as DEFAULT_FATAL  # the plan's name
from switchboard.config import (
    HOOK_EVENTS,
    HOOK_PHASES,
    Config,
    EventHook,
    RepoConfig,
    WorkspaceHook,
    repo_full_access,  # fullaccess
)
from switchboard.core import workspace_env  # P1 Task 1
from switchboard.core.models import Task, agent_title
from switchboard.core.service import Core
from switchboard.core.store import new_id
from switchboard.workflow import validation

log = logging.getLogger(__name__)

OUTPUT_TAIL_MAX = 4 * 1024
# Event hooks: `env -i` plus these (spec §9.5); HOME is the daemon user's
# from the password database, never from the daemon's environment.
EVENT_PATH = "/usr/local/bin:/usr/bin:/bin"
EVENT_LANG = "C.UTF-8"
EVENT_CONCURRENCY = 4
EVENT_QUEUE_MAX = 256
# How long the lifespan waits for running event hooks at shutdown before
# killing them.
DRAIN_SECONDS = 5.0
# Agent-writable on every host, whatever the config says.
FIXED_FORBIDDEN = ("/tmp", "/var/tmp", "/dev/shm")
# The SB_* variables reach a workspace hook through its argv, not the
# runner's env: on a server sudo's env_reset and bubblewrap's --clearenv
# drop anything the daemon sets, and the wrapper takes no variables. The
# values are passed as positional arguments, never interpolated into the
# script, and the operator's argv follows them untouched (any argv[0], even
# one with '='). /bin/sh adds only its own bookkeeping (PWD, SHLVL, `_`), as
# it does for every validation command through SCRATCH_SH.
HOOK_ENV_SH = (
    'export SB_HOOK_PHASE="$1" SB_TASK_ID="$2" SB_REPO="$3"; shift 3; exec "$@"'
)
HOOK_PREFIX = ("/bin/sh", "-c", HOOK_ENV_SH, "sh")

HookResult = Literal["ok", "failed", "timeout", "refused", "infra"]


@dataclass(frozen=True)
class HookOutcome:
    hook: str
    phase: str  # a workspace phase, or "event:<event>"
    fatal: bool  # the hook's configured fatality (an infra outcome is fatal anyway)
    outcome: HookResult
    exit_code: int | None
    duration_ms: int
    output_tail: str  # redacted, at most OUTPUT_TAIL_MAX bytes; dashboard only
    hook_run_id: str = ""

    @property
    def is_fatal_failure(self) -> bool:
        """Stops the phase (and, for Task 11, fails the step): a fatal hook
        that did not pass, or any hook that could not run safely."""
        return self.outcome == "infra" or (self.fatal and self.outcome != "ok")


@dataclass(frozen=True)
class PhaseResult:
    outcomes: tuple[HookOutcome, ...] = ()

    @property
    def fatal_failure(self) -> HookOutcome | None:
        """The first failed fatal hook, or an infra one; None: go on."""
        return next((o for o in self.outcomes if o.is_fatal_failure), None)


def cap_tail(text: str, limit: int = OUTPUT_TAIL_MAX) -> str:
    """The end of `text` in at most `limit` UTF-8 bytes, from a line start
    when there is one (a single longer line keeps its end; a character cut
    in two is dropped). The text is already normalised and redacted."""
    data = text.encode()
    if len(data) <= limit:
        return text
    cut = data[-limit:]
    nl = cut.find(b"\n")
    if 0 <= nl < len(cut) - 1:
        cut = cut[nl + 1 :]
    return cut.decode("utf-8", errors="ignore")


def _ran(timed_out: bool, exit_code: int | None) -> HookResult:
    """A hook that ran: past its timeout, passed (exit 0) or failed."""
    if timed_out:
        return "timeout"
    return "ok" if exit_code == 0 else "failed"


def hook_command(
    hook: WorkspaceHook,
    *,
    task_id: str,
    repo: str,
    identity: workspace_env.WorkspaceIdentity | None = None,  # P1 Task 1
) -> validation.CommandSpec:
    """The CommandSpec a check runner runs for `hook`: never networked, its
    phase deciding the wrapper mode (`before_publish`: a check checkout).
    P1 Task 1: with an `identity`, its variables (SB_RUN_SLUG, SB_WORKTREE,
    ...) follow the SB_* ones in the argv prefix."""
    # P1 Task 1
    ident_prefix = (
        workspace_env.identity_argv_prefix(workspace_env.identity_env(identity))
        if identity is not None
        else []
    )
    # end P1 Task 1
    return validation.CommandSpec(
        name=hook.name,
        argv=(*HOOK_PREFIX, hook.phase, task_id, repo, *ident_prefix, *hook.run),
        cwd=hook.cwd,
        timeout=hook.timeout_seconds,
        required=hook.is_fatal,
        network=False,
        mode="check" if hook.phase == "before_publish" else "hook",
    )


def record_tx(
    core: Core,
    outcome: HookOutcome,
    *,
    task_id: str,
    workflow_id: str | None,
    step_id: str | None,
    run_id: str | None,
    started_at: str,
    finished_at: str,
    workspace_id: str | None = None,
) -> str:
    """One `hook_runs` row and its `hook.ran` event, inside the caller's
    `core.tx()`. The event carries facts only (never the output tail).
    Returns the row id (the outcome's, or a new one)."""
    hr_id = outcome.hook_run_id or new_id("hr")
    core.conn.execute(
        "INSERT INTO hook_runs (id, task_id, workflow_id, step_id, run_id, hook,"
        " phase, fatal, outcome, exit_code, duration_ms, output_tail, started_at,"
        " finished_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            hr_id,
            task_id,
            workflow_id,
            step_id,
            run_id,
            outcome.hook,
            outcome.phase,
            int(outcome.fatal),
            outcome.outcome,
            outcome.exit_code,
            outcome.duration_ms,
            outcome.output_tail,
            started_at,
            finished_at,
        ),
    )
    core._event(
        "task",
        task_id,
        "hook.ran",
        hook_run_id=hr_id,
        name=outcome.hook,
        phase=outcome.phase,
        outcome=outcome.outcome,
        fatal=outcome.fatal,
        exit_code=outcome.exit_code,
        workflow_id=workflow_id,
        step_id=step_id,
        run_id=run_id,
        workspace_id=workspace_id,
    )
    return hr_id


# --- workspace hooks ---------------------------------------------------------


class WorkspaceHookRunner:
    """Runs `repos.yaml` hooks in the validation sandbox (spec §9.3, §9.4).
    The caller holds the task's workspace reservation (Task 11), so no agent
    run is in the worktree while a hook runs."""

    def __init__(
        self,
        core: Core,
        config: Config,
        runner_for: Callable[[Config], validation.CheckRunner] = validation.runner_for,
        *,
        log_dir: Path | None = None,
        monotonic: Callable[[], float] = time.monotonic,
        # fullaccess: a full-access repo's hooks run through this one (None:
        # every repo through `runner_for`, as before)
        full_access_runner: Callable[[Config], validation.CheckRunner] | None = None,
    ) -> None:
        self.core = core
        self.config = config
        self._runner_for = runner_for
        self._full_access_runner = full_access_runner  # fullaccess
        # Full output logs, like validation's (the row keeps the tail only).
        self.log_dir = log_dir or config.settings.db_path.parent / "hooks"
        self.monotonic = monotonic
        self._runner: validation.CheckRunner | None = None
        self._runner_lock = asyncio.Lock()

    async def runner(self) -> validation.CheckRunner:
        """The sandbox runner, built once and off the event loop (the Linux
        runner asks `bwrap --version`)."""
        async with self._runner_lock:
            if self._runner is None:
                self._runner = await asyncio.to_thread(self._runner_for, self.config)
            return self._runner

    async def run_phase(
        self,
        *,
        task: Task | str,
        repo: RepoConfig | str,
        workspace: Path,
        phase: str,
        workflow_id: str | None,
        step_id: str | None,
        run_id: str | None,
        workspace_id: str | None = None,
    ) -> PhaseResult:
        """Run the hooks of `phase` for `repo` in `workspace` (the build
        worktree; `before_publish`: the check checkout), in config order,
        stopping at the first fatal failure. One `hook_runs` row and one
        `hook.ran` event per hook that ran. A repo without hooks for the
        phase records nothing and builds no runner."""
        if phase not in HOOK_PHASES:
            raise ValueError(
                f"unknown hook phase {phase!r}; one of {list(HOOK_PHASES)}"
            )
        repo_cfg = self.config.repo(repo) if isinstance(repo, str) else repo
        task_id = task if isinstance(task, str) else task.id
        hooks = [hk for hk in repo_cfg.hooks if hk.phase == phase]
        if not hooks:
            return PhaseResult()
        runner = await self.runner()
        # fullaccess: unsandboxed on a full-access repo
        if self._full_access_runner is not None and repo_full_access(
            self.config, repo_cfg.alias
        ):
            runner = self._full_access_runner(self.config)
        # end fullaccess
        outcomes: list[HookOutcome] = []
        for hook in hooks:
            outcome = await self._run_one(
                runner,
                hook,
                task_id=task_id,
                repo=repo_cfg.alias,
                workspace=workspace,
                workflow_id=workflow_id,
                step_id=step_id,
                run_id=run_id,
                workspace_id=workspace_id,
            )
            outcomes.append(outcome)
            if outcome.is_fatal_failure:
                break
        return PhaseResult(tuple(outcomes))

    async def _run_one(
        self,
        runner: validation.CheckRunner,
        hook: WorkspaceHook,
        *,
        task_id: str,
        repo: str,
        workspace: Path,
        workflow_id: str | None,
        step_id: str | None,
        run_id: str | None,
        workspace_id: str | None,
    ) -> HookOutcome:
        hr_id = new_id("hr")
        # P1 Task 1
        identity = workspace_env.identity_for(
            self.core,
            task_id,
            repo_root=self.config.repo(repo).path,
            worktree=workspace,
        )
        spec = hook_command(hook, task_id=task_id, repo=repo, identity=identity)
        # end P1 Task 1
        started_at = self.core.now()
        t0 = self.monotonic()
        # The validation preflight: the sandbox proves it works (server: the
        # wrapper's `hook` mode running /bin/true; an older wrapper refuses).
        reason = await validation.preflight(
            runner, workspace, spec, self.log_dir, hr_id
        )
        ran: validation.Ran | None = None
        if reason is None:
            try:
                launch = runner.launch(workspace, spec)
                ran = await validation.execute(
                    launch,
                    spec.timeout,
                    self.log_dir / f"{hr_id}.log",
                    monotonic=self.monotonic,
                )
            except validation.SandboxRefusal as exc:
                reason = str(exc)
            except OSError as exc:
                reason = f"the sandbox could not start: {exc}"
        result: HookResult
        if ran is None:
            result, code = "infra", None
            tail = cap_tail(redact(reason or "infra error"))
            duration = round((self.monotonic() - t0) * 1000)
        else:
            result = _ran(ran.timed_out, ran.exit_code)
            code, tail, duration = ran.exit_code, cap_tail(ran.tail), ran.duration_ms
        outcome = HookOutcome(
            hook.name, hook.phase, hook.is_fatal, result, code, duration, tail, hr_id
        )
        with self.core.tx():
            record_tx(
                self.core,
                outcome,
                task_id=task_id,
                workflow_id=workflow_id,
                step_id=step_id,
                run_id=run_id,
                started_at=started_at,
                finished_at=self.core.now(),
                workspace_id=workspace_id,
            )
        return outcome


# --- event hook commands -------------------------------------------------------


def forbidden_roots(
    config: Config, *, getpwnam: Callable[[str], Any] = pwd.getpwnam
) -> tuple[Path, ...]:
    """Where an agent can write, so where an event hook command may never be
    (spec §9.5, the M4S pin rule): the worktree root, every repo path, /tmp,
    /var/tmp, /dev/shm, the worker users' homes and every account dir. Each
    followed by its real path when that differs (/tmp -> /private/tmp)."""
    s = config.settings
    roots: list[Path] = [
        s.worktree_root,
        *(r.path for r in config.repos),
        *(Path(p) for p in FIXED_FORBIDDEN),
    ]
    for user in (s.worker_user, s.codex_worker_user):
        if user:
            with contextlib.suppress(KeyError):
                roots.append(Path(getpwnam(user).pw_dir))
    roots += [a.config_dir for a in config.accounts]
    return tuple(validation._deny_forms(roots))


def _mode_and_owner(st: Any, uid: int) -> str | None:
    if st.st_mode & (stat_mod.S_IWGRP | stat_mod.S_IWOTH):
        return "is group- or world-writable"
    if st.st_uid not in (0, uid):
        return "must be owned by root or the daemon user"
    return None


def check_command(
    path: Path,
    forbidden_roots: Sequence[Path],
    *,
    stat: Callable[[Any], Any] = os.stat,
    daemon_uid: int | None = None,
) -> str | None:
    """Why the event hook command `path` must not run, or None (spec §9.5):
    it must be absolute, outside every forbidden root (by its path and by
    its real path), a regular file, not group- or world-writable, owned by
    root or the daemon user, and so must every directory above it (else
    someone else could replace it). `stat` follows symlinks (tests inject
    one to simulate root ownership)."""
    uid = os.geteuid() if daemon_uid is None else daemon_uid
    given = Path(path)
    if not given.is_absolute():
        return "command must be an absolute path"
    lexical = Path(os.path.normpath(given))
    real = Path(os.path.realpath(lexical))
    roots = validation._deny_forms(list(forbidden_roots))
    for candidate in dict.fromkeys((lexical, real)):
        for root in roots:
            if candidate == root or root in candidate.parents:
                return f"command is under {root}, which agents can write"
    try:
        st = stat(real)
    except FileNotFoundError:
        return "command does not exist"
    except OSError:
        return "command cannot be read"
    if not stat_mod.S_ISREG(st.st_mode):
        return "command is not a regular file"
    if problem := _mode_and_owner(st, uid):
        return f"command {problem}"
    for parent in dict.fromkeys((*lexical.parents, *real.parents)):
        try:
            pst = stat(parent)
        except OSError:
            return f"{parent} cannot be read"
        if problem := _mode_and_owner(pst, uid):
            return f"{parent} {problem} (the command could be replaced)"
    return None


def event_hook_problems(
    config: Config,
    *,
    roots: Sequence[Path] | None = None,
    stat: Callable[[Any], Any] = os.stat,
    daemon_uid: int | None = None,
) -> list[tuple[str, str]]:
    """(hook name, refusal) for every configured event hook whose command
    `check_command` refuses: the load-time check (app.build logs them; the
    daemon still starts and each run is refused) and doctor's (Task 14)."""
    found = forbidden_roots(config) if roots is None else tuple(roots)
    problems = []
    for hook in config.settings.hooks.events:
        problem = check_command(hook.command, found, stat=stat, daemon_uid=daemon_uid)
        if problem is not None:
            problems.append((hook.name, problem))
    return problems


# --- event hooks -----------------------------------------------------------------


def _utc_z(stamp: str) -> str:
    dt = datetime.fromisoformat(stamp)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


@dataclass(frozen=True)
class EventFacts:
    """What an event hook is told: Switchboard-written fields only (spec
    §9.5). Build it with `for_task`, which takes the title from
    `agent_title` (a Linear title becomes `Linear issue ENG-1`). `cause` is
    a Switchboard identifier (a stall cause, a cap kind, an error kind),
    never agent text. `step_id` and `run_id` are for the `hook_runs` row and
    `on_fatal`; they are not in the payload."""

    task_id: str
    title: str
    repo: str | None = None
    workflow_id: str | None = None
    step: str | None = None  # the step's kind: plan, build, review, ...
    cause: str | None = None
    link: str | None = None
    at: str = ""
    step_id: str | None = None
    run_id: str | None = None

    def payload(self, event: str) -> dict[str, Any]:
        """The JSON object on the hook's stdin: always these nine keys."""
        return {
            "event": event,
            "task_id": self.task_id,
            "title": self.title,
            "repo": self.repo,
            "workflow_id": self.workflow_id,
            "step": self.step,
            "cause": self.cause,
            "link": self.link,
            "at": self.at,
        }

    @classmethod
    def for_task(
        cls,
        core: Core,
        config: Config,
        task: Task,
        *,
        workflow_id: str | None = None,
        step: str | None = None,
        step_id: str | None = None,
        run_id: str | None = None,
        cause: str | None = None,
        source: str | None = None,
    ) -> "EventFacts":
        from switchboard.channels.render import task_link

        return cls(
            task_id=task.id,
            title=agent_title(task, source),
            repo=task.repo,
            workflow_id=workflow_id,
            step=step,
            cause=cause,
            link=task_link(config.settings.base_url, task.id),
            at=_utc_z(core.now()),
            step_id=step_id,
            run_id=run_id,
        )


@dataclass(frozen=True)
class _Job:
    hook: EventHook
    event: str
    facts: EventFacts


def _daemon_home() -> str:
    try:
        return pwd.getpwuid(os.geteuid()).pw_dir or "/"
    except KeyError:
        return "/"


OnFatal = Callable[[EventFacts, HookOutcome], Any]


class EventHookPool:
    """`switchboard.yaml` event hooks (spec §9.5, R19), at most
    `concurrency` at once, in background tasks. `fire` only queues: it never
    blocks, waits or raises. A fatal hook that does not pass calls
    `on_fatal(facts, outcome)` (Task 11 wires it to the open step's
    `hook_failed` question; config allows `fatal` only on events of an open
    step). Call `fire` on the event loop."""

    def __init__(
        self,
        core: Core,
        config: Config,
        *,
        concurrency: int = EVENT_CONCURRENCY,
        roots: Callable[[Config], Sequence[Path]] = forbidden_roots,
        stat: Callable[[Any], Any] = os.stat,
        daemon_uid: int | None = None,
        monotonic: Callable[[], float] = time.monotonic,
        queue_max: int = EVENT_QUEUE_MAX,
        on_fatal: OnFatal | None = None,
    ) -> None:
        if concurrency < 1:
            raise ValueError("concurrency must be at least 1")
        self.core = core
        self.config = config
        self.concurrency = concurrency
        self.on_fatal = on_fatal
        self.monotonic = monotonic
        self._roots = roots
        self._stat = stat
        self._uid = os.geteuid() if daemon_uid is None else daemon_uid
        self._env = {"PATH": EVENT_PATH, "HOME": _daemon_home(), "LANG": EVENT_LANG}
        self._queue: asyncio.Queue[_Job] = asyncio.Queue(maxsize=queue_max)
        self._workers: list[asyncio.Task[None]] = []
        self._closed = False

    @property
    def started(self) -> bool:
        return bool(self._workers)

    @property
    def closed(self) -> bool:
        return self._closed

    def start(self) -> None:
        """Start the workers (the app's lifespan; needs a running loop)."""
        if self._closed or self._workers:
            return
        self._workers = [
            asyncio.create_task(self._work(), name=f"event-hook-{i}")
            for i in range(self.concurrency)
        ]

    def fire(self, event: str, facts: EventFacts) -> None:
        """Queue every hook configured for `event`. Never raises."""
        try:
            if event not in HOOK_EVENTS:
                log.warning("unknown hook event %r: nothing fired", event)
                return
            if self._closed:
                log.info("event hooks are stopped: %s not fired", event)
                return
            for hook in self.config.settings.hooks.events:
                if event not in hook.on:
                    continue
                try:
                    self._queue.put_nowait(_Job(hook, event, facts))
                except asyncio.QueueFull:
                    log.warning(
                        "event hook queue is full: %s for %s dropped", hook.name, event
                    )
        except Exception:
            log.exception("firing event hooks for %s failed", event)

    async def drain(self, timeout: float) -> None:
        """Wait up to `timeout` s for queued and running hooks, then stop the
        workers (a hook still running is killed with its process group).
        Hooks fired afterwards are dropped."""
        if self._workers:
            try:
                await asyncio.wait_for(self._queue.join(), timeout)
            except TimeoutError:
                log.warning(
                    "event hooks still running after %s s at shutdown; stopping them",
                    timeout,
                )
        self._closed = True
        workers, self._workers = self._workers, []
        for worker in workers:
            worker.cancel()
        await asyncio.gather(*workers, return_exceptions=True)
        dropped = 0
        while not self._queue.empty():
            self._queue.get_nowait()
            self._queue.task_done()
            dropped += 1
        if dropped:
            log.warning("%d event hook run(s) dropped at shutdown", dropped)

    async def _work(self) -> None:
        while True:
            job = await self._queue.get()
            try:
                await self._run(job)
            except Exception:
                log.exception("event hook %s could not be run", job.hook.name)
            finally:
                self._queue.task_done()

    def _problem(self, hook: EventHook, config: Config) -> str | None:
        return check_command(
            hook.command, self._roots(config), stat=self._stat, daemon_uid=self._uid
        )

    async def _run(self, job: _Job) -> None:
        hook, facts = job.hook, job.facts
        hr_id = new_id("hr")
        started_at = self.core.now()
        t0 = self.monotonic()
        # Checked before every run, off the loop, against a snapshot of the
        # repo list (reload_repos updates it in place on the loop).
        snapshot = self.config.model_copy(update={"repos": list(self.config.repos)})
        problem = await asyncio.to_thread(self._problem, hook, snapshot)
        result: HookResult
        code: int | None = None
        if problem is not None:
            result, tail = "refused", problem
        else:
            payload = json.dumps(facts.payload(job.event)).encode() + b"\n"
            try:
                code, timed_out, tail = await self._spawn(hook, payload)
            except OSError as exc:
                result, tail = "infra", f"the command could not start: {exc}"
            else:
                result = _ran(timed_out, code)
        outcome = HookOutcome(
            hook.name,
            f"event:{job.event}",
            hook.fatal,
            result,
            code,
            round((self.monotonic() - t0) * 1000),
            cap_tail(tail),
            hr_id,
        )
        with self.core.tx():
            record_tx(
                self.core,
                outcome,
                task_id=facts.task_id,
                workflow_id=facts.workflow_id,
                step_id=facts.step_id,
                run_id=facts.run_id,
                started_at=started_at,
                finished_at=self.core.now(),
            )
        if hook.fatal and result != "ok" and self.on_fatal is not None:
            try:
                answer = self.on_fatal(facts, outcome)
                if inspect.isawaitable(answer):
                    await answer
            except Exception:
                log.exception("on_fatal for event hook %s failed", hook.name)

    async def _spawn(
        self, hook: EventHook, payload: bytes
    ) -> tuple[int | None, bool, str]:
        """(exit code or None on timeout, timed out, normalised output tail).
        The process group is killed when the hook ends or times out, so
        nothing it started outlives it. Raises OSError if it cannot start."""
        proc = await asyncio.create_subprocess_exec(
            str(hook.command),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            env=dict(self._env),
            cwd="/",
            start_new_session=True,
        )
        tail = bytearray()
        total = 0

        async def pump() -> None:
            nonlocal total
            assert proc.stdout is not None
            while chunk := await proc.stdout.read(65536):
                total += len(chunk)
                tail.extend(chunk)
                del tail[: -validation.TAIL_BUFFER]

        reader = asyncio.create_task(pump())
        timed_out = False
        try:
            try:
                async with asyncio.timeout(hook.timeout_seconds):
                    assert proc.stdin is not None
                    with contextlib.suppress(BrokenPipeError, ConnectionResetError):
                        proc.stdin.write(payload)
                        await proc.stdin.drain()
                    proc.stdin.close()
                    await proc.wait()
            except TimeoutError:
                timed_out = True
            validation._killpg(proc.pid, signal.SIGKILL)
            await proc.wait()
        except BaseException:
            validation._killpg(proc.pid, signal.SIGKILL)
            raise
        finally:
            await asyncio.wait({reader}, timeout=5)
            reader.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await reader
        text = validation._tail_text(bytes(tail), total > len(tail))
        return (None if timed_out else proc.returncode), timed_out, text
