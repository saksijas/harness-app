"""The M4 end-to-end harness (Task 18; Tasks 20-23 append helpers at the end).

What is real: the daemon from `app.build()` inside `TestClient` (its lifespan,
the tick, the orchestrator loop, the Telegram channel and the delivery engine
run on the client's portal event loop), Core and SQLite, RunManager, the
delivery engine with its agent and Core steps, git worktrees, the fetch and
push code paths, the HTTP API. What is fake, only at external boundaries:

- the agent runtimes: `FakeRuntime` for `claude` and (by default) `codex`;
  `codex_runtime="app_server"` runs the real `CodexRuntime` against the
  scripted app-server (`tests/fakes/fake_codex_app_server.py`) behind a
  `codex` executable on PATH. Agents act only when the test says so
  (`Agents`), never from a background task, so ordering is deterministic;
- the orchestrator's model: `ScriptedBrain`, calling the real orchestrator
  tools;
- GitHub: a bare repo `remotes/octo/app.git` reached ONLY through
  Switchboard's own `<state>/git/remote.gitconfig`, whose `insteadOf` maps
  `https://github.com/` onto `remotes/` (remote calls use `gitops.remote_auth`,
  never the daemon's global config: the temp HOME's `.gitconfig` maps
  `https://github.com/` onto a decoy that does not exist, so a remote call
  that read it would fail); the daemon's clone has no `origin` (renamed
  `unused`), so nothing can reach the remote through it;
- `gh`: `tests/fakes/fake_gh.py` copied first on PATH, its state in
  `<tmp>/ghdir/fake_state.json` with `FAKE_GH_REMOTES` (PR heads read live
  from the bare remote); the state survives `World.restart()`;
- the validation sandbox: `DirectCheckRunner` (and `validation.sandbox_problem`
  answers None, so admission does not depend on bwrap/sandbox-exec on the
  test host);
- the Telegram Bot API: `tests.telegram_fakes.FakeApi` (one instance for the
  whole test: Telegram's state outlives a daemon restart);
- clocks: `Clock` is every Core's default clock; `Tick` is the engine's
  monotonic clock (1 s per read).

Determinism rules (enforced here):
- commits (the seed and `Agents.build`) use a fixed author and
  `GIT_AUTHOR_DATE`/`GIT_COMMITTER_DATE` from `Clock`, so SHAs are stable;
- durations come from `Tick`; the clock advances only when a test says so;
- receipts' `runner` is `DirectCheckRunner.describe()` (no host names);
- validation output tails reach an artifact only through `normalise_tail`;
- every id (`<prefix>_<12 hex>`), SHA and digest in an artifact is aliased in
  order of first appearance (`t1`, `wf1`, `st1`, ..., `sha1`, `dig1`), the
  temp dir is `<tmp>`; times are never written; Telegram texts are reduced to
  their first line and URLs.

Artifacts: `World.record(step, **facts)` adds a transcript entry,
`World.write_artifact(name)` writes `tests/e2e/artifacts/<name>.e2e.json`,
compared with the committed file unless `SWITCHBOARD_UPDATE_ARTIFACTS=1`.

Later tasks append helpers at the END of this file only, each in its own
fenced block (`# M4 Task <n>` ... `# end M4 Task <n>`), as module functions
or by assigning methods to `World` / `Agents`.
"""

import asyncio
import dataclasses
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Literal

import yaml
from fastapi.testclient import TestClient

from switchboard import app as app_module
from switchboard.app import build
from switchboard.channels import render
from switchboard.config import Config, load_config
from switchboard.core.models import Run
from switchboard.core.service import Core
from switchboard.orchestrator.agent import RETRY_NOTE, BrainReply
from switchboard.orchestrator.tools import OrchestratorTools
from switchboard.runtimes.fake import FakeRuntime
from switchboard.workflow import intake, outputs, records
from switchboard.workflow import validation as validation_mod
from tests.e2e.test_m1_flow import H, Transcript
from tests.fakes.check_runner import DirectCheckRunner
from tests.fakes.fake_codex import SERVER
from tests.telegram_fakes import CHAT, FakeApi

ARTIFACTS = Path(__file__).parent / "artifacts"
FAKE_GH = Path(__file__).parent.parent / "fakes" / "fake_gh.py"
T0 = datetime(2026, 10, 5, 9, 0, tzinfo=UTC)
BASE_URL = "https://box.ts.net"
SLUG = "octo/app"
AUTHOR = {"GIT_AUTHOR_NAME": "Agent", "GIT_AUTHOR_EMAIL": "agent@example.com"}
COMMITTER = {"GIT_COMMITTER_NAME": "Agent", "GIT_COMMITTER_EMAIL": "agent@example.com"}
SEED_TEST = "def test_ok():\n    assert True\n"
DEFAULT_ACCOUNTS = ("claude-a", "claude-b", "codex-a")


class Clock:
    """The injected wall clock: every Core's default clock."""

    def __init__(self, at: datetime = T0) -> None:
        self.now = at

    def __call__(self) -> datetime:
        return self.now

    def advance(self, delta: timedelta) -> None:
        self.now += delta

    def git_date(self) -> str:
        return self.now.strftime("%Y-%m-%dT%H:%M:%S+0000")


class Tick:
    """The engine's monotonic clock: one second per read."""

    def __init__(self, start: float = 1000.0) -> None:
        self.value = start

    def __call__(self) -> float:
        self.value += 1.0
        return self.value


def git_env(clock: Clock | None = None) -> dict[str, str]:
    """The environment of a test-side git call: no global or system config,
    and (with a clock) a fixed author, committer and date."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
    if clock is not None:
        env.update(AUTHOR, **COMMITTER)
        env.update(
            GIT_AUTHOR_DATE=clock.git_date(), GIT_COMMITTER_DATE=clock.git_date()
        )
    return env


def git(*args: str, cwd: Path, clock: Clock | None = None, check: bool = True) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        env=git_env(clock),
        check=False,
    )
    if check and proc.returncode != 0:
        raise AssertionError(f"git {' '.join(args)} failed: {proc.stderr.strip()}")
    return proc.stdout.strip()


def commit_files(cwd: Path, files: dict[str, str], message: str, clock: Clock) -> str:
    """Write `files` under `cwd`, commit them with the fixed author and the
    clock's date, and return the new HEAD."""
    for name, text in files.items():
        path = cwd / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    git("add", "-A", "--", *files, cwd=cwd)
    git("commit", "-q", "-m", message, cwd=cwd, clock=clock)
    return git("rev-parse", "HEAD", cwd=cwd)


def global_config_ls_remote(slug: str = SLUG) -> int:
    """`git ls-remote https://github.com/<slug>.git` as a plain git call
    that reads the global config (the temp HOME's decoy): its exit code. A
    non-zero code proves the decoy is in force, so the daemon's successful
    remote calls did not go through the global config."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env["GIT_TERMINAL_PROMPT"] = "0"
    return subprocess.run(
        ["git", "ls-remote", f"https://github.com/{slug}.git"],
        capture_output=True,
        env=env,
        check=False,
        timeout=30,
    ).returncode


# --- artifacts -------------------------------------------------------------------

_DURATIONS = [
    re.compile(r"\b\d+m\d+(?:\.\d+)?s\b"),  # 1m21s
    re.compile(r"\bin \d+(?:\.\d+)?s\b"),  # in 0.12s
    re.compile(r"\b\d+(?:\.\d+)? ?(?:seconds|secs|sec|ms|s)\b"),  # 1.03 seconds
]
_HEX_ADDR = re.compile(r"\b0x[0-9a-fA-F]+\b")
_HEADER = re.compile(r"^(?:rootdir|platform|cachedir|plugins|configfile): .*$", re.M)


def normalise_tail(text: str, tmp: Path | None = None) -> str:
    """An output tail as an artifact may hold it: temp paths, durations, hex
    addresses and pytest's header lines replaced by fixed tokens."""
    if tmp is not None:
        for p in {str(tmp.resolve()), str(tmp)}:
            text = text.replace(p, "<tmp>")
    text = _HEADER.sub("<header>", text)
    text = _HEX_ADDR.sub("<addr>", text)
    for pattern in _DURATIONS:
        text = pattern.sub("<duration>", text)
    return text


