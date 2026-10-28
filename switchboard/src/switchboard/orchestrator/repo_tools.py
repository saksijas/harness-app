"""Core's work behind the orchestrator's repo tools (`sync_repo`, `github_read`).

The orchestrator reads untrusted text, so it has no shell and no GitHub of its
own (the Rule of Two, security/rule_of_two.py). These are closed calls Core
makes for it, on Switchboard's own git and gh paths:

- `sync_clone`: fetch a registered repo's default branch from GitHub through
  the delivery fetch path (`gitops.fetch_target`: ls-remote's SHA, Switchboard's
  remote.gitconfig and credential helper, never the clone's own remotes), into
  Core's own `refs/switchboard/sync/<branch>`, then fast-forward the clone's
  local default branch to it. Never a force, a merge commit or a reset; a task's
  worktree is never touched. Refused (`Refused`, a plain message): an unknown
  alias, no GitHub slug, GitHub off, the branch checked out in another
  worktree, uncommitted changes to tracked files, a diverged branch.
- `read_github`: a PR or issue of a registered repo's slug, read through the PR
  watcher's allowlisted `gh` reads (`prwatch.gh_reads`) and the issues API
  (`github_issues.api.IssuesApi`); everything GitHub's users wrote comes back
  inside one fence, capped.

Blocking where it says so (git): call those from a thread.
"""

import contextlib  # orchestrator first
import re
from pathlib import Path
from typing import Any

from switchboard.config import Config, RepoConfig
from switchboard.core.github import Runner, github_auth, run_cmd
from switchboard.core.worktrees import WorktreeError
from switchboard.github_issues.api import IssuesApi
from switchboard.prwatch import gh_reads
from switchboard.prwatch.gh_reads import RateLimited, ReadError
from switchboard.workflow import gitops
from switchboard.workflow.prompting import fence

SUBJECTS_SHOWN = 20
SUBJECT_CAP = 200
SUBJECTS_LABEL = "commit_subjects_untrusted"
GITHUB_LABEL = "github_untrusted"
REF_MAX = 300
TOTAL_CAP = 20_000  # the fenced text, before the fence's own lines
TITLE_CAP = 300
BODY_CAP = 4_000  # an issue's body
COMMENTS_SHOWN = 8
COMMENT_CAP = 1_500
FILES_SHOWN = 50
CHECKS_SHOWN = 20
LIST_SHOWN = 10  # labels, assignees

_NAME = r"[A-Za-z0-9_.-]{1,100}"
_URL = re.compile(
    rf"^https://github\.com/({_NAME}/{_NAME})/(pull|issues)/([0-9]{{1,9}})(?:[/?#].*)?$"
)
_SHORT = re.compile(rf"^({_NAME}(?:/{_NAME})?)#([0-9]{{1,9}})$")
GITHUB_OFF = (
    "GitHub is off in this daemon (gh_config_dir is not set). Fix: switchboard "
    "github login, then restart Switchboard"
)


class Refused(Exception):
    """A plain refusal the orchestrator relays to the user as it is."""


def _repo(config: Config, alias: str) -> RepoConfig:
    try:
        return config.repo(alias)
    except KeyError:
        raise Refused(
            f"unknown repo {alias[:60]!r}: not a registered alias (the status "
            "snapshot's repos lists them)"
        ) from None


def _line(text: str, cap: int) -> str:
    return " ".join(text.split())[:cap]


# --- sync_repo ---------------------------------------------------------------


def _local_sha(repo: RepoConfig, ref: str) -> str | None:
    code, out, _ = gitops._git_raw(
        repo, ["rev-parse", "-q", "--verify", f"{ref}^{{commit}}"]
    )
    sha = out.strip()
    return sha if code == 0 and gitops.HEX40.fullmatch(sha) else None


