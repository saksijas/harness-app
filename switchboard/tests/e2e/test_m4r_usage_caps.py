"""M4R Task 16, scenario 7: usage and caps (spec §15 row 7; R12-R15,
F13-F15).

Usage enters only through the runtimes: the REAL ClaudeRuntime reads
ResultMessages from a scripted Claude CLI (running totals over turns, two
models in one result, a ConversationResetMessage, a total that goes down),
the REAL CodexRuntime reads `thread/tokenUsage/updated` from the scripted
app-server, and FakeRuntime sessions report samples the way both do. Core
turns them into `run_usage` deltas and `task_budgets` totals; the daemon's
own tick (driven by the test on the scripted clock) adds agent time and
checks the caps.

Worlds (one artifact, `m4r_usage_caps`, `worlds.<name>`):
- usage: one delivery (Claude plan and build, Codex review, a correction
  cycle, delivered): every row and the task's totals after every sample,
  exactly. The correction resumes the builder's Claude session in a new run,
  and its first result carries the session's totals so far: only what that
  run added may count (this world found Core counting it all again; fixed
  in Task 16, see test_usage.py (18)-(20));
- token_cap: a Codex builder's correction crosses the token cap mid-turn:
  interrupt, stop, ONE question (extend_budget / publish_draft / manual /
  cancel, top runs); the cost cap, reached by the interrupted turn's last
  usage, asks nothing while that question waits; Extend -> an extension row
  and a checkpoint restart, which meets the cost cap at its start and asks
  about that one only then; Extend again -> the restart runs;
- agent_time: the agent-time cap from the clock: 10 planning minutes count,
  an hour on the plan gate does not, the build stops at 30 agent-minutes;
  Extend -> a restart from a checkpoint;
- start_and_manual: a review that would start over the token cap asks
  instead of starting; a manual run over the cap gets retry / stop, and
  retry extends and continues in a fresh session;
- regression: running totals summed instead of diffed (a deliberate
  regression in Core's usage arithmetic) is caught by the same checks the
  usage world passes.

Ways it can fail, written before the test:
1. running totals summed (a turn counted again at every result, or a
   session resumed by a later run counted again from its start), a reset
   or a total that went down recorded as a negative delta, two models of
   one result not summed, cache reads counted toward the token cap;
2. Codex's missing cost read as zero (the task's cost "complete");
3. a cap reached mid-run that does not interrupt, stops silently (no
   question) or asks twice (a run question beside the workflow one, or a
   second question on a later tick or for a second cap kind);
4. the question's body without the cap, the used and allowed values, the
   top runs, or publish_draft while a candidate exists;
5. Extend adds no `budget_extensions` row, resumes the capped session, or
   restarts without the checkpoint;
6. agent time counted while the delivery waits on the plan gate, or not
   counted while a run runs;
7. a step that would start over a cap starts (a run, a session) instead of
   asking;
8. a manual run over a cap keeps running or gets the workflow's actions;
   its retry resumes the capped session without extending.
"""

import json
from pathlib import Path

import pytest

from switchboard.core import persona_store
from switchboard.core import usage as usage_mod
from switchboard.core.personas import PersonaSpec
from switchboard.runtimes.base import UsageSample
from tests.e2e.m4_harness import (
    CHANGE,
    codex_received,
    codex_script,
    open_run,
    packet,
    verdict_write,
    write_world_artifact,
)
from tests.e2e.m4r_harness import (
    M4R16World,
    claude_reset,
    claude_result,
    segment_alias,
)

ARTIFACT = "m4r_usage_caps"
TITLE = "Queue answers 409"
BODY = "Make POST /queue on a runtime-locked task answer 409."
COUNTERS = (
    "input_tokens",
    "output_tokens",
    "cache_read_tokens",
    "cache_write_tokens",
    "reasoning_tokens",
)
CODEX_PRICES = {"input": 1.25, "cached_input": 0.125, "output": 10.0}


# --- checks shared by every world (and the regression) ------------------------


def row_facts(r: dict) -> dict:
    """One run_usage row as the artifact keeps it."""
    return {
        "step": r["step_kind"] or "manual",
        "runtime": r["runtime"],
        "segment": segment_alias(r["segment"]),
        "seq": r["seq"],
        "counts": [r[c] for c in COUNTERS],
        "cost_usd": None if r["cost_usd"] is None else round(r["cost_usd"], 6),
        "cost_source": r["cost_source"],
    }


def counted(counts: list[int]) -> int:
    """Tokens toward the cap: uncached input + output + cache writes."""
    return counts[0] + counts[1] + counts[3]


