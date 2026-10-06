"""The M5 E2E harness (Task 10): every E2E `World` can run under either
executor, a daemon crash can be armed at the points R1-R9 and R12 (spec
§4.3), a socket guard fails any non-loopback connection, and a run under
LangGraph leaves a companion artifact of what the graph did.

- The executor: `World(executor=...)`, else `SWITCHBOARD_E2E_EXECUTOR`, else
  "python" (`m4_harness.World`, fenced `# M5 Task 10`). Under LangGraph
  `World.start` hands `build(...)` a crashing saver factory: an
  `AsyncSqliteSaver` subclass that raises `m4_harness.Crash` through the
  world's current arm. Python worlds build no saver factory and import no
  LangGraph module.
- A crash: `arm(world, "R3")` makes the world's one-shot arm; the hook raises
  `m4_harness.Crash` (a BaseException: no `except Exception` on the way turns
  it into a failure question) the first time its condition holds. Once an arm
  fired, the world's `engine.kick` does nothing until `World.restart()`, so
  the "dead" daemon starts nothing; the arm stays fired, so it never fires
  again. Per-engine hooks (the run manager, the engine, the hook lifecycle) are
  patched again on every start; module hooks (`gitops`, `github_pr`) once, by
  the world's monkeypatch.
- `when()` conditions read Core directly: they run on the event loop's thread
  (the saver, an `async` hook) - never `World.call`, which would deadlock - and
  R4's (always true) is the only hook that runs in a worker thread.
- The socket guard: `install_socket_guard(monkeypatch)`; `conftest.py` installs
  it for every `test_m5_*` module and for every test under
  `SWITCHBOARD_E2E_EXECUTOR=langgraph`, and fails a test that left attempts in
  the list.
- Companions: `companion(world)` / `write_companion(world, name)`: the graph's
  distinct `(node, step, action)` trace from its saves, the distinct pauses, the
  divergence count and the guard's list, aliased as the world's artifact is.
  Compared with `artifacts/m5_graph/<name>.graph.e2e.json` unless
  `SWITCHBOARD_UPDATE_GRAPH_ARTIFACTS=1`. `conftest.py` stores a world's facts
  when it stops (the daemon is gone when the test ends).
"""

import asyncio
import contextlib
import ipaddress
import json
import os
import socket
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

import yaml

from switchboard.workflow import github_pr, gitops, records
from tests.e2e import m4_harness
from tests.e2e.m4_harness import (
    Aliases,
    Transcript,
    bare_reflog,
    enable_bare_reflog,
    gh_calls,
    notices,
)

ENV_EXECUTOR = "SWITCHBOARD_E2E_EXECUTOR"
ENV_UPDATE_GRAPH = "SWITCHBOARD_UPDATE_GRAPH_ARTIFACTS"
GRAPH_ARTIFACTS = Path(__file__).parent / "artifacts" / "m5_graph"

WORLDS: list[Any] = []  # every World started in the test (conftest clears it)

POINTS = ("R1", "R2", "R3", "R4", "R5", "R6", "R7", "R8", "R9", "R12")
WHERE = {
    "R1": "start",
    "R2": "aput",
    "R3": "aput",
    "R4": "push",
    "R5": "login",
    "R6": "create_pr",
    "R7": "finish_delivered",
    "R8": "aput",
    "R9": "aput_writes",
    "R12": "before_publish",
}
BEFORE_PUBLISH_HOOK = {
    "name": "m5-publish-check",
    "phase": "before_publish",
    "run": [sys.executable, "-c", "pass"],
}


# --- the crash arm ---------------------------------------------------------------


class CrashArm:
    """One-shot: raises m4_harness.Crash the first time `when()` holds at its
    hook, then disarms; kept across World.restart() (disarmed)."""

    def __init__(self, where: str, when: Callable[[], bool] = lambda: True) -> None:
        self.where, self.when, self.fired = where, when, False
        self.on_fire: list[Callable[[], None]] = []

    def check(self, where: str) -> None:
        if not self.fired and where == self.where and self.when():
            self.fired = True
            for callback in self.on_fire:
                callback()
            raise m4_harness.Crash(where)


class WorldArm:
    """What the saver checks: whatever arm the world holds at that moment (an
    arm made after `start` still reaches the saver `start` built)."""

    def __init__(self, world: Any) -> None:
        self.world = world

    def check(self, where: str) -> None:
        arm = self.world.crash
        if arm is not None:
            arm.check(where)


def _workflow_thread(config: Any) -> bool:
    """Arms apply to a workflow's thread, never to the acceptance's own."""
    thread = (config or {}).get("configurable", {}).get("thread_id", "")
    return str(thread).startswith("wf_")


def crashing_saver_factory(arm: Any) -> Callable[..., Any]:
    from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver

    class CrashingSaver(AsyncSqliteSaver):
        async def aput(self, config, checkpoint, metadata, new_versions):
            if _workflow_thread(config):
                arm.check("aput")  # before the save is written
            return await super().aput(config, checkpoint, metadata, new_versions)

        async def aput_writes(self, config, writes, task_id, task_path=""):
            if _workflow_thread(config):
                arm.check("aput_writes")
            return await super().aput_writes(config, writes, task_id, task_path)

    return CrashingSaver


def attach(world: Any, arm: CrashArm) -> CrashArm:
    """Wire `arm` to `world`: the first firing switches its kicks off."""
    arm.on_fire.append(lambda: setattr(world, "_m5_kicks_off", True))
    return arm


def crashed(world: Any) -> bool:
    return world.crash is not None and world.crash.fired


# --- reading Core from a hook (the event loop's thread) -----------------------------


def _wf_id(world: Any) -> str | None:
    row = world.core.conn.execute(
        "SELECT id FROM workflows ORDER BY rowid DESC LIMIT 1"
    ).fetchone()
    return None if row is None else row["id"]


