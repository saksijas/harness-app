"""088 T14: `switchboard crew-loop list|launch|stop|policy` (spec §7).

The CLI cannot reach the running daemon: it writes a `crew_loop_requests`
row and polls its `done_at`. Here the CLI runs in a thread, as it runs in its
own process, while the test's loop plays the daemon's 1-second tick (`pump`)
against the same state dir. The poll interval is shortened; nothing sleeps
60 s.

Ways it can fail, written before the code:
1. launch prints before the daemon answered (no wait), or waits forever
   when no daemon is there;
2. a `capacity` answer exits 1 (the tick then cannot hold the loop) or a
   start exits non-zero;
3. a second launch of a live loop's name writes a request (two loops share
   one fleet name);
4. a launch the CLI gave up on still starts later, after it reported failure;
5. stop exits 0 before the run is stopped, or on an unknown id;
6. list --json is not the `LoopRow` list;
7. the policy file has the wrong path, host, names or skills, or carries
   keys crew does not have (088 R3: no `harness`, no `account`);
8. (088 R3) a launch with no `--account` ignores the account the config
   names for the loop's role;
9. (088 R3) `--resume SID` starts a fresh loop or session, or resumes a
   loop of another name;
10. (088 R3) `auth --json` says logged in with no usable account.
"""

import asyncio
import json
import socket

import pytest

import switchboard.cli as cli_mod
from switchboard import crew_loop_cli
from switchboard.config import CrewLoopSpec, CrewPlatformSettings
from switchboard.core import account_state as st
from switchboard.core import crew_loops
from tests.e2e.m4s_security_harness import run_cli
from tests.test_crew_loops import h  # noqa: F401 (fixture)


@pytest.fixture
def cli(h, monkeypatch):  # noqa: F811
    """`run_cli` with the fixture's config and database; the poll is fast."""
    h.config.settings.db_path = h.tmp / "db.sqlite"
    monkeypatch.setattr(cli_mod, "load_config", lambda path: h.config)
    monkeypatch.setattr(crew_loop_cli, "POLL_S", 0.01)
    return h


async def daemon(w, *argv: str, pump: bool = True) -> tuple[int, str, str]:
    """Run the CLI in a thread while this loop pumps, as the daemon would."""
    job = asyncio.create_task(
        asyncio.to_thread(run_cli, "crew-loop", *argv, "--config", str(w.tmp))
    )
    while not job.done():
        if pump:
            await crew_loops.pump(w.manager)
        await asyncio.sleep(0.01)
    return job.result()


def loops(w):
    return w.core.conn.execute("SELECT * FROM crew_loops ORDER BY rowid").fetchall()


@pytest.fixture
def prompt(tmp_path):
    f = tmp_path / "start.md"
    f.write_text("Start the loop.\n")
    return str(f)


async def test_policy_file_shape(cli, monkeypatch):
    # 088 R3: crew's own shape: loop keys are crew's local names, no
    # `harness` and no `account` (the account stays in Switchboard's config)
    monkeypatch.setattr(socket, "gethostname", lambda: "mini.local")
    cli.config.settings.crew_platform = CrewPlatformSettings(
        enabled=True, repo="app", person="Mustafa",
        loops={
            "builder": CrewLoopSpec(count=2, account="claude-a"),
            "reviewer": CrewLoopSpec(count=1, account="claude-b"),
            "qa": CrewLoopSpec(count=0),
        },
    )  # fmt: skip
    code, out, err = run_cli("crew-loop", "policy", "--config", str(cli.tmp))
    assert code == 0, err
    path = cli.tmp / "crew" / "agent" / "policy.json"
    assert str(path) in out
    skill = ".claude/skills/crew-{}/SKILL.md".format
    assert json.loads(path.read_text()) == {
        "hosts": {
            "MINI": {
                "person": "Mustafa",
                "loops": {
                    "b1": {"skill": skill("builder")},
                    "b2": {"skill": skill("builder")},
                    # crew door keys: crew's grammar, so the loop's
                    # bearer JO_CREW_TOKEN_REVIEWER_1 is found by its name
                    "reviewer-1": {"skill": skill("reviewer")},
                },
            }
        }
    }
    # no person: refused, nothing written
    path.unlink()
    cli.config.settings.crew_platform = CrewPlatformSettings()
    code, _, err = run_cli("crew-loop", "policy", "--config", str(cli.tmp))
    assert code == 1 and "person" in err and not path.exists()


