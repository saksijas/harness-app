"""App wiring.

Failure modes pinned here (with the M1 ones): a failing tick kills the
ticker; shutdown changes run statuses or stops at a failing close; Telegram
configured without a token starts anyway; the token stays in the process
environment; shutdown leaves the poll/send loops or the orchestrator session
running; questions queued before a crash never reach the phone; user messages
from before a crash are not replayed, or are replayed after newer ones; the
channel does not pass the message id, so the replay marker never advances;
messages answered "orchestrator off" are replayed once it is enabled;
/api/chat with the orchestrator off fails or drops the text; /api/chat and
Telegram reach the orchestrator out of rowid order.
"""

import os
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import switchboard.app as app_module
from switchboard.app import build
from switchboard.config import (
    TELEGRAM_TOKEN_ENV,
    AccountConfig,
    AuthConfig,
    PushConfig,
)
from switchboard.core.service import Core
from switchboard.core.store import connect
from switchboard.orchestrator.agent import (
    CLOSE_TIMEOUT_SECONDS,
    LAST_USER_MSG_KEY,
    RETRY_NOTE,
    BrainReply,
)
from switchboard.runtimes.fake import FakeRuntime
from tests.telegram_fakes import FakeApi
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


class IdleBrain:
    def __init__(self) -> None:
        self.prompts: list[str] = []
        self.closed = 0

    async def open(self, session_id):
        pass

    async def ask(self, prompt):
        self.prompts.append(prompt)
        return BrainReply("s-1", False, "ok")

    async def close(self):
        self.closed += 1


def with_telegram(config):
    config.settings.telegram_chat_id = 42
    return config


def wait_for(predicate, timeout=5.0) -> None:
    deadline = time.monotonic() + timeout
    while not predicate():
        assert time.monotonic() < deadline, "timed out"
        time.sleep(0.01)


def text_update(uid, text):
    chat = {"id": 42, "type": "private"}
    message = {"message_id": 500 + uid, "chat": chat, "from": {"id": 42}}
    return {"update_id": uid, "message": {**message, "text": text}}


def test_telegram_without_a_token_fails_fast(config):
    with pytest.raises(RuntimeError, match="SWITCHBOARD_TELEGRAM_TOKEN"):
        build(with_telegram(config), runtimes={"claude": FakeRuntime()}, environ={})
    assert not config.settings.db_path.exists()


def test_the_token_is_removed_from_the_environment(config, monkeypatch):
    environ = {"SWITCHBOARD_TELEGRAM_TOKEN": "1:abc", "HOME": "/h"}
    _, manager = build(
        with_telegram(config), runtimes={"claude": FakeRuntime()},
        telegram_api=FakeApi(), brain_factory=lambda tools: IdleBrain(),
        environ=environ,
    )  # fmt: skip
    assert environ == {"HOME": "/h"}
    manager.core.conn.close()
    monkeypatch.setenv("SWITCHBOARD_TELEGRAM_TOKEN", "1:abc")
    seen = []

    def factory(tools):
        # The brain (and so the orchestrator CLI) is built after the pop.
        seen.append("SWITCHBOARD_TELEGRAM_TOKEN" in os.environ)
        return IdleBrain()

    _, manager = build(
        config, runtimes={"claude": FakeRuntime()},
        telegram_api=FakeApi(), brain_factory=factory,
    )  # fmt: skip
    assert "SWITCHBOARD_TELEGRAM_TOKEN" not in os.environ
    assert seen == [False]
    manager.core.conn.close()


def test_lifespan_runs_and_stops_telegram_and_orchestrator(config):
    api, brain = FakeApi(), IdleBrain()
    app, manager = build(
        with_telegram(config), runtimes={"claude": FakeRuntime()},
        telegram_api=api, brain_factory=lambda tools: brain,
        telegram_min_interval=0, environ={},
    )  # fmt: skip
    assert app.state.telegram.listener in manager.listeners
    assert app.state.orchestrator.listener in manager.listeners
    assert app.state.telegram.on_user_text == app.state.orchestrator.user_message
    assert app.state.orchestrator.close_timeout == CLOSE_TIMEOUT_SECONDS
    with TestClient(app):
        wait_for(lambda: len(api.offsets) >= 2)  # the poll loop is running
    assert brain.closed == 1 and api.closed


