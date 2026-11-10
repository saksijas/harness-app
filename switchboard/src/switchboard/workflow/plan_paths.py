"""Where a repo keeps its plans (and specs): the one answer the docs PR
(workflow/docs_pr.py), a composed task's plan approval (compose/approval.py)
and a composed build agent's first prompt (compose/agents.py) share, so the
brief and the approval check never disagree.

Per repo, at a commit, in this order:

1. `plan_docs_dir` in repos.yaml (source "config");
2. the repo's own rule in its root AGENTS.md, else its root CLAUDE.md: a
   path whose last part is `plans` (and one whose last part is `specs`),
   e.g. "plans under docs/superpowers/plans/". Read conservatively: a file
   naming two different plans folders gives no rule, and only plain
   repo-relative paths count (no '..', not absolute, not `.git`; source the
   file's name);
3. the default: docs/superpowers/specs when the commit has it, else
   docs/plans (source "default").

Blocking git IO (call it from a thread); never raises.
"""

import re
from dataclasses import dataclass

from switchboard.config import RepoConfig, plan_dir_or_none
from switchboard.workflow import gitops

SUPERPOWERS_DIR = "docs/superpowers/specs"
FALLBACK_DIR = "docs/plans"
RULE_FILES = ("AGENTS.md", "CLAUDE.md")
FILE_CAP = 32 * 1024  # bytes, as workflow/repo_instructions reads them
_TOKEN = re.compile(r"[A-Za-z0-9._/~-]+")


@dataclass(frozen=True)
class PlanPaths:
    plans_dir: str
    specs_dir: str | None
    source: str  # "config", "AGENTS.md", "CLAUDE.md" or "default"


def parse_rule(text: str) -> tuple[str | None, str | None]:
    """(plans_dir, specs_dir) a project's AGENTS.md or CLAUDE.md names, each
    None when it names none, or more than one, plain repo-relative folder
    ending in `plans` (`specs`)."""
    found: dict[str, set[str]] = {"plans": set(), "specs": set()}
    for token in _TOKEN.findall(text):
        if "/" not in token:
            continue
        token = token.rstrip(".")
        if token.startswith("./"):
            token = token[2:]
        kind = token.rstrip("/").rpartition("/")[2].casefold()
        if kind not in found:
            continue
        folder = plan_dir_or_none(token)
        if folder is not None:
            found[kind].add(folder)
    plans, specs = (
        next(iter(found[k])) if len(found[k]) == 1 else None for k in ("plans", "specs")
    )
    return plans, specs


def resolve_plan_paths(repo: RepoConfig, sha: str | None) -> PlanPaths:
    """The repo's plans folder (and specs folder, when its rule names one)
    at commit `sha`; see the module docstring."""
    if repo.plan_docs_dir:
        return PlanPaths(repo.plan_docs_dir, None, "config")
    if sha is None or not gitops.HEX40.fullmatch(sha):
        return PlanPaths(FALLBACK_DIR, None, "default")
    for name in RULE_FILES:
        text = gitops.show_at(repo, sha, name, FILE_CAP)
        if text is None:
            continue
        plans, specs = parse_rule(text)
        if plans is not None:
            return PlanPaths(plans, specs, name)
    code, out, _ = gitops._git_raw(repo, ["cat-file", "-t", f"{sha}:{SUPERPOWERS_DIR}"])
    if code == 0 and out.strip() == "tree":
        return PlanPaths(SUPERPOWERS_DIR, None, "default")
    return PlanPaths(FALLBACK_DIR, None, "default")


def brief_line(paths: PlanPaths) -> str:
    """A build agent's line: where its plan files go."""
    specs = f" (and specs under {paths.specs_dir}/)" if paths.specs_dir else ""
    return (
        f"Write plan files under {paths.plans_dir}/{specs}, committed in your "
        f"worktree. Plans elsewhere are refused at approval."
    )
