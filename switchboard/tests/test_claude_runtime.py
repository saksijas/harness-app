import asyncio
import contextlib
import os
from dataclasses import replace
from pathlib import Path
from typing import ClassVar

from claude_agent_sdk import (
    AssistantMessage,
    PermissionResultAllow,
    PermissionResultDeny,
    ResultMessage,
    SystemMessage,
    TextBlock,
    ToolPermissionContext,
    ToolUseBlock,
)

from switchboard.config import SECRET_ENVS, TELEGRAM_TOKEN_ENV, SandboxConfig
from switchboard.core.runs import RunClosed
from switchboard.runtimes.base import RunSpec
from switchboard.runtimes.claude import ClaudeRuntime
from switchboard.runtimes.policy import CORE_PUBLISHES  # agents gh


class FakeClient:
    instances: ClassVar[list["FakeClient"]] = []

    def __init__(self, options):
        self.options = options
        self.queries: list[str] = []
        self.interrupted = False
        self.disconnects = 0
        self.inbox: asyncio.Queue = asyncio.Queue()
        FakeClient.instances.append(self)

    async def connect(self):
        pass

    async def disconnect(self):
        self.disconnects += 1
        await self.inbox.put(None)

    async def query(self, prompt):
        self.queries.append(prompt)

    async def interrupt(self):
        self.interrupted = True

    async def receive_messages(self):
        while (msg := await self.inbox.get()) is not None:
            if isinstance(msg, Exception):
                raise msg
            yield msg


class Recorder:
    def __init__(self):
        self.events = []
        self.answer = {}
        self.raises: BaseException | None = None
        self.tool_raises: BaseException | None = None
        self.activity_count = 0

    async def activity(self, run_id):
        self.activity_count += 1

    async def session_started(self, run_id, session_id):
        self.events.append(("session", session_id))

    async def message(self, run_id, text):
        self.events.append(("message", text))

    async def tool_use(self, run_id, tool, tool_input, tool_id=None):
        self.events.append(("tool", tool, tool_input))
        if self.tool_raises:
            raise self.tool_raises

    async def question(self, run_id, kind, body):
        self.events.append(("question", kind, body))
        if self.raises:
            raise self.raises
        return self.answer

    async def turn_finished(self, run_id, summary):
        self.events.append(("finished", summary))

    async def failed(self, run_id, error_kind, detail):
        self.events.append(("failed", error_kind))


def spec(tmp_path: Path, session_id: str | None = None) -> RunSpec:
    return RunSpec(
        run_id="r_1",
        cwd=tmp_path,
        config_dir=tmp_path / "cfg",
        model="claude-opus-5-5",
        session_id=session_id,
        auto_allow_commands=("uv run pytest",),
    )


def result(**kw):
    base = dict(
        subtype="success",
        duration_ms=1,
        duration_api_ms=1,
        is_error=False,
        num_turns=1,
        session_id="s-1",
        result="all done",
    )
    base.update(kw)
    return ResultMessage(**base)


async def start(tmp_path):
    FakeClient.instances.clear()
    rec = Recorder()
    rt = ClaudeRuntime(client_factory=FakeClient)
    rt.callbacks = rec
    await rt.start(spec(tmp_path), "do it")
    return rt, rec, FakeClient.instances[0]


async def test_options_and_stream(tmp_path):
    rt, rec, client = await start(tmp_path)
    assert client.options.cwd == tmp_path
    assert client.options.env["CLAUDE_CONFIG_DIR"] == str(tmp_path / "cfg")
    assert client.options.model == "claude-opus-5-5"
    assert client.options.permission_mode == "default"
    # M4S Task 19 (deliberate change; was ["project"]): no setting source.
    assert client.options.setting_sources == []
    assert client.options.can_use_tool is not None
    assert client.queries == ["do it"]
    await client.inbox.put(SystemMessage(subtype="init", data={"session_id": "s-1"}))
    await client.inbox.put(
        AssistantMessage(content=[TextBlock(text="working")], model="m")
    )
    await client.inbox.put(result())
    await asyncio.sleep(0.01)
    assert rec.events == [
        ("session", "s-1"),
        ("message", "working"),
        ("session", "s-1"),
        ("finished", "all done"),
    ]
    await rt.close("r_1")
    assert not rt.has_session("r_1")


