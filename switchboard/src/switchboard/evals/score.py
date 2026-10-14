"""Scoring an eval attempt (P3 Task 4; 008 draft §3.2, rulings R8, R10,
R12 and R13).

`score(task, candidate_sha, sandbox, ...)` scores every attempt, whatever
its terminal status:

1. A scratch checkout under `scratch/` is filled from the **mirror's**
   copy of the candidate, never from the agent's workspace: the mirror
   (start_sha's ancestors) first, then the candidate from the capture's
   `candidate.bundle`, or else from the eval clone (its main checkout; a
   linked worktree, which is an agent workspace, is refused).
2. The warm step (R10, R12, R16) runs outside the agent, on the host, in
   THIS checkout, and never on the candidate's files: at `start_sha` it
   installs the start set, then, with the task's `reference_deps/` (the
   merge commit's dependency files, harvested) written over the root, the
   reference set. Each set is the repo's `eval_harvest.setup`, or `uv sync
   --frozen` where that set has a `uv.lock`. HOME and TMPDIR are the
   checkout's `.switchboard/home|tmp`, the ones the offline sandbox gives
   its commands. Only the downloader caches of that HOME (uv, pip, npm,
   cargo, go, gems) are kept per task under `warm_cache/`, keyed by (task
   id, start_sha, start lock digest, reference lock digest, the warm argv,
   the host's uv and python versions); a later score seeds its HOME from
   them (`cached: true`) and runs the warm again (`uv sync --frozen
   --offline` where it can, else the same argvs with the network). An
   installed environment is never copied between checkouts: its absolute
   paths (editable `.pth` files, `direct_url.json`, script shebangs)
   would point at another checkout's code.
3. The warm's output (R19: only the allowlisted directories it made,
   `.venv`, `venv`, `.switchboard/home`, `node_modules`, `.tox`,
   `__pypackages__`; anything else it wrote is not output, and the
   candidate's version of such a path wins) is moved aside, the checkout
   moves to the candidate, and the scorer-altering files (R13) are reset
   to their `start_sha` contents (a candidate's own are deleted): every
   `conftest.py`, `pytest.ini`, `.pytest.ini`, `sitecustomize.py`,
   `usercustomize.py`, `*.pth` and `.switchboard/home/**`. A changed
   `pyproject.toml`, `setup.cfg` or `tox.ini` is not reset (the candidate
   may need it) but recorded in `scorer_config_changed`. The warm's output
   goes back, untouched, to its own paths (R18: every candidate path at or
   inside a warm output, such as a committed `.venv/...` or a `.switchboard`
   symlink, is removed entirely and named in `warm_blockers_removed`; no
   merge). Before the candidate checkout, the warm's own install records
   are checked to name no other scratch checkout (else `infra`). Then the
   hidden overlay (`<task>/accept/<repo path>`) is written over it all.
4. `accept.commands` are `shlex.split` into argv (never a shell, R8) and
   run in `sandbox`, the offline validation sandbox (`validation.
   runner_for`), each after a sandbox preflight, each limited by
   `eval_harvest.accept_timeout_seconds` (else `timeout_seconds`).

Outcomes (draft §3.2), exactly: `passed` (every command exits 0),
`failed_acceptance`, `not_delivered:<cap|cycle_cap|manual|cancelled|
gated>` (the delivery's stop; its candidate is still scored and its results
recorded) and `infra` (the sandbox or a launch failed, the warm failed, the
candidate could not be fetched, or the start or reference tree declares
dependencies and nothing was warmed, so the offline sandbox cannot install
them; reported, and excluded from paired comparisons).

Ways a score could lie, written down before the code:
1. read from the agent's workspace (an uncommitted file there counts): the
   checkout is a fresh repo filled by `git fetch` from the mirror, the
   bundle or the clone's object store, and its HEAD is checked;
2. the overlay not written, or written through a committed symlink to
   outside the checkout (or into `.git`): every overlay path is checked
   and a link on the way is `infra`;
3. a shell reading an accept command: argv only;
4. dependencies missing offline read as a failing test (R10): a start or
   reference tree that declares dependencies with nothing warmed is
   `infra` before any command runs, and so is a warm step that fails; a
   candidate's own lockfile never decides it (it is recorded as a fact);
5. a sandbox that cannot start read as a failing test: a preflight or
   launch failure is `infra`;
6. a candidate the mirror never had and no bundle or clone holds: `infra`,
   with the reason, never `failed_acceptance`;
7. a warm step that runs the agent's code with the network: it runs at
   `start_sha` and with the reference's files, before the candidate is
   checked out;
8. a candidate that adds the dependency the real PR added scored as a
   failure because it cannot install offline (R12): the reference set is
   warmed too;
9. a candidate that changes how the scorer runs (R13): a planted conftest
   hook that forces passes, a `pytest.ini` that deselects the hidden tests,
   a `sitecustomize.py` or `.pth` that patches the interpreter, a file in
   the sandbox's HOME: each is reset to `start_sha` before acceptance; a
   changed `pyproject.toml`, `setup.cfg` or `tox.ini` is reported
   (`scorer_config_changed`), for Task 6 to show;
10. a warm cache reused for another dependency set or toolchain: the key
    holds both lock digests, the argv and the host tool versions, and a
    failed warm is never cached;
11. a later score importing an earlier candidate's code through a copied
    environment (R16): only download caches are cached, every score
    installs into its own checkout, and install records naming a path
    outside the checkout are `infra`;
12. a candidate forcing `infra` by committing something where the warm
    puts its output (a `.venv` file, a `.switchboard` link): removed and
    named, then scored;
13. a candidate planting files inside the warm's environment (a script
    with a foreign shebang, a `[pytest11]` plugin's dist-info in
    site-packages): R18 removes every candidate path inside a warm output,
    so none of it is loaded;
14. the guard flagging what is fine (a `#!/usr/bin/env python3` script, a
    long-path `exec` trampoline, a path with a space): only a path under
    the eval scratch root or the warm cache, outside this checkout, is
    foreign; `file://` URLs are unquoted first;
15. R18 deleting candidate source the warm also wrote (`src/`, a
    generated `_version.py`, a root file): only the allowlisted output
    directories are restored over the candidate (R19).
"""

