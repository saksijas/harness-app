"""INFRA-605: the ``tools rehearse`` verbs.

Kept out of ``cli.py`` so the rehearsal verbs grow here.

``plan <issue>`` is read-only by construction: the manifest and the
checkout are read (files hashed, ``git rev-parse HEAD``, the envelope
tools' ``--version``); the state database is opened ``mode=ro`` and only
``rehearsal_milestones`` / ``rehearsal_runs`` are read; no phase command
runs and nothing is created, dropped or written.

``run <issue>`` executes the plan (the review contract, sections 1-2):

* **Entry point** ``tools rehearse run``. Under one per-(manifest,
  issue) ``flock`` (a second run of the same issue refuses
  ``rehearsal_run_in_progress`` and writes nothing), every tail and
  phase command runs through ``CommandPermits.run("heavy", ...)``, the
  seat-counted heavy class, so concurrent runs of different issues
  queue on the same cap as every other heavy command.
* **State** ``rehearsal_runs`` gets one row per run (``running`` ->
  ``succeeded`` / ``failed``); each successful milestone save is
  mirrored by :func:`milestone_store.record_milestone` in the same
  transaction as its ``rehearsal.milestone_saved`` event; a rejected or
  skipped save writes no ledger row. A lane run (the default) never
  writes the green: it finishes the run row and journals
  ``rehearsal.completed`` in one transaction. Only a ``--refresh`` run
  saves the green (the state after the last phase, ``kind='green'``),
  and its green row, the older greens going stale, the run's success
  and ``rehearsal.completed`` commit in ONE transaction; a green whose
  save retention skipped fails the run ``green_not_saved`` instead, so an
  older green never reads as current for this head. Either then
  writes an HMAC receipt (the verifier's signing key) to
  ``<state_dir>/rehearsals/<issue>/<run_id>.json``.
* **Retention** a lane run drops only rejects and over-budget
  milestones (another tree's milestones are not stale to it); only a
  refresh run or ``milestones prune`` judges staleness. Every save,
  drop and base capture holds the store's lock.
* **Base** a live-copy base is a capture of ``base.path`` keyed by its
  sha256, so the chain moves when the captured state does. Only a
  refresh run registers a capture: on ``--no-resume``, with none, or
  when the current one is older than ``base.max_age_days``; it drops
  captures no live milestone references. A lane run uses the current
  capture, or (``--no-resume``, none fresh) backs the live state up into
  its own lane, so a lane never moves every other run's base.
* **Identity** ``--refresh`` runs only where the checkout's HEAD equals
  ``origin/<integration_branch>`` (``main`` without a project) and
  ``git status --porcelain`` is empty (phase keys hash the files on
  disk, untracked ones included); anywhere else it refuses
  ``rehearsal_refresh_not_integration_head``, naming the dirty paths, and
  writes nothing. Every receipt carries ``dirty``: whether the run keyed
  a checkout with tracked or untracked changes.
* **Milestones** a milestone is its content identity (phase, chain key,
  applied prefix, base); a replayed save of the same identity is the
  stored milestone, and the ledger row is an upsert.
* **Recovery** every run first reconciles the ledger with the store
  under the store lock (the store is the truth): a milestone saved
  before a crash that never reached the ledger is recorded, a row whose
  milestone vanished is marked ``gone``, and a ``running`` row of this
  issue left by a dead process (its lock is free) becomes ``abandoned``
  (``milestones prune`` does the same for every issue). A saved green
  is recorded only by its own transaction, never by reconcile. A green
  that still matches is ``green_current``: nothing runs and nothing new
  is written (only a receipt lost to a crash is rewritten,
  byte-identical); a replan that finds one reports it too.
* **Refusal** the plan's refusals, ``rehearsal_run_in_progress`` and a
  store refusal write nothing; ``rehearsal_append_tail_failed`` fails
  the run row and keeps the milestone and the working copy; a milestone
  that vanishes between plan and restore is replanned once, and a
  second vanish refuses ``rehearsal_milestone_vanished`` with exit 65.
  A restore reads the store under its lock; a base that vanished is
  picked again before the replan.

``status <issue>`` is read-only. ``milestones list`` reconciles the
ledger with the store and never drops; ``milestones prune`` drops
rejects, stale and over-budget milestones (never the green, the base or
a milestone a running lane resumed from) and unreferenced base
captures, keyed against ``--checkout`` or a project's
``origin/<integration_branch>`` head (``--all`` with ``--checkout`` is a
usage error); it also marks ``running`` rows whose issue lock is free
``abandoned`` and drops the working copies failed or abandoned runs
kept. Each manifest (its loading included) refuses on its own and exits
1 after the rest are pruned. ``--dry-run`` drops and writes nothing.

A refusal prints its registered ``{code, meaning, clear}`` and exits 1
(65 for a twice-vanished milestone).
"""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import re
import secrets
import shutil
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from hermes_orchestrator import milestone_store, refusals
from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventInput, EventStore
from hermes_orchestrator.rehearsal import (
    Chain,
    MilestoneRow,
    RehearsalPlan,
    applied_through,
    compute_chain,
    ledger_present,
    plan_resume,
    read_active_runs,
    read_milestones,
)
from hermes_orchestrator.rehearsal_manifest import (
    LoadedManifest,
    RehearsalRefused,
    load_manifest,
)

Printer = Callable[..., None]


GIT_TIMEOUT_SECONDS = 15
#: How long ``git archive`` of an integration head may take (prune).
ARCHIVE_TIMEOUT_SECONDS = 600