async def test_resume_passes_session_id(tmp_path):
    FakeClient.instances.clear()
    rt = ClaudeRuntime(client_factory=FakeClient)
    rt.callbacks = Recorder()
    await rt.resume(spec(tmp_path, session_id="s-9"), "continue")
    client = FakeClient.instances[0]
    assert client.options.resume == "s-9"
    assert client.queries == ["continue"]
    await rt.close("r_1")


async def test_rate_limit_result_reports_failure(tmp_path):
    rt, rec, client = await start(tmp_path)

    async def failed_and_close(run_id, error_kind, detail):
        rec.events.append(("failed", error_kind))
        await rt.close(run_id)  # what RunManager.failed does
        rec.events.append(("closed",))

    rec.failed = failed_and_close
    await client.inbox.put(result(is_error=True, api_error_status=429, result="limit"))
    await asyncio.sleep(0.01)
    assert rec.events[-2:] == [("failed", "rate_limit"), ("closed",)]
    assert not rt.has_session("r_1")


async def test_error_kinds_auth_and_crash(tmp_path):
    for status, kind in ((401, "auth"), (403, "auth"), (500, "crash"), (None, "crash")):
        rt, rec, client = await start(tmp_path)
        await client.inbox.put(
            result(is_error=True, api_error_status=status, result="x")
        )
        await asyncio.sleep(0.01)
        assert ("failed", kind) in rec.events, (status, rec.events)
        await rt.close("r_1")


async def test_stream_exception_reports_crash_and_drops_session(tmp_path):
    rt, rec, client = await start(tmp_path)
    await client.inbox.put(RuntimeError("boom"))
    await asyncio.sleep(0.01)
    assert rec.events == [("failed", "crash")]
    assert not rt.has_session("r_1")


async def test_close_is_idempotent_and_cancels_pump(tmp_path):
    rt, _rec, client = await start(tmp_path)
    pump = rt._sessions["r_1"].pump
    await rt.close("r_1")
    await rt.close("r_1")
    await asyncio.sleep(0)
    assert client.disconnects == 1
    assert pump.done()
    assert not rt.has_session("r_1")


async def test_close_from_pump_does_not_cancel_failure_handling(tmp_path):
    rt, rec, client = await start(tmp_path)

    async def failed_and_close(run_id, error_kind, detail):
        await rt.close(run_id)
        await asyncio.sleep(0)  # would raise CancelledError if pump self-cancelled
        rec.events.append(("after_close",))

    rec.failed = failed_and_close
    await client.inbox.put(result(is_error=True, result="x"))
    await asyncio.sleep(0.01)
    assert rec.events[-1] == ("after_close",)


async def test_permission_callback(tmp_path):
    _rt, rec, client = await start(tmp_path)
    can_use = client.options.can_use_tool
    ctx = ToolPermissionContext(tool_use_id="tu_1", title="Run make deploy")
    allowed = await can_use("Bash", {"command": "uv run pytest"}, ctx)
    assert isinstance(allowed, PermissionResultAllow)
    assert rec.events == []  # auto-allowed: no question
    rec.answer = {"allow": False, "message": "no deploying"}
    denied = await can_use("Bash", {"command": "make deploy"}, ctx)
    assert isinstance(denied, PermissionResultDeny) and denied.message == "no deploying"
    assert rec.events[-1][:2] == ("question", "permission")
    rec.answer = {"allow": True}
    ok = await can_use("Bash", {"command": "make deploy"}, ctx)
    assert isinstance(ok, PermissionResultAllow)
    rec.answer = {}
    default = await can_use("Bash", {"command": "make deploy"}, ctx)
    assert isinstance(default, PermissionResultDeny)
    assert default.message == "Denied by operator"
    # agents gh: a push is never the operator's question: Core publishes
    asked = len(rec.events)
    push = await can_use("Bash", {"command": "git push"}, ctx)
    assert isinstance(push, PermissionResultDeny) and push.message == CORE_PUBLISHES
    assert len(rec.events) == asked


