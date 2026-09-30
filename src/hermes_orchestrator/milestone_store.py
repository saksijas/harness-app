"""INFRA-605 slice C: the rehearsal milestone store and its retention plan.

A *milestone* is a saved copy of a rehearsal's working state after one
phase, identified by that phase's cumulative key plus the append-only
prefixes (for example the applied schema migrations) it was built with.
This module owns only the storage side: saving a working copy as a
milestone, restoring a milestone into a working copy, listing and dropping
milestones, and a pure retention planner. Key derivation, the manifest and
the run loop live in the rehearsal modules; the ledger tables mirror what
:meth:`MilestoneStore.list` reports, and the backend stays the truth.

Two backends implement one :class:`MilestoneStore` protocol:

* :class:`SqliteFileStore` keeps ``milestone_<NN>_<40hex>.sqlite`` files
  plus a ``.meta.json`` sidecar under one root directory. The sidecar is
  written last, so a database file without a readable sidecar is a
  reject, never a ready milestone.
* :class:`PostgresTemplateStore` keeps template databases named
  ``<ns>_milestone_<NN>_<40hex>`` whose metadata lives in the database
  comment, so :meth:`~PostgresTemplateStore.list` survives ledger loss.
  There is no Postgres driver in this package: the caller injects a
  connection factory. The admin URL is read from ``connection_env`` at
  call time, validated as loopback-only by
  :class:`~hermes_orchestrator.migration_env.LoopbackDsn`, handed to the
  factory and never stored, logged, printed, or placed in argv.

Every name a store touches is inside its own namespace (``<ns>_...``
databases, or files under ``root``). Refusals are typed
:class:`MilestoneStoreRefused` with a code registered in
:mod:`hermes_orchestrator.refusals`; a refused operation writes nothing.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import shutil
import sqlite3
import statistics
import subprocess
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal, Protocol

from hermes_orchestrator.migration_env import LoopbackDsn, MigrationEnvRefusal
from hermes_orchestrator.rehearsal import applied_digest, canonical_applied, set_tail

#: Refusal codes (registered in :mod:`hermes_orchestrator.refusals`).
MILESTONE_VANISHED = "rehearsal_milestone_vanished"
STORE_CONNECTION_MISSING = "rehearsal_store_connection_missing"
STORE_BACKEND_UNAVAILABLE = "rehearsal_store_backend_unavailable"
MILESTONE_CONFLICT = "rehearsal_milestone_conflict"

#: Prefix of the JSON metadata a Postgres milestone carries in its comment.
COMMENT_PREFIX = "harness-milestone v1 "

#: PostgreSQL truncates identifiers longer than this, so no name may exceed it.
PG_NAME_LIMIT = 63
#: ``<ns>_milestone_<NN>_<40hex>`` is exactly 63 characters at this length.
NAMESPACE_LIMIT = 9
#: Hex characters of the identity digest carried in a milestone name.
NAME_HEX = 40

_NAMESPACE = re.compile(rf"^[a-z][a-z0-9_]{{0,{NAMESPACE_LIMIT - 1}}}$")
_MILESTONE_ID = re.compile(rf"milestone_\d{{2}}_[0-9a-f]{{{NAME_HEX}}}")
_RUN_ID = re.compile(r"^[a-z0-9][a-z0-9_]*$")
_KEY = re.compile(r"^[0-9a-f]{64}$")

MilestoneState = Literal["ready", "tmp", "reject", "stale"]
AppliedSets = Mapping[str, tuple[tuple[str, str], ...]]


class MilestoneStoreRefused(RuntimeError):
    """A store operation refused; nothing was written.

    ``detail`` never contains a connection string.
    """

    def __init__(self, code: str, detail: str) -> None:
        super().__init__(f"{code}: {detail}")
        self.code = code
        self.detail = detail


def _refuse_vanished(name: str) -> MilestoneStoreRefused:
    return MilestoneStoreRefused(
        MILESTONE_VANISHED,
        f"milestone {name} is not in the store (dropped or never saved)",
    )


def _refuse_conflict(name: str, why: str) -> MilestoneStoreRefused:
    return MilestoneStoreRefused(
        MILESTONE_CONFLICT, f"milestone {name} already exists but {why}"
    )


# -- identity ------------------------------------------------------------------


def _canonical_applied(applied: AppliedSets) -> dict[str, list[list[str]]]:
    return {
        name: [[entry, digest] for entry, digest in applied[name]]
        for name in sorted(applied)
    }


def _freeze_applied(raw: object) -> dict[str, tuple[tuple[str, str], ...]]:
    if not isinstance(raw, Mapping):
        raise ValueError("applied must be a mapping")
    frozen: dict[str, tuple[tuple[str, str], ...]] = {}
    for name, entries in raw.items():
        if not isinstance(name, str) or not isinstance(entries, (list, tuple)):
            raise ValueError("applied set is malformed")
        pairs: list[tuple[str, str]] = []
        for entry in entries:
            if (
                not isinstance(entry, (list, tuple))
                or len(entry) != 2
                or not all(isinstance(part, str) for part in entry)
            ):
                raise ValueError("applied entry is malformed")
            pairs.append((entry[0], entry[1]))
        frozen[name] = tuple(pairs)
    return frozen


def identity_digest(
    *, phase_index: int, key: str, applied: AppliedSets, base_digest: str
) -> str:
    """The 40-hex name digest of one milestone identity.

    Two milestones may share ``key`` and differ only in their applied
    prefix; the digest covers both (the prefix through slice A's
    :func:`~hermes_orchestrator.rehearsal.applied_digest`, the same value
    the ledger stores), plus the base they were built from.
    """

    payload = json.dumps(
        {
            "phase_index": phase_index,
            "key": key,
            "applied_digest": applied_digest(applied),
            "base_digest": base_digest,
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode()).hexdigest()[:NAME_HEX]


def validate_namespace(namespace: str) -> str:
    if not _NAMESPACE.match(namespace):
        raise ValueError(
            f"store namespace {namespace!r} must match {_NAMESPACE.pattern} "
            f"(at most {NAMESPACE_LIMIT} characters, so every database name "
            f"fits PostgreSQL's {PG_NAME_LIMIT})"
        )
    return namespace


@dataclass(frozen=True)
class MilestoneMeta:
    """One milestone as the backend records it.

    ``applied`` maps each append-only set to the ordered ``(name, digest)``
    prefix the milestone was built with. ``state`` is ``ready`` for a
    usable milestone, ``tmp`` for a half-written save, ``reject`` for a
    malformed entry; retention may report ``stale``.
    """

    milestone_id: str
    manifest: str
    phase_index: int
    phase_name: str
    key: str
    applied: AppliedSets = field(default_factory=dict)
    head_sha: str = ""
    base_digest: str = ""
    size_bytes: int = 0
    created_at: str = ""
    state: MilestoneState = "ready"

    @classmethod
    def build(
        cls,
        *,
        manifest: str,
        phase_index: int,
        phase_name: str,
        key: str,
        applied: AppliedSets,
        head_sha: str,
        base_digest: str,
        created_at: str | None = None,
    ) -> MilestoneMeta:
        """A new ``ready`` meta whose id is derived from its identity."""

        if not 0 <= phase_index <= 99:
            raise ValueError("phase_index must be within 0..99")
        if not _KEY.match(key):
            raise ValueError("key must be a 64-character sha256 hex digest")
        frozen = _freeze_applied(applied)
        digest = identity_digest(
            phase_index=phase_index,
            key=key,
            applied=frozen,
            base_digest=base_digest,
        )
        return cls(
            milestone_id=f"milestone_{phase_index:02d}_{digest}",
            manifest=manifest,
            phase_index=phase_index,
            phase_name=phase_name,
            key=key,
            applied=frozen,
            head_sha=head_sha,
            base_digest=base_digest,
            created_at=created_at or datetime.now(UTC).isoformat(),
        )

    @classmethod
    def reject(
        cls, name: str, *, size_bytes: int = 0, state: MilestoneState = "reject"
    ) -> MilestoneMeta:
        """A placeholder for a malformed or half-written entry."""

        return cls(
            milestone_id=name,
            manifest="",
            phase_index=-1,
            phase_name="",
            key="",
            size_bytes=size_bytes,
            state=state,
        )

    def identity(self) -> tuple[object, ...]:
        """What must match for a stored milestone to be *this* milestone."""

        return (
            self.milestone_id,
            self.manifest,
            self.phase_index,
            self.phase_name,
            self.key,
            canonical_applied(self.applied),
            self.base_digest,
        )

    def to_json(self) -> str:
        return json.dumps(
            {
                "milestone_id": self.milestone_id,
                "manifest": self.manifest,
                "phase_index": self.phase_index,
                "phase_name": self.phase_name,
                "key": self.key,
                "applied": _canonical_applied(self.applied),
                "head_sha": self.head_sha,
                "base_digest": self.base_digest,
                "created_at": self.created_at,
            },
            sort_keys=True,
            separators=(",", ":"),
        )

    @classmethod
    def from_json(cls, text: str, *, size_bytes: int = 0) -> MilestoneMeta:
        """Parse stored metadata; :class:`ValueError` when malformed."""

        try:
            raw = json.loads(text)
        except json.JSONDecodeError as error:
            raise ValueError("metadata is not JSON") from error
        if not isinstance(raw, dict):
            raise ValueError("metadata is not an object")
        try:
            meta = cls(
                milestone_id=str(raw["milestone_id"]),
                manifest=str(raw["manifest"]),
                phase_index=int(raw["phase_index"]),
                phase_name=str(raw["phase_name"]),
                key=str(raw["key"]),
                applied=_freeze_applied(raw["applied"]),
                head_sha=str(raw.get("head_sha", "")),
                base_digest=str(raw["base_digest"]),
                size_bytes=size_bytes,
                created_at=str(raw.get("created_at", "")),
            )
        except (KeyError, TypeError) as error:
            raise ValueError("metadata is missing a field") from error
        expected = identity_digest(
            phase_index=meta.phase_index,
            key=meta.key,
            applied=meta.applied,
            base_digest=meta.base_digest,
        )
        if meta.milestone_id != f"milestone_{meta.phase_index:02d}_{expected}":
            raise ValueError("metadata does not match its milestone id")
        return meta


@dataclass(frozen=True)
class WorkingHandle:
    """A run's working copy: a file path (SQLite) or a database name."""

    run_id: str
    name: str
    path: Path | None = None


