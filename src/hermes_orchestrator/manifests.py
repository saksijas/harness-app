"""Immutable candidate manifests and typed Fable wake events."""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import tempfile
from collections.abc import Mapping
from contextlib import suppress
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

MANIFEST_VERSION = 1
#: INFRA-400 slice 2: the role-named wake statuses. A wake status is a
#: durable identifier: it is sealed into every manifest's digest, stored in
#: ``wake_deliveries.status`` (and in that table's candidate unique index),
#: and copied into event payloads.
CANDIDATE_READY = "CANDIDATE_READY"
REWORK_READY = "REWORK_READY"
CANDIDATE_BLOCKED = "CANDIDATE_BLOCKED"
CANDIDATE_COMPLETE = "CANDIDATE_COMPLETE"
_CANONICAL_WAKE_STATUSES = frozenset(
    {CANDIDATE_READY, REWORK_READY, CANDIDATE_BLOCKED, CANDIDATE_COMPLETE}
)
#: The model-named spelling every wake and manifest carried before INFRA-400,
#: mapped to its role-named status. Rows and sealed manifests are never
#: rewritten, so every reader accepts both spellings forever; compare
#: through :func:`canonical_wake_status`, never against a literal.
LEGACY_WAKE_STATUSES: Mapping[str, str] = {
    "FABLE_READY": CANDIDATE_READY,
    "FABLE_REWORK_READY": REWORK_READY,
    "FABLE_BLOCKED": CANDIDATE_BLOCKED,
    "FABLE_COMPLETE": CANDIDATE_COMPLETE,
}
#: Every status spelling a reader accepts.
WAKE_STATUSES = _CANONICAL_WAKE_STATUSES | frozenset(LEGACY_WAKE_STATUSES)
_READY_STATUSES = frozenset({CANDIDATE_READY, REWORK_READY})
#: The spelling this runtime writes into a NEW manifest and wake row, per
#: canonical status. A replay never re-mints: it reuses the sealed manifest
#: (and so the spelling) already recorded for the candidate.
#:
#: Rollout state B (INFRA-523, this table): the role-named spelling. State
#: A (INFRA-514, a931a986) made every reader accept both spellings while
#: still minting ``FABLE_*``. Rollback floor: once this table has written
#: a role-named row, only A (a931a986) or later may open the state dir; a
#: pre-slice-2 binary raises on a role-named row or manifest. Nothing
#: enforces that floor (its migrations match), so an operator must not
#: activate an older runtime or fall back to an older checkout. Rolling B
#: back to A is safe: A reads both spellings, and B changes only this table.
MINTED_WAKE_STATUSES: Mapping[str, str] = {
    CANDIDATE_READY: CANDIDATE_READY,
    REWORK_READY: REWORK_READY,
    CANDIDATE_BLOCKED: CANDIDATE_BLOCKED,
    CANDIDATE_COMPLETE: CANDIDATE_COMPLETE,
}


def canonical_wake_status(status: str) -> str:
    """The role-named status for either spelling of ``status``.

    Raises :class:`ValueError` for a status that is not a wake status.
    """

    canonical = LEGACY_WAKE_STATUSES.get(status, status)
    if canonical not in _CANONICAL_WAKE_STATUSES:
        raise ValueError(f"unknown wake status {status!r}")
    return canonical


def wake_status_spellings(status: str) -> tuple[str, ...]:
    """Every stored spelling of ``status`` (role-named first), for a query
    that must find one candidate's wake whichever runtime minted it."""

    canonical = canonical_wake_status(status)
    return (
        canonical,
        *(
            legacy
            for legacy, role_named in LEGACY_WAKE_STATUSES.items()
            if role_named == canonical
        ),
    )


def minted_wake_status(status: str) -> str:
    """The spelling a fresh manifest of ``status`` (either spelling) is
    written with."""

    return MINTED_WAKE_STATUSES[canonical_wake_status(status)]


