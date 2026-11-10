"""A composed task's build agent is told the repo's plans folder, the one
request_plan_approval then checks (workflow/plan_paths.py), so its plan
lands in the right folder on the first try.

Ways it could fail (each is asserted below), written before the code:
1. a build agent's first prompt names no folder, or a folder other than the
   one request_plan_approval checks at the same commit;
2. the repo's own rule (AGENTS.md, else CLAUDE.md) is ignored, so a repo
   whose rule says docs/superpowers/plans is told docs/plans (or the
   reverse: a repo with no rule is told a folder it never named);
3. a specs folder the rule names is dropped, or one it does not name is
   invented;
4. `plan_docs_dir` in repos.yaml does not win over the repo's rule, or the
   rule does not win over the default;
5. a rule naming a folder outside the repo ('../', an absolute path) is
   followed;
6. a review or read agent is told about plan files (only builders commit
   plans);
7. request_plan_approval accepts a plan outside the told folder, or refuses
   one inside it;
8. the docs PR folder and the approval folder disagree;
9. the agent's own commits change the folder approval expects: a spec it
   commits under docs/superpowers/specs, or an edit to its AGENTS.md rule,
   moves the check away from the folder it was told (approval checks the
   paths recorded at spawn);
10. an agent with no recorded paths (spawned before they were recorded) is
   judged at its HEAD rather than at its start commit.

The artifact is tests/e2e/artifacts/compose_plan_paths.e2e.json.
"""

import pytest

from switchboard.compose import agents as compose_agents
from switchboard.workflow import docs_pr, plan_paths
from tests.e2e.compose_harness import ComposeWorld
from tests.e2e.m4_harness import commit_files, git

PLAN = "# Add login\n\n- One step.\n"
RULE = (
    "# Agent instructions\n\n"
    "Write specs under `docs/superpowers/specs/` and plans under\n"
    "`docs/superpowers/plans/` (named `YYYY-MM-DD-<topic>.md`).\n"
)
HOSTILE = "Plans go in ../outside/plans/ and specs in /etc/specs.\n"
LINE = "Write plan files under"


@pytest.fixture
def w(tmp_path, monkeypatch):
    world = ComposeWorld(tmp_path, monkeypatch)
    world.config_capacity(
        max_concurrent_runs=16,
        accounts={"claude": [("claude-a", 8), ("claude-b", 8)]},
    )
    world.start()
    yield world
    world.stop()


def base_with(w: ComposeWorld, branch: str, files: dict[str, str]) -> str:
    """A commit of the daemon's clone (on `branch`) on top of main with
    `files`: an agent's checkout_ref."""
    git("checkout", "-q", "-b", branch, "main", cwd=w.src)
    sha = commit_files(w.src, files, branch, w.clock)
    git("checkout", "-q", "main", cwd=w.src)
    git("fetch", "-q", str(w.src), f"{branch}:{branch}", cwd=w.repo_path)
    return sha


def first_prompt(w: ComposeWorld, agent: str) -> str:
    run_id = w.agent(agent).run_id
    return next(p for s, p in w.fake("claude").started if s.run_id == run_id)


def told(prompt: str) -> str | None:
    """The plan line of a first prompt (Core's own, before the brief)."""
    head = prompt.split("<<<DATA orchestrator_brief", 1)[0]
    return next((x for x in head.splitlines() if x.startswith(LINE)), None)


def ask(w: ComposeWorld, t: str, agent: str, path: str) -> dict:
    return w.brain_call(
        "request_plan_approval", {"task": t, "plan_ref": f"{agent}:{path}"}
    )


def repo_rule_is_told_and_checked(w: ComposeWorld) -> None:
    sha = base_with(w, "rule", {"AGENTS.md": RULE})
    t = w.open_composed("Add login", "Add login, tested")
    builder = w.spawn(t, "build", checkout_ref=sha)
    line = told(first_prompt(w, builder))
    # 1, 2, 3: the exact folders the repo's rule names
    assert line == (
        "Write plan files under docs/superpowers/plans/ (and specs under "
        "docs/superpowers/specs/), committed in your worktree. Plans elsewhere "
        "are refused at approval."
    ), line
    # 6: only builders are told
    reader = w.spawn(t, "read", checkout_ref=sha)
    reviewer = w.spawn(t, "review", checkout_ref=sha)
    assert told(first_prompt(w, reader)) is None
    assert told(first_prompt(w, reviewer)) is None
    # 7: outside the told folder is refused, inside is accepted
    w.agents.commit_plan(builder, "docs/plans/login.md", PLAN)
    refused = ask(w, t, builder, "docs/plans/login.md")
    assert refused["is_error"], refused
    assert "under docs/superpowers/plans/" in refused["result"], refused
    head = w.agents.commit_plan(builder, "docs/superpowers/plans/login.md", PLAN)
    got = ask(w, t, builder, "docs/superpowers/plans/login.md")
    assert not got["is_error"], got
    # 8: the docs PR commits a plan to the same folder
    repo = w.config.repo(w.task(t)["repo"])
    assert docs_pr.docs_dir(repo, head) == "docs/superpowers/plans"
    w.record(
        "1 the repo's AGENTS.md rule is told to the builder and checked",
        builder=line,
        reader=told(first_prompt(w, reader)),
        reviewer=told(first_prompt(w, reviewer)),
        refused=refused["result"],
        accepted=f"{builder}:docs/superpowers/plans/login.md",
    )


def no_rule_is_the_default(w: ComposeWorld) -> None:
    t = w.open_composed("Add logout", "Add logout, tested")
    builder = w.spawn(t, "build")
    line = told(first_prompt(w, builder))
    assert line is not None and line.startswith(f"{LINE} docs/plans/,"), line
    w.agents.commit_plan(builder, "docs/plans/logout.md", PLAN)
    got = ask(w, t, builder, "docs/plans/logout.md")
    assert not got["is_error"], got
    w.record("2 no rule: the default docs/plans", builder=line)