class MilestoneStore(Protocol):
    def list(self) -> list[MilestoneMeta]: ...

    def save(self, working: WorkingHandle, *, meta: MilestoneMeta) -> MilestoneMeta: ...

    def restore(self, meta: MilestoneMeta, *, working: WorkingHandle) -> None: ...

    def drop(self, meta: MilestoneMeta) -> None: ...

    def usage_bytes(self) -> int: ...

    def new_working(self, *, run_id: str) -> WorkingHandle: ...

    def drop_working(self, working: WorkingHandle) -> None: ...

    def restore_base(self, *, base_digest: str, working: WorkingHandle) -> None: ...


def _check_run_id(run_id: str) -> str:
    if not _RUN_ID.match(run_id):
        raise ValueError(f"run id {run_id!r} must match {_RUN_ID.pattern}")
    return run_id


def _same_identity(stored: MilestoneMeta, wanted: MilestoneMeta) -> bool:
    return stored.identity() == wanted.identity()


# -- SQLite file backend ----------------------------------------------------------

_SQLITE_SIDECARS = ("-wal", "-shm", "-journal")


def _clone_file(source: Path, target: Path) -> None:
    """Copy ``source`` to ``target``: an APFS clone on macOS, else a copy."""

    if sys.platform == "darwin":
        result = subprocess.run(
            ["cp", "-c", str(source), str(target)],
            capture_output=True,
            check=False,
        )
        if result.returncode == 0:
            return
    shutil.copyfile(source, target)


