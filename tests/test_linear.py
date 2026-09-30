from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from pydantic import ValidationError

from hermes_orchestrator.db import Database
from hermes_orchestrator.linear import (
    ExternalEffectStore,
    LinearClient,
    LinearGraphQLTransport,
    LinearIssueReader,
    LinearProjection,
    LinearProjectionNotApplied,
    ProjectLinearRouter,
    projection_request,
)


class RecordingLinearTransport:
    def __init__(self) -> None:
        self.operations: list[str] = []
        self.variables: list[dict[str, Any]] = []
        self.status = "Todo"
        self.state_id = "state-todo"
        self.assignee_id: str | None = "user-operator"
        self.team_id = "team-engineering"
        self.revision = "2026-08-26T12:00:00Z"
        # INFRA-349: Linear's own ``WorkflowState.type``. ``None`` means
        # the response carries no ``type`` key at all, which is exactly
        # what the pre-INFRA-349 selection returned.
        self.state_type: str | None = None

    def issue(
        self,
        *,
        status: str,
        state_id: str,
        assignee_id: str | None,
        revision: str,
        state_type: str | None = None,
    ) -> None:
        self.status = status
        self.state_id = state_id
        self.assignee_id = assignee_id
        self.revision = revision
        self.state_type = state_type

    async def execute(
        self,
        operation: str,
        query: str,
        variables: dict[str, Any],
    ) -> dict[str, Any]:
        self.operations.append(operation)
        self.variables.append(variables)
        if operation == "Issue":
            state: dict[str, Any] = {"id": self.state_id, "name": self.status}
            if self.state_type is not None:
                state["type"] = self.state_type
            return {
                "issue": {
                    "id": "linear-eng-9",
                    "identifier": variables["id"],
                    "updatedAt": self.revision,
                    "state": state,
                    "assignee": (
                        {"id": self.assignee_id}
                        if self.assignee_id is not None
                        else None
                    ),
                    "team": {"id": self.team_id},
                }
            }
        update = variables["input"]
        if "stateId" in update:
            self.state_id = update["stateId"]
        if "assigneeId" in update:
            self.assignee_id = update["assigneeId"]
        self.revision = "2026-08-26T12:01:00Z"
        return {
            "issueUpdate": {
                "success": True,
                "issue": {
                    "id": variables["id"],
                    "updatedAt": self.revision,
                    "state": {"id": self.state_id},
                    "assignee": (
                        {"id": self.assignee_id}
                        if self.assignee_id is not None
                        else None
                    ),
                },
            }
        }


@pytest.fixture
def database(tmp_path: Path) -> Iterator[Database]:
    value = Database.open(tmp_path / "state.db")
    try:
        yield value
    finally:
        value.close()


@pytest.fixture
def transport() -> RecordingLinearTransport:
    return RecordingLinearTransport()


@pytest.fixture
def linear_client(
    database: Database,
    transport: RecordingLinearTransport,
) -> LinearClient:
    return LinearClient(
        transport=transport,
        effects=ExternalEffectStore(database),
        status_ids={
            "Todo": "state-todo",
            "In Development": "state-development",
            "Review": "state-review",
            "QA": "state-qa",
            "Done": "state-done",
        },
        assignee_ids={"operator": "user-operator", "ryan": "user-ryan"},
        expected_team_id="team-engineering",
    )


@pytest.mark.asyncio
async def test_projection_updates_assignee_without_mutating_status(
    linear_client: LinearClient,
    transport: RecordingLinearTransport,
) -> None:
    result = await linear_client.project(
        "ENG-9",
        LinearProjection(assignee_alias="ryan"),
        effect_id="effect-1",
    )

    assert result.changed_fields == ("assignee",)
    assert transport.operations == ["Issue", "IssueUpdate"]
    assert transport.variables[1] == {
        "id": "linear-eng-9",
        "input": {"assigneeId": "user-ryan"},
    }


@pytest.mark.asyncio
async def test_projection_verifies_from_the_update_answer_not_a_stale_read(
    linear_client: LinearClient,
    transport: RecordingLinearTransport,
    database: Database,
) -> None:
    """INFRA-487: Linear may serve a read issued right after an accepted
    update from a replica that still holds the pre-write issue. The
    verification reads the fields the mutation itself returns, so a
    stale follow-up read can no longer fail a projection that landed."""

    transport.assignee_id = "user-ryan"
    result = await linear_client.project(
        "ENG-9",
        LinearProjection(assignee_alias="operator"),
        effect_id="effect-stale",
    )

    assert result.changed_fields == ("assignee",)
    assert transport.operations == ["Issue", "IssueUpdate"]
    effect = ExternalEffectStore(database).get("effect-stale")
    assert effect is not None and effect.state == "completed"
    assert effect.response["response_revision"] == transport.revision


