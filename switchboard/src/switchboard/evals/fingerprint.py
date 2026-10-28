"""The eval run's fingerprint (`run.json`; P3 Task 5, draft §3.5, rulings R4
and R10).

What a run was measured with, in parts:

- `switchboard_version`, `checkout` (`git_sha`, `dirty`; None outside git);
- `code_digest`: the package's files, the prompt files excepted (so a prompt
  change shows only as `prompts_digest`). R4: the output schemas
  (`workflow/schemas/`) are not prompt files, so a schema change moves
  `code_digest`, not `prompts_digest`;
- `prompts_digest`: `files` is `digests.prompt_files_digest()` unchanged
  (R4: the same value every agent run's `prompt_digest` carries);
  `personas` is the persona-set digest: the `PersonaSnapshot.to_json()` of
  the delivery roles' personas in the eval database (after R9 switched its
  Codex personas to Claude), each without its `persona_id` (a new random id
  in every eval database, so it would make two identical runs differ);
- `runtimes`: the runtime versions and the model id per role (None: the
  runtime's own default);
- `settings_digest`: delivery caps, the effective default budget, egress
  (its render `staging_dir` dropped: a path, not a policy);
- `task_budget` (and `task_budget_overrides` for tasks with their own),
  after the runner's clamp of the cost cap to `--max-usd`: `--max-usd`
  enters the comparison key only this way (a run with a lower `--max-usd`
  than a task's cap is measured under a different budget, so it differs);
- `set`: the set's name, version, digest and held-out digest;
- `warm` (R10): the host tool versions and, per task, the lock digest of
  the files its warm installs from (`score.task_lock_sha256`, computed from
  the task at plan time, so it never depends on an attempt's outcome). Each
  attempt's `warmed` flag is a fact of its result row, not of the
  fingerprint.

- `workflow` (031 Task 12): `"b"` for an `eval run --workflow b`; absent
  for Deliver, so a Deliver run's fingerprint and comparison key are what
  they were (a missing part reads as `deliver`), and a B run never compares
  or resumes as a Deliver one.

`personas` and `models` are filled as the attempts run (`EvalRun`).

**Comparison key.** The fingerprint minus its timestamps (`created_at`,
`finished_at`) and minus `checkout` (ruling R20: the code SHA and dirty flag
identify the run and are checked on `--resume`, but a prompt edit makes a
checkout dirty, so in the key they would move with every change).
`changed_parts(a, b)` names the top-level parts of the key that differ.

Ways a fingerprint could lie, written down before the code:
1. a prompt change hidden in the code digest, or the code digest changed by
   a prompt edit (two parts move for one change): the prompt files are in
   `prompts_digest` only;
2. a part that differs between two identical runs (a random id, a temp
   path, a timestamp in the key): persona ids are dropped, paths in the
   delivery settings are dropped, timestamps are outside the key;
3. a budget or set change not shown: both are parts of the key;
4. `__pycache__` or editor files making the code digest host-dependent:
   bytecode is skipped.
"""

import copy
import hashlib
import json
import os
import subprocess
from collections.abc import Callable, Mapping
from importlib import metadata
from pathlib import Path
from typing import Any

import switchboard
from switchboard.config import BudgetSettings, Config
from switchboard.evals import digests
from switchboard.evals.taskset import EvalSet

FORMAT = 1
TIMESTAMPS = ("created_at", "finished_at")
NOT_IN_KEY = (*TIMESTAMPS, "checkout")  # R20
PACKAGE = Path(switchboard.__file__).resolve().parent
_SKIP_SUFFIXES = (".pyc", ".pyo")


def _digest(obj: Any) -> str:
    text = json.dumps(obj, sort_keys=True, separators=(",", ":"))
    return digests.DIGEST_PREFIX + hashlib.sha256(text.encode()).hexdigest()


def _is_prompt_file(rel: str) -> bool:
    return rel.startswith("workflow/prompts/") or rel == "workflow/prompting.py"


def code_digest(package: Path = PACKAGE) -> str:
    """sha256 over the package's files (paths and contents), except the
    prompt files (`prompts_digest`) and bytecode."""
    h = hashlib.sha256()
    files = sorted(
        (p for p in package.rglob("*") if p.is_file()),
        key=lambda p: p.relative_to(package).as_posix(),
    )
    for p in files:
        rel = p.relative_to(package).as_posix()
        if "__pycache__" in p.parts or p.suffix in _SKIP_SUFFIXES:
            continue
        if _is_prompt_file(rel):
            continue
        h.update(f"file {rel}\n".encode())
        h.update(hashlib.sha256(p.read_bytes()).digest() + b"\n")
    return digests.DIGEST_PREFIX + h.hexdigest()


