"""Workers' questions go to the orchestrator first (docs/superpowers/specs/
2026-10-28-questions-to-orchestrator-first.md).

Failure modes pinned here:
1. a manual run's decision or failure question reaches the operator (the
   Telegram filter, the inbox) while the orchestrator is up and has not
   escalated it; or is held while the orchestrator is off, so nobody sees it;
2. one of Core's own gates is held: the budget cap (money) or the
   agent-config Allow (`hook_config`); or a delivery step run's question
   (its engine owns it);
3. the orchestrator answers a held question it may not: a failure with
   `stop`, a second retry of the same task, a retry on a task Core started by
   itself, a decision without answers, or a decision with text; or an
   unmarked decision or failure at all;
4. a held question is never escalated: not at once while the orchestrator
   is down, not after `routine_answer_minutes`; or Core's escalation carries
   no why;
5. an escalation's why and recommendation are lost: not stored, not shown on
   Telegram;
6. a question's session lacks the read and fetch tools, or the tools refuse
   them in that wake; `escalate_question` runs without a why;
7. fetch_ref writes a branch (or any ref outside refs/switchboard/fetch/),
   takes an option-looking ref, or reports a SHA it did not fetch; gh_api
   reaches a repo that is not registered, or a path with `..`;
8. place_file writes outside `.switchboard/fetched/`, follows a planted
   symlink, or writes into another wake's agent;
9. the counts mix up who a question ended with.
"""

import asyncio
import json
import os
import subprocess

import pytest

from switchboard.channels import render
from switchboard.compose import fetch as compose_fetch
from switchboard.core.models import held_by_orchestrator, orchestrator_first
from switchboard.orchestrator import policy, repo_tools
from switchboard.workflow import routine
from tests import workflow_fixtures

world = workflow_fixtures.world


def _git(*args: str, cwd) -> str:
    return subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True, text=True
    ).stdout.strip()


async def _manual_run(w, *, started_by: str | None = None):
    task = w.core.create_task("manual task", "app")
    if started_by is not None:
        w.core.conn.execute(
            "UPDATE tasks SET started_by = ? WHERE id = ?", (started_by, task.id)
        )
    run = await w.manager.start_task(task.id)
    assert run is not None
    return run


def _up(w, up: bool = True) -> None:
    w.orchestrator_up = up
    w.manager.orchestrator_first = lambda: w.orchestrator_up


DECISION = {"questions": [{"question": "Which db?", "options": [{"label": "pg"}]}]}


# --- (1) (2) who holds it -------------------------------------------------------


async def test_a_manual_runs_decision_is_held_while_the_orchestrator_is_up(world):
    workflow_fixtures.routine_world(world)
    _up(world)
    run = await _manual_run(world)
    ask = world.claude.ask(run.id, "decision", DECISION)
    await world.routine_settle()
    q = world.core.pending_question_for(run.id)
    assert q.body["orchestrator_first"] is True
    assert held_by_orchestrator(q) and not render.operator_facing(q)
    from switchboard import inbox

    assert inbox._orchestrators(q)
    ask.cancel()


async def test_while_the_orchestrator_is_off_it_goes_to_the_operator(world):
    workflow_fixtures.routine_world(world)
    _up(world, False)
    run = await _manual_run(world)
    ask = world.claude.ask(run.id, "decision", DECISION)
    await world.routine_settle()
    q = world.core.pending_question_for(run.id)
    assert "orchestrator_first" not in q.body
    assert render.operator_facing(q)
    # no orchestrator wired at all (a daemon without one): as built
    world.manager.orchestrator_first = None
    assert world.manager._first(run.id, "decision", {}) == {}
    ask.cancel()


@pytest.mark.parametrize("error_kind", ["budget", "hook_config"])
def test_cores_own_gates_are_never_held(error_kind):
    body = {"error_kind": error_kind, "actions": ["stop"]}
    assert routine.mark_first("failure", body, up=True, step_run=False) == body


def test_step_runs_and_other_kinds_are_never_marked():
    assert routine.mark_first("decision", {}, up=True, step_run=True) == {}
    assert routine.mark_first("permission", {}, up=True, step_run=False) == {}
    assert routine.mark_first("decision", {}, up=True, step_run=False) == {
        "orchestrator_first": True
    }


async def test_a_step_runs_decision_stays_the_operators(world):
    workflow_fixtures.routine_world(world)
    _up(world)
    run = await world.start_step_run()
    ask = world.claude.ask(run.id, "decision", {"questions": []})
    await asyncio.sleep(0)
    q = world.core.pending_question_for(run.id)
    assert not orchestrator_first(q) and render.operator_facing(q)
    ask.cancel()


# --- (3) what the orchestrator may answer ---------------------------------------


