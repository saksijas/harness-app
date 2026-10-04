"""Doctor checks for M3b: repo setup, the plugin directory, Codex trust.

Failure modes pinned here (each one is an operator error that would
otherwise surface late, inside a run, or never):
1. `roles:` in repos.yaml names a skill the repo does not have (a typo): the
   run silently falls back to the persona's generic skills. FAIL with a fix.
2. A repo hook whose binary is missing: the run still starts (documented
   Claude Code behaviour), so it is a PASS carrying a WARNING, never a FAIL.
3. plugin_dir is set but missing, or group/other-writable (top directory or
   anything inside a plugin): a worker could plant a plugin or a hooks/ dir
   after the scan. FAIL.
4. A plugin in plugin_dir is unusable (the stock superpowers plugin ships
   hooks/): every persona naming it loses it at run start. FAIL naming the
   plugin, with the copy-without-hooks fix.
5. The worker user cannot read plugin_dir: --plugin-dir fails inside the
   run. FAIL (server mode, probe run as the worker).
6. A repo with AGENTS.md or .codex/ on a Codex account that does not trust
   it: read-only Codex runs (Reviewer) ignore the repo's rules. Codex itself
   writes the trust entry on the first workspace-write (build) thread in that
   repo, so the check must say a build run fixes it too. An unparseable
   config.toml, a non-table `projects`, or an unreadable file (server mode,
   read as the Codex user) is a FAIL, never a crash.
7. A repo without AGENTS.md or .codex/ needs no trust: no check at all.
"""

import json
from pathlib import Path

import pytest

from switchboard import doctor
from switchboard.config import AccountConfig, Config, RepoConfig, Settings
from switchboard.core.agent_setup import codex_trust_toml
from switchboard.doctor import (
    SUDO,
    CommandResult,
    _codex_trust,
    _plugin_dir,
    _repo_setups,
    run_checks,
)
from tests import test_doctor
from tests.test_doctor import TOKEN, FakeRunner, by_name, format_report
from tests.test_plugins import make_plugin

# test_doctor's server-host fixtures (two of them autouse: the worker's uid
# and a root-owned probe python), shared rather than copied.
host = test_doctor.host
worker_uid = test_doctor.worker_uid
python_stat = test_doctor.python_stat
claude_homes = test_doctor.claude_homes  # M3c integration fixes (host needs it)


HOOK = "/nowhere/graphify x"  # a hook whose binary does not exist


def cfg(tmp_path: Path, **repo_kw) -> Config:
    repo = tmp_path / "repo"
    (repo / ".claude" / "skills" / "spec").mkdir(parents=True)
    (repo / ".claude" / "skills" / "spec" / "SKILL.md").write_text(
        "---\nname: spec\n---\n"
    )
    (repo / ".claude" / "settings.json").write_text(
        json.dumps(
            {
                "hooks": {
                    "PreToolUse": [{"hooks": [{"type": "command", "command": HOOK}]}]
                }
            }
        )
    )
    (repo / "AGENTS.md").write_text("rules")
    return Config(
        settings=Settings(
            db_path=tmp_path / "d.db",
            worktree_root=tmp_path / "w",
            tailscale_login="me@example.com",
            plugin_dir=tmp_path / "plugins",
        ),
        accounts=[
            AccountConfig(alias="codex-a", provider="codex", config_dir=tmp_path / "cx")
        ],
        repos=[RepoConfig(alias="app", path=repo, **repo_kw)],
    )


def no_runner(argv: list[str]) -> CommandResult:
    raise AssertionError(f"no command expected: {argv}")


# --- repo setup ---------------------------------------------------------------


def test_repo_setup_check_describes_the_repo_and_warns_about_hooks(tmp_path) -> None:
    [check] = _repo_setups(cfg(tmp_path, roles={"plan": "spec"}))
    assert check.name == "repo setup app" and check.ok
    for text in (
        "AGENTS.md yes",
        "CLAUDE.md no",
        "skills .claude [spec]",
        "WARNING",
        "graphify",
        "MCP off",
        "plan=spec (found)",
    ):
        assert text in check.detail, check.detail


def test_a_role_mapped_to_a_missing_skill_fails_with_a_fix(tmp_path) -> None:
    [check] = _repo_setups(cfg(tmp_path, roles={"plan": "platfrom-spec"}))
    assert not check.ok
    assert "platfrom-spec" in check.detail and "fix:" in check.detail


