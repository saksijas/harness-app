"""The Core steps of a delivery (M4 Task 14): freeze and validate, the
verdict acceptor, returns to the builder (corrections and the cycle cap)
and the agent-configuration gate. Resolved by the engine through its
tables: `STEP_RUNNERS` (FreezeStep, ValidateStep), `VERDICT_ACCEPTOR`
(accept_verdict), `RETURN_TO_BUILDER` (return_to_builder_tx) and
`CORE_RECOVER` (recover).

Rules this module keeps:
- A Core step runs no agent: it claims the task reservation as
  `core:<kind>` (or waits: a run still holds it and its end kicks
  `advance`) and releases it in `finally`.
- A candidate is a SHA Core measured itself (`gitops.measure`) against a
  target SHA the remote reported (`gitops.fetch_target`, ls-remote); the
  candidate row and the next step are one transaction.
- Fix-ups at freeze (dirty tree, wrong branch, detached HEAD, empty change,
  conflicts, a `git status` that timed out) consume no cycle; after
  `delivery.fixup_cap` of them in a row a failure question asks.
- Validation runs through the daemon's runner (`validation.runner_for` when
  none was injected): a missing sandbox or a preflight refusal is
  `infra_error` (no cycle, `retry_validation`); a failed required command is
  one cycle with one Critical packet per failed command.
- One counter (`cycles_used`) covers validation, review and agent-config
  returns; at the cap a return raises the cap question instead (its
  `one_more_cycle` is the only plan entry that may consume a cycle past
  the cap: the engine's `_check_answerable`).
- A verdict is bound to the step's binding and step id (`review.py`); a
  stale or foreign one is rejected with the expected values, never fixed.
- A candidate changing agent configuration reaches no reviewer without an
  operator `allow` on a question about that very candidate.
- Git, sandbox and file IO run in threads; SQLite stays on the loop.
"""

import asyncio
import json
import logging
import sys
from pathlib import Path
from typing import Any

from switchboard.core import (
    workspace_env,  # P1 Task 1
    worktrees,  # M4S final fix D
)
from switchboard.core.github import GitHubError
from switchboard.core.service import Core, NotFound
from switchboard.core.store import new_id
from switchboard.core.worktrees import WorktreeError, guard_git_config  # M4S T13
from switchboard.workflow import (
    blockers,  # Pair Task 14
    gitops,
    questions,
    records,
    review,
    transitions,
    validation,
)
from switchboard.workflow.agent_steps import _fresh_detached
from switchboard.workflow.engine import DeliveryEngine, InvariantBroken, failure_body
from switchboard.workflow.outputs import Read
from switchboard.workflow.prompting import CORRECTION_SOURCES
from switchboard.workflow.records import (
    OPEN_STATES,
    Candidate,
    Step,
    Validation,
    Verdict,
    WorkflowView,
)
from switchboard.workflow.transitions import Conflict

log = logging.getLogger(__name__)

FREEZE_ACTIONS = ["retry_step", "manual", "cancel"]
INFRA_ACTIONS = ["retry_validation", "manual", "cancel"]
CAP_ACTIONS = list(questions.CAP_ACTIONS)
CORE_STEP_KINDS = ("freeze", "validate")


# --- shared helpers ----------------------------------------------------------


def _candidate(core: Core, cand_id: Any) -> Candidate:
    if not isinstance(cand_id, str):
        raise InvariantBroken("the step names no candidate")
    try:
        return records.get_candidate(core, cand_id)
    except NotFound:
        raise InvariantBroken(f"candidate {cand_id} does not exist") from None


async def _after(engine: DeliveryEngine, wf_id: str) -> None:
    """Post a question the transaction may have raised; a step run that
    ended there freed a run slot, so pump the queue in the background."""
    await engine.notify_workflow_question(wf_id)
    if not engine._stopped:
        engine._spawn(engine.manager.pump_queue())


def allowed_by(core: Core, candidate: Candidate) -> str | None:
    """The id of an answered agent-config question about exactly this
    candidate whose answer was `allow` (the newest), or None. M4 Wave 3
    review A (M4): only the operator's answer counts, never the
    orchestrator's."""
    rows = core.conn.execute(
        "SELECT id, body_json, answer_json, answered_by FROM workflow_questions"
        " WHERE workflow_id = ? AND kind = 'approval' AND status = 'answered'"
        " ORDER BY created_at DESC, rowid DESC",
        (candidate.workflow_id,),
    ).fetchall()
    for row in rows:
        body = json.loads(row["body_json"])
        answer = json.loads(row["answer_json"] or "{}")
        if (
            body.get("gate") == "agent_config"
            and body.get("candidate_id") == candidate.id
            and answer.get("action") == "allow"
            and row["answered_by"] != "orchestrator"
        ):
            return str(row["id"])
    return None


def needs_agent_config_allow(core: Core, candidate: Candidate) -> bool:
    """The candidate changes agent configuration and the operator has not
    allowed it (M4 Wave 3 review A, M1)."""
    return bool(candidate.agent_config_paths) and allowed_by(core, candidate) is None