@pytest.mark.asyncio
async def test_projection_not_applied_by_an_accepted_update_is_named(
    database: Database,
) -> None:
    """INFRA-487: an update Linear accepts but does not apply raises the
    dedicated :class:`LinearProjectionNotApplied` (a ``RuntimeError``)
    and leaves the journal row pending for its caller to settle."""

    class IgnoresAssignee(RecordingLinearTransport):
        async def execute(
            self, operation: str, query: str, variables: dict[str, Any]
        ) -> dict[str, Any]:
            if operation == "IssueUpdate":
                variables = {
                    **variables,
                    "input": {
                        key: value
                        for key, value in variables["input"].items()
                        if key != "assigneeId"
                    },
                }
            return await super().execute(operation, query, variables)

    transport = IgnoresAssignee()
    transport.assignee_id = "user-ryan"
    client = LinearClient(
        transport=transport,
        effects=ExternalEffectStore(database),
        status_ids={"Todo": "state-todo", "In Development": "state-development"},
        assignee_ids={"operator": "user-operator", "ryan": "user-ryan"},
        expected_team_id="team-engineering",
    )

    with pytest.raises(
        LinearProjectionNotApplied,
        match="assignee projection verification failed",
    ):
        await client.project(
            "ENG-9",
            LinearProjection(assignee_alias="operator"),
            effect_id="effect-ignored",
        )
    assert issubclass(LinearProjectionNotApplied, RuntimeError)
    assert transport.operations == ["Issue", "IssueUpdate"]
    effect = ExternalEffectStore(database).get("effect-ignored")
    assert effect is not None and effect.state == "pending"


@pytest.mark.asyncio
async def test_projection_updates_allowed_status_transition(
    linear_client: LinearClient,
    transport: RecordingLinearTransport,
) -> None:
    result = await linear_client.project(
        "ENG-9",
        LinearProjection(status="In Development", assignee_alias="operator"),
        effect_id="effect-status",
    )

    assert result.changed_fields == ("status",)
    assert transport.operations == ["Issue", "IssueUpdate"]
    assert transport.variables[1] == {
        "id": "linear-eng-9",
        "input": {"stateId": "state-development"},
    }


@pytest.mark.asyncio
async def test_done_to_in_development_accepted_for_acceptance_projection(
    linear_client: LinearClient,
    transport: RecordingLinearTransport,
) -> None:
    """INFRA-198 (Sol 52d15493, required test 3): the post-merge
    acceptance projection — the gate machinery moves a merged issue
    done -> post_merge_acceptance and projects the hold back to Linear
    as Done -> In Development — is an allowed transition (it was
    refused live on merged e8d5757)."""

    transport.issue(
        status="Done",
        state_id="state-done",
        assignee_id="user-operator",
        revision="done-r1",
    )

    result = await linear_client.project(
        "ENG-9",
        LinearProjection(status="In Development", assignee_alias="operator"),
        effect_id="linear:ENG-9:acceptance-hold:review-1",
    )

    assert result.changed_fields == ("status",)
    assert transport.operations == ["Issue", "IssueUpdate"]
    assert transport.variables[1] == {
        "id": "linear-eng-9",
        "input": {"stateId": "state-development"},
    }


@pytest.mark.asyncio
async def test_in_development_to_done_accepted_for_acceptance_completion(
    linear_client: LinearClient,
    transport: RecordingLinearTransport,
) -> None:
    transport.issue(
        status="In Development",
        state_id="state-development",
        assignee_id="user-operator",
        revision="development-r1",
    )
    result = await linear_client.project(
        "ENG-9",
        LinearProjection(status="Done", assignee_alias="operator"),
        effect_id="linear:ENG-9:acceptance-satisfied:chat-9",
    )

    assert result.changed_fields == ("status",)
    assert transport.variables[1] == {
        "id": "linear-eng-9",
        "input": {"stateId": "state-done"},
    }


@pytest.mark.asyncio
async def test_projection_refuses_every_other_done_regression(
    linear_client: LinearClient,
    transport: RecordingLinearTransport,
) -> None:
    """The acceptance carve-out is exactly one transition: every other
    regression out of Done still fails closed with no update sent."""

    for index, target in enumerate(("Todo", "Review", "QA")):
        transport.issue(
            status="Done",
            state_id="state-done",
            assignee_id="user-operator",
            revision=f"done-r{index}",
        )
        transport.operations.clear()

        with pytest.raises(ValueError, match=r"status transition.*not allowed"):
            await linear_client.project(
                "ENG-9",
                LinearProjection(status=target, assignee_alias="operator"),
                effect_id=f"effect-terminal-guard-{index}",
            )

        assert transport.operations == ["Issue"]


