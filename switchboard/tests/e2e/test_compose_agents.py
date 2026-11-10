"""031 Task 6: `spawn_agent`, `message_agent`, `stop_agent`: agents bounded by
the task's ceiling, with no agent cap (Review Focus 3 and 7, B-R7, B-R8,
B-R9, B-R24, F8, F9, F11).

Failure modes, written down before the code:
1. a child spec that falls back to persona defaults (tools, plugins,
   skills, instructions, MCP pins of a seeded persona);
2. a research agent with a checkout or Bash, or one that can read the repo;
3. a build agent whose `PairContext.task_id` is the child's, not the
   parent's (its gh calls would be pinned to the wrong PR);
4. an agent with connectors, `done`, `linear_comment` or `request_agent`;
5. a read or research agent without `send_to_peer`;
6. an account the task may not use (unknown, the other provider's,
   switched off);
7. a Codex builder with network;
8. a spawn refused for a count;
9. a run above `max_concurrent_runs` or an account's `max_runs`;
10. a queued agent that cannot be stopped;
11. an agent that raises a permission question (Claude's ask, Codex's
    approval);
12. a message lost while its agent is queued;
13. a summary that is not fenced, or that wakes the orchestrator;
14. a turn that ends with no summary re-posting an earlier turn's;
15. a message to an agent whose session is opening refused or lost (or
    delivered twice);
16. a start that fails leaving a live agent, an open child, a workspace or
    a run behind;
17. git run on the daemon's event loop by a spawn, or at all by a spec of
    an agent whose start commit is stored.

031 Task 6 fix (found by Task 11's invariant world), also before the code:
18. a message to an idle agent starts its turn with no free run slot or with
    its account at max_runs (an idle run holds no slot, so another agent
    took it); a held message is lost (at a restart too, or when its send
    fails), marked sent before its run took it, sent out of turn while there
    is still no room, or sent at all once its agent is stopped; an agent
    left `running` on an idle run by a failed send. Delivery is at least
    once: a daemon that stops between the hand-over and the mark sends it
    again after the restart (correction vd_b4bdc4bdac08/p1).

builders decide (spec 2026-11-02-builders-decide-routine-questions), before
the code:
19. a build agent's first prompt that does not say which choices are its own
    (tests it cannot run, test fallout, findings outside the brief, repo
    conventions), or that lets it ask without a recommendation.

`test_compose_agents` runs every scenario in one world and writes
`compose_agents.e2e.json`; the other tests run one scenario each (the
capacity one in its own world), so a failure names its scenario.
"""

import asyncio
import contextlib
import json
import os  # 031 Task 10
import threading
import traceback
from collections.abc import Iterator
from typing import Any

import pytest

from switchboard.compose import agents as compose_agents
from switchboard.compose import records
from switchboard.core import worktrees
from switchboard.egress import render
from switchboard.runtimes import policy, worker_tools
from switchboard.runtimes.codex import APPROVAL_YOLO, approval_for
from switchboard.runtimes.tool_profiles import (
    COMPOSE_BUILD_TOOLS,  # 031 Task 10
    COMPOSE_RESEARCH_TOOLS,
    READ_ONLY_TOOLS,
)
from switchboard.workflow import control
from tests.e2e.compose_harness import (
    ComposeWorld,
    captured_spec,
    codex_probe,
    served_worker_tools,
)

COUNTED = ("tasks", "compose_agents", "runs")


@pytest.fixture
def w(tmp_path, monkeypatch):
    world = ComposeWorld(tmp_path, monkeypatch)
    world.start()
    yield world
    world.stop()


@pytest.fixture
def w_capacity(tmp_path, monkeypatch):
    world = ComposeWorld(tmp_path, monkeypatch)
    world.config_capacity(
        max_concurrent_runs=64,
        accounts={"claude": [("c1", 2), ("c2", 2)], "codex": [("x1", 62)]},
    )
    world.start()
    yield world
    world.stop()


def counts(w: ComposeWorld) -> dict[str, int]:
    return {t: w.rows(f"SELECT COUNT(*) AS n FROM {t}")[0]["n"] for t in COUNTED}


def model_hosts(w: ComposeWorld) -> tuple[str, ...]:
    return tuple(sorted(render.model_hosts(w.config)))


# --- 1. the ceiling (Review Focus 3) ----------------------------------------------


def _build_claude(w, s, t, a) -> bool:
    # 031 Task 10 (operator ruling R-A, 2026-10-22): no web tools, no
    # author hosts (github.com, api.linear.app) and no GitHub login; the
    # author's guards and the parent's PairContext stay
    helpers = [
        s.claude_env.get(f"GIT_CONFIG_VALUE_{i}", "")
        for i in range(int(s.claude_env.get("GIT_CONFIG_COUNT") or 0))
    ]
    return (
        s.pair_role == "author"
        and s.pair.task_id == t
        and s.cwd_branch == f"sb/{a}"
        and s.connectors == ()
        and s.compose.can_publish is False
        and s.compose_child
        and s.tools == COMPOSE_BUILD_TOOLS
        and not s.claude_env.get("GH_CONFIG_DIR")  # blanked, never the login
        and not any("gh auth" in h for h in helpers)
        and s.network_hosts == model_hosts(w)
    )
    # end 031 Task 10


