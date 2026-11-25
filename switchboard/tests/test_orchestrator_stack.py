"""M4b Task 13: the orchestrator's `create_stack_review` and
`rerun_stack_review`, its prompt and the status snapshot's `stack_reviews`,
over M4's shared `world` (real Core, RunManager and DeliveryEngine, a real
git stack behind the bare "GitHub" remote, the fake gh in read-only mode).
The engine's `kick` is a spy for the tool tests (Task 11's convention); the
snapshot and wake tests use Task 10's `stack_world`, which runs the kind.

Failure modes, written down before the code (plan Task 13, drift Task 13,
the controller's binding rules for this task):
(1) a stack review is created, started or rerun outside a user-message
    wake: routine_question (and an events wake holding one), run_idle,
    question, task_start_failed, events, no wake at all, or a user wake
    whose message id is unknown (M4 final security M4: "" starts nothing).
    M4L's final round makes deliver_linear_issue user-wake-only; these are
    at least as strict: refused outright, nothing written, no draft;
(2) a user wake with start=true does not start it, or loses the message id
    (`workflow.admitted` must carry it with via orchestrator); start=false
    starts it;
(3) a retried user wake (same message, a fresh OrchestratorTools after a
    restart, or two parallel calls in one turn) creates two reviews or
    reruns twice; a second, different stack from the same message is
    created instead of refused;
(4) a refusal (wrong order, a bad URL, an unknown repo, a missing review)
    writes rows, raises, or comes back as a protocol error; a wrong order
    loses its suggested order; the model's retry with that order (from a
    new message) fails;
(5) a result, an error or the status snapshot carries text Switchboard did
    not make: a PR title, body, branch name or author from GitHub, or the
    model's input echoed back (a bad URL, an unknown persona name, a review
    id) beyond the parsed PR numbers;
(6) unknown persona names are accepted, or the error does not list the
    stack-reviewer names; a persona of another role is accepted;
(7) the tool list, policy.TOOL_NAMES and the prompt disagree; the prompt
    still tells the model to pick review_stack in create_task, or never
    says stack reviews are read-only; tools.py touches SQL;
(8) the status snapshot: a stack workflow is listed as a delivery; a review
    is missing while active or waiting, a completed one shows longer than
    24 hours, or its entry carries finding text instead of counts;
(9) the orchestrator is woken for a stack review's step runs or its gate.
"""

import asyncio
import inspect
import json

import pytest

from switchboard.core import persona_store
from switchboard.core.snapshot import status_snapshot
from switchboard.orchestrator import tools as tools_module
from switchboard.orchestrator.agent import Orchestrator, WakeContext
from switchboard.orchestrator.policy import MCP_PREFIX, TOOL_NAMES, orchestrator_allows
from switchboard.orchestrator.prompt import system_prompt
from switchboard.orchestrator.tools import (
    ALREADY_CREATED,
    TOOL_SPECS,
    OrchestratorTools,
)
from switchboard.workflow import records as rec
from switchboard.workflow.stack import records as srec
from tests import workflow_fixtures
from tests.test_stack_intake import SLUG, URLS, build_stack, url
from tests.test_stack_intake import counts as table_counts

world = workflow_fixtures.world
stack_world = workflow_fixtures.stack_world

# Text only GitHub knows (build_stack's and StackWorld's PR rows).
FOREIGN = ("PR 11", "PR 12", "body of", "Body of", "stack-a", "stack-b", "octocat")


def counts(core) -> dict[str, int]:
    """Task 11's row counts, without the tools' own `orchestrator.tool` log."""
    out = table_counts(core)
    out["events"] -= core.conn.execute(
        "SELECT COUNT(*) FROM events WHERE kind = 'orchestrator.tool'"
    ).fetchone()[0]
    return out


def payload(result):
    assert not result.get("is_error"), result
    return json.loads(result["content"][0]["text"])


def error_text(result) -> str:
    assert result.get("is_error") is True, result
    return result["content"][0]["text"]


def no_foreign(text: str) -> None:
    for word in FOREIGN:
        assert word not in text, (word, text)


async def _noop(text):
    return None


