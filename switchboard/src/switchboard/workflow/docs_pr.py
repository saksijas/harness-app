"""Open docs PR: Core turns a plan-mode task's plan into a draft pull request.

A plan-mode Planner is read-only (it cannot commit or open a PR); its design
is `<worktree>/.switchboard/plan.md`. On the operator's click Core, not the
agent:

1. reads the plan (`plan_ready.read_live`: no symlinks, 1 MiB cap);
2. fetches the default branch (`gitops.fetch_target`, the ls-remote SHA) and,
   when `sb/<task>-plan` is already on GitHub, that branch too (it must be a
   SHA Switchboard pushed: never force, never build on someone else's push);
3. publishes only the plan the operator read (its sha256), and scans the
   file, the PR title and the PR body with the secret-class scan
   (`exfil_scan.scan_published`): a secret-class finding refuses, nothing
   pushed; a closed, merged or foreign PR of the branch refuses before any
   push;
4. commits the plan to `<docs_dir>/<YYYY-MM-DD>-<slug>.md` with git plumbing
   in a private index (the task's worktree and the clone's checkout are never
   touched), on top of the default branch or the branch's last push;
5. runs Deliver's commit scan (`exfil_scan.scan_candidate`) over what the
   push uploads: a secret refuses; every other finding of either scan (a
   high-entropy blob, a binary, an unscanned range) goes to the operator,
   as Deliver's exfil question does, who confirms exactly those findings
   (`allow_findings`) or nothing is pushed. A plan already on the default
   branch is refused;
   then pushes that SHA (`gitops.push_sha`, explicit refspec, no force), journaled
   before the call and reconciled with ls-remote after a failure;
6. creates or adopts exactly one draft PR through the publish step's own
   listing (`publication.branch_prs`) and `github_pr.create_pr`; a PR that is
   closed, merged or someone else's refuses, and a `gh pr create` failure is
   reconciled by listing again, never by creating blindly.

A second click with a changed plan adds a commit to the same branch and PR;
an unchanged plan pushes nothing. The file's path and the PR title are
recorded with the first push attempt and reused, so a retry after a failed
`gh pr create` (another day, a new heading) keeps one file. Clicks of a task
are serialised; anything unexpected is DocsPrFailed with a plain message.
Every effect is a `task.docs_pr_op` event before it happens; the
receipt is `task.docs_pr` (the task page's PR row).
`DocsPrRefused` is a plain refusal (the operator can fix it); `DocsPrFailed`
is GitHub or git failing (try again: the next click reconciles first)."""

import asyncio
import json
import logging
import os
import re
import tempfile
import unicodedata
from collections.abc import Callable  # 047 Task 6
from dataclasses import dataclass, field  # 047 Task 6: field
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


class DocsPrStale(DocsPrRefused):
    """The plan changed since the operator read it (publish only what they saw)."""


class DocsPrNeedsConfirm(DocsPrRefused):
    """The commit scan flagged non-secret findings: the operator confirms them
    (bound to `digest`) or nothing is pushed."""

    def __init__(self, message: str, *, findings: list[str], digest: str) -> None:
        super().__init__(message)
        self.findings = findings
        self.digest = digest


@dataclass(frozen=True)
class Commit:
    sha: str | None  # None: the plan is already there (nothing to push)
    parent: str


# 047 Task 6: one publish path for a plan task's plan and a jam's output
Subject = tuple[str, str]  # (events subject_type, subject_id)


@dataclass(frozen=True)
class Doc:
    """What `publish_doc` commits and opens a draft PR for. `subject` keys
    the journal (events), the lock and the PR body file; `path_for(base)`
    names the file when no earlier attempt did (`_remembered`); `data_for
    (base, path)` builds the file's bytes from the default branch (None:
    `text`); `receipt_extra` joins the receipt before `committed`."""

    subject: Subject
    repo: RepoConfig
    text: str
    sha256: str
    branch: str
    title: str
    body_for: Callable[[str], str]
    message: str
    path_for: Callable[[str], str]
    where: str  # where the operator fixes a scan finding, in the refusal
    data_for: Callable[[str, str], bytes] | None = None
    receipt_extra: dict[str, Any] = field(default_factory=dict)
    already: str = (
        "The plan is already on {base} at {path}; there is nothing to open a "
        "docs PR for."
    )


# end 047 Task 6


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


