"""INFRA-487: Linear projection verification on the merger-turn path.

The live shape (INFRA-426, 2026-09-22): a ``corrections_required``
submission journals its return-to-lead projection (``In Development`` +
``operator``) for the next recovery boundary. The issue already sat in
``In Progress`` (the configured ``In Development`` id, moved there by the
GitHub integration) with no assignee, so the replay wrote the assignee
only. Linear's history shows that write landing once and never being
reverted, yet the client's separate read-back returned the pre-write
assignee and ``submit-review`` logged "Linear assignee projection
verification failed". The next boundary found the target already held.

These tests drive the real ``MergerTurnService.handle_turn`` recovery
boundary (``resume_settlements``) over the real ``LinearClient`` and a
fake Linear with a lagging read replica.
"""

from __future__ import annotations

from typing import Any

import pytest

from hermes_orchestrator.linear import ExternalEffectStore, LinearClient
from tests.integration.test_fable_ready_acceptance import SHA_A
from tests.test_merger_turns import _refuse_credentials, _submission
from tests.test_merger_turns import flow as flow

_OPERATOR = "user-operator"


class _LaggingLinear:
    """Linear's GraphQL API over a primary and a lagging read replica.

    ``Issue`` reads are served from the replica for ``stale_reads`` reads
    after each write; an ``IssueUpdate`` answers from the primary with
    exactly the fields its selection set asks for, as Linear does. With
    ``applies_assignee=False`` Linear accepts the update (``success``)
    but does not apply the assignee; ``applies_status=False`` is the
    identical switch for the status field: either way, Linear accepts
    the write and its own answer never holds the target -- a real,
    permanent mismatch, not a transient one a retry could ever resolve.
    """

    def __init__(
        self,
        *,
        stale_reads: int,
        applies_assignee: bool = True,
        applies_status: bool = True,
        initial_state_id: str = "state-development",
    ) -> None:
        self.primary: dict[str, Any] = {
            "state_id": initial_state_id,
            "assignee_id": None,
            "revision": "2026-09-22T20:13:55.412Z",
        }
        self.replica = dict(self.primary)
        self.stale_reads = stale_reads
        self.lag = 0
        self.applies_assignee = applies_assignee
        self.applies_status = applies_status
        self.updates: list[dict[str, Any]] = []

    @staticmethod
    def _issue(identifier: str, source: dict[str, Any]) -> dict[str, Any]:
        assignee = source["assignee_id"]
        return {
            "id": "linear-eng-10",
            "identifier": identifier,
            "updatedAt": source["revision"],
            "state": {
                "id": source["state_id"],
                "name": "In Progress",
                "type": "started",
            },
            "assignee": None if assignee is None else {"id": assignee},
            "team": {"id": "team-engineering"},
        }

    async def execute(
        self, operation: str, query: str, variables: dict[str, Any]
    ) -> dict[str, Any]:
        identifier = str(variables["id"])
        if operation == "Issue":
            source = self.replica if self.lag > 0 else self.primary
            self.lag = max(0, self.lag - 1)
            return {"issue": self._issue(identifier, source)}
        assert operation == "IssueUpdate"
        update = dict(variables["input"])
        self.updates.append(update)
        self.replica = dict(self.primary)
        if "stateId" in update and self.applies_status:
            self.primary["state_id"] = update["stateId"]
        if "assigneeId" in update and self.applies_assignee:
            self.primary["assignee_id"] = update["assigneeId"]
        self.primary["revision"] = f"2026-09-22T20:39:0{len(self.updates)}.210Z"
        self.lag = self.stale_reads
        written: dict[str, Any] = {
            "id": variables["id"],
            "updatedAt": self.primary["revision"],
        }
        full = self._issue(identifier, self.primary)
        if "state {" in query:
            written["state"] = full["state"]
        if "assignee {" in query:
            written["assignee"] = full["assignee"]
        return {"issueUpdate": {"success": True, "issue": written}}


