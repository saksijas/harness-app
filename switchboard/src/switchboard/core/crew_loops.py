"""Crew loops Switchboard hosts (088 T13, spec §7).

`switchboard crew-loop launch|stop` (Task 14) cannot reach the running daemon,
so it writes `crew_loop_requests` rows; the app tick calls `pump` every second
and the daemon consumes them. A crew loop is a manual task whose one run is a
`crew_loop` run (RunManager: `_crew_loop`): a worktree off `origin/staging`,
full access with skip-permissions, no AskUserQuestion, and the operator's
crew keys plus CREW_STATE_DIR (`crew_env`). Those keys reach crew-loop runs
and nothing else.

089: a loop runs on its account's provider (`provider_of`): a Codex account
gives a Codex run (full access is Codex's `danger-full-access` sandbox with
approvals `never`; its questions are declined unasked, `runtimes/codex.py`).

A launch never queues: no room (the shared slot or the account) answers
`capacity` and the tick holds the loop itself.
"""

import asyncio
import logging
import os
import re
import shlex
import weakref
from pathlib import Path
from typing import TYPE_CHECKING, Any, TypedDict

from switchboard.config import CrewLoopTuning
from switchboard.core import account_state as st
from switchboard.core import capacity, crew_platform_keys
from switchboard.core.service import Core

if TYPE_CHECKING:
    from switchboard.core.runs import RunManager

log = logging.getLogger(__name__)

STAGING_BASE = "origin/staging"
ABBREVIATIONS = {"b": "builder"}
_locks: "weakref.WeakKeyDictionary[Any, asyncio.Lock]" = weakref.WeakKeyDictionary()


class LoopRow(TypedDict):
    id: str
    name: str
    status: str
    transcript: str | None
    context_tokens: int | None
    started_at: str | None
    session_id: str | None  # 088 R3: the shim's `sessionId`


def role_of(name: str) -> str:
    """`<prefix>-<role><n>` -> role: `mustafa-b1` is builder,
    `mustafa-reviewer1` reviewer; crew's own `mustafa-reviewer-1` too."""
    bare = re.sub(r"-?\d+$", "", name)  # crew door keys: `<role>-<n>`
    word = bare.rsplit("-", 1)[-1].lower()
    return ABBREVIATIONS.get(word, word) or "unknown"


def request_launch(
    core: Core, name: str, prompt: str, account: str | None, resume_note: str | None
) -> str:
    loop_id = _new_id()
    at = core.now()
    with core.tx():
        core.conn.execute(
            "INSERT INTO crew_loops (id, name, role, account, status, prompt,"
            " resume_note) VALUES (?, ?, ?, ?, 'requested', ?, ?)",
            (loop_id, name, role_of(name), account, prompt, resume_note),
        )
        core.conn.execute(
            "INSERT INTO crew_loop_requests (verb, loop_id, at)"
            " VALUES ('launch', ?, ?)",
            (loop_id, at),
        )
    return loop_id


# 088 R3
def account_for(settings: Any, name: str) -> str | None:
    """The account `crew_platform.loops` names for the loop (its own under
    `each`, else its role's; by its name: `mustafa-b1` a builder), else None
    (any Claude account). 089: any provider's account."""
    return tuning_for(settings, name).account


# crew loop tuning
def number_of(name: str) -> int | None:
    """`mustafa-reviewer2` -> 2; None when the name ends in no number."""
    m = re.search(r"(\d+)$", name)
    return int(m[1]) if m else None


def tuning_for(settings: Any, name: str) -> CrewLoopTuning:
    """The account, model and effort config names for the loop (all None
    when its role is not in `crew_platform.loops`)."""
    spec = settings.crew_platform.loops.get(role_of(name))
    return spec.tuning(number_of(name)) if spec is not None else CrewLoopTuning()


# end crew loop tuning


def loop_of_session(core: Core, session_id: str) -> Any | None:
    """The loop whose latest run has this session, or None."""
    return core.conn.execute(
        "SELECT l.* FROM crew_loops l JOIN runs r ON r.id = l.run_id"
        " WHERE r.session_id = ? ORDER BY l.started_at DESC, l.rowid DESC LIMIT 1",
        (session_id,),
    ).fetchone()