def _steps(world: Any) -> list[records.Step]:
    wf = _wf_id(world)
    return [] if wf is None else records.steps_of(world.core, wf)


def _when(world: Any, point: str, holder: dict) -> Callable[[], bool]:
    def plan_started() -> bool:
        return holder.get("kind") == "plan"

    def candidate() -> bool:
        wf = _wf_id(world)
        return wf is not None and bool(records.candidates_of(world.core, wf))

    def build_done_and_frozen() -> bool:
        steps = _steps(world)
        return any(s.kind == "build" and s.state == "succeeded" for s in steps) and any(
            s.kind == "freeze" for s in steps
        )

    def plan_answered() -> bool:
        wf = _wf_id(world)
        if wf is None:
            return False
        approved = records.get_workflow(world.core, wf).approved_plan_id is not None
        return approved and any(
            s.kind == "build" and s.state == "pending" for s in _steps(world)
        )

    def push_succeeded() -> bool:
        wf = _wf_id(world)
        return wf is not None and any(
            o.kind == "push" and o.state == "succeeded"
            for o in records.ops_of(world.core, wf)
        )

    def delivered() -> bool:
        wf = _wf_id(world)
        return (
            wf is not None
            and records.get_workflow(world.core, wf).status == "delivered"
        )

    return {
        "R1": plan_started,
        "R2": build_done_and_frozen,
        "R3": candidate,
        "R5": push_succeeded,
        "R7": delivered,
        "R8": plan_answered,
        "R9": candidate,
    }.get(point, lambda: True)


# --- the hooks (patched in by `arm`) -------------------------------------------------


def _patch_start(world: Any, arm: CrashArm, holder: dict) -> None:
    """R1: after `start_step_or_wait` returned (the run started), before the
    engine recorded it on the step."""
    manager = world.manager
    real = manager.start_step_or_wait

    async def start_step_or_wait(task_id: str, launch: Any) -> Any:
        out = await real(task_id, launch)
        holder["kind"] = records.get_step(world.core, launch.step_id).kind
        arm.check("start")
        return out

    manager.start_step_or_wait = start_step_or_wait


def _patch_finish_delivered(world: Any, arm: CrashArm) -> None:
    """R7: before `finish_delivered` (the workflow is `delivered`)."""
    engine = world.engine
    real = engine.finish_delivered

    async def finish_delivered(*args: Any, **kwargs: Any) -> Any:
        arm.check("finish_delivered")
        return await real(*args, **kwargs)

    engine.finish_delivered = finish_delivered


def _patch_before_publish(world: Any, arm: CrashArm) -> None:
    """R12: after the repo's `before_publish` hooks passed, before the push."""
    hooks = world.engine.hooks
    real = hooks.before_publish

    async def before_publish(*args: Any, **kwargs: Any) -> Any:
        ok = await real(*args, **kwargs)
        if ok:
            arm.check("before_publish")
        return ok

    hooks.before_publish = before_publish


def _patch_push(world: Any, arm: CrashArm) -> None:
    """R4: after `gitops.push_sha` (the remote moved), in its worker thread."""
    real = gitops.push_sha

    def push_sha(*args: Any, **kwargs: Any) -> Any:
        out = real(*args, **kwargs)
        arm.check("push")
        return out

    world._m5_mp.setattr(gitops, "push_sha", push_sha)


def _patch_login(world: Any, arm: CrashArm) -> None:
    """R5: before `github_pr.gh_login` (the push op is `succeeded`)."""
    real = github_pr.gh_login

    async def gh_login(*args: Any, **kwargs: Any) -> Any:
        arm.check("login")
        return await real(*args, **kwargs)

    world._m5_mp.setattr(github_pr, "gh_login", gh_login)


def _patch_create_pr(world: Any, arm: CrashArm) -> None:
    """R6: after `github_pr.create_pr` (the PR exists), before its receipt."""
    real = github_pr.create_pr

    async def create_pr(*args: Any, **kwargs: Any) -> Any:
        url = await real(*args, **kwargs)
        arm.check("create_pr")
        return url

    world._m5_mp.setattr(github_pr, "create_pr", create_pr)


def arm(world: Any, point: str) -> CrashArm:
    """The world's one-shot arm at `point` (R1-R9, R12), at any time before
    or after `start`. A second arm is allowed once the first one fired."""
    if point not in POINTS:
        raise ValueError(f"no crash point {point!r}; one of {POINTS}")
    if world.crash is not None and not world.crash.fired:
        raise AssertionError("the world already has an armed crash")
    holder: dict[str, str] = {}
    made = attach(world, CrashArm(WHERE[point], _when(world, point, holder)))
    world.crash = made
    if point == "R1":
        _per_engine(world, lambda: _patch_start(world, made, holder))
    elif point == "R7":
        _per_engine(world, lambda: _patch_finish_delivered(world, made))
    elif point == "R12":
        enable_before_publish_hook(world)
        _per_engine(world, lambda: _patch_before_publish(world, made))
    elif point == "R4":
        _patch_push(world, made)
    elif point == "R5":
        _patch_login(world, made)
    elif point == "R6":
        _patch_create_pr(world, made)
    return made  # R2, R3, R8, R9: the crashing saver


def _per_engine(world: Any, patch: Callable[[], None]) -> None:
    """A hook on an object each start rebuilds: applied now when the daemon
    runs, and again after every start (`started`)."""
    world._m5_engine_patches.append(patch)
    if world.client is not None:
        patch()


def enable_before_publish_hook(world: Any) -> None:
    """The repo's `before_publish` workspace hook (a command that passes), so
    R12 has a hook to run; before `start` (repos.yaml is read at start)."""
    path = world.cfg / "repos.yaml"
    data = yaml.safe_load(path.read_text())
    hooks = data["repos"][0].setdefault("hooks", [])
    if BEFORE_PUBLISH_HOOK not in hooks:
        assert world.client is None, "add the before_publish hook before start"
        hooks.append(dict(BEFORE_PUBLISH_HOOK))
        path.write_text(yaml.safe_dump(data))


