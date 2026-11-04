"""038: a review falls back to Claude when Codex is out (spec
2026-11-04-038), with the fake runtimes and the world's own accounts
(claude-a, claude-b, codex-a).

Ways it can fail, written before the code:
1. Codex cools for the week and the review still waits on it, or runs on
   the build author's account while another Claude account is free, or is
   not marked "same-vendor review" (agent, notebook, card, Spend);
2. with `review.fallback: wait` it moves anyway;
3. a shared Codex account that is free is taken while Claude is free;
4. a review waiting on a busy Codex account waits for ever, or a running
   review waiting for Codex's weekly reset waits for days;
5. with every account out it loops: a no-capacity event, a notebook line
   or a wake per pump, or a crash / failure instead of a quiet wait (057's
   loop guard and limit-is-not-crash)."""

from datetime import timedelta

import pytest
import yaml

from switchboard.compose import records, review_fallback
from switchboard.core import account_state
from tests.e2e.wakecost_harness import WakeCostWorld

WEEK = timedelta(days=7)


def _cool(w, alias: str, span: timedelta = WEEK) -> None:
    w.call(
        account_state.set_typed_cooldown, w.core, alias, w.clock.now + span,
        "weekly", "weekly limit reached",
    )  # fmt: skip


def _accounts(w, *, shared: bool = False, codex_runs: int = 1) -> None:
    root = w.tmp / "accounts"
    rows = []
    for alias in ("claude-a", "claude-b", "codex-a"):
        (root / alias).mkdir(parents=True, exist_ok=True)
        row = {"alias": alias, "provider": alias.split("-")[0],
               "config_dir": str(root / alias)}  # fmt: skip
        if alias == "codex-a":
            row["max_runs"] = codex_runs
            if shared:
                row |= {"shared": True, "shared_reason": "the jo-reviewer bot"}
        rows.append(row)
    (w.cfg / "accounts.yaml").write_text(yaml.safe_dump({"accounts": rows}))


def _world(tmp_path, monkeypatch, *, review=None, **accounts) -> WakeCostWorld:
    w = WakeCostWorld(tmp_path, monkeypatch)
    w.edit_settings(max_concurrent_runs=6)
    if review:
        w.edit_settings(review=review)
    _accounts(w, **accounts)
    w.start()
    return w


@pytest.fixture
def worlds():
    made: list[WakeCostWorld] = []
    yield made
    for w in made:
        w.stop()


def _build(w) -> tuple[str, str, str]:
    """A composed task whose build agent ran; (task, build agent, account)."""
    t = w.open_composed("Add login", "Add login, tested")
    build = w.spawn(t, "build", "claude")
    run = w.call(w.core.get_run, w.agent(build).run_id)
    w.call(w.manager.turn_finished, run.id, "Built the login form.")
    w.settle()
    return t, build, run.account


def _run_of(w, agent: str):
    run_id = w.agent(agent).run_id
    return w.call(w.core.get_run, run_id) if run_id else None


def _no_capacity(w, agent: str) -> list[dict]:
    return [e for e in w.events(kind="task.no_capacity") if e["subject_id"] == agent]


def test_codex_cooling_review_runs_on_claude_off_the_author(
    tmp_path, monkeypatch, worlds
):
    w = _world(tmp_path, monkeypatch)
    worlds.append(w)
    t, _, author = _build(w)
    _cool(w, "codex-a")
    review = w.spawn(t, "review", "codex")
    agent = w.agent(review)
    run = _run_of(w, review)
    assert agent.runtime == "claude"
    assert run is not None and run.runtime == "claude"
    assert run.account != author and run.account.startswith("claude-")
    assert w.task(review)["title"].endswith("(same-vendor review)")
    mark = w.call(review_fallback.mark, w.core, review)
    assert mark["cause"] == "out" and mark["from_runtime"] == "codex"
    assert "same-vendor review" in w.notebook(t)
    assert "codex-a: weekly cooldown until" in w.notebook(t)


def test_fallback_wait_keeps_the_review_waiting(tmp_path, monkeypatch, worlds):
    w = _world(tmp_path, monkeypatch, review={"fallback": "wait"})
    worlds.append(w)
    t, _, _ = _build(w)
    _cool(w, "codex-a")
    review = w.spawn(t, "review", "codex")
    w.tick(minutes=15)
    agent = w.agent(review)
    assert agent.state == "queued" and agent.runtime == "codex"
    assert agent.run_id is None
    assert w.call(review_fallback.mark, w.core, review) is None


def test_a_free_shared_codex_account_gives_way_to_claude(
    tmp_path, monkeypatch, worlds
):
    w = _world(tmp_path, monkeypatch, shared=True)
    worlds.append(w)
    t, _, author = _build(w)
    review = w.spawn(t, "review", "codex")
    run = _run_of(w, review)
    assert run.runtime == "claude" and run.account != author
    mark = w.call(review_fallback.mark, w.core, review)
    assert mark["cause"] == "shared"
    assert mark["why"] == "codex-a: shared with another tool (the jo-reviewer bot)"


def test_a_review_waiting_on_a_busy_codex_moves_after_the_wait(
    tmp_path, monkeypatch, worlds
):
    w = _world(tmp_path, monkeypatch, review={"fallback_after_min": 3})
    worlds.append(w)
    t, _, _ = _build(w)
    first = w.spawn(t, "review", "codex")
    assert _run_of(w, first).account == "codex-a"  # codex-a is now busy
    second = w.spawn(t, "review", "codex")
    w.tick(minutes=2)
    assert w.agent(second).state == "queued", "busy is not out: it waits"
    w.tick(minutes=2)
    run = _run_of(w, second)
    assert run is not None and run.runtime == "claude"
    assert w.call(review_fallback.mark, w.core, second)["cause"] == "waited"


def test_every_account_out_is_one_quiet_line(tmp_path, monkeypatch, worlds):
    w = _world(tmp_path, monkeypatch)
    worlds.append(w)
    t, _, _ = _build(w)
    for alias in ("codex-a", "claude-a", "claude-b"):
        _cool(w, alias)
    wakes = len(w.wake_events(t))
    review = w.spawn(t, "review", "codex")
    for _ in range(6):
        w.tick(minutes=5)
    agent = w.call(records.agent, w.core, review)
    assert agent.state == "queued" and agent.runtime == "codex"
    assert len(_no_capacity(w, review)) == 1
    lines = [
        line for line in w.notebook(t).splitlines()
        if "waits: no reviewer account can run now" in line
    ]  # fmt: skip
    assert len(lines) == 1, lines
    assert "codex-a: weekly cooldown" in lines[0]
    assert "claude-a: weekly cooldown" in lines[0]
    assert len(w.wake_events(t)) == wakes
    assert w.events(kind="crash.first") == []
