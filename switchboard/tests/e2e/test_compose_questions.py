"""031 Task 3: a composed task's two operator questions, the plan approval
(`request_plan_approval`) and `ask_operator`, through the engine's workflow
questions and the attention gate, answered on Telegram or the web and
written to the notebook.

Failure modes, written down before the code:
1. an answer is refused for lacking `action`, or one without `action` (or
   with an action the body does not offer) is accepted;
2. a compose question is classified as `deliver.plan_approval` (or as
   anything but `compose.plan_ready` / `compose.ask`), or is not an
   interrupt, or makes more than one interrupt for its task;
3. a second open question of the task is raised instead of refused with
   "one open question per task";
4. a plan ref of another task's agent is accepted;
5. a plan ref of a non-build agent, an absolute path, a path with `..`, a
   path outside `docs_pr.docs_dir` or a path not committed at the agent
   worktree's HEAD is accepted, or a refusal changes `composed_tasks`;
6. an approve of a stale plan question sets the approval;
7. a refused second question wipes the first plan (`plan_ref`,
   `plan_commit`), because the plan was recorded outside its transaction;
8. the composed workflow is still `draft` after admission, so no question
   can be raised at all;
9. an answer does not reach the notebook (the ask's Core line and closed
   open point, the plan Comment's open point), Stop does not cancel, or no
   `compose.answered` event is recorded;
10. the plan's mockups are not snapshotted, not returned for the question,
   or not sent to Telegram before it;
11. the tools are served while compose is off.

Correction cycle 1 (vd_1090b5964470), also before the code:
12. a refused plan request (a question pending, or a competing request or
    close landing while the plan is read) leaves a mockup file, a plan copy
    or a row behind;
13. an answer to an old plan question after a replacement request, or a
    replayed answer, changes the approval or writes its effect twice;
14. a question committed before its notification was sent (a crash) is lost
    after a restart, or is not answerable once, exactly;
15. Stop cancels the workflow but a crash before the task closes leaves the
    task open after a restart.

Helper review 2, also before the code:
16. a plan in a folder that exists only at the agent's commit (not at its
    `checkout_ref`) is refused, or a plan outside the folder that exists at
    that commit is accepted;
17. the bytes read for the plan are not the blob the approval names (a wrong
    oid or altered content) and are still recorded and kept.

Correction cycle 2 (vd_8f8cf6b8d60c), also before the code:
18. a crash after the plan question commits, before its mockups are kept,
    loses them for good, or a restart takes them from the (changed)
    worktree instead of the snapshot;
19. a failed mockup write has no recovery, or its recovery raises a second
    question or interrupt;
20. a plan copy that fails partway leaves a file in the task's plans.

`test_compose_questions` runs the scenarios in one world and writes
`compose_questions.e2e.json`; the other tests run one scenario each, so a
failure names its scenario.
"""

import contextlib
import io
from pathlib import Path

import pytest

from switchboard import attention_store
from switchboard.attention import INTERRUPT_KINDS
from switchboard.compose import admit
from switchboard.core import mockups, plan_keep
from switchboard.core.models import Question
from switchboard.workflow import docs_pr, gitops
from tests.e2e.compose_harness import (
    ComposeWorld,
    acts_on_answers,  # 031 Task 8 fix
    at_work,  # 031 Task 8 fix
)
from tests.e2e.m4_harness import git
from tests.e2e.test_mockups import SVG_A, FakeRenderer

PLAN_PATH = "docs/plans/login.md"
SPEC_PATH = "docs/superpowers/specs/login.md"
PLAN = (
    "# Add login with GitHub OAuth\n\n"
    "- Three modules change: auth, session and the login page.\n\n"
    "## Steps\n1. Add the OAuth client.\n2. Store the session.\n"
)
SUMMARY = (
    "Add login with GitHub OAuth"
    " Three modules change: auth, session and the login page."
)
ONE_OPEN = "one open question per task: wait for the answer"


@pytest.fixture
def w(tmp_path, monkeypatch):
    world = ComposeWorld(tmp_path, monkeypatch)
    world.mockup_renderer = FakeRenderer()  # never a real browser
    # 031 Task 8 fix: room for every scenario's agent at work (answers reach
    # the agents, acts_on_answers)
    world.config_capacity(
        max_concurrent_runs=16,
        accounts={"claude": [("claude-a", 8), ("claude-b", 8)]},
    )
    # end 031 Task 8 fix
    world.start()
    yield world
    world.stop()


@pytest.fixture
def w_off(tmp_path, monkeypatch):
    world = ComposeWorld(tmp_path, monkeypatch, enabled=False)
    world.start()
    yield world
    world.stop()


# --- readers -------------------------------------------------------------------------


def composed(w: ComposeWorld, t: str) -> dict:
    return w.rows("SELECT * FROM composed_tasks WHERE task_id = ?", t)[0]


def workflow_status(w: ComposeWorld, t: str) -> str:
    return w.rows("SELECT status FROM workflows WHERE task_id = ?", t)[0]["status"]


def kinds(w: ComposeWorld, t: str, *, open_only: bool = False) -> list[str]:
    return [i["event_kind"] for i in w.interrupts(t, open_only=open_only)]


def entries(w: ComposeWorld, t: str) -> list[dict]:
    return w.rows(
        "SELECT seq, kind, author, text, closed FROM notebook_entries"
        " WHERE task_id = ? ORDER BY seq",
        t,
    )


def message_for(w: ComposeWorld, qid: str) -> dict:
    m = w.wait(lambda: w._message_of(qid), "the question's Telegram message")
    return {
        "first_line": m["text"].splitlines()[0],
        "keyboard": [
            [b["text"] + (" (link)" if "url" in b else "") for b in row]
            for row in m["buttons"]
        ],
    }


def answered(w: ComposeWorld) -> list[dict]:
    return [
        {k: e[k] for k in ("subject_id", "question_id", "compose", "action")}
        for e in w.events(kind="compose.answered")
    ]


