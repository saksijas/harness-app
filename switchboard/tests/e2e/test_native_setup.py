"""091 Task 2: the operator's setup reaches a native task's session (spec
2026-11-25-091 §5.2, §5.3, §5.4). Artifacts `native_setup_repo` and
`native_setup_user`.

Failure modes, written before the code (AGENTS.md):
1. the original's `.claude/worktrees` (every other task's tree) or its logs
   and lock files are linked into the worktree;
2. a linked path shows in `git status` (not excluded), or is appended to the
   exclude file again by a second link;
3. a tracked entry of the worktree is replaced by a link;
4. a link to a relative link of the original dangles from the worktree;
5. the user setup replaces or removes what the account already has (its
   `skills/synced`, its real `plugins` directory);
6. the plugin is the first version found, not the highest;
7. the user's `permissions` or `model` reach the session through --settings,
   or auto-memory is switched back on by the user's settings;
8. a broken setup starts the run anyway, or the refusal does not name the
   path or plugin;
9. a composed repo's worktree or account gets any link;
10. the hook guard or the repo-settings env check refuses a native run whose
    linked `.claude/settings.local.json` defines hooks.
"""

import json
import os
from pathlib import Path

import pytest

from switchboard.native.setup_link import link_repo_setup
from tests.e2e.m4_harness import git
from tests.e2e.native_harness import NativeWorld


@pytest.fixture
def native_world(tmp_path, monkeypatch):
    w = NativeWorld(tmp_path, monkeypatch)
    yield w
    w.stop()


def _exclude(tree: Path) -> str:
    out = git("rev-parse", "--git-path", "info/exclude", cwd=tree).strip()
    return (tree / out).read_text()


def test_repo_setup_is_linked_without_worktrees(native_world):
    w = native_world
    w.native_repo(agent_setup_from=w.original_checkout())
    task = w.admit("x")
    tree = w.worktree(task)
    assert sorted(p.name for p in (tree / ".claude").iterdir()) == [
        "rules",
        "settings.local.json",
        "skills",
    ]
    assert (tree / ".claude" / "skills").is_symlink()
    assert (tree / ".claude" / "skills" / "x" / "SKILL.md").read_text() == "x"
    assert (tree / ".mcp.json").is_symlink()
    assert w.git(tree, "status", "--porcelain") == ""
    [ev] = w.task_events(task, "native.setup_linked")
    w.record(
        "repo setup linked",
        entries=ev["data"]["entries"] if "data" in ev else ev["entries"],
        exclude=sorted(
            ln for ln in _exclude(tree).splitlines() if ln.startswith("/.claude")
        ),
    )
    w.artifact("native_setup_repo")


def test_a_tracked_entry_wins(tmp_path):
    orig = tmp_path / "orig"
    (orig / ".claude" / "rules").mkdir(parents=True)
    (orig / ".claude" / "rules" / "a.md").write_text("orig")
    (orig / ".claude" / "skills").mkdir()
    repo = tmp_path / "repo"
    (repo / ".claude" / "rules").mkdir(parents=True)
    (repo / ".claude" / "rules" / "a.md").write_text("tracked")
    git("init", "-q", cwd=repo)
    git("add", ".", cwd=repo)
    git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "i", cwd=repo)
    linked = link_repo_setup(orig, repo)
    assert linked == [".claude/skills"]
    assert not (repo / ".claude" / "rules").is_symlink()
    assert (repo / ".claude" / "rules" / "a.md").read_text() == "tracked"


def test_linking_twice_changes_nothing(native_world):
    w = native_world
    orig = w.original_checkout()
    w.native_repo(agent_setup_from=orig)
    tree = w.worktree(w.admit("x"))
    first = _exclude(tree)
    links = {p.name: os.readlink(p) for p in (tree / ".claude").iterdir()}
    again = link_repo_setup(orig, tree)
    assert sorted(again) == [
        ".claude/rules",
        ".claude/settings.local.json",
        ".claude/skills",
        ".mcp.json",
    ]
    assert _exclude(tree) == first
    assert {p.name: os.readlink(p) for p in (tree / ".claude").iterdir()} == links


def test_user_setup_is_added_to_the_account(native_world):
    w = native_world
    w.native_repo()
    w.user_setup(plugins=["sp@m"])
    w.account_has("skills/synced", "plugins/store")
    task = w.admit("x")
    acct = w.spec(task).config_dir
    assert (acct / "skills" / "s1").is_symlink() and (
        acct / "skills" / "synced"
    ).is_dir()
    assert not (acct / "plugins").is_symlink() and (acct / "plugins" / "store").is_dir()
    assert (acct / "CLAUDE.md").is_symlink() and (acct / "RTK.md").is_symlink()
    assert (acct / "hooks").is_symlink()
    assert w.spec(task).plugins == (str(w.user_dir / "plugins/cache/m/sp/6.4.2"),)
    assert w.argv(task)["plugins"] == list(w.spec(task).plugins)
    s = json.loads(w.argv(task)["settings"])
    assert set(s) == {"autoMemoryEnabled", "hooks", "env"}
    assert s["autoMemoryEnabled"] is False
    w.record(
        "user setup linked",
        account=sorted(
            str(p.relative_to(acct))
            for p in acct.rglob("*")
            if p.is_symlink() or p.parent == acct or p.parent.name == "skills"
        ),
        settings=s,
        plugin="plugins/cache/m/sp/6.4.2",
    )
    w.artifact("native_setup_user")