async def _journal_return_projection(flow: Any, linear: _LaggingLinear) -> str:
    """Settle a credential-free ``corrections_required`` verdict (the
    ``submit-review`` shape), then give the recovery boundary a live
    ``LinearClient`` over ``linear``. Returns the pending effect id."""

    await flow.merger.ensure_thread("demo")
    branch = flow.stage("ENG-10", SHA_A, pr_number=15)
    emitted = await flow.emitter.emit("demo", "ENG-10", verification=(("t", "ok"),))
    _refuse_credentials(flow)
    outcome = await flow.turns.submit_review(
        "demo",
        **_submission(
            emitted.event.event_id,
            "ENG-10",
            SHA_A,
            flow.verdict(SHA_A, branch, 15, defect=True),
        ),
    )
    assert outcome.kind == "corrections_required", outcome
    effect_id = f"linear:ENG-10:corrections:review:demo:{emitted.event.event_id}"
    flow.reviews._linear = LinearClient(
        transport=linear,
        effects=ExternalEffectStore(flow.database),
        status_ids={
            "Todo": "state-todo",
            "In Development": "state-development",
            "Review": "state-review",
            "QA": "state-qa",
            "Done": "state-done",
        },
        assignee_ids={"operator": _OPERATOR, "ryan": "user-ryan"},
        expected_team_id="team-engineering",
    )
    return effect_id


def _effect(flow: Any, effect_id: str) -> Any:
    return ExternalEffectStore(flow.database).get(effect_id)


