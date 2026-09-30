"""Minimal, idempotent Linear workflow projection.

Hermes owns a deliberately small slice of a Linear issue: the workflow
status and the assignee. :class:`LinearProjection` is the complete set of
fields it may ever write, and every label in it must be configured for
the team (:class:`~hermes_orchestrator.config.LinearStatusIds`).

**A supported planning SOURCE status is not an invalid mapping.**
INFRA-349: an issue can legitimately sit in a workflow state Hermes never
projects TO -- a team's initial "Backlog" state is the ordinary example.
Reading such an issue is not a configuration defect, so it must not be
reported as one. The distinction is drawn from Linear's own
``WorkflowState.type``, read by the same ``Issue`` query
:meth:`LinearClient.validate_issue` already runs:

* the state id matches exactly one configured id -> that configured
  label is the logical status (an explicitly configured "Backlog" id is
  simply one of them);
* no configured id matches, but the state's type is a PLANNING type
  (:data:`_PLANNING_STATE_TYPES` -- Linear's ``backlog`` and
  ``unstarted``) -> the source-only logical status
  :data:`BACKLOG_STATUS`. Nothing is assumed about the team's
  configuration and no id is invented; the issue is simply known to be
  in planning, which is the only fact a forward projection needs;
* anything else -- a ``started``, ``completed`` or ``canceled`` state
  that is not configured, an unknown type, or no type at all -- is an
  INVALID MAPPING and still raises "Linear issue has an unknown or
  ambiguous configured status", exactly as before. So does a state id
  that matches two configured labels.

:data:`BACKLOG_STATUS` is a source-only status. It never appears in
:class:`LinearProjection`'s ``status`` literal, so Hermes can never
project an issue INTO Backlog; it only ever moves such an issue FORWARD
to a requested configured status, exactly as it does from "Todo" (see
:data:`_ALLOWED_STATUS_TRANSITIONS`). Reaching "Done" from a planning
source stays gated by the same narrow, evidence-bound carve-outs that
already gate it from "Todo" -- no new terminal completion authority.
"""

from __future__ import annotations

import json
import threading
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Literal, Protocol

import httpx
from pydantic import BaseModel, ConfigDict

from hermes_orchestrator.db import Database

_ISSUE_QUERY = """
query Issue($id: String!) {
  issue(id: $id) {
    id
    identifier
    updatedAt
    priority
    state { id name type }
    assignee { id }
    team { id }
  }
}
""".strip()

#: INFRA-540: the batched form of :data:`_ISSUE_QUERY` -- the same
#: fields for every issue of one team whose number is in ``$numbers``,
#: so a caller ranking many issues spends one request, not one per issue.
#: INFRA-609: plus the issue's own ``relations`` -- a ``duplicate``
#: relation there means THIS issue duplicates ``relatedIssue`` (Linear's
#: "Mark as duplicate of"; the canonical issue sees it only under
#: ``inverseRelations``), parsed into :attr:`LinearIssue.duplicate_of`.
_ISSUES_BY_NUMBER_QUERY = """
query IssuesByNumber($team: String!, $numbers: [Float!]!, $first: Int!) {
  issues(
    first: $first
    filter: { team: { key: { eq: $team } }, number: { in: $numbers } }
  ) {
    nodes {
      id
      identifier
      updatedAt
      priority
      state { id name type }
      assignee { id }
      team { id }
      relations(first: 50) { nodes { type relatedIssue { identifier } } }
    }
  }
}
""".strip()

#: Issues per batched request; well under Linear's page size limit.
ISSUE_BATCH_SIZE = 100

#: INFRA-572: :meth:`LinearIssueReader.list_open_issues` walks a team's
#: OPEN issues page by page. A bound, not a tuning knob: a team with more
#: than ``_TEAM_ISSUES_MAX_PAGES * ISSUE_BATCH_SIZE`` (2000) open issues
#: is far outside anything this reconciliation is sized for, so the read
#: raises rather than silently truncating the result a caller reconciles
#: the graph against.
_TEAM_ISSUES_MAX_PAGES = 20

#: INFRA-572: every OPEN issue for a team -- the read
#: ``work-graph linear-reconcile`` uses to find Linear issues with no
#: matching graph node. Same fields as :data:`_ISSUE_QUERY` /
#: :data:`_ISSUES_BY_NUMBER_QUERY` so :func:`_parse_issue` parses every
#: node unchanged. "Open" is filtered server-side by ``state.type``, the
#: same field :data:`LinearIssue.state_type` already carries and the
#: module docstring already treats as the source of truth for
#: completed/canceled -- not by the workflow-label ``status`` string, so
#: "open" here includes both ``backlog`` and ``unstarted`` (triage and
#: not-yet-started issues alike), not just actively worked ones. Filtered
#: on the team's internal id, not its short key: unlike
#: :data:`_ISSUES_BY_NUMBER_QUERY`, which only ever ranks issues already
#: known by identifier (``TEAM-123``, so the short key is enough to scope
#: the batch), this is a team-wide listing, and Linear's ``team.key``
#: filter is not guaranteed collision-free the way an internal id is.
_TEAM_ISSUES_QUERY = """
query TeamIssues($team: ID!, $first: Int!, $after: String) {
  issues(
    first: $first
    after: $after
    filter: {
      team: { id: { eq: $team } }
      state: { type: { nin: ["completed", "canceled"] } }
    }
  ) {
    nodes {
      id
      identifier
      updatedAt
      priority
      state { id name type }
      assignee { id }
      team { id }
    }
    pageInfo { hasNextPage endCursor }
  }
}
""".strip()

#: INFRA-487: the update answers with the fields a projection writes, so
#: :meth:`LinearClient.project` verifies the write from Linear's own
#: answer to it. A separate read straight after the write can be served
#: the pre-write issue (INFRA-426: the assignee landed, the read-back said
#: it had not), which reported a correct projection as failed.
_ISSUE_UPDATE_MUTATION = """
mutation IssueUpdate($id: String!, $input: IssueUpdateInput!) {
  issueUpdate(id: $id, input: $input) {
    success
    issue { id updatedAt state { id } assignee { id } }
  }
}
""".strip()

#: The source-only logical status of an issue that is still in planning.
#: Deliberately absent from :class:`LinearProjection`'s ``status``
#: literal: Hermes reads it, and never writes it.
BACKLOG_STATUS = "Backlog"

