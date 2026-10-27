"""The real daemon for the M4R phone flow (web-ui/e2e/m4r.spec.ts, M4R Task 13,
scenario 10 of the M4R spec §15). 031 Task 14 review p2: the flow drove a
delivery's build; Deliver is gone, and the stall and cap questions stay for
manual runs, so it drives a manual run now.

`uv run python -m tests.e2e.m4r_server --port 8767` (Playwright starts it on a
free port): `PhoneWorld` (tests/e2e/m4r_harness.py, Task 15's `M4RWorld` on
uvicorn) builds its world in a throwaway dir - M4's bare "GitHub" remote,
the fake gh, the accounts, the budget caps, the injected clock, the fake
process probe, the tick gate - and this module serves the app from `build()`
with the built dashboard under uvicorn. The run manager, the heartbeat, the
stall policy, the caps and Telegram's rendering are the real ones. Nothing
is seeded with SQL.

No sign-in and no Web Push (user decisions): the browser sends the
Tailscale-User-Login header that `tailscale serve` adds in production, and
the real require_login / require_same_origin checks stay in force.

Fakes sit only at the external boundaries (the harness's): the agent
runtimes (FakeRuntime), gh, the GitHub remote, the process probe and
Telegram (`FakeApi`). Time moves only when a control ticks the daemon's own
tick loop on the scripted clock.

Test controls (test server only, never in the product):
`GET /_test/health`;
`POST /_test/second_stall` -> a manual task started as the dashboard starts
one; the agent commits, talks (a canary), calls a tool (a canary summary),
spends tokens and hangs; 20 minutes later the first stall resumes it in a
fresh session from a checkpoint (quietly); the fresh session spends, hangs
and stalls again: the one stall question -> `{task_id, question_id}`;
`POST /_test/continued` -> the fresh session the operator's Continue opened
(the checkpoint in its prompt), its Bash call open with its process tree's
CPU advancing, three more ticked minutes so its heartbeat has a snapshot
-> `{run_id, fresh_session, checkpoint_in_prompt}`;
`POST /_test/cap` -> the run reports usage past the token cap and one tick
later the cap question waits -> `{question_id}`;
`POST /_test/extended` -> the extension row and the run's state after Extend;
`GET /_test/telegram` -> the stall and cap messages Telegram got;
`POST /_test/finish {steps}` -> `{match, rendered}`.

/_test/finish turns the browser's transcript plus the server's own facts
(the stall rows, the questions and their answers, the Telegram texts and
button labels of the same questions, the extension) into
tests/e2e/artifacts/m4r_browser.e2e.json (ids aliased in order of first
appearance, the temp dir <tmp>, keys sorted; no wall-clock time and no
durations); with SWITCHBOARD_UPDATE_ARTIFACTS=1 it rewrites the file,
otherwise it compares.

Failure modes the flow exposes (web-ui/e2e/m4r.spec.ts, in order):
1. the stall question missing from the inbox, or its card without the cause
   line, the one action that unblocks it (first, primary) and the stall
   labels; the first stall asking anything;
2. Continue resuming the stalled session instead of a fresh checkpoint;
3. the Health card missing, its bars not against the caps in force, or the
   stall list missing; the run page's heartbeat line missing;
4. the cap question not raised, its card without used/allowed and the top
   runs, or Extend (labelled with its percent) not extending and restarting;
5. any page wider than the phone; agent text as HTML anywhere; the Telegram
   rendering of the same questions disagreeing with the card's labels or
   carrying agent text.
"""

import argparse
import asyncio
import json
import os
import tempfile
from pathlib import Path
from typing import Any

import pytest
import uvicorn
from fastapi import APIRouter, FastAPI, HTTPException

from switchboard.runtimes.base import UsageSample
from tests.e2e.m4_harness import commit_files
from tests.e2e.m4r_harness import PhoneWorld

ROOT = Path(__file__).resolve().parents[2]  # switchboard/
DIST = ROOT / "web-ui" / "dist"
ARTIFACT_NAME = "m4r_browser"
TITLE = "Queue answers 409"
BODY = "Make POST /queue on a runtime-locked task answer 409."
QUEUE_PY = "def enqueue(task):\n    if task.locked:\n        return 409\n"
LAST_WORDS = "Running the whole suite now. AGENT-WORDS-CANARY <b>bold</b>"
TOOL_INPUT = {"command": "pytest -q tests  # TOOL-SUMMARY-CANARY <img src=x>"}
SUITE = {"command": "python -m pytest -q tests/test_queue.py"}
PID = 4242  # the continued session's process (the fake probe's)
BUDGET = {
    "max_task_minutes": 600,
    "max_task_tokens": 2_000_000,
    "max_task_cost_usd": 50.0,
    "extend_percent": 50,
}
SPEND = {  # tokens, dollars: the run, its fresh session, the continued one
    "run": (600_000, 3.1),
    "fresh": (300_000, 1.1),
    "continued": (1_300_000, 4.0),
}
WAIT_STEPS = 3000  # x 20 ms: a minute of real time at most


def make_world(state: Path) -> PhoneWorld:
    return PhoneWorld(state, pytest.MonkeyPatch(), budget=BUDGET, orchestrator=False)


