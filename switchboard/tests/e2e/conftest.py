"""The E2E artifact rules and the socket guard (M5 Task 10).

Under `SWITCHBOARD_E2E_EXECUTOR=langgraph` every M4 scenario must reproduce
its committed artifact byte for byte, whichever helper writes it (some M4S
tests write artifacts outside the harness), so for a test whose module is not
`test_m5_*` the artifact-update switch is dropped before the test runs: an
artifact is compared, never rewritten. Companions
(`artifacts/m5_graph/*.graph.e2e.json`) are rewritten only with
`SWITCHBOARD_UPDATE_GRAPH_ARTIFACTS=1`.

Every `test_m5_*` module, and every test under LangGraph, runs behind the socket
guard (`m5_harness.install_socket_guard`): a test that leaves a refused attempt
in its list fails at the end. After a passing LangGraph test, every started world
that ran a graph and has no companion yet gets one, named after the artifact
the test wrote (`World.write_artifact`, `write_world_artifact`), else after the
test's node id; an `test_m5_*` module's world without an artifact name is left
to the test (it writes its own companion).

The environment is read when the test ends as well as when it starts: an M5
parity test sets `SWITCHBOARD_E2E_EXECUTOR` itself, then runs an M4 scenario.
"""

import os
import re
import sys
import time
from collections import Counter

import pytest

from tests.e2e import m4_harness, m5_harness


def _module(request: pytest.FixtureRequest) -> str:
    return request.module.__name__.rsplit(".", 1)[-1]


def _langgraph() -> bool:
    return os.environ.get(m5_harness.ENV_EXECUTOR) == "langgraph"


@pytest.hookimpl(hookwrapper=True, tryfirst=True)
def pytest_runtest_makereport(item, call):
    outcome = yield
    setattr(item, f"rep_{call.when}", outcome.get_result())


def _record_artifact_names(monkeypatch: pytest.MonkeyPatch) -> None:
    """Remember on each world the artifact name its test wrote."""
    real_write = m4_harness.World.write_artifact

    def write_artifact(self, name: str) -> None:
        self._m5_artifact = name
        return real_write(self, name)

    monkeypatch.setattr(m4_harness.World, "write_artifact", write_artifact)
    real_world_write = m4_harness.write_world_artifact

    def write_world_artifact(w, name: str, world: str) -> None:
        w._m5_artifact = f"{name}.{world}"
        return real_world_write(w, name, world)

    for module in list(sys.modules.values()):  # `from m4_harness import ...` users
        if (
            getattr(module, "__name__", "").startswith("tests.")
            and getattr(module, "write_world_artifact", None) is real_world_write
        ):
            monkeypatch.setattr(module, "write_world_artifact", write_world_artifact)


def _cache_facts_at_stop(monkeypatch: pytest.MonkeyPatch) -> None:
    """The daemon is gone when the test ends: read the graph's facts before
    each stop (the last one stays)."""
    real_stop = m4_harness.World.stop

    def stop(self) -> None:
        m5_harness.cache_facts(self)
        return real_stop(self)

    monkeypatch.setattr(m4_harness.World, "stop", stop)


def _safe(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]+", "-", name).strip("-")


# P1 Task 6: operator text names local times (the provider-out notice's
# "resumes ~14:00"); the artifacts compare them, so every E2E runs in UTC.
@pytest.fixture(autouse=True)
def _utc_zone(monkeypatch):
    saved = os.environ.get("TZ")
    monkeypatch.setenv("TZ", "UTC")
    time.tzset()
    yield
    if saved is None:
        os.environ.pop("TZ", None)
    else:
        os.environ["TZ"] = saved
    time.tzset()


# end P1 Task 6


@pytest.fixture(autouse=True)
def _m5_harness_rules(request, monkeypatch):
    m5_harness.WORLDS.clear()
    is_m5 = _module(request).startswith("test_m5_")
    active = is_m5 or _langgraph()
    guard: list[str] | None = None
    if active:
        if _langgraph() and not is_m5:
            monkeypatch.delenv("SWITCHBOARD_UPDATE_ARTIFACTS", raising=False)
        guard = m5_harness.install_socket_guard(monkeypatch)
        _record_artifact_names(monkeypatch)
        _cache_facts_at_stop(monkeypatch)
    yield
    if not active:
        return
    call = getattr(request.node, "rep_call", None)
    if call is None or call.failed:  # the test's own failure says enough
        return
    if guard:
        pytest.fail(f"outbound connection attempted: {guard}", pytrace=False)
    if _langgraph():
        _write_companions(request, is_m5)


def _write_companions(request: pytest.FixtureRequest, is_m5: bool) -> None:
    worlds = [
        w
        for w in m5_harness.WORLDS
        if not w._m5_companioned
        and w.executor == "langgraph"
        and (not is_m5 or getattr(w, "_m5_artifact", None))
        and m5_harness.has_graph(w)
    ]
    names = [
        getattr(w, "_m5_artifact", None)
        or _safe(request.node.nodeid.split("::", 1)[-1])
        for w in worlds
    ]
    seen: Counter[str] = Counter()
    for world, name in zip(worlds, names, strict=True):
        seen[name] += 1
        suffix = "" if seen[name] == 1 else f".{seen[name]}"
        m5_harness.write_companion(world, f"{name}{suffix}")
