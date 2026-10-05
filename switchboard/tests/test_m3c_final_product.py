"""M3c final review: product fixes.

Ways it can fail, written down before the code:

1. The dashboard shows the stored health detail next to the fix line. The
   detail carries the monitor's own fix command and is cut at 300
   characters, so a long `--config` path is cut inside the second command:
   the operator copies half a command. Expected: the API's `health_detail`
   never carries a `fix:` command (the whole command is in `fix`).
2. An account removed from accounts.yaml is still listed by the API, with
   "needs login" and a login command that refuses the alias (it is not
   configured). Expected: the API lists configured accounts only, like
   `switchboard account list`.
3. A missing default `<config dir>/repos.yaml` crashes every command (and
   the daemon) with a traceback. Expected: an empty repo list, logged once
   (not again on every reload tick); the file is picked up when it appears.
   An explicit `repos_file` that is missing stays an empty list.
4. `switchboard repo add owner/name --alias other` registers a repo that is
   already registered under another alias (only the API checked it), and a
   CLI add racing an API add of the same repo under two aliases registers it
   twice. Expected: `add_repo` checks the slug under the registry lock:
   exit 1 / a conflict, nothing cloned or written.
5. The waiting note says "enable one with `switchboard account enable`"
   without an alias or `--config` (the printed command fails), names the
   problems in words `account list` does not use, and selection there and
   in a run's move uses the default 90% instead of `usage_skip_percent`.
   Expected: a runnable command naming the alias and `--config`, the
   account_status labels, and the configured percentage.
6. `switchboard account list` (or any account command) prints a traceback
   when the database cannot be opened (wrong user). Expected: one line
   saying so and exit 2, as the help says.
7. `doctor --canary` in server mode silently does nothing. Expected: a note
   on stderr that the canary is laptop-only.
8. `switchboard --help` lists `serve` and `task` without a word.
9. doctor's `repos file` check ignores the owner: a repo list owned by
   another user (root, or a worker) passes, although only its owner may
   write it and `repo add` must be able to. Expected: FAIL naming the owner
   and the fix.
"""

import asyncio
import json
import logging
import os
import stat as stat_module
from pathlib import Path

import pytest
import yaml
from fastapi import FastAPI
from fastapi.testclient import TestClient

from switchboard import doctor
from switchboard.cli import main
from switchboard.config import AccountConfig, load_config
from switchboard.core import account_state as st
from switchboard.core import capacity
from switchboard.core.repo_registry import RepoError, add_repo
from switchboard.core.runs import RunManager
from switchboard.core.service import Core
from switchboard.core.store import connect
from switchboard.orchestrator.tools import OrchestratorTools
from switchboard.runtimes.fake import FakeRuntime
from switchboard.web.api import api_router
from tests.test_repo_registry import auth_for, world
from tests.workflow_fixtures import user_wake_context

H = {"Tailscale-User-Login": "me@example.com"}
HINT = "/very/long/config/directory/that/the/operator/chose"


def api(core, config, **kw):
    capacity.sync_accounts(core, config.accounts)
    app = FastAPI()
    manager = RunManager(core, config, {"claude": FakeRuntime()})
    app.include_router(api_router(manager, **kw), prefix="/api")
    return TestClient(app)


def accounts_by_alias(client):
    body = client.get("/api/accounts", headers=H).json()
    return {a["alias"]: a for a in body["accounts"]}


# 1. health detail without the fix command ---------------------------------------


def test_api_health_detail_never_carries_a_fix_command(core, config):
    c = api(core, config, config_hint=HINT)
    drift = (
        "the login changed since it was verified; fix: if this is still your "
        f"account run switchboard account check claude-a --accept-login --config "
        f"{HINT}, else fix: switchboard account login claude-a --config {HINT}"
    )[:300]
    st.record_health(core, "claude-a", "drift", drift)
    st.record_health(core, "claude-b", "duplicate", "same login as claude-a; fix: x")
    rows = accounts_by_alias(c)
    a, b = rows["claude-a"], rows["claude-b"]
    assert a["health_detail"] == "the login changed since it was verified"
    assert a["fix"] == f"switchboard account check claude-a --config {HINT}"
    # Which alias a duplicate matches stays visible; its command does not.
    assert b["health_detail"] == "same login as claude-a"
    assert "fix:" not in json.dumps(rows)


