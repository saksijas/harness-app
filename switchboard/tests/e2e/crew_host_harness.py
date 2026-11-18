"""088 T16: the CrewHostWorld (crew's tick hosted by Switchboard, end to end).

What is real: the daemon from `app.build()` (M4's `World`), the RunManager,
Core and SQLite, the crew-loop pump, `crew_platform_jobs.tick` (policy,
claude-view, PATH), the installed `claude` shim, and the real
`switchboard crew-loop` executable the shim runs as a subprocess against this
world's state dir. What is fake, only at external boundaries:

- the Agent SDK runtime: `FakeRuntime` (`world.fake("claude")`);
- crew's `agent --tick --apply`: a fake `scripts/crew/crew.py` in the daemon's
  clone. Like the real one it calls `claude` from PATH (so it reaches the real
  shim), reads context tokens from `$CLAUDE_CONFIG_DIR/projects/*/<sid>.jsonl`,
  keeps `off` loops held, and prints one line per step. What it DECIDES comes
  from `<state>/crew/plan.json`, written by the test (`world.plan(...)`): the
  real tick's decisions (limits, resets, ceilings) are crew's, not under test.
  Its `stop NAME --person P --code CODE` is crew's record writer, appended to
  `<state>/crew/records.jsonl`;
- the clock (`Clock`, moved only by the test).

Ways the E2E could lie, written before the code (each is checked by a
scenario in `test_088_crew_host.py`):
1. the tick never reaches the daemon (the shim is not first on PATH, or the
   subprocess CLI cannot reach the live database), and the test passes
   because it looked at its own fake;
2. a "launch" is only a row: no run starts in a worktree off origin/staging;
3. a resume or a rotation launches a different prompt than the tick sent;
4. context tokens are read from the daemon's column, not through the
   claude-view crew itself reads;
5. the crew lane's keys also reach a manual run, or a loop lacks them;
6. `AskUserQuestion` is checked on the spec only, not on the Agent SDK
   options the runtime builds;
7. Pause / Stop now leave a launch landing, or Stop now stops the sessions but
   crew never records `off`;
8. a restart drops a loop's session, or relaunches it, or the stall checker /
   task cap stops a loop idle for an hour;
9. a capacity refusal or an unsupported `claude` call is swallowed instead of
   showing in the tick log;
10. the world's tick runs on a timer, so the order of the steps is luck: the
    job runner's crew jobs are held back and the test runs the tick itself.
"""

import asyncio
import json
import sys
import threading
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, ClassVar

import yaml

from switchboard.core import crew_loops
from switchboard.core.crew_platform_keys import KEYS
from switchboard.jobs import crew_platform_jobs as jobs
from switchboard.jobs.runner import JobRunner
from tests.e2e.m4_harness import World, git

