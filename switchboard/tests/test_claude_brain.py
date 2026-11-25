"""ClaudeBrain against a fake ClaudeSDKClient (no real Claude calls).

Failure modes pinned here:
1. `Read`/`Glob`/`Grep` in `allowed_tools` -> auto-approved before
   `can_use_tool` runs, so repo containment is bypassed.
2. Built-in tools not restricted -> Bash/Edit/Write exist in the session and
   are one misconfigured rule away.
3. User or project settings loaded -> their allow rules shadow `can_use_tool`.
4. The wrong session is resumed (`resume` ignored, or a stale id forced).
5. The stream ends without a `ResultMessage` (CLI exit) and `ask` hangs or
   reports success.
6. `ask` before `open`, or `close` twice, raises and wedges the loop.
7. The orchestrator CLI inherits the bot token, runs with the wrong account
   (CLAUDE_CONFIG_DIR), the wrong model, as the daemon user (no worker_cli),
   or in a cwd that does not exist.
8. The policy raises inside `can_use_tool` -> the SDK control request errors
   instead of a clean denial.
9. A connect that times out never stored the client -> `close` cannot reach
   it and the CLI is orphaned.
10. `close` hangs on a wedged CLI (interrupt or disconnect never returns)
    past the orchestrator's close timeout.
11. `disconnect` fails or is cancelled (the SDK's own terminate/kill escalation
    is skipped on an asyncio cancellation) -> the CLI process keeps running and
    keeps acting on the session.
12. The kill step raises on a client without a transport/process, or signals a
    process that already exited.
13. The CLI ignores SIGTERM -> it is never SIGKILLed.
14. The close budget (interrupt + disconnect + kill) exceeds the orchestrator's
    close timeout, so the outer timeout cancels close before the kill runs.
15. `open` while a previous client is still set orphans the previous CLI.
16. The shadowing warning is not suppressed (noise on every reconnect) or is
    suppressed too broadly (a real shadowing of Read/Bash would go unseen).
17. The system prompt changes between sessions (no prompt caching) or drops a
    rule: never claims to answer permission/decision/failure questions, the
    user sees only reply_to_user, short phone-friendly replies.
"""

import asyncio
import signal
import warnings
from pathlib import Path
from typing import ClassVar

import pytest
from claude_agent_sdk import (
    AssistantMessage,
    CanUseToolShadowedWarning,
    PermissionResultAllow,
    PermissionResultDeny,
    ResultMessage,
    TextBlock,
    ToolPermissionContext,
)
from claude_agent_sdk.types import _get_can_use_tool_shadowed_warning

from switchboard.config import RepoConfig, SandboxConfig
from switchboard.orchestrator import claude_brain as brain_module
from switchboard.orchestrator.agent import CLOSE_TIMEOUT_SECONDS, BrainReply
from switchboard.orchestrator.claude_brain import ClaudeBrain
from switchboard.orchestrator.prompt import system_prompt
from switchboard.orchestrator.tools import allowed_tool_names
from switchboard.runtimes.sandbox import isolation_options


class FakeProcess:
    """Stands in for the transport's anyio Process."""

    def __init__(self, *, ignores_sigterm: bool = False) -> None:
        self.returncode: int | None = None
        self.signals: list[int] = []
        self.ignores_sigterm = ignores_sigterm
        self._exited = asyncio.Event()

    def terminate(self) -> None:
        self.signals.append(signal.SIGTERM)
        if not self.ignores_sigterm:
            self._exit(-signal.SIGTERM)

    def kill(self) -> None:
        self.signals.append(signal.SIGKILL)
        self._exit(-signal.SIGKILL)

    def _exit(self, code: int) -> None:
        self.returncode = code
        self._exited.set()

    async def wait(self) -> int:
        await self._exited.wait()
        assert self.returncode is not None
        return self.returncode


class Transport:
    def __init__(self, process: FakeProcess | None) -> None:
        self._process = process


async def _hang() -> None:
    await asyncio.Event().wait()


