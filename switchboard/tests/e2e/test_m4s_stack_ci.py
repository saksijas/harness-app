"""M4S final fix E (the product review's P3): the stack-review gate is about
the reviewing agent's configuration only. A stack review never runs CI, so
CI and automation paths (Task 16's set) never raise `stack_config`.

World `ci_only`: #11 (the base branch below the reviewed #12) adds
`.gitlab-ci.yml`; #12 adds `.github/workflows/ci.yml` and
`.pre-commit-config.yaml`. The operator reviews #12 alone: no gate, the
reviewer starts at once, the review completes.

World `mixed`: #12 adds `CLAUDE.md` and `.github/workflows/ci.yml`; #11
below it adds `.envrc`. One gate, listing only `#12 CLAUDE.md`, in the
reviewing-agent wording with GATE_EFFECT, on Telegram too; `allow` ->
reviewed and completed.

Failure modes, written down first:
(1) a CI-only stack still asks the operator (a false gate, with "agents
    will follow" text), or no reviewer starts;
(2) a mixed stack's gate lists a CI path, blames a PR for CI only
    (`config_prs`), or lists CI from below the bottom PR;
(3) the snapshot rows keep CI paths, so the S7 re-check at launch refuses
    the reviewer of a CI-only stack;
(4) the gate's text says "agent or CI configuration", loses GATE_EFFECT,
    or prints CI's effect line;
(5) anything is written to GitHub;
(6) two runs give different artifacts.
"""

from switchboard.workflow.repo_instructions import CI_GATE_EFFECT, GATE_EFFECT
from tests.e2e.m4_harness import write_world_artifact
from tests.e2e.m4b_harness import (
    DEFAULT_STACK,
    StackAgents,
    StackWorld,
    post_stack,
    with_files,
)

ARTIFACT = "m4s_stack_ci"
CI_YML = "on: pull_request\njobs:\n  x:\n    steps:\n      - run: make\n"
CI_ONLY = with_files(
    with_files(DEFAULT_STACK, 11, {".gitlab-ci.yml": "test:\n  script: make\n"}),
    12,
    {".github/workflows/ci.yml": CI_YML, ".pre-commit-config.yaml": "repos: []\n"},
)
MIXED = with_files(
    with_files(DEFAULT_STACK, 11, {".envrc": "export X=1\n"}),
    12,
    {"CLAUDE.md": "Run the tests.\n", ".github/workflows/ci.yml": CI_YML},
)


def _texts(w: StackWorld) -> list[str]:
    w.telegram_settled()
    return [m["text"] for m in w.telegram.sent]


def test_m4s_stack_ci_only(tmp_path, monkeypatch):
    w = StackWorld(tmp_path, monkeypatch, stack=CI_ONLY)
    before = w.remote.refs()
    w.start()
    a = StackAgents(w)
    try:
        resp = post_stack(w, [12])
        assert resp.status_code == 201, resp.text
        _, run = w.open_stack_run("review_pr", pr=12)  # (1) no gate first
        assert w.question() is None
        view = w.stack_view()
        assert view["snapshot"]["agent_config_paths"] == ()  # (3)
        assert view["prs"][0]["agent_config_paths"] == ()
        assert len(w.fake("claude").started) == 1
        w.record("no gate: the reviewer starts", **w.stack_facts())

        a.stack_verdict(run)
        a.finish(run)
        w.wait_status("completed")
        texts = _texts(w)
        assert not any(GATE_EFFECT in t or CI_GATE_EFFECT in t for t in texts)
        assert w.forbidden_gh_calls() == []  # (5)
        assert w.remote_refs_unchanged() and w.remote.refs() == before
        w.record("completed", **w.stack_facts())
    finally:
        w.stop()
    write_world_artifact(w, ARTIFACT, "ci_only")  # (6)


def test_m4s_stack_ci_mixed(tmp_path, monkeypatch):
    w = StackWorld(tmp_path, monkeypatch, stack=MIXED)
    before = w.remote.refs()
    w.start()
    a = StackAgents(w)
    try:
        resp = post_stack(w, [12])
        assert resp.status_code == 201, resp.text
        gate = w.wait(w.question, "the stack gate")
        body = gate["body"]
        assert body["gate"] == "stack_config"
        assert body["paths"] == ["#12 CLAUDE.md"]  # (2) no CI, none from below
        assert body["config_prs"] == [12]
        detail = body["detail"]
        assert detail == (
            f"PR #12 of this stack changes 1 agent-configuration file. {GATE_EFFECT}"
            " Allow?"
        )  # (4)
        assert "CI" not in detail and CI_GATE_EFFECT not in detail
        assert w.fake("claude").started == []
        view = w.stack_view()
        assert view["snapshot"]["agent_config_paths"] == ("CLAUDE.md",)
        assert view["prs"][0]["agent_config_paths"] == ("CLAUDE.md",)
        texts = _texts(w)
        [text] = [t for t in texts if "#12 CLAUDE.md" in t]
        lines = [x for x in text.splitlines() if x and not x.startswith("Details: ")]
        assert lines[1:] == [
            "A PR in this stack changes files that configure the reviewing agent"
            " (settings, hooks or instructions):",
            "• #12 CLAUDE.md",
            f"{GATE_EFFECT} Allow?",
        ]
        w.record(
            "gated: CLAUDE.md only",
            gate=lines,
            paths=body["paths"],
            config_prs=body["config_prs"],
            detail=detail,
            **w.stack_facts(),
        )

        r = w.answer(gate["id"], {"action": "allow"})
        assert r.status_code == 200, r.text
        _, run = w.open_stack_run("review_pr", pr=12)
        a.stack_verdict(run)
        a.finish(run)
        w.wait_status("completed")
        assert w.forbidden_gh_calls() == []  # (5)
        assert w.remote_refs_unchanged() and w.remote.refs() == before
        w.record("completed", **w.stack_facts())
    finally:
        w.stop()
    write_world_artifact(w, ARTIFACT, "mixed")  # (6)