#: INFRA-400: the role-named prefix a NEWLY minted wake event id carries
#: for each (canonical) wake status. Event ids are opaque identities:
#: nothing parses the prefix, and replay reuses the id already recorded
#: for a candidate (the waiting wake row, a reviewer fix's intent-bound
#: manifest), so an id minted before this change keeps its old spelling
#: for its whole life and stays the same identity. Only fresh mints use
#: these prefixes.
EVENT_ID_PREFIXES: Mapping[str, str] = {
    CANDIDATE_READY: "candidate_ready",
    REWORK_READY: "rework_ready",
    CANDIDATE_BLOCKED: "candidate_blocked",
    CANDIDATE_COMPLETE: "complete",
}
#: The model-named prefixes every event id minted before INFRA-400
#: carries (the legacy status, lower-cased), per canonical status. Kept
#: for the one path that re-derives a historical identity instead of
#: reading it back (a schema-36 reviewer fix row with no recorded event
#: id), which must reproduce the id the old runtime would have minted,
#: never a new one.
LEGACY_EVENT_ID_PREFIXES: Mapping[str, str] = {
    canonical: legacy.lower() for legacy, canonical in LEGACY_WAKE_STATUSES.items()
}


def wake_event_id_prefix(status: str) -> str:
    """The prefix for a freshly minted wake event id of ``status``."""

    return EVENT_ID_PREFIXES[canonical_wake_status(status)]


_SHA_PATTERN = re.compile(r"^[0-9a-f]{40}$")
_DIGEST_PATTERN = re.compile(r"^[0-9a-f]{64}$")
_EVENT_ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
#: Canonical Linear issue identifier grammar (INFRA-346): a 2-10 char team
#: key of upper-case letters and digits that contains at least one letter
#: (accepts both letter-leading keys like ``INFRA`` and numeric-leading
#: keys like the installed ``1ALL`` team), a literal hyphen, and a
#: no-leading-zero issue number. The leading negative lookahead is what
#: rejects an all-digit "team key" (e.g. ``123-4``) while still allowing a
#: digit to appear anywhere in a key that also has a letter (e.g. ``1ALL``).
#: The 2-char minimum matches the pre-existing grammar (a single-letter key
#: such as ``E-1`` was never accepted). worktrees.py, channel_hub.py, and
#: native_intent.py mirror this same numeric-leading allowance locally
#: (each keeps its own pre-existing team-key length bound and number-part
#: grammar) because importing this pattern there would change that
#: unrelated, out-of-scope behavior.
LINEAR_ISSUE_PATTERN = re.compile(r"^(?![0-9]+-)[A-Z0-9]{2,10}-[1-9][0-9]{0,5}$")


def is_linear_issue_id(value: str) -> bool:
    """True when ``value`` is a well-formed Linear issue identifier."""

    return LINEAR_ISSUE_PATTERN.match(value) is not None


# Deterministic seams so identity-race tests can interleave an attacker
# between syscalls; production behavior is the plain os call.
_fchmod = os.fchmod
_stat_path = os.stat
_MANIFEST_KEYS = frozenset(
    {
        "manifestVersion",
        "eventId",
        "status",
        "candidateSha",
        "baseSha",
        "branch",
        "linearIssues",
        "changedFiles",
        "verification",
        "blockers",
        "createdAt",
    }
)

#: INFRA-358 correction 362ca8b2 P1: fields a manifest may carry but is
#: not required to. ``correctionBinding`` is the EXPLICIT parent
#: correction a resubmission implements (``candidate submit ISSUE
#: --correction <id>``). Present only on a bound resubmission; every
#: manifest written before this field existed, and every first
#: submission, simply omits it. Because it is serialized with the rest
#: of the document, it is sealed by ``manifest_digest_for`` and can
#: never be altered after the freeze boundary.
_OPTIONAL_MANIFEST_KEYS = frozenset({"correctionBinding"})

