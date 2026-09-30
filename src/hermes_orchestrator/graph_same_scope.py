"""INFRA-335: return graph-discovered post-merge same-scope work to Fable.

A roadmap verification node (``work_nodes``) can discover, after a
candidate has merged, that the merged scope is defective in a way no CI
failure packet captured -- the M3 fresh-production rehearsal found a
production-shape defect in OLD-3150 with the review already ``merged``,
Sol still holding the writer lease, and no CI repair wake to escalate.
``queue-add`` cannot readmit existing work and ``ci-repair-escalate``
refuses without a wake, so the lane was stuck.

:func:`return_same_scope_in` is the one supported, audited transition
for that case. It composes the exact primitives ``ci-repair-escalate``
already proves (review CAS out of ``merged``, ``review.qa_rejected``
packet event, queue return to ``in_development``, journaled Linear
projection intent, ``lead.deliver_in``, and the writer transfer CAS)
on the CALLER's open transaction, adding only the graph binding and
the predicates specific to a graph-discovered return:

* the caller is bound to the exact current ready Sol owner of the
  project (thread + generation) and that owner must be the lease's
  exact writer -- never an environment variable, never a free-text
  override, and deliberately no optional operator mode (coordinator
  note 3e7d0095 on INFRA-335: an optional authority path that accepts
  a pending, rejected or unrelated decision widens authority; the one
  supported authority is the exact Sol owner);
* the exact merged review, node, lease id, writer generation and
  reviewed candidate are all named and re-verified inside the
  transaction; the node must be authorized, non-optional, nonterminal
  and either unbound or bound to this issue;
* the leased worktree is physically observed (real ``git`` HEAD and
  status), never asserted, and must sit clean at the reviewed candidate;
* the OFF gate (``execution_allowed``), the project pause gate and a
  pending correction on the issue each refuse before the first write;
* the evidence is bound by content hash, and the whole request is
  bound by a fingerprint under ``idempotency_key``: a replay with the
  same fingerprint returns the same terminal result with zero writes; a
  replay with a different fingerprint is refused as a conflict.

Every refusal raises :class:`SameScopeRefused` before any write or
unwinds the caller's transaction, so a refused command changes nothing.
CI fences are never touched: no CI wake is created, claimed or settled,
no failure is fabricated, and the merged commit itself is untouched.

INFRA-343: the live OLD-3150 production failure showed this transition
was incomplete on both ends of the graph. On the execution side, the
queue transition, correction delivery and lease transfer alone left
the issue ``in_development`` with both prior lead assignments
superseded and the work claim closed -- no active implementer
assignment ever resolved, so ``candidate submit`` captured immutable
partial provenance and ``target-issue`` refused an already-admitted
issue. :func:`return_same_scope_in` now composes the Builder's fresh,
package-bearing assignment and its active development claim from the
managed seat binding, on the SAME connection, in the SAME transaction.
On the graph side, the node update always clears ``work_nodes.
issue_id`` to NULL as part of the same park CAS -- whether the node
began unbound or was already linked to this same issue: a terminal
node still linked to the issue is exactly what
``project_work_graph.issue_execution_active`` reads as terminating an
issue's own execution once that node completes, even while the issue
itself is genuinely still in development -- verification evidence
nodes and execution bindings are now kept distinct, unconditionally.
A node bound to a DIFFERENT issue is still refused with zero writes.
A supported,
idempotent repair for an issue already left in exactly the OLD-3150
shape (``in_development``, a durable ``review.scope_returned`` event,
no live assignment, no active claim, a fable-owned lease) is composed
into :mod:`hermes_orchestrator.issue_targeting` -- see
``_same_scope_return_needs_repair`` there -- rather than duplicated
here.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from hermes_orchestrator.assignment_kinds import PRODUCT_IMPLEMENTATION
from hermes_orchestrator.cells import DEVELOPMENT_LANE
from hermes_orchestrator.domain import IssueState
from hermes_orchestrator.events import EventInput
from hermes_orchestrator.git import WorktreeGit
from hermes_orchestrator.graph_lifecycle import CLEAR_CANCELLATION_SQL
from hermes_orchestrator.issue_targeting import (
    IssueTargetingRefused,
    _prove_live_development_cell,
)
from hermes_orchestrator.lead_assignments import LeadAssignments
from hermes_orchestrator.linear import projection_request
from hermes_orchestrator.package_binding import bound_package_in
from hermes_orchestrator.system_winddown import execution_allowed, system_hold
from hermes_orchestrator.verdicts import CorrectionPacket, packet_value_violation
from hermes_orchestrator.work_claims import WorkClaims
from hermes_orchestrator.writer_roles import (
    BUILDER_WRITER,
    REVIEWER_WRITER,
    canonical_writer_role,
)

SOURCE = "graph_same_scope"
RETURN_EVENT = "work_graph.scope_returned"
REJECTION_EVENT = "review.scope_returned"
#: INFRA-343: the instruction body carries the correction's required
#: fix plus its required tests, bounded so an unbounded operator/QA
#: text block never grows an immutable packet row without limit.
_MAX_INSTRUCTION_BODY_CHARS = 4000

_RETURNABLE_STATES = frozenset(
    {
        IssueState.QUEUED,
        IssueState.IN_DEVELOPMENT,
        IssueState.REVIEW,
        IssueState.QA,
        IssueState.POST_MERGE_ACCEPTANCE,
        IssueState.DONE,
    }
)


class SameScopeRefused(ValueError):
    """The transition refused; nothing was written."""


@dataclass(frozen=True, slots=True)
class SolAuthority:
    """The calling Sol's exact ready reviewer-channel identity."""

    thread_id: str
    generation: int

    @property
    def writer_ref(self) -> str:
        return f"{self.thread_id}:{self.generation}"

    @property
    def actor(self) -> str:
        return f"sol:{self.writer_ref}"