class Ledger:
    """What the task's usage must be, kept by the test from the samples it
    sent (never read back from Core first): `expect` names the rows a sample
    must have added; `check` compares Core's rows and totals with it."""

    def __init__(self, w: M4R16World, task_id: str) -> None:
        self.w, self.task_id = w, task_id
        self.rows: list[tuple[list[int], float | None, str]] = []
        self.complete = True
        self.after: list[dict] = []  # the totals after each check

    def expect(
        self, counts: list[int], cost: float | None, source: str = "reported"
    ) -> None:
        self.rows.append((counts, cost, source))
        if source == "none":
            self.complete = False

    @property
    def tokens(self) -> int:
        return sum(counted(c) for c, _, _ in self.rows)

    @property
    def cost(self) -> float:
        return round(sum(x or 0.0 for _, x, _ in self.rows), 6)

    def check(self, label: str) -> list[dict]:
        rows = self.w.usage_rows(self.task_id)
        got = [
            ([r[c] for c in COUNTERS], r["cost_usd"], r["cost_source"]) for r in rows
        ]
        want = [(c, x, s) for c, x, s in self.rows]
        assert len(got) == len(want), f"{label}: {len(got)} rows, want {len(want)}"
        for i, ((gc, gx, gs), (wc, wx, ws)) in enumerate(zip(got, want, strict=True)):
            assert gc == wc, f"{label}: row {i + 1} counts {gc}, want {wc}"
            assert gs == ws, f"{label}: row {i + 1} cost source {gs}, want {ws}"
            assert (gx is None) == (wx is None), f"{label}: row {i + 1} cost {gx}"
            if wx is not None:
                assert gx == pytest.approx(wx), f"{label}: row {i + 1} cost {gx}"
        b = self.w.budget_row(self.task_id)
        assert b["tokens"] == self.tokens, (
            f"{label}: task tokens {b['tokens']}, want {self.tokens}"
        )
        assert b["cost_usd"] == pytest.approx(self.cost), (
            f"{label}: task cost {b['cost_usd']}, want {self.cost}"
        )
        assert bool(b["cost_complete"]) is self.complete, f"{label}: cost_complete"
        totals = {
            "after": label,
            "tokens": b["tokens"],
            "cost_usd": round(b["cost_usd"], 6),
            "cost_complete": bool(b["cost_complete"]),
        }
        self.after.append(totals)
        return [row_facts(r) for r in rows]


def codex_usage(inp: int, cached: int, out: int, reasoning: int) -> dict:
    """A `thread/tokenUsage/updated` step of the scripted app-server: the
    thread's running total (`total`), as codex-cli 0.159.3 sends it."""
    total = {
        "inputTokens": inp,
        "cachedInputTokens": cached,
        "outputTokens": out,
        "reasoningOutputTokens": reasoning,
        "totalTokens": inp + out,
    }
    return {"token_usage": {"total": total, "last": total}}


def build_json(w: M4R16World, run: dict, head: str | None = None) -> None:
    step_id = run["step_id"]
    w.agents.write(
        run,
        "build.json",
        {
            "schema": "switchboard.build/1",
            "step_id": step_id,
            "summary_plain": "Built the change and its test.",
            "claimed_head_sha": head,
            "tests_run": [],
            "addressed": [],
            "blockers": [],
        },
    )


# --- world: usage -------------------------------------------------------------------


def verdict_with(
    verdict: str, packets: list[dict], resolved: list[dict] | None = None
) -> dict:
    """A scripted Codex reviewer's verdict.json (its binding filled in by the
    app-server from the prompt), with `packets` and `resolved`."""
    step = verdict_write(verdict)
    body = json.loads(step["write"]["text"])
    body["packets"] = packets
    body["resolved"] = resolved or []
    return {"write": {**step["write"], "text": json.dumps(body)}}


def second_launch(w: M4R16World, turn: list[dict]) -> None:
    """The scripted app-server's next process (launch 2) runs `turn`: the
    script file is read when a process starts, so it can be written once
    the test knows what the second review must echo."""
    path = w.tmp / "accounts" / "codex-a" / "fake_script.json"
    script = json.loads(path.read_text())
    script["launches"][1] = {"turns": [turn]}
    path.write_text(json.dumps(script))


