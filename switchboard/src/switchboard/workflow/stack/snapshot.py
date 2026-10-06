"""Measure a stack from fetched refs (M4b spec §3, §4). Blocking git; call
from asyncio.to_thread. order_problems/suggest_order are pure.

M4b drift ruling S2: PR heads are untrusted (forks too). Every read of a PR
commit is M4's pinned local read (`gitops._read` / `gitops._git_raw`: pinned
GIT_DIR, no global or system config, no replace refs or grafts, a bounded
timeout), never `worktrees._git`. Before anything is measured, each PR's
range is object-verified (`gitops.verify_objects`), so a loose object planted
under the name of a commit already on GitHub (which `git fetch` would skip)
is refused as `bad_objects`; a `.git/shallow` is refused as `shallow_repo`.
Agent-config detection is M4's own (`agent_config_paths` plus
`symlinks_into_agent_config`, as `gitops.measure` does). M4S final fix E:
only the agent-configuration kind is kept (`gitops.config_paths_by_kind`):
the gate is about the reviewing agent, and a stack review never runs CI, so
Task 16's CI and automation paths stay out.

Everything read here (subjects, paths, ref names) is PR-author data: it is
recorded, never turned into a prompt by this module."""

import hashlib
from collections.abc import Mapping, Sequence

from switchboard.config import RepoConfig
from switchboard.core.worktrees import _DIFF, WorktreeError, _numstat
from switchboard.workflow import gitops
from switchboard.workflow.stack.types import (
    Commit,
    PrMeta,
    SnapshotPr,
    StackRefused,
    TakenSnapshot,
)
from switchboard.workflow.validation import canonical

LINE_CAP = 2 * 1024 * 1024
SUBJECT_CAP = 200


class Moved(Exception):
    """A PR head changed between `gh pr view` and the fetch (retry once)."""

    def __init__(self, number: int) -> None:
        super().__init__(number)
        self.number = number


class RefLag(Exception):
    """A base branch tip is not the previous PR's head (retry once)."""

    def __init__(self, number: int, prev: int) -> None:
        super().__init__(number, prev)
        self.number, self.prev = number, prev


def _chain(nums: Sequence[int]) -> str:
    return ", ".join(f"#{n}" for n in nums)


def suggest_order(metas: Sequence[PrMeta]) -> tuple[int, ...] | None:
    """The one chain these PRs form, bottom first, or None."""
    by_head: dict[str, PrMeta] = {}
    for m in metas:
        if not m.is_cross_repo:
            if m.head_ref in by_head:
                return None  # two PRs from one branch
            by_head[m.head_ref] = m
    roots = [m for m in metas if by_head.get(m.base_ref) in (None, m)]
    if len(roots) != 1:
        return None
    child: dict[int, PrMeta] = {}
    for m in metas:
        if m is roots[0]:
            continue
        parent = by_head.get(m.base_ref)
        if parent is None or parent is m or parent.number in child:
            return None  # not stacked on a listed PR, or a branch point
        child[parent.number] = m
    chain = [roots[0]]
    while chain[-1].number in child and len(chain) <= len(metas):
        chain.append(child[chain[-1].number])
    if len(chain) != len(metas) or any(m.is_cross_repo for m in chain[:-1]):
        return None
    return tuple(m.number for m in chain)


def order_problems(metas: Sequence[PrMeta]) -> StackRefused | None:
    """The supplied order, checked on metadata alone (spec §3.3)."""
    for m in metas:
        if m.state != "OPEN":
            return StackRefused(
                "not_open",
                f"PR #{m.number} is {m.state.lower()}; remove it from the list",
                "the next PR's base is probably the default branch now; check it "
                "on GitHub",
                pr=m.number,
            )
    for k in range(1, len(metas)):
        prev, cur = metas[k - 1], metas[k]
        if prev.is_cross_repo:
            return StackRefused(
                "fork_below_top",
                f"PR #{prev.number} comes from a fork, so no PR can be stacked on it",
                "a fork PR can only be the top of the stack",
            )
        if cur.base_ref != prev.head_ref:
            reason = (
                f"PR #{cur.number}'s base is `{cur.base_ref}`, but the PR before it "
                f"(#{prev.number}) has head `{prev.head_ref}`"
            )
            order = suggest_order(metas)
            if order is not None and order != tuple(m.number for m in metas):
                return StackRefused(
                    "wrong_order",
                    f"{reason}. Did you mean {_chain(order)}?",
                    "list the PRs bottom first",
                    suggestion=order,
                )
            pairs = "; ".join(f"#{m.number} {m.base_ref} ← {m.head_ref}" for m in metas)
            return StackRefused(
                "not_a_stack",
                f"{reason}; these PRs do not form one stack ({pairs})",
                "list only PRs that build on each other",
            )
    # Every link holds, yet the bottom PR is based on a listed PR's head:
    # only a cycle does that (the plan's check missed it).
    heads = {m.head_ref: m for m in metas if not m.is_cross_repo}
    if (on := heads.get(metas[0].base_ref)) is not None and len(metas) > 1:
        pairs = "; ".join(f"#{m.number} {m.base_ref} ← {m.head_ref}" for m in metas)
        return StackRefused(
            "not_a_stack",
            f"PR #{metas[0].number}'s base `{metas[0].base_ref}` is the head of "
            f"PR #{on.number}, so these PRs form a cycle ({pairs})",
            "list only PRs that build on each other, starting from one based on "
            "a branch outside the list",
        )
    return None


