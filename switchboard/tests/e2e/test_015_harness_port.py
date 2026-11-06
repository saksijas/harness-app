"""015 end to end: real composed agents spawned with the orchestrator's own
`spawn_agent`, their specs built by RunManager._compose_spec and their first
prompts by compose.agents.prompt_for.

Failure modes written down before the code:
1. a build or review agent's first prompt lacks the repo's checklist or a
   target document, or carries the copy on the agent's own branch instead of
   the default branch's; a read agent gets them;
2. a tier's model does not reach a Claude agent's spec, a build agent
   without a tier skips the `build` tier, or a Codex agent gets a Claude
   model;
3. an unknown tier is accepted;
4. the default config changes a model (every tier null)."""

import yaml

from switchboard.compose import agents as compose_agents
from switchboard.config import ComposeSettings
from tests.e2e.compose_harness import ComposeWorld
from tests.e2e.m4_harness import git

COMMIT = ("-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm")


def first_prompt(w: ComposeWorld, agent_id: str) -> str:
    ag = w.agent(agent_id)
    return next(p for s, p in w.fake(ag.runtime).started if s.run_id == ag.run_id)


def test_review_documents_and_model_tiers(tmp_path, monkeypatch) -> None:
    w = ComposeWorld(tmp_path, monkeypatch)
    path = w.cfg / "switchboard.yaml"
    data = yaml.safe_load(path.read_text())
    tiers = {"plan": "claude-plan-x", "build": "claude-build-x", "fix": "claude-fix-x"}
    data["compose"]["model_tiers"] = tiers
    path.write_text(yaml.safe_dump(data))
    review = {"checklist": "docs/cl.md", "target_documents": ["docs/spec.md"]}
    w.edit_repo(review=review)
    (w.repo_path / "docs").mkdir(exist_ok=True)
    (w.repo_path / "docs/cl.md").write_text("- grep the old spelling\n")
    (w.repo_path / "docs/spec.md").write_text("The spec: refusals write nothing.\n")
    git("add", "docs", cwd=w.repo_path)
    git(*COMMIT, "review docs", cwd=w.repo_path)
    w.config_capacity(
        max_concurrent_runs=16,
        accounts={"claude": [("c1", 8)], "codex": [("x1", 8)]},
    )
    w.start()
    try:
        t = w.open_composed("Add login", "login, tested")
        agents = {
            "build": w.spawn(t, "build", "claude"),
            "fix": w.spawn(t, "build", "claude", tier="fix"),
            "plan": w.spawn(t, "build", "claude", tier="plan"),
            "review": w.spawn(t, "review", "claude"),
            "read": w.spawn(t, "read", "claude"),
            "codex": w.spawn(t, "build", "codex", tier="fix"),
        }
        default = w.config.settings.default_model("claude")
        models = {k: w.agents.agent_spec(a).model for k, a in agents.items()}
        assert models == {
            "build": "claude-build-x", "fix": "claude-fix-x", "plan": "claude-plan-x",
            "review": default, "read": default,
            "codex": w.config.settings.default_model("codex"),
        }, models  # fmt: skip

        prompts = {k: first_prompt(w, a) for k, a in agents.items()}
        for k in ("build", "fix", "review"):
            p = prompts[k]
            assert "<<<DATA review_checklist" in p and "grep the old spelling" in p, k
            assert "<<<DATA target_document" in p and "path: docs/spec.md" in p, k
        assert "review_checklist" not in prompts["read"]
        assert "smallest correct fix" in prompts["build"]
        assert "hypothetical callers" in prompts["review"]
        w.record("1-2 documents in the prompts, tiers in the specs", models=models)

        bad = w.spawn_raw(t, "build", "claude", tier="cheapest")
        assert bad["is_error"], bad
        w.record("3 an unknown tier is refused", result=bad["result"][:200])
    finally:
        w.stop()


def test_the_default_tiers_are_off() -> None:
    tiers = ComposeSettings().model_tiers
    assert (tiers.plan, tiers.build, tiers.fix) == (None, None, None)
    assert compose_agents.TIERS == ("plan", "build", "fix")


# 063 agent notes
def test_repo_agent_notes_reach_every_composed_agent(tmp_path, monkeypatch) -> None:
    w = ComposeWorld(tmp_path, monkeypatch)
    w.edit_repo(agent_notes="DB: source apps/x/.env.local. Never run pnpm install.")
    w.config_capacity(max_concurrent_runs=8, accounts={"claude": [("c1", 8)]})
    w.start()
    try:
        t = w.open_composed("Add login", "login, tested")
        agents = {k: w.spawn(t, k, "claude") for k in ("build", "review", "read")}
        for k, a in agents.items():
            p = first_prompt(w, a)
            assert compose_agents.NOTES_HEAD in p, k
            assert "Never run pnpm install." in p, k
            # the operator's notes sit outside the brief's DATA fence
            assert p.index(compose_agents.NOTES_HEAD) < p.index("<<<DATA"), k
        w.record("063 repo notes in every first prompt", agents=list(agents))
    finally:
        w.stop()


def test_no_agent_notes_adds_nothing(tmp_path, monkeypatch) -> None:
    w = ComposeWorld(tmp_path, monkeypatch)
    w.config_capacity(max_concurrent_runs=8, accounts={"claude": [("c1", 8)]})
    w.start()
    try:
        t = w.open_composed("Add login", "login, tested")
        p = first_prompt(w, w.spawn(t, "build", "claude"))
        assert compose_agents.NOTES_HEAD not in p
    finally:
        w.stop()


# end 063
