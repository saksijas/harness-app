"""LangGraph's startup acceptance (M5 spec §7.5, E25) and the doctor's
LangGraph lines (§9.3).

The daemon runs ``run_acceptance`` at start, only when ``needed``: ``import``,
``pins``, ``licences``, ``tracing``, ``graph saves`` and ``self-test``, in that
order and bounded by one timeout. LangGraph is used only when every check
passed; otherwise new deliveries use python with the first failure as the
reason, and workflows pinned to LangGraph wait. Importing this module imports
no LangGraph code.

The doctor runs as root on a server. It opens ``switchboard.db`` and the saves
file only read-only and immutable (S4): never ``store.connect`` (migrates and
writes the install secret) nor ``SaveStore.open`` (writes PRAGMAs and the
schema), and never a plain ``mode=ro`` open, which on a stopped WAL database
creates ``-wal``/``-shm`` files (root-owned: the daemon would be locked out).
An immutable open ignores the WAL, so while the daemon runs the doctor reads
the main file only and says so. It shows the daemon's last
``executor.acceptance`` event instead of running a graph as root.
"""

from __future__ import annotations

import asyncio
import dataclasses
import functools
import importlib.metadata
import json
import os
import sqlite3
import stat
import sys  # M5 final fix B
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, TypedDict

from switchboard.core.store import iso, utcnow
from switchboard.workflow.graph import deps, saves
from switchboard.workflow.graph.saves import SaveStore

if TYPE_CHECKING:
    from switchboard.config import Config, Settings
    from switchboard.core.service import Core
    from switchboard.doctor import Check

CHECKS = ("import", "pins", "licences", "tracing", "graph saves", "self-test")
# The daemon records each run as core.record_event(*EVENT_SUBJECT, EVENT_KIND,
# **acceptance.as_event()); the doctor reads the latest by kind.
EVENT_KIND = "executor.acceptance"
EVENT_SUBJECT = ("daemon", "langgraph")
ENV_FILE = "/etc/switchboard/env"
NOT_STARTED = (
    "not started (the setting is python and no workflow is pinned to langgraph)"
)
REINSTALL = "reinstall Switchboard from its lock file"
UNINSTALL = "uninstall the distribution named (Switchboard uses LangGraph as a library)"
SELFTEST_FIX = (
    "the installed LangGraph does not behave as this build pins it: "
    f"{REINSTALL}; delivery.executor: python keeps working meanwhile"
)
_LICENCE_MARKS = ("is not MIT-licensed", "as a library only")
# Never unpickled: the strict serializer refuses the tag before decoding.
_PICKLED_NONE = b"\x80\x04N."
_LC_ROW = json.dumps(
    {
        "lc": 1,
        "type": "constructor",
        "id": ["langchain_core", "messages", "HumanMessage"],
        "kwargs": {"content": "self-test"},
    }
).encode()


@dataclass(frozen=True)
class AcceptanceCheck:
    name: str
    ok: bool
    detail: str
    fix: str = ""


@dataclass(frozen=True)
class Acceptance:
    checks: tuple[AcceptanceCheck, ...]
    at: str

    @property
    def passed(self) -> bool:
        return bool(self.checks) and all(c.ok for c in self.checks)

    @property
    def reason(self) -> str:
        """The first failed check as "<name>: <detail>"; "" when passed."""
        if not self.checks:
            return NOT_STARTED
        bad = next((c for c in self.checks if not c.ok), None)
        return f"{bad.name}: {bad.detail}" if bad is not None else ""

    def as_event(self) -> dict[str, Any]:
        return {
            "passed": self.passed,
            "reason": self.reason,
            "at": self.at,
            "checks": [dataclasses.asdict(c) for c in self.checks],
        }


def needed(core: Core, settings: Settings) -> bool:
    """E25: the setting is langgraph, or a non-terminal workflow is pinned to it."""
    if settings.delivery.executor == "langgraph":
        return True
    from switchboard.workflow import records

    marks = ",".join("?" * len(records.TERMINAL))
    row = core.conn.execute(
        "SELECT 1 FROM workflows WHERE executor = 'langgraph'"
        f" AND status NOT IN ({marks}) LIMIT 1",
        tuple(records.TERMINAL),
    ).fetchone()
    return row is not None


