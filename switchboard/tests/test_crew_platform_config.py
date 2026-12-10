# 088 T4
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from switchboard import doctor
from switchboard.config import CrewPlatformSettings, Settings
from switchboard.core import crew_platform_keys as keys
from switchboard.runtimes import env


def _on(**kw):
    base = {"enabled": True, "repo": "platform", "person": "m"}
    return CrewPlatformSettings(**{**base, **kw})


def test_enabled_needs_repo_and_person():
    with pytest.raises(ValidationError, match=r"crew_platform\.repo"):
        CrewPlatformSettings(enabled=True, person="m")
    with pytest.raises(ValidationError, match=r"crew_platform\.person"):
        CrewPlatformSettings(enabled=True, repo="platform")
    with pytest.raises(ValidationError, match=r"crew_platform\.env_file"):
        _on(env_file=Path("rel/env"))


def test_unknown_loop_role_refused():
    with pytest.raises(ValidationError, match="loops"):
        _on(loops={"janitor": {"count": 1}})
    assert _on(loops={"builder": {"count": 2}}).loops["builder"].count == 2


def test_env_wins_over_file(tmp_path):
    f = tmp_path / "e"
    f.write_text("LINEAR_API_KEY=from-file\n")
    k = keys.resolve(_on(env_file=f), {"LINEAR_API_KEY": "from-env"})
    assert k.values["LINEAR_API_KEY"] == "from-env"
    assert k.sources["LINEAR_API_KEY"] == "env"


def test_file_fills_missing(tmp_path):
    f = tmp_path / "e"
    f.write_text("# c\nexport SLACK_USER_TOKEN=xoxp-secret\nCIRCLE_TOKEN='q'\n")
    k = keys.resolve(_on(env_file=f), {})
    assert k.sources["SLACK_USER_TOKEN"] == "env_file"
    assert k.values["SLACK_USER_TOKEN"] == "xoxp-secret"
    assert k.values["CIRCLE_TOKEN"] == "q"


# crew door keys: crew's door bearers ride along with the other keys. Ways it
# can fail: JO_CREW_TOKEN or a JO_CREW_TOKEN_<LOOP> in the env file (or the
# daemon env) is dropped, so crew's tick and loops say "no JO_CREW_TOKEN on
# this host"; CIRCLECI_TOKEN (the name crew also reads) is dropped; a name
# that only starts like a bearer, or any other variable, leaks through.
def test_door_bearers_and_circleci_pass(tmp_path):
    f = tmp_path / "e"
    f.write_text(
        "JO_CREW_TOKEN_REVIEWER_1=loop-file\nCIRCLECI_TOKEN=cc\n"
        "JO_CREW_TOKENX=no\nOTHER=no\n"
    )
    k = keys.resolve(
        _on(env_file=f),
        {"JO_CREW_TOKEN": "door", "JO_CREW_TOKEN_B2": "loop-env", "HOME": "/h"},
    )
    assert k.values == {
        "JO_CREW_TOKEN": "door",
        "JO_CREW_TOKEN_B2": "loop-env",
        "JO_CREW_TOKEN_REVIEWER_1": "loop-file",
        "CIRCLECI_TOKEN": "cc",
    }
    assert k.sources["JO_CREW_TOKEN"] == "env"
    assert k.sources["JO_CREW_TOKEN_REVIEWER_1"] == "env_file"
    assert keys.loop_bearer("reviewer-1") == "JO_CREW_TOKEN_REVIEWER_1"
    assert keys.loop_bearer("b2") == "JO_CREW_TOKEN_B2"


def test_missing_reported():
    k = keys.resolve(_on(), {})
    assert set(k.sources) == set(keys.KEYS)
    assert all(v == "missing" for v in k.sources.values())
    assert k.values == {}


def test_slack_token_scrubbed():
    assert env.is_scrubbed("SLACK_USER_TOKEN")
    assert env.is_scrubbed("SLACK_BOT_TOKEN")


def _config(tmp_path, settings, with_script=True):
    repo = tmp_path / "platform"
    (repo / "scripts/crew").mkdir(parents=True, exist_ok=True)
    if with_script:
        (repo / "scripts/crew/crew.py").write_text("")
    return SimpleNamespace(
        settings=SimpleNamespace(crew_platform=settings),
        repos=[SimpleNamespace(alias="platform", path=repo)],
    )


def test_doctor_off(tmp_path):
    (c,) = doctor.crew_platform_checks(_config(tmp_path, CrewPlatformSettings()))
    assert c.ok and "off" in c.detail


def test_doctor_reports_sources_not_values(tmp_path, monkeypatch):
    monkeypatch.setenv("LINEAR_API_KEY", "lin-secret-value")
    monkeypatch.delenv("SLACK_USER_TOKEN", raising=False)
    f = tmp_path / "e"
    f.write_text("SLACK_USER_TOKEN=xoxp-token-text\n")
    s = _on(env_file=f, python=Path(sys.executable), loops={"builder": {"count": 1}})
    checks = doctor.crew_platform_checks(_config(tmp_path, s))
    text = "\n".join(c.detail for c in checks)
    assert "env_file" in text and "env" in text and "missing" in text
    assert "xoxp-token-text" not in text and "lin-secret-value" not in text
    assert any(c.warn and "loops run as you" in c.detail for c in checks)


def test_doctor_bad_repo_and_script(tmp_path):
    s = _on(repo="nope")
    assert not doctor.crew_platform_checks(_config(tmp_path, s))[0].ok
    s = _on()
    cs = doctor.crew_platform_checks(_config(tmp_path, s, with_script=False))
    assert any(not c.ok and "crew.py" in c.detail for c in cs)