def test_m4r_usage_caps_exact_usage(tmp_path, monkeypatch):
    w = M4R16World(
        tmp_path,
        monkeypatch,
        claude="scripted",
        codex_runtime="app_server",
        delivery={"output_retries": 3},
    )
    hold = {"wait_interrupt": True}  # the review is held until the test looked
    p1 = packet("p1", "core/queue.py", (1, 2), "Answer 202 when the task is free.")
    codex_script(
        w,
        {
            "launches": [
                {
                    "turns": [
                        [
                            hold,
                            codex_usage(8000, 3000, 900, 300),
                            codex_usage(12000, 5000, 1500, 500),
                            verdict_with("corrections_required", [p1]),
                        ]
                    ]
                },
                {"turns": [[hold]]},  # written in step 4 (second_launch)
            ]
        },
    )
    w.start()
    try:
        seen: set[str] = set()
        tid = w.admit(TITLE, BODY)
        led = Ledger(w, tid)

        # 1. (1) the planner: a turn without its output (a follow-up), a
        # mid-session /clear (the CLI zeroes the totals: a segment of its
        # own), then a total that went down with no reset message (another
        # new segment, never a negative delta); the plan is accepted
        _, prun = open_run(w, "plan", seen)
        pcli = w.claude.of(prun)
        plan = {"in": 1200, "out": 300, "cache_read": 4000, "cache_write": 500}
        w.claude.send(prun, claude_result("s-plan", plan, cost=0.05))
        led.expect([1200, 300, 4000, 500, 0], 0.05)
        led.check("plan turn 1")
        w.claude.send(
            prun,
            claude_reset("s-plan"),
            claude_result("s-plan", {"in": 300, "out": 80}, cost=0.03),
        )
        led.expect([300, 80, 0, 0, 0], 0.03)
        led.check("plan turn 2 (after a reset)")
        w.agents.plan(prun)
        w.claude.send(prun, claude_result("s-plan", {"in": 100, "out": 40}, cost=0.01))
        led.expect([100, 40, 0, 0, 0], 0.01)
        rows = led.check("plan turn 3 (a total that went down)")
        assert len(pcli.queries) == 3  # the prompt and two follow-ups
        gate = w.wait(w.question, "the plan gate")
        assert w.answer(gate["id"], {"action": "approve"}).status_code == 200
        w.record(
            "1 the plan: a reset and a total that went down, each its own segment",
            rows=rows,
            totals=led.after[:],
            queries=len(pcli.queries),
        )

        # 2. the builder: two turns of one session; the second result's
        # running totals (over two models) grew: a delta
        _, brun = open_run(w, "build", seen)
        cli = w.claude.of(brun)
        b1 = {"in": 2000, "out": 500, "cache_read": 10000, "cache_write": 1000}
        w.claude.send(brun, claude_result("s-build", {**b1, "thinking": 100}, cost=0.2))
        led.expect([2000, 500, 10000, 1000, 100], 0.2)
        led.check("build turn 1")
        assert len(cli.queries) == 2  # the prompt, then the follow-up
        head = w.agents.build(
            brun, files=CHANGE, message="queue: 409 for a locked task"
        )
        opus = {"in": 2600, "out": 700, "cache_read": 15000, "cache_write": 1000}
        haiku = {"in": 400, "out": 100}
        w.claude.send(
            brun,
            claude_result("s-build", {**opus, "thinking": 150}, haiku, cost=0.35),
        )
        led.expect([1000, 300, 5000, 0, 50], 0.15)
        rows = led.check("build turn 2 (two models)")
        w.record(
            "2 the build: two turns of one session, the second over two models",
            rows=rows[3:],
            totals=led.after[3:],
            queries=len(cli.queries),
            session=w.run_of(brun["step_id"])["session_id"],
            head=head,
        )

        # 3. (2) the Codex reviewer: deltas of its thread's running total,
        # unpriced; it asks for a correction
        _, rrun = open_run(w, "review", seen, 60)
        assert rrun["runtime"] == "codex"
        w.call(w.runtimes["codex"].interrupt, rrun["id"])  # release its turn
        cstep, crun = open_run(w, "build", seen, 60)
        assert cstep["purpose"] == "correction"
        led.expect([5000, 900, 3000, 0, 300], None, "none")
        led.expect([2000, 600, 2000, 0, 200], None, "none")
        rows = led.check("review samples 1 and 2")
        w.record(
            "3 the Codex review: deltas of its thread's total, cost unknown",
            rows=rows[-2:],
            totals=led.after[-1],
            verdict=[v[0] for v in w.snapshot()["verdicts"]],
        )

        # 4. (1) the correction resumes the builder's session in a new run:
        # the CLI's first result carries the session's totals so far, so
        # only what this run added is counted (never the build's turns again)
        ccli = w.claude.of(crun)
        assert ccli.options.resume == "s-build"
        assert crun["session_id"] == "s-build"
        opus2 = {"in": 3100, "out": 900, "cache_read": 20000, "cache_write": 1200}
        ref = cstep["input"]["correction_set"]["packets"][0]["ref"]
        resolved = [{"packet_id": ref, "status": "resolved", "note": "202 now"}]
        second_launch(
            w,
            [
                hold,
                codex_usage(4000, 1000, 600, 100),
                verdict_with("approved", [], resolved),
            ],
        )
        w.agents.build(
            crun,
            files={"core/queue.py": CHANGE["core/queue.py"] + "# free: 202\n"},
            message="queue: 202 when free",
            addressed=[{"packet_id": ref, "status": "fixed", "note": "202"}],
        )
        w.claude.send(
            crun,
            claude_result("s-build", {**opus2, "thinking": 200}, haiku, cost=0.5),
        )
        led.expect([500, 200, 5000, 200, 50], 0.15)
        rows = led.check("the correction's first result (a resumed session)")
        w.record(
            "4 the correction resumes the session: only its own tokens count",
            rows=rows[-1:],
            totals=led.after[-1],
            resumed_session=ccli.options.resume,
            same_session_as_the_build=crun["session_id"] == "s-build",
        )

        # 5. the second review (a fresh Codex thread), approved: delivered
        _, r2run = open_run(w, "review", seen, 60)
        w.call(w.runtimes["codex"].interrupt, r2run["id"])
        w.wait(lambda: w.workflow()["status"] == "delivered", "delivered", 90)
        w.settle()
        led.expect([3000, 600, 1000, 0, 100], None, "none")
        rows = led.check("the second review")
        all_rows = w.usage_rows(tid)
        b = w.budget_row(tid)
        segments = list(dict.fromkeys(segment_alias(r["segment"]) for r in all_rows))
        w.record(
            "5 delivered: every sample counted once",
            rows=rows[-1:],
            totals=led.after[-1],
            segments_in_order=segments,
            cache_read_tokens_recorded=sum(r["cache_read_tokens"] for r in all_rows),
            cache_read_tokens_counted=b["tokens"]
            - sum(counted([r[c] for c in COUNTERS]) for r in all_rows),
            workflow=w.workflow()["status"],
        )
        write_world_artifact(w, ARTIFACT, "usage")
    finally:
        w.stop()


