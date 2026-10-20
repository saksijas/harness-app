"""Publication (M4 Task 15, spec §8): the publish step pushes the candidate's
recorded SHA with an explicit refspec and creates-or-adopts exactly one pull
request through `gh`, every effect journaled before dispatch and reconciled
before any retry; then the workflow is delivered.

Rules this module keeps:
- Journal first (`transitions.insert_op_tx` / `cas_op_tx`): an op row is
  `pending` with its request before anything happens, and `attempted` in a
  committed transaction immediately before each external call. `attempted`
  (a crash) and `uncertain` (a lost response, any non-zero push, any `gh pr
  create` failure) are reconciled - `git ls-remote`, `gh pr list --head
  --author <login>` - before any retry. Nothing is ever force-pushed and no
  PR is created while one exists for the branch.
- Only SHAs Core recorded travel: the refspec is `<head_sha>:refs/heads/
  <branch>`; nothing re-reads `sb/<task>` after freeze.
- Plan review C1: the target SHA is ls-remote's (`gitops.fetch_target`) and
  the candidate's base must be in it, or nothing is pushed.
- Every remote git call uses `engine.remote_auth()` (Switchboard's own remote
  gitconfig, never the daemon user's); gh uses `engine.github`.
- SQLite stays on the event loop: git and file IO run in threads
  (`body_rows` reads the rows on the loop, `body_git` adds git in a thread).
- Rows that should exist and do not are `InvariantBroken`; `Conflict` is
  only a lost compare-and-set race.
"""

import asyncio
import contextlib
import json
import logging
import os
import re  # M4L Task 6
import stat
from pathlib import Path
from typing import Any

from switchboard.config import RepoConfig
from switchboard.core import persona_store, worktrees
from switchboard.core.github import GitHubError
from switchboard.core.models import (  # M4L Task 6
    GITHUB_ISSUE_LABEL_RE,  # P2b Task 5
    LINEAR_IDENTIFIER_RE,
    Question,
)
from switchboard.core.runs import WorkspaceBusy
from switchboard.core.service import Core, NotFound
from switchboard.core.store import new_id
from switchboard.workflow import (
    body,
    exfil_scan,  # M4S Task 20
    github_pr,
    gitops,
    questions,
    records,
    targets,  # Orchestrator control
    transitions,
)
from switchboard.workflow.engine import LAUNCH_KEYS, InvariantBroken
from switchboard.workflow.records import Candidate, Step, WorkflowView
from switchboard.workflow.transitions import Conflict

log = logging.getLogger(__name__)

PUSH_ATTEMPTS = 3
PR_ATTEMPTS = 3
BACKOFF_CAP_SECONDS = 30
CREATE_TIMEOUT = 60.0  # `gh pr create` (tests shorten it)
HOLDER = "core:publish"
MAX_CONFLICT_PATHS = 20
# Ops that may have reached GitHub (or are reaching it now).
_LIVE_OPS = ("pending", "attempted", "uncertain")


def backoff(n: int) -> int:
    return min(2**n, BACKOFF_CAP_SECONDS)


class _Gone(Exception):
    """The step, workflow or task closed while publication was between
    calls (a close during the backoff): stop without another effect."""


# --- small readers ------------------------------------------------------------


def _candidate(core: Core, view: WorkflowView, step: Step) -> Candidate:
    cid = step.input.get("candidate_id")
    if not isinstance(cid, str):
        raise InvariantBroken(f"publish step {step.id} names no candidate")
    try:
        cand = records.get_candidate(core, cid)
    except NotFound as exc:
        raise InvariantBroken(f"candidate {cid} does not exist") from exc
    if cand.workflow_id != view.workflow.id:
        raise InvariantBroken(f"candidate {cid} is not of workflow {view.workflow.id}")
    return cand


def _question(core: Core, qid: Any) -> Question | None:
    if not isinstance(qid, str):
        return None
    try:
        return questions.get(core, qid)
    except NotFound:
        return None


def _operator_answered(q: Question | None, wf_id: str, action: str) -> bool:
    return (
        q is not None
        and q.workflow_id == wf_id
        and q.status == "answered"
        and q.answered_by != "orchestrator"
        and (q.answer or {}).get("action") == action
    )


def agent_config_allowed(core: Core, wf_id: str, cand: Candidate, qid: Any) -> bool:
    """Plan review I6: `qid` is an agent-config question of this workflow,
    about this candidate, that the operator answered `allow`."""
    q = _question(core, qid)
    if not _operator_answered(q, wf_id, "allow"):
        return False
    assert q is not None
    if q.kind != "approval" or q.body.get("gate") != "agent_config":
        return False
    if q.body.get("candidate_id") == cand.id:
        return True
    if q.step_id is None:
        return False
    try:
        return records.get_step(core, q.step_id).input.get("candidate_id") == cand.id
    except NotFound:
        return False


# M4S Task 20: the pre-PR exfiltration scan (workflow/exfil_scan.py).
EXFIL_ACTIONS = ("allow_publish", "back_to_builder", "cancel")
MAX_EXFIL_SHOWN = 20


def exfil_allowed(core: Core, wf_id: str, cand: Candidate, qid: Any) -> bool:
    """`qid` is this workflow's exfiltration-scan question about exactly this
    candidate (id and head), answered `allow_publish` by the operator (never
    the orchestrator)."""
    q = _question(core, qid)
    if not _operator_answered(q, wf_id, "allow_publish"):
        return False
    assert q is not None
    return (
        q.kind == "failure"
        and q.body.get("error_kind") == "exfil_scan"
        and q.body.get("candidate_id") == cand.id
        and q.body.get("head_sha") == cand.head_sha
    )


def exfil_packet(
    question_id: str,
    findings: list[exfil_scan.Finding],
    *,
    published: bool = False,  # M4S final fix A: the PR text has findings
) -> dict:
    """The packet `back_to_builder` becomes: the redacted finding list."""
    listed = "; ".join(exfil_scan.display(f) for f in findings)
    first = findings[0] if findings else None
    # M4S final fix A
    if published:
        return {
            **exfil_packet(question_id, findings),
            "acceptance_criterion": (
                "the pre-PR scan finds nothing in what the task branch adds to its "
                "base, nor in the pull request's title and body"
            ),
            "required_correction": (
                "remove the flagged content: the pull request is written from the "
                "commit subjects, the plan and the review, so keep credentials, "
                "tokens, environment or process dumps and encoded blobs out of "
                "commit messages and of everything you write; rewrite the commits "
                "that carry it (the branch is not on GitHub yet)"
            ),
        }
    # end M4S final fix A
    return {
        "id": "c1",
        "ref": f"{question_id}/c1",
        "severity": "Critical",
        "file": first.path if first and not first.path.startswith("(") else None,
        "line_start": first.line if first else None,
        "line_end": None,
        "regression_of": None,
        "evidence": f"The pre-PR scan found: {listed}"[:4000],
        "acceptance_criterion": (
            "the pre-PR scan finds nothing in what the task branch adds to its "
            "base, history and commit messages included"
        ),
        "required_correction": (
            "remove the flagged content from the task branch: the branch is not "
            "on GitHub yet, so rewrite the commits that added it (a commit that "
            "only deletes it still pushes it in history); never publish "
            "credentials, environment or process dumps, encoded blobs or new "
            "endpoints the task does not need"
        ),
        "required_tests": [],
        "summary_plain": (
            "The operator sent the change back: the pre-PR scan found a possible "
            "secret or data leak; remove it."
        ),
        "carried": False,
    }


