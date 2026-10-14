"""P2b Task 5: closing words (plan Task 5; AC on G16, G18b, Review Focus 2).

Failure modes: `fixes #7` in a commit message of ANY delivery reaches GitHub
(the issue closes on merge); a `github_issue` delivery's PR body lacks
Switchboard's own `Closes #12`, has it twice, or has it after the details;
agent text `Closes #12` in the plan summary survives as a closing reference;
a not-approved draft says `Closes` (the issue would close with unreviewed
work); `close_via_pr: false` still says `Closes`; the identity line does not
name the issue; the plan gate does not say which issue the plan is for.

Six worlds, one artifact (`p2b_closing`, `worlds.A..F`); E: a range over the
commit cap is refused; F: a Linear delivery gets `linear_refs` first."""

import re

from switchboard.workflow import gitops, intake
from tests.e2e import m4_harness
from tests.e2e.m4_harness import Agents, pr_body_lines, write_world_artifact
from tests.e2e.m4l_harness import LinearWorld, answer_gate, build, plan_to_gate
from tests.e2e.p2b_harness import SLUG, IssuesWorld

LABEL = f"{SLUG}#12"
CLOSING = re.compile(r"(?im)^(closes|refs) #12$")


def _admit_issue(w: IssuesWorld, a: Agents) -> str:
    brief = intake.Brief(
        source="github_issue",
        external_ref="I_octo_app_12",
        title="Refuse queueing a locked task",
        request="POST /queue on a locked task should answer 409.",
        transcript=(),
        repo="app",
        captured_at=w.clock().isoformat(),
        external_label=LABEL,
    )

    async def go() -> intake.Admitted:
        return await intake.admit_delivery(
            w.engine,
            brief,
            personas=intake.DeliveryPersonas(),
            admitted_by="operator",
            via="api",
            start=True,
        )

    return w._admitted(w.call(go))


def _reword(
    w,
    a: Agents,
    seen: set[str],
    kind: str,
    needle: str,
    to: str = "queue: 409 for a locked task",
) -> dict:
    """The fix-up build the freeze refusal asks for: it must be `kind` and
    name `needle`; the commit is reworded without the closing word."""
    fstep, frun = m4_harness.open_run(w, "build", seen)
    assert fstep["purpose"] == "fixup"
    fixup = fstep["input"]["fixup"]
    assert fixup["kind"] == kind and needle in fixup["reason"], fixup
    ws = a.workspace(frun)
    m4_harness.git(
        "commit", "-q", "--amend", "-m", to,
        cwd=ws, clock=w.clock,
    )  # fmt: skip
    a.write(
        frun,
        "build.json",
        {
            "schema": "switchboard.build/1",
            "step_id": fstep["id"],
            "summary_plain": "Reworded the commit message.",
            "claimed_head_sha": m4_harness.git("rev-parse", "HEAD", cwd=ws),
            "tests_run": [],
            "addressed": [],
            "blockers": [],
        },
    )
    a.finish(frun)
    assert w.workflow()["cycles_used"] == 0
    return fixup


def test_closing_words_refused_for_every_delivery(tmp_path, monkeypatch):
    w = IssuesWorld(tmp_path, monkeypatch)
    w.start()
    try:
        a = Agents(w)
        seen: set[str] = set()
        w.admit("Queue answers 409", "Make POST /queue answer 409.")
        _, prun = m4_harness.open_run(w, "plan", seen)
        a.plan(prun)
        a.finish(prun)
        gate = w.wait(w.question, "the plan gate")
        assert w.answer(gate["id"], {"action": "approve"}).status_code == 200
        _, brun = m4_harness.open_run(w, "build", seen)
        a.build(
            brun,
            files=m4_harness.QUEUE_FILES,
            message="queue: 409 for a locked task\n\nfix bug, fixes #7",
        )
        a.finish(brun)
        fixup = _reword(w, a, seen, "github_refs", "octo/app#7")
        w.record(
            "a conversation delivery's `fixes #7` -> github_refs fix-up -> reworded",
            fixup=fixup,
            cycles=w.workflow()["cycles_used"],
        )
        _, rrun = m4_harness.open_run(w, "review", seen)
        a.review(rrun, verdict="approved")
        a.finish(rrun)
        w.wait(lambda: w.workflow()["status"] == "delivered", "delivered", 60)
        w.settle()
        assert not CLOSING.search(w.prs()[0]["body"])  # a chat delivery: no line
        w.record("delivered; no Closes/Refs line on a chat delivery")
        write_world_artifact(w, "p2b_closing", "A")
    finally:
        w.stop()


