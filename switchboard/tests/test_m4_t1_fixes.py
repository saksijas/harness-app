"""M4 Task 1 fixes: review findings on migration 4 / delivery config.

Failure modes pinned here (written before the code, AGENTS.md):
1. `reload_repos` builds its candidate with `model_copy`, which skips the
   model validators: a hand edit adds `validation:` on a server config without
   `delivery.check_worker_cli` and the running daemon takes it (startup would
   refuse it); or the refusal empties/changes the list instead of keeping it;
2. `_set_run_status_tx`/`_set_task_status_tx` on an unknown id update nothing
   yet write a `run.status`/`task.status` event for a row that does not exist;
3. the transaction guards are bare `assert`s, which `python -O` strips: the
   helpers then write outside a transaction;
4. a GitHub owner starting with '-' (an option to `gh`/`git`), an over-long
   owner or name, or a name that is only dots, is accepted;
5. `review.checklist` of '.' or '..' (a directory, the parent), a leading
   './' kept verbatim (two spellings of one path), or a validation `cwd`
   that is `.git` or inside it (hooks, config), is accepted;
6. a relative `delivery.validation_log_dir` (resolved against the daemon's
   cwd) is accepted;
7. a mistyped top-level repo key (`valdation:`) is silently ignored, so the
   operator never learns the checks are off; or the warning prints the
   key's value (it may be a secret).
"""

import logging
import subprocess
import sys
from pathlib import Path

import pytest
from pydantic import ValidationError

from switchboard.config import (
    DeliverySettings,
    RepoConfig,
    ValidationCommand,
    check_worker_rule,
    load_config,
)
from switchboard.core.service import Core, NotFound
from switchboard.core.store import connect

SERVER = (
    "db_path: /x/sb.db\nworktree_root: /x/wt\ntailscale_login: me@x\n"
    "worker_user: sbwork\nworker_cli: /usr/local/bin/worker-cli\n"
)


def _write(d: Path, name: str, text: str) -> None:
    (d / name).write_text(text)


