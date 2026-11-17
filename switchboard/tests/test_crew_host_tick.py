"""088 R3: crew's tick, hosted. The job runs the platform's `crew.py agent
--tick --apply` with Switchboard's `claude` shim first on PATH.

Here `scripts/crew/crew.py` is a fake that calls `claude` from PATH the way
the real tick does (contract §3.3-3.4: `agents --json`, `stop <id>`, `daemon
status`, `auth status --json`, `--bg -n LOOP ... PROMPT`) and prints one
line per step. The shim runs the real `switchboard crew-loop` executable
against this test's state dir, and the test's loop plays the daemon's pump.

Ways it can fail, written before the code:
1. the tick runs while the host is paused or stopped;
2. the tick runs with no policy, or one in a shape crew refuses;
3. crew's `claude` is the real one (the shim is not first on PATH), or the
   shim cannot find `switchboard`;
4. a launch or stop from the tick never reaches `crew_loop_requests`, or
   reaches it with the wrong name or account;
5. an unsupported call is not visible in the tick log;
6. the tick's lines are not recorded, or not one `crew.tick` per line with
   its first word as `step`;
7. CLAUDE_CONFIG_DIR is not the claude-view, or the view lacks a live
   loop's transcript link;
8. crew's tick runs on a host that wants no loops.
"""

import asyncio
import json
import sys
from datetime import UTC, datetime
from pathlib import Path

import pytest
import yaml

from switchboard.config import CrewLoopSpec
from switchboard.core import crew_host, crew_loops
from switchboard.jobs import crew_platform_jobs as jobs
from switchboard.jobs.runner import JobRunner
from tests.test_crew_loops import h  # noqa: F401 (fixture)

FAKE_CREW = r"""
import json, os, subprocess, sys

def claude(*a):
    return subprocess.run(["claude", *a], capture_output=True, text=True,
                          stdin=subprocess.DEVNULL, timeout=120)

if sys.argv[1:] != ["agent", "--tick", "--apply"]:
    print("refused: " + " ".join(sys.argv[1:]))
    sys.exit(1)
state = os.environ["CREW_STATE_DIR"]
with open(os.path.join(state, "agent", "policy.json")) as f:
    [(host, entry)] = json.load(f)["hosts"].items()
r = claude("agents", "--json")
sessions = json.loads(r.stdout)
assert isinstance(sessions, list) and all(isinstance(s, dict) for s in sessions)
print("sessions " + " ".join(sorted(s["name"] for s in sessions)))
for s in sessions:
    if s["name"] not in entry["loops"]:
        r = claude("stop", s["id"])
        print(f"stop {s['name']}: exit {r.returncode}")
d = claude("daemon", "status")
logged = None
if d.stdout.lstrip().startswith("not running"):
    logged = json.loads(claude("auth", "status", "--json").stdout)["loggedIn"]
print(f"login {logged}")
for loop in sorted(entry["loops"]):
    if any(s["name"] == loop for s in sessions):
        print(f"keep {loop}")
        continue
    prompt = (f"You are crew loop {entry['person'].lower()}-{loop} on {host}, "
              f"started by {entry['person']}. Follow the role skill at "
              f"{entry['loops'][loop]['skill']}.")
    r = claude("--bg", "-n", loop, "--disallowedTools=AskUserQuestion", prompt)
    if r.returncode:
        print(f"alarm {loop}: launch exited {r.returncode}: {r.stderr.strip()[:200]}")
    else:
        print(f"launched {loop} · {r.stdout.strip()}")
r = claude("plugin", "list", "--json")
print(f"plugin exit {r.returncode}: {r.stderr.strip()}")
print("view " + os.environ.get("CLAUDE_CONFIG_DIR", ""))
print("links " + " ".join(sorted(os.listdir(
    os.path.join(os.environ["CLAUDE_CONFIG_DIR"], "projects", "x")))))
"""


def write_config(w) -> Path:
    """The fixture's config on disk, so the real `switchboard` reads it."""
    cfg = w.tmp / "cfg"
    cfg.mkdir()
    s = w.config.settings.model_dump(mode="json", exclude_defaults=True)
    s["repos_file"] = str(cfg / "repos.yaml")
    (cfg / "switchboard.yaml").write_text(yaml.safe_dump(s))
    (cfg / "accounts.yaml").write_text(yaml.safe_dump({
        "accounts": [a.model_dump(mode="json", exclude_defaults=True)
                     for a in w.config.accounts]
    }))  # fmt: skip
    (cfg / "repos.yaml").write_text(yaml.safe_dump({
        "repos": [r.model_dump(mode="json", exclude_defaults=True)
                  for r in w.config.repos]
    }))  # fmt: skip
    w.config._remember_dir(cfg, None)
    return cfg


@pytest.fixture
def host(h):  # noqa: F811
    h.config.settings.db_path = h.tmp / "db.sqlite"
    cp = h.config.settings.crew_platform
    cp.person = "Mustafa"
    cp.python = Path(sys.executable)
    cp.loops = {"builder": CrewLoopSpec(count=1, account="claude-b")}
    crew = Path(h.config.repos[0].path) / "scripts" / "crew"
    crew.mkdir(parents=True)
    (crew / "crew.py").write_text(FAKE_CREW)
    write_config(h)
    return h


