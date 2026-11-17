"""Opt-in (088 R3): crew's own readers on the shim's answers.

Runs only with `-m live`. Reads `scripts/crew/crew.py` from
`origin/staging` of the platform checkout at SWITCHBOARD_LIVE_CREW_REPO
(default `~/Repos/jo-solutions/platform-088`) with `git archive` (nothing is
checked out or changed there), imports it from a temp dir, and feeds its
`claude` readers the shim's answers: `agent_sessions`, `close_verb`,
`closable_session`, `daemon_login`, `BACKGROUNDED`, `_launched_session`,
`context_tokens` through the claude-view, `load_host_policy` on the policy
Switchboard writes, and the argv of `launch_argv` and a `continue`.
"""

import importlib.util
import json
import os
import subprocess
from pathlib import Path

import pytest

from switchboard import crew_shim
from switchboard.config import CrewLoopSpec, CrewPlatformSettings
from switchboard.crew_loop_cli import policy

pytestmark = pytest.mark.live
PREFIX = "mustafa"


@pytest.fixture
def crew(tmp_path, monkeypatch):
    repo = Path(
        os.environ.get("SWITCHBOARD_LIVE_CREW_REPO")
        or Path.home() / "Repos" / "jo-solutions" / "platform-088"
    )
    if not (repo / ".git").exists():
        pytest.skip(f"no platform checkout at {repo}")
    root = tmp_path / "platform"
    root.mkdir()
    tar = subprocess.run(
        ["git", "-C", str(repo), "archive", "origin/staging", "scripts/crew"],
        capture_output=True, check=True,
    ).stdout  # fmt: skip
    subprocess.run(["tar", "-x", "-C", str(root)], input=tar, check=True)
    monkeypatch.setenv("CREW_STATE_DIR", str(tmp_path / "state"))
    spec = importlib.util.spec_from_file_location(
        "crew_live", root / "scripts" / "crew" / "crew.py"
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    mod.root = root
    return mod


def runner(cli, view=None):
    def run(argv, **_kw):
        assert argv[0] == "claude"
        code, out, err = crew_shim.answer(argv[1:], cli, PREFIX, view)
        return subprocess.CompletedProcess(argv, code, out, err)

    return run


def rows(transcript):
    return [
        {"id": "cl_aaaaaaaaaaaa", "name": "mustafa-b1", "status": "busy",
         "session_id": "s-b1", "transcript": str(transcript)},
        {"id": "cl_bbbbbbbbbbbb", "name": "mustafa-reviewer1", "status": "idle",
         "session_id": "s-r1", "transcript": None},
        {"id": "cl_cccccccccccc", "name": "mustafa-b2", "status": "exited",
         "session_id": "s-b2", "transcript": None},
    ]  # fmt: skip


def test_crew_reads_the_shim(crew, tmp_path, monkeypatch):
    transcript = tmp_path / "t.jsonl"
    usage = {"input_tokens": 10, "cache_read_input_tokens": 20,
             "cache_creation_input_tokens": 30}  # fmt: skip
    transcript.write_text(
        json.dumps({"type": "assistant", "message": {"usage": usage}}) + "\n"
    )
    view = tmp_path / "view"
    answers = {
        "list": (0, json.dumps(rows(transcript)), ""),
        "auth": (0, '{"loggedIn": true}', ""),
        "launch": (0, "cl_dddddddddddd\n", ""),
        "stop": (0, "stopped\n", ""),
    }
    cli = lambda args: answers[args[0]]  # noqa: E731
    run = runner(cli, view)

    sessions, why = crew.agent_sessions(run)
    assert why is None
    by = {s["name"]: s for s in sessions}
    assert crew.close_verb(by["b1"]) is None
    assert crew.close_verb(by["reviewer1"]) == "stop"
    assert crew.close_verb(by["b2"]) == "rm"
    assert crew.closable_session([by["reviewer1"]]) == "s-r1"
    assert crew.stop_handle(by["b1"]) == "aaaaaaaaaaaa"

    has, why = crew.daemon_login(run)
    assert has is True, why
    answers["auth"] = (0, '{"loggedIn": false}', "")
    assert crew.daemon_login(run)[0] is False

    tokens, why = crew.context_tokens("s-b1", str(view / "projects"))
    assert tokens == 60, why

    argv = crew.launch_argv(
        "b1",
        "Mustafa",
        "MINI",
        ".claude/skills/crew-builder/SKILL.md",
        permission_mode="bypassPermissions",
    )
    r = run(argv)
    assert r.returncode == 0, r.stderr
    short = crew.BACKGROUNDED.search(r.stdout).group(1)
    answers["list"] = (0, json.dumps([
        {"id": "cl_dddddddddddd", "name": "mustafa-b1", "status": "busy",
         "session_id": "s-new", "transcript": None}]), "")  # fmt: skip
    assert crew._launched_session(crew.agent_sessions(run)[0], short, "b1") == "s-new"
    cont = ["claude", "--bg", "--resume", "s-new", "-n", "b1", crew.NO_ASK, "continue"]
    assert run(cont).returncode == 0
    assert run(["claude", "stop", short]).returncode == 0

    # the policy Switchboard writes is one crew loads
    settings = CrewPlatformSettings(
        enabled=True, repo="platform", person="Mustafa",
        loops={"builder": CrewLoopSpec(count=2), "reviewer": CrewLoopSpec(count=1)},
    )  # fmt: skip
    cfg = type("C", (), {"settings": type("S", (), {"crew_platform": settings})})
    pol = policy(cfg, host="MINI")
    agent = Path(crew.STATE) / "agent"
    agent.mkdir(parents=True)
    (agent / "policy.json").write_text(json.dumps(pol))
    for role in ("builder", "reviewer"):
        skill = crew.root / ".claude" / "skills" / f"crew-{role}" / "SKILL.md"
        skill.parent.mkdir(parents=True)
        skill.write_text("x")
    entry = crew.load_host_policy("mini", crew.STATE)
    assert sorted(entry["loops"]) == ["b1", "b2", "reviewer1"]
    roles = {k: crew.loop_role(k, v["skill"]) for k, v in entry["loops"].items()}
    assert roles == {"b1": "builder", "b2": "builder", "reviewer1": "reviewer"}
    assert all(crew.loop_harness(entry, k) == "claude" for k in entry["loops"])