def test_api_health_detail_without_a_command_is_unchanged(core, config):
    c = api(core, config)
    st.record_health(core, "claude-a", "error", "claude auth status timed out")
    st.record_health(core, "claude-b", "error", "fix: only a command")
    rows = accounts_by_alias(c)
    assert rows["claude-a"]["health_detail"] == "claude auth status timed out"
    assert rows["claude-b"]["health_detail"] is None


# 2. removed accounts ------------------------------------------------------------


def test_api_lists_configured_accounts_only_like_the_cli(core, config, tmp_path):
    gone = AccountConfig(alias="claude-z", provider="claude", config_dir=tmp_path)
    capacity.sync_accounts(core, [*config.accounts, gone])
    c = api(core, config)  # syncs config.accounts: claude-z is "not in config"
    assert sorted(accounts_by_alias(c)) == ["claude-a", "claude-b"]
    # The CLI, on the same rows, agrees.
    assert [a.alias for a in core.list_accounts()] == [
        "claude-a",
        "claude-b",
        "claude-z",
    ]


# 3. missing default repos.yaml --------------------------------------------------


def _bare_config_dir(tmp_path: Path) -> Path:
    cfg = tmp_path / "cfg"
    cfg.mkdir()
    settings = {
        "db_path": str(tmp_path / "state" / "sb.db"),
        "worktree_root": str(tmp_path / "wt"),
        "tailscale_login": "me@example.com",
        "dashboard_dir": str(tmp_path / "no-dashboard"),
    }
    (cfg / "switchboard.yaml").write_text(yaml.safe_dump(settings))
    (cfg / "accounts.yaml").write_text("accounts: []\n")
    return cfg


def test_a_missing_default_repos_file_is_an_empty_list_logged_once(
    tmp_path, caplog, capsys
):
    cfg = _bare_config_dir(tmp_path)
    caplog.set_level(logging.WARNING)
    config = load_config(cfg)
    assert config.repos == [] and config.repos_path == cfg / "repos.yaml"
    said = [r for r in caplog.records if "repos.yaml" in r.getMessage()]
    assert len(said) == 1 and "empty" in said[0].getMessage()
    caplog.clear()
    # The tick's reload does not say it again while the file stays missing.
    assert config.reload_repos() is False
    assert config.reload_repos() is False
    assert not [r for r in caplog.records if "repos.yaml" in r.getMessage()]
    # Every command works.
    assert main(["repo", "list", "--config", str(cfg)]) == 0
    assert main(["codex-trust", "--config", str(cfg)]) == 0
    capsys.readouterr()
    # The file appears: the next reload takes it.
    (tmp_path / "r").mkdir()
    (cfg / "repos.yaml").write_text(
        yaml.safe_dump({"repos": [{"alias": "r", "path": str(tmp_path / "r")}]})
    )
    assert config.reload_repos() is True
    assert [r.alias for r in config.repos] == ["r"]


def test_an_explicit_missing_repos_file_stays_an_empty_list(tmp_path):
    cfg = _bare_config_dir(tmp_path)
    text = yaml.safe_load((cfg / "switchboard.yaml").read_text())
    text["repos_file"] = str(tmp_path / "state" / "repos.yaml")
    (cfg / "switchboard.yaml").write_text(yaml.safe_dump(text))
    (cfg / "repos.yaml").write_text("repos: [{alias: x, path: /nope}]\n")
    config = load_config(cfg)
    assert config.repos == [] and config.repos_path == tmp_path / "state" / "repos.yaml"


# 4. the same repo under a second alias -----------------------------------------


def test_cli_repo_add_refuses_a_registered_repo_under_another_alias(
    tmp_path, monkeypatch, capsys
):
    _config, cfg = world(tmp_path, monkeypatch)
    assert main(["repo", "add", "octo/app", "--config", str(cfg)]) == 0
    before = (cfg / "repos.yaml").read_bytes()
    capsys.readouterr()
    code = main(["repo", "add", "octo/app", "--alias", "other", "--config", str(cfg)])
    err = capsys.readouterr().err
    assert code == 1
    assert "octo/app is already registered (as 'app')" in err, err
    assert (cfg / "repos.yaml").read_bytes() == before
    assert sorted(p.name for p in (tmp_path / "repos").iterdir()) == ["app"]