def _dangling_dir(root: Path, name: str) -> Path:
    """A real directory holding a link that goes nowhere."""
    d = root / name
    d.mkdir(parents=True)
    os.symlink(root / "nowhere", d / "bad")
    return d


@pytest.mark.parametrize(
    "break_it",
    [
        "missing_source",
        "dangling_link",
        "dangling_behind_linked_dir_original",
        "dangling_behind_linked_dir_user",
        "link_cycle_is_fine_but_dangling_inside_is_not",
        "plugin_not_installed",
    ],
)
def test_broken_setup_refuses_and_names_the_path(native_world, break_it):
    w = native_world
    orig = w.original_checkout()
    w.user_setup(plugins=["nope@m"] if break_it == "plugin_not_installed" else [])
    if break_it == "missing_source":
        gone = w.tmp / "no-such-checkout"
        want = (str(gone), "agent_setup_from is not a directory")
        w.native_repo(agent_setup_from=gone)
    elif break_it == "plugin_not_installed":
        want = ("nope@m", f"plugin nope@m is not installed under {w.user_dir}")
        w.native_repo(agent_setup_from=orig)
    else:
        dangling = "it is a link to a path that does not exist"
        if break_it == "dangling_link":
            os.symlink(w.tmp / "nowhere", orig / ".claude" / "skills" / "gone")
            want = (".claude/skills/gone", dangling)
        elif break_it == "dangling_behind_linked_dir_original":
            real = _dangling_dir(w.tmp / "elsewhere", "z")
            os.symlink(real, orig / ".claude" / "skills" / "z")
            want = (".claude/skills/z/bad", dangling)
        elif break_it == "dangling_behind_linked_dir_user":
            real = _dangling_dir(w.tmp / "elsewhere", "zs")
            os.symlink(real, w.user_dir / "skills" / "zs")
            want = ("skills/zs/bad", dangling)
        else:  # a cycle must not hang the scan; the dangling link beyond it is found
            real = _dangling_dir(w.tmp / "elsewhere", "c")
            os.symlink(real, real / "loop")
            os.symlink(real, orig / ".claude" / "skills" / "c")
            want = (".claude/skills/c/bad", dangling)
        w.native_repo(agent_setup_from=orig)
    task, why = w.admit_refused("x")
    [ev] = w.task_events(task, "native.setup_failed")
    assert (ev["path"], ev["reason"]) == want
    assert why == f"{want[0]}: {want[1]}"
    assert w.runs(task) == []


def test_unwritable_account_refuses_with_the_path(native_world):
    w = native_world
    w.native_repo()
    w.user_setup()
    accounts = sorted((w.tmp / "accounts").iterdir())
    try:
        for a in accounts:
            a.chmod(0o500)
        task, why = w.admit_refused("x")
    finally:
        for a in accounts:
            a.chmod(0o700)
    [ev] = w.task_events(task, "native.setup_failed")
    assert Path(ev["path"]).parent in accounts and Path(ev["path"]).name == "hooks"
    assert ev["reason"].startswith("cannot link: ")
    assert why.startswith(f"{ev['path']}: cannot link: ")
    assert w.runs(task) == []


def test_relative_link_in_the_original_is_resolved(native_world):
    w = native_world
    orig = w.original_checkout()
    real = orig / "docs" / "claude" / "skills" / "y"
    real.mkdir(parents=True)
    (real / "SKILL.md").write_text("y")
    os.symlink("../../docs/claude/skills/y", orig / ".claude" / "skills" / "y")
    w.native_repo(agent_setup_from=orig)
    tree = w.worktree(w.admit("x"))
    assert (tree / ".claude" / "skills" / "y" / "SKILL.md").read_text() == "y"


def test_composed_worktree_gets_no_links(native_world):
    w = native_world
    w.original_checkout()
    w.user_setup()
    spec = w.composed_build_spec()
    assert spec.settings_extra == {}
    assert not (Path(spec.cwd) / ".mcp.json").exists()
    assert not (Path(spec.cwd) / ".claude").exists()
    assert not (spec.config_dir / "CLAUDE.md").exists()


