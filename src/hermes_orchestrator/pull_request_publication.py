"""Per-candidate GitHub pull-request publication (INFRA-381).

A source-cleared candidate must have its own pull request -- exact
repository, branch, base and head -- before the Merger may approve it
(the refusal this closes lives at ``merger_turns.py`` around 4154-4170).
Today nothing creates that pull request; it is delegated to the Codex
Merger by prompt text only. This module is the durable, retried owner of
that one decision: given a candidate identity, either adopt the pull
request that already satisfies it, create the one pull request it needs,
recognize that it must stack behind the sole aggregate/repair-custody
integration pull request instead, or report a concrete, retryable reason
why publication has not happened yet. It never merges, approves, or
weakens the exact-head binding those other operations already enforce.

This module composes the sibling ``github.py`` additions (INFRA-381 S1):
``GitHubClient.create_pull_request`` and ``PullPublicationJournal`` over
the ``candidate_pull_requests`` table. The journal's CAS discipline
mirrors ``MergeEffectJournal`` with one important divergence: ``claim()``
never raises for a row that already crossed the external POST boundary
(state ``'attempted'``) -- unlike the merge journal's ``MergeAmbiguous``,
a lost create-pull-request response is always mechanically resolvable via
``discover_pull_request``, so ``claim()`` instead returns that durable row
(``token=None``) for reconciliation. ``claim()`` also returns a terminal
``'published'``, ``'awaiting_integration_binding'`` or ``'refused'`` row
the same way, for adoption rather than a second mutation.

The real journal's state machine gates two of its writes on ``'pending'``,
most of the rest on ``'attempted'``, and one on ``'published'``:

* ``record_awaiting_integration_binding`` requires ``'pending'`` --
  stacking behind an aggregate/repair pull request is a decision made
  without ever attempting a create, so it is never fenced first.
* ``complete``, ``refuse`` and ``release`` all require ``'attempted'`` --
  so every other terminal write this module makes (adopt-by-discovery
  reuse, a typed pre-create refusal, or the create attempt itself) calls
  ``mark_attempted`` immediately beforehand whenever the claim is still
  fresh (``'pending'``). A claim already returned as ``'attempted'`` for
  reconciliation is already fenced and is completed/refused/released
  with its own retained token, never re-fenced.
* ``refuse_published`` requires ``'published'`` under the exact replayed
  identity (project, repository, head branch, head SHA, base and the
  recorded pull-request number) -- the one durable transition a
  published replay may make (INFRA-381 correction af0d84c0 packet 2).

Outcome vocabulary (:data:`PublicationState`) -- every ``ensure`` return
value names the DURABLE disposition the journal row is left in, so the
caller (``codex_queue.py``'s ``_ensure_publication``) consumes it
directly, with no second status read to disambiguate a label:

* ``published`` -- this call created the pull request; row ``'published'``.
* ``reused`` -- an existing eligible pull request (open, or already
  merged) at the exact head/base satisfies this candidate; row
  ``'published'`` (completed by adoption, or an already-published row
  re-proven on replay). Delivery proceeds exactly as for ``published``.
* ``awaiting_integration_binding`` -- stack member of the sole live
  aggregate/repair-custody pull request; row
  ``'awaiting_integration_binding'``.
* ``pending`` -- retryable, never terminal; row ``'pending'`` (released)
  or ``'attempted'`` (fenced with an unknown/unreconciled create outcome).
  Every retryable reason lives here: a transient GitHub error, a live
  competing claim (``publication_claimed``), a lost compare-and-set
  (``publication_claim_lost``), an unrelated occupying pull request
  (``open_pull_request_occupied``), a custody that moved
  (``custody_binding_no_longer_live``), and the list-derived, possibly
  transient ``pull_request_head_mismatch``/``pull_request_head_moved``.
* ``refused`` -- terminal, and ONLY ever reported when the journal row
  is durably ``'refused'`` (written by this call, or adopted from a prior
  one): a discovery-proven closed-unmerged, wrong-base or
  foreign-repository pull at the exact head, or a create response whose
  identity does not match the request.

Decision order for :meth:`PullRequestPublisher.ensure` (docs/review-contract.md
sections 1-2):

1. Journal claim over the candidate's exact identity
   ``(project_key, repository, head_ref, head_sha, base_ref)``. A live
   competing claim refuses ``pending``/``publication_claimed`` with zero
   writes of its own. A row already ``awaiting_integration_binding`` or
   ``refused`` is adopted. A row ``published`` is replayed against a
   fresh discovery (see 5). A row ``attempted`` (a prior attempt that
   crossed the POST boundary, then the process was lost) is reconciled by
   discovery using the row's own retained claim token, never a second
   blind POST.
0. INFRA-532: every pull request GitHub lists or discovers is first
   passed through the durable ownership predicate
   (``pull_request_ownership.harness_opened_pull_request``); one the
   Harness did not open is invisible to every step below. The one
   exception is reconciling an ``'attempted'`` row, whose own durable
   POST fence is the ownership proof.
   A foreign pull request open (or merged) at the exact head and base
   is the one thing still seen: GitHub would 422 any create, so it is
   ``pending``/``foreign_pull_request_at_head`` naming it -- no create
   POST, no attempt counted -- until someone closes it or the candidate
   is withdrawn.
2. Discovery before any POST: an eligible pull request (open or merged)
   already at the exact head and base is reused (fenced then completed
   with that PR number, no write to GitHub); an ineligible exact-head
   match is durably refused (``pull_request_base_mismatch``,
   ``pull_request_closed``, ``pull_request_foreign_repository``).
3. Mode, from the same connection's open-pull-request list and custody
   resolution: a pull request already open on this exact branch at a
   different head is released ``pending``/``pull_request_head_mismatch``;
   exactly one open pull request on another branch backed by a live
   ``'accepting'`` aggregate designation or repair-custody row means this
   candidate stacks behind it -- ``awaiting_integration_binding``, no
   pull request of its own, recorded straight from the still-``pending``
   claim under the exact observed custody attempt; any other open pull
   request toward the base is ``pending``/``open_pull_request_occupied``;
   zero open pull requests means create.
4. Create: the claim is fenced ``attempted`` before the POST so a crash
   between the durable write and the external call is a known, bounded
   state; ``PullRequestAlreadyExists`` re-runs discovery and adopts
   instead of trusting the error alone; ``PullRequestPublicationMismatch``
   (GitHub accepted a POST that does not carry the exact requested
   identity) refuses -- journaling, in the same transaction, the number
   of the pull request that POST DID open (INFRA-566), so it stays
   Harness-owned and a newer candidate on the branch adopts it rather
   than waiting on it as foreign; a definitive non-201 error releases the claim and
   reports ``pending``; a transport failure or a malformed 201 leaves the
   row fenced ``attempted`` and reports ``pending`` -- never
   ``published`` on an unconfirmed mutation. The response identity is
   re-verified against the exact request before the journal is completed
   (defense in depth; ``GitHubClient.create_pull_request`` already
   validates it once).
5. Lost response / restart: a claim reconciled from a prior ``attempted``
   row is never re-posted blindly -- discovery runs first using the row's
   own retained token, so a create that actually reached GitHub before
   the caller lost the response (or before the process was replaced) is
   adopted on the very next delivery instead of duplicated. If that
   discovery READ itself fails, the row stays fenced ``attempted`` (the
   create's outcome is still unknown; only a successful discovery result
   may move it -- INFRA-381 correction af0d84c0 packet 4). If discovery
   authoritatively finds nothing, the row is released back to
   ``pending`` so the next delivery redoes the full decision from
   scratch. A ``published`` row is replayed the same way: an eligible
   discovered pull keeps it satisfied (``reused``, no write); an
   ineligible one is durably refused through the exact-row
   ``refuse_published`` compare-and-set; a competing row change reports
   ``pending``/``publication_claim_lost``.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Literal, Protocol

from hermes_orchestrator.circleci import sanitize_text
from hermes_orchestrator.github import (
    DiscoveredPull,
    GitHubError,
    GitHubMalformedPublicationResponse,
    GitHubTransportFailure,
    PublicationCustodyStale,
    PublicationInFlight,
    PullRequest,
    PullRequestAlreadyExists,
    PullRequestPublicationMismatch,
    PullRequestSummary,
)
from hermes_orchestrator.pull_request_ownership import HarnessOpened

#: The normalized outcome vocabulary -- see the module docstring. The
#: invariant: ``refused`` if and only if the journal row is durably
#: ``'refused'``; every retryable disposition is ``pending``.
PublicationState = Literal[
    "published",
    "reused",
    "awaiting_integration_binding",
    "pending",
    "refused",
]

#: The three ``PublicationState`` values under which delivery proceeds:
#: this candidate's publication obligation is durably satisfied.
SATISFIED_PUBLICATION_STATES: frozenset[str] = frozenset(
    {"published", "reused", "awaiting_integration_binding"}
)

#: INFRA-532: the ``pending`` reason PREFIX for a pull request the
#: Harness did not open sitting open (or merged) at this candidate's
#: exact head and base. GitHub would 422 any create, and the Harness
#: never adopts, closes or comments on a pull request it did not open,
#: so the candidate WAITS -- no create POST -- until a person closes that
#: pull request or the candidate is withdrawn. The full reason names the
#: number, its author and that clearing step
#: (:func:`_foreign_at_head_reason`).
FOREIGN_PULL_REQUEST_AT_HEAD = "foreign_pull_request_at_head"


def publication_wait_counts_no_attempt(reason: str | None) -> bool:
    """``True`` for a ``pending`` reason that is a candidate WAITING, not
    a failed attempt: the one slot is held (``open_pull_request_occupied``)
    or a foreign pull request holds this exact head
    (:data:`FOREIGN_PULL_REQUEST_AT_HEAD`). Nothing was tried, so the
    wake's ``attempts`` stays put and ``candidate-withdraw`` (which takes
    ``attempts = 0`` only) remains the agent-runnable way out."""

    return reason is not None and (
        reason == "open_pull_request_occupied"
        or reason.startswith(FOREIGN_PULL_REQUEST_AT_HEAD)
    )


# --- Structural ports ------------------------------------------------------


class PullRequestCreator(Protocol):
    """The write half of ``github.py``'s ``GitHubClient`` (INFRA-381 S1)."""

    def create_pull_request(
        self,
        repository: str,
        *,
        head_ref: str,
        base_ref: str,
        head_sha: str,
        title: str,
        body: str,
    ) -> PullRequest: ...


