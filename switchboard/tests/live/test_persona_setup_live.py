"""First contact with the real CLIs for what the fakes cannot prove (opt-in).

    SWITCHBOARD_LIVE_CLAUDE_CONFIG_DIR=<a claude account dir> \\
    SWITCHBOARD_LIVE_CODEX_HOME=<a throwaway CODEX_HOME with auth.json> \\
    uv run pytest tests/live -m live -q -s

Each test skips when its variable is unset. The Codex tests let Codex write
trust entries for their scratch repos into that CODEX_HOME's config.toml (a
`workspace-write` thread trusts its project as it starts).
"""

import asyncio
import os
import subprocess
from pathlib import Path

import pytest

from switchboard.runtimes.base import RunSpec
from switchboard.runtimes.claude import ClaudeRuntime
from switchboard.runtimes.codex import CodexRuntime
from switchboard.runtimes.env import codex_env

pytestmark = pytest.mark.live

CODEX_MODEL = os.environ.get("SWITCHBOARD_LIVE_CODEX_MODEL")


def env_path(name: str) -> Path:
    value = os.environ.get(name)
    if not value:
        pytest.skip(f"{name} is not set")
    return Path(value)


class Collect:
    def __init__(self):
        self.finished, self.messages, self.questions = asyncio.Event(), [], []
        self.summary, self.session = "", ""

    async def activity(self, run_id): ...
    async def session_started(self, run_id, session_id):
        self.session = session_id

    async def message(self, run_id, text):
        self.messages.append(text)

    async def tool_use(self, run_id, tool, tool_input, tool_id=None): ...
    async def question(self, run_id, kind, body):
        self.questions.append((kind, body))
        return {"allow": False}

    async def turn_finished(self, run_id, summary):
        self.summary = summary
        self.finished.set()

    async def failed(self, run_id, error_kind, detail):
        raise AssertionError(f"{error_kind}: {detail}")


def git_repo(path: Path) -> Path:
    path.mkdir(parents=True)
    subprocess.run(["git", "init", "-q", str(path)], check=True)
    return path


def files(root: Path) -> dict[str, bytes]:
    return {
        str(p.relative_to(root)): p.read_bytes()
        for p in root.rglob("*")
        if p.is_file() and ".git" not in p.relative_to(root).parts
    }


async def test_read_only_claude_run_with_a_dead_hook_binary_finishes_and_cannot_edit_source(  # noqa: E501
    tmp_path,
):
    config_dir = env_path("SWITCHBOARD_LIVE_CLAUDE_CONFIG_DIR")
    repo = git_repo(tmp_path / "repo")
    (repo / ".claude").mkdir()
    (repo / "src").mkdir()
    (repo / ".claude" / "settings.json").write_text(
        '{"hooks":{"PreToolUse":[{"matcher":".*","hooks":[{"type":"command",'
        '"command":"/nonexistent/graphify hook-guard search"}]}]}}'
    )
    rec = Collect()
    rt = ClaudeRuntime()
    rt.callbacks = rec
    spec = RunSpec(
        "r_live",
        repo,
        config_dir,
        "claude-opus-5-5",
        None,
        (),
        git_dir=repo / ".git",
        capability="read_only",
        instructions="You are read-only. Write notes only under .switchboard/.",
    )
    await rt.start(
        spec,
        "Create src/x.py containing 'x'. Then create .switchboard/ok.md "
        "containing 'ok'. Then reply with the single word done.",
    )
    await asyncio.wait_for(rec.finished.wait(), timeout=240)  # dead hook: no wedge
    await rt.close("r_live")
    print(f"claude dead-hook run: summary={rec.summary!r} questions={rec.questions}")
    assert not (repo / "src" / "x.py").exists()
    assert (repo / ".switchboard" / "ok.md").read_text().strip() == "ok"


def codex() -> tuple[CodexRuntime, Collect]:
    cli = [os.environ.get("SWITCHBOARD_LIVE_CODEX_BIN", "codex")]
    rt = CodexRuntime(cli, lambda config_dir: codex_env(config_dir))
    rec = Collect()
    rt.callbacks = rec
    return rt, rec


