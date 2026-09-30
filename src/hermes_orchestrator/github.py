"""Deterministic GitHub pull-request reads and compare-and-merge mutation."""

from __future__ import annotations

import json
import re
import sqlite3
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from typing import Any, NoReturn, Protocol

import httpx

from hermes_orchestrator.circleci import CiCheck, sanitize_text
from hermes_orchestrator.db import Database
from hermes_orchestrator.plain_text import hygiene

_SHA_PATTERN = re.compile(r"^[0-9a-f]{40}$")
_REF_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]*$")
_REPOSITORY_PATTERN = re.compile(
    r"^[A-Za-z0-9][A-Za-z0-9._-]*/[A-Za-z0-9][A-Za-z0-9._-]*$"
)
_MERGE_METHODS = frozenset({"merge", "squash", "rebase"})
#: INFRA-403 (C2): the ONE 405 shape that is a bounded wait. GitHub
#: answers "Merge already in progress" while it is still finishing a
#: merge whose call died client-side (the 2026-09-20 incident); every
#: other 405 it sends is a refusal to merge this pull request at all.
#: Deliberately narrow -- it must not match a protected branch's own
#: "... checks are in progress", which never resolves by itself. A merge
#: GitHub really is finishing and this misreads is still recorded: it
#: lands, and the convergence reopens the blocked review and settles it.
_MERGE_IN_PROGRESS = re.compile(
    r"already in progress|base branch was modified", re.IGNORECASE
)
#: GitHub's own rate-limit messages: the primary limit ("API rate limit
#: exceeded", a 403) and the secondary one ("You have exceeded a secondary
#: rate limit", formerly "abuse detection", a 403 or a 429), and the
#: GraphQL mutation's secondary limit ("was submitted too quickly", which
#: ``gh`` prints; INFRA-478 critique F-gh). A throttle says nothing about
#: the request it refused.
_RATE_LIMITED = re.compile(
    r"rate limit|abuse detection|submitted too quickly", re.IGNORECASE
)
_API_VERSION = "2022-11-28"


class GitHubError(RuntimeError):
    """Raised when GitHub state cannot be established deterministically."""


class GitHubTransportFailure(GitHubError):
    """A GitHub call's outcome is unknown because the transport itself
    failed (timeout, connection reset, DNS, ...) -- as opposed to GitHub
    answering with a definitive non-2xx status.

    INFRA-381 F6: raised by :meth:`GitHubClient.create_pull_request` for
    a transport-level failure on the create POST. Unlike a clean
    non-201 refusal (still a plain :class:`GitHubError`, definitively
    NOT created), a transport failure means the POST may or may not have
    reached GitHub -- the caller's journal keeps the row ``'attempted'``
    for this case (never releases to ``'pending'``), so the next
    delivery's discovery step is the one and only way the outcome is
    ever resolved, and a second blind POST can never happen.
    """


class GitHubAuthFailure(GitHubError):
    """INFRA-403 (I2): GitHub refused a READ for who we are -- 401 (a
    rotated, revoked or malformed token) or a 403 that is NOT a rate
    limit (a token without the repository scope, an org policy).

    It is separated from every other :class:`GitHubError` for one
    reason: the merge path's typed bounded waits retry on a timer, and
    no number of retries makes a credential work. It is still CAUGHT
    with every other :class:`GitHubError` and is still that wait
    (fourth critique, F2: a raise aborted the whole settlement recovery
    pass and every verdict submission of the project); the type only
    lets ``ReviewService`` say so once per process. A rate-limit 403 is
    a plain :class:`GitHubError` -- time does clear that one.
    """


class GitHubNotFound(GitHubError):
    """Correction fc050768 (packet 3): GitHub answered a READ with 404.

    GitHub answers 404 -- not 403 -- to a token that cannot see a
    PRIVATE repository, because it hides the resource's existence from
    an unauthorized caller. ``Jo-Solutions-Engineering/harness`` is
    private, so 404 is the status this runtime actually receives when
    its credential loses access, and the status the merge path used to
    turn into a silent unbounded wait.

    One pull-request read CANNOT tell that apart from a pull request
    that genuinely no longer exists (a deleted repository, a wrong
    number): GitHub sends the identical 404 for both, deliberately. Both
    are reported for the same reason -- neither is a condition any
    number of timed retries clears, and the merge outcome cannot be
    established while it lasts -- so the message names both instead of
    accusing the credential. It is still CAUGHT with every other
    :class:`GitHubError` and is still the same bounded wait; the type
    only lets ``ReviewService`` say it once per process.
    """


class GitHubPullRequestMissing(GitHubNotFound):
    """GitHub answered 404 for a pull-request read: it does not exist.

    INFRA-443 correction (MAJOR 2). A definitive "there is no such pull
    request" is not a retryable failure -- re-driving the identical read
    forever can never change the answer -- so a caller whose whole job is
    to close that pull request converges on it instead of deferring.

    INFRA-403 merge: a subclass of :class:`GitHubNotFound`, so the
    resolve path (which catches the parent) and the publication-slot
    close path (which catches this class) both see the one 404 read.
    """


class GitHubRepositoryMismatch(GitHubError):
    """A structurally valid pull-request read named a base repository
    other than the one requested.

    Raised by ``_parse_common_identity`` with ``enforce_repository=True``
    (every read through :meth:`GitHubClient.get_pull_request`) -- this is
    the FIRST place a base-repository mismatch is ever observed in
    production, before any caller-side comparison runs. INFRA-485 item 1:
    a plain :class:`GitHubError` here read to a caller as "GitHub is
    unavailable, retry", which is both wrong (the read succeeded; the
    binding is wrong) and useless (retrying an identical read can never
    change which repository the pull request belongs to). Separated out
    so a caller can name the real problem and the real recovery instead
    of a generic transient-failure message.
    """


class MergeBlocked(GitHubError):
    """Raised before any mutation when the merge preconditions fail."""


class MergeRaceLost(MergeBlocked):
    """Raised when GitHub rejected the exact expected head at merge time."""


class MergeRefused(MergeBlocked):
    """INFRA-478: GitHub answered the merge PUT with a definitive 4xx.

    GitHub refused the request and performed nothing (the pull request was
    re-read open and unmerged at the bound head), so the effect row was
    released to ``'pending'``. Unlike every other :class:`MergeBlocked`
    the cause is usually outside the candidate -- a demoted account (404),
    a revoked token (401), branch protection (405), a required check
    (422) -- so the settle path parks the review with ``status`` and the
    reason, and ``merge-settle --review`` retries it once the cause is
    fixed.
    """

    def __init__(self, message: str, *, status: int) -> None:
        super().__init__(message)
        self.status = status


class MergeMergeabilityUnknown(MergeBlocked):
    """INFRA-498 (critique I4): ``mergeable`` is still ``null`` -- GitHub
    has not finished computing it -- even after one immediate re-read.

    This is not GitHub judging the candidate the way a real merge
    conflict or a draft is: nothing here says the pull request cannot be
    merged, only that GitHub has not answered yet. No mutation is
    attempted and no journal claim is taken before this is raised, so
    there is nothing to release. Unlike :class:`MergeRefused`, this is a
    :class:`MergeBlocked` subclass ONLY so it still fails closed on any
    caller that does not know about it; the settle path (``_drive_merge``)
    catches it specifically and reports a self-resolving ``deferred``
    wait -- the same shape as :class:`MergeOutcomePending` -- never a
    park, because GitHub's own background computation clears this on its
    own (ordinarily within seconds), exactly like
    ``PullRequestMergeabilityUnknown`` (review_intake.py),
    ``AGGREGATE_MERGEABILITY_UNKNOWN`` (merge.py) and ``_STACK_TRANSIENT``
    (merger_turns.py) already treat the same GitHub fact elsewhere.
    """


class MergeAmbiguous(GitHubError):
    """Pull-request identity cannot be proven either way (more than one
    pull request matches a discovery).

    INFRA-403: :meth:`GitHubClient.merge` no longer raises it -- every
    formerly ambiguous merge outcome is a :class:`MergeOutcomePending`
    bounded wait that the next pull-request read settles.
    """


class MergeOutcomePending(GitHubError):
    """INFRA-403: the merge is not known to have landed or failed YET.

    A bounded wait, never a failure: the merge call died in transport,
    GitHub answered with an in-progress / unclassified status, or another
    live attempt holds the effect's execution lease. The effect row keeps
    its lease; ``retry_after`` is that lease's expiry (ISO-8601) when one
    is known. The settle path re-reads the pull request on its next pass:
    merged -> the effect completes with the observed merge sha; still
    unmerged once the lease expired -> the head-guarded merge is retried.
    """

    def __init__(self, message: str, *, retry_after: str | None = None) -> None:
        super().__init__(message)
        self.retry_after = retry_after


class MergeInFlight(MergeOutcomePending):
    """Another live attempt holds the execution lease for this effect."""


class MergeCandidateOwned(GitHubError):
    """The canonical merge candidate (repository, pull request, exact head)
    is already owned by a DIFFERENT effect id.

    INFRA-387: raised by :meth:`MergeEffectJournal.record_external` (and
    :meth:`MergeEffectJournal.claim`) exactly where the unique index
    ``github_merge_candidate_owner`` (migration 0005) refuses a second
    ``github_merge_effects`` row for one real merge. The message is the
    historical one, so every caller that matched on it keeps matching;
    the type lets ``ReviewService.reconcile_external_merge`` resolve the
    existing owner (:meth:`MergeEffectJournal.owner_of`) and, after
    proving inclusion, link the included review to that owner through
    ``github_merge_effect_inclusions`` (migration 0122) instead of ever
    inserting a duplicate effect.
    """


class PublicationInFlight(GitHubError):
    """Another live claim holds this exact publication candidate.

    Raised only while a competing ``PullPublicationJournal.claim`` still
    holds an unexpired pre-send ``'pending'`` lease. A claim that already
    crossed the external POST boundary (state ``'attempted'``) is never
    raised this way -- whether the earlier POST created a pull request or
    not is unknown from this journal alone, so ``claim`` instead RETURNS
    that durable row (``token=None``) for the caller to reconcile via
    :meth:`GitHubClient.discover_pull_request` before calling
    :meth:`PullPublicationJournal.complete` or
    :meth:`PullPublicationJournal.release` with the row's own
    ``claim_token`` -- never a second blind POST.
    """


class PullRequestPublicationMismatch(GitHubError):
    """A create-pull-request response's identity differs from the request.

    Raised when GitHub's response to ``POST /repos/{repo}/pulls`` names a
    different head SHA, head ref, base ref, or repository (either side)
    than what was requested -- the response is never trusted merely
    because the call itself succeeded.

    INFRA-566: ``pull`` is the parsed pull request GitHub DID create (a
    201 is a real, open pull request even when its identity is wrong),
    so the publisher can journal its number as Harness-owned in the same
    transaction as the refusal. ``None`` only for a raise site that has
    no parsed response.
    """

    def __init__(self, message: str, *, pull: PullRequest | None = None) -> None:
        super().__init__(message)
        self.pull = pull


class PullRequestAlreadyExists(GitHubError):
    """GitHub 422 reports a pull request already exists for this head.

    The caller resolves this by discovery
    (:meth:`GitHubClient.discover_pull_request`), never by retrying the
    create -- GitHub itself is the authority for whether one already
    exists, exactly as :class:`DiscoveredPull` is for merge ownership.
    """


class GitHubMalformedPublicationResponse(GitHubError):
    """GitHub answered 201 (create succeeded) but the payload cannot be
    parsed into a full, exact pull-request identity.

    INFRA-381 P4: this is distinct from :class:`PullRequestPublicationMismatch`
    (a STRUCTURALLY VALID response whose identity definitively differs
    from the request -- a confirmed wrong outcome, safe to refuse
    permanently). Here the outcome is UNKNOWN, not confirmed-wrong: GitHub
    said 201, so a pull request may well exist, but this response alone
    cannot prove which one. The caller's journal keeps the row
    ``'attempted'`` (never releases it to ``'pending'``) -- exactly like
    :class:`GitHubTransportFailure` -- so a second POST before the next
    delivery's discovery step can never double-create the pull request.
    """


class PublicationCustodyStale(GitHubError):
    """The live custody row a stack-member binding was about to record no
    longer matches the exact revision the caller observed.

    INFRA-381 P3: raised by
    :meth:`PullPublicationJournal.record_awaiting_integration_binding`
    when its own compare-and-set, taken on the SAME durable write
    boundary as the state transition, finds the named custody row is no
    longer the live ``'accepting'`` designation at the expected
    revision (released, re-designated, finalized, abandoned, or
    replaced between the caller's own custody observation and this
    write). Zero rows are written; the publication row is left exactly
    ``'pending'`` under its own live claim, for the caller's own retry
    or own-publication path -- never a false terminal stack membership.
    """


@dataclass(frozen=True, slots=True)
class GitHubResponse:
    """One transport-level GitHub response."""

    status: int
    payload: Any


class GitHubTransport(Protocol):
    """Narrow injected REST boundary; the client never builds URLs elsewhere."""

    def request(
        self,
        method: str,
        path: str,
        *,
        query: Mapping[str, str] | None = None,
        body: Mapping[str, Any] | None = None,
    ) -> GitHubResponse: ...


#: httpx applies a 5 second default to every phase when no timeout is
#: given. GitHub's merge PUT routinely takes longer than that: on
#: 2026-09-20 three of three merges died client-side at 5 seconds
#: ("merge mutation outcome is unknown: transport failed") while GitHub
#: went on to complete them, which latched the merge effect. The read
#: budget is therefore generous; connecting stays short so a dead
#: network still fails fast.
GITHUB_HTTP_TIMEOUT = httpx.Timeout(connect=10.0, read=180.0, write=30.0, pool=10.0)


class HttpxGitHubTransport:
    """HTTPS transport for api.github.com with an explicit timeout."""

    def __init__(
        self,
        token: str,
        *,
        client: httpx.Client | None = None,
        timeout: httpx.Timeout = GITHUB_HTTP_TIMEOUT,
    ) -> None:
        if not token:
            raise ValueError("GitHub token is required")
        self._token = token
        self._client = client
        self._timeout = timeout

    def request(
        self,
        method: str,
        path: str,
        *,
        query: Mapping[str, str] | None = None,
        body: Mapping[str, Any] | None = None,
    ) -> GitHubResponse:
        owns_client = self._client is None
        client = self._client or httpx.Client(
            base_url="https://api.github.com", timeout=self._timeout
        )
        try:
            response = client.request(
                method,
                path,
                params=dict(query) if query is not None else None,
                json=body,
                headers={
                    "Accept": "application/vnd.github+json",
                    "Authorization": f"Bearer {self._token}",
                    "X-GitHub-Api-Version": _API_VERSION,
                },
            )
        except httpx.HTTPError as error:
            # INFRA-550 (critic S4): a timeout, connection or protocol
            # failure is an unknown outcome, typed like every other GitHub
            # failure so the callers' fail-closed ``GitHubError`` handling
            # covers it. Only the exception type is kept: no URL, header
            # or token can leak into a diagnostic.
            raise GitHubTransportFailure(
                f"GitHub transport request failed: {type(error).__name__}"
            ) from error
        finally:
            if owns_client:
                client.close()
        try:
            payload = response.json()
        except ValueError:
            payload = None
        return GitHubResponse(response.status_code, payload)


@dataclass(frozen=True, slots=True)
class PullRequest:
    """The validated full pull-request identity every merge decision binds."""

    repository: str
    number: int
    state: str
    draft: bool
    merged: bool
    mergeable: bool | None
    merge_commit_sha: str | None
    head_sha: str
    head_ref: str
    head_repository: str
    base_ref: str
    base_repository: str


@dataclass(frozen=True, slots=True)
class PullRequestSummary:
    """One strict pull-request list entry.

    GitHub's list schema (pull-request-simple) omits the ``merged`` and
    ``mergeable`` decision fields, so a summary can never authorize a merge
    decision; eligibility always requires a fresh full read.
    """

    repository: str
    number: int
    state: str
    draft: bool
    head_sha: str
    head_ref: str
    head_repository: str
    base_ref: str
    base_repository: str


@dataclass(frozen=True, slots=True)
class DiscoveredPull:
    """The exactly-one pull request found for one exact head identity.

    INFRA-217 G1: GitHub, not the reviewer, is the authority for PR and
    merge identity. ``merge_sha`` is populated iff ``merged`` is true.

    Sol correction 6e1bfe60 (INFRA-217, Important): discovery alone is not
    approval eligibility. ``repository``, ``head_repository``, and
    ``base_ref`` are carried here so a caller can judge same-repository,
    same-head-repository (no foreign fork), and correct-integration-base
    eligibility without a second GitHub read; head branch and head SHA are
    already exact by construction of the discovery query and need no
    field here. They are populated from the same full pull-request read
    already performed for a closed match, and from the list summary
    (which carries them too) for an open match.
    """

    number: int
    state: str
    merged: bool
    head_sha: str
    merge_sha: str | None
    repository: str
    head_repository: str
    base_ref: str
    #: INFRA-469 correction: WHO opened it (``user.login``) and its
    #: title, as GitHub's own list entry answers them. A discovered pull
    #: request has no journal row proving Harness published it, so a
    #: destructive caller (the corrections close) must prove ownership
    #: from these before acting. ``None`` when GitHub's answer carries no
    #: well-formed value -- which proves nothing, so it is never "ours".
    author: str | None = None
    title: str | None = None


@dataclass(frozen=True, slots=True)
class MergeResult:
    """The confirmed outcome of one deterministic merge mutation."""

    merge_sha: str
    already_merged: bool


@dataclass(frozen=True, slots=True)
class MergeEffect:
    """One durable merge-mutation journal entry."""

    effect_id: str
    state: str
    request: dict[str, Any]
    response: dict[str, Any] | None
    claim_token: str | None
    claim_expires_at: str | None


@dataclass(frozen=True, slots=True)
class MergeClaim:
    """One granted execution claim, or the completed response to replay.

    ``token`` is set when this caller owns the single live mutation attempt;
    ``completed_response`` is set instead when the effect already completed
    and must be replayed without a mutation.
    """

    effect_id: str
    token: str | None
    completed_response: dict[str, Any] | None
    #: INFRA-403 (C2): this claim took over a row a PREVIOUS attempt had
    #: already carried across the mutation boundary (its lease expired).
    #: The merge that follows is therefore at least the second one sent
    #: for the same bound head, which is what bounds an unclassifiable
    #: refusal.
    reclaimed: bool = False


