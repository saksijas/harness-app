"""M4S Task 1 (spec §2, S1): CI and automation config that runs with
credentials outside Switchboard sits behind the same operator allow as agent
config, for deliveries (`gitops.measure`) and stack reviews (the M4b snapshot
and its trusted range), both of which reuse `gitops._is_agent_config`.

Failure modes, written first:
(1) a CI path is not gated: `.github/workflows/ci.yml`, a mixed-case
    `.GitHub/Workflows/x.yml`, one nested deeper (`a/.github/x`), or the
    directory itself committed as a symlink (`.github`);
(2) a CI file is gated only at the root, or only in its documented case
    (`Jenkinsfile` with a capital J, `ci/jenkinsfile` in a subdir);
(3) a symlink into a CI directory (relative `docs/x -> ../.github/workflows`,
    absolute `y -> /abs/.gitlab/ci.yml`) passes as an ordinary file;
(4) over-matching: `github/` (no dot), `src/vscode.ts`, `docs/.github.md`,
    `Makefile`, `package.json`, `.gitmodules` are gated;
(5) the M4 agent set no longer matches (regression);
(6) M4S final fix E (deliberate change; was "a stack review misses a PR's
    CI change, or CI config on the bottom PR's untrusted base branch"): a
    stack review never runs CI, so its gate (about the reviewing agent)
    leaves a PR's CI change and CI below the bottom PR out, and keeps the
    agent configuration beside them;
(7) the draft-publish question still says only "agent configuration".
"""

import os

import pytest

from switchboard.core import worktrees
from switchboard.workflow import gitops, publication
from switchboard.workflow.stack import snapshot
from tests import workflow_fixtures
from tests.stack_fixtures import SLUG, build_stack
from tests.test_gitops import ID, commit, git, remote  # noqa: F401 (fixture)

world = workflow_fixtures.world

GATED = [
    # (1) directories, case, depth, the directory itself
    ".github/workflows/ci.yml",
    ".GitHub/Workflows/x.yml",
    "a/.github/x",
    ".github",
    ".gitlab/ci.yml",
    ".circleci/config.yml",
    ".buildkite/p.yml",
    ".azure-pipelines/x.yml",
    ".woodpecker/a.yml",
    ".husky/pre-commit",
    ".devcontainer/devcontainer.json",
    ".vscode/tasks.json",
    "sub/.VSCode/settings.json",
    # (2) files, at the root and in a subdir, case
    ".gitlab-ci.yml",
    "sub/.gitlab-ci.yml",
    ".travis.yml",
    "x/.travis.yml",
    "azure-pipelines.yml",
    "x/Azure-Pipelines.yml",
    "bitbucket-pipelines.yml",
    "x/bitbucket-pipelines.yml",
    "Jenkinsfile",
    "ci/jenkinsfile",
    ".drone.yml",
    "x/.drone.yml",
    ".woodpecker.yml",
    "x/.woodpecker.yml",
    "cloudbuild.yaml",
    "x/cloudbuild.yaml",
    ".pre-commit-config.yaml",
    "x/.pre-commit-config.yaml",
    ".envrc",
    "sub/.envrc",
    # (5) the M4 agent set still matches
    ".claude/settings.json",
    ".codex/config.toml",
    ".agents/skills/x.md",
    ".mcp.json",
    "CLAUDE.md",
    "AGENTS.md",
    "CLAUDE.local.md",
    "AGENTS.override.md",
]
FREE = [
    # (4) near misses
    "github/x",
    "src/vscode.ts",
    "docs/.github.md",
    "Makefile",
    "package.json",
    ".gitmodules",
    "pyproject.toml",
    "src/app.py",
    "docs/jenkinsfile.md",
    "envrc",
    ".envrc.example",
    "travis.yml",
    "src/.github_helpers.py",
]


@pytest.mark.parametrize("path", GATED)
def test_gated(path):
    assert gitops.agent_config_paths([path]) == [path]


@pytest.mark.parametrize("path", FREE)
def test_not_gated(path):
    assert gitops.agent_config_paths([path]) == []


# --- (3) symlinks into CI directories, through a delivery's measure ------------