@pytest.mark.asyncio
async def test_in_development_to_done_refused_without_merge_settled_prefix(
    linear_client: LinearClient,
    transport: RecordingLinearTransport,
) -> None:
    """INFRA-230 (Sol d3b5c972): the merge-settled-done carve-out is
    keyed on the effect-id prefix alone — an ordinary effect id must
    not smuggle a stale Linear In Development issue to Done."""

    transport.issue(
        status="In Development",
        state_id="state-development",
        assignee_id="user-operator",
        revision="development-r1",
    )

    with pytest.raises(ValueError, match=r"status transition.*not allowed"):
        await linear_client.project(
            "ENG-9",
            LinearProjection(status="Done", assignee_alias="operator"),
            effect_id="effect-ordinary",
        )

    assert transport.operations == ["Issue"]


@pytest.mark.asyncio
async def test_in_development_to_done_accepted_for_merge_settled_projection(
    linear_client: LinearClient,
    transport: RecordingLinearTransport,
) -> None:
    """INFRA-230 (Sol d3b5c972): a locally Done issue with durable,
    exact settled-merge proof may restore stale Linear In Development
    state to Done through the ``merge-settled-done`` carve-out — the
    live INFRA-210 case."""

    transport.issue(
        status="In Development",
        state_id="state-development",
        assignee_id="user-operator",
        revision="development-r1",
    )

    result = await linear_client.project(
        "ENG-9",
        LinearProjection(status="Done", assignee_alias="operator"),
        effect_id="linear:ENG-9:merge-settled-done:settlement-1",
    )

    assert result.changed_fields == ("status",)
    assert transport.operations == ["Issue", "IssueUpdate"]
    assert transport.variables[1] == {
        "id": "linear-eng-9",
        "input": {"stateId": "state-done"},
    }


@pytest.mark.asyncio
async def test_merge_settled_projection_replay_is_idempotent(
    linear_client: LinearClient,
    transport: RecordingLinearTransport,
) -> None:
    """The same replay guarantee every other effect id gets: a second
    call with the identical merge-settled-done effect id answers from
    the completed journal entry without touching the network again."""

    transport.issue(
        status="In Development",
        state_id="state-development",
        assignee_id="user-operator",
        revision="development-r1",
    )
    effect_id = "linear:ENG-9:merge-settled-done:settlement-1"

    first = await linear_client.project(
        "ENG-9",
        LinearProjection(status="Done", assignee_alias="operator"),
        effect_id=effect_id,
    )
    transport.operations.clear()
    second = await linear_client.project(
        "ENG-9",
        LinearProjection(status="Done", assignee_alias="operator"),
        effect_id=effect_id,
    )

    assert second == first
    assert transport.operations == []


def _pending_linear_rows(database: Database) -> list[dict[str, Any]]:
    """Read pending Linear effects EXACTLY the way reconciliation does
    (``reconcile._stage_linear`` /
    ``_project_pending_linear_effect``): same SELECT, same
    ``request_json`` fields."""

    rows = database.execute(
        "SELECT effect_id, target, request_json FROM external_effects "
        "WHERE adapter = 'linear' AND state = 'pending'"
    ).fetchall()
    return [
        {
            "effect_id": str(row["effect_id"]),
            "target": str(row["target"]),
            "request": json.loads(row["request_json"]),
        }
        for row in rows
    ]


