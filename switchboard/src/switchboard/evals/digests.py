"""Prompt digests (P3 Task 8): the label every agent run carries, and the
`prompts_digest` the eval fingerprint (Task 5) reports.

`prompts_digest(personas)` is a sha256 over the packaged `workflow/prompts/**`
files, `workflow/prompting.py`, and the persona rows given (their JSON text, in
sorted order). A run label passes its own persona snapshot; a fingerprint
passes every persona row in use. Paths are hashed with their contents, so a
rename changes the digest as an edit does.
"""

import hashlib
from collections.abc import Iterable
from functools import cache
from pathlib import Path

DIGEST_PREFIX = "sha256:"
_WORKFLOW = Path(__file__).resolve().parent.parent / "workflow"


def _files(workflow_dir: Path) -> list[Path]:
    prompts = workflow_dir / "prompts"
    found = [p for p in prompts.rglob("*") if p.is_file()] if prompts.is_dir() else []
    found = [p for p in found if "__pycache__" not in p.parts]
    code = workflow_dir / "prompting.py"
    if code.is_file():
        found.append(code)
    return sorted(found, key=lambda p: p.relative_to(workflow_dir).as_posix())


def _hash(workflow_dir: Path, personas: tuple[str, ...]) -> str:
    h = hashlib.sha256()
    for p in _files(workflow_dir):
        rel = p.relative_to(workflow_dir).as_posix()
        h.update(f"file {rel}\n".encode())
        h.update(hashlib.sha256(p.read_bytes()).digest() + b"\n")
    for text in sorted(personas):
        h.update(b"persona\n" + hashlib.sha256(text.encode()).digest() + b"\n")
    return DIGEST_PREFIX + h.hexdigest()


@cache
def _packaged(personas: tuple[str, ...]) -> str:
    return _hash(_WORKFLOW, personas)


def prompts_digest(
    personas: Iterable[str] = (), *, workflow_dir: Path | None = None
) -> str:
    """The digest over the prompt files and the given persona rows (JSON
    texts). `workflow_dir` is for tests; the packaged one is cached."""
    rows = tuple(personas)
    if workflow_dir is not None:
        return _hash(workflow_dir, rows)
    return _packaged(rows)


def persona_digest(persona_json: str) -> str:
    """The digest of one run's own persona row."""
    return DIGEST_PREFIX + hashlib.sha256(persona_json.encode()).hexdigest()