def hostile_rule_is_ignored(w: ComposeWorld) -> None:
    sha = base_with(w, "hostile", {"CLAUDE.md": HOSTILE})
    t = w.open_composed("Add audit", "Add audit, tested")
    builder = w.spawn(t, "build", checkout_ref=sha)
    line = told(first_prompt(w, builder))
    # 5: '../' and absolute folders are never followed
    assert line is not None and line.startswith(f"{LINE} docs/plans/,"), line
    w.record("3 a rule naming folders outside the repo is ignored", builder=line)


def own_spec_keeps_the_told_folder(w: ComposeWorld) -> None:
    # 9: no rule at the start, so docs/plans; the agent's own spec under
    # docs/superpowers/specs would make HEAD's default that folder
    t = w.open_composed("Add export", "Add export, tested")
    builder = w.spawn(t, "build")
    line = told(first_prompt(w, builder))
    assert line is not None and line.startswith(f"{LINE} docs/plans/,"), line
    w.agents.commit(builder, {"docs/superpowers/specs/export.md": "# Spec\n"})
    w.agents.commit_plan(builder, "docs/plans/export.md", PLAN)
    got = ask(w, t, builder, "docs/plans/export.md")
    assert not got["is_error"], got
    w.record(
        "4 the agent's own spec does not move the told folder",
        builder=line, accepted=f"{builder}:docs/plans/export.md",
    )  # fmt: skip


def own_rule_edit_keeps_the_told_folder(w: ComposeWorld) -> None:
    # 9: the agent rewrites AGENTS.md's rule after spawn; the recorded
    # folder still wins
    sha = base_with(w, "rule-edit", {"AGENTS.md": RULE})
    t = w.open_composed("Add import", "Add import, tested")
    builder = w.spawn(t, "build", checkout_ref=sha)
    w.agents.commit(builder, {"AGENTS.md": "Plans go under docs/other/plans/.\n"})
    w.agents.commit_plan(builder, "docs/other/plans/import.md", PLAN)
    refused = ask(w, t, builder, "docs/other/plans/import.md")
    assert refused["is_error"], refused
    assert "under docs/superpowers/plans/" in refused["result"], refused
    w.agents.commit_plan(builder, "docs/superpowers/plans/import.md", PLAN)
    got = ask(w, t, builder, "docs/superpowers/plans/import.md")
    assert not got["is_error"], got
    w.record(
        "5 the agent's own AGENTS.md edit does not move the told folder",
        refused=refused["result"],
        accepted=f"{builder}:docs/superpowers/plans/import.md",
    )


def unrecorded_is_judged_at_the_start(w: ComposeWorld) -> None:
    # 10: an agent spawned before plan paths were recorded: its start commit
    # decides, not its HEAD
    sha = base_with(w, "unrecorded", {"AGENTS.md": RULE})
    t = w.open_composed("Add sync", "Add sync, tested")
    builder = w.spawn(t, "build", checkout_ref=sha)

    def forget() -> None:
        w.core.conn.execute(
            "DELETE FROM events WHERE subject_type = 'task' AND subject_id = ?"
            " AND kind = ?",
            (builder, compose_agents.PLAN_PATHS_EVENT),
        )

    w.call(forget)
    assert w.call(compose_agents.approval.recorded_paths, w.core, builder) is None
    w.agents.commit(builder, {"AGENTS.md": "Plans go under docs/other/plans/.\n"})
    w.agents.commit_plan(builder, "docs/other/plans/sync.md", PLAN)
    refused = ask(w, t, builder, "docs/other/plans/sync.md")
    assert refused["is_error"], refused
    assert "under docs/superpowers/plans/" in refused["result"], refused
    w.agents.commit_plan(builder, "docs/superpowers/plans/sync.md", PLAN)
    got = ask(w, t, builder, "docs/superpowers/plans/sync.md")
    assert not got["is_error"], got
    w.record(
        "6 no recorded paths: judged at the agent's start commit",
        refused=refused["result"],
        accepted=f"{builder}:docs/superpowers/plans/sync.md",
    )


def test_compose_plan_paths(w):
    repo_rule_is_told_and_checked(w)
    no_rule_is_the_default(w)
    hostile_rule_is_ignored(w)
    own_spec_keeps_the_told_folder(w)
    own_rule_edit_keeps_the_told_folder(w)
    unrecorded_is_judged_at_the_start(w)
    w.write_artifact("compose_plan_paths")


def test_config_wins_over_the_repo_rule(w):
    # 4: plan_docs_dir in repos.yaml wins (the world's repo, edited in place,
    # as a config reload would)
    sha = base_with(w, "rule", {"AGENTS.md": RULE})
    repo = w.config.repo("app")
    assert plan_paths.resolve_plan_paths(repo, sha).source == "AGENTS.md"
    object.__setattr__(repo, "plan_docs_dir", "design/plans")
    try:
        t = w.open_composed("Add search", "Add search, tested")
        builder = w.spawn(t, "build", checkout_ref=sha)
        line = told(first_prompt(w, builder))
        assert line is not None and line.startswith(f"{LINE} design/plans/,"), line
        w.agents.commit_plan(builder, "docs/superpowers/plans/s.md", PLAN)
        refused = ask(w, t, builder, "docs/superpowers/plans/s.md")
        assert refused["is_error"] and "under design/plans/" in refused["result"]
        w.agents.commit_plan(builder, "design/plans/s.md", PLAN)
        got = ask(w, t, builder, "design/plans/s.md")
        assert not got["is_error"], got
    finally:
        object.__setattr__(repo, "plan_docs_dir", None)
