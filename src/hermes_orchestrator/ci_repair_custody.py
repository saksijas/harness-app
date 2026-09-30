"""INFRA-364: durable custody binding one corrective PR to one unresolved
CI lineage terminal of a settling aggregate pull request.

``designate``/``release`` (``merge.AggregatePrCoordinator``) refuse while
an aggregate pull request is ``settling`` with stacked members -- and
``ci_window.CiWindow.bind_reviewer_repair_in`` only accepts a ``failed``
ledger row, never an ``unresolved`` one. When the settling aggregate's
own lineage (``CiWindow.resolve_lineage``) follows a
``successful_successor`` binding to a terminal that CircleCI has not yet
classified terminally, neither existing primitive can bind the
independently reviewed corrective work that will fix it. :class:`CiRepairCustody`
is that durable binding: it never touches ``aggregate_pull_requests`` or
``aggregate_stack_members``, never calls CI, and is the sole owner of the
``ci_repair_custody`` table (migration 0116).
"""

from __future__ import annotations

import json
import secrets
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Protocol

from hermes_orchestrator.ci_window import CiWindow
from hermes_orchestrator.config import ProjectConfig
from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventInput, EventStore
from hermes_orchestrator.github import GitHubError, PullRequest
from hermes_orchestrator.merge import ProvenMerge, _digest


class GithubPullReader(Protocol):
    """The single read the corrective-PR proof depends on.

    The same ``get_pull_request(repository, number) -> PullRequest``
    shape :class:`hermes_orchestrator.merge.MergeClient` uses -- a plain
    read, never a mutation, never a CI query.
    """

    def get_pull_request(self, repository: str, number: int) -> PullRequest: ...


class CiRepairCustodyRefused(RuntimeError):
    """A :class:`CiRepairCustody` mutation refused before any write.

    ``code`` is the stable, machine-readable reason (the ``CODE_*``
    constants below) so a caller can classify a refusal without parsing
    the message -- the same shape
    :class:`hermes_orchestrator.merge.AggregateIdentityUnproven` uses.
    """

    def __init__(self, reason: str, *, code: str) -> None:
        super().__init__(reason)
        self.code = code


#: ``begin`` refusal codes.
CODE_UNKNOWN_PROJECT = "unknown_project"
CODE_CORRECTIVE_PR_UNPROVEN = "corrective_pr_unproven"
CODE_HEAD_DRIFT = "head_drift"
CODE_AGGREGATE_IDENTITY_MISMATCH = "aggregate_identity_mismatch"
CODE_CORRECTIVE_IS_AGGREGATE = "corrective_is_aggregate"
CODE_LINEAGE_MISMATCH = "lineage_mismatch"
CODE_LINEAGE_FAILED_USE_CI_REPAIR = "lineage_failed_use_ci_repair"
CODE_LEDGER_CONFLICT = "ledger_conflict"
CODE_CUSTODY_CONFLICT = "custody_conflict"
#: Coordinator clarification (mandatory acceptance boundary): the current
#: designated Merger identity/generation for the project (durable source:
#: ``reviewer_channels``, migrations 0003/0009) does not match the
#: caller's ``expected_merger_thread_id``/``expected_merger_generation``,
#: or no ``state = 'ready'`` channel exists at all -- "no live Merger" and
#: "a different one" are the same refusal, never distinguished by code.
CODE_MERGER_IDENTITY_MISMATCH = "merger_identity_mismatch"
#: No approved, unmerged ``reviews`` row exists for the corrective PR at
#: all -- an independent review has never authorized any head of it.
CODE_HEAD_UNREVIEWED = "head_unreviewed"
#: An approved, unmerged review exists for this corrective PR, but for a
#: SHA that is not the live head -- the review is stale, not absent.
CODE_HEAD_DRIFT_AFTER_REVIEW = "head_drift_after_review"

#: ``consume_landed_in`` refusal codes.
CODE_NO_LIVE_CUSTODY = "no_live_custody"
CODE_CONSUME_WRONG_PR = "consume_wrong_pr"
CODE_CONSUME_WRONG_REPOSITORY = "consume_wrong_repository"
CODE_CONSUME_WRONG_BRANCH = "consume_wrong_branch"
CODE_CONSUME_WRONG_HEAD = "consume_wrong_head"
#: Also used when more than one ``consumed`` row matches the replay
#: identity (project, pr_number, merge_sha) -- an ambiguous history is
#: never resolved by picking "the latest", so it refuses instead.
CODE_CONSUME_CONFLICT = "consume_conflict"
#: INFRA-375 packet 3: the live row has never been finalized
#: (``AggregatePrCoordinator.finalize`` has not authorized a combined
#: head for it -- ``finalized_head_sha IS NULL``, the ONLY shape an
#: ``'accepting'`` row can be in). There is no fallback to the row's
#: bare ``head_sha`` any more: an unfinalized row has no authorized head
#: at all, so exposing its PR as externally merged can never consume it.
CODE_CONSUME_NOT_FINALIZED = "consume_not_finalized"
#: INFRA-375 packet 3: the row IS finalized at the exact head the
#: corrective names, but no proven landing authorizes THIS merge sha for
#: it -- ``landed_merge_sha``/``landed_combined_head_sha`` (written only
#: by ``ReviewService._record_repair_landing`` once the founder's own
#: review settlement proves the merge, gated or not) are absent or name
#: a different merge/head. Consuming custody on the strength of an
#: externally-reported merge sha ALONE, with no durable proof this
#: process's own review settlement ever authorized or observed it,
#: bypasses admitted members and any configured merge gate entirely.
CODE_CONSUME_NOT_AUTHORIZED = "consume_not_authorized"
#: INFRA-375 correction 183f12dd (packet 1): the row IS finalized, and
#: ITS OWN ``landed_merge_sha``/``landed_combined_head_sha`` columns DO
#: agree with the reported merge -- but those columns are separately
#: written by ``ReviewService._record_repair_landing`` on a bare
#: ``state = 'finalizing'`` guard, with no compare-and-set of its own
#: against any merge-authorization identity. No ``aggregate_merge_
#: intents`` row (``merge.AggregateMergeGate``) exists at all for this
#: pull request: no merge was ever proven through the gate that
#: actually crossed the GitHub merge boundary for this custody's own
#: founding review.
CODE_CONSUME_NO_AUTHORIZATION = "consume_no_authorization"
#: INFRA-375 correction 183f12dd (packet 1), extended by correction
#: da7d3bf4: at least one ``aggregate_merge_intents`` row exists for
#: this pull request, but none is a ``'landed'`` intent bound to THIS
#: EXACT custody attempt's own immutable ``custody_id``, founding
#: review, founding candidate, authorized combined head and revision,
#: with a receipt naming exactly the reported merge sha. ``custody_id``
#: (never ``founding_review_id`` alone, and never the resettable
#: ``custody_revision``/``revision`` counters, which reset to 1 on
#: every fresh ``begin``) is what tells a genuinely foreign custody
#: attempt's intent apart from this one's, even when the same approved
#: review founds both. A foreign custody attempt's intent, a foreign
#: founding candidate, a stale revision, or an intent still
#: ``'observed'``/``'merging'`` (an external merge that may already
#: have crossed the GitHub boundary before its receipt was recorded)
#: are all this SAME refusal: the authorization on file does not prove
#: THIS landing. The supported recovery for a ``'merging'`` intent is
#: the ORDINARY review-settlement reconciliation path
#: (``ReviewService._reconcile_landed_founding_merge`` /
#: ``AggregateMergeGate.verify_landed``, which raises
#: ``ReconciliationRequired`` when reached through a review's own
#: settlement), never a blind ``ci-repair-merged`` retry -- once that
#: path records the receipt (and, on the repair shape,
#: ``_record_repair_landing`` writes the matching ``landed_*``
#: columns), a fresh ``ci-repair-merged`` call finds a genuinely
#: ``'landed'`` intent and succeeds.
CODE_CONSUME_AUTHORIZATION_MISMATCH = "consume_authorization_mismatch"