@pytest.mark.asyncio
async def test_replay_adopts_the_pending_row_and_completes_it_exactly_once(
    database: Database,
) -> None:
    """Sol ec0ed7fe gap 2 (flipped revision-guard test): the journal
    row is the stable TARGET-ONLY record, so a replay after a lost
    response ADOPTS that same pending row, re-reads current state, and
    completes the effect exactly once — never a second mutation for a
    target that already holds, never a second row, never a refusal of
    its own journal entry."""

    class LostResponseTransport(RecordingLinearTransport):
        fail_after_update = True

        async def execute(
            self,
            operation: str,
            query: str,
            variables: dict[str, Any],
        ) -> dict[str, Any]:
            result = await super().execute(operation, query, variables)
            if operation == "IssueUpdate" and self.fail_after_update:
                self.fail_after_update = False
                raise TimeoutError("Linear response was lost")
            return result

    transport = LostResponseTransport()
    effects = ExternalEffectStore(database)
    client = LinearClient(
        transport=transport,
        effects=effects,
        status_ids={
            "Todo": "state-todo",
            "In Development": "state-development",
            "Review": "state-review",
            "QA": "state-qa",
            "Done": "state-done",
        },
        assignee_ids={"operator": "user-operator", "ryan": "user-ryan"},
        expected_team_id="team-engineering",
    )
    target = LinearProjection(
        status="In Development",
        assignee_alias="operator",
    )
    with database.transaction() as connection:
        ExternalEffectStore.begin_in(
            connection,
            "effect-race",
            target="ENG-9",
            request=projection_request("ENG-9", target),
        )

    # The mutation applied on Linear's side but the response was lost:
    # exactly one pending row survives the crash boundary.
    with pytest.raises(TimeoutError, match="response was lost"):
        await client.project("ENG-9", target, effect_id="effect-race")
    assert transport.state_id == "state-development"
    assert [row["effect_id"] for row in _pending_linear_rows(database)] == [
        "effect-race"
    ]

    result = await client.project("ENG-9", target, effect_id="effect-race")

    # The replay adopted the same row, saw the target already holding,
    # and completed without a second IssueUpdate.
    assert result.changed_fields == ()
    assert transport.operations == ["Issue", "IssueUpdate", "Issue"]
    assert effects.get("effect-race").state == "completed"
    assert _pending_linear_rows(database) == []
    assert (
        int(
            database.scalar(
                "SELECT count(*) FROM external_effects "
                "WHERE effect_id = 'effect-race'"
            )
        )
        == 1
    )

    # Every further retry is answered from the completed journal entry.
    transport.operations.clear()
    replayed = await client.project("ENG-9", target, effect_id="effect-race")
    assert replayed == result
    assert transport.operations == []


@pytest.mark.asyncio
async def test_non_prejournaled_projection_preserves_revision_conflict_guard(
    database: Database,
) -> None:
    """A lost response must not let a retry overwrite a newer Linear edit."""

    class LostResponseTransport(RecordingLinearTransport):
        fail_after_update = True

        async def execute(
            self,
            operation: str,
            query: str,
            variables: dict[str, Any],
        ) -> dict[str, Any]:
            result = await super().execute(operation, query, variables)
            if operation == "IssueUpdate" and self.fail_after_update:
                self.fail_after_update = False
                raise TimeoutError("Linear response was lost")
            return result

    transport = LostResponseTransport()
    client = LinearClient(
        transport=transport,
        effects=ExternalEffectStore(database),
        status_ids={
            "Todo": "state-todo",
            "In Development": "state-development",
            "Review": "state-review",
            "QA": "state-qa",
            "Done": "state-done",
        },
        assignee_ids={"operator": "user-operator", "ryan": "user-ryan"},
        expected_team_id="team-engineering",
    )
    target = LinearProjection(
        status="In Development",
        assignee_alias="operator",
    )

    with pytest.raises(TimeoutError, match="response was lost"):
        await client.project("ENG-9", target, effect_id="effect-review-flow")
    transport.issue(
        status="Review",
        state_id="state-review",
        assignee_id="user-operator",
        revision="human-r3",
    )

    with pytest.raises(RuntimeError, match="changed after projection began"):
        await client.project("ENG-9", target, effect_id="effect-review-flow")

    assert transport.state_id == "state-review"
    assert transport.operations.count("IssueUpdate") == 1


@pytest.mark.asyncio
async def test_projection_is_noop_when_target_matches(
    linear_client: LinearClient,
    transport: RecordingLinearTransport,
) -> None:
    transport.issue(
        status="Review",
        state_id="state-review",
        assignee_id="user-operator",
        revision="r2",
    )

    result = await linear_client.project(
        "ENG-9",
        LinearProjection(status="Review", assignee_alias="operator"),
        effect_id="effect-2",
    )

    assert result.changed_fields == ()
    assert transport.operations == ["Issue"]


@pytest.mark.asyncio
async def test_completed_effect_retry_does_not_touch_linear(
    linear_client: LinearClient,
    transport: RecordingLinearTransport,
) -> None:
    target = LinearProjection(assignee_alias="ryan")
    first = await linear_client.project("ENG-9", target, effect_id="effect-3")
    transport.operations.clear()
    transport.variables.clear()

    second = await linear_client.project("ENG-9", target, effect_id="effect-3")

    assert second == first
    assert transport.operations == []
    assert transport.variables == []


def test_allowed_projection_has_no_comment_or_label_fields() -> None:
    assert set(LinearProjection.model_fields) == {"status", "assignee_alias"}


