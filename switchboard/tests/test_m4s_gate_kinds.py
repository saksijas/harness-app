"""M4S final fix E (the product review's P3): the agent-config gate tells
agent configuration from CI and automation.

Agents follow agent configuration (settings, hooks, instructions, MCP). CI
and automation run the CI set (Task 16), and no agent reads it. The
delivery gate prints the effect of each kind it holds. The stack-review gate
is about the reviewing agent only, so CI paths never raise it. Which paths
the delivery gate catches does not change.

Failure modes, written first:
(1) a CI-only change says agents will follow it (GATE_EFFECT), or says
    nothing about what CI does with it;
(2) a change with both kinds names only one effect, or the agent line
    after the CI line;
(3) an agent-only change's gate text changes (regression);
(4) a path in both sets (`.github/CLAUDE.md`, `.vscode/.claude/x`) counts
    as CI only, which hides the agent line and the stack gate;
(5) a symlink is classed by its own name: `docs/x -> ../.github` as agent
    configuration (a false agent line), `docs/c -> ../.claude` or
    `.github -> .claude` as CI (a missing agent line and stack gate);
(6) a symlink whose target cannot be read is classed CI (fails open);
(7) the split changes which paths are gated: a Task 16 path is left
    without a kind or dropped, or `symlinks_into_agent_config`'s list
    changes;
(8) the kinds cannot be read when the gate is raised (no repo, a bad
    range) and the raise fails, instead of falling back to names;
(9) a question raised before this fix (no `config_kinds`), or one whose
    `config_kinds` is not a list of known kinds, renders no effect line or
    crashes; stored kinds without `agent` hide the agent line of a path
    whose name is agent configuration;
(10) the draft-publish gate (publication) records no kinds;
(11) a stack whose PRs touch only CI paths still records config paths (and
    so raises stack_config); a PR touching CLAUDE.md and CI lists the CI
    path;
(12) the trusted range (below the bottom PR) keeps CI paths or drops agent
    ones; a symlink into `.claude` in a stack, or one whose target cannot
    be read, stops gating; a symlink into `.github` gates.
The stack gate's text (it stays about the reviewing agent, with
GATE_EFFECT) is pinned end to end: tests/e2e/test_m4s_stack_ci.py.
"""

import os

import pytest

from switchboard.channels import render
from switchboard.core import worktrees
from switchboard.core.models import Question, Task
from switchboard.workflow import gitops, publication
from switchboard.workflow.repo_instructions import CI_GATE_EFFECT, GATE_EFFECT
from switchboard.workflow.stack import intake as stack_intake
from switchboard.workflow.stack import snapshot
from tests import workflow_fixtures
from tests.stack_fixtures import SLUG, build_stack
from tests.test_gitops import ID, commit, git, remote  # noqa: F401 (fixture)
from tests.test_m4s_gate import FREE, GATED

world = workflow_fixtures.world

AGENT, CI = gitops.AGENT_KIND, gitops.CI_KIND
HEADING = "This change edits agent or CI configuration:"

AGENT_PATHS = [
    ".claude/settings.json",
    ".Claude/hooks/x.sh",
    ".codex/config.toml",
    ".agents/skills/x.md",
    ".mcp.json",
    "CLAUDE.md",
    "docs/CLAUDE.md",
    "AGENTS.md",
    "CLAUDE.local.md",
    "AGENTS.override.md",
    # (4) in both sets: agent configuration wins
    ".github/CLAUDE.md",
    ".vscode/.claude/settings.json",
    ".gitlab/AGENTS.md",
]
CI_PATHS = [
    ".github",
    ".github/workflows/ci.yml",
    ".GitHub/Workflows/x.yml",
    "a/.github/x",
    ".gitlab-ci.yml",
    "ci/Jenkinsfile",
    ".pre-commit-config.yaml",
    ".husky/pre-commit",
    ".devcontainer/devcontainer.json",
    ".vscode/tasks.json",
    ".envrc",
]


# --- (4) (7) kinds by name ---


@pytest.mark.parametrize("path", AGENT_PATHS)
def test_agent_configuration_by_name(path):
    assert gitops.config_kind(path) == AGENT


@pytest.mark.parametrize("path", CI_PATHS)
def test_ci_and_automation_by_name(path):
    assert gitops.config_kind(path) == CI


@pytest.mark.parametrize("path", FREE)
def test_no_kind_for_ungated_paths(path):
    assert gitops.config_kind(path) is None