#: ``abandon`` refusal codes.
CODE_STALE_CUSTODY_REVISION = "stale_custody_revision"
CODE_MEMBERS_STACKED = "members_stacked"
CODE_INTENT_PENDING = "intent_pending"
#: INFRA-375 packet 2: an ``aggregate_merge_intents`` row for this exact
#: pull request is ``observed`` (bound but not yet re-proven at the
#: GitHub boundary), ``merging`` (mid-flight -- the GitHub call may
#: already be in progress or its outcome unknown after a crash), or
#: ``landed`` (the merge already crossed the GitHub boundary but this
#: custody row has not yet been reconciled by ``consume_landed_in``).
#: Every one of those is an in-flight or unreconciled EXTERNAL merge
#: attempt for this exact custody's own pull request
#: (:class:`~hermes_orchestrator.merge.AggregateMergeGate`, keyed by
#: this row's OWN ``pr_number`` when it is the gate's target -- see
#: ``AggregateMergeGate._gate_target_row``); ``abandon`` must never
#: retire, supersede or rebind the custody underneath one. The typed
#: message names the exact intent state; the supported recovery is
#: retrying/reconciling that merge attempt (the ordinary review
#: settlement retry, or ``ci-repair-merged``/``consume_landed_in`` once
#: it has landed) -- never ``abandon``, which owns only the states where
#: no such intent is live.
CODE_MERGE_INTENT_LIVE = "merge_intent_live"
#: ``CODE_ABANDON_CONFLICT`` and ``CODE_CONSUME_CONFLICT``'s CAS-rowcount
#: branches are defensive and unreachable in practice: ``Database.
#: transaction()`` opens ``BEGIN IMMEDIATE`` (db.py ~522-531), so no
#: competing writer's own transaction can start, and land a mutation
#: between this method's SELECT and its CAS UPDATE, inside the single
#: transaction either method runs in.
CODE_ABANDON_CONFLICT = "abandon_conflict"

#: INFRA-375 packet 2: the exact ``aggregate_merge_intents`` states that
#: fence ``abandon`` -- an in-flight or unreconciled external merge
#: attempt for the custody's own pull request. ``'superseded'`` is dead
#: history (a later intent replaced it) and never blocks; there is no
#: ``'failed'`` state on this table at all -- a refused gate proof never
#: binds an intent in the first place
#: (:meth:`hermes_orchestrator.merge.AggregateMergeGate.prove` rolls its
#: whole transaction back on refusal).
LIVE_MERGE_INTENT_STATES = ("observed", "merging", "landed")

#: The two NON-terminal states -- exactly the rows the partial unique
#: index in migration 0116 enforces at most one of per project, and the
#: only states ``consume_landed_in``/``abandon`` may CAS out of.
LIVE_STATES = ("accepting", "finalizing")


@dataclass(frozen=True, slots=True)
class CiRepairCustodyRecord:
    """One durable ``ci_repair_custody`` row (migration 0116).

    Deliberately mirrors
    :class:`hermes_orchestrator.merge.AggregatePullRequest` field-for-field
    wherever the two rows share a concept, so a later slice's
    prepare/push/stack/finalize/merge wiring can operate on this table
    the same way it operates on ``aggregate_pull_requests``.
    """

    project_key: str
    #: One binding ATTEMPT's own identity -- lower hex of 16 random bytes,
    #: minted by :meth:`CiRepairCustody.begin` on every fresh row. Part of
    #: the primary key together with ``(project_key, pr_number)``, so a
    #: terminal row is never overwritten by a later ``begin`` for the
    #: same pull request -- see :meth:`CiRepairCustody.history`.
    custody_id: str
    repository: str
    pr_number: int
    branch: str
    base_branch: str
    head_sha: str
    revision: int
    custody_revision: int
    aggregate_pr_number: int
    aggregate_designation_revision: int
    origin_merge_sha: str
    unresolved_merge_sha: str
    lineage_chain: tuple[str, ...]
    state: str
    bound_at: str
    bound_by: str
    updated_at: str
    founding_review_id: str | None = None
    founding_candidate_sha: str | None = None
    finalized_head_sha: str | None = None
    #: INFRA-375: the ``ci_repair_wakes`` merge sha this custody was
    #: bound against when its origin's lineage settled ``failed`` with
    #: an ``escalated`` wake, rather than the ordinary ``unresolved``
    #: shape -- always equal to ``unresolved_merge_sha`` when set (the
    #: wake is keyed by the same ``(project_key, merge_sha)`` identity),
    #: and ``None`` for the ordinary unresolved-origin custody. Recorded
    #: so the landing composition (``MergeFlow.record_ci_repair_merged``)
    #: knows, from the custody row alone, that this corrective also owes
    #: the escalated wake's CAS and the founding review's restoration.
    escalated_wake_merge_sha: str | None = None
    #: The live Merger identity (``reviewer_channels.thread_id``/
    #: ``.generation``) this custody was bound under; re-checked on every
    #: mutation, including replay -- see :meth:`CiRepairCustody.begin`.
    merger_thread_id: str = ""
    merger_generation: int = 0
    intent_state: str = "none"
    intent_prior_head_sha: str | None = None
    intent_head_sha: str | None = None
    intent_candidate_sha: str | None = None
    intent_review_id: str | None = None
    intent_renewed_review_id: str | None = None
    intent_created_at: str | None = None
    landed_merge_sha: str | None = None
    landed_combined_head_sha: str | None = None
    landed_relation: str | None = None
    consumed_corrective_merge_sha: str | None = None
    #: True when the call that returned this record made ZERO writes
    #: because the identical inputs were already durably bound -- never
    #: an error; see :meth:`CiRepairCustody.begin` and
    #: :meth:`CiRepairCustody.consume_landed_in`.
    replayed: bool = False


def _opt(row: Any, column: str) -> str | None:
    value = row[column]
    return None if value is None else str(value)


def _receipt_merge_sha(receipt_json: str | None) -> str | None:
    """The receipt's own ``merge_sha`` string, or ``None`` for any shape
    that is not a JSON object naming one.

    INFRA-375 correction c5bdc241 (packet 1): a missing, malformed or
    keyless receipt, a non-object JSON value (``[]``, ``"x"``, ``5``,
    ``null``), and an object whose ``merge_sha`` is itself ``null`` or
    non-string all collapse to ``None`` here -- NEVER an untyped
    exception (``json.loads([])...get`` raised a bare
    ``AttributeError`` before this function existed, because a JSON
    array has no ``.get``) and never a wildcard match. The caller
    requires this to equal the reported corrective merge sha exactly;
    ``None`` can never do that, so every invalid shape refuses the same
    typed ``CODE_CONSUME_AUTHORIZATION_MISMATCH`` a foreign receipt
    already refused with, before any durable mutation.
    """

    if not receipt_json:
        return None
    try:
        parsed = json.loads(receipt_json)
    except (TypeError, ValueError):
        return None
    if not isinstance(parsed, dict):
        return None
    value = parsed.get("merge_sha")
    return value if isinstance(value, str) else None