# 1
def test_reload_refuses_validation_without_check_worker_cli_on_a_server(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    repo = tmp_path / "app"
    repo.mkdir()
    _write(tmp_path, "switchboard.yaml", SERVER)
    _write(tmp_path, "accounts.yaml", "accounts: []\n")
    _write(tmp_path, "repos.yaml", f"repos:\n  - {{alias: app, path: {repo}}}\n")
    config = load_config(tmp_path)
    before = list(config.repos)
    _write(
        tmp_path,
        "repos.yaml",
        f"repos:\n  - alias: app\n    path: {repo}\n    validation:\n"
        "      commands:\n        - {name: unit, run: ['true']}\n",
    )
    with caplog.at_level(logging.WARNING, logger="switchboard.config"):
        assert config.reload_repos(force=True) is False
    assert config.repos == before
    assert config.repos[0].validation is None
    assert any("check_worker_cli" in r.getMessage() for r in caplog.records)

    # With the hop configured, the same file is taken.
    _write(
        tmp_path,
        "switchboard.yaml",
        SERVER + "delivery: {check_worker_cli: /usr/local/bin/cw-cli}\n",
    )
    hop = load_config(tmp_path)
    assert hop.repos[0].validation is not None


def test_check_worker_rule_is_a_plain_function(tmp_path: Path) -> None:
    from switchboard.config import Settings

    base = {"db_path": "/x/sb.db", "worktree_root": "/x/wt", "tailscale_login": "me"}
    server = Settings(**base, worker_user="sbwork", worker_cli="/usr/bin/w")
    checks = RepoConfig(
        alias="a", path=tmp_path, validation={"commands": [{"name": "u", "run": ["t"]}]}
    )
    plain = RepoConfig(alias="b", path=tmp_path)
    check_worker_rule(server, [plain])
    check_worker_rule(Settings(**base), [checks])
    with pytest.raises(ValueError, match="check_worker_cli"):
        check_worker_rule(server, [plain, checks])


# 2
def test_status_tx_helpers_raise_not_found_and_write_no_event(tmp_path: Path) -> None:
    core = Core(connect(tmp_path / "db.sqlite"))
    with pytest.raises(NotFound), core.tx():
        core._set_run_status_tx("r_missing", "done")
    with pytest.raises(NotFound), core.tx():
        core._set_task_status_tx("t_missing", "queued")
    assert core.events_for("run", "r_missing") == []
    assert core.events_for("task", "t_missing") == []
    with pytest.raises(NotFound):
        core.set_run_status("r_missing", "done")
    with pytest.raises(NotFound):
        core.set_task_status("t_missing", "done")


# 3
def test_transaction_guards_survive_python_O(tmp_path: Path) -> None:
    script = f"""
from switchboard.core.service import Core
from switchboard.core.store import connect
core = Core(connect({str(tmp_path / "db.sqlite")!r}))
calls = [
    lambda: core._insert_task("t_x", "t", "app", body="", linear_id=None,
        runtime="claude", queued=False, mode="deliver", persona_id=None,
        workflow="deliver"),
    lambda: core._set_run_status_tx("r_x", "done"),
    lambda: core._set_task_status_tx("t_x", "queued"),
    lambda: core._record_message_tx("core_to_user", "telegram", "x"),
]
for call in calls:
    try:
        call()
    except AssertionError as exc:
        if "core.tx()" not in str(exc):
            raise SystemExit(f"wrong guard: {{exc}}")
        continue
    raise SystemExit("guard stripped")
print("ok")
"""
    out = subprocess.run(
        [sys.executable, "-O", "-c", script], capture_output=True, text=True
    )
    assert out.returncode == 0, out.stderr + out.stdout
    assert out.stdout.strip() == "ok"


# 4
@pytest.mark.parametrize(
    "slug",
    ["-a/b", "-/x", "a/...", "a/....", "a" * 40 + "/b", "a/" + "b" * 101, "/b"],
)
def test_github_slug_refusals(tmp_path: Path, slug: str) -> None:
    with pytest.raises(ValidationError, match="github"):
        RepoConfig(alias="a", path=tmp_path, github=slug)


def test_github_slug_accepts(tmp_path: Path) -> None:
    for slug, want in (
        ("a-b/c", "a-b/c"),
        ("a" * 39 + "/" + "b" * 100, "a" * 39 + "/" + "b" * 100),
        ("o/.github", "o/.github"),
        ("o/x.y_z-1.git", "o/x.y_z-1"),
    ):
        assert RepoConfig(alias="a", path=tmp_path, github=slug).github == want


# 5
@pytest.mark.parametrize("bad", [".", "..", "./", "./.."])
def test_checklist_refuses_dot_paths(tmp_path: Path, bad: str) -> None:
    with pytest.raises(ValidationError, match="checklist"):
        RepoConfig(alias="a", path=tmp_path, review={"checklist": bad})


def test_checklist_and_cwd_leading_dot_slash_is_normalised(tmp_path: Path) -> None:
    r = RepoConfig(alias="a", path=tmp_path, review={"checklist": "./docs/c.md"})
    assert r.review.checklist == "docs/c.md"
    assert ValidationCommand(name="u", run=["t"], cwd="./web").cwd == "web"
    assert ValidationCommand(name="u", run=["t"], cwd="./").cwd == "."
    assert ValidationCommand(name="u", run=["t"]).cwd == "."


@pytest.mark.parametrize("bad", [".git", "./.git", ".git/hooks", "a/.git", ".GIT"])
def test_cwd_refuses_git_dir(bad: str) -> None:
    with pytest.raises(ValidationError, match="cwd"):
        ValidationCommand(name="u", run=["t"], cwd=bad)


# 6
def test_validation_log_dir_must_be_absolute() -> None:
    assert DeliverySettings().validation_log_dir is None
    assert DeliverySettings(validation_log_dir="/var/log/sb").validation_log_dir == (
        Path("/var/log/sb")
    )
    with pytest.raises(ValidationError, match="absolute"):
        DeliverySettings(validation_log_dir="logs")


# 7
def test_unknown_repo_keys_warn_once_per_repo_without_values(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    _write(tmp_path, "switchboard.yaml", "db_path: /x/sb.db\nworktree_root: /x/wt\n"
           "tailscale_login: me@x\n")  # fmt: skip
    _write(tmp_path, "accounts.yaml", "accounts: []\n")
    _write(
        tmp_path,
        "repos.yaml",
        "repos:\n"
        "  - {alias: app, path: /srv/app, valdation: hunter2, token: s3cr3t}\n"
        "  - {alias: ok, path: /srv/ok}\n",
    )
    with caplog.at_level(logging.WARNING, logger="switchboard.config"):
        config = load_config(tmp_path)
    ignored = [r.getMessage() for r in caplog.records if "ignor" in r.getMessage()]
    assert len(ignored) == 1
    assert "valdation" in ignored[0] and "token" in ignored[0]
    assert "app" in ignored[0]
    assert "hunter2" not in caplog.text and "s3cr3t" not in caplog.text

    caplog.clear()
    _write(
        tmp_path,
        "repos.yaml",
        "repos:\n  - {alias: app, path: /srv/app, publsh: pw1}\n"
        "  - {alias: ok, path: /srv/ok, reveiw: pw2}\n",
    )
    with caplog.at_level(logging.WARNING, logger="switchboard.config"):
        config.reload_repos(force=True)
    ignored = [r.getMessage() for r in caplog.records if "ignor" in r.getMessage()]
    assert len(ignored) == 2
    assert "publsh" in ignored[0] and "reveiw" in ignored[1]
    assert "pw1" not in caplog.text and "pw2" not in caplog.text
