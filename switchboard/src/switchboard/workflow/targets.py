"""A delivery that continues an existing branch or pull request
(`create_delivery`'s `target`): resolved and checked before anything is
written.

- `{"pr": N}`: an OPEN pull request of the delivery's own repo, from a
  branch of that repo (never a fork), whoever opened it. Switchboard pushes
  to its branch (fast-forward only, never forced) and adopts that PR instead
  of opening another (publication._pr, `kv['workflow.target_pr.<wf_id>']`).
- `{"branch": name}`: a branch on GitHub that is not the repo's default
  branch and has no open PR (Switchboard opens exactly one, from it).

Either way the plan checkout and build worktree start at the branch's head
(fetched and compared with what GitHub reported), and the trusted base every
guard compares with (`workflows.start_sha`) is the merge-base of that head
with the base branch: a commit on the target branch (as in fix deliveries,
ruling R7). No other open delivery may use the branch.

Refusals are AdmissionRefused with Switchboard's own words: PR numbers and
the repo alias, never GitHub's text (branch names, titles).
"""

import asyncio
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from switchboard.core.github import GitHubError
from switchboard.core.snapshot import OPEN_WORKFLOWS
from switchboard.core.worktrees import WorktreeError
from switchboard.workflow import github_pr, gitops, records
from switchboard.workflow.intake import TARGET_PR_KV, AdmissionRefused

if TYPE_CHECKING:
    from switchboard.workflow.engine import DeliveryEngine

HEAD_REF_PREFIX = "refs/switchboard/pr-head/"  # Core's own refs for the heads
_FIX_DOCTOR = "check `switchboard doctor` (github auth) and try again"


@dataclass(frozen=True)
class Target:
    branch: str
    base_ref: str
    head_sha: str
    start_sha: str
    pr_number: int | None


def parse(raw: Any, config: Any, alias: str) -> dict[str, Any]:
    """The target argument checked for shape: {"pr": N} (N from alias#N,
    owner/repo#N or a github.com link of the repo's own slug) or
    {"branch": name}. AdmissionRefused for anything else."""
    from switchboard.orchestrator import repo_tools
    from switchboard.prwatch import gh_reads

    if not isinstance(raw, dict) or len(raw) != 1 or set(raw) - {"pr", "branch"}:
        raise AdmissionRefused(
            "target must be exactly one of {pr: ...} or {branch: ...}",
            "pass the PR as alias#N or the branch name",
        )
    try:
        repo = config.repo(alias)
    except KeyError:
        raise AdmissionRefused(
            f"repo {alias!r} is not registered", "use a configured repo alias"
        ) from None
    if not repo.github:
        raise AdmissionRefused(
            f"repo {alias} has no GitHub slug", "a target needs a GitHub repo"
        )
    if "branch" in raw:
        name = raw["branch"]
        if not isinstance(name, str) or not name.strip():
            raise AdmissionRefused("target.branch must be a branch name", "fix it")
        try:
            return {"branch": gitops._branch(name.strip())}
        except ValueError:
            raise AdmissionRefused(
                "target.branch is not a branch name Switchboard can use",
                "check the name with the user",
            ) from None
    ref = raw["pr"]
    if isinstance(ref, int) and not isinstance(ref, bool) and ref > 0:
        return {"pr": ref}
    if not isinstance(ref, str) or len(ref) > 300:
        raise AdmissionRefused("target.pr must be a pull request reference", "fix it")
    text = ref.strip()
    if text.isdigit() and int(text) > 0:
        return {"pr": int(text)}
    got = repo_tools.pr_ref(config, text)
    try:
        slug, number = (got[0], got[1]) if got else gh_reads.parse_pr_url(text)
    except ValueError:
        raise AdmissionRefused(
            "target.pr is not a pull request reference",
            "pass alias#N, owner/repo#N or the PR's github.com link",
        ) from None
    if slug.casefold() != repo.github.casefold():
        raise AdmissionRefused(
            f"the pull request is in another repo than {alias}",
            "pass repo as the PR's own registered repo",
        )
    return {"pr": int(number)}


def _in_use(engine: "DeliveryEngine", slug: str, branch: str) -> str | None:
    for wf in records.workflows_with_status(engine.core, OPEN_WORKFLOWS):
        if wf.repo_slug.casefold() == slug.casefold() and wf.branch == branch:
            return wf.task_id
    return None


