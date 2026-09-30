"""Verify strict, bounded CircleCI reads and merge-status classification."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

import pytest

from hermes_orchestrator.circleci import (
    CircleCiClient,
    CircleCiError,
    CircleCiHistoryExhausted,
    CircleCiResponse,
    CircleCiStatusAdapter,
    packet_evidence_proves_no_job_failed,
)

SLUG = "gh/j-paterson/demo"
MERGE_SHA = "3" * 40
OTHER_SHA = "9" * 40
PIPELINE_ID = "11111111-2222-3333-4444-555555555555"
WORKFLOW_ID = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
PIPELINE_PATH = f"/project/{SLUG}/pipeline"
WORKFLOW_PATH = f"/pipeline/{PIPELINE_ID}/workflow"
JOB_PATH = f"/workflow/{WORKFLOW_ID}/job"
TOKEN = "super-secret-token"


def pipeline_item(**overrides: Any) -> dict[str, Any]:
    item: dict[str, Any] = {
        "id": PIPELINE_ID,
        "number": 42,
        "state": "created",
        "created_at": "2026-08-28T00:00:00Z",
        "vcs": {"revision": MERGE_SHA, "branch": "main"},
    }
    item.update(overrides)
    return item


def workflow_item(**overrides: Any) -> dict[str, Any]:
    item: dict[str, Any] = {
        "id": WORKFLOW_ID,
        "name": "build-test",
        "status": "success",
        "pipeline_id": PIPELINE_ID,
    }
    item.update(overrides)
    return item


def job_item(**overrides: Any) -> dict[str, Any]:
    item: dict[str, Any] = {
        "name": "pytest",
        "status": "failed",
        "job_number": 7,
    }
    item.update(overrides)
    return item


def page(items: list[dict[str, Any]], token: str | None = None) -> dict[str, Any]:
    return {"items": items, "next_page_token": token}


@dataclass
class FakeTransport:
    """Recording transport returning queued responses per method and path."""

    responses: dict[tuple[str, str], list[CircleCiResponse]] = field(
        default_factory=dict
    )
    calls: list[tuple[str, str, Mapping[str, str] | None]] = field(
        default_factory=list
    )

    def queue(self, method: str, path: str, response: CircleCiResponse) -> None:
        self.responses.setdefault((method, path), []).append(response)

    def request(
        self,
        method: str,
        path: str,
        *,
        query: Mapping[str, str] | None = None,
    ) -> CircleCiResponse:
        self.calls.append((method, path, query))
        queued = self.responses.get((method, path))
        if not queued:
            raise AssertionError(f"unexpected CircleCI call {method} {path}")
        return queued.pop(0)


@pytest.fixture
def transport() -> FakeTransport:
    return FakeTransport()


@pytest.fixture
def client(transport: FakeTransport) -> CircleCiClient:
    return CircleCiClient(transport=transport, max_pages=3)


@pytest.fixture
def adapter(client: CircleCiClient) -> CircleCiStatusAdapter:
    return CircleCiStatusAdapter(client)


def test_pipelines_for_sha_filters_exact_revision(
    client: CircleCiClient, transport: FakeTransport
) -> None:
    foreign = pipeline_item(
        id="99999999-2222-3333-4444-555555555555",
        vcs={"revision": OTHER_SHA, "branch": "main"},
    )
    transport.queue(
        "GET",
        PIPELINE_PATH,
        CircleCiResponse(200, page([foreign, pipeline_item()])),
    )
    pipelines = client.pipelines_for_sha(SLUG, branch="main", revision=MERGE_SHA)
    assert [p.id for p in pipelines] == [PIPELINE_ID]
    assert transport.calls == [("GET", PIPELINE_PATH, {"branch": "main"})]


def test_pipelines_fail_closed_when_bound_exhausts_with_continuation(
    client: CircleCiClient, transport: FakeTransport
) -> None:
    """Partial data with a remaining continuation must never look complete."""

    for _ in range(3):
        transport.queue(
            "GET", PIPELINE_PATH, CircleCiResponse(200, page([], token="more"))
        )
    with pytest.raises(CircleCiError, match="continuation"):
        client.pipelines_for_sha(SLUG, branch="main", revision=MERGE_SHA)
    assert len(transport.calls) == 3
    assert transport.calls[1][2] == {"branch": "main", "page-token": "more"}


def test_pipelines_follow_pagination_to_completion(
    client: CircleCiClient, transport: FakeTransport
) -> None:
    transport.queue(
        "GET", PIPELINE_PATH, CircleCiResponse(200, page([], token="more"))
    )
    transport.queue(
        "GET", PIPELINE_PATH, CircleCiResponse(200, page([pipeline_item()]))
    )
    pipelines = client.pipelines_for_sha(SLUG, branch="main", revision=MERGE_SHA)
    assert [p.id for p in pipelines] == [PIPELINE_ID]


def test_pipelines_stop_paging_at_the_first_matching_page(
    transport: FakeTransport,
) -> None:
    """Exact-commit lookup must not walk all historical pages to find it.

    The match sits on page 3 of a 30-page bound; paging must stop there,
    never fetching pages 4-30.
    """

    client = CircleCiClient(transport=transport, max_pages=30)
    transport.queue(
        "GET", PIPELINE_PATH, CircleCiResponse(200, page([], token="p2"))
    )
    transport.queue(
        "GET", PIPELINE_PATH, CircleCiResponse(200, page([], token="p3"))
    )
    transport.queue(
        "GET", PIPELINE_PATH, CircleCiResponse(200, page([pipeline_item()]))
    )
    pipelines = client.pipelines_for_sha(SLUG, branch="main", revision=MERGE_SHA)
    assert [p.id for p in pipelines] == [PIPELINE_ID]
    assert len(transport.calls) == 3


def test_pipelines_raise_history_exhausted_when_bound_exhausts_without_a_match(
    transport: FakeTransport,
) -> None:
    """No match anywhere within the bound must surface as an actual
    observation error, never as silent settlement ambiguity."""

    client = CircleCiClient(transport=transport, max_pages=3)
    for _ in range(3):
        transport.queue(
            "GET", PIPELINE_PATH, CircleCiResponse(200, page([], token="more"))
        )
    with pytest.raises(CircleCiHistoryExhausted) as excinfo:
        client.pipelines_for_sha(SLUG, branch="main", revision=MERGE_SHA)
    assert str(excinfo.value) == (
        "CircleCI pipeline history exhausted for project "
        f"{SLUG} branch main revision {MERGE_SHA[:12]} "
        "after 3 pages with a continuation remaining"
    )
    assert excinfo.value.project_slug == SLUG
    assert excinfo.value.branch == "main"
    assert excinfo.value.revision == MERGE_SHA
    assert excinfo.value.pages_fetched == 3
    assert excinfo.value.page_token == "more"
    assert len(transport.calls) == 3


def test_pipelines_for_sha_resumes_from_a_start_page_token(
    transport: FakeTransport,
) -> None:
    """INFRA-333 P4: a caller holding a durable continuation must resume
    exactly there, never re-fetch page 1 -- the fix for a revision that
    always sits one page past a bound (e.g. page 31 of a 30-page bound)."""

    client = CircleCiClient(transport=transport, max_pages=3)
    transport.queue(
        "GET", PIPELINE_PATH, CircleCiResponse(200, page([pipeline_item()]))
    )
    pipelines = client.pipelines_for_sha(
        SLUG, branch="main", revision=MERGE_SHA, start_page_token="resume-here"
    )
    assert [p.id for p in pipelines] == [PIPELINE_ID]
    assert transport.calls == [
        ("GET", PIPELINE_PATH, {"branch": "main", "page-token": "resume-here"})
    ]


def test_pipelines_for_sha_exhaustion_after_a_resume_carries_the_new_continuation(
    transport: FakeTransport,
) -> None:
    """A second exhaustion (still no match after resuming) must carry the
    NEXT continuation forward, not the one just consumed."""

    client = CircleCiClient(transport=transport, max_pages=2)
    transport.queue(
        "GET", PIPELINE_PATH, CircleCiResponse(200, page([], token="page-33"))
    )
    transport.queue(
        "GET", PIPELINE_PATH, CircleCiResponse(200, page([], token="page-34"))
    )
    with pytest.raises(CircleCiHistoryExhausted) as excinfo:
        client.pipelines_for_sha(
            SLUG, branch="main", revision=MERGE_SHA, start_page_token="page-32"
        )
    assert excinfo.value.page_token == "page-34"
    assert transport.calls[0][2] == {"branch": "main", "page-token": "page-32"}
    assert transport.calls[1][2] == {"branch": "main", "page-token": "page-33"}


def test_pipelines_for_sha_max_pages_override_bounds_below_the_client_default(
    transport: FakeTransport,
) -> None:
    """INFRA-333 P2: a per-call ``max_pages`` smaller than the client's
    own configured bound must cap THIS attempt at the smaller value --
    never fetch the client's own larger default."""

    client = CircleCiClient(transport=transport, max_pages=30)
    for _ in range(5):
        transport.queue(
            "GET", PIPELINE_PATH, CircleCiResponse(200, page([], token="more"))
        )
    with pytest.raises(CircleCiHistoryExhausted) as excinfo:
        client.pipelines_for_sha(
            SLUG, branch="main", revision=MERGE_SHA, max_pages=5
        )
    assert excinfo.value.pages_fetched == 5
    assert len(transport.calls) == 5


