"""M4S Task 8: a build run reaches no credential the daemon's user holds.

Failure modes (written before the code):

1. The daemon's own `SSH_AUTH_SOCK` (or `SSH_AGENT_PID`, `SSH_ASKPASS`,
   `GIT_ASKPASS`, `GPG_AGENT_INFO`) is inherited by the Claude CLI (the SDK
   merges `{**os.environ, **options.env}`), so a builder's `git push` or `ssh`
   signs with the operator's agent key, or an askpass program hands it a
   password.
2. The same names reach a Codex worker (codex_env is an allowlist; a later
   edit adding them to the pass-through list would leak them).
3. A build run's git keeps every credential helper git collects: the system
   one, the global one (osxkeychain on a laptop, `store` with a file), a
   URL-scoped one (`credential.https://github.com.helper`, what `gh auth
   setup-git` writes) and the repo's own. `git credential fill` (or a push)
   then answers with the operator's credential. Pinned with a real git: the
   build pin must make every helper silent, and a control run without the
   pin must show the same helpers DO answer, so the test proves something.
4. The reset is not the LAST pair, or carries a value (`credential.helper=x`
   would add a helper rather than clear the list), or the count is wrong.
5. The read-only pin regresses: it must keep hiding the system and global
   helpers (GIT_CONFIG_NOSYSTEM, GIT_CONFIG_GLOBAL=/dev/null) unchanged.
6. The reset breaks git for the builder (a `git status`/`git commit` fails
   with the empty value).

No real credential is read: every helper, store file and password here is a
temp-file fake, HOME and every config layer point into tmp_path, and
prompts are off.
"""

import os
import subprocess
from pathlib import Path
from types import SimpleNamespace

from switchboard.core.worktrees import (
    BUILD_GIT_CONFIG,
    build_git_env,
    readonly_git_env,
)
from switchboard.runtimes import env as env_module
from switchboard.runtimes.codex import CodexRuntime
from switchboard.runtimes.env import codex_env, is_scrubbed
from tests.test_claude_capability import make_task, open_run

AGENT = {
    "SSH_AUTH_SOCK": "/tmp/agent.sock",
    "SSH_AGENT_PID": "4242",
    "SSH_ASKPASS": "/usr/bin/fake-askpass",
    "GIT_ASKPASS": "/usr/bin/fake-askpass",
    "GPG_AGENT_INFO": "/tmp/gpg.sock:1:1",
}
HOST = "example.invalid"
CANARY = "canary-pw-m4s-t8"


def test_agent_socket_names_are_scrubbed() -> None:
    assert set(env_module.AGENT_SOCKET_ENVS) == set(AGENT)
    for name in AGENT:
        assert name in env_module.SCRUB_ENVS and is_scrubbed(name), name


async def test_claude_options_blank_the_agent_sockets(tmp_path, monkeypatch) -> None:
    for name, value in AGENT.items():
        monkeypatch.setenv(name, value)
    for capability in ("build", "read_only"):
        _, client, _ = await open_run(tmp_path / capability, capability)
        env = client.options.env
        for name in AGENT:
            assert env[name] == "", (capability, name)


def test_codex_env_has_no_agent_socket(tmp_path) -> None:
    source = {"PATH": "/usr/bin", "HOME": "/h", **AGENT}
    assert not set(AGENT) & set(codex_env(tmp_path, source))
    # The runtime as the daemon builds it.
    # M4S Task 19: for_config also reads the accounts' model_key_env.
    config = SimpleNamespace(codex_cli_prefix=lambda: ["codex"], accounts=[])
    rt = CodexRuntime.for_config(config, source)
    assert not set(AGENT) & set(rt.env_for(tmp_path / "acct"))


def test_build_pin_ends_with_the_credential_helper_reset(tmp_path) -> None:
    assert BUILD_GIT_CONFIG[-1] == ("credential.helper", "")
    git_dir, wt = make_task(tmp_path)
    env = build_git_env(git_dir, wt)
    assert env["GIT_CONFIG_COUNT"] == "5"
    assert env["GIT_CONFIG_KEY_4"] == "credential.helper"
    assert env["GIT_CONFIG_VALUE_4"] == ""
    # The earlier pairs are M4's, unchanged and in order.
    assert [
        (env[f"GIT_CONFIG_KEY_{i}"], env[f"GIT_CONFIG_VALUE_{i}"]) for i in range(4)
    ] == [
        ("core.fsmonitor", "false"),
        ("core.hooksPath", os.devnull),
        ("core.useReplaceRefs", "false"),
        ("core.commitGraph", "false"),
    ]