async def resolve(engine: "DeliveryEngine", alias: str, target: dict) -> Target:
    """The checked target (parse's output) or AdmissionRefused. Git and gh
    run in threads; nothing is written to Core."""
    repo = engine.config.repo(alias)
    slug = str(repo.github)
    default = repo.default_branch
    if engine.github is None:
        raise AdmissionRefused("GitHub is not configured in this daemon", _FIX_DOCTOR)
    number: int | None = target.get("pr")
    pr_head: str | None = None
    if number is not None:
        url = f"https://github.com/{slug}/pull/{number}"
        try:
            pr = await github_pr.view_pr(
                engine.github, url=url, slug=slug, runner=engine.gh_runner, target=True
            )
        except GitHubError:
            raise AdmissionRefused(
                f"Switchboard could not read PR #{number} of {alias} from GitHub",
                "check the number with the user, or " + _FIX_DOCTOR,
            ) from None
        if pr.state != "OPEN":
            raise AdmissionRefused(
                f"PR #{number} is {pr.state.lower()}", "target an open pull request"
            )
        owner = slug.split("/", 1)[0].casefold()
        if pr.cross_repo or (pr.head_owner or owner).casefold() != owner:
            raise AdmissionRefused(
                f"PR #{number} comes from a fork (another repository); Switchboard "
                f"pushes only to branches of {alias}",
                "ask the PR's author to push to a branch of the repo itself",
            )
        try:
            branch = gitops._branch(str(pr.head_ref))
            base = gitops._branch(str(pr.base_ref))
        except ValueError:
            raise AdmissionRefused(
                f"PR #{number}'s branches are not names Switchboard can use",
                "target another pull request",
            ) from None
        if branch in (default, base):
            raise AdmissionRefused(
                f"PR #{number} comes from the repo's default branch or its own base",
                "Switchboard never pushes to the default branch",
            )
        pr_head = pr.head_sha
    else:
        branch, base = target["branch"], default
        if branch == default:
            raise AdmissionRefused(
                "target.branch is the repo's default branch",
                "Switchboard never pushes to the default branch; name another",
            )
    if (other := _in_use(engine, slug, branch)) is not None:
        raise AdmissionRefused(
            f"another open delivery ({other}) already uses that branch",
            "follow that delivery, or cancel it first",
        )
    auth = await engine.remote_auth()
    if number is None:
        try:
            remote = await asyncio.to_thread(gitops.ls_remote, auth, repo, slug, branch)
        except (WorktreeError, OSError, ValueError):
            raise AdmissionRefused(
                f"Switchboard could not read {alias}'s branches", _FIX_DOCTOR
            ) from None
        if remote is None:
            raise AdmissionRefused(
                "target.branch does not exist on GitHub",
                "check the name with the user (it must be pushed first)",
            )
        try:
            login = await github_pr.gh_login(engine.github, runner=engine.gh_runner)
            listed = await github_pr.list_prs(
                engine.github,
                slug=slug,
                head=branch,
                base=None,
                runner=engine.gh_runner,
            )
            into_base = await github_pr.list_prs(
                engine.github,
                slug=slug,
                head=branch,
                base=base,
                runner=engine.gh_runner,
            )
        except GitHubError:
            raise AdmissionRefused(
                f"Switchboard could not list {alias}'s pull requests", _FIX_DOCTOR
            ) from None
        owner = slug.split("/", 1)[0].casefold()
        ours = [p for p in listed if (p.head_owner or owner).casefold() == owner]
        # any open PR of the branch (into any base) is the one to continue
        if open_ := [p for p in ours if p.state == "OPEN"]:
            mine = " (opened by Switchboard)" if open_[0].author == login else ""
            raise AdmissionRefused(
                f"that branch already has open PR #{open_[0].number}{mine}",
                f"pass target {{pr: {open_[0].number}}} to continue it",
            )
        # an earlier, closed PR into the base would block the one PR
        # Switchboard opens (exactly one PR per branch, publication._pr)
        same = [p for p in into_base if (p.head_owner or owner).casefold() == owner]
        if old := [p for p in same if p.state != "OPEN"]:
            raise AdmissionRefused(
                f"that branch already had PR #{old[0].number} "
                f"({old[0].state.lower()}); Switchboard opens exactly one PR per "
                "branch",
                "target a new branch, or reopen that PR and target {pr: N}",
            )
    try:
        head = await asyncio.to_thread(
            gitops.fetch_target, auth, repo, slug, branch, HEAD_REF_PREFIX
        )
        fetched = await asyncio.to_thread(gitops.fetch_target, auth, repo, slug, base)
    except (WorktreeError, OSError, ValueError):
        raise AdmissionRefused(
            f"Switchboard could not fetch the target from {alias}", _FIX_DOCTOR
        ) from None
    if pr_head is not None and head.target_sha != pr_head:
        raise AdmissionRefused(
            f"PR #{number}'s head moved while Switchboard read it", "try again"
        )
    try:
        start = await asyncio.to_thread(
            gitops.merge_base, repo, head.target_sha, fetched.target_sha
        )
    except (WorktreeError, ValueError):
        raise AdmissionRefused(
            "the target has no common history with the base branch",
            "target a branch made from the repo's base branch",
        ) from None
    return Target(branch, base, head.target_sha, start, number)


def target_pr(core: Any, wf_id: str) -> int | None:
    """The PR a targeted delivery adopts (None: it opens its own)."""
    import json

    raw = core.get_kv(TARGET_PR_KV + wf_id)
    if raw is None:
        return None
    try:
        number = json.loads(raw).get("number")
    except (ValueError, AttributeError):
        return None
    return number if isinstance(number, int) else None