# 088 R3
async def test_launch_resolves_account_by_loop_name(cli, prompt):
    cli.config.settings.crew_platform.loops = {
        "builder": CrewLoopSpec(count=1, account="claude-b"),
        "reviewer": CrewLoopSpec(count=1, account="claude-a"),
    }
    code, _, err = await daemon(cli, "launch", "mustafa-b1", "--prompt-file", prompt)
    assert code == 0, err
    code, _, err = await daemon(
        cli, "launch", "mustafa-reviewer1", "--prompt-file", prompt
    )
    assert code == 0, err
    got = {r["name"]: r["account"] for r in loops(cli)}
    assert got == {"mustafa-b1": "claude-b", "mustafa-reviewer1": "claude-a"}


async def test_launch_resume_resumes_the_session(cli, prompt):
    code, out, err = await daemon(cli, "launch", "mustafa-b1", "--prompt-file", prompt)
    assert code == 0, err
    loop_id = out.strip()
    [first] = loops(cli)
    cli.core.set_session(first["run_id"], "sess-1")
    code, _, err = await daemon(
        cli, "stop", loop_id, "--code", "crew tick: claude stop"
    )
    assert code == 0, err
    cont = cli.tmp / "continue.md"
    cont.write_text("continue")
    code, out, err = await daemon(
        cli, "launch", "mustafa-b1", "--prompt-file", str(cont), "--resume", "sess-1"
    )
    assert code == 0, err
    assert out.strip() == loop_id  # the same loop, not a new one
    [row] = loops(cli)
    assert row["status"] not in ("stopped", "exited")
    assert row["run_id"] != first["run_id"] and row["task_id"] == first["task_id"]
    run = cli.core.get_run(row["run_id"])
    assert run.session_id == "sess-1" and run.account == first["account"]
    [(spec, sent)] = cli.fake.resumed  # resumed, not started fresh
    assert spec.run_id == row["run_id"] and sent == "continue"
    # an unknown session, or another loop's name: refused, nothing written
    code, _, err = await daemon(cli, "stop", loop_id, "--code", "off")
    assert code == 0, err
    before = cli.core.conn.execute("SELECT COUNT(*) FROM crew_loop_requests").fetchone()
    code, _, err = await daemon(
        cli, "launch", "mustafa-b1", "--prompt-file", str(cont), "--resume", "nope"
    )
    assert code == 1 and "nope" in err
    code, _, err = await daemon(
        cli, "launch", "mustafa-b2", "--prompt-file", str(cont), "--resume", "sess-1"
    )
    assert code == 1
    after = cli.core.conn.execute("SELECT COUNT(*) FROM crew_loop_requests").fetchone()
    assert tuple(before) == tuple(after)


async def test_auth_json(cli):
    code, out, err = run_cli("crew-loop", "auth", "--json", "--config", str(cli.tmp))
    assert code == 0, err
    assert json.loads(out) == {"loggedIn": True}
    for alias in ("claude-a", "claude-b"):
        st.set_usable(cli.core, alias, False, "logged out")
    code, out, err = run_cli("crew-loop", "auth", "--json", "--config", str(cli.tmp))
    assert code == 0, err
    assert json.loads(out) == {"loggedIn": False}


# end 088 R3


async def test_launch_waits_and_prints_id(cli, prompt):
    code, out, err = await daemon(
        cli, "launch", "mustafa-b1", "--prompt-file", prompt,
        "--account", "claude-a", "--resume-note", "PR 12 is yours.",
    )  # fmt: skip
    assert code == 0, err
    [row] = loops(cli)
    assert out.strip() == row["id"]
    assert row["run_id"] and row["account"] == "claude-a"
    req = cli.core.conn.execute("SELECT * FROM crew_loop_requests").fetchone()
    assert req["done_at"] and req["result"] == "started"
    [(_, sent)] = cli.fake.started
    assert sent == "Start the loop.\n\n\nPR 12 is yours."


