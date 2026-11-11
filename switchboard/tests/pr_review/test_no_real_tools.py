"""077 F1: under pytest no test reaches the real gh, claude, codex or
`security` (the Keychain) unless it replaces the seam itself. The guard is
the autouse fixture `real_tool_guard` in tests/conftest.py: a refused call
raises RealToolCalled, and the test fails at teardown even when the code
under test swallowed the exception."""

import contextlib
import subprocess
from pathlib import Path

import pytest

from switchboard.config import Config
from switchboard.pr_review import github, secrets, sessions
from switchboard.pr_review.config import SecretRef
from tests.conftest import RealToolCalled


def test_the_gh_runner_fails_closed(real_tool_guard) -> None:
    with pytest.raises(RealToolCalled):
        github.GH_RUNNER(["api", "user"], None)
    assert real_tool_guard.calls
    real_tool_guard.calls.clear()


def test_configure_gh_installs_a_failing_runner(
    config: Config, tmp_path: Path, real_tool_guard
) -> None:
    config.settings.gh_config_dir = tmp_path / "gh"
    assert github.configure_gh(config)
    with pytest.raises(RealToolCalled):
        github.GhGitHub().pull(github.PrRef("o", "r", 1))
    real_tool_guard.calls.clear()


def test_the_keychain_is_never_read(real_tool_guard) -> None:
    with pytest.raises(RealToolCalled):
        secrets.resolve_secret(SecretRef(keychain="svc/acct"))
    with pytest.raises(RealToolCalled):
        sessions.store_review_token("claude-a", "tok")
    real_tool_guard.calls.clear()


@pytest.mark.parametrize("name", ["claude", "codex", "gh", "security"])
def test_a_real_binary_is_refused(
    name: str, tmp_path: Path, monkeypatch, real_tool_guard
) -> None:
    # stands in for an install outside the test's temp dirs
    install = tmp_path / "install"
    install.mkdir()
    (install / name).write_text("#!/bin/sh\necho real\n")
    (install / name).chmod(0o755)
    monkeypatch.setattr(real_tool_guard, "allowed_roots", (tmp_path / "fakes",))
    for argv in (
        [str(install / name), "--version"],
        [name, "--version"],
        ["/usr/bin/sandbox-exec", "-f", "p.sb", str(install / name)],
    ):
        with pytest.raises(RealToolCalled):
            sessions.run_process(
                argv, cwd=tmp_path, env={"PATH": str(install)}, stdin="",
                timeout_s=5,
            )  # fmt: skip
    real_tool_guard.calls.clear()


def test_the_real_security_is_refused(real_tool_guard) -> None:
    with pytest.raises(RealToolCalled):
        subprocess.run(["/usr/bin/security", "help"], capture_output=True)
    real_tool_guard.calls.clear()


def test_a_swallowed_refusal_still_fails_the_test(real_tool_guard) -> None:
    with contextlib.suppress(Exception):  # the code under test swallowed it
        github.GH_RUNNER(["api", "user"], None)
    with pytest.raises(pytest.fail.Exception, match="reached the real gh"):
        real_tool_guard.check()
    real_tool_guard.calls.clear()


def test_a_fake_binary_under_tmp_runs(tmp_path: Path) -> None:
    fake = tmp_path / "claude"
    fake.write_text("#!/bin/sh\necho fake\n")
    fake.chmod(0o755)
    done = subprocess.run([str(fake)], capture_output=True, text=True)
    assert done.stdout == "fake\n"