def _build_codex(w, s, t, a) -> bool:
    return (
        s.codex_sandbox["type"] == "workspaceWrite"
        and s.codex_sandbox["networkAccess"] is False
        and s.compose.can_publish is False
        and s.cwd_branch == f"sb/{a}"
        and s.pair_role is None
    )


def _review_codex(w, s, t, a) -> bool:
    return (
        s.pair_role == "reviewer"
        and s.codex_sandbox["writableRoots"] == [str(s.cwd)]
        and s.codex_sandbox["networkAccess"] is False
        and s.cwd_branch == "HEAD"  # a detached checkout
        and s.cwd_kind == "checkout"
    )


def _read_claude(w, s, t, a) -> bool:
    return (
        s.tools == READ_ONLY_TOOLS
        and s.network_hosts == model_hosts(w)
        and s.capability == "read_only"
        and s.cwd_kind == "checkout"
        and s.pair is None
    )


def _research_claude(w, s, t, a) -> bool:
    return (
        s.cwd_kind == "scratch"
        and "Bash" not in s.tools
        and s.tools == COMPOSE_RESEARCH_TOOLS
        and not s.repo_paths_readable
        and s.cwd_branch is None
        and s.compose.network is True
        # 031 Task 10: no checkout, so no read-only git pin; the CLI's own
        # git still reads no global or system config
        and s.claude_env.get("GIT_CONFIG_GLOBAL") == os.devnull
        and s.claude_env.get("GIT_CONFIG_NOSYSTEM") == "1"
        # end 031 Task 10
    )


def _review_claude(w, s, t, a) -> bool:
    return (
        s.tools == READ_ONLY_TOOLS
        and s.pair_role is None
        and s.capability == "read_only"
        and s.cwd_kind == "checkout"
        and s.cwd_branch == "HEAD"
        and s.network_hosts == model_hosts(w)
    )


def _read_codex(w, s, t, a) -> bool:
    return (
        s.codex_sandbox == {"type": "readOnly", "networkAccess": False}
        and s.pair_role is None
        and s.cwd_kind == "checkout"
        and s.cwd_branch == "HEAD"
    )


CEILING = [
    ("build", "claude", _build_claude),
    ("build", "codex", _build_codex),
    ("review", "codex", _review_codex),
    ("read", "claude", _read_claude),
    ("research", "claude", _research_claude),
    # beyond the plan's five: the other two of B-R7's table
    ("review", "claude", _review_claude),
    ("read", "codex", _read_codex),
]


@contextlib.contextmanager
def git_calls(w: ComposeWorld, *, only_ceiling: bool = True) -> Iterator[list[bool]]:
    """Every git read (worktrees._quiet, worktrees.branch_head) made while
    active, from compose/ceiling.py (`only_ceiling`) or from anywhere: True
    when it ran on the daemon's event-loop thread."""
    loop_thread = w.call(threading.get_ident)
    seen: list[bool] = []

    def wrap(real: Any) -> Any:
        def call(*args: Any, **kwargs: Any) -> Any:
            stack = traceback.extract_stack()
            if not only_ceiling or any(
                f.filename.endswith("compose/ceiling.py") for f in stack
            ):
                seen.append(threading.get_ident() == loop_thread)
            return real(*args, **kwargs)

        return call

    with pytest.MonkeyPatch.context() as m:
        m.setattr(worktrees, "_quiet", wrap(worktrees._quiet))
        m.setattr(worktrees, "branch_head", wrap(worktrees.branch_head))
        yield seen


def ceiling_facts(w: ComposeWorld, t: str, cap: str, rt: str) -> dict[str, Any]:
    with git_calls(w) as spawn_git:
        a = w.spawn(t, cap, rt)
    # failure mode 17: the spawn's git ran off the loop; the spec runs none
    assert not any(spawn_git), spawn_git
    assert bool(spawn_git) == (cap != "research")
    run = w.call(w.core.get_run, w.agent(a).run_id)
    with git_calls(w, only_ceiling=False) as spec_git:
        w.call(w.manager._spec, run)
    assert spec_git == [], spec_git
    s = captured_spec(w, a)
    check = dict((c, f) for c, r, f in CEILING if r == rt)[cap]
    assert check(w, s, t, a), {k: getattr(s, k) for k in (
        "pair_role", "tools", "cwd_branch", "codex_sandbox", "network_hosts",
        "repo_paths_readable", "cwd_kind", "capability")}  # fmt: skip
    # nothing of a persona (failure mode 1)
    assert (s.instructions, s.skills, s.plugins, s.mcp_pins) == ("", (), (), None)
    assert s.compose.connectors == () and s.connectors == ()
    assert not (s.helper_tool or s.routine_tool or s.helper)
    stopped = w.tool_call("stop_agent", {"agent_id": a})  # frees its account
    assert not stopped["is_error"], stopped
    return {
        "capability": cap,
        "runtime": rt,
        "pair_role": s.pair_role,
        "pair_task_is_parent": s.pair is not None and s.pair.task_id == t,
        "tools": list(s.tools),
        "cwd_kind": s.cwd_kind,
        "cwd_on_own_branch": s.cwd_branch == f"sb/{a}",
        "codex_sandbox": {
            k: v for k, v in s.codex_sandbox.items() if k in ("type", "networkAccess")
        },
        "network_hosts_are_model_hosts": s.network_hosts == model_hosts(w),
        "repo_paths_readable": s.repo_paths_readable,
        "can_publish": s.compose.can_publish,
        "network": s.compose.network,
        "connectors": list(s.connectors),
        "compose_child": s.compose_child,
    }


