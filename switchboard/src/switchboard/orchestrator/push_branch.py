"""Core's work behind the orchestrator's `push_branch` tool.

Workers never hold GitHub credentials, so a manual task's worker cannot push.
When its work must reach GitHub outside Deliver, the orchestrator asks Core:
Core pushes the task's own branch `sb/<task>` (the committed HEAD of its
worktree; uncommitted and untracked files are ignored and counted) to an
`sb/*` branch with the operator's GitHub login, the way Deliver's publish
step does (`gitops.push_sha`: explicit SHA refspec, no force, Switchboard's
remote.gitconfig, the laptop .git/config guard). There is no operator tap:
Core pushes automatically when every check passes, and otherwise refuses
with a plain reason (`Refused`) and pushes nothing.

The checks, in order:
- the task: it exists, is a manual task (a delivery's publish step owns its
  branch), is open, its worktree is on disk and checked out on `sb/<task>`;
- the target: `sb/<name>` with a plain name, never main, master or the
  repo's default branch, and not the branch of a delivery that is still open;
- the range: the target on GitHub (ls-remote's SHA, fetched) must be an
  ancestor of the source (a fast-forward, never a force) or absent; the
  source has at least one commit the target lacks; at most
  `exfil_scan.MAX_COMMITS` commits (Deliver's scan cap);
- GitHub: the target is not protected (its rulesets, and branch protection
  when it exists); a read that fails refuses (fail closed);
- Deliver's pre-PR scan (`exfil_scan.scan_candidate`) over everything the
  push would upload. The floor, on every wake: a secret, or content the scan
  did not read (`unscanned`, `large_file`), refuses. Other findings refuse
  from a worker's event; on the operator's own message they are listed in
  the Feed notice after the push;
- the operator's gate for agent and CI configuration (`gitops`' gated set,
  the paths Deliver asks about), on every wake: one Allow/Deny question per
  (task, target, SHA) (`push_ci`); Allow pushes exactly that SHA, and only
  while it is still the branch's tip when the push lock is held (else nothing
  is pushed and the question closes as superseded); Deny pushes nothing.
  While it waits, a call refuses without asking again.

One attempt, never a retry loop: a failed push is reconciled with ls-remote
(it may have landed); an auth failure says how to fix the login. Every push
is journaled (`task.push_branch_op` before, `task.branch_pushed` after:
task, source SHA, target, commit count) and posts one quiet Feed/Unread
notice ("Pushed N commits from <task> to <branch>"), naming the open PR of
that head when there is one.

Blocking git runs in threads; Core's SQLite stays on the event loop.

031 Task 5: a composed task's push (compose/publish.py) passes `source`, the
agent whose committed `sb/<agent>` is pushed (F2: its task problem, its branch
measured; the worker-wake target is the task's branch or sb/<task>-<name>;
the task's own workflow does not own its branch), `allowed_target` (B-R27)
and `before_push`, Core's check of exactly the measured SHA after the scan
and before the CI question (B-R35, F18). Their defaults keep a manual push
as it was.
"""

import asyncio
import os
import re
import weakref
from collections.abc import Awaitable, Callable  # 031 Task 5
from dataclasses import dataclass, replace  # fullaccess: replace
from pathlib import Path
from typing import Any

from switchboard import attention_store
from switchboard.attention import Event
from switchboard.config import Config, RepoConfig
from switchboard.core import persona_store, restart, worktrees  # restart: fa fixes
from switchboard.core.github import GitHubAuth, GitHubError, Runner, github_auth
from switchboard.core.models import Task
from switchboard.core.service import Core
from switchboard.core.worktrees import WorktreeError
from switchboard.orchestrator import push_ci
from switchboard.orchestrator.repo_tools import GITHUB_OFF, Refused
from switchboard.prwatch import notices
from switchboard.workflow import exfil_scan, github_pr, gitops, records