def _row_to_record(row: Any, *, replayed: bool = False) -> CiRepairCustodyRecord:
    chain_raw = row["lineage_chain_json"]
    chain = tuple(json.loads(str(chain_raw))) if chain_raw is not None else ()
    return CiRepairCustodyRecord(
        project_key=str(row["project_key"]),
        custody_id=str(row["custody_id"]),
        repository=str(row["repository"]),
        pr_number=int(row["pr_number"]),
        branch=str(row["branch"]),
        base_branch=str(row["base_branch"]),
        head_sha=str(row["head_sha"]),
        revision=int(row["revision"]),
        custody_revision=int(row["custody_revision"]),
        aggregate_pr_number=int(row["aggregate_pr_number"]),
        aggregate_designation_revision=int(row["aggregate_designation_revision"]),
        origin_merge_sha=str(row["origin_merge_sha"]),
        unresolved_merge_sha=str(row["unresolved_merge_sha"]),
        lineage_chain=chain,
        state=str(row["state"]),
        bound_at=str(row["bound_at"]),
        bound_by=str(row["bound_by"]),
        updated_at=str(row["updated_at"]),
        founding_review_id=_opt(row, "founding_review_id"),
        founding_candidate_sha=_opt(row, "founding_candidate_sha"),
        finalized_head_sha=_opt(row, "finalized_head_sha"),
        escalated_wake_merge_sha=_opt(row, "escalated_wake_merge_sha"),
        merger_thread_id=str(row["merger_thread_id"]),
        merger_generation=int(row["merger_generation"]),
        intent_state=str(row["intent_state"]),
        intent_prior_head_sha=_opt(row, "intent_prior_head_sha"),
        intent_head_sha=_opt(row, "intent_head_sha"),
        intent_candidate_sha=_opt(row, "intent_candidate_sha"),
        intent_review_id=_opt(row, "intent_review_id"),
        intent_renewed_review_id=_opt(row, "intent_renewed_review_id"),
        intent_created_at=_opt(row, "intent_created_at"),
        landed_merge_sha=_opt(row, "landed_merge_sha"),
        landed_combined_head_sha=_opt(row, "landed_combined_head_sha"),
        landed_relation=_opt(row, "landed_relation"),
        consumed_corrective_merge_sha=_opt(row, "consumed_corrective_merge_sha"),
        replayed=replayed,
    )


def require_landing_authorization_in(
    connection: Any,
    project_key: str,
    *,
    pr_number: int,
    repository: str,
    custody_id: str,
    founding_review_id: str | None,
    founding_candidate_sha: str | None,
    custody_revision: int,
    revision: int,
    finalized_head: str,
    corrective_merge_sha: str,
) -> Any:
    """The exact ``aggregate_merge_intents`` row (``merge.
    AggregateMergeGate``) that durably authorizes THIS custody attempt's
    landing, or a typed :class:`CiRepairCustodyRefused`.

    INFRA-375 correction 183f12dd (packet 1): ``consume_landed_in``'s
    ``finalized_head_sha``/``landed_merge_sha``/``landed_combined_head_sha``
    checks alone never required the underlying merge-authorization
    identity that actually crossed the GitHub merge boundary for this
    custody's own founding review -- only the SEPARATELY WRITTEN
    landing-summary columns (``ReviewService._record_repair_landing``),
    guarded on a bare ``state = 'finalizing'``, with no compare-and-set
    of their own against any authorization at all. This reads the
    durable authority instead: the ``'landed'`` ``aggregate_merge_
    intents`` row bound to this EXACT custody attempt.

    INFRA-375 correction da7d3bf4: that first version compared only
    ``founding_review_id`` (an approved REVIEW's own id, not the custody
    ATTEMPT's) together with resettable numeric revisions
    (``custody_revision``/``revision``) -- neither is the custody
    attempt's own immutable identity. Custody A abandoned and rebegun as
    custody B for the SAME pull request under the SAME approved review
    (nothing about the review need change) mints a FRESH ``custody_id``
    but resets ``custody_revision`` to 1 and reuses the identical
    ``founding_review_id``; a landed intent authorized for A's landing
    could then satisfy this check for B. The exact durable identity is
    ``ci_repair_custody.custody_id`` (migration 0119's
    ``aggregate_merge_intents.custody_id``, bound by
    :meth:`~hermes_orchestrator.merge.AggregateMergeGate.prove` from the
    live custody row) -- compared here alongside the founding candidate
    (``founding_candidate_sha`` AND an independently recomputed
    ``candidate_digest``, never trusted from the row alone), the
    authorized combined head and the custody's own ``revision``/
    ``custody_revision``
    (``merge.AggregateMergeGate._gate_target_row``'s
    ``aggregate_revision``/``designation_revision`` for a repair row),
    and a receipt naming exactly the reported merge sha (both the
    ``merge_sha`` column and the ``receipt_json`` payload's own
    ``merge_sha`` field, which ``AggregateMergeGate.record_receipt``/
    ``verify_landed`` always write together -- an independent field
    disagreeing would mean a corrupted or hand-edited row).

    INFRA-375 correction c5bdc241 (packet 1): that version's receipt
    parse (``json.loads(receipt_json).get("merge_sha")``) mapped a
    missing, malformed or keyless receipt to ``None`` and then accepted
    ``None`` as a match -- a wildcard through the production
    ``MergeFlow`` boundary for a ``NULL``, malformed-JSON or ``{}``
    ``receipt_json`` -- and a non-object JSON value (``[]``) has no
    ``.get`` at all, so it escaped as an untyped ``AttributeError``
    rather than a typed refusal. :func:`_receipt_merge_sha` now parses
    strictly and returns ``None`` for every invalid shape (missing,
    malformed, non-object, keyless, non-string or ``null`` valued); the
    comparison below requires that result to equal
    ``corrective_merge_sha`` exactly, so ``None`` can never match a
    real (non-empty) reported sha and every invalid receipt shape
    refuses this SAME typed reason, with zero writes, exactly like a
    foreign one.

    Called from BOTH :meth:`CiRepairCustody.consume_landed_in` and
    ``MergeFlow._record_ci_repair_merged_transaction`` -- the latter
    BEFORE ``CiWindow.bind_custody_repair_in`` or any recovery write
    (defense in depth) -- so a foreign, stale or unproven authorization
    is refused identically, with zero writes, from either call site.
    Read-only: this never mutates ``aggregate_merge_intents`` or
    anything else.
    """

    rows = connection.execute(
        "SELECT * FROM aggregate_merge_intents WHERE project_key = ? "
        "AND pr_number = ? ORDER BY updated_at DESC, rowid DESC",
        (project_key, pr_number),
    ).fetchall()
    if not rows:
        raise CiRepairCustodyRefused(
            f"no aggregate_merge_intents row authorizes any merge for "
            f"pull request #{pr_number} in project {project_key!r}; the "
            "founding review's merge was never proven through the "
            "merge-authorization gate",
            code=CODE_CONSUME_NO_AUTHORIZATION,
        )
    # The candidate set an authorization for THIS pull request could ever
    # have been proven against -- exactly what
    # ``AggregateMergeGate._candidate_set_in`` computes -- so
    # ``candidate_digest`` is verified independently rather than trusted
    # from the row alone. A corrective/repair pull request's own
    # ``aggregate_stack_members`` rows are keyed by the AGGREGATE's pull
    # request, never the repair's, so this is ordinarily just the
    # founding candidate on its own; querying it here (rather than
    # assuming that) stays correct if that ever changes.
    stacked = connection.execute(
        "SELECT candidate_sha FROM aggregate_stack_members WHERE "
        "project_key = ? AND pr_number = ? AND state = 'stacked' "
        "ORDER BY candidate_sha",
        (project_key, pr_number),
    ).fetchall()
    candidates = {str(item["candidate_sha"]) for item in stacked}
    if founding_candidate_sha:
        candidates.add(founding_candidate_sha)
    expected_candidate_digest = _digest("candidates", sorted(candidates))
    for row in rows:
        if str(row["state"]) != "landed":
            continue
        # INFRA-375 correction c5bdc241 (packet 1): the receipt is
        # required, strictly parsed, and must name the EXACT reported
        # merge sha -- a missing, malformed, keyless, non-object or
        # keyless-typed receipt (NULL, "not json", ``[]``,
        # ``{"merge_sha": null}``, a foreign sha) all refuse here
        # exactly like any other mismatched field. There is no wildcard:
        # ``_receipt_merge_sha`` never raises and never stands in for a
        # missing receipt.
        if (
            str(row["repository"]) == repository
            and str(_opt(row, "custody_id") or "") == custody_id
            and str(row["founding_review_id"] or "") == str(founding_review_id or "")
            and str(row["founding_candidate_sha"] or "")
            == str(founding_candidate_sha or "")
            and str(row["candidate_digest"]) == expected_candidate_digest
            and str(row["combined_head_sha"]) == finalized_head
            and int(row["designation_revision"]) == custody_revision
            and int(row["aggregate_revision"]) == revision
            and str(row["merge_sha"] or "") == corrective_merge_sha
            and _receipt_merge_sha(_opt(row, "receipt_json")) == corrective_merge_sha
        ):
            return row
    raise CiRepairCustodyRefused(
        f"no aggregate_merge_intents row for pull request #{pr_number} in "
        f"project {project_key!r} authorizes custody attempt "
        f"{custody_id!r}'s landing at {corrective_merge_sha!r} for "
        f"finalized head {finalized_head!r}; the closest match names a "
        "different custody attempt, founding candidate, PR, head or "
        "revision, or its receipt does not agree with the reported merge",
        code=CODE_CONSUME_AUTHORIZATION_MISMATCH,
    )