def test_settings_mounts_crew_platform():
    assert "crew_platform" in Settings.model_fields


def _clean_keys(monkeypatch):
    for k in keys.KEYS:
        monkeypatch.delenv(k, raising=False)


def test_doctor_optional_keys_ok_when_loops_off(tmp_path, monkeypatch):
    _clean_keys(monkeypatch)
    monkeypatch.setenv("LINEAR_API_KEY", "a")
    monkeypatch.setenv("SLACK_USER_TOKEN", "b")
    s = _on(python=Path(sys.executable))
    by = {c.name: c for c in doctor.crew_platform_checks(_config(tmp_path, s))}
    for k in ("CIRCLE_TOKEN", "E2E_EMAIL", "E2E_PASSWORD", "JO_CREW_TOKEN"):
        assert by[f"crew_platform {k}"].ok
        assert "loops off" in by[f"crew_platform {k}"].detail


def test_doctor_missing_required_or_loops_on_fails(tmp_path, monkeypatch):
    _clean_keys(monkeypatch)
    monkeypatch.setenv("LINEAR_API_KEY", "a")
    s = _on(python=Path(sys.executable))
    by = {c.name: c for c in doctor.crew_platform_checks(_config(tmp_path, s))}
    assert not by["crew_platform SLACK_USER_TOKEN"].ok
    monkeypatch.setenv("SLACK_USER_TOKEN", "b")
    s = _on(python=Path(sys.executable), loops={"builder": {"count": 1}})
    by = {c.name: c for c in doctor.crew_platform_checks(_config(tmp_path, s))}
    assert not by["crew_platform CIRCLE_TOKEN"].ok
    assert not by["crew_platform JO_CREW_TOKEN"].ok  # crew door keys
    assert by["crew lane"].warn


# crew door keys: CircleCI under either name; each loop's own bearer, or a
# WARN naming the loops that fall back to JO_CREW_TOKEN.
def test_doctor_circleci_name_and_loop_bearers(tmp_path, monkeypatch):
    _clean_keys(monkeypatch)
    for k in ("LINEAR_API_KEY", "SLACK_USER_TOKEN", "E2E_EMAIL", "E2E_PASSWORD"):
        monkeypatch.setenv(k, "a")
    monkeypatch.setenv("CIRCLECI_TOKEN", "c")
    monkeypatch.setenv("JO_CREW_TOKEN", "d")
    monkeypatch.setenv("JO_CREW_TOKEN_REVIEWER_1", "r1")
    monkeypatch.delenv("JO_CREW_TOKEN_REVIEWER_2", raising=False)
    s = _on(python=Path(sys.executable), loops={"reviewer": {"count": 2}})
    by = {c.name: c for c in doctor.crew_platform_checks(_config(tmp_path, s))}
    assert by["crew_platform CIRCLE_TOKEN"].ok
    assert "CIRCLECI_TOKEN" in by["crew_platform CIRCLE_TOKEN"].detail
    bearers = by["crew_platform loop bearers"]
    assert bearers.ok and bearers.warn
    assert "reviewer-2" in bearers.detail and "reviewer-1" not in bearers.detail
    assert "d" not in bearers.detail.split()  # names, never values
    monkeypatch.setenv("JO_CREW_TOKEN_REVIEWER_2", "r2")
    by = {c.name: c for c in doctor.crew_platform_checks(_config(tmp_path, s))}
    assert not by["crew_platform loop bearers"].warn


# end 088 T4


# 088 R3: crew's own scheduled tick on this host double-launches with ours.
# Ways it can fail: a plist or cron line running `crew ... agent --tick` is
# missed (two actuators launch the same loop), an unrelated job or a
# commented line warns, or an unreadable crontab fails the doctor.
def test_crew_own_tick_scheduled(tmp_path):
    agents = tmp_path / "Library" / "LaunchAgents"
    agents.mkdir(parents=True)
    (agents / "other.plist").write_text("<string>backup</string>")
    assert doctor.crew_tick_scheduled(tmp_path, lambda: "") == []
    cron = (
        "# */5 * * * * python3 -I scripts/crew/crew.py agent --tick --apply\n"
        "0 * * * * /usr/bin/true\n"
    )
    assert doctor.crew_tick_scheduled(tmp_path, lambda: cron) == []
    (agents / "xyz.crew.tick.plist").write_text(
        "<array><string>python3</string><string>scripts/crew/crew.py</string>"
        "<string>agent</string><string>--tick</string><string>--apply</string>"
        "</array>"
    )
    cron += "*/5 * * * * cd /p && pnpm crew agent --tick --apply >> log 2>&1\n"
    found = doctor.crew_tick_scheduled(tmp_path, lambda: cron)
    assert found == [str(agents / "xyz.crew.tick.plist"), "crontab"]
    assert doctor.crew_tick_scheduled(tmp_path / "nope", lambda: None) == []


# 088 R1
CONTRACT = Path(__file__).parent / "fixtures" / "fake_crew_contract.py"


def test_doctor_names_missing_crew_names(tmp_path):
    s = _on(python=Path(sys.executable))
    config = _config(tmp_path, s)
    script = tmp_path / "platform" / "scripts/crew/crew.py"
    script.write_bytes(CONTRACT.read_bytes())
    by = {c.name: c for c in doctor.crew_platform_checks(config)}
    assert by["crew_platform protocol"].ok
    (tmp_path / "platform" / ".fake_crew.json").write_text(
        '{"missing": ["lint_line", "open_asks"]}'
    )
    by = {c.name: c for c in doctor.crew_platform_checks(config)}
    c = by["crew_platform protocol"]
    assert not c.ok
    assert "protocol changed: lint_line, open_asks" in c.detail


# end 088 R1