# --- world: token_cap ----------------------------------------------------------------


def cap_facts(q: dict) -> dict:
    """A cap question as the artifact keeps it."""
    body = q["body"]
    plan = body.get("plan") or {}
    return {
        "kind": q["kind"],
        "error_kind": body["error_kind"],
        "labels": body["labels"],
        "cap": body["cap"],
        "reached": body["reached"],
        "actions": body["actions"],
        "extend": body["extend"],
        "top_runs": [
            [
                r["step_kind"] or "manual",
                r["runtime"],
                r["account"],
                r["tokens"],
                None if r["cost_usd"] is None else round(r["cost_usd"], 6),
            ]
            for r in body["top_runs"]
        ],
        "cost_note": body["cost_note"],
        "detail": body["detail"],
        "plan": {k: [v["next"], v["purpose"]] for k, v in plan.items()},
    }


def pending_ids(w: M4R16World, task_id: str) -> list[str]:
    return [q["id"] for q in w.questions_for(task_id) if q["status"] == "pending"]


def usage_count(w: M4R16World, task_id: str, n: int) -> None:
    w.wait(lambda: len(w.usage_rows(task_id)) >= n, f"{n} usage rows", 30)


def codex_log_path(w: M4R16World) -> Path:
    return w.tmp / "accounts" / "codex-a" / "fake.log"


def codex_turn_texts(w: M4R16World) -> list[str]:
    """Every turn/start text the scripted app-server received, in order."""
    return [
        "".join(i.get("text", "") for i in p.get("input") or [])
        for p in codex_received(codex_log_path(w), "turn/start")
    ]