def test_every_gated_path_has_a_kind_and_the_split_keeps_them_all():
    gated = gitops.agent_config_paths(GATED + FREE)
    assert gated == GATED  # Task 16's coverage, unchanged
    assert all(gitops.config_kind(p) in (AGENT, CI) for p in gated)
    agent, ci = gitops.split_config_paths(gated)
    assert agent + ci == [p for p in gated if p in agent] + [
        p for p in gated if p in ci
    ]
    assert sorted(agent + ci) == sorted(gated) and not set(agent) & set(ci)
    assert agent == [p for p in gated if gitops.config_kind(p) == AGENT]


def test_a_path_no_name_places_counts_as_agent_configuration():  # (5) (6)
    assert gitops.split_config_paths(["docs/x"]) == (["docs/x"], [])
    links = {"docs/x": CI, ".github": AGENT}
    assert gitops.split_config_paths(["docs/x", ".envrc", ".github"], links) == (
        [".github"],
        ["docs/x", ".envrc"],
    )


# --- (5) (6) (7) (8) symlinks, through a delivery's measure ---


def _linked(remote, tmp_path, link: str, target: str):  # noqa: F811
    repo, auth, *_ = remote
    start = gitops.fetch_target(auth, repo, "octo/app", "main").target_sha
    path, branch = worktrees.ensure_worktree_at(repo, tmp_path / "wt", "t_9", start)
    commit(path, "src/ok.py", "x = 1\n", "ordinary")
    (path / link).parent.mkdir(parents=True, exist_ok=True)
    os.symlink(target, path / link)
    git("add", "-A", cwd=path)
    git(*ID, "commit", "-m", "link", cwd=path)
    assert git("ls-files", "-s", "--", link, cwd=path).split()[0] == "120000"
    return repo, path, branch, start, git("rev-parse", "HEAD", cwd=path)


@pytest.mark.parametrize(
    ("link", "target", "kind"),
    [
        ("docs/x", "../.github/workflows", CI),
        ("y", "/abs/.gitlab/ci.yml", CI),
        ("tools/hook", "../.husky/pre-commit", CI),
        (".github", "elsewhere", CI),
        ("docs/c", "../.claude", AGENT),
        ("docs/m", "../CLAUDE.md", AGENT),
        ("z", "/abs/.codex/config.toml", AGENT),
        (".github", ".claude", AGENT),  # a CI name pointing into agent config
        (".claude", "elsewhere", AGENT),
    ],
)
def test_a_symlink_takes_the_kind_of_what_it_points_into(
    remote,  # noqa: F811
    tmp_path,
    link,
    target,
    kind,
):
    repo, path, branch, start, head = _linked(remote, tmp_path, link, target)
    assert gitops.symlinks_into_agent_config(repo, start, head) == [link]  # (7)
    assert gitops.symlink_config_kinds(repo, start, head) == {link: kind}
    measured = gitops.measure(repo, path, branch, start)
    assert measured.agent_config_paths == [link]
    assert gitops.gate_kinds(repo, start, head, [link]) == [kind]


@pytest.mark.parametrize(
    ("link", "target"), [("docs/x", "../.github"), (".github", "x")]
)
def test_an_unreadable_link_target_counts_as_agent_configuration(
    remote,  # noqa: F811
    tmp_path,
    monkeypatch,
    link,
    target,
):
    repo, _path, _branch, start, head = _linked(remote, tmp_path, link, target)
    monkeypatch.setattr(gitops, "_link_target", lambda _repo, _blob: None)
    assert gitops.symlinks_into_agent_config(repo, start, head) == [link]
    assert gitops.symlink_config_kinds(repo, start, head) == {link: AGENT}
    assert gitops.gate_kinds(repo, start, head, [link]) == [AGENT]


def test_gate_kinds_fall_back_to_names_and_never_raise(remote):  # noqa: F811 (8)
    repo, *_ = remote
    a, b = "a" * 40, "b" * 40
    assert gitops.gate_kinds(None, a, b, [".envrc"]) == [CI]
    assert gitops.gate_kinds(None, a, b, ["docs/x", ".envrc"]) == [AGENT, CI]
    assert gitops.gate_kinds(repo, a, b, [".github/workflows/ci.yml"]) == [CI]
    assert gitops.gate_kinds(repo, "--output=/tmp/x", "HEAD", ["CLAUDE.md"]) == [AGENT]
    assert gitops.gate_kinds(repo, a, b, []) == []


# --- (1) (2) (3) (9) the delivery gate's text ---


def _question(body: dict) -> Question:
    return Question(
        id="q_1",
        run_id=None,
        kind="approval",
        body={"gate": "agent_config", "actions": ["allow", "deny"], **body},
        status="pending",
        answer=None,
        answered_by=None,
        answered_via=None,
        answered_at=None,
        created_at="2026-10-06T00:00:00Z",
        workflow_id="wf_1",
        step_id="st_1",
    )