FAKE_CREW = r"""
import glob, json, os, subprocess, sys

state = os.environ["CREW_STATE_DIR"]
argv = sys.argv[1:]


def claude(*a):
    return subprocess.run(["claude", *a], capture_output=True, text=True,
                          stdin=subprocess.DEVNULL, timeout=120)


def records():
    path = os.path.join(state, "records.jsonl")
    if not os.path.exists(path):
        return []
    with open(path) as f:
        return [json.loads(line) for line in f if line.strip()]


if argv[:1] == ["stop"]:  # crew's record writer: stop NAME --person P --code C
    name = argv[1]
    code = argv[argv.index("--code") + 1]
    person = argv[argv.index("--person") + 1]
    with open(os.path.join(state, "records.jsonl"), "a") as f:
        f.write(json.dumps({"loop": name, "code": code, "person": person}) + "\n")
    print(f"stopped {name} ({code})")
    sys.exit(0)
if argv != ["agent", "--tick", "--apply"]:
    print("refused: " + " ".join(argv))
    sys.exit(1)

with open(os.path.join(state, "ticks.count"), "a") as f:
    f.write("x")
with open(os.path.join(state, "agent", "policy.json")) as f:
    [(host, entry)] = json.load(f)["hosts"].items()
with open(os.path.join(state, "plan.json")) as f:
    plan = json.load(f)
person = entry["person"]
sessions = json.loads(claude("agents", "--json").stdout)
print("sessions " + " ".join(sorted(s["name"] for s in sessions)))
d = claude("daemon", "status")
if d.stdout.lstrip().startswith("not running"):
    auth = json.loads(claude("auth", "status", "--json").stdout)
    print("login " + str(auth["loggedIn"]))


def session(loop):
    return next((s for s in sessions if s["name"] == loop), None)


def held(loop):
    fleet = f"{person.lower()}-{loop}"
    return any(r["loop"] == fleet and r["code"] == "off" for r in records())


def context_tokens(sid):
    view = os.environ["CLAUDE_CONFIG_DIR"]
    found = glob.glob(os.path.join(view, "projects", "*", sid + ".jsonl"))
    if len(found) != 1:  # as crew: `warning: context unread`, never a stop
        return None
    [path] = found
    last = None
    with open(path) as f:
        for line in f:
            e = json.loads(line)
            if e.get("type") == "assistant" and not e.get("isSidechain"):
                u = e["message"]["usage"]
                last = (u["input_tokens"] + u["cache_read_input_tokens"]
                        + u["cache_creation_input_tokens"])
    return last


def close(loop, s):
    verb = "stop" if s.get("status") in ("idle", "waiting") else "rm"
    r = claude(verb, s["id"])
    print(f"close {loop}: {verb} exit {r.returncode}")


def launch(loop, note):
    prompt = (f"You are crew loop {person.lower()}-{loop} on {host}, started by "
              f"{person}. Follow the role skill at {entry['loops'][loop]['skill']}.")
    if note:
        prompt += f" Resume from the note at {state}/agent/{loop}.resume.md."
    r = claude("--bg", "-n", loop, "--disallowedTools=AskUserQuestion", prompt)
    if r.returncode:
        print(f"alarm {loop}: launch exited {r.returncode}: {r.stderr.strip()[:200]}")
    else:
        print(f"launched {loop}: {r.stdout.strip()}")


for op in plan["ops"]:
    kind, loop = op["op"], op.get("loop")
    if kind == "ensure":
        s = session(loop)
        if held(loop):
            print(f"hold {loop}: off")
        elif s and s.get("status"):
            print(f"keep {loop}")
        else:
            if s:
                close(loop, s)
            launch(loop, op.get("note"))
    elif kind == "wait":
        print(f"wait {loop}: {op['why']}")
    elif kind == "rotate":
        s = session(loop)
        tokens = context_tokens(s["sessionId"])
        print(f"context {loop}: {tokens}")
        if tokens is None:
            print(f"keep {loop}: warning: context unread")
        elif tokens >= op["ceiling"]:
            close(loop, s)
            launch(loop, True)
        else:
            print(f"keep {loop}")
    elif kind == "continue":
        s = session(loop)
        close(loop, s)
        r = claude("--bg", "--resume", s["sessionId"], "-n", loop,
                   "--disallowedTools=AskUserQuestion", "continue")
        print(f"continue {loop}: exit {r.returncode} {r.stdout.strip()}")
    elif kind == "raw":
        r = claude(*op["argv"])
        print(f"raw exit {r.returncode}: {r.stderr.strip()}")
"""