# 035: ids from the capability and runtime only: a function's repr carries
# its address, and xdist needs every worker to collect the same ids.
@pytest.mark.parametrize(
    "cap,rt,check", CEILING, ids=[f"{cap}-{rt}" for cap, rt, _ in CEILING]
)
def test_spawned_agents_never_exceed_the_ceiling(w, cap, rt, check):
    t = w.open_composed("Add login", "goal")
    ceiling_facts(w, t, cap, rt)


# --- 2. the agents' tools follow B-R8 (F9) ------------------------------------------

TOOLS = [
    ("build", "claude", {"send_to_peer"}),
    ("read", "claude", {"send_to_peer"}),
    ("research", "claude", {"send_to_peer"}),
    ("review", "codex", {"send_to_peer", "verdict"}),
    ("build", "codex", {"send_to_peer"}),
]
NEVER = {"done", "linear_comment", "linear_read", "request_agent", "ask_orchestrator"}


def tool_facts(w: ComposeWorld, t: str, cap: str, rt: str, tools: set[str]) -> dict:
    a = w.spawn(t, cap, rt)
    served = served_worker_tools(w, a)
    assert served == tools, served
    assert not served & NEVER
    assert set(worker_tools.compose_tools_for(cap)) == tools
    w.tool_call("stop_agent", {"agent_id": a})  # frees its account
    return {"capability": cap, "runtime": rt, "served": sorted(served)}


@pytest.mark.parametrize(  # 035: a set's order changes with the hash seed
    "cap,rt,tools",
    TOOLS,
    ids=[f"{cap}-{rt}-{'+'.join(sorted(t))}" for cap, rt, t in TOOLS],
)
def test_agent_tools_follow_b_r8(w, cap, rt, tools):
    t = w.open_composed("Add login", "g")
    tool_facts(w, t, cap, rt, tools)


# --- 3. no agent cap; capacity and accounts still bound runs (Review Focus 7) -------

READ = {"brief": "read the login", "runtime": "codex",
        "capability": "read"}  # fmt: skip


def test_no_agent_cap_capacity_and_accounts_still_bound_runs(w_capacity):
    w = w_capacity
    t, other = w.open_composed("Big", "g"), w.open_composed("Small", "g")
    for i in range(70):
        got = w.spawn_raw(t, "read", "codex" if i % 10 else "claude")
        assert not got["is_error"], got
    w.settle()
    late = w.spawn(other, "read", "claude")
    s = w.run_counts()
    assert s.live <= 64 and s.per_account.get("x1", 0) <= 62
    assert s.per_account["c1"] <= 2 and s.per_account["c2"] <= 2
    assert s.queued == 70 + 1 - s.live, s
    assert w.agent_state(late) == "queued"
    assert w.agent(late).run_id is None  # F8: addressable while queued
    stop = w.brain_task_wake(other, calls=[("stop_agent", {"agent_id": late})])
    assert not stop["is_error"], stop
    assert w.agent_state(late) == "stopped" and w.task(late)["status"] == "cancelled"
    queued_before = s.queued - 1
    w.finish_runs(n=s.live)
    after = w.run_counts()
    assert after.queued == 0 and after.live == queued_before, after
    for rt in ("claude", "codex"):  # FIFO per runtime (pump_queue)
        started, spawned = w.started_order(rt), w.spawn_order(rt)
        spawned = [a for a in spawned if a != late]
        assert started == spawned[: len(started)], rt
    storm = w.brain_task_wake(
        t, calls=[("spawn_agent", {**READ, "task": t})] * 200, seconds=120
    )
    calls = w.brain_calls[-200:]
    assert not storm["is_error"] and not any(r["is_error"] for r in calls)
    final = w.run_counts()
    assert final.live <= 64 and final.per_account.get("x1", 0) <= 62
    assert final.queued == 200 - (final.live - after.live), final
    w.record(
        "3 no agent cap: slots and max_runs bound the runs, the rest queue",
        spawned=71,
        live=s.live,
        queued=s.queued,
        per_account=dict(sorted(s.per_account.items())),
        late=w.agent_state(late),
        stopped_result=stop["result"],
        after_finish={"live": after.live, "queued": after.queued},
        order_ok=True,
        storm={"calls": 200, "errors": 0, "live": final.live, "queued": final.queued},
    )
    w.write_artifact("compose_agents_capacity")


# --- 4. agents never ask the operator (F11) -------------------------------------------