def last_receipt(
    core: Core, task_id: str, subject_type: str = "task"
) -> dict[str, Any] | None:
    row = core.conn.execute(
        "SELECT data_json FROM events WHERE subject_type = ?"
        " AND subject_id = ? AND kind = ? ORDER BY id DESC LIMIT 1",
        (subject_type, task_id, RECEIPT_EVENT),
    ).fetchone()
    return json.loads(row["data_json"]) if row is not None else None


def _our_shas(core: Core, task_id: str, subject_type: str = "task") -> set[str]:
    """Every SHA Switchboard pushed or tried to push to the subject's branch."""
    rows = core.conn.execute(
        "SELECT data_json FROM events WHERE subject_type = ?"
        " AND subject_id = ? AND kind IN (?, ?)",
        (subject_type, task_id, OP_EVENT, RECEIPT_EVENT),
    ).fetchall()
    out = set()
    for row in rows:
        data = json.loads(row["data_json"])
        for key in ("sha", "head_sha"):
            if isinstance(data.get(key), str):
                out.add(data[key])
    return out


def _journal(core: Core, subject: "Subject", **data: Any) -> None:
    core.record_event(subject[0], subject[1], OP_EVENT, **data)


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


def _remembered(core: Core, task_id: str, subject_type: str = "task") -> dict[str, Any]:
    """The path and title of the latest push attempt or receipt: a retry
    (after a failed `gh pr create`, on another day, with a new heading)
    keeps the one file and the one title."""
    rows = core.conn.execute(
        "SELECT data_json FROM events WHERE subject_type = ?"
        " AND subject_id = ? AND kind IN (?, ?) ORDER BY id DESC",
        (subject_type, task_id, OP_EVENT, RECEIPT_EVENT),
    ).fetchall()
    for row in rows:
        data = json.loads(row["data_json"])
        if isinstance(data.get("path"), str) and isinstance(data.get("title"), str):
            return {"path": data["path"], "title": data["title"]}
    return {}


def findings_digest(plan_sha256: str, findings: list[exfil_scan.Finding]) -> str:
    """What the operator's second confirm is bound to: this plan and exactly
    these (redacted) findings."""
    import hashlib

    lines = sorted(exfil_scan.display(f) for f in findings)
    data = "\0".join([plan_sha256, *lines])
    return hashlib.sha256(data.encode("utf-8", "surrogatepass")).hexdigest()


async def open_docs_pr(
    engine: Any,
    task_id: str,
    *,
    seen_sha256: str,
    allow_findings: str | None = None,
) -> dict[str, Any]:
    """Commit the task's plan and create or update its one draft PR; the
    receipt. `seen_sha256`: the plan the operator read (a mismatch is
    DocsPrStale). `allow_findings`: the digest of the commit scan's
    findings the operator confirmed. Raises DocsPrRefused, DocsPrStale,
    DocsPrNeedsConfirm or DocsPrFailed (anything unexpected included)."""
    lock = _LOCKS.setdefault(task_id, asyncio.Lock())
    async with lock:
        with worktrees.guard_scope():
            try:
                return await _open(engine, task_id, seen_sha256, allow_findings)
            except (DocsPrRefused, DocsPrFailed):
                raise
            except Exception as exc:  # git, gh, remote_auth, file IO
                log.exception("docs PR of %s failed", task_id)
                raise DocsPrFailed(
                    "Opening the docs PR failed (git or GitHub); nothing more was "
                    "done. Try again: Switchboard checks GitHub before any effect."
                ) from exc


# 047 Task 6
async def publish_locked(
    engine: Any, doc: Doc, allow_findings: str | None = None
) -> dict[str, Any]:
    """`publish_doc` serialised per subject, inside a guard scope, with
    anything unexpected as DocsPrFailed (as `open_docs_pr` does)."""
    lock = _LOCKS.setdefault(f"{doc.subject[0]}:{doc.subject[1]}", asyncio.Lock())
    async with lock:
        with worktrees.guard_scope():
            try:
                return await publish_doc(engine, doc, allow_findings)
            except (DocsPrRefused, DocsPrFailed):
                raise
            except Exception as exc:  # git, gh, remote_auth, file IO
                log.exception("docs PR of %s failed", doc.subject)
                raise DocsPrFailed(
                    "Opening the docs PR failed (git or GitHub); nothing more was "
                    "done. Try again: Switchboard checks GitHub before any effect."
                ) from exc


