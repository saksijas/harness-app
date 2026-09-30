"""Trusted verification runner and content-addressed receipts (INFRA-186).

Receipts come from THIS runner's own measurements of the tree, the
environment, and the command's execution — never from anything a model
says happened. A model can request that a gate command be run, but it
can never author, forge, or backdate a receipt that validates: the
receipt's identity (``receipt_id``) is the sha256 of a canonical
binding document built entirely from facts this runner measured
itself (the git tree, the exact candidate commit HEAD names, any
uncommitted diff, dependency lockfile bytes, the runner's own
fingerprint, and the command's actual exit code / output), and the
receipt's ``signature`` is an hmac-sha256 over
that same document keyed by a secret held only by this runner's state
directory. Nothing a prompt or model output supplies is ever trusted
as-is; it is either recomputed by the runner or ignored.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import platform
import re
import secrets
import shlex
import subprocess
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import Any

from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventInput, EventStore

RUNNER_VERSION = 2

# The mandatory candidate gate (and any other gate id listed here) is
# authorized for EXACTLY one command, defined in trusted code — never
# supplied by a caller. HMAC over a receipt proves this runner executed
# the given command; it does NOT by itself prove that command was the
# authorized full suite. ``run_verified`` refuses (before running
# anything) to mint a receipt for an authorized gate id under any other
# command, and the authorized specification is bound into the attested
# document itself (see ``_gate_spec``) so that later tightening or
# changing an entry here retroactively invalidates receipts signed
# under the old specification. An unknown/ad-hoc gate id is unrestricted.
AUTHORIZED_GATES: Mapping[str, str] = {
    "candidate-full-gate": "uv run pytest -q",
}

_DEPENDENCY_FILES = ("uv.lock", "pyproject.toml")
_ABSENT_MARKER = b"<absent>"

# An authorized gate's command string is only as good as the environment
# it runs in: ``pytest -q`` under ``PYTEST_ADDOPTS="-k smoke"`` collects
# a fraction of the suite while the receipt would still read like a full
# run. For an authorized gate id, these variables must therefore be
# unset — the sole exception being testmon's ``--testmon-noselect``,
# which turns coverage collection on and deselects nothing, so the
# complete suite still runs (INFRA-315).
_COLLECTION_ENV_VARS = (
    "PYTEST_ADDOPTS",
    "PYTEST_PLUGINS",
    "PYTEST_DISABLE_PLUGIN_AUTOLOAD",
)
_FULL_COLLECTION_ADDOPTS = frozenset({"", "--testmon-noselect"})

_COUNT_PATTERNS = {
    "passed": re.compile(r"(\d+) passed"),
    "failed": re.compile(r"(\d+) failed"),
    "error": re.compile(r"(\d+) error"),
}

_BINDING_FIELDS = (
    "schema_version",
    "gate_id",
    "command",
    "gate_spec",
    "tree_hash",
    "candidate_sha",
    "dirty_patch_hash",
    "dependency_hash",
    "runner_fingerprint",
    "exit_code",
    "test_counts",
    "output_hash",
)


# INFRA-304 (Sol correction f522683d, packet 2): reusable baseline
# evidence lives on the EXISTING verification-receipt path -- there is no
# second store. A receipt row carries the runner's measured facts
# (command, tree/candidate identity, dependency_hash, runner_fingerprint,
# test_counts, signature); the additional facts a baseline needs (the
# exact base sha the run executed on, the test selection, each failure's
# signature, the raw counts including skips, and -- for a candidate run --
# the comparison against its matching baseline) are persisted as the JSON
# payload of ONE event on that same receipt aggregate. The payload is the
# receipt's evidence document; it is never a skip or xfail list, and
# nothing in this module ever emits a deselection argument from it.
_BASELINE_EVENT_TYPE = "verification_receipt.baseline_evidence"
_BASELINE_EVIDENCE_SCHEMA = 1
BASELINE_ROLE = "baseline"
CANDIDATE_ROLE = "candidate"
_BASELINE_ROLES = (BASELINE_ROLE, CANDIDATE_ROLE)
# A bounded read never walks the whole event log: the newest few
# evidence documents for one exact base sha are all a lookup can use.
_BASELINE_SCAN_LIMIT = 50

# Reuse verdicts. ``evidence_only`` is what a baseline run itself
# records: a baseline is evidence, never a decision. ``reusable`` and
# ``investigation_required`` are only ever the verdict of a CANDIDATE
# comparison against a matching baseline.
REUSE_EVIDENCE_ONLY = "evidence_only"
REUSE_REUSABLE = "reusable"
REUSE_INVESTIGATION_REQUIRED = "investigation_required"

# The named reason a refusal carries. Every one of these is the
# contract's own invalidation rule, reported by name so a replacement
# worker can say WHY it must investigate rather than carry a failure.
REASON_NO_MATCHING_BASELINE = "no_matching_baseline"
REASON_NEW_FAILURE = "new_failure"
REASON_CHANGED_SIGNATURE = "changed_signature"
REASON_CHANGED_ENVIRONMENT = "changed_environment"
REASON_TOUCHED_BEHAVIOR = "touched_behavior"
REASON_NO_CANDIDATE_COMPARISON = "no_candidate_comparison"
# INFRA-304 (Sol correction ce7bed08): the conservative half of the
# touched-behavior rule. A baseline failure whose relevance to this
# candidate's changed production paths cannot be PROVEN from the
# dependency/impact evidence is investigated, never reused -- uncertain
# relevance fails toward investigation rather than toward reuse.
REASON_RELEVANCE_UNPROVEN = "relevance_unproven"

# INFRA-304 (Sol correction ce7bed08): the subprocess execution
# environment is part of what a run's result means. ``pytest -q`` under a
# different PYTHONPATH, a different PYTHONHASHSEED, a different
# HERMES_*/PYTEST_* setting, or a different interpreter is not the same
# measurement, so those exact values -- read from the environment the
# runner actually hands the subprocess, never from a caller's label --
# are hashed into an ``environment_fingerprint`` stored beside the
# receipt's own ``runner_fingerprint`` in the evidence document and
# compared on every lookup.
_ENVIRONMENT_VARIABLES = ("PYTHONPATH", "PYTHONHASHSEED")
_ENVIRONMENT_PREFIXES = ("HERMES_", "PYTEST_")

# A queried case's status. ``unknown`` is what an unexecuted case gets:
# the baseline never ran it, so it is neither passing nor pre-existing.
CASE_UNKNOWN = "unknown"
CASE_PASSING = "passing"
CASE_PRE_EXISTING_FAILURE = "pre_existing_failure"

# One line of pytest's short test summary: ``FAILED path::test - msg``.
# The status words are the ones pytest itself prints, so what is parsed
# here is still the RUNNER's own measurement of its own subprocess
# output -- never a caller's claim about what happened.
_SUMMARY_LINE = re.compile(
    r"^(FAILED|ERROR|PASSED|SKIPPED|XFAIL|XPASS)\s+(\S+)(?:\s+-\s+(.*))?$"
)
_FAILING_STATUSES = frozenset({"FAILED", "ERROR"})

# Raw counts for the evidence document. Deliberately NOT
# ``_COUNT_PATTERNS``: that mapping is bound into the attested receipt
# document (and is shared with ``impact_testing``), so widening it would
# change existing receipt identities. The contract's raw result --
# passed, failed, errored, skipped -- is recorded alongside it instead.
_RAW_COUNT_PATTERNS = {
    "passed": re.compile(r"(\d+) passed"),
    "failed": re.compile(r"(\d+) failed"),
    "errored": re.compile(r"(\d+) errors?\b"),
    "skipped": re.compile(r"(\d+) skipped"),
    "xfailed": re.compile(r"(\d+) xfailed"),
    "xpassed": re.compile(r"(\d+) xpassed"),
}


@dataclass(frozen=True, slots=True)
class FailureSignature:
    """One failing case's signature: its test id, the module/path that id
    names, and the assertion or error text pytest reported for it."""

    test_id: str
    path: str
    message: str

    def as_dict(self) -> dict[str, str]:
        return {"test_id": self.test_id, "path": self.path, "message": self.message}

    @classmethod
    def from_dict(cls, document: Mapping[str, Any]) -> FailureSignature:
        return cls(
            test_id=str(document.get("test_id", "")),
            path=str(document.get("path", "")),
            message=str(document.get("message", "")),
        )


@dataclass(frozen=True, slots=True)
class BaselineRun:
    """What a caller asks ``run_verified`` to record baseline evidence
    for. Only the *role*, the test *selection*, and (for a candidate) the
    declared base sha are caller-supplied; everything the evidence
    actually attests -- the base sha the run executed on, the changed
    paths, the failure signatures, the counts -- is measured by this
    runner, exactly as the receipt's own facts are."""

    role: str = BASELINE_ROLE
    selection: tuple[str, ...] = ()
    base_sha: str = ""