def not_started() -> Acceptance:
    return Acceptance((), at=iso(utcnow()))


def _not_run(name: str, why: str) -> AcceptanceCheck:
    return AcceptanceCheck(name, False, f"not run ({why})")


def _split(problems: list[str]) -> tuple[list[str], list[str]]:
    """deps.installed_problems' lines as (pins, licences)."""
    licences = [p for p in problems if any(m in p for m in _LICENCE_MARKS)]
    return [p for p in problems if p not in licences], licences


def _from(name: str, problems: list[str], ok: str, fix: str) -> AcceptanceCheck:
    if problems:
        return AcceptanceCheck(name, False, "; ".join(problems), fix)
    return AcceptanceCheck(name, True, ok)


def _pinned() -> str:
    return ", ".join(f"{n} {v}" for n, v in deps.PINS.items())


async def run_acceptance(
    path: Path,
    *,
    env: Mapping[str, str],
    dists: Any = importlib.metadata,
    timeout: float = 10.0,
    store_factory: Callable[[Path], Any] = SaveStore.open,
    state_dir: Path,
) -> tuple[Acceptance, SaveStore | None]:
    """Every check in order; the store comes back open only when all passed.
    The whole run is bounded by `timeout`: the check it stops is failed and
    the rest are not run (a hung self-test is a failed self-test)."""
    done: list[AcceptanceCheck] = []
    opened: list[SaveStore] = []
    try:
        async with asyncio.timeout(timeout):
            await _run(Path(path), Path(state_dir), env, dists, store_factory,
                       done, opened)  # fmt: skip
    except TimeoutError:
        left = CHECKS[len(done) :]
        if left:
            done.append(
                AcceptanceCheck(
                    left[0], False, f"timed out after {timeout:g} s", SELFTEST_FIX
                )
            )
            done.extend(_not_run(n, "the acceptance timed out") for n in left[1:])
    result = Acceptance(tuple(done), at=iso(utcnow()))
    store = opened[0] if opened else None
    if store is not None and not result.passed:
        await store.close()
        store = None
    return result, store


async def _run(
    path: Path,
    state_dir: Path,
    env: Mapping[str, str],
    dists: Any,
    store_factory: Callable[[Path], Any],
    done: list[AcceptanceCheck],
    opened: list[SaveStore],
) -> None:
    try:  # in a thread, so a hung import is bounded too
        await asyncio.to_thread(deps.require_langgraph)
    except Exception as exc:  # deps names the module
        done.append(AcceptanceCheck("import", False, str(exc) or type(exc).__name__,
                                    REINSTALL))  # fmt: skip
        done.extend(_not_run(n, "import failed") for n in CHECKS[1:])
        return
    done.append(AcceptanceCheck("import", True, "LangGraph imports, tracing off"))
    try:
        pins, licences = _split(deps.installed_problems(dists))
    except Exception as exc:
        pins = licences = [f"the installed distributions cannot be read ({exc})"]
    done.append(_from("pins", pins, _pinned(), REINSTALL))
    done.append(
        _from("licences", licences,
              "MIT direct dependencies, no LangGraph server distribution", UNINSTALL)
    )  # fmt: skip
    done.append(
        _from("tracing", deps.tracing_problems(dict(env)),
              "no tracing switch, key or endpoint", f"remove it from {ENV_FILE}")
    )  # fmt: skip
    if failed := next((c.name for c in done if not c.ok), None):
        done.extend(_not_run(n, f"{failed} failed") for n in CHECKS[4:])
        return
    saves_check = await _graph_saves(path, state_dir, store_factory, opened)
    done.append(saves_check)
    if not saves_check.ok:
        done.append(_not_run("self-test", "graph saves failed"))
        return
    try:
        done.append(await selftest())
    except Exception as exc:
        done.append(AcceptanceCheck("self-test", False,
                                    f"raised {type(exc).__name__}: {exc}",
                                    SELFTEST_FIX))  # fmt: skip