_DIGEST = re.compile(r"sha256:[0-9a-f]{64}")
_SHA = re.compile(r"\b[0-9a-f]{40}\b")
_ID = re.compile(r"\b([a-z]{1,4})_([0-9a-f]{12})\b")


class Aliases:
    """Every id, SHA and digest in a value, aliased in order of first
    appearance: `<prefix><n>` per id prefix, `sha<n>`, `dig<n>`."""

    def __init__(self, transcript: Transcript) -> None:
        self.tr = transcript
        self.seen: dict[str, str] = {}
        self.counts: dict[str, int] = {}

    def _name(self, real: str, prefix: str) -> None:
        if real in self.seen:
            return
        self.counts[prefix] = self.counts.get(prefix, 0) + 1
        self.seen[real] = f"{prefix}{self.counts[prefix]}"
        self.tr.alias(real, self.seen[real])

    def scan(self, value: Any) -> None:
        text = json.dumps(value, default=str)  # insertion order: first appearance
        for m in _DIGEST.finditer(text):
            self._name(m[0], "dig")
        for m in _SHA.finditer(text):
            self._name(m[0], "sha")
        for m in _ID.finditer(text):
            self._name(m[0], m[1])


def first_line_and_urls(text: str, buttons: Any = None) -> list[str]:
    urls = re.findall(r"https?://\S+", text)
    for row in buttons or []:
        for b in row:
            if isinstance(b, dict) and b.get("url"):
                urls.append(b["url"])
    head = text.splitlines()[0] if text else ""
    return [head, *dict.fromkeys(urls)]


# --- the orchestrator's model ----------------------------------------------------