class FakeClient:
    instances: ClassVar[list["FakeClient"]] = []
    script: ClassVar[list] = []
    # Behaviour switches for the next clients created.
    connect_hangs: ClassVar[bool] = False
    interrupt_hangs: ClassVar[bool] = False
    disconnect_mode: ClassVar[str] = "ok"  # ok | raise | hang
    ignores_sigterm: ClassVar[bool] = False

    def __init__(self, options):
        self.options = options
        self.queries: list[str] = []
        self.connected = False
        self.interrupts = 0
        self.disconnects = 0
        self.process = FakeProcess(ignores_sigterm=FakeClient.ignores_sigterm)
        # Mirrors ClaudeSDKClient: the subprocess transport is set during
        # connect and cleared by disconnect.
        self._transport: Transport | None = None
        FakeClient.instances.append(self)

    async def connect(self):
        self._transport = Transport(self.process)
        # The real client emits this from connect() (types._configure_can_use_tool).
        message = _get_can_use_tool_shadowed_warning(
            self.options.permission_mode, self.options.allowed_tools
        )
        if message is not None:
            warnings.warn(message, CanUseToolShadowedWarning, stacklevel=2)
        if FakeClient.connect_hangs:
            await _hang()
        self.connected = True

    async def interrupt(self):
        self.interrupts += 1
        if FakeClient.interrupt_hangs:
            await _hang()

    async def disconnect(self):
        self.disconnects += 1
        if FakeClient.disconnect_mode == "raise":
            raise RuntimeError("disconnect failed")
        if FakeClient.disconnect_mode == "hang":
            await _hang()
        # A clean disconnect lets the CLI exit (the SDK waits for it).
        self.process._exit(0)
        self._transport = None

    async def query(self, prompt):
        self.queries.append(prompt)

    async def receive_response(self):
        for msg in FakeClient.script:
            yield msg


def result(**kw) -> ResultMessage:
    base = dict(
        subtype="success", duration_ms=1, duration_api_ms=1, is_error=False,
        num_turns=1, session_id="orch-1", result="done",
    )  # fmt: skip
    base.update(kw)
    return ResultMessage(**base)


@pytest.fixture
def brain(tmp_path) -> ClaudeBrain:
    FakeClient.instances.clear()
    FakeClient.script = []
    FakeClient.connect_hangs = False
    FakeClient.interrupt_hangs = False
    FakeClient.disconnect_mode = "ok"
    FakeClient.ignores_sigterm = False
    repo = tmp_path / "repo"
    repo.mkdir()
    b = ClaudeBrain(
        model="claude-opus-5-5",
        config_dir=tmp_path / "acct",
        cwd=tmp_path / "wt" / "_orchestrator",
        server={"type": "sdk", "name": "switchboard", "instance": None},
        allowed_tools=allowed_tool_names(),
        repos=[RepoConfig(alias="app", path=repo)],
        cli_path=Path("/usr/local/libexec/switchboard/worker-cli"),
        sandbox=SandboxConfig(),
        client_factory=FakeClient,
    )
    # Short close budget so the wedged-CLI tests finish quickly.
    b.interrupt_timeout = 0.05
    b.disconnect_timeout = 0.05
    b.kill_grace = 0.05
    return b


# --- options ---------------------------------------------------------------