def _backup_sqlite(source_uri: str, target: Path) -> None:
    """A consistent copy of a (possibly WAL-mode) database into ``target``."""

    source = sqlite3.connect(source_uri, uri=True)
    try:
        dest = sqlite3.connect(target)
        try:
            source.backup(dest)
        finally:
            dest.close()
    finally:
        source.close()


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def _unlink_sidecars(path: Path) -> None:
    for suffix in _SQLITE_SIDECARS:
        Path(f"{path}{suffix}").unlink(missing_ok=True)


class SqliteFileStore:
    """Milestones as SQLite files under ``root``.

    Layout: ``milestone_<NN>_<40hex>.sqlite`` + ``.meta.json`` (ready),
    ``.tmp_*`` (a save or capture in flight; the run loop creates and
    deletes them only under the store lock), ``base_<sha256>.sqlite`` +
    ``.json`` (a captured raw base and its source and capture time),
    ``lane_<run_id>/state.db`` (a run's working copy) and
    ``lane_<run_id>/base.sqlite`` (a lane run's private live copy).
    """

    def __init__(self, root: Path) -> None:
        self.root = Path(root).expanduser()

    # paths
    def _db(self, milestone_id: str) -> Path:
        return self.root / f"{milestone_id}.sqlite"

    def _meta(self, milestone_id: str) -> Path:
        return self.root / f"{milestone_id}.meta.json"

    def _base(self, base_digest: str) -> Path:
        if not re.fullmatch(r"[0-9a-f]{8,64}", base_digest):
            raise ValueError("base digest must be lower-case hex")
        return self.root / f"base_{base_digest}.sqlite"

    def _read(self, milestone_id: str) -> MilestoneMeta | None:
        """The stored ready meta, ``None`` when absent; raises when malformed."""

        db, meta = self._db(milestone_id), self._meta(milestone_id)
        if not meta.exists() and not db.exists():
            return None
        if not db.exists() or not meta.exists():
            raise ValueError("milestone is half-written")
        stored = MilestoneMeta.from_json(meta.read_text(), size_bytes=db.stat().st_size)
        if stored.milestone_id != milestone_id:
            raise ValueError("metadata names another milestone")
        return stored

    def list(self) -> list[MilestoneMeta]:
        if not self.root.is_dir():
            return []
        found: list[MilestoneMeta] = []
        seen: set[str] = set()
        for path in sorted(self.root.iterdir()):
            name = path.name
            if name.startswith(".tmp_"):
                size = path.stat().st_size if path.is_file() else 0
                found.append(MilestoneMeta.reject(name, size_bytes=size, state="tmp"))
                continue
            match = re.fullmatch(
                rf"({_MILESTONE_ID.pattern})\.(sqlite|meta\.json)",
                name,
            )
            if match is None or match.group(1) in seen:
                continue
            milestone_id = match.group(1)
            seen.add(milestone_id)
            try:
                stored = self._read(milestone_id)
            except (ValueError, OSError):
                db = self._db(milestone_id)
                size = db.stat().st_size if db.exists() else 0
                found.append(MilestoneMeta.reject(milestone_id, size_bytes=size))
                continue
            if stored is not None:
                found.append(stored)
        return found

    def save(self, working: WorkingHandle, *, meta: MilestoneMeta) -> MilestoneMeta:
        """Save ``working`` as ``meta``: tmp files, then ``os.replace``.

        Replay of an identical milestone returns the stored one and writes
        nothing; a same-named entry with another identity refuses.
        """

        if working.path is None or not working.path.is_file():
            raise ValueError("working copy has no database file")
        db, sidecar = self._db(meta.milestone_id), self._meta(meta.milestone_id)
        if db.exists() and not sidecar.exists():
            # A save interrupted between its two renames: never ready, so
            # this replay reclaims it.
            db.unlink()
        try:
            existing = self._read(meta.milestone_id)
        except (ValueError, OSError) as error:
            raise _refuse_conflict(meta.milestone_id, str(error)) from error
        if existing is not None:
            if _same_identity(existing, meta):
                return existing
            raise _refuse_conflict(meta.milestone_id, "its identity differs")
        self.root.mkdir(parents=True, exist_ok=True)
        tmp_db = self.root / f".tmp_{meta.milestone_id}.sqlite"
        tmp_meta = self.root / f".tmp_{meta.milestone_id}.meta.json"
        for stale in (tmp_db, tmp_meta):
            stale.unlink(missing_ok=True)
        _unlink_sidecars(tmp_db)
        _backup_sqlite(f"file:{working.path}?mode=ro", tmp_db)
        tmp_meta.write_text(meta.to_json())
        os.replace(tmp_db, self._db(meta.milestone_id))
        # The sidecar lands last: it is what makes the milestone ready.
        os.replace(tmp_meta, self._meta(meta.milestone_id))
        return replace(
            meta,
            size_bytes=self._db(meta.milestone_id).stat().st_size,
            state="ready",
        )

    def restore(self, meta: MilestoneMeta, *, working: WorkingHandle) -> None:
        """Clone ``meta`` into ``working`` after removing its -wal/-shm."""

        if working.path is None:
            raise ValueError("working copy has no database path")
        try:
            stored = self._read(meta.milestone_id)
        except (ValueError, OSError) as error:
            raise _refuse_vanished(meta.milestone_id) from error
        if stored is None:
            raise _refuse_vanished(meta.milestone_id)
        if not _same_identity(stored, meta):
            raise _refuse_conflict(meta.milestone_id, "its identity differs")
        self._swap_in_or_vanished(
            self._db(meta.milestone_id), working.path, meta.milestone_id
        )

    def _swap_in_or_vanished(self, source: Path, target: Path, name: str) -> None:
        """:meth:`_swap_in`; a source that vanished during the copy is the
        typed ``rehearsal_milestone_vanished``, never a raw ``OSError``."""

        try:
            self._swap_in(source, target)
        except OSError as error:
            if source.exists():
                raise
            raise _refuse_vanished(name) from error

    def _swap_in(self, source: Path, target: Path) -> None:
        target.parent.mkdir(parents=True, exist_ok=True)
        staged = target.with_name(f".{target.name}.restore")
        staged.unlink(missing_ok=True)
        _clone_file(source, staged)
        os.chmod(staged, 0o644)
        # A stale -wal beside the new file would be replayed into it.
        _unlink_sidecars(target)
        os.replace(staged, target)

    def drop(self, meta: MilestoneMeta) -> None:
        """Remove one milestone or reject; a missing one is a no-op."""

        name = meta.milestone_id
        if name.startswith(".tmp_"):
            path = self.root / name
            if path.parent != self.root:
                raise ValueError("tmp entry escapes the store root")
            path.unlink(missing_ok=True)
            return
        if not _MILESTONE_ID.fullmatch(name):
            raise ValueError(f"{name!r} is not a milestone of this store")
        # Sidecar first: without it the file is a reject, never ready.
        self._meta(name).unlink(missing_ok=True)
        self._db(name).unlink(missing_ok=True)

    def usage_bytes(self) -> int:
        if not self.root.is_dir():
            return 0
        return sum(p.stat().st_size for p in self.root.rglob("*") if p.is_file())

    def new_working(self, *, run_id: str) -> WorkingHandle:
        lane = self.root / f"lane_{_check_run_id(run_id)}"
        return WorkingHandle(run_id=run_id, name=lane.name, path=lane / "state.db")

    def drop_working(self, working: WorkingHandle) -> None:
        lane = self.root / f"lane_{_check_run_id(working.run_id)}"
        shutil.rmtree(lane, ignore_errors=True)

    def _base_sidecar(self, key: str) -> Path:
        return self._base(key).with_suffix(".json")

    def capture_base(self, source: Path, *, now: datetime | None = None) -> str:
        """Back up ``source`` read-only (``?mode=ro``) as a raw base; its key.

        The key is the sha256 of the captured file, so the base's identity
        (and every milestone key) moves when the captured state does. The
        copy lands under a unique ``.tmp_base_*`` name; the ``.json``
        sidecar (source, capture time) is written last and is what makes
        the base current. Callers hold the store lock.
        """

        self.root.mkdir(parents=True, exist_ok=True)
        tmp = self.root / f".tmp_base_{os.getpid()}_{os.urandom(8).hex()}.sqlite"
        try:
            _backup_sqlite(f"file:{Path(source).expanduser()}?mode=ro", tmp)
            key = _sha256_file(tmp)
            os.replace(tmp, self._base(key))
        finally:
            tmp.unlink(missing_ok=True)
        stamp = (now or datetime.now(UTC)).isoformat()
        sidecar = self._base_sidecar(key)
        staged = self.root / f".tmp_{sidecar.name}"
        staged.write_text(
            json.dumps({"source": str(Path(source).expanduser()), "captured_at": stamp})
        )
        os.replace(staged, sidecar)
        return key

    def current_base(self, source: Path) -> tuple[str, datetime] | None:
        """The newest complete capture of ``source``: ``(key, captured_at)``."""

        if not self.root.is_dir():
            return None
        wanted = str(Path(source).expanduser())
        best: tuple[str, datetime] | None = None
        for sidecar in self.root.glob("base_*.json"):
            key = sidecar.stem.removeprefix("base_")
            try:
                document = json.loads(sidecar.read_text())
                captured = datetime.fromisoformat(document["captured_at"])
                if document["source"] != wanted or not self._base(key).is_file():
                    continue
            except (OSError, ValueError, KeyError, TypeError):
                continue
            if best is None or captured > best[1]:
                best = (key, captured)
        return best

    def base_keys(self) -> set[str]:
        """Every base file's key, complete or not."""

        if not self.root.is_dir():
            return set()
        return {
            path.name.removeprefix("base_").split(".", 1)[0]
            for path in self.root.glob("base_*")
        }

    def base_bytes(self) -> int:
        if not self.root.is_dir():
            return 0
        return sum(p.stat().st_size for p in self.root.glob("base_*") if p.is_file())

    def drop_base(self, key: str) -> None:
        """Remove one base (sidecar first: without it the base is not
        current). Callers hold the store lock."""

        self._base_sidecar(key).unlink(missing_ok=True)
        self._base(key).unlink(missing_ok=True)

    def restore_base(self, *, base_digest: str, working: WorkingHandle) -> None:
        if working.path is None:
            raise ValueError("working copy has no database path")
        base = self._base(base_digest)
        if not base.exists():
            raise _refuse_vanished(base.name)
        self._swap_in_or_vanished(base, working.path, base.name)

    def _private_base(self, working: WorkingHandle) -> Path:
        return self.root / f"lane_{_check_run_id(working.run_id)}" / "base.sqlite"

    def capture_private_base(self, source: Path, working: WorkingHandle) -> str:
        """Back ``source`` up (``?mode=ro``) into ``working``'s own lane,
        never as a current base: a lane run's live copy, which no other
        run sees and :meth:`drop_working` removes. Its sha256 key."""

        target = self._private_base(working)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.unlink(missing_ok=True)
        _unlink_sidecars(target)
        _backup_sqlite(f"file:{Path(source).expanduser()}?mode=ro", target)
        return _sha256_file(target)

    def restore_private_base(self, *, working: WorkingHandle) -> None:
        if working.path is None:
            raise ValueError("working copy has no database path")
        source = self._private_base(working)
        if not source.is_file():
            raise _refuse_vanished(source.name)
        self._swap_in_or_vanished(source, working.path, source.name)


