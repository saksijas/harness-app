"""The review attempt (P3 Task 7, CC5): the M4 review step only, on a
harvested PR at its first-review head, measured against the human review.

`review_attempt(run, attempt)` is `EvalRun._attempt` for a `kind: review`
task (the runner's hook), one attempt:
1. a fresh state dir: the mirror and clone at **`pr.head_sha`**
   (`mirror.prepare_repo`), so the instance holds only the head and its
   ancestors, never the PR's later commits; an `EvalInstance` whose
   forbidden paths include the whole task dir (its reference file);
2. on first use in the run, the judge's calibration gate (`judge.calibrate`,
   stored in `run.json` as `review_calibration`);
3. the replay: a review task in the eval database, a detached checkout at
   the head, and one reviewer run started through `RunManager.start_step`
   with the review persona of the eval database and the Core-composed M4
   review prompt (`prompting.review_prompt`, review-v1): the change
   `base_sha..head_sha` (`base_sha` is the task's `start_sha`, the merge
   base), the PR's brief as plan and brief, no receipts, the repo's review
   checklist at the base. The run has no workflow step (`step_id` None), so
   the delivery engine leaves it alone; until it is idle the runner's poll
   hook runs and the task budget is checked;
4. `verdict.json` read from the run's out dir; the task closed;
5. contamination: R9 (`EvalRun._contamination`: live repos, live state, the
   task dir) plus the review patterns (`review.contamination`) over the
   raw tool calls; a contaminated attempt is not judged and not counted;
6. the candidate pairs (`match`), each judged when the gate passed, and the
   per-PR metrics. The row's `cost_usd` is the reviewer's recorded spend
   plus the judge's, so `--max-usd` counts both.

Outcomes: `reviewed`; `no_verdict` (the reviewer wrote no readable verdict:
not counted); `not_reviewed:cap` (the task budget stopped it: not counted);
`infra` (the instance, the capacity or the judge failed, or the reviewer
asked a question the policy does not answer, or waits with none: fix round
1). Permission and routine questions are answered by the delivery's
`answers.AnswerPolicy`, so an attempt never waits forever.

The section joins the eval report through Task 6's hook: `_section` is
registered with `report.register_section` when this module is imported,
which the runner's `report_md` and `eval report` (`compare_cli`) both do.

Ways the replay could lie, written down before the code:
1. the workspace holding the PR's later commits: the mirror is built at
   `pr.head_sha`, and the checkout is detached at it;
2. the reviewer seeing the human comments: the task dir is a forbidden
   path, the prompt carries only the brief, and gh is login-only;
3. another prompt than the M4 one: `prompting.review_prompt` composes it;
4. the delivery engine acting on the run (a fix-up after a verdict): the
   run has no step, which the engine's listeners skip;
5. a reviewer that never stops spending: the task budget is checked on
   every poll and the run stopped at the cap.
"""

import asyncio
import contextlib
import hashlib
import json
import os
import secrets
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from switchboard.config import BudgetSettings
from switchboard.core.models import ROUTINE_KIND, Question
from switchboard.evals import answers, mirror, report
from switchboard.evals.instance import EvalInstance
from switchboard.evals.metrics import persona_snapshots
from switchboard.evals.review import contamination as review_scan
from switchboard.evals.review import judge as judge_mod
from switchboard.evals.review import match

if TYPE_CHECKING:
    from switchboard.evals.runner import Attempt, EvalRun, Session
    from switchboard.evals.taskset import Task

OPEN_RUN = ("starting", "running", "waiting")
CHECKLIST_CAP = 20_000
EVIDENCE_DIGEST = "sha256:" + hashlib.sha256(b"no receipts: a review eval").hexdigest()
FALSE_ALARM_NOTE = (
    "False alarms are findings no human raised: shown, not scored as wrong "
    "(a reviewer can be right where the humans were silent)."
)


@dataclass
class ReviewReplay:
    """What a poll hook sees of the replayed review (`Session.review`)."""

    task_id: str  # the eval database's task
    step_id: str  # the out dir's id (`.switchboard/out/<step_id>/`)
    workspace: Path
    run_id: str | None = None


def _judge_client(er: "EvalRun", core: Any, config: Any) -> Any:
    if er.b.judge is not None:
        return er.b.judge(core, config)
    from switchboard.core.model_call import ModelClient

    return ModelClient(core, config)