@pytest.fixture
async def sw(world):
    st = build_stack(world)
    kicked: list[str] = []
    world.engine.kick = kicked.append  # type: ignore[method-assign]
    world.stack, world.kicked = st, kicked  # type: ignore[attr-defined]
    return world


@pytest.fixture
def tools(sw):
    return OrchestratorTools(sw.manager, _noop, engine=sw.engine, wake=WakeContext())


def message(w, text="review this stack") -> str:
    return w.core.record_message("user_to_orch", "telegram", text).id


def finish(w, wf_id: str) -> None:
    with w.core.tx():
        w.core.conn.execute(
            "UPDATE workflows SET status = 'completed' WHERE id = ?", (wf_id,)
        )


def admitted(w, wf_id: str) -> dict:
    return next(
        e
        for e in w.core.events_for("workflow", wf_id)
        if e["kind"] == "workflow.admitted"
    )


# --- (2) a user wake starts it -------------------------------------------------------


async def test_a_user_wake_creates_and_starts(sw, tools):
    m = message(sw)
    with tools.in_wake("user_message", m):
        r = payload(await tools.create_stack_review({"pr_urls": URLS}))
    assert r["started"] is True and r["status"] == "active"
    assert r["prs"] == [11, 12, 13] and r["slug"] == SLUG
    assert r["snapshot_id"].startswith("ss_") and r["review_id"].startswith("sr_")
    assert r["link"].endswith(f"/app/stack-reviews/{r['review_id']}")
    ss = srec.get_snapshot(sw.core, r["snapshot_id"])
    assert ss.task_id == r["task_id"] and ss.review_id == r["review_id"]
    wf = rec.get_workflow(sw.core, ss.workflow_id)
    assert wf.kind == "review_stack" and wf.admitted_via == "orchestrator"
    assert admitted(sw, wf.id)["message_id"] == m
    assert sw.kicked == [wf.id]
    no_foreign(json.dumps(r))


async def test_a_user_wake_with_start_false_is_a_draft(sw, tools):
    with tools.in_wake("user_message", message(sw)):
        r = payload(await tools.create_stack_review({"pr_urls": URLS, "start": False}))
    assert (r["started"], r["status"], r["snapshot_id"]) == (False, "draft", None)
    assert srec.get_review(sw.core, r["review_id"]).draft_task_id == r["task_id"]
    assert sw.kicked == []
    assert all(c[:2] != ["pr", "view"] for c in sw.gh_state()["calls"])


async def test_one_url_string_with_several_links_is_split(sw, tools):
    with tools.in_wake("user_message", message(sw)):
        r = payload(await tools.create_stack_review({"pr_urls": [" ".join(URLS)]}))
    assert r["prs"] == [11, 12, 13] and r["started"]


# --- (1) every other wake is refused ----------------------------------------------


@pytest.mark.parametrize(
    "kind", ["run_idle", "question", "task_start_failed", "events", None]
)
async def test_outside_a_user_wake_nothing_is_created(sw, tools, kind):
    before = counts(sw.core)
    for start in (True, False):
        args = {"pr_urls": URLS, "start": start}
        if kind is None:
            text = error_text(await tools.create_stack_review(args))
        else:
            with tools.in_wake(kind):
                text = error_text(await tools.create_stack_review(args))
        assert "user message" in text
    assert counts(sw.core) == before and sw.kicked == []


async def test_a_user_wake_with_an_unknown_message_id_creates_nothing(sw, tools):
    before = counts(sw.core)
    with tools.in_wake("user_message", None):
        text = error_text(await tools.create_stack_review({"pr_urls": URLS}))
    assert "user message" in text
    assert counts(sw.core) == before


@pytest.mark.parametrize("kind", ["routine_question", "events"])
async def test_a_routine_wake_refuses_both(sw, tools, kind):
    before = counts(sw.core)
    with tools.in_wake(kind, question_ids=("q_1",)):
        for name, args in (
            ("create_stack_review", {"pr_urls": URLS}),
            ("rerun_stack_review", {"review_id": "sr_x"}),
        ):
            assert "routine question" in error_text(await getattr(tools, name)(args))
    assert counts(sw.core) == before


