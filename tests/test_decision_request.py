"""INFRA-604: a seat's ``decision request`` -- records, parks, comments,
wakes the Coordinator -- and its resolution, replayed on the 1ALL-3697
case through the real entry points (the CLI handler, the hermes-command
intents, the daemon tick, status, explain and ``reconcile --linear``).
Linear and the wake transport are injected fakes."""

from __future__ import annotations

import asyncio
import json
import types
import uuid as uuid_module
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest

import hermes_orchestrator.cli as cli_module
import hermes_orchestrator.task_linear_sync as sync_module
from hermes_orchestrator.db import Database
from hermes_orchestrator.decision_requests import (
    COMMENT_HEADING,
    comment_effect_id,
)
from hermes_orchestrator.events import EventStore
from hermes_orchestrator.lead_wakes import LeadTerminalWakes, LeadWakeDelivery
from hermes_orchestrator.linear import LinearIssueReader
from hermes_orchestrator.operator_decisions import (
    URGENCY_NORMAL,
    DecisionOption,
    DecisionRequest,
    OperatorDecisions,
)
from hermes_orchestrator.project_work_graph import build_graph
from hermes_orchestrator.refusals import REFUSALS
from tests.test_cli import (
    _seed_admitted_issue_with_active_cell,
    base_arguments,
    invoke,
)
from tests.test_supervisor import FakeService
from tests.test_task_edits import FakeLinear

# -- the 1ALL-3697 fixture: distinct, linked identities ---------------------

PROJECT = "oneall"
TEAM_KEY = "1ALL"
TEAM_ID = "team-1all-0001"
ISSUE = "1ALL-3697"
ISSUE_LINEAR_ID = "uuid-1all-3697"
BUILDER_CELL = "cell-oneall-builder-3"
BUILDER_SESSION = "3697b11d-0000-4000-8000-00000000b11d"
BUILDER_PROFILE = "max-d"
OTHER_SESSION = "0ff5ea7e-0000-4000-8000-0000000ff5ea"
COORDINATOR = "coordinator (max-c, session 5c00c0de-0000-4000-8000-00000000c0de)"
QUESTION = "Ship the one-page checkout or keep the two-step flow for launch?"
OPTIONS = (
    "one-page: faster checkout, needs a new address-validation contract",
    "two-step: no contract change, keeps the known 18% drop-off",
)
RECOMMENDATION = "two-step for launch, one-page behind a flag next sprint"
HAND_COMMENT_AT = "2026-09-28T21:14:05.000Z"


class CommentingLinear(FakeLinear):
    """The task-edit Linear fake plus the comment surface: comments keyed
    by their client UUID, a create refused when the id exists (Linear's
    own behaviour), and an optionally lost response."""

    def __init__(self) -> None:
        super().__init__()
        self.issues[ISSUE] = {
            "id": ISSUE_LINEAR_ID,
            "team": TEAM_ID,
            "title": "Checkout flow for launch",
            "description": "Pick the checkout flow",
        }
        self.comments: dict[str, dict[str, Any]] = {}
        self.lose_comment_response = False

    async def execute(self, operation: str, query: str, variables: dict) -> dict:
        if operation == "CommentCreate":
            self.calls.append((operation, variables))
            failures = self.fail.get(operation)
            if failures:
                raise failures.pop(0)
            data = variables["input"]
            if data["id"] in self.comments:
                raise RuntimeError("Linear GraphQL operation failed")
            self.comments[data["id"]] = dict(data)
            if self.lose_comment_response:
                self.lose_comment_response = False
                raise httpx.ReadTimeout("response lost")
            return {"commentCreate": {"success": True, "comment": {"id": data["id"]}}}
        if operation == "CommentIdentity":
            self.calls.append((operation, variables))
            comment = self.comments.get(variables["id"])
            if comment is None:
                raise RuntimeError("Linear GraphQL operation failed")
            return {"comment": {"id": comment["id"]}}
        return await super().execute(operation, query, variables)