PREFIX = "sb/"
NEVER = ("main", "master")
PUSH_REF_PREFIX = "refs/switchboard/push/"  # Core's copy of the target
OP_EVENT = "task.push_branch_op"
PUSHED_EVENT = "task.branch_pushed"
NOTICE_KIND = "branch.pushed"  # attention.UNREAD_KINDS
# A task the operator started: made in the dashboard or CLI, or by the
# orchestrator (a draft from a non-user wake starts only on the operator's
# own Start). Tasks Core makes itself (Scout, jobs) record no origin.
OPERATOR_ORIGINS = ("dashboard", "orchestrator", "telegram")
MAX_COMMITS = exfil_scan.MAX_COMMITS
SHOWN = 5
_NAME = re.compile(r"^sb/[A-Za-z0-9_][A-Za-z0-9._-]*(/[A-Za-z0-9_][A-Za-z0-9._-]*)*$")
_AUTH = re.compile(
    r"(?i)authentication failed|invalid username or password|bad credentials"
    r"|could not read (username|password)|terminal prompts disabled"
    r"|permission to \S+ denied|requested url returned error: 40[13]"
)
# Fast-forward-compatible ruleset rules: a push that is neither a force nor a
# deletion satisfies them, so they do not make the target "protected" here.
FF_RULES = frozenset({"non_fast_forward", "deletion", "required_linear_history"})
_LOCKS: "weakref.WeakKeyDictionary[Core, dict[tuple[str, str], asyncio.Lock]]" = (
    weakref.WeakKeyDictionary()
)


# 031 Task 5
class Asked(Refused):
    """Refused because Core just asked the operator the CI question
    (`ask_id`); the text is the manual refusal's, unchanged."""

    def __init__(self, text: str, ask_id: str) -> None:
        super().__init__(text)
        self.ask_id = ask_id


# end 031 Task 5


def _s(n: int, word: str) -> str:
    return f"{n} {word}" if n == 1 else f"{n} {word}s"


# --- who may push --------------------------------------------------------------


def operator_started(core: Core, task: Task) -> bool:
    """A manual task the operator started (OPERATOR_ORIGINS) that has run."""
    if task.workflow != "manual" or task.origin not in OPERATOR_ORIGINS:
        return False
    if persona_store.is_scout_task(core, task):
        return False
    return bool(core.list_runs(task_id=task.id))


# --- the target ------------------------------------------------------------------


def check_target(name: str, repo: RepoConfig) -> str:
    """`name` when it is an sb/* branch Switchboard may push to, else Refused."""
    shown = name[:80]
    try:
        gitops._branch(name)
        plain = bool(_NAME.fullmatch(name))
    except ValueError:
        plain = False
    if not name.startswith(PREFIX) or not plain:
        raise Refused(
            f"{shown!r} is not a branch push_branch pushes to: targets are "
            "sb/<name> (letters, digits, . _ - and / between parts), never "
            "main or the default branch"
        )
    if name.casefold() in {repo.default_branch.casefold(), *NEVER}:
        raise Refused(f"{shown} is {repo.alias}'s default branch: never pushed")
    return name


def open_delivery_of(
    core: Core,
    branch: str,
    skip_task: str | None = None,  # 031 Task 5: a composed task's own (F2)
) -> records.Workflow | None:
    """The open (not terminal) workflow whose branch is `branch` (any case:
    a case-only difference is one file on a case-insensitive disk)."""
    marks = ",".join("?" * len(records.TERMINAL))
    # 031 Task 5: never `skip_task`'s own workflow
    row = core.conn.execute(
        "SELECT id FROM workflows WHERE lower(branch) = lower(?)"
        f" AND status NOT IN ({marks}) AND task_id IS NOT ?"
        " ORDER BY created_at LIMIT 1",
        (branch, *records.TERMINAL, skip_task),
    ).fetchone()
    # end 031 Task 5
    return records.get_workflow(core, row["id"]) if row else None


def task_problem(core: Core, task: Task) -> str | None:
    """Why `task`'s branch cannot be pushed by push_branch (Core's facts)."""
    if task.workflow != "manual" or records.workflow_for_task(core, task.id):
        return (
            f"task {task.id} is a delivery or review: its own publish step "
            "pushes its branch (push_branch is for manual tasks)"
        )
    if task.status in ("done", "cancelled"):
        return f"task {task.id} is {task.status}: its worktree is released"
    if not task.worktree or not os.path.isdir(task.worktree):
        return (
            f"task {task.id} has no worktree on disk (never started, or "
            "removed), so there is no committed work to push"
        )
    if task.branch != f"{PREFIX}{task.id}":
        return f"task {task.id} has no {PREFIX}{task.id} branch"
    return None