def plan_ask(w: ComposeWorld, t: str, agent: str, path: str = PLAN_PATH) -> dict:
    return w.brain_call(
        "request_plan_approval", {"task": t, "plan_ref": f"{agent}:{path}"}
    )


def ask(w: ComposeWorld, t: str) -> dict:
    return w.brain_user_wake(
        f"ask about {t}",
        calls=[
            (
                "ask_operator",
                {
                    "task": t,
                    "question": "OAuth or magic link?",
                    "options": ["OAuth", "Magic link"],
                },
            )
        ],
    )


# --- scenarios ------------------------------------------------------------------------


def admitted_active(w: ComposeWorld) -> str:
    t = w.open_composed("Add login", "goal")
    assert workflow_status(w, t) == "active"  # G1: draft would refuse questions
    admitted = w.events(kind="workflow.admitted")
    assert [e["by"] for e in admitted] == ["operator"]
    steps = w.rows(
        "SELECT s.id FROM workflow_steps s JOIN workflows f ON f.id = s.workflow_id"
        " WHERE f.task_id = ?",
        t,
    )
    assert steps == []
    w.settle()  # a kick decides Wait: nothing moves
    assert workflow_status(w, t) == "active"
    w.record(
        "0 admission leaves the composed workflow active, with no step",
        workflow=workflow_status(w, t),
        admitted=[{k: e[k] for k in ("by", "via")} for e in admitted],
    )
    return t


# compose questions fix
def inbox_title(w: ComposeWorld, qid: str) -> str:
    """The Home row's title of question `qid` (it never says just "An agent")."""
    r = w.api("GET", "/api/inbox/items")
    assert r.status_code == 200, r.text
    return next(i["title"] for i in r.json()["items"] if i["question_id"] == qid)


# end compose questions fix


def ask_one_interrupt(w: ComposeWorld, t: str) -> str:
    got = ask(w, t)
    assert not got["is_error"], got
    assert got["result"].startswith("asked: q_"), got
    qid = got["result"].removeprefix("asked: ")
    q = w.pending_question(t)
    assert q.id == qid and q.kind == "approval"
    assert q.body["compose"] == "ask" and q.body["actions"] == ["answer"]
    assert q.body["options"] == ["OAuth", "Magic link"]
    msg = message_for(w, qid)
    assert msg["first_line"].startswith("Question: Add login — OAuth or magic link?")
    assert msg["keyboard"] == [["OAuth"], ["Magic link"], ["Open (link)"]]
    assert kinds(w, t) == ["compose.ask"]
    # compose questions fix
    assert inbox_title(w, qid) == "The orchestrator has a question"
    point = [e for e in entries(w, t) if e["kind"] == "open_point"]
    assert [(e["text"], e["closed"]) for e in point] == [("OAuth or magic link?", 0)]
    assert workflow_status(w, t) == "waiting_operator"
    second = w.brain_call(
        "ask_operator", {"task": t, "question": "again?", "options": ["a"]}
    )
    assert second["is_error"] and ONE_OPEN in second["result"], second
    agent = w.seed_agent(t)
    at_work(w, agent)  # 031 Task 8 fix: the answer's turn ends with Core's wait
    w.agents.commit_plan(agent, PLAN_PATH, PLAN)
    third = plan_ask(w, t, agent)
    assert third["is_error"] and ONE_OPEN in third["result"], third
    assert kinds(w, t) == ["compose.ask"]
    w.record(
        "1 ask_operator: one interrupt; a second question is refused",
        result=got["result"],
        body=q.body,
        telegram=msg,
        interrupts=kinds(w, t),
        refused=[second["result"], third["result"]],
    )
    return qid


def answer_closes(w: ComposeWorld, t: str, qid: str) -> None:
    ack = w.tap_label(t, "OAuth")
    assert ack == "✓ OAuth", ack
    q = w.call(w.core.get_question, qid)
    assert q.status == "answered" and q.answer == {
        "action": "answer",
        "choice": "OAuth",
    }
    nb = w.notebook(t)
    assert "Core: Operator answered: OAuth" in nb
    assert "OAuth or magic link?" not in nb.split("### Open points\n", 1)[1]
    assert kinds(w, t, open_only=True) == []
    assert answered(w)[-1] == {
        "subject_id": t, "question_id": qid, "compose": "ask", "action": "answer"
    }  # fmt: skip
    assert workflow_status(w, t) == "active"
    w.record(
        "2 the tap answers: a Core line, the open point closed, the item closed",
        ack=ack,
        answer=q.answer,
        entries=entries(w, t),
        open_interrupts=kinds(w, t, open_only=True),
        answered=answered(w),
    )


def text_answer(w: ComposeWorld, t: str) -> None:
    got = w.brain_call(
        "ask_operator",
        {"task": t, "question": "Which provider?", "options": ["GitHub"]},
    )
    assert not got["is_error"], got
    w.reply_to_question(t, "Google, please")
    nb = w.notebook(t)
    assert "Core: Operator answered: Google, please" in nb
    assert kinds(w, t, open_only=True) == []
    w.record("3 a text reply answers an ask", answered=answered(w)[-1])


