"""088 R3: the `claude` shim crew's hosted tick finds first on its PATH.

crew's `agent --tick --apply` runs `claude ...` for its sessions; under
Switchboard each call is answered from `switchboard crew-loop`. Here the
shim's `answer` runs against a fake `crew-loop` (the argv it was given and a
canned answer); `test_crew_host_tick.py` runs it for real under a fake
crew.py.

Ways it can fail, written before the code:
1. `agents --json` is not a JSON list of dicts, or a row lacks `name`,
   `sessionId`, `id` or `kind: background` (crew's `agent_sessions`
   refuses it and every step that needs sessions alarms);
2. a session is named by its fleet name (`mustafa-b1`), not the policy key
   (`b1`), so crew never finds its loop's session and relaunches it;
3. an idle or waiting loop is not closable (`status` idle|waiting), an
   exited one is not `rm`-able (no status, `state: blocked`), or a busy
   one is closable;
4. a stopped loop, or one that never started (capacity), is still listed,
   so crew alarms "live session with no record";
5. the short `id` is not hex, so `backgrounded · <id>` is not read and
   `claude stop <id>` names no loop;
6. a launch prints nothing crew reads, exits 0 on capacity (counted as a
   launch), or loses its prompt;
7. a resume (`--resume SID ... continue`) starts a fresh loop instead of
   resuming the session;
8. `stop`/`rm` of an unknown id exits 0;
9. `daemon status` is not `not running` (crew then wants a pid), or
   `auth status --json` has no boolean `loggedIn`;
10. an unknown call (`-p`, `plugin list`, a new flag) is guessed at instead
    of refused with exit 2 and the argv;
11. the claude-view links point at the wrong transcripts or keep a stale
    one;
12. the installed script does not run (shebang, quoting, import).
"""

import json
import os
import subprocess
import sys
from pathlib import Path

from switchboard import crew_shim

PREFIX = "mustafa"


class FakeCli:
    """`switchboard crew-loop ARGS`: records each call; answers from `answers`
    keyed by the verb."""

    def __init__(self, **answers: tuple[int, str, str]) -> None:
        self.calls: list[list[str]] = []
        self.prompts: list[str] = []
        self.answers = answers

    def __call__(self, args: list[str]) -> tuple[int, str, str]:
        self.calls.append(args)
        if "--prompt-file" in args:
            self.prompts.append(Path(args[args.index("--prompt-file") + 1]).read_text())
        return self.answers.get(args[0], (0, "", ""))


def row(name, status, sid=None, transcript=None, loop_id="cl_0123456789ab"):
    return {
        "id": loop_id, "name": name, "status": status, "session_id": sid,
        "transcript": transcript, "context_tokens": None, "started_at": None,
    }  # fmt: skip


def shim(argv, cli, view=None):
    return crew_shim.answer(argv, cli, PREFIX, view)


def test_agents_json_shape_crew_reads(tmp_path):
    t1 = tmp_path / "t1.jsonl"
    t1.write_text("{}\n")
    rows = [
        row("mustafa-b1", "busy", "s-busy", str(t1), "cl_aaaaaaaaaaaa"),
        row("mustafa-reviewer1", "idle", "s-idle", None, "cl_bbbbbbbbbbbb"),
        row("mustafa-qa1", "waiting", "s-wait", None, "cl_cccccccccccc"),
        row("mustafa-b2", "exited", "s-gone", None, "cl_dddddddddddd"),
        row("mustafa-b3", "stopped", "s-stop", None, "cl_eeeeeeeeeeee"),
        row("mustafa-b4", "exited", None, None, "cl_ffffffffffff"),  # capacity
        row("mustafa-b5", "starting", None, None, "cl_111111111111"),
        row("someone-else", "busy", "s-other", None, "cl_222222222222"),
    ]
    cli = FakeCli(list=(0, json.dumps(rows), ""))
    view = tmp_path / "view"
    code, out, err = shim(["agents", "--json"], cli, view)
    assert code == 0, err
    assert cli.calls == [["list", "--json"]]
    sessions = json.loads(out)
    assert isinstance(sessions, list) and all(isinstance(s, dict) for s in sessions)
    by = {s["name"]: s for s in sessions}
    assert set(by) == {"b1", "reviewer1", "qa1", "b2", "b5", "someone-else"}
    assert all(s["kind"] == "background" for s in sessions)
    assert by["b1"] == {
        "name": "b1", "sessionId": "s-busy", "id": "aaaaaaaaaaaa",
        "kind": "background", "status": "busy", "state": "running",
    }  # fmt: skip
    assert by["reviewer1"]["status"] == "idle"  # closable: `claude stop`
    assert by["qa1"]["status"] == "waiting"  # closable
    assert by["b2"]["status"] is None and by["b2"]["state"] == "blocked"  # rm
    assert by["b5"]["status"] == "busy" and by["b5"]["sessionId"] is None
    # the claude-view: one link per listed session with a transcript
    links = sorted((view / "projects" / "x").iterdir())
    assert [p.name for p in links] == ["s-busy.jsonl"]
    assert links[0].is_symlink() and links[0].resolve() == t1.resolve()


def test_refresh_view_drops_stale_links(tmp_path):
    view = tmp_path / "view"
    a, b = tmp_path / "a.jsonl", tmp_path / "b.jsonl"
    a.write_text("")
    b.write_text("")
    crew_shim.refresh_view(view, [row("mustafa-b1", "busy", "s1", str(a))])
    crew_shim.refresh_view(
        view,
        [
            row("mustafa-b1", "stopped", "s1", str(a)),
            row("mustafa-b2", "idle", "s2", str(b)),
        ],
    )
    proj = view / "projects" / "x"
    assert sorted(p.name for p in proj.iterdir()) == ["s2.jsonl"]
    assert (proj / "s2.jsonl").resolve() == b.resolve()
    # a session id that is no file name is never linked
    crew_shim.refresh_view(view, [row("mustafa-b3", "busy", "../x", str(a))])
    assert list(proj.iterdir()) == []


