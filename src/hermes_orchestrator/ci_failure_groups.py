"""Group one merge's CI failures by a deterministic root-cause signature.

INFRA-384 S1. A merged candidate can fail more than one CI check at once:
two authorities (CircleCI and GitHub Actions), or several jobs inside one
authority. This pure module turns every failing check the reconciliation
collected for one exact merge sha into an ordered tuple of failure groups,
one per root-cause signature, so later slices can hand each independent
group to its own repair.

The signature is the Coordinator's rule: authority + job + failing test
module or error class. It is derived only from the evidence lines the CI
adapters already fetched (no log reads); when a line names neither a test
module nor an error class the signature falls back to authority + job.

Pure: no I/O, no clock, no randomness. The same input always yields the
same groups in the same order with the same ``group_key``.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from hermes_orchestrator.circleci import CiCheck, sanitize_text

#: ``circleci._pipeline_workflow_evidence``: ``pipeline <n> (<id>) workflow
#: <name> (<id>) <status>``; the pipeline prefix is optional in fixtures.
_WORKFLOW_LINE = re.compile(
    r"^(?:pipeline\s+\S+\s+(?:\([^)]*\)\s+)?)?workflow\s+(?P<name>\S.*?)"
    r"(?:\s+\([^)]*\))?\s+(?P<status>\S+)$"
)
#: ``circleci._job_evidence``: ``job <name> [(<number>)] <status>``.
_JOB_LINE = re.compile(
    r"^job\s+(?P<name>\S.*?)(?:\s+\((?:\d+|unknown)\))?\s+(?P<status>\S+)$"
)
#: ``github.GitHubActionsStatusAdapter``: ``check <name> run <id> <url>
#: <conclusion>``.
_CHECK_LINE = re.compile(
    r"^check\s+(?P<name>\S.*)\s+run\s+\d+\s+\S+\s+(?P<status>\S+)$"
)
#: A GitHub Actions matrix leg's suffix, e.g. ``test (ubuntu, 3.12)``: the
#: legs of one matrix job share one root cause far more often than not.
_MATRIX_SUFFIX = re.compile(r"\s+\([^()]*\)$")
_TEST_MODULE = re.compile(r"(?<![\w/.-])((?:[\w.-]+/)*test_\w+\.py)\b")
_ERROR_CLASS = re.compile(r"\b([A-Z][A-Za-z0-9_]*(?:Error|Exception))\b")
#: A cancelled job never ran to a verdict (INFRA-446): it is context for a
#: failing workflow, never a root cause of its own.
_CANCELLED = frozenset({"canceled", "cancelled"})
_REQUIRED_TESTS_LIMIT = 5
_GROUP_KEY_LENGTH = 12
#: A run-specific token (a pipeline/run/job number, a uuid-shaped id, or a
#: url) inside a check's ``reason`` that must not vary the fallback
#: signature across otherwise-identical recurrences. CircleCI's
#: errored-pipeline reason embeds the pipeline number (``circleci.py``
#: ``check()``: ``"pipeline {number} errored before workflows ran"``), so
#: without normalising it every recurrence gets a fresh group_key and the
#: survive-once/cap rules (INFRA-384 S3) never fire.
_RUN_SPECIFIC_TOKEN = re.compile(
    r"https?://\S+"
    r"|[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
    r"|\d+"
)


@dataclass(frozen=True, slots=True)
class FailureSignature:
    """The deterministic root-cause identity of one CI failure."""

    authority: str
    job: str
    test_module: str | None = None
    error_class: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "authority": self.authority,
            "job": self.job,
            "test_module": self.test_module,
            "error_class": self.error_class,
        }

    @property
    def group_key(self) -> str:
        canonical = json.dumps(self.as_dict(), sort_keys=True, separators=(",", ":"))
        digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
        return digest[:_GROUP_KEY_LENGTH]


@dataclass(frozen=True, slots=True)
class FailureGroup:
    """Every failure of one merge that shares one signature."""

    signature: FailureSignature
    reason: str
    evidence: tuple[str, ...]
    reproduction: str
    required_tests: tuple[str, ...]

    @property
    def group_key(self) -> str:
        return self.signature.group_key


@dataclass(frozen=True, slots=True)
class _Unit:
    signature: FailureSignature
    reason: str
    lines: tuple[str, ...]


def required_tests_for(label: str, evidence: Sequence[str]) -> tuple[str, ...]:
    """The pre-INFRA-384 ``required_tests`` rule, shared with the packet."""

    return tuple(
        sanitize_text(f"{label}: {line}") for line in evidence[:_REQUIRED_TESTS_LIMIT]
    ) or (f"{label}: re-run the failed workflow to success",)


def check_job_name(name: str) -> str:
    """INFRA-550: the signature ``job`` a GitHub check run named ``name``
    produces -- the same sanitizing and matrix-suffix folding
    :func:`_units` applies to a ``check <name> run ...`` evidence line --
    so a newer head's check can be matched to a stored failure's."""

    clean = sanitize_text(name, 120)
    return _MATRIX_SUFFIX.sub("", clean) or clean


def _normalize_fallback_reason(reason: str) -> str:
    """Strip run-specific numbers/ids/urls from a check's ``reason`` so the
    same root cause produces the same fallback signature across merges."""

    return _RUN_SPECIFIC_TOKEN.sub("#", reason)


def failure_signature(authority: str, job: str, line: str) -> FailureSignature:
    """The signature of one failing job/check named by ``line``."""

    module = _TEST_MODULE.search(line)
    error = _ERROR_CLASS.search(line)
    return FailureSignature(
        authority=authority,
        job=job,
        test_module=module.group(1) if module else None,
        error_class=error.group(1) if error else None,
    )


def _units(authority: str, check: CiCheck) -> tuple[_Unit, ...]:
    """Split one failing check's evidence into its failing jobs/checks."""

    units: list[_Unit] = []
    workflow_line: str | None = None
    workflow_name: str | None = None
    workflow_has_unit = False

    def close_workflow() -> None:
        # A failed workflow whose evidence names no failing job ("job
        # details unavailable", or only cancelled jobs) is itself the unit.
        if workflow_line is not None and not workflow_has_unit:
            units.append(
                _Unit(
                    failure_signature(authority, workflow_name or "", workflow_line),
                    workflow_line,
                    (workflow_line,),
                )
            )

    for line in check.evidence:
        workflow = _WORKFLOW_LINE.match(line)
        if workflow is not None:
            close_workflow()
            workflow_line = line
            workflow_name = workflow.group("name")
            workflow_has_unit = False
            continue
        job = _JOB_LINE.match(line)
        if job is not None:
            if job.group("status") in _CANCELLED:
                continue
            context = (workflow_line,) if workflow_line is not None else ()
            units.append(
                _Unit(
                    failure_signature(authority, job.group("name"), line),
                    line,
                    (*context, line),
                )
            )
            workflow_has_unit = True
            continue
        check_line = _CHECK_LINE.match(line)
        if check_line is not None:
            name = _MATRIX_SUFFIX.sub("", check_line.group("name")) or (
                check_line.group("name")
            )
            units.append(_Unit(failure_signature(authority, name, line), line, (line,)))
            continue
        # An unrecognized line ("job details unavailable", a truncated
        # line) belongs to the current workflow, if any, as context.
    close_workflow()
    if not units:
        # Nothing parseable: fall back to authority + the check's reason,
        # normalised so a run-specific number/id/url (e.g. CircleCI's
        # errored-pipeline pipeline number) does not fracture the group.
        normalized_reason = _normalize_fallback_reason(check.reason)
        units.append(
            _Unit(
                failure_signature(authority, normalized_reason, normalized_reason),
                check.reason,
                tuple(check.evidence),
            )
        )
    return tuple(units)