async def test_the_orchestrator_answers_a_held_decision(world):
    workflow_fixtures.routine_world(world)
    _up(world)
    run = await _manual_run(world)
    ask = world.claude.ask(run.id, "decision", DECISION)
    await asyncio.sleep(0)
    q = world.core.pending_question_for(run.id)
    with pytest.raises(routine.NotRoutine, match="answers"):
        await routine.answer_first(world.manager, q.id, {"answers": {}})
    with pytest.raises(routine.NotRoutine, match="pass answers"):
        await routine.answer_routine(world.manager, q.id, "pg", by="orchestrator")
    answer = {"answers": {"Which db?": "pg"}}
    got = await routine.answer_first(world.manager, q.id, answer)
    assert got.answered_by == "orchestrator"
    assert (await ask)["answers"] == {"Which db?": "pg"}


async def test_an_unmarked_decision_stays_refused(world):
    workflow_fixtures.routine_world(world)
    _up(world, False)
    run = await _manual_run(world)
    ask = world.claude.ask(run.id, "decision", DECISION)
    await asyncio.sleep(0)
    q = world.core.pending_question_for(run.id)
    with pytest.raises(routine.NotRoutine, match="decision"):
        await world.manager.answer(
            q.id, {"answers": {"Which db?": "pg"}}, by="orchestrator", via="x"
        )
    ask.cancel()


async def _failure(w, run):
    w.manager.config.settings.auto_retry_crash = False
    await w.manager.failed(run.id, "crash", "boom")
    q = w.core.pending_question_for(run.id)
    assert q.kind == "failure" and q.body["orchestrator_first"] is True
    return q


async def test_the_orchestrator_retries_a_failure_once_and_never_stops_it(world):
    workflow_fixtures.routine_world(world)
    _up(world)
    run = await _manual_run(world, started_by="operator")
    q = await _failure(world, run)
    with pytest.raises(routine.NotRoutine, match="only retry"):
        await routine.answer_first(world.manager, q.id, {"action": "stop"})
    # Not around the check through RunManager.answer either.
    with pytest.raises(routine.NotRoutine):
        await world.manager.answer(q.id, {"action": "stop"}, by="orchestrator", via="x")
    got = await routine.answer_first(world.manager, q.id, {"action": "retry"})
    assert got.status == "answered" and got.answered_by == "orchestrator"
    second = world.core.list_runs()[-1]
    q2 = await _failure(world, second)
    with pytest.raises(routine.NotRoutine, match="already retried"):
        await routine.answer_first(world.manager, q2.id, {"action": "retry"})


async def test_a_task_core_started_is_never_retried_by_the_orchestrator(world):
    workflow_fixtures.routine_world(world)
    _up(world)
    run = await _manual_run(world, started_by="core")
    q = await _failure(world, run)
    with pytest.raises(routine.NotRoutine, match="started by Core"):
        await routine.answer_first(world.manager, q.id, {"action": "retry"})


# --- (4) (5) escalation ---------------------------------------------------------


async def test_held_questions_escalate_on_time_with_a_why(world):
    workflow_fixtures.routine_world(world)
    _up(world)
    run = await _manual_run(world)
    ask = world.claude.ask(run.id, "decision", DECISION)
    await asyncio.sleep(0)
    q = world.core.pending_question_for(run.id)
    minutes = world.config.settings.delivery.routine_answer_minutes
    assert await routine.escalate_overdue(
        world.manager, minutes=minutes, orchestrator_up=True
    ) == []
    world.clock.tick(minutes * 60 + 1)
    assert await routine.escalate_overdue(
        world.manager, minutes=minutes, orchestrator_up=True
    ) == [q.id]
    body = world.core.get_question(q.id).body
    assert body["why"] == routine.WHY_TIMEOUT.format(minutes=minutes)
    assert render.operator_facing(world.core.get_question(q.id))
    ask.cancel()


async def test_the_orchestrator_going_down_escalates_held_questions_at_once(world):
    router = workflow_fixtures.routine_world(world)
    _up(world)
    run = await _manual_run(world)
    ask = world.claude.ask(run.id, "decision", DECISION)
    await asyncio.sleep(0)
    world.orchestrator_up = False  # it went down after the question was marked
    q = world.core.pending_question_for(run.id)
    await router.listener("question", {"question_id": q.id})
    await world.routine_settle()
    body = world.core.get_question(q.id).body
    assert body["escalated"] is True and body["why"] == routine.WHY_DOWN
    ask.cancel()