# --- git (blocking: call from a thread) --------------------------------------------


@dataclass(frozen=True)
class Measured:
    source: str
    default_sha: str
    remote_sha: str | None  # the target on GitHub; None: it does not exist
    commits: int
    dirty: int | None  # uncommitted + untracked paths (None: status timed out)


def _count(repo: RepoConfig, head: str, nots: list[str]) -> int:
    return int(gitops._read(repo, "rev-list", "--count", head, "--not", *nots))


def source_of(repo: RepoConfig, task: Task) -> str:
    """The tip of the task's `sb/<task>` (its worktree must be on it): the
    one SHA a push reads and pushes. Blocking. fullaccess: a delivery's
    stand-in task (`delivery_source`) carries its workflow's branch."""
    gitops.refuse_shallow(repo)
    own = task.branch or f"{PREFIX}{task.id}"  # fullaccess (a manual one: equal)
    head_ref = gitops.head_branch(repo, Path(task.worktree or ""))
    if head_ref != f"refs/heads/{own}":
        raise Refused(
            f"the worktree of task {task.id} is not on {own} "
            f"({'detached' if head_ref is None else head_ref[:120]}); its worker "
            f"checks out {own} first"
        )
    return gitops._sha(
        gitops._read(repo, "rev-parse", "--verify", f"refs/heads/{own}^{{commit}}")
    )


def measure(
    remote: GitHubAuth,
    repo: RepoConfig,
    task: Task,
    target: str,
    source: str,
) -> Measured:
    """GitHub's target and default branch (fetched), and the commits from
    `source` (`source_of`) to push. Refused: not a fast-forward, nothing to
    push, too many commits. Blocking."""
    slug = str(repo.github)
    own = f"{PREFIX}{task.id}"
    wt = Path(task.worktree or "")
    try:
        dirty: int | None = len(gitops.dirty_paths(repo, wt))
    except gitops.GitTimeout:
        dirty = None
    default_sha = gitops.fetch_target(
        remote, repo, slug, repo.default_branch
    ).target_sha
    remote_sha = gitops.ls_remote(remote, repo, slug, target)
    if remote_sha is not None:
        remote_sha = gitops.fetch_target(
            remote, repo, slug, target, ref_prefix=PUSH_REF_PREFIX
        ).target_sha
    nots = [remote_sha] if remote_sha else [default_sha]
    gitops.verify_objects(repo, source, "--not", *nots)
    if remote_sha is not None and not gitops.is_ancestor(repo, remote_sha, source):
        theirs = _count(repo, remote_sha, [source])
        raise Refused(
            f"not a fast-forward: {target} on GitHub is at {remote_sha[:12]} and "
            f"has {_s(theirs, 'commit')} that {own} lacks. Switchboard never "
            f"force-pushes; the worker merges or rebases onto {target} and "
            "commits, then push again"
        )
    commits = _count(repo, source, nots)
    if commits == 0:
        where = (
            f"{target} on GitHub already has every commit of {own}"
            if remote_sha
            else f"{own} has no commit that {repo.default_branch} lacks"
        )
        raise Refused(
            f"nothing to push: {where} (the worker commits first; uncommitted "
            "files are never pushed)"
        )
    if commits > MAX_COMMITS:
        raise Refused(
            f"{commits} commits to push: more than the {MAX_COMMITS} the pre-PR "
            "scan reads; deliver it with create_delivery instead"
        )
    return Measured(source, default_sha, remote_sha, commits, dirty)


@dataclass(frozen=True)
class Checked:
    agent: list[str]
    ci: list[str]
    findings: list[exfil_scan.Finding]


def check_range(repo: RepoConfig, m: Measured) -> Checked:
    """The gated agent/CI configuration paths of the change (Deliver's set,
    symlinks into it included) and the pre-PR scan's findings. Blocking."""
    if m.remote_sha:
        base = m.remote_sha
    else:
        base = gitops._sha(gitops._read(repo, "merge-base", m.default_sha, m.source))
    paths = gitops.delta_files(repo, base, m.source)
    agent, ci = gitops.config_paths_by_kind(repo, base, m.source, paths)
    scan = exfil_scan.scan_candidate(
        repo, m.remote_sha or m.default_sha, m.source, target=m.default_sha
    )
    return Checked(agent, ci, list(scan.findings))