def _plan_and_build(
    w: IssuesWorld,
    a: Agents,
    seen: set[str],
    message: str = "queue: 409 for a locked task",
) -> None:
    _admit_issue(w, a)
    _, prun = m4_harness.open_run(w, "plan", seen)
    a.plan(prun, summary="Make POST /queue answer 409. Closes #12 when done.")
    a.finish(prun)
    gate = w.wait(w.question, "the plan gate")
    head = w.first_line(gate)
    assert f"Plan for GitHub issue {LABEL}" in head, head
    w.record("the plan gate", head=head)
    assert w.answer(gate["id"], {"action": "approve"}).status_code == 200
    _, brun = m4_harness.open_run(w, "build", seen)
    a.build(brun, files=m4_harness.QUEUE_FILES, message=message)
    a.finish(brun)


def _deliver_approved(w: IssuesWorld) -> str:
    a, seen = Agents(w), set[str]()
    _plan_and_build(w, a, seen)
    _, rrun = m4_harness.open_run(w, "review", seen)
    a.review(rrun, verdict="approved")
    a.finish(rrun)
    w.wait(lambda: w.workflow()["status"] == "delivered", "delivered", 60)
    w.settle()
    return w.prs()[0]["body"]


def _check_body(w: IssuesWorld, body: str, word: str) -> None:
    other = "Refs" if word == "Closes" else "Closes"
    assert body.startswith(f"{word} #12\n\n")
    assert len(re.findall(r"(?m)^(?:Closes|Refs) #12$", body)) == 1
    assert body.count(f"{word} #12") == 1 and f"{other} #12" not in body
    assert body.index(f"{word} #12") < body.index("<details>")
    # the identity line goes through the body's single-line escaping: the
    # underscore and "#" are backslash-escaped and the reference is broken
    owner_repo, number = LABEL.split("#")
    assert f"- brief source github\\_issue {owner_repo}\\#\u200d{number}" in body
    # the plan summary's own "Closes #12" is broken (a zero-width joiner)
    assert "Closes #\u200d12 when done" in body
    w.record(f"the PR body ({word})", body=pr_body_lines(body))


def test_pr_body_closes_once(tmp_path, monkeypatch):
    w = IssuesWorld(tmp_path, monkeypatch)
    w.start()
    try:
        body = _deliver_approved(w)
        _check_body(w, body, "Closes")
        write_world_artifact(w, "p2b_closing", "B")
    finally:
        w.stop()