def test_questions_from_before_a_restart_reach_the_phone(config):
    """Pair Task 3 (R8): an interrupt decided before the restart and never
    sent reaches the phone once; a question no gate saw (restored state) is
    recorded seeded and left to the web."""
    from switchboard import attention_store

    config.settings.db_path.parent.mkdir(parents=True, exist_ok=True)
    core = Core(connect(config.settings.db_path))
    task = core.create_task("Fix readme", "app")
    run = core.create_run(task.id, "claude", "build", "claude-a", "/wt", "b")
    q = core.raise_question(run.id, "decision", {"questions": [{"question": "A?"}]})
    row = core.record_message("core_to_user", "telegram", "A?", question_id=q.id)
    attention_store.gate(
        core, attention_store.event_for_question(core, q), message_id=row.id
    )
    other = core.create_task("Restored", "app")
    run2 = core.create_run(other.id, "claude", "build", "claude-a", "/wt2", "b2")
    q2 = core.raise_question(run2.id, "decision", {"questions": [{"question": "B?"}]})
    core.conn.close()
    api = FakeApi()
    app, manager = build(
        with_telegram(config), runtimes={"claude": FakeRuntime()},
        telegram_api=api, brain_factory=lambda tools: IdleBrain(),
        telegram_min_interval=0, environ={},
    )  # fmt: skip
    with TestClient(app):
        wait_for(lambda: api.sent)
    assert ["A?" in m["text"] for m in api.sent] == [True]
    assert manager.core.question_message(q.id, "telegram").external_id is not None
    seeded = attention_store.item_for_key(manager.core, f"question:{q2.id}")
    assert seeded is not None and seeded.seeded and seeded.sent_at is None


def test_lost_user_messages_are_replayed_before_new_ones(config):
    config.settings.db_path.parent.mkdir(parents=True, exist_ok=True)
    core = Core(connect(config.settings.db_path))
    core.set_kv(LAST_USER_MSG_KEY, "0")
    core.record_message("user_to_orch", "telegram", "lost in the crash")
    core.conn.close()
    api, brain = FakeApi(), IdleBrain()
    api.updates.append([text_update(1, "a new message")])
    app, manager = build(
        with_telegram(config), runtimes={"claude": FakeRuntime()},
        telegram_api=api, brain_factory=lambda tools: brain,
        telegram_min_interval=0, environ={},
    )  # fmt: skip
    with TestClient(app):
        wait_for(lambda: len(brain.prompts) >= 2)
        wait_for(lambda: len(manager.core.messages_after("user_to_orch", 0)) == 2)
        last = manager.core.messages_after("user_to_orch", 0)[-1]
        rowid = manager.core.message_rowid(last.id)
        # The channel passed the message id: handling it advances the marker.
        wait_for(lambda: manager.core.get_kv(LAST_USER_MSG_KEY) == str(rowid))
    assert brain.prompts[0].startswith(RETRY_NOTE)
    assert "lost in the crash" in brain.prompts[0]
    assert "a new message" in brain.prompts[1]


def test_messages_answered_while_off_are_not_replayed(config):
    config.settings.db_path.parent.mkdir(parents=True, exist_ok=True)
    core = Core(connect(config.settings.db_path))
    core.set_kv(LAST_USER_MSG_KEY, "0")  # the orchestrator ran before
    core.conn.close()
    config.settings.orchestrator_enabled = False
    api = FakeApi()
    api.updates.append([text_update(1, "anyone there?")])
    app, manager = build(
        with_telegram(config), runtimes={"claude": FakeRuntime()},
        telegram_api=api, telegram_min_interval=0, environ={},
    )  # fmt: skip
    assert app.state.orchestrator is None and app.state.telegram.on_user_text is None
    with TestClient(app):
        wait_for(lambda: api.sent)
    assert "orchestrator is off" in api.sent[0]["text"]
    manager.core.conn.close()
    config.settings.orchestrator_enabled = True
    brain = IdleBrain()
    app, manager = build(
        config, runtimes={"claude": FakeRuntime()}, telegram_api=FakeApi(),
        brain_factory=lambda tools: brain, telegram_min_interval=0, environ={},
    )  # fmt: skip
    with TestClient(app) as client:
        client.post("/api/chat", headers=H, json={"text": "now?"})
        wait_for(lambda: brain.prompts)
    assert len(brain.prompts) == 1 and "anyone there?" not in brain.prompts[0]


