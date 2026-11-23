"""A composed task's plan (B-R4, B-R31): the plan file the orchestrator asks
the operator to approve, named `<agent_id>:<repo-relative path>`, committed
in one of the task's build agents' worktrees.

`parse_ref` reads Core only (on the loop); `read_committed` runs git only
(blocking: call it from a thread). `resolve_plan_ref` is both, for a sync
caller. `record_plan_tx` records the plan and keeps its bytes. Task 5 adds
the publish checks here (F30): `publish_refusal` (Core's row, then git) and
`publish_gate`, the one call every composed publish makes.
"""

import asyncio  # 031 Task 5
import hashlib
import posixpath
import re
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any  # 031 Task 5

from switchboard.compose import records
from switchboard.config import RepoConfig
from switchboard.core import plan_keep
from switchboard.core.service import Core, NotFound
from switchboard.core.worktrees import WorktreeError  # 031 Task 5
from switchboard.workflow import gitops, plan_paths

if TYPE_CHECKING:  # PR fix-ups
    from switchboard.prwatch.store import WatchRow

PATH_MAX = 300
PLAN_PATHS_EVENT = "compose.plan_paths"  # a build agent's plans folder
_BAD_PATH = re.compile(r"[\x00-\x1f\x7f\\]")


@dataclass(frozen=True)
class PlanRef:
    ref: str  # `<agent_id>:<path>`, as recorded
    agent_id: str
    path: str
    worktree: Path
    # Plan paths: the folder recorded at spawn, else the start to resolve at
    plans_dir: str | None = None
    start: str | None = None


def _path(path: str) -> str:
    """A plain repo-relative path, or ValueError."""
    if not path or len(path) > PATH_MAX or _BAD_PATH.search(path):
        raise ValueError(f"the plan path {path!r} is not a plain repo-relative path")
    if path.startswith("/") or posixpath.isabs(path):
        raise ValueError(f"the plan path {path!r} is absolute; name it inside the repo")
    parts = path.split("/")
    if ".." in parts:
        raise ValueError(f"the plan path {path!r} leaves the repo (..)")
    if any(p in ("", ".") for p in parts) or parts[0] == ".git":
        raise ValueError(f"the plan path {path!r} is not a plain repo-relative path")
    return path


def recorded_paths(core: Core, agent_id: str) -> plan_paths.PlanPaths | None:
    """The plan paths recorded when the build agent was spawned (the ones
    its first prompt names, compose/agents), or None."""
    for event in core.events_for("task", agent_id):
        if event["kind"] == PLAN_PATHS_EVENT:
            return plan_paths.PlanPaths(
                event["plans_dir"], event.get("specs_dir"), event["source"]
            )
    return None


def parse_ref(core: Core, task_id: str, plan_ref: str) -> PlanRef:
    """The ref's agent (one of this task's build agents) and path. ValueError
    for anything else; reads Core only."""
    agent_id, sep, path = plan_ref.partition(":")
    if not sep or not agent_id or not path:
        raise ValueError(
            f"plan_ref {plan_ref!r} is not <agent_id>:<path> (a plan file committed"
            " in one of the task's build agents' worktrees)"
        )
    path = _path(path)
    records.get(core, task_id)  # NotFound: not a composed task
    try:
        agent = records.agent(core, agent_id)
    except NotFound:
        agent = None
    if agent is None or agent.task_id != task_id:
        raise ValueError(f"{agent_id} is not an agent of task {task_id}")
    if agent.capability != "build":
        raise ValueError(
            f"{agent_id} is not a build agent ({agent.capability}): a plan is"
            " committed by one of the task's build agents"
        )
    worktree = core.get_task(agent_id).worktree
    if not worktree:
        raise ValueError(f"agent {agent_id} has no worktree")
    recorded = recorded_paths(core, agent_id)
    return PlanRef(
        f"{agent_id}:{path}", agent_id, path, Path(worktree),
        plans_dir=recorded.plans_dir if recorded else None,
        start=agent.checkout_ref,
    )  # fmt: skip


def _git(repo: RepoConfig, ref: PlanRef, *args: str) -> tuple[int, str]:
    code, out, _ = gitops._git_raw(
        repo,
        list(args),
        admin_dir=gitops.admin_dir(repo, ref.worktree),
        work_tree=ref.worktree,
    )
    return code, out