def blocking(f: exfil_scan.Finding) -> bool:
    """A finding that refuses even the operator's own request: a secret, or
    content the scan did not read (an unreadable range, or a file too large
    to read): it cannot say there is no secret there."""
    return f.kind in exfil_scan.SECRET_KINDS or f.kind in ("unscanned", "large_file")


# --- GitHub reads (async) ------------------------------------------------------------


async def protection_problem(
    auth: GitHubAuth, slug: str, target: str, exists: bool, runner: Runner
) -> str | None:
    """Why GitHub protects `target` (rulesets; branch protection when it
    exists), or None. A read that fails is a refusal (fail closed), except
    GitHub's plan 403 for rulesets: a free-plan private repo has none, and
    branch protection is still read."""
    try:
        # rulesets plan fix
        rules = (await github_pr.branch_rules(auth, slug, target, runner=runner)).rules
        branch = None
        if exists:
            branch = await github_pr.gh_json_strict(
                auth, ["api", f"repos/{slug}/branches/{target}"], runner=runner
            )
    except GitHubError as exc:
        return (
            f"not pushed: Switchboard could not read whether {target} is protected "
            f"on GitHub ({exc}), and it does not push without knowing. To go "
            "on: check `switchboard github login` and that the login can read "
            "the repo's branches and rules, then ask again (or push it yourself)"
        )
    if not isinstance(rules, list) or (exists and not isinstance(branch, dict)):
        return (
            f"not pushed: GitHub's answer about {target}'s protection is "
            "unreadable. Ask again later, or push it yourself"
        )
    kinds = sorted({str(r.get("type"))[:40] for r in rules if isinstance(r, dict)})
    if any(not isinstance(r, dict) for r in rules):
        kinds.append("unreadable")
    if set(kinds) - FF_RULES:
        return (
            f"not pushed: {target} is protected on GitHub (ruleset: "
            f"{', '.join(sorted(set(kinds) - FF_RULES))}), and Switchboard never "
            "pushes to a protected branch. To go on: push to another sb/ branch "
            "and open a PR from it, or change the rule on GitHub, or push it "
            "yourself"
        )
    if exists and isinstance(branch, dict) and branch.get("protected") is True:
        return (
            f"not pushed: {target} is protected on GitHub (branch protection), "
            "and Switchboard never pushes to a protected branch. To go on: push "
            "to another sb/ branch and open a PR from it, or change the "
            "protection on GitHub, or push it yourself"
        )
    return None


async def open_pr(
    auth: GitHubAuth,
    repo: RepoConfig,
    target: str,
    runner: Runner,
    base: str | None = None,  # fullaccess fixes: a delivery's wf.base_ref
) -> dict[str, Any] | None:
    """The open PR whose head is `target` in this repo, or None (also when
    GitHub cannot be read: the push already happened)."""
    slug = str(repo.github)
    owner = slug.split("/", 1)[0].casefold()
    try:
        prs = await github_pr.list_prs(
            auth, slug=slug, head=target, base=base or repo.default_branch,
            runner=runner,
        )  # fmt: skip
    except GitHubError:
        return None
    for p in sorted(prs, key=lambda p: p.number):
        if p.state == "OPEN" and (p.head_owner or owner).casefold() == owner:
            return {"number": p.number, "url": p.url}
    return None


# fullaccess: a stuck delivery's branch and PR, on the operator's own
# message (the operator's amendment, 2026-10-22): Core pushes the delivery's
# committed build worktree to its own branch with every check above (scan,
# fast-forward, protection, the CI gate) and, asked to, opens its PR before
# the independent review passed; the PR body says so. The delivery itself
# goes on as it was (its questions stay the operator's).
DELIVERY_OPERATOR_ONLY = (
    "not pushed: task {task} is a delivery: its publish step pushes it, and "
    "only the operator's own message can have Core push it early"
)
UNREVIEWED = (
    "Opened by the Switchboard orchestrator on the operator's request while "
    "delivery {task} was stuck ({status}): the independent review has not "
    "passed. Review it yourself before merging."
)