import asyncio
import contextlib
import functools
import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import unquote

from switchboard.config import RepoConfig
from switchboard.evals.answers import NOT_DELIVERED, STOPS
from switchboard.evals.capture import BUNDLE
from switchboard.evals.mirror import MirrorError, _env, _git  # P3 Task 5: _env
from switchboard.evals.taskset import (
    DEP_MANIFESTS,
    REFERENCE_DEPS,
    Task,
    is_dep_file,
)
from switchboard.workflow import validation

SCHEMA = "switchboard.eval_score/1"
DEFAULT_TIMEOUT = 600
UV_WARM = ["uv", "sync", "--frozen"]
WARM_PATH = "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin"
WARM_JSON = "warm.json"
# R16: the only part of a warm that is cached, HOME-relative: downloader
# caches (uv, pip, npm, cargo, go, gems), never an installed environment
DOWNLOAD_CACHES = (
    ".cache",
    "Library/Caches",
    ".npm/_cacache",
    ".cargo/registry",
    ".cargo/git",
    "go/pkg/mod/cache",
    ".gem",
)
# R16: host tools in the warm cache key
TOOLS = (("uv", ["uv", "--version"]), ("python", ["python3", "--version"]))
FOREIGN_SCAN_BYTES = 1024 * 1024
# R19: the only paths a warm's output may occupy (exact, repo-relative)
WARM_OUTPUTS = (".venv", "venv", ".switchboard/home", "node_modules", ".tox",
                "__pypackages__")  # fmt: skip
# R13: reset to start_sha before acceptance (a candidate's own deleted)
SCORER_NAMES = (
    "conftest.py",
    "pytest.ini",
    ".pytest.ini",
    "sitecustomize.py",
    "usercustomize.py",
)
SCORER_SUFFIXES = (".pth",)
SCORER_PREFIXES = (".switchboard/home/",)
# R13: not reset, reported
SCORER_CONFIG = ("pyproject.toml", "setup.cfg", "tox.ini")
OUTCOMES = (
    "passed",
    "failed_acceptance",
    *(f"not_delivered:{r}" for r in NOT_DELIVERED),
    "infra",
)


class _Infra(Exception):
    """Scoring could not run (the outcome is `infra`, with this reason)."""


@dataclass(frozen=True)
class WarmConfig:
    """The repo's warm step and acceptance limit: `eval_harvest.setup`
    (argvs), else `uv sync --frozen` for a set with a `uv.lock`."""

    setup: list[list[str]] = field(default_factory=list)
    timeout_seconds: int = DEFAULT_TIMEOUT
    accept_timeout_seconds: int | None = None

    @property
    def accept_timeout(self) -> int:
        return self.accept_timeout_seconds or self.timeout_seconds

    @classmethod
    def for_repo(cls, repo: RepoConfig) -> "WarmConfig":
        eh = repo.eval_harvest
        if eh is None:
            return cls()
        return cls(
            [list(a) for a in eh.setup], eh.timeout_seconds, eh.accept_timeout_seconds
        )


@dataclass(frozen=True)
class CandidateSource:
    """Where the mirror's copy of the candidate is: the mirror (start_sha's
    ancestors), the capture's bundle and the eval clone."""

    mirror: Path
    bundle: Path | None = None
    clone: Path | None = None

    @classmethod
    def from_capture(
        cls,
        capture: dict[str, Any] | None,
        capture_folder: Path,
        *,
        mirror: Path,
        clone: Path | None,
    ) -> "CandidateSource":
        """The bundle named by `capture.json` (in `capture_folder`), and
        the clone it names (else `clone`)."""
        bundle = None
        if capture is not None and capture.get("bundle") == BUNDLE:
            bundle = capture_folder / BUNDLE
        if capture is not None and capture.get("clone_path"):
            clone = Path(capture["clone_path"])
        return cls(mirror=mirror, bundle=bundle, clone=clone)


@dataclass(frozen=True)
class WarmStep:
    set: str  # "start" | "reference"
    argv: list[str]
    exit_code: int | None
    # an offline attempt that failed and was retried with the network: it
    # does not decide `ok` (each argv's last attempt does)
    superseded: bool = False