class ScriptedBrain:
    """The orchestrator's model: reacts to wake prompts by calling the real
    orchestrator tools. A `[user_message]` wake whose text contains
    `deliver:` calls `open_task` (031 Task 14: was Task 16's
    `create_delivery`); a `routine_question`
    wake answers or escalates per `script["routine"]` (`{substring:
    ("answer", text) | ("escalate", note)}`); anything else does nothing.
    A tool this branch does not have yet is recorded as an error, never
    raised. Created per daemon by `World` (its records live on the World)."""

    def __init__(self, tools: OrchestratorTools, world: "World") -> None:
        self.tools = tools
        self.w = world

    @property
    def prompts(self) -> list[str]:
        return self.w.brain_prompts

    @property
    def tool_calls(self) -> list[dict[str, Any]]:
        return self.w.brain_calls

    async def call(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        fn = getattr(self.tools, name, None)
        if fn is None:
            result: dict[str, Any] = {
                "content": [{"type": "text", "text": f"no tool {name} (not built)"}],
                "is_error": True,
            }
        else:
            result = await fn(args)
        self.w.brain_calls.append(
            {
                "tool": name,
                "args": args,
                "result": result["content"][0]["text"],
                "is_error": result.get("is_error", False),
            }
        )
        return result

    # orchestrator failover: the account each wake ran on, and the session
    # id this brain answers with (a UUID where a scenario copies the file).
    account: str | None = None
    session_id = "orch-session-1"

    def use_account(self, config_dir: Path, keep_env: Any = ()) -> None:
        self.account = config_dir.name

    async def open(self, session_id: str | None) -> None:
        return None

    async def close(self) -> None:
        return None

    async def ask(self, prompt: str) -> BrainReply:
        self.w.brain_prompts.append(prompt)
        self.w.brain_accounts.append(self.account)
        # limit failover: `brain_script["limited"]` = {alias: CLI text}; a
        # turn on that account ends on its usage limit
        limited = self.w.brain_script.get("limited", {})
        if self.account in limited:
            return BrainReply(self.session_id, True, limited[self.account], True)
        event = prompt.removeprefix(RETRY_NOTE)
        head = event.split("\n\nStatus snapshot:\n", 1)[0]
        if head.startswith("[user_message]") and "deliver:" in head:
            request = head.split("deliver:", 1)[1].strip()
            # attachments Task 4: the wake's file list is not the request.
            request = request.split("\n\nAttachments (", 1)[0]
            # 031 Task 14: open_task (create_delivery went with Deliver; a
            # world with compose off gets its refusal, recorded)
            await self.call(
                "open_task",
                {"title": request[:80], "repo": "app", "goal": request or "deliver"},
            )
        elif head.startswith("[routine_question]"):
            await _t23_routine(self, head)  # orchestrator first: one script
        # Orchestrator repo tools: `brain_script["user"]` = {substring:
        # (tool, args)} calls that tool in a user-message wake naming it.
        if head.startswith("[user_message]"):
            for needle, (tool, args) in self.w.brain_script.get("user", {}).items():
                if needle in head:
                    await self.call(tool, args)
        # end Orchestrator repo tools
        return BrainReply(self.session_id, False, "")

    async def call_in_wake(self, kind: str, tool: str, args: dict[str, Any]) -> Any:
        """Run one tool as if inside a wake of `kind`. Needs Task 16's wake
        context on OrchestratorTools (`in_wake(kind)`, a context manager)."""
        in_wake = getattr(self.tools, "in_wake", None)
        if in_wake is None:
            raise NotImplementedError("call_in_wake needs Task 16's WakeContext")
        # M4 final security review (M4): a user wake with no message id
        # starts nothing, so a user_message wake here names a stand-in id
        # (it is not in the messages table; only create_delivery's duplicate
        # guard would read it, and no scenario calls that in a user wake).
        msg = "m_harness_user_wake" if kind == "user_message" else None
        with in_wake(kind, msg):
            return await self.call(tool, args)


# --- the world -------------------------------------------------------------------


def _script(path: Path, body: str) -> None:
    path.write_text(body)
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


CODEX_EXE = """#!{py}
import runpy, sys
sys.argv = [{server!r}]
runpy.run_path({server!r}, run_name="__main__")
"""


class World:
    """One daemon's world on disk (see the module docstring)."""

    improve_enabled = False  # P5a Task 9: ImproveWorld turns it on
    # Pair Task 3: the Telegram burst window (attention.BURST_SECONDS). A
    # world's clock moves only when its test says so, so a burst would hold
    # every later interrupt of a task forever: off unless a world turns it
    # on (tests/e2e/test_attention_telegram.py).
    attention_burst_seconds = 0
    # end Pair Task 3
    # fullaccess accounts: the account fallback is on by default in code;
    # these worlds pin it off (the strict waits they were written against);
    # test_account_fallback's world turns it on
    account_fallback = False
    # end fullaccess accounts
    # mockups Task 1: the SVG/HTML rasteriser Telegram uses (an external
    # boundary: a real browser). None: the daemon's own (ChromeRenderer when a
    # browser is found); tests/e2e/test_mockups.py sets a fake.
    mockup_renderer: Any = None
    # end mockups Task 1
    # orchestrator first: a manual run's decision and failure questions wait
    # for the orchestrator while it is up. A world about the operator's own
    # cards for them turns this off (the daemon without an orchestrator
    # wired): they reach the operator at once, as before. Held questions are
    # tests/e2e/test_orch_first_questions.py's.
    orchestrator_first = True
    # end orchestrator first

    def __init__(
        self,
        tmp_path: Path,
        monkeypatch: Any,
        *,
        accounts: tuple[str, ...] = DEFAULT_ACCOUNTS,
        validation: list[dict] | None = None,
        publish_draft: bool = False,
        codex_runtime: Literal["fake", "app_server"] = "fake",
        orchestrator: bool = True,
        delivery: dict | None = None,
        # M5 Task 10
        executor: str | None = None,
        crash: Any = None,
        # end M5 Task 10
    ) -> None:
        # M5 Task 10: the executor this world's daemon runs deliveries with
        # (the keyword, else delivery["executor"], else the environment, else
        # python) and the crash arm of `m5_harness` (None: no crash).
        self.executor: str = (
            executor
            or (delivery or {}).get("executor")
            or os.environ.get("SWITCHBOARD_E2E_EXECUTOR")
            or "python"
        )
        self.crash: Any = crash
        self._m5_mp = monkeypatch
        self._m5_kicks_off = False
        self._m5_engine_patches: list[Callable[[], None]] = []
        self._m5_facts: dict | None = None
        self._m5_companioned = False
        if crash is not None:
            from tests.e2e import m5_harness

            m5_harness.attach(self, crash)
        # end M5 Task 10
        self.tmp = tmp_path
        self.clock = Clock()
        self.tick = Tick()
        self.codex_runtime = codex_runtime
        self.check_runner: Any = DirectCheckRunner()
        self.telegram = FakeApi()
        self.client: TestClient | None = None
        self.manager: Any = None
        self.runtimes: dict[str, Any] = {}
        self.brain: ScriptedBrain | None = None
        self.brain_prompts: list[str] = []
        self.brain_accounts: list[str | None] = []  # orchestrator failover
        self.brain_calls: list[dict[str, Any]] = []
        self.brain_script: dict[str, Any] = {}
        self.wf_id: str | None = None
        self.transcript = Transcript(tmp_path)
        self.aliases = Aliases(self.transcript)
        self.transcript.alias(str(tmp_path.resolve()), "<tmp>")

        monkeypatch.setattr(Core.__init__, "__defaults__", (self.clock,))
        # Pair Task 3
        from switchboard import attention

        monkeypatch.setattr(attention, "BURST_SECONDS", self.attention_burst_seconds)
        # end Pair Task 3
        monkeypatch.setattr(app_module, "TICK_SECONDS", 0.05)
        # The validation sandbox is an external boundary: DirectCheckRunner
        # stands in for it, so the host's bwrap / sandbox-exec never decides
        # admission.
        monkeypatch.setattr(validation_mod, "sandbox_problem", lambda *a, **k: None)

        bin_dir, home = tmp_path / "bin", tmp_path / "home"
        self.gh_dir, self.state = tmp_path / "ghdir", tmp_path / "state"
        self.cfg = tmp_path / "cfg"
        for d in (bin_dir, home, self.gh_dir, self.state, self.cfg):
            d.mkdir()
        self.gh_dir.chmod(0o700)
        # The decoy: a remote call that read the daemon's global config would
        # go here (and fail). Only remote.gitconfig may map github.com.
        (home / ".gitconfig").write_text(
            f'[url "file://{tmp_path}/decoy/"]\n\tinsteadOf = https://github.com/\n'
        )
        monkeypatch.setenv("HOME", str(home))
        monkeypatch.setenv("TZ", "UTC")
        monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
        for k in ("GIT_CONFIG_GLOBAL", "GIT_CONFIG_SYSTEM", "GIT_CONFIG_NOSYSTEM"):
            monkeypatch.delenv(k, raising=False)
        shutil.copy(FAKE_GH, bin_dir / "gh")
        (bin_dir / "gh").chmod(0o755)
        if codex_runtime == "app_server":
            _script(
                bin_dir / "codex",
                CODEX_EXE.format(py=sys.executable, server=str(SERVER)),
            )

        # The "GitHub" remote with one seed commit (a tiny test suite).
        src, self.remotes = tmp_path / "src", tmp_path / "remotes"
        self.bare = self.remotes / "octo" / "app.git"
        src.mkdir()
        git("init", "-q", "-b", "main", cwd=src)
        self.seed_sha = commit_files(
            src,
            {"README.md": "app\n", "tests/test_ok.py": SEED_TEST},
            "seed",
            self.clock,
        )
        self.bare.parent.mkdir(parents=True)
        git("clone", "-q", "--bare", str(src), str(self.bare), cwd=tmp_path)
        self.src = src
        # The daemon's clone: its origin renamed away, so only the explicit
        # https://github.com/ URL (+ remote.gitconfig insteadOf) reaches it.
        self.repo_path = tmp_path / "repos" / "app"
        self.repo_path.parent.mkdir()
        git("clone", "-q", str(self.bare), str(self.repo_path), cwd=tmp_path)
        git("remote", "rename", "origin", "unused", cwd=self.repo_path)
        git(
            "remote", "set-url", "unused", str(tmp_path / "nowhere"), cwd=self.repo_path
        )

        state = {
            "login": "sb-bot",
            "prs": [],
            "next": 1,
            "fail": {},
            "calls": [],
            "branch_heads": {},
            "FAKE_GH_REMOTES": str(self.remotes),
        }
        (self.gh_dir / "fake_state.json").write_text(json.dumps(state))

        acc_root = tmp_path / "accounts"
        for alias in accounts:
            (acc_root / alias).mkdir(parents=True)
        cmds = validation
        if cmds is None:
            cmds = [
                {
                    "name": "unit",
                    "run": [sys.executable, "-m", "pytest", "-q", "-p",
                            "no:cacheprovider", "tests"],
                }
            ]  # fmt: skip
        settings: dict[str, Any] = {
            "db_path": str(self.state / "sb.db"),
            "worktree_root": str(tmp_path / "worktrees"),
            "tailscale_login": "me@example.com",
            "max_concurrent_runs": 4,
            "stall_minutes": 100000,
            "repos_file": str(self.cfg / "repos.yaml"),
            "gh_config_dir": str(self.gh_dir),
            "dashboard_dir": str(tmp_path / "no-dashboard"),
            "telegram_chat_id": CHAT,
            "web_base_url": BASE_URL,
            "orchestrator_enabled": orchestrator,
            # P5a Task 9: no improvement job (a real browser capture, model
            # calls) runs in a world that is not about them.
            "improve": {"enabled": self.improve_enabled},
            # end P5a Task 9
            # Pair Task 20: yolo is on by default in code; these worlds pin
            # the operator's permission questions (test_yolo_everywhere and
            # edit_repo(yolo=True) turn it back on)
            "yolo": False,
            # end Pair Task 20
            # fullaccess: full access is on by default in code; these worlds
            # pin the floor (fa_harness.FullAccessWorld takes the pin out)
            "full_access": False,
            # end fullaccess
            # skip permissions: on by default in code; these worlds pin the
            # guarded path (test_skip_permissions takes the pin out)
            "skip_permissions": False,
            # end skip permissions
            "account_fallback": self.account_fallback,  # fullaccess accounts
            # 031 Task 14: compose is on by default on a laptop; these worlds
            # pin it off (ComposeWorld turns it on)
            "compose": {"enabled": False},
            # end 031 Task 14
            "delivery": {
                "max_correction_cycles": 5,
                **(delivery or {}),
                # M5 Task 10
                "executor": self.executor,
                # end M5 Task 10
            },
        }
        (self.cfg / "switchboard.yaml").write_text(yaml.safe_dump(settings))
        (self.cfg / "accounts.yaml").write_text(
            yaml.safe_dump(
                {
                    "accounts": [
                        {
                            "alias": a,
                            "provider": a.split("-")[0],
                            "config_dir": str(acc_root / a),
                        }
                        for a in accounts
                    ]
                }
            )
        )
        repo_entry: dict[str, Any] = {
            "alias": "app",
            "path": str(self.repo_path),
            "github": SLUG,
            "validation": {"commands": cmds},
            "publish": {"draft": publish_draft},
        }
        (self.cfg / "repos.yaml").write_text(yaml.safe_dump({"repos": [repo_entry]}))
        # Switchboard's own remote gitconfig carries the "GitHub" insteadOf.
        git_dir = self.state / "git"
        git_dir.mkdir(mode=0o700)
        cfg_path = git_dir / "remote.gitconfig"
        cfg_path.write_text(
            f'[url "file://{self.remotes}/"]\n\tinsteadOf = https://github.com/\n'
        )
        cfg_path.chmod(0o600)

    # --- the daemon ------------------------------------------------------------

    def _runtimes(self, config: Config) -> dict[str, Any]:
        rts: dict[str, Any] = {"claude": FakeRuntime()}
        if self.codex_runtime == "app_server":
            from switchboard.runtimes.codex import CodexRuntime

            rts["codex"] = CodexRuntime.for_config(config)
        else:
            rts["codex"] = FakeRuntime()
        return rts

    def start(self) -> TestClient:
        """Build the daemon on this world's config and enter its lifespan."""
        assert self.client is None, "already started"
        self.config = load_config(self.cfg)
        self.runtimes = self._runtimes(self.config)

        def brain_factory(tools: OrchestratorTools) -> ScriptedBrain:
            self.brain = ScriptedBrain(tools, self)
            return self.brain

        # M5 Task 10
        from tests.e2e import m5_harness

        m5_kwargs = m5_harness.build_kwargs(self)
        # end M5 Task 10
        app, manager = build(
            self.config,
            self.runtimes,
            telegram_api=self.telegram,
            brain_factory=brain_factory,
            environ={},
            telegram_min_interval=0.0,
            check_runner=self.check_runner,
            monotonic=self.tick,
            mockup_renderer=self.mockup_renderer,  # mockups Task 1
            # M5 Task 10
            **m5_kwargs,
            # end M5 Task 10
        )
        self.app, self.manager = app, manager
        if not self.orchestrator_first:  # orchestrator first
            manager.orchestrator_first = None
        self.core: Core = manager.core
        self.engine = app.state.engine
        # M5 Task 10: the world registry, the kick switch and the per-engine
        # crash hooks, before the lifespan's `recover` kicks anything.
        m5_harness.started(self)
        # end M5 Task 10
        polls = len(self.telegram.offsets)
        client = TestClient(app)
        client.__enter__()
        self.client = client
        # The Telegram reader's first poll stamps its heartbeat (kv
        # `notify.telegram.poll_ok_at`, 086 T7) on its own task; a loaded
        # machine could land it in the middle of a scenario's "this read
        # wrote no rows" check. A second get_updates call means the first
        # poll, and its stamp, are done: the world starts quiet.
        if getattr(app.state, "telegram", None) is not None:
            self.wait(
                lambda: len(self.telegram.offsets) >= polls + 2,
                "the Telegram reader's first poll",
            )
        return client

    def stop(self) -> None:
        if self.client is None:
            return
        client, self.client = self.client, None
        client.__exit__(None, None, None)
        self.core.conn.close()

    def restart(self) -> TestClient:
        """The daemon restarted: a new app (and new runtimes) on the same
        state dir and config."""
        self.stop()
        return self.start()

    # --- the event loop -------------------------------------------------------

    def call(self, fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
        """Run `fn` (sync or async) on the daemon's event loop and return
        its result: every Core read and write stays on that loop."""
        assert self.client is not None, "the daemon is not running"

        async def run() -> Any:
            out = fn(*args, **kwargs)
            if asyncio.iscoroutine(out):
                out = await out
            return out

        return self.client.portal.call(run)

    def settle(self) -> None:
        """Every piece of work the engine kicked has finished."""
        self.call(self.engine.settle)

    def wait(self, predicate: Callable[[], Any], what: str, seconds: float = 10) -> Any:
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            if value := predicate():
                return value
            time.sleep(0.02)
        raise AssertionError(f"timed out waiting for {what}")

    # --- acting ---------------------------------------------------------------

    def api(self, method: str, path: str, json: Any = None) -> Any:
        assert self.client is not None
        return self.client.request(method, path, headers=H, json=json)

    def chat(self, text: str) -> str:
        """The operator writes in the dashboard chat; returns the recorded
        message id."""
        before = len(self.brain_prompts)
        r = self.api("POST", "/api/chat", json={"text": text})
        assert r.status_code == 202, r.text
        msg = self.call(
            lambda: self.core.conn.execute(
                "SELECT id FROM messages WHERE direction = 'user_to_orch'"
                " ORDER BY rowid DESC LIMIT 1"
            ).fetchone()
        )
        self.wait(lambda: len(self.brain_prompts) > before, "the orchestrator's wake")
        return msg["id"]

    def _admitted(self, got: intake.Admitted) -> str:
        self.wf_id = got.workflow_id
        if got.error is not None:
            raise AssertionError(f"admitted but not started: {got.error}")
        self.settle()
        return got.task.id

    def admit(self, title: str, body: str, **personas: str) -> str:
        """A dashboard-form delivery (Task 12's surface), started; the task id."""

        async def go() -> intake.Admitted:
            brief = intake.FormSource().capture(
                title=title, repo="app", body=body, now=self.core.clock()
            )
            return await intake.admit_delivery(
                self.engine,
                brief,
                personas=intake.DeliveryPersonas(**personas),
                admitted_by="operator",
                via="api",
                start=True,
            )

        return self._admitted(self.call(go))

    def admit_conversation(
        self,
        title: str,
        request: str,
        from_message_id: str | None,
        **personas: str,
    ) -> str:
        """A delivery from the chat (what Task 16's `create_delivery` does in
        a user wake), started; the task id."""

        async def go() -> intake.Admitted:
            brief = intake.ConversationSource().capture(
                self.core,
                title=title,
                repo="app",
                request=request,
                from_message_id=from_message_id,
                now=self.core.clock(),
            )
            return await intake.admit_delivery(
                self.engine,
                brief,
                personas=intake.DeliveryPersonas(**personas),
                admitted_by="orchestrator",
                via="orchestrator",
                start=True,
                message_id=from_message_id,
            )

        return self._admitted(self.call(go))

    def answer(self, qid: str, answer: dict, via: str = "api") -> Any:
        """Answer a question as the operator: through the HTTP API (the
        response), or `via="core"` straight through RunManager."""
        if via == "api":
            r = self.api(
                "POST", f"/api/questions/{qid}/answer", json={"answer": answer}
            )
            self.settle()
            return r
        out = self.call(self.manager.answer, qid, answer, via="api")
        self.settle()
        return out

    # --- reading --------------------------------------------------------------

    def _wf(self) -> str:
        if self.wf_id is None:
            row = self.call(
                lambda: self.core.conn.execute(
                    "SELECT id FROM workflows ORDER BY rowid DESC LIMIT 1"
                ).fetchone()
            )
            if row is None:
                raise AssertionError("no delivery yet")
            self.wf_id = row["id"]
        return self.wf_id

    def workflow(self) -> dict:
        return dataclasses.asdict(
            self.call(records.get_workflow, self.core, self._wf())
        )

    def brief(self) -> dict:
        wf = self.workflow()
        src = self.call(records.task_source, self.core, wf["task_id"])
        assert src is not None, "the delivery has no brief"
        return src.brief

    def steps(self) -> list[dict]:
        return [
            dataclasses.asdict(s)
            for s in self.call(records.steps_of, self.core, self._wf())
        ]

    def step(
        self, kind: str, state: str | None = None, purpose: str | None = None
    ) -> dict | None:
        """The latest step of `kind` (in `state`, with `purpose`), or None."""
        found = [
            s
            for s in self.steps()
            if s["kind"] == kind
            and (state is None or s["state"] == state)
            and (purpose is None or s["purpose"] == purpose)
        ]
        return found[-1] if found else None

    def run_of(self, step: dict | str) -> dict | None:
        sid = step if isinstance(step, str) else step["id"]
        run = self.call(records.run_for_step, self.core, sid)
        return None if run is None else dataclasses.asdict(run)

    def question(self) -> dict | None:
        """The delivery's pending workflow question, as the API shows it."""
        q = self.call(records.pending_question, self.core, self._wf())
        if q is None:
            return None
        return self.api("GET", f"/api/questions/{q.id}").json()

    def first_line(self, question: dict) -> str:
        """The first line of the question's Telegram rendering."""
        q = self.call(self.core.get_question, question["id"])
        task = self.call(self.core.get_task, self.workflow()["task_id"])
        return render.render_workflow_question(q, task, BASE_URL).text.splitlines()[0]

    def telegram_texts(self) -> list[str]:
        """The first line of every Telegram message sent so far."""
        return [m["text"].splitlines()[0] for m in self.telegram.sent]

    def task_by_title(self, title: str) -> dict:
        row = self.call(
            lambda: self.core.conn.execute(
                "SELECT id FROM tasks WHERE title = ? ORDER BY rowid DESC LIMIT 1",
                (title,),
            ).fetchone()
        )
        assert row is not None, f"no task {title!r}"
        return self.api("GET", f"/api/tasks/{row['id']}").json()

    def fake(self, runtime: str) -> FakeRuntime:
        rt = self.runtimes[runtime]
        assert isinstance(rt, FakeRuntime), f"{runtime} is not a FakeRuntime here"
        return rt

    def gh_state(self) -> dict:
        return json.loads((self.gh_dir / "fake_state.json").read_text())

    def set_gh(self, **over: Any) -> None:
        state = self.gh_state()
        state.update(over)
        (self.gh_dir / "fake_state.json").write_text(json.dumps(state))

    def prs(self) -> list[dict]:
        return list(self.gh_state()["prs"])

    def remote_sha(self, branch: str) -> str | None:
        out = git(
            "--git-dir", str(self.bare), "rev-parse", "--verify", "-q",
            f"refs/heads/{branch}", cwd=self.tmp, check=False,
        )  # fmt: skip
        return out or None

    def snapshot(self) -> dict:
        """The facts every M4 artifact records (aliasing happens on record)."""
        core, wf_id = self.core, self._wf()

        def read() -> dict:
            wf = records.get_workflow(core, wf_id)
            cands = records.candidates_of(core, wf_id)
            vals = [v for c in cands for v in records.validations_of(core, c.id)]
            receipts = [r for v in vals for r in records.receipts_of(core, v.id)]
            verdicts = [v for c in cands for v in records.verdicts_of(core, c.id)]
            return {
                "workflow": wf.status,
                "steps": [
                    [s.seq, s.kind, s.purpose, s.state]
                    for s in records.steps_of(core, wf_id)
                ],
                "candidates": [[c.seq, c.status, c.head_sha] for c in cands],
                "validations": [[v.attempt, v.status, v.evidence_digest] for v in vals],
                "receipts": [
                    [
                        r.name,
                        r.status,
                        r.exit_code,
                        normalise_tail(r.output_tail or "", self.tmp),
                    ]
                    for r in receipts
                ],
                "verdicts": [[v.verdict, v.status] for v in verdicts],
                "ops": [
                    [o.kind, o.state, o.attempts] for o in records.ops_of(core, wf_id)
                ],
                "cycles": [wf.cycles_used, wf.cycle_cap],
            }

        snap = self.call(read)
        snap["prs"] = [
            [p["number"], p["isDraft"], p["headRefOid"], p["author"]["login"]]
            for p in self.prs()
        ]
        snap["telegram"] = [
            first_line_and_urls(m["text"], m.get("buttons")) for m in self.telegram.sent
        ]
        return snap

    def record(self, step: str, **facts: Any) -> None:
        """One transcript entry; its ids, SHAs and digests are aliased in
        order of first appearance."""
        self.aliases.scan(facts)
        self.transcript.add(step, **facts)

    def write_artifact(self, name: str) -> None:
        path = ARTIFACTS / f"{name}.e2e.json"
        rendered = json.dumps(self.transcript.steps, sort_keys=True, indent=2) + "\n"
        if os.environ.get("SWITCHBOARD_UPDATE_ARTIFACTS") == "1":
            path.write_text(rendered)
        assert path.exists(), f"{path} missing: run with SWITCHBOARD_UPDATE_ARTIFACTS=1"
        assert rendered == path.read_text(), (
            f"{name} differs from the committed artifact"
        )


# --- scripted agents -------------------------------------------------------------


class Agents:
    """Drives the agent step runs (FakeRuntime) when the test says so: it
    writes their output files under `.switchboard/out/<step_id>/` in the
    step's workspace, commits for builds, and ends turns. `run` is a run
    dict (`World.run_of`) or a `Run`."""

    def __init__(self, world: World) -> None:
        self.w = world

    @staticmethod
    def _rid(run: dict | Run) -> tuple[str, str]:
        if isinstance(run, Run):
            return run.id, str(run.step_id)
        return run["id"], str(run["step_id"])

    def workspace(self, run: dict | Run) -> Path:
        _, sid = self._rid(run)
        step = self.w.call(records.get_step, self.w.core, sid)
        assert step.workspace_id, f"step {sid} has no workspace"
        ws = self.w.call(records.get_workspace, self.w.core, step.workspace_id)
        return Path(ws.path)

    def write(self, run: dict | Run, name: str, content: str | bytes | dict) -> Path:
        _, sid = self._rid(run)
        path = self.workspace(run) / outputs.out_dir_rel(sid) / name
        path.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(content, dict):
            content = json.dumps(content)
        if isinstance(content, str):
            content = content.encode()
        path.write_bytes(content)
        return path

    def plan(
        self,
        run: dict | Run,
        *,
        criteria: tuple[str, ...] | list[str] = ("POST /queue answers 409",),
        md: str = "# Plan\n\n1. Change the route.\n2. Test it.\n",
        summary: str = "Make POST /queue answer 409 for a locked task.",
        risks: tuple[str, ...] | list[str] = (),
    ) -> None:
        _, sid = self._rid(run)
        self.write(
            run,
            "plan.json",
            {
                "schema": "switchboard.plan/1",
                "step_id": sid,
                "plan_file": "plan.md",
                "summary_plain": summary,
                "acceptance_criteria": list(criteria),
                "risks": list(risks),
                "open_decisions": [],
            },
        )
        self.write(run, "plan.md", md)

    def build(
        self,
        run: dict | Run,
        *,
        files: dict[str, str],
        message: str,
        addressed: list[dict] | None = None,
        blockers: tuple[str, ...] | list[str] = (),
        summary: str = "Built the change and its test.",
    ) -> str:
        """Commit `files` in the build worktree (fixed author, clock date),
        write build.json; returns the new HEAD."""
        _, sid = self._rid(run)
        head = commit_files(self.workspace(run), files, message, self.w.clock)
        self.write(
            run,
            "build.json",
            {
                "schema": "switchboard.build/1",
                "step_id": sid,
                "summary_plain": summary,
                "claimed_head_sha": head,
                "tests_run": [],
                "addressed": addressed or [],
                "blockers": list(blockers),
            },
        )
        return head

    def review(
        self,
        run: dict | Run,
        *,
        verdict: str = "approved",
        packets: tuple[dict, ...] | list[dict] = (),
        resolved: tuple[dict, ...] | list[dict] = (),
        binding_override: dict | None = None,
        summary: str = "Reviewed against the plan.",
    ) -> dict:
        """verdict.json echoing the binding the step's input carries (the
        values the prompt carried), with `binding_override` applied."""
        _, sid = self._rid(run)
        step = self.w.call(records.get_step, self.w.core, sid)
        binding = dict(step.input["binding"])
        body = {
            "schema": "switchboard.verdict/1",
            "step_id": sid,
            "repository": binding["repository"],
            "branch": binding["branch"],
            "reviewed_sha": binding["reviewed_sha"],
            "base_sha": binding["base_sha"],
            "evidence_digest": binding["evidence_digest"],
            "verdict": verdict,
            "summary_plain": summary,
            "contract_checks": [],
            "packets": list(packets),
            "resolved": list(resolved),
            "notes": [],
        }
        body.update(binding_override or {})
        self.write(run, "verdict.json", body)
        return body

    def bad_output(self, run: dict | Run) -> None:
        """An output file that is not JSON (rejected with a follow-up)."""
        _, sid = self._rid(run)
        step = self.w.call(records.get_step, self.w.core, sid)
        name = {"plan": "plan.json", "build": "build.json", "review": "verdict.json"}
        self.write(run, name[step.kind], "not json {")

    def finish(self, run: dict | Run, summary: str = "done") -> None:
        """The run's turn ends (`turn_finished` on the daemon's loop); the
        engine's kicked work is then settled."""
        rid, _ = self._rid(run)
        self.w.call(self.w.manager.turn_finished, rid, summary)
        self.w.settle()


# M4 Task 20
_ESCAPED_ID = re.compile(r"\b([a-z]{1,4})\\_([0-9a-f]{12})\b")
_PLAN_SHA = re.compile(r"\bsha256 [0-9a-f]{16}\b")


def pr_body_lines(text: str) -> list[str]:
    """A PR body as an artifact may hold it: Markdown-escaped ids
    (`t\\_<hex>`) unescaped so `World.record` aliases them, and the test
    interpreter's path (it appears in a validation command's argv) replaced
    by `<python>`; the plan's short sha256 (`sha256 <16 hex>`, a hash of a
    plan output that names its random step id) becomes `sha256 <plan>`.
    Everything else is kept verbatim, line by line."""
    text = _ESCAPED_ID.sub(r"\1_\2", text)
    text = _PLAN_SHA.sub("sha256 <plan>", text)
    text = text.replace(sys.executable, "<python>")
    return text.splitlines()


# end M4 Task 20


# M4 Task 21
QUEUE_PY = '''def queue_status(locked: bool) -> int:
    """POST /queue on a runtime-locked task answers 409."""
    return 409 if locked else 202
'''
QUEUE_TEST = """from core.queue import queue_status


def test_locked_task_is_409():
    assert queue_status(True) == 409
    assert queue_status(False) == 202
"""
CHANGE = {"core/queue.py": QUEUE_PY, "tests/test_queue.py": QUEUE_TEST}


def packet(
    pid: str,
    file: str | None,
    lines: tuple[int, int] | None,
    summary: str,
    *,
    regression_of: str | None = None,
    severity: str = "Important",
) -> dict:
    """One schema-valid review packet (`p<n>`) on `file` at `lines`."""
    return {
        "id": pid,
        "severity": severity,
        "file": file,
        "line_start": lines[0] if lines else None,
        "line_end": lines[1] if lines else None,
        "regression_of": regression_of,
        "evidence": f"{file or 'core/queue.py'}: {summary}",
        "acceptance_criterion": f"{summary} no longer holds",
        "required_correction": f"fix: {summary}",
        "required_tests": ["python -m pytest -q tests"],
        "summary_plain": summary,
    }


def open_run(
    w: World, kind: str, seen: set[str], seconds: float = 60
) -> tuple[dict, dict]:
    """The next running `kind` step whose id is not in `seen` (added to it),
    and its run row."""

    def find() -> dict | None:
        for s in reversed(w.steps()):
            if (
                s["kind"] == kind
                and s["state"] == "running"
                and s["run_id"]
                and s["id"] not in seen
            ):
                return s
        return None

    step = w.wait(find, f"a new {kind} run", seconds)
    seen.add(step["id"])
    run = w.wait(lambda: w.run_of(step), f"the {kind} run row")
    return step, run


def to_build(
    w: World, a: Agents, seen: set[str], title: str = "Queue answers 409"
) -> tuple[dict, dict]:
    """A dashboard-form delivery through plan and gate (approved): the first
    build step and its run."""
    w.admit(title, "Make POST /queue on a runtime-locked task answer 409.")
    _, prun = open_run(w, "plan", seen)
    a.plan(prun)
    a.finish(prun)
    gate = w.wait(w.question, "the plan gate")
    r = w.answer(gate["id"], {"action": "approve"})
    assert r.status_code == 200, r.text
    return open_run(w, "build", seen)


def rejected_problems(w: World, step_id: str) -> list[list[str]]:
    """The problems of every rejected output of a step, oldest first."""
    rows = w.call(
        lambda: w.core.conn.execute(
            "SELECT problems_json FROM step_outputs WHERE step_id = ?"
            " AND status = 'rejected' ORDER BY created_at, rowid",
            (step_id,),
        ).fetchall()
    )
    return [json.loads(r["problems_json"]) for r in rows]


def wf_events(w: World, kind: str) -> list[dict]:
    """The delivery's workflow events of `kind`, oldest first."""
    wf = w._wf()
    return [e for e in w.call(w.core.events_for, "workflow", wf) if e["kind"] == kind]


# end M4 Task 21


# M4 Task 22
T22_QUEUE_PY = '''def queue_status(locked: bool) -> int:
    """POST /queue on a runtime-locked task answers 409."""
    return 409 if locked else 202
'''
T22_QUEUE_TEST = """from core.queue import queue_status


def test_locked_task_is_409():
    assert queue_status(True) == 409
    assert queue_status(False) == 202
"""
T22_SNAPSHOT_KEYS = (
    "steps",
    "candidates",
    "validations",
    "verdicts",
    "ops",
    "prs",
    "telegram",
    "cycles",
)


class Crash(BaseException):
    """The daemon dying at this point (a test-only stand-in for a kill): a
    BaseException, so no `except Exception` on the way turns it into an
    "internal" failure question the way a real crash never would."""


def admit_to_build(w: World, a: Agents, title: str) -> dict:
    """A dashboard delivery admitted, planned, its gate approved; returns
    {task, gate, build_step, build_run} with the build run started (no
    commit yet)."""
    tid = w.admit(title, f"Make POST /queue answer 409 ({title}).")
    plan = w.wait(lambda: w.step("plan", "running"), "the plan run")
    prun = w.wait(lambda: w.run_of(plan), "the plan run row")
    a.plan(prun, criteria=["POST /queue answers 409 for a locked task"])
    a.finish(prun)
    gate = w.wait(w.question, "the plan gate")
    assert gate["body"]["gate"] == "plan"
    r = w.answer(gate["id"], {"action": "approve"})
    assert r.status_code == 200, r.text
    build = w.wait(lambda: w.step("build", "running"), "the build run")
    brun = w.wait(lambda: w.run_of(build), "the build run row")
    return {"task": tid, "gate": gate, "build_step": build, "build_run": brun}


def commit_build(a: Agents, brun: dict) -> str:
    """The builder commits the change and its test and writes build.json."""
    return a.build(
        brun,
        files={"core/queue.py": T22_QUEUE_PY, "tests/test_queue.py": T22_QUEUE_TEST},
        message="queue: 409 for a runtime-locked task",
    )


def end_turn(w: World, run: dict) -> None:
    """`turn_finished` without settling the engine (a Core step it kicks may
    be meant to block)."""
    w.call(w.manager.turn_finished, run["id"], "done")


def admit_to_review(w: World, a: Agents, title: str) -> dict:
    """`admit_to_build`, then the build committed and its turn ended, up to
    the review run (freeze and validation passed); adds head, review_step,
    review_run."""
    f = admit_to_build(w, a, title)
    f["head"] = commit_build(a, f["build_run"])
    a.finish(f["build_run"])
    review = w.wait(lambda: w.step("review", "running"), "the review run", 60)
    f["review_step"] = review
    f["review_run"] = w.wait(lambda: w.run_of(review), "the review run row")
    return f


def stop_while_blocked(w: World, release: Callable[[], None]) -> None:
    """Stop the daemon while a worker thread of its loop is blocked (a
    patched git call): the lifespan's teardown runs (the engine stops and
    its kicked work is cancelled), then `release` unblocks the thread so the
    loop's executor can shut down. Nothing the released thread returns is
    used: its awaiting task was cancelled."""
    import threading

    engine = w.engine
    stopper = threading.Thread(target=w.stop, name="t22-stop")
    stopper.start()
    w.wait(lambda: engine._stopped, "the engine to stop", 30)
    release()
    stopper.join(60)
    assert not stopper.is_alive(), "the daemon did not stop"


def gh_calls(w: World, *prefix: str) -> list[list[str]]:
    """The fake gh's recorded argv lists starting with `prefix`."""
    n = len(prefix)
    return [c for c in w.gh_state()["calls"] if list(c[:n]) == list(prefix)]


def enable_bare_reflog(w: World) -> None:
    git("--git-dir", str(w.bare), "config", "core.logAllRefUpdates", "always",
        cwd=w.tmp)  # fmt: skip


def bare_reflog(w: World, branch: str) -> list[str]:
    """The bare remote's reflog of `branch`, newest first (needs
    `enable_bare_reflog` before the first update)."""
    out = git(
        "--git-dir", str(w.bare), "reflog", "show", "--format=%H",
        f"refs/heads/{branch}", cwd=w.tmp, check=False,
    )  # fmt: skip
    return [line for line in out.splitlines() if line]


def notices(w: World) -> list[dict]:
    """Every Core notice row for Telegram (not question rows), oldest first."""
    rows = w.call(
        lambda: w.core.conn.execute(
            "SELECT id, text, external_id FROM messages WHERE direction ="
            " 'core_to_user' AND channel = 'telegram' AND question_id IS NULL"
            " ORDER BY rowid"
        ).fetchall()
    )
    return [
        {
            "id": r["id"],
            "text": r["text"].splitlines()[0],
            "sent": r["external_id"] is not None,
        }
        for r in rows
    ]


def write_world_artifact(w: World, name: str, world: str) -> None:
    """One world's transcript under `worlds.<world>` of
    `artifacts/<name>.e2e.json`: written with SWITCHBOARD_UPDATE_ARTIFACTS=1
    (the other worlds' entries kept), otherwise compared with the committed
    entry. Each scenario test owns one world, so each runs on its own."""
    path = ARTIFACTS / f"{name}.e2e.json"
    steps = json.loads(json.dumps(w.transcript.steps))
    if os.environ.get("SWITCHBOARD_UPDATE_ARTIFACTS") == "1":
        data = json.loads(path.read_text()) if path.exists() else {"worlds": {}}
        data.setdefault("worlds", {})[world] = steps
        path.write_text(json.dumps(data, sort_keys=True, indent=2) + "\n")
    assert path.exists(), f"{path} missing: run with SWITCHBOARD_UPDATE_ARTIFACTS=1"
    committed = json.loads(path.read_text()).get("worlds", {})
    assert world in committed, f"{name}: no committed world {world!r}"
    assert json.dumps(committed[world], sort_keys=True) == json.dumps(
        steps, sort_keys=True
    ), f"{name}: world {world!r} differs from the committed artifact"


# end M4 Task 22


# M4 Task 23
# Routine wakes can be merged: `Orchestrator.run_forever` folds every
# informational event queued while the brain was busy into one `[events]`
# wake (`agent._merge`: "N events since your last wake:" then
# "[<kind>] <text>" blocks joined by blank lines). The Task 18 brain only
# looked at a wake that STARTS with `[routine_question]`, so a routine
# question merged with another event (a run_idle, another question) went
# unanswered (Task 16's note). The brain below splits a merged wake back
# into its events and handles each routine question in it the same way;
# every wake it sees is also listed in `World.brain_wakes` as
# `[kind, [routine question ids]]`. Merging depends on timing; a test that
# needs a merged wake holds the brain (`World.brain_hold`) until the events
# it wants merged are queued.
_INFO_BLOCK = re.compile(
    r"\n\n(?=\[(?:run_idle|question|task_start_failed|routine_question)\] )"
)
_QID = re.compile(r"\b(q_[0-9a-f]{12})\b")
_t18_ask = ScriptedBrain.ask


def _routine_blocks(head: str) -> list[str]:
    """The `[routine_question]` blocks of a wake head (one for a plain
    routine wake, any number for a merged `[events]` wake)."""
    if head.startswith("[routine_question]"):
        return [head]
    if not head.startswith("[events]"):
        return []
    body = head.split("\n", 1)[1] if "\n" in head else ""
    return [b for b in _INFO_BLOCK.split(body) if b.startswith("[routine_question]")]


# orchestrator first: an escalation carries a why and a recommendation
# (SCRIPTED_WHY, SCRIPTED_RECOMMENDATION unless the entry gives its own:
# ("escalate", note, why, recommendation)); ("answers", {question: label})
# answers a decision and ("action", "retry") a failure.
SCRIPTED_WHY = "the scripted orchestrator escalates it"
SCRIPTED_RECOMMENDATION = "decide it yourself"


async def _t23_routine(brain: ScriptedBrain, block: str) -> None:
    qid = _QID.search(block)
    if qid is None:
        return
    for needle, entry in brain.w.brain_script.get("routine", {}).items():
        action, text = entry[0], entry[1]
        if needle in block:
            if action == "answer":
                await brain.call(
                    "answer_question", {"question_id": qid[1], "text": text}
                )
            elif action in ("answers", "action"):
                await brain.call(
                    "answer_question", {"question_id": qid[1], action: text}
                )
            else:
                why, rec = (
                    (entry[2], entry[3])
                    if len(entry) == 4
                    else (SCRIPTED_WHY, SCRIPTED_RECOMMENDATION)
                )
                await brain.call(
                    "escalate_question",
                    {
                        "question_id": qid[1], "note": text, "why": why,
                        "recommendation": rec,
                    },
                )  # fmt: skip
            return


async def _t23_ask(self: ScriptedBrain, prompt: str) -> BrainReply:
    # A test may hold the brain in its next wake (`World.brain_hold`, an
    # asyncio.Event made on the daemon's loop), so events queue up behind
    # it and the orchestrator merges them into one `[events]` wake.
    hold = self.w.__dict__.get("brain_hold")
    if hold is not None:
        self.w.__dict__["brain_held"] = True
        await hold.wait()
        self.w.__dict__["brain_hold"] = None
    event = prompt.removeprefix(RETRY_NOTE)
    head = event.split("\n\nStatus snapshot:\n", 1)[0]
    blocks = _routine_blocks(head)
    wakes = self.w.__dict__.setdefault("brain_wakes", [])
    kind = head[1 : head.index("]")] if head.startswith("[") else "?"
    wakes.append([kind, [m[1] for b in blocks if (m := _QID.search(b))]])
    if not head.startswith("[events]"):
        return await _t18_ask(self, prompt)
    self.w.brain_prompts.append(prompt)
    for block in blocks:
        await _t23_routine(self, block)
    return BrainReply("orch-session-1", False, "")


ScriptedBrain.ask = _t23_ask  # type: ignore[method-assign]


def to_build_gated(
    w: World,
    a: Agents,
    title: str = "Queue 409",
    on_gate: Callable[[dict], Any] | None = None,
) -> dict:
    """A dashboard delivery admitted and started, its plan written, the gate
    approved (`on_gate(gate)` runs first): the build step's run is running.
    Returns {task, gate, build_run, on_gate}."""
    tid = w.admit(title, "Make POST /queue answer 409 for a runtime-locked task.")
    plan = w.wait(lambda: w.step("plan", "running"), "the plan run")
    prun = w.wait(lambda: w.run_of(plan), "the plan run row")
    a.plan(prun, criteria=["POST /queue answers 409 for a locked task"])
    a.finish(prun)
    gate = w.wait(w.question, "the plan gate")
    w.wait(lambda: w.telegram.sent, "the gate on Telegram")
    seen = on_gate(gate) if on_gate is not None else None
    approve = w.answer(gate["id"], {"action": "approve"})
    assert approve.status_code == 200, approve.text
    build = w.wait(lambda: w.step("build", "running"), "the build run")
    brun = w.wait(lambda: w.run_of(build), "the build run row")
    return {"task": tid, "gate": gate, "build_run": brun, "on_gate": seen}


QUEUE_FILES = {
    "core/queue.py": (
        "def queue_status(locked: bool) -> int:\n    return 409 if locked else 202\n"
    ),
    "tests/test_queue.py": (
        "from core.queue import queue_status\n\n\n"
        "def test_locked_task_is_409():\n    assert queue_status(True) == 409\n"
    ),
}


def ask_worker(w: World, run_id: str, kind: str, body: dict) -> Any:
    """The run's FakeRuntime raises a question through the same callback a
    worker tool uses (`RunManager.question`); the returned asyncio.Task
    resolves to the answer the run gets."""
    rt = w.runtimes[w.call(w.core.get_run, run_id).runtime]
    return w.call(lambda: rt.ask(run_id, kind, body))


def pending_for(w: World, run_id: str) -> Any:
    return w.call(w.core.pending_question_for, run_id)


def run_questions(w: World, run_id: str) -> list[str]:
    """Every question id the run raised, oldest first (any status: a routine
    question may be answered before a test looks)."""
    rows = w.call(
        lambda: w.core.conn.execute(
            "SELECT id FROM questions WHERE run_id = ? ORDER BY rowid", (run_id,)
        ).fetchall()
    )
    return [r["id"] for r in rows]


def asked(w: World, run_id: str, kind: str, body: dict) -> tuple[Any, str]:
    """`ask_worker`, then wait for the question row: (the task, its id)."""
    before = len(run_questions(w, run_id))
    task = ask_worker(w, run_id, kind, body)
    ids = w.wait(
        lambda: (got := run_questions(w, run_id))[before:] and got,
        f"the {kind} question",
    )
    return task, ids[before]


def task_result(w: World, task: Any, what: str, seconds: float = 10) -> Any:
    w.wait(lambda: w.call(task.done), what, seconds)
    return w.call(task.result)


def telegram_lines(w: World, start: int = 0) -> list[list[str]]:
    """Every Telegram message from `start` on, as its non-empty lines minus
    the `Details:` link line."""
    return [
        [x for x in m["text"].splitlines() if x and not x.startswith("Details: ")]
        for m in w.telegram.sent[start:]
    ]


def operator_reply(w: World, message_id: int, text: str) -> None:
    """The operator answers a Telegram message by replying to it."""
    w.telegram.updates.append(
        [
            {
                "update_id": 9000 + len(w.telegram.sent),
                "message": {
                    "message_id": 700 + len(w.telegram.sent),
                    "chat": {"id": CHAT, "type": "private"},
                    "from": {"id": CHAT},
                    "text": text,
                    "reply_to_message": {
                        "message_id": message_id,
                        "chat": {"id": CHAT},
                    },
                },
            }
        ]
    )


def codex_script(w: World, script: dict, alias: str = "codex-a") -> Path:
    """The scripted app-server's script for every `codex` process started
    with this account's CODEX_HOME; returns its log path."""
    home = w.tmp / "accounts" / alias
    (home / "fake_script.json").write_text(json.dumps(script))
    log = home / "fake.log"
    log.write_text("")
    return log


def codex_log(log: Path) -> list[dict]:
    return [json.loads(x) for x in log.read_text().splitlines() if x]


def codex_received(log: Path, method: str) -> list[dict]:
    return [
        r["recv"].get("params", {})
        for r in codex_log(log)
        if r.get("recv", {}).get("method") == method
    ]


def codex_reply(log: Path, name: str) -> dict | None:
    for r in codex_log(log):
        if r.get("reply") == name:
            return r["message"]
    return None


def verdict_write(verdict: str = "approved") -> dict:
    """A scripted Codex reviewer's turn step: verdict.json echoing the
    binding its prompt carried (the fake fills the @…@ tokens)."""
    body = {
        "schema": "switchboard.verdict/1",
        "step_id": "@STEP_ID@",
        "repository": "@REPOSITORY@",
        "branch": "@BRANCH@",
        "reviewed_sha": "@REVIEWED_SHA@",
        "base_sha": "@BASE_SHA@",
        "evidence_digest": "@DIGEST@",
        "verdict": verdict,
        "summary_plain": "Reviewed against the plan.",
        "contract_checks": [],
        "packets": [],
        "resolved": [],
        "notes": [],
    }
    return {
        "write": {
            "path": ".switchboard/out/@STEP_ID@/verdict.json",
            "text": json.dumps(body),
        }
    }


# end M4 Task 23


# 031 Task 14
# Deliver went with B. `history_delivered(w, title)`: a Deliver task as an
# older daemon left it delivered, its rows written raw (the plan, build,
# freeze, validate, review and publish steps; the accepted plan, the
# candidate, a passed check, an approved verdict, the PR receipt and the
# `workflow.delivered` event), for the readers that still show a delivery's
# history: the report, the digest, the Inbox and the dashboard. No engine
# runs and nothing is pushed. The task id (`w.wf_id` its workflow).
HISTORY_SHA = ("a" * 40, "b" * 40, "c" * 40)  # head, tree, base


def history_delivered(
    w: World,
    title: str,
    *,
    body: str = "Make POST /queue answer 409 for a locked task.",
    number: int = 1,
) -> str:
    from switchboard.core.store import new_id
    from switchboard.workflow import transitions
    from tests.workflow_fixtures import history_task

    head, tree, base = HISTORY_SHA

    def write() -> tuple[str, str]:
        core = w.core
        now = core.now()
        tid = history_task(core, title=title, mode="code", body=body)
        wf = transitions.create_workflow(
            core, task_id=tid, personas={}, cycle_cap=5, branch=f"sb/{tid}",
            base_ref="main", repo_slug="octo/app",
        )  # fmt: skip
        plan = transitions.admit(
            core, wf, by="operator", via="api", start_sha=base, message_id=None
        )
        with core.tx():
            core.conn.execute("UPDATE tasks SET status = 'active' WHERE id = ?", (tid,))
            out = transitions.record_output_tx(
                core, wf_id=wf, step_id=plan, run_id=None, kind="plan",
                schema="switchboard.plan/1", author="agent", status="accepted",
                body={"summary_plain": f"{title}.",
                      "acceptance_criteria": ["the tests pass"]},
                text="# Plan\n", sha256="e" * 64, problems=[], version=1,
            )  # fmt: skip
            transitions.close_and_next_tx(
                core, plan, "succeeded", "build", output_id=out
            )
            transitions.set_approved_plan_tx(core, wf, out)
            build = records.open_step(core, wf)
            assert build is not None
            transitions.cas_step_tx(core, build.id, ("pending",), "succeeded")

            def closed(kind: str) -> str:
                sid = transitions.insert_step_tx(core, wf, kind)
                transitions.cas_step_tx(core, sid, ("pending",), "succeeded")
                return sid

            freeze = closed("freeze")
            cid = new_id("cd")
            core.conn.execute(
                "INSERT INTO candidates (id, workflow_id, step_id, seq, branch,"
                " head_sha, tree_sha, base_sha, target_ref, target_sha,"
                " changed_json, files_changed, insertions, deletions, status,"
                " created_at, updated_at) VALUES (?, ?, ?, 1, ?, ?, ?, ?,"
                " 'refs/switchboard/target/main', ?, '[]', 2, 9, 0, 'approved', ?, ?)",
                (cid, wf, freeze, f"sb/{tid}", head, tree, base, base, now, now),
            )  # fmt: skip
            closed("validate")
            vid = new_id("va")
            core.conn.execute(
                "INSERT INTO validations (id, candidate_id, attempt, status,"
                " config_digest, evidence_digest, started_at, finished_at)"
                " VALUES (?, ?, 1, 'passed', ?, ?, ?, ?)",
                (vid, cid, "sha256:" + "c" * 64, "sha256:" + "d" * 64, now, now),
            )
            core.conn.execute(
                "INSERT INTO validation_receipts (id, validation_id, seq, name,"
                " argv_json, cwd, required, network, status, exit_code, timed_out,"
                " duration_ms, runner_json, started_at, finished_at)"
                " VALUES (?, ?, 1, 'unit', ?, '.', 1, 0, 'passed', 0, 0, 81000, '{}',"
                " ?, ?)",
                (new_id("rc"), vid, json.dumps(["pytest", "-q"]), now, now),
            )
            review = closed("review")
            oid = new_id("so")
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
                " created_at) VALUES (?, ?, ?, ?, 'codex', 'codex-a', NULL,"
                " 'approved', ?, ?, ?, 'accepted', '[]', '[]', 'Looks right.', ?)",
                (new_id("vd"), cid, review, oid, head, base, "sha256:" + "d" * 64,
                 now),
            )  # fmt: skip
            publish = transitions.insert_step_tx(core, wf, "publish")
            transitions.cas_step_tx(core, publish, ("pending",), "running")
            receipt = {
                "kind": "pr", "number": number,
                "url": f"https://github.com/octo/app/pull/{number}",
                "head_sha": head, "draft": False, "adopted": False,
                "not_approved": False, "base_ref": "main",
            }  # fmt: skip
            op = transitions.insert_op_tx(
                core, wf_id=wf, candidate_id=cid, kind="pr", op_key=f"pr:{wf}",
                request={},
            )  # fmt: skip
            transitions.cas_op_tx(core, op, ("pending",), "succeeded", receipt=receipt)
            transitions.deliver_tx(
                core, wf, candidate_id=cid, step_id=publish, receipt=receipt,
                notice_channel=None, notice="",
            )  # fmt: skip
            core._set_task_status_tx(tid, "done")
        return tid, wf

    tid, wf = w.call(write)
    w.wf_id = wf
    w.settle()
    return tid


def kind_step(w: World, title: str = "Queue answers 409") -> str:
    """A workflow whose first step is an agent step run (a delivery's plan or
    build step before): the test kind (tests/workflow_fixtures RunKind,
    registered as `review_stack` in this engine), its `review_pr` step
    admitted at the remote's main and kicked. Its workflow id (`w.wf_id`)."""
    from switchboard.workflow import transitions
    from tests.workflow_fixtures import RunKind

    w.engine._kinds["review_stack"] = RunKind(w.engine)

    def write() -> str:
        core = w.core
        reviewer = core.conn.execute(
            "SELECT id FROM personas WHERE role = 'review'"
            " ORDER BY runtime != 'claude', rowid LIMIT 1"
        ).fetchone()["id"]  # a Claude reviewer
        task = core.create_task(title, "app", mode="review", workflow="review_stack")
        wf = transitions.create_workflow(
            core, task_id=task.id, personas={"pr": reviewer, "stack": reviewer},
            cycle_cap=0, branch="", base_ref="", repo_slug="octo/app",
            kind="review_stack",
        )  # fmt: skip
        transitions.admit(
            core, wf, by="operator", via="api", start_sha=w.remote_sha("main"),
            message_id=None, first_step="review_pr",
            first_input={"position": 1, "count": 1},
        )  # fmt: skip
        return wf

    wf = w.call(write)
    w.wf_id = wf
    w.call(w.engine.kick, wf)
    w.settle()
    return wf


# end 031 Task 14
