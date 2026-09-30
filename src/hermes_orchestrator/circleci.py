"""Strict, bounded CircleCI v2 reads for merge reconciliation.

This surface is read-only and event-driven: it is invoked exactly once per
eligible candidate intake boundary by the merge window. Nothing here polls,
sleeps, or watches a pipeline to completion, and no response is ever
interpreted optimistically as success.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any, Protocol

import httpx

_SLUG_PATTERN = re.compile(
    r"^(gh|bb)/[A-Za-z0-9][A-Za-z0-9._-]*/[A-Za-z0-9][A-Za-z0-9._-]*$"
)
_UUID_PATTERN = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$"
)
_SHA_PATTERN = re.compile(r"^[0-9a-f]{40}$")
_BRANCH_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]*$")

PIPELINE_STATES = frozenset(
    {"created", "errored", "setup-pending", "setup", "pending"}
)
WORKFLOW_SUCCESS = frozenset({"success"})
WORKFLOW_FAILURE = frozenset({"failed", "error", "canceled", "unauthorized"})
WORKFLOW_NONTERMINAL = frozenset({"running", "on_hold", "failing", "not_run"})
WORKFLOW_STATUSES = WORKFLOW_SUCCESS | WORKFLOW_FAILURE | WORKFLOW_NONTERMINAL
_JOB_FAILURE = frozenset(
    {"failed", "error", "canceled", "unauthorized", "infrastructure_fail",
     "timedout"}
)
#: The one job status that names work that was STOPPED rather than work
#: that produced a failing verdict. CircleCI cancels a job when its
#: workflow is cancelled, when a newer pipeline auto-cancels the previous
#: one on the same branch, or when a person cancels it; in none of those
#: does the job report that the code is bad. Kept as its own name (rather
#: than inlined) because both the workflow-level and the job-level rules
#: below have to agree on exactly which statuses mean "stopped".
_JOB_CANCELLED = frozenset({"canceled"})
# Terminal job failure statuses that must surface even while their workflow
# is on_hold or canceled behind a pending/held approval: a job that already
# ran and failed is actionable now regardless of what the approval does.
#
# INFRA-333 P3 correction: this used to be a narrower frozenset that
# dropped "canceled" and "unauthorized", so an on_hold workflow with a
# held approval plus one of those two non-approval job statuses was
# neither `held_failing` here nor `manual_hold_success` (which requires
# every actionable job to be success/blocked/not_run) -- it fell through
# both classifications and the merged item never resolved.
#
# INFRA-446 correction: "canceled" is taken back out, and the
# fall-through INFRA-333 P3 closed is closed the OTHER way instead -- by
# accepting a cancelled job in `_HOLD_SUCCESS_JOB_STATUSES` below, so
# nothing falls between the two classifications either way. The evidence:
# pr2-reboot merge dac8061bf70f (PR #3698) and again 587ae98ec03f (PR
# #3714) recorded `ci_merge_ledger.state = failed` with reason "workflow
# Preview Deployment (Platform) canceled" on a pipeline whose ONLY
# non-success jobs were an unapproved manual gate (`Approve Reset Preview
# DB`) and the preview job that gate blocks, cancelled the moment the
# NEXT merge's pipeline started. Each false failure sent the Builder a
# correction with nothing to fix and occupied the unresolved-merge
# window. A cancelled job never ran to a verdict, so it is not
# "already actionable regardless of the hold"; the other five statuses
# still are, and are unchanged.
_HELD_FAILURE_STATUSES = _JOB_FAILURE - _JOB_CANCELLED
#: Actionable (non-approval) job statuses that do not stop a held or
#: cancelled workflow from classifying as a non-failure: nothing here
#: reports a failing verdict. ``blocked``/``not_run`` are jobs the hold
#: kept from starting; ``canceled`` (INFRA-446) is a job that was
#: stopped, which is the same "no verdict" fact one step later.
_HOLD_SUCCESS_JOB_STATUSES = frozenset(
    {"success", "blocked", "not_run", *_JOB_CANCELLED}
)
#: Non-terminal actionable job statuses: the job has reported no verdict
#: at all yet, because it is still going, has not been picked up, or is
#: waiting behind a gate. ``not_run`` is deliberately NOT here -- it is
#: terminal ("this job never will run") and already sits in
#: :data:`_HOLD_SUCCESS_JOB_STATUSES`.
_JOB_NONTERMINAL = frozenset(
    {"running", "queued", "not_running", "on_hold"}
)
#: INFRA-446 correction 850aca1f. The POSITIVE list the cancelled-workflow
#: rule decides on: a cancelled workflow is not a failure only when EVERY
#: actionable job ended in one of these statuses. Anything else keeps the
#: cancelled workflow a failure -- including every terminal non-passing
#: CircleCI job status, whether or not this module has ever named it.
#:
#: This replaces a DENY-list ("no actionable job is in
#: :data:`_HELD_FAILURE_STATUSES`"), which classified as not-a-failure
#: every status nobody had thought to enumerate. ``terminated-unknown``
#: -- CircleCI's terminal "the job died and the platform cannot say why"
#: verdict -- was exactly such a status: absent from :data:`_JOB_FAILURE`
#: and therefore from :data:`_HELD_FAILURE_STATUSES`, so a cancelled
#: workflow whose only actionable job ended ``terminated-unknown``
#: classified ``success | no workflow failed (1 canceled without a failed
#: job)`` instead of the failure it is on the base tree. A positive list
#: cannot be outrun by a status this module does not know: the default
#: for an unknown terminal status is now "failure", the fail-closed
#: direction.
#:
#: The one deliberate fail-OPEN element is :data:`_JOB_NONTERMINAL`
#: (critique F11, unchanged by this correction): a cancel propagates from
#: the workflow row to its job rows with a lag, so a job snapshot taken
#: mid-cancel still shows ``running``/``queued``/``not_running``/
#: ``on_hold``. Calling those a failure writes a durable ``failed`` row
#: and a Builder correction for a race, which is the exact bug INFRA-446
#: removes. None of the four is a verdict about the merged code.
_CANCELLED_NO_FAILURE_JOB_STATUSES = (
    _HOLD_SUCCESS_JOB_STATUSES | _JOB_NONTERMINAL
)
#: The evidence label one cancelled-without-a-failed-job workflow
#: carries, and the exact phrase :func:`reason_names_a_stopped_workflow`
#: and the ledger re-classification (``ci_window``) speak about.
CANCELLED_NO_FAILURE_LABEL = "canceled without a failed job"

#: INFRA-509: the evidence label one workflow named in the project's
#: configured ``ci_non_blocking_workflows`` carries when it is the reason
#: a pipeline still settles as succeeded. Deliberately NOT part of the
#: ``reason_names_a_stopped_workflow`` vocabulary the CI-repair custody
#: flow (``ci_window``) reads for a corrective-PR binding: a non-blocking
#: workflow failure is never a stopped/cancelled-workflow repair case --
#: it settles immediately with no correction and nothing to repair.
NON_BLOCKING_WORKFLOW_LABEL = "non-blocking workflow"

#: Recorded ``ci_merge_ledger.reason`` values that name a CANCELLED
#: terminal status. Every reason this adapter writes for a failure ends
#: in the deciding status -- ``"workflow <name> canceled"``, or
#: ``"workflow <name> <status> held a failed job <job> <status>"`` -- so
#: a trailing cancelled token is exactly "the thing that decided this
#: row was cancelled". Both spellings are accepted because CircleCI
#: writes ``canceled`` and GitHub writes ``cancelled``. A reason whose
#: trailing status was truncated away by ``sanitize_text`` simply does
#: not match, and the row stays failed until a person looks -- the
#: fail-closed direction.
_CANCELLED_REASON_PATTERN = re.compile(r"(?i)(?:canceled|cancelled)$")


# Evidence lines carry stable-length pipeline/workflow ids alongside a
# remote-controlled name already capped at 120 chars, so they get a wider
# bound than the default so the trailing status is never truncated away.
_EVIDENCE_LIMIT = 280


class CircleCiError(RuntimeError):
    """Raised when CircleCI state cannot be established deterministically."""


class CircleCiHistoryExhausted(CircleCiError):
    """Raised when the page bound exhausts before an exact-revision match.

    Pipelines are paged newest-first and paging stops as soon as a page
    contains the exact revision. If the bound is reached first, a
    continuation is left unread and the caller must surface this as an
    actual observation error rather than silently treating the revision
    as having no pipeline.
    """

    def __init__(
        self,
        project_slug: str,
        branch: str,
        revision: str,
        pages_fetched: int,
        *,
        page_token: str,
    ) -> None:
        self.project_slug = project_slug
        self.branch = branch
        self.revision = revision
        self.pages_fetched = pages_fetched
        #: INFRA-333 P4: the exact ``next_page_token`` the exhausted
        #: attempt left unread. A caller that persists this durably (see
        #: ``ci_window.CiWindow.lookup_continuation``) can resume paging
        #: from exactly here on the next attempt instead of restarting at
        #: page 1 -- the fix for a revision that never surfaces because it
        #: always sits one page past the bound.
        self.page_token = page_token
        super().__init__(
            "CircleCI pipeline history exhausted for project "
            f"{project_slug} branch {branch} revision {revision[:12]} "
            f"after {pages_fetched} pages with a continuation remaining"
        )


@dataclass(frozen=True, slots=True)
class CircleCiResponse:
    """One transport-level CircleCI response."""

    status: int
    payload: Any


class CircleCiTransport(Protocol):
    """Narrow injected REST boundary with bounded timeouts."""

    def request(
        self,
        method: str,
        path: str,
        *,
        query: Mapping[str, str] | None = None,
    ) -> CircleCiResponse: ...


class HttpxCircleCiTransport:
    """HTTPS transport for circleci.com/api/v2 with a bounded timeout.

    The token is sent per request and never stored anywhere else, logged,
    or echoed into errors.
    """

    def __init__(
        self,
        token: str,
        *,
        client: httpx.Client | None = None,
        timeout: float = 10.0,
    ) -> None:
        if not token:
            raise ValueError("CircleCI token is required")
        if timeout <= 0:
            raise ValueError("timeout must be positive")
        self._token = token
        self._client = client
        self._timeout = timeout

    def request(
        self,
        method: str,
        path: str,
        *,
        query: Mapping[str, str] | None = None,
    ) -> CircleCiResponse:
        owns_client = self._client is None
        client = self._client or httpx.Client(
            base_url="https://circleci.com/api/v2", timeout=self._timeout
        )
        try:
            response = client.request(
                method,
                path,
                params=dict(query) if query is not None else None,
                headers={
                    "Circle-Token": self._token,
                    "Accept": "application/json",
                },
                timeout=self._timeout,
            )
        except (httpx.HTTPError, OSError) as error:
            # Normalize unavailability to an identity-free error: no URL,
            # token, or response fragments may leak into diagnostics.
            raise CircleCiError(
                "CircleCI transport request failed: "
                f"{type(error).__name__}"
            ) from error
        finally:
            if owns_client:
                client.close()
        try:
            payload = response.json()
        except ValueError:
            payload = None
        return CircleCiResponse(response.status_code, payload)


@dataclass(frozen=True, slots=True)
class Pipeline:
    """One validated pipeline bound to an exact revision and branch."""

    id: str
    number: int
    state: str
    created_at: str
    revision: str
    branch: str


@dataclass(frozen=True, slots=True)
class Workflow:
    """One validated workflow bound to its exact pipeline."""

    id: str
    name: str
    status: str
    pipeline_id: str


@dataclass(frozen=True, slots=True)
class Job:
    """One validated job inside a workflow."""

    name: str
    status: str
    job_number: int | None
    kind: str | None


@dataclass(frozen=True, slots=True)
class CiCheck:
    """The classified CI outcome for exactly one merged commit.

    ``outcome`` is ``success`` only when every workflow of the newest
    pipeline for the exact revision succeeded, ``failure`` when any workflow
    terminally failed, and ``nonterminal`` otherwise — including missing
    pipelines and anything ambiguous. Evidence lines contain only pipeline
    numbers, workflow/job names, and statuses; never credentials.
    """

    outcome: str
    reason: str
    evidence: tuple[str, ...] = field(default=())
    run_url: str | None = field(default=None)


class CircleCiClient:
    """Bounded strict reads of pipelines, workflows, and jobs."""

    def __init__(
        self, *, transport: CircleCiTransport, max_pages: int = 30
    ) -> None:
        if max_pages < 1:
            raise ValueError("max_pages must be positive")
        self._transport = transport
        self._max_pages = max_pages

    def pipelines_for_sha(
        self,
        project_slug: str,
        *,
        branch: str,
        revision: str,
        start_page_token: str | None = None,
        max_pages: int | None = None,
    ) -> tuple[Pipeline, ...]:
        """List pipelines on one branch whose revision is exactly ``revision``.

        CircleCI returns pipelines newest-first, so paging stops at the
        first page that contains a match for the exact revision: the
        newest pipeline for that revision — the one the adapter classifies
        — is on that page, and every match on that page is collected.
        Non-matching pipelines gathered from earlier pages are never
        returned. Every item on every fetched page is strictly validated
        and any malformed or stale entry fails closed. If the page bound
        is exhausted before any match while a continuation still remains,
        ``CircleCiHistoryExhausted`` is raised instead of treating the
        revision as having no pipeline.

        INFRA-333 P4: ``start_page_token``, when given, resumes paging
        from exactly that CircleCI page token instead of page 1 -- the
        exact continuation a prior ``CircleCiHistoryExhausted`` carried.
        Without it, a revision that always sits one page past the bound
        (e.g. page 31 of a 30-page bound) would have every settlement
        retry re-fetch and discard the same first 30 pages forever and
        never converge.

        INFRA-333 P2: ``max_pages``, when given, further bounds THIS
        attempt to ``min(max_pages, self._max_pages)`` -- never higher
        than the client's own configured per-attempt bound, only lower.
        A caller enforcing a CUMULATIVE, multi-attempt ceiling (see
        ``ci_window.CiWindow``'s ``ci_lookup_max_pages``) passes the
        exact remaining budget here so one attempt can never fetch more
        pages than that remaining budget allows, regardless of how large
        this client's own per-attempt ``max_pages`` is configured.
        """

        _require_slug(project_slug)
        _require_branch(branch)
        _require_sha(revision)
        if max_pages is not None and max_pages < 1:
            raise ValueError("max_pages override must be positive")
        effective_max_pages = (
            self._max_pages
            if max_pages is None
            else min(max_pages, self._max_pages)
        )
        label = "pipeline list"
        path = f"/project/{project_slug}/pipeline"
        page_token: str | None = start_page_token
        for _ in range(effective_max_pages):
            query: dict[str, str] = {"branch": branch}
            if page_token is not None:
                query["page-token"] = page_token
            response = self._transport.request("GET", path, query=query)
            page_items, page_token = _parse_page(response, label)
            pipelines = [
                _parse_pipeline(item, expected_branch=branch)
                for item in page_items
            ]
            matches = tuple(
                pipeline for pipeline in pipelines if pipeline.revision == revision
            )
            if matches:
                return matches
            if not page_token:
                # Paging reached the end of history without a match: there
                # genuinely is no pipeline for this revision on this
                # branch, not an exhausted bound.
                return ()
        raise CircleCiHistoryExhausted(
            project_slug,
            branch,
            revision,
            effective_max_pages,
            page_token=page_token,
        )

    def workflows_for_pipeline(self, pipeline_id: str) -> tuple[Workflow, ...]:
        """List all of one pipeline's workflows with strict identity echoes."""

        _require_uuid(pipeline_id, "pipeline id")
        items = self._fetch_complete(
            f"/pipeline/{pipeline_id}/workflow", "workflow list"
        )
        return tuple(
            _parse_workflow(item, expected_pipeline=pipeline_id)
            for item in items
        )

    def jobs_for_workflow(self, workflow_id: str) -> tuple[Job, ...]:
        """List all of one workflow's jobs for failure evidence."""

        _require_uuid(workflow_id, "workflow id")
        items = self._fetch_complete(f"/workflow/{workflow_id}/job", "job list")
        return tuple(_parse_job(item) for item in items)

    def _fetch_complete(
        self,
        path: str,
        label: str,
        *,
        base_query: Mapping[str, str] | None = None,
    ) -> list[Any]:
        """Fetch a complete bounded snapshot of one paginated collection.

        If the page bound is exhausted while a continuation token remains,
        the snapshot is incomplete and this fails closed: partial data must
        never be interpreted — a hidden later page could contain a failed
        workflow or a newer pipeline.
        """

        items: list[Any] = []
        page_token: str | None = None
        for _ in range(self._max_pages):
            query: dict[str, str] = dict(base_query) if base_query else {}
            if page_token is not None:
                query["page-token"] = page_token
            response = self._transport.request(
                "GET", path, query=query or None
            )
            page_items, page_token = _parse_page(response, label)
            items.extend(page_items)
            if not page_token:
                return items
        raise CircleCiError(
            f"CircleCI {label} page bound exhausted with a continuation "
            "remaining; snapshot is incomplete"
        )


class CircleCiStatusAdapter:
    """Classify one merged commit's CI outcome from bounded strict reads.

    Two non-success workflow statuses classify as NON-FAILURES, both only
    on a COMPLETE job snapshot (an unreadable one keeps the old verdict):

    * ``on_hold`` behind a pending/held approval whose every actionable
      job is success/blocked/not_run/canceled -- "manual hold success";
    * ``canceled`` whose every actionable job is in
      :data:`_CANCELLED_NO_FAILURE_JOB_STATUSES` --
      :data:`CANCELLED_NO_FAILURE_LABEL` (INFRA-446). A cancelled
      workflow stopped; it never decided anything about the merged code.
      A cancelled workflow that carries a job which ran to any terminal
      non-passing status is a failure exactly as before.

    A THIRD, unconditional non-failure: a workflow whose exact
    ``Workflow.name`` the project has declared in ``non_blocking_
    workflows`` (INFRA-509) is never a failure regardless of its status
    or its jobs -- unlike the two cases above, no job evidence is ever
    read for it.
    """

    def __init__(
        self,
        client: CircleCiClient,
        *,
        non_blocking_workflows: Callable[[str], frozenset[str]] | None = None,
    ) -> None:
        self._client = client
        # INFRA-509 critique F2: resolved HERE, by this adapter, from the
        # exact ``project_slug`` every caller already passes to
        # ``check()`` -- ``ci_window.CiWindow`` (both the ordinary
        # reconciliation and the stopped-failure re-read),
        # ``merge.CiStatusEvidence`` (the pr2 founding-aggregate/
        # corrective-PR gate), and ``reconcile.CircleCiKnownState`` all
        # share this ONE shape with zero caller-side changes, rather than
        # each caller threading its own per-call keyword (and each
        # needing its own test double compatibility probe).
        self._non_blocking_workflows = (
            non_blocking_workflows
            if non_blocking_workflows is not None
            else (lambda _: frozenset())
        )

    def check(
        self,
        project_slug: str,
        branch: str,
        merge_sha: str,
        *,
        start_page_token: str | None = None,
        max_pages: int | None = None,
    ) -> CiCheck:
        # INFRA-333 P4: forwarded straight through to the client so a
        # caller holding a durable continuation (``ci_window.CiWindow``)
        # can resume an exact-revision search instead of restarting it.
        # ``None`` (the default) is page 1, unchanged from before.
        #
        # INFRA-333 P2: ``max_pages``, when given, forwards straight
        # through as this ONE attempt's remaining-budget override, so a
        # caller enforcing a cumulative ceiling can never overshoot it
        # regardless of this client's own configured per-attempt bound.
        non_blocking_names = self._non_blocking_workflows(project_slug)
        pipelines = self._client.pipelines_for_sha(
            project_slug,
            branch=branch,
            revision=merge_sha,
            start_page_token=start_page_token,
            max_pages=max_pages,
        )
        if not pipelines:
            return CiCheck(
                outcome="nonterminal",
                reason="no pipeline found for the merge commit",
            )
        newest = max(pipelines, key=lambda item: item.created_at)
        run_url = _pipeline_run_url(project_slug, newest)
        if newest.state == "errored":
            # A terminally errored pipeline (e.g. broken configuration)
            # never produces workflows; treating it as pending would hold
            # the window open forever without a correction.
            return CiCheck(
                outcome="failure",
                reason=sanitize_text(
                    f"pipeline {newest.number} errored before workflows ran"
                ),
                evidence=(
                    sanitize_text(
                        f"pipeline {newest.number} ({newest.id}) state "
                        "errored (configuration or setup error)"
                    ),
                ),
                run_url=run_url,
            )
        workflows = self._client.workflows_for_pipeline(newest.id)
        if not workflows:
            return CiCheck(
                outcome="nonterminal",
                reason=f"pipeline {newest.number} has no workflows yet",
                run_url=run_url,
            )
        manual_hold_success: set[str] = set()
        cancelled_no_failure: set[str] = set()
        held_failing: dict[str, tuple[Job, ...]] = {}
        jobs_by_workflow: dict[str, tuple[Job, ...]] = {}
        for workflow in workflows:
            if workflow.name in non_blocking_names:
                # INFRA-509 critique F1: a workflow the project has
                # declared non-blocking is excluded from EVERY job-level
                # classification below, not just the terminal-status
                # check further down -- otherwise a listed workflow that
                # is canceled after a failed job (CircleCI auto-cancels
                # the previous merge's preview when the next merge
                # lands, INFRA-446) or on_hold behind a failed job would
                # still land in ``held_failing`` and be reported as a
                # failure regardless of the declaration. The workflow-
                # level name match is the whole rule; no job evidence is
                # ever consulted for it.
                continue
            if workflow.status not in {"on_hold", "canceled"}:
                continue
            try:
                jobs = self._client.jobs_for_workflow(workflow.id)
            except CircleCiError:
                # A canceled workflow remains a failure without complete job
                # evidence. An on-hold workflow remains nonterminal.
                continue
            jobs_by_workflow[workflow.id] = jobs
            actionable = tuple(job for job in jobs if job.kind != "approval")
            failed_actionable = tuple(
                job for job in actionable if job.status in _HELD_FAILURE_STATUSES
            )
            if failed_actionable:
                # A pending or held approval must never hide a terminally
                # failed job that already ran: the failure is actionable
                # now, independent of whatever the approval later does.
                held_failing[workflow.id] = failed_actionable
                continue
            if (
                workflow.status == "canceled"
                and actionable
                and all(
                    job.status in _CANCELLED_NO_FAILURE_JOB_STATUSES
                    for job in actionable
                )
            ):
                # INFRA-446: a cancelled workflow whose COMPLETE job
                # snapshot (fetched above; an unreadable one already
                # `continue`d and stays a failure) shows every actionable
                # job in a passing or verdict-free state stopped without
                # ever deciding anything about the code. Recording that
                # as a failed
                # merge sends the Builder a correction with nothing to
                # fix and occupies the unresolved-merge window. This is
                # the workflow-level twin of the job-level rule above,
                # and it deliberately does NOT require a held approval:
                # CircleCI auto-cancels the previous merge's preview
                # workflow when the next merge lands, which produces a
                # cancelled workflow with no approval job at all.
                #
                # Correction 850aca1f: the test is a POSITIVE list
                # (:data:`_CANCELLED_NO_FAILURE_JOB_STATUSES`), the same
                # shape the manual-hold twin below has always used, not
                # the deny-list "no job in `_HELD_FAILURE_STATUSES`" this
                # branch first shipped with. The deny-list could only
                # exclude statuses somebody had enumerated, and
                # `terminated-unknown` -- a terminal CircleCI job status
                # that is not a pass -- was not one of them, so such a
                # workflow classified success here while the base tree
                # called it a failure.
                #
                # Critique F3: it DOES require at least one actionable
                # (non-approval) job, exactly like the manual-hold twin
                # below. "No job failed" is a claim about job-level
                # evidence, and a workflow auto-cancelled BEFORE its jobs
                # were created reports an EMPTY job list -- not a list of
                # cancelled jobs. An empty snapshot is not a complete one
                # in any useful sense, so a cancelled workflow with zero
                # actionable jobs falls through to the ordinary
                # ``WORKFLOW_FAILURE`` classification and stays a
                # failure: the same fail-closed direction as an
                # unreadable job list, and the CircleCI form of the
                # September-14 hole (a required workflow cancelled
                # before it ran must never be called green).
                cancelled_no_failure.add(workflow.id)
                continue
            held_approval = any(
                job.kind == "approval" and job.status in {"on_hold", "canceled"}
                for job in jobs
            )
            if (
                held_approval
                and actionable
                and all(
                    job.status in _HOLD_SUCCESS_JOB_STATUSES
                    for job in actionable
                )
            ):
                manual_hold_success.add(workflow.id)

        # INFRA-509: a workflow the project has explicitly declared
        # non-blocking by name is folded in exactly like the two sets
        # above -- whatever its non-success terminal status, it is never
        # a failure of the merged code and never holds the pipeline
        # open. Unlike ``manual_hold_success``/``cancelled_no_failure``
        # this needs no job-level evidence: the workflow-level name
        # match is the whole rule (see the loop above, which never even
        # fetches such a workflow's jobs).
        #
        # Critique F4: a listed workflow that actually SUCCEEDED is
        # deliberately excluded here -- it contributes nothing to this
        # set, so an all-green pipeline (every workflow, listed or not,
        # in ``WORKFLOW_SUCCESS``) still reads "all workflows succeeded"
        # rather than a non-blocking note that names nothing relevant.
        project_non_blocking = {
            workflow.id
            for workflow in workflows
            if workflow.name in non_blocking_names
            and workflow.status not in WORKFLOW_SUCCESS
        }

        # All three sets name workflows whose non-success terminal status
        # is not a failure of the merged code; they differ only in the
        # evidence label they carry (see below), never in how the three
        # classifications below treat them.
        non_blocking = manual_hold_success | cancelled_no_failure | project_non_blocking
        failed = tuple(
            workflow
            for workflow in workflows
            if (
                workflow.status in WORKFLOW_FAILURE
                and workflow.id not in non_blocking
            )
            or workflow.id in held_failing
        )
        if failed:
            evidence: list[str] = []
            for workflow in failed:
                evidence.append(
                    _pipeline_workflow_evidence(newest, workflow, workflow.status)
                )
                jobs = jobs_by_workflow.get(workflow.id)
                if jobs is None:
                    try:
                        jobs = self._client.jobs_for_workflow(workflow.id)
                    except CircleCiError:
                        jobs = None
                if jobs is None:
                    # Incomplete evidence must never suppress a terminal
                    # failure verdict from the complete workflow snapshot.
                    evidence.append("job details unavailable")
                    continue
                for job in jobs:
                    # Correction 850aca1f: the second clause is the
                    # evidence twin of the positive list above. A job
                    # status this module does not know (`terminated-
                    # unknown` before this correction) is absent from
                    # `_JOB_FAILURE`, so without it the deciding job
                    # would be missing from the durable packet -- and
                    # `packet_evidence_proves_no_job_failed`, which can
                    # only read what the packet recorded, would later
                    # "prove" this failure was a cancellation with no
                    # failed job and restore it. Listing every job that
                    # is not in the verdict-free set keeps that offline
                    # proof fail-closed. `canceled` is in BOTH sets and
                    # is still listed, unchanged, by the first clause.
                    if (
                        job.status in _JOB_FAILURE
                        or job.status
                        not in _CANCELLED_NO_FAILURE_JOB_STATUSES
                    ):
                        evidence.append(_job_evidence(job))
            primary = failed[0]
            primary_hold = held_failing.get(primary.id)
            if primary_hold and primary.status not in WORKFLOW_FAILURE:
                failed_job = primary_hold[0]
                reason = sanitize_text(
                    f"workflow {sanitize_text(primary.name, 120)} "
                    f"{primary.status} held a failed job "
                    f"{sanitize_text(failed_job.name, 120)} "
                    f"{failed_job.status}"
                )
            else:
                reason = sanitize_text(
                    f"workflow {sanitize_text(primary.name, 120)} "
                    f"{primary.status}"
                )
            return CiCheck(
                outcome="failure",
                reason=reason,
                evidence=tuple(evidence),
                run_url=run_url,
            )
        if all(
            workflow.status in WORKFLOW_SUCCESS or workflow.id in non_blocking
            for workflow in workflows
        ):
            evidence = tuple(
                _pipeline_workflow_evidence(
                    newest,
                    workflow,
                    _non_blocking_label(
                        workflow,
                        manual_hold_success,
                        cancelled_no_failure,
                        project_non_blocking,
                    ),
                )
                for workflow in workflows
            )
            # INFRA-446: a pipeline that resolves only because a
            # cancelled workflow carried no failed job must not record
            # "all workflows succeeded" in the durable ledger -- that
            # exact reason is what an operator reads back to tell a
            # green pipeline from a stopped one. The manual-hold-success
            # wording is deliberately left unchanged.
            #
            # INFRA-509: a settlement carried only by a declared
            # non-blocking workflow gets the same treatment -- the note
            # names the count so an operator reads back exactly why a
            # pipeline with a failed/non-green workflow still settled.
            notes: list[str] = []
            if cancelled_no_failure:
                notes.append(
                    f"{len(cancelled_no_failure)} {CANCELLED_NO_FAILURE_LABEL}"
                )
            if project_non_blocking:
                notes.append(
                    f"{len(project_non_blocking)} {NON_BLOCKING_WORKFLOW_LABEL}"
                )
            return CiCheck(
                outcome="success",
                reason=(
                    "all workflows succeeded"
                    if not notes
                    else sanitize_text(f"no workflow failed ({', '.join(notes)})")
                ),
                evidence=evidence,
                run_url=run_url,
            )
        pending = next(
            workflow
            for workflow in workflows
            if workflow.status not in WORKFLOW_SUCCESS
            and workflow.id not in non_blocking
        )
        return CiCheck(
            outcome="nonterminal",
            reason=sanitize_text(
                f"workflow {sanitize_text(pending.name, 120)} {pending.status}"
            ),
            run_url=run_url,
        )


# Credential-shaped key/value content that must never be persisted or
# displayed, however it arrives inside remote-controlled names or reasons.
# An Authorization value is opaque: schemes are multi-token and cannot be
# enumerated or parsed safely (Digest carries realm/nonce/response pairs,
# custom schemes carry arbitrary payloads), so everything from the
# Authorization key through the end of the untrusted field is redacted.
# Callers therefore sanitize each remote-controlled name as its own field
# before composing trusted context around it.
_AUTHORIZATION_PATTERN = re.compile(r"(?i)\bauthorization\b\s*[:=].*")
# Non-Authorization credential keys carry single-token values; a leading
# scheme word (e.g. "token: Bearer x") is consumed with its payload.
_AUTH_SCHEMES = (
    "basic|bearer|concealed|digest|dpop|gnap|hoba|mutual|negotiate|ntlm|"
    "oauth|privatetoken|scram-sha-1|scram-sha-256|vapid|aws4-hmac-sha256"
)
_SECRET_PATTERN = re.compile(
    r"(?i)(?:\b(?:circle-token|x-api-key|api[-_]?key|token|"
    r"secret|password|passwd)\b\s*[:=]\s*(?:(?:" + _AUTH_SCHEMES + r")\s+)?"
    r"\S+|\bbearer\s+\S+)"
)


def sanitize_text(value: str, limit: int = 200) -> str:
    """Normalize untrusted text to bounded, printable, credential-free text.

    Control characters (including newlines and tabs) become spaces, runs of
    whitespace collapse, credential-shaped content is redacted, and the
    result is truncated to ``limit``. An Authorization field is treated as
    opaque: everything from the key through the end of this field is
    redacted, because scheme payloads (Basic, Digest parameter lists,
    custom schemes) cannot be parsed safely. Other credential keys
    (Circle-Token, token/secret/password/API-key forms, bare bearer; case
    insensitive) redact their single value. Used for every CI-provided
    name or reason before it enters persisted evidence or any display
    path; callers compose trusted context around already-sanitized fields
    so safe actionable names and statuses are kept.
    """

    cleaned = "".join(ch if ch.isprintable() else " " for ch in value)
    cleaned = " ".join(cleaned.split())
    cleaned = _AUTHORIZATION_PATTERN.sub("[redacted]", cleaned)
    cleaned = _SECRET_PATTERN.sub("[redacted]", cleaned)
    if len(cleaned) > limit:
        cleaned = cleaned[: limit - 1] + "…"
    return cleaned or "unavailable"


def _pipeline_run_url(project_slug: str, pipeline: Pipeline) -> str:
    """Build the CircleCI dashboard URL for one already-validated pipeline.

    ``project_slug`` and the pipeline's number are both strictly validated
    identity fields (never remote-controlled free text), so this never
    carries a credential or token.
    """

    return f"https://app.circleci.com/pipelines/{project_slug}/{pipeline.number}"


def reason_names_a_stopped_workflow(reason: str | None) -> bool:
    """True when a recorded CI failure reason was decided by a CANCELLATION.

    A cheap, purely local precondition -- never a verdict. It only says
    a stored ``failed`` ledger row is a CANDIDATE for INFRA-446's
    re-classification; the verdict is always a fresh read of the same CI
    authority through :meth:`CircleCiStatusAdapter.check`, which is what
    proves no job in the pipeline actually failed.
    """

    return bool(_CANCELLED_REASON_PATTERN.search((reason or "").strip()))


#: The two prefixes ``ci_window._failure_packet`` has ever composed in
#: front of a packet's first evidence line: the current
#: ``"<provider label> merge <sha>: "`` and the pre-INFRA-333
#: ``"merge <sha>: "``. Stripped before a segment is parsed so the first
#: line is read by exactly the same rule as every later one.
_PACKET_EVIDENCE_PREFIX = re.compile(r"^.*?\bmerge\s+[0-9a-fA-F]{7,40}:\s*")
#: ``_pipeline_workflow_evidence``: ``pipeline <n> [(<id>)] workflow
#: <name> [(<id>)] <status>``. The name is remote-controlled and contains
#: spaces and parentheses ("Preview Deployment (Platform)"), so the
#: status is taken as the LAST token and never parsed out of the name.
_PACKET_WORKFLOW_LINE = re.compile(
    r"^(?:pipeline\s+\S+\s+(?:\([^)]*\)\s+)?)?workflow\s+\S.*?\s+(\S+)$"
)
#: ``_job_evidence``: ``job <name> [(<number>)] <status>``.
_PACKET_JOB_LINE = re.compile(r"^job\s+\S.*?\s+(\S+)$")


def packet_evidence_proves_no_job_failed(evidence: str | None) -> bool:
    """True when a RETAINED failure packet's evidence itself proves the
    recorded failure was a cancellation with no failed job.

    INFRA-446 critique F2. ``_supersede_failure_with_newer_head`` moves a
    false ``failed`` row to ``corrected`` as soon as the next merge lands
    on the branch, which on the live database usually happens before
    ``ci-settle`` reaches it. Such a row can no longer be re-read (it is
    not ``failed`` any more, and its pipeline has long since been
    superseded), but the packet the failure wrote is deliberately kept
    (:meth:`CiWindow.resolve_stopped_failure_in`), and that packet
    records the exact job-level snapshot the classification was made
    from. This applies the SAME rule :meth:`CircleCiStatusAdapter.check`
    applies live -- "every non-success workflow is cancelled and no
    actionable job ran to a failing verdict" -- to that preserved
    evidence, so an escalation raised on a false failure can still be
    undone. It is never used to move a ledger row; only to decide
    whether a Builder is still owed a correction.

    Fail-closed on anything it cannot read completely: evidence that was
    truncated by ``sanitize_text``, a line whose shape it does not
    recognise (``"job details unavailable"`` included), a workflow whose
    recorded status is not a cancellation, a job whose recorded status is
    not one of :data:`_HOLD_SUCCESS_JOB_STATUSES`, or a snapshot with no
    job line at all (the empty-snapshot hole F3 closes on the live side).
    """

    text = (evidence or "").strip()
    if not text or text.endswith("…"):
        # A truncated tail may have dropped the very job line that
        # failed. Never decided from partial evidence.
        return False
    workflows = 0
    jobs = 0
    for index, raw in enumerate(text.split(";")):
        segment = raw.strip()
        if not segment:
            return False
        if index == 0:
            segment = _PACKET_EVIDENCE_PREFIX.sub("", segment, count=1).strip()
        match = _PACKET_WORKFLOW_LINE.match(segment)
        if match is not None:
            if not _CANCELLED_REASON_PATTERN.search(match.group(1)):
                return False
            workflows += 1
            continue
        match = _PACKET_JOB_LINE.match(segment)
        if match is None:
            return False
        if match.group(1) not in _HOLD_SUCCESS_JOB_STATUSES:
            return False
        jobs += 1
    return workflows >= 1 and jobs >= 1


def _non_blocking_label(
    workflow: Workflow,
    manual_hold_success: set[str],
    cancelled_no_failure: set[str],
    project_non_blocking: set[str] = frozenset(),
) -> str:
    """The evidence label for one workflow in a successful classification."""

    if workflow.id in manual_hold_success:
        return "manual hold success"
    if workflow.id in cancelled_no_failure:
        return CANCELLED_NO_FAILURE_LABEL
    if workflow.id in project_non_blocking:
        return NON_BLOCKING_WORKFLOW_LABEL
    return workflow.status


def _pipeline_workflow_evidence(
    pipeline: Pipeline, workflow: Workflow, status_label: str
) -> str:
    """One evidence line naming the exact pipeline and workflow identity."""

    name = sanitize_text(workflow.name, 120)
    return sanitize_text(
        f"pipeline {pipeline.number} ({pipeline.id}) workflow {name} "
        f"({workflow.id}) {status_label}",
        _EVIDENCE_LIMIT,
    )


def _job_evidence(job: Job) -> str:
    """One evidence line naming the exact job identity and status."""

    name = sanitize_text(job.name, 120)
    job_id = job.job_number if job.job_number is not None else "unknown"
    return sanitize_text(
        f"job {name} ({job_id}) {job.status}", _EVIDENCE_LIMIT
    )


def _parse_page(
    response: CircleCiResponse, label: str
) -> tuple[list[Any], str | None]:
    if response.status != 200:
        raise CircleCiError(
            f"CircleCI {label} returned status {response.status}"
        )
    payload = response.payload
    if not isinstance(payload, dict) or not isinstance(
        payload.get("items"), list
    ):
        raise CircleCiError(f"CircleCI {label} payload is malformed")
    token = payload.get("next_page_token")
    if token is not None and not isinstance(token, str):
        raise CircleCiError(f"CircleCI {label} page token is malformed")
    return payload["items"], token or None


def _parse_pipeline(item: Any, *, expected_branch: str) -> Pipeline:
    if not isinstance(item, dict):
        raise CircleCiError("pipeline entry is not an object")
    pipeline_id = item.get("id")
    if not isinstance(pipeline_id, str) or _UUID_PATTERN.match(pipeline_id) is None:
        raise CircleCiError("pipeline id is invalid")
    number = item.get("number")
    if not isinstance(number, int) or isinstance(number, bool) or number < 1:
        raise CircleCiError("pipeline number is invalid")
    state = item.get("state")
    if state not in PIPELINE_STATES:
        raise CircleCiError(f"pipeline state {state!r} is invalid")
    created_at = item.get("created_at")
    if not isinstance(created_at, str) or not created_at:
        raise CircleCiError("pipeline created_at is invalid")
    vcs = item.get("vcs")
    if not isinstance(vcs, dict):
        raise CircleCiError("pipeline vcs is invalid")
    revision = vcs.get("revision")
    if not isinstance(revision, str) or _SHA_PATTERN.match(revision) is None:
        raise CircleCiError("pipeline revision is invalid")
    branch = vcs.get("branch")
    if branch != expected_branch:
        raise CircleCiError(
            "stale CircleCI response: pipeline branch does not match the query"
        )
    return Pipeline(
        id=pipeline_id,
        number=number,
        state=state,
        created_at=created_at,
        revision=revision,
        branch=branch,
    )


def _parse_workflow(item: Any, *, expected_pipeline: str) -> Workflow:
    if not isinstance(item, dict):
        raise CircleCiError("workflow entry is not an object")
    workflow_id = item.get("id")
    if not isinstance(workflow_id, str) or _UUID_PATTERN.match(workflow_id) is None:
        raise CircleCiError("workflow id is invalid")
    name = item.get("name")
    if not isinstance(name, str) or not name:
        raise CircleCiError("workflow name is invalid")
    status = item.get("status")
    if status not in WORKFLOW_STATUSES:
        raise CircleCiError(f"workflow status {status!r} is invalid")
    if item.get("pipeline_id") != expected_pipeline:
        raise CircleCiError(
            "stale CircleCI response: workflow belongs to another pipeline"
        )
    return Workflow(
        id=workflow_id,
        name=name,
        status=status,
        pipeline_id=expected_pipeline,
    )


def _parse_job(item: Any) -> Job:
    if not isinstance(item, dict):
        raise CircleCiError("job entry is not an object")
    name = item.get("name")
    if not isinstance(name, str) or not name:
        raise CircleCiError("job name is invalid")
    status = item.get("status")
    if not isinstance(status, str) or not status:
        raise CircleCiError("job status is invalid")
    job_number = item.get("job_number")
    if job_number is not None and (
        not isinstance(job_number, int) or isinstance(job_number, bool)
    ):
        raise CircleCiError("job number is invalid")
    kind = item.get("type")
    if kind is not None and (not isinstance(kind, str) or not kind):
        raise CircleCiError("job type is invalid")
    return Job(name=name, status=status, job_number=job_number, kind=kind)


def _require_slug(value: str) -> None:
    if not isinstance(value, str) or _SLUG_PATTERN.match(value) is None:
        raise CircleCiError("project slug must be a safe vcs/owner/name id")


def _require_uuid(value: str, label: str) -> None:
    if not isinstance(value, str) or _UUID_PATTERN.match(value) is None:
        raise CircleCiError(f"{label} must be a UUID")


def _require_sha(value: str) -> None:
    if not isinstance(value, str) or _SHA_PATTERN.match(value) is None:
        raise CircleCiError("revision must be a full lowercase hexadecimal SHA")


def _require_branch(value: str) -> None:
    if (
        not isinstance(value, str)
        or _BRANCH_PATTERN.match(value) is None
        or ".." in value
    ):
        raise CircleCiError("branch contains unsafe characters")