class PullRequestDiscovery(Protocol):
    """The existing, already-shipped read surface this composes with
    (``github.py:569 discover_pull_request``, ``github.py:536
    list_open_pulls``); imported dataclasses only.
    """

    def discover_pull_request(
        self,
        repository: str,
        *,
        branch: str,
        head_sha: str,
        prefer: Callable[[int], bool] | None = None,
    ) -> DiscoveredPull | None: ...

    def list_open_pulls(
        self, repository: str, *, base: str
    ) -> tuple[PullRequestSummary, ...]: ...


class GitHubPort(PullRequestDiscovery, PullRequestCreator, Protocol):
    """The full GitHub surface :class:`PullRequestPublisher` depends on."""


@dataclass(frozen=True, slots=True)
class ObservedCustody:
    """The exact live custody attempt a resolver observed -- the complete
    identity ``PullPublicationJournal.record_awaiting_integration_binding``
    re-proves inside the SAME transaction as its state write (INFRA-381
    correction af0d84c0 packet 3), so a stack-member binding is authorized
    by exactly this attempt and never by whatever row happens to occupy
    the same table/pull-request lookup later (an abandon-and-rebegin of
    repair custody at the same pull request restarts ``custody_revision``
    at 1 under a fresh ``custody_id``; only ``custody_id`` tells the two
    apart). Built from ``merge.CustodyTarget`` by
    :func:`observe_custody_target`; tests construct it directly.

    ``designation_revision`` is the row's lifecycle revision
    (``aggregate_pull_requests.designation_revision`` or
    ``ci_repair_custody.custody_revision``); ``custody_id`` is the repair
    row's own attempt id and ``None`` for an aggregate designation.
    """

    kind: str
    table: str
    pr_number: int
    designation_revision: int
    repository: str
    branch: str
    head_sha: str
    custody_id: str | None