class CiRepairCustody:
    """Durable, Merger-owned custody of one corrective PR per project.

    Binds ONE open corrective pull request to ONE exact ``unresolved`` CI
    lineage terminal belonging to a ``settling`` aggregate pull request,
    without ever mutating ``aggregate_pull_requests`` or
    ``aggregate_stack_members`` -- ``AggregatePrCoordinator.designate``
    and ``.release`` keep refusing exactly as before, both before and
    after this custody is bound.

    ``window`` MUST be constructed against the SAME :class:`Database`
    instance passed here: :meth:`begin` calls
    :meth:`hermes_orchestrator.ci_window.CiWindow.resolve_lineage` from
    inside its own open transaction, so the lineage read and the custody
    write are one atomic decision against the same connection.
    """

    def __init__(
        self,
        *,
        projects: Mapping[str, ProjectConfig],
        github: GithubPullReader,
        database: Database,
        window: CiWindow,
        now: Callable[[], datetime] | None = None,
    ) -> None:
        self._projects = projects
        self._github = github
        self._database = database
        self._window = window
        self._events = EventStore(database)
        self._now = now if now is not None else (lambda: datetime.now(UTC))

    # -- reads ------------------------------------------------------------

    def get(self, project_key: str) -> CiRepairCustodyRecord | None:
        """The project's live (``accepting``/``finalizing``) custody row."""

        placeholders = ", ".join("?" for _ in LIVE_STATES)
        row = self._database.execute(
            "SELECT * FROM ci_repair_custody WHERE project_key = ? "
            f"AND state IN ({placeholders})",
            (project_key, *LIVE_STATES),
        ).fetchone()
        return None if row is None else _row_to_record(row)

    def record(self, project_key: str, pr_number: int) -> CiRepairCustodyRecord | None:
        """The LIVE (``accepting``/``finalizing``) custody row for this
        pull request, or ``None``.

        A project can now carry more than one ``ci_repair_custody`` row
        per pull request over time (a fresh ``begin`` after an
        ``abandon`` or a ``consume``), so this is never "the first" or
        "the latest" row by position -- it is the one row whose state is
        still live, which the ``(project_key, pr_number, custody_id)``
        primary key makes at most one of by construction (the partial
        unique index enforces at most one LIVE row per project at all).
        See :meth:`history` for every row, terminal included.
        """

        placeholders = ", ".join("?" for _ in LIVE_STATES)
        row = self._database.execute(
            "SELECT * FROM ci_repair_custody WHERE project_key = ? AND "
            f"pr_number = ? AND state IN ({placeholders})",
            (project_key, pr_number, *LIVE_STATES),
        ).fetchone()
        return None if row is None else _row_to_record(row)

    def history(
        self, project_key: str, pr_number: int
    ) -> tuple[CiRepairCustodyRecord, ...]:
        """Every ``ci_repair_custody`` row ever bound for this pull
        request, live or terminal, oldest first -- for REPORTING only.

        Ordered by ``bound_at`` (when each row was FIRST bound); ``
        custody_revision`` is never a cross-row ordering key -- it is
        each row's OWN per-attempt CAS counter, reset to 1 by every
        fresh ``begin``, so a later attempt's revision can read LOWER
        than an earlier attempt's own (already-advanced) revision.
        ``rowid`` breaks a ``bound_at`` tie by true insertion order.

        Never used to resolve "the" custody for a mutation: every
        mutating method (:meth:`record`, :meth:`consume_landed_in`,
        :meth:`abandon`) selects the LIVE row explicitly instead.
        """

        rows = self._database.execute(
            "SELECT * FROM ci_repair_custody WHERE project_key = ? AND "
            "pr_number = ? ORDER BY bound_at ASC, rowid ASC",
            (project_key, pr_number),
        ).fetchall()
        return tuple(_row_to_record(row) for row in rows)

    # -- begin --------------------------------------------------------------

    def begin(
        self,
        project_key: str,
        pr_number: int,
        *,
        expected_head: str,
        aggregate_pr_number: int,
        expected_aggregate_designation_revision: int,
        unresolved_merge_sha: str,
        expected_merger_thread_id: str,
        expected_merger_generation: int,
        by: str,
    ) -> CiRepairCustodyRecord:
        """Bind ``pr_number`` as the project's live ci-repair custody.

        Every proof below runs BEFORE any write, and every refusal is
        typed with a stable ``code`` (the ``CODE_*`` constants). ``by``
        is audit metadata only -- it never establishes authority. Three
        durable authorities are proven from current state, every one of
        them INSIDE the same compare-and-set transaction as the write,
        so a replay re-checks all three rather than reusing a stale
        judgement:

        (a) the current designated MERGER IDENTITY for the project --
            ``reviewer_channels.thread_id``/``.generation`` (migrations
            0003/0009), the same durable row
            :meth:`hermes_orchestrator.reviews.ReviewService.
            _stale_settlement_reason` pins a settlement against --  must
            be ``state = 'ready'`` and exactly equal to
            ``expected_merger_thread_id``/``expected_merger_generation``;
        (b) an INDEPENDENT REVIEW authorizing the exact corrective PR
            head -- the most recent ``reviews`` row for this project/
            repository/pr_number must be ``state = 'approved'`` with
            ``merge_sha IS NULL`` (the same durable vocabulary
            :meth:`hermes_orchestrator.merge.AggregatePrCoordinator.
            _bound_member_review` reads), and its ``reviewed_sha`` must
            equal the live PR head; that review id is bound as
            ``founding_review_id``;
        (c) the AGGREGATE'S DESIGNATION IDENTITY -- the exact
            ``aggregate_pr_number``/``expected_aggregate_designation_
            revision``/``state == 'settling'`` proof, now also requiring
            the aggregate row's own ``repository`` to be the project's.

        An identical replay of an already-live binding -- including
        these three authorities, not merely the lineage/ledger identity
        -- returns the existing record with ``replayed=True`` and writes
        nothing; a replay whose Merger generation, review id, or any
        other bound identity no longer matches the live row refuses
        exactly like a fresh conflicting call.
        """

        project = self._projects.get(project_key)
        if project is None:
            raise CiRepairCustodyRefused(
                f"unknown project {project_key!r}", code=CODE_UNKNOWN_PROJECT
            )
        if pr_number == aggregate_pr_number:
            raise CiRepairCustodyRefused(
                f"pull request #{pr_number} is the aggregate pull request "
                "itself; a corrective custody target must be a different "
                "pull request",
                code=CODE_CORRECTIVE_IS_AGGREGATE,
            )
        try:
            pull = self._github.get_pull_request(project.github_repo, pr_number)
        except GitHubError as error:
            raise CiRepairCustodyRefused(
                f"could not read corrective pull request #{pr_number}: {error}",
                code=CODE_CORRECTIVE_PR_UNPROVEN,
            ) from error
        if pull.state != "open" or pull.merged:
            raise CiRepairCustodyRefused(
                f"corrective pull request #{pr_number} is not open",
                code=CODE_CORRECTIVE_PR_UNPROVEN,
            )
        if pull.draft:
            raise CiRepairCustodyRefused(
                f"corrective pull request #{pr_number} is a draft",
                code=CODE_CORRECTIVE_PR_UNPROVEN,
            )
        if (
            pull.head_repository != project.github_repo
            or pull.base_repository != project.github_repo
        ):
            raise CiRepairCustodyRefused(
                f"corrective pull request #{pr_number} head or base "
                f"repository is not the project repository "
                f"{project.github_repo!r}",
                code=CODE_CORRECTIVE_PR_UNPROVEN,
            )
        if pull.base_ref != project.integration_branch:
            raise CiRepairCustodyRefused(
                f"corrective pull request #{pr_number} base "
                f"{pull.base_ref!r} is not the integration branch "
                f"{project.integration_branch!r}",
                code=CODE_CORRECTIVE_PR_UNPROVEN,
            )
        if pull.head_sha != expected_head:
            raise CiRepairCustodyRefused(
                f"corrective pull request #{pr_number} live head "
                f"{pull.head_sha} is not the expected head {expected_head}",
                code=CODE_HEAD_DRIFT,
            )
        stamp = self._now().isoformat()
        with self._database.transaction() as connection:
            # (a) the current designated Merger identity/generation --
            # ``reviewer_channels`` (0003/0009), the exact row and
            # predicate ``reviews.ReviewService._stale_settlement_reason``
            # pins a settlement against.
            channel_row = connection.execute(
                "SELECT thread_id, generation FROM reviewer_channels "
                "WHERE project_key = ? AND state = 'ready'",
                (project_key,),
            ).fetchone()
            if (
                channel_row is None
                or str(channel_row["thread_id"]) != expected_merger_thread_id
                or int(channel_row["generation"]) != expected_merger_generation
            ):
                raise CiRepairCustodyRefused(
                    f"project {project_key!r} has no ready reviewer "
                    f"channel matching thread "
                    f"{expected_merger_thread_id!r} at generation "
                    f"{expected_merger_generation!r}",
                    code=CODE_MERGER_IDENTITY_MISMATCH,
                )
            # (b) an independent review authorizing the exact corrective
            # PR head -- the durable vocabulary
            # ``AggregatePrCoordinator._bound_member_review`` reads
            # (``reviews.state == 'approved'``, ``merge_sha IS NULL``).
            review_row = connection.execute(
                "SELECT * FROM reviews WHERE project_key = ? AND "
                "repository = ? AND pr_number = ? ORDER BY created_at "
                "DESC LIMIT 1",
                (project_key, project.github_repo, pr_number),
            ).fetchone()
            if (
                review_row is None
                or str(review_row["state"]) != "approved"
                or review_row["merge_sha"] is not None
            ):
                raise CiRepairCustodyRefused(
                    f"corrective pull request #{pr_number} head "
                    f"{pull.head_sha} has no independent approved review",
                    code=CODE_HEAD_UNREVIEWED,
                )
            if str(review_row["reviewed_sha"]) != pull.head_sha:
                raise CiRepairCustodyRefused(
                    f"corrective pull request #{pr_number}'s most recent "
                    f"approved review covers "
                    f"{review_row['reviewed_sha']!r}, not the live head "
                    f"{pull.head_sha!r}",
                    code=CODE_HEAD_DRIFT_AFTER_REVIEW,
                )
            founding_review_id = str(review_row["review_id"])
            # (c) the aggregate's designation identity -- exact
            # pr_number/designation revision/state, now also its OWN
            # repository, never a foreign one.
            aggregate_row = connection.execute(
                "SELECT * FROM aggregate_pull_requests WHERE project_key = ?",
                (project_key,),
            ).fetchone()
            if (
                aggregate_row is None
                or int(aggregate_row["pr_number"]) != aggregate_pr_number
                or int(aggregate_row["designation_revision"])
                != expected_aggregate_designation_revision
                or str(aggregate_row["state"]) != "settling"
                or str(aggregate_row["repository"]) != project.github_repo
                or not str(aggregate_row["branch"])
            ):
                raise CiRepairCustodyRefused(
                    f"project {project_key!r} has no settling aggregate "
                    f"pull request #{aggregate_pr_number} at designation "
                    f"revision {expected_aggregate_designation_revision}",
                    code=CODE_AGGREGATE_IDENTITY_MISMATCH,
                )
            origin_merge_sha = _opt(aggregate_row, "landed_merge_sha")
            if origin_merge_sha is None:
                raise CiRepairCustodyRefused(
                    f"aggregate pull request #{aggregate_pr_number} has "
                    "not landed a founding merge yet",
                    code=CODE_AGGREGATE_IDENTITY_MISMATCH,
                )
            lineage = self._window.resolve_lineage(project_key, origin_merge_sha)
            escalated_wake_merge_sha: str | None = None
            if lineage.terminal_state == "failed":
                # INFRA-375: a lineage that settles at a FAILED ledger row
                # is ordinarily the existing ci-repair-merged wake path's
                # exclusive territory (``CODE_LINEAGE_FAILED_USE_CI_
                # REPAIR`` below) -- but once that wake has been
                # ESCALATED (``CodexMerger.mark_ci_repair_escalated_in``
                # already ran: automatic repair delivery gave up, and
                # ``ReviewService.escalate_ci_failure_in`` already
                # returned the founding review to the Fable lead), no
                # further automatic repair is coming. That is exactly
                # the shape custody exists to bind: an independently
                # reviewed corrective PR the Merger stacks candidates
                # onto while the original review stays ``qa_rejected``,
                # recovered only once this corrective lands
                # (``MergeFlow.record_ci_repair_merged``'s custody path,
                # ``ReviewService.restore_escalated_ci_repair_founder_
                # in``). A merely-failed, never-escalated lineage keeps
                # refusing here exactly as before.
                wake_row = connection.execute(
                    "SELECT state FROM ci_repair_wakes WHERE "
                    "project_key = ? AND merge_sha = ?",
                    (project_key, lineage.terminal),
                ).fetchone()
                if wake_row is None or str(wake_row["state"]) != "escalated":
                    raise CiRepairCustodyRefused(
                        f"the lineage of {origin_merge_sha!r} settles at a "
                        f"FAILED CI item ({lineage.terminal}); use the "
                        "existing CI repair path, not corrective custody",
                        code=CODE_LINEAGE_FAILED_USE_CI_REPAIR,
                    )
                escalated_wake_merge_sha = lineage.terminal
            if lineage.terminal != unresolved_merge_sha or (
                lineage.terminal_state not in ("unresolved", "failed")
            ):
                raise CiRepairCustodyRefused(
                    f"the lineage of {origin_merge_sha!r} settles at "
                    f"{lineage.terminal!r} ({lineage.terminal_state}), not "
                    f"the expected unresolved terminal "
                    f"{unresolved_merge_sha!r}",
                    code=CODE_LINEAGE_MISMATCH,
                )
            ledger_row = connection.execute(
                "SELECT 1 FROM ci_merge_ledger WHERE project_key = ? "
                "AND pr_number = ? LIMIT 1",
                (project_key, pr_number),
            ).fetchone()
            if ledger_row is not None:
                raise CiRepairCustodyRefused(
                    f"corrective pull request #{pr_number} already has a "
                    "recorded merge ledger entry",
                    code=CODE_LEDGER_CONFLICT,
                )
            placeholders = ", ".join("?" for _ in LIVE_STATES)
            existing = connection.execute(
                "SELECT * FROM ci_repair_custody WHERE project_key = ? "
                f"AND state IN ({placeholders})",
                (project_key, *LIVE_STATES),
            ).fetchone()
            if existing is not None:
                if (
                    int(existing["pr_number"]) == pr_number
                    and str(existing["head_sha"]) == pull.head_sha
                    and int(existing["aggregate_pr_number"]) == aggregate_pr_number
                    and int(existing["aggregate_designation_revision"])
                    == expected_aggregate_designation_revision
                    and str(existing["unresolved_merge_sha"]) == unresolved_merge_sha
                    and str(existing["origin_merge_sha"]) == origin_merge_sha
                    # Conflicting authority (a different Merger generation
                    # or a different authorizing review) is never treated
                    # as an identical replay, even when every other
                    # identity field matches exactly.
                    and str(existing["merger_thread_id"])
                    == expected_merger_thread_id
                    and int(existing["merger_generation"])
                    == expected_merger_generation
                    and str(existing["founding_review_id"]) == founding_review_id
                    and _opt(existing, "escalated_wake_merge_sha")
                    == escalated_wake_merge_sha
                ):
                    return _row_to_record(existing, replayed=True)
                raise CiRepairCustodyRefused(
                    f"project {project_key!r} already has a live "
                    f"ci-repair custody row for pull request "
                    f"#{existing['pr_number']}",
                    code=CODE_CUSTODY_CONFLICT,
                )
            # No LIVE row anywhere in the project: a fresh binding attempt
            # mints its OWN identity. Any terminal (consumed/abandoned)
            # row for this exact pull request -- including one from a
            # prior attempt -- is untouched, durable history; the
            # ``(project_key, pr_number, custody_id)`` primary key makes
            # this insert collision-free against it (the legitimate
            # abandon-then-rebind or consume-then-rebind recovery path).
            custody_id = secrets.token_hex(16)
            lineage_chain_json = json.dumps(list(lineage.chain), separators=(",", ":"))
            connection.execute(
                "INSERT INTO ci_repair_custody(project_key, custody_id, "
                "repository, pr_number, branch, base_branch, head_sha, "
                "revision, custody_revision, aggregate_pr_number, "
                "aggregate_designation_revision, origin_merge_sha, "
                "unresolved_merge_sha, lineage_chain_json, state, "
                "founding_review_id, founding_candidate_sha, "
                "merger_thread_id, merger_generation, intent_state, "
                "escalated_wake_merge_sha, "
                "bound_at, bound_by, updated_at) VALUES (?, ?, ?, ?, ?, "
                "?, ?, 1, 1, ?, ?, ?, ?, ?, 'accepting', ?, ?, ?, ?, "
                "'none', ?, ?, ?, ?)",
                (
                    project_key,
                    custody_id,
                    project.github_repo,
                    pr_number,
                    pull.head_ref,
                    project.integration_branch,
                    pull.head_sha,
                    aggregate_pr_number,
                    expected_aggregate_designation_revision,
                    origin_merge_sha,
                    unresolved_merge_sha,
                    lineage_chain_json,
                    founding_review_id,
                    pull.head_sha,
                    expected_merger_thread_id,
                    expected_merger_generation,
                    escalated_wake_merge_sha,
                    stamp,
                    by,
                    stamp,
                ),
            )
            self._events.append(
                connection,
                EventInput(
                    event_type="ci_repair_custody.bound",
                    aggregate_type="ci_repair_custody",
                    aggregate_id=f"{project_key}:{pr_number}:{custody_id}",
                    payload={
                        "project_key": project_key,
                        "custody_id": custody_id,
                        "pr_number": pr_number,
                        "repository": project.github_repo,
                        "branch": pull.head_ref,
                        "head_sha": pull.head_sha,
                        "aggregate_pr_number": aggregate_pr_number,
                        "aggregate_designation_revision": (
                            expected_aggregate_designation_revision
                        ),
                        "origin_merge_sha": origin_merge_sha,
                        "unresolved_merge_sha": unresolved_merge_sha,
                        "lineage_chain": list(lineage.chain),
                        "founding_review_id": founding_review_id,
                        "merger_thread_id": expected_merger_thread_id,
                        "merger_generation": expected_merger_generation,
                        "by": by,
                    },
                ),
            )
            row = connection.execute(
                "SELECT * FROM ci_repair_custody WHERE project_key = ? "
                "AND pr_number = ? AND custody_id = ?",
                (project_key, pr_number, custody_id),
            ).fetchone()
            assert row is not None
            return _row_to_record(row)

    # -- consume ------------------------------------------------------------

    def consume_landed_in(
        self,
        connection: Any,
        project_key: str,
        *,
        corrective: ProvenMerge,
    ) -> CiRepairCustodyRecord:
        """CAS the live custody row to ``consumed`` on the CALLER's own
        connection -- no transaction of its own.

        This is the hook the existing ``ci-repair-merged`` operation
        calls, in its own transaction, alongside its ledger binding
        (:meth:`hermes_orchestrator.ci_window.CiWindow.bind_reviewer_repair_in`)
        -- this method never touches the ledger itself.

        INFRA-375 packet 3: the live row must be FINALIZED
        (``finalized_head_sha`` bound by
        :meth:`hermes_orchestrator.merge.AggregatePrCoordinator.finalize`)
        at exactly ``corrective.candidate_sha``
        (``CODE_CONSUME_NOT_FINALIZED``/``CODE_CONSUME_WRONG_HEAD`` --
        there is no fallback to the row's bare ``head_sha`` any more),
        AND it must carry a proven landing at exactly
        ``corrective.merge_sha`` (``landed_merge_sha``/
        ``landed_combined_head_sha``, written only by
        :meth:`hermes_orchestrator.reviews.ReviewService.\
_record_repair_landing` once the founder's own review settlement proves
        the merge) or this refuses ``CODE_CONSUME_NOT_AUTHORIZED`` with
        zero writes. An accepting row, or a finalized one an externally-
        reported merge sha alone claims landed with no durable proof
        this process's own settlement ever observed it, can never be
        consumed this way -- exact replay of an already-``consumed`` row
        (below) is unaffected.
        """

        placeholders = ", ".join("?" for _ in LIVE_STATES)
        live = connection.execute(
            "SELECT * FROM ci_repair_custody WHERE project_key = ? "
            f"AND state IN ({placeholders})",
            (project_key, *LIVE_STATES),
        ).fetchone()
        if live is None:
            # Exact identity lookup, never "the latest" by timestamp: at
            # most one ``consumed`` row may durably match this replay
            # identity, so more than one is an ambiguity that refuses
            # rather than picking one.
            consumed_matches = connection.execute(
                "SELECT * FROM ci_repair_custody WHERE project_key = ? "
                "AND pr_number = ? AND state = 'consumed' AND "
                "consumed_corrective_merge_sha = ?",
                (project_key, corrective.pr_number, corrective.merge_sha),
            ).fetchall()
            if len(consumed_matches) > 1:
                raise CiRepairCustodyRefused(
                    f"project {project_key!r} has more than one consumed "
                    f"ci-repair custody row for pull request "
                    f"#{corrective.pr_number} at merge sha "
                    f"{corrective.merge_sha!r}",
                    code=CODE_CONSUME_CONFLICT,
                )
            if consumed_matches:
                return _row_to_record(consumed_matches[0], replayed=True)
            raise CiRepairCustodyRefused(
                f"project {project_key!r} has no live ci-repair custody row",
                code=CODE_NO_LIVE_CUSTODY,
            )
        if int(live["pr_number"]) != corrective.pr_number:
            raise CiRepairCustodyRefused(
                f"corrective pull request #{corrective.pr_number} does "
                f"not match the live custody row's pull request "
                f"#{live['pr_number']}",
                code=CODE_CONSUME_WRONG_PR,
            )
        if str(live["repository"]) != corrective.repository:
            raise CiRepairCustodyRefused(
                f"corrective merge repository {corrective.repository!r} "
                f"does not match the custody row's {live['repository']!r}",
                code=CODE_CONSUME_WRONG_REPOSITORY,
            )
        if str(live["branch"]) != corrective.candidate_branch:
            raise CiRepairCustodyRefused(
                f"corrective candidate branch "
                f"{corrective.candidate_branch!r} does not match the "
                f"custody row's tracked branch {live['branch']!r}",
                code=CODE_CONSUME_WRONG_BRANCH,
            )
        # INFRA-375 packet 3: an ``'accepting'`` row (``finalized_head_sha
        # IS NULL``) has no authorized head at all -- the prior fallback
        # to the row's bare ``head_sha`` let a PR/head merely reported as
        # externally merged consume a custody that ``AggregatePrCoordinator
        # .finalize`` never authorized and no review ever settled through.
        # ``finalize`` is the sole write of ``finalized_head_sha``, so
        # this is equivalent to (and replaces) a bare ``state ==
        # 'finalizing'`` check.
        finalized_head = _opt(live, "finalized_head_sha")
        if finalized_head is None:
            raise CiRepairCustodyRefused(
                f"ci-repair custody for pull request #{live['pr_number']} "
                "has not been finalized; AggregatePrCoordinator.finalize "
                "must authorize its combined head before it can be "
                "consumed",
                code=CODE_CONSUME_NOT_FINALIZED,
            )
        if corrective.candidate_sha != finalized_head:
            raise CiRepairCustodyRefused(
                f"corrective candidate sha {corrective.candidate_sha!r} "
                f"does not match the custody row's finalized head "
                f"{finalized_head!r}",
                code=CODE_CONSUME_WRONG_HEAD,
            )
        # INFRA-375 packet 3: finalization alone only authorizes WHICH
        # head may land -- it is never proof that anything actually
        # merged. ``landed_merge_sha``/``landed_combined_head_sha`` are
        # written only by ``ReviewService._record_repair_landing``, once
        # the founder's own review settlement has PROVEN a landing (via
        # ``IntegrationMerge``, gated through
        # :class:`~hermes_orchestrator.merge.AggregateMergeGate` when the
        # project configures one) for this exact finalized head. Their
        # absence, or a mismatch against what THIS call claims landed,
        # means no durable authority ever observed this merge -- an
        # externally-reported sha alone never substitutes for it.
        landed_merge_sha = _opt(live, "landed_merge_sha")
        landed_combined_head_sha = _opt(live, "landed_combined_head_sha")
        if (
            landed_merge_sha != corrective.merge_sha
            or landed_combined_head_sha != finalized_head
        ):
            raise CiRepairCustodyRefused(
                f"corrective pull request #{live['pr_number']}'s "
                f"finalized head {finalized_head!r} has no proven merge "
                f"authorization at {corrective.merge_sha!r} (landed "
                f"{landed_merge_sha!r} at {landed_combined_head_sha!r}); "
                "the founder's own review settlement must record the "
                "landing before it may be consumed",
                code=CODE_CONSUME_NOT_AUTHORIZED,
            )
        # INFRA-375 correction 183f12dd (packet 1): the ``landed_*``
        # columns just checked are mutable landing-summary facts with no
        # compare-and-set of their own against any merge-authorization
        # identity -- the durable authority is the exact ``'landed'``
        # ``aggregate_merge_intents`` row this custody attempt's own
        # founding review bound and landed. See
        # :func:`require_landing_authorization_in` for the full
        # contract; this raises the SAME typed refusal it does, with
        # zero writes, before the CAS below.
        require_landing_authorization_in(
            connection,
            project_key,
            pr_number=int(live["pr_number"]),
            repository=str(live["repository"]),
            custody_id=str(live["custody_id"]),
            founding_review_id=_opt(live, "founding_review_id"),
            founding_candidate_sha=_opt(live, "founding_candidate_sha"),
            custody_revision=int(live["custody_revision"]),
            revision=int(live["revision"]),
            finalized_head=finalized_head,
            corrective_merge_sha=corrective.merge_sha,
        )
        stamp = self._now().isoformat()
        custody_id = str(live["custody_id"])
        # CAS anchor is the exact row -- (project_key, pr_number,
        # custody_id) -- AND its state, so this can never consume a
        # DIFFERENT row that happens to share the same pull request.
        cursor = connection.execute(
            "UPDATE ci_repair_custody SET state = 'consumed', "
            "consumed_corrective_merge_sha = ?, custody_revision = "
            "custody_revision + 1, updated_at = ? WHERE project_key = ? "
            f"AND pr_number = ? AND custody_id = ? AND state IN "
            f"({placeholders})",
            (
                corrective.merge_sha,
                stamp,
                project_key,
                int(live["pr_number"]),
                custody_id,
                *LIVE_STATES,
            ),
        )
        if cursor.rowcount != 1:
            raise CiRepairCustodyRefused(
                f"ci-repair custody for project {project_key!r} pull "
                f"request #{live['pr_number']} was concurrently mutated",
                code=CODE_CONSUME_CONFLICT,
            )
        self._events.append(
            connection,
            EventInput(
                event_type="ci_repair_custody.consumed",
                aggregate_type="ci_repair_custody",
                aggregate_id=f"{project_key}:{int(live['pr_number'])}:{custody_id}",
                payload={
                    "project_key": project_key,
                    "custody_id": custody_id,
                    "pr_number": int(live["pr_number"]),
                    "corrective_merge_sha": corrective.merge_sha,
                    "unresolved_merge_sha": str(live["unresolved_merge_sha"]),
                    "aggregate_pr_number": int(live["aggregate_pr_number"]),
                },
            ),
        )
        row = connection.execute(
            "SELECT * FROM ci_repair_custody WHERE project_key = ? AND "
            "pr_number = ? AND custody_id = ?",
            (project_key, int(live["pr_number"]), custody_id),
        ).fetchone()
        assert row is not None
        return _row_to_record(row)

    # -- abandon --------------------------------------------------------------

    def abandon(
        self,
        project_key: str,
        pr_number: int,
        *,
        expected_custody_revision: int,
        expected_merger_thread_id: str,
        expected_merger_generation: int,
        reason: str,
        by: str,
    ) -> CiRepairCustodyRecord:
        """CAS the live custody row to ``abandoned``.

        Identity checks, INSIDE the same compare-and-set transaction as
        the write, before the live custody row is even read:

        (a) the current designated MERGER IDENTITY for the project --
            ``reviewer_channels.thread_id``/``.generation`` (migrations
            0003/0009), exactly the authority :meth:`begin` proves --
            must be ``state = 'ready'`` and exactly equal to
            ``expected_merger_thread_id``/``expected_merger_generation``;
        (b) the caller's ``expected_custody_revision`` against the live
            row's own ``custody_revision``.

        Refusal behavior: a wrong or stale Merger identity refuses with
        ``CODE_MERGER_IDENTITY_MISMATCH`` -- the same typed code
        :meth:`begin` uses -- and zero writes. Refuses (typed, zero
        writes) while any member is ``stacked`` for this (project, pull
        request) in ``aggregate_stack_members`` -- a later slice's
        admission wiring is expected to record members there exactly as
        ``AggregatePrCoordinator.stack`` does -- or while a publication
        intent is live (``intent_state != 'none'``).

        INFRA-375 packet 2: also refuses (``CODE_MERGE_INTENT_LIVE``,
        zero writes) while an ``aggregate_merge_intents`` row for this
        exact pull request is ``'observed'``, ``'merging'`` or
        ``'landed'`` -- an in-flight or unreconciled EXTERNAL merge
        attempt this custody row is bound to
        (:class:`~hermes_orchestrator.merge.AggregateMergeGate` may gate
        a repair row's own founding merge exactly as it gates an
        aggregate's). Never abandons, supersedes or rebinds the custody
        underneath one; the supported recovery is retrying or
        reconciling that merge attempt instead.
        """

        placeholders = ", ".join("?" for _ in LIVE_STATES)
        with self._database.transaction() as connection:
            # (a) the current designated Merger identity/generation --
            # the same authority and durable row :meth:`begin` proves,
            # checked before the live custody row is even read.
            channel_row = connection.execute(
                "SELECT thread_id, generation FROM reviewer_channels "
                "WHERE project_key = ? AND state = 'ready'",
                (project_key,),
            ).fetchone()
            if (
                channel_row is None
                or str(channel_row["thread_id"]) != expected_merger_thread_id
                or int(channel_row["generation"]) != expected_merger_generation
            ):
                raise CiRepairCustodyRefused(
                    f"project {project_key!r} has no ready reviewer "
                    f"channel matching thread "
                    f"{expected_merger_thread_id!r} at generation "
                    f"{expected_merger_generation!r}",
                    code=CODE_MERGER_IDENTITY_MISMATCH,
                )
            row = connection.execute(
                "SELECT * FROM ci_repair_custody WHERE project_key = ? "
                f"AND pr_number = ? AND state IN ({placeholders})",
                (project_key, pr_number, *LIVE_STATES),
            ).fetchone()
            if row is None:
                raise CiRepairCustodyRefused(
                    f"project {project_key!r} has no live ci-repair "
                    f"custody row for pull request #{pr_number}",
                    code=CODE_NO_LIVE_CUSTODY,
                )
            if int(row["custody_revision"]) != expected_custody_revision:
                raise CiRepairCustodyRefused(
                    f"ci-repair custody revision {row['custody_revision']} "
                    f"does not match expected {expected_custody_revision}",
                    code=CODE_STALE_CUSTODY_REVISION,
                )
            # INFRA-375 packet 2: fence against the exact aggregate
            # merge-intent lifecycle, in this SAME transaction, before
            # any write. ``AggregateMergeGate.consume`` (merge.py) CASes
            # ``aggregate_merge_intents`` from ``'observed'`` to
            # ``'merging'`` for this custody's OWN ``pr_number`` when it
            # is the gate's target (a repair row can be gated the same
            # way an aggregate founder is); ``record_receipt`` then CASes
            # it to ``'landed'``. Every one of those is an in-flight or
            # unreconciled EXTERNAL merge attempt this custody row is
            # bound to, and ``abandon`` must never retire, supersede or
            # rebind the custody underneath one -- doing so would let a
            # second ``begin`` rebind the same pull request while its
            # prior merge attempt is still live, risking a duplicate
            # GitHub merge or an orphaned ``consume_landed_in`` target.
            # The typed refusal names the exact state; the supported
            # recovery is retrying or reconciling that merge attempt
            # (the ordinary review-settlement retry for
            # ``'observed'``/``'merging'``, or ``ci-repair-merged`` /
            # ``consume_landed_in`` once it is ``'landed'``) -- never
            # ``abandon``.
            placeholders_intent = ", ".join("?" for _ in LIVE_MERGE_INTENT_STATES)
            live_intent = connection.execute(
                "SELECT state FROM aggregate_merge_intents WHERE "
                "project_key = ? AND pr_number = ? AND state IN "
                f"({placeholders_intent}) ORDER BY updated_at DESC, "
                "rowid DESC LIMIT 1",
                (project_key, pr_number, *LIVE_MERGE_INTENT_STATES),
            ).fetchone()
            if live_intent is not None:
                raise CiRepairCustodyRefused(
                    f"ci-repair custody for pull request #{pr_number} "
                    "cannot be abandoned while its aggregate merge intent "
                    f"is {live_intent['state']!r}; retry or reconcile "
                    "that merge attempt (ci-repair-merged once it has "
                    "landed) instead of abandoning the custody underneath "
                    "it",
                    code=CODE_MERGE_INTENT_LIVE,
                )
            stacked = connection.execute(
                "SELECT 1 FROM aggregate_stack_members WHERE "
                "project_key = ? AND pr_number = ? AND state = 'stacked' "
                "LIMIT 1",
                (project_key, pr_number),
            ).fetchone()
            if stacked is not None:
                raise CiRepairCustodyRefused(
                    f"ci-repair custody for pull request #{pr_number} "
                    "cannot be abandoned while a member is stacked",
                    code=CODE_MEMBERS_STACKED,
                )
            if str(row["intent_state"]) != "none":
                raise CiRepairCustodyRefused(
                    f"ci-repair custody for pull request #{pr_number} "
                    "cannot be abandoned with a live publication intent "
                    f"({row['intent_state']})",
                    code=CODE_INTENT_PENDING,
                )
            custody_id = str(row["custody_id"])
            stamp = self._now().isoformat()
            # CAS anchor is the exact row -- (project_key, pr_number,
            # custody_id) -- its state, and the caller's expected
            # revision.
            cursor = connection.execute(
                "UPDATE ci_repair_custody SET state = 'abandoned', "
                "custody_revision = custody_revision + 1, updated_at = ? "
                f"WHERE project_key = ? AND pr_number = ? AND custody_id "
                f"= ? AND state IN ({placeholders}) AND custody_revision "
                "= ?",
                (
                    stamp,
                    project_key,
                    pr_number,
                    custody_id,
                    *LIVE_STATES,
                    expected_custody_revision,
                ),
            )
            if cursor.rowcount != 1:
                raise CiRepairCustodyRefused(
                    f"ci-repair custody for project {project_key!r} pull "
                    f"request #{pr_number} was concurrently mutated",
                    code=CODE_ABANDON_CONFLICT,
                )
            self._events.append(
                connection,
                EventInput(
                    event_type="ci_repair_custody.abandoned",
                    aggregate_type="ci_repair_custody",
                    aggregate_id=f"{project_key}:{pr_number}:{custody_id}",
                    payload={
                        "project_key": project_key,
                        "custody_id": custody_id,
                        "pr_number": pr_number,
                        "reason": reason,
                        "by": by,
                    },
                ),
            )
            updated = connection.execute(
                "SELECT * FROM ci_repair_custody WHERE project_key = ? "
                "AND pr_number = ? AND custody_id = ?",
                (project_key, pr_number, custody_id),
            ).fetchone()
            assert updated is not None
            return _row_to_record(updated)