def _task() -> Task:
    return Task(
        id="t_1", title="T", body="", repo="app", linear_id=None, parent_id=None,
        status="active", queue_pos=None, phase="", default_runtime="claude",
        worktree=None, branch=None, created_at="", workflow="deliver",
    )  # fmt: skip


def gate_lines(q: Question) -> list[str]:
    """The gate's own block: from the heading to the next blank line."""
    lines = render.render_workflow_question(q, _task(), "https://sb").text.splitlines()
    start = lines.index(HEADING)
    end = lines.index("", start) if "" in lines[start:] else len(lines)
    return lines[start:end]


def test_a_ci_only_change_names_what_ci_does():  # (1)
    q = _question(
        {"paths": [".github/workflows/ci.yml", "docs/x"], "config_kinds": [CI]}
    )
    assert gate_lines(q) == [
        HEADING,
        "• .github/workflows/ci.yml",
        "• docs/x",
        CI_GATE_EFFECT,
    ]


@pytest.mark.parametrize("kinds", [[AGENT, CI], [CI, AGENT]])
def test_a_mixed_change_names_both_agent_first(kinds):  # (2)
    q = _question({"paths": ["CLAUDE.md", ".envrc"], "config_kinds": kinds})
    assert gate_lines(q) == [
        HEADING,
        "• CLAUDE.md",
        "• .envrc",
        GATE_EFFECT,
        CI_GATE_EFFECT,
    ]


def test_an_agent_only_change_is_unchanged():  # (3)
    q = _question({"paths": ["CLAUDE.md"], "config_kinds": [AGENT]})
    assert gate_lines(q) == [HEADING, "• CLAUDE.md", GATE_EFFECT]
    assert GATE_EFFECT == (
        "Agents in this repo will follow these instructions, from the base "
        "branch after merge."
    )


def test_the_detail_still_follows_the_effect_lines():
    q = _question(
        {"paths": [".travis.yml"], "config_kinds": [CI], "detail": "Draft. Allow?"}
    )
    assert gate_lines(q)[-2:] == [CI_GATE_EFFECT, "Draft. Allow?"]


MISSING = object()


@pytest.mark.parametrize(
    "kinds", [MISSING, None, "ci", [], ["ci", "evil"], [1], [["ci"]], {}]
)
@pytest.mark.parametrize(
    ("paths", "effects"),
    [
        ([".envrc"], [CI_GATE_EFFECT]),
        (["CLAUDE.md"], [GATE_EFFECT]),
        ([".envrc", "docs/x"], [GATE_EFFECT, CI_GATE_EFFECT]),  # a link: agent
        ([], [GATE_EFFECT]),
        ("not a list", [GATE_EFFECT]),
    ],
)
def test_without_usable_kinds_the_names_decide(kinds, paths, effects):  # (9)
    body = {"paths": paths}
    if kinds is not MISSING:
        body["config_kinds"] = kinds
    lines = gate_lines(_question(body))
    assert [x for x in lines if x in (GATE_EFFECT, CI_GATE_EFFECT)] == effects


def test_stored_kinds_never_hide_an_agent_path():  # (9)
    q = _question({"paths": ["CLAUDE.md", ".envrc"], "config_kinds": [CI]})
    assert gate_lines(q)[-2:] == [GATE_EFFECT, CI_GATE_EFFECT]


# --- (10) the draft-publish gate records its kinds ---


@pytest.fixture
def _no_backoff(monkeypatch):
    async def no_sleep(_seconds: float) -> None:
        return None

    monkeypatch.setattr(publication.PublishStep, "sleep", staticmethod(no_sleep))


@pytest.mark.parametrize(
    ("files", "kinds"),
    [
        ({".travis.yml": "script: make\n"}, [CI]),
        ({".travis.yml": "script: make\n", "CLAUDE.md": "x\n"}, [AGENT, CI]),
        ({".claude/settings.json": "{}\n"}, [AGENT]),
    ],
)
async def test_the_draft_publish_gate_records_its_kinds(
    world, _no_backoff, files, kinds
):
    p = world.publishable(
        not_approved=True,
        status="corrections_required",
        verdict="corrections_required",
        files={**files, "health.py": "ok\n"},
    )
    await world.advance(p.wf_id)
    q = world.question(p.wf_id)
    assert q is not None and q.body["gate"] == "agent_config"
    assert q.body["config_kinds"] == kinds
    effects = [x for x in gate_lines(q) if x in (GATE_EFFECT, CI_GATE_EFFECT)]
    assert effects == [{AGENT: GATE_EFFECT, CI: CI_GATE_EFFECT}[k] for k in kinds]
    assert world.prs() == []