def _holders(repo: RepoConfig, ref: str) -> list[str]:
    """The worktrees (main checkout included) that have `ref` checked out."""
    code, out, err = gitops._git_raw(repo, ["worktree", "list", "--porcelain"])
    if code != 0:
        raise WorktreeError(err.strip()[:300] or "git worktree list failed")
    held = []
    for block in out.split("\n\n"):
        lines = block.splitlines()
        if lines and f"branch {ref}" in lines:
            held.append(lines[0].removeprefix("worktree "))
    return held


def _same_path(a: str, b: Path) -> bool:
    try:
        return Path(a).resolve() == b.resolve()
    except (OSError, ValueError):
        return False


def _tracked_changes(repo: RepoConfig) -> int:
    """Staged or unstaged changes to tracked files in the main checkout. An
    untracked file is not counted: git's own fast-forward refuses to overwrite
    one, and that refusal comes back as an error."""
    code, out, err = gitops._git_raw(
        repo, ["status", "--porcelain=v1", "-z", "--untracked-files=no"]
    )
    if code != 0:
        raise WorktreeError(err.strip()[:300] or "git status failed")
    return sum(1 for rec in out.split("\0") if len(rec) > 3)


def sync_clone(config: Config, alias: str) -> dict[str, Any]:
    """Fast-forward `alias`'s local default branch to GitHub's. Blocking."""
    repo = _repo(config, alias)
    if not repo.github:
        raise Refused(
            f"repo {repo.alias} has no github: slug in repos.yaml, so Switchboard "
            "cannot fetch it"
        )
    auth = github_auth(config)
    if auth is None:
        raise Refused(GITHUB_OFF)
    branch = repo.default_branch
    ref = f"refs/heads/{gitops._branch(branch)}"
    gitops.refuse_shallow(repo)
    old = _local_sha(repo, ref)
    if old is None:
        raise Refused(f"the clone of {repo.alias} has no local {branch} branch")
    holders = _holders(repo, ref)
    elsewhere = [h for h in holders if not _same_path(h, repo.path)]
    if elsewhere:
        raise Refused(
            f"{branch} is checked out in another worktree of {repo.alias}; "
            "Switchboard never touches a task's worktree. Switch that worktree to "
            "another branch, then sync again"
        )
    checked_out = bool(holders)
    if n := _tracked_changes(repo):
        raise Refused(
            f"the clone of {repo.alias} has uncommitted changes ({n} tracked "
            "file(s)); commit or stash them, then sync again"
        )
    remote = gitops.remote_auth(auth, config.settings.db_path.parent)
    fetched = gitops.fetch_target(
        remote, repo, repo.github, branch, ref_prefix=gitops.SYNC_REF_PREFIX
    )
    new = fetched.target_sha
    out: dict[str, Any] = {
        "repo": repo.alias,
        "branch": branch,
        "old_sha": old,
        "new_sha": new,
        "commits": 0,
        "fast_forwarded": False,
    }
    if new == old:
        return out
    if not gitops.is_ancestor(repo, old, new):
        ahead = gitops._read(repo, "rev-list", "--count", f"{new}..{old}")
        raise Refused(
            f"not a fast-forward: the local {branch} of {repo.alias} has {ahead} "
            f"commit(s) that GitHub's {branch} lacks. Switchboard never merges, "
            "resets or force-updates; move or push them yourself, then sync again"
        )
    count = int(gitops._read(repo, "rev-list", "--count", f"{old}..{new}"))
    raw = gitops._read(
        repo, "log", "--format=%s", "-n", str(SUBJECTS_SHOWN), f"{old}..{new}"
    )
    subjects = [_line(s, SUBJECT_CAP) for s in raw.splitlines()]
    if count > len(subjects):
        subjects.append(f"(+{count - len(subjects)} more)")
    if checked_out:
        # The main checkout is on the branch: git moves it and its files, and
        # refuses (nothing changed) if that is not a fast-forward.
        args = ["merge", "--ff-only", "--no-edit", "--no-stat", "-q", new]
    else:
        args = ["update-ref", "-m", "switchboard sync_repo", ref, new, old]
    code, _, err = gitops._git_raw(repo, args)
    if code != 0:
        raise Refused(
            f"git could not fast-forward {branch} of {repo.alias} "
            f"({_line(err, 300)}); nothing was changed"
        )
    if _local_sha(repo, ref) != new:
        raise Refused(f"{branch} of {repo.alias} did not reach {new[:12]}")
    out.update(
        commits=count,
        fast_forwarded=True,
        checkout_updated=checked_out,
        subjects=fence(SUBJECTS_LABEL, "\n".join(subjects)),
    )
    return out


