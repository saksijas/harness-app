"""Host-wide, command-lifetime permits for serialized command classes.

Some command classes (e.g. ``typecheck``) must never run concurrently
anywhere on a host, even while everything else about implementation work
stays fully concurrent (see
``docs/superpowers/plans/2026-09-06-pr2-throughput-experiments.md``,
Task 2, Stage B). :class:`CommandPermits` implements one exclusive
advisory lock per command class, rooted at a shared ``permit_dir``
(conventionally ``<state_dir>/permits``).

This is host-local by design: every seat and every child process that
points at the *same* ``permit_dir`` (typically the one Harness state
directory for the host) serializes against the same lock. It provides
no cross-host coordination whatsoever.

INFRA-296 (evidence, no relaxation): every acquisition, release and
timeout is also appended to a durable, append-only JSONL ledger at
``<permit_dir>/evidence.jsonl`` (:class:`PermitEvidenceLedger`).
While a permit is held, :class:`TreeObserver` samples the holder's
descendant process tree (peak RSS, peak live process count, whether
a Node/TypeScript/Vitest descendant appeared) so the release row can
carry the resource class that was ACTUALLY used
(:func:`classify_observation`), next to the class the caller declared
and a ``would_admit_concurrently`` decision the future
``resource_classified`` policy would have made from the declaration
alone. The ledger lives on the filesystem, not in ``state.db``, for the
same reason the permit itself does: ``command-permit run`` executes
inside Claude children from arbitrary checkouts and must never open
(let alone migrate) the live database. Acquisition itself is
unchanged: one exclusive holder per command class, host-wide, for
every class.

Sol correction 77c0baeaca0745bc9479b16ce5f7a2a0 (reviewed 330cf9d)
hardened five properties of that evidence path without touching
admission itself:

- P1 observation identity: a run only counts as measured
  ``python_light`` when the wrapped subprocess tree was ACTUALLY
  observed. :meth:`CommandPermits.run` launches with
  :class:`subprocess.Popen` and redirects the lease's
  :class:`TreeObserver` onto the wrapped child's own pid (not the
  long-lived CLI parent), and :func:`classify_observation` also
  checks the wrapped command's own executable identity, so a
  Node/TypeScript/Vitest command is heavy (or unmeasured) but never
  light, and an unobserved or failed-to-launch command is
  ``unmeasured``/non-qualifying.
- P2 bounded publication: :meth:`PermitEvidenceLedger.append` never
  blocks indefinitely on the shared publication lock; it polls
  ``LOCK_NB`` up to a short bounded deadline and otherwise falls back
  to a single lock-free, complete-line ``O_APPEND`` write, marking the
  row ``evidence_publication=evidence_publication_deferred``. The
  class permit is always releasable regardless of ledger contention.
- P3 bounded read: :meth:`PermitEvidenceLedger.read_snapshot` seeks
  from the end of the file and scans backward in fixed blocks, so
  ``--limit`` bounds bytes/lines actually read, not just rows
  retained. :func:`permit_report` reads exactly once and derives both
  the admission decision and the per-class summary from that one
  snapshot. Malformed field types are skipped and counted
  (``rows_skipped``) rather than crashing the report or acquisition.
- P4 policy identity: every release row carries a stable
  ``policy_id`` (:attr:`ClassificationBounds.policy_id`, a hash of the
  bounds plus a semantics version). :func:`evaluate_admission` only
  counts rows whose ``policy_id`` matches the CURRENT policy; absent,
  malformed or mismatched identity is non-qualifying evidence, typed
  ``policy_mismatch`` or ``insufficient_light_evidence``.
- P5 no argv: durable acquired/timeout/release rows never store the
  full argv, and never store any digest derived from it either --
  they record only ``command_class`` and ``executable`` (basename of
  argv[0]). The (temporary, deleted on release) holder sidecar is
  unaffected -- it never accumulates durably. The ledger itself
  rotates to ``evidence.jsonl.1`` at a bounded size; the reader only
  ever covers the current file.

Sol correction 4e219aa4410040798947819462004e04 (reviewed c1ffd1d)
hardened the same evidence path further, in five more places:

- P1 observation identity, take two: the generic long-lived-parent
  observer is never even started on the :meth:`CommandPermits.run`
  path -- an acquisition made for ``run`` carries no observer at all
  until :meth:`PermitLease._observe_wrapped_process` creates one for
  the successfully launched wrapped pid. A failed launch (``Popen``
  raising) therefore always releases with no observer to stop,
  which classifies deterministically as ``unmeasured``/
  non-qualifying regardless of any unrelated process the caller's own
  process happened to own. Direct :meth:`CommandPermits.acquire`
  callers are unaffected: they keep the original generic
  descendant-of-self observer.
- P2 complete-line publication: a single ``os.write`` return value is
  never trusted. The locked path retries until every byte lands
  (safe: the lock is exclusive, so nothing else can interleave). The
  lock-free fallback never appends to the shared file at all; it
  writes the complete line to a private temp file and
  ``os.rename``s it into a per-row spool directory
  (``evidence.jsonl.d/<row-id>.jsonl``), which is atomic, so a reader
  can never see a partial or interleaved row. The next append that
  DOES take the lock (or a report, opportunistically, without ever
  waiting for the lock) folds every spooled row into the ledger file
  and removes it from the spool.
- P3 bounded read, take two: the backward tail scan in
  :meth:`PermitEvidenceLedger.read_snapshot` is capped by an explicit
  byte budget (``limit * MAX_ROW_BYTES``) independent of how many
  newlines have been found, so one oversized or unterminated final
  row can no longer force a full-file read; that row is dropped and
  counted (``rows_skipped``) instead. :func:`_is_number` also rejects
  non-finite floats and anything outside a safe magnitude, so a
  corrupted or adversarial ``1e1000000`` row can no longer reach an
  ``OverflowError`` during aggregation -- it is skipped instead.
- Bounded retention under contention: the spool directory that P2
  introduced is itself capped (bytes and file count), evicting its
  oldest entries, so sustained lock contention that defers every
  append can never grow retained evidence without bound the way an
  un-rotated current file could.
- Child lifetime: :meth:`CommandPermits.run` restores
  ``subprocess.run``-equivalent cleanup around the wrapped
  :class:`subprocess.Popen` -- on ``KeyboardInterrupt`` or any other
  exception while waiting, the wrapped child is terminated (then
  killed after a short grace period) and reaped BEFORE the class
  permit's context manager unwinds and releases it, so no wrapped
  command can keep running once another same-class command may start.

INFRA-598 adds one counted class, :data:`SEAT_COUNTED_CLASS` (``heavy``:
test suites, integration runs, migration rehearsals, builds). It reuses
the exclusive mechanism unchanged, once per slot: a seat (the lead
session its children inherit) owns ``seat_slots`` slot locks, and an
acquirer takes any free one of its own seat's, waiting exactly as an
exclusive acquirer does when all are held. Every other class keeps one
exclusive holder host-wide, with one exception: a typecheck
(:data:`TYPECHECK_CLASS`) is ALSO a heavy verification job, so
acquiring it first takes a seat heavy slot for the resolved session,
then its own host-wide exclusive lock -- released in the reverse
order -- so it counts toward the seat's two slots automatically.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import logging
import math
import os
import re
import socket
import statistics
import subprocess
import threading
import time
import uuid
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import IO, Any

import psutil

_LOG = logging.getLogger(__name__)
_CLASS_PATTERN = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")
_GIB = 1024**3

#: Resource classes keyed by what a verification tree actually used.
OBSERVED_HEAVY_NODE = "heavy_node"
OBSERVED_PYTHON_LIGHT = "python_light"
OBSERVED_PYTHON_OTHER = "python_other"
OBSERVED_UNMEASURED = "unmeasured"
OBSERVED_CLASSES = (
    OBSERVED_HEAVY_NODE,
    OBSERVED_PYTHON_LIGHT,
    OBSERVED_PYTHON_OTHER,
    OBSERVED_UNMEASURED,
)
#: The classes a caller may declare up front (what the future
#: ``resource_classified`` policy would decide admission from).
DECLARABLE_CLASSES = (OBSERVED_PYTHON_LIGHT, OBSERVED_HEAVY_NODE)

ADMISSION_SERIALIZED = "serialized"
ADMISSION_RESOURCE_CLASSIFIED = "resource_classified"

#: Executable basenames whose appearance anywhere in a holder's
#: descendant tree marks the run ``heavy_node`` regardless of RSS.
HEAVY_EXECUTABLES = frozenset(
    {"node", "nodejs", "tsc", "tsserver", "vitest", "esbuild"}
)

EVIDENCE_LEDGER_NAME = "evidence.jsonl"
DEFAULT_REPORT_LIMIT = 5000

#: INFRA-296 P4: bumping this changes every :attr:`ClassificationBounds.
#: policy_id` even when the numeric bounds are unchanged -- reserved for
#: when the classification RULES themselves change shape, not just the
#: numbers.
POLICY_SEMANTICS_VERSION = "infra-296-evidence-v1"

#: INFRA-296 P2: how long :meth:`PermitEvidenceLedger.append` polls for
#: the shared publication lock before falling back to a lock-free write.
DEFAULT_EVIDENCE_LOCK_TIMEOUT = 0.2

#: INFRA-296 P2 typed best-effort publication outcomes.
PUBLICATION_OK = "recorded"
PUBLICATION_DEFERRED = "evidence_publication_deferred"
PUBLICATION_FAILED = "evidence_publication_failed"

#: INFRA-296 P5: bounded retention. A single rotation to ``.1`` is
#: sufficient because the reader only ever covers the current file.
MAX_LEDGER_BYTES = 10 * 1024 * 1024

#: INFRA-296 P3: block size for the backward tail scan in
#: :meth:`PermitEvidenceLedger.read_snapshot`.
_READ_BLOCK_BYTES = 65536

#: INFRA-296 correction 4e219aa4 P3: the hard per-row byte budget used
#: to cap :meth:`PermitEvidenceLedger.read_snapshot`'s backward scan
#: independent of how many newlines have been found -- an oversized or
#: unterminated final row can never force it to read proportionally to
#: the file's whole history.
MAX_ROW_BYTES = 64 * 1024

#: INFRA-296 correction 4e219aa4 P3: the numeric magnitude
#: :func:`_is_number` accepts. ``2**53`` is the largest integer a
#: double still represents exactly, comfortably above any real
#: byte/process-count field and well short of where ``int(float)``
#: on a merely-huge-but-finite value would produce nonsense evidence.
_SAFE_NUMBER_BOUND = 2**53

#: INFRA-296 correction 4e219aa4 P2/P4: the lock-free fallback path
#: spools complete rows here (see :meth:`PermitEvidenceLedger.append`)
#: instead of ever appending to the shared ledger file without the
#: lock. Folded into the ledger (and evicted, if oversized) under the
#: lock on the next successful append or opportunistically by a report.
EVIDENCE_SPOOL_DIRNAME_SUFFIX = ".d"

#: INFRA-296 correction 4e219aa4 P4: bounds on the spool directory
#: itself, so sustained publication-lock contention (every append
#: deferred) still cannot grow retained evidence without bound the way
#: an un-rotated current ledger file could.
MAX_SPOOL_BYTES = MAX_LEDGER_BYTES
MAX_SPOOL_FILES = 4096

#: INFRA-598: the one COUNTED command class. Every other class keeps one
#: exclusive holder host-wide; ``heavy`` admits at most ``seat_slots``
#: concurrent holders per seat (holder key = the lead session, which the
#: lead's children inherit). Each slot is its own flock file, so a slot is
#: exactly the same mechanism as an exclusive class permit: the OS frees
#: it when the holding process dies.
SEAT_COUNTED_CLASS = "heavy"
DEFAULT_SEAT_SLOTS = 2
ADMISSION_SEAT_COUNTED = "seat_counted"
#: INFRA-598 finding 1: a typecheck is itself a heavy verification job.
#: :meth:`CommandPermits.acquire` for this class takes a seat heavy slot
#: for the resolved session FIRST, then this class's own host-wide
#: exclusive lock -- so a typecheck counts toward the seat's two slots
#: automatically, in code, not only in prose the lead/merger prompts
#: state. Every other exclusive class is unaffected.
TYPECHECK_CLASS = "typecheck"
_SEAT_SLOT_PATTERN = re.compile(
    r"^(?P<klass>[a-z][a-z0-9_-]{0,31})\.seat-(?P<seat>[0-9a-f]{16})"
    r"\.slot-(?P<slot>[0-9]+)\.holder\.json$"
)


def _validate_command_class(command_class: str) -> None:
    if not _CLASS_PATTERN.match(command_class):
        raise ValueError(
            f"invalid command class {command_class!r}: must match "
            f"{_CLASS_PATTERN.pattern!r} (it becomes a filename)"
        )


def _default_pid_alive(pid: int) -> bool:
    return psutil.pid_exists(pid)


def _executable_basename(command: Sequence[str]) -> str:
    """INFRA-296 P5: the non-sensitive identity kept for a command --
    ``argv[0]``'s basename, never the full argv."""
    if not command:
        return ""
    return os.path.basename(str(command[0]))