def test_pipelines_for_sha_max_pages_override_never_exceeds_the_client_bound(
    transport: FakeTransport,
) -> None:
    """A per-call ``max_pages`` LARGER than the client's own configured
    bound must never expand it -- the client's own bound is a ceiling on
    a single attempt regardless of a caller's larger cumulative budget."""

    client = CircleCiClient(transport=transport, max_pages=3)
    for _ in range(3):
        transport.queue(
            "GET", PIPELINE_PATH, CircleCiResponse(200, page([], token="more"))
        )
    with pytest.raises(CircleCiHistoryExhausted) as excinfo:
        client.pipelines_for_sha(
            SLUG, branch="main", revision=MERGE_SHA, max_pages=300
        )
    assert excinfo.value.pages_fetched == 3
    assert len(transport.calls) == 3


def test_pipelines_for_sha_rejects_a_non_positive_max_pages_override(
    transport: FakeTransport,
) -> None:
    client = CircleCiClient(transport=transport, max_pages=30)
    with pytest.raises(ValueError, match="max_pages"):
        client.pipelines_for_sha(
            SLUG, branch="main", revision=MERGE_SHA, max_pages=0
        )
    assert transport.calls == []


def test_pipelines_return_empty_when_history_ends_without_a_match(
    client: CircleCiClient, transport: FakeTransport
) -> None:
    """Reaching the true end of history (no continuation) without a match
    is a genuine absence, not an exhausted bound."""

    transport.queue(
        "GET", PIPELINE_PATH, CircleCiResponse(200, page([], token="more"))
    )
    transport.queue("GET", PIPELINE_PATH, CircleCiResponse(200, page([])))
    pipelines = client.pipelines_for_sha(SLUG, branch="main", revision=MERGE_SHA)
    assert pipelines == ()


def test_pipelines_fail_closed_on_malformed_later_page_before_a_match(
    transport: FakeTransport,
) -> None:
    """A malformed page must fail closed even when an earlier page already
    held only non-matching pipelines."""

    client = CircleCiClient(transport=transport, max_pages=30)
    foreign = pipeline_item(
        id="99999999-2222-3333-4444-555555555555",
        vcs={"revision": OTHER_SHA, "branch": "main"},
    )
    transport.queue(
        "GET", PIPELINE_PATH, CircleCiResponse(200, page([foreign], token="p2"))
    )
    transport.queue(
        "GET",
        PIPELINE_PATH,
        CircleCiResponse(200, page([pipeline_item(number=0)])),
    )
    with pytest.raises(CircleCiError, match="number"):
        client.pipelines_for_sha(SLUG, branch="main", revision=MERGE_SHA)
    assert len(transport.calls) == 2


def test_workflow_pagination_reveals_later_page_failure(
    adapter: CircleCiStatusAdapter, transport: FakeTransport
) -> None:
    """A failed workflow on page 2 must not be hidden by a page-1 success."""

    other_workflow = "bbbbbbbb-bbbb-cccc-dddd-eeeeeeeeeeee"
    transport.queue(
        "GET", PIPELINE_PATH, CircleCiResponse(200, page([pipeline_item()]))
    )
    transport.queue(
        "GET",
        WORKFLOW_PATH,
        CircleCiResponse(200, page([workflow_item()], token="w2")),
    )
    transport.queue(
        "GET",
        WORKFLOW_PATH,
        CircleCiResponse(
            200,
            page([workflow_item(id=other_workflow, name="deploy", status="failed")]),
        ),
    )
    transport.queue(
        "GET",
        f"/workflow/{other_workflow}/job",
        CircleCiResponse(200, page([job_item()])),
    )
    check = adapter.check(SLUG, branch="main", merge_sha=MERGE_SHA)
    assert check.outcome == "failure"
    assert any("deploy" in line for line in check.evidence)
    workflow_calls = [c for c in transport.calls if c[1] == WORKFLOW_PATH]
    assert workflow_calls[1][2] == {"page-token": "w2"}


def test_workflows_fail_closed_when_bound_exhausts_with_continuation(
    client: CircleCiClient, transport: FakeTransport
) -> None:
    for _ in range(3):
        transport.queue(
            "GET",
            WORKFLOW_PATH,
            CircleCiResponse(200, page([workflow_item()], token="w2")),
        )
    with pytest.raises(CircleCiError, match="continuation"):
        client.workflows_for_pipeline(PIPELINE_ID)


def test_jobs_follow_pagination_to_completion(
    client: CircleCiClient, transport: FakeTransport
) -> None:
    transport.queue(
        "GET",
        JOB_PATH,
        CircleCiResponse(200, page([job_item(status="success")], token="j2")),
    )
    transport.queue("GET", JOB_PATH, CircleCiResponse(200, page([job_item()])))
    jobs = client.jobs_for_workflow(WORKFLOW_ID)
    assert [job.status for job in jobs] == ["success", "failed"]


def test_incomplete_job_evidence_keeps_the_failure_verdict(
    adapter: CircleCiStatusAdapter, transport: FakeTransport
) -> None:
    """Truncated job evidence must never suppress a terminal failure."""

    transport.queue(
        "GET", PIPELINE_PATH, CircleCiResponse(200, page([pipeline_item()]))
    )
    transport.queue(
        "GET",
        WORKFLOW_PATH,
        CircleCiResponse(200, page([workflow_item(status="failed")])),
    )
    for _ in range(3):
        transport.queue(
            "GET", JOB_PATH, CircleCiResponse(200, page([job_item()], token="j2"))
        )
    check = adapter.check(SLUG, branch="main", merge_sha=MERGE_SHA)
    assert check.outcome == "failure"
    assert any("job details unavailable" in line for line in check.evidence)


def test_pipelines_rejects_stale_branch_echo(
    client: CircleCiClient, transport: FakeTransport
) -> None:
    stale = pipeline_item(vcs={"revision": MERGE_SHA, "branch": "develop"})
    transport.queue("GET", PIPELINE_PATH, CircleCiResponse(200, page([stale])))
    with pytest.raises(CircleCiError, match="branch"):
        client.pipelines_for_sha(SLUG, branch="main", revision=MERGE_SHA)


@pytest.mark.parametrize(
    "overrides",
    [
        {"id": "not-a-uuid"},
        {"number": 0},
        {"state": "exploded"},
        {"vcs": {"revision": "short", "branch": "main"}},
        {"vcs": None},
    ],
)
def test_pipelines_fail_closed_on_malformed_items(
    client: CircleCiClient,
    transport: FakeTransport,
    overrides: dict[str, Any],
) -> None:
    transport.queue(
        "GET", PIPELINE_PATH, CircleCiResponse(200, page([pipeline_item(**overrides)]))
    )
    with pytest.raises(CircleCiError):
        client.pipelines_for_sha(SLUG, branch="main", revision=MERGE_SHA)


def test_pipelines_rejects_non_200(
    client: CircleCiClient, transport: FakeTransport
) -> None:
    transport.queue("GET", PIPELINE_PATH, CircleCiResponse(500, {"message": "oops"}))
    with pytest.raises(CircleCiError, match="500"):
        client.pipelines_for_sha(SLUG, branch="main", revision=MERGE_SHA)


