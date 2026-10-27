import pytest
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


# M3c Task 9: repo add / repo list
def test_repo_add_and_list_via_the_cli(tmp_path, monkeypatch, capsys):
    from tests.test_repo_registry import world

    _, cfg = world(tmp_path, monkeypatch)
    assert main(["repo", "add", "octo/app", "--config", str(cfg)]) == 0
    out = capsys.readouterr().out
    assert "registered app" in out and "as root:" not in out
    assert main(["repo", "list", "--config", str(cfg)]) == 0
    out = capsys.readouterr().out
    assert "app" in out and "main" in out and str(tmp_path / "repos" / "app") in out
    # The M3b `repo setup` still works on the new repo.
    assert main(["repo", "setup", "app", "--config", str(cfg)]) == 0
    # A second add is refused with a readable reason and exit 1.
    assert main(["repo", "add", "octo/app", "--config", str(cfg)]) == 1
    assert "already registered" in capsys.readouterr().err


def test_repo_add_in_server_mode_prints_the_root_steps(tmp_path, monkeypatch, capsys):
    from tests.test_repo_registry import server, world

    _, cfg = world(tmp_path, monkeypatch, **server(tmp_path))
    argv = ["repo", "add", "octo/app", "--alias", "web", "--config", str(cfg)]
    assert main(argv) == 0
    out = capsys.readouterr().out
    assert "as root:" in out
    assert f"chattr +i {tmp_path / 'repos' / 'web'}/.git/config" in out


def test_repo_add_without_github_set_up_explains_the_fix(tmp_path, monkeypatch, capsys):
    from tests.test_repo_registry import world

    _, cfg = world(tmp_path, monkeypatch)
    text = (cfg / "switchboard.yaml").read_text()
    (cfg / "switchboard.yaml").write_text(
        "\n".join(ln for ln in text.splitlines() if not ln.startswith("gh_config_dir"))
    )
    assert main(["repo", "add", "octo/app", "--config", str(cfg)]) == 2
    err = capsys.readouterr().err
    assert "gh_config_dir" in err and "fix:" in err
    assert list((tmp_path / "repos").iterdir()) == []


# M4 final product: `task add --mode deliver` made a plain task in deliver
# mode (a manual builder); it is refused, and nothing is written.
def with_github(cfg_dir, tmp_path):
    """The repo with its GitHub slug (a composed task needs one)."""
    (cfg_dir / "repos.yaml").write_text(yaml.safe_dump({"repos": [
        {"alias": "app", "path": str(tmp_path / "repo"), "github": "octo/app"}]}))
    return cfg_dir


# 031 Task 14: `--mode deliver` was refused (Deliver's admission needed the
# daemon); it now admits a composed task, its compose.resume wake due.
def test_task_add_mode_deliver_admits_a_composed_task_with_a_wake_due(
    tmp_path, capsys
):
    from switchboard.compose.wakes import DUE_EVENT
    from switchboard.workflow import records

    cfg_dir = with_github(write_config(tmp_path), tmp_path)
    argv = ["task", "add", "--config", str(cfg_dir), "--repo", "app",
            "--title", "Ship it", "--body", "Add GET /health",
            "--mode", "deliver"]  # fmt: skip
    assert main(argv) == 0
    task_id = capsys.readouterr().out.strip()
    core = Core(connect(tmp_path / "sb.db"))
    task = core.get_task(task_id)
    assert (task.workflow, task.started_by) == ("composed", "operator")
    assert records.workflow_for_task(core, task_id).kind == "composed"
    kinds = [e["kind"] for e in core.events_for("task", task_id)]
    assert DUE_EVENT in kinds


def test_task_add_mode_deliver_with_compose_off_is_refused_and_creates_nothing(
    tmp_path, capsys
):
    cfg_dir = with_github(write_config(tmp_path), tmp_path)
    cfg = yaml.safe_load((cfg_dir / "switchboard.yaml").read_text())
    cfg["compose"] = {"enabled": False}
    (cfg_dir / "switchboard.yaml").write_text(yaml.safe_dump(cfg))
    argv = ["task", "add", "--config", str(cfg_dir), "--repo", "app",
            "--title", "Ship it", "--mode", "deliver"]  # fmt: skip
    assert main(argv) == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "compose is off" in captured.err
    assert Core(connect(tmp_path / "sb.db")).list_tasks() == []


def test_task_add_help_says_deliver_is_a_composed_task(capsys):
    with pytest.raises(SystemExit):
        main(["task", "add", "--help"])
    out = " ".join(capsys.readouterr().out.split())
    assert "deliver: a composed task the orchestrator builds" in out


def test_repo_add_hostile_slug_exits_1(tmp_path, monkeypatch, capsys):
    from tests.test_repo_registry import world

    _, cfg = world(tmp_path, monkeypatch)
    assert main(["repo", "add", "../x", "--config", str(cfg)]) == 1
    assert "owner/name" in capsys.readouterr().err
