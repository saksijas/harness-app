"""Durable runtime activation: exact binary, checkout, schema, generation.

INFRA-195: the resolution of "which checkout may run against this
database" used to live only in duplicated out-of-repo shell scripts.
It is now a first-class, durable, validated record. An activation
proves the checkout before it becomes authoritative — a full git HEAD
SHA, a clean implementation tree (``src``, ``pyproject.toml``,
``uv.lock``, no untracked files under ``src``), and a migration
maximum equal to the live database schema — then supersedes the prior
active row in one transaction. A failed validation is recorded as a
durable ``failed`` attempt while the prior activation stays active:
that is the safe rollback, and the daemon keeps running the identity
that last proved out.
"""

from __future__ import annotations

import fcntl
import os
import re
import shutil
import struct
import subprocess
import sys
import uuid
from collections.abc import Callable, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol

from hermes_orchestrator.channel_trust import _dist_tree_sha256
from hermes_orchestrator.config import PolicyConfig, RuntimeRetentionConfig
from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventInput, EventStore
from hermes_orchestrator.orchestrator_workspace import ProcessRecord, PsProcessLineage

ACTIVATION_SCHEMA_VERSION = 1

#: INFRA-585 slice S4: how many superseded generations of
#: ``runtimes/<sha>`` stay on disk once a fresh generation activates,
#: besides the ACTIVE one itself. The immediately prior generation is
#: always one of them -- ``reactivate`` rolls back to it -- so this is
#: never allowed to reach 0 (``config.RuntimeRetentionConfig`` bounds it
#: 1..20). Correction 9c01fce3 packet 3: the ONE default is the config
#: field's own; this is only that value, for callers with no policy.
DEFAULT_KEEP_GENERATIONS = RuntimeRetentionConfig().keep_generations

#: The harness-control sidecar package inside a runtime artifact: the
#: ``package_root`` a trust anchor measures (``main.js``'s
#: ``parents[2]``, see ``runtime.resolve_sidecar_entry``).
SIDECAR_PACKAGE = Path("channels") / "hermes-control"

#: INFRA-613: the apply health probe waits for the recent p95 of measured
#: daemon startups (``RuntimeActivator.startup_durations``: from the
#: journaled ``activation.kickstarted``, else ``reconciliation.started``,
#: to ``daemon.started``) plus this margin, and never less than the
#: configured floor (``policies.activation_verify_floor_seconds``,
#: default 300s). The margin covers what the measurement cannot see: a
#: start no activation kickstarted has no kickstart row, so its wait
#: before reconciliation (the old daemon releasing ``daemon.lock``) is
#: not in its sample (INFRA-616 proposal 1).
APPLY_VERIFY_MARGIN_SECONDS = 60.0
#: The floor for a caller with no policy -- the config field's own default.
APPLY_VERIFY_FLOOR_SECONDS = PolicyConfig.model_fields[
    "activation_verify_floor_seconds"
].default
#: The most the derived probe timeout ever waits, however slow the
#: history: a daemon that hangs without crashing is rolled back within
#: this. A startup sample longer than this is not a startup (a failed
#: kickstart, or a laptop asleep between kickstart and start) and is
#: dropped. The config floor's upper bound (``le=3600``) matches it.
APPLY_VERIFY_CAP_SECONDS = 3600.0
#: How many recent measured startups the p95 is taken over.
APPLY_STARTUP_SAMPLES = 20
APPLY_POLL_SECONDS = 1.0


