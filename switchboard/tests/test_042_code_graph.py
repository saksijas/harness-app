"""042 Task 1: config, pins at start, fingerprint, the locked rebuild.

Failure modes, written before the code:
1. a server inside an agent-writable root is pinned (it must be refused);
2. the fingerprint misses an edit, or moves on the graph's own output;
3. two refreshes build twice, or a refresh in the debounce window builds;
4. a failed build loses the last good graph or records a fingerprint;
5. the build sees the daemon's environment (a model key) or no
   GRAPHIFY_BACKEND=none.
"""

import os
import threading
from pathlib import Path

import pytest

from switchboard.config import CodeGraphSettings, RepoConfig
from switchboard.core import code_graph as cg
from switchboard.core import mcp_pins
from switchboard.core.knobs import KNOBS
from switchboard.core.repo_registry import _entry
from tests.test_worktrees import make_repo

BUILDER = """#!/bin/sh
# fake graphify: `update --force <dir>` writes the graph and counts builds
echo "$GRAPHIFY_BACKEND $ANTHROPIC_API_KEY" >> "{log}"
[ -f "{fail}" ] && exit 3
mkdir -p "$3/graphify-out"
echo '{{"nodes": []}}' > "$3/graphify-out/graph.json"
"""


@pytest.fixture
def builder(tmp_path):
    log, fail = tmp_path / "builds.log", tmp_path / "fail"
    b = tmp_path / "opt" / "graphify"
    b.parent.mkdir()
    b.write_text(BUILDER.format(log=log, fail=fail))
    b.chmod(0o755)
    return b, log, fail


def settings(builder_path, **kw):
    return CodeGraphSettings(builder=builder_path, server=builder_path, **kw)


def builds(log: Path) -> list[str]:
    return log.read_text().splitlines() if log.exists() else []


def test_settings_defaults():
    s = CodeGraphSettings()
    assert s.enabled and s.build_timeout_s == 120 and s.rebuild_debounce_s == 30
    assert (
        s.server_path().name == "graphify-mcp" and s.builder_path().name == "graphify"
    )
    with pytest.raises(ValueError):
        CodeGraphSettings(server=Path("rel/graphify-mcp"))


def test_debounce_is_a_knob():
    assert KNOBS["code_graph.rebuild_debounce_s"].min == 10


def test_repo_on(config):
    repo = config.repos[0]
    assert not cg.repo_on(config, repo)
    repo.code_graph = True
    assert cg.repo_on(config, repo)
    config.settings.code_graph.enabled = False
    assert not cg.repo_on(config, repo)


def test_entry_writes_code_graph():
    repo = RepoConfig(alias="x", path=Path("/r"), code_graph=True)
    assert _entry(repo)["code_graph"] is True
    assert "code_graph" not in _entry(RepoConfig(alias="x", path=Path("/r")))


def test_ensure_exclude_idempotent(tmp_path):
    repo = make_repo(tmp_path / "r")
    assert cg.ensure_exclude(repo.path) is True
    assert cg.ensure_exclude(repo.path) is False
    text = (repo.path / ".git" / "info" / "exclude").read_text()
    assert text.count("graphify-out/") == 1


def test_server_def():
    d = cg.server_def(CodeGraphSettings(server=Path("/opt/g/graphify-mcp")))
    assert (d.name, d.transport, d.command, d.args) == (
        "code_graph",
        "stdio",
        "/opt/g/graphify-mcp",
        (),
    )
    assert d.env == {"GRAPHIFY_BACKEND": "none"}


def test_pin_repos(config, core, builder, tmp_path):
    b, _, _ = builder
    make_repo(config.repos[0].path)
    config.repos[0].code_graph = True
    config.settings.code_graph.server = b
    assert cg.pin_repos(core, config) == {"app": None}
    pins = mcp_pins.live_pins(core, "@code_graph:app", "claude")
    assert pins["code_graph"].command_path == str(b)
    assert "graphify-out/" in (config.repos[0].path / ".git/info/exclude").read_text()
    # a server inside the worktree root is refused, quietly
    inside = config.settings.worktree_root / "graphify-mcp"
    inside.parent.mkdir(parents=True, exist_ok=True)
    inside.write_text("#!/bin/sh\n")
    config.settings.code_graph.server = inside
    problem = cg.pin_repos(core, config)["app"]
    assert problem and "agent-writable" in problem
    # a missing server: a problem, not an exception
    config.settings.code_graph.server = tmp_path / "nope"
    assert "does not exist" in cg.pin_repos(core, config)["app"]