@dataclass(frozen=True, slots=True)
class BaselineEvidence:
    """The evidence document recorded on a receipt for one baseline or
    candidate run."""

    receipt_id: str
    role: str
    base_sha: str
    candidate_sha: str
    gate_id: str
    command: str
    selection: tuple[str, ...]
    dependency_hash: str
    runner_fingerprint: str
    exit_code: int
    counts: dict[str, int]
    failures: tuple[FailureSignature, ...]
    executed: tuple[str, ...]
    environment_fingerprint: str = ""
    changed_paths: tuple[str, ...] = ()
    baseline_receipt_id: str = ""
    comparison: dict[str, Any] | None = None
    reuse: str = REUSE_EVIDENCE_ONLY
    reason: str = ""
    detail: str = ""
    payload: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_payload(cls, document: Mapping[str, Any]) -> BaselineEvidence:
        comparison = document.get("comparison")
        return cls(
            receipt_id=str(document.get("receipt_id", "")),
            role=str(document.get("role", "")),
            base_sha=str(document.get("base_sha", "")),
            candidate_sha=str(document.get("candidate_sha", "")),
            gate_id=str(document.get("gate_id", "")),
            command=str(document.get("command", "")),
            selection=tuple(str(item) for item in document.get("selection", ())),
            dependency_hash=str(document.get("dependency_hash", "")),
            runner_fingerprint=str(document.get("runner_fingerprint", "")),
            exit_code=int(document.get("exit_code", 0)),
            counts={
                str(key): int(value)
                for key, value in dict(document.get("counts", {})).items()
            },
            failures=tuple(
                FailureSignature.from_dict(item)
                for item in document.get("failures", ())
            ),
            executed=tuple(str(item) for item in document.get("executed", ())),
            environment_fingerprint=str(document.get("environment_fingerprint", "")),
            changed_paths=tuple(
                str(item) for item in document.get("changed_paths", ())
            ),
            baseline_receipt_id=str(document.get("baseline_receipt_id", "")),
            comparison=dict(comparison) if isinstance(comparison, Mapping) else None,
            reuse=str(document.get("reuse", "")),
            reason=str(document.get("reason", "")),
            detail=str(document.get("detail", "")),
            payload=dict(document),
        )


@dataclass(frozen=True, slots=True)
class VerificationReceipt:
    """One content-addressed, signed record of a runner-measured gate run."""

    receipt_id: str
    schema_version: int
    gate_id: str
    command: str
    tree_hash: str
    candidate_sha: str
    dirty_patch_hash: str
    dependency_hash: str
    runner_fingerprint: str
    exit_code: int
    test_counts: dict[str, int]
    duration_seconds: float
    output_hash: str
    signature: str
    created_at: str


def _parse_test_counts(output: str) -> dict[str, int]:
    """Best-effort pytest-style counts from the tail of combined output."""

    lines = [line for line in output.strip().splitlines() if line.strip()]
    tail = "\n".join(lines[-10:])
    counts: dict[str, int] = {}
    for label, pattern in _COUNT_PATTERNS.items():
        match = pattern.search(tail)
        if match is not None:
            counts[label] = int(match.group(1))
    return counts


def _parse_raw_counts(output: str) -> dict[str, int]:
    """The contract's raw result for one run -- passed, failed, errored,
    skipped (plus xfailed/xpassed when pytest reports them) -- read from
    the tail of the runner's own captured output."""

    lines = [line for line in output.strip().splitlines() if line.strip()]
    tail = "\n".join(lines[-10:])
    counts: dict[str, int] = {}
    for label, pattern in _RAW_COUNT_PATTERNS.items():
        match = pattern.search(tail)
        if match is not None:
            counts[label] = int(match.group(1))
    return counts


def _parse_summary(output: str) -> tuple[tuple[FailureSignature, ...], tuple[str, ...]]:
    """``(failure signatures, executed test ids)`` from pytest's short
    test summary lines in this run's own output.

    Only cases the run actually REPORTED are returned as executed. A run
    whose summary lists failures alone therefore proves nothing about any
    other case, and a lookup for one of them answers ``unknown`` -- never
    ``passing`` and never ``pre-existing``."""

    failures: list[FailureSignature] = []
    executed: list[str] = []
    seen: set[str] = set()
    for raw_line in output.splitlines():
        match = _SUMMARY_LINE.match(raw_line.strip())
        if match is None:
            continue
        status, test_id, message = match.group(1), match.group(2), match.group(3)
        if test_id not in seen:
            seen.add(test_id)
            executed.append(test_id)
        if status in _FAILING_STATUSES:
            failures.append(
                FailureSignature(
                    test_id=test_id,
                    path=test_id.split("::", maxsplit=1)[0],
                    message=(message or "").strip(),
                )
            )
    return tuple(failures), tuple(executed)


def _normalize_selection(selection: Sequence[str] | None) -> tuple[str, ...]:
    """The test selection, canonicalized for exact comparison: each entry
    stripped, empties dropped, ORDER PRESERVED (a different order is a
    different selection and must not silently match)."""

    if not selection:
        return ()
    return tuple(str(item).strip() for item in selection if str(item).strip())


def _paths_intersect(changed: str, failing: str) -> bool:
    """Whether a changed path IS the module/path a baseline failure was
    recorded under -- the one touch that needs no further evidence,
    because the failing test's own file is what the candidate edited.

    Equality or directory containment only. An identical *file name* used
    to count here too (INFRA-304, Sol correction ce7bed08): it is neither
    necessary nor sufficient -- ``src/service.py`` and
    ``tests/test_service.py`` do not share a name, while two unrelated
    ``__init__.py`` files do -- so the real question, whether a changed
    production path is exercised by the failing test, is answered from
    the dependency/impact evidence in ``_behavior_link`` instead."""

    left = PurePosixPath(changed.strip())
    right = PurePosixPath(failing.strip())
    if not changed.strip() or not failing.strip():
        return False
    if left == right:
        return True
    return str(right).startswith(f"{left}/") or str(left).startswith(f"{right}/")


def _same_file(left: str, right: str) -> bool:
    """Whether two recorded paths name the same file.

    Both sides are compared as posix paths. Testmon may record an
    absolute path for a file the changed set names repo-relative, so a
    suffix that begins on a path boundary counts as the same file; a
    bare name suffix never does."""

    left_value = str(left).strip().replace("\\", "/").lstrip("./")
    right_value = str(right).strip().replace("\\", "/").lstrip("./")
    if not left_value or not right_value:
        return False
    if left_value == right_value:
        return True
    return left_value.endswith(f"/{right_value}") or right_value.endswith(
        f"/{left_value}"
    )


def _exercised_paths(
    dependencies: Mapping[str, Sequence[str]] | None, test_id: str, failing_path: str
) -> tuple[str, ...] | None:
    """The production files the dependency/impact evidence records this
    failing test as exercising, or ``None`` when that evidence says
    nothing about it at all.

    The exact node id is preferred. When the evidence holds no row for
    that id (a parametrized case testmon recorded under a different id,
    say) the union over the nodes in the SAME test file is used, which is
    wider and therefore still conservative. ``None`` means unproven, not
    "exercises nothing"."""

    if dependencies is None:
        return None
    exact = dependencies.get(test_id)
    if exact is not None:
        return tuple(str(item) for item in exact)
    merged = {
        str(item)
        for node, paths in dependencies.items()
        if _same_file(node.split("::", maxsplit=1)[0], failing_path)
        for item in paths
    }
    return tuple(sorted(merged)) if merged else None