#: The exact keys a ``correctionBinding`` carries. Every one of them is
#: compared again inside the registration transaction that retires the
#: correction, so the binding proves WHICH correction this candidate
#: replaces rather than letting the retirement infer one.
_CORRECTION_BINDING_KEYS = frozenset(
    {
        "correctionId",
        "reviewedSha",
        "payloadSha256",
        "projectKey",
        "issueId",
        "branch",
        "replacementCandidateSha",
    }
)


class ManifestError(ValueError):
    """Raised when a candidate manifest is invalid; nothing may proceed."""


@dataclass(frozen=True, slots=True)
class WakeEvent:
    """One validated explicit Fable wake; the only shape that can be queued.

    Construction fails closed on anything that is not a real wake status
    (either spelling, see :data:`LEGACY_WAKE_STATUSES`)
    with strict event-ID, Linear-issue, SHA, and digest grammar. The event
    is still never sufficient authority on its own: delivery re-reads the
    confined immutable manifest and compares it against these fields.
    """

    status: str
    issue_id: str
    candidate_sha: str
    base_sha: str
    manifest_path: str
    event_id: str
    manifest_digest: str
    #: INFRA-358 correction 07d8cd8b (consolidated boundary): the
    #: journaled event id of the correction reservation this corrected
    #: candidate was emitted under (it encodes the epoch), or ``None``
    #: for an uncorrected candidate or a wake rebuilt from a durable row.
    #: When present, wake registration re-proves this exact reservation
    #: AND Sol custody inside its own transaction before any wake intent
    #: becomes durable, so a later epoch's re-reservation of the same
    #: candidate and event never authorizes an old emitter.
    reservation_event_id: str | None = None

    def __post_init__(self) -> None:
        if self.status not in WAKE_STATUSES:
            raise ValueError(f"unknown wake status {self.status}")
        if _EVENT_ID_PATTERN.match(self.event_id or "") is None:
            raise ValueError(f"wake event id {self.event_id!r} is invalid")
        if LINEAR_ISSUE_PATTERN.match(self.issue_id or "") is None:
            raise ValueError(
                f"wake event issue {self.issue_id!r} is not a Linear issue"
            )
        for name in ("candidate_sha", "base_sha"):
            if _SHA_PATTERN.match(getattr(self, name) or "") is None:
                raise ValueError(f"wake event {name} is not a full sha")
        if _DIGEST_PATTERN.match(self.manifest_digest or "") is None:
            raise ValueError("wake event manifest_digest is invalid")
        if not self.manifest_path:
            raise ValueError("wake event manifest_path must not be empty")

    def render(self, generation: int) -> str:
        """Render the wake envelope for the exact channel generation invoked."""

        return (
            f"{self.status} issue={self.issue_id} "
            f"candidate={self.candidate_sha} base={self.base_sha} "
            f"manifest={self.manifest_path} event={self.event_id} "
            f"generation={generation}"
        )


@dataclass(frozen=True, slots=True)
class ManifestIdentity:
    """The stat fields observed for one published manifest -- ADVISORY.

    INFRA-411: NONE of these is a blocking identity term. The ONE
    blocking identity of a manifest is its CONTENT DIGEST, and every
    consumer proves it in the same :func:`read_manifest_snapshot` call
    that produces this record, on a descriptor already proven to be a
    regular, non-symlink, non-writable file directly inside the
    resolved state root whose stat is identical before, during and
    after a read of exactly ``st_size`` bytes.

    That is why the stat fields add nothing to the property being
    protected ("the manifest the Reviewer judged is the manifest being
    settled"): ``size`` is implied by a SHA-256 over exactly
    ``st_size`` bytes, ``mode`` is implied by the unconditional refusal
    of a writable file, and what ``device``/``inode``/``mtime_ns``
    uniquely detect is a BYTE-IDENTICAL manifest for the same eventId
    at a new inode -- which is not a threat, because the judged
    artifact IS the content, the filename is pinned to the eventId and
    the path is confined to the resolved root.

    Making them blocking was a live outage instead: a host reboot
    renumbers ``st_dev`` (16777231 -> 16777232 across the 2026-09-20
    21:12 UTC crash) and restoring or relocating the state directory
    renumbers ``st_ino`` (and usually ``st_mtime_ns``), each on a file
    that is provably the same file -- and settlement then refused
    ``admission_race`` forever with no supported clearing command
    (1ALL-3032).

    The fields are still WRITTEN to ``wake_deliveries.manifest_*``
    (NOT NULL); nothing compares them. INFRA-422 (critique MINOR-1):
    they are NOT authoritative for diagnosis either. A row is stamped
    when it is registered and re-stamped only when a resubmission
    rewrites it (``merger_turns``/``codex_merger``), so after a reboot
    renumbers ``st_dev`` -- or a state-directory restore renumbers
    ``st_ino`` and ``st_mtime_ns`` -- every existing row holds values
    that no longer describe the file, with nothing to correct them. Read
    the file itself, never these columns. Dropping them needs a
    migration on NOT NULL columns and is a follow-up of its own.
    """

    device: int
    inode: int
    size: int
    mtime_ns: int
    mode: int