def test_native_run_starts_although_linked_settings_define_hooks(native_world):
    w = native_world
    orig = w.original_checkout()
    (orig / ".claude" / "settings.local.json").write_text(
        json.dumps(
            {
                "hooks": {
                    "PreToolUse": [
                        {
                            "matcher": "Bash",
                            "hooks": [{"type": "command", "command": "true"}],
                        }
                    ]
                },
                "env": {"GIT_DIR": "/elsewhere"},
            }
        )
    )
    w.native_repo(agent_setup_from=orig)
    task = w.admit("x")
    spec = w.spec(task)
    assert spec.native_lane and w.argv(task)["setting_sources"] == [
        "user",
        "project",
        "local",
    ]
    run = w.runs(task)[-1]
    assert run.status != "failed", run
    assert w.task_events(task, "native.setup_failed") == []
    assert w.call(w.manager._hook_refusal, run) is None
    assert w.argv(task)["permission_mode"] == "bypassPermissions"  # _open ran


# --- 091 final fix I1: `~` in a setup path ---------------------------------------


def test_i1_a_home_relative_setup_path_is_expanded(native_world, monkeypatch):
    """`~/.claude` and `~/Repos/app` (as README's example writes them) name
    the operator's home, not a directory called `~` under the daemon's cwd."""
    w = native_world
    monkeypatch.setenv("HOME", str(w.tmp))
    orig = w.original_checkout()  # <tmp>/original
    w.user_setup()  # <tmp>/user-claude
    w.set_native(user_setup_from="~/user-claude")
    w.native_repo(agent_setup_from=Path("~/original"))
    assert w.config.settings.native.user_setup_from == w.tmp / "user-claude"
    assert w.config.repo("app").agent_setup_from == orig
    task = w.admit("x")
    acct = w.spec(task).config_dir
    assert (acct / "skills" / "s1").is_symlink()
    assert (w.worktree(task) / ".claude" / "skills").is_symlink()


@pytest.mark.parametrize("bad", ["relative/claude", "~nobody-such-user/x"])
def test_i1_a_setup_path_must_be_absolute(bad):
    from pydantic import ValidationError

    from switchboard.config import NativeSettings, RepoConfig

    with pytest.raises(ValidationError, match="must be an absolute path"):
        NativeSettings(user_setup_from=bad)
    with pytest.raises(ValidationError, match="must be an absolute path"):
        RepoConfig(alias="a", path="/r", agent_setup_from=bad)


# --- 091 final fix I3: building a spec does no git, no fetch, no linking ----------


def test_i3_building_a_native_spec_runs_no_subprocess(native_world, monkeypatch):
    """`_spec` runs on every sb-tool call (gateway/service.py) and in the
    event loop: the native lane's linking, hook install and origin fetch
    happen once, in the async start step, never while a spec is built."""
    import subprocess

    w = native_world
    w.native_repo(agent_setup_from=w.original_checkout())
    w.user_setup(plugins=["sp@m"])
    task = w.admit("x")
    run = w.run(task)
    calls: list[list[str]] = []
    real = subprocess.Popen

    class Counting(real):  # type: ignore[misc, valid-type]
        def __init__(self, args, *a, **k):
            calls.append(list(args) if not isinstance(args, str) else [args])
            super().__init__(args, *a, **k)

    monkeypatch.setattr(subprocess, "Popen", Counting)
    first = w.call(w.manager._spec, run)
    second = w.call(w.manager._spec, run)
    assert calls == []
    # the spec still carries what the start step set up
    assert first.native_hooks_dir is not None
    assert (first.native_hooks_dir / "pre-push").is_file()
    assert first.native_default_branch == "main"
    assert first.plugins == (str(w.user_dir / "plugins/cache/m/sp/6.4.2"),)
    assert first.settings_extra == second.settings_extra != {}
    assert len(w.task_events(task, "native.origin_fetched")) == 1


def test_i3_a_session_reopened_after_a_restart_is_set_up_again(native_world):
    """The start step's result lives in the daemon's memory: after a restart
    the reopened session is set up again before its spec is built (plugins,
    the hook), not opened with every publish refused."""
    w = native_world
    w.native_repo()
    w.user_setup(plugins=["sp@m"])
    task = w.admit("x")
    w.restart()  # a running session resumes with the restart prompt
    w.wait(lambda: w.fake("claude").resumed, "the session resumed")
    [(spec, _)] = w.fake("claude").resumed
    assert spec.native_default_branch == "main" and spec.native_hooks_dir is not None
    assert spec.plugins == (str(w.user_dir / "plugins/cache/m/sp/6.4.2"),)
    w.reply(task, "Thinking.")  # idle
    w.restart()  # an idle session reopens for a message
    from switchboard.native import service as native_service

    w.call(native_service.message, w.manager, task, "go on", message_id="m1")
    w.wait(lambda: len(w.fake("claude").resumed) >= 1, "reopened")
    spec = w.fake("claude").resumed[-1][0]
    assert spec.native_default_branch == "main" and spec.native_hooks_dir is not None
    assert spec.plugins == (str(w.user_dir / "plugins/cache/m/sp/6.4.2"),)