@pytest.mark.asyncio
async def test_clean_merger_turn_logs_no_projection_failure(
    flow: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    linear = _LaggingLinear(stale_reads=1)
    effect_id = await _journal_return_projection(flow, linear)
    assert _effect(flow, effect_id).state == "pending"
    capsys.readouterr()

    await flow.turns.handle_turn("demo")

    err = capsys.readouterr().err
    assert "verification failed" not in err
    assert effect_id not in err
    # One write, verified from Linear's own answer to it, and done.
    assert linear.updates == [{"assigneeId": _OPERATOR}]
    assert linear.primary["assignee_id"] == _OPERATOR
    effect = _effect(flow, effect_id)
    assert effect.state == "completed"
    assert effect.response["changed_fields"] == ["assignee"]
    assert effect.response["response_revision"] == linear.primary["revision"]

    # The next turn is a quiet no-op: no write, nothing logged.
    await flow.turns.handle_turn("demo")
    assert "projection" not in capsys.readouterr().err
    assert len(linear.updates) == 1


@pytest.mark.asyncio
async def test_real_projection_mismatch_logs_once_and_never_retries(
    flow: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    linear = _LaggingLinear(stale_reads=0, applies_assignee=False)
    effect_id = await _journal_return_projection(flow, linear)
    capsys.readouterr()

    await flow.turns.handle_turn("demo")

    err = capsys.readouterr().err
    failures = [
        line
        for line in err.splitlines()
        if "assignee projection verification failed" in line
    ]
    assert len(failures) == 1, err
    assert effect_id in failures[0]
    assert linear.updates == [{"assigneeId": _OPERATOR}]
    effect = _effect(flow, effect_id)
    assert effect.state == "completed"
    assert effect.response["retired"] is True
    assert "assignee projection verification failed" in effect.response["reason"]

    # Every later boundary short-circuits on the retired row: no second
    # write, and the failure is not logged again.
    for _ in range(2):
        await flow.turns.handle_turn("demo")
    assert "verification failed" not in capsys.readouterr().err
    assert len(linear.updates) == 1


@pytest.mark.asyncio
async def test_real_status_mismatch_logs_once_and_never_retries(
    flow: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    """INFRA-487 finding 5(a): the STATUS half of the same not-applied
    handling, on the identical fail-soft return-to-lead recovery sweep
    the assignee mismatch above already proves. The issue starts in
    Linear's ``Review`` state, so the return-to-lead target (``In
    Development`` + ``operator``) genuinely requires a status write --
    which Linear accepts without applying."""

    linear = _LaggingLinear(
        stale_reads=0, applies_status=False, initial_state_id="state-review"
    )
    effect_id = await _journal_return_projection(flow, linear)
    capsys.readouterr()

    await flow.turns.handle_turn("demo")

    err = capsys.readouterr().err
    failures = [
        line
        for line in err.splitlines()
        if "status projection verification failed" in line
    ]
    assert len(failures) == 1, err
    assert effect_id in failures[0]
    assert linear.updates == [{"stateId": "state-development", "assigneeId": _OPERATOR}]
    effect = _effect(flow, effect_id)
    assert effect.state == "completed"
    assert effect.response["retired"] is True
    assert "status projection verification failed" in effect.response["reason"]
    n = flow.database.execute(
        "SELECT COUNT(*) AS n FROM events WHERE event_type = "
        "'issue.linear_projection_not_applied' AND aggregate_id = ?",
        ("ENG-10",),
    ).fetchone()["n"]
    assert n == 1

    # Every later boundary short-circuits on the retired row: no second
    # write, and the failure is not logged again.
    for _ in range(2):
        await flow.turns.handle_turn("demo")
    assert "verification failed" not in capsys.readouterr().err
    assert len(linear.updates) == 1


async def _merge_with_linear(
    flow: Any, linear: _LaggingLinear, issue_id: str, pr_number: int
) -> Any:
    """Drive a real merge -- the ``submit-review`` shape a GOOD verdict
    takes -- with ``flow.reviews``'s Linear client already swapped to a
    real ``LinearClient`` over ``linear``, so the post-merge projection
    ``_settle_proven`` runs synchronously against ``linear``, not the
    default fake. Returns the merged issue's ``ReviewRecord``."""

    flow.reviews._linear = LinearClient(
        transport=linear,
        effects=ExternalEffectStore(flow.database),
        status_ids={
            "Todo": "state-todo",
            "In Development": "state-development",
            "Review": "state-review",
            "QA": "state-qa",
            "Done": "state-done",
        },
        assignee_ids={"operator": _OPERATOR, "ryan": "user-ryan"},
        expected_team_id="team-engineering",
    )
    await flow.merger.ensure_thread("demo")
    branch = flow.stage(issue_id, SHA_A, pr_number=pr_number)
    emitted = await flow.emitter.emit(
        "demo", issue_id, verification=(("t", "ok"),)
    )
    outcome = await flow.turns.submit_review(
        "demo",
        **_submission(
            emitted.event.event_id,
            issue_id,
            SHA_A,
            flow.verdict(SHA_A, branch, pr_number),
        ),
    )
    assert outcome.kind == "merged", outcome
    record = flow.reviews.current_review(issue_id)
    assert record is not None
    return record


def _not_applied_event_count(flow: Any, issue_id: str) -> int:
    return int(
        flow.database.execute(
            "SELECT COUNT(*) AS n FROM events WHERE event_type = "
            "'issue.linear_projection_not_applied' AND aggregate_id = ?",
            (issue_id,),
        ).fetchone()["n"]
    )


def _not_applied_event_count_for_effect(
    flow: Any, issue_id: str, effect_id: str
) -> int:
    """Scoped to one effect id's own payload -- unlike
    :func:`_not_applied_event_count`, which counts every not-applied
    event for the whole issue. A GOOD-verdict merge's approval step
    projects its own, separate ``...:review:...`` effect before the
    merge; when that ALSO fails to apply (the same blanket ``_Lagging
    Linear(applies_status=False)`` switch blocks it too, since it is
    also a status write), it durably journals its own, independent
    event -- correct, unrelated behaviour, not what a hop-walk test
    is about."""

    return int(
        flow.database.execute(
            "SELECT COUNT(*) AS n FROM events WHERE event_type = "
            "'issue.linear_projection_not_applied' AND aggregate_id = ? "
            "AND json_extract(payload_json, '$.effect_id') = ?",
            (issue_id, effect_id),
        ).fetchone()["n"]
    )


@pytest.mark.asyncio
async def test_post_merge_status_mismatch_retires_without_raising(
    flow: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    """INFRA-487 finding 5(b): the post-merge projection
    (``_project_after_merge`` -> ``_execute_projection_under_claim``,
    ``fail_soft=False`` by default -- this is NOT the fail-soft sweep
    the two tests above exercise) still returns ``"retired"`` instead of
    raising when Linear accepts the write and does not apply it. The
    issue starts in ``Review``, a legal DIRECT single hop to the merge's
    ``Done`` target, so this proves the non-hop branch."""

    linear = _LaggingLinear(
        stale_reads=0, applies_status=False, initial_state_id="state-review"
    )
    capsys.readouterr()

    record = await _merge_with_linear(flow, linear, "ENG-11", 21)

    effect_id = f"linear:ENG-11:after-merge:{record.review_id}"
    err = capsys.readouterr().err
    failures = [
        line
        for line in err.splitlines()
        if "status projection verification failed" in line
    ]
    assert len(failures) == 1, err
    assert effect_id in failures[0]
    effect = _effect(flow, effect_id)
    assert effect is not None
    assert effect.state == "completed"
    assert effect.response["retired"] is True
    assert "status projection verification failed" in effect.response["reason"]
    assert _not_applied_event_count(flow, "ENG-11") == 1

    # A direct (single-hop) target: no ``:via:`` row was ever opened.
    assert _effect(flow, f"{effect_id}:via:Review") is None


@pytest.mark.asyncio
async def test_post_merge_hop_mismatch_retires_the_hop_and_the_parent_once(
    flow: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    """INFRA-487 finding 5(c): a merge target unreachable in a single
    hop from the issue's current Linear status (``In Development`` ->
    ``Done``) walks the legal intermediate hop (``_apply_after_merge_
    target``: In Development -> Review -> Done). When Linear accepts
    that intermediate hop's write but does not apply it, the hop's own
    ``:via:`` effect row must not strand pending forever -- and the
    whole walk journals exactly ONE durable trace event, not one per
    hop.

    The issue starts in ``In Development``, so the SAME blanket
    ``applies_status=False`` switch also blocks the pre-merge approval's
    own, separate move to ``Review`` (``_execute_approval_projection``,
    effect id ``linear:ENG-12:review:...``) -- that is correct,
    independent not-applied handling for a DIFFERENT effect, not the
    bug under test here, so the assertions below are scoped to the
    after-merge effect id specifically rather than to the whole test."""

    linear = _LaggingLinear(stale_reads=0, applies_status=False)
    capsys.readouterr()

    record = await _merge_with_linear(flow, linear, "ENG-12", 22)

    effect_id = f"linear:ENG-12:after-merge:{record.review_id}"
    hop_effect_id = f"{effect_id}:via:Review"
    err = capsys.readouterr().err
    failures = [
        line
        for line in err.splitlines()
        if "status projection verification failed" in line and effect_id in line
    ]
    assert len(failures) == 1, err

    parent = _effect(flow, effect_id)
    assert parent is not None
    assert parent.state == "completed"
    assert parent.response["retired"] is True

    hop = _effect(flow, hop_effect_id)
    assert hop is not None
    assert hop.state == "completed"
    assert hop.response["retired"] is True

    # Exactly one durable trace event for the after-merge chain -- the
    # parent's own handler journals it; the hop's own retire (inside
    # ``_apply_after_merge_target``) does not journal a second one.
    assert _not_applied_event_count_for_effect(flow, "ENG-12", effect_id) == 1