def enable_reflog(world: Any) -> None:
    """The bare remote keeps a reflog from now on (`effects.remote_updates`)."""
    enable_bare_reflog(world)


# --- what `World.start` calls (fenced in m4_harness) ---------------------------------


def build_kwargs(world: Any) -> dict[str, Any]:
    """Extra keywords for `build(...)`: under LangGraph the crashing saver
    factory, following whatever arm the world holds."""
    if world.executor != "langgraph":
        return {}
    return {"saver_factory": crashing_saver_factory(WorldArm(world))}


def started(world: Any) -> None:
    """The world's daemon is built (its lifespan not yet entered, so no kick of
    `recover` escapes): register the world, the kick switch, the per-engine
    hooks."""
    if world not in WORLDS:
        WORLDS.append(world)
    world._m5_kicks_off = False
    real_kick = world.engine.kick

    def kick(wf_id: str) -> Any:
        if world._m5_kicks_off:  # the daemon is "dead" until World.restart()
            return None
        return real_kick(wf_id)

    world.engine.kick = kick
    for patch in world._m5_engine_patches:
        patch()


# --- the socket guard ----------------------------------------------------------------

_LOCAL_NAMES = {"localhost", "localhost.localdomain"}


def _local(family: int, address: Any) -> bool:
    if family == socket.AF_UNIX:
        return True
    if family not in (socket.AF_INET, socket.AF_INET6):
        return False
    host = address[0] if isinstance(address, tuple) else address
    if isinstance(host, bytes):
        host = host.decode()
    if host in _LOCAL_NAMES:
        return True
    try:
        return ipaddress.ip_address(str(host).split("%")[0]).is_loopback
    except ValueError:
        return False  # a name: it would be resolved to somewhere else


def _describe(family: int, address: Any) -> str:
    if isinstance(address, tuple) and len(address) >= 2:
        return f"{family.name} {address[0]}:{address[1]}"
    return f"{family.name} {address!r}"


def install_socket_guard(monkeypatch: Any) -> list[str]:
    """Every non-loopback connect is recorded (the returned list) and refused
    with OSError; loopback and AF_UNIX pass. Idempotent within a test.
    (M5 final fix B: so are a name lookup through `socket.getaddrinfo` and a
    non-loopback `sendto`.)"""
    present = getattr(socket.socket.connect, "_sb_guard", None)
    if present is not None:
        return present
    seen: list[str] = []
    real_connect = socket.socket.connect
    real_connect_ex = socket.socket.connect_ex
    real_create = socket.create_connection

    def refuse(label: str) -> None:
        seen.append(label)
        raise OSError(f"outbound connection to {label} refused by the M5 harness")

    def connect(self: socket.socket, address: Any) -> Any:
        if not _local(self.family, address):
            refuse(_describe(self.family, address))
        return real_connect(self, address)

    def connect_ex(self: socket.socket, address: Any) -> Any:
        if not _local(self.family, address):
            refuse(_describe(self.family, address))
        return real_connect_ex(self, address)

    def create_connection(address: Any, *args: Any, **kwargs: Any) -> Any:
        host, port = address[0], address[1]  # before any name is resolved
        if not _local(socket.AF_INET, (host, port)):
            label = f"{host}:{port}"
            if isinstance(host, str) and _is_ip(host):
                label = f"AF_INET {label}"
            refuse(label)
        return real_create(address, *args, **kwargs)

    # M5 final fix B (security M6): DNS and UDP egress fail the test too. A
    # name is refused before it reaches the resolver (None, a bind, and IP
    # literals resolve locally); a datagram to a non-loopback address is
    # refused before it is sent (both sendto signatures).
    real_getaddrinfo = socket.getaddrinfo
    real_sendto = socket.socket.sendto

    def getaddrinfo(host: Any, port: Any, *args: Any, **kwargs: Any) -> Any:
        if host is not None:
            name = host.decode() if isinstance(host, bytes) else str(host)
            if name not in _LOCAL_NAMES and not _is_ip(name.split("%")[0]):
                seen.append(f"DNS {name}:{port}")
                raise socket.gaierror(
                    socket.EAI_NONAME,
                    f"name resolution of {name} refused by the M5 harness",
                )
        return real_getaddrinfo(host, port, *args, **kwargs)

    def sendto(self: socket.socket, data: Any, *args: Any) -> Any:
        address = args[-1] if args else None
        if not _local(self.family, address):
            refuse(f"UDP {_describe(self.family, address)}")
        return real_sendto(self, data, *args)

    # end M5 final fix B
    connect._sb_guard = seen  # type: ignore[attr-defined]
    monkeypatch.setattr(socket.socket, "connect", connect)
    monkeypatch.setattr(socket.socket, "connect_ex", connect_ex)
    monkeypatch.setattr(socket, "create_connection", create_connection)
    # M5 final fix B
    monkeypatch.setattr(socket, "getaddrinfo", getaddrinfo)
    monkeypatch.setattr(socket.socket, "sendto", sendto)
    # end M5 final fix B
    return seen


def _is_ip(host: str) -> bool:
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return False
    return True


def outbound() -> list[str]:
    """The installed guard's list (empty when none is installed)."""
    return list(getattr(socket.socket.connect, "_sb_guard", []))


# --- effects: what the delivery did, for crash-and-restart comparisons ---------------