async def _graph_saves(
    path: Path,
    state_dir: Path,
    store_factory: Callable[[Path], Any],
    opened: list[SaveStore],
) -> AcceptanceCheck:
    name = "graph saves"
    state = state_dir.resolve()
    if state not in path.resolve().parents:  # S5 (Settings checks it too)
        return AcceptanceCheck(
            name, False, f"{path} is outside the state dir {state_dir}",
            "point delivery.graph_saves at a file in the state dir, or remove it",
        )  # fmt: skip
    try:
        store = await store_factory(path)
    except saves.SaveFileProblem as exc:
        detail, _, fix = str(exc).partition("; fix: ")
        return AcceptanceCheck(name, False, detail, fix)
    except Exception as exc:
        return AcceptanceCheck(
            name, False, f"{path} cannot be opened ({type(exc).__name__}: {exc})",
            saves._fix(path).removeprefix("fix: "),
        )  # fmt: skip
    opened.append(store)
    answer = await store.quick_check()
    if answer != "ok":
        return AcceptanceCheck(name, False, f"{path}: quick_check: {answer}",
                               saves._fix(path).removeprefix("fix: "))  # fmt: skip
    return AcceptanceCheck(name, True, f"{path}: quick_check ok")


# --- the self-test: Task 1's contract as one probe ----------------------------


class _SelfTestState(TypedDict, total=False):
    n: int
    seen: str


class _Crash(BaseException):
    """A shutdown in the middle of a node (only ever raised here)."""


async def selftest() -> AcceptanceCheck:
    """Task 1's contract on an in-memory saver: the interrupt payload and
    ``next``; resume re-runs the interrupted node from its start;
    ``durability="sync"`` keeps the save before a node that crashes; nodes
    run in child tasks of the invoker (X1); ``pickle`` and ``json`` tags are
    refused (S1). Each failed expectation becomes part of the detail."""
    problems: list[str] = []
    try:
        problems += await _graph_problems()
    except Exception as exc:
        problems.append(f"the probe graph raised {type(exc).__name__}: {exc}")
    problems += _serializer_problems()
    if problems:
        return AcceptanceCheck("self-test", False, "; ".join(problems), SELFTEST_FIX)
    return AcceptanceCheck(
        "self-test", True,
        "interrupt, resume, sync saves, child-task nodes and the strict "
        "serializer behave as pinned",
    )  # fmt: skip


async def _graph_problems() -> list[str]:
    deps.require_langgraph()
    import aiosqlite
    from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver
    from langgraph.graph import END, START, StateGraph
    from langgraph.types import Command, interrupt

    problems: list[str] = []
    payload = {"key": ["self-test"], "question_id": "q_self_test"}
    entered: list[str] = []
    tasks: list[Any] = []
    crash = [False]
    invoker = asyncio.current_task()

    async def first(state: _SelfTestState) -> dict[str, Any]:
        entered.append("first")
        tasks.append(asyncio.current_task())
        return {"n": state.get("n", 0) + 1}

    async def second(state: _SelfTestState) -> dict[str, Any]:
        entered.append("second")
        tasks.append(asyncio.current_task())
        if crash[0]:
            raise _Crash()
        got = interrupt(payload)
        return {"seen": got["cause"]}

    builder = StateGraph(_SelfTestState)
    builder.add_node("first", first)
    builder.add_node("second", second)
    builder.add_edge(START, "first")
    builder.add_edge("first", "second")
    builder.add_edge("second", END)
    async with aiosqlite.connect(":memory:") as conn:
        saver = AsyncSqliteSaver(conn, serde=saves.strict_serde())
        await saver.setup()
        graph = builder.compile(checkpointer=saver)
        cfg: Any = {"configurable": {"thread_id": "self-test"}}
        await graph.ainvoke({"n": 0}, cfg, durability="sync")
        snap = await graph.aget_state(cfg)
        if tuple(snap.next) != ("second",):
            problems.append(f"an interrupted graph reports next {tuple(snap.next)}")
        if [i.value for i in snap.interrupts] != [payload]:
            problems.append("the interrupt payload is not reported")
        out = await graph.ainvoke(
            Command(resume={"cause": "kick"}), cfg, durability="sync"
        )
        if out.get("seen") != "kick":
            problems.append("the resume value does not reach the interrupted node")
        if entered != ["first", "second", "second"]:
            problems.append(
                "resume does not re-run the interrupted node from its start"
                f" (ran {entered})"
            )
        snap = await graph.aget_state(cfg)
        if snap.next or snap.interrupts:
            problems.append("a finished graph still reports a next node")
        crash[0] = True
        crashed: Any = {"configurable": {"thread_id": "self-test-crash"}}
        try:
            await graph.ainvoke({"n": 0}, crashed, durability="sync")
            problems.append("a crash inside a node does not reach the invoker")
        except _Crash:
            pass
        snap = await graph.aget_state(crashed)
        if snap.values.get("n") != 1 or tuple(snap.next) != ("second",):
            problems.append('durability="sync" loses the save before a crashed node')
    if any(t is invoker for t in tasks):
        problems.append("a node runs in the invoking task (X1 needs child tasks)")
    return problems