#: INFRA-296 correction 4e219aa4 P6: how long :func:`_terminate_and_reap`
#: waits after ``terminate()`` before escalating to ``kill()``.
_TERMINATE_GRACE_SECONDS = 5.0


def _terminate_and_reap(
    process: subprocess.Popen, *, grace_seconds: float = _TERMINATE_GRACE_SECONDS
) -> None:
    """INFRA-296 correction 4e219aa4 P6: ``subprocess.run``-equivalent
    cleanup for a wrapped :class:`subprocess.Popen` on the exception
    path. :meth:`CommandPermits.run` calls this from an ``except
    BaseException`` around ``process.wait()`` -- covering
    ``KeyboardInterrupt``, a cancellation, or anything else raised
    while waiting -- so the wrapped child is always terminated (then,
    if it has not exited within ``grace_seconds``, killed) and reaped
    before that exception reaches :meth:`CommandPermits.acquire`'s
    ``finally`` and releases the class permit. Never raises: a
    process that has already exited is a no-op, and OS errors from a
    race with the child's own natural exit are swallowed the same way
    :mod:`subprocess` itself tolerates them.
    """
    if process.poll() is not None:
        return
    with suppress(OSError):
        process.terminate()
    try:
        process.wait(timeout=grace_seconds)
        return
    except subprocess.TimeoutExpired:
        pass
    with suppress(OSError):
        process.kill()
    # No timeout here: SIGKILL cannot be blocked or ignored, so this
    # is bounded by the OS reaping the zombie, not by us waiting
    # forever on a child that refuses to die.
    with suppress(OSError):
        process.wait()


@dataclass(frozen=True)
class PermitHolder:
    """Metadata for whoever currently holds (or last held) a permit."""

    pid: int
    session_id: str
    command: list[str]
    acquired_at: str
    host: str
    stale: bool = False
    #: INFRA-598: the seat slot held, for the counted ``heavy`` class.
    slot: int | None = None


def seat_key(session_id: str) -> str:
    """INFRA-598: the filename-safe seat identity for ``session_id``.
    The session id itself is caller-supplied text, so it never becomes a
    path component; its stable digest does."""
    return hashlib.sha256(session_id.encode("utf-8")).hexdigest()[:16]


class PermitTimeout(TimeoutError):
    """Raised when ``acquire`` cannot take a permit before its timeout."""

    def __init__(self, command_class: str, holder: PermitHolder | None) -> None:
        self.command_class = command_class
        self.holder = holder
        message = f"timed out waiting for {command_class!r} permit"
        if holder is not None:
            message += (
                f" (held by pid={holder.pid} session_id={holder.session_id!r})"
            )
        super().__init__(message)


class PermitLease:
    """A held permit. Releasing is idempotent and safe to call twice."""

    def __init__(
        self,
        permits: CommandPermits,
        command_class: str,
        handle: IO[str],
        acquisition: _Acquisition | None = None,
        lock_key: str | None = None,
    ) -> None:
        self._permits = permits
        self._command_class = command_class
        self._lock_key = lock_key or command_class
        self._handle = handle
        self._released = False
        self._acquisition = acquisition
        self._annotations: dict[str, Any] = {}

    @property
    def permit_id(self) -> str | None:
        """The evidence ledger's identity for this acquisition."""
        return None if self._acquisition is None else self._acquisition.permit_id

    def annotate(self, **fields: Any) -> None:
        """Attach JSON-serializable facts (e.g. ``exit_code``) to the
        release evidence row. Ignored after release."""
        if not self._released:
            self._annotations.update(fields)

    def _observe_wrapped_process(self, pid: int, command: Sequence[str]) -> None:
        """INFRA-296 P1: point this lease's observation at the actual
        wrapped subprocess :meth:`CommandPermits.run` just launched.
        Observation identity must cover the process that was ACTUALLY
        wrapped -- never a generic long-lived-parent target, and never
        merely whatever descendants the CLI parent happened to have.

        Correction 4e219aa4: :meth:`CommandPermits.run` acquires with
        no observer at all (``acquisition.observer is None``) until
        this method is called, so it is only ever called once, after a
        successful launch -- there is no stale observer to discard.
        The ``if ... is not None`` guard remains only because a caller
        could in principle invoke this twice; it is not exercised by
        ``run`` itself."""
        if self._acquisition is None or self._released:
            return
        stale_observer = self._acquisition.observer
        if stale_observer is not None:
            stale_observer.stop()  # discard: it was watching the wrong pid
        new_observer = TreeObserver(
            pid,
            interval=self._permits._sample_interval,
            sampler=sample_wrapped_process,
        )
        new_observer.start()
        self._acquisition.observer = new_observer

    def release(self) -> None:
        if self._released:
            return
        self._released = True
        self._permits._release(
            self._lock_key,
            self._handle,
            self._acquisition,
            dict(self._annotations),
        )

    def __enter__(self) -> PermitLease:
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.release()