# --- github_read ---------------------------------------------------------------


def _by_slug(config: Config, slug: str) -> RepoConfig:
    for repo in config.repos:
        if repo.github and repo.github.lower() == slug.lower():
            return repo
    raise Refused(
        f"{slug} is not a registered repo; github_read reads only the GitHub "
        "repositories of registered repos"
    )


def resolve_ref(config: Config, text: str) -> tuple[RepoConfig, int, str | None]:
    """(repo, number, "pr" | "issue" | None when the ref does not say)."""
    s = text.strip()
    if m := _URL.match(s):
        repo, number, kind = _by_slug(config, m[1]), int(m[3]), m[2]
        kind = "pr" if kind == "pull" else "issue"
    elif m := _SHORT.match(s):
        name, number, kind = m[1], int(m[2]), None
        if "/" in name:
            repo = _by_slug(config, name)
        else:
            repo = _repo(config, name)
            if not repo.github:
                raise Refused(f"repo {repo.alias} has no github: slug in repos.yaml")
    elif "://" in s or "github" in s.lower() or "/" in s:
        raise Refused(
            "only https://github.com/<owner>/<repo>/pull/<n> or /issues/<n> links "
            "of a registered repo are read (no other host, no http)"
        )
    else:
        raise Refused(
            "ref must be a github.com pull request or issue link, owner/repo#N "
            "or alias#N"
        )
    if number < 1:
        raise Refused("the number must be 1 or more")
    return repo, number, kind


def _cut(text: str) -> str:
    if len(text) <= TOTAL_CAP:
        return text
    return text[:TOTAL_CAP] + "\n(cut: the rest is on GitHub)"


def _comment_lines(rows: list[tuple[str, str]], total: int) -> list[str]:
    head = f"comments (last {len(rows)} of {total}):" if total else "comments: none"
    return [head, *(f"- {who}: {_line(body, COMMENT_CAP)}" for who, body in rows)]


async def _read_pr(auth: Any, slug: str, n: int, runner: Runner) -> dict[str, Any]:
    st = await gh_reads.pr_state(auth, slug, n, runner=runner)
    title = await gh_reads.pr_title(auth, slug, n, runner=runner)
    checks = await gh_reads.pr_checks(auth, slug, n, runner=runner)
    files = await gh_reads.pr_files(auth, slug, n, runner=runner)
    items = await gh_reads.pr_items(auth, slug, n, runner=runner)
    items = sorted(items, key=lambda i: (i.created_at, i.gh_id))
    shown = items[-COMMENTS_SHOWN:]
    named = list(checks.required or checks.all)
    lines = [
        f"title: {_line(title, TITLE_CAP)}",
        f"author: {_line(st.author, 100)}",
        f"head: {_line(st.head_ref, 200)} -> base: {_line(st.base_ref, 200)}",
        "checks: "
        + (
            ", ".join(f"{_line(c.name, 100)}={c.bucket}" for c in named[:CHECKS_SHOWN])
            or "none"
        ),
        f"changed files ({len(files)}"
        + (f", first {FILES_SHOWN}" if len(files) > FILES_SHOWN else "")
        + "):",
        *(f"  {_line(p, 300)}" for p in files[:FILES_SHOWN]),
        *_comment_lines(
            [
                (
                    f"{_line(i.author, 60)} ({i.kind}"
                    + (f" {i.review_state}" if i.review_state else "")
                    + (f" on {_line(i.path, 200)}" if i.path else "")
                    + f", {i.created_at})",
                    i.body,
                )
                for i in shown
            ],
            len(items),
        ),
    ]
    return {
        "kind": "pr",
        "state": st.state,
        "draft": st.is_draft,
        "merged_at": st.merged_at,
        "head_sha": st.head_sha,
        "checks": gh_reads.classify_checks(checks),
        "files": len(files),
        "files_maybe_cut": len(files) >= gh_reads.FILES_CAP,
        "comments": len(items),
        "untrusted": fence(GITHUB_LABEL, _cut("\n".join(lines))),
    }