class _Keychain:
    def read(self, service: str, account: str) -> str:
        return "linear-test-token"


class _NoKeychain:
    """The inline drain cannot reach Linear: the process 'crashes' between
    the commit and the comment, as far as Linear is concerned."""

    def read(self, service: str, account: str) -> str:
        raise RuntimeError("keychain locked")


class CoordinatorTransport:
    """The Coordinator's wake transport: records every delivered wake."""

    def __init__(self) -> None:
        self.delivered: list[tuple[str, str, str | None]] = []

    async def __call__(self, wake: Any) -> bool:
        self.delivered.append((wake.kind, str(wake.session_id), wake.turn_key))
        return True


@pytest.fixture
def repo(
    configured_repo: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> tuple[tuple[Path, Path], CommentingLinear]:
    repo_root, state_dir = configured_repo
    (repo_root / "config" / "projects.yaml").write_text(
        "projects:\n"
        f"  {PROJECT}:\n"
        f"    linear_team: {TEAM_KEY}\n"
        f"    repo_path: {repo_root}\n"
        "    integration_branch: main\n"
        "    github_repo: owner/oneall\n",
        encoding="utf-8",
    )
    (repo_root / "config" / "linear.yaml").write_text(
        "assignee_ids: {operator: user-operator, ryan: user-ryan}\n"
        "teams:\n"
        f"  '{TEAM_KEY}':\n"
        f"    team_id: {TEAM_ID}\n"
        "    status_ids:\n"
        "      Todo: state-todo\n"
        "      In Development: state-development\n"
        "      Review: state-review\n"
        "      Done: state-done\n",
        encoding="utf-8",
    )
    state_dir.mkdir(parents=True, exist_ok=True)
    _seed_admitted_issue_with_active_cell(
        state_dir / "state.db",
        issue_id=ISSUE,
        project_key=PROJECT,
        cell_id=BUILDER_CELL,
        session_id=BUILDER_SESSION,
        profile_alias=BUILDER_PROFILE,
    )
    linear = CommentingLinear()
    monkeypatch.setattr(cli_module, "Keychain", _Keychain)
    monkeypatch.setattr(sync_module, "LinearGraphQLTransport", lambda token: linear)
    return configured_repo, linear


def _request(configured: tuple[Path, Path], *, session: str = BUILDER_SESSION):
    arguments = [
        *base_arguments(configured),
        "decision",
        "request",
        "--issue",
        ISSUE,
        "--session",
        session,
        "--question",
        QUESTION,
        "--recommendation",
        RECOMMENDATION,
        "--fact",
        "the address-validation service has no batch endpoint",
        "--json",
    ]
    for option in OPTIONS:
        arguments += ["--option", option]
    return invoke(arguments)


def _hermes(configured: tuple[Path, Path], payload: dict[str, Any]) -> dict:
    result = invoke(
        [*base_arguments(configured), "hermes-command", "--json", json.dumps(payload)]
    )
    assert result.exit_code == 0, result.output
    return json.loads(result.stdout)


def _resolve(configured: tuple[Path, Path], decision_id: str) -> dict:
    return _hermes(
        configured,
        {
            "intent": "apply_operator_decision",
            "decision_id": decision_id,
            "status": "approved",
            "source_message": f"{COORDINATOR}: two-step for launch",
            "answer": "two-step flow for launch; one-page behind a flag",
            "next_action": "build the two-step flow",
        },
    )


def _open(state_dir: Path) -> Database:
    return Database.open(state_dir / "state.db")


def _counts(state_dir: Path) -> dict[str, int]:
    database = _open(state_dir)
    try:
        tables = [
            str(row["name"])
            for row in database.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' "
                "AND name NOT LIKE 'sqlite_%'"
            ).fetchall()
        ]
        return {
            table: int(database.scalar(f'SELECT count(*) FROM "{table}"'))
            for table in tables
        }
    finally:
        database.close()