@dataclass(frozen=True, slots=True)
class MergeEffectInclusion:
    """One durable ``github_merge_effect_inclusions`` row (INFRA-387).

    Links an APPROVED, INCLUDED review (its own per-review lookup key
    ``included_effect_id == "merge:<review_id>"``) to the ALREADY
    COMPLETED effect ``effect_id`` another review (``founder_review_id``)
    owns, together with the full identity the inclusion was proven
    against: the included review's immutable ``submitted_sha``, the
    effect request's exact ``effect_head_sha``/``head_ref``/``base_ref``/
    ``merge_method``, the actual ``merge_sha`` the effect completed with,
    and the proven ``relation`` (``'ancestor'``: ``submitted_sha`` is a
    git ancestor of ``effect_head_sha``). Ownership never moves: the
    founder's ``github_merge_effects`` row is untouched, and no second
    effect row exists for the candidate.
    """

    included_effect_id: str
    review_id: str
    effect_id: str
    founder_review_id: str
    project_key: str
    issue_id: str
    repository: str
    pr_number: int
    submitted_sha: str
    effect_head_sha: str
    head_ref: str
    base_ref: str
    merge_method: str
    merge_sha: str
    relation: str = "ancestor"

    def identity(self) -> tuple[Any, ...]:
        """Every field but the recording timestamp -- what a replayed
        insert must match byte-for-byte."""

        return (
            self.included_effect_id,
            self.review_id,
            self.effect_id,
            self.founder_review_id,
            self.project_key,
            self.issue_id,
            self.repository,
            int(self.pr_number),
            self.submitted_sha,
            self.effect_head_sha,
            self.head_ref,
            self.base_ref,
            self.merge_method,
            self.merge_sha,
            self.relation,
        )


_INCLUSION_COLUMNS = (
    "included_effect_id, review_id, effect_id, founder_review_id, "
    "project_key, issue_id, repository, pr_number, submitted_sha, "
    "effect_head_sha, head_ref, base_ref, merge_method, merge_sha, relation"
)


def _row_to_inclusion(row: Any) -> MergeEffectInclusion:
    return MergeEffectInclusion(
        included_effect_id=str(row["included_effect_id"]),
        review_id=str(row["review_id"]),
        effect_id=str(row["effect_id"]),
        founder_review_id=str(row["founder_review_id"]),
        project_key=str(row["project_key"]),
        issue_id=str(row["issue_id"]),
        repository=str(row["repository"]),
        pr_number=int(row["pr_number"]),
        submitted_sha=str(row["submitted_sha"]),
        effect_head_sha=str(row["effect_head_sha"]),
        head_ref=str(row["head_ref"]),
        base_ref=str(row["base_ref"]),
        merge_method=str(row["merge_method"]),
        merge_sha=str(row["merge_sha"]),
        relation=str(row["relation"]),
    )


#: INFRA-403: how long one merge attempt owns its effect row once it has
#: crossed the mutation boundary. It must outlast the merge call itself
#: (the GitHub client reads for up to 180 s) plus the minutes GitHub
#: keeps answering "merge already in progress" after a client-side
#: failure (3-5 minutes observed 2026-09-20). Until it expires the settle
#: path only READS the pull request; after it, a pull request still open
#: and unmerged at the bound head is merged again under the same
#: exact-head guard.
MERGE_OUTCOME_WAIT_SECONDS = 360.0
#: INFRA-478: the merge PUT answers GitHub documents as "refused, nothing
#: performed". 409 (the head moved) is handled on its own; 429, a
#: rate-limit 403 and every 5xx are waits.
_DEFINITIVE_MERGE_REFUSALS = frozenset({400, 401, 403, 404, 405, 422})

_REQUEST_KEYS = frozenset(
    {"repository", "number", "sha", "head_ref", "base", "merge_method"}
)


class MergeEffectJournal:
    """Durable journal for GitHub merge mutations in a dedicated table.

    Three invariants hold across retries, restarts, and concurrent
    connections: one effect id is bound forever to one complete immutable
    request; one canonical merge candidate — repository, pull request,
    exact head SHA — has at most one owning effect; and one live execution
    claim exists per effect, so at most one caller may send the mutation.
    All are enforced by the database, not by callers.
    """

    def __init__(
        self,
        database: Database,
        *,
        now: Callable[[], datetime] | None = None,
        lease_seconds: float = 300.0,
        outcome_wait_seconds: float = MERGE_OUTCOME_WAIT_SECONDS,
    ) -> None:
        if lease_seconds <= 0 or outcome_wait_seconds <= 0:
            raise ValueError("lease_seconds must be positive")
        self._database = database
        self._now = now if now is not None else lambda: datetime.now(UTC)
        self._lease_seconds = lease_seconds
        self._outcome_wait_seconds = outcome_wait_seconds

    def claim(self, effect_id: str, *, request: dict[str, Any]) -> MergeClaim:
        """Atomically take the single execution claim for one merge effect.

        Exactly one caller receives a token per lease window; a competitor
        fails closed as in flight without any GitHub call. An expired lease
        may be reclaimed once (crash/restart recovery), and a completed
        effect is returned for replay instead of a token.
        """

        if set(request) != _REQUEST_KEYS:
            raise GitHubError("merge effect request is missing binding fields")
        now = self._now()
        stamp = now.isoformat()
        expires = (now + timedelta(seconds=self._lease_seconds)).isoformat()
        token = uuid.uuid4().hex
        existing = self.get(effect_id)
        if existing is not None:
            return self._claim_existing(existing, request, token, stamp, expires)
        request_json = json.dumps(request, sort_keys=True, separators=(",", ":"))
        try:
            with self._database.transaction() as connection:
                connection.execute(
                    "INSERT INTO github_merge_effects("
                    "effect_id, repository, pr_number, head_sha, head_ref, "
                    "base_ref, merge_method, state, request_json, "
                    "response_json, claim_token, claim_expires_at, "
                    "created_at, updated_at"
                    ") VALUES (?, ?, ?, ?, ?, ?, ?, 'pending', ?, NULL, ?, ?, "
                    "?, ?)",
                    (
                        effect_id,
                        request["repository"],
                        request["number"],
                        request["sha"],
                        request["head_ref"],
                        request["base"],
                        request["merge_method"],
                        request_json,
                        token,
                        expires,
                        stamp,
                        stamp,
                    ),
                )
        except sqlite3.IntegrityError as error:
            racing = self.get(effect_id)
            if racing is None:
                raise MergeCandidateOwned(
                    "merge candidate is already owned by another effect"
                ) from error
            return self._claim_existing(racing, request, token, stamp, expires)
        return MergeClaim(effect_id, token, None)

    def _claim_existing(
        self,
        existing: MergeEffect,
        request: dict[str, Any],
        token: str,
        stamp: str,
        expires: str,
    ) -> MergeClaim:
        if existing.request != request:
            raise GitHubError(
                "effect id was already used for a different merge request"
            )
        if existing.state == "completed" and existing.response is not None:
            return MergeClaim(existing.effect_id, None, existing.response)
        # INFRA-403: a row is reclaimed once its lease expired, whether or
        # not the prior attempt crossed the mutation boundary. The caller
        # (:meth:`GitHubClient.merge`) has just read the pull request open
        # and unmerged at exactly this head, and the mutation carries that
        # head, so a repeated call can only merge the same commit once:
        # GitHub refuses a moved head and an already-merged pull request.
        with self._database.transaction() as connection:
            cursor = connection.execute(
                "UPDATE github_merge_effects SET state = 'pending', "
                "claim_token = ?, claim_expires_at = ?, updated_at = ? "
                "WHERE effect_id = ? AND state IN ('pending', 'attempted') "
                "AND (claim_token IS NULL OR claim_expires_at IS NULL "
                "OR claim_expires_at <= ?)",
                (token, expires, stamp, existing.effect_id, stamp),
            )
        if cursor.rowcount == 1:
            return MergeClaim(
                existing.effect_id,
                token,
                None,
                reclaimed=existing.state == "attempted",
            )
        refreshed = self.get(existing.effect_id)
        if (
            refreshed is not None
            and refreshed.state == "completed"
            and refreshed.response is not None
        ):
            return MergeClaim(existing.effect_id, None, refreshed.response)
        raise MergeInFlight(
            "merge mutation for this effect is already in flight",
            retry_after=None if refreshed is None else refreshed.claim_expires_at,
        )

    def mark_attempted(self, effect_id: str, *, token: str | None) -> str:
        """Mark the exact live claim at the external mutation boundary.

        INFRA-403: the attempt owns the row for
        :data:`MERGE_OUTCOME_WAIT_SECONDS` from here; until then only this
        exact token may complete or release it and every other caller
        waits. Returns the lease expiry.
        """

        now = self._now()
        expires = (now + timedelta(seconds=self._outcome_wait_seconds)).isoformat()
        with self._database.transaction() as connection:
            cursor = connection.execute(
                "UPDATE github_merge_effects SET state = 'attempted', "
                "claim_expires_at = ?, updated_at = ? "
                "WHERE effect_id = ? AND state = 'pending' "
                "AND claim_token = ?",
                (expires, now.isoformat(), effect_id, token),
            )
        if cursor.rowcount != 1:
            raise GitHubError("stale claim token cannot reach the mutation boundary")
        return expires

    def complete(
        self, effect_id: str, response: dict[str, Any], *, token: str | None
    ) -> MergeEffect:
        """Record the confirmed merge under the exact attempted token.

        Completion is valid only from the 'attempted' boundary state: a
        claim that never reached the mutation boundary, or whose token was
        superseded, cannot complete.
        """

        response_json = json.dumps(response, sort_keys=True, separators=(",", ":"))
        with self._database.transaction() as connection:
            cursor = connection.execute(
                "UPDATE github_merge_effects SET state = 'completed', "
                "response_json = ?, claim_token = NULL, "
                "claim_expires_at = NULL, updated_at = ? "
                "WHERE effect_id = ? AND state = 'attempted' "
                "AND claim_token = ?",
                (response_json, self._now().isoformat(), effect_id, token),
            )
        if cursor.rowcount != 1:
            raise GitHubError("stale claim token cannot complete the merge effect")
        completed = self.get(effect_id)
        if completed is None:
            raise GitHubError("completed merge effect disappeared")
        return completed

    def release(self, effect_id: str, *, token: str | None) -> None:
        """Reset an attempted mutation that definitively did not merge.

        Callable only with the exact attempted token and only when the
        response proved no mutation happened; the row returns to a
        reclaimable pre-send pending state. A stale token is a no-op so it
        can never disturb a newer owner.
        """

        with self._database.transaction() as connection:
            connection.execute(
                "UPDATE github_merge_effects SET state = 'pending', "
                "claim_token = NULL, claim_expires_at = NULL, updated_at = ? "
                "WHERE effect_id = ? AND state = 'attempted' "
                "AND claim_token = ?",
                (self._now().isoformat(), effect_id, token),
            )

    def complete_observed_in(
        self,
        connection: sqlite3.Connection,
        observed: MergeEffect,
        *,
        merge_sha: str,
    ) -> bool:
        """INFRA-403: complete a not-yet-completed row from an authoritative
        GitHub read, inside the CALLER's open transaction.

        The caller has just read the pull request MERGED at exactly this
        row's bound head; ``merge_sha`` is the merge commit GitHub
        reported. The only writer that completes a row without the
        attempt's own claim token. A compare-and-set on the exact row
        ``observed`` describes (state and claim token, ``IS`` so NULL
        matches only NULL): ``False`` with nothing written when a
        concurrent completion, release or reclaim won; the caller re-reads.
        """

        response = {"merged": True, "sha": merge_sha, "observed": True}
        cursor = connection.execute(
            "UPDATE github_merge_effects SET state = 'completed', "
            "response_json = ?, claim_token = NULL, claim_expires_at = NULL, "
            "updated_at = ? WHERE effect_id = ? AND state = ? "
            "AND claim_token IS ? AND state IN ('pending', 'attempted')",
            (
                json.dumps(response, sort_keys=True, separators=(",", ":")),
                self._now().isoformat(),
                observed.effect_id,
                observed.state,
                observed.claim_token,
            ),
        )
        return cursor.rowcount == 1

    def discard_unlanded_in(
        self, connection: sqlite3.Connection, observed: MergeEffect
    ) -> bool:
        """INFRA-403: delete a not-completed row whose merge was not
        observed landed and will not be retried, inside the CALLER's open
        transaction.

        The caller has just read the pull request NOT merged at this
        row's bound head, the row's lease has expired, and EITHER the pull
        request is no longer open at that head (closed, head moved, merged
        at another head, other base) -- GitHub can never merge that bound
        head any more -- OR it is still open there but the review has
        ended (``superseded`` / ``blocked``), so nothing will ever send
        the merge again. Deleting it frees the effect id and the canonical
        candidate for whatever the ordinary classification decides next.
        In the second case a merge GitHub accepted but had not finished
        can still land afterwards; ``merge-reconcile --resolve`` records
        it (``ReviewService.resolve_unknown_merge``, F3). Same
        compare-and-set as :meth:`complete_observed_in`.
        """

        cursor = connection.execute(
            "DELETE FROM github_merge_effects WHERE effect_id = ? "
            "AND state = ? AND claim_token IS ? "
            "AND state IN ('pending', 'attempted') AND response_json IS NULL",
            (observed.effect_id, observed.state, observed.claim_token),
        )
        return cursor.rowcount == 1

    def record_external(
        self,
        effect_id: str,
        *,
        request: dict[str, Any],
        response: dict[str, Any],
    ) -> MergeEffect:
        """Journal a merge that GitHub already performed externally.

        INFRA-194 reconciliation: the mutation happened outside the
        guarded path, so no claim is taken and nothing is sent — the
        completed effect is reconstructed as an auditable receipt. A
        row already completed with the same binding replays; any
        conflicting binding, live claim, or in-flight attempt refuses,
        because reconciliation must never overwrite a real mutation's
        journal.
        """

        if set(request) != _REQUEST_KEYS:
            raise GitHubError("merge effect request is missing binding fields")
        existing = self.get(effect_id)
        if existing is not None:
            return self._replay_external(existing, request)
        stamp = self._now().isoformat()
        try:
            with self._database.transaction() as connection:
                connection.execute(
                    "INSERT INTO github_merge_effects("
                    "effect_id, repository, pr_number, head_sha, head_ref, "
                    "base_ref, merge_method, state, request_json, "
                    "response_json, claim_token, claim_expires_at, "
                    "created_at, updated_at"
                    ") VALUES (?, ?, ?, ?, ?, ?, ?, 'completed', ?, ?, "
                    "NULL, NULL, ?, ?)",
                    (
                        effect_id,
                        request["repository"],
                        request["number"],
                        request["sha"],
                        request["head_ref"],
                        request["base"],
                        request["merge_method"],
                        json.dumps(request, sort_keys=True, separators=(",", ":")),
                        json.dumps(response, sort_keys=True, separators=(",", ":")),
                        stamp,
                        stamp,
                    ),
                )
        except sqlite3.IntegrityError as error:
            # A concurrent reconciliation may have recorded this exact effect
            # after our initial read. Apply the same replay rules before
            # classifying a different candidate owner.
            existing = self.get(effect_id)
            if existing is not None:
                return self._replay_external(existing, request)
            raise MergeCandidateOwned(
                "merge candidate is already owned by another effect"
            ) from error
        effect = self.get(effect_id)
        assert effect is not None
        return effect

    @staticmethod
    def _replay_external(
        existing: MergeEffect, request: dict[str, Any]
    ) -> MergeEffect:
        if existing.request != request:
            raise GitHubError("merge effect is bound to a different request")
        if existing.state == "completed":
            return existing
        raise GitHubError(
            "a live merge effect owns this candidate; external "
            "reconciliation must not overwrite it"
        )

    # -- INFRA-387: included reviews -------------------------------------

    def owner_of(
        self, repository: str, pr_number: int, head_sha: str
    ) -> MergeEffect | None:
        """The ONE effect owning the canonical merge candidate, if any.

        Resolves through the unique index ``github_merge_candidate_owner``
        (repository, pull request, exact head) -- the same identity the
        insert in :meth:`record_external` is refused on -- so a caller
        that was refused with :class:`MergeCandidateOwned` can find the
        founder's effect without guessing its id. Read-only.
        """

        row = self._database.execute(
            "SELECT effect_id FROM github_merge_effects WHERE repository = ? "
            "AND pr_number = ? AND head_sha = ?",
            (repository, int(pr_number), head_sha),
        ).fetchone()
        return None if row is None else self.get(str(row["effect_id"]))

    def inclusion(self, included_effect_id: str) -> MergeEffectInclusion | None:
        """The durable inclusion link recorded under an included review's
        own lookup key (``merge:<review_id>``), or ``None``."""

        row = self._database.execute(
            f"SELECT {_INCLUSION_COLUMNS} FROM github_merge_effect_inclusions "
            "WHERE included_effect_id = ?",
            (included_effect_id,),
        ).fetchone()
        return None if row is None else _row_to_inclusion(row)

    def inclusions_of(self, effect_id: str) -> tuple[MergeEffectInclusion, ...]:
        """Every included review linked to the effect ``effect_id`` owns."""

        rows = self._database.execute(
            f"SELECT {_INCLUSION_COLUMNS} FROM github_merge_effect_inclusions "
            "WHERE effect_id = ? ORDER BY recorded_at ASC, rowid ASC",
            (effect_id,),
        ).fetchall()
        return tuple(_row_to_inclusion(row) for row in rows)

    def resolve(self, effect_id: str) -> MergeEffect | None:
        """The merge effect a per-review key resolves to: the row itself
        when one exists, else the founder's effect an inclusion link
        (INFRA-387) names, else ``None``.

        This is what every "the merge effect for review X" read should
        ask, so an included review's replay, recovery and effect-state
        reads all converge on the founder's completed effect. Ownership
        semantics are untouched: :meth:`get` still answers only for the
        exact row, and :meth:`claim`/:meth:`record_external` never write
        through a link.
        """

        effect = self.get(effect_id)
        if effect is not None:
            return effect
        link = self.inclusion(effect_id)
        if link is None:
            return None
        return self.get(link.effect_id)

    @staticmethod
    def resolve_state_in(
        connection: sqlite3.Connection, effect_id: str
    ) -> str | None:
        """:meth:`resolve` restricted to the journal state, on the
        CALLER's own connection -- for a guard that must re-prove, inside
        its own ``BEGIN IMMEDIATE``, that no merge effect (owned OR
        linked) exists for a review before writing."""

        row = connection.execute(
            "SELECT state FROM github_merge_effects WHERE effect_id = ?",
            (effect_id,),
        ).fetchone()
        if row is not None:
            return str(row["state"])
        row = connection.execute(
            "SELECT e.state FROM github_merge_effect_inclusions i "
            "JOIN github_merge_effects e ON e.effect_id = i.effect_id "
            "WHERE i.included_effect_id = ?",
            (effect_id,),
        ).fetchone()
        return None if row is None else str(row["state"])

    def record_inclusion_in(
        self, connection: sqlite3.Connection, inclusion: MergeEffectInclusion
    ) -> bool:
        """Durably link an included review to the founder's completed
        effect, inside the CALLER's open transaction.

        Re-proves on ``connection`` -- immediately before the insert --
        that the founder row still exists, is ``completed``, binds
        exactly the request identity the inclusion names (repository,
        pull request, head sha, head ref, base, merge method) and
        completed with exactly ``inclusion.merge_sha``; and that the
        included key owns no effect of its own. Any mismatch raises
        :class:`GitHubError` with nothing written (the caller's
        transaction rolls back). A link already recorded with the
        identical identity replays as a no-op (returns ``False``); one
        recorded under the same key with a different identity refuses.
        Returns ``True`` when this call inserted the row.
        """

        if inclusion.relation != "ancestor":
            raise GitHubError(
                f"unsupported inclusion relation {inclusion.relation!r}"
            )
        if inclusion.included_effect_id == inclusion.effect_id:
            raise GitHubError("an effect cannot be included in itself")
        own = connection.execute(
            "SELECT 1 FROM github_merge_effects WHERE effect_id = ?",
            (inclusion.included_effect_id,),
        ).fetchone()
        if own is not None:
            raise GitHubError(
                "the included review owns a merge effect of its own; "
                "inclusion refused"
            )
        founder = connection.execute(
            "SELECT state, repository, pr_number, head_sha, head_ref, "
            "base_ref, merge_method, response_json "
            "FROM github_merge_effects WHERE effect_id = ?",
            (inclusion.effect_id,),
        ).fetchone()
        if founder is None:
            raise GitHubError("the founding merge effect no longer exists")
        response = (
            json.loads(founder["response_json"])
            if founder["response_json"] is not None
            else None
        )
        if (
            str(founder["state"]) != "completed"
            or response is None
            or str(response.get("sha")) != inclusion.merge_sha
            or str(founder["repository"]) != inclusion.repository
            or int(founder["pr_number"]) != int(inclusion.pr_number)
            or str(founder["head_sha"]) != inclusion.effect_head_sha
            or str(founder["head_ref"]) != inclusion.head_ref
            or str(founder["base_ref"]) != inclusion.base_ref
            or str(founder["merge_method"]) != inclusion.merge_method
        ):
            raise GitHubError(
                "the founding merge effect no longer matches the proven "
                "inclusion identity; inclusion refused"
            )
        existing = connection.execute(
            f"SELECT {_INCLUSION_COLUMNS} FROM github_merge_effect_inclusions "
            "WHERE included_effect_id = ? OR review_id = ?",
            (inclusion.included_effect_id, inclusion.review_id),
        ).fetchall()
        if existing:
            for row in existing:
                if _row_to_inclusion(row).identity() != inclusion.identity():
                    raise GitHubError(
                        "the included review is already linked to a "
                        "different merge effect identity"
                    )
            return False
        connection.execute(
            f"INSERT INTO github_merge_effect_inclusions({_INCLUSION_COLUMNS}, "
            "recorded_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (*inclusion.identity(), self._now().isoformat()),
        )
        return True

    def get(self, effect_id: str) -> MergeEffect | None:
        """Read one merge effect from the durable journal."""

        row = self._database.execute(
            "SELECT effect_id, state, request_json, response_json, "
            "claim_token, claim_expires_at "
            "FROM github_merge_effects WHERE effect_id = ?",
            (effect_id,),
        ).fetchone()
        if row is None:
            return None
        return MergeEffect(
            effect_id=str(row["effect_id"]),
            state=str(row["state"]),
            request=json.loads(row["request_json"]),
            response=(
                json.loads(row["response_json"])
                if row["response_json"] is not None
                else None
            ),
            claim_token=(
                str(row["claim_token"]) if row["claim_token"] is not None else None
            ),
            claim_expires_at=(
                str(row["claim_expires_at"])
                if row["claim_expires_at"] is not None
                else None
            ),
        )


