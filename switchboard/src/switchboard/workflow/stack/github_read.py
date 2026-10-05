"""The only GitHub access stack reviews have (M4b spec §9): `gh pr view`,
`gh api user` and a `git fetch` into refs/switchboard/stack/<snapshot>/.

Both build their own argv from validated values and check it against an
allowlist before anything runs; anything else is a ReadOnlyViolation, which
is a bug, never a user error.

The allowlist is positive, not a deny list: gh may run exactly
`pr view <n> --repo=<slug> --json=<PR_FIELDS>` or `api user`. Flag values are
always `--flag=value` (M4 rule, workflow/github_pr.py).

M4b drift ruling S1: the fetch goes through `gitops._remote` with the
engine's `RemoteAuth` (`await engine.remote_auth()`), never
`run_git_authed` with a plain GitHubAuth. That keeps every M4 protection:
`<state>/git/remote.gitconfig` as the only global config (never the daemon's
~/.gitconfig), the refusal of `url.*`/`http.*`/`credential.*`/`include*` keys
in the repo's .git/config (M7), REMOTE_SAFE_CONFIG plus
`--no-recurse-submodules`, and the pinned `_SAFE` flags
(`core.commitGraph=false`, hooks off). Fetched refs are read back with
`gitops._read` (pinned, no global config, bounded), and every destination is
refused as a symbolic ref before and after the fetch (fetch_target's rule).

Head SHAs must be 40-hex: a SHA-256 repository fails closed (`GhUncertain`)
rather than being half-supported."""

import asyncio
import re
from collections.abc import Mapping, Sequence
from typing import TYPE_CHECKING, Any

from switchboard.config import SLUG_RE, RepoConfig
from switchboard.core import github
from switchboard.workflow import gitops
from switchboard.workflow.github_pr import LOGIN_RE, GhUncertain, gh_json_strict
from switchboard.workflow.stack.types import PrMeta

if TYPE_CHECKING:
    from switchboard.workflow.engine import DeliveryEngine

PR_FIELDS = (
    "number,url,title,author,state,isDraft,isCrossRepository,"
    "baseRefName,headRefName,headRefOid,body"
)
STATES = ("OPEN", "CLOSED", "MERGED")
SNAP_RE = re.compile(r"^ss_[0-9a-f]{12}$")
NUMBER_RE = re.compile(r"^[1-9][0-9]{0,8}$")
STACK_REF_PREFIX = "refs/switchboard/stack/"
MAX_TITLE = 500
MAX_AUTHOR = 100
FETCH_FLAGS = (
    "--no-tags",
    "--no-recurse-submodules",
    "--no-write-fetch-head",
    "--quiet",
)
_PULL_SRC = re.compile(r"^refs/pull/[1-9][0-9]{0,8}/head$")
_DST_TAIL = re.compile(r"^(pull/[1-9][0-9]{0,8}|base/[1-9][0-9]{0,2})$")
TRUSTED_TAIL = "trusted"  # M4b final fix C1


class ReadOnlyViolation(RuntimeError):
    """Stack code tried to run something that is not a read. A bug."""


# --- gh ----------------------------------------------------------------------


def _slug_ok(slug: str) -> bool:
    return bool(SLUG_RE.fullmatch(slug)) and slug.split("/")[1] not in (".", "..")


def check_gh_args(args: Sequence[str]) -> None:
    """Raise ReadOnlyViolation unless `args` is exactly `api user` or
    `pr view <n> --repo=<slug> --json=<PR_FIELDS>`."""
    a = list(args)
    if a == ["api", "user"]:
        return
    if (
        len(a) == 5
        and a[:2] == ["pr", "view"]
        and NUMBER_RE.fullmatch(a[2])
        and a[3].startswith("--repo=")
        and _slug_ok(a[3].removeprefix("--repo="))
        and a[4] == f"--json={PR_FIELDS}"
    ):
        return
    raise ReadOnlyViolation(
        f"stack reviews may only run `gh pr view` and `gh api user`, not {a[:3]}"
    )


def pr_view_args(slug: str, number: int) -> list[str]:
    if isinstance(number, bool) or not isinstance(number, int) or number < 1:
        raise ValueError(f"not a PR number: {number!r}")
    if not _slug_ok(slug):
        raise ValueError(f"not a GitHub slug: {slug!r}")
    return ["pr", "view", str(number), f"--repo={slug}", f"--json={PR_FIELDS}"]