def request_resume(core: Core, loop_id: str, prompt: str) -> None:
    """`claude --bg --resume SID ... continue`: the same loop (its task) runs
    again and resumes its session; the pump sees its `task_id` set.
    089: `prompt` (crew's `continue`) goes in `resume_note`; `prompt` keeps
    crew's launch prompt, which a fresh session restates when the old one
    cannot be resumed (`RunManager._stopped_fallback`)."""
    with core.tx():
        core.conn.execute(
            "UPDATE crew_loops SET status = 'requested', resume_note = ?,"
            " code = NULL, stopped_at = NULL WHERE id = ?",
            (prompt, loop_id),
        )
        core.conn.execute(
            "INSERT INTO crew_loop_requests (verb, loop_id, at)"
            " VALUES ('launch', ?, ?)",
            (loop_id, core.now()),
        )


# end 088 R3


def request_stop(core: Core, loop_id: str, code: str) -> int:
    """The request's id (088 T15 fix 1: Stop now waits for it)."""
    with core.tx():
        cur = core.conn.execute(
            "INSERT INTO crew_loop_requests (verb, loop_id, code, at)"
            " VALUES ('stop', ?, ?, ?)",
            (loop_id, code, core.now()),
        )
    return int(cur.lastrowid or 0)


# 088 T15 fix 1
async def settle(
    manager: "RunManager", req_ids: list[int], timeout: float
) -> dict[int, str]:
    """Pump until these requests are done (another pump may hold the lock)
    or `timeout` passes; {request id: result} for the done ones."""
    core = manager.core
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while True:
        await pump(manager)
        marks = ",".join("?" * len(req_ids))
        rows = core.conn.execute(
            f"SELECT id, result FROM crew_loop_requests WHERE id IN ({marks})"
            " AND done_at IS NOT NULL",
            req_ids,
        ).fetchall() if req_ids else []  # fmt: skip
        done = {int(r["id"]): str(r["result"] or "") for r in rows}
        if len(done) == len(req_ids) or loop.time() >= deadline:
            return done
        await asyncio.sleep(0.1)


# end 088 T15 fix 1


def _new_id() -> str:
    from switchboard.core.service import new_id

    return new_id("cl")


# --- what RunManager and usage ask --------------------------------------------


def loop_for_task(core: Core, task_id: str) -> Any | None:
    """The crew loop whose task this is, or None (every other task)."""
    return core.conn.execute(
        "SELECT * FROM crew_loops WHERE task_id = ?", (task_id,)
    ).fetchone()


def is_loop_run(core: Core, run_id: str) -> bool:
    """A run of a crew loop's task (its first run or a later one): the same
    task decides the spec (`RunManager._crew_loop`) and the exemptions."""
    return (
        core.conn.execute(
            "SELECT 1 FROM crew_loops l JOIN runs r ON r.task_id = l.task_id"
            " WHERE r.id = ?",
            (run_id,),
        ).fetchone()
        is not None
    )


def crew_env(settings: Any) -> dict[str, str]:
    """The crew lane's env: every crew key `crew_platform_keys.resolve` finds
    and CREW_STATE_DIR. Only a crew loop's spec carries it. 088 crew lane
    fix: PATH starts with the lane's bin (`crew`, install_crew_bin)."""
    keys = crew_platform_keys.resolve(settings.crew_platform)
    # crew door keys: no loop's jobs bearer in a session (crew's
    # job_session_env); JO_CREW_TOKEN, the session's own, stays
    prefix = crew_platform_keys.LOOP_BEARER_PREFIX
    env = {k: v for k, v in keys.values.items() if not k.startswith(prefix)}
    env["CREW_STATE_DIR"] = str(settings.db_path.parent / "crew")
    # 088 crew lane fix
    lane_bin = install_crew_bin(
        settings.db_path.parent / "crew" / LANE_BIN,
        getattr(settings.crew_platform, "python", None),
    )
    env["PATH"] = f"{lane_bin}{os.pathsep}{os.environ.get('PATH', os.defpath)}"
    # end 088 crew lane fix
    return env


