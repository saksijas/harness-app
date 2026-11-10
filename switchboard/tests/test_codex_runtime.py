# switchboard/tests/test_codex_runtime.py
import asyncio
import json
from pathlib import Path
from typing import Any

import pytest

from switchboard.core.runs import RunClosed
from switchboard.runtimes.base import RunSpec
from switchboard.runtimes.codex import CodexRuntime, error_kind, unwrap_shell
from switchboard.runtimes.codex_rpc import CodexRpcError
from tests.fakes.fake_codex import FakeCodex


class Callbacks:
    def __init__(self) -> None:
        self.events: list[tuple[Any, ...]] = []
        self.answers: list[dict[str, Any]] = []  # replies to question(), in order
        self.raise_closed = False
        self.hang = False

    async def activity(self, run_id): ...
    async def session_started(self, run_id, sid):
        self.events.append(("session", sid))

    async def message(self, run_id, text):
        self.events.append(("message", text))

    async def tool_use(self, run_id, tool, tool_input, tool_id=None):
        self.events.append(("tool", tool, tool_input))

    async def turn_finished(self, run_id, summary):
        self.events.append(("finished", summary))

    async def failed(self, run_id, kind, detail):
        self.events.append(("failed", kind, detail))

    async def question(self, run_id, kind, body):
        self.events.append(("question", kind, body))
        if self.raise_closed:
            raise RunClosed(run_id)
        if self.hang:
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                self.events.append(("withdrawn", kind, body))
                raise
        return self.answers.pop(0)

    def kinds(self, name: str) -> list[tuple[Any, ...]]:
        return [e for e in self.events if e[0] == name]


def make(tmp_path: Path, script: dict[str, Any], *, session_id: str | None = None):
    fake = FakeCodex(tmp_path, script)
    wt = tmp_path / "wt"
    wt.mkdir(exist_ok=True)
    runtime = CodexRuntime(
        fake.command, lambda config_dir: {**fake.env, "CODEX_HOME": str(config_dir)}
    )
    # the fake is `python <script>`: cli is the whole prefix; the runtime's extra
    # app-server arguments are ignored by the fake
    cb = Callbacks()
    runtime.callbacks = cb
    spec = RunSpec(
        "r1",
        wt,
        tmp_path / "acct",
        "gpt-x",
        session_id,
        ("uv run pytest", "git status"),
        git_dir=tmp_path / "repo" / ".git",
        runtime="codex",
        instructions="Be terse.",
    )
    return fake, runtime, cb, spec


async def settle(cb: Callbacks, name: str, count: int = 1) -> None:
    for _ in range(200):
        if len(cb.kinds(name)) >= count:
            return
        await asyncio.sleep(0.02)
    raise AssertionError(f"no {name!r} event: {cb.events}")


def item(kind: str, **fields: Any) -> dict[str, Any]:
    return {"id": f"i_{kind}", "type": kind, **fields}


async def test_start_normalizes_the_turn_and_sets_sandbox_params(tmp_path) -> None:
    script = {
        "turns": [
            [
                {
                    "notify": "item/started",
                    "params": {
                        "item": item(
                            "commandExecution",
                            command="uv run pytest -q",
                            cwd="/w",
                            status="inProgress",
                        )
                    },
                },
                {
                    "notify": "item/started",
                    "params": {
                        "item": item(
                            "fileChange",
                            changes=[
                                {"path": "a.py", "kind": {"type": "add"}, "diff": ""}
                            ],
                        )
                    },
                },
                {
                    "notify": "item/completed",
                    "params": {"item": item("agentMessage", text="Done: added a.py")},
                },
                {"complete": {"status": "completed"}},
            ]
        ]
    }
    fake, rt, cb, spec = make(tmp_path, script)
    await rt.start(spec, "do it")
    await settle(cb, "finished")
    await rt.close("r1")
    assert cb.events == [
        ("session", "thr_fake_1"),
        ("tool", "Bash", {"command": "uv run pytest -q"}),
        ("tool", "Edit", {"file_path": "a.py"}),
        ("message", "Done: added a.py"),
        ("finished", "Done: added a.py"),
    ]
    [thread] = fake.received("thread/start")
    assert thread["approvalPolicy"] == "on-request"
    assert thread["sandbox"] == "workspace-write"
    assert thread["cwd"] == str(spec.cwd) and thread["model"] == "gpt-x"
    assert thread["developerInstructions"] == "Be terse."
    [turn] = fake.received("turn/start")
    assert turn["input"][0]["text"] == "do it" and turn["threadId"] == "thr_fake_1"
    assert turn["sandboxPolicy"] == {
        "type": "workspaceWrite",
        "writableRoots": [str(spec.cwd), str(spec.git_dir)],
        "networkAccess": False,
        # /tmp and $TMPDIR are shared across runs and users: never writable
        "excludeSlashTmp": True,
        "excludeTmpdirEnvVar": True,
    }
    assert fake.records()[1]["codex_home"] == str(tmp_path / "acct")