async def test_launch_capacity_exit_3(cli, prompt):
    await cli.manager.start_task(
        cli.core.create_task("other", "app").id, account="claude-a"
    )
    code, _, err = await daemon(
        cli, "launch", "mustafa-b1", "--prompt-file", prompt, "--account", "claude-a"
    )
    assert code == 3 and "capacity" in err
    [row] = loops(cli)
    assert row["status"] == "exited" and row["run_id"] is None
    # a missing prompt file or no answer in time: exit 1 with the reason
    code, _, err = await daemon(cli, "launch", "mustafa-b2", "--prompt-file", "/nope")
    assert code == 1 and "/nope" in err
    cli_wait = crew_loop_cli.WAIT_S
    crew_loop_cli.WAIT_S = 0.2
    try:
        code, _, err = await daemon(
            cli, "launch", "mustafa-b3", "--prompt-file", prompt, pump=False
        )
    finally:
        crew_loop_cli.WAIT_S = cli_wait
    assert code == 1 and "did not answer" in err
    # the request the CLI gave up on never starts later
    await crew_loops.pump(cli.manager)
    late = [r for r in loops(cli) if r["name"] == "mustafa-b3"]
    assert [r["status"] for r in late] == ["exited"] and late[0]["run_id"] is None
    assert len(cli.fake.started) == 1  # only the other task


async def test_duplicate_live_name_exit_1(cli, prompt):
    code, _, err = await daemon(cli, "launch", "mustafa-b1", "--prompt-file", prompt)
    assert code == 0, err
    before = cli.core.conn.execute("SELECT COUNT(*) FROM crew_loop_requests").fetchone()
    code, _, err = await daemon(cli, "launch", "mustafa-b1", "--prompt-file", prompt)
    assert code == 1 and "live loop exists" in err
    after = cli.core.conn.execute("SELECT COUNT(*) FROM crew_loop_requests").fetchone()
    assert tuple(before) == tuple(after)
    # once it is stopped, the name is free again
    [row] = loops(cli)
    code, _, err = await daemon(cli, "stop", row["id"], "--code", "off")
    assert code == 0, err
    code, _, err = await daemon(cli, "launch", "mustafa-b1", "--prompt-file", prompt)
    assert code == 0, err


async def test_list_json(cli, prompt):
    code, out, _ = run_cli("crew-loop", "list", "--json", "--config", str(cli.tmp))
    assert code == 0 and json.loads(out) == []
    code, _, err = await daemon(cli, "launch", "mustafa-b1", "--prompt-file", prompt)
    assert code == 0, err
    code, out, _ = run_cli("crew-loop", "list", "--json", "--config", str(cli.tmp))
    assert code == 0
    [got] = json.loads(out)
    assert got == crew_loops.list_rows(cli.core, cli.config)[0]
    assert set(got) == {
        "id", "name", "status", "transcript", "context_tokens", "started_at",
        "session_id",  # 088 R3
    }  # fmt: skip
    assert got["name"] == "mustafa-b1" and got["status"] == "busy"
    code, out, _ = run_cli("crew-loop", "list", "--config", str(cli.tmp))
    assert code == 0 and "mustafa-b1" in out and got["id"] in out


async def test_stop(cli, prompt):
    code, out, err = await daemon(cli, "launch", "mustafa-b1", "--prompt-file", prompt)
    assert code == 0, err
    loop_id = out.strip()
    code, out, err = await daemon(cli, "stop", loop_id, "--code", "rotate")
    assert code == 0, err
    row = cli.core.conn.execute(
        "SELECT * FROM crew_loops WHERE id = ?", (loop_id,)
    ).fetchone()
    assert row["status"] == "stopped" and row["code"] == "rotate"
    assert cli.core.get_run(row["run_id"]).status == "stopped"
    code, _, err = await daemon(cli, "stop", "cl_nope", "--code", "off")
    assert code == 1 and "cl_nope" in err