def test_m4r_usage_caps_token_cap_mid_run(tmp_path, monkeypatch):
    w = M4R16World(
        tmp_path,
        monkeypatch,
        codex_runtime="app_server",
        budget={
            "max_task_tokens": 100_000,
            "max_task_cost_usd": 0.40,
            "extend_percent": 50,
            "codex_usd_per_mtok": CODEX_PRICES,
        },
    )
    hold = {"wait_interrupt": True}
    codex_script(
        w,
        {
            "launches": [
                {"turns": [[codex_usage(30_000, 10_000, 4_000, 1_000), hold]]},
                {
                    # The correction resumes the build's thread: its total
                    # continues the build's (Core counts the difference).
                    "turns": [
                        [
                            codex_usage(120_000, 30_000, 12_000, 3_000),
                            hold,  # released by Switchboard's cap interrupt
                            codex_usage(130_000, 30_000, 13_000, 3_500),
                        ]
                    ]
                },
                {"turns": [[hold]]},
            ]
        },
    )
    w.start()
    w.manager.cap_interrupt_seconds = 20.0  # real seconds; the turn ends sooner
    try:
        a, seen = w.agents, set()
        claude = w.fake("claude")
        log = codex_log_path(w)

        def persona(name: str, role: str, runtime: str, capability: str) -> str:
            spec = PersonaSpec(
                name=name, role=role, runtime=runtime, capability=capability
            )
            return w.call(lambda: persona_store.create_persona(w.core, spec).id)

        tid = w.admit(
            TITLE,
            BODY,
            build=persona("Codex builder", "build", "codex", "build"),
            review=persona("Claude reviewer", "review", "claude", "read_only"),
        )
        led = Ledger(w, tid)

        def report(run: dict, inp: int, out: int, cost: float) -> None:
            sample = UsageSample(
                segment=f"{run['id']}:s-1", seq=1, kind="running_total",
                input_tokens=inp, output_tokens=out, cache_read_tokens=0,
                cache_write_tokens=0, reasoning_tokens=0, cost_usd=cost,
            )  # fmt: skip
            w.call(claude.report_usage, run["id"], sample)

        # 1. plan (Claude), build (Codex, priced), review (Claude): under caps
        _, prun = open_run(w, "plan", seen)
        report(prun, 2_000, 1_000, 0.05)
        led.expect([2_000, 1_000, 0, 0, 0], 0.05)
        a.plan(prun)
        a.finish(prun)
        gate = w.wait(w.question, "the plan gate")
        assert w.answer(gate["id"], {"action": "approve"}).status_code == 200
        _, brun = open_run(w, "build", seen, 60)
        assert brun["runtime"] == "codex"
        usage_count(w, tid, 2)
        led.expect([20_000, 4_000, 10_000, 0, 1_000], 0.06625, "estimated")
        a.build(brun, files=CHANGE, message="queue: 409 for a locked task")
        w.call(w.runtimes["codex"].interrupt, brun["id"])  # the turn ends
        _, rrun = open_run(w, "review", seen, 60)
        report(rrun, 4_000, 1_000, 0.10)
        led.expect([4_000, 1_000, 0, 0, 0], 0.10)
        a.review(
            rrun,
            verdict="corrections_required",
            packets=[packet("p1", "core/queue.py", (1, 2), "Answer 202 when free.")],
        )
        a.finish(rrun)
        cstep, crun = open_run(w, "build", seen, 60)
        assert cstep["purpose"] == "correction" and crun["runtime"] == "codex"
        usage_count(w, tid, 4)
        led.expect([70_000, 8_000, 20_000, 0, 2_000], 0.17, "estimated")
        led.check("the correction's first usage: 110,000 of 100,000")
        assert w.question() is None  # nothing has looked yet: the next tick

        # 2. (3) the tick: interrupt, the turn's last usage, stop, ONE question
        interrupts = len(codex_received(log, "turn/interrupt"))
        assert w.tick(seconds=30) == []  # no heartbeat verdict
        interrupts = len(codex_received(log, "turn/interrupt")) - interrupts
        assert interrupts == 1
        led.expect([10_000, 1_000, 0, 0, 500], 0.0225, "estimated")
        rows = led.check("the interrupted turn's last usage")
        q = w.question()
        assert q is not None, "a silent stop"
        facts = cap_facts(q)
        assert facts["cap"] == {"kind": "tokens", "used": 121_000, "cap": 100_000}
        assert facts["reached"] == "run" and facts["labels"] == "budget"
        assert facts["actions"] == [
            "extend_budget",
            "publish_draft",
            "manual",
            "cancel",
        ]
        assert [r[0] for r in facts["top_runs"]] == ["build", "build", "review"]
        assert [r[3] for r in facts["top_runs"]] == [89_000, 24_000, 5_000]
        assert facts["plan"]["extend_budget"] == ["build", "restart"]
        assert facts["plan"]["publish_draft"] == ["publish", "initial"]
        # M4R final fix P (P3): the keyboard Telegram was sent for the cap
        # question: Take over and Cancel on rows of their own, Extend first.
        keyboard = w.keyboard(q)
        assert keyboard == [
            ["Extend by 50% and continue"],
            ["Take over"],
            ["Cancel delivery"],
            ["Publish draft (not approved)"],
        ]
        # end M4R final fix P
        stopped = w.run_of(cstep)
        assert stopped["status"] == "stopped"
        assert w.call(w.runtimes["codex"].session_pid, crun["id"]) is None
        assert not any(x["scope"] == "run" for x in w.questions_for(tid))
        b = w.call(usage_mod.budget, w.core, tid, w.config.settings.budget)
        assert b.cost_usd >= b.cap_cost_usd  # the cost cap is reached too
        # (3) later ticks, with both caps reached: nothing more is asked
        assert w.tick(seconds=90) == []
        assert pending_ids(w, tid) == [q["id"]]
        assert len(w.task_events(tid, "budget.cap_reached")) == 1
        w.record(
            "1 the correction crosses the token cap mid-turn: one question",
            rows=rows,
            totals=led.after,
            question=facts,
            telegram_keyboard=keyboard,  # M4R final fix P
            run=[stopped["status"], stopped["runtime"]],
            run_status_events=[
                [e.get("status"), e.get("error_kind")]
                for e in w.run_events(crun, "run.status")
            ],
            cap_interrupts_sent=interrupts,
            cost_cap_reached_too=[round(b.cost_usd, 6), b.cap_cost_usd],
            pending_after_three_more_ticks=len(pending_ids(w, tid)),
            cap_reached_events=len(w.task_events(tid, "budget.cap_reached")),
        )

        # 3. (5) Extend: an extension row, a restart step; it meets the cost
        # cap at its start and asks about that one now (nothing started)
        launches_before = len(codex_received(log, "initialize"))
        r = w.answer(q["id"], {"action": "extend_budget"})
        assert r.status_code == 200, r.text
        q2 = w.wait(
            lambda: (x := w.question()) and x["id"] != q["id"] and x,
            "the cost cap question",
        )
        f2 = cap_facts(q2)
        assert f2["cap"]["kind"] == "cost_usd" and f2["reached"] == "start"
        assert f2["extend"] == {"kind": "cost_usd", "amount": 0.2, "percent": 50}
        restart = w.step("build", purpose="restart")
        assert restart is not None and restart["state"] == "failed"
        assert restart["run_id"] is None
        assert restart["input"]["restart"]["lineage"] == cstep["id"]
        assert restart["input"]["restart"]["cause"] == "budget"
        assert len(codex_received(log, "initialize")) == launches_before
        exts = w.extensions(tid)
        assert [(e["kind"], e["amount"], e["question_id"]) for e in exts] == [
            ("tokens", 50_000, q["id"])
        ]
        w.record(
            "2 Extend: +50% tokens, a restart that meets the cost cap at its start",
            extensions=exts,
            restart_step={
                "purpose": restart["purpose"],
                "state": restart["state"],
                "cause": restart["input"]["restart"]["cause"],
                "lineage_is_the_correction": restart["input"]["restart"]["lineage"]
                == cstep["id"],
                "of_the_correction": restart["input"]["restart"]["of"] == cstep["id"],
            },
            question=f2,
            codex_processes_started=len(codex_received(log, "initialize")),
        )

        # 4. Extend the cost: the restart runs, in a fresh Codex thread, from
        # the checkpoint
        r = w.answer(q2["id"], {"action": "extend_budget"})
        assert r.status_code == 200, r.text
        rstep, rrun2 = open_run(w, "build", seen, 60)
        assert rstep["purpose"] == "retry"
        w.wait(lambda: len(codex_turn_texts(w)) >= 3, "the restart's turn")
        prompt = codex_turn_texts(w)[-1]
        assert prompt.startswith("You are a fresh session restarting a step")
        exts = w.extensions(tid)
        assert [(e["kind"], e["amount"]) for e in exts] == [
            ("tokens", 50_000),
            ("cost_usd", 0.2),
        ]
        b = w.call(usage_mod.budget, w.core, tid, w.config.settings.budget)
        assert (b.cap_tokens, round(b.cap_cost_usd, 6)) == (150_000, 0.6)
        assert w.question() is None
        w.record(
            "3 Extend the cost: the restart runs from a checkpoint",
            extensions=exts,
            caps_now={"tokens": b.cap_tokens, "cost_usd": round(b.cap_cost_usd, 6)},
            retry_step=[rstep["purpose"], rstep["input"]["purpose_of_retry"]],
            run=[rrun2["runtime"], rrun2["account"]],
            prompt_first_line=prompt.splitlines()[0],
            prompt_has_cap_line="token cap" in prompt.split("<<<DATA", 1)[0],
            codex_threads={
                "started": len(codex_received(log, "thread/start")),
                "resumed": len(codex_received(log, "thread/resume")),
            },
        )
        write_world_artifact(w, ARTIFACT, "token_cap")
    finally:
        w.stop()


