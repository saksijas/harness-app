"""M4R final fix S-B: a laptop Claude run's processes end with the run, and a
dead CLI's pid is never reported (M4R final security review, findings 3, 5).

Failure modes, written before the code:

Process group (finding 3)
1. The laptop CLI shares the daemon's process group, so the run's end cannot
   signal what it spawned: a child it leaves behind (a backgrounded command)
   outlives the run and can write hook files after the guard read them.
2. The group signal reaches the daemon's own group, a group the CLI does not
   lead (a fake's pid, a child spawned without its own session, a pid that is
   gone), or, on a server, processes of another user (the sudo hop; the
   server's per-run PID namespace ends them there): the kill is laptop-only
   and only for a pgid the CLI leads, never `os.getpgrp()`.
3. A group that ignores SIGTERM lives on (SIGKILL after the grace, as
   codex_rpc's `_shutdown`), or `close()` waits the grace when nothing is
   left.
4. A CLI that exits by itself (the stream ends: a crash, a kill) leaves its
   children: only `close()` ended the group. The group is signalled once.
5. The launcher changes the CLI's command (an argument, its order, the
   resolved CLI: bundled vs PATH), its environment, or reads the operator's
   PYTHON* environment (`-I`); or the session transport loses the
   `can_use_tool` routing (`permission_prompt_tool_name="stdio"`).
6. The laptop default (`for_config`) still builds a plain `ClaudeSDKClient`,
   or a server builds the session-leader one; a test's fake factory is
   replaced.
7. An SDK upgrade stops calling `_build_command` for the spawn, or ignores a
   custom transport: a source check of the locked SDK.

Session pid (finding 5)
8. `session_pid` returns the pid of a CLI that exited and was reaped
   (`returncode` set): the heartbeat probes a pid the OS may have reused and a
   dead session reads as alive. A process without `returncode` (the M4R
   fakes) keeps its pid.
"""

import asyncio
import contextlib
import inspect
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any, ClassVar

import pytest
from claude_agent_sdk import ClaudeAgentOptions, ClaudeSDKClient
from claude_agent_sdk._internal.transport.subprocess_cli import (
    SubprocessCLITransport,
)

from switchboard.runtimes import claude as claude_mod
from switchboard.runtimes.claude import (
    SESSION_LEADER,
    ClaudeRuntime,
    session_leader_client,
)
from tests.test_claude_runtime import Recorder, spec
from tests.test_home_confine import laptop, make_home


def _gone(pid: int, seconds: float = 5.0) -> bool:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        time.sleep(0.02)
    return False


def _kill_quietly(pid: int) -> None:
    with contextlib.suppress(ProcessLookupError):
        os.kill(pid, signal.SIGKILL)


class ProcessClient:
    """A Claude client over a real process: `script` runs under the
    session-leader launcher (or not), and `disconnect` ends only that process,
    as the SDK's transport does (terminate, then wait)."""

    script: ClassVar[str] = "exec sleep 60"
    leader: ClassVar[bool] = True
    instances: ClassVar[list["ProcessClient"]] = []

    def __init__(self, options: Any) -> None:
        self.options = options
        self.inbox: asyncio.Queue = asyncio.Queue()
        self.disconnects = 0
        ProcessClient.instances.append(self)

    async def connect(self) -> None:
        argv = ["/bin/sh", "-c", self.script]
        if self.leader:
            argv = [*SESSION_LEADER, *argv]
        proc = await asyncio.create_subprocess_exec(*argv, cwd=self.options.cwd)
        self._transport = SimpleNamespace(_process=proc)
        await asyncio.sleep(0.3)  # the launcher's setsid and the script's fork

    @property
    def proc(self) -> Any:
        return self._transport._process

    async def disconnect(self) -> None:
        self.disconnects += 1
        if self.proc.returncode is None:
            self.proc.terminate()
        await self.proc.wait()
        await self.inbox.put(None)

    async def query(self, prompt: str) -> None:
        pass

    async def receive_messages(self):
        while (msg := await self.inbox.get()) is not None:
            yield msg


@pytest.fixture
def client(tmp_path):
    ProcessClient.instances.clear()
    ProcessClient.leader = True
    yield ProcessClient
    for c in ProcessClient.instances:
        if c.proc.returncode is None:
            _kill_quietly(c.proc.pid)
    for f in tmp_path.glob("child*.pid"):
        _kill_quietly(int(f.read_text()))