def effects(world: Any) -> dict:
    """The effects a restart must not duplicate. `runs_per_step`: `{"<seq>:
    <kind>": runs}` for the steps that ran; `candidates`: `[[seq, status]]`;
    `remote_updates`: reflog entries of the delivery's branch (needs
    `enable_reflog` before the first push); `prs`: `gh pr create` calls;
    `notices`: first lines of the Telegram notice rows; `outputs_accepted`:
    `{kind: n}`; `hook_runs`: hook run rows of the workflow; `diverged`: the
    graph threads' divergence count."""

    def read() -> dict:
        core = world.core
        wf = records.get_workflow(core, _wf_id(world))
        runs: dict[str, int] = {}
        for step in records.steps_of(core, wf.id):
            n = core.conn.execute(
                "SELECT COUNT(*) FROM runs WHERE step_id = ?", (step.id,)
            ).fetchone()[0]
            if n:
                runs[f"{step.seq}:{step.kind}"] = n
        accepted: dict[str, int] = {}
        for row in core.conn.execute(
            "SELECT o.kind, COUNT(*) FROM step_outputs o"
            " JOIN workflow_steps s ON s.id = o.step_id"
            " WHERE s.workflow_id = ? AND o.status = 'accepted' GROUP BY o.kind",
            (wf.id,),
        ):
            accepted[row[0]] = row[1]
        hooks = core.conn.execute(
            "SELECT COUNT(*) FROM hook_runs WHERE workflow_id = ?", (wf.id,)
        ).fetchone()[0]
        diverged = core.conn.execute(
            "SELECT COALESCE(SUM(diverged), 0) FROM graph_threads"
        ).fetchone()[0]
        return {
            "branch": wf.branch,
            "runs_per_step": runs,
            "candidates": [
                [c.seq, c.status] for c in records.candidates_of(core, wf.id)
            ],
            "outputs_accepted": accepted,
            "hook_runs": hooks,
            "diverged": diverged,
        }

    got = world.call(read)
    branch = got.pop("branch")
    got["remote_updates"] = len(bare_reflog(world, branch))
    got["prs"] = len(gh_calls(world, "pr", "create"))
    got["notices"] = [n["text"] for n in notices(world)]
    return got


# --- the graph companion -------------------------------------------------------------


SETTLE_SECONDS = 2.0


async def _read_facts(world: Any) -> dict:
    # The graph saves its last pause after the work Core shows is done: wait
    # (bounded; never cancelling the engine's tasks) until the engine is idle,
    # so two runs of one scenario read the same saves.
    idle = asyncio.ensure_future(world.engine.settle())
    await asyncio.wait({idle}, timeout=SETTLE_SECONDS)
    core = world.core
    executor = world.engine._executors.get("langgraph")
    rows = core.conn.execute(
        "SELECT * FROM graph_threads ORDER BY created_at, rowid"
    ).fetchall()
    trace: list[list] = []
    pauses: list[dict] = []
    for row in rows:
        if executor is None or executor.store is None:
            continue
        _, graph = executor._graph(row["graph"])
        config = {"configurable": {"thread_id": row["thread_id"]}}
        snaps = [s async for s in graph.aget_state_history(config)]
        for snap in reversed(snaps):  # oldest first
            values = snap.values or {}
            if not values:  # the empty save LangGraph writes for the input
                continue
            trace.append(
                [
                    values.get("last_node"),
                    values.get("step_id"),
                    values.get("last_action"),
                ]
            )
            for pause in snap.interrupts or ():
                payload = pause.value if isinstance(pause.value, dict) else {}
                key = list(payload.get("key") or [])
                if key[:1] == ["hold"]:
                    key = ["hold"]  # the mark's hash differs per run
                pauses.append(
                    {
                        "key": key,
                        "reason": payload.get("reason"),
                        "step_id": payload.get("step_id"),
                        "run_id": payload.get("run_id"),
                        "question_id": payload.get("question_id"),
                    }
                )
    return {
        "threads": len(rows),
        "trace": trace,
        "pauses": pauses,
        "diverged": sum(r["diverged"] for r in rows),
    }


def cache_facts(world: Any) -> None:
    """Read the graph's facts while the daemon runs (conftest calls this
    before `World.stop`; the daemon is gone when the test ends)."""
    if world.client is None or world.executor != "langgraph":
        return
    with contextlib.suppress(Exception):  # a read that failed keeps the last facts
        world._m5_facts = world.call(lambda: asyncio.wait_for(_read_facts(world), 20))


def _facts(world: Any) -> dict | None:
    cache_facts(world)
    return world._m5_facts


def _distinct(items: list) -> list:
    seen: set[str] = set()
    out = []
    for item in items:
        key = json.dumps(item, sort_keys=True)
        if key not in seen:
            seen.add(key)
            out.append(item)
    return out


def _clean(world: Any, value: Any) -> Any:
    """`value` aliased as the world's artifact is, on a copy of its aliases:
    the world's own numbering (and so its artifact) never changes."""
    transcript = Transcript(world.tmp)
    transcript._ids = dict(world.transcript._ids)
    aliases = Aliases(transcript)
    aliases.seen, aliases.counts = dict(world.aliases.seen), dict(world.aliases.counts)
    aliases.scan(value)
    return transcript.clean(value)


def has_graph(world: Any) -> bool:
    facts = _facts(world)
    return bool(facts and facts["threads"])


def graph_trace(world: Any) -> list:
    """The distinct `(node, step, action)` of the graph's saves, oldest first."""
    facts = _facts(world)
    return _clean(world, _distinct(facts["trace"] if facts else []))


def companion(world: Any) -> dict:
    facts = _facts(world) or {"trace": [], "pauses": [], "diverged": 0}
    return _clean(
        world,
        {
            "trace": _distinct(facts["trace"]),
            "interrupts": _distinct(facts["pauses"]),
            "diverged": facts["diverged"],
            "outbound_connections": outbound(),
        },
    )


def write_companion(world: Any, name: str) -> Path:
    """`artifacts/m5_graph/<name>.graph.e2e.json`: written with
    SWITCHBOARD_UPDATE_GRAPH_ARTIFACTS=1, otherwise compared."""
    path = GRAPH_ARTIFACTS / f"{name}.graph.e2e.json"
    rendered = json.dumps(companion(world), sort_keys=True, indent=2) + "\n"
    if os.environ.get(ENV_UPDATE_GRAPH) == "1":
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(rendered)
    assert path.exists(), f"{path} missing: run with {ENV_UPDATE_GRAPH}=1"
    assert rendered == path.read_text(), f"{name}: the graph companion differs"
    world._m5_companioned = True
    return path