# -- PostgreSQL template backend --------------------------------------------------


class PgConnection(Protocol):
    """The part of a DB-API connection the store uses (autocommit)."""

    def execute(
        self, sql: str, params: Sequence[object] = ()
    ) -> Sequence[Sequence[object]]: ...

    def close(self) -> None: ...


#: Opens an autocommit connection to the validated loopback DSN.
ConnectionFactory = Callable[[LoopbackDsn], PgConnection]


def _ident(name: str) -> str:
    if not re.fullmatch(r"[a-z][a-z0-9_]*", name) or len(name) > PG_NAME_LIMIT:
        raise ValueError(f"{name!r} is not a safe database name")
    return f'"{name}"'


def _literal(text: str) -> str:
    # standard_conforming_strings is on (the default since PostgreSQL 9.1).
    return "'" + text.replace("'", "''") + "'"


class PostgresTemplateStore:
    """Milestones as PostgreSQL template databases in one namespace.

    Names: ``<ns>_milestone_<NN>_<40hex>`` (ready),
    ``<ns>_milestone_tmp_<NN>_<36hex>`` (a save in flight),
    ``<ns>_base_raw`` (the raw base), ``<ns>_lane_<run_id>`` (working).
    ``strategy`` is ``throughput.rehearsal_database``: ``template-clone``
    clones with ``STRATEGY FILE_COPY``; ``restore`` uses the server's
    default ``CREATE DATABASE ... TEMPLATE`` strategy.
    """

    def __init__(
        self,
        *,
        namespace: str,
        connection_env: str,
        connect: ConnectionFactory,
        strategy: Literal["restore", "template-clone"] = "restore",
        environ: Mapping[str, str] | None = None,
    ) -> None:
        self.namespace = validate_namespace(namespace)
        self.connection_env = connection_env
        self._connect = connect
        self._strategy = strategy
        # Read at call time; ``None`` means the process environment.
        self._environ = environ

    # names
    @property
    def milestone_prefix(self) -> str:
        return f"{self.namespace}_milestone_"

    @property
    def tmp_prefix(self) -> str:
        return f"{self.namespace}_milestone_tmp_"

    @property
    def base_name(self) -> str:
        return f"{self.namespace}_base_raw"

    def database_name(self, meta: MilestoneMeta) -> str:
        suffix = meta.milestone_id.removeprefix("milestone_")
        name = f"{self.milestone_prefix}{suffix}"
        if len(name) > PG_NAME_LIMIT:
            raise ValueError("milestone database name exceeds 63 characters")
        return name

    def _tmp_name(self, meta: MilestoneMeta) -> str:
        suffix = meta.milestone_id.removeprefix("milestone_")
        return f"{self.tmp_prefix}{suffix}"[:PG_NAME_LIMIT]

    def _is_own(self, name: str) -> bool:
        ns = re.escape(self.namespace)
        return bool(
            re.fullmatch(rf"{ns}_milestone_(tmp_)?\d{{2}}_[0-9a-f]{{36,40}}", name)
            or re.fullmatch(rf"{ns}_lane_[a-z0-9_]+", name)
            or name in (self.base_name, f"{self.namespace}_green")
        )

    # connection
    def _open(self) -> PgConnection:
        environ = os.environ if self._environ is None else self._environ
        raw = environ.get(self.connection_env, "")
        if not raw.strip():
            raise MilestoneStoreRefused(
                STORE_CONNECTION_MISSING,
                f"environment variable {self.connection_env} is not set",
            )
        try:
            dsn = LoopbackDsn.parse(raw)
        except MigrationEnvRefusal as error:
            # The refusal text may quote the host; the DSN is never repeated.
            raise MilestoneStoreRefused(
                STORE_CONNECTION_MISSING,
                f"environment variable {self.connection_env} is not a "
                "loopback postgresql URL naming a database",
            ) from error
        return self._connect(dsn)

    def _rows(self, connection: PgConnection) -> list[tuple[str, str | None, int]]:
        prefix = f"{self.namespace}_"
        rows = connection.execute(
            "SELECT d.datname, shobj_description(d.oid, 'pg_database'), "
            "pg_database_size(d.datname) FROM pg_database d "
            "WHERE left(d.datname, %s) = %s ORDER BY d.datname",
            (len(prefix), prefix),
        )
        return [
            (str(r[0]), None if r[1] is None else str(r[1]), int(r[2])) for r in rows
        ]

    @staticmethod
    def _parse(name: str, comment: str | None, size: int) -> MilestoneMeta | None:
        if comment is None or not comment.startswith(COMMENT_PREFIX):
            return None
        try:
            return MilestoneMeta.from_json(
                comment.removeprefix(COMMENT_PREFIX), size_bytes=size
            )
        except ValueError:
            return None

    def _list(self, connection: PgConnection) -> list[MilestoneMeta]:
        found: list[MilestoneMeta] = []
        final = re.compile(
            rf"{re.escape(self.milestone_prefix)}(\d{{2}}_[0-9a-f]{{{NAME_HEX}}})"
        )
        for name, comment, size in self._rows(connection):
            if name.startswith(self.tmp_prefix):
                found.append(MilestoneMeta.reject(name, size_bytes=size, state="tmp"))
                continue
            match = final.fullmatch(name)
            if match is None:
                continue
            meta = self._parse(name, comment, size)
            if meta is None or meta.milestone_id != f"milestone_{match.group(1)}":
                found.append(MilestoneMeta.reject(name, size_bytes=size))
            else:
                found.append(meta)
        return found

    def _stored(
        self, connection: PgConnection, meta: MilestoneMeta
    ) -> tuple[bool, MilestoneMeta | None]:
        """(exists, parsed meta or ``None`` when malformed) for ``meta``'s name."""

        name = self.database_name(meta)
        for row_name, comment, size in self._rows(connection):
            if row_name == name:
                return True, self._parse(row_name, comment, size)
        return False, None

    def _template_clause(self, template: str) -> str:
        clause = f"TEMPLATE {_ident(template)}"
        if self._strategy == "template-clone":
            clause += " STRATEGY FILE_COPY"
        return clause

    def list(self) -> list[MilestoneMeta]:
        connection = self._open()
        try:
            return self._list(connection)
        finally:
            connection.close()

    def save(self, working: WorkingHandle, *, meta: MilestoneMeta) -> MilestoneMeta:
        """Clone ``working`` into a tmp database, mark it, rename it ready."""

        if not self._is_own(working.name) or not working.name.startswith(
            f"{self.namespace}_lane_"
        ):
            raise ValueError(
                f"{working.name!r} is not a working database of this store"
            )
        final = self.database_name(meta)
        tmp = self._tmp_name(meta)
        connection = self._open()
        try:
            exists, stored = self._stored(connection, meta)
            if exists:
                if stored is None:
                    raise _refuse_conflict(final, "its metadata is unreadable")
                if not _same_identity(stored, meta):
                    raise _refuse_conflict(final, "its identity differs")
                return stored
            connection.execute(f"DROP DATABASE IF EXISTS {_ident(tmp)}")
            connection.execute(
                f"CREATE DATABASE {_ident(tmp)} {self._template_clause(working.name)}"
            )
            connection.execute(
                f"ALTER DATABASE {_ident(tmp)} SET default_transaction_read_only = on"
            )
            connection.execute(
                f"COMMENT ON DATABASE {_ident(tmp)} IS "
                f"{_literal(COMMENT_PREFIX + meta.to_json())}"
            )
            connection.execute(
                f"ALTER DATABASE {_ident(tmp)} RENAME TO {_ident(final)}"
            )
            rows = connection.execute("SELECT pg_database_size(%s)", (final,))
            size = int(rows[0][0]) if rows else 0
            return replace(meta, size_bytes=size, state="ready")
        finally:
            connection.close()

    def restore(self, meta: MilestoneMeta, *, working: WorkingHandle) -> None:
        name = self.database_name(meta)
        self._check_working(working)
        connection = self._open()
        try:
            exists, stored = self._stored(connection, meta)
            if not exists or stored is None:
                raise _refuse_vanished(name)
            if not _same_identity(stored, meta):
                raise _refuse_conflict(name, "its identity differs")
            self._clone_into(connection, name, working)
        finally:
            connection.close()

    def _check_working(self, working: WorkingHandle) -> None:
        if working.name != f"{self.namespace}_lane_{working.run_id}":
            raise ValueError(
                f"{working.name!r} is not a working database of this store"
            )
        _ident(working.name)

    def _clone_into(
        self, connection: PgConnection, template: str, working: WorkingHandle
    ) -> None:
        connection.execute(
            f"DROP DATABASE IF EXISTS {_ident(working.name)} WITH (FORCE)"
        )
        connection.execute(
            f"CREATE DATABASE {_ident(working.name)} {self._template_clause(template)}"
        )

    def drop(self, meta: MilestoneMeta) -> None:
        name = meta.milestone_id
        if not name.startswith(self.milestone_prefix):
            name = self.database_name(meta)
        if not self._is_own(name):
            raise ValueError(f"{name!r} is not a milestone of this store")
        connection = self._open()
        try:
            connection.execute(f"DROP DATABASE IF EXISTS {_ident(name)} WITH (FORCE)")
        finally:
            connection.close()

    def usage_bytes(self) -> int:
        connection = self._open()
        try:
            return sum(
                size for name, _, size in self._rows(connection) if self._is_own(name)
            )
        finally:
            connection.close()

    def new_working(self, *, run_id: str) -> WorkingHandle:
        name = f"{self.namespace}_lane_{_check_run_id(run_id)}"
        _ident(name)
        return WorkingHandle(run_id=run_id, name=name)

    def drop_working(self, working: WorkingHandle) -> None:
        self._check_working(working)
        connection = self._open()
        try:
            connection.execute(
                f"DROP DATABASE IF EXISTS {_ident(working.name)} WITH (FORCE)"
            )
        finally:
            connection.close()

    def restore_base(self, *, base_digest: str, working: WorkingHandle) -> None:
        """Clone ``<ns>_base_raw`` into ``working``.

        Materialising the base from a dump is the run loop's job; this
        refuses when the base database is absent.
        """

        del base_digest  # the base database is keyed by the manifest's digest
        self._check_working(working)
        connection = self._open()
        try:
            names = {name for name, _, _ in self._rows(connection)}
            if self.base_name not in names:
                raise _refuse_vanished(self.base_name)
            self._clone_into(connection, self.base_name, working)
        finally:
            connection.close()