def plan_records_and_stop(w: ComposeWorld) -> None:
    t, agent = w.composed_with_build_agent(w.agents)
    sha = w.agents.commit_plan(agent, PLAN_PATH, PLAN)
    got = plan_ask(w, t, agent)
    assert not got["is_error"], got
    assert got["result"].startswith("approval asked: q_"), got
    qid = got["result"].removeprefix("approval asked: ")
    c = composed(w, t)
    blob = git("rev-parse", f"{sha}:{PLAN_PATH}", cwd=w.worktree(agent))
    assert (c["plan_ref"], c["plan_commit"], c["plan_blob"]) == (
        f"{agent}:{PLAN_PATH}", sha, blob,
    )  # fmt: skip
    assert c["plan_question_id"] == qid and c["plan_approved_at"] is None
    q = w.pending_question(t)
    assert q.body["compose"] == "plan"
    assert q.body["actions"] == ["approve", "comment", "stop"]
    assert q.body["summary_plain"] == SUMMARY
    assert (q.body["plan_commit"], q.body["plan_blob"]) == (sha, blob)
    msg = message_for(w, qid)
    assert msg["first_line"] == f"Plan ready: Add login (app) — {SUMMARY}"
    assert msg["keyboard"] == [
        ["Approve", "Comment"],
        ["Stop"],
        ["Read the plan (link)"],
    ]  # plan view
    assert kinds(w, t) == ["compose.plan_ready"]
    # compose questions fix
    assert inbox_title(w, qid) == "A plan is ready for your approval"
    state_dir = w.config.settings.db_path.parent
    kept = plan_keep.list_plans(state_dir, t)
    assert len(kept) == 1
    assert plan_keep.read_saved(state_dir, t, kept[0].name) == PLAN
    ack = w.tap_label(t, "Stop")
    assert ack == "✓ Stop", ack
    w.wait(lambda: w.task(t)["status"] == "cancelled", "the task cancelled")
    assert workflow_status(w, t) == "cancelled"
    assert answered(w)[-1]["action"] == "stop"
    w.record(
        "4 request_plan_approval records the plan; Stop cancels",
        result=got["result"],
        composed={k: c[k] for k in ("plan_ref", "plan_commit", "plan_blob",
                                    "plan_question_id", "plan_approved_at")},
        body=q.body,
        telegram=msg,
        interrupts=kinds(w, t),
        kept=[kept[0].size],
        ack=ack,
        task=w.task(t)["status"],
        workflow=workflow_status(w, t),
    )  # fmt: skip


def plan_approve(w: ComposeWorld) -> None:
    t, agent = w.composed_with_build_agent(w.agents)
    acts_on_answers(w, t, agent)  # 031 Task 8 fix: answers go to the agent
    w.agents.commit_plan(agent, PLAN_PATH, PLAN)
    first = plan_ask(w, t, agent)
    assert not first["is_error"], first
    ack = w.tap_label(t, "Approve")
    assert ack == "✓ Approve", ack
    c = composed(w, t)
    assert c["plan_approved_at"] is not None and c["plan_approved_by"] == "operator"
    assert workflow_status(w, t) == "active" and w.task(t)["status"] == "active"
    assert "approved by operator" in w.notebook(t)
    approved = {k: c[k] for k in ("plan_approved_at", "plan_approved_by")}
    # A changed plan is a new request, which clears the approval (B-R4).
    sha2 = w.agents.commit_plan(agent, PLAN_PATH, PLAN + "3. Log out.\n")
    second = plan_ask(w, t, agent)
    assert not second["is_error"], second
    c2 = composed(w, t)
    assert c2["plan_approved_at"] is None and c2["plan_approved_by"] is None
    assert c2["plan_commit"] == sha2 and c2["plan_question_id"] != c["plan_question_id"]
    state_dir = w.config.settings.db_path.parent
    assert len(plan_keep.list_plans(state_dir, t)) == 2
    w.record(
        "5 Approve sets the approval; a new request clears it",
        ack=ack,
        approved=approved,
        after_new_request={k: c2[k] for k in ("plan_approved_at", "plan_approved_by",
                                              "plan_commit", "plan_question_id")},
    )  # fmt: skip


def plan_comment(w: ComposeWorld) -> None:
    t, agent = w.composed_with_build_agent(w.agents)
    acts_on_answers(w, t, agent)  # 031 Task 8 fix: answers go to the agent
    w.agents.commit_plan(agent, PLAN_PATH, PLAN)
    assert not plan_ask(w, t, agent)["is_error"]
    ack = w.tap_label(t, "Comment")
    assert ack == "Reply to this message with your comment.", ack
    assert w.pending_question(t).status == "pending"  # the tap answers nothing
    w.reply_to_question(t, "Use the existing session table")
    assert "Operator on the plan: Use the existing session table" in w.notebook(t)
    assert workflow_status(w, t) == "active" and w.task(t)["status"] == "active"
    assert composed(w, t)["plan_approved_at"] is None
    # The dashboard's answer is the same shape.
    w.agents.commit_plan(agent, PLAN_PATH, PLAN + "\nv2\n")
    assert not plan_ask(w, t, agent)["is_error"]
    q = w.pending_question(t)
    r = w.answer(q.id, {"action": "comment", "text": "Add a logout test"})
    assert r.status_code == 200, r.text
    assert "Operator on the plan: Add a logout test" in w.notebook(t)
    points = [e["text"] for e in entries(w, t) if e["kind"] == "open_point"]
    assert points == [
        "Operator on the plan: Use the existing session table",
        "Operator on the plan: Add a logout test",
    ]
    w.record(
        "6 Comment asks for a reply; the reply (or the dashboard's) is an open point",
        ack=ack,
        open_points=points,
        task=w.task(t)["status"],
    )