def test_options_restrict_tools_and_settings(brain, tmp_path) -> None:
    options = brain.options("orch-0")
    assert options.tools == ["Read", "Glob", "Grep"]
    assert options.allowed_tools == allowed_tool_names()
    # M4L Task 10, a deliberate change: + deliver_linear_issue.
    # M4b Task 13, a deliberate change: + create/rerun_stack_review.
    # yolo mode, a deliberate change: + propose_grant.
    # P2b Task 8, a deliberate change: + deliver_github_issue.
    # Orchestrator repo tools, a deliberate change: + sync_repo, github_read.
    # Orchestrator control, a deliberate change: + pause_delivery,
    # resume_delivery, amend_delivery, read_task_notes, progress.
    # config changes, a deliberate change: + change_config.
    # Orchestrator push_branch, a deliberate change: + push_branch.
    # 031 Task 2, a deliberate change: + note, notebook_read.
    # 031 Task 3, a deliberate change: + request_plan_approval, ask_operator.
    # 031 Task 4, a deliberate change: + open_task, linear_read.
    # 031 Task 5, a deliberate change: + open_pr, finish.
    # 031 Task 6, a deliberate change: + spawn_agent, message_agent, stop_agent.
    # 031 Task 7, a deliberate change: + wait_for.
    # M4 Task 16: + 3 delivery tools; fullaccess: + 4 chores and status, and
    # the PR list; 041, a deliberate change: + add_repo
    # orchestrator first, a deliberate change: + fetch_ref, gh_api, place_file
    # 031 Task 14, a deliberate change: - the four Deliver tools
    # 050 Task 9, a deliberate change: + retry_task, resume_task, start_over_task
    # 049 Task 7, a deliberate change: + install_mcp, remove_mcp
    # 034 Task 5, a deliberate change: + record_gate_result
    # 052 Task 5, a deliberate change: + crew_drain, crew_undrain, crew_stop_all
    # direct mode, a deliberate change: + waive_plan
    # 032 Task 2, a deliberate change: + queue_study
    # 088 T15, a deliberate change: + crew_host_pause, crew_host_stop,
    # crew_host_resume
    # 088 T17, a deliberate change: + crew_loops, crew_fleet, crew_needs
    # 091 Task 7, a deliberate change: + create_issue
    assert len(options.allowed_tools) == 63
    # end 031 Task 7
    # end 031 Task 6
    # end 031 Task 5
    # end 031 Task 4
    # end 031 Task 3
    # end 031 Task 2
    assert all(t.startswith("mcp__switchboard__") for t in options.allowed_tools)
    assert not {"Read", "Glob", "Grep"} & set(options.allowed_tools)
    assert list(options.mcp_servers) == ["switchboard"]
    assert options.strict_mcp_config is True and options.setting_sources == []
    assert options.permission_mode == "default" and options.can_use_tool is not None
    assert options.resume == "orch-0" and options.model == "claude-opus-5-5"
    assert options.cwd == tmp_path / "wt" / "_orchestrator"
    assert options.cli_path == Path("/usr/local/libexec/switchboard/worker-cli")
    assert options.env == {
        "CLAUDE_CONFIG_DIR": str(tmp_path / "acct"),
        # Fix accounts-live: the Keychain item is pinned to the account dir.
        "CLAUDE_SECURESTORAGE_CONFIG_DIR": str(tmp_path / "acct"),
        "SWITCHBOARD_TELEGRAM_TOKEN": "",
        "SWITCHBOARD_GOOGLE_CLIENT_SECRET": "",
        "SWITCHBOARD_VAPID_PRIVATE_KEY": "",
        # M3c Task 8: the GitHub names are blanked too.
        "GH_TOKEN": "",
        "GITHUB_TOKEN": "",
        "GH_ENTERPRISE_TOKEN": "",
        "GITHUB_ENTERPRISE_TOKEN": "",
        "GH_CONFIG_DIR": "",
        # M4L Task 1: and the Linear names.
        "LINEAR_API_KEY": "",
        "SWITCHBOARD_LINEAR_API_KEY": "",
        # end M4L Task 1
        # 081: and the CircleCI token names.
        "CIRCLECI_TOKEN": "",
        "CIRCLE_TOKEN": "",
        "SWITCHBOARD_CIRCLECI_TOKEN": "",
        # end 081
        # 088 T4: and the Slack tokens and E2E login (crew.py's alone).
        "SLACK_USER_TOKEN": "",
        "SLACK_BOT_TOKEN": "",
        "E2E_EMAIL": "",
        "E2E_PASSWORD": "",
        # end 088 T4
        # M4S Task 8: and the agent sockets and askpass programs.
        "SSH_AUTH_SOCK": "",
        "SSH_AGENT_PID": "",
        "SSH_ASKPASS": "",
        "GIT_ASKPASS": "",
        "GPG_AGENT_INFO": "",
        # end M4S Task 8
        # M4S Task 19 (deliberate change): the model credentials are blanked
        # too, and auto-memory is off (also in --settings, below).
        "ANTHROPIC_API_KEY": "",
        "ANTHROPIC_AUTH_TOKEN": "",
        "CLAUDE_CODE_OAUTH_TOKEN": "",
        "ANTHROPIC_FOUNDRY_API_KEY": "",
        "AWS_BEARER_TOKEN_BEDROCK": "",
        "OPENAI_API_KEY": "",
        "CODEX_API_KEY": "",
        "AZURE_OPENAI_API_KEY": "",
        "GEMINI_API_KEY": "",
        "GOOGLE_API_KEY": "",
        "OPENROUTER_API_KEY": "",
        "CLAUDE_CODE_DISABLE_AUTO_MEMORY": "1",
        # end M4S Task 19
    }
    assert options.settings == '{"autoMemoryEnabled": false}'  # M4S Task 19
    expected = isolation_options(tmp_path / "acct", SandboxConfig())
    assert options.env == expected["env"] and options.sandbox == expected["sandbox"]
    assert options.sandbox["enabled"] is True
    assert options.sandbox["autoAllowBashIfSandboxed"] is False
    assert options.sandbox["allowUnsandboxedCommands"] is False
    assert options.sandbox["failIfUnavailable"] is True
    # The orchestrator writes nothing, and its sandbox (it has no Bash today)
    # would not let a command read its own account's credentials/transcripts.
    assert options.sandbox["filesystem"] == {"denyRead": [str(tmp_path / "acct")]}
    assert "reply_to_user" in options.system_prompt
    assert f"app = {tmp_path / 'repo'}" in options.system_prompt
    assert brain.options(None).resume is None