# Live finding (codex-cli 0.159.3): workspaceWrite leaves /tmp and $TMPDIR
# writable by default, a cross-run channel on the server. Failure modes: the
# excludes are not sent; TMPDIR is not set or points outside the worktree (or
# at the shared /tmp); the private tmp dir is missing, so sandboxed tools that
# need a temp dir break; `.switchboard/` shows up as an untracked change; the
# exclude line is appended twice on resume; a worker-planted symlink
# (`.switchboard` in the worktree, `info/exclude` in .git) makes the daemon
# create or append outside the worktree / the exclude file.
async def test_each_run_gets_a_private_tmpdir_inside_its_worktree(tmp_path) -> None:
    fake, rt, cb, spec = make(tmp_path, {})
    info = tmp_path / "repo" / ".git" / "info"
    info.mkdir(parents=True)
    (info / "exclude").write_text("# git ls-files --others --exclude-from=...\n")
    await rt.start(spec, "go")
    await settle(cb, "finished")
    await rt.close("r1")
    private = spec.cwd / ".switchboard" / "tmp"
    assert private.is_dir()
    [env] = [r for r in fake.records() if "env_keys" in r]
    assert env["tmpdir"] == str(private)
    assert "TMP" not in env["env_keys"] and "TEMP" not in env["env_keys"]
    [turn] = fake.received("turn/start")
    assert turn["sandboxPolicy"]["writableRoots"][0] == str(spec.cwd)
    # a resume (new process) reuses the dir and does not repeat the exclude
    await rt.resume(spec, "again")
    await settle(cb, "finished", 2)
    await rt.close("r1")
    lines = (info / "exclude").read_text().splitlines()
    assert lines.count("/.switchboard/") == 1


async def test_private_tmpdir_refuses_planted_symlinks(tmp_path) -> None:
    _, rt, _cb, spec = make(tmp_path, {})
    outside = tmp_path / "outside"
    outside.mkdir()
    (spec.cwd / ".switchboard").symlink_to(outside)
    with pytest.raises(OSError, match=r"\.switchboard"):
        await rt.start(spec, "go")
    assert list(outside.iterdir()) == []
    assert rt.has_session("r1") is False

    (tmp_path / "b").mkdir()
    _, rt2, _cb2, spec2 = make(tmp_path / "b", {})
    info = tmp_path / "b" / "repo" / ".git" / "info"
    info.mkdir(parents=True)
    victim = tmp_path / "b" / "victim"
    victim.write_text("precious\n")
    (info / "exclude").symlink_to(victim)
    with pytest.raises(OSError, match="exclude"):
        await rt2.start(spec2, "go")
    assert victim.read_text() == "precious\n"


async def test_resume_uses_the_persisted_thread_id(tmp_path) -> None:
    fake, rt, cb, spec = make(tmp_path, {}, session_id="thr_before_restart")
    await rt.resume(spec, "continue")
    await settle(cb, "finished")
    await rt.close("r1")
    assert fake.received("thread/start") == []
    assert fake.received("thread/resume")[0]["threadId"] == "thr_before_restart"
    assert cb.kinds("session") == [("session", "thr_before_restart")]
    assert fake.received("turn/start")[0]["threadId"] == "thr_before_restart"