def plan_ref_refusals(w: ComposeWorld) -> None:
    t, agent = w.composed_with_build_agent(w.agents)
    other_t, other_agent = w.composed_with_build_agent(w.agents, title="Other")
    reader = w.seed_agent(t, "read")
    w.agents.commit_plan(other_agent, PLAN_PATH, PLAN)
    w.agents.commit_plan(reader, PLAN_PATH, PLAN)
    w.agents.commit(agent, {"notes/login.md": PLAN})
    draft = w.worktree(agent) / "docs/plans/draft.md"
    draft.parent.mkdir(parents=True, exist_ok=True)
    draft.write_text("not committed\n")
    before = composed(w, t)
    refs = {
        "malformed": "no-colon",
        "another task's agent": f"{other_agent}:{PLAN_PATH}",
        "a read agent": f"{reader}:{PLAN_PATH}",
        "an absolute path": f"{agent}:/etc/passwd",
        "a path with ..": f"{agent}:docs/plans/../../x.md",
        "outside docs_dir": f"{agent}:notes/login.md",
        "not committed": f"{agent}:docs/plans/draft.md",
    }
    refused = {}
    for why, ref in refs.items():
        got = w.brain_call("request_plan_approval", {"task": t, "plan_ref": ref})
        assert got["is_error"], (why, got)
        assert composed(w, t) == before, why
        refused[why] = got["result"]
    assert "not an agent of task" in refused["another task's agent"]
    assert "not a build agent" in refused["a read agent"]
    assert "under docs/plans" in refused["outside docs_dir"]
    assert "not committed" in refused["not committed"]
    assert kinds(w, t) == [] and kinds(w, other_t) == []
    assert w.rows(
        "SELECT COUNT(*) AS n FROM workflow_questions q JOIN workflows f"
        " ON f.id = q.workflow_id WHERE f.task_id = ?",
        t,
    ) == [{"n": 0}]
    w.record("7 plan refs that are refused, with nothing written", refused=refused)


def refused_keeps_plan(w: ComposeWorld) -> None:
    t, agent = w.composed_with_build_agent(w.agents)
    acts_on_answers(w, t, agent)  # 031 Task 8 fix: answers go to the agent
    w.agents.commit_plan(agent, PLAN_PATH, PLAN)
    assert not plan_ask(w, t, agent)["is_error"]
    w.tap_label(t, "Approve")
    before = composed(w, t)
    assert not ask(w, t)["is_error"]
    w.agents.commit_plan(agent, PLAN_PATH, PLAN + "\nchanged\n")
    got = plan_ask(w, t, agent)
    assert got["is_error"] and ONE_OPEN in got["result"], got
    after = composed(w, t)
    keys = ("plan_ref", "plan_commit", "plan_blob", "plan_question_id",
            "plan_approved_at", "plan_approved_by")  # fmt: skip
    assert {k: after[k] for k in keys} == {k: before[k] for k in keys}
    state_dir = w.config.settings.db_path.parent
    assert len(plan_keep.list_plans(state_dir, t)) == 1
    w.record("8 a refused plan question keeps the earlier plan", result=got["result"])


def no_action_refused(w: ComposeWorld) -> None:
    t = w.open_composed("Add login", "goal")
    assert not ask(w, t)["is_error"]
    q = w.pending_question(t)
    bad = {
        "no action": {"choice": "OAuth"},
        "not offered": {"action": "approve"},
        "not an option": {"action": "answer", "choice": "Passkeys"},
        "choice and text": {"action": "answer", "choice": "OAuth", "text": "x"},
        "empty text": {"action": "answer", "text": "  "},
    }
    got = {}
    for why, answer in bad.items():
        with pytest.raises(ValueError) as e1:
            w.call(w.engine.validate_answer, q, answer)
        with pytest.raises(ValueError):
            w.call(w.engine.answer, q, answer, by="user", via="api")
        r = w.answer(q.id, answer)
        assert r.status_code in (400, 409, 422), (why, r.status_code, r.text)
        got[why] = str(e1.value)
    assert w.pending_question(t).status == "pending"
    assert "action" in got["no action"]
    w.record("9 malformed answers are refused", refused=got)


def mockups_on_plan(w: ComposeWorld) -> None:
    t, agent = w.composed_with_build_agent(w.agents)
    # Written, not committed: `.switchboard` may be excluded in the worktree;
    # mockups.take reads the working tree either way.
    svg = w.worktree(agent) / ".switchboard" / "mockups" / "login.svg"
    svg.parent.mkdir(parents=True, exist_ok=True)
    svg.write_bytes(SVG_A)
    w.agents.commit_plan(
        agent, PLAN_PATH, PLAN + "\nSee .switchboard/mockups/login.svg\n"
    )
    before = len(w.telegram.photos)
    assert not plan_ask(w, t, agent)["is_error"]
    q = w.pending_question(t)
    found = w.call(mockups.for_question, w.core, q)
    assert [m.name for m in found] == ["login.svg"]
    message_for(w, q.id)
    w.wait(lambda: len(w.telegram.photos) > before, "the mockup photo")
    photo = w.telegram_photos()[-1]
    assert photo["caption"].startswith("login.svg")
    assert w.telegram.sent[photo["before"]]["text"].startswith("Plan ready: ")
    w.record(
        "10 the plan's mockups go with its question",
        mockups=[[m.name, m.kind, m.problem] for m in found],
        photo={k: photo[k] for k in ("method", "caption")},
    )


# --- tests ----------------------------------------------------------------------------


def test_compose_questions(w):
    t = admitted_active(w)
    qid = ask_one_interrupt(w, t)
    answer_closes(w, t, qid)
    text_answer(w, t)
    plan_records_and_stop(w)
    plan_approve(w)
    plan_comment(w)
    plan_ref_refusals(w)
    refused_keeps_plan(w)
    no_action_refused(w)
    mockups_on_plan(w)
    plan_folder_at_the_checked_commit(w)
    w.write_artifact("compose_questions")


def test_ask_operator_is_one_interrupt_and_one_open_per_task(w):
    ask_one_interrupt(w, w.open_composed("Add login", "goal"))


def test_answer_writes_the_notebook_and_closes_the_item(w):
    t = w.open_composed("Add login", "goal")
    answer_closes(w, t, ask_one_interrupt(w, t))
    assert len(answered(w)) == 1


def test_plan_approval_records_the_plan_and_stop_cancels(w):
    plan_records_and_stop(w)


def test_plan_approve_sets_the_approval(w):
    plan_approve(w)


def test_plan_comment_writes_an_open_point(w):
    plan_comment(w)


def test_plan_ref_of_another_tasks_agent_is_refused(w):
    plan_ref_refusals(w)


def test_a_refused_plan_question_keeps_the_earlier_plan(w):
    refused_keeps_plan(w)