def _git_out(cwd: Path, *args: str) -> str | None:
    try:
        proc = subprocess.run(
            ["git", "-C", str(cwd), *args],
            capture_output=True,
            text=True,
            timeout=30,
            # `git status` must not refresh (write) the checkout's index
            env={**os.environ, "GIT_OPTIONAL_LOCKS": "0"},
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return proc.stdout.strip() if proc.returncode == 0 else None


def checkout_of(package: Path = PACKAGE) -> dict[str, Any]:
    """The git checkout the package runs from: HEAD and whether anything in
    it differs from HEAD (untracked files included). None outside git."""
    sha = _git_out(package, "rev-parse", "HEAD")
    if sha is None:
        return {"git_sha": None, "dirty": None}
    status = _git_out(package, "status", "--porcelain", "--untracked-files=normal")
    return {"git_sha": sha, "dirty": None if status is None else bool(status)}


def switchboard_version() -> str | None:
    try:
        return metadata.version("switchboard")
    except metadata.PackageNotFoundError:
        return getattr(switchboard, "__version__", None)


def runtime_versions() -> dict[str, str | None]:
    """The Claude runtime's versions (R9: evals run Claude only): the SDK
    package and the `claude` CLI on PATH (None when it cannot be asked)."""
    try:
        sdk: str | None = metadata.version("claude-agent-sdk")
    except metadata.PackageNotFoundError:
        sdk = None
    try:
        proc = subprocess.run(
            ["claude", "--version"], capture_output=True, text=True, timeout=30
        )
        cli = (proc.stdout.strip() or None) if proc.returncode == 0 else None
    except (OSError, subprocess.SubprocessError):
        cli = None
    return {"claude_agent_sdk": sdk, "claude_cli": cli}


def settings_digest(config: Config, budget: BudgetSettings) -> str:
    """Delivery caps, the effective default budget and egress, normalized:
    the delivery settings' paths (logs, graph saves, the check-worker hop)
    are not caps and are dropped."""
    s = config.settings
    delivery = s.delivery.model_dump(mode="json")
    for key in ("validation_log_dir", "graph_saves", "check_worker_cli"):
        delivery.pop(key, None)
    return _digest(
        {
            "delivery": delivery,
            "budget": budget.model_dump(mode="json"),
            "egress": s.egress.model_dump(mode="json", exclude={"staging_dir"}),
        }
    )


def persona_set_digest(snapshots: Mapping[str, str]) -> str:
    """role -> `PersonaSnapshot.to_json()`: a digest of the set, each
    snapshot without its `persona_id` (a random id per database)."""
    rows = {}
    for role, text in snapshots.items():
        d = json.loads(text)
        d.pop("persona_id", None)
        rows[role] = d
    return _digest(rows)


def build(
    config: Config,
    es: EvalSet,
    *,
    budget: BudgetSettings,
    budget_overrides: Mapping[str, BudgetSettings],
    created_at: str,
    tool_versions: Mapping[str, str | None],
    task_locks: Mapping[str, str | None],
    versions: Callable[[], dict[str, str | None]] = runtime_versions,
    package: Path = PACKAGE,
    workflow: str = "b",  # 031 Task 12 (031 Task 14: the default)
) -> dict[str, Any]:
    """The fingerprint before any attempt ran (`prompts_digest.personas`
    and `runtimes.models` are filled as attempts run). `task_locks`: task id
    -> `score.task_lock_sha256`."""
    # 031 Task 12: the part only for B (see the module docstring)
    extra = {"workflow": workflow} if workflow != "deliver" else {}
    fp = _build(
        config, es, budget=budget, budget_overrides=budget_overrides,
        created_at=created_at, tool_versions=tool_versions,
        task_locks=task_locks, versions=versions, package=package,
    )  # fmt: skip
    return {**fp, **extra}
    # end 031 Task 12


def _build(
    config: Config,
    es: EvalSet,
    *,
    budget: BudgetSettings,
    budget_overrides: Mapping[str, BudgetSettings],
    created_at: str,
    tool_versions: Mapping[str, str | None],
    task_locks: Mapping[str, str | None],
    versions: Callable[[], dict[str, str | None]],
    package: Path,
) -> dict[str, Any]:
    workflow = package / "workflow"
    return {
        "format": FORMAT,
        "created_at": created_at,
        "switchboard_version": switchboard_version(),
        "checkout": checkout_of(package),
        "code_digest": code_digest(package),
        "prompts_digest": {
            "files": digests.prompt_files_digest(
                workflow_dir=None if package == PACKAGE else workflow
            ),
            "personas": None,
        },
        "runtimes": {"versions": dict(versions()), "models": {}},
        "settings_digest": settings_digest(config, budget),
        "task_budget": budget.model_dump(mode="json"),
        "task_budget_overrides": {
            k: v.model_dump(mode="json") for k, v in sorted(budget_overrides.items())
        },
        "set": {
            "name": es.spec.name,
            "version": es.spec.version,
            "digest": es.digest(),
            "held_out_digest": es.held_out_digest(),
        },
        "warm": {
            "tools": dict(tool_versions),
            "tasks": dict(sorted(task_locks.items())),
        },
    }


def comparison_key(fp: Mapping[str, Any]) -> dict[str, Any]:
    """The fingerprint minus its timestamps and `checkout` (R20)."""
    return {k: copy.deepcopy(v) for k, v in fp.items() if k not in NOT_IN_KEY}


def changed_parts(a: Mapping[str, Any], b: Mapping[str, Any]) -> list[str]:
    """The top-level parts whose values differ between two fingerprints'
    comparison keys."""
    ka, kb = comparison_key(a), comparison_key(b)
    return sorted(k for k in set(ka) | set(kb) if ka.get(k) != kb.get(k))
