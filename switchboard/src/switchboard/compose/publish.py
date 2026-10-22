"""Core publishes a composed task (031 Task 5; B-R5, B-R6, B-R25 to B-R27,
B-R35, F1, F2, F18). Agents never publish: the orchestrator asks Core, and
Core pushes or opens the PR only when every check passes.

`push_composed` (the `push_branch` tool on a composed task) pushes one build
agent's committed `sb/<agent>` to the task's branch or `sb/<task>-<name>`,
through #90's `push_task_branch`. Its checks, in order:
1. the task is open and not finished; the agent is one of its build agents;
   the target is the task's branch or `sb/<task>-<name>` (on every wake);
2. #90's checks on the agent's branch (`source`): the agent's task and
   worktree, the target (never main, master or the default branch; on the
   operator's message the task's adopted target is the one name allowed
   outside `sb/*`, B-R27), not another open delivery's branch, a
   fast-forward, not protected on GitHub, the pre-PR scan (a secret or
   unread content refuses on every wake; any other finding refuses from a
   worker wake and is a warning on the operator's message);
3. `check_push` at exactly the measured SHA (B-R35): on a worker wake the
   plan check (`approval.publish_gate`) first (F18), then ANSWER_FIRST when
   the push would ask the CI question while another question of the task is
   open (F13c); on the operator's message ANSWER_FIRST, then the audit row
   (`operator_ask.record_tx`, the exact stored message);
4. #90's CI question, one Allow/Deny per (task, target, SHA), on every wake
   (F1): the result is then `status: "asked"`, nothing pushed. Allow pushes
   that SHA through `push_allowed` (no second plan check: the tap is the
   operator's own act; the floor runs again).

`open_pr` opens the task's one PR from its branch's GitHub tip, after the
same plan check at that tip.
"""

import asyncio
import tempfile
import weakref
from pathlib import Path
from typing import Any

from switchboard.compose import approval, records
from switchboard.config import Config, RepoConfig
from switchboard.core import restart, worktrees  # restart: fullaccess fixes
from switchboard.core.github import GitHubAuth, GitHubError, Runner, github_auth
from switchboard.core.service import Core, NotFound
from switchboard.core.worktrees import WorktreeError
from switchboard.orchestrator import operator_ask, push_branch, push_ci
from switchboard.orchestrator.repo_tools import GITHUB_OFF, Refused
from switchboard.prwatch import gh_reads
from switchboard.workflow import github_pr, gitops
from switchboard.workflow import records as wrecords

ANSWER_FIRST = "answer the open question first"
CLOSED = ("done", "cancelled")
_LOCKS: "weakref.WeakKeyDictionary[Core, dict[str, asyncio.Lock]]" = (
    weakref.WeakKeyDictionary()
)


def open_task(core: Core, task_id: str) -> records.ComposedTask:
    """The composed task, still open and not finished; else Refused."""
    c = records.get(core, task_id)  # NotFound: not a composed task
    task = core.get_task(task_id)
    if task.status in CLOSED or c.finished_outcome:
        raise Refused(
            f"task {task_id} is finished ({c.finished_outcome or task.status}): "
            "nothing more is published for it"
        )
    return c


def _repo(config: Config, core: Core, task_id: str) -> RepoConfig:
    alias = core.get_task(task_id).repo
    try:
        repo = config.repo(alias)
    except KeyError:
        raise Refused(f"task {task_id}'s repo {alias} is not registered") from None
    if not repo.github:
        raise Refused(f"repo {repo.alias} has no github: slug in repos.yaml")
    return repo


def question_open(core: Core, c: records.ComposedTask) -> bool:
    """The task has a pending workflow question (plan, ask)."""
    if c.workflow_id is None:
        return False
    return wrecords.pending_question(core, c.workflow_id) is not None