def read_committed(repo: RepoConfig, ref: PlanRef) -> tuple[str, str, bytes]:
    """(plan_commit, plan_blob, bytes): the worktree's HEAD, `HEAD:<path>`
    and the blob's bytes. ValueError when the path is not under the repo's
    plans folder (`ref.plans_dir`, else resolved at `ref.start`), not
    committed at HEAD, not a file or over MAX_PLAN_BYTES. Blocking (git)."""
    code, out = _git(repo, ref, "rev-parse", "--verify", "-q", "HEAD^{commit}")
    if code != 0:
        raise ValueError(f"agent {ref.agent_id}'s worktree has no commit yet")
    commit = gitops._sha(out.strip())
    # The folder the agent's first prompt named (recorded at spawn,
    # compose/agents), else the one at its start commit: never its HEAD,
    # where its own commits (a spec, an AGENTS.md edit) would move it.
    folder = ref.plans_dir
    if folder is None:
        folder = plan_paths.resolve_plan_paths(repo, ref.start).plans_dir
    if not ref.path.startswith(f"{folder}/"):
        raise ValueError(f"the plan must be under {folder}/, not at {ref.path}")
    code, out = _git(repo, ref, "rev-parse", "--verify", "-q", f"{commit}:{ref.path}")
    if code != 0:
        raise ValueError(
            f"{ref.path} is not committed at agent {ref.agent_id}'s HEAD"
            f" ({commit[:12]}): commit it first"
        )
    blob = gitops._sha(out.strip())
    return commit, blob, _blob_bytes(repo, ref, commit, blob)


def _blob_bytes(repo: RepoConfig, ref: PlanRef, commit: str, blob: str) -> bytes:
    """The blob byte for byte (no text decoding: the kept copy is what the
    approval names), at most MAX_PLAN_BYTES. The header must name `blob` and
    the bytes must hash to it, or nothing is recorded."""
    with gitops.cat_file_batch(repo, [blob], gitops.T) as out:
        header = out.readline().split()
        if (
            len(header) != 3
            or header[0] != blob.encode()
            or header[1] != b"blob"
            or not header[2].isdigit()
        ):
            raise ValueError(f"{ref.path} is not a file at {commit[:12]}")
        size = int(header[2])
        if size > plan_keep.MAX_PLAN_BYTES:
            raise ValueError(f"{ref.path} is over 1 MiB; the operator reads a plan")
        data = out.read(size)
    # SHA-1: gitops._sha only admits 40-hex object ids.
    if (
        len(data) != size
        or hashlib.sha1(b"blob %d\0" % size + data).hexdigest() != blob
    ):
        raise ValueError(f"{ref.path} could not be read at {commit[:12]}")
    return data


def resolve_plan_ref(
    core: Core, task_id: str, plan_ref: str, *, repo: RepoConfig
) -> tuple[str, str, str]:
    """`<agent_id>:<path>` -> (path, plan_commit, plan_blob); ValueError as
    parse_ref and read_committed. Blocking (git)."""
    ref = parse_ref(core, task_id, plan_ref)
    commit, blob, _ = read_committed(repo, ref)
    return ref.path, commit, blob


def record_plan_tx(
    core: Core,
    task_id: str,
    *,
    plan_ref: str,
    path: str,
    commit: str,
    blob: str,
    data: bytes,
    state_dir: Path,
) -> Path:
    """The task's plan is `plan_ref` at `commit` (`blob` at `path`); any
    earlier approval and plan question are cleared (B-R4). The bytes are
    kept in the state dir (B-R31); returns the copy's path (the caller
    removes it when its transaction rolls back)."""
    records._need_tx(core, "record_plan_tx")
    if plan_ref.partition(":")[2] != path:
        raise ValueError(f"plan_ref {plan_ref!r} does not name {path!r}")
    # 013 Task 1: the plan's switchboard-tasks block (ValueError: refused)
    from switchboard.compose import plan_graph

    specs = plan_graph.parse(data.decode("utf-8", errors="replace"))
    plan_graph.record_tx(core, task_id, specs, gitops._sha(commit))
    # end 013 Task 1
    records.update_tx(
        core,
        task_id,
        plan_ref=plan_ref,
        plan_commit=gitops._sha(commit),
        plan_blob=gitops._sha(blob),
        plan_question_id=None,
        plan_approved_at=None,
        plan_approved_by=None,
    )
    kept = plan_keep.keep_plan_bytes(state_dir, task_id, data, core.clock())
    try:
        core._event(
            "task", task_id, "task.plan_saved", path=str(kept), bytes=len(data),
            # plan view: the version's commit and blob, for the dashboard
            plan_ref=plan_ref, plan_commit=commit, plan_blob=blob,
        )  # fmt: skip
    except BaseException:
        kept.unlink(missing_ok=True)  # the transaction rolls back: no copy
        raise
    return kept