async def test_ask_user_question(tmp_path):
    _rt, rec, client = await start(tmp_path)
    qs = [
        {
            "question": "A or B?",
            "header": "Pick",
            "multiSelect": False,
            "options": [
                {"label": "A", "description": ""},
                {"label": "B", "description": ""},
            ],
        }
    ]
    rec.answer = {"answers": {"A or B?": "B"}}
    res = await client.options.can_use_tool(
        "AskUserQuestion", {"questions": qs}, ToolPermissionContext(tool_use_id="t")
    )
    assert rec.events[-1] == ("question", "decision", {"questions": qs})
    assert res.updated_input == {"questions": qs, "answers": {"A or B?": "B"}}


async def test_question_on_closed_run_denies_with_interrupt(tmp_path):
    _rt, rec, client = await start(tmp_path)
    rec.raises = RunClosed("r_1")
    res = await client.options.can_use_tool(
        "Bash", {"command": "make deploy"}, ToolPermissionContext(tool_use_id="t")
    )
    assert isinstance(res, PermissionResultDeny)
    assert res.message == "Run was stopped" and res.interrupt is True


async def test_waiter_cancelled_denies_but_real_cancellation_propagates(tmp_path):
    _rt, rec, client = await start(tmp_path)
    ctx = ToolPermissionContext(tool_use_id="t")
    # RunManager cancels the question waiter: our task is not itself cancelled.
    rec.raises = asyncio.CancelledError()
    res = await client.options.can_use_tool("Bash", {"command": "make deploy"}, ctx)
    assert isinstance(res, PermissionResultDeny) and res.interrupt is True

    # The task itself being cancelled must not be swallowed.
    started = asyncio.Event()

    async def blocking(run_id, kind, body):
        started.set()
        await asyncio.Event().wait()

    rec.question = blocking
    task = asyncio.create_task(
        client.options.can_use_tool("Bash", {"command": "make deploy"}, ctx)
    )
    await started.wait()
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task
    assert task.cancelled()


async def test_ask_user_question_closed_run_denies(tmp_path):
    _rt, rec, client = await start(tmp_path)
    rec.raises = RunClosed("r_1")
    res = await client.options.can_use_tool(
        "AskUserQuestion", {"questions": []}, ToolPermissionContext(tool_use_id="t")
    )
    assert isinstance(res, PermissionResultDeny) and res.interrupt is True


async def test_send_interrupt_mode(tmp_path):
    rt, _rec, client = await start(tmp_path)
    await rt.send("r_1", "stop and use X", "interrupt")
    assert client.interrupted and client.queries[-1] == "stop and use X"


async def test_send_queue_mode_does_not_interrupt(tmp_path):
    rt, _rec, client = await start(tmp_path)
    await rt.send("r_1", "later", "queue")
    assert not client.interrupted and client.queries[-1] == "later"


# 059 agents unblock: an interrupted turn's result is no crash (2026-11-06:
# five healthy composed agents sent message_agent(mode=interrupt) each failed
# crash: the CLI ends the interrupted turn with an is_error result, Core read
# it as a crash, its retry closed the session from inside the pump, and the
# old pump's ClosedResourceError then failed the resumed session).
INTERRUPTED = {"subtype": "error_during_execution", "is_error": True, "result": None}


async def _drain(client):
    for _ in range(50):
        if client.inbox.empty():
            break
        await asyncio.sleep(0)
    await asyncio.sleep(0)