class CommandPermits:
    """One exclusive, host-wide, command-lifetime permit per command class.

    Each command class maps to two files under ``permit_dir``:

    - ``{command_class}.lock``: an ``fcntl.flock`` exclusive advisory
      lock. Holding this lock IS holding the permit. The OS releases
      it automatically if the holding process dies, so the permit can
      never wedge on a crashed holder.
    - ``{command_class}.holder.json``: a sidecar written only while the
      lock is held, describing who holds it (for diagnostics and
      timeout errors). It is best-effort metadata, not the source of
      truth for whether the permit is free.

    INFRA-598: :data:`SEAT_COUNTED_CLASS` (``heavy``) is the one counted
    class. It uses the SAME two files per slot --
    ``heavy.seat-<seat_key>.slot-<i>.lock`` / ``.holder.json`` for
    ``i`` in ``0..seat_slots-1`` -- and an acquirer takes whichever of
    its own seat's slot locks is free. At most ``seat_slots`` holders
    per seat can therefore hold the class at once, other seats' slots
    are different files, and a dead holder's slot is freed by the OS
    exactly like an exclusive permit.
    """

    def __init__(
        self,
        permit_dir: Path,
        *,
        now: Callable[[], datetime] | None = None,
        pid_alive: Callable[[int], bool] | None = None,
        bounds: ClassificationBounds | None = None,
        sample_interval: float = 0.25,
        admission_mode: str = ADMISSION_SERIALIZED,
        min_light_runs: int = 20,
        evidence_lock_timeout: float = DEFAULT_EVIDENCE_LOCK_TIMEOUT,
        seat_slots: int = DEFAULT_SEAT_SLOTS,
    ) -> None:
        if int(seat_slots) < 1:
            raise ValueError(f"seat_slots must be at least 1, got {seat_slots!r}")
        self._seat_slots = int(seat_slots)
        self._permit_dir = Path(permit_dir)
        self._permit_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        self._now = now or (lambda: datetime.now(UTC))
        self._pid_alive = pid_alive or _default_pid_alive
        self._bounds = bounds or ClassificationBounds()
        self._sample_interval = float(sample_interval)
        self._admission_mode = admission_mode
        self._min_light_runs = int(min_light_runs)
        self.ledger = PermitEvidenceLedger(
            self._permit_dir / EVIDENCE_LEDGER_NAME,
            lock_timeout=evidence_lock_timeout,
        )

    @property
    def bounds(self) -> ClassificationBounds:
        return self._bounds

    @property
    def seat_slots(self) -> int:
        return self._seat_slots

    def admission(
        self,
        *,
        limit: int = DEFAULT_REPORT_LIMIT,
        rows: Sequence[Mapping[str, Any]] | None = None,
    ) -> AdmissionDecision:
        """The typed admission-mode decision for the configured mode.

        Evaluated against ``rows`` when the caller already captured a
        snapshot (INFRA-296 P3: so a report and its admission decision
        share one read), otherwise against a fresh bounded read of the
        last ``limit`` ledger rows.
        """
        if rows is None:
            rows = self.ledger.read(limit=limit)
        return evaluate_admission(
            self._admission_mode,
            rows,
            min_light_runs=self._min_light_runs,
            policy_id=self._bounds.policy_id,
        )

    def _lock_path(self, lock_key: str) -> Path:
        return self._permit_dir / f"{lock_key}.lock"

    def _sidecar_path(self, lock_key: str) -> Path:
        return self._permit_dir / f"{lock_key}.holder.json"

    def _lock_keys(self, command_class: str, session_id: str) -> list[str]:
        """The lock files an acquirer of ``command_class`` may take: the
        class's one exclusive lock, or (INFRA-598, counted class) one
        per slot of the caller's own seat."""
        if command_class != SEAT_COUNTED_CLASS:
            return [command_class]
        seat = seat_key(session_id)
        return [
            f"{command_class}.seat-{seat}.slot-{slot}"
            for slot in range(self._seat_slots)
        ]

    def _try_lock(self, lock_keys: Sequence[str]) -> tuple[IO[str], str] | None:
        """Take the first free lock among ``lock_keys`` without blocking.
        ``flock`` makes each key's winner unique across processes and
        open file descriptions, so two acquirers racing for the last free
        slot can never both get it."""
        for key in lock_keys:
            handle = self._lock_path(key).open("a+", encoding="utf-8")
            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                handle.close()
                continue
            except BaseException:
                handle.close()
                raise
            return handle, key
        return None

    def _read_sidecar(self, path: Path, *, slot: int | None) -> PermitHolder | None:
        try:
            raw = path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return None
        try:
            data: dict[str, Any] = json.loads(raw)
            pid = int(data["pid"])
            session_id = str(data["session_id"])
            command = [str(part) for part in data["command"]]
            acquired_at = str(data["acquired_at"])
            host = str(data["host"])
        except (json.JSONDecodeError, KeyError, TypeError, ValueError):
            return None
        return PermitHolder(
            pid=pid,
            session_id=session_id,
            command=command,
            acquired_at=acquired_at,
            host=host,
            stale=not self._pid_alive(pid),
            slot=slot,
        )

    def holder(self, command_class: str) -> PermitHolder | None:
        """Read the sidecar for ``command_class``, if any.

        A sidecar whose recorded pid is no longer alive is returned
        with ``stale=True``. Staleness is purely informational: it
        never blocks (or unblocks) :meth:`acquire`, since acquisition
        is governed solely by the OS-level flock.

        For the counted class this is the first live holder of any seat
        (see :meth:`holders` for the full per-seat list).
        """
        _validate_command_class(command_class)
        if command_class == SEAT_COUNTED_CLASS:
            found = self.holders(command_class)
            live = [holder for holder in found if not holder.stale]
            return (live or found or [None])[0]
        return self._read_sidecar(self._sidecar_path(command_class), slot=None)

    def holders(
        self, command_class: str, *, session_id: str | None = None
    ) -> list[PermitHolder]:
        """Every holder sidecar of ``command_class`` (INFRA-598: every
        seat slot of the counted class), optionally only ``session_id``'s
        seat, ordered by session then slot. Stale sidecars (dead pid) are
        included with ``stale=True``; like :meth:`holder`, this is
        diagnostics and never decides admission."""
        _validate_command_class(command_class)
        if command_class != SEAT_COUNTED_CLASS:
            single = self._read_sidecar(self._sidecar_path(command_class), slot=None)
            if single is None or (
                session_id is not None and single.session_id != session_id
            ):
                return []
            return [single]
        wanted_seat = None if session_id is None else seat_key(session_id)
        found: list[PermitHolder] = []
        try:
            paths = list(self._permit_dir.glob(f"{command_class}.seat-*.holder.json"))
        except OSError:
            return []
        for path in paths:
            match = _SEAT_SLOT_PATTERN.match(path.name)
            if match is None or match["klass"] != command_class:
                continue
            if wanted_seat is not None and match["seat"] != wanted_seat:
                continue
            holder = self._read_sidecar(path, slot=int(match["slot"]))
            if holder is not None:
                found.append(holder)
        found.sort(key=lambda holder: (holder.session_id, holder.slot or 0))
        return found

    def _waiting_dir(self, command_class: str) -> Path:
        return self._permit_dir / f"{command_class}.waiting"

    def _mark_waiting(
        self, command_class: str, permit_id: str, session_id: str = ""
    ) -> Path | None:
        """INFRA-477: a best-effort ``<class>.waiting/<pid>-<permit>``
        marker while :meth:`acquire` blocks, so status can count the
        queue. Never affects acquisition; removed once the wait ends.
        INFRA-598: the marker's content is the waiter's session, so the
        queue can be counted per seat."""

        try:
            directory = self._waiting_dir(command_class)
            directory.mkdir(mode=0o700, exist_ok=True)
            marker = directory / f"{os.getpid()}-{permit_id}"
            marker.write_text(session_id, encoding="utf-8")
            return marker
        except OSError:
            return None

    def waiting_sessions(self, command_class: str) -> list[str]:
        """INFRA-598: the session of every live queued waiter for
        ``command_class`` (one entry per waiter). A marker whose pid is
        gone (a waiter killed mid-wait) is not counted, and is pruned."""

        _validate_command_class(command_class)
        directory = self._waiting_dir(command_class)
        try:
            names = [path.name for path in directory.iterdir()]
        except OSError:
            return []
        sessions: list[str] = []
        for name in names:
            pid_text, _, _permit = name.partition("-")
            if pid_text.isdigit() and self._pid_alive(int(pid_text)):
                try:
                    sessions.append((directory / name).read_text(encoding="utf-8"))
                except OSError:
                    continue
            else:
                # A killed waiter's leftover: prune it, best effort.
                with suppress(OSError):
                    (directory / name).unlink(missing_ok=True)
        return sessions

    def waiting(self, command_class: str) -> int:
        """INFRA-477: how many live processes are queued for
        ``command_class`` right now. A marker whose pid is gone (a waiter
        killed mid-wait) is not counted, and is pruned."""

        return len(self.waiting_sessions(command_class))

    @contextmanager
    def acquire(
        self,
        command_class: str,
        *,
        session_id: str,
        command: Sequence[str],
        timeout_seconds: float | None,
        poll_interval: float = 0.5,
        declared_class: str | None = None,
        declared_independent: bool = False,
        _start_generic_observer: bool = True,
    ) -> Iterator[PermitLease]:
        """Block (bounded, non-busy sleep) until the permit is free, hold it.

        ``timeout_seconds=None`` waits indefinitely. Otherwise, once
        the deadline passes without acquiring the lock, raises
        :class:`PermitTimeout` carrying the current holder's metadata
        (if the sidecar is readable).

        INFRA-296: ``declared_class`` (one of :data:`DECLARABLE_CLASSES`
        or ``None``) and ``declared_independent`` (the caller asserts an
        isolated worktree whose fixtures, ports and files are
        independent) are recorded as evidence only. Admission is
        serialized exactly as before for every class; the ledger rows
        written here let ``command-permit report`` show whether the
        declaration would have been safe to trust.

        Correction 4e219aa4 P1: ``_start_generic_observer`` is private
        to this module -- :meth:`run` passes ``False`` so no observer
        watching this (long-lived CLI) process's own descendants is
        ever created for the ``run`` path. A direct ``acquire()``
        caller always gets the original generic descendant-of-self
        observer (the default, ``True``), unchanged.

        INFRA-598 finding 1: ``TYPECHECK_CLASS`` ALSO takes a seat
        heavy slot for ``session_id`` -- a typecheck is a heavy
        verification job and must count toward the seat's two
        concurrent heavy slots exactly like a test suite, integration
        run, migration rehearsal or build does. The seat slot is
        acquired FIRST (waiting on it exactly as a normal heavy
        acquirer would if the seat's two slots are already held), then
        the host-wide exclusive typecheck lock; the two nested context
        managers below release them in the reverse order automatically.
        Every other class is unaffected: one exclusive holder,
        host-wide, no seat slot.
        """
        _validate_command_class(command_class)
        if declared_class is not None and declared_class not in DECLARABLE_CLASSES:
            # Refuse before any lock (including a typecheck's seat slot)
            # is taken, so an invalid declaration never records a row.
            raise ValueError(
                f"invalid declared class {declared_class!r}: expected one of "
                f"{sorted(DECLARABLE_CLASSES)}"
            )
        if command_class == TYPECHECK_CLASS:
            deadline = (
                None
                if timeout_seconds is None
                else time.monotonic() + timeout_seconds
            )
            with self._acquire_lock(
                SEAT_COUNTED_CLASS,
                session_id=session_id,
                command=command,
                timeout_seconds=timeout_seconds,
                poll_interval=poll_interval,
                _start_generic_observer=False,
            ):
                remaining = (
                    None
                    if deadline is None
                    else max(deadline - time.monotonic(), 0.0)
                )
                with self._acquire_lock(
                    command_class,
                    session_id=session_id,
                    command=command,
                    timeout_seconds=remaining,
                    poll_interval=poll_interval,
                    declared_class=declared_class,
                    declared_independent=declared_independent,
                    _start_generic_observer=_start_generic_observer,
                ) as lease:
                    yield lease
            return
        with self._acquire_lock(
            command_class,
            session_id=session_id,
            command=command,
            timeout_seconds=timeout_seconds,
            poll_interval=poll_interval,
            declared_class=declared_class,
            declared_independent=declared_independent,
            _start_generic_observer=_start_generic_observer,
        ) as lease:
            yield lease

    @contextmanager
    def _acquire_lock(
        self,
        command_class: str,
        *,
        session_id: str,
        command: Sequence[str],
        timeout_seconds: float | None,
        poll_interval: float = 0.5,
        declared_class: str | None = None,
        declared_independent: bool = False,
        _start_generic_observer: bool = True,
    ) -> Iterator[PermitLease]:
        """The single-lock acquisition :meth:`acquire` dispatches to --
        one exclusive lock for most classes, or one of the caller's own
        seat's slots for :data:`SEAT_COUNTED_CLASS`. See :meth:`acquire`
        for the ``TYPECHECK_CLASS`` nesting on top of this."""
        _validate_command_class(command_class)
        if declared_class is not None and declared_class not in DECLARABLE_CLASSES:
            raise ValueError(
                f"invalid declared class {declared_class!r}: expected one of "
                f"{', '.join(DECLARABLE_CLASSES)}"
            )
        deadline = (
            None if timeout_seconds is None else time.monotonic() + timeout_seconds
        )
        permit_id = uuid.uuid4().hex
        requested_at = self._now().astimezone(UTC)
        requested_monotonic = time.monotonic()
        counted = command_class == SEAT_COUNTED_CLASS
        lock_keys = self._lock_keys(command_class, session_id)
        handle: IO[str] | None = None
        lock_key = command_class
        waiting_marker: Path | None = None
        try:
            while True:
                taken = self._try_lock(lock_keys)
                if taken is not None:
                    handle, lock_key = taken
                    break
                if waiting_marker is None:
                    waiting_marker = self._mark_waiting(
                        command_class, permit_id, session_id
                    )
                if deadline is not None and time.monotonic() >= deadline:
                    if counted:
                        seat_holders = self.holders(
                            command_class, session_id=session_id
                        )
                        holder = seat_holders[0] if seat_holders else None
                    else:
                        holder = self.holder(command_class)
                    self.ledger.append(
                        {
                            "permit_id": permit_id,
                            "event": "timeout",
                            "command_class": command_class,
                            "session_id": session_id,
                            "executable": _executable_basename(command),
                            "pid": os.getpid(),
                            "host": socket.gethostname(),
                            "requested_at": requested_at.isoformat(),
                            "refused_at": self._now().astimezone(UTC).isoformat(),
                            "wait_seconds": round(
                                time.monotonic() - requested_monotonic, 6
                            ),
                            "holder_session_id": (
                                None if holder is None else holder.session_id
                            ),
                            "holder_pid": None if holder is None else holder.pid,
                            "declared_class": declared_class,
                            "declared_independent": bool(declared_independent),
                        }
                    )
                    raise PermitTimeout(command_class, holder) from None
                sleep_for = poll_interval
                if deadline is not None:
                    remaining = max(deadline - time.monotonic(), 0.0)
                    sleep_for = min(poll_interval, remaining)
                time.sleep(sleep_for)
        except BaseException:
            if handle is not None:
                handle.close()
            raise
        finally:
            if waiting_marker is not None:
                with suppress(OSError):
                    waiting_marker.unlink(missing_ok=True)

        slot = int(lock_key.rsplit(".slot-", 1)[1]) if counted else None
        self._write_sidecar(lock_key, session_id=session_id, command=list(command))
        acquired_monotonic = time.monotonic()
        wait_seconds = round(acquired_monotonic - requested_monotonic, 6)
        would_admit = (
            declared_class == OBSERVED_PYTHON_LIGHT and bool(declared_independent)
        )
        admission: AdmissionDecision | None = None
        if self._admission_mode != ADMISSION_SERIALIZED:
            admission = self.admission()
        observer: TreeObserver | None = None
        if _start_generic_observer:
            observer = TreeObserver(os.getpid(), interval=self._sample_interval)
        acquisition = _Acquisition(
            permit_id=permit_id,
            command_class=command_class,
            session_id=session_id,
            command=list(command),
            requested_at=requested_at,
            acquired_monotonic=acquired_monotonic,
            wait_seconds=wait_seconds,
            declared_class=declared_class,
            declared_independent=bool(declared_independent),
            would_admit_concurrently=would_admit,
            observer=observer,
            slot=slot,
        )
        self.ledger.append(
            {
                **acquisition.identity(),
                "event": "acquired",
                "executable": _executable_basename(command),
                "pid": os.getpid(),
                "host": socket.gethostname(),
                "requested_at": requested_at.isoformat(),
                "acquired_at": self._now().astimezone(UTC).isoformat(),
                "wait_seconds": wait_seconds,
                "declared_class": declared_class,
                "declared_independent": bool(declared_independent),
                "would_admit_concurrently": would_admit,
                "admission_mode_requested": self._admission_mode,
                "admission_mode_effective": (
                    ADMISSION_SEAT_COUNTED if counted else ADMISSION_SERIALIZED
                ),
                "admission_refusal": (
                    None if admission is None else admission.reason
                ),
                "bounds": self._bounds.as_dict(),
                "policy_id": self._bounds.policy_id,
            }
        )
        if observer is not None:
            observer.start()
        lease = PermitLease(self, command_class, handle, acquisition, lock_key)
        try:
            yield lease
        finally:
            lease.release()

    def run(
        self,
        command_class: str,
        argv: Sequence[str],
        *,
        session_id: str,
        cwd: Path | str | None = None,
        timeout_seconds: float | None = None,
        env: Mapping[str, str] | None = None,
        declared_class: str | None = None,
        declared_independent: bool = False,
    ) -> int:
        """Run ``argv`` while holding the ``command_class`` permit.

        The permit is held for the entire subprocess lifetime
        (stdout/stderr inherited) and always released afterward,
        including when launching the subprocess raises (e.g. a missing
        executable) or the caller is interrupted. ``timeout_seconds``
        bounds waiting for the permit itself, exactly as in
        :meth:`acquire`; it does not bound the subprocess.

        INFRA-296 P1: the subprocess is launched with
        :class:`subprocess.Popen` so its pid is known immediately, and
        the held lease's :class:`TreeObserver` is created (correction
        4e219aa4: not merely redirected -- ``acquire`` starts none at
        all for this path) onto that specific child pid's own tree
        (root inclusive) rather than the long-lived CLI parent's
        descendants -- a run only counts as measured when the wrapped
        process itself was actually observed alive, and a failed
        launch always releases with no observer to have seen anything.

        Correction 4e219aa4 P6: once the wrapped process has actually
        launched, its class permit must cover its complete lifetime.
        On ``KeyboardInterrupt``, cancellation, or any other exception
        while waiting, :func:`_terminate_and_reap` terminates (then
        kills, after a short grace period) and reaps the wrapped child
        BEFORE the exception reaches :meth:`acquire`'s ``finally`` and
        releases the class permit -- restoring the cleanup
        ``subprocess.run`` itself would have done, which the move to a
        bare ``Popen`` had dropped.
        """
        with self.acquire(
            command_class,
            session_id=session_id,
            command=list(argv),
            timeout_seconds=timeout_seconds,
            declared_class=declared_class,
            declared_independent=declared_independent,
            _start_generic_observer=False,
        ) as lease:
            process = subprocess.Popen(list(argv), cwd=cwd, env=env)
            try:
                # Correction 4e219aa4 P6: the whole span from a
                # successful launch to the return -- not merely
                # ``process.wait()`` -- is covered. A real
                # ``KeyboardInterrupt`` can land at any bytecode
                # boundary, including inside observer setup, so the
                # cleanup below must run for ANY exception here, not
                # only one raised specifically while waiting.
                lease._observe_wrapped_process(process.pid, list(argv))
                returncode = process.wait()
            except BaseException:
                _terminate_and_reap(process)
                raise
            lease.annotate(exit_code=int(returncode))
            return returncode

    def _write_sidecar(
        self, lock_key: str, *, session_id: str, command: list[str]
    ) -> None:
        payload = {
            "pid": os.getpid(),
            "session_id": session_id,
            "command": command,
            "acquired_at": self._now().astimezone(UTC).isoformat(),
            "host": socket.gethostname(),
        }
        sidecar = self._sidecar_path(lock_key)
        tmp = sidecar.with_name(sidecar.name + ".tmp")
        tmp.write_text(json.dumps(payload), encoding="utf-8")
        tmp.replace(sidecar)

    def _release(
        self,
        lock_key: str,
        handle: IO[str],
        acquisition: _Acquisition | None = None,
        annotations: dict[str, Any] | None = None,
    ) -> None:
        # Evidence first, while the permit is still held, so the ledger
        # never shows the next holder acquiring before this release.
        if acquisition is not None:
            # Correction 4e219aa4 P1: a ``run`` acquisition that never
            # reached a successful launch carries no observer at all
            # (see ``CommandPermits.acquire``'s ``_start_generic_observer``
            # and ``PermitLease._observe_wrapped_process``) -- treat
            # that as the null tree rather than starting one now, so a
            # failed launch can never pick up an unrelated process this
            # (long-lived) caller happens to own between acquire and
            # release.
            observed = (
                acquisition.observer.stop()
                if acquisition.observer is not None
                else ObservedTree(
                    peak_rss_bytes=0,
                    peak_process_count=0,
                    samples=0,
                    heavy_descendants=(),
                )
            )
            observed_class = classify_observation(
                observed,
                declared_independent=acquisition.declared_independent,
                bounds=self._bounds,
                command=acquisition.command,
            )
            self.ledger.append(
                {
                    **acquisition.identity(),
                    "event": "released",
                    "executable": _executable_basename(acquisition.command),
                    "released_at": self._now().astimezone(UTC).isoformat(),
                    "wait_seconds": acquisition.wait_seconds,
                    "duration_seconds": round(
                        time.monotonic() - acquisition.acquired_monotonic, 6
                    ),
                    "declared_class": acquisition.declared_class,
                    "declared_independent": acquisition.declared_independent,
                    "would_admit_concurrently": acquisition.would_admit_concurrently,
                    "observed": observed.as_dict(),
                    "observed_class": observed_class,
                    "misadmission": (
                        acquisition.would_admit_concurrently
                        and observed_class != OBSERVED_PYTHON_LIGHT
                    ),
                    "bounds": self._bounds.as_dict(),
                    "policy_id": self._bounds.policy_id,
                    **(annotations or {}),
                }
            )
        # Still holding ``lock_key``: nobody else can have rewritten this
        # sidecar, so removing it never erases another holder's record.
        with suppress(FileNotFoundError):
            self._sidecar_path(lock_key).unlink()
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        finally:
            handle.close()


