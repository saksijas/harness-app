"""Optimistic CircleCI merge window, reconciled once per intake boundary.

INFRA-165: CircleCI is never polled, watched, or slept on, and no reviewer
turn is kept alive for it. After a proven merge the merged item is recorded
as unresolved and the turn ends terminal-idle; the next validated FABLE_*
candidate wake triggers exactly one durable, event-bound reconciliation
before the new candidate may be processed. A known prior failure returns
the prior item to its Claude lead and stops the intake; a full unresolved
window defers the intake; ambiguity stays optimistic within the window but
is never resolved as success.
"""

from __future__ import annotations

import dataclasses
import hashlib
import inspect
import json
import re
import sqlite3
import sys
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Protocol

from hermes_orchestrator.ci_failure_groups import (
    FailureSignature,
    check_job_name,
    group_failures,
    required_tests_for,
    signature_reproduction,
)
from hermes_orchestrator.circleci import (
    CiCheck,
    CircleCiError,
    CircleCiHistoryExhausted,
    packet_evidence_proves_no_job_failed,
    reason_names_a_stopped_workflow,
    sanitize_text,
)
from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventInput, EventStore
from hermes_orchestrator.execution_occupancy import ACTIVE_CORRECTION_STATES
from hermes_orchestrator.github import GitHubError, NoPullRequestCheckRuns
from hermes_orchestrator.lead_outbox import ci_repair_lineage_in
from hermes_orchestrator.manifests import (
    REWORK_READY,
    CandidateManifest,
    canonical_wake_status,
)
from hermes_orchestrator.merge import ProvenMerge
from hermes_orchestrator.red_run import (
    LIVE_REPAIR_WAKE_STATES,
    open_red_rows,
    repair_wake_owners,
)
from hermes_orchestrator.red_run import (
    repair_correction_ids as shared_repair_correction_ids,
)
from hermes_orchestrator.review_intake import CandidateRejected
from hermes_orchestrator.verdicts import CorrectionPacket

#: INFRA-333: the two CI authorities a project may require. ``ci_policy``
#: keeps returning the legacy bare strings ``"circleci"``/``"none"`` for
#: every caller that has not moved to ``ci_authorities`` yet (see
#: :func:`_normalize_authorities`); this is the vocabulary of the newer,
#: explicit tuple form.
#: INFRA-550: ``github_pull_request`` is the merged pull request's OWN
#: GitHub Actions checks, read on its head sha (the ledger's
#: ``candidate_sha``) rather than on the merge sha -- for projects whose
#: real tests run only ``on: pull_request``.
_KNOWN_AUTHORITIES = ("circleci", "github_actions", "github_pull_request")

#: INFRA-550 (critic S3): how long after a merge is recorded an empty
#: ``github_pull_request`` read (:class:`~hermes_orchestrator.github.
#: NoPullRequestCheckRuns`) stays ``nonterminal``. A pull request merged
#: before GitHub created its check runs reads as zero runs for a moment;
#: only past this window does zero runs mean "nothing to observe" and
#: resolve. No existing config key or policy names such a window, so it
#: is a module constant.
PULL_REQUEST_NO_RUNS_GRACE = timedelta(minutes=15)

# Owner tokens are generated with uuid.uuid4().hex: exactly 32 lowercase
# hexadecimal characters. Anything else in a durable claim row is corrupt.
_TOKEN_PATTERN = re.compile(r"^[0-9a-f]{32}$")


def _normalize_authorities(raw_policy: Any, project_key: str) -> tuple[str, ...]:
    """Normalize a ``ci_policy(project_key)`` result to an authorities tuple.

    Accepts both vocabularies so every existing caller keeps working
    unchanged: the legacy bare string ``"circleci"`` -> ``("circleci",)``
    and ``"none"`` -> ``()``, or an explicit tuple/list of authority names
    (``"circleci"``, ``"github_actions"``) taken as-is after validating
    every entry is known. Anything else -- an unknown string, an unknown
    authority name, a non-string/non-sequence -- fails closed with
    ``ValueError`` rather than silently treating an unrecognized policy as
    ``"none"`` or ``"circleci"``.
    """

    if raw_policy == "circleci":
        return ("circleci",)
    if raw_policy == "none":
        return ()
    if isinstance(raw_policy, (tuple, list)):
        # Deduplicate while preserving first-seen order: a policy that
        # names the same authority twice (e.g. a caller that concatenates
        # per-workflow lists) must read exactly one CI authority, never
        # cause a duplicate provider read per reconciliation pass.
        seen: set[str] = set()
        authorities: list[str] = []
        for value in raw_policy:
            if value not in _KNOWN_AUTHORITIES:
                raise ValueError(
                    f"unknown CI authority {value!r} for {project_key!r}"
                )
            if value not in seen:
                seen.add(value)
                authorities.append(value)
        return tuple(authorities)
    raise ValueError(f"unknown CI policy {raw_policy!r} for {project_key!r}")


def _port_supports_max_pages(port: Any) -> bool:
    """True when ``port.check`` declares (or accepts via ``**kwargs``) a
    ``max_pages`` parameter.

    INFRA-333 P2: the CUMULATIVE CircleCI lookup-page ceiling must be
    enforced on every attempt, including the very first one with no
    stored continuation yet -- but only ``CircleCiStatusAdapter`` (and
    any double that explicitly opts in) understands a per-call
    ``max_pages`` override. Many pre-existing ``CiStatusPort`` test
    doubles across the wider suite predate this keyword with a fixed
    three-argument ``check()``; probing the callable's own signature,
    rather than assuming every circleci-authority port supports it,
    keeps every one of those doubles' exact calls unmodified while still
    bounding the real adapter's own page walk.
    """

    try:
        parameters = inspect.signature(port.check).parameters.values()
    except (TypeError, ValueError):
        return False
    return any(
        parameter.name == "max_pages"
        or parameter.kind is inspect.Parameter.VAR_KEYWORD
        for parameter in parameters
    )


class ReworkAuthorizer(Protocol):
    """Prove a REWORK_READY candidate is bound to a failure's packet."""

    def authorized_rework(
        self, project_key: str, candidate: CandidateManifest, packet: CorrectionPacket
    ) -> str | None: ...


class CiStatusPort(Protocol):
    """The single-shot CI classification boundary the window depends on."""

    def check(
        self, project_slug: str, branch: str, merge_sha: str
    ) -> CiCheck: ...


@dataclass(frozen=True, slots=True)
class UnresolvedMerge:
    """One merged candidate whose CI outcome is not yet resolved.

    Binds the full reviewed identity — candidate SHA and feature branch —
    in addition to the merge result identity, so correction packets can
    return to the exact reviewed work.
    """

    project_key: str
    repository: str
    pr_number: int
    merge_sha: str
    integration_branch: str
    candidate_sha: str
    candidate_branch: str
    recorded_at: str
    #: INFRA-333: the sanitized ``(provider, message)`` of the most recent
    #: durably journaled provider read error for this exact merge sha, or
    #: ``None`` when none is on record. Populated from the
    #: ``ci_window.observation_failed`` events journal (never a schema
    #: migration) so ``ci-settle`` output can show why an item that looks
    #: merely "unresolved" has actually been failing to observe.
    last_observation_error: tuple[str, str] | None = None


@dataclass(frozen=True, slots=True)
class ProvenOriginFailure:
    """INFRA-550 correction ce026a94 packet 1: a merge's own pull-request
    checks, read fresh from the ``github_pull_request`` authority, proven
    failed while its ledger row still reads ``prior_state``
    (``unresolved``, or ``resolved`` under the pre-INFRA-550 rule).

    Built read-only by :meth:`CiWindow.prove_origin_pr_checks_failed`;
    recorded by :meth:`CiWindow.record_origin_failure_in`. ``packet_json``
    is the exact stored failure packet the ordinary reconciliation would
    have written for the same observation.
    """

    project_key: str
    merge_sha: str
    prior_state: str
    reason: str
    packet_json: str
    #: INFRA-551: the authority the failure is proven from, journalled on
    #: ``ci_window.origin_failure_recorded``. A post-merge A/B regression
    #: (:meth:`CiWindow.prove_post_merge_ab_regression`) is
    #: ``"post_merge_ab"``.
    provider: str = "github_pull_request"


@dataclass(frozen=True, slots=True)
class IntakeDecision:
    """The bounded outcome of one intake-boundary reconciliation pass."""

    kind: str  # "clear" | "blocked_prior_failure" | "deferred_window_full"
    resolved: tuple[str, ...]
    unresolved: tuple[str, ...]
    packet: CorrectionPacket | None = None
    reason: str = ""
    #: INFRA-333: every ``(merge_sha, provider, sanitized_message)`` a
    #: provider read error was observed for DURING this pass -- whether or
    #: not it was new enough to journal an event (a repeated identical
    #: error journals nothing new but is still reported here so a single
    #: ``ci-settle`` invocation shows what is currently blocking
    #: resolution).
    observation_errors: tuple[tuple[str, str, str], ...] = ()


# Every forward-lineage walk (bind-time cycle guard, ``resolve_lineage``)
# and every backward walk (``originating_failure``) is capped at this many
# hops. A well-formed lineage never gets remotely close to it; hitting the
# bound is treated exactly like a proven cycle -- fail closed, never spin.
_MAX_LINEAGE_HOPS = 32


@dataclass(frozen=True, slots=True)
class LineageResolution:
    """Where a ``corrected`` merge's repair lineage settles, and how.

    ``origin`` is the merge sha :meth:`CiWindow.resolve_lineage` was asked
    about. Walking forward through successive ``corrected`` rows' own
    ``reviewer_ci_repair``/``successful_successor`` bindings (see
    :meth:`CiWindow.repair_successor`) reaches ``terminal`` -- ``chain`` is
    every merge sha visited, origin first and terminal last, and
    ``kind_chain`` is the binding kind that produced each hop (so
    ``len(kind_chain) == len(chain) - 1``).

    ``terminal_state`` is the raw ``ci_merge_ledger.state`` of the
    terminal row: ``'resolved'``, ``'failed'``, or ``'unresolved'`` when
    the walk stops at a row CI has settled or that is still pending;
    ``'corrected'`` when it stops at a ``corrected`` row whose binding is
    not one :meth:`CiWindow.repair_successor` follows (a Fable rework, a
    bare :meth:`CiWindow.mark_corrected`, or a malformed binding) --
    custody stayed there, canonically; ``'missing'`` when ``terminal``
    names no ledger row at all; and ``'cycle'`` when the walk revisited an
    already-seen merge sha, or ran past :data:`_MAX_LINEAGE_HOPS` without
    otherwise terminating -- both are refused identically, since an
    unterminated lineage can never be a trustworthy owner mapping.
    """

    origin: str
    terminal: str
    terminal_state: str
    chain: tuple[str, ...]
    kind_chain: tuple[str, ...]


class PriorMergeFailed(CandidateRejected):
    """A prior merged item failed CI; it returns to its Claude lead first."""

    def __init__(self, message: str, *, packet: CorrectionPacket) -> None:
        super().__init__(message)
        self.packet = packet


class MergeWindowExhausted(CandidateRejected):
    """Two merged items are still unresolved; no third may be created."""

    def __init__(self, message: str, *, unresolved: tuple[str, ...]) -> None:
        super().__init__(message)
        self.unresolved = unresolved


class ReconciliationPending(CandidateRejected):
    """Another live attempt owns this event's reconciliation claim.

    Raised with zero CI queries while the claim's lease is live. After the
    lease expires, exactly one recovery attempt may atomically take
    ownership and reconcile again — the external reads are idempotent and
    read-only, so the re-read is crash recovery, not polling.
    """


class ReconciliationIdentityMismatch(CandidateRejected):
    """An event id was reused with a different immutable wake identity.

    Fails closed with zero CI queries and never replays a decision: the
    claim is bound to the full candidate identity, not the event id alone.
    """


class ReconciliationClaimCorrupt(CandidateRejected):
    """A durable reconciliation claim row is malformed.

    Raised before any CircleCI call and without mutating the row: an
    empty or invalid state, owner token, identity, or lease timestamp
    (including naive or unparseable datetimes) requires operator
    reconciliation, never a guess.
    """


class _OwnershipLost(Exception):
    """Internal: this worker's claim ownership was recovered by another."""


class _ContinuationLost(Exception):
    """Internal: this CircleCI attempt lost its continuation CAS."""


@dataclass(frozen=True, slots=True)
class _ClaimGuard:
    """The claim identity every ledger mutation of one event must carry."""

    project_key: str
    event_id: str
    owner_token: str
    identity_json: str


@dataclass(frozen=True, slots=True)
class _ClaimRow:
    """One strictly validated reconciliation-claim row."""

    identity_json: str
    state: str
    owner_token: str
    lease_raw: str
    lease_expires_at: datetime


@dataclass(frozen=True, slots=True)
class ReconciliationIdentity:
    """The immutable wake/candidate identity one reconciliation binds.

    Carries the candidate fields available at the intake boundary; a claim
    may be replayed or recovered only under the exact same identity.
    """

    status: str
    candidate_sha: str
    base_sha: str
    branch: str
    issues: tuple[str, ...]

    def as_json(self) -> str:
        return json.dumps(
            {
                "status": self.status,
                "candidate_sha": self.candidate_sha,
                "base_sha": self.base_sha,
                "branch": self.branch,
                "issues": sorted(self.issues),
            },
            sort_keys=True,
            separators=(",", ":"),
        )


#: INFRA-375 correction 183f12dd (packet 3): the ``code``
#: :class:`CiRepairLedgerStateRefused` always carries -- every reachable
#: shape of ``bind_reviewer_repair_in``/``bind_custody_repair_in``
#: finding the named origin ``ci_merge_ledger`` row in a state their
#: caller's own path cannot bind against (absent, the wrong of
#: failed/unresolved, already resolved, already corrected, or a
#: concurrent CAS race losing the same way) is this ONE code: the
#: origin ledger row is stale relative to what the caller expected.
CI_REPAIR_STALE_ORIGIN_LEDGER_STATE = "stale_origin_ledger_state"


class CiRepairLedgerStateRefused(ValueError):
    """``bind_reviewer_repair_in``/``bind_custody_repair_in`` refused:
    the named origin ``ci_merge_ledger`` row is not in the state the
    calling path requires.

    INFRA-375 correction 183f12dd (packet 3): replaces several bare
    ``ValueError``s ``cli.py``'s now-deleted
    ``_CI_REPAIR_VALUE_ERROR_PATTERNS`` used to classify by substring
    match on their exact wording (``"is not a failed CI item"``,
    ``"is not recorded in the ledger"``, ``"is already resolved"``,
    ``"is already corrected"``, ``"is not an unresolved CI item"``, and
    the CAS-race variant of each) -- any of which an unrelated
    exception sharing the same phrase would also have matched. ``code``
    is always :data:`CI_REPAIR_STALE_ORIGIN_LEDGER_STATE`. Raised
    before any write (or after the caller's own transaction has already
    rolled back the CAS-race variant's prior writes within this same
    call -- see :meth:`CiWindow.bind_reviewer_repair_in`/
    :meth:`CiWindow.bind_custody_repair_in`).
    """

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.code = CI_REPAIR_STALE_ORIGIN_LEDGER_STATE


#: Every ``code`` :class:`StoppedFailureRefused` carries, in the order a
#: re-classification meets them: the row is gone, the row is not failed
#: (also what a REPLAY of a committed re-classification hits), the row is
#: not ``corrected`` (the already-superseded half's own precondition),
#: its recorded reason -- or, for that half, its retained failure packet
#: -- does not prove a cancellation, an authority could not be read at
#: all, the fresh verdict is not a success, and the row changed
#: underneath a compare-and-set. The last three are raised by the
#: escalation half (``ReviewService._restore_stopped_ci_escalation_in``)
#: when the escalated review, or the outstanding correction naming its
#: issue, cannot be identified unambiguously. Callers route on the code,
#: never on the wording.
#:
#: Critique F6: ``no_authority`` was here and could not occur --
#: ``CiSettlementTick`` gates the whole pass on ``has_any_authority``
#: over the SAME ``ci_policy`` ``recheck_stopped_failure`` re-derives
#: from, and no test ever produced it. The caller's gate is the single
#: owner now; a direct caller that bypasses it is answered with the
#: ordinary "nothing proves this green" nonterminal verdict, which
#: ``resolve_stopped_failure_in`` already refuses as
#: ``verdict_not_success``.
STOPPED_FAILURE_REFUSAL_CODES = (
    "no_ledger_row",
    "not_failed",
    "not_corrected",
    "reason_not_cancelled",
    "observation_error",
    "verdict_not_success",
    "competing_mutation",
    "ambiguous_escalation",
    "ambiguous_correction",
    "escalation_not_restorable",
)


class StoppedFailureRefused(ValueError):
    """INFRA-446: a cancelled-failure re-classification was refused.

    Raised with ZERO writes for every refusal before the compare-and-set
    (:data:`STOPPED_FAILURE_REFUSAL_CODES` up to ``verdict_not_success``)
    and, for ``competing_mutation``, from inside the caller's own
    transaction so its rollback leaves zero writes too.
    """

    def __init__(self, message: str, *, code: str) -> None:
        super().__init__(message)
        self.code = code


class FailureRegroupRefused(ValueError):
    """INFRA-384 S4: a Builder merge/split of failure groups was refused.

    Always zero writes. ``code`` is one of ``ledger_not_failed``,
    ``correction_mismatch``, ``stale_groups``, ``invalid_regroup``,
    ``competing_mutation`` or (raised by ``ReviewService.regroup_ci_failure``
    when a replaced group's rework packet is reserved or returned)
    ``packet_in_flight``.
    """

    def __init__(self, message: str, *, code: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True, slots=True)
class LateFailureRead:
    """INFRA-384 S4: fresh results of a failed merge's pending authorities,
    read against the exact ``packet_json`` they were read for."""

    merge_sha: str
    packet_json: str
    checks: tuple[tuple[str, CiCheck], ...]


@dataclass(frozen=True, slots=True)
class LateFailureMerge:
    """INFRA-384 S4: what one late-failure reconciliation wrote."""

    merge_sha: str
    added_groups: tuple[dict[str, Any], ...]
    resolved_authorities: tuple[str, ...]
    correction_id: str | None


@dataclass(frozen=True, slots=True)
class FailureRegroup:
    """INFRA-384 S4: the outcome of one Builder merge/split."""

    merge_sha: str
    correction_id: str
    before_keys: tuple[str, ...]
    after_keys: tuple[str, ...]
    new_groups: tuple[dict[str, Any], ...]
    replayed: bool


@dataclass(frozen=True)
class RedBaseCoverage:
    """INFRA-578: one failed merge's failure groups measured against the
    live Builder repair of the red base it inherited.

    ``covered`` maps each covered ``group_key`` to the
    ``(owner_merge_sha, correction_id)`` repair that already owns it;
    ``uncovered_keys`` are the groups this merge still owes its own repair.
    ``fully_covered`` means no repair is owed at all. ``changed`` is true
    only when this call wrote the ledger row. ``code`` names a refusal
    (``ledger_not_failed``, ``competing_mutation``); a refused call wrote
    nothing and reports nothing covered.
    """

    merge_sha: str
    base_merge_sha: str | None = None
    covered: tuple[tuple[str, str, str], ...] = ()
    uncovered_keys: tuple[str, ...] = ()
    changed: bool = False
    code: str | None = None

    @property
    def fully_covered(self) -> bool:
        return self.code is None and bool(self.covered) and not self.uncovered_keys


