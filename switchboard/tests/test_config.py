from pathlib import Path

import pytest

from switchboard.config import load_config


def write(d: Path, name: str, text: str) -> None:
    (d / name).write_text(text)


def test_load_config(tmp_path: Path) -> None:
    write(tmp_path, "switchboard.yaml", """
db_path: /var/lib/sb/sb.db
worktree_root: /var/lib/sb/worktrees
tailscale_login: me@example.com
max_concurrent_runs: 3
""")
    write(tmp_path, "accounts.yaml", """
accounts:
  - {alias: claude-a, provider: claude, config_dir: /home/sb/.claude-a}
""")
    write(tmp_path, "repos.yaml", """
repos:
  - alias: app
    path: /srv/app
    auto_allow_commands: ["uv run pytest"]
""")
    cfg = load_config(tmp_path)
    assert cfg.settings.max_concurrent_runs == 3
    assert cfg.settings.stall_minutes == 20
    assert cfg.settings.claude_model == "claude-opus-5-5"
    assert cfg.accounts[0].max_runs == 1
    assert cfg.repo("app").default_branch == "main"
    assert cfg.repo("app").auto_allow_commands == ["uv run pytest"]
    with pytest.raises(KeyError):
        cfg.repo("missing")