#: Every column ``PullPublicationJournal.claim`` requires in its
#: ``request`` mapping: the complete immutable binding a fresh insert
#: persists and every later claim for the same identity is compared
#: against, exactly as ``_REQUEST_KEYS`` binds ``MergeEffectJournal``.
_PUBLICATION_REQUEST_KEYS = frozenset(
    {"head_ref", "base_ref", "head_sha", "title", "body"}
)

#: INFRA-381 P3: the ONLY two custody tables a publication row may bind
#: to, and each one's OWN lifecycle-revision column (the two tables use
#: different names for the same role -- see ``merge.CustodyTarget.
#: designation_revision``). ``record_awaiting_integration_binding`` and
#: the ``awaiting_integration_binding`` custody-revalidation in ``claim``
#: format a table name into SQL ONLY via a lookup in this dict -- never
#: from a caller-supplied string directly -- exactly as
#: ``merge.CUSTODY_AGGREGATE``/``merge.CUSTODY_REPAIR`` are the only two
#: table names ``custody_target_for_pull`` ever queries. This module
#: cannot import ``merge`` (``merge`` imports this one), so the two
#: literal table names are duplicated here rather than shared.
_CUSTODY_REVISION_COLUMNS = {
    "aggregate_pull_requests": "designation_revision",
    "ci_repair_custody": "custody_revision",
}

#: INFRA-381 correction af0d84c0 packet 3: the custody ``kind`` each
#: whitelisted table implies (``merge.CustodyTarget.kind``). The journal
#: DERIVES the persisted ``custody_kind`` from the table it was handed,
#: never from a second, possibly contradictory caller field.
_CUSTODY_KINDS = {
    "aggregate_pull_requests": "aggregate",
    "ci_repair_custody": "repair",
}

#: Every column ``_row_to_publication`` reads, shared by every SELECT
#: against ``candidate_pull_requests`` so the two never drift apart.
_PUBLICATION_COLUMNS = (
    "publication_id, project_key, repository, head_ref, head_sha, "
    "base_ref, first_event_id, state, pr_number, reason, request_json, "
    "response_json, claim_token, claim_expires_at, custody_kind, "
    "custody_table, custody_pr_number, custody_designation_revision, "
    "custody_tracked_head, custody_repository, custody_branch, custody_id"
)


@dataclass(frozen=True, slots=True)
class PullPublication:
    """One durable candidate pull-request publication journal entry.

    ``first_event_id`` is exactly what its name says: the event id that
    FIRST caused ``claim`` to insert this row (migration 0120's own
    comment on this column is stale -- it also mentions "the freshest
    re-emission", but no method in this journal ever updates the column
    once inserted; every later ``claim``/adoption for the same identity
    leaves it untouched, INFRA-381 F8). It is an audit trail back to the
    originating submission only, never re-derived from ``request_json``
    and never advanced by a later resubmission of the identical
    ``(project_key, repository, head_ref, head_sha)`` candidate.
    """

    publication_id: str
    project_key: str
    repository: str
    head_ref: str
    head_sha: str
    base_ref: str
    first_event_id: str
    state: str
    pr_number: int | None
    reason: str | None
    request: dict[str, Any]
    response: dict[str, Any] | None
    claim_token: str | None
    claim_expires_at: str | None
    # INFRA-381 P3: the exact live custody binding this row stacked
    # behind, persisted on the SAME row ``record_awaiting_integration_
    # binding`` writes the state transition on -- see the migration
    # 0120 column comments. NULL unless this row is (or was, before a
    # replay's revalidation reopened it) ``'awaiting_integration_binding'``.
    custody_kind: str | None
    custody_table: str | None
    custody_pr_number: int | None
    custody_designation_revision: int | None
    custody_tracked_head: str | None
    custody_repository: str | None
    custody_branch: str | None
    custody_id: str | None


@dataclass(frozen=True, slots=True)
class PullPublicationClaim:
    """One granted execution claim, or the durable row to reconcile.

    ``token`` is set only when this caller owns the single live
    publication attempt for the exact ``(project_key, repository,
    head_ref, head_sha)`` identity and may send the create-pull-request
    POST. ``token`` is ``None`` in three distinct adopt-don't-mutate
    cases, all disambiguated by ``publication.state``:

    * ``'published'`` or ``'awaiting_integration_binding'`` -- already
      resolved; replay this row's own outcome, send nothing.
    * ``'attempted'`` -- a prior attempt crossed the POST boundary with
      an unknown outcome; reconcile via
      :meth:`GitHubClient.discover_pull_request` using this row's own
      ``claim_token`` to call ``complete``/``release``, never a second
      blind POST.
    """

    publication: PullPublication
    token: str | None


