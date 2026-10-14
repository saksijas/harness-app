"""Prompt digests (P3 Task 8, Ruling R4): the labels every agent run carries.

`prompt_files_digest()` is a sha256 over the packaged `workflow/prompts/**`
files and `workflow/prompting.py` only; no personas. Paths are hashed with
their contents, so a rename changes the digest as an edit does. A run's
`prompt_digest` is this value, so two runs with different personas share it.
The eval fingerprint (Task 5) calls the same function and records its own
persona-set digest beside it.

`persona_digest(persona_json)` hashes one run's `PersonaSnapshot.to_json()`;
a run carries it as `persona_digest`.

`prwatch/prompts/judge-v1.md` is deliberately outside the digest: it is the
PR-watcher's judge prompt, not an agent-run prompt.
"""

import hashlib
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


def _hash(workflow_dir: Path) -> str:
    h = hashlib.sha256()
    for p in _files(workflow_dir):
        rel = p.relative_to(workflow_dir).as_posix()
        h.update(f"file {rel}\n".encode())
        h.update(hashlib.sha256(p.read_bytes()).digest() + b"\n")
    return DIGEST_PREFIX + h.hexdigest()


@cache
def _packaged() -> str:
    return _hash(_WORKFLOW)


def prompt_files_digest(*, workflow_dir: Path | None = None) -> str:
    """The digest over the prompt files alone (no personas). `workflow_dir`
    is for tests; the packaged one is cached."""
    if workflow_dir is not None:
        return _hash(workflow_dir)
    return _packaged()


def persona_digest(persona_json: str) -> str:
    """The digest of one run's persona snapshot JSON."""
    return DIGEST_PREFIX + hashlib.sha256(persona_json.encode()).hexdigest()
