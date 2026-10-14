"""Scoring an eval attempt (P3 Task 4; 008 draft §3.2, rulings R8 and R10).

`score(task, candidate_sha, sandbox, ...)` scores every attempt, whatever
its terminal status:

1. A scratch checkout under `scratch/` is filled from the **mirror's**
   copy of the candidate, never from the agent's workspace: the mirror
   (start_sha's ancestors) first, then the candidate from the capture's
   `candidate.bundle`, or else from the eval clone (its main checkout; a
   linked worktree, which is an agent workspace, is refused).
2. The warm step (R10) runs outside the agent, with the network, at
   `start_sha` (repo history, not agent code): the repo's
   `eval_harvest.setup`, or `uv sync --frozen` for a uv repo (a `uv.lock`).
   Its caches go under the checkout's `.switchboard/home`, the HOME the
   offline sandbox gives its commands, so they find what was warmed. It is
   recorded: whether it ran, what, the exit codes and the lockfile hash.
3. The checkout moves to the candidate (warmed files stay, untracked) and
   the hidden overlay (`<task>/accept/<repo path>`) is written over it.
4. `accept.commands` are `shlex.split` into argv (never a shell, R8) and
   run in `sandbox`, the offline validation sandbox (`validation.
   runner_for`), each after a sandbox preflight.

Outcomes (draft §3.2), exactly: `passed` (every command exits 0),
`failed_acceptance`, `not_delivered:<cap|cycle_cap|manual|cancelled|
gated>` (the delivery's stop; its candidate is still scored and its results
recorded) and `infra` (the sandbox or a launch failed, the warm failed, the
candidate could not be fetched, or the repo declares dependencies and
nothing was warmed, so the offline sandbox cannot install them; reported,
and excluded from paired comparisons).

Ways a score could lie, written down before the code:
1. read from the agent's workspace (an uncommitted file there counts): the
   checkout is a fresh repo filled by `git fetch` from the mirror, the
   bundle or the clone's object store, and its HEAD is checked;
2. the overlay not written, or written through a committed symlink to
   outside the checkout (or into `.git`): every overlay path is checked
   and a link on the way is `infra`;
3. a shell reading an accept command: argv only;
4. dependencies missing offline read as a failing test (R10): a repo that
   declares dependencies with nothing warmed is `infra` before any command
   runs, and so is a warm step that fails;
5. a sandbox that cannot start read as a failing test: a preflight or
   launch failure is `infra`;
6. a candidate the mirror never had and no bundle or clone holds: `infra`,
   with the reason, never `failed_acceptance`;
7. a warm step that runs the agent's code with the network: it runs at
   `start_sha`, before the candidate is checked out.
"""

import asyncio
import hashlib
import json
import os
import shlex
import subprocess
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from switchboard.config import RepoConfig
from switchboard.evals.answers import NOT_DELIVERED, STOPS
from switchboard.evals.capture import BUNDLE
from switchboard.evals.mirror import MirrorError, _git
from switchboard.evals.taskset import Task
from switchboard.workflow import validation

SCHEMA = "switchboard.eval_score/1"
DEFAULT_TIMEOUT = 600
UV_WARM = ["uv", "sync", "--frozen"]
# Files that declare dependencies the offline sandbox cannot fetch itself.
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
REQUIREMENTS = "requirements*.txt"
WARM_PATH = "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin"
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
    """The repo's warm step: `eval_harvest.setup` (argvs), else `uv sync
    --frozen` for a uv repo."""

    setup: list[list[str]] = field(default_factory=list)
    timeout_seconds: int = DEFAULT_TIMEOUT

    @classmethod
    def for_repo(cls, repo: RepoConfig) -> "WarmConfig":
        eh = repo.eval_harvest
        if eh is None:
            return cls()
        return cls([list(a) for a in eh.setup], eh.timeout_seconds)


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
class WarmRecord:
    ran: bool
    source: str | None  # "eval_harvest.setup" | "uv sync --frozen" | None
    at: str | None  # the commit warmed (start_sha)
    commands: list[list[str]]
    exit_codes: list[int | None]
    lock_sha256: str | None  # the lockfiles at the commit warmed
    network: bool = True

    @property
    def ok(self) -> bool:
        return self.ran and all(c == 0 for c in self.exit_codes)


NO_WARM = WarmRecord(False, None, None, [], [], None)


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
    lockfiles: dict[str, str]  # path -> sha256 in the scored checkout
    lock_sha256: str | None
    infra_reason: str | None
    runner: dict[str, Any]

    @property
    def warmed(self) -> bool:
        """The warm step ran and succeeded (R10, for Task 5's fingerprint)."""
        return self.warm.ok

    def to_json(self) -> dict[str, Any]:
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
            "warm": {
                "ran": self.warm.ran,
                "ok": self.warm.ok,
                "source": self.warm.source,
                "at": self.warm.at,
                "commands": [list(a) for a in self.warm.commands],
                "exit_codes": list(self.warm.exit_codes),
                "lock_sha256": self.warm.lock_sha256,
                "network": self.warm.network,
            },
            "warmed": self.warmed,
            "lockfiles": dict(self.lockfiles),
            "lock_sha256": self.lock_sha256,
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


def _lockfiles(checkout: Path) -> dict[str, str]:
    found = [checkout / n for n in LOCKFILES if (checkout / n).is_file()]
    found += sorted(p for p in checkout.glob(REQUIREMENTS) if p.is_file())
    return {
        p.name: hashlib.sha256(p.read_bytes()).hexdigest()
        for p in sorted(set(found))
        if not p.is_symlink()
    }