async def _read_issue(auth: Any, slug: str, n: int, runner: Runner) -> dict[str, Any]:
    api = IssuesApi(auth, runner)
    issue = await api.issue(slug, n)
    comments = await api.comments(slug, n)
    comments = sorted(comments, key=lambda c: (c.created_at, c.id))
    shown = comments[-COMMENTS_SHOWN:]
    lines = [
        f"title: {_line(issue.title, TITLE_CAP)}",
        "labels: "
        + (", ".join(_line(x, 60) for x in issue.labels[:LIST_SHOWN]) or "none"),
        "assignees: "
        + (", ".join(_line(x, 60) for x in issue.assignees[:LIST_SHOWN]) or "none"),
        "body:",
        issue.body[:BODY_CAP],
        *_comment_lines(
            [(f"{_line(c.author, 60)} ({c.created_at})", c.body) for c in shown],
            len(comments),
        ),
    ]
    return {
        "kind": "issue",
        "state": issue.state,
        "state_reason": issue.state_reason,
        "comments": len(comments),
        "untrusted": fence(GITHUB_LABEL, _cut("\n".join(lines))),
    }


def _gh_problem(exc: Exception) -> str:
    if isinstance(exc, RateLimited):
        return (
            "GitHub rate-limited Switchboard until "
            f"{exc.retry_at.isoformat(timespec='minutes')}; try again after that"
        )
    kind = getattr(exc, "kind", "failed")
    return {
        "not_found": "GitHub has no such pull request or issue (or Switchboard's "
        "login cannot see it)",
        "auth": "Switchboard's gh login is not valid. Fix: switchboard github login",
        "timeout": "GitHub did not answer in time; try again later",
        "transferred": "the issue was moved to another repository",
    }.get(kind, f"GitHub could not be read ({kind}); try again later")


async def read_github(
    config: Config, text: str, *, runner: Runner | None = None
) -> dict[str, Any]:
    """A structured, fenced summary of one PR or issue of a registered repo."""
    repo, n, kind = resolve_ref(config, text)
    auth = github_auth(config)
    if auth is None:
        raise Refused(GITHUB_OFF)
    slug = repo.github or ""
    run = runner or run_cmd
    try:
        if kind == "issue":
            got = await _read_issue(auth, slug, n, run)
        else:
            try:
                got = await _read_pr(auth, slug, n, run)
            except ReadError as exc:
                if kind is not None or exc.kind != "not_found":
                    raise
                got = await _read_issue(auth, slug, n, run)
    except (ReadError, RateLimited) as exc:
        raise Refused(f"{slug}#{n}: {_gh_problem(exc)}") from None
    path = "pull" if got["kind"] == "pr" else "issues"
    return {
        "repo": repo.alias,
        "ref": f"{slug}#{n}",
        "url": f"https://github.com/{slug}/{path}/{n}",
        **got,
    }


def pr_ref(config: Config, text: str) -> tuple[str, int, str] | None:
    """`alias#N` of a registered repo with a slug -> (slug, N, url); None
    for anything else (the caller's own parser decides)."""
    m = _SHORT.match(text.strip())
    if not m or "/" in m[1]:
        return None
    try:
        repo = config.repo(m[1])
    except KeyError:
        return None
    if not repo.github or int(m[2]) < 1:
        return None
    return repo.github, int(m[2]), f"https://github.com/{repo.github}/pull/{m[2]}"


