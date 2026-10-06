"""M5 Task 5: the startup acceptance that gates LangGraph (M5 spec §7.5, E25).

Failure modes (written before the code; each is pinned by a test below):
1. a healthy dev environment does not pass, or ``as_event()`` drops a check
   (the daemon records the event; the doctor shows it);
2. a drifted pin (``langgraph 1.0.9``) or ``langchain-core`` below its safe
   floor passes ``pins``, or the saves file is opened anyway;
3. a forbidden distribution (``langgraph-api``) passes ``licences``;
4. ``LANGSMITH_API_KEY`` in the daemon's environment passes ``tracing``, or
   its value reaches the detail;
5. a corrupt saves file, a group-writable parent (S5) or a saves path outside
   the state dir passes ``graph saves``, or fails without the move-aside fix;
6. a failing ``import`` lets the other checks run (they would import the
   missing module), or ``reason`` does not name the module;
7. a hung self-test hangs the daemon's start (the run is bounded), or leaves
   the saves store open;
8. ``needed`` runs the acceptance for a python install with nothing pinned,
   misses a pinned active workflow, or counts a terminal one (X3);
plus: a failed self-test (a loose serializer) still passes, and importing
the module imports LangGraph.
"""

import asyncio
import importlib.metadata as md
import json
import subprocess
import sys
import time
from types import SimpleNamespace

import pytest

from switchboard.config import Settings
from switchboard.workflow.graph import acceptance, deps, saves
from switchboard.workflow.graph.acceptance import Acceptance, AcceptanceCheck
from tests import workflow_fixtures
from tests.test_migration_10 import _admit, _draft

core_db = workflow_fixtures.core_db
NAMES = ["import", "pins", "licences", "tracing", "graph saves", "self-test"]


@pytest.fixture
def state(tmp_path):
    d = tmp_path / "state"
    d.mkdir()
    d.chmod(0o700)
    return d


class Dists:
    """importlib.metadata with some versions replaced and extra
    distributions installed (failure modes 2 and 3)."""

    PackageNotFoundError = md.PackageNotFoundError

    def __init__(self, versions=None, extra=()):
        self.versions, self.extra = versions or {}, list(extra)

    def version(self, name):
        return self.versions.get(name) or md.version(name)

    def distribution(self, name):
        return md.distribution(name)

    def distributions(self):
        return [*md.distributions(), *self.extra]


class Factory:
    """SaveStore.open that records the stores it opened."""

    def __init__(self):
        self.opened: list[saves.SaveStore] = []

    async def __call__(self, path):
        store = await saves.SaveStore.open(path)
        self.opened.append(store)
        return store


async def run(state, **kw):
    kw.setdefault("env", {})
    return await acceptance.run_acceptance(
        state / "graph-saves.sqlite", state_dir=state, **kw
    )


def by_name(acc: Acceptance) -> dict[str, AcceptanceCheck]:
    return {c.name: c for c in acc.checks}


async def closed(store: saves.SaveStore) -> bool:
    try:
        await store.conn.execute("SELECT 1")
    except ValueError:
        return True
    return False


# --- 1: the healthy path ---------------------------------------------------


async def test_a_healthy_environment_passes_and_returns_the_open_store(state):
    acc, store = await run(state)
    try:
        assert [c.name for c in acc.checks] == NAMES
        assert acc.passed, acc.reason
        assert acc.reason == ""
        assert isinstance(store, saves.SaveStore)
        assert await store.quick_check() == "ok"
        event = acc.as_event()
        json.dumps(event)  # recordable as an event's data
        assert event["passed"] is True and event["at"] == acc.at
        assert [c["name"] for c in event["checks"]] == NAMES
        assert all(c["ok"] for c in event["checks"])
        assert set(event["checks"][0]) == {"name", "ok", "detail", "fix"}
    finally:
        await store.close()


async def test_the_self_test_passes_on_the_pinned_library():
    check = await acceptance.selftest()
    assert check.name == "self-test" and check.ok, check.detail


# --- 2: pins ------------------------------------------------------------------


async def test_a_drifted_pin_fails_pins_and_the_store_is_not_opened(state):
    factory = Factory()
    acc, store = await run(
        state, dists=Dists({"langgraph": "1.0.9"}), store_factory=factory
    )
    pins = by_name(acc)["pins"]
    assert not pins.ok
    assert "langgraph 1.0.9 is installed; this build pins 1.0.10" in pins.detail
    assert pins.fix
    assert store is None and factory.opened == []
    assert not (state / "graph-saves.sqlite").exists()
    assert acc.reason.startswith("pins: langgraph 1.0.9 is installed")
    assert by_name(acc)["graph saves"].detail.startswith("not run")
    assert by_name(acc)["self-test"].detail.startswith("not run")


async def test_langchain_core_below_the_floor_fails_pins(state):
    acc, store = await run(state, dists=Dists({"langchain-core": "1.2.4"}))
    assert store is None
    assert (
        "langchain-core 1.2.4 is below the safe floor 1.2.5"
        in by_name(acc)["pins"].detail
    )


# --- 3: licences --------------------------------------------------------------


async def test_a_forbidden_distribution_fails_licences(state):
    api = SimpleNamespace(metadata={"Name": "langgraph-api"})
    acc, store = await run(state, dists=Dists(extra=[api]))
    checks = by_name(acc)
    assert checks["pins"].ok, checks["pins"].detail
    assert not checks["licences"].ok and "langgraph-api" in checks["licences"].detail
    assert checks["licences"].fix
    assert store is None and acc.reason.startswith("licences: ")


# --- 4: tracing ---------------------------------------------------------------