def _serializer_problems() -> list[str]:
    serde = saves.strict_serde()
    out = []
    for tag, data in (("pickle", _PICKLED_NONE), ("json", _LC_ROW)):
        try:
            serde.loads_typed((tag, data))
        except Exception:
            continue
        out.append(f"a {tag}-tagged graph save is accepted")
    return out


# --- the doctor lines (spec §9.3) -----------------------------------------------


def _known_graphs() -> frozenset[str]:
    """The graph versions this build has (graph/spec.py GRAPHS; none before
    it exists)."""
    try:
        from switchboard.workflow.graph import spec as graph_spec  # no LangGraph
    except ImportError:
        return frozenset()
    return frozenset(graph_spec.GRAPHS)


def _read_only(path: Path) -> sqlite3.Connection:
    """S4: read-only and immutable: no -wal, no -shm, no lock, no write."""
    return sqlite3.connect(f"{path.absolute().as_uri()}?mode=ro&immutable=1", uri=True)


def _stale_note(path: Path) -> str:
    try:
        live = os.lstat(path.with_name(path.name + "-wal")).st_size > 0
    except OSError:
        live = False
    if not live:
        return ""
    return (
        " (read from the main database file: the daemon's writes since its"
        " last checkpoint are not shown)"
    )


@dataclass(frozen=True)
class _Pinned:
    wf_id: str
    status: str
    version: str | None
    diverged: int


@dataclass(frozen=True)
class _Db:
    present: bool
    migrated: bool = False
    pinned: tuple[_Pinned, ...] = ()
    acceptance: dict[str, Any] | None = None
    note: str = ""

    def active(self) -> list[_Pinned]:
        from switchboard.workflow import records

        return [p for p in self.pinned if p.status not in records.TERMINAL]