def test_a_refused_body_is_never_echoed_back(config):
    """The app answers every refused request body with loc/msg/type only:
    200 KB of instructions must not come back as a 200 KB error."""
    app, _ = build(config, runtimes={"claude": FakeRuntime()})
    huge = "x" * 200_000
    with TestClient(app) as client:
        for url, body in [
            (
                "/api/personas",
                {"name": "N", "role": "build", "runtime": "claude",
                 "capability": "build", "instructions": huge},
            ),
            ("/api/tasks", {"title": "T", "repo": "app", "body": huge}),
            ("/api/chat", {"text": huge}),
        ]:  # fmt: skip
            r = client.post(url, headers=H, json=body)
            assert r.status_code == 422, url
            assert len(r.content) < 4_000, url
            detail = r.json()["detail"]
            assert detail and all(set(d) == {"loc", "msg", "type"} for d in detail)
        # The M1 form pages keep their 422 too.
        assert client.post("/new", headers=H, data={"repo": "app"}).status_code == 422


def test_chat_endpoint_wakes_the_orchestrator(config):
    brain = IdleBrain()
    app, manager = build(
        with_telegram(config), runtimes={"claude": FakeRuntime()},
        telegram_api=FakeApi(), brain_factory=lambda tools: brain, environ={},
    )  # fmt: skip
    with TestClient(app) as client:
        r = client.post("/api/chat", headers=H, json={"text": "what is running?"})
        assert r.status_code == 202 and r.json() == {"status": "queued"}
        empty = client.post("/api/chat", headers=H, json={"text": " "})
        assert empty.status_code == 422
        wait_for(lambda: brain.prompts)
        [m] = manager.core.recent_messages()
        rowid = str(manager.core.message_rowid(m.id))
        wait_for(lambda: manager.core.get_kv(LAST_USER_MSG_KEY) == rowid)
    assert brain.prompts[0].startswith(  # M4 Task 16: the `[m_…]` prefix
        f"[user_message] [{m.id}] The user wrote:\nwhat is running?"
    )
    assert (m.direction, m.channel) == ("user_to_orch", "api")


def test_chat_and_telegram_reach_the_orchestrator_in_rowid_order(config):
    api, brain = FakeApi(), IdleBrain()
    app, manager = build(
        with_telegram(config), runtimes={"claude": FakeRuntime()},
        telegram_api=api, brain_factory=lambda tools: brain,
        telegram_min_interval=0, environ={},
    )  # fmt: skip
    with TestClient(app) as client:
        for i in range(3):
            client.post("/api/chat", headers=H, json={"text": f"api {i}"})
            api.updates.append([text_update(i + 1, f"telegram {i}")])
            wait_for(lambda i=i: len(manager.core.messages_after("user_to_orch", 0))
                     == 2 * (i + 1))  # fmt: skip
        wait_for(lambda: len(brain.prompts) == 6)
    recorded = [m.text for m in manager.core.messages_after("user_to_orch", 0)]
    woken = [p.split("The user wrote:\n", 1)[1].split("\n", 1)[0]
             for p in brain.prompts]  # fmt: skip
    assert woken == recorded


def test_chat_endpoint_without_an_orchestrator(config):
    app, _ = build(config, runtimes={"claude": FakeRuntime()}, environ={})
    assert app.state.telegram is None and app.state.orchestrator is None
    with TestClient(app) as client:
        r = client.post("/api/chat", headers=H, json={"text": "hi"})
    assert r.status_code == 409


# M2b: every daemon secret leaves the environment before any agent exists, and
# a configured feature without its secret refuses to start (before the
# database is created) instead of failing at the first sign-in or push.

VAPID_PUBLIC = (
    "BEd8CdNDfNIft_lI4BtUxS6JB96XQBkKIO4be4KVkyBqLwSrSx0MctXP93DVYbdNdVpan9SXE3N"
    "d_YupO_4tmdQ"
)


def with_auth(config):
    config.settings.auth = AuthConfig(
        google_client_id="cid.apps.googleusercontent.com",
        allowed_emails=["me@example.com"],
    )
    return config


def with_push(config):
    config.settings.push = PushConfig(
        vapid_public_key=VAPID_PUBLIC, subject="mailto:me@example.com"
    )
    return config


def test_build_pops_every_secret(config):
    environ = {
        "SWITCHBOARD_TELEGRAM_TOKEN": "1:abc",
        "SWITCHBOARD_GOOGLE_CLIENT_SECRET": "g-secret",
        "SWITCHBOARD_VAPID_PRIVATE_KEY": "wJFV_Ugymv9fIPrNDox1tFYN3y2gV5VMximPbMMJdcQ",
        "HOME": "/h",
    }
    _, manager = build(
        with_auth(config), runtimes={"claude": FakeRuntime()}, environ=environ
    )
    assert environ == {"HOME": "/h"}
    manager.core.conn.close()