async def test_resume_without_a_thread_starts_one_and_missing_thread_raises(
    tmp_path,
) -> None:
    fake, rt, _cb, spec = make(tmp_path, {})
    await rt.resume(spec, "x")
    assert fake.received("thread/start") and not fake.received("thread/resume")
    await rt.close("r1")
    (tmp_path / "b").mkdir()
    _, rt2, _, spec2 = make(
        tmp_path / "b", {"resume_error": "no rollout"}, session_id="gone"
    )
    with pytest.raises(CodexRpcError, match="no rollout"):
        await rt2.resume(spec2, "x")
    assert rt2.has_session("r1") is False


# Final review C1: in Codex a command approval IS a sandbox escape (the
# command would run outside the workspace-write sandbox, network on). It is
# never auto-accepted, not even for a command in `auto_allow_commands` run in
# the worktree; the operator is asked and the title says so. M3: a `writeStdin`
# approval (input to a running terminal) is asked too.
@pytest.mark.parametrize(
    ("command", "cwd", "kind"),
    [
        ("uv run pytest -q", "$WT", None),  # listed in auto_allow_commands
        ('bash -lc "uv run pytest -q"', "$WT", None),
        ('/bin/bash -lc "uv run pytest -q"', "$WT", None),
        ('/usr/bin/zsh -c "git status"', "$WT", None),
        ("git status", "$WT", "command"),
        ("git status", "$WT", "writeStdin"),
        ('./bash -lc "uv run pytest -q"', "$WT", None),
        ("rm -rf /", "$WT", None),
        ("git status", "/etc", None),  # cwd outside the worktree
        ("git status", "$WT/.git", None),  # cwd inside .git
    ],
)
async def test_command_approvals_are_never_auto_accepted(
    tmp_path, command: str, cwd: str, kind: str | None
) -> None:
    fake, rt, cb, spec = make(tmp_path, {})
    assert "git status" in spec.auto_allow_commands
    cwd = cwd.replace("$WT", str(tmp_path / "wt"))
    params = {
        "itemId": "c1",
        "command": command,
        "cwd": cwd,
        "threadId": "$thread",
        "turnId": "$turn",
        "startedAtMs": 1,
    }
    if kind is not None:
        params["kind"] = kind
    fake.script_path.write_text(
        json.dumps(
            {
                "turns": [
                    [
                        {
                            "request": "item/commandExecution/requestApproval",
                            "name": "ap",
                            "params": params,
                        },
                        {"complete": {"status": "completed"}},
                    ]
                ]
            }
        )
    )
    cb.answers = [{"allow": True}]
    await rt.start(spec, "go")
    await settle(cb, "finished")
    await rt.close("r1")
    [(_, qkind, body)] = cb.kinds("question")
    assert qkind == "permission" and body["tool"] == "Bash"
    assert body["input"]["command"] == command
    assert "OUTSIDE the Codex sandbox" in body["title"]
    assert "network" in body["title"]
    if kind == "writeStdin":
        assert body["input"]["kind"] == "writeStdin"
        assert "running terminal" in body["title"]
    reply = next(r for r in fake.records() if r.get("reply") == "ap")
    assert reply["message"]["result"]["decision"] == "accept"  # the operator's call


async def test_codex_never_consults_auto_allow_commands_for_commands(
    tmp_path, monkeypatch
) -> None:
    """No code path in the Codex runtime may ask the Bash auto-allow policy."""
    from switchboard.runtimes import codex as codex_module

    def boom(tool_name, *args, **kwargs):
        if tool_name == "Bash":
            raise AssertionError("Codex consulted auto_allow_commands")
        return False

    monkeypatch.setattr(codex_module, "is_auto_allowed", boom)
    script = {
        "turns": [
            [
                {
                    "request": "item/commandExecution/requestApproval",
                    "name": "ap",
                    "params": {"itemId": "c1", "command": "git status"},
                },
                {"complete": {"status": "completed"}},
            ]
        ]
    }
    fake, rt, cb, spec = make(tmp_path, script)
    cb.answers = [{"allow": False}]
    await rt.start(spec, "go")
    await settle(cb, "finished")
    await rt.close("r1")
    reply = next(r for r in fake.records() if r.get("reply") == "ap")
    assert reply["message"]["result"]["decision"] == "decline"