@dataclass(frozen=True)
class WarmRecord:
    ran: bool
    source: str | None  # "eval_harvest.setup" | "uv sync --frozen" | None
    at: str | None  # the commit warmed (start_sha)
    steps: list[WarmStep]
    lock_sha256: str | None  # the start set's lockfiles
    reference_lock_sha256: str | None  # the reference set's (R12)
    cached: bool = False  # the task's download cache was reused (R16)
    tools: dict[str, str | None] = field(default_factory=dict)
    network: bool = True

    @property
    def ok(self) -> bool:
        return self.ran and all(
            s.exit_code == 0 for s in self.steps if not s.superseded
        )

    def to_json(self) -> dict[str, Any]:
        return {
            "ran": self.ran,
            "ok": self.ok,
            "source": self.source,
            "at": self.at,
            "steps": [
                {
                    "set": s.set,
                    "argv": list(s.argv),
                    "exit_code": s.exit_code,
                    "superseded": s.superseded,
                }
                for s in self.steps
            ],
            "lock_sha256": self.lock_sha256,
            "reference_lock_sha256": self.reference_lock_sha256,
            "cached": self.cached,
            "tools": dict(self.tools),
            "network": self.network,
        }


NO_WARM = WarmRecord(False, None, None, [], None, None)


@dataclass(frozen=True)
class CommandResult:
    name: str
    argv: list[str]
    exit_code: int | None
    timed_out: bool
    duration_ms: int
    output_sha256: str
    tail: str

    @property
    def status(self) -> str:
        return "passed" if self.exit_code == 0 else "failed"


def _digest(obj: Any) -> str:
    text = json.dumps(obj, sort_keys=True, separators=(",", ":"))
    return "sha256:" + hashlib.sha256(text.encode()).hexdigest()


@dataclass(frozen=True)
class Score:
    task_id: str
    start_sha: str
    candidate_sha: str | None
    outcome: str
    delivery: str | None  # the not_delivered reason (or "infra"), None: delivered
    source: str | None  # "mirror" | "bundle" | "clone"
    checkout: Path | None
    commands: list[CommandResult]
    warm: WarmRecord
    candidate_lockfiles: dict[str, str]  # path -> sha256, a fact only
    scorer_files_reset: list[str]  # R13
    scorer_config_changed: list[str]  # R13
    warm_blockers_removed: list[str]  # candidate paths in the warm's way
    infra_reason: str | None
    runner: dict[str, Any]

    @property
    def warmed(self) -> bool:
        """The warm step ran and succeeded (R10, for Task 5's fingerprint)."""
        return self.warm.ok

    @property
    def lock_sha256(self) -> str | None:
        """The dependency sets the scorer installs from (start and
        reference), for Task 5's fingerprint; None when there are none."""
        w = self.warm
        if w.lock_sha256 is None and w.reference_lock_sha256 is None:
            return None
        return _digest({"start": w.lock_sha256, "reference": w.reference_lock_sha256})

    @property
    def candidate_lock_sha256(self) -> str | None:
        return _digest(self.candidate_lockfiles) if self.candidate_lockfiles else None

    def to_json(self) -> dict[str, Any]:
        """The result row's score. Not reproducible between two scores of
        the same candidate, so Task 5 must not hash them: `checkout` (a new
        scratch dir), `commands[].duration_ms`, `commands[].output_sha256`
        and `commands[].tail` (test output carries timings), `runner.host`,
        `warm.cached` (the first score of a task fills the download cache,
        later ones reuse it), `warm.tools` (host-dependent), and
        `infra_reason` (it may name a log under the scratch dir)."""
        return {
            "schema": SCHEMA,
            "task_id": self.task_id,
            "start_sha": self.start_sha,
            "candidate_sha": self.candidate_sha,
            "outcome": self.outcome,
            "delivery": self.delivery,
            "source": self.source,
            "checkout": str(self.checkout) if self.checkout else None,
            "commands": [
                {
                    "name": c.name,
                    "argv": list(c.argv),
                    "exit_code": c.exit_code,
                    "timed_out": c.timed_out,
                    "duration_ms": c.duration_ms,
                    "output_sha256": c.output_sha256,
                    "status": c.status,
                    "tail": c.tail,
                }
                for c in self.commands
            ],
            "warm": self.warm.to_json(),
            "warmed": self.warmed,
            "lock_sha256": self.lock_sha256,
            "candidate_lockfiles": dict(self.candidate_lockfiles),
            "candidate_lock_sha256": self.candidate_lock_sha256,
            "scorer_files_reset": list(self.scorer_files_reset),
            "scorer_config_changed": list(self.scorer_config_changed),
            "warm_blockers_removed": list(self.warm_blockers_removed),
            "infra_reason": self.infra_reason,
            "runner": dict(self.runner),
        }


# --- the checkout ---------------------------------------------------------------


def _has_commit(repo: Path, sha: str) -> bool:
    try:
        _git("-C", str(repo), "cat-file", "-e", f"{sha}^{{commit}}")
    except MirrorError:
        return False
    return True


def _is_linked_worktree(path: Path) -> bool:
    git_dir = _git("-C", str(path), "rev-parse", "--absolute-git-dir")
    common = _git("-C", str(path), "rev-parse", "--git-common-dir")
    common_path = Path(common) if os.path.isabs(common) else path / common
    return Path(git_dir).resolve() != common_path.resolve()