# 031 Task 5: the plan check of every composed publish (B-R4, B-R25)
NO_PLAN = (
    "no approved plan for task {id}: call request_plan_approval and wait for "
    "the operator"
)
PLAN_CHANGED = (
    "the plan changed since the operator approved it ({path}): request "
    "approval again"
)
PLAN_NOT_IN_HISTORY = "this commit does not contain the approved plan commit"


def _landed(
    repo: RepoConfig, landed: tuple[str, ...], path: str, blob: str, sha: str
) -> bool:
    """013 D6: one of `landed` (default-branch tips a plan task was restacked
    onto) is an ancestor of `sha` and holds the approved plan blob at
    `path`: the plan reached the default branch through a squash."""
    for tip in landed:
        try:
            if not gitops.is_ancestor(repo, tip, sha):
                continue
        except (WorktreeError, ValueError):
            continue
        code, out, _ = gitops._git_raw(
            repo, ["rev-parse", "--verify", "-q", f"{gitops._sha(tip)}:{path}"]
        )
        if code == 0 and out.strip() == blob:
            return True
    return False


def _plan_refusal(
    c: records.ComposedTask,
    repo: RepoConfig,
    sha: str,
    landed: tuple[str, ...] = (),  # 013 D6
) -> str | None:
    """Git only (blocking): None when `c`'s approved plan commit is an
    ancestor of `sha` (or, 013, a landed tip holding the plan is) and the
    plan file's blob at `sha` is the approved one. A git failure (an
    unknown SHA) refuses. Direct mode: a plan the operator waived passes."""
    if is_waived(c):  # direct mode
        return None
    if not (c.plan_approved_at and c.plan_ref and c.plan_commit and c.plan_blob):
        return NO_PLAN.format(id=c.task_id)
    path = c.plan_ref.partition(":")[2]
    try:
        if not gitops.is_ancestor(repo, c.plan_commit, sha) and not _landed(
            repo, landed, path, c.plan_blob, sha
        ):
            return PLAN_NOT_IN_HISTORY
    except (WorktreeError, ValueError):
        return PLAN_NOT_IN_HISTORY
    code, out, _ = gitops._git_raw(
        repo, ["rev-parse", "--verify", "-q", f"{gitops._sha(sha)}:{path}"]
    )
    if code != 0 or out.strip() != c.plan_blob:
        return PLAN_CHANGED.format(path=path)
    return None


def publish_refusal(
    core: Core, task_id: str, *, repo: RepoConfig, sha: str
) -> str | None:
    """Why `sha` may not be published for `task_id` on a wake that is not
    the operator's message, or None (B-R4). Reads Core, then runs git
    (blocking: `publish_gate` keeps the git in a thread)."""
    landed = _landed_tips(core, task_id)  # 013 D6
    return _plan_refusal(records.get(core, task_id), repo, sha, landed)


def _landed_tips(core: Core, task_id: str) -> tuple[str, ...]:
    """013 D6: the default-branch tips the task's plan tasks landed on."""
    from switchboard.compose import plan_graph

    return tuple(
        dict.fromkeys(
            r.landed_sha for r in plan_graph.rows(core, task_id) if r.landed_sha
        )
    )


async def publish_gate(
    core: Core,
    wake: Any,
    task_id: str,
    *,
    action: str,
    repo: RepoConfig,
    sha: str,
    branch: str | None = None,  # PR fix-ups: the branch published
) -> str | None:
    """The one check `push_branch`, `open_pr` and `finish(pr)` make on a
    composed task. On the operator's own message (operator_ask.asked) the
    plan check is skipped and the act is audited with the stored message
    (B-R25: no keyword or name check); a PR fix-up's push to, or finish
    with, its watched PR (`fixup_watch`) skips it too, audited as
    FIXUP_EVENT; else `publish_refusal` at `sha`. Core's SQLite on the
    loop, git in a thread."""
    from switchboard.orchestrator import operator_ask

    if operator_ask.asked(wake):
        with core.tx():
            operator_ask.record_tx(
                core, wake, action=action, task_id=task_id, detail={"sha": sha}
            )
        return None
    c = records.get(core, task_id)
    # PR fix-ups push without a plan approval
    if watch := fixup_watch(core, c, action=action, repo=repo, branch=branch):
        with core.tx():
            core._event(
                "task", task_id, FIXUP_EVENT, action=action, sha=sha,
                branch=branch, pr_number=watch.number, watch_id=watch.id,
            )  # fmt: skip
        return None
    # end PR fix-ups
    landed = _landed_tips(core, task_id)  # 013 D6
    return await asyncio.to_thread(_plan_refusal, c, repo, sha, landed)