# end 047 Task 6


async def _open(
    engine: Any, task_id: str, seen_sha256: str, allow_findings: str | None
) -> dict[str, Any]:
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
    if plan.sha256 != seen_sha256:
        raise DocsPrStale(
            "The plan changed since you read it. Read the new version, then "
            "open the docs PR again."
        )
    known = _remembered(core, task.id)
    title = known.get("title") or pr_title(plan.text, task)
    day = core.clock().strftime("%Y-%m-%d")
    doc = Doc(
        subject=("task", task.id),
        repo=repo,
        text=plan.text,
        sha256=plan.sha256,
        branch=branch_of(task.id),
        title=title,
        body_for=lambda path: pr_body(task.id, path),
        message=commit_message(title, task.id),
        path_for=lambda base: (
            f"{docs_dir(repo, base)}/{day}-{file_slug(plan.text, task)}.md"
        ),
        where=".switchboard/plan.md",
        receipt_extra={"plan_sha256": plan.sha256},
    )
    return await publish_doc(engine, doc, allow_findings)


async def publish_doc(
    engine: Any, doc: Doc, allow_findings: str | None
) -> dict[str, Any]:
    """Fetch, scan, commit, push and create or adopt the one draft PR of
    `doc.branch` (the module docstring's steps 2 to 6); the receipt, also
    recorded as `RECEIPT_EVENT` on `doc.subject`. Callers hold the lock."""
    core: Core = engine.core
    repo, slug = doc.repo, doc.repo.github
    assert slug is not None
    st, sid = doc.subject
    branch = doc.branch
    base = repo.default_branch
    known = _remembered(core, sid, st)
    title = doc.title
    worktrees.hold(repo, await worktrees.guard_git_config(core, repo, engine.config))
    auth = await engine.remote_auth()
    fetched = await asyncio.to_thread(gitops.fetch_target, auth, repo, slug, base)
    path = known.get("path")
    if path is None:
        path = await asyncio.to_thread(doc.path_for, fetched.target_sha)
    body_text = doc.body_for(path)
    # The text scan over the file, the title and the body: a secret refuses
    # here; other findings join the commit scan's (operator confirm).
    scan = await asyncio.to_thread(
        exfil_scan.scan_published,
        [(path, doc.text), *publication.pr_texts(title, body_text)],
    )
    _refuse_secrets(scan.findings, doc.where)
    remote = await asyncio.to_thread(gitops.ls_remote, auth, repo, slug, branch)
    if remote is not None:
        if remote not in _our_shas(core, sid, st):
            raise DocsPrRefused(
                f"The branch {branch} is on GitHub at {remote[:12]}, which "
                "Switchboard did not push; nothing was force-pushed."
            )
        await asyncio.to_thread(gitops.fetch_target, auth, repo, slug, branch)
    # The subject's one docs PR: a closed or merged one (or someone else's)
    # refuses before anything is pushed to its branch.
    login = await _login(engine)
    await _prs(engine, slug, branch, base, login)
    parent = remote or fetched.target_sha
    data = (
        doc.text.encode("utf-8")
        if doc.data_for is None
        else await asyncio.to_thread(doc.data_for, parent, path)
    )
    commit = await asyncio.to_thread(
        make_commit,
        repo,
        engine.state_dir,
        sid,
        parent=parent,
        path=path,
        data=data,
        message=doc.message,
        date=core.clock().strftime("%Y-%m-%dT%H:%M:%S+0000"),
    )
    if commit.sha is None and remote is None:
        raise DocsPrRefused(doc.already.format(base=base, path=path))
    if commit.sha is not None:
        await _commit_scan(
            repo,
            parent,
            commit.sha,
            fetched.target_sha,
            doc.sha256,
            allow_findings,
            scan.findings,
        )
    head = commit.sha or parent
    if commit.sha is not None:
        await _push(core, auth, repo, slug, doc.subject, branch, head, path, title)
    receipt = await _pr(
        engine, doc.subject, slug, branch, base, title, body_text, login
    )
    receipt.update(
        branch=branch,
        path=path,
        head_sha=head,
        title=title,
        **doc.receipt_extra,
        committed=commit.sha is not None,
    )
    core.record_event(st, sid, RECEIPT_EVENT, **receipt)
    return receipt


