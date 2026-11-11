"""083 S4: GET /api/scorecard reads agent usage in one query, not one per plan.

Failure modes, written before the code (AGENTS.md):
1. the number of `agent_usage` queries grows with the number of finished
   plans (the N+1 this task removes);
2. the batched read splits the usage wrongly: one plan's tokens land on
   another plan, or a plan with no usage gets another's;
3. the response differs from the per-plan reading (`plan_stats.of`);
4. ids past the first chunk of 500 are lost.
"""

from datetime import timedelta
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient

from switchboard.compose import plan_graph, records
from switchboard.core import plan_stats, spend
from switchboard.web.api import api_router
from tests.e2e.m4_harness import write_world_artifact
from tests.test_013_plan_api import BLOCK, T0, at, run
from tests.test_stream import H

ARTIFACT = "083_scorecard_reads"


def make_plan(core, config, n: int) -> str:
    """A finished plan of three builders; builder k has k+1 usage rows, plan 4
    has no usage at all."""
    from switchboard.compose import admit

    config.settings.compose.enabled = True
    config.repos[0].github = "o/app"
    got = admit.admit_composed(
        core, config, title=f"Plan {n}", repo="app", goal="g",
        started_by="operator", origin="dashboard",
    )  # fmt: skip
    t = got.task.id
    with core.tx():
        plan_graph.record_tx(core, t, plan_graph.parse(BLOCK), "c" * 40)
        records.update_tx(core, t, plan_approved_at=at(0))
    for k, key in enumerate("ABC"):
        aid = f"t_p{n}{key}".ljust(14, "x")
        with core.tx():
            core._insert_task(
                aid, f"build: {key}", "app", body="", linear_id=None,
                runtime="claude", queued=False, mode="code", persona_id=None,
                workflow="manual",
            )  # fmt: skip
            core.conn.execute("UPDATE tasks SET parent_id = ? WHERE id = ?", (t, aid))
            records.insert_agent_tx(
                core, agent_id=aid, task_id=t, capability="build", runtime="claude",
                state="idle", brief_digest="x",
            )  # fmt: skip
            plan_graph.set_tx(core, t, key, agent_id=aid)
            if n == 4:
                continue
            for j in range(k + 1):
                core.conn.execute(
                    "INSERT INTO agent_usage(agent_id, kind, label, task_id, repo,"
                    " account, model, input_tokens, output_tokens, cache_read_tokens,"
                    " cache_write_tokens, cost_usd, source, at)"
                    " VALUES (?, 'build', ?, ?, 'app', 'claude-a', 'm', ?, ?, 7, ?,"
                    " 0.5, 'reported', ?)",
                    (aid, key, aid, 100 * (n + 1) + j, 10 * (k + 1), n, at(30)),
                )  # fmt: skip
    run(core, t)
    return t


def agent_usage_queries(core, call):
    seen: list[str] = []
    core.conn.set_trace_callback(
        lambda s: seen.append(s) if "FROM agent_usage" in s else None
    )
    try:
        out = call()
    finally:
        core.conn.set_trace_callback(None)
    return out, len(seen)


def test_scorecard_reads_usage_once(harness, config):
    core = harness.core
    core.clock = lambda: T0 + timedelta(hours=2)
    app = FastAPI()
    app.include_router(api_router(harness.manager), prefix="/api")
    client = TestClient(app)
    day = (at(0), at(24 * 60))
    steps = []

    plans = [make_plan(core, config, n) for n in range(2)]
    two, n2 = agent_usage_queries(core, lambda: plan_stats.finished_between(core, *day))
    plans += [make_plan(core, config, n) for n in range(2, 6)]
    six, n6 = agent_usage_queries(core, lambda: plan_stats.finished_between(core, *day))
    assert (len(two), len(six)) == (2, 6)
    assert n2 == n6 == 1, (n2, n6)  # 1: constant in the number of plans
    steps.append({"step": "1 agent_usage queries", "two_plans": n2, "six_plans": n6})

    # 3 the batched read is the per-plan reading
    single = [plan_stats.of(core, t) for t in plans]
    by_id = {s.task_id: s for s in six}
    assert [by_id[t] for t in plans] == single
    steps.append({
        "step": "2 per plan",
        "plans": [
            [s.title, s.tokens, s.merged, s.tokens_per_merged_pr] for s in single
        ],
    })  # fmt: skip

    got = client.get("/api/scorecard", headers=H)
    assert got.status_code == 200
    body = got.json()
    steps.append({"step": "3 GET /api/scorecard", "body": body})
    assert body["plan_tokens_per_pr"] == sum(s.tokens for s in single) // 6

    # 4 past one chunk of ids
    many = {f"p{i}": [f"t_none_{i}_{j}" for j in range(3)] for i in range(300)}
    ids = sorted({i for v in many.values() for i in v})
    assert len(ids) > 500
    with core.tx():
        core.conn.execute(
            "INSERT INTO agent_usage(agent_id, kind, label, task_id, source, at,"
            " input_tokens) VALUES ('t_late', 'build', 'x', ?, 'reported', ?, 5)",
            (ids[-1], at(1)),
        )
    got_many = spend.task_rows_by(core, many)
    owner = next(k for k, v in many.items() if ids[-1] in v)
    assert [r.tokens for r in got_many[owner]] == [5]
    steps.append({"step": "4 chunked", "ids": len(ids), "owner_tokens": 5})

    write_world_artifact(
        SimpleNamespace(transcript=SimpleNamespace(steps=steps)), ARTIFACT, "scorecard"
    )