def _fill(checkout: Path, start: str, sha: str, src: CandidateSource) -> str:
    """A fresh repo at `checkout` holding the mirror and the candidate; the
    source the candidate came from."""
    _git("init", "--quiet", "-b", "eval-score", str(checkout))
    _git(
        "-C", str(checkout), "fetch", "--quiet", "--no-tags",
        str(src.mirror.absolute()), "+refs/heads/*:refs/eval/mirror/*",
    )  # fmt: skip
    if not _has_commit(checkout, start):
        raise _Infra(f"the mirror {src.mirror} does not hold start_sha {start[:12]}")
    if _has_commit(checkout, sha):
        return "mirror"
    if src.bundle is not None and src.bundle.is_file():
        _git(
            "-C", str(checkout), "fetch", "--quiet", "--no-tags",
            str(src.bundle.absolute()), "+refs/*:refs/eval/bundle/*",
        )  # fmt: skip
        if _has_commit(checkout, sha):
            return "bundle"
    if src.clone is not None and src.clone.is_dir():
        if _is_linked_worktree(src.clone):
            raise _Infra(
                f"{src.clone} is a linked worktree (an agent workspace); "
                "the score reads only the eval clone or the capture bundle"
            )
        _git(
            "-C", str(checkout), "fetch", "--quiet", "--no-tags",
            str(src.clone.absolute()), sha,
        )  # fmt: skip
        if _has_commit(checkout, sha):
            return "clone"
    raise _Infra(
        f"the candidate {sha[:12]} is not in the mirror, the capture bundle "
        "or the eval clone"
    )


def _checkout(checkout: Path, sha: str) -> None:
    _git("-C", str(checkout), "checkout", "--quiet", "--force", "--detach", sha)
    head = _git("-C", str(checkout), "rev-parse", "HEAD")
    if head != sha:
        raise _Infra(f"the scratch checkout is at {head[:12]}, not {sha[:12]}")


def _tree(checkout: Path, sha: str) -> dict[str, str]:
    """Every path of `sha`'s tree -> "<mode> <object>"."""
    out = _git("-C", str(checkout), "ls-tree", "-r", "-z", "--full-tree", sha)
    tree = {}
    for entry in out.split("\0"):
        meta, _, path = entry.partition("\t")
        if path:
            mode, _, rest = meta.partition(" ")
            tree[path] = f"{mode} {rest.split(' ')[-1]}"
    return tree


def _root_lockfiles(checkout: Path) -> dict[str, str]:
    """The root dependency files in the checkout -> sha256."""
    return {
        p.name: hashlib.sha256(p.read_bytes()).hexdigest()
        for p in sorted(checkout.iterdir())
        if p.is_file() and not p.is_symlink() and is_dep_file(p.name)
    }


def _safe_parents(root: Path, rel: Path, what: str) -> Path:
    """`root/rel`, refusing a link on the way (a committed symlink would
    carry a write outside the checkout)."""
    here = root
    for part in rel.parts[:-1]:
        here = here / part
        if here.is_symlink():
            raise _Infra(
                f"the candidate's {here.relative_to(root)} is a link; "
                f"{what} cannot be written through it ({rel})"
            )
    return root / rel


def _overlay(task: Task, checkout: Path) -> int:
    """Write `<task>/accept/<repo path>` over the checkout at `<repo path>`;
    the number of files written."""
    accept = task.dir / "accept"
    if accept.is_symlink():
        raise _Infra("the task's accept/ is a link")
    if not accept.is_dir():
        return 0
    root = Path(os.path.realpath(checkout))
    written = 0
    for base, dirs, files in os.walk(accept):
        for name in sorted(dirs + files):
            p = Path(base) / name
            if p.is_symlink():
                raise _Infra(f"the overlay holds a link: {p.relative_to(accept)}")
        for name in sorted(files):
            rel = (Path(base) / name).relative_to(accept)
            if rel.parts[0] == ".git":
                raise _Infra(f"the overlay path {rel} is not a repo path")
            target = _safe_parents(root, rel, "the overlay")
            target.parent.mkdir(parents=True, exist_ok=True)
            if target.is_symlink() or target.exists():
                target.unlink()
            target.write_bytes((Path(base) / name).read_bytes())
            written += 1
    return written


# --- R13: what changes how the scorer runs ----------------------------------------


def _scorer_file(path: str) -> bool:
    name = path.rsplit("/", 1)[-1]
    return (
        name in SCORER_NAMES
        or name.endswith(SCORER_SUFFIXES)
        or path.startswith(SCORER_PREFIXES)
    )


def _reset_scorer_files(
    checkout: Path, start: str, start_tree: dict[str, str], cand_tree: dict[str, str]
) -> tuple[list[str], list[str]]:
    """Reset the scorer-altering files to `start`'s (deleting the
    candidate's own); (reset paths, changed scorer config paths)."""
    reset = []
    for path in sorted(set(start_tree) | set(cand_tree)):
        if not _scorer_file(path) or start_tree.get(path) == cand_tree.get(path):
            continue
        if path in start_tree:
            _git("-C", str(checkout), "checkout", "--quiet", start, "--", path)
        else:
            target = _safe_parents(checkout, Path(path), "a reset")
            if target.is_symlink() or target.is_file():
                target.unlink()
        reset.append(path)
    changed = sorted(
        p
        for p in set(start_tree) | set(cand_tree)
        if p.rsplit("/", 1)[-1] in SCORER_CONFIG
        and start_tree.get(p) != cand_tree.get(p)
    )
    return reset, changed


# --- the warm step (R10, R12) ------------------------------------------------------


def _reference_files(task: Task) -> dict[str, bytes]:
    """The task's `reference_deps/` (flat: root dependency files and the
    manifests that declare them)."""
    d = task.dir / REFERENCE_DEPS
    if d.is_symlink():
        raise _Infra(f"the task's {REFERENCE_DEPS}/ is a link")
    if not d.is_dir():
        return {}
    out = {}
    for p in sorted(d.iterdir()):
        if p.is_symlink() or not p.is_file():
            raise _Infra(f"{REFERENCE_DEPS}/{p.name} is not a plain file")
        if not (is_dep_file(p.name) or p.name in DEP_MANIFESTS):
            raise _Infra(f"{REFERENCE_DEPS}/{p.name} is not a dependency file")
        out[p.name] = p.read_bytes()
    return out


