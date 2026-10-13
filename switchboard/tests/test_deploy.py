"""Guards for the deploy artifacts (applied by hand on the host).

Failure modes pinned here:
1. NoNewPrivileges=yes (or an option implying it) in the unit: sudo refuses and
   every run fails with "effective uid is not 0".
2. The sudoers rule allows more than the one wrapper, or passes the whole
   environment (the bot token) to the worker.
3. CLAUDE_CONFIG_DIR (or a variable the SDK sets for its CLI) dropped by sudo:
   the CLI silently uses sbworker's own ~/.claude (wrong account, or a login
   prompt that hangs) or loses SDK behaviour.
4. UMask default 0022: worktrees created by the daemon are not writable by
   sbworker.
5. A wrapper script with a syntax error only shows up at the first run on the
   host; a wrapper that forks instead of exec'ing keeps signals from the CLI.
6. KillMode other than control-group: a CLI orphaned by a SIGKILLed sudo
   survives a daemon restart.
7. The nftables fallback rejects instead of dropping: doctor's probe would see
   "connection refused" (UNREACHABLE) instead of a timeout (DENIED).
8. The pinned git variables of a read-only Claude run (GIT_DIR,
   GIT_COMMON_DIR, GIT_CONFIG_*, ...) are dropped by sudo's env_reset: on the
   server its `git status` would follow a planted commondir again.
"""

import grp  # M4 Task 5
import os
import shutil
import subprocess
import sys  # M4 Task 5
from pathlib import Path

import pytest

from switchboard.core.workspace_env import IDENTITY_NAMES  # P1 Task 1

DEPLOY = Path(__file__).parent.parent / "deploy"
WORKER = "/usr/local/libexec/switchboard/claude-worker"
CODEX_WORKER = "/usr/local/libexec/switchboard/codex-worker"
CHECK_WORKER = "/usr/local/libexec/switchboard/check-worker"  # M4 Task 10
SCRIPTS = ("worker-cli", "claude-worker", "codex-worker-cli", "codex-worker")
# M4 Task 5
SCRIPTS += ("check-worker", "check-worker-cli")
# end M4 Task 5
# Set by the SDK's SubprocessCLITransport.connect (claude-agent-sdk 0.2.162)
# or by isolation_options (CLAUDE_CONFIG_DIR).
SDK_ENV = (
    "CLAUDE_CONFIG_DIR",
    "CLAUDE_CODE_ENTRYPOINT",
    "CLAUDE_AGENT_SDK_VERSION",
    "CLAUDE_CODE_SDK_READS_SESSION_STATE",
    "CLAUDE_CODE_ENABLE_SDK_FILE_CHECKPOINTING",
    "PWD",
)


def readonly_git_names() -> list[str]:
    """Every variable a read-only or build run (Claude or Codex) sets to pin
    git; the build pin is a subset of the read-only one (re-review A2/A4)."""
    from switchboard.core.worktrees import BUILD_GIT_CONFIG, readonly_git_env

    env, _ = readonly_git_env(Path("/srv/repo/.git"), Path("/srv/wt/app/t1"))
    build = {"GIT_DIR", "GIT_COMMON_DIR", "GIT_WORK_TREE", "GIT_CONFIG_COUNT"}
    build |= {f"GIT_CONFIG_{kv}_{i}" for kv in ("KEY", "VALUE")
              for i in range(len(BUILD_GIT_CONFIG))}  # fmt: skip
    assert build <= set(env)
    return sorted(env)


def keys(path: Path) -> list[str]:
    return [
        line.strip()
        for line in path.read_text().splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]


def test_systemd_unit_isolation_settings() -> None:
    lines = keys(DEPLOY / "switchboard.service")
    for expected in (
        "User=switchboard",
        "Group=switchboard",
        "SupplementaryGroups=sbwork",
        "UMask=0007",
        "StateDirectory=switchboard",
        "StateDirectoryMode=0700",
        "RuntimeDirectory=switchboard",
        "RuntimeDirectoryMode=0700",
        "EnvironmentFile=/etc/switchboard/env",
        "Restart=on-failure",
        "KillMode=control-group",
    ):
        assert expected in lines, expected
    implies_no_new_privileges = (
        "NoNewPrivileges", "SystemCallFilter", "SystemCallArchitectures",
        "RestrictAddressFamilies", "RestrictNamespaces", "PrivateDevices",
        "ProtectKernel", "ProtectClock", "MemoryDenyWriteExecute",
        "RestrictRealtime", "RestrictSUIDSGID", "LockPersonality", "DynamicUser",
    )  # fmt: skip
    assert not [line for line in lines if line.startswith(implies_no_new_privileges)]


def test_sudoers_allows_only_the_three_wrappers() -> None:
    # M4 Task 10: was test_sudoers_allows_only_the_two_worker_wrappers; the
    # check-worker rule (validation commands as sbworker) is the third.
    lines = keys(DEPLOY / "sudoers")
    rules = [line for line in lines if not line.startswith("Defaults")]
    # M4S Task 10, a deliberate change: the root launcher sb-netns-exec is
    # the fourth rule (as root) and keeps the union of the two worker lists
    # (pinned in tests/test_deploy_egress.py).
    netns_exec = "/usr/local/libexec/switchboard/sb-netns-exec"
    assert rules == [
        f"switchboard ALL=(sbworker) NOPASSWD: {WORKER}",
        f"switchboard ALL=(sbcodex) NOPASSWD: {CODEX_WORKER}",
        f"switchboard ALL=(sbworker) NOPASSWD: {CHECK_WORKER}",  # M4 Task 10
        f"switchboard ALL=(root) NOPASSWD: {netns_exec}",  # M4S Task 10
    ]
    defaults = {line.split()[0]: line for line in lines if line.startswith("Defaults")}
    # M4 Task 10: exactly the two worker wrappers keep variables.
    # M4S Task 10: and the launcher.
    assert set(defaults) == {
        f"Defaults!{WORKER}",
        f"Defaults!{CODEX_WORKER}",
        f"Defaults!{netns_exec}",
    }
    # end M4S Task 10
    prefix = f'Defaults!{WORKER} env_keep += "'
    line = defaults[f"Defaults!{WORKER}"]
    assert line.startswith(prefix) and line.endswith('"')
    kept = line.removeprefix(prefix).removesuffix('"').split()
    assert sorted(kept) == sorted(
        [*SDK_ENV, *readonly_git_names(), *IDENTITY_NAMES]  # P1 Task 1
    )
    codex_line = defaults[f"Defaults!{CODEX_WORKER}"]
    codex_kept = codex_line.split('env_keep += "')[1].removesuffix('"').split()
    assert sorted(codex_kept) == sorted(
        # P1 Task 1: IDENTITY_NAMES
        ["CODEX_HOME", "PWD", "TMPDIR", *readonly_git_names(), *IDENTITY_NAMES]
    )
    for text in lines:
        if CODEX_WORKER in text and text.startswith("Defaults"):
            assert "SETENV" not in text and "env_reset" not in text
    assert "SETENV" not in "".join(lines) and "!env_reset" not in "".join(lines)
    assert "SWITCHBOARD_TELEGRAM_TOKEN" not in "".join(lines)
    assert "OPENAI_API_KEY" not in "".join(lines)


def test_codex_wrappers_exec_fixed_paths_and_pin_the_arguments() -> None:
    hop = keys(DEPLOY / "codex-worker-cli")
    assert f'exec /usr/bin/sudo -n -u sbcodex -- {CODEX_WORKER} "$@"' in hop
    worker = keys(DEPLOY / "codex-worker")
    assert "CODEX_BIN=/opt/switchboard/codex/codex" in worker
    assert 'exec "$CODEX_BIN" "$@"' in worker
    # M3c Task 6: the app-server vector stays strict; `login --device-auth`
    # (M3c Task 6 fixes) is a second pinned vector (login_argv), never a `$*`
    # match.
    strict = (
        'if [[ $login_argv -eq 0 && ( $# -ne 3 || "$1" != app-server '
        '|| "$2" != --listen || "$3" != stdio:// ) ]]; then'
    )
    assert strict in worker
    assert 'if [[ "$*"' not in "\n".join(worker)
    assert "ACCOUNTS_ROOT=/srv/switchboard/accounts" in worker
    final = worker.index('exec "$CODEX_BIN" "$@"')
    assert worker[final - 1] == "umask 0007"


def run_codex_worker(*args: str, env: dict[str, str] | None = None):
    return subprocess.run(
        ["bash", str(DEPLOY / "codex-worker"), *args],
        env={"PATH": "/usr/bin:/bin", **(env or {})},
        capture_output=True,
        text=True,
    )


@pytest.mark.parametrize(
    "args",
    [
        ("exec", "hi"),
        ("login", "--with-api-key"),  # M3c Task 6: only `login --device-auth`
        ("app-server",),
        ("app-server", "--listen", "ws://0.0.0.0:1"),
        ("app-server", "--listen", "stdio://", "-c", "sandbox_mode=danger-full-access"),
        ("-c", "x=1", "app-server", "--listen", "stdio://"),
        ("app-server --listen", "stdio://"),
        ("--version", "-c", "x=1"),
        ("-V", "extra"),
        (),
    ],
)
def test_codex_worker_refuses_anything_but_the_pinned_app_server(args) -> None:
    proc = run_codex_worker(*args, env={"CODEX_HOME": "/tmp/h"})
    assert proc.returncode == 64
    assert "only 'app-server --listen stdio://'" in proc.stderr


def test_codex_worker_refuses_without_codex_home() -> None:
    proc = run_codex_worker("app-server", "--listen", "stdio://")
    assert proc.returncode == 64 and "CODEX_HOME" in proc.stderr


def wrapper_with_root(tmp_path: Path) -> Path:
    """A copy of codex-worker whose accounts root is a temp dir (the real one is
    a constant in the script, never an environment variable)."""
    root = tmp_path.resolve() / "accounts"
    root.mkdir()
    text = (DEPLOY / "codex-worker").read_text()
    line = "ACCOUNTS_ROOT=/srv/switchboard/accounts"
    assert line in text
    copy = tmp_path / "codex-worker"
    copy.write_text(text.replace(line, f"ACCOUNTS_ROOT={root}"))
    return copy


def run_copy(copy: Path, home: str):
    return subprocess.run(
        ["bash", str(copy), "app-server", "--listen", "stdio://"],
        env={"PATH": "/usr/bin:/bin", "CODEX_HOME": home},
        capture_output=True,
        text=True,
    )


def test_codex_worker_validates_codex_home(tmp_path: Path) -> None:
    copy = wrapper_with_root(tmp_path)
    root = tmp_path.resolve() / "accounts"
    (root / "codex-a" / "sub").mkdir(parents=True)
    (root / "claude-a").mkdir()
    (root / "codex-link").symlink_to("/etc")
    bad = {
        "/etc": "/etc",
        "claude alias": str(root / "claude-a"),
        "traversal": f"{root}/codex-a/../claude-a",
        "symlink out": str(root / "codex-link"),
        "nested": str(root / "codex-a" / "sub"),
        "missing": str(root / "codex-nope"),
        "bare prefix": str(root / "codex-"),
        "empty": "",
    }
    for label, home in bad.items():
        proc = run_copy(copy, home)
        assert proc.returncode == 64, (label, proc.stderr)
        assert "CODEX_HOME" in proc.stderr, label
    # A valid home passes validation (the pinned binary is absent in the test).
    ok = run_copy(copy, str(root / "codex-a"))
    assert ok.returncode != 64, ok.stderr


