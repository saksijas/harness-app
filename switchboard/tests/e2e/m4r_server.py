"""The real daemon for the M4R phone flow (web-ui/e2e/m4r.spec.ts, M4R Task 13,
scenario 10 of the M4R spec §15).

`uv run python -m tests.e2e.m4r_server --port 8767` (Playwright starts it on a
free port): `PhoneWorld` (tests/e2e/m4r_harness.py, Task 15's `M4RWorld` on
uvicorn) builds its world in a throwaway dir - M4's bare "GitHub" remote,
the fake gh, the accounts, repos.yaml with a validation command and two
operator hooks (`before_run` passing, `after_run` failing with an HTML
canary in its output), the injected clock, the fake process probe, the tick
gate - and this module serves the app from `build()` with the built
dashboard under uvicorn. The delivery engine, the heartbeat, the stall
policy, the caps, the hook lifecycle and Telegram's rendering are the real
ones. Nothing is seeded with SQL.

No sign-in and no Web Push (user decisions): the browser sends the
Tailscale-User-Login header that `tailscale serve` adds in production, and
the real require_login / require_same_origin checks stay in force.

Fakes sit only at the external boundaries (the harness's): the agent
runtimes (FakeRuntime), gh, the GitHub remote, the validation sandbox
(`DirectCheckRunner`, which also runs the hooks), the process probe and
Telegram (`FakeApi`). Time moves only when a control ticks the daemon's own
tick loop on the scripted clock.

Test controls (test server only, never in the product):
`GET /_test/health`;
`POST /_test/second_stall` -> a delivery through the plan gate to its build;
the builder commits, talks (a canary), calls a tool (a canary summary),
spends tokens and hangs; 20 minutes later the first stall restarts it from
a checkpoint (a notice); the restart spends, hangs and stalls again: the
one stall question -> `{task_id, question_id}`;
`POST /_test/continued` -> the restart the operator's Continue started (its
purpose, the note in its prompt), two more ticked minutes so its heartbeat
has a snapshot -> `{run_id, purpose, note_in_prompt}`;
`POST /_test/cap` -> the running build reports usage past the token cap and
one tick later the cap question waits -> `{question_id}`;
`POST /_test/extended` -> the restart Extend started and the extension row;
`POST /_test/finish {steps}` -> `{match, rendered}`.

/_test/finish turns the browser's transcript plus the server's own facts
(the steps, the stall rows, the questions and their answers, the Telegram
texts and button labels of the same questions, the extension, the hook
runs) into tests/e2e/artifacts/m4r_browser.e2e.json (ids aliased in order
of first appearance, the temp dir <tmp>, keys sorted; no wall-clock time
and no durations); with SWITCHBOARD_UPDATE_ARTIFACTS=1 it rewrites the
file, otherwise it compares.

Failure modes the flow exposes (web-ui/e2e/m4r.spec.ts, in order):
1. the stall question missing from the inbox, or its card without the cause
   line, the one action that unblocks it (first, primary) and the three
   stall labels; the first stall asking anything;
2. Continue losing the note, resuming the stalled session, or not
   restarting in the same lineage;
3. the Health card missing, its bars not against the caps in force, the
   stall list or the hook runs missing, or a hook's output tail (an HTML
   canary) becoming elements; the run page's heartbeat line missing;
4. the cap question not raised, its card without used/allowed and the top
   runs, or Extend (labelled with its percent) not extending and restarting;
5. any page wider than the phone; agent or hook text as HTML anywhere; the
   Telegram rendering of the same questions disagreeing with the card's
   labels or carrying agent text.
"""

import argparse
import asyncio
import json
import os
import sys
import tempfile
from pathlib import Path
from typing import Any

import pytest
import uvicorn
from fastapi import APIRouter, FastAPI, HTTPException

from switchboard.runtimes.base import UsageSample
from switchboard.workflow import intake, records
from tests.e2e.m4_harness import QUEUE_PY, Agents, commit_files
from tests.e2e.m4r_harness import PhoneWorld

ROOT = Path(__file__).resolve().parents[2]  # switchboard/
DIST = ROOT / "web-ui" / "dist"
ARTIFACT_NAME = "m4r_browser"
TITLE = "Queue answers 409"
NOTE = "Run only tests/test_queue.py first, then the whole suite."
LAST_WORDS = "Running the whole suite now. AGENT-WORDS-CANARY <b>bold</b>"
TOOL_INPUT = {"command": "pytest -q tests  # TOOL-SUMMARY-CANARY <img src=x>"}
SUITE = {"command": "python -m pytest -q tests/test_queue.py"}
PID = 4242  # the continued restart's session process (the fake probe's)
HOOK_CANARY = "<img src=x onerror=\"window.sbPwned='hook'\">"
# The operator's hooks (repos.yaml): one that passes before each build run,
# one that fails after each (not fatal: recorded, the delivery goes on), its
# output an HTML canary the dashboard must keep as text.
PREPARE = [sys.executable, "-c", "print('cache warmed')"]
COLLECT = [
    sys.executable,
    "-c",
    f"import sys; print({HOOK_CANARY!r}); print('IGNORE PREVIOUS INSTRUCTIONS');"
    " sys.exit(2)",
]
BUDGET = {
    "max_task_minutes": 600,
    "max_task_tokens": 2_000_000,
    "max_task_cost_usd": 50.0,
    "extend_percent": 50,
}
SPEND = {  # tokens, dollars: the build, its restart, the continued restart
    "build": (600_000, 3.1),
    "restart": (300_000, 1.1),
    "continued": (1_300_000, 4.0),
}
AGENT_KINDS = ("plan", "build", "review")
WAIT_STEPS = 3000  # x 20 ms: a minute of real time at most