def _rev_parse(checkout: Path, rev: str) -> str | None:
    """The commit ``rev`` names in ``checkout``; ``None`` when it does not
    resolve."""

    try:
        result = subprocess.run(
            ["git", "-C", str(checkout), "rev-parse", "--verify", "--quiet",
             f"{rev}^{{commit}}"],
            capture_output=True,
            text=True,
            timeout=GIT_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if result.returncode != 0:
        return None
    return result.stdout.strip() or None


def _head_sha(checkout: Path) -> str | None:
    return _rev_parse(checkout, "HEAD")


def _integration_ref(args: argparse.Namespace, settings: Any) -> str:
    """``origin/<integration_branch>`` of the issue's project (``main``
    when no project resolves), the head prune keys against."""

    project = (
        None
        if settings is None
        else _project_for(settings, args.issue_id, args.project)
    )
    return f"origin/{'main' if project is None else project.integration_branch}"


def _dirty_paths(checkout: Path) -> tuple[str, ...] | None:
    """The paths ``git status --porcelain`` reports in ``checkout``
    (tracked changes and untracked, not ignored, files); ``None`` when
    git cannot say. Phase keys hash the files on disk, untracked ones
    included, so any of these moves the tree away from HEAD."""

    try:
        result = subprocess.run(
            ["git", "-C", str(checkout), "status", "--porcelain=v1", "-z",
             "--untracked-files=all"],
            capture_output=True,
            timeout=GIT_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if result.returncode != 0:
        return None
    paths: list[str] = []
    records = iter(result.stdout.split(b"\0"))
    for record in records:
        if not record:
            continue
        status, path = record[:2], os.fsdecode(record[3:])
        paths.append(path)
        if b"R" in status or b"C" in status:
            next(records, None)  # a rename's source path follows it
    return tuple(paths)


def _is_dirty(checkout: Path) -> bool:
    """Whether the checkout differs from its HEAD; a tree git cannot read
    is never vouched for as clean."""

    paths = _dirty_paths(checkout)
    return paths is None or bool(paths)


def _require_integration_head(checkout: Path, ref: str) -> None:
    """A ``--refresh`` writes the manifest's green and drops what does not
    match its tree, so it runs only where HEAD is the integration head
    and the working tree is exactly HEAD (no tracked change, no untracked
    file)."""

    head, integration = _head_sha(checkout), _rev_parse(checkout, ref)
    if head is None or integration is None or head != integration:
        raise RehearsalRefused(
            "rehearsal_refresh_not_integration_head",
            f"--refresh needs HEAD == {ref} in {checkout}; HEAD is "
            f"{head or 'unresolved'}, {ref} is {integration or 'unresolved'}",
        )
    dirty = _dirty_paths(checkout)
    if dirty is None or dirty:
        shown = ", ".join(dirty[:20]) if dirty else "git status failed"
        more = f" (+{len(dirty) - 20} more)" if dirty and len(dirty) > 20 else ""
        raise RehearsalRefused(
            "rehearsal_refresh_not_integration_head",
            f"--refresh needs a clean checkout at {ref} in {checkout}; "
            f"`git status --porcelain` reports: {shown}{more}",
        )


def _project_for(settings: Any, issue_id: str, project_key: str | None) -> Any:
    if project_key is not None:
        return settings.projects.get(project_key)
    team = issue_id.split("-", 1)[0]
    matches = [
        project for project in settings.projects.values() if project.linear_team == team
    ]
    return matches[0] if len(matches) == 1 else None


def _resolve(
    args: argparse.Namespace, load_settings: Callable[[], Any]
) -> tuple[Path, Path, str | None]:
    """The manifest path, checkout and project key the plan uses.

    ``--manifest`` and ``--checkout`` win; otherwise the project's
    ``rehearsal.manifest`` and its dedicated issue worktree.
    """

    from hermes_orchestrator.worktrees import dedicated_issue_path

    manifest: Path | None = args.manifest
    checkout: Path | None = args.checkout
    project_key: str | None = args.project
    if manifest is None or checkout is None:
        project = _project_for(load_settings(), args.issue_id, args.project)
        if project is not None:
            project_key = project.project_key
            if manifest is None and project.rehearsal is not None:
                manifest = project.rehearsal.manifest
            if checkout is None:
                checkout = dedicated_issue_path(
                    project.repo_path,
                    args.issue_id,
                    worktree_root=project.issue_worktree_root,
                )
    if manifest is None:
        raise RehearsalRefused(
            "rehearsal_manifest_missing",
            f"no --manifest and no project rehearsal.manifest for {args.issue_id}"
            + ("" if project_key is None else f" (project {project_key})"),
        )
    if checkout is None or not checkout.expanduser().is_dir():
        raise RehearsalRefused(
            "rehearsal_checkout_missing",
            f"no checkout directory for {args.issue_id}"
            + ("" if checkout is None else f" at {checkout}"),
        )
    return manifest.expanduser(), checkout.expanduser().resolve(), project_key


def _entry_payload(entries: tuple[tuple[str, str], ...]) -> list[list[str]]:
    return [list(entry) for entry in entries]


def plan_payload(
    *,
    issue_id: str,
    project_key: str | None,
    loaded: LoadedManifest,
    checkout: Path,
    head_sha: str | None,
    chain: Chain,
    plan: RehearsalPlan,
    active_runs: tuple[dict[str, Any], ...],
) -> dict[str, Any]:
    manifest = loaded.manifest
    return {
        "issue_id": issue_id,
        "project_key": project_key,
        "manifest": {
            "name": manifest.name,
            "path": str(loaded.path),
            "digest": loaded.digest,
        },
        "checkout": str(checkout),
        "head_sha": head_sha,
        "verdict": plan.verdict,
        "resume_from": None if plan.resume_from is None else plan.resume_from.as_dict(),
        "tails": {
            name: [entry[0] for entry in tail] for name, tail in plan.tails.items()
        },
        "tail_commands": [list(argv) for argv in plan.tail_commands],
        "phases_to_run": [
            {
                "index": phase.index,
                "name": phase.name,
                "cost": phase.cost,
                "save_milestone": phase.save_milestone,
            }
            for phase in plan.phases
        ],
        "estimated_seconds": plan.estimated_seconds,
        "full_cost_seconds": plan.full_cost_seconds,
        "full_run_estimate_seconds": manifest.budget.full_run_estimate_seconds,
        "milestones_considered": plan.considered,
        "active_runs": list(active_runs),
        "chain": {
            "base_digest": chain.base_digest,
            "envelope_key": chain.envelope_key,
            "phases": [
                {
                    "index": key.index,
                    "name": key.name,
                    "key": key.key,
                    "missing_inputs": list(key.missing_inputs),
                }
                for key in chain.phases
            ],
        },
        "append_only": {
            name: {
                "owner": manifest.phases[chain.owners[name]].name,
                "entries": _entry_payload(entries),
            }
            for name, entries in chain.entries.items()
        },
    }


def _human(payload: dict[str, Any]) -> str:
    resume = payload["resume_from"]
    if payload["verdict"] == "green_current":
        head = (
            f"green_current: green at {resume['head_sha'] or '-'} matches; "
            "nothing to run"
        )
    elif resume is None:
        head = "full: no matching milestone; run from the base"
    else:
        head = (
            f"resume: from phase {resume['phase_index'] + 1} "
            f"({resume['phase_name']}) milestone {resume['milestone_id']}"
        )
    lines = [f"{payload['manifest']['name']} {payload['issue_id']}: {head}"]
    for name, tail in payload["tails"].items():
        if tail:
            lines.append(f"  apply {name} tail: {', '.join(tail)}")
    if payload["phases_to_run"]:
        names = [
            phase["name"] + (" [milestone]" if phase["save_milestone"] else "")
            for phase in payload["phases_to_run"]
        ]
        lines.append(f"  run {len(names)} phases: {', '.join(names)}")
    lines.append(
        f"  estimate {payload['estimated_seconds']}s of "
        f"{payload['full_cost_seconds']}s full (full run measured "
        f"~{payload['full_run_estimate_seconds']}s)"
    )
    for run in payload["active_runs"]:
        lines.append(f"  running: {run['run_id']} ({run['issue_id'] or '-'})")
    return "\n".join(lines)


def _refuse(
    error: RehearsalRefused | milestone_store.MilestoneStoreRefused,
    args: argparse.Namespace,
    project_key: str | None,
    printer: Printer,
    *,
    exit_code: int = 1,
    extra: dict[str, Any] | None = None,
) -> int:
    issue_id = getattr(args, "issue_id", None)
    typed = refusals.refusal_payload(
        error.code, issue=issue_id or "<issue>", project=project_key
    )
    printer(
        {
            "refused": error.code,
            "detail": error.detail,
            "issue_id": issue_id,
            "refusal": typed,
            **(extra or {}),
        },
        json_output=args.json,
        human=(
            f"refused: {error}\n  clear: {'-' if typed is None else typed['clear']}"
        ),
    )
    return exit_code


def rehearse_plan(
    args: argparse.Namespace,
    *,
    state_db: Path,
    load_settings: Callable[[], Any],
    printer: Printer,
) -> int:
    """``tools rehearse plan``: where a run would resume, and why."""

    project_key: str | None = args.project
    try:
        manifest_path, checkout, project_key = _resolve(args, load_settings)
        loaded = load_manifest(manifest_path)
        chain = _chain(loaded, checkout, open_store(loaded))
    except RehearsalRefused as error:
        return _refuse(error, args, project_key, printer)
    if not state_db.exists():
        print(f"no state database at {state_db}", file=sys.stderr)
        return 1
    connection = sqlite3.connect(f"file:{state_db}?mode=ro", uri=True)
    try:
        if not ledger_present(connection):
            print(
                f"refusing: {state_db} has no rehearsal ledger (migration "
                "0143); run the ACTIVE launcher",
                file=sys.stderr,
            )
            return 1
        milestones = read_milestones(connection, loaded.manifest.name)
        active_runs = read_active_runs(connection, loaded.manifest.name)
    finally:
        connection.close()
    plan = plan_resume(loaded.manifest, chain, milestones)
    payload = plan_payload(
        issue_id=args.issue_id,
        project_key=project_key,
        loaded=loaded,
        checkout=checkout,
        head_sha=_head_sha(checkout),
        chain=chain,
        plan=plan,
        active_runs=active_runs,
    )
    printer(payload, json_output=args.json, human=_human(payload))
    return 0


# -- shared by run / status / milestones -----------------------------------------

#: Exit status of a run whose milestone vanished twice (plan, section 6).
VANISHED_EXIT = 65
#: The events aggregate a run journals under.
RUN_AGGREGATE = "rehearsal_run"
#: The verifier gate name a rehearsal receipt carries.
RECEIPT_GATE = "rehearsal"
RECEIPT_VERSION = 1
DEFAULT_PERMIT_TIMEOUT_SECONDS = 3600.0

Store = milestone_store.SqliteFileStore | milestone_store.PostgresTemplateStore
#: ``(manifest path, project_key, checkout, integration ref or None)``;
#: the manifest loads inside the target's own refusal boundary.
_Target = tuple[Path, str | None, Path | None, str | None]


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _no_postgres_driver(dsn: object) -> milestone_store.PgConnection:
    del dsn
    raise milestone_store.MilestoneStoreRefused(
        milestone_store.STORE_BACKEND_UNAVAILABLE,
        "the harness ships no PostgreSQL driver, so a postgres-template store "
        "cannot be opened from `tools rehearse` yet",
    )


def open_store(loaded: LoadedManifest) -> Store:
    """The manifest's milestone store. Constructing it touches nothing."""

    spec = loaded.manifest.store
    if spec.backend == "sqlite-file":
        assert spec.root is not None
        return milestone_store.SqliteFileStore(Path(spec.root).expanduser())
    assert spec.connection_env is not None
    return milestone_store.PostgresTemplateStore(
        namespace=spec.namespace,
        connection_env=spec.connection_env,
        connect=_no_postgres_driver,
    )


def _store_root(store: Store) -> Path | None:
    return store.root if isinstance(store, milestone_store.SqliteFileStore) else None


def _base_key(chain: Chain) -> str:
    """The store's hex name for the base: a live copy's capture sha256, or
    a hash of a dump's identity."""

    if chain.base_digest.startswith("live-copy:"):
        return chain.base_digest.removeprefix("live-copy:")
    return hashlib.sha256(chain.base_digest.encode()).hexdigest()


def _base_source(loaded: LoadedManifest, checkout: Path) -> Path:
    source = Path(loaded.manifest.base.path).expanduser()
    return source if source.is_absolute() else checkout / source


def _live_base(loaded: LoadedManifest, store: Store, checkout: Path) -> str | None:
    """The live-copy capture a run would restore: the newest one younger
    than ``base.max_age_days``; ``None`` for a dump or when a run must
    (re)capture first. Reads the store root only."""

    base = loaded.manifest.base
    if base.kind != "live-copy" or not isinstance(
        store, milestone_store.SqliteFileStore
    ):
        return None
    current = store.current_base(_base_source(loaded, checkout))
    if current is None:
        return None
    key, captured = current
    if datetime.now(UTC) - captured > timedelta(days=base.max_age_days):
        return None
    return key


def _chain(loaded: LoadedManifest, checkout: Path, store: Store) -> Chain:
    return compute_chain(
        loaded.manifest, checkout, live_base=_live_base(loaded, store, checkout)
    )


def _disk_free_gib(path: Path) -> float | None:
    """A fresh free-space reading of the volume ``path`` lives on."""

    probe = path
    while not probe.exists():
        if probe.parent == probe:
            return None
        probe = probe.parent
    return shutil.disk_usage(probe).free / milestone_store.GIB


def _open_state(state_db: Path) -> tuple[Database | None, str | None]:
    """The writable state database, or why it cannot be used. A missing
    file is never created here."""

    if not state_db.exists():
        return None, f"no state database at {state_db}"
    database = Database.open(state_db)
    if not ledger_present(database._connection):
        database.close()
        return None, (
            f"refusing: {state_db} has no rehearsal ledger (migration 0143); "
            "run the ACTIVE launcher"
        )
    return database, None


def _journal(
    database: Database, connection: sqlite3.Connection, event: EventInput
) -> None:
    EventStore(database).append(connection, event)


def _mark_gone(connection: sqlite3.Connection, ids: Sequence[str], now: str) -> int:
    changed = 0
    for milestone_id in ids:
        changed += connection.execute(
            "UPDATE rehearsal_milestones SET state = 'gone', updated_at = ? "
            "WHERE milestone_id = ? AND state != 'gone'",
            (now, milestone_id),
        ).rowcount
    return changed


def _kind_for(loaded: LoadedManifest, phase_index: int) -> str:
    """The state after the last phase is the green; any other is a milestone."""

    return "green" if phase_index == len(loaded.manifest.phases) - 1 else "milestone"


@dataclass
class Reconciliation:
    recorded: list[str] = field(default_factory=list)
    gone: list[str] = field(default_factory=list)
    store: list[milestone_store.MilestoneMeta] = field(default_factory=list)


def reconcile(
    database: Database | None,
    store: Store,
    loaded: LoadedManifest,
    *,
    write: bool,
    ledger: Sequence[MilestoneRow] | None = None,
) -> Reconciliation:
    """Mirror the store into the ledger (the store is the truth).

    Ready milestones of this manifest missing from the ledger (a crash
    between a save and its row) are recorded; ledger rows whose milestone
    is no longer in the store are marked ``gone``. ``write=False``
    computes the same answer and writes nothing.

    A stored green (the final phase) is never recorded here: a green row
    commits only with its run's success. One left by a crash before that
    commit is replayed by the next refresh run, whose save of the same
    identity records it under that run.
    """

    name = loaded.manifest.name
    listed = store.list()
    ready = {
        meta.milestone_id: meta
        for meta in listed
        if meta.state == "ready" and meta.manifest == name
    }
    if ledger is None:
        assert database is not None
        ledger = read_milestones(database._connection, name)
    result = Reconciliation(store=listed)
    live = {row.milestone_id: row for row in ledger if row.state in ("tmp", "ready")}
    result.gone = sorted(set(live) - set(ready))
    for milestone_id, meta in sorted(ready.items()):
        if milestone_id in live or _kind_for(loaded, meta.phase_index) == "green":
            continue
        result.recorded.append(milestone_id)
    if not write or database is None or not (result.gone or result.recorded):
        return result
    now = _now()
    with database.transaction() as connection:
        _mark_gone(connection, result.gone, now)
        for milestone_id in result.recorded:
            meta = ready[milestone_id]
            milestone_store.record_milestone(
                connection,
                meta,
                ref=milestone_store.backend_ref(store, meta),
                now=now,
            )
    return result


def _protected(connection: sqlite3.Connection, manifest_name: str) -> frozenset[str]:
    """Milestones retention never drops: what a running run resumed from
    (its own row included) and the manifest's ready green."""

    ids = {
        str(run["resumed_from_milestone_id"])
        for run in read_active_runs(connection, manifest_name)
        if run["resumed_from_milestone_id"]
    }
    ids.update(
        str(row[0])
        for row in connection.execute(
            "SELECT milestone_id FROM rehearsal_milestones WHERE manifest_name = ? "
            "AND kind = 'green' AND state = 'ready'",
            (manifest_name,),
        )
    )
    return frozenset(ids)


def _retention(
    loaded: LoadedManifest,
    chain: Chain,
    store: Store,
    metas: Sequence[milestone_store.MilestoneMeta],
    *,
    protected: frozenset[str],
    new_size_bytes: int | None,
    yellow_disk_gib: float | None,
    lane: bool = False,
) -> milestone_store.RetentionPlan:
    """The retention plan for ``chain``. A refresh run or a prune keys it
    on the integration head. A lane (``lane=True``) is not that head, so
    it drops only rejects and over-budget milestones: never another
    lane's or the integration head's for being unmatched, nor for
    ``keep_last``."""

    manifest = loaded.manifest
    own = [
        meta
        for meta in metas
        if meta.manifest == manifest.name or meta.state in ("tmp", "reject")
    ]
    base_bytes = 0
    root = _store_root(store)
    if isinstance(store, milestone_store.SqliteFileStore):
        base_bytes = store.base_bytes()
    return milestone_store.plan_retention(
        own,
        head_keys={key.index: key.key for key in chain.phases},
        head_sets=chain.entries,
        costs={index: phase.cost for index, phase in enumerate(manifest.phases)},
        max_total_bytes=int(manifest.budget.max_total_gib * milestone_store.GIB),
        keep_last=None if lane else manifest.budget.keep_last,
        min_free_gib=manifest.budget.min_free_gib,
        disk_free_gib=None if root is None else _disk_free_gib(root),
        yellow_disk_gib=yellow_disk_gib,
        reclaim_margin_gib=0.0,
        protected=protected,
        new_size_bytes=new_size_bytes,
        base_bytes=base_bytes,
        drop_stale=not lane,
    )


def _apply_drops(
    database: Database,
    store: Store,
    drops: Sequence[milestone_store.RetentionDrop],
) -> list[dict[str, Any]]:
    """Drop from the store first, then mark the rows ``gone``: a crash in
    between leaves rows the next reconciliation marks."""

    dropped: list[dict[str, Any]] = []
    for drop in drops:
        store.drop(drop.meta)
        dropped.append(_drop_payload(drop))
    if dropped:
        with database.transaction() as connection:
            _mark_gone(connection, [item["milestone_id"] for item in dropped], _now())
    return dropped


def _drop_payload(drop: milestone_store.RetentionDrop) -> dict[str, Any]:
    return {
        "milestone_id": drop.meta.milestone_id,
        "reason": drop.reason,
        "phase_index": drop.meta.phase_index,
        "size_bytes": drop.meta.size_bytes,
    }


def _yellow_disk_gib(settings: Any) -> float | None:
    if settings is None:
        return None
    return settings.policy.resource_thresholds.yellow_available_disk_gib


def _safe_component(text: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]", "_", text) or "_"


def receipt_path(state_dir: Path, issue_id: str, run_id: str) -> Path:
    return state_dir / "rehearsals" / _safe_component(issue_id) / f"{run_id}.json"


def _lock_path(state_dir: Path, manifest_name: str, what: str) -> Path:
    digest = hashlib.sha256(f"{manifest_name}\0{what}".encode()).hexdigest()[:24]
    return state_dir / "rehearsals" / "locks" / f"{digest}.lock"


def _store_lock(state_dir: Path, store: Store) -> Path:
    """One lock per store (its root or namespace), whichever manifest uses
    it. Every tmp entry is created, and every store entry dropped, under
    it: a tmp seen under the lock is a dead process's."""

    if isinstance(store, milestone_store.SqliteFileStore):
        identity = f"sqlite-file:{store.root}"
    else:
        identity = f"postgres-template:{store.namespace}"
    return _lock_path(state_dir, "", f"store:{identity}")


@contextmanager
def _flock(path: Path, *, blocking: bool) -> Iterator[bool]:
    """Hold ``path``'s exclusive ``flock``; yields ``False`` when a
    non-blocking attempt finds it held. The OS frees it if we die."""

    path.parent.mkdir(parents=True, exist_ok=True)
    handle = path.open("a+", encoding="utf-8")
    try:
        try:
            fcntl.flock(
                handle.fileno(), fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB)
            )
        except BlockingIOError:
            yield False
            return
        try:
            yield True
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
    finally:
        handle.close()


# -- receipts ------------------------------------------------------------------------


_RUN_COLUMNS = (
    "run_id",
    "manifest_name",
    "manifest_digest",
    "project_key",
    "issue_id",
    "checkout",
    "head_sha",
    "mode",
    "state",
    "resumed_from_milestone_id",
    "resumed_from_phase_index",
    "verdict",
    "wall_seconds",
    "estimated_full_seconds",
    "started_at",
    "finished_at",
)


def _run_dirty(connection: sqlite3.Connection, run_id: str) -> bool:
    """Whether the run measured an edited tree, as its
    ``rehearsal.run_started`` event (committed with its run row) recorded
    it; a run with no recorded answer is never vouched for as clean."""

    row = connection.execute(
        "SELECT payload_json FROM events WHERE event_type = "
        "'rehearsal.run_started' AND aggregate_type = ? AND aggregate_id = ? "
        "ORDER BY sequence LIMIT 1",
        (RUN_AGGREGATE, run_id),
    ).fetchone()
    if row is None:
        return True
    try:
        recorded = json.loads(str(row[0])).get("dirty")
    except (ValueError, AttributeError):
        return True
    return recorded if isinstance(recorded, bool) else True


def _receipt_document(connection: sqlite3.Connection, run_id: str) -> dict[str, Any]:
    """The receipt's content, built only from durable rows, so a rewrite
    after a crash is byte-identical. ``dirty`` says whether the run keyed
    a checkout with tracked or untracked changes (a ``--refresh`` never
    does: it refuses first)."""

    run = connection.execute(
        f"SELECT {', '.join(_RUN_COLUMNS)} FROM rehearsal_runs WHERE run_id = ?",
        (run_id,),
    ).fetchone()
    document: dict[str, Any] = dict(zip(_RUN_COLUMNS, tuple(run), strict=True))
    green = connection.execute(
        "SELECT milestone_id, chain_key, applied_digest FROM rehearsal_milestones "
        "WHERE run_id = ? AND kind = 'green'",
        (run_id,),
    ).fetchone()
    document.update(
        {
            "gate": RECEIPT_GATE,
            "receipt_version": RECEIPT_VERSION,
            "dirty": _run_dirty(connection, run_id),
            "green_milestone_id": None if green is None else green[0],
            "green_chain_key": None if green is None else green[1],
            "green_applied_digest": None if green is None else green[2],
        }
    )
    return document


def write_receipt(
    connection: sqlite3.Connection, state_dir: Path, run_id: str
) -> tuple[Path, bool]:
    """Write the run's signed receipt; ``(path, written)``. An existing
    identical receipt is left alone (replay writes nothing)."""

    from hermes_orchestrator.verifier import sign_document

    document = _receipt_document(connection, run_id)
    receipt_id = hashlib.sha256(
        json.dumps(document, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    body = {
        "receipt_id": receipt_id,
        "signature": sign_document(state_dir, document),
        "document": document,
    }
    text = json.dumps(body, sort_keys=True, indent=2) + "\n"
    path = receipt_path(state_dir, str(document["issue_id"]), run_id)
    if path.exists() and path.read_text(encoding="utf-8") == text:
        return path, False
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)
    return path, True


def read_receipt(state_dir: Path, path: Path) -> dict[str, Any]:
    """A receipt's id, signature and validity; read-only."""

    from hermes_orchestrator.verifier import document_signature_valid

    if not path.exists():
        return {"path": str(path), "exists": False, "valid": False}
    try:
        body = json.loads(path.read_text(encoding="utf-8"))
        document = body["document"]
        receipt_id = hashlib.sha256(
            json.dumps(document, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()
        valid = receipt_id == body["receipt_id"] and document_signature_valid(
            state_dir, document, str(body["signature"])
        )
    except (ValueError, KeyError, TypeError, OSError):
        return {"path": str(path), "exists": True, "valid": False}
    return {
        "path": str(path),
        "exists": True,
        "valid": valid,
        "receipt_id": body.get("receipt_id"),
        "head_sha": document.get("head_sha"),
        "dirty": document.get("dirty"),
        "verdict": document.get("verdict"),
    }


# -- run -------------------------------------------------------------------------------


@contextmanager
def _stdout_to_stderr() -> Iterator[None]:
    """Point fd 1 at stderr while a phase runs: the permit's child
    inherits stdout, and a ``--json`` report must be the only thing on
    it."""

    sys.stdout.flush()
    saved = os.dup(1)
    try:
        os.dup2(2, 1)
        yield
    finally:
        sys.stdout.flush()
        os.dup2(saved, 1)
        os.close(saved)


@dataclass
class _Run:
    """What one ``tools rehearse run`` carries between its steps."""

    args: argparse.Namespace
    state_dir: Path
    database: Database
    store: Store
    loaded: LoadedManifest
    chain: Chain
    checkout: Path
    head_sha: str | None
    project_key: str | None
    run_id: str
    session_id: str
    permits_factory: Callable[[], Any]
    yellow_disk_gib: float | None
    #: The checkout had tracked or untracked changes when its chain was
    #: keyed (``git status --porcelain`` non-empty, or unreadable).
    dirty: bool = True
    started: float = field(default_factory=time.monotonic)
    permits: Any = None
    working: milestone_store.WorkingHandle | None = None
    #: The run restores its own live copy (a lane that found no fresh
    #: capture, or ran ``--no-resume``), not a registered base.
    private_base: bool = False
    resumed_from: MilestoneRow | None = None
    phases: list[dict[str, Any]] = field(default_factory=list)
    saved: list[str] = field(default_factory=list)
    skipped: list[dict[str, Any]] = field(default_factory=list)
    dropped: list[dict[str, Any]] = field(default_factory=list)

    @property
    def name(self) -> str:
        return self.loaded.manifest.name

    def wall(self) -> float:
        return round(time.monotonic() - self.started, 3)

    def database_ref(self) -> str:
        assert self.working is not None
        if self.working.path is not None:
            return str(self.working.path)
        return self.working.name

    def lane_dir(self) -> str:
        assert self.working is not None
        if self.working.path is not None:
            return str(self.working.path.parent)
        return str(self.state_dir / "rehearsals" / "lanes" / self.run_id)

    def substitute(self, argv: Sequence[str]) -> list[str]:
        return [
            part.replace("{database}", self.database_ref()).replace(
                "{state_dir}", self.lane_dir()
            )
            for part in argv
        ]

    def command(self, argv: Sequence[str], *, cwd: Path, phase: str) -> int:
        """One command under the seat's heavy permit."""

        from hermes_orchestrator.command_permits import (
            SEAT_COUNTED_CLASS,
            PermitTimeout,
        )

        if self.permits is None:
            self.permits = self.permits_factory()
        env = {
            **os.environ,
            "REHEARSAL_DATABASE": self.database_ref(),
            "REHEARSAL_STATE_DIR": self.lane_dir(),
            "REHEARSAL_RUN_ID": self.run_id,
            "REHEARSAL_PHASE": phase,
        }
        try:
            with _stdout_to_stderr():
                return int(
                    self.permits.run(
                        SEAT_COUNTED_CLASS,
                        self.substitute(argv),
                        session_id=self.session_id,
                        cwd=cwd,
                        timeout_seconds=self.args.permit_timeout,
                        env=env,
                    )
                )
        except PermitTimeout:
            return 124
        except OSError:
            return 127


def _run_payload(run: _Run, **fields: Any) -> dict[str, Any]:
    manifest = run.loaded.manifest
    resumed = run.resumed_from
    payload: dict[str, Any] = {
        "run_id": run.run_id,
        "issue_id": run.args.issue_id,
        "project_key": run.project_key,
        "manifest": {
            "name": manifest.name,
            "path": str(run.loaded.path),
            "digest": run.loaded.digest,
        },
        "checkout": str(run.checkout),
        "head_sha": run.head_sha,
        "resumed_from": None if resumed is None else resumed.as_dict(),
        "phases": run.phases,
        "milestones_saved": run.saved,
        "milestones_skipped": run.skipped,
        "milestones_dropped": run.dropped,
        "wall_seconds": run.wall(),
        "estimated_full_seconds": manifest.budget.full_run_estimate_seconds,
        "working": None,
        "receipt": None,
    }
    payload.update(fields)
    return payload


def _run_human(payload: dict[str, Any]) -> str:
    resumed = payload["resumed_from"]
    start = (
        "the base"
        if resumed is None
        else f"phase {resumed['phase_index'] + 1} ({resumed['phase_name']})"
    )
    lines = [
        f"{payload['manifest']['name']} {payload['issue_id']}: {payload['verdict']} "
        f"(resumed from {start}; {payload['wall_seconds']}s of "
        f"~{payload['estimated_full_seconds']}s full)"
    ]
    for phase in payload["phases"]:
        lines.append(
            f"  {phase['name']}: exit {phase['exit_code']} in {phase['seconds']}s"
            + (f" -> {phase['milestone_id']}" if phase.get("milestone_id") else "")
        )
    if payload.get("working"):
        lines.append(f"  working copy kept: {payload['working']}")
    if payload.get("receipt"):
        lines.append(f"  receipt: {payload['receipt']}")
    return "\n".join(lines)


def _new_run_id() -> str:
    return f"r{datetime.now(UTC):%Y%m%d%H%M%S}_{secrets.token_hex(4)}"


def _abandon_dead_runs(run: _Run) -> list[str]:
    """``running`` rows of this issue whose process died: we hold the
    issue lock, so no live run owns them."""

    rows = run.database.execute(
        "SELECT run_id FROM rehearsal_runs WHERE manifest_name = ? AND "
        "issue_id IS ? AND state = 'running' ORDER BY started_at, run_id",
        (run.name, run.args.issue_id),
    ).fetchall()
    ids = [str(row[0]) for row in rows]
    if ids:
        _mark_abandoned(run.database, ids, recovered_by=run.run_id)
    return ids


def _mark_abandoned(
    database: Database, ids: Sequence[str], *, recovered_by: str
) -> None:
    """Mark ``running`` rows ``abandoned`` with one event each. Callers
    hold each row's issue lock."""

    now = _now()
    with database.transaction() as connection:
        for run_id in ids:
            changed = connection.execute(
                "UPDATE rehearsal_runs SET state = 'abandoned', finished_at = ? "
                "WHERE run_id = ? AND state = 'running'",
                (now, run_id),
            ).rowcount
            if not changed:
                continue
            _journal(
                database,
                connection,
                EventInput(
                    event_type="rehearsal.run_abandoned",
                    aggregate_type=RUN_AGGREGATE,
                    aggregate_id=run_id,
                    payload={"run_id": run_id, "recovered_by": recovered_by},
                    actor="rehearse",
                ),
            )


def _drop_old_lanes(run: _Run) -> None:
    """Working copies earlier failed or abandoned runs of this issue kept."""

    rows = run.database.execute(
        "SELECT run_id FROM rehearsal_runs WHERE manifest_name = ? AND "
        "issue_id IS ? AND state IN ('failed', 'abandoned')",
        (run.name, run.args.issue_id),
    ).fetchall()
    for row in rows:
        handle = run.store.new_working(run_id=str(row[0]))
        run.store.drop_working(handle)


def _referenced_bases(connection: sqlite3.Connection) -> set[str]:
    """Live-copy capture keys a tmp or ready milestone was built on."""

    return {
        str(row[0]).removeprefix("live-copy:")
        for row in connection.execute(
            "SELECT DISTINCT base_digest FROM rehearsal_milestones WHERE "
            "state IN ('tmp', 'ready') AND base_digest LIKE 'live-copy:%'"
        )
    }


def _drop_unreferenced_bases(
    connection: sqlite3.Connection,
    store: milestone_store.SqliteFileStore,
    current: str | None,
    *,
    write: bool,
) -> list[str]:
    """Captures neither current nor under a live milestone. Callers hold
    the store lock; ``write=False`` only names them."""

    keep = _referenced_bases(connection) | ({current} if current else set())
    unreferenced = sorted(store.base_keys() - keep)
    if write:
        for key in unreferenced:
            store.drop_base(key)
    return unreferenced


def _refresh_base(run: _Run) -> RehearsalRefused | None:
    """Pick the live-copy capture the run restores and rekey the chain on
    it. Only a refresh run registers a capture: under the store lock it
    captures ``base.path`` again on ``--no-resume``, when there is none or
    when the current one is older than ``base.max_age_days``, and drops
    unreferenced captures. A lane run uses the current capture; on
    ``--no-resume`` or with no fresh capture it backs the live state up
    into its own lane (``private_base``), which no other run sees, so a
    lane never moves the base every other run keys on. Called again when
    the base vanished before its restore."""

    store = run.store
    if run.loaded.manifest.base.kind != "live-copy" or not isinstance(
        store, milestone_store.SqliteFileStore
    ):
        return None
    source = _base_source(run.loaded, run.checkout)
    unreadable = RehearsalRefused(
        "rehearsal_input_unavailable", f"the base {source} is not a readable file"
    )
    if run.args.refresh:
        with _flock(_store_lock(run.state_dir, store), blocking=True):
            key = (
                None
                if run.args.no_resume
                else _live_base(run.loaded, store, run.checkout)
            )
            if key is None:
                if not source.is_file():
                    return unreadable
                key = store.capture_base(source)
                _drop_unreferenced_bases(
                    run.database._connection, store, key, write=True
                )
        run.private_base = False
    else:
        key = (
            None
            if run.args.no_resume
            else _live_base(run.loaded, store, run.checkout)
        )
        run.private_base = key is None
        if key is None:
            if not source.is_file():
                return unreadable
            key = store.capture_private_base(
                source, store.new_working(run_id=run.run_id)
            )
    if run.chain.base_digest != f"live-copy:{key}":
        run.chain = compute_chain(run.loaded.manifest, run.checkout, live_base=key)
    return None


def _meta_for(run: _Run, phase_index: int) -> milestone_store.MilestoneMeta:
    phase = run.chain.phases[phase_index]
    return milestone_store.MilestoneMeta.build(
        manifest=run.name,
        phase_index=phase_index,
        phase_name=phase.name,
        key=phase.key,
        applied=applied_through(run.chain, phase_index),
        head_sha=run.head_sha or "",
        base_digest=run.chain.base_digest,
    )


def _working_size(run: _Run) -> int:
    assert run.working is not None
    if run.working.path is not None and run.working.path.exists():
        return run.working.path.stat().st_size
    return 0


def _complete(
    run: _Run,
    connection: sqlite3.Connection,
    *,
    green: str | None,
    verdict: str = "pass",
) -> None:
    """The run's success: its row and ``rehearsal.completed``, inside the
    caller's transaction."""

    connection.execute(
        "UPDATE rehearsal_runs SET state = 'succeeded', verdict = ?, "
        "wall_seconds = ?, finished_at = ? WHERE run_id = ?",
        (verdict, run.wall(), _now(), run.run_id),
    )
    _journal(
        run.database,
        connection,
        EventInput(
            event_type="rehearsal.completed",
            aggregate_type=RUN_AGGREGATE,
            aggregate_id=run.run_id,
            payload={
                "run_id": run.run_id,
                "verdict": verdict,
                "resumed_from": (
                    None if run.resumed_from is None
                    else run.resumed_from.milestone_id
                ),
                "wall_seconds": run.wall(),
                "estimated_full_seconds": (
                    run.loaded.manifest.budget.full_run_estimate_seconds
                ),
                "green": green,
            },
            actor="rehearse",
        ),
    )


def _save(run: _Run, phase_index: int, *, kind: str) -> str | None:
    """Save the working copy after ``phase_index``; the milestone id, or
    ``None`` when retention skipped it or the store refused it (neither
    writes a ledger row). Saves to one store are serialised by its lock.

    ``kind='green'`` (refresh runs only) also finishes the run: the green
    row, its event, the older greens going stale, the run's success and
    ``rehearsal.completed`` commit in one transaction, so a green is never
    in the ledger without its succeeded run.
    """

    assert run.working is not None
    meta = _meta_for(run, phase_index)
    with _flock(_store_lock(run.state_dir, run.store), blocking=True):
        protected = _protected(run.database._connection, run.name)
        plan = _retention(
            run.loaded,
            run.chain,
            run.store,
            run.store.list(),
            protected=protected,
            new_size_bytes=_working_size(run),
            yellow_disk_gib=run.yellow_disk_gib,
            lane=not run.args.refresh,
        )
        run.dropped.extend(_apply_drops(run.database, run.store, plan.drops))
        reason: str | None = plan.skip_reason
        saved: milestone_store.MilestoneMeta | None = None
        if plan.save_allowed:
            try:
                saved = run.store.save(run.working, meta=meta)
            except milestone_store.MilestoneStoreRefused as error:
                reason = error.code
        skip: dict[str, Any] | None = None
        if saved is None:
            skip = {
                "phase_index": phase_index,
                "kind": kind,
                "reason": reason or "not_saved",
            }
            run.skipped.append(skip)
        else:
            # A replayed identity returns the stored meta; the row is this
            # run's save.
            saved = replace(saved, head_sha=meta.head_sha, created_at=meta.created_at)
        now = _now()
        with run.database.transaction() as connection:
            if saved is None:
                _journal(
                    run.database,
                    connection,
                    EventInput(
                        event_type="rehearsal.milestone_skipped",
                        aggregate_type=RUN_AGGREGATE,
                        aggregate_id=run.run_id,
                        payload={"run_id": run.run_id, **(skip or {})},
                        actor="rehearse",
                    ),
                )
            else:
                if kind == "green":
                    connection.execute(
                        "UPDATE rehearsal_milestones SET state = 'stale', "
                        "updated_at = ? WHERE manifest_name = ? AND kind = "
                        "'green' AND state = 'ready' AND milestone_id != ?",
                        (now, run.name, saved.milestone_id),
                    )
                milestone_store.record_milestone(
                    connection,
                    saved,
                    ref=milestone_store.backend_ref(run.store, saved),
                    kind=kind,
                    run_id=run.run_id,
                    now=now,
                )
                _journal(
                    run.database,
                    connection,
                    EventInput(
                        event_type="rehearsal.milestone_saved",
                        aggregate_type=RUN_AGGREGATE,
                        aggregate_id=run.run_id,
                        payload={
                            "run_id": run.run_id,
                            "milestone_id": saved.milestone_id,
                            "kind": kind,
                            "phase_index": phase_index,
                            "size_bytes": saved.size_bytes,
                        },
                        actor="rehearse",
                    ),
                )
            if kind == "green" and saved is not None:
                _complete(run, connection, green=saved.milestone_id)
            elif kind == "green":
                # The older green would still read as current: the refresh
                # fails rather than pass without the state it proves.
                _fail_in(
                    run,
                    connection,
                    verdict="green_not_saved",
                    detail={"reason": (skip or {}).get("reason")},
                )
    if saved is None:
        return None
    run.saved.append(saved.milestone_id)
    return saved.milestone_id


def _fail_in(
    run: _Run,
    connection: sqlite3.Connection,
    *,
    verdict: str,
    detail: dict[str, Any],
) -> None:
    """The run's failure: its row and event, inside the caller's
    transaction."""

    connection.execute(
        "UPDATE rehearsal_runs SET state = 'failed', verdict = ?, "
        "wall_seconds = ?, finished_at = ? WHERE run_id = ?",
        (verdict, run.wall(), _now(), run.run_id),
    )
    payload = {"run_id": run.run_id, "verdict": verdict, **detail}
    # Literal event types at each site: the reference docs scan them.
    if verdict == "phase_failed":
        event = EventInput(
            event_type="rehearsal.phase_failed",
            aggregate_type=RUN_AGGREGATE,
            aggregate_id=run.run_id,
            payload=payload,
            actor="rehearse",
        )
    else:
        event = EventInput(
            event_type="rehearsal.run_failed",
            aggregate_type=RUN_AGGREGATE,
            aggregate_id=run.run_id,
            payload=payload,
            actor="rehearse",
        )
    _journal(run.database, connection, event)


def _fail(run: _Run, *, verdict: str, detail: dict[str, Any], keep: bool) -> None:
    with run.database.transaction() as connection:
        _fail_in(run, connection, verdict=verdict, detail=detail)
    if not keep and run.working is not None:
        run.store.drop_working(run.working)


def _restore(run: _Run, plan: RehearsalPlan) -> None:
    """Restore the plan's start into the working copy. A registered base
    or a milestone is read under the store lock, the only lock a capture,
    a prune or a retention drop removes entries under."""

    assert run.working is not None
    if plan.resume_from is None and run.private_base:
        assert isinstance(run.store, milestone_store.SqliteFileStore)
        run.store.restore_private_base(working=run.working)
        return
    if plan.resume_from is None:
        with _flock(_store_lock(run.state_dir, run.store), blocking=True):
            run.store.restore_base(
                base_digest=_base_key(run.chain), working=run.working
            )
        return
    row = plan.resume_from
    meta = milestone_store.MilestoneMeta(
        milestone_id=row.milestone_id,
        manifest=run.name,
        phase_index=row.phase_index,
        phase_name=row.phase_name,
        key=row.chain_key,
        applied=row.applied,
        head_sha=row.head_sha or "",
        base_digest=run.chain.base_digest,
    )
    with _flock(_store_lock(run.state_dir, run.store), blocking=True):
        run.store.restore(meta, working=run.working)


def _execute(run: _Run, plan: RehearsalPlan, printer: Printer) -> int:
    manifest = run.loaded.manifest
    args = run.args
    now = _now()
    with run.database.transaction() as connection:
        connection.execute(
            "INSERT INTO rehearsal_runs(run_id, manifest_name, manifest_digest, "
            "project_key, issue_id, checkout, head_sha, mode, state, "
            "resumed_from_milestone_id, resumed_from_phase_index, "
            "estimated_full_seconds, started_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, "
            "'running', ?, ?, ?, ?)",
            (
                run.run_id,
                run.name,
                run.loaded.digest,
                run.project_key,
                args.issue_id,
                str(run.checkout),
                run.head_sha,
                "refresh" if args.refresh else "lane",
                None if plan.resume_from is None else plan.resume_from.milestone_id,
                None if plan.resume_from is None else plan.resume_from.phase_index,
                manifest.budget.full_run_estimate_seconds,
                now,
            ),
        )
        _journal(
            run.database,
            connection,
            EventInput(
                event_type="rehearsal.run_started",
                aggregate_type=RUN_AGGREGATE,
                aggregate_id=run.run_id,
                payload={
                    "run_id": run.run_id,
                    "issue_id": args.issue_id,
                    "manifest": run.name,
                    "head_sha": run.head_sha,
                    "dirty": run.dirty,
                    "plan_verdict": plan.verdict,
                    "resumed_from": (
                        None
                        if plan.resume_from is None
                        else plan.resume_from.milestone_id
                    ),
                },
                actor="rehearse",
            ),
        )
    run.working = run.store.new_working(run_id=run.run_id)
    replanned = False
    for attempt in (1, 2):
        try:
            _restore(run, plan)
            break
        except milestone_store.MilestoneStoreRefused as error:
            if error.code != milestone_store.MILESTONE_VANISHED:
                _fail(run, verdict="store_refused", detail={"code": error.code},
                      keep=False)
                return _refuse(error, args, run.project_key, printer,
                               extra={"run_id": run.run_id})
            vanished = None if plan.resume_from is None else plan.resume_from
            if vanished is not None:
                with run.database.transaction() as connection:
                    _mark_gone(connection, [vanished.milestone_id], _now())
            if attempt == 2:
                _fail(run, verdict="milestone_vanished",
                      detail={"code": error.code}, keep=False)
                return _refuse(error, args, run.project_key, printer,
                               exit_code=VANISHED_EXIT,
                               extra={"run_id": run.run_id, "replanned": True})
            replanned = True
            # A capture a refresh replaced may be the thing that vanished:
            # pick the base again before replanning.
            refused = _refresh_base(run)
            if refused is not None:
                _fail(run, verdict="store_refused", detail={"code": refused.code},
                      keep=False)
                return _refuse(refused, args, run.project_key, printer,
                               extra={"run_id": run.run_id})
            milestones = (
                ()
                if args.no_resume
                else read_milestones(run.database._connection, run.name)
            )
            plan = plan_resume(manifest, run.chain, milestones)
            if plan.verdict == "green_current":
                # Another run landed a matching green meanwhile: nothing is
                # left to run.
                assert plan.resume_from is not None
                run.resumed_from = plan.resume_from
                with run.database.transaction() as connection:
                    _complete(
                        run,
                        connection,
                        green=plan.resume_from.milestone_id,
                        verdict="green_current",
                    )
                run.store.drop_working(run.working)
                return _report_green_current(run, plan, printer, replanned=True)
            with run.database.transaction() as connection:
                connection.execute(
                    "UPDATE rehearsal_runs SET resumed_from_milestone_id = ?, "
                    "resumed_from_phase_index = ? WHERE run_id = ?",
                    (
                        None if plan.resume_from is None
                        else plan.resume_from.milestone_id,
                        None if plan.resume_from is None
                        else plan.resume_from.phase_index,
                        run.run_id,
                    ),
                )
    run.resumed_from = plan.resume_from
    common = {
        "plan_verdict": plan.verdict,
        "replanned": replanned,
        "tails": {
            name: [entry[0] for entry in tail] for name, tail in plan.tails.items()
        },
        "estimated_seconds": plan.estimated_seconds,
    }

    for argv in plan.tail_commands:
        started = time.monotonic()
        code = run.command(argv, cwd=run.checkout, phase="append-only-tail")
        if code != 0:
            error = RehearsalRefused(
                "rehearsal_append_tail_failed",
                f"`{' '.join(argv)}` exited {code} applying "
                + ", ".join(
                    f"{name}: {', '.join(entry[0] for entry in tail)}"
                    for name, tail in plan.tails.items()
                    if tail
                ),
            )
            _fail(run, verdict="tail_failed",
                  detail={"argv": list(argv), "exit_code": code,
                          "working": run.database_ref()},
                  keep=True)
            return _refuse(
                error, args, run.project_key, printer,
                extra=_run_payload(run, verdict="tail_failed",
                                   working=run.database_ref(), **common),
            )
        run.phases.append({
            "index": None, "name": "append-only-tail", "argv": list(argv),
            "exit_code": code, "seconds": round(time.monotonic() - started, 3),
        })

    # Hooks the skipped phases left owing (manifest ``after``): a resume
    # past them runs each once before the first executed phase.
    owed: list[str] = []
    if plan.resume_from is not None:
        for skipped in manifest.phases[: plan.resume_from.phase_index + 1]:
            owed.extend(name for name in skipped.after if name not in owed)
    for hook in owed:
        started = time.monotonic()
        code = run.command(
            manifest.hooks[hook].argv, cwd=run.checkout, phase=f"hook:{hook}"
        )
        run.phases.append({
            "index": None, "name": f"hook:{hook}",
            "argv": list(manifest.hooks[hook].argv), "exit_code": code,
            "seconds": round(time.monotonic() - started, 3),
        })
        if code != 0:
            _fail(run, verdict="phase_failed",
                  detail={"hook": hook, "exit_code": code,
                          "working": run.database_ref()},
                  keep=True)
            payload = _run_payload(run, verdict="phase_failed",
                                   working=run.database_ref(), **common)
            printer(payload, json_output=args.json, human=_run_human(payload))
            return 1

    last = len(manifest.phases) - 1
    for planned in plan.phases:
        phase = manifest.phases[planned.index]
        cwd = run.checkout / phase.cwd if phase.cwd else run.checkout
        started = time.monotonic()
        code = run.command(phase.argv, cwd=cwd, phase=phase.name)
        record: dict[str, Any] = {
            "index": planned.index,
            "name": phase.name,
            "exit_code": code,
            "seconds": round(time.monotonic() - started, 3),
        }
        run.phases.append(record)
        if code != 0:
            _fail(run, verdict="phase_failed",
                  detail={"phase_index": planned.index, "phase": phase.name,
                          "exit_code": code, "working": run.database_ref()},
                  keep=True)
            payload = _run_payload(run, verdict="phase_failed",
                                   working=run.database_ref(), **common)
            printer(payload, json_output=args.json, human=_run_human(payload))
            return 1
        if planned.save_milestone and planned.index != last:
            record["milestone_id"] = _save(run, planned.index, kind="milestone")

    # Only a refresh run writes the green; a lane run is judged on its
    # branch and must not move the manifest's known-good state.
    if args.refresh:
        green = _save(run, last, kind="green")
        if green is None:
            run.store.drop_working(run.working)
            payload = _run_payload(run, verdict="green_not_saved", green=None,
                                   **common)
            printer(payload, json_output=args.json, human=_run_human(payload))
            return 1
    else:
        green = None
        with run.database.transaction() as connection:
            _complete(run, connection, green=None)
    receipt, _written = write_receipt(
        run.database._connection, run.state_dir, run.run_id
    )
    # A refresh made the old green stale; prune what can no longer match.
    # A lane run drops only rejects and over-budget milestones.
    with _flock(_store_lock(run.state_dir, run.store), blocking=True):
        plan_after = _retention(
            run.loaded,
            run.chain,
            run.store,
            run.store.list(),
            protected=_protected(run.database._connection, run.name),
            new_size_bytes=None,
            yellow_disk_gib=run.yellow_disk_gib,
            lane=not args.refresh,
        )
        run.dropped.extend(_apply_drops(run.database, run.store, plan_after.drops))
    run.store.drop_working(run.working)
    payload = _run_payload(run, verdict="pass", green=green, receipt=str(receipt),
                           **common)
    printer(payload, json_output=args.json, human=_run_human(payload))
    return 0


def rehearse_run(
    args: argparse.Namespace,
    *,
    state_dir: Path,
    load_settings: Callable[[], Any],
    optional_settings: Callable[[], Any],
    permits_factory: Callable[[Any], Any],
    session_id: str,
    printer: Printer,
) -> int:
    """``tools rehearse run``: execute the plan, resuming by default."""

    project_key: str | None = args.project
    settings = optional_settings()
    try:
        manifest_path, checkout, project_key = _resolve(args, load_settings)
        if args.refresh and not args.clean:
            _require_integration_head(checkout, _integration_ref(args, settings))
        loaded = load_manifest(manifest_path)
        store = open_store(loaded)
        chain = _chain(loaded, checkout, store)
        dirty = _is_dirty(checkout)
    except RehearsalRefused as error:
        return _refuse(error, args, project_key, printer)
    database, problem = _open_state(state_dir / "state.db")
    if database is None:
        print(problem, file=sys.stderr)
        return 1
    try:
        # One refresh per manifest at a time, whatever issue id it names:
        # the last green committed stales the other's.
        lock = _lock_path(
            state_dir,
            loaded.manifest.name,
            "refresh" if args.refresh else f"issue:{args.issue_id}",
        )
        with _flock(lock, blocking=False) as held:
            if not held:
                return _refuse(
                    RehearsalRefused(
                        "rehearsal_run_in_progress",
                        f"a rehearsal of {args.issue_id} ({loaded.manifest.name}) "
                        "is running",
                    ),
                    args,
                    project_key,
                    printer,
                )
            run = _Run(
                args=args,
                state_dir=state_dir,
                database=database,
                store=store,
                loaded=loaded,
                chain=chain,
                checkout=checkout,
                head_sha=_head_sha(checkout),
                project_key=project_key,
                run_id=_new_run_id(),
                session_id=session_id,
                permits_factory=lambda: permits_factory(settings),
                yellow_disk_gib=_yellow_disk_gib(settings),
                dirty=dirty,
            )
            try:
                return _run_locked(run, printer)
            except milestone_store.MilestoneStoreRefused as error:
                return _refuse(error, args, project_key, printer)
    finally:
        database.close()


def _run_locked(run: _Run, printer: Printer) -> int:
    args = run.args
    if args.clean:
        _abandon_dead_runs(run)
        _drop_old_lanes(run)
        payload = {"issue_id": args.issue_id, "manifest": run.name, "cleaned": True}
        printer(payload, json_output=args.json, human=f"{args.issue_id}: cleaned")
        return 0
    _abandon_dead_runs(run)
    with _flock(_store_lock(run.state_dir, run.store), blocking=True):
        reconcile(run.database, run.store, run.loaded, write=True)
    refused = _refresh_base(run)
    if refused is not None:
        return _refuse(refused, args, run.project_key, printer)
    milestones = (
        ()
        if args.no_resume
        else read_milestones(run.database._connection, run.name)
    )
    plan = plan_resume(run.loaded.manifest, run.chain, milestones)
    if plan.verdict == "green_current":
        assert plan.resume_from is not None
        if run.private_base:
            run.store.drop_working(run.store.new_working(run_id=run.run_id))
        run.resumed_from = plan.resume_from
        run.run_id = ""
        return _report_green_current(run, plan, printer, replanned=False)
    _drop_old_lanes(run)
    return _execute(run, plan, printer)


def _report_green_current(
    run: _Run, plan: RehearsalPlan, printer: Printer, *, replanned: bool
) -> int:
    """Report a plan whose green already matches, with the green's receipt.
    A receipt lost to a crash after the green's commit is rewritten
    byte-identical; an existing one is untouched."""

    assert plan.resume_from is not None
    receipt = None
    green_run = run.database.execute(
        "SELECT run_id FROM rehearsal_milestones WHERE milestone_id = ?",
        (plan.resume_from.milestone_id,),
    ).fetchone()
    if green_run is not None and green_run[0] is not None:
        state = run.database.execute(
            "SELECT state FROM rehearsal_runs WHERE run_id = ?", (green_run[0],)
        ).fetchone()
        if state is not None and state[0] == "succeeded":
            path, _ = write_receipt(
                run.database._connection, run.state_dir, str(green_run[0])
            )
            receipt = str(path)
    payload = _run_payload(
        run,
        run_id=run.run_id or None,
        verdict="green_current",
        plan_verdict=plan.verdict,
        replanned=replanned,
        tails={},
        estimated_seconds=0,
        receipt=receipt,
    )
    printer(payload, json_output=run.args.json, human=_run_human(payload))
    return 0


# -- status ------------------------------------------------------------------------


def _row_dicts(cursor: sqlite3.Cursor) -> list[dict[str, Any]]:
    columns = [item[0] for item in cursor.description]
    return [dict(zip(columns, tuple(row), strict=True)) for row in cursor.fetchall()]


def rehearse_status(
    args: argparse.Namespace,
    *,
    state_dir: Path,
    load_settings: Callable[[], Any],
    printer: Printer,
) -> int:
    """``tools rehearse status``: the issue's runs, last receipt and the
    manifest's green. Read-only: the state database is opened
    ``mode=ro`` and nothing is created."""

    project_key: str | None = args.project
    try:
        manifest_path, checkout, project_key = _resolve(args, load_settings)
        loaded = load_manifest(manifest_path)
    except RehearsalRefused as error:
        return _refuse(error, args, project_key, printer)
    state_db = state_dir / "state.db"
    if not state_db.exists():
        print(f"no state database at {state_db}", file=sys.stderr)
        return 1
    connection = sqlite3.connect(f"file:{state_db}?mode=ro", uri=True)
    try:
        if not ledger_present(connection):
            print(
                f"refusing: {state_db} has no rehearsal ledger (migration "
                "0143); run the ACTIVE launcher",
                file=sys.stderr,
            )
            return 1
        runs = _row_dicts(
            connection.execute(
                f"SELECT {', '.join(_RUN_COLUMNS)} FROM rehearsal_runs WHERE "
                "manifest_name = ? AND issue_id IS ? ORDER BY started_at DESC, "
                "run_id DESC",
                (loaded.manifest.name, args.issue_id),
            )
        )
        greens = [
            row.as_dict()
            for row in read_milestones(connection, loaded.manifest.name)
            if row.kind == "green" and row.state == "ready"
        ]
    finally:
        connection.close()
    last = runs[0] if runs else None
    receipt = None
    lane = None
    if last is not None:
        receipt = read_receipt(
            state_dir, receipt_path(state_dir, args.issue_id, str(last["run_id"]))
        )
        store = open_store(loaded)
        root = _store_root(store)
        if root is not None and last["state"] in ("failed", "abandoned"):
            path = root / f"lane_{last['run_id']}" / "state.db"
            lane = str(path) if path.exists() else None
    payload = {
        "issue_id": args.issue_id,
        "project_key": project_key,
        "manifest": {"name": loaded.manifest.name, "path": str(loaded.path)},
        "checkout": str(checkout),
        "head_sha": _head_sha(checkout),
        "last_run": last,
        "runs": runs,
        "receipt": receipt,
        "green": greens[0] if greens else None,
        "working": lane,
    }
    if last is None:
        human = f"{args.issue_id}: no rehearsal runs for {loaded.manifest.name}"
    else:
        human = (
            f"{args.issue_id}: last run {last['run_id']} {last['state']} "
            f"({last['verdict'] or '-'}) at {last['head_sha'] or '-'}"
        )
        if receipt is not None and receipt["exists"]:
            human += f"\n  receipt: {receipt['path']} (valid={receipt['valid']})"
        if lane is not None:
            human += f"\n  working copy kept: {lane}"
    if payload["green"] is not None:
        human += f"\n  green: {payload['green']['milestone_id']}"
    printer(payload, json_output=args.json, human=human)
    return 0


# -- milestones list / prune --------------------------------------------------------


def _manifest_targets(
    args: argparse.Namespace,
    load_settings: Callable[[], Any],
    *,
    every: bool,
) -> list[_Target]:
    """A target for ``--manifest``, ``--project`` or (``every``) each
    project with a rehearsal manifest. A project target without
    ``--checkout`` is keyed against its integration head."""

    checkout: Path | None = getattr(args, "checkout", None)
    if args.manifest is not None:
        return [
            (
                args.manifest,
                args.project,
                None if checkout is None else checkout.expanduser(),
                None,
            )
        ]
    settings = load_settings()
    if args.project is not None:
        project = settings.projects.get(args.project)
        if project is None or project.rehearsal is None:
            raise RehearsalRefused(
                "rehearsal_manifest_missing",
                f"project {args.project} has no rehearsal.manifest",
            )
        projects = [project]
    elif every:
        projects = [
            project
            for project in settings.projects.values()
            if project.rehearsal is not None
        ]
    else:
        raise RehearsalRefused(
            "rehearsal_manifest_missing",
            "name a --manifest or a --project"
            + (" (or --all)" if "all" in vars(args) else ""),
        )
    return [
        (
            project.rehearsal.manifest,
            project.project_key,
            (checkout or Path(project.repo_path)).expanduser(),
            None if checkout is not None else f"origin/{project.integration_branch}",
        )
        for project in projects
    ]


@contextmanager
def _keying_tree(checkout: Path | None, ref: str | None) -> Iterator[Path]:
    """The tree a target's milestones are keyed against: ``checkout``, or
    ``ref`` (the integration head) exported read-only from the repository
    at ``checkout`` into a temporary directory. Never touches a worktree."""

    if checkout is None or not checkout.is_dir():
        raise RehearsalRefused(
            "rehearsal_checkout_missing",
            "no checkout to key the milestones against; pass --checkout",
        )
    if ref is None:
        yield checkout.resolve()
        return
    sha = _rev_parse(checkout, ref)
    if sha is None:
        raise RehearsalRefused(
            "rehearsal_checkout_missing",
            f"{ref} does not resolve in {checkout}; fetch it or pass --checkout",
        )
    with tempfile.TemporaryDirectory(prefix="rehearse-key-") as scratch:
        tree = Path(scratch) / "tree"
        tree.mkdir()
        _export_tree(checkout, sha, tree, label=ref)
        yield tree


def _export_tree(checkout: Path, sha: str, tree: Path, *, label: str) -> None:
    """Stream ``git archive`` of ``sha`` straight into ``tree`` (never held
    in memory), killing git after ``ARCHIVE_TIMEOUT_SECONDS``."""

    process = subprocess.Popen(
        ["git", "-C", str(checkout), "archive", "--format=tar", sha],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    )
    timer = threading.Timer(ARCHIVE_TIMEOUT_SECONDS, process.kill)
    timer.start()
    try:
        assert process.stdout is not None
        with tarfile.open(fileobj=process.stdout, mode="r|") as tar:
            tar.extractall(tree, filter="data")
        failed = process.wait() != 0
    except (tarfile.TarError, OSError):
        process.kill()
        process.wait()
        failed = True
    finally:
        timer.cancel()
    if failed:
        raise RehearsalRefused(
            "rehearsal_checkout_missing",
            f"cannot export {label} ({sha}) from {checkout}",
        )


def _milestone_listing(
    loaded: LoadedManifest,
    store: Store,
    ledger: Sequence[MilestoneRow],
) -> list[dict[str, Any]]:
    by_id = {row.milestone_id: row for row in ledger}
    listed: list[dict[str, Any]] = []
    for meta in store.list():
        if meta.state == "ready" and meta.manifest != loaded.manifest.name:
            continue
        row = by_id.get(meta.milestone_id)
        listed.append(
            {
                "milestone_id": meta.milestone_id,
                "phase_index": meta.phase_index,
                "phase_name": meta.phase_name,
                "store_state": meta.state,
                "ledger_state": None if row is None else row.state,
                "kind": None if row is None else row.kind,
                "size_bytes": meta.size_bytes,
                "head_sha": meta.head_sha or None,
                "created_at": meta.created_at or None,
            }
        )
    return listed


def milestones_list(
    args: argparse.Namespace,
    *,
    state_dir: Path,
    load_settings: Callable[[], Any],
    printer: Printer,
) -> int:
    """``tools rehearse milestones list``: reconcile, then list. Never
    drops."""

    try:
        targets = [
            (load_manifest(path), project_key)
            for path, project_key, _, _ in _manifest_targets(
                args, load_settings, every=False
            )
        ]
        stores = [open_store(loaded) for loaded, _ in targets]
    except RehearsalRefused as error:
        return _refuse(error, args, args.project, printer)
    database, problem = _open_state(state_dir / "state.db")
    if database is None:
        print(problem, file=sys.stderr)
        return 1
    manifests: list[dict[str, Any]] = []
    try:
        for (loaded, project_key), store in zip(targets, stores, strict=True):
            with _flock(_store_lock(state_dir, store), blocking=True):
                result = reconcile(database, store, loaded, write=True)
            ledger = read_milestones(database._connection, loaded.manifest.name)
            manifests.append(
                {
                    "manifest": loaded.manifest.name,
                    "project_key": project_key,
                    "reconciled": {"recorded": result.recorded, "gone": result.gone},
                    "milestones": _milestone_listing(loaded, store, ledger),
                    "usage_bytes": store.usage_bytes(),
                }
            )
    except milestone_store.MilestoneStoreRefused as error:
        return _refuse(error, args, args.project, printer)
    finally:
        database.close()
    lines: list[str] = []
    for item in manifests:
        lines.append(
            f"{item['manifest']}: {len(item['milestones'])} milestone(s), "
            f"{item['usage_bytes']} bytes"
        )
        lines.extend(
            f"  {entry['milestone_id']} {entry['phase_name'] or '-'} "
            f"{entry['store_state']}/{entry['ledger_state'] or '-'}"
            for entry in item["milestones"]
        )
    printer({"manifests": manifests}, json_output=args.json, human="\n".join(lines))
    return 0


def milestones_prune(
    args: argparse.Namespace,
    *,
    state_dir: Path,
    load_settings: Callable[[], Any],
    optional_settings: Callable[[], Any],
    printer: Printer,
) -> int:
    """``tools rehearse milestones prune``: drop rejects, stale and
    over-budget milestones (never the green, the base or a milestone a
    running run resumed from), mark a dead process's ``running`` rows
    ``abandoned`` (their issue lock is free) and drop the working copies
    failed or abandoned runs kept. ``--dry-run`` writes nothing."""

    if args.all and args.checkout is not None:
        print(
            "usage error: --all keys each project against its own "
            "origin/<integration_branch>; --checkout names one tree",
            file=sys.stderr,
        )
        return 2
    try:
        targets = _manifest_targets(args, load_settings, every=args.all)
    except RehearsalRefused as error:
        return _refuse(error, args, args.project, printer)
    state_db = state_dir / "state.db"
    database: Database | None = None
    if args.dry_run:
        if not state_db.exists():
            print(f"no state database at {state_db}", file=sys.stderr)
            return 1
        connection = sqlite3.connect(f"file:{state_db}?mode=ro", uri=True)
    else:
        database, problem = _open_state(state_db)
        if database is None:
            print(problem, file=sys.stderr)
            return 1
        connection = database._connection
    yellow = _yellow_disk_gib(optional_settings())
    manifests: list[dict[str, Any]] = []
    try:
        if not ledger_present(connection):
            print(
                f"refusing: {state_db} has no rehearsal ledger (migration "
                "0143); run the ACTIVE launcher",
                file=sys.stderr,
            )
            return 1
        # A refusal is one manifest's: the others are still pruned.
        for target in targets:
            # Until the manifest loads, its path names it.
            name = str(target[0])
            try:
                loaded = load_manifest(target[0])
                name = loaded.manifest.name
                manifests.append(
                    _prune_one(
                        args, state_dir, database, connection, loaded, target, yellow
                    )
                )
            except (RehearsalRefused, milestone_store.MilestoneStoreRefused) as error:
                manifests.append(
                    {
                        "manifest": name,
                        "project_key": target[1],
                        "refused": error.code,
                        "detail": error.detail,
                        "refusal": refusals.refusal_payload(
                            error.code, issue="<issue>", project=target[1]
                        ),
                    }
                )
    finally:
        if database is not None:
            database.close()
        else:
            connection.close()
    verb = "would drop" if args.dry_run else "dropped"
    human = "\n".join(
        f"{item['manifest']}: refused {item['refused']}: {item['detail']}"
        if "refused" in item
        else f"{item['manifest']}: {verb} "
        f"{len(item['would_drop' if args.dry_run else 'dropped'])}, "
        f"kept {len(item['kept'])}"
        for item in manifests
    )
    printer({"manifests": manifests}, json_output=args.json, human=human)
    return 1 if any("refused" in item for item in manifests) else 0


def _prune_one(
    args: argparse.Namespace,
    state_dir: Path,
    database: Database | None,
    connection: sqlite3.Connection,
    loaded: LoadedManifest,
    target: _Target,
    yellow: float | None,
) -> dict[str, Any]:
    _path, project_key, checkout, ref = target
    name = loaded.manifest.name
    store = open_store(loaded)
    with _keying_tree(checkout, ref) as tree:
        chain = _chain(loaded, tree, store)
        current_base = _live_base(loaded, store, tree)
    # Before retention, so a dead run no longer pins its resume point.
    abandoned = _abandon_unlocked_runs(
        state_dir, database, connection, name, write=database is not None
    )
    with _flock(_store_lock(state_dir, store), blocking=True):
        if database is not None:
            reconcile(database, store, loaded, write=True)
        plan = _retention(
            loaded,
            chain,
            store,
            store.list(),
            protected=_protected(connection, name),
            new_size_bytes=None,
            yellow_disk_gib=yellow,
        )
        if database is None:
            dropped = [_drop_payload(drop) for drop in plan.drops]
        else:
            dropped = _apply_drops(database, store, plan.drops)
            if dropped:
                with database.transaction() as tx:
                    _journal(
                        database,
                        tx,
                        EventInput(
                            event_type="rehearsal.milestones_pruned",
                            aggregate_type="rehearsal_manifest",
                            aggregate_id=name,
                            payload={"manifest": name, "dropped": dropped},
                            actor="rehearse",
                        ),
                    )
        # After the drops, so a capture only they referenced goes too.
        bases: list[str] = []
        if isinstance(store, milestone_store.SqliteFileStore):
            bases = _drop_unreferenced_bases(
                connection, store, current_base, write=database is not None
            )
    lanes = _drop_kept_lanes(connection, store, name, write=database is not None)
    dry = bool(args.dry_run)
    return {
        "manifest": name,
        "project_key": project_key,
        "keyed_against": ref or str(tree),
        "dry_run": dry,
        ("would_drop" if dry else "dropped"): dropped,
        ("would_drop_bases" if dry else "dropped_bases"): bases,
        ("would_abandon" if dry else "abandoned"): abandoned,
        ("would_drop_working" if dry else "dropped_working"): lanes,
        "kept": [meta.milestone_id for meta in plan.kept],
    }


def _abandon_unlocked_runs(
    state_dir: Path,
    database: Database | None,
    connection: sqlite3.Connection,
    manifest_name: str,
    *,
    write: bool,
) -> list[str]:
    """``running`` rows of ``manifest_name`` whose issue lock is free: the
    process that owned them died, so nothing will ever finish them. Each
    issue's rows are re-read and marked ``abandoned`` while its lock is
    held, so a run starting meanwhile is never touched. ``write=False``
    only names them (the lock is still probed, never held past it)."""

    issues = [
        row[0]
        for row in connection.execute(
            "SELECT DISTINCT issue_id FROM rehearsal_runs WHERE manifest_name = ? "
            "AND state = 'running' ORDER BY issue_id",
            (manifest_name,),
        )
    ]
    abandoned: list[str] = []
    for issue_id in issues:
        lock = _lock_path(state_dir, manifest_name, f"issue:{issue_id}")
        with _flock(lock, blocking=False) as held:
            if not held:
                continue
            ids = [
                str(row[0])
                for row in connection.execute(
                    "SELECT run_id FROM rehearsal_runs WHERE manifest_name = ? "
                    "AND issue_id IS ? AND state = 'running' "
                    "ORDER BY started_at, run_id",
                    (manifest_name, issue_id),
                )
            ]
            if write and ids:
                assert database is not None
                _mark_abandoned(database, ids, recovered_by="prune")
            abandoned.extend(ids)
    return abandoned


def _drop_kept_lanes(
    connection: sqlite3.Connection, store: Store, manifest_name: str, *, write: bool
) -> list[str]:
    """Run ids of failed or abandoned runs whose working copy is still in
    the store; ``write`` drops them."""

    if not isinstance(store, milestone_store.SqliteFileStore):
        return []
    kept: list[str] = []
    for row in connection.execute(
        "SELECT run_id FROM rehearsal_runs WHERE manifest_name = ? AND state IN "
        "('failed', 'abandoned') ORDER BY started_at, run_id",
        (manifest_name,),
    ).fetchall():
        handle = store.new_working(run_id=str(row[0]))
        if handle.path is None or not handle.path.parent.exists():
            continue
        if write:
            store.drop_working(handle)
        kept.append(str(row[0]))
    return kept

