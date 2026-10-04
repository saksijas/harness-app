# switchboard/tests/test_codex_capability.py
"""Codex read-only roles (M3b Task 4, Review Focus 3).

Failure modes pinned here: a read-only thread or turn still uses the
workspace-write sandbox (any command could write source); a build run loses
workspace-write or the M3a TMPDIR/`excludeSlashTmp` settings; a `fileChange`
approval for source, for `.switchboard/../src`, through a symlink in
`.switchboard/`, with a `move_path` out of `.switchboard/`, with `grantRoot`,
or with an unexpected shape is accepted, or is turned into an operator
question (it must be declined outright); a `.switchboard/` artifact write is
declined or asked; a read-only command approval (a sandbox escape) is
auto-accepted because the command looks read-only; network or permission
requests stop being declined; the private TMPDIR is dropped for read-only
runs.
"""

import json
import os
from dataclasses import replace

import pytest

from tests.test_codex_runtime import change, file_turn, make, moved, settle


async def test_read_only_threads_and_turns_use_the_read_only_sandbox(tmp_path) -> None:
    fake, rt, cb, spec = make(
        tmp_path, {"turns": [[{"complete": {"status": "completed"}}]]}
    )
    ro = replace(spec, capability="read_only")
    await rt.start(ro, "plan")
    await settle(cb, "finished")
    await rt.close("r1")
    await rt.resume(replace(ro, session_id="thr_fake_1"), "more")
    await settle(cb, "finished", 2)
    await rt.close("r1")
    [thread] = fake.received("thread/start")
    [resumed] = fake.received("thread/resume")
    turns = fake.received("turn/start")
    assert thread["sandbox"] == resumed["sandbox"] == "read-only"
    assert thread["approvalPolicy"] == "on-request"
    assert len(turns) == 2
    for turn in turns:
        assert turn["sandboxPolicy"] == {"type": "readOnly", "networkAccess": False}
    # The run keeps its private TMPDIR: the readOnly policy has no writable
    # roots (schema 0.159.3), so it is read-only too, but never the shared /tmp.
    env = [r for r in fake.records() if "env_keys" in r]
    assert env and all(
        e["tmpdir"] == str(spec.cwd / ".switchboard" / "tmp") for e in env
    )


async def test_build_keeps_the_workspace_write_sandbox(tmp_path) -> None:
    fake, rt, cb, spec = make(
        tmp_path, {"turns": [[{"complete": {"status": "completed"}}]]}
    )
    await rt.start(spec, "go")
    await settle(cb, "finished")
    await rt.close("r1")
    assert fake.received("thread/start")[0]["sandbox"] == "workspace-write"
    policy = fake.received("turn/start")[0]["sandboxPolicy"]
    assert policy["type"] == "workspaceWrite"
    assert policy["excludeSlashTmp"] is True and policy["excludeTmpdirEnvVar"] is True


@pytest.mark.parametrize(
    "changes, approval, accepted",
    [
        ([change(".switchboard/plan.md")], {}, True),
        ([change("$WT/.switchboard/review.md")], {}, True),
        ([moved(".switchboard/a.md", ".switchboard/b.md")], {}, True),
        ([change(".switchboard/a.md"), change("src/x.py")], {}, False),
        ([change("src/x.py")], {}, False),
        ([change("$WT/src/x.py")], {}, False),
        ([change(".switchboard/../src/x.py")], {}, False),
        ([change(".switchboard/up/src/x.py")], {}, False),
        ([change(".switchboard/.git/x")], {}, False),
        ([moved(".switchboard/a.md", "src/x.py")], {}, False),
        ([moved(".switchboard/a.md", 5)], {}, False),
        ([{"path": ".switchboard/a.md", "kind": "update", "diff": ""}], {}, False),
        ([{"path": 5, "kind": {"type": "add"}, "diff": ""}], {}, False),
        ([change("/etc/hosts")], {}, False),
        ([change(".switchboard/a.md")], {"grantRoot": "/srv"}, False),
        ([], {}, False),
    ],
)
async def test_read_only_file_changes_are_accepted_only_in_the_artifacts_dir(
    tmp_path, changes, approval, accepted
) -> None:
    fake, rt, cb, spec = make(tmp_path, {})
    (spec.cwd / ".switchboard").mkdir()
    (spec.cwd / ".switchboard" / "up").symlink_to("..")
    script = json.dumps(file_turn(changes, **approval)).replace("$WT", str(spec.cwd))
    fake.script_path.write_text(script)
    cb.answers = [{"allow": True}]  # would approve if asked: it must never be asked
    await rt.start(replace(spec, capability="read_only"), "go")
    await settle(cb, "finished")
    await rt.close("r1")
    assert cb.kinds("question") == []
    reply = next(r for r in fake.records() if r.get("reply") == "fc")
    assert reply["message"]["result"]["decision"] == (
        "accept" if accepted else "decline"
    )
    notes = [e[1] for e in cb.kinds("message") if "read-only role" in e[1]]
    assert len(notes) == (0 if accepted else 1)  # the operator sees the refusal