def parity_env(monkeypatch: Any) -> None:
    """For an M5 test that runs an M4 scenario function under LangGraph: the
    executor environment on, the artifact-update switch off (conftest drops it
    for non-M5 modules only)."""
    monkeypatch.setenv(ENV_EXECUTOR, "langgraph")
    monkeypatch.delenv("SWITCHBOARD_UPDATE_ARTIFACTS", raising=False)


# M5 Task 14 -------------------------------------------------------------------------
# Helpers for the executor-pinning, question-bridge and capacity scenarios: a world
# that changes its executor setting between restarts, several workflows in one world,
# draft deliveries, and what the graph saves file holds.


def focus(world: Any, wf_id: str) -> str:
    """Make `wf_id` the delivery the world's helpers (`step`, `question`,
    `snapshot`, ...) read; returns it."""
    world.wf_id = wf_id
    return wf_id


def switch_executor(world: Any, name: str) -> None:
    """The operator edits `delivery.executor` in switchboard.yaml; the next
    `World.restart()` reads it. The world's own executor follows, so a LangGraph
    start builds the harness's saver factory and the companion reads the saves."""
    path = world.cfg / "switchboard.yaml"
    data = yaml.safe_load(path.read_text())
    data["delivery"]["executor"] = name
    path.write_text(yaml.safe_dump(data))
    world.executor = name


def admit_draft(world: Any, title: str, body: str) -> tuple[str, str]:
    """A dashboard delivery admitted as a draft (no executor is chosen until it
    starts): `(task_id, workflow_id)`. The world's focus does not move."""
    from switchboard.workflow import intake

    async def go() -> Any:
        brief = intake.FormSource().capture(
            title=title, repo="app", body=body, now=world.core.clock()
        )
        return await intake.admit_delivery(
            world.engine,
            brief,
            personas=intake.DeliveryPersonas(),
            admitted_by="operator",
            via="api",
            start=False,
        )

    got = world.call(go)
    assert not got.started and got.error is None, got
    return got.task.id, got.workflow_id


def start_draft(world: Any, task_id: str) -> str:
    """Start a draft (what `start_delivery` does for the operator's Start); the
    world focuses on it, and its workflow id is returned."""
    from switchboard.workflow import intake

    world.call(intake.start_delivery, world.engine, task_id, by="operator", via="api")
    world.settle()
    wf = world.call(records.workflow_for_task, world.core, task_id)
    return focus(world, wf.id)


def admitted_event(world: Any, wf_id: str) -> dict:
    """The workflow's `workflow.admitted` event data: the executor, its graph
    version and why."""
    (event,) = events_of(world, wf_id, "workflow.admitted")
    return {k: event[k] for k in ("executor", "executor_version", "executor_reason")}


def events_of(world: Any, wf_id: str, kind: str) -> list[dict]:
    return [
        e
        for e in world.call(world.core.events_for, "workflow", wf_id)
        if e["kind"] == kind
    ]


def thread_row(world: Any, wf_id: str) -> dict | None:
    """The workflow's `graph_threads` row as plain facts (None: no thread)."""

    def read() -> dict | None:
        row = records.graph_thread(world.core, wf_id)
        if row is None:
            return None
        return {
            "graph": row.graph,
            "thread_id": row.thread_id,
            "generation": row.generation,
            "invocations": row.invocations,
            "diverged": row.diverged,
            "node": row.position.get("node"),
            "interrupt": row.position.get("interrupt"),
            "position": dict(row.position),
        }

    return world.call(read)


def thread_count(world: Any) -> int:
    def read() -> int:
        row = world.core.conn.execute("SELECT COUNT(*) FROM graph_threads").fetchone()
        return row[0]

    return world.call(read)


def save_counts(world: Any, wf_id: str) -> dict[str, int]:
    """What the workflow's thread has in the graph saves file: `saves` (one per
    save LangGraph wrote) and `writes` (the pending writes), read through a
    read-only connection of its own (the saver's connection is never shared)."""
    (saved,) = _saves_rows(
        world, wf_id, "SELECT COUNT(*) FROM checkpoints WHERE thread_id = ?"
    )[0]
    (written,) = _saves_rows(
        world, wf_id, "SELECT COUNT(*) FROM writes WHERE thread_id = ?"
    )[0]
    return {"saves": saved, "writes": written}


def _saves_rows(world: Any, wf_id: str, sql: str) -> list[tuple]:
    """`sql` on the workflow's thread (every `?` is its thread id) in the saves
    file, through a read-only connection of its own."""
    import sqlite3

    from switchboard.workflow.graph import saves

    thread = thread_row(world, wf_id)
    assert thread is not None, f"{wf_id} has no graph thread"
    path = saves.saves_path(world.config.settings)
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=10)
    try:
        return conn.execute(sql, (thread["thread_id"],) * sql.count("?")).fetchall()
    finally:
        conn.close()


def resume_values(world: Any, wf_id: str) -> list[Any]:
    """Every resume value the thread was ever sent, decoded with the strict
    serializer: the saver keeps them as `__resume__` pending writes."""
    from switchboard.workflow.graph import saves

    serde = saves.strict_serde()
    rows = _saves_rows(
        world,
        wf_id,
        "SELECT type, value FROM writes WHERE thread_id = ?"
        " AND channel = '__resume__' ORDER BY rowid",
    )
    return [serde.loads_typed((kind, value)) for kind, value in rows]