def _behavior_link(
    *,
    changed_paths: Sequence[str],
    failures: Sequence[Mapping[str, Any]],
    dependencies: Mapping[str, Sequence[str]] | None,
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """``(touched paths, failing test ids whose relevance is unproven)``.

    A baseline failure is relevant to this candidate when the candidate
    changed the failing test's own file, or when the dependency/impact
    evidence links that failing test to a changed path. When neither
    holds AND the evidence knows nothing about the failing test, the
    relevance is unproven: it goes in the second tuple, and the caller
    refuses reuse rather than assuming irrelevance.

    A candidate that changed no paths at all raises the question for
    nothing -- there is no production change whose relevance could be in
    doubt -- so both tuples are empty."""

    changed = [str(item) for item in changed_paths if str(item).strip()]
    if not changed:
        return (), ()
    touched: set[str] = set()
    unproven: list[str] = []
    for failure in failures:
        test_id = str(failure.get("test_id", ""))
        failing_path = str(failure.get("path", ""))
        direct = {item for item in changed if _paths_intersect(item, failing_path)}
        if direct:
            touched |= direct
            continue
        exercised = _exercised_paths(dependencies, test_id, failing_path)
        if exercised is None:
            unproven.append(test_id)
            continue
        touched |= {
            item
            for item in changed
            for source in exercised
            if _same_file(item, source)
        }
    return tuple(sorted(touched)), tuple(sorted(set(unproven)))


def _relevant_environment(env: Mapping[str, str] | None) -> dict[str, str]:
    """The exact subprocess environment variables that can change what a
    test run does or reports, read from the environment the runner
    actually passes to the subprocess (``os.environ`` when it passes
    none). Never a caller-supplied label."""

    source: Mapping[str, str] = os.environ if env is None else env
    return {
        str(name): str(value)
        for name, value in sorted(source.items())
        if str(name) in _ENVIRONMENT_VARIABLES
        or str(name).startswith(_ENVIRONMENT_PREFIXES)
    }


def _environment_fingerprint(env: Mapping[str, str] | None) -> str:
    """sha256 over the resolved interpreter path plus those variables.

    Deliberately a SIBLING of the receipt's ``runner_fingerprint`` rather
    than part of it: ``runner_fingerprint`` is bound into the attested,
    content-addressed receipt document, so folding a per-invocation
    environment into it would change every existing receipt's identity.
    The evidence document carries this instead, and ``baseline_lookup``
    compares it exactly."""

    material = {
        "interpreter": os.path.realpath(sys.executable),
        "variables": _relevant_environment(env),
    }
    return hashlib.sha256(
        json.dumps(material, sort_keys=True).encode("utf-8")
    ).hexdigest()


def _impact_dependencies(cwd: Path) -> dict[str, tuple[str, ...]] | None:
    """The existing dependency/impact evidence for ``cwd``: which source
    files each recorded test node exercises. Imported lazily because
    ``impact_testing`` imports this module."""

    from hermes_orchestrator.impact_testing import coverage_dependencies

    return coverage_dependencies(cwd)


def _dependency_hash(cwd: Path) -> str:
    """sha256 over the bytes of the dependency files; a missing file
    hashes as an absent-marker rather than being skipped."""

    hasher = hashlib.sha256()
    for name in _DEPENDENCY_FILES:
        path = cwd / name
        if path.exists():
            hasher.update(path.read_bytes())
        else:
            hasher.update(_ABSENT_MARKER)
        hasher.update(b"\x00")
    return hasher.hexdigest()


def _normalize_command(command: str) -> str:
    """Canonical form used for every command comparison in this module:
    re-shell-quoted after splitting, so equivalent commands that differ
    only in whitespace or quoting style compare and hash identically."""

    return shlex.join(shlex.split(command))


def _gate_spec(gate_id: str) -> str:
    """The authorized command specification bound into the attested
    document for ``gate_id``, recomputed from the CURRENT
    ``AUTHORIZED_GATES`` mapping — never stored. An unknown/ad-hoc gate
    id binds the literal marker ``"adhoc"``. Because this is recomputed
    at validation time rather than read back from the database,
    changing ``AUTHORIZED_GATES`` after a receipt was signed changes
    what this function returns for that receipt's ``gate_id``, which
    changes the recomputed canonical document, which fails signature
    verification for every receipt signed under the old specification."""

    authorized_command = AUTHORIZED_GATES.get(gate_id)
    if authorized_command is None:
        return "adhoc"
    return _normalize_command(authorized_command)


def _runner_fingerprint() -> str:
    material = f"{RUNNER_VERSION}:{sys.version}:{platform.platform()}"
    return hashlib.sha256(material.encode("utf-8")).hexdigest()


def _git(cwd: Path, *args: str) -> str:
    completed = subprocess.run(
        ("git", "-C", str(cwd), *args),
        check=True,
        capture_output=True,
        text=True,
    )
    return completed.stdout


def _git_succeeds(cwd: Path, *args: str) -> bool:
    """Run a git query for its exit status alone (``merge-base
    --is-ancestor``), never raising on a non-zero result."""

    completed = subprocess.run(
        ("git", "-C", str(cwd), *args),
        check=False,
        capture_output=True,
        text=True,
    )
    return completed.returncode == 0


SIGNING_KEY_NAME = "verifier.key"


def signing_key(state_dir: Path) -> bytes:
    """Read (or create, once) the 32-byte signing key ``state_dir`` holds.

    The key file is created mode 0600 so nothing but this runner can
    ever produce a valid signature. Shared by :class:`Verifier` and by
    the runners that sign their own documents with the same key
    (INFRA-605: ``tools rehearse run`` receipts).
    """

    state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    path = state_dir / SIGNING_KEY_NAME
    try:
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        key_hex = path.read_text(encoding="ascii").strip()
    else:
        key_hex = secrets.token_bytes(32).hex()
        try:
            os.write(descriptor, key_hex.encode("ascii"))
        finally:
            os.close(descriptor)
    return bytes.fromhex(key_hex)


def _canonical_document(document: Mapping[str, Any]) -> bytes:
    return json.dumps(document, sort_keys=True, separators=(",", ":")).encode()


def sign_document(state_dir: Path, document: Mapping[str, Any]) -> str:
    """hmac-sha256 over the canonical JSON of ``document``, keyed by the
    runner's signing key (created on first use)."""

    return hmac.new(
        signing_key(state_dir), _canonical_document(document), hashlib.sha256
    ).hexdigest()


def document_signature_valid(
    state_dir: Path, document: Mapping[str, Any], signature: str
) -> bool:
    """Whether ``signature`` is this runner's signature of ``document``.

    Read-only: a state directory without a key has signed nothing, so
    the answer is ``False`` and no key is created.
    """

    path = state_dir / SIGNING_KEY_NAME
    try:
        key = bytes.fromhex(path.read_text(encoding="ascii").strip())
    except (OSError, ValueError):
        return False
    expected = hmac.new(key, _canonical_document(document), hashlib.sha256)
    return hmac.compare_digest(expected.hexdigest(), signature)


class Verifier:
    """Runs gate commands and records/validates trusted receipts."""

    def __init__(
        self,
        database: Database,
        *,
        events: EventStore,
        state_dir: Path,
        run: Callable[..., subprocess.CompletedProcess[str]] | None = None,
        now: Callable[[], datetime] | None = None,
        impact_evidence: Callable[[Path], Mapping[str, Sequence[str]] | None]
        | None = None,
    ) -> None:
        self._database = database
        self._events = events
        self._state_dir = state_dir
        self._run = run or subprocess.run
        self._now = now or (lambda: datetime.now(UTC))
        # INFRA-304 (Sol correction ce7bed08): the existing
        # dependency/impact evidence -- which source files each recorded
        # test node exercises -- read from the store ``impact_testing``
        # already keeps. Injectable only so a caller can point at a
        # different checkout's evidence; there is no second store.
        self._impact_evidence = impact_evidence or _impact_dependencies
        self._key: bytes | None = None

    def _signing_key(self) -> bytes:
        """Read (or create, once) the 32-byte hex signing key this runner
        alone holds. The key file is created mode 0600 so nothing but
        this runner can ever produce a valid signature."""

        if self._key is None:
            self._key = signing_key(self._state_dir)
        return self._key

    def _context(self, cwd: Path, gate_id: str, command: str) -> dict[str, Any]:
        """Facts about the tree, dependencies, environment, and command,
        measured BY THIS RUNNER right now — never taken from a caller's
        say-so.

        ``candidate_sha`` (INFRA-339 packet 3, Sol correction 03f54358):
        ``git rev-parse HEAD``, measured by THIS runner exactly as
        ``tree_hash`` is — never accepted as a caller-asserted value. A
        receipt's ``tree_hash`` alone (``HEAD^{tree}``) cannot distinguish
        the candidate COMMIT it was produced under: two different
        candidate SHAs can share one identical tree (an empty commit,
        say), and without ``candidate_sha`` bound into the receipt those
        two candidates' evidence collapsed to the same content-addressed
        receipt. ``candidate_sha`` is always the full 40-hex commit id
        ``git`` prints, never empty and never omitted.

        ``dirty_patch_hash`` characterization (INFRA-339 packet 3, load-
        bearing for ``graph_lifecycle``'s ``verification_receipt`` policy
        shape): a CLEAN HEAD tree (``git diff HEAD`` prints nothing) is
        the literal empty string ``""`` — never a hash of empty input and
        never omitted — so a policy bound to a clean tree encodes that
        expectation as ``"dirty_patch_hash": ""``. Only a NON-empty
        ``git diff HEAD`` is hashed, producing a 64-hex sha256 digest of
        the patch text. The two forms are exhaustive and mutually
        exclusive: this field is either exactly ``""`` or exactly 64
        lowercase hex characters, never anything else."""

        candidate_sha = _git(cwd, "rev-parse", "HEAD").strip()
        tree_hash = _git(cwd, "rev-parse", "HEAD^{tree}").strip()
        diff_output = _git(cwd, "diff", "HEAD")
        dirty_patch_hash = (
            ""
            if diff_output == ""
            else hashlib.sha256(diff_output.encode("utf-8")).hexdigest()
        )
        return {
            "gate_id": gate_id,
            "command": _normalize_command(command),
            "tree_hash": tree_hash,
            "candidate_sha": candidate_sha,
            "dirty_patch_hash": dirty_patch_hash,
            "dependency_hash": _dependency_hash(cwd),
            "runner_fingerprint": _runner_fingerprint(),
        }

    def _refuse_narrowed_collection(
        self, gate_id: str, env: Mapping[str, str] | None
    ) -> None:
        """For an authorized gate, refuse an environment that narrows what
        the command collects — otherwise the authorized command string
        alone would not establish that the full suite ran."""

        if gate_id not in AUTHORIZED_GATES:
            return
        effective = os.environ if env is None else env
        for name in _COLLECTION_ENV_VARS:
            value = effective.get(name, "")
            if name == "PYTEST_ADDOPTS" and value in _FULL_COLLECTION_ADDOPTS:
                continue
            if value:
                raise ValueError(
                    f"gate {gate_id!r} refuses to run under {name}={value!r}: "
                    "it can narrow what the authorized command collects"
                )

    def _sign(self, canonical: str) -> str:
        """hmac-sha256 over a canonical document, keyed by the secret only
        this runner's state directory holds."""

        return hmac.new(
            self._signing_key(), canonical.encode("utf-8"), hashlib.sha256
        ).hexdigest()

    # --- baseline evidence (INFRA-304 packet 2) ---------------------------

    def _baseline_context(
        self, cwd: Path, baseline: BaselineRun, context: Mapping[str, Any]
    ) -> dict[str, Any]:
        """The base identity and changed paths for a baseline-evidence
        run, MEASURED here before the command runs, so a bad declaration
        fails closed with nothing executed and nothing recorded.

        For a ``baseline`` role the base sha IS what the run executes on:
        this runner's own ``HEAD``. A caller may restate it, but a
        restatement that does not resolve to that same commit is refused
        rather than recorded. For a ``candidate`` role the declared base
        must resolve and must be an ancestor of the candidate commit, and
        the changed paths are ``git diff --name-only`` between them plus
        anything uncommitted -- never a caller-supplied list."""

        if baseline.role not in _BASELINE_ROLES:
            raise ValueError(
                f"baseline role must be one of {_BASELINE_ROLES}, "
                f"not {baseline.role!r}"
            )
        head = str(context["candidate_sha"])
        declared = baseline.base_sha.strip()
        if baseline.role == BASELINE_ROLE:
            base_sha = head
            if declared and self._resolve_commit(cwd, declared) != head:
                raise ValueError(
                    f"baseline evidence declares base {declared!r} but this "
                    f"run executes on {head}: refusing to record a baseline "
                    "for a commit it did not run on"
                )
            return {"base_sha": base_sha, "changed_paths": ()}

        if not declared:
            raise ValueError(
                "candidate baseline evidence requires the base sha it is "
                "compared against"
            )
        base_sha = self._resolve_commit(cwd, declared)
        if base_sha == head:
            raise ValueError(
                "candidate baseline evidence requires a base other than the "
                f"candidate commit itself ({head})"
            )
        if not _git_succeeds(cwd, "merge-base", "--is-ancestor", base_sha, head):
            raise ValueError(
                f"base {base_sha} is not an ancestor of candidate {head}: "
                "the comparison would not be against this candidate's base"
            )
        changed = set(
            _git(cwd, "diff", "--name-only", base_sha, head).split()
        ) | set(_git(cwd, "diff", "--name-only", "HEAD").split())
        return {"base_sha": base_sha, "changed_paths": tuple(sorted(changed))}

    @staticmethod
    def _resolve_commit(cwd: Path, revision: str) -> str:
        try:
            return _git(cwd, "rev-parse", f"{revision}^{{commit}}").strip()
        except subprocess.CalledProcessError as error:
            raise ValueError(
                f"base {revision!r} does not resolve to a commit in {cwd}"
            ) from error

    def _evidence_is_authentic(self, document: Mapping[str, Any]) -> bool:
        """An evidence document counts only when THIS runner signed it and
        the receipt it hangs off still attests. A hand-inserted event row
        fails here structurally: whoever wrote it never held the key."""

        stored = str(document.get("evidence_signature", ""))
        if not stored:
            return False
        unsigned = {
            key: value
            for key, value in document.items()
            if key != "evidence_signature"
        }
        expected = self._sign(json.dumps(unsigned, sort_keys=True))
        if not hmac.compare_digest(expected, stored):
            return False
        binding, _ = self._attested_binding(str(document.get("receipt_id", "")))
        return binding is not None

    def _evidence_rows(
        self, executor: Any, sql: str, parameters: tuple[Any, ...]
    ) -> list[dict[str, Any]]:
        rows = executor.execute(sql, parameters).fetchall()
        documents: list[dict[str, Any]] = []
        for row in rows:
            try:
                document = json.loads(str(row["payload_json"]))
            except json.JSONDecodeError:
                continue
            if isinstance(document, dict) and self._evidence_is_authentic(document):
                documents.append(document)
        return documents

    def _baseline_documents(
        self, executor: Any, *, base_sha: str, limit: int = _BASELINE_SCAN_LIMIT
    ) -> list[dict[str, Any]]:
        """The newest authentic BASELINE evidence documents recorded for
        one exact base sha, newest first. Bounded by ``limit``: a lookup
        never walks the event log."""

        return self._evidence_rows(
            executor,
            "SELECT payload_json FROM events "
            "WHERE event_type = ? AND aggregate_type = 'verification_receipt' "
            "AND json_extract(payload_json, '$.role') = ? "
            "AND json_extract(payload_json, '$.base_sha') = ? "
            "ORDER BY sequence DESC LIMIT ?",
            (_BASELINE_EVENT_TYPE, BASELINE_ROLE, base_sha, limit),
        )

    def _candidate_document(
        self, executor: Any, *, baseline_receipt_id: str, candidate_sha: str
    ) -> dict[str, Any] | None:
        """The authentic CANDIDATE evidence document for ONE exact
        candidate commit compared against ONE exact baseline receipt, or
        ``None``.

        INFRA-304 (Sol correction ce7bed08): ``candidate_sha`` is
        REQUIRED. Selecting the newest candidate by baseline receipt
        alone let two candidates sharing one base, command, selection and
        environment overwrite the meaning of a bounded read -- a
        replacement worker asking about candidate A could be handed
        candidate B's ``reusable`` (or its ``investigation_required``).
        Both halves of the identity are in the query, so a candidate that
        recorded nothing against this baseline resolves to nothing rather
        than to somebody else's comparison. Among documents for that same
        exact pair (the same candidate re-compared after its baseline was
        recorded later) the newest still wins: they describe the same
        candidate commit."""

        documents = self._evidence_rows(
            executor,
            "SELECT payload_json FROM events "
            "WHERE event_type = ? AND aggregate_type = 'verification_receipt' "
            "AND json_extract(payload_json, '$.role') = ? "
            "AND json_extract(payload_json, '$.baseline_receipt_id') = ? "
            "AND json_extract(payload_json, '$.candidate_sha') = ? "
            "ORDER BY sequence DESC LIMIT 1",
            (
                _BASELINE_EVENT_TYPE,
                CANDIDATE_ROLE,
                baseline_receipt_id,
                candidate_sha,
            ),
        )
        return documents[0] if documents else None

    def _compare_with_baseline(
        self,
        baseline_document: Mapping[str, Any],
        *,
        failures: Sequence[FailureSignature],
        counts: Mapping[str, int],
        changed_paths: Sequence[str],
        dependency_hash: str,
        runner_fingerprint: str,
        environment_fingerprint: str,
        dependencies: Mapping[str, Sequence[str]] | None,
    ) -> tuple[dict[str, Any], str, str, str]:
        """``(comparison, reuse, reason, detail)`` for one candidate run
        against its matching baseline.

        The rules are the contract's, applied in a fixed order so a
        refusal always names ONE reason: a changed environment first (it
        invalidates every other comparison -- the locked dependencies,
        the runner, and the subprocess execution environment alike), then
        a new failure the baseline does not carry, then a failure whose
        signature changed, then a candidate that touches the behavior a
        baseline failure exercises, then -- INFRA-304, Sol correction
        ce7bed08 -- a baseline failure whose relevance to this
        candidate's changed production paths cannot be proven at all.
        Only when none of them holds is the baseline reusable, and even
        then the output is evidence, never a skip list."""

        base_failures = {
            str(item.get("test_id", "")): str(item.get("message", ""))
            for item in baseline_document.get("failures", ())
        }
        base_signatures = [
            item
            for item in baseline_document.get("failures", ())
            if isinstance(item, Mapping)
        ]
        candidate_failures = {item.test_id: item.message for item in failures}
        shared = set(base_failures) & set(candidate_failures)
        new_failures = sorted(set(candidate_failures) - set(base_failures))
        resolved_failures = sorted(set(base_failures) - set(candidate_failures))
        changed_signatures = sorted(
            test_id
            for test_id in shared
            if candidate_failures[test_id] != base_failures[test_id]
        )
        unchanged_failures = sorted(shared - set(changed_signatures))
        touched, unproven = _behavior_link(
            changed_paths=changed_paths,
            failures=base_signatures,
            dependencies=dependencies,
        )
        comparison = {
            "baseline_receipt_id": str(baseline_document.get("receipt_id", "")),
            "baseline_counts": dict(baseline_document.get("counts", {})),
            "candidate_counts": dict(counts),
            "new_failures": new_failures,
            "resolved_failures": resolved_failures,
            "unchanged_failures": unchanged_failures,
            "changed_signatures": changed_signatures,
            "touched_paths": list(touched),
            # Which baseline failures the dependency/impact evidence
            # could say nothing about, and whether that evidence existed
            # at all -- so a refusal can be read back without re-deriving
            # it.
            "unproven_failures": list(unproven),
            "dependency_evidence": "absent" if dependencies is None else "present",
        }

        if dependency_hash != str(baseline_document.get("dependency_hash", "")):
            return (
                comparison,
                REUSE_INVESTIGATION_REQUIRED,
                REASON_CHANGED_ENVIRONMENT,
                "dependency_hash differs from the baseline's",
            )
        if runner_fingerprint != str(
            baseline_document.get("runner_fingerprint", "")
        ):
            return (
                comparison,
                REUSE_INVESTIGATION_REQUIRED,
                REASON_CHANGED_ENVIRONMENT,
                "runner_fingerprint differs from the baseline's",
            )
        if environment_fingerprint != str(
            baseline_document.get("environment_fingerprint", "")
        ):
            return (
                comparison,
                REUSE_INVESTIGATION_REQUIRED,
                REASON_CHANGED_ENVIRONMENT,
                "environment_fingerprint differs from the baseline's: the "
                "subprocess ran under different execution environment values",
            )
        if new_failures:
            return (
                comparison,
                REUSE_INVESTIGATION_REQUIRED,
                REASON_NEW_FAILURE,
                f"the baseline does not carry {new_failures[0]}",
            )
        if changed_signatures:
            return (
                comparison,
                REUSE_INVESTIGATION_REQUIRED,
                REASON_CHANGED_SIGNATURE,
                f"{changed_signatures[0]} fails with a different signature",
            )
        if touched:
            return (
                comparison,
                REUSE_INVESTIGATION_REQUIRED,
                REASON_TOUCHED_BEHAVIOR,
                f"the candidate changes {touched[0]}, which a baseline "
                "failure exercises",
            )
        if unproven:
            return (
                comparison,
                REUSE_INVESTIGATION_REQUIRED,
                REASON_RELEVANCE_UNPROVEN,
                "no dependency evidence links the baseline failure "
                f"{unproven[0]} to this candidate's changed paths, so its "
                "relevance is unproven rather than disproven",
            )
        return comparison, REUSE_REUSABLE, "", ""

    def _record_baseline_evidence(
        self,
        connection: Any,
        *,
        cwd: Path,
        receipt_id: str,
        gate_id: str,
        context: Mapping[str, Any],
        baseline: BaselineRun,
        baseline_context: Mapping[str, Any],
        exit_code: int,
        output: str,
        environment_fingerprint: str,
    ) -> None:
        """Persist this run's baseline evidence on its own receipt, in the
        SAME transaction that recorded the receipt.

        The document is appended as one event on the receipt aggregate and
        is deduplicated by its own signature: an identical rerun (which
        resolves to the identical content-addressed receipt) records
        nothing new and does not advance the durable repair watermark,
        exactly as the receipt's own ``recorded`` event does not. A
        candidate whose comparison genuinely CHANGES -- because its
        matching baseline was recorded later -- writes a new document, and
        the newest one wins on read."""

        failures, executed = _parse_summary(output)
        counts = _parse_raw_counts(output)
        selection = _normalize_selection(baseline.selection)
        base_sha = str(baseline_context["base_sha"])
        changed_paths = tuple(baseline_context["changed_paths"])

        comparison: dict[str, Any] | None = None
        baseline_receipt_id = ""
        reuse = REUSE_EVIDENCE_ONLY
        reason = ""
        detail = ""
        if baseline.role == CANDIDATE_ROLE:
            matches = [
                document
                for document in self._baseline_documents(
                    connection, base_sha=base_sha
                )
                if _normalize_command(str(document.get("command", "")))
                == str(context["command"])
                and tuple(document.get("selection", ())) == selection
            ]
            if not matches:
                reuse = REUSE_INVESTIGATION_REQUIRED
                reason = REASON_NO_MATCHING_BASELINE
                detail = (
                    f"no baseline evidence for base {base_sha} under this "
                    "command and selection"
                )
            else:
                matched = matches[0]
                baseline_receipt_id = str(matched.get("receipt_id", ""))
                comparison, reuse, reason, detail = self._compare_with_baseline(
                    matched,
                    failures=failures,
                    counts=counts,
                    changed_paths=changed_paths,
                    dependency_hash=str(context["dependency_hash"]),
                    runner_fingerprint=str(context["runner_fingerprint"]),
                    environment_fingerprint=environment_fingerprint,
                    dependencies=self._impact_evidence(cwd),
                )

        document: dict[str, Any] = {
            "schema": _BASELINE_EVIDENCE_SCHEMA,
            "receipt_id": receipt_id,
            "role": baseline.role,
            "base_sha": base_sha,
            "candidate_sha": str(context["candidate_sha"]),
            "gate_id": gate_id,
            "command": str(context["command"]),
            "selection": list(selection),
            "dependency_hash": str(context["dependency_hash"]),
            "runner_fingerprint": str(context["runner_fingerprint"]),
            "environment_fingerprint": environment_fingerprint,
            "exit_code": exit_code,
            "counts": counts,
            "failures": [signature.as_dict() for signature in failures],
            "executed": list(executed),
            "changed_paths": list(changed_paths),
            "baseline_receipt_id": baseline_receipt_id,
            "comparison": comparison,
            "reuse": reuse,
            "reason": reason,
            "detail": detail,
        }
        signature = self._sign(json.dumps(document, sort_keys=True))
        existing = connection.execute(
            "SELECT payload_json FROM events "
            "WHERE aggregate_type = 'verification_receipt' AND aggregate_id = ? "
            "AND event_type = ? ORDER BY sequence DESC LIMIT ?",
            (receipt_id, _BASELINE_EVENT_TYPE, _BASELINE_SCAN_LIMIT),
        ).fetchall()
        for row in existing:
            try:
                stored = json.loads(str(row["payload_json"]))
            except json.JSONDecodeError:
                continue
            if str(stored.get("evidence_signature", "")) == signature:
                return
        document["evidence_signature"] = signature
        self._events.append(
            connection,
            EventInput(
                event_type=_BASELINE_EVENT_TYPE,
                aggregate_type="verification_receipt",
                aggregate_id=receipt_id,
                payload=document,
            ),
        )

    def baseline_evidence(self, receipt_id: str) -> BaselineEvidence | None:
        """The newest authentic evidence document recorded on one
        receipt, or ``None`` when that receipt carries none."""

        documents = self._evidence_rows(
            self._database,
            "SELECT payload_json FROM events "
            "WHERE aggregate_type = 'verification_receipt' AND aggregate_id = ? "
            "AND event_type = ? ORDER BY sequence DESC LIMIT 1",
            (receipt_id, _BASELINE_EVENT_TYPE),
        )
        if not documents:
            return None
        return BaselineEvidence.from_payload(documents[0])

    def baseline_lookup(
        self,
        *,
        base_sha: str,
        command: str,
        selection: Sequence[str] | None = None,
        cwd: Path | None = None,
        candidate_sha: str | None = None,
        dependency_hash: str | None = None,
        runner_fingerprint: str | None = None,
        env: Mapping[str, str] | None = None,
        case: str | None = None,
    ) -> dict[str, Any]:
        """The bounded read a REPLACEMENT worker performs: resolve the
        baseline evidence recorded for this exact base, command and test
        selection under this exact dependency/runner environment, and --
        when ``candidate_sha`` names one -- that ONE candidate's stored
        comparison.

        Every one of base sha, command, test selection, dependency hash
        and runner fingerprint must match exactly. A mismatch on ANY of
        them returns ``no_matching_baseline`` naming the field that
        differed -- never a nearest-neighbour baseline.

        ``candidate_sha`` (INFRA-304, Sol correction ce7bed08) is what
        binds the comparison half of the answer to a candidate identity.
        WITHOUT it this returns the baseline evidence alone -- raw
        counts and failure signatures, no comparison and no reuse verdict
        -- because "the newest candidate recorded against this baseline"
        is not an answer about the candidate under review. WITH it, only
        that exact candidate's own stored comparison is returned, and a
        candidate that recorded none resolves to no comparison at all
        (investigated, never another candidate's verdict).

        The relevant subprocess EXECUTION environment is compared too: a
        baseline measured under different PYTHONPATH / PYTHONHASHSEED /
        HERMES_* / PYTEST_* values, or a different interpreter, describes
        a different run, so it refuses reuse as ``changed_environment``
        rather than answering from it. ``env`` is the environment those
        values are read from (this process's own when omitted) -- the
        values themselves, never a caller's label for them.

        ``case`` asks about one specific test id: it answers ``unknown``
        unless that case was actually executed in the baseline run, which
        is why this output is evidence and never a skip or xfail list."""

        base = base_sha.strip()
        if cwd is not None and not re.fullmatch(r"[0-9a-f]{40}", base):
            base = self._resolve_commit(cwd, base)
        candidate = None if candidate_sha is None else candidate_sha.strip()
        if (
            candidate
            and cwd is not None
            and not re.fullmatch(r"[0-9a-f]{40}", candidate)
        ):
            candidate = self._resolve_commit(cwd, candidate)
        wanted_command = _normalize_command(command)
        wanted_selection = _normalize_selection(selection)
        if dependency_hash is None:
            if cwd is None:
                raise ValueError(
                    "baseline_lookup needs either cwd or an explicit "
                    "dependency_hash to compare the environment"
                )
            dependency_hash = _dependency_hash(cwd)
        if runner_fingerprint is None:
            runner_fingerprint = _runner_fingerprint()
        environment_fingerprint = _environment_fingerprint(env)

        query = {
            "base_sha": base,
            "command": wanted_command,
            "selection": list(wanted_selection),
            "dependency_hash": dependency_hash,
            "runner_fingerprint": runner_fingerprint,
            "environment_fingerprint": environment_fingerprint,
            "candidate_sha": candidate or "",
        }
        documents = self._baseline_documents(self._database, base_sha=base)
        if not documents:
            return self._no_matching_baseline(query, "base_sha", base, None)

        stages: tuple[tuple[str, Callable[[Mapping[str, Any]], Any], Any], ...] = (
            (
                "command",
                lambda document: _normalize_command(str(document.get("command", ""))),
                wanted_command,
            ),
            (
                "selection",
                lambda document: tuple(document.get("selection", ())),
                wanted_selection,
            ),
            (
                "dependency_hash",
                lambda document: str(document.get("dependency_hash", "")),
                dependency_hash,
            ),
            (
                "runner_fingerprint",
                lambda document: str(document.get("runner_fingerprint", "")),
                runner_fingerprint,
            ),
        )
        for name, reader, wanted in stages:
            narrowed = [
                document for document in documents if reader(document) == wanted
            ]
            if not narrowed:
                found = reader(documents[0])
                return self._no_matching_baseline(
                    query,
                    name,
                    wanted,
                    list(found) if isinstance(found, tuple) else found,
                )
            documents = narrowed

        matched = documents[0]
        baseline_block = {
            "receipt_id": str(matched.get("receipt_id", "")),
            "base_sha": str(matched.get("base_sha", "")),
            "gate_id": str(matched.get("gate_id", "")),
            "exit_code": int(matched.get("exit_code", 0)),
            "counts": dict(matched.get("counts", {})),
            "failures": list(matched.get("failures", ())),
            "executed": list(matched.get("executed", ())),
        }

        # Rule 1 of the contract's invalidation order, applied to the
        # read as well as to the recording: a baseline measured under a
        # different execution environment is evidence about a different
        # run. It is reported (it exists) but never reused, and no
        # comparison is answered from it.
        if environment_fingerprint != str(
            matched.get("environment_fingerprint", "")
        ):
            environment_result: dict[str, Any] = {
                "status": "baseline_match",
                "query": query,
                "reuse": REUSE_INVESTIGATION_REQUIRED,
                "reason": REASON_CHANGED_ENVIRONMENT,
                "detail": (
                    "environment_fingerprint differs from the baseline's: it "
                    "was measured under different execution environment values"
                ),
                "mismatch_field": "environment_fingerprint",
                "baseline": baseline_block,
                "candidate": None,
            }
            if case is not None:
                environment_result["case"] = self._case_status(
                    case.strip(),
                    matched,
                    None,
                    REUSE_INVESTIGATION_REQUIRED,
                    REASON_CHANGED_ENVIRONMENT,
                )
            return environment_result

        candidate_document = (
            None
            if not candidate
            else self._candidate_document(
                self._database,
                baseline_receipt_id=str(matched.get("receipt_id", "")),
                candidate_sha=candidate,
            )
        )
        if not candidate:
            # No candidate named: baseline evidence only. Reporting some
            # other candidate's verdict here is exactly the confusion
            # this read must not create.
            reuse = REUSE_EVIDENCE_ONLY
            reason = REASON_NO_CANDIDATE_COMPARISON
            detail = (
                "baseline evidence only: name the candidate sha under review "
                "to resolve its comparison"
            )
        elif candidate_document is None:
            reuse = REUSE_INVESTIGATION_REQUIRED
            reason = REASON_NO_CANDIDATE_COMPARISON
            detail = (
                f"no comparison is recorded for candidate {candidate} against "
                "this baseline"
            )
        else:
            reuse = str(candidate_document.get("reuse", ""))
            reason = str(candidate_document.get("reason", ""))
            detail = str(candidate_document.get("detail", ""))

        result: dict[str, Any] = {
            "status": "baseline_match",
            "query": query,
            "reuse": reuse,
            "reason": reason,
            "detail": detail,
            "baseline": baseline_block,
            "candidate": None
            if candidate_document is None
            else {
                "receipt_id": str(candidate_document.get("receipt_id", "")),
                "candidate_sha": str(candidate_document.get("candidate_sha", "")),
                "exit_code": int(candidate_document.get("exit_code", 0)),
                "counts": dict(candidate_document.get("counts", {})),
                "failures": list(candidate_document.get("failures", ())),
                "changed_paths": list(candidate_document.get("changed_paths", ())),
                "comparison": candidate_document.get("comparison"),
            },
        }
        if case is not None:
            result["case"] = self._case_status(
                case.strip(), matched, candidate_document, reuse, reason
            )
        return result

    @staticmethod
    def _no_matching_baseline(
        query: Mapping[str, Any], field_name: str, expected: Any, found: Any
    ) -> dict[str, Any]:
        return {
            "status": "no_matching_baseline",
            "query": dict(query),
            "reuse": REUSE_INVESTIGATION_REQUIRED,
            "reason": REASON_NO_MATCHING_BASELINE,
            "detail": f"{field_name} does not match any recorded baseline",
            "mismatch_field": field_name,
            "expected": expected,
            "found": found,
            "baseline": None,
            "candidate": None,
        }

    @staticmethod
    def _case_status(
        case: str,
        baseline_document: Mapping[str, Any],
        candidate_document: Mapping[str, Any] | None,
        reuse: str,
        reason: str,
    ) -> dict[str, Any]:
        """One queried case's status against the matched baseline.

        A case the baseline never executed is ``unknown`` -- never
        ``passing`` and never ``pre_existing_failure``. A baseline failure
        only reads as pre-existing while the whole comparison is
        reusable; the moment reuse is refused it reads as
        ``investigation_required`` too, carrying the SAME named reason
        the whole lookup refused with."""

        if candidate_document is not None:
            comparison = candidate_document.get("comparison") or {}
            if case in set(comparison.get("new_failures", ())):
                return {
                    "test_id": case,
                    "status": REUSE_INVESTIGATION_REQUIRED,
                    "reason": REASON_NEW_FAILURE,
                }
        if case not in set(baseline_document.get("executed", ())):
            return {
                "test_id": case,
                "status": CASE_UNKNOWN,
                "reason": "the baseline never executed this case",
            }
        failing = {
            str(item.get("test_id", ""))
            for item in baseline_document.get("failures", ())
        }
        if case not in failing:
            return {"test_id": case, "status": CASE_PASSING, "reason": ""}
        if reuse != REUSE_REUSABLE:
            return {
                "test_id": case,
                "status": REUSE_INVESTIGATION_REQUIRED,
                "reason": reason,
            }
        return {"test_id": case, "status": CASE_PRE_EXISTING_FAILURE, "reason": ""}

    def run_verified(
        self,
        cwd: Path,
        *,
        gate_id: str,
        command: str,
        timeout: float = 1800,
        env: Mapping[str, str] | None = None,
        baseline: BaselineRun | None = None,
    ) -> VerificationReceipt:
        """Execute ``command`` under ``cwd`` and record a signed,
        content-addressed receipt. Reruning the identical command against
        an unchanged tree yields the identical receipt (same
        ``receipt_id``) rather than a new row.

        For a gate id listed in ``AUTHORIZED_GATES``, ``command`` MUST
        normalize to exactly the authorized command for that gate — a
        caller cannot mint an acceptable receipt for, e.g., the
        mandatory candidate gate by substituting any other successful
        command. This check runs before anything is executed and
        before any receipt is recorded; an unauthorized command fails
        closed with ``ValueError`` and leaves no trace.

        ``env``, when given, is the exact environment the subprocess
        runs under (the default, ``None``, inherits this process's).
        The command string is unchanged and is what the receipt binds;
        for an authorized gate the environment — inherited or explicit
        — may not narrow what pytest collects, or this refuses before
        running anything, exactly as an unauthorized command does.

        In the SAME transaction that records the receipt, this also
        reconciles (INFRA-339, ``graph_lifecycle.reconcile_in``) any
        roadmap ``verification_receipt`` binding naming this exact
        gate_id and tree_hash: a bound node completes atomically with the
        receipt, so its successors release without waiting for a later
        repair tick. Restricted to those exact bindings, never a full
        walk; the exact match against a binding's whole attested tuple
        happens inside ``reconcile_in`` itself, which is handed THIS
        instance's own ``validate_attested`` as its ``receipt_validator``
        — the same runner that just signed the receipt also proves it, in
        one transaction, without rebuilding a second ``Verifier``. A
        failure during reconciliation rolls back the receipt and its
        event together — never swallowed.

        A ``verification_receipt.recorded`` event is appended ONLY when
        this call's ``INSERT OR IGNORE`` actually inserted a new receipt
        row (INFRA-339 packet 4): the receipt id is content-addressed, so
        an identical rerun against an unchanged tree/context resolves to
        the SAME id and is silently ignored by the insert — appending a
        second event for it would let a mere replay masquerade as fresh
        evidence and advance the durable repair watermark for nothing.
        On such a duplicate, the ORIGINAL event for this receipt_id (found
        by aggregate_id) is reused as reconciliation's trigger/observation
        context instead; nothing new is journaled, and — because
        ``EventStore.append`` is what advances
        ``work_graph_repair.event_watermark`` — the watermark does not
        move either.

        ``baseline`` (INFRA-304 packet 2, Sol correction f522683d), when
        given, additionally records this run as reusable baseline
        evidence ON THIS RECEIPT: the exact base sha the run executed on,
        the command and test selection, the dependency/runner
        fingerprints the receipt already binds, each failure's signature
        (test id plus assertion/error text), the raw counts, and — for a
        ``candidate`` role — the candidate identity plus the comparison
        against its matching baseline (new, resolved and unchanged
        failures) computed from the stored signatures. The document also
        records this run's ``environment_fingerprint`` (INFRA-304, Sol
        correction ce7bed08): the resolved interpreter plus the exact
        PYTHONPATH / PYTHONHASHSEED / HERMES_* / PYTEST_* values the
        subprocess actually ran under — ``env`` when given, this
        process's own otherwise — so an identical command measured under
        a different execution environment is never reusable as though it
        were the same measurement. It is evidence, not a skip or xfail
        list: nothing here ever emits a deselection."""

        authorized_command = AUTHORIZED_GATES.get(gate_id)
        if authorized_command is not None and _normalize_command(
            command
        ) != _normalize_command(authorized_command):
            raise ValueError(
                f"gate {gate_id!r} is authorized only for the command "
                f"{_normalize_command(authorized_command)!r}; refusing to "
                f"run or record a receipt for {command!r}"
            )
        self._refuse_narrowed_collection(gate_id, env)

        context = self._context(cwd, gate_id, command)
        # INFRA-304 packet 2: resolved BEFORE anything is executed, so a
        # base that does not resolve, does not match the tree the run is
        # about to execute on, or is not an ancestor of this candidate
        # fails closed with no run and no receipt -- exactly as an
        # unauthorized command does.
        baseline_context = (
            None
            if baseline is None
            else self._baseline_context(cwd, baseline, context)
        )
        argv = shlex.split(command)
        started = time.monotonic()
        try:
            completed = self._run(
                argv,
                cwd=str(cwd),
                capture_output=True,
                text=True,
                timeout=timeout,
                check=False,
                **({} if env is None else {"env": dict(env)}),
            )
            exit_code = int(completed.returncode)
            combined_output = (completed.stdout or "") + (completed.stderr or "")
        except subprocess.TimeoutExpired as expired:
            exit_code = -1
            stdout = expired.stdout or ""
            stderr = expired.stderr or ""
            if isinstance(stdout, bytes):
                stdout = stdout.decode("utf-8", errors="replace")
            if isinstance(stderr, bytes):
                stderr = stderr.decode("utf-8", errors="replace")
            combined_output = stdout + stderr
        duration_seconds = time.monotonic() - started

        test_counts = _parse_test_counts(combined_output)
        output_hash = hashlib.sha256(combined_output.encode("utf-8")).hexdigest()

        binding = {
            "schema_version": RUNNER_VERSION,
            "gate_id": context["gate_id"],
            "command": context["command"],
            "gate_spec": _gate_spec(gate_id),
            "tree_hash": context["tree_hash"],
            "candidate_sha": context["candidate_sha"],
            "dirty_patch_hash": context["dirty_patch_hash"],
            "dependency_hash": context["dependency_hash"],
            "runner_fingerprint": context["runner_fingerprint"],
            "exit_code": exit_code,
            "test_counts": test_counts,
            "output_hash": output_hash,
        }
        canonical = json.dumps(binding, sort_keys=True)
        receipt_id = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
        signature = hmac.new(
            self._signing_key(), canonical.encode("utf-8"), hashlib.sha256
        ).hexdigest()
        stamp = self._now().isoformat()

        with self._database.transaction() as connection:
            cursor = connection.execute(
                "INSERT OR IGNORE INTO verification_receipts("
                "receipt_id, schema_version, gate_id, command, tree_hash, "
                "candidate_sha, dirty_patch_hash, dependency_hash, "
                "runner_fingerprint, exit_code, test_counts, "
                "duration_seconds, output_hash, signature, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    receipt_id,
                    binding["schema_version"],
                    binding["gate_id"],
                    binding["command"],
                    binding["tree_hash"],
                    binding["candidate_sha"],
                    binding["dirty_patch_hash"],
                    binding["dependency_hash"],
                    binding["runner_fingerprint"],
                    binding["exit_code"],
                    json.dumps(test_counts, sort_keys=True),
                    duration_seconds,
                    binding["output_hash"],
                    signature,
                    stamp,
                ),
            )
            if cursor.rowcount == 1:
                # A genuinely new receipt: mint its one recorded event.
                record = self._events.append(
                    connection,
                    EventInput(
                        event_type="verification_receipt.recorded",
                        aggregate_type="verification_receipt",
                        aggregate_id=receipt_id,
                        payload={
                            "receipt_id": receipt_id,
                            "gate_id": gate_id,
                            "exit_code": exit_code,
                            "tree_hash": context["tree_hash"],
                            "candidate_sha": context["candidate_sha"],
                        },
                    ),
                )
                trigger_sequence = record.sequence
            else:
                # INFRA-339 packet 4: the INSERT was ignored -- this exact
                # content-addressed receipt already exists. Minting a
                # second ``verification_receipt.recorded`` event here
                # would let a mere replay look like fresh evidence (and
                # advance the durable repair watermark for nothing); the
                # ORIGINAL event for this receipt_id is reused as the
                # reconciliation trigger instead, and nothing new is
                # appended.
                existing_event = connection.execute(
                    "SELECT sequence FROM events WHERE "
                    "aggregate_type='verification_receipt' AND aggregate_id=? "
                    "AND event_type='verification_receipt.recorded' "
                    "ORDER BY sequence DESC LIMIT 1",
                    (receipt_id,),
                ).fetchone()
                trigger_sequence = (
                    int(existing_event["sequence"])
                    if existing_event is not None
                    else None
                )
            if baseline is not None and baseline_context is not None:
                # INFRA-304 packet 2: the baseline/candidate evidence for
                # this run is persisted on THIS receipt, in THIS
                # transaction -- one artifact path, no second store. It is
                # deduplicated by its own signature, so an identical rerun
                # journals nothing and the repair watermark stays put.
                self._record_baseline_evidence(
                    connection,
                    cwd=cwd,
                    receipt_id=receipt_id,
                    gate_id=gate_id,
                    context=context,
                    baseline=baseline,
                    baseline_context=baseline_context,
                    exit_code=exit_code,
                    output=combined_output,
                    # The EXACT environment this run's subprocess ran
                    # under -- ``env`` when the caller supplied one, this
                    # process's own otherwise, which is what the
                    # subprocess then inherited.
                    environment_fingerprint=_environment_fingerprint(env),
                )
            # INFRA-339: a roadmap verification node completes on this
            # EXACT receipt, in the SAME transaction that records it, so
            # its successors release atomically with the receipt rather
            # than waiting for a later, separate repair tick. Restricted
            # to bindings naming this gate_id/tree_hash (never a full
            # walk); an unrelated or already-done binding is untouched.
            # A failure here rolls back the receipt and its event
            # together -- it is never swallowed. ``receipt_validator`` is
            # THIS instance's own ``validate_attested``, so the receipt
            # just (or previously) signed here is proven by the same
            # runner that signed it, never by rebuilding another Verifier.
            from hermes_orchestrator import graph_lifecycle

            graph_lifecycle.reconcile_in(
                connection,
                verification=(gate_id, context["tree_hash"]),
                observed_watermark=None,
                trigger_sequence=trigger_sequence,
                receipt_validator=lambda rid, gid: self.validate_attested(
                    rid, gate_id=gid
                )[0],
                now=self._now(),
            )
        return self.get(receipt_id)

    def _attested_binding(self, receipt_id: str) -> tuple[dict[str, Any] | None, str]:
        """The stored binding document for ``receipt_id`` once — and only
        once — this runner's own signature over it has been recomputed
        and matched, and the stored command is still the authorized one
        for its gate. A hand-inserted or tampered row fails here
        structurally: it was never signed by this runner's key. Nothing
        about freshness against any working tree is checked; callers add
        whatever applicability they require."""

        row = self._database.execute(
            "SELECT * FROM verification_receipts WHERE receipt_id = ?",
            (receipt_id,),
        ).fetchone()
        if row is None:
            return None, "unknown receipt"

        stored_test_counts = json.loads(str(row["test_counts"]))
        stored_gate_id = str(row["gate_id"])
        stored_binding = {
            "schema_version": int(row["schema_version"]),
            "gate_id": stored_gate_id,
            "command": str(row["command"]),
            "gate_spec": _gate_spec(stored_gate_id),
            "tree_hash": str(row["tree_hash"]),
            "candidate_sha": str(row["candidate_sha"]),
            "dirty_patch_hash": str(row["dirty_patch_hash"]),
            "dependency_hash": str(row["dependency_hash"]),
            "runner_fingerprint": str(row["runner_fingerprint"]),
            "exit_code": int(row["exit_code"]),
            "test_counts": stored_test_counts,
            "output_hash": str(row["output_hash"]),
        }
        canonical = json.dumps(stored_binding, sort_keys=True)
        expected_signature = hmac.new(
            self._signing_key(), canonical.encode("utf-8"), hashlib.sha256
        ).hexdigest()
        if not hmac.compare_digest(expected_signature, str(row["signature"])):
            return None, "signature invalid"

        # Defense in depth on top of the signature recomputation above:
        # for an authorized gate id, the STORED command must still
        # normalize to the CURRENT authorized command. In practice a
        # changed AUTHORIZED_GATES entry already changes ``gate_spec``
        # and so fails the signature check first, but this check stands
        # on its own regardless of how the signature check is reached.
        authorized_command = AUTHORIZED_GATES.get(stored_gate_id)
        if authorized_command is not None and _normalize_command(
            stored_binding["command"]
        ) != _normalize_command(authorized_command):
            return None, "stale: command not authorized"
        return stored_binding, "attested"

    def validate_attested(self, receipt_id: str, *, gate_id: str) -> tuple[bool, str]:
        """Prove that this runner itself recorded a GREEN run of
        ``gate_id`` under that gate's authorized command — without
        asserting where or when.

        This is the integrity half of ``validate``, split out for
        callers that must bind a receipt to some state OTHER than the
        current working tree (e.g. the ancestor commit a test-selection
        baseline was seeded from). It never widens what a receipt
        proves: the caller still has to establish applicability itself,
        and a receipt that fails here can never be trusted by anyone."""

        binding, reason = self._attested_binding(receipt_id)
        if binding is None:
            return False, reason
        if binding["gate_id"] != gate_id:
            return False, "gate mismatch"
        if binding["exit_code"] != 0:
            return False, "receipt records a failing run"
        return True, "attested"

    def validate(
        self, receipt_id: str, *, cwd: Path, gate_id: str, command: str
    ) -> tuple[bool, str]:
        """Check a receipt's signature and freshness against the CURRENT,
        runner-measured state of ``cwd``. A hand-inserted or tampered row
        fails signature verification structurally — it was never signed
        by this runner's key."""

        stored_binding, reason = self._attested_binding(receipt_id)
        if stored_binding is None:
            return False, reason

        context = self._context(cwd, gate_id, command)
        if (
            context["tree_hash"] != stored_binding["tree_hash"]
            or context["dirty_patch_hash"] != stored_binding["dirty_patch_hash"]
        ):
            return False, "stale: tree changed"
        if context["candidate_sha"] != stored_binding["candidate_sha"]:
            # INFRA-339 packet 3: an identical tree can be reached from two
            # different candidate commits (an empty commit, say) -- this
            # receipt was measured under a DIFFERENT candidate than the one
            # currently checked out at ``cwd``, even though the tree itself
            # still matches.
            return False, "stale: candidate changed"
        if context["dependency_hash"] != stored_binding["dependency_hash"]:
            return False, "stale: dependencies changed"
        if context["command"] != stored_binding["command"]:
            return False, "stale: command changed"
        if context["runner_fingerprint"] != stored_binding["runner_fingerprint"]:
            return False, "stale: runner or environment changed"
        if stored_binding["exit_code"] != 0:
            return False, "receipt records a failing run"
        return True, "fresh"

    def find_fresh(
        self, cwd: Path, *, gate_id: str, command: str
    ) -> VerificationReceipt | None:
        """The newest receipt for ``gate_id`` at the current tree that
        still validates fresh, or ``None``."""

        context = self._context(cwd, gate_id, command)
        rows = self._database.execute(
            "SELECT receipt_id FROM verification_receipts "
            "WHERE gate_id = ? AND tree_hash = ? "
            "ORDER BY created_at DESC, rowid DESC",
            (gate_id, context["tree_hash"]),
        ).fetchall()
        for row in rows:
            receipt_id = str(row["receipt_id"])
            is_fresh, _ = self.validate(
                receipt_id, cwd=cwd, gate_id=gate_id, command=command
            )
            if is_fresh:
                return self.get(receipt_id)
        return None

    def _measured_bindings(self, cwd: Path) -> dict[str, str]:
        """Tree/dependency/runner facts measured BY THIS RUNNER, right
        now, independent of any particular gate command — the subset
        ``validate_for_tree`` needs to prove a green run happened on
        exactly this tree."""

        tree_hash = _git(cwd, "rev-parse", "HEAD^{tree}").strip()
        diff_output = _git(cwd, "diff", "HEAD")
        dirty_patch_hash = (
            ""
            if diff_output == ""
            else hashlib.sha256(diff_output.encode("utf-8")).hexdigest()
        )
        return {
            "tree_hash": tree_hash,
            "dirty_patch_hash": dirty_patch_hash,
            "dependency_hash": _dependency_hash(cwd),
            "runner_fingerprint": _runner_fingerprint(),
        }

    def validate_for_tree(
        self, receipt_id: str, *, cwd: Path, gate_id: str
    ) -> tuple[bool, str]:
        """Prove that SOME green attested run of ``gate_id`` happened on
        exactly the current tree — without asserting which command was
        invoked.

        This is the transition validator for the mandatory candidate
        gate: the gate's own command is bound INSIDE the attested
        receipt document and is reported to reviewers from there, so a
        caller here (Hermes, the candidate gate, or any agent through
        the ``verify-check`` CLI) does not need to know or restate the
        exact command to confirm the gate already ran green on this
        tree. Everything else — signature integrity, the tree/dirty-
        patch hash, the dependency hash, and the runner fingerprint —
        is still checked exactly as ``validate`` checks it; only the
        command comparison is dropped.
        """

        stored_binding, reason = self._attested_binding(receipt_id)
        if stored_binding is None:
            return False, reason

        if stored_binding["gate_id"] != gate_id:
            return False, "gate mismatch"

        measured = self._measured_bindings(cwd)
        if (
            measured["tree_hash"] != stored_binding["tree_hash"]
            or measured["dirty_patch_hash"] != stored_binding["dirty_patch_hash"]
        ):
            return False, "stale: tree changed"
        if measured["dependency_hash"] != stored_binding["dependency_hash"]:
            return False, "stale: dependencies changed"
        if measured["runner_fingerprint"] != stored_binding["runner_fingerprint"]:
            return False, "stale: runner or environment changed"
        if stored_binding["exit_code"] != 0:
            return False, "receipt records a failing run"
        return True, "fresh"

    def receipt_ids_for_gate(self, gate_id: str) -> tuple[str, ...]:
        """Every receipt id recorded for ``gate_id``, newest first."""

        rows = self._database.execute(
            "SELECT receipt_id FROM verification_receipts "
            "WHERE gate_id = ? ORDER BY created_at DESC, rowid DESC",
            (gate_id,),
        ).fetchall()
        return tuple(str(row["receipt_id"]) for row in rows)

    def get(self, receipt_id: str) -> VerificationReceipt:
        row = self._database.execute(
            "SELECT * FROM verification_receipts WHERE receipt_id = ?",
            (receipt_id,),
        ).fetchone()
        if row is None:
            raise KeyError(receipt_id)
        return VerificationReceipt(
            receipt_id=str(row["receipt_id"]),
            schema_version=int(row["schema_version"]),
            gate_id=str(row["gate_id"]),
            command=str(row["command"]),
            tree_hash=str(row["tree_hash"]),
            candidate_sha=str(row["candidate_sha"]),
            dirty_patch_hash=str(row["dirty_patch_hash"]),
            dependency_hash=str(row["dependency_hash"]),
            runner_fingerprint=str(row["runner_fingerprint"]),
            exit_code=int(row["exit_code"]),
            test_counts=dict(json.loads(str(row["test_counts"]))),
            duration_seconds=float(row["duration_seconds"]),
            output_hash=str(row["output_hash"]),
            signature=str(row["signature"]),
            created_at=str(row["created_at"]),
        )
