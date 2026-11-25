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


@pytest.mark.parametrize(
    "break_it, names",
    [
        ("missing_source", "agent_setup_from"),
        ("dangling_link", ".claude/skills/gone"),
        ("plugin_not_installed", "nope@m"),
    ],
)
def test_broken_setup_refuses_and_names_the_path(native_world, break_it, names):
    w = native_world
    orig = w.original_checkout()
    w.user_setup(plugins=["nope@m"] if break_it == "plugin_not_installed" else [])
    if break_it == "missing_source":
        w.native_repo(agent_setup_from=w.tmp / "no-such-checkout")
    else:
        if break_it == "dangling_link":
            os.symlink(w.tmp / "nowhere", orig / ".claude" / "skills" / "gone")
        w.native_repo(agent_setup_from=orig)
    task, why = w.admit_refused("x")
    assert names in why or names.split("/")[-1] in why
    [ev] = w.task_events(task, "native.setup_failed")
    assert names in json.dumps(ev) or "agent_setup_from" in json.dumps(ev)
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