# --- world: agent_time -------------------------------------------------------------


def ends_interrupted_turns(w: M4R16World, monkeypatch) -> list[str]:
    """The fake Claude CLI ends a turn it is told to interrupt, as the real
    one does (on the daemon's loop: an async callback, never `w.call`)."""
    fake = w.fake("claude")
    seen: list[str] = []

    async def interrupt(run_id: str) -> None:
        seen.append(run_id)
        fake.interrupted.append(run_id)
        await w.manager.turn_finished(run_id, "interrupted")

    monkeypatch.setattr(fake, "interrupt", interrupt)
    return seen


def agent_minutes(w: M4R16World, task_id: str) -> float:
    return round(w.budget_row(task_id).get("agent_seconds", 0.0) / 60, 2)


def test_m4r_usage_caps_agent_time(tmp_path, monkeypatch):
    w = M4R16World(
        tmp_path,
        monkeypatch,
        heartbeat={"silent_minutes": 120},  # a quiet fake run is not a stall here
        budget={"max_task_minutes": 30},
    )
    w.start()
    w.manager.cap_interrupt_seconds = 10.0
    try:
        a, seen = w.agents, set()
        interrupted = ends_interrupted_turns(w, monkeypatch)
        w.tick(seconds=30)  # the daemon's first tick sets agent time's baseline
        w.mark()
        tid = w.admit(TITLE, BODY)

        # 1. (6) ten minutes of planning count
        _, prun = open_run(w, "plan", seen)
        w.tick(minutes=10)
        marks = [["plan runs", w.minutes(), agent_minutes(w, tid)]]
        assert agent_minutes(w, tid) == 10.0
        a.plan(prun)
        a.finish(prun)
        gate = w.wait(w.question, "the plan gate")
        # an hour on the plan gate counts nothing
        w.tick(minutes=60)
        marks.append(["plan gate waits", w.minutes(), agent_minutes(w, tid)])
        assert agent_minutes(w, tid) == 10.0 and w.question()["id"] == gate["id"]
        assert w.answer(gate["id"], {"action": "approve"}).status_code == 200

        # 2. the build runs until the task's agent time reaches 30 minutes
        bstep, brun = open_run(w, "build", seen)
        started = w.minutes()
        for _ in range(60):
            w.tick(seconds=30)
            if w.question() is not None:
                break
        q = w.question()
        assert q is not None, "a silent stop, or no stop at all"
        marks.append(["build runs", w.minutes(), agent_minutes(w, tid)])
        assert w.minutes() - started == 20.0 and agent_minutes(w, tid) == 30.0
        facts = cap_facts(q)
        assert facts["cap"] == {"kind": "minutes", "used": 30.0, "cap": 30.0}
        assert facts["actions"] == ["extend_budget", "manual", "cancel"]
        assert interrupted == [brun["id"]]
        assert w.run_of(bstep)["status"] == "stopped"
        w.record(
            "1 agent time: planning counts, the plan gate does not, the cap stops",
            minute_marks=marks,
            build_minutes_to_the_cap=w.minutes() - started,
            question=facts,
            interrupted=[brun["id"]],
            run=w.run_of(bstep)["status"],
        )

        # 3. (5) Extend: +15 agent-minutes and a restart from a checkpoint
        r = w.answer(q["id"], {"action": "extend_budget"})
        assert r.status_code == 200, r.text
        rstep, rrun = open_run(w, "build", seen)
        assert rstep["purpose"] == "restart"
        [entry] = w.prompts_for(rrun)
        assert entry["how"] == "start" and entry["session_id"] is None
        prompt = entry["prompt"]
        assert prompt.startswith("You are a fresh session restarting a step")
        exts = w.extensions(tid)
        assert [(e["kind"], e["amount"]) for e in exts] == [("minutes", 15.0)]
        assert w.tick(minutes=5) == [] and w.question() is None
        w.record(
            "2 Extend: +15 agent-minutes, a restart from a checkpoint",
            extensions=exts,
            restart=[rstep["purpose"], rstep["input"]["restart"]["cause"]],
            fresh_session=entry["session_id"] is None,
            same_worktree=rrun["worktree"] == brun["worktree"],
            prompt_first_line=prompt.splitlines()[0],
            prompt_has_cap_line="agent-time cap" in prompt.split("<<<DATA", 1)[0],
            agent_minutes_five_minutes_later=agent_minutes(w, tid),
        )
        write_world_artifact(w, ARTIFACT, "agent_time")
    finally:
        w.stop()