class PullPublicationJournal:
    """Durable journal for per-candidate GitHub pull-request publication.

    Modeled on :class:`MergeEffectJournal`: one canonical publication
    candidate -- project, repository, head branch, exact head SHA -- has
    at most one owning row, forever (over table
    ``candidate_pull_requests``, migration 0120); one live execution
    claim exists per row, so at most one caller may send the create
    POST; and every write is one ``BEGIN IMMEDIATE`` transaction gated by
    the exact claim token, so a stale or competing caller's write is
    always zero-row and never disturbs the current owner.

    Unlike a merge (irreversibly ambiguous once the POST boundary is
    crossed with an unknown outcome), a lost create-pull-request response
    is always mechanically recoverable: GitHub either has the pull
    request or does not, and ``discover_pull_request`` answers that
    without side effects. So ``claim`` never raises for an ``'attempted'``
    row the way ``MergeEffectJournal`` raises :class:`MergeAmbiguous`; it
    returns the durable row (``token=None``) for the caller to reconcile.
    """

    def __init__(
        self,
        database: Database,
        *,
        now: Callable[[], datetime] | None = None,
        lease_seconds: float = 300.0,
    ) -> None:
        if lease_seconds <= 0:
            raise ValueError("lease_seconds must be positive")
        self._database = database
        self._now = now if now is not None else lambda: datetime.now(UTC)
        self._lease_seconds = lease_seconds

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
    ) -> PullPublicationClaim:
        """Atomically take the single execution claim for one candidate.

        Exactly one caller receives a token per lease window; a
        competitor with a still-live lease fails closed with
        :class:`PublicationInFlight` and writes nothing. An expired
        pre-send ``'pending'`` lease may be reclaimed once (crash/restart
        recovery). A row already ``'published'`` or
        ``'awaiting_integration_binding'`` is returned for adoption
        (``token=None``); a row ``'attempted'`` is returned the same way
        for reconciliation -- see :class:`PullPublicationClaim`.
        """

        if set(request) != _PUBLICATION_REQUEST_KEYS:
            raise GitHubError("publication request is missing binding fields")
        now = self._now()
        stamp = now.isoformat()
        expires = (now + timedelta(seconds=self._lease_seconds)).isoformat()
        token = uuid.uuid4().hex
        existing = self._get_by_identity(
            project_key, repository, head_ref, head_sha, base_ref
        )
        if existing is not None:
            return self._claim_existing(existing, token, stamp, expires)
        publication_id = uuid.uuid4().hex
        request_json = json.dumps(request, sort_keys=True, separators=(",", ":"))
        try:
            with self._database.transaction() as connection:
                connection.execute(
                    "INSERT INTO candidate_pull_requests("
                    "publication_id, project_key, repository, head_ref, "
                    "head_sha, base_ref, first_event_id, state, pr_number, "
                    "reason, claim_token, claim_expires_at, request_json, "
                    "response_json, created_at, updated_at"
                    ") VALUES (?, ?, ?, ?, ?, ?, ?, 'pending', NULL, NULL, "
                    "?, ?, ?, NULL, ?, ?)",
                    (
                        publication_id,
                        project_key,
                        repository,
                        head_ref,
                        head_sha,
                        base_ref,
                        first_event_id,
                        token,
                        expires,
                        request_json,
                        stamp,
                        stamp,
                    ),
                )
        except sqlite3.IntegrityError as error:
            racing = self._get_by_identity(
                project_key, repository, head_ref, head_sha, base_ref
            )
            if racing is None:
                raise GitHubError(
                    "publication candidate is already owned by another row"
                ) from error
            return self._claim_existing(racing, token, stamp, expires)
        created = self.get(publication_id)
        assert created is not None
        return PullPublicationClaim(created, token)

    def _claim_existing(
        self,
        existing: PullPublication,
        token: str,
        stamp: str,
        expires: str,
    ) -> PullPublicationClaim:
        # INFRA-381 P5 correction: identity is now (project_key,
        # repository, head_ref, head_sha, base_ref) in full -- ``existing``
        # is already an exact match on every one of those five columns by
        # construction of the ``_get_by_identity`` lookup that found it,
        # so there is no remaining identity field left to compare here.
        # ``title``/``body`` are NEVER compared (INFRA-381 F1): every
        # resubmission mints a fresh event id (``publication_content``),
        # which changes the body on every single call, so comparing it
        # would make a transient failure followed by an ordinary retry
        # raise forever. The first-insert ``request_json`` (title/body
        # included) is retained verbatim as an audit trail and never
        # overwritten here.
        if existing.state == "awaiting_integration_binding":
            # INFRA-381 P3: revalidate the persisted custody binding
            # against the LIVE custody row before ever adopting this row
            # as terminal success -- a replay/restart is exactly when a
            # release/re-designation/finalization/abandonment/replacement
            # that happened since must be discovered, not silently
            # trusted.
            if self._custody_binding_is_live(existing):
                return PullPublicationClaim(existing, None)
            reopened = self._reopen_stale_awaiting(existing, token, stamp, expires)
            if reopened is not None:
                return reopened
            # Another caller already reopened (or is reopening) this
            # exact row; re-read and recurse once against its current
            # state -- either a fresh pending claim to compete for, or
            # (if the racer's own claim already completed something
            # else) a fresh terminal state.
            refreshed = self.get(existing.publication_id)
            assert refreshed is not None
            if refreshed.publication_id == existing.publication_id and (
                refreshed.state == "awaiting_integration_binding"
                and refreshed.custody_table == existing.custody_table
                and refreshed.custody_pr_number == existing.custody_pr_number
                and refreshed.custody_designation_revision
                == existing.custody_designation_revision
                and refreshed.custody_id == existing.custody_id
            ):
                # Nobody actually moved it (a transient false negative,
                # e.g. a read inside a losing transaction); treat as live.
                return PullPublicationClaim(refreshed, None)
            return self._claim_existing(refreshed, token, stamp, expires)
        resolved = self._adopt_or_reconcile(existing, stamp)
        if resolved is not None:
            return resolved
        # Only a pre-send 'pending' claim may be reclaimed, and only
        # after its lease expired; a claim that crossed the POST boundary
        # is 'attempted' and handled (without mutation) above.
        with self._database.transaction() as connection:
            cursor = connection.execute(
                "UPDATE candidate_pull_requests SET claim_token = ?, "
                "claim_expires_at = ?, updated_at = ? "
                "WHERE publication_id = ? AND state = 'pending' "
                "AND (claim_token IS NULL OR claim_expires_at IS NULL "
                "OR claim_expires_at <= ?)",
                (token, expires, stamp, existing.publication_id, stamp),
            )
        if cursor.rowcount == 1:
            refreshed = self.get(existing.publication_id)
            assert refreshed is not None
            return PullPublicationClaim(refreshed, token)
        refreshed = self.get(existing.publication_id)
        assert refreshed is not None
        if refreshed.state == "awaiting_integration_binding":
            # A competing claim resolved this row to a stack membership
            # between our own lookup and this reclaim attempt -- run it
            # back through the same custody-revalidated path above rather
            # than adopting it unconditionally.
            return self._claim_existing(refreshed, token, stamp, expires)
        resolved = self._adopt_or_reconcile(refreshed, stamp)
        if resolved is not None:
            return resolved
        raise PublicationInFlight(
            "publication claim for this candidate is already in flight"
        )

    def _adopt_or_reconcile(
        self, row: PullPublication, stamp: str
    ) -> PullPublicationClaim | None:
        """A terminal or attempted row to hand back for adoption/
        reconciliation (``token=None``), or ``None`` when ``row`` is
        still a live, reclaimable ``'pending'`` claim.

        INFRA-381 F2(a): an ``'attempted'`` row is handed back for
        reconciliation ONLY once its own lease has actually expired
        (``claim_expires_at <= stamp``) -- ``mark_attempted`` refreshes
        that lease to a fresh window, so a concurrent caller can never
        reconcile (discover/complete/release) a row whose original
        attempt might still be in flight; it raises
        :class:`PublicationInFlight` instead (via the caller returning
        ``None`` here and falling through), exactly like a live
        ``'pending'`` claim. Only once the lease is genuinely expired --
        a crashed or replaced process, never a merely slow one within
        its own lease window -- does discovery become the safe,
        mechanically resolvable next step.
        """

        if row.state == "attempted":
            if row.claim_expires_at is not None and row.claim_expires_at > stamp:
                return None
            return PullPublicationClaim(row, None)
        if row.state in ("published", "refused"):
            return PullPublicationClaim(row, None)
        # 'awaiting_integration_binding' is handled by the caller
        # (``_claim_existing``) with custody revalidation -- see
        # :meth:`_custody_binding_is_live`/:meth:`_reopen_stale_awaiting`
        # -- never adopted unconditionally here.
        return None

    def _custody_binding_is_live(self, row: PullPublication) -> bool:
        """Is the exact custody binding this ``awaiting_integration_binding``
        row persisted still the live ``'accepting'`` designation, at the
        exact revision it was proven live under?

        INFRA-381 P3: read-only, best-effort as-of-now proof -- the
        AUTHORITATIVE compare-and-set that can never race lives in
        :meth:`_reopen_stale_awaiting` (a losing reopen attempt simply
        fails closed and is retried), so a stale positive read here costs
        nothing but an extra round trip.

        INFRA-381 correction af0d84c0 packet 3: the proof is against the
        EXACT persisted attempt -- kind (derived from the table), table,
        project, repository, pull request, branch, lifecycle revision
        and, for a repair binding, the persisted ``custody_id`` -- never
        the lifecycle revision alone. An abandon-and-rebegin of repair
        custody on the same pull request mints a fresh ``custody_id`` and
        restarts ``custody_revision`` at 1, so a revision-only lookup
        would silently adopt attempt B for a binding proven under attempt
        A (an ABA hole); comparing the persisted ``custody_id`` closes
        it. The custody row's tracked head is deliberately NOT part of
        this proof: heads advance within one designation/custody attempt
        by design (each cumulative stack publication), and a stack-member
        binding is to the attempt, not to one head of it.
        """

        if row.custody_table is None or row.custody_pr_number is None:
            return False
        revision_column = _CUSTODY_REVISION_COLUMNS.get(row.custody_table)
        if revision_column is None:
            return False
        if row.custody_kind != _CUSTODY_KINDS[row.custody_table]:
            return False
        if row.custody_table == "ci_repair_custody":
            if row.custody_id is None:
                return False
            custody_id_clause = "AND custody_id = ? "
            custody_id_binding: tuple[str, ...] = (row.custody_id,)
        else:
            if row.custody_id is not None:
                return False
            custody_id_clause = ""
            custody_id_binding = ()
        found = self._database.execute(
            f"SELECT 1 FROM {row.custody_table} WHERE project_key = ? AND "
            f"repository = ? AND pr_number = ? AND branch = ? "
            f"AND {revision_column} = ? {custody_id_clause}"
            "AND state = 'accepting'",
            (
                row.project_key,
                row.custody_repository,
                row.custody_pr_number,
                row.custody_branch,
                row.custody_designation_revision,
                *custody_id_binding,
            ),
        ).fetchone()
        return found is not None

    def _reopen_stale_awaiting(
        self, row: PullPublication, token: str, stamp: str, expires: str
    ) -> PullPublicationClaim | None:
        """Atomically reopen a stale ``awaiting_integration_binding`` row
        back to a fresh, live ``'pending'`` claim.

        Gated on the row's OWN persisted exact custody binding -- table,
        pull request, ``custody_designation_revision`` and ``custody_id``
        -- still being exactly what it was when this caller observed it
        as stale (never a bare ``publication_id`` match): two callers
        racing to reopen the SAME stale row can never both win, and a
        caller that lost this compare-and-set gets ``None`` back (a
        competing reopen, or a fresh transition, already moved the row)
        rather than a false claim. Every custody column is cleared -- the
        row is exactly a fresh, undecided candidate again, and the next
        ``ensure`` call redoes the whole decision (discovery, mode
        detection, create) from scratch.
        """

        with self._database.transaction() as connection:
            cursor = connection.execute(
                "UPDATE candidate_pull_requests SET state = 'pending', "
                "reason = 'custody_binding_no_longer_live', "
                "custody_kind = NULL, custody_table = NULL, "
                "custody_pr_number = NULL, custody_designation_revision = NULL, "
                "custody_tracked_head = NULL, custody_repository = NULL, "
                "custody_branch = NULL, custody_id = NULL, "
                "claim_token = ?, claim_expires_at = ?, updated_at = ? "
                "WHERE publication_id = ? "
                "AND state = 'awaiting_integration_binding' "
                "AND custody_table IS ? AND custody_pr_number IS ? "
                "AND custody_designation_revision IS ? AND custody_id IS ?",
                (
                    token,
                    expires,
                    stamp,
                    row.publication_id,
                    row.custody_table,
                    row.custody_pr_number,
                    row.custody_designation_revision,
                    row.custody_id,
                ),
            )
        if cursor.rowcount != 1:
            return None
        refreshed = self.get(row.publication_id)
        assert refreshed is not None
        return PullPublicationClaim(refreshed, token)

    def mark_attempted(self, publication_id: str, *, token: str | None) -> None:
        """Fence the exact live claim at the external POST boundary.

        From this durable transition on, no lease expiry can grant
        another execution claim to this row; only this exact token may
        complete or release it. INFRA-381 F2(a): ``claim_expires_at`` is
        refreshed to a fresh full lease window here, so a concurrent
        ``claim()`` for the same identity can never treat a row whose
        attempt might still be genuinely in flight as reconcilable --
        see :meth:`_adopt_or_reconcile`.
        """

        now = self._now()
        expires = (now + timedelta(seconds=self._lease_seconds)).isoformat()
        with self._database.transaction() as connection:
            cursor = connection.execute(
                "UPDATE candidate_pull_requests SET state = 'attempted', "
                "claim_expires_at = ?, updated_at = ? "
                "WHERE publication_id = ? AND state = 'pending' "
                "AND claim_token = ?",
                (expires, now.isoformat(), publication_id, token),
            )
        if cursor.rowcount != 1:
            raise GitHubError("stale claim token cannot reach the POST boundary")

    def complete(
        self,
        publication_id: str,
        *,
        token: str | None,
        pr_number: int,
        response: dict[str, Any],
    ) -> PullPublication:
        """Record the confirmed pull request under the exact attempted token.

        Valid only from the ``'attempted'`` boundary state: a claim that
        never reached the POST boundary, or whose token was superseded,
        cannot complete. The token is the row's own durable
        ``claim_token`` -- unchanged since ``mark_attempted`` -- so a
        caller reconciling a lost response via
        :meth:`GitHubClient.discover_pull_request` may read it back from
        :meth:`get` and complete with it, without ever having held it in
        memory itself.

        INFRA-381 F7: appends one ``candidate.pull_request_published``
        journal event on the SAME connection/transaction as the state
        write, so the event and the durable row are always consistent.
        """

        response_json = json.dumps(response, sort_keys=True, separators=(",", ":"))
        stamp = self._now().isoformat()
        with self._database.transaction() as connection:
            identity = connection.execute(
                "SELECT project_key, repository, head_sha "
                "FROM candidate_pull_requests WHERE publication_id = ?",
                (publication_id,),
            ).fetchone()
            cursor = connection.execute(
                "UPDATE candidate_pull_requests SET state = 'published', "
                "pr_number = ?, response_json = ?, reason = NULL, "
                "claim_token = NULL, claim_expires_at = NULL, updated_at = ? "
                "WHERE publication_id = ? AND state = 'attempted' "
                "AND claim_token = ?",
                (pr_number, response_json, stamp, publication_id, token),
            )
            if cursor.rowcount != 1:
                raise GitHubError("stale claim token cannot complete the publication")
            assert identity is not None
            connection.execute(
                "INSERT INTO events(event_id, occurred_at, event_type, "
                "aggregate_type, aggregate_id, correlation_id, actor, "
                "payload_json) VALUES (?, ?, ?, ?, ?, NULL, ?, ?)",
                (
                    uuid.uuid4().hex,
                    stamp,
                    "candidate.pull_request_published",
                    "candidate_pull_request",
                    publication_id,
                    "orchestrator",
                    json.dumps(
                        {
                            "project_key": str(identity["project_key"]),
                            "repository": str(identity["repository"]),
                            "head_sha": str(identity["head_sha"]),
                            "pr_number": pr_number,
                            "publication_id": publication_id,
                            # INFRA-404: True when the pull request was
                            # ADOPTED (somebody else opened it), never
                            # created by the publication owner.
                            "adopted": bool(response.get("adopted")),
                        },
                        sort_keys=True,
                    ),
                ),
            )
        completed = self.get(publication_id)
        assert completed is not None
        return completed

    def refuse(
        self,
        publication_id: str,
        *,
        token: str | None,
        reason: str,
        response: dict[str, Any] | None = None,
    ) -> PullPublication:
        """Permanently refuse an attempted publication for a discovery-
        proven reason (INFRA-381 F4): the exact pull request GitHub
        reports for this identity can never satisfy it (a base
        mismatch, a closed/merged match, or a created response whose
        identity does not match the request). Callable only with the
        exact attempted token; a stale token raises exactly like
        :meth:`complete`, so a stale caller can never mark someone
        else's live row refused.

        Terminal and NEVER retried automatically: ``pr_number`` stays
        NULL, the concrete ``reason`` is recorded, and a later ``claim``
        for this exact identity adopts this row (:meth:`get`/
        :meth:`get_by_identity` report ``state == "refused"``) without
        any further GitHub call or write. A genuinely different head
        SHA (a fresh submission) is a new row and is entirely
        unaffected -- this is never a stuck candidate, only a
        permanently dead one. Unlike ``release``, this is NOT the
        retryable case: ``pull_request_head_mismatch`` (list-derived,
        possibly transient) stays on ``release`` -- see
        ``pull_request_publication.py``.

        Appends one ``candidate.publication_refused`` journal event on
        the same connection as the state write (INFRA-381 F7).

        INFRA-566: ``response`` is the pull request the refused create
        DID open (``{"number": ...}``, head and base), written to
        ``response_json`` in this same transaction as the refusal. The
        row stays ``'refused'`` with ``pr_number`` NULL, but
        ``pull_request_ownership`` reads ``response_json.number``, so
        that pull request stays Harness-owned and a later candidate on
        the same branch adopts it instead of waiting on it as foreign.
        """

        response_json = (
            None
            if response is None
            else json.dumps(response, sort_keys=True, separators=(",", ":"))
        )
        stamp = self._now().isoformat()
        with self._database.transaction() as connection:
            identity = connection.execute(
                "SELECT project_key, repository, head_sha "
                "FROM candidate_pull_requests WHERE publication_id = ?",
                (publication_id,),
            ).fetchone()
            cursor = connection.execute(
                "UPDATE candidate_pull_requests SET state = 'refused', "
                "reason = ?, claim_token = NULL, claim_expires_at = NULL, "
                "response_json = COALESCE(?, response_json), updated_at = ? "
                "WHERE publication_id = ? AND state = 'attempted' "
                "AND claim_token = ?",
                (reason, response_json, stamp, publication_id, token),
            )
            if cursor.rowcount != 1:
                raise GitHubError("stale claim token cannot refuse the publication")
            assert identity is not None
            self._append_refused_event(
                connection,
                publication_id=publication_id,
                project_key=str(identity["project_key"]),
                repository=str(identity["repository"]),
                head_sha=str(identity["head_sha"]),
                reason=reason,
                stamp=stamp,
            )
        refused = self.get(publication_id)
        assert refused is not None
        return refused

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
    ) -> PullPublication:
        """Durably refuse a previously ``'published'`` row whose own pull
        request a later replay's discovery proved no longer satisfies
        this candidate (INFRA-381 correction af0d84c0 packet 2: closed
        unmerged, re-targeted to the wrong base, or now a foreign fork at
        the exact head).

        A published row holds no claim token (``complete`` cleared it),
        so this is an EXACT-ROW compare-and-set instead: the row must
        still be ``'published'`` under exactly the identity the caller
        replayed -- project, repository, head branch, head SHA, base and
        the recorded pull-request number -- or nothing is written and
        :class:`GitHubError` is raised (the caller reports
        ``publication_claim_lost``: a competing exact-row transition, or
        a concurrent replay's own refusal, already moved the row, and
        the next delivery re-reads whatever it left). Two replays racing
        the identical refusal on two connections therefore produce
        exactly one refusal and exactly one
        ``candidate.publication_refused`` event -- appended here on the
        SAME connection/transaction as the state write, exactly like
        :meth:`refuse`. ``pr_number`` is cleared (only a ``'published'``
        row ever carries one); ``response_json`` keeps the original
        publication as the audit trail of which pull request was
        refused. Terminal exactly like :meth:`refuse`: a later claim
        adopts the ``'refused'`` row without any GitHub call or write.
        """

        stamp = self._now().isoformat()
        with self._database.transaction() as connection:
            cursor = connection.execute(
                "UPDATE candidate_pull_requests SET state = 'refused', "
                "reason = ?, pr_number = NULL, updated_at = ? "
                "WHERE publication_id = ? AND state = 'published' "
                "AND project_key = ? AND repository = ? AND head_ref = ? "
                "AND head_sha = ? AND base_ref = ? AND pr_number = ?",
                (
                    reason,
                    stamp,
                    publication_id,
                    project_key,
                    repository,
                    head_ref,
                    head_sha,
                    base_ref,
                    pr_number,
                ),
            )
            if cursor.rowcount != 1:
                raise GitHubError(
                    "published row changed under replay: a competing "
                    "transition already moved it"
                )
            self._append_refused_event(
                connection,
                publication_id=publication_id,
                project_key=project_key,
                repository=repository,
                head_sha=head_sha,
                reason=reason,
                stamp=stamp,
            )
        refused = self.get(publication_id)
        assert refused is not None
        return refused

    @staticmethod
    def _append_refused_event(
        connection: Any,
        *,
        publication_id: str,
        project_key: str,
        repository: str,
        head_sha: str,
        reason: str,
        stamp: str,
    ) -> None:
        """The ONE ``candidate.publication_refused`` event shape both
        :meth:`refuse` and :meth:`refuse_published` append, on the
        caller's own open transaction."""

        connection.execute(
            "INSERT INTO events(event_id, occurred_at, event_type, "
            "aggregate_type, aggregate_id, correlation_id, actor, "
            "payload_json) VALUES (?, ?, ?, ?, ?, NULL, ?, ?)",
            (
                uuid.uuid4().hex,
                stamp,
                "candidate.publication_refused",
                "candidate_pull_request",
                publication_id,
                "orchestrator",
                json.dumps(
                    {
                        "project_key": project_key,
                        "repository": repository,
                        "head_sha": head_sha,
                        "reason": reason,
                        "publication_id": publication_id,
                    },
                    sort_keys=True,
                ),
            ),
        )

    def release(
        self, publication_id: str, *, token: str | None, reason: str
    ) -> None:
        """Reset an attempted publication that definitively did not post.

        Callable only with the exact attempted token; a stale token
        raises exactly like ``complete``/``refuse``/
        ``record_awaiting_integration_binding`` (INFRA-381 P4 correction
        -- the rowcount was previously ignored, so a stale reconciler
        could report a release it did not actually win). The row returns
        to a reclaimable pre-send ``'pending'`` state with the concrete
        ``reason`` recorded -- a retryable publication error, never a
        false completed submission.
        """

        with self._database.transaction() as connection:
            cursor = connection.execute(
                "UPDATE candidate_pull_requests SET state = 'pending', "
                "reason = ?, claim_token = NULL, claim_expires_at = NULL, "
                "updated_at = ? "
                "WHERE publication_id = ? AND state = 'attempted' "
                "AND claim_token = ?",
                (reason, self._now().isoformat(), publication_id, token),
            )
        if cursor.rowcount != 1:
            raise GitHubError("stale claim token cannot release the publication")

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
    ) -> PullPublication:
        """Record that this candidate needs no pull request of its own.

        Callable from ``'pending'`` with the exact live claim token --
        the mode-detection case (INFRA-372/375) where the candidate is a
        stack member of the sole open aggregate/repair-custody pull
        request. Terminal for this row: ``pr_number`` stays NULL and the
        claim is released, exactly as ``complete`` releases it, but with
        no pull request recorded.

        INFRA-381 correction af0d84c0 packet 3: the binding is authorized
        by the EXACT accepting custody attempt the caller's resolver
        observed, all compared inside this SAME ``BEGIN IMMEDIATE``
        transaction as the publication-row compare-and-set, in this
        order:

        1. Token ownership first: the row must be ``'pending'`` under
           exactly ``token``, else :class:`GitHubError` (the caller
           reports ``publication_claim_lost``) with zero writes -- a
           stale-token loser is never told a custody story instead.
        2. The custody attempt: ``custody_kind`` is DERIVED from the
           whitelisted ``custody_table`` (never a second caller field
           that could contradict it); a repair binding must carry the
           observed ``custody_id`` and an aggregate one must not; the
           live row is then matched on project, repository, pull
           request, branch, tracked head, lifecycle revision
           (``designation_revision``/``custody_revision``), ``custody_id``
           (repair) and ``state = 'accepting'``. Anything else --
           released, re-designated, finalized, abandoned, REPLACED by a
           fresh attempt at the same pull request and numeric revision
           (the abandon-and-rebegin ABA), or its head advanced since the
           observation -- raises :class:`PublicationCustodyStale` with
           zero writes: the caller re-observes on its next delivery
           rather than binding a stale observation to a row it never
           saw.
        3. The state write, gated on the same token, persisting exactly
           the proven identity (never whatever else currently occupies
           the lookup).

        A later replay's revalidation (:meth:`claim` via
        :meth:`_custody_binding_is_live`) re-proves the persisted attempt
        by its lifecycle identity -- table, pull request, branch,
        revision and ``custody_id`` -- so an attempt replaced since the
        binding reopens the row to redecide instead of adopting the
        replacement.
        """

        revision_column = _CUSTODY_REVISION_COLUMNS.get(custody_table)
        if revision_column is None:
            raise GitHubError(f"unknown custody table {custody_table!r}")
        custody_kind = _CUSTODY_KINDS[custody_table]
        if custody_table == "ci_repair_custody":
            if custody_id is None:
                raise GitHubError("a repair custody binding requires its custody_id")
            custody_id_clause = "AND custody_id = ? "
            custody_id_binding: tuple[str, ...] = (custody_id,)
        else:
            if custody_id is not None:
                raise GitHubError("an aggregate custody binding carries no custody_id")
            custody_id_clause = ""
            custody_id_binding = ()
        stamp = self._now().isoformat()
        with self._database.transaction() as connection:
            owned = connection.execute(
                "SELECT project_key, state, claim_token "
                "FROM candidate_pull_requests WHERE publication_id = ?",
                (publication_id,),
            ).fetchone()
            if owned is None:
                raise GitHubError("unknown publication id")
            if owned["state"] != "pending" or owned["claim_token"] != token:
                raise GitHubError(
                    "stale claim token cannot record awaiting-integration-binding"
                )
            custody_row = connection.execute(
                f"SELECT 1 FROM {custody_table} WHERE project_key = ? AND "
                f"repository = ? AND pr_number = ? AND branch = ? "
                f"AND head_sha = ? AND {revision_column} = ? "
                f"{custody_id_clause}AND state = 'accepting'",
                (
                    str(owned["project_key"]),
                    custody_repository,
                    custody_pr_number,
                    custody_branch,
                    custody_head_sha,
                    custody_designation_revision,
                    *custody_id_binding,
                ),
            ).fetchone()
            if custody_row is None:
                raise PublicationCustodyStale(
                    "custody binding is no longer the live accepting "
                    "designation"
                )
            cursor = connection.execute(
                "UPDATE candidate_pull_requests SET "
                "state = 'awaiting_integration_binding', reason = ?, "
                "custody_kind = ?, custody_table = ?, custody_pr_number = ?, "
                "custody_designation_revision = ?, custody_tracked_head = ?, "
                "custody_repository = ?, custody_branch = ?, custody_id = ?, "
                "claim_token = NULL, claim_expires_at = NULL, updated_at = ? "
                "WHERE publication_id = ? AND state = 'pending' "
                "AND claim_token = ?",
                (
                    reason,
                    custody_kind,
                    custody_table,
                    custody_pr_number,
                    custody_designation_revision,
                    custody_head_sha,
                    custody_repository,
                    custody_branch,
                    custody_id,
                    stamp,
                    publication_id,
                    token,
                ),
            )
            if cursor.rowcount != 1:
                raise GitHubError(
                    "stale claim token cannot record awaiting-integration-binding"
                )
        recorded = self.get(publication_id)
        assert recorded is not None
        return recorded

    def get(self, publication_id: str) -> PullPublication | None:
        """Read one publication row from the durable journal."""

        row = self._database.execute(
            f"SELECT {_PUBLICATION_COLUMNS} "
            "FROM candidate_pull_requests WHERE publication_id = ?",
            (publication_id,),
        ).fetchone()
        if row is None:
            return None
        return self._row_to_publication(row)

    def get_by_identity(
        self,
        project_key: str,
        repository: str,
        head_ref: str,
        head_sha: str,
        base_ref: str,
    ) -> PullPublication | None:
        """Read one publication row by its exact candidate identity, with
        no claim and no write -- for status reporting (e.g. the CLI's
        ``candidate submit`` payload, INFRA-381) that must never mutate
        the journal.

        INFRA-381 P5 correction: identity is
        ``(project_key, repository, head_ref, head_sha, base_ref)`` in
        full -- the same exact head proposed at two different bases is
        two distinct, unambiguous rows, never one anonymous row that can
        only ever report the first base's own outcome.
        """

        return self._get_by_identity(
            project_key, repository, head_ref, head_sha, base_ref
        )

    def _get_by_identity(
        self,
        project_key: str,
        repository: str,
        head_ref: str,
        head_sha: str,
        base_ref: str,
    ) -> PullPublication | None:
        rows = self._database.execute(
            f"SELECT {_PUBLICATION_COLUMNS} "
            "FROM candidate_pull_requests WHERE project_key = ? "
            "AND repository = ? AND head_ref = ? AND head_sha = ? "
            "AND base_ref = ?",
            (project_key, repository, head_ref, head_sha, base_ref),
        ).fetchall()
        if not rows:
            return None
        if len(rows) > 1:
            # INFRA-381 P5: the unique key IS this exact five-column
            # tuple, so more than one match can only mean a durable
            # invariant violation -- fail closed rather than silently
            # picking the first row (which is what let a same-head,
            # different-base submission loop as an anonymous 'pending'
            # candidate before this correction).
            raise GitHubError(
                "publication identity is ambiguous: more than one row "
                "matches the exact (project_key, repository, head_ref, "
                "head_sha, base_ref) identity"
            )
        return self._row_to_publication(rows[0])

    @staticmethod
    def _row_to_publication(row: sqlite3.Row) -> PullPublication:
        return PullPublication(
            publication_id=str(row["publication_id"]),
            project_key=str(row["project_key"]),
            repository=str(row["repository"]),
            head_ref=str(row["head_ref"]),
            head_sha=str(row["head_sha"]),
            base_ref=str(row["base_ref"]),
            first_event_id=str(row["first_event_id"]),
            state=str(row["state"]),
            pr_number=(
                int(row["pr_number"]) if row["pr_number"] is not None else None
            ),
            reason=(str(row["reason"]) if row["reason"] is not None else None),
            request=json.loads(row["request_json"]),
            response=(
                json.loads(row["response_json"])
                if row["response_json"] is not None
                else None
            ),
            claim_token=(
                str(row["claim_token"]) if row["claim_token"] is not None else None
            ),
            claim_expires_at=(
                str(row["claim_expires_at"])
                if row["claim_expires_at"] is not None
                else None
            ),
            custody_kind=(
                str(row["custody_kind"]) if row["custody_kind"] is not None else None
            ),
            custody_table=(
                str(row["custody_table"])
                if row["custody_table"] is not None
                else None
            ),
            custody_pr_number=(
                int(row["custody_pr_number"])
                if row["custody_pr_number"] is not None
                else None
            ),
            custody_designation_revision=(
                int(row["custody_designation_revision"])
                if row["custody_designation_revision"] is not None
                else None
            ),
            custody_tracked_head=(
                str(row["custody_tracked_head"])
                if row["custody_tracked_head"] is not None
                else None
            ),
            custody_repository=(
                str(row["custody_repository"])
                if row["custody_repository"] is not None
                else None
            ),
            custody_branch=(
                str(row["custody_branch"])
                if row["custody_branch"] is not None
                else None
            ),
            custody_id=(
                str(row["custody_id"]) if row["custody_id"] is not None else None
            ),
        )