def saves_contain(world: Any, wf_id: str, needle: bytes) -> bool:
    """Whether `needle` appears anywhere in the thread's saves or pending
    writes (the raw serialized bytes): an answer's text must never."""
    rows = _saves_rows(
        world,
        wf_id,
        "SELECT value FROM writes WHERE thread_id = ? UNION ALL"
        " SELECT checkpoint FROM checkpoints WHERE thread_id = ? UNION ALL"
        " SELECT CAST(metadata AS BLOB) FROM checkpoints WHERE thread_id = ?",
    )
    return any(needle in bytes(row[0] or b"") for row in rows)


def task_detail(world: Any, task_id: str) -> dict:
    r = world.api("GET", f"/api/tasks/{task_id}")
    assert r.status_code == 200, r.text
    return r.json()


def runs_per_step(world: Any, wf_id: str) -> dict[str, int]:
    """`{"<seq>:<kind>": runs}` for the workflow's steps that ran (`effects`
    reads the newest workflow; a world with several reads one by id)."""

    def read() -> dict[str, int]:
        out: dict[str, int] = {}
        for step in records.steps_of(world.core, wf_id):
            n = world.core.conn.execute(
                "SELECT COUNT(*) FROM runs WHERE step_id = ?", (step.id,)
            ).fetchone()[0]
            if n:
                out[f"{step.seq}:{step.kind}"] = n
        return out

    return world.call(read)


def question_rows(world: Any, wf_id: str) -> list[list]:
    """`[source, kind, status]` of every question of the workflow: its own
    (`workflow`) and its runs' (`run`), oldest first within each."""

    def read() -> list[list]:
        conn = world.core.conn
        own = conn.execute(
            "SELECT kind, status FROM workflow_questions WHERE workflow_id = ?"
            " ORDER BY rowid",
            (wf_id,),
        ).fetchall()
        runs = conn.execute(
            "SELECT q.kind, q.status FROM questions q JOIN runs r ON r.id = q.run_id"
            " JOIN workflows w ON w.task_id = r.task_id WHERE w.id = ?"
            " ORDER BY q.rowid",
            (wf_id,),
        ).fetchall()
        return [["workflow", r["kind"], r["status"]] for r in own] + [
            ["run", r["kind"], r["status"]] for r in runs
        ]

    return world.call(read)


# end M5 Task 14


# M5 Task 15
# The graph saves file on disk, for the loss and tampering worlds: every helper
# but `arm_when` runs while the daemon is stopped, on its own plain sqlite3
# connection (the test owns the state dir then). Nothing is ever removed: a
# file moved aside is renamed beside itself, with its side files.

SIDE_SUFFIXES = ("-wal", "-shm", "-journal")


def side_files(path: Path) -> list[str]:
    """The SQLite side files next to `path` that exist, by suffix."""
    return [s for s in SIDE_SUFFIXES if os.path.lexists(f"{path}{s}")]


def move_aside(path: Path, label: str) -> Path:
    """The operator's fix: `path` and its side files renamed to
    `<name>.<label>` (and `<name>.<label>-wal`, ...) beside it."""
    aside = path.with_name(f"{path.name}.{label}")
    assert not os.path.lexists(aside), f"{aside} exists"
    for suffix in ("", *SIDE_SUFFIXES):
        if os.path.lexists(f"{path}{suffix}"):
            os.rename(f"{path}{suffix}", f"{aside}{suffix}")
    return aside


def save_rows(path: Path) -> dict[str, dict[str, int]]:
    """`{thread_id: {"checkpoints": n, "writes": n}}` of a saves file."""
    import sqlite3

    conn = sqlite3.connect(path)
    try:
        out: dict[str, dict[str, int]] = {}
        for table in ("checkpoints", "writes"):
            for tid, n in conn.execute(
                f"SELECT thread_id, COUNT(*) FROM {table} GROUP BY thread_id"
            ):
                out.setdefault(tid, {"checkpoints": 0, "writes": 0})[table] = n
        return out
    finally:
        conn.close()


def newest_save(path: Path, thread_id: str) -> tuple[str, str, bytes]:
    """`(checkpoint_id, type, checkpoint)` of the thread's newest save."""
    import sqlite3

    conn = sqlite3.connect(path)
    try:
        row = conn.execute(
            "SELECT checkpoint_id, type, checkpoint FROM checkpoints"
            " WHERE thread_id = ? AND checkpoint_ns = ''"
            " ORDER BY checkpoint_id DESC LIMIT 1",
            (thread_id,),
        ).fetchone()
    finally:
        conn.close()
    assert row is not None, f"no save of {thread_id} in {path}"
    return row[0], row[1], bytes(row[2])


def tamper_newest_save(
    path: Path, thread_id: str, blob: bytes, *, type_tag: str | None = None
) -> str:
    """Raw SQL while the daemon is stopped: the thread's newest save blob
    becomes `blob` (and its type tag `type_tag`); returns its checkpoint_id."""
    import sqlite3

    save_id, tag, _ = newest_save(path, thread_id)
    conn = sqlite3.connect(path)
    try:
        conn.execute(
            "UPDATE checkpoints SET type = ?, checkpoint = ? WHERE thread_id = ?"
            " AND checkpoint_ns = '' AND checkpoint_id = ?",
            (type_tag or tag, blob, thread_id, save_id),
        )
        conn.commit()
    finally:
        conn.close()
    return save_id


def arm_when(world: Any, where: str, when: Callable[[], bool]) -> CrashArm:
    """A one-shot arm at a saver hook ("aput" or "aput_writes") under the
    test's own condition (read Core directly: it runs on the loop's thread)."""
    if where not in ("aput", "aput_writes"):
        raise ValueError(f"no saver hook {where!r}")
    if world.crash is not None and not world.crash.fired:
        raise AssertionError("the world already has an armed crash")
    made = attach(world, CrashArm(where, when))
    world.crash = made
    return made


