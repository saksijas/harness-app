"""CC4 end to end (spec 2026-11-10-cc4-review-pipeline-design): a composed
task's review agent on the real daemon (ComposeWorld), the fake runtimes
and, for the GitHub scenario, the fake gh. Core triages the candidate's
diff, asks for a `checked` list, sends the reviewer back for a second pass
over its findings, post-filters them, and forces a third pass when nothing
was found while items stay unchecked.

Ways it can fail, written before the code:
1. triage misses a bucket, or the reviewer's first prompt lacks the items;
2. a defect named in `checked` is lost instead of becoming a draft finding;
3. the verdict is recorded (notebook line, 055 post) before the second pass;
4. a finding below confidence 0.5 survives, an unproven Critical stays
   Critical, or a dropped finding leaves no trace;
5. zero findings with unchecked items is accepted without a third pass, or
   the third pass loops;
6. a reviewer that ends its turn on a pending pass loses its verdict;
7. with the setting off anything changes (prompt, triage, the verdict);
8. on GitHub (055) the finding does not lead with its plain words;
9. (review fix) a held approve recorded at turn end skips 029, so one that
   admits a failure is recorded as a clean approve;
10. (review fix) the answer to a 029 bounce skips the post-filter."""

import pytest

from switchboard.compose import admission_check as ac
from switchboard.compose import review_pipeline as rp
from tests.e2e.compose_harness import ComposeWorld
from tests.e2e.m4_harness import write_world_artifact

ARTIFACT = "cc4_review_pipeline"
FILES = {
    "app/login.py": "def login(user, password):\n    return True\n",
    "app/migrations/0002_users.sql": "ALTER TABLE users ADD COLUMN pw TEXT;\n",
    "docs/login.md": "# Login\n",
}
ITEMS = [
    "migration", "tx", "identity", "rename", "durable-state", "docs", "tests",
    "skipped",
]  # fmt: skip


def world(tmp_path, monkeypatch, *, on: bool = True) -> ComposeWorld:
    w = ComposeWorld(tmp_path, monkeypatch)
    if on:
        w.edit_settings(review={"pipeline": True})
    w.start()
    return w


@pytest.fixture
def w(tmp_path, monkeypatch):
    world_ = world(tmp_path, monkeypatch)
    yield world_
    world_.stop()


def first_prompt(w: ComposeWorld, agent_id: str) -> str:
    ag = w.agent(agent_id)
    return next(p for s, p in w.fake(ag.runtime).started if s.run_id == ag.run_id)


def reviewed(w: ComposeWorld) -> tuple[str, str]:
    """A composed task whose builder committed FILES, and a review agent at
    the builder's head."""
    t = w.open_composed("Add login", "Add login, tested")
    b = w.spawn(t, "build", "claude")
    head = w.agents.commit(b, FILES)
    r = w.spawn(t, "review", "claude", checkout_ref=head)
    return t, r


def checked(*items: str, defect: dict | None = None) -> list[dict]:
    out = [
        {"item": i, "status": "checked", "method": "read the diff", "result": "ok"}
        for i in items
    ]
    if defect is not None:
        out.append({"status": "checked", "method": "ran the query", **defect})
    return out


def lines(w: ComposeWorld, t: str) -> list[tuple[str, str]]:
    rows = w.rows(
        "SELECT kind, text FROM notebook_entries WHERE task_id = ? ORDER BY seq", t
    )
    return [(r["kind"], r["text"]) for r in rows]


def verdict_lines(w: ComposeWorld, t: str, r: str) -> list[str]:
    return [x for k, x in lines(w, t) if k == "core" and x.startswith(f"{r} review")]