def agent_config_body(
    question_id: str,
    candidate: Candidate,
    *,
    allow: dict,
    deny: dict | None,
    detail: str | None = None,
    kinds: list[str] | None = None,  # M4S final fix E
) -> dict:
    """An agent-config approval question about `candidate` (spec §4.4).
    Without `deny` (Task 15's draft publish) the actions are allow, manual
    and cancel. `question_id` is the id the question is raised with (the
    deny packet is named after it). M4S final fix E: `kinds`
    (gitops.gate_kinds) becomes `config_kinds`, which picks the gate's
    effect lines."""
    paths = list(candidate.agent_config_paths)
    stat = [
        {"path": c["path"], "added": c.get("added"), "deleted": c.get("deleted")}
        for c in candidate.changed
        if c.get("path") in paths
    ]
    actions = (
        ["allow", "deny", "manual", "cancel"] if deny else ["allow", "manual", "cancel"]
    )
    plan = {"allow": allow, **({"deny": deny} if deny else {})}
    body = {
        "gate": "agent_config",
        "question_id": question_id,
        "candidate_id": candidate.id,
        "head_sha": candidate.head_sha,
        "paths": paths,
        "diff_stat": stat,
        "actions": actions,
        "plan": plan,
    }
    if detail:
        body["detail"] = detail
    # M4S final fix E
    if kinds is not None:
        body["config_kinds"] = list(kinds)
    # end M4S final fix E
    return body


def rereview_target(core: Core, wf_id: str, candidate: Candidate) -> Verdict | None:
    """The verdict this candidate answers: the newest accepted verdict on an
    earlier candidate of the workflow (stale ones never count)."""
    row = core.conn.execute(
        "SELECT v.* FROM verdicts v JOIN candidates c ON c.id = v.candidate_id"
        " WHERE c.workflow_id = ? AND c.seq < ? AND v.status = 'accepted'"
        " ORDER BY v.created_at DESC, v.rowid DESC LIMIT 1",
        (wf_id, candidate.seq),
    ).fetchone()
    return Verdict.from_row(row) if row else None


def review_input(
    core: Core, view: WorkflowView, candidate: Candidate, va: Validation
) -> dict[str, Any]:
    """The review step's input: the candidate, its passed validation, the
    binding the verdict must echo, and the verdict it re-reviews (if any)."""
    inp: dict[str, Any] = {
        "candidate_id": candidate.id,
        "validation_id": va.id,
        "binding": review.binding_for(view, candidate, va),
    }
    prior = rereview_target(core, view.workflow.id, candidate)
    if prior is not None:
        inp["rereview_of"] = prior.id
    return inp


def prior_correction_set(core: Core, wf_id: str, prior: Verdict) -> list[dict]:
    """The correction set the builder answered for `prior` (the packets the
    re-review must resolve, with their stable refs): the newest build step
    whose correction set came from that verdict; without one (none was
    opened), the verdict's own packets."""
    for s in reversed(records.steps_of(core, wf_id)):
        cs = s.input.get("correction_set") if s.kind == "build" else None
        if isinstance(cs, dict) and cs.get("source_id") == prior.id:
            return list(cs.get("packets") or [])
    return [
        {**p, "ref": f"{prior.id}/{p['id']}", "carried": False} for p in prior.packets
    ]


# M4 final product: the cap question's sentence, per correction source, with
# correct plurals.
def _count(n: int, word: str) -> str:
    return f"{n} {word}" if n == 1 else f"{n} {word}s"


def cap_detail(source: str, corrections: int, cycles: int) -> str:
    n = _count(corrections, "correction")
    after = f"after {_count(cycles, 'correction cycle')}"
    still = f"{n} {'is' if corrections == 1 else 'are'} still required {after}"
    if source == "agent_config":
        # M4S Task 18: the gate covers CI config too (spec §2 wording).
        return f"You denied the agent or CI configuration change; {still}."
        # end M4S Task 18
    if source == "validation":
        return f"Required validation still fails; {still}."
    who = CORRECTION_SOURCES.get(source, source)
    return f"{who[0].upper()}{who[1:]} still requires {n} {after}."


# end M4 final product


def _cap_summary(source: str, packets: list[dict]) -> str:
    who = CORRECTION_SOURCES.get(source, source)
    lines = [f"{who} still asks for:"]
    lines += [f"- {p.get('summary_plain', '')}" for p in packets[:20]]
    if len(packets) > 20:
        lines.append(f"- and {len(packets) - 20} more")
    return "\n".join(lines)


# --- returns to the builder ---------------------------------------------------