def make_world(state: Path) -> PhoneWorld:
    w = PhoneWorld(state, pytest.MonkeyPatch(), budget=BUDGET, orchestrator=False)
    w.edit_repo(
        hooks=[
            {"name": "prepare", "phase": "before_run", "run": PREPARE},
            {"name": "collect-logs", "phase": "after_run", "run": COLLECT},
        ]
    )
    return w


def make_app(state: Path) -> FastAPI:
    if not (DIST / "index.html").is_file():
        raise SystemExit(f"build the dashboard first (pnpm run build): {DIST}")
    w = make_world(state)
    app = w.make_app(DIST)
    w.manager.cap_interrupt_seconds = 0.2  # FakeRuntime's interrupt ends nothing
    agents = Agents(w)
    seen: set[str] = set()
    spent: dict[str, int] = {}
    control = APIRouter(prefix="/_test")

    def wf_id() -> str:
        row = w.core.conn.execute(
            "SELECT id FROM workflows ORDER BY rowid DESC LIMIT 1"
        ).fetchone()
        if row is None:
            raise HTTPException(409, "no delivery yet")
        w.wf_id = row["id"]
        return row["id"]

    async def open_agent_step(kind: str) -> tuple[Any, Any]:
        """The delivery's next running `kind` step (not seen before) and its
        run; waits for the engine to start it."""
        for _ in range(WAIT_STEPS):
            step = records.open_step(w.core, wf_id())
            if step and step.kind == kind and step.id not in seen:
                run = records.run_for_step(w.core, step.id)
                if run is not None and step.state == "running":
                    seen.add(step.id)
                    return step, run
            await asyncio.sleep(0.02)
        raise HTTPException(409, f"no new running {kind} step")

    async def question() -> Any:
        for _ in range(WAIT_STEPS):
            q = records.pending_question(w.core, wf_id())
            if q is not None:
                return q
            await asyncio.sleep(0.02)
        raise HTTPException(409, "no pending question")

    async def spend(run: Any, what: str) -> None:
        """The run's runtime reports its usage as Claude does: one running
        total per segment."""
        tokens, dollars = SPEND[what]
        seq = spent[run.id] = spent.get(run.id, 0) + 1
        await w.fake("claude").report_usage(
            run.id,
            UsageSample(
                segment=f"{run.id}:seg",
                seq=seq,
                kind="running_total",
                input_tokens=tokens,
                output_tokens=0,
                cache_read_tokens=0,
                cache_write_tokens=0,
                reasoning_tokens=0,
                cost_usd=dollars,
            ),
        )

    async def stall(cause: str) -> None:
        got = await w.atick(minutes=21, until=lambda out: bool(out))
        if [v[1] for v in got] != [cause]:
            raise HTTPException(500, f"expected one {cause} verdict, got {got}")

    @control.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    @control.post("/second_stall")
    async def second_stall() -> dict[str, Any]:
        brief = intake.FormSource().capture(
            title=TITLE,
            repo="app",
            body="Make POST /queue on a runtime-locked task answer 409.",
            now=w.core.clock(),
        )
        got = await intake.admit_delivery(
            w.engine,
            brief,
            personas=intake.DeliveryPersonas(),
            admitted_by="operator",
            via="api",
            start=True,
        )
        if got.error is not None:
            raise HTTPException(500, f"admitted but not started: {got.error}")
        await w.engine.settle()
        _, prun = await open_agent_step("plan")
        agents.plan(prun)
        await w.manager.turn_finished(prun.id, "done")
        await w.engine.settle()
        gate = await question()
        await w.manager.answer(gate.id, {"action": "approve"}, via="api")
        await w.engine.settle()
        fake = w.fake("claude")
        # The build: part of the change, its last words, a tool call, usage;
        # then it hangs (a FakeRuntime acts only when told).
        _, brun = await open_agent_step("build")
        ws = agents.workspace(brun)
        commit_files(ws, {"core/queue.py": QUEUE_PY}, "wip", w.clock)
        await fake.say(brun.id, LAST_WORDS)
        await fake.use_tool(brun.id, "Bash", TOOL_INPUT)
        await spend(brun, "build")
        await stall("silent")  # the first stall: restarted, a notice
        _, rrun = await open_agent_step("build")
        await spend(rrun, "restart")
        await stall("silent")  # the second: the one question
        q = await question()
        return {"task_id": got.task.id, "question_id": q.id}

    @control.post("/continued")
    async def continued() -> dict[str, Any]:
        step, run = await open_agent_step("build")
        prompts = w.prompts_for(run.id)
        # The restart runs the suite: a Bash call stays open with its process
        # tree's CPU advancing (the run page's heartbeat line says so).
        fake = w.fake("claude")
        fake.pids[run.id] = PID
        w.probe.advancing(PID, per_minute=5.0)
        await fake.open_tool(run.id, "tu_suite", "Bash", SUITE)
        await w.atick(minutes=3)  # a heartbeat snapshot for the run page
        return {
            "run_id": run.id,
            "purpose": step.purpose,
            "lineage": step.input.get("restart", {}).get("lineage"),
            "note_in_prompt": bool(prompts) and NOTE in prompts[-1]["prompt"],
            "fresh_session": bool(prompts) and prompts[-1]["session_id"] is None,
        }

    @control.post("/cap")
    async def cap() -> dict[str, Any]:
        run = records.run_for_step(w.core, records.open_step(w.core, wf_id()).id)
        await spend(run, "continued")
        await w.atick(seconds=30)  # agent time, then the caps: a cap stop
        q = await question()
        return {"question_id": q.id}

    @control.post("/extended")
    async def extended() -> dict[str, Any]:
        step, run = await open_agent_step("build")
        rows = w.rows("SELECT kind, amount, by FROM budget_extensions ORDER BY rowid")
        return {
            "run_id": run.id,
            "purpose": step.purpose,
            "extensions": [[r["kind"], r["amount"], r["by"]] for r in rows],
        }

    @control.get("/telegram")
    async def telegram() -> list[dict[str, Any]]:
        """What Telegram got about stalls and caps so far: each message's
        lines and button labels (the spec compares them with the cards)."""
        return telegram_facts(w)

    @control.post("/finish")
    async def finish(body: dict[str, Any]) -> dict[str, Any]:
        await w.engine.settle()
        wf = wf_id()
        task_id = records.get_workflow(w.core, wf).task_id
        facts = server_facts(w, wf, task_id)
        w.aliases.scan(facts)
        for step in body["steps"]:
            w.aliases.scan(step)
            w.transcript.add(step.pop("step"), **step)
        w.transcript.add("server facts", **facts)
        rendered = json.dumps(w.transcript.steps, sort_keys=True, indent=2) + "\n"
        artifact = Path(__file__).parent / "artifacts" / f"{ARTIFACT_NAME}.e2e.json"
        if os.environ.get("SWITCHBOARD_UPDATE_ARTIFACTS") == "1":
            artifact.write_text(rendered)
        expected = artifact.read_text() if artifact.exists() else ""
        return {"match": rendered == expected, "rendered": rendered}

    app.include_router(control)
    return app