@pytest.mark.parametrize(
    "kind", ["run_idle", "question", "task_start_failed", "events", None]
)
async def test_a_rerun_outside_a_user_wake_is_refused(sw, tools, kind):
    with tools.in_wake("user_message", message(sw)):
        first = payload(await tools.create_stack_review({"pr_urls": URLS}))
    finish(sw, rec.workflow_for_task(sw.core, first["task_id"]).id)
    before = counts(sw.core)
    args = {"review_id": first["review_id"]}
    if kind is None:
        text = error_text(await tools.rerun_stack_review(args))
    else:
        with tools.in_wake(kind):
            text = error_text(await tools.rerun_stack_review(args))
    assert "user message" in text
    with tools.in_wake("user_message", None):  # an unknown id: no rerun either
        assert "user message" in error_text(await tools.rerun_stack_review(args))
    assert counts(sw.core) == before


# --- rerun in a user wake ---------------------------------------------------------


async def test_a_rerun_in_a_user_wake(sw, tools):
    with tools.in_wake("user_message", message(sw)):
        first = payload(await tools.create_stack_review({"pr_urls": URLS}))
    args = {"review_id": first["review_id"]}
    with tools.in_wake("user_message", message(sw, "rerun it")):
        text = error_text(await tools.rerun_stack_review(args))
    assert "running" in text  # the first one is still active
    finish(sw, rec.workflow_for_task(sw.core, first["task_id"]).id)
    m = message(sw, "rerun it please")
    with tools.in_wake("user_message", m):
        again = payload(await tools.rerun_stack_review(args))
        before = counts(sw.core)
        retry = payload(await tools.rerun_stack_review(args))  # a retried wake
    assert again["review_id"] == first["review_id"] and again["started"]
    assert again["snapshot_id"] != first["snapshot_id"]
    assert again["task_id"] != first["task_id"]
    assert retry["snapshot_id"] == again["snapshot_id"]
    assert retry["note"] == ALREADY_CREATED
    assert counts(sw.core) == before
    assert [s.seq for s in srec.snapshots_of(sw.core, first["review_id"])] == [2, 1]
    wf = rec.workflow_for_task(sw.core, again["task_id"])
    assert admitted(sw, wf.id)["message_id"] == m
    no_foreign(json.dumps(again))


async def test_a_rerun_of_an_unknown_review_does_not_echo_the_id(sw, tools):
    with tools.in_wake("user_message", message(sw)):
        text = error_text(
            await tools.rerun_stack_review({"review_id": "sr_<b>evil</b>"})
        )
    assert "not_found" in text and "evil" not in text


async def test_one_message_reruns_one_review_only(sw, tools):
    with tools.in_wake("user_message", message(sw)):
        a = payload(await tools.create_stack_review({"pr_urls": URLS}))
    finish(sw, rec.workflow_for_task(sw.core, a["task_id"]).id)
    m = message(sw, "a second stack")
    with tools.in_wake("user_message", m):
        b = payload(await tools.create_stack_review({"pr_urls": URLS[:2]}))
        before = counts(sw.core)
        text = error_text(await tools.rerun_stack_review({"review_id": a["review_id"]}))
    assert "one stack review per user message" in text and b["review_id"] in text
    assert counts(sw.core) == before


# --- (3) the per-message duplicate guard -----------------------------------------


async def test_a_retried_wake_does_not_create_twice(sw, tools):
    m = message(sw)
    with tools.in_wake("user_message", m):
        first = payload(await tools.create_stack_review({"pr_urls": URLS}))
        before = counts(sw.core)
        again = payload(await tools.create_stack_review({"pr_urls": URLS}))
    assert again["review_id"] == first["review_id"]
    assert again["note"] == ALREADY_CREATED
    assert counts(sw.core) == before
    # A restart: a fresh OrchestratorTools has no memory, Core's events decide.
    fresh = OrchestratorTools(sw.manager, _noop, engine=sw.engine, wake=WakeContext())
    with fresh.in_wake("user_message", m):
        replay = payload(await fresh.create_stack_review({"pr_urls": URLS}))
    assert replay["review_id"] == first["review_id"]
    assert counts(sw.core) == before and len(sw.kicked) == 1