async def test_a_langsmith_key_fails_tracing_with_the_fix(state):
    acc, store = await run(state, env={"LANGSMITH_API_KEY": "lsv2-secret-value"})
    tracing = by_name(acc)["tracing"]
    assert not tracing.ok and "LANGSMITH_API_KEY" in tracing.detail
    assert tracing.fix == "remove it from /etc/switchboard/env"
    assert "lsv2-secret-value" not in json.dumps(acc.as_event())
    assert store is None


# --- 5: graph saves -----------------------------------------------------------


async def test_a_corrupt_saves_file_fails_with_the_move_aside_fix(state):
    path = state / "graph-saves.sqlite"
    path.write_bytes(b"this is not a sqlite database" * 200)
    path.chmod(0o600)
    acc, store = await run(state)
    check = by_name(acc)["graph saves"]
    assert not check.ok and store is None
    assert "move" in check.fix and "aside" in check.fix and str(path) in check.fix
    assert by_name(acc)["self-test"].detail.startswith("not run")


async def test_a_group_writable_parent_fails_graph_saves(state):
    state.chmod(0o770)
    acc, store = await run(state)
    check = by_name(acc)["graph saves"]
    assert not check.ok and store is None
    assert "group- or world-writable" in check.detail
    assert check.fix == f"chmod go-w {state}"


async def test_a_saves_path_outside_the_state_dir_fails_graph_saves(state, tmp_path):
    other = tmp_path / "elsewhere"
    other.mkdir(mode=0o700)
    acc, store = await acceptance.run_acceptance(
        other / "graph-saves.sqlite", env={}, state_dir=state
    )
    check = by_name(acc)["graph saves"]
    assert not check.ok and store is None and "outside the state dir" in check.detail
    assert not (other / "graph-saves.sqlite").exists()


# --- 6: import ----------------------------------------------------------------


async def test_a_failing_import_marks_the_rest_not_run(state, monkeypatch):
    def missing():
        raise ImportError("langgraph.graph: No module named 'langgraph.graph'")

    monkeypatch.setattr(deps, "require_langgraph", missing)
    factory = Factory()
    acc, store = await run(state, store_factory=factory)
    assert store is None and factory.opened == []
    assert not acc.passed
    assert acc.reason.startswith("import: langgraph.graph")
    for name in NAMES[1:]:
        check = by_name(acc)[name]
        assert not check.ok and check.detail.startswith("not run"), name


# --- 7: bounded -----------------------------------------------------------------


async def test_a_hung_self_test_fails_within_the_timeout(state, monkeypatch):
    async def hang():
        await asyncio.sleep(3600)

    monkeypatch.setattr(acceptance, "selftest", hang)
    factory = Factory()
    started = time.monotonic()
    acc, store = await run(state, timeout=0.5, store_factory=factory)
    assert time.monotonic() - started < 5
    check = by_name(acc)["self-test"]
    assert not check.ok and "timed out" in check.detail
    assert store is None
    assert len(factory.opened) == 1 and await closed(factory.opened[0])
    assert acc.reason.startswith("self-test: timed out")


async def test_a_failed_self_test_closes_the_store(state, monkeypatch):
    async def bad():
        return AcceptanceCheck("self-test", False, "resume did not re-run", "x")

    monkeypatch.setattr(acceptance, "selftest", bad)
    factory = Factory()
    acc, store = await run(state, store_factory=factory)
    assert store is None and await closed(factory.opened[0])
    assert acc.reason == "self-test: resume did not re-run"


async def test_the_self_test_catches_a_loose_serializer(monkeypatch):
    """The self-test checks, it does not just run: with the library's own
    serializer (pickle fallback on) it fails naming the refused tags."""
    from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer

    monkeypatch.setattr(
        acceptance.saves,
        "strict_serde",
        lambda: JsonPlusSerializer(pickle_fallback=True),
    )
    check = await acceptance.selftest()
    assert not check.ok
    assert "pickle" in check.detail and "json" in check.detail


# --- 8: needed ------------------------------------------------------------------


def settings(tmp_path, executor):
    return Settings(
        db_path=tmp_path / "state" / "switchboard.db",
        worktree_root=tmp_path / "wt",
        tailscale_login="me@example.com",
        delivery={"executor": executor},
    )


def test_needed_follows_the_setting_and_active_pinned_workflows(core_db, tmp_path):
    core, _ = core_db
    py, lg = settings(tmp_path, "python"), settings(tmp_path, "langgraph")
    assert acceptance.needed(core, py) is False
    assert acceptance.needed(core, lg) is True
    python_wf = _draft(core)
    _admit(core, python_wf)
    assert acceptance.needed(core, py) is False
    wf = _draft(core)
    _admit(core, wf, executor="langgraph", executor_version="deliver/1")
    assert acceptance.needed(core, py) is True
    core.conn.execute("UPDATE workflows SET status = 'delivered' WHERE id = ?", (wf,))
    assert acceptance.needed(core, py) is False  # X3: terminal is never needed


def test_not_started_is_a_failed_acceptance_with_its_reason():
    acc = acceptance.not_started()
    assert acc.passed is False
    assert acc.reason == (
        "not started (the setting is python and no workflow is pinned to langgraph)"
    )
    assert acc.as_event()["passed"] is False


def test_importing_the_module_imports_no_langgraph():
    code = (
        "import sys, switchboard.workflow.graph.acceptance, switchboard.doctor;"
        "bad = sorted(m for m in sys.modules if m.split('.')[0] in"
        " ('langgraph', 'langchain_core', 'langsmith'));"
        "print(bad); sys.exit(1 if bad else 0)"
    )
    out = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, timeout=120
    )
    assert out.returncode == 0, out.stdout + out.stderr