# --- INFRA-296 evidence: measurement, classification, ledger, report ------


@dataclass(frozen=True)
class ClassificationBounds:
    """Bytes/process bounds for :func:`classify_observation`.

    Defaults mirror ``ThroughputPolicy.verification_classification``
    (1 GiB light RSS, 8 live descendants, 2 GiB heavy RSS).
    """

    light_rss_bytes: int = _GIB
    light_process_cap: int = 8
    heavy_rss_bytes: int = 2 * _GIB

    @classmethod
    def from_policy(cls, classification: Any) -> ClassificationBounds:
        """Build from a ``VerificationClassification`` policy model."""
        return cls(
            light_rss_bytes=int(float(classification.light_rss_gib) * _GIB),
            light_process_cap=int(classification.light_process_cap),
            heavy_rss_bytes=int(float(classification.heavy_rss_gib) * _GIB),
        )

    def as_dict(self) -> dict[str, int]:
        return {
            "light_rss_bytes": self.light_rss_bytes,
            "light_process_cap": self.light_process_cap,
            "heavy_rss_bytes": self.heavy_rss_bytes,
        }

    @property
    def policy_id(self) -> str:
        """INFRA-296 P4: a stable identity for these bounds under the
        current classification semantics -- a sha256 of the bounds
        plus :data:`POLICY_SEMANTICS_VERSION`. Two
        :class:`ClassificationBounds` with the same numbers (in the
        same process or a different one, now or later) always hash to
        the same ``policy_id``, so admission can tell current evidence
        apart from evidence gathered under a bounds revision that has
        since changed -- without needing to persist the bounds object
        itself anywhere but the ledger row.
        """
        payload = json.dumps(
            {"semantics_version": POLICY_SEMANTICS_VERSION, **self.as_dict()},
            sort_keys=True,
        )
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class ObservedTree:
    """What the holder's descendant tree actually did while held."""

    peak_rss_bytes: int
    peak_process_count: int
    samples: int
    heavy_descendants: tuple[str, ...]

    @property
    def measured(self) -> bool:
        """INFRA-296 P1: a tree only counts as measured when at least
        one sample actually found a live process to account for --
        never merely because a sample was attempted. The old rule
        (``samples > 0``) was always true (:meth:`TreeObserver.stop`
        unconditionally takes one final sample), so a short-lived,
        vanished or never-launched command's all-empty samples were
        indistinguishable from a genuinely observed tree."""
        return self.peak_process_count > 0

    def as_dict(self) -> dict[str, Any]:
        return {
            "peak_rss_bytes": self.peak_rss_bytes,
            "peak_process_count": self.peak_process_count,
            "samples": self.samples,
            "heavy_descendants": list(self.heavy_descendants),
        }