@pytest.mark.parametrize(
    "command", ["git status", "sed -i s/a/b/ src/x.py", "git commit -m x", "tee f"]
)
async def test_read_only_command_approvals_still_go_to_the_operator(
    tmp_path, command
) -> None:
    """A command approval is a sandbox escape (M3a): never auto-accepted, even
    for a command on the read-only Bash allowlist; the operator decides."""
    script = {
        "turns": [
            [
                {
                    "request": "item/commandExecution/requestApproval",
                    "name": "ap",
                    "params": {"itemId": "c1", "command": command},
                },
                {"complete": {"status": "completed"}},
            ]
        ]
    }
    fake, rt, cb, spec = make(tmp_path, script)
    cb.answers = [{"allow": False}]
    await rt.start(replace(spec, capability="read_only"), "go")
    await settle(cb, "finished")
    await rt.close("r1")
    [(_, kind, body)] = cb.kinds("question")
    assert kind == "permission" and body["input"]["command"] == command
    assert "OUTSIDE the Codex sandbox" in body["title"]
    reply = next(r for r in fake.records() if r.get("reply") == "ap")
    assert reply["message"]["result"]["decision"] == "decline"


async def test_read_only_network_and_permission_requests_are_still_declined(
    tmp_path,
) -> None:
    script = {
        "turns": [
            [
                {
                    "request": "item/commandExecution/requestApproval",
                    "name": "net",
                    "params": {
                        "itemId": "c1",
                        "command": "git status",
                        "networkApprovalContext": {"host": "evil.example"},
                    },
                },
                {
                    "request": "item/permissions/requestApproval",
                    "name": "perm",
                    "params": {"reason": "need to write src"},
                },
                {"complete": {"status": "completed"}},
            ]
        ]
    }
    fake, rt, cb, spec = make(tmp_path, script)
    cb.answers = [{"allow": True}]
    await rt.start(replace(spec, capability="read_only"), "go")
    await settle(cb, "finished")
    await rt.close("r1")
    assert cb.kinds("question") == []
    replies = {r["reply"]: r["message"] for r in fake.records() if "reply" in r}
    assert replies["net"]["result"] == {"decision": "decline"}
    assert replies["perm"]["result"] == {"permissions": {}}


# --- security review fixes (Task 4 review: I2, M3) ---------------------------
#
# Failure modes: a build run (same worktree) planted `.switchboard/plan.md` as
# a hard link to `src/x.py`; Codex's apply_patch rewrites the file in place, so
# accepting "update .switchboard/plan.md" (or a move onto it) changes source.
# A read-only command approval title reads like the build one, so the operator
# does not see that approving lets the command write product source.