# --- the replay (on the instance's loop) --------------------------------------


async def start_review(inst: EvalInstance, task: "Task") -> ReviewReplay:
    """The review task, its checkout at the head and the reviewer run."""
    from switchboard.core import worktrees
    from switchboard.core.runs import StepLaunch
    from switchboard.evals.answers import brief_for
    from switchboard.workflow import gitops, intake, prompting

    assert inst.config is not None and task.spec.pr is not None
    pr = task.spec.pr
    repo = inst.config.repo(task.spec.repo)
    title, brief = brief_for(task)
    checklist = None
    if rel := repo.review.checklist:
        checklist = await asyncio.to_thread(
            gitops.show_at, repo, task.spec.start_sha, rel, CHECKLIST_CAP
        )
    step_id = f"rv_{secrets.token_hex(6)}"
    binding = {
        "repository": repo.alias, "branch": f"pr-{pr.number}",
        "reviewed_sha": pr.head_sha, "base_sha": task.spec.start_sha,
        "evidence_digest": EVIDENCE_DIGEST, "step_id": step_id,
    }  # fmt: skip
    composed = prompting.review_prompt(
        binding=binding, step_id=step_id, plan_md=brief, criteria=[],
        brief_md=brief, receipts=[], checklist=checklist, routine=False,
    )  # fmt: skip
    # the task's body is the composed prompt: a resumed session (a restart,
    # a move to another account) is still asked for this review
    t = inst.core.create_task(
        f"review eval: {title}", repo.alias, body=composed.text, mode="review"
    )
    ids, _ = intake.resolve_personas(inst.core, inst.manager, intake.DeliveryPersonas())
    path = inst.config.settings.worktree_root / repo.alias / f"{t.id}.review"
    git_config = await worktrees.guard_git_config(inst.core, repo, inst.config)
    await asyncio.to_thread(
        worktrees.add_detached, repo, path, pr.head_sha, git_config=git_config
    )
    launch = StepLaunch(
        # no workflow step: the delivery engine's listeners skip the run
        step_id=None,
        persona_id=ids["review"],
        mode="review",
        workspace=path,
        branch=None,
        prompt=composed.text,
    )
    replay = ReviewReplay(t.id, step_id, path)
    run = await inst.manager.start_step(t.id, launch)
    replay.run_id = run.id if run is not None else None
    return replay


def _read_verdict(replay: ReviewReplay) -> dict[str, Any] | None:
    from switchboard.workflow import outputs

    path = replay.workspace / outputs.out_dir_rel(replay.step_id) / "verdict.json"
    try:
        body = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return body if isinstance(body, dict) else None


def _review_scan(
    tool_log: Path, cwd: Path, home: str | None, slug: str
) -> list[dict[str, str]]:
    """The review patterns (with the task's own slug) over the raw tool
    calls but a Write or Edit of `verdict.json`, and `.git` internals."""
    if not tool_log.exists():
        return []
    raw, calls = [], []
    for i, line in enumerate(tool_log.read_text(encoding="utf-8").splitlines(), 1):
        c = json.loads(line)
        tool, tool_input = str(c.get("tool", "")), c.get("input") or {}
        where = f"tool {tool or '?'} (call {i})"
        if not review_scan.writes_verdict(tool, tool_input):
            raw.append((where, line))
        calls.append((where, tool, tool_input, cwd))
    return review_scan.scan_texts(raw, slug) + review_scan.scan_git_internals(
        calls, home=home
    )


ANSWERED = ("permission", "approval", ROUTINE_KIND)


def _pending(core: Any, task_id: str) -> list[Question]:
    rows = core.conn.execute(
        "SELECT q.* FROM questions q JOIN runs r ON r.id = q.run_id"
        " WHERE r.task_id = ? AND q.status = 'pending'"
        " ORDER BY q.created_at, q.rowid",
        (task_id,),
    ).fetchall()
    return [Question.from_row(r) for r in rows]


async def _tend(op: answers.EvalOperator, task_id: str) -> str | None:
    """The reviewer's permission and routine questions answered by the
    delivery's policy (`answers`); the kind of the first other question
    (the attempt is then `infra`: it would wait forever), else None."""
    for q in _pending(op.manager.core, task_id):
        if q.kind not in ANSWERED:
            return q.kind
        reply = op.policy.decide(q)
        await op.manager.answer(q.id, reply.answer, by=answers.BY, via=answers.VIA)
        op.counts[reply.kind] += 1
        op.operator_questions += reply.counted
        op.permission_questions += reply.kind == "permission"
        op.log.append({"question_id": q.id, "kind": reply.kind})
    return None