@dataclass(frozen=True, slots=True)
class CandidateManifest:
    """One validated, immutable candidate emitted at a freeze boundary."""

    manifest_version: int
    event_id: str
    status: str
    candidate_sha: str
    base_sha: str
    branch: str
    linear_issues: tuple[str, ...]
    changed_files: tuple[str, ...]
    verification: tuple[tuple[str, str], ...]
    blockers: tuple[str, ...]
    created_at: str
    #: INFRA-358 correction 362ca8b2 P1: the explicit parent correction
    #: this candidate implements, as a canonical mapping with exactly
    #: :data:`_CORRECTION_BINDING_KEYS`. ``None`` on a first submission
    #: and on every manifest written before this field existed.
    correction_binding: Mapping[str, str] | None = None


def write_manifest(
    root: Path, manifest: CandidateManifest, *, head_sha: str
) -> Path:
    """Atomically publish one immutable manifest inside the state root.

    The document is fully validated first, the candidate must equal the
    proven repository HEAD, the payload is written through an exclusive
    unpredictable temporary file that is fsynced and made read-only, and
    publication uses an exclusive hard link so an existing manifest can
    never be replaced. The directory is fsynced after publication.
    """

    document = _serialize(manifest)
    _validate(document)
    if manifest.candidate_sha != head_sha:
        raise ManifestError(
            "candidateSha does not equal the repository HEAD at the freeze "
            "boundary"
        )
    resolved_root = _resolved_root(root)
    final_name = f"{manifest.event_id}.json"
    final_path = resolved_root / final_name
    directory_descriptor = os.open(
        resolved_root, os.O_RDONLY | os.O_DIRECTORY
    )
    try:
        descriptor, temporary = tempfile.mkstemp(
            prefix=".manifest-", suffix=".tmp", dir=resolved_root
        )
        temp_name = Path(temporary).name
        try:
            payload = json.dumps(document, sort_keys=True, indent=1).encode(
                "utf-8"
            )
            os.write(descriptor, payload)
            os.fsync(descriptor)
            _fchmod(descriptor, 0o444)
            os.fsync(descriptor)
            published = os.fstat(descriptor)
            named = os.stat(
                temp_name, dir_fd=directory_descriptor, follow_symlinks=False
            )
            if (named.st_dev, named.st_ino) != (
                published.st_dev,
                published.st_ino,
            ):
                raise ManifestError(
                    f"manifest {final_name} temporary was replaced during "
                    "publication"
                )
            try:
                os.link(
                    temp_name,
                    final_name,
                    src_dir_fd=directory_descriptor,
                    dst_dir_fd=directory_descriptor,
                    follow_symlinks=False,
                )
            except FileExistsError:
                raise ManifestError(
                    f"manifest {final_name} is immutable"
                ) from None
            linked = os.stat(
                final_name,
                dir_fd=directory_descriptor,
                follow_symlinks=False,
            )
            if (linked.st_dev, linked.st_ino) != (
                published.st_dev,
                published.st_ino,
            ):
                os.unlink(final_name, dir_fd=directory_descriptor)
                raise ManifestError(
                    f"manifest {final_name} was replaced during publication"
                )
        finally:
            os.close(descriptor)
            with suppress(FileNotFoundError):
                os.unlink(temp_name, dir_fd=directory_descriptor)
        os.fsync(directory_descriptor)
    finally:
        os.close(directory_descriptor)
    return final_path


