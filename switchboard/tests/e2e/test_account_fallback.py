# switchboard/tests/e2e/test_account_fallback.py (fullaccess accounts)
"""The account fallback (t_89d034dd7471 amendments 4 and 5): no step waits
while any account is free.

Three deliveries with a Claude reviewer (the incident: the review excluded
the builder's claude-a, claude-b was in a weekly cooldown, and the review
waited for hours):

A. claude-b and codex-a cool: the review runs on the builder's claude-a, in
   a fresh session (never resumed), and its verdict records
   `review.same_account`.
B. claude-b cools, codex-a is free: the review runs on codex-a (an
   independent account on the other runtime) with Codex's default model,
   not the persona's Claude model.
C. claude-a cools; claude-b's cooldown ended and its 99% usage readings are
   stale (one window past its reset, one read 7 hours ago): the plan runs on
   claude-b, no fallback.

Ways it can fail, written before the code:
1. the review still waits (`waiting_capacity`) while an account is free;
2. the review on the builder's account resumes the build session (it must
   start fresh: no review ever resumes);
3. the review on the builder's account is not recorded (no
   `review.same_account` with the verdict, no `run.account_fallback`);
4. the review takes the builder's account although an independent account
   (another runtime's) is ready;
5. the cross-runtime run keeps the persona's model (a Claude model sent to
   Codex) or its runtime in the snapshot;
6. a run falls back although its own runtime has a ready account;
7. a cooldown that has ended, or a usage reading past its window's reset
   (or older than its freshness), still blocks the account;
8. a restart's usage-limit exclusions are relaxed (test_stall_policy);
9. a workspace that ran on one runtime is entered by another (the runtime
   lock: the build worktree keeps its runtime, the step falls back to it);
10. with the switch off, a step substitutes anyway (test_m4_capacity runs
    with it pinned off: the review waits, nothing substitutes).
"""

from datetime import timedelta

import yaml

from switchboard.core import account_state, persona_store
from switchboard.core.account_state import UsageWindow
from switchboard.core.personas import PersonaSpec
from switchboard.workflow import records
from tests.e2e.m4_harness import QUEUE_FILES, Agents, World, open_run, wf_events

CODEX_DEFAULT = "codex-default-model"
REVIEW_MODEL = "claude-review-model"


class FallbackWorld(World):
    account_fallback = True


def _cool(w: World, alias: str, hours: float) -> None:
    w.call(
        account_state.set_typed_cooldown,
        w.core,
        alias,
        w.clock.now + timedelta(hours=hours),
        "weekly",
        "weekly limit reached",
    )


def _fallbacks(w: World, run_id: str) -> list[dict]:
    return [
        {k: v for k, v in e.items() if k not in ("at", "id", "kind")}
        for e in w.call(w.core.events_for, "run", run_id)
        if e["kind"] == "run.account_fallback"
    ]


def _delivery(w: World, a: Agents, seen: set[str], title: str, reviewer: str):
    """Admit (a Claude reviewer), plan, approve the gate: the build run."""
    w.admit(title, f"Make POST /queue answer 409 ({title}).", review=reviewer)
    _, prun = open_run(w, "plan", seen)
    a.plan(prun)
    a.finish(prun)
    gate = w.wait(w.question, "the plan gate")
    r = w.answer(gate["id"], {"action": "approve"})
    assert r.status_code == 200, r.text
    return prun, open_run(w, "build", seen)[1]


def _run(w: World, run_id: str) -> dict:
    run = w.call(w.core.get_run, run_id)
    return {k: getattr(run, k) for k in ("id", "runtime", "account", "status")}