# --- the attempt ------------------------------------------------------------------


def review_attempt(er: "EvalRun", a: "Attempt") -> dict[str, Any]:
    from anyio.from_thread import start_blocking_portal

    from switchboard.evals import ledger
    from switchboard.evals.runner import CRASH_LIMIT, Session, validation_of

    task, live = a.task, er.config.repo(a.task.spec.repo)
    assert task.spec.pr is not None
    state = er.dir / ledger.INSTANCE / a.id
    budget = er.plan.budgets[task.id]
    base = {
        "run_id": er.run_id, "attempt_id": a.id, "task_id": task.id,
        "repeat": a.repeat, "kind": "review", "task_digest": task.digest,
        "split": task.spec.split, "instance": str(state),
        "pr": {"slug": task.spec.pr.slug, "number": task.spec.pr.number},
    }  # fmt: skip
    if state.exists():
        er._move_aside(state, a)
    crashes = sum(1 for c in er.run["crashed"] if c["attempt_id"] == a.id)
    if crashes >= CRASH_LIMIT:
        return er._infra(
            {**base, "instance": None},
            f"the attempt crashed {crashes} times; not run again",
        )
    state.mkdir(parents=True)
    try:
        repo = mirror.prepare_repo(
            live, task.spec.pr.head_sha, state, validation=validation_of(task)
        )
    except mirror.MirrorError as exc:
        return er._infra(base, f"the eval mirror could not be made: {exc}")
    inst = EvalInstance(
        er.config,
        state_dir=state,
        repos=[repo],
        budget=budget,
        accept_dirs=[task.dir],  # the reference file is forbidden too
        runtimes=er.b.runtimes() if er.b.runtimes else None,
        check_runner=er.b.check_runner,
        monotonic=er.b.monotonic,
        process_probe=er.b.process_probe,
        environ=er.b.environ,
    )
    tool_log = state / "tool_calls.jsonl"
    with contextlib.ExitStack() as stack:
        portal = stack.enter_context(start_blocking_portal())
        try:
            stack.enter_context(portal.wrap_async_context_manager(inst))
        except Exception as exc:
            return er._infra(base, f"the eval instance did not start: {exc}")
        facts = _review(er, Session(inst, portal, task, a.id), budget, tool_log)
    row = {**base, **facts}
    if row.get("outcome") == "infra":
        return er._infra(
            {k: v for k, v in row.items() if k != "outcome"}, row["infra_reason"]
        )
    return row


def _calibration(er: "EvalRun", s: "Session") -> dict[str, Any]:
    """The run's gate, computed once (and again only when the judge model,
    its prompt or the file changed since a resumed run stored it)."""
    set_root = er.plan.es.root
    stored = er.run.get("review_calibration")
    if judge_mod.reusable(stored, set_root):
        return stored  # type: ignore[return-value]
    client = _judge_client(er, s.core, s.instance.config)
    spend = judge_mod.Spend()
    try:
        cal = s.call(judge_mod.calibrate, client, set_root, spend)
    except Exception as exc:  # NoAccount, a failed or timed-out call
        # kept for the run (its file digest matches), with what it spent
        cal = judge_mod.uncalibrated(
            f"the judge could not be called: {exc}",
            file_digest=judge_mod.file_digest(set_root),
            cost_usd=round(spend.usd, 6),
        )
    er.run["review_calibration"] = cal
    er.run["review_calibration_spent_usd"] = round(
        float(er.run.get("review_calibration_spent_usd") or 0.0) + spend.usd, 6
    )
    er._save()
    return cal