# end M4S Task 20


# M4S final fix A (C1): the PR's title and body are agent text Core
# publishes (plan and verdict summaries, notes, commit subjects, paths,
# unresolved packets): scanned before the push and again right before
# `gh pr create`, findings joining the commit scan's question.
PR_TITLE = "(pull request title)"
PR_BODY = "(pull request body)"


def pr_texts(title: str, body_text: str) -> list[tuple[str, str]]:
    return [(PR_TITLE, title), (PR_BODY, body_text)]


def pr_text_findings(title: str, body_text: str) -> exfil_scan.ScanResult:
    """The gate the publish step runs over the rendered title and body (the
    Rule-of-Two probe checks this very function: security/published.py)."""
    return exfil_scan.scan_published(pr_texts(title, body_text))


def published_text_allowed(
    core: Core, wf_id: str, cand: Candidate, qid: Any, digest: str
) -> bool:
    """`qid` is this candidate's scan question, answered `allow_publish` by
    the operator, and it was asked about exactly this title and body."""
    if not exfil_allowed(core, wf_id, cand, qid):
        return False
    q = _question(core, qid)
    return q is not None and q.body.get("published_sha256") == digest


def _pr_text(repo: RepoConfig, rows: dict) -> tuple[str, str]:
    """The title and body `gh pr create` would get (blocking: git)."""
    title = body.title(rows["task_title"], linear_keys=rows["linear_keys"])
    return title, body.render(body_git(repo, rows))


# end M4S final fix A


def _config_paths(step: Step, cand: Candidate) -> list[str]:
    named = step.input.get("agent_config_paths") or []
    paths = list(cand.agent_config_paths)
    paths += [p for p in named if isinstance(p, str) and p not in paths]
    return paths


def _succeeded_pr(core: Core, wf_id: str, cand: Candidate) -> dict | None:
    for op in records.ops_of(core, wf_id):
        if (
            op.kind == "pr"
            and op.state == "succeeded"
            and op.receipt
            and op.receipt.get("head_sha") == cand.head_sha
        ):
            return op.receipt
    return None


def foreign_or_ours(core: Core, wf: records.Workflow, remote: str) -> str:
    """Why the remote branch at `remote` refuses our push (spec §8.3, R16)."""
    for op in records.ops_of(core, wf.id):
        ours = op.kind == "push" and op.state == "succeeded" and op.receipt
        if ours and (op.receipt or {}).get("sha") == remote:
            seq = records.get_candidate(core, op.candidate_id).seq
            return (
                f"the remote branch holds {remote[:12]}, which Switchboard pushed "
                f"for candidate c{seq}; the new candidate does not descend from "
                "it and Switchboard never force-pushes"
            )
    # P2 Task 6: a fix delivery continues a PR's branch; a head it did not
    # push means someone pushed to the PR while the fix was building.
    if wf.branch != f"sb/{wf.task_id}":
        return (
            f"someone pushed to the PR branch {wf.branch} while the fix was "
            f"building: it is at {remote[:12]}, which Switchboard did not push; "
            "nothing was force-pushed"
        )
    # end P2 Task 6
    return (
        f"the remote branch {wf.branch} is at {remote[:12]}, which Switchboard did "
        "not push; nothing was force-pushed"
    )


# --- preconditions (spec §8.2) -------------------------------------------------


def _other_ops(core: Core, wf_id: str, cand: Candidate) -> list[str]:
    """Another candidate's publication may not be in flight or finished.

    Deviation from the letter of spec §8.2 ("no other candidate has a
    publication op"), recorded in the Task 15 report: a rebuild after a
    partial push (§8.5, R16) publishes a new candidate on top of an earlier
    candidate's succeeded push, so a superseded candidate's settled push op
    is allowed; an op in flight (`attempted`), any op of a candidate that is
    not superseded, and a PR already opened for another head are refused."""
    problems = []
    for op in records.ops_of(core, wf_id):
        if op.candidate_id == cand.id:
            continue
        other = records.get_candidate(core, op.candidate_id)
        if op.state == "attempted":
            problems.append(
                f"a {op.kind} of candidate c{other.seq} is in flight ({op.id})"
            )
        elif other.status != "superseded":
            problems.append(
                f"candidate c{other.seq} ({other.status}) has a publication "
                f"operation ({op.id})"
            )
        elif (
            op.kind == "pr"
            and op.state == "succeeded"
            and (op.receipt or {}).get("head_sha") != cand.head_sha
        ):
            problems.append(
                f"a pull request was already opened for candidate c{other.seq} "
                f"({(op.receipt or {}).get('url')})"
            )
    return problems


def _approved_problems(core: Core, step: Step, cand: Candidate) -> list[str]:
    problems = []
    if cand.status != "approved":
        problems.append(f"candidate c{cand.seq} is {cand.status}, not approved")
    verdict = records.accepted_verdict(core, cand.id)
    validation = records.latest_validation(core, cand.id)
    if verdict is None:
        problems.append(f"candidate c{cand.seq} has no accepted verdict")
    else:
        named = step.input.get("verdict_id")
        if named is not None and named != verdict.id:
            problems.append(
                f"the publish step names verdict {named}, but the accepted verdict "
                f"is {verdict.id}"
            )
        if verdict.verdict != "approved":
            problems.append(f"the accepted verdict is {verdict.verdict}")
        if verdict.reviewed_sha != cand.head_sha:
            problems.append(
                f"the verdict's reviewed_sha {verdict.reviewed_sha[:12]} is not the "
                f"candidate's head {cand.head_sha[:12]}"
            )
        if verdict.base_sha != cand.base_sha:
            problems.append(
                f"the verdict's base_sha {verdict.base_sha[:12]} is not the "
                f"candidate's base {cand.base_sha[:12]}"
            )
    if validation is None:
        problems.append(f"candidate c{cand.seq} has no validation")
        return problems
    if validation.status != "passed":
        problems.append(f"the latest validation is {validation.status}, not passed")
    if verdict is not None and verdict.evidence_digest != validation.evidence_digest:
        problems.append(
            f"the verdict's evidence_digest {verdict.evidence_digest} is not the "
            f"latest validation's {validation.evidence_digest}"
        )
    for r in records.receipts_of(core, validation.id):
        if r.required and (r.exit_code != 0 or r.timed_out):
            why = "timed out" if r.timed_out else f"exit {r.exit_code}"
            problems.append(f"the required check {r.name} did not pass ({why})")
    return problems