def never_ask_facts(w: ComposeWorld, t: str) -> dict:
    out = []
    for cap, rt in (("read", "claude"), ("research", "claude"), ("build", "codex")):
        ag = w.spawn(t, cap, rt)
        got = w.agents.request_permission(ag, "Bash(curl example.com)")
        assert got["decision"] == "deny", got
        spec = w.agents.agent_spec(ag)
        if rt == "claude":
            asked = w.agents.request_permission(ag, "AskUserQuestion(which?)")
            assert asked["decision"] == "deny", asked
            assert asked["message"] == policy.DENY_COMPOSE_ASK
            # policy.decide never says ask for a composed child
            for tool, tool_input in (
                ("Bash", {"command": "curl example.com"}),
                ("Bash", {"command": "rm -rf build"}),
                ("Write", {"file_path": "/etc/hosts", "content": "x"}),
                ("Read", {"file_path": "/etc/hosts"}),
                ("WebFetch", {"url": "https://example.com"}),
            ):
                d = policy.decide(
                    tool, tool_input, spec.cwd, spec.auto_allow_commands,
                    spec.capability, allowed_tools=spec.tools, pair=spec.pair,
                    compose_child=True,
                )  # fmt: skip
                assert d.kind != "ask", (cap, tool, d)
        else:
            assert approval_for(spec) == APPROVAL_YOLO
            probe = codex_probe(
                w, ag,
                [{"request": "item/commandExecution/requestApproval", "name": "ap",
                  "params": {"itemId": "c1", "command": "curl example.com"}}],
            )  # fmt: skip
            assert probe.questions == [], probe.questions
            assert probe.replies["ap"]["result"]["decision"] == "decline"
            assert probe.turn["approvalPolicy"] == APPROVAL_YOLO
        out.append({"capability": cap, "runtime": rt, "decision": got["decision"],
                    "message": got["message"]})  # fmt: skip
    asked = [i for i in w.interrupts() if i["event_kind"] == "permission.asked"]
    assert asked == []
    questions = w.rows("SELECT id FROM questions")
    assert questions == [], questions
    lines = [e["text"] for e in entries(w, t) if "asked the operator" in e["text"]]
    assert lines, "no Core line for the refused ask"
    return {"requests": out, "permission_asked": len(asked), "core_lines": lines}


def test_composed_agents_never_ask_the_operator(w):
    t = w.open_composed("Add login", "g")
    never_ask_facts(w, t)


# builders decide: the agent's first prompt says what it decides itself
def test_a_build_agents_prompt_says_to_decide_routine_choices(w):
    fake = w.fake("claude")
    t = w.open_composed("Add login", "g")
    ag = w.spawn(t, "build", "claude")
    w.settle()
    prompt = next(p for s, p in fake.started if s.run_id == w.agent(ag).run_id)
    assert compose_agents.DECIDE in prompt, prompt
    text = " ".join(prompt.split())
    for phrase in (
        "Decide routine choices yourself",
        "tests you cannot run",
        "test fallout from a change the brief asks for",
        "findings outside the brief",
        "record each under Decisions in your report",
        "Ask the orchestrator only for scope, risk, money or taste",
        "with your recommendation and what you will do meanwhile",
    ):
        assert phrase in text, phrase


# end builders decide


# --- 5. message_agent, interrupt, a queued agent's postscript, PAUSED ---------------