def heavy_executable(name: str | None, cmdline: Sequence[str]) -> str | None:
    """The heavy executable a process is, or ``None``.

    A process is a Node/TypeScript/Vitest worker when its executable
    name or ``argv[0]`` basename is in :data:`HEAVY_EXECUTABLES`, or
    when any later argv token is a ``tsc``/``vitest`` script (the
    ``node node_modules/.bin/vitest`` and ``sh .../bin/vitest`` shim
    shapes). The most specific match wins, so a shim is labelled
    ``vitest``, not ``sh`` or ``node``.
    """

    script: str | None = None
    executable: str | None = None
    for index, part in enumerate(cmdline):
        base = os.path.basename(str(part))
        if index == 0:
            if base in HEAVY_EXECUTABLES:
                executable = base
        elif base in {"tsc", "vitest"}:
            script = base
            break
    if script is not None:
        return script
    if executable is not None:
        return executable
    if name and os.path.basename(str(name)) in HEAVY_EXECUTABLES:
        return os.path.basename(str(name))
    return None


def is_heavy_process(name: str | None, cmdline: Sequence[str]) -> bool:
    """True when :func:`heavy_executable` names a Node/TypeScript/Vitest
    worker."""

    return heavy_executable(name, cmdline) is not None


def _sample_processes(
    members: Sequence[psutil.Process],
) -> tuple[int, int, tuple[str, ...]]:
    rss = 0
    count = 0
    heavy: list[str] = []
    for member in members:
        try:
            if member.status() == psutil.STATUS_ZOMBIE:
                continue
            rss += int(member.memory_info().rss)
            count += 1
            name = member.name()
            cmdline = member.cmdline()
        except (OSError, psutil.Error):
            continue
        label = heavy_executable(name, cmdline)
        if label is not None:
            heavy.append(label)
    return rss, count, tuple(heavy)


def sample_descendants(
    root_pid: int,
) -> tuple[int, int, tuple[str, ...]]:
    """One sample of ``root_pid``'s descendants: (rss bytes, live count,
    heavy executable basenames seen). Never raises for vanished
    processes; a root that cannot be inspected reads as empty. This is
    the generic sampler used by a plain :meth:`CommandPermits.acquire`
    (no specific wrapped child known): it watches whatever the calling
    process itself spawns while holding the permit."""

    try:
        root = psutil.Process(root_pid)
        members = root.children(recursive=True)
    except (OSError, psutil.Error):
        return 0, 0, ()
    return _sample_processes(members)


def sample_wrapped_process(pid: int) -> tuple[int, int, tuple[str, ...]]:
    """One sample of the wrapped command's OWN process plus its
    descendants (root inclusive) -- unlike :func:`sample_descendants`,
    which counts only a parent's children and would never see a
    childless leaf command at all. :meth:`CommandPermits.run` uses
    this once it knows the wrapped subprocess's real pid (INFRA-296
    P1): observation identity must cover the process that was
    ACTUALLY wrapped, not the long-lived CLI parent's descendants.
    Never raises for a vanished process; reads as empty."""

    try:
        root = psutil.Process(pid)
        if root.status() == psutil.STATUS_ZOMBIE:
            return 0, 0, ()
        members = [root, *root.children(recursive=True)]
    except (OSError, psutil.Error):
        return 0, 0, ()
    return _sample_processes(members)


class TreeObserver:
    """Sample ``root_pid``'s descendant tree on a daemon thread until
    stopped; :meth:`stop` returns the peak observation. One sample is
    taken synchronously in :meth:`start` (before the daemon thread even
    spins up) and one final sample is taken at stop, so short-lived
    trees have the best possible chance of being seen -- but per
    INFRA-296 P1, ``measured`` (see :attr:`ObservedTree.measured`)
    still requires one of those samples to have actually found a live
    process, not merely to have run."""

    def __init__(
        self,
        root_pid: int,
        *,
        interval: float = 0.25,
        sampler: Callable[[int], tuple[int, int, tuple[str, ...]]] | None = None,
    ) -> None:
        self._root_pid = root_pid
        self._interval = max(float(interval), 0.01)
        self._sampler = sampler or sample_descendants
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self._peak_rss = 0
        self._peak_count = 0
        self._samples = 0
        self._heavy: dict[str, None] = {}

    def _observe_once(self) -> None:
        rss, count, heavy = self._sampler(self._root_pid)
        with self._lock:
            self._samples += 1
            self._peak_rss = max(self._peak_rss, rss)
            self._peak_count = max(self._peak_count, count)
            for label in heavy:
                if len(self._heavy) < 32:
                    self._heavy.setdefault(label, None)

    def _loop(self) -> None:
        while not self._stop.is_set():
            self._observe_once()
            self._stop.wait(self._interval)

    def start(self) -> None:
        if self._thread is not None:
            return
        # A synchronous sample right now, before the daemon thread even
        # gets scheduled, gives a wrapped process that exits within the
        # first scheduling quantum the best chance of being seen at all.
        self._observe_once()
        self._thread = threading.Thread(
            target=self._loop, name="permit-tree-observer", daemon=True
        )
        self._thread.start()

    def stop(self) -> ObservedTree:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=max(self._interval * 4, 1.0))
        self._observe_once()
        with self._lock:
            return ObservedTree(
                peak_rss_bytes=self._peak_rss,
                peak_process_count=self._peak_count,
                samples=self._samples,
                heavy_descendants=tuple(self._heavy),
            )