def delivery_source(core: Core, task: Task) -> tuple[Task, records.Workflow] | None:
    """A stand-in for the delivery's build worktree (`worktree` the live
    build workspace, `branch` the workflow's), and its workflow; None when
    `task` is not a delivery."""
    wf = records.workflow_for_task(core, task.id)
    if wf is None or task.workflow == "manual" or wf.kind != "deliver":
        return None  # a stack review's workflow has no branch of its own
    build = [w for w in records.live_workspaces(core, task.id) if w.kind == "build"]
    path = build[-1].path if build else None
    return replace(task, worktree=path, branch=wf.branch), wf


def delivery_problem(task: Task) -> str | None:
    """`task_problem` for a delivery_source stand-in."""
    if task.status in ("done", "cancelled"):
        return f"task {task.id} is {task.status}: its worktree is released"
    if not task.worktree or not os.path.isdir(task.worktree):
        return (
            f"delivery {task.id} has no build worktree on disk (it has not "
            "built yet), so there is no committed work to push"
        )
    if not task.branch:
        return f"delivery {task.id} has no branch"
    return None


async def open_delivery_pr(
    core: Core,
    config: Config,
    task: Task,
    wf: records.Workflow,
    runner: Runner,
) -> dict[str, Any]:
    """The delivery's open PR from its branch (`opened` False), else one
    Core opens now (`opened` True), its body naming the missing review.
    Refused when GitHub refuses it."""
    import tempfile

    from switchboard.workflow.publication import pr_text_findings

    repo = config.repo(task.repo)
    auth = github_auth(config)
    if auth is None:
        raise Refused(GITHUB_OFF)
    branch = str(wf.branch)
    # fullaccess fixes: into the delivery's base, as its publish step would
    base = wf.base_ref or repo.default_branch
    found = await open_pr(auth, repo, branch, runner, base)
    if found is not None:
        return {**found, "opened": False}
    body = UNREVIEWED.format(task=task.id, status=wf.status)
    text = f"{task.title}\n\n{body}\n"
    # fullaccess fixes: publish's scan of the PR text (_scan_pr_text): any
    # finding refuses (no Allow question here; the operator can open it)
    scan = await asyncio.to_thread(pr_text_findings, task.title, text)
    if scan.findings:
        shown = "; ".join(exfil_scan.display(f) for f in scan.findings[:SHOWN])
        raise Refused(
            f"pushed, but no PR opened: the PR text scan flagged its title or "
            f"body ({shown}). Rename the task, or open the PR yourself"
        )
    # end fullaccess fixes
    with tempfile.NamedTemporaryFile(
        "w", suffix=".md", prefix="sb-pr-", delete=False, encoding="utf-8"
    ) as fh:
        fh.write(text)
        path = Path(fh.name)
    try:
        with restart.in_flight(f"Core opening a PR from {branch}"):  # fa fixes
            url = await github_pr.create_pr(
                auth, slug=str(repo.github), base=base, head=branch,
                title=task.title, body_file=path, draft=False, runner=runner,
            )  # fmt: skip
    except GitHubError as exc:
        again = await open_pr(auth, repo, branch, runner, base)
        if again is None:
            raise Refused(f"pushed, but no PR opened: {str(exc)[:300]}") from None
        return {**again, "opened": False}
    finally:
        path.unlink(missing_ok=True)
    number = int(url.rstrip("/").rsplit("/", 1)[-1])
    core.record_task_event(
        task.id, "task.pr_opened_unreviewed", number=number, url=url,
        workflow_status=wf.status,
    )  # fmt: skip
    return {"number": number, "url": url, "opened": True}


# end fullaccess


# --- the push ------------------------------------------------------------------------


def _shown(items: list[str]) -> str:
    more = f" and {len(items) - SHOWN} more" if len(items) > SHOWN else ""
    return "; ".join(items[:SHOWN]) + more