# --- world: start_and_manual -----------------------------------------------------


def report(w: M4R16World, run_id: str, tokens: int, cost: float) -> None:
    """The fake Claude CLI's turn result: one running total for the run."""
    sample = UsageSample(
        segment=f"{run_id}:s-1", seq=1, kind="running_total",
        input_tokens=tokens, output_tokens=0, cache_read_tokens=0,
        cache_write_tokens=0, reasoning_tokens=0, cost_usd=cost,
    )  # fmt: skip
    w.call(w.fake("claude").report_usage, run_id, sample)


def test_m4r_usage_caps_start_over_cap_and_manual_run(tmp_path, monkeypatch):
    w = M4R16World(tmp_path, monkeypatch, budget={"max_task_tokens": 10_000})
    w.start()
    w.manager.cap_interrupt_seconds = 10.0
    try:
        a, seen = w.agents, set()
        interrupted = ends_interrupted_turns(w, monkeypatch)
        claude, codex = w.fake("claude"), w.fake("codex")

        # 1. (7) the build's last result crosses the cap with no tick
        # between: the review would start over it and asks instead
        tid = w.admit(TITLE, BODY)
        _, prun = open_run(w, "plan", seen)
        report(w, prun["id"], 1_000, 0.01)
        a.plan(prun)
        a.finish(prun)
        gate = w.wait(w.question, "the plan gate")
        assert w.answer(gate["id"], {"action": "approve"}).status_code == 200
        _, brun = open_run(w, "build", seen)
        a.build(brun, files=CHANGE, message="queue: 409 for a locked task")
        report(w, brun["id"], 11_000, 0.3)
        a.finish(brun)
        q = w.wait(w.question, "the cap question at the review's start", 60)
        review = w.step("review")
        assert review["state"] == "failed" and review["run_id"] is None
        assert review["workspace_id"] is None and codex.started == []
        assert w.call(w.core.held_reservation, tid) is None
        facts = cap_facts(q)
        assert facts["reached"] == "start"
        assert facts["cap"] == {"kind": "tokens", "used": 12_000, "cap": 10_000}
        assert facts["actions"] == [
            "extend_budget",
            "publish_draft",
            "manual",
            "cancel",
        ]
        assert facts["plan"]["extend_budget"] == ["review", "retry"]
        w.record(
            "1 a review that would start over the token cap asks instead",
            question=facts,
            review_step=[review["state"], review["run_id"], review["workspace_id"]],
            codex_sessions_started=len(codex.started),
        )

        # 2. (8) a manual run over the cap: one run question, retry / stop
        task = w.call(
            w.core.create_task, "Fix login", "app", body="The login form drops it."
        )
        run = w.call(w.manager.start_task, task.id)
        assert run is not None and run.step_id is None
        report(w, run.id, 10_500, 0.2)
        assert w.tick(seconds=30) == []
        rq = w.call(w.core.pending_question_for, run.id)
        assert rq is not None, "a silent stop"
        mq = w.api("GET", f"/api/questions/{rq.id}").json()
        mfacts = cap_facts(mq)
        assert mfacts["actions"] == ["retry", "stop"] and mfacts["plan"] == {}
        assert mfacts["cap"] == {"kind": "tokens", "used": 10_500, "cap": 10_000}
        # M4R final fix P (P3): a manual run's cap keyboard, one label a row.
        mkeyboard = w.keyboard(rq.id)
        assert mkeyboard == [
            ["Extend by 50% and continue"],
            ["Stop: the worktree is kept for you"],
        ]
        # end M4R final fix P
        assert interrupted == [run.id] and run.id in claude.closed
        statuses = [
            [e.get("status"), e.get("error_kind")]
            for e in w.run_events(run.id, "run.status")
        ]
        assert ["failed", "budget"] in statuses
        assert pending_ids(w, tid) == [q["id"]]  # the delivery's, unchanged
        resumed = len(claude.resumed)
        r = w.answer(rq.id, {"action": "retry"})
        assert r.status_code == 200, r.text
        assert len(claude.resumed) == resumed + 1
        spec, prompt = claude.resumed[-1]
        assert spec.session_id is None  # a fresh session, never the capped one
        assert prompt.startswith("# Task: Fix login")
        exts = w.extensions(task.id)
        assert [(e["kind"], e["amount"], e["question_id"]) for e in exts] == [
            ("tokens", 5_000, rq.id)
        ]
        assert w.call(w.core.get_run, run.id).status == "running"
        w.record(
            "2 a manual run over the cap: retry extends, a fresh session",
            question=mfacts,
            telegram_keyboard=mkeyboard,  # M4R final fix P
            run_status_events=statuses,
            extensions=exts,
            fresh_session=spec.session_id is None,
            prompt_first_line=prompt.splitlines()[0],
            prompt_has_cap_line="token cap" in prompt,
            delivery_question_still_pending=pending_ids(w, tid) == [q["id"]],
        )
        write_world_artifact(w, ARTIFACT, "start_and_manual")
    finally:
        w.stop()