async def gh_read(
    auth: github.GitHubAuth,
    args: Sequence[str],
    *,
    runner: github.Runner = github.run_cmd,
    timeout: float = 30.0,
) -> Any:
    """The read-only gh wrapper: the allowlist, then M4's strict JSON call
    (GhFailed on a non-zero exit, GhUncertain on a timeout or non-JSON)."""
    check_gh_args(args)
    return await gh_json_strict(auth, list(args), timeout=timeout, runner=runner)


async def gh_login(
    auth: github.GitHubAuth, *, runner: github.Runner = github.run_cmd
) -> str:
    data = await gh_read(auth, ["api", "user"], runner=runner)
    login = data.get("login") if isinstance(data, dict) else None
    if not isinstance(login, str) or not LOGIN_RE.fullmatch(login):
        raise GhUncertain("gh api user did not return a GitHub login")
    return login


def branch_ok(name: Any) -> bool:
    """M4's branch validator (gitops._branch) plus git's per-component rules
    (no component starting with '.' or ending in '.lock')."""
    if not isinstance(name, str):
        return False
    try:
        gitops._branch(name)
    except ValueError:
        return False
    return all(
        part and not part.startswith(".") and not part.endswith(".lock")
        for part in name.split("/")
    )


def _bad(number: int) -> GhUncertain:
    return GhUncertain(f"GitHub answered something unexpected for PR #{number}")


def parse_meta(data: Any, *, number: int, slug: str) -> PrMeta:
    """`gh pr view` JSON for PR `number` of `slug`, parsed strictly
    (GhUncertain otherwise). The body is kept whole (capped by the caller);
    the title and author are capped. `url` is the canonical one."""
    if not isinstance(data, dict):
        raise _bad(number)
    got = data.get("number")
    if isinstance(got, bool) or got != number:
        raise _bad(number)
    url, author, title = data.get("url"), data.get("author"), data.get("title")
    login = author.get("login") if isinstance(author, dict) else None
    head, base, head_sha = (
        data.get("headRefName"),
        data.get("baseRefName"),
        data.get("headRefOid"),
    )
    canonical = f"https://github.com/{slug}/pull/{number}"
    body = data.get("body")
    if body is None:
        body = ""
    if (
        not isinstance(url, str)
        or url.casefold() != canonical.casefold()
        or not isinstance(login, str)
        or not login
        or not isinstance(title, str)
        or data.get("state") not in STATES
        or not isinstance(data.get("isDraft"), bool)
        or not isinstance(data.get("isCrossRepository"), bool)
        or not isinstance(head_sha, str)
        or not gitops.HEX40.fullmatch(head_sha)
        or not branch_ok(base)
        or not branch_ok(head)
        or not isinstance(body, str)
    ):
        raise _bad(number)
    return PrMeta(
        number=number,
        url=canonical,
        title=title[:MAX_TITLE],
        author=login[:MAX_AUTHOR],
        state=data["state"],
        is_draft=data["isDraft"],
        is_cross_repo=data["isCrossRepository"],
        base_ref=base,
        head_ref=head,
        head_sha=head_sha,
        body=body,
    )


async def pr_view(
    auth: github.GitHubAuth,
    slug: str,
    number: int,
    *,
    runner: github.Runner = github.run_cmd,
    timeout: float = 30.0,
) -> PrMeta:
    args = pr_view_args(slug, number)
    data = await gh_read(auth, args, runner=runner, timeout=timeout)
    return parse_meta(data, number=number, slug=slug)


async def pr_views(
    auth: github.GitHubAuth,
    slug: str,
    numbers: Sequence[int],
    *,
    runner: github.Runner = github.run_cmd,
    concurrency: int = 4,
    timeout: float = 30.0,
) -> list[PrMeta]:
    """Every PR, at most `concurrency` at once, in the input order. One
    failure fails the call, and the other calls are cancelled."""
    gate = asyncio.Semaphore(concurrency)

    async def one(n: int) -> PrMeta:
        async with gate:
            return await pr_view(auth, slug, n, runner=runner, timeout=timeout)

    tasks = [asyncio.ensure_future(one(n)) for n in numbers]
    try:
        return list(await asyncio.gather(*tasks))
    except BaseException:
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        raise


# --- the snapshot fetch ------------------------------------------------------


def _snap(snap_id: str) -> str:
    if not isinstance(snap_id, str) or not SNAP_RE.fullmatch(snap_id):
        raise ReadOnlyViolation(f"bad snapshot id {snap_id!r}")
    return snap_id


def pull_ref(snap_id: str, number: int) -> str:
    return f"{STACK_REF_PREFIX}{snap_id}/pull/{number}"


def base_ref_name(snap_id: str, position: int) -> str:
    return f"{STACK_REF_PREFIX}{snap_id}/base/{position}"