async def _commit_scan(
    repo: RepoConfig,
    parent: str,
    head: str,
    target: str,
    plan_sha256: str,  # 047 Task 6: the published text's sha256
    allow_findings: str | None,
    published: list[exfil_scan.Finding],
) -> None:
    """Deliver's commit scan over what the push would upload, with the text
    scan's `published` findings. A secret-class finding refuses; any other
    (a high-entropy blob, a new host, a binary, an unscanned range) goes to
    the operator, as Deliver's exfil question does: DocsPrNeedsConfirm,
    unless they confirmed exactly these findings for this plan."""
    scan = await asyncio.to_thread(
        exfil_scan.scan_candidate, repo, parent, head, target=target
    )
    _refuse_secrets(scan.findings)
    found = [*published, *scan.findings]
    if not found:
        return
    digest = findings_digest(plan_sha256, found)
    if allow_findings == digest:
        return
    shown_list = sorted({exfil_scan.display(f) for f in found})[:20]
    raise DocsPrNeedsConfirm(
        "The pre-PR scan flagged the plan: "
        f"{'; '.join(shown_list)}. Nothing was pushed. Publish only if every "
        "finding is expected.",
        findings=shown_list,
        digest=digest,
    )


def _refuse_secrets(
    findings: list[exfil_scan.Finding], where: str = ".switchboard/plan.md"
) -> None:
    """A secret-class finding is never published: a plain refusal."""
    secrets = [f for f in findings if f.kind in exfil_scan.SECRET_KINDS]
    if secrets:
        shown = "; ".join(exfil_scan.display(f) for f in secrets[:5])
        raise DocsPrRefused(
            f"The pre-PR scan found a possible secret or data leak: {shown}. "
            f"Nothing was pushed; remove it from {where} and try again."
        )


async def _push(
    core: Core,
    auth: Any,
    repo: RepoConfig,
    slug: str,
    subject: Subject,
    branch: str,
    sha: str,
    path: str,
    title: str,
) -> None:
    _journal(
        core,
        subject,
        phase="push",
        state="attempted",
        sha=sha,
        branch=branch,
        path=path,
        title=title,
    )
    pushed = await asyncio.to_thread(gitops.push_sha, auth, repo, slug, sha, branch)
    if not pushed.ok:  # any non-zero push is uncertain: reconcile
        remote = await asyncio.to_thread(gitops.ls_remote, auth, repo, slug, branch)
        if remote != sha:
            _journal(core, subject, phase="push", state="failed", sha=sha)
            raise DocsPrFailed(
                f"The push of {branch} did not succeed; nothing was force-pushed. "
                "Try again."
            )
    _journal(core, subject, phase="push", state="succeeded", sha=sha)


async def _login(engine: Any) -> str:
    try:
        return await github_pr.gh_login(engine.github, runner=engine.gh_runner)
    except GitHubError as exc:
        raise DocsPrFailed(f"Could not read Switchboard's GitHub login: {exc}") from exc


async def _prs(
    engine: Any, slug: str, branch: str, base: str, login: str
) -> list[github_pr.PrInfo]:
    """Our open PRs of the branch; refuses when a PR of the branch is closed,
    merged or someone else's (a task gets one docs PR)."""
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
        return mine
    blocking = [p for p in ours if p.state != "OPEN"]
    blocking += [p for p in everyone if p.author != login]
    if blocking:
        b = blocking[0]
        raise DocsPrRefused(
            f"A task gets one docs PR, and {branch} already has one: {b.url} "
            f"({b.state.lower()}, by {b.author}). Nothing was pushed; Switchboard "
            "will not open another."
        )
    return []


async def _pr(
    engine: Any,
    subject: Subject,
    slug: str,
    branch: str,
    base: str,
    title: str,
    body_text: str,
    login: str,
) -> dict[str, Any]:
    core: Core = engine.core
    created = False
    for attempt in range(2):
        mine = await _prs(engine, slug, branch, base, login)
        if mine:
            return _receipt(mine[0], login, adopted=not created)
        if attempt == 1:
            break
        body_file = await asyncio.to_thread(
            publication.body_path, engine.state_dir, f"docs-{subject[1]}"
        )
        await asyncio.to_thread(publication._write_body, body_file, body_text)
        _journal(core, subject, phase="pr", state="attempted", branch=branch)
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
            _journal(core, subject, phase="pr", state="uncertain", branch=branch)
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