#: How long a Linear projection EXECUTION CLAIM stays live before it
#: lapses and becomes re-claimable (INFRA-349, Sol a08be9ae packet 2).
#: Generous next to one bounded read/mutate/verify round trip, short next
#: to the recovery cadence (``resume_settlements``), so an interrupted
#: worker never blocks its own replay for long and never holds a
#: permanent claim.
CLAIM_TTL_SECONDS = 120.0
#: Explicit budget for the async GraphQL client (httpx defaults to 5 seconds).
LINEAR_HTTP_TIMEOUT = httpx.Timeout(connect=10.0, read=30.0, write=30.0, pool=10.0)

#: Linear ``WorkflowState.type`` values that mean "not started yet".
#: Both of Linear's planning types are treated as planning SOURCES: a
#: team that files new work straight into an "unstarted" Todo-shaped
#: state Hermes has not been given an id for is in exactly the same
#: position as one that files it into "Backlog", and in both cases the
#: only fact a forward projection needs is that the issue has not
#: started. ``started``/``completed``/``canceled`` are NOT here: an
#: unconfigured state of those types stays an invalid mapping.
_PLANNING_STATE_TYPES = frozenset({"backlog", "unstarted"})

_CONFIGURED_STATUS_TRANSITIONS = frozenset(
    {
        ("Todo", "In Development"),
        ("In Development", "Review"),
        ("Review", "In Development"),
        ("Review", "QA"),
        ("Review", "Done"),
        ("QA", "In Development"),
        ("QA", "Done"),
    }
)

#: INFRA-349: forward moves out of a planning source. A ``Backlog``
#: source is treated exactly like ``Todo`` -- it is moved FORWARD to the
#: requested configured status -- and, like ``Todo``, it can never reach
#: ``Done`` through this allow-list. The non-terminal configured
#: statuses are listed rather than derived so that adding a status to
#: :class:`LinearProjection` is a deliberate decision here too.
_BACKLOG_FORWARD_TARGETS = ("In Development", "Review", "QA")

_ALLOWED_STATUS_TRANSITIONS = _CONFIGURED_STATUS_TRANSITIONS | frozenset(
    (BACKLOG_STATUS, target) for target in _BACKLOG_FORWARD_TARGETS
)


class LinearProjection(BaseModel):
    """The complete set of workflow fields Harness may change."""

    model_config = ConfigDict(extra="forbid")

    status: Literal["Todo", "In Development", "Review", "QA", "Done"] | None = None
    assignee_alias: Literal["operator", "ryan"]


@dataclass(frozen=True, slots=True)
class LinearIssue:
    """Current Linear fields required to calculate a minimal update."""

    issue_id: str
    linear_id: str
    status: str
    state_id: str
    assignee_id: str | None
    team_id: str
    revision: str
    #: Linear's own ``WorkflowState.type`` for :attr:`state_id` --
    #: ``backlog``, ``unstarted``, ``started``, ``completed`` or
    #: ``canceled``. ``None`` when the response carried no type at all,
    #: which is treated as UNKNOWN (never as a planning source), so a
    #: truncated or unexpected payload can never widen what Hermes
    #: considers a legitimate source status.
    state_type: str | None = None
    #: Linear's issue priority: ``1`` Urgent .. ``4`` Low, ``None`` for
    #: "No priority" (Linear's ``0``) or an absent/malformed value.
    priority: int | None = None
    #: INFRA-609: the identifier of the issue this one duplicates (its
    #: one ``duplicate`` relation). ``None`` when the read did not ask for
    #: relations, when there is none, or when several name different
    #: issues -- never a guess.
    duplicate_of: str | None = None


@dataclass(frozen=True, slots=True)
class ProjectionResult:
    """Journal-safe outcome of one requested projection."""

    issue_id: str
    changed_fields: tuple[str, ...]
    source_revision: str
    response_revision: str

    def as_record(self) -> dict[str, Any]:
        """Return a JSON-compatible result."""

        return {
            "issue_id": self.issue_id,
            "changed_fields": list(self.changed_fields),
            "source_revision": self.source_revision,
            "response_revision": self.response_revision,
        }

    @classmethod
    def from_record(cls, value: Mapping[str, Any]) -> ProjectionResult:
        """Rehydrate a completed effect result."""

        return cls(
            issue_id=str(value["issue_id"]),
            changed_fields=tuple(str(item) for item in value["changed_fields"]),
            source_revision=str(value["source_revision"]),
            response_revision=str(value["response_revision"]),
        )


class LinearTransport(Protocol):
    """GraphQL execution boundary used by the projection client."""

    async def execute(
        self,
        operation: str,
        query: str,
        variables: dict[str, Any],
    ) -> dict[str, Any]: ...


