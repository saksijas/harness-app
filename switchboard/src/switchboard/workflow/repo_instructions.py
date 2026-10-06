"""The repository's own agent instructions, read by Core at a trusted commit
and given to agents as fenced data (M4S Task 19).

No agent session loads the checkout's CLAUDE.md, AGENTS.md, rules or skills
any more (runtimes/repo_context): a builder writes its worktree, and a
reviewer's checkout is the builder's (or a PR author's) commit. The
conventions still reach every role that used to load them, as the
`repo_instructions_untrusted` section of its prompt, read here with M4's
pinned readers (`git cat-file` on the commit, never the worktree):

- a delivery step: the workflow's start SHA (workflow/agent_steps.py);
- a stack review step: M4b's trusted merge-base (workflow/stack/steps.py);
- a manual run: the default branch's remote-tracking ref, or the repo's
  local default branch when there is none (core/runs.py).

What is read: CLAUDE.md, .claude/CLAUDE.md, AGENTS.md, AGENTS.override.md,
up to MAX_RULES `.claude/rules/*.md`, and the SKILL.md of the skills
repos.yaml maps to the role (and `qa` for builds), from `.claude/skills` for
Claude and `.agents/skills` for Codex. Only regular files are read; a
symlink is named, never followed; a file over FILE_CAP bytes, binary or not
UTF-8 is named, never read; the whole section stays near TOTAL_CAP
characters. No file at all: no section. A commit that cannot be read: no
section (never a failed step). Never raises.
"""

import logging
import re
from collections.abc import Sequence

from switchboard.config import RepoConfig
from switchboard.core.personas import SKILL_RE
from switchboard.workflow import gitops

log = logging.getLogger(__name__)

LABEL = "repo_instructions_untrusted"
ROOT_FILES = ("CLAUDE.md", ".claude/CLAUDE.md", "AGENTS.md", "AGENTS.override.md")
RULES_DIR = ".claude/rules"
SKILL_DIRS = {"claude": ".claude/skills", "codex": ".agents/skills"}
FILE_CAP = 32 * 1024  # bytes per file
TOTAL_CAP = 40_000  # characters of the section (prompting.MAX_DATA is 120k)
MAX_RULES = 20
MAX_NOTE = 400  # characters of the closing "not included" line
SHA_RE = re.compile(r"^[0-9a-f]{40}$")
REGULAR = ("100644", "100755")
SYMLINK = "120000"
# The agent-config gate's line (channels/render.py, workflow/stack/kind.py):
# what a change to these files does once it merges.
GATE_EFFECT = (
    "Agents in this repo will follow these instructions, from the base branch "
    "after merge."
)


def skills_for(repo: RepoConfig, role: str, *, qa: bool = False) -> tuple[str, ...]:
    """The skills repos.yaml maps to `role` (and `qa`, for a build), once."""
    names = [repo.roles.get(role)] + ([repo.roles.get("qa")] if qa else [])
    return tuple(dict.fromkeys(n for n in names if n))


def _entries(repo: RepoConfig, sha: str, paths: Sequence[str]) -> list[tuple]:
    """(mode, size or None, path) for each tree entry `git ls-tree` finds
    for `paths` at `sha`. ValueError when the tree cannot be listed."""
    code, out, _err = gitops._git_raw(repo, ["ls-tree", "-z", "-l", sha, "--", *paths])
    if code != 0:
        raise ValueError(f"git ls-tree failed at {sha[:12]}")
    found = []
    for record in out.split("\0"):
        meta, tab, path = record.partition("\t")
        if not tab:
            continue
        fields = meta.split()
        if len(fields) != 4:
            continue
        mode, _kind, _obj, size = fields
        found.append((mode, int(size) if size.isdigit() else None, path))
    return found