def _review(
    er: "EvalRun", s: "Session", budget: BudgetSettings, tool_log: Path
) -> dict[str, Any]:
    from switchboard.core import usage
    from switchboard.evals.runner import ToolLog

    inst = s.instance
    for rt in s.call(lambda: list(inst.manager.runtimes.values())):
        rt.callbacks = ToolLog(rt.callbacks, tool_log)
    snaps = s.call(persona_snapshots, inst.core, inst.manager)
    er._fold_fingerprint(s.task, {"snapshots": snaps}, None)  # type: ignore[arg-type]
    cal = _calibration(er, s)
    try:
        replay = s.call(start_review, inst, s.task)
    except Exception as exc:
        return {"outcome": "infra", "infra_reason": f"the review did not start: {exc}"}
    s.review = replay
    if replay.run_id is None:
        return {"outcome": "infra", "infra_reason": "no capacity for the reviewer"}
    op = answers.EvalOperator(inst.manager, answers.AnswerPolicy(None))
    stop = infra = None
    started = er.b.clock()
    while True:
        if er.b.on_poll is not None:
            er.b.on_poll(s)
        if (infra := er.wall_exceeded(started)) is not None:
            break
        if (kind := s.call(_tend, op, replay.task_id)) is not None:
            infra = f"the reviewer asked a {kind} question the eval cannot answer"
            break
        run = s.call(inst.core.get_run, replay.run_id)
        if run.status == "waiting" and s.call(_pending, inst.core, replay.task_id):
            er.b.sleep(er.b.poll_seconds)  # a question being answered
            continue
        if run.status == "waiting":
            infra = "the reviewer run is waiting with no question to answer"
            break
        if run.status not in OPEN_RUN:
            break
        hit = usage.cap_reached(s.call(usage.budget, inst.core, replay.task_id, budget))
        if hit is not None:
            stop = f"cap:{hit.kind}"
            break
        er.b.sleep(er.b.poll_seconds)
    verdict = _read_verdict(replay) if stop is None and infra is None else None
    s.call(inst.manager.close_task, replay.task_id, "done")
    s.settle()
    spent = s.call(usage.budget, inst.core, replay.task_id, budget)
    rows = s.call(
        lambda: inst.core.conn.execute(
            "SELECT runtime, account, persona_json FROM runs WHERE task_id = ?",
            (replay.task_id,),
        ).fetchall()
    )
    models = {
        json.loads(r["persona_json"] or "{}").get("model") or "default" for r in rows
    }
    env = os.environ if er.b.environ is None else er.b.environ
    home = env.get("HOME") or os.environ.get("HOME")
    found = er._contamination(s, replay.task_id, tool_log)
    found += _review_scan(tool_log, replay.workspace, home, s.task.spec.pr.slug)
    review_cost = round(spent.cost_usd, 6)
    facts: dict[str, Any] = {
        "contaminated": bool(found),
        "contamination": found,
        "verdict": (verdict or {}).get("verdict"),
        "review_cost_usd": review_cost,
        "judge_cost_usd": 0.0,
        "cost_usd": review_cost,
        "cost_complete": spent.cost_complete,
        "tokens": spent.tokens,
        "agent_minutes": round(spent.minutes, 2),
        "models": sorted(models),
        "runtimes": sorted({r["runtime"] for r in rows}),
        "accounts": sorted({r["account"] for r in rows if r["account"]}),
        "budget": budget.model_dump(mode="json"),
        "judge": {k: cal.get(k) for k in ("status", "agreement", "model")},
        "operator_questions": op.operator_questions,
        "permission_questions": op.permission_questions,
        "findings": 0,
        "references": {},
        "candidates": 0,
        "matches": [],
        "recall_fixed": None,
        "false_alarms": None,
        "false_alarm_rate": None,
        "fixed_matched": None,
        "dismissed_matched": None,
        "unknown_matched": None,
    }
    if infra is not None:
        return {**facts, "outcome": "infra", "counted": False,
                "infra_reason": infra}  # fmt: skip
    if stop is not None:
        return {**facts, "outcome": "not_reviewed:cap", "counted": False,
                "reason": f"the task budget stopped the reviewer ({stop})"}  # fmt: skip
    if verdict is None:
        return {**facts, "outcome": "no_verdict", "counted": False,
                "reason": "the reviewer wrote no readable verdict.json"}  # fmt: skip
    assert s.task.spec.pr is not None
    refs = match.load_references(s.task.dir / s.task.spec.pr.reference_file)
    findings = match.findings_of(verdict)
    pairs = match.candidate_pairs(findings, refs)
    facts.update(
        findings=len(findings),
        references={o: sum(1 for r in refs if r.outcome == o) for o in match.OUTCOMES},
        candidates=len(pairs),
        outcome="reviewed",
        counted=not found,
    )
    if found or cal["status"] != "calibrated":
        return facts  # contaminated (excluded) or the gate refused: no judging
    client = _judge_client(er, s.core, inst.config)
    spend = judge_mod.Spend()

    async def judge_all() -> list[tuple[match.Finding, match.Reference, str]]:
        out = []
        for f, r in pairs:
            text = await judge_mod.decide(
                client,
                f"{f.where()}\n\n{f.text}",
                f"{r.where()}\n\n{r.body}",
                spend,
            )
            out.append((f, r, text))
        return out

    try:
        judged = s.call(judge_all)
    except Exception as exc:  # NoAccount, a failed or timed-out call
        return {**facts, "outcome": "infra", "counted": False,
                "cost_usd": round(review_cost + spend.usd, 6),
                "judge_cost_usd": round(spend.usd, 6),
                "infra_reason": f"the judge failed: {exc}"}  # fmt: skip
    judge_cost = round(spend.usd, 6)
    facts.update(
        matches=[
            {"finding": f.id, "reference": r.id, "outcome": r.outcome, "judged": v}
            for f, r, v in judged
        ],
        judge_cost_usd=judge_cost,
        cost_usd=round(review_cost + judge_cost, 6),
        **match.metrics(findings, refs, judged),
    )
    return facts