def return_to_builder_tx(
    engine: DeliveryEngine,
    view: WorkflowView,
    step: Step,
    *,
    packets: list[dict],
    source: str,
    source_id: str,
    outcome: str,
) -> str | None:
    """In the caller's transaction (spec §7): either the cap question (its
    id is returned) or one cycle and the correction build step (None).
    `step` is closed `succeeded` only if it is still open (an agent-config
    `deny` comes after its validate step closed)."""
    core = engine.core
    wf = records.get_workflow(core, view.workflow.id)  # this transaction's rows
    still_open = records.get_step(core, step.id).state in OPEN_STATES
    correction = {
        "correction_set": {"source": source, "source_id": source_id, "packets": packets}
    }
    # Pair Task 14: a packet seen in an earlier cycle stops the loop with one
    # `stuck_repeat` question (spec §6.4 fix 1; F4: any repeat), before the
    # cap: so the cap's one_more_cycle is offered only when packets differ.
    # Fix round 1 (ruling): validation packets by their evidence, stopping
    # after VALIDATION_STREAK cycles in a row; every other packet at its
    # first repeat in a later cycle.
    is_validation = source == "validation"
    key_text = blockers.validation_text if is_validation else blockers.packet_text
    seen = blockers.record_tx(
        core,
        wf.id,
        wf.cycles_used + 1,
        [(p.get("id"), key_text(p)) for p in packets],
        streak=is_validation,
    )
    if (i := blockers.first_repeat(seen)) is not None:
        if still_open:
            transitions.close_and_next_tx(core, step.id, "succeeded", None)
        return blockers.raise_stuck_tx(
            core,
            wf_id=wf.id,
            task_id=wf.task_id,
            step_id=step.id,
            seen=seen[i],
            text=blockers.packet_text(packets[i]),
            packets=packets,
            source=source,
        )
    # end Pair Task 14
    if wf.cycles_used >= wf.cycle_cap:
        if still_open:
            transitions.close_and_next_tx(core, step.id, "succeeded", None)
        latest = records.latest_candidate(core, wf.id)
        if latest is None:
            raise InvariantBroken(f"workflow {wf.id} reached its cap with no candidate")
        qid = new_id("q")  # the publish_draft plan names its own question
        body = {
            "error_kind": "cycle_cap",
            "detail": cap_detail(source, len(packets), wf.cycles_used),
            "summary_plain": _cap_summary(source, packets),
            "packets": [
                {
                    "id": p.get("ref"),
                    "summary_plain": p.get("summary_plain"),
                    "file": p.get("file"),
                    "line_start": p.get("line_start"),
                    "severity": p.get("severity"),
                }
                for p in packets
            ],
            "actions": list(CAP_ACTIONS),
            # Plan review I6: the paths a draft would publish (Task 15 gates
            # publish_draft on an explicit allow for them).
            "agent_config_paths": list(latest.agent_config_paths),
            "plan": {
                "one_more_cycle": {
                    "next": "build",
                    "purpose": "correction",
                    "cycle": True,
                    "extend_cap": True,
                    "reason": outcome,
                    "source": source_id,
                    "input": correction,
                },
                "publish_draft": {
                    "next": "publish",
                    "purpose": "initial",
                    "input": {
                        "candidate_id": latest.id,
                        "not_approved": True,
                        "unresolved": packets,
                        # M4 final product: the PR body's heading names it.
                        "unresolved_source": source,
                        "cap_question": qid,
                        "agent_config_paths": list(latest.agent_config_paths),
                        "agent_config_allowed_by": allowed_by(core, latest),
                    },
                },
            },
        }
        return questions.raise_tx(
            core,
            wf_id=wf.id,
            step_id=step.id,
            kind="failure",
            body=body,
            question_id=qid,
        )
    transitions.bump_cycle_tx(core, wf.id, reason=outcome, source=source_id)
    if still_open:
        transitions.close_and_next_tx(
            core, step.id, "succeeded", "build", purpose="correction", input=correction
        )
    else:
        transitions.insert_step_tx(
            core, wf.id, "build", purpose="correction", input=correction
        )
    return None


# --- freeze -------------------------------------------------------------------


def _since_last_candidate(view: WorkflowView, step: Step) -> list[Step]:
    """The steps before `step`, newest first, back to (not including) the
    freeze that recorded the last candidate."""
    out: list[Step] = []
    for s in reversed(view.steps):
        if s.seq >= step.seq:
            continue
        if s.kind == "freeze" and s.candidate_id is not None:
            break
        out.append(s)
    return out


def pushed_decision(core: Core, wf_id: str) -> bool:
    """Core's answer to "is the task branch on GitHub already?" for a
    conflicts fix-up: any push op of this workflow may have landed, so the
    builder merges (never rewrites). Task 15 may pass its own reconciled
    value in the fix-up input instead."""
    return any(op.kind == "push" for op in records.ops_of(core, wf_id))


