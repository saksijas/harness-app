"""088 T13: the `crew_loop` run (spec §7): request rows, the pump, the crew
lane's spec, and the caps a loop is exempt from.

Ways it can fail, written before the code:
1. a launch runs off the main checkout or a stale base, not a fresh
   worktree off `origin/staging`;
2. a launch with no room is queued (it must be refused, `capacity`);
3. a crew loop's spec misses full access, skip-permissions, the keys or
   CREW_STATE_DIR, or keeps AskUserQuestion or the daemon's gh;
4. crew keys reach any run that is not a crew loop;
5. the heartbeat stops an idle loop, or the task-minutes cap applies;
6. context use is not stored for the list;
7. a stop request leaves the run running, or is not recorded as the
   operator's;
8. the list shows a gone session as alive, or a requested stop as exited.

Crew loop tuning (per-loop account, model, effort), written before the code:
9. one loop's `each` entry reaches another loop of the role, or another role;
10. an `each` entry that names only a model drops the role's account;
11. the model and effort never reach the run's spec, or reach a run that is
    not a crew loop;
12. a loop with nothing set loses its persona's model and effort;
13. config takes an `each` number past `count`, or an unknown effort.
"""

import subprocess
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from switchboard.config import CrewLoopSpec, CrewPlatformSettings
from switchboard.core import capacity, crew_loops, usage
from switchboard.core.crew_platform_keys import KEYS
from switchboard.core.runs import RunManager
from switchboard.core.service import Core
from switchboard.core.store import connect
from switchboard.runtimes.claude import ClaudeRuntime
from switchboard.runtimes.fake import FakeRuntime
from tests.test_claude_capability import make_task
from tests.test_claude_runtime import FakeClient
from tests.test_claude_runtime import spec as claude_spec
from tests.test_heartbeat import Clock, FakeGit, FakeProbe
from tests.test_worktrees import make_repo

SECRETS = {
    "LINEAR_API_KEY": "lin_secret",
    "SLACK_USER_TOKEN": "xoxp-secret",
    "CIRCLE_TOKEN": "circle-secret",
    "E2E_EMAIL": "e2e@example.invalid",
    "E2E_PASSWORD": "e2e-secret",
    # crew door keys: the session's own bearer reaches the loop
    "JO_CREW_TOKEN": "door-secret",
    "CIRCLECI_TOKEN": "circleci-secret",
}
# crew door keys: a loop's jobs bearer is the tick's alone (crew's
# job_session_env drops it from a launched session)
BEARERS = {"JO_CREW_TOKEN_REVIEWER_1": "loop-door-secret"}


def git(*args: str, cwd: Path) -> str:
    return subprocess.run(
        ["git", "-c", "user.email=t@t", "-c", "user.name=t", *args],
        cwd=cwd, check=True, capture_output=True, text=True,
    ).stdout.strip()  # fmt: skip


@pytest.fixture
async def h(tmp_path, config, monkeypatch):
    for name in KEYS:
        monkeypatch.delenv(name, raising=False)
    env_file = tmp_path / "crew.env"
    env_file.write_text(
        "".join(f"{k}={v}\n" for k, v in {**SECRETS, **BEARERS}.items())
    )
    config.settings.crew_platform = CrewPlatformSettings(
        enabled=True, repo="app", person="mustafa", env_file=env_file
    )
    repo = config.repos[0].path
    make_repo(repo)
    # origin has a `staging` the local repo has never fetched
    origin = tmp_path / "origin.git"
    git("clone", "-q", "--bare", str(repo), str(origin), cwd=tmp_path)
    work = tmp_path / "work"
    git("clone", "-q", str(origin), str(work), cwd=tmp_path)
    git("checkout", "-q", "-b", "staging", cwd=work)
    git("commit", "-q", "--allow-empty", "-m", "staging tip", cwd=work)
    git("push", "-q", "origin", "staging", cwd=work)
    staging = git("rev-parse", "HEAD", cwd=work)
    git("remote", "add", "origin", str(origin), cwd=repo)
    clock = Clock()
    core = Core(connect(tmp_path / "db.sqlite"), clock=clock)
    capacity.sync_accounts(core, config.accounts)
    fake = FakeRuntime()
    manager = RunManager(core, config, {"claude": fake})
    fake.callbacks = manager
    probe, gitfp = FakeProbe(), FakeGit()
    manager.heartbeat.probe = probe
    manager.heartbeat.git = gitfp
    yield SimpleNamespace(
        core=core, manager=manager, fake=fake, clock=clock, probe=probe,
        config=config, staging=staging, tmp=tmp_path,
    )  # fmt: skip
    await manager.heartbeat.stop()