async def test_interrupt_then_message_keeps_the_run_going(tmp_path):
    rt, rec, client = await start(tmp_path)
    await rt.interrupt("r_1")
    await rt.send("r_1", "use X instead", "queue")
    await client.inbox.put(result(**INTERRUPTED))
    await client.inbox.put(result(result="done with X"))
    await _drain(client)
    assert [e for e in rec.events if e[0] in ("failed", "finished")] == [
        ("finished", "done with X")
    ]
    assert rt.has_session("r_1")


async def test_send_interrupt_mode_result_is_no_crash(tmp_path):
    rt, rec, client = await start(tmp_path)
    await rt.send("r_1", "stop and use X", "interrupt")
    await client.inbox.put(result(**INTERRUPTED))
    await _drain(client)
    assert not [e for e in rec.events if e[0] == "failed"]


async def test_interrupt_alone_ends_the_turn(tmp_path):
    rt, rec, client = await start(tmp_path)
    await rt.interrupt("r_1")
    await client.inbox.put(result(**INTERRUPTED))
    await _drain(client)
    assert [e for e in rec.events if e[0] in ("failed", "finished")] == [
        ("finished", "")
    ]


async def test_an_error_result_without_an_interrupt_still_fails(tmp_path):
    _rt, rec, client = await start(tmp_path)
    await client.inbox.put(result(**INTERRUPTED))
    await _drain(client)
    assert ("failed", "crash") in rec.events


async def test_a_replaced_sessions_old_pump_fails_nothing(tmp_path):
    rt, rec, client = await start(tmp_path)
    rt._sessions.pop("r_1")  # closed from inside the pump (a crash retry)
    await client.inbox.put(RuntimeError("ClosedResourceError()"))
    await _drain(client)
    assert not [e for e in rec.events if e[0] == "failed"]


async def test_message_agent_interrupt_stops_the_turn_once(monkeypatch):
    from types import SimpleNamespace

    from switchboard.compose import agents, records

    calls = []
    agent = SimpleNamespace(state="running", run_id="r_1")
    monkeypatch.setattr(records, "agent", lambda core, agent_id: agent)

    class Manager:
        def agent_run_opening(self, run_id):
            return False

        async def interrupt(self, run_id):
            calls.append(("interrupt", run_id))

        async def send(self, run_id, text, mode, source):
            calls.append(("send", run_id, mode))

    await agents.message(Manager(), None, "t_a", "use X", "interrupt")
    assert calls == [("interrupt", "r_1"), ("send", "r_1", "queue")]


# end 059 agents unblock


async def test_every_stream_message_counts_as_activity(tmp_path):
    rt, rec, client = await start(tmp_path)
    tool_only = AssistantMessage(
        content=[ToolUseBlock(id="tu_1", name="Bash", input={"command": "ls"})],
        model="m",
    )
    await client.inbox.put(SystemMessage(subtype="init", data={"session_id": "s-1"}))
    await client.inbox.put(tool_only)
    await client.inbox.put(tool_only)
    await asyncio.sleep(0.01)
    assert rec.activity_count == 3
    assert not [e for e in rec.events if e[0] == "message"]  # no text: no message
    assert [e for e in rec.events if e[0] == "tool"] == [
        ("tool", "Bash", {"command": "ls"}),
        ("tool", "Bash", {"command": "ls"}),
    ]
    await rt.close("r_1")


async def test_text_then_tool_calls_are_reported_in_order(tmp_path):
    rt, rec, client = await start(tmp_path)
    mixed = AssistantMessage(
        content=[
            TextBlock(text="Running the tests."),
            ToolUseBlock(id="tu_1", name="Bash", input={"command": "uv run pytest"}),
            ToolUseBlock(id="tu_2", name="Read", input={"file_path": "README.md"}),
        ],
        model="m",
    )
    await client.inbox.put(mixed)
    await asyncio.sleep(0.01)
    assert rec.events == [
        ("message", "Running the tests."),
        ("tool", "Bash", {"command": "uv run pytest"}),
        ("tool", "Read", {"file_path": "README.md"}),
    ]
    await rt.close("r_1")


