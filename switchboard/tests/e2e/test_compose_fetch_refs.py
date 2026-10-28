"""A composed agent's checkout fetches what its task names before the agent
starts (orchestrator first, item 3; compose/fetch.py).

Failure modes: the PR or branch the brief links is not in the clone when the
agent starts (the jo-loans planner's missing spec); the fetch writes a branch
instead of Core's own refs/switchboard/fetch/...; it goes to GitHub around
Switchboard's remote.gitconfig (this world's global config sends any such
fetch to a decoy); another repo's link is fetched; a link that cannot be
fetched blocks the agent's start instead of leaving a notebook line; the
agent's first prompt does not say where the refs are.

One artifact, `compose_fetch_refs`."""

from tests.e2e.compose_harness import ComposeWorld
from tests.e2e.m4_harness import SLUG, git


def test_compose_fetch_refs(tmp_path, monkeypatch):
    w = ComposeWorld(tmp_path, monkeypatch)
    w.start()
    try:
        pr = w.gh_open_pr("feature/spec", {"docs/spec.md": "the spec\n"})
        git("update-ref", f"refs/pull/{pr.number}/head", pr.sha, cwd=w.bare)
        t = w.open_composed("Plan the loans page", "plan it from the spec")
        brief = (
            f"Plan from https://github.com/{SLUG}/pull/{pr.number} and the branch "
            f"https://github.com/{SLUG}/tree/feature/spec; ignore "
            "https://github.com/evil/app/pull/1; the old one is "
            f"https://github.com/{SLUG}/pull/999."
        )
        clone = w.config.repo("app").path
        heads_before = git("for-each-ref", "refs/heads", cwd=clone)
        agent = w.spawn(t, "read", "claude", brief=brief)
        fetched = git(
            "for-each-ref", "--format=%(refname) %(objectname)",
            "refs/switchboard/fetch", cwd=clone,
        ).splitlines()  # fmt: skip
        assert sorted(fetched) == sorted(
            [
                f"refs/switchboard/fetch/branch/feature/spec {pr.sha}",
                f"refs/switchboard/fetch/pr/{pr.number} {pr.sha}",
            ]
        )
        assert git("for-each-ref", "refs/heads", cwd=clone) == heads_before
        spec = f"refs/switchboard/fetch/pr/{pr.number}:docs/spec.md"
        assert git("show", spec, cwd=clone) == "the spec"
        prompt = next(
            p for s, p in w.fake("claude").started if s.run_id == w.agent(agent).run_id
        )
        line = next(x for x in prompt.split("\n\n") if x.startswith("Core fetched"))
        assert f"refs/switchboard/fetch/pr/{pr.number}" in line
        notebook = w.notebook(t)
        assert "Core could not fetch pr:999" in notebook
        assert "evil" not in line
        w.record(
            "fetched before the agent started",
            refs=[r.split()[0] for r in sorted(fetched)],
            prompt_line=line.replace(pr.sha[:12], "<sha>"),
            notebook_line=next(
                x.strip() for x in notebook.splitlines() if "could not fetch" in x
            ),
            agent_state=w.agent(agent).state,
        )
        w.write_artifact("compose_fetch_refs")
    finally:
        w.stop()