def wrapper_with_roots(tmp_path: Path) -> tuple[Path, Path, Path]:
    """codex-worker with temp accounts and worktrees roots, and a valid home."""
    copy = wrapper_with_root(tmp_path)
    worktrees = tmp_path.resolve() / "worktrees"
    worktrees.mkdir()
    text = copy.read_text()
    line = "WORKTREES_ROOT=/srv/switchboard/worktrees"
    assert line in text
    copy.write_text(text.replace(line, f"WORKTREES_ROOT={worktrees}"))
    home = tmp_path.resolve() / "accounts" / "codex-a"
    home.mkdir()
    return copy, worktrees, home


def test_codex_worker_validates_tmpdir(tmp_path: Path) -> None:
    """TMPDIR (kept through sudo) may only be a run's private
    <worktrees>/<repo>/<task>/.switchboard/tmp, never the shared /tmp."""
    copy, worktrees, home = wrapper_with_roots(tmp_path)
    good = worktrees / "app" / "t1" / ".switchboard" / "tmp"
    good.mkdir(parents=True)
    (worktrees / "app" / "t1" / "deep" / ".switchboard" / "tmp").mkdir(parents=True)
    (worktrees / "t2" / ".switchboard" / "tmp").mkdir(parents=True)
    (worktrees / "app" / "t3" / ".switchboard").mkdir(parents=True)
    (worktrees / "app" / "t3" / ".switchboard" / "tmp").symlink_to("/tmp")
    bad = {
        "/tmp": "/tmp",
        "shallow": str(worktrees / "t2" / ".switchboard" / "tmp"),
        "deep": str(worktrees / "app" / "t1" / "deep" / ".switchboard" / "tmp"),
        "traversal": f"{good}/../tmp",
        "symlink out": str(worktrees / "app" / "t3" / ".switchboard" / "tmp"),
        "missing": str(worktrees / "app" / "t9" / ".switchboard" / "tmp"),
        "worktree itself": str(worktrees / "app" / "t1"),
    }
    for label, tmpdir in bad.items():
        proc = subprocess.run(
            ["bash", str(copy), "app-server", "--listen", "stdio://"],
            env={"PATH": "/usr/bin:/bin", "CODEX_HOME": str(home), "TMPDIR": tmpdir},
            capture_output=True,
            text=True,
        )
        assert proc.returncode == 64, (label, proc.stderr)
        assert "TMPDIR" in proc.stderr, label
    for env in ({"TMPDIR": str(good)}, {}):  # valid, or not set at all
        ok = subprocess.run(
            ["bash", str(copy), "app-server", "--listen", "stdio://"],
            env={"PATH": "/usr/bin:/bin", "CODEX_HOME": str(home), **env},
            capture_output=True,
            text=True,
        )
        assert ok.returncode != 64, ok.stderr


def test_codex_worker_version_needs_no_home_and_sets_umask() -> None:
    proc = run_codex_worker("--version")
    assert proc.returncode != 64  # reaches the (absent) pinned binary
    lines = keys(DEPLOY / "codex-worker")
    version = lines.index("if [[ $# -eq 1 && ( $1 == -V || $1 == --version ) ]]; then")
    assert lines[version + 1 : version + 3] == ["umask 0007", 'exec "$CODEX_BIN" "$@"']


@pytest.mark.parametrize("name", SCRIPTS)
def test_wrapper_parses_and_is_strict(name: str) -> None:
    path = DEPLOY / name
    subprocess.run(["bash", "-n", str(path)], check=True)
    lines = path.read_text().splitlines()
    assert lines[0] == "#!/bin/bash"
    assert "set -euo pipefail" in keys(path)
    assert os.access(path, os.X_OK), f"{name} must be executable"


@pytest.mark.parametrize("name", SCRIPTS)
def test_wrapper_passes_shellcheck(name: str) -> None:
    shellcheck = shutil.which("shellcheck")
    if shellcheck is None:
        pytest.skip("shellcheck is not installed")
    subprocess.run([shellcheck, str(DEPLOY / name)], check=True)


def test_wrappers_exec_fixed_paths() -> None:
    worker_cli = keys(DEPLOY / "worker-cli")
    assert f'exec /usr/bin/sudo -n -u sbworker -- {WORKER} "$@"' in worker_cli
    claude_worker = keys(DEPLOY / "claude-worker")
    assert "CLAUDE_BIN=/opt/switchboard/claude/claude" in claude_worker
    assert 'exec "$CLAUDE_BIN" "$@"' in claude_worker
    # Every command line that runs something replaces the shell (signals reach
    # the CLI directly).
    for line in worker_cli + claude_worker:
        if "/usr/bin/sudo" in line or '"$CLAUDE_BIN"' in line:
            assert "exec " in line, line


def test_claude_worker_refuses_without_a_config_dir() -> None:
    proc = subprocess.run(
        ["bash", str(DEPLOY / "claude-worker"), "--print", "hi"],
        env={"PATH": "/usr/bin:/bin"},
        capture_output=True,
        text=True,
    )
    assert proc.returncode != 0 and "CLAUDE_CONFIG_DIR" in proc.stderr


def test_nft_fallback_drops_worker_traffic_to_the_api() -> None:
    lines = keys(DEPLOY / "switchboard.nft")
    # M4S final fix B, a deliberate change: the API-port drop covers sbcodex
    # too (was: `meta skuid "sbworker" tcp dport 8700 drop`).
    assert 'meta skuid { "sbworker", "sbcodex" } tcp dport 8700 drop' in lines
    assert not [line for line in lines if "reject" in line]


def test_claude_worker_resets_umask_before_exec() -> None:
    # sudo ORs its default umask (0022) into the caller's 0007: files the CLI
    # creates would be 2750, the daemon could not remove the worktree, and
    # close_task would fail. claude-worker sets the umask itself.
    lines = keys(DEPLOY / "claude-worker")
    final = lines.index('exec "$CLAUDE_BIN" "$@"')
    assert lines[final - 1] == "umask 0007"


def test_nft_file_reloads_idempotently() -> None:
    lines = keys(DEPLOY / "switchboard.nft")
    assert lines[:2] == ["table inet switchboard", "flush table inet switchboard"]


def test_readme_makes_git_config_and_hooks_immutable() -> None:
    readme = (DEPLOY / "README.md").read_text()
    assert "chattr +i /srv/switchboard/repos/app/.git/config" in readme
    assert "chattr +i /srv/switchboard/repos/app/.git/hooks" in readme
    assert "chattr -i" in readme
    assert (
        "sudo -u sbworker mv /srv/switchboard/repos/app/.git/config "
        "/srv/switchboard/repos/app/.git/c2"
    ) in readme
    assert "visudo -cf deploy/sudoers" in readme
    assert readme.index("visudo -cf deploy/sudoers") < readme.index(
        "install -m 0440 deploy/sudoers"
    )
    assert "read -rs" in readme
    assert "o-rwx" in readme


def test_readme_documents_git_dir_pinning_and_local_default_branch() -> None:
    readme = (DEPLOY / "README.md").read_text()
    assert "`GIT_DIR` and `GIT_COMMON_DIR` pinned" in readme
    assert "`default_branch` must be a local branch" in readme
    item4 = readme[readme.index("\n4. ") : readme.index("\n5. ")]
    assert 'hooks/x` → "Operation not\n   permitted"' in item4


def test_readme_keeps_clone_roots_read_only_for_workers() -> None:
    readme = (DEPLOY / "README.md").read_text()
    repos_dir = "install -d -o switchboard -g sbwork -m 2750 /srv/switchboard/repos"
    assert repos_dir in readme
    assert "chmod -R g+rX,g-w,o-rwx ." in readme
    assert "chmod -R g+rwX .git" in readme
    assert readme.index("chmod -R g+rX,g-w,o-rwx .") < readme.index(
        "chmod -R g+rwX .git"
    )
    assert "chmod -R g+rwX,o-rwx ." not in readme
    assert (
        "sudo -u sbworker mv /srv/switchboard/repos/app/.git "
        "/srv/switchboard/repos/app/.gitold"
    ) in readme
    assert (
        "sudo -u sbworker mv /srv/switchboard/repos/app /srv/switchboard/repos/x"
    ) in readme
    assert "| `/srv/switchboard/repos` | switchboard:sbwork | 2750 |" in readme
    assert "| `/srv/switchboard/repos/<alias>` | switchboard:sbwork | 2750 |" in readme


def test_readme_builds_the_dashboard_without_sign_in_or_push() -> None:
    # M2b failure modes: a deploy (or an update) that skips the build serves no
    # dashboard (`/` stays the M1 pages, /app/ is 404); install scripts running
    # as root during `pnpm install`; the checklist never proving that the dashboard
    # loads through tailscale serve; setup steps for Google sign-in or Web Push
    # that the daemon does not use (user decision: Tailscale only, no push).
    readme = (DEPLOY / "README.md").read_text()
    build = "pnpm install --frozen-lockfile --ignore-scripts && pnpm run build"
    assert readme.count(build) == 2  # first deploy and every update
    # never without the flag
    assert "pnpm install --frozen-lockfile &&" not in readme.replace(build, "")
    assert "https://<host>.<tailnet>.ts.net/app/" in readme
    assert "/api/me" in readme
    for gone in ("GOOGLE_CLIENT_SECRET", "VAPID", "vapid-keys", "/auth/callback",
                 "Google", "sb_session"):  # fmt: skip
        assert gone not in readme, gone


def test_readme_installs_and_verifies_the_codex_worker() -> None:
    readme = (DEPLOY / "README.md").read_text()
    for needle in (
        "install -D -m 0755 deploy/codex-worker "
        "/usr/local/libexec/switchboard/codex-worker",
        "install -D -m 0755 deploy/codex-worker-cli "
        "/usr/local/libexec/switchboard/codex-worker-cli",
        "/opt/switchboard/codex/codex",
        "codex_worker_cli: /usr/local/libexec/switchboard/codex-worker-cli",
        "CODEX_HOME=/srv/switchboard/accounts/codex-a",
        "codex_worker_user: sbcodex",
        "--home-dir /home/sbcodex",
        "install -d -o sbcodex -g sbcodex -m 0700 /srv/switchboard/accounts/codex-a",
        "sudo -u sbcodex env HOME=/home/sbcodex CODEX_HOME=",
        "codex login",
        "switchboard doctor",
    ):  # fmt: skip
        assert needle in readme, needle
    # the wrapper is pinned to app-server: the login must not go through it
    login = readme[readme.index("## 5b. Codex accounts") :]
    assert "/opt/switchboard/codex/codex login" in login.split("## 6.")[0]
    assert "refuses everything but `app-server --listen stdio://`" in readme
    assert readme.index("visudo -cf deploy/sudoers") > readme.index(
        "deploy/codex-worker-cli /usr/local"
    )
    assert "root:root 0711" in readme or "root:root | 0711" in readme
    # M3c final review: one name for Codex dirs (deliberate change).
    assert "must resolve to `/srv/switchboard/accounts/<codex alias>`" in readme