async def test_two_adds_of_one_repo_under_two_aliases_register_it_once(
    tmp_path, monkeypatch
):
    """A CLI add and an API add at once: both go through add_repo, which
    serializes on the registry flock; the second sees the first's repo.added."""
    config, cfg = world(tmp_path, monkeypatch)
    core = Core(connect(tmp_path / "state" / "sb.db"))
    results = await asyncio.gather(
        add_repo(config, auth_for(tmp_path), "octo/app", alias="one", core=core),
        add_repo(config, auth_for(tmp_path), "Octo/App", alias="two", core=core),
        return_exceptions=True,
    )
    refused = [r for r in results if isinstance(r, RepoError)]
    assert len(refused) == 1 and refused[0].conflict, results
    assert "already registered" in str(refused[0])
    on_disk = yaml.safe_load((cfg / "repos.yaml").read_text())["repos"]
    assert len(on_disk) == 1
    assert len([p for p in (tmp_path / "repos").iterdir()]) == 1


# 5. the waiting note -------------------------------------------------------------


def _all_off(core, config):
    capacity.sync_accounts(core, config.accounts)
    st.set_disabled(core, "claude-b", True, "operator")
    st.record_health(core, "claude-a", "drift", "changed; fix: something")


def test_waiting_note_names_the_alias_config_and_status_labels(core, config):
    _all_off(core, config)
    note = capacity.waiting_note(core, "claude", config_hint=HINT)
    # The prefixes earlier tests and the dashboard rely on.
    assert note.startswith("queued: waiting for a usable account; every claude")
    assert "disabled, logged out" in note
    # account_status's labels, and a command that runs as printed.
    assert "claude-a: login changed" in note and "claude-b: disabled" in note
    assert f"`switchboard account enable claude-b --config {HINT}`" in note
    assert f"`switchboard account list --config {HINT}`" in note
    assert len(note) <= capacity.NOTE_MAX
    bare = capacity.waiting_note(core, "claude")
    assert "`switchboard account enable claude-b`" in bare and "--config" not in bare


def test_without_a_disabled_account_the_note_gives_the_first_fix(core, config):
    capacity.sync_accounts(core, config.accounts)
    for alias in ("claude-a", "claude-b"):
        st.record_health(core, alias, "duplicate", "same login; fix: x")
    note = capacity.waiting_note(core, "claude", config_hint=HINT)
    assert "claude-a: duplicate login" in note
    assert f"`switchboard account login claude-a --config {HINT}`" in note


def test_waiting_note_and_a_move_use_usage_skip_percent(core, config, monkeypatch):
    capacity.sync_accounts(core, config.accounts)
    seen: list[int] = []
    real = capacity.select_account

    def spy(*a, **kw):
        seen.append(kw.get("skip_percent", 90))
        return real(*a, **kw)

    monkeypatch.setattr(capacity, "select_account", spy)
    st.set_disabled(core, "claude-a", True)
    st.set_disabled(core, "claude-b", True)
    capacity.waiting_note(core, "claude", skip_percent=70)
    assert seen == [70]
    st.set_disabled(core, "claude-b", False)
    task = core.create_task("T", "app")
    run = core.create_run(task.id, "claude", "build", "claude-a", "/wt", "b")
    run = core.set_run_status(run.id, "running")
    moved = core.switch_run_account(
        run.id,
        "claude-b",
        session_id=None,
        mode="handoff",
        reason="rate_limit",
        expected=run,
        skip_percent=70,
    )
    assert moved is not None and moved.account == "claude-b"
    assert seen == [70, 70]


def test_api_and_orchestrator_waiting_notes_carry_the_config(harness, tmp_path):
    config = harness.manager.config
    config._remember_dir(tmp_path / "cfg", None)
    config.settings.usage_skip_percent = 70
    _all_off(harness.core, config)
    c = api(harness.core, config, config_hint=str(tmp_path / "cfg"))
    r = c.post(
        "/api/tasks", headers=H, json={"title": "T", "repo": "app", "start": True}
    )
    assert r.status_code == 201, r.text
    api_note = r.json()["note"]
    assert f"--config {tmp_path / 'cfg'}" in api_note

    async def send(_text: str) -> None:
        return None

    # M4 final security review (I2), a deliberate change: a user-message wake.
    tools = OrchestratorTools(harness.manager, send, wake=user_wake_context())
    result = asyncio.run(
        tools.create_task({"title": "U", "body": "", "repo": "app", "start": True})
    )
    tool_note = json.loads(result["content"][0]["text"])["note"]
    assert tool_note == api_note