def _lock_digest(files: dict[str, str]) -> str | None:
    if not files:
        return None
    text = json.dumps(files, sort_keys=True, separators=(",", ":"))
    return "sha256:" + hashlib.sha256(text.encode()).hexdigest()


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
            if rel.parts[0] == ".git" or ".." in rel.parts:
                raise _Infra(f"the overlay path {rel} is not a repo path")
            here = root
            for part in rel.parts[:-1]:
                here = here / part
                if here.is_symlink():
                    raise _Infra(
                        f"the candidate's {here.relative_to(root)} is a link; "
                        f"the overlay cannot be written through it ({rel})"
                    )
            target = root / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            if target.is_symlink() or target.exists():
                target.unlink()
            target.write_bytes((Path(base) / name).read_bytes())
            written += 1
    return written


# --- the warm step (R10) ---------------------------------------------------------


def _warm_plan(warm: WarmConfig, checkout: Path) -> tuple[str | None, list[list[str]]]:
    if warm.setup:
        return "eval_harvest.setup", [list(a) for a in warm.setup]
    if (checkout / "uv.lock").is_file():
        return "uv sync --frozen", [list(UV_WARM)]
    return None, []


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


def _run_warm(
    warm: WarmConfig, checkout: Path, start: str, logs: Path
) -> tuple[WarmRecord, str | None]:
    """Run the warm step at `start` (the checkout is there). Blocking."""
    source, plan = _warm_plan(warm, checkout)
    lock = _lock_digest(_lockfiles(checkout))
    if source is None:
        return WarmRecord(False, None, start, [], [], lock), None
    env = _warm_env(checkout)
    codes: list[int | None] = []
    problem = None
    logs.mkdir(parents=True, exist_ok=True)
    for i, argv in enumerate(plan):
        log = logs / f"warm-{i + 1}.log"
        try:
            with log.open("wb") as out:
                proc = subprocess.run(
                    argv,
                    cwd=checkout,
                    env=env,
                    stdin=subprocess.DEVNULL,
                    stdout=out,
                    stderr=subprocess.STDOUT,
                    timeout=warm.timeout_seconds,
                    check=False,
                )
        except subprocess.TimeoutExpired:
            codes.append(None)
            problem = (
                f"the warm step `{shlex.join(argv)}` timed out after "
                f"{warm.timeout_seconds}s (log: {log})"
            )
            break
        except OSError as exc:
            codes.append(None)
            problem = f"the warm step `{shlex.join(argv)}` could not start: {exc}"
            break
        codes.append(proc.returncode)
        if proc.returncode != 0:
            problem = (
                f"the warm step `{shlex.join(argv)}` exited {proc.returncode}, so "
                f"the dependencies are not installed (log: {log})"
            )
            break
    return WarmRecord(True, source, start, plan, codes, lock), problem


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


# --- score -----------------------------------------------------------------------


def _outcome(delivery: str | None, infra: str | None, cmds: list[CommandResult]) -> str:
    if delivery == "infra":
        return "infra"
    if delivery is not None:
        return f"not_delivered:{delivery}"
    if infra is not None:
        return "infra"
    return (
        "passed"
        if cmds and all(c.exit_code == 0 for c in cmds)
        else "failed_acceptance"
    )


async def score(
    task: Task,
    candidate_sha: str | None,
    sandbox: validation.CheckRunner,
    *,
    source: CandidateSource,
    scratch: Path,
    warm: WarmConfig,
    delivery: str | None = None,
) -> Score:
    """Score `candidate_sha` against `task`'s hidden acceptance (see the
    module docstring). `delivery` is the eval operator's `not_delivered`
    reason (None: delivered). The scratch checkout and logs are kept under
    a new directory in `scratch`."""
    if task.spec.accept is None:
        raise ValueError(f"{task.id} is not a delivery task")
    if delivery is not None and delivery not in STOPS:
        raise ValueError(f"unknown delivery stop {delivery!r}")
    start = task.spec.start_sha
    runner = sandbox.describe()
    timeout = warm.timeout_seconds
    checkout: Path | None = None
    src: str | None = None
    record = NO_WARM
    files: dict[str, str] = {}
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
            src = await asyncio.to_thread(_fill, checkout, start, candidate_sha, source)
            await asyncio.to_thread(_checkout, checkout, start)
            record, problem = await asyncio.to_thread(
                _run_warm, warm, checkout, start, logs
            )
            if problem is not None:
                raise _Infra(problem)
            await asyncio.to_thread(_checkout, checkout, candidate_sha)
            await asyncio.to_thread(_overlay, task, checkout)
            files = await asyncio.to_thread(_lockfiles, checkout)
            if files and not record.ran:
                raise _Infra(
                    f"the repo declares dependencies ({', '.join(files)}) but "
                    "nothing was warmed: repos.yaml has no eval_harvest.setup for "
                    f"{task.spec.repo!r} and it is not a uv repo, and the offline "
                    "sandbox cannot install them; fix: set eval_harvest.setup"
                )
            cmds = await _accept(sandbox, checkout, argvs, timeout, logs)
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
        lockfiles=files,
        lock_sha256=_lock_digest(files),
        infra_reason=infra,
        runner=runner,
    )