def test_answer_without_action_is_refused(w):
    no_action_refused(w)


def test_plan_question_carries_the_plans_mockups(w):
    mockups_on_plan(w)


def _q(body: dict) -> Question:
    return Question(
        id="q_000000000001", run_id=None, kind="approval", body=body,
        status="pending", answer=None, answered_by=None, answered_via=None,
        answered_at=None, created_at="2026-10-21T00:00:00Z",
        workflow_id="wf_000000000001",
    )  # fmt: skip


# 031 Task 3 review: the kept copy is the approved blob byte for byte (CRLF
# and bytes that are not UTF-8 included), and an agent whose checkout_ref is
# a branch name (not a SHA) still has its plan folder judged.
def test_the_kept_copy_is_the_approved_blob_byte_for_byte(w):
    t, agent = w.composed_with_build_agent(w.agents)
    wt = w.worktree(agent)
    data = b"# Add login\r\nline two \xff\xfe\r\n\rend\n"
    (wt / "docs/plans").mkdir(parents=True, exist_ok=True)
    (wt / PLAN_PATH).write_bytes(data)
    git("add", "--", PLAN_PATH, cwd=wt)
    git("commit", "-q", "-m", "plan", cwd=wt, clock=w.clock)

    def branch_ref() -> None:
        with w.core.tx():
            w.core.conn.execute(
                "UPDATE compose_agents SET checkout_ref = 'main' WHERE agent_id = ?",
                (agent,),
            )

    w.call(branch_ref)
    got = plan_ask(w, t, agent)
    assert not got["is_error"], got
    state_dir = w.config.settings.db_path.parent
    kept = plan_keep.list_plans(state_dir, t)
    path = plan_keep.task_plans_dir(state_dir, t) / kept[0].name
    assert path.read_bytes() == data
    blob = git("hash-object", str(path), cwd=wt)
    assert blob == composed(w, t)["plan_blob"]
    assert w.pending_question(t).body["summary_plain"].startswith("Add login line two")


# Helper review 2: the plan folder is judged at the commit being checked
# (never the agent's checkout_ref), and the bytes read are the blob the
# approval names.
def plan_folder_at_the_checked_commit(w: ComposeWorld) -> None:
    t, agent = w.composed_with_build_agent(w.agents)
    repo = w.config.repo(w.task(t)["repo"])
    base = w.rows("SELECT checkout_ref FROM compose_agents WHERE agent_id = ?", agent)[
        0
    ]["checkout_ref"]
    assert docs_pr.docs_dir(repo, base) == "docs/plans"  # no specs folder there
    head = w.agents.commit_plan(agent, SPEC_PATH, PLAN)  # its commit adds it
    got = plan_ask(w, t, agent, SPEC_PATH)
    assert not got["is_error"], got
    row = composed(w, t)
    assert row["plan_ref"] == f"{agent}:{SPEC_PATH}" and row["plan_commit"] == head
    # The converse: the specs folder exists at the checked commit, so
    # docs/plans is outside it.
    t2, agent2 = w.composed_with_build_agent(w.agents, title="Specs")
    w.agents.commit(
        agent2, {"docs/superpowers/specs/README.md": "specs\n", PLAN_PATH: PLAN}
    )
    before = composed(w, t2)
    refused = plan_ask(w, t2, agent2)
    assert refused["is_error"], refused
    assert "under docs/superpowers/specs/" in refused["result"], refused
    assert composed(w, t2) == before
    w.record(
        "11 the plan folder is judged at the checked commit",
        accepted=SPEC_PATH,
        refused=refused["result"],
    )


def test_the_plan_folder_is_judged_at_the_checked_commit(w):
    plan_folder_at_the_checked_commit(w)


def tampered_reads(monkeypatch, blob: str, tamper) -> None:
    """`gitops.cat_file_batch` for `[blob]` yields `tamper(header, content)`
    (the real stream read whole); every other read passes through."""
    real = gitops.cat_file_batch

    @contextlib.contextmanager
    def fake(repo, names, timeout):
        with real(repo, names, timeout) as out:
            if names != [blob]:
                yield out
                return
            header = out.readline()
            content = out.read(int(header.split()[2]))
            yield io.BytesIO(tamper(header, content) + b"\n")

    monkeypatch.setattr(gitops, "cat_file_batch", fake)


def test_a_plan_read_that_is_not_the_approved_blob_is_refused(w, monkeypatch):
    t, agent = w.composed_with_build_agent(w.agents)
    wt = w.worktree(agent)
    w.agents.commit_plan(agent, PLAN_PATH, PLAN)
    blob = git("rev-parse", f"HEAD:{PLAN_PATH}", cwd=wt)

    def flipped(header: bytes, content: bytes) -> bytes:
        return header + content[:-1] + bytes([content[-1] ^ 1])  # same size

    def other_oid(header: bytes, content: bytes) -> bytes:
        return header.replace(blob.encode(), b"0" * 40) + content

    for tamper, why in ((flipped, "could not be read"), (other_oid, "is not a file")):
        with monkeypatch.context() as m:
            tampered_reads(m, blob, tamper)
            before = storage(w, t)
            got = plan_ask(w, t, agent)
            assert got["is_error"] and why in got["result"], (why, got)
            assert storage(w, t) == before, why


# end 031 Task 3 review


def test_compose_kinds_are_classified():
    assert {"compose.plan_ready", "compose.ask"} <= INTERRUPT_KINDS
    got = {
        c: attention_store._question_kind(_q({"compose": c, "actions": []}))
        for c in ("plan", "ask", "cap", "idle")
    }
    assert got == {
        "plan": "compose.plan_ready", "ask": "compose.ask",
        "cap": "compose.cap", "idle": "compose.idle",
    }  # fmt: skip
    # A compose body never reads as Deliver's plan gate, even with `gate`.
    both = _q({"compose": "plan", "gate": "plan", "actions": []})
    assert attention_store._question_kind(both) == "compose.plan_ready"
    assert attention_store._question_kind(_q({"gate": "plan"})) == (
        "deliver.plan_approval"
    )