# -- retention ----------------------------------------------------------------------

GIB = 1024**3


@dataclass(frozen=True)
class RetentionDrop:
    meta: MilestoneMeta
    reason: Literal["reject", "stale", "budget", "keep_last"]


@dataclass(frozen=True)
class RetentionPlan:
    """What to drop, and whether the proposed save may happen."""

    drops: tuple[RetentionDrop, ...]
    save_allowed: bool
    skip_reason: str | None
    floor_gib: float
    kept: tuple[MilestoneMeta, ...]


def is_prefix(
    applied: tuple[tuple[str, str], ...], current: tuple[tuple[str, str], ...]
) -> bool:
    """``applied`` extends to ``current`` (a prefix, companions honoured;
    :func:`~hermes_orchestrator.rehearsal.set_tail`)."""

    return set_tail(applied, current) is not None


def matches_head(
    meta: MilestoneMeta,
    *,
    head_keys: Mapping[int, str],
    head_sets: AppliedSets,
) -> bool:
    """Can ``meta`` still be resumed from on the current head chain?"""

    if head_keys.get(meta.phase_index) != meta.key:
        return False
    for name, applied in meta.applied.items():
        if name not in head_sets or not is_prefix(applied, head_sets[name]):
            return False
    return True


def plan_retention(
    milestones: Sequence[MilestoneMeta],
    *,
    head_keys: Mapping[int, str],
    head_sets: AppliedSets,
    costs: Mapping[int, int],
    max_total_bytes: int,
    keep_last: int | Literal["auto"] | None,
    min_free_gib: float,
    disk_free_gib: float | None,
    yellow_disk_gib: float | None,
    reclaim_margin_gib: float,
    protected: frozenset[str] = frozenset(),
    new_size_bytes: int | None = None,
    base_bytes: int = 0,
    drop_stale: bool = True,
) -> RetentionPlan:
    """The section-5 retention order, as a pure plan.

    1. rejects and tmp entries; 2. milestones that can no longer match the
    head chain; 3. the byte budget, lowest ``cost_saved / size`` first
    (oldest first on ties); 4. ``keep_last`` by the same order; 5. the
    disk floor, ``max(min_free_gib, yellow + margin)``, must still hold
    after the save. ``new_size_bytes`` ``None`` plans a prune without a
    save. ``disk_free_gib`` is a *fresh* reading or ``None``; with no fresh
    reading the save is skipped (``no_fresh_disk_reading``). ``protected``
    ids (milestones a running lane resumed from) are never dropped.
    ``drop_stale=False`` skips step 2: a lane's chain is not the
    integration head, so what it cannot match is not stale.
    """

    floor = max(min_free_gib, (yellow_disk_gib or 0.0) + reclaim_margin_gib)
    drops: list[RetentionDrop] = []
    ready: list[MilestoneMeta] = []
    for meta in milestones:
        if meta.milestone_id in protected:
            if meta.state == "ready":
                ready.append(meta)
            continue
        if meta.state in ("tmp", "reject"):
            drops.append(RetentionDrop(meta, "reject"))
        elif drop_stale and not matches_head(
            meta, head_keys=head_keys, head_sets=head_sets
        ):
            drops.append(RetentionDrop(replace(meta, state="stale"), "stale"))
        else:
            ready.append(meta)

    def value(meta: MilestoneMeta) -> tuple[float, str]:
        saved = sum(cost for index, cost in costs.items() if index <= meta.phase_index)
        return (saved / max(meta.size_bytes, 1), meta.created_at)

    def evict(
        saving: int | None,
    ) -> tuple[list[RetentionDrop], list[MilestoneMeta], bool]:
        kept = sorted(ready, key=value)
        evicted: list[RetentionDrop] = []
        incoming = saving or 0

        def usage() -> int:
            return base_bytes + sum(m.size_bytes for m in kept)

        droppable = [m for m in kept if m.milestone_id not in protected]
        while usage() + incoming > max_total_bytes and droppable:
            victim = droppable.pop(0)
            kept.remove(victim)
            evicted.append(RetentionDrop(victim, "budget"))
        fits = usage() + incoming <= max_total_bytes
        cap = keep_last
        if cap == "auto":
            sizes = [m.size_bytes for m in ready if m.size_bytes > 0]
            if saving:
                sizes.append(saving)
            cap = (
                math.floor((max_total_bytes - base_bytes) / statistics.median(sizes))
                if sizes
                else None
            )
        if cap is not None:
            slots = max(cap - (1 if saving is not None else 0), 0)
            while len(kept) > slots and droppable:
                victim = droppable.pop(0)
                kept.remove(victim)
                evicted.append(RetentionDrop(victim, "keep_last"))
        return evicted, kept, fits

    if new_size_bytes is None:
        evicted, kept, _ = evict(None)
        return RetentionPlan(tuple(drops + evicted), False, None, floor, tuple(kept))

    skip: str | None = None
    evicted, kept, fits = evict(new_size_bytes)
    if disk_free_gib is None:
        skip = "no_fresh_disk_reading"
    elif not fits:
        skip = "budget"
    else:
        freed = sum(d.meta.size_bytes for d in drops + evicted)
        after = disk_free_gib + (freed - new_size_bytes) / GIB
        if after <= floor:
            skip = "disk_floor"
    if skip is not None:
        evicted, kept, _ = evict(None)
        return RetentionPlan(tuple(drops + evicted), False, skip, floor, tuple(kept))
    return RetentionPlan(tuple(drops + evicted), True, None, floor, tuple(kept))