class CrewHostWorld(World):
    """M4's World with crew_platform on: builder and reviewer loops on
    claude-a and claude-b, a planner on claude-c (wanted, launched only when a
    plan says so), the fake `crew.py`, and the real tick."""

    ACCOUNTS = ("claude-a", "claude-b", "claude-c")
    LOOPS: ClassVar[dict[str, dict[str, Any]]] = {
        "builder": {"count": 1, "account": "claude-a"},
        "reviewer": {"count": 1, "account": "claude-b"},
        "planner": {"count": 1, "account": "claude-c"},
    }
    PERSON = "Mustafa"
    SECRETS: ClassVar[dict[str, str]] = {
        "LINEAR_API_KEY": "lin_secret",
        "SLACK_USER_TOKEN": "xoxp-secret",
        "CIRCLE_TOKEN": "circle-secret",
    }

    def __init__(self, tmp_path: Path, monkeypatch: Any, **kw: Any) -> None:
        kw.setdefault("accounts", self.ACCOUNTS)
        kw.setdefault("orchestrator", False)
        super().__init__(tmp_path, monkeypatch, **kw)
        for name in KEYS:
            monkeypatch.delenv(name, raising=False)
        env_file = tmp_path / "crew.env"
        env_file.write_text("".join(f"{k}={v}\n" for k, v in self.SECRETS.items()))
        # the daemon's clone: origin/staging (a loop's worktree base) and crew
        git("remote", "add", "origin", str(self.bare), cwd=self.repo_path)
        git("push", "-q", str(self.bare), "HEAD:refs/heads/staging", cwd=self.repo_path)
        crew = self.repo_path / "scripts" / "crew"
        crew.mkdir(parents=True)
        (crew / "crew.py").write_text(FAKE_CREW)
        path = self.cfg / "switchboard.yaml"
        data = yaml.safe_load(path.read_text())
        data.update(stall_minutes=30, max_concurrent_runs=4)
        data["crew_platform"] = {
            "enabled": True,
            "repo": "app",
            "person": self.PERSON,
            "email": "mustafa@example.test",
            "python": sys.executable,
            "env_file": str(env_file),
            "loops": self.LOOPS,
        }
        path.write_text(yaml.safe_dump(data))
        # the crew jobs never fire from the job runner: the test runs the tick
        # itself (lie 10); the world's frozen clock would also make every
        # one-second job look never due
        monkeypatch.setattr(JobRunner, "_due", self._never_crew(JobRunner._due))
        self.crew_dir = self.state / "crew"

    @staticmethod
    def _never_crew(real: Callable[..., bool]) -> Callable[..., bool]:
        def due(self: JobRunner, job: Any, now: datetime) -> bool:
            if job.name.startswith("crew_platform.") and job.name != (
                "crew_platform.pump"
            ):
                return False
            return real(self, job, now)

        return due

    # --- the daemon -------------------------------------------------------

    def start(self) -> Any:
        client = super().start()
        from tests.test_heartbeat import FakeProbe

        self.probe = FakeProbe()
        self.manager.heartbeat.probe = self.probe
        return client

    def pump(self) -> None:
        self.call(crew_loops.pump, self.manager)

    # --- the fake tick ------------------------------------------------------

    def plan(self, *ops: dict[str, Any]) -> None:
        (self.crew_dir).mkdir(parents=True, exist_ok=True)
        (self.crew_dir / "plan.json").write_text(json.dumps({"ops": list(ops)}))

    def tick_count(self) -> int:
        path = self.crew_dir / "ticks.count"
        return len(path.read_text()) if path.exists() else 0

    def tick_events(self) -> list[dict]:
        return [
            e
            for e in self.call(self.core.events_for, "crew_host", "tick")
            if e["kind"] == "crew.tick"
        ]

    def run_tick(self) -> list[str]:
        """One hosted tick (the job's own body), the pump running meanwhile as
        the daemon's one-second job would; the lines it added to the log."""
        before = len(self.tick_events())
        # each tick is a minute later, so loops of one name start apart
        self.clock.advance(timedelta(minutes=1))

        async def go() -> None:
            job = asyncio.create_task(
                jobs.tick(self.core, datetime.now(UTC), self.config)
            )
            while not job.done():
                await crew_loops.pump(self.manager)
                await asyncio.sleep(0.02)
            job.result()

        self.call(go)
        return [e["line"] for e in self.tick_events()[before:]]

    def drive(self, fn: Callable[..., Any], *args: Any) -> Any:
        """Run a blocking call (the CLI, in-process) on a thread while the
        daemon's pump runs, as the one-second job would."""
        out: list[Any] = []
        thread = threading.Thread(target=lambda: out.append(fn(*args)))
        thread.start()
        while thread.is_alive():
            self.pump()
            time.sleep(0.05)
        thread.join()
        return out[0]

    def records(self) -> list[dict]:
        path = self.crew_dir / "records.jsonl"
        if not path.exists():
            return []
        return [json.loads(x) for x in path.read_text().splitlines() if x.strip()]

    # --- the loops ----------------------------------------------------------

    def loops(self) -> list[dict]:
        return [
            dict(r) for r in self.call(crew_loops.list_rows, self.core, self.config)
        ]

    def loop(self, name: str, *statuses: str) -> dict:
        """The newest loop of this fleet name (in one of `statuses`)."""
        found = [
            r
            for r in self.loops()
            if r["name"] == name and (not statuses or r["status"] in statuses)
        ]
        assert found, f"no loop {name} {statuses}: {self.loops()}"
        return found[0]

    def run_of_loop(self, name: str, *statuses: str) -> str:
        loop_id = self.loop(name, *statuses)["id"]
        row = self.call(
            lambda: self.core.conn.execute(
                "SELECT run_id FROM crew_loops WHERE id = ?", (loop_id,)
            ).fetchone()
        )
        return str(row["run_id"])

    def spec_of(self, run_id: str, prompt_part: str = "") -> tuple[Any, str]:
        found = [
            (s, p)
            for s, p in self.fake("claude").started
            if s.run_id == run_id and prompt_part in p
        ]
        assert found, f"run {run_id} never started with {prompt_part!r}"
        return found[-1]

    def write_transcript(self, name: str, tokens: int) -> Path:
        """The Claude CLI's own transcript of the loop's session (the fake
        runtime writes none): the last assistant turn's usage is `tokens`."""
        row = self.loop(name, "busy", "idle", "waiting")
        path = Path(row["transcript"])
        path.parent.mkdir(parents=True, exist_ok=True)
        usage = {
            "input_tokens": 10,
            "cache_read_input_tokens": tokens - 40,
            "cache_creation_input_tokens": 30,
        }
        lines = [
            {
                "type": "assistant",
                "isSidechain": True,
                "message": {"usage": {**usage, "input_tokens": 9_000_000}},
            },
            {"type": "assistant", "message": {"usage": usage}},
        ]
        path.write_text("".join(json.dumps(x) + "\n" for x in lines))
        return path

    def set_run(self, run_id: str, status: str) -> None:
        self.call(self.core.set_run_status, run_id, status)