def loop_row(h, loop_id: str):
    return h.core.conn.execute(
        "SELECT * FROM crew_loops WHERE id = ?", (loop_id,)
    ).fetchone()


def request_rows(h, loop_id: str):
    return h.core.conn.execute(
        "SELECT * FROM crew_loop_requests WHERE loop_id = ? ORDER BY id", (loop_id,)
    ).fetchall()


async def launch(h, name="mustafa-b1", account="claude-a", note=None):
    loop_id = crew_loops.request_launch(h.core, name, "Start the loop.", account, note)
    await crew_loops.pump(h.manager)
    return loop_id, loop_row(h, loop_id)


async def test_launch_request_starts_run_in_worktree_off_origin_staging(h):
    loop_id, row = await launch(h, note="Resume: PR 12 is yours.")
    assert row["role"] == "builder" and row["status"] == "starting"
    [req] = request_rows(h, loop_id)
    assert req["verb"] == "launch" and req["done_at"] and req["result"] == "started"
    run = h.core.get_run(row["run_id"])
    assert run.status == "running" and run.account == "claude-a"
    assert run.task_id == row["task_id"]
    task = h.core.get_task(run.task_id)
    assert task.workflow == "manual" and task.title == "mustafa-b1"
    created = next(
        e for e in h.core.events_for("task", task.id) if e["kind"] == "task.created"
    )
    assert created["origin"] == "crew"
    wt = Path(run.worktree)
    assert wt.is_relative_to(h.config.settings.worktree_root)
    assert wt != h.config.repos[0].path
    assert git("rev-parse", "HEAD", cwd=wt) == h.staging
    assert run.branch == f"sb/{task.id}"
    # the prompt is exactly the start sentence and the note, nothing added
    [(_, prompt)] = h.fake.started
    assert prompt == "Start the loop.\n\nResume: PR 12 is yours."


async def test_launch_refused_when_full_not_queued(h):
    # the account is busy (max_runs 1)
    busy = await h.manager.start_task(
        h.core.create_task("other", "app").id, account="claude-a"
    )
    loop_id, row = await launch(h, account="claude-a")
    assert row["status"] == "exited" and row["run_id"] is None
    assert request_rows(h, loop_id)[0]["result"] == "capacity"
    # the daemon is full (max_concurrent_runs 2)
    await h.manager.start_task(h.core.create_task("two", "app").id)
    loop_id, row = await launch(h, name="mustafa-reviewer1", account="claude-b")
    assert row["status"] == "exited" and row["role"] == "reviewer"
    assert request_rows(h, loop_id)[0]["result"] == "capacity"
    queued = h.core.conn.execute(
        "SELECT COUNT(*) FROM tasks WHERE status = 'queued'"
    ).fetchone()[0]
    assert queued == 0
    assert h.fake.started[0][0].run_id == busy.id
    assert len(h.fake.started) == 2  # no crew loop opened


async def test_spec_full_access_skip_permissions_no_ask_and_keys(h, tmp_path):
    _, row = await launch(h)
    [(spec, _)] = h.fake.started
    assert spec.run_id == row["run_id"]
    # the daemon's config has full access and skip-permissions off
    assert spec.full_access and spec.skip_permissions and spec.no_ask
    assert spec.gh is None
    for name, value in SECRETS.items():
        assert spec.env[name] == value, name
    for name in BEARERS:  # crew door keys
        assert name not in spec.env, name
    assert spec.env["CREW_STATE_DIR"] == str(h.config.settings.db_path.parent / "crew")
    # the Claude runtime takes AskUserQuestion away
    FakeClient.instances.clear()
    git_dir, cwd = make_task(tmp_path / "claude")
    rt = ClaudeRuntime(client_factory=FakeClient)
    rt.callbacks = SimpleNamespace(
        activity=_noop, session_started=_noop, record_runtime_event=_noop
    )
    s = replace(claude_spec(cwd), git_dir=git_dir, no_ask=True)
    await rt.start(s, "go")
    options = FakeClient.instances[0].options
    assert options.disallowed_tools == ["AskUserQuestion"]
    assert "AskUserQuestion" not in options.tools
    await rt.close(s.run_id)