def wait_parked(world: Any, seconds: float = 30, **match: Any) -> dict:
    """Wait until the workflow's thread is recorded paused at await_outcome
    with a pause whose payload has `match` (run_id=..., question_id=...).
    An agent's turn or an answer that lands before the pause skips it, so a
    companion would depend on which came first: act only after this."""

    def parked() -> dict | None:
        thread = world.call(records.graph_thread, world.core, world._wf())
        pos = thread.position if thread is not None else {}
        pause = pos.get("interrupt")
        if pos.get("node") != "await_outcome" or not isinstance(pause, dict):
            return None
        return pause if all(pause.get(k) == v for k, v in match.items()) else None

    return world.wait(parked, f"the graph paused on {match}", seconds)


# end M5 Task 15


# M5 Task 13
# Task 13's helpers (the restart points R1-R9 and R12, the X1/X2 rulings):
# - `play_delivery`: the operator and the agents until the delivery is done,
#   restarting the daemon once after an armed crash fired (`on_crash` reads
#   Core first, while the "dead" daemon still answers); every daemon's
#   runtimes are kept, so `run_starts` counts each run's CLI starts across the
#   restart;
# - `graph_starts`: how many saves start the thread from START (the T10
#   finding: an R2, R3 or R9 crash leaves `next=()`, so the executor starts
#   the thread again from Core's initial state rather than replaying a node);
# - `write_group_artifact`: one world's transcript under `<group>.<key>` of
#   `artifacts/<name>.e2e.json`, as `m4_harness.write_world_artifact` does
#   for `worlds`;
# - `settle_within`: the engine's settle, bounded and never cancelling (a
#   deadlock fails the test instead of hanging it);
# - `SaveGate` / `use_save_gate`: a saver that, once, holds the invocation
#   right after a save whose state matches (between two nodes), until the
#   test releases it;
# - `save_count`, `thread_position`: the thread's saves and Core's position.
import threading  # noqa: E402
import time  # noqa: E402

DEFAULT_CRITERIA = ["POST /queue answers 409 for a locked task"]


def play_delivery(
    world: Any,
    agents: Any,
    *,
    on_crash: Callable[[], None] | None = None,
    seconds: float = 150.0,
) -> dict:
    """Approve the plan gate; plan, build (`commit_build`) and approve the
    review, each run once; after an armed crash fired, `on_crash()` then one
    `World.restart()`. Returns {"restarted": bool, "runtimes": [each
    daemon's runtimes]}."""
    seen: set[str] = set()
    restarted = False
    runtimes = [world.runtimes]
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if crashed(world) and not restarted:
            world.settle()
            if on_crash is not None:
                on_crash()
            world.restart()
            runtimes.append(world.runtimes)
            restarted = True
            continue
        if world.workflow()["status"] == "delivered" and (
            restarted or not crashed(world)
        ):
            return {"restarted": restarted, "runtimes": runtimes}
        q = world.question()
        if q is not None and q["body"].get("gate") == "plan" and q["id"] not in seen:
            seen.add(q["id"])
            assert world.answer(q["id"], {"action": "approve"}).status_code == 200
        for kind in ("plan", "build", "review"):
            step = world.step(kind, "running")
            run = step and world.run_of(step)
            if run and run["status"] == "running" and run["id"] not in seen:
                seen.add(run["id"])
                # the graph parks at await_outcome first ("agent working"),
                # so its saves do not depend on how fast the agent answers
                world.settle()
                if crashed(world) and not restarted:  # it died: restart first
                    seen.discard(run["id"])
                    break
                if kind == "plan":
                    agents.plan(run, criteria=DEFAULT_CRITERIA)
                elif kind == "build":
                    m4_harness.commit_build(agents, run)
                else:
                    agents.review(run, verdict="approved")
                agents.finish(run)
        time.sleep(0.05)
    raise AssertionError("the delivery did not finish")


def run_starts(world: Any, runtimes: list[dict]) -> dict[str, dict[str, int]]:
    """`{"<seq>:<kind>": {"started": n, "resumed": n}}`: the CLI starts and
    resumes of each step's runs, over every daemon's fake runtimes."""
    started: dict[str, int] = {}
    resumed: dict[str, int] = {}
    for rts in runtimes:
        for rt in rts.values():
            for spec, _ in getattr(rt, "started", ()):
                started[spec.run_id] = started.get(spec.run_id, 0) + 1
            for spec, _ in getattr(rt, "resumed", ()):
                resumed[spec.run_id] = resumed.get(spec.run_id, 0) + 1

    def read() -> dict[str, dict[str, int]]:
        out: dict[str, dict[str, int]] = {}
        for step in records.steps_of(world.core, _wf_id(world)):
            ids = [
                r[0]
                for r in world.core.conn.execute(
                    "SELECT id FROM runs WHERE step_id = ?", (step.id,)
                )
            ]
            if ids:
                out[f"{step.seq}:{step.kind}"] = {
                    "started": sum(started.get(i, 0) for i in ids),
                    "resumed": sum(resumed.get(i, 0) for i in ids),
                }
        return out

    return world.call(read)


def graph_starts(world: Any) -> int:
    """Saves that start the thread at START (every one, not distinct)."""
    facts = _facts(world) or {"trace": []}
    return sum(1 for node, _, _ in facts["trace"] if node == "__start__")


def write_group_artifact(world: Any, name: str, group: str, key: str) -> None:
    """The world's transcript under `<group>.<key>` of
    `artifacts/<name>.e2e.json`: written with SWITCHBOARD_UPDATE_ARTIFACTS=1
    (the other keys kept), otherwise compared with the committed entry."""
    path = m4_harness.ARTIFACTS / f"{name}.e2e.json"
    steps = json.loads(json.dumps(world.transcript.steps))
    if os.environ.get("SWITCHBOARD_UPDATE_ARTIFACTS") == "1":
        data = json.loads(path.read_text()) if path.exists() else {group: {}}
        data.setdefault(group, {})[key] = steps
        path.write_text(json.dumps(data, sort_keys=True, indent=2) + "\n")
    assert path.exists(), f"{path} missing: run with SWITCHBOARD_UPDATE_ARTIFACTS=1"
    committed = json.loads(path.read_text()).get(group, {})
    assert key in committed, f"{name}: no committed {group}.{key}"
    assert json.dumps(committed[key], sort_keys=True) == json.dumps(
        steps, sort_keys=True
    ), f"{name}: {group}.{key} differs from the committed artifact"