# --- world: regression ------------------------------------------------------------


def test_m4r_usage_caps_catches_summed_running_totals(tmp_path, monkeypatch):
    """A deliberate regression: Core forgets the segment's previous total,
    so every running total is counted in full (summed). The usage world's
    own checks must fail on it."""
    monkeypatch.setattr(
        usage_mod, "_baseline", lambda core, run_id, segment: usage_mod._Baseline()
    )
    w = M4R16World(tmp_path, monkeypatch, claude="scripted")
    w.start()
    try:
        seen: set[str] = set()
        tid = w.admit(TITLE, BODY)
        led = Ledger(w, tid)
        _, prun = open_run(w, "plan", seen)
        w.claude.send(prun, claude_result("s-plan", {"in": 1000, "out": 200}, cost=0.1))
        led.expect([1000, 200, 0, 0, 0], 0.1)
        led.check("plan turn 1")  # the first total is right either way
        w.agents.plan(prun)
        w.claude.send(
            prun, claude_result("s-plan", {"in": 1500, "out": 300}, cost=0.15)
        )
        led.expect([500, 100, 0, 0, 0], 0.05)
        with pytest.raises(AssertionError) as caught:
            led.check("plan turn 2")
        got = w.usage_rows(tid)
        w.record(
            "running totals summed: the usage checks fail",
            regression="usage._baseline forgets the segment's last total",
            caught=str(caught.value).splitlines()[0],
            rows=[row_facts(r) for r in got],
            task_tokens=w.budget_row(tid)["tokens"],
            expected_tokens=led.tokens,
        )
        write_world_artifact(w, ARTIFACT, "regression")
    finally:
        w.stop()