class LinearGraphQLTransport:
    """HTTP transport for Linear's GraphQL endpoint."""

    def __init__(
        self,
        token: str,
        *,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        if not token:
            raise ValueError("Linear token is required")
        self._token = token
        self._client = client

    async def execute(
        self,
        operation: str,
        query: str,
        variables: dict[str, Any],
    ) -> dict[str, Any]:
        """Execute one named operation and return its data object."""

        owns_client = self._client is None
        # Never httpx's 5 second default: a slow Linear answer must not
        # read as a transport failure.
        client = self._client or httpx.AsyncClient(timeout=LINEAR_HTTP_TIMEOUT)
        try:
            response = await client.post(
                "https://api.linear.app/graphql",
                headers={"Authorization": self._token},
                json={
                    "operationName": operation,
                    "query": query,
                    "variables": variables,
                },
            )
            answered = _graphql_error_answer(response)
            if answered is None:
                response.raise_for_status()
                payload = response.json()
            else:
                payload = answered
        finally:
            if owns_client:
                await client.aclose()
        return _graphql_data(payload)


class LinearRateLimited(ConnectionError):
    """INFRA-352: Linear answered ``RATELIMITED`` -- transient, retried like
    a transport failure, never read as a refusal of the request itself."""


def _graphql_error_answer(response: httpx.Response) -> dict[str, Any] | None:
    """A GraphQL error ANSWER Linear sent with a 4xx status (Linear reports
    validation, not-found and permission errors as a JSON ``errors`` body,
    on HTTP 200 or 400). Returned as the payload so it is classified by
    :func:`_graphql_data` exactly like a 200 error answer -- never as a
    transport failure by ``raise_for_status``. 429, 5xx and any 4xx with no
    ``errors`` body stay transport failures."""

    if not 400 <= response.status_code < 500 or response.status_code == 429:
        return None
    try:
        payload = response.json()
    except ValueError:
        return None
    if isinstance(payload, dict) and payload.get("errors"):
        return payload
    return None


def _graphql_data(payload: Any) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise ValueError("Linear returned a non-object response")
    errors = payload.get("errors")
    if errors:
        codes = {
            str((error.get("extensions") or {}).get("code") or "")
            for error in errors
            if isinstance(error, dict)
        }
        if "RATELIMITED" in codes:
            raise LinearRateLimited("Linear rate limited the request")
        raise RuntimeError("Linear GraphQL operation failed")
    data = payload.get("data")
    if not isinstance(data, dict):
        raise ValueError("Linear response is missing data")
    return data


def _parse_issue(issue_id: str, data: dict[str, Any]) -> LinearIssue:
    issue = data.get("issue")
    if not isinstance(issue, dict):
        raise ValueError(f"Linear issue not found: {issue_id}")
    state = issue.get("state")
    assignee = issue.get("assignee")
    team = issue.get("team")
    if not isinstance(state, dict):
        raise ValueError("Linear issue is missing state")
    if not isinstance(team, dict):
        raise ValueError("Linear issue is missing team")
    return LinearIssue(
        issue_id=str(issue["identifier"]),
        linear_id=str(issue["id"]),
        status=str(state["name"]),
        state_id=str(state["id"]),
        assignee_id=(str(assignee["id"]) if isinstance(assignee, dict) else None),
        team_id=str(team["id"]),
        revision=str(issue["updatedAt"]),
        state_type=(
            str(state["type"]) if isinstance(state.get("type"), str) else None
        ),
        priority=_parse_priority(issue.get("priority")),
        duplicate_of=_parse_duplicate_of(issue.get("relations")),
    )


def _parse_duplicate_of(relations: object) -> str | None:
    """INFRA-609: the one issue a ``relations`` connection says this issue
    duplicates, or ``None`` (absent, malformed, none, or ambiguous)."""

    nodes = relations.get("nodes") if isinstance(relations, dict) else None
    if not isinstance(nodes, list):
        return None
    targets: set[str] = set()
    for node in nodes:
        if not isinstance(node, dict) or node.get("type") != "duplicate":
            continue
        related = node.get("relatedIssue")
        identifier = related.get("identifier") if isinstance(related, dict) else None
        if isinstance(identifier, str) and identifier:
            targets.add(identifier)
    return targets.pop() if len(targets) == 1 else None


def _parse_priority(value: object) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    number = int(value)
    return number if 1 <= number <= 4 else None


#: INFRA-616: pooled connections one :class:`LinearIssueReader` keeps;
#: also the bound on its concurrent reads (startup reconciliation reads
#: at most ``reconcile.LINEAR_READ_CONCURRENCY`` issues at once).
READER_MAX_CONNECTIONS = 8


class LinearIssueReader:
    """Bounded synchronous read-only issue reads for startup reconciliation.

    Runs the same strict ``Issue`` query as the projection client but over
    a plain synchronous transport, so the startup reconciler can project
    pending effects without an event loop. It can only read; there is no
    mutation surface here at all.
    """

    def __init__(
        self,
        token: str,
        *,
        client: httpx.Client | None = None,
        timeout: float = 10.0,
    ) -> None:
        if not token:
            raise ValueError("Linear token is required")
        self._token = token
        self._client = client
        self._timeout = timeout
        # INFRA-616: one pooled client per reader, created on first use
        # and shared by every read (thread-safe), instead of a fresh
        # client -- and TLS handshake -- per call. An injected client is
        # the caller's and is never closed here.
        self._owned: httpx.Client | None = None
        self._owned_lock = threading.Lock()

    def _http(self) -> httpx.Client:
        if self._client is not None:
            return self._client
        with self._owned_lock:
            if self._owned is None or self._owned.is_closed:
                self._owned = httpx.Client(
                    timeout=self._timeout,
                    limits=httpx.Limits(
                        max_connections=READER_MAX_CONNECTIONS,
                        max_keepalive_connections=READER_MAX_CONNECTIONS,
                    ),
                )
            return self._owned

    def close(self) -> None:
        """Close the reader's own pooled client (a later read reopens)."""

        with self._owned_lock:
            owned, self._owned = self._owned, None
        if owned is not None:
            owned.close()

    def get_issue(self, issue_id: str) -> LinearIssue:
        client = self._http()
        response = client.post(
            "https://api.linear.app/graphql",
            headers={"Authorization": self._token},
            json={
                "operationName": "Issue",
                "query": _ISSUE_QUERY,
                "variables": {"id": issue_id},
            },
        )
        response.raise_for_status()
        payload = response.json()
        return _parse_issue(issue_id, _graphql_data(payload))

    def get_issue_comments(self, issue_id: str) -> list[LinearComment]:
        """INFRA-604: read one issue's most recent comments (read-only)."""

        client = self._http()
        response = client.post(
            "https://api.linear.app/graphql",
            headers={"Authorization": self._token},
            json={
                "operationName": "IssueComments",
                "query": _ISSUE_COMMENTS_QUERY,
                "variables": {"id": issue_id, "first": ISSUE_COMMENTS_LIMIT},
            },
        )
        response.raise_for_status()
        payload = response.json()
        return _parse_comments(issue_id, _graphql_data(payload))

    def get_issues(self, issue_ids: Sequence[str]) -> dict[str, LinearIssue]:
        """Read many issues by identifier (``TEAM-123``), batched per team
        and :data:`ISSUE_BATCH_SIZE` numbers per request.

        Returns the issues Linear answered with, keyed by identifier. An
        id that is not ``TEAM-<number>`` or that Linear does not return
        (deleted, archived, or since moved to another team) is simply
        absent. Any transport or GraphQL failure raises, so the caller
        sees an outage as one exception rather than as missing issues.
        """

        numbers_by_team: dict[str, list[int]] = {}
        for issue_id in dict.fromkeys(issue_ids):
            team, _, number = issue_id.rpartition("-")
            if team and number.isdigit():
                numbers_by_team.setdefault(team, []).append(int(number))
        issues: dict[str, LinearIssue] = {}
        client = self._http()
        for team, numbers in numbers_by_team.items():
            for start in range(0, len(numbers), ISSUE_BATCH_SIZE):
                chunk = numbers[start : start + ISSUE_BATCH_SIZE]
                response = client.post(
                    "https://api.linear.app/graphql",
                    headers={"Authorization": self._token},
                    json={
                        "operationName": "IssuesByNumber",
                        "query": _ISSUES_BY_NUMBER_QUERY,
                        "variables": {
                            "team": team,
                            "numbers": chunk,
                            "first": len(chunk),
                        },
                    },
                )
                response.raise_for_status()
                data = _graphql_data(response.json())
                connection = data.get("issues")
                nodes = (
                    connection.get("nodes")
                    if isinstance(connection, dict)
                    else None
                )
                if not isinstance(nodes, list):
                    raise ValueError("Linear response is missing issues")
                for node in nodes:
                    if not isinstance(node, dict):
                        raise ValueError("Linear returned a malformed issue")
                    issue = _parse_issue(
                        str(node.get("identifier")), {"issue": node}
                    )
                    issues[issue.issue_id] = issue
        return issues

    def list_open_issues(self, team_id: str) -> list[LinearIssue]:
        """Read every OPEN (not completed/canceled) issue for one team.

        INFRA-572: the one bulk read ``work-graph linear-reconcile`` needs
        to find Linear issues with no matching graph node or admitted
        row -- ``get_issues`` only answers for ids already known, which
        is exactly the id a missing-issue check does not have. ``team_id``
        is Linear's internal team id (``settings.linear.teams[
        project.linear_team].team_id`` -- the same resolution
        ``task_linear_sync.py`` and ``runtime.py`` already do), NOT
        ``ProjectConfig.linear_team``: that field is only an alias into
        ``config/linear.yaml``'s ``teams:`` map, and several projects can
        (and do) share one team, so it is never itself a Linear team
        identifier.

        Paginates up to :data:`_TEAM_ISSUES_MAX_PAGES` pages of
        :data:`ISSUE_BATCH_SIZE`; raises if the team has more open issues
        than that bound covers rather than silently returning a partial
        list.
        """

        issues: list[LinearIssue] = []
        client = self._http()
        after: str | None = None
        for _ in range(_TEAM_ISSUES_MAX_PAGES):
            response = client.post(
                "https://api.linear.app/graphql",
                headers={"Authorization": self._token},
                json={
                    "operationName": "TeamIssues",
                    "query": _TEAM_ISSUES_QUERY,
                    "variables": {
                        "team": team_id,
                        "first": ISSUE_BATCH_SIZE,
                        "after": after,
                    },
                },
            )
            response.raise_for_status()
            data = _graphql_data(response.json())
            connection = data.get("issues")
            nodes = (
                connection.get("nodes") if isinstance(connection, dict) else None
            )
            if not isinstance(nodes, list):
                raise ValueError("Linear response is missing issues")
            for node in nodes:
                if not isinstance(node, dict):
                    raise ValueError("Linear returned a malformed issue")
                issues.append(
                    _parse_issue(str(node.get("identifier")), {"issue": node})
                )
            page_info = (
                connection.get("pageInfo")
                if isinstance(connection, dict)
                else None
            )
            has_next = (
                bool(page_info.get("hasNextPage"))
                if isinstance(page_info, dict)
                else False
            )
            if not has_next:
                return issues
            after = (
                page_info.get("endCursor") if isinstance(page_info, dict) else None
            )
            if not after:
                raise ValueError(
                    f"Linear team {team_id!r} page reported hasNextPage "
                    "with no endCursor -- cannot continue pagination"
                )
        raise ValueError(
            f"Linear team {team_id!r} has more open issues than "
            f"{_TEAM_ISSUES_MAX_PAGES * ISSUE_BATCH_SIZE} -- list_open_issues "
            "bound exceeded"
        )


@dataclass(frozen=True, slots=True)
class ExternalEffect:
    """One durable external effect journal entry."""

    effect_id: str
    state: str
    request: dict[str, Any]
    response: dict[str, Any] | None


def projection_request(issue_id: str, target: LinearProjection) -> dict[str, Any]:
    """The one stable, TARGET-ONLY journal payload for a projection.

    This is the byte-identical request both writers of a pending
    ``external_effects`` row must agree on: the local activation
    transaction that journals the row without any live Linear client
    (``ExternalEffectStore.begin_in`` from
    ``cells._activate_issue_transaction``) and
    :meth:`LinearClient.project`, which ADOPTS that same row before its
    first network operation. It deliberately carries nothing observed
    from Linear (no revision, no computed diff) so the payload is a
    pure function of the requested target and every replay matches it
    exactly.
    """

    return {"issue_id": issue_id, "target": target.model_dump(mode="json")}


def _effect_from_row(row: Any) -> ExternalEffect:
    return ExternalEffect(
        effect_id=str(row["effect_id"]),
        state=str(row["state"]),
        request=json.loads(row["request_json"]),
        response=(
            json.loads(row["response_json"])
            if row["response_json"] is not None
            else None
        ),
    )


def _same_projection_request(
    existing: dict[str, Any], requested: dict[str, Any]
) -> bool:
    """Match target-only and legacy envelopes for the same projection."""

    if existing == requested:
        return True
    target_keys = {"issue_id", "target"}
    legacy_keys = target_keys | {"source_revision", "changed_fields"}
    if (set(existing), set(requested)) not in (
        (legacy_keys, target_keys),
        (target_keys, legacy_keys),
    ):
        return False
    return all(existing.get(key) == requested.get(key) for key in target_keys)


class ExternalEffectStore:
    """Durably suppress duplicate Linear effects across retries and restarts."""

    def __init__(self, database: Database) -> None:
        self._database = database

    @staticmethod
    def begin_in(
        connection: Any,
        effect_id: str,
        *,
        target: str,
        request: dict[str, Any],
    ) -> ExternalEffect:
        """Create or adopt a pending effect on an already-open connection.

        The live-client-free journaling primitive: it writes on the
        caller's own connection/transaction (e.g. the local activation
        transaction in ``cells._activate_issue_transaction``), so the
        pending row commits atomically with the local work it projects,
        before any live Linear client even exists. An existing entry
        with the identical request is adopted untouched — pending or
        completed — and a different request for the same effect id is
        refused exactly like :meth:`begin` refuses it.
        """

        row = connection.execute(
            "SELECT effect_id, state, request_json, response_json "
            "FROM external_effects WHERE effect_id = ?",
            (effect_id,),
        ).fetchone()
        if row is not None:
            existing = _effect_from_row(row)
            if not _same_projection_request(existing.request, request):
                raise ValueError("effect_id was already used for another request")
            return existing

        now = datetime.now(UTC).isoformat()
        request_json = json.dumps(request, sort_keys=True, separators=(",", ":"))
        connection.execute(
            "INSERT INTO external_effects("
            "effect_id, adapter, operation, target, state, request_json, "
            "response_json, created_at, updated_at"
            ") VALUES (?, 'linear', 'project', ?, 'pending', ?, NULL, ?, ?)",
            (effect_id, target, request_json, now, now),
        )
        return ExternalEffect(effect_id, "pending", request, None)

    def begin(
        self,
        effect_id: str,
        *,
        target: str,
        request: dict[str, Any],
    ) -> ExternalEffect:
        """Create a pending effect or return the matching existing entry."""

        existing = self.get(effect_id)
        if existing is not None:
            if not _same_projection_request(existing.request, request):
                raise ValueError("effect_id was already used for another request")
            return existing

        with self._database.transaction() as connection:
            return self.begin_in(
                connection, effect_id, target=target, request=request
            )

    def complete(
        self,
        effect_id: str,
        response: dict[str, Any],
    ) -> ExternalEffect:
        """Record a completed response for future idempotent retries."""

        response_json = json.dumps(response, sort_keys=True, separators=(",", ":"))
        now = datetime.now(UTC).isoformat()
        with self._database.transaction() as connection:
            connection.execute(
                "UPDATE external_effects SET state = 'completed', "
                "response_json = ?, updated_at = ?, claim_owner = NULL, "
                "claim_expires_at = NULL WHERE effect_id = ?",
                (response_json, now, effect_id),
            )
        completed = self.get(effect_id)
        if completed is None:
            raise RuntimeError("completed effect disappeared")
        return completed

    def retire(self, effect_id: str, *, reason: str) -> ExternalEffect:
        """Complete an effect WITHOUT writing, recording a durable reason.

        INFRA-349 (Sol a08be9ae packets 2 and 3): the "completed-without-
        write" disposition. A pending projection whose obligation a LATER,
        durably-proven lifecycle target has superseded must not be
        executed -- writing it would walk the issue backwards -- and must
        not be left pending forever either. :meth:`retire` closes it with
        the same terminal state :meth:`complete` uses, plus an explicit
        ``retired``/``reason`` response so an operator reading the journal
        can see WHY nothing was written. The claim is cleared with it, so
        a retired row never holds one.
        """

        return self.complete(effect_id, {"retired": True, "reason": reason})

    @staticmethod
    def retire_in(connection: Any, effect_id: str, *, reason: str) -> None:
        """Complete an effect WITHOUT writing, on the caller's own connection.

        INFRA-487: the transaction-sharing counterpart of :meth:`retire`
        -- see :meth:`begin_in` for why a caller needs this open-
        connection form. It lets a caller journal the durable reason as
        an EVENT in the exact same transaction as the retire itself,
        rather than in a second, separately-committed write.
        """

        response = {"retired": True, "reason": reason}
        response_json = json.dumps(response, sort_keys=True, separators=(",", ":"))
        now = datetime.now(UTC).isoformat()
        connection.execute(
            "UPDATE external_effects SET state = 'completed', "
            "response_json = ?, updated_at = ?, claim_owner = NULL, "
            "claim_expires_at = NULL WHERE effect_id = ?",
            (response_json, now, effect_id),
        )

    def claim(
        self,
        effect_id: str,
        *,
        target: str,
        owner: str,
        ttl_seconds: float = CLAIM_TTL_SECONDS,
        now: datetime | None = None,
    ) -> bool:
        """Take the durable, per-ISSUE execution claim for one effect.

        INFRA-349 (Sol a08be9ae packet 2). The claim is the serialization
        authority a Linear projection worker must hold BEFORE it crosses
        the network, and it is acquired in its OWN short transaction --
        never held open across the call itself.

        Exclusivity is per ``target`` (the Linear issue id every
        projection row carries), not merely per effect id, because the
        race packet 2 reproduces is between two DIFFERENT effects for one
        issue: an older ``linear:<issue>:review:<review>`` move to Review
        and a newer ``after-merge`` / ``merge-settled-done`` move to QA or
        Done. One compare-and-set therefore requires, atomically:

        * this row is still ``pending`` (a completed or retired effect is
          never executed again), and
        * its own claim is absent or LAPSED (an interrupted worker is
          re-claimable; no claim is permanent), and
        * no OTHER linear projection row for the same issue holds a live
          claim.

        Returns ``True`` only for the one worker that won. A ``False``
        return is not an error: the caller holds its obligation, leaves
        the row exactly as found, and retries at the next recovery
        boundary.
        """

        moment = now or datetime.now(UTC)
        stamp = moment.isoformat()
        expires_at = (moment + timedelta(seconds=ttl_seconds)).isoformat()
        with self._database.transaction() as connection:
            cursor = connection.execute(
                "UPDATE external_effects SET claim_owner = ?, "
                "claim_expires_at = ?, updated_at = ? "
                "WHERE effect_id = ? AND state = 'pending' "
                "AND (claim_owner IS NULL OR claim_expires_at IS NULL "
                "     OR claim_expires_at <= ?) "
                "AND NOT EXISTS ("
                "  SELECT 1 FROM external_effects other "
                "  WHERE other.adapter = 'linear' "
                "    AND other.operation = 'project' "
                "    AND other.target = ? AND other.effect_id <> ? "
                "    AND other.claim_owner IS NOT NULL "
                "    AND other.claim_expires_at > ?)",
                (
                    owner,
                    expires_at,
                    stamp,
                    effect_id,
                    stamp,
                    target,
                    effect_id,
                    stamp,
                ),
            )
            return cursor.rowcount == 1

    def release(self, effect_id: str, *, owner: str) -> None:
        """Drop a claim this exact owner still holds on a pending effect.

        A completed (or retired) row already cleared its claim, so this is
        a no-op there; a claim another owner has since taken over after
        this one lapsed is left untouched.
        """

        now = datetime.now(UTC).isoformat()
        with self._database.transaction() as connection:
            connection.execute(
                "UPDATE external_effects SET claim_owner = NULL, "
                "claim_expires_at = NULL, updated_at = ? "
                "WHERE effect_id = ? AND state = 'pending' "
                "AND claim_owner = ?",
                (now, effect_id, owner),
            )

    def claim_of(self, effect_id: str) -> tuple[str | None, str | None]:
        """The effect's durable ``(claim_owner, claim_expires_at)``."""

        row = self._database.execute(
            "SELECT claim_owner, claim_expires_at FROM external_effects "
            "WHERE effect_id = ?",
            (effect_id,),
        ).fetchone()
        if row is None:
            return (None, None)
        owner = row["claim_owner"]
        expires_at = row["claim_expires_at"]
        return (
            None if owner is None else str(owner),
            None if expires_at is None else str(expires_at),
        )

    def get(self, effect_id: str) -> ExternalEffect | None:
        """Read one effect from the durable journal."""

        row = self._database.execute(
            "SELECT effect_id, state, request_json, response_json "
            "FROM external_effects WHERE effect_id = ?",
            (effect_id,),
        ).fetchone()
        if row is None:
            return None
        return _effect_from_row(row)


# -- INFRA-352: planning-field operations for dashboard-edited tasks ----------
#
# The workflow projection above never writes title/description. A task a
# person edits in the dashboard may be linked to a Linear issue; its
# planning text then projects through these three narrow operations over
# the SAME transport, driven only by ``task_linear_sync`` from the pending
# ``external_effects`` rows ``task_edits`` journals with the local edit.

_ISSUE_CREATE_MUTATION = """
mutation IssueCreate($input: IssueCreateInput!) {
  issueCreate(input: $input) {
    success
    issue { id identifier }
  }
}
""".strip()

_ISSUE_IDENTITY_QUERY = """
query IssueIdentity($id: String!) {
  issue(id: $id) {
    id
    identifier
  }
}
""".strip()


class LinearProjectionNotApplied(RuntimeError):
    """INFRA-487: Linear accepted a projection update (``success``) but its
    own answer to that write does not hold the target. The answer is the
    write's result, not a later read, so the identical write cannot land
    differently on a retry: callers retire the obligation and report it
    once instead of replaying it at every recovery boundary."""


def _written_projection(issue: Mapping[str, Any]) -> tuple[str, str | None]:
    """The ``(state id, assignee id)`` an ``IssueUpdate`` answer reports."""

    state = issue.get("state")
    if not isinstance(state, dict) or "id" not in state:
        raise ValueError("Linear issue update is missing its state")
    if "assignee" not in issue:
        raise ValueError("Linear issue update is missing its assignee")
    assignee = issue["assignee"]
    return (
        str(state["id"]),
        str(assignee["id"]) if isinstance(assignee, dict) else None,
    )


class LinearRequestRejected(RuntimeError):
    """Linear answered and refused the request itself (a GraphQL
    validation error), and no issue exists under the request's id: the
    same request can never succeed, so it must end ``failed``, not be
    retried as if the transport had failed."""


class LinearIssueMissing(ValueError):
    """Linear answered, and the named issue does not exist (or is not
    readable with this token). A validation outcome, not a transport
    failure: retrying the same request cannot change it."""


async def read_linear_issue(transport: LinearTransport, issue_id: str) -> LinearIssue:
    """Read one issue by identifier; :class:`LinearIssueMissing` when
    Linear answers without it (a GraphQL error or a null issue)."""

    try:
        data = await transport.execute("Issue", _ISSUE_QUERY, {"id": issue_id})
    except RuntimeError as error:
        # ``_graphql_data`` raises RuntimeError only for a GraphQL-level
        # error answer, which is how Linear reports an unknown entity.
        raise LinearIssueMissing(issue_id) from error
    if not isinstance(data.get("issue"), dict):
        raise LinearIssueMissing(issue_id)
    return _parse_issue(issue_id, data)


async def update_linear_issue_text(
    transport: LinearTransport, linear_id: str, fields: Mapping[str, str]
) -> None:
    """Set exactly ``fields`` (``title``/``description``) on one issue.
    Idempotent by construction: it sets values, it never appends."""

    unknown = set(fields) - {"title", "description"}
    if unknown or not fields:
        raise ValueError(f"unsupported Linear planning fields: {sorted(unknown)!r}")
    try:
        data = await transport.execute(
            "IssueUpdate",
            _ISSUE_UPDATE_MUTATION,
            {"id": linear_id, "input": dict(fields)},
        )
    except RuntimeError as refused:
        # A GraphQL error answer (no write permission, archived issue, a
        # rejected value): the same request can never succeed.
        raise LinearRequestRejected("Linear rejected the issue update") from refused
    result = data.get("issueUpdate")
    if not isinstance(result, dict) or result.get("success") is not True:
        raise LinearRequestRejected("Linear issue update did not succeed")


async def create_linear_issue(
    transport: LinearTransport,
    *,
    issue_uuid: str,
    team_id: str,
    title: str,
    description: str,
    priority: int | None = None,
) -> tuple[str, str]:
    """Create an issue under the caller's STABLE ``issue_uuid`` and return
    ``(linear_id, identifier)``.

    ``priority`` (INFRA-546 correction db8ffa36 packet 3) is Linear's own
    0-4 priority; it is sent in the ``IssueCreate`` input only when set.

    Linear accepts a client-chosen issue ``id`` and refuses a second
    create with the same one, so a retry after a lost response either
    creates nothing new (refused) or finds the issue by that id and
    adopts it -- never a duplicate issue.
    """

    fields: dict[str, object] = {
        "id": issue_uuid,
        "teamId": team_id,
        "title": title,
        "description": description,
    }
    if priority is not None:
        fields["priority"] = priority
    try:
        data = await transport.execute(
            "IssueCreate", _ISSUE_CREATE_MUTATION, {"input": fields}
        )
        result = data.get("issueCreate")
        if not isinstance(result, dict) or result.get("success") is not True:
            raise RuntimeError("Linear issue create did not succeed")
        issue = result.get("issue")
    except RuntimeError as refused:
        # Possibly already created by an earlier attempt whose response
        # was lost: adopt it by its stable id. Linear answered this probe
        # (a transport failure propagates and is retried), so no issue
        # under the id means the create itself was rejected.
        try:
            data = await transport.execute(
                "IssueIdentity", _ISSUE_IDENTITY_QUERY, {"id": issue_uuid}
            )
        except RuntimeError:
            data = {}
        issue = data.get("issue")
        if not isinstance(issue, dict):
            raise LinearRequestRejected("Linear rejected the issue create") from (
                refused
            )
    if not isinstance(issue, dict):
        raise ValueError("Linear issue create is missing its issue")
    return str(issue["id"]), str(issue["identifier"])


#: INFRA-604: the seat decision-request comment. Like ``IssueCreate`` it
#: carries a client-chosen STABLE ``id``, so a retry after a lost
#: response is refused (or adopted by :data:`_COMMENT_IDENTITY_QUERY`)
#: rather than posting the comment twice.
_COMMENT_CREATE_MUTATION = """
mutation CommentCreate($input: CommentCreateInput!) {
  commentCreate(input: $input) {
    success
    comment { id }
  }
}
""".strip()

_COMMENT_IDENTITY_QUERY = """
query CommentIdentity($id: String!) {
  comment(id: $id) {
    id
  }
}
""".strip()

#: INFRA-604: the reconcile's read of one issue's comments (bounded to
#: the most recent :data:`ISSUE_COMMENTS_LIMIT`).
ISSUE_COMMENTS_LIMIT = 100

_ISSUE_COMMENTS_QUERY = """
query IssueComments($id: String!, $first: Int!) {
  issue(id: $id) {
    identifier
    comments(first: $first) {
      nodes { id body createdAt }
    }
  }
}
""".strip()


@dataclass(frozen=True, slots=True)
class LinearComment:
    """One Linear issue comment as the INFRA-604 reconcile reads it."""

    comment_id: str
    body: str
    created_at: str


async def create_linear_comment(
    transport: LinearTransport,
    *,
    comment_uuid: str,
    issue_linear_id: str,
    body: str,
) -> str:
    """Post one comment under the caller's STABLE ``comment_uuid`` and
    return its Linear id (INFRA-604).

    The same exactly-once shape as :func:`create_linear_issue`: a retry
    after a lost response is refused by Linear (the id already exists)
    and is adopted by probing that id, so replay never posts twice. No
    comment under the id after a refusal means the create itself was
    rejected -- :class:`LinearRequestRejected`, never retried.
    """

    try:
        data = await transport.execute(
            "CommentCreate",
            _COMMENT_CREATE_MUTATION,
            {"input": {"id": comment_uuid, "issueId": issue_linear_id, "body": body}},
        )
        result = data.get("commentCreate")
        if not isinstance(result, dict) or result.get("success") is not True:
            raise RuntimeError("Linear comment create did not succeed")
        comment = result.get("comment")
    except RuntimeError as refused:
        try:
            data = await transport.execute(
                "CommentIdentity", _COMMENT_IDENTITY_QUERY, {"id": comment_uuid}
            )
        except RuntimeError:
            data = {}
        comment = data.get("comment")
        if not isinstance(comment, dict):
            raise LinearRequestRejected("Linear rejected the comment create") from (
                refused
            )
    if not isinstance(comment, dict) or not comment.get("id"):
        raise ValueError("Linear comment create is missing its comment")
    return str(comment["id"])


def _parse_comments(issue_id: str, data: dict[str, Any]) -> list[LinearComment]:
    issue = data.get("issue")
    if not isinstance(issue, dict):
        raise ValueError(f"Linear issue not found: {issue_id}")
    connection = issue.get("comments")
    nodes = connection.get("nodes") if isinstance(connection, dict) else None
    if not isinstance(nodes, list):
        raise ValueError("Linear response is missing comments")
    comments: list[LinearComment] = []
    for node in nodes:
        if not isinstance(node, dict) or not node.get("id"):
            raise ValueError("Linear returned a malformed comment")
        comments.append(
            LinearComment(
                comment_id=str(node["id"]),
                body=str(node.get("body") or ""),
                created_at=str(node.get("createdAt") or ""),
            )
        )
    return comments


class LinearClient:
    """Read current Linear state and apply the smallest approved projection."""

    def __init__(
        self,
        *,
        transport: LinearTransport,
        effects: ExternalEffectStore,
        status_ids: Mapping[str, str],
        assignee_ids: Mapping[str, str],
        expected_team_id: str | None = None,
    ) -> None:
        self._transport = transport
        self._effects = effects
        self._status_ids = dict(status_ids)
        self._assignee_ids = dict(assignee_ids)
        self._expected_team_id = expected_team_id

    async def get_issue(self, issue_id: str) -> LinearIssue:
        """Read the fields required for an idempotent projection."""

        data = await self._transport.execute(
            "Issue",
            _ISSUE_QUERY,
            {"id": issue_id},
        )
        return _parse_issue(issue_id, data)

    async def validate_issue(self, issue_id: str) -> LinearIssue:
        """Read an issue and fail closed when it belongs to another team."""

        issue = await self.get_issue(issue_id)
        self._validate_team(issue)
        return issue

    async def project(
        self,
        issue_id: str,
        target: LinearProjection,
        effect_id: str,
    ) -> ProjectionResult:
        """Apply only differing state or assignee values exactly once.

        Activation supplies a target-only row before this call. Other flows
        retain the revision-bearing journal that protects newer Linear edits.
        """

        requested_target = projection_request(issue_id, target)
        effect = self._effects.get(effect_id)
        if effect is not None:
            if not _same_projection_request(effect.request, requested_target):
                raise ValueError("effect_id was already used for another request")
            if effect.state == "completed" and effect.response is not None:
                return ProjectionResult.from_record(effect.response)
        target_only = effect is not None and "source_revision" not in effect.request

        issue = await self.validate_issue(issue_id)
        update: dict[str, str] = {}
        changed_fields: list[str] = []
        target_state_id: str | None = None
        if target.status is not None:
            try:
                target_state_id = self._status_ids[target.status]
            except KeyError as error:
                raise ValueError(
                    f"Linear status {target.status} is not configured for this team"
                ) from error
        try:
            target_assignee_id = self._assignee_ids[target.assignee_alias]
        except KeyError as error:
            raise ValueError(
                f"Linear assignee {target.assignee_alias} is not configured"
            ) from error

        target_matches = (
            target_state_id is None or issue.state_id == target_state_id
        ) and issue.assignee_id == target_assignee_id
        if effect is not None and target_matches:
            result = ProjectionResult(
                issue_id=issue_id,
                changed_fields=tuple(effect.request.get("changed_fields", ())),
                source_revision=str(
                    effect.request.get("source_revision", issue.revision)
                ),
                response_revision=issue.revision,
            )
            self._effects.complete(effect_id, result.as_record())
            return result
        if (
            effect is not None
            and not target_only
            and effect.request.get("source_revision") != issue.revision
        ):
            raise RuntimeError("Linear issue changed after projection began")

        if target_state_id is not None and issue.state_id != target_state_id:
            current_status = self._logical_status(issue)
            acceptance_projection = (
                current_status == "Done"
                and target.status == "In Development"
                and effect_id.startswith(f"linear:{issue_id}:acceptance-hold:")
            ) or (
                current_status == "In Development"
                and target.status == "Done"
                and effect_id.startswith(
                    f"linear:{issue_id}:acceptance-satisfied:"
                )
            )
            # INFRA-230 (Sol d3b5c972): a second narrow, evidence-gated
            # carve-out mirroring ``acceptance_projection`` above. The
            # reconciler (``linear_reconcile.LinearQueueReconciler
            # .project_completed``) is the only caller that ever mints
            # an effect id with this prefix, and it does so exclusively
            # for an admitted issue that is already locally ``done``
            # AND has a durable, exact settled-merge proof (a merged
            # review row joined to a settled ``merge_settlements`` row)
            # -- never merely because a caller asked for Done. This does
            # not widen the plain allow-list: an ordinary effect id
            # still refuses Todo/In Development -> Done exactly as
            # before.
            # INFRA-349: a planning SOURCE (``BACKLOG_STATUS``) is
            # accepted here exactly where "Todo" already is, and for the
            # same reason -- it is a not-yet-started source status, not
            # a new authority. The gate itself is unchanged: only the
            # reconciler mints this effect-id prefix, and only for an
            # issue that is already locally ``done`` with a durable,
            # exact settled-merge proof.
            merge_settled_projection = (
                current_status in ("Todo", "In Development", BACKLOG_STATUS)
                and target.status == "Done"
                and effect_id.startswith(
                    f"linear:{issue_id}:merge-settled-done:"
                )
            )
            if (
                (current_status, target.status) not in _ALLOWED_STATUS_TRANSITIONS
                and not acceptance_projection
                and not merge_settled_projection
            ):
                raise ValueError(
                    f"Linear status transition {current_status} -> "
                    f"{target.status} is not allowed"
                )
            update["stateId"] = target_state_id
            changed_fields.append("status")
        if issue.assignee_id != target_assignee_id:
            update["assigneeId"] = target_assignee_id
            changed_fields.append("assignee")

        if effect is None:
            effect = self._effects.begin(
                effect_id,
                target=issue_id,
                request={
                    **requested_target,
                    "source_revision": issue.revision,
                    "changed_fields": changed_fields,
                },
            )

        response_revision = issue.revision
        if update:
            data = await self._transport.execute(
                "IssueUpdate",
                _ISSUE_UPDATE_MUTATION,
                {"id": issue.linear_id, "input": update},
            )
            update_result = data.get("issueUpdate")
            if (
                not isinstance(update_result, dict)
                or update_result.get("success") is not True
            ):
                raise RuntimeError("Linear issue update did not succeed")
            updated_issue = update_result.get("issue")
            if not isinstance(updated_issue, dict):
                raise ValueError("Linear issue update is missing its issue")
            written_state_id, written_assignee_id = _written_projection(
                updated_issue
            )
            if target_state_id is not None and written_state_id != target_state_id:
                raise LinearProjectionNotApplied(
                    "Linear status projection verification failed: the "
                    f"accepted update left state {written_state_id!r}, not "
                    f"{target.status!r} ({target_state_id!r})"
                )
            if written_assignee_id != target_assignee_id:
                raise LinearProjectionNotApplied(
                    "Linear assignee projection verification failed: the "
                    f"accepted update left assignee {written_assignee_id!r}, "
                    f"not {target.assignee_alias!r} ({target_assignee_id!r})"
                )
            response_revision = str(updated_issue["updatedAt"])

        result = ProjectionResult(
            issue_id=issue_id,
            changed_fields=tuple(changed_fields),
            source_revision=issue.revision,
            response_revision=response_revision,
        )
        self._effects.complete(effect_id, result.as_record())
        return result

    def _logical_status(self, issue: LinearIssue) -> str:
        """The logical status of ``issue``'s current workflow state.

        INFRA-349: the one owner of the supported-source vs
        invalid-mapping distinction described in this module's
        docstring. An exact single configured id match wins; failing
        that, a PLANNING state type (:data:`_PLANNING_STATE_TYPES`)
        yields the source-only :data:`BACKLOG_STATUS`; everything else
        -- an unconfigured started/terminal/unknown state, a state with
        no type at all, or an id configured under two labels -- raises
        the unchanged invalid-mapping error.
        """

        matches = [
            name
            for name, configured_id in self._status_ids.items()
            if configured_id == issue.state_id
        ]
        if len(matches) == 1:
            return matches[0]
        if not matches and issue.state_type in _PLANNING_STATE_TYPES:
            return BACKLOG_STATUS
        raise ValueError(
            "Linear issue has an unknown or ambiguous configured status"
        )

    def _validate_team(self, issue: LinearIssue) -> None:
        if (
            self._expected_team_id is not None
            and issue.team_id != self._expected_team_id
        ):
            raise ValueError(
                f"Linear issue {issue.issue_id} is not in the configured Linear team"
            )


class ProjectLinearRouter:
    """Route validated issue projections through project-scoped Linear clients."""

    def __init__(
        self,
        *,
        clients: Mapping[str, LinearClient],
        project_for_issue: Callable[[str], str],
    ) -> None:
        self._clients = dict(clients)
        self._project_for_issue = project_for_issue

    async def validate(self, project_key: str, issue_id: str) -> LinearIssue:
        """Prove issue/team routing before a Claude lead can start."""

        return await self._client(project_key).validate_issue(issue_id)

    async def project(
        self,
        issue_id: str,
        target: LinearProjection,
        effect_id: str,
    ) -> ProjectionResult:
        """Project using the issue's already-admitted project registration."""

        project_key = self._project_for_issue(issue_id)
        return await self._client(project_key).project(issue_id, target, effect_id)

    def _client(self, project_key: str) -> LinearClient:
        try:
            return self._clients[project_key]
        except KeyError as error:
            raise ValueError(f"unregistered Linear project: {project_key}") from error
