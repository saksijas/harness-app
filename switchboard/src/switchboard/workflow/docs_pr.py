"""Open docs PR: Core turns a plan-mode task's plan into a draft pull request.

A plan-mode Planner is read-only (it cannot commit or open a PR); its design
is `<worktree>/.switchboard/plan.md`. On the operator's click Core, not the
agent:

1. reads the plan (`plan_ready.read_live`: no symlinks, 1 MiB cap);
2. fetches the default branch (`gitops.fetch_target`, the ls-remote SHA) and,
   when `sb/<task>-plan` is already on GitHub, that branch too (it must be a
   SHA Switchboard pushed: never force, never build on someone else's push);
3. scans the file, the PR title and the PR body with the secret-class scan
   (`exfil_scan.scan_published`): any finding refuses, nothing pushed;
4. commits the plan to `<docs_dir>/<YYYY-MM-DD>-<slug>.md` with git plumbing
   in a private index (the task's worktree and the clone's checkout are never
   touched), on top of the default branch or the branch's last push;
5. pushes that SHA (`gitops.push_sha`, explicit refspec, no force), journaled
   before the call and reconciled with ls-remote after a failure;
6. creates or adopts exactly one draft PR through the publish step's own
   listing (`publication.branch_prs`) and `github_pr.create_pr`; a PR that is
   closed, merged or someone else's refuses, and a `gh pr create` failure is
   reconciled by listing again, never by creating blindly.

A second click with a changed plan adds a commit to the same branch and PR;
an unchanged plan pushes nothing. Every effect is a `task.docs_pr_op` event
before it happens; the receipt is `task.docs_pr` (the task page's PR row).
`DocsPrRefused` is a plain refusal (the operator can fix it); `DocsPrFailed`
is GitHub or git failing (try again: the next click reconciles first)."""

import asyncio
import json
import logging
import os
import re
import tempfile
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from switchboard.config import RepoConfig
from switchboard.core import plan_ready, worktrees
from switchboard.core.github import GitHubError
from switchboard.core.models import Task
from switchboard.core.service import Core
from switchboard.workflow import exfil_scan, github_pr, gitops, publication

log = logging.getLogger(__name__)

SUPERPOWERS_DIR = "docs/superpowers/specs"
FALLBACK_DIR = "docs/plans"
SLUG_MAX = 60
TITLE_MAX = 200
OP_EVENT = "task.docs_pr_op"
RECEIPT_EVENT = "task.docs_pr"
AUTHOR = {
    "GIT_AUTHOR_NAME": "Switchboard",
    "GIT_AUTHOR_EMAIL": "switchboard@localhost",
    "GIT_COMMITTER_NAME": "Switchboard",
    "GIT_COMMITTER_EMAIL": "switchboard@localhost",
}
_TASK_ID = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_-]{0,99}$")
_HEADING = re.compile(r"^#[ \t]+(.+?)[ \t#]*$")
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")
_LOCKS: dict[str, asyncio.Lock] = {}


class DocsPrRefused(Exception):
    """A plain refusal: no github:, no plan, a scan finding, a foreign PR."""


class DocsPrFailed(Exception):
    """git or GitHub failed; clicking again reconciles before any effect."""


@dataclass(frozen=True)
class Commit:
    sha: str | None  # None: the plan is already there (nothing to push)
    parent: str


# --- pure helpers ----------------------------------------------------------------


def heading(text: str) -> str | None:
    """The plan's first `# ` heading (level 1), plain, or None."""
    fence = False
    for line in text.splitlines():
        if line.lstrip().startswith(("```", "~~~")):
            fence = not fence
            continue
        if fence:
            continue
        m = _HEADING.match(line)
        if m:
            got = _CONTROL.sub(" ", m.group(1)).strip()
            if got:
                return got[:TITLE_MAX]
    return None


def slugify(text: str) -> str:
    """ASCII, lowercase, `-`-separated, at most SLUG_MAX characters ('' when
    nothing is left)."""
    ascii_text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode()
    slug = re.sub(r"[^a-z0-9]+", "-", ascii_text.lower()).strip("-")
    return slug[:SLUG_MAX].rstrip("-")