class GitHubClient:
    """Read pull requests and merge exactly one expected head, fail closed."""

    def __init__(
        self,
        *,
        transport: GitHubTransport,
        journal: MergeEffectJournal,
        merge_transport: GitHubTransport | None = None,
    ) -> None:
        self._transport = transport
        self._journal = journal
        # INFRA-403: :meth:`merge`'s own pull-request read and its merge
        # mutation go through this transport (the ``gh`` CLI adapter in
        # production); every other call stays on ``transport``.
        self._merge_transport = merge_transport or transport

    @property
    def merge_transport_name(self) -> str:
        """INFRA-403 (I3): which transport performs the merge, so every
        wait message and every ``merge_effect`` event says which path a
        merge took. ``httpx`` unless the adapter names itself."""

        return str(getattr(self._merge_transport, "merge_transport_name", "httpx"))

    def get_pull_request(self, repository: str, number: int) -> PullRequest:
        """Read one pull request and validate its full identity."""

        return self._read_pull(self._transport, repository, number)

    @staticmethod
    def _read_pull(
        transport: GitHubTransport, repository: str, number: int
    ) -> PullRequest:
        _require_repository(repository)
        _require_number(number)
        response = transport.request("GET", f"/repos/{repository}/pulls/{number}")
        if response.status == 401 or (
            response.status == 403
            and not _RATE_LIMITED.search(_response_message_text(response.payload))
        ):
            # INFRA-403 (I2): who we are, not what the pull request is.
            raise GitHubAuthFailure(
                f"GitHub refused the pull-request read with status "
                f"{response.status}{_response_message(response.payload)}: the "
                "GitHub credential this runtime uses cannot read "
                f"{repository}#{number}"
            )
        if response.status == 404:
            # Correction fc050768 (packet 3): the status GitHub actually
            # sends for THIS repository when a token loses access to it.
            raise GitHubPullRequestMissing(
                f"GitHub answered the pull-request read with status 404"
                f"{_response_message(response.payload)}: either the GitHub "
                f"credential this runtime uses lost access to {repository} "
                "(GitHub answers 404, not 403, for a private repository a "
                f"token cannot see) or {repository}#{number} no longer "
                "exists. One read cannot tell those apart, and no retry "
                "clears either"
            )
        if response.status != 200:
            raise GitHubError(
                f"GitHub pull-request read returned status {response.status}"
            )
        pull = _parse_pull_request(repository, response.payload)
        if pull.number != number:
            raise GitHubError(
                "stale GitHub response: payload is for a different pull request"
            )
        return pull

    def close_pull_request(
        self,
        repository: str,
        number: int,
        *,
        comment: str,
        expected_head_sha: str | None = None,
    ) -> str:
        """Close one pull request, saying why first. Idempotent.

        INFRA-443. The outcome is one of:

        ``closed``
            This call moved the pull request from open to closed.
        ``already_closed``
            GitHub already had it closed -- SUCCESS, not an error, so a
            retry after a lost response converges instead of failing.
        ``closed_without_comment``
            The explanation could not be posted -- a token that may
            close but not comment, or a locked conversation -- so the
            pull request was closed anyway and the caller records that
            the comment is missing. Holding the one publication slot
            open for ever because a courtesy comment was refused is the
            worse failure.
        ``head_moved``
            ``expected_head_sha`` was given and the live head is a
            different commit, so this pull request is no longer the
            caller's candidate. NOTHING is written: no comment, no
            PATCH. The head is read from GitHub, never echoed from the
            caller, so this is the transport's own fence against closing
            a pull request that has been rebound to newer work.

        The state is read from GitHub first, so a replay of a COMPLETED
        close neither re-comments nor re-patches. One replay does
        re-comment (INFRA-443 correction DOC-UNTRUE d-4, formerly m5):
        a crash or transport failure in the one-call window between the
        accepted comment POST and the PATCH leaves the pull request open,
        so the retry posts the comment again. That duplicate is real and
        cosmetic; removing it would need either a write inside the
        mutation boundary or a ``GET /issues/{n}/comments`` round-trip to
        ask whether the last comment is ours.

        This is a bare transport primitive, like
        :meth:`create_pull_request`: it journals nothing. The caller owns
        the durable marker that makes the close exactly-once and the
        retry that follows a failure. Nothing here deletes a branch,
        merges anything, or touches any other pull request.

        Every non-success response and every transport failure is a
        sanitized :class:`GitHubError`; the caller leaves its durable
        intent unmarked and a later pass re-drives the identical call.
        """

        _require_repository(repository)
        _require_number(number)
        pull = self.get_pull_request(repository, number)
        if pull.state != "open":
            return "already_closed"
        if expected_head_sha is not None and pull.head_sha != expected_head_sha:
            return "head_moved"
        # INFRA-443 correction (TOO-DEFENSIVE t1): the comment is a
        # courtesy, the close is the effect the queue needs. A refused
        # comment is recorded and the close proceeds, rather than
        # wedging the one publication slot for ever on a repository
        # whose token may close but not comment.
        commented = True
        try:
            response = self._transport.request(
                "POST",
                f"/repos/{repository}/issues/{number}/comments",
                body={"body": hygiene(comment)},
            )
            commented = response.status in (200, 201)
        except (GitHubError, httpx.HTTPError):
            # INFRA-443 correction (TOO-DEFENSIVE t-1): ONLY a GitHub
            # refusal or a transport failure degrades to "the pull
            # request carries no reason". A bare ``except Exception``
            # also swallowed a TypeError or an AttributeError in
            # Harness's OWN request construction, so a real defect in
            # the comment path would have shipped silently as
            # ``closed_without_comment`` for ever. Anything else raises.
            commented = False
        try:
            response = self._transport.request(
                "PATCH",
                f"/repos/{repository}/pulls/{number}",
                body={"state": "closed"},
            )
        except Exception as error:
            raise GitHubError(
                f"GitHub pull-request close failed: {sanitize_text(str(error))}"
            ) from error
        if response.status != 200:
            raise GitHubError(
                f"GitHub pull-request close returned status {response.status}"
            )
        return "closed" if commented else "closed_without_comment"

    def list_open_pulls(
        self, repository: str, *, base: str
    ) -> tuple[PullRequestSummary, ...]:
        """List every open pull request targeting one integration branch.

        Returns strict summaries only; the list schema carries no merge
        decision fields, so callers must re-read any relevant pull request
        through :meth:`get_pull_request` before acting on it.
        """

        _require_repository(repository)
        _require_ref(base, "base branch")
        response = self._transport.request(
            "GET",
            f"/repos/{repository}/pulls",
            query={"state": "open", "base": base, "per_page": "100"},
        )
        if response.status != 200:
            raise GitHubError(
                f"GitHub pull-request list returned status {response.status}"
            )
        if not isinstance(response.payload, list):
            raise GitHubError("GitHub pull-request list is not an array")
        summaries = tuple(
            _parse_pull_summary(repository, entry) for entry in response.payload
        )
        for summary in summaries:
            if summary.base_ref != base or summary.state != "open":
                raise GitHubError(
                    "stale GitHub response: listed pull does not match the filter"
                )
        return summaries

    def discover_pull_request(
        self,
        repository: str,
        *,
        branch: str,
        head_sha: str,
        prefer: Callable[[int], bool] | None = None,
    ) -> DiscoveredPull | None:
        """Find the exactly-one pull request at one exact head identity.

        INFRA-217 G1: `pr_number` is retired as reviewer-supplied authority;
        the exact pull request is discovered from GitHub by repository, head
        branch, and reviewed head SHA instead, including a PR that is
        already merged. Both open and closed pull requests are searched in
        one call via GitHub's `head=owner:branch` filter with `state=all`;
        the endpoint has no SHA filter, so the exact, case-sensitive SHA
        match is enforced here. GitHub's list schema (pull-request-simple)
        carries no `merged`/`merge_commit_sha` fields — see
        :class:`PullRequestSummary` — so a closed match is re-read in full
        through :meth:`get_pull_request` to fill those in; an open match can
        never be merged, so no extra read is needed there. More than one
        exact `(branch, head_sha)` match resolves in tiers (INFRA-566):

        1. Among the OPEN matches, the single one ``prefer(number)``
           accepts (the caller's recorded Harness ownership; this module
           reads no database) wins; otherwise a single open match wins,
           provided no merged match is also at the head.
        2. With no open match, the same rule among the MERGED matches.
        3. Anything else (two open, two merged, one open plus one merged
           that ``prefer`` does not settle, only closed-unmerged) is
           unresolvable ownership and fails closed with
           :class:`MergeAmbiguous`, the same fail-closed idiom this module
           already uses for ambiguous merge ownership.

        A closed-unmerged match never competes in any tier, even when
        ``prefer`` accepts it. Every closed match is re-read in full to
        learn whether it merged (unless tier 1 settles on a preferred open
        match first), so a stale or failed re-read of ANY of them fails
        the whole lookup closed with that ``GitHubError``.

        Sol correction 6e1bfe60: a closed-list match is revalidated against
        the fresh full read's own head SHA and head ref, not the head SHA
        alone — the same stale-response fail-closed idiom already used
        here. The returned identity's ``repository``, ``head_repository``,
        and ``base_ref`` also come from that full read for a closed match,
        never from the list summary.
        """

        _require_repository(repository)
        _require_ref(branch, "head branch")
        _require_sha(head_sha)
        owner = repository.split("/", 1)[0]
        response = self._transport.request(
            "GET",
            f"/repos/{repository}/pulls",
            query={"state": "all", "head": f"{owner}:{branch}", "per_page": "100"},
        )
        if response.status != 200:
            raise GitHubError(
                f"GitHub pull-request list returned status {response.status}"
            )
        if not isinstance(response.payload, list):
            raise GitHubError("GitHub pull-request list is not an array")
        entries = tuple(
            (_parse_pull_summary(repository, entry), entry)
            for entry in response.payload
        )
        for summary, _entry in entries:
            if summary.head_ref != branch:
                raise GitHubError(
                    "stale GitHub response: listed pull does not match the "
                    "head filter"
                )
        matches = tuple(
            (summary, entry)
            for summary, entry in entries
            if summary.head_sha == head_sha
        )
        if not matches:
            return None
        if len(matches) == 1:
            return self._discovered_match(repository, branch, head_sha, *matches[0])
        # INFRA-566 (1ALL-3025 #3830/#3834): several exact (branch, sha)
        # matches resolve in tiers, never by listing order, and a
        # closed-unmerged match never competes in any tier.
        ambiguous = MergeAmbiguous(
            f"more than one pull request has head {branch}@{head_sha} in "
            f"{repository}; ownership cannot be resolved automatically"
        )

        def preferred(
            candidates: tuple[tuple[PullRequestSummary, Any], ...],
        ) -> tuple[tuple[PullRequestSummary, Any], ...]:
            if prefer is None:
                return ()
            return tuple(match for match in candidates if prefer(match[0].number))

        opened = tuple(match for match in matches if match[0].state == "open")
        # Tier 1a: the one open match the caller records as its own.
        owned_open = preferred(opened)
        if len(owned_open) == 1:
            return self._discovered_match(repository, branch, head_sha, *owned_open[0])
        if owned_open:
            raise ambiguous
        closed = tuple(
            (match, self._discovered_match(repository, branch, head_sha, *match))
            for match in matches
            if match[0].state != "open"
        )
        merged = tuple((match, pull) for match, pull in closed if pull.merged)
        # Tier 1b: a single open match, when no merged match competes.
        if opened:
            if len(opened) == 1 and not merged:
                return self._discovered_match(
                    repository, branch, head_sha, *opened[0]
                )
            raise ambiguous
        # Tier 2: the same rule among the merged matches.
        owned_merged = tuple(
            pull for match, pull in merged if preferred((match,))
        )
        if len(owned_merged) == 1:
            return owned_merged[0]
        if not owned_merged and len(merged) == 1:
            return merged[0][1]
        raise ambiguous

    def _discovered_match(
        self,
        repository: str,
        branch: str,
        head_sha: str,
        summary: PullRequestSummary,
        entry: Any,
    ) -> DiscoveredPull:
        """One exact-head list match as a :class:`DiscoveredPull`; a
        closed match is re-read in full (see :meth:`discover_pull_request`).
        """

        author, title = _pull_author_and_title(entry)
        if summary.state == "open":
            # An open pull request can never be merged; the summary alone
            # is a sufficient, cheaper read than the full-PR fetch below.
            return DiscoveredPull(
                number=summary.number,
                state="open",
                merged=False,
                head_sha=summary.head_sha,
                merge_sha=None,
                repository=summary.repository,
                head_repository=summary.head_repository,
                base_ref=summary.base_ref,
                author=author,
                title=title,
            )
        try:
            pull = self.get_pull_request(repository, summary.number)
        except GitHubPullRequestMissing as error:
            # INFRA-469 correction: the list call JUST answered that this
            # pull request exists at this head, so a 404 on the re-read is
            # a stale or inconsistent GitHub answer, not proof of absence.
            # It is raised as a plain ``GitHubError`` -- the same
            # staleness idiom as the head mismatch below -- so a caller
            # that treats ``GitHubPullRequestMissing`` as terminal
            # (the corrections close's ``no_pull_request``) defers and
            # retries instead of sealing a head GitHub has a PR at.
            raise GitHubError(
                "stale GitHub response: a listed pull request answered 404 "
                "on its full read"
            ) from error
        # Sol correction 6e1bfe60: revalidate the full identity from this
        # fresh read, not head SHA alone — a listed match whose full read
        # disagrees on either head field is exactly as untrustworthy as
        # the head-SHA-only staleness this already guarded against.
        if pull.head_sha != head_sha or pull.head_ref != branch:
            raise GitHubError(
                "stale GitHub response: pull request head changed between "
                "discovery reads"
            )
        if pull.merged and pull.merge_commit_sha is None:
            raise GitHubError(
                "merged pull request is missing a merge commit identity"
            )
        return DiscoveredPull(
            number=pull.number,
            state=pull.state,
            merged=pull.merged,
            head_sha=pull.head_sha,
            merge_sha=pull.merge_commit_sha if pull.merged else None,
            repository=pull.repository,
            head_repository=pull.head_repository,
            base_ref=pull.base_ref,
            author=author,
            title=title,
        )

    def merge(
        self,
        repository: str,
        number: int,
        *,
        expected_head_sha: str,
        expected_head_ref: str,
        expected_base: str,
        effect_id: str,
        merge_method: str = "squash",
    ) -> MergeResult:
        """Merge exactly the expected head or fail closed without mutating.

        The pull request is re-read immediately before the mutation and every
        identity field must match. The complete immutable binding —
        repository, number, head SHA, head ref, base, and merge method — is
        journaled durably before the mutation is sent; a completed journal
        entry replays idempotently only for the identical binding, and the
        canonical candidate has exactly one owning effect across connections
        and restarts.

        INFRA-403: an outcome this call cannot classify (transport failure,
        any status other than 200/409, a malformed 200, a live lease held
        elsewhere) raises :class:`MergeOutcomePending` and leaves the row
        under its lease. It is a bounded wait, never a parked review: the
        settle path re-reads the pull request, completes the row when
        GitHub shows the merge, and otherwise calls this method again once
        the lease expired -- safe, because the mutation carries the exact
        expected head.

        INFRA-498: ``mergeable: null`` (GitHub has not finished computing
        it) gets one immediate re-read, which re-runs every identity
        check above, not just the head SHA; if it is still ``null`` this
        raises :class:`MergeMergeabilityUnknown`, which the settle path
        reports as a self-resolving ``deferred`` wait -- the same shape
        as :class:`MergeOutcomePending` -- rather than left a plain,
        unclearable :class:`MergeBlocked`.
        """

        _require_repository(repository)
        _require_number(number)
        _require_sha(expected_head_sha)
        _require_ref(expected_head_ref, "head branch")
        _require_ref(expected_base, "base branch")
        if not effect_id:
            raise GitHubError("merge requires a non-empty effect id")
        if merge_method not in _MERGE_METHODS:
            raise GitHubError(f"unknown merge method {merge_method!r}")
        request = {
            "repository": repository,
            "number": number,
            "sha": expected_head_sha,
            "head_ref": expected_head_ref,
            "base": expected_base,
            "merge_method": merge_method,
        }
        existing = self._journal.get(effect_id)
        if existing is not None and existing.request != request:
            raise GitHubError(
                "effect id was already used for a different merge request"
            )
        if (
            existing is not None
            and existing.state == "completed"
            and existing.response is not None
        ):
            return MergeResult(
                merge_sha=str(existing.response["sha"]), already_merged=True
            )

        # INFRA-498 (critique I1): the mergeability re-read below must
        # re-run the WHOLE identity check, not just the head SHA -- a
        # base retarget, a draft flip, or a close during the bounded
        # re-read is exactly as real as one on the first read, and letting
        # any of them slip past unrechecked because only ``mergeable`` was
        # ``None`` would merge (or misclassify) a pull request that is no
        # longer the one this review approved. Two passes over the same
        # checks: pass 0 is the ordinary read, pass 1 is the one bounded
        # re-read ``mergeable is None`` earns; anything else that
        # disqualifies the pull request raises on whichever pass first
        # observes it.
        pull = self._read_pull(self._merge_transport, repository, number)
        for attempt in range(2):
            if pull.head_repository != repository or pull.base_repository != repository:
                raise MergeBlocked("pull request repository does not match the project")
            if pull.base_ref != expected_base:
                raise MergeBlocked(
                    "pull request base branch is not the integration branch"
                )
            if pull.head_ref != expected_head_ref:
                raise MergeBlocked("pull request branch does not match the review")
            if pull.merged:
                # Full identity matched above except the head; check it
                # before deciding ownership so a foreign merge is named as
                # foreign.
                if pull.head_sha != expected_head_sha:
                    raise MergeBlocked(
                        "merged pull request head is not the reviewed head"
                    )
                if existing is not None:
                    # INFRA-403: merged at exactly this effect's head while
                    # the row is not completed. The settle path completes
                    # the row from this same read on its next pass.
                    raise MergeOutcomePending(
                        "the pull request is already merged at the expected "
                        "head; the settle path adopts the observed merge"
                    )
                raise MergeBlocked(
                    "pull request was merged outside the deterministic adapter"
                )
            if pull.state != "open":
                raise MergeBlocked("pull request is not open")
            if pull.draft:
                raise MergeBlocked("pull request is a draft")
            if pull.head_sha != expected_head_sha:
                raise MergeBlocked("pull request head changed since the review")
            if pull.mergeable is None:
                if attempt == 1:
                    raise MergeMergeabilityUnknown(
                        "pull request mergeability is still not computed by "
                        "GitHub after a re-read"
                    )
                # INFRA-498: GitHub has not finished computing mergeability
                # yet. That says nothing about the candidate, so it is
                # worth one immediate re-read -- the same read this method
                # already does for every other identity check -- before
                # treating it as anything durable. The re-read re-runs
                # every check above too, not just this one.
                pull = self._read_pull(self._merge_transport, repository, number)
                continue
            break
        if pull.mergeable is not True:
            raise MergeBlocked("pull request is not cleanly mergeable")

        claim = self._journal.claim(effect_id, request=request)
        if claim.token is None:
            # Completed by a concurrent attempt between read and claim.
            return MergeResult(
                merge_sha=str(claim.completed_response["sha"]),
                already_merged=True,
            )
        # The mutation boundary. INFRA-403: from here the attempt owns the
        # row until ``retry_after``; an outcome this call cannot classify
        # leaves the row ``attempted`` under that lease and raises
        # :class:`MergeOutcomePending` -- the settle path re-reads the pull
        # request and converges, and nothing here parks the review.
        retry_after = self._journal.mark_attempted(effect_id, token=claim.token)
        via = self.merge_transport_name
        try:
            response = self._merge_transport.request(
                "PUT",
                f"/repos/{repository}/pulls/{number}/merge",
                body={"sha": expected_head_sha, "merge_method": merge_method},
            )
        except Exception as error:
            raise MergeOutcomePending(
                "merge mutation outcome is unknown: transport failed "
                f"({type(error).__name__}) via {via}; the pull request "
                "is re-read",
                retry_after=retry_after,
            ) from error
        if response.status == 409:
            # Documented no-merge: GitHub rejected the expected head.
            self._journal.release(effect_id, token=claim.token)
            raise MergeRaceLost("pull request head changed at merge time")
        if response.status != 200:
            # INFRA-403 (C2; fourth critique, F1): only a permanent
            # client-side refusal of THIS merge (403/405/422 that is not
            # a rate limit) is ever bounded. A 5xx, a 429, a rate limit
            # and any unknown status say nothing about the candidate and
            # stay a wait however long they last.
            self._classify_refused_merge(
                response,
                effect_id=effect_id,
                claim=claim,
                repository=repository,
                number=number,
                expected_head_sha=expected_head_sha,
                expected_head_ref=expected_head_ref,
                retry_after=retry_after,
                via=via,
            )
        payload = response.payload
        if isinstance(payload, dict) and payload.get("merged") is False:
            # Structurally valid proof that no merge was performed.
            self._journal.release(effect_id, token=claim.token)
            raise GitHubError("GitHub confirmed no merge was performed; retry is safe")
        merge_sha = payload.get("sha") if isinstance(payload, dict) else None
        if (
            not isinstance(payload, dict)
            or payload.get("merged") is not True
            or not isinstance(merge_sha, str)
            or _SHA_PATTERN.match(merge_sha) is None
        ):
            raise MergeOutcomePending(
                f"the merge response from {via} is malformed and may conceal "
                "a completed mutation; the pull request is re-read",
                retry_after=retry_after,
            )
        self._journal.complete(
            effect_id, {"merged": True, "sha": merge_sha}, token=claim.token
        )
        return MergeResult(merge_sha=merge_sha, already_merged=False)

    def _classify_refused_merge(
        self,
        response: GitHubResponse,
        *,
        effect_id: str,
        claim: MergeClaim,
        repository: str,
        number: int,
        expected_head_sha: str,
        expected_head_ref: str,
        retry_after: str,
        via: str,
    ) -> NoReturn:
        """INFRA-403 (C2): decide what a non-200 answer to the merge PUT
        means. Always raises: a bounded wait
        (:class:`MergeOutcomePending`) or a terminal :class:`MergeBlocked`.

        GitHub answers 405 both for "the merge is happening, ask again"
        (``Merge already in progress``, the 2026-09-20 shape) and for "this
        pull request may not be merged" -- branch protection refusing a
        required approving review, a required status check or CODEOWNERS.
        It answers 403 for a token or an org policy that will never allow
        the merge and 422 for a validation failure. The first is a wait.
        Any of the others repeated forever is an unbounded merge livelock:
        one live merge mutation every lease, with the Reviewer held and
        nothing durable to repair from.

        INFRA-478: a DEFINITIVE refusal -- 400, 401, 403, 404, 405 or 422
        whose message is not a rate limit -- ends on the FIRST attempt.
        GitHub rejected that PUT before acting on it, so no mutation is
        outstanding. One re-read proves it: the pull request is still OPEN
        and UNMERGED at the bound head. The row is released to
        ``'pending'`` and :class:`MergeRefused` carries the status; the
        settle path parks the review with it, and ``merge-settle
        --review`` is the retry once the cause is fixed. A 405 with no
        message at all (only the ``gh`` transport says nothing) waits one
        lease first: ``claim.reclaimed`` ends it on the second mutation.

        EVERYTHING else is a wait however often it repeats: GitHub's own
        405/422 "already in progress" and "Base branch was modified" (both
        clear by themselves), a 5xx (which can conceal a merge GitHub
        accepted), a 429, a rate-limit 403, any unknown status. The row
        stays ``attempted``, the review ``approved``, and the settle path
        re-reads the pull request each lease -- so an incident longer than
        a lease blocks nothing, and a concealed merge is still recorded.

        That wait is not unclearable (sixth critique): ``merge-settle``
        and ``merge-reconcile --resolve`` both name what it is waiting for
        (the effect's bound head and the lease expiry), and submitting a
        candidate with a NEW head supersedes the approved review, which
        makes the very next settle pass discard the unlanded row and
        release the Reviewer (``_converge_merge_effect``).
        """

        message = _response_message_text(response.payload)
        if _MERGE_IN_PROGRESS.search(message):
            raise MergeOutcomePending(
                f"GitHub answered the merge with status {response.status} "
                f"({message}) via {via}; the pull request is re-read",
                retry_after=retry_after,
            )
        try:
            pull = self._read_pull(self._merge_transport, repository, number)
        except GitHubError:
            pull = None
        refused = (
            pull is not None
            and pull.state == "open"
            and not pull.merged
            and pull.head_sha == expected_head_sha
            and pull.head_ref == expected_head_ref
        )
        # INFRA-478: GitHub ANSWERED and refused -- a 4xx that is not a
        # rate limit -- and the re-read proves nothing merged: the refusal
        # ends on the FIRST attempt, parked for ``merge-settle --review``
        # to retry once the cause is fixed. 404 is what a pull-only
        # account gets (2026-09-22, PR #3724) and 401 a revoked token;
        # waiting on either was one live merge PUT per lease for ever. The
        # one exception is a 405 with no words at all, which only the
        # ``gh`` transport produces when it could not say what happened:
        # that one waits a lease first, as before.
        definitive = response.status in _DEFINITIVE_MERGE_REFUSALS and not (
            _RATE_LIMITED.search(message)
        )
        if (
            refused
            and definitive
            and (response.status != 405 or message or claim.reclaimed)
        ):
            self._journal.release(effect_id, token=claim.token)
            raise MergeRefused(
                f"GitHub refused the merge with status {response.status} via "
                f"{via}{_response_message(response.payload)}: the pull "
                "request is still open and unmerged at the reviewed head, "
                "so nothing merged",
                status=response.status,
            )
        raise MergeOutcomePending(
            f"GitHub answered the merge with status {response.status}"
            f"{_response_message(response.payload)} via {via}; the pull "
            "request is re-read",
            retry_after=retry_after,
        )

    def create_pull_request(
        self,
        repository: str,
        *,
        head_ref: str,
        base_ref: str,
        head_sha: str,
        title: str,
        body: str,
    ) -> PullRequest:
        """Create exactly one pull request with one POST, fail closed on drift.

        This is a bare transport primitive -- unlike :meth:`merge`, it
        does not itself journal anything; :class:`PullPublicationJournal`
        (INFRA-381) is a separate durable claim a caller takes before
        calling this and completes or releases after, exactly as a
        caller of :meth:`merge` never needs its own journal because
        ``merge`` already composes one.

        The response is re-validated the same way ``get_pull_request``
        validates a read: GitHub does not get to silently attach this
        request to a pull request with a different head SHA, head ref,
        base ref, or repository (either side of the pull request) than
        what was requested. HTTP 422 with GitHub's documented "a pull
        request already exists" message is refused with
        :class:`PullRequestAlreadyExists`, which the caller resolves by
        :meth:`discover_pull_request`, never by retrying the create with
        the same or different content. Every other non-201 response, and
        every transport failure, is a sanitized :class:`GitHubError` --
        the caller's journal keeps the row ``'attempted'`` (transport
        failure: outcome unknown, never re-POST blindly) or releases it
        back to ``'pending'`` (a clean non-201 refusal) accordingly.
        """

        _require_repository(repository)
        _require_ref(head_ref, "head branch")
        _require_ref(base_ref, "base branch")
        _require_sha(head_sha)
        try:
            response = self._transport.request(
                "POST",
                f"/repos/{repository}/pulls",
                body={
                    "head": head_ref,
                    "base": base_ref,
                    "title": title,
                    # INFRA-623: plain language for human readers.
                    "body": hygiene(body),
                },
            )
        except Exception as error:
            raise GitHubTransportFailure(
                "GitHub pull-request create outcome is unknown: transport "
                f"failed: {sanitize_text(str(error))}"
            ) from error
        if response.status == 422 and _is_pull_request_already_exists(response.payload):
            raise PullRequestAlreadyExists(
                "GitHub reports a pull request already exists for this head"
            )
        if response.status != 201:
            raise GitHubError(
                f"GitHub pull-request create returned status {response.status}"
            )
        try:
            # INFRA-381 correction af0d84c0 packet 5: structural
            # validity is parsed WITHOUT the requested-repository
            # comparison here -- ``enforce_repository=False`` -- so a
            # structurally complete response naming a different base (or
            # head) repository is returned intact for the explicit
            # comparison below, rather than raised here and wrapped as
            # an "outcome unknown" malformed response.
            pull = _parse_pull_request(
                repository, response.payload, enforce_repository=False
            )
        except GitHubError as error:
            # INFRA-381 P4: GitHub confirmed creation (201) but the
            # payload does not prove a COMPLETE created identity -- the
            # outcome is unknown, never confirmed-wrong, so this is NOT
            # the same as a definitive non-201 refusal above.
            raise GitHubMalformedPublicationResponse(
                "GitHub confirmed pull-request creation (201) but the "
                f"response payload does not prove the created identity: "
                f"{sanitize_text(str(error))}"
            ) from error
        if (
            pull.head_sha != head_sha
            or pull.head_ref != head_ref
            or pull.base_ref != base_ref
            or pull.head_repository != repository
            or pull.base_repository != repository
        ):
            raise PullRequestPublicationMismatch(
                "GitHub pull-request create response identity does not "
                f"match the request: head_sha={pull.head_sha!r} "
                f"head_ref={pull.head_ref!r} base_ref={pull.base_ref!r} "
                f"head_repository={pull.head_repository!r} "
                f"base_repository={pull.base_repository!r}",
                pull=pull,
            )
        return pull