def test_compose_off_refuses_both_tools(w_off):
    t = "t_000000000000"
    calls = (
        ("request_plan_approval", {"task": t, "plan_ref": "t_000000000001:x.md"}),
        ("ask_operator", {"task": t, "question": "x?", "options": ["a"]}),
    )
    for name, args in calls:
        got = w_off.brain_call(name, args)
        assert got["is_error"] and got["result"] == admit.OFF, got


def test_plan_bytes_are_kept_per_saved_name(tmp_path):
    """keep_plan_bytes (B-R31): failure modes: a name `list_plans` cannot
    see (not SAVED_NAME), a second copy overwriting the first, a copy over
    1 MiB kept whole."""
    from datetime import UTC, datetime

    now = datetime(2026, 10, 21, 9, 0, tzinfo=UTC)
    a = plan_keep.keep_plan_bytes(tmp_path, "t_000000000001", b"one", now)
    b = plan_keep.keep_plan_bytes(tmp_path, "t_000000000001", b"two", now)
    assert a != b and plan_keep.SAVED_NAME.fullmatch(a.name)
    names = {p.name for p in plan_keep.list_plans(tmp_path, "t_000000000001")}
    assert names == {a.name, b.name}
    assert (a.read_bytes(), b.read_bytes()) == (b"one", b"two")
    big = plan_keep.keep_plan_bytes(
        tmp_path, "t_000000000001", b"x" * (plan_keep.MAX_PLAN_BYTES + 5), now
    )
    assert big.read_bytes().endswith(plan_keep.TRUNCATION_MARKER)
    assert plan_keep.SAVED_NAME.fullmatch(big.name)


# 031 Task 3 correction (vd_1090b5964470): refusals change nothing durable,
# answers take effect once, and a crash at each boundary recovers.


def storage(w: ComposeWorld, t: str) -> dict:
    """What a refused request must leave as it was: the task's rows and the
    state dir's plan copies and mockup files."""
    state_dir = w.config.settings.db_path.parent
    store = w.config.settings.mockups_dir
    plans_dir = plan_keep.task_plans_dir(state_dir, t)
    return {
        "composed": composed(w, t),
        "questions": w.rows(
            "SELECT q.id, q.status FROM workflow_questions q JOIN workflows f"
            " ON f.id = q.workflow_id WHERE f.task_id = ? ORDER BY q.id",
            t,
        ),
        "mockup_rows": w.rows("SELECT owner_id, name, sha256 FROM mockups ORDER BY id"),
        "interrupts": kinds(w, t),
        "plans": sorted(p.name for p in plan_keep.list_plans(state_dir, t)),
        "store": sorted(p.name for p in store.iterdir()) if store.exists() else [],
        # 031 Task 3 correction 2: every file, a partial or hidden one too
        "plan_files": files_under(plans_dir),
        "held": held_files(w),
    }


def files_under(root: Path) -> list[str]:
    if not root.exists():
        return []
    return sorted(str(p.relative_to(root)) for p in root.rglob("*") if p.is_file())


def held_files(w: ComposeWorld) -> list[str]:
    """The mockup copies held until their question's publish."""
    return files_under(w.config.settings.mockups_dir.parent / "mockups-held")


def plan_with_mockup(w: ComposeWorld, agent: str, name: str, colour: str) -> str:
    """A committed plan naming a new, valid mockup (unique bytes)."""
    svg = w.worktree(agent) / ".switchboard" / "mockups" / name
    svg.parent.mkdir(parents=True, exist_ok=True)
    svg.write_bytes(SVG_A.replace(b"#e8eefc", colour.encode()))
    return w.agents.commit_plan(
        agent, PLAN_PATH, PLAN + f"\nSee .switchboard/mockups/{name}\n"
    )


def test_a_refused_plan_request_writes_no_mockup_or_plan_copy(w):
    t, agent = w.composed_with_build_agent(w.agents)
    assert not ask(w, t)["is_error"]
    plan_with_mockup(w, agent, "refused.svg", "#123456")
    before = storage(w, t)
    got = plan_ask(w, t, agent)
    assert got["is_error"] and ONE_OPEN in got["result"], got
    assert storage(w, t) == before


def during_the_plan_read(w: ComposeWorld, monkeypatch, competitor) -> None:
    """The first `read_committed` runs `competitor` (a coroutine function) on
    the daemon's loop before it returns: a mutation landing while the plan
    is read off the loop."""
    from switchboard.compose import approval

    real, first = approval.read_committed, [True]

    def read(*args, **kwargs):
        got = real(*args, **kwargs)
        if first[0]:
            first[0] = False
            w.client.portal.call(competitor)
        return got

    monkeypatch.setattr(approval, "read_committed", read)


def test_a_request_that_loses_a_race_leaves_nothing(w, monkeypatch):
    # Two requests: the second lands while the first reads its plan. The
    # winner's question is the one question and interrupt; the loser's plan
    # copy and mockup are nowhere.
    t, loser = w.composed_with_build_agent(w.agents)
    winner = w.seed_agent(t)
    plan_with_mockup(w, loser, "loser.svg", "#654321")
    w.agents.commit_plan(winner, PLAN_PATH, PLAN)
    before = storage(w, t)
    won: list[dict] = []

    async def competing_request() -> None:
        won.append(
            await w.brain.tools.request_plan_approval(
                {"task": t, "plan_ref": f"{winner}:{PLAN_PATH}"}
            )
        )

    during_the_plan_read(w, monkeypatch, competing_request)
    got = plan_ask(w, t, loser)
    assert got["is_error"] and ONE_OPEN in got["result"], got
    assert not won[0].get("is_error"), won
    qid = won[0]["content"][0]["text"].removeprefix("approval asked: ")
    after = storage(w, t)
    assert [q["id"] for q in after["questions"]] == [qid]
    assert after["interrupts"] == ["compose.plan_ready"]
    assert after["composed"]["plan_ref"] == f"{winner}:{PLAN_PATH}"
    assert len(after["plans"]) == 1 and after["mockup_rows"] == []
    assert after["store"] == before["store"]  # the loser's mockup: not kept