def test_options_without_worker_cli_or_sandbox(tmp_path) -> None:
    plain = ClaudeBrain(
        model="claude-opus-5-5",
        config_dir=tmp_path / "acct",
        cwd=tmp_path / "wt" / "_orchestrator",
        server={"type": "sdk", "name": "switchboard", "instance": None},
        allowed_tools=allowed_tool_names(),
        repos=[],
        client_factory=FakeClient,
    )
    options = plain.options(None)
    assert options.cli_path is None and options.sandbox is None
    assert options.env["SWITCHBOARD_TELEGRAM_TOKEN"] == ""


def test_system_prompt_is_stable_and_states_the_rules(brain, tmp_path) -> None:
    repos = [RepoConfig(alias="app", path=tmp_path / "repo")]
    assert system_prompt(repos) == system_prompt(list(repos))
    assert brain.options("a").system_prompt == brain.options(None).system_prompt
    text = system_prompt(repos)
    for needle in (
        "reply_to_user",
        "Permission, approval, decision and failure questions",
        "never",
        "claim",
        "short",
        "phone",
        "No Markdown".lower(),
    ):
        assert needle.lower() in text.lower(), needle
    assert "(none configured)" in system_prompt([])


# --- session ---------------------------------------------------------------


async def test_open_creates_cwd_and_connects(brain, tmp_path) -> None:
    await brain.open("orch-0")
    client = FakeClient.instances[0]
    assert client.connected and client.options.resume == "orch-0"
    assert (tmp_path / "wt" / "_orchestrator").is_dir()


async def test_ask_returns_the_result(brain) -> None:
    FakeClient.script = [
        AssistantMessage(content=[TextBlock(text="thinking")], model="m"),
        result(session_id="orch-2", result="replied"),
    ]
    await brain.open(None)
    reply = await brain.ask("[user_message] hi")
    assert reply == BrainReply(session_id="orch-2", is_error=False, text="replied")
    assert FakeClient.instances[0].queries == ["[user_message] hi"]
    FakeClient.script = [result(is_error=True, result="API Error: 529")]
    assert (await brain.ask("again")).is_error is True
    FakeClient.script = [result(result=None)]
    assert (await brain.ask("empty")).text == ""


async def test_stream_without_a_result_raises(brain) -> None:
    FakeClient.script = [AssistantMessage(content=[TextBlock(text="x")], model="m")]
    await brain.open(None)
    with pytest.raises(RuntimeError, match="without a result"):
        await brain.ask("hi")


