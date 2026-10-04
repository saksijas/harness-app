"""M3c github login: the docs name the one command, keep the by-hand
fallback, and the commands document their exit codes.

Failure modes: the deploy README still sends the operator through the raw
`env GH_CONFIG_DIR=… gh auth login` (or loses it as the fallback); a doc
names a command or flag the CLI does not have; `--help` hides the exit
codes.
"""

from pathlib import Path

import pytest

from switchboard.cli import main

ROOT = Path(__file__).resolve().parents[1]


def test_deploy_readme_and_readme_name_github_login_and_keep_the_fallback() -> None:
    deploy = (ROOT / "deploy" / "README.md").read_text()
    readme = (ROOT / "README.md").read_text()
    for text in (deploy, readme):
        assert "switchboard github login" in text
        assert "github status" in text and "github logout --yes" in text
    assert "switchboard github login --config /etc/switchboard" in deploy
    # The raw command stays as the by-hand fallback, server and laptop.
    assert "--insecure-storage" in deploy and "By hand (the fallback" in deploy
    assert deploy.count("<!-- M3c github login -->") == 2


@pytest.mark.parametrize("cmd", ["login", "status", "logout"])
def test_github_help_lists_exit_codes(cmd, capsys, tmp_path) -> None:
    with pytest.raises(SystemExit) as done:
        main(["github", cmd, "--help"])
    assert done.value.code == 0
    out = capsys.readouterr().out
    assert "exit codes" in out and "--config" in out and "--daemon-user" in out
    if cmd == "login":
        assert "130" in out and "never printed" in out
    if cmd == "logout":
        assert "--yes" in out