def _warm_env(checkout: Path) -> dict[str, str]:
    """The sandbox's HOME and TMPDIR (in the checkout), so the offline
    commands find what was warmed; the host's PATH, to find the tools."""
    scratch = checkout / ".switchboard"
    for sub in ("home", "tmp"):
        (scratch / sub).mkdir(parents=True, exist_ok=True)
    return {
        "PATH": os.environ.get("PATH") or WARM_PATH,
        "LANG": "C.UTF-8",
        "CI": "1",
        "HOME": str(scratch / "home"),
        "TMPDIR": str(scratch / "tmp"),
    }


def _run_one(
    argv: list[str], checkout: Path, timeout: int, log: Path
) -> tuple[int | None, str | None]:
    env = _warm_env(checkout)
    try:
        with log.open("wb") as out:
            proc = subprocess.run(
                argv,
                cwd=checkout,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=out,
                stderr=subprocess.STDOUT,
                timeout=timeout,
                check=False,
            )
    except subprocess.TimeoutExpired:
        return None, (
            f"the warm step `{shlex.join(argv)}` timed out after {timeout}s "
            f"(log: {log})"
        )
    except OSError as exc:
        return None, f"the warm step `{shlex.join(argv)}` could not start: {exc}"
    if proc.returncode != 0:
        return proc.returncode, (
            f"the warm step `{shlex.join(argv)}` exited {proc.returncode}, so "
            f"the dependencies are not installed (log: {log})"
        )
    return 0, None


@functools.cache
def _tool_versions() -> tuple[tuple[str, str | None], ...]:
    """The host tools a warm uses (part of the cache key, R16). Read once
    per process (cached): a tool upgraded while the process runs is not
    seen until it restarts."""
    out = []
    for name, argv in TOOLS:
        try:
            proc = subprocess.run(
                argv,
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
                env={"PATH": os.environ.get("PATH") or WARM_PATH},
            )
            text = (proc.stdout or proc.stderr).strip().splitlines()
            out.append((name, text[0][:200] if proc.returncode == 0 and text else None))
        except (OSError, subprocess.TimeoutExpired):
            out.append((name, None))
    return tuple(out)


def _offline(argv: list[str]) -> list[str] | None:
    """The offline form of a warm argv, where the tool has one."""
    if argv[:3] == UV_WARM[:3] and "--offline" not in argv:
        return [*argv, "--offline"]
    return None


def _copy_caches(src_home: Path, dest_home: Path) -> None:
    """Copy the downloader caches (only those, R16) from one HOME to
    another; links are copied as links."""
    for rel in DOWNLOAD_CACHES:
        s = src_home / rel
        if s.is_dir() and not s.is_symlink():
            shutil.copytree(s, dest_home / rel, symlinks=True, dirs_exist_ok=True)


def _outputs(checkout: Path, start_tree: dict[str, str]) -> list[str]:
    """R19: the warm's outputs are an allowlist (WARM_OUTPUTS, exact paths):
    each one the warm made as a real directory that `start` does not
    track. Anything else a warm writes is not output: it never displaces a
    candidate path (the candidate's version wins)."""
    out = []
    for rel in WARM_OUTPUTS:
        p = checkout / rel
        tracked = any(t == rel or t.startswith(rel + "/") for t in start_tree)
        if p.is_dir() and not p.is_symlink() and not tracked:
            out.append(rel)
    return out


@dataclass(frozen=True)
class _Warmed:
    record: WarmRecord
    outputs: list[str]  # what the warm left in the checkout (untracked)
    declared: list[str]  # the start and reference sets' dependency files
    problem: str | None