def observe_custody_target(target: Any) -> ObservedCustody | None:
    """Adapt a ``merge.CustodyTarget`` (``kind``/``table``/``pr_number``/
    ``designation_revision`` plus its raw ``row`` mapping) -- or ``None``
    -- into the exact :class:`ObservedCustody` the publisher binds under.
    The repair row's ``custody_id`` is read from the raw row; an
    aggregate carries none.
    """

    if target is None:
        return None
    row = target.row
    return ObservedCustody(
        kind=str(target.kind),
        table=str(target.table),
        pr_number=int(target.pr_number),
        designation_revision=int(target.designation_revision),
        repository=str(row["repository"]),
        branch=str(row["branch"]),
        head_sha=str(row["head_sha"]),
        custody_id=(
            str(row["custody_id"])
            if target.kind == "repair" and row.get("custody_id") is not None
            else None
        ),
    )


class CustodyResolver(Protocol):
    """A connection-bound adapter over ``merge.custody_target_for_pull``
    (``merge.py:611``), parameterized by ``project_key`` per call --
    ``build_merge_flow`` composes one flow shared across every configured
    project (exactly as its own ``window``/``custody`` collaborators take
    ``project_key`` per method call rather than binding one project at
    construction), so this resolver is wired once as, e.g.::

        lambda project_key, *, repository, pr_number: observe_custody_target(
            custody_target_for_pull(
                reader, project_key, repository=repository, pr_number=pr_number,
                aggregate_states=("accepting",), repair_states=("accepting",),
            )
        )

    A non-``None`` result always means a live ``'accepting'`` designation
    as observed by that read; the journal re-proves it at write time.
    """

    def __call__(
        self, project_key: str, *, repository: str, pr_number: int
    ) -> ObservedCustody | None: ...


class PublicationRecord(Protocol):
    """The durable row shape ``PullPublicationJournal`` hands back --
    duck-typed against ``github.PullPublication``. Only the fields this
    module reads.
    """

    publication_id: str
    state: str
    pr_number: int | None
    reason: str | None
    claim_token: str | None


class PublicationClaim(Protocol):
    """The value ``PullPublicationJournal.claim`` returns.

    ``token`` is set only when this caller holds the live execution claim
    for a still-``pending`` row (freshly created or reclaimed from an
    expired lease) and may proceed with discovery/create. ``token`` is
    ``None`` whenever ``publication.state`` is already terminal
    (``published``, ``awaiting_integration_binding``, ``refused``) or
    ``attempted`` (a prior attempt crossed the POST boundary and needs
    reconciliation via ``publication.claim_token``, its own retained
    token) -- see :class:`PullRequestPublisher._reconcile_attempted`.
    """

    publication: PublicationRecord
    token: str | None


class PublicationJournal(Protocol):
    """``github.PullPublicationJournal`` (INFRA-381 S1) over the
    ``candidate_pull_requests`` table, modeled on ``MergeEffectJournal``
    (``github.py:225``): one claim, one immutable identity, replay-safe
    across restarts and concurrent connections.
    """

    def claim(
        self,
        project_key: str,
        repository: str,
        head_ref: str,
        head_sha: str,
        *,
        base_ref: str,
        first_event_id: str,
        request: dict[str, Any],
    ) -> PublicationClaim: ...

    def mark_attempted(self, publication_id: str, *, token: str | None) -> None: ...

    def complete(
        self,
        publication_id: str,
        *,
        token: str | None,
        pr_number: int,
        response: dict[str, Any],
    ) -> PublicationRecord: ...

    def release(
        self, publication_id: str, *, token: str | None, reason: str
    ) -> None: ...

    def refuse(
        self,
        publication_id: str,
        *,
        token: str | None,
        reason: str,
        response: dict[str, Any] | None = None,
    ) -> PublicationRecord: ...

    def refuse_published(
        self,
        publication_id: str,
        *,
        project_key: str,
        repository: str,
        head_ref: str,
        head_sha: str,
        base_ref: str,
        pr_number: int,
        reason: str,
    ) -> PublicationRecord: ...

    def record_awaiting_integration_binding(
        self,
        publication_id: str,
        *,
        token: str | None,
        reason: str,
        custody_table: str,
        custody_pr_number: int,
        custody_repository: str,
        custody_designation_revision: int,
        custody_branch: str,
        custody_head_sha: str,
        custody_id: str | None,
    ) -> PublicationRecord: ...

    def get(self, publication_id: str) -> PublicationRecord | None: ...

    def get_by_identity(
        self,
        project_key: str,
        repository: str,
        head_ref: str,
        head_sha: str,
        base_ref: str,
    ) -> PublicationRecord | None: ...


# --- Discovery eligibility ---------------------------------------------


def _publication_eligibility_reason(
    discovered: DiscoveredPull, *, repository: str, base_ref: str
) -> str | None:
    """``None`` when GitHub's own discovered identity satisfies this
    candidate's publication; else the typed, permanent refusal reason.

    INFRA-381 P2: mirrors ``merger_turns.py``'s
    ``_approval_ineligibility_reason`` (~line 701) -- the SAME
    eligibility rule (same repository AND same head repository, exact
    base match, open OR already merged; closed-unmerged is ineligible),
    applied against this module's own ``repository``/``base_ref``
    parameters instead of a ``ProjectConfig``, and returning THIS
    module's typed refusal vocabulary (a state-machine transition)
    rather than a human sentence (a review persistence refusal). Applied
    identically at every boundary that adopts a discovered pull as
    satisfying publication: initial discovery, attempted reconciliation,
    create-422 adoption, and published replay -- see
    :meth:`PullRequestPublisher._resolve_discovered`/
    ``_adopt_published``. A foreign fork (either side) is never
    completed or reported review-ready; a merged exact-head pull counts
    as satisfied (same as open), so the existing external-integration
    reconciliation this unblocks (``merger_turns.py``) runs normally.
    """

    if discovered.repository != repository or discovered.head_repository != repository:
        return "pull_request_foreign_repository"
    if discovered.base_ref != base_ref:
        return "pull_request_base_mismatch"
    if discovered.state != "open" and not discovered.merged:
        return "pull_request_closed"
    return None


