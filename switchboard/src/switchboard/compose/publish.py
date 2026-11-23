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
   outside `sb/*`, B-R27; direct mode: on any wake once the operator's
   message waived the plan; PR fix-ups: a fix-up's push to its watched
   PR's branch; on every wake the name Core gave the task from its Linear
   issue, `allowed_target`), not another open delivery's branch, a
   fast-forward, not protected on GitHub, the pre-PR scan (a secret or
   unread content refuses on every wake; any other finding refuses from a
   worker wake and is a warning on the operator's message);
3. `check_push` at exactly the measured SHA (B-R35): on a worker wake the
   plan check (`approval.publish_gate`; none for a PR fix-up's push to its
   PR's branch) first (F18), then ANSWER_FIRST when
   the push would ask the CI question while another question of the task is
   open (F13c); on the operator's message ANSWER_FIRST, then the audit row
   (`operator_ask.record_tx`, the exact stored message);
4. #90's CI question, one Allow/Deny per (task, target, SHA), on every wake
   (F1): the result is then `status: "asked"`, nothing pushed. Allow pushes
   that SHA through `push_allowed` (no second plan check: the tap is the
   operator's own act; the floor runs again).

`open_pr` opens the task's one PR from its branch's GitHub tip, after the
same plan check at that tip. 016 salvage: its body goes through
`plain_text.hygiene` first (internal phrasing in plain words).

031 Task 12 (F21): in an eval instance (`EvalInstance` for `--workflow b`
registers `CAPTURES[core]`), GitHub is the instance's `ComposeCapture`:
`push_composed` and `push_allowed` run `_push_captured`, every local check
of a live push in its order, with only the protection read, the push and
the PR lookup replaced by the capture; `checked_tip` reads the captured
head; `open_pr` records the PR request; `finish(pr)` verifies against it.
With no capture registered, nothing here changes.
"""

import asyncio
import hashlib  # 031 Task 12
import tempfile
import threading  # 031 Task 12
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
from switchboard.workflow import (
    exfil_scan,  # 031 Task 12
    github_pr,
    gitops,
    plain_text,  # 016 salvage
)
from switchboard.workflow import records as wrecords
from switchboard.workflow.pr_verify import PrCheck  # 031 Task 12

ANSWER_FIRST = "answer the open question first"
CLOSED = ("done", "cancelled")
_LOCKS: "weakref.WeakKeyDictionary[Core, dict[str, asyncio.Lock]]" = (
    weakref.WeakKeyDictionary()
)


# workspace Task 7
def publishing(core: Core, task_id: str) -> bool:
    """Core is pushing the task's branch (or a `<branch>-<name>` of it) or
    opening its PR right now: the dashboard's Take over waits for that."""
    pr = _LOCKS.get(core, {}).get(task_id)
    if pr is not None and pr.locked():
        return True
    try:
        branch = records.get(core, task_id).branch
    except NotFound:
        return False
    if not branch:
        return False
    mine = branch.casefold()
    # linear branch names: a stacked branch is sb/<task>-<name>, whatever the
    # task's branch is called (another task's `<name>-2` is not this one's)
    stacked = f"{push_branch.PREFIX}{task_id}-".casefold()
    return any(
        lock.locked() and (target == mine or target.startswith(stacked))
        for (_, target), lock in push_branch._LOCKS.get(core, {}).items()
    )


# end workspace Task 7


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
    target: str | None = None,  # PR fix-ups: the branch pushed to
) -> str | None:
    """`before_push` of a composed push: the plan and the open question, at
    exactly the measured SHA (see the module docstring, step 3). A refusal,
    or None. The harness wraps this seam (`ComposeWorld.on_before_push`)."""
    asked = operator_ask.asked(wake)
    if not asked and (
        why := await approval.publish_gate(
            core,
            wake,
            task_id,
            action="push_branch",
            repo=repo,
            sha=sha,
            branch=target,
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


# linear branch names
def allowed_target(c: records.ComposedTask, *, adopted: bool) -> str | None:
    """The one branch outside `sb/*` this task may be pushed to (push_branch's
    `allowed_target`), or None: its own branch, when that is the target the
    operator adopted and this push is theirs (`adopted`: B-R27, direct mode,
    a PR fix-up), or, on every wake, when it is the name Core itself gave the
    task from its Linear issue (no target was given, and the name has the
    shape `admit.issue_branch` makes). Never any other name."""
    from switchboard.compose import admit

    branch = str(c.branch)
    if branch.startswith(push_branch.PREFIX):
        return None
    named = c.target_json is None and bool(admit.ISSUE_BRANCH_RE.fullmatch(branch))
    return branch if adopted or named else None


# end linear branch names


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
    # direct mode: a waived task's adopted PR or branch is pushed from any
    # wake (the operator named it in the message that waived the plan); the
    # floor (default branch, protection, fast-forward, the scan) still holds
    adopted = operator or approval.is_waived(c)
    # end direct mode
    repo = _repo(config, core, task_id)
    # PR fix-ups: the watched PR's branch is the task's adopted target
    adopted = (
        adopted
        or approval.fixup_watch(core, c, action="push_branch", repo=repo, branch=target)
        is not None
    )
    # end PR fix-ups
    allowed = allowed_target(c, adopted=adopted)  # linear branch names

    async def before_push(sha: str, chk: push_branch.Checked) -> str | None:
        return await check_push(core, wake, task_id, repo, sha, chk, target=target)

    try:
        # 031 Task 12: an eval instance captures the push (F21)
        if (cap := capture_for(core)) is not None:
            got = await _push_captured(
                core, config, cap, core.get_task(task_id), target,
                operator=operator, source=core.get_task(agent_id),
                allowed_target=allowed, before_push=before_push,
            )  # fmt: skip
        else:
            got = await push_branch.push_task_branch(
                core, config, core.get_task(task_id), target, operator=operator,
                runner=runner, source=core.get_task(agent_id),
                allowed_target=allowed, before_push=before_push,
            )  # fmt: skip
        # end 031 Task 12
    except push_branch.Asked as exc:
        return {"status": "asked", "question": exc.ask_id, "message": str(exc)}
    # 055 Task 5: a push may be the builder's fixes (a conversation pass)
    from switchboard.review_gh import flow as review_flow

    await review_flow.advance(core, task_id)
    # end 055 Task 5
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
        allowed = allowed_target(c, adopted=True)  # linear branch names
        # 031 Task 12: an eval instance captures the push (F21)
        if (cap := capture_for(core)) is not None:
            return await _push_captured(
                core, config, cap, core.get_task(a.task_id), a.target,
                operator=True, source=core.get_task(str(a.source_task)),
                allowed_target=allowed, allow=allowing,
            )  # fmt: skip
        # end 031 Task 12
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
    # 031 Task 12: in an eval instance the tip is the captured head (F21)
    if (cap := capture_for(core)) is not None:
        return await _captured_tip(
            core, config, cap, wake, task_id, repo, branch, action=action
        )
    # end 031 Task 12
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
            core, wake, task_id, action=action, repo=repo, sha=tip, branch=branch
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


def pushed_by(core: Core, task_id: str, branch: str) -> bool:
    """`push_branch` pushed `branch` for this task (its `task.branch_pushed`)."""
    return any(
        e["kind"] == push_branch.PUSHED_EVENT and e.get("target") == branch
        for e in core.events_for("task", task_id)
    )


def _head_of(
    core: Core, c: records.ComposedTask, repo: RepoConfig, branch: str | None
) -> str:
    """open_pr's head: the task's branch, or an `sb/<task>-<name>` branch this
    task pushed (stacked PRs); never the default branch. Else Refused."""
    task_id, own = c.task_id, str(c.branch)
    head = (branch or "").strip() or own
    if head == own:
        return head
    if not head.startswith(f"{push_branch.PREFIX}{task_id}-"):
        raise Refused(
            f"no PR opened: task {task_id} opens PRs only from its branch {own} or "
            f"{push_branch.PREFIX}{task_id}-<name>, not {head[:80]!r}"
        )
    head = push_branch.check_target(head, repo)  # a plain name, never main
    if not pushed_by(core, task_id, head):
        raise Refused(
            f"no PR opened: task {task_id} has not pushed {head}; call push_branch "
            "with that target_branch first"
        )
    return head


def _base_of(
    stack: list[records.StackPr],
    repo: RepoConfig,
    head: str,
    base: str | None,
    *,
    tree: bool = False,  # 013: Core's plan tasks
) -> str:
    """open_pr's base: the default branch for the first PR, else the head of
    the stack's top PR (a linear stack, built bottom-up). Else Refused.
    013 (`tree`, Core's plan tasks only): the default branch or the head of
    any PR of the stack."""
    for p in stack:
        if p.head == head:
            raise Refused(
                f"no PR opened: {head} already has PR #{p.number} in the stack"
            )
    if len(stack) >= records.STACK_MAX:
        raise Refused(f"no PR opened: a stack holds at most {records.STACK_MAX} PRs")
    # 013: a plan task's PR is on its dependency's head, or the default branch
    if tree:
        want = (base or "").strip() or repo.default_branch
        if want != repo.default_branch and want not in {p.head for p in stack}:
            raise Refused(
                f"no PR opened: the base must be {repo.default_branch} or the head "
                f"of a PR of this task's stack, not {want[:80]!r}"
            )
        return want
    # end 013
    expected = stack[-1].head if stack else repo.default_branch
    want = (base or "").strip() or expected
    if want != expected:
        below = f"the head of PR #{stack[-1].number}" if stack else "the default branch"
        raise Refused(
            f"no PR opened: the base must be {expected} ({below}): the first PR "
            "targets the default branch and each next one the PR below it, not "
            f"{want[:80]!r}"
        )
    return want


def _stacked_on(
    remote: Any, repo: RepoConfig, slug: str, base: str, tip: str
) -> str | None:
    """None when `base`'s GitHub tip is an ancestor of `tip`; else why.
    Blocking."""
    under = _tip(remote, repo, slug, base)
    if under is None:
        return f"{base} is not on GitHub"
    if not gitops.is_ancestor(repo, under, tip):
        return f"{base} is at {under[:12]}, which {tip[:12]} does not contain"
    return None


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
    branch: str | None = None,  # stacked PRs
    base: str | None = None,  # stacked PRs
    tree: bool = False,  # 013: Core's plan tasks (see _base_of)
) -> dict[str, Any]:
    """Open the next PR of the task's stack: `branch` (the task's branch by
    default, or an `sb/<task>-<name>` branch it pushed) into `base` (the
    default branch for the first PR, then the head of the PR below), once
    the plan check passes at the head's GitHub tip. `{"number", "url",
    "position", "branch", "base"}`; Refused when the task continues an
    adopted PR (B-R28), the head is not pushed or already has a PR, the base
    is not the stack's top or the head is not on it."""
    body = plain_text.hygiene(body)  # 016 salvage
    lock = _LOCKS.setdefault(core, {}).setdefault(task_id, asyncio.Lock())
    async with lock:
        c = open_task(core, task_id)
        stack = records.pr_stack(core, task_id)
        if stack and not stack[0].recorded:  # adopted, or opened before 29
            raise Refused(
                f"this task continues PR #{c.pr_number} ({c.pr_url or 'adopted'}): "
                "no second PR; finish with that PR"
            )
        # 031 Task 12: a captured PR has no number; its URL is the record
        if capture_for(core) is not None and c.pr_url is not None:
            raise Refused(
                f"this task continues PR {c.pr_url}: no second PR; finish with that PR"
            )
        # end 031 Task 12
        repo = _repo(config, core, task_id)
        slug = str(repo.github)
        head = _head_of(core, c, repo, branch)
        want = _base_of(stack, repo, head, base, tree=tree)
        # stacked PRs: the eval capture records one PR per task
        if capture_for(core) is not None and (head != c.branch or stack):
            raise Refused("no PR opened: stacked PRs are not captured in an eval")
        auth, tip = await checked_tip(
            core, config, wake, task_id, repo, head, action="open_pr"
        )
        # 076 Task 3: only on a head a review passed; 013's plan tasks are
        # reviewed on GitHub after their PR opens (spec open question 1)
        from switchboard.compose import review_gate

        if (
            review_gate.on(repo)
            and not tree
            and (why := review_gate.refusal(core, task_id, head, tip))
        ):
            raise Refused(why)
        # end 076 Task 3
        if stack and not (tree and want == repo.default_branch):
            why = await _checked_stack(core, config, auth, repo, want, tip)
            if why:
                raise Refused(f"no PR opened: {head} is not stacked on {want}: {why}")
        # end stacked PRs
        # 031 Task 12: an eval instance records the PR request (F21)
        if (cap := capture_for(core)) is not None:
            return await _open_captured_pr(
                core, cap, repo, c, tip, title=title, body=body, draft=draft
            )
        # end 031 Task 12
        path = await asyncio.to_thread(_write_body, body)
        try:
            # fullaccess fixes: a restart waits for it (core/restart.in_flight)
            with restart.in_flight(f"Core opening a PR from {head}"):
                url = await github_pr.create_pr(
                    auth, slug=slug, base=want, head=head,
                    title=title, body_file=path, draft=draft, runner=runner,
                )  # fmt: skip
            # end fullaccess fixes
        except GitHubError as exc:
            found = await push_branch.open_pr(auth, repo, head, runner, base=want)
            if found is None:
                raise Refused(
                    f"no PR opened: GitHub refused it ({str(exc)[:300]})"
                ) from None
            url = str(found["url"])
        finally:
            path.unlink(missing_ok=True)
        _, number = gh_reads.parse_pr_url(url)
        with core.tx():
            row = records.add_pr_tx(
                core, task_id, head=head, base=want, number=number, url=url,
                head_sha=tip, draft=draft,
            )  # fmt: skip
            core._event(
                "task", task_id, "compose.pr_opened", number=number, url=url,
                head_sha=tip, draft=draft, position=row.position, head=head,
                base=want,
            )  # fmt: skip
        got: dict[str, Any] = {
            "number": number, "url": url, "position": row.position,
            "branch": head, "base": want,
        }  # fmt: skip
        # 052 Task 3: crew hears the PR is ready (fail open: a note only)
        from switchboard.core import crew_link

        if (link := crew_link.for_config(core, config)) is not None:
            from switchboard.review_gh import flow as review_flow  # 055 Task 5

            got["crew"] = await link.ready(
                task_id, number, slug, head, captain=not review_flow.on(config)
            )
        # end 052 Task 3
        return got


async def _checked_stack(
    core: Core,
    config: Config,
    auth: GitHubAuth,
    repo: RepoConfig,
    base: str,
    tip: str,
) -> str | None:
    """`_stacked_on` under the repo's .git/config guard, as `checked_tip`."""
    remote = await asyncio.to_thread(
        gitops.remote_auth, auth, config.settings.db_path.parent
    )
    with worktrees.guard_scope():
        try:
            worktrees.hold(repo, await worktrees.guard_git_config(core, repo, config))
            return await asyncio.to_thread(
                _stacked_on, remote, repo, str(repo.github), base, tip
            )
        except worktrees.GitConfigRefused as exc:
            raise Refused(str(exc)[:600]) from None
        except (WorktreeError, ValueError, OSError) as exc:
            return f"GitHub's {base} could not be read ({str(exc)[:200]})"


# 031 Task 12: the eval capture seam (F21; see the module docstring)
CAPTURE_URL = "eval-capture:{task}"


class ComposeCapture:
    """An eval instance's GitHub for its composed tasks: the head each push
    left on each (task, branch), and each task's PR request, written to
    `<capture_dir>/<task>/capture.json` (`evals.capture.write_composed`) at
    every change. The eval's mirror never moves, so a branch's captured head
    stands for its GitHub tip, and a PR's head follows its branch as on
    GitHub. Its writes are blocking (git bundle): call them in a thread."""

    def __init__(self, capture_dir: Path) -> None:
        self.capture_dir = capture_dir
        self._heads: dict[tuple[str, str], str] = {}
        self._pushes: dict[str, list[dict[str, Any]]] = {}
        self._prs: dict[str, dict[str, Any]] = {}
        self._targets: dict[str, tuple[str, str]] = {}  # task -> (base, target)
        self._seq = 0
        self._lock = threading.Lock()

    def head(self, task_id: str, branch: str) -> str | None:
        return self._heads.get((task_id, branch))

    def pr(self, task_id: str) -> dict[str, Any] | None:
        pr = self._prs.get(task_id)
        return dict(pr) if pr is not None else None

    def record_push(
        self,
        repo: RepoConfig,
        task_id: str,
        *,
        workflow_id: str,
        task_branch: str,
        branch: str,
        head: str,
        base: str,
        target: str,
        source_task: str,
        commits: int,
    ) -> dict[str, Any]:
        with self._lock:
            self._seq += 1
            self._heads[(task_id, branch)] = head
            self._targets.setdefault(task_id, (base, target))
            self._pushes.setdefault(task_id, []).append(
                {"seq": self._seq, "branch": branch, "head_sha": head,
                 "source_task": source_task, "commits": commits}
            )  # fmt: skip
            pr = self._prs.get(task_id)
            if pr is not None and pr["branch"] == branch:
                pr["head_sha"] = head
            return self._write(repo, task_id, workflow_id, task_branch)

    def record_pr(
        self,
        repo: RepoConfig,
        task_id: str,
        *,
        workflow_id: str,
        branch: str,
        title: str,
        body: str,
        draft: bool,
    ) -> dict[str, Any]:
        with self._lock:
            if task_id not in self._prs:
                self._prs[task_id] = {
                    "url": CAPTURE_URL.format(task=task_id),
                    "number": None,
                    "branch": branch,
                    "base": repo.default_branch,
                    "head_sha": self._heads[(task_id, branch)],
                    "title": title,
                    "body_sha256": hashlib.sha256(body.encode()).hexdigest(),
                    "draft": draft,
                }
                self._write(repo, task_id, workflow_id, branch)
            return dict(self._prs[task_id])

    def _write(
        self, repo: RepoConfig, task_id: str, workflow_id: str, task_branch: str
    ) -> dict[str, Any]:
        """capture.json: the task branch's head (else the last push's)."""
        from switchboard.evals import capture

        last = self._pushes[task_id][-1]
        head = self._heads.get((task_id, task_branch))
        branch = task_branch if head is not None else last["branch"]
        base, target = self._targets[task_id]
        return capture.write_composed(
            self.capture_dir, task_id, workflow_id=workflow_id, repo=repo,
            branch=branch, base_sha=base, head_sha=head or last["head_sha"],
            target_sha=target, pushes=list(self._pushes[task_id]),
            pr=self.pr(task_id),
        )  # fmt: skip


CAPTURES: "weakref.WeakKeyDictionary[Core, ComposeCapture]" = (
    weakref.WeakKeyDictionary()
)


def capture_for(core: Core) -> ComposeCapture | None:
    """The eval capture of this Core's instance; None (always, live)."""
    return CAPTURES.get(core)


def _captured_measure(
    remote: Any,
    repo: RepoConfig,
    task: Any,
    target: str,
    source: str,
    captured: str | None,
) -> push_branch.Measured:
    """`push_branch.measure`, the captured head standing for GitHub's target
    (the default branch is fetched from the mirror). Refused: not a
    fast-forward of the capture, nothing to push, too many commits.
    Blocking."""
    own = f"{push_branch.PREFIX}{task.id}"
    wt = Path(task.worktree or "")
    try:
        dirty: int | None = len(gitops.dirty_paths(repo, wt))
    except gitops.GitTimeout:
        dirty = None
    default_sha = gitops.fetch_target(
        remote, repo, str(repo.github), repo.default_branch
    ).target_sha
    nots = [captured] if captured else [default_sha]
    gitops.verify_objects(repo, source, "--not", *nots)
    if captured is not None and not gitops.is_ancestor(repo, captured, source):
        theirs = push_branch._count(repo, captured, [source])
        raise Refused(
            f"not a fast-forward: {target} in the eval capture is at "
            f"{captured[:12]} and has {push_branch._s(theirs, 'commit')} that "
            f"{own} lacks. Switchboard never force-pushes; the worker merges or "
            f"rebases onto {target} and commits, then push again"
        )
    commits = push_branch._count(repo, source, nots)
    if commits == 0:
        where = (
            f"{target} in the eval capture already has every commit of {own}"
            if captured
            else f"{own} has no commit that {repo.default_branch} lacks"
        )
        raise Refused(
            f"nothing to push: {where} (the worker commits first; uncommitted "
            "files are never pushed)"
        )
    if commits > push_branch.MAX_COMMITS:
        raise Refused(
            f"{commits} commits to push: more than the {push_branch.MAX_COMMITS} "
            "the pre-PR scan reads"
        )
    return push_branch.Measured(source, default_sha, captured, commits, dirty)


async def _push_captured(
    core: Core,
    config: Config,
    cap: ComposeCapture,
    task: Any,
    target_arg: str | None,
    *,
    operator: bool,
    source: Any,
    allowed_target: str | None,
    before_push: Any = None,
    allow: push_ci.Allowing | None = None,
) -> dict[str, Any]:
    """`push_branch.push_task_branch` for a composed task, into `cap`: the
    same checks in the same order (the agent's task and worktree, the
    target, not another open delivery's branch, under the per-(alias,
    target) lock and the .git/config guard: the tip, the Allow's SHA, a
    fast-forward of the captured head, the range and its scan, the floor,
    `before_push`, the CI question), then the capture written instead of
    the protection read, the push and the PR lookup. Refused, as live."""
    if problem := push_branch.task_problem(core, source):
        raise Refused(problem)
    try:
        repo = config.repo(task.repo)
    except KeyError:
        raise Refused(f"task {task.id}'s repo {task.repo} is not registered") from None
    if not repo.github:
        raise Refused(
            f"repo {repo.alias} has no github: slug in repos.yaml, so there is "
            "nowhere to push"
        )
    auth = github_auth(config)
    if auth is None:
        raise Refused(GITHUB_OFF)
    own = f"{push_branch.PREFIX}{task.id}"
    if allowed_target is not None and target_arg == allowed_target:
        if allowed_target.casefold() in {
            repo.default_branch.casefold(),
            *push_branch.NEVER,
        }:
            raise Refused(
                f"{allowed_target[:80]} is {repo.alias}'s default branch: never pushed"
            )
        try:
            target = gitops._branch(allowed_target)
        except ValueError:
            raise Refused(f"{allowed_target[:80]!r} is not a branch name") from None
    else:
        target = push_branch.check_target(target_arg or own, repo)
    branch = records.get(core, task.id).branch
    if not operator and target != branch and not target.startswith(f"{own}-"):
        raise Refused(
            f"not pushed: from this wake push_branch pushes task {task.id}'s "
            f"agents only to its branch {branch} or {own}-<name>, not {target}"
        )
    if (
        target != own
        and (wf := push_branch.open_delivery_of(core, target, task.id)) is not None
    ):
        raise Refused(
            f"{target} belongs to delivery {wf.task_id}, which is still open "
            f"({wf.status}); its publish step owns that branch"
        )
    locks = push_branch._LOCKS.setdefault(core, {})
    lock = locks.setdefault((repo.alias, target.casefold()), asyncio.Lock())
    async with lock:
        with worktrees.guard_scope(), restart.in_flight(f"Core pushing {target}"):
            try:
                worktrees.hold(
                    repo, await worktrees.guard_git_config(core, repo, config)
                )
                return await _capture_push(
                    core, config, cap, auth, repo, task, target, operator,
                    source, before_push, allow,
                )  # fmt: skip
            except worktrees.GitConfigRefused as exc:
                raise Refused(f"not pushed: {exc}"[:600]) from None
            except (WorktreeError, ValueError) as exc:
                raise Refused(
                    f"not pushed: git could not read the branch or the eval "
                    f"mirror ({str(exc)[:300]})"
                ) from None


async def _capture_push(
    core: Core,
    config: Config,
    cap: ComposeCapture,
    auth: GitHubAuth,
    repo: RepoConfig,
    task: Any,
    target: str,
    operator: bool,
    src: Any,
    before_push: Any,
    allow: push_ci.Allowing | None,
) -> dict[str, Any]:
    """`push_branch._push`'s checks, in its order; the capture last."""
    remote = await asyncio.to_thread(
        gitops.remote_auth, auth, config.settings.db_path.parent
    )
    sha = await asyncio.to_thread(push_branch.source_of, repo, src)
    if allow is not None:
        if sha != allow.sha:  # the agent committed past the Allow
            reason = f"superseded by {sha[:12]}"
            await push_ci.close_if_open(core, allow.ask_id, reason)
            raise Refused(
                f"not pushed: {push_branch.PREFIX}{src.id} moved on to "
                f"{sha[:12]} after commit {allow.sha[:12]} was asked about, so "
                f"that question closed ({reason}). A push of the new commit "
                "asks again"
            )
        await push_ci.check_open(core, allow)
    m = await asyncio.to_thread(
        _captured_measure, remote, repo, src, target, sha, cap.head(task.id, target)
    )
    if allow is None:
        await push_ci.supersede_for(core, task.id, target, m.source, src.id)
    # no protection read: nothing is protected in the capture
    # 031 Task 14 (ruling R7): an adopted PR's configuration from main's side
    adopted_branch = push_branch.adopted_target(core, task, target, src)
    chk = await asyncio.to_thread(
        push_branch.check_range, repo, m, adopted=adopted_branch
    )
    hard = [f for f in chk.findings if push_branch.blocking(f)]
    if hard:  # the floor: never captured, whoever asks
        shown = "; ".join(exfil_scan.display(f) for f in hard[: push_branch.SHOWN])
        raise Refused(
            "not pushed: the pre-PR scan found a possible secret (or content it "
            f"could not read) in what the push would upload: {shown}. Remove it "
            "from the branch's history (amend or rebase; a later commit that "
            "deletes it still pushes it), then push again"
        )
    if not operator and chk.findings:
        shown = "; ".join(
            exfil_scan.display(f) for f in chk.findings[: push_branch.SHOWN]
        )
        raise Refused(
            f"not pushed: the pre-PR scan flagged what the push would upload: "
            f"{shown}. From this wake any finding refuses; the user's own "
            "message can push it (the findings are then listed in its notice)"
        )
    if before_push is not None and (why := await before_push(m.source, chk)):
        raise Refused(why)
    if chk.agent or chk.ci:
        push_branch._ci_gate(
            core, task, target, m.source, chk, False, allow, source_task=src.id
        )
    if allow is not None:
        await push_ci.record_allow(core, allow)
    config_paths = [*chk.agent, *chk.ci]
    findings = [exfil_scan.display(f) for f in chk.findings]
    facts = {
        "source_sha": m.source,
        "target": target,
        "commits": m.commits,
        "remote_before": m.remote_sha,
    }
    core.record_task_event(task.id, push_branch.OP_EVENT, state="attempted", **facts)
    c = records.get(core, task.id)
    start = await asyncio.to_thread(
        lambda: gitops._sha(gitops._read(repo, "merge-base", m.default_sha, m.source))
    )
    try:
        await asyncio.to_thread(
            cap.record_push, repo, task.id, workflow_id=str(c.workflow_id),
            task_branch=str(c.branch), branch=target, head=m.source, base=start,
            target=m.default_sha, source_task=src.id, commits=m.commits,
        )  # fmt: skip
    except (OSError, WorktreeError) as exc:  # as a failed push: one reason
        core.record_task_event(
            task.id, push_branch.OP_EVENT, state="failed", reason="capture_failed",
            **facts,
        )  # fmt: skip
        raise Refused(
            f"not pushed: the eval capture could not be written ({str(exc)[:200]})"
        ) from None
    pr = cap.pr(task.id) if target == c.branch else None
    shown_pr = {"number": None, "url": pr["url"]} if pr else None
    core.record_task_event(
        task.id, push_branch.PUSHED_EVENT, **facts, created=m.remote_sha is None,
        adopted=False, uncommitted_ignored=m.dirty, pr=None,
        config_paths=config_paths, findings=len(findings), captured=True,
    )  # fmt: skip
    result = {
        "task": task.id,
        "source_branch": f"{push_branch.PREFIX}{src.id}",
        "target_branch": target,
        "sha": m.source,
        "commits": m.commits,
        "created": m.remote_sha is None,
        "uncommitted_ignored": m.dirty,
        "pr": shown_pr,
        "config_paths": config_paths,
        "findings": findings,
        "captured": True,
    }
    result["notice"] = push_branch._pushed_notice(
        core, task, target, m.source, m.commits, None, config_paths, findings,
        source=src,
    )  # fmt: skip
    if m.dirty:
        result["note"] = (
            f"{push_branch._s(m.dirty, 'uncommitted or untracked file')} in the "
            f"worktree {'was' if m.dirty == 1 else 'were'} not pushed (only "
            "commits travel)"
        )
    return result


async def _captured_tip(
    core: Core,
    config: Config,
    cap: ComposeCapture,
    wake: Any,
    task_id: str,
    repo: RepoConfig,
    branch: str,
    *,
    action: str,
) -> tuple[GitHubAuth, str]:
    """`checked_tip` in an eval instance: the branch's captured head, once
    the plan check passed at it."""
    auth = github_auth(config)
    if auth is None:
        raise Refused(GITHUB_OFF)
    tip = cap.head(task_id, branch)
    if tip is None:
        raise Refused(f"{branch} is not captured yet: call push_branch first")
    with worktrees.guard_scope():
        try:
            worktrees.hold(repo, await worktrees.guard_git_config(core, repo, config))
        except worktrees.GitConfigRefused as exc:
            raise Refused(str(exc)[:600]) from None
        why = await approval.publish_gate(
            core, wake, task_id, action=action, repo=repo, sha=tip, branch=branch
        )
    if why:
        raise Refused(why)
    return auth, tip


async def _open_captured_pr(
    core: Core,
    cap: ComposeCapture,
    repo: RepoConfig,
    c: records.ComposedTask,
    tip: str,
    *,
    title: str,
    body: str,
    draft: bool,
) -> dict[str, Any]:
    """The PR request recorded in the capture (a second call gets the same
    PR, as GitHub's open one); `{"number": None, "url": "eval-capture:<task>"}`."""
    task_id, branch = c.task_id, str(c.branch)
    pr = await asyncio.to_thread(
        cap.record_pr, repo, task_id, workflow_id=str(c.workflow_id),
        branch=branch, title=title, body=body, draft=draft,
    )  # fmt: skip
    with core.tx():
        records.update_tx(core, task_id, pr_url=pr["url"], pr_number=None)
        core._event(
            "task", task_id, "compose.pr_opened", number=None, url=pr["url"],
            head_sha=tip, draft=pr["draft"], captured=True,
        )  # fmt: skip
    return {"number": None, "url": pr["url"]}


async def captured_pr(
    core: Core,
    config: Config,
    wake: Any,
    c: records.ComposedTask,
    pr_url: str,
) -> tuple[str, PrCheck]:
    """`finish(pr)`'s check in an eval instance (`compose/finish.py`): the
    URL is the task's captured PR, then the plan check at the branch's
    captured head (`checked_tip`), then `verify_pr`'s facts against the
    capture: on the task's branch, its head is that tip, not a draft.
    (tip, PrCheck); Refused before the plan check for another URL."""
    cap = capture_for(core)
    assert cap is not None
    task_id, branch = c.task_id, str(c.branch)
    pr = cap.pr(task_id)
    if pr is None or pr["url"] != pr_url:
        raise Refused(
            f"{pr_url[:200]!r} is not task {task_id}'s pull request in this eval "
            "(open_pr first)"
        )
    repo = _repo(config, core, task_id)
    _, tip = await checked_tip(
        core, config, wake, task_id, repo, branch, action="finish"
    )
    pr = cap.pr(task_id) or pr
    problem = None
    if pr["branch"] != branch:
        problem = f"the PR's head branch is {pr['branch']}, not {branch}"
    elif pr["head_sha"] != tip:
        problem = f"the PR's head is {pr['head_sha'][:12]}, not {tip[:12]}"
    elif pr["draft"]:
        problem = "the PR is a draft"
    return tip, PrCheck(problem is None, problem, None, tip)


# end 031 Task 12