class FreezeStep:
    """The `freeze` Core step (spec §3.2)."""

    def __init__(self, engine: DeliveryEngine) -> None:
        self.e = engine

    async def run(self, view: WorkflowView, step: Step) -> None:
        e, core, wf = self.e, self.e.core, view.workflow
        if not core.claim_workspace(view.task.id, holder="core:freeze"):
            return  # a run still holds it; its end kicks advance
        held = None  # M4S final fix D: the guard re-checked per git call
        try:
            if not transitions.cas_step(
                core, step.id, ("pending", "running"), "running"
            ):
                return
            build = records.live_workspace(core, view.task.id, "build")
            if build is None:
                raise InvariantBroken(f"task {view.task.id} has no live build worktree")
            try:
                repo = e.config.repo(view.task.repo)
            except KeyError:
                await self._fail(
                    view, step, f"repo {view.task.repo!r} is not registered"
                )
                return
            if e.github is None:
                await self._fail(view, step, "GitHub auth is not configured here")
                return
            fetched: gitops.Fetched | None = None
            try:
                # M4S Task 13: the first Core git call in the build worktree
                # after the build run (`git status` runs clean filters) waits
                # for the laptop .git/config guard; a refusal is freeze_failed
                # with the trust fix (retry_step).
                # M4S final fix D: and re-checked right before each git call
                # of the step (fetch, status, measure).
                held = worktrees.hold(
                    repo, await guard_git_config(core, repo, e.config)
                )
                # end M4S Task 13
                auth = await e.remote_auth()
                fetched = await asyncio.to_thread(
                    gitops.fetch_target, auth, repo, wf.repo_slug, wf.base_ref
                )
                measured = await asyncio.to_thread(
                    gitops.measure,
                    repo,
                    Path(build.path),
                    wf.branch,
                    fetched.target_sha,
                )
                # M4L wave-1 fixes (7a): a Linear delivery's commit messages
                # name no other Linear issue (a fix-up otherwise).
                # P2b Task 5: read once; the GitHub check below needs it too.
                count = await asyncio.to_thread(
                    gitops.commit_count,
                    repo,
                    measured.base_sha,
                    measured.head_sha,
                )
                if count > gitops.MAX_MESSAGES:
                    raise gitops.FreezeRefusal(
                        "github_refs",
                        f"too many commits to check for closing words: "
                        f"{count} > {gitops.MAX_MESSAGES}; squash the branch",
                    )
                messages = await asyncio.to_thread(
                    gitops.commit_messages,
                    repo,
                    measured.base_sha,
                    measured.head_sha,
                )
                # end P2b Task 5
                if view.task.linear_id:
                    keys = tuple(
                        r.linear_team for r in self.e.config.repos if r.linear_team
                    )
                    if others := gitops.other_linear_refs(
                        messages, own=view.task.linear_id, team_keys=keys
                    ):
                        raise gitops.FreezeRefusal(
                            "linear_refs",
                            "commit messages must not reference other Linear "
                            "issues: " + ", ".join(others[:20]),
                        )
                # end M4L wave-1 fixes (7a)
                # P2b Task 5: no delivery's commit message closes another
                # GitHub issue (its own too: only the PR body's line may close it).
                if closed := gitops.github_closes(messages, slug=wf.repo_slug):
                    mine = view.task.github_issue
                    raise gitops.FreezeRefusal(
                        "github_refs",
                        "commit messages must not close issues"
                        + (
                            f"; Switchboard's PR line closes {mine} when appropriate"
                            if mine
                            else ""
                        )
                        + ": "
                        + ", ".join(closed[:20]),
                    )
                # end P2b Task 5
            except gitops.FreezeRefusal as refusal:
                assert fetched is not None  # measure runs after the fetch
                await self._refused(view, step, refusal, fetched)
                return
            except (WorktreeError, GitHubError, OSError, ValueError) as exc:
                # incl. gitops.TargetMismatch (C1) and a planted .git/shallow
                await self._fail(view, step, str(exc))
                return
            correction_of = next(
                (
                    s.input["correction_set"].get("source_id")
                    for s in _since_last_candidate(view, step)
                    if s.kind == "build"
                    and isinstance(s.input.get("correction_set"), dict)
                ),
                None,
            )
            with core.tx():
                cand_id = transitions.insert_candidate_tx(
                    core,
                    wf_id=wf.id,
                    step_id=step.id,
                    measured=measured,
                    target_ref=fetched.target_ref,
                    branch=wf.branch,
                    correction_of=correction_of,
                )
                if not transitions.cas_step_tx(
                    core, step.id, ("running",), "running", candidate_id=cand_id
                ):
                    raise Conflict(f"freeze step {step.id} is not running")
                transitions.close_and_next_tx(
                    core,
                    step.id,
                    "succeeded",
                    "validate",
                    input={"candidate_id": cand_id},
                )
        finally:
            worktrees.unhold(held)  # M4S final fix D
            core.release_workspace(view.task.id, run_id=None, reason="freeze done")

    async def _fail(self, view: WorkflowView, step: Step, detail: str) -> None:
        await self.e.fail_step(
            view,
            step,
            error_kind="freeze_failed",
            detail=f"could not freeze the candidate: {detail}"[:1000],
            actions=list(FREEZE_ACTIONS),
        )

    async def _refused(
        self,
        view: WorkflowView,
        step: Step,
        refusal: gitops.FreezeRefusal,
        fetched: gitops.Fetched,
    ) -> None:
        """A fix-up build (no cycle), or after `fixup_cap` of them since the
        last candidate a failure question whose retry freezes again."""
        e, core, wf = self.e, self.e.core, view.workflow
        paths = list(refusal.paths[:50])
        detail = str(refusal) + (f": {', '.join(paths[:20])}" if paths else "")
        done = sum(
            1
            for s in _since_last_candidate(view, step)
            if s.kind == "build" and s.purpose == "fixup"
        )
        cap = e.config.settings.delivery.fixup_cap
        if done >= cap:
            await e.fail_step(
                view,
                step,
                error_kind=f"freeze_{refusal.kind}",
                detail=f"{detail} (still, after {done} fix-up build(s))"[:1000],
                actions=list(FREEZE_ACTIONS),
            )
            return
        fixup: dict[str, Any] = {
            "kind": refusal.kind,
            "reason": str(refusal),
            "paths": paths,
            "target_ref": fetched.target_ref,
            "target_sha": fetched.target_sha,
        }
        if refusal.kind == "conflicts":
            fixup["pushed"] = pushed_decision(core, wf.id)
        with core.tx():
            transitions.close_and_next_tx(
                core,
                step.id,
                "failed",
                "build",
                purpose="fixup",
                input={"fixup": fixup},
                error=detail,
            )