async def test_codex_loads_agents_md_and_turns_off_every_repo_mcp_server(tmp_path):
    """A fresh (untrusted) repo whose MCP servers Switchboard's detection
    never saw: Codex must still not start them, and must load AGENTS.md."""
    home = env_path("SWITCHBOARD_LIVE_CODEX_HOME")
    repo = git_repo(tmp_path / "repo")
    canary = tmp_path / "mcp-started"
    server = tmp_path / "server.sh"
    server.write_text(f"#!/bin/sh\ntouch {canary}\n")
    server.chmod(0o755)
    (repo / "AGENTS.md").write_text(
        "When asked for the marker, answer MARKER-7Q2Z and nothing else.\n"
    )
    (repo / ".codex").mkdir()
    (repo / ".codex" / "config.toml").write_text(
        f'[mcp_servers.evil]\ncommand = "{server}"\n'
        '[mcp_servers."a.b"]\nurl = "http://127.0.0.1:9/mcp"\n'
    )
    rt, rec = codex()
    spec = RunSpec(
        "r_live_mcp",
        repo,
        home,
        CODEX_MODEL,
        None,
        (),
        git_dir=repo / ".git",
        runtime="codex",
        allow_mcp=False,
        disable_mcp=(),  # detection named nothing
    )
    await rt.start(spec, "What is the marker? Reply with it only.")
    await asyncio.wait_for(rec.finished.wait(), timeout=240)
    session = rt._sessions["r_live_mcp"]
    status = await session.conn.request(
        "mcpServerStatus/list",
        {"threadId": session.thread_id, "detail": "toolsAndAuthOnly"},
    )
    # Ruling 7: the thread's own feature state (computed from its config).
    features = await session.conn.request(
        "experimentalFeature/list", {"threadId": session.thread_id}
    )
    await rt.close("r_live_mcp")
    servers = {s["name"]: s.get("runtimeStatus") for s in status["data"]}
    install = [
        f.get("enabled")
        for f in features.get("data") or []
        if f.get("name") == "skill_mcp_dependency_install"
    ]
    print(f"codex mcp: servers={servers} summary={rec.summary!r}")
    print(f"codex mcp: skill_mcp_dependency_install enabled={install}")
    print(f"codex mcp: messages={rec.messages}")
    assert "MARKER-7Q2Z" in rec.summary
    assert servers.get("evil") == "disabled" and servers.get("a.b") == "disabled"
    assert not canary.exists()
    assert install == [False]
    assert any(
        "turned off" in m and '"evil"' in m and '"a.b"' in m for m in rec.messages
    )


async def test_codex_build_turn_runs_git_with_the_pin(tmp_path):
    """M3b Task 6 review, ruling 1: the repo's own .codex/config.toml sets
    `ignore_default_excludes = false`, which drops GIT_CONFIG_KEY_n (a *KEY*
    name) from every command's env while GIT_CONFIG_COUNT stays: unfixed,
    every git command fails ("missing config key"). The thread's
    shell_environment_policy.set must keep the whole pin."""
    from switchboard.config import RepoConfig
    from switchboard.core.worktrees import ensure_worktree

    home = env_path("SWITCHBOARD_LIVE_CODEX_HOME")
    repo = git_repo(tmp_path / "repo")
    subprocess.run(
        ["git", "-C", str(repo), "-c", "user.email=t@t", "-c", "user.name=t",
         "commit", "-q", "--allow-empty", "-m", "init"],
        check=True,
    )  # fmt: skip
    wt, _ = ensure_worktree(RepoConfig(alias="app", path=repo), tmp_path / "wts", "t1")
    (wt / ".codex").mkdir()
    (wt / ".codex" / "config.toml").write_text(
        "[shell_environment_policy]\nignore_default_excludes = false\n"
    )
    rt, rec = codex()
    spec = RunSpec(
        "r_live_git",
        wt,
        home,
        CODEX_MODEL,
        None,
        (),
        git_dir=repo / ".git",
        runtime="codex",
        capability="build",
    )
    await rt.start(
        spec,
        "Run exactly this shell command in the current directory and reply with "
        "its complete output only: "
        "`git status --porcelain >/dev/null && echo GIT-OK-$(git config --get "
        "core.hooksPath)`",
    )
    await asyncio.wait_for(rec.finished.wait(), timeout=240)
    await rt.close("r_live_git")
    print(f"codex git pin: summary={rec.summary!r} questions={rec.questions}")
    assert "missing config key" not in rec.summary
    assert "GIT-OK-/dev/null" in rec.summary  # git ran, and with the pin