def _reproduction(signature: FailureSignature, label: str, merge_sha: str) -> str:
    if signature.test_module is not None:
        return f"python -m pytest {signature.test_module}"
    return sanitize_text(f"re-run {label} {signature.job} for merge {merge_sha}", 400)


def signature_reproduction(
    signature: FailureSignature, label: str, merge_sha: str
) -> str:
    """The reproduction rule, for a group rebuilt from its stored signature
    (INFRA-384 S4)."""

    return _reproduction(signature, label, merge_sha)


def group_failures(
    failures: Sequence[tuple[str, CiCheck]],
    *,
    merge_sha: str,
    labels: Mapping[str, str] | None = None,
) -> tuple[FailureGroup, ...]:
    """Group ``(authority, failing check)`` pairs by root-cause signature.

    Groups are ordered by the authority's first appearance in
    ``failures`` (the configured authority order), then by job, test
    module and error class. A check whose failures all share one
    signature keeps its full evidence and reason verbatim, so a lone
    failing check yields exactly the pre-INFRA-384 packet content.
    """

    labels = labels or {}
    authority_rank: dict[str, int] = {}
    members: dict[FailureSignature, list[_Unit]] = {}
    for authority, check in failures:
        authority_rank.setdefault(authority, len(authority_rank))
        units = _units(authority, check)
        if len({unit.signature for unit in units}) == 1:
            units = (_Unit(units[0].signature, check.reason, tuple(check.evidence)),)
        for unit in units:
            members.setdefault(unit.signature, []).append(unit)

    def order(signature: FailureSignature) -> tuple[Any, ...]:
        return (
            authority_rank[signature.authority],
            signature.job,
            signature.test_module or "",
            signature.error_class or "",
        )

    groups: list[FailureGroup] = []
    for signature in sorted(members, key=order):
        units = members[signature]
        evidence = tuple(dict.fromkeys(line for unit in units for line in unit.lines))
        label = labels.get(signature.authority, signature.authority)
        groups.append(
            FailureGroup(
                signature=signature,
                reason=units[0].reason,
                evidence=evidence,
                reproduction=_reproduction(signature, label, merge_sha),
                required_tests=required_tests_for(label, evidence),
            )
        )
    return tuple(groups)