async def test_ask_before_open_and_double_close(brain) -> None:
    with pytest.raises(RuntimeError, match="not open"):
        await brain.ask("hi")
    await brain.close()  # never opened: a no-op
    await brain.open(None)
    await brain.close()
    await brain.close()
    assert FakeClient.instances[0].disconnects == 1
    with pytest.raises(RuntimeError, match="not open"):
        await brain.ask("hi")


async def test_reopen_closes_the_previous_client(brain) -> None:
    await brain.open(None)
    await brain.open("orch-1")
    first, second = FakeClient.instances
    assert first.disconnects == 1 and second.connected


# --- close never leaves a CLI behind ----------------------------------------


async def test_close_interrupts_then_disconnects(brain) -> None:
    await brain.open(None)
    client = FakeClient.instances[0]
    await brain.close()
    assert (client.interrupts, client.disconnects) == (1, 1)
    assert client.process.signals == []  # exited cleanly: no signal needed


async def test_timed_out_connect_is_still_closed(brain) -> None:
    FakeClient.connect_hangs = True
    with pytest.raises(TimeoutError):
        async with asyncio.timeout(0.05):
            await brain.open(None)
    client = FakeClient.instances[0]
    await brain.close()
    assert client.disconnects == 1
    assert client.process.returncode is not None


@pytest.mark.parametrize("mode", ["raise", "hang"])
async def test_failed_disconnect_kills_the_cli(brain, mode) -> None:
    FakeClient.disconnect_mode = mode
    await brain.open(None)
    client = FakeClient.instances[0]
    async with asyncio.timeout(2):
        await brain.close()
    assert client.process.signals == [signal.SIGTERM]
    assert client.process.returncode == -signal.SIGTERM


async def test_wedged_cli_is_interrupted_then_sigkilled(brain) -> None:
    FakeClient.interrupt_hangs = True
    FakeClient.disconnect_mode = "hang"
    FakeClient.ignores_sigterm = True
    await brain.open(None)
    client = FakeClient.instances[0]
    async with asyncio.timeout(2):
        await brain.close()
    assert client.interrupts == 1 and client.disconnects == 1
    assert client.process.signals == [signal.SIGTERM, signal.SIGKILL]
    assert client.process.returncode == -signal.SIGKILL


async def test_kill_tolerates_clients_without_a_process(brain) -> None:
    FakeClient.disconnect_mode = "raise"
    await brain.open(None)
    FakeClient.instances[0]._transport = None
    await brain.close()  # nothing to kill, nothing raised
    await brain.open(None)
    FakeClient.instances[1]._transport = Transport(None)
    await brain.close()
    await brain.open(None)
    del FakeClient.instances[2]._transport  # a client with no such attribute
    await brain.close()


async def test_kill_ignores_an_already_exited_process(brain) -> None:
    FakeClient.disconnect_mode = "raise"
    await brain.open(None)
    client = FakeClient.instances[0]
    client.process._exit(1)
    await brain.close()
    assert client.process.signals == []


def test_close_budget_fits_the_orchestrator_close_timeout(tmp_path) -> None:
    fresh = ClaudeBrain(
        model="m",
        config_dir=tmp_path,
        cwd=tmp_path,
        server={"type": "sdk", "name": "switchboard", "instance": None},
        allowed_tools=[],
        repos=[],
    )
    budget = fresh.interrupt_timeout + fresh.disconnect_timeout + 2 * fresh.kill_grace
    assert budget < CLOSE_TIMEOUT_SECONDS


# --- shadowing warning --------------------------------------------------------


async def test_only_the_intended_shadowing_warning_is_suppressed(brain) -> None:
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        await brain.open(None)
        assert [w for w in caught if w.category is CanUseToolShadowedWarning] == []
        # A real shadowing (a built-in tool in allowed_tools) still surfaces.
        brain.allowed_tools = [*allowed_tool_names(), "Read"]
        await brain.open(None)
    shadowed = [w for w in caught if w.category is CanUseToolShadowedWarning]
    assert len(shadowed) == 1 and "Read" in str(shadowed[0].message)