# --- INFRA-361 (Sol correction e2327a29 packet 1): exact-head evidence --

#: The three terminal-or-not classifications a head-evidence read can
#: return. They are deliberately the SAME vocabulary the merge gate's
#: durable evidence ledger uses (``merge.EVIDENCE_*``); this module
#: cannot import ``merge`` (``merge`` imports this one), so the strings
#: are the contract and :class:`HeadEvidence` is validated against them.
EVIDENCE_STATES = ("success", "pending", "failure")

#: GitHub deployment-status states -> :data:`EVIDENCE_STATES`. ``'error'``
#: is a failure, not an absence. ``'inactive'`` is a deployment that was
#: superseded or torn down: it proves nothing about THIS head right now,
#: so it is pending -- never success.
_DEPLOYMENT_STATES = {
    "success": "success",
    "failure": "failure",
    "error": "failure",
    "pending": "pending",
    "queued": "pending",
    "in_progress": "pending",
    "inactive": "pending",
}

#: GitHub commit-status states -> :data:`EVIDENCE_STATES`.
_COMMIT_STATUS_STATES = {
    "success": "success",
    "failure": "failure",
    "error": "failure",
    "pending": "pending",
}


@dataclass(frozen=True, slots=True)
class HeadEvidence:
    """One bounded external answer about ONE exact commit.

    ``head_sha`` is the SOURCE's own identity for the answer, read out of
    the payload, never echoed back from the request -- a provider that
    answers with a different head is how the merge gate reaches its
    ``wrong_head`` refusal instead of merging a head nothing ran against.

    ``revision`` is the source's own identity for THIS answer (a
    deployment-status id, a commit-status id and timestamp). It is what
    makes a later, different answer for the same immutable head
    distinguishable from the one a merge was authorized against.
    """

    head_sha: str
    state: str
    revision: str
    detail: str

    def __post_init__(self) -> None:
        if self.state not in EVIDENCE_STATES:
            raise GitHubError(f"head evidence state {self.state!r} is invalid")


