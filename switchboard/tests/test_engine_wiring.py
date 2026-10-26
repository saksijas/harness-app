"""The app's engine wiring (M4 Task 11b's (12), ported by 031 Task 14 from
test_agent_steps.py when Deliver's agent steps went).

Failure modes, written down before the code (plan Task 11b):
(1) the app builds no engine, never sets the guard or the listener, awaits
    `advance` at startup, or leaves kicked work running at shutdown;
(2) with no runner injected, a repo's hooks run unsandboxed unless the repo
    is full access.
"""

from fastapi.testclient import TestClient

from switchboard.app import build
from switchboard.runtimes.fake import FakeRuntime
from switchboard.workflow import engine as e
from tests.test_worktrees import make_repo


def test_app_wires_the_engine(config, monkeypatch):
    make_repo(config.repos[0].path)
    recovered, stopped = [], []
    real_stop = e.DeliveryEngine.stop

    def recover(self):
        recovered.append(self)

    async def stop(self):
        stopped.append(self)
        await real_stop(self)

    monkeypatch.setattr(e.DeliveryEngine, "recover", recover)
    monkeypatch.setattr(e.DeliveryEngine, "stop", stop)
    sentinel = object()

    def mono():
        return 1.0

    app, manager = build(
        config,
        runtimes={"claude": FakeRuntime()},
        check_runner=sentinel,
        monotonic=mono,
    )
    engine = app.state.engine
    assert isinstance(engine, e.DeliveryEngine)
    assert manager.workflow_guard is engine
    assert engine.listener in manager.listeners
    assert engine.check_runner is sentinel and engine.monotonic is mono
    with TestClient(app):
        assert recovered == [engine]
        assert stopped == []
    assert stopped == [engine]


def test_app_default_hook_runner_is_never_unsandboxed(config):
    app, _ = build(config, runtimes={"claude": FakeRuntime()})
    # fullaccess: no runner is injected; the hooks pick per repo (this config
    # pins full_access: false)
    engine = app.state.engine
    assert engine.check_runner is None
    runner = engine.hooks._sandbox(config)
    assert type(runner).__name__ in ("SandboxCheckRunner", "RefusingCheckRunner")
    full = engine.hooks._full_access_sandbox(config)
    assert type(full).__name__ == "FullAccessCheckRunner"
