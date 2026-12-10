"""088 T5: the crew.py adapter, against a fake script; 088 R1: needs,
whoami and lint through the protocol bridge, against a contract fake."""

import asyncio  # 088 R1
import json
import os
import shutil
import sys
from pathlib import Path

import pytest

from switchboard.config import CrewPlatformSettings
from switchboard.core.crew_platform import BRIDGE, CrewPlatform, CrewPlatformError

# crew door keys: the names it added, cleared from the operator's own shell
ADDED = ("CIRCLECI_TOKEN", "JO_API_URL", "JO_ORG_ID")
FAKE = Path(__file__).parent / "fixtures" / "fake_platform_crew.py"


def make(tmp_path, mode, monkeypatch, **kw):
    repo = tmp_path / "platform"
    (repo / "scripts" / "crew").mkdir(parents=True)
    shutil.copy(FAKE, repo / "scripts" / "crew" / "crew.py")
    (repo / ".fake_mode").write_text(mode)
    env_file = tmp_path / "keys.env"
    env_file.write_text(
        "LINEAR_API_KEY=lin-secret\nJO_CREW_TOKEN_REVIEWER_1=loop-door\n"
    )
    monkeypatch.delenv("LINEAR_API_KEY", raising=False)
    for name in list(os.environ):  # crew door keys: the operator's own shell
        if name.startswith("JO_CREW_") or name in ADDED:
            monkeypatch.delenv(name)
    monkeypatch.setenv("GH_TOKEN", "gh-leak")
    settings = CrewPlatformSettings(
        python=Path(sys.executable), env_file=env_file, **kw
    )
    return CrewPlatform(settings, repo, tmp_path / "state")


# 088 R1: needs runs the protocol bridge, which imports a contract fake
CONTRACT = Path(__file__).parent / "fixtures" / "fake_crew_contract.py"
ASK = {
    "commentId": "c-1", "kind": "ask", "subject": "NEW-1 Q1",
    "question": "Ship it?", "owner": ["Mustafa"], "tier": "T2",
}  # fmt: skip


def bridged(tmp_path, monkeypatch, **scenario):
    cp = make(tmp_path, "ok", monkeypatch)
    shutil.copy(CONTRACT, cp.repo_path / "scripts" / "crew" / "crew.py")
    (cp.repo_path / ".fake_crew.json").write_text(json.dumps(scenario))
    return cp


async def test_needs_runs_the_bridge(tmp_path, monkeypatch):
    seen = []
    real = asyncio.create_subprocess_exec

    async def spy(*argv, **kw):
        seen.append(argv)
        return await real(*argv, **kw)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spy)
    cp = bridged(tmp_path, monkeypatch, issues=[
        {"identifier": "NEW-1", "comments": [ASK]}
    ])  # fmt: skip
    doc = await cp.needs("Mustafa")
    assert seen[0][1:] == (
        "-I", str(BRIDGE), "--repo", str(cp.repo_path), "needs",
        "--person", "Mustafa",
    )  # fmt: skip
    (item,) = doc.items
    assert (item.ask_id, item.subject, item.title) == ("c-1", "NEW-1 Q1", None)
    assert "rec" not in item.model_dump()  # 088 R2
    assert doc.next_sitting == "2026-11-17T22:00:00Z"
    assert doc.unread == []


async def test_needs_partial_keeps_unread(tmp_path, monkeypatch):
    cp = bridged(tmp_path, monkeypatch, unread=["the alarms: store unreadable"])
    doc = await cp.needs(None)
    assert doc.unread == ["the alarms: store unreadable"]


async def test_needs_protocol_changed_raises_names(tmp_path, monkeypatch):
    cp = bridged(tmp_path, monkeypatch, missing=["need_asks"])
    with pytest.raises(CrewPlatformError) as exc:
        await cp.needs(None)
    assert exc.value.reason == "protocol changed: need_asks"
    assert exc.value.code == 4
    assert cp.check_sync() == ["need_asks"]


async def test_check_sync_ok(tmp_path, monkeypatch):
    assert bridged(tmp_path, monkeypatch).check_sync() == []


async def test_credential_exit_2_raises_reason(tmp_path, monkeypatch):
    monkeypatch.delenv("SLACK_USER_TOKEN", raising=False)
    with pytest.raises(CrewPlatformError) as exc:
        await bridged(tmp_path, monkeypatch).whoami()
    assert exc.value.reason == "host: credential SLACK_USER_TOKEN"
    assert exc.value.code == 2