def message_facts(w: ComposeWorld, t: str) -> dict:
    fake = w.fake("claude")
    a = w.spawn(t, "read", "claude")
    run_id = w.agent(a).run_id
    got = w.tool_call("message_agent", {"agent_id": a, "text": "Use the session table"})
    assert not got["is_error"], got
    sent = [x for x in fake.sent if x[0] == run_id]
    assert sent[-1][2] == "queue"
    assert sent[-1][1].startswith("<<<DATA orchestrator_note")
    assert "Use the session table" in sent[-1][1]
    sources = [e["source"] for e in w.run_events(run_id, "run.turn_source")]
    assert sources[-1] == "orchestrator"
    hard = w.tool_call(
        "message_agent",
        {"agent_id": a, "text": "Stop: wrong file", "mode": "interrupt"},
    )
    assert not hard["is_error"], hard
    assert fake.interrupted[-1] == run_id
    # 059 agents unblock, a deliberate change: interrupted once, then queued
    # (a second interrupt timed out and the run crashed)
    assert [x[2] for x in fake.sent if x[0] == run_id][-1] == "queue"
    bad = w.tool_call("message_agent", {"agent_id": a, "text": "x", "mode": "now"})
    assert bad["is_error"], bad
    # a queued agent (both claude accounts busy): the text waits for its run
    b = w.spawn(t, "read", "claude")
    q = w.spawn(t, "read", "claude")
    assert w.agent_state(q) == "queued"
    note = w.tool_call("message_agent", {"agent_id": q, "text": "Read docs/auth.md"})
    assert not note["is_error"], note
    stopped = w.tool_call("stop_agent", {"agent_id": b})
    assert not stopped["is_error"], stopped
    w.call(w.manager.pump_queue)
    w.settle()
    assert w.agent_state(q) == "running"
    prompt = next(p for s, p in fake.started if s.run_id == w.agent(q).run_id)
    assert "<<<DATA orchestrator_brief" in prompt
    tail = prompt.split("<<<DATA orchestrator_note", 1)
    assert len(tail) == 2 and "Read docs/auth.md" in tail[1], prompt
    # a stopped agent hears nothing more
    again = w.tool_call("message_agent", {"agent_id": b, "text": "x"})
    assert again["is_error"] and "has stopped" in again["result"], again
    twice = w.tool_call("stop_agent", {"agent_id": b})
    assert not twice["is_error"], twice
    # paused (as Task 7's pause will write it): spawns are refused
    wf_id = w.call(records.get, w.core, t).workflow_id
    w.call(w.core.set_kv, control.PAUSE_KV + wf_id, json.dumps({"by": "operator"}))
    before = counts(w)
    paused = w.spawn_raw(t, "read", "claude")
    assert paused["is_error"], paused
    assert paused["result"] == compose_agents.PAUSED.format(id=t)
    assert counts(w) == before
    w.call(w.core.set_kv, control.PAUSE_KV + wf_id, None)
    return {
        "queued_message": {
            "mode": sent[-1][2],
            "fenced": "orchestrator_note",
            "source": sources[-1],
        },
        "interrupt": {"interrupted": True, "mode": "interrupt"},
        "bad_mode": bad["result"],
        "postscript_in_first_prompt": True,
        "stopped_message": again["result"],
        "stop_twice": twice["result"],
        "paused": paused["result"],
        "states": {
            "a": w.agent_state(a),
            "b": w.agent_state(b),
            "q": w.agent_state(q),
        },
    }


def test_message_agent_interrupt_mode_and_paused_spawn(w):
    t = w.open_composed("Add login", "g")
    message_facts(w, t)


# --- 6. refusals write nothing --------------------------------------------------------


def refusal_facts(w: ComposeWorld) -> list[dict]:
    t = w.open_composed("Add login", "g")
    from switchboard.core import account_state as st

    w.call(st.set_disabled, w.core, "claude-b", True, "off for the test")
    claude = dict(capability="read", runtime="claude")
    rows = [
        ("research on codex", dict(capability="research", runtime="codex")),
        ("unknown capability", dict(capability="deploy", runtime="claude")),
        ("unknown runtime", dict(capability="read", runtime="gemini")),
        ("unknown account", dict(claude, account="nope")),
        ("other provider", dict(claude, account="codex-a")),
        ("disabled account", dict(claude, account="claude-b")),
        ("empty brief", dict(capability="read", runtime="claude", brief="  \n\t")),
        ("long brief", dict(capability="read", runtime="claude",
                            brief="x" * (compose_agents.BRIEF_MAX + 1))),
        ("bad checkout_ref", dict(capability="read", runtime="claude",
                                  checkout_ref="no-such-branch")),
    ]  # fmt: skip
    out = []
    for name, kw in rows:
        before = counts(w)
        cap, rt = kw.pop("capability"), kw.pop("runtime")
        got = w.spawn_raw(t, cap, rt, **kw)
        assert got["is_error"], (name, got)
        assert counts(w) == before, name
        out.append({"case": name, "refused": got["result"]})
    w.call(st.set_disabled, w.core, "claude-b", False)
    done = w.brain_user_wake(
        f"cancel {t}", calls=[("finish", {"task": t, "outcome": "cancelled"})]
    )
    assert not done["is_error"], done
    before = counts(w)
    got = w.spawn_raw(t, "read", "claude")
    assert got["is_error"] and counts(w) == before, got
    out.append({"case": "finished task", "refused": got["result"]})
    return out


def test_research_on_codex_and_bad_account_refused(w):
    got = {r["case"]: r["refused"] for r in refusal_facts(w)}
    assert got["research on codex"] == "research agents run on claude"
    assert "cannot run this task" in got["unknown account"]
    assert "cannot run this task" in got["other provider"]
    assert "cannot run this task" in got["disabled account"]
    assert "is finished" in got["finished task"]


# --- 7. reports land fenced in the notebook and wake nothing (B-R9) -----------------


def entries(w: ComposeWorld, t: str) -> list[dict]:
    return w.rows(
        "SELECT seq, kind, author, agent_id, text FROM notebook_entries"
        " WHERE task_id = ? ORDER BY seq",
        t,
    )