@pytest.mark.asyncio
async def test_initial_read_failure_still_leaves_the_pending_row(
    database: Database,
) -> None:
    """The activation journal survives an outage on the first read."""

    class UnreachableTransport:
        async def execute(
            self, operation: str, query: str, variables: dict[str, Any]
        ) -> dict[str, Any]:
            raise TimeoutError("Linear is unreachable")

    effects = ExternalEffectStore(database)
    client = LinearClient(
        transport=UnreachableTransport(),
        effects=effects,
        status_ids={"Todo": "state-todo", "In Development": "state-development"},
        assignee_ids={"operator": "user-operator", "ryan": "user-ryan"},
        expected_team_id="team-engineering",
    )
    target = LinearProjection(status="In Development", assignee_alias="operator")
    with database.transaction() as connection:
        ExternalEffectStore.begin_in(
            connection,
            "effect-read-outage",
            target="ENG-9",
            request=projection_request("ENG-9", target),
        )

    with pytest.raises(TimeoutError, match="unreachable"):
        await client.project("ENG-9", target, effect_id="effect-read-outage")

    [row] = _pending_linear_rows(database)
    assert row["effect_id"] == "effect-read-outage"
    assert row["target"] == "ENG-9"
    # The exact fields reconcile._project_pending_linear_effect binds.
    assert row["request"] == {
        "issue_id": "ENG-9",
        "target": {"status": "In Development", "assignee_alias": "operator"},
    }


@pytest.mark.parametrize(
    "client_overrides, issue_overrides, match",
    [
        pytest.param(
            {"expected_team_id": "team-other"},
            {},
            "configured Linear team",
            id="team-mismatch",
        ),
        pytest.param(
            {
                "status_ids": {
                    "Todo": "state-todo",
                    "Review": "state-review",
                }
            },
            {},
            r"In Development.*not configured",
            id="missing-status-mapping",
        ),
        pytest.param(
            {"assignee_ids": {"ryan": "user-ryan"}},
            {},
            r"operator.*not configured",
            id="missing-assignee-mapping",
        ),
        pytest.param(
            {},
            {
                "status": "Done",
                "state_id": "state-done",
                "assignee_id": "user-operator",
                "revision": "done-r1",
            },
            r"status transition.*not allowed",
            id="disallowed-transition",
        ),
    ],
)
@pytest.mark.asyncio
async def test_validation_failures_preserve_one_pending_row(
    database: Database,
    transport: RecordingLinearTransport,
    client_overrides: dict[str, Any],
    issue_overrides: dict[str, Any],
    match: str,
) -> None:
    """Validation failures preserve the activation's pending row."""

    if issue_overrides:
        transport.issue(**issue_overrides)
    arguments: dict[str, Any] = {
        "transport": transport,
        "effects": ExternalEffectStore(database),
        "status_ids": {
            "Todo": "state-todo",
            "In Development": "state-development",
            "Review": "state-review",
            "QA": "state-qa",
            "Done": "state-done",
        },
        "assignee_ids": {"operator": "user-operator", "ryan": "user-ryan"},
        "expected_team_id": "team-engineering",
    }
    arguments.update(client_overrides)
    client = LinearClient(**arguments)
    target = LinearProjection(status="In Development", assignee_alias="operator")
    with database.transaction() as connection:
        ExternalEffectStore.begin_in(
            connection,
            "effect-validation",
            target="ENG-9",
            request=projection_request("ENG-9", target),
        )

    with pytest.raises(ValueError, match=match):
        await client.project("ENG-9", target, effect_id="effect-validation")

    assert "IssueUpdate" not in transport.operations
    [row] = _pending_linear_rows(database)
    assert row["effect_id"] == "effect-validation"

    # A retry adopts the same row, fails the same validation, and the
    # journal still holds exactly one record.
    with pytest.raises(ValueError, match=match):
        await client.project("ENG-9", target, effect_id="effect-validation")
    assert [r["effect_id"] for r in _pending_linear_rows(database)] == [
        "effect-validation"
    ]
    assert (
        int(
            database.scalar(
                "SELECT count(*) FROM external_effects "
                "WHERE effect_id = 'effect-validation'"
            )
        )
        == 1
    )


@pytest.mark.asyncio
async def test_project_adopts_a_row_begun_without_the_live_client(
    linear_client: LinearClient,
    database: Database,
    transport: RecordingLinearTransport,
) -> None:
    """Sol ec0ed7fe gap 2: ``ExternalEffectStore.begin_in`` writes the
    pending row on a plain local transaction — no live client — exactly
    the way the activation transaction journals it, and ``project``
    then ADOPTS that row (same effect id, byte-identical request)
    instead of double-beginning or refusing; the same single row is
    completed."""

    target = LinearProjection(status="In Development", assignee_alias="operator")
    with database.transaction() as connection:
        begun = ExternalEffectStore.begin_in(
            connection,
            "effect-prebegun",
            target="ENG-9",
            request=projection_request("ENG-9", target),
        )
    assert begun.state == "pending"

    result = await linear_client.project(
        "ENG-9", target, effect_id="effect-prebegun"
    )

    assert result.changed_fields == ("status",)
    assert ExternalEffectStore(database).get("effect-prebegun").state == "completed"
    assert (
        int(
            database.scalar(
                "SELECT count(*) FROM external_effects "
                "WHERE effect_id = 'effect-prebegun'"
            )
        )
        == 1
    )
    # A different request for the same effect id is still refused, by
    # the journal itself.
    with pytest.raises(ValueError, match="already used for another request"):
        await linear_client.project(
            "ENG-9",
            LinearProjection(status="Review", assignee_alias="ryan"),
            effect_id="effect-prebegun",
        )


