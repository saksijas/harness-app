"""038 Task 2: `review_fallback.decide` and `apply_tx` (spec D3, D4, D8).

Ways it can fail, written before the code:
1. a review moves while Codex has a free dedicated account (Codex should
   review), or stays while every Codex account is out;
2. a shared Codex account is taken first while Claude is free;
3. a busy Codex account (max_runs) moves at once instead of after
   `fallback_after_min`, or never moves;
4. a pinned review, `fallback: wait`, or a Claude with no free account
   under the limit still moves;
5. the moved agent keeps `codex`, or is not marked."""

from datetime import timedelta

import pytest

from switchboard.compose import admit, records, review_fallback
from switchboard.config import AccountConfig
from switchboard.core import account_state as st
from switchboard.core import capacity


@pytest.fixture
def cfg(config, tmp_path):
    config.settings.compose.enabled = True
    config.repos[0].github = "o/app"
    config.accounts.append(
        AccountConfig(alias="codex-a", provider="codex", config_dir=tmp_path / "x")
    )
    return config


def _cool(core, alias, hours=24 * 7):
    st.set_typed_cooldown(
        core, alias, core.clock() + timedelta(hours=hours), "weekly", "weekly limit"
    )


def _busy(core, alias, provider):
    t = core.create_task("busy", "app")
    return core.create_run(t.id, provider, "build", alias, "/wt", "b")


def composed(core, cfg, *, build_on="claude-a", account=None):
    """A composed task with a build agent that ran on `build_on` and a
    queued codex review agent; (task id, review agent)."""
    capacity.sync_accounts(core, cfg.accounts)
    got = admit.admit_composed(
        core, cfg, title="Login", repo="app", goal="Users can log in",
        started_by="operator", origin="dashboard",
    )  # fmt: skip
    t = got.task.id
    build = core.create_task("build: Login", "app", body="build")
    review = core.create_task("review: Login", "app", body="review it")
    with core.tx():
        records.insert_agent_tx(
            core, agent_id=build.id, task_id=t, ordinal=1, capability="build",
            runtime="claude", account=None, branch=f"sb/{build.id}",
            checkout_ref="a" * 40, state="idle", brief_digest="d",
        )  # fmt: skip
        records.insert_agent_tx(
            core, agent_id=review.id, task_id=t, ordinal=2, capability="review",
            runtime="codex", account=account, branch=None,
            checkout_ref="a" * 40, state="queued", brief_digest="d",
        )  # fmt: skip
    run = core.create_run(build.id, "claude", "build", build_on, "/wt", "b")
    core.set_run_status(run.id, "idle")
    return t, records.agent(core, review.id)


def decide(core, cfg, agent, minutes=0):
    return review_fallback.decide(
        core, cfg, agent, now=core.clock() + timedelta(minutes=minutes)
    )


def test_codex_free_reviews_on_codex(core, cfg):
    _, agent = composed(core, cfg)
    assert decide(core, cfg, agent) == review_fallback.STAY


def test_codex_cooling_moves_at_once(core, cfg):
    _, agent = composed(core, cfg)
    _cool(core, "codex-a")
    route = decide(core, cfg, agent)
    assert route.move and route.cause == "out"
    assert "codex-a: weekly cooldown until" in route.why


def test_codex_disabled_or_over_the_limit_is_out(core, cfg):
    _, agent = composed(core, cfg)
    st.set_disabled(core, "codex-a", True)
    assert decide(core, cfg, agent).cause == "out"
    st.set_disabled(core, "codex-a", False)
    assert decide(core, cfg, agent) == review_fallback.STAY
    window = st.UsageWindow("weekly", 97, core.clock() + timedelta(days=2))
    st.record_usage(core, "codex-a", [window])
    route = decide(core, cfg, agent)
    assert route.cause == "out" and "weekly usage 97%" in route.why


def test_a_shared_codex_account_gives_way_to_claude(core, cfg):
    cfg.accounts[-1] = cfg.accounts[-1].model_copy(
        update={"shared": True, "shared_reason": "jo-reviewer"}
    )
    _, agent = composed(core, cfg)
    route = decide(core, cfg, agent)
    assert route.move and route.cause == "shared"
    assert route.why == "codex-a: shared with another tool (jo-reviewer)"


def test_busy_codex_waits_then_moves(core, cfg):
    _, agent = composed(core, cfg)
    _busy(core, "codex-a", "codex")
    assert decide(core, cfg, agent, minutes=9) == review_fallback.STAY
    route = decide(core, cfg, agent, minutes=10)
    assert route.move and route.cause == "waited"


def test_no_move_when_claude_cannot_run(core, cfg):
    _, agent = composed(core, cfg)
    _cool(core, "codex-a")
    _cool(core, "claude-a")
    _cool(core, "claude-b")
    assert decide(core, cfg, agent) == review_fallback.STAY


def test_the_author_account_alone_still_counts(core, cfg):
    _, agent = composed(core, cfg)
    _cool(core, "codex-a")
    _cool(core, "claude-b")  # only claude-a, the author's, is free
    assert decide(core, cfg, agent).move


def test_pinned_wait_mode_and_claude_reviews_never_move(core, cfg):
    _, pinned = composed(core, cfg, account="codex-a")
    _cool(core, "codex-a")
    assert decide(core, cfg, pinned) == review_fallback.STAY
    cfg.settings.review.fallback = "wait"
    _, agent = composed(core, cfg)
    assert decide(core, cfg, agent) == review_fallback.STAY


def test_author_accounts_are_the_builds(core, cfg):
    t, _ = composed(core, cfg, build_on="claude-b")
    assert review_fallback.author_accounts(core, t) == {"claude-b"}


def test_apply_rewrites_and_marks_the_agent(core, cfg):
    t, agent = composed(core, cfg)
    _cool(core, "codex-a")
    route = decide(core, cfg, agent)
    with core.tx():
        review_fallback.apply_tx(core, cfg, agent, route)
    moved = records.agent(core, agent.agent_id)
    assert moved.runtime == "claude"
    child = core.get_task(agent.agent_id)
    assert child.title == "review: Login (same-vendor review)"
    assert child.default_runtime == "claude"
    m = review_fallback.mark(core, agent.agent_id)
    assert m["from_runtime"] == "codex" and m["cause"] == "out"
    lines = core.conn.execute(
        "SELECT text FROM notebook_entries WHERE task_id = ? AND kind = 'core'",
        (t,),
    ).fetchall()
    assert any("same-vendor review" in r["text"] for r in lines)