def report_facts(w: ComposeWorld, t: str) -> dict:
    a = w.spawn(t, "build", "claude")
    wakes = len(w.brain_wakes())
    told = w.agents.report(a, "done: 3 files changed")
    assert told == "reported to the orchestrator"
    nb = w.notebook(t)
    assert "<<<DATA agent_summary" in nb and "done: 3 files changed" in nb
    long = w.agents.report(a, "y" * 3000)
    assert long == "reported to the orchestrator"
    summary = [e for e in entries(w, t) if e["kind"] == "summary"][-1]
    assert len(summary["text"]) == 1000
    r = w.spawn(t, "review", "codex")
    verdict = w.agents.verdict(r, "changes", "the login test is missing")
    assert verdict == "reported to the orchestrator", verdict
    lines = [e["text"] for e in entries(w, t)]
    assert f"{r} review: changes" in lines
    assert "the login test is missing" in w.notebook(t)
    # a reviewer verdict only (B-R8), and only the agent's own tools
    wrong = w.agents.verdict(r, "ready_for_review")
    assert wrong.startswith("invalid verdict call"), wrong
    refused = w.call(w.manager.pair_tool, w.agent(a).run_id, "verdict",
                     {"kind": "approve", "text": ""})  # fmt: skip
    assert "not available" in refused, refused
    # the turn ends: idle, its summary in the notebook, no wake
    w.call(w.manager.turn_finished, w.agent(a).run_id, "Built the login form.")
    w.settle()
    assert w.agent_state(a) == "idle"
    assert "Built the login form." in w.notebook(t)
    assert len(w.brain_wakes()) == wakes
    return {
        "told": told,
        "summary_chars": len(summary["text"]),
        "verdict_line": f"{r} review: changes",
        "wrong_verdict": wrong,
        "not_served": refused,
        "idle_state": w.agent_state(a),
        "wakes": len(w.brain_wakes()) - wakes,
        "notebook_kinds": [(e["kind"], e["author"]) for e in entries(w, t)],
    }


def test_send_to_peer_lands_fenced_in_the_notebook_and_wakes_nothing(w):
    t = w.open_composed("Add login", "g")
    report_facts(w, t)


# --- 9. a turn's own summary only (an interrupted turn writes none) ----------------


def idle_facts(w: ComposeWorld, t: str) -> dict:
    a = w.spawn(t, "read", "claude")
    run_id = w.agent(a).run_id
    wakes = len(w.brain_wakes())
    w.call(w.manager.turn_finished, run_id, "A")
    assert w.agents.report(a, "B") == "reported to the orchestrator"
    again = w.tool_call(
        "message_agent", {"agent_id": a, "text": "carry on", "mode": "interrupt"}
    )
    assert not again["is_error"], again
    w.call(w.manager.turn_finished, run_id, "")  # the interrupted turn
    w.settle()
    summaries = [
        e["text"]
        for e in entries(w, t)
        if e["kind"] == "summary" and e["agent_id"] == a
    ]
    assert summaries == ["A", "B"], summaries
    assert w.agent_state(a) == "idle"
    assert len(w.brain_wakes()) == wakes
    w.tool_call("stop_agent", {"agent_id": a})
    return {"summaries": summaries, "state": "idle", "wakes": 0}


def test_an_empty_turn_writes_no_earlier_summary(w):
    t = w.open_composed("Add login", "g")
    idle_facts(w, t)


# --- 10. a message while the agent's session opens is held, not refused ------------


def opening_message_facts(w: ComposeWorld, t: str) -> dict:
    fake = w.fake("claude")
    tools = w.brain.tools
    real = fake.start
    note = "Read docs/auth.md first"
    args = {"task": t, "brief": "read the login", "runtime": "claude",
            "capability": "read"}  # fmt: skip

    async def go() -> tuple[str, bool, dict, dict]:
        gate, reached = asyncio.Event(), asyncio.Event()

        async def blocked(spec: Any, prompt: str) -> None:
            reached.set()
            await gate.wait()
            await real(spec, prompt)

        fake.start = blocked  # the session is opening until the gate opens
        try:
            with tools.in_wake("user_message"):
                spawning = asyncio.create_task(tools.spawn_agent(args))
                await asyncio.wait_for(reached.wait(), 10)
                row = w.core.conn.execute(
                    "SELECT agent_id, run_id FROM compose_agents WHERE task_id = ?"
                    " ORDER BY ordinal DESC LIMIT 1",
                    (t,),
                ).fetchone()
                opening = w.manager.agent_run_opening(row["run_id"])
                sent = await tools.message_agent({"agent_id": row["agent_id"],
                                                  "text": note})  # fmt: skip
                gate.set()
                spawned = await spawning
        finally:
            fake.start = real
        return row["agent_id"], opening, sent, spawned

    a, opening, sent, spawned = w.call(go)
    w.settle()
    assert opening, "the run was not opening when the message came"
    assert not sent.get("is_error"), sent
    assert not spawned.get("is_error"), spawned
    run_id = w.agent(a).run_id
    prompt = next(p for s, p in fake.started if s.run_id == run_id)
    messages = [x for x in fake.sent if x[0] == run_id]
    copies = prompt.count(note) + sum(x[1].count(note) for x in messages)
    assert copies == 1, (prompt, messages)
    assert note not in prompt  # it came after the prompt went out
    [(_, text, mode)] = messages
    assert text.startswith("<<<DATA orchestrator_note") and mode == "queue"
    sources = [e["source"] for e in w.run_events(run_id, "run.turn_source")]
    assert sources == ["orchestrator"], sources
    w.tool_call("stop_agent", {"agent_id": a})
    result = json.loads(sent["content"][0]["text"])
    return {"held": True, "copies": copies, "fenced": "orchestrator_note",
            "source": sources[-1], "result": result}  # fmt: skip