async def _noop(*a, **kw):
    return None


async def test_non_crew_run_has_no_crew_keys(h):
    await launch(h)
    run = await h.manager.start_task(h.core.create_task("plain", "app").id)
    spec = next(s for s, _ in h.fake.started if s.run_id == run.id)
    assert not spec.full_access and not spec.skip_permissions and not spec.no_ask
    for name in (*KEYS, "CREW_STATE_DIR"):
        assert name not in spec.env, name
    secret = {*SECRETS.values(), *BEARERS.values()}  # crew door keys
    assert not any(v in secret for v in spec.env.values())


async def test_crew_loop_exempt_from_tool_hung_and_task_cap(h):
    _, row = await launch(h)
    loop_run = row["run_id"]
    plain = await h.manager.start_task(h.core.create_task("plain", "app").id)
    for pid, run_id in ((4242, loop_run), (4343, plain.id)):
        h.fake.pids[run_id] = pid
        h.probe.cpu[pid] = 3.0
        await h.fake.open_tool(run_id, f"t-{pid}", "Bash", {"command": "crew wait"})
    acted: list[str] = []
    for _ in range(60):
        h.clock.t += timedelta(minutes=1)
        acted += await h.manager.check_stalls()
    assert loop_run not in acted
    assert plain.id in acted  # the same idle call stalls any other run
    assert h.core.get_run(loop_run).status == "running"
    budget = h.config.settings.budget.model_copy(update={"max_task_minutes": 1})
    assert usage.budget(h.core, row["task_id"], budget).cap_minutes is None
    assert usage.budget(h.core, plain.task_id, budget).cap_minutes == 1


async def test_context_tokens_stored(h):
    loop_id, row = await launch(h)
    await h.fake.report_context(row["run_id"], 123_456, 200_000)
    assert loop_row(h, loop_id)["context_tokens"] == 123_456
    [listed] = crew_loops.list_rows(h.core)
    assert listed["context_tokens"] == 123_456


async def test_stop_request_stops_run(h):
    loop_id, row = await launch(h)
    crew_loops.request_stop(h.core, loop_id, "off")
    await crew_loops.pump(h.manager)
    run = h.core.get_run(row["run_id"])
    assert run.status == "stopped"
    assert row["run_id"] in h.fake.closed
    stop = [e for e in h.core.events_for("run", run.id) if e["kind"] == "run.status"][
        -1
    ]
    assert stop["by"] == "operator" and stop["reason"] == "crew stop off"
    after = loop_row(h, loop_id)
    assert after["status"] == "stopped" and after["code"] == "off"
    assert after["stopped_at"]
    req = request_rows(h, loop_id)[-1]
    assert req["verb"] == "stop" and req["done_at"] and req["code"] == "off"
    [listed] = crew_loops.list_rows(h.core)
    assert listed["status"] == "stopped"


async def test_status_mapping(h):
    loop_id, row = await launch(h)
    run_id = row["run_id"]

    def status(loop: str = loop_id, run: str = run_id) -> str:
        listed = {r["id"]: r for r in crew_loops.list_rows(h.core, h.config)}
        got = listed[loop]
        assert got["name"] == "mustafa-b1" and got["started_at"]
        assert got["transcript"] and got["transcript"].endswith(f"sess-{run}.jsonl")
        return got["status"]

    await h.fake.open_tool(run_id, "t1", "Bash", {"command": "crew next"})
    assert status() == "busy"
    h.core.set_run_status(run_id, "waiting")
    assert status() == "waiting"
    h.core.set_run_status(run_id, "idle")
    assert status() == "idle"
    h.core.set_run_status(run_id, "running")
    h.fake.die(run_id)  # the session is gone: check_stalls ends the run
    for _ in range(3):
        h.clock.t += timedelta(minutes=1)
        await h.manager.check_stalls()
    assert h.core.get_run(run_id).status == "stopped"
    assert status() == "exited"
    other, row2 = await launch(h)
    h.core.set_run_status(row2["run_id"], "failed")
    assert status(other, row2["run_id"]) == "exited"
    assert crew_loops.role_of("mustafa-b1") == "builder"
    assert crew_loops.role_of("mustafa-reviewer1") == "reviewer"
    assert crew_loops.role_of("mustafa-briefer2") == "briefer"
    assert crew_loops.role_of("mustafa-qa1") == "qa"
    # crew door keys: crew's own grammar, `<role>-<n>`
    assert crew_loops.role_of("mustafa-reviewer-1") == "reviewer"
    assert crew_loops.role_of("reviewer-12") == "reviewer"
    assert crew_loops.role_of("mustafa-briefer") == "briefer"