# --- validate -----------------------------------------------------------------


class ValidateStep:
    """The `validate` Core step (spec §5)."""

    platform: str = sys.platform  # what validation.runner_for checks

    def __init__(self, engine: DeliveryEngine) -> None:
        self.e = engine

    def runner(self, repo: str | None = None) -> validation.CheckRunner:
        """The injected runner (tests), else the daemon's: a sandbox, or one
        that refuses with the reason. fullaccess: a full-access `repo`'s
        runs unsandboxed (validation.FullAccessCheckRunner)."""
        if self.e.check_runner is not None:
            return self.e.check_runner
        return validation.runner_for(
            self.e.config, repo=repo, platform=self.platform  # fullaccess
        )

    async def run(self, view: WorkflowView, step: Step) -> None:
        e, core = self.e, self.e.core
        cand = _candidate(core, step.input.get("candidate_id"))
        # Pair Task 18: a step waiting on another delivery's config error
        # runs again only once that error's item is no longer open.
        if step.state == "waiting":
            if config_error_open(core, step.input.get("config_key")):
                return
            if not transitions.cas_step(core, step.id, ("waiting",), "pending"):
                return
        # end Pair Task 18
        if not core.claim_workspace(view.task.id, holder="core:validate"):
            return
        try:
            if not transitions.cas_step(
                core, step.id, ("pending", "running"), "running", candidate_id=cand.id
            ):
                return
            try:
                repo = e.config.repo(view.task.repo)
            except KeyError:
                await self._infra(
                    view, step, f"repo {view.task.repo!r} is not registered"
                )
                return
            if repo.validation is None:
                await self._infra(
                    view, step, "the repo has no validation block in repos.yaml"
                )
                return
            attempt = len(records.validations_of(core, cand.id)) + 1
            root = e.config.settings.worktree_root / repo.alias
            try:
                # M4S Task 13: the laptop .git/config guard (an infra_error
                # with the trust fix; retry_validation).
                git_config = await guard_git_config(core, repo, e.config)
                # end M4S Task 13
                # A path that exists (an earlier attempt ran candidate code
                # there, or it was planted) is never reused: -2, -3, ...
                path = await asyncio.to_thread(
                    _fresh_detached,
                    repo,
                    root,
                    f"{view.task.id}.c{cand.seq}.check",
                    cand.head_sha,
                    git_config=git_config,  # M4S Task 13
                )
            except (WorktreeError, OSError, ValueError) as exc:
                await self._infra(view, step, f"the check checkout failed: {exc}")
                return
            ws = transitions.add_workspace(
                core,
                task_id=view.task.id,
                kind="check",
                path=str(path),
                sha=cand.head_sha,
                candidate_id=cand.id,
            )
            with core.tx():
                transitions.set_candidate_status_tx(core, cand.id, "validating")
            out = await validation.run_validation(
                core,
                wf_id=view.workflow.id,
                candidate_id=cand.id,
                candidate_sha=cand.head_sha,
                tree_sha=cand.tree_sha,
                checkout=path,
                workspace_id=ws,
                validation=repo.validation,
                runner=self.runner(repo.alias),  # fullaccess: per repo
                attempt=attempt,
                log_dir=e.validation_log_dir,
                monotonic=e.monotonic,
                # P1 Task 1: SB_WORKTREE is the check checkout
                identity=workspace_env.identity_for(
                    core, view.task.id, repo_root=repo.path, worktree=path
                ),
                # end P1 Task 1
            )
            if out.status == "infra_error":
                await self._infra(
                    view, step, out.infra_reason or "infrastructure error"
                )
            elif out.status == "passed":
                await self._passed(view, step, cand, out)
            else:
                await self._failed(view, step, cand, out)
        finally:
            core.release_workspace(view.task.id, run_id=None, reason="validation done")

    async def _infra(self, view: WorkflowView, step: Step, reason: str) -> None:
        """No cycle: `retry_validation` reruns this step's input in a fresh
        check checkout."""
        await self.e.fail_step(
            view,
            step,
            error_kind="infra_error",
            detail=f"validation could not run: {reason}"[:2000],
            actions=list(INFRA_ACTIONS),
        )

    async def _passed(
        self, view: WorkflowView, step: Step, cand: Candidate, out: validation.Outcome
    ) -> None:
        core, wf_id = self.e.core, view.workflow.id
        va = records.get_validation(core, out.validation_id)
        inp = review_input(core, view, cand, va)
        # M4S final fix E: which kinds of configuration a gate would hold (its
        # effect lines), read off the loop before the gate check, so nothing
        # awaits between the check and the transaction; never raises.
        kinds = (
            await gitops.gate_kinds_for(
                self.e.config,
                view.task.repo,
                cand.base_sha,
                cand.head_sha,
                list(cand.agent_config_paths),
            )
            if cand.agent_config_paths
            else None
        )
        # end M4S final fix E
        gate = needs_agent_config_allow(core, cand)
        with core.tx():
            transitions.set_candidate_status_tx(core, cand.id, "validated")
            if gate:
                # Spec §4.4: the operator allows the reviewer to load it
                # first; deny is a return to the builder like any other.
                qid = new_id("q")
                body = agent_config_body(
                    qid,
                    cand,
                    allow={"next": "review", "input": inp, "candidate_id": cand.id},
                    deny={
                        "return_to_builder": {
                            "source": "agent_config",
                            "source_id": qid,
                            "outcome": "agent_config_denied",
                            "packets": [
                                review.agent_config_packet(
                                    qid, list(cand.agent_config_paths)
                                )
                            ],
                        }
                    },
                    kinds=kinds,  # M4S final fix E
                )
                transitions.close_and_next_tx(core, step.id, "succeeded", None)
                questions.raise_tx(
                    core,
                    wf_id=wf_id,
                    step_id=step.id,
                    kind="approval",
                    body=body,
                    question_id=qid,
                )
            else:
                transitions.close_and_next_tx(core, step.id, "succeeded", None)
                transitions.insert_step_tx(
                    core, wf_id, "review", input=inp, candidate_id=cand.id
                )
        await self.e.notify_workflow_question(wf_id)

    async def _failed(
        self, view: WorkflowView, step: Step, cand: Candidate, out: validation.Outcome
    ) -> None:
        core = self.e.core
        # Pair Task 18: a check that cannot run as configured is the
        # operator's, not the builder's: no correction, no cycle.
        if await self._config_error(view, step, out):
            return
        # end Pair Task 18
        packets = review.validation_packets(
            out.validation_id, records.receipts_of(core, out.validation_id)
        )
        with core.tx():
            transitions.set_candidate_status_tx(core, cand.id, "validation_failed")
            return_to_builder_tx(
                self.e,
                view,
                step,
                packets=packets,
                source="validation",
                source_id=out.validation_id,
                outcome="failed",
            )
        await self.e.notify_workflow_question(view.workflow.id)

    # Pair Task 18 (ruling F11)
    async def _config_error(
        self, view: WorkflowView, step: Step, out: validation.Outcome
    ) -> bool:
        """The first required check that failed as a config error, if any:
        True when it was handled. The first delivery to meet an error raises
        the one `config_error` failure question (Retry re-runs this validate
        step; the builder never runs for it). A delivery that meets the same
        error while that question is pending raises nothing: its step waits
        (`waiting`, `config_key` in its input) with an Unread item, and runs
        again once the question is answered or closed."""
        core = self.e.core
        found: validation.ConfigError | None = None
        for r in records.receipts_of(core, out.validation_id):
            if r.required and r.status == "failed":
                found = validation.config_error(
                    view.task.repo, r.name, validation.CommandResult.of_receipt(r)
                )
                if found is not None:
                    break
        if found is None:
            return False
        if config_error_open(core, found.key):
            self._wait_on(view, step, found)
            return True

        def free_key() -> None:
            # An earlier item of this key belongs to a question that is no
            # longer pending: it keeps its row under another key, so the
            # new question gets an item (and a push) of its own.
            core.conn.execute(
                "UPDATE attention_items SET key = key || '#' || id WHERE key = ?",
                (found.key,),
            )
            core._event(
                "workflow",
                view.workflow.id,
                "config_error.raised",
                key=found.key,
                check=found.name,
                cause=found.cause,
            )

        await self.e.fail_step(
            view,
            step,
            error_kind="config_error",
            detail=found.text,
            actions=list(INFRA_ACTIONS),
            extra={
                "config_key": found.key,
                "attention_key": found.key,
                "check": found.name,
                "cause": found.cause,
                "repo": found.repo,
            },
            also=free_key,
        )
        return True

    def _wait_on(
        self, view: WorkflowView, step: Step, found: validation.ConfigError
    ) -> None:
        from switchboard import attention, attention_store

        core = self.e.core
        rest = found.key.removeprefix("config_error:")
        item_key = f"config_error:{view.task.id}:{rest}"
        with core.tx():
            if not transitions.cas_step_tx(
                core,
                step.id,
                ("running",),
                "waiting",
                input={**step.input, "config_key": found.key},
            ):
                raise Conflict(f"step {step.id} is not running")
            core._event(
                "workflow",
                view.workflow.id,
                "config_error.waiting",
                key=found.key,
                check=found.name,
                step_id=step.id,
            )
            core.conn.execute(
                "UPDATE attention_items SET key = key || '#' || id WHERE key = ?"
                " AND closed_at IS NOT NULL",
                (item_key,),
            )
            attention_store.record_tx(
                core,
                attention.Event(
                    kind="config_error.waiting",
                    key=item_key,
                    task_id=view.task.id,
                    at=core.clock(),
                ),
            )

    # end Pair Task 18