Authority = SolAuthority
ObserveWorktree = Callable[[Path], tuple[str, bool]]


def _observe_with_git(path: Path) -> tuple[str, bool]:
    git = WorktreeGit()
    return git.verified_head_sha(path), git.status_of(path).clean


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise SameScopeRefused(message)


def request_fingerprint(request: dict[str, Any]) -> str:
    return hashlib.sha256(
        json.dumps(request, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def _verify_authority(
    connection: Any, *, project_key: str, authority: Authority
) -> None:
    """The exact current ready Sol owner of the project, and nothing else."""

    row = connection.execute(
        "SELECT 1 FROM reviewer_channels WHERE project_key = ? "
        "AND thread_id = ? AND generation = ? AND state = 'ready'",
        (project_key, authority.thread_id, authority.generation),
    ).fetchone()
    _require(
        row is not None,
        f"thread {authority.thread_id!r} generation "
        f"{authority.generation} is not the current ready Sol owner of "
        f"project {project_key!r}",
    )


def _resolve_live_development_cell_identity(
    connection: Any, *, project_key: str
) -> tuple[str, str]:
    """The project's one live development cell and its current session.

    INFRA-343: a fresh same-scope return must compose a real Builder
    assignment, never an environment variable or a free-text override
    -- exactly like ``issue_targeting.compose_issue_target`` resolves
    its cell, but here the cell/session are not caller-supplied at all,
    only the project is. Zero or more-than-one live (``state='active'``,
    ``lane_role='development'``) candidate refuses closed rather than
    guessing which one is the intended Builder.
    """

    rows = connection.execute(
        "SELECT cell_id, session_id FROM project_cells WHERE "
        "project_key = ? AND lane_role = ? AND state = 'active' "
        "AND session_id IS NOT NULL",
        (project_key, DEVELOPMENT_LANE),
    ).fetchall()
    if len(rows) != 1:
        raise SameScopeRefused(
            f"project {project_key!r} does not resolve to exactly one "
            f"live development cell ({len(rows)} candidates)"
        )
    row = rows[0]
    return str(row["cell_id"]), str(row["session_id"])


def _bounded_instruction_body(correction: str, required_tests: tuple[str, ...]) -> str:
    """The Builder's instruction body: the required correction plus its
    required tests, truncated to :data:`_MAX_INSTRUCTION_BODY_CHARS`."""

    tests_block = "\n".join(f"- {test}" for test in required_tests)
    body = f"{correction}\n\nRequired tests:\n{tests_block}"
    return body[:_MAX_INSTRUCTION_BODY_CHARS]


def return_same_scope_in(
    connection: Any,
    *,
    reviews: Any,
    assignments: LeadAssignments | None = None,
    claims: WorkClaims | None = None,
    project_key: str,
    issue_id: str,
    node_id: str,
    review_id: str,
    lease_id: str,
    writer_generation: int,
    authority: Authority,
    evidence_path: str,
    evidence_text: str,
    evidence_sha256: str,
    reason: str,
    correction: str,
    required_tests: tuple[str, ...],
    idempotency_key: str,
    observe_worktree: ObserveWorktree | None = None,
) -> dict[str, Any]:
    """One transaction: proofs, review rejection, writer return, packet,
    AND the Builder's fresh assignment and development claim.

    ``reviews`` is the live :class:`~hermes_orchestrator.reviews.
    ReviewService` (with its ``lease_transfer`` port wired); the caller
    owns the transaction and must run
    ``reviews.complete_ci_escalation(record)`` after commit to project
    the journaled Linear intent (the crash-recovery sweep replays it
    otherwise). Returns the durable result dict; ``replayed`` is True
    when an identical prior request already settled.

    ``assignments`` and ``claims`` (INFRA-343) are required keyword-only
    collaborators: after the queue transition, correction delivery, and
    lease transfer above, this composes -- on the SAME connection -- the
    project's live development cell's fresh, package-bearing
    :class:`~hermes_orchestrator.lead_assignments.LeadAssignment` and its
    active :class:`~hermes_orchestrator.work_claims.WorkClaim`, exactly
    as :func:`hermes_orchestrator.issue_targeting.compose_issue_target`
    composes a fresh target. Worker identity (cell, session, package,
    seat generation) is derived ONLY from the managed
    ``project_cells``/``worker_bindings``/``seat_package_bindings``
    state on this connection -- never from a caller argument -- and a
    superseded assignment is never revived: a fresh epoch is always
    published. Without this, a same-scope return could leave the issue
    ``in_development`` with no active implementer assignment and no
    active development claim (the OLD-3150 production failure this
    closes).
    """

    _require(
        isinstance(authority, SolAuthority),
        "only the exact current ready Sol owner may return graph scope",
    )
    # INFRA-343: the assignment and claim services are composed from the
    # review service's own database and event store when the caller does
    # not pass them (the CLI's merge-flow composition passes neither), so
    # the fresh return always publishes the Builder's assignment and opens
    # its claim on this same connection -- no separate wiring to forget.
    if assignments is None:
        assignments = LeadAssignments(reviews._database, events=reviews._events)
    if claims is None:
        claims = WorkClaims(reviews._database, events=reviews._events)
    for name, value in (
        ("node_id", node_id),
        ("review_id", review_id),
        ("lease_id", lease_id),
        ("evidence_path", evidence_path),
        ("evidence_text", evidence_text),
        ("reason", reason),
        ("correction", correction),
        ("idempotency_key", idempotency_key),
    ):
        _require(bool(value and value.strip()), f"{name} must not be empty")
    _require(
        bool(required_tests) and all(t.strip() for t in required_tests),
        "at least one non-empty required test is required",
    )
    _require(writer_generation >= 0, "writer_generation must be non-negative")
    _require(
        hashlib.sha256(evidence_text.encode("utf-8")).hexdigest()
        == evidence_sha256.lower(),
        "evidence content does not match the declared sha256",
    )

    request: dict[str, Any] = {
        "project_key": project_key,
        "issue_id": issue_id,
        "node_id": node_id,
        "review_id": review_id,
        "lease_id": lease_id,
        "writer_generation": writer_generation,
        "authority": asdict(authority),
        "evidence_path": evidence_path,
        "evidence_sha256": evidence_sha256.lower(),
        "reason": reason,
        "correction": correction,
        "required_tests": list(required_tests),
    }
    fingerprint = request_fingerprint(request)

    # -- idempotent replay: the durable result under this key wins -------
    prior = connection.execute(
        "SELECT payload_json FROM events WHERE event_type = ? "
        "AND aggregate_type = 'work_node' AND aggregate_id = ? "
        "ORDER BY sequence DESC LIMIT 1",
        (RETURN_EVENT, idempotency_key),
    ).fetchone()
    if prior is not None:
        result = json.loads(str(prior["payload_json"]))
        _require(
            result.get("request_fingerprint") == fingerprint,
            f"idempotency key {idempotency_key!r} was already used for a "
            "different request",
        )
        return {**result, "replayed": True}

    # -- gates ------------------------------------------------------------
    hold = system_hold(connection)
    _require(
        execution_allowed(connection) and hold is None,
        f"execution is held: {hold}",
    )
    paused = connection.execute(
        "SELECT reason FROM project_pauses WHERE project_key = ?",
        (project_key,),
    ).fetchone()
    _require(
        paused is None,
        f"project {project_key!r} is paused"
        + (f": {paused['reason']}" if paused is not None else ""),
    )
    _verify_authority(connection, project_key=project_key, authority=authority)

    # -- exact merged review ------------------------------------------------
    row = connection.execute(
        "SELECT * FROM reviews WHERE review_id = ?", (review_id,)
    ).fetchone()
    _require(row is not None, f"review {review_id!r} does not exist")
    assert row is not None
    _require(
        row["project_key"] == project_key and row["issue_id"] == issue_id,
        f"review {review_id!r} does not belong to project {project_key!r} "
        f"issue {issue_id!r}",
    )
    _require(
        row["state"] == "merged" and bool(row["merge_sha"]),
        f"review {review_id!r} is {row['state']!r}, not a merged review",
    )
    latest = connection.execute(
        "SELECT review_id FROM reviews WHERE project_key = ? AND issue_id = ? "
        "ORDER BY created_at DESC, rowid DESC LIMIT 1",
        (project_key, issue_id),
    ).fetchone()
    _require(
        latest is not None and latest["review_id"] == review_id,
        f"review {review_id!r} is not the newest review of issue {issue_id!r}",
    )
    record = reviews._get(review_id)
    reviewed_sha = str(row["reviewed_sha"])
    merge_sha = str(row["merge_sha"])

    # -- graph node ---------------------------------------------------------
    node = connection.execute(
        "SELECT * FROM work_nodes WHERE node_id = ? AND project_key = ?",
        (node_id, project_key),
    ).fetchone()
    _require(node is not None, f"node {node_id!r} is not in project {project_key!r}")
    assert node is not None
    _require(
        node["issue_id"] in (None, "", issue_id),
        f"node {node_id!r} is bound to issue {node['issue_id']!r}",
    )
    _require(
        node["state"] not in ("done", "cancelled"),
        f"node {node_id!r} is terminal ({node['state']})",
    )
    _require(bool(node["authorized"]), f"node {node_id!r} is not authorized")
    _require(not node["optional"], f"node {node_id!r} is optional scope")

    # -- exact Sol lease and physical worktree proof -----------------------
    _require(
        getattr(reviews, "lease_transfer", None) is not None,
        "the review service has no lease transfer port wired",
    )
    lease = reviews._resolve_live_lease(project_key, issue_id)
    _require(
        lease.lease_id == lease_id,
        f"the live lease of {issue_id!r} is {lease.lease_id}, not {lease_id!r}",
    )
    _require(
        canonical_writer_role(lease.writer_role) == REVIEWER_WRITER,
        f"lease {lease_id} writer is {lease.writer_role!r}, not sol",
    )
    _require(
        lease.writer_ref == authority.writer_ref,
        f"lease {lease_id} is written by {lease.writer_ref!r}, not the "
        f"calling Sol {authority.writer_ref!r}",
    )
    _require(
        lease.writer_generation == writer_generation,
        f"lease {lease_id} is at writer generation "
        f"{lease.writer_generation}, not {writer_generation}",
    )
    _require(
        lease.submitted_candidate_sha == reviewed_sha,
        f"lease {lease_id} records candidate "
        f"{lease.submitted_candidate_sha!r}, not the reviewed {reviewed_sha}",
    )
    pending = connection.execute(
        "SELECT correction_id FROM lead_corrections WHERE project_key = ? "
        "AND issue_id = ? AND state = 'pending' LIMIT 1",
        (project_key, issue_id),
    ).fetchone()
    _require(
        pending is None,
        f"correction {pending['correction_id'] if pending else ''} is already "
        f"pending on issue {issue_id!r}",
    )
    observe = observe_worktree or _observe_with_git
    try:
        head, clean = observe(Path(lease.path))
    except Exception as error:
        raise SameScopeRefused(
            f"could not observe worktree {lease.path}: {error}"
        ) from error
    _require(
        head == reviewed_sha,
        f"worktree {lease.path} is at {head}, not the reviewed {reviewed_sha}",
    )
    _require(clean is True, f"worktree {lease.path} is not clean")

    # -- packet -------------------------------------------------------------
    packet = CorrectionPacket(
        severity="Important",
        repository=record.repository,
        branch=record.branch,
        pr_number=record.pr_number,
        reviewed_sha=reviewed_sha,
        evidence=(
            f"graph node {node_id} (merge {merge_sha}); {evidence_path} "
            f"sha256={evidence_sha256.lower()}\n{evidence_text}"
        ),
        acceptance_criterion=reason,
        required_correction=correction,
        required_tests=tuple(required_tests),
    )
    violation = packet_value_violation(asdict(packet))
    _require(violation is None, str(violation))

    # -- durable transition: every write below is on the caller's txn ------
    projection = reviews._qa.after_rejection(issue_id)
    stamp = reviews._now().isoformat()
    cursor = connection.execute(
        "UPDATE reviews SET state = 'qa_rejected', reason = ?, "
        "projection_json = ?, updated_at = ? WHERE review_id = ? "
        "AND state = 'merged'",
        (
            f"{SOURCE}: {reason}",
            projection.model_dump_json(),
            stamp,
            review_id,
        ),
    )
    _require(cursor.rowcount == 1, f"review {review_id!r} changed underneath")
    reviews._events.append(
        connection,
        EventInput(
            event_type=REJECTION_EVENT,
            aggregate_type="review",
            aggregate_id=review_id,
            correlation_id=record.event_id,
            actor=authority.actor,
            payload={
                "issue_id": issue_id,
                "node_id": node_id,
                "merge_sha": merge_sha,
                "reviewed_sha": reviewed_sha,
                "reason": reason,
            },
        ),
    )
    reviews._events.append(
        connection,
        EventInput(
            event_type="review.qa_rejected",
            aggregate_type="review",
            aggregate_id=review_id,
            correlation_id=record.event_id,
            actor=authority.actor,
            payload={
                "issue_id": issue_id,
                "reviewed_sha": reviewed_sha,
                "source": SOURCE,
                "node_id": node_id,
                "packets": [asdict(packet)],
            },
        ),
    )
    outcome = reviews._queue.transition_if_in(
        connection,
        issue_id,
        IssueState.IN_DEVELOPMENT,
        from_states=set(_RETURNABLE_STATES),
        actor=authority.actor,
        reason=f"{SOURCE} {node_id} {reviewed_sha}",
    )
    _require(
        outcome.accepted,
        f"issue {issue_id!r} cannot return to development from its state",
    )
    reviews._effects.begin_in(
        connection,
        reviews._ci_escalation_effect_id(record),
        target=issue_id,
        request=projection_request(issue_id, projection),
    )
    delivered = reviews._lead.deliver_in(connection, issue_id, (packet,), source=SOURCE)
    # The transfer primitive CASes (lease_id, writer_role, generation) and
    # refuses a dirty tree or a head that is not the recorded candidate.
    reviews.lease_transfer.transfer_writer_in(
        connection,
        lease_id,
        expected_writer_role=REVIEWER_WRITER,
        expected_writer_ref=lease.writer_ref,
        to_writer_role=BUILDER_WRITER,
        to_writer_ref=None,
        observed_head=head,
        tree_clean=clean,
        clear_submitted_candidate=True,
    )

    # -- INFRA-343: one transaction with the Builder's assignment/claim ----
    # A fresh return must never leave the issue in development with no
    # active implementer assignment and no active development claim (the
    # OLD-3150 failure): compose them here, on this same connection, from
    # the managed seat binding only -- never from a caller argument.
    cell_id, session_id = _resolve_live_development_cell_identity(
        connection, project_key=project_key
    )
    try:
        profile_alias = _prove_live_development_cell(
            connection,
            project_key=project_key,
            cell_id=cell_id,
            session_id=session_id,
        )
    except IssueTargetingRefused as error:
        raise SameScopeRefused(str(error)) from error
    bound = bound_package_in(connection, cell_id)
    _require(
        bound is not None,
        f"cell {cell_id!r} has no immutable role package bound to its "
        "active seat generation; a package-less same-scope return is "
        "never published",
    )
    assert bound is not None
    _require(
        bound.session_id == session_id,
        f"cell {cell_id!r}'s active worker binding (generation "
        f"{bound.generation}) names session {bound.session_id!r}, not "
        f"{session_id!r}; stale binding",
    )
    opened_claim = claims.open_in(
        connection,
        project_key=project_key,
        issue_id=issue_id,
        cell_id=cell_id,
        role=DEVELOPMENT_LANE,
    )
    # Supersede a live package-less/foreign-package epoch for this exact
    # (issue, session) exactly as ``compose_issue_target`` does: a still
    # ``published`` packet is CASed to superseded here; an already
    # ``acknowledged`` one is superseded by ``publish_in`` itself as a
    # consumed delivery. Either way a fresh epoch -- never a revived one
    # -- is what gets published below.
    live_assignment = assignments.live_for_issue_session_in(
        connection, issue_id, session_id
    )
    if live_assignment is not None and live_assignment.state == "published":
        superseded = assignments.supersede_published_in(
            connection,
            live_assignment.assignment_id,
            session_id=session_id,
            reason=(
                f"{SOURCE}: replaced by a composed package-bearing "
                f"same-scope return (package "
                f"{live_assignment.package_hash!r} -> "
                f"{bound.package_hash!r})"
            ),
        )
        _require(
            superseded,
            f"issue {issue_id!r}'s live assignment "
            f"{live_assignment.assignment_id!r} changed under this "
            "transaction; it cannot be recomposed",
        )
    published = assignments.publish_in(
        connection,
        project_key=project_key,
        issue_id=issue_id,
        cell_id=cell_id,
        session_id=session_id,
        profile_alias=profile_alias,
        instruction_id=f"graph-same-scope:{delivered.correction_id}",
        queue_transition=(
            f"{IssueState.IN_DEVELOPMENT.value}->{IssueState.IN_DEVELOPMENT.value}"
        ),
        package_hash=bound.package_hash,
        assignment_kind=PRODUCT_IMPLEMENTATION,
        instruction_body=_bounded_instruction_body(correction, required_tests),
        worktree_lease_id=lease_id,
        seat_generation=bound.generation,
        work_claim_id=opened_claim.claim_id,
        instruction_provenance=SOURCE,
    )
    _require(
        published is not None,
        f"issue {issue_id!r}'s same-scope assignment could not be "
        "composed: a live assignment for this session was not visible "
        "to this transaction",
    )
    assert published is not None

    # -- INFRA-343: verification evidence stays distinct from execution --
    # The node NEVER ends this return still bound to the issue: a
    # terminal node linked to the issue is exactly what made
    # ``project_work_graph.issue_execution_active`` treat this issue's
    # execution as over once the node itself completed (the OLD-3150
    # failure). This holds whether the node began unbound OR already
    # linked to this same issue (e.g. a prior, non-INFRA-343 link) --
    # either way the CAS below clears ``issue_id`` to NULL in the same
    # all-or-nothing transaction as the park, so a later terminal state
    # on this node can never again veto the issue's execution identity.
    # A node bound to a DIFFERENT issue was already refused above with
    # zero writes.
    cursor = connection.execute(
        "UPDATE work_nodes SET state = 'blocked', issue_id = NULL, "
        f"parked_reason = ?, {CLEAR_CANCELLATION_SQL}, updated_at = ? "
        "WHERE node_id = ? "
        "AND project_key = ? AND state = ? AND issue_id IS ? "
        "AND updated_at = ?",
        (
            f"same-scope correction {delivered.correction_id} on {issue_id}",
            stamp,
            node_id,
            project_key,
            node["state"],
            node["issue_id"],
            node["updated_at"],
        ),
    )
    _require(cursor.rowcount == 1, f"node {node_id!r} changed underneath")
    reviews._events.append(
        connection,
        EventInput(
            event_type="work_graph.node_state",
            aggregate_type="work_node",
            aggregate_id=node_id,
            actor=authority.actor,
            payload={
                "node_id": node_id,
                "state": "blocked",
                "reason": f"same-scope correction {delivered.correction_id}",
            },
        ),
    )
    result: dict[str, Any] = {
        **request,
        "request_fingerprint": fingerprint,
        "correction_id": delivered.correction_id,
        "reviewed_sha": reviewed_sha,
        "merge_sha": merge_sha,
        "writer_generation_after": writer_generation + 1,
        "issue_state": IssueState.IN_DEVELOPMENT.value,
        "review_state": "qa_rejected",
        "node_state": "blocked",
        "assignment_id": published.assignment_id,
        "claim_id": opened_claim.claim_id,
        "cell_id": cell_id,
        "session_id": session_id,
        "package_hash": bound.package_hash,
        "replayed": False,
    }
    reviews._events.append(
        connection,
        EventInput(
            event_type=RETURN_EVENT,
            aggregate_type="work_node",
            aggregate_id=idempotency_key,
            correlation_id=record.event_id,
            actor=authority.actor,
            payload=result,
        ),
    )
    return result