def test_a_close_while_the_plan_is_read_leaves_nothing(w, monkeypatch):
    t, agent = w.composed_with_build_agent(w.agents)
    plan_with_mockup(w, agent, "closed.svg", "#0a0b0c")
    before = storage(w, t)

    async def cancel() -> None:
        await w.manager.close_task(t, "cancelled")

    during_the_plan_read(w, monkeypatch, cancel)
    got = plan_ask(w, t, agent)
    assert got["is_error"] and "nothing can be asked" in got["result"], got
    assert w.task(t)["status"] == "cancelled"
    assert storage(w, t) == {**before, "interrupts": kinds(w, t)}
    assert kinds(w, t) == []


def test_stale_and_replayed_answers_take_effect_once(w):
    t, agent = w.composed_with_build_agent(w.agents)
    acts_on_answers(w, t, agent)  # 031 Task 8 fix: answers go to the agent
    # An old plan question, answered, then replaced: answering it again
    # changes nothing; the replacement stays pending.
    w.agents.commit_plan(agent, PLAN_PATH, PLAN)
    q1 = plan_ask(w, t, agent)["result"].removeprefix("approval asked: ")
    r = w.answer(q1, {"action": "comment", "text": "Split the session work"})
    assert r.status_code == 200, r.text
    w.agents.commit_plan(agent, PLAN_PATH, PLAN + "\n4. Session work split.\n")
    q2 = plan_ask(w, t, agent)["result"].removeprefix("approval asked: ")
    r = w.answer(q1, {"action": "approve"})
    assert r.status_code == 409, r.text
    c = composed(w, t)
    assert c["plan_question_id"] == q2 and c["plan_approved_at"] is None
    assert w.pending_question(t).id == q2

    # A pending plan question that is not the task's latest (the guard
    # behind B-R4) is refused, with nothing stored.
    def retarget(qid: str) -> None:
        with w.core.tx():
            w.core.conn.execute(
                "UPDATE composed_tasks SET plan_question_id = ? WHERE task_id = ?",
                (qid, t),
            )

    w.call(retarget, "q_000000000000")
    r = w.answer(q2, {"action": "approve"})
    assert r.status_code == 422 and "a newer plan was asked" in r.text, r.text
    assert w.pending_question(t).id == q2
    assert composed(w, t)["plan_approved_at"] is None
    w.call(retarget, q2)
    # The real approval, then replays from Telegram and the web: one effect.
    assert w.tap_label(t, "Approve") == "✓ Approve"
    approved = composed(w, t)
    assert approved["plan_approved_at"] is not None
    replay = w.tap(q2, "0")
    assert "already" in replay.lower(), replay
    assert w.answer(q2, {"action": "approve"}).status_code == 409
    assert w.answer(q2, {"action": "stop"}).status_code == 409
    assert composed(w, t) == approved and w.task(t)["status"] == "active"
    # An ask answered, then replayed: one Core line, one event.
    assert not ask(w, t)["is_error"]
    q3 = w.pending_question(t).id
    assert w.tap_label(t, "OAuth") == "✓ OAuth"
    assert "already" in w.tap(q3, "1").lower()
    r = w.answer(q3, {"action": "answer", "text": "Magic link after all"})
    assert r.status_code == 409, r.text
    lines = [
        e["text"] for e in entries(w, t) if e["text"].startswith("Operator answered")
    ]
    assert lines == ["Operator answered: OAuth"]
    by_q = [e["question_id"] for e in answered(w)]
    assert by_q == [q1, q2, q3]


def test_a_question_committed_before_its_notice_survives_a_restart(w):
    t, agent = w.composed_with_build_agent(w.agents)
    acts_on_answers(w, t, agent)  # 031 Task 8 fix: answers go to the agent

    def crash_before_notify() -> None:
        # The process dies after the question's transaction, before the
        # engine notifies the channels: nothing is sent, no item is made.
        async def nothing(wf_id: str) -> None:
            return None

        w.engine.notify_workflow_question = nothing

    for raise_it, answer, check in (
        (
            lambda: ask(w, t),
            {"action": "answer", "choice": "OAuth"},
            lambda: (
                [
                    e["text"]
                    for e in entries(w, t)
                    if e["kind"] == "core"
                    # 031 Task 6: the real spawn's own Core line
                    and not e["text"].startswith("Spawned ")
                    # 031 Task 8: Core's wait at the end of the answer's turn
                    and not e["text"].startswith("The turn ended")
                    # end 031 Task 8
                ]
                == ["Operator answered: OAuth"]
            ),
        ),
        (
            lambda: (
                w.agents.commit_plan(agent, PLAN_PATH, PLAN),
                plan_ask(w, t, agent),
            )[1],
            {"action": "approve"},
            lambda: composed(w, t)["plan_approved_by"] == "operator",
        ),
    ):
        crash_before_notify()
        sent = len(w.telegram.sent)
        got = raise_it()
        assert not got["is_error"], got
        qid = w.pending_question(t).id
        assert kinds(w, t, open_only=True) == [] and len(w.telegram.sent) == sent
        w.restart()
        # Startup restores it: still pending, one item (seeded: shown, not
        # pushed), answerable once.
        assert w.pending_question(t).id == qid
        assert len(kinds(w, t, open_only=True)) == 1
        assert w.answer(qid, answer).status_code == 200
        assert w.answer(qid, answer).status_code == 409
        assert check()
        assert kinds(w, t, open_only=True) == []
    assert [e["question_id"] for e in answered(w)].count(qid) == 1
    assert len(answered(w)) == 2