def _stored_comment_uuid(state_dir: Path, decision_id: str) -> str:
    """The id minted into the outbox row's ``request_json`` (Critique 1:
    the id is minted once, stored, and never recomputed from
    ``decision_id``)."""

    database = _open(state_dir)
    try:
        raw = database.scalar(
            "SELECT request_json FROM external_effects WHERE effect_id = ?",
            (comment_effect_id(decision_id),),
        )
    finally:
        database.close()
    return str(json.loads(raw)["comment_uuid"])


def _effect_row(state_dir: Path, decision_id: str) -> dict[str, Any]:
    database = _open(state_dir)
    try:
        row = database.execute(
            "SELECT state, request_json FROM external_effects WHERE effect_id = ?",
            (comment_effect_id(decision_id),),
        ).fetchone()
    finally:
        database.close()
    return dict(row)


def _graph_node(state_dir: Path) -> Any:
    database = _open(state_dir)
    try:
        graph = build_graph(database, PROJECT, now=datetime.now(UTC), slot_limit=6)
    finally:
        database.close()
    return next(node for node in graph.nodes if node.node_id == f"issue:{ISSUE}")


def _explain(configured: tuple[Path, Path]) -> dict:
    result = invoke([*base_arguments(configured), "explain", "issue", ISSUE, "--json"])
    assert result.exit_code == 0, result.output
    return json.loads(result.stdout)


def _status(configured: tuple[Path, Path]) -> dict:
    result = invoke([*base_arguments(configured), "status", "--json"])
    assert result.exit_code == 0, result.output
    return json.loads(result.stdout)


def _tick(state_dir: Path, transport: CoordinatorTransport) -> None:
    """One daemon tick with the production task-Linear drain and a wake
    delivery driver bound to the Coordinator's fake transport."""

    from hermes_orchestrator.config import load_settings

    database = _open(state_dir)
    try:
        settings = load_settings(state_dir.parent, state_dir)
        wakes = LeadTerminalWakes(database=database, events=EventStore(database))
        asyncio.run(
            cli_module._run_daemon(
                FakeService(),
                once=True,
                interval=60,
                database=database,
                task_linear_sync_tick=cli_module._task_linear_sync_tick(
                    database, settings
                ),
                wake_delivery=LeadWakeDelivery(wakes, transport=transport),
            )
        )
    finally:
        database.close()