def startup_p95(durations: Sequence[float]) -> float | None:
    """Nearest-rank p95 of measured startup seconds; ``None`` with no history."""

    if not durations:
        return None
    ordered = sorted(durations)
    rank = max(1, -(-95 * len(ordered) // 100))
    return ordered[rank - 1]


@dataclass(frozen=True, slots=True)
class VerifyTimeout:
    """The health probe's timeout and why it is that long (INFRA-613)."""

    seconds: float
    basis: str


def verify_timeout_for(
    durations: Sequence[float],
    *,
    floor_seconds: float = APPLY_VERIFY_FLOOR_SECONDS,
    margin_seconds: float = APPLY_VERIFY_MARGIN_SECONDS,
    cap_seconds: float = APPLY_VERIFY_CAP_SECONDS,
) -> VerifyTimeout:
    """``max(floor, min(p95(durations) + margin, cap))``, basis spelled out."""

    p95 = startup_p95(durations)
    if p95 is None:
        return VerifyTimeout(
            seconds=floor_seconds,
            basis=f"floor {floor_seconds:g}s (no measured startups)",
        )
    measured = p95 + margin_seconds
    if measured <= floor_seconds:
        return VerifyTimeout(
            seconds=floor_seconds,
            basis=(
                f"floor {floor_seconds:g}s (startup p95 {p95:g}s over "
                f"{len(durations)} starts + {margin_seconds:g}s margin is "
                "below it)"
            ),
        )
    if measured > cap_seconds:
        return VerifyTimeout(
            seconds=cap_seconds,
            basis=(
                f"cap {cap_seconds:g}s (startup p95 {p95:g}s over "
                f"{len(durations)} starts + {margin_seconds:g}s margin is "
                "above it)"
            ),
        )
    return VerifyTimeout(
        seconds=measured,
        basis=(
            f"startup p95 {p95:g}s over {len(durations)} starts + "
            f"{margin_seconds:g}s margin (floor {floor_seconds:g}s, cap "
            f"{cap_seconds:g}s)"
        ),
    )


def _parse_stamp(value: str) -> datetime | None:
    try:
        stamp = datetime.fromisoformat(value)
    except ValueError:
        return None
    return stamp if stamp.tzinfo is not None else stamp.replace(tzinfo=UTC)

_SHA_PATTERN = re.compile(r"^[0-9a-f]{40}$")
_MIGRATION_NAME = re.compile(r"^(\d{4})_.+\.sql$")


class ActivationRefused(RuntimeError):
    """The checkout failed validation; the prior activation stays active."""


@dataclass(frozen=True, slots=True)
class RuntimeActivation:
    """One durable runtime identity record."""

    activation_id: str
    schema_version: int
    generation: int
    binary_path: str
    checkout_root: str
    git_sha: str
    database_schema: int
    state: str
    reason: str | None
    activated_at: str


def materialize_artifact(
    *,
    state_dir: Path,
    checkout_root: Path,
    git_sha: str,
    run: Callable[..., subprocess.CompletedProcess[str]] | None = None,
    build_sidecar: Callable[[Path], None] | None = None,
) -> Path:
    """Materialize one immutable runtime artifact for an exact commit.

    The exact tree of ``git_sha`` is exported into
    ``<state_dir>/runtimes/<sha>/`` with a ``RUNTIME_SHA`` marker,
    built in a temporary sibling and atomically renamed, so the
    artifact either exists completely or not at all; an existing
    complete artifact is reused (idempotent). Artifacts never depend
    on the disposable checkout they were exported from.
    """

    runner = run or subprocess.run
    builder = build_sidecar or (
        lambda sidecar: _npm_sidecar_build(sidecar, run=runner)
    )
    runtimes = state_dir / "runtimes"
    target = runtimes / git_sha
    marker = target / "RUNTIME_SHA"
    if marker.is_file():
        if marker.read_text(encoding="ascii").strip() != git_sha:
            raise ActivationRefused(
                f"runtime artifact {target} carries a foreign RUNTIME_SHA"
            )
        # A reused artifact restarts ``prune_runtimes``'s
        # materialisation grace (``UNACTIVATED_RUNTIME_GRACE_SECONDS``)
        # for the ``prepare`` -> commit window that follows.
        with suppress(OSError):
            os.utime(marker)
        return target
    runtimes.mkdir(parents=True, exist_ok=True)
    staging = runtimes / f".{git_sha}.tmp-{os.getpid()}"
    archive = runtimes / f".{git_sha}.tar-{os.getpid()}"
    try:
        staging.mkdir()
        exported = runner(
            (
                "git",
                "-C",
                str(checkout_root),
                "archive",
                "--format=tar",
                "-o",
                str(archive),
                git_sha,
            ),
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
        if exported.returncode != 0:
            raise ActivationRefused(
                f"could not export {git_sha[:12]} from {checkout_root}"
            )
        extracted = runner(
            ("tar", "-xf", str(archive), "-C", str(staging)),
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
        if extracted.returncode != 0:
            raise ActivationRefused(
                f"could not extract the {git_sha[:12]} artifact"
            )
        _materialize_sidecar(
            source=checkout_root, staging=staging, build=builder
        )
        (staging / "RUNTIME_SHA").write_text(
            git_sha + "\n", encoding="ascii"
        )
        try:
            staging.rename(target)
        except OSError:
            # A concurrent materialization won the rename; the complete
            # existing artifact is authoritative.
            if not marker.is_file():
                raise
    finally:
        archive.unlink(missing_ok=True)
        if staging.is_dir() and staging != target:
            shutil.rmtree(staging, ignore_errors=True)
    return target


def seal_sidecar(artifact: Path) -> dict[str, str]:
    """INFRA-496: make the artifact's sidecar files read-only and return
    the seal ``runtime-activate`` records for this generation.

    Every regular file under the sidecar package loses its write bits
    (``chmod a-w``; symlinks are skipped, never followed). The seal is
    the package root and the same ``_dist_tree_sha256`` a trust anchor
    records: a sha256 per file, folded with its relative path, so any
    edit, addition, removal or rename changes it. Directories stay
    writable, so the artifact can still be removed as a whole. This
    catches ACCIDENTAL drift; the sidecar registration checks remain
    the security boundary.
    """

    package_root = artifact / SIDECAR_PACKAGE
    if not package_root.is_dir():
        raise ActivationRefused(
            f"{artifact} carries no {SIDECAR_PACKAGE}; refusing to activate "
            "an artifact without a sidecar to seal"
        )
    for path in package_root.rglob("*"):
        if path.is_symlink() or not path.is_file():
            continue
        mode = path.stat().st_mode
        if mode & 0o222:
            path.chmod(mode & ~0o222)
    return {
        "package_root": str(package_root),
        "tree_sha256": _dist_tree_sha256(package_root),
    }


def _npm_sidecar_build(
    sidecar: Path,
    *,
    run: Callable[..., subprocess.CompletedProcess[str]],
) -> None:
    """Build the harness-control sidecar inside an exported candidate tree.

    A fresh ``git archive`` export carries no ``node_modules``, so the
    exact locked dependencies are installed first, then the build runs
    — both bounded, with the failing step's output surfaced so the
    refusal is actionable. INFRA-241: ``npm ci``'s install still
    resolves the exact locked dependencies, but its audit/fund network
    requests are disabled — that bulk audit request was stalling
    activation for 5+ minutes — via both the argv flags and the
    equivalent env vars, so nothing npm shells out to during the build
    can re-enable them.
    """

    env = {**os.environ, "NPM_CONFIG_AUDIT": "false", "NPM_CONFIG_FUND": "false"}
    for step in (("npm", "ci", "--no-audit", "--no-fund"), ("npm", "run", "build")):
        completed = run(
            step,
            cwd=str(sidecar),
            capture_output=True,
            text=True,
            timeout=600,
            check=False,
            env=env,
        )
        if completed.returncode != 0:
            detail = (completed.stderr or completed.stdout or "").strip()
            raise ActivationRefused(
                f"the harness-control sidecar build step '{' '.join(step)}' "
                f"failed in {sidecar}: {detail[-500:]}"
            )


def _materialize_sidecar(
    *, source: Path, staging: Path, build: Callable[[Path], None]
) -> None:
    """Build the harness-control sidecar from the exported candidate source.

    The sidecar's ``dist/`` is compiled JS output that Git never tracks
    (it is gitignored), so ``git archive`` — the export this function
    runs after — never carries it. The mutable source checkout's own
    ``dist`` is never consulted either: those bytes may be a stale
    build of some other commit's sidecar source. Instead ``build`` runs
    against the exported candidate source inside the staging artifact,
    so the materialized ``dist`` provably comes from the exact tree of
    the candidate commit. A build that fails, or completes without
    producing ``dist/``, refuses materialization the same way a failed
    export or extract does, so the caller sees a durable ``failed``
    attempt (via :meth:`RuntimeActivator.activate_artifact`) rather
    than a channel-less or foreign-build runtime discovered later at
    launch time.
    """

    sidecar_staging = staging / "channels" / "hermes-control"
    # ``channels/hermes-control`` itself may already exist from tracked
    # files the git-archive export just extracted (package.json, src,
    # ...); ``dist/`` — always gitignored — is exclusively the build's
    # to create.
    sidecar_staging.mkdir(parents=True, exist_ok=True)
    try:
        build(sidecar_staging)
    except ActivationRefused:
        raise
    except Exception as error:
        raise ActivationRefused(
            "the harness-control sidecar build failed against the exported "
            f"candidate source in {sidecar_staging}: {error}"
        ) from error
    if not (sidecar_staging / "dist").is_dir():
        raise ActivationRefused(
            "the harness-control sidecar build completed without producing "
            "channels/hermes-control/dist; refusing to materialize an "
            "artifact without a sidecar build"
        )
    protocol = sidecar_staging / "PROTOCOL.md"
    if not protocol.is_file():
        protocol_source = source / "channels" / "hermes-control" / "PROTOCOL.md"
        if not protocol_source.is_file():
            raise ActivationRefused(
                f"{source} is missing channels/hermes-control/PROTOCOL.md; "
                "refusing to materialize an artifact without the sidecar "
                "wire contract"
            )
        shutil.copy2(protocol_source, protocol)


def checkout_migration_max(checkout_root: Path) -> int:
    """The highest migration a checkout carries; 0 when it has none."""

    migrations = checkout_root / "src" / "hermes_orchestrator" / "migrations"
    highest = 0
    if migrations.is_dir():
        for entry in migrations.iterdir():
            match = _MIGRATION_NAME.match(entry.name)
            if match is not None:
                highest = max(highest, int(match.group(1)))
    return highest


#: A leftover ``.<sha>.rm-<suffix>`` directory: a prior prune renamed it
#: out of its identity name before removing it, then crashed or was
#: killed before the ``rmtree`` finished. It is never a real generation
#: (the rename already stripped the name any ``runtime_activations`` row
#: or ``RUNTIME_SHA`` marker could match), so the next pass finishes it
#: unconditionally. ``runtime.inventory_runtimes`` recognises the same
#: pattern (``'prune_residue'``) rather than calling it an unexpected
#: dotfile.
RUNTIME_TRASH_PATTERN = re.compile(r"^\.([0-9a-f]{40})\.rm-[0-9A-Za-z-]+$")

#: ``activation_applies`` states an apply can still move on from
#: (migration 0044's protocol: ``intended`` -> ``activated`` ->
#: ``restarted`` -> ``verified``/``rolled_back``/``ambiguous``, or
#: ``refused``). While a row sits in one of these, its target runtime may
#: be materialised but not yet ACTIVE (``prepare`` can run for minutes),
#: so class E never removes it.
IN_FLIGHT_APPLY_STATES = ("intended", "activated", "restarted")

#: How long a runtime outside the generation window stays protected
#: after its ``RUNTIME_SHA`` marker was written (or refreshed on reuse,
#: see :func:`materialize_artifact`), whether or not a ledger row ever
#: activated it (correction 9c01fce3 packet 3). A plain
#: ``runtime-activate`` (no ``--apply``) journals no apply row, so this
#: is what covers its materialise -> ``prepare`` -> commit window,
#: including a re-activation of an old sha; an abandoned or failed
#: materialisation is reclaimed once it passes.
UNACTIVATED_RUNTIME_GRACE_SECONDS = 3600.0


@dataclass(frozen=True, slots=True)
class RuntimePruneReport:
    """What one ``prune_runtimes`` pass removed, kept, and why.

    ``kept`` and ``removed`` are ``(git_sha, reason)`` pairs so a caller
    can print or return the exact plan (INFRA-585 S4); ``finished``
    names any leftover ``.<sha>.rm-*`` directory from an interrupted
    prior pass that this pass swept up before looking at live
    generations. ``error`` is set when the pass itself failed (it never
    raises -- see :func:`prune_runtimes`); whatever it had removed before
    the failure is still listed.
    """

    kept: tuple[tuple[str, str], ...]
    removed: tuple[tuple[str, str], ...]
    finished: tuple[str, ...]
    error: str | None = None


#: The kept-reason prefixes :func:`prune_runtimes` gives a removal
#: candidate it could not remove (correction 9c01fce3 packet 6(c)).
PRUNE_BLOCKED_REASONS = ("in_use", "process_scan_unavailable", "remove_failed")


def runtime_prune_summary(report: RuntimePruneReport) -> dict[str, Any]:
    """The durable, JSON-shaped outcome of one :func:`prune_runtimes`
    pass: the removed shas, finished trash directories, the pass's own
    ``error`` text, and how many removal candidates each
    :data:`PRUNE_BLOCKED_REASONS` reason kept. The one projection the
    activation journal, ``runtime-activate`` output and the
    ``disk.reclaim_pass`` payload all use."""

    blocked = dict.fromkeys(PRUNE_BLOCKED_REASONS, 0)
    for _sha, reason in report.kept:
        key = reason.split(":", 1)[0]
        if key in blocked:
            blocked[key] += 1
    return {
        "removed": [sha for sha, _reason in report.removed],
        "finished": list(report.finished),
        "error": report.error,
        "blocked": blocked,
    }


def _generation_window_shas(database: Database, *, keep_generations: int) -> set[str]:
    """The ACTIVE generation's sha plus the last ``keep_generations``
    DISTINCT superseded shas. ``runtime.inventory_runtimes`` already
    proves the active and the immediate rollback generation; this is
    only the wider configured rollback window on top of it.

    Correction 9c01fce3 packet 3: a sha re-activated more than once has
    several ledger rows (one per generation); a superseded row whose sha
    is already kept (the active sha itself, or a newer superseded row of
    the same sha) does not use up a window slot, so the window always
    spans ``keep_generations`` distinct rollback targets."""

    rows = database.execute(
        "SELECT git_sha, state FROM runtime_activations WHERE state IN "
        "('active', 'superseded') ORDER BY generation DESC"
    ).fetchall()
    kept = {str(row["git_sha"]) for row in rows if row["state"] == "active"}
    superseded_kept = 0
    for row in rows:
        sha = str(row["git_sha"])
        if row["state"] != "superseded" or sha in kept:
            continue
        if superseded_kept >= keep_generations:
            break
        kept.add(sha)
        superseded_kept += 1
    return kept


def _checkout_head(checkout: Path) -> str | None:
    if not checkout.is_dir():
        return None
    try:
        completed = subprocess.run(
            ("git", "-C", str(checkout), "rev-parse", "HEAD"),
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    head = completed.stdout.strip() if completed.returncode == 0 else ""
    return head if _SHA_PATTERN.match(head) else None


def _in_flight_apply_shas(database: Database) -> set[str]:
    """Every sha an in-flight ``activation_applies`` row names: the
    ``activate:<sha>`` intent id, a ``target_checkout`` whose basename is
    a sha (``state_dir/checkouts/<sha>``, or the artifact itself), the
    target generation's sha once one was recorded -- and, for a row
    naming no sha any of those ways (an ``intended`` operator
    ``runtime-activate --apply`` from a working checkout), that
    checkout's current HEAD, the commit ``activate_artifact`` is
    materialising."""

    placeholders = ", ".join("?" for _ in IN_FLIGHT_APPLY_STATES)
    rows = database.execute(
        "SELECT a.apply_id, a.target_checkout, r.git_sha AS target_sha "
        "FROM activation_applies a LEFT JOIN runtime_activations r "
        "ON r.generation = a.target_generation "
        f"WHERE a.state IN ({placeholders})",
        IN_FLIGHT_APPLY_STATES,
    ).fetchall()
    shas: set[str] = set()
    for row in rows:
        apply_id = str(row["apply_id"])
        candidates = [
            apply_id.removeprefix("activate:"),
            Path(str(row["target_checkout"] or "")).name,
            str(row["target_sha"] or ""),
        ]
        named = {value for value in candidates if _SHA_PATTERN.match(value)}
        if not named and row["target_checkout"]:
            head = _checkout_head(Path(str(row["target_checkout"])))
            if head is not None:
                named.add(head)
        shas |= named
    return shas


def _runtime_keep_plan(
    database: Database,
    runtimes_dir: Path,
    *,
    keep_generations: int,
    now: datetime,
    grace_seconds: float,
) -> dict[str, tuple[bool, str]]:
    """``sha -> (removable, reason)`` for every ``runtimes/<sha>`` entry.

    Built on INFRA-298's read-only observation and keep verdict
    (:func:`runtime.inventory_runtimes` + :func:`runtime.
    runtime_keep_set_decision`) -- the active runtime, the immediate
    rollback, an interrupted pointer publication, an active channel trust
    anchor, a live ``process_leases`` cwd, an ambiguous ledger, an
    identity mismatch or a fenced root all keep there. A runtime is only
    removable when that verdict is the bare ``'unknown_reference'`` (an
    identity-proven, existing runtime nothing names) AND it is outside
    the configured generation window, no in-flight apply names it, its
    ``RUNTIME_SHA`` marker equals its name, and its marker is older than
    the materialisation grace (whether or not a ledger row ever
    activated it: a reuse refreshes the marker).
    """

    from hermes_orchestrator.runtime import (
        inventory_runtimes,
        runtime_keep_set_decision,
    )

    window = _generation_window_shas(database, keep_generations=keep_generations)
    in_flight = _in_flight_apply_shas(database)
    activated = {
        str(row["git_sha"])
        for row in database.execute(
            "SELECT DISTINCT git_sha FROM runtime_activations "
            "WHERE state IN ('active', 'superseded')"
        ).fetchall()
    }
    root = os.path.normpath(str(runtimes_dir))
    plan: dict[str, tuple[bool, str]] = {}
    for observation in inventory_runtimes(runtimes_dir.parent, database):
        if observation.artifact_class != "runtime":
            continue
        parent, name = os.path.split(observation.path)
        if parent != root or _SHA_PATTERN.match(name) is None:
            continue
        decision = runtime_keep_set_decision(observation)
        if decision.keep is False:
            continue
        if decision.keep is True or decision.reasons != ("unknown_reference",):
            plan[name] = (False, ",".join(decision.reasons))
            continue
        if name in window:
            plan[name] = (False, "kept generation (rollback window)")
            continue
        if name in in_flight:
            plan[name] = (False, "apply_in_flight")
            continue
        marker = Path(observation.path) / "RUNTIME_SHA"
        try:
            marker_value = marker.read_text(encoding="ascii").strip()
            marker_age = now.timestamp() - marker.stat().st_mtime
        except OSError:
            marker_value, marker_age = None, 0.0
        if marker_value != name:
            plan[name] = (
                False,
                "RUNTIME_SHA marker missing or mismatched; not provably "
                "this generation's artifact",
            )
            continue
        if marker_age < grace_seconds:
            # Correction 9c01fce3 packet 3: ``materialize_artifact``
            # refreshes the marker when it REUSES an artifact, so a
            # previously activated sha being activated again (a plain
            # ``runtime-activate`` or a rollback to an old sha, with no
            # apply row) is inside this grace for its prepare -> commit
            # window too -- not only a never-activated one.
            plan[name] = (
                False,
                "materialized, not yet activated"
                if name not in activated
                else "reused, inside the materialization grace",
            )
            continue
        if name not in activated:
            plan[name] = (True, "never activated; past the materialization grace")
            continue
        plan[name] = (True, "superseded beyond keep_generations")
    return plan


def retained_runtime_shas(
    database: Database,
    *,
    runtimes_dir: Path,
    keep_generations: int,
    now: datetime | None = None,
    grace_seconds: float = UNACTIVATED_RUNTIME_GRACE_SECONDS,
) -> set[str]:
    """Every runtime sha class E keeps: the generation window and every
    in-flight apply's sha (whether or not its directory exists yet), plus
    every on-disk runtime :func:`_runtime_keep_plan` keeps. Class F
    (``cli._referenced_checkout_shas``) keeps a checkout by this same
    set, so a runtime and the checkout it was exported from are retained
    together."""

    plan = _runtime_keep_plan(
        database,
        runtimes_dir,
        keep_generations=keep_generations,
        now=now or datetime.now(UTC),
        grace_seconds=grace_seconds,
    )
    return (
        _generation_window_shas(database, keep_generations=keep_generations)
        | _in_flight_apply_shas(database)
        | {sha for sha, (removable, _reason) in plan.items() if not removable}
    )


def _finish_interrupted_removals(runtimes_dir: Path) -> list[str]:
    finished: list[str] = []
    try:
        entries = list(os.scandir(runtimes_dir))
    except OSError:
        return finished
    for entry in entries:
        match = RUNTIME_TRASH_PATTERN.match(entry.name)
        if match is None:
            continue
        shutil.rmtree(entry.path, ignore_errors=True)
        finished.append(match.group(1))
    return finished


def _directory_in_use(target: Path, processes: Sequence[ProcessRecord]) -> bool:
    """Whether any scanned process's argv (which ``ProcessRecord.command``
    holds in full, executable included) names a path under ``target``
    (INFRA-585 S4 follow-up: a daemon, sidecar, or seat hook launched
    from an older generation must never have its own running binary
    unlinked from under it -- Python lazy-imports modules, so that can
    crash it well after the rename-then-rmtree below)."""

    needle = str(target)
    return any(needle in record.command for record in processes)


def _remove_runtime_dir(target: Path) -> bool:
    """Rename-then-rmtree (class E): the directory disappears from its
    identity name atomically, so a crash mid-``rmtree`` leaves only a
    ``.<sha>.rm-*`` trash directory a later pass finishes -- never a
    half-removed ``runtimes/<sha>`` a live reader could still resolve.

    ``False`` when ``target`` is already gone: a concurrent pruner won
    the rename, which is a no-op here, never an error."""

    trash = target.parent / f".{target.name}.rm-{os.getpid()}-{uuid.uuid4().hex[:8]}"
    try:
        target.rename(trash)
    except FileNotFoundError:
        return False
    shutil.rmtree(trash, ignore_errors=True)
    return True


def prune_runtimes(
    database: Database,
    *,
    runtimes_dir: Path,
    keep_generations: int,
    process_table: Callable[[], Sequence[ProcessRecord]] | None = None,
    now: Callable[[], datetime] | None = None,
    grace_seconds: float = UNACTIVATED_RUNTIME_GRACE_SECONDS,
) -> RuntimePruneReport:
    """Remove every ``runtimes/<sha>`` this host no longer needs (class E).

    The keep decision is :func:`_runtime_keep_plan` -- INFRA-298's
    ``inventory_runtimes``/``runtime_keep_set_decision`` plus the
    configured generation window, in-flight applies, the ``RUNTIME_SHA``
    marker identity check and the materialisation grace. Each removal
    candidate is re-decided immediately before it is removed (a fresh
    plan and a fresh process-table scan), so an apply journaled, a lease
    taken or a process started since the pass began still protects it.

    A candidate is kept ``"in_use"`` when the process table
    (``process_table``, defaulting to ``PsProcessLineage().process_table``,
    the ``ps -axo pid=,ppid=,command=`` port ``OrchestratorWorkspace
    Lifecycle`` already scans) shows a live process with the directory
    under its argv: Python lazy-imports modules, so removing it under
    such a process could crash it later. A real ``ps`` always lists at
    least itself, so an empty result -- like a raising scan -- keeps the
    candidate ``"process_scan_unavailable"``, fail-closed.

    Finishes any leftover ``.<sha>.rm-*`` trash directory from an
    interrupted prior pass first. Two pruners racing on one directory:
    one wins the rename, the other's is a no-op. Never raises: a failure
    is returned as ``error`` with whatever was already removed. Read-only
    over the database.
    """

    clock = now or (lambda: datetime.now(UTC))
    scan = process_table or PsProcessLineage().process_table
    kept: list[tuple[str, str]] = []
    removed: list[tuple[str, str]] = []
    finished: list[str] = []

    def plan() -> dict[str, tuple[bool, str]]:
        return _runtime_keep_plan(
            database,
            runtimes_dir,
            keep_generations=keep_generations,
            now=clock(),
            grace_seconds=grace_seconds,
        )

    try:
        finished = _finish_interrupted_removals(runtimes_dir)
        if not runtimes_dir.is_dir():
            return RuntimePruneReport(kept=(), removed=(), finished=tuple(finished))
        for name, (removable, reason) in sorted(plan().items()):
            if not removable:
                kept.append((name, reason))
                continue
            fresh = plan().get(name)
            if fresh is None:
                continue  # already gone: a concurrent pruner removed it
            if not fresh[0]:
                kept.append((name, fresh[1]))
                continue
            target = runtimes_dir / name
            try:
                processes = tuple(scan())
            except Exception:
                processes = ()
            if not processes:
                kept.append((name, "process_scan_unavailable"))
                continue
            if _directory_in_use(target, processes):
                kept.append((name, "in_use"))
                continue
            try:
                if _remove_runtime_dir(target):
                    removed.append((name, fresh[1]))
            except OSError as error:
                kept.append((name, f"remove_failed: {error}"))
    except Exception as error:
        return RuntimePruneReport(
            kept=tuple(kept),
            removed=tuple(removed),
            finished=tuple(finished),
            error=f"{type(error).__name__}: {error}",
        )
    return RuntimePruneReport(
        kept=tuple(kept), removed=tuple(removed), finished=tuple(finished)
    )


class RuntimeActivator:
    """Validate, record, and supersede durable runtime activations."""

    def __init__(
        self,
        database: Database,
        *,
        events: EventStore,
        ids: Callable[[], str] | None = None,
        now: Callable[[], datetime] | None = None,
        run: Callable[..., subprocess.CompletedProcess[str]] | None = None,
        sidecar_build: Callable[[Path], None] | None = None,
        keep_generations: int = DEFAULT_KEEP_GENERATIONS,
    ) -> None:
        self._database = database
        self._events = events
        self._ids = ids or (lambda: uuid.uuid4().hex)
        self._now = now or (lambda: datetime.now(UTC))
        self._run = run or subprocess.run
        self._sidecar_build = sidecar_build
        self._keep_generations = keep_generations
        #: The most recent :func:`prune_runtimes` outcome (INFRA-585 S4),
        #: for a caller (``ActivationApplier.apply``, ``runtime-activate``)
        #: to print or return alongside the activation it just made. Only
        #: an artifact-based activation prunes; ``None`` otherwise.
        self.last_runtime_prune: RuntimePruneReport | None = None

    def current(self) -> RuntimeActivation | None:
        row = self._database.execute(
            "SELECT * FROM runtime_activations WHERE state = 'active'"
        ).fetchone()
        return None if row is None else self._record(row)

    def _commit_active_artifact(
        self,
        *,
        binary_path: Path,
        checkout_root: Path,
        git_sha: str,
        reason: str | None,
        expected_active_id: str | None = None,
        rollback: bool = False,
    ) -> RuntimeActivation:
        """Commit the ledger first, then publish the derived pointer.

        No service may ever resolve an identity the ledger does not
        name, so the pointer is written only after the activation row
        is durably committed. A pointer publish that then fails is
        compensated: the fresh row is marked ``failed`` and the prior
        activation is restored ``active`` in one transaction, leaving
        ledger, pointer, and running services coherent on the prior
        generation. (A crash between commit and publish leaves a stale
        pointer that the next confirmed startup self-heals from the
        ledger.)

        ``rollback=True`` (set only by ``reactivate``) means this
        generation already ran once: a seal failure reinstates it with
        a null ``sidecar_seal`` rather than refusing (INFRA-496 critic
        follow-up M1). Forward activation (``rollback=False``) still
        fails closed on a seal failure.
        """

        prior = self.current()
        seal: dict[str, str] | None
        try:
            seal = seal_sidecar(checkout_root)
        except (OSError, ActivationRefused) as error:
            if not rollback:
                refusal = ActivationRefused(
                    f"the sidecar could not be sealed: {error}"
                )
                self._record_attempt(
                    state="failed",
                    binary_path=binary_path,
                    checkout_root=checkout_root,
                    git_sha=git_sha,
                    reason=str(refusal),
                )
                raise refusal from error
            seal = None
        record = self._record_attempt(
            state="active",
            binary_path=binary_path,
            checkout_root=checkout_root,
            git_sha=git_sha,
            reason=reason,
            expected_active_id=expected_active_id,
            sidecar_seal=seal,
        )
        try:
            self._write_active_pointer(checkout_root)
        except Exception as error:
            stamp = self._now().isoformat()
            with self._database.transaction() as connection:
                connection.execute(
                    "UPDATE runtime_activations SET state = 'failed', "
                    "reason = ?, updated_at = ? WHERE activation_id = ? "
                    "AND state = 'active'",
                    (
                        f"ACTIVE pointer publish failed: {error}",
                        stamp,
                        record.activation_id,
                    ),
                )
                if prior is not None:
                    connection.execute(
                        "UPDATE runtime_activations SET state = 'active', "
                        "updated_at = ? WHERE activation_id = ? "
                        "AND state = 'superseded'",
                        (stamp, prior.activation_id),
                    )
                self._events.append(
                    connection,
                    EventInput(
                        event_type="runtime_activation.failed",
                        aggregate_type="runtime_activation",
                        aggregate_id=record.activation_id,
                        payload={
                            "generation": record.generation,
                            "reason": "ACTIVE pointer publish failed; "
                            "prior activation restored",
                        },
                    ),
                )
            raise ActivationRefused(
                f"the ACTIVE pointer could not be published ({error}); "
                "the prior activation was restored"
            ) from error
        # INFRA-585 S4: prune superseded ``runtimes/<sha>`` generations
        # only now that this generation is durably ACTIVE and the
        # pointer publish above proved it -- pruning any earlier (e.g.
        # right after ``_record_attempt`` above) would size the keep
        # window against a generation the pointer-publish failure branch
        # just above can still revert, which could remove a directory
        # the reverted prior generation's own keep window needs. Only
        # an artifact activation (the checkout root IS a
        # ``runtimes/<sha>`` directory) has anything to prune; a plain
        # ``activate()`` checkout never reaches this method.
        # The generation is already committed and published here, so a
        # prune failure must never escape: ``ActivationApplier.apply``
        # journals ``activated`` only after this returns. It is reported
        # on ``last_runtime_prune.error`` instead.
        if checkout_root.parent.name == "runtimes":
            try:
                self.last_runtime_prune = prune_runtimes(
                    self._database,
                    runtimes_dir=checkout_root.parent,
                    keep_generations=self._keep_generations,
                )
            except Exception as error:
                self.last_runtime_prune = RuntimePruneReport(
                    kept=(),
                    removed=(),
                    finished=(),
                    error=f"{type(error).__name__}: {error}",
                )
            # Correction 9c01fce3 packet 6(c): the outcome is durable, not
            # only printed. Best effort for the same reason as above.
            with suppress(Exception), self._database.transaction() as connection:
                self._events.append(
                    connection,
                    EventInput(
                        event_type="runtime_activation.runtimes_pruned",
                        aggregate_type="runtime_activation",
                        aggregate_id=record.activation_id,
                        payload={
                            "generation": record.generation,
                            "keep_generations": self._keep_generations,
                            **runtime_prune_summary(self.last_runtime_prune),
                        },
                    ),
                )
        return record

    @staticmethod
    def _write_active_pointer(artifact: Path) -> None:
        """Refresh the derived ACTIVE pointer beside the artifacts.

        The database stays the authority (runtime-exec re-resolves it
        read-only); the pointer is what the rendered shell bootstrap
        reads, atomically replaced so a crash can never leave it
        half-written. A WAL database cannot be opened by a read-only
        shell client, which is why the shell never touches SQL.
        """

        pointer = artifact.parent / "ACTIVE"
        staging = artifact.parent / f".ACTIVE.tmp-{os.getpid()}"
        staging.write_text(str(artifact) + "\n", encoding="utf-8")
        staging.rename(pointer)

    def observed_sha(self, checkout_root: Path) -> str | None:
        """The running code's commit identity: an immutable artifact's
        RUNTIME_SHA marker, or the checkout's git HEAD."""

        marker = checkout_root / "RUNTIME_SHA"
        if marker.is_file():
            value = marker.read_text(encoding="ascii").strip()
            return value if _SHA_PATTERN.match(value) else None
        head = self._git(checkout_root, "rev-parse", "HEAD")
        if head is None:
            return None
        value = head.strip()
        return value if _SHA_PATTERN.match(value) else None

    def confirm_startup(
        self,
        *,
        checkout_root: Path,
        binary_path: Path,
        pid: int,
        service: str = "daemon",
        bootstrap: bool = True,
        effective_config: Mapping[str, object] | None = None,
    ) -> RuntimeActivation | None:
        """Journal the daemon's observed identity against the ledger.

        The started daemon never self-activates over an existing
        activation (that would silently undo a rollback): with no
        activation at all it bootstraps one; otherwise it confirms only
        when the COMPLETE immutable identity matches the active row —
        checkout root, exact commit SHA (a mutable checkout that
        advanced past the activated commit fails), resolved binary
        path, and the live database schema. A mismatch journals the
        observation and returns None so the caller fails closed. Every
        outcome appends a durable ``daemon.started`` event carrying the
        pid and generation — the health signal the apply protocol
        verifies.

        INFRA-276: ``effective_config`` is the freshly started process's
        own read-back of the configuration it actually loaded (see
        ``config.effective_config_snapshot``: content hashes of every
        file under ``config/`` plus the effective policy and topology
        summary). It rides the same durable startup event, so a
        configuration adoption can prove what the supervised generation
        is REALLY running from the process itself rather than from the
        adopter's view of the files. ``None`` (every pre-existing caller)
        records no read-back.
        """

        current = self.current()
        if current is None and bootstrap:
            try:
                current = self.activate(
                    checkout_root=checkout_root, binary_path=binary_path
                )
            except ActivationRefused:
                current = None
        # Self-heal the derived pointer: a crash between the ledger
        # commit and the pointer publish leaves the pointer stale; the
        # next confirmed startup rewrites it from the ledger truth.
        if current is not None:
            active_root = Path(current.checkout_root)
            if (active_root / "RUNTIME_SHA").is_file():
                with suppress(Exception):
                    pointer = active_root.parent / "ACTIVE"
                    if (
                        not pointer.is_file()
                        or pointer.read_text(encoding="utf-8").strip()
                        != str(active_root)
                    ):
                        self._write_active_pointer(active_root)
        observed = self.observed_sha(checkout_root)
        mismatches: list[str] = []
        if current is None:
            mismatches.append("no active activation")
        else:
            if current.checkout_root != str(checkout_root):
                mismatches.append("checkout_root")
            if observed is None or observed != current.git_sha:
                mismatches.append("git_sha")
            if current.binary_path != str(binary_path):
                mismatches.append("binary_path")
            if current.database_schema != self._database.schema_version():
                mismatches.append("database_schema")
        matches = current is not None and not mismatches
        with self._database.transaction() as connection:
            self._events.append(
                connection,
                EventInput(
                    event_type=f"{service}.started",
                    aggregate_type="runtime_activation",
                    aggregate_id=(
                        current.activation_id if current else "unactivated"
                    ),
                    payload={
                        "pid": pid,
                        "checkout_root": str(checkout_root),
                        "binary_path": str(binary_path),
                        "observed_sha": observed,
                        "activation_generation": (
                            current.generation if matches and current else None
                        ),
                        "matches_active": matches,
                        "mismatches": mismatches,
                        "effective_config": (
                            None
                            if effective_config is None
                            else dict(effective_config)
                        ),
                    },
                ),
            )
        return current if matches else None

    def activate_artifact(
        self,
        *,
        source_checkout: Path,
        state_dir: Path,
        prepare: Callable[[Path], None] | None = None,
        expected_active_id: str | None = None,
    ) -> RuntimeActivation:
        """Prove the source checkout, then activate its immutable artifact.

        The runtime identity that becomes active is the exported
        artifact under the state directory — independent of the
        disposable checkout it came from — with the artifact's own
        interpreter entry point as the recorded binary. ``prepare``
        runs between materialization and the ledger write, so an
        artifact that cannot be built or proven runnable never becomes
        active (the failure is a durable ``failed`` attempt).
        """

        git_sha = self._validate(source_checkout)
        try:
            artifact = materialize_artifact(
                state_dir=state_dir,
                checkout_root=source_checkout,
                git_sha=git_sha,
                run=self._run,
                build_sidecar=self._sidecar_build,
            )
        except ActivationRefused as refusal:
            # A candidate that cannot materialize (its sidecar build
            # failed, say) aborts BEFORE the active runtime changes:
            # the refusal is a durable failed attempt and the prior
            # activation stays active — the safe rollback.
            target = state_dir / "runtimes" / git_sha
            self._record_attempt(
                state="failed",
                binary_path=target / ".venv" / "bin" / "hermes-orchestrator",
                checkout_root=target,
                git_sha=git_sha,
                reason=str(refusal),
            )
            raise
        if prepare is not None:
            try:
                prepare(artifact)
            except Exception as error:
                refusal = ActivationRefused(
                    f"artifact preparation failed: {error}"
                )
                self._record_attempt(
                    state="failed",
                    binary_path=artifact
                    / ".venv"
                    / "bin"
                    / "hermes-orchestrator",
                    checkout_root=artifact,
                    git_sha=git_sha,
                    reason=str(refusal),
                )
                raise refusal from error
        return self._commit_active_artifact(
            binary_path=artifact / ".venv" / "bin" / "hermes-orchestrator",
            checkout_root=artifact,
            git_sha=git_sha,
            reason=f"artifact of {source_checkout}",
            expected_active_id=expected_active_id,
        )

    def reactivate(self, prior: RuntimeActivation) -> RuntimeActivation:
        """Reinstate a prior activation's identity as a new generation.

        An immutable artifact revalidates by its marker; a plain
        checkout revalidates fully. Either way the exact commit must
        still be observable and the live database schema must still be
        the one the prior runtime proved against — a rollback across a
        schema advance needs the matching database snapshot restored
        first, and fails closed here.
        """

        prior_root = Path(prior.checkout_root)
        observed = self.observed_sha(prior_root)
        if observed != prior.git_sha:
            raise ActivationRefused(
                f"{prior.checkout_root} no longer carries the prior "
                f"activation's commit {prior.git_sha[:12]}"
            )
        if prior.database_schema != self._database.schema_version():
            raise ActivationRefused(
                f"the prior runtime proved against schema "
                f"{prior.database_schema} but the live database is at "
                f"{self._database.schema_version()}; restore the matching "
                "database snapshot before rolling back"
            )
        if not (prior_root / "RUNTIME_SHA").is_file():
            self._validate(prior_root)
            return self._record_attempt(
                state="active",
                binary_path=Path(prior.binary_path),
                checkout_root=prior_root,
                git_sha=prior.git_sha,
                reason=f"rollback to generation {prior.generation}",
            )
        return self._commit_active_artifact(
            binary_path=Path(prior.binary_path),
            checkout_root=prior_root,
            git_sha=prior.git_sha,
            reason=f"rollback to generation {prior.generation}",
            rollback=True,
        )

    def activate(
        self, *, checkout_root: Path, binary_path: Path
    ) -> RuntimeActivation:
        """Prove the checkout, then make it the active runtime identity.

        Any validation failure records a durable ``failed`` attempt and
        raises :class:`ActivationRefused`; the prior active row is
        untouched — the safe rollback.
        """

        try:
            git_sha = self._validate(checkout_root)
        except ActivationRefused as refusal:
            self._record_attempt(
                state="failed",
                binary_path=binary_path,
                checkout_root=checkout_root,
                git_sha="0" * 40,
                reason=str(refusal),
            )
            raise
        return self._record_attempt(
            state="active",
            binary_path=binary_path,
            checkout_root=checkout_root,
            git_sha=git_sha,
            reason=None,
        )

    # -- internals ---------------------------------------------------------

    def _validate(self, checkout_root: Path) -> str:
        head = self._git(checkout_root, "rev-parse", "HEAD")
        if head is None or _SHA_PATTERN.match(head.strip()) is None:
            hint = ""
            if (checkout_root / "RUNTIME_SHA").is_file():
                # INFRA-506: the ACTIVE runtime is an exported artifact
                # with no git metadata; an activation must run from the
                # source checkout it was exported from.
                hint = (
                    " (it is an exported runtime artifact; run "
                    "runtime-activate from the source checkout "
                    "<state-dir>/checkouts/<sha> with --repo-root set to "
                    "the stable primary checkout -- see "
                    "docs/operations/runtime-reattempt.md)"
                )
            raise ActivationRefused(
                f"{checkout_root} has no readable git HEAD{hint}"
            )
        clean = self._git(
            checkout_root,
            "diff",
            "--quiet",
            "--",
            "src",
            "pyproject.toml",
            "uv.lock",
        )
        if clean is None:
            raise ActivationRefused(
                f"{checkout_root} carries uncommitted implementation "
                "changes; refusing to activate a mutable runtime"
            )
        untracked = self._git(
            checkout_root,
            "ls-files",
            "--others",
            "--exclude-standard",
            "--",
            "src",
        )
        if untracked is None or untracked.strip():
            raise ActivationRefused(
                f"{checkout_root} carries untracked implementation "
                "files; refusing to activate a mutable runtime"
            )
        highest = checkout_migration_max(checkout_root)
        live_schema = self._database.schema_version()
        if highest != live_schema:
            raise ActivationRefused(
                f"{checkout_root} carries migrations through {highest} "
                f"but the live database is at schema {live_schema}; "
                "refusing the mismatched runtime"
            )
        return head.strip()

    def _git(self, checkout_root: Path, *args: str) -> str | None:
        try:
            completed = self._run(
                ("git", "-C", str(checkout_root), *args),
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
        except Exception:
            return None
        if completed.returncode != 0:
            return None
        return completed.stdout

    def _record_attempt(
        self,
        *,
        state: str,
        binary_path: Path,
        checkout_root: Path,
        git_sha: str,
        reason: str | None,
        expected_active_id: str | None = None,
        sidecar_seal: Mapping[str, str] | None = None,
    ) -> RuntimeActivation:
        stamp = self._now().isoformat()
        activation_id = self._ids()
        with self._database.transaction() as connection:
            if expected_active_id is not None:
                # INFRA-506: the caller proved this target against one
                # exact active identity; if another activation landed
                # meanwhile, the swap would move ACTIVE sideways or
                # backwards, so it refuses inside the swap transaction.
                active = connection.execute(
                    "SELECT activation_id, git_sha FROM runtime_activations "
                    "WHERE state = 'active'"
                ).fetchone()
                if active is None or str(active["activation_id"]) != (
                    expected_active_id
                ):
                    raise ActivationRefused(
                        "the active runtime changed during the activation "
                        f"(now {'none' if active is None else active['git_sha']})"
                        "; it was not replaced"
                    )
            row = connection.execute(
                "SELECT coalesce(max(generation), 0) AS generation "
                "FROM runtime_activations"
            ).fetchone()
            generation = int(row["generation"]) + 1
            if state == "active":
                connection.execute(
                    "UPDATE runtime_activations SET state = 'superseded', "
                    "updated_at = ? WHERE state = 'active'",
                    (stamp,),
                )
            connection.execute(
                "INSERT INTO runtime_activations("
                "activation_id, schema_version, generation, binary_path, "
                "checkout_root, git_sha, database_schema, state, reason, "
                "activated_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    activation_id,
                    ACTIVATION_SCHEMA_VERSION,
                    generation,
                    str(binary_path),
                    str(checkout_root),
                    git_sha,
                    self._database.schema_version(),
                    state,
                    reason,
                    stamp,
                    stamp,
                ),
            )
            self._events.append(
                connection,
                EventInput(
                    event_type=f"runtime_activation.{state}",
                    aggregate_type="runtime_activation",
                    aggregate_id=activation_id,
                    payload={
                        "generation": generation,
                        "binary_path": str(binary_path),
                        "checkout_root": str(checkout_root),
                        "git_sha": git_sha,
                        "reason": reason,
                        # INFRA-496: the per-generation sidecar seal that
                        # restore-channel's anchor re-capture checks
                        # (``None`` for a plain-checkout activation).
                        "sidecar_seal": (
                            None if sidecar_seal is None else dict(sidecar_seal)
                        ),
                    },
                ),
            )
        return RuntimeActivation(
            activation_id=activation_id,
            schema_version=ACTIVATION_SCHEMA_VERSION,
            generation=generation,
            binary_path=str(binary_path),
            checkout_root=str(checkout_root),
            git_sha=git_sha,
            database_schema=self._database.schema_version(),
            state=state,
            reason=reason,
            activated_at=stamp,
        )

    def find_service_start(
        self, service: str, *, generation: int, since: str
    ) -> dict[str, object] | None:
        """The durable proof one supervised service started on a generation."""

        rows = self._database.execute(
            "SELECT payload_json FROM events "
            "WHERE event_type = ? AND occurred_at >= ? "
            "ORDER BY sequence DESC LIMIT 20",
            (f"{service}.started", since),
        ).fetchall()
        import json as _json

        for row in rows:
            payload = _json.loads(str(row["payload_json"]))
            if payload.get("activation_generation") == generation:
                return payload
        return None

    def find_daemon_start(
        self, *, generation: int, since: str
    ) -> dict[str, object] | None:
        return self.find_service_start(
            "daemon", generation=generation, since=since
        )

    def describe_service_probe(
        self, service: str, *, generation: int, since: str
    ) -> str:
        """What one service's health probe actually found (INFRA-506).

        Names the newest ``<service>.started`` event in the probe window
        -- its generation, pid and time -- or that none arrived, so a
        rollback reason says what came back rather than only that the
        exact generation never did.
        """

        import json as _json

        row = self._database.execute(
            "SELECT occurred_at, payload_json FROM events "
            "WHERE event_type = ? AND occurred_at >= ? "
            "ORDER BY sequence DESC LIMIT 1",
            (f"{service}.started", since),
        ).fetchone()
        if row is None:
            return f"{service}.started: none since {since}"
        payload = _json.loads(str(row["payload_json"]))
        seen = payload.get("activation_generation")
        observed = (
            f"generation {seen} pid {payload.get('pid')} at "
            f"{row['occurred_at']}"
        )
        if seen == generation:
            return f"{service}.started: {observed} (proved)"
        return f"{service}.started: newest is {observed}, not {generation}"

    def startup_milestone(self, *, since: str) -> str | None:
        """The newest daemon startup milestone since ``since`` (INFRA-506).

        The daemon journals ``daemon.started`` only after its startup
        reconciliation pass; naming the newest reconciliation event says
        whether a missing start was still reconciling or never got there.
        """

        row = self._database.execute(
            "SELECT event_type, occurred_at FROM events "
            "WHERE event_type IN ("
            "'reconciliation.started', 'reconciliation.completed') "
            "AND occurred_at >= ? ORDER BY sequence DESC LIMIT 1",
            (since,),
        ).fetchone()
        if row is None:
            return None
        return f"{row['event_type']} at {row['occurred_at']}"

    def startup_durations(
        self,
        *,
        samples: int = APPLY_STARTUP_SAMPLES,
        max_seconds: float = APPLY_VERIFY_CAP_SECONDS,
    ) -> tuple[float, ...]:
        """Recent measured startups, each ending at ``daemon.started``.

        INFRA-613: a start is measured from the applier's journaled
        ``activation.kickstarted`` (written just before it restarts the
        fleet) when one precedes it, else from ``reconciliation.started``
        (the daemon journals it when its startup reconciliation begins;
        ``daemon.started`` only after that pass and the rest of startup
        finish). The kickstart start covers the window the
        reconciliation start cannot see: the old daemon releasing
        ``daemon.lock`` and any ``DaemonAlreadyRunning`` crash loop
        before the new one reconciles.

        Events are paired in journal order: each ``daemon.started`` takes
        the newest kickstart and reconciliation start before it that no
        earlier start already used. A kickstart discards an older unpaired
        reconciliation start (a pass that never finished). A start with
        neither before it (a bootstrap, or history pruned) is skipped, and
        so is a pair longer than ``max_seconds`` (the timeout cap): a
        kickstart that failed, or a sleep between kickstart and start, is
        not a startup and must not stretch the p95. Newest ``samples``
        pairs, oldest first; empty with no history.

        Remaining limit: a start no activation kickstarted (a launchd
        crash restart, a manual ``kickstart -k``) is still measured from
        ``reconciliation.started``, so its pre-reconciliation wait is not
        in the sample. The margin covers it until the daemon journals its
        own process start (INFRA-616 proposal 1).
        """

        rows = self._database.execute(
            "SELECT event_type, occurred_at FROM events "
            "WHERE event_type IN ('activation.kickstarted', "
            "'reconciliation.started', 'daemon.started') "
            "ORDER BY sequence DESC LIMIT ?",
            (max(1, samples) * 6,),
        ).fetchall()
        durations: list[float] = []
        kicked: datetime | None = None
        reconciling: datetime | None = None
        for row in reversed(rows):
            stamp = _parse_stamp(str(row["occurred_at"]))
            if stamp is None:
                continue
            event_type = row["event_type"]
            if event_type == "activation.kickstarted":
                kicked, reconciling = stamp, None
                continue
            if event_type == "reconciliation.started":
                reconciling = stamp
                continue
            began = kicked if kicked is not None else reconciling
            if began is not None:
                seconds = max(0.0, (stamp - began).total_seconds())
                if seconds <= max_seconds:
                    durations.append(seconds)
            kicked = reconciling = None
        return tuple(durations[-samples:])

    @staticmethod
    def _record(row: object) -> RuntimeActivation:
        return RuntimeActivation(
            activation_id=str(row["activation_id"]),  # type: ignore[index]
            schema_version=int(row["schema_version"]),  # type: ignore[index]
            generation=int(row["generation"]),  # type: ignore[index]
            binary_path=str(row["binary_path"]),  # type: ignore[index]
            checkout_root=str(row["checkout_root"]),  # type: ignore[index]
            git_sha=str(row["git_sha"]),  # type: ignore[index]
            database_schema=int(row["database_schema"]),  # type: ignore[index]
            state=str(row["state"]),  # type: ignore[index]
            reason=(
                None
                if row["reason"] is None  # type: ignore[index]
                else str(row["reason"])  # type: ignore[index]
            ),
            activated_at=str(row["activated_at"]),  # type: ignore[index]
        )


class ApplyFailed(RuntimeError):
    """The apply protocol could not prove a healthy outcome.

    ``apply_id`` names the journaled applier row the failure left
    terminal (INFRA-613); :meth:`ActivationApplier.apply` sets it, so a
    caller can read that row's state instead of guessing from the text.
    """

    apply_id: str | None = None


class PhotonInspectionAmbiguous(ApplyFailed):
    """A kickstart could not prove the Photon gateway loaded or not.

    ``launchctl print`` distinguishes "proven not loaded" (its
    documented rc 113 -- see ``deploy/lifecycle.py``) from every other
    outcome: a different nonzero code, a timeout, or an ``OSError``,
    none of which prove Photon is absent. Treating any of those the
    same as "not installed" could leave a loaded Photon gateway
    holding Photon credentials and command authority on stale code
    after an apply reports success (INFRA-179 packet 3), so an
    ambiguous inspection is raised here instead and rides the
    applier's existing failure/rollback path -- the apply is never
    reported successful on an unproven Photon state.
    """


@dataclass(frozen=True, slots=True)
class ApplyReport:
    """The proven outcome of one activation apply."""

    apply_id: str
    state: str
    target_generation: int | None
    verified_pid: int | None
    reason: str | None
    #: INFRA-585 S4: the ``runtimes/<sha>`` prune this apply's own
    #: activation triggered, so a caller (``runtime-activate``,
    #: post-merge) can include the plan in the same output as the apply
    #: outcome. ``None`` when the apply never reached a durable
    #: activation (e.g. it was refused before that point).
    runtime_prune: RuntimePruneReport | None = None


class LaunchdJobView(Protocol):
    """What the exit probe reads of launchd's daemon job (``explain.LaunchdStatus``)."""

    @property
    def running(self) -> bool: ...

    @property
    def last_exit_code(self) -> int | None: ...

    @property
    def runs(self) -> int | None: ...


#: macOS ``struct flock``: ``l_start``, ``l_len`` (off_t), ``l_pid``
#: (pid_t), ``l_type``, ``l_whence`` (short). Zero start and length span
#: the whole file.
_DARWIN_FLOCK = "qqihh"


def daemon_lock_held(lock_path: Path) -> bool:
    """Whether any process holds ``daemon.lock`` right now (INFRA-613).

    Observes without acquiring: an ``F_GETLK`` query on a read-only
    descriptor, which never takes, holds or releases a lock, so a daemon
    launching at the same instant can never lose ``daemon.lock`` to this
    check and exit ``DaemonAlreadyRunning``. The daemon takes the lock
    with ``flock`` (``runtime._DaemonLock``); on macOS flock and fcntl
    locks share one lock list, so ``F_GETLK`` reports a flock holder (any
    process, this one included, ``l_pid == -1``). Elsewhere ``F_GETLK``
    cannot see a flock, so the lock counts as "held": the probe then only
    ever waits for its timeout. A missing file is "not held"; any other
    error is "held", so an unreadable lock only ever keeps the probe
    waiting.
    """

    if sys.platform != "darwin":
        return True
    try:
        fd = os.open(lock_path, os.O_RDONLY)
    except FileNotFoundError:
        return False
    except OSError:
        return True
    try:
        query = struct.pack(_DARWIN_FLOCK, 0, 0, 0, fcntl.F_WRLCK, os.SEEK_SET)
        reply = fcntl.fcntl(fd, fcntl.F_GETLK, query)
        return struct.unpack(_DARWIN_FLOCK, reply)[3] != fcntl.F_UNLCK
    except OSError:
        return True
    finally:
        os.close(fd)


def launchd_exit_probe(
    *,
    launchd_status: Callable[[], LaunchdJobView | None],
    lock_held: Callable[[], bool],
) -> Callable[[str], str | None]:
    """INFRA-613: prove a restarted daemon exited, or say nothing.

    Returns ``probe(since)``: a reason once launchd shows the daemon job
    launched again after this probe's baseline and that launch is no
    longer running, else ``None``. Anything unprovable -- launchd
    unreadable, no ``runs`` counter, the job running -- is ``None``: the
    apply keeps waiting for its timeout, so slowness never fails it.

    Until this ``since`` has a baseline, while ANY process holds
    ``daemon.lock`` (``lock_held``) there is no early exit and no
    baseline. The holder may be the old daemon still stopping after its
    kickstart, a ``kickstart -k`` orphan, or the new daemon still
    starting before it writes ``daemon.started``; none of them wrote
    ``daemon.started`` for the target, and every launch that exits
    ``DaemonAlreadyRunning`` meanwhile is that holder's doing, not the
    new runtime failing (INFRA-616).

    Once the lock is seen free, the probe waits one more poll (the lock
    still free) before it records launchd's ``runs`` counter as the
    baseline, so a launch that was taking the lock at that very moment
    is counted before the baseline. The lock only defers taking the
    baseline; it never discards one. A later lock holder is the new
    runtime's own relaunch, so a launch counted after the baseline that
    is no longer running ends the probe even if it held the lock before
    it died -- a daemon that crashes in migrations or startup
    reconciliation is reported one ThrottleInterval after its second
    crash, not at the timeout.

    Limits, by design:

    * It tolerates the first crash. The launch that crashed before (or
      as) the baseline was taken is inside it; only a later launchd
      relaunch that also ends is reported, one ThrottleInterval later.
    * A clean exit 0 is not detected. launchd does not relaunch a job
      that exited successfully, so ``runs`` never grows past the
      baseline and the probe waits for its full timeout.
    * Accepted trade: after the baseline, a relaunch that exits
      ``DaemonAlreadyRunning`` because some other process (an
      orchestrator-workspace fence holder) took ``daemon.lock`` counts
      as a launch that ended, and may end the probe early.
    """

    # since -> None while waiting the one extra poll, then the baseline.
    baselines: dict[str, int | None] = {}

    def probe(since: str) -> str | None:
        if baselines.get(since) is None and lock_held():
            # No baseline yet: the lock only defers taking one.
            baselines.pop(since, None)
            return None
        status = launchd_status()
        if status is None or status.runs is None:
            return None
        if since not in baselines:
            baselines[since] = None
            return None
        baseline = baselines[since]
        if baseline is None:
            baselines[since] = status.runs
            return None
        if status.running or status.runs <= baseline:
            return None
        code = (
            "unknown"
            if status.last_exit_code is None
            else str(status.last_exit_code)
        )
        return (
            f"launchd daemon job not running after run {status.runs} "
            f"(watching from run {baseline}), last exit code {code}; "
            "daemon.lock was free when the baseline was taken"
        )

    return probe


class ActivationApplier:
    """Journaled activation apply with proven process rollback.

    Intent is durable before any process changes; the supervised job is
    restarted only after the ledger holds the new activation; success
    is proven exclusively by the freshly started daemon's own durable
    ``daemon.started`` event carrying the exact target generation. A
    startup that never proves out triggers a rollback that reinstates
    the prior activation, restarts the job again, and health-verifies
    the prior identity the same way before the rollback is recorded
    successful — anything unprovable is journaled ``ambiguous`` and
    fails closed.
    """

    def __init__(
        self,
        activator: RuntimeActivator,
        database: Database,
        *,
        kickstart: Callable[[], Sequence[str] | None],
        ids: Callable[[], str] | None = None,
        now: Callable[[], datetime] | None = None,
        sleep: Callable[[float], None] | None = None,
        verify_timeout_seconds: float | None = None,
        verify_floor_seconds: float = APPLY_VERIFY_FLOOR_SECONDS,
        poll_seconds: float = APPLY_POLL_SECONDS,
        verify_services: tuple[str, ...] = ("daemon",),
        exit_probe: Callable[[str], str | None] | None = None,
    ) -> None:
        self._activator = activator
        self._database = database
        # ``kickstart`` may return the extra service names it restarted
        # (e.g. ``("photon-gateway",)`` when it proved Photon loaded and
        # kickstarted it) so those get verified too; a kickstart
        # returning ``None`` -- every existing caller -- restarts only
        # the base ``verify_services`` set.
        self._kickstart = kickstart
        self._ids = ids or (lambda: uuid.uuid4().hex)
        self._now = now or (lambda: datetime.now(UTC))
        self._sleep = sleep or (lambda seconds: __import__("time").sleep(seconds))
        # INFRA-613: an explicit timeout pins the probe (tests); ``None``
        # derives it per restart from measured startups and the floor.
        self._fixed_verify_timeout = verify_timeout_seconds
        self._verify_floor = verify_floor_seconds
        self._poll = poll_seconds
        self._base_verify_services = verify_services
        # INFRA-613: ``exit_probe(since)`` names why the restarted daemon
        # is PROVEN gone (crashed or exited) or returns ``None``; only
        # that ends a probe early -- slowness never does.
        self._exit_probe = exit_probe

    def verify_timeout(self) -> VerifyTimeout:
        """How long this apply's health probe waits, and why (INFRA-613)."""

        if self._fixed_verify_timeout is not None:
            return VerifyTimeout(
                seconds=self._fixed_verify_timeout, basis="fixed by caller"
            )
        # A history read that fails (a busy daemon's "database is locked")
        # must never fail the apply: the probe then waits the floor.
        durations: tuple[float, ...] = ()
        with suppress(Exception):
            durations = self._activator.startup_durations()
        return verify_timeout_for(durations, floor_seconds=self._verify_floor)

    def apply(
        self,
        *,
        checkout_root: Path,
        binary_path: Path | None = None,
        artifact_state_dir: Path | None = None,
        prepare: Callable[[Path], None] | None = None,
        expected_active_id: str | None = None,
    ) -> ApplyReport:
        apply_id = self._ids()
        prior = self._activator.current()
        self._journal(
            apply_id,
            state="intended",
            target_checkout=str(checkout_root),
            prior_generation=None if prior is None else prior.generation,
            target_generation=None,
            reason=None,
            insert=True,
        )
        try:
            if artifact_state_dir is not None:
                # The activated identity is the immutable exported
                # artifact, never the disposable source checkout; it
                # must build and prove runnable BEFORE it becomes
                # active.
                activation = self._activator.activate_artifact(
                    source_checkout=checkout_root,
                    state_dir=artifact_state_dir,
                    prepare=prepare,
                    expected_active_id=expected_active_id,
                )
            else:
                if binary_path is None:
                    raise ActivationRefused(
                        "a direct activation requires the binary path"
                    )
                activation = self._activator.activate(
                    checkout_root=checkout_root, binary_path=binary_path
                )
                if prepare is not None:
                    prepare(Path(activation.checkout_root))
        except ActivationRefused as refusal:
            self._journal(
                apply_id, state="refused", reason=str(refusal)
            )
            raise
        self._journal(
            apply_id,
            state="activated",
            target_generation=activation.generation,
        )
        # From here on, every exception path must end in a terminal
        # apply state (verified, rolled_back, or ambiguous): after the
        # target activation is committed, nothing may escape with the
        # fleet split or an unverified generation active.
        try:
            return self._restart_and_verify(
                apply_id, prior=prior, activation=activation
            )
        except ApplyFailed as failed:
            failed.apply_id = apply_id
            raise
        except BaseException as error:
            self._journal(
                apply_id,
                state="ambiguous",
                reason=f"unexpected failure after activation: {error}",
            )
            unexpected = ApplyFailed(
                "an unexpected failure interrupted the apply after "
                "activation; the apply is ambiguous"
            )
            unexpected.apply_id = apply_id
            raise unexpected from error

    def _restart_and_verify(
        self,
        apply_id: str,
        *,
        prior: RuntimeActivation | None,
        activation: RuntimeActivation,
    ) -> ApplyReport:
        started_at = self._now().isoformat()
        # A kickstart is a structured fleet operation: a per-service
        # exception (e.g. the daemon restarted but the operations job
        # refused) is captured and enters the SAME journaled rollback
        # protocol as a missing health proof — never a raw escape.
        target_failure: str | None = None
        target_extra_services: tuple[str, ...] = ()
        self._journal_kickstart(
            apply_id, generation=activation.generation, rollback=False
        )
        try:
            target_extra_services = self._kickstart_extras()
        except Exception as error:
            target_failure = f"target fleet restart failed: {error}"
        self._journal(apply_id, state="restarted", reason=target_failure)
        proof = None
        # INFRA-506: why the target failed -- the restart error, or what
        # the health probe asked for, what came back, and the timeout.
        failure = target_failure or ""
        if target_failure is None:
            # Every activation-bound service must prove the exact
            # target generation, or the whole fleet rolls back. A
            # kickstart that proved Photon loaded (or any other extra
            # service) adds it to the set that must prove out here.
            proof, failure = self._await_services(
                activation.generation,
                since=started_at,
                extra_services=target_extra_services,
            )
        if proof is not None:
            self._journal(apply_id, state="verified")
            return ApplyReport(
                apply_id=apply_id,
                state="verified",
                target_generation=activation.generation,
                verified_pid=int(proof.get("pid", 0)) or None,
                reason=None,
                runtime_prune=self._activator.last_runtime_prune,
            )
        # The new runtime never proved out (or its restart failed
        # partway): reinstate the prior activation and prove the prior
        # fleet is actually running again before calling the rollback
        # successful.
        if prior is None:
            self._journal(
                apply_id,
                state="ambiguous",
                reason="no prior activation exists to roll back to",
            )
            raise ApplyFailed(
                "the new runtime never reported healthy and no prior "
                f"activation exists; the apply is ambiguous ({failure})"
            )
        try:
            restored = self._activator.reactivate(prior)
        except ActivationRefused as refusal:
            self._journal(
                apply_id,
                state="ambiguous",
                reason=f"rollback target refused revalidation: {refusal}",
            )
            raise ApplyFailed(
                "the new runtime never reported healthy and the prior "
                "activation no longer validates; the apply is ambiguous "
                f"({failure})"
            ) from refusal
        rollback_started = self._now().isoformat()
        self._journal_kickstart(
            apply_id, generation=restored.generation, rollback=True
        )
        try:
            rollback_extra_services = self._kickstart_extras()
        except Exception as error:
            self._journal(
                apply_id,
                state="ambiguous",
                reason=f"rollback fleet restart failed: {error}",
            )
            raise ApplyFailed(
                "the rollback fleet restart failed; the apply is "
                "ambiguous"
            ) from error
        proof, rollback_failure = self._await_services(
            restored.generation,
            since=rollback_started,
            extra_services=rollback_extra_services,
        )
        target = (
            f"target generation {activation.generation} "
            f"({activation.git_sha[:12]}) failed: {failure}"
        )
        if proof is None:
            self._journal(
                apply_id,
                state="ambiguous",
                reason=(
                    "the rolled-back runtime never reported healthy: "
                    f"{rollback_failure}; {target}"
                ),
            )
            raise ApplyFailed(
                "neither the new nor the restored runtime reported "
                f"healthy; the apply is ambiguous ({target}; rollback "
                f"failed: {rollback_failure})"
            )
        self._journal(
            apply_id,
            state="rolled_back",
            reason=(
                f"generation {restored.generation} restored prior "
                f"identity {prior.git_sha[:12]}; {target}"
            ),
        )
        return ApplyReport(
            apply_id=apply_id,
            state="rolled_back",
            target_generation=restored.generation,
            verified_pid=int(proof.get("pid", 0)) or None,
            reason=f"the new runtime never reported healthy: {failure}",
            runtime_prune=self._activator.last_runtime_prune,
        )

    def _journal_kickstart(
        self, apply_id: str, *, generation: int, rollback: bool
    ) -> None:
        """Journal the instant the fleet restart begins (INFRA-613).

        Written BEFORE the kickstart so it orders ahead of the new
        daemon's own ``reconciliation.started``/``daemon.started``;
        :meth:`RuntimeActivator.startup_durations` measures from it.
        Best effort: a failed write (a busy daemon's "database is
        locked") only loses one measurement, and must never block or
        skip the target or rollback kickstart that follows.
        """

        with suppress(Exception), self._database.transaction() as connection:
            EventStore(self._database).append(
                connection,
                EventInput(
                    event_type="activation.kickstarted",
                    aggregate_type="activation_apply",
                    aggregate_id=apply_id,
                    payload={"generation": generation, "rollback": rollback},
                    occurred_at=self._now().isoformat(),
                ),
            )

    def _kickstart_extras(self) -> tuple[str, ...]:
        """Run the kickstart, normalizing its return to extra service names."""

        result = self._kickstart()
        return tuple(result) if result else ()

    def _await_services(
        self,
        generation: int,
        *,
        since: str,
        extra_services: Sequence[str] = (),
    ) -> tuple[dict[str, object] | None, str]:
        """Every configured service must durably prove the generation.

        Returns the first (primary) service's proof once ALL proofs
        exist, with an empty detail; a partial fleet is a failure, never
        a success. On timeout the proof is ``None`` and the detail names
        the probe (INFRA-506): which ``<service>.started`` events for
        which generation, since when, what each service's newest start
        actually was, the newest startup milestone, and the timeout. The base
        ``verify_services`` set plus whatever this apply's kickstart
        proved it restarted (e.g. ``"photon-gateway"``) must ALL prove
        out -- an apply can add services to the fleet it verifies, but
        it never proves less than the caller configured.
        """

        services = (*self._base_verify_services, *extra_services)
        timeout = self.verify_timeout()
        waited = 0.0
        while True:
            proofs = [
                self._activator.find_service_start(
                    service, generation=generation, since=since
                )
                for service in services
            ]
            if all(proof is not None for proof in proofs):
                return proofs[0], ""
            exited = (
                None if self._exit_probe is None else self._exit_probe(since)
            )
            if exited is not None:
                return None, (
                    f"the restarted daemon exited after {waited:g}s, "
                    f"before the {timeout.seconds:g}s probe timeout: "
                    f"{exited}; "
                    + self._probe_failure(
                        services,
                        generation=generation,
                        since=since,
                        timeout=timeout,
                        waited=waited,
                    )
                )
            if waited >= timeout.seconds:
                return None, self._probe_failure(
                    services,
                    generation=generation,
                    since=since,
                    timeout=timeout,
                    waited=waited,
                )
            self._sleep(self._poll)
            waited += self._poll

    def _probe_failure(
        self,
        services: Sequence[str],
        *,
        generation: int,
        since: str,
        timeout: VerifyTimeout,
        waited: float,
    ) -> str:
        """Describe a timed-out health probe for a journaled reason."""

        seen = "; ".join(
            self._activator.describe_service_probe(
                service, generation=generation, since=since
            )
            for service in services
        )
        milestone = self._activator.startup_milestone(since=since)
        return (
            f"health probe waited {waited:g}s of {timeout.seconds:g}s "
            f"[{timeout.basis}] (poll "
            f"{self._poll:g}s) since {since} for "
            f"{', '.join(f'{s}.started' for s in services)} with "
            f"activation_generation={generation}; saw {seen}; newest "
            f"startup milestone: {milestone or 'none'}"
        )

    def _journal(
        self,
        apply_id: str,
        *,
        state: str,
        target_checkout: str | None = None,
        prior_generation: int | None = None,
        target_generation: int | None = None,
        reason: str | None = None,
        insert: bool = False,
    ) -> None:
        stamp = self._now().isoformat()
        with self._database.transaction() as connection:
            if insert:
                connection.execute(
                    "INSERT INTO activation_applies("
                    "apply_id, target_checkout, prior_generation, "
                    "target_generation, state, reason, created_at, "
                    "updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        apply_id,
                        target_checkout,
                        prior_generation,
                        target_generation,
                        state,
                        reason,
                        stamp,
                        stamp,
                    ),
                )
            else:
                connection.execute(
                    "UPDATE activation_applies SET state = ?, "
                    "target_generation = COALESCE(?, target_generation), "
                    "reason = COALESCE(?, reason), updated_at = ? "
                    "WHERE apply_id = ?",
                    (state, target_generation, reason, stamp, apply_id),
                )


# -- INFRA-506: operator re-attempt of a failed merge activation -----------

#: The terminal, non-verified states of a durable ``activate:<sha>``
#: post-merge intent that nothing re-attempts on its own. ``intended``
#: (and an applier's in-flight ``activated``/``restarted``) belong to the
#: daemon's post-merge advance; ``verified`` is done.
REATTEMPTABLE_INTENT_STATES = frozenset({"rolled_back", "ambiguous", "refused"})


def merge_intent_state(database: Database, merge_sha: str) -> str | None:
    """The state of the durable ``activate:<merge_sha>`` intent, or None."""

    row = database.execute(
        "SELECT state FROM activation_applies WHERE apply_id = ?",
        (f"activate:{merge_sha}",),
    ).fetchone()
    return None if row is None else str(row["state"])


def settle_merge_intent(
    database: Database,
    events: EventStore,
    merge_sha: str,
    *,
    expected_state: str,
    state: str,
    reason: str,
    verify_apply_id: str | None = None,
    now: Callable[[], datetime] | None = None,
    contained: Callable[[str], bool] | None = None,
) -> bool:
    """Compare-and-set the ``activate:<sha>`` intent from an observed state.

    The operator re-attempt settles the intent it re-attempted, exactly
    like the post-merge advance settles one it drove: the row and its
    ``activation.<state>`` event commit together, and only if the intent
    is still in the state the re-attempt observed before it started. A
    ``verified`` intent is what the daemon's post-merge tick already
    scans to release the merge's successor and record its
    ``merge.activated`` receipt, so nothing else is written here.
    ``verify_apply_id`` names an interrupted (non-terminal) applier row
    whose target generation the caller has proven healthy; it is
    journaled ``verified`` in the SAME transaction, so the intent and
    the applier row can never disagree. Returns whether this call moved
    the intent (and that row).

    INFRA-613: settling ``verified`` also settles, in the same
    transaction, every other ``ambiguous`` merge intent that
    ``contained(sha)`` proves this merge contains, withdrawing each
    one's pending notice (``activation_notice.
    settle_contained_ambiguous_in``) -- as the post-merge advance does.
    """

    from hermes_orchestrator.activation_notice import (
        contained_ambiguous_shas,
        settle_contained_ambiguous_in,
    )
    from hermes_orchestrator.operator_decisions import OperatorDecisions

    apply_id = f"activate:{merge_sha}"
    stamp = (now or (lambda: datetime.now(UTC)))().isoformat()
    covered = (
        contained_ambiguous_shas(
            database, verified_sha=merge_sha, contained=contained
        )
        if state == "verified" and contained is not None
        else ()
    )
    payload: dict[str, object] = {"reason": reason, "reattempt": True}
    if verify_apply_id is not None:
        payload["verified_apply_id"] = verify_apply_id
    try:
        with database.transaction() as connection:
            cursor = connection.execute(
                "UPDATE activation_applies SET state = ?, reason = ?, "
                "updated_at = ? WHERE apply_id = ? AND state = ?",
                (state, reason, stamp, apply_id, expected_state),
            )
            if cursor.rowcount == 0:
                return False
            if verify_apply_id is not None:
                applier = connection.execute(
                    "UPDATE activation_applies SET state = 'verified', "
                    "reason = ?, updated_at = ? WHERE apply_id = ? "
                    "AND state IN ('activated', 'restarted')",
                    (f"proven by re-attempt of {apply_id}", stamp, verify_apply_id),
                )
                if applier.rowcount == 0:
                    # Raising rolls the intent CAS back with it.
                    raise _LostSettle
            events.append(
                connection,
                EventInput(
                    event_type=f"activation.{state}",
                    aggregate_type="activation_apply",
                    aggregate_id=apply_id,
                    payload=payload,
                ),
            )
            _settle_ambiguous_notice(
                connection, database, events, merge_sha, state=state, reason=reason
            )
            settle_contained_ambiguous_in(
                connection,
                OperatorDecisions(database),
                events,
                merge_shas=covered,
                verified_sha=merge_sha,
                stamp=stamp,
            )
    except _LostSettle:
        return False
    return True


def _settle_ambiguous_notice(
    connection: Any,
    database: Database,
    events: EventStore,
    merge_sha: str,
    *,
    state: str,
    reason: str,
) -> None:
    """INFRA-613: a re-attempt's settle raises or withdraws the notice.

    Runs inside the settle's own compare-and-set transaction: settling
    ``ambiguous`` raises the Coordinator notice (at most once per merge
    sha); settling a proven state (``verified``, ``rolled_back``) withdraws
    a still-pending one.
    """

    from hermes_orchestrator.activation_notice import (
        notice_savepoint,
        raise_ambiguous_activation_in,
        withdraw_ambiguous_activation_in,
    )
    from hermes_orchestrator.operator_decisions import OperatorDecisions

    decisions = OperatorDecisions(database)
    # A refused or conflicting notice write rolls back to its savepoint
    # and never blocks the settle's own state change.
    with notice_savepoint(connection, merge_sha=merge_sha):
        if state == "ambiguous":
            raise_ambiguous_activation_in(
                connection, decisions, events, merge_sha=merge_sha, reason=reason
            )
        else:
            # A proven outcome (verified, or rolled back to a runtime that
            # proved healthy) ends the ambiguity the notice was about.
            withdraw_ambiguous_activation_in(
                connection,
                decisions,
                events,
                merge_sha=merge_sha,
                answer=(
                    f"re-attempt settled the activation of {merge_sha[:12]} "
                    f"{state}"
                ),
                reason=f"reattempt_settled_{state}",
            )


class _LostSettle(Exception):
    """An applier row moved under a settle; the whole settle rolls back."""