# 089
class CrewCodexWorld(CrewHostWorld):
    """089: the reviewer loop on a Codex account (`codex-a`), run by the real
    CodexRuntime against the scripted app-server (`codex_script`); the
    builder stays on Claude's FakeRuntime. What each Codex app-server was
    started with is captured at the process boundary (`codex_envs`, as
    fa_harness does) and every spec the runtime opened (`codex_specs`).

    More ways this could lie (scenario `test_crew_host_codex`):
    11. the loop "runs on Codex" only in a row: the run's runtime, the
        app-server's thread/start and turn/start are what is checked;
    12. full access is on the spec but not in what Codex is sent (sandbox,
        approval policy), or the crew keys never reach the app-server's env;
    13. a Codex question still reaches the operator (a question row);
    14. a resume opens a fresh thread (or the fallback forgets crew's
        launch prompt)."""

    ACCOUNTS = ("claude-a", "claude-b", "codex-a")
    LOOPS: ClassVar[dict[str, dict[str, Any]]] = {
        "builder": {"count": 1, "account": "claude-a"},
        "reviewer": {"count": 1, "account": "codex-a"},
    }

    def __init__(self, tmp_path: Path, monkeypatch: Any, **kw: Any) -> None:
        kw.setdefault("codex_runtime", "app_server")
        super().__init__(tmp_path, monkeypatch, **kw)
        from switchboard.runtimes.codex import CodexRuntime

        self.codex_envs: list[tuple[str, dict[str, str]]] = []
        self.codex_specs: list[Any] = []
        world = self
        real_conn, real_start = CodexRuntime._connection, CodexRuntime.start
        real_resume = CodexRuntime.resume

        def _connection(rt: Any, spec: Any, env: Any, *a: Any, **k: Any) -> Any:
            world.codex_envs.append((spec.run_id, dict(env)))
            return real_conn(rt, spec, env, *a, **k)

        async def start(rt: Any, spec: Any, prompt: str) -> None:
            world.codex_specs.append(spec)
            await real_start(rt, spec, prompt)

        async def resume(rt: Any, spec: Any, prompt: str) -> None:
            world.codex_specs.append(spec)
            await real_resume(rt, spec, prompt)

        monkeypatch.setattr(CodexRuntime, "_connection", _connection)
        monkeypatch.setattr(CodexRuntime, "start", start)
        monkeypatch.setattr(CodexRuntime, "resume", resume)

    def wait_run(self, run_id: str, *statuses: str) -> str:
        """The run's status once it is one of `statuses`."""
        return str(
            self.wait(
                lambda: (
                    (st := self.call(self.core.get_run, run_id).status) in statuses
                    and st
                ),
                f"run {run_id} {statuses}",
            )
        )


# end 089