# 088 crew lane fix: the role skills call `crew` (the platform's
# `scripts/crew/crew.py`, `pnpm crew`); the lane's own bin holds that command.
# Never the tick's `<state>/crew/bin`, whose `claude` is the tick's shim.
LANE_BIN = "lane-bin"
CREW_LANE_INSTRUCTIONS = (
    "You are the operator's crew loop, run by Switchboard in the crew lane "
    "(as the operator's own session on this host would be). This checkout's "
    "agent setup (CLAUDE.md / AGENTS.md, rules, skills) and the role skill "
    "your prompt names are your instructions: follow that role skill. You "
    "publish yourself as the role skill says (git push, gh, `crew post`); "
    "each such command is recorded. `crew` is on your PATH."
)


def crew_script(python: str | None) -> str:
    """The `crew` command: crew.py of the checkout it runs in."""
    py = shlex.quote(str(python or "python3"))
    return (
        "#!/bin/sh\n"
        "# Switchboard crew lane (088): the platform's crew CLI, as `pnpm crew`\n"
        'root="$(git rev-parse --show-toplevel)" || exit 2\n'
        f'exec {py} -I "$root/scripts/crew/crew.py" "$@"\n'
    )


def install_crew_bin(bin_dir: Path, python: str | None) -> Path:
    """Write `<bin_dir>/crew` (0755) when it differs; idempotent."""
    bin_dir.mkdir(parents=True, exist_ok=True)
    path = bin_dir / "crew"
    text = crew_script(python)
    try:
        same = path.read_text() == text
    except OSError:
        same = False
    if not same:
        tmp = path.with_name("crew.tmp")
        tmp.write_text(text)
        tmp.chmod(0o755)
        tmp.replace(path)
    elif path.stat().st_mode & 0o777 != 0o755:
        path.chmod(0o755)
    return bin_dir


# end 088 crew lane fix


def record_context(core: Core, run_id: str, used_tokens: int) -> None:
    with core.tx():
        core.conn.execute(
            "UPDATE crew_loops SET context_tokens = ? WHERE task_id ="
            " (SELECT task_id FROM runs WHERE id = ?)",
            (used_tokens, run_id),
        )


# --- the list -----------------------------------------------------------------


def _transcript(
    config_dir: Path | None, cwd: str | None, sid: str | None
) -> str | None:
    """Where the Claude CLI keeps the session (`projects/<cwd slug>/<id>.jsonl`
    under the account's config dir); no file is read."""
    if config_dir is None or not cwd or not sid:
        return None
    slug = re.sub(r"[^A-Za-z0-9]", "-", cwd)
    return str(config_dir / "projects" / slug / f"{sid}.jsonl")


def _status(row: Any) -> str:
    """The loop's status from its row and its run's state (no I/O)."""
    if row["status"] == "stopped":  # stopped by request
        return "stopped"
    if row["r_id"] is None:  # requested, starting, or refused (`exited`)
        return str(row["status"])
    state = row["r_status"]
    if state == "waiting":
        return "waiting"
    if state == "idle":
        return "idle"
    if state in ("starting", "running"):
        return "busy"
    # done, failed, or stopped by anything but a request (a session that
    # went away is stopped by check_stalls)
    return "exited"


def list_rows(core: Core, config: Any = None) -> list[LoopRow]:
    """Every loop, newest first, from the database only (the CLI reads it
    out of process). With `config`, each row names its transcript.
    089: only a Claude account's run has one (a Codex thread keeps no Claude
    transcript; crew warns `context unread` and never rotates it)."""
    accounts: dict[str, Path] = (
        {a.alias: a.config_dir for a in config.accounts if a.provider == "claude"}
        if config is not None
        else {}
    )
    out: list[LoopRow] = []
    for row in core.conn.execute(
        "SELECT l.*, r.id AS r_id, r.status AS r_status,"
        " r.session_id AS r_session, r.worktree AS r_worktree,"
        " r.account AS r_account FROM crew_loops l"
        " LEFT JOIN runs r ON r.id = l.run_id"
        " ORDER BY l.started_at IS NULL, l.started_at DESC, l.rowid DESC"
    ).fetchall():
        out.append(
            LoopRow(
                id=row["id"],
                name=row["name"],
                status=_status(row),
                transcript=_transcript(
                    accounts.get(row["r_account"]), row["r_worktree"], row["r_session"]
                ),
                context_tokens=row["context_tokens"],
                started_at=row["started_at"],
                session_id=row["r_session"],  # 088 R3
            )
        )
    return out