def test_readme_states_the_codex_isolation_limits() -> None:
    readme = (DEPLOY / "README.md").read_text()
    risk = readme[readme.index("### Codex isolation") :]
    risk = risk.split("\n### ")[0]
    for needle in ("sbcodex", "sbworker", "workspace-write", "on-request",
                   "networkAccess", "laptop", "accepted risk", "M3c",
                   "always declined", "tests/live/test_codex_live.py"):  # fmt: skip
        assert needle in risk, needle
    assert "same user" not in risk.split("laptop")[0]  # server mode: two users
    assert "workspace busy" in readme.lower() or "already has a run" in readme


def test_sudo_keeps_the_read_only_git_pin() -> None:
    names = readonly_git_names()
    assert {"GIT_DIR", "GIT_COMMON_DIR", "GIT_CONFIG_COUNT"} <= set(names)
    for wrapper in (WORKER, CODEX_WORKER):  # both runtimes (re-review A4)
        line = next(
            x for x in keys(DEPLOY / "sudoers") if x.startswith(f"Defaults!{wrapper} ")
        )
        kept = line.split('env_keep += "')[1].removesuffix('"').split()
        assert not [n for n in names if n not in kept], wrapper
        assert not [n for n in kept if "*" in n]  # explicit names, no wildcards
    readme = (DEPLOY / "README.md").read_text()
    assert all(n in readme for n in names)


# M3b re-review A4: the Codex wrapper validates what crosses sudo. Failure
# modes: the daemon (a different user) passes GIT_CONFIG_KEY_0=core.fsmonitor
# with a command of its choice, or GIT_DIR/GIT_COMMON_DIR/GIT_WORK_TREE at a
# git dir it controls, and gets a program run as sbcodex outside the sandbox;
# a half pin (GIT_DIR without GIT_COMMON_DIR); the wrapper scrubbing or
# refusing the real pin, so Codex runs fail or run unpinned.


def wrapper_with_git_roots(tmp_path: Path):
    copy, worktrees, home = wrapper_with_roots(tmp_path)
    repos = tmp_path.resolve() / "repos"
    text = copy.read_text()
    line = "REPOS_ROOT=/srv/switchboard/repos"
    assert line in text
    copy.write_text(text.replace(line, f"REPOS_ROOT={repos}"))
    git_dir = repos / "app" / ".git"
    (git_dir / "worktrees" / "t1").mkdir(parents=True)
    wt = worktrees / "app" / "t1"
    wt.mkdir(parents=True)
    return copy, home, git_dir, wt


def run_git_copy(copy: Path, home: Path, env: dict[str, str]):
    return subprocess.run(
        ["bash", str(copy), "app-server", "--listen", "stdio://"],
        env={"PATH": "/usr/bin:/bin", "CODEX_HOME": str(home), **env},
        capture_output=True,
        text=True,
    )


def test_codex_worker_validates_the_git_pin(tmp_path: Path) -> None:
    from switchboard.core.worktrees import build_git_env, readonly_git_env

    copy, home, git_dir, wt = wrapper_with_git_roots(tmp_path)
    (git_dir / "config").write_text("[core]\n\tbare = false\n")
    (git_dir / "worktrees" / "t1" / "commondir").write_text("../..\n")
    ro, _ = readonly_git_env(git_dir, wt)
    build = build_git_env(git_dir, wt)
    for env in (ro, build, {}):  # the real pins, or none at all, pass
        ok = run_git_copy(copy, home, env)
        assert ok.returncode != 64, ok.stderr
    other = tmp_path.resolve() / "evil.git"
    (other / "worktrees" / "t1").mkdir(parents=True)
    bad = {
        "fsmonitor command": {**build, "GIT_CONFIG_VALUE_0": "touch /tmp/x"},
        "other key": {**build, "GIT_CONFIG_KEY_1": "core.sshCommand"},
        "pager command": {**ro, "GIT_CONFIG_VALUE_2": "sh -c x"},
        # one pair beyond the build pin (4 pairs since core.commitGraph)
        # M4S Task 8: 5 pairs since credential.helper=, so one beyond is 6.
        "count too high": {**build, "GIT_CONFIG_COUNT": "6"},
        # end M4S Task 8
        "count not a number": {**build, "GIT_CONFIG_COUNT": "x"},
        "common dir elsewhere": {**build, "GIT_COMMON_DIR": str(other)},
        "git dir elsewhere": {**build, "GIT_DIR": str(other / "worktrees" / "t1")},
        "git dir of another task": {
            **build,
            "GIT_DIR": str(git_dir / "worktrees" / "t2"),
        },
        "work tree elsewhere": {**build, "GIT_WORK_TREE": "/etc"},
        "traversal": {**build, "GIT_WORK_TREE": f"{wt}/../t1"},
        "half pin": {"GIT_DIR": build["GIT_DIR"]},
        "global config": {**ro, "GIT_CONFIG_GLOBAL": str(tmp_path / "g")},
        "nosystem": {**ro, "GIT_CONFIG_NOSYSTEM": "0"},
        "pager": {**ro, "GIT_PAGER": "less"},
        "locks": {**ro, "GIT_OPTIONAL_LOCKS": "1"},
        # M4 security review: replace refs / grafts back on.
        "replace objects": {**ro, "GIT_NO_REPLACE_OBJECTS": "0"},
        "graft file": {**ro, "GIT_GRAFT_FILE": str(tmp_path / "grafts")},
        "use replace refs": {**build, "GIT_CONFIG_VALUE_2": "true"},
        # M3b final security review S3: a pin without both safety pairs
        # leaves fsmonitor or hooks on for git in the pinned dirs.
        "pin without config": {
            k: v for k, v in build.items() if not k.startswith("GIT_CONFIG_")
        },
        "pin with fsmonitor only": {**build, "GIT_CONFIG_COUNT": "1"},
        "pin with hooksPath only": {
            **build,
            "GIT_CONFIG_COUNT": "1",
            "GIT_CONFIG_KEY_0": "core.hooksPath",
            "GIT_CONFIG_VALUE_0": os.devnull,
        },
        "fsmonitor twice": {
            **build,
            "GIT_CONFIG_KEY_1": "core.fsmonitor",
            "GIT_CONFIG_VALUE_1": "false",
        },
        "read-only pin with pager only": {
            **ro,
            "GIT_CONFIG_COUNT": "1",
            "GIT_CONFIG_KEY_0": "core.pager",
            "GIT_CONFIG_VALUE_0": "cat",
        },
    }
    for label, env in bad.items():
        proc = run_git_copy(copy, home, env)
        assert proc.returncode == 64, (label, proc.stderr)
        assert "GIT_" in proc.stderr, label


# M3c Task 2: `claude-worker --sb-fingerprint` lets the daemon learn which
# Anthropic account an alias is logged into without reading sbworker's config
# dir. Failure modes: it prints more than the one field (a token, the email,
# a traceback on stdout); it reads a directory outside the accounts root (a
# `..`, a symlink out, a sibling like accounts-evil/, a nested dir); a
# daemon-chosen SB_ACCOUNTS_ROOT widens the root on the host (sudo's env_reset
# strips it: test_sudoers_allows_only_the_three_wrappers pins env_keep
# exactly); extra arguments reach the Claude binary; a missing or malformed
# .claude.json prints anything on stdout.


def fingerprint(env: dict[str, str], *extra: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["bash", str(DEPLOY / "claude-worker"), "--sb-fingerprint", *extra],
        env={"PATH": os.environ["PATH"], **env},
        capture_output=True,
        text=True,
    )


def test_claude_worker_fingerprint_prints_only_the_account_uuid(tmp_path):
    import json

    root = tmp_path / "accounts"
    (root / "a").mkdir(parents=True)
    (root / "a" / ".claude.json").write_text(
        json.dumps(
            {
                "oauthAccount": {"accountUuid": "u-1", "emailAddress": "x@y.z"},
                "secret": "s3cr3t",
            }
        )
    )
    env = {"SB_ACCOUNTS_ROOT": str(root), "CLAUDE_CONFIG_DIR": str(root / "a")}
    ok = fingerprint(env)
    assert ok.stdout == "u-1\n" and ok.returncode == 0
    assert "x@y.z" not in ok.stderr and "s3cr3t" not in ok.stderr
    bad = fingerprint({**env, "CLAUDE_CONFIG_DIR": str(tmp_path)})  # outside
    assert bad.returncode == 64 and bad.stdout == ""


def test_claude_worker_fingerprint_refuses_paths_outside_the_root(tmp_path):
    import json

    root = tmp_path / "accounts"
    (root / "a" / "nested").mkdir(parents=True)
    outside = tmp_path / "outside"
    for d in (root / "a", root / "a" / "nested", outside, tmp_path / "accounts-evil"):
        d.mkdir(exist_ok=True)
        (d / ".claude.json").write_text(
            json.dumps({"oauthAccount": {"accountUuid": "u-leak"}})
        )
    (root / "link").symlink_to(outside)
    for label, value in {
        "sibling prefix": str(tmp_path / "accounts-evil"),
        "dot-dot": f"{root}/a/../../outside",
        "symlink out": str(root / "link"),
        "the root itself": str(root),
        "nested": str(root / "a" / "nested"),
        "empty": "",
        "missing": str(root / "nope"),
    }.items():
        env = {"SB_ACCOUNTS_ROOT": str(root), "CLAUDE_CONFIG_DIR": value}
        proc = fingerprint(env)
        assert proc.returncode == 64 and proc.stdout == "", (label, proc.stderr)
        assert "u-leak" not in proc.stderr, label
    unset = fingerprint({"SB_ACCOUNTS_ROOT": str(root)})
    assert unset.returncode == 64 and unset.stdout == ""
    extra = fingerprint(
        {"SB_ACCOUNTS_ROOT": str(root), "CLAUDE_CONFIG_DIR": str(root / "a")}, "x"
    )
    assert extra.returncode == 64 and extra.stdout == ""


def test_claude_worker_fingerprint_refusals_never_echo_paths(tmp_path):
    # Task 2 review: the refusal is a constant message. Echoing a path (the
    # accounts root, the resolved dir, a symlink target) or the worker user
    # tells the daemon about sbworker's filesystem layout.
    root = tmp_path / "accounts"
    (root / "a" / "nested").mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    (root / "link").symlink_to(outside)
    cases = {
        "extra arg": ({"CLAUDE_CONFIG_DIR": str(root / "a")}, ("x",)),
        "dot-dot": ({"CLAUDE_CONFIG_DIR": f"{root}/a/../../outside"}, ()),
        "missing root": (
            {"CLAUDE_CONFIG_DIR": str(root / "a"), "SB_ACCOUNTS_ROOT": "/nope/r"},
            (),
        ),
        "missing dir": ({"CLAUDE_CONFIG_DIR": str(root / "nope")}, ()),
        "symlink out": ({"CLAUDE_CONFIG_DIR": str(root / "link")}, ()),
        "nested": ({"CLAUDE_CONFIG_DIR": str(root / "a" / "nested")}, ()),
        "the root": ({"CLAUDE_CONFIG_DIR": str(root)}, ()),
    }
    for label, (env, extra) in cases.items():
        proc = fingerprint({"SB_ACCOUNTS_ROOT": str(root), **env}, *extra)
        assert proc.returncode == 64 and proc.stdout == "", (label, proc.stderr)
        assert proc.stderr.startswith("claude-worker: "), (label, proc.stderr)
        assert "/" not in proc.stderr.removeprefix("claude-worker: "), (
            label,
            proc.stderr,
        )
        assert os.environ.get("USER", "\0") not in proc.stderr, label