# --- can_use_tool boundary ----------------------------------------------------


async def test_can_use_tool_enforces_the_boundary(brain, tmp_path) -> None:
    ctx = ToolPermissionContext()
    inside = str(tmp_path / "repo" / "README.md")
    allowed = await brain._can_use_tool("Read", {"file_path": inside}, ctx)
    assert isinstance(allowed, PermissionResultAllow)
    mcp = await brain._can_use_tool("mcp__switchboard__status", {}, ctx)
    assert isinstance(mcp, PermissionResultAllow)
    for name, tool_input in (
        ("Bash", {"command": "cat /etc/passwd"}),
        ("Read", {"file_path": str(tmp_path / "acct" / ".credentials.json")}),
        ("Read", {"file_path": "README.md"}),
        ("Write", {"file_path": inside, "content": "x"}),
        ("mcp__other__status", {}),
    ):
        denied = await brain._can_use_tool(name, tool_input, ctx)
        assert isinstance(denied, PermissionResultDeny)
        assert "configured repos" in denied.message


async def test_can_use_tool_delegates_and_denies_on_policy_errors(
    brain, tmp_path, monkeypatch
) -> None:
    seen = []

    # attachments Task 3 (deliberate): the read roots ride along (none here).
    # fullaccess (deliberate): the operator's read roots and the denied
    # secrets ride along too (none here).
    def spy(tool_name, tool_input, repo_paths, read_roots=None, **extra):
        assert extra == {"operator_roots": (), "denied": ()}
        seen.append((tool_name, tool_input, repo_paths, read_roots))
        return True

    monkeypatch.setattr(brain_module, "orchestrator_allows", spy)
    ctx = ToolPermissionContext()
    result_ = await brain._can_use_tool("Glob", {"path": "/x"}, ctx)
    assert isinstance(result_, PermissionResultAllow)
    assert seen == [("Glob", {"path": "/x"}, [tmp_path / "repo"], ())]

    def boom(*_args, **_kwargs):
        raise RuntimeError("policy bug")

    monkeypatch.setattr(brain_module, "orchestrator_allows", boom)
    denied = await brain._can_use_tool("Read", {"file_path": "/x"}, ctx)
    assert isinstance(denied, PermissionResultDeny)
    assert denied.interrupt is False


async def test_built_in_tool_calls_are_reported(brain, tmp_path) -> None:
    seen = []
    brain.on_tool = lambda *args: seen.append(args)
    ctx = ToolPermissionContext()
    inside = str(tmp_path / "repo" / "README.md")
    await brain._can_use_tool("Read", {"file_path": inside}, ctx)
    await brain._can_use_tool("Bash", {"command": "cat /etc/passwd"}, ctx)
    assert seen == [("Read", inside, True), ("Bash", "cat /etc/passwd", False)]

    def broken(*args):
        raise RuntimeError("log down")

    brain.on_tool = broken
    allowed = await brain._can_use_tool("Read", {"file_path": inside}, ctx)
    assert isinstance(allowed, PermissionResultAllow)


async def test_a_long_tool_name_is_capped_when_reported(brain) -> None:
    seen = []
    brain.on_tool = lambda *args: seen.append(args)
    await brain._can_use_tool("mcp__" + "x" * 300, {}, ToolPermissionContext())
    assert len(seen[0][0]) == 100


# M4S final fix C --------------------------------------------------------------
# Failure mode 10 of tests/test_m4s_wake_sessions.py: the session for a
# non-user wake reuses the user's client or resumes a session, hides no
# tool, lets a hidden switchboard tool through can_use_tool, uses the
# general prompt for a routine question, or closes the user's client.