class GitHubHeadEvidenceClient:
    """Bounded exact-head deployment / commit-status reads.

    INFRA-361 (Sol correction e2327a29 packet 1). The orchestrator has
    exactly ONE authenticated GitHub REST surface -- the
    :class:`GitHubTransport` this module already defines, and which
    :class:`GitHubClient` crosses to perform the merge itself. The
    founding merge's preview/deployment obligation is therefore read
    across that SAME boundary, with that same credential and that same
    fail-closed error vocabulary, rather than through a new service or a
    second credential: there is nothing else to read a preview's exact
    head identity from that the repository is already wired to talk to.

    Both reads are bounded and repetition-free: a fixed number of
    requests, no polling, and no pagination past the first page. Neither
    ever opens a database transaction; the caller records the answer.

    Every non-200, malformed payload, or unknown state fails CLOSED with
    :class:`GitHubError` -- which the merge gate classifies as
    ``unavailable``, never as success.
    """

    def __init__(self, *, transport: GitHubTransport) -> None:
        self._transport = transport

    def deployment_evidence(
        self, repository: str, *, head_sha: str, environment: str
    ) -> HeadEvidence:
        """The newest deployment status for the EXACT head in ``environment``.

        Two fixed requests: the deployments GitHub holds for exactly this
        sha and environment (newest first), then the newest status of the
        newest one. GitHub exposes no sha-filtered deployment-STATUS
        endpoint, so the deployment id must be resolved first; there is
        no third request and no retry.
        """

        _require_repository(repository)
        _require_sha(head_sha)
        if not environment.strip():
            raise GitHubError("deployment evidence requires an environment")
        response = self._transport.request(
            "GET",
            f"/repos/{repository}/deployments",
            query={"sha": head_sha, "environment": environment, "per_page": "1"},
        )
        if response.status != 200:
            raise GitHubError(
                f"GitHub deployment read returned status {response.status}"
            )
        if not isinstance(response.payload, list):
            raise GitHubError("GitHub deployment list is not an array")
        if not response.payload:
            # GitHub can answer; there is simply no deployment for this
            # head yet. That is PENDING -- the preview has not been
            # published -- and it names this exact head so the gate
            # refuses as pending rather than as a wrong-head answer.
            return HeadEvidence(
                head_sha=head_sha,
                state="pending",
                revision="",
                detail=(
                    f"no {environment} deployment exists for {head_sha} in "
                    f"{repository}"
                ),
            )
        deployment = response.payload[0]
        if not isinstance(deployment, dict):
            raise GitHubError("GitHub deployment entry is not an object")
        deployment_id = deployment.get("id")
        if not isinstance(deployment_id, int) or isinstance(deployment_id, bool):
            raise GitHubError("GitHub deployment id is invalid")
        deployment_sha = deployment.get("sha")
        if (
            not isinstance(deployment_sha, str)
            or _SHA_PATTERN.match(deployment_sha) is None
        ):
            raise GitHubError("GitHub deployment sha is invalid")
        deployment_environment = deployment.get("environment")
        if not isinstance(deployment_environment, str):
            raise GitHubError("GitHub deployment environment is invalid")
        if deployment_sha != head_sha:
            # The source's OWN identity disagrees with the filter: report
            # it as-is so the gate refuses wrong_head. Never normalized.
            return HeadEvidence(
                head_sha=deployment_sha,
                state="pending",
                revision=f"deployment:{deployment_id}",
                detail=(
                    f"the newest {deployment_environment} deployment in "
                    f"{repository} is for {deployment_sha}"
                ),
            )
        statuses = self._transport.request(
            "GET",
            f"/repos/{repository}/deployments/{deployment_id}/statuses",
            query={"per_page": "1"},
        )
        if statuses.status != 200:
            raise GitHubError(
                f"GitHub deployment status read returned status {statuses.status}"
            )
        if not isinstance(statuses.payload, list):
            raise GitHubError("GitHub deployment status list is not an array")
        revision = f"deployment:{deployment_id}"
        if not statuses.payload:
            return HeadEvidence(
                head_sha=head_sha,
                state="pending",
                revision=revision,
                detail=(
                    f"{deployment_environment} deployment {deployment_id} for "
                    f"{head_sha} has published no status yet"
                ),
            )
        status = statuses.payload[0]
        if not isinstance(status, dict):
            raise GitHubError("GitHub deployment status entry is not an object")
        status_id = status.get("id")
        if not isinstance(status_id, int) or isinstance(status_id, bool):
            raise GitHubError("GitHub deployment status id is invalid")
        raw_state = status.get("state")
        state = _DEPLOYMENT_STATES.get(str(raw_state))
        if state is None:
            raise GitHubError(
                f"GitHub deployment status state {raw_state!r} is unknown"
            )
        return HeadEvidence(
            head_sha=head_sha,
            state=state,
            revision=f"{revision}:status:{status_id}",
            detail=(
                f"{deployment_environment} deployment {deployment_id} for "
                f"{head_sha} is {raw_state}"
            ),
        )

    def status_evidence(
        self, repository: str, *, head_sha: str, context: str
    ) -> HeadEvidence:
        """The commit status ``context`` on the EXACT head's combined status.

        ONE request. The combined-status payload carries its own ``sha``,
        which is what is reported back, and each entry carries the status
        id and ``updated_at`` that together are the evidence revision.
        """

        _require_repository(repository)
        _require_sha(head_sha)
        if not context.strip():
            raise GitHubError("commit-status evidence requires a context")
        response = self._transport.request(
            "GET",
            f"/repos/{repository}/commits/{head_sha}/status",
            query={"per_page": "100"},
        )
        if response.status != 200:
            raise GitHubError(
                f"GitHub commit status read returned status {response.status}"
            )
        payload = response.payload
        if not isinstance(payload, dict):
            raise GitHubError("GitHub combined status payload is not an object")
        combined_sha = payload.get("sha")
        if (
            not isinstance(combined_sha, str)
            or _SHA_PATTERN.match(combined_sha) is None
        ):
            raise GitHubError("GitHub combined status sha is invalid")
        entries = payload.get("statuses")
        if not isinstance(entries, list):
            raise GitHubError("GitHub combined status list is not an array")
        if combined_sha != head_sha:
            return HeadEvidence(
                head_sha=combined_sha,
                state="pending",
                revision="",
                detail=(
                    f"the combined status in {repository} is for "
                    f"{combined_sha}"
                ),
            )
        for entry in entries:
            if not isinstance(entry, dict):
                raise GitHubError("GitHub commit status entry is not an object")
            if entry.get("context") != context:
                continue
            status_id = entry.get("id")
            if not isinstance(status_id, int) or isinstance(status_id, bool):
                raise GitHubError("GitHub commit status id is invalid")
            updated_at = entry.get("updated_at")
            if not isinstance(updated_at, str) or not updated_at:
                raise GitHubError("GitHub commit status updated_at is invalid")
            raw_state = entry.get("state")
            state = _COMMIT_STATUS_STATES.get(str(raw_state))
            if state is None:
                raise GitHubError(
                    f"GitHub commit status state {raw_state!r} is unknown"
                )
            return HeadEvidence(
                head_sha=combined_sha,
                state=state,
                revision=f"status:{status_id}:{updated_at}",
                detail=f"{context} on {combined_sha} is {raw_state}",
            )
        return HeadEvidence(
            head_sha=combined_sha,
            state="pending",
            revision="",
            detail=(
                f"no {context} commit status has been published for "
                f"{combined_sha} in {repository}"
            ),
        )


# --- INFRA-333: GitHub Actions post-merge CI authority -------------------

#: Terminal GitHub Checks conclusions that must register as a required-
#: authority failure. A merged candidate whose GitHub Actions lint, unit,
#: browser, hydrate, or typecheck job ends in any of these can never be
#: silently outrun by an unrelated, successful (or manually-held) CircleCI
#: preview workflow -- this is the exact failure mode the September 14
#: production incident traced to the missing GitHub Actions authority.
#:
#: ``action_required`` is deliberately excluded: it means a human must
#: act (an environment protection rule awaiting approval), the exact
#: analogue of a CircleCI hold -- not a code failure -- so it classifies
#: as nonterminal (see ``_CHECK_RUN_NONTERMINAL_CONCLUSIONS`` below).
#:
#: INFRA-333 P2 correction: ``stale`` is GitHub's documented eighth
#: completed conclusion (a check run GitHub itself marked superseded,
#: e.g. by a newer check suite for the same head) and was missing here
#: entirely, so ``_parse_check_run`` raised ``GitHubError`` for it --
#: fail-CLOSED on a documented, ordinary value, which left the window
#: journaling the same observation error forever instead of resolving.
#: It names no completed work to trust, so it is a terminal non-success,
#: exactly like ``cancelled``.
_CHECK_RUN_FAILURE_CONCLUSIONS = frozenset(
    {"failure", "timed_out", "cancelled", "startup_failure", "stale"}
)
#: Terminal conclusions that count as passing.
_CHECK_RUN_SUCCESS_CONCLUSIONS = frozenset({"success", "neutral", "skipped"})
#: Terminal (``status == "completed"``) conclusions that still require a
#: human before the run can be considered resolved -- never a failure,
#: never a success, always nonterminal.
_CHECK_RUN_NONTERMINAL_CONCLUSIONS = frozenset({"action_required"})
#: GitHub's documented check-run ``status`` values. ``waiting`` is a job
#: held on an environment protection rule, ``requested``/``pending`` are
#: older documented pre-queue states; all four non-``completed`` values
#: are treated identically as nonterminal by the adapter below, so a run
#: held on approval never fails the authority read closed.
_CHECK_RUN_STATUSES = frozenset(
    {"queued", "in_progress", "completed", "waiting", "requested", "pending"}
)
#: Mirrors ``circleci.py``'s ``_EVIDENCE_LIMIT``: wide enough that a
#: check's name, run id, URL, and trailing conclusion are never
#: truncated away by the default ``sanitize_text`` limit.
_EVIDENCE_LIMIT = 280


@dataclass(frozen=True, slots=True)
class CheckRun:
    """One validated GitHub check run, bound to its OWN reported head_sha.

    ``head_sha`` is read out of the payload, never assumed from the
    request -- a run whose own identity disagrees with the requested
    commit is a stale or foreign result the caller must ignore, exactly
    like :class:`HeadEvidence`'s treatment of a disagreeing deployment or
    combined-status sha.

    ``check_suite_id`` and ``app_id``/``app_slug`` (INFRA-333 P1) are the
    run's OWN reported rerun identity, read the same way ``head_sha`` is:
    GitHub's ``name`` field alone is remote-controlled and reused across
    genuinely distinct runs (two different apps, or two different check
    suites for the same commit, can both publish a check named "test"),
    so name collapsing must never be the ONLY thing that decides two runs
    are the same rerun lineage. Only runs that agree on name AND
    check-suite AND app are the same lineage; two runs that merely share
    a name are independent results that must both be classified.

    ``check_suite_id``/``app_id`` are ``None`` when GitHub's own payload
    reports ``check_suite``/``app`` as JSON ``null`` (INFRA-333 P1
    correction): GitHub's REST schema documents both fields as
    required-but-nullable, so a nullable identity is a normal, valid
    response -- never a malformed one -- and must never raise
    ``GitHubError``. A run with either field ``None`` has no COMPLETE
    identity to prove rerun lineage with anything, so it is always
    classified independently by its own ``run_id`` (see
    ``GitHubActionsStatusAdapter.check``); only a NON-null ``check_suite``
    or ``app`` that is itself malformed (not an object, or missing/typed
    wrong its own ``id``) still fails closed.
    """

    name: str
    status: str
    conclusion: str | None
    run_id: int
    html_url: str | None
    head_sha: str
    check_suite_id: int | None
    app_id: int | None
    app_slug: str | None


class GitHubActionsClient:
    """Bounded strict reads of one exact commit's GitHub check runs.

    INFRA-333. Reuses the same authenticated :class:`GitHubTransport`
    boundary the merge and head-evidence reads already cross -- there is
    no second GitHub credential or surface. Pagination mirrors
    :class:`~hermes_orchestrator.circleci.CircleCiClient`'s bounded
    contract: a fixed number of ``per_page=100`` pages, validated
    strictly, and a page bound exhausted before the API's own
    ``total_count`` is reached fails CLOSED rather than ever
    interpreting a partial snapshot -- a hidden later page could contain
    the one failed job.
    """

    def __init__(self, *, transport: GitHubTransport, max_pages: int = 5) -> None:
        if max_pages < 1:
            raise ValueError("max_pages must be positive")
        self._transport = transport
        self._max_pages = max_pages

    def check_runs_for_sha(self, repository: str, sha: str) -> tuple[CheckRun, ...]:
        """All check runs GitHub has recorded for the EXACT commit ``sha``."""

        _require_repository(repository)
        _require_sha(sha)
        collected: list[CheckRun] = []
        total_count: int | None = None
        for page in range(1, self._max_pages + 1):
            response = self._transport.request(
                "GET",
                f"/repos/{repository}/commits/{sha}/check-runs",
                query={
                    "per_page": "100",
                    "page": str(page),
                    "filter": "latest",
                },
            )
            if response.status != 200:
                raise GitHubError(
                    f"GitHub check-runs read returned status {response.status}"
                )
            payload = response.payload
            if not isinstance(payload, dict):
                raise GitHubError("GitHub check-runs payload is not an object")
            count = payload.get("total_count")
            if not isinstance(count, int) or isinstance(count, bool) or count < 0:
                raise GitHubError("GitHub check-runs total_count is invalid")
            total_count = count
            runs = payload.get("check_runs")
            if not isinstance(runs, list):
                raise GitHubError("GitHub check-runs list is not an array")
            for item in runs:
                collected.append(_parse_check_run(item))
            if len(collected) >= total_count or not runs:
                return tuple(collected)
        raise GitHubError(
            f"GitHub check-runs page bound exhausted for {sha}: "
            f"{len(collected)} of {total_count} collected"
        )

    def commit_includes(self, repository: str, ancestor: str, sha: str) -> bool:
        """INFRA-550: True iff commit ``ancestor`` is ``sha`` or one of its
        ancestors, read from GitHub's compare API
        (``GET /repos/{repository}/compare/{ancestor}...{sha}``): status
        ``identical`` or ``ahead`` (``sha`` is ``ancestor`` plus zero or
        more commits). ``behind`` and ``diverged`` are False. Any other
        answer raises :class:`GitHubError`; read-only.
        """

        _require_repository(repository)
        _require_sha(ancestor)
        _require_sha(sha)
        response = self._transport.request(
            "GET",
            f"/repos/{repository}/compare/{ancestor}...{sha}",
            query={"per_page": "1"},
        )
        if response.status != 200:
            raise GitHubError(
                f"GitHub compare read returned status {response.status}"
            )
        payload = response.payload
        status = payload.get("status") if isinstance(payload, dict) else None
        if status not in {"identical", "ahead", "behind", "diverged"}:
            raise GitHubError("GitHub compare status is invalid")
        return status in {"identical", "ahead"}


class GitHubActionsStatusAdapter:
    """Classify one merged commit's GitHub Actions outcome (INFRA-333).

    Mirrors ``CircleCiStatusAdapter.check`` exactly in shape --
    ``check(repository, branch, sha) -> CiCheck`` -- so
    :mod:`hermes_orchestrator.ci_window` can evaluate every configured CI
    authority through the same narrow port. ``branch`` is accepted only
    for that shared shape: check runs are read and classified by the
    EXACT commit sha alone, never by branch inference, so a provider's
    different branch conventions can never drop a required failure.

    Classification:

    * zero relevant check runs -> ``nonterminal`` (``"no check runs for
      <sha>"``);
    * runs are first deduplicated, but ONLY when their check ``name``,
      ``check_suite_id``, AND ``app_id`` are all COMPLETE and agree --
      keeping the highest ``run_id`` of that exact identity, so a
      superseded rerun's outcome can never outvote (or hide behind) its
      own replacement; a run with a nullable ``check_suite``/``app`` (a
      normal, documented GitHub shape) proves no rerun lineage with
      anything and is always classified independently by its own run id;
    * any completed run whose conclusion is terminal-failing ->
      ``failure``, with evidence naming each failing check's name, run
      id, sanitized html_url, and conclusion;
    * any run whose ``status`` is not ``completed`` (``queued``,
      ``in_progress``, ``waiting``, ``requested``, ``pending``), or whose
      completed conclusion is ``action_required`` (a human must act, the
      analogue of a CircleCI hold, never a code failure) -- and nothing
      failing -- -> ``nonterminal``;
    * otherwise (every relevant run completed success/neutral/skipped) ->
      ``success``.

    A run whose own ``head_sha`` does not equal the requested ``sha`` is
    a stale or foreign result: it is excluded from classification, never
    silently trusted just because the API was queried by that sha.

    INFRA-620 (``ci.ignore_checks``): a run whose name the project
    declared in ``ci_non_blocking_workflows`` -- the one per-project
    "shown, never waited on" list INFRA-509 introduced for CircleCI and
    INFRA-550 applied to pull-request checks -- is never counted: it can
    neither fail nor hold this authority nonterminal. It is still SHOWN:
    a success whose ignored checks are not all green names each of them
    with its own result in ``reason`` (the ledger's recorded reason), the
    same way ``CircleCiStatusAdapter`` notes a non-blocking workflow.
    """

    #: Completed conclusions classified as a failure / as nonterminal.
    #: INFRA-550's :class:`GitHubPullRequestChecksAdapter` overrides both.
    _failure_conclusions: frozenset[str] = _CHECK_RUN_FAILURE_CONCLUSIONS
    _nonterminal_conclusions: frozenset[str] = _CHECK_RUN_NONTERMINAL_CONCLUSIONS

    def __init__(
        self,
        client: GitHubActionsClient,
        *,
        non_blocking_checks: Callable[[str], frozenset[str]] | None = None,
    ) -> None:
        self._client = client
        self._non_blocking_checks = (
            non_blocking_checks
            if non_blocking_checks is not None
            else (lambda _repository: frozenset())
        )

    def includes_commit(self, repository: str, ancestor: str, sha: str) -> bool:
        """INFRA-550: whether ``sha`` contains commit ``ancestor`` (see
        :meth:`GitHubActionsClient.commit_includes`)."""

        return self._client.commit_includes(repository, ancestor, sha)

    def _no_runs(self, sha: str, ignored: int) -> CiCheck:
        """The classification when no counted run exists for ``sha``."""

        reason = f"no check runs for {sha}"
        if ignored:
            reason = sanitize_text(
                f"no check runs for {sha} ({ignored} stale head_sha "
                "result(s) ignored)"
            )
        return CiCheck(outcome="nonterminal", reason=reason)

    def _selected(self, repository: str, run: CheckRun) -> bool:
        """Whether ``run`` belongs to this authority at all (beyond its
        own ``head_sha``). Every run does here; INFRA-550's
        :class:`GitHubPullRequestChecksAdapter` narrows it to the GitHub
        Actions app."""

        del repository, run
        return True

    def _runs(
        self, repository: str, sha: str
    ) -> tuple[tuple[CheckRun, ...], int, tuple[CheckRun, ...]]:
        """The exact-sha, selected, rerun-deduplicated runs split into the
        counted ones and the project's non-blocking ones (INFRA-620), plus
        how many stale ``head_sha`` results were ignored."""

        runs = self._client.check_runs_for_sha(repository, sha)
        exact = tuple(run for run in runs if run.head_sha == sha)
        ignored = len(runs) - len(exact)
        own = tuple(run for run in exact if self._selected(repository, run))
        names = self._non_blocking_checks(repository)
        counted = tuple(run for run in own if run.name not in names)
        shown = tuple(run for run in own if run.name in names)
        return (
            _latest_by_rerun_identity(counted),
            ignored,
            _latest_by_rerun_identity(shown),
        )

    def _latest_runs(
        self, repository: str, sha: str
    ) -> tuple[tuple[CheckRun, ...], int]:
        """The exact-sha, selected, counted, rerun-deduplicated runs, plus
        how many stale ``head_sha`` results were ignored."""

        counted, ignored, _shown = self._runs(repository, sha)
        return counted, ignored

    def check_outcomes(
        self, repository: str, sha: str
    ) -> tuple[tuple[str, str], ...]:
        """INFRA-550: ``(check name, raw result)`` for every counted run
        of the EXACT commit ``sha``: the run's own GitHub conclusion when
        it completed (``success``, ``failure``, ``skipped``, ``neutral``,
        ...), else its status (``queued``, ``in_progress``, ...).

        Lets the merge window prove that ONE named check passed on a
        newer head before that head may supersede an older failure of
        the same check. The result is deliberately NOT :meth:`check`'s
        commit-level classification, which treats ``skipped`` and
        ``neutral`` as passing: a job skipped because an upstream
        ``needs:`` job failed never ran, so it proves nothing. Raises
        :class:`GitHubError` on any read error.
        """

        runs, _ = self._latest_runs(repository, sha)
        return tuple(
            (
                run.name,
                (run.conclusion or "") if run.status == "completed" else run.status,
            )
            for run in runs
        )

    def check(self, repository: str, branch: str, sha: str) -> CiCheck:
        del branch  # bound to the exact commit only; see class docstring
        relevant, ignored, shown = self._runs(repository, sha)
        return _shown_non_blocking(self._classify(sha, relevant, ignored), shown)

    def _classify(
        self, sha: str, relevant: tuple[CheckRun, ...], ignored: int
    ) -> CiCheck:
        if not relevant:
            return self._no_runs(sha, ignored)
        failed = tuple(
            run
            for run in relevant
            if run.status == "completed"
            and run.conclusion in self._failure_conclusions
        )
        if failed:
            evidence = tuple(
                sanitize_text(
                    f"check {sanitize_text(run.name, 120)} run {run.run_id} "
                    f"{run.html_url or 'no-url'} {run.conclusion}",
                    _EVIDENCE_LIMIT,
                )
                for run in failed
            )
            first = failed[0]
            return CiCheck(
                outcome="failure",
                reason=sanitize_text(f"check {first.name} {first.conclusion}"),
                evidence=evidence,
            )
        pending = tuple(
            run
            for run in relevant
            if run.status != "completed"
            or run.conclusion in self._nonterminal_conclusions
        )
        if pending:
            first = pending[0]
            label = (
                first.conclusion
                if first.status == "completed"
                else first.status
            )
            return CiCheck(
                outcome="nonterminal",
                reason=sanitize_text(f"check {first.name} {label}"),
            )
        return CiCheck(outcome="success", reason="all check runs succeeded")


