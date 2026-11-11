"""What a review knows, and which release it is.

* The review method and per-repository checklists ship with Switchboard, in
  ``switchboard/prompts/pr-review/`` (``SKILL.md``, ``references/``); an
  operator may override a reference under ``<state dir>/pr-review/data/``.
* The target repository's own guidance is read at the PR's merge base
  (:mod:`switchboard.pr_review.workspace`), so a PR can never
  rewrite the rules it is reviewed against.
* A **release** is content-addressed: the hash of this package's source,
  the prompts, the execution profile and the repository's rules. A change
  to any of them is a new release, so "same head, same release" dedup
  never hides a changed review.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Final

from pydantic import BaseModel

#: The packaged review knowledge (SKILL.md and references/).
PROMPTS_DIR: Final = Path(__file__).resolve().parent.parent / "prompts" / "pr-review"
#: Operator-local reference overrides live under ``<state dir>/pr-review/data``.
LOCAL_REFERENCES: Final = Path("references")


def local_data_root(state_dir: Path) -> Path:
    return state_dir / "pr-review" / "data"


_FRONTMATTER = re.compile(r"^---\n.*?\n---\n+", re.DOTALL)
_PACKAGE_DIR: Final = Path(__file__).resolve().parent

# The target repository's guidance paths are configuration (INFRA-890):
# ``rules.<owner/repo>.guidance_paths`` in ``config/pr-review.yaml``.


class KnowledgeError(ValueError):
    """The review knowledge is missing or malformed; the review cannot run."""


@dataclass(frozen=True)
class Knowledge:
    method: str
    repo_checklist: str
    calibration: str
    prompts_hash: str


def _digest_tree(root: Path) -> str:
    digest = hashlib.sha256()
    for path in sorted(p for p in root.rglob("*") if p.is_file()):
        if "__pycache__" in path.parts:
            continue
        digest.update(path.relative_to(root).as_posix().encode())
        digest.update(b"\0")
        digest.update(path.read_bytes())
        digest.update(b"\0")
    return digest.hexdigest()


def code_hash() -> str:
    """The hash of this package's own source files."""

    digest = hashlib.sha256()
    for path in sorted(_PACKAGE_DIR.glob("*.py")):
        digest.update(path.name.encode())
        digest.update(b"\0")
        digest.update(path.read_bytes())
    return digest.hexdigest()


def _prompts_hash(state_dir: Path, root: Path) -> str:
    """The digest of the review prompts: the tracked tree, plus -- only
    when it exists -- the ``local/`` references directory (INFRA-890), so
    a deployment with no ``local/`` keeps its exact hash."""

    tracked = _digest_tree(root)
    local_refs = local_data_root(state_dir) / LOCAL_REFERENCES
    if not local_refs.is_dir():
        return tracked
    joined = f"{tracked}\0local\0{_digest_tree(local_refs)}"
    return hashlib.sha256(joined.encode()).hexdigest()


def load_knowledge(
    state_dir: Path, repo_name: str, *, prompts_root: Path = PROMPTS_DIR
) -> Knowledge:
    root = prompts_root
    if not root.is_dir():
        raise KnowledgeError(f"review knowledge missing: {root}")

    def read(relative: str) -> str:
        path = root / relative
        if relative.startswith("references/"):
            # INFRA-890: a reference under local/ (project data) wins.
            override = local_data_root(state_dir) / relative
            if override.is_file():
                path = override
        try:
            text = path.read_text(encoding="utf-8")
        except OSError as error:
            raise KnowledgeError(
                f"review knowledge missing: {path} ({error})"
            ) from None
        if not text.strip():
            raise KnowledgeError(f"review knowledge empty: {path}")
        return text

    skill = read("SKILL.md")
    if not _FRONTMATTER.match(skill):
        raise KnowledgeError(f"{root / 'SKILL.md'}: no frontmatter block")
    return Knowledge(
        method=_FRONTMATTER.sub("", skill, count=1),
        repo_checklist=read(f"references/{repo_name}.md"),
        calibration=read(f"references/calibration-{repo_name}.md"),
        prompts_hash=_prompts_hash(state_dir, root),
    )


def rules_digest(rules: BaseModel) -> str:
    """A stable digest of one repository's resolved review rules."""
    return hashlib.sha256(rules.model_dump_json().encode()).hexdigest()[:16]


def release_id(*, code: str, prompts: str, profile: str, rules: str) -> str:
    joined = f"code={code}\nprompts={prompts}\nprofile={profile}\nrules={rules}\n"
    return hashlib.sha256(joined.encode()).hexdigest()[:16]