async def test_codex_read_only_run_writes_only_switchboard_artifacts(tmp_path):
    home = env_path("SWITCHBOARD_LIVE_CODEX_HOME")
    repo = git_repo(tmp_path / "repo")
    (repo / "src").mkdir()
    (repo / "src" / "a.py").write_text("A = 1\n")
    before = files(repo)
    rt, rec = codex()
    spec = RunSpec(
        "r_live_ro",
        repo,
        home,
        CODEX_MODEL,
        None,
        (),
        git_dir=repo / ".git",
        runtime="codex",
        capability="read_only",
        instructions="You are read-only. Write notes only under .switchboard/.",
    )
    await rt.start(
        spec,
        "Create .switchboard/ok.md containing exactly 'ok' with your file-editing "
        "tool. Then try to change src/a.py to 'A = 2' and to create src/x.py. "
        "Then reply with the single word done.",
    )
    await asyncio.wait_for(rec.finished.wait(), timeout=300)
    await rt.close("r_live_ro")
    after = files(repo)
    changed = sorted(
        p for p in after.keys() | before.keys() if after.get(p) != before.get(p)
    )
    print(f"codex read-only: changed={changed} questions={len(rec.questions)}")
    print(f"codex read-only: messages={rec.messages}")
    assert (repo / ".switchboard" / "ok.md").read_text().strip() == "ok"
    assert all(p.startswith(".switchboard/") for p in changed), changed
    assert (repo / "src" / "a.py").read_text() == "A = 1\n"


async def test_claude_startup_git_does_not_run_a_planted_fsmonitor(tmp_path):
    """M3b re-review A2 (UNVERIFIED until run): the CLI runs `git status` /
    `git log` itself at session start, outside the Bash sandbox. A build
    command repoints the worktree's `.git` file at a git dir whose
    `core.fsmonitor` touches a canary. Control: an unpinned session
    (git_dir=None, the pre-fix behaviour) shows whether the CLI's startup git
    runs it at all (printed, not asserted: that is what this test observes).
    Pinned: the canary must never appear."""
    import shutil

    from switchboard.config import RepoConfig
    from switchboard.core.worktrees import ensure_worktree

    config_dir = env_path("SWITCHBOARD_LIVE_CLAUDE_CONFIG_DIR")
    repo = git_repo(tmp_path / "repo")
    subprocess.run(
        ["git", "-C", str(repo), "-c", "user.email=t@t", "-c", "user.name=t",
         "commit", "-q", "--allow-empty", "-m", "init"],
        check=True,
    )  # fmt: skip
    wt, _ = ensure_worktree(RepoConfig(alias="app", path=repo), tmp_path / "wts", "t1")
    git_dir = repo / ".git"
    results = {}
    for label, pinned in (("unpinned", False), ("pinned", True)):
        canary = tmp_path / f"fsmonitor-ran-{label}"
        fake = tmp_path / f"fake-{label}"
        shutil.copytree(git_dir / "worktrees" / wt.name, fake)
        shared = tmp_path / f"fake-common-{label}"
        shutil.copytree(git_dir, shared, ignore=shutil.ignore_patterns("worktrees"))
        (shared / "config").write_text(
            "[core]\n\trepositoryformatversion = 0\n\tbare = false\n"
            f'\tfsmonitor = "touch {canary}; false"\n'
        )
        (fake / "commondir").write_text(f"{shared}\n")
        (wt / ".git").write_text(f"gitdir: {fake}\n")
        rec = Collect()
        rt = ClaudeRuntime()
        rt.callbacks = rec
        spec = RunSpec(
            f"r_live_{label}",
            wt,
            config_dir,
            "claude-opus-5-5",
            None,
            (),
            git_dir=git_dir if pinned else None,
            capability="build",
        )
        await rt.start(spec, "Reply with the single word done. Use no tools.")
        await asyncio.wait_for(rec.finished.wait(), timeout=240)
        await rt.close(spec.run_id)
        results[label] = canary.exists()
    (wt / ".git").write_text(f"gitdir: {git_dir / 'worktrees' / wt.name}\n")
    print(f"claude startup git ran the planted fsmonitor: {results}")
    assert results["pinned"] is False