async def test_an_escalation_keeps_its_why_and_recommendation(world):
    workflow_fixtures.routine_world(world)
    _up(world)
    run = await _manual_run(world, started_by="operator")
    q = await _failure(world, run)
    out = await routine.escalate_routine(
        world.manager, q.id, "The build needs a paid plan.", by="orchestrator",
        why="  it needs   money\nnow ", recommendation="Stop it; use the free tier.",
    )  # fmt: skip
    assert out.body["why"] == "it needs money now"
    assert out.body["recommendation"] == "Stop it; use the free tier."
    events = world.core.events_for("question", q.id)
    assert events[-1]["kind"] == "question.escalated"
    assert events[-1]["why"] == "it needs money now"
    task = world.core.get_task(world.core.get_run(q.run_id).task_id)
    text = render.render_question(out, world.core.get_run(q.run_id), task, "http://x").text
    assert "Why it reached you: it needs money now" in text
    assert "Recommended: Stop it; use the free tier." in text


# --- (6) the question's session -------------------------------------------------


def test_a_questions_session_gets_the_read_and_fetch_tools():
    shown = policy.session_tools(policy.ROUTINE_WAKE)
    for name in (
        "github_read", "github_prs", "linear_read", "fetch_ref", "gh_api",
        "place_file",
    ):  # fmt: skip
        assert name in shown
        assert name in policy.session_tools(policy.TASK_WAKE)
        assert name in policy.UNGATED_TOOLS
    # never the user's own tools
    for name in ("host_command", "sync_repo", "start_run", "send_to_run"):
        assert name not in shown


# --- (7) fetch_ref and gh_api ---------------------------------------------------


def test_fetch_spec_names_only_cores_own_refs():
    assert repo_tools.fetch_spec("#12") == (
        "refs/pull/12/head", "refs/switchboard/fetch/pr/12",
    )  # fmt: skip
    assert repo_tools.fetch_spec("pr:3")[1] == "refs/switchboard/fetch/pr/3"
    assert repo_tools.fetch_spec("feature/x") == (
        "refs/heads/feature/x", "refs/switchboard/fetch/branch/feature/x",
    )  # fmt: skip
    assert repo_tools.fetch_spec("tag:v1.0")[0] == "refs/tags/v1.0"
    for bad in ("--upload-pack=x", "a..b", "-x", "../main", "a b", "#0", ""):
        with pytest.raises(repo_tools.Refused):
            repo_tools.fetch_spec(bad)


async def test_fetch_ref_fetches_a_pr_head_and_moves_no_branch(world):
    s = world.config.settings
    s.gh_config_dir, s.gh_cli = world.gh_dir, world.github.gh
    sha = _git("rev-parse", "HEAD", cwd=world.bare)
    _git("update-ref", "refs/pull/7/head", sha, cwd=world.bare)
    clone = world.repo.path
    before = _git("for-each-ref", "refs/heads", cwd=clone)
    got = repo_tools.fetch_ref(world.config, "app", "#7")
    assert got["ref"] == "refs/switchboard/fetch/pr/7" and got["sha"] == sha
    assert _git("rev-parse", got["ref"], cwd=clone) == sha
    assert _git("for-each-ref", "refs/heads", cwd=clone) == before
    with pytest.raises(repo_tools.Refused, match="has no"):
        repo_tools.fetch_ref(world.config, "app", "#8")
    with pytest.raises(repo_tools.Refused, match="unknown repo"):
        repo_tools.fetch_ref(world.config, "nope", "#7")


def test_gh_api_reads_only_registered_repos(world):
    ok = repo_tools.gh_api_path(world.config, "/repos/octo/app/contents/a.md?ref=x")
    assert ok == "repos/octo/app/contents/a.md?ref=x"
    for bad in (
        "repos/evil/app/contents/x", "repos/octo/app/../../user", "user",
        "repos/octo/app/x --method=POST", "graphql",
        # review: gh reads a percent-encoded `..` and a full URL as given
        "repos/octo/app/%2e%2e/%2e%2e/user", "repos/octo/app/contents/a%2Fb",
        "repos/octo/app/x?u=https://evil.example/x", "repos/octo/app/a\\b",
    ):  # fmt: skip
        with pytest.raises(repo_tools.Refused):
            repo_tools.gh_api_path(world.config, bad)


# --- (8) place_file -------------------------------------------------------------

APP = {"task_repo": "app"}  # the asking agent's own task repo


def _committed_spec(world) -> str:
    clone = world.repo.path
    (clone / "docs").mkdir(exist_ok=True)
    (clone / "docs" / "spec.md").write_text("the spec\n")
    _git("add", ".", cwd=clone)
    who = ("-c", "user.name=t", "-c", "user.email=t@t")
    _git(*who, "commit", "-qm", "spec", cwd=clone)
    return _git("rev-parse", "HEAD", cwd=clone)