def preconditions(core: Core, view: WorkflowView, step: Step) -> list[str]:
    """Spec §8.2: what stops this publish step before anything is pushed
    (empty: none). The not-approved variant (D12) checks the cap question's
    `publish_draft` answer instead of a verdict and a validation."""
    wf = view.workflow
    cand = _candidate(core, view, step)
    problems = []
    if wf.status != "active":
        problems.append(f"the workflow is {wf.status}, not active")
    latest = records.latest_candidate(core, wf.id)
    if latest is None or latest.id != cand.id:
        newest = f"c{latest.seq}" if latest is not None else "none"
        problems.append(
            f"candidate c{cand.seq} is not the latest candidate (latest: {newest})"
        )
    if cand.status in ("superseded", "published"):
        problems.append(f"candidate c{cand.seq} is {cand.status}")
    problems += _other_ops(core, wf.id, cand)
    if step.input.get("not_approved"):
        qid = step.input.get("cap_question")
        if not _operator_answered(_question(core, qid), wf.id, "publish_draft"):
            problems.append(
                f"the cap question {qid} of this delivery was not answered "
                "publish_draft by the operator"
            )
    else:
        problems += _approved_problems(core, step, cand)
    return problems


# --- the PR body ---------------------------------------------------------------


def _persona_name(core: Core, verdict: records.Verdict) -> str | None:
    if verdict.run_id is not None:
        with contextlib.suppress(NotFound, ValueError, TypeError):
            run = core.get_run(verdict.run_id)
            snap = json.loads(run.persona_json) if run.persona_json else {}
            if isinstance(snap, dict) and isinstance(snap.get("name"), str):
                return snap["name"]
    if verdict.persona_id is not None:
        with contextlib.suppress(NotFound, KeyError):
            return persona_store.get_persona(core, verdict.persona_id).name
    return None


def _packet(raw: Any) -> body.OpenPacket | None:
    if not isinstance(raw, dict):
        return None

    def num(key: str) -> int | None:
        v = raw.get(key)
        return v if isinstance(v, int) and not isinstance(v, bool) else None

    return body.OpenPacket(
        severity=str(raw.get("severity") or "Important"),
        file=raw.get("file") if isinstance(raw.get("file"), str) else None,
        line_start=num("line_start"),
        line_end=num("line_end"),
        summary_plain=str(raw.get("summary_plain") or ""),
    )


# M4L Task 6: the PR body's identity line for a Linear delivery,
# `linear ENG-1 (https://linear.app/<workspace>/issue/ENG-1)`. The URL is
# rebuilt from its workspace and identifier only: Linear's URL ends with a
# slug of the issue title, which could carry a closing magic word ("fixes
# ENG-2"). A URL that is not linear.app's, or names another issue, is left
# out; no `linear_issues` row leaves just the identifier.
_LINEAR_URL = re.compile(
    r"^https://linear\.app/([A-Za-z0-9-]{1,64})/issue/"
    r"([A-Za-z][A-Za-z0-9]{0,9}-[0-9]{1,9})(?:/[^\s]*)?$"
)


def linear_identity(core: Core, task: Any) -> str:
    ident = task.linear_id or ""
    if not LINEAR_IDENTIFIER_RE.fullmatch(ident):
        return "linear"
    row = core.conn.execute(
        "SELECT url FROM linear_issues WHERE task_id = ?", (task.id,)
    ).fetchone()
    m = _LINEAR_URL.fullmatch(str(row["url"])) if row else None
    if m is None or m.group(2).upper() != ident.upper():
        return f"linear {ident}"
    return f"linear {ident} (https://linear.app/{m.group(1)}/issue/{ident})"


# end M4L Task 6


def body_rows(
    core: Core,
    view: WorkflowView,
    step: Step,
    cand: Candidate,
    *,
    team_keys: tuple[str, ...] = (),
    close_via_pr: bool = True,  # P2b Task 5
) -> dict:
    """Every SQLite read the PR body needs (on the event loop). `team_keys`:
    every repo's configured `linear_team` (M4L final fixes (7, 12): a Linear
    delivery's body breaks references to those teams' issues)."""
    wf, task = view.workflow, view.task
    plan = None
    if wf.approved_plan_id:
        with contextlib.suppress(NotFound):
            plan = records.get_output(core, wf.approved_plan_id)
    validation = records.latest_validation(core, cand.id)
    receipts = records.receipts_of(core, validation.id) if validation else []
    checks = [
        body.Check(
            name=r.name,
            argv=list(r.argv),
            status=r.status,
            required=r.required,
            duration_ms=r.duration_ms,
            exit_code=r.exit_code,
            timed_out=r.timed_out,
        )
        for r in receipts
    ]
    verdict = records.accepted_verdict(core, cand.id)
    every = records.verdicts_of(core, cand.id)
    last = verdict or (every[-1] if every else None)
    rounds = sum(
        1
        for c in records.candidates_of(core, wf.id)
        for v in records.verdicts_of(core, c.id)
        if v.status == "accepted"
    )
    source = records.task_source(core, task.id)
    identity = {
        "task": task.id,
        "workflow": wf.id,
        "candidate": f"{cand.id} (c{cand.seq})",
    }
    if last is not None:
        identity["verdict"] = last.id
    if plan is not None:
        identity["plan"] = f"{plan.id} (sha256 {plan.sha256[:16]})"
    identity["brief source"] = source.source if source else "none"
    # M4L Task 6: a Linear delivery names its issue (spec §6.4, U19).
    linear_keys: tuple[str, ...] = ()
    if source is not None and source.source == "linear":
        identity["brief source"] = linear_identity(core, task)
        own = (task.linear_id or "").split("-")[0]
        linear_keys = tuple(sorted({*team_keys, own} - {""}))
    # end M4L Task 6
    # P2b Task 5: a GitHub-issue delivery names its issue and closes it only
    # when approved and `close_via_pr` is on; otherwise it just refers to it.
    closes = None
    if source is not None and source.source == "github_issue":
        label = task.github_issue or ""
        if GITHUB_ISSUE_LABEL_RE.fullmatch(label):
            identity["brief source"] = f"github_issue {label}"
            approved = not step.input.get("not_approved")
            closes = (
                "Closes" if approved and close_via_pr else "Refs",
                int(label.rsplit("#", 1)[1]),
            )
    # end P2b Task 5
    not_approved = None
    if step.input.get("not_approved"):
        allowed = agent_config_allowed(
            core, wf.id, cand, step.input.get("agent_config_allowed_by")
        )
        unresolved = step.input.get("unresolved") or []
        not_approved = body.NotApproved(
            cycles=wf.cycles_used,
            review_round=rounds or None,
            reviewed_sha=last.reviewed_sha if last else None,
            packets=[p for p in map(_packet, unresolved) if p is not None],
            failed_checks=[
                r.name
                for r in receipts
                if r.required and (r.exit_code != 0 or r.timed_out)
            ],
            agent_config_paths=_config_paths(step, cand) if allowed else [],
            # M4 final product: the unresolved items' source names the
            # body's heading (a cap raised before this was recorded: review).
            source=str(step.input.get("unresolved_source") or "review"),
            # end M4 final product
            # M4R Task 12: the budget cap whose question published it.
            budget_cap=(
                str(step.input["budget_cap"])
                if step.input.get("budget_cap") in body.BUDGET_CAP_WORDS
                else None
            ),
            # end M4R Task 12
        )
    plan_summary = None
    if plan is not None and isinstance(plan.body, dict):
        summary = plan.body.get("summary_plain")
        plan_summary = summary if isinstance(summary, str) else None
    return {
        "task_title": task.title,
        "plan_summary": plan_summary,
        "base_sha": cand.base_sha,
        "head_sha": cand.head_sha,
        "files": [
            (str(c.get("path", "")), c.get("added"), c.get("deleted"))
            for c in cand.changed
            if isinstance(c, dict)
        ],
        "files_total": cand.files_changed,
        "insertions": cand.insertions or 0,
        "deletions": cand.deletions or 0,
        "checks": checks,
        "evidence_digest": validation.evidence_digest if validation else None,
        "reviewer": _persona_name(core, verdict) if verdict else None,
        "reviewer_runtime": verdict.runtime if verdict else None,
        "review_rounds": rounds,
        "cycles": wf.cycles_used,
        "verdict_summary": verdict.summary_plain if verdict else None,
        "notes": [
            str(n.get("text"))
            for n in (verdict.notes if verdict else [])
            if isinstance(n, dict) and n.get("text")
        ],
        "identity": identity,
        "not_approved": not_approved,
        "linear_keys": linear_keys,
        "closes": closes,  # P2b Task 5
    }