# --- Outcome ---------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class PublicationOutcome:
    """The result of one :meth:`PullRequestPublisher.ensure` call. ``state``
    names the durable disposition the journal row was left in (see
    :data:`PublicationState`)."""

    state: PublicationState
    pr_number: int | None
    reason: str | None
    publication_id: str | None
    #: INFRA-447: for ``reason="open_pull_request_occupied"`` ONLY, the
    #: ``(head_ref, head_sha)`` head IDENTITY of every open pull request
    #: holding the one slot that lives in THIS repository -- the values
    #: this discovery read already had in hand and nothing else knows. It
    #: is how the release pass reaches the candidate that OWNS an open
    #: pull request directly instead of walking the queue for it.
    #:
    #: The sha is carried, not just the ref, because a branch NAME is not
    #: an owner: branches are force-pushed and reused, so the pending wake
    #: on a ref is routinely a different candidate from the one the open
    #: pull request actually has at its head. Only the wake whose
    #: candidate IS this head owns it.
    #:
    #: Every other-branch pull is carried, not just the first, because the
    #: single-slot rule is enforced by the very check that reports this.
    #: INFRA-532: only pull requests the Harness opened are ever carried
    #: (or counted at all); a hand-opened one is invisible here.
    #:
    #: A pull request whose head lives in a FORK is never carried: its ref
    #: and sha are facts about another repository and prove nothing about
    #: which local candidate owns the slot. It still occupies the slot;
    #: the release pass is simply told nothing and falls back to the walk.
    #:
    #: Empty for every other outcome.
    occupied_heads: tuple[tuple[str, str], ...] = ()


def _pending(
    publication_id: str | None,
    reason: str,
    *,
    occupied_heads: tuple[tuple[str, str], ...] = (),
) -> PublicationOutcome:
    return PublicationOutcome(
        state="pending",
        pr_number=None,
        reason=reason,
        publication_id=publication_id,
        occupied_heads=occupied_heads,
    )


def _foreign_at_head_reason(discovered: DiscoveredPull) -> str:
    """The one typed wait for a foreign pull request at the exact head,
    naming it, its author and the step that clears it."""

    number = discovered.number
    author = sanitize_text(discovered.author or "an unknown author", 64)
    if discovered.merged:
        state = "merged"
        clearing = "candidate-withdraw this candidate"
    else:
        state = discovered.state
        clearing = f"close #{number} on GitHub, or candidate-withdraw this candidate"
    return (
        f"{FOREIGN_PULL_REQUEST_AT_HEAD}: #{number} ({state}, by {author}) "
        "is at this exact head and base but the Harness did not open it; "
        f"clear: {clearing}"
    )


def _created_response(created: PullRequest, *, repository: str) -> dict[str, Any]:
    """INFRA-566: the ``response_json`` a REFUSED create journals for the
    pull request it nonetheless opened, so ``pull_request_ownership``
    keeps counting it as the Harness's own. ``number`` is recorded only
    when the pull request lives in this row's repository -- ownership is
    keyed on (repository, number), and a number in another repository
    names nothing here; the audit keeps it as ``foreign_number``."""

    in_repository = created.base_repository == repository
    return {
        "number" if in_repository else "foreign_number": created.number,
        "refused_after_create": True,
        "repository": created.base_repository,
        "head_repository": created.head_repository,
        "head_ref": created.head_ref,
        "head_sha": created.head_sha,
        "base_ref": created.base_ref,
    }


def _refused(publication_id: str, reason: str) -> PublicationOutcome:
    return PublicationOutcome(
        state="refused", pr_number=None, reason=reason, publication_id=publication_id
    )


# --- Publisher ---------------------------------------------------------