# Pair Task 18 (ruling F11): the one open config error per key, and the
# deliveries waiting on it.
WAITING_CONFIG = "waiting_config"  # the stage reason of a waiting delivery


def config_error_open(core: Core, key: Any) -> bool:
    """A `config_error` failure question with this key is pending."""
    if not isinstance(key, str) or not key:
        return False
    row = core.conn.execute(
        "SELECT 1 FROM workflow_questions WHERE status = 'pending'"
        " AND kind = 'failure'"
        " AND json_extract(body_json, '$.error_kind') = 'config_error'"
        " AND json_extract(body_json, '$.config_key') = ?",
        (key,),
    ).fetchone()
    return row is not None


def open_config_errors(conn: Any) -> list[tuple[str, str]]:
    """(key, plain text) of every pending config error, oldest first, from
    `conn` (Core's, or doctor's read-only one; rows by column name)."""
    rows = conn.execute(
        "SELECT json_extract(body_json, '$.config_key') AS key,"
        " json_extract(body_json, '$.detail') AS text FROM workflow_questions"
        " WHERE status = 'pending' AND kind = 'failure'"
        " AND json_extract(body_json, '$.error_kind') = 'config_error'"
        " ORDER BY created_at, rowid"
    ).fetchall()
    return [(str(r["key"]), str(r["text"])) for r in rows]