def test_auth_without_its_secret_refuses_to_start(config):
    with pytest.raises(RuntimeError, match="SWITCHBOARD_GOOGLE_CLIENT_SECRET"):
        build(with_auth(config), runtimes={"claude": FakeRuntime()}, environ={})
    assert not config.settings.db_path.exists()


def test_push_without_its_key_refuses_to_start(config):
    with pytest.raises(RuntimeError, match="SWITCHBOARD_VAPID_PRIVATE_KEY"):
        build(with_push(config), runtimes={"claude": FakeRuntime()}, environ={})
    assert not config.settings.db_path.exists()


def test_the_orchestrator_brain_records_its_tool_calls(config):
    from switchboard.app import claude_brain_factory
    from switchboard.orchestrator.tools import OrchestratorTools

    _, manager = build(config, runtimes={"claude": FakeRuntime()}, environ={})

    async def send(text: str) -> None:
        pass

    tools = OrchestratorTools(manager, send)
    brain = claude_brain_factory(config)(tools)
    assert brain.on_tool == tools.record_tool
    manager.core.conn.close()


def test_build_registers_codex_only_with_a_codex_account(tmp_path, config) -> None:
    _app, manager = build(config, environ={})
    assert set(manager.runtimes) == {"claude"}
    config.accounts.append(
        AccountConfig(alias="cx", provider="codex", config_dir=tmp_path / "cx")
    )
    _app, manager = build(config, environ={})
    assert set(manager.runtimes) == {"claude", "codex"}
    assert manager.runtimes["codex"].command[-3:] == [
        "app-server",
        "--listen",
        "stdio://",
    ]
    assert manager.runtimes["codex"].callbacks is manager


def test_codex_runtime_env_never_carries_daemon_secrets(tmp_path, config) -> None:
    from switchboard.runtimes.codex import CodexRuntime

    rt = CodexRuntime.for_config(
        config, {"PATH": "/b", TELEGRAM_TOKEN_ENV: "tok", "HOME": "/h"}
    )
    assert rt.env_for(tmp_path / "cx") == {
        "PATH": "/b",
        "HOME": "/h",
        "CODEX_HOME": str(tmp_path / "cx"),
    }


def test_build_seeds_the_persona_presets_once(config) -> None:
    from switchboard.core import persona_store

    for _ in range(2):  # a restart does not duplicate them
        build(config, runtimes={"claude": FakeRuntime()})
    core = Core(connect(config.settings.db_path))
    assert [p.name for p in persona_store.list_personas(core)] == [
        "Planner",
        "Builder",
        "Reviewer",
        "Stack Reviewer",
        # P2c gate: the helper presets (P2c Task 3) are seeded too.
        "Helper Reviewer",
        "Helper Researcher",
        # end P2c gate
        "Scout",
        "Pair Author",  # Pair Task 8
        "Pair Reviewer",  # Pair Task 8
        "Jam",  # 047 Task 2
        "Diagrammer",  # 087 T1
    ]


# M3c Task 3: account health monitor wiring.
def test_startup_does_not_wait_for_a_hung_probe_and_records_the_rest(config):
    import asyncio

    from switchboard.core import account_state as st
    from tests.test_health_monitor import FakeProber, ok

    async def hang():
        await asyncio.sleep(60)

    # cap = timeout + 10 = 11 s: the hung probe outlives the whole test.
    prober = FakeProber({"claude-a": hang, "claude-b": ok("b" * 16)})
    app, manager = build(config, runtimes={"claude": FakeRuntime()}, prober=prober)
    assert app.state.health is not None
    start = time.monotonic()
    with TestClient(app):
        assert time.monotonic() - start < 3  # startup did not wait for probes
        wait_for(lambda: st.get_state(manager.core, "claude-b").health == "ok")
        assert st.get_state(manager.core, "claude-a").health == "unknown"
    # Shutdown cancelled the hung probe instead of waiting for its cap.
    assert time.monotonic() - start < 6


def test_build_with_injected_runtimes_never_probes(config):
    app, _ = build(config, runtimes={"claude": FakeRuntime()})
    assert app.state.health is None


def test_production_build_probes(config):
    app, manager = build(config, environ={})
    assert app.state.health is not None
    manager.core.conn.close()