def manifest_digest_for(manifest: CandidateManifest) -> str:
    """Compute the content digest of one manifest's canonical serialization."""

    document = _serialize(manifest)
    payload = json.dumps(document, sort_keys=True, indent=1).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def manifest_document(manifest: CandidateManifest) -> dict[str, Any]:
    """The canonical serialized document of one validated manifest."""

    document = _serialize(manifest)
    _validate(document)
    return document


def manifest_from_document(value: dict[str, Any]) -> CandidateManifest:
    """Validate and rebuild one manifest from its canonical document."""

    _validate(value)
    return CandidateManifest(
        manifest_version=value["manifestVersion"],
        event_id=value["eventId"],
        status=value["status"],
        candidate_sha=value["candidateSha"],
        base_sha=value["baseSha"],
        branch=value["branch"],
        linear_issues=tuple(value["linearIssues"]),
        changed_files=tuple(value["changedFiles"]),
        verification=tuple(
            (entry["command"], entry["outcome"])
            for entry in value["verification"]
        ),
        blockers=tuple(value["blockers"]),
        created_at=value["createdAt"],
        correction_binding=(
            None
            if value.get("correctionBinding") is None
            else dict(value["correctionBinding"])
        ),
    )


@dataclass(frozen=True, slots=True)
class ManifestSnapshot:
    """One validated manifest with its content digest and file identity."""

    manifest: CandidateManifest
    digest: str
    #: INFRA-411: the stat fields observed at this read. ADVISORY ONLY
    #: -- never compared as authority; writers record them in the
    #: ``manifest_*`` columns so a describe/receipt path can show them.
    identity: ManifestIdentity


def read_manifest(
    path: Path, *, root: Path, expected_digest: str | None = None
) -> CandidateManifest:
    """Read one confined immutable manifest; see read_manifest_snapshot."""

    return read_manifest_snapshot(
        path, root=root, expected_digest=expected_digest
    ).manifest


def read_manifest_snapshot(
    path: Path,
    *,
    root: Path,
    expected_digest: str | None = None,
) -> ManifestSnapshot:
    """Strictly read one immutable manifest confined to the state root.

    The file must live directly inside the resolved root, must not be a
    symlink, must not be writable (checked on the opened descriptor),
    and its stat must be identical before the read, after the read and
    on the path the read used (the torn-read guard). When the durable
    ``expected_digest`` recorded at publication or delivery is supplied,
    a SHA-256 over exactly the bytes read must equal it. Callers receive
    the validated snapshot so they never restat the path themselves.

    INFRA-411: that digest is the ONLY blocking identity term (see
    :class:`ManifestIdentity`).
    """

    resolved_root = _resolved_root(root)
    name = path.name
    if not name.endswith(".json") or (
        _EVENT_ID_PATTERN.match(name[: -len(".json")]) is None
    ):
        raise ManifestError(f"manifest filename {name!r} is invalid")
    parent = Path(os.path.realpath(path.parent))
    if parent != resolved_root:
        raise ManifestError(
            f"manifest {name} is outside the configured state root"
        )
    target = parent / name
    try:
        descriptor = os.open(target, os.O_RDONLY | os.O_NOFOLLOW)
    except OSError as error:
        raise ManifestError(
            f"manifest {name} is unreadable or a symlink"
        ) from error
    try:
        before = os.fstat(descriptor)
        if not stat.S_ISREG(before.st_mode):
            raise ManifestError(f"manifest {name} is not a regular file")
        if before.st_mode & 0o222:
            raise ManifestError(f"manifest {name} is mutable")
        raw = os.read(descriptor, before.st_size + 1)
        after = os.fstat(descriptor)
        current = _stat_path(target, follow_symlinks=False)
        before_identity = _observed_identity(before)
        if (
            before_identity != _observed_identity(after)
            or before_identity != _observed_identity(current)
        ):
            raise ManifestError(
                f"manifest {name} changed identity during the read"
            )
    finally:
        os.close(descriptor)
    digest = hashlib.sha256(raw).hexdigest()
    if expected_digest is not None and digest != expected_digest:
        raise ManifestError(
            f"manifest {name} content digest does not match the durable "
            "identity recorded at publication"
        )
    identity = before_identity
    try:
        value = json.loads(raw.decode("utf-8"))
    except (json.JSONDecodeError, UnicodeDecodeError) as error:
        raise ManifestError(f"manifest {name} is unreadable") from error
    if not isinstance(value, dict):
        raise ManifestError("manifest root must be an object")
    manifest = manifest_from_document(value)
    if value["eventId"] != name[: -len(".json")]:
        raise ManifestError(
            f"manifest {name} filename does not match its eventId"
        )
    return ManifestSnapshot(
        manifest=manifest,
        digest=digest,
        identity=identity,
    )


