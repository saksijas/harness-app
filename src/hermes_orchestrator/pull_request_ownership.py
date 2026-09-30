"""The ONE answer to "did the Harness open this pull request?" (INFRA-532).

Every pull-request-aware path -- publication slot occupancy, stacking
behind an aggregate or repair-custody pull request, the INFRA-447
release walk's slot-holder heads, the intake gate's "one open pull
request toward the integration branch" count, the administrative
re-proof, and INFRA-469's discovery-based closing -- asks this module,
and only this module, whether a pull request GitHub listed or
discovered is the Harness's own. A pull request that is not is
invisible to all of them: never counted, stacked behind, waited on,
commented on or closed.

"Ours" is proven from DURABLE state the Harness itself wrote, never from
anything GitHub says about the pull request:

- a ``candidate_pull_requests`` row carrying its number -- written only
  when this Harness's publisher created (or, for its own lost create
  response, re-adopted) the pull request. A row that later left
  ``published`` (``refuse_published`` clears ``pr_number``) still names
  it through the ``number`` its ``response_json`` audit trail keeps, and
  a create REFUSED for a mismatched response (INFRA-566) journals the
  number of the pull request it nonetheless opened there too, in the
  refusal's own transaction; or
- an ``aggregate_pull_requests`` designation naming it; or
- a ``ci_repair_custody`` row naming it.

Repository, head branch and head SHA prove only WHERE a pull request is,
never WHO opened it. The author (``user.login``) is not proof either:
the operator's own pull requests share the Harness publishing login
(INFRA-532 narrows the INFRA-469 ownership test, which accepted it).

Every consumer takes the predicate as a REQUIRED :data:`HarnessOpened`
(``harness_ownership(database)`` in production): there is no default
that silently counts every pull request as ours.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from typing import Any, Protocol

#: ``(project_key, repository, pr_number) -> bool`` -- the ownership
#: predicate every pull-request-aware collaborator is composed with.
type HarnessOpened = Callable[[str, str, int], bool]


class _NumberedPull(Protocol):
    @property
    def repository(self) -> str: ...

    @property
    def number(self) -> int: ...


def harness_opened_pull_request(
    reader: Any, project_key: str, *, repository: str, pr_number: int
) -> bool:
    """``True`` exactly when durable Harness state names this pull request
    (see the module docstring). ``reader`` is anything with an sqlite3-style
    ``execute`` -- a :class:`~hermes_orchestrator.db.Database` or an open
    connection. Read-only; never touches GitHub."""

    journaled = reader.execute(
        "SELECT 1 FROM candidate_pull_requests WHERE project_key = ? "
        "AND repository = ? AND (pr_number = ? OR (json_valid(response_json) "
        "AND json_extract(response_json, '$.number') = ?)) LIMIT 1",
        (project_key, repository, pr_number, pr_number),
    ).fetchone()
    if journaled is not None:
        return True
    for table in ("aggregate_pull_requests", "ci_repair_custody"):
        row = reader.execute(
            f"SELECT 1 FROM {table} WHERE project_key = ? AND repository = ? "
            "AND pr_number = ? LIMIT 1",
            (project_key, repository, pr_number),
        ).fetchone()
        if row is not None:
            return True
    return False


def harness_ownership(reader: Any) -> HarnessOpened:
    """The production :data:`HarnessOpened` over ``reader`` (a
    :class:`~hermes_orchestrator.db.Database`)."""

    def opened(project_key: str, repository: str, pr_number: int) -> bool:
        return harness_opened_pull_request(
            reader, project_key, repository=repository, pr_number=pr_number
        )

    return opened


def harness_opened_pulls[PullT: _NumberedPull](
    harness_opened: HarnessOpened, project_key: str, pulls: Iterable[PullT]
) -> tuple[PullT, ...]:
    """``pulls`` with every pull request the Harness did not open removed,
    order preserved -- the filter every GitHub listing passes through
    before any slot, stacking or count decision is made on it."""

    return tuple(
        pull
        for pull in pulls
        if harness_opened(project_key, pull.repository, pull.number)
    )