def test_a_message_while_the_session_opens_is_held(w):
    t = w.open_composed("Add login", "g")
    opening_message_facts(w, t)


# --- 11. a start that fails ends the agent cleanly -----------------------------------


def start_failure_facts(w: ComposeWorld, t: str) -> dict:
    before = w.rows("SELECT id FROM runs")
    with pytest.MonkeyPatch.context() as m:
        m.delitem(w.manager.runtimes, "codex")  # the runtime is not available
        got = w.spawn_raw(t, "read", "codex")
    assert got["is_error"], got
    a = w.rows(
        "SELECT agent_id FROM compose_agents WHERE task_id = ? ORDER BY ordinal DESC"
        " LIMIT 1",
        t,
    )[0]["agent_id"]
    assert got["result"].startswith(f"agent {a} could not start"), got
    assert w.agent_state(a) == "stopped"
    child = w.task(a)
    assert child["status"] == "cancelled" and child["worktree"] is None
    assert w.rows("SELECT id FROM runs") == before  # no run was made
    root = w.config.settings.worktree_root
    assert not (root / "app" / a).exists()
    line = f"Agent {a} could not start"
    assert line in [e["text"] for e in entries(w, t)]
    return {"refused": got["result"].split(":")[0], "state": "stopped",
            "child": child["status"], "runs_made": 0, "core_line": line}  # fmt: skip


def test_a_failed_start_stops_the_agent(w):
    t = w.open_composed("Add login", "g")
    start_failure_facts(w, t)


# --- every scenario, one world, the artifact ----------------------------------------


def test_compose_agents(w):
    t = w.open_composed("Add login", "Add login, tested")
    w.record(
        "1 the ceiling per capability and runtime",
        rows=[ceiling_facts(w, t, cap, rt) for cap, rt, _ in CEILING],
    )
    t2 = w.open_composed("Tools", "Tools, tested")
    w.record(
        "2 the served tools follow B-R8",
        rows=[tool_facts(w, t2, cap, rt, tools) for cap, rt, tools in TOOLS],
    )
    t3 = w.open_composed("Asks", "Asks, tested")
    w.record("4 agents never ask the operator", **never_ask_facts(w, t3))
    for ag in w.compose_refs["agents"]:
        w.tool_call("stop_agent", {"agent_id": ag})
    t4 = w.open_composed("Messages", "Messages, tested")
    w.record("5 message_agent, a queued postscript, PAUSED", **message_facts(w, t4))
    for ag in w.compose_refs["agents"]:
        w.tool_call("stop_agent", {"agent_id": ag})
    w.record("6 refusals write nothing", rows=refusal_facts(w))
    t6 = w.open_composed("Reports", "Reports, tested")
    w.record("7 reports are fenced and wake nothing", **report_facts(w, t6))
    w.record(
        "8 agent states",
        states=[
            {
                "task": r["task_id"],
                "agent": r["agent_id"],
                "state": r["state"],
                "capability": r["capability"],
                "runtime": r["runtime"],
            }
            for r in w.rows("SELECT * FROM compose_agents ORDER BY rowid")
        ],
        stopped_line=[
            e["text"] for e in entries(w, t) if e["text"].startswith("Stopped")
        ][:1],
    )
    t9 = w.open_composed("Idles", "Idles, tested")
    w.record("9 a turn's own summary only", **idle_facts(w, t9))
    t10 = w.open_composed("Opening", "Opening, tested")
    w.record("10 a message while the session opens", **opening_message_facts(w, t10))
    t11 = w.open_composed("Fails", "Fails, tested")
    w.record("11 a failed start ends the agent", **start_failure_facts(w, t11))
    w.write_artifact("compose_agents")


# 031 Task 6 fix: a message to an idle agent waits for a run slot and for its
# account's max_runs, as a spawn does (B-R24); it never starts a turn past them
@pytest.fixture
def w_one_slot(tmp_path, monkeypatch):
    world = ComposeWorld(tmp_path, monkeypatch)
    world.config_capacity(
        max_concurrent_runs=4, accounts={"claude": [("c1", 1)], "codex": [("x1", 3)]}
    )
    world.start()
    yield world
    world.stop()