def pr_title(text: str, task: Task) -> str:
    return heading(text) or _CONTROL.sub(" ", task.title).strip()[:TITLE_MAX] or "Plan"


def file_slug(text: str, task: Task) -> str:
    return slugify(heading(text) or "") or slugify(task.title) or "plan"


def branch_of(task_id: str) -> str:
    if not _TASK_ID.fullmatch(task_id):
        raise ValueError(f"unsafe task id {task_id!r}")
    return f"sb/{task_id}-plan"


def pr_body(task_id: str, path: str) -> str:
    """Core's own words, the task id and the path: no link, no agent text."""
    return (
        "Design doc from a Switchboard plan task.\n\n"
        f"- Task: `{task_id}`\n"
        f"- File: `{path}`\n\n"
        "The task's Planner wrote the plan (read-only); Switchboard committed "
        "it and opened this draft. Review it like any other change.\n"
    )


def commit_message(title: str, task_id: str) -> str:
    return f"docs: {title}\n\nDesign doc from Switchboard plan task {task_id}.\n"


# --- the journal (task events) ---------------------------------------------------


def last_receipt(core: Core, task_id: str) -> dict[str, Any] | None:
    row = core.conn.execute(
        "SELECT data_json FROM events WHERE subject_type = 'task'"
        " AND subject_id = ? AND kind = ? ORDER BY id DESC LIMIT 1",
        (task_id, RECEIPT_EVENT),
    ).fetchone()
    return json.loads(row["data_json"]) if row is not None else None


def _our_shas(core: Core, task_id: str) -> set[str]:
    """Every SHA Switchboard pushed or tried to push to the task's branch."""
    rows = core.conn.execute(
        "SELECT data_json FROM events WHERE subject_type = 'task'"
        " AND subject_id = ? AND kind IN (?, ?)",
        (task_id, OP_EVENT, RECEIPT_EVENT),
    ).fetchall()
    out = set()
    for row in rows:
        data = json.loads(row["data_json"])
        for key in ("sha", "head_sha"):
            if isinstance(data.get(key), str):
                out.add(data[key])
    return out


def _journal(core: Core, task_id: str, **data: Any) -> None:
    core.record_task_event(task_id, OP_EVENT, **data)


# --- git (blocking: call from a thread) ------------------------------------------


def docs_dir(repo: RepoConfig, base_sha: str) -> str:
    if repo.plan_docs_dir:
        return repo.plan_docs_dir
    code, out, _ = gitops._git_raw(
        repo, ["cat-file", "-t", f"{gitops._sha(base_sha)}:{SUPERPOWERS_DIR}"]
    )
    return SUPERPOWERS_DIR if code == 0 and out.strip() == "tree" else FALLBACK_DIR


