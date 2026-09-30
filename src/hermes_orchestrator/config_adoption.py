"""Journaled, reversible adoption of live configuration onto an activated
runtime (INFRA-276).

An activated runtime is an immutable artifact at an exact commit
(:mod:`hermes_orchestrator.activation`), but the supervised daemon loads
its configuration from ``--repo-root`` -- an external, mutable "live
config repository" that the activated artifact never wrote to. Code
activation and live configuration can therefore silently diverge: the
artifact's own committed ``config/`` (the merged, reviewed intent) is
never what the running daemon actually reads.

:class:`ConfigAdopter` closes that gap with exactly one supported,
reversible transition: copy an explicit allowlist of files from the
active activation's own checkout onto the live config repository, then
prove -- from the supervised process's OWN durable read-back, never from
the adopter's view of the filesystem -- that the restarted daemon
actually loaded them, with every other file under the target's
``config/`` untouched byte-for-byte. It mirrors
:class:`~hermes_orchestrator.activation.ActivationApplier`'s journaled
shape: intent is durable before any mutation, every boundary is
journaled and evented, and a startup that never proves out (or proves a
stale read-back) triggers the same kind of proven rollback -- anything
the protocol cannot prove is ``ambiguous`` and fails closed.

Sol correction 9c58ced3 hardens the protocol with three properties a
single-process, single-attempt design cannot provide on its own:

* **Single-writer claim** (:meth:`ConfigAdopter._acquire_claim`) -- a
  durable, CAS-acquired lease on the normalized ``target_root``, held
  through every journal transition of the adoption that owns it and
  released only at a terminal one (``verified``, ``rolled_back``,
  ``ambiguous``, ``refused``). A concurrent adopter against the same
  target refuses with :data:`REASON_TARGET_CLAIMED`; a claim whose
  owner is provably gone (lease expired, or its pid is dead on the
  same host) is recovered rather than left stuck forever.
* **Revalidation under the claim** -- immediately before the backup is
  written (and again on the backup bytes themselves), the target is
  re-hashed and required to still match the journaled plan exactly;
  any divergence (a concurrent edit, a second writer that slipped in
  before the claim existed) refuses with :data:`REASON_TARGET_DIVERGED`
  and mutates nothing.
* **Crash recovery** (:meth:`ConfigAdopter.recover`) -- every
  nonterminal row (``intended``, ``validated``, ``applied``,
  ``restarted``) is idempotently settled from durable journal plus
  backup evidence: rows that provably never touched the target are
  refused; rows that may have are restored from the backup and proven
  exactly like a live rollback. **The supervised daemon's own startup
  path must NEVER call this** -- recovery restarts the supervised
  fleet, and calling it from inside that same fleet's own startup
  would restart the caller mid-protocol. It belongs only at an
  external recovery boundary: the ``config-adopt --recover`` CLI
  command, or the ``reconcile`` command -- both run it, from durable
  target/state identity alone, BEFORE ``load_settings`` is ever called
  (see ``cli.py``'s ``_recover_config_adoptions_early``).

A rollback or recovery proof is held to exactly the same bar as an
apply proof: the read-back's ``repo_root`` must name this exact
``target_root`` (never just byte-identical config, which a
misconfigured ``--repo-root`` could satisfy by coincidence), and a
missing or malformed ``effective_config`` is ``ambiguous`` -- never a
silently accepted ``rolled_back``.

Sol correction e8ea916c closes three gaps a second review found in the
above:

* **Execution, not adoption, is the unit of ownership**
  (:attr:`ConfigAdopter.execution_id`) -- a fresh uuid per
  :class:`ConfigAdopter` instance run. The single-writer claim refuses
  every OTHER execution, including one recovering the SAME
  ``adoption_id`` a still-live execution is applying; only an expired
  lease or a dead owner on this host may be taken over. Every journal
  transition is fenced on this claim (:meth:`ConfigAdopter._journal`
  refuses to write once the claim is lost, rather than silently
  stamping a row it no longer owns), and every file replace/restore
  re-checks the fence immediately beforehand. Recovery eligibility is
  decided ATOMICALLY under the claim (:meth:`ConfigAdopter._recover_one`
  re-reads the row's current state on the same connection that just
  acquired the claim) and :meth:`ConfigAdopter.adopt` re-checks for any
  OTHER nonterminal row right after acquiring its own claim, closing
  the plan-to-claim race where a dead writer's unsettled row could
  otherwise be overwritten by a fresh adoption that took over its
  stale claim.
* **Recovery never waits on a validated live target** -- the CLI's
  ``config-adopt --recover`` and ``reconcile`` boundaries (``cli.py``)
  run recovery from durable target/state identity alone, entirely
  BEFORE ``load_settings`` is ever called against the (possibly
  partially adopted, possibly invalid) live target.
* **Pre-mutation revalidation covers the COMPLETE current inventory**
  (:meth:`ConfigAdopter._verify_complete_inventory`), not just
  previously known paths -- a file created under the target's
  ``config/`` after planning (a new local override, a new
  ``providers.yaml``/``profiles.yaml``) is exactly as much a divergence
  as a changed or deleted one, and refuses closed before any backup or
  replacement.

Review correction 7d428819 closes the one gap the fence above left
open: fencing the ownership CHECK immediately before a file effect
still left the check and the effect as two separate steps, so an
execution suspended between them could pass the check, lose its lease
to recovery, and resume to mutate a file recovery had already
restored or removed. :meth:`ConfigAdopter._effect_under_claim` makes
the check and the effect ONE critical section: both the ownership
SELECT and the filesystem mutation run inside the SAME
``BEGIN IMMEDIATE`` transaction on the claims table that
:meth:`_acquire_claim` also uses, so a concurrent takeover cannot even
read the claims row until this transaction commits or rolls back.
Every path replacement (:meth:`_apply_files`), every restore and
unlink (:meth:`_restore_files`, used by both a live rollback and
:meth:`recover`), goes through it; there is no other, unlocked
ownership read for these effects.
"""

from __future__ import annotations

import json
import os
import shutil
import socket
import sqlite3
import stat
import subprocess
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path, PurePosixPath
from typing import TypeVar

from hermes_orchestrator.activation import RuntimeActivator
from hermes_orchestrator.config import (
    Settings,
    config_content_hash,
    config_file_hashes,
    effective_config_snapshot,
    load_settings,
)
from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventInput, EventStore
from hermes_orchestrator.profiles import ProfileRegistry
from hermes_orchestrator.provider_routes import ProviderRoutes

VERIFY_TIMEOUT_SECONDS = 60.0
POLL_SECONDS = 1.0

# -- typed refusal/failure reasons (Sol correction 9c58ced3) ---------------
REASON_TARGET_CLAIMED = "TARGET_CLAIMED"
REASON_TARGET_DIVERGED = "TARGET_DIVERGED"
REASON_INTERRUPTED_BEFORE_MUTATION = "INTERRUPTED_BEFORE_MUTATION"
REASON_RECOVERY_REQUIRED = "RECOVERY_REQUIRED"

_NONTERMINAL_STATES = ("intended", "validated", "applied", "restarted")
_TERMINAL_STATES = ("verified", "rolled_back", "ambiguous", "refused")

_T = TypeVar("_T")


class ConfigAdoptionRefused(RuntimeError):
    """Refused before any target mutation; the target files are untouched.

    ``reason`` -- when given -- is one of the module-level ``REASON_*``
    constants, letting a caller branch on WHY without parsing the
    human-readable message.
    """

    def __init__(self, message: str, *, reason: str | None = None) -> None:
        super().__init__(message)
        self.reason = reason


class ConfigAdoptionFailed(RuntimeError):
    """After mutation: the rollback could not be proven, or is ambiguous."""


def _pid_alive(pid: int) -> bool:
    """Best-effort liveness check for a pid on THIS host.

    ``os.kill(pid, 0)`` sends no signal; it only probes whether the
    pid is a process we could signal. ``PermissionError`` still proves
    existence (owned by someone else); any other failure to prove
    liveness is treated as dead -- the safe direction for a lease
    that, left un-recovered, would deadlock every future adoption.
    """

    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def _parse_iso(value: str) -> datetime:
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed


#: INFRA-618 (critique finding 2): ``config/`` subtrees the harness
#: reads LIVE at use time and the daemon never loads --
#: ``operator_memory.MEMORY_ROOT`` (written by ``memory write`` at any
#: moment) and ``seat_packages.CHECKLIST_ROOT`` (appended by the
#: Reviewer). They are left out of the adoption inventory and the
#: preserved hashes, so a write there between apply and read-back is
#: neither divergence nor a failed proof. A path under them that an
#: adoption names EXPLICITLY is still hashed and verified like any other.
LIVE_READ_CONFIG_PREFIXES: tuple[str, ...] = (
    "config/memory/",
    "config/review-checklists/",
)


def _is_live_read(path: str) -> bool:
    return path.startswith(LIVE_READ_CONFIG_PREFIXES)


def _without_live_read(hashes: Mapping[str, str]) -> dict[str, str]:
    return {path: value for path, value in hashes.items() if not _is_live_read(path)}


