import time
from pathlib import Path

from fastapi.testclient import TestClient

import switchboard.app as app_module
from switchboard.app import build
from switchboard.runtimes.fake import FakeRuntime
from tests.test_worktrees import make_repo

H = {"Tailscale-User-Login": "me@example.com"}


def test_ticker_survives_a_failing_tick(config, monkeypatch, caplog):
    monkeypatch.setattr(app_module, "TICK_SECONDS", 0.01)
    app, manager = build(config, runtimes={"claude": FakeRuntime()})
    real_pump = manager.pump_queue
    calls = []

    async def flaky_pump():
        calls.append(1)
        if len(calls) == 2:  # first ticker tick (call 1 is the lifespan pump)
            raise RuntimeError("database is locked")
        return await real_pump()

    monkeypatch.setattr(manager, "pump_queue", flaky_pump)
    with TestClient(app):
        deadline = time.monotonic() + 5
        while len(calls) < 4 and time.monotonic() < deadline:
            time.sleep(0.01)
    assert len(calls) >= 4
    assert "database is locked" in caplog.text


def start_run(client, config):
    make_repo(config.repos[0].path)
    r = client.post(
        "/api/tasks", headers=H, json={"title": "t", "repo": "app", "start": True}
    )
    return client.get(f"/api/tasks/{r.json()['id']}", headers=H).json()["runs"][0]["id"]


def test_shutdown_closes_live_sessions_without_changing_status(config):
    fake = FakeRuntime()
    app, manager = build(config, runtimes={"claude": fake})
    with TestClient(app) as client:
        rid = start_run(client, config)
        assert fake.closed == []
    assert fake.closed == [rid]
    assert manager.core.get_run(rid).status == "running"


def test_shutdown_continues_when_a_close_raises(config, caplog):
    class Boom(FakeRuntime):
        async def close(self, run_id):
            await super().close(run_id)
            raise RuntimeError("close failed")

    fake = Boom()
    app, manager = build(config, runtimes={"claude": fake})
    with TestClient(app) as client:
        rid = start_run(client, config)
    assert fake.closed == [rid]
    assert "close failed" in caplog.text
    assert manager.core.get_run(rid).status == "running"


def test_default_claude_runtime_uses_isolation_settings(config):
    config.settings.worker_user = "sbworker"
    config.settings.worker_cli = Path("/usr/local/libexec/switchboard/worker-cli")
    _, manager = build(config)
    runtime = manager.runtimes["claude"]
    assert runtime.cli_path == config.settings.worker_cli
    assert runtime.sandbox is config.settings.sandbox
    manager.core.conn.close()
