import yaml
from fastapi.testclient import TestClient

from switchboard.app import build
from switchboard.cli import main
from switchboard.config import load_config
from switchboard.core.service import Core
from switchboard.core.store import connect
from switchboard.runtimes.fake import FakeRuntime
from tests.test_worktrees import make_repo


def write_config(tmp_path):
    d = tmp_path / "cfg"
    d.mkdir()
    (d / "switchboard.yaml").write_text(yaml.safe_dump({
        "db_path": str(tmp_path / "sb.db"), "worktree_root": str(tmp_path / "wt"),
        "tailscale_login": "me@example.com"}))
    # M3c security review: an account dir may not hold worktree_root or a
    # repo (laptop read confinement refuses it), so not tmp_path itself.
    (d / "accounts.yaml").write_text(yaml.safe_dump({"accounts": [
        {"alias": "claude-a", "provider": "claude",
         "config_dir": str(tmp_path / "ca")}]}))
    (d / "repos.yaml").write_text(yaml.safe_dump({"repos": [
        {"alias": "app", "path": str(tmp_path / "repo")}]}))
    make_repo(tmp_path / "repo")
    return d


def test_task_add_then_daemon_starts_it(tmp_path, capsys):
    cfg_dir = write_config(tmp_path)
    assert main(["task", "add", "--config", str(cfg_dir), "--repo", "app",
                 "--title", "From CLI", "--queue"]) == 0
    task_id = capsys.readouterr().out.strip()
    fake = FakeRuntime()
    app, manager = build(load_config(cfg_dir), runtimes={"claude": fake})
    fake.callbacks = manager
    with TestClient(app):            # lifespan: recover + first tick
        pass
    core = Core(connect(tmp_path / "sb.db"))
    assert core.get_task(task_id).status == "active"
    assert fake.started[0][1].startswith("# Task: From CLI")


def test_task_add_unknown_repo_exits_2_and_creates_nothing(tmp_path, capsys):
    cfg_dir = write_config(tmp_path)
    assert main(["task", "add", "--config", str(cfg_dir), "--repo", "nope",
                 "--title", "x"]) == 2
    captured = capsys.readouterr()
    assert captured.out == "" and "unknown repo: nope" in captured.err
    assert Core(connect(tmp_path / "sb.db")).list_tasks() == []


def test_task_add_without_queue_stays_inbox_and_daemon_ignores_it(
    tmp_path, capsys
):
    cfg_dir = write_config(tmp_path)
    assert main(["task", "add", "--config", str(cfg_dir), "--repo", "app",
                 "--title", "Parked", "--body", "details"]) == 0
    task_id = capsys.readouterr().out.strip()
    fake = FakeRuntime()
    app, _ = build(load_config(cfg_dir), runtimes={"claude": fake})
    with TestClient(app):
        pass
    task = Core(connect(tmp_path / "sb.db")).get_task(task_id)
    assert task.status != "active" and task.body == "details"
    assert fake.started == []


def test_account_enable_resets_unusable_account(tmp_path, capsys):
    from switchboard.core import capacity

    cfg_dir = write_config(tmp_path)
    core = Core(connect(tmp_path / "sb.db"))
    capacity.sync_accounts(core, load_config(cfg_dir).accounts)
    capacity.mark_unusable(core, "claude-a")
    assert capacity.pick_account(core, "claude") is None
    assert main(["account", "enable", "claude-a", "--config", str(cfg_dir)]) == 0
    assert capacity.pick_account(core, "claude") == "claude-a"
    assert main(["account", "enable", "nope", "--config", str(cfg_dir)]) == 2
    assert "unknown account: nope" in capsys.readouterr().err