@pytest.mark.parametrize(
    ("link", "target", "expected"),
    [
        ("docs/x", "../.github/workflows", ["docs/x"]),
        ("y", "/abs/.gitlab/ci.yml", ["y"]),
        ("tools/hook", "../.husky/pre-commit", ["tools/hook"]),
        (".github", "elsewhere", [".github"]),  # the directory itself is a link
        ("docs/plain", "../src/app.py", []),
    ],
)
def test_symlink_into_ci_config(remote, tmp_path, link, target, expected):  # noqa: F811
    repo, auth, *_ = remote
    start = gitops.fetch_target(auth, repo, "octo/app", "main").target_sha
    path, branch = worktrees.ensure_worktree_at(repo, tmp_path / "wt", "t_9", start)
    commit(path, "src/ok.py", "x = 1\n", "ordinary")
    (path / link).parent.mkdir(parents=True, exist_ok=True)
    os.symlink(target, path / link)
    git("add", "-A", cwd=path)
    git(*ID, "commit", "-m", "link", cwd=path)
    assert git("ls-files", "-s", "--", link, cwd=path).split()[0] == "120000"
    assert gitops.measure(repo, path, branch, start).agent_config_paths == expected


def test_delivery_measure_reports_a_ci_file(remote, tmp_path):  # noqa: F811
    repo, auth, *_ = remote
    start = gitops.fetch_target(auth, repo, "octo/app", "main").target_sha
    path, branch = worktrees.ensure_worktree_at(repo, tmp_path / "wt", "t_9", start)
    commit(path, ".github/workflows/ci.yml", "on: push\n", "ci")
    commit(path, "src/ok.py", "x = 1\n", "ordinary")
    m = gitops.measure(repo, path, branch, start)
    assert m.agent_config_paths == [".github/workflows/ci.yml"]


# --- (6) stack reviews: a PR's own CI change and the trusted range ------------


def _measure(st, metas=None):
    metas = metas if metas is not None else st.metas()
    heads, tips = st.fetch(metas)
    return snapshot.measure_stack(
        st.repo, SLUG, st.snap_id, metas, heads, tips, trusted=st.trusted()
    )


# M4S final fix E (deliberate change): these two tests were
# test_stack_pr_changing_ci_config_is_reported (it expected `.travis.yml` and
# `docs/wf` beside `.claude/settings.json`) and
# test_ci_config_on_the_bottom_base_is_gated (it expected
# `.github/workflows/x.yml`). The stack gate is about the reviewing agent:
# CI paths stay out, agent configuration stays in.
def test_stack_pr_changing_ci_config_reports_only_agent_config(tmp_path):
    st = build_stack(tmp_path)
    st.commit("stack-c", {".travis.yml": "script: make\n"}, "c: travis")
    st.commit("stack-c", {}, "c: link", links={"docs/wf": "../.github/workflows"})
    st.push()
    taken = _measure(st)
    assert taken.prs[2].agent_config_paths == (".claude/settings.json",)
    assert taken.agent_config_paths == (".claude/settings.json",)


def test_ci_config_on_the_bottom_base_is_not_gated(tmp_path):
    """#11 (stack-a) adds a workflow; #12 alone is reviewed on top of it."""
    st = build_stack(tmp_path)
    st.commit("stack-a", {".github/workflows/x.yml": "on: push\n"}, "a: ci")
    st.branch("stack-b", "stack-a")
    st.commit("stack-b", {"lock.py": "LOCK = 2\n"}, "b2")
    st.push()
    st.branches, st.bases = {12: "stack-b"}, {12: "stack-a"}
    t = _measure(st)
    assert t.prs[0].agent_config_paths == ()  # #12's own diff has none
    assert t.agent_config_paths == ()


# end M4S final fix E


# --- (7) the draft-publish question names CI configuration ---------------------


@pytest.fixture
def _no_backoff(monkeypatch):
    async def no_sleep(_seconds: float) -> None:
        return None

    monkeypatch.setattr(publication.PublishStep, "sleep", staticmethod(no_sleep))


async def test_question_text(world, _no_backoff):
    p = world.publishable(
        not_approved=True,
        status="corrections_required",
        verdict="corrections_required",
        files={".travis.yml": "script: make\n", "health.py": "ok\n"},
    )
    await world.advance(p.wf_id)
    q = world.question(p.wf_id)
    assert q is not None and q.body["gate"] == "agent_config"
    assert q.body["paths"] == [".travis.yml"]
    assert "agent or CI configuration" in q.body["detail"]
    assert ".travis.yml" in q.body["detail"]
    assert world.prs() == []