# fullaccess: `github_prs`, a registered repo's pull requests (the
# operator's amendment, 2026-10-22). Numbers, states and branch names come
# back as fields; GitHub's users' text (titles, authors) only fenced.
PRS_MAX = 50
PR_STATES = ("open", "closed", "merged", "all")
PR_FIELDS = "number,title,state,isDraft,headRefName,baseRefName,author,url,updatedAt"


async def list_github_prs(
    config: Config,
    alias: str,
    *,
    state: str = "open",
    limit: int = 20,
    runner: Runner | None = None,
) -> dict[str, Any]:
    """Up to `limit` PRs of the registered repo `alias`, newest first."""
    from switchboard.core.github import GitHubError
    from switchboard.workflow import github_pr

    repo = _repo(config, alias)
    if not repo.github:
        raise Refused(f"repo {repo.alias} has no github: slug in repos.yaml")
    if state not in PR_STATES:
        raise Refused(f"state must be one of {', '.join(PR_STATES)}")
    auth = github_auth(config)
    if auth is None:
        raise Refused(GITHUB_OFF)
    slug = repo.github
    args = [
        "pr", "list", f"--repo={slug}", f"--state={state}",
        f"--limit={max(1, min(limit, PRS_MAX))}", f"--json={PR_FIELDS}",
    ]  # fmt: skip
    try:
        data = await github_pr.gh_json_strict(auth, args, runner=runner or run_cmd)
    except GitHubError as exc:
        raise Refused(f"{slug}: GitHub could not be read ({str(exc)[:200]})") from None
    if not isinstance(data, list):
        raise Refused(f"{slug}: GitHub's answer is unreadable; try again later")
    prs: list[dict[str, Any]] = []
    lines: list[str] = []
    for item in data:
        if not isinstance(item, dict) or not isinstance(item.get("number"), int):
            continue
        n = item["number"]
        author = item.get("author") if isinstance(item.get("author"), dict) else {}
        prs.append(
            {
                "number": n,
                "state": str(item.get("state") or "")[:20],
                "draft": item.get("isDraft") is True,
                "head": _line(str(item.get("headRefName") or ""), 200),
                "base": _line(str(item.get("baseRefName") or ""), 200),
                "url": f"https://github.com/{slug}/pull/{n}",
                "updated_at": str(item.get("updatedAt") or "")[:40] or None,
            }
        )
        title = _line(str(item.get("title") or ""), TITLE_CAP)
        login = _line(str((author or {}).get("login") or ""), 60)
        lines.append(f"#{n} {title} (by {login})")
    return {
        "repo": repo.alias,
        "slug": slug,
        "state": state,
        "prs": prs,
        "untrusted": fence(GITHUB_LABEL, _cut("\n".join(lines))),
    }


def linear_connector_listed(config: Config) -> bool:
    """The orchestrator's own session has the claude.ai Linear connector."""
    return any(n.casefold() == "linear" for n in config.settings.connectors.claude)


# end fullaccess


# 041: `add_repo` registers only a repo the daemon's GitHub login can push to
# (GitHub's `permissions.push`, read through the issues API's REPO_JQ call).
async def push_rights(config: Config, slug: str, runner: Runner | None = None) -> None:
    """None when Switchboard's login can push to `slug`; Refused otherwise
    (no push rights, GitHub off, or GitHub could not tell)."""
    auth = github_auth(config)
    if auth is None:
        raise Refused(GITHUB_OFF)
    try:
        meta = await IssuesApi(auth, runner or run_cmd).repo_meta(slug)
    except (ReadError, RateLimited) as exc:
        if isinstance(exc, RateLimited):
            why = _gh_problem(exc)
        else:
            why = {
                "not_found": "GitHub has no such repository (or Switchboard's "
                "login cannot see it)",
                "auth": "Switchboard's gh login is not valid. Fix: switchboard "
                "github login",
                "timeout": "GitHub did not answer in time; try again later",
            }.get(exc.kind, f"GitHub could not be read ({exc.kind}); try again later")
        raise Refused(f"{slug} was not added: {why}") from None
    if not meta.can_push:
        raise Refused(
            f"{slug} was not added: Switchboard's GitHub login cannot push to it, "
            "and Switchboard only builds repos it can push to. Nothing was cloned. "
            "Fix: give that login write access, or fork the repo and send the fork"
        )