async def _open(tmp_path: Path, *, own_session: bool = True) -> ClaudeRuntime:
    rt = ClaudeRuntime(client_factory=ProcessClient, own_session=own_session)
    rt.group_grace = 0.5
    rt.callbacks = Recorder()
    await rt.start(spec(tmp_path), "go")
    return rt


def _child(tmp_path: Path, name: str = "child.pid") -> int:
    path = tmp_path / name
    deadline = time.monotonic() + 5
    while not path.exists() or not path.read_text().strip():
        assert time.monotonic() < deadline, "the script never wrote its child pid"
        time.sleep(0.02)
    return int(path.read_text())


# 1. close() ends what the CLI left behind


async def test_close_ends_the_child_the_cli_left_behind(tmp_path, client):
    client.script = "sleep 60 & echo $! > child.pid; wait"
    rt = await _open(tmp_path)
    child = _child(tmp_path)
    cli = client.instances[-1].proc.pid
    assert os.getpgid(child) == cli  # the child is in the group the CLI leads
    await rt.close("r_1")
    assert client.instances[-1].disconnects == 1
    assert _gone(child), "the CLI's child outlived the run"


# 3. SIGKILL after the grace


async def test_a_child_ignoring_sigterm_is_killed_after_the_grace(tmp_path, client):
    client.script = "(trap '' TERM; exec sleep 60) & echo $! > child.pid; wait"
    rt = await _open(tmp_path)
    child = _child(tmp_path)
    started = time.monotonic()
    await rt.close("r_1")
    assert _gone(child, 2), "SIGKILL never followed the grace"
    assert time.monotonic() - started >= rt.group_grace


async def test_close_does_not_wait_when_nothing_is_left(tmp_path, client):
    client.script = "exec sleep 60"
    rt = await _open(tmp_path)
    rt.group_grace = 5.0
    started = time.monotonic()
    await rt.close("r_1")
    assert time.monotonic() - started < 3.0


# 4. the CLI exits by itself: its group ends too, once


async def test_a_cli_that_exits_by_itself_takes_its_children_along(
    tmp_path, client, monkeypatch
):
    client.script = "sleep 60 & echo $! > child.pid; sleep 1; exit 0"
    rt = await _open(tmp_path)
    child = _child(tmp_path)
    c = client.instances[-1]
    await c.proc.wait()  # the CLI is gone, its child is not
    assert not _gone(child, 0.1)
    signals: list[tuple[int, int]] = []
    real_killpg = os.killpg

    def recording(pgid: int, sig: int) -> None:
        signals.append((pgid, sig))
        real_killpg(pgid, sig)

    monkeypatch.setattr(claude_mod.os, "killpg", recording)
    pump = rt._sessions["r_1"].pump
    await c.inbox.put(None)  # the stream ends
    await asyncio.wait_for(pump, 10)
    assert _gone(child), "the child outlived its CLI"
    assert not rt.has_session("r_1")
    await rt.close("r_1")  # nothing left: never signalled again
    assert [s for _, s in signals if s != 0] == [signal.SIGTERM]


# 2. never a group the CLI does not lead; never on a server


async def test_no_group_is_signalled_that_the_cli_does_not_lead(
    tmp_path, client, monkeypatch
):
    signals: list[tuple[int, int]] = []
    monkeypatch.setattr(
        claude_mod.os, "killpg", lambda pgid, sig: signals.append((pgid, sig))
    )
    # A child spawned without its own session: it is in our group.
    client.leader = False
    client.script = "exec sleep 60"
    rt = await _open(tmp_path)
    assert os.getpgid(client.instances[-1].proc.pid) == os.getpgrp()
    await rt.close("r_1")
    # The daemon's own pid, a pid that is gone, a non-pid.
    for pid in (os.getpid(), 999_999_999, None):
        assert claude_mod.leader_pgid(pid) is None
    assert claude_mod.leader_pgid(os.getpgrp()) is None
    assert signals == []


async def test_a_server_runtime_never_signals_a_group(tmp_path, client, monkeypatch):
    signals: list[tuple[int, int]] = []
    monkeypatch.setattr(
        claude_mod.os, "killpg", lambda pgid, sig: signals.append((pgid, sig))
    )
    client.script = "sleep 60 & echo $! > child.pid; wait"
    rt = await _open(tmp_path, own_session=False)
    child = _child(tmp_path)
    await rt.close("r_1")
    assert signals == []
    assert not _gone(child, 0.2)  # left to the server's PID namespace