async def test_parallel_calls_in_one_turn_create_one_review(sw, tools):
    with tools.in_wake("user_message", message(sw)):
        results = await asyncio.gather(
            tools.create_stack_review({"pr_urls": URLS}),
            tools.create_stack_review({"pr_urls": URLS}),
        )
    ids = {payload(r)["review_id"] for r in results}
    assert len(ids) == 1
    assert counts(sw.core)["stack_reviews"] == 1 and len(sw.kicked) == 1


async def test_a_second_stack_from_one_message_is_refused(sw, tools):
    with tools.in_wake("user_message", message(sw)):
        first = payload(await tools.create_stack_review({"pr_urls": URLS}))
        before = counts(sw.core)
        text = error_text(await tools.create_stack_review({"pr_urls": URLS[:2]}))
    assert "one stack review per user message" in text
    assert first["review_id"] in text
    assert counts(sw.core) == before


# --- (4) refusals ----------------------------------------------------------------


async def test_a_wrong_order_is_refused_with_the_suggested_order(sw, tools):
    m = message(sw)
    before = counts(sw.core)
    with tools.in_wake("user_message", m):
        text = error_text(
            await tools.create_stack_review({"pr_urls": [url(12), url(11), url(13)]})
        )
    assert "wrong_order" in text and "suggested order: #11, #12, #13" in text
    no_foreign(text)  # the refusal's own reason names branches: not passed on
    assert counts(sw.core) == before
    # The user agrees in a new message; the retry with that order works.
    with tools.in_wake("user_message", message(sw, "yes, that order")):
        r = payload(await tools.create_stack_review({"pr_urls": URLS}))
    assert r["started"] and r["prs"] == [11, 12, 13]


async def test_the_same_message_may_retry_after_a_refusal(sw, tools):
    with tools.in_wake("user_message", message(sw)):
        error_text(
            await tools.create_stack_review({"pr_urls": [url(12), url(11), url(13)]})
        )
        r = payload(await tools.create_stack_review({"pr_urls": URLS}))
    assert r["started"]


@pytest.mark.parametrize(
    "items, kind",
    [
        (["https://evil.example/<img src=x>"], "bad_url"),
        (["https://github.com/someone/elsewhere/pull/3"], "not_registered"),
        ([url(11), "https://github.com/someone/elsewhere/pull/3"], "mixed_repos"),
    ],
)
async def test_refusals_name_the_kind_and_never_echo_the_input(sw, tools, items, kind):
    m = message(sw)
    before = counts(sw.core)
    with tools.in_wake("user_message", m):
        text = error_text(await tools.create_stack_review({"pr_urls": items}))
    assert f"({kind})" in text
    for leak in ("evil", "<img", "someone", "elsewhere"):
        assert leak not in text
    assert counts(sw.core) == before


@pytest.mark.parametrize(
    "args, needle",
    [
        ({}, "pr_urls"),
        ({"pr_urls": []}, "pr_urls"),
        ({"pr_urls": "x"}, "pr_urls"),
        ({"pr_urls": [1]}, "pr_urls"),
        ({"pr_urls": ["x"] * 21}, "pr_urls"),
        ({"pr_urls": ["x" * 2001]}, "pr_urls"),
        ({"pr_urls": URLS, "start": "yes"}, "start"),
        ({"pr_urls": URLS, "repo": 3}, "repo"),
        ({"pr_urls": URLS, "personas": "Stack Reviewer"}, "personas"),
        ({"pr_urls": URLS, "personas": {"build": "x"}}, "personas"),
        ({"review_id": 3}, "review_id"),
    ],
)
async def test_bad_arguments_are_error_results(sw, tools, args, needle):
    name = "rerun_stack_review" if "review_id" in args else "create_stack_review"
    with tools.in_wake("user_message", message(sw)):
        text = error_text(await getattr(tools, name)(args))
    assert needle in text
    assert "xxxxxxxxxx" not in text


# --- (6) personas --------------------------------------------------------------------