def test_triage_second_pass_and_filter(w):
    t, r = reviewed(w)

    # 1 triage in code: the buckets and their items, in the first prompt
    (tri,) = w.events(kind=rp.TRIAGE_EVENT)
    assert tri["buckets"] == ["schema", "docs", "code"], tri
    assert tri["items"] == ITEMS and tri["files"] == 3
    prompt = first_prompt(w, r)
    assert rp.PROMPT_HEAD in prompt
    for item in ITEMS:
        assert f"- {item}: " in prompt, item
    w.record("1 triage and the prompt", buckets=tri["buckets"], items=tri["items"])

    # 2 a finding and a defect named in `checked`: a second pass, nothing recorded
    finding = {"severity": "Critical", "path": "app/login.py", "line": 2,
               "text": "login() returns True for any password"}  # fmt: skip
    defect = {"item": "migration", "result": "the column has no down step",
              "defect": True}  # fmt: skip
    said = w.agents.tool(r, "verdict", {
        "kind": "changes", "text": "Two problems.", "findings": [finding],
        "checked": checked(*[i for i in ITEMS if i != "migration"], defect=defect),
    })  # fmt: skip
    assert said.startswith(rp.SECOND_PASS), said
    assert "1. Critical · app/login.py:2 — login() returns True" in said
    assert "2. Important — migration: the column has no down step" in said
    assert verdict_lines(w, t, r) == [f"{r} review: second pass (2 draft findings)"]
    w.record("2 two drafts: a second pass", told=said.splitlines()[-2:])

    # 3 the answer: one unproven Critical kept (capped), one weak one dropped
    said = w.agents.tool(r, "verdict", {
        "kind": "changes", "text": "One survives.",
        "findings": [
            {**finding, "plain": "Anyone can log in with any password.",
             "confidence": 0.9, "proven": False},
            {"severity": "Important", "text": "the column has no down step",
             "confidence": 0.3},
        ],
    })  # fmt: skip
    assert "reported to the orchestrator" in said, said
    got = lines(w, t)
    assert (
        "core",
        f"{r} review pipeline: 2 passes, 1 kept, 1 dropped (confidence below 0.5),"
        " 1 capped at Important",
    ) in got, got
    assert ("core", f"{r} review: changes") in got
    summary = [x for k, x in got if k == "summary"][-1]
    assert summary.startswith(
        "One survives.\n\nFindings:\n- Important · app/login.py:2"
        " — Anyone can log in with any password. — details:"
    ), summary
    (res,) = w.events(kind=rp.RESULT)
    assert (res["passes"], res["capped"], res["unreached"]) == (2, 1, [])
    assert [d["confidence"] for d in res["dropped"]] == [0.3]
    w.record("3 filtered", result={k: res[k] for k in ("passes", "kept", "capped")},
             summary=summary)  # fmt: skip
    write_world_artifact(w, ARTIFACT, "second_pass")


def test_forced_third_pass_then_accepted(w):
    t, r = reviewed(w)
    said = w.agents.tool(r, "verdict", {
        "kind": "approve", "text": "Looks fine.", "checked": checked("tests", "docs"),
    })  # fmt: skip
    assert said.startswith(rp.THIRD_PASS.split(":")[0]), said
    missing = "migration, tx, identity, rename, durable-state, skipped"
    assert missing in said
    assert verdict_lines(w, t, r) == [f"{r} review: third pass (6 items unchecked)"]
    w.record("1 nothing found, items unchecked: a third pass", told=said)

    # the answer is accepted as it is, even with one item still not reached
    rest = checked("migration", "tx", "identity", "rename", "durable-state")
    rest.append({"item": "skipped", "status": "not_reached", "reason": "none named"})
    said = w.agents.tool(r, "verdict", {"kind": "approve", "text": "Checked.",
                                        "checked": rest})  # fmt: skip
    assert "reported to the orchestrator" in said, said
    assert verdict_lines(w, t, r)[-2:] == [
        f"{r} review pipeline: 2 passes, 0 kept, 0 dropped (confidence below 0.5),"
        " 0 capped at Important, not reached: skipped",
        f"{r} review: approve",
    ]
    assert len(w.events(kind=rp.PASS)) == 1
    w.record("2 the third pass's answer is accepted", lines=verdict_lines(w, t, r))
    write_world_artifact(w, ARTIFACT, "third_pass")


def test_unanswered_pass_is_recorded_on_idle(w):
    t, r = reviewed(w)
    finding = {"severity": "Important", "path": "app/login.py", "line": 1,
               "text": "no password check"}  # fmt: skip
    said = w.agents.tool(r, "verdict", {"kind": "changes", "text": "One problem.",
                                        "findings": [finding],
                                        "checked": checked(*ITEMS)})  # fmt: skip
    assert said.startswith(rp.SECOND_PASS)
    w.agents.idle(r, "I am done.")
    vl = verdict_lines(w, t, r)
    assert vl[-1] == f"{r} review: changes", vl
    assert vl[-2].startswith(f"{r} review pipeline: 1 pass, 1 kept"), vl
    (res,) = w.events(kind=rp.RESULT)
    assert res["unanswered"] is True
    w.record("1 a pending pass is recorded on idle", lines=vl)
    write_world_artifact(w, ARTIFACT, "unanswered")