def wake_event_for(
    manifest: CandidateManifest,
    path: Path,
    *,
    reservation_event_id: str | None = None,
) -> WakeEvent:
    """Derive the typed wake envelope for one validated manifest."""

    return WakeEvent(
        status=manifest.status,
        issue_id=manifest.linear_issues[0],
        candidate_sha=manifest.candidate_sha,
        base_sha=manifest.base_sha,
        manifest_path=str(path),
        event_id=manifest.event_id,
        manifest_digest=manifest_digest_for(manifest),
        reservation_event_id=reservation_event_id,
    )


def _observed_identity(entry: os.stat_result) -> ManifestIdentity:
    """The advisory stat record of one stat result."""

    return ManifestIdentity(
        device=entry.st_dev,
        inode=entry.st_ino,
        size=entry.st_size,
        mtime_ns=entry.st_mtime_ns,
        mode=stat.S_IMODE(entry.st_mode),
    )


def _resolved_root(root: Path) -> Path:
    try:
        resolved = root.resolve(strict=True)
    except OSError as error:
        raise ManifestError("manifest state root does not exist") from error
    if not resolved.is_dir():
        raise ManifestError("manifest state root is not a directory")
    return resolved


def _serialize(manifest: CandidateManifest) -> dict[str, Any]:
    document: dict[str, Any] = {
        "manifestVersion": manifest.manifest_version,
        "eventId": manifest.event_id,
        "status": manifest.status,
        "candidateSha": manifest.candidate_sha,
        "baseSha": manifest.base_sha,
        "branch": manifest.branch,
        "linearIssues": list(manifest.linear_issues),
        "changedFiles": list(manifest.changed_files),
        "verification": [
            {"command": command, "outcome": outcome}
            for command, outcome in manifest.verification
        ],
        "blockers": list(manifest.blockers),
        "createdAt": manifest.created_at,
    }
    if manifest.correction_binding is not None:
        document["correctionBinding"] = {
            key: str(manifest.correction_binding[key])
            for key in sorted(_CORRECTION_BINDING_KEYS)
        }
    return document