def _merge_inventory(
    before_hashes: Mapping[str, str | None], preserved_hashes: Mapping[str, str]
) -> dict[str, str]:
    """The COMPLETE config/ inventory a plan was validated against:
    every preserved path plus every adopted path that already existed
    (Sol correction e8ea916c, packet 3)."""

    return {
        **preserved_hashes,
        **{path: value for path, value in before_hashes.items() if value is not None},
    }


@dataclass(frozen=True, slots=True)
class ConfigAdoptionPlan:
    """The pure, read-only result of validating one proposed adoption."""

    source_root: str
    source_sha: str
    generation: int
    target_root: str
    paths: tuple[str, ...]
    before_hashes: dict[str, str | None]
    after_hashes: dict[str, str]
    preserved_hashes: dict[str, str]
    changed: tuple[str, ...]
    expected_policy: dict[str, object]
    expected_topology: dict[str, object]
    # Sol correction e8ea916c, packet 3: the COMPLETE current config/
    # inventory at plan time (every regular file's hash, adopted paths
    # included) -- exactly ``{**preserved_hashes, **{p: h for p, h in
    # before_hashes.items() if h is not None}}``, kept as its own field
    # so the pre-mutation and recovery revalidation checks compare
    # against the whole tree, not just previously known paths.
    before_inventory: dict[str, str]


@dataclass(frozen=True, slots=True)
class ConfigAdoptionReport:
    """The proven outcome of one configuration adoption."""

    adoption_id: str
    state: str
    generation: int
    source_sha: str
    paths: tuple[str, ...]
    before_hashes: dict[str, str | None]
    after_hashes: dict[str, str]
    verified_pid: int | None
    read_back: dict[str, object] | None
    reason: str | None
    backup_hashes: dict[str, str] = field(default_factory=dict)
    claim_owner: str | None = None