def _fetched(value: object, what: str) -> str:
    """A SHA the fetch read back: a 40-hex string, else a fetch bug."""
    if not isinstance(value, str) or not gitops.HEX40.fullmatch(value):
        raise WorktreeError(f"the snapshot fetch gave no commit for {what}")
    return value


def _verify(repo: RepoConfig, number: int, *revs: str) -> None:
    """M4's verify_objects on a PR's commits; a mismatch is `bad_objects`."""
    try:
        gitops.verify_objects(repo, *revs)
    except gitops.FreezeRefusal as exc:
        raise StackRefused(
            "bad_objects",
            f"PR #{number}'s commits do not verify in the local repository: an "
            f"object's content does not match its id, or one is missing "
            f"({str(exc)[:300]})",
            "a local object may have been planted under a PR commit's name: run "
            "`git fsck` in the repository, review .git/objects, remove the bad "
            "object, and try again",
        ) from None


def commits_in(
    repo: RepoConfig, base: str, head: str, limit: int
) -> tuple[tuple[Commit, ...], int]:
    """The oldest `limit` commits of base..head (oldest first) and the true
    total. Output is bounded: git skips the newer ones itself."""
    rng = f"{gitops._sha(base)}..{gitops._sha(head)}"
    total = int(gitops._read(repo, "rev-list", "--count", rng))
    limit = max(0, limit)
    if total == 0 or limit == 0:
        return (), total
    out = gitops._read(
        repo,
        "log",
        "--no-color",
        "--no-show-signature",
        "--no-abbrev-commit",
        "--topo-order",
        "--reverse",
        f"--skip={max(0, total - limit)}",
        f"--max-count={limit}",
        "--format=%H%x00%s",
        rng,
        "--",
    )
    commits = []
    for line in out.splitlines():
        sha, sep, subject = line.partition("\0")
        if not sep or not gitops.HEX40.fullmatch(sha):
            raise WorktreeError("unexpected `git log` output while reading a PR")
        commits.append(Commit(sha, subject[:SUBJECT_CAP]))
    return tuple(commits), total


def snapshot_digest(slug: str, prs: Sequence[SnapshotPr]) -> str:
    doc = {
        "repo": slug,
        "prs": [
            {
                "position": p.position,
                "number": p.number,
                "base_ref": p.meta.base_ref,
                "base_sha": p.base_sha,
                "head_ref": p.meta.head_ref,
                "head_sha": p.head_sha,
                "diff_base_sha": p.diff_base_sha,
            }
            for p in prs
        ],
    }
    return "sha256:" + hashlib.sha256(canonical(doc)).hexdigest()