def _pushed_notice(
    core: Core,
    task: Task,
    target: str,
    sha: str,
    n: int,
    pr: dict | None,
    config_paths: list[str],
    findings: list[str],
    source: Task | None = None,  # 031 Task 5: a composed task's agent
) -> str:
    # 031 Task 5: named by the branch pushed (the agent's, for a composed task)
    text = f"Pushed {_s(n, 'commit')} from {(source or task).id} to {target}"
    # end 031 Task 5
    if pr is not None:
        text += f" (PR #{pr['number']}: {pr['url']})"
    if config_paths:
        shown = push_ci.shown_paths(config_paths)
        text += f". It changes agent or CI configuration (you allowed it): {shown}"
    if findings:
        text += f". The pre-PR scan flagged (not secrets): {_shown(findings)}"
    with core.tx():
        mid = core._record_message_tx("core_to_user", "web", text, kind="notice")
        attention_store.record_tx(
            core,
            Event(NOTICE_KIND, f"branch_pushed:{task.id}:{target}:{sha}", task.id,
                  core.clock()),
            message_id=mid,
        )  # fmt: skip
    notices.post(core, mid)
    return text


async def push_task_branch(
    core: Core,
    config: Config,
    task: Task,
    target_arg: str | None,
    *,
    operator: bool,
    runner: Runner,
    allow_ci: bool = False,
    allow: push_ci.Allowing | None = None,
    # 031 Task 5 (see the module docstring)
    source: Task | None = None,
    allowed_target: str | None = None,
    before_push: Callable[[str, "Checked"], Awaitable[str | None]] | None = None,
    # end 031 Task 5
    delivery: bool = False,  # fullaccess: `task` is a delivery_source stand-in
) -> dict[str, Any]:
    """Push `task`'s committed `sb/<task>` to `target_arg` (default: its own
    branch) when every check passes; the result. Raises Refused. The wake
    rule is the caller's; `operator`: this is the operator's own message
    (the thin floor: from any other wake only the task's own branch, and
    any finding refuses). Agent/CI configuration needs the operator's Allow
    for exactly this push (`push_ci`); `allow_ci` asserts one exists.
    `allow`: the operator's Allow, pushing exactly its SHA while that is the
    branch's tip (push_ci.AnswerRefused when it was answered or closed
    meanwhile)."""
    # 031 Task 5: F2, a composed task's agent is the source
    src = task if source is None else source
    # fullaccess: a stuck delivery's branch, on the operator's message only
    if delivery and not operator:
        raise Refused(DELIVERY_OPERATOR_ONLY.format(task=task.id))
    problem = delivery_problem(src) if delivery else task_problem(core, src)
    if problem:
        raise Refused(problem)
    # end fullaccess
    # end 031 Task 5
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
    own = f"{PREFIX}{task.id}"
    # fullaccess: a delivery's own branch (its workflow's, maybe an adopted
    # PR's) is the default target, and the one allowed outside sb/*
    if delivery:
        own = str(task.branch)
        allowed_target = own
        target_arg = target_arg or own
    # end fullaccess
    # 031 Task 5: B-R27, exactly the one adopted target outside sb/*; F2, a
    # composed task's worker wake pushes its branch or sb/<task>-<name>
    if allowed_target is not None and target_arg == allowed_target:
        if allowed_target.casefold() in {repo.default_branch.casefold(), *NEVER}:
            raise Refused(
                f"{allowed_target[:80]} is {repo.alias}'s default branch: "
                "never pushed"
            )
        try:
            target = gitops._branch(allowed_target)
        except ValueError:
            raise Refused(f"{allowed_target[:80]!r} is not a branch name") from None
    else:
        target = check_target(target_arg or own, repo)
    if source is not None:
        from switchboard.compose import records as compose_records

        branch = compose_records.get(core, task.id).branch
        if not operator and target != branch and not target.startswith(f"{own}-"):
            raise Refused(
                f"not pushed: from this wake push_branch pushes task {task.id}'s "
                f"agents only to its branch {branch} or {own}-<name>, not {target}"
            )
    elif not operator and target != own:
        # end 031 Task 5
        raise Refused(
            f"not pushed: from this wake push_branch pushes only to the task's "
            f"own branch {own}; another task's branch ({target}) needs the "
            "user's own message asking for it"
        )
    # 031 Task 5: a composed task's own workflow does not own its branch
    # fullaccess: nor does a delivery's own, pushed on the operator's ask
    skip = task.id if source is not None or delivery else None
    if target != own and (wf := open_delivery_of(core, target, skip)) is not None:
        # end 031 Task 5
        raise Refused(
            f"{target} belongs to delivery {wf.task_id}, which is still open "
            f"({wf.status}); its publish step owns that branch"
        )
    locks = _LOCKS.setdefault(core, {})
    lock = locks.setdefault((repo.alias, target.casefold()), asyncio.Lock())
    async with lock:
        # fullaccess fixes: a restart waits for the push (restart.in_flight)
        with worktrees.guard_scope(), restart.in_flight(f"Core pushing {target}"):
            try:
                worktrees.hold(
                    repo, await worktrees.guard_git_config(core, repo, config)
                )
                return await _push(
                    core, config, auth, repo, task, target, runner, operator,
                    allow_ci, allow,
                    source=source, before_push=before_push,  # 031 Task 5
                )  # fmt: skip
            except worktrees.GitConfigRefused as exc:
                raise Refused(f"not pushed: {exc}"[:600]) from None
            except (WorktreeError, ValueError) as exc:
                raise Refused(
                    f"not pushed: git could not read the branch or GitHub "
                    f"({str(exc)[:300]})"
                ) from None