@pytest.mark.parametrize(
    "slug", ["", "gh", "gh/only-owner", "-gh/a/b", "gh/a/b/c", "gh/a b/c"]
)
def test_project_slug_is_validated_before_any_call(
    client: CircleCiClient, transport: FakeTransport, slug: str
) -> None:
    with pytest.raises(CircleCiError):
        client.pipelines_for_sha(slug, branch="main", revision=MERGE_SHA)
    assert transport.calls == []


def test_workflows_rejects_foreign_pipeline_echo(
    client: CircleCiClient, transport: FakeTransport
) -> None:
    foreign = workflow_item(pipeline_id="99999999-2222-3333-4444-555555555555")
    transport.queue("GET", WORKFLOW_PATH, CircleCiResponse(200, page([foreign])))
    with pytest.raises(CircleCiError, match="pipeline"):
        client.workflows_for_pipeline(PIPELINE_ID)


def test_workflows_reject_unknown_status(
    client: CircleCiClient, transport: FakeTransport
) -> None:
    transport.queue(
        "GET",
        WORKFLOW_PATH,
        CircleCiResponse(200, page([workflow_item(status="mystery")])),
    )
    with pytest.raises(CircleCiError, match="status"):
        client.workflows_for_pipeline(PIPELINE_ID)


def test_client_requires_positive_page_bound(transport: FakeTransport) -> None:
    with pytest.raises(ValueError, match="max_pages"):
        CircleCiClient(transport=transport, max_pages=0)


def test_adapter_success_requires_all_workflows_successful(
    adapter: CircleCiStatusAdapter, transport: FakeTransport
) -> None:
    transport.queue(
        "GET", PIPELINE_PATH, CircleCiResponse(200, page([pipeline_item()]))
    )
    transport.queue(
        "GET",
        WORKFLOW_PATH,
        CircleCiResponse(
            200,
            page(
                [
                    workflow_item(),
                    workflow_item(
                        id="bbbbbbbb-bbbb-cccc-dddd-eeeeeeeeeeee",
                        name="lint",
                    ),
                ]
            ),
        ),
    )
    check = adapter.check(SLUG, branch="main", merge_sha=MERGE_SHA)
    assert check.outcome == "success"


def test_adapter_success_evidence_names_pipeline_and_workflow_identity(
    adapter: CircleCiStatusAdapter, transport: FakeTransport
) -> None:
    transport.queue(
        "GET", PIPELINE_PATH, CircleCiResponse(200, page([pipeline_item()]))
    )
    transport.queue(
        "GET", WORKFLOW_PATH, CircleCiResponse(200, page([workflow_item()]))
    )
    check = adapter.check(SLUG, branch="main", merge_sha=MERGE_SHA)
    assert check.outcome == "success"
    joined = " ".join(check.evidence)
    assert str(42) in joined
    assert PIPELINE_ID in joined
    assert "build-test" in joined
    assert WORKFLOW_ID in joined
    assert check.run_url == f"https://app.circleci.com/pipelines/{SLUG}/42"


def test_adapter_failure_collects_sanitized_evidence(
    adapter: CircleCiStatusAdapter, transport: FakeTransport
) -> None:
    transport.queue(
        "GET", PIPELINE_PATH, CircleCiResponse(200, page([pipeline_item()]))
    )
    transport.queue(
        "GET",
        WORKFLOW_PATH,
        CircleCiResponse(200, page([workflow_item(status="failed")])),
    )
    transport.queue("GET", JOB_PATH, CircleCiResponse(200, page([job_item()])))
    check = adapter.check(SLUG, branch="main", merge_sha=MERGE_SHA)
    assert check.outcome == "failure"
    joined = " ".join(check.evidence)
    assert "build-test" in joined
    assert "pytest" in joined
    assert "42" in joined
    assert TOKEN not in joined


@pytest.mark.parametrize("status", ["running", "on_hold", "failing", "not_run"])
def test_adapter_nonterminal_statuses_stay_unresolved(
    adapter: CircleCiStatusAdapter, transport: FakeTransport, status: str
) -> None:
    transport.queue(
        "GET", PIPELINE_PATH, CircleCiResponse(200, page([pipeline_item()]))
    )
    transport.queue(
        "GET",
        WORKFLOW_PATH,
        CircleCiResponse(200, page([workflow_item(status=status)])),
    )
    if status == "on_hold":
        transport.queue("GET", JOB_PATH, CircleCiResponse(200, page([])))
    check = adapter.check(SLUG, branch="main", merge_sha=MERGE_SHA)
    assert check.outcome == "nonterminal"


def test_adapter_accepts_completed_work_behind_a_manual_approval_hold(
    adapter: CircleCiStatusAdapter, transport: FakeTransport
) -> None:
    """An optional reset approval must not hold the merge window forever."""

    transport.queue(
        "GET", PIPELINE_PATH, CircleCiResponse(200, page([pipeline_item()]))
    )
    transport.queue(
        "GET",
        WORKFLOW_PATH,
        CircleCiResponse(200, page([workflow_item(status="on_hold")])),
    )
    transport.queue(
        "GET",
        JOB_PATH,
        CircleCiResponse(
            200,
            page(
                [
                    job_item(
                        name="Approve Reset Preview DB",
                        status="on_hold",
                        type="approval",
                    ),
                    job_item(name="Build application", status="success", type="build"),
                    job_item(name="Reset Preview DB", status="blocked", type="build"),
                ]
            ),
        ),
    )

    check = adapter.check(SLUG, branch="main", merge_sha=MERGE_SHA)

    assert check.outcome == "success"


def test_adapter_on_hold_workflow_with_a_failed_job_is_a_failure(
    adapter: CircleCiStatusAdapter, transport: FakeTransport
) -> None:
    """The reproduced PR2 recurrence: an approval-held workflow whose
    already-run job terminally failed must not hide behind the hold."""

    transport.queue(
        "GET", PIPELINE_PATH, CircleCiResponse(200, page([pipeline_item()]))
    )
    transport.queue(
        "GET",
        WORKFLOW_PATH,
        CircleCiResponse(200, page([workflow_item(status="on_hold")])),
    )
    transport.queue(
        "GET",
        JOB_PATH,
        CircleCiResponse(
            200,
            page(
                [
                    job_item(
                        name="Approve Preview Deploy",
                        status="on_hold",
                        type="approval",
                    ),
                    job_item(
                        name="Preview Deployment (Platform)",
                        status="failed",
                        type="build",
                    ),
                ]
            ),
        ),
    )

    check = adapter.check(SLUG, branch="main", merge_sha=MERGE_SHA)

    assert check.outcome == "failure"
    assert PIPELINE_ID in " ".join(check.evidence)
    assert WORKFLOW_ID in " ".join(check.evidence)
    assert any(
        "Preview Deployment (Platform)" in line and "failed" in line
        for line in check.evidence
    )


def test_adapter_on_hold_with_a_still_running_job_stays_nonterminal(
    adapter: CircleCiStatusAdapter, transport: FakeTransport
) -> None:
    """A job that has not finished yet must not be misread as a failure."""

    transport.queue(
        "GET", PIPELINE_PATH, CircleCiResponse(200, page([pipeline_item()]))
    )
    transport.queue(
        "GET",
        WORKFLOW_PATH,
        CircleCiResponse(200, page([workflow_item(status="on_hold")])),
    )
    transport.queue(
        "GET",
        JOB_PATH,
        CircleCiResponse(
            200,
            page(
                [
                    job_item(
                        name="Approve Preview Deploy",
                        status="on_hold",
                        type="approval",
                    ),
                    job_item(
                        name="Preview Deployment (Platform)",
                        status="running",
                        type="build",
                    ),
                ]
            ),
        ),
    )

    check = adapter.check(SLUG, branch="main", merge_sha=MERGE_SHA)

    assert check.outcome == "nonterminal"