async def test_operator_deny_message_reaches_the_run_as_a_note(tmp_path) -> None:
    """M4: Codex's approval response has no message field (schema 0.159.3), so the
    operator's reason is posted as a run message instead of being dropped."""
    script = {
        "turns": [
            [
                {
                    "request": "item/commandExecution/requestApproval",
                    "name": "ap",
                    "params": {"itemId": "c1", "command": "curl https://x.invalid"},
                },
                {
                    "request": "item/fileChange/requestApproval",
                    "name": "fc",
                    "params": {"itemId": "unknown"},
                },
                {"complete": {"status": "completed"}},
            ]
        ]
    }
    fake, rt, cb, spec = make(tmp_path, script)
    cb.answers = [
        {"allow": False, "message": "use the vendored copy"},
        {"allow": False},
    ]
    await rt.start(spec, "go")
    await settle(cb, "finished")
    await rt.close("r1")
    replies = {r["reply"]: r["message"] for r in fake.records() if "reply" in r}
    assert replies["ap"]["result"] == {"decision": "decline"}
    assert replies["fc"]["result"] == {"decision": "decline"}
    notes = [e[1] for e in cb.kinds("message")]
    assert notes == ["[switchboard] operator declined: use the vendored copy"]


async def test_denied_and_stopped_approvals(tmp_path) -> None:
    approval = {
        "request": "item/commandExecution/requestApproval",
        "name": "ap",
        "params": {"itemId": "c1", "command": "rm -rf /", "cwd": "$CWD"},
    }
    for setup, decision in (
        (lambda cb: cb.answers.append({"allow": False}), "decline"),
        (lambda cb: setattr(cb, "raise_closed", True), "cancel"),
    ):
        sub = tmp_path / decision
        sub.mkdir()
        fake, rt, cb, spec = make(sub, {})
        approval["params"]["cwd"] = str(spec.cwd)
        fake.script_path.write_text(
            json.dumps({"turns": [[approval, {"complete": {"status": "completed"}}]]})
        )
        setup(cb)
        await rt.start(spec, "go")
        await settle(cb, "finished")
        await rt.close("r1")
        assert cb.kinds("question")
        reply = next(r for r in fake.records() if r.get("reply") == "ap")
        assert reply["message"]["result"]["decision"] == decision


async def test_network_approvals_are_always_declined_never_asked(tmp_path) -> None:
    script = {
        "turns": [
            [
                {
                    "request": "item/commandExecution/requestApproval",
                    "name": "ap",
                    "params": {
                        "itemId": "c1",
                        "command": "git status",
                        "cwd": str(tmp_path / "wt"),
                        "networkApprovalContext": {"host": "evil.example"},
                    },
                },
                {"complete": {"status": "completed"}},
            ]
        ]
    }
    fake, rt, cb, spec = make(tmp_path, script)
    cb.answers = [{"allow": True}]  # even a willing operator is never asked
    await rt.start(spec, "go")
    await settle(cb, "finished")
    await rt.close("r1")
    assert cb.kinds("question") == []
    reply = next(r for r in fake.records() if r.get("reply") == "ap")
    assert reply["message"]["result"]["decision"] == "decline"
    assert any("network" in e[1].lower() for e in cb.kinds("message"))


def file_turn(changes: list[dict[str, Any]], **approval: Any) -> dict[str, Any]:
    return {
        "turns": [
            [
                {
                    "notify": "item/started",
                    "params": {"item": item("fileChange", changes=changes)},
                },
                {
                    "request": "item/fileChange/requestApproval",
                    "name": "fc",
                    "params": {
                        "itemId": "i_fileChange",
                        "threadId": "$thread",
                        "turnId": "$turn",
                        "startedAtMs": 1,
                        **approval,
                    },
                },
                {"complete": {"status": "completed"}},
            ]
        ]
    }


def change(path: str) -> dict[str, Any]:
    return {"path": path, "kind": {"type": "update"}, "diff": ""}


def moved(path: str, to: str) -> dict[str, Any]:
    return {"path": path, "kind": {"type": "update", "move_path": to}, "diff": ""}