def _shown_non_blocking(check: CiCheck, shown: tuple[CheckRun, ...]) -> CiCheck:
    """INFRA-620: name every non-blocking check that is not green on a
    success, with its own result, so the recorded reason shows what was
    never waited on. Only a success is annotated: a failure's reason and
    evidence name its failing counted checks (``ci_failure_groups``
    parses those lines), and a nonterminal reason names the counted
    check still being waited on."""

    if check.outcome != "success":
        return check
    notes = [
        f"{sanitize_text(run.name, 120)} "
        f"{(run.conclusion or '') if run.status == 'completed' else run.status}"
        for run in shown
        if not (
            run.status == "completed"
            and run.conclusion in _CHECK_RUN_SUCCESS_CONCLUSIONS
        )
    ]
    if not notes:
        return check
    return replace(
        check,
        reason=sanitize_text(
            f"{check.reason} (non-blocking, not waited on: {', '.join(notes)})",
            _EVIDENCE_LIMIT,
        ),
    )


def _latest_by_rerun_identity(runs: tuple[CheckRun, ...]) -> tuple[CheckRun, ...]:
    """Keep only the newest run of each exact rerun identity."""

    # The check-runs request already asks for `filter=latest`, but a
    # test double or a future API surface must never be trusted alone
    # to have narrowed reruns of the same check name: keep only the
    # highest run id per (name, check_suite, app) identity before
    # classifying anything.
    #
    # INFRA-333 P1 correction: this used to collapse by ``name`` alone,
    # so two DISTINCT completed runs that merely happen to share a
    # name -- e.g. a foreign/legacy check suite's stale "test" run and
    # the real workflow's own "test" run -- collapsed into whichever
    # had the higher numeric run id, silently discarding the other's
    # verdict (a failure could be outvoted by an unrelated success, or
    # vice versa). A rerun of the SAME check is identified by GitHub
    # itself sharing the SAME check suite and the SAME app as the run
    # it supersedes; only THAT identity may be collapsed to its
    # highest run id. Two runs that share a name but disagree on
    # either field are independent results and both are classified,
    # preserving failure dominance across whichever one failed.
    #
    # A run with a NULLABLE check_suite/app (GitHub's REST schema
    # documents both as required-but-nullable) has no COMPLETE
    # identity to prove ANY rerun lineage with -- not even with
    # another nullable-identity run of the same name -- so it is
    # always kept independent, identified by its own unique run id.
    # Only a run whose name, check_suite_id, AND app_id are ALL
    # present may ever be collapsed into another run.
    latest_by_identity: dict[tuple[Any, ...], CheckRun] = {}
    for run in runs:
        identity: tuple[Any, ...]
        if run.check_suite_id is not None and run.app_id is not None:
            identity = ("suite", run.name, run.check_suite_id, run.app_id)
        else:
            identity = ("run", run.run_id)
        current = latest_by_identity.get(identity)
        if current is None or run.run_id > current.run_id:
            latest_by_identity[identity] = run
    return tuple(latest_by_identity.values())


#: INFRA-550: the GitHub App whose check runs are a pull request's own
#: GitHub Actions workflow jobs (``on: pull_request``).
GITHUB_ACTIONS_APP_SLUG = "github-actions"


@dataclass(frozen=True, slots=True)
class NoPullRequestCheckRuns(CiCheck):
    """INFRA-550 (critic S3): a merged pull request's head has no counted
    GitHub Actions run. ``success`` only once the merge is old enough
    that runs would exist by now: the CI window keeps it ``nonterminal``
    until ``ci_window.PULL_REQUEST_NO_RUNS_GRACE`` after the merge was
    recorded, so a pull request merged before its runs were created is
    never resolved on an empty read."""


class GitHubPullRequestChecksAdapter(GitHubActionsStatusAdapter):
    """Classify a merged pull request's OWN GitHub Actions checks (INFRA-550).

    Some projects run their real test workflows only ``on: pull_request``
    (jo-loans' ``ci.yml``): after a merge the integration branch carries
    nothing but preview deployments, so the merge-sha read alone reports
    success while the merged PR's own checks were red. The merge window
    asks this adapter about the merged PR's HEAD sha (the ledger's
    ``candidate_sha``, the exact head GitHub merged) under the
    ``github_pull_request`` authority.

    Identical classification to :class:`GitHubActionsStatusAdapter`,
    except that only check runs published by the GitHub Actions app
    count -- other apps' runs on the PR head (CircleCI previews among
    them) belong to their own authority -- and a run whose name the
    project declared non-blocking (``ci_non_blocking_workflows``, the
    INFRA-509 operator rule for Mission Control previews) never counts,
    however it concluded.

    INFRA-550 correction ce026a94 packet 5, two exceptions so a merged
    pull request's row never stays unresolved forever:

    * zero counted runs (a ``paths-ignore`` or ``[skip ci]`` pull
      request) -> ``success`` (:class:`NoPullRequestCheckRuns`): this
      authority has nothing to observe, which is not a failure, and every
      other configured authority still judges the merge. The CI window
      applies it only after a grace period from the merge (critic S3). A
      stale ``head_sha`` result keeps it nonterminal.
    * ``action_required`` -> ``failure``: the pull request is already
      merged, so no approval can still run its checks; the merge is
      routed to CI repair like any other red check.
    """

    _failure_conclusions = _CHECK_RUN_FAILURE_CONCLUSIONS | frozenset(
        {"action_required"}
    )
    _nonterminal_conclusions: frozenset[str] = frozenset()

    def _no_runs(self, sha: str, ignored: int) -> CiCheck:
        if ignored:
            return super()._no_runs(sha, ignored)
        return NoPullRequestCheckRuns(
            outcome="success",
            reason=f"no GitHub Actions check runs for {sha}",
        )

    def _selected(self, repository: str, run: CheckRun) -> bool:
        del repository
        return run.app_slug == GITHUB_ACTIONS_APP_SLUG


def _parse_check_run(item: Any) -> CheckRun:
    if not isinstance(item, dict):
        raise GitHubError("check-run entry is not an object")
    run_id = item.get("id")
    if not isinstance(run_id, int) or isinstance(run_id, bool):
        raise GitHubError("check-run id is invalid")
    name = item.get("name")
    if not isinstance(name, str) or not name:
        raise GitHubError("check-run name is invalid")
    status = item.get("status")
    if status not in _CHECK_RUN_STATUSES:
        raise GitHubError(f"check-run status {status!r} is invalid")
    conclusion = item.get("conclusion")
    if conclusion is not None and not isinstance(conclusion, str):
        raise GitHubError("check-run conclusion is invalid")
    if status == "completed" and (
        conclusion is None
        or (
            conclusion not in _CHECK_RUN_FAILURE_CONCLUSIONS
            and conclusion not in _CHECK_RUN_SUCCESS_CONCLUSIONS
            and conclusion not in _CHECK_RUN_NONTERMINAL_CONCLUSIONS
        )
    ):
        raise GitHubError(f"check-run conclusion {conclusion!r} is unknown")
    html_url = item.get("html_url")
    if html_url is not None and not isinstance(html_url, str):
        raise GitHubError("check-run html_url is invalid")
    head_sha = item.get("head_sha")
    if not isinstance(head_sha, str) or _SHA_PATTERN.match(head_sha) is None:
        raise GitHubError("check-run head_sha is invalid")
    # INFRA-333 P1 correction: the rerun-dedup identity. GitHub's REST
    # schema documents both ``check_suite`` and ``app`` as
    # required-but-NULLABLE -- a completed run genuinely can report either
    # as JSON ``null`` (this is a real, documented shape, not a malformed
    # response) -- so ``None`` is accepted and carried through explicitly
    # rather than raising. A NON-null ``check_suite``/``app`` is still
    # parsed strictly and fails closed the same way ``head_sha`` does:
    # only an object with a valid own ``id`` is trusted, never defaulted.
    check_suite = item.get("check_suite")
    if check_suite is None:
        check_suite_id = None
    elif isinstance(check_suite, dict):
        raw_check_suite_id = check_suite.get("id")
        if not isinstance(raw_check_suite_id, int) or isinstance(
            raw_check_suite_id, bool
        ):
            raise GitHubError("check-run check_suite id is invalid")
        check_suite_id = raw_check_suite_id
    else:
        raise GitHubError("check-run check_suite is invalid")
    app = item.get("app")
    if app is None:
        app_id = None
        app_slug = None
    elif isinstance(app, dict):
        raw_app_id = app.get("id")
        if not isinstance(raw_app_id, int) or isinstance(raw_app_id, bool):
            raise GitHubError("check-run app id is invalid")
        app_id = raw_app_id
        raw_app_slug = app.get("slug")
        if raw_app_slug is not None and not isinstance(raw_app_slug, str):
            raise GitHubError("check-run app slug is invalid")
        app_slug = raw_app_slug
    else:
        raise GitHubError("check-run app is invalid")
    return CheckRun(
        name=name,
        status=status,
        conclusion=conclusion,
        run_id=run_id,
        html_url=html_url,
        head_sha=head_sha,
        check_suite_id=check_suite_id,
        app_id=app_id,
        app_slug=app_slug,
    )


def _response_message_text(payload: Any) -> str:
    """GitHub's own ``message`` for a refused call, or ``""``."""

    message = payload.get("message") if isinstance(payload, dict) else None
    return message if isinstance(message, str) else ""


def _response_message(payload: Any) -> str:
    """GitHub's own ``message`` for a refused call, for the wait reason."""

    message = _response_message_text(payload)
    return f" ({message})" if message else ""


def _is_pull_request_already_exists(payload: Any) -> bool:
    """Recognize GitHub's documented 422 "already exists" validation error.

    GitHub's create-pull-request 422 body is
    ``{"message": "Validation Failed", "errors": [{"message": "A pull "
    "request already exists for ..."}]}``; some responses instead carry
    the phrase directly on the top-level ``message``. Anything else --
    including a malformed or unrelated 422 -- is not recognized here and
    surfaces as an ordinary :class:`GitHubError` instead.
    """

    if not isinstance(payload, dict):
        return False
    message = payload.get("message")
    if isinstance(message, str) and "already exists" in message:
        return True
    errors = payload.get("errors")
    if isinstance(errors, list):
        for error in errors:
            if isinstance(error, dict) and "already exists" in str(
                error.get("message", "")
            ):
                return True
    return False


def _parse_pull_request(
    repository: str, payload: Any, *, enforce_repository: bool = True
) -> PullRequest:
    identity = _parse_common_identity(
        repository, payload, enforce_repository=enforce_repository
    )
    merged = payload.get("merged")
    if not isinstance(merged, bool):
        raise GitHubError("pull request merged flag is invalid")
    mergeable = payload.get("mergeable")
    if mergeable is not None and not isinstance(mergeable, bool):
        raise GitHubError("pull request mergeable flag is invalid")
    merge_commit_sha = payload.get("merge_commit_sha")
    if merge_commit_sha is not None and (
        not isinstance(merge_commit_sha, str)
        or _SHA_PATTERN.match(merge_commit_sha) is None
    ):
        raise GitHubError("pull request merge commit identity is invalid")
    return PullRequest(
        merged=merged,
        mergeable=mergeable,
        merge_commit_sha=merge_commit_sha,
        **identity,
    )


def _parse_pull_summary(repository: str, payload: Any) -> PullRequestSummary:
    return PullRequestSummary(**_parse_common_identity(repository, payload))


def _pull_author_and_title(payload: Any) -> tuple[str | None, str | None]:
    """INFRA-469 correction: ``user.login`` and ``title`` from one pull
    request payload, or ``None`` for either when GitHub's answer does not
    carry a well-formed value. Deliberately lenient -- a missing author
    fails the caller's ownership proof closed, it does not fail the read.
    """

    user = payload.get("user") if isinstance(payload, dict) else None
    login = user.get("login") if isinstance(user, dict) else None
    title = payload.get("title") if isinstance(payload, dict) else None
    return (
        login if isinstance(login, str) and login.strip() else None,
        title if isinstance(title, str) else None,
    )


def _parse_common_identity(
    repository: str, payload: Any, *, enforce_repository: bool = True
) -> dict[str, Any]:
    """Validate structural completeness and return the FULL identity.

    ``enforce_repository`` (default ``True``, unchanged for every
    existing caller -- ``get_pull_request``, ``list_open_pulls``, and
    ``discover_pull_request``, all reads scoped to one known repository)
    keeps the long-standing stale-response fail-closed check: a payload
    whose base repository differs from ``repository`` raises here.

    INFRA-381 correction af0d84c0 packet 5: ``create_pull_request``
    passes ``enforce_repository=False``. Structural validity (every
    field is present and well-formed) and requested-identity comparison
    (does the parsed identity actually match what was requested) are two
    different questions -- conflating them here made a STRUCTURALLY
    COMPLETE response naming a different (but well-formed) base
    repository indistinguishable from a payload that cannot prove any
    identity at all. Both raised the same generic ``GitHubError``, which
    ``create_pull_request`` then wrapped as
    :class:`GitHubMalformedPublicationResponse` -- an "outcome unknown"
    classification -- before its own explicit, definitive
    ``PullRequestPublicationMismatch`` comparison ever ran. With
    ``enforce_repository=False`` this function performs ONLY structural
    validation and always returns the payload's ACTUAL base repository
    (never the requested one), so a structurally complete but wrong
    repository flows through to that explicit comparison intact, where
    it is correctly classified as a definitive, durably-refusable
    mismatch instead of an unknown/attempted outcome.
    """

    if not isinstance(payload, dict):
        raise GitHubError("pull request payload is not an object")
    number = payload.get("number")
    if not isinstance(number, int) or isinstance(number, bool) or number < 1:
        raise GitHubError("pull request number is invalid")
    state = payload.get("state")
    if state not in ("open", "closed"):
        raise GitHubError(f"pull request state {state!r} is invalid")
    draft = payload.get("draft")
    if not isinstance(draft, bool):
        raise GitHubError("pull request draft flag is invalid")
    head = _require_side(payload, "head")
    base = _require_side(payload, "base")
    head_sha = payload["head"].get("sha")
    if not isinstance(head_sha, str) or _SHA_PATTERN.match(head_sha) is None:
        raise GitHubError("pull request head SHA is invalid")
    if enforce_repository and base["repo"] != repository:
        raise GitHubRepositoryMismatch(
            f"stale GitHub response: pull request belongs to another "
            f"repository ({base['repo']!r}, not the requested {repository!r})"
        )
    return {
        "repository": repository,
        "number": number,
        "state": state,
        "draft": draft,
        "head_sha": head_sha,
        "head_ref": head["ref"],
        "head_repository": head["repo"],
        "base_ref": base["ref"],
        "base_repository": base["repo"],
    }


def _require_side(payload: dict[str, Any], side: str) -> dict[str, str]:
    value = payload.get(side)
    if not isinstance(value, dict):
        raise GitHubError(f"pull request {side} is invalid")
    ref = value.get("ref")
    if not isinstance(ref, str) or _REF_PATTERN.match(ref) is None:
        raise GitHubError(f"pull request {side} ref is invalid")
    repo = value.get("repo")
    if not isinstance(repo, dict):
        raise GitHubError(f"pull request {side} repository is invalid")
    full_name = repo.get("full_name")
    if not isinstance(full_name, str) or _REPOSITORY_PATTERN.match(full_name) is None:
        raise GitHubError(f"pull request {side} repository is invalid")
    return {"ref": ref, "repo": full_name}


def _require_repository(value: str) -> None:
    if _REPOSITORY_PATTERN.match(value) is None:
        raise GitHubError("repository must be a safe owner/name identifier")


def _require_number(value: int) -> None:
    if not isinstance(value, int) or isinstance(value, bool) or value < 1:
        raise GitHubError("pull request number must be a positive integer")


def _require_sha(value: str) -> None:
    if not isinstance(value, str) or _SHA_PATTERN.match(value) is None:
        raise GitHubError("expected head must be a full lowercase hexadecimal SHA")


def _require_ref(value: str, label: str) -> None:
    if not isinstance(value, str) or _REF_PATTERN.match(value) is None or ".." in value:
        raise GitHubError(f"{label} contains unsafe characters")