def test_pin_repos_skips_off_repos(config, core):
    assert cg.pin_repos(core, config) == {}


def test_fingerprint(tmp_path, builder):
    b, _, _ = builder
    repo = make_repo(tmp_path / "r")
    cg.ensure_exclude(repo.path)
    one = cg.fingerprint(repo.path, repo.path, b)
    (repo.path / "graphify-out").mkdir()
    (repo.path / "graphify-out" / "graph.json").write_text("{}")
    assert cg.fingerprint(repo.path, repo.path, b) == one
    (repo.path / "a.py").write_text("x = 1\n")
    two = cg.fingerprint(repo.path, repo.path, b)
    assert two != one
    (repo.path / "a.py").write_text("x = 22\n")
    assert cg.fingerprint(repo.path, repo.path, b) != two


def test_ensure_builds_once_then_fresh(tmp_path, builder, monkeypatch):
    b, log, _ = builder
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-daemon")
    repo = make_repo(tmp_path / "r")
    cg.ensure_exclude(repo.path)
    s, last = settings(b), {}
    locks = tmp_path / "state" / "code-graph"
    assert cg.ensure(repo.path, repo.path, s, locks, last=last, now=100.0) == "rebuilt"
    assert builds(log) == ["none "]  # GRAPHIFY_BACKEND=none, no daemon key
    assert cg.ensure(repo.path, repo.path, s, locks, last=last, now=101.0) == "fresh"
    # a change inside the debounce window waits; after it, one rebuild
    (repo.path / "a.py").write_text("x = 1\n")
    assert (
        cg.ensure(repo.path, repo.path, s, locks, last=last, now=110.0) == "debounced"
    )
    assert cg.ensure(repo.path, repo.path, s, locks, last=last, now=140.0) == "rebuilt"
    assert len(builds(log)) == 2


def test_failed_build_keeps_last_graph(tmp_path, builder):
    b, _, fail = builder
    repo = make_repo(tmp_path / "r")
    cg.ensure_exclude(repo.path)
    s, last, locks = settings(b, rebuild_debounce_s=0), {}, tmp_path / "locks"
    cg.ensure(repo.path, repo.path, s, locks, last=last, now=1.0)
    good = (repo.path / "graphify-out" / cg.FINGERPRINT).read_text()
    fail.write_text("")
    (repo.path / "a.py").write_text("x = 1\n")
    assert cg.ensure(repo.path, repo.path, s, locks, last=last, now=2.0) == "failed"
    assert (repo.path / "graphify-out" / "graph.json").exists()
    assert (repo.path / "graphify-out" / cg.FINGERPRINT).read_text() == good


def test_missing_builder(tmp_path):
    repo = make_repo(tmp_path / "r")
    s = settings(tmp_path / "nope")
    assert (
        cg.ensure(repo.path, repo.path, s, tmp_path / "l", last={}, now=1.0)
        == "missing"
    )


def test_two_refreshes_build_once(tmp_path, builder):
    b, log, _ = builder
    repo = make_repo(tmp_path / "r")
    cg.ensure_exclude(repo.path)
    s, locks = settings(b, rebuild_debounce_s=0), tmp_path / "locks"
    out: list[str] = []
    ts = [
        threading.Thread(
            target=lambda: out.append(
                cg.ensure(repo.path, repo.path, s, locks, last={}, now=1.0)
            )
        )
        for _ in range(4)
    ]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    assert sorted(out).count("rebuilt") == 1 and len(builds(log)) == 1
    assert os.listdir(locks)  # the lock lives in the state dir