@pytest.mark.parametrize(
    "status",
    [
        "failed",
        "error",
        "unauthorized",
        "infrastructure_fail",
        "timedout",
    ],
)
def test_adapter_on_hold_workflow_with_every_terminal_held_job_status_is_a_failure(
    adapter: CircleCiStatusAdapter, transport: FakeTransport, status: str
) -> None:
    """INFRA-333 P3: an on_hold workflow with a held approval plus ANY
    terminal job-failure status on a non-approval job -- not just
    "failed"/"error"/"timedout"/"infrastructure_fail", but also
    "unauthorized" -- is actionable now and must never stay nonterminal
    forever behind the unrelated hold.

    INFRA-446 removes "canceled" from this list: a cancelled job never
    ran to a verdict, so it is not actionable. The fall-through INFRA-333
    P3 closed stays closed the other way -- see
    ``test_adapter_on_hold_with_a_cancelled_job_resolves_rather_than_
    stranding``."""

    transport.queue(
        "GET", PIPELINE_PATH, CircleCiResponse(200, page([pipeline_item()]))
    )
    transport.queue(
        "GET",
        WORKFLOW_PATH,
        CircleCiResponse(200, page([workflow_item(status="on_hold")])),
    )
    transport.queue(
        "GET",
        JOB_PATH,
        CircleCiResponse(
            200,
            page(
                [
                    job_item(
                        name="Approve Preview Deploy",
                        status="on_hold",
                        type="approval",
                    ),
                    job_item(
                        name="Preview Deployment (Platform)",
                        status=status,
                        type="build",
                    ),
                ]
            ),
        ),
    )

    check = adapter.check(SLUG, branch="main", merge_sha=MERGE_SHA)

    assert check.outcome == "failure"
    assert PIPELINE_ID in " ".join(check.evidence)
    assert WORKFLOW_ID in " ".join(check.evidence)
    assert any(
        "Preview Deployment (Platform)" in line and status in line
        for line in check.evidence
    )


def test_adapter_manual_hold_does_not_hide_a_failed_build(
    adapter: CircleCiStatusAdapter, transport: FakeTransport
) -> None:
    transport.queue(
        "GET", PIPELINE_PATH, CircleCiResponse(200, page([pipeline_item()]))
    )
    transport.queue(
        "GET",
        WORKFLOW_PATH,
        CircleCiResponse(200, page([workflow_item(status="canceled")])),
    )
    transport.queue(
        "GET",
        JOB_PATH,
        CircleCiResponse(
            200,
            page(
                [
                    job_item(
                        name="Approve Reset Preview DB",
                        status="canceled",
                        type="approval",
                    ),
                    job_item(name="Deploy application", status="failed", type="build"),
                ]
            ),
        ),
    )

    check = adapter.check(SLUG, branch="main", merge_sha=MERGE_SHA)

    assert check.outcome == "failure"
    assert any("Deploy application" in line for line in check.evidence)


def test_adapter_missing_pipeline_is_nonterminal_not_success(
    adapter: CircleCiStatusAdapter, transport: FakeTransport
) -> None:
    transport.queue("GET", PIPELINE_PATH, CircleCiResponse(200, page([])))
    check = adapter.check(SLUG, branch="main", merge_sha=MERGE_SHA)
    assert check.outcome == "nonterminal"
    assert "no pipeline" in check.reason


def test_adapter_empty_workflow_list_is_nonterminal(
    adapter: CircleCiStatusAdapter, transport: FakeTransport
) -> None:
    transport.queue(
        "GET", PIPELINE_PATH, CircleCiResponse(200, page([pipeline_item()]))
    )
    transport.queue("GET", WORKFLOW_PATH, CircleCiResponse(200, page([])))
    check = adapter.check(SLUG, branch="main", merge_sha=MERGE_SHA)
    assert check.outcome == "nonterminal"


def test_errored_pipeline_without_workflows_is_terminal_failure(
    adapter: CircleCiStatusAdapter, transport: FakeTransport
) -> None:
    """A terminally errored pipeline is a failure, not an optimistic hold."""

    transport.queue(
        "GET",
        PIPELINE_PATH,
        CircleCiResponse(200, page([pipeline_item(state="errored")])),
    )
    check = adapter.check(SLUG, branch="main", merge_sha=MERGE_SHA)
    assert check.outcome == "failure"
    assert "errored" in check.reason
    assert all(call[1] == PIPELINE_PATH for call in transport.calls)


def test_evidence_is_single_line_bounded_printable_text(
    adapter: CircleCiStatusAdapter, transport: FakeTransport
) -> None:
    dirty_workflow = "deploy\r\n\x1b[31mevil\x00" + "x" * 400
    dirty_job = "job\nname\twith\x07controls" + "y" * 400
    transport.queue(
        "GET", PIPELINE_PATH, CircleCiResponse(200, page([pipeline_item()]))
    )
    transport.queue(
        "GET",
        WORKFLOW_PATH,
        CircleCiResponse(
            200, page([workflow_item(status="failed", name=dirty_workflow)])
        ),
    )
    transport.queue(
        "GET", JOB_PATH, CircleCiResponse(200, page([job_item(name=dirty_job)]))
    )
    check = adapter.check(SLUG, branch="main", merge_sha=MERGE_SHA)
    assert check.outcome == "failure"
    for line in (check.reason, *check.evidence):
        assert "\n" not in line and "\r" not in line and "\t" not in line
        assert "\x1b" not in line and "\x00" not in line and "\x07" not in line
        # Evidence lines now also carry stable-length pipeline/workflow
        # ids, so the bound is the evidence-line limit, not the default
        # short-field limit.
        assert len(line) <= 280
        assert TOKEN not in line


def test_httpx_transport_normalizes_unavailability_without_identity() -> None:
    import httpx

    from hermes_orchestrator.circleci import HttpxCircleCiTransport

    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused")

    transport = HttpxCircleCiTransport(
        TOKEN,
        client=httpx.Client(
            transport=httpx.MockTransport(handler),
            base_url="https://circleci.com/api/v2",
        ),
    )
    with pytest.raises(CircleCiError) as excinfo:
        transport.request("GET", f"/project/{SLUG}/pipeline")
    text = str(excinfo.value)
    assert TOKEN not in text
    assert "circleci.com" not in text
    assert SLUG not in text


def test_httpx_transport_applies_timeout_to_injected_client() -> None:
    import httpx

    from hermes_orchestrator.circleci import HttpxCircleCiTransport

    captured: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["timeout"] = request.extensions.get("timeout")
        return httpx.Response(200, json={"items": [], "next_page_token": None})

    transport = HttpxCircleCiTransport(
        TOKEN,
        client=httpx.Client(
            transport=httpx.MockTransport(handler),
            base_url="https://circleci.com/api/v2",
        ),
        timeout=7.5,
    )
    response = transport.request("GET", f"/pipeline/{PIPELINE_ID}/workflow")
    assert response.status == 200
    assert captured["timeout"]["read"] == 7.5
    assert captured["timeout"]["connect"] == 7.5


def test_adapter_uses_newest_pipeline_for_the_sha(
    adapter: CircleCiStatusAdapter, transport: FakeTransport
) -> None:
    older = pipeline_item(
        id="99999999-2222-3333-4444-555555555555",
        number=41,
        created_at="2026-08-27T00:00:00Z",
    )
    transport.queue(
        "GET",
        PIPELINE_PATH,
        CircleCiResponse(200, page([pipeline_item(), older])),
    )
    transport.queue(
        "GET", WORKFLOW_PATH, CircleCiResponse(200, page([workflow_item()]))
    )
    check = adapter.check(SLUG, branch="main", merge_sha=MERGE_SHA)
    assert check.outcome == "success"


def test_adapter_forwards_start_page_token_to_the_client(
    adapter: CircleCiStatusAdapter, transport: FakeTransport
) -> None:
    """INFRA-333 P4: the adapter's own continuation kwarg reaches the
    client's pagination unchanged."""

    transport.queue(
        "GET", PIPELINE_PATH, CircleCiResponse(200, page([pipeline_item()]))
    )
    transport.queue(
        "GET", WORKFLOW_PATH, CircleCiResponse(200, page([workflow_item()]))
    )
    check = adapter.check(
        SLUG, branch="main", merge_sha=MERGE_SHA, start_page_token="resume-here"
    )
    assert check.outcome == "success"
    assert transport.calls[0][2] == {
        "branch": "main",
        "page-token": "resume-here",
    }


