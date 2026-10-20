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
- the operator's gate for agent and CI configuration (`gitops`' gated set,
  the paths Deliver asks about): any such path in the change is never
  pushed; the operator gets a notice instead (Core's own words) and the
  orchestrator a refusal;
- Deliver's pre-PR scan (`exfil_scan.scan_candidate`) over everything the
  push would upload: any finding refuses (there is no operator to allow a
  non-secret one here; Deliver's publish step asks instead).

One attempt, never a retry loop: a failed push is reconciled with ls-remote
(it may have landed); an auth failure says how to fix the login. Every push
is journaled (`task.push_branch_op` before, `task.branch_pushed` after:
task, source SHA, target, commit count) and posts one quiet Feed/Unread
notice ("Pushed N commits from <task> to <branch>"), naming the open PR of
that head when there is one.

Blocking git runs in threads; Core's SQLite stays on the event loop.
"""

import asyncio
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from switchboard import attention_store
from switchboard.attention import Event
from switchboard.config import Config, RepoConfig
from switchboard.core import persona_store, worktrees
from switchboard.core.github import GitHubAuth, GitHubError, Runner, github_auth
from switchboard.core.models import Task
from switchboard.core.service import Core
from switchboard.core.worktrees import WorktreeError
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
_LOCKS: dict[tuple[str, str], asyncio.Lock] = {}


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


def open_delivery_of(core: Core, branch: str) -> records.Workflow | None:
    """The open (not terminal) workflow whose branch is `branch`."""
    marks = ",".join("?" * len(records.TERMINAL))
    row = core.conn.execute(
        f"SELECT id FROM workflows WHERE branch = ? AND status NOT IN ({marks})"
        " ORDER BY created_at LIMIT 1",
        (branch, *records.TERMINAL),
    ).fetchone()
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


def measure(remote: GitHubAuth, repo: RepoConfig, task: Task, target: str) -> Measured:
    """The source SHA, GitHub's target and default branch (fetched), and the
    commits to push. Refused: not on its branch, not a fast-forward,
    nothing to push, too many commits. Blocking."""
    gitops.refuse_shallow(repo)
    slug = str(repo.github)
    own = f"{PREFIX}{task.id}"
    wt = Path(task.worktree or "")
    head_ref = gitops.head_branch(repo, wt)
    if head_ref != f"refs/heads/{own}":
        raise Refused(
            f"the worktree of task {task.id} is not on {own} "
            f"({'detached' if head_ref is None else head_ref[:120]}); its worker "
            f"checks out {own} first"
        )
    source = gitops._sha(
        gitops._read(repo, "rev-parse", "--verify", f"refs/heads/{own}^{{commit}}")
    )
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
    if agent or ci:
        return Checked(agent, ci, [])
    scan = exfil_scan.scan_candidate(
        repo, m.remote_sha or m.default_sha, m.source, target=m.default_sha
    )
    return Checked([], [], list(scan.findings))


# --- GitHub reads (async) ------------------------------------------------------------


async def protection_problem(
    auth: GitHubAuth, slug: str, target: str, exists: bool, runner: Runner
) -> str | None:
    """Why GitHub protects `target` (rulesets; branch protection when it
    exists), or None. A read that fails is a refusal (fail closed)."""
    try:
        rules = await github_pr.gh_json_strict(
            auth, ["api", f"repos/{slug}/rules/branches/{target}"], runner=runner
        )
        branch = None
        if exists:
            branch = await github_pr.gh_json_strict(
                auth, ["api", f"repos/{slug}/branches/{target}"], runner=runner
            )
    except GitHubError as exc:
        return (
            f"Switchboard could not read whether {target} is protected on GitHub "
            f"({exc}); nothing was pushed. Try again later, or check `switchboard "
            "github login`"
        )
    if not isinstance(rules, list) or (exists and not isinstance(branch, dict)):
        return f"GitHub's answer about {target}'s protection is unreadable; not pushed"
    kinds = sorted({str(r.get("type"))[:40] for r in rules if isinstance(r, dict)})
    if rules:
        return (
            f"{target} is protected on GitHub (ruleset: {', '.join(kinds) or 'rules'})"
            "; Switchboard never pushes to a protected branch"
        )
    if exists and isinstance(branch, dict) and branch.get("protected") is True:
        return (
            f"{target} is protected on GitHub (branch protection); Switchboard "
            "never pushes to a protected branch"
        )
    return None


async def open_pr(
    auth: GitHubAuth, repo: RepoConfig, target: str, runner: Runner
) -> dict[str, Any] | None:
    """The open PR whose head is `target` in this repo, or None (also when
    GitHub cannot be read: the push already happened)."""
    slug = str(repo.github)
    owner = slug.split("/", 1)[0].casefold()
    try:
        prs = await github_pr.list_prs(
            auth, slug=slug, head=target, base=repo.default_branch, runner=runner
        )
    except GitHubError:
        return None
    for p in sorted(prs, key=lambda p: p.number):
        if p.state == "OPEN" and (p.head_owner or owner).casefold() == owner:
            return {"number": p.number, "url": p.url}
    return None


# --- the push ------------------------------------------------------------------------


def _gate_notice(core: Core, task: Task, target: str, chk: Checked) -> None:
    """The operator's agent/CI configuration gate for a push it cannot ask
    about: an interrupting Core notice in Core's own words."""
    paths = [*chk.agent, *chk.ci]
    shown = ", ".join(paths[:SHOWN]) + (
        f" and {len(paths) - SHOWN} more" if len(paths) > SHOWN else ""
    )
    kinds = " and ".join(
        k for k, found in (("agent", chk.agent), ("CI", chk.ci)) if found
    )
    text = (
        f"Not pushed: task {task.id}'s commits for {target} change {kinds} "
        f"configuration ({shown}). Switchboard pushes that only with your "
        "approval: deliver it with Deliver (its publish step asks you), or push "
        "it yourself."
    )
    with core.tx():
        mid = notices.record_notice_tx(core, text)
    notices.post(core, mid)


def _pushed_notice(
    core: Core, task: Task, target: str, sha: str, n: int, pr: dict | None
) -> str:
    text = f"Pushed {_s(n, 'commit')} from {task.id} to {target}"
    if pr is not None:
        text += f" (PR #{pr['number']}: {pr['url']})"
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
    runner: Runner,
) -> dict[str, Any]:
    """Push `task`'s committed `sb/<task>` to `target_arg` (default: its own
    branch) when every check passes; the result. Raises Refused. The wake
    rule is the caller's."""
    if problem := task_problem(core, task):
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
    own = f"{PREFIX}{task.id}"
    target = check_target(target_arg or own, repo)
    if target != own and (wf := open_delivery_of(core, target)) is not None:
        raise Refused(
            f"{target} belongs to delivery {wf.task_id}, which is still open "
            f"({wf.status}); its publish step owns that branch"
        )
    lock = _LOCKS.setdefault((repo.alias, target), asyncio.Lock())
    async with lock:
        with worktrees.guard_scope():
            try:
                worktrees.hold(
                    repo, await worktrees.guard_git_config(core, repo, config)
                )
                return await _push(core, config, auth, repo, task, target, runner)
            except worktrees.GitConfigRefused as exc:
                raise Refused(f"not pushed: {exc}"[:600]) from None
            except (WorktreeError, ValueError) as exc:
                raise Refused(
                    f"not pushed: git could not read the branch or GitHub "
                    f"({str(exc)[:300]})"
                ) from None


async def _push(
    core: Core,
    config: Config,
    auth: GitHubAuth,
    repo: RepoConfig,
    task: Task,
    target: str,
    runner: Runner,
) -> dict[str, Any]:
    slug = str(repo.github)
    remote = await asyncio.to_thread(
        gitops.remote_auth, auth, config.settings.db_path.parent
    )
    m = await asyncio.to_thread(measure, remote, repo, task, target)
    exists = m.remote_sha is not None
    if why := await protection_problem(auth, slug, target, exists, runner):
        raise Refused(why)
    chk = await asyncio.to_thread(check_range, repo, m)
    if chk.agent or chk.ci:
        _gate_notice(core, task, target, chk)
        paths = [*chk.agent, *chk.ci]
        raise Refused(
            "not pushed: the commits change agent or CI configuration ("
            + ", ".join(paths[:SHOWN])
            + (f" and {len(paths) - SHOWN} more" if len(paths) > SHOWN else "")
            + "). Only the operator approves that: they got a notice. Deliver "
            "it with create_delivery (its publish step asks them) or leave it to "
            "them"
        )
    if chk.findings:
        secret = any(f.kind in exfil_scan.SECRET_KINDS for f in chk.findings)
        shown = "; ".join(exfil_scan.display(f) for f in chk.findings[:SHOWN])
        what = "a possible secret" if secret else "findings"
        raise Refused(
            f"not pushed: the pre-PR scan found {what} in what the push would "
            f"upload: {shown}. Remove it from the branch's history (amend or "
            "rebase; a later commit that deletes it still pushes it), then push "
            "again. Deliver asks the operator about non-secret findings"
        )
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
        "source_branch": f"{PREFIX}{task.id}",
        "target_branch": target,
        "sha": m.source,
        "commits": m.commits,
        "created": not exists,
        "uncommitted_ignored": m.dirty,
        "pr": pr,
    }
    core.record_task_event(
        task.id, PUSHED_EVENT, **facts, created=not exists, adopted=adopted,
        uncommitted_ignored=m.dirty, pr=pr["number"] if pr else None,
    )  # fmt: skip
    result["notice"] = _pushed_notice(core, task, target, m.source, m.commits, pr)
    if m.dirty:
        result["note"] = (
            f"{_s(m.dirty, 'uncommitted or untracked file')} in the worktree "
            f"{'was' if m.dirty == 1 else 'were'} not pushed (only commits travel)"
        )
    return result
