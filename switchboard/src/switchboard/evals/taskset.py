"""The eval task set: its format, digests and `check` (P3 Task 1).

Layout (followup 008 §3.1):

    <set>/set.yaml                 name, version, split_frozen_at,
                                   held_out_digest, gate_paths, defaults
    <set>/tasks/<id>/task.yaml
    <set>/tasks/<id>/accept/       the hidden overlay (a delivery task)
    <set>/tasks/<id>/<reference>   a review task's reference file

Nothing here runs an agent, writes anything or reads the live state: loading
and checking are pure reads of the set and of `git cat-file` in the repos.
"""

import hashlib
import json
import os
import re
import subprocess
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

SHA = re.compile(r"[0-9a-f]{40}")
TASK_ID = re.compile(r"[a-z0-9][a-z0-9._-]*")
DIGEST_PREFIX = "sha256:"
# P3 Task 4 (R12): the merge commit's lockfiles and requirements files, which
# the scorer's warm step installs; outside `accept/`, never in a workspace.
REFERENCE_DEPS = "reference_deps"
# Root files that declare dependencies the offline sandbox cannot fetch.
LOCKFILES = (
    "uv.lock",
    "poetry.lock",
    "Pipfile.lock",
    "package-lock.json",
    "pnpm-lock.yaml",
    "yarn.lock",
    "Cargo.lock",
    "go.sum",
    "Gemfile.lock",
)
# The manifests a lockfile needs to be installed from (R17).
LOCK_MANIFESTS = {
    "uv.lock": ("pyproject.toml",),
    "poetry.lock": ("pyproject.toml",),
    "Pipfile.lock": ("Pipfile",),
    "package-lock.json": ("package.json",),
    "yarn.lock": ("package.json",),
    "pnpm-lock.yaml": ("package.json",),
    "Cargo.lock": ("Cargo.toml",),
    "Gemfile.lock": ("Gemfile",),
    "go.sum": ("go.mod",),
}
# Python manifests stored when the merge changed their declared
# dependencies, even with no lockfile (R17).
PY_MANIFESTS = ("pyproject.toml", "setup.cfg")
DEP_MANIFESTS = frozenset(
    {m for ms in LOCK_MANIFESTS.values() for m in ms} | set(PY_MANIFESTS)
)


def is_dep_file(name: str) -> bool:
    """A root file naming dependencies: a lockfile or `requirements*.txt`."""
    return name in LOCKFILES or (
        name.startswith("requirements") and name.endswith(".txt")
    )


def reference_dep_names(root_files: Iterable[str]) -> list[str]:
    """Of a commit's root files, the ones a warm step installs from: its
    dependency files plus the manifests their lockfiles need."""
    names = set(root_files)
    keep = {n for n in names if is_dep_file(n)}
    keep |= {m for n in keep for m in LOCK_MANIFESTS.get(n, ()) if m in names}
    return sorted(keep)


# end P3 Task 4


class SetError(Exception):
    """The set itself cannot be read (no set.yaml, not valid YAML or schema)."""


@dataclass(frozen=True)
class Problem:
    where: str  # a task id, or "set"
    kind: str  # schema | duplicate_id | start_sha | repo | overlay_escape | held_out
    message: str

    def __str__(self) -> str:
        return f"{self.where}: {self.kind}: {self.message}"


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Validation(_Strict):
    commands: list[str] = Field(min_length=1)


class Accept(_Strict):
    commands: list[str] = Field(min_length=1)
    done: str = Field(min_length=1)


class PullRequest(_Strict):
    slug: str = Field(pattern=r"^[\w.-]+/[\w.-]+$")
    number: int = Field(gt=0)
    head_sha: str
    reference_file: str = Field(min_length=1)

    @field_validator("head_sha")
    @classmethod
    def _sha(cls, v: str) -> str:
        if not SHA.fullmatch(v):
            raise ValueError("must be 40 lowercase hex characters")
        return v


class TaskSpec(_Strict):
    id: str
    kind: Literal["delivery", "review"]
    repo: str = Field(min_length=1)
    start_sha: str
    split: Literal["dev", "held_out"]
    difficulty: str = Field(min_length=1)
    source: str = Field(min_length=1)
    brief: str = Field(min_length=1)
    validation: Validation
    accept: Accept | None = None
    pr: PullRequest | None = None
    budget: dict[str, Any] | None = None
    personas: list[str] | None = None
    answers: dict[str, Any] | None = None
    nondeterminism: str | None = None
    # P3 Task 4 (R12): the reference solution (a harvested PR's merge commit)
    merge_sha: str | None = None
    # end P3 Task 4

    @field_validator("id")
    @classmethod
    def _id(cls, v: str) -> str:
        if not TASK_ID.fullmatch(v):
            raise ValueError("must be lowercase letters, digits, '.', '_' or '-'")
        return v

    @field_validator("start_sha", "merge_sha")  # P3 Task 4: and merge_sha
    @classmethod
    def _sha(cls, v: str | None) -> str | None:
        if v is not None and not SHA.fullmatch(v):
            raise ValueError("must be 40 lowercase hex characters")
        return v

    def model_post_init(self, _ctx: Any) -> None:
        if self.kind == "delivery" and (self.accept is None or self.pr is not None):
            raise ValueError("a delivery task needs `accept` and no `pr`")
        if self.kind == "review" and (self.pr is None or self.accept is not None):
            raise ValueError("a review task needs `pr` and no `accept`")