# crew loop tuning
TUNED = {
    "builder": {"count": 1, "account": "claude-a"},
    "reviewer": {
        "count": 3,
        "account": "claude-b",
        "each": {
            2: {"model": "claude-fable-5-2", "effort": "low"},
            3: {"account": "claude-a", "model": "claude-fable-5-2", "effort": "low"},
        },
    },
}


def tuned(h):
    h.config.settings.crew_platform = replace_loops(h.config.settings.crew_platform)
    return h.config.settings


def replace_loops(cp):
    return CrewPlatformSettings(**{**cp.model_dump(), "loops": TUNED})


def test_each_loop_gets_its_own_account_model_and_effort(h):
    settings = tuned(h)
    t = lambda name: crew_loops.tuning_for(settings, name).model_dump()  # noqa: E731
    plain = {"account": "claude-b", "model": None, "effort": None}
    assert t("mustafa-reviewer1") == plain  # 9: not reviewer2's
    # 10: only a model and an effort named: the role's account stays
    assert t("mustafa-reviewer2") == {
        "account": "claude-b", "model": "claude-fable-5-2", "effort": "low",
    }  # fmt: skip
    assert t("mustafa-reviewer3") == {
        "account": "claude-a", "model": "claude-fable-5-2", "effort": "low",
    }  # fmt: skip
    assert t("mustafa-b1") == {"account": "claude-a", "model": None, "effort": None}
    assert t("mustafa-briefer1") == {"account": None, "model": None, "effort": None}
    assert crew_loops.account_for(settings, "mustafa-reviewer3") == "claude-a"
    assert crew_loops.account_for(settings, "mustafa-reviewer2") == "claude-b"


async def test_tuned_loop_runs_on_its_model_and_effort_and_no_other_run_does(h):
    settings = tuned(h)
    name = "mustafa-reviewer3"
    _, row = await launch(h, name=name, account=crew_loops.account_for(settings, name))
    assert row["status"] == "starting" and row["account"] == "claude-a"
    [(spec, _)] = h.fake.started
    assert (spec.model, spec.effort) == ("claude-fable-5-2", "low")  # 11
    snap = h.manager.snapshot_of(h.core.get_run(row["run_id"]))
    assert (snap.model, snap.effort) == ("claude-fable-5-2", "low")  # frozen
    # 11: a manual run that is not a crew loop keeps the default model
    other = await h.manager.start_task(
        h.core.create_task("other", "app").id, account="claude-b"
    )
    spec2 = next(s for s, _ in h.fake.started if s.run_id == other.id)
    assert spec2.model != "claude-fable-5-2" and spec2.effort != "low"


async def test_untuned_loop_keeps_its_personas_model_and_effort(h):
    tuned(h)
    plain = await h.manager.start_task(
        h.core.create_task("plain", "app").id, account="claude-b"
    )
    want = next(s for s, _ in h.fake.started if s.run_id == plain.id)
    _, row = await launch(h, name="mustafa-b1", account="claude-a")
    got = next(s for s, _ in h.fake.started if s.run_id == row["run_id"])
    assert (got.model, got.effort) == (want.model, want.effort)  # 12


def test_each_number_past_count_and_unknown_effort_refused():
    with pytest.raises(ValidationError, match=r"each\.4: no such loop"):
        CrewLoopSpec(count=3, each={4: {"account": "claude-a"}})
    with pytest.raises(ValidationError, match="effort"):
        CrewLoopSpec(count=1, effort="extreme")
    with pytest.raises(ValidationError, match="model"):
        CrewLoopSpec(count=1, model="not a model")
    with pytest.raises(ValidationError):
        CrewLoopSpec(count=1, each={1: {"count": 2}})


# end crew loop tuning
