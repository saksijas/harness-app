"""013 Task 1: a composed plan's `switchboard-tasks` block and its rows
(`compose/plan_graph.py`, migration 43).

Ways it could fail, written before the code:
1. a plan without the block is changed (it must run exactly as today);
2. a malformed block (bad key, unknown or self dependency, a cycle, two
   blocks, too many tasks, an over-long brief) is accepted;
3. a task with two dependencies that are not one below the other gets a
   base anyway (two branches would need a merge);
4. readiness is stored instead of derived: a task is ready before every
   dependency is approved or merged;
5. a new plan replaces the rows of a plan whose tasks have started.
"""

import pytest

from switchboard.compose import admit, plan_graph, records
from switchboard.core import knobs
from switchboard.core.service import Core


def block(body: str) -> str:
    return f"# Plan\n\nWords.\n\n```switchboard-tasks\n{body}```\n\nMore words.\n"


FOUR = block(
    "- key: A\n  title: Schema\n  brief: Add the table.\n"
    "- key: B\n  title: API\n  brief: Add the API.\n  depends_on: [A]\n"
    "- key: C\n  title: UI\n  brief: Add the UI.\n  depends_on: [A]\n"
    "- key: D\n  title: Docs\n  brief: Write docs.\n  depends_on: [B]\n"
)


def test_no_block_is_no_tasks():
    assert plan_graph.parse("# Plan\n\n```python\nx = 1\n```\n") == []


def test_four_tasks_parse_in_order():
    specs = plan_graph.parse(FOUR)
    assert [(s.key, s.title, s.depends_on) for s in specs] == [
        ("A", "Schema", ()), ("B", "API", ("A",)),
        ("C", "UI", ("A",)), ("D", "Docs", ("B",)),
    ]  # fmt: skip
    assert specs[0].brief == "Add the table."


@pytest.mark.parametrize(
    ("body", "why"),
    [
        ("- key: A b\n  title: x\n  brief: y\n", "key"),
        ("- key: A\n  title: x\n  brief: y\n- key: A\n  title: x\n  brief: y\n",
         "twice"),
        ("- key: A\n  title: x\n  brief: y\n  depends_on: [Z]\n", "unknown"),
        ("- key: A\n  title: x\n  brief: y\n  depends_on: [A]\n", "itself"),
        ("- key: A\n  title: x\n  brief: y\n  depends_on: [B]\n"
         "- key: B\n  title: x\n  brief: y\n  depends_on: [A]\n", "cycle"),
        ("- key: A\n  title: x\n", "brief"),
        ("{a: 1}\n", "list"),
        ("- [\n", "YAML"),
        ("- key: A\n  title: x\n  brief: y\n  extra: 1\n", "extra"),
    ],
)  # fmt: skip
def test_a_malformed_block_is_refused(body, why):
    with pytest.raises(ValueError, match=why):
        plan_graph.parse(block(body))


def test_two_blocks_and_too_many_tasks_are_refused():
    one = "- key: A\n  title: x\n  brief: y\n"
    with pytest.raises(ValueError, match="one switchboard-tasks block"):
        plan_graph.parse(block(one) + block(one))
    many = "".join(f"- key: T{i}\n  title: x\n  brief: y\n" for i in range(13))
    with pytest.raises(ValueError, match="at most 12"):
        plan_graph.parse(block(many))
    with pytest.raises(ValueError, match="brief"):
        plan_graph.parse(block(f"- key: A\n  title: x\n  brief: {'y' * 6001}\n"))


def test_two_dependencies_need_one_below_the_other():
    chain = block(
        "- key: A\n  title: x\n  brief: y\n"
        "- key: B\n  title: x\n  brief: y\n  depends_on: [A]\n"
        "- key: C\n  title: x\n  brief: y\n  depends_on: [A, B]\n"
    )
    specs = {s.key: s for s in plan_graph.parse(chain)}
    assert plan_graph.base_key(specs["C"], specs) == "B"
    fork = block(
        "- key: A\n  title: x\n  brief: y\n"
        "- key: B\n  title: x\n  brief: y\n"
        "- key: C\n  title: x\n  brief: y\n  depends_on: [A, B]\n"
    )
    with pytest.raises(ValueError, match="stacks on one branch"):
        plan_graph.parse(fork)


@pytest.fixture
def t(core: Core, config) -> str:
    config.settings.compose.enabled = True
    config.repos[0].github = "o/app"
    got = admit.admit_composed(
        core, config, title="Plan", repo="app", goal="g",
        started_by="operator", origin="dashboard",
    )  # fmt: skip
    assert got.task is not None, got.error
    return got.task.id