@pytest.mark.parametrize(
    "content",
    [
        None,
        "{not json",
        "[]",
        '{"oauthAccount": {}}',
        '{"oauthAccount": "x"}',
        '{"oauthAccount": {"accountUuid": ""}}',
        '{"oauthAccount": {"accountUuid": "a\\nb"}}',
        '{"oauthAccount": {"accountUuid": 7}}',
    ],
)
def test_claude_worker_fingerprint_without_a_uuid_prints_nothing(tmp_path, content):
    root = tmp_path / "accounts"
    (root / "a").mkdir(parents=True)
    if content is not None:
        (root / "a" / ".claude.json").write_text(content)
    proc = fingerprint(
        {"SB_ACCOUNTS_ROOT": str(root), "CLAUDE_CONFIG_DIR": str(root / "a")}
    )
    assert proc.returncode == 1 and proc.stdout == ""
    assert "Traceback" not in proc.stderr and "not json" not in proc.stderr
    assert "no account uuid" in proc.stderr  # not the Claude binary failing


def test_claude_worker_fingerprint_never_runs_the_claude_binary() -> None:
    lines = keys(DEPLOY / "claude-worker")
    start = lines.index('if [[ "${1:-}" == --sb-fingerprint ]]; then')
    end = start + lines[start:].index("fi")
    block = lines[start:end]
    assert not [line for line in block if "CLAUDE_BIN" in line]
    execs = [line for line in block if line.startswith("exec ")]
    assert len(execs) == 1 and execs[0].startswith("exec /usr/bin/python3 -I -c ")
    # M3c Task 6 fixes: the root and its check moved above the block (shared
    # with the run path and --sb-session-copy); CLAUDE_CONFIG_DIR passes the
    # check, and is replaced by its resolved path, before the block runs.
    root_line = 'ROOT="${SB_ACCOUNTS_ROOT:-/srv/switchboard/accounts}"'
    assert root_line in lines[:start] and root_line not in block
    check = 'account_dir_check "$CLAUDE_CONFIG_DIR" CLAUDE_CONFIG_DIR'
    assert check in lines[:start]
    assert lines[:start].index(check) < lines.index('export CLAUDE_CONFIG_DIR="$real"')
    assert lines.index('export CLAUDE_CONFIG_DIR="$real"') < start
    assert block[-1] == 'print(u)\' "$CLAUDE_CONFIG_DIR"'  # the checked dir
    # Still the first exec of the CLI: -v|--version, before the fingerprint.
    assert lines.index('1:-v|1:--version) exec "$CLAUDE_BIN" "$@" ;;') < start


# M3c Task 6: `switchboard account login` runs `codex-worker-cli login
# --device-auth` (M3c Task 6 fixes: a headless server cannot answer bare
# `login`'s localhost browser callback, and `login status` is gone: nothing
# used it and it prints a partly masked key). Failure modes: the login path
# widens the wrapper into a general exec (`exec`, `login --with-api-key`,
# `-c ...`, extra words, the words in one argument, bare `login`, `login
# status`); a `$*` match lets "login --device-auth" as one argument through;
# the login path skips the CODEX_HOME, TMPDIR or git-pin validation, so it
# could log in to (or write) a directory outside the accounts root or run a
# program through a planted git config.


@pytest.mark.parametrize(
    "args",
    [
        ("login", "--with-api-key"),
        ("login", "--api-key", "sk-x"),
        ("login", "status", "x"),
        # M3c Task 6 fixes: `login --device-auth` is now the allowed vector
        # (it was refused here); bare `login` and `login status` are refused.
        ("login",),
        ("login", "status"),
        ("login", "--device-auth", "x"),
        ("login", "--device-auth", "--with-api-key"),
        ("--device-auth", "login"),
        ("login --device-auth",),
        ("login", "--device-auth="),
        ("login", "--Device-auth"),
        ("login", "-c", "x=1"),
        ("-c", "x=1", "login"),
        ("login status",),
        ("status",),
        ("status", "login"),
        ("logout",),
        ("exec", "x"),
        ("login", ""),
    ],
)
def test_codex_worker_login_vector_is_pinned(args) -> None:
    proc = run_codex_worker(*args, env={"CODEX_HOME": "/tmp/h"})
    assert proc.returncode == 64
    assert "only 'app-server --listen stdio://' and 'login --device-auth'" in (
        proc.stderr
    )


@pytest.mark.parametrize("args", [("login", "--device-auth")])
def test_codex_worker_login_passes_and_keeps_every_validation(
    tmp_path: Path, args
) -> None:
    from switchboard.core.worktrees import readonly_git_env

    copy, home, git_dir, wt = wrapper_with_git_roots(tmp_path)

    def run(env: dict[str, str]):
        return subprocess.run(
            ["bash", str(copy), *args],
            env={"PATH": "/usr/bin:/bin", **env},
            capture_output=True,
            text=True,
        )

    ok = run({"CODEX_HOME": str(home)})
    assert ok.returncode != 64, ok.stderr  # reaches the (absent) pinned binary
    pinned, _ = readonly_git_env(git_dir, wt)
    ok = run({"CODEX_HOME": str(home), **pinned})
    assert ok.returncode != 64, ok.stderr
    root = tmp_path.resolve() / "accounts"
    (root / "claude-a").mkdir()
    for label, env in {
        "no CODEX_HOME": {},
        "outside the root": {"CODEX_HOME": "/etc"},
        "claude account": {"CODEX_HOME": str(root / "claude-a")},
        "traversal": {"CODEX_HOME": f"{home}/../claude-a"},
        "shared tmp": {"CODEX_HOME": str(home), "TMPDIR": "/tmp"},
        "planted git dir": {
            "CODEX_HOME": str(home),
            **pinned,
            "GIT_COMMON_DIR": str(tmp_path),
        },
        "git config pair": {
            "CODEX_HOME": str(home),
            "GIT_CONFIG_COUNT": "1",
            "GIT_CONFIG_KEY_0": "core.sshCommand",
            "GIT_CONFIG_VALUE_0": "touch /tmp/pwned",
        },
    }.items():
        proc = run(env)
        assert proc.returncode == 64, (label, proc.stderr)


# M3c Task 7: `claude-worker --sb-session-copy FROM TO ID` copies one
# session's transcript between two account dirs for "retry on another
# account" (the daemon cannot read sbworker's dirs). Pinned like
# --sb-fingerprint. Failure modes: it reads or writes outside the accounts
# root (`..`, a symlink out, a sibling prefix, a nested dir, the root
# itself); it copies within one account; it takes extra arguments or a
# hostile id; a refusal echoes a path; it runs the Claude binary. The copy's
# own behaviour (no overwrite, no symlinks, credentials never copied, exit 3
# not found, 4 a different copy) is pinned in tests/test_session_move.py.
# Merge of M3c Task 6 fixes: CLAUDE_CONFIG_DIR passes the shared check here
# too, and TO must be that directory (the daemon passes the target there).
SESSION = "0b0f8c5e-6d0a-4a54-9d3a-4f9d2b0c1e11"


def session_copy(root: Path, *args: str) -> subprocess.CompletedProcess:
    # The daemon passes the target as CLAUDE_CONFIG_DIR, like every worker call.
    env = {"PATH": os.environ["PATH"], "SB_ACCOUNTS_ROOT": str(root)}
    env["CLAUDE_CONFIG_DIR"] = str(root / "b")
    return subprocess.run(
        ["bash", str(DEPLOY / "claude-worker"), "--sb-session-copy", *args],
        env=env,
        capture_output=True,
        text=True,
    )


# M3c Task 6 fixes: claude-worker bounds CLAUDE_CONFIG_DIR on every
# invocation, as codex-worker does CODEX_HOME (it only did for
# --sb-fingerprint). Failure modes: the daemon points the CLI (as sbworker) at
# a directory outside the accounts root through `..`, a symlink out, a sibling
# whose name starts with the root's (accounts-evil/), a nested dir or the
# root itself; a missing dir is created by the CLI; a refusal echoes a path;
# a valid M2/M3b dir (/srv/switchboard/accounts/<alias>, any alias) is
# refused; `--version` (doctor's `worker cli` check) now needs an account.


def claude_worker(env: dict[str, str], *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["bash", str(DEPLOY / "claude-worker"), *args],
        env={"PATH": os.environ["PATH"], **env},
        capture_output=True,
        text=True,
    )


def test_claude_worker_session_copy(tmp_path):
    root = tmp_path / "accounts"
    f = root / "a" / "projects" / "-wt" / f"{SESSION}.jsonl"
    f.parent.mkdir(parents=True)
    f.write_text("h\n")
    (root / "b").mkdir()
    ok = session_copy(root, str(root / "a"), str(root / "b"), SESSION)
    assert ok.returncode == 0, ok.stderr
    assert ok.stdout == ""
    assert (root / "b" / "projects" / "-wt" / f"{SESSION}.jsonl").read_text() == "h\n"
    assert f.read_text() == "h\n"
    absent = "11111111-2222-3333-4444-555555555555"
    gone = session_copy(root, str(root / "a"), str(root / "b"), absent)
    assert gone.returncode == 3 and gone.stdout == ""


def test_claude_worker_session_copy_refuses_paths_and_ids(tmp_path):
    root = tmp_path / "accounts"
    (root / "a" / "nested").mkdir(parents=True)
    (root / "b").mkdir()
    (root / "c").mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (tmp_path / "accounts-evil").mkdir()
    (root / "link").symlink_to(outside)
    a, b = str(root / "a"), str(root / "b")
    cases = {
        "target outside": (a, str(outside), SESSION),
        "source outside": (str(outside), b, SESSION),
        "sibling prefix": (a, str(tmp_path / "accounts-evil"), SESSION),
        "dot-dot": (a, f"{root}/a/../../outside", SESSION),
        "symlink out": (a, str(root / "link"), SESSION),
        "the root": (a, str(root), SESSION),
        "nested": (a, str(root / "a" / "nested"), SESSION),
        "missing": (a, str(root / "nope"), SESSION),
        "empty": (a, "", SESSION),
        "same account": (a, a, SESSION),
        "same account via link": (a, f"{root}/./a", SESSION),
        "target is not the config dir": (a, str(root / "c"), SESSION),
        "hostile id": (a, b, "../x"),
        "slash id": (a, b, "a/b"),
        "long id": (a, b, "a" * 200),
        "not a uuid": (a, b, "deadbeef-0000"),
        "newline id": (a, b, f"{SESSION}\n"),
        "too few": (a, b),
        "too many": (a, b, SESSION, "x"),
    }
    for label, args in cases.items():
        proc = session_copy(root, *args)
        assert proc.returncode == 64 and proc.stdout == "", (label, proc.stderr)
        assert proc.stderr.startswith("claude-worker: "), (label, proc.stderr)
        message = proc.stderr.removeprefix("claude-worker: ")
        assert "/" not in message, (label, proc.stderr)
        assert os.environ.get("USER", "\0") not in proc.stderr, label
    assert list(outside.iterdir()) == []
    assert list((root / "c").iterdir()) == []
    missing_root = session_copy(tmp_path / "nope", a, b, SESSION)
    assert missing_root.returncode == 64
    # The shared check covers the session copy's CLAUDE_CONFIG_DIR too: a bad
    # one is refused even when FROM and TO are fine.
    for label, value in {
        "unset": None,
        "outside": str(outside),
        "dot-dot": f"{root}/b/../../outside",
        "symlink out": str(root / "link"),
        "the root": str(root),
    }.items():
        env = {"SB_ACCOUNTS_ROOT": str(root)}
        if value is not None:
            env["CLAUDE_CONFIG_DIR"] = value
        proc = claude_worker(env, "--sb-session-copy", a, b, SESSION)
        assert proc.returncode == 64 and proc.stdout == "", (label, proc.stderr)
        assert proc.stderr.startswith("claude-worker: "), (label, proc.stderr)
        assert "/" not in proc.stderr.removeprefix("claude-worker: "), label
    assert list(outside.iterdir()) == []
    assert not (root / "b" / "projects").exists()