# --- the pump -----------------------------------------------------------------


async def pump(manager: "RunManager") -> None:
    """Consume the open requests, oldest first. One pump at a time per
    manager (a launch can take a while: the worktree's fetch)."""
    lock = _locks.setdefault(manager, asyncio.Lock())
    if lock.locked():
        return
    async with lock:
        core = manager.core
        rows = core.conn.execute(
            "SELECT * FROM crew_loop_requests WHERE done_at IS NULL ORDER BY id"
        ).fetchall()
        for req in rows:
            try:
                if req["verb"] == "launch":
                    result = await _launch(manager, req["loop_id"])
                else:
                    result = await _stop(manager, req["loop_id"], req["code"])
            except Exception as exc:
                log.exception("crew loop request %s failed", req["id"])
                result = f"error: {exc}"[:500]
                _set(core, req["loop_id"], status="exited")
            with core.tx():
                core.conn.execute(
                    "UPDATE crew_loop_requests SET done_at = ?, result = ?"
                    " WHERE id = ?",
                    (core.now(), result, req["id"]),
                )
        await _ended(manager)  # 088 T17


# 088 T17
async def _ended(manager: "RunManager") -> None:
    """A loop whose run ended by itself is `exited` once. A failed run is a
    stop crew could not record: reported (`crew_view.loop_stopped`) as
    `error: run failed`; any other end is crew's to report (its record)."""
    from switchboard.core import crew_view

    core = manager.core
    rows = core.conn.execute(
        "SELECT l.id, l.name, l.run_id, r.status AS r_status FROM crew_loops l"
        " JOIN runs r ON r.id = l.run_id WHERE l.status = 'starting'"
        " AND r.status IN ('done', 'failed', 'stopped')"
    ).fetchall()
    for row in rows:
        _set(core, row["id"], status="exited", stopped_at=core.now())
        if row["r_status"] == "failed":
            await crew_view.loop_stopped(
                core, manager, row["name"], "error: run failed",
                source="run", run_id=row["run_id"],
            )  # fmt: skip


# end 088 T17


def _set(core: Core, loop_id: str, **cols: Any) -> None:
    sets = ", ".join(f"{k} = ?" for k in cols)
    with core.tx():
        core.conn.execute(
            f"UPDATE crew_loops SET {sets} WHERE id = ?", (*cols.values(), loop_id)
        )


# 089
def provider_of(config: Any, account: str | None) -> str:
    """The runtime a loop on `account` runs on: its provider (`claude` or
    `codex`); `claude` when none is named or the alias is not configured
    (`_room` then finds no room)."""
    if account is None:
        return "claude"
    return next((a.provider for a in config.accounts if a.alias == account), "claude")


# end 089


def _room(manager: "RunManager", account: str | None) -> bool:
    """The shared slot is free and the account (any Claude one when none is
    named) can take a run now. 089: on the account's own provider."""
    if not manager.global_slot_free():
        return False
    core = manager.core
    exclude = (
        [s.alias for s in st.list_states(core) if s.alias != account]
        if account is not None
        else []
    )
    selection = capacity.select_account(
        core,
        provider_of(manager.config, account),  # 089: was "claude"
        exclude=exclude,
        skip_percent=manager.config.settings.usage_skip_percent,
    )
    return selection.alias is not None