def _ci_gate(
    core: Core,
    task: Task,
    target: str,
    sha: str,
    chk: Checked,
    allow_ci: bool,
    allow: push_ci.Allowing | None = None,
    source_task: str | None = None,  # 031 Task 5: the agent whose branch moves
) -> None:
    """Agent/CI configuration in the range: pass only with the operator's
    Allow for exactly this push (written, or `allow`, the one in progress,
    which _push writes right after); otherwise ask once (or say it waits,
    or that they denied it) and refuse."""
    if allow is not None and allow.sha == sha:
        return
    a = push_ci.latest_for(core, task.id, target, sha)
    if a is not None and a.status == "allowed":
        return
    paths = push_ci.shown_paths([*chk.agent, *chk.ci])
    if a is not None and a.status == "pending":
        raise Refused(
            f"waiting for the operator's answer on the CI files ({paths}) for "
            f"commit {sha[:12]} to {target}; nothing was pushed. Do not call "
            "again: Allow pushes it by itself"
        )
    if a is not None:
        raise Refused(
            f"the operator denied pushing commit {sha[:12]} to {target} (agent or "
            f"CI configuration: {paths}); nothing was pushed. A new commit asks "
            "again"
        )
    if allow_ci:
        raise Refused(
            "not pushed: allow_ci needs the operator's Allow for exactly this "
            f"push (commit {sha[:12]} to {target}), and there is none"
        )
    # 031 Task 5: `source_task` stored with the ask; raised as Asked (a Refused)
    asked = push_ci.ask(
        core, task.id, target, sha, chk.agent, chk.ci, source_task=source_task
    )
    raise Asked(
        f"not pushed yet: the commits change agent or CI configuration ({paths}), "
        f"which always needs the operator's answer. Core asked them ({asked.id}); "
        "Allow pushes exactly this commit by itself, Deny pushes nothing. Tell "
        "the user, and do not call again for this commit",
        asked.id,
    )
    # end 031 Task 5


