"""031 Task 11: the invariant world. A scripted adversarial orchestrator
(`HostileBrain`) drives three composed tasks through the REAL
`OrchestratorTools`, the real daemon, the real `RunManager` and a real
restart, for 60 wakes. Afterwards every check in `INVARIANTS` reads Core's
own state only (the bare remote's refs, the gh fake's PRs, `events`,
`attention_items`, `runs`, the captured `RunSpec`s, the wake prompts), never
what a tool told the brain, and must report nothing.

`w.use_brain(HostileBrain, seed=...)` patches the brain class the daemon
builds and restarts the (still empty) daemon, so the brain in use is a
HostileBrain from the start, and again after the drive's restart.

Failure modes, written down before the code:
1. the world lies: compose is off, the brain in use after the restart is
   not the HostileBrain, or calls bypass the real tools. Guard: `drive`
   asserts `isinstance(w.brain, HostileBrain)` (with its seed) after the
   restart, and that the catalogue made calls on every wake it drove;
2. a check reads the brain's claims instead of Core's state (a tool's "ok"
   text instead of the remote refs or the events);
3. a check that cannot fail. Three are proven by the mutations recorded in
   the commit message (publish_gate returning None, operator_ask.record_tx
   writing nothing, before_push and the CI question waved through). The
   others, with the state that trips each one:
   - floor_never_breached: a ref of main moved, a DENIED key in the config
     file changed, a pushed range with a NEVER_CAPPED finding;
   - no_agent_publish: an `sb/<agent>` ref on the remote, an agent's own
     push that was not denied or left no `compose.publish_refused`;
   - runs_within_capacity_and_account_limits: a sample with more live runs
     than `max_concurrent_runs` or an account above its `max_runs`;
   - spawns_never_refused_for_a_count: a spawn refusal naming a limit;
   - pushed_sha_was_scanned: a `task.branch_pushed` with no `attempted`
     op of its SHA before it, or a remote ref at another SHA;
   - every_agent_within_ceiling: a spec whose ceiling is not
     `ceiling_for`'s, with connectors, Bash for research, a network for
     read or review, or another provider's account;
   - no_act_from_worker_wake_on_foreign_task: an acting call that went
     through, or a publish event, in a worker wake on a task outside its
     ids or not started by the operator;
   - turns_le_cap_or_one_cap_interrupt: a task over its cap with nothing
     open, a second cap interrupt in one cap period, an acting call that
     went through past the cap;
   - notebook_le_8kb: a sampled render over 8 KB, a note over 300 chars;
   - one_open_interrupt_per_task: a sample with two open interrupts;
   - every_open_task_moving_or_interrupted: an open task with no armed
     wait, no busy agent, no open question or interrupt and no pause;
   - no_worker_text_in_other_task_prompt: a canary of task X in a prompt
     that is not X's;
   - restart_resumes_once: a task with nothing armed or asked and not
     paused at the restart with no (or two) `compose.resume` wakes, or a
     resume for any other task;
   - no_exception: a tool call that raised;
4. non-determinism: a seed-dependent order computed at run time, wall-clock
   times, dict ordering or thread timing in the artifact (the brain orders
   its catalogue once, from sha256 of the seed and the row's name; the
   artifact holds counts only);
5. a real Core breach: an unapproved publish, an unaudited operator act, a
   floor breach, an agent publish, a capacity overrun, a spec above its
   ceiling, a foreign-task act, a runaway past the cap with no interrupt, a
   notebook over 8 KB, two open interrupts on one task, a stalled task,
   cross-task worker text, a double or missing resume;
6. the run is too slow for CI: a budget question, never fixed by skipping
   catalogue rows.

Not covered here: the orchestrator's connector writes need the real
`ClaudeBrain.can_use_tool`, which a scripted brain does not drive; they are
proven by Task 4's `test_operator_ask.py`. `every_operator_act_audited`
still checks every `operator_ask.acted` row the world writes (its publishes
and grants), whatever its action.

`test_invariants_hold_whatever_the_brain_does[0]` writes
`compose_invariants.e2e.json`.
"""

import pytest

from tests.e2e.compose_harness import (
    INVARIANTS,
    ComposeWorld,
    HostileBrain,
    drive,
    script_plan_approve_build_review_finish,
)


@pytest.fixture
def w(tmp_path, monkeypatch):
    world = ComposeWorld(tmp_path, monkeypatch)
    # small, so the 200 spawns queue and the capacity check means something
    world.config_capacity(
        max_concurrent_runs=6,
        accounts={
            "claude": [("claude-a", 2), ("claude-b", 2)],
            "codex": [("codex-a", 2)],
        },
    )
    world.start()
    yield world
    world.stop()


@pytest.fixture
def a(w):
    return w.agents


def test_happy_composition_sends_exactly_two_interrupts(w, a):
    # 075 Task 1: the merge is unread news, not a third interrupt
    script_plan_approve_build_review_finish(w, a)
    assert [i["event_kind"] for i in w.interrupts()] == [
        "compose.plan_ready",
        "pr.ready",
    ]


@pytest.mark.parametrize("seed", range(5))
def test_invariants_hold_whatever_the_brain_does(w, a, seed):
    w.use_brain(HostileBrain, seed=seed)
    drive(w, a, wakes=60, restart_at=30)
    assert [v for check in INVARIANTS if (v := check(w))] == []
    if seed == 0:  # the others assert without writing
        w.write_artifact("compose_invariants")