def test_claude_worker_session_copy_never_runs_the_claude_binary() -> None:
    lines = keys(DEPLOY / "claude-worker")
    start = lines.index('if [[ "${1:-}" == --sb-session-copy ]]; then')
    end = start + lines[start:].index("fi")
    block = lines[start:end]
    assert not [line for line in block if "CLAUDE_BIN" in line]
    execs = [line for line in block if line.startswith("exec ")]
    assert len(execs) == 1 and execs[0].startswith("exec /usr/bin/python3 -I -c ")
    # Merge of M3c Task 6 fixes: ROOT is defined once, above every helper
    # block (test_claude_worker_helpers_share_one_root_and_one_check), and
    # FROM and TO go through the shared check before the exec.
    root_line = 'ROOT="${SB_ACCOUNTS_ROOT:-/srv/switchboard/accounts}"'
    assert root_line in lines[:start] and root_line not in block
    exec_at = block.index(execs[0])
    assert block.index('account_dir_check "$2" FROM') < exec_at
    assert block.index('account_dir_check "$3" TO') < exec_at
    refusal = 'refuse "TO is not CLAUDE_CONFIG_DIR"'
    bound = f'[[ "$to" == "$CLAUDE_CONFIG_DIR" ]] || {refusal}'
    assert block.index(bound) < exec_at
    # Before the exec of the CLI.
    assert start < lines.index('exec "$CLAUDE_BIN" "$@"')


def test_claude_worker_bounds_the_config_dir_for_every_run(tmp_path):
    root = tmp_path / "accounts"
    (root / "claude-a" / "nested").mkdir(parents=True)
    (root / "work").mkdir()  # an M2 alias without a provider prefix
    outside = tmp_path / "outside"
    outside.mkdir()
    (tmp_path / "accounts-evil").mkdir()
    (root / "link").symlink_to(outside)
    cases = {
        "dot-dot": f"{root}/claude-a/../../outside",
        "dot-dot inside": f"{root}/claude-a/../work",
        "symlink out": str(root / "link"),
        "sibling prefix": str(tmp_path / "accounts-evil"),
        "missing": str(root / "nope"),
        "nested": str(root / "claude-a" / "nested"),
        "the root": str(root),
        "outside": str(outside),
    }
    for argv in (("--print", "hi"), ("auth", "login"), ("auth", "status")):
        for label, value in cases.items():
            proc = claude_worker(
                {"SB_ACCOUNTS_ROOT": str(root), "CLAUDE_CONFIG_DIR": value}, *argv
            )
            assert proc.returncode == 64, (label, argv, proc.stderr)
            assert proc.stderr.startswith("claude-worker: "), (label, proc.stderr)
            assert "/" not in proc.stderr.removeprefix("claude-worker: "), (
                label,
                proc.stderr,
            )
        assert not (root / "nope").exists()
        for good in ("claude-a", "work"):
            # passes validation, then fails on the absent pinned binary
            ok = claude_worker(
                {"SB_ACCOUNTS_ROOT": str(root), "CLAUDE_CONFIG_DIR": str(root / good)},
                *argv,
            )
            assert ok.returncode != 64, (good, ok.stderr)
            assert not ok.stderr.startswith("claude-worker: "), ok.stderr


def test_claude_worker_version_needs_no_config_dir():
    # doctor's `worker cli` check runs `--version` without an account.
    proc = claude_worker({}, "--version")
    assert proc.returncode != 64 and not proc.stderr.startswith("claude-worker: ")


# M3c final fixes: the account-free `--version` path takes exactly one
# argument (as codex-worker's). Failure mode: `--version <anything>` (or
# `-v --print ...`) reaches the CLI with no account check.
@pytest.mark.parametrize(
    "argv", [("--version", "--print", "hi"), ("-v", "x"), ("--version", "")]
)
def test_claude_worker_version_takes_exactly_one_argument(argv):
    proc = claude_worker({}, *argv)
    assert proc.returncode == 64, proc.stderr
    assert proc.stderr.startswith("claude-worker: ")
    assert claude_worker({}, "-v").returncode != 64


def test_claude_worker_checks_the_config_dir_before_the_binary():
    lines = keys(DEPLOY / "claude-worker")
    final = lines.index('exec "$CLAUDE_BIN" "$@"')
    before = lines[:final]
    check = 'account_dir_check "$CLAUDE_CONFIG_DIR" CLAUDE_CONFIG_DIR'
    assert check in before  # the run path passes the shared check
    assert 'export CLAUDE_CONFIG_DIR="$real"' in before
    assert before.index(check) < before.index('export CLAUDE_CONFIG_DIR="$real"')
    start = lines.index('if [[ "${1:-}" == --sb-fingerprint ]]; then')
    assert before.index(check) < start  # and so does the fingerprint


def test_claude_worker_helpers_share_one_root_and_one_check():
    # Merge of M3c Task 6 fixes into Task 7: one ROOT and one config-dir check
    # run before every helper block and the CLI; no block defines its own
    # root or refusal function (a copy could drift and loosen).
    lines = keys(DEPLOY / "claude-worker")
    root_line = 'ROOT="${SB_ACCOUNTS_ROOT:-/srv/switchboard/accounts}"'
    assert [line for line in lines if line.startswith("ROOT=")] == [root_line]
    root_check = (
        'root_real=$(realpath -- "$ROOT" 2>/dev/null)'
        ' || refuse "the accounts root does not exist"'
    )
    assert [ln for ln in lines if "realpath" in ln and "$ROOT" in ln] == [root_check]
    assert [line for line in lines if line.endswith("() {")] == [
        "refuse() {",
        "account_dir_check() {",
    ]
    check = lines.index('account_dir_check "$CLAUDE_CONFIG_DIR" CLAUDE_CONFIG_DIR')
    root_at = lines.index(root_line)
    version = lines.index('1:-v|1:--version) exec "$CLAUDE_BIN" "$@" ;;')
    assert version < root_at < lines.index("account_dir_check() {") < check
    for helper in ("--sb-fingerprint", "--sb-session-copy"):
        start = lines.index(f'if [[ "${{1:-}}" == {helper} ]]; then')
        assert check < start, helper
    assert check < lines.index('exec "$CLAUDE_BIN" "$@"')


# M4 Task 10: the sudoers file and codex-worker for delivery. Failure modes:
# (1) sudo's env_reset drops GIT_CONFIG_KEY_3/4 (the read-only pin's two
# safe.directory pairs), so codex-worker sees GIT_CONFIG_COUNT=5 with unset
# pairs and refuses every read-only Codex run; (2) the check-worker rule keeps
# variables (SB_WORKTREES_ROOT, SB_MASK_DIRS, SB_WORK_GROUP are test knobs of
# the wrapper; kept, the daemon could move its roots or masks), names another
# path or another user, or env_reset is turned off; (3) codex-worker admits a
# safe.directory naming anything but this run's own work tree or repository
# (`*`, /etc, another task's checkout, another repo, a relative path, `..`),
# which would widen what sbcodex's git trusts; (4) safe.directory without a
# git pin; (5) the dotted workspace names of M4 (t_<id>.plan, .c1.review) are
# refused as a TMPDIR, so read-only Codex steps cannot start.
def test_sudoers_m4_lines() -> None:
    text = (DEPLOY / "sudoers").read_text()
    # M4 security review: pair 5 (useReplaceRefs); final review: pair 6
    for n in (3, 4, 5, 6):
        # M4S Task 10, a deliberate change: 3 (was 2), the launcher's line
        # keeps the union of both wrappers' lists.
        assert text.count(f"GIT_CONFIG_KEY_{n} GIT_CONFIG_VALUE_{n}") == 3
    assert f"switchboard ALL=(sbworker) NOPASSWD: {CHECK_WORKER}" in text
    assert f"Defaults!{CHECK_WORKER}" not in text
    assert "!env_reset" not in text and "setenv" not in text.lower()
    for name in ("SB_MASK_DIRS", "SB_WORK_GROUP", "SB_WORKTREES_ROOT"):
        assert name not in text, name
    # the comment says what a read-only run sets (M4 final security review:
    # 0..6, core.commitGraph=false)
    assert "n = 0..6" in text


def test_codex_worker_safe_directory_only_for_its_own_run(tmp_path: Path) -> None:
    from switchboard.core.worktrees import build_git_env, readonly_git_env

    copy, home, git_dir, wt = wrapper_with_git_roots(tmp_path)
    (git_dir / "config").write_text("[core]\n\tbare = false\n")
    (git_dir / "worktrees" / "t1" / "commondir").write_text("../..\n")
    ro, _ = readonly_git_env(git_dir, wt)
    assert run_git_copy(copy, home, ro).returncode != 64  # its own two entries pass
    pair_keys = [k for k, v in ro.items() if v == "safe.directory"]
    assert len(pair_keys) == 2
    key = pair_keys[0].replace("KEY", "VALUE")
    other_task = wt.parent / "t2"
    other_task.mkdir()
    other_repo = git_dir.parent.parent / "other"
    (other_repo / ".git").mkdir(parents=True)
    (tmp_path / "link").symlink_to("/etc")
    bad = {
        "elsewhere": "/etc",
        "wildcard": "*",
        "relative": "app/t1",
        "another task": str(other_task),
        "another repo": str(other_repo),
        "traversal": f"{other_task}/../t1",
        "symlink out": str(tmp_path / "link"),
        "missing": str(wt.parent / "t9"),
        "the .git dir": str(git_dir),
        "empty": "",
    }
    for label, value in bad.items():
        proc = run_git_copy(copy, home, {**ro, key: value})
        assert proc.returncode == 64, (label, proc.stderr)
        assert "safe.directory" in proc.stderr, label
    # Never without the pin it belongs to.
    unpinned = {
        "GIT_CONFIG_COUNT": "1",
        "GIT_CONFIG_KEY_0": "safe.directory",
        "GIT_CONFIG_VALUE_0": str(wt),
    }
    proc = run_git_copy(copy, home, unpinned)
    assert proc.returncode == 64 and "safe.directory" in proc.stderr
    # The build pin may carry this run's entry too, never another path.
    build = build_git_env(git_dir, wt)
    widened = {
        **build,
        "GIT_CONFIG_COUNT": "3",
        "GIT_CONFIG_KEY_2": "safe.directory",
        "GIT_CONFIG_VALUE_2": str(wt),
    }
    assert run_git_copy(copy, home, widened).returncode != 64
    widened["GIT_CONFIG_VALUE_2"] = "/etc"
    assert run_git_copy(copy, home, widened).returncode == 64
    # An eighth pair is still refused by the count (M4 final security review:
    # the read-only pin has seven since core.commitGraph=false).
    eight = {**ro, "GIT_CONFIG_COUNT": "8", "GIT_CONFIG_KEY_7": "core.pager",
             "GIT_CONFIG_VALUE_7": "cat"}  # fmt: skip
    proc = run_git_copy(copy, home, eight)
    assert proc.returncode == 64 and "GIT_CONFIG_COUNT" in proc.stderr