@pytest.mark.parametrize(
    ("changes", "approval", "auto"),
    [
        ([change("src/a.py")], {}, True),
        ([change("src/a.py"), change("../outside.py")], {}, False),
        ([change(".git/config")], {}, False),
        ([change(".claude/settings.json")], {}, False),
        ([change("/etc/hosts")], {}, False),
        ([change("src/a.py")], {"grantRoot": "/srv"}, False),
        ([], {}, False),  # nothing to contain: fail closed
        ([moved("src/a.py", "src/b.py")], {}, True),
        ([moved("src/a.py", "../x")], {}, False),
        ([moved("src/a.py", ".git/hooks/pre-commit")], {}, False),
        ([moved("src/a.py", ".claude/settings.json")], {}, False),
        ([moved("src/a.py", ".CLAUDE/x")], {}, False),
        ([moved("src/a.py", "/etc/x")], {}, False),
        ([{"path": "a.py", "kind": "update", "diff": ""}], {}, False),
        ([{"path": "a.py", "kind": {"type": "update", "move_path": 5}}], {}, False),
    ],
)
async def test_file_change_approvals_check_the_remembered_paths(
    tmp_path, changes, approval, auto: bool
) -> None:
    fake, rt, cb, spec = make(tmp_path, file_turn(changes, **approval))
    cb.answers = [{"allow": True}]
    await rt.start(spec, "go")
    await settle(cb, "finished")
    await rt.close("r1")
    assert (cb.kinds("question") == []) is auto
    reply = next(r for r in fake.records() if r.get("reply") == "fc")
    assert reply["message"]["result"]["decision"] == "accept"


async def test_file_change_approval_for_an_unknown_item_is_asked(tmp_path) -> None:
    script = {
        "turns": [
            [
                {
                    "request": "item/fileChange/requestApproval",
                    "name": "fc",
                    "params": {
                        "itemId": "never-started",
                        "threadId": "$thread",
                        "turnId": "$turn",
                        "startedAtMs": 1,
                    },
                },
                {"complete": {"status": "completed"}},
            ]
        ]
    }
    _, rt, cb, spec = make(tmp_path, script)
    cb.answers = [{"allow": False}]
    await rt.start(spec, "go")
    await settle(cb, "finished")
    await rt.close("r1")
    assert cb.kinds("question")[0][1] == "permission"


async def test_user_input_becomes_a_decision_and_secrets_are_not_asked(
    tmp_path,
) -> None:
    script = {
        "turns": [
            [
                {
                    "request": "item/tool/requestUserInput",
                    "name": "ui",
                    "params": {
                        "itemId": "u1",
                        "threadId": "$thread",
                        "turnId": "$turn",
                        "isBlocking": True,
                        "questions": [
                            {
                                "id": "q1",
                                "header": "Format",
                                "question": "Which format?",
                                "options": [
                                    {"label": "md", "description": "Markdown"},
                                    {"label": "rst", "description": "reST"},
                                ],
                            },
                            {
                                "id": "q2",
                                "header": "Key",
                                "question": "API key?",
                                "isSecret": True,
                            },
                        ],
                    },
                },
                {"complete": {"status": "completed"}},
            ]
        ]
    }
    fake, rt, cb, spec = make(tmp_path, script)
    cb.answers = [{"answers": {"Which format?": "rst"}}]
    await rt.start(spec, "go")
    await settle(cb, "finished")
    await rt.close("r1")
    [(_, kind, body)] = cb.kinds("question")
    assert kind == "decision"
    assert [q["question"] for q in body["questions"]] == ["Which format?"]
    reply = next(r for r in fake.records() if r.get("reply") == "ui")
    assert reply["message"]["result"]["answers"] == {
        "q1": {"answers": ["rst"]},
        "q2": {"answers": []},
    }