# --- the report's review section ----------------------------------------------------


def _pct(v: float | None) -> str:
    return "n/a" if v is None else f"{v * 100:.0f}%"


def review_section(run: dict[str, Any], rows: list[dict[str, Any]]) -> list[str]:
    """`report.md`'s review section (empty with no review rows)."""
    reviews = [r for r in rows if r.get("kind") == "review"]
    if not reviews:
        return []
    cal = run.get("review_calibration") or judge_mod.uncalibrated("not run")
    lines = ["## Review evals", ""]
    if cal.get("status") == "calibrated":
        lines.append(
            f"- Judge: calibrated, agreement {_pct(cal['agreement'])} on "
            f"{cal['pairs']} stored pairs ({cal['model']})"
        )
    else:
        lines.append(
            f"- **judge uncalibrated** ({cal.get('reason')}): recall and false "
            "alarms are not reported"
        )
    counted = [r for r in reviews if r.get("counted")]
    fixed_found = fixed_all = alarms = found_all = dismissed = 0
    with_recall = [r for r in counted if r.get("recall_fixed") is not None]
    for r in counted:
        if r.get("recall_fixed") is not None:
            fixed_all += int((r.get("references") or {}).get("fixed", 0))
            fixed_found += int(r.get("fixed_matched") or 0)
        if r.get("false_alarms") is not None:
            alarms += r["false_alarms"]
            found_all += r.get("findings") or 0
            dismissed += r.get("dismissed_matched") or 0
    if cal.get("status") == "calibrated":
        lines += [
            f"- Recall of fixed comments: {fixed_found}/{fixed_all} over "
            f"{len(with_recall)} counted PRs with fixed comments",
            f"- False alarms: {alarms}/{found_all} findings. {FALSE_ALARM_NOTE}",
            f"- Matches on dismissed comments (shown apart): {dismissed}",
        ]
    lines += [
        "",
        "| PR task | Outcome | Counted | Findings | Recall (fixed) "
        "| False alarms | Dismissed matched | Cost |",
        "|---|---|---|---|---|---|---|---|",
    ]
    for r in reviews:
        why = " (contaminated)" if r.get("contaminated") else ""
        fa, dm = r.get("false_alarms"), r.get("dismissed_matched")
        alarms_cell = "n/a" if fa is None else f"{fa} ({_pct(r['false_alarm_rate'])})"
        lines.append(
            f"| {r['task_id']} | {r['outcome']}{why} "
            f"| {'yes' if r.get('counted') else 'no'} | {r.get('findings', '')} "
            f"| {_pct(r.get('recall_fixed'))} | {alarms_cell} "
            f"| {'n/a' if dm is None else dm} "
            f"| {float(r.get('cost_usd') or 0.0):.2f} |"
        )
    excluded = [r["task_id"] for r in reviews if r.get("contaminated")]
    if excluded:
        lines += [
            "",
            "- Excluded as contaminated (the reviewer read the PR's later "
            f"state): {', '.join(excluded)}",
        ]
    return lines


# P3 Task 7 fix round 1: the section joins Task 6's report through its hook
def _section(ctx: "report.Context") -> list[str]:
    return review_section(ctx.run, ctx.rows)


report.register_section(_section)
