"""workflow/plan_paths in isolation: the parser and the resolution order.

Ways it could fail, written before the code:
1. a rule naming one plans folder (backticked, bare, with a trailing slash
   or a full stop, with a leading './') is not read;
2. a file with no rule, or one naming two different plans folders, gives a
   folder anyway;
3. '../', absolute, '~', `.git` or URL paths are taken as folders;
4. a file path under the folder (docs/plans/README.md) or the bare word
   "plans" counts as a folder;
5. config does not win over AGENTS.md, AGENTS.md over CLAUDE.md, or a rule
   over the default; the default ignores docs/superpowers/specs;
6. a bad SHA raises instead of giving the default.
"""

import subprocess
from pathlib import Path

import pytest

from switchboard.config import RepoConfig
from switchboard.workflow.plan_paths import PlanPaths, parse_rule, resolve_plan_paths


@pytest.mark.parametrize(
    ("text", "want"),
    [
        (
            "Specs go under docs/superpowers/specs/ and plans under "
            "docs/superpowers/plans/.",
            ("docs/superpowers/plans", "docs/superpowers/specs"),
        ),
        ("Write the plan to `docs/plans/` first.", ("docs/plans", None)),
        ("Plans: ./docs/plans.", ("docs/plans", None)),
        ("Plans live in docs/plans; see docs/plans/README.md.", ("docs/plans", None)),
        ("# Agent instructions\n\nRun the tests.\n", (None, None)),
        ("We write plans and specs before code.", (None, None)),
        ("Old plans in docs/old/plans, new in docs/plans.", (None, None)),
        ("Plans go in ../outside/plans/ and specs in /etc/specs.", (None, None)),
        ("Plans in ~/plans or .git/plans or docs/../plans.", (None, None)),
        ("See https://example.com/team/plans for plans.", (None, None)),
        ("Plans under docs/plans/ but not ../docs/plans.", ("docs/plans", None)),
    ],
)
def test_parse_rule(text, want):
    assert parse_rule(text) == want


def git(cwd: Path, *args: str) -> str:
    env = {"GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1"}
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", *args],
        cwd=cwd, check=True, capture_output=True, text=True,
        env={**__import__("os").environ, **env},
    ).stdout.strip()  # fmt: skip


def commit(repo: Path, files: dict[str, str]) -> str:
    for name, text in files.items():
        (repo / name).parent.mkdir(parents=True, exist_ok=True)
        (repo / name).write_text(text)
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "c")
    return git(repo, "rev-parse", "HEAD")


def test_resolution_order(tmp_path):
    path = tmp_path / "repo"
    path.mkdir()
    git(path, "init", "-q", "-b", "main")
    repo = RepoConfig(alias="a", path=path)
    bare = commit(path, {"README.md": "x\n"})
    assert resolve_plan_paths(repo, bare) == PlanPaths("docs/plans", None, "default")
    specs = commit(path, {"docs/superpowers/specs/README.md": "s\n"})
    assert resolve_plan_paths(repo, specs) == PlanPaths(
        "docs/superpowers/specs", None, "default"
    )
    claude = commit(path, {"CLAUDE.md": "Plans go in docs/design/plans/.\n"})
    assert resolve_plan_paths(repo, claude) == PlanPaths(
        "docs/design/plans", None, "CLAUDE.md"
    )
    agents = commit(path, {"AGENTS.md": "Plans: docs/plans/, specs: docs/specs/\n"})
    assert resolve_plan_paths(repo, agents) == PlanPaths(
        "docs/plans", "docs/specs", "AGENTS.md"
    )
    configured = RepoConfig(alias="a", path=path, plan_docs_dir="design/plans/")
    assert resolve_plan_paths(configured, agents) == PlanPaths(
        "design/plans", None, "config"
    )
    # an AGENTS.md with no rule falls through to CLAUDE.md
    commit(path, {"AGENTS.md": "Run the tests.\n"})
    head = git(path, "rev-parse", "HEAD")
    assert resolve_plan_paths(repo, head).source == "CLAUDE.md"
    assert resolve_plan_paths(repo, "not-a-sha").source == "default"
    assert resolve_plan_paths(repo, "0" * 40).source == "default"