def _warm(
    task: Task,
    warm: WarmConfig,
    checkout: Path,
    start: str,
    start_tree: dict[str, str],
    ref: dict[str, bytes],
    cache_root: Path,
    logs: Path,
) -> _Warmed:
    """Warm the start set, then the reference set (R12), in THIS checkout
    at `start` (R16: every score installs into its own checkout; only the
    downloader caches of HOME are cached per task, and seeded here).
    Blocking. The checkout is left at `start`, the reference files
    removed."""
    start_locks = _root_lockfiles(checkout)
    # N4: every reference file (a changed pyproject.toml or setup.cfg too)
    ref_locks = {n: hashlib.sha256(b).hexdigest() for n, b in ref.items()}
    start_lock = _digest(start_locks) if start_locks else None
    ref_lock = _digest(ref_locks) if ref_locks else None
    declared = sorted(set(start_locks) | set(ref_locks))
    if warm.setup:
        source, argvs = "eval_harvest.setup", [list(a) for a in warm.setup]
        sets = [("start", True), ("reference", bool(ref))]
    elif "uv.lock" in start_locks or "uv.lock" in ref_locks:
        source, argvs = "uv sync --frozen", [list(UV_WARM)]
        sets = [("start", "uv.lock" in start_locks), ("reference", "uv.lock" in ref)]
    else:
        record = WarmRecord(False, None, start, [], start_lock, ref_lock)
        return _Warmed(record, [], declared, None)
    tools = dict(_tool_versions())
    key = _digest([task.id, start, start_lock, ref_lock, argvs, tools])
    entry = cache_root / key.removeprefix("sha256:")[:32]
    cached = (entry / WARM_JSON).is_file()
    home = checkout / ".switchboard" / "home"
    home.mkdir(parents=True, exist_ok=True)
    if cached:
        _copy_caches(entry / "home", home)
    logs.mkdir(parents=True, exist_ok=True)
    steps: list[WarmStep] = []
    problem = None
    for name, wanted in sets:
        if not wanted or problem:
            continue
        if name == "reference":
            for n, data in ref.items():
                target = checkout / n
                if target.is_symlink() or target.exists():
                    target.unlink()
                target.write_bytes(data)
        for i, argv in enumerate(argvs, start=1):
            offline = _offline(argv) if cached else None
            if offline is not None:
                code, problem = _run_one(
                    offline,
                    checkout,
                    warm.timeout_seconds,
                    logs / f"warm-{name}-{i}-offline.log",
                )
                if problem is None:
                    steps.append(WarmStep(name, offline, code))
                    continue
                steps.append(WarmStep(name, offline, code, superseded=True))
            code, problem = _run_one(
                argv, checkout, warm.timeout_seconds, logs / f"warm-{name}-{i}.log"
            )
            steps.append(WarmStep(name, argv, code))
            if problem:
                break
    record = WarmRecord(
        True, source, start, steps, start_lock, ref_lock, cached=cached, tools=tools
    )
    # the reference files go: restored where start has them, else removed
    for n in ref:
        if n in start_tree:
            _git("-C", str(checkout), "checkout", "--quiet", start, "--", n)
        else:
            (checkout / n).unlink(missing_ok=True)
    if problem:
        return _Warmed(record, [], declared, problem)
    if not cached:
        cache_root.mkdir(parents=True, exist_ok=True)
        tmp = Path(tempfile.mkdtemp(prefix=".warm-", dir=cache_root))
        _copy_caches(home, tmp / "home")
        (tmp / WARM_JSON).write_text(
            json.dumps({"key": key, **record.to_json()}, indent=2) + "\n"
        )
        try:
            os.rename(tmp, entry)
        except OSError:  # another score of the task cached it first
            shutil.rmtree(tmp, ignore_errors=True)
    return _Warmed(record, _outputs(checkout, start_tree), declared, None)


def _set_aside(checkout: Path, aside: Path, outputs: list[str]) -> None:
    """Move the warm's output out of the checkout (same filesystem), so the
    candidate checkout cannot overwrite it."""
    for rel in outputs:
        dest = aside / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        os.rename(checkout / rel, dest)
    # the warm's scratch TMPDIR is not output; with HOME aside, an empty
    # `.switchboard` goes too, so a candidate path there checks out cleanly
    scratch = checkout / ".switchboard"
    if scratch.is_dir() and not scratch.is_symlink():
        shutil.rmtree(scratch / "tmp", ignore_errors=True)
        with contextlib.suppress(OSError):
            scratch.rmdir()


def _restore_warm(
    checkout: Path, aside: Path, outputs: list[str], cand_tree: dict[str, str]
) -> list[str]:
    """Put the warm's output back, untouched, at its own paths (so its
    absolute paths stay right). R18: every candidate path at or inside a
    warm output (a committed `.venv/...`, `.switchboard/home/...`), and a
    candidate file or link on the way to one (a `.switchboard` symlink),
    is removed entirely first, never merged with; the removed paths."""
    removed: list[str] = []
    for rel in outputs:
        here = checkout
        for part in Path(rel).parts[:-1]:
            here = here / part
            if here.is_symlink() or (here.exists() and not here.is_dir()):
                here.unlink()
                removed.append(str(here.relative_to(checkout)))
        target = checkout / rel
        if target.is_symlink() or target.is_file():
            target.unlink()
        elif target.is_dir():
            shutil.rmtree(target)
        removed += [p for p in cand_tree if p == rel or p.startswith(rel + "/")]
        target.parent.mkdir(parents=True, exist_ok=True)
        os.rename(aside / rel, target)
    return sorted(dict.fromkeys(removed))


_QUOTED = re.compile(r"""['"](/[^'"\n]+)['"]""")
_FILE_URL = re.compile(r"""file://(/[^\s'"<>]+)""")
_TRAMPOLINE = re.compile(r"""'''exec' (?:'([^']*)'|"([^"]*)"|(\S+))""")


def _forms(path: Path) -> tuple[str, ...]:
    return tuple(dict.fromkeys((os.path.abspath(path), os.path.realpath(path))))


def _under(path: str, roots: tuple[str, ...]) -> bool:
    return any(path == r or path.startswith(r.rstrip("/") + "/") for r in roots)


def _interpreters(text: str) -> list[str]:
    """A script's interpreter: its shebang, or for the `#!/bin/sh` +
    `'''exec'` trampoline (long or spaced paths), the exec line's."""
    lines = text.splitlines()
    if not lines or not lines[0].startswith("#!"):
        return []
    first = lines[0][2:].strip()
    if first == "/bin/sh" and len(lines) > 1 and lines[1].startswith("'''exec'"):
        m = _TRAMPOLINE.match(lines[1])
        return [next(g for g in m.groups() if g)] if m else []
    if first.startswith('"'):
        return [first[1:].split('"', 1)[0]]
    return [first.split()[0]] if first else []


def _record_paths(name: str, text: str) -> list[str]:
    """The absolute paths an install record names."""
    found = [unquote(u) for u in _FILE_URL.findall(text)]
    if name.endswith(".pth"):
        for line in text.splitlines():
            line = line.strip()
            if line.startswith("/"):
                found.append(line)  # a path line, spaces and all
            elif line.startswith("import"):
                found += _QUOTED.findall(line)
        return found
    if name == "direct_url.json":
        return found
    return found + _QUOTED.findall(text)