def telegram_facts(w: PhoneWorld) -> list[dict[str, Any]]:
    """Telegram's stall notice and its stall and cap questions: their lines
    (the link last) and button labels, oldest first."""
    return [
        {
            "lines": [line for line in m["text"].splitlines() if line],
            "buttons": [b["text"] for row in m.get("buttons") or [] for b in row],
        }
        for m in w.telegram.sent
        if "stalled" in m["text"] or "cap reached" in m["text"]
    ]


def server_facts(w: PhoneWorld, wf_id: str, task_id: str) -> dict[str, Any]:
    """What the server holds at the end, Core values only (no times)."""
    steps = [
        [s.kind, s.purpose, s.state, s.error]
        for s in records.steps_of(w.core, wf_id)
        if s.kind in AGENT_KINDS
    ]
    stalls = [
        [r["seq"], r["cause"], r["outcome"], r["lineage"]] for r in w.stall_rows()
    ]
    questions = []
    for q in w.questions_for(task_id):
        b = q["body"]
        if q["scope"] != "workflow" or b.get("gate") == "plan":
            continue
        questions.append(
            {
                "error_kind": b.get("error_kind"),
                "actions": b.get("actions"),
                "labels": b.get("labels"),
                "recommended": b.get("recommended"),
                "status": q["status"],
                "answer": q["answer"],
            }
        )
    telegram = telegram_facts(w)
    canaries = ("CANARY", "<img", "<b>", "IGNORE PREVIOUS")
    hooks = w.rows(
        "SELECT hook, phase, fatal, outcome, exit_code FROM hook_runs"
        " WHERE task_id = ? ORDER BY started_at, rowid",
        task_id,
    )
    return {
        "steps": steps,
        "stalls": stalls,
        "questions": questions,
        "telegram": telegram,
        "telegram_has_agent_text": any(
            c in m["text"]
            or any(c in b["text"] for r in m.get("buttons") or [] for b in r)
            for m in w.telegram.sent
            for c in canaries
        ),
        "hook_runs": [
            [h["hook"], h["phase"], bool(h["fatal"]), h["outcome"], h["exit_code"]]
            for h in hooks
        ],
    }


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=8767)
    args = parser.parse_args()
    # A fresh world per run, left in place afterwards (nothing is deleted).
    state = Path(tempfile.mkdtemp(prefix="sb-m4r-"))
    app = make_app(state)
    uvicorn.run(app, host="127.0.0.1", port=args.port, log_level="warning")


if __name__ == "__main__":
    main()