def _block(repo: RepoConfig, sha: str, entry: tuple, heading: str) -> str:
    mode, size, path = entry
    if mode == SYMLINK:
        return f"--- {heading} --- (not included: a symlink, never followed)"
    if mode not in REGULAR:
        return f"--- {heading} --- (not included: not a regular file)"
    if size is None or size > FILE_CAP:
        return f"--- {heading} --- (not included: larger than {FILE_CAP // 1024} KB)"
    text = gitops.show_at(repo, sha, path, FILE_CAP)
    if text is None:
        return f"--- {heading} --- (not included: not UTF-8 text)"
    return f"--- {heading} ---\n{text.rstrip()}"


def read_at(
    repo: RepoConfig,
    sha: str | None,
    *,
    skills: Sequence[str] = (),
    runtime: str = "claude",
) -> str | None:
    """The section's text for `repo` at commit `sha`, or None (no file, or
    the commit cannot be read). Blocking git IO; never raises."""
    if not isinstance(sha, str) or not SHA_RE.fullmatch(sha):
        return None
    try:
        return _read(repo, sha, skills, runtime)
    except Exception as exc:  # a step must never fail on this
        log.warning("repo instructions of %s at %s: %r", repo.alias, sha[:12], exc)
        return None


def _read(
    repo: RepoConfig, sha: str, skills: Sequence[str], runtime: str
) -> str | None:
    if gitops._read(repo, "cat-file", "-t", sha) != "commit":
        return None
    blocks: list[tuple[str, tuple, str]] = []  # (heading, entry, path)
    by_path = {e[2]: e for e in _entries(repo, sha, ROOT_FILES)}
    blocks += [(p, by_path[p], p) for p in ROOT_FILES if p in by_path]
    rules = sorted(
        (e for e in _entries(repo, sha, [RULES_DIR + "/"]) if e[2].endswith(".md")),
        key=lambda e: e[2],
    )
    blocks += [(e[2], e, e[2]) for e in rules[:MAX_RULES]]
    skill_dir = SKILL_DIRS.get(runtime, SKILL_DIRS["claude"])
    for name in dict.fromkeys(skills):
        if not SKILL_RE.fullmatch(name):
            continue
        path = f"{skill_dir}/{name}/SKILL.md"
        for entry in _entries(repo, sha, [path]):
            if entry[2] == path:
                heading = (
                    f"{path} (the repository skill `{name}`, mapped to this role "
                    "in repos.yaml)"
                )
                blocks.append((heading, entry, path))
    if not blocks:
        return None
    out = [
        f"Read by Switchboard from commit {sha} (the trusted base), never from "
        "your checkout."
    ]
    size = len(out[0])
    left: list[str] = []
    for heading, entry, path in blocks:
        if left:
            left.append(path)
            continue
        block = _block(repo, sha, entry, heading)
        if size + len(block) + 2 > TOTAL_CAP:
            left.append(path)
            continue
        out.append(block)
        size += len(block) + 2
    if len(rules) > MAX_RULES:
        left += [e[2] for e in rules[MAX_RULES:]]
    if left:
        note = (
            f"--- not included (the section's limit is {TOTAL_CAP} characters "
            f"and {MAX_RULES} rule files): " + ", ".join(left)
        )
        out.append(note if len(note) <= MAX_NOTE else note[: MAX_NOTE - 3] + "...")
    return "\n\n".join(out)


def manual_base(repo: RepoConfig) -> str | None:
    """A manual run's trusted commit: the default branch's remote-tracking
    ref, else the local default branch (core.mcp_pins.default_rev); None
    when neither exists."""
    from switchboard.core.mcp_pins import default_rev  # mcp_pins imports gitops

    try:
        return default_rev(repo)[1]
    except Exception:
        return None


def manual_section(repo: RepoConfig, *, role: str, runtime: str) -> str | None:
    """The fenced section for a manual run's first prompt, or None."""
    from switchboard.workflow.prompting import fence

    text = read_at(
        repo,
        manual_base(repo),
        skills=skills_for(repo, role, qa=role == "build"),
        runtime=runtime,
    )
    return fence(LABEL, text) if text else None