# 6. account commands on an unreadable database -----------------------------------


def test_account_list_on_an_unreadable_database_exits_2(tmp_path, capsys):
    cfg = _bare_config_dir(tmp_path)
    (tmp_path / "state").mkdir()
    db = tmp_path / "state" / "sb.db"
    db.write_bytes(b"")
    db.chmod(0)
    try:
        code = main(["account", "list", "--config", str(cfg)])
    finally:
        db.chmod(0o600)
    err = capsys.readouterr().err
    assert code == 2
    assert "cannot open the database" in err and str(db) in err
    assert "Traceback" not in err


def test_account_help_names_the_database_exit_code(capsys):
    for name in ("list", "check", "login", "disable", "enable"):
        with pytest.raises(SystemExit):
            main(["account", name, "--help"])
        out = capsys.readouterr().out
        assert "the database cannot be opened" in out, name


# 7. --canary in server mode --------------------------------------------------------


def test_canary_in_server_mode_says_it_did_not_run(tmp_path, monkeypatch, capsys):
    cfg = _bare_config_dir(tmp_path)
    text = yaml.safe_load((cfg / "switchboard.yaml").read_text())
    text |= {"worker_user": "sbworker", "worker_cli": "/usr/bin/true"}
    (cfg / "switchboard.yaml").write_text(yaml.safe_dump(text))
    monkeypatch.setattr(doctor, "run_checks", lambda *a, **k: [])

    async def never(*_a, **_k):
        raise AssertionError("the canary ran in server mode")

    monkeypatch.setattr(doctor, "home_canary", never)
    assert main(["doctor", "--config", str(cfg), "--canary"]) == 0
    err = capsys.readouterr().err
    assert "--canary" in err and "laptop mode only" in err


# 8. help text ----------------------------------------------------------------------


def test_serve_and_task_have_help(capsys):
    with pytest.raises(SystemExit):
        main(["--help"])
    out = capsys.readouterr().out
    lines = {ln.split()[0]: ln for ln in out.splitlines() if ln.startswith("    ")}
    assert len(lines["serve"].split()) > 1, out
    assert len(lines["task"].split()) > 1, out
    with pytest.raises(SystemExit):
        main(["task", "--help"])
    assert "add" in capsys.readouterr().out


# 9. repos file owner ---------------------------------------------------------------


def _with_repos_file(tmp_path, monkeypatch):
    state = tmp_path / "var"
    state.mkdir(mode=0o700)
    repos_file = state / "repos.yaml"
    repos_file.write_text("repos: []\n")
    repos_file.chmod(0o600)
    config, _cfg = world(tmp_path, monkeypatch, repos_file=str(repos_file))
    return config, repos_file


def test_repos_file_owned_by_someone_else_fails(tmp_path, monkeypatch):
    config, repos_file = _with_repos_file(tmp_path, monkeypatch)
    me = os.getuid()
    assert doctor.repos_file_check(config, owner_uid=me).ok
    check = doctor.repos_file_check(config, owner_uid=me + 4242)
    assert not check.ok
    assert f"{repos_file} is owned by uid {me}" in check.detail, check.detail
    assert "fix: chown <daemon user>" in check.detail


def test_doctor_checks_the_repos_file_owner_as_the_daemon_user(tmp_path, monkeypatch):
    config, repos_file = _with_repos_file(tmp_path, monkeypatch)
    me = os.getuid()
    # Laptop mode: the daemon is you.
    laptop = {c.name: c for c in doctor.run_checks(config, {}, lambda argv: _ok())}
    assert laptop["repos file"].ok, laptop["repos file"].detail
    # Server mode: the daemon user must own it.
    config.settings.worker_user = "sbworker"
    config.settings.worker_cli = Path("/usr/bin/true")
    uids = {"switchboard": me + 1, "sbworker": me + 2}
    server = {
        c.name: c
        for c in doctor.run_checks(
            config, {}, lambda argv: _ok(), uid_of=lambda u: uids[u]
        )
    }
    assert not server["repos file"].ok
    assert "owned by uid" in server["repos file"].detail
    assert stat_module.S_IMODE(repos_file.stat().st_mode) == 0o600  # untouched


def _ok():
    return doctor.CommandResult(1, "", "")