async def test_other_server_requests_never_leave_the_agent_waiting(tmp_path) -> None:
    script = {
        "turns": [
            [
                {
                    "request": "item/permissions/requestApproval",
                    "name": "perm",
                    "params": {
                        "itemId": "p",
                        "threadId": "$thread",
                        "turnId": "$turn",
                        "cwd": "/w",
                        "permissions": {},
                        "startedAtMs": 1,
                    },
                },
                {"request": "item/tool/call", "name": "dyn", "params": {"tool": "x"}},
                {
                    "request": "mcpServer/elicitation/request",
                    "name": "mcp",
                    "params": {"serverName": "s", "threadId": "$thread"},
                },
                {"request": "applyPatchApproval", "name": "legacy", "params": {}},
                {"complete": {"status": "completed"}},
            ]
        ]
    }
    fake, rt, cb, spec = make(tmp_path, script)
    await rt.start(spec, "go")
    await settle(cb, "finished")
    await rt.close("r1")
    replies = {r["reply"]: r["message"] for r in fake.records() if "reply" in r}
    assert replies["perm"]["result"]["permissions"] == {}
    assert replies["dyn"]["error"]["code"] == -32601
    assert replies["mcp"]["result"] == {"action": "decline"}
    assert replies["legacy"]["error"]["code"] == -32601
    assert cb.kinds("question") == []


@pytest.mark.parametrize(
    ("error", "kind"),
    [
        ({"message": "limit", "codexErrorInfo": "usageLimitExceeded"}, "rate_limit"),
        ({"message": "x", "codexErrorInfo": "rateLimitExceeded"}, "rate_limit"),
        (
            {
                "message": "x",
                "codexErrorInfo": {"httpConnectionFailed": {"httpStatusCode": 429}},
            },
            "rate_limit",
        ),
        ({"message": "x", "codexErrorInfo": "unauthorized"}, "auth"),
        (
            {
                "message": "x",
                "codexErrorInfo": {"httpConnectionFailed": {"httpStatusCode": 401}},
            },
            "auth",
        ),
        ({"message": "x", "codexErrorInfo": "other"}, "crash"),
        ({"message": "x"}, "crash"),
        (None, "crash"),
    ],
)
def test_error_kind(error, kind: str) -> None:
    assert error_kind(error) == kind


async def test_failed_turn_reports_kind_and_detail(tmp_path) -> None:
    err = {
        "message": "You hit your usage limit",
        "codexErrorInfo": "usageLimitExceeded",
    }
    script = {"turns": [[{"complete": {"status": "failed", "error": err}}]]}
    _, rt, cb, spec = make(tmp_path, script)
    await rt.start(spec, "go")
    await settle(cb, "failed")
    assert cb.kinds("failed") == [("failed", "rate_limit", "You hit your usage limit")]
    assert cb.kinds("finished") == []


@pytest.mark.parametrize("step", [{"exit": 7}, {"raw": "garbage"}])
async def test_child_death_or_garbage_fails_the_run_instead_of_hanging(
    tmp_path, step
) -> None:
    _, rt, cb, spec = make(tmp_path, {"turns": [[step]]})
    await rt.start(spec, "go")
    await settle(cb, "failed")
    assert cb.kinds("failed")[0][1] == "crash"
    assert rt.has_session("r1") is False
    await rt.close("r1")


async def test_stopping_while_an_approval_is_pending_does_not_hang(tmp_path) -> None:
    script = {
        "turns": [
            [
                {
                    "request": "item/commandExecution/requestApproval",
                    "name": "ap",
                    "params": {"itemId": "c", "command": "rm -rf /", "cwd": "$CWD"},
                },
            ]
        ]
    }
    _, rt, cb, spec = make(tmp_path, script)
    cb.hang = True  # the operator never answers
    await rt.start(spec, "go")
    await settle(cb, "question")
    await asyncio.wait_for(rt.close("r1"), timeout=10)
    assert rt.has_session("r1") is False


async def test_queued_follow_up_runs_as_the_next_turn_without_going_idle(
    tmp_path,
) -> None:
    script = {
        "turns": [
            [
                {"sleep": 0.3},
                {
                    "notify": "item/completed",
                    "params": {"item": item("agentMessage", text="first")},
                },
            ],
            [
                {
                    "notify": "item/completed",
                    "params": {"item": item("agentMessage", text="second")},
                }
            ],
        ]
    }
    fake, rt, cb, spec = make(tmp_path, script)
    await rt.start(spec, "one")
    await rt.send("r1", "two", "queue")
    await settle(cb, "finished")
    await rt.close("r1")
    assert [t["input"][0]["text"] for t in fake.received("turn/start")] == [
        "one",
        "two",
    ]
    assert cb.kinds("finished") == [("finished", "second")]  # exactly one