def test_launch_prints_backgrounded_line():
    cli = FakeCli(launch=(0, "cl_0123456789ab\n", ""))
    prompt = "You are crew loop mustafa-b1 on MINI, started by Mustafa. Follow it."
    argv = [
        "--bg", "-n", "b1", "--permission-mode", "bypassPermissions",
        "--disallowedTools=AskUserQuestion", prompt,
    ]  # fmt: skip
    code, out, err = shim(argv, cli)
    assert code == 0, err
    [call] = cli.calls
    assert call[:2] == ["launch", "mustafa-b1"] and "--resume" not in call
    assert cli.prompts == [prompt]
    # crew's BACKGROUNDED: `backgrounded · <hex id> · <name>`
    assert out.strip() == "backgrounded · 0123456789ab · b1"


def test_resume_continue():
    cli = FakeCli(launch=(0, "cl_0123456789ab\n", ""))
    argv = [
        "--bg", "--resume", "sess-1", "-n", "b1",
        "--disallowedTools=AskUserQuestion", "continue",
    ]  # fmt: skip
    code, out, err = shim(argv, cli)
    assert code == 0, err
    [call] = cli.calls
    assert call[:2] == ["launch", "mustafa-b1"]
    assert call[call.index("--resume") + 1] == "sess-1"
    assert cli.prompts == ["continue"]
    assert "backgrounded · 0123456789ab · b1" in out


def test_capacity_is_a_clean_launch_failure():
    cli = FakeCli(launch=(3, "", "error: capacity: no room for mustafa-b1 now\n"))
    argv = ["--bg", "-n", "b1", "--disallowedTools=AskUserQuestion", "go"]
    code, out, err = shim(argv, cli)
    assert code == 1 and out == ""
    assert "capacity" in err
    cli = FakeCli(
        launch=(1, "", "error: mustafa-b1 did not start: error: run failed\n")
    )
    code, _, err = shim(argv, cli)
    assert code == 1 and "did not start" in err


def test_stop_and_rm():
    cli = FakeCli(stop=(0, "stopped cl_0123456789ab\n", ""))
    for verb in ("stop", "rm"):
        code, _, err = shim([verb, "0123456789ab"], cli)
        assert code == 0, err
    assert [c[:2] for c in cli.calls] == [["stop", "cl_0123456789ab"]] * 2
    assert all(c[2] == "--code" for c in cli.calls)
    cli = FakeCli(stop=(1, "", "error: no crew loop cl_nope\n"))
    code, _, err = shim(["stop", "nope"], cli)
    assert code == 1 and "nope" in err


def test_daemon_and_auth_status():
    cli = FakeCli(auth=(0, '{"loggedIn": true}\n', ""))
    code, out, _ = shim(["daemon", "status"], cli)
    assert code == 0 and out.lstrip().startswith("not running")
    assert cli.calls == []
    code, out, _ = shim(["auth", "status", "--json"], cli)
    assert code == 0 and json.loads(out)["loggedIn"] is True
    assert cli.calls == [["auth", "--json"]]
    cli = FakeCli(auth=(0, '{"loggedIn": false}\n', ""))
    code, out, _ = shim(["auth", "status", "--json"], cli)
    assert json.loads(out)["loggedIn"] is False


def test_unsupported_calls_exit_2():
    cli = FakeCli()
    for argv in (
        ["-p", "--session-id", "x", "hello"],
        ["plugin", "list", "--json"],
        ["--bg", "--model", "opus", "-n", "b1", "go"],
        ["--bg", "-n", "b1"],  # no prompt
        ["--bg", "go"],  # no name
        ["agents"],
        [],
    ):
        code, out, err = shim(argv, cli)
        assert code == 2 and out == "", argv
        assert err.startswith("switchboard claude shim: unsupported: "), argv
        assert " ".join(argv) in err
    assert cli.calls == []


def test_installed_script_runs(tmp_path):
    exe = tmp_path / "switchboard"
    # a fake `switchboard`: prints its argv as JSON, so the call is visible
    exe.write_text(
        f"#!{sys.executable}\nimport json, sys\n"
        "print(json.dumps({'loggedIn': True, 'argv': sys.argv[1:]}))\n"
    )
    exe.chmod(0o755)
    bin_dir = tmp_path / "it's bin"
    script = crew_shim.install(bin_dir, str(exe), tmp_path / "cfg dir", PREFIX)
    assert script == bin_dir / "claude" and os.access(script, os.X_OK)
    env = {"PATH": f"{bin_dir}{os.pathsep}{os.defpath}"}
    r = subprocess.run(
        ["claude", "plugin", "list", "--json"],
        capture_output=True, text=True, env=env, timeout=30,
    )  # fmt: skip
    assert r.returncode == 2
    assert "unsupported: plugin list --json" in r.stderr
    r = subprocess.run(
        ["claude", "auth", "status", "--json"],
        capture_output=True, text=True, env=env, timeout=30,
    )  # fmt: skip
    assert r.returncode == 0, r.stderr
    got = json.loads(r.stdout)
    assert got["argv"] == [
        "crew-loop",
        "auth",
        "--json",
        "--config",
        str(tmp_path / "cfg dir"),
    ]
    # rewritten in place, same answer (the tick installs it every run)
    assert crew_shim.install(bin_dir, str(exe), tmp_path / "cfg dir", PREFIX) == script