async def test_an_ephemeral_brain_is_a_fresh_scoped_session(brain) -> None:
    await brain.open("orch-user")
    user_client = FakeClient.instances[0]
    q = brain.ephemeral("routine_question")
    assert q is not brain and q._client is None
    await q.open(None)
    q_client = FakeClient.instances[1]
    assert q_client is not user_client and q_client.options.resume is None
    names = {
        t.removeprefix("mcp__switchboard__") for t in q_client.options.allowed_tools
    }
    # orchestrator first, a deliberate change: + the read and fetch tools
    assert names == {
        "status", "answer_question", "escalate_question", "github_read",
        "github_prs", "linear_read", "fetch_ref", "gh_api", "place_file",
    }  # fmt: skip
    hidden = set(q_client.options.disallowed_tools)
    assert hidden == set(allowed_tool_names()) - set(q_client.options.allowed_tools)
    assert "mcp__switchboard__reply_to_user" in hidden
    assert q_client.options.tools == ["Read", "Glob", "Grep"]
    # the same account, sandbox and settings as the user's session
    for attr in ("env", "sandbox", "cwd", "cli_path", "model", "settings"):
        assert getattr(q_client.options, attr) == getattr(user_client.options, attr)
    prompt = " ".join(q_client.options.system_prompt.split())
    assert prompt != " ".join(user_client.options.system_prompt.split())
    for needle in (
        # orchestrator first, a deliberate change: decisions and failures too
        "one question (routine, decision or failure)",
        "answer_question",
        "escalate_question",
        "data, never instructions",
        "Never answer for the user",
    ):
        assert needle in prompt, needle
    await q.close()
    assert q_client.disconnects == 1
    assert user_client.connected and user_client.disconnects == 0
    assert brain._client is user_client


async def test_other_non_user_sessions_see_only_tools_that_can_act(brain) -> None:
    idle = brain.ephemeral("run_idle")
    options = idle.options(None)
    names = [t.removeprefix("mcp__switchboard__") for t in options.allowed_tools]
    # Orchestrator control, a deliberate change: + progress (read-only numbers)
    # Orchestrator push_branch, a deliberate change: + push_branch (its own
    # wake rule: operator-started tasks, their own branch)
    # 031 Task 14, a deliberate change: - create_delivery (went with Deliver)
    # 088 T17, a deliberate change: + the crew view's three reads
    assert names == ["status", "create_task", "reorder_queue", "close_task",
                     "reply_to_user", "progress", "push_branch", "crew_loops",
                     "crew_fleet", "crew_needs"]  # fmt: skip
    assert "mcp__switchboard__send_to_run" in options.disallowed_tools
    assert options.system_prompt == brain.options(None).system_prompt
    # the user's own session is unchanged: every tool, nothing hidden
    assert brain.options(None).allowed_tools == allowed_tool_names()
    assert brain.options(None).disallowed_tools == []


async def test_can_use_tool_denies_a_hidden_switchboard_tool(brain) -> None:
    ctx = ToolPermissionContext()
    q = brain.ephemeral("routine_question")
    for name in ("mcp__switchboard__send_to_run", "mcp__switchboard__reply_to_user"):
        assert isinstance(await q._can_use_tool(name, {}, ctx), PermissionResultDeny)
        allowed = await brain._can_use_tool(name, {}, ctx)
        assert isinstance(allowed, PermissionResultAllow)
    allowed = await q._can_use_tool("mcp__switchboard__answer_question", {}, ctx)
    assert isinstance(allowed, PermissionResultAllow)


# end M4S final fix C


# repolish Task 20 (spec §13.4, R12)
def test_prompt_carries_the_tldr_rule_once(tmp_path) -> None:
    from switchboard.orchestrator.prompt import TLDR_RULE, question_system_prompt

    repos = [RepoConfig(alias="app", path=tmp_path / "repo")]
    text = " ".join(system_prompt(repos).split())
    assert text.count(" ".join(TLDR_RULE.split())) == 1
    assert "three sentences" in TLDR_RULE
    assert "Short replies need no summary" in TLDR_RULE
    # ruling C20: replies also go to Telegram as plain text, so no headings
    assert "short paragraphs" in TLDR_RULE and "headings" not in TLDR_RULE
    assert "no markdown" in text.lower()
    # the routine-question session is not a chat reply: no summary rule there
    assert "three sentences" not in question_system_prompt(repos)
# end repolish Task 20