# end 041


# orchestrator first: the read and fetch tools of every wake (question and
# task wakes too). Each writes nothing to GitHub and no branch of the clone:
# `fetch_ref` writes only Core's own refs/switchboard/fetch/..., `gh_api`
# reads, `place_file` writes only under an agent checkout's
# .switchboard/fetched/.
FETCH_REF_PREFIX = "refs/switchboard/fetch/"
_PR_REF = re.compile(r"^(?:pr:|#)?([0-9]{1,9})$")
_KINDS = ("branch:", "tag:", "pr:")


def fetch_spec(text: str) -> tuple[str, str]:
    """(remote ref, Core's local ref) for `text`: `pr:N`, `#N` or `N` (the
    PR's head), `tag:<name>`, `branch:<name>` or a bare branch name.
    Refused for anything git could read as an option or a path trick."""
    raw = text.strip()
    if m := _PR_REF.fullmatch(raw):
        n = int(m[1])
        if n < 1:
            raise Refused("a PR number starts at 1")
        return f"refs/pull/{n}/head", f"{FETCH_REF_PREFIX}pr/{n}"
    kind, name = "branch", raw
    for prefix in _KINDS:
        if raw.startswith(prefix):
            kind, name = prefix[:-1], raw[len(prefix) :]
    name = name.removeprefix("refs/heads/") if kind == "branch" else name
    try:
        name = gitops._branch(name)
    except ValueError:
        raise Refused(
            f"{raw[:80]!r} is not a branch, tag or PR Core can fetch"
        ) from None
    remote = f"refs/tags/{name}" if kind == "tag" else f"refs/heads/{name}"
    return remote, f"{FETCH_REF_PREFIX}{kind}/{name}"


def fetch_into(
    auth: Any, repo: RepoConfig, remote_ref: str, local_ref: str
) -> str:
    """Fetch GitHub's `remote_ref` of `repo` into Core's `local_ref` (the SHA
    ls-remote reported, checked after the fetch; refused as a symbolic ref
    before and after, as gitops.fetch_target). The SHA. Blocking (git)."""
    slug = repo.github or ""
    url = gitops.remote_url(slug)
    gitops._refuse_symref(repo, local_ref)
    listed = gitops._remote(auth, repo, ["ls-remote", url, remote_ref])
    shas = [
        sha
        for sha, _, name in (line.partition("\t") for line in listed.splitlines())
        if name == remote_ref
    ]
    if len(shas) != 1 or not gitops.HEX40.fullmatch(shas[0]):
        raise Refused(f"{slug} has no {remote_ref.removeprefix('refs/')}")
    sha = shas[0]
    gitops._remote(
        auth, repo,
        ["fetch", "--no-tags", "--no-recurse-submodules", "--no-write-fetch-head",
         "--quiet", url, f"+{sha}:{local_ref}"],
    )  # fmt: skip
    gitops._refuse_symref(repo, local_ref)
    if _local_sha(repo, local_ref) != sha:
        raise Refused(f"{local_ref} does not hold {sha[:12]} after the fetch")
    return sha


def fetch_ref(config: Config, alias: str, ref: str) -> dict[str, Any]:
    """`fetch_ref`: one ref of a registered repo's GitHub into the clone's
    refs/switchboard/fetch/... (agents' checkouts share the clone's refs).
    Blocking (git)."""
    repo = _repo(config, alias)
    if not repo.github:
        raise Refused(f"repo {repo.alias} has no github: slug in repos.yaml")
    auth = github_auth(config)
    if auth is None:
        raise Refused(GITHUB_OFF)
    remote_ref, local_ref = fetch_spec(ref)
    try:
        # Switchboard's remote.gitconfig and credential helper (as sync_clone)
        remote = gitops.remote_auth(auth, config.settings.db_path.parent)
        sha = fetch_into(remote, repo, remote_ref, local_ref)
    except WorktreeError as exc:
        raise Refused(f"git could not fetch it: {_line(str(exc), 300)}") from None
    return {
        "repo": repo.alias,
        "ref": local_ref,
        "sha": sha,
        "hint": f"agents read it with git show {local_ref}:<path> or git log "
        f"{local_ref}; place_file copies a file of it into an agent's checkout",
    }