def test_stop_recovers_when_the_task_close_crashed(w):
    t, agent = w.composed_with_build_agent(w.agents)
    w.agents.commit_plan(agent, PLAN_PATH, PLAN)
    assert not plan_ask(w, t, agent)["is_error"]

    async def crash(task_id: str, status: str) -> None:
        raise RuntimeError("the daemon died before the task closed")

    w.manager.close_task = crash  # the answer's transaction commits first
    assert w.tap_label(t, "Stop") == "✓ Stop"
    assert workflow_status(w, t) == "cancelled" and w.task(t)["status"] == "active"
    w.restart()  # recovery closes the task of a cancelled workflow
    w.wait(lambda: w.task(t)["status"] == "cancelled", "the task cancelled")
    assert workflow_status(w, t) == "cancelled"
    assert [e["action"] for e in answered(w)] == ["stop"]
    assert kinds(w, t, open_only=True) == []


# end 031 Task 3 correction


# 031 Task 3 correction 2 (vd_8f8cf6b8d60c): a plan question's mockups
# survive a crash or a failed write between its commit and their publish,
# and a plan copy that fails partway leaves nothing.


def readable(store: Path, row) -> bool:
    try:
        mockups.read_verified(store, row)
    except mockups.Unverified:
        return False
    return True


def mockup_of(w: ComposeWorld, t: str):
    """The pending plan question and its one mockup row."""
    q = w.pending_question(t)
    rows = w.call(mockups.for_question, w.core, q)
    assert len(rows) == 1, rows
    return q, rows[0]


def restored_once(w: ComposeWorld, t: str, qid: str, row, original: bytes) -> None:
    """After the restart: the snapshot's bytes are in the store, nothing is
    held, the question is the same one with one interrupt, answered once."""
    store = w.config.settings.mockups_dir
    w.wait(lambda: readable(store, row), "the held mockup published")
    assert mockups.read_verified(store, row) == original
    w.wait(lambda: held_files(w) == [], "the held copy released")
    assert w.pending_question(t).id == qid
    assert [q["id"] for q in storage(w, t)["questions"]] == [qid]
    assert kinds(w, t) == ["compose.plan_ready"]
    assert w.answer(qid, {"action": "approve"}).status_code == 200
    assert w.answer(qid, {"action": "approve"}).status_code == 409
    assert composed(w, t)["plan_approved_by"] == "operator"
    assert kinds(w, t, open_only=True) == []


def test_mockups_lost_in_a_crash_after_the_question_are_restored(w, monkeypatch):
    t, agent = w.composed_with_build_agent(w.agents)
    acts_on_answers(w, t, agent)  # 031 Task 8 fix: answers go to the agent
    plan_with_mockup(w, agent, "crash.svg", "#112233")
    svg = w.worktree(agent) / ".switchboard" / "mockups" / "crash.svg"
    original = svg.read_bytes()

    async def nothing(wf_id: str) -> None:
        return None

    with monkeypatch.context() as m:
        # The process dies after the question's transaction: its mockups are
        # not published and the channels never hear of it.
        m.setattr(mockups, "publish_held", lambda store, staged, held: None)
        m.setattr(w.engine, "notify_workflow_question", nothing)
        got = plan_ask(w, t, agent)
    assert not got["is_error"], got
    q, row = mockup_of(w, t)
    store = w.config.settings.mockups_dir
    assert not readable(store, row) and held_files(w) != []
    svg.write_bytes(SVG_A.replace(b"#e8eefc", b"#ffffff"))  # the worktree moves on
    w.restart()
    restored_once(w, t, q.id, row, original)


def test_a_failed_mockup_publish_is_replayed_on_restart(w, monkeypatch):
    t, agent = w.composed_with_build_agent(w.agents)
    acts_on_answers(w, t, agent)  # 031 Task 8 fix: answers go to the agent
    plan_with_mockup(w, agent, "flaky.svg", "#445566")
    original = (w.worktree(agent) / ".switchboard/mockups/flaky.svg").read_bytes()
    store = w.config.settings.mockups_dir
    real, failed = mockups.keep, []

    def flaky(where: Path, data: bytes, sha256: str, suffix: str = "") -> None:
        if Path(where) == store and not failed:  # the store, once
            failed.append(sha256)
            raise OSError(28, "No space left on device")
        real(where, data, sha256, suffix)

    monkeypatch.setattr(mockups, "keep", flaky)
    got = plan_ask(w, t, agent)
    assert not got["is_error"], got
    assert failed
    q, row = mockup_of(w, t)
    message_for(w, q.id)
    assert not readable(store, row) and held_files(w) != []
    assert kinds(w, t) == ["compose.plan_ready"]
    w.restart()
    restored_once(w, t, q.id, row, original)


def test_a_plan_copy_that_fails_partway_leaves_nothing(w, monkeypatch):
    t, agent = w.composed_with_build_agent(w.agents)
    w.agents.commit_plan(agent, PLAN_PATH, PLAN)
    before = storage(w, t)
    real, cut = plan_keep._write_all, []

    def half_then_full_disk(fd: int, data: bytes) -> None:
        real(fd, data[: len(data) // 2])  # the file exists and is half written
        cut.append(len(data) // 2)
        raise OSError(28, "No space left on device")

    with monkeypatch.context() as m:
        m.setattr(plan_keep, "_write_all", half_then_full_disk)
        got = plan_ask(w, t, agent)
    assert got["is_error"], got
    assert cut
    assert storage(w, t) == before
    retry = plan_ask(w, t, agent)
    assert not retry["is_error"], retry
    state_dir = w.config.settings.db_path.parent
    kept = plan_keep.list_plans(state_dir, t)
    assert len(kept) == 1 and storage(w, t)["plan_files"] == [kept[0].name]
    path = plan_keep.task_plans_dir(state_dir, t) / kept[0].name
    assert path.read_bytes() == PLAN.encode()


# end 031 Task 3 correction 2