def _in_cache(rel: Path) -> bool:
    home = Path(".switchboard/home")
    return any(rel == home / c or home / c in rel.parents for c in DOWNLOAD_CACHES)


def _foreign_paths(
    checkout: Path, outputs: list[str], roots: tuple[Path, ...]
) -> list[str]:
    """R16 guard, on the warm's own output (before the candidate is checked
    out): the install records (`*.pth`, `__editable__*`, `direct_url.json`,
    and the interpreters of venv `bin/*` scripts) naming a path that lies
    under the eval scratch root or the warm cache (another scratch
    checkout) and not under this checkout, as "<file>: <path>". System and
    tool paths (/usr, /opt/homebrew, a uv-managed python) pass. The
    downloader caches in HOME are not walked."""
    mine = _forms(checkout)
    scratch = tuple(f for r in roots for f in _forms(r))

    def foreign(path: str) -> bool:
        if not os.path.isabs(path):
            return False  # relative: resolved in the checkout, never foreign
        forms = {os.path.abspath(path), os.path.realpath(path)}
        if any(_under(p, mine) for p in forms):
            return False
        return any(_under(p, scratch) for p in forms)

    found: list[str] = []
    for rel in outputs:
        top = checkout / rel
        if top.is_file():
            walk: Any = [(str(top.parent), [], [top.name])]
        else:
            walk = os.walk(top)
        for base, dirs, names in walk:
            dirs[:] = [
                d for d in dirs if not _in_cache((Path(base) / d).relative_to(checkout))
            ]
            for name in names:
                p = Path(base) / name
                if p.is_symlink() or not p.is_file():
                    continue
                venv_bin = (
                    p.parent.name == "bin"
                    and (p.parent.parent / "pyvenv.cfg").is_file()
                )
                record = (
                    name.endswith(".pth")
                    or name.startswith("__editable__")
                    or name == "direct_url.json"
                )
                if not (venv_bin or record):
                    continue
                with p.open("rb") as f:
                    text = f.read(FOREIGN_SCAN_BYTES).decode("utf-8", errors="replace")
                paths = _interpreters(text) if venv_bin else _record_paths(name, text)
                found += [
                    f"{p.relative_to(checkout)}: {x}" for x in paths if foreign(x)
                ]
    return found


# --- the accept commands ---------------------------------------------------------


def _argvs(task: Task) -> list[list[str]]:
    assert task.spec.accept is not None
    out = []
    for i, text in enumerate(task.spec.accept.commands, start=1):
        try:
            argv = shlex.split(text)
        except ValueError as exc:
            raise _Infra(f"accept command {i} cannot be split: {exc}") from exc
        if not argv:
            raise _Infra(f"accept command {i} is empty")
        out.append(argv)
    return out


async def _accept(
    sandbox: validation.CheckRunner,
    checkout: Path,
    argvs: list[list[str]],
    timeout: int,
    logs: Path,
) -> list[CommandResult]:
    logs.mkdir(parents=True, exist_ok=True)
    results = []
    for i, argv in enumerate(argvs, start=1):
        spec = validation.CommandSpec(
            f"accept-{i}", tuple(argv), ".", timeout, True, False
        )
        try:
            pre = await validation.execute(
                sandbox.preflight(checkout, spec),
                validation.PREFLIGHT_TIMEOUT,
                logs / f"accept-{i}.preflight.log",
            )
            if pre.exit_code != 0:
                raise _Infra(
                    f"the sandbox preflight for accept command {i} failed "
                    f"(exit {pre.exit_code}): {pre.tail[-500:]}"
                )
            ran = await validation.execute(
                sandbox.launch(checkout, spec), timeout, logs / f"accept-{i}.log"
            )
        except validation.SandboxRefusal as exc:
            raise _Infra(f"the sandbox refused accept command {i}: {exc}") from exc
        except OSError as exc:
            raise _Infra(
                f"the sandbox could not start accept command {i}: {exc}"
            ) from exc
        results.append(
            CommandResult(
                spec.name,
                list(argv),
                ran.exit_code,
                ran.timed_out,
                ran.duration_ms,
                "sha256:" + ran.output_sha256,
                ran.tail,
            )
        )
    return results


# P3 Task 5 (fix round 1, R10): the fingerprint's lock digest of a task,
# from the task itself (not from a score), so it never depends on how far
# an attempt got.
def task_lock_sha256(task: Task, repo: Path) -> str | None:
    """`Score.lock_sha256` as a warmed score of `task` would give it: the
    root dependency files at `start_sha` (read from `repo`'s object store,
    links skipped as `_root_lockfiles` skips them) and the task's
    `reference_deps/`. None when there are neither."""
    start = task.spec.start_sha
    listing = _git("-C", str(repo), "ls-tree", "-z", start)
    start_locks = {}
    for entry in listing.split("\0"):
        if not entry:
            continue
        meta, _, name = entry.partition("\t")
        mode, kind, sha = meta.split(" ")
        if kind != "blob" or mode == "120000" or not is_dep_file(name):
            continue
        data = subprocess.run(
            ["git", "-C", str(repo), "cat-file", "blob", sha],
            capture_output=True,
            check=True,
            env=_env(),
            timeout=60,
        ).stdout
        start_locks[name] = hashlib.sha256(data).hexdigest()
    start_lock = _digest(start_locks) if start_locks else None
    try:
        ref = _reference_files(task)
    except _Infra as exc:
        # scoring refuses this reference set (outcome `infra`): the digest
        # says so, never "no reference lockfiles"
        ref_lock: str | None = _digest({"infra": str(exc)})
    else:
        ref_locks = {n: hashlib.sha256(b).hexdigest() for n, b in ref.items()}
        ref_lock = _digest(ref_locks) if ref_locks else None
    if start_lock is None and ref_lock is None:
        return None
    return _digest({"start": start_lock, "reference": ref_lock})