def _validate(document: dict[str, Any]) -> None:
    supplied = set(document)
    missing = _MANIFEST_KEYS - supplied
    if missing:
        raise ManifestError(f"manifest is missing {sorted(missing)[0]}")
    extra = supplied - _MANIFEST_KEYS - _OPTIONAL_MANIFEST_KEYS
    if extra:
        raise ManifestError(
            f"manifest carries unknown field {sorted(extra)[0]}"
        )
    binding = document.get("correctionBinding")
    if binding is not None:
        if not isinstance(binding, dict):
            raise ManifestError("correctionBinding is not an object")
        binding_keys = set(binding)
        binding_missing = _CORRECTION_BINDING_KEYS - binding_keys
        if binding_missing:
            raise ManifestError(
                f"correctionBinding is missing {sorted(binding_missing)[0]}"
            )
        binding_extra = binding_keys - _CORRECTION_BINDING_KEYS
        if binding_extra:
            raise ManifestError(
                "correctionBinding carries unknown field "
                f"{sorted(binding_extra)[0]}"
            )
        for key in sorted(_CORRECTION_BINDING_KEYS):
            if not isinstance(binding[key], str) or not binding[key].strip():
                raise ManifestError(
                    f"correctionBinding {key} is not a non-empty string"
                )
    version = document["manifestVersion"]
    if version != MANIFEST_VERSION:
        raise ManifestError(f"unknown manifest version {version!r}")
    status = document["status"]
    if status not in WAKE_STATUSES:
        raise ManifestError(f"unknown manifest status {status!r}")
    event_id = document["eventId"]
    if not isinstance(event_id, str) or (
        _EVENT_ID_PATTERN.match(event_id) is None
    ):
        raise ManifestError(f"manifest eventId {event_id!r} is invalid")
    branch = document["branch"]
    if not isinstance(branch, str) or not branch or branch != branch.strip():
        raise ManifestError("manifest branch is invalid")
    for field in ("candidateSha", "baseSha"):
        value = document[field]
        if not isinstance(value, str) or _SHA_PATTERN.match(value) is None:
            raise ManifestError(f"manifest {field} is not a full sha")
    created_at = document["createdAt"]
    if not isinstance(created_at, str):
        raise ManifestError("manifest createdAt is invalid")
    try:
        datetime.fromisoformat(created_at)
    except ValueError as error:
        raise ManifestError("manifest createdAt is invalid") from error
    issues = _string_list(document, "linearIssues")
    for issue in issues:
        if LINEAR_ISSUE_PATTERN.match(issue) is None:
            raise ManifestError(
                f"manifest linearIssues entry {issue!r} is not a Linear "
                "issue identifier"
            )
    files = _string_list(document, "changedFiles")
    _string_list(document, "blockers")
    for candidate_file in files:
        parts = Path(candidate_file).parts
        if Path(candidate_file).is_absolute() or ".." in parts:
            raise ManifestError(
                f"manifest changed file {candidate_file!r} escapes the "
                "repository path"
            )
    verification = document["verification"]
    if not isinstance(verification, list):
        raise ManifestError("manifest verification is invalid")
    for entry in verification:
        if (
            not isinstance(entry, dict)
            or set(entry) != {"command", "outcome"}
            or not all(
                isinstance(entry[key], str) and entry[key]
                for key in ("command", "outcome")
            )
        ):
            raise ManifestError("manifest verification entries are invalid")
    if not issues:
        raise ManifestError(
            "every wakeable manifest requires at least one entry in "
            "linearIssues"
        )
    canonical = canonical_wake_status(status)
    if canonical in _READY_STATUSES:
        if not files:
            raise ManifestError(
                "ready manifests require at least one entry in changedFiles"
            )
        if not verification:
            raise ManifestError(
                "ready manifests require exact verification entries"
            )
    if canonical == CANDIDATE_BLOCKED and not files and not document["blockers"]:
        raise ManifestError(
            "blocked manifests without changed files require blockers"
        )
    if canonical == CANDIDATE_COMPLETE and not files and not verification:
        raise ManifestError(
            "complete manifests without changed files require verification"
        )


def _string_list(document: dict[str, Any], field: str) -> list[str]:
    value = document[field]
    if not isinstance(value, list) or not all(
        isinstance(item, str) and item for item in value
    ):
        raise ManifestError(f"manifest {field} is invalid")
    if len(set(value)) != len(value):
        raise ManifestError(f"manifest {field} contains duplicate entries")
    return value