async def test_unknown_personas_list_the_stack_reviewers(sw, tools):
    m = message(sw)
    before = counts(sw.core)
    with tools.in_wake("user_message", m):
        text = error_text(
            await tools.create_stack_review(
                {"pr_urls": URLS, "personas": {"pr": "Nobody <b>here</b>"}}
            )
        )
        wrong = error_text(
            await tools.create_stack_review(
                {"pr_urls": URLS, "personas": {"stack": "Reviewer"}}
            )
        )
    assert "Stack Reviewer" in text and "Nobody" not in text and "<b>" not in text
    assert "personas.pr" in text
    assert "review_stack" in wrong and "Stack Reviewer" in wrong
    assert counts(sw.core) == before


async def test_named_personas_are_used(sw, tools):
    reviewer = next(
        p for p in persona_store.list_personas(sw.core) if p.name == "Stack Reviewer"
    )
    with tools.in_wake("user_message", message(sw)):
        r = payload(
            await tools.create_stack_review(
                {
                    "pr_urls": URLS,
                    "personas": {"pr": " stack reviewer ", "stack": "Stack Reviewer"},
                }
            )
        )
    rv = srec.get_review(sw.core, r["review_id"])
    assert rv.personas == {"pr": reviewer.id, "stack": reviewer.id}


async def test_no_engine_is_an_error(sw):
    t = OrchestratorTools(sw.manager, _noop, wake=WakeContext())
    with t.in_wake("user_message", message(sw)):
        assert "not running" in error_text(
            await t.create_stack_review({"pr_urls": URLS})
        )
        assert "not running" in error_text(
            await t.rerun_stack_review({"review_id": "sr_1"})
        )


# --- (7) tool list, policy and prompt ----------------------------------------------


def test_tool_list_policy_and_prompt_agree():
    names = tuple(name for name, _, _ in TOOL_SPECS)
    assert names == TOOL_NAMES
    # yolo mode, a deliberate change: propose_grant follows them.
    # P2 Task 5, a deliberate change: + watch_pr, pr_watch_status.
    # P2b Task 8, a deliberate change: + deliver_github_issue.
    # Orchestrator repo tools, a deliberate change: + sync_repo, github_read.
    # Orchestrator control, a deliberate change: + five control tools last.
    # config changes, a deliberate change: change_config too.
    # Orchestrator push_branch, a deliberate change: + push_branch last.
    # 031 Task 2, a deliberate change: + note, notebook_read last.
    # 031 Task 3, a deliberate change: + request_plan_approval, ask_operator.
    # 031 Task 4, a deliberate change: + open_task, linear_read.
    # 031 Task 5, a deliberate change: + open_pr, finish.
    # 031 Task 6, a deliberate change: + spawn_agent, message_agent, stop_agent.
    # 031 Task 7, a deliberate change: + wait_for.
    # fullaccess, a deliberate change: + five tools last.
    # 041, a deliberate change: + add_repo last.
    # 031 Task 14, a deliberate change: - deliver_github_issue, amend_delivery.
    # orchestrator first, a deliberate change: three more tools at the end
    # 050 Task 9, a deliberate change: + retry_task, resume_task, start_over_task
    # 049 Task 7, a deliberate change: + install_mcp, remove_mcp last
    # 034 Task 5, a deliberate change: + record_gate_result last
    # 052 Task 5, a deliberate change: + the three crew tools last
    # direct mode, a deliberate change: + waive_plan last
    # 032 Task 2, a deliberate change: + queue_study last
    # 088 T15, a deliberate change: + the three crew host tools last
    # 088 T17, a deliberate change: + the three crew view reads last
    # 091 Task 7, a deliberate change: + create_issue last
    assert names[-52:-50] == ("create_stack_review", "rerun_stack_review")
    # end 031 Task 7
    # end 031 Task 6
    # end 031 Task 5
    # end 031 Task 4
    # end 031 Task 3
    # end 031 Task 2
    text = " ".join(system_prompt([]).split())
    for name in ("create_stack_review", "rerun_stack_review"):
        assert orchestrator_allows(f"{MCP_PREFIX}{name}", {}, [])
        assert name in text.split("Rules:")[0]  # the tool list line
    assert "never reorder them yourself" in text
    assert "Switchboard never posts to GitHub" in text
    assert "plan, code, review; default code" in text  # review_stack is not offered
    specs = dict((n, s) for n, _, s in TOOL_SPECS)
    create = specs["create_stack_review"]
    assert create["required"] == ["pr_urls"] and create["additionalProperties"] is False
    assert set(create["properties"]) == {"pr_urls", "repo", "personas", "start"}
    assert create["properties"]["pr_urls"]["maxItems"] == 20
    assert create["properties"]["pr_urls"]["items"]["maxLength"] == 2000
    assert set(create["properties"]["personas"]["properties"]) == {"pr", "stack"}
    rerun = specs["rerun_stack_review"]
    assert rerun["required"] == ["review_id"] and set(rerun["properties"]) == {
        "review_id"
    }
    source = inspect.getsource(tools_module)
    for needle in (".conn", "execute(", "sqlite3", ".tx("):
        assert needle not in source