async def test_interrupt_mode_interrupts_then_starts_the_new_text(tmp_path) -> None:
    script = {
        "turns": [
            [{"wait_interrupt": True}, {"complete": {"status": "interrupted"}}],
            [],
        ]
    }
    fake, rt, cb, spec = make(tmp_path, script)
    await rt.start(spec, "one")
    await rt.send("r1", "change of plan", "interrupt")
    await settle(cb, "finished")
    await rt.close("r1")
    assert fake.received("turn/interrupt")[0]["turnId"] == "turn_1"
    assert [t["input"][0]["text"] for t in fake.received("turn/start")] == [
        "one",
        "change of plan",
    ]
    assert len(cb.kinds("finished")) == 1


async def test_plain_interrupt_ends_the_turn_and_keeps_the_session(tmp_path) -> None:
    script = {
        "turns": [[{"wait_interrupt": True}, {"complete": {"status": "interrupted"}}]]
    }
    _, rt, cb, spec = make(tmp_path, script)
    await rt.start(spec, "one")
    await asyncio.sleep(0.1)  # the fake is now parked in wait_interrupt
    await rt.interrupt("r1")
    await settle(cb, "finished")
    assert cb.kinds("finished") == [("finished", "Interrupted.")]
    assert rt.has_session("r1") is True
    await rt.close("r1")
    await rt.close("r1")  # idempotent


def test_unwrap_shell_only_unwraps_the_exact_wrapper_shape() -> None:
    assert unwrap_shell('bash -lc "uv run pytest"') == "uv run pytest"
    assert unwrap_shell("/bin/zsh -c 'git status'") == "git status"
    assert unwrap_shell("uv run pytest") == "uv run pytest"
    for shell in (
        "./bash",
        "/tmp/zsh",
        "bin/bash",
        "/opt/bin/sh",
        "/usr/local/bin/bash",
    ):
        cmd = f'{shell} -lc "uv run pytest"'
        assert unwrap_shell(cmd) == cmd
    assert unwrap_shell("bash -lc a b") == "bash -lc a b"
    assert unwrap_shell("python -c 'print(1)'") == "python -c 'print(1)'"
    assert unwrap_shell('bash -lc "unterminated') == 'bash -lc "unterminated'


class SlowActivity(Callbacks):
    async def activity(self, run_id):
        await asyncio.sleep(0.2)


async def test_file_change_approval_racing_its_item_started_still_finds_it(
    tmp_path,
) -> None:
    _, rt, _, spec = make(tmp_path, file_turn([change("../outside.py")]))
    cb = SlowActivity()
    cb.answers = [{"allow": True}]
    rt.callbacks = cb
    await rt.start(spec, "go")
    await settle(cb, "finished")
    await rt.close("r1")
    # the escaping path was known despite the slow activity callback: asked
    assert cb.kinds("question")[0][2]["input"]["files"] == ["../outside.py"]


async def test_interrupt_errors_are_ignored_and_text_is_queued_once(tmp_path) -> None:
    script = {
        "interrupt_error": "no active turn",
        "turns": [
            [
                {"sleep": 0.3},
                {
                    "notify": "item/completed",
                    "params": {"item": item("agentMessage", text="a")},
                },
            ],
            [
                {
                    "notify": "item/completed",
                    "params": {"item": item("agentMessage", text="b")},
                }
            ],
        ],
    }
    fake, rt, cb, spec = make(tmp_path, script)
    await rt.start(spec, "one")
    await rt.send("r1", "two", "interrupt")  # must not raise
    await rt.interrupt("r1")  # nor this
    await settle(cb, "finished")
    await rt.close("r1")
    texts = [t["input"][0]["text"] for t in fake.received("turn/start")]
    assert texts == ["one", "two"]
    assert cb.kinds("finished") == [("finished", "b")]