class ConfigAdopter:
    """Plan and apply one journaled configuration adoption.

    ``target_root`` is the live, mutable configuration repository the
    supervised daemon actually reads (``--repo-root``); the source is
    always the CURRENTLY active activation's own checkout -- the
    immutable, proven artifact -- never an arbitrary path. Every mutation
    is preceded by a durable journal row and followed by a proof from
    the restarted process's own startup event; a proof that never lands,
    or lands stale, is rolled back the same way
    :class:`~hermes_orchestrator.activation.ActivationApplier` rolls
    back a failed apply.
    """

    def __init__(
        self,
        activator: RuntimeActivator,
        database: Database,
        *,
        target_root: Path,
        state_dir: Path,
        kickstart: Callable[[], Sequence[str] | None],
        load: Callable[[Path, Path | None], Settings] | None = None,
        run: Callable[..., subprocess.CompletedProcess[str]] | None = None,
        ids: Callable[[], str] | None = None,
        now: Callable[[], datetime] | None = None,
        sleep: Callable[[float], None] | None = None,
        verify_timeout_seconds: float = VERIFY_TIMEOUT_SECONDS,
        poll_seconds: float = POLL_SECONDS,
        verify_services: tuple[str, ...] = ("daemon",),
        before_effect: Callable[[str], None] | None = None,
        inside_effect: Callable[[str], None] | None = None,
    ) -> None:
        self._activator = activator
        self._database = database
        self._events = EventStore(database)
        # Sol correction e8ea916c, packet 1: the durable unit of
        # single-writer ownership is THIS execution -- one ConfigAdopter
        # instance's run -- not the adoption_id it happens to be working
        # on at any given moment (a single execution processes several
        # adoption_ids in sequence inside one recover() call).
        self.execution_id = uuid.uuid4().hex
        self._target_root = target_root.expanduser().resolve(strict=False)
        self._state_dir = state_dir
        self._kickstart = kickstart
        self._load = load or load_settings
        self._run = run or subprocess.run
        self._ids = ids or (lambda: uuid.uuid4().hex)
        self._now = now or (lambda: datetime.now(UTC))
        self._sleep = sleep or (lambda seconds: __import__("time").sleep(seconds))
        self._verify_timeout = verify_timeout_seconds
        self._poll = poll_seconds
        self._verify_services = verify_services
        # Review correction 7d428819: test-only hooks around ONE effect's
        # critical section (:meth:`_effect_under_claim`). ``before_effect``
        # fires with the path just BEFORE the effect transaction opens --
        # used to deterministically suspend an execution there, past its
        # own claim's expiry, and let a takeover run to completion.
        # ``inside_effect`` fires INSIDE the transaction, after the
        # ownership check has passed and before the filesystem mutation --
        # used to prove a concurrent takeover attempt blocks on the same
        # database lock until this transaction commits. Never used
        # outside tests.
        self._before_effect = before_effect
        self._inside_effect = inside_effect

    # -- planning (pure) ----------------------------------------------------

    def plan(
        self,
        *,
        runtime_sha: str,
        generation: int | None,
        paths: Sequence[str],
    ) -> ConfigAdoptionPlan:
        """Validate a proposed adoption without touching any file.

        Raises :class:`ConfigAdoptionRefused` with a precise reason for
        every refusal category; never mutates the target, never journals
        anything (the caller -- :meth:`adopt` -- owns the journal).

        Refuses first with :data:`REASON_RECOVERY_REQUIRED` while any
        nonterminal adoption row exists for this target -- crash
        recovery (:meth:`recover`) must settle it before another
        adoption may proceed (Sol correction 9c58ced3, packet 2).
        """

        self._refuse_if_recovery_required()

        current = self._activator.current()
        if current is None:
            raise ConfigAdoptionRefused(
                "no active activation to adopt configuration from"
            )
        if current.git_sha != runtime_sha:
            raise ConfigAdoptionRefused(
                f"runtime_sha {runtime_sha[:12]} does not match the active "
                f"activation's {current.git_sha[:12]}"
            )
        if generation is not None and generation != current.generation:
            raise ConfigAdoptionRefused(
                f"generation {generation} does not match the active "
                f"activation's generation {current.generation}"
            )
        source_root = Path(current.checkout_root)
        if not source_root.is_dir():
            raise ConfigAdoptionRefused(
                f"the active checkout root {source_root} does not exist"
            )
        observed = self._activator.observed_sha(source_root)
        if observed != runtime_sha:
            raise ConfigAdoptionRefused(
                f"the artifact at {source_root} carries observed sha "
                f"{observed!r}, not the ledger's {runtime_sha[:12]}"
            )

        normalized = self._normalize_paths(paths)
        for path in normalized:
            source_path = source_root / path
            if source_path.is_symlink() or not source_path.is_file():
                raise ConfigAdoptionRefused(
                    f"{path} is not a regular file in the source artifact"
                )
            target_path = self._target_root / path
            if target_path.exists() and (
                target_path.is_symlink() or not target_path.is_file()
            ):
                raise ConfigAdoptionRefused(
                    f"{path} exists in the target but is not a regular file"
                )

        before_hashes: dict[str, str | None] = {}
        after_hashes: dict[str, str] = {}
        for path in normalized:
            target_path = self._target_root / path
            before_hashes[path] = (
                config_content_hash(target_path)
                if target_path.is_file()
                else None
            )
            after_hashes[path] = config_content_hash(source_root / path)
        changed = tuple(
            path for path in normalized if before_hashes[path] != after_hashes[path]
        )
        # INFRA-417: dirt is refused only where adoption would REPLACE
        # bytes. A path that already carries the artifact's exact bytes --
        # a hand edit main later caught up with, or the path a previous
        # adoption wrote (adoption never commits in the target, so every
        # adopted path is dirty afterwards) -- has nothing to lose. The
        # same holds for a changed path whose CURRENT bytes are exactly
        # what the latest ``verified`` adoption wrote: that dirt is the
        # adopter's own journaled, backed-up write, not an operator edit.
        # A hand edit on top of an adopted file differs from that hash and
        # is still refused.
        # Critique MAJOR-1: resolved PER PATH, newest verified adoption
        # first -- a path adopted earlier and left out of the latest
        # adoption still carries the adopter's own write, and refusing
        # that is the very defect this change exists to remove.
        last_verified = self._latest_verified_adoption(str(self._target_root))
        own_writes: dict[str, str] = {}
        if last_verified is not None:
            for row in self._verified_adoptions(str(self._target_root)):
                written = json.loads(str(row["after_hashes_json"]))
                for written_path, value in written.items():
                    own_writes.setdefault(str(written_path), str(value))
        changed_set = set(changed)
        for path in normalized:
            if (
                before_hashes[path] is not None
                and before_hashes[path] == own_writes.get(path)
            ):
                continue  # the adopter's own journaled, backed-up write
            if path in changed_set:
                self._refuse_if_dirty(path)
            else:
                # Critique MINOR-1: identical bytes mean nothing can be
                # LOST, but they are no reason to journal as adopted a
                # path the target does not TRACK -- a ``git clean -fd``
                # there deletes it.
                self._refuse_if_dirty(path, untracked_only=True)

        normalized_set = set(normalized)
        preserved_hashes = {
            path: value
            for path, value in config_file_hashes(self._target_root).items()
            if path not in normalized_set and not _is_live_read(path)
        }
        before_inventory = _merge_inventory(before_hashes, preserved_hashes)

        staged_settings = self._validate_merge(normalized, source_root)
        expected = effective_config_snapshot(staged_settings)

        return ConfigAdoptionPlan(
            source_root=str(source_root),
            source_sha=runtime_sha,
            generation=current.generation,
            target_root=str(self._target_root),
            paths=normalized,
            before_hashes=before_hashes,
            after_hashes=after_hashes,
            preserved_hashes=preserved_hashes,
            changed=changed,
            expected_policy=dict(expected["policy"]),
            expected_topology=dict(expected["topology"]),
            before_inventory=before_inventory,
        )

    def _normalize_paths(self, paths: Sequence[str]) -> tuple[str, ...]:
        if not paths:
            raise ConfigAdoptionRefused("no paths given to adopt")
        normalized: set[str] = set()
        for raw in paths:
            if not isinstance(raw, str) or not raw:
                raise ConfigAdoptionRefused(f"invalid path: {raw!r}")
            pure = PurePosixPath(raw)
            if pure.is_absolute():
                raise ConfigAdoptionRefused(f"{raw} must be a relative path")
            parts = pure.parts
            if (
                not parts
                or any(part in ("..", ".") for part in parts)
                or any(not part for part in parts)
            ):
                raise ConfigAdoptionRefused(f"{raw} is not a normalized path")
            candidate = "/".join(parts)
            if candidate != raw:
                raise ConfigAdoptionRefused(f"{raw} is not a normalized path")
            if parts[0] != "config":
                raise ConfigAdoptionRefused(
                    f"{raw} is outside the config/ allowlist"
                )
            if any(".local." in part for part in parts):
                raise ConfigAdoptionRefused(
                    f"{raw} is a local configuration override and cannot "
                    "be adopted"
                )
            normalized.add(candidate)
        return tuple(sorted(normalized))

    def _refuse_if_dirty(self, path: str, *, untracked_only: bool = False) -> None:
        """The target may be dirty everywhere except the adopted paths.

        ``git status --porcelain`` scoped to exactly this path catches
        modified, staged, and untracked (``??``) states in one call; a
        non-zero exit means the target is not even a usable git
        repository, which is refused the same way.

        ``untracked_only`` narrows the refusal to the ``??`` state, for a
        path whose bytes adoption would NOT change (critique MINOR-1).
        """

        result = self._run(
            (
                "git",
                "-C",
                str(self._target_root),
                "status",
                "--porcelain",
                "--untracked-files=all",
                "--",
                path,
            ),
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        if result.returncode != 0:
            raise ConfigAdoptionRefused(
                f"{self._target_root} is not a usable git repository "
                f"(git status exited {result.returncode})"
            )
        porcelain = result.stdout.strip()
        if untracked_only and not porcelain.startswith("??"):
            return
        if porcelain:
            raise ConfigAdoptionRefused(
                f"{path} is dirty in the target configuration repository: "
                f"{porcelain}; commit it there "
                f"(`git -C {self._target_root} add -- {path} && "
                f"git -C {self._target_root} commit -m 'adopted config' "
                f"-- {path}`), then rerun"
            )

    def _validate_merge(
        self, paths: tuple[str, ...], source_root: Path
    ) -> Settings:
        """Prove the MERGED configuration -- target plus the adopted files
        -- loads cleanly before anything real is touched.

        A disposable staging root carries a full copy of the target's
        ``config/`` (or an empty one, when the target has none) with
        each allowlisted path overwritten by the source's bytes, then
        ``load_settings`` and the profile/provider registries run
        against it exactly as the daemon would. Always removed.
        """

        staging_root = self._state_dir / "tmp" / f"config-adopt-{uuid.uuid4().hex}"
        staging_root.mkdir(parents=True, exist_ok=True)
        try:
            target_config = self._target_root / "config"
            staging_config = staging_root / "config"
            if target_config.is_dir():
                shutil.copytree(target_config, staging_config, symlinks=False)
            else:
                staging_config.mkdir(parents=True, exist_ok=True)
            for path in paths:
                dest_path = staging_root / path
                dest_path.parent.mkdir(parents=True, exist_ok=True)
                dest_path.write_bytes((source_root / path).read_bytes())

            try:
                settings = self._load(staging_root, self._state_dir)
            except Exception as error:
                raise ConfigAdoptionRefused(
                    f"the merged configuration failed validation: {error}"
                ) from error
            if settings.topology_error is not None:
                raise ConfigAdoptionRefused(
                    "the merged configuration has an invalid role "
                    f"topology: {settings.topology_error}"
                )
            if settings.standard_mcp_error is not None:
                raise ConfigAdoptionRefused(
                    "the merged configuration has an invalid standard MCP "
                    f"config: {settings.standard_mcp_error}"
                )

            registry: ProfileRegistry | None = None
            profiles_path = staging_config / "profiles.yaml"
            if profiles_path.is_file():
                try:
                    registry = ProfileRegistry.load(profiles_path)
                except Exception as error:
                    raise ConfigAdoptionRefused(
                        "the merged profiles configuration failed "
                        f"validation: {error}"
                    ) from error

            providers_path = staging_config / "providers.yaml"
            if providers_path.is_file():
                if registry is None:
                    raise ConfigAdoptionRefused(
                        "the merged configuration has config/providers.yaml "
                        "but no config/profiles.yaml to validate it against"
                    )
                try:
                    ProviderRoutes.load(providers_path, registry)
                except Exception as error:
                    raise ConfigAdoptionRefused(
                        "the merged providers configuration failed "
                        f"validation: {error}"
                    ) from error
            return settings
        finally:
            shutil.rmtree(staging_root, ignore_errors=True)

    # -- single-writer claim (Sol correction 9c58ced3, packet 1) -------

    def _claim_lifetime_seconds(self) -> float:
        return self._verify_timeout * 4 + 120.0

    def _acquire_claim(
        self,
        adoption_id: str,
        *,
        recheck: Callable[[sqlite3.Connection], _T] | None = None,
    ) -> tuple[str, _T | None]:
        """CAS-acquire the durable single-writer claim on ``target_root``
        for THIS execution (:attr:`execution_id`), inside one
        ``BEGIN IMMEDIATE`` transaction, for the given ``adoption_id``.

        Sol correction e8ea916c, packet 1: ownership is scoped to the
        EXECUTION, never the adoption -- a live, unreleased, unexpired
        claim held by a DIFFERENT execution refuses with
        :data:`REASON_TARGET_CLAIMED`, naming the holder, even when its
        ``adoption_id`` happens to equal this one (a recovery pass
        working the same adoption a still-live writer is applying is
        exactly the case this closes). A claim already owned by THIS
        execution is always refreshed/moved to the new ``adoption_id``
        without any liveness check. A claim whose lease has expired, or
        whose owner process is provably dead on the SAME host (a
        different host's liveness can never be proven from here, so it
        is never treated as dead), is taken over from a different
        execution and journals exactly one
        ``config_adoption.claim_recovered`` event.

        ``recheck``, when given, runs against the SAME connection
        inside the SAME transaction immediately after the claim row is
        written -- so whatever it reads is guaranteed atomic with
        having just become (or remained) the sole claim holder. Returns
        ``(claim_owner, recheck(...) or None)``.
        """

        target_root = str(self._target_root)
        owner_pid = os.getpid()
        owner_host = socket.gethostname()
        now = self._now()
        stamp = now.isoformat()
        expires_at = (
            now + timedelta(seconds=self._claim_lifetime_seconds())
        ).isoformat()
        with self._database.transaction() as connection:
            existing = connection.execute(
                "SELECT adoption_id, execution_id, owner_pid, owner_host, "
                "claimed_at, expires_at, released_at FROM "
                "config_adoption_claims WHERE target_root = ?",
                (target_root,),
            ).fetchone()
            recovered_from: Mapping[str, object] | None = None
            if (
                existing is not None
                and existing["released_at"] is None
                and str(existing["execution_id"]) != self.execution_id
            ):
                existing_expires = _parse_iso(str(existing["expires_at"]))
                expired = existing_expires <= now
                same_host = str(existing["owner_host"]) == owner_host
                dead = same_host and not _pid_alive(int(existing["owner_pid"]))
                if not (expired or dead):
                    raise ConfigAdoptionRefused(
                        f"{REASON_TARGET_CLAIMED}: {target_root} is "
                        f"claimed by adoption {existing['adoption_id']} "
                        f"(execution {existing['execution_id']}, pid "
                        f"{existing['owner_pid']} on "
                        f"{existing['owner_host']}, expires "
                        f"{existing['expires_at']})",
                        reason=REASON_TARGET_CLAIMED,
                    )
                recovered_from = dict(existing)
            if existing is None:
                connection.execute(
                    "INSERT INTO config_adoption_claims("
                    "target_root, adoption_id, execution_id, owner_pid, "
                    "owner_host, claimed_at, expires_at, released_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, NULL)",
                    (
                        target_root,
                        adoption_id,
                        self.execution_id,
                        owner_pid,
                        owner_host,
                        stamp,
                        expires_at,
                    ),
                )
            else:
                connection.execute(
                    "UPDATE config_adoption_claims SET adoption_id = ?, "
                    "execution_id = ?, owner_pid = ?, owner_host = ?, "
                    "claimed_at = ?, expires_at = ?, released_at = NULL "
                    "WHERE target_root = ?",
                    (
                        adoption_id,
                        self.execution_id,
                        owner_pid,
                        owner_host,
                        stamp,
                        expires_at,
                        target_root,
                    ),
                )
            if recovered_from is not None:
                self._events.append(
                    connection,
                    EventInput(
                        event_type="config_adoption.claim_recovered",
                        aggregate_type="config_adoption",
                        aggregate_id=adoption_id,
                        payload={
                            "target_root": target_root,
                            "stale_adoption_id": str(
                                recovered_from["adoption_id"]
                            ),
                            "stale_execution_id": str(
                                recovered_from["execution_id"]
                            ),
                            "stale_owner_pid": recovered_from["owner_pid"],
                            "stale_owner_host": str(
                                recovered_from["owner_host"]
                            ),
                            "stale_expires_at": str(
                                recovered_from["expires_at"]
                            ),
                            "new_adoption_id": adoption_id,
                            "new_execution_id": self.execution_id,
                        },
                    ),
                )
            recheck_result = recheck(connection) if recheck is not None else None
        return f"{owner_pid}@{owner_host}", recheck_result

    def _release_claim(self, adoption_id: str) -> None:
        """Give up THIS execution's claim without journaling any
        transition on ``adoption_id`` -- used when the claim was
        acquired only to discover (atomically, under the claim) that
        proceeding is not safe: the row is already terminal, or another
        nonterminal adoption still needs recovery first (Sol correction
        e8ea916c, packet 1)."""

        stamp = self._now().isoformat()
        with self._database.transaction() as connection:
            connection.execute(
                "UPDATE config_adoption_claims SET released_at = ? "
                "WHERE target_root = ? AND adoption_id = ? "
                "AND execution_id = ? AND released_at IS NULL",
                (stamp, str(self._target_root), adoption_id, self.execution_id),
            )

    def _refuse_if_recovery_required(self) -> None:
        row = self._next_nonterminal_row()
        if row is not None:
            raise ConfigAdoptionRefused(
                f"{REASON_RECOVERY_REQUIRED}: adoption {row['adoption_id']} "
                f"at {row['target_root']} is nonterminal "
                f"({row['state']!r}); run recover() before another "
                "adoption may proceed",
                reason=REASON_RECOVERY_REQUIRED,
            )

    # -- adopt (journaled, reversible) ---------------------------------------

    def adopt(
        self,
        *,
        runtime_sha: str,
        generation: int | None,
        paths: Sequence[str],
    ) -> ConfigAdoptionReport:
        """Adopt the allowlisted files, proving the outcome or rolling back.

        Every state transition is journaled and evented before the next
        step runs; an exception after the files are touched always ends
        in a terminal journal state (``verified``, ``rolled_back``, or
        ``ambiguous``) -- never a silent escape. The durable
        single-writer claim on ``target_root`` is acquired right after
        :meth:`plan` succeeds and held through the terminal journal
        write, whichever it turns out to be.
        """

        adoption_id = self._ids()
        try:
            plan = self.plan(
                runtime_sha=runtime_sha, generation=generation, paths=paths
            )
        except ConfigAdoptionRefused as refusal:
            current = self._activator.current()
            self._journal_refusal(
                adoption_id,
                source_sha=runtime_sha,
                generation=current.generation if current else 0,
                source_root=current.checkout_root if current else "",
                paths=tuple(str(path) for path in paths),
                reason=str(refusal),
            )
            raise

        already = self._already_adopted(plan)
        if already is not None:
            return already

        def _check_no_other_nonterminal(
            connection: sqlite3.Connection,
        ) -> dict[str, object] | None:
            return self._next_nonterminal_row_on(connection, exclude=adoption_id)

        try:
            claim_owner, other_nonterminal = self._acquire_claim(
                adoption_id, recheck=_check_no_other_nonterminal
            )
        except ConfigAdoptionRefused as refusal:
            self._journal_refusal(
                adoption_id,
                source_sha=plan.source_sha,
                generation=plan.generation,
                source_root=plan.source_root,
                paths=plan.paths,
                reason=str(refusal),
            )
            raise

        if other_nonterminal is not None:
            # Sol correction e8ea916c, packet 1: the plan-to-claim race --
            # this execution planned while nothing was nonterminal, but
            # another execution claimed, journaled at least 'applied',
            # and died before its first replace; THIS execution may have
            # just taken over that dead claim above. Discovered
            # ATOMICALLY, in the very transaction that just (re)acquired
            # the claim, so no adoption can ever proceed past this point
            # while an earlier one is still unsettled. Give the claim
            # back up -- the other row's own recovery is what must run
            # next -- and refuse rather than silently overwrite it.
            self._release_claim(adoption_id)
            reason = (
                f"{REASON_RECOVERY_REQUIRED}: adoption "
                f"{other_nonterminal['adoption_id']} at {plan.target_root} "
                f"is nonterminal ({other_nonterminal['state']!r}); run "
                "recover() before another adoption may proceed"
            )
            self._journal_refusal(
                adoption_id,
                source_sha=plan.source_sha,
                generation=plan.generation,
                source_root=plan.source_root,
                paths=plan.paths,
                reason=reason,
            )
            raise ConfigAdoptionRefused(reason, reason=REASON_RECOVERY_REQUIRED)

        self._journal(
            adoption_id, plan, state="intended", insert=True, claim_owner=claim_owner
        )
        self._journal(adoption_id, plan, state="validated")

        try:
            return self._apply_and_verify(adoption_id, plan, claim_owner=claim_owner)
        except (ConfigAdoptionRefused, ConfigAdoptionFailed):
            raise
        except BaseException as error:
            self._journal(
                adoption_id,
                plan,
                state="ambiguous",
                reason=f"unexpected failure after apply: {error}",
            )
            raise ConfigAdoptionFailed(
                "an unexpected failure interrupted the configuration "
                "adoption after files were touched; it is ambiguous"
            ) from error

    def _latest_verified_adoption(self, target_root: str) -> sqlite3.Row | None:
        """The target's latest settled (non-refused) adoption row, when
        that row is ``verified`` -- else ``None``. A later rollback or
        ambiguous outcome means the target no longer provably carries a
        verified adoption's bytes."""

        row = self._database.execute(
            "SELECT * FROM config_adoptions WHERE target_root = ? "
            "AND state != 'refused' ORDER BY created_at DESC, rowid DESC LIMIT 1",
            (target_root,),
        ).fetchone()
        return row if row is not None and row["state"] == "verified" else None

    def _verified_adoptions(self, target_root: str) -> list[sqlite3.Row]:
        """Every ``verified`` adoption of this target, newest first."""

        return list(
            self._database.execute(
                "SELECT after_hashes_json FROM config_adoptions "
                "WHERE target_root = ? AND state = 'verified' "
                "ORDER BY created_at DESC, rowid DESC",
                (target_root,),
            ).fetchall()
        )

    def _already_adopted(
        self, plan: ConfigAdoptionPlan
    ) -> ConfigAdoptionReport | None:
        """INFRA-417: ``--apply`` is idempotent. When nothing would change
        AND the target's latest settled adoption is the ``verified`` one
        of these exact paths and bytes, that adoption is the answer:
        returned as-is, with no new journal row and no fleet restart. A
        first adoption of bytes the target already carries (nothing
        changed, nothing journaled yet) still runs the whole protocol --
        that run is what journals and proves them."""

        if plan.changed:
            return None
        row = self._latest_verified_adoption(plan.target_root)
        if (
            row is None
            or tuple(json.loads(str(row["paths_json"]))) != plan.paths
            or json.loads(str(row["after_hashes_json"])) != plan.after_hashes
        ):
            return None
        read_back = row["read_back_json"]
        backup_hashes = row["backup_hashes_json"]
        return ConfigAdoptionReport(
            adoption_id=str(row["adoption_id"]),
            state="verified",
            generation=int(row["generation"]),
            source_sha=str(row["source_sha"]),
            paths=plan.paths,
            before_hashes=json.loads(str(row["before_hashes_json"])),
            after_hashes=dict(plan.after_hashes),
            verified_pid=None,
            read_back=None if read_back is None else json.loads(str(read_back)),
            reason="already adopted; nothing was changed or restarted",
            backup_hashes=(
                {} if backup_hashes is None else json.loads(str(backup_hashes))
            ),
            claim_owner=row["claim_owner"],
        )

    def _apply_and_verify(
        self, adoption_id: str, plan: ConfigAdoptionPlan, *, claim_owner: str
    ) -> ConfigAdoptionReport:
        # Sol correction 9c58ced3, packet 1 / e8ea916c, packet 3:
        # revalidate the COMPLETE current config/ inventory -- every
        # path, not just previously known ones -- under the claim,
        # immediately before the backup is written or any byte is
        # replaced. A concurrent edit, a newly created file (a local
        # override, a new providers.yaml/profiles.yaml), or a second
        # writer that slipped in before the claim existed is caught
        # HERE, with zero mutation.
        mismatch = self._verify_complete_inventory(plan.before_inventory)
        if mismatch is not None:
            reason = (
                f"{REASON_TARGET_DIVERGED}: the target diverged from the "
                f"journaled plan before any mutation: {mismatch}"
            )
            self._journal(adoption_id, plan, state="refused", reason=reason)
            raise ConfigAdoptionRefused(reason, reason=REASON_TARGET_DIVERGED)

        source_root = Path(plan.source_root)
        backup_dir = self._state_dir / "backups" / f"config-adopt-{adoption_id}"
        self._write_backup(backup_dir, plan)

        backup_hashes, backup_error = self._hash_backup_files_or_reason(
            backup_dir, plan.paths, plan.before_hashes
        )
        if backup_error is not None:
            reason = f"backup verification failed: {backup_error}"
            self._journal(adoption_id, plan, state="refused", reason=reason)
            raise ConfigAdoptionRefused(reason)
        assert backup_hashes is not None

        # Journaled BEFORE any real byte is replaced: a hard kill mid-loop
        # leaves the row 'applied' rather than stranded at 'validated'
        # with silent partial mutation -- exactly the gap recover() closes.
        self._journal(adoption_id, plan, state="applied", backup_hashes=backup_hashes)

        try:
            self._apply_files(adoption_id, plan, source_root)
        except Exception as error:
            return self._rollback(
                adoption_id,
                plan,
                backup_dir,
                reason=f"apply failed: {error}",
                backup_hashes=backup_hashes,
                claim_owner=claim_owner,
            )

        mismatch = self._verify_hashes(
            plan.paths, plan.after_hashes, plan.preserved_hashes
        )
        if mismatch is not None:
            return self._rollback(
                adoption_id,
                plan,
                backup_dir,
                reason=f"apply verification failed: {mismatch}",
                backup_hashes=backup_hashes,
                claim_owner=claim_owner,
            )

        started_at = self._now().isoformat()
        restart_failure: str | None = None
        try:
            self._kickstart()
        except Exception as error:
            restart_failure = f"restart failed: {error}"
        self._journal(adoption_id, plan, state="restarted", reason=restart_failure)

        proof = None
        if restart_failure is None:
            proof = self._await_services(plan.generation, since=started_at)
        if proof is None:
            reason = (
                restart_failure
                or f"generation {plan.generation} never reported healthy"
            )
            return self._rollback(
                adoption_id,
                plan,
                backup_dir,
                reason=reason,
                backup_hashes=backup_hashes,
                claim_owner=claim_owner,
            )

        effective_config = proof.get("effective_config")
        if effective_config is None:
            return self._rollback(
                adoption_id,
                plan,
                backup_dir,
                reason=(
                    f"generation {plan.generation} records no configuration "
                    "read-back"
                ),
                backup_hashes=backup_hashes,
                claim_owner=claim_owner,
            )
        assert isinstance(effective_config, dict)
        mismatch = self._check_read_back(effective_config, plan)
        if mismatch is not None:
            return self._rollback(
                adoption_id,
                plan,
                backup_dir,
                reason=f"read-back verification failed: {mismatch}",
                backup_hashes=backup_hashes,
                claim_owner=claim_owner,
            )

        self._journal(
            adoption_id,
            plan,
            state="verified",
            read_back=effective_config,
            backup_hashes=backup_hashes,
        )
        return ConfigAdoptionReport(
            adoption_id=adoption_id,
            state="verified",
            generation=plan.generation,
            source_sha=plan.source_sha,
            paths=plan.paths,
            before_hashes=plan.before_hashes,
            after_hashes=plan.after_hashes,
            verified_pid=int(proof.get("pid", 0)) or None,
            read_back=effective_config,
            reason=None,
            backup_hashes=dict(backup_hashes),
            claim_owner=claim_owner,
        )

    def _rollback(
        self,
        adoption_id: str,
        plan: ConfigAdoptionPlan,
        backup_dir: Path,
        *,
        reason: str,
        backup_hashes: Mapping[str, str],
        claim_owner: str,
    ) -> ConfigAdoptionReport:
        try:
            self._restore_files(adoption_id, plan, backup_dir)
        except Exception as error:
            self._journal(
                adoption_id,
                plan,
                state="ambiguous",
                reason=f"rollback restore failed: {error}; original: {reason}",
                backup_hashes=backup_hashes,
            )
            raise ConfigAdoptionFailed(
                f"the configuration adoption failed ({reason}) and the "
                f"rollback restore failed: {error}"
            ) from error

        mismatch = self._verify_hashes(
            plan.paths, plan.before_hashes, plan.preserved_hashes
        )
        if mismatch is not None:
            self._journal(
                adoption_id,
                plan,
                state="ambiguous",
                reason=(
                    f"rollback verification failed: {mismatch}; "
                    f"original: {reason}"
                ),
                backup_hashes=backup_hashes,
            )
            raise ConfigAdoptionFailed(
                f"the configuration adoption failed ({reason}) and the "
                f"rollback could not be verified: {mismatch}"
            )

        rollback_started = self._now().isoformat()
        try:
            self._kickstart()
        except Exception as error:
            self._journal(
                adoption_id,
                plan,
                state="ambiguous",
                reason=(
                    f"rollback restart failed: {error}; original: {reason}"
                ),
                backup_hashes=backup_hashes,
            )
            raise ConfigAdoptionFailed(
                f"the configuration adoption failed ({reason}) and the "
                f"rollback restart failed: {error}"
            ) from error

        proof = self._await_services(plan.generation, since=rollback_started)
        if proof is None:
            self._journal(
                adoption_id,
                plan,
                state="ambiguous",
                reason=(
                    "the rolled-back generation never reported healthy; "
                    f"original: {reason}"
                ),
                backup_hashes=backup_hashes,
            )
            raise ConfigAdoptionFailed(
                f"the configuration adoption failed ({reason}) and the "
                "rollback never reported healthy"
            )

        # Sol correction 9c58ced3, packets 3-5: the rollback proof is
        # exactly as mandatory as the apply proof -- missing/malformed
        # effective_config, a repo_root that names some other
        # repository, or hashes that do not match the restored
        # before/preserved state are all equally 'ambiguous', never a
        # successful 'rolled_back'.
        effective_config = proof.get("effective_config")
        proof_mismatch = self._check_rollback_proof(effective_config, plan)
        if proof_mismatch is not None:
            self._journal(
                adoption_id,
                plan,
                state="ambiguous",
                reason=(
                    "rollback read-back did not prove the restored "
                    f"configuration: {proof_mismatch}; original: {reason}"
                ),
                backup_hashes=backup_hashes,
            )
            raise ConfigAdoptionFailed(
                f"the configuration adoption failed ({reason}) and the "
                "rollback read-back did not prove the restored "
                f"configuration: {proof_mismatch}"
            )

        assert isinstance(effective_config, dict)
        self._journal(
            adoption_id,
            plan,
            state="rolled_back",
            reason=reason,
            read_back=effective_config,
            backup_hashes=backup_hashes,
        )
        return ConfigAdoptionReport(
            adoption_id=adoption_id,
            state="rolled_back",
            generation=plan.generation,
            source_sha=plan.source_sha,
            paths=plan.paths,
            before_hashes=plan.before_hashes,
            after_hashes=plan.after_hashes,
            verified_pid=int(proof.get("pid", 0)) or None,
            read_back=effective_config,
            reason=reason,
            backup_hashes=dict(backup_hashes),
            claim_owner=claim_owner,
        )

    # -- crash recovery (Sol correction 9c58ced3, packet 2) -------------

    def recover(self) -> tuple[ConfigAdoptionReport, ...]:
        """Idempotently settle every nonterminal adoption row for this
        adopter's ``target_root``, oldest first, each under the
        single-writer claim (taking over a stale one exactly as
        :meth:`adopt` would).

        **Never call this from the supervised daemon's own startup
        path** -- it restarts the fleet, which would restart the very
        process calling it, mid-protocol. It belongs at an external
        recovery boundary: the ``config-adopt --recover`` CLI command,
        or the ``reconcile`` command.

        A row that never mutated the target becomes ``refused``
        (:data:`REASON_INTERRUPTED_BEFORE_MUTATION`) if it still
        matches the journaled plan, or ``ambiguous`` if it has
        diverged. A row that may have mutated the target is restored
        from its backup and proven exactly like a live rollback:
        ``rolled_back`` on a complete proof, or
        :class:`ConfigAdoptionFailed` (row left ``ambiguous``)
        otherwise -- recovery never returns a nonterminal outcome
        silently. A second call once nothing is left nonterminal
        returns ``()``.
        """

        reports: list[ConfigAdoptionReport] = []
        while True:
            row = self._next_nonterminal_row()
            if row is None:
                return tuple(reports)
            settled = self._recover_one(row)
            if settled is not None:
                reports.append(settled)

    def _next_nonterminal_row(self) -> dict[str, object] | None:
        return self._next_nonterminal_row_on(self._database)

    def _next_nonterminal_row_on(
        self, executor: Database | sqlite3.Connection, *, exclude: str | None = None
    ) -> dict[str, object] | None:
        """The oldest nonterminal row for ``target_root``, read through
        ``executor`` -- either the adopter's own :class:`Database`
        (an ordinary, unlocked read) or a live transaction's
        ``sqlite3.Connection`` (Sol correction e8ea916c, packet 1: so
        :meth:`_acquire_claim`'s ``recheck`` can observe this
        atomically, inside the SAME ``BEGIN IMMEDIATE`` that just
        (re)acquired the claim). ``exclude`` skips one adoption_id --
        used by :meth:`adopt` to look for any OTHER nonterminal row
        before its own has been journaled."""

        if exclude is None:
            row = executor.execute(
                "SELECT * FROM config_adoptions WHERE target_root = ? "
                "AND state IN ('intended', 'validated', 'applied', "
                "'restarted') ORDER BY created_at ASC, rowid ASC LIMIT 1",
                (str(self._target_root),),
            ).fetchone()
        else:
            row = executor.execute(
                "SELECT * FROM config_adoptions WHERE target_root = ? "
                "AND adoption_id != ? AND state IN ('intended', 'validated', "
                "'applied', 'restarted') ORDER BY created_at ASC, rowid ASC "
                "LIMIT 1",
                (str(self._target_root), exclude),
            ).fetchone()
        return dict(row) if row is not None else None

    @staticmethod
    def _plan_from_row(row: Mapping[str, object]) -> ConfigAdoptionPlan:
        before_hashes = json.loads(str(row["before_hashes_json"]))
        # A row journaled before INFRA-618 may still preserve live-read
        # paths; they are dropped here exactly as a new plan drops them.
        preserved_hashes = _without_live_read(
            json.loads(str(row["preserved_hashes_json"]))
        )
        return ConfigAdoptionPlan(
            source_root=str(row["source_root"]),
            source_sha=str(row["source_sha"]),
            generation=int(row["generation"]),  # type: ignore[arg-type]
            target_root=str(row["target_root"]),
            paths=tuple(json.loads(str(row["paths_json"]))),
            before_hashes=before_hashes,
            after_hashes=json.loads(str(row["after_hashes_json"])),
            preserved_hashes=preserved_hashes,
            changed=(),
            expected_policy={},
            expected_topology={},
            before_inventory=_merge_inventory(before_hashes, preserved_hashes),
        )

    def _recover_one(
        self, row: Mapping[str, object]
    ) -> ConfigAdoptionReport | None:
        adoption_id = str(row["adoption_id"])
        plan = self._plan_from_row(row)

        def _reread_state(connection: sqlite3.Connection) -> str | None:
            current = connection.execute(
                "SELECT state FROM config_adoptions WHERE adoption_id = ?",
                (adoption_id,),
            ).fetchone()
            return None if current is None else str(current["state"])

        claim_owner, current_state = self._acquire_claim(
            adoption_id, recheck=_reread_state
        )
        if current_state not in _NONTERMINAL_STATES:
            # Sol correction e8ea916c, packet 1: the row settled --
            # by another execution's recovery, or an earlier iteration
            # of THIS same recover() loop -- strictly between the
            # unlocked lookup above and this claim acquisition. Re-read
            # ATOMICALLY on the very connection that just took the
            # claim, so this can never race a second time: do nothing,
            # give the claim back, and let the caller move on.
            self._release_claim(adoption_id)
            return None
        state = current_state

        if state in ("intended", "validated"):
            # These states are journaled strictly BEFORE the backup is
            # written or any byte replaced, so the target is either
            # still exactly the journaled plan (safe to refuse) or it
            # has diverged for some other reason (unsafe to assume
            # anything -- ambiguous). Sol correction e8ea916c, packet 3:
            # the COMPLETE inventory, not just previously known paths.
            mismatch = self._verify_complete_inventory(plan.before_inventory)
            if mismatch is None:
                reason = (
                    f"{REASON_INTERRUPTED_BEFORE_MUTATION}: adoption "
                    f"{adoption_id} was interrupted at {state!r}, before "
                    "any file was touched; the target still matches the "
                    "journaled plan"
                )
                self._journal(adoption_id, plan, state="refused", reason=reason)
                return ConfigAdoptionReport(
                    adoption_id=adoption_id,
                    state="refused",
                    generation=plan.generation,
                    source_sha=plan.source_sha,
                    paths=plan.paths,
                    before_hashes=plan.before_hashes,
                    after_hashes=plan.after_hashes,
                    verified_pid=None,
                    read_back=None,
                    reason=reason,
                    backup_hashes={},
                    claim_owner=claim_owner,
                )
            reason = (
                f"adoption {adoption_id} was interrupted at {state!r} but "
                f"the target has diverged from the journaled plan: {mismatch}"
            )
            self._journal(adoption_id, plan, state="ambiguous", reason=reason)
            raise ConfigAdoptionFailed(reason)

        # state in ("applied", "restarted"): the target may be fully,
        # partially, or (if interrupted right after the journal write
        # and before the first replace) not at all mutated -- the
        # backup is the only trustworthy source of the exact prior
        # bytes.
        backup_dir = self._state_dir / "backups" / f"config-adopt-{adoption_id}"
        backup_hashes, backup_error = self._hash_backup_files_or_reason(
            backup_dir, plan.paths, plan.before_hashes
        )
        if backup_error is not None:
            reason = f"backup verification failed during recovery: {backup_error}"
            self._journal(adoption_id, plan, state="ambiguous", reason=reason)
            raise ConfigAdoptionFailed(
                f"recovery could not verify the backup for adoption "
                f"{adoption_id}: {backup_error}"
            )
        assert backup_hashes is not None

        try:
            self._restore_files(adoption_id, plan, backup_dir)
        except Exception as error:
            reason = f"recovery restore failed: {error}"
            self._journal(
                adoption_id,
                plan,
                state="ambiguous",
                reason=reason,
                backup_hashes=backup_hashes,
            )
            raise ConfigAdoptionFailed(
                f"recovery restore failed for adoption {adoption_id}: {error}"
            ) from error

        mismatch = self._verify_hashes(
            plan.paths, plan.before_hashes, plan.preserved_hashes
        )
        if mismatch is not None:
            reason = f"recovery restore verification failed: {mismatch}"
            self._journal(
                adoption_id,
                plan,
                state="ambiguous",
                reason=reason,
                backup_hashes=backup_hashes,
            )
            raise ConfigAdoptionFailed(
                f"recovery restore verification failed for adoption "
                f"{adoption_id}: {mismatch}"
            )

        rollback_started = self._now().isoformat()
        try:
            self._kickstart()
        except Exception as error:
            reason = f"recovery restart failed: {error}"
            self._journal(
                adoption_id,
                plan,
                state="ambiguous",
                reason=reason,
                backup_hashes=backup_hashes,
            )
            raise ConfigAdoptionFailed(
                f"recovery restart failed for adoption {adoption_id}: {error}"
            ) from error

        proof = self._await_services(plan.generation, since=rollback_started)
        if proof is None:
            reason = "the recovered generation never reported healthy"
            self._journal(
                adoption_id,
                plan,
                state="ambiguous",
                reason=reason,
                backup_hashes=backup_hashes,
            )
            raise ConfigAdoptionFailed(
                f"recovery for adoption {adoption_id} never reported healthy"
            )

        effective_config = proof.get("effective_config")
        proof_mismatch = self._check_rollback_proof(effective_config, plan)
        if proof_mismatch is not None:
            reason = (
                "recovery read-back did not prove the restored "
                f"configuration: {proof_mismatch}"
            )
            self._journal(
                adoption_id,
                plan,
                state="ambiguous",
                reason=reason,
                backup_hashes=backup_hashes,
            )
            raise ConfigAdoptionFailed(
                f"recovery read-back for adoption {adoption_id} did not "
                f"prove the restored configuration: {proof_mismatch}"
            )

        assert isinstance(effective_config, dict)
        reason = f"recovered after interruption at {state!r}"
        self._journal(
            adoption_id,
            plan,
            state="rolled_back",
            reason=reason,
            read_back=effective_config,
            backup_hashes=backup_hashes,
        )
        return ConfigAdoptionReport(
            adoption_id=adoption_id,
            state="rolled_back",
            generation=plan.generation,
            source_sha=plan.source_sha,
            paths=plan.paths,
            before_hashes=plan.before_hashes,
            after_hashes=plan.after_hashes,
            verified_pid=int(proof.get("pid", 0)) or None,
            read_back=effective_config,
            reason=reason,
            backup_hashes=dict(backup_hashes),
            claim_owner=claim_owner,
        )

    # -- file operations ------------------------------------------------

    def _write_backup(self, backup_dir: Path, plan: ConfigAdoptionPlan) -> None:
        """Durable evidence of the exact prior bytes, kept after success."""

        backup_dir.mkdir(parents=True, exist_ok=True)
        for path in plan.paths:
            target_path = self._target_root / path
            if not target_path.is_file():
                continue
            dest = backup_dir / path
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(target_path.read_bytes())
        manifest = {
            "paths": list(plan.paths),
            "before_hashes": plan.before_hashes,
        }
        (backup_dir / "manifest.json").write_text(
            json.dumps(manifest, indent=2, sort_keys=True), encoding="utf-8"
        )

    def _hash_backup_files_or_reason(
        self,
        backup_dir: Path,
        paths: Sequence[str],
        before_hashes: Mapping[str, str | None],
    ) -> tuple[dict[str, str] | None, str | None]:
        """Hash every backed-up file that existed before, requiring exact
        equality with the journaled ``before_hashes`` (Sol correction
        9c58ced3, packet 1). A missing backup file for a path that DID
        exist before is exactly as unsafe as a corrupt one."""

        hashes: dict[str, str] = {}
        for path in paths:
            if before_hashes[path] is None:
                continue
            backup_path = backup_dir / path
            if not backup_path.is_file():
                return None, f"{path}: backup file is missing"
            hashes[path] = config_content_hash(backup_path)
        mismatch = self._hash_mismatch(hashes, before_hashes)
        if mismatch is not None:
            return None, (
                f"backup does not match the journaled before_hashes: {mismatch}"
            )
        return hashes, None

    @staticmethod
    def _hash_mismatch(
        actual: Mapping[str, str], expected: Mapping[str, str | None]
    ) -> str | None:
        for path, want in expected.items():
            if want is None:
                continue
            got = actual.get(path)
            if got != want:
                return f"{path}: expected {want!r}, found {got!r}"
        return None

    def _effect_under_claim(
        self,
        adoption_id: str,
        path: str,
        *,
        before: str,
        mutate: Callable[[], None],
    ) -> None:
        """Run ONE filesystem effect for ``path`` -- a replace, a
        restore, or an unlink -- as a single critical section against
        claim takeover (review correction 7d428819).

        The ownership check and ``mutate`` run inside the SAME
        ``BEGIN IMMEDIATE`` transaction on the claims table that
        :meth:`_acquire_claim` also uses to take over a claim. SQLite
        grants that write lock to only one side at a time, so a
        concurrent takeover cannot even read the claims row until this
        transaction commits or rolls back -- and once it commits with
        a new owner, this SAME check (run again for the next path, or
        by a stale execution resuming here) sees the change and
        refuses before ``mutate`` ever runs. This SELECT is the ONLY
        ownership read this effect makes; there is no separate,
        unlocked pre-read that could go stale between being read and
        the mutation running.

        ``self._before_effect`` is called (if set) just before the
        transaction opens -- a deterministic point to suspend an
        execution in tests. ``self._inside_effect`` is called (if set)
        inside the transaction, after the ownership check passes and
        before ``mutate`` runs -- used to prove a concurrent takeover
        attempt blocks on this same transaction rather than
        proceeding.
        """

        if self._before_effect is not None:
            self._before_effect(path)

        target_root = str(self._target_root)
        with self._database.transaction() as connection:
            now = self._now().isoformat()
            row = connection.execute(
                "SELECT 1 FROM config_adoption_claims WHERE target_root = ? "
                "AND adoption_id = ? AND execution_id = ? "
                "AND released_at IS NULL AND expires_at > ?",
                (target_root, adoption_id, self.execution_id, now),
            ).fetchone()
            if row is None:
                raise ConfigAdoptionFailed(
                    f"the single-writer claim on {target_root} for "
                    f"adoption {adoption_id} was lost before {before}; "
                    "aborting without touching files"
                )

            if self._inside_effect is not None:
                self._inside_effect(path)

            mutate()

            # Bound lease expiry across a long file loop: every effect,
            # not just every journal transition, refreshes it.
            new_expires = (
                self._now() + timedelta(seconds=self._claim_lifetime_seconds())
            ).isoformat()
            connection.execute(
                "UPDATE config_adoption_claims SET expires_at = ? "
                "WHERE target_root = ? AND adoption_id = ? "
                "AND execution_id = ? AND released_at IS NULL",
                (new_expires, target_root, adoption_id, self.execution_id),
            )

    def _apply_files(
        self, adoption_id: str, plan: ConfigAdoptionPlan, source_root: Path
    ) -> None:
        for path in plan.paths:
            target_path = self._target_root / path

            def _mutate(target_path: Path = target_path, path: str = path) -> None:
                mode = (
                    stat.S_IMODE(target_path.stat().st_mode)
                    if target_path.exists()
                    else None
                )
                data = (source_root / path).read_bytes()
                self._write_atomic(target_path, data, mode=mode)

            self._effect_under_claim(
                adoption_id, path, before=f"replacing {path}", mutate=_mutate
            )

    def _restore_files(
        self, adoption_id: str, plan: ConfigAdoptionPlan, backup_dir: Path
    ) -> None:
        for path in plan.paths:
            target_path = self._target_root / path
            before_hash = plan.before_hashes[path]

            def _mutate(
                target_path: Path = target_path,
                path: str = path,
                before_hash: str | None = before_hash,
            ) -> None:
                if before_hash is None:
                    if target_path.exists():
                        target_path.unlink()
                    return
                data = (backup_dir / path).read_bytes()
                self._write_atomic(target_path, data, mode=None)

            self._effect_under_claim(
                adoption_id, path, before=f"restoring {path}", mutate=_mutate
            )

    @staticmethod
    def _write_atomic(path: Path, data: bytes, *, mode: int | None) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = path.parent / f"{path.name}.adopt-tmp-{os.getpid()}"
        try:
            with open(tmp_path, "wb") as handle:
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            if mode is not None:
                os.chmod(tmp_path, mode)
            os.replace(tmp_path, path)
        finally:
            if tmp_path.exists():
                tmp_path.unlink(missing_ok=True)

    def _verify_hashes(
        self,
        paths: tuple[str, ...],
        expected: Mapping[str, str | None],
        preserved_hashes: Mapping[str, str],
    ) -> str | None:
        for path in paths:
            target_path = self._target_root / path
            actual = (
                config_content_hash(target_path)
                if target_path.is_file()
                else None
            )
            want = expected[path]
            if actual != want:
                return f"{path}: expected {want!r}, found {actual!r}"
        for path, want in preserved_hashes.items():
            target_path = self._target_root / path
            actual = (
                config_content_hash(target_path)
                if target_path.is_file()
                else None
            )
            if actual != want:
                return f"{path}: expected {want!r}, found {actual!r}"
        return None

    def _verify_complete_inventory(self, expected: Mapping[str, str]) -> str | None:
        """Sol correction e8ea916c, packet 3: the COMPLETE current
        ``config/`` inventory -- every regular file, adopted paths
        included -- must equal ``expected`` (a plan's
        :attr:`ConfigAdoptionPlan.before_inventory`) exactly: same key
        set AND same hashes. An added, removed, or changed path (a new
        local override, a new ``providers.yaml``/``profiles.yaml``, an
        edit, a deletion) is divergence, listed by exact difference."""

        current = _without_live_read(config_file_hashes(self._target_root))
        expected = _without_live_read(expected)
        added = sorted(set(current) - set(expected))
        removed = sorted(set(expected) - set(current))
        changed = sorted(
            path
            for path in set(current) & set(expected)
            if current[path] != expected[path]
        )
        if not added and not removed and not changed:
            return None
        parts: list[str] = []
        if added:
            parts.append(f"added: {', '.join(added)}")
        if removed:
            parts.append(f"removed: {', '.join(removed)}")
        if changed:
            parts.append(f"changed: {', '.join(changed)}")
        return "; ".join(parts)

    @staticmethod
    def _check_effective_config_shape(effective_config: object) -> str | None:
        """Sol correction 9c58ced3, packets 4-5: a mandatory read-back
        must be a mapping carrying every field the proof depends on --
        never ``None``, never a legacy/malformed partial payload."""

        if not isinstance(effective_config, dict):
            return "effective_config is missing or is not a mapping"
        for key in ("hashes", "policy", "topology", "repo_root"):
            if key not in effective_config:
                return f"effective_config is malformed: missing {key!r}"
        if not isinstance(effective_config["hashes"], dict):
            return "effective_config is malformed: hashes is not a mapping"
        if not isinstance(effective_config["policy"], dict):
            return "effective_config is malformed: policy is not a mapping"
        if not isinstance(effective_config["topology"], dict):
            return "effective_config is malformed: topology is not a mapping"
        return None

    @staticmethod
    def _check_repo_root_identity(
        effective_config: Mapping[str, object], plan: ConfigAdoptionPlan
    ) -> str | None:
        """Sol correction 9c58ced3, packet 3: byte-identical config proves
        nothing about WHICH repository the supervised process actually
        loaded from -- require its own normalized ``repo_root`` to
        equal the plan's normalized ``target_root``."""

        read_back_root = effective_config.get("repo_root")
        if not isinstance(read_back_root, str) or not read_back_root:
            return "the read-back carries no repo_root"
        normalized = str(Path(read_back_root).expanduser().resolve(strict=False))
        expected = str(Path(plan.target_root).expanduser().resolve(strict=False))
        if normalized != expected:
            return (
                f"repo_root {normalized!r} does not match the adopted "
                f"target_root {expected!r}"
            )
        return None

    def _check_read_back(
        self, effective_config: Mapping[str, object], plan: ConfigAdoptionPlan
    ) -> str | None:
        hashes = effective_config.get("hashes")
        if not isinstance(hashes, dict):
            return "the read-back carries no file hashes"
        identity_mismatch = self._check_repo_root_identity(effective_config, plan)
        if identity_mismatch is not None:
            return identity_mismatch
        for path, expected in {**plan.after_hashes, **plan.preserved_hashes}.items():
            if hashes.get(path) != expected:
                return (
                    f"{path}: read-back hash {hashes.get(path)!r} != "
                    f"expected {expected!r}"
                )
        if effective_config.get("policy") != plan.expected_policy:
            return "the read-back policy does not match the merged settings"
        if effective_config.get("topology") != plan.expected_topology:
            return "the read-back topology does not match the merged settings"
        return None

    @staticmethod
    def _check_hashes_only(
        effective_config: Mapping[str, object],
        before_hashes: Mapping[str, str | None],
        preserved_hashes: Mapping[str, str],
    ) -> str | None:
        hashes = effective_config.get("hashes")
        if not isinstance(hashes, dict):
            return "the read-back carries no file hashes"
        for path, expected in before_hashes.items():
            if expected is None:
                if path in hashes:
                    return f"{path}: read-back still carries a hash"
                continue
            if hashes.get(path) != expected:
                return (
                    f"{path}: read-back hash {hashes.get(path)!r} != "
                    f"expected {expected!r}"
                )
        for path, expected in preserved_hashes.items():
            if hashes.get(path) != expected:
                return (
                    f"{path}: read-back hash {hashes.get(path)!r} != "
                    f"expected {expected!r}"
                )
        return None

    def _check_rollback_proof(
        self, effective_config: object, plan: ConfigAdoptionPlan
    ) -> str | None:
        """Sol correction 9c58ced3, packets 3-5: a rollback/recovery proof
        is exactly as mandatory as an apply proof -- missing/malformed
        ``effective_config``, a foreign ``repo_root``, or hashes that
        do not match the restored before/preserved state are all
        equally disqualifying."""

        shape_error = self._check_effective_config_shape(effective_config)
        if shape_error is not None:
            return shape_error
        assert isinstance(effective_config, dict)
        identity_mismatch = self._check_repo_root_identity(effective_config, plan)
        if identity_mismatch is not None:
            return identity_mismatch
        return self._check_hashes_only(
            effective_config, plan.before_hashes, plan.preserved_hashes
        )

    def _await_services(
        self, generation: int, *, since: str
    ) -> dict[str, object] | None:
        """Every configured service must durably prove the exact generation."""

        waited = 0.0
        while True:
            proofs = [
                self._activator.find_service_start(
                    service, generation=generation, since=since
                )
                for service in self._verify_services
            ]
            if all(proof is not None for proof in proofs):
                return proofs[0]
            if waited >= self._verify_timeout:
                return None
            self._sleep(self._poll)
            waited += self._poll

    # -- journal ----------------------------------------------------------

    def _journal_refusal(
        self,
        adoption_id: str,
        *,
        source_sha: str,
        generation: int,
        source_root: str,
        paths: tuple[str, ...],
        reason: str,
    ) -> None:
        stamp = self._now().isoformat()
        with self._database.transaction() as connection:
            connection.execute(
                "INSERT INTO config_adoptions("
                "adoption_id, source_sha, generation, source_root, "
                "target_root, paths_json, before_hashes_json, "
                "after_hashes_json, preserved_hashes_json, state, reason, "
                "read_back_json, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    adoption_id,
                    source_sha,
                    generation,
                    source_root,
                    str(self._target_root),
                    json.dumps(list(paths)),
                    json.dumps({}),
                    json.dumps({}),
                    json.dumps({}),
                    "refused",
                    reason,
                    None,
                    stamp,
                    stamp,
                ),
            )
            self._events.append(
                connection,
                EventInput(
                    event_type="config_adoption.refused",
                    aggregate_type="config_adoption",
                    aggregate_id=adoption_id,
                    payload={
                        "generation": generation,
                        "source_sha": source_sha,
                        "paths": list(paths),
                        "reason": reason,
                    },
                ),
            )

    def _journal(
        self,
        adoption_id: str,
        plan: ConfigAdoptionPlan,
        *,
        state: str,
        reason: str | None = None,
        read_back: Mapping[str, object] | None = None,
        insert: bool = False,
        claim_owner: str | None = None,
        backup_hashes: Mapping[str, str] | None = None,
    ) -> None:
        stamp = self._now().isoformat()
        read_back_json = None if read_back is None else json.dumps(read_back)
        backup_hashes_json = (
            None if backup_hashes is None else json.dumps(dict(backup_hashes))
        )
        with self._database.transaction() as connection:
            # Sol correction e8ea916c, packet 1: fence every journal
            # transition on ownership. If THIS execution is no longer
            # the live, unreleased claim holder for this adoption_id --
            # the lease expired and another execution took over -- abort
            # WITHOUT writing anything: an unfenced write is never made,
            # so the row is left exactly as it was for the rightful
            # claim holder (or its own recovery) to settle.
            fence = connection.execute(
                "SELECT 1 FROM config_adoption_claims WHERE target_root = ? "
                "AND adoption_id = ? AND execution_id = ? "
                "AND released_at IS NULL",
                (plan.target_root, adoption_id, self.execution_id),
            ).fetchone()
            if fence is None:
                raise ConfigAdoptionFailed(
                    f"the single-writer claim on {plan.target_root} for "
                    f"adoption {adoption_id} was lost before the {state!r} "
                    "transition could be journaled; nothing was written"
                )
            if insert:
                connection.execute(
                    "INSERT INTO config_adoptions("
                    "adoption_id, source_sha, generation, source_root, "
                    "target_root, paths_json, before_hashes_json, "
                    "after_hashes_json, preserved_hashes_json, state, "
                    "reason, read_back_json, backup_hashes_json, "
                    "claim_owner, created_at, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        adoption_id,
                        plan.source_sha,
                        plan.generation,
                        plan.source_root,
                        plan.target_root,
                        json.dumps(list(plan.paths)),
                        json.dumps(plan.before_hashes),
                        json.dumps(plan.after_hashes),
                        json.dumps(plan.preserved_hashes),
                        state,
                        reason,
                        read_back_json,
                        backup_hashes_json,
                        claim_owner,
                        stamp,
                        stamp,
                    ),
                )
            else:
                connection.execute(
                    "UPDATE config_adoptions SET state = ?, "
                    "reason = COALESCE(?, reason), "
                    "read_back_json = COALESCE(?, read_back_json), "
                    "backup_hashes_json = COALESCE(?, backup_hashes_json), "
                    "updated_at = ? WHERE adoption_id = ?",
                    (
                        state,
                        reason,
                        read_back_json,
                        backup_hashes_json,
                        stamp,
                        adoption_id,
                    ),
                )
            # Sol correction 9c58ced3, packet 1 / e8ea916c, packet 1: the
            # claim is refreshed (fenced on execution_id, with the
            # refresh itself required to have hit exactly the row this
            # fence check just proved live) at every nonterminal
            # transition, and released -- in this SAME transaction -- at
            # the terminal one.
            if state in _TERMINAL_STATES:
                connection.execute(
                    "UPDATE config_adoption_claims SET released_at = ? "
                    "WHERE target_root = ? AND adoption_id = ? "
                    "AND execution_id = ? AND released_at IS NULL",
                    (stamp, plan.target_root, adoption_id, self.execution_id),
                )
            else:
                new_expires = (
                    self._now()
                    + timedelta(seconds=self._claim_lifetime_seconds())
                ).isoformat()
                refreshed = connection.execute(
                    "UPDATE config_adoption_claims SET expires_at = ? "
                    "WHERE target_root = ? AND adoption_id = ? "
                    "AND execution_id = ?",
                    (new_expires, plan.target_root, adoption_id, self.execution_id),
                )
                if refreshed.rowcount != 1:
                    raise ConfigAdoptionFailed(
                        f"the single-writer claim on {plan.target_root} for "
                        f"adoption {adoption_id} could not be refreshed "
                        f"while journaling {state!r}"
                    )
            self._events.append(
                connection,
                EventInput(
                    event_type=f"config_adoption.{state}",
                    aggregate_type="config_adoption",
                    aggregate_id=adoption_id,
                    payload={
                        "generation": plan.generation,
                        "source_sha": plan.source_sha,
                        "paths": list(plan.paths),
                        "reason": reason,
                    },
                ),
            )