def make_commit(
    repo: RepoConfig,
    state_dir: Path,
    task_id: str,
    *,
    parent: str,
    path: str,
    data: bytes,
    message: str,
    date: str,
) -> Commit:
    """A commit of `parent`'s tree with `path` set to `data`, built in a
    private index (no checkout, no worktree). `Commit.sha` None: `path`
    already holds `data` at `parent`."""
    parent = gitops._sha(parent)
    folder = publication.body_path(state_dir, f"docs-{task_id}").parent
    env = {
        **worktrees.NO_GLOBAL_GIT_CONFIG,
        **AUTHOR,
        "GIT_AUTHOR_DATE": date,
        "GIT_COMMITTER_DATE": date,
    }
    with tempfile.TemporaryDirectory(dir=folder) as tmp:
        blob_file = Path(tmp) / "plan.md"
        fd = os.open(blob_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        index = {"GIT_INDEX_FILE": str(Path(tmp) / "index")}

        def git(*args: str) -> str:
            return worktrees._run_git(
                repo.path,
                list(args),
                extra_env={**env, **index},
                timeout=gitops.T,
            )

        blob = git("hash-object", "-w", "--no-filters", str(blob_file))
        git("read-tree", f"{parent}^{{tree}}")
        git("update-index", "--add", "--cacheinfo", "100644", blob, path)
        tree = git("write-tree")
        if tree == git("rev-parse", f"{parent}^{{tree}}"):
            return Commit(None, parent)
        msg_file = Path(tmp) / "message"
        msg_file.write_text(message, encoding="utf-8")
        sha = git("commit-tree", tree, "-p", parent, "-F", str(msg_file))
    return Commit(gitops._sha(sha), parent)


# --- the click -------------------------------------------------------------------


async def open_docs_pr(engine: Any, task_id: str) -> dict[str, Any]:
    """Commit the task's plan and create or update its one draft PR; the
    receipt. Raises DocsPrRefused (plain) or DocsPrFailed."""
    lock = _LOCKS.setdefault(task_id, asyncio.Lock())
    async with lock:
        with worktrees.guard_scope():
            return await _open(engine, task_id)


async def _open(engine: Any, task_id: str) -> dict[str, Any]:
    core: Core = engine.core
    task = core.get_task(task_id)
    if not plan_ready.is_plan_task(task):
        raise DocsPrRefused("Only a manual task in plan mode has a docs PR.")
    repo = engine.config.repo(task.repo)
    slug = repo.github
    if slug is None:
        raise DocsPrRefused(
            f"Repo {repo.alias} has no github: in repos.yaml, so there is "
            "nowhere to open a docs PR. Add github: owner/name and try again."
        )
    if engine.github is None:
        raise DocsPrRefused(
            "GitHub is not connected (run `switchboard github login`), so no "
            "docs PR can be opened."
        )
    plan = await asyncio.to_thread(plan_ready.live_plan, task)
    if plan is None:
        raise DocsPrRefused(
            "There is no plan to publish: the task's worktree has no readable "
            ".switchboard/plan.md."
        )
    data = plan.text.encode("utf-8")
    branch = branch_of(task.id)
    base = repo.default_branch
    prior = last_receipt(core, task.id)
    title = (prior or {}).get("title") or pr_title(plan.text, task)
    try:
        worktrees.hold(
            repo, await worktrees.guard_git_config(core, repo, engine.config)
        )
        auth = await engine.remote_auth()
        fetched = await asyncio.to_thread(gitops.fetch_target, auth, repo, slug, base)
        path = (prior or {}).get("path")
        if not isinstance(path, str):
            folder = await asyncio.to_thread(docs_dir, repo, fetched.target_sha)
            day = core.clock().strftime("%Y-%m-%d")
            path = f"{folder}/{day}-{file_slug(plan.text, task)}.md"
        body_text = pr_body(task.id, path)
        # The pre-PR scan: the file, the title and the body (fail closed).
        scan = await asyncio.to_thread(
            exfil_scan.scan_published,
            [(path, plan.text), *publication.pr_texts(title, body_text)],
        )
        if scan.findings:
            raise DocsPrRefused(
                "The pre-PR scan found a possible secret or data leak: "
                f"{exfil_scan.summary(scan)}. Nothing was pushed; remove it "
                "from .switchboard/plan.md and try again."
            )
        remote = await asyncio.to_thread(gitops.ls_remote, auth, repo, slug, branch)
        if remote is not None:
            if remote not in _our_shas(core, task.id):
                raise DocsPrRefused(
                    f"The branch {branch} is on GitHub at {remote[:12]}, which "
                    "Switchboard did not push; nothing was force-pushed."
                )
            await asyncio.to_thread(gitops.fetch_target, auth, repo, slug, branch)
        parent = remote or fetched.target_sha
        commit = await asyncio.to_thread(
            make_commit,
            repo,
            engine.state_dir,
            task.id,
            parent=parent,
            path=path,
            data=data,
            message=commit_message(title, task.id),
            date=core.clock().strftime("%Y-%m-%dT%H:%M:%S+0000"),
        )
        head = commit.sha or parent
        if commit.sha is not None or remote is None:
            await _push(core, auth, repo, slug, task.id, branch, head)
        receipt = await _pr(engine, task.id, slug, branch, base, title, body_text)
    except (worktrees.WorktreeError, ValueError, OSError) as exc:
        log.warning("docs PR of %s: %s", task.id, exc)
        raise DocsPrFailed(f"git failed: {exc}"[:500]) from exc
    receipt.update(
        branch=branch,
        path=path,
        head_sha=head,
        title=title,
        plan_sha256=plan.sha256,
        committed=commit.sha is not None,
    )
    core.record_task_event(task.id, RECEIPT_EVENT, **receipt)
    return receipt


async def _push(
    core: Core,
    auth: Any,
    repo: RepoConfig,
    slug: str,
    task_id: str,
    branch: str,
    sha: str,
) -> None:
    _journal(core, task_id, phase="push", state="attempted", sha=sha, branch=branch)
    pushed = await asyncio.to_thread(gitops.push_sha, auth, repo, slug, sha, branch)
    if not pushed.ok:  # any non-zero push is uncertain: reconcile
        remote = await asyncio.to_thread(gitops.ls_remote, auth, repo, slug, branch)
        if remote != sha:
            _journal(core, task_id, phase="push", state="failed", sha=sha)
            raise DocsPrFailed(
                f"The push of {branch} did not succeed; nothing was force-pushed. "
                "Try again."
            )
    _journal(core, task_id, phase="push", state="succeeded", sha=sha)


async def _pr(
    engine: Any,
    task_id: str,
    slug: str,
    branch: str,
    base: str,
    title: str,
    body_text: str,
) -> dict[str, Any]:
    core: Core = engine.core
    try:
        login = await github_pr.gh_login(engine.github, runner=engine.gh_runner)
    except GitHubError as exc:
        raise DocsPrFailed(f"Could not read Switchboard's GitHub login: {exc}") from exc
    created = False
    for attempt in range(2):
        try:
            ours, everyone = await publication.branch_prs(
                engine.github,
                engine.gh_runner,
                slug=slug,
                branch=branch,
                base=base,
                login=login,
            )
        except GitHubError as exc:
            raise DocsPrFailed(f"Listing pull requests failed: {exc}") from exc
        mine = [p for p in ours if p.state == "OPEN"]
        if mine:
            pr = mine[0]
            return _receipt(pr, login, adopted=not created)
        blocking = [p for p in ours if p.state != "OPEN"]
        blocking += [p for p in everyone if p.author != login]
        if blocking:
            b = blocking[0]
            raise DocsPrRefused(
                f"A pull request for {branch} already exists ({b.url}, "
                f"{b.state.lower()}, by {b.author}); Switchboard opens exactly "
                "one PR per branch and will not open another."
            )
        if attempt == 1:
            break
        body_file = await asyncio.to_thread(
            publication.body_path, engine.state_dir, f"docs-{task_id}"
        )
        await asyncio.to_thread(publication._write_body, body_file, body_text)
        _journal(core, task_id, phase="pr", state="attempted", branch=branch)
        try:
            await github_pr.create_pr(
                engine.github,
                slug=slug,
                base=base,
                head=branch,
                title=title,
                body_file=body_file,
                draft=True,
                runner=engine.gh_runner,
                timeout=publication.CREATE_TIMEOUT,
            )
            created = True
        except GitHubError as exc:  # may exist: the next pass lists first
            log.warning("gh pr create for %s: %s", branch, exc)
            _journal(core, task_id, phase="pr", state="uncertain", branch=branch)
    raise DocsPrFailed(
        "The pull request could not be confirmed. Try again: Switchboard lists "
        "the branch's PRs before it creates one."
    )


def _receipt(pr: github_pr.PrInfo, login: str, *, adopted: bool) -> dict[str, Any]:
    return {
        "number": pr.number,
        "url": pr.url,
        "draft": pr.is_draft,
        "author": login,
        "adopted": adopted,
    }