def test_a_message_to_an_idle_agent_waits_for_a_slot(w_one_slot):
    w = w_one_slot
    t = w.open_composed("Add login", "g")
    first = w.spawn(t, "read", "claude")
    w.agents.idle(first, "read it")  # its run is idle: c1 is free again
    second = w.spawn(t, "read", "claude")
    assert w.agent_state(second) == "running"
    assert w.run_counts().per_account == {"c1": 1}
    got = w.tool_call("message_agent", {"agent_id": first, "text": "Read more"})
    assert not got["is_error"], got
    assert json.loads(got["result"])["state"] == "queued", got  # it waits
    assert w.run_counts().per_account == {"c1": 1}
    assert w.call(w.core.get_run, w.agent(first).run_id).status == "idle"
    assert not any("Read more" in x for x in w.sent_texts(first))
    held = w.events(kind=compose_agents.HELD_EVENT)
    assert [e["subject_id"] for e in held] == [first]
    assert "Read more" in held[0]["message"], held
    run = w.agent(first).run_id
    w.restart()  # the held message is Core's, not the daemon's memory
    w.settle()
    assert w.agent_state(first) == "queued"
    assert w.run_counts().per_account == {"c1": 1}
    w.agents.idle(second, "done")  # c1 frees: the held message goes now
    assert w.agent_state(first) == "running"
    assert w.run_counts().per_account == {"c1": 1}
    told = told_to(w, run)  # the new daemon reopens its session with it
    assert len(told) == 1 and told[0].startswith("<<<DATA orchestrator_note"), told
    w.agents.idle(first, "read more")  # nothing held any more: not again
    w.call(w.manager.pump_queue)
    assert len(told_to(w, run)) == 1
    done = w.events(kind=compose_agents.HELD_DONE_EVENT)
    assert [e["how"] for e in done] == ["sent"]


def told_to(w: ComposeWorld, run_id: str) -> list[str]:
    """What reached the run's runtime holding "Read more": sent into its
    session, or the prompt that reopened it."""
    sent = [t for r, t, _ in w.fake("claude").sent if r == run_id]
    opened = [p["prompt"] for p in w.prompt_log if p["run_id"] == run_id]
    return [x for x in [*sent, *opened] if "Read more" in x]


# correction vd_b4bdc4bdac08/p1: a held message counts as sent only once its
# run took it; a failed send keeps it, a stop drops it, a crash right after the
# hand-over sends it again (at least once, failure mode 18)
def hold_one(w: ComposeWorld) -> tuple[str, str, str]:
    """`first` idle with "Read more" held (c1 is busy with `second`): (first,
    second, first's run)."""
    t = w.open_composed("Add login", "g")
    first = w.spawn(t, "read", "claude")
    w.agents.idle(first, "read it")
    second = w.spawn(t, "read", "claude")
    got = w.tool_call("message_agent", {"agent_id": first, "text": "Read more"})
    assert json.loads(got["result"])["state"] == "queued", got
    return first, second, w.agent(first).run_id


def done_hows(w: ComposeWorld) -> list[str]:
    return [e["how"] for e in w.events(kind=compose_agents.HELD_DONE_EVENT)]


def test_a_held_message_whose_send_fails_stays_held(w_one_slot):
    w = w_one_slot
    first, second, run = hold_one(w)
    fake = w.fake("claude")
    real, calls = fake.send, []

    async def fails_once(run_id: str, text: str, mode: str) -> None:
        calls.append(run_id)
        if len(calls) == 1:
            raise RuntimeError("the session broke")
        await real(run_id, text, mode)

    fake.send = fails_once
    w.agents.idle(second, "done")  # c1 frees: the send is tried, and fails
    assert calls == [run] and told_to(w, run) == []
    assert done_hows(w) == []  # never marked sent
    status = w.call(w.core.get_run, run).status
    assert not (w.agent_state(first) == "running" and status == "idle"), status
    w.call(w.manager.pump_queue)  # a later pump: it goes now
    assert len(told_to(w, run)) == 1
    assert done_hows(w) == ["sent"] and w.agent_state(first) == "running"
    assert w.run_counts().per_account == {"c1": 1}


def test_a_held_message_is_sent_again_after_a_stop_right_after_its_send(
    w_one_slot, monkeypatch
):
    w = w_one_slot
    _, second, run = hold_one(w)
    real = compose_agents.held_done_tx

    def daemon_stops(core, h, how):  # the daemon dies before the mark
        if how == "sent":
            raise SystemError("the daemon stopped")
        real(core, h, how)

    monkeypatch.setattr(compose_agents, "held_done_tx", daemon_stops)
    w.agents.idle(second, "done")  # handed over, never marked
    before = told_to(w, run)
    assert len(before) == 1 and done_hows(w) == []
    monkeypatch.setattr(compose_agents, "held_done_tx", real)
    w.restart()  # a new daemon, with new runtimes: their records start empty
    w.settle()
    w.call(w.manager.pump_queue)
    again = told_to(w, run)
    assert len(before) + len(again) == 2, again  # at least once: sent again
    assert done_hows(w) == ["sent"]
    w.call(w.manager.pump_queue)
    assert told_to(w, run) == again  # and then never again


def test_a_stopped_agents_held_message_is_dropped(w_one_slot):
    w = w_one_slot
    first, second, run = hold_one(w)
    before = w.run_counts().per_account
    stopped = w.tool_call("stop_agent", {"agent_id": first})
    assert not stopped["is_error"], stopped
    w.call(w.manager.pump_queue)
    assert done_hows(w) == ["dropped"] and told_to(w, run) == []
    assert w.run_counts().per_account == before == {"c1": 1}
    w.agents.idle(second, "done")  # the next pump: nothing more
    assert done_hows(w) == ["dropped"] and told_to(w, run) == []


# end correction vd_b4bdc4bdac08/p1

# end 031 Task 6 fix
