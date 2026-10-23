"""The gh rule line in agents' prompts (D7, workflow/prompting.gh_line).

Live, on GhWorld: the delivery's planner and builder prompts (no PR yet,
then PR #7 adopted), a manual planner's, a helper's and a composed read
agent's first prompts, a Codex reviewer's (with the escalation note), and
`lib`'s (byte-identical to before). Composed, with the line: every step
template (plan, revision, build, fixup, correction, review, rereview,
follow-up, restart), the stack review prompts, the helper prompts and the
composed agent's prompt.

Failure modes written down before the code:
1. a prompt promises gh on a run that has none (`lib`, a Pair run, C0's
   Codex fallback), or misses it on one that has it;
2. a build-level prompt names no PR (or a stale one): it must say #N, or
   that the task has no PR yet;
3. a Codex prompt lacks the escalation note;
4. a prompt without gh changes at all (byte for byte);
5. the line lands inside a data fence (agents read fences as data).
"""

from types import SimpleNamespace

from switchboard import config as config_mod
from switchboard.compose.agents import prompt_for
from switchboard.core import agent_gh
from switchboard.core.runs import build_prompt
from switchboard.workflow import prompting as p
from tests.e2e.gh_harness import GhWorld, write_steps_artifact
from tests.e2e.m4_harness import Agents, codex_received, codex_script, to_build_gated
from tests.test_prompting import every_prompt
from tests.test_stack_prompts import combined, per_pr

ARTIFACT = "agents_gh_prompts"
READ = p.GH_READ_LINE.format(slug="octo/app")


def outside_fences(text: str) -> str:
    out, inside = [], False
    for line in text.splitlines():
        if line.startswith("<<<DATA "):
            inside = True
        elif line.startswith("<<<END DATA "):
            inside = False
        elif not inside:
            out.append(line)
    return "\n".join(out)


def has_line(text: str, line: str) -> bool:
    return line in outside_fences(text)