def settle_within(world: Any, seconds: float = 30.0) -> bool:
    """True when every piece of kicked work finished within `seconds`; never
    cancels the engine's tasks (a deadlock leaves them, and fails the test)."""

    async def go() -> bool:
        idle = asyncio.ensure_future(world.engine.settle())
        done, _ = await asyncio.wait({idle}, timeout=seconds)
        return bool(done)

    return world.call(go)


class SaveGate:
    """Holds the workflow thread's invocation once, right after the first
    save whose state `when(values)` accepts (the next node has not started),
    until `release`. `held` is set when it holds (any thread can wait on it)."""

    def __init__(self, when: Callable[[dict], bool]) -> None:
        self.when = when
        self.fired = False
        self.held = threading.Event()
        self._open: asyncio.Event | None = None

    async def after_save(self, values: dict) -> None:
        if self.fired or not self.when(values):
            return
        self.fired = True
        self._open = asyncio.Event()
        self.held.set()
        await self._open.wait()

    def release(self, world: Any) -> None:
        opened = self._open
        assert opened is not None, "the gate never held"
        world.call(opened.set)


def gated_saver_factory(world: Any, gate: SaveGate) -> Callable[..., Any]:
    base = crashing_saver_factory(WorldArm(world))

    class GatedSaver(base):  # type: ignore[misc, valid-type]
        async def aput(self, config, checkpoint, metadata, new_versions):
            out = await super().aput(config, checkpoint, metadata, new_versions)
            if _workflow_thread(config):
                await gate.after_save(dict(checkpoint.get("channel_values") or {}))
            return out

    return GatedSaver


def use_save_gate(world: Any, gate: SaveGate, monkeypatch: Any) -> None:
    """`world`'s daemons save through `gated_saver_factory` (before start)."""
    module = sys.modules[__name__]
    real = module.build_kwargs

    def kwargs(w: Any) -> dict[str, Any]:
        got = real(w)
        if w is world:
            got["saver_factory"] = gated_saver_factory(w, gate)
        return got

    monkeypatch.setattr(module, "build_kwargs", kwargs)


async def thread_saves(world: Any) -> int:
    """The saves of the delivery's graph thread (its current generation); on
    the daemon's loop."""
    thread = records.graph_thread(world.core, _wf_id(world))
    if thread is None:
        return 0
    ex = world.engine._executors["langgraph"]
    _, graph = ex._graph(thread.graph)
    cfg = {"configurable": {"thread_id": thread.thread_id}}
    return len([s async for s in graph.aget_state_history(cfg)])


def save_count(world: Any) -> int:
    """`thread_saves` from the test's thread."""
    return world.call(thread_saves, world)


def thread_position(world: Any) -> dict:
    """Core's record of where the delivery's graph thread stands."""
    thread = world.call(records.graph_thread, world.core, _wf_id(world))
    assert thread is not None, "the delivery has no graph thread"
    return dict(thread.position)


# end M5 Task 13


# M5 Task 12
# The parity companions (every M4 scenario world under LangGraph). A pause on
# an agent run in progress ("agent working", "reviewer working") is a race in
# M4's fakes, not a graph fact: a scripted or test-finished run can end while
# the invocation is still writing the save of the node that started it, so
# `await_outcome` either pauses on the running run or reads its outcome and
# goes on. Core records the same either way (the M4 artifact is compared byte
# for byte); the parity companion leaves those pauses out, so two runs of one
# scenario write the same file. M5 scenarios (names `m5_*`, `test_m5_*`) keep
# T10's companion, every pause included.
_t10_companion = companion
_t10_write_companion = write_companion


def run_wait(pause: dict) -> bool:
    """A pause on an agent run in progress (its run id set)."""
    return pause.get("run_id") is not None


def parity_companion(world: Any) -> dict:
    """T10's companion without the run-in-progress pauses (`run_wait`)."""
    facts = _facts(world) or {"trace": [], "pauses": [], "diverged": 0}
    pauses = [p for p in facts["pauses"] if not run_wait(p)]
    return _clean(
        world,
        {
            "trace": _distinct(facts["trace"]),
            "interrupts": _distinct(pauses),
            "diverged": facts["diverged"],
            "outbound_connections": outbound(),
        },
    )


def is_parity_name(name: str) -> bool:
    """A companion named after an M4 scenario (not an M5 one)."""
    return not name.startswith(("m5_", "test_m5_"))


def companion(world: Any) -> dict:  # Task 12 rebinds Task 10's
    if getattr(world, "_m5_parity", False):
        return parity_companion(world)
    return _t10_companion(world)


def write_companion(world: Any, name: str) -> Path:  # rebound too
    """Task 10's `write_companion`; an M4 scenario's companion is the parity
    one (Task 10's looks `companion` up when it runs). A companion that
    differs fails with the tail of the diff."""
    world._m5_parity = is_parity_name(name)
    try:
        return _t10_write_companion(world, name)
    except AssertionError as exc:
        path = GRAPH_ARTIFACTS / f"{name}.graph.e2e.json"
        if not path.exists():
            raise
        import difflib

        rendered = json.dumps(companion(world), sort_keys=True, indent=2)
        diff = difflib.unified_diff(
            path.read_text().splitlines(),
            rendered.splitlines(),
            "committed",
            "this run",
            n=1,
            lineterm="",
        )
        raise AssertionError(f"{exc}\n" + "\n".join(list(diff)[-60:])) from exc


# end M5 Task 12