async def test_a_failing_tool_callback_does_not_break_the_stream(tmp_path):
    rt, rec, client = await start(tmp_path)
    rec.tool_raises = RuntimeError("database is locked")
    tool_only = AssistantMessage(
        content=[ToolUseBlock(id="tu_1", name="Bash", input={"command": "ls"})],
        model="m",
    )
    await client.inbox.put(tool_only)
    await client.inbox.put(
        AssistantMessage(content=[TextBlock(text="still alive")], model="m")
    )
    await asyncio.sleep(0.01)
    assert ("message", "still alive") in rec.events
    assert not [e for e in rec.events if e[0] == "failed"]
    await rt.close("r_1")


async def test_close_cancels_pump_even_if_disconnect_raises(tmp_path):
    rt, _rec, client = await start(tmp_path)
    pump = rt._sessions["r_1"].pump

    async def broken_disconnect():
        raise RuntimeError("transport gone")

    client.disconnect = broken_disconnect
    with contextlib.suppress(RuntimeError):
        await rt.close("r_1")
    await asyncio.sleep(0)
    assert pump.cancelled()
    assert not rt.has_session("r_1")


async def test_stream_end_drops_only_its_own_session(tmp_path):
    rt, _rec, old = await start(tmp_path)
    await old.inbox.put(None)  # CLI exited: stream ends without an error
    await asyncio.sleep(0.01)
    assert not rt.has_session("r_1")

    rt2, _rec2, stale = await start(tmp_path)
    del rt2._sessions["r_1"]  # stale pump still running, session replaced
    await rt2.resume(spec(tmp_path, session_id="s-1"), "again")
    await stale.inbox.put(None)
    await asyncio.sleep(0.01)
    assert rt2.has_session("r_1")
    assert rt2._sessions["r_1"].client is FakeClient.instances[-1]
    await rt2.close("r_1")


# Worker isolation. Failure modes: auto-allowed sandboxed Bash; silently
# unsandboxed when bubblewrap is missing; unsandboxed retries allowed; git commit
# blocked by the sandbox; a writable .git/hooks or .git/config; the bot token or
# another SWITCHBOARD_* secret reaching the CLI env; worker_cli unused; a sandbox
# dict sent although the sandbox is disabled; sandboxed commands able to read an
# account's CLAUDE_CONFIG_DIR (OAuth credentials, session transcripts including
# the orchestrator's) - ruling final #3.


async def test_worker_isolation_options(tmp_path):
    FakeClient.instances.clear()
    cli = Path("/usr/local/libexec/switchboard/worker-cli")
    orch_dir = tmp_path / "orch-acct"
    rt = ClaudeRuntime(
        client_factory=FakeClient,
        cli_path=cli,
        sandbox=SandboxConfig(network_allowed_domains=["pypi.org"]),
        deny_read=[orch_dir, tmp_path / "cfg"],
    )
    rt.callbacks = Recorder()
    git_dir = tmp_path / "repo" / ".git"
    await rt.start(replace(spec(tmp_path), git_dir=git_dir), "go")
    options = FakeClient.instances[0].options
    assert options.cli_path == cli
    assert options.sandbox == {
        "enabled": True,
        "failIfUnavailable": True,
        "autoAllowBashIfSandboxed": False,
        "allowUnsandboxedCommands": False,
        "excludedCommands": [],
        "network": {"allowedDomains": ["pypi.org"]},
        "filesystem": {
            "allowWrite": [str(git_dir)],
            "denyWrite": [str(git_dir / "hooks"), str(git_dir / "config")],
            # The run's own account first, then every other account, once each.
            "denyRead": [str(tmp_path / "cfg"), str(orch_dir)],
        },
    }
    assert options.env["SWITCHBOARD_TELEGRAM_TOKEN"] == ""
    assert options.env["CLAUDE_CONFIG_DIR"] == str(tmp_path / "cfg")
    await rt.close("r_1")