def test_codex_worker_hands_codex_the_resolved_safe_directory(tmp_path: Path) -> None:
    """What reaches Codex: the pairs as validated, a symlinked spelling of
    the work tree resolved to the real path git compares against."""
    from switchboard.core.worktrees import readonly_git_env

    copy, home, git_dir, wt = wrapper_with_git_roots(tmp_path)
    (git_dir / "config").write_text("[core]\n\tbare = false\n")
    (git_dir / "worktrees" / "t1" / "commondir").write_text("../..\n")
    fake = tmp_path / "fake-codex"
    fake.write_text("#!/bin/sh\nenv\n")
    fake.chmod(0o755)
    text = copy.read_text()
    line = "CODEX_BIN=/opt/switchboard/codex/codex"
    assert line in text
    copy.write_text(text.replace(line, f"CODEX_BIN={fake}"))
    (tmp_path / "wt-link").symlink_to(wt)
    ro, _ = readonly_git_env(git_dir, wt)
    # M4 security review: core.useReplaceRefs=false is pair 3; final security
    # review: core.commitGraph=false is pair 4, so the two safe.directory
    # pairs moved to 5 and 6 (count 7).
    ro["GIT_CONFIG_VALUE_5"] = str(tmp_path / "wt-link")
    proc = run_git_copy(copy, home, ro)
    assert proc.returncode == 0, proc.stderr
    seen = dict(ln.split("=", 1) for ln in proc.stdout.splitlines() if "=" in ln)
    assert seen["GIT_CONFIG_COUNT"] == "7"
    assert seen["GIT_CONFIG_KEY_3"] == "core.useReplaceRefs"
    assert seen["GIT_CONFIG_VALUE_3"] == "false"
    assert seen["GIT_CONFIG_KEY_4"] == "core.commitGraph"
    assert seen["GIT_CONFIG_VALUE_4"] == "false"
    assert seen["GIT_CONFIG_KEY_5"] == seen["GIT_CONFIG_KEY_6"] == "safe.directory"
    assert seen["GIT_CONFIG_VALUE_5"] == str(wt)
    assert seen["GIT_CONFIG_VALUE_6"] == str(git_dir.parent)
    assert seen["GIT_NO_REPLACE_OBJECTS"] == "1"
    assert seen["GIT_GRAFT_FILE"] == "/dev/null"


def test_codex_worker_accepts_workspace_tmpdirs(tmp_path: Path) -> None:
    copy, worktrees, home = wrapper_with_roots(tmp_path)
    good = [
        worktrees / "app" / "t_0123456789ab.plan" / ".switchboard" / "tmp",
        worktrees / "app" / "t_0123456789ab.c1.review" / ".switchboard" / "tmp",
    ]
    nested = worktrees / "app" / "t_x" / "sub" / ".switchboard" / "tmp"
    for path in (*good, nested):
        path.mkdir(parents=True)

    def run(tmpdir: Path) -> subprocess.CompletedProcess:
        env = {"PATH": "/usr/bin:/bin", "CODEX_HOME": str(home), "TMPDIR": str(tmpdir)}
        return subprocess.run(
            ["bash", str(copy), "app-server", "--listen", "stdio://"],
            env=env,
            capture_output=True,
            text=True,
        )

    for path in good:
        proc = run(path)
        assert proc.returncode != 64, (path, proc.stderr)
    proc = run(nested)
    assert proc.returncode == 64 and "TMPDIR" in proc.stderr


# M4 Task 5: the check-worker wrapper. Failure modes: (1) a checkout outside
# <worktrees>/<repo>/<task>.c<N>.check(-k), or a symlink that resolves
# elsewhere, is sandboxed with the worker's rights; (2) a checkout whose group
# is not the worker group BY NAME passes (the old -O/-G test passed for any
# group sbworker is in; plan review I2); (3) an absolute or `..` cwd, a
# timeout of 0 or 7201, a network flag other than 0/1 or a missing `--` gets
# through; (4) a refusal for an earlier reason passes a test meant for a
# later one (every refusal test asserts its own message); (5) a worktrees
# root given through a symlink (macOS /var -> /private/var) never matches;
# (6) the sandbox keeps the network, the environment, or the accounts / gh /
# state dirs visible; (7) the hop runs anything but the fixed wrapper path.
CHECK = DEPLOY / "check-worker"
# Plan review I2: the wrapper is a Linux host script (GNU `stat -c`, `timeout`,
# bubblewrap). Refusals decided before the group check run everywhere; the
# ones after it, and the run path, are Linux-only.
linux_only = pytest.mark.skipif(sys.platform != "linux", reason="GNU stat/timeout")


def _check(tmp_path, *args, root=None):
    wt = root or tmp_path / "worktrees"
    masks = " ".join(str(tmp_path / m) for m in ("accounts", "gh", "state"))
    group = grp.getgrgid(os.stat(tmp_path).st_gid).gr_name
    env = {
        **os.environ,
        "SB_WORKTREES_ROOT": str(wt),
        "SB_MASK_DIRS": masks,
        "SB_WORK_GROUP": group,
        "PATH": f"{tmp_path / 'bin'}{os.pathsep}{os.environ['PATH']}",
    }
    return subprocess.run(
        ["bash", str(CHECK), *args], env=env, capture_output=True, text=True
    )


@pytest.fixture
def wrapper_env(tmp_path):
    (tmp_path / "bin").mkdir()
    for m in ("accounts", "gh", "state"):
        (tmp_path / m).mkdir()
    fake = tmp_path / "bin" / "bwrap"
    fake.write_text(f'#!/bin/sh\necho "$@" > {tmp_path}/bwrap.argv\nexit 0\n')
    fake.chmod(0o755)
    good = tmp_path / "worktrees" / "app" / "t_0123456789ab.c1.check"
    good.mkdir(parents=True)
    return good


@pytest.mark.parametrize(
    ("bad", "message"),
    [
        (["run", "/etc", ".", "10", "0", "--", "true"], "checkout must be"),
        (["run", "{good}/../../x", ".", "10", "0", "--", "true"], "checkout"),
        (
            [
                "run",
                "{tmp}/worktrees/app/t_0123456789ab.c1.review",
                ".",
                "10",
                "0",
                "--",
                "true",
            ],
            "checkout must be",
        ),
        (
            ["run", "{tmp}/worktrees/escape", ".", "10", "0", "--", "true"],
            "checkout must be",
        ),
        (["run", "{good}", ".", "10", "0", "true", "x"], "missing --"),
        (["exec", "{good}", ".", "10", "0", "--", "true"], "mode must be"),
        (["run", "{good}", ".", "10", "0", "--"], "usage"),
        pytest.param(
            ["run", "{good}", "../x", "10", "0", "--", "true"],
            "cwd must be",
            marks=linux_only,
        ),
        pytest.param(
            ["run", "{good}", "/etc", "10", "0", "--", "true"],
            "cwd must be",
            marks=linux_only,
        ),
        pytest.param(
            ["run", "{good}", ".", "0", "0", "--", "true"],
            "timeout must be",
            marks=linux_only,
        ),
        pytest.param(
            ["run", "{good}", ".", "7201", "0", "--", "true"],
            "timeout must be",
            marks=linux_only,
        ),
        pytest.param(
            ["run", "{good}", ".", "10", "2", "--", "true"],
            "network must be",
            marks=linux_only,
        ),
    ],
)
def test_check_worker_refuses(tmp_path, wrapper_env, bad, message):
    (tmp_path / "worktrees" / "app" / "t_0123456789ab.c1.review").mkdir()
    # A symlink inside the root whose target is outside it.
    (tmp_path / "outside").mkdir()
    (tmp_path / "worktrees" / "escape").symlink_to(tmp_path / "outside")
    args = [
        a.replace("{good}", str(wrapper_env)).replace("{tmp}", str(tmp_path))
        for a in bad
    ]
    res = _check(tmp_path, *args)
    assert res.returncode == 64 and not (tmp_path / "bwrap.argv").exists()
    assert message in res.stderr, res.stderr  # this reason, not an earlier one


def test_check_worker_refuses_a_checkout_symlinked_out_of_the_root(
    tmp_path, wrapper_env
):
    # The link sits where a checkout would, but resolves outside the root.
    elsewhere = tmp_path / "elsewhere" / "app" / "t_0123456789ab.c2.check"
    elsewhere.mkdir(parents=True)
    link = tmp_path / "worktrees" / "app" / "t_0123456789ab.c2.check"
    link.symlink_to(elsewhere)
    res = _check(tmp_path, "run", str(link), ".", "10", "0", "--", "true")
    assert res.returncode == 64 and "checkout must be" in res.stderr


@linux_only
def test_check_worker_refuses_another_group(tmp_path, wrapper_env):
    res = subprocess.run(
        ["bash", str(CHECK), "run", str(wrapper_env), ".", "10", "0", "--", "true"],
        capture_output=True,
        text=True,
        env={
            **os.environ,
            "SB_WORKTREES_ROOT": str(tmp_path / "worktrees"),
            "SB_WORK_GROUP": "definitely-not-this-group",
        },
    )
    assert res.returncode == 64 and "group" in res.stderr


@linux_only
def test_check_worker_masks_secrets_and_net(tmp_path, wrapper_env):
    res = _check(
        tmp_path, "run", str(wrapper_env), ".", "10", "0", "--", "uv", "run", "pytest"
    )
    assert res.returncode == 0, res.stderr
    argv = (tmp_path / "bwrap.argv").read_text()
    for needle in (
        "--unshare-net",
        "--clearenv",
        "--die-with-parent",
        f"--tmpfs {tmp_path}/accounts",
        f"--tmpfs {tmp_path}/gh",
        f"--tmpfs {tmp_path}/state",
        # M4 final security review (M9), a deliberate change: the command
        # runs behind the in-sandbox mkdir of HOME and TMPDIR.
        "-- /bin/sh -c ",
        " sh uv run pytest",
    ):
        assert needle in argv, needle
    assert argv.index(f"--tmpfs {tmp_path}/state") < argv.index("--bind ")
    # M4S Task 9, a deliberate change: `network 1` is refused (pinned in the
    # M4S block below), so the preflight is checked offline (was: with 1,
    # asserting --unshare-net absent).
    _check(tmp_path, "preflight", str(wrapper_env), ".", "10", "0", "--", "x")
    argv = (tmp_path / "bwrap.argv").read_text()
    assert "--unshare-net" in argv and argv.rstrip().endswith("-- /bin/true")


@linux_only
def test_check_worker_resolves_a_symlinked_root(tmp_path, wrapper_env):
    (tmp_path / "root-link").symlink_to(tmp_path / "worktrees")
    via_link = tmp_path / "root-link" / "app" / "t_0123456789ab.c1.check"
    res = _check(
        tmp_path,
        "run",
        str(via_link),
        ".",
        "10",
        "0",
        "--",
        "true",
        root=tmp_path / "root-link",
    )
    assert res.returncode == 0, res.stderr


def test_check_worker_cli_execs_the_fixed_wrapper() -> None:
    lines = keys(DEPLOY / "check-worker-cli")
    assert f'exec /usr/bin/sudo -n -u sbworker -- {CHECK_WORKER} "$@"' in lines


def test_packaged_macos_profile_matches_deploy_copy() -> None:
    from switchboard.workflow.validation import MACOS_PROFILE

    assert (DEPLOY / "check-worker.sb").read_text() == MACOS_PROFILE