# end 031 Task 5


# PR fix-ups push without a plan approval: a composed task the PR watch
# started for review feedback (prwatch/fixup.py, source "pr_watch") pushes
# its fixes to exactly the watched PR's branch and finishes with that PR, on
# any wake. The floor (secrets scan, fast-forward only, the CI question) is
# untouched; open_pr and any other branch keep the plan check.
FIXUP_EVENT = "compose.fixup_plan_skipped"
FIXUP_ACTIONS = ("push_branch", "finish")


def fixup_watch(
    core: Core,
    c: records.ComposedTask,
    *,
    action: str,
    repo: RepoConfig,
    branch: str | None,
) -> "WatchRow | None":
    """The PR watch whose fix-up `c` is (its WatchRow) when `action` is a
    push to, or a finish on, exactly that watch's PR: the task adopted the
    watch's PR (number) and `branch` is the task's branch and the watch's
    head branch, in this repo. Else None. Reads Core only."""
    from switchboard.prwatch.store import get_watch
    from switchboard.workflow import records as wrecords

    if action not in FIXUP_ACTIONS or not branch or not c.pr_number:
        return None
    if branch != c.branch:
        return None
    src = wrecords.task_source(core, c.task_id)
    if src is None or src.source != "pr_watch":
        return None
    label = src.brief.get("external_label")
    watch = get_watch(core.conn, label) if isinstance(label, str) else None
    if (
        watch is None
        or watch.number != c.pr_number
        or watch.head_ref != branch
        or watch.slug.lower() != str(repo.github or "").lower()
    ):
        return None
    return watch


# end PR fix-ups


# 031 Task 14 (D2): `auto_approve_plan` applies to composed plans
AUTO_EVENT = "compose.plan_auto_approved"  # attention: Unread on the task
AUTO_BY = "auto_approve_plan"
AUTO_LINE = "Plan {ref} auto-approved: auto_approve_plan is on for {alias}"


def auto_approve_tx(core: Core, task_id: str, *, alias: str, source: str) -> None:
    """Inside core.tx(), right after `record_plan_tx`: what the operator's
    Approve does, with no question. The approval is recorded as
    `plan_approved_by="auto_approve_plan"`, audited (`compose.plan_auto_approved`
    with the plan's ref, commit and blob, and where the setting comes from),
    said in the notebook and raised as one Unread item. The floor is not
    touched: `publish_gate` still compares the plan's blob at every publish
    (B-R4), and the secrets scan and the CI question still hold."""
    from switchboard import attention_store
    from switchboard.attention import Event
    from switchboard.compose import notebook

    records._need_tx(core, "auto_approve_tx")
    c = records.get(core, task_id)
    if not (c.plan_ref and c.plan_commit and c.plan_blob):
        raise ValueError(f"task {task_id} has no recorded plan to approve")
    records.update_tx(
        core, task_id, plan_approved_at=core.now(), plan_approved_by=AUTO_BY
    )
    core._event(
        "task", task_id, AUTO_EVENT, plan_ref=c.plan_ref, plan_commit=c.plan_commit,
        plan_blob=c.plan_blob, source=source, alias=alias,
    )  # fmt: skip
    notebook.core_line_tx(core, task_id, AUTO_LINE.format(ref=c.plan_ref, alias=alias))
    key = f"{AUTO_EVENT}:{task_id}:{c.plan_commit}:{c.plan_blob}"
    attention_store.record_tx(core, Event(AUTO_EVENT, key, task_id, core.clock()))


# end 031 Task 14


# direct mode (spec 2026-11-05-direct-mode-design): the operator's own message
# waives a composed task's plan; `_plan_refusal` then passes every publish of
# it. The floor (secrets, force-push, main, the CI question) is untouched.
WAIVED_BY = "operator_message"
WAIVE_EVENT = "compose.plan_waived"
WAIVE_REFUSED = (
    "plan: skip is the operator's own message only (this wake: {kind}): "
    "request_plan_approval instead"
)
WAIVE_LINE = (
    "Plan waived on the operator's message {message_id} (direct mode): no plan "
    "approval; gather context, note it, build and push"
)
PLAN_CHOICES = ("ask", "skip")


# PR form (2026-11-23): the New task form's "Existing PR" is the operator's
# own recorded act too (the signed-in dashboard), so it waives like their
# message does. No intake source reaches it (admit._refusal).
FORM_WAIVE_LINE = (
    "Plan waived on the dashboard's form (the operator sent an existing PR): "
    "no plan approval; read the PR, note what is left, build and push to its "
    "branch"
)
FORM_WAIVE_REFUSED = (
    "a plan is waived without a message only on the dashboard's form, by the "
    "operator: request_plan_approval instead"
)