def release_config_waits(engine: DeliveryEngine, *, kick: bool = True) -> list[str]:
    """Every delivery whose validate step waits on a config error that is
    no longer open (its question answered: Retry, Manual, Cancel; or closed
    with its task): the step goes back to `pending` (so the rows move, and
    the LangGraph executor's park on an unchanged fingerprint ends too) and
    its workflow is kicked (`kick`); it validates again. Returns the
    workflow ids released. Never raises (logged)."""
    core = engine.core
    kicked: list[str] = []
    try:
        rows = core.conn.execute(
            "SELECT id, workflow_id, json_extract(input_json, '$.config_key') AS key"
            " FROM workflow_steps WHERE kind = 'validate' AND state = 'waiting'"
            " ORDER BY rowid"
        ).fetchall()
        for r in rows:
            if config_error_open(core, r["key"]):
                continue
            if transitions.cas_step(core, r["id"], ("waiting",), "pending"):
                kicked.append(r["workflow_id"])
    except Exception:
        log.exception("could not release the deliveries waiting on a config error")
    if kick:  # recovery: the engine kicks every open workflow after it
        for wf_id in kicked:
            engine.kick(wf_id)
    return kicked


# end Pair Task 18


# --- verdicts -----------------------------------------------------------------


async def accept_verdict(
    engine: DeliveryEngine, view: WorkflowView, step: Step, got: Read
) -> list[str]:
    """Check a schema-valid verdict against the step's binding and scope
    (problems go back to the reviewer as a follow-up); an accepted one is
    stored and moves the workflow on in one transaction: publish on
    `approved`, a return to the builder (or the cap question) on
    `corrections_required`. Empty list: accepted."""
    core, wf = engine.core, view.workflow
    body = got.body
    if body is None:
        raise InvariantBroken(f"review step {step.id} handed over no verdict body")
    cand = _candidate(core, step.input.get("candidate_id"))
    repo = engine.config.repo(view.task.repo)
    prior: Verdict | None = None
    if rid := step.input.get("rereview_of"):
        try:
            prior = records.get_verdict(core, rid)
        except NotFound:
            raise InvariantBroken(f"verdict {rid} does not exist") from None
    prior_set = prior_correction_set(core, wf.id, prior) if prior else []
    delta: list[str] = []
    if prior is not None:
        delta = await asyncio.to_thread(
            gitops.delta_files, repo, prior.reviewed_sha, cand.head_sha
        )

    def exists(sha: str, path: str) -> bool:
        return gitops.exists_at(repo, sha, path)

    problems = await asyncio.to_thread(
        review.check_verdict,
        step,
        body,
        prior=prior,
        prior_set=prior_set,
        delta=delta,
        exists_at=exists,
    )
    if problems:
        return problems
    run = view.run
    if run is None:
        raise InvariantBroken(f"review step {step.id} has no run")
    current = records.get_candidate(core, cand.id)
    va = records.latest_validation(core, cand.id)
    stale = (
        current.status == "superseded"
        or va is None
        or va.evidence_digest != body["evidence_digest"]
    )
    await engine.manager.close_session(run.id)
    with core.tx():
        out = transitions.record_output_tx(
            core,
            wf_id=wf.id,
            step_id=step.id,
            run_id=run.id,
            kind="verdict",
            schema=got.schema,
            author="agent",
            status="accepted",
            body=body,
            text=None,
            sha256=got.sha256,
            problems=[],
        )
        vd = transitions.insert_verdict_tx(
            core,
            step=step,
            run=run,
            output_id=out,
            body=body,
            candidate_id=cand.id,
            status="stale" if stale else "accepted",
            persona_id=wf.personas.get("review"),
        )
        # fullaccess accounts: a review the fallback ran on a builder account
        # (a fresh session) says so in its verdict's record
        if run.account and run.account in engine.builder_accounts(wf.id):
            core._event(
                "workflow",
                wf.id,
                "review.same_account",
                verdict_id=vd,
                step_id=step.id,
                run_id=run.id,
                account=run.account,
            )
        # end fullaccess accounts
        core._set_run_status_tx(
            run.id, "done", reason="verdict recorded", step_id=step.id
        )
        if stale:
            # A guard (one open step per workflow means a candidate cannot
            # move while its review is open): never publish on it.
            detail = f"verdict {vd} was recorded for a candidate that changed"
            transitions.close_and_next_tx(
                core, step.id, "superseded", None, error=detail, output_id=out
            )
            latest = records.latest_candidate(core, wf.id)
            latest_va = records.latest_validation(core, latest.id) if latest else None
            plan: dict[str, dict] = {}
            actions = ["manual", "cancel"]
            if (
                latest is not None
                and latest_va is not None
                and latest_va.status == "passed"
                and needs_agent_config_allow(core, latest)
            ):
                # M4 Wave 3 review A (M1): back through validate, whose pass
                # asks the agent-config gate before any reviewer loads it.
                actions = ["retry_validation", "manual", "cancel"]
                plan["retry_validation"] = {
                    "next": "validate",
                    "purpose": "retry",
                    "input": {"candidate_id": latest.id},
                }
            elif (
                latest is not None
                and latest_va is not None
                and latest_va.status == "passed"
            ):
                actions = ["retry_step", "manual", "cancel"]
                plan["retry_step"] = {
                    "next": "review",
                    "purpose": "retry",
                    "input": review_input(core, view, latest, latest_va),
                    "candidate_id": latest.id,
                }
            questions.raise_tx(
                core,
                wf_id=wf.id,
                step_id=step.id,
                kind="failure",
                body=failure_body(
                    step,
                    error_kind="stale_verdict",
                    detail=detail,
                    actions=actions,
                    plan=plan,
                ),
            )
        elif body["verdict"] == "approved":
            transitions.set_candidate_status_tx(core, cand.id, "approved")
            transitions.close_and_next_tx(
                core,
                step.id,
                "succeeded",
                "publish",
                input={
                    "candidate_id": cand.id,
                    "verdict_id": vd,
                    "not_approved": False,
                },
                output_id=out,
            )
        else:
            transitions.set_candidate_status_tx(core, cand.id, "corrections_required")
            # The step keeps its verdict output (return_to_builder_tx closes it).
            transitions.cas_step_tx(
                core, step.id, ("running",), "running", output_id=out
            )
            return_to_builder_tx(
                engine,
                view,
                step,
                packets=review.correction_set(vd, body, prior_set=prior_set),
                source="review",
                source_id=vd,
                outcome="corrections_required",
            )
    await _after(engine, wf.id)
    return []