def test_agents_gh_prompts_live(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(config_mod, "MACOS", True)
    w = GhWorld(tmp_path, monkeypatch)
    log = codex_script(w, {"turns": []})
    w.helper_titles.add("Helper on app")
    w.compose_titles.add("Composed read agent on app")
    w.start()
    try:
        # 1. the delivery: the planner reads; the builder has no PR yet
        a = Agents(w)
        f = to_build_gated(w, a, "Queue 409 (gh prompts)")
        plan_step = next(s for s in w.steps() if s["kind"] == "plan")
        planner = w.claude_client(w.run_of(plan_step)["id"]).queries[0]
        builder = w.claude_client(f["build_run"]["id"]).queries[0]
        assert has_line(planner, READ) and p.GH_NO_PR_LINE not in planner
        assert has_line(builder, READ) and has_line(builder, p.GH_NO_PR_LINE)
        assert p.FULL_ACCESS_LINE in builder  # still says Core publishes
        w.record("1 the delivery: planner reads; builder has no PR yet",
                 planner=has_line(planner, READ),
                 builder=[has_line(builder, READ),
                          has_line(builder, p.GH_NO_PR_LINE)])  # fmt: skip

        # 2. a delivery whose PR was adopted before the build: #7
        f2 = to_build_gated(
            w, a, "Queue 410 (gh prompts)",
            on_gate=lambda gate: w.own_pr(w.workflow()["task_id"], 7),
        )  # fmt: skip
        b2 = w.claude_client(f2["build_run"]["id"]).queries[0]
        own = p.GH_ACT_LINE.format(n=7, slug="octo/app")
        assert "gh pr comment 7 -R octo/app" in own  # correction p2: pinned
        assert has_line(b2, own) and p.GH_NO_PR_LINE not in b2
        w.record("2 a builder with its own PR: the line names #7",
                 builder=has_line(b2, own))  # fmt: skip

        # 3. manual runs: a planner, a helper and a composed read agent
        manual = {}
        for title in ("Planner on app", "Helper on app", "Composed read agent on app"):
            run = w.start_on(title, "app", mode="plan")
            text = w.claude_client(run["id"]).queries[0]
            assert has_line(text, READ), title
            manual[title] = has_line(text, READ)
            w.call(w.manager.stop, run["id"])
        w.record("3 manual planner, helper and composed read agent", manual=manual)

        # 4. a Codex reviewer: the line and the escalation note
        rv = w.start_on("Codex reviewer on app", "app", runtime="codex", mode="review")
        w.wait(lambda: codex_received(log, "turn/start"), "the reviewer's turn")
        sent = codex_received(log, "turn/start")[-1]["input"][0]["text"]
        assert has_line(sent, READ) and has_line(sent, p.GH_CODEX_NOTE)
        w.call(w.manager.stop, rv["id"])
        w.record("4 a Codex reviewer: the escalation note too",
                 note=has_line(sent, p.GH_CODEX_NOTE))  # fmt: skip

        # 5. C0's fallback: a full-access Codex builder is told gh is off
        n = len(codex_received(log, "turn/start"))
        cx = w.start_on("Codex builder on app", "app", runtime="codex")
        w.wait(lambda: len(codex_received(log, "turn/start")) > n, "the builder")
        sent = codex_received(log, "turn/start")[-1]["input"][0]["text"]
        assert has_line(sent, p.GH_CODEX_OFF_LINE) and READ not in sent
        w.call(w.manager.stop, cx["id"])
        w.record("5 C0's Codex fallback: the prompt says gh is off",
                 off=has_line(sent, p.GH_CODEX_OFF_LINE))  # fmt: skip

        # 6. lib and a Pair author: byte-identical to before (no gh)
        lb = w.start_on("Builder on lib", "lib")
        lib_text = w.claude_client(lb["id"]).queries[0]
        lib_task = w.call(w.core.get_task, w.run_row(lb["id"]).task_id)
        base = build_prompt(lib_task, "build")
        assert lib_text == base or lib_text.startswith(base + "\n\n")
        assert "gh is signed in" not in lib_text and "gh is not" not in lib_text
        author = w.start_pair_author("Pair author on app")
        pair_text = w.claude_client(author["id"]).queries[0]
        assert "gh is signed in" not in pair_text
        w.record("6 lib and a Pair author: no gh line, unchanged",
                 lib="gh is signed in" in lib_text,
                 pair="gh is signed in" in pair_text)  # fmt: skip
    finally:
        w.stop()
    w.write_artifact(ARTIFACT)


def access(level: str, number: int | None = None) -> agent_gh.GhAccess:
    cred = agent_gh.ConfigDirCredential(agent_gh.Path("/srv/gh"))
    pr = agent_gh.OwnPr("octo/app", number, "sb/t_1") if number else None
    return agent_gh.GhAccess(level, "octo/app", ("octo/app",), pr, cred, ())


def test_agents_gh_prompts_composed() -> None:
    """Every composer: the line outside the fences with gh; with gh=None the
    exact text it composed before (the keyword left out)."""
    steps: list[dict] = []
    read = p.gh_line(access("read"))
    act = p.gh_line(access("act", 7))
    none_yet = p.gh_line(access("act"))
    codex = p.gh_line(access("read"), runtime="codex")
    assert read == READ
    assert act == f"{READ} {p.GH_ACT_LINE.format(n=7, slug="octo/app")}"
    assert none_yet == f"{READ} {p.GH_NO_PR_LINE}"
    assert codex == f"{READ} {p.GH_CODEX_NOTE}"
    assert p.gh_line(None) is None
    assert p.gh_line(None, runtime="codex", fallback=True) == p.GH_CODEX_OFF_LINE
    steps.append({"step": "1 the lines", "read": read, "act": act,
                  "no_pr": none_yet, "codex": codex})  # fmt: skip

    # 2. the step templates, as tests/test_prompting.every_prompt composes
    # them: with the line, and byte-identical without it
    rows = {}
    for before, after in zip(every_prompt(True), every_prompt_with(read, act),
                             strict=True):  # fmt: skip
        line = act if after.template in BUILD_TEMPLATES else read
        assert has_line(after.text, line), after.template
        assert after.text.replace(f"\n- {line}", "", 1) == before.text, after.template
        rows[after.template] = "act" if line == act else "read"
    fu = dict(step_id="st_b", expected=[".switchboard/out/st_b/build.json"],
              problems=["x"])  # fmt: skip
    assert p.followup_prompt(**fu).text == p.followup_prompt(**fu, gh=None).text
    assert has_line(p.followup_prompt(**fu, gh=act).text, act)
    rows["followup-v1"] = "act"
    hp = dict(title="t", repo="app", task_id="t_2", seen_sha="a" * 40, brief="b",
              result_cap=4000)  # fmt: skip
    for kind in ("review", "research"):
        plain = p.helper_prompt(kind, **hp)
        assert plain.text == p.helper_prompt(kind, **hp, gh=None).text
        assert has_line(p.helper_prompt(kind, **hp, gh=read).text, read), kind
        rows[plain.template] = "read"
    for name, compose in (("stackpr-v1", per_pr), ("stackcombined-v1", combined)):
        assert compose().text == compose(gh=None).text
        assert has_line(compose(gh=read).text, read), name
        rows[name] = "read"
    original = p.build_prompt(
        title="t", branch="sb/t_1", step_id="st_rs", plan_md="# plan",
        criteria=["c"], brief_md="b", qa_skill=None, routine=True, gh=act,
    )  # fmt: skip
    restart = p.restart_prompt(
        title="t", step_id="st_rs", cause="silent", detail="quiet",
        last_tool=None, original=original, plan_md="# plan", criteria=["c"],
        diff=None, last_summary="", recent_tools=[], operator_note=None,
        routine=True,
    )  # fmt: skip
    assert has_line(restart.text, act)
    rows[restart.template] = "act"
    agent = SimpleNamespace(agent_id="t_child", capability="read", task_id="t_parent")
    core = SimpleNamespace(
        get_task=lambda tid: SimpleNamespace(body="look at PR 5"),
        events_for=lambda kind, tid: [],
    )
    assert prompt_for(core, agent) == prompt_for(core, agent, None)
    assert has_line(prompt_for(core, agent, read), read)
    rows["composed agent"] = "read"
    steps.append({"step": "2 every prompt carries the line, unchanged without",
                  "templates": rows})  # fmt: skip
    write_steps_artifact(ARTIFACT + "_composed", steps)


BUILD_TEMPLATES = ("build-v1", "fixup-v1", "correction-v1")


def every_prompt_with(read: str, act: str) -> list[p.Composed]:
    """tests/test_prompting.every_prompt(True), each with its gh line."""
    import tests.test_prompting as tp

    out = []
    for c in every_prompt(True):
        line = act if c.template in BUILD_TEMPLATES else read
        out.append(_recompose(c.template, line, tp))
    return out


def _recompose(template: str, gh: str, tp) -> p.Composed:
    common = dict(routine=True, operator_note=None)
    if template == "plan-v1":
        return p.plan_prompt(title="t", repo="app", task_id="t_1", step_id="st_p",
                             brief_md="b", gh=gh, **common)  # fmt: skip
    if template == "revision-v1":
        return p.revision_prompt(title="t", step_id="st_p2", feedback="shorter",
                                 previous_plan_md="# old", brief_md="b", gh=gh,
                                 **common)  # fmt: skip
    if template == "build-v1":
        return p.build_prompt(title="t", branch="sb/t_1", step_id="st_b",
                              plan_md="# plan", criteria=["c"], brief_md="b",
                              qa_skill="platform-qa", gh=gh, **common)  # fmt: skip
    if template == "fixup-v1":
        return p.fixup_prompt(step_id="st_b2", branch="sb/t_1", kind="dirty",
                              reason="uncommitted files", paths=["x.py"],
                              target_ref="main", target_sha="c" * 40, gh=gh,
                              **common)  # fmt: skip
    if template == "correction-v1":
        return p.correction_prompt(title="t", branch="sb/t_1", step_id="st_b3",
                                   packets=[tp.PACKET], source="review", cycle=1,
                                   cap=5, gh=gh, **common)  # fmt: skip
    if template == "review-v1":
        return p.review_prompt(binding=tp.BINDING, step_id="st_r", plan_md="# plan",
                               criteria=["c"], brief_md="b",
                               receipts=[tp.RECEIPT], checklist="- races", gh=gh,
                               **common)  # fmt: skip
    return p.rereview_prompt(
        binding=tp.BINDING, step_id="st_r", prior_packets=[tp.PACKET],
        dispositions=[{"packet_id": tp.PACKET["ref"], "status": "fixed",
                       "note": "locked"}],
        delta_range="c" * 40 + ".." + "a" * 40, delta_files=["a.py"],
        delta_kind="semantic", receipts=[tp.RECEIPT], checklist=None, gh=gh,
        **common,
    )  # fmt: skip