class CiWindow:
    """Durable ledger of merged candidates and their one-shot reconciliation.

    ``record_merge`` performs zero CI queries: the merged item is journaled
    and the Merger turn ends terminal-idle. ``reconcile_event`` is the
    event-bound authoritative boundary: exactly one claim per (project,
    event) may consult CircleCI, duplicates replay the recorded decision
    silently, and every returned decision is derived from committed ledger
    state.
    """

    def __init__(
        self,
        *,
        database: Database,
        status: CiStatusPort,
        github_status: CiStatusPort | None = None,
        pull_request_status: CiStatusPort | None = None,
        max_unresolved: int = 2,
        now: Callable[[], datetime] | None = None,
        claim_lease_seconds: float = 300.0,
        ci_policy: Callable[[str], Any] | None = None,
        # INFRA-333 P4: mirrors ``config.PolicyConfig.ci_lookup_max_pages``'s
        # own default (300) so behavior is correct even before that
        # setting is threaded through by a caller's composition -- the
        # overall bound on pages searched, CUMULATIVE across every
        # continued attempt, for one exact (project_key, merge_sha,
        # provider, branch, revision) identity before this window refuses
        # with a distinct, operator-actionable message instead of paging
        # forever.
        ci_lookup_max_pages: int = 300,
    ) -> None:
        if max_unresolved < 1:
            raise ValueError("max_unresolved must be positive")
        if claim_lease_seconds <= 0:
            raise ValueError("claim_lease_seconds must be positive")
        if ci_lookup_max_pages < 1:
            raise ValueError("ci_lookup_max_pages must be positive")
        if status is None or not hasattr(status, "check"):
            raise ValueError("the merge window requires a CI status port")
        if github_status is not None and not hasattr(github_status, "check"):
            raise ValueError(
                "the GitHub Actions status port must implement check()"
            )
        self._database = database
        self._status = status
        self._github_status = github_status
        if pull_request_status is not None and not hasattr(
            pull_request_status, "check"
        ):
            raise ValueError(
                "the GitHub pull-request checks port must implement check()"
            )
        self._pull_request_status = pull_request_status
        self._events = EventStore(database)
        self._max_unresolved = max_unresolved
        self._now = now if now is not None else lambda: datetime.now(UTC)
        self._claim_lease_seconds = claim_lease_seconds
        self._ci_lookup_max_pages = ci_lookup_max_pages
        # Explicit per-project policy. Historically a bare string --
        # ``"circleci"`` or ``"none"`` -- fail-closed to ``"circleci"`` for
        # an unknown project. INFRA-333: the callable may now instead
        # return the full ``ci_authorities`` tuple
        # (``("circleci",)``, ``("github_actions",)``,
        # ``("circleci", "github_actions")``, or ``()``); both forms are
        # accepted and normalized by :func:`_normalize_authorities`, so
        # every existing caller that still returns the bare string keeps
        # working unchanged.
        self._ci_policy = ci_policy if ci_policy is not None else (lambda _: "circleci")

    def _provider_port(self, provider: str) -> CiStatusPort:
        if provider == "circleci":
            return self._status
        if provider == "github_actions":
            if self._github_status is None:
                raise ValueError(
                    "the github_actions CI authority requires a GitHub "
                    "Actions status port"
                )
            return self._github_status
        if provider == "github_pull_request":
            if self._pull_request_status is None:
                raise ValueError(
                    "the github_pull_request CI authority requires a GitHub "
                    "pull-request checks port"
                )
            return self._pull_request_status
        raise ValueError(f"unknown CI authority {provider!r}")

    @staticmethod
    def _provider_sha(provider: str, merge_sha: str, candidate_sha: str) -> str:
        """The exact commit ``provider`` is asked about for one ledger row.

        INFRA-550: the ``github_pull_request`` authority reads the merged
        pull request's own head (``candidate_sha``, the exact head sha
        GitHub merged); every other authority reads the merge sha.
        """

        return candidate_sha if provider == "github_pull_request" else merge_sha

    def _graced(self, check: CiCheck, recorded_at: str) -> CiCheck:
        """``check``, except that an empty pull-request read
        (:class:`NoPullRequestCheckRuns`) stays ``nonterminal`` until
        :data:`PULL_REQUEST_NO_RUNS_GRACE` after the merge was recorded
        (``recorded_at``). An unreadable timestamp keeps it nonterminal:
        a merge of unknown age is never resolved on an empty read."""

        if not isinstance(check, NoPullRequestCheckRuns):
            return check
        try:
            recorded = datetime.fromisoformat(recorded_at)
        except ValueError:
            recorded = None
        if recorded is not None and recorded.tzinfo is None:
            recorded = recorded.replace(tzinfo=UTC)
        if (
            recorded is not None
            and self._now() - recorded >= PULL_REQUEST_NO_RUNS_GRACE
        ):
            return check
        return CiCheck(
            outcome="nonterminal",
            reason=sanitize_text(
                f"{check.reason}; waiting until "
                f"{PULL_REQUEST_NO_RUNS_GRACE} after the merge for runs to "
                "appear"
            ),
        )

    @staticmethod
    def _provider_slug(provider: str, repository: str) -> str:
        # CircleCI addresses projects by VCS-prefixed slug; GitHub Actions
        # check-runs are read straight off ``owner/repo``.
        return f"gh/{repository}" if provider == "circleci" else repository

    def _record_observation_failure(
        self, project_key: str, merge_sha: str, provider: str, message: str
    ) -> str:
        """Journal one provider read error as this item's last observation.

        Deduplicated by exact (project_key, merge_sha, provider, sanitized
        message) identity against the most recently journaled observation
        for THIS PROJECT, SHA, AND PROVIDER: an identical repeated error
        from the same project's same provider appends no new event.

        INFRA-333 P5 correction: the dedup query used to scope only by
        ``(merge_sha, provider)`` -- but the ledger's real identity is
        ``project_key + merge_sha``, and two DIFFERENT projects can
        legitimately record ledger rows for the SAME merge sha (a shared
        commit, e.g. a monorepo fan-out or two projects tracking the same
        upstream). Without the ``project_key`` filter here, the "most
        recent event for this sha+provider" query could pick up the OTHER
        project's row: its payload's ``project_key`` mismatch already
        defeated the python-level dedup check below, but that only meant a
        needless new event -- reading back through :meth:`last_observation_
        error` before this correction was the worse half of the same bug
        (see there). Scoping the query itself to this project's own most
        recent event makes both directions -- writing and reading -- agree
        on whose "last" is being asked about. Runs in its own transaction
        -- this is a durable record of an OBSERVATION, not a ledger state
        transition, so it is never rolled back by (or coupled to) a
        concurrent ``_transition`` CAS. Returns the sanitized message
        actually journaled/matched.
        """

        sanitized = sanitize_text(message)
        with self._database.transaction() as connection:
            row = connection.execute(
                "SELECT payload_json FROM events "
                "WHERE event_type = 'ci_window.observation_failed' "
                "AND aggregate_type = 'ci_merge_ledger' "
                "AND aggregate_id = ? "
                "AND json_extract(payload_json, '$.project_key') = ? "
                "AND json_extract(payload_json, '$.provider') = ? "
                "ORDER BY sequence DESC LIMIT 1",
                (merge_sha, project_key, provider),
            ).fetchone()
            if row is not None:
                try:
                    payload = json.loads(str(row["payload_json"]))
                except (TypeError, ValueError):
                    payload = None
                if (
                    isinstance(payload, dict)
                    and payload.get("project_key") == project_key
                    and payload.get("provider") == provider
                    and payload.get("message") == sanitized
                ):
                    return sanitized
            self._events.append(
                connection,
                EventInput(
                    event_type="ci_window.observation_failed",
                    aggregate_type="ci_merge_ledger",
                    aggregate_id=merge_sha,
                    payload={
                        "project_key": project_key,
                        "merge_sha": merge_sha,
                        "provider": provider,
                        "message": sanitized,
                    },
                ),
            )
        return sanitized

    def last_observation_error(
        self, project_key: str, merge_sha: str
    ) -> tuple[str, str] | None:
        """The most recently journaled ``(provider, message)`` for a sha.

        Read-only; ``None`` when no observation-failure event was ever
        journaled for this exact PROJECT and merge sha. INFRA-333 P5:
        scoped to ``project_key`` for the same reason
        :meth:`_record_observation_failure` is -- two projects can share a
        merge sha, and this must never surface the other project's error.
        """

        row = self._database.execute(
            "SELECT payload_json FROM events "
            "WHERE event_type = 'ci_window.observation_failed' "
            "AND aggregate_type = 'ci_merge_ledger' "
            "AND aggregate_id = ? "
            "AND json_extract(payload_json, '$.project_key') = ? "
            "ORDER BY sequence DESC LIMIT 1",
            (merge_sha, project_key),
        ).fetchone()
        if row is None:
            return None
        try:
            payload = json.loads(str(row["payload_json"]))
        except (TypeError, ValueError):
            return None
        if not isinstance(payload, dict):
            return None
        provider = payload.get("provider")
        message = payload.get("message")
        if isinstance(provider, str) and isinstance(message, str):
            return (provider, message)
        return None

    def _claim_still_owned(self, executor: Any, guard: _ClaimGuard) -> bool:
        """True while ``guard``'s exact claim row is still live.

        Shared by :meth:`_require_ownership` and every guarded
        continuation mutation (INFRA-333 P3) so the SAME ownership
        predicate is used everywhere: a stale owner can never be told it
        still holds a claim by one check path while another disagrees.
        ``executor`` is either ``self._database`` (a standalone read) or
        an open transaction's ``connection`` (so the check is atomic with
        whatever write follows it in the SAME transaction).
        """

        row = executor.execute(
            "SELECT 1 FROM ci_reconciliation_claims "
            "WHERE project_key = ? AND event_id = ? "
            "AND state = 'claimed' AND owner_token = ? "
            "AND identity_json = ?",
            (
                guard.project_key,
                guard.event_id,
                guard.owner_token,
                guard.identity_json,
            ),
        ).fetchone()
        return row is not None

    def _latest_continuation(
        self,
        executor: Any,
        project_key: str,
        merge_sha: str,
        provider: str,
        branch: str,
        revision: str,
    ) -> tuple[str, int] | None:
        """Read the current durable continuation for one exact identity.

        Shared by the public read-only :meth:`lookup_continuation` and by
        every guarded write below, which pass the OPEN transaction's own
        ``connection`` so the read is atomic with the write that follows
        it (INFRA-333 P3): under ``BEGIN IMMEDIATE`` no competing writer
        can advance this identity's continuation between this read and
        that write.
        """

        row = executor.execute(
            "SELECT payload_json FROM events "
            "WHERE event_type = 'ci_window.lookup_continuation' "
            "AND aggregate_type = 'ci_merge_ledger' "
            "AND aggregate_id = ? "
            "AND json_extract(payload_json, '$.project_key') = ? "
            "AND json_extract(payload_json, '$.provider') = ? "
            "ORDER BY sequence DESC LIMIT 1",
            (merge_sha, project_key, provider),
        ).fetchone()
        if row is None:
            return None
        try:
            payload = json.loads(str(row["payload_json"]))
        except (TypeError, ValueError):
            return None
        if not isinstance(payload, dict):
            return None
        if payload.get("branch") != branch or payload.get("revision") != revision:
            return None
        page_token = payload.get("page_token")
        pages_fetched = payload.get("pages_fetched")
        if isinstance(page_token, str) and isinstance(pages_fetched, int):
            return (page_token, pages_fetched)
        return None

    def _record_lookup_continuation(
        self,
        project_key: str,
        merge_sha: str,
        provider: str,
        branch: str,
        revision: str,
        page_token: str,
        pages_fetched: int,
        *,
        guard: _ClaimGuard | None,
        expected_prior: tuple[str, int] | None,
    ) -> bool:
        """Durably journal WHERE one exact-revision lookup left off.

        INFRA-333 P4. A ``CircleCiHistoryExhausted`` bound exhaustion is
        never a terminal answer -- the revision may simply sit past the
        bound -- so the exact continuation token it carries is journaled
        against the full owning identity: project_key, merge_sha,
        provider, branch, AND revision (never merge_sha/provider alone,
        for the same reason :meth:`_record_observation_failure` is scoped
        that way -- two projects can share a merge sha). ``pages_fetched``
        is the CUMULATIVE total searched across every attempt for this
        identity, so :data:`_ci_lookup_max_pages` bounds the whole
        history walk, not just one attempt. Deduplicated exactly like
        :meth:`_record_observation_failure`: an identical continuation
        (same token, same cumulative count) for the same identity appends
        no new event.

        INFRA-333 P3 correction: this used to append in its OWN
        transaction with no ownership or revision check at all, so a
        stale owner whose CircleCI read outlived its claim's lease could
        append a stale token AFTER a recovering owner had already
        persisted a newer one -- and :meth:`lookup_continuation` would
        then hand a future attempt that stale token back. Two guards now
        close this, both evaluated INSIDE this one write transaction:

        * when ``guard`` is given (an event-bound reconciliation), the
          claim must still be owned by this EXACT token and identity --
          a stale owner raises :class:`_OwnershipLost` and appends
          nothing, mirroring :meth:`_transition`/:meth:`_require_ownership`
          exactly;
        * regardless of ``guard``, ``expected_prior`` -- the exact
          ``(page_token, pages_fetched)`` (or ``None``) THIS attempt read
          via :meth:`lookup_continuation` before it ever queried
          CircleCI -- is compared against the identity's ACTUAL latest
          continuation, re-read fresh inside this same transaction. A
          mismatch means a competing reconciliation already persisted a
          newer continuation while this attempt's (possibly slow)
          CircleCI read was in flight: nothing is appended and ``False``
          is returned, never clobbering the winner's progress with stale
          data.

        Returns ``True`` when the exact value is now durably current
        (freshly written, or already there from a prior identical
        write); ``False`` when refused by the revision compare-and-set
        (a typed retry/replay outcome the caller must never treat as an
        appended event).
        """

        with self._database.transaction() as connection:
            if guard is not None and not self._claim_still_owned(
                connection, guard
            ):
                raise _OwnershipLost
            current = self._latest_continuation(
                connection, project_key, merge_sha, provider, branch, revision
            )
            if current == (page_token, pages_fetched):
                return True
            if current != expected_prior:
                return False
            self._events.append(
                connection,
                EventInput(
                    event_type="ci_window.lookup_continuation",
                    aggregate_type="ci_merge_ledger",
                    aggregate_id=merge_sha,
                    payload={
                        "project_key": project_key,
                        "merge_sha": merge_sha,
                        "provider": provider,
                        "branch": branch,
                        "revision": revision,
                        "page_token": page_token,
                        "pages_fetched": pages_fetched,
                    },
                ),
            )
            return True

    def _clear_lookup_continuation(
        self,
        project_key: str,
        merge_sha: str,
        provider: str,
        branch: str,
        revision: str,
        *,
        guard: _ClaimGuard | None,
        expected_prior: tuple[str, int] | None,
    ) -> bool:
        """Reset a stored continuation once a search converges.

        INFRA-333 P4: "converges" means ``pipelines_for_sha`` returned
        normally -- either it found the exact revision (a real match) or
        it walked all the way to the true end of CircleCI's history
        without one -- rather than raising
        :class:`~hermes_orchestrator.circleci.CircleCiHistoryExhausted`.
        Either way there is nothing left for a future attempt to resume:
        a resolved item never queries again, and a genuine absence means
        the next reconciliation should look for a NEW pipeline starting
        from page 1 (newest-first), not resume deep in now-irrelevant
        history.

        INFRA-333 P3 correction: guarded exactly like
        :meth:`_record_lookup_continuation` -- ownership re-verified
        inside this write transaction when ``guard`` is given, and
        ``expected_prior`` (the continuation THIS attempt actually
        resumed from) compared-and-set against the identity's current
        latest value, read fresh in the same transaction. A competing
        reconciliation that has since advanced this identity's
        continuation past what this attempt observed is never
        overwritten by a stale clear. ``expected_prior is None`` (nothing
        was ever resumed from) is a no-op: there is nothing of THIS
        attempt's to clear.

        Returns ``True`` once THIS attempt freshly clears the expected
        continuation (or never had anything to clear); ``False`` when a
        competing attempt already advanced or cleared it.
        """

        if expected_prior is None:
            return True
        with self._database.transaction() as connection:
            if guard is not None and not self._claim_still_owned(
                connection, guard
            ):
                raise _OwnershipLost
            current = self._latest_continuation(
                connection, project_key, merge_sha, provider, branch, revision
            )
            if current is None:
                return False
            if current != expected_prior:
                return False
            self._events.append(
                connection,
                EventInput(
                    event_type="ci_window.lookup_continuation",
                    aggregate_type="ci_merge_ledger",
                    aggregate_id=merge_sha,
                    payload={
                        "project_key": project_key,
                        "merge_sha": merge_sha,
                        "provider": provider,
                        "branch": branch,
                        "revision": revision,
                        "page_token": None,
                        "pages_fetched": 0,
                    },
                ),
            )
            return True

    def lookup_continuation(
        self,
        project_key: str,
        merge_sha: str,
        provider: str,
        branch: str,
        revision: str,
    ) -> tuple[str, int] | None:
        """The durable ``(page_token, cumulative pages_fetched)`` to resume.

        Read-only. Scoped to the exact identity a continuation was
        journaled under -- project_key, merge_sha, provider, branch, AND
        revision -- so a stale continuation from a different branch or a
        superseded revision binding is never applied to this attempt.
        ``None`` when nothing is on record, the identity's branch/revision
        has since changed, or the most recent event for this identity was
        a clear (``page_token`` is ``null``).
        """

        return self._latest_continuation(
            self._database, project_key, merge_sha, provider, branch, revision
        )

    def record_merge(self, merge: ProvenMerge) -> None:
        """Durably record one proven merge as unresolved; never query CI.

        Idempotent by exact identity: re-recording the same proven merge is
        a no-op, while a conflicting identity — including a different
        reviewed candidate SHA or feature branch — for the same merge SHA
        fails.
        """

        stamp = self._now().isoformat()
        try:
            with self._database.transaction() as connection:
                connection.execute(
                    "INSERT INTO ci_merge_ledger("
                    "project_key, merge_sha, repository, pr_number, "
                    "integration_branch, candidate_sha, candidate_branch, "
                    "state, reason, packet_json, recorded_at, updated_at"
                    ") VALUES (?, ?, ?, ?, ?, ?, ?, 'unresolved', NULL, "
                    "NULL, ?, ?)",
                    (
                        merge.project_key,
                        merge.merge_sha,
                        merge.repository,
                        merge.pr_number,
                        merge.integration_branch,
                        merge.candidate_sha,
                        merge.candidate_branch,
                        stamp,
                        stamp,
                    ),
                )
        except sqlite3.IntegrityError as error:
            row = self._database.execute(
                "SELECT repository, pr_number, integration_branch, "
                "candidate_sha, candidate_branch "
                "FROM ci_merge_ledger WHERE project_key = ? AND merge_sha = ?",
                (merge.project_key, merge.merge_sha),
            ).fetchone()
            if row is None or (
                row["repository"] != merge.repository
                or row["pr_number"] != merge.pr_number
                or row["integration_branch"] != merge.integration_branch
                or row["candidate_sha"] != merge.candidate_sha
                or row["candidate_branch"] != merge.candidate_branch
            ):
                raise ValueError(
                    "merge SHA is already recorded with a different identity"
                ) from error

    def has_capacity(self, project_key: str) -> bool:
        """True when one more merged item fits the unresolved window.

        Read-only: this never consults CI. It lets the merge step refuse to
        create a third unresolved item even if a stale intake decision
        slipped past a concurrent merge.
        """

        return len(self.unresolved_items(project_key)) < self._max_unresolved

    def unresolved_items(self, project_key: str) -> tuple[UnresolvedMerge, ...]:
        """List unresolved merged items in durable recording order."""

        rows = self._database.execute(
            "SELECT project_key, repository, pr_number, merge_sha, "
            "integration_branch, candidate_sha, candidate_branch, "
            "recorded_at FROM ci_merge_ledger "
            "WHERE project_key = ? AND state = 'unresolved' "
            "ORDER BY recorded_at ASC, rowid ASC",
            (project_key,),
        ).fetchall()
        return tuple(
            UnresolvedMerge(
                project_key=str(row["project_key"]),
                repository=str(row["repository"]),
                pr_number=int(row["pr_number"]),
                merge_sha=str(row["merge_sha"]),
                integration_branch=str(row["integration_branch"]),
                candidate_sha=str(row["candidate_sha"]),
                candidate_branch=str(row["candidate_branch"]),
                recorded_at=str(row["recorded_at"]),
                last_observation_error=self.last_observation_error(
                    project_key, str(row["merge_sha"])
                ),
            )
            for row in rows
        )

    def failed_items(self, project_key: str) -> tuple[UnresolvedMerge, ...]:
        """List ``failed`` merged items in durable recording order.

        INFRA-249 (A2): the CI settlement tick reads this to find every
        merged item Sol's own reviewer thread must repair or escalate --
        distinct from :meth:`unresolved_items` (still-pending items) and
        from :meth:`stored_failure` (only the SINGLE oldest failure that
        blocks new intake). A project can carry more than one ``failed``
        row over time (a corrected failure's slot reopens the window
        without erasing the closed row), so this is a full, ordered list.
        """

        rows = self._database.execute(
            "SELECT project_key, repository, pr_number, merge_sha, "
            "integration_branch, candidate_sha, candidate_branch, "
            "recorded_at FROM ci_merge_ledger "
            "WHERE project_key = ? AND state = 'failed' "
            "ORDER BY recorded_at ASC, rowid ASC",
            (project_key,),
        ).fetchall()
        return tuple(
            UnresolvedMerge(
                project_key=str(row["project_key"]),
                repository=str(row["repository"]),
                pr_number=int(row["pr_number"]),
                merge_sha=str(row["merge_sha"]),
                integration_branch=str(row["integration_branch"]),
                candidate_sha=str(row["candidate_sha"]),
                candidate_branch=str(row["candidate_branch"]),
                recorded_at=str(row["recorded_at"]),
            )
            for row in rows
        )

    def stopped_failed_items(self, project_key: str) -> tuple[UnresolvedMerge, ...]:
        """The ``failed`` items whose recorded reason names a CANCELLATION.

        INFRA-446. A cheap, purely local candidate filter over
        :meth:`failed_items` -- never a verdict. Every row it returns is
        re-proven against the live CI authority by
        :meth:`recheck_stopped_failure` before anything is written, so a
        row that merely READS cancelled (a truncated reason, a pipeline
        that also carried a genuinely failed workflow) is never resolved
        on the strength of its stored text.
        """

        reasons = {
            str(row["merge_sha"]): row["reason"]
            for row in self._database.execute(
                "SELECT merge_sha, reason FROM ci_merge_ledger "
                "WHERE project_key = ? AND state = 'failed'",
                (project_key,),
            ).fetchall()
        }
        return tuple(
            item
            for item in self.failed_items(project_key)
            if reason_names_a_stopped_workflow(reasons.get(item.merge_sha))
        )

    def corrected_stopped_failed_items(
        self, project_key: str
    ) -> tuple[UnresolvedMerge, ...]:
        """The ``corrected`` items whose RETAINED failure packet itself
        proves the failure was a cancellation with no failed job.

        INFRA-446 critique F2. ``_supersede_failure_with_newer_head``
        runs at the top of :meth:`reconcile_at_intake` -- at every
        candidate intake, not only on the ``ci-settle`` cadence -- and
        moves a false ``failed`` row to ``corrected`` the moment any
        newer head lands on the integration branch. On the live database
        that usually happens before ``ci-settle`` reaches the row, so
        :meth:`stopped_failed_items` never sees it and the Builder
        escalation it caused stays live forever: a ``qa_rejected``
        review, an ``in_development`` issue and an ``acknowledged``
        ``ci_failure`` correction with nothing to fix.

        These rows need no ledger change -- ``corrected`` already means
        "no longer blocking" -- so nothing here re-reads a provider or
        writes the ledger. Only the escalation is undone
        (:meth:`~hermes_orchestrator.reviews.ReviewService.
        restore_corrected_stopped_ci_escalation`), and the proof is the
        packet the failure itself wrote, which records the exact
        job-level snapshot the classification was made from and is
        deliberately kept by every path that closes such a row.

        Purely local, no provider call, and strictly fail-closed: a
        packet whose evidence is truncated, unparseable, names a workflow
        that was not cancelled, names a job that ran to a failing
        verdict, or names no job at all is not a candidate
        (:func:`~hermes_orchestrator.circleci.
        packet_evidence_proves_no_job_failed`).
        """

        rows = self._database.execute(
            "SELECT project_key, repository, pr_number, merge_sha, "
            "integration_branch, candidate_sha, candidate_branch, "
            "recorded_at, packet_json FROM ci_merge_ledger "
            "WHERE project_key = ? AND state = 'corrected' "
            "AND packet_json IS NOT NULL "
            "ORDER BY recorded_at ASC, rowid ASC",
            (project_key,),
        ).fetchall()
        return tuple(
            UnresolvedMerge(
                project_key=str(row["project_key"]),
                repository=str(row["repository"]),
                pr_number=int(row["pr_number"]),
                merge_sha=str(row["merge_sha"]),
                integration_branch=str(row["integration_branch"]),
                candidate_sha=str(row["candidate_sha"]),
                candidate_branch=str(row["candidate_branch"]),
                recorded_at=str(row["recorded_at"]),
            )
            for row in rows
            if packet_evidence_proves_no_job_failed(
                _packet_evidence(row["packet_json"])
            )
        )

    def require_corrected_stopped_failure_in(
        self, connection: Any, project_key: str, merge_sha: str
    ) -> str:
        """Re-prove, inside the caller's transaction, that this row is
        still a ``corrected`` cancellation with no failed job -- and
        return the packet evidence that proves it.

        INFRA-446 critique F2. The candidate filter
        (:meth:`corrected_stopped_failed_items`) runs outside the
        transaction, so the precondition is re-read here on the same
        connection the escalation restore writes on. Refuses
        :class:`StoppedFailureRefused` with ZERO writes when the row is
        gone (``no_ledger_row``), is no longer ``corrected``
        (``not_corrected``) or carries no packet that proves a
        cancellation (``reason_not_cancelled``).
        """

        row = connection.execute(
            "SELECT state, packet_json FROM ci_merge_ledger "
            "WHERE project_key = ? AND merge_sha = ?",
            (project_key, merge_sha),
        ).fetchone()
        if row is None:
            raise StoppedFailureRefused(
                f"merged item {merge_sha!r} is not recorded in project "
                f"{project_key!r}",
                code="no_ledger_row",
            )
        state = str(row["state"])
        if state != "corrected":
            raise StoppedFailureRefused(
                f"merged item {merge_sha!r} in project {project_key!r} is "
                f"{state!r}, not a corrected CI item",
                code="not_corrected",
            )
        evidence = _packet_evidence(row["packet_json"])
        if not packet_evidence_proves_no_job_failed(evidence):
            raise StoppedFailureRefused(
                f"the retained failure packet for merged item "
                f"{merge_sha!r} in project {project_key!r} does not prove a "
                "cancelled workflow with no failed job",
                code="reason_not_cancelled",
            )
        return str(evidence)

    def recheck_stopped_failure(
        self, project_key: str, merge_sha: str
    ) -> CiCheck:
        """Re-read every configured CI authority for ONE ``failed`` row.

        INFRA-446's verdict half, and the only thing that may authorize
        :meth:`resolve_stopped_failure_in`. Read-only: it writes nothing
        at all, journals nothing, and holds no claim -- it just asks the
        same authorities the reconciliation asks, through the same ports,
        for the item's CURRENT classification.

        Refuses :class:`StoppedFailureRefused` (with a ``code``) and
        reads no provider at all when the row is missing
        (``no_ledger_row``), is not ``failed`` (``not_failed``), or its
        recorded reason does not name a cancellation
        (``reason_not_cancelled``) -- the precondition
        :meth:`stopped_failed_items` filters on, re-proven here so a
        direct caller cannot skip it. A provider read that raises is
        surfaced as ``observation_error``: nothing is decided from a
        failed observation.

        Returns the fresh :class:`CiCheck` otherwise -- including a
        ``failure`` one. The CALLER decides; a still-failing verdict is
        a legitimate answer that must leave the row exactly as it is.
        """

        row = self._database.execute(
            "SELECT state, reason, repository, integration_branch, "
            "candidate_sha, recorded_at "
            "FROM ci_merge_ledger WHERE project_key = ? AND merge_sha = ?",
            (project_key, merge_sha),
        ).fetchone()
        if row is None:
            raise StoppedFailureRefused(
                f"merged item {merge_sha!r} is not recorded in project "
                f"{project_key!r}",
                code="no_ledger_row",
            )
        state = str(row["state"])
        if state != "failed":
            raise StoppedFailureRefused(
                f"merged item {merge_sha!r} in project {project_key!r} is "
                f"{state!r}, not a failed CI item",
                code="not_failed",
            )
        reason = None if row["reason"] is None else str(row["reason"])
        if not reason_names_a_stopped_workflow(reason):
            raise StoppedFailureRefused(
                f"merged item {merge_sha!r} in project {project_key!r} "
                f"failed for {reason!r}, which does not name a cancelled "
                "workflow",
                code="reason_not_cancelled",
            )
        return self._reread_authorities(project_key, merge_sha, row)

    def _reread_authorities(
        self, project_key: str, merge_sha: str, row: Any
    ) -> CiCheck:
        """Re-read every configured CI authority for one ledger row, with
        failure dominance, exactly as the reconciliation classifies it.
        ``row`` carries ``repository``, ``integration_branch``,
        ``candidate_sha`` and ``recorded_at``. Read-only; a provider read
        that raises refuses ``observation_error``. Shared by the INFRA-446
        stopped-failure re-check and the INFRA-578 integration-head
        re-check."""

        authorities = _normalize_authorities(
            self._ci_policy(project_key), project_key
        )
        repository = str(row["repository"])
        branch = str(row["integration_branch"])
        checks: list[tuple[str, CiCheck]] = []
        for provider in authorities:
            port = self._provider_port(provider)
            try:
                check = port.check(
                    self._provider_slug(provider, repository),
                    branch,
                    self._provider_sha(
                        provider, merge_sha, str(row["candidate_sha"])
                    ),
                )
            except (CircleCiError, GitHubError, ValueError) as error:
                raise StoppedFailureRefused(
                    f"{provider} could not be re-read for merged item "
                    f"{merge_sha!r}: {type(error).__name__}: "
                    f"{sanitize_text(str(error))}",
                    code="observation_error",
                ) from error
            check = self._graced(check, str(row["recorded_at"]))
            if check.outcome == "failure":
                # Failure dominance, exactly as the reconciliation
                # applies it: one authority's terminal failure is the
                # answer regardless of what the others say.
                return check
            checks.append((provider, check))
        nonterminal = [entry for entry in checks if entry[1].outcome != "success"]
        if nonterminal:
            return nonterminal[0][1]
        if not checks:
            # Critique F6: no authority answered, so nothing is KNOWN
            # about this row -- which is what ``nonterminal`` means
            # everywhere else in this module, and what
            # ``resolve_stopped_failure_in`` already refuses. Reachable
            # only by a direct caller that skipped
            # ``CiSettlementTick``'s own authority gate.
            return CiCheck(
                outcome="nonterminal",
                reason=(
                    f"project {project_key!r} declares no CI authority to "
                    f"re-read merged item {merge_sha!r} against"
                ),
            )
        return (
            checks[0][1]
            if len(checks) == 1
            else CiCheck(
                outcome="success",
                reason="; ".join(f"{p}: {c.reason}" for p, c in checks),
                evidence=tuple(
                    line for _, check in checks for line in check.evidence
                ),
                run_url=checks[0][1].run_url,
            )
        )

    def resolve_stopped_failure_in(
        self,
        connection: Any,
        project_key: str,
        merge_sha: str,
        *,
        check: CiCheck,
    ) -> None:
        """CAS one cancelled-only ``failed`` row to ``resolved`` -- INFRA-446.

        On the CALLER's open transaction, so the ledger row, the
        escalated review and issue, and the outstanding ``ci_failure``
        correction that this same false failure produced all commit
        together or not at all (see
        :meth:`~hermes_orchestrator.reviews.ReviewService.
        reclassify_stopped_ci_failure`).

        ``check`` must be the non-failure verdict
        :meth:`recheck_stopped_failure` just returned for this exact
        merge sha; its ``reason`` becomes the row's new reason, so the
        ledger records WHY it resolved ("no workflow failed (1 canceled
        without a failed job)") rather than a manufactured one.
        ``packet_json`` is deliberately left in place: it is the durable
        evidence of what was once recorded, and every reader of it
        (:meth:`failure_packet`) is already scoped by an explicit state.

        The CAS is bound to ``state = 'failed'``: a row a competing
        reconciliation, a successful successor, or a reviewer repair
        already moved raises :class:`StoppedFailureRefused`
        (``competing_mutation``) and unwinds the caller's whole
        transaction. Replaying after it committed therefore refuses
        ``not_failed`` at :meth:`recheck_stopped_failure`, before any
        write -- the no-op a replay owes.
        """

        if check.outcome != "success":
            # A nonterminal verdict is "not known yet", never "green":
            # only a proven success may resolve a row that is already
            # recorded as failed.
            raise StoppedFailureRefused(
                f"merged item {merge_sha!r} in project {project_key!r} "
                f"re-read as {check.outcome!r}, not success; the "
                "cancelled-failure re-classification was refused",
                code="verdict_not_success",
            )
        stamp = self._now().isoformat()
        cursor = connection.execute(
            "UPDATE ci_merge_ledger SET state = 'resolved', reason = ?, "
            "updated_at = ? WHERE project_key = ? AND merge_sha = ? "
            "AND state = 'failed'",
            (sanitize_text(check.reason), stamp, project_key, merge_sha),
        )
        if cursor.rowcount != 1:
            raise StoppedFailureRefused(
                f"merged item {merge_sha!r} in project {project_key!r} is "
                "no longer a failed CI item; the cancelled-failure "
                "re-classification was refused",
                code="competing_mutation",
            )
        self._events.append(
            connection,
            EventInput(
                event_type="ci_window.stopped_failure_reclassified",
                aggregate_type="ci_merge",
                aggregate_id=merge_sha,
                correlation_id=project_key,
                payload={
                    "project_key": project_key,
                    "merge_sha": merge_sha,
                    "outcome": check.outcome,
                    "reason": sanitize_text(check.reason),
                    "evidence": list(check.evidence),
                    "resolved_at": stamp,
                },
            ),
        )

    def integration_heads(self, project_key: str) -> tuple[Any, ...]:
        """INFRA-578 packet 2(b): per ``(repository, integration_branch)``
        with an open red run (:func:`~hermes_orchestrator.red_run.
        open_red_rows`), that branch's newest ledger row -- the head the
        red run is read against. Read-only; recording order of the runs."""

        heads: list[Any] = []
        seen: set[tuple[str, str]] = set()
        for red in open_red_rows(self._database, project_key=project_key):
            key = (str(red["repository"]), str(red["integration_branch"]))
            if key in seen:
                continue
            seen.add(key)
            head = self._newest_branch_row(project_key, *key)
            if head is not None:
                heads.append(head)
        return tuple(heads)

    def _newest_branch_row(
        self, project_key: str, repository: str, integration_branch: str
    ) -> Any | None:
        """The newest ledger row on ``(repository, integration_branch)``
        by ``(recorded_at, rowid)`` -- the branch's head, whatever its
        state. The one reading of "newest merge on a branch" that
        :meth:`integration_heads`, :meth:`recheck_integration_head`,
        :meth:`reopen_dead_rework_failures` and
        :meth:`_supersede_failure_with_newer_head` share."""

        return self._database.execute(
            "SELECT merge_sha, state, reason, repository, "
            "integration_branch, candidate_sha, recorded_at, rowid "
            "FROM ci_merge_ledger WHERE project_key = ? AND repository = ? "
            "AND integration_branch = ? "
            "ORDER BY recorded_at DESC, rowid DESC LIMIT 1",
            (project_key, repository, integration_branch),
        ).fetchone()

    def recheck_integration_head(self, project_key: str, merge_sha: str) -> CiCheck:
        """INFRA-578 packet 2(b): re-read CI for a red run's head.

        ``merge_sha`` must be the newest ledger row on its repository and
        integration branch (``not_head``) and ``failed`` or ``corrected``
        (``not_red``); ``unresolved`` is ``head_unsettled`` -- the ordinary
        reconciliation owns it. Unlike :meth:`recheck_stopped_failure`
        there is no cancelled-reason precondition: this is the operator's
        answer to a head whose CI was re-run green with no new merge.
        Read-only; the caller decides (only ``success`` may resolve)."""

        row = self._database.execute(
            "SELECT state, repository, integration_branch, candidate_sha, "
            "recorded_at, rowid FROM ci_merge_ledger "
            "WHERE project_key = ? AND merge_sha = ?",
            (project_key, merge_sha),
        ).fetchone()
        if row is None:
            raise StoppedFailureRefused(
                f"merged item {merge_sha!r} is not recorded in project "
                f"{project_key!r}",
                code="no_ledger_row",
            )
        head = self._newest_branch_row(
            project_key, str(row["repository"]), str(row["integration_branch"])
        )
        if head is not None and str(head["merge_sha"]) != merge_sha:
            raise StoppedFailureRefused(
                f"merged item {merge_sha!r} is not the newest merge of "
                f"{row['repository']} {row['integration_branch']}",
                code="not_head",
            )
        state = str(row["state"])
        if state == "unresolved":
            raise StoppedFailureRefused(
                f"head {merge_sha!r} in project {project_key!r} has not "
                "settled CI yet; ci-settle reconciles it",
                code="head_unsettled",
            )
        if state not in ("failed", "corrected"):
            raise StoppedFailureRefused(
                f"head {merge_sha!r} in project {project_key!r} is {state!r}, "
                "not red",
                code="not_red",
            )
        return self._reread_authorities(project_key, merge_sha, row)

    def resolve_integration_head_in(
        self,
        connection: Any,
        project_key: str,
        merge_sha: str,
        *,
        check: CiCheck,
        prior_state: str,
    ) -> None:
        """INFRA-578 packet 2(b): CAS a red run's head ``prior_state``
        (``failed`` or ``corrected``) -> ``resolved`` on the caller's
        transaction, journaling ``ci_window.integration_head_rechecked``.
        A ``resolved`` head closes every ``corrected`` row before it
        (:func:`~hermes_orchestrator.red_run.open_red_rows`). Refuses
        ``verdict_not_success`` for any non-success verdict and
        ``competing_mutation`` when the row moved; both write nothing."""

        if check.outcome != "success":
            raise StoppedFailureRefused(
                f"head {merge_sha!r} in project {project_key!r} re-read as "
                f"{check.outcome!r}, not success",
                code="verdict_not_success",
            )
        if prior_state not in ("failed", "corrected"):
            raise ValueError(f"not a red head state: {prior_state!r}")
        stamp = self._now().isoformat()
        cursor = connection.execute(
            "UPDATE ci_merge_ledger SET state = 'resolved', reason = ?, "
            "updated_at = ? WHERE project_key = ? AND merge_sha = ? "
            "AND state = ?",
            (sanitize_text(check.reason), stamp, project_key, merge_sha, prior_state),
        )
        if cursor.rowcount != 1:
            raise StoppedFailureRefused(
                f"head {merge_sha!r} in project {project_key!r} is no longer "
                f"{prior_state!r}; the head re-check was refused",
                code="competing_mutation",
            )
        self._events.append(
            connection,
            EventInput(
                event_type="ci_window.integration_head_rechecked",
                aggregate_type="ci_merge",
                aggregate_id=merge_sha,
                correlation_id=project_key,
                payload={
                    "project_key": project_key,
                    "merge_sha": merge_sha,
                    "prior_state": prior_state,
                    "reason": sanitize_text(check.reason),
                    "evidence": list(check.evidence),
                    "resolved_at": stamp,
                },
            ),
        )

    def reopen_dead_rework_failures(self, project_key: str) -> tuple[str, ...]:
        """INFRA-578 packet 2(a): re-open a red head whose rework died.

        :meth:`close_failure_for_rework` moves a failed row to
        ``corrected`` when a rework is admitted. If that rework is then
        withdrawn or its issue goes terminal, the repair lineage ends with
        no fix: the row keeps the red run open (the merge hold waits on
        it) while no ``failed`` row remains to raise a repair. Such a row
        is moved back to ``failed`` so the settlement tick registers (or
        re-arms) exactly one repair for it.

        A row qualifies only when all hold: it is ``corrected`` by a fable
        rework binding (no ``kind``; ``rework_sha`` and ``correction_id``
        present), it is still the newest merge on its repository and
        integration branch (a later merge answers for the branch itself),
        no live INFRA-375 escalated-origin ``ci_repair_custody`` row names
        it (that corrective is its repair in flight), it has a stored
        failure packet, the bound correction has a
        ``ci_failure`` lineage, and that lineage is no longer live
        (:meth:`_ci_correction_active`, which already treats a replacement
        whose fix is still in flight as live).

        The write is a compare-and-set on the exact ``correction_json``
        read, while ``corrected``: ``correction_json`` is cleared, the
        dead correction id moves from ``packet_json.correction_id`` to
        ``packet_json.reopened = {at, binding, correction_id}``, and one
        ``ci_merge_ledger.failure_reopened`` event is journaled. A lost
        race writes nothing. A replay finds the row ``failed`` and does
        nothing. Returns the re-opened merge shas."""

        rows = self._database.execute(
            "SELECT merge_sha, repository, integration_branch, recorded_at, "
            "rowid, packet_json, correction_json FROM ci_merge_ledger "
            "WHERE project_key = ? AND state = 'corrected' "
            "AND correction_json IS NOT NULL AND packet_json IS NOT NULL "
            "ORDER BY recorded_at, rowid",
            (project_key,),
        ).fetchall()
        reopened: list[str] = []
        for row in rows:
            binding = _decoded_packet(row["correction_json"])
            correction_id = binding.get("correction_id")
            rework_sha = binding.get("rework_sha")
            if (
                "kind" in binding
                or not isinstance(correction_id, str)
                or not correction_id
                or not isinstance(rework_sha, str)
                or not rework_sha
            ):
                continue
            head = self._newest_branch_row(
                project_key, str(row["repository"]), str(row["integration_branch"])
            )
            if head is not None and str(head["merge_sha"]) != str(row["merge_sha"]):
                continue
            if self._database.execute(
                "SELECT 1 FROM ci_repair_custody WHERE project_key = ? "
                "AND escalated_wake_merge_sha = ? "
                "AND state IN ('accepting', 'finalizing') LIMIT 1",
                (project_key, row["merge_sha"]),
            ).fetchone():
                # INFRA-375: a live escalated-origin custody row is this
                # merge's repair in flight (ci_repair_custody.LIVE_STATES).
                continue
            if not ci_repair_lineage_in(
                self._database, project_key=project_key, correction_id=correction_id
            ):
                continue
            if self._ci_correction_active(project_key, correction_id):
                continue
            merge_sha = str(row["merge_sha"])
            stamp = self._now().isoformat()
            marker = json.dumps(
                {"at": stamp, "binding": binding, "correction_id": correction_id},
                sort_keys=True,
                separators=(",", ":"),
            )
            reason = sanitize_text(
                f"re-opened: rework {rework_sha} for correction {correction_id} "
                "ended without a fix"
            )
            with self._database.transaction() as connection:
                cursor = connection.execute(
                    "UPDATE ci_merge_ledger SET state = 'failed', "
                    "correction_json = NULL, reason = ?, updated_at = ?, "
                    "packet_json = json_set(json_remove(packet_json, "
                    "'$.correction_id'), '$.reopened', json(?)) "
                    "WHERE project_key = ? AND merge_sha = ? "
                    "AND state = 'corrected' AND correction_json = ?",
                    (
                        reason,
                        stamp,
                        marker,
                        project_key,
                        merge_sha,
                        row["correction_json"],
                    ),
                )
                if cursor.rowcount != 1:
                    continue
                self._events.append(
                    connection,
                    EventInput(
                        event_type="ci_merge_ledger.failure_reopened",
                        aggregate_type="ci_merge",
                        aggregate_id=merge_sha,
                        correlation_id=project_key,
                        payload={
                            "project_key": project_key,
                            "merge_sha": merge_sha,
                            "correction_id": correction_id,
                            "rework_sha": rework_sha,
                            "reopened_at": stamp,
                        },
                    ),
                )
            reopened.append(merge_sha)
        return tuple(reopened)

    def reopened_at(self, project_key: str, merge_sha: str) -> str | None:
        """INFRA-578 packet 2(a): when :meth:`reopen_dead_rework_failures`
        last re-opened this ``failed`` row, or ``None``."""

        row = self._database.execute(
            "SELECT json_extract(packet_json, '$.reopened.at') AS at "
            "FROM ci_merge_ledger WHERE project_key = ? AND merge_sha = ? "
            "AND state = 'failed'",
            (project_key, merge_sha),
        ).fetchone()
        return None if row is None or row["at"] is None else str(row["at"])

    def failure_packet(
        self, project_key: str, merge_sha: str
    ) -> CorrectionPacket | None:
        """The decoded CircleCI failure packet stored for ``merge_sha``.

        Read by exact ledger identity only -- ``packet_json`` is written
        exactly once, the moment a merged item's CircleCI check fails
        (:meth:`_transition`), and is never cleared by a later state
        change (to ``corrected`` via a reviewer repair, a Fable rework,
        or a superseding successor). So this still answers correctly for
        a failure already closed one of those ways -- e.g. a QA
        rejection discovered well after the item moved on. ``None`` when
        the merge sha was never recorded or never failed.
        """

        row = self._database.execute(
            "SELECT packet_json FROM ci_merge_ledger "
            "WHERE project_key = ? AND merge_sha = ?",
            (project_key, merge_sha),
        ).fetchone()
        if row is None or row["packet_json"] is None:
            return None
        return _packet_from_dict(json.loads(str(row["packet_json"])))

    def failure_groups(
        self, project_key: str, merge_sha: str
    ) -> tuple[dict[str, Any], ...]:
        """INFRA-384 S1: the root-cause group packets stored for one merge.

        Read by exact ledger identity, like :meth:`failure_packet`;
        ``()`` when the merge never failed or failed before INFRA-384.
        """

        row = self._database.execute(
            "SELECT packet_json FROM ci_merge_ledger "
            "WHERE project_key = ? AND merge_sha = ?",
            (project_key, merge_sha),
        ).fetchone()
        return failure_group_packets(None if row is None else row["packet_json"])

    def failure_group_correction_packets(
        self, project_key: str, merge_sha: str
    ) -> tuple[CorrectionPacket, ...]:
        """INFRA-384 S2: one correction packet per root-cause group.

        ``()`` unless the stored failure has two or more groups; each
        packet carries its group's ``group_key`` and ``reproduction``.
        """

        groups = self.failure_groups(project_key, merge_sha)
        if len(groups) < 2:
            return ()
        return tuple(group_correction_packet(group) for group in groups)

    def surviving_group_keys(
        self, project_key: str, merge_sha: str
    ) -> frozenset[str]:
        """INFRA-384 S3: the failure groups that survived at least one
        repair (see :meth:`surviving_repair_counts`).
        ``frozenset()`` for a merge that repaired nothing or an ungrouped
        failure."""

        counts = self.surviving_repair_counts(project_key, merge_sha)
        return frozenset(key for key, count in counts.items() if count >= 1)

    def surviving_repair_counts(
        self, project_key: str, merge_sha: str
    ) -> dict[str, int]:
        """INFRA-384 S4: how many consecutive repairs each group survived.

        Walks the repair chain backwards from ``merge_sha``: each hop is
        the failed merge a ``reviewer_ci_repair`` (Merger) or Fable-rework
        (Builder) binding corrected INTO the current merge. A group's
        count is the number of consecutive ancestors whose failure has the
        same group -- the same ``group_key``, or one a Builder regroup
        folded into it (``member_keys``/``parent_key``). Group keys hash
        the signature only, so they compare across merges. Bounded by
        ``_MAX_LINEAGE_HOPS``; ``{}`` for an ungrouped failure.
        """

        groups = self.failure_groups(project_key, merge_sha)
        counts = {str(group.get("group_key")): 0 for group in groups}
        aliases = {
            str(group.get("group_key")): group_aliases(group) for group in groups
        }
        alive = set(counts)
        current = merge_sha
        visited = {merge_sha}
        for _ in range(_MAX_LINEAGE_HOPS):
            if not alive:
                break
            hop = self._repair_predecessor(project_key, current)
            if hop is None or hop[0] in visited:
                break
            predecessor, kind = hop
            visited.add(predecessor)
            # INFRA-384 critique finding 2: a group reconciled LATE into
            # a failure the Merger had already received was never part of
            # the Merger's repair, so it did not survive it.
            earlier = [
                group_aliases(group)
                for group in self.failure_groups(project_key, predecessor)
                if not (kind == "reviewer_ci_repair" and group.get("late") is True)
            ]
            for key in list(alive):
                matched = [each for each in earlier if each & aliases[key]]
                if not matched:
                    alive.discard(key)
                    continue
                counts[key] += 1
                for each in matched:
                    aliases[key] |= each
            current = predecessor
        return counts

    def _repair_predecessor(
        self, project_key: str, merge_sha: str
    ) -> tuple[str, str] | None:
        """``(failed_merge_sha, kind)``: the failed merge a Merger repair
        (``reviewer_ci_repair``) or a Builder rework (``fable_rework``)
        corrected into ``merge_sha``, or ``None``."""

        found = self._find_predecessor(
            project_key, merge_sha, kinds=("reviewer_ci_repair",)
        )
        if found is not None:
            return (found[1], "reviewer_ci_repair")
        rows = self._database.execute(
            "SELECT merge_sha FROM ci_merge_ledger WHERE project_key = ? "
            "AND state = 'corrected' AND correction_json IS NOT NULL "
            "AND merge_sha != ? ORDER BY recorded_at DESC, rowid DESC",
            (project_key, merge_sha),
        ).fetchall()
        for row in rows:
            successor = self._forward_successor_using(
                self._database, project_key, str(row["merge_sha"])
            )
            if successor == ("fable_rework", merge_sha):
                return (str(row["merge_sha"]), "fable_rework")
        return None

    def record_failure_correction_in(
        self, connection: Any, project_key: str, merge_sha: str, correction_id: str
    ) -> None:
        """INFRA-384 S4: bind a failed merge's stored packet to the
        ``ci_failure`` correction its Builder escalation created, on the
        caller's transaction, so a late failure and a Builder regroup can
        prove which correction they extend. Only a ``failed`` row with a
        packet is touched -- or, INFRA-578 packet 4, a ``corrected``
        Merger-routed red base, whose escalation
        (``ReviewService.escalate_ci_failure_in``) makes this correction
        the owner of the later merges it covers; any other row is left as
        it is."""

        connection.execute(
            "UPDATE ci_merge_ledger SET packet_json = "
            "json_set(packet_json, '$.correction_id', ?) "
            "WHERE project_key = ? AND merge_sha = ? "
            "AND state IN ('failed', 'corrected') "
            "AND packet_json IS NOT NULL",
            (correction_id, project_key, merge_sha),
        )

    def cover_by_red_base(self, project_key: str, merge_sha: str) -> RedBaseCoverage:
        """INFRA-578: record which of a failed merge's groups the red base's
        live Builder repair already owns, so one red base gets one repair.

        A CircleCI failure is superseded by every newer head
        (``successful_successor``), so each later merge onto a red base
        inherits the base's failing jobs and would otherwise raise its own
        wake and Builder correction for the same groups. This walks the
        ``successful_successor`` streak back from ``merge_sha`` (bounded by
        ``_MAX_LINEAGE_HOPS``). A group is covered when every predecessor
        back to an owner also failed that group (same ``group_key``, or a
        regroup alias), and the owner's stored ``correction_id`` names a
        ``ci_failure`` correction whose repair is still live in this
        project (:meth:`_ci_correction_active`: pending or acknowledged, or
        resolved by a fix still in flight). The earliest such owner is the
        base.

        The record lives in the row's own ``packet_json``:

        * all groups covered: the groups stay as they are and gain
          ``red_base = {base_merge_sha, covered}``. No repair is owed.
        * some covered: the stored groups become only the uncovered ones
          (the one-group top-level shape when one is left), so every
          existing reader repairs only the new jobs. ``red_base.original``
          keeps the full failure for later streak walks and re-evaluation.
        * none covered: the packet is the full failure with no
          ``red_base``. This also releases a stale record once the base
          repair is no longer live.

        Pure re-derivation: equal stored and derived packets write
        nothing, so a replay is a no-op. A write is a compare-and-set on
        the exact ``packet_json`` read here while the row is ``failed``,
        plus one ``ci_failure_groups.covered_by_red_base`` event. A lost
        race reports ``competing_mutation`` with zero writes.
        """

        row = self._database.execute(
            "SELECT state, packet_json FROM ci_merge_ledger "
            "WHERE project_key = ? AND merge_sha = ?",
            (project_key, merge_sha),
        ).fetchone()
        if row is None or row["state"] != "failed" or not row["packet_json"]:
            return RedBaseCoverage(merge_sha=merge_sha, code="ledger_not_failed")
        packet_json = str(row["packet_json"])
        decoded = _decoded_packet(packet_json)
        basis = _red_base_basis(decoded)
        groups = _packet_groups(basis)
        streak = self._red_base_streak(project_key, merge_sha)
        active: dict[str, bool] = {}
        in_custody: dict[str, bool] = {}
        #: group key -> (depth, owner merge sha, correction id); a ``None``
        #: correction id means the owner's live CI repair wake owns it.
        covered: dict[str, tuple[int, str, str | None]] = {}
        for group in groups:
            aliases = group_aliases(group)
            owner: tuple[int, str, str | None] | None = None
            for depth, (sha, full, current, correction_id) in enumerate(streak):
                matched = [each for each in full if each & aliases]
                if not matched:
                    break
                for each in matched:
                    aliases |= each
                if not any(each & aliases for each in current):
                    continue
                if correction_id:
                    if correction_id not in active:
                        active[correction_id] = self._ci_correction_active(
                            project_key, correction_id
                        )
                    if active[correction_id]:
                        owner = (depth, sha, correction_id)
                        continue
                # Packet 4: a Merger-routed base has no correction; its
                # CI_REPAIR wake is the owner while the Merger holds it.
                if sha not in in_custody:
                    in_custody[sha] = self._repair_wake_live(project_key, sha)
                if in_custody[sha]:
                    owner = (depth, sha, None)
            if owner is not None:
                covered[str(group["group_key"])] = owner
        uncovered = [
            group for group in groups if str(group["group_key"]) not in covered
        ]
        base = max(covered.values(), key=lambda each: each[0])[1] if covered else None
        record = {
            key: (
                {"merge_sha": sha, "correction_id": correction_id}
                if correction_id is not None
                else {"merge_sha": sha, "ci_repair_wake": sha}
            )
            for key, (_, sha, correction_id) in sorted(covered.items())
        }
        if not covered:
            target = basis
        elif not uncovered:
            target = {**basis, "red_base": {"base_merge_sha": base, "covered": record}}
        else:
            target = {
                **_packet_with_groups(basis, uncovered),
                "red_base": {
                    "base_merge_sha": base,
                    "covered": record,
                    "original": basis,
                },
            }
        result = RedBaseCoverage(
            merge_sha=merge_sha,
            base_merge_sha=base,
            covered=tuple(
                (key, sha, correction_id or "")
                for key, (_, sha, correction_id) in sorted(covered.items())
            ),
            uncovered_keys=tuple(str(group["group_key"]) for group in uncovered),
        )
        if target == decoded:
            return result
        with self._database.transaction() as connection:
            cursor = connection.execute(
                "UPDATE ci_merge_ledger SET packet_json = ?, updated_at = ? "
                "WHERE project_key = ? AND merge_sha = ? AND state = 'failed' "
                "AND packet_json = ?",
                (
                    json.dumps(target, sort_keys=True, separators=(",", ":")),
                    self._now().isoformat(),
                    project_key,
                    merge_sha,
                    packet_json,
                ),
            )
            if cursor.rowcount != 1:
                return RedBaseCoverage(merge_sha=merge_sha, code="competing_mutation")
            self._events.append(
                connection,
                EventInput(
                    event_type="ci_failure_groups.covered_by_red_base",
                    aggregate_type="ci_merge_ledger",
                    aggregate_id=merge_sha,
                    correlation_id=base,
                    payload={
                        "project_key": project_key,
                        "merge_sha": merge_sha,
                        "base_merge_sha": base,
                        "covered": record,
                        "before_keys": [
                            str(group.get("group_key"))
                            for group in _packet_groups(decoded)
                        ],
                        "after_keys": [
                            str(group.get("group_key"))
                            for group in _packet_groups(target)
                        ],
                    },
                ),
            )
        return dataclasses.replace(result, changed=True)

    def _red_base_streak(
        self, project_key: str, merge_sha: str
    ) -> list[tuple[str, list[set[str]], list[set[str]], str | None]]:
        """The ``successful_successor`` predecessors of ``merge_sha``,
        nearest first: ``(merge_sha, full group aliases, current group
        aliases, correction_id)`` each. "Full" includes the groups a
        red-base record set aside; "current" are the groups that row's
        own repair was asked to fix."""

        streak: list[tuple[str, list[set[str]], list[set[str]], str | None]] = []
        current = merge_sha
        visited = {merge_sha}
        for _ in range(_MAX_LINEAGE_HOPS):
            found = self._find_predecessor(
                project_key, current, kinds=("successful_successor",)
            )
            if found is None or found[1] in visited:
                break
            predecessor = found[1]
            visited.add(predecessor)
            row = self._database.execute(
                "SELECT packet_json FROM ci_merge_ledger "
                "WHERE project_key = ? AND merge_sha = ?",
                (project_key, predecessor),
            ).fetchone()
            decoded = _decoded_packet(None if row is None else row["packet_json"])
            correction_id = decoded.get("correction_id")
            full = _packet_groups(_red_base_basis(decoded))
            streak.append(
                (
                    predecessor,
                    [group_aliases(g) for g in full],
                    [group_aliases(g) for g in _packet_groups(decoded)],
                    correction_id if isinstance(correction_id, str) else None,
                )
            )
            current = predecessor
        return streak

    def _repair_wake_live(self, project_key: str, merge_sha: str) -> bool:
        """INFRA-578 packet 4: whether ``merge_sha``'s CI_REPAIR wake is
        still in the Merger's custody (``pending`` or ``delivered``). It
        ends when the Merger repairs or escalates it, or it is retired."""

        placeholders = ",".join("?" for _ in LIVE_REPAIR_WAKE_STATES)
        row = self._database.execute(
            "SELECT 1 FROM ci_repair_wakes WHERE project_key = ? "
            f"AND merge_sha = ? AND state IN ({placeholders})",
            (project_key, merge_sha, *LIVE_REPAIR_WAKE_STATES),
        ).fetchone()
        return row is not None

    def repair_wake_owner_shas(self, project_key: str) -> frozenset[str]:
        """INFRA-578 packet 4: every merge sha whose live CI_REPAIR wake a
        ``failed`` row's ``red_base.covered`` record names as its owner.
        ``CiSettlementTick`` keeps these wakes alive: the base row itself
        was superseded (``corrected``), but its repair still covers the
        later merges."""

        owners: set[str] = set()
        for item in self.failed_items(project_key):
            for sha, _state in repair_wake_owners(
                self._database, project_key, item.merge_sha
            ):
                if sha != item.merge_sha:
                    owners.add(sha)
        return frozenset(owners)

    def _ci_correction_active(self, project_key: str, correction_id: str) -> bool:
        """Whether ``correction_id`` is this project's ``ci_failure``
        correction and its repair lineage is still live.

        The lineage (:func:`~hermes_orchestrator.lead_outbox.
        ci_repair_lineage_in`) is the correction and every review
        correction continuing it: a fix returned by the Reviewer continues
        in the correction it was returned with, on the same issue and
        branch. It is live while its last step is pending or acknowledged,
        or was retired at the review handoff of a replacement candidate
        whose fix is still in flight (:meth:`_fix_in_flight`: its review
        has not settled without merging, and it has no ``ci_merge_ledger``
        row whose CI settled). It ends only when the last step ended
        without a fix (resolved by recovery: the issue went terminal, a CI
        repair custody took it, or it was withdrawn), or the fix settled:
        once the fix's own merge row leaves ``'unresolved'`` it is the new
        head and answers for itself -- green settles the streak, red raises
        its own failure.
        """

        return ci_correction_repair_live(
            self._database, project_key=project_key, correction_id=correction_id
        )

    def red_run_items(
        self, project_key: str, *, repository: str, integration_branch: str
    ) -> tuple[UnresolvedMerge, ...]:
        """INFRA-578: the merges of this repository's integration branch
        whose red CI run is still open, in recording order.

        That is every ``failed`` row, and every ``corrected`` row with no
        ``resolved`` row recorded after it on the same repository and
        branch. ``corrected`` closes a row for its repair (a rework admitted,
        a successor or corrective merge bound) long before that repair
        lands green; only a later green merge proves the branch head green
        again. Read-only."""

        rows = open_red_rows(
            self._database,
            project_key=project_key,
            repository=repository,
            integration_branch=integration_branch,
        )
        return tuple(
            UnresolvedMerge(
                project_key=str(row["project_key"]),
                repository=str(row["repository"]),
                pr_number=int(row["pr_number"]),
                merge_sha=str(row["merge_sha"]),
                integration_branch=str(row["integration_branch"]),
                candidate_sha=str(row["candidate_sha"]),
                candidate_branch=str(row["candidate_branch"]),
                recorded_at=str(row["recorded_at"]),
            )
            for row in rows
        )

    def repair_correction_ids(
        self, project_key: str, merge_sha: str
    ) -> tuple[str, ...]:
        """INFRA-578: the ``ci_failure`` corrections that own a red merge's
        repair: the row's own stored ``correction_id``, the correction its
        closing binding names (``correction_json``, written when
        :meth:`close_failure_for_rework` moves it to ``corrected``), and
        every red-base owner's correction its ``red_base.covered`` record
        names."""

        return shared_repair_correction_ids(self._database, project_key, merge_sha)

    def _fix_in_flight(self, project_key: str, candidate_sha: str) -> bool:
        """INFRA-578: whether a replacement candidate's review or merge has
        not settled yet (see :meth:`_ci_correction_active`)."""

        return _fix_in_flight_in(self._database, project_key, candidate_sha)

    def late_failure_candidates(
        self, project_key: str
    ) -> tuple[UnresolvedMerge, ...]:
        """INFRA-384 S4: ``failed`` merges with an authority that had no
        terminal result when the failure was recorded. One local query
        per failed row; asks no provider."""

        return tuple(
            item
            for item in self.failed_items(project_key)
            if _pending_authorities(self._packet_json(project_key, item.merge_sha))
        )

    def read_late_failures(
        self, project_key: str, item: UnresolvedMerge
    ) -> LateFailureRead | None:
        """Read every still-pending authority of one failed merge once.

        No ledger write, and no ``ci_merge_ledger`` row is touched here.
        Correction 804a4112 packet 5: a pending CircleCI authority is
        routed through the exact continuation/ceiling/observation-failure
        helpers the main reconcile uses (:meth:`_reconcile`) instead of a
        separate unbounded read -- the stored lookup continuation is
        looked up and resumed from, the INFRA-333 cumulative page ceiling
        is enforced BEFORE the provider is ever called again, and a
        ``CircleCiHistoryExhausted`` bound exhaustion or any other
        ``CircleCiError``/``GitHubError`` is journaled as this item's
        observation error (each such helper call is its own durable
        transaction, exactly like the main reconcile's) instead of being
        silently retried. That authority stays pending for the next tick.
        ``None`` when nothing is pending."""

        packet_json = self._packet_json(project_key, item.merge_sha)
        pending = _pending_authorities(packet_json)
        if packet_json is None or not pending:
            return None
        checks: list[tuple[str, CiCheck]] = []
        for provider in pending:
            port = self._provider_port(provider)
            kwargs: dict[str, Any] = {}
            stored_continuation: tuple[str, int] | None = None
            if provider == "circleci":
                stored_continuation = self.lookup_continuation(
                    project_key,
                    item.merge_sha,
                    provider,
                    item.integration_branch,
                    item.merge_sha,
                )
                pages_fetched_so_far = (
                    stored_continuation[1] if stored_continuation is not None else 0
                )
                remaining_budget = self._ci_lookup_max_pages - pages_fetched_so_far
                if remaining_budget <= 0:
                    token_repr = (
                        stored_continuation[0]
                        if stored_continuation is not None
                        else None
                    )
                    self._record_observation_failure(
                        project_key,
                        item.merge_sha,
                        provider,
                        "CircleCI pipeline history lookup ceiling "
                        f"reached: {pages_fetched_so_far} pages "
                        "searched "
                        f"(ci_lookup_max_pages={self._ci_lookup_max_pages}); "
                        f"continuation token {token_repr!r} preserved; "
                        "raise ci_lookup_max_pages to search further",
                    )
                    continue
                if stored_continuation is not None:
                    kwargs["start_page_token"] = stored_continuation[0]
                if _port_supports_max_pages(port):
                    kwargs["max_pages"] = remaining_budget
            try:
                check = port.check(
                    self._provider_slug(provider, item.repository),
                    item.integration_branch,
                    self._provider_sha(
                        provider, item.merge_sha, item.candidate_sha
                    ),
                    **kwargs,
                )
            except CircleCiHistoryExhausted as error:
                previously_fetched = (
                    stored_continuation[1] if stored_continuation is not None else 0
                )
                total_fetched = previously_fetched + error.pages_fetched
                recorded_continuation = self._record_lookup_continuation(
                    project_key,
                    item.merge_sha,
                    provider,
                    item.integration_branch,
                    item.merge_sha,
                    error.page_token,
                    total_fetched,
                    guard=None,
                    expected_prior=stored_continuation,
                )
                if not recorded_continuation:
                    continue
                if total_fetched >= self._ci_lookup_max_pages:
                    self._record_observation_failure(
                        project_key,
                        item.merge_sha,
                        provider,
                        "CircleCI pipeline history lookup ceiling "
                        f"reached: {total_fetched} pages searched "
                        f"(ci_lookup_max_pages={self._ci_lookup_max_pages}); "
                        "raise ci_lookup_max_pages to search further",
                    )
                else:
                    self._record_observation_failure(
                        project_key, item.merge_sha, provider, str(error)
                    )
                continue
            except (CircleCiError, GitHubError) as error:
                self._record_observation_failure(
                    project_key, item.merge_sha, provider, str(error)
                )
                continue
            if provider == "circleci" and stored_continuation is not None:
                # The search converged without exhausting the bound:
                # nothing is left to resume from a stale continuation.
                # A refused clear means a competing reconciliation
                # already advanced this identity's continuation past
                # what this attempt observed; that view is stale and
                # this check is discarded rather than folded in below.
                cleared = self._clear_lookup_continuation(
                    project_key,
                    item.merge_sha,
                    provider,
                    item.integration_branch,
                    item.merge_sha,
                    guard=None,
                    expected_prior=stored_continuation,
                )
                if not cleared:
                    continue
            checks.append((provider, self._graced(check, item.recorded_at)))
        return LateFailureRead(
            merge_sha=item.merge_sha, packet_json=packet_json, checks=tuple(checks)
        )

    def merge_late_failures_in(
        self, connection: Any, project_key: str, read: LateFailureRead
    ) -> LateFailureMerge | None:
        """Fold a late authority result into the stored failure, atomically.

        A late failure's groups are appended to the stored groups (a
        one-group failure becomes ``failure_groups``); a group whose key
        is already stored is not duplicated. A terminal result (failure
        or success) removes its authority from ``pending_authorities``.
        The write is a compare-and-set on the exact ``packet_json`` the
        providers were read for and journals
        ``ci_failure_groups.late_failure_reconciled``. ``None`` -- zero
        writes -- when no authority reached a terminal result, the row is
        no longer ``failed``, or its packet changed since the read.
        """

        row = connection.execute(
            "SELECT * FROM ci_merge_ledger WHERE project_key = ? "
            "AND merge_sha = ?",
            (project_key, read.merge_sha),
        ).fetchone()
        if (
            row is None
            or row["state"] != "failed"
            or row["packet_json"] != read.packet_json
        ):
            return None
        terminal = [
            (provider, check)
            for provider, check in read.checks
            if check.outcome in ("failure", "success")
        ]
        if not terminal:
            return None
        decoded = _decoded_packet(read.packet_json)
        item = UnresolvedMerge(
            project_key=project_key,
            repository=str(row["repository"]),
            pr_number=int(row["pr_number"]),
            merge_sha=read.merge_sha,
            integration_branch=str(row["integration_branch"]),
            candidate_sha=str(row["candidate_sha"]),
            candidate_branch=str(row["candidate_branch"]),
            recorded_at=str(row["recorded_at"]),
        )
        existing = [dict(group) for group in failure_group_packets(read.packet_json)]
        if "failure_groups" not in decoded and existing:
            existing = [_standalone_group_entry(decoded, read.merge_sha)]
        known = set().union(*(group_aliases(group) for group in existing))
        late = [(p, c) for p, c in terminal if c.outcome == "failure"]
        # INFRA-384 critique finding 2: a late group is marked, so the
        # repair cap never counts it as surviving a Merger repair of the
        # failure it joined after delivery (surviving_repair_counts).
        added = [
            {**entry, "late": True}
            for entry in _failure_group_entries(item, late)
            if entry["group_key"] not in known
        ]
        resolved = tuple(provider for provider, _ in terminal)
        updated = dict(decoded)
        remaining = [
            p for p in _pending_authorities(read.packet_json) if p not in resolved
        ]
        if remaining:
            updated["pending_authorities"] = remaining
        else:
            updated.pop("pending_authorities", None)
        if added:
            updated["failure_groups"] = [*existing, *added]
        cursor = connection.execute(
            "UPDATE ci_merge_ledger SET packet_json = ?, updated_at = ? "
            "WHERE project_key = ? AND merge_sha = ? AND state = 'failed' "
            "AND packet_json = ?",
            (
                json.dumps(updated, sort_keys=True, separators=(",", ":")),
                self._now().isoformat(),
                project_key,
                read.merge_sha,
                read.packet_json,
            ),
        )
        if cursor.rowcount != 1:
            return None
        correction_id = decoded.get("correction_id")
        correction_id = correction_id if isinstance(correction_id, str) else None
        self._events.append(
            connection,
            EventInput(
                event_type="ci_failure_groups.late_failure_reconciled",
                aggregate_type="ci_merge_ledger",
                aggregate_id=read.merge_sha,
                payload={
                    "project_key": project_key,
                    "merge_sha": read.merge_sha,
                    "added_group_keys": [entry["group_key"] for entry in added],
                    "resolved_authorities": list(resolved),
                    "pending_authorities": remaining,
                    "correction_id": correction_id,
                },
            ),
        )
        return LateFailureMerge(
            merge_sha=read.merge_sha,
            added_groups=tuple(added),
            resolved_authorities=resolved,
            correction_id=correction_id,
        )

    def regroup_failure_in(
        self,
        connection: Any,
        project_key: str,
        merge_sha: str,
        *,
        correction_id: str,
        expected_keys: tuple[str, ...],
        merge: tuple[str, ...] = (),
        split: str | None = None,
        parts: tuple[tuple[int, ...], ...] = (),
        reason: str,
    ) -> FailureRegroup:
        """INFRA-384 S4: the Builder merges or splits stored failure groups.

        Exactly one of ``merge`` (two or more current keys become one
        group whose ``member_keys`` name them) or ``split`` + ``parts``
        (one group's ``required_tests`` partitioned by index into two or
        more groups, each naming its ``parent_key``). New keys are pure
        functions of the input, so the same request always derives the
        same groups.

        Identity checks, all before any write: the row is ``failed``
        (``ledger_not_failed``); its stored ``correction_id`` equals
        ``correction_id`` (``correction_mismatch``); ``expected_keys``
        equals the current keys (``stale_groups``). A request whose
        digest was already applied and whose result is still current
        replays with zero writes. The write is a compare-and-set on the
        exact ``packet_json`` read here plus one
        ``ci_failure_groups.regrouped`` event.
        """

        if not reason.strip():
            raise FailureRegroupRefused(
                "a regroup reason is required", code="invalid_regroup"
            )
        if bool(merge) == (split is not None):
            raise FailureRegroupRefused(
                "name exactly one of a merge or a split", code="invalid_regroup"
            )
        request = {
            "project_key": project_key,
            "merge_sha": merge_sha,
            "correction_id": correction_id,
            "expected_keys": sorted(expected_keys),
            "merge": sorted(merge),
            "split": split,
            "parts": [list(part) for part in parts],
        }
        digest = hashlib.sha256(
            json.dumps(request, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()
        row = connection.execute(
            "SELECT state, packet_json FROM ci_merge_ledger "
            "WHERE project_key = ? AND merge_sha = ?",
            (project_key, merge_sha),
        ).fetchone()
        if row is None or row["state"] != "failed" or not row["packet_json"]:
            raise FailureRegroupRefused(
                f"merge {merge_sha!r} in project {project_key!r} is not a "
                "failed CI item; regroup refused",
                code="ledger_not_failed",
            )
        packet_json = str(row["packet_json"])
        decoded = _decoded_packet(packet_json)
        if decoded.get("correction_id") != correction_id:
            raise FailureRegroupRefused(
                f"merge {merge_sha!r} is bound to correction "
                f"{decoded.get('correction_id')!r}, not {correction_id!r}; "
                "regroup refused",
                code="correction_mismatch",
            )
        groups = [dict(group) for group in failure_group_packets(packet_json)]
        if "failure_groups" not in decoded and groups:
            groups = [_standalone_group_entry(decoded, merge_sha)]
        current = tuple(str(group["group_key"]) for group in groups)
        applied = connection.execute(
            "SELECT payload_json FROM events WHERE event_type = "
            "'ci_failure_groups.regrouped' AND aggregate_type = "
            "'ci_merge_ledger' AND aggregate_id = ? "
            "AND json_extract(payload_json, '$.request_digest') = ? "
            "ORDER BY sequence DESC LIMIT 1",
            (merge_sha, digest),
        ).fetchone()
        if applied is not None:
            payload = json.loads(str(applied["payload_json"]))
            if sorted(payload.get("after_keys", [])) == sorted(current):
                return FailureRegroup(
                    merge_sha=merge_sha,
                    correction_id=correction_id,
                    before_keys=tuple(payload.get("before_keys", [])),
                    after_keys=current,
                    new_groups=(),
                    replayed=True,
                )
        if sorted(expected_keys) != sorted(current):
            raise FailureRegroupRefused(
                f"merge {merge_sha!r} now has groups {sorted(current)}, not "
                f"{sorted(expected_keys)}; regroup refused",
                code="stale_groups",
            )
        by_key = {str(group["group_key"]): group for group in groups}
        if merge:
            if len(set(merge)) < 2 or not set(merge) <= set(by_key):
                raise FailureRegroupRefused(
                    "a merge names two or more distinct current group keys",
                    code="invalid_regroup",
                )
            created = [
                _merged_group_entry([by_key[key] for key in current if key in merge])
            ]
            first = next(index for index, key in enumerate(current) if key in merge)
            kept = [group for group in groups if str(group["group_key"]) not in merge]
            result = [*kept[:first], *created, *kept[first:]]
        else:
            parent = by_key.get(str(split))
            tests = list(parent.get("required_tests", [])) if parent else []
            indexes = sorted(index for part in parts for index in part)
            if (
                parent is None
                or len(parts) < 2
                or any(not part for part in parts)
                or indexes != list(range(len(tests)))
            ):
                raise FailureRegroupRefused(
                    "a split partitions every required test index of one "
                    "current group into two or more non-empty parts",
                    code="invalid_regroup",
                )
            created = [
                _split_group_entry(parent, [str(tests[index]) for index in part])
                for part in parts
            ]
            at = current.index(str(split))
            result = [*groups[:at], *created, *groups[at + 1 :]]
        after = tuple(str(group["group_key"]) for group in result)
        if len(set(after)) != len(after):
            raise FailureRegroupRefused(
                "the regroup would store a duplicate group key",
                code="invalid_regroup",
            )
        updated = dict(decoded)
        updated["failure_groups"] = result
        cursor = connection.execute(
            "UPDATE ci_merge_ledger SET packet_json = ?, updated_at = ? "
            "WHERE project_key = ? AND merge_sha = ? AND state = 'failed' "
            "AND packet_json = ?",
            (
                json.dumps(updated, sort_keys=True, separators=(",", ":")),
                self._now().isoformat(),
                project_key,
                merge_sha,
                packet_json,
            ),
        )
        if cursor.rowcount != 1:
            raise FailureRegroupRefused(
                f"merge {merge_sha!r} changed during the regroup",
                code="competing_mutation",
            )
        self._events.append(
            connection,
            EventInput(
                event_type="ci_failure_groups.regrouped",
                aggregate_type="ci_merge_ledger",
                aggregate_id=merge_sha,
                correlation_id=correction_id,
                payload={
                    "project_key": project_key,
                    "merge_sha": merge_sha,
                    "correction_id": correction_id,
                    "operation": "merge" if merge else "split",
                    "request_digest": digest,
                    "before_keys": list(current),
                    "after_keys": list(after),
                    "created_keys": [str(group["group_key"]) for group in created],
                    "reason": sanitize_text(reason, 400),
                },
            ),
        )
        return FailureRegroup(
            merge_sha=merge_sha,
            correction_id=correction_id,
            before_keys=current,
            after_keys=after,
            new_groups=tuple(created),
            replayed=False,
        )

    def reassessed_packets(
        self,
        project_key: str,
        merge_sha: str,
        packets: tuple[CorrectionPacket, ...],
    ) -> tuple[CorrectionPacket, ...]:
        """INFRA-384 S4: mark every packet of a group that survived a
        repair as a root-cause reassessment.

        The packet's evidence, tests and reproduction are this merge's
        own fresh failure -- the stale evidence of the earlier merges is
        never carried -- under the same ``group_key``; only
        ``required_correction`` gains the reassessment instruction and
        the survival count. A packet without a group (one-group failure)
        takes the stored single group's key. Other packets are returned
        unchanged.
        """

        counts = self.surviving_repair_counts(project_key, merge_sha)
        single = next(iter(counts)) if len(counts) == 1 else None
        result: list[CorrectionPacket] = []
        for packet in packets:
            key = packet.group_key or single
            count = counts.get(key or "", 0)
            if count < 1:
                result.append(packet)
                continue
            result.append(
                dataclasses.replace(
                    packet,
                    required_correction=sanitize_text(
                        f"Reassess the root cause: failure group {key} "
                        f"failed again after {count} repair(s); the evidence "
                        f"is from merge {merge_sha}. "
                        f"{packet.required_correction}",
                        400,
                    ),
                )
            )
        return tuple(result)

    def _packet_json(self, project_key: str, merge_sha: str) -> str | None:
        row = self._database.execute(
            "SELECT packet_json FROM ci_merge_ledger "
            "WHERE project_key = ? AND merge_sha = ?",
            (project_key, merge_sha),
        ).fetchone()
        if row is None or row["packet_json"] is None:
            return None
        return str(row["packet_json"])

    def prove_origin_pr_checks_failed(
        self, project_key: str, merge_sha: str
    ) -> ProvenOriginFailure | None:
        """INFRA-550 correction ce026a94 packet 1: re-read ONE named
        merge's own pull-request checks.

        Read-only. Returns a :class:`ProvenOriginFailure` only when every
        one of these holds: the ledger row for ``merge_sha`` is
        ``unresolved`` or ``resolved``; the project declares the
        ``github_pull_request`` authority and its port is wired; and that
        port's :meth:`check` on the row's PR head (``candidate_sha``)
        returns ``failure``. Anything else -- passing, pending or
        unreadable checks, another state, another project -- is ``None``
        and nothing is written (not even an observation diagnostic): the
        caller then refuses exactly as before.
        """

        row = self._database.execute(
            "SELECT project_key, repository, pr_number, merge_sha, "
            "integration_branch, candidate_sha, candidate_branch, "
            "recorded_at, state FROM ci_merge_ledger "
            "WHERE project_key = ? AND merge_sha = ? "
            "AND state IN ('unresolved', 'resolved')",
            (project_key, merge_sha),
        ).fetchone()
        if row is None:
            return None
        authorities = _normalize_authorities(
            self._ci_policy(project_key), project_key
        )
        if (
            "github_pull_request" not in authorities
            or self._pull_request_status is None
        ):
            return None
        item = UnresolvedMerge(
            project_key=str(row["project_key"]),
            repository=str(row["repository"]),
            pr_number=int(row["pr_number"]),
            merge_sha=str(row["merge_sha"]),
            integration_branch=str(row["integration_branch"]),
            candidate_sha=str(row["candidate_sha"]),
            candidate_branch=str(row["candidate_branch"]),
            recorded_at=str(row["recorded_at"]),
        )
        provider = "github_pull_request"
        try:
            check = self._pull_request_status.check(
                self._provider_slug(provider, item.repository),
                item.integration_branch,
                self._provider_sha(provider, item.merge_sha, item.candidate_sha),
            )
        except GitHubError:
            return None
        if check.outcome != "failure":
            return None
        fields = _failure_group_fields(item, [(provider, check)])
        prior_state = str(row["state"])
        if prior_state == "unresolved":
            pending = [p for p in authorities if p != provider]
            if pending:
                fields["pending_authorities"] = pending
        packet_json = json.dumps(
            {
                **_packet_to_dict(
                    _failure_packet(item, check, provider=provider)
                ),
                **fields,
            },
            sort_keys=True,
            separators=(",", ":"),
        )
        return ProvenOriginFailure(
            project_key=project_key,
            merge_sha=item.merge_sha,
            prior_state=prior_state,
            reason=sanitize_text(check.reason),
            packet_json=packet_json,
        )

    def prove_post_merge_ab_regression_in(
        self,
        connection: Any,
        project_key: str,
        merge_sha: str,
        *,
        reason: str,
        evidence: tuple[str, ...],
    ) -> ProvenOriginFailure | None:
        """INFRA-551: a post-merge A/B regression of ``merge_sha``, as the
        same :class:`ProvenOriginFailure` INFRA-550 records a merged pull
        request's own failed checks with -- provider ``post_merge_ab``.

        Read on the CALLER's connection (inside its IMMEDIATE
        transaction, so the prior state cannot move before
        :meth:`record_origin_failure_in` CASes it). ``None`` when the row
        is no longer ``unresolved`` or ``resolved`` (already failed or
        corrected: the caller records its A/B result and routes nothing).
        From ``unresolved`` every configured authority is still pending,
        so :meth:`read_late_failures` keeps reading them and folds their
        own failures into this one, exactly as for INFRA-550.
        """

        row = connection.execute(
            "SELECT project_key, repository, pr_number, merge_sha, "
            "integration_branch, candidate_sha, candidate_branch, "
            "recorded_at, state FROM ci_merge_ledger "
            "WHERE project_key = ? AND merge_sha = ? "
            "AND state IN ('unresolved', 'resolved')",
            (project_key, merge_sha),
        ).fetchone()
        if row is None:
            return None
        item = UnresolvedMerge(
            project_key=str(row["project_key"]),
            repository=str(row["repository"]),
            pr_number=int(row["pr_number"]),
            merge_sha=str(row["merge_sha"]),
            integration_branch=str(row["integration_branch"]),
            candidate_sha=str(row["candidate_sha"]),
            candidate_branch=str(row["candidate_branch"]),
            recorded_at=str(row["recorded_at"]),
        )
        provider = "post_merge_ab"
        check = CiCheck(
            outcome="failure",
            reason=sanitize_text(reason),
            evidence=tuple(sanitize_text(each, 400) for each in evidence),
        )
        fields = _failure_group_fields(item, [(provider, check)])
        prior_state = str(row["state"])
        if prior_state == "unresolved":
            pending = list(
                _normalize_authorities(self._ci_policy(project_key), project_key)
            )
            if pending:
                fields["pending_authorities"] = pending
        packet_json = json.dumps(
            {
                **_packet_to_dict(_failure_packet(item, check, provider=provider)),
                **fields,
            },
            sort_keys=True,
            separators=(",", ":"),
        )
        return ProvenOriginFailure(
            project_key=project_key,
            merge_sha=item.merge_sha,
            prior_state=prior_state,
            reason=sanitize_text(reason),
            packet_json=packet_json,
            provider=provider,
        )

    def record_origin_failure_in(
        self, connection: Any, proof: ProvenOriginFailure
    ) -> bool:
        """Record a :class:`ProvenOriginFailure` on the CALLER's
        connection: CAS the row ``proof.prior_state`` -> ``failed`` with
        the proven packet, and journal one
        ``ci_window.origin_failure_recorded`` event. Returns False (and
        writes nothing) when the row is no longer in ``prior_state`` --
        a concurrent reconciliation won, and the caller's ordinary
        checks decide from the committed state instead.
        """

        cursor = connection.execute(
            "UPDATE ci_merge_ledger SET state = 'failed', reason = ?, "
            "packet_json = ?, updated_at = ? WHERE project_key = ? "
            "AND merge_sha = ? AND state = ?",
            (
                proof.reason,
                proof.packet_json,
                self._now().isoformat(),
                proof.project_key,
                proof.merge_sha,
                proof.prior_state,
            ),
        )
        if cursor.rowcount != 1:
            return False
        self._events.append(
            connection,
            EventInput(
                event_type="ci_window.origin_failure_recorded",
                aggregate_type="ci_merge_ledger",
                aggregate_id=proof.merge_sha,
                payload={
                    "project_key": proof.project_key,
                    "merge_sha": proof.merge_sha,
                    "provider": proof.provider,
                    "prior_state": proof.prior_state,
                    "reason": proof.reason,
                },
            ),
        )
        return True

    def bind_reviewer_repair_in(
        self,
        connection: Any,
        project_key: str,
        *,
        failed_merge_sha: str,
        corrective: ProvenMerge,
    ) -> None:
        """Bind Sol's own corrective merge to a failed item, atomically.

        INFRA-249 (A2): runs entirely on the CALLER's own connection --
        this never opens its own transaction -- so ``hermes-orchestrator
        ci-repair-merged`` can record the corrective merge and close the
        failure it repairs as one all-or-nothing write, alongside its
        own CAS of the repair wake to ``repaired``.

        Every refusal below is proven, and the ledger touched, BEFORE
        ``corrective`` is inserted anywhere -- a refusal here is always
        zero writes (the caller's own transaction then rolls back
        whatever this call itself wrote, so even a refusal raised after
        the insert -- the CAS race guard at the very end -- never
        leaves an orphan ledger row):

        * ``corrective.merge_sha == failed_merge_sha`` (a merge cannot
          repair itself);
        * ``failed_merge_sha`` does not name a currently ``failed`` row;
        * ``corrective.candidate_sha`` or ``corrective.pr_number``
          equals the failed row's own -- naming the SAME reviewed work
          or pull request as its own fix proves nothing;
        * binding ``corrective`` here would let a forward walk of
          ``correction_json`` links (see :meth:`repair_successor`),
          started at ``corrective.merge_sha`` and bounded to
          :data:`_MAX_LINEAGE_HOPS` hops, reach ``failed_merge_sha`` --
          a cycle in the custody chain;
        * ``corrective.merge_sha`` is already recorded in the ledger at
          all, in ANY state -- under a different identity (the prior
          rule) or the identical one. A merge sha that already has its
          own ledger row -- an ordinary merge, a failed item, or
          already someone else's corrective/successor -- can never
          ALSO be freshly recorded as the fix for a different failure;
          a merge is a corrective at most once.

        Only once every one of those holds does ``corrective`` get
        inserted as a fresh ``unresolved`` ledger row and the named
        ``failed`` row CASed to ``corrected`` with a ``correction_json``
        binding of kind ``reviewer_ci_repair`` naming the corrective
        merge sha and PR number -- the exact shape
        :meth:`ReviewService.settle_ci_outcomes` (reviews.py) follows to
        find the resolved head this failure settles under, and the
        shape :meth:`repair_successor` follows for any later lineage
        walk. The closing CAS's rowcount must still be exactly 1: a
        failed row concurrently superseded, corrected, or gone refuses
        with ``ValueError`` here too, writing nothing durable once the
        caller's transaction rolls back.
        """

        if corrective.project_key != project_key:
            raise ValueError(
                "corrective merge belongs to a different project than "
                f"{project_key!r}"
            )
        if corrective.merge_sha == failed_merge_sha:
            raise ValueError(
                "a merge cannot be recorded as its own corrective "
                f"({failed_merge_sha!r})"
            )
        failed_row = connection.execute(
            "SELECT candidate_sha, pr_number FROM ci_merge_ledger "
            "WHERE project_key = ? AND merge_sha = ? AND state = 'failed'",
            (project_key, failed_merge_sha),
        ).fetchone()
        if failed_row is None:
            raise CiRepairLedgerStateRefused(
                f"merged item {failed_merge_sha!r} in project "
                f"{project_key!r} is not a failed CI item; the "
                "reviewer-repair binding was refused"
            )
        self._ensure_corrective_distinct_from_origin(
            corrective, failed_row, origin_label="failed item"
        )
        self._ensure_no_repair_cycle(
            connection, project_key, corrective.merge_sha, failed_merge_sha
        )
        stamp = self._now().isoformat()
        self._insert_corrective_row_in(connection, corrective, stamp)
        binding = json.dumps(
            {
                "kind": "reviewer_ci_repair",
                "corrective_merge_sha": corrective.merge_sha,
                "pr_number": corrective.pr_number,
            },
            sort_keys=True,
            separators=(",", ":"),
        )
        cursor = connection.execute(
            "UPDATE ci_merge_ledger SET state = 'corrected', "
            "correction_json = ?, updated_at = ? WHERE project_key = ? "
            "AND merge_sha = ? AND state = 'failed'",
            (binding, stamp, project_key, failed_merge_sha),
        )
        if cursor.rowcount != 1:
            raise CiRepairLedgerStateRefused(
                f"merged item {failed_merge_sha!r} in project "
                f"{project_key!r} is not a failed CI item; the "
                "reviewer-repair binding was refused"
            )

    def _ensure_corrective_distinct_from_origin(
        self, corrective: ProvenMerge, origin_row: Any, *, origin_label: str
    ) -> None:
        """Shared by :meth:`bind_reviewer_repair_in` and
        :meth:`bind_custody_repair_in`: naming the origin's own reviewed
        candidate sha or pull request as its own fix proves nothing.
        ``origin_label`` only changes the wording (``"failed item"`` vs
        ``"unresolved item"``); the check itself is identical."""

        if corrective.candidate_sha == origin_row["candidate_sha"]:
            raise ValueError(
                "corrective merge reviews the same candidate sha "
                f"({corrective.candidate_sha!r}) as the {origin_label}; "
                "that proves nothing was corrected"
            )
        if corrective.pr_number == origin_row["pr_number"]:
            raise ValueError(
                "corrective merge is the same pull request "
                f"(#{corrective.pr_number}) as the {origin_label}; "
                "that proves nothing was corrected"
            )

    def _ensure_no_repair_cycle(
        self,
        connection: Any,
        project_key: str,
        corrective_merge_sha: str,
        origin_merge_sha: str,
    ) -> None:
        """Shared cycle guard: binding ``corrective_merge_sha`` as
        ``origin_merge_sha``'s corrective must never let a forward walk
        of ``correction_json`` links, started at ``corrective_merge_sha``,
        reach back to ``origin_merge_sha`` (see :meth:`_reaches_forward`
        and :meth:`repair_successor`)."""

        if self._reaches_forward(
            connection, project_key, corrective_merge_sha, origin_merge_sha
        ):
            raise ValueError(
                f"binding {corrective_merge_sha!r} as the corrective for "
                f"{origin_merge_sha!r} would create a cyclic repair "
                "lineage"
            )

    def _insert_corrective_row_in(
        self, connection: Any, corrective: ProvenMerge, stamp: str
    ) -> None:
        """Shared by :meth:`bind_reviewer_repair_in` and
        :meth:`bind_custody_repair_in`: insert ``corrective`` as a fresh
        ``unresolved`` ledger row, refusing -- before any write -- a
        merge sha already recorded in the ledger at all, in ANY state,
        whether under a different identity or the identical one. A
        merge is a corrective at most once."""

        existing = connection.execute(
            "SELECT repository, pr_number, integration_branch, "
            "candidate_sha, candidate_branch "
            "FROM ci_merge_ledger WHERE project_key = ? AND merge_sha = ?",
            (corrective.project_key, corrective.merge_sha),
        ).fetchone()
        if existing is not None:
            if (
                existing["repository"] != corrective.repository
                or existing["pr_number"] != corrective.pr_number
                or existing["integration_branch"] != corrective.integration_branch
                or existing["candidate_sha"] != corrective.candidate_sha
                or existing["candidate_branch"] != corrective.candidate_branch
            ):
                raise ValueError(
                    "merge SHA is already recorded with a different identity"
                )
            raise ValueError(
                f"merge sha {corrective.merge_sha!r} is already recorded "
                "in the ledger; a merge cannot be used as a corrective "
                "twice"
            )
        try:
            connection.execute(
                "INSERT INTO ci_merge_ledger("
                "project_key, merge_sha, repository, pr_number, "
                "integration_branch, candidate_sha, candidate_branch, "
                "state, reason, packet_json, recorded_at, updated_at"
                ") VALUES (?, ?, ?, ?, ?, ?, ?, 'unresolved', NULL, "
                "NULL, ?, ?)",
                (
                    corrective.project_key,
                    corrective.merge_sha,
                    corrective.repository,
                    corrective.pr_number,
                    corrective.integration_branch,
                    corrective.candidate_sha,
                    corrective.candidate_branch,
                    stamp,
                    stamp,
                ),
            )
        except sqlite3.IntegrityError as error:
            # Only reachable under a genuine concurrent write racing the
            # existence check above; the message stays generic since we
            # already know it cannot be the same identity (that was
            # ruled out above) or this call would have refused already.
            raise ValueError(
                "merge SHA is already recorded with a different identity"
            ) from error

    def bind_custody_repair_in(
        self,
        connection: Any,
        project_key: str,
        *,
        unresolved_merge_sha: str,
        corrective: ProvenMerge,
        custody_pr_number: int,
        custody_head_sha: str,
        custody_repository: str,
        custody_branch: str,
        allow_failed_origin: bool = False,
    ) -> None:
        """Bind an existing, independently reviewed corrective PR's merge
        to an ``unresolved`` ledger item that never reached ``failed``,
        atomically -- INFRA-364's custody protocol.

        INFRA-375: ``allow_failed_origin`` extends this to a origin that
        IS ``failed`` -- only ever passed ``True`` by
        ``MergeFlow.record_ci_repair_merged``'s custody path when the
        live ``ci_repair_custody`` row itself names an escalated wake
        (``CiRepairCustody.begin``'s own failed-plus-escalated
        acceptance). Every other caller, and every other current ledger
        state, is unchanged: a ``failed`` origin with
        ``allow_failed_origin=False`` still refuses exactly as before,
        directing the caller to ``bind_reviewer_repair_in`` instead.

        :meth:`bind_reviewer_repair_in` requires the origin row to be
        ``failed`` and is driven by the pending/delivered ``codex_merger``
        repair wake ``hermes-orchestrator ci-repair-merged`` reads. Some
        real CI failures are classified nonterminal by the CircleCI
        adapter and so never reach ``failed`` -- they stay ``unresolved``
        forever, with no wake ever registered. For that shape, the
        sibling ``ci_repair_custody`` row is the durable, Merger-owned
        authority that stands in for the missing wake: this method is the
        same ``ci-repair-merged`` postmerge transaction's other branch,
        consuming that custody row's own bound identity (passed in here
        as ``custody_pr_number``/``custody_head_sha``/``custody_repository``/
        ``custody_branch``) instead of a wake's packet.

        Runs entirely on the CALLER's own connection -- this never opens
        its own transaction -- exactly like :meth:`bind_reviewer_repair_in`,
        so recording the corrective merge and closing the origin item it
        repairs is one all-or-nothing write alongside the custody row's
        own consumption.

        Every refusal below is proven, and the ledger touched, BEFORE
        ``corrective`` is inserted anywhere -- a refusal here is always
        zero writes (the caller's own transaction then rolls back
        whatever this call itself wrote, so even a refusal raised after
        the insert -- the CAS race guard at the very end -- never leaves
        an orphan ledger row):

        * ``corrective.project_key != project_key``, or
          ``corrective.merge_sha == unresolved_merge_sha`` (a merge
          cannot repair itself);
        * ``unresolved_merge_sha`` names no ledger row at all, a
          ``failed`` row (use :meth:`bind_reviewer_repair_in` / the
          ordinary ``ci-repair-merged`` wake path for that shape
          instead), an already-``resolved`` row, or an already-
          ``corrected`` row -- each refuses with its own distinct
          wording; only an exactly ``unresolved`` row is bindable;
        * the custody identity drifts from the corrective's own proven
          identity: ``corrective.pr_number``, ``.repository``,
          ``.candidate_branch``, or ``.candidate_sha`` (the exact
          finalized head) does not exactly equal ``custody_pr_number``,
          ``custody_repository``, ``custody_branch``, or
          ``custody_head_sha`` respectively;
        * ``corrective.candidate_sha`` or ``corrective.pr_number``
          equals the unresolved row's own -- naming the SAME reviewed
          work or pull request as its own fix proves nothing;
        * binding ``corrective`` here would let a forward walk of
          ``correction_json`` links (see :meth:`repair_successor`),
          started at ``corrective.merge_sha`` and bounded to
          :data:`_MAX_LINEAGE_HOPS` hops, reach ``unresolved_merge_sha``
          -- a cycle in the custody chain;
        * ``corrective.merge_sha`` is already recorded in the ledger at
          all, in ANY state -- a merge is a corrective at most once
          (:meth:`_insert_corrective_row_in`).

        Only once every one of those holds does ``corrective`` get
        inserted as a fresh ``unresolved`` ledger row and the named
        ``unresolved`` row CASed to ``corrected`` with a
        ``correction_json`` binding of kind ``reviewer_ci_repair`` --
        the SAME two keys (``corrective_merge_sha``, ``pr_number``)
        :meth:`bind_reviewer_repair_in` writes, so every existing reader
        (:func:`_binding_successor`, :meth:`_forward_successor_using`,
        :meth:`originating_failure`, :meth:`ReviewService.settle_ci_outcomes`
        in reviews.py) follows this binding exactly as it follows an
        ordinary reviewer repair -- plus one additional ``custody`` key
        (``pr_number``, ``head_sha``, ``origin_state``) recording the
        custody facts. Every one of those readers was checked (grepped
        for ``reviewer_ci_repair`` across ``src/``) and decodes the
        binding with ``dict.get`` on named keys only, tolerating unknown
        extra keys, so the additional ``custody`` key is safe here
        rather than needing the ``reason`` column instead. The closing
        CAS's rowcount must still be exactly 1: an unresolved row
        concurrently superseded, corrected, or gone refuses with
        ``ValueError`` here too, writing nothing durable once the
        caller's transaction rolls back -- including an identical
        replay after a prior commit, which is refused here because the
        origin row is no longer ``unresolved`` (exactly how
        :meth:`bind_reviewer_repair_in`'s own replay is refused by its
        origin no longer being ``failed``).

        Never registers, reads, or retires a repair wake -- this binds
        custody, not the wake path.
        """

        if corrective.project_key != project_key:
            raise ValueError(
                "corrective merge belongs to a different project than "
                f"{project_key!r}"
            )
        if corrective.merge_sha == unresolved_merge_sha:
            raise ValueError(
                "a merge cannot be recorded as its own corrective "
                f"({unresolved_merge_sha!r})"
            )
        origin_row = connection.execute(
            "SELECT candidate_sha, pr_number, state FROM ci_merge_ledger "
            "WHERE project_key = ? AND merge_sha = ?",
            (project_key, unresolved_merge_sha),
        ).fetchone()
        if origin_row is None:
            raise CiRepairLedgerStateRefused(
                f"merged item {unresolved_merge_sha!r} in project "
                f"{project_key!r} is not recorded in the ledger; the "
                "custody-repair binding was refused"
            )
        origin_state = str(origin_row["state"])
        if origin_state == "failed" and not allow_failed_origin:
            raise CiRepairLedgerStateRefused(
                f"merged item {unresolved_merge_sha!r} in project "
                f"{project_key!r} is a failed CI item, not an unresolved "
                "one; use bind_reviewer_repair_in (the ordinary "
                "ci-repair-merged wake path) for a failed origin instead"
            )
        if origin_state == "resolved":
            raise CiRepairLedgerStateRefused(
                f"merged item {unresolved_merge_sha!r} in project "
                f"{project_key!r} is already resolved; the "
                "custody-repair binding was refused"
            )
        if origin_state == "corrected":
            raise CiRepairLedgerStateRefused(
                f"merged item {unresolved_merge_sha!r} in project "
                f"{project_key!r} is already corrected; the "
                "custody-repair binding was refused"
            )
        if origin_state not in ("unresolved", "failed"):
            raise CiRepairLedgerStateRefused(
                f"merged item {unresolved_merge_sha!r} in project "
                f"{project_key!r} is not an unresolved CI item; the "
                "custody-repair binding was refused"
            )
        if corrective.pr_number != custody_pr_number:
            raise ValueError(
                f"corrective merge is pull request #{corrective.pr_number}, "
                f"not the custody-bound pull request #{custody_pr_number}; "
                "the custody-repair binding was refused"
            )
        if corrective.repository != custody_repository:
            raise ValueError(
                f"corrective merge repository {corrective.repository!r} "
                f"does not match the custody-bound repository "
                f"{custody_repository!r}; the custody-repair binding was "
                "refused"
            )
        if corrective.candidate_branch != custody_branch:
            raise ValueError(
                f"corrective merge branch {corrective.candidate_branch!r} "
                f"does not match the custody-bound branch {custody_branch!r}; "
                "the custody-repair binding was refused"
            )
        if corrective.candidate_sha != custody_head_sha:
            raise ValueError(
                f"corrective merge candidate sha {corrective.candidate_sha!r} "
                "does not match the custody-bound finalized head "
                f"{custody_head_sha!r}; the custody-repair binding was "
                "refused"
            )
        self._ensure_corrective_distinct_from_origin(
            corrective, origin_row, origin_label="unresolved item"
        )
        self._ensure_no_repair_cycle(
            connection, project_key, corrective.merge_sha, unresolved_merge_sha
        )
        stamp = self._now().isoformat()
        self._insert_corrective_row_in(connection, corrective, stamp)
        binding = json.dumps(
            {
                "kind": "reviewer_ci_repair",
                "corrective_merge_sha": corrective.merge_sha,
                "pr_number": corrective.pr_number,
                "custody": {
                    "pr_number": custody_pr_number,
                    "head_sha": custody_head_sha,
                    "origin_state": origin_state,
                },
            },
            sort_keys=True,
            separators=(",", ":"),
        )
        cursor = connection.execute(
            "UPDATE ci_merge_ledger SET state = 'corrected', "
            "correction_json = ?, updated_at = ? WHERE project_key = ? "
            "AND merge_sha = ? AND state = ?",
            (binding, stamp, project_key, unresolved_merge_sha, origin_state),
        )
        if cursor.rowcount != 1:
            raise CiRepairLedgerStateRefused(
                f"merged item {unresolved_merge_sha!r} in project "
                f"{project_key!r} is not an {origin_state} CI item; the "
                "custody-repair binding was refused"
            )

    def bind_reviewer_repair(
        self,
        project_key: str,
        *,
        failed_merge_sha: str,
        corrective: ProvenMerge,
    ) -> None:
        """Convenience wrapper opening its own transaction."""

        with self._database.transaction() as connection:
            self.bind_reviewer_repair_in(
                connection,
                project_key,
                failed_merge_sha=failed_merge_sha,
                corrective=corrective,
            )

    def repair_successor(
        self, project_key: str, merge_sha: str
    ) -> tuple[str, str] | None:
        """The one forward lineage hop out of ``merge_sha``, if any.

        ``(kind, successor_merge_sha)`` when ``merge_sha`` names a
        ``corrected`` row whose ``correction_json`` is a
        ``reviewer_ci_repair`` binding (:meth:`bind_reviewer_repair_in`)
        or a ``successful_successor`` binding
        (:meth:`_supersede_failure_with_newer_head`) -- the two binding
        kinds that name a specific successor merge and so can be
        followed. ``None`` when ``merge_sha`` is not recorded, is
        ``resolved``/``failed``/``unresolved`` (nothing to follow yet),
        or is ``corrected`` under a binding this cannot follow: a Fable
        rework (:meth:`close_failure_for_rework` binds an event/rework
        identity, not a successor merge), a bare :meth:`mark_corrected`
        (no binding at all), or a malformed/unrecognized
        ``correction_json``.
        """

        return self._forward_successor_using(self._database, project_key, merge_sha)

    def resolve_lineage(self, project_key: str, merge_sha: str) -> LineageResolution:
        """Follow ``merge_sha``'s repair lineage forward to where it settles.

        Repeatedly calls :meth:`repair_successor`, bounded to
        :data:`_MAX_LINEAGE_HOPS` hops with a visited set, so this can
        never hang: revisiting an already-seen merge sha, or exhausting
        the bound without otherwise terminating, both resolve as the
        canonical ``'cycle'`` terminal state with the chain walked so
        far -- see :class:`LineageResolution` for the full contract.
        """

        origin = merge_sha
        chain: list[str] = [merge_sha]
        kind_chain: list[str] = []
        visited = {merge_sha}
        current = merge_sha
        for _ in range(_MAX_LINEAGE_HOPS):
            row = self._database.execute(
                "SELECT state FROM ci_merge_ledger "
                "WHERE project_key = ? AND merge_sha = ?",
                (project_key, current),
            ).fetchone()
            if row is None:
                return LineageResolution(
                    origin, current, "missing", tuple(chain), tuple(kind_chain)
                )
            state = str(row["state"])
            if state != "corrected":
                return LineageResolution(
                    origin, current, state, tuple(chain), tuple(kind_chain)
                )
            successor = self.repair_successor(project_key, current)
            if successor is None:
                return LineageResolution(
                    origin, current, state, tuple(chain), tuple(kind_chain)
                )
            kind, next_sha = successor
            if next_sha in visited:
                return LineageResolution(
                    origin, current, "cycle", tuple(chain), tuple(kind_chain)
                )
            chain.append(next_sha)
            kind_chain.append(kind)
            visited.add(next_sha)
            current = next_sha
        return LineageResolution(
            origin, current, "cycle", tuple(chain), tuple(kind_chain)
        )

    def originating_failure(
        self, project_key: str, merge_sha: str, *, repair_only: bool = False
    ) -> str | None:
        """Walk BACKWARD to the earliest merge sha in ``merge_sha``'s lineage.

        Repeatedly finds the ``corrected`` row whose binding names the
        current merge sha as its successor (the mirror image of
        :meth:`repair_successor`), bounded to :data:`_MAX_LINEAGE_HOPS`
        hops with a visited set so a manufactured backward cycle stops
        rather than spins. A Fable-rework or otherwise unfollowable
        binding is never a predecessor link, matching
        :meth:`repair_successor`.

        Returns ``None`` when ``merge_sha`` has no predecessor at all --
        including when ``merge_sha`` names the origin of its own
        lineage, which is this method's documented contract for asking
        about a merge that is already the earliest ancestor: there is
        no EARLIER failure it corrects, so there is nothing to name.
        Otherwise returns the earliest ancestor found -- ``merge_sha``'s
        own earliest predecessor, not ``merge_sha`` itself.
        """

        # Reviewer correction f8413e18 packet 2: ``repair_only`` follows
        # ONLY reviewer-repair predecessors. A ``successful_successor``
        # binding is a resolution dependency between two independently
        # owned merges, never ownership of the earlier one: escalating
        # an ordinary failed merge must return ITS owner, not the older
        # unrelated ancestor it happened to supersede.
        kinds = ("reviewer_ci_repair",) if repair_only else None
        earliest: str | None = None
        visited = {merge_sha}
        current = merge_sha
        for _ in range(_MAX_LINEAGE_HOPS):
            predecessor = self._find_predecessor(project_key, current, kinds=kinds)
            if predecessor is None:
                break
            _, candidate = predecessor
            if candidate in visited:
                break
            earliest = candidate
            visited.add(candidate)
            current = candidate
        return earliest

    def _reaches_forward(
        self,
        executor: Any,
        project_key: str,
        start_merge_sha: str,
        target_merge_sha: str,
    ) -> bool:
        """True iff walking forward from ``start_merge_sha`` reaches
        ``target_merge_sha`` within :data:`_MAX_LINEAGE_HOPS` hops --
        exceeding the bound without reaching it is ALSO treated as a
        reach, since an unterminated lineage is never a safe bind."""

        visited = {start_merge_sha}
        current = start_merge_sha
        for _ in range(_MAX_LINEAGE_HOPS):
            successor = self._forward_successor_using(executor, project_key, current)
            if successor is None:
                return False
            _, next_sha = successor
            if next_sha == target_merge_sha:
                return True
            if next_sha in visited:
                return False
            visited.add(next_sha)
            current = next_sha
        return True

    @staticmethod
    def _forward_successor_using(
        executor: Any, project_key: str, merge_sha: str
    ) -> tuple[str, str] | None:
        row = executor.execute(
            "SELECT state, correction_json FROM ci_merge_ledger "
            "WHERE project_key = ? AND merge_sha = ?",
            (project_key, merge_sha),
        ).fetchone()
        if row is None or row["state"] != "corrected" or row["correction_json"] is None:
            return None
        successor = _binding_successor(str(row["correction_json"]))
        if successor is not None:
            return successor
        # Reviewer corrections f8413e18 / 40f95f31: a Fable-rework binding
        # (``close_failure_for_rework``) names the exact authorized rework
        # EVENT and head. The lineage follows it ONLY through that event's
        # own approved-and-merged review -- the ``reviews`` row for that
        # exact wake event, including a later ``qa_rejected`` escalation,
        # reviewing that exact head
        # -- and the ledger row its merge recorded. A historical merge of
        # the same head, or any other row selected by head sha or
        # recording order, is never the successor; until the authorized
        # rework itself merges, the lineage stays pending.
        rework = _binding_rework(str(row["correction_json"]))
        if rework is None:
            return None
        event_id, rework_sha = rework
        merged = executor.execute(
            "SELECT merge_sha FROM reviews WHERE project_key = ? "
            "AND event_id = ? AND state IN ('merged', 'qa_rejected') "
            "AND reviewed_sha = ? "
            "AND merge_sha IS NOT NULL",
            (project_key, event_id, rework_sha),
        ).fetchone()
        if merged is None:
            return None
        successor = str(merged["merge_sha"])
        if successor == merge_sha:
            return None
        landed = executor.execute(
            "SELECT 1 FROM ci_merge_ledger WHERE project_key = ? "
            "AND merge_sha = ? AND candidate_sha = ?",
            (project_key, successor, rework_sha),
        ).fetchone()
        if landed is None:
            return None
        return ("fable_rework", successor)

    def _find_predecessor(
        self,
        project_key: str,
        merge_sha: str,
        *,
        kinds: tuple[str, ...] | None = None,
    ) -> tuple[str, str] | None:
        """The ``(kind, predecessor_merge_sha)`` whose binding names
        ``merge_sha`` as its successor, if any -- the reverse of
        :meth:`_forward_successor_using`."""

        rows = self._database.execute(
            "SELECT merge_sha, correction_json FROM ci_merge_ledger "
            "WHERE project_key = ? AND state = 'corrected' "
            "AND correction_json IS NOT NULL",
            (project_key,),
        ).fetchall()
        for row in rows:
            successor = _binding_successor(str(row["correction_json"]))
            if successor is None or successor[1] != merge_sha:
                continue
            if kinds is not None and successor[0] not in kinds:
                continue
            return (successor[0], str(row["merge_sha"]))
        return None

    def reconcile_event(
        self,
        project_key: str,
        event_id: str,
        identity: ReconciliationIdentity,
    ) -> IntakeDecision:
        """Reconcile under a durable claim bound to one full wake identity.

        Only the claim winner queries CircleCI. A duplicate of a decided
        event replays with zero CI calls, but the replayed decision is
        always re-derived from current committed ledger state — a stored
        ``clear`` can never override a durable failure or a full window. A
        live claim fails closed as :class:`ReconciliationPending` with zero
        CI calls; once its lease expires, exactly one recovery attempt may
        atomically take ownership and reconcile (read-only crash recovery).
        Reusing an event id with a different identity fails closed with
        zero CI calls and never replays.
        """

        if not event_id:
            raise ValueError("reconciliation requires a wake event id")
        identity_json = identity.as_json()
        now = self._now()
        if now.tzinfo is None:
            raise ValueError("the injected clock must return aware datetimes")
        stamp = now.isoformat()
        expires = (
            now + timedelta(seconds=self._claim_lease_seconds)
        ).isoformat()
        token = uuid.uuid4().hex
        try:
            with self._database.transaction() as connection:
                connection.execute(
                    "INSERT INTO ci_reconciliation_claims("
                    "project_key, event_id, identity_json, state, "
                    "owner_token, lease_expires_at, decision_json, "
                    "created_at, updated_at"
                    ") VALUES (?, ?, ?, 'claimed', ?, ?, NULL, ?, ?)",
                    (
                        project_key,
                        event_id,
                        identity_json,
                        token,
                        expires,
                        stamp,
                        stamp,
                    ),
                )
        except sqlite3.IntegrityError:
            return self._replay_or_recover(
                project_key, event_id, identity_json, token, now, expires
            )
        return self._decide(project_key, event_id, token, identity_json)

    def _decide(
        self,
        project_key: str,
        event_id: str,
        token: str,
        identity_json: str,
    ) -> IntakeDecision:
        guard = _ClaimGuard(
            project_key=project_key,
            event_id=event_id,
            owner_token=token,
            identity_json=identity_json,
        )
        try:
            decision = self._reconcile(project_key, guard)
        except _OwnershipLost:
            # Another attempt recovered the claim mid-reconcile: this stale
            # worker performed no further ledger mutation and reports only
            # the committed state, with zero additional CI queries.
            return self._decision_from_committed(project_key)
        with self._database.transaction() as connection:
            cursor = connection.execute(
                "UPDATE ci_reconciliation_claims SET state = 'decided', "
                "decision_json = ?, updated_at = ? "
                "WHERE project_key = ? AND event_id = ? "
                "AND state = 'claimed' AND owner_token = ?",
                (
                    _decision_to_json(decision),
                    self._now().isoformat(),
                    project_key,
                    event_id,
                    token,
                ),
            )
        if cursor.rowcount != 1:
            # Ownership was recovered by another attempt mid-reconcile;
            # committed ledger state is the only authority.
            return self._decision_from_committed(project_key)
        return decision

    def _replay_or_recover(
        self,
        project_key: str,
        event_id: str,
        identity_json: str,
        token: str,
        now: datetime,
        expires: str,
    ) -> IntakeDecision:
        row = self._database.execute(
            "SELECT identity_json, state, owner_token, lease_expires_at "
            "FROM ci_reconciliation_claims "
            "WHERE project_key = ? AND event_id = ?",
            (project_key, event_id),
        ).fetchone()
        if row is None:
            raise ReconciliationPending(
                "reconciliation claim state is unreadable; no CI queries "
                "were made"
            )
        claim = _validated_claim(row)
        if claim.identity_json != identity_json:
            raise ReconciliationIdentityMismatch(
                "event id was reused with a different wake identity; no CI "
                "queries were made and no decision was replayed"
            )
        if claim.state == "decided":
            return self._decision_from_committed(project_key)
        if claim.lease_expires_at > now:
            raise ReconciliationPending(
                "reconciliation for this event is claimed by a live owner; "
                "no CI queries were made"
            )
        # Expired lease (decided on parsed aware datetimes, never string
        # order): exactly one recovery attempt may take ownership, via a
        # CAS on the exact observed owner token and lease value.
        with self._database.transaction() as connection:
            cursor = connection.execute(
                "UPDATE ci_reconciliation_claims SET owner_token = ?, "
                "lease_expires_at = ?, updated_at = ? "
                "WHERE project_key = ? AND event_id = ? "
                "AND state = 'claimed' AND owner_token = ? "
                "AND lease_expires_at = ?",
                (
                    token,
                    expires,
                    now.isoformat(),
                    project_key,
                    event_id,
                    claim.owner_token,
                    claim.lease_raw,
                ),
            )
        if cursor.rowcount == 1:
            return self._decide(project_key, event_id, token, identity_json)
        refreshed = self._database.execute(
            "SELECT state FROM ci_reconciliation_claims "
            "WHERE project_key = ? AND event_id = ?",
            (project_key, event_id),
        ).fetchone()
        if refreshed is not None and refreshed["state"] == "decided":
            return self._decision_from_committed(project_key)
        raise ReconciliationPending(
            "reconciliation recovery was won by another attempt; no CI "
            "queries were made"
        )

    def _decision_from_committed(self, project_key: str) -> IntakeDecision:
        """Authoritative zero-CI decision from current committed state.

        Used for every replay: an existing durable failure returns blocked
        with its packet and a full unresolved window returns deferred, so a
        cached ``clear`` can never override more restrictive durable state.
        """

        stored = self._stored_failure(project_key)
        if stored is not None:
            return self._blocked(project_key, stored, resolved=())
        unresolved = tuple(
            item.merge_sha for item in self.unresolved_items(project_key)
        )
        if len(unresolved) >= self._max_unresolved:
            return IntakeDecision(
                kind="deferred_window_full",
                resolved=(),
                unresolved=unresolved,
                reason=(
                    "the unresolved merged-candidate window is full; "
                    "intake deferred until a prior pipeline resolves"
                ),
            )
        return IntakeDecision(kind="clear", resolved=(), unresolved=unresolved)

    def reconcile_at_intake(self, project_key: str) -> IntakeDecision:
        """Reconcile every prior unresolved merged item exactly once.

        A durably recorded prior failure blocks immediately with its stored
        packet and no new CI query. Otherwise each unresolved item is
        checked once: success resolves durably, failure records the packet
        and stops before later items, and anything nonterminal or ambiguous
        stays optimistic — never resolved as success and still occupying
        the window. The returned decision is derived from committed ledger
        state, so a competing durable transition always wins over a local
        observation.
        """

        return self._reconcile(project_key, None)

    def _reconcile(
        self, project_key: str, guard: _ClaimGuard | None
    ) -> IntakeDecision:
        self._supersede_failure_with_newer_head(project_key, guard)
        resolved: list[str] = []
        observation_errors: list[tuple[str, str, str]] = []
        stored = self._stored_failure(project_key)
        if stored is not None:
            return self._blocked(
                project_key, stored, resolved=tuple(resolved)
            )
        authorities = _normalize_authorities(
            self._ci_policy(project_key), project_key
        )
        if "github_actions" in authorities and self._github_status is None:
            raise ValueError(
                f"project {project_key!r} declares the github_actions CI "
                "authority but no GitHub Actions status port is configured"
            )
        if (
            "github_pull_request" in authorities
            and self._pull_request_status is None
        ):
            raise ValueError(
                f"project {project_key!r} declares the github_pull_request CI "
                "authority but no GitHub pull-request checks port is "
                "configured"
            )
        for item in self.unresolved_items(project_key):
            if not authorities:
                # Declared no-CI project: resolve durably and auditable with
                # zero provider calls; the window reopens at this boundary.
                if self._transition(
                    project_key,
                    item.merge_sha,
                    "resolved",
                    "ci_not_configured",
                    None,
                    guard=guard,
                ):
                    resolved.append(item.merge_sha)
                else:
                    self._require_ownership(guard)
                continue
            # INFRA-333: EVERY configured authority is evaluated for this
            # item. Any terminal failure -- from any authority -- fails the
            # item outright; a successful or manually-held CircleCI preview
            # can never mask a red GitHub Actions run, and the inverse. A
            # provider read error is no longer silently swallowed as
            # ambiguity: it is journaled as this item's last observation
            # (deduplicated) and the item stays unresolved, exactly like a
            # nonterminal result, unless another authority already proved
            # a terminal failure.
            # INFRA-384 S1: every failing authority for this exact merge
            # sha is collected (in configured order), not just the first.
            failures: list[tuple[str, CiCheck]] = []
            all_success = True
            success_reasons: list[tuple[str, str]] = []
            for provider in authorities:
                slug = self._provider_slug(provider, item.repository)
                # INFRA-333 P4: only CircleCI's exact-revision pipeline
                # search has a bounded, resumable page walk; a stored
                # continuation is looked up and forwarded ONLY for that
                # provider so every other ``CiStatusPort`` implementation
                # (including production's ``NoCiStatusPort``, which never
                # accepts this keyword) keeps its exact pre-existing call
                # shape.
                stored_continuation = (
                    self.lookup_continuation(
                        project_key,
                        item.merge_sha,
                        provider,
                        item.integration_branch,
                        item.merge_sha,
                    )
                    if provider == "circleci"
                    else None
                )
                check_kwargs: dict[str, Any] = {}
                if provider == "circleci":
                    # INFRA-333 P2 correction: the CUMULATIVE budget is
                    # enforced BEFORE CircleCI is ever called, not only
                    # diagnosed after an attempt has already overshot it
                    # -- a ceiling that already spent its full budget
                    # makes ZERO further provider calls and leaves the
                    # stored continuation exactly as it was.
                    pages_fetched_so_far = (
                        stored_continuation[1]
                        if stored_continuation is not None
                        else 0
                    )
                    remaining_budget = (
                        self._ci_lookup_max_pages - pages_fetched_so_far
                    )
                    if remaining_budget <= 0:
                        token_repr = (
                            stored_continuation[0]
                            if stored_continuation is not None
                            else None
                        )
                        message = self._record_observation_failure(
                            project_key,
                            item.merge_sha,
                            provider,
                            "CircleCI pipeline history lookup ceiling "
                            f"reached: {pages_fetched_so_far} pages "
                            "searched "
                            f"(ci_lookup_max_pages={self._ci_lookup_max_pages}); "
                            f"continuation token {token_repr!r} preserved; "
                            "raise ci_lookup_max_pages to search further",
                        )
                        observation_errors.append(
                            (item.merge_sha, provider, message)
                        )
                        all_success = False
                        continue
                    if stored_continuation is not None:
                        # Only passed when there is an actual continuation
                        # to resume: every ordinary (first-attempt) check
                        # keeps the EXACT pre-existing three-argument call
                        # whenever this port does not also support
                        # ``max_pages`` below, so a ``CiStatusPort``
                        # double that predates this keyword (there are
                        # many, across suites this correction does not
                        # own) is never broken by a feature it never
                        # exercises.
                        check_kwargs["start_page_token"] = stored_continuation[0]
                    if _port_supports_max_pages(self._provider_port(provider)):
                        # Real adapters accept a per-call override so ONE
                        # attempt can never fetch more than the remaining
                        # cumulative budget, even on the very first
                        # attempt; pre-existing test doubles that predate
                        # this keyword are detected and left untouched.
                        check_kwargs["max_pages"] = remaining_budget
                try:
                    check = self._provider_port(provider).check(
                        slug,
                        item.integration_branch,
                        self._provider_sha(
                            provider, item.merge_sha, item.candidate_sha
                        ),
                        **check_kwargs,
                    )
                except CircleCiHistoryExhausted as error:
                    # The exact revision may simply sit past this
                    # attempt's page bound: journal the exact continuation
                    # so the NEXT reconciliation resumes from here instead
                    # of re-fetching (and discarding) the same pages
                    # again -- never converging on a revision that always
                    # sits one page past the bound.
                    previously_fetched = (
                        stored_continuation[1]
                        if stored_continuation is not None
                        else 0
                    )
                    total_fetched = previously_fetched + error.pages_fetched
                    # The continuation is recorded regardless of the
                    # ceiling: the ceiling only decides which message is
                    # journaled as the observation error now, never
                    # whether progress made in THIS attempt is kept. Once
                    # an operator raises ``ci_lookup_max_pages``, the next
                    # attempt must resume from here, not replay pages
                    # already proven to hold no match.
                    #
                    # INFRA-333 P3: guarded and compare-and-set against
                    # the exact prior continuation this attempt started
                    # from -- a competing reconciliation may already have
                    # persisted a newer one while this (possibly slow)
                    # CircleCI read was in flight. A refused write is
                    # never journaled as an observation error either: it
                    # would describe pages this worker's own stale view
                    # searched, not the identity's actual current state.
                    recorded_continuation = self._record_lookup_continuation(
                        project_key,
                        item.merge_sha,
                        provider,
                        item.integration_branch,
                        item.merge_sha,
                        error.page_token,
                        total_fetched,
                        guard=guard,
                        expected_prior=stored_continuation,
                    )
                    if not recorded_continuation:
                        self._require_ownership(guard)
                        all_success = False
                        continue
                    if total_fetched >= self._ci_lookup_max_pages:
                        message = self._record_observation_failure(
                            project_key,
                            item.merge_sha,
                            provider,
                            "CircleCI pipeline history lookup ceiling "
                            f"reached: {total_fetched} pages searched "
                            f"(ci_lookup_max_pages={self._ci_lookup_max_pages}); "
                            "raise ci_lookup_max_pages to search further",
                        )
                    else:
                        message = self._record_observation_failure(
                            project_key, item.merge_sha, provider, str(error)
                        )
                    observation_errors.append(
                        (item.merge_sha, provider, message)
                    )
                    all_success = False
                    continue
                except (CircleCiError, GitHubError) as error:
                    message = self._record_observation_failure(
                        project_key, item.merge_sha, provider, str(error)
                    )
                    observation_errors.append(
                        (item.merge_sha, provider, message)
                    )
                    all_success = False
                    continue
                try:
                    if provider == "circleci" and stored_continuation is not None:
                        # The search converged (a match, or a genuine end
                        # of history) without exhausting the bound:
                        # nothing is left to resume from a stale
                        # continuation. Guarded and compare-and-set
                        # exactly like the exhaustion branch above.
                        #
                        # INFRA-333 correction 074bd1e4: a refused clear
                        # used to be treated as a harmless no-op (a stale
                        # token left for a future attempt) while THIS
                        # attempt's ``check`` -- classified from a
                        # continuation view a competing reconciliation
                        # has already advanced past -- still went on to
                        # decide the item below. That let a stale-view
                        # terminal failure mutate the ledger even though
                        # the winning continuation was left unchanged
                        # underneath it. A refused clear is now handled
                        # exactly like a refused append: raise
                        # ``_ContinuationLost`` so this provider's
                        # observation is discarded outright, never
                        # consulted for this item's classification.
                        cleared = self._clear_lookup_continuation(
                            project_key,
                            item.merge_sha,
                            provider,
                            item.integration_branch,
                            item.merge_sha,
                            guard=guard,
                            expected_prior=stored_continuation,
                        )
                        if not cleared:
                            self._require_ownership(guard)
                            raise _ContinuationLost
                    check = self._graced(check, item.recorded_at)
                    if check.outcome == "failure":
                        failures.append((provider, check))
                        all_success = False
                        continue
                    if check.outcome == "success":
                        success_reasons.append((provider, check.reason))
                    else:
                        all_success = False
                except _ContinuationLost:
                    # No observation: this CircleCI result contributes
                    # neither success nor failure. The item stays
                    # unresolved and the winning continuation (persisted
                    # by whichever reconciliation won the clear/append
                    # CAS) is left exactly as it is; the next boundary
                    # resumes from it. Other configured authorities for
                    # THIS item are still evaluated normally below/above
                    # in this same pass -- an independent authority's own
                    # exact terminal failure still fails the item.
                    all_success = False
                    continue
            if failures:
                failing_provider, failing_check = failures[0]
                # INFRA-384 S4: an authority with no terminal result yet
                # is remembered, so a LATE failure from it is reconciled
                # into this failure (``merge_late_failures_in``) instead
                # of being lost behind the stored-failure short-circuit.
                decided = {p for p, _ in failures} | {p for p, _ in success_reasons}
                pending = [p for p in authorities if p not in decided]
                group_fields = _failure_group_fields(item, failures)
                if pending:
                    group_fields["pending_authorities"] = pending
                recorded = self._transition(
                    project_key,
                    item.merge_sha,
                    "failed",
                    failing_check.reason,
                    _failure_packet(
                        item, failing_check, provider=failing_provider
                    ),
                    guard=guard,
                    packet_fields=group_fields,
                )
                if not recorded:
                    self._require_ownership(guard)
                else:
                    # INFRA-550: a failure that names its failing GitHub
                    # checks is compared with the newest head at once,
                    # before this tick routes it to repair -- a head
                    # already merged and proven to pass those checks (a
                    # repair bound to an earlier failure of the same
                    # checks) fixes it, and a second repair would be a
                    # duplicate. A failure without that evidence keeps its
                    # next-boundary supersede exactly as before.
                    self._supersede_failure_with_newer_head(
                        project_key,
                        guard,
                        named_checks_only=True,
                        failed_merge_sha=item.merge_sha,
                    )
                break
            if all_success:
                reason = (
                    success_reasons[0][1]
                    if len(authorities) == 1
                    else "; ".join(f"{p}: {r}" for p, r in success_reasons)
                )
                changed = self._transition(
                    project_key,
                    item.merge_sha,
                    "resolved",
                    reason,
                    None,
                    guard=guard,
                )
                if changed:
                    resolved.append(item.merge_sha)
                else:
                    self._require_ownership(guard)
                    if self._row_state(project_key, item.merge_sha) == "failed":
                        break
            # Otherwise this item stays unresolved (pending or an
            # observation error already journaled above); ordinary items
            # can still resolve past it, matching the pre-INFRA-333
            # nonterminal behavior.
        stored = self._stored_failure(project_key)
        unresolved = tuple(
            item.merge_sha for item in self.unresolved_items(project_key)
        )
        if stored is not None:
            return self._blocked(
                project_key,
                stored,
                resolved=tuple(resolved),
                observation_errors=tuple(observation_errors),
            )
        if len(unresolved) >= self._max_unresolved:
            return IntakeDecision(
                kind="deferred_window_full",
                resolved=tuple(resolved),
                unresolved=unresolved,
                reason=(
                    "the unresolved merged-candidate window is full; "
                    "intake deferred until a prior pipeline resolves"
                ),
                observation_errors=tuple(observation_errors),
            )
        return IntakeDecision(
            kind="clear",
            resolved=tuple(resolved),
            unresolved=unresolved,
            observation_errors=tuple(observation_errors),
        )

    def _supersede_failure_with_newer_head(
        self,
        project_key: str,
        guard: _ClaimGuard | None,
        *,
        named_checks_only: bool = False,
        failed_merge_sha: str | None = None,
    ) -> None:
        """Make the newest integration head authoritative for its branch.

        INFRA-249 (A2) correction: a reviewer-repair corrective merge
        (:meth:`bind_reviewer_repair_in`) is bound to ONE specific failed
        row in the SAME transaction that inserts it -- but the ledger
        keeps that corrective row around, ``unresolved``, for its OWN CI
        outcome, on the same repository/integration branch every ordinary
        successor is drawn from. Without this check, an unrelated OLDER
        failure on that same branch could silently consume someone
        else's already-bound corrective merge as a generic
        ``successful_successor`` -- closing that unrelated failure
        without any real fix, and losing no data (the reviewer's own
        binding, recorded on the ALREADY-corrected row it targets, is
        untouched) but reporting a false resolution. Every unresolved
        candidate on the branch is tried, newest first, skipping any
        that is already earmarked as ANOTHER failed row's reviewer-repair
        corrective -- the first one not so earmarked supersedes, exactly
        as before this correction.

        INFRA-550: a failure that names its failing GitHub checks is
        superseded only by the newest eligible head PROVEN to pass every
        one of them (:meth:`_newer_head_passes_failed_checks`), and such
        proof also admits a head already bound to another failure -- it
        demonstrably fixes this one too. ``named_checks_only`` (the
        same-pass call right after a failure is recorded) does nothing
        for a failure without that evidence.

        INFRA-550 correction ce026a94:

        * packet 3 -- the proof also requires that the head's tested
          commit CONTAINS the failed merge (``includes_commit``, a GitHub
          compare read): checks that ran before the failed merge landed
          never tested its code, however green. Without that proof the
          head never supersedes, so the INFRA-249 guard is never waived
          for an unproven head.
        * packet 4 -- ``failed_merge_sha`` (the same-pass call) selects
          exactly that just-recorded failed row, never the oldest one.
        * packet 5 -- an unproven head (still running, stuck, red, or
          not containing the failed merge) is skipped and the next
          older eligible head is tried, so a stuck newest head never
          blocks the supersede of an older failure.

        INFRA-578 packet 2(b): the branch's newest row is also a candidate
        when it is already ``resolved`` (it went green before this older
        merge failed); otherwise the failure stayed red behind a green
        head that ``ci-settle --recheck-head`` never re-reads.
        """

        if failed_merge_sha is None:
            failed = self._database.execute(
                "SELECT rowid, merge_sha, repository, integration_branch, "
                "packet_json "
                "FROM ci_merge_ledger WHERE project_key = ? "
                "AND state = 'failed' "
                "ORDER BY recorded_at ASC, rowid ASC LIMIT 1",
                (project_key,),
            ).fetchone()
        else:
            failed = self._database.execute(
                "SELECT rowid, merge_sha, repository, integration_branch, "
                "packet_json "
                "FROM ci_merge_ledger WHERE project_key = ? "
                "AND merge_sha = ? AND state = 'failed'",
                (project_key, failed_merge_sha),
            ).fetchone()
        if failed is None:
            return
        failed_merge_sha = str(failed["merge_sha"])
        candidates = self._database.execute(
            "SELECT rowid, merge_sha, candidate_sha "
            "FROM ci_merge_ledger WHERE project_key = ? AND state = 'unresolved' "
            "AND repository = ? AND integration_branch = ? AND rowid > ? "
            "ORDER BY rowid DESC",
            (
                project_key,
                str(failed["repository"]),
                str(failed["integration_branch"]),
                int(failed["rowid"]),
            ),
        ).fetchall()
        # INFRA-578 packet 2(b): a head that already went green before an
        # older merge failed (D resolved, then A failed) answers for the
        # branch too. Only the branch's newest row, and only when it is
        # ``resolved`` and later than the failure; every guard below
        # applies to it exactly as to an unresolved head.
        head = self._newest_branch_row(
            project_key, str(failed["repository"]), str(failed["integration_branch"])
        )
        if (
            head is not None
            and str(head["state"]) == "resolved"
            and int(head["rowid"]) > int(failed["rowid"])
        ):
            candidates = [head, *candidates]
        required = _named_failed_checks(failed["packet_json"])
        if named_checks_only and not required:
            return
        for candidate in candidates:
            successor_merge_sha = str(candidate["merge_sha"])
            # INFRA-249's double-booking guard applies only when there is
            # no named-check evidence. INFRA-550: when the failure names
            # its failing GitHub checks, a head PROVEN to pass every one
            # of them fixes this failure too, even if it is already bound
            # to another one (a Reviewer repair that fixed two red merges
            # sharing the window); skipping it would leave this failure
            # carried forward as a second, duplicate repair.
            if not required and self._is_already_bound_corrective_of_other(
                project_key, successor_merge_sha, failed_merge_sha
            ):
                continue
            if self._reaches_forward(
                self._database, project_key, successor_merge_sha, failed_merge_sha
            ):
                continue
            # INFRA-550: a head supersedes only when every named GitHub
            # check the failure recorded PASSES on it and its tested
            # commit contains the failed merge. Otherwise this head is
            # skipped (correction ce026a94 packet 5: a stuck newest head
            # never blocks an older proven one); with no proven head the
            # failure is carried forward, still ``failed`` and so still
            # routed to CI repair.
            if required and not self._newer_head_passes_failed_checks(
                project_key,
                repository=str(failed["repository"]),
                failed_merge_sha=failed_merge_sha,
                required=required,
                successor_merge_sha=successor_merge_sha,
                successor_candidate_sha=str(candidate["candidate_sha"]),
            ):
                continue
            self._supersede_failed_item(
                project_key,
                failed_merge_sha=failed_merge_sha,
                successor_merge_sha=successor_merge_sha,
                guard=guard,
            )
            return

    def _newer_head_passes_failed_checks(
        self,
        project_key: str,
        *,
        repository: str,
        failed_merge_sha: str,
        required: dict[str, frozenset[str]],
        successor_merge_sha: str,
        successor_candidate_sha: str,
    ) -> bool:
        """INFRA-550: True iff every failing GitHub check the stored
        failure names (``required``, from :func:`_named_failed_checks`)
        PASSES on the newer head.

        Each authority is read ONCE on the newer head's exact commit for
        that authority (:meth:`_provider_sha`: the successor's PR head for
        ``github_pull_request``, its merge sha for ``github_actions``). A
        check passes only when it is present and every counted run of it
        (matrix legs included) concluded passing; missing, pending or
        failing is not a pass, and neither is ``skipped`` or ``neutral``:
        only a raw ``success`` conclusion proves the check ran and passed
        (a job skipped because an upstream ``needs:`` job failed proves
        nothing). A provider read error is journaled as the newer head's
        observation failure (the existing diagnostic) and counts as not
        passing -- never as a pass. Writes nothing else.

        Correction ce026a94 packet 3: each authority's tested commit must
        also CONTAIN ``failed_merge_sha`` (the port's ``includes_commit``,
        a GitHub compare read), read only after its checks passed. A port
        without that read, a read error (journaled like the one above) or
        a commit that does not contain the failed merge is not a pass.
        """

        for provider in sorted(required):
            if provider == POST_MERGE_AB_AUTHORITY:
                # INFRA-551: the A/B comparison has no provider port; its
                # "check" is the newer head's own recorded A/B run.
                if not self._newer_head_passed_post_merge_ab(
                    project_key,
                    failed_merge_sha=failed_merge_sha,
                    successor_merge_sha=successor_merge_sha,
                ):
                    return False
                continue
            try:
                port = self._provider_port(provider)
            except ValueError:
                return False
            reader = getattr(port, "check_outcomes", None)
            if not callable(reader):
                return False
            sha = self._provider_sha(
                provider, successor_merge_sha, successor_candidate_sha
            )
            try:
                outcomes = reader(repository, sha)
            except GitHubError as error:
                self._record_observation_failure(
                    project_key,
                    successor_merge_sha,
                    provider,
                    f"could not prove newer head {sha} passes the checks "
                    f"failed merge {failed_merge_sha} failed: {error}",
                )
                return False
            by_job: dict[str, list[str]] = {}
            for name, outcome in outcomes:
                by_job.setdefault(check_job_name(name), []).append(outcome)
            for job in required[provider]:
                results = by_job.get(job)
                if not results or any(each != "success" for each in results):
                    return False
            # Correction ce026a94 packet 3: passing checks prove nothing
            # about the failed merge unless the commit they tested
            # contains it (a repair's checks that ran before the failed
            # merge landed never saw its code).
            includes = getattr(port, "includes_commit", None)
            if not callable(includes):
                return False
            try:
                contained = includes(repository, failed_merge_sha, sha)
            except GitHubError as error:
                self._record_observation_failure(
                    project_key,
                    successor_merge_sha,
                    provider,
                    f"could not prove newer head {sha} contains failed "
                    f"merge {failed_merge_sha}: {error}",
                )
                return False
            if contained is not True:
                return False
        return True

    def _newer_head_passed_post_merge_ab(
        self,
        project_key: str,
        *,
        failed_merge_sha: str,
        successor_merge_sha: str,
    ) -> bool:
        """INFRA-551: True iff the newer head's OWN post-merge A/B run
        finished ``passed`` AND that run proved (``git merge-base
        --is-ancestor`` in the A/B checkout, listed in the finished
        event's ``contains``) that the head contains ``failed_merge_sha``
        -- the A/B form of INFRA-550's "passes the failed checks and
        contains the failed merge" proof. A head whose run is still in
        flight, errored, regressed, or never checked the failed merge is
        not a pass, so the regression stays ``failed`` and is repaired.
        """

        row = self._database.execute(
            "SELECT 1 FROM events WHERE event_type = ? "
            "AND aggregate_type = 'ci_merge_ledger' AND aggregate_id = ? "
            "AND json_extract(payload_json, '$.project_key') = ? "
            "AND json_extract(payload_json, '$.outcome') = 'passed' "
            "AND EXISTS (SELECT 1 FROM json_each(payload_json, '$.contains') "
            "WHERE value = ?) LIMIT 1",
            (
                POST_MERGE_AB_FINISHED,
                successor_merge_sha,
                project_key,
                failed_merge_sha,
            ),
        ).fetchone()
        return row is not None

    def _is_already_bound_corrective_of_other(
        self, project_key: str, merge_sha: str, excluded_failed_sha: str
    ) -> bool:
        """True iff ``merge_sha`` is already bound as some DIFFERENT
        failed row's corrective or successor -- a ``reviewer_ci_repair``
        OR a ``successful_successor`` binding (see
        :meth:`_supersede_failure_with_newer_head`). Either kind already
        gave ``merge_sha`` custody of one specific failure; consuming it
        again here would double-book that one real merge as the fix for
        two unrelated failures at once.
        """

        rows = self._database.execute(
            "SELECT merge_sha, correction_json FROM ci_merge_ledger "
            "WHERE project_key = ? AND merge_sha != ? "
            "AND state = 'corrected' AND correction_json IS NOT NULL",
            (project_key, excluded_failed_sha),
        ).fetchall()
        for row in rows:
            successor = _binding_successor(str(row["correction_json"]))
            if successor is not None and successor[1] == merge_sha:
                return True
        return False

    def _supersede_failed_item(
        self,
        project_key: str,
        *,
        failed_merge_sha: str,
        successor_merge_sha: str,
        guard: _ClaimGuard | None,
    ) -> None:
        stamp = self._now().isoformat()
        detail = sanitize_text(
            f"superseded by newer integration head {successor_merge_sha}"
        )
        binding = json.dumps(
            {"kind": "successful_successor", "merge_sha": successor_merge_sha},
            sort_keys=True,
            separators=(",", ":"),
        )
        suffix = ""
        parameters: list[object] = []
        if guard is not None:
            suffix = (
                " AND EXISTS (SELECT 1 FROM ci_reconciliation_claims "
                "WHERE project_key = ? AND event_id = ? AND state = 'claimed' "
                "AND owner_token = ? AND identity_json = ?)"
            )
            parameters = [
                guard.project_key,
                guard.event_id,
                guard.owner_token,
                guard.identity_json,
            ]
        with self._database.transaction() as connection:
            failed = connection.execute(
                "UPDATE ci_merge_ledger SET state = 'corrected', reason = ?, "
                "correction_json = ?, updated_at = ? WHERE project_key = ? "
                "AND merge_sha = ? AND state = 'failed'" + suffix,
                (
                    detail,
                    binding,
                    stamp,
                    project_key,
                    failed_merge_sha,
                    *parameters,
                ),
            )
            if failed.rowcount != 1:
                raise _OwnershipLost

    @property
    def capacity(self) -> int:
        return self._max_unresolved

    def stored_failure(self, project_key: str) -> CorrectionPacket | None:
        """The oldest durable CircleCI failure packet blocking intake, if any."""

        return self._stored_failure(project_key)

    def close_failure_for_rework(
        self,
        project_key: str,
        *,
        failed_candidate_sha: str,
        rework: CandidateManifest,
        correction_id: str,
    ) -> bool:
        """Durably close the failure that an admitted, authorized rework binds.

        Called only after the REWORK_READY candidate passed immutable
        manifest, channel generation, branch head, base, issue, and pull
        request validation and was admitted. Exactly the failed item with
        the bound candidate SHA on the rework's branch transitions to
        ``corrected``; the binding (event, rework SHA, correction id) is
        recorded. Replaying the same event is idempotent; a different event
        or item never changes another row. Never queries CI.
        """

        if canonical_wake_status(rework.status) != REWORK_READY:
            raise ValueError("only a REWORK_READY candidate can close a failure")
        binding = {
            "event_id": rework.event_id,
            "rework_sha": rework.candidate_sha,
            "correction_id": correction_id,
            "issues": list(rework.linear_issues),
        }
        stamp = self._now().isoformat()
        with self._database.transaction() as connection:
            # Reviewer correction f8413e18 packet 2: the rework may close
            # either the failed row bound directly to this candidate
            # identity, or a ledger-only failure whose escalation bound it
            # to this originating lane (see ``bind_failure_to_origin_lane_in``).
            # Reviewer correction f8413e18 packet 2: the rework closes
            # EXACTLY ONE failure -- the row bound directly to this
            # candidate identity, or the ledger-only failure whose
            # escalation binding names THIS correction id (and this
            # origin lane). Two failed repairs escalated to the same lane
            # can never be closed by one rework.
            cursor = connection.execute(
                "UPDATE ci_merge_ledger SET state = 'corrected', "
                "correction_json = ?, updated_at = ? "
                "WHERE project_key = ? AND state = 'failed' AND ("
                "(candidate_sha = ? AND candidate_branch = ? "
                "AND (correction_json IS NULL OR json_extract(correction_json, "
                "'$.kind') IS NOT 'escalated_to_origin')) OR ("
                "correction_json IS NOT NULL "
                "AND json_extract(correction_json, '$.kind') = 'escalated_to_origin' "
                "AND json_extract(correction_json, '$.correction_id') = ? "
                "AND json_extract(correction_json, '$.origin_candidate_sha') = ? "
                "AND json_extract(correction_json, '$.origin_branch') = ?))",
                (
                    json.dumps(binding, sort_keys=True, separators=(",", ":")),
                    stamp,
                    project_key,
                    failed_candidate_sha,
                    rework.branch,
                    correction_id,
                    failed_candidate_sha,
                    rework.branch,
                ),
            )
            if cursor.rowcount == 1:
                return True
            if cursor.rowcount > 1:
                raise ValueError(
                    "a rework must close exactly one failed CI item; "
                    f"{cursor.rowcount} rows matched correction {correction_id!r}"
                )
            row = connection.execute(
                "SELECT state, correction_json FROM ci_merge_ledger "
                "WHERE project_key = ? AND state = 'corrected' "
                "AND correction_json IS NOT NULL "
                "AND json_extract(correction_json, '$.correction_id') = ? "
                "AND json_extract(correction_json, '$.event_id') = ? "
                "ORDER BY rowid DESC LIMIT 1",
                (project_key, correction_id, rework.event_id),
            ).fetchone()
        if row is None or row["state"] != "corrected" or row["correction_json"] is None:
            return False
        recorded = json.loads(str(row["correction_json"]))
        return recorded.get("event_id") == rework.event_id

    def bind_failure_to_origin_lane_in(
        self,
        connection: Any,
        project_key: str,
        failed_merge_sha: str,
        *,
        origin_merge_sha: str,
        origin_branch: str,
        origin_candidate_sha: str,
        packet: CorrectionPacket,
        correction_id: str,
    ) -> None:
        """Bind a still-``failed`` ledger-only merge (a reviewer repair that
        failed) to the originating lane its escalation returned to
        (reviewer correction f8413e18 packet 2), on the caller's
        connection. The row STAYS ``failed`` -- intake on the lane stays
        blocked -- and its stored packet becomes ``packet``: the
        origin-bound correction (origin branch, reviewed head, and PR,
        with the repair merge's concrete failure evidence preserved), so
        :meth:`stored_failure`, ``authorized_rework``, and
        :meth:`close_failure_for_rework` all see ONE consistent identity
        the returned Fable lane can act on. Refuses (``ValueError``, no
        write) unless the row is ``failed``."""

        if not correction_id:
            raise ValueError("an escalation binding requires its correction id")
        stored = connection.execute(
            "SELECT packet_json FROM ci_merge_ledger "
            "WHERE project_key = ? AND merge_sha = ?",
            (project_key, failed_merge_sha),
        ).fetchone()
        rebound = _packet_to_dict(packet)
        # INFRA-384 S3: the rebound packet keeps the stored root-cause
        # groups, so the lane's rework and S4 still read them.
        prior = _decoded_packet(None if stored is None else stored["packet_json"])
        for key in _GROUP_PACKET_KEYS:
            if key in prior:
                rebound[key] = prior[key]
        if isinstance(rebound.get("failure_groups"), list):
            # Correction 804a4112 packet 6: each stored group is itself a
            # full packet dict carrying the FAILED repair merge's own
            # branch/pr_number/reviewed_sha. Left verbatim, a late group
            # or a regroup built from it (``group_correction_packet``)
            # would name the repair merge's candidate instead of the
            # origin lane's -- and could mismatch this correction's other
            # packets, which ``deliver_in`` already requires to bind the
            # same candidate. Apply the same ``to_origin`` rewrite the
            # caller already applied to the top-level packet to every
            # stored group, in this same transaction.
            rebound["failure_groups"] = [
                {
                    **group,
                    "branch": packet.branch,
                    "pr_number": packet.pr_number,
                    "reviewed_sha": packet.reviewed_sha,
                }
                if isinstance(group, dict)
                else group
                for group in rebound["failure_groups"]
            ]
        rebound["correction_id"] = correction_id
        binding = {
            "kind": "escalated_to_origin",
            "origin_merge_sha": origin_merge_sha,
            "origin_branch": origin_branch,
            "origin_candidate_sha": origin_candidate_sha,
            "failed_merge_sha": failed_merge_sha,
            "correction_id": correction_id,
        }
        cursor = connection.execute(
            "UPDATE ci_merge_ledger SET correction_json = ?, packet_json = ?, "
            "updated_at = ? "
            "WHERE project_key = ? AND merge_sha = ? AND state = 'failed'",
            (
                json.dumps(binding, sort_keys=True, separators=(",", ":")),
                json.dumps(rebound, sort_keys=True),
                self._now().isoformat(),
                project_key,
                failed_merge_sha,
            ),
        )
        if cursor.rowcount != 1:
            raise ValueError(
                f"merge {failed_merge_sha!r} in project {project_key!r} is not "
                "a failed CI item; it cannot be bound to an originating lane"
            )

    def resolve_pre_merge_gated(
        self, project_key: str, merge_sha: str, *, reason: str
    ) -> bool:
        """Durably resolve a merge whose CI was proven BEFORE it landed.

        INFRA-361 (Sol correction 0d222b2c packet 1): a founding aggregate
        merge that crossed the GitHub boundary only after
        :class:`~hermes_orchestrator.merge.AggregateMergeGate` proved the
        configured exact-head obligations durably successful owes no
        post-merge CI custody -- its CI is already proven, which is
        exactly why ``review.ci_pending`` is not written for it. This
        resolves its ledger row in the same settlement, with ZERO CircleCI
        calls, so the unresolved window is not held open by an item whose
        answer is already durable.

        Idempotent: a row that is not ``'unresolved'`` (already resolved,
        failed or corrected) is left exactly as found and reports
        ``False``.
        """

        return self._transition(
            project_key, merge_sha, "resolved", reason, None, guard=None
        )

    def record_postmerge_failure(
        self,
        project_key: str,
        merge_sha: str,
        *,
        reason: str,
        evidence: tuple[str, ...] = (),
    ) -> bool:
        """Record an already-landed merge's exact postmerge verification failure.

        INFRA-361: an aggregate founding merge that landed WITHOUT a
        successful gate is verified at the exact landed commit; when that
        verification does not prove every configured obligation, the
        failure is recorded here as an ordinary ``failed`` ledger item
        carrying the standard correction packet -- so the EXISTING CI
        repair/escalation custody (``CiSettlementTick`` ->
        ``register_ci_repair`` -> ``ci_repair_wakes``) takes it over with
        the CI/preview failures visible, and no duplicate merge is ever
        issued. Idempotent: a row that is no longer ``'unresolved'``
        reports ``False`` and is left as found.
        """

        item = next(
            (
                candidate
                for candidate in self.unresolved_items(project_key)
                if candidate.merge_sha == merge_sha
            ),
            None,
        )
        if item is None:
            return False
        check = CiCheck(
            outcome="failure", reason=sanitize_text(reason), evidence=evidence
        )
        return self._transition(
            project_key,
            merge_sha,
            "failed",
            reason,
            _failure_packet(item, check, provider="postmerge_verification"),
            guard=None,
        )

    def mark_corrected(self, project_key: str, merge_sha: str) -> None:
        """Durably close a failed item once its correction is completed."""

        with self._database.transaction() as connection:
            cursor = connection.execute(
                "UPDATE ci_merge_ledger SET state = 'corrected', "
                "updated_at = ? WHERE project_key = ? AND merge_sha = ? "
                "AND state = 'failed'",
                (self._now().isoformat(), project_key, merge_sha),
            )
        if cursor.rowcount != 1:
            raise ValueError("only a failed merged item can be marked corrected")

    def _blocked(
        self,
        project_key: str,
        packet: CorrectionPacket,
        *,
        resolved: tuple[str, ...],
        observation_errors: tuple[tuple[str, str, str], ...] = (),
    ) -> IntakeDecision:
        return IntakeDecision(
            kind="blocked_prior_failure",
            resolved=resolved,
            unresolved=tuple(
                item.merge_sha for item in self.unresolved_items(project_key)
            ),
            packet=packet,
            reason="a prior merged candidate failed CI",
            observation_errors=observation_errors,
        )

    def _stored_failure(self, project_key: str) -> CorrectionPacket | None:
        row = self._database.execute(
            "SELECT packet_json FROM ci_merge_ledger "
            "WHERE project_key = ? AND state = 'failed' "
            "ORDER BY recorded_at ASC, rowid ASC LIMIT 1",
            (project_key,),
        ).fetchone()
        if row is None or row["packet_json"] is None:
            return None
        return _packet_from_dict(json.loads(str(row["packet_json"])))

    def _row_state(self, project_key: str, merge_sha: str) -> str | None:
        row = self._database.execute(
            "SELECT state FROM ci_merge_ledger "
            "WHERE project_key = ? AND merge_sha = ?",
            (project_key, merge_sha),
        ).fetchone()
        return None if row is None else str(row["state"])

    def _transition(
        self,
        project_key: str,
        merge_sha: str,
        state: str,
        reason: str,
        packet: CorrectionPacket | None,
        *,
        guard: _ClaimGuard | None,
        packet_fields: dict[str, Any] | None = None,
    ) -> bool:
        """Compare-and-swap one unresolved item; report whether we won.

        When the transition happens during an event reconciliation, the
        same transaction requires the event's claim to still be held by
        this worker's exact owner token and identity; a stale owner can
        therefore never mutate the ledger. ``packet_fields`` (INFRA-384)
        are merged into the stored packet object beside its fields.
        """

        packet_json = (
            json.dumps(
                {**_packet_to_dict(packet), **(packet_fields or {})},
                sort_keys=True,
                separators=(",", ":"),
            )
            if packet is not None
            else None
        )
        sql = (
            "UPDATE ci_merge_ledger SET state = ?, reason = ?, "
            "packet_json = ?, updated_at = ? "
            "WHERE project_key = ? AND merge_sha = ? "
            "AND state = 'unresolved'"
        )
        parameters: list[object] = [
            state,
            sanitize_text(reason),
            packet_json,
            self._now().isoformat(),
            project_key,
            merge_sha,
        ]
        if guard is not None:
            sql += (
                " AND EXISTS (SELECT 1 FROM ci_reconciliation_claims "
                "WHERE project_key = ? AND event_id = ? "
                "AND state = 'claimed' AND owner_token = ? "
                "AND identity_json = ?)"
            )
            parameters.extend(
                [
                    guard.project_key,
                    guard.event_id,
                    guard.owner_token,
                    guard.identity_json,
                ]
            )
        with self._database.transaction() as connection:
            cursor = connection.execute(sql, tuple(parameters))
        return cursor.rowcount == 1

    def _require_ownership(self, guard: _ClaimGuard | None) -> None:
        """Abort a stale event reconciliation the moment ownership is gone."""

        if guard is None:
            return
        if not self._claim_still_owned(self._database, guard):
            raise _OwnershipLost


class CircleCiIntakeGate:
    """INFRA-165 implementation of the review-intake validation port.

    Ordered before the GitHub pull-request gate so all prior merged items
    are reconciled before the new candidate is reviewed, prepared, or its
    pull request considered. The reconciliation is bound to the candidate's
    wake event: duplicate or stale events replay the recorded decision with
    zero CI calls. Fails closed by raising typed
    :class:`CandidateRejected` subclasses that carry the routing payload.
    """

    def __init__(
        self,
        window: CiWindow,
        *,
        corrections: ReworkAuthorizer | None = None,
        settle_folds: Callable[[str], object] | None = None,
    ) -> None:
        self._window = window
        self._corrections = corrections
        # INFRA-601 (critique I1): ``ReviewService.settle_folded_red_base_
        # corrections``, the SAME fold settlement ``CiSettlementTick``
        # runs. This reconciliation records greens too, and a green that
        # closes a red run must settle its folds here rather than leave
        # them unparked until the next ci-settle tick.
        self._settle_folds = settle_folds

    def validate(
        self, project_key: str, candidate: CandidateManifest
    ) -> None:
        identity = ReconciliationIdentity(
            status=candidate.status,
            candidate_sha=candidate.candidate_sha,
            base_sha=candidate.base_sha,
            branch=candidate.branch,
            issues=tuple(sorted(candidate.linear_issues)),
        )
        decision = self._window.reconcile_event(
            project_key, candidate.event_id, identity
        )
        if decision.resolved and self._settle_folds is not None:
            # Fail-soft, exactly as in the tick: a settlement error never
            # decides intake, and the next tick retries it. Idempotent: a
            # settled fold is no longer a fold.
            try:
                self._settle_folds(project_key)
            except Exception as error:
                print(
                    "ci intake: red-base fold settlement failed for "
                    f"{project_key!r}: {type(error).__name__}: {error}",
                    file=sys.stderr,
                )
        if decision.kind == "blocked_prior_failure":
            packet = decision.packet
            # A failed merge owns its source branch; it is not a project-wide
            # mutex. Keep unrelated issue lanes moving while that branch is
            # corrected.
            if packet is not None and candidate.branch != packet.branch:
                return
            if (
                packet is not None
                and self._corrections is not None
                and self._corrections.authorized_rework(project_key, candidate, packet)
                is not None
            ):
                # An explicitly authorized rework of the failed item may be
                # admitted; the failure is closed only after full admission.
                if len(decision.unresolved) >= self._window.capacity:
                    raise MergeWindowExhausted(
                        "the unresolved merged-candidate window is full; "
                        "rework intake deferred until a prior pipeline resolves",
                        unresolved=decision.unresolved,
                    )
                return
            raise PriorMergeFailed(
                "a prior merged candidate failed CircleCI and must be "
                "corrected before any new intake",
                packet=decision.packet,
            )
        if decision.kind == "deferred_window_full":
            raise MergeWindowExhausted(
                "two merged candidates are still unresolved; intake is "
                "deferred until a prior pipeline resolves",
                unresolved=decision.unresolved,
            )


def _binding_rework(correction_json: str) -> tuple[str, str] | None:
    """The exact ``(event_id, rework_sha)`` a Fable-rework binding
    (:meth:`CiWindow.close_failure_for_rework`) recorded, or ``None`` for
    any other binding shape."""

    try:
        binding = json.loads(correction_json)
    except (TypeError, ValueError):
        return None
    if not isinstance(binding, dict) or "kind" in binding:
        return None
    event_id = binding.get("event_id")
    rework_sha = binding.get("rework_sha")
    if not isinstance(event_id, str) or not event_id:
        return None
    if not isinstance(rework_sha, str) or not rework_sha:
        return None
    return (event_id, rework_sha)


def _binding_successor(correction_json: str) -> tuple[str, str] | None:
    """Decode one ``correction_json`` value into ``(kind, successor)``.

    Only the two binding kinds that name a specific successor merge sha
    are followable: ``reviewer_ci_repair`` (:meth:`CiWindow.bind_reviewer_repair_in`,
    key ``corrective_merge_sha``) and ``successful_successor``
    (:meth:`CiWindow._supersede_failed_item`, key ``merge_sha``). Every
    other shape -- a Fable-rework binding (no ``kind`` key at all), any
    other/unrecognized ``kind``, or JSON that is malformed or not an
    object -- is not a followable lineage hop and returns ``None``.
    """

    try:
        binding = json.loads(correction_json)
    except (TypeError, ValueError):
        return None
    if not isinstance(binding, dict):
        return None
    kind = binding.get("kind")
    if kind == "reviewer_ci_repair":
        successor = binding.get("corrective_merge_sha")
    elif kind == "successful_successor":
        successor = binding.get("merge_sha")
    else:
        return None
    if not isinstance(successor, str) or not successor:
        return None
    return (kind, successor)


def _validated_claim(row: Any) -> _ClaimRow:
    """Strictly validate one claim row before any decision or CI call.

    Malformed values fail closed as :class:`ReconciliationClaimCorrupt`;
    the lease timestamp must parse as an aware datetime — expiry is never
    decided by string comparison.
    """

    identity_json = row["identity_json"]
    state = row["state"]
    owner_token = row["owner_token"]
    lease_raw = row["lease_expires_at"]
    if not isinstance(identity_json, str) or not identity_json:
        raise ReconciliationClaimCorrupt(
            "claim identity is malformed; no CI queries were made"
        )
    if state not in ("claimed", "decided"):
        raise ReconciliationClaimCorrupt(
            "claim state is malformed; no CI queries were made"
        )
    if not isinstance(owner_token, str) or _TOKEN_PATTERN.match(owner_token) is None:
        raise ReconciliationClaimCorrupt(
            "claim owner token is malformed; no CI queries were made"
        )
    if not isinstance(lease_raw, str) or not lease_raw:
        raise ReconciliationClaimCorrupt(
            "claim lease timestamp is missing; no CI queries were made"
        )
    try:
        parsed = datetime.fromisoformat(lease_raw)
    except ValueError as error:
        raise ReconciliationClaimCorrupt(
            "claim lease timestamp is unparseable; no CI queries were made"
        ) from error
    if parsed.tzinfo is None:
        raise ReconciliationClaimCorrupt(
            "claim lease timestamp is not timezone-aware; no CI queries "
            "were made"
        )
    return _ClaimRow(
        identity_json=identity_json,
        state=str(state),
        owner_token=owner_token,
        lease_raw=lease_raw,
        lease_expires_at=parsed,
    )


#: INFRA-333: human-readable labels for a failure packet's provider tag.
#: An unrecognized provider key (e.g. ``record_postmerge_failure``'s
#: out-of-band ``"postmerge_verification"``) falls back to itself.
_PROVIDER_LABELS = {
    "circleci": "CircleCI",
    "github_actions": "GitHub Actions",
    "github_pull_request": "GitHub pull-request checks",
    "postmerge_verification": "post-merge verification",
    "post_merge_ab": "post-merge A/B comparison",
}

#: INFRA-550: the authorities whose adapters answer per named check
#: (``check_outcomes``), so a newer head must pass the SAME check before
#: it may supersede a failure of it.
_NAMED_CHECK_AUTHORITIES = frozenset({"github_actions", "github_pull_request"})

#: INFRA-551: the post-merge A/B comparison's failure authority, and the
#: journal event its runner (``post_merge_ab``) records each result with.
#: A newer head supersedes an A/B regression only once its own A/B run
#: passed and proved it contains the failed merge
#: (:meth:`CiWindow._newer_head_passed_post_merge_ab`).
POST_MERGE_AB_AUTHORITY = "post_merge_ab"
POST_MERGE_AB_FINISHED = "ci_window.post_merge_ab_finished"
#: The one "named check" an A/B regression names.
POST_MERGE_AB_CHECK = "ab:diff"


def _named_failed_checks(packet_json: Any) -> dict[str, frozenset[str]]:
    """INFRA-550: the failing GitHub checks a stored failure names, as
    ``{authority: {job, ...}}``, from its root-cause signatures'
    ``(authority, job)`` pairs for the two GitHub authorities (the only
    ones whose adapters can answer per named check).

    INFRA-551: a post-merge A/B regression names the one check
    ``{"post_merge_ab": {"ab:diff"}}``, so it too is superseded only by a
    head proven to pass it (its own A/B run passed and contains the
    failed merge), never by a merely newer unresolved head.

    Empty for a failure with no such signature -- CircleCI, a
    pre-INFRA-384 packet, a post-merge verification -- which keeps the
    pre-INFRA-550 supersede rule (and INFRA-249's double-booking guard):
    the newer head supersedes and is judged by its own reconciliation.
    """

    required: dict[str, set[str]] = {}
    for group in failure_group_packets(packet_json):
        signature = group.get("failure_signature")
        if not isinstance(signature, dict):
            continue
        authority = signature.get("authority")
        job = signature.get("job")
        if authority in _NAMED_CHECK_AUTHORITIES and isinstance(job, str):
            required.setdefault(str(authority), set()).add(job)
        elif authority == POST_MERGE_AB_AUTHORITY:
            required.setdefault(POST_MERGE_AB_AUTHORITY, set()).add(
                POST_MERGE_AB_CHECK
            )
    return {authority: frozenset(jobs) for authority, jobs in required.items()}


def _failure_packet(
    item: UnresolvedMerge, check: CiCheck, *, provider: str = "circleci"
) -> CorrectionPacket:
    """Bind one CI authority's failure to the reviewed candidate identity.

    The packet's branch and reviewed SHA are the prior lead's feature
    branch and candidate SHA; the merge commit is named separately inside
    the evidence. Every free-text field is sanitized and bounded.
    ``provider`` names WHICH required authority (CircleCI, GitHub
    Actions, or an out-of-band post-merge verification) produced this
    failure, so a stored packet is never ambiguous about its source.
    """

    label = _PROVIDER_LABELS.get(provider, provider)
    details = "; ".join(check.evidence) if check.evidence else check.reason
    evidence = sanitize_text(f"{label} merge {item.merge_sha}: {details}", 600)
    required_tests = required_tests_for(label, check.evidence)
    return CorrectionPacket(
        severity="Critical",
        repository=item.repository,
        branch=item.candidate_branch,
        pr_number=item.pr_number,
        reviewed_sha=item.candidate_sha,
        evidence=evidence,
        acceptance_criterion=(
            f"{label} workflows for the merged candidate succeed on the "
            "integration branch"
        ),
        required_correction=sanitize_text(
            f"Fix the {label} failure for merged PR #{item.pr_number} "
            f"({check.reason}) and deliver a corrected candidate",
            400,
        ),
        required_tests=required_tests,
    )


def _failure_group_fields(
    item: UnresolvedMerge, failures: list[tuple[str, CiCheck]]
) -> dict[str, Any]:
    """INFRA-384 S1: the root-cause groups stored beside a failure packet.

    The stored packet's own fields stay exactly the pre-INFRA-384 packet
    for the FIRST failing authority, so every existing single-packet
    reader is unchanged. One group adds only its ``group_key`` and
    ``failure_signature`` to that packet; two or more add
    ``failure_groups``, one full packet object per group (each with its
    own ``group_key``, ``failure_signature`` and ``reproduction``), read
    back by :func:`failure_group_packets`.
    """

    entries = _failure_group_entries(item, failures)
    if len(entries) == 1:
        return {
            "group_key": entries[0]["group_key"],
            "failure_signature": entries[0]["failure_signature"],
        }
    return {"failure_groups": entries}


def _failure_group_entries(
    item: UnresolvedMerge, failures: list[tuple[str, CiCheck]]
) -> list[dict[str, Any]]:
    """One full stored group packet per root-cause group of ``failures``."""

    groups = group_failures(
        failures, merge_sha=item.merge_sha, labels=_PROVIDER_LABELS
    )
    return [
        {
            **_packet_to_dict(
                _failure_packet(
                    item,
                    CiCheck(
                        outcome="failure",
                        reason=group.reason,
                        evidence=group.evidence,
                    ),
                    provider=group.signature.authority,
                )
            ),
            "group_key": group.group_key,
            "failure_signature": group.signature.as_dict(),
            "reproduction": group.reproduction,
        }
        for group in groups
    ]


#: INFRA-384: the stored packet keys that describe root-cause groups and
#: their bookkeeping; carried across an origin-lane rebinding.
_GROUP_PACKET_KEYS = (
    "group_key",
    "failure_signature",
    "failure_groups",
    "pending_authorities",
)


def _pending_authorities(packet_json: Any) -> list[str]:
    """The authorities a stored failure recorded with no terminal result."""

    pending = _decoded_packet(packet_json).get("pending_authorities")
    if not isinstance(pending, list):
        return []
    return [str(each) for each in pending if isinstance(each, str)]


def _standalone_group_entry(decoded: dict[str, Any], merge_sha: str) -> dict[str, Any]:
    """A one-group stored packet as a full ``failure_groups`` entry."""

    signature = decoded.get("failure_signature") or {}
    authority = str(signature.get("authority", ""))
    return {
        **_packet_to_dict(_packet_from_dict(decoded)),
        "group_key": decoded["group_key"],
        "failure_signature": signature,
        "reproduction": signature_reproduction(
            FailureSignature(
                authority=authority,
                job=str(signature.get("job", "")),
                test_module=signature.get("test_module"),
                error_class=signature.get("error_class"),
            ),
            _PROVIDER_LABELS.get(authority, authority),
            merge_sha,
        ),
    }


#: INFRA-578: review states in which a replacement candidate is still on
#: its way to merging (or merged, awaiting its ledger row). Any other state
#: (``corrections_required``, ``superseded``, ``stale``, ...) settled it
#: without a merge.
_FIX_IN_FLIGHT_REVIEW_STATES = frozenset(
    {"approved", "merged", "blocked", "reconciliation_required"}
)

#: INFRA-578: the stored packet keys that name which groups a packet holds.
_GROUP_SHAPE_KEYS = ("group_key", "failure_signature", "failure_groups", "late")

#: The ``CorrectionPacket`` fields a stored packet carries (``_packet_to_dict``).
_PACKET_FIELD_KEYS = (
    "severity",
    "repository",
    "branch",
    "pr_number",
    "reviewed_sha",
    "evidence",
    "acceptance_criterion",
    "required_correction",
    "required_tests",
)


def ci_correction_repair_live(
    reader: Any, *, project_key: str, correction_id: str
) -> bool:
    """Whether ``correction_id`` is this project's ``ci_failure`` correction
    and its repair lineage is still live -- the rule
    :meth:`CiWindow._ci_correction_active` documents, as a read over any
    reader so ``red_run.red_base_folds`` (INFRA-601) asks the SAME question
    the red-base coverage asks."""

    lineage = ci_repair_lineage_in(
        reader, project_key=project_key, correction_id=correction_id
    )
    if not lineage:
        return False
    tail = lineage[-1]
    if tail.state in ACTIVE_CORRECTION_STATES:
        return True
    return tail.replacement is not None and _fix_in_flight_in(
        reader, project_key, tail.replacement
    )


def ci_correction_repaired_green(
    reader: Any, *, project_key: str, correction_id: str
) -> bool:
    """INFRA-601: whether ``correction_id``'s repair lineage ended in a fix
    that landed green -- its tail was retired by a replacement candidate
    whose own ``ci_merge_ledger`` row is ``resolved``. The complement of
    :func:`ci_correction_repair_live`'s "fix in flight" once the fix
    settled: ``red_run.red_base_folds`` keeps such a correction as its
    closed run's repair unit, so the unit never changes when its own fix
    closes the run."""

    lineage = ci_repair_lineage_in(
        reader, project_key=project_key, correction_id=correction_id
    )
    if not lineage or lineage[-1].replacement is None:
        return False
    merged = reader.execute(
        "SELECT state FROM ci_merge_ledger WHERE project_key = ? "
        "AND candidate_sha = ? ORDER BY recorded_at DESC, rowid DESC LIMIT 1",
        (project_key, lineage[-1].replacement),
    ).fetchone()
    return merged is not None and str(merged["state"]) == "resolved"


def _fix_in_flight_in(reader: Any, project_key: str, candidate_sha: str) -> bool:
    """INFRA-578: whether a replacement candidate's review or merge has not
    settled yet (see :func:`ci_correction_repair_live`)."""

    merged = reader.execute(
        "SELECT state FROM ci_merge_ledger WHERE project_key = ? "
        "AND candidate_sha = ? ORDER BY recorded_at DESC, rowid DESC LIMIT 1",
        (project_key, candidate_sha),
    ).fetchone()
    if merged is not None:
        return str(merged["state"]) == "unresolved"
    review = reader.execute(
        "SELECT state FROM reviews WHERE project_key = ? AND reviewed_sha = ? "
        "ORDER BY created_at DESC, rowid DESC LIMIT 1",
        (project_key, candidate_sha),
    ).fetchone()
    # No review yet: the wake is registered and awaits its reviewer.
    return review is None or str(review["state"]) in _FIX_IN_FLIGHT_REVIEW_STATES


def _packet_groups(decoded: dict[str, Any]) -> tuple[dict[str, Any], ...]:
    """:func:`failure_group_packets` for an already-decoded packet."""

    groups = decoded.get("failure_groups")
    if isinstance(groups, list):
        return tuple(group for group in groups if isinstance(group, dict))
    if "group_key" in decoded:
        return (decoded,)
    return ()


def _red_base_basis(decoded: dict[str, Any]) -> dict[str, Any]:
    """INFRA-578: the full failure a stored packet describes, with any
    red-base record removed.

    A partially covered packet keeps its full failure under
    ``red_base.original``. A group that reached the current packet later
    (a late authority result) is appended to it, so it is never lost.
    """

    red_base = decoded.get("red_base")
    original = red_base.get("original") if isinstance(red_base, dict) else None
    if not isinstance(original, dict):
        return {key: value for key, value in decoded.items() if key != "red_base"}
    groups = list(_packet_groups(original))
    known = {str(group.get("group_key")) for group in groups}
    extra = [
        group
        for group in _packet_groups(decoded)
        if str(group.get("group_key")) not in known
    ]
    if not extra:
        return original
    return _packet_with_groups(original, [*groups, *extra])


def _packet_with_groups(
    basis: dict[str, Any], groups: list[dict[str, Any]]
) -> dict[str, Any]:
    """INFRA-578: ``basis`` holding exactly ``groups``, in the shape
    :func:`_failure_group_fields` writes. The top-level packet is the first
    group's, so single-packet readers name a group this packet holds."""

    fields = {
        key: value for key, value in basis.items() if key not in _GROUP_SHAPE_KEYS
    }
    first = groups[0]
    fields.update({key: first[key] for key in _PACKET_FIELD_KEYS if key in first})
    if len(groups) >= 2:
        fields["failure_groups"] = groups
        return fields
    fields["group_key"] = first["group_key"]
    fields["failure_signature"] = first.get("failure_signature")
    if first.get("late") is True:
        fields["late"] = True
    return fields


def _derived_group_key(*parts: str) -> str:
    digest = hashlib.sha256("\x1f".join(parts).encode("utf-8")).hexdigest()
    return digest[:12]


def _merged_group_entry(members: list[dict[str, Any]]) -> dict[str, Any]:
    """INFRA-384 S4: one group standing for ``members`` (a Builder merge)."""

    member_keys = sorted(
        set().union(*(group_aliases(member) for member in members))
    )
    first = members[0]
    reproductions = [
        str(member["reproduction"])
        for member in members
        if isinstance(member.get("reproduction"), str) and member["reproduction"]
    ]
    merged = {
        **first,
        "evidence": sanitize_text(
            "; ".join(str(member.get("evidence", "")) for member in members), 600
        ),
        "required_tests": list(
            dict.fromkeys(
                str(test)
                for member in members
                for test in member.get("required_tests", [])
            )
        ),
        "reproduction": sanitize_text(" && ".join(dict.fromkeys(reproductions)), 400),
        "group_key": _derived_group_key("merge", *member_keys),
        "member_keys": member_keys,
    }
    # Late only when every member was late (INFRA-384 critique finding 2).
    merged.pop("late", None)
    if all(member.get("late") is True for member in members):
        merged["late"] = True
    return merged


def _split_group_entry(parent: dict[str, Any], tests: list[str]) -> dict[str, Any]:
    """INFRA-384 S4: one part of a Builder split of ``parent``."""

    entry = {
        key: value for key, value in parent.items() if key != "member_keys"
    }
    parent_key = str(parent["group_key"])
    return {
        **entry,
        "evidence": sanitize_text("; ".join(tests), 600),
        "required_tests": tests,
        "group_key": _derived_group_key("split", parent_key, *tests),
        "parent_key": parent_key,
    }


def group_aliases(group: dict[str, Any]) -> set[str]:
    """Every group key one stored group answers to: its own, and the keys
    a Builder regroup folded into it (``member_keys``) or split it from
    (``parent_key``)."""

    aliases = {str(group.get("group_key"))}
    members = group.get("member_keys")
    if isinstance(members, list):
        aliases.update(str(member) for member in members)
    parent = group.get("parent_key")
    if isinstance(parent, str) and parent:
        aliases.add(parent)
    return aliases


def failure_group_packets(packet_json: Any) -> tuple[dict[str, Any], ...]:
    """Every root-cause group packet stored in one ledger ``packet_json``.

    INFRA-384 S1. A multi-group failure answers its ``failure_groups``; a
    single-group failure answers the stored packet itself; a packet
    written before INFRA-384 (no ``group_key``) or a missing/malformed
    one answers ``()``.
    """

    if not packet_json:
        return ()
    try:
        decoded = json.loads(packet_json)
    except (TypeError, ValueError):
        return ()
    if not isinstance(decoded, dict):
        return ()
    groups = decoded.get("failure_groups")
    if isinstance(groups, list):
        return tuple(group for group in groups if isinstance(group, dict))
    if "group_key" in decoded:
        return (decoded,)
    return ()


def _decoded_packet(packet_json: Any) -> dict[str, Any]:
    """A stored ``packet_json`` as a dict; ``{}`` when missing or malformed."""

    if not packet_json:
        return {}
    try:
        decoded = json.loads(packet_json)
    except (TypeError, ValueError):
        return {}
    return decoded if isinstance(decoded, dict) else {}


def group_correction_packet(group: dict[str, Any]) -> CorrectionPacket:
    """INFRA-384 S2: one stored group packet as a correction packet that
    keeps its ``group_key`` and ``reproduction``."""

    reproduction = group.get("reproduction")
    return dataclasses.replace(
        _packet_from_dict(group),
        group_key=str(group["group_key"]),
        reproduction=(
            reproduction if isinstance(reproduction, str) and reproduction else None
        ),
    )


def _packet_to_dict(packet: CorrectionPacket) -> dict[str, Any]:
    return {
        "severity": packet.severity,
        "repository": packet.repository,
        "branch": packet.branch,
        "pr_number": packet.pr_number,
        "reviewed_sha": packet.reviewed_sha,
        "evidence": packet.evidence,
        "acceptance_criterion": packet.acceptance_criterion,
        "required_correction": packet.required_correction,
        "required_tests": list(packet.required_tests),
    }


def _packet_evidence(packet_json: Any) -> str | None:
    """The ``evidence`` line of a stored failure packet, or ``None``.

    INFRA-446 critique F2. Unlike :meth:`CiWindow.failure_packet` this is
    not scoped to a ledger state -- the already-``corrected`` rows it
    reads are exactly the ones that path excludes -- and it is total: a
    missing, malformed or non-object ``packet_json`` answers ``None``,
    which every caller treats as "not proven".
    """

    if not packet_json:
        return None
    try:
        decoded = json.loads(packet_json)
    except (TypeError, ValueError):
        return None
    if not isinstance(decoded, dict):
        return None
    evidence = decoded.get("evidence")
    return evidence if isinstance(evidence, str) else None


def _packet_from_dict(value: dict[str, Any]) -> CorrectionPacket:
    return CorrectionPacket(
        severity=value["severity"],
        repository=value["repository"],
        branch=value["branch"],
        pr_number=value["pr_number"],
        reviewed_sha=value["reviewed_sha"],
        evidence=value["evidence"],
        acceptance_criterion=value["acceptance_criterion"],
        required_correction=value["required_correction"],
        required_tests=tuple(value["required_tests"]),
    )


def _decision_to_json(decision: IntakeDecision) -> str:
    """Serialize a decision as a durable audit record.

    Replays never deserialize this back into a decision: every replay
    derives its result from current committed ledger state via
    ``CiWindow._decision_from_committed``.
    """

    return json.dumps(
        {
            "kind": decision.kind,
            "resolved": list(decision.resolved),
            "unresolved": list(decision.unresolved),
            "reason": decision.reason,
            "packet": (
                _packet_to_dict(decision.packet)
                if decision.packet is not None
                else None
            ),
        },
        sort_keys=True,
        separators=(",", ":"),
    )