async def check_push(
    core: Core,
    wake: Any,
    task_id: str,
    repo: RepoConfig,
    sha: str,
    chk: push_branch.Checked,
) -> str | None:
    """`before_push` of a composed push: the plan and the open question, at
    exactly the measured SHA (see the module docstring, step 3). A refusal,
    or None. The harness wraps this seam (`ComposeWorld.on_before_push`)."""
    asked = operator_ask.asked(wake)
    if not asked and (
        why := await approval.publish_gate(
            core, wake, task_id, action="push_branch", repo=repo, sha=sha
        )
    ):
        return f"not pushed: {why}"
    if (chk.agent or chk.ci) and question_open(core, records.get(core, task_id)):
        return (
            f"not pushed: {ANSWER_FIRST}. The commits change agent or CI "
            f"configuration, which asks the operator, and task {task_id} has a "
            "question open; push again once it is answered"
        )
    if asked:  # the audit row of the operator's ask (B-R25)
        await approval.publish_gate(
            core, wake, task_id, action="push_branch", repo=repo, sha=sha
        )
    return None


async def push_composed(
    core: Core,
    config: Config,
    runner: Runner,
    wake: Any,
    task_id: str,
    *,
    agent_id: str,
    target_branch: str | None,
) -> dict[str, Any]:
    """Push the agent's committed branch (see the module docstring). #90's
    result plus `status: "pushed"` and `warnings` (the scan's non-secret
    findings), or `{"status": "asked", "question", "message"}`. Refused."""
    c = open_task(core, task_id)
    try:
        agent = records.agent(core, agent_id)
    except NotFound:
        agent = None
    if agent is None or agent.task_id != task_id:
        raise Refused(f"{agent_id[:64]} is not an agent of task {task_id}")
    if agent.capability != "build":
        raise Refused(
            f"agent {agent_id} is a {agent.capability} agent: only a build "
            "agent's branch is pushed"
        )
    branch = str(c.branch)
    target = (target_branch or "").strip() or branch
    if target != branch and not target.startswith(f"{push_branch.PREFIX}{task_id}-"):
        raise Refused(
            f"not pushed: task {task_id} pushes only to its branch {branch} or "
            f"{push_branch.PREFIX}{task_id}-<name>, not {target[:80]!r}"
        )
    operator = operator_ask.asked(wake)  # a stored operator message only
    allowed = branch if operator and not branch.startswith(push_branch.PREFIX) else None
    repo = _repo(config, core, task_id)

    async def before_push(sha: str, chk: push_branch.Checked) -> str | None:
        return await check_push(core, wake, task_id, repo, sha, chk)

    try:
        got = await push_branch.push_task_branch(
            core, config, core.get_task(task_id), target, operator=operator,
            runner=runner, source=core.get_task(agent_id), allowed_target=allowed,
            before_push=before_push,
        )  # fmt: skip
    except push_branch.Asked as exc:
        return {"status": "asked", "question": exc.ask_id, "message": str(exc)}
    return {**got, "status": "pushed", "warnings": got["findings"]}


async def push_allowed(
    core: Core,
    config: Config,
    a: push_ci.Ask,
    allowing: push_ci.Allowing,
    *,
    runner: Runner,
) -> dict[str, Any]:
    """The operator's Allow of a composed task's CI question: exactly its
    SHA, from its agent's branch, with the floor and no plan check (the tap
    is the operator's own act). push_branch's result, or `{"refused"}`."""
    try:
        c = records.get(core, a.task_id)
        branch = str(c.branch)
        allowed = branch if not branch.startswith(push_branch.PREFIX) else None
        return await push_branch.push_task_branch(
            core, config, core.get_task(a.task_id), a.target, operator=True,
            runner=runner, source=core.get_task(str(a.source_task)),
            allowed_target=allowed, allow=allowing,
        )  # fmt: skip
    except (Refused, NotFound) as exc:
        return {"refused": str(exc)}


# --- the task's PR -----------------------------------------------------------------