def body_git(repo: RepoConfig, rows: dict) -> body.BodyInputs:
    """`rows` plus the commit subjects (blocking git: call in a thread). A
    git failure leaves the subjects out; it never fails publication."""
    try:
        subjects = gitops.commit_subjects(repo, rows["base_sha"], rows["head_sha"])
    except (worktrees.WorktreeError, ValueError):
        log.warning("commit subjects unavailable for %s", rows["head_sha"][:12])
        subjects = []
    return body.BodyInputs(commit_subjects=subjects, **rows)


def body_path(state_dir: Path, op_id: str) -> Path:
    """`<state dir>/publication/<op id>.md`: a daemon-owned 0700 directory
    (a symlink there is refused). Blocking."""
    folder = state_dir / "publication"
    state_dir.mkdir(parents=True, exist_ok=True)
    with contextlib.suppress(FileExistsError):
        os.mkdir(folder, 0o700)
    st = os.lstat(folder)
    if not stat.S_ISDIR(st.st_mode):
        raise OSError(f"{folder} is not a directory")
    os.chmod(folder, 0o700)
    return folder / f"{op_id}.md"


def _write_body(path: Path, text: str) -> None:
    """Write (or rewrite) the body file without following a symlink."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(text)


def _make_body(state_dir: Path, op_id: str, repo: RepoConfig, rows: dict) -> Path:
    path = body_path(state_dir, op_id)
    _write_body(path, body.render(body_git(repo, rows)))
    return path


def _is_local_commit(repo: RepoConfig, sha: str) -> bool:
    code, _, _ = gitops._git_raw(repo, ["cat-file", "-e", f"{sha}^{{commit}}"])
    return code == 0


def _descends(repo: RepoConfig, remote: str, head: str) -> bool:
    """`remote` is an ancestor of `head` (a commit we do not have is not)."""
    return _is_local_commit(repo, remote) and gitops.is_ancestor(repo, remote, head)


# --- the step --------------------------------------------------------------------


class PublishStep:
    """The `publish` Core step (resolved through `engine.STEP_RUNNERS`)."""

    sleep = staticmethod(asyncio.sleep)

    def __init__(self, engine: Any) -> None:
        self.e = engine

    async def run(self, view: WorkflowView, step: Step) -> None:
        e, core, wf = self.e, self.e.core, view.workflow
        # M4b Task 2: only a delivery publishes (M4b spec §9); before any
        # claim, op row or gh call.
        if wf.kind != "deliver":
            await e.fail_step(
                view,
                step,
                error_kind="internal",
                detail=f"a {wf.kind} workflow never publishes",
                actions=["cancel"],
            )
            return
        # end M4b Task 2
        if not core.claim_workspace(view.task.id, holder=HOLDER):
            held = core.held_reservation(view.task.id)
            e._busy_wait(
                wf.id, WorkspaceBusy(view.task.id, held.run_id if held else None)
            )
            return
        try:
            with worktrees.guard_scope():  # M4S final fix D: `_publish` holds
                receipt = await self._publish(view, step)
        except _Gone:
            log.info("publication of %s stopped: the delivery closed", wf.id)
            return
        # M4S final fix D (review Important 7): the laptop .git/config guard
        # refused before, or right before one of, the step's git calls.
        except worktrees.GitConfigRefused as exc:
            await e.fail_step(
                view,
                step,
                error_kind="publish_preconditions",
                detail=f"publication stopped before its next git call: {exc}"[:1000],
                actions=["retry_step", "manual", "cancel"],
            )
            return
        # end M4S final fix D
        finally:
            core.release_workspace(view.task.id, run_id=None, reason="publication done")
        if receipt is None:
            return
        cand = _candidate(core, view, step)
        draft = " (draft, not approved)" if receipt.get("not_approved") else ""
        # M4 final product: an approved PR opened as a draft says so too.
        if not draft and receipt.get("draft") is True:
            draft = " (draft)"
        # end M4 final product
        # M4L final fixes (22): a Linear delivery's notice names its issue.
        ident = view.task.linear_id
        issue = f" for {ident}" if ident else ""
        # P1 Task 10
        # The report only decorates the notice: a failure here must never
        # fail a delivery whose PR already exists.
        try:
            from switchboard.report.model import build_task_report
            from switchboard.report.render import pr_summary

            report = build_task_report(core, view.task.id)
            title, summary = report.title, pr_summary(report)
        except Exception:
            log.exception("work report for the PR notice failed; plain notice")
            from switchboard.core.models import agent_title
            from switchboard.steps import clean

            title, summary = clean(agent_title(view.task)), ""
        # end P1 Task 10
        with core.tx():  # plan review I10: the notice row is part of delivering
            notice_id = transitions.deliver_tx(
                core,
                wf.id,
                candidate_id=cand.id,
                step_id=step.id,
                receipt=receipt,
                notice_channel="telegram" if e.notify_operator is not None else None,
                # P1 Task 10: the agent title (never the raw task title)
                # and a one-line summary of what shipped.
                notice=f"PR opened{issue}{draft}: {title[:120]}."
                f"{' ' + summary if summary else ''} {receipt['url']}",
                # end P1 Task 10
            )
        # M4R Task 11: the `delivered` event hooks, at the transition only
        # (recover's finish_delivered never fires them again).
        e.hooks.fire_event("delivered", view.task, workflow_id=wf.id, step=step)
        # end M4R Task 11
        # Close, post the recorded notice, run on_delivered: the helper the
        # engine's recover() also uses for a delivered workflow left open.
        await e.finish_delivered(wf.id, notice_id=notice_id)

    async def _publish(self, view: WorkflowView, step: Step) -> dict | None:
        e, core, wf = self.e, self.e.core, view.workflow
        # M4 Wave 3 review A (M7): a step that is no longer pending/running
        # (superseded, closed) is not ours to publish.
        if not transitions.cas_step(core, step.id, ("pending", "running"), "running"):
            raise _Gone(step.id)
        cand = _candidate(core, view, step)
        # A crash after the PR receipt and before deliver_tx: deliver now.
        if (done := _succeeded_pr(core, wf.id, cand)) is not None:
            return done
        if problems := preconditions(core, view, step):
            await e.fail_step(
                view,
                step,
                error_kind="publish_preconditions",
                detail="; ".join(problems),
                actions=["manual", "cancel"],
            )
            return None
        if self._needs_agent_config_allow(view, step, cand):  # plan review I6
            await self._ask_agent_config_allow(view, step, cand)
            return None
        repo = e.config.repo(view.task.repo)
        # M4S final fix D (review Important 7): the publish step's git (the
        # fetch, merge-tree, the scan, the push) reads .git/config: the
        # laptop guard first, then re-checked right before each call
        # (worktrees.hold, scoped by `run`). GitConfigRefused fails the step
        # with the trust fix (`run`).
        worktrees.hold(repo, await worktrees.guard_git_config(core, repo, e.config))
        # end M4S final fix D
        auth = await e.remote_auth()
        # Plan review C1: always fetch (the target SHA is ls-remote's) and
        # require the candidate's base in the fresh target; a rewritten
        # target branch stops here, before anything is pushed.
        fetched = await asyncio.to_thread(
            gitops.fetch_target, auth, repo, wf.repo_slug, wf.base_ref
        )
        if not await asyncio.to_thread(
            _descends, repo, cand.base_sha, fetched.target_sha
        ):
            await e.fail_step(
                view,
                step,
                error_kind="publish_preconditions",
                detail=(
                    f"the candidate's base {cand.base_sha[:12]} is not in "
                    f"origin/{wf.base_ref} at {fetched.target_sha[:12]} (the "
                    "target branch was rewritten?); nothing was pushed"
                ),
                actions=["manual", "cancel"],
            )
            return None
        if (
            not step.input.get("allow_conflicts")
            and fetched.target_sha != cand.target_sha
        ):
            paths = await asyncio.to_thread(
                gitops.conflicts, repo, fetched.target_sha, cand.head_sha
            )
            if paths:
                await self._base_moved(view, step, cand, fetched, paths)
                return None
        # M4S Task 20: the pre-PR exfiltration scan, before anything is
        # pushed (also for a draft, a retry and a Linear delivery), unless
        # the operator allowed this very candidate after its findings.
        scan = exfil_scan.ScanResult()  # M4S final fix A: asked together below
        if not exfil_allowed(core, wf.id, cand, step.input.get("exfil_allowed_by")):
            scan = await asyncio.to_thread(
                exfil_scan.scan_candidate,
                repo,
                cand.base_sha,
                cand.head_sha,
                target=fetched.target_sha,
            )
        # end M4S Task 20
        # M4S final fix A: and the title and body the PR will get, before
        # anything is pushed (scanned again right before `gh pr create`).
        keys = tuple(r.linear_team for r in e.config.repos if r.linear_team)
        rows = body_rows(
            core,
            view,
            step,
            cand,
            team_keys=keys,
            close_via_pr=e.config.settings.github_issues.close_via_pr,  # P2b
        )  # on the loop
        title, text = await asyncio.to_thread(_pr_text, repo, rows)
        published, digest = await self._scan_pr_text(view, step, cand, title, text)
        if scan.findings or published.findings:
            await self._ask_exfil(
                view, step, cand, scan, published=published, digest=digest
            )
            return None
        # end M4S final fix A
        # M4R Task 11: the repo's before_publish hooks on the candidate's
        # check checkout, under this step's claim, before any push op is
        # journaled (spec §9.2): a fatal failure fails the step, nothing
        # pushed.
        if not await e.hooks.before_publish(view, step, cand):
            return None
        # end M4R Task 11
        if not await self._push(view, step, cand, repo):
            return None
        return await self._pr(view, step, cand, repo)

    # --- guards -------------------------------------------------------------

    def _check_open(self, view: WorkflowView, step: Step) -> None:
        """Before every external call: the step is still ours to run."""
        core = self.e.core
        if (
            records.get_step(core, step.id).state != "running"
            or records.get_workflow(core, view.workflow.id).status != "active"
            or core.get_task(view.task.id).status in ("done", "cancelled")
        ):
            raise _Gone(step.id)

    def _finish(
        self,
        op_id: str,
        state: str,
        receipt: dict | None = None,
        *,
        error: str | None = None,
    ) -> None:
        core = self.e.core
        with core.tx():
            if not transitions.cas_op_tx(
                core, op_id, _LIVE_OPS, state, receipt=receipt, error=error
            ):
                raise Conflict(f"publication op {op_id} is no longer open")

    def _attempt(self, op_id: str) -> None:
        core = self.e.core
        with core.tx():
            if not transitions.cas_op_tx(
                core, op_id, _LIVE_OPS, "attempted", attempt=True
            ):
                raise Conflict(f"publication op {op_id} is no longer open")

    # --- agent configuration in a not-approved draft (plan review I6) ---------

    def _needs_agent_config_allow(
        self, view: WorkflowView, step: Step, cand: Candidate
    ) -> bool:
        if not step.input.get("not_approved") or not _config_paths(step, cand):
            return False
        return not agent_config_allowed(
            self.e.core,
            view.workflow.id,
            cand,
            step.input.get("agent_config_allowed_by"),
        )

    async def _ask_agent_config_allow(
        self, view: WorkflowView, step: Step, cand: Candidate
    ) -> None:
        """The agent-config question, in one transaction with the step's
        close. Deviation (reported): the step closes `superseded`, not
        `succeeded` - a succeeded publish step with no open step reads as
        "delivered" to `decide`, and nothing was published."""
        e, core, wf = self.e, self.e.core, view.workflow
        paths = _config_paths(step, cand)
        qid = new_id("q")
        keep = {k: v for k, v in step.input.items() if k not in LAUNCH_KEYS}
        q_body = {
            "gate": "agent_config",
            "context": "publish_draft",
            "candidate_id": cand.id,
            "paths": paths,
            # M4S Task 1: the gate covers CI and automation config too.
            "detail": (
                "This draft PR would publish changes to agent or CI configuration: "
                f"{', '.join(paths)}. Allow?"
            ),
            # end M4S Task 1
            # M4S final fix E: the kinds of configuration (the effect lines
            # channels/render prints); a symlink by its target. Never raises.
            "config_kinds": await gitops.gate_kinds_for(
                e.config, view.task.repo, cand.base_sha, cand.head_sha, paths
            ),
            # end M4S final fix E
            "actions": ["allow", "manual", "cancel"],
            "plan": {
                "allow": {
                    "next": "publish",
                    "purpose": "retry",
                    "input": {**keep, "agent_config_allowed_by": qid},
                }
            },
        }
        with core.tx():
            if not transitions.cas_step_tx(
                core,
                step.id,
                records.OPEN_STATES,
                "superseded",
                # M4S Task 18: the gate covers CI config too (spec §2).
                error="waiting for the operator to allow agent or CI configuration",
                # end M4S Task 18
            ):
                raise Conflict(f"step {step.id} is not open")
            questions.raise_tx(
                core,
                wf_id=wf.id,
                step_id=step.id,
                kind="approval",
                body=q_body,
                question_id=qid,
            )
        await e.notify_workflow_question(wf.id)

    # M4S Task 20: the exfiltration scan's question --------------------------

    # M4S final fix A
    async def _scan_pr_text(
        self, view: WorkflowView, step: Step, cand: Candidate, title: str, text: str
    ) -> tuple[exfil_scan.ScanResult, str]:
        """The PR text's findings (none when the operator allowed exactly
        this text for this candidate) and its digest."""
        texts = pr_texts(title, text)
        digest = exfil_scan.published_sha256(texts)
        qid = step.input.get("exfil_allowed_by")
        if published_text_allowed(self.e.core, view.workflow.id, cand, qid, digest):
            return exfil_scan.ScanResult(), digest
        return await asyncio.to_thread(pr_text_findings, title, text), digest

    # end M4S final fix A

    async def _ask_exfil(
        self,
        view: WorkflowView,
        step: Step,
        cand: Candidate,
        scan: exfil_scan.ScanResult,
        *,
        # M4S final fix A: the PR title and body's findings, their digest
        # (what an Allow is bound to), and whether the branch was pushed.
        published: exfil_scan.ScanResult | None = None,
        digest: str | None = None,
        pushed: bool = False,
    ) -> None:
        """The step fails with the scan's question (Allow publish / Back to
        the builder / Cancel), in one transaction; findings are redacted
        labels and places, never the matched text."""
        e, core, wf = self.e, self.e.core, view.workflow
        qid = new_id("q")
        # M4S final fix A
        in_text = published.findings if published is not None else []
        everything = [*scan.findings, *in_text]
        shown = everything[:MAX_EXFIL_SHOWN]
        n = len(everything)
        places = len({f.path for f in everything})
        where = "the diff"
        if in_text:
            where = "the diff and " if scan.findings else ""
            where += "the pull request text"
        done = (
            "the branch was pushed; no pull request was opened"
            if pushed
            else "nothing was pushed"
        )
        detail = (
            f"Possible secret or data leak in {where} of candidate c{cand.seq} "
            f"({cand.head_sha[:12]}): {n} finding{'' if n == 1 else 's'} in "
            f"{places} place{'' if places == 1 else 's'}; {done}. "
            "Allow publish only if every finding is expected."
        )
        truncated = scan.truncated or bool(published and published.truncated)
        # end M4S final fix A
        keep = {k: v for k, v in step.input.items() if k not in LAUNCH_KEYS}
        body = {
            "error_kind": "exfil_scan",
            "detail": detail,
            "candidate_id": cand.id,
            "head_sha": cand.head_sha,
            "findings": [f.as_dict() for f in shown],
            "findings_total": n,
            "truncated": truncated or n > len(shown),
            # Shown as a list by Telegram and the dashboard.
            "packets": [
                {
                    "summary_plain": f.detail,
                    "file": f.path,
                    "line_start": f.line,
                    "severity": "Critical",
                }
                for f in shown
            ],
            "actions": list(EXFIL_ACTIONS),
            "plan": {
                "allow_publish": {
                    "next": "publish",
                    "purpose": "retry",
                    "input": {**keep, "exfil_allowed_by": qid},
                },
                "back_to_builder": {
                    "return_to_builder": {
                        "source": "exfil_scan",
                        "source_id": qid,
                        "outcome": "exfil_scan_back",
                        "packets": [exfil_packet(qid, shown, published=bool(in_text))],
                    }
                },
            },
        }
        # M4S final fix A: an Allow covers exactly the PR text it was asked about.
        extra: dict[str, Any] = {}
        if in_text:
            body["published_sha256"] = digest
            extra = {"published_findings": len(in_text)}
        # end M4S final fix A
        with core.tx():
            if not transitions.cas_step_tx(
                core, step.id, records.OPEN_STATES, "failed", error=detail
            ):
                raise Conflict(f"step {step.id} is not open")
            core._event(
                "workflow",
                wf.id,
                "workflow.exfil_scan",
                candidate_id=cand.id,
                findings=n,
                kinds=sorted({f.kind for f in everything}),  # M4S final fix A
                **extra,  # M4S final fix A
            )
            questions.raise_tx(
                core,
                wf_id=wf.id,
                step_id=step.id,
                kind="failure",
                body=body,
                question_id=qid,
            )
        await e.notify_workflow_question(wf.id)

    # end M4S Task 20

    # --- base moved (spec §8.5) ------------------------------------------------

    async def _base_moved(
        self,
        view: WorkflowView,
        step: Step,
        cand: Candidate,
        fetched: gitops.Fetched,
        paths: list[str],
    ) -> None:
        e, core, wf = self.e, self.e.core, view.workflow
        repo = e.config.repo(view.task.repo)
        auth = await e.remote_auth()
        remote = await asyncio.to_thread(
            gitops.ls_remote, auth, repo, wf.repo_slug, wf.branch
        )
        ours = [
            str(op.receipt.get("sha"))
            for op in records.ops_of(core, wf.id)
            if op.kind == "push" and op.state == "succeeded" and op.receipt
        ]
        # The branch is on GitHub already (ours or not): merge, never rebase.
        pushed_sha = remote or (ours[-1] if ours else None)
        target = fetched.target_sha
        if pushed_sha is not None:
            reason = (
                f"merge origin/{wf.base_ref} at {target[:12]} into {wf.branch}; do "
                f"not rebase or rewrite: {pushed_sha[:12]} is already on GitHub and "
                "Switchboard never force-pushes"
            )
        else:
            reason = f"rebase onto origin/{wf.base_ref} at {target[:12]}"
        keep = {k: v for k, v in step.input.items() if k not in LAUNCH_KEYS}
        plan: dict[str, dict] = {
            "publish_anyway": {
                "next": "publish",
                "purpose": "retry",
                "input": {**keep, "allow_conflicts": True},
            }
        }
        actions = ["publish_anyway", "manual", "cancel"]
        if wf.rebuilds_used < e.config.settings.delivery.rebuild_cap:
            actions.insert(0, "rebuild")
            plan["rebuild"] = {
                "next": "build",
                "purpose": "rebuild",
                "rebuild": True,
                "input": {
                    "fixup": {
                        "kind": "conflicts",
                        "reason": reason,
                        "paths": paths,
                        "target_ref": fetched.target_ref,
                        "target_sha": target,
                        "pushed": pushed_sha is not None,
                    }
                },
            }
        shown = ", ".join(paths[:MAX_CONFLICT_PATHS])
        if len(paths) > MAX_CONFLICT_PATHS:
            shown += f" and {len(paths) - MAX_CONFLICT_PATHS} more"
        await e.fail_step(
            view,
            step,
            error_kind="base_moved",
            detail=(
                f"origin/{wf.base_ref} moved to {target[:12]} and conflicts with "
                f"candidate c{cand.seq} ({cand.head_sha[:12]}) in: {shown}"
            ),
            actions=actions,
            plan=plan,
        )

    # --- the push -------------------------------------------------------------

    async def _push(
        self, view: WorkflowView, step: Step, cand: Candidate, repo: RepoConfig
    ) -> bool:
        e, core, wf = self.e, self.e.core, view.workflow
        auth = await e.remote_auth()
        key = f"push:{wf.repo_slug}:{wf.branch}:{cand.head_sha}"
        with core.tx():
            op_id = transitions.insert_op_tx(
                core,
                wf_id=wf.id,
                candidate_id=cand.id,
                kind="push",
                op_key=key,
                request={
                    "url": gitops.remote_url(wf.repo_slug),
                    "refspec": f"{cand.head_sha}:refs/heads/{wf.branch}",
                },
            )
        for n in range(PUSH_ATTEMPTS + 1):
            op = records.get_op(core, op_id)
            if op.state == "succeeded":
                return True
            if op.state == "failed":
                await e.fail_step(
                    view,
                    step,
                    error_kind="push_refused",
                    detail=op.error or "the push was refused",
                    actions=["manual", "cancel"],
                )
                return False
            self._check_open(view, step)
            if op.state in ("attempted", "uncertain"):  # reconcile, never blind
                remote = await asyncio.to_thread(
                    gitops.ls_remote, auth, repo, wf.repo_slug, wf.branch
                )
                if remote == cand.head_sha:
                    self._finish(
                        op_id,
                        "succeeded",
                        {
                            "kind": "push",
                            "sha": remote,
                            "branch": wf.branch,
                            "adopted": True,
                            "at": core.now(),
                        },
                    )
                    return True  # also on the last pass: never a push_failed
                if remote is not None and not await asyncio.to_thread(
                    _descends, repo, remote, cand.head_sha
                ):
                    why = foreign_or_ours(core, wf, remote)
                    self._finish(op_id, "failed", error=why)
                    await e.fail_step(
                        view,
                        step,
                        error_kind="push_refused",
                        detail=why,
                        actions=["manual", "cancel"],
                    )
                    return False
                # absent, or an ancestor of ours: a (fast-forward) push again
            if n == PUSH_ATTEMPTS:
                break
            # M4 Wave 3 review A (M2): a close may have landed during the
            # reconciliation above; check right before the effect.
            self._check_open(view, step)
            self._attempt(op_id)
            pushed = await asyncio.to_thread(
                gitops.push_sha, auth, repo, wf.repo_slug, cand.head_sha, wf.branch
            )
            if pushed.ok:
                self._finish(
                    op_id,
                    "succeeded",
                    {
                        "kind": "push",
                        "sha": cand.head_sha,
                        "branch": wf.branch,
                        "adopted": False,
                        "at": core.now(),
                    },
                )
            else:  # plan review I9: any non-zero push is uncertain; the next
                # pass reconciles with ls-remote (adopt, fast-forward, refuse)
                self._finish(op_id, "uncertain", error=pushed.detail[:500])
                await self.sleep(backoff(n))
        await e.fail_step(
            view,
            step,
            error_kind="push_failed",
            detail=f"the push did not succeed after {PUSH_ATTEMPTS} attempts",
            actions=["retry_step", "manual", "cancel"],
        )
        return False

    # --- the pull request -------------------------------------------------------

    async def _pr(
        self, view: WorkflowView, step: Step, cand: Candidate, repo: RepoConfig
    ) -> dict | None:
        e, core, wf = self.e, self.e.core, view.workflow
        not_approved = bool(step.input.get("not_approved"))
        draft = not_approved or repo.publish.draft
        try:
            login = await github_pr.gh_login(e.github, runner=e.gh_runner)
        except GitHubError as exc:
            await e.fail_step(
                view,
                step,
                error_kind="pr_failed",
                detail=f"could not read Switchboard's GitHub login: {exc}",
                actions=["retry_step", "manual", "cancel"],
            )
            return None
        key = f"pr:{wf.repo_slug}:{wf.branch}:{wf.base_ref}"
        # P2 Task 6: a fix delivery continues another delivery's branch, whose
        # PR op already holds this key (and the old head's receipt): its own
        # op is keyed by its workflow too, and adopts the open PR.
        if wf.branch != f"sb/{view.task.id}":
            key += f":{wf.id}"
        # end P2 Task 6
        with core.tx():
            op_id = transitions.insert_op_tx(
                core,
                wf_id=wf.id,
                candidate_id=cand.id,
                kind="pr",
                op_key=key,
                request={
                    "slug": wf.repo_slug,
                    "head": wf.branch,
                    "base": wf.base_ref,
                    "draft": draft,
                    "login": login,
                },
            )
        for n in range(PR_ATTEMPTS + 1):
            op = records.get_op(core, op_id)
            if op.state == "succeeded" and op.receipt is not None:
                return op.receipt
            if op.state == "failed":
                await e.fail_step(
                    view,
                    step,
                    error_kind="pr_refused",
                    detail=op.error or "a pull request for the branch exists",
                    actions=["manual", "cancel"],
                )
                return None
            self._check_open(view, step)
            # Reconcile first, always: ours (by login: forks' PRs of a branch
            # with the same name never crowd ours out), then everyone's.
            try:
                # Plan docs PR: the listing is `branch_prs` (shared with
                # workflow/docs_pr.py), unchanged.
                ours, everyone = await branch_prs(
                    e.github,
                    e.gh_runner,
                    slug=wf.repo_slug,
                    branch=wf.branch,
                    base=wf.base_ref,
                    login=login,
                )
                # end Plan docs PR
            except GitHubError as exc:
                log.warning("listing PRs for %s failed: %s", wf.branch, exc)
                if n == PR_ATTEMPTS:
                    break
                await self.sleep(backoff(n))
                continue
            mine = [p for p in ours if p.state == "OPEN"]
            match = next((p for p in mine if p.head_sha == cand.head_sha), None)
            if match is not None:  # adopted only at the candidate's head (I3)
                return self._pr_receipt(
                    op_id,
                    match,
                    cand,
                    draft,
                    login,
                    adopted=True,
                    not_approved=not_approved,
                )
            # Orchestrator control: a delivery targeting a PR adopts that one
            # PR (whoever opened it) at the candidate's head; it never opens
            # another (so no other PR of the branch blocks it), and a pinned
            # PR that is no longer open stops here.
            pinned = targets.target_pr(core, wf.id)
            if pinned is not None:
                hit = next((p for p in everyone if p.number == pinned), None)
                if hit is None or hit.state != "OPEN":
                    state = hit.state.lower() if hit is not None else "not found"
                    why = (
                        f"PR #{pinned} is {state} (this delivery continues it); "
                        "Switchboard opens no other PR for it"
                    )
                    self._finish(op_id, "failed", error=why)
                    await e.fail_step(
                        view,
                        step,
                        error_kind="pr_refused",
                        detail=why,
                        actions=["manual", "cancel"],
                    )
                    return None
                if hit.head_sha == cand.head_sha:
                    return self._pr_receipt(
                        op_id,
                        hit,
                        cand,
                        draft,
                        login,
                        adopted=True,
                        not_approved=not_approved,
                    )
                # open at another SHA: GitHub has not caught up with the push
                if n == PR_ATTEMPTS:
                    break
                await self.sleep(backoff(n))
                continue
            # end Orchestrator control
            blocking = [p for p in ours if p.state != "OPEN"]
            blocking += [p for p in everyone if p.author != login]
            if blocking:
                b = blocking[0]
                why = (
                    f"a pull request for {wf.branch} already exists ({b.url}, "
                    f"{b.state.lower()}, by {b.author}); Switchboard opens "
                    "exactly one PR per branch and will not open another"
                )
                self._finish(op_id, "failed", error=why)
                await e.fail_step(
                    view,
                    step,
                    error_kind="pr_refused",
                    detail=why,
                    actions=["manual", "cancel"],
                )
                return None
            if mine:  # ours, open, at another SHA: GitHub has not caught up
                if n == PR_ATTEMPTS:
                    break
                await self.sleep(backoff(n))
                continue
            if n == PR_ATTEMPTS:
                break
            keys = tuple(r.linear_team for r in e.config.repos if r.linear_team)
            rows = body_rows(
                core,
                view,
                step,
                cand,
                team_keys=keys,
                close_via_pr=e.config.settings.github_issues.close_via_pr,  # P2b
            )  # on the loop
            body_file = await asyncio.to_thread(
                _make_body, e.state_dir, op_id, repo, rows
            )  # git and file IO, in a thread
            # M4S final fix A: exactly what `gh pr create` gets, scanned
            # (the rows may have changed since the scan before the push).
            title = body.title(view.task.title, linear_keys=rows["linear_keys"])
            text = await asyncio.to_thread(body_file.read_text, encoding="utf-8")
            published, digest = await self._scan_pr_text(view, step, cand, title, text)
            if published.findings:
                await self._ask_exfil(
                    view,
                    step,
                    cand,
                    exfil_scan.ScanResult(),
                    published=published,
                    digest=digest,
                    pushed=True,
                )
                return None
            # end M4S final fix A
            self._check_open(view, step)
            self._attempt(op_id)
            try:
                url = await github_pr.create_pr(
                    e.github,
                    slug=wf.repo_slug,
                    base=wf.base_ref,
                    head=wf.branch,
                    title=title,  # M4S final fix A: the scanned title
                    body_file=body_file,
                    draft=draft,
                    runner=e.gh_runner,
                    timeout=CREATE_TIMEOUT,
                )
                pr = await github_pr.view_pr(
                    e.github, url=url, slug=wf.repo_slug, runner=e.gh_runner
                )
            except GitHubError as exc:  # GhUncertain / GhFailed: may exist
                self._finish(op_id, "uncertain", error=str(exc)[:500])
                await self.sleep(backoff(n))
                continue  # the next pass lists before it creates
            if pr.head_sha != cand.head_sha:  # M4 Wave 3 review A (I3)
                await self._foreign_head(view, step, op_id, pr, cand)
                return None
            return self._pr_receipt(
                op_id,
                pr,
                cand,
                draft,
                login,
                adopted=False,
                not_approved=not_approved,
            )
        await e.fail_step(
            view,
            step,
            error_kind="pr_failed",
            detail=(
                f"the pull request could not be confirmed after {PR_ATTEMPTS} attempts"
            ),
            actions=["retry_step", "manual", "cancel"],
        )
        return None

    async def _foreign_head(
        self,
        view: WorkflowView,
        step: Step,
        op_id: str,
        pr: github_pr.PrInfo,
        cand: Candidate,
    ) -> None:
        """M4 Wave 3 review A (I3): the PR exists but its head is not the
        SHA Core published (someone pushed to the branch): the op fails and
        the operator decides; never "delivered" for code nobody reviewed."""
        why = (
            f"pull request {pr.url} has head {pr.head_sha[:12]}, not candidate "
            f"c{cand.seq}'s {cand.head_sha[:12]}: someone else pushed to "
            f"{view.workflow.branch}; Switchboard did not publish that commit"
        )
        self._finish(op_id, "failed", error=why)
        await self.e.fail_step(
            view,
            step,
            error_kind="pr_refused",
            detail=why,
            actions=["manual", "cancel"],
        )

    def _pr_receipt(
        self,
        op_id: str,
        pr: github_pr.PrInfo,
        cand: Candidate,
        draft: bool,
        login: str,
        *,
        adopted: bool,
        not_approved: bool,
    ) -> dict:
        """Spec §8.3's receipt, stored with the op `succeeded`."""
        receipt = {
            "kind": "pr",
            "number": pr.number,
            "url": pr.url,
            "head_sha": cand.head_sha,
            "pr_head_sha": pr.head_sha,
            "base_ref": records.get_workflow(self.e.core, cand.workflow_id).base_ref,
            "draft": pr.is_draft if adopted else draft,
            "author": login,
            "adopted": adopted,
            "not_approved": not_approved,
            "at": self.e.core.now(),
        }
        self._finish(op_id, "succeeded", receipt)
        return receipt