# 5. the launcher and the session transport


def test_the_launcher_makes_a_session_leader_and_keeps_argv_and_env(tmp_path):
    probe = (
        "import json, os, sys; print(json.dumps([os.getpid(), os.getpgid(0),"
        " os.getsid(0), sys.argv[1:], os.environ.get('SB_PROBE')]))"
    )
    env = {**os.environ, "SB_PROBE": "kept", "PYTHONSTARTUP": "/nonexistent"}
    out = subprocess.run(
        [*SESSION_LEADER, sys.executable, "-c", probe, "a b", "", "--flag"],
        capture_output=True,
        text=True,
        env=env,
        timeout=30,
        check=True,
    )
    pid, pgid, sid, argv, seen = json.loads(out.stdout)
    assert pid == pgid == sid != os.getpgrp()
    assert argv == ["a b", "", "--flag"]
    assert seen == "kept"
    assert SESSION_LEADER[0] == sys.executable and "-I" in SESSION_LEADER


def test_the_session_transport_only_prefixes_the_launcher(tmp_path):
    options = ClaudeAgentOptions(
        cwd=tmp_path, cli_path="/opt/claude", model="m", resume="s-1"
    )
    plain = SubprocessCLITransport(prompt="", options=options)._build_command()
    ours = claude_mod._SessionLeaderTransport(prompt="", options=options)
    assert ours._build_command() == [*SESSION_LEADER, *plain]
    assert plain[0] == "/opt/claude"


def test_session_leader_client_keeps_can_use_tool_routing(tmp_path):
    async def allow(*_a: Any) -> Any:
        return None

    options = ClaudeAgentOptions(cwd=tmp_path, can_use_tool=allow)
    c = session_leader_client(options=options)
    assert isinstance(c, ClaudeSDKClient)
    assert c.options is options
    transport = c._custom_transport
    assert isinstance(transport, claude_mod._SessionLeaderTransport)
    assert transport._options.permission_prompt_tool_name == "stdio"
    assert transport._options.can_use_tool is allow
    assert transport._cwd == str(tmp_path)


# 6. who gets it


def test_the_laptop_runtime_leads_a_session_and_a_server_does_not(tmp_path):
    home = make_home(tmp_path)
    rt = ClaudeRuntime.for_config(laptop(tmp_path, home), home=home)
    assert rt.own_session and rt.client_factory is session_leader_client
    fake = ClaudeRuntime.for_config(
        laptop(tmp_path, home), client_factory=ProcessClient, home=home
    )
    assert fake.own_session and fake.client_factory is ProcessClient
    server = ClaudeRuntime.for_config(
        laptop(tmp_path, home, worker_user="sbworker", worker_cli=tmp_path / "w"),
        home=home,
    )
    assert not server.own_session and server.client_factory is ClaudeSDKClient


# 7. the SDK paths this relies on


def test_the_locked_sdk_spawns_the_built_command_and_honours_a_transport():
    connect = inspect.getsource(SubprocessCLITransport.connect)
    assert "cmd = self._build_command()" in connect
    assert "self._process = await anyio.open_process(\n                cmd," in connect
    inner = inspect.getsource(ClaudeSDKClient._connect_inner)
    assert "self._transport = self._custom_transport" in inner
    assert "options = _configure_can_use_tool(self.options)" in inner


# 8. a reaped CLI has no pid


async def test_session_pid_is_none_once_the_cli_exited(tmp_path, client):
    rt = await _open(tmp_path)
    c = client.instances[-1]
    real = c._transport
    assert rt.session_pid("r_1") == c.proc.pid
    c.proc.kill()
    await c.proc.wait()
    assert c.proc.returncode is not None
    assert rt.session_pid("r_1") is None
    for process, expected in (
        (SimpleNamespace(pid=4321), 4321),  # no returncode: the M4R fakes
        (SimpleNamespace(pid=4321, returncode=None), 4321),
        (SimpleNamespace(pid=4321, returncode=0), None),
        (SimpleNamespace(pid=4321, returncode=-9), None),
    ):
        c._transport = SimpleNamespace(_process=process)
        assert rt.session_pid("r_1") == expected, process
    c._transport = real
    await rt.close("r_1")