# --- (8) the status snapshot -------------------------------------------------------


def _packet(sw) -> dict:
    return {
        "id": "p1",
        "scope": "pr",
        "pr_number": 11,
        "prs": [],
        "commit": sw.head(11),
        "severity": "Critical",
        "file": "api.py",
        "line_start": 1,
        "line_end": 2,
        "evidence": "SECRET-EVIDENCE",
        "acceptance_criterion": "SECRET-CRITERION",
        "required_correction": "SECRET-CORRECTION",
        "required_tests": ["SECRET-TEST"],
        "summary_plain": "SECRET-SUMMARY",
    }


async def test_the_snapshot_lists_stack_reviews_not_as_deliveries(stack_world):
    sw = stack_world
    w = sw.w
    a = sw.admit(prs=(11,), first_step="review_pr")
    snap = status_snapshot(sw.core)
    assert "deliveries" not in snap  # 031 Task 14: Deliver's list went
    assert snap["stack_reviews_total"] == 1
    [entry] = snap["stack_reviews"]
    assert entry == {
        "id": a.review_id,
        "repo": "app",
        "slug": sw.SLUG,
        "numbers": [11],
        "status": "active",
        "freshness": "current",
        "findings": 0,
        "critical": 0,
    }
    await w.advance(a.wf_id)
    step = w.open_step(a.wf_id)
    await sw.review(step.id, packets=[_packet(sw)])
    assert rec.get_workflow(sw.core, a.wf_id).status == "completed"
    snap = status_snapshot(sw.core)
    [entry] = snap["stack_reviews"]
    assert (entry["status"], entry["findings"], entry["critical"]) == (
        "completed", 1, 1,
    )  # fmt: skip
    dumped = json.dumps(snap)
    assert "SECRET" not in dumped
    no_foreign(dumped)
    w.clock.tick(25 * 3600)
    snap = status_snapshot(sw.core)
    assert snap["stack_reviews"] == [] and snap["stack_reviews_total"] == 0


async def test_the_snapshot_keeps_only_the_latest_snapshot_of_a_review(stack_world):
    sw = stack_world
    a = sw.admit(prs=(11,), first_step="review_pr")
    with sw.core.tx():  # cancelled: neither active, waiting nor completed
        sw.core.conn.execute(
            "UPDATE workflows SET status = 'cancelled' WHERE id = ?", (a.wf_id,)
        )
    assert status_snapshot(sw.core)["stack_reviews"] == []


# 031 Task 14: test_a_delivery_is_still_listed went with Deliver (the
# snapshot lists no deliveries; a composed task is its own wake's).


# --- (9) no wakes for stack review steps --------------------------------------------


async def test_no_wakes_for_stack_step_runs_or_the_gate(stack_world):
    sw = stack_world
    w = sw.w
    o = Orchestrator(w.core, brain=None, warn_user=_noop, wake=WakeContext())  # type: ignore[arg-type]
    gated = sw.admit()  # .claude/settings.json in #13: the gate first
    await w.advance(gated.wf_id)
    q = w.question(gated.wf_id)
    assert q is not None and q.body["gate"] == "stack_config"
    assert o._describe("question", {"question_id": q.id}) is None
    a = sw.admit(prs=(11,), first_step="review_pr")
    await w.advance(a.wf_id)
    run = w.run_of(w.open_step(a.wf_id).id)
    assert run is not None and run.step_id is not None
    assert o._describe("run_idle", {"run_id": run.id}) is None
    await o.listener("run_idle", {"run_id": run.id})
    assert o.queue.empty()