def test_request_records_parks_comments_wakes_and_resolution_unparks(
    repo: tuple[tuple[Path, Path], CommentingLinear],
) -> None:
    configured, linear = repo
    _repo_root, state_dir = configured

    result = _request(configured)
    assert result.exit_code == 0, result.output
    body = json.loads(result.stdout)
    decision_id = body["decision_id"]
    assert body["created"] is True
    assert body["parked"] == f"awaiting decision {decision_id}"
    assert body["comment"] == "applied"

    # The comment: rendered from the record, under the stable id, once.
    # Critique 1: the id is a fresh v4 (Linear's documented
    # ``CommentCreateInput.id`` format), stored -- never recomputed from
    # ``decision_id``.
    [comment] = linear.comments.values()
    assert comment["id"] == _stored_comment_uuid(state_dir, decision_id)
    assert uuid_module.UUID(comment["id"]).version == 4
    assert comment["issueId"] == ISSUE_LINEAR_ID
    heading = f"**{COMMENT_HEADING}** (decision `{decision_id}`)"
    assert comment["body"].startswith(heading)
    assert QUESTION in comment["body"] and RECOMMENDATION in comment["body"]

    database = _open(state_dir)
    try:
        row = database.execute(
            "SELECT category, status, project_key, cell_id, session_id, "
            "requesting_role, recorded_at FROM operator_decisions "
            "WHERE decision_id = ?",
            (decision_id,),
        ).fetchone()
        assert dict(row) | {"recorded_at": None} == {
            "category": "product_decision",
            "status": "pending",
            "project_key": PROJECT,
            "cell_id": BUILDER_CELL,
            "session_id": BUILDER_SESSION,
            "requesting_role": "builder",
            "recorded_at": None,
        }
        assert datetime.fromisoformat(str(row["recorded_at"])).tzinfo is not None
        effect = database.execute(
            "SELECT state, response_json FROM external_effects WHERE effect_id = ?",
            (comment_effect_id(decision_id),),
        ).fetchone()
        assert effect["state"] == "completed"
        wake = database.execute(
            "SELECT kind, turn_key, session_id, state FROM lead_terminal_wakes "
            "WHERE kind = 'coordinator_action'"
        ).fetchone()
        assert (wake["turn_key"], wake["session_id"]) == (decision_id, BUILDER_SESSION)
        events = [
            str(r["event_type"])
            for r in database.execute(
                "SELECT event_type FROM events WHERE aggregate_id = ? ORDER BY rowid",
                (decision_id,),
            ).fetchall()
        ]
        assert events == [
            "operator_decision.raised",
            "decision_request.requested",
            "decision_request.comment_posted",
        ]
    finally:
        database.close()

    # Parked on the graph, in explain and in status.
    node = _graph_node(state_dir)
    assert node.parked_reason == f"awaiting decision {decision_id}"
    assert node.dispatch_eligible is False
    explained = _explain(configured)
    assert [d["decision_id"] for d in explained["decisions"]] == [decision_id]
    assert f"awaiting decision {decision_id}" in json.dumps(explained)
    status = _status(configured)
    [held] = status["product_decisions"]
    assert (held["decision_id"], held["issue_id"], held["overdue"]) == (
        decision_id,
        ISSUE,
        False,
    )

    # One daemon tick: the Coordinator's wake is delivered and the hold is
    # in its inbox.
    transport = CoordinatorTransport()
    _tick(state_dir, transport)
    assert ("coordinator_action", BUILDER_SESSION, decision_id) in transport.delivered
    inbox = _hermes(configured, {"intent": "pending_operator_decisions"})["state"]
    # Critique 5: a product decision lives in ``product_decisions`` only
    # -- it is excluded from ``decisions`` so it is never listed twice.
    assert [d["decision_id"] for d in inbox["decisions"]] == []
    assert [d["decision_id"] for d in inbox["product_decisions"]] == [decision_id]

    # Resolve: answer + who; the issue unparks and the Builder is told.
    resolved = _resolve(configured, decision_id)
    assert resolved["state"]["status"] == "approved"
    assert resolved["state"]["woke"] is True
    database = _open(state_dir)
    try:
        answered = database.execute(
            "SELECT status, source_message, answer FROM operator_decisions "
            "WHERE decision_id = ?",
            (decision_id,),
        ).fetchone()
        assert answered["status"] == "approved"
        assert COORDINATOR in str(answered["source_message"])
        notified = database.execute(
            "SELECT cell_id, session_id FROM lead_terminal_wakes "
            "WHERE kind = 'decision_resolved' AND turn_key = ?",
            (f"decision:{decision_id}",),
        ).fetchall()
        assert [tuple(r) for r in notified] == [(BUILDER_CELL, BUILDER_SESSION)]
    finally:
        database.close()
    node = _graph_node(state_dir)
    assert node.parked_reason != f"awaiting decision {decision_id}"
    assert _status(configured)["product_decisions"] == []
    transport = CoordinatorTransport()
    _tick(state_dir, transport)
    assert (
        "decision_resolved",
        BUILDER_SESSION,
        f"decision:{decision_id}",
    ) in transport.delivered

    # Stale input: resolving it again is a typed refusal with zero writes.
    before = _counts(state_dir)
    again = _resolve(configured, decision_id)
    assert again["code"] == "rejected"
    assert again["state"]["refusal"]["code"] == "decision_not_pending"
    assert "decision_not_pending" in REFUSALS
    assert _counts(state_dir) == before