def _read_db(path: Path) -> _Db:
    if not path.is_file():
        return _Db(present=False)
    conn = _read_only(path)
    try:
        tables = {
            r[0]
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        cols = {r[1] for r in conn.execute("PRAGMA table_info(workflows)")}
        migrated = "graph_threads" in tables and "executor_version" in cols
        rows: list[Any] = []
        if migrated:
            rows = conn.execute(
                "SELECT w.id, w.status, w.executor_version, COALESCE(g.diverged, 0)"
                " FROM workflows w LEFT JOIN graph_threads g ON g.workflow_id = w.id"
                " WHERE w.executor = 'langgraph' ORDER BY w.id"
            ).fetchall()
        acceptance = None
        if "events" in tables:
            row = conn.execute(
                "SELECT data_json FROM events WHERE kind = ? ORDER BY id DESC LIMIT 1",
                (EVENT_KIND,),
            ).fetchone()
            acceptance = json.loads(row[0]) if row else None
    finally:
        conn.close()
    return _Db(
        present=True,
        migrated=migrated,
        pinned=tuple(_Pinned(*r) for r in rows),
        acceptance=acceptance,
        note=_stale_note(path),
    )


def _repair(daemon_user: str, wf_id: str) -> str:
    return f"sudo -u {daemon_user} switchboard workflow executor {wf_id} python"


# M5 final fix B (product P2-2): each FAIL and WARN of these lines ends with
# commands to run, as deploy/README.md runs them on a server (root, systemd,
# `sudo -u <daemon user>`) or as README.md runs them on a laptop (the user
# who runs `switchboard serve`). PASS lines are unchanged.
UNIT = "switchboard"  # deploy/switchboard.service
DEPLOY_PYTHON = "/opt/switchboard/python"  # deploy/README.md, "Updating"


def _install_dir() -> str:
    """The `switchboard/` directory whose virtualenv runs this doctor (on a
    server /opt/switchboard/app/switchboard, deploy/README.md step 3)."""
    venv = Path(sys.prefix)
    if venv.name == ".venv":
        return str(venv.parent)
    return "<the switchboard/ directory of your checkout>"


def _restart(server: bool) -> str:
    return f"systemctl restart {UNIT}" if server else "restart `switchboard serve`"


def _reinstall(server: bool) -> str:
    """deploy/README.md's install command ("Updating"); `uv sync` also removes
    what the lock does not list (a LangGraph server distribution)."""
    if server:
        sync = f"UV_PYTHON_INSTALL_DIR={DEPLOY_PYTHON} uv sync --frozen --no-dev"
        who = ", as root"
    else:
        sync, who = "uv sync --frozen", ""
    return (
        f"reinstall from the lock file{who}: cd {_install_dir()} && {sync} (it "
        f"also removes any distribution the lock does not list), then "
        f"{_restart(server)}"
    )


def _aside(path: Path) -> Path:
    """`<file>.aside` (then `.aside-2`, ...): a name that, with its -wal and
    -shm, nothing has yet, so a move never replaces a kept copy."""
    n = 1
    while True:
        aside = path.with_name(f"{path.name}.aside" + (f"-{n}" if n > 1 else ""))
        if not any(os.path.lexists(f"{aside}{s}") for s in ("", "-wal", "-shm")):
            return aside
        n += 1


def _move_aside(path: Path, daemon_user: str, server: bool) -> str:
    """The exact steps for a damaged saves file: stop, move it and its -wal
    and -shm aside as the daemon user (a -wal left beside a fresh file would be
    replayed into it; root-owned files would lock the daemon out), start."""
    aside = _aside(path)
    run_as = f"sudo -u {daemon_user} " if server else ""
    moves = "; ".join(f"{run_as}mv {path}{s} {aside}{s}" for s in ("", "-wal", "-shm"))
    stop, start = (
        (f"systemctl stop {UNIT}", f"systemctl start {UNIT}")
        if server
        else ("stop `switchboard serve`", "start `switchboard serve` again")
    )
    return (
        f"fix: {stop}; {moves}; {start} (a -wal or -shm that does not exist has "
        "nothing to move; the threads restart from Core, the old file is kept)"
    )


def _tracing_fix(problems: list[str], env_file: Path | None, server: bool) -> str:
    names = ", ".join(
        n
        for n in (*deps.TRACING_VARS, *deps.KEY_VARS)
        if any(p.startswith((f"{n}=", f"{n} ")) for p in problems)
    )
    if env_file is not None:
        return f"fix: remove {names} from {env_file}, then {_restart(server)}"
    if server:
        return (
            f"fix: remove {names} from the daemon's EnvironmentFile (`systemctl "
            f"cat {UNIT}` names it; pass it to doctor with --env-file), then "
            f"{_restart(server)}"
        )
    return (
        f"fix: unset {names} in the environment `switchboard serve` runs in, "
        f"then {_restart(server)}"
    )


def _langgraph_line(server: bool) -> tuple[bool, str, bool]:
    problems = deps.installed_problems()
    if not problems:
        return True, f"{_pinned()} installed as pinned, MIT, no server parts", False
    return False, f"{'; '.join(problems)}; fix: {_reinstall(server)}", False


def _tracing_line(
    environ: Mapping[str, str], env_file: Path | None, server: bool
) -> tuple[bool, str, bool]:
    problems = deps.tracing_problems(dict(environ))
    fix = _tracing_fix(problems, env_file, server) if problems else ""
    if any(p.endswith("is set in the daemon's environment") for p in problems):
        return False, f"{'; '.join(problems)}; {fix}", False
    if problems:  # the daemon forces every switch off before LangGraph loads
        return True, f"{'; '.join(problems)} (forced off at start); {fix}", True
    return True, "off: no LangSmith tracing switch, key or endpoint", False


# end M5 final fix B


def _parent_problem(path: Path, owner: int | None, daemon_user: str) -> str | None:
    """saves._check_parent (S5) for the daemon user, without creating anything."""
    parent = path.parent
    try:
        st = os.lstat(parent)
    except FileNotFoundError:
        return f"{parent} does not exist; fix: start the daemon once to create it"
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
        return (
            f"{parent} is not a plain directory; fix: point delivery.graph_saves"
            " at a file in the state dir"
        )
    if owner is not None and st.st_uid != owner:
        return (
            f"{parent} is not owned by the daemon user;"
            f" fix: chown {daemon_user} {parent}"
        )
    if stat.S_IMODE(st.st_mode) & 0o022:
        return f"{parent} is group- or world-writable; fix: chmod go-w {parent}"
    return None


def _file_problem(path: Path, owner: int | None, fix: str) -> str | None:
    # M5 final fix B: `fix` is the doctor's move-aside (_move_aside)
    """saves._check_file (S4, S5) for the daemon user, without creating anything."""
    st = os.lstat(path)
    if stat.S_ISLNK(st.st_mode):
        return f"{path} is a symlink; {fix}"
    if not stat.S_ISREG(st.st_mode):
        return f"{path} is not a regular file; {fix}"
    if owner is not None and st.st_uid != owner:
        return f"{path} is not owned by the daemon user; {fix}"
    if (mode := stat.S_IMODE(st.st_mode)) & 0o077:
        return f"{path} is readable by others ({oct(mode)}); fix: chmod 600 {path}"
    for suffix in ("-wal", "-shm", "-journal"):
        side = path.with_name(path.name + suffix)
        try:
            sst = os.lstat(side)
        except FileNotFoundError:
            continue
        if not stat.S_ISREG(sst.st_mode) or (owner is not None and sst.st_uid != owner):
            return f"{side} is not a regular file owned by the daemon user; {fix}"
    return None


def _quick_check(path: Path) -> tuple[str, int | None]:
    conn = _read_only(path)
    try:
        answer = "; ".join(str(r[0]) for r in conn.execute("PRAGMA quick_check"))
        try:
            threads = conn.execute(
                "SELECT COUNT(DISTINCT thread_id) FROM checkpoints"
            ).fetchone()[0]
        except sqlite3.Error:  # no table yet: the daemon makes it at open
            threads = None
    finally:
        conn.close()
    return answer or "no answer", threads


def _saves_line(
    config: Config, owner: int | None, daemon_user: str, db: Callable[[], _Db]
) -> tuple[bool, str, bool]:
    s = config.settings
    path = saves.saves_path(s)
    in_use = s.delivery.executor == "langgraph" or bool(db().active())
    # M5 final fix B: commands to run (P2-2)
    server = bool(s.worker_user)
    fix = _move_aside(path, daemon_user, server)
    if not os.path.lexists(path):
        if not in_use:
            return True, f"absent ({path}): LangGraph is not in use", False
        if problem := _parent_problem(path, owner, daemon_user):
            return False, problem, False
        return True, (
            f"absent ({path}); the daemon creates it when it starts with "
            f"LangGraph in use; fix: {_restart(server)}"
        ), True  # fmt: skip
    if problem := _parent_problem(path, owner, daemon_user) or _file_problem(
        path, owner, fix
    ):
        return False, problem, False
    try:
        answer, threads = _quick_check(path)
        if answer != "ok":  # once more: a checkpoint may have been mid-copy
            answer, threads = _quick_check(path)
    except sqlite3.Error as exc:  # the type only: the file is not ours to quote
        return False, (
            f"{path} is not a readable SQLite database ({type(exc).__name__});"
            f" {fix}"
        ), False  # fmt: skip
    if answer != "ok":
        return False, f"{path}: quick_check failed; {fix}", False
    # end M5 final fix B
    size = path.stat().st_size
    count = f", {threads} threads" if threads is not None else ""
    return (
        True,
        f"{path}: {size} bytes, quick_check ok{count}{_stale_note(path)}",
        False,
    )


def _executor_line(
    config: Config, daemon_user: str, db: Callable[[], _Db]
) -> tuple[bool, str, bool]:
    view = db()
    active = view.active()
    event = view.acceptance
    if event is None:
        passed, reason = False, "no startup acceptance is recorded"
        fix = "restart the daemon (it runs the acceptance at start)"
    else:
        passed, reason = event.get("passed") is True, str(event.get("reason") or "")
        failed = [c for c in event.get("checks") or [] if not c.get("ok")]
        fix = str(failed[0].get("fix") or "") if failed else ""
        fix = fix or "restart the daemon and read its executor.acceptance event"
    at = f" at {event.get('at')}" if event else ""
    when = f" (recorded{at})" if event else ""
    waits = ""
    if active and not passed:
        n = len(active)
        cmds = "; ".join(_repair(daemon_user, p.wf_id) for p in active[:5])
        waits = (
            f"; {n} workflow{'s' if n > 1 else ''} pinned to langgraph "
            f"wait{'' if n > 1 else 's'}; fix: {fix}, or move each to python: {cmds}"
        )
    if config.settings.delivery.executor == "langgraph":
        if passed:
            return True, (
                f"langgraph: new deliveries use LangGraph (startup acceptance "
                f"passed{at}){view.note}"
            ), False  # fmt: skip
        return True, (
            f"new deliveries use python: {reason}{when}{view.note}; fix: {fix}{waits}"
        ), True  # fmt: skip
    if waits:
        return True, f"python for new deliveries: {reason}{view.note}{waits}", True
    stay = (
        f"; {len(active)} active on langgraph (acceptance passed{at})" if active else ""
    )
    return (
        True,
        f"python: new deliveries use the Python executor{stay}{view.note}",
        False,
    )


def _threads_line(daemon_user: str, db: Callable[[], _Db]) -> tuple[bool, str, bool]:
    view = db()
    if not view.present:
        return True, "no database yet", False
    if not view.migrated:
        return True, (
            f"the database has no graph threads yet (the daemon migrates it to "
            f"schema version 10 at start){view.note}"
        ), False  # fmt: skip
    active = view.active()
    known = _known_graphs()
    unknown = [p for p in active if p.version not in known]
    if unknown:
        return False, "; ".join(
            f"{p.wf_id} is pinned to graph {p.version or '(none)'}, which this build"
            f" does not have (it waits); fix: {_repair(daemon_user, p.wf_id)}"
            for p in unknown
        ) + view.note, False  # fmt: skip
    diverged = [p for p in active if p.diverged > 0]
    if diverged:
        names = ", ".join(f"{p.wf_id} ({p.diverged}x)" for p in diverged)
        return True, (
            f"diverged from Core (Core was followed): {names}{view.note}; fix: "
            f"nothing while it keeps moving; to leave LangGraph: "
            f"{_repair(daemon_user, diverged[0].wf_id)}"
        ), True  # fmt: skip
    n = len(active)
    return True, (
        f"{n} active workflow{'' if n == 1 else 's'} on langgraph, none diverged"
        f"{view.note}"
    ), False  # fmt: skip


def doctor_checks(
    config: Config,
    *,
    environ: Mapping[str, str],
    daemon_user: str,
    uid_of: Callable[[str], int] | None,
    env_file: Path | None = None,  # M5 final fix B: doctor --env-file
) -> list[Check]:
    """`langgraph`, `langgraph tracing`, `graph saves`, `executor`,
    `graph threads`. Read-only (module docstring); a line that raises is a
    FAIL naming only the exception's type. `env_file`: the daemon's env file
    as doctor was given it (the tracing fix names it)."""
    from switchboard import doctor  # lazily: doctor imports this module

    s = config.settings
    try:
        owner = (
            (uid_of or doctor.lookup_uid)(daemon_user) if s.worker_user else os.getuid()
        )
    except KeyError:
        owner = None  # no such user: no owner check (as for the repos file)
    db = functools.cache(lambda: _read_db(s.db_path))
    server = bool(s.worker_user)  # M5 final fix B
    lines: list[tuple[str, Callable[[], tuple[bool, str, bool]]]] = [
        ("langgraph", lambda: _langgraph_line(server)),  # M5 final fix B
        ("langgraph tracing", lambda: _tracing_line(environ, env_file, server)),
        ("graph saves", lambda: _saves_line(config, owner, daemon_user, db)),
        ("executor", lambda: _executor_line(config, daemon_user, db)),
        ("graph threads", lambda: _threads_line(daemon_user, db)),
    ]
    out = []
    for name, line in lines:
        try:
            ok, detail, warn = line()
        except Exception as exc:  # the type only: a message may quote a file
            out.append(doctor.Check(
                name, False,
                f"doctor could not check this ({type(exc).__name__}); fix: run "
                "doctor as root (on a server) and report it if it repeats",
            ))  # fmt: skip
            continue
        out.append(doctor.Check(name, ok, detail, warn=warn))
    return out