async def test_interrupt_before_the_turn_id_is_known_is_sent_once_it_arrives(
    tmp_path,
) -> None:
    script = {
        "turn_start_delay": 0.4,
        "turns": [[{"wait_interrupt": True}, {"complete": {"status": "interrupted"}}]],
    }
    fake, rt, cb, spec = make(tmp_path, script)
    starting = asyncio.create_task(rt.start(spec, "one"))
    # turn/start is in flight (the fake answers it 0.4 s later): turn_id
    # unknown. 035: wait until the fake has it, not a fixed 0.2 s, which a
    # loaded machine overran before the session existed (KeyError).
    for _ in range(1000):
        if fake.received("turn/start"):
            break
        await asyncio.sleep(0.01)
    assert fake.received("turn/start") and not starting.done()
    await rt.interrupt("r1")
    await starting
    await settle(cb, "finished")
    await rt.close("r1")
    assert [i["turnId"] for i in fake.received("turn/interrupt")] == ["turn_1"]
    assert cb.kinds("finished") == [("finished", "Interrupted.")]


async def test_resume_does_not_send_service_name(tmp_path) -> None:
    fake, rt, cb, spec = make(tmp_path, {}, session_id="thr_x")
    await rt.resume(spec, "go")
    await settle(cb, "finished")
    await rt.close("r1")
    assert "serviceName" not in fake.received("thread/resume")[0]


async def test_plain_interrupt_keeps_queued_follow_ups_like_claude(tmp_path) -> None:
    # ClaudeRuntime.interrupt() only interrupts the current turn; text already
    # queued with query() is still processed afterwards. Codex does the same.
    script = {
        "turns": [
            [{"wait_interrupt": True}, {"complete": {"status": "interrupted"}}],
            [
                {
                    "notify": "item/completed",
                    "params": {"item": item("agentMessage", text="b")},
                }
            ],
        ]
    }
    fake, rt, cb, spec = make(tmp_path, script)
    await rt.start(spec, "one")
    await rt.send("r1", "two", "queue")
    await asyncio.sleep(0.1)
    await rt.interrupt("r1")
    await settle(cb, "finished")
    await rt.close("r1")
    texts = [t["input"][0]["text"] for t in fake.received("turn/start")]
    assert texts == ["one", "two"]
    assert cb.kinds("finished") == [("finished", "b")]


async def test_resolved_server_request_withdraws_its_question_without_a_reply(
    tmp_path,
) -> None:
    """I1: Codex sends serverRequest/resolved when a pending approval stops
    mattering (here: the turn was interrupted). The waiting question is
    withdrawn (its task cancelled) and no late reply goes to the resolved id."""
    script = {
        "turns": [
            [
                {
                    "request": "item/commandExecution/requestApproval",
                    "name": "old",
                    "wait": False,
                    "params": {"itemId": "c1", "command": "make deploy"},
                },
                {"wait_interrupt": True},
                {
                    "notify": "serverRequest/resolved",
                    "params": {"threadId": "$thread", "requestId": "$request"},
                },
                {"complete": {"status": "interrupted"}},
            ]
        ]
    }
    fake, rt, cb, spec = make(tmp_path, script)
    cb.hang = True
    await rt.start(spec, "go")
    await settle(cb, "question")
    await rt.interrupt("r1")
    await settle(cb, "withdrawn")
    await settle(cb, "finished")
    assert rt.has_session("r1")  # only the request ended, not the session
    await rt.close("r1")
    [sent] = [r["id"] for r in fake.records() if r.get("sent") == "old"]
    late = [
        r
        for r in fake.records()
        if r.get("recv", {}).get("id") == sent and "method" not in r["recv"]
    ]
    assert late == []


async def test_resolved_for_an_unknown_or_finished_request_is_harmless(
    tmp_path,
) -> None:
    script = {
        "turns": [
            [
                {
                    "notify": "serverRequest/resolved",
                    "params": {"threadId": "$thread", "requestId": 4242},
                },
                {
                    "notify": "serverRequest/resolved",
                    "params": {"threadId": "$thread", "requestId": {"odd": 1}},
                },
                {
                    "notify": "item/completed",
                    "params": {"item": item("agentMessage", text="fine")},
                },
                {"complete": {"status": "completed"}},
            ]
        ]
    }
    _, rt, cb, spec = make(tmp_path, script)
    await rt.start(spec, "go")
    await settle(cb, "finished")
    await rt.close("r1")
    assert cb.kinds("finished") == [("finished", "fine")]
