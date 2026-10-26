# switchboard/tests/e2e/test_account_fallback.py (fullaccess accounts)
"""The account fallback (t_89d034dd7471 amendments 4 and 5): no step waits
while any account is free.

031 Task 14: the step is a stack review's (Deliver's review, which fell back
onto its builder's account or the other runtime, went with Deliver): its
reviewer's only account cools for the week, and the review step runs on the
other runtime's free account, with that runtime's default model, recorded as
`run.account_fallback`; with the switch off it waits.

Ways it can fail, written before the code:
1. the step still waits (`waiting_capacity`) while an account is free;
2. the fallback is not recorded (no `run.account_fallback`);
3. the cross-runtime run keeps the persona's model (a Claude model sent to
   Codex, or the reverse) or its runtime in the snapshot;
4. with the switch off, a step substitutes anyway.
"""

import json
from datetime import timedelta

from switchboard.core import account_state
from switchboard.workflow import records
from tests.e2e.m4_harness import write_world_artifact
from tests.e2e.m4b_harness import StackWorld

ARTIFACT = "account_fallback"


class FallbackStackWorld(StackWorld):
    account_fallback = True


def _cool(w: StackWorld, alias: str, hours: float) -> None:
    w.call(
        account_state.set_typed_cooldown,
        w.core,
        alias,
        w.clock.now + timedelta(hours=hours),
        "weekly",
        "weekly limit reached",
    )


def _fallbacks(w: StackWorld, run_id: str) -> list[dict]:
    return [
        {k: v for k, v in e.items() if k not in ("at", "id", "kind")}
        for e in w.call(w.core.events_for, "run", run_id)
        if e["kind"] == "run.account_fallback"
    ]


def _first_step(w: StackWorld) -> records.Step:
    return w.call(records.steps_of, w.core, w.wf_id)[0]


def _reviewer_runtime(w: StackWorld) -> str:
    wf = w.call(records.get_workflow, w.core, w.wf_id)
    persona = w.call(w.core.conn.execute, "SELECT runtime FROM personas WHERE id = ?",
                     (wf.personas["pr"],)).fetchone()  # fmt: skip
    return persona["runtime"]


def test_account_fallback(tmp_path, monkeypatch):
    w = FallbackStackWorld(tmp_path, monkeypatch)
    w.start()
    try:
        w.create(start=False)
        own = _reviewer_runtime(w)
        other = "codex" if own == "claude" else "claude"
        _cool(w, f"{own}-a", 24 * 7)
        w.start_review()
        step = w.wait(
            lambda: (s := _first_step(w)).state == "running" and s, "the review", 30
        )
        run = w.wait(lambda: w.call(records.run_for_step, w.core, step.id), "its run")
        assert run.runtime == other and run.account == f"{other}-a"
        snap = json.loads(run.persona_json)
        assert snap["runtime"] == other
        assert snap.get("model") in (None, "", w.config.settings.default_model(other))
        fallbacks = _fallbacks(w, run.id)
        assert len(fallbacks) == 1, fallbacks
        w.record(
            "1 the reviewer's account cools: the step runs on the other runtime",
            reviewer_runtime=own,
            run={"runtime": run.runtime, "account": run.account},
            fallback=fallbacks,
        )
    finally:
        w.stop()
    write_world_artifact(w, ARTIFACT, "stack_review")


def test_account_fallback_off_waits(tmp_path, monkeypatch):
    w = StackWorld(tmp_path, monkeypatch)
    w.start()
    try:
        w.create(start=False)
        own = _reviewer_runtime(w)
        _cool(w, f"{own}-a", 24 * 7)
        w.start_review()
        w.wait(
            lambda: _first_step(w).state == "waiting_capacity", "the review waits", 30
        )
        assert w.call(records.run_for_step, w.core, _first_step(w).id) is None
        w.record("2 the switch off: the step waits", state="waiting_capacity")
    finally:
        w.stop()
    write_world_artifact(w, ARTIFACT, "off")