@pytest.mark.asyncio
async def test_project_validation_rejects_issue_from_another_team(
    linear_client: LinearClient,
    transport: RecordingLinearTransport,
) -> None:
    transport.team_id = "team-other"

    with pytest.raises(ValueError, match="configured Linear team"):
        await linear_client.validate_issue("ENG-9")

    assert transport.operations == ["Issue"]


@pytest.mark.asyncio
async def test_qa_projection_fails_closed_when_team_has_no_qa_state(
    database: Database,
    transport: RecordingLinearTransport,
) -> None:
    client = LinearClient(
        transport=transport,
        effects=ExternalEffectStore(database),
        status_ids={
            "Todo": "state-todo",
            "In Development": "state-progress",
            "Review": "state-review",
            "Done": "state-done",
        },
        assignee_ids={"operator": "user-operator", "ryan": "user-ryan"},
        expected_team_id="team-engineering",
    )

    with pytest.raises(ValueError, match=r"QA.*not configured"):
        await client.project(
            "ENG-9",
            LinearProjection(status="QA", assignee_alias="ryan"),
            effect_id="effect-missing-qa",
        )

    assert transport.operations == ["Issue"]


@pytest.mark.asyncio
async def test_project_router_validates_before_routing_projection(
    linear_client: LinearClient,
) -> None:
    router = ProjectLinearRouter(
        clients={"demo": linear_client},
        project_for_issue=lambda issue_id: "demo" if issue_id == "ENG-9" else "other",
    )

    issue = await router.validate("demo", "ENG-9")
    result = await router.project(
        "ENG-9",
        LinearProjection(assignee_alias="ryan"),
        "effect-router",
    )

    assert issue.issue_id == "ENG-9"
    assert result.changed_fields == ("assignee",)