class PullRequestPublisher:
    """Create or verify the one pull request a submitted candidate needs.

    Reuses the credentialed ``GitHubClient`` identity (the same one that
    merges, satisfying "Sol owns PRs" without a second authority) and the
    durable publication journal; never a helper path and never a second
    PR authority.
    """

    def __init__(
        self,
        *,
        github: GitHubPort,
        journal: PublicationJournal,
        custody_resolver: CustodyResolver,
        harness_opened: HarnessOpened,
    ) -> None:
        self._github = github
        self._journal = journal
        self._custody = custody_resolver
        # INFRA-532: ``(project_key, repository, pr_number) -> bool``, the
        # durable ownership predicate (``pull_request_ownership.
        # harness_opened_pull_request`` over this flow's database, wired
        # by ``merge_flow.build_merge_flow``). Required: a pull request it
        # does not name is invisible here -- it never occupies the slot, is
        # never stacked behind, never named as a slot holder and never
        # adopted by discovery. The one place it is still SEEN is a
        # foreign pull request at this exact head and base, which GitHub
        # would 422 any create against: a typed wait naming it
        # (:data:`FOREIGN_PULL_REQUEST_AT_HEAD`), never a create POST.
        self._harness_opened = harness_opened

    def status(
        self,
        project_key: str,
        *,
        repository: str,
        head_ref: str,
        head_sha: str,
        base_ref: str,
    ) -> PublicationOutcome | None:
        """Read-only report of the current durable publication state for
        this exact candidate identity -- never claims, mutates, or reads
        GitHub. ``None`` when no publication row exists yet (``ensure``
        was never called for this exact identity, e.g. no publisher was
        wired, or delivery never reached the publication hook).

        For status/display surfaces (the CLI's ``candidate submit``
        payload, INFRA-381) that must never trigger a write or a network
        call as a side effect of merely reporting state. INFRA-381 P5:
        ``base_ref`` is part of the exact candidate identity -- the same
        head proposed at two different bases is two distinct rows, and
        this reports the exact one the caller means.
        """

        record = self._journal.get_by_identity(
            project_key, repository, head_ref, head_sha, base_ref
        )
        if record is None:
            return None
        if record.state == "published":
            return PublicationOutcome(
                state="published",
                pr_number=record.pr_number,
                reason=None,
                publication_id=record.publication_id,
            )
        if record.state == "awaiting_integration_binding":
            return PublicationOutcome(
                state="awaiting_integration_binding",
                pr_number=None,
                reason=None,
                publication_id=record.publication_id,
            )
        if record.state == "refused":
            return _refused(record.publication_id, record.reason or "refused")
        # 'pending' or 'attempted': not yet resolved either way.
        return PublicationOutcome(
            state="pending",
            pr_number=None,
            reason=record.reason,
            publication_id=record.publication_id,
        )

    def ensure(
        self,
        project_key: str,
        *,
        repository: str,
        head_ref: str,
        head_sha: str,
        base_ref: str,
        first_event_id: str,
        title: str,
        body: str,
    ) -> PublicationOutcome:
        request = {
            "head_ref": head_ref,
            "base_ref": base_ref,
            "head_sha": head_sha,
            "title": title,
            "body": body,
        }
        try:
            claim = self._journal.claim(
                project_key,
                repository,
                head_ref,
                head_sha,
                base_ref=base_ref,
                first_event_id=first_event_id,
                request=request,
            )
        except PublicationInFlight:
            return _pending(None, "publication_claimed")
        except GitHubError as error:
            # INFRA-381 F1: a stale/foreign identity conflict (base ref
            # mismatch) or any other journal-level refusal at claim time
            # is retryable, never a crash -- a re-run ``candidate submit``
            # (a fresh event id, hence a different title/body every
            # time) must never exit non-zero forever for this head.
            return _pending(None, sanitize_text(str(error)))

        try:
            return self._ensure_with_claim(
                claim,
                project_key=project_key,
                repository=repository,
                head_ref=head_ref,
                head_sha=head_sha,
                base_ref=base_ref,
                title=title,
                body=body,
            )
        except GitHubError:
            # INFRA-381 F5: a journal compare-and-set loss (a reclaimer
            # won the row's lease, or completed/released it, between
            # this caller's own claim and its next journal write; or,
            # for a published replay, a competing exact-row transition)
            # is a retryable outcome, never an unhandled crash. The row
            # itself is exactly whatever the winning caller left it as;
            # the next delivery re-reads it from scratch.
            return _pending(claim.publication.publication_id, "publication_claim_lost")

    def _ensure_with_claim(
        self,
        claim: PublicationClaim,
        *,
        project_key: str,
        repository: str,
        head_ref: str,
        head_sha: str,
        base_ref: str,
        title: str,
        body: str,
    ) -> PublicationOutcome:
        record = claim.publication
        publication_id = record.publication_id
        token = claim.token

        if token is None:
            if record.state == "published":
                return self._adopt_published(
                    record,
                    project_key=project_key,
                    repository=repository,
                    head_ref=head_ref,
                    head_sha=head_sha,
                    base_ref=base_ref,
                )
            if record.state == "awaiting_integration_binding":
                return PublicationOutcome(
                    state="awaiting_integration_binding",
                    pr_number=None,
                    reason=None,
                    publication_id=publication_id,
                )
            if record.state == "refused":
                return _refused(publication_id, record.reason or "refused")
            if record.state == "attempted":
                return self._reconcile_attempted(
                    record,
                    project_key=project_key,
                    repository=repository,
                    head_ref=head_ref,
                    head_sha=head_sha,
                    base_ref=base_ref,
                )
            raise GitHubError(
                "publication claim carries neither a token nor a "
                "reachable terminal/attempted row"
            )

        discovered, failure = self._discover(
            project_key,
            repository,
            head_ref,
            head_sha,
            publication_id=publication_id,
            token=token,
            fence_before_release=True,
            release_on_failure=True,
        )
        if failure is not None:
            return failure
        # INFRA-532: a fresh claim never crossed the POST boundary, so a
        # pull request already at this exact head is adoptable only when
        # durable state proves the Harness opened it; anyone else's is
        # never adopted, refused, or closed from here. One that is open
        # (or merged) toward this base would 422 any create, so it is a
        # typed wait naming it -- no POST, no attempt counted.
        discovered, foreign = self._split_discovered(
            project_key, discovered, repository=repository, base_ref=base_ref
        )
        if foreign is not None:
            self._journal.mark_attempted(publication_id, token=token)
            self._journal.release(publication_id, token=token, reason=foreign)
            return _pending(publication_id, foreign)
        if discovered is not None:
            return self._resolve_discovered(
                discovered,
                publication_id=publication_id,
                token=token,
                repository=repository,
                base_ref=base_ref,
                fence_first=True,
            )

        try:
            listed = self._github.list_open_pulls(repository, base=base_ref)
        except GitHubError as error:
            reason = sanitize_text(str(error))
            self._journal.mark_attempted(publication_id, token=token)
            self._journal.release(publication_id, token=token, reason=reason)
            return _pending(publication_id, reason)
        # INFRA-532: every decision below -- own-branch mismatch, the
        # sole-custody stacking count, the occupied refusal and its
        # ``occupied_heads`` -- sees ONLY pull requests the Harness
        # opened. A human's pull request toward the same base (jo-loans
        # #3807 into ``polysizer-refactor-2``) is as if it did not exist.
        open_pulls = [
            pull
            for pull in listed
            if self._is_harness_opened(project_key, repository, pull.number)
        ]

        # INFRA-381 F4: a summary entry that already carries this exact
        # head SHA is never a mismatch -- ``discover_pull_request``
        # above already ruled out an adoptable exact match (a stricter
        # check: same-repository, no-fork head), so a same-head-sha
        # summary hit here can only be the very pull request discovery
        # itself would have found; treating it as a mismatch would
        # refuse a candidate whose own pull request already exists.
        own_branch = [
            pull
            for pull in open_pulls
            if pull.head_ref == head_ref and pull.head_sha != head_sha
        ]
        if own_branch:
            # List-derived and possibly transient (the conflicting pull
            # request may close, or the branch be force-pushed back to
            # this exact head): released, reported ``pending`` -- never
            # the terminal ``refused`` label (INFRA-381 correction
            # af0d84c0 packet 2).
            self._journal.mark_attempted(publication_id, token=token)
            self._journal.release(
                publication_id, token=token, reason="pull_request_head_mismatch"
            )
            return _pending(publication_id, "pull_request_head_mismatch")

        other_branch = [pull for pull in open_pulls if pull.head_ref != head_ref]
        if other_branch:
            target: ObservedCustody | None = None
            if len(other_branch) == 1:
                # INFRA-381 P3: the resolver itself is wired (``merge_flow.
                # build_merge_flow``) to only ever return a LIVE
                # 'accepting' designation here -- new-member resolution
                # never stacks behind a finalizing/settling aggregate or a
                # finalizing repair, which fall through to the ordinary
                # ``open_pull_request_occupied`` pending case below,
                # exactly as any other unrelated open pull request does.
                target = self._custody(
                    project_key, repository=repository, pr_number=other_branch[0].number
                )
            if target is not None:
                try:
                    # INFRA-381 correction af0d84c0 packet 3: the EXACT
                    # observed attempt -- including the repair
                    # ``custody_id`` and the observed branch/head -- is
                    # what the journal re-proves in the same transaction
                    # as its state write; ``kind`` is derived there from
                    # the whitelisted table, never trusted from here.
                    self._journal.record_awaiting_integration_binding(
                        publication_id,
                        token=token,
                        reason=(
                            f"stack_member_of_{target.kind}_pr_{target.pr_number}"
                        ),
                        custody_table=target.table,
                        custody_pr_number=target.pr_number,
                        custody_repository=target.repository,
                        custody_designation_revision=target.designation_revision,
                        custody_branch=target.branch,
                        custody_head_sha=target.head_sha,
                        custody_id=target.custody_id,
                    )
                except PublicationCustodyStale:
                    # INFRA-381 P3: the custody observed above already
                    # moved on (released/redesignated/finalized/
                    # abandoned/replaced) by the time this write reached
                    # its own compare-and-set -- never a false terminal
                    # stack membership. The row is untouched (still
                    # 'pending' under this live token); the next delivery
                    # re-decides the whole mode from scratch. A stale
                    # TOKEN never reaches here: the journal establishes
                    # token ownership before it classifies custody drift,
                    # so that loser surfaces as ``publication_claim_lost``
                    # via ``ensure``'s GitHubError catch instead.
                    return _pending(publication_id, "custody_binding_no_longer_live")
                return PublicationOutcome(
                    state="awaiting_integration_binding",
                    pr_number=None,
                    reason=None,
                    publication_id=publication_id,
                )
            self._journal.mark_attempted(publication_id, token=token)
            self._journal.release(
                publication_id, token=token, reason="open_pull_request_occupied"
            )
            # INFRA-447: name the head IDENTITY of every open pull
            # request holding the slot whose head is in this repository,
            # in list order. Which of them a local candidate owns is the
            # release pass's question, answered by matching a pending
            # wake's ``(branch, candidate_sha)`` against these pairs; a
            # ref alone would name whatever wake happens to sit on a
            # reused or force-pushed branch, and a fork's head names
            # nothing here at all.
            return _pending(
                publication_id,
                "open_pull_request_occupied",
                occupied_heads=tuple(
                    (pull.head_ref, pull.head_sha)
                    for pull in other_branch
                    if pull.head_repository == repository
                ),
            )

        return self._create(
            publication_id,
            token,
            project_key=project_key,
            repository=repository,
            head_ref=head_ref,
            base_ref=base_ref,
            head_sha=head_sha,
            title=title,
            body=body,
        )

    def _is_harness_opened(
        self, project_key: str, repository: str, pr_number: int
    ) -> bool:
        return self._harness_opened(project_key, repository, pr_number)

    def _own_discovered(
        self, project_key: str, discovered: DiscoveredPull | None
    ) -> DiscoveredPull | None:
        """INFRA-532: ``discovered`` when the Harness opened it, else
        ``None``."""

        if discovered is None:
            return None
        if self._is_harness_opened(
            project_key, discovered.repository, discovered.number
        ):
            return discovered
        return None

    def _split_discovered(
        self,
        project_key: str,
        discovered: DiscoveredPull | None,
        *,
        repository: str,
        base_ref: str,
    ) -> tuple[DiscoveredPull | None, str | None]:
        """INFRA-532: ``(own, foreign_wait_reason)`` for one discovery
        result before a create. ``own`` is ``discovered`` when the Harness
        opened it. A foreign one that is open or merged in this repository
        toward exactly this base is what GitHub would 422 a create
        against, so it yields the :data:`FOREIGN_PULL_REQUEST_AT_HEAD`
        wait naming it; any other foreign one (closed unmerged, another
        base, a fork) blocks nothing and is treated as no pull request."""

        own = self._own_discovered(project_key, discovered)
        if discovered is None or own is not None:
            return own, None
        if (
            _publication_eligibility_reason(
                discovered, repository=repository, base_ref=base_ref
            )
            is None
        ):
            return None, _foreign_at_head_reason(discovered)
        return None, None

    def _discover(
        self,
        project_key: str,
        repository: str,
        head_ref: str,
        head_sha: str,
        *,
        publication_id: str,
        token: str | None,
        fence_before_release: bool,
        release_on_failure: bool,
    ) -> tuple[DiscoveredPull | None, PublicationOutcome | None]:
        """One discovery read, with the journal effect of a FAILED read
        chosen by the caller (INFRA-381 correction af0d84c0 packet 4):

        * ``release_on_failure=True`` -- a pre-create read (nothing has
          been posted yet, so the claim is safe to hand back) or a
          post-422 read (GitHub confirmed the POST created nothing):
          the row is released to ``'pending'`` under ``token``
          (fenced first when ``fence_before_release`` says the claim is
          still fresh).
        * ``release_on_failure=False`` -- an attempted-reconciliation
          read (the create's outcome is still UNKNOWN: a transport
          failure, a malformed 201, or a process lost after the fence):
          the row stays exactly ``'attempted'`` with its retained token,
          across any number of failed reads, lease expiries and
          restarts; only a successful discovery result may ever move
          it. The read failure is reported ``pending`` to the caller.
        """

        try:
            return (
                self._github.discover_pull_request(
                    repository,
                    branch=head_ref,
                    head_sha=head_sha,
                    # INFRA-566: among several open (or, with none open,
                    # merged) pull requests at this exact head, the one
                    # recorded as the Harness's own wins (the INFRA-532
                    # ownership predicate); a closed-unmerged one never
                    # competes, recorded or not.
                    prefer=lambda number: self._is_harness_opened(
                        project_key, repository, number
                    ),
                ),
                None,
            )
        except GitHubError as error:
            reason = sanitize_text(str(error))
            if release_on_failure and token is not None:
                if fence_before_release:
                    self._journal.mark_attempted(publication_id, token=token)
                self._journal.release(publication_id, token=token, reason=reason)
            return None, _pending(publication_id, reason)

    def _adopt_published(
        self,
        existing: PublicationRecord,
        *,
        project_key: str,
        repository: str,
        head_ref: str,
        head_sha: str,
        base_ref: str,
    ) -> PublicationOutcome:
        """Replay of an already-``'published'`` row against a fresh
        discovery (INFRA-381 correction af0d84c0 packet 2).

        An eligible discovered pull (open or merged, same repository,
        exact base) keeps the row satisfied: ``reused`` with the actually
        discovered number, no write. An ineligible one -- closed
        unmerged, re-targeted to the wrong base, or now a foreign fork --
        is durably refused through the journal's exact-row
        ``refuse_published`` compare-and-set (identity, recorded pull
        number and ``'published'`` state all re-proven; the refusal event
        appended atomically), so the row, ``status()`` and the returned
        outcome agree and the wake can be terminalized exactly once. A
        competing exact-row change raises from the journal and surfaces
        as ``pending``/``publication_claim_lost`` via ``ensure``. A
        discovery MISS (no pull request at this branch carries the head
        any more -- a force-push moved it) is list-derived and possibly
        transient: ``pending``/``pull_request_head_moved``, no write. A
        failed discovery read is ``pending`` with no write.
        """

        publication_id = existing.publication_id
        discovered, failure = self._discover(
            project_key,
            repository,
            head_ref,
            head_sha,
            publication_id=publication_id,
            token=None,
            fence_before_release=False,
            release_on_failure=False,
        )
        if failure is not None:
            return failure
        discovered = self._own_discovered(project_key, discovered)
        if discovered is None:
            return _pending(publication_id, "pull_request_head_moved")
        reason = _publication_eligibility_reason(
            discovered, repository=repository, base_ref=base_ref
        )
        if reason is None:
            # INFRA-381 P2: replay returns the actually discovered
            # durable identity (never the previously-stored
            # ``existing.pr_number`` blindly) -- read-only, no
            # journal write; a merged exact-head pull is satisfied
            # exactly like an open one, so the existing external-
            # integration reconciliation (``merger_turns.py``) runs.
            return PublicationOutcome(
                state="reused",
                pr_number=discovered.number,
                reason=None,
                publication_id=publication_id,
            )
        if existing.pr_number is None:
            raise GitHubError("published row carries no pull-request number")
        self._journal.refuse_published(
            publication_id,
            project_key=project_key,
            repository=repository,
            head_ref=head_ref,
            head_sha=head_sha,
            base_ref=base_ref,
            pr_number=existing.pr_number,
            reason=reason,
        )
        return _refused(publication_id, reason)

    def _reconcile_attempted(
        self,
        record: PublicationRecord,
        *,
        project_key: str,
        repository: str,
        head_ref: str,
        head_sha: str,
        base_ref: str,
    ) -> PublicationOutcome:
        own_token = record.claim_token
        discovered, failure = self._discover(
            project_key,
            repository,
            head_ref,
            head_sha,
            publication_id=record.publication_id,
            token=own_token,
            fence_before_release=False,
            # INFRA-381 correction af0d84c0 packet 4: a failed recovery
            # read never releases the fence -- the create's outcome is
            # still unknown until a discovery result says otherwise.
            release_on_failure=False,
        )
        if failure is not None:
            return failure
        # INFRA-532: deliberately NOT filtered through ``_own_discovered``.
        # This row is ``'attempted'``: the Harness itself crossed the POST
        # boundary for exactly this head and lost the response, so the
        # durable attempted row IS the proof a pull request found here is
        # the one this Harness opened -- the only case in which no other
        # table names it yet.
        if discovered is not None:
            return self._resolve_discovered(
                discovered,
                publication_id=record.publication_id,
                token=own_token,
                repository=repository,
                base_ref=base_ref,
                fence_first=False,
            )
        # An authoritative miss: GitHub has no pull request at this exact
        # head, so the attempt provably created nothing -- the documented
        # release/retry path.
        self._journal.release(
            record.publication_id,
            token=own_token,
            reason="publication_attempt_unconfirmed",
        )
        return _pending(record.publication_id, "publication_attempt_unconfirmed")

    def _resolve_discovered(
        self,
        discovered: DiscoveredPull,
        *,
        publication_id: str,
        token: str | None,
        repository: str,
        base_ref: str,
        fence_first: bool,
    ) -> PublicationOutcome:
        """The ONE eligibility decision for a discovery-proven exact-head
        pull, shared (INFRA-381 P2) by initial discovery, attempted
        reconciliation, and create-422 adoption -- the identical
        predicate ``_adopt_published`` (published replay) also applies.
        """

        if fence_first:
            self._journal.mark_attempted(publication_id, token=token)
        reason = _publication_eligibility_reason(
            discovered, repository=repository, base_ref=base_ref
        )
        if reason is None:
            # A merged exact-head pull is satisfied exactly like an open
            # one (INFRA-381 P2): the existing external-integration
            # reconciliation (``merger_turns.py``) runs from here.
            self._journal.complete(
                publication_id,
                token=token,
                pr_number=discovered.number,
                response={
                    "adopted": True,
                    "number": discovered.number,
                    "head_sha": discovered.head_sha,
                    "base_ref": discovered.base_ref,
                    "merged": discovered.merged,
                },
            )
            return PublicationOutcome(
                state="reused",
                pr_number=discovered.number,
                reason=None,
                publication_id=publication_id,
            )
        # INFRA-381 F4/P2: discovery-proven and permanent -- a base
        # mismatch, a closed-unmerged pull, or a foreign fork at this
        # exact immutable head never resolves itself; retrying can never
        # produce a different outcome.
        self._journal.refuse(publication_id, token=token, reason=reason)
        return _refused(publication_id, reason)

    def _create(
        self,
        publication_id: str,
        token: str | None,
        *,
        project_key: str,
        repository: str,
        head_ref: str,
        base_ref: str,
        head_sha: str,
        title: str,
        body: str,
    ) -> PublicationOutcome:
        self._journal.mark_attempted(publication_id, token=token)
        try:
            created = self._github.create_pull_request(
                repository,
                head_ref=head_ref,
                base_ref=base_ref,
                head_sha=head_sha,
                title=title,
                body=body,
            )
        except PullRequestAlreadyExists:
            # INFRA-381 P2: the create-422 adoption path applies the
            # SAME shared eligibility predicate as every other discovery
            # boundary -- never its own narrower open-and-base-matches-
            # only check. GitHub confirmed the POST created nothing, so a
            # failed recovery read here may release the fence (a
            # definitive no-create), unlike attempted reconciliation.
            discovered, failure = self._discover(
                project_key,
                repository,
                head_ref,
                head_sha,
                publication_id=publication_id,
                token=token,
                fence_before_release=False,
                release_on_failure=True,
            )
            if failure is not None:
                return failure
            # INFRA-532: the 422 proves THIS POST created nothing, so the
            # pull request GitHub says exists is adoptable only when
            # durable state proves the Harness opened it. A foreign one
            # (opened since the pre-create discovery) is the same named
            # wait as there, never adopted or refused.
            discovered, foreign = self._split_discovered(
                project_key, discovered, repository=repository, base_ref=base_ref
            )
            if foreign is not None:
                self._journal.release(publication_id, token=token, reason=foreign)
                return _pending(publication_id, foreign)
            if discovered is not None:
                return self._resolve_discovered(
                    discovered,
                    publication_id=publication_id,
                    token=token,
                    repository=repository,
                    base_ref=base_ref,
                    fence_first=False,
                )
            self._journal.release(
                publication_id,
                token=token,
                reason="pull_request_already_exists_unresolved",
            )
            return _pending(publication_id, "pull_request_already_exists_unresolved")
        except GitHubMalformedPublicationResponse as error:
            # INFRA-381 P4: GitHub confirmed creation (201) but the
            # response cannot prove the created identity -- the outcome
            # is UNKNOWN, never confirmed-wrong, so this stays
            # 'attempted' (never released), exactly like a transport
            # failure: the next delivery's discovery step, never a
            # second blind POST, is the only way this is resolved.
            return _pending(publication_id, sanitize_text(str(error)))
        except PullRequestPublicationMismatch as mismatch:
            # INFRA-381 F4: discovery-proven and permanent -- GitHub's
            # own create response, not a list summary, carried the
            # wrong identity; retrying the identical request can never
            # produce a different response. INFRA-566: the pull request
            # GitHub DID open is journaled with the refusal, in the same
            # transaction, so it stays Harness-owned (1ALL-3025: #3830
            # otherwise blocked its own issue as "foreign" for 3.5h).
            # Known gap: if the process dies after GitHub's 201 and before
            # this refuse commits, the row stays 'attempted' and discovery
            # by the requested sha misses the pull request once its branch
            # has moved.
            self._journal.refuse(
                publication_id,
                token=token,
                reason="pull_request_publication_mismatch",
                response=(
                    None
                    if mismatch.pull is None
                    else _created_response(mismatch.pull, repository=repository)
                ),
            )
            return _refused(publication_id, "pull_request_publication_mismatch")
        except GitHubTransportFailure as error:
            # INFRA-381 F6: the POST's outcome is genuinely unknown --
            # it may have reached GitHub and created the pull request.
            # The row stays 'attempted' (never released to 'pending'):
            # the next delivery's discovery step, never a second blind
            # POST, is the only way this is ever resolved.
            return _pending(publication_id, sanitize_text(str(error)))
        except GitHubError as error:
            reason = sanitize_text(str(error))
            self._journal.release(publication_id, token=token, reason=reason)
            return _pending(publication_id, reason)

        if (
            created.head_sha != head_sha
            or created.head_ref != head_ref
            or created.base_ref != base_ref
            or created.repository != repository
            or created.head_repository != repository
            or created.base_repository != repository
        ):
            # INFRA-381 F4: discovery-proven and permanent -- the same
            # defense-in-depth check as ``PullRequestPublicationMismatch``
            # above, just against the raw response object (and, INFRA-566,
            # the same ownership record of what the create opened).
            self._journal.refuse(
                publication_id,
                token=token,
                reason="pull_request_publication_mismatch",
                response=_created_response(created, repository=repository),
            )
            return _refused(publication_id, "pull_request_publication_mismatch")

        self._journal.complete(
            publication_id,
            token=token,
            pr_number=created.number,
            response={
                "number": created.number,
                "head_sha": created.head_sha,
                "base_ref": created.base_ref,
            },
        )
        return PublicationOutcome(
            state="published",
            pr_number=created.number,
            reason=None,
            publication_id=publication_id,
        )