class SetSpec(_Strict):
    name: str = Field(min_length=1)
    version: int = Field(ge=1)
    split_frozen_at: datetime | None = None
    held_out_digest: str
    gate_paths: list[str] = Field(default_factory=list)
    defaults: dict[str, Any] = Field(default_factory=dict)

    @field_validator("split_frozen_at", mode="before")
    @classmethod
    def _when(cls, v: Any) -> Any:
        if isinstance(v, str):
            v = datetime.fromisoformat(v.replace("Z", "+00:00"))
        elif isinstance(v, date) and not isinstance(v, datetime):
            v = datetime(v.year, v.month, v.day)
        if isinstance(v, datetime) and v.tzinfo is None:
            v = v.replace(tzinfo=UTC)
        return v


@dataclass(frozen=True)
class Task:
    spec: TaskSpec
    dir: Path
    digest: str

    @property
    def id(self) -> str:
        return self.spec.id


@dataclass
class EvalSet:
    root: Path
    spec: SetSpec
    tasks: list[Task]
    load_problems: list[Problem] = field(default_factory=list)

    @property
    def declared_held_out_digest(self) -> str:
        return self.spec.held_out_digest

    def digest(self) -> str:
        return digest_of({t.id: t.digest for t in self.tasks})

    def held_out_digest(self) -> str:
        return held_out_digest(self.tasks)


# --- digests ---------------------------------------------------------------------


def digest_of(task_digests: Mapping[str, str]) -> str:
    """A digest over task digests (order-free)."""
    text = "".join(f"{k}\n{v}\n" for k, v in sorted(task_digests.items()))
    return DIGEST_PREFIX + hashlib.sha256(text.encode()).hexdigest()


def held_out_digest(tasks: Iterable[Task]) -> str:
    return digest_of({t.id: t.digest for t in tasks if t.spec.split == "held_out"})


def _inside(path: Path, root: Path) -> bool:
    return path == root or root in path.parents


def _overlay_entries(task_dir: Path, reference: str | None) -> list[Path]:
    """The overlay's files and links under `accept/`, plus the reference file,
    as paths under `task_dir`, without following any link."""
    found: list[Path] = []
    # P3 Task 4: and the reference solution's dependency files (R12)
    for sub in ("accept", REFERENCE_DEPS):
        accept = task_dir / sub
        # end P3 Task 4
        if accept.is_symlink():
            found.append(accept)
        elif accept.is_dir():
            for base, dirs, files in os.walk(accept):
                for name in dirs + files:
                    p = Path(base) / name
                    if p.is_symlink() or name in files:
                        found.append(p)
    if reference is not None:
        found.append(task_dir / reference)
    return sorted(found)


def escaping(task_dir: Path, reference: str | None) -> list[str]:
    """Overlay paths that resolve outside the task dir."""
    root = task_dir.resolve()
    bad = []
    for p in _overlay_entries(task_dir, reference):
        if not _inside(Path(os.path.normpath(p)).resolve(), root):
            bad.append(os.path.relpath(os.path.normpath(p), task_dir))
    return bad


def _text_or_bytes(data: bytes) -> bytes:
    """A UTF-8 text file with CRLF line ends hashed as LF (a checkout on
    another platform must not look like an edit); anything else as is."""
    try:
        return data.decode("utf-8").replace("\r\n", "\n").encode()
    except UnicodeDecodeError:
        return data


def task_digest(task_dir: Path, raw: Mapping[str, Any]) -> str:
    """The canonical task.yaml plus the overlay files. A path that escapes the
    task dir is hashed by name only (it is never read: `check` refuses it)."""
    h = hashlib.sha256()
    h.update(json.dumps(raw, sort_keys=True, default=str).encode() + b"\n")
    ref = (raw.get("pr") or {}).get("reference_file")
    ref = ref if isinstance(ref, str) else None
    bad = set(escaping(task_dir, ref))
    for p in _overlay_entries(task_dir, ref):
        rel = os.path.relpath(os.path.normpath(p), task_dir)
        h.update(rel.encode() + b"\0")
        if rel in bad or not p.is_file():
            h.update(b"-\n")
        else:
            h.update(hashlib.sha256(_text_or_bytes(p.read_bytes())).digest() + b"\n")
    return DIGEST_PREFIX + h.hexdigest()


# --- loading ---------------------------------------------------------------------


