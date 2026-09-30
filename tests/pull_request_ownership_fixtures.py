"""INFRA-532 test support: seed the durable proof that the Harness
opened a pull request -- a ``published`` ``candidate_pull_requests`` row,
exactly the shape ``PullPublicationJournal.complete`` leaves -- so a
fixture's pull request is "ours" to every pull-request-aware path."""

from __future__ import annotations

from typing import Any


def seed_harness_pull(
    database: Any,
    *,
    project_key: str,
    repository: str,
    pr_number: int,
    head_ref: str,
    head_sha: str,
    base_ref: str = "main",
) -> None:
    stamp = "2026-09-24T00:00:00+00:00"
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO candidate_pull_requests(publication_id, project_key, "
            "repository, head_ref, head_sha, base_ref, first_event_id, state, "
            "pr_number, request_json, response_json, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, 'published', ?, '{}', ?, ?, ?)",
            (
                f"pub-{project_key}-{pr_number}",
                project_key,
                repository,
                head_ref,
                head_sha,
                base_ref,
                f"evt-{project_key}-{pr_number}",
                pr_number,
                f'{{"number": {pr_number}}}',
                stamp,
                stamp,
            ),
        )


def every_pull_request_harness_opened(
    project_key: str, repository: str, pr_number: int
) -> bool:
    """A :data:`~hermes_orchestrator.pull_request_ownership.HarnessOpened`
    for fixtures whose GitHub double models ONLY pull requests the
    Harness opened (the pre-INFRA-532 world). Passed explicitly, because
    no production collaborator has a default that counts every pull
    request as ours."""

    return True