def measure_stack(
    repo: RepoConfig,
    slug: str,
    snap_id: str,
    metas: Sequence[PrMeta],
    heads: Mapping[int, str],
    tips: Sequence[str],
    *,
    trusted: str,
    max_commits: int = 250,
    max_files: int = 200,
) -> TakenSnapshot:
    """Measure the fetched stack. `heads` maps each PR number to the commit
    its snapshot pull ref holds; `tips[k-1]` is the commit the snapshot base
    ref of position k holds; `trusted` is the tip of the repository's
    default branch (its snapshot `trusted` ref). All are read back after
    Task 4's fetch_stack.

    M4b final fix C1: agent config is gated over the whole range
    merge-base(trusted, top)..top, not only each PR's own diff, so config
    already on the bottom PR's (untrusted) base branch is asked about too.

    Raises Moved / RefLag (retry once), StackRefused (not_restacked,
    empty_pr, bad_objects, shallow_repo) and WorktreeError (git failed)."""
    if not metas:
        raise ValueError("an empty stack")
    trusted = _fetched(trusted, f"the default branch `{repo.default_branch}`")
    try:
        gitops.refuse_shallow(repo)
    except WorktreeError as exc:
        raise StackRefused(
            "shallow_repo",
            f"the local repository is shallow: {str(exc)[:300]}",
            "run `git fetch --unshallow` in the repository (or remove a planted "
            ".git/shallow after reviewing it), then try again",
        ) from None
    prs: list[SnapshotPr] = []
    for position, m in enumerate(metas, 1):
        head = _fetched(heads.get(m.number), f"PR #{m.number}")
        tip = _fetched(
            tips[position - 1] if position <= len(tips) else None,
            f"PR #{m.number}'s base `{m.base_ref}`",
        )
        if head != m.head_sha:
            raise Moved(m.number)
        if position == 1:
            # Verify the PR's own commits before merge-base reads them.
            _verify(repo, m.number, head, "--not", tip)
            diff_base = gitops._sha(gitops._read(repo, "merge-base", tip, head))
        else:
            prev = prs[-1]
            if tip != prev.head_sha:
                raise RefLag(m.number, prev.number)
            _verify(repo, m.number, head, "--not", prev.head_sha)
            if not gitops.is_ancestor(repo, prev.head_sha, head):
                raise StackRefused(
                    "not_restacked",
                    f"PR #{m.number} is not based on the current head of "
                    f"PR #{prev.number} (`{prev.head_sha[:7]}`)",
                    "restack the PRs above it (for example `git rebase "
                    "--update-refs`), push, and try again",
                )
            diff_base = prev.head_sha
        if diff_base == head:
            raise StackRefused(
                "empty_pr",
                f"PR #{m.number} has no commits of its own",
                "remove it from the list",
            )
        if position == 1:
            _verify(repo, m.number, f"{diff_base}..{head}")  # exactly what is measured
        commits, total = commits_in(repo, diff_base, head, max_commits)
        files = _numstat(gitops._read(repo, "diff", *_DIFF, diff_base, head, "--"))
        # M4S final fix E: the reviewing agent's configuration only; a stack
        # review never runs CI, so CI and automation paths raise no gate.
        config, _ci = gitops.config_paths_by_kind(
            repo,
            diff_base,
            head,
            [f.path for f in files],  # every path
        )
        # end M4S final fix E
        prs.append(
            SnapshotPr(
                position=position,
                meta=m,
                base_sha=tip,
                diff_base_sha=diff_base,
                commits=commits,
                commits_total=total,
                files=tuple(files[: max(0, max_files)]),
                files_total=len(files),
                insertions=sum(f.added or 0 for f in files),
                deletions=sum(f.deleted or 0 for f in files),
                agent_config_paths=tuple(config),
            )
        )
    top = prs[-1].head_sha
    # C1: everything the reviewers' checkouts carry that the default branch
    # does not, object-verified first (it is read below).
    _verify(repo, metas[0].number, top, "--not", trusted)
    floor = gitops._sha(gitops._read(repo, "merge-base", trusted, top))
    # M4S final fix E: agent configuration only, as for each PR above.
    below, _ci = gitops.config_paths_by_kind(
        repo,
        floor,
        top,
        [
            f.path
            for f in _numstat(gitops._read(repo, "diff", *_DIFF, floor, top, "--"))
        ],
    )
    # end M4S final fix E
    combined_base = prs[0].diff_base_sha
    trusted_base = gitops._sha(gitops._read(repo, "merge-base", trusted, combined_base))
    paths = tuple(sorted({p for pr in prs for p in pr.agent_config_paths} | set(below)))
    return TakenSnapshot(
        id=snap_id,
        repo_slug=slug,
        prs=tuple(prs),
        base_ref=metas[0].base_ref,
        base_sha=prs[0].base_sha,
        combined_base_sha=prs[0].diff_base_sha,
        top_head_sha=prs[-1].head_sha,
        agent_config_paths=paths,
        digest=snapshot_digest(slug, prs),
        trusted_base_sha=trusted_base,
    )


class RepoGitFacts:
    """The git questions check_stack_verdict asks (Task 6's GitFacts
    protocol). Blocking. A bad SHA, an unknown object or a git failure is
    "no" (exists_at, in_range) or "not checked" (line_count), never a raise."""

    def __init__(self, repo: RepoConfig) -> None:
        self.repo = repo

    def exists_at(self, sha: str, path: str) -> bool:
        try:
            return gitops.exists_at(self.repo, sha, path)
        except (WorktreeError, ValueError):
            return False

    def line_count(self, sha: str, path: str) -> int | None:
        try:
            text = gitops.show_at(self.repo, sha, path, LINE_CAP)
        except (WorktreeError, ValueError):
            return None
        if text is None:
            return None  # binary, over the cap, or missing: lines are not checked
        return text.count("\n") + (0 if not text or text.endswith("\n") else 1)

    def in_range(self, sha: str, base: str, head: str) -> bool:
        try:
            return gitops.is_ancestor(self.repo, sha, head) and not gitops.is_ancestor(
                self.repo, sha, base
            )
        except (WorktreeError, ValueError):
            return False