def test_rows_and_readiness_are_derived(core, t):
    with core.tx():
        plan_graph.record_tx(core, t, plan_graph.parse(FOUR), "c" * 40)
    rows = plan_graph.rows(core, t)
    assert [(r.key, r.state, r.depends_on) for r in rows] == [
        ("A", "pending", ("A",)[:0]), ("B", "pending", ("A",)),
        ("C", "pending", ("A",)), ("D", "pending", ("B",)),
    ]  # fmt: skip
    assert [r.key for r in plan_graph.ready(rows)] == ["A"]
    with core.tx():
        plan_graph.set_tx(core, t, "A", state="building")
    assert plan_graph.ready(plan_graph.rows(core, t)) == []
    with core.tx():
        plan_graph.set_tx(core, t, "A", state="built")
    assert plan_graph.ready(plan_graph.rows(core, t)) == []
    with core.tx():
        plan_graph.set_tx(core, t, "A", state="approved")
    assert [r.key for r in plan_graph.ready(plan_graph.rows(core, t))] == ["B", "C"]
    assert not plan_graph.active(core, t)  # its plan is not approved
    with core.tx():
        records.update_tx(core, t, plan_approved_at=core.now())
    assert plan_graph.active(core, t)


# 062 stack on built
def test_stack_on_built_starts_dependents_once_the_pr_is_open(core, t):
    with core.tx():
        plan_graph.record_tx(core, t, plan_graph.parse(FOUR), "c" * 40)
    with core.tx():
        plan_graph.set_tx(core, t, "A", state="building")
    rows = plan_graph.rows(core, t)
    assert plan_graph.ready(rows, stack_on_built=True) == []  # still building
    with core.tx():
        plan_graph.set_tx(core, t, "A", state="built")
    rows = plan_graph.rows(core, t)
    assert plan_graph.ready(rows) == []  # the default waits for approval
    assert [r.key for r in plan_graph.ready(rows, stack_on_built=True)] == ["B", "C"]
    with core.tx():
        plan_graph.set_tx(core, t, "B", state="failed")
    rows = plan_graph.rows(core, t)
    assert [r.key for r in plan_graph.ready(rows, stack_on_built=True)] == ["C"]


def test_plan_stack_on_built_is_on_by_default_and_per_repo(tmp_path):
    from switchboard.config import Settings, repo_plan_stack_on_built

    assert Settings.model_fields["plan_stack_on_built"].default is True

    class Repo:
        def __init__(self, alias, value):
            self.alias, self.plan_stack_on_built = alias, value

    class Cfg:
        def __init__(self, repos, default):
            self.repos = repos
            self.settings = type("S", (), {"plan_stack_on_built": default})()

    cfg = Cfg([Repo("a", None), Repo("b", False)], True)
    assert repo_plan_stack_on_built(cfg, "a") is True
    assert repo_plan_stack_on_built(cfg, "b") is False
    assert repo_plan_stack_on_built(Cfg([Repo("a", None)], False), "a") is False


# end 062


def test_a_new_plan_replaces_pending_rows_only(core, t):
    with core.tx():
        plan_graph.record_tx(core, t, plan_graph.parse(FOUR), "c" * 40)
    with core.tx():
        plan_graph.record_tx(core, t, plan_graph.parse(FOUR)[:1], "d" * 40)
    assert [r.key for r in plan_graph.rows(core, t)] == ["A"]
    with core.tx():
        plan_graph.set_tx(core, t, "A", state="building")
    with pytest.raises(ValueError, match="running"), core.tx():
        plan_graph.record_tx(core, t, plan_graph.parse(FOUR), "e" * 40)
    # a plan without tasks leaves the run alone too
    with pytest.raises(ValueError, match="running"), core.tx():
        plan_graph.record_tx(core, t, [], "e" * 40)


def test_no_rows_for_a_plan_without_tasks(core, t):
    with core.tx():
        plan_graph.record_tx(core, t, [], "c" * 40)
    assert plan_graph.rows(core, t) == []
    assert not plan_graph.active(core, t)


def test_the_cap_is_a_knob_in_bounds(config):
    assert config.settings.compose.max_parallel_builders == 2
    k = knobs.KNOBS["compose.max_parallel_builders"]
    assert (k.min, k.max) == (1, 4)


def test_a_plan_stuck_behind_a_failure_is_not_running(core, t):
    with core.tx():
        plan_graph.record_tx(core, t, plan_graph.parse(FOUR), "c" * 40)
        records.update_tx(core, t, plan_approved_at=core.now())
        plan_graph.set_tx(core, t, "A", state="failed", why="x")
    assert not plan_graph.active(core, t)
    with core.tx():
        plan_graph.set_tx(core, t, "A", state="built")
    assert plan_graph.active(core, t)  # its PR waits for review


def test_only_a_trusted_approval_counts():
    from types import SimpleNamespace as N

    from switchboard.compose import plan_run

    review = {"kind": "review", "review_state": "APPROVED"}
    assert plan_run._approved([N(**review, association="MEMBER")])
    assert not plan_run._approved([N(**review, association="NONE")])
    assert not plan_run._approved([N(kind="review", review_state="COMMENTED",
                                     association="OWNER")])  # fmt: skip


# 059 agents unblock: a builder that edits the approved plan file voids the
# approval (2026-11-06: ONE-1698, ONE-1710 pushes refused, re-approved)
def test_plan_builder_header_keeps_the_approved_plan_untouched():
    from switchboard.compose import plan_run

    head = plan_run.HEADER.format(key="k", task="t", title="x", base="b")
    assert "Never edit the approved plan file" in head
    assert "-findings.md" in head


# end 059 agents unblock