# gh api GET: a registered repo's own endpoints only.
GH_API_PATH_MAX = 500
_GH_PATH = re.compile(
    r"^repos/([A-Za-z0-9_.-]{1,100}/[A-Za-z0-9_.-]{1,100})(/[^\s]*)?$"
)
# No `%` (an encoded `..` or `/` reaches GitHub as given) and no `\`.
_GH_PATH_CHARS = re.compile(r"^[A-Za-z0-9._~/?=&,:+@-]*$")


def gh_api_path(config: Config, path: str) -> str:
    """The checked path: `repos/<registered slug>/...`, no `..`, no
    whitespace, no percent-encoding, no `://` (gh takes a full URL as one),
    no character gh could read as an option."""
    p = path.strip().removeprefix("/")
    m = _GH_PATH.fullmatch(p)
    if (
        not m
        or ".." in p
        or "://" in p
        or not _GH_PATH_CHARS.fullmatch(p)
        or len(p) > GH_API_PATH_MAX
    ):
        raise Refused(
            "path must be repos/<owner>/<name>/... of a registered repo (GET only)"
        )
    slug = m[1]
    if not any((r.github or "").casefold() == slug.casefold() for r in config.repos):
        raise Refused(f"{slug} is not a registered repo's GitHub slug")
    return p


async def gh_api_get(
    config: Config, path: str, *, runner: Runner | None = None
) -> dict[str, Any]:
    """`gh_api`: GET one endpoint of a registered repo through Core's gh
    login; GitHub's answer comes back fenced, capped."""
    import json

    from switchboard.core.github import GitHubError
    from switchboard.workflow import github_pr

    p = gh_api_path(config, path)
    auth = github_auth(config)
    if auth is None:
        raise Refused(GITHUB_OFF)
    try:
        data = await github_pr.gh_json_strict(
            auth, ["api", "--method", "GET", p], runner=runner or run_cmd
        )
    except GitHubError as exc:
        raise Refused(f"GitHub could not be read ({_line(str(exc), 200)})") from None
    text = json.dumps(data, ensure_ascii=False, sort_keys=True)
    return {"path": p, "untrusted": fence(GITHUB_LABEL, _cut(text))}


# place_file: a file of the clone into an agent's checkout.
PLACED_DIR = ("fetched",)  # under worktrees.SWITCHBOARD_DIR
PLACE_MAX_BYTES = 1_000_000
_REL = re.compile(r"^[A-Za-z0-9._@+-][A-Za-z0-9._@+/-]{0,299}$")


def _rel_parts(path: str) -> list[str]:
    parts = [p for p in path.strip().split("/") if p]
    if (
        not parts
        or not _REL.fullmatch(path.strip().strip("/"))
        or any(p in (".", "..") for p in parts)
    ):
        raise Refused(f"path {path[:80]!r} is not a plain relative file path")
    return parts


