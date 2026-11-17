"""088 T5: the crew.py adapter, against a fake script."""

import json
import shutil
import sys
from pathlib import Path

import pytest

from switchboard.config import CrewPlatformSettings
from switchboard.core.crew_platform import CrewPlatform, CrewPlatformError

FAKE = Path(__file__).parent / "fixtures" / "fake_platform_crew.py"


def make(tmp_path, mode, monkeypatch, **kw):
    repo = tmp_path / "platform"
    (repo / "scripts" / "crew").mkdir(parents=True)
    shutil.copy(FAKE, repo / "scripts" / "crew" / "crew.py")
    (repo / ".fake_mode").write_text(mode)
    env_file = tmp_path / "keys.env"
    env_file.write_text("LINEAR_API_KEY=lin-secret\n")
    monkeypatch.delenv("LINEAR_API_KEY", raising=False)
    monkeypatch.setenv("GH_TOKEN", "gh-leak")
    settings = CrewPlatformSettings(
        python=Path(sys.executable), env_file=env_file, **kw
    )
    return CrewPlatform(settings, repo, tmp_path / "state")


async def test_needs_parses_items(tmp_path, monkeypatch):
    doc = await make(tmp_path, "ok", monkeypatch).needs("Mustafa")
    assert doc.items[0].ask_id == "c-1"
    assert doc.items[0].rec is not None
    rec = doc.items[0].rec
    assert (rec.loop, rec.answer) == ("michael-planner", "yes")
    assert doc.next_sitting == "2026-11-17T14:00:00Z"
    assert doc.unread == []


async def test_needs_partial_keeps_unread(tmp_path, monkeypatch):
    doc = await make(tmp_path, "partial", monkeypatch).needs(None)
    assert doc.unread == ["the alarms: store unreadable"]
    assert len(doc.items) == 1


async def test_credential_exit_2_raises_reason(tmp_path, monkeypatch):
    with pytest.raises(CrewPlatformError) as exc:
        await make(tmp_path, "credential", monkeypatch).needs(None)
    assert exc.value.reason == "host: credential SLACK_USER_TOKEN"
    assert exc.value.code == 2


async def test_rule_exit_2_reason_from_json(tmp_path, monkeypatch):
    with pytest.raises(CrewPlatformError) as exc:
        await make(tmp_path, "rule_credential", monkeypatch).rule(
            "c-1", "yes", "in-writing"
        )
    assert exc.value.reason == "host: credential LINEAR_API_KEY"
    assert exc.value.code == 2


async def test_timeout_kills_and_raises(tmp_path, monkeypatch):
    cp = make(tmp_path, "sleep", monkeypatch)
    cp.timeout_s = 0.3
    with pytest.raises(CrewPlatformError) as exc:
        await cp.run("needs")
    assert "timed out" in exc.value.reason


async def test_rule_refusal_is_result_not_error(tmp_path, monkeypatch):
    res = await make(tmp_path, "refuse", monkeypatch).rule("c-1", "yes", "in-writing")
    assert res.reason == "already ruled"
    assert res.ruling is None


async def test_child_env_has_keys_only_from_resolve(tmp_path, monkeypatch):
    cp = make(tmp_path, "env", monkeypatch)
    _, out = await cp.run("needs")
    seen = json.loads(out)
    env = seen["env"]
    assert "GH_TOKEN" not in env
    assert env["LINEAR_API_KEY"] == "lin-secret"
    assert env["CREW_STATE_DIR"] == str(tmp_path / "state" / "crew")
    assert set(env) <= {
        "PATH", "HOME", "CREW_STATE_DIR", "LINEAR_API_KEY",
        "SLACK_USER_TOKEN", "CIRCLE_TOKEN", "LC_CTYPE", "__CF_USER_TEXT_ENCODING",
    }  # fmt: skip
    assert seen["cwd"] == str((tmp_path / "platform").resolve())