# end P3 Task 5


# --- score -----------------------------------------------------------------------


def _outcome(delivery: str | None, infra: str | None, cmds: list[CommandResult]) -> str:
    if delivery == "infra":
        return "infra"
    if delivery is not None:
        return f"not_delivered:{delivery}"
    if infra is not None:
        return "infra"
    if cmds and all(c.exit_code == 0 for c in cmds):
        return "passed"
    return "failed_acceptance"


async def score(
    task: Task,
    candidate_sha: str | None,
    sandbox: validation.CheckRunner,
    *,
    source: CandidateSource,
    scratch: Path,
    warm: WarmConfig,
    delivery: str | None = None,
    warm_cache: Path | None = None,
) -> Score:
    """Score `candidate_sha` against `task`'s hidden acceptance (see the
    module docstring). `delivery` is the eval operator's `not_delivered`
    reason (None: delivered). The scratch checkout and logs are kept under
    a new directory in `scratch`; the warm cache is `warm_cache` (default
    `scratch/warm-cache`)."""
    if task.spec.accept is None:
        raise ValueError(f"{task.id} is not a delivery task")
    if delivery is not None and delivery not in STOPS:
        raise ValueError(f"unknown delivery stop {delivery!r}")
    start = task.spec.start_sha
    runner = sandbox.describe()
    checkout: Path | None = None
    src: str | None = None
    record = NO_WARM
    cand_files: dict[str, str] = {}
    reset: list[str] = []
    changed: list[str] = []
    blockers: list[str] = []
    cmds: list[CommandResult] = []
    infra: str | None = None
    try:
        if candidate_sha is None:
            if delivery is None:
                raise _Infra("the delivery ended delivered with no candidate")
        else:
            scratch.mkdir(parents=True, exist_ok=True)
            work = Path(tempfile.mkdtemp(prefix=f"{task.id}-", dir=scratch))
            checkout, logs = work / "checkout", work / "logs"
            argvs = _argvs(task)
            ref = _reference_files(task)
            src = await asyncio.to_thread(_fill, checkout, start, candidate_sha, source)
            await asyncio.to_thread(_checkout, checkout, start)
            start_tree = await asyncio.to_thread(_tree, checkout, start)
            cache_root = warm_cache or scratch / "warm-cache"
            warmed = await asyncio.to_thread(
                _warm,
                task,
                warm,
                checkout,
                start,
                start_tree,
                ref,
                cache_root,
                logs,
            )
            record = warmed.record
            if warmed.problem is not None:
                raise _Infra(warmed.problem)
            # R16/R18: the guard reads the warm's own files, before the
            # candidate can add any
            foreign = await asyncio.to_thread(
                _foreign_paths, checkout, warmed.outputs, (scratch, cache_root)
            )
            if foreign:
                raise _Infra(
                    "the warm output names another scratch checkout, so the "
                    f"tests could import other code: {'; '.join(foreign[:3])}"
                )
            aside = work / "warm-aside"
            await asyncio.to_thread(_set_aside, checkout, aside, warmed.outputs)
            await asyncio.to_thread(_checkout, checkout, candidate_sha)
            cand_files = await asyncio.to_thread(_root_lockfiles, checkout)
            cand_tree = await asyncio.to_thread(_tree, checkout, candidate_sha)
            reset, changed = await asyncio.to_thread(
                _reset_scorer_files, checkout, start, start_tree, cand_tree
            )
            blockers = await asyncio.to_thread(
                _restore_warm, checkout, aside, warmed.outputs, cand_tree
            )
            await asyncio.to_thread(_overlay, task, checkout)
            if warmed.declared and not record.ran:
                raise _Infra(
                    "the start or reference tree declares dependencies "
                    f"({', '.join(warmed.declared)}) but nothing was warmed: "
                    f"repos.yaml has no eval_harvest.setup for {task.spec.repo!r} "
                    "and it is not a uv repo, and the offline sandbox cannot "
                    "install them; fix: set eval_harvest.setup"
                )
            cmds = await _accept(sandbox, checkout, argvs, warm.accept_timeout, logs)
    except _Infra as exc:
        infra = str(exc)
    except MirrorError as exc:
        infra = f"the scratch checkout could not be made: {exc}"
    except OSError as exc:  # a file in the overlay's way, a full disk
        infra = f"the scratch checkout could not be prepared: {exc}"
    if delivery == "infra" and infra is None:
        infra = "the delivery stopped on an infrastructure failure"
    return Score(
        task_id=task.id,
        start_sha=start,
        candidate_sha=candidate_sha,
        outcome=_outcome(delivery, infra, cmds),
        delivery=delivery,
        source=src,
        checkout=checkout,
        commands=cmds,
        warm=record,
        candidate_lockfiles=cand_files,
        scorer_files_reset=reset,
        scorer_config_changed=changed,
        warm_blockers_removed=blockers,
        infra_reason=infra,
        runner=runner,
    )