def test_account_fallback(tmp_path, monkeypatch):
    w = FallbackWorld(tmp_path, monkeypatch)
    path = w.cfg / "switchboard.yaml"
    data = yaml.safe_load(path.read_text())
    data["codex_model"] = CODEX_DEFAULT
    path.write_text(yaml.safe_dump(data))
    w.start()
    try:
        a = Agents(w)
        seen: set[str] = set()
        spec = PersonaSpec(
            name="claude reviewer",
            role="review",
            runtime="claude",
            model=REVIEW_MODEL,
            capability="read_only",
        )
        reviewer = w.call(persona_store.create_persona, w.core, spec).id
        claude, codex = w.fake("claude"), w.fake("codex")

        # A. claude-b and codex-a cool while the build runs: the review runs
        #    on the builder's account, fresh.
        prun, brun = _delivery(w, a, seen, "Fallback A", reviewer)
        _cool(w, "claude-b", 3)
        _cool(w, "codex-a", 3)
        a.build(brun, files=QUEUE_FILES, message="queue: 409 for a locked task")
        a.finish(brun)
        _, rrun = open_run(w, "review", seen)
        assert rrun["account"] == brun["account"]
        assert rrun["runtime"] == "claude"
        assert rrun["id"] in [s.run_id for s, _ in claude.started]
        assert rrun["id"] not in [s.run_id for s, _ in claude.resumed]
        assert rrun["session_id"] != brun["session_id"]
        fell_a = _fallbacks(w, rrun["id"])
        assert len(fell_a) == 1 and fell_a[0]["same_account"] is True
        assert fell_a[0]["runtime"] == fell_a[0]["wanted_runtime"] == "claude"
        assert _fallbacks(w, brun["id"]) == _fallbacks(w, prun["id"]) == []
        spec_a = next(s for s, _ in claude.started if s.run_id == rrun["id"])
        assert spec_a.model == REVIEW_MODEL  # its own runtime: its own model
        a.review(rrun, verdict="approved")
        a.finish(rrun)
        w.wait(lambda: w.workflow()["status"] == "delivered", "A delivered", 60)
        same = wf_events(w, "review.same_account")
        cand = w.call(records.candidates_of, w.core, w.wf_id)[-1]
        vd = w.call(records.verdicts_of, w.core, cand.id)[-1]
        assert [(e["verdict_id"], e["account"]) for e in same] == [
            (vd.id, brun["account"])
        ]
        w.record(
            "A no independent account ready: the review runs on the builder's,"
            " fresh, and its verdict says so",
            build_run=_run(w, brun["id"]),
            review_run=_run(w, rrun["id"]),
            review_resumed=False,
            review_model=spec_a.model,
            fallback=fell_a,
            same_account=[
                {k: e[k] for k in ("verdict_id", "step_id", "run_id", "account")}
                for e in same
            ],
            verdict=[vd.id, vd.verdict, vd.account],
        )

        # B. the cooldowns end; claude-b cools again, codex-a is free: the
        #    review runs on codex-a with Codex's default model.
        w.clock.advance(timedelta(hours=3, minutes=1))
        _cool(w, "claude-b", 6)
        prun, brun = _delivery(w, a, seen, "Fallback B", reviewer)
        a.build(brun, files=QUEUE_FILES, message="queue: 409 for a locked task")
        a.finish(brun)
        _, rrun = open_run(w, "review", seen)
        assert rrun["runtime"] == "codex" and rrun["account"] == "codex-a"
        spec_b, _ = next((s, p) for s, p in codex.started if s.run_id == rrun["id"])
        assert spec_b.model == CODEX_DEFAULT
        snap = w.call(w.core.get_run, rrun["id"]).persona_json
        assert '"runtime": "codex"' in snap and REVIEW_MODEL not in snap
        fell_b = _fallbacks(w, rrun["id"])
        assert len(fell_b) == 1 and fell_b[0]["same_account"] is False
        assert fell_b[0]["model"] == CODEX_DEFAULT
        a.review(rrun, verdict="approved")
        a.finish(rrun)
        w.wait(lambda: w.workflow()["status"] == "delivered", "B delivered", 60)
        assert wf_events(w, "review.same_account") == []
        w.record(
            "B claude-b cools, codex-a is free: the review runs on Codex with"
            " its default model",
            build_run=_run(w, brun["id"]),
            review_run=_run(w, rrun["id"]),
            review_model=spec_b.model,
            fallback=fell_b,
            same_account=[],
        )

        # C. claude-b's cooldown ends and its 99% readings are stale; claude-a
        #    cools: the plan runs on claude-b, no fallback.
        w.clock.advance(timedelta(hours=6, minutes=1))
        now = w.clock.now
        w.call(
            account_state.record_usage,
            w.core,
            "claude-b",
            [
                UsageWindow("weekly", 99, now - timedelta(minutes=1)),
                UsageWindow("session", 99, None, seen_at=now - timedelta(hours=7)),
            ],
        )
        _cool(w, "claude-a", 2)
        w.admit("Fallback C", "Make POST /queue answer 409 (C).", review=reviewer)
        _, prun = open_run(w, "plan", seen)
        assert prun["runtime"] == "claude" and prun["account"] == "claude-b"
        assert _fallbacks(w, prun["id"]) == []
        w.record(
            "C stale readings do not block: the plan runs on claude-b",
            plan_run=_run(w, prun["id"]),
            fallback=[],
        )

        # D. no Claude account is ready (claude-a cools, claude-b runs C's
        #    plan): D's plan runs on codex-a. Then claude-a is free again, but
        #    the revision reuses the plan checkout Codex ran in: it stays on
        #    Codex (the runtime lock), resumed on the same account.
        w.admit("Fallback D", "Make POST /queue answer 409 (D).", review=reviewer)
        _, drun = open_run(w, "plan", seen)
        assert drun["runtime"] == "codex" and drun["account"] == "codex-a"
        fell_d = _fallbacks(w, drun["id"])
        assert [(f["cause"], f["model"]) for f in fell_d] == [
            ("capacity", CODEX_DEFAULT)
        ]
        a.plan(drun)
        a.finish(drun)
        gate = w.wait(w.question, "D's plan gate")
        w.clock.advance(timedelta(hours=2, minutes=1))
        r = w.answer(
            gate["id"], {"action": "request_changes", "feedback": "cover 202 too"}
        )
        assert r.status_code == 200, r.text
        _, rev = open_run(w, "plan", seen)
        assert rev["runtime"] == "codex" and rev["account"] == "codex-a"
        assert rev["id"] in [s.run_id for s, _ in codex.resumed]
        fell_rev = _fallbacks(w, rev["id"])
        assert [f["cause"] for f in fell_rev] == ["workspace"]
        w.record(
            "D no Claude account: the plan runs on Codex; its revision stays"
            " with the checkout's runtime",
            plan_run=_run(w, drun["id"]),
            plan_fallback=fell_d,
            revision_run=_run(w, rev["id"]),
            revision_resumed=True,
            revision_fallback=fell_rev,
        )
        w.write_artifact("account_fallback")
    finally:
        w.stop()