def test_a_claude_only_role_skill_says_codex_cannot_see_it(tmp_path) -> None:
    [check] = _repo_setups(cfg(tmp_path, roles={"review": "spec"}))
    assert check.ok  # found for Claude personas; a Codex one is told at run time
    assert "review=spec (found)" in check.detail
    assert ".agents/skills" in check.detail


def test_repo_setup_never_raises_on_a_missing_repo(tmp_path) -> None:
    config = cfg(tmp_path)
    config.repos[0].path = tmp_path / "gone"
    [check] = _repo_setups(config)
    assert check.ok and "AGENTS.md no" in check.detail


# --- plugin dir -----------------------------------------------------------------


def test_plugin_dir_checks(tmp_path) -> None:
    config = cfg(tmp_path)
    missing = _plugin_dir(config)
    assert not missing.ok and "fix:" in missing.detail
    plugins = tmp_path / "plugins"
    make_plugin(plugins)
    plugins.chmod(0o755)
    ok = _plugin_dir(config)
    assert ok.ok and "superpowers" in ok.detail
    plugins.chmod(0o775)
    bad = _plugin_dir(config)
    assert not bad.ok and "writable" in bad.detail and "fix:" in bad.detail
    plugins.chmod(0o755)
    (plugins / "superpowers" / "hooks").mkdir()
    broken = _plugin_dir(config)
    assert not broken.ok and "hooks/" in broken.detail and "fix:" in broken.detail
    assert "superpowers" in broken.detail
    config.settings.plugin_dir = None
    assert _plugin_dir(config).ok


def test_a_writable_directory_inside_a_plugin_fails(tmp_path) -> None:
    config = cfg(tmp_path)
    plugins = tmp_path / "plugins"
    path = make_plugin(plugins)
    plugins.chmod(0o755)
    (path / "skills").chmod(0o777)
    check = _plugin_dir(config)
    assert not check.ok and "skills" in check.detail and "writable" in check.detail


def test_a_plugin_dir_that_is_a_file_fails(tmp_path) -> None:
    config = cfg(tmp_path)
    (tmp_path / "plugins").write_text("not a dir")
    check = _plugin_dir(config)
    assert not check.ok and "not a directory" in check.detail


@pytest.fixture
def plugin_host(host, tmp_path):
    """The isolated server host from test_doctor, with a clean plugin dir."""
    plugins = tmp_path / "plugins"
    make_plugin(plugins)
    plugins.chmod(0o755)
    host.settings.plugin_dir = plugins
    return host


def test_server_mode_probes_the_plugin_dir_as_the_worker(plugin_host) -> None:
    plugins = str(plugin_host.settings.plugin_dir)
    runner = FakeRunner(probes={"list": CommandResult(0, "OPEN 1001\n", "")})
    checks = run_checks(plugin_host, TOKEN, runner)
    names = by_name(checks)
    assert names["plugin dir"].ok and names["plugin dir readable by worker"].ok
    assert names["repo setup app"].ok
    assert [
        SUDO, "-n", "-u", "sbworker", "--", "/usr/bin/python3", "-I", "-c",
        doctor.PROBE, "list", plugins,
    ] in runner.calls  # fmt: skip


def test_a_plugin_dir_the_worker_cannot_read_fails(plugin_host) -> None:
    # FakeRunner answers every worker probe DENIED by default.
    checks = by_name(run_checks(plugin_host, TOKEN, FakeRunner()))
    check = checks["plugin dir readable by worker"]
    assert not check.ok and "sbworker" in check.detail and "fix:" in check.detail
    assert "DENIED" in check.detail


def test_a_probe_that_did_not_run_as_the_worker_does_not_pass(plugin_host) -> None:
    runner = FakeRunner(probes={"list": CommandResult(0, "OPEN 0\n", "")})
    check = by_name(run_checks(plugin_host, TOKEN, runner))[
        "plugin dir readable by worker"
    ]
    assert not check.ok, format_report([check])


# --- codex trust ----------------------------------------------------------------