def make_app(state: Path) -> FastAPI:
    if not (DIST / "index.html").is_file():
        raise SystemExit(f"build the dashboard first (pnpm run build): {DIST}")
    w = make_world(state)
    app = w.make_app(DIST)
    w.manager.cap_interrupt_seconds = 0.2  # FakeRuntime's interrupt ends nothing
    fake = w.fake("claude")
    held: dict[str, str] = {}  # the task and its run
    control = APIRouter(prefix="/_test")

    def run_id() -> str:
        if "run" not in held:
            raise HTTPException(409, "no manual run yet")
        return held["run"]

    async def question() -> Any:
        for _ in range(WAIT_STEPS):
            q = w.core.pending_question_for(run_id())
            if q is not None:
                return q
            await asyncio.sleep(0.02)
        raise HTTPException(409, "no pending question")

    async def live() -> None:
        """The run has a live session again (a restart opens it in a task)."""
        for _ in range(WAIT_STEPS):
            if fake.has_session(run_id()):
                return
            await asyncio.sleep(0.02)
        raise HTTPException(409, "the run has no live session")

    async def spend(what: str) -> None:
        """The run's runtime reports its usage as Claude does: one running
        total per session."""
        tokens, dollars = SPEND[what]
        await fake.report_usage(
            run_id(),
            UsageSample(
                segment=f"{run_id()}:{what}",
                seq=1,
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
        task = w.core.create_task(TITLE, "app", body=BODY, origin="dashboard")
        run = await w.manager.start_task(task.id)
        if run is None:
            raise HTTPException(500, "the manual run was queued, not started")
        held.update(task=task.id, run=run.id)
        # The run: part of the change, its last words, a tool call, usage;
        # then it hangs (a FakeRuntime acts only when told).
        commit_files(Path(str(run.worktree)), {"core/queue.py": QUEUE_PY}, "wip",
                     w.clock)  # fmt: skip
        await fake.say(run.id, LAST_WORDS)
        await fake.use_tool(run.id, "Bash", TOOL_INPUT)
        await spend("run")
        await stall("silent")  # the first stall: a fresh session, quietly
        await live()
        await w.manager.session_started(run.id, "sess-2")
        await spend("fresh")
        await stall("silent")  # the second: the one question
        q = await question()
        return {"task_id": task.id, "question_id": q.id}

    @control.post("/continued")
    async def continued() -> dict[str, Any]:
        await live()
        rid = run_id()
        prompts = w.prompts_for(rid)
        await w.manager.session_started(rid, "sess-3")
        # The fresh session runs the suite: a Bash call stays open with its
        # process tree's CPU advancing (the run page's heartbeat line says so).
        fake.pids[rid] = PID
        w.probe.advancing(PID, per_minute=5.0)
        await fake.open_tool(rid, "tu_suite", "Bash", SUITE)
        await w.atick(minutes=3)  # a heartbeat snapshot for the run page
        last = prompts[-1] if prompts else {}
        return {
            "run_id": rid,
            "status": w.core.get_run(rid).status,
            "fresh_session": last.get("session_id") is None,
            "checkpoint_in_prompt": "diff_stat_untrusted" in last.get("prompt", ""),
        }

    @control.post("/cap")
    async def cap() -> dict[str, Any]:
        await fake.close_tool(run_id(), "tu_suite")
        await spend("continued")
        await w.atick(seconds=30)  # agent time, then the caps: a cap stop
        q = await question()
        return {"question_id": q.id}

    @control.post("/extended")
    async def extended() -> dict[str, Any]:
        await live()
        rows = w.rows("SELECT kind, amount, by FROM budget_extensions ORDER BY rowid")
        return {
            "run_id": run_id(),
            "status": w.core.get_run(run_id()).status,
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
        facts = server_facts(w, held["task"])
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
    """Telegram's stall and cap questions: their lines (the link last) and
    button labels, oldest first."""
    return [
        {
            "lines": [line for line in m["text"].splitlines() if line],
            "buttons": [b["text"] for row in m.get("buttons") or [] for b in row],
        }
        for m in w.telegram.sent
        if "stalled" in m["text"] or "cap reached" in m["text"]
    ]


def server_facts(w: PhoneWorld, task_id: str) -> dict[str, Any]:
    """What the server holds at the end, Core values only (no times)."""
    stalls = [
        [r["seq"], r["cause"], r["outcome"], r["lineage"]] for r in w.stall_rows()
    ]
    questions = [
        {
            "scope": q["scope"],
            "error_kind": q["body"].get("error_kind"),
            "actions": q["body"].get("actions"),
            "labels": q["body"].get("labels"),
            "recommended": q["body"].get("recommended"),
            "status": q["status"],
            "answer": q["answer"],
        }
        for q in w.questions_for(task_id)
    ]
    canaries = ("CANARY", "<img", "<b>")
    return {
        "stalls": stalls,
        "questions": questions,
        "telegram": telegram_facts(w),
        "telegram_has_agent_text": any(
            c in m["text"]
            or any(c in b["text"] for r in m.get("buttons") or [] for b in r)
            for m in w.telegram.sent
            for c in canaries
        ),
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