async def _launch(manager: "RunManager", loop_id: str) -> str:
    core = manager.core
    loop = core.conn.execute(
        "SELECT * FROM crew_loops WHERE id = ?", (loop_id,)
    ).fetchone()
    if loop is None:
        return "error: no such loop"
    if loop["status"] != "requested":
        return f"error: loop is {loop['status']}"
    # 088 T15 fix 1: a tick already running launches nothing once the host is
    # stopped or paused (its shim reports the failure to crew)
    from switchboard.core import crew_host

    if (host := crew_host.state(core)) != "running":
        _set(core, loop_id, status="exited", stopped_at=core.now())
        return f"host {host}"
    # end 088 T15 fix 1
    if loop["task_id"] is not None:  # 088 R3: a resume
        # crew-loop leak fix: a task closed since (replaced) launches fresh
        if core.get_task(loop["task_id"]).status == "active":
            return await _resume(manager, loop)
        _set(core, loop_id, task_id=None, run_id=None)
    # crew-loop leak fix
    await _close_replaced(manager, loop["name"], loop_id)
    # end crew-loop leak fix
    if not _room(manager, loop["account"]):
        _set(core, loop_id, status="exited", stopped_at=core.now())
        return "capacity"
    settings = manager.config.settings.crew_platform
    if not settings.repo:
        _set(core, loop_id, status="exited", stopped_at=core.now())
        return "error: crew_platform.repo is not set"
    runtime = provider_of(manager.config, loop["account"])  # 089
    task = core.create_task(
        loop["name"], settings.repo, workflow="manual", origin="crew",
        runtime=runtime,  # 089: the task's runtime is its account's provider
    )  # fmt: skip
    _set(core, loop_id, task_id=task.id, status="starting", started_at=core.now())
    prompt = loop["prompt"]
    if loop["resume_note"]:
        prompt = f"{prompt}\n\n{loop['resume_note']}"
    try:
        run = await manager.start_task(
            task.id, runtime=runtime, prompt=prompt, account=loop["account"]
        )  # 089: runtime
    except Exception:
        await _close_task(manager, task.id)
        raise
    if run is None:  # no room after all: never left queued
        await _close_task(manager, task.id)
        _set(core, loop_id, status="exited", stopped_at=core.now())
        return "capacity"
    _set(core, loop_id, run_id=run.id, account=run.account)
    if run.status in ("failed", "stopped", "done"):
        _set(core, loop_id, status="exited", stopped_at=core.now())
        return f"error: run {run.status}"
    return "started"


# 088 R3
async def _resume(manager: "RunManager", loop: Any) -> str:
    """A new run of the loop's task resuming its last run's session (on that
    run's account; `RunManager` falls back to a fresh session elsewhere)."""
    core = manager.core
    old = core.get_run(loop["run_id"])
    if not _room(manager, old.account):
        _set(core, loop["id"], status="exited", stopped_at=core.now())
        return "capacity"
    _set(core, loop["id"], status="starting", started_at=core.now())
    run = await manager.start_task(
        loop["task_id"], runtime=old.runtime,
        prompt=loop["resume_note"] or loop["prompt"],  # 089: crew's resume text
        account=old.account, resume_from=old,
    )  # fmt: skip
    if run is None:
        _set(core, loop["id"], status="exited", stopped_at=core.now())
        return "capacity"
    _set(core, loop["id"], run_id=run.id, account=run.account)
    if run.status in ("failed", "stopped", "done"):
        _set(core, loop["id"], status="exited", stopped_at=core.now())
        return f"error: run {run.status}"
    return "started"


# end 088 R3


async def _close_task(manager: "RunManager", task_id: str) -> None:
    """crew-loop leak fix: through `RunManager.close_task`, which also removes
    the worktree (`set_task_status` alone left a full checkout per launch)."""
    try:
        await manager.close_task(task_id, "cancelled")
    except Exception:
        log.exception("closing crew loop task %s failed", task_id)


# crew-loop leak fix
async def _close_replaced(manager: "RunManager", name: str, keep_id: str) -> None:
    """A fresh launch replaces this name's earlier loops: crew resumes only
    the latest one (its session), so the ended ones' tasks close now and
    their worktrees go. A loop still live (`starting`, `busy`, ...) is left."""
    rows = manager.core.conn.execute(
        "SELECT l.task_id FROM crew_loops l JOIN tasks t ON t.id = l.task_id"
        " WHERE l.name = ? AND l.id != ? AND l.status IN ('exited', 'stopped')"
        " AND t.status = 'active'",
        (name, keep_id),
    ).fetchall()
    for row in rows:
        await _close_task(manager, row["task_id"])


# end crew-loop leak fix


async def _stop(manager: "RunManager", loop_id: str, code: str | None) -> str:
    core = manager.core
    loop = core.conn.execute(
        "SELECT * FROM crew_loops WHERE id = ?", (loop_id,)
    ).fetchone()
    if loop is None:
        return "error: no such loop"
    _set(core, loop_id, status="stopped", code=code, stopped_at=core.now())
    if loop["run_id"] is not None:
        await manager.stop(loop["run_id"], reason=f"crew stop {code}", by="operator")
    return "stopped"