def test_not_approved_draft_says_refs(tmp_path, monkeypatch):
    """The cap (one correction cycle) -> publish_draft: the draft is not
    approved work, so it must not close the issue."""
    w = IssuesWorld(tmp_path, monkeypatch, delivery={"max_correction_cycles": 1})
    w.start()
    try:
        a, seen = Agents(w), set[str]()
        # R9: the delivery's own issue is refused in a commit message too
        _plan_and_build(w, a, seen, message="queue: 409 for a locked task\n\nfixes #12")
        fixup = _reword(w, a, seen, "github_refs", "octo/app#12")
        assert (
            f"Switchboard's PR line closes {LABEL} when appropriate"
            in (fixup["reason"])
        )
        w.record("own issue closed by a commit -> github_refs -> reworded", fixup=fixup)
        refs: list[str] = []
        for n in (1, 2):
            _, rrun = m4_harness.open_run(w, "review", seen)
            a.review(
                rrun,
                verdict="corrections_required",
                packets=[
                    m4_harness.packet(
                        "p1", "core/queue.py", (1, 1), f"Round {n}: incomplete."
                    )
                ],
                resolved=[
                    {"packet_id": r, "status": "resolved", "note": ""} for r in refs
                ],
            )
            a.finish(rrun)
            if n == 1:
                cstep, crun = m4_harness.open_run(w, "build", seen)
                refs = [p["ref"] for p in cstep["input"]["correction_set"]["packets"]]
                a.build(
                    crun,
                    files={
                        "core/queue.py": m4_harness.QUEUE_FILES["core/queue.py"]
                        + "X = 1\n"
                    },
                    message="queue: correction 1",
                    addressed=[
                        {"packet_id": r, "status": "fixed", "note": "done"}
                        for r in refs
                    ],
                )
                a.finish(crun)
        cap = w.wait(w.question, "the cap question")
        assert cap["body"]["error_kind"] == "cycle_cap"
        assert w.answer(cap["id"], {"action": "publish_draft"}).status_code == 200
        w.wait(lambda: w.prs(), "the draft PR", 60)
        w.settle()
        prs = w.prs()
        assert len(prs) == 1 and prs[0]["isDraft"] is True
        body = prs[0]["body"]
        assert body.startswith("Refs #12\n\n")
        assert "Closes #12" not in body.replace("Closes #\u200d12", "")
        assert "> **Not approved" in body
        w.record("the draft PR body (Refs)", body=pr_body_lines(body))
        write_world_artifact(w, "p2b_closing", "C")
    finally:
        w.stop()


def test_close_via_pr_false_says_refs(tmp_path, monkeypatch):
    w = IssuesWorld(tmp_path, monkeypatch, github_issues={"close_via_pr": False})
    w.start()
    try:
        _check_body(w, _deliver_approved(w), "Refs")
        write_world_artifact(w, "p2b_closing", "D")
    finally:
        w.stop()


def test_too_many_commits_to_check_is_refused(tmp_path, monkeypatch):
    """R10: a range longer than the cap is refused, not half-read."""
    monkeypatch.setattr(gitops, "MAX_MESSAGES", 0)
    w = IssuesWorld(tmp_path, monkeypatch)
    w.start()
    try:
        a, seen = Agents(w), set[str]()
        w.admit("Queue answers 409", "Make POST /queue answer 409.")
        _, prun = m4_harness.open_run(w, "plan", seen)
        a.plan(prun)
        a.finish(prun)
        gate = w.wait(w.question, "the plan gate")
        assert w.answer(gate["id"], {"action": "approve"}).status_code == 200
        _, brun = m4_harness.open_run(w, "build", seen)
        a.build(brun, files=m4_harness.QUEUE_FILES, message="queue: 409")
        a.finish(brun)
        fstep, _ = m4_harness.open_run(w, "build", seen)
        fixup = fstep["input"]["fixup"]
        assert fixup["kind"] == "github_refs"
        assert fixup["reason"] == (
            "too many commits to check for closing words: 1 > 0; squash the branch"
        )
        w.record("a range over the cap -> github_refs", fixup=fixup)
        write_world_artifact(w, "p2b_closing", "E")
    finally:
        w.stop()


def test_linear_refs_come_before_github_refs(tmp_path, monkeypatch):
    w = LinearWorld(tmp_path, monkeypatch)
    w.start()
    try:
        w.issue("Refuse queueing a locked task")
        w.poll()
        seen: set[str] = set()
        gate = plan_to_gate(w, seen)
        answer_gate(w, gate)
        bad = "queue: 409\n\nFixes ENG-99\nfixes #7"
        build(w, seen, message=bad)
        first = _reword(
            w, w.agents, seen, "linear_refs", "ENG-99", to="queue: 409\n\nfixes #7"
        )
        second = _reword(w, w.agents, seen, "github_refs", "octo/app#7")
        w.record("linear_refs first, then github_refs", first=first, second=second)
        write_world_artifact(w, "p2b_closing", "F")
    finally:
        w.stop()
