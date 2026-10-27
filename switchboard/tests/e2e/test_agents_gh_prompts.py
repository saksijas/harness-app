"""The gh rule line in agents' prompts (D7, workflow/prompting.gh_line).

Live, on GhWorld: the builder's prompts (no PR yet, then PR #7 its own), a
manual planner's, a helper's and a composed read agent's first prompts, a
Codex reviewer's (with the escalation note), and `lib`'s (byte-identical to
before). Composed, with the line: the follow-up, restart, stack review and
helper prompts and the composed agent's prompt.

031 Task 14: the builder is its manual run (a delivery's build step before),
and Deliver's step templates (plan, revision, build, fixup, correction,
review, rereview) went to docs/reference with Deliver.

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
from tests.e2e.m4_harness import codex_received, codex_script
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
        # 1. the builder has no PR yet
        _, brun = w.manual_builder("Queue 409 (gh prompts)")
        builder = w.claude_client(brun).queries[0]
        assert has_line(builder, READ) and has_line(builder, p.GH_NO_PR_LINE)
        w.record("1 the builder has no PR yet",
                 builder=[has_line(builder, READ),
                          has_line(builder, p.GH_NO_PR_LINE)])  # fmt: skip
        w.call(w.manager.stop, brun)

        # 2. a builder whose own PR is #7
        _, b2run = w.manual_builder("Queue 410 (gh prompts)", pr=7)
        b2 = w.claude_client(b2run).queries[0]
        own = p.GH_ACT_LINE.format(n=7, slug="octo/app")
        assert "gh pr comment 7 -R octo/app" in own  # correction p2: pinned
        assert has_line(b2, own) and p.GH_NO_PR_LINE not in b2
        w.record("2 a builder with its own PR: the line names #7",
                 builder=has_line(b2, own))  # fmt: skip
        w.call(w.manager.stop, b2run)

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

    # 2. every composer that stays (031 Task 14: Deliver's step templates
    # went to docs/reference): with the line, and byte-identical without it
    rows = {}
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
    original = per_pr(gh=read, step_id="st_rs")  # a stalled stack review step's
    restart = p.restart_prompt(
        title="t", step_id="st_rs", cause="silent", detail="quiet",
        last_tool=None, original=original, plan_md="# plan", criteria=["c"],
        diff=None, last_summary="", recent_tools=[], operator_note=None,
        routine=False,  # a stack review step has no routine line
    )  # fmt: skip
    assert has_line(restart.text, read)
    rows[restart.template] = "read"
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