def test_off_changes_nothing(tmp_path, monkeypatch):
    w = world(tmp_path, monkeypatch, on=False)
    try:
        t, r = reviewed(w)
        assert w.events(kind=rp.TRIAGE_EVENT) == []
        assert rp.PROMPT_HEAD not in first_prompt(w, r)
        finding = {"severity": "Critical", "text": "x", "confidence": 0.1}
        said = w.agents.tool(r, "verdict", {"kind": "changes", "text": "One.",
                                            "findings": [finding]})  # fmt: skip
        assert "reported to the orchestrator" in said, said
        assert verdict_lines(w, t, r) == [f"{r} review: changes"]
        assert w.events(kind=rp.PASS) == [] and w.events(kind=rp.RESULT) == []
    finally:
        w.stop()


def test_github_finding_leads_with_plain_words(tmp_path, monkeypatch):
    from tests.e2e.test_review_conversation_world import opened

    w = ComposeWorld(tmp_path, monkeypatch)
    w.edit_settings(review={"github_conversation": True, "pipeline": True})
    w.start()
    w.set_gh(review_writes=True)
    try:
        p = opened(w)
        finding = {"severity": "Important", "path": "app/login.py", "line": 2,
                   "text": "login() never checks the password"}  # fmt: skip
        items = ["rename", "durable-state", "tests", "skipped"]
        said = p.verdict("changes", text="One.", findings=[finding],
                         checked=checked(*items))  # fmt: skip
        assert said.startswith(rp.SECOND_PASS), said
        assert p.reviews() == []  # nothing posted before the second pass
        plain = "Anyone can log in with any password."
        said = p.verdict(
            "changes",
            text="Still one.",
            findings=[{**finding, "plain": plain, "confidence": 0.8, "proven": True}],
        )
        assert "Core posted it on PR" in said, said
        (rev,) = p.reviews()
        assert (
            f"finding #1 · Important · app/login.py:2 — {plain} — details:"
            in rev["body"]
        ), rev["body"]
        w.record(
            "1 posted plain first",
            body_line=[
                x for x in rev["body"].splitlines() if x.startswith("finding #1")
            ],
        )
        write_world_artifact(w, ARTIFACT, "github")
    finally:
        w.stop()


# CC4 review fix
ADMITS = "Approve. The pool test failure is pre-existing."


def test_a_held_approve_that_admits_is_flagged_on_idle(w):
    t, r = reviewed(w)
    said = w.agents.tool(
        r, "verdict", {"kind": "approve", "text": ADMITS, "checked": checked("tests")}
    )
    assert said.startswith("Third pass (Core)"), said
    w.agents.idle(r, "I am done.")
    line = "The pool test failure is pre-existing."
    vl = verdict_lines(w, t, r)
    assert vl[-1] == f'{r} review: approve, admits: "{line}"', vl
    assert [e["outcome"] for e in w.events(kind=ac.OUTCOME)] == ["flagged"]
    card = w.api("GET", f"/api/tasks/{t}/situation").json()["done_so_far"]
    assert f'Agent {r} (review) approved, but admits: "{line}"' in card, card
    w.record("1 a held approve that admits is flagged on idle", lines=vl[-2:])
    write_world_artifact(w, ARTIFACT, "held_admits")


def test_the_answer_to_a_029_bounce_is_post_filtered(w):
    t, r = reviewed(w)
    said = w.agents.tool(
        r, "verdict", {"kind": "approve", "text": ADMITS, "checked": checked(*ITEMS)}
    )
    assert said.startswith("Core did not accept this approval"), said
    weak = {"severity": "Important", "text": "maybe flaky", "confidence": 0.2}
    sure = {"severity": "Critical", "path": "app/login.py", "line": 2,
            "text": "no password check", "confidence": 0.9}  # fmt: skip
    said = w.agents.tool(
        r, "verdict", {"kind": "changes", "text": "Listed.", "findings": [weak, sure]}
    )
    assert "reported to the orchestrator" in said, said
    vl = verdict_lines(w, t, r)
    assert vl[-2:] == [
        f"{r} review pipeline: 1 pass, 1 kept, 1 dropped (confidence below 0.5),"
        " 1 capped at Important",
        f"{r} review: changes",
    ], vl
    assert [e["outcome"] for e in w.events(kind=ac.OUTCOME)] == ["finding"]
    w.record("1 the bounce's answer is post-filtered", lines=vl[-2:])
    write_world_artifact(w, ARTIFACT, "bounce_answer")


# end CC4 review fix