def _read_yaml(path: Path) -> Any:
    try:
        return yaml.safe_load(path.read_text())
    except (OSError, UnicodeDecodeError, yaml.YAMLError) as exc:
        msg = " ".join(str(exc).split())
        raise ValueError(f"cannot read {path.name}: {msg}") from exc


def _errors(exc: ValidationError) -> str:
    return "; ".join(
        f"{'.'.join(str(x) for x in e['loc']) or 'task'}: {e['msg']}"
        for e in exc.errors()
    )


def load_tasks(root: Path) -> tuple[list[Task], list[Problem]]:
    """Every `tasks/*/task.yaml` that loads, and a Problem for each that does
    not (and for each duplicate id)."""
    tasks: list[Task] = []
    problems: list[Problem] = []
    seen: dict[str, str] = {}
    base = root / "tasks"
    for d in sorted(p for p in base.iterdir() if p.is_dir()) if base.is_dir() else []:
        if not _inside(d.resolve(), root.resolve()):
            problems.append(
                Problem(d.name, "overlay_escape", "task directory escapes the set")
            )
            continue
        if not _inside((d / "task.yaml").resolve(), d.resolve()):
            problems.append(
                Problem(
                    d.name, "overlay_escape", "task.yaml escapes the task directory"
                )
            )
            continue
        try:
            raw = _read_yaml(d / "task.yaml")
            if not isinstance(raw, dict):
                raise ValueError("task.yaml must be a mapping")
            spec = TaskSpec.model_validate(raw)
        except ValidationError as exc:
            problems.append(Problem(d.name, "schema", _errors(exc)))
            continue
        except ValueError as exc:
            problems.append(Problem(d.name, "schema", str(exc)))
            continue
        if spec.id != d.name:
            problems.append(
                Problem(d.name, "schema", f"id {spec.id!r} differs from the directory")
            )
        if spec.id in seen:
            problems.append(
                Problem(
                    d.name, "duplicate_id", f"id {spec.id!r} is also in {seen[spec.id]}"
                )
            )
            continue
        seen[spec.id] = d.name
        tasks.append(Task(spec, d, task_digest(d, raw)))
    return tasks, problems


def load_set(path: Path) -> EvalSet:
    """The set at `path`. Raises SetError when set.yaml itself is unusable;
    task problems are kept in `load_problems` for `check`."""
    path = Path(path)
    try:
        raw = _read_yaml(path / "set.yaml")
        if not isinstance(raw, dict):
            raise ValueError("set.yaml must be a mapping")
        spec = SetSpec.model_validate(raw)
    except ValidationError as exc:
        raise SetError(f"{path / 'set.yaml'}: {_errors(exc)}") from exc
    except ValueError as exc:
        raise SetError(f"{path}: {exc}") from exc
    tasks, problems = load_tasks(path)
    return EvalSet(path, spec, tasks, problems)


# --- check -----------------------------------------------------------------------


def _has_commit(repo: Path, sha: str) -> bool:
    """Raises OSError or subprocess.SubprocessError when git cannot answer."""
    proc = subprocess.run(
        ["git", "-C", str(repo), "cat-file", "-e", f"{sha}^{{commit}}"],
        capture_output=True,
        check=False,
        timeout=30,
    )
    return proc.returncode == 0


def check(es: EvalSet, repos: Mapping[str, Path]) -> list[Problem]:
    """Every problem of the set itself: what loading found, a start SHA (or
    review head) missing from its repo, an overlay path that escapes its task
    dir. The held-out freeze is `freeze.check_freeze`."""
    problems = list(es.load_problems)
    for t in es.tasks:
        s = t.spec
        repo = repos.get(s.repo)
        if repo is None:
            problems.append(Problem(t.id, "repo", f"repo {s.repo!r} is not registered"))
        elif not Path(repo).is_dir():
            problems.append(
                Problem(t.id, "repo", f"repo {s.repo!r} has no checkout at {repo}")
            )
        else:
            for label, sha in (
                ("start_sha", s.start_sha),
                ("pr.head_sha", s.pr and s.pr.head_sha),
            ):
                if not sha:
                    continue
                try:
                    found = _has_commit(Path(repo), sha)
                except (OSError, subprocess.SubprocessError) as exc:
                    problems.append(
                        Problem(t.id, "repo", f"git could not check {label}: {exc}")
                    )
                    break
                if not found:
                    problems.append(
                        Problem(
                            t.id,
                            "start_sha",
                            f"{label} {sha[:12]} is not in repo {s.repo!r}",
                        )
                    )
        ref = s.pr.reference_file if s.pr else None
        for rel in escaping(t.dir, ref):
            problems.append(
                Problem(
                    t.id,
                    "overlay_escape",
                    f"overlay path {rel!r} escapes the task directory",
                )
            )
        if ref is not None and not escaping(t.dir, ref) and not (t.dir / ref).is_file():
            problems.append(
                Problem(t.id, "schema", f"reference_file {ref!r} does not exist")
            )
    return problems