def test_adapter_forwards_max_pages_override_to_the_client(
    transport: FakeTransport,
) -> None:
    """INFRA-333 P2: the adapter's ``max_pages`` override reaches the
    client's own per-attempt bound, capping it below the client's larger
    configured default."""

    adapter = CircleCiStatusAdapter(
        CircleCiClient(transport=transport, max_pages=30)
    )
    for _ in range(4):
        transport.queue(
            "GET", PIPELINE_PATH, CircleCiResponse(200, page([], token="more"))
        )
    with pytest.raises(CircleCiHistoryExhausted) as excinfo:
        adapter.check(SLUG, "main", MERGE_SHA, max_pages=4)
    assert excinfo.value.pages_fetched == 4
    assert len(transport.calls) == 4


@pytest.mark.parametrize(
    "dirty,secret",
    [
        ("Circle-Token: controlled-secret-1", "controlled-secret-1"),
        ("circle-token=controlled-secret-2", "controlled-secret-2"),
        ("bearer controlled-bare-5", "controlled-bare-5"),
        ("token: controlled-token-6", "controlled-token-6"),
        ("secret=controlled-secret-7", "controlled-secret-7"),
        ("password: controlled-pass-8", "controlled-pass-8"),
        ("api_key=controlled-key-9", "controlled-key-9"),
        ("API-KEY: controlled-key-10", "controlled-key-10"),
    ],
)
def test_sanitize_text_redacts_credential_shaped_content(
    dirty: str, secret: str
) -> None:
    from hermes_orchestrator.circleci import sanitize_text

    cleaned = sanitize_text(f"workflow deploy {dirty} failed")
    assert secret not in cleaned
    assert "[redacted]" in cleaned
    assert "deploy" in cleaned
    assert "failed" in cleaned


def test_sanitize_text_keeps_safe_actionable_names() -> None:
    from hermes_orchestrator.circleci import sanitize_text

    text = "pipeline 42 workflow build-and-test failed on job pytest-unit"
    assert sanitize_text(text) == text


def test_adapter_redacts_credentials_from_remote_names(
    adapter: CircleCiStatusAdapter, transport: FakeTransport
) -> None:
    """A remote-controlled name must never persist its secret verbatim."""

    transport.queue(
        "GET", PIPELINE_PATH, CircleCiResponse(200, page([pipeline_item()]))
    )
    transport.queue(
        "GET",
        WORKFLOW_PATH,
        CircleCiResponse(
            200,
            page(
                [
                    workflow_item(
                        status="failed",
                        name="deploy Circle-Token: controlled-secret end",
                    )
                ]
            ),
        ),
    )
    transport.queue(
        "GET",
        JOB_PATH,
        CircleCiResponse(
            200,
            page([job_item(name="job Authorization: Bearer controlled.jwt")]),
        ),
    )
    check = adapter.check(SLUG, branch="main", merge_sha=MERGE_SHA)
    assert check.outcome == "failure"
    joined = " ".join((check.reason, *check.evidence))
    assert "controlled-secret" not in joined
    assert "controlled.jwt" not in joined
    assert "[redacted]" in joined
    assert "deploy" in joined


@pytest.mark.parametrize(
    "scheme,payload",
    [
        ("Basic", "dXNlcjpwYXNz"),
        ("Bearer", "controlled.jwt.value"),
        ("Digest", "controlled-digest-response"),
        ("Negotiate", "controlled-negotiate-blob"),
        ("DPoP", "controlled-dpop-proof"),
        ("OAuth", "controlled-oauth-value"),
        ("X-Custom-Scheme", "controlled-custom-value"),
    ],
)
def test_sanitize_text_treats_authorization_values_as_opaque(
    scheme: str, payload: str
) -> None:
    """The Authorization value is opaque through the end of the field."""

    from hermes_orchestrator.circleci import sanitize_text

    cleaned = sanitize_text(
        f"job deploy Authorization: {scheme} {payload} trailing-context"
    )
    assert payload not in cleaned
    assert scheme not in cleaned
    assert "trailing-context" not in cleaned
    assert "[redacted]" in cleaned
    assert "deploy" in cleaned


def test_sanitize_text_redacts_multi_parameter_digest_authorization() -> None:
    """The reviewed reproduction: every Digest component must disappear."""

    from hermes_orchestrator.circleci import sanitize_text

    cleaned = sanitize_text(
        'job deploy Authorization: Digest username="Mufasa", realm="test", '
        'nonce="abc123nonce", response="deadbeef"'
    )
    for leaked in ("Mufasa", "realm", "abc123nonce", "deadbeef", "Digest"):
        assert leaked not in cleaned
    assert "[redacted]" in cleaned
    assert "deploy" in cleaned


def test_sanitize_text_redacts_multi_token_custom_scheme() -> None:
    from hermes_orchestrator.circleci import sanitize_text

    cleaned = sanitize_text(
        "job deploy Authorization=CustomScheme part-one part-two part-three"
    )
    for leaked in ("CustomScheme", "part-one", "part-two", "part-three"):
        assert leaked not in cleaned
    assert "[redacted]" in cleaned
    assert "deploy" in cleaned


def test_adapter_redacts_basic_authorization_payload(
    adapter: CircleCiStatusAdapter, transport: FakeTransport
) -> None:
    transport.queue(
        "GET", PIPELINE_PATH, CircleCiResponse(200, page([pipeline_item()]))
    )
    transport.queue(
        "GET",
        WORKFLOW_PATH,
        CircleCiResponse(
            200,
            page(
                [
                    workflow_item(
                        status="failed",
                        name="deploy Authorization: Basic dXNlcjpwYXNz end",
                    )
                ]
            ),
        ),
    )
    transport.queue("GET", JOB_PATH, CircleCiResponse(200, page([job_item()])))
    check = adapter.check(SLUG, branch="main", merge_sha=MERGE_SHA)
    assert check.outcome == "failure"
    joined = " ".join((check.reason, *check.evidence))
    assert "dXNlcjpwYXNz" not in joined
    assert "Basic" not in joined
    assert "[redacted]" in joined
    assert "deploy" in joined


def test_adapter_keeps_trusted_context_around_opaque_authorization(
    adapter: CircleCiStatusAdapter, transport: FakeTransport
) -> None:
    """Remote names are sanitized as their own field, so trusted pipeline
    and status context composed around them stays actionable."""

    digest_name = (
        'deploy Authorization: Digest username="Mufasa", realm="test", '
        'nonce="abc123nonce", response="deadbeef"'
    )
    transport.queue(
        "GET", PIPELINE_PATH, CircleCiResponse(200, page([pipeline_item()]))
    )
    transport.queue(
        "GET",
        WORKFLOW_PATH,
        CircleCiResponse(
            200, page([workflow_item(status="failed", name=digest_name)])
        ),
    )
    transport.queue(
        "GET",
        JOB_PATH,
        CircleCiResponse(
            200,
            page(
                [
                    job_item(
                        name="job Authorization=CustomScheme part-one part-two"
                    )
                ]
            ),
        ),
    )
    check = adapter.check(SLUG, branch="main", merge_sha=MERGE_SHA)
    assert check.outcome == "failure"
    joined = " ".join((check.reason, *check.evidence))
    for leaked in (
        "Mufasa",
        "abc123nonce",
        "deadbeef",
        "Digest",
        "CustomScheme",
        "part-one",
        "part-two",
    ):
        assert leaked not in joined
    assert "[redacted]" in joined
    assert "deploy" in joined
    # Trusted pipeline/status context composed after the sanitized remote
    # name remains actionable.
    assert "pipeline 42" in joined
    assert any(line.endswith("failed") for line in check.evidence)


# --- INFRA-446: a CANCELLED workflow is not a failed merge ----------------
#
# Payload shapes and identities below are the live pr2-reboot rows this
# issue was opened for, read out of ``ci_repair_wakes.packet_json``:
# merge 587ae98ec03f (PR #3714) pipeline 27676 workflow "Preview
# Deployment (Platform)" with jobs "Approve Reset Preview DB" (294175,
# an approval gate) and "Update Platform Preview Deployment" (294181),
# both canceled; and merge a7f91c6c63aa (PR #3713) pipeline 27526, the
# same shape except job 293648 genuinely FAILED.

PREVIEW_WORKFLOW = "Preview Deployment (Platform)"
SECOND_WORKFLOW_ID = "cccccccc-bbbb-cccc-dddd-eeeeeeeeeeee"
SECOND_JOB_PATH = f"/workflow/{SECOND_WORKFLOW_ID}/job"