# --- (11) (12) stack reviews: the reviewing agent's configuration only ---


def _measure(st):
    metas = st.metas()
    heads, tips = st.fetch(metas)
    return snapshot.measure_stack(
        st.repo, SLUG, st.snap_id, metas, heads, tips, trusted=st.trusted()
    )


def _two(st) -> None:
    """Review #11 and #12 only (#13 adds `.claude/settings.json`)."""
    st.branches = {11: "stack-a", 12: "stack-b"}
    st.bases = {11: "main", 12: "stack-a"}


def test_a_stack_touching_only_ci_records_no_config(tmp_path):  # (11)
    st = build_stack(tmp_path)
    st.commit("stack-a", {".gitlab-ci.yml": "test:\n  script: make\n"}, "a: ci")
    st.branch("stack-b", "stack-a")  # restacked on #11's new tip
    st.commit(
        "stack-b",
        {"lock.py": "LOCK = 2\n", ".github/workflows/ci.yml": "on: push\n"},
        "b: lock and ci",
    )
    st.commit("stack-b", {}, "b: link", links={"docs/wf": "../.github/workflows"})
    st.push()
    _two(st)
    taken = _measure(st)
    assert [p.agent_config_paths for p in taken.prs] == [(), ()]
    assert taken.agent_config_paths == ()
    assert stack_intake._first_step(taken)[0] == "review_pr"  # no stack_gate


def test_claude_md_and_ci_gate_only_claude_md(tmp_path):  # (11)
    st = build_stack(tmp_path)
    st.commit(
        "stack-c",
        {"CLAUDE.md": "x\n", ".github/workflows/ci.yml": "on: push\n", ".envrc": "x\n"},
        "c: mixed",
    )
    st.push()
    taken = _measure(st)
    assert [p.agent_config_paths for p in taken.prs[:2]] == [(), ()]
    assert taken.prs[2].agent_config_paths == (".claude/settings.json", "CLAUDE.md")
    assert taken.agent_config_paths == (".claude/settings.json", "CLAUDE.md")
    kind, step_input = stack_intake._first_step(taken)
    assert kind == "stack_gate"
    assert step_input["paths"] == [
        {"pr": 13, "paths": [".claude/settings.json", "CLAUDE.md"]}
    ]


@pytest.mark.parametrize(
    ("target", "gated"),
    [("../.claude", True), ("../CLAUDE.md", True), ("../.github/workflows", False)],
)
def test_a_stack_symlink_gates_by_its_target(tmp_path, target, gated):  # (12)
    st = build_stack(tmp_path)
    st.commit("stack-b", {}, "b: link", links={"docs/l": target})
    st.push()
    _two(st)
    taken = _measure(st)
    assert taken.prs[1].agent_config_paths == (("docs/l",) if gated else ())
    assert taken.agent_config_paths == (("docs/l",) if gated else ())


def test_an_unreadable_stack_link_still_gates(tmp_path, monkeypatch):  # (12)
    st = build_stack(tmp_path)
    st.commit("stack-b", {}, "b: link", links={"docs/l": "../.github/workflows"})
    st.push()
    _two(st)
    monkeypatch.setattr(gitops, "_link_target", lambda _repo, _blob: None)
    taken = _measure(st)
    assert taken.prs[1].agent_config_paths == ("docs/l",)


def _below(tmp_path, files: dict[str, str], links: dict[str, str] | None = None):
    """#11 (stack-a) adds `files`; #12 alone is reviewed on top of it."""
    st = build_stack(tmp_path)
    st.commit("stack-a", files, "a: below", links=links)
    st.branch("stack-b", "stack-a")
    st.commit("stack-b", {"lock.py": "LOCK = 2\n"}, "b2")
    st.push()
    st.branches, st.bases = {12: "stack-b"}, {12: "stack-a"}
    return _measure(st)


def test_ci_below_the_bottom_pr_is_not_gated(tmp_path):  # (12)
    taken = _below(
        tmp_path,
        {".github/workflows/x.yml": "on: push\n", ".pre-commit-config.yaml": "x\n"},
        {"docs/wf": "../.github/workflows"},
    )
    assert taken.prs[0].agent_config_paths == ()
    assert taken.agent_config_paths == ()


def test_agent_config_below_the_bottom_pr_still_gates(tmp_path):  # (12)
    taken = _below(
        tmp_path,
        {".github/workflows/x.yml": "on: push\n", "CLAUDE.md": "x\n"},
        {"docs/c": "../.claude"},
    )
    assert taken.prs[0].agent_config_paths == ()  # #12's own diff has none
    assert taken.agent_config_paths == ("CLAUDE.md", "docs/c")