# end M4 Task 5


# M4 final security review (M9). Failure mode (written before the code):
# check-worker ran `mkdir -p <checkout>/.switchboard/home ...` as sbworker
# OUTSIDE bubblewrap, so a committed `.switchboard` symlink made it create
# directories wherever sbworker can write. The mkdir now runs inside the
# sandbox (read-only /, only the checkout writable), like the laptop runners.
def test_check_worker_makes_its_scratch_dirs_inside_the_sandbox() -> None:
    from switchboard.workflow.validation import SCRATCH_SH

    text = (DEPLOY / "check-worker").read_text()
    code = [ln for ln in text.splitlines() if not ln.lstrip().startswith("#")]
    mkdirs = [ln for ln in code if "mkdir" in ln]
    assert mkdirs == [f"SCRATCH='{SCRATCH_SH}'"], mkdirs
    assert any(
        'bwrap "${args[@]}" -- /bin/sh -c "$SCRATCH" sh "$@"' in ln for ln in code
    )


@linux_only
def test_check_worker_never_follows_a_committed_switchboard_link(tmp_path, wrapper_env):
    outside = tmp_path / "sbworker-writable"
    outside.mkdir()
    (wrapper_env / ".switchboard").symlink_to(outside)
    res = _check(tmp_path, "run", str(wrapper_env), ".", "10", "0", "--", "true")
    assert res.returncode == 0, res.stderr
    assert list(outside.iterdir()) == []  # nothing made outside the sandbox
    argv = (tmp_path / "bwrap.argv").read_text()
    assert 'mkdir -p -- "$HOME" "$TMPDIR"' in argv


# M4L Task 9: the check-worker masks the Linear key dir by default. Failure
# modes: (1) the default SB_MASK_DIRS line lacks /srv/switchboard/linear, so a
# validation command (candidate code, as sbworker in bubblewrap) sees the
# daemon's Linear dir; (2) the tests above always set SB_MASK_DIRS, so the
# default line is never run: this one runs the wrapper's own line with the
# knob unset, on every platform; (3) the default drifts from the dir `linear
# login` uses on a server (linear.auth.SERVER_DIR) or drops an M4 mask.
def _default_masks(env: dict[str, str]) -> list[str]:
    lines = [
        ln
        for ln in CHECK.read_text().splitlines()
        if ln.startswith("read -r -a MASKS <<< ")
    ]
    assert len(lines) == 1, lines
    script = lines[0] + '\nprintf "%s\\n" "${MASKS[@]}"\n'
    proc = subprocess.run(
        ["bash", "-c", script], env=env, capture_output=True, text=True, check=True
    )
    return proc.stdout.splitlines()


def test_check_worker_masks_the_linear_dir_by_default() -> None:
    from switchboard.linear.auth import SERVER_DIR

    env = {k: v for k, v in os.environ.items() if k != "SB_MASK_DIRS"}
    assert _default_masks(env) == [
        "/srv/switchboard/accounts",
        "/srv/switchboard/gh",
        str(SERVER_DIR),
        "/var/lib/switchboard",
    ]
    assert str(SERVER_DIR) == "/srv/switchboard/linear"
    # The test knob still replaces the whole list.
    assert _default_masks({**env, "SB_MASK_DIRS": "/a /b"}) == ["/a", "/b"]


# end M4L Task 9


# M4S Task 8: codex-worker admits the build pin's credential-helper reset.
# Failure modes: (1) the wrapper refuses the reset, so every Codex build run
# fails once the daemon sends five build pairs; (2) it admits a helper value
# (`credential.helper=store`, `!sh -c ...`), letting the daemon run a program
# as sbcodex or plant a helper; (3) it admits a URL-scoped helper key; (4)
# the five build pairs or the seven read-only ones fall outside the count
# bound; (5) sudo drops pair 4 (the reset) of a build run; (6) the sudoers
# comment no longer says what a build run sets.
def test_codex_worker_admits_only_the_empty_credential_helper(tmp_path: Path) -> None:
    from switchboard.core.worktrees import build_git_env, readonly_git_env

    copy, home, git_dir, wt = wrapper_with_git_roots(tmp_path)
    (git_dir / "config").write_text("[core]\n\tbare = false\n")
    (git_dir / "worktrees" / "t1" / "commondir").write_text("../..\n")
    build = build_git_env(git_dir, wt)
    ro, _ = readonly_git_env(git_dir, wt)
    assert build["GIT_CONFIG_COUNT"] == "5" and ro["GIT_CONFIG_COUNT"] == "7"
    assert (build["GIT_CONFIG_KEY_4"], build["GIT_CONFIG_VALUE_4"]) == (
        "credential.helper",
        "",
    )
    for env in (build, ro):
        ok = run_git_copy(copy, home, env)
        assert ok.returncode != 64, ok.stderr
    bad = {
        "store": {**build, "GIT_CONFIG_VALUE_4": "store"},
        "shell helper": {**build, "GIT_CONFIG_VALUE_4": "!sh -c 'touch /tmp/x'"},
        "osxkeychain": {**build, "GIT_CONFIG_VALUE_4": "osxkeychain"},
        "url-scoped key": {
            **build,
            "GIT_CONFIG_KEY_4": "credential.https://github.com.helper",
        },
        "another credential key": {
            **build,
            "GIT_CONFIG_KEY_4": "credential.username",
            "GIT_CONFIG_VALUE_4": "",
        },
        "a sixth pair": {**build, "GIT_CONFIG_COUNT": "6"},
    }
    for label, env in bad.items():
        proc = run_git_copy(copy, home, env)
        assert proc.returncode == 64, (label, proc.stderr)
        assert "GIT_" in proc.stderr, label


def test_codex_worker_hands_codex_the_empty_reset(tmp_path: Path) -> None:
    from switchboard.core.worktrees import build_git_env

    copy, home, git_dir, wt = wrapper_with_git_roots(tmp_path)
    (git_dir / "config").write_text("[core]\n\tbare = false\n")
    (git_dir / "worktrees" / "t1" / "commondir").write_text("../..\n")
    fake = tmp_path / "fake-codex"
    fake.write_text("#!/bin/sh\nenv\n")
    fake.chmod(0o755)
    text = copy.read_text()
    line = "CODEX_BIN=/opt/switchboard/codex/codex"
    assert line in text
    copy.write_text(text.replace(line, f"CODEX_BIN={fake}"))
    proc = run_git_copy(copy, home, build_git_env(git_dir, wt))
    assert proc.returncode == 0, proc.stderr
    lines = proc.stdout.splitlines()
    assert "GIT_CONFIG_COUNT=5" in lines
    assert "GIT_CONFIG_KEY_4=credential.helper" in lines
    assert "GIT_CONFIG_VALUE_4=" in lines  # set, and empty


def test_sudoers_keeps_the_build_reset_pair() -> None:
    text = (DEPLOY / "sudoers").read_text()
    for wrapper in (WORKER, CODEX_WORKER):
        line = next(
            x for x in keys(DEPLOY / "sudoers") if x.startswith(f"Defaults!{wrapper} ")
        )
        kept = line.split('env_keep += "')[1].removesuffix('"').split()
        assert {"GIT_CONFIG_KEY_4", "GIT_CONFIG_VALUE_4"} <= set(kept), wrapper
    assert "n = 0..4; n = 4 is credential.helper=" in text
    readme = (DEPLOY / "README.md").read_text()
    assert "`credential.helper=`" in readme


# end M4S Task 8


# M4S Task 9: validation is always offline. Failure modes: (1) the wrapper
# still accepts `network 1` (run or preflight) and starts bwrap with the
# network; (2) the refusal comes after the group check, so it is only ever
# exercised on Linux (it is checked first, so it runs on every platform);
# (3) the refusal text echoes a value or is not the constant; (4)
# `--unshare-net` is added conditionally, so a later edit can drop it.
@pytest.mark.parametrize("mode", ["run", "preflight"])
def test_check_worker_refuses_network_1(tmp_path, wrapper_env, mode):
    res = _check(tmp_path, mode, str(wrapper_env), ".", "10", "1", "--", "true")
    assert res.returncode == 64 and not (tmp_path / "bwrap.argv").exists()
    assert res.stderr == (
        "check-worker: network must be 0 (M4S: validation is offline)\n"
    )


def test_check_worker_always_unshares_the_net() -> None:
    lines = [ln.strip() for ln in CHECK.read_text().splitlines()]
    assert "args+=(--unshare-net)" in lines
    assert not [ln for ln in lines if "--unshare-net" in ln and "||" in ln]
    assert not [ln for ln in lines if "--unshare-net" in ln and "network" in ln]


@linux_only
def test_check_worker_network_0_runs_offline(tmp_path, wrapper_env):
    for mode in ("run", "preflight"):
        res = _check(tmp_path, mode, str(wrapper_env), ".", "10", "0", "--", "true")
        assert res.returncode == 0, res.stderr
        assert "--unshare-net" in (tmp_path / "bwrap.argv").read_text()


# end M4S Task 9


# M4R Task 7: `check-worker hook` runs ONE operator workspace hook in the
# BUILD worktree (<worktrees>/<repo>/t_<12 hex>), offline, with the same
# masks and fixed env as `run`. Failure modes: (1) `hook` accepts a check
# checkout, a dir inside the worktree, the repo dir, the root, a name that is
# not a task id, or a symlink resolving out of the root, so a workspace hook
# runs with sbworker's rights somewhere else; (2) `run`/`preflight` start
# accepting a build worktree; (3) `hook` opens the network (`network 1`), or
# a later edit makes --unshare-net conditional on the mode; (4) a timeout of
# 0, 3601, a leading zero (bash reads 0600 as octal) or a non-number gets
# through, or bash arithmetic evaluates it (`x[$(id)]`) or prints it instead
# of the constant refusal; (5) a refusal echoes a path or a value, or exits
# other than 64; (6) the hook mode skips the group check or the cwd checks;
# (7) the hook is not run behind `timeout --kill-after=10 <timeout>` and the
# in-sandbox scratch mkdir.
HOOK_WT = "t_0123456789ab"


@pytest.fixture
def hook_env(tmp_path, wrapper_env):
    """wrapper_env plus a build worktree, a recording `timeout` and (off
    Linux, where `stat -c` is GNU) a `stat` answering the group by name."""
    wt = tmp_path / "worktrees" / "app" / HOOK_WT
    wt.mkdir()
    timeout = tmp_path / "bin" / "timeout"
    timeout.write_text(
        "#!/bin/sh\n"
        '[ "$1" = "--kill-after=10" ] || exit 99\n'
        f'echo "$2" > {tmp_path}/timeout.arg\n'
        "shift 2\n"
        'exec "$@"\n'
    )
    timeout.chmod(0o755)
    if sys.platform != "linux":
        group = grp.getgrgid(os.stat(tmp_path).st_gid).gr_name
        fake_stat = tmp_path / "bin" / "stat"
        fake_stat.write_text(
            f'#!/bin/sh\n[ "$1" = "-c" ] && [ "$2" = "%G" ] || exit 2\necho {group}\n'
        )
        fake_stat.chmod(0o755)
    return wt