# -- ledger mirror ---------------------------------------------------------------


def backend_ref(store: object, meta: MilestoneMeta) -> str:
    """The backend's own name for ``meta`` (``rehearsal_milestones.backend_ref``)."""

    if isinstance(store, PostgresTemplateStore):
        return store.database_name(meta)
    if isinstance(store, SqliteFileStore):
        return store._db(meta.milestone_id).name
    raise TypeError("unknown milestone store")


def record_milestone(
    connection: sqlite3.Connection,
    meta: MilestoneMeta,
    *,
    ref: str,
    kind: str = "milestone",
    run_id: str | None = None,
    now: str | None = None,
) -> None:
    """Upsert the ``rehearsal_milestones`` row (migration 0143) for ``meta``.

    The row is a mirror of what the backend reports; a rejected entry has no
    identity and is never recorded. A re-save of a known milestone (the
    same name, so the same identity) takes over the row: its kind, head,
    run, size, state and timestamps are this save's. The caller owns the
    transaction.
    """

    if meta.state == "reject":
        raise ValueError("a rejected entry has no ledger row")
    stamp = now or datetime.now(UTC).isoformat()
    connection.execute(
        "INSERT INTO rehearsal_milestones(milestone_id, manifest_name, kind, "
        "phase_index, phase_name, chain_key, applied_json, applied_digest, "
        "base_digest, head_sha, run_id, backend_ref, size_bytes, state, "
        "created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, "
        "?, ?, ?, ?) ON CONFLICT(milestone_id) DO UPDATE SET "
        "kind = excluded.kind, head_sha = excluded.head_sha, "
        "run_id = excluded.run_id, size_bytes = excluded.size_bytes, "
        "state = excluded.state, created_at = excluded.created_at, "
        "updated_at = excluded.updated_at",
        (
            meta.milestone_id,
            meta.manifest,
            kind,
            meta.phase_index,
            meta.phase_name,
            meta.key,
            canonical_applied(meta.applied),
            applied_digest(meta.applied),
            meta.base_digest,
            meta.head_sha or None,
            run_id,
            ref,
            meta.size_bytes,
            meta.state,
            meta.created_at or stamp,
            stamp,
        ),
    )