def test_place_file_never_writes_through_a_hard_link(world, tmp_path):
    sha = _committed_spec(world)
    outside = tmp_path / "outside.txt"
    outside.write_text("keep me\n")
    checkout = tmp_path / "agent"
    target = checkout / ".switchboard" / "fetched" / "docs"
    target.mkdir(parents=True)
    os.link(outside, target / "spec.md")  # a worker plants a hard link
    got = repo_tools.place_file(
        world.config, checkout, "app", sha, "docs/spec.md", **APP
    )
    assert outside.read_text() == "keep me\n"
    placed = checkout / got["path"]
    assert placed.read_text() == "the spec\n" and placed.stat().st_nlink == 1


def test_place_file_only_from_the_agents_own_repo(world, tmp_path):
    sha = _committed_spec(world)
    checkout = tmp_path / "agent"
    checkout.mkdir()
    with pytest.raises(repo_tools.Refused, match="its own repo"):
        repo_tools.place_file(
            world.config, checkout, "app", sha, "docs/spec.md", task_repo="web"
        )
    assert not (checkout / ".switchboard").exists()


def test_place_file_writes_under_fetched_only(world, tmp_path):
    clone = world.repo.path
    (clone / "docs").mkdir()
    (clone / "docs" / "spec.md").write_text("the spec\n")
    _git("add", ".", cwd=clone)
    who = ("-c", "user.name=t", "-c", "user.email=t@t")
    _git(*who, "commit", "-qm", "spec", cwd=clone)
    sha = _git("rev-parse", "HEAD", cwd=clone)
    checkout = tmp_path / "agent"
    checkout.mkdir()
    got = repo_tools.place_file(
        world.config, checkout, "app", sha, "docs/spec.md", **APP
    )
    assert got["path"] == ".switchboard/fetched/docs/spec.md"
    assert (checkout / got["path"]).read_text() == "the spec\n"
    for bad in ("../x", "/etc/passwd", "docs/../../x", ""):
        with pytest.raises(repo_tools.Refused):
            repo_tools.place_file(world.config, checkout, "app", sha, bad, **APP)
    with pytest.raises(repo_tools.Refused, match="not a file"):
        repo_tools.place_file(world.config, checkout, "app", sha, "docs", **APP)
    with pytest.raises(repo_tools.Refused, match="fetch_ref first"):
        repo_tools.place_file(
            world.config, checkout, "app", "refs/nope", "docs/spec.md", **APP
        )
    # a planted symlink is refused, never followed
    outside = tmp_path / "outside"
    outside.mkdir()
    other = tmp_path / "agent2"
    (other / ".switchboard").mkdir(parents=True)
    os.symlink(outside, other / ".switchboard" / "fetched")
    with pytest.raises(repo_tools.Refused, match="could not write"):
        repo_tools.place_file(world.config, other, "app", sha, "docs/spec.md", **APP)
    assert list(outside.iterdir()) == []


# --- item 3: what an agent's checkout fetches -----------------------------------


def test_the_fetch_list_takes_the_target_and_same_repo_links():
    brief = (
        "See https://github.com/octo/app/pull/4643 and "
        "https://github.com/octo/app/tree/feature/spec, not "
        "https://github.com/evil/app/pull/1; again https://github.com/Octo/App/pull/4643"
    )
    target = {"pr_number": 12, "branch": "fix/x"}
    assert compose_fetch.wanted("octo/app", target, brief) == [
        "pr:12", "branch:fix/x", "pr:4643", "branch:feature/spec",
    ]  # fmt: skip
    many = " ".join(f"https://github.com/octo/app/pull/{n}" for n in range(1, 20))
    assert len(compose_fetch.wanted("octo/app", None, many)) == compose_fetch.MAX_REFS


# --- (9) the counts -------------------------------------------------------------


async def test_the_counts_say_who_each_question_ended_with(world):
    workflow_fixtures.routine_world(world)
    _up(world)
    run = await _manual_run(world)
    ask = world.claude.ask(run.id, "decision", DECISION)
    await asyncio.sleep(0)
    q = world.core.pending_question_for(run.id)
    assert routine.routing_counts(world.core)["reached_operator"] == 0  # held
    await routine.answer_first(world.manager, q.id, {"answers": {"Which db?": "pg"}})
    await ask
    ask2 = world.claude.ask(run.id, "routine", {"question": "where?"})
    await asyncio.sleep(0)
    q2 = world.core.pending_question_for(run.id)
    await routine.escalate_routine(
        world.manager, q2.id, "n", by="orchestrator", why="w", recommendation="r"
    )
    got = routine.routing_counts(world.core)
    assert got["orchestrator_answered"] == 1 and got["reached_operator"] == 1
    assert got["escalated"] == 1
    assert got["by_kind"]["decision"] == {"orchestrator": 1, "operator": 0}
    assert got["by_kind"]["routine"] == {"orchestrator": 0, "operator": 1}
    json.dumps(got)
    ask2.cancel()