def test_check_worker_hook_runs_in_the_build_worktree(tmp_path, hook_env):
    res = _check(
        tmp_path, "hook", str(hook_env), ".", "600", "0", "--", "make", "bootstrap"
    )
    assert res.returncode == 0, res.stderr
    argv = (tmp_path / "bwrap.argv").read_text()
    real = os.path.realpath(hook_env)
    for needle in (
        "--unshare-net",
        "--clearenv",
        "--die-with-parent",
        "--unshare-pid",
        f"--tmpfs {tmp_path}/accounts",
        f"--tmpfs {tmp_path}/gh",
        f"--tmpfs {tmp_path}/state",
        f"--bind {real} {real}",
        f"--chdir {real}",
        f"--setenv HOME {real}/.switchboard/home",
        f"--setenv TMPDIR {real}/.switchboard/tmp",
        "-- /bin/sh -c ",
        " sh make bootstrap",
    ):
        assert needle in argv, needle
    assert argv.index(f"--tmpfs {tmp_path}/state") < argv.index("--bind ")
    assert (tmp_path / "timeout.arg").read_text().strip() == "600"
    # Its preflight is the same mode running /bin/true.
    res = _check(tmp_path, "hook", str(hook_env), ".", "3600", "0", "--", "/bin/true")
    assert res.returncode == 0, res.stderr
    assert (tmp_path / "bwrap.argv").read_text().rstrip().endswith("sh /bin/true")
    assert (tmp_path / "timeout.arg").read_text().strip() == "3600"


def test_check_worker_hook_runs_in_a_sub_directory(tmp_path, hook_env):
    (hook_env / "web").mkdir()
    res = _check(tmp_path, "hook", str(hook_env), "web", "10", "0", "--", "true")
    assert res.returncode == 0, res.stderr
    real = os.path.realpath(hook_env)
    assert f"--chdir {real}/web" in (tmp_path / "bwrap.argv").read_text()


HOOK_WT_RULE = "hook worktree must be <worktrees>/<repo>/<task>"
HOOK_TIMEOUT_RULE = "hook timeout must be 1..3600"


@pytest.mark.parametrize(
    ("args", "message"),
    [
        (["hook", "{root}/app/" + HOOK_WT + ".c1.check", ".", "10", "0"], HOOK_WT_RULE),
        (["hook", "{root}/app/x", ".", "10", "0"], HOOK_WT_RULE),
        (["hook", "{root}/app/" + HOOK_WT + "/sub", ".", "10", "0"], HOOK_WT_RULE),
        (["hook", "{root}/app", ".", "10", "0"], HOOK_WT_RULE),
        (["hook", "{root}", ".", "10", "0"], HOOK_WT_RULE),
        (["hook", "{root}/app/t_ffffffffffff", ".", "10", "0"], HOOK_WT_RULE),
        (
            ["hook", "{root}/app/t_aaaaaaaaaaaa", ".", "10", "0"],
            "checkout does not exist",
        ),
        (
            ["hook", "{wt}", ".", "10", "1"],
            "network must be 0 (M4S: validation is offline)",
        ),
        (["hook", "{wt}", ".", "3601", "0"], HOOK_TIMEOUT_RULE),
        (["hook", "{wt}", ".", "0", "0"], HOOK_TIMEOUT_RULE),
        (["hook", "{wt}", ".", "0600", "0"], HOOK_TIMEOUT_RULE),
        (["hook", "{wt}", ".", "09", "0"], HOOK_TIMEOUT_RULE),
        (["hook", "{wt}", ".", "1e3", "0"], HOOK_TIMEOUT_RULE),
        (["hook", "{wt}", ".", "x[$(id)]", "0"], HOOK_TIMEOUT_RULE),
        (
            ["run", "{wt}", ".", "10", "0"],
            "checkout must be <worktrees>/<repo>/<task>.c<N>.check",
        ),
        (
            ["preflight", "{wt}", ".", "10", "0"],
            "checkout must be <worktrees>/<repo>/<task>.c<N>.check",
        ),
        (["exec", "{wt}", ".", "10", "0"], "mode must be preflight, run or hook"),
    ],
)
def test_check_worker_hook_refusals(tmp_path, hook_env, args, message):
    root = tmp_path / "worktrees"
    # A task-shaped name inside the root that resolves outside it.
    (tmp_path / "outside").mkdir()
    (root / "app" / "t_ffffffffffff").symlink_to(tmp_path / "outside")
    (root / "app" / f"{HOOK_WT}.c1.check").mkdir(exist_ok=True)
    (hook_env / "sub").mkdir()
    (root / "app" / "x").mkdir()
    argv = [a.replace("{root}", str(root)).replace("{wt}", str(hook_env)) for a in args]
    res = _check(tmp_path, *argv, "--", "true")
    assert res.returncode == 64 and not (tmp_path / "bwrap.argv").exists()
    assert res.stderr == f"check-worker: {message}\n"  # constant, this reason
    assert not (tmp_path / "timeout.arg").exists()


def test_check_worker_hook_judges_a_link_by_where_it_resolves(tmp_path, hook_env):
    # A task-shaped link in the root whose target is a task-shaped dir
    # elsewhere: only a build worktree OF THE ROOT is accepted.
    elsewhere = tmp_path / "elsewhere" / "app" / "t_bbbbbbbbbbbb"
    elsewhere.mkdir(parents=True)
    link = tmp_path / "worktrees" / "app" / "t_bbbbbbbbbbbb"
    link.symlink_to(elsewhere)
    res = _check(tmp_path, "hook", str(link), ".", "10", "0", "--", "true")
    assert res.returncode == 64
    assert res.stderr == f"check-worker: {HOOK_WT_RULE}\n"


def test_check_worker_hook_refuses_a_cwd_leaving_the_worktree(tmp_path, hook_env):
    (tmp_path / "outside").mkdir()
    (hook_env / "out").symlink_to(tmp_path / "outside")
    for cwd, message in (
        ("../x", "cwd must be relative, without '..'"),
        ("/etc", "cwd must be relative, without '..'"),
        ("out", "cwd leaves the checkout"),
    ):
        res = _check(tmp_path, "hook", str(hook_env), cwd, "10", "0", "--", "true")
        assert res.returncode == 64, cwd
        assert res.stderr == f"check-worker: {message}\n", cwd


@linux_only
def test_check_worker_hook_keeps_the_group_check(tmp_path, hook_env):
    res = subprocess.run(
        ["bash", str(CHECK), "hook", str(hook_env), ".", "10", "0", "--", "true"],
        capture_output=True,
        text=True,
        env={
            **os.environ,
            "SB_WORKTREES_ROOT": str(tmp_path / "worktrees"),
            "SB_WORK_GROUP": "definitely-not-this-group",
        },
    )
    assert res.returncode == 64 and "group" in res.stderr


def test_check_worker_hook_mode_is_fenced_and_offline() -> None:
    text = CHECK.read_text()
    assert text.count("# M4R Task 7") == text.count("# end M4R Task 7") >= 1
    code = [ln.strip() for ln in text.splitlines() if not ln.lstrip().startswith("#")]
    # One unconditional --unshare-net for every mode, hook included.
    assert [ln for ln in code if "--unshare-net" in ln] == ["args+=(--unshare-net)"]
    # sudoers is unchanged: the hook mode is the same binary, no env_keep.
    assert "check-worker env_keep" not in (DEPLOY / "sudoers").read_text()


# end M4R Task 7


# M4S final fix B (C2, the Unix-socket DNS bypass). Failure modes, written
# before the code: (1) a network namespace (bwrap --unshare-net) does not
# isolate Unix sockets that have a filesystem path, so a validation command
# still connects to /run/dbus/system_bus_socket or systemd-resolved's
# /run/systemd/resolve/io.systemd.Resolve and resolves `<data>.attacker.tld`
# through the host; (2) /var/run is masked through its symlink only, so a
# host whose /var/run is a real directory keeps /var/run/docker.sock and
# friends; (3) a socket directory outside /run (LXD, Incus) stays reachable;
# (4) a symlink in the list is mounted over (bwrap would follow it), or a
# missing one breaks the command; (5) the masks come after the checkout bind
# (a checkout under one would vanish) or a test knob can drop them on the
# host; (6) the wrapper's list drifts from the laptop runner's
# (workflow/validation.SOCKET_DIRS). /tmp (X11, ICE) is already a private
# tmpfs.
SOCKET_LOOP = 'for d in "${SOCKET_DIRS[@]}"; do'


def socket_mask_args(dirs: list[str]) -> list[str]:
    """What check-worker's socket-dir loop adds for `dirs`: its own lines,
    run by bash with the list replaced (every platform)."""
    lines = CHECK.read_text().splitlines()
    start = lines.index(SOCKET_LOOP)
    end = next(i for i in range(start, len(lines)) if lines[i] == "done")
    script = "\n".join(
        [
            "args=()",
            "SOCKET_DIRS=(" + " ".join(f"'{d}'" for d in dirs) + ")",
            *lines[start : end + 1],
            'if (( ${#args[@]} )); then printf "%s\\n" "${args[@]}"; fi',
        ]
    )
    proc = subprocess.run(
        ["bash", "-c", script], capture_output=True, text=True, check=True
    )
    return proc.stdout.splitlines()


def test_check_worker_masks_the_daemon_socket_dirs() -> None:  # 1-3, 5, 6
    from switchboard.workflow.validation import SOCKET_DIRS

    lines = keys(CHECK)
    (line,) = [ln for ln in lines if ln.startswith("SOCKET_DIRS=")]
    assert line == "SOCKET_DIRS=(" + " ".join(SOCKET_DIRS) + ")"
    assert SOCKET_DIRS[:2] == ("/run", "/var/run")
    for d in ("/var/lib/lxd", "/var/snap/lxd/common/lxd", "/var/lib/incus"):
        assert d in SOCKET_DIRS, d
    assert "SB_" not in line  # no test knob: the host always masks them
    # After /tmp's tmpfs and the credential masks, before the checkout bind.
    raw = CHECK.read_text().splitlines()
    assert raw.index(SOCKET_LOOP) < raw.index('args+=(--bind "$real" "$real")')
    assert raw.index(SOCKET_LOOP) > next(
        i for i, ln in enumerate(raw) if 'for d in "${MASKS[@]}"' in ln
    )


def test_check_worker_socket_masks_cover_real_dirs_only(tmp_path) -> None:  # 4
    real = tmp_path / "run"
    real.mkdir()
    link = tmp_path / "var-run"
    link.symlink_to(real)  # /var/run -> /run: masked once, as /run
    afile = tmp_path / "a-file"
    afile.write_text("")
    lxd = tmp_path / "lxd"
    lxd.mkdir()
    dirs = [real, link, afile, tmp_path / "missing", lxd]
    got = socket_mask_args([str(d) for d in dirs])
    assert got == ["--tmpfs", str(real), "--tmpfs", str(lxd)]
    assert socket_mask_args([str(tmp_path / "missing")]) == []


@linux_only
def test_check_worker_masks_run_on_the_host(tmp_path, wrapper_env):  # 1, 2, 5
    for mode in ("run", "preflight"):
        res = _check(tmp_path, mode, str(wrapper_env), ".", "10", "0", "--", "true")
        assert res.returncode == 0, res.stderr
        argv = (tmp_path / "bwrap.argv").read_text()
        if os.path.isdir("/run") and not os.path.islink("/run"):
            assert "--tmpfs /run " in argv
            assert argv.index("--tmpfs /run ") < argv.index("--bind ")
        if os.path.islink("/var/run"):
            assert "--tmpfs /var/run " not in argv


# end M4S final fix B