# Plan docs PR: the reconcile listing, shared by the publish step and the
# docs PR (workflow/docs_pr.py), so both keep one exactly-one-PR rule.
async def branch_prs(
    github: Any,
    runner: Any,
    *,
    slug: str,
    branch: str,
    base: str,
    login: str,
) -> tuple[list[github_pr.PrInfo], list[github_pr.PrInfo]]:
    """(ours, everyone) for `branch` into `base`: ours are the PRs by
    `login` with the head in this repo; everyone excludes forks' PRs from a
    branch of the same name. Raises GitHubError."""
    ours = await github_pr.list_prs(
        github, slug=slug, head=branch, base=base, author=login, runner=runner
    )
    everyone = await github_pr.list_prs(
        github, slug=slug, head=branch, base=base, runner=runner
    )
    # M4 Wave 3 review A (M3): a fork's PR from a branch with the same
    # name (head repository owned by someone else) is not a PR of
    # this branch and never blocks ours.
    owner = slug.split("/", 1)[0].casefold()
    everyone = [p for p in everyone if (p.head_owner or "").casefold() == owner]
    # M4 final security review (M1): `--author` is a search, whose
    # index lags; ours is also every PR of the plain list by our
    # login, and only with the head in this repo (a PR we opened
    # from a fork is not this branch's).
    by_url = {p.url: p for p in ours if p.author == login}
    by_url.update({p.url: p for p in everyone if p.author == login})
    ours = [p for p in by_url.values() if (p.head_owner or "").casefold() == owner]
    return ours, everyone


# end Plan docs PR


# --- recovery ----------------------------------------------------------------------


def recover(engine: Any) -> None:
    """Daemon start (from `engine.recover()`): nothing is in flight, so an op
    left `attempted` by a crash is `uncertain` (its effect may have
    happened); the publish step, kicked with its active workflow, reconciles
    it before any retry. Until then `attempted` would refuse every close,
    `manual` and `cancel` ("publication in progress") forever."""
    core = engine.core
    rows = core.conn.execute(
        "SELECT id FROM publication_ops WHERE state = 'attempted'"
    ).fetchall()
    for row in rows:
        with core.tx():
            transitions.cas_op_tx(
                core,
                row["id"],
                ("attempted",),
                "uncertain",
                error="the daemon restarted during this call; reconcile",
            )