async def test_whoami_and_lint(tmp_path, monkeypatch):
    monkeypatch.setenv("SLACK_USER_TOKEN", "xoxp-1")
    cp = bridged(tmp_path, monkeypatch, user_id="U1")
    me = await cp.whoami()
    assert (me.user_id, me.person) == ("U1", "Mustafa")
    assert await cp.lint("ruled NEW-1 Q1: yes (Mustafa, in writing)") == (True, None)


# end 088 R1


# 088 R2: rule runs the bridge's `rule` verb
async def test_rule_runs_the_bridge(tmp_path, monkeypatch):
    seen = []
    real = asyncio.create_subprocess_exec

    async def spy(*argv, **kw):
        seen.append(argv)
        return await real(*argv, **kw)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spy)
    monkeypatch.setenv("SLACK_USER_TOKEN", "xoxp-1")
    cp = bridged(tmp_path, monkeypatch, issues=[
        {"identifier": "NEW-1", "comments": [ASK]}
    ])  # fmt: skip
    res = await cp.rule("c-1", "-1 is fine", subject="NEW-1 Q1")
    assert seen[0][1:] == (
        "-I", str(BRIDGE), "--repo", str(cp.repo_path), "rule", "c-1",
        "--answer=-1 is fine", "--subject=NEW-1 Q1",
    )  # fmt: skip
    assert (res.linear, res.slack, res.reason) == ("ok", "posted", None)
    assert res.ruling == "ruled NEW-1 Q1: -1 is fine (Mustafa, in writing)"
    again = await cp.rule("c-1", "", default=True)  # a rerun: no 2nd write
    assert (again.linear, again.slack, again.reason) == ("skipped", "duplicate", None)
    assert seen[1][-2:] == ("--answer=", "--default")


async def test_rule_exit_2_reason_from_json(tmp_path, monkeypatch):
    cp = make(tmp_path, "rule_credential", monkeypatch)
    cp._bridge_argv = lambda *a: ["scripts/crew/crew.py", *a]  # the fake
    with pytest.raises(CrewPlatformError) as exc:
        await cp.rule("c-1", "yes")
    assert exc.value.reason == "host: credential LINEAR_API_KEY"
    assert exc.value.code == 2


async def test_failure_reason_keeps_stderr_tail_without_keys(tmp_path, monkeypatch):
    cp = make(tmp_path, "stderr", monkeypatch)
    cp._bridge_argv = lambda *a: ["scripts/crew/crew.py", *a]  # the fake
    with pytest.raises(CrewPlatformError) as exc:
        await cp.rule("c-1", "yes")
    reason, *tail = exc.value.reason.splitlines()
    assert reason == "bridge rule: KeyError: 'x'"
    assert len(tail) == 20 and tail[-1] == "leak [key]"
    assert tail[0] == "trace line 11"
    assert "lin-secret" not in exc.value.reason


# end 088 R2


async def test_timeout_kills_and_raises(tmp_path, monkeypatch):
    cp = make(tmp_path, "sleep", monkeypatch)
    cp.timeout_s = 0.3
    with pytest.raises(CrewPlatformError) as exc:
        await cp.run("needs")
    assert "timed out" in exc.value.reason


async def test_rule_refusal_is_result_not_error(tmp_path, monkeypatch):
    cp = make(tmp_path, "refuse", monkeypatch)
    cp._bridge_argv = lambda *a: ["scripts/crew/crew.py", *a]  # 088 R2: the fake
    res = await cp.rule("c-1", "yes")
    assert res.reason == "already ruled"
    assert res.ruling is None


async def test_child_env_has_keys_only_from_resolve(tmp_path, monkeypatch):
    cp = make(tmp_path, "env", monkeypatch)
    _, out, _tail = await cp.run("needs")
    seen = json.loads(out)
    env = seen["env"]
    assert "GH_TOKEN" not in env
    assert env["LINEAR_API_KEY"] == "lin-secret"
    assert env["CREW_STATE_DIR"] == str(tmp_path / "state" / "crew")
    assert set(env) <= {
        "PATH", "HOME", "CREW_STATE_DIR", "LINEAR_API_KEY",
        "SLACK_USER_TOKEN", "CIRCLE_TOKEN", "LC_CTYPE", "__CF_USER_TEXT_ENCODING",
        "JO_CREW_TOKEN_REVIEWER_1",  # crew door keys: the tick's loop bearers
    }  # fmt: skip
    assert env["JO_CREW_TOKEN_REVIEWER_1"] == "loop-door"  # crew door keys
    assert seen["cwd"] == str((tmp_path / "platform").resolve())