def test_codex_trust_is_read_from_the_account_config(tmp_path) -> None:
    config = cfg(tmp_path)
    [missing] = _codex_trust(config, no_runner)
    assert missing.name == "codex trust app/codex-a" and not missing.ok
    assert str(config.repos[0].path) in missing.detail and "fix:" in missing.detail
    assert "trust_level" in missing.detail
    # Codex writes the entry itself on the account's first build run here.
    assert "build run" in missing.detail
    (tmp_path / "cx").mkdir()
    (tmp_path / "cx" / "config.toml").write_text(codex_trust_toml(config.repos))
    [ok] = _codex_trust(config, no_runner)
    assert ok.ok


def test_trust_codex_wrote_for_the_resolved_repo_path_counts(tmp_path) -> None:
    config = cfg(tmp_path)
    link = tmp_path / "repo-link"
    link.symlink_to(config.repos[0].path)
    config.repos[0].path = link
    (tmp_path / "cx").mkdir()
    real = RepoConfig(alias="app", path=link.resolve())
    (tmp_path / "cx" / "config.toml").write_text(codex_trust_toml([real]))
    [check] = _codex_trust(config, no_runner)
    assert check.ok, check.detail


@pytest.mark.parametrize(
    "text",
    [
        "this is = = not toml",
        'projects = "flat"\n',
        "[projects]\nx = 1\n",
        '[projects."/elsewhere"]\ntrust_level = "trusted"\n',
        "",
    ],
)
def test_odd_account_configs_fail_without_crashing(tmp_path, text) -> None:
    config = cfg(tmp_path)
    (tmp_path / "cx").mkdir()
    (tmp_path / "cx" / "config.toml").write_text(text)
    [check] = _codex_trust(config, no_runner)
    assert not check.ok and "fix:" in check.detail


def test_an_untrusted_level_is_not_trust(tmp_path) -> None:
    config = cfg(tmp_path)
    (tmp_path / "cx").mkdir()
    key = json.dumps(str(config.repos[0].path))
    (tmp_path / "cx" / "config.toml").write_text(
        f'[projects.{key}]\ntrust_level = "untrusted"\n'
    )
    [check] = _codex_trust(config, no_runner)
    assert not check.ok


def test_codex_trust_in_server_mode_reads_through_the_codex_user(tmp_path) -> None:
    config = cfg(tmp_path)
    config.settings.codex_worker_user = "sbcodex"
    seen: list[list[str]] = []

    def runner(argv):
        seen.append(argv)
        return CommandResult(0, codex_trust_toml(config.repos), "")

    [check] = _codex_trust(config, runner)
    assert check.ok
    assert seen[0][:5] == [SUDO, "-n", "-u", "sbcodex", "--"]
    assert seen[0][-1].endswith("cx/config.toml")


def test_server_mode_read_failure_is_named(tmp_path) -> None:
    config = cfg(tmp_path)
    config.settings.codex_worker_user = "sbcodex"
    runner = lambda argv: CommandResult(1, "", "sudo: a password is required\n")  # noqa: E731
    [check] = _codex_trust(config, runner)
    assert not check.ok and "a password is required" in check.detail


def test_server_mode_missing_config_is_untrusted_not_an_error(tmp_path) -> None:
    config = cfg(tmp_path)
    config.settings.codex_worker_user = "sbcodex"
    runner = lambda argv: CommandResult(  # noqa: E731
        1, "", f"/bin/cat: {argv[-1]}: No such file or directory\n"
    )
    [check] = _codex_trust(config, runner)
    assert not check.ok and "fix:" in check.detail and "trust_level" in check.detail


def test_a_repo_without_agents_md_or_codex_dir_needs_no_trust(tmp_path) -> None:
    config = cfg(tmp_path)
    (config.repos[0].path / "AGENTS.md").unlink()
    assert _codex_trust(config, no_runner) == []


def test_a_codex_dir_alone_needs_trust(tmp_path) -> None:
    config = cfg(tmp_path)
    (config.repos[0].path / "AGENTS.md").unlink()
    (config.repos[0].path / ".codex").mkdir()
    [check] = _codex_trust(config, no_runner)
    assert not check.ok


def test_no_codex_account_means_no_trust_check(tmp_path) -> None:
    config = cfg(tmp_path)
    config.accounts = [
        AccountConfig(alias="claude-a", provider="claude", config_dir=tmp_path / "ca")
    ]
    assert _codex_trust(config, no_runner) == []