def classify_observation(
    observed: ObservedTree | None,
    *,
    declared_independent: bool,
    bounds: ClassificationBounds,
    command: Sequence[str] | None = None,
) -> str:
    """Name the resource class a held permit ACTUALLY used.

    ``heavy_node``: the wrapped command's own executable identity is a
    known heavy runner (INFRA-296 P1: checked from ``command`` --
    basename of argv[0] / a ``tsc``/``vitest`` script token --
    regardless of what was or wasn't observed, since a sub-250ms
    Node/TypeScript/Vitest command must never read as light just
    because the sampler raced and lost); OR any Node/TypeScript/Vitest
    descendant was observed; OR peak tree RSS is above
    ``bounds.heavy_rss_bytes``. ``python_light``: no heavy executable
    or descendant, peak RSS at or under ``bounds.light_rss_bytes``,
    peak live descendants at or under ``bounds.light_process_cap``,
    the tree was actually measured (see
    :attr:`ObservedTree.measured`), AND the caller declared an
    isolated worktree with independent fixtures -- per-worktree
    ownership alone never proves independence. ``python_other``: every
    other measured tree. ``unmeasured``: no wrapped descendant was
    ever observed (including a failed launch).
    """

    if command and heavy_executable(None, command) is not None:
        return OBSERVED_HEAVY_NODE
    if observed is None or not observed.measured:
        return OBSERVED_UNMEASURED
    if observed.heavy_descendants or observed.peak_rss_bytes > bounds.heavy_rss_bytes:
        return OBSERVED_HEAVY_NODE
    if (
        declared_independent
        and observed.peak_rss_bytes <= bounds.light_rss_bytes
        and observed.peak_process_count <= bounds.light_process_cap
    ):
        return OBSERVED_PYTHON_LIGHT
    return OBSERVED_PYTHON_OTHER


@dataclass
class _Acquisition:
    permit_id: str
    command_class: str
    session_id: str
    command: list[str]
    requested_at: datetime
    acquired_monotonic: float
    wait_seconds: float
    declared_class: str | None
    declared_independent: bool
    would_admit_concurrently: bool
    observer: TreeObserver | None
    #: INFRA-598: the seat slot held (counted class only).
    slot: int | None = None

    def identity(self) -> dict[str, Any]:
        identity: dict[str, Any] = {
            "permit_id": self.permit_id,
            "command_class": self.command_class,
            "session_id": self.session_id,
        }
        if self.slot is not None:
            identity["slot"] = self.slot
        return identity


@dataclass(frozen=True)
class LedgerSnapshot:
    """INFRA-296 P3: one coherent read of the ledger's tail, plus the
    bookkeeping a bounded-read test needs to prove ``read`` did not
    scan the whole file."""

    rows: list[dict[str, Any]]
    rows_skipped: int
    lines_read: int
    bytes_read: int
    truncated_tail: bool = False