@pytest.mark.parametrize(
    "changes",
    [
        [change(".switchboard/plan.md")],
        [change("$WT/.switchboard/plan.md")],
        [moved(".switchboard/a.md", ".switchboard/plan.md")],
    ],
)
async def test_read_only_file_change_through_a_planted_hard_link_is_declined(
    tmp_path, changes
) -> None:
    fake, rt, cb, spec = make(tmp_path, {})
    (spec.cwd / "src").mkdir()
    source = spec.cwd / "src" / "x.py"
    source.write_text("original\n")
    (spec.cwd / ".switchboard").mkdir()
    os.link(source, spec.cwd / ".switchboard" / "plan.md")
    script = json.dumps(file_turn(changes)).replace("$WT", str(spec.cwd))
    fake.script_path.write_text(script)
    cb.answers = [{"allow": True}]
    await rt.start(replace(spec, capability="read_only"), "go")
    await settle(cb, "finished")
    await rt.close("r1")
    assert cb.kinds("question") == []
    reply = next(r for r in fake.records() if r.get("reply") == "fc")
    assert reply["message"]["result"]["decision"] == "decline"
    assert source.read_text() == "original\n"


async def test_read_only_command_approval_title_says_it_can_write_source(
    tmp_path,
) -> None:
    def script(kind: str | None) -> dict:
        params = {"itemId": "c1", "command": "git status"}
        if kind:
            params["kind"] = kind
        return {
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

    titles = {}
    for capability in ("read_only", "build"):
        for kind in (None, "writeStdin"):
            root = tmp_path / capability / str(kind)
            root.mkdir(parents=True)
            _fake, rt, cb, spec = make(root, script(kind))
            cb.answers = [{"allow": False}]
            await rt.start(replace(spec, capability=capability), "go")
            await settle(cb, "finished")
            await rt.close("r1")
            [(_, _, body)] = cb.kinds("question")
            titles[capability, kind] = body["title"]
    assert titles["read_only", None] == (
        "Run OUTSIDE the Codex sandbox (network on, can write product source): "
        "git status"
    )
    assert "can write product source" in titles["read_only", "writeStdin"]
    # build titles unchanged (M3a)
    assert titles["build", None] == (
        "Run OUTSIDE the Codex sandbox (network on, writes beyond the worktree): "
        "git status"
    )
    assert titles["build", "writeStdin"] == (
        "Send input (writeStdin) to a running terminal OUTSIDE the Codex sandbox "
        "(network on, writes beyond the worktree)"
    )


# M3b re-review A4: Codex runs get the same git pin as Claude runs of the same
# capability (the app-server runs git itself, outside the sandbox, and its
# commands inherit its env). Failure modes: the pin missing for one
# capability; a build run whose pin cannot hold starting anyway; a read-only
# run whose pin cannot hold starting anyway (Codex has no per-command git
# gate to fall back on).


def real_task(tmp_path):
    from tests.test_claude_capability import make_task

    return make_task(tmp_path / "real")


@pytest.mark.parametrize("capability", ["build", "read_only"])
async def test_codex_runs_get_the_git_pin_of_their_capability(
    tmp_path, capability
) -> None:
    from switchboard.core.worktrees import build_git_env, readonly_git_env

    git_dir, wt = real_task(tmp_path)
    fake, rt, cb, spec = make(
        tmp_path, {"turns": [[{"complete": {"status": "completed"}}]]}
    )
    s = replace(spec, cwd=wt, git_dir=git_dir, capability=capability)
    await rt.start(s, "go")
    await settle(cb, "finished")
    await rt.close("r1")
    [env] = [r for r in fake.records() if "env_keys" in r]
    if capability == "build":
        expected = build_git_env(git_dir, wt)
    else:
        expected, pinned = readonly_git_env(git_dir, wt)
        assert pinned
    assert expected["GIT_DIR"] == str(git_dir / "worktrees" / wt.name)
    assert env["git_env"] == expected


@pytest.mark.parametrize("capability", ["build", "read_only"])
async def test_codex_refuses_a_run_whose_git_pin_cannot_hold(
    tmp_path, capability
) -> None:
    git_dir, wt = real_task(tmp_path)
    (git_dir / "worktrees" / wt.name / "commondir").write_text("/elsewhere\n")
    fake, rt, _, spec = make(tmp_path, {})
    s = replace(spec, cwd=wt, git_dir=git_dir, capability=capability)
    with pytest.raises(Exception, match="commondir"):
        await rt.start(s, "go")
    assert not [r for r in fake.records() if "env_keys" in r]  # never spawned
    assert not rt.has_session("r1")