def ticks(core):
    return [e for e in core.events_for("crew_host", "tick") if e["kind"] == "crew.tick"]


async def run_tick(w):
    job = asyncio.create_task(jobs.tick(w.core, datetime.now(UTC), w.config))
    while not job.done():
        await crew_loops.pump(w.manager)
        await asyncio.sleep(0.02)
    job.result()


async def test_tick_launches_and_stops_through_the_shim(host):
    # a live loop the policy no longer has: crew stops it
    old = crew_loops.request_launch(host.core, "mustafa-old1", "go", None, None)
    await crew_loops.pump(host.manager)
    old_row = host.core.conn.execute(
        "SELECT * FROM crew_loops WHERE id = ?", (old,)
    ).fetchone()
    sid = host.core.get_run(old_row["run_id"]).session_id
    assert sid

    await run_tick(host)

    lines = ticks(host.core)
    text = [e["line"] for e in lines]
    assert "sessions old1" in text, text
    assert "stop old1: exit 0" in text
    assert "login True" in text
    [launched] = [t for t in text if t.startswith("launched b1 · ")]
    assert "backgrounded · " in launched and launched.endswith(" · b1")
    assert (
        "plugin exit 2: switchboard claude shim: unsupported: plugin list --json"
        in text
    )
    view = host.tmp / "crew" / "claude-view"
    assert f"view {view}" in text
    assert f"links {sid}.jsonl" in text
    # one event per line, `step` its first word
    assert [e["step"] for e in lines][:3] == ["sessions", "stop", "login"]
    assert len({e["tick"] for e in lines}) == 1

    reqs = host.core.conn.execute(
        "SELECT q.verb, q.result, q.code, l.name, l.account FROM crew_loop_requests q"
        " JOIN crew_loops l ON l.id = q.loop_id ORDER BY q.id"
    ).fetchall()
    got = [tuple(r) for r in reqs]
    assert got[1:] == [
        ("stop", "stopped", "crew tick: claude stop", "mustafa-old1", "claude-a"),
        ("launch", "started", None, "mustafa-b1", "claude-b"),
    ]
    [b1] = [r for r in crew_loops.list_rows(host.core) if r["name"] == "mustafa-b1"]
    assert b1["status"] == "busy"
    assert launched.split(" · ")[2] == b1["id"].split("_", 1)[1]
    # the prompt is crew's own start sentence, unchanged
    [(_, sent)] = [s for s in host.fake.started if "mustafa-b1" in s[1]]
    assert sent.startswith("You are crew loop mustafa-b1 on ")
    # the policy crew read
    policy = json.loads((host.tmp / "crew" / "agent" / "policy.json").read_text())
    [entry] = policy["hosts"].values()
    assert entry == {
        "person": "Mustafa",
        "loops": {"b1": {"skill": ".claude/skills/crew-builder/SKILL.md"}},
    }

    # the next tick keeps b1 and launches nothing
    await run_tick(host)
    text = [e["line"] for e in ticks(host.core)]
    assert "keep b1" in text
    assert (
        len(host.core.conn.execute("SELECT * FROM crew_loop_requests").fetchall()) == 3
    )


class Recorder:
    def __init__(self) -> None:
        self.calls: list[tuple] = []

    async def run(self, *args, **kw):
        self.calls.append((args, kw))
        return 0, "skip: last applied tick 2 min ago\n", ""


async def test_paused_or_stopped_host_runs_nothing(host):
    plat = Recorder()
    for state in ("paused", "stopped", "bogus"):
        host.core.set_kv(crew_host.KV, state)
        await jobs.tick(host.core, datetime.now(UTC), host.config, plat)
    assert plat.calls == []
    assert ticks(host.core) == []
    host.core.set_kv(crew_host.KV, "running")
    await jobs.tick(host.core, datetime.now(UTC), host.config, plat)
    [(args, kw)] = plat.calls
    assert args == ("agent", "--tick", "--apply")
    path = kw["env"]["PATH"].split(":")
    assert path[0] == str(host.tmp / "crew" / "bin")
    assert (Path(path[0]) / "claude").is_file()
    assert Path(path[1], "switchboard").is_file()
    assert kw["env"]["CLAUDE_CONFIG_DIR"] == str(host.tmp / "crew" / "claude-view")
    [e] = ticks(host.core)
    assert e["line"] == "skip: last applied tick 2 min ago" and e["step"] == "skip"


def test_tick_job_only_when_loops_wanted(host):
    runner = JobRunner(host.core)
    jobs.register(runner, host.config)
    assert "crew_platform.tick" in runner._jobs
    host.config.settings.crew_platform.loops = {}
    runner = JobRunner(host.core)
    jobs.register(runner, host.config)
    assert "crew_platform.tick" not in runner._jobs