async def test_no_wrapper_or_sandbox_unless_configured(tmp_path):
    rt, rec, client = await start(tmp_path)
    assert client.options.cli_path is None and client.options.sandbox is None
    disabled = ClaudeRuntime(
        client_factory=FakeClient, sandbox=SandboxConfig(enabled=False)
    )
    disabled.callbacks = rec
    await disabled.start(replace(spec(tmp_path), run_id="r_2"), "go")
    assert FakeClient.instances[-1].options.sandbox is None
    await rt.close("r_1")
    await disabled.close("r_2")


async def test_runtime_never_hands_switchboard_secrets_to_the_cli(
    tmp_path, monkeypatch
):
    # The SDK builds the CLI env as {**os.environ, **options.env}. Task 11 pops
    # the token from os.environ at startup; the runtime additionally blanks it
    # and must never copy any SWITCHBOARD_* value into options.env.
    monkeypatch.setenv(TELEGRAM_TOKEN_ENV, "123:secret")
    monkeypatch.setenv("SWITCHBOARD_OTHER_SECRET", "hunter2")
    FakeClient.instances.clear()
    rt = ClaudeRuntime(client_factory=FakeClient, sandbox=SandboxConfig())
    rt.callbacks = Recorder()
    await rt.start(spec(tmp_path), "go")
    env = FakeClient.instances[0].options.env
    assert env[TELEGRAM_TOKEN_ENV] == ""
    # Every daemon secret is blanked; nothing else from SWITCHBOARD_* is copied.
    assert {k: v for k, v in env.items() if k.startswith("SWITCHBOARD_")} == {
        name: "" for name in SECRET_ENVS
    } | {"SWITCHBOARD_LINEAR_API_KEY": ""} | {  # M4L Task 1: blanked, never copied
        "SWITCHBOARD_CIRCLECI_TOKEN": ""  # 081
    }
    assert not {"123:secret", "hunter2"} & set(env.values())
    merged = {**os.environ, **env}  # what the SDK hands the CLI process
    assert merged[TELEGRAM_TOKEN_ENV] == ""
    await rt.close("r_1")


async def test_worker_sandbox_denies_reading_every_account_config_dir(
    tmp_path, config
):
    """for_config (what app.build uses) hides all accounts' config dirs."""
    FakeClient.instances.clear()
    config.settings.worker_cli = Path("/usr/local/libexec/switchboard/worker-cli")
    rt = ClaudeRuntime.for_config(config, client_factory=FakeClient)
    assert rt.cli_path == config.settings.worker_cli
    assert rt.sandbox is config.settings.sandbox
    rt.callbacks = Recorder()
    await rt.start(replace(spec(tmp_path), config_dir=tmp_path / "cb"), "go")
    sandbox = FakeClient.instances[0].options.sandbox
    # M3c Task 11: this config is laptop mode (no worker_user), so $HOME is
    # denied too, after the accounts, with the run's paths re-allowed.
    from switchboard.runtimes.home_confine import home_confinement

    home = home_confinement(config)
    assert home is not None
    accounts = [str(tmp_path / "cb"), str(tmp_path / "ca")]
    assert sandbox["filesystem"] == {
        "denyRead": list(dict.fromkeys([*accounts, *map(str, home.deny)])),
        "allowRead": list(dict.fromkeys(map(str, home.allow))),
    }
    await rt.close("r_1")
    off = ClaudeRuntime(client_factory=FakeClient, deny_read=[tmp_path / "ca"])
    assert off.isolation(tmp_path / "ca", None)["sandbox"] is None