def test_replay_converges_on_one_decision_one_comment_one_wake(
    repo: tuple[tuple[Path, Path], CommentingLinear],
) -> None:
    configured, linear = repo
    _repo_root, state_dir = configured

    first = json.loads(_request(configured).stdout)
    decision_id = first["decision_id"]
    first_id = _stored_comment_uuid(state_dir, decision_id)
    assert uuid_module.UUID(first_id).version == 4
    before = _counts(state_dir)
    second = _request(configured)
    assert second.exit_code == 0, second.output
    replay = json.loads(second.stdout)
    assert replay["decision_id"] == first["decision_id"]
    assert replay["created"] is False
    assert replay["wake_id"] is None
    # Critique 1: the id minted at creation is reused, not re-minted.
    assert _stored_comment_uuid(state_dir, decision_id) == first_id
    # Critique 2: the row was already `completed`, not `failed`, so the
    # replay's compare-and-set touches nothing.
    assert replay["comment_requeued"] is False
    assert _effect_row(state_dir, decision_id)["state"] == "completed"
    assert _counts(state_dir) == before
    assert len(linear.comments) == 1
    assert [op for op, _ in linear.calls].count("CommentCreate") == 1


def test_crash_between_commit_and_comment_posts_exactly_once_on_the_tick(
    repo: tuple[tuple[Path, Path], CommentingLinear],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    configured, linear = repo
    _repo_root, state_dir = configured

    monkeypatch.setattr(cli_module, "Keychain", _NoKeychain)
    result = _request(configured)
    assert result.exit_code == 0, result.output
    body = json.loads(result.stdout)
    decision_id = body["decision_id"]
    assert body["comment"].startswith("pending")
    assert linear.comments == {}
    # The record and park committed without the comment.
    assert _graph_node(state_dir).parked_reason == f"awaiting decision {decision_id}"

    monkeypatch.setattr(cli_module, "Keychain", _Keychain)
    transport = CoordinatorTransport()
    _tick(state_dir, transport)
    assert list(linear.comments) == [_stored_comment_uuid(state_dir, decision_id)]
    assert ("coordinator_action", BUILDER_SESSION, decision_id) in transport.delivered
    _tick(state_dir, CoordinatorTransport())
    assert len(linear.comments) == 1
    assert [op for op, _ in linear.calls].count("CommentCreate") == 1


def test_replay_requeues_a_failed_comment_and_posts_exactly_once(
    repo: tuple[tuple[Path, Path], CommentingLinear],
) -> None:
    """Critique 2: a failed comment has no other clearing command --
    replaying the same ``decision request`` is the supported retry. It
    re-queues the row (a CAS on ``state = 'failed'``, that row's own
    identity) and attempts the post again; a row that is not ``failed``
    is left alone (covered by the replay-converges test)."""

    configured, linear = repo
    _repo_root, state_dir = configured

    linear.fail["CommentCreate"] = [RuntimeError("Linear rejected the create")]
    first = json.loads(_request(configured).stdout)
    decision_id = first["decision_id"]
    assert first["created"] is True
    assert first["comment_requeued"] is False
    assert first["comment"] == (
        "failed; rerun the same `decision request` to retry the Linear comment"
    )
    assert linear.comments == {}
    assert _effect_row(state_dir, decision_id)["state"] == "failed"
    # The park holds regardless of the comment's fate.
    assert _graph_node(state_dir).parked_reason == f"awaiting decision {decision_id}"

    before = _counts(state_dir)
    replay = json.loads(_request(configured).stdout)
    assert replay["decision_id"] == decision_id
    assert replay["created"] is False
    assert replay["comment_requeued"] is True
    assert replay["comment"] == "requeued; applied"
    # No new decision, outbox row, or wake -- the ONLY new row anywhere
    # is the one journal entry the now-successful post appends
    # (``decision_request.comment_posted``, never appended on the first,
    # failed attempt).
    after = _counts(state_dir)
    assert after == {**before, "events": before["events"] + 1}

    stored_id = _stored_comment_uuid(state_dir, decision_id)
    assert list(linear.comments) == [stored_id]
    assert _effect_row(state_dir, decision_id)["state"] == "completed"
    assert [op for op, _ in linear.calls].count("CommentCreate") == 2
    assert [op for op, _ in linear.calls].count("CommentIdentity") == 1

    # A further replay finds the row already `completed`: untouched.
    again = json.loads(_request(configured).stdout)
    assert again["comment_requeued"] is False
    assert len(linear.comments) == 1
    assert [op for op, _ in linear.calls].count("CommentCreate") == 2


def test_default_urgency_is_normal_not_low(
    repo: tuple[tuple[Path, Path], CommentingLinear],
) -> None:
    """Critique 3: a product decision must not sort below the response
    watchdog's default-urgency rows in the Coordinator's inbox."""

    configured, _linear = repo
    _repo_root, state_dir = configured

    decision_id = json.loads(_request(configured).stdout)["decision_id"]
    database = _open(state_dir)
    try:
        urgency = database.scalar(
            "SELECT urgency FROM operator_decisions WHERE decision_id = ?",
            (decision_id,),
        )
    finally:
        database.close()
    assert urgency == URGENCY_NORMAL


def test_product_decision_ties_a_default_urgency_watchdog_row(
    repo: tuple[tuple[Path, Path], CommentingLinear],
) -> None:
    """Critique 3: before the fix, ``request_product_decision`` defaulted
    to ``URGENCY_LOW``, so it always sorted behind a response-watchdog
    row's default ``URGENCY_NORMAL`` regardless of age. Now they tie, and
    the ordinary oldest-first tiebreak applies."""

    configured, _linear = repo
    _repo_root, state_dir = configured

    product_decision_id = json.loads(_request(configured).stdout)["decision_id"]

    database = _open(state_dir)
    try:
        decisions = OperatorDecisions(database)
        watchdog, created = decisions.raise_request(
            DecisionRequest(
                issue_id=ISSUE,
                project_key=PROJECT,
                cell_id=BUILDER_CELL,
                session_id=BUILDER_SESSION,
                requesting_role="watchdog",
                question="Is this seat stuck or thinking?",
                authority_reason="a response watchdog escalation",
                facts=(),
                options=(
                    DecisionOption(label="stuck", tradeoffs="nudge it"),
                    DecisionOption(label="thinking", tradeoffs="wait"),
                ),
                recommendation="wait a bit longer",
                delay_impact="the seat stays idle",
                paused_scope=ISSUE,
                category="response_watchdog_uncertain",
            )
        )
        assert created is True
        assert watchdog.urgency == URGENCY_NORMAL
        inbox = [d.decision_id for d in decisions.inbox(PROJECT)]
    finally:
        database.close()

    # Tied urgency: the older (product) decision still leads the newer
    # watchdog row, instead of being pushed behind it by a lower default.
    assert inbox.index(product_decision_id) < inbox.index(watchdog.decision_id)


def test_lost_comment_response_is_adopted_not_reposted(
    repo: tuple[tuple[Path, Path], CommentingLinear],
) -> None:
    configured, linear = repo
    _repo_root, state_dir = configured

    linear.lose_comment_response = True
    body = json.loads(_request(configured).stdout)
    decision_id = body["decision_id"]
    assert body["comment"] == "retrying"
    assert len(linear.comments) == 1  # Linear accepted it; the reply was lost

    database = _open(state_dir)
    try:
        from hermes_orchestrator.task_linear_sync import TaskLinearSync

        outcomes = asyncio.run(
            TaskLinearSync(
                database, transport=linear, team_id_for_project=lambda key: TEAM_ID
            ).run(node_id=f"decision:{decision_id}")
        )
        assert [o.status for o in outcomes] == ["applied"]
        state = database.scalar(
            "SELECT state FROM external_effects WHERE effect_id = ?",
            (comment_effect_id(decision_id),),
        )
        assert state == "completed"
    finally:
        database.close()
    assert len(linear.comments) == 1
    assert [op for op, _ in linear.calls].count("CommentIdentity") == 1


def test_wrong_session_is_refused_with_zero_writes(
    repo: tuple[tuple[Path, Path], CommentingLinear],
) -> None:
    configured, linear = repo
    _repo_root, state_dir = configured

    before = _counts(state_dir)
    result = _request(configured, session=OTHER_SESSION)
    assert result.exit_code == 1
    assert json.loads(result.stdout)["refused"] == "decision_request_not_owner"
    assert _counts(state_dir) == before
    assert linear.calls == []
    for code in (
        "decision_request_not_owner",
        "decision_request_no_lane",
        "decision_request_invalid",
    ):
        assert code in REFUSALS


def test_a_single_option_is_refused_with_zero_writes(
    repo: tuple[tuple[Path, Path], CommentingLinear],
) -> None:
    configured, _linear = repo
    _repo_root, state_dir = configured

    before = _counts(state_dir)
    result = invoke(
        [
            *base_arguments(configured),
            "decision",
            "request",
            "--issue",
            ISSUE,
            "--session",
            BUILDER_SESSION,
            "--question",
            QUESTION,
            "--option",
            OPTIONS[0],
            "--recommendation",
            RECOMMENDATION,
            "--json",
        ]
    )
    assert result.exit_code == 1
    assert json.loads(result.stdout)["refused"] == "decision_request_invalid"
    assert _counts(state_dir) == before


def test_status_flags_a_hold_older_than_thirty_minutes(
    repo: tuple[tuple[Path, Path], CommentingLinear],
) -> None:
    configured, _linear = repo
    _repo_root, state_dir = configured

    decision_id = json.loads(_request(configured).stdout)["decision_id"]
    old = (datetime.now(UTC) - timedelta(minutes=47)).isoformat()
    database = _open(state_dir)
    try:
        with database.transaction() as connection:
            connection.execute(
                "UPDATE operator_decisions SET recorded_at = ? WHERE decision_id = ?",
                (old, decision_id),
            )
    finally:
        database.close()
    [held] = _status(configured)["product_decisions"]
    assert held["overdue"] is True
    assert held["age_minutes"] >= 47
    human = invoke([*base_arguments(configured), "status"])
    assert (
        f"PRODUCT DECISION OVERDUE: {ISSUE} awaiting decision {decision_id}"
        in human.stdout
    )


def test_reconcile_flags_a_hand_posted_hold_once(
    repo: tuple[tuple[Path, Path], CommentingLinear],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    configured, _linear = repo
    _repo_root, state_dir = configured

    hand_comment = {
        "id": "comment-hand-3697",
        "body": f"**{COMMENT_HEADING}**: which checkout flow ships?",
        "createdAt": HAND_COMMENT_AT,
    }
    recorded_comment: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        assert payload["operationName"] == "IssueComments"
        nodes = [hand_comment] + ([recorded_comment] if recorded_comment else [])
        return httpx.Response(
            200,
            json={
                "data": {"issue": {"identifier": ISSUE, "comments": {"nodes": nodes}}}
            },
        )

    reader = LinearIssueReader(
        "fake-token", client=httpx.Client(transport=httpx.MockTransport(handler))
    )

    class _Reads:
        def get_issue(self, issue_id: str) -> object:
            return types.SimpleNamespace(status="In Development")

        def get_issue_comments(self, issue_id: str) -> object:
            return reader.get_issue_comments(issue_id)

    monkeypatch.setattr(cli_module, "_LazyLinearReads", lambda keychain: _Reads())

    # A recorded request's own comment is never flagged.
    decision_id = json.loads(_request(configured).stdout)["decision_id"]
    recorded_comment.update(
        id="comment-recorded",
        body=f"**{COMMENT_HEADING}** (decision `{decision_id}`)",
        createdAt="2026-09-29T08:00:00.000Z",
    )

    def reconcile() -> list[dict]:
        result = invoke(
            [*base_arguments(configured), "reconcile", "--linear", "--json"]
        )
        return json.loads(result.stdout)["unrecorded_decision_comments"]

    first = reconcile()
    assert first == [
        {
            "issue_id": ISSUE,
            "project_key": PROJECT,
            "comment_id": "comment-hand-3697",
            "created_at": HAND_COMMENT_AT,
            "new": True,
        }
    ]
    second = reconcile()
    assert [finding["new"] for finding in second] == [False]
    database = _open(state_dir)
    try:
        journaled = database.scalar(
            "SELECT count(*) FROM events "
            "WHERE event_type = 'operator_decision.unrecorded_comment'"
        )
    finally:
        database.close()
    assert journaled == 1


def test_completing_the_issue_while_its_decision_is_pending_clears_the_park(
    repo: tuple[tuple[Path, Path], CommentingLinear],
) -> None:
    """Minor 9: an issue folded into another (``QueueService.complete``'s
    ``superseded_by``, INFRA-570 -- the production path that completes an
    issue despite its project's still-active cell) while its product
    decision is still pending is no longer parked on that decision -- the
    pre-existing terminal-state pass (``project_work_graph`` ~2670) already
    stamps a ``done`` node's own ``parked_reason`` before the INFRA-604
    awaiting-decision pass runs, and that pass's terminal-state skip (fix
    4) leaves it alone. ``apply_operator_decision`` still clears the
    pending row with zero errors -- nothing about completing the issue
    changes the decision's own lifecycle."""

    from hermes_orchestrator.queue import QueueService

    configured, _linear = repo
    _repo_root, state_dir = configured

    decision_id = json.loads(_request(configured).stdout)["decision_id"]
    assert _graph_node(state_dir).parked_reason == f"awaiting decision {decision_id}"

    absorber = "1ALL-9998"
    database = _open(state_dir)
    try:
        with database.transaction() as connection:
            connection.execute(
                "INSERT INTO admitted_issues("
                "issue_id, project_key, priority, state, instruction_id, "
                "dependency_ready, overlap_risk, admitted_at, updated_at"
                ") VALUES (?, ?, 1, 'queued', ?, 1, 0, ?, ?)",
                (
                    absorber,
                    PROJECT,
                    f"instr-{absorber}",
                    "2026-09-28T00:00:00+00:00",
                    "2026-09-28T00:00:00+00:00",
                ),
            )
        queue = QueueService(database, EventStore(database), registered_projects=())
        queue.complete(
            ISSUE,
            reason="folded into the absorbing issue",
            evidence=f"duplicate scope, see {absorber}",
            superseded_by=absorber,
        )
    finally:
        database.close()

    # The park is gone: the node no longer says "awaiting decision
    # <id>" -- it now carries the terminal pass's own "done" reason,
    # stamped before the awaiting-decision pass ever runs.
    node = _graph_node(state_dir)
    assert node.state == "done"
    assert node.parked_reason == "done"

    database = _open(state_dir)
    try:
        pending_status = database.scalar(
            "SELECT status FROM operator_decisions WHERE decision_id = ?",
            (decision_id,),
        )
    finally:
        database.close()
    assert pending_status == "pending"

    resolved = _resolve(configured, decision_id)
    assert resolved["state"]["decision_id"] == decision_id
    assert resolved["state"]["status"] == "approved"

    database = _open(state_dir)
    try:
        applied_status = database.scalar(
            "SELECT status FROM operator_decisions WHERE decision_id = ?",
            (decision_id,),
        )
    finally:
        database.close()
    assert applied_status == "approved"