@pytest.mark.asyncio
async def test_graphql_transport_sends_token_and_operation() -> None:
    captured: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["authorization"] = request.headers["Authorization"]
        captured["body"] = json.loads(request.content)
        return httpx.Response(200, json={"data": {"issue": {"id": "issue-1"}}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        transport = LinearGraphQLTransport("linear-token", client=http)
        result = await transport.execute(
            "Issue",
            "query Issue($id: String!) { issue(id: $id) { id } }",
            {"id": "ENG-9"},
        )

    assert result == {"issue": {"id": "issue-1"}}
    assert captured == {
        "authorization": "linear-token",
        "body": {
            "operationName": "Issue",
            "query": "query Issue($id: String!) { issue(id: $id) { id } }",
            "variables": {"id": "ENG-9"},
        },
    }


# -- INFRA-349: a planning SOURCE status is not an invalid mapping ------
#
# Production evidence (runtime 681709f5, generation 82, schema 110): PR2
# issue 1ALL-3148 sits in the One-All team's "Backlog" workflow state
# (61378307-656e-47e9-922d-91224c3e8d84), a legitimate initial planning
# status no ``LinearStatusIds`` entry names. Reading it raised "Linear
# issue has an unknown or ambiguous configured status" from
# ``_logical_status`` -- an INVALID-MAPPING refusal applied to a valid
# source.


@pytest.mark.asyncio
async def test_backlog_source_projects_forward_without_a_configured_id(
    linear_client: LinearClient,
    transport: RecordingLinearTransport,
) -> None:
    """The exact 1ALL-3148 shape: an unconfigured state whose Linear
    ``WorkflowState.type`` is ``backlog`` is a planning SOURCE, so the
    approval's forward move to Review is applied, not refused."""

    transport.issue(
        status="Backlog",
        state_id="61378307-656e-47e9-922d-91224c3e8d84",
        assignee_id="user-operator",
        revision="backlog-r1",
        state_type="backlog",
    )

    result = await linear_client.project(
        "1ALL-3148",
        LinearProjection(status="Review", assignee_alias="operator"),
        effect_id="linear:1ALL-3148:review:review-1",
    )

    assert result.changed_fields == ("status",)
    assert transport.operations == ["Issue", "IssueUpdate"]
    assert transport.variables[1] == {
        "id": "linear-eng-9",
        "input": {"stateId": "state-review"},
    }


@pytest.mark.asyncio
async def test_unstarted_source_type_is_a_planning_source_too(
    linear_client: LinearClient,
    transport: RecordingLinearTransport,
) -> None:
    """Both of Linear's planning types are planning sources: a team that
    files work into an unconfigured ``unstarted`` state is in exactly the
    same position as one that files it into ``backlog``."""

    transport.issue(
        status="Triage",
        state_id="state-triage",
        assignee_id="user-operator",
        revision="triage-r1",
        state_type="unstarted",
    )

    result = await linear_client.project(
        "ENG-9",
        LinearProjection(status="In Development", assignee_alias="operator"),
        effect_id="effect-unstarted",
    )

    assert result.changed_fields == ("status",)
    assert transport.variables[1] == {
        "id": "linear-eng-9",
        "input": {"stateId": "state-development"},
    }


@pytest.mark.asyncio
async def test_backlog_is_never_a_projection_target() -> None:
    """Hermes reads Backlog and never writes it: the literal carries no
    such target, so no caller can even compose the projection."""

    with pytest.raises(ValidationError):
        LinearProjection(status="Backlog", assignee_alias="operator")  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_explicitly_configured_backlog_id_is_the_logical_status(
    database: Database,
    transport: RecordingLinearTransport,
) -> None:
    """A team MAY declare its Backlog state id. It is then matched by
    exact id -- no workflow-state type is needed at all -- and the same
    forward projection applies."""

    client = LinearClient(
        transport=transport,
        effects=ExternalEffectStore(database),
        status_ids={
            "Backlog": "61378307-656e-47e9-922d-91224c3e8d84",
            "Todo": "state-todo",
            "In Development": "state-development",
            "Review": "state-review",
            "QA": "state-qa",
            "Done": "state-done",
        },
        assignee_ids={"operator": "user-operator", "ryan": "user-ryan"},
        expected_team_id="team-engineering",
    )
    transport.issue(
        status="Backlog",
        state_id="61378307-656e-47e9-922d-91224c3e8d84",
        assignee_id="user-operator",
        revision="backlog-r1",
        state_type=None,
    )

    result = await client.project(
        "1ALL-3148",
        LinearProjection(status="In Development", assignee_alias="operator"),
        effect_id="effect-configured-backlog",
    )

    assert result.changed_fields == ("status",)
    assert transport.variables[1] == {
        "id": "linear-eng-9",
        "input": {"stateId": "state-development"},
    }


@pytest.mark.asyncio
async def test_unconfigured_started_state_still_raises_invalid_mapping(
    linear_client: LinearClient,
    transport: RecordingLinearTransport,
) -> None:
    """No permissive fallback: an unconfigured state that has actually
    STARTED is a real configuration defect and still fails closed with
    the unchanged message, before any update is sent."""

    transport.issue(
        status="In Progress (other)",
        state_id="state-unmodelled-started",
        assignee_id="user-operator",
        revision="started-r1",
        state_type="started",
    )

    with pytest.raises(
        ValueError, match="unknown or ambiguous configured status"
    ):
        await linear_client.project(
            "ENG-9",
            LinearProjection(status="Review", assignee_alias="operator"),
            effect_id="effect-unconfigured-started",
        )

    assert transport.operations == ["Issue"]


@pytest.mark.asyncio
async def test_unconfigured_terminal_states_still_raise_invalid_mapping(
    linear_client: LinearClient,
    transport: RecordingLinearTransport,
) -> None:
    """``completed`` and ``canceled`` are terminal, never planning."""

    for index, state_type in enumerate(("completed", "canceled")):
        transport.issue(
            status=f"Other {state_type}",
            state_id=f"state-unmodelled-{state_type}",
            assignee_id="user-operator",
            revision=f"terminal-r{index}",
            state_type=state_type,
        )
        transport.operations.clear()

        with pytest.raises(
            ValueError, match="unknown or ambiguous configured status"
        ):
            await linear_client.project(
                "ENG-9",
                LinearProjection(status="Review", assignee_alias="operator"),
                effect_id=f"effect-unconfigured-terminal-{index}",
            )

        assert transport.operations == ["Issue"]


@pytest.mark.asyncio
async def test_absent_state_type_is_unknown_not_a_planning_source(
    linear_client: LinearClient,
    transport: RecordingLinearTransport,
) -> None:
    """A response carrying no ``type`` at all -- a truncated payload, or
    an older selection -- is UNKNOWN, never a planning source."""

    transport.issue(
        status="Backlog",
        state_id="61378307-656e-47e9-922d-91224c3e8d84",
        assignee_id="user-operator",
        revision="backlog-r1",
        state_type=None,
    )

    with pytest.raises(
        ValueError, match="unknown or ambiguous configured status"
    ):
        await linear_client.project(
            "1ALL-3148",
            LinearProjection(status="Review", assignee_alias="operator"),
            effect_id="effect-typeless",
        )

    assert transport.operations == ["Issue"]


@pytest.mark.asyncio
async def test_ambiguous_configured_ids_still_raise(
    database: Database,
    transport: RecordingLinearTransport,
) -> None:
    """Two configured labels on one state id is an ambiguous mapping and
    still raises -- even when that state's type is ``backlog``, which
    must never rescue a genuinely broken configuration."""

    client = LinearClient(
        transport=transport,
        effects=ExternalEffectStore(database),
        status_ids={
            "Todo": "state-shared",
            "In Development": "state-shared",
            "Review": "state-review",
            "Done": "state-done",
        },
        assignee_ids={"operator": "user-operator", "ryan": "user-ryan"},
        expected_team_id="team-engineering",
    )
    transport.issue(
        status="Shared",
        state_id="state-shared",
        assignee_id="user-operator",
        revision="shared-r1",
        state_type="backlog",
    )

    with pytest.raises(
        ValueError, match="unknown or ambiguous configured status"
    ):
        await client.project(
            "ENG-9",
            LinearProjection(status="Review", assignee_alias="operator"),
            effect_id="effect-ambiguous",
        )

    assert transport.operations == ["Issue"]


@pytest.mark.asyncio
async def test_backlog_source_never_reaches_done_on_an_ordinary_effect_id(
    linear_client: LinearClient,
    transport: RecordingLinearTransport,
) -> None:
    """Exactly like Todo: a planning source carries no terminal
    completion authority of its own."""

    transport.issue(
        status="Backlog",
        state_id="61378307-656e-47e9-922d-91224c3e8d84",
        assignee_id="user-operator",
        revision="backlog-r1",
        state_type="backlog",
    )

    with pytest.raises(ValueError, match=r"status transition.*not allowed"):
        await linear_client.project(
            "1ALL-3148",
            LinearProjection(status="Done", assignee_alias="operator"),
            effect_id="effect-backlog-done",
        )

    assert transport.operations == ["Issue"]


@pytest.mark.asyncio
async def test_issue_query_selects_the_workflow_state_type() -> None:
    """The type is read from the SAME ``Issue`` query ``validate_issue``
    already runs -- no second read, no new operation."""

    from hermes_orchestrator.linear import _ISSUE_QUERY

    assert "state { id name type }" in _ISSUE_QUERY


# --- INFRA-616: one pooled client per reader --------------------------------


def _reader_issue_node(identifier: str) -> dict[str, object]:
    return {
        "id": f"lin-{identifier}",
        "identifier": identifier,
        "updatedAt": "2026-09-01T00:00:00Z",
        "priority": 2,
        "state": {"id": "state-review", "name": "Review", "type": "started"},
        "assignee": None,
        "team": {"id": "team-eng"},
    }


def test_the_reader_shares_one_pooled_client_across_reads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The startup reconciler used to open (and TLS-handshake) a fresh
    client for every issue read; one reader now keeps one pool."""

    from hermes_orchestrator import linear as linear_module

    real_client = httpx.Client
    built: list[httpx.Client] = []

    def handler(request: httpx.Request) -> httpx.Response:
        issue_id = json.loads(request.content)["variables"]["id"]
        return httpx.Response(
            200, json={"data": {"issue": _reader_issue_node(issue_id)}}
        )

    def client_factory(**kwargs: Any) -> httpx.Client:
        client = real_client(transport=httpx.MockTransport(handler), **kwargs)
        built.append(client)
        return client

    monkeypatch.setattr(linear_module.httpx, "Client", client_factory)
    reader = LinearIssueReader("token")
    assert reader.get_issue("ENG-1").issue_id == "ENG-1"
    assert reader.get_issue("ENG-2").issue_id == "ENG-2"
    assert len(built) == 1
    assert not built[0].is_closed

    reader.close()
    assert built[0].is_closed
    # A read after close reopens a pool rather than failing.
    assert reader.get_issue("ENG-3").issue_id == "ENG-3"
    assert len(built) == 2
    reader.close()


def test_the_reader_never_closes_an_injected_client() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, json={"data": {"issue": _reader_issue_node("ENG-1")}}
        )

    client = httpx.Client(transport=httpx.MockTransport(handler))
    reader = LinearIssueReader("token", client=client)
    reader.get_issue("ENG-1")
    reader.close()
    assert not client.is_closed
    client.close()