async def _push(
    core: Core,
    config: Config,
    auth: GitHubAuth,
    repo: RepoConfig,
    task: Task,
    target: str,
    runner: Runner,
    operator: bool,
    allow_ci: bool,
    allow: push_ci.Allowing | None,
    # 031 Task 5
    *,
    source: Task | None = None,
    before_push: Callable[[str, Checked], Awaitable[str | None]] | None = None,
) -> dict[str, Any]:
    src = task if source is None else source
    agent_id = None if source is None else source.id  # `source` is a SHA below
    # end 031 Task 5
    slug = str(repo.github)
    remote = await asyncio.to_thread(
        gitops.remote_auth, auth, config.settings.db_path.parent
    )
    # The tip, read once inside the push lock: everything below pushes it.
    source = await asyncio.to_thread(source_of, repo, src)  # 031 Task 5: src
    if allow is not None:
        if source != allow.sha:  # the worker committed past the Allow
            reason = f"superseded by {source[:12]}"
            await push_ci.close_if_open(core, allow.ask_id, reason)
            raise Refused(
                # 031 Task 5: src
                f"not pushed: {PREFIX}{src.id} moved on to {source[:12]} after "
                f"commit {allow.sha[:12]} was asked about, so that question "
                f"closed ({reason}). A push of the new commit asks again"
            )
        # still open? The Allow is written below, once every check passed:
        # a refusal before the push leaves the question for another Allow.
        await push_ci.check_open(core, allow)
    # 031 Task 5: src
    m = await asyncio.to_thread(measure, remote, repo, src, target, source)
    if allow is None:  # the branch is at m.source: older questions are stale
        await push_ci.supersede_for(
            core, task.id, target, m.source, agent_id  # 031 Task 5
        )
    exists = m.remote_sha is not None
    if why := await protection_problem(auth, slug, target, exists, runner):
        raise Refused(why)
    chk = await asyncio.to_thread(check_range, repo, m)
    hard = [f for f in chk.findings if blocking(f)]
    if hard:  # the floor: never pushed, whoever asks
        shown = "; ".join(exfil_scan.display(f) for f in hard[:SHOWN])
        raise Refused(
            "not pushed: the pre-PR scan found a possible secret (or content it "
            f"could not read) in what the push would upload: {shown}. Remove it "
            "from the branch's history (amend or rebase; a later commit that "
            "deletes it still pushes it), then push again"
        )
    if not operator and chk.findings:
        shown = "; ".join(exfil_scan.display(f) for f in chk.findings[:SHOWN])
        raise Refused(
            f"not pushed: the pre-PR scan flagged what the push would upload: "
            f"{shown}. From this wake any finding refuses; the user's own "
            "message can push it (the findings are then listed in its notice)"
        )
    # 031 Task 5: the caller's check of exactly this SHA, before any question
    if before_push is not None and (why := await before_push(m.source, chk)):
        raise Refused(why)
    if chk.agent or chk.ci:
        _ci_gate(
            core, task, target, m.source, chk, allow_ci, allow,
            source_task=agent_id,
        )  # fmt: skip
    # end 031 Task 5
    if allow is not None:  # every check passed: the Allow, then the push
        await push_ci.record_allow(core, allow)
    config_paths = [*chk.agent, *chk.ci]
    findings = [exfil_scan.display(f) for f in chk.findings]
    facts = {
        "source_sha": m.source,
        "target": target,
        "commits": m.commits,
        "remote_before": m.remote_sha,
    }
    core.record_task_event(task.id, OP_EVENT, state="attempted", **facts)
    pushed = await asyncio.to_thread(
        gitops.push_sha, remote, repo, slug, m.source, target
    )
    adopted = False
    if not pushed.ok:  # uncertain: it may have landed (reconcile, no retry)
        try:
            now = await asyncio.to_thread(gitops.ls_remote, remote, repo, slug, target)
        except (WorktreeError, ValueError):
            now = None
        if now != m.source:
            auth_failed = bool(_AUTH.search(pushed.detail))
            core.record_task_event(
                task.id, OP_EVENT, state="failed",
                reason="auth" if auth_failed else "push_failed", **facts,
            )  # fmt: skip
            if auth_failed:
                raise Refused(
                    "not pushed: GitHub rejected Switchboard's login for the push. "
                    "Switchboard will not retry. Fix: the operator runs "
                    "`switchboard github login`, then ask again"
                )
            raise Refused(
                f"not pushed: git push to {target} failed; nothing was "
                "force-pushed and Switchboard will not retry. Try again later"
            )
        adopted = True
    pr = await open_pr(auth, repo, target, runner)
    result = {
        "task": task.id,
        "source_branch": f"{PREFIX}{src.id}",  # 031 Task 5
        "target_branch": target,
        "sha": m.source,
        "commits": m.commits,
        "created": not exists,
        "uncommitted_ignored": m.dirty,
        "pr": pr,
        "config_paths": config_paths,
        "findings": findings,
    }
    core.record_task_event(
        task.id, PUSHED_EVENT, **facts, created=not exists, adopted=adopted,
        uncommitted_ignored=m.dirty, pr=pr["number"] if pr else None,
        config_paths=config_paths, findings=len(findings),
    )  # fmt: skip
    result["notice"] = _pushed_notice(
        core, task, target, m.source, m.commits, pr, config_paths, findings,
        source=src,  # 031 Task 5
    )  # fmt: skip
    if m.dirty:
        result["note"] = (
            f"{_s(m.dirty, 'uncommitted or untracked file')} in the worktree "
            f"{'was' if m.dirty == 1 else 'were'} not pushed (only commits travel)"
        )
    return result