def _helper_world(tmp_path: Path) -> tuple[Path, Path, dict[str, str], Path]:
    """A real task worktree plus a fake helper in every config layer.

    Returns (git_dir, worktree, base env, marker dir). Order of git's helper
    list: system `marksystem`, global `markglobal` and the URL-scoped
    `markurl`, then the repo's `marklocal` and a `store` holding a canary
    (last, so every marker runs before it answers). A `mark*` helper only
    writes `<marker>/<layer>`."""
    git_dir, wt = make_task(tmp_path)
    marker = tmp_path / "markers"
    marker.mkdir()
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for layer in ("system", "global", "url", "local"):
        script = bin_dir / f"git-credential-mark{layer}"
        script.write_text(f"#!/bin/sh\ntouch '{marker}/{layer}'\nexit 0\n")
        script.chmod(0o755)
    store = tmp_path / "store-creds"
    store.write_text(f"https://u:{CANARY}@{HOST}\n")
    system = tmp_path / "system.gitconfig"
    system.write_text("[credential]\n\thelper = marksystem\n")
    glob = tmp_path / "global.gitconfig"
    glob.write_text(
        "[user]\n\tname = t\n\temail = t@t\n"
        "[credential]\n\thelper = markglobal\n"
        f'[credential "https://{HOST}"]\n\thelper = markurl\n'
    )
    for helper in ("marklocal", f"store --file={store}"):
        subprocess.run(
            ["git", "config", "--file", str(git_dir / "config"),
             "--add", "credential.helper", helper],
            check=True,
        )  # fmt: skip
    home = tmp_path / "home"
    home.mkdir()
    base = {
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "HOME": str(home),
        "XDG_CONFIG_HOME": str(home / ".config"),
        "GIT_CONFIG_SYSTEM": str(system),
        "GIT_CONFIG_GLOBAL": str(glob),
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_ASKPASS": "",
        "SSH_ASKPASS": "",
    }
    return git_dir, wt, base, marker


def _fill(env: dict[str, str], cwd: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "credential", "fill"],
        input=f"protocol=https\nhost={HOST}\n\n",
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )


def test_control_without_the_reset_every_helper_answers(tmp_path) -> None:
    """The world is real: M4's build pin minus the reset runs every helper."""
    git_dir, wt, base, marker = _helper_world(tmp_path)
    env = build_git_env(git_dir, wt)
    env["GIT_CONFIG_COUNT"] = str(int(env["GIT_CONFIG_COUNT"]) - 1)  # no reset
    proc = _fill({**base, **env}, wt)
    assert proc.returncode == 0, proc.stderr
    assert f"password={CANARY}" in proc.stdout
    assert {p.name for p in marker.iterdir()} == {"system", "global", "url", "local"}


def test_build_pin_silences_every_credential_helper(tmp_path) -> None:
    git_dir, wt, base, marker = _helper_world(tmp_path)
    env = {**base, **build_git_env(git_dir, wt)}
    proc = _fill(env, wt)
    assert proc.returncode != 0  # nothing to answer, and no prompt
    assert CANARY not in proc.stdout + proc.stderr
    assert not list(marker.iterdir())  # no helper ran, in any layer
    # git config agrees: the effective helper list is empty.
    out = subprocess.run(
        ["git", "config", "--get-all", "credential.helper"],
        cwd=wt, env=env, capture_output=True, text=True,
    ).stdout  # fmt: skip
    assert out.splitlines()[-1:] == [""]  # the last value is the reset
    # And git still works for the builder (failure mode 6).
    (wt / "new.txt").write_text("x\n")
    for args in (["status", "--porcelain"], ["add", "new.txt"],
                 ["commit", "-qm", "b"], ["log", "--oneline", "-1"]):  # fmt: skip
        ok = subprocess.run(
            ["git", *args], cwd=wt, env=env, capture_output=True, text=True
        )
        assert ok.returncode == 0, (args, ok.stderr)
    assert not list(marker.iterdir())


def test_read_only_pin_still_hides_system_and_global_helpers(tmp_path) -> None:
    git_dir, wt, base, marker = _helper_world(tmp_path)
    # The repo's own helper is the operator's (immutable .git/config on a
    # server; the M4S Task 13 guard on a laptop): remove it for this check.
    subprocess.run(
        ["git", "config", "--file", str(git_dir / "config"),
         "--unset-all", "credential.helper"],
        check=True,
    )  # fmt: skip
    ro, pinned = readonly_git_env(git_dir, wt)
    assert pinned
    env = {**base, **ro}
    out = subprocess.run(
        ["git", "config", "--get-all", "credential.helper"],
        cwd=wt, env=env, capture_output=True, text=True,
    )  # fmt: skip
    assert out.stdout == ""
    assert CANARY not in _fill(env, wt).stdout
    assert not list(marker.iterdir())


async def test_claude_build_options_carry_the_reset(tmp_path) -> None:
    _, client, _ = await open_run(tmp_path, "build")
    env = client.options.env
    assert env["GIT_CONFIG_COUNT"] == "5"
    assert env["GIT_CONFIG_KEY_4"] == "credential.helper"
    assert env["GIT_CONFIG_VALUE_4"] == ""