def _blob(repo: RepoConfig, ref: str, path: str) -> bytes:
    """The bytes of `ref:path` in the clone (a blob, at most
    PLACE_MAX_BYTES). Blocking (git)."""
    import subprocess

    if ref.startswith("-") or not gitops.BRANCH_RE.fullmatch(ref) or ".." in ref:
        raise Refused(f"ref {ref[:80]!r} is not a ref or SHA of the clone")
    sha = _local_sha(repo, ref)
    if sha is None:
        raise Refused(
            f"{ref[:80]!r} is not in the {repo.alias} clone: call fetch_ref first"
        )
    spec = f"{sha}:{path}"
    code, out, _ = gitops._git_raw(repo, ["cat-file", "-t", spec])
    if code != 0 or out.strip() != "blob":
        raise Refused(f"{path[:120]} is not a file at {sha[:12]}")
    code, out, _ = gitops._git_raw(repo, ["cat-file", "-s", spec])
    if code != 0 or not out.strip().isdigit():
        raise Refused(f"{path[:120]} could not be read at {sha[:12]}")
    if int(out.strip()) > PLACE_MAX_BYTES:
        raise Refused(f"{path[:120]} is over {PLACE_MAX_BYTES} bytes")
    import os

    from switchboard.core import worktrees

    # gitops._git_raw's pin and refusals, with bytes out (a blob may be binary)
    git_dir = repo.path.absolute() / ".git"
    worktrees.refuse_planted(git_dir, None)
    env = {
        **os.environ,
        **gitops.NO_GLOBAL_GIT_CONFIG,
        **worktrees._pinned_env(git_dir, None, None),
    }
    argv, env = worktrees.daemon_git(
        (), ["cat-file", "blob", spec], env, cwd=repo.path, work_tree=None
    )
    try:
        got = subprocess.run(
            argv, capture_output=True, timeout=gitops.T, env=env, check=False,
            stdin=subprocess.DEVNULL,
        )  # fmt: skip
    except subprocess.TimeoutExpired:
        raise Refused(f"{path[:120]} took too long to read") from None
    if got.returncode != 0:
        raise Refused(f"{path[:120]} could not be read at {sha[:12]}")
    return got.stdout


def _write_under(root: Path, parts: list[str], data: bytes) -> Path:
    """Write `data` at root/<parts>, every directory opened with O_NOFOLLOW
    from `root` down (a worker-planted symlink is refused, never followed).
    The file is a new one (unlink, then O_EXCL), so a worker-planted hard
    link to a file outside the checkout is replaced, never written through;
    it must be a regular file with one link once written."""
    import os
    import stat

    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    fd = os.open(root, flags)
    try:
        for name in parts[:-1]:
            with contextlib.suppress(FileExistsError):
                os.mkdir(name, 0o755, dir_fd=fd)
            nxt = os.open(name, flags, dir_fd=fd)
            os.close(fd)
            fd = nxt
        with contextlib.suppress(FileNotFoundError):
            os.unlink(parts[-1], dir_fd=fd)
        out = os.open(
            parts[-1],
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
            0o644,
            dir_fd=fd,
        )
        try:
            st = os.fstat(out)
            if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
                raise OSError(f"{parts[-1]} is not a plain new file")
            view = memoryview(data)
            while view:
                view = view[os.write(out, view) :]
        finally:
            os.close(out)
    finally:
        os.close(fd)
    return root.joinpath(*parts)


def place_file(
    config: Config,
    worktree: Path,
    alias: str,
    ref: str,
    path: str,
    *,
    task_repo: str,
) -> dict[str, Any]:
    """`place_file`: `ref:path` of the registered clone `alias`, written to
    `<worktree>/.switchboard/fetched/<path>`. `alias` must be `task_repo`,
    the asking agent's own task's repo. Blocking (git, files)."""
    from switchboard.core.worktrees import SWITCHBOARD_DIR

    if alias != task_repo:
        raise Refused(
            f"repo {alias[:60]!r} is not the agent's task repo: place_file copies "
            "only from its own repo"
        )
    repo = _repo(config, alias)
    parts = _rel_parts(path)
    data = _blob(repo, ref.strip(), "/".join(parts))
    if not worktree.is_dir() or worktree.is_symlink():
        raise Refused("the agent has no checkout on disk")
    try:
        dest = _write_under(worktree, [SWITCHBOARD_DIR, *PLACED_DIR, *parts], data)
    except OSError as exc:
        raise Refused(f"could not write it: {exc.strerror or exc}") from None
    rel = "/".join([SWITCHBOARD_DIR, *PLACED_DIR, *parts])
    return {"path": rel, "bytes": len(data), "absolute": str(dest)}


# end orchestrator first