def test_adapter_cancelled_workflow_without_a_failed_job_is_not_a_failure(
    adapter: CircleCiStatusAdapter, transport: FakeTransport
) -> None:
    """The exact pr2-reboot recurrence: an unapproved manual gate and the
    preview job it blocks are both CANCELED, every other check succeeded,
    and nothing ran to a failing verdict -- so there is no failed merge to
    record and nothing for a Builder to fix."""

    transport.queue(
        "GET", PIPELINE_PATH, CircleCiResponse(200, page([pipeline_item()]))
    )
    transport.queue(
        "GET",
        WORKFLOW_PATH,
        CircleCiResponse(
            200, page([workflow_item(name=PREVIEW_WORKFLOW, status="canceled")])
        ),
    )
    transport.queue(
        "GET",
        JOB_PATH,
        CircleCiResponse(
            200,
            page(
                [
                    job_item(
                        name="Approve Reset Preview DB",
                        status="canceled",
                        type="approval",
                        job_number=294175,
                    ),
                    job_item(
                        name="Update Platform Preview Deployment",
                        status="canceled",
                        type="build",
                        job_number=294181,
                    ),
                ]
            ),
        ),
    )

    check = adapter.check(SLUG, branch="main", merge_sha=MERGE_SHA)

    assert check.outcome == "success"
    # The durable reason must say what actually happened -- an operator
    # reading the ledger back has to tell a green pipeline from a stopped
    # one.
    assert check.reason == "no workflow failed (1 canceled without a failed job)"
    assert any(
        PREVIEW_WORKFLOW in line and "canceled without a failed job" in line
        for line in check.evidence
    )


def test_adapter_cancelled_workflow_with_a_failed_job_is_still_a_failure(
    adapter: CircleCiStatusAdapter, transport: FakeTransport
) -> None:
    """The negative case from the same project on the same day: the
    cancelled preview workflow of merge a7f91c6c carried a job that ran
    and FAILED (293648). Unchanged -- a failed row and a correction."""

    transport.queue(
        "GET", PIPELINE_PATH, CircleCiResponse(200, page([pipeline_item()]))
    )
    transport.queue(
        "GET",
        WORKFLOW_PATH,
        CircleCiResponse(
            200, page([workflow_item(name=PREVIEW_WORKFLOW, status="canceled")])
        ),
    )
    transport.queue(
        "GET",
        JOB_PATH,
        CircleCiResponse(
            200,
            page(
                [
                    job_item(
                        name="Approve Reset Preview DB",
                        status="canceled",
                        type="approval",
                        job_number=293650,
                    ),
                    job_item(
                        name="Update Platform Preview Deployment",
                        status="failed",
                        type="build",
                        job_number=293648,
                    ),
                ]
            ),
        ),
    )

    check = adapter.check(SLUG, branch="main", merge_sha=MERGE_SHA)

    assert check.outcome == "failure"
    assert check.reason == f"workflow {PREVIEW_WORKFLOW} canceled"
    assert any(
        "Update Platform Preview Deployment" in line and "failed" in line
        for line in check.evidence
    )


def test_adapter_auto_cancelled_workflow_with_no_approval_job_is_not_a_failure(
    adapter: CircleCiStatusAdapter, transport: FakeTransport
) -> None:
    """CircleCI auto-cancels the previous merge's preview the moment the
    next merge lands: a cancelled workflow with NO approval job at all.
    The manual-hold-success rule cannot see this one (it requires a held
    approval), which is why the cancelled rule is workflow-level."""

    transport.queue(
        "GET", PIPELINE_PATH, CircleCiResponse(200, page([pipeline_item()]))
    )
    transport.queue(
        "GET",
        WORKFLOW_PATH,
        CircleCiResponse(
            200, page([workflow_item(name=PREVIEW_WORKFLOW, status="canceled")])
        ),
    )
    transport.queue(
        "GET",
        JOB_PATH,
        CircleCiResponse(
            200,
            page(
                [
                    job_item(
                        name="Update Platform Preview Deployment",
                        status="canceled",
                        type="build",
                        job_number=294181,
                    )
                ]
            ),
        ),
    )

    check = adapter.check(SLUG, branch="main", merge_sha=MERGE_SHA)

    assert check.outcome == "success"


def test_adapter_cancelled_workflow_without_job_evidence_stays_a_failure(
    adapter: CircleCiStatusAdapter, transport: FakeTransport
) -> None:
    """"No job failed" is only ever claimed from a COMPLETE job snapshot.
    An unreadable job list leaves the cancelled workflow a failure,
    exactly as before INFRA-446."""

    transport.queue(
        "GET", PIPELINE_PATH, CircleCiResponse(200, page([pipeline_item()]))
    )
    transport.queue(
        "GET",
        WORKFLOW_PATH,
        CircleCiResponse(
            200, page([workflow_item(name=PREVIEW_WORKFLOW, status="canceled")])
        ),
    )
    transport.queue("GET", JOB_PATH, CircleCiResponse(500, {}))
    transport.queue("GET", JOB_PATH, CircleCiResponse(500, {}))

    check = adapter.check(SLUG, branch="main", merge_sha=MERGE_SHA)

    assert check.outcome == "failure"
    assert check.reason == f"workflow {PREVIEW_WORKFLOW} canceled"


def test_adapter_on_hold_with_a_cancelled_job_resolves_rather_than_stranding(
    adapter: CircleCiStatusAdapter, transport: FakeTransport
) -> None:
    """INFRA-333 P3's fall-through, closed the other way by INFRA-446: an
    on_hold workflow with a held approval plus a CANCELLED non-approval
    job is neither a failure nor a permanently nonterminal item -- it
    resolves as a manual hold success, so the merged item never strands."""

    transport.queue(
        "GET", PIPELINE_PATH, CircleCiResponse(200, page([pipeline_item()]))
    )
    transport.queue(
        "GET",
        WORKFLOW_PATH,
        CircleCiResponse(200, page([workflow_item(status="on_hold")])),
    )
    transport.queue(
        "GET",
        JOB_PATH,
        CircleCiResponse(
            200,
            page(
                [
                    job_item(
                        name="Approve Preview Deploy",
                        status="on_hold",
                        type="approval",
                    ),
                    job_item(
                        name=PREVIEW_WORKFLOW, status="canceled", type="build"
                    ),
                ]
            ),
        ),
    )

    check = adapter.check(SLUG, branch="main", merge_sha=MERGE_SHA)

    assert check.outcome == "success"
    assert any("manual hold success" in line for line in check.evidence)


def test_adapter_cancelled_workflow_beside_a_failed_workflow_is_a_failure(
    adapter: CircleCiStatusAdapter, transport: FakeTransport
) -> None:
    """A cancelled workflow never launders a SEPARATE workflow's failure
    in the same pipeline."""

    transport.queue(
        "GET", PIPELINE_PATH, CircleCiResponse(200, page([pipeline_item()]))
    )
    transport.queue(
        "GET",
        WORKFLOW_PATH,
        CircleCiResponse(
            200,
            page(
                [
                    workflow_item(name=PREVIEW_WORKFLOW, status="canceled"),
                    workflow_item(
                        id=SECOND_WORKFLOW_ID, name="build-test", status="failed"
                    ),
                ]
            ),
        ),
    )
    transport.queue(
        "GET",
        JOB_PATH,
        CircleCiResponse(
            200,
            page([job_item(name="Update Platform Preview", status="canceled")]),
        ),
    )
    transport.queue(
        "GET",
        SECOND_JOB_PATH,
        CircleCiResponse(200, page([job_item(name="pytest", status="failed")])),
    )

    check = adapter.check(SLUG, branch="main", merge_sha=MERGE_SHA)

    assert check.outcome == "failure"
    assert check.reason == "workflow build-test failed"
    assert any("pytest" in line and "failed" in line for line in check.evidence)


# --- INFRA-446 critique: the empty-snapshot hole, and the fail-open trade ---