def _is_number(value: Any) -> bool:
    """INFRA-296 correction 4e219aa4 P3: a row field only counts as a
    number for aggregation when it is finite AND within
    :data:`_SAFE_NUMBER_BOUND`. A JSON exponent like ``1e1000000``
    parses to ``float('inf')`` without raising, and a merely-huge
    finite float (``1e300``) converts to an enormous-but-valid ``int``
    without raising either -- both previously reached
    :func:`summarize_evidence`/:func:`permit_report`, where the first
    raised ``OverflowError`` converting to ``int`` and the second
    produced nonsense evidence. Rejecting both here means the row is
    skipped (``rows_skipped``) instead."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    if isinstance(value, float) and not math.isfinite(value):
        return False
    return -_SAFE_NUMBER_BOUND <= value <= _SAFE_NUMBER_BOUND


def _row_types_are_sane(row: dict[str, Any]) -> bool:
    """INFRA-296 P3: a well-formed JSON row can still carry a field of
    the wrong type (e.g. a hand-edited or corrupted ``wait_seconds``
    string). Reject those here, once, so no downstream numeric/
    container conversion in :func:`summarize_evidence` or
    :func:`evaluate_admission` can raise."""

    for field_name in ("wait_seconds", "duration_seconds"):
        if field_name in row and row[field_name] is not None and not _is_number(
            row[field_name]
        ):
            return False
    observed = row.get("observed")
    if observed is not None:
        if not isinstance(observed, dict):
            return False
        for field_name in ("peak_rss_bytes", "peak_process_count", "samples"):
            if field_name in observed and observed[field_name] is not None and (
                not _is_number(observed[field_name])
            ):
                return False
        heavy = observed.get("heavy_descendants")
        if heavy is not None and not isinstance(heavy, list):
            return False
    bounds = row.get("bounds")
    if bounds is not None and not isinstance(bounds, dict):
        return False
    policy_id = row.get("policy_id")
    return policy_id is None or isinstance(policy_id, str)


def _write_all(fd: int, data: bytes) -> None:
    """INFRA-296 correction 4e219aa4 P2: retry until every byte of
    ``data`` has been written to ``fd``, instead of trusting a single
    ``os.write`` call's return count. Looping like this is only safe
    when the caller guarantees nothing else can interleave a fragment
    into the same visible stream between retries -- true both under
    :class:`PermitEvidenceLedger`'s exclusive publication lock and for
    a private, not-yet-renamed spool temp file that nothing else can
    open. Raises :class:`OSError` if a write ever makes zero progress
    without raising on its own (treated as a failed publication by the
    caller, exactly like any other write failure)."""
    view = memoryview(data)
    total = 0
    length = len(view)
    while total < length:
        written = os.write(fd, view[total:])
        if written <= 0:
            raise OSError("os.write made no progress writing evidence")
        total += written


class PermitEvidenceLedger:
    """Append-only JSONL evidence next to the permit locks.

    INFRA-296 P2: :meth:`append` never blocks indefinitely -- it polls
    a shared publication lock (``LOCK_NB``) up to ``lock_timeout`` and
    otherwise falls back to a lock-free write. INFRA-296 P3:
    :meth:`read`/:meth:`read_snapshot` scan backward from the end of
    the file in fixed blocks, so ``limit`` bounds bytes/lines actually
    read. Malformed lines (and well-formed rows with malformed field
    types) are skipped and counted rather than failing the report. A
    write failure is logged, never raised: the permit must never be
    the reason a verification cannot run.

    Correction 4e219aa4 P2: a single ``os.write`` return value is
    never trusted as "the whole line landed". While the exclusive
    publication lock is held, :meth:`_write_line_locked` retries until
    every byte is written -- safe because the lock rules out any
    other writer interleaving a fragment. Without the lock,
    :meth:`_write_line_deferred` never touches the shared ledger file
    at all: it writes the complete line to a private temp file (using
    the same retry-until-complete loop -- safe because nothing else
    can see this path before the rename that publishes it) and
    ``os.rename``s it into the per-row spool directory
    (``evidence.jsonl.d/``), which is atomic on the same filesystem.
    A reader can therefore never observe a partial or interleaved row
    from either path. The spool is folded into the ledger file (and
    bounded, evicting its own oldest entries under sustained
    contention) under the lock on the next successful locked append,
    or opportunistically -- never waiting for the lock -- by a read.
    """

    def __init__(
        self, path: Path, *, lock_timeout: float = DEFAULT_EVIDENCE_LOCK_TIMEOUT
    ) -> None:
        self.path = Path(path)
        self._lock_path = self.path.with_name(self.path.name + ".lock")
        self._lock_timeout = max(float(lock_timeout), 0.0)
        self._spool_dir = self.path.with_name(
            self.path.name + EVIDENCE_SPOOL_DIRNAME_SUFFIX
        )

    def append(self, row: Mapping[str, Any]) -> str:
        """Append one complete JSON line. Returns
        :data:`PUBLICATION_OK`, :data:`PUBLICATION_DEFERRED` (the
        shared lock was contended within ``lock_timeout``, so a
        lock-free fallback write was used instead -- the row itself
        still carries this outcome for the reader), or
        :data:`PUBLICATION_FAILED` (the write itself raised, logged
        and swallowed)."""

        payload = dict(row)
        lock_handle: IO[str] | None = None
        locked = False
        deadline = time.monotonic() + self._lock_timeout
        try:
            lock_handle = self._lock_path.open("a+", encoding="utf-8")
            while True:
                try:
                    fcntl.flock(lock_handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    locked = True
                    break
                except (BlockingIOError, InterruptedError):
                    if time.monotonic() >= deadline:
                        break
                    time.sleep(min(0.01, max(deadline - time.monotonic(), 0.0)))
        except OSError:
            lock_handle = None

        publication = PUBLICATION_OK if locked else PUBLICATION_DEFERRED
        payload["evidence_publication"] = publication
        encoded = (json.dumps(payload, sort_keys=True) + "\n").encode("utf-8")
        try:
            if locked:
                self._fold_spool_locked()
                self._rotate_if_needed(len(encoded))
                self._write_line_locked(encoded)
            else:
                self._write_line_deferred(encoded)
        except OSError as error:
            _LOG.warning("permit evidence not recorded at %s: %s", self.path, error)
            publication = PUBLICATION_FAILED
        finally:
            if lock_handle is not None:
                if locked:
                    with suppress(OSError):
                        fcntl.flock(lock_handle.fileno(), fcntl.LOCK_UN)
                lock_handle.close()
        return publication

    def _rotate_if_needed(self, incoming_bytes: int) -> None:
        """INFRA-296 P5: bounded retention. A single rotation to
        ``evidence.jsonl.1`` is enough because the reader only ever
        covers the current file. Only attempted while holding the
        publication lock, to avoid two processes racing the rotate.
        Called after :meth:`_fold_spool_locked`, so a ledger that grew
        past the bound purely from folded deferred rows still rotates."""
        try:
            size = self.path.stat().st_size
        except OSError:
            return
        if size + incoming_bytes <= MAX_LEDGER_BYTES:
            return
        rotated = self.path.with_name(self.path.name + ".1")
        with suppress(OSError):
            os.replace(self.path, rotated)

    def _write_line_locked(self, encoded: bytes) -> None:
        """INFRA-296 correction 4e219aa4 P2: append one complete line
        while holding the exclusive publication lock. A short
        ``os.write`` is retried for the remaining bytes rather than
        trusted as complete -- safe here specifically because the
        lock rules out any other writer's line landing in between."""
        fd = os.open(str(self.path), os.O_RDWR | os.O_CREAT | os.O_APPEND, 0o600)
        original_size = os.lseek(fd, 0, os.SEEK_END)
        try:
            _write_all(fd, encoded)
            os.fsync(fd)
        except OSError:
            # A short write followed by an error must not leave a
            # visible fragment for the next JSON line to attach to.
            with suppress(OSError):
                os.ftruncate(fd, original_size)
                os.fsync(fd)
            raise
        finally:
            os.close(fd)

    def _write_line_deferred(self, encoded: bytes) -> None:
        """INFRA-296 correction 4e219aa4 P2: the lock-free fallback
        never appends to the shared ledger file -- instead it writes
        the complete line to a private temp file (retry-until-complete
        is safe here too: nothing else can open this exact path before
        the rename below makes it visible) and ``os.rename``s it into
        the spool directory. The rename is atomic on the same
        filesystem, so a reader only ever sees a whole row or nothing.
        Bounded immediately afterward so sustained contention (every
        append deferred) cannot grow the spool without limit."""
        spool_dir = self._spool_dir
        spool_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        row_id = f"{time.time_ns():020d}-{uuid.uuid4().hex}"
        tmp_path = spool_dir / f".{row_id}.tmp"
        final_path = spool_dir / f"{row_id}.jsonl"
        fd = os.open(
            str(tmp_path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600
        )
        try:
            _write_all(fd, encoded)
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(str(tmp_path), str(final_path))
        self._bound_spool(spool_dir)

    @staticmethod
    def _bound_spool(spool_dir: Path) -> None:
        """INFRA-296 correction 4e219aa4 P4: cap the spool directory
        itself (bytes and file count), evicting its OLDEST entries
        first -- filenames are ``time_ns``-prefixed, so lexicographic
        order is submission order. Sustained lock contention that
        defers every single append would otherwise grow this
        directory without bound, defeating the retention the ledger's
        own rotation provides on the locked path. Best-effort: a race
        with another writer's own eviction or fold is tolerated."""
        try:
            entries = sorted(spool_dir.glob("*.jsonl"))
        except OSError:
            return
        sized: list[tuple[Path, int]] = []
        for entry in entries:
            try:
                sized.append((entry, entry.stat().st_size))
            except OSError:
                continue
        total = sum(size for _, size in sized)
        index = 0
        while index < len(sized) and (
            total > MAX_SPOOL_BYTES or len(sized) - index > MAX_SPOOL_FILES
        ):
            entry, size = sized[index]
            with suppress(OSError):
                entry.unlink()
            total -= size
            index += 1

    def _fold_spool_locked(self) -> None:
        """INFRA-296 correction 4e219aa4 P2: must only be called while
        already holding the exclusive publication lock. Appends every
        completed spooled row (``*.jsonl``, never the ``.tmp`` files a
        writer is still producing) into the ledger file, in filename
        order (submission order, since filenames are ``time_ns``
        prefixed), then removes each folded file. Best-effort: an
        entry that cannot be read or removed is left for the next
        fold rather than raising."""
        try:
            entries = sorted(self._spool_dir.glob("*.jsonl"))
        except OSError:
            return
        if not entries:
            return
        for entry in entries:
            try:
                data = entry.read_bytes()
            except OSError:
                continue
            if not data:
                continue
            try:
                self._write_line_locked(data)
            except OSError as error:
                _LOG.warning(
                    "deferred permit evidence not folded at %s: %s", entry, error
                )
                return
            with suppress(OSError):
                entry.unlink()

    def _fold_spool_best_effort(self) -> None:
        """INFRA-296 correction 4e219aa4 P2: used by a read, which must
        never wait for the publication lock. Folds the spool into the
        ledger only if the lock happens to be free right now; otherwise
        does nothing (the spooled rows remain readable on their own
        merits -- see :meth:`read_snapshot` -- and will be folded by a
        future locked append or a later, uncontended read)."""
        if not self._spool_dir.exists():
            return
        try:
            lock_handle = self._lock_path.open("a+", encoding="utf-8")
        except OSError:
            return
        try:
            try:
                fcntl.flock(lock_handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except (BlockingIOError, OSError):
                return
            try:
                self._fold_spool_locked()
            finally:
                with suppress(OSError):
                    fcntl.flock(lock_handle.fileno(), fcntl.LOCK_UN)
        finally:
            lock_handle.close()

    def read(self, *, limit: int = DEFAULT_REPORT_LIMIT) -> list[dict[str, Any]]:
        return self.read_snapshot(limit=limit).rows

    def read_snapshot(
        self, *, limit: int = DEFAULT_REPORT_LIMIT
    ) -> LedgerSnapshot:
        """INFRA-296 P3: the last ``limit`` well-formed rows, read by
        seeking from the end of the file and scanning backward in
        fixed blocks -- bytes/lines actually read stay proportional to
        ``limit``, never to the file's total history.

        Correction 4e219aa4 P3: bounded independent of newline count
        too -- an oversized or unterminated final row can no longer
        force reading the whole file, because the backward scan also
        stops once it has read ``limit * MAX_ROW_BYTES`` bytes. When
        that budget (rather than having found enough newlines) is what
        stopped the scan, the dropped leading fragment is counted as a
        skipped/truncated row (``rows_skipped``, ``truncated_tail``)
        instead of silently vanishing.
        """

        if limit < 1:
            raise ValueError("limit must be at least 1")
        self._fold_spool_best_effort()
        byte_budget = limit * MAX_ROW_BYTES
        truncated_tail = False
        try:
            with self.path.open("rb") as handle:
                handle.seek(0, os.SEEK_END)
                pos = handle.tell()
                data = b""
                bytes_read = 0
                while pos > 0:
                    if bytes_read >= byte_budget:
                        truncated_tail = True
                        break
                    read_size = min(_READ_BLOCK_BYTES, pos, byte_budget - bytes_read)
                    pos -= read_size
                    handle.seek(pos)
                    block = handle.read(read_size)
                    bytes_read += len(block)
                    data = block + data
                    if data.count(b"\n") > limit:
                        break
        except OSError:
            return LedgerSnapshot(rows=[], rows_skipped=0, lines_read=0, bytes_read=0)

        lines = data.split(b"\n")
        dropped_fragment = False
        if pos > 0:
            # The file continues before what we've read; the first
            # fragment's true start is further back and was never
            # read, so it cannot be a complete line -- drop it rather
            # than guess.
            lines = lines[1:]
            dropped_fragment = True
        if lines and lines[-1] == b"":
            lines = lines[:-1]  # trailing newline
        tail = lines[-limit:]

        rows: list[dict[str, Any]] = []
        skipped = 0
        if truncated_tail and dropped_fragment:
            # The dropped fragment wasn't merely "the rest of history"
            # available on request -- the byte budget, not the
            # newline count, is what stopped the scan, so this is
            # evidence of a row that exceeded MAX_ROW_BYTES outright.
            skipped += 1
        for raw in tail:
            text = raw.decode("utf-8", errors="replace").strip()
            if not text:
                continue
            try:
                parsed = json.loads(text)
            except json.JSONDecodeError:
                skipped += 1
                continue
            if not (isinstance(parsed, dict) and "event" in parsed):
                skipped += 1
                continue
            if not _row_types_are_sane(parsed):
                skipped += 1
                continue
            rows.append(parsed)
        return LedgerSnapshot(
            rows=rows,
            rows_skipped=skipped,
            lines_read=len(tail),
            bytes_read=bytes_read,
            truncated_tail=truncated_tail,
        )


@dataclass(frozen=True)
class AdmissionDecision:
    """The typed outcome of asking for a verification admission mode.

    ``effective`` is always ``serialized`` in this runtime. ``reason``
    is ``None`` only when ``serialized`` was requested; a request for
    ``resource_classified`` is refused with one of
    ``insufficient_light_evidence`` (fewer than ``required_light_runs``
    measured, correctly declared light runs under the CURRENT policy),
    ``policy_mismatch`` (INFRA-296 P4: there would have been enough
    qualifying evidence, but it was recorded under a different
    ``policy_id`` -- e.g. before the bounds were tightened -- so it
    cannot authorize the current decision), ``heavy_incidence_among_light``
    (a declared-light run under the current policy was observed heavy
    or otherwise non-light), or ``relaxed_admission_not_implemented``
    (the evidence bar is met but this runtime never relaxes).
    """

    requested: str
    effective: str
    reason: str | None
    light_runs: int
    misadmissions: int
    required_light_runs: int
    policy_id: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "requested": self.requested,
            "effective": self.effective,
            "reason": self.reason,
            "light_runs": self.light_runs,
            "misadmissions": self.misadmissions,
            "required_light_runs": self.required_light_runs,
            "policy_id": self.policy_id,
        }


def evaluate_admission(
    requested: str,
    rows: Sequence[Mapping[str, Any]],
    *,
    min_light_runs: int,
    policy_id: str | None = None,
) -> AdmissionDecision:
    """Decide the effective admission mode from ledger evidence.

    INFRA-296 P4: only rows whose ``policy_id`` matches ``policy_id``
    (the CURRENT classification bounds' identity) count toward
    ``light_runs``/``misadmissions``. A row with an absent, malformed
    or mismatched ``policy_id`` -- including every legacy row recorded
    before this field existed -- is readable but never authorizes
    ``resource_classified`` admission on its own.
    """

    light_runs = 0
    misadmissions = 0
    stale_light_runs = 0
    for row in rows:
        if row.get("event") != "released":
            continue
        if not row.get("would_admit_concurrently"):
            continue
        row_policy = row.get("policy_id")
        matches = (
            policy_id is not None
            and isinstance(row_policy, str)
            and row_policy == policy_id
        )
        if row.get("misadmission"):
            if matches:
                misadmissions += 1
            continue
        if row.get("observed_class") == OBSERVED_PYTHON_LIGHT:
            if matches:
                light_runs += 1
            else:
                stale_light_runs += 1
    if requested == ADMISSION_SERIALIZED:
        reason = None
    elif misadmissions > 0:
        reason = "heavy_incidence_among_light"
    elif light_runs < min_light_runs:
        reason = (
            "policy_mismatch"
            if stale_light_runs >= min_light_runs
            else "insufficient_light_evidence"
        )
    else:
        reason = "relaxed_admission_not_implemented"
    return AdmissionDecision(
        requested=requested,
        effective=ADMISSION_SERIALIZED,
        reason=reason,
        light_runs=light_runs,
        misadmissions=misadmissions,
        required_light_runs=int(min_light_runs),
        policy_id=policy_id,
    )


def _distribution(values: Sequence[float]) -> dict[str, float | int | None]:
    if not values:
        return {"count": 0, "min": None, "median": None, "max": None, "total": 0}
    return {
        "count": len(values),
        "min": min(values),
        "median": statistics.median(values),
        "max": max(values),
        "total": sum(values),
    }


@dataclass
class _ClassSummary:
    acquisitions: int = 0
    releases: int = 0
    timeouts: int = 0
    waits: list[float] = field(default_factory=list)
    durations: list[float] = field(default_factory=list)
    peak_rss: list[int] = field(default_factory=list)
    peak_processes: list[int] = field(default_factory=list)
    heavy_incidence: int = 0
    observed: dict[str, int] = field(
        default_factory=lambda: dict.fromkeys(OBSERVED_CLASSES, 0)
    )
    declared: dict[str, int] = field(default_factory=dict)
    would_admit_concurrently: int = 0
    misadmissions: int = 0
    acquired_ids: set[str] = field(default_factory=set)
    released_ids: set[str] = field(default_factory=set)

    def as_dict(self) -> dict[str, Any]:
        return {
            "acquisitions": self.acquisitions,
            "releases": self.releases,
            "timeouts": self.timeouts,
            "unreleased": len(self.acquired_ids - self.released_ids),
            "wait_seconds": _distribution(self.waits),
            "duration_seconds": _distribution(self.durations),
            "peak_rss_bytes": _distribution(self.peak_rss),
            "peak_process_count": _distribution(self.peak_processes),
            "heavy_incidence": self.heavy_incidence,
            "observed": dict(self.observed),
            "declared": dict(sorted(self.declared.items())),
            "would_admit_concurrently": self.would_admit_concurrently,
            "misadmissions": self.misadmissions,
        }


def summarize_evidence(
    rows: Sequence[Mapping[str, Any]],
    *,
    command_class: str | None = None,
) -> dict[str, dict[str, Any]]:
    """Per-command-class summary of ledger rows (see ``_ClassSummary``)."""

    summaries: dict[str, _ClassSummary] = {}
    for row in rows:
        klass = str(row.get("command_class", ""))
        if not klass or (command_class is not None and klass != command_class):
            continue
        summary = summaries.setdefault(klass, _ClassSummary())
        event = row.get("event")
        permit_id = str(row.get("permit_id", ""))
        if event == "acquired":
            summary.acquisitions += 1
            summary.acquired_ids.add(permit_id)
            summary.waits.append(float(row.get("wait_seconds", 0.0)))
            declared = row.get("declared_class")
            key = "none" if declared is None else str(declared)
            summary.declared[key] = summary.declared.get(key, 0) + 1
            if row.get("would_admit_concurrently"):
                summary.would_admit_concurrently += 1
        elif event == "released":
            summary.releases += 1
            summary.released_ids.add(permit_id)
            summary.durations.append(float(row.get("duration_seconds", 0.0)))
            observed = row.get("observed") or {}
            if isinstance(observed, Mapping) and observed.get("samples"):
                summary.peak_rss.append(int(observed.get("peak_rss_bytes", 0)))
                summary.peak_processes.append(
                    int(observed.get("peak_process_count", 0))
                )
                if observed.get("heavy_descendants"):
                    summary.heavy_incidence += 1
            observed_class = str(row.get("observed_class", OBSERVED_UNMEASURED))
            summary.observed[observed_class] = (
                summary.observed.get(observed_class, 0) + 1
            )
            if row.get("misadmission"):
                summary.misadmissions += 1
        elif event == "timeout":
            summary.timeouts += 1
            summary.waits.append(float(row.get("wait_seconds", 0.0)))
    return {
        klass: summary.as_dict() for klass, summary in sorted(summaries.items())
    }


def summarize_seats(
    permits: CommandPermits,
    rows: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    """INFRA-598: per-seat usage of the counted class -- live holders and
    live waiters from the permit directory right now, plus acquisitions,
    releases, timeouts and waits per session from the ledger rows the
    report already read."""

    klass = SEAT_COUNTED_CLASS
    seats: dict[str, dict[str, Any]] = {}

    def seat(session: str) -> dict[str, Any]:
        return seats.setdefault(
            session,
            {
                "holding": 0,
                "waiting": 0,
                "holders": [],
                "acquisitions": 0,
                "releases": 0,
                "timeouts": 0,
                "waits": [],
            },
        )

    for holder in permits.holders(klass):
        if holder.stale:
            continue
        entry = seat(holder.session_id)
        entry["holding"] += 1
        entry["holders"].append(
            {"pid": holder.pid, "slot": holder.slot, "acquired_at": holder.acquired_at}
        )
    for session in permits.waiting_sessions(klass):
        seat(session)["waiting"] += 1
    for row in rows:
        if row.get("command_class") != klass:
            continue
        entry = seat(str(row.get("session_id", "")))
        event = row.get("event")
        if event == "acquired":
            entry["acquisitions"] += 1
            entry["waits"].append(float(row.get("wait_seconds", 0.0)))
        elif event == "released":
            entry["releases"] += 1
        elif event == "timeout":
            entry["timeouts"] += 1
            entry["waits"].append(float(row.get("wait_seconds", 0.0)))
    return {
        "class": klass,
        "slots_per_seat": permits.seat_slots,
        "seats": {
            session: {
                **{key: value for key, value in entry.items() if key != "waits"},
                "wait_seconds": _distribution(entry["waits"]),
            }
            for session, entry in sorted(seats.items())
        },
    }


def permit_report(
    permits: CommandPermits,
    *,
    command_class: str | None = None,
    limit: int = DEFAULT_REPORT_LIMIT,
) -> dict[str, Any]:
    """Read-only, bounded report over the evidence ledger.

    INFRA-296 P3: reads the ledger exactly once and derives both the
    admission decision and the per-class summary from that one
    snapshot, so a concurrent append between two reads can never make
    ``rows_read``/``classes`` and ``admission`` disagree.
    """

    if command_class is not None:
        _validate_command_class(command_class)
    snapshot = permits.ledger.read_snapshot(limit=limit)
    return {
        "ledger": str(permits.ledger.path),
        "limit": int(limit),
        "rows_read": len(snapshot.rows),
        "rows_skipped": snapshot.rows_skipped,
        "truncated_tail": snapshot.truncated_tail,
        "policy_id": permits.bounds.policy_id,
        "admission": permits.admission(limit=limit, rows=snapshot.rows).as_dict(),
        "bounds": permits.bounds.as_dict(),
        "classes": summarize_evidence(snapshot.rows, command_class=command_class),
        "seat_usage": (
            summarize_seats(permits, snapshot.rows)
            if command_class in (None, SEAT_COUNTED_CLASS)
            else None
        ),
    }


def format_report(report: Mapping[str, Any]) -> str:
    """One human-readable line per class plus the admission decision."""

    admission = report["admission"]
    lines = [
        f"ledger {report['ledger']} rows_read={report['rows_read']} "
        f"rows_skipped={report.get('rows_skipped', 0)} limit={report['limit']}",
        f"admission requested={admission['requested']} "
        f"effective={admission['effective']} "
        f"reason={admission['reason'] or '-'} "
        f"light_runs={admission['light_runs']}/"
        f"{admission['required_light_runs']} "
        f"misadmissions={admission['misadmissions']}",
    ]
    classes = report["classes"]
    if not classes:
        lines.append("no evidence rows")
    for klass, summary in classes.items():
        waits = summary["wait_seconds"]
        rss = summary["peak_rss_bytes"]
        observed = summary["observed"]
        lines.append(
            f"{klass}: acquisitions={summary['acquisitions']} "
            f"releases={summary['releases']} timeouts={summary['timeouts']} "
            f"unreleased={summary['unreleased']} "
            f"wait_s(max={_fmt(waits['max'])} median={_fmt(waits['median'])}) "
            f"peak_rss_mib(max={_mib(rss['max'])} median={_mib(rss['median'])}) "
            f"heavy_incidence={summary['heavy_incidence']} "
            f"observed(heavy_node={observed.get(OBSERVED_HEAVY_NODE, 0)} "
            f"python_light={observed.get(OBSERVED_PYTHON_LIGHT, 0)} "
            f"python_other={observed.get(OBSERVED_PYTHON_OTHER, 0)} "
            f"unmeasured={observed.get(OBSERVED_UNMEASURED, 0)}) "
            f"would_admit={summary['would_admit_concurrently']} "
            f"misadmissions={summary['misadmissions']}"
        )
    usage = report.get("seat_usage")
    if usage:
        slots = usage["slots_per_seat"]
        for session, entry in usage["seats"].items():
            waits = entry["wait_seconds"]
            lines.append(
                f"{usage['class']} seat={session}: "
                f"holding={entry['holding']}/{slots} waiting={entry['waiting']} "
                f"acquisitions={entry['acquisitions']} "
                f"releases={entry['releases']} timeouts={entry['timeouts']} "
                f"wait_s(max={_fmt(waits['max'])} "
                f"median={_fmt(waits['median'])})"
            )
    return "\n".join(lines)


def _fmt(value: float | int | None) -> str:
    return "-" if value is None else f"{float(value):.3f}"


def _mib(value: float | int | None) -> str:
    return "-" if value is None else f"{float(value) / (1024 * 1024):.1f}"