def test_a_notice_reaches_the_operator_and_a_recovery_pumps(config, monkeypatch):
    from switchboard.core import account_state as st
    from switchboard.core.account_state import ProbeResult
    from tests.test_health_monitor import FakeProber, ok

    # Only the health loop is fast: the queue tick (10 s) cannot be what starts
    # the task, so the monitor's own pump does.
    monkeypatch.setattr(app_module, "HEALTH_TICK_SECONDS", 0.05)
    make_repo(config.repos[0].path)
    results = {
        "claude-a": ProbeResult("auth", "not logged in"),
        "claude-b": ProbeResult("auth", "not logged in"),
    }
    app, manager = build(
        config, runtimes={"claude": FakeRuntime()}, prober=FakeProber(results)
    )
    core = manager.core
    with TestClient(app) as client:
        wait_for(lambda: not st.get_state(core, "claude-b").usable)
        r = client.post(
            "/api/tasks", headers=H, json={"title": "t", "repo": "app", "start": True}
        )
        tid = r.json()["id"]
        assert core.get_task(tid).status == "queued"
        # The operator hears about it on the existing path (web messages here).
        notes = core.conn.execute(
            "SELECT text FROM messages WHERE direction = 'orch_to_user'"
        ).fetchall()
        assert any("claude-a" in n[0] and "fix:" in n[0] for n in notes)
        results["claude-b"] = ok("b" * 16)
        client.app.state.health._last = None  # due now
        wait_for(lambda: bool(core.list_runs(task_id=tid)))
        assert core.list_runs(task_id=tid)[0].account == "claude-b"


# M3c Task 4: a run's rate-limit failure is probed (auth vs limit) by the
# same monitor; without probing it is decided from the text alone.
def test_the_run_manager_probes_through_the_health_monitor(config):
    from tests.test_health_monitor import FakeProber, ok

    prober = FakeProber({"claude-a": ok(), "claude-b": ok()})
    app, manager = build(config, runtimes={"claude": FakeRuntime()}, prober=prober)
    assert manager.health is app.state.health is not None
    _, manager = build(config, runtimes={"claude": FakeRuntime()})
    assert manager.health is None


# --- M4 final security review (I4) -------------------------------------------
# Failure modes (written before the code): popping the token from os.environ
# does not erase the daemon's launch environment, which a same-user process
# can read (macOS sysctl KERN_PROCARGS2; `process-info*` denial does not stop
# it, probed on macOS 27), so a validation command could read the token.
# `telegram_token_file` keeps it out of the environment; a file anyone else
# can read, a symlink or a directory is refused; the sandbox denies the file;
# doctor accepts the file instead of the variable.


def _token_file(tmp_path, mode=0o600, text="1:fromfile\n"):
    path = tmp_path / "telegram.token"
    path.write_text(text)
    path.chmod(mode)
    return path


def test_the_token_can_come_from_a_file(config, tmp_path, monkeypatch):
    import switchboard.app as app_module

    seen = []

    class Api(FakeApi):
        def __init__(self, token, **kw):
            seen.append(token)
            super().__init__()

    monkeypatch.setattr(app_module, "TelegramApi", Api)
    cfg = with_telegram(config)
    cfg.settings.telegram_token_file = _token_file(tmp_path)
    environ = {"HOME": "/h"}
    _, manager = build(
        cfg, runtimes={"claude": FakeRuntime()},
        brain_factory=lambda tools: IdleBrain(), environ=environ,
    )  # fmt: skip
    assert seen == ["1:fromfile"] and environ == {"HOME": "/h"}
    manager.core.conn.close()


@pytest.mark.parametrize("how", ["group-readable", "symlink", "directory", "empty"])
def test_an_unsafe_token_file_is_refused(config, tmp_path, how):
    cfg = with_telegram(config)
    if how == "group-readable":
        path = _token_file(tmp_path, 0o640)
    elif how == "symlink":
        path = tmp_path / "link.token"
        path.symlink_to(_token_file(tmp_path))
    elif how == "directory":
        path = tmp_path / "dir.token"
        path.mkdir()
    else:
        path = _token_file(tmp_path, text="\n")
    cfg.settings.telegram_token_file = path
    with pytest.raises(RuntimeError, match="telegram_token_file"):
        build(cfg, runtimes={"claude": FakeRuntime()}, environ={})
    assert not config.settings.db_path.exists()


def test_the_token_file_is_denied_to_validation_and_ok_for_doctor(config, tmp_path):
    from switchboard import doctor
    from switchboard.workflow import validation

    cfg = with_telegram(config)
    cfg.settings.telegram_token_file = _token_file(tmp_path)
    assert cfg.settings.telegram_token_file in validation.macos_deny_read(cfg)
    ok = doctor._telegram(cfg, {})
    assert ok.ok and "telegram_token_file" in ok.detail
    cfg.settings.telegram_token_file = tmp_path / "missing.token"
    bad = doctor._telegram(cfg, {})
    assert not bad.ok and "telegram_token_file" in bad.detail


# end M4 final security review (I4)