# --- recovery -----------------------------------------------------------------


def recover(engine: DeliveryEngine) -> None:
    """Daemon start (before the engine kicks workflows): every `running`
    validation was interrupted (no digest; spec §5.5), and an open Core step
    left `running` goes back to `pending`, so `advance` starts a fresh
    attempt (a validation in a fresh check checkout)."""
    core = engine.core
    rows = core.conn.execute(
        "SELECT DISTINCT c.workflow_id FROM validations v JOIN candidates c"
        " ON c.id = v.candidate_id WHERE v.status = 'running'"
    ).fetchall()
    for row in rows:
        ids = validation.mark_interrupted(core, row["workflow_id"])
        if ids:
            log.warning(
                "workflow %s: validation(s) %s interrupted by a restart",
                row["workflow_id"],
                ", ".join(ids),
            )
    for wf in records.workflows_with_status(core, ("active", "waiting_operator")):
        step = records.open_step(core, wf.id)
        if (
            step is not None
            and step.kind in CORE_STEP_KINDS
            and step.state == "running"
        ):
            transitions.cas_step(core, step.id, ("running",), "pending")
    # Pair Task 18: a config error closed while the daemon was down (or a
    # release that did not finish) frees its waiting deliveries now; the
    # engine's own recovery kicks them.
    release_config_waits(engine, kick=False)
    # end Pair Task 18