def test_adapter_cancelled_workflow_with_no_actionable_job_stays_a_failure(
    adapter: CircleCiStatusAdapter, transport: FakeTransport
) -> None:
    """Critique F3. A workflow auto-cancelled BEFORE its jobs were created
    reports an EMPTY job list -- not a list of cancelled jobs. "No job
    failed" is a claim about job-level evidence, so an empty snapshot
    must not buy it: this is the CircleCI form of a required workflow
    that never ran being called green, and it fails closed exactly like
    an unreadable job list."""

    transport.queue(
        "GET", PIPELINE_PATH, CircleCiResponse(200, page([pipeline_item()]))
    )
    transport.queue(
        "GET",
        WORKFLOW_PATH,
        CircleCiResponse(
            200, page([workflow_item(name=PREVIEW_WORKFLOW, status="canceled")])
        ),
    )
    transport.queue("GET", JOB_PATH, CircleCiResponse(200, page([])))

    check = adapter.check(SLUG, branch="main", merge_sha=MERGE_SHA)

    assert check.outcome == "failure"
    assert check.reason == f"workflow {PREVIEW_WORKFLOW} canceled"


def test_adapter_cancelled_workflow_with_only_an_approval_job_stays_a_failure(
    adapter: CircleCiStatusAdapter, transport: FakeTransport
) -> None:
    """Critique F3, the other half: approval jobs have never been part of
    the actionable set, so a snapshot holding only a cancelled approval
    gate carries no more job-level evidence than an empty one."""

    transport.queue(
        "GET", PIPELINE_PATH, CircleCiResponse(200, page([pipeline_item()]))
    )
    transport.queue(
        "GET",
        WORKFLOW_PATH,
        CircleCiResponse(
            200, page([workflow_item(name=PREVIEW_WORKFLOW, status="canceled")])
        ),
    )
    transport.queue(
        "GET",
        JOB_PATH,
        CircleCiResponse(
            200,
            page(
                [
                    job_item(
                        name="Approve Reset Preview DB",
                        status="canceled",
                        type="approval",
                        job_number=294175,
                    )
                ]
            ),
        ),
    )

    check = adapter.check(SLUG, branch="main", merge_sha=MERGE_SHA)

    assert check.outcome == "failure"
    assert check.reason == f"workflow {PREVIEW_WORKFLOW} canceled"


def test_adapter_cancelled_workflow_with_a_running_job_is_not_a_failure(
    adapter: CircleCiStatusAdapter, transport: FakeTransport
) -> None:
    """Critique F11, stated as a deliberate trade: a cancelled workflow
    whose snapshot still shows a RUNNING actionable job classifies
    success -- fail-OPEN on a non-terminal snapshot. The alternative
    writes a durable ``failed`` row (and a Builder correction) for a
    cancel-propagation race between the workflow row and its job rows,
    which re-creates the very bug INFRA-446 exists to remove. Nothing
    here whitelists statuses: ``canceled`` is in ``WORKFLOW_FAILURE``, so
    a non-blocking exclusion would produce ``failure``, not
    ``nonterminal``."""

    transport.queue(
        "GET", PIPELINE_PATH, CircleCiResponse(200, page([pipeline_item()]))
    )
    transport.queue(
        "GET",
        WORKFLOW_PATH,
        CircleCiResponse(
            200, page([workflow_item(name=PREVIEW_WORKFLOW, status="canceled")])
        ),
    )
    transport.queue(
        "GET",
        JOB_PATH,
        CircleCiResponse(
            200,
            page(
                [
                    job_item(
                        name="Update Platform Preview Deployment",
                        status="running",
                        type="build",
                        job_number=294181,
                    )
                ]
            ),
        ),
    )

    check = adapter.check(SLUG, branch="main", merge_sha=MERGE_SHA)

    assert check.outcome == "success"
    assert check.reason == "no workflow failed (1 canceled without a failed job)"


def test_adapter_cancelled_workflow_with_a_terminated_unknown_job_is_a_failure(
    adapter: CircleCiStatusAdapter, transport: FakeTransport
) -> None:
    """Correction 850aca1f: ``terminated-unknown`` is CircleCI's terminal
    "the job died and the platform cannot say why" status. It is not a
    pass, so a cancelled workflow whose only actionable job ended there
    stays a failure, exactly as on the base tree. The first shape of this
    rule was a deny-list ("no actionable job in
    ``_HELD_FAILURE_STATUSES``") and this status was in no list at all, so
    the same snapshot classified ``success | no workflow failed (1
    canceled without a failed job)``."""

    transport.queue(
        "GET", PIPELINE_PATH, CircleCiResponse(200, page([pipeline_item()]))
    )
    transport.queue(
        "GET",
        WORKFLOW_PATH,
        CircleCiResponse(
            200, page([workflow_item(name=PREVIEW_WORKFLOW, status="canceled")])
        ),
    )
    transport.queue(
        "GET",
        JOB_PATH,
        CircleCiResponse(
            200,
            page(
                [
                    job_item(
                        name="Update Platform Preview Deployment",
                        status="terminated-unknown",
                        type="build",
                        job_number=294181,
                    )
                ]
            ),
        ),
    )

    check = adapter.check(SLUG, branch="main", merge_sha=MERGE_SHA)

    assert check.outcome == "failure"
    assert check.reason == f"workflow {PREVIEW_WORKFLOW} canceled"
    # The deciding job must reach the durable packet: it is the only
    # thing the offline restore proof below can ever read back, and a
    # status outside ``_JOB_FAILURE`` used to leave no job line at all.
    assert any(
        "Update Platform Preview Deployment" in line
        and "terminated-unknown" in line
        for line in check.evidence
    )
    assert not packet_evidence_proves_no_job_failed("; ".join(check.evidence))


# --- INFRA-509: per-project non-blocking CI workflows -----------------------

MISSION_CONTROL_WORKFLOW = "Preview Deployment (Mission Control)"
MC_WORKFLOW_ID = "dddddddd-dddd-dddd-dddd-dddddddddddd"


def _mc_non_blocking_adapter(client: CircleCiClient) -> CircleCiStatusAdapter:
    """A real adapter that declares ``MISSION_CONTROL_WORKFLOW`` (only)
    non-blocking for THIS test's ``SLUG`` -- resolved by the adapter
    itself from the exact ``project_slug`` it is asked about (critique
    F2), never a per-``check()``-call argument."""

    return CircleCiStatusAdapter(
        client,
        non_blocking_workflows=lambda slug: (
            frozenset({MISSION_CONTROL_WORKFLOW}) if slug == SLUG else frozenset()
        ),
    )


def test_adapter_declared_non_blocking_workflow_failure_is_not_a_failure(
    client: CircleCiClient, transport: FakeTransport
) -> None:
    """The exact pr2-reboot/INFRA-509 scenario: the ECR referrer cap makes
    ``Build MC Client Image`` fail outright (not cancelled -- a real
    ``failed`` terminal status), beside an ordinary successful workflow.
    Naming the Mission Control workflow non-blocking settles the
    pipeline as success with a note, and never fetches that workflow's
    jobs at all -- the name match is the whole rule."""

    transport.queue(
        "GET", PIPELINE_PATH, CircleCiResponse(200, page([pipeline_item()]))
    )
    transport.queue(
        "GET",
        WORKFLOW_PATH,
        CircleCiResponse(
            200,
            page(
                [
                    workflow_item(),
                    workflow_item(
                        id=MC_WORKFLOW_ID,
                        name=MISSION_CONTROL_WORKFLOW,
                        status="failed",
                    ),
                ]
            ),
        ),
    )

    check = _mc_non_blocking_adapter(client).check(
        SLUG, branch="main", merge_sha=MERGE_SHA
    )

    assert check.outcome == "success"
    assert check.reason == "no workflow failed (1 non-blocking workflow)"
    assert any(
        MISSION_CONTROL_WORKFLOW in line and "non-blocking workflow" in line
        for line in check.evidence
    )
    # No job list was ever requested for the excluded workflow.
    assert not any(
        method == "GET" and path == JOB_PATH for method, path, _ in transport.calls
    )


def test_adapter_non_blocking_list_does_not_shield_an_unlisted_workflow(
    client: CircleCiClient, transport: FakeTransport
) -> None:
    """A failure in a workflow the project has NOT named stays a failure,
    exactly as today -- the non-blocking declaration is a narrow
    allowlist keyed on the exact workflow name, never a blanket
    suppression."""

    transport.queue(
        "GET", PIPELINE_PATH, CircleCiResponse(200, page([pipeline_item()]))
    )
    transport.queue(
        "GET",
        WORKFLOW_PATH,
        CircleCiResponse(200, page([workflow_item(status="failed")])),
    )
    transport.queue("GET", JOB_PATH, CircleCiResponse(200, page([job_item()])))

    # Declares Mission Control non-blocking -- NOT "build-test", the
    # workflow that actually failed here.
    check = _mc_non_blocking_adapter(client).check(
        SLUG, branch="main", merge_sha=MERGE_SHA
    )

    assert check.outcome == "failure"
    assert check.reason == "workflow build-test failed"