def _tip(remote: Any, repo: RepoConfig, slug: str, branch: str) -> str | None:
    """The branch's SHA on GitHub, fetched (its objects are local), or None
    when GitHub has no such branch. Blocking."""
    if gitops.ls_remote(remote, repo, slug, branch) is None:
        return None
    return gitops.fetch_target(
        remote, repo, slug, branch, ref_prefix=push_branch.PUSH_REF_PREFIX
    ).target_sha


async def checked_tip(
    core: Core,
    config: Config,
    wake: Any,
    task_id: str,
    repo: RepoConfig,
    branch: str,
    *,
    action: str,
) -> tuple[GitHubAuth, str]:
    """GitHub's login and the task branch's tip there, once the plan check
    (`approval.publish_gate`, `action`) passed at that tip; Refused when the
    login or the branch is missing or the check refuses. Its git runs under
    the repo's .git/config guard, as a push's does."""
    auth = github_auth(config)
    if auth is None:
        raise Refused(GITHUB_OFF)
    remote = await asyncio.to_thread(
        gitops.remote_auth, auth, config.settings.db_path.parent
    )
    with worktrees.guard_scope():
        try:
            worktrees.hold(repo, await worktrees.guard_git_config(core, repo, config))
            tip = await asyncio.to_thread(_tip, remote, repo, str(repo.github), branch)
        except worktrees.GitConfigRefused as exc:
            raise Refused(str(exc)[:600]) from None
        except (WorktreeError, ValueError, OSError) as exc:
            raise Refused(
                f"GitHub's {branch} could not be read ({str(exc)[:200]})"
            ) from None
        if tip is None:
            raise Refused(f"{branch} is not on GitHub yet: call push_branch first")
        why = await approval.publish_gate(
            core, wake, task_id, action=action, repo=repo, sha=tip
        )
    if why:
        raise Refused(why)
    return auth, tip


def _write_body(body: str) -> Path:
    with tempfile.NamedTemporaryFile(
        "w", suffix=".md", prefix="sb-pr-", delete=False, encoding="utf-8"
    ) as f:
        f.write(body)
    return Path(f.name)


async def open_pr(
    core: Core,
    config: Config,
    runner: Runner,
    wake: Any,
    task_id: str,
    *,
    title: str,
    body: str,
    draft: bool = False,
) -> dict[str, Any]:
    """Open the task's one PR, its branch into the default branch, once the
    plan check passes at the branch's GitHub tip. `{"number", "url"}`;
    Refused when the task already has a PR (B-R28) or the branch is not
    pushed."""
    lock = _LOCKS.setdefault(core, {}).setdefault(task_id, asyncio.Lock())
    async with lock:
        c = open_task(core, task_id)
        if c.pr_number is not None:
            raise Refused(
                f"this task continues PR #{c.pr_number} ({c.pr_url or 'adopted'}): "
                "no second PR; finish with that PR"
            )
        repo = _repo(config, core, task_id)
        branch, slug = str(c.branch), str(repo.github)
        auth, tip = await checked_tip(
            core, config, wake, task_id, repo, branch, action="open_pr"
        )
        path = await asyncio.to_thread(_write_body, body)
        try:
            # fullaccess fixes: a restart waits for it (core/restart.in_flight)
            with restart.in_flight(f"Core opening a PR from {branch}"):
                url = await github_pr.create_pr(
                    auth, slug=slug, base=repo.default_branch, head=branch,
                    title=title, body_file=path, draft=draft, runner=runner,
                )  # fmt: skip
            # end fullaccess fixes
        except GitHubError as exc:
            found = await push_branch.open_pr(auth, repo, branch, runner)
            if found is None:
                raise Refused(
                    f"no PR opened: GitHub refused it ({str(exc)[:300]})"
                ) from None
            url = str(found["url"])
        finally:
            path.unlink(missing_ok=True)
        _, number = gh_reads.parse_pr_url(url)
        with core.tx():
            records.update_tx(core, task_id, pr_url=url, pr_number=number)
            core._event(
                "task", task_id, "compose.pr_opened", number=number, url=url,
                head_sha=tip, draft=draft,
            )  # fmt: skip
        return {"number": number, "url": url}