def trusted_ref(snap_id: str) -> str:
    """M4b final fix C1: where the repository's default branch (the trusted
    base: agent config on it is the operator's own) is fetched."""
    return f"{STACK_REF_PREFIX}{_snap(snap_id)}/{TRUSTED_TAIL}"


def refspecs(
    snap_id: str, metas: Sequence[PrMeta], *, trusted: str | None = None
) -> list[str]:
    """Per PR (bottom first): its refs/pull/<n>/head and its base branch,
    each into the snapshot's own refs; then, given `trusted` (the repo's
    default branch), that branch into `trusted_ref`. Checked before
    returning."""
    _snap(snap_id)
    specs: list[str] = []
    for position, m in enumerate(metas, 1):
        specs.append(f"+refs/pull/{m.number}/head:{pull_ref(snap_id, m.number)}")
        specs.append(f"+refs/heads/{m.base_ref}:{base_ref_name(snap_id, position)}")
    if trusted is not None:
        specs.append(f"+refs/heads/{trusted}:{trusted_ref(snap_id)}")
    check_refspecs(snap_id, specs)
    return specs


def check_refspecs(snap_id: str, specs: Sequence[str]) -> None:
    """Every spec is `+<src>:<dst>` with src refs/pull/<n>/head or
    refs/heads/<safe branch>, and dst refs/switchboard/stack/<ss>/pull/<n> or
    .../base/<position>; or (C1) exactly one spec from refs/heads/<safe
    branch> to .../trusted. ReadOnlyViolation otherwise."""
    prefix = f"{STACK_REF_PREFIX}{_snap(snap_id)}/"
    trusted = 0
    for spec in specs:
        src, sep, dst = spec.removeprefix("+").partition(":")
        head_src = src.startswith("refs/heads/") and branch_ok(
            src.removeprefix("refs/heads/")
        )
        ok_src = bool(_PULL_SRC.fullmatch(src)) or head_src
        tail = dst.removeprefix(prefix) if dst.startswith(prefix) else None
        ok_dst = tail is not None and bool(_DST_TAIL.fullmatch(tail))
        if tail == TRUSTED_TAIL:
            trusted += 1
            ok_src, ok_dst = head_src, trusted == 1
        if not spec.startswith("+") or not sep or not ok_src or not ok_dst:
            raise ReadOnlyViolation(f"refspec {spec!r} is not a stack snapshot fetch")


def fetch_stack(
    auth: gitops.RemoteAuth,
    repo: RepoConfig,
    slug: str,
    snap_id: str,
    metas: Sequence[PrMeta],
) -> Mapping[str, str]:
    """Blocking (call from asyncio.to_thread, or use fetch_stack_async):
    fetch every PR head and base branch into the snapshot's refs and return
    {destination ref: commit sha}. `auth` must be the engine's RemoteAuth
    (ruling S1); a plain GitHubAuth is a TypeError. Raises
    worktrees.WorktreeError (git failed, a steering repo config, a planted
    symbolic ref) or ReadOnlyViolation (a bug). Whether a fetched head equals
    the PR's headRefOid is the caller's check (snapshot.Moved).

    M4b final fix C1: the repo's default branch is fetched in the same
    protected fetch, into `trusted_ref(snap_id)`: agent config is gated over
    merge-base(trusted, top)..top and the checklist is read on it."""
    if not isinstance(auth, gitops.RemoteAuth):
        raise TypeError("fetch_stack needs the engine's RemoteAuth (remote_auth())")
    specs = refspecs(snap_id, metas, trusted=repo.default_branch)
    dsts = [spec.partition(":")[2] for spec in specs]
    for dst in dsts:
        gitops._refuse_symref(repo, dst)
    args = ["fetch", *FETCH_FLAGS, gitops.remote_url(slug), *specs]
    gitops._remote(auth, repo, args)
    out: dict[str, str] = {}
    for dst in dsts:
        gitops._refuse_symref(repo, dst)
        sha = gitops._read(repo, "rev-parse", "--verify", f"{dst}^{{commit}}")
        if not gitops.HEX40.fullmatch(sha):
            raise gitops.WorktreeError(f"{dst} does not name a commit")
        out[dst] = sha
    return out


async def fetch_stack_async(
    engine: "DeliveryEngine",
    repo: RepoConfig,
    slug: str,
    snap_id: str,
    metas: Sequence[PrMeta],
) -> Mapping[str, str]:
    """fetch_stack with `await engine.remote_auth()`, in a thread."""
    auth = await engine.remote_auth()
    return await asyncio.to_thread(fetch_stack, auth, repo, slug, snap_id, metas)