def test_adapter_non_blocking_workflow_canceled_after_a_failed_job_succeeds(
    client: CircleCiClient, transport: FakeTransport
) -> None:
    """Critique F1: CircleCI auto-cancels the previous merge's preview
    workflow when the next merge lands (INFRA-446, ~595-598) -- which can
    leave a LISTED workflow ``canceled`` behind a job that already
    ``failed``. That job-level evidence must never resurrect a failure
    for a workflow declared non-blocking by name: no job list is ever
    fetched for it, so job-level evidence can never even exist to
    resurrect one."""

    transport.queue(
        "GET", PIPELINE_PATH, CircleCiResponse(200, page([pipeline_item()]))
    )
    transport.queue(
        "GET",
        WORKFLOW_PATH,
        CircleCiResponse(
            200,
            page(
                [
                    workflow_item(),
                    workflow_item(
                        id=MC_WORKFLOW_ID,
                        name=MISSION_CONTROL_WORKFLOW,
                        status="canceled",
                    ),
                ]
            ),
        ),
    )
    # No job-list response is queued for the Mission Control workflow:
    # if the adapter fetched it, ``FakeTransport.request`` would raise
    # on the unqueued call and fail this test outright.

    check = _mc_non_blocking_adapter(client).check(
        SLUG, branch="main", merge_sha=MERGE_SHA
    )

    assert check.outcome == "success"
    assert check.reason == "no workflow failed (1 non-blocking workflow)"
    assert not any(
        method == "GET" and path == JOB_PATH for method, path, _ in transport.calls
    )


def test_adapter_non_blocking_workflow_on_hold_with_a_failed_job_succeeds(
    client: CircleCiClient, transport: FakeTransport
) -> None:
    """Critique F1's twin: a LISTED workflow ``on_hold`` behind a job
    that already failed must settle success too -- ``held_failing``
    (the mechanism that would otherwise unhide exactly this failure
    behind a pending approval) never sees a non-blocking workflow at
    all."""

    transport.queue(
        "GET", PIPELINE_PATH, CircleCiResponse(200, page([pipeline_item()]))
    )
    transport.queue(
        "GET",
        WORKFLOW_PATH,
        CircleCiResponse(
            200,
            page(
                [
                    workflow_item(),
                    workflow_item(
                        id=MC_WORKFLOW_ID,
                        name=MISSION_CONTROL_WORKFLOW,
                        status="on_hold",
                    ),
                ]
            ),
        ),
    )
    # No job-list response is queued for the Mission Control workflow --
    # same guarantee as above.

    check = _mc_non_blocking_adapter(client).check(
        SLUG, branch="main", merge_sha=MERGE_SHA
    )

    assert check.outcome == "success"
    assert check.reason == "no workflow failed (1 non-blocking workflow)"
    assert not any(
        method == "GET" and path == JOB_PATH for method, path, _ in transport.calls
    )


def test_adapter_non_blocking_workflow_that_actually_succeeded_carries_no_note(
    client: CircleCiClient, transport: FakeTransport
) -> None:
    """Critique F4: a listed workflow that just succeeded contributes
    nothing to the non-blocking evidence -- an all-green pipeline (every
    workflow, listed or not, actually successful) still reads plain "all
    workflows succeeded", not a note that names a workflow nothing was
    ever wrong with."""

    transport.queue(
        "GET", PIPELINE_PATH, CircleCiResponse(200, page([pipeline_item()]))
    )
    transport.queue(
        "GET",
        WORKFLOW_PATH,
        CircleCiResponse(
            200,
            page(
                [
                    workflow_item(),
                    workflow_item(
                        id=MC_WORKFLOW_ID,
                        name=MISSION_CONTROL_WORKFLOW,
                        status="success",
                    ),
                ]
            ),
        ),
    )

    check = _mc_non_blocking_adapter(client).check(
        SLUG, branch="main", merge_sha=MERGE_SHA
    )

    assert check.outcome == "success"
    assert check.reason == "all workflows succeeded"


# --- INFRA-446 critique F2: the same rule, applied to a RETAINED packet ---
#
# Every string below is a real ``ci_merge_ledger.packet_json`` evidence
# value read from a ``.backup`` of the live state db, in both formats the
# packet writer has ever produced (with and without the provider label
# and the pipeline/workflow/job ids).

_LIVE_CANCELLED_ONLY = (
    "CircleCI merge 587ae98ec03f183b6ef905e9779eed3d083e0599: pipeline 27676 "
    "(1fef9652-07d8-4c68-b7bb-040c1d6a283c) workflow Preview Deployment "
    "(Platform) (51fecb91-5a26-48d4-988b-e33952fbb0b3) canceled; job Approve "
    "Reset Preview DB (294175) canceled; job Update Platform Preview "
    "Deployment (294181) canceled"
)
_LIVE_WITH_A_FAILED_JOB = (
    "CircleCI merge a7f91c6c63aa6849441621233521929eb684f524: pipeline 27526 "
    "(44f5b177-e445-41e6-abec-38b474375b59) workflow Preview Deployment "
    "(Platform) (c522afbe-2819-4001-9afd-163eda75bffc) canceled; job Approve "
    "Reset Preview DB (293650) canceled; job Update Platform Preview "
    "Deployment (293648) failed"
)
_LIVE_LEGACY_FORMAT = (
    "merge 273bdbb82be53a8e6128b0b1c70418bd577badfa: pipeline 25856 workflow "
    "Preview Deployment (Platform) canceled; job Approve Reset Preview DB "
    "canceled; job Update Platform Preview Deployment canceled"
)
_LIVE_TRUNCATED = (
    "CircleCI merge 3846109afd5db212d5bfd49d2674763052e5c54f: pipeline 26731 "
    "(520e7b74-9576-4045-9fde-800cfddf833c) workflow Preview Deployment "
    "(Platform) (7cea2a35-ce72-44bb-9256-1f62a88eb343) canceled; job Approve "
    "Reset Preview DB (286501) canceled; job Bui\u2026"
)
_LIVE_FAILED_WORKFLOW = (
    "CircleCI merge db53e41ac83379eaed78557f8cdb792a66f85c48: pipeline 26975 "
    "(ec585a97-05bd-4f26-939e-15e29547c625) workflow Preview Deployment "
    "(Platform) (8efa147a-fc70-4496-9069-1e05d4f7a8a7) failed; job Update "
    "Platform Preview Deployment (288596) failed"
)


def test_packet_evidence_proves_a_live_cancelled_only_failure() -> None:
    """Both formats of the real cancelled-only packets prove it; the
    workflow name's own parentheses are never mistaken for a status."""

    assert packet_evidence_proves_no_job_failed(_LIVE_CANCELLED_ONLY)
    assert packet_evidence_proves_no_job_failed(_LIVE_LEGACY_FORMAT)


def test_packet_evidence_refuses_anything_it_cannot_read_completely() -> None:
    """Fail-closed on every shape that is not a complete cancelled-only
    snapshot -- a genuinely failed job (the live a7f91c6c row), a failed
    workflow, evidence ``sanitize_text`` truncated mid-line (the live
    3846109a row), an unreadable job list, an empty snapshot, and
    nothing at all."""

    assert not packet_evidence_proves_no_job_failed(_LIVE_WITH_A_FAILED_JOB)
    assert not packet_evidence_proves_no_job_failed(_LIVE_FAILED_WORKFLOW)
    assert not packet_evidence_proves_no_job_failed(_LIVE_TRUNCATED)
    assert not packet_evidence_proves_no_job_failed(
        "CircleCI merge " + "3" * 40 + ": pipeline 1 workflow preview "
        "canceled; job details unavailable"
    )
    assert not packet_evidence_proves_no_job_failed(
        "CircleCI merge " + "3" * 40 + ": pipeline 1 workflow preview canceled"
    )
    assert not packet_evidence_proves_no_job_failed(None)
    assert not packet_evidence_proves_no_job_failed("")