def waive_plan_form_tx(core: Core, task_id: str) -> bool:
    """Inside core.tx(): `waive_plan_tx`'s waiver for a task the operator
    made on the dashboard's form with an existing PR (the event carries
    `via: dashboard`, no message). False when it is waived already."""
    from switchboard.compose import notebook

    records._need_tx(core, "waive_plan_form_tx")
    c = records.get(core, task_id)
    if c.finished_outcome:
        raise ValueError(f"task {task_id} is finished ({c.finished_outcome})")
    if is_waived(c):
        return False
    records.update_tx(
        core, task_id, plan_approved_at=core.now(), plan_approved_by=WAIVED_BY
    )
    core._event("task", task_id, WAIVE_EVENT, via="dashboard")
    notebook.core_line_tx(core, task_id, FORM_WAIVE_LINE)
    return True


# end PR form


def is_waived(c: records.ComposedTask) -> bool:
    """The task's plan was waived on the operator's message (and no plan was
    recorded since: `record_plan_tx` clears the approval)."""
    return bool(c.plan_approved_at) and c.plan_approved_by == WAIVED_BY


def waiver_refusal(wake: Any) -> str | None:
    """None when this wake is the operator's own stored message, else why a
    waiver is refused (an agent, a task event, an intake source, no wake)."""
    from switchboard.orchestrator import operator_ask

    if wake is not None and operator_ask.asked(wake):
        return None
    kind = getattr(wake, "kind", None) or "none"
    return WAIVE_REFUSED.format(kind=kind)


def waive_plan_tx(core: Core, task_id: str, *, message_id: str) -> bool:
    """Inside core.tx(): the task's plan is waived on the operator's message
    `message_id` (`plan_approved_by="operator_message"`, the event
    `compose.plan_waived` with the message id, a Core line in the notebook).
    False, writing nothing, when it is waived already. ValueError when the
    message id is empty or the task is finished; NotFound when the message
    is not stored or the task is not composed. The caller checks the wake
    (`waiver_refusal`)."""
    from switchboard.compose import notebook

    records._need_tx(core, "waive_plan_tx")
    if not message_id:
        raise ValueError("a plan is waived only on the operator's stored message")
    core.get_message(message_id)  # NotFound: not stored
    c = records.get(core, task_id)
    if c.finished_outcome:
        raise ValueError(f"task {task_id} is finished ({c.finished_outcome})")
    if is_waived(c):
        return False
    records.update_tx(
        core, task_id, plan_approved_at=core.now(), plan_approved_by=WAIVED_BY
    )
    core._event("task", task_id, WAIVE_EVENT, message_id=message_id)
    notebook.core_line_tx(core, task_id, WAIVE_LINE.format(message_id=message_id))
    return True


# 059 agents unblock: the operator's answer to a question on the task that
# waives the plan ("Waive plan, push code only") is their own recorded act
# (answered_by), so it waives too. The orchestrator's or an agent's never.
OPERATOR_ANSWERED_BY = ("user", "operator")


def waive_plan_on_answer_tx(core: Core, task_id: str, *, question_id: str) -> bool:
    """Inside core.tx(): waive_plan_tx's waiver on the operator's answer to
    `question_id`, a question of this task's workflow whose answer says
    "waive". ValueError otherwise; NotFound for an unknown question."""
    import json

    from switchboard.compose import notebook

    records._need_tx(core, "waive_plan_on_answer_tx")
    q = core.get_question(question_id)  # NotFound
    c = records.get(core, task_id)
    if q.workflow_id is None or q.workflow_id != c.workflow_id:
        raise ValueError(f"question {question_id} is not a question of {task_id}")
    if q.status != "answered" or q.answered_by not in OPERATOR_ANSWERED_BY:
        raise ValueError(f"question {question_id} was not answered by the operator")
    if "waive" not in json.dumps(q.answer or {}).lower():
        raise ValueError(f"the operator's answer to {question_id} does not waive")
    if c.finished_outcome:
        raise ValueError(f"task {task_id} is finished ({c.finished_outcome})")
    if is_waived(c):
        return False
    records.update_tx(
        core, task_id, plan_approved_at=core.now(), plan_approved_by=WAIVED_BY
    )
    core._event("task", task_id, WAIVE_EVENT, question_id=question_id)
    notebook.core_line_tx(
        core, task_id,
        f"Plan waived on the operator's answer to {question_id} (direct mode): "
        "no plan approval; gather context, note it, build and push",
    )  # fmt: skip
    return True


# end 059 agents unblock


# end direct mode
