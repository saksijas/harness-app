"""The global Hermes operator-decision inbox.

INFRA-224: a resolution must durably record the operator's answer, wake
the exact waiting lane exactly once, and let the caller resume from the
named next action; a duplicate raise or a duplicate resolve must never
create a second row or a second wake, and a routine reversible
implementation choice must never reach the inbox at all.
"""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID

import pytest

from hermes_orchestrator.db import Database
from hermes_orchestrator.decision_inbox import DecisionInbox, ResolutionResult
from hermes_orchestrator.events import EventStore
from hermes_orchestrator.lead_wakes import LeadTerminalWakes
from hermes_orchestrator.operator_decisions import (
    DecisionOption,
    DecisionRefused,
    DecisionRequest,
    OperatorDecisions,
)

SESSION_ID = UUID("11111111-1111-4111-8111-111111111111")
OTHER_SESSION_ID = UUID("22222222-2222-4222-8222-222222222222")

NOW = datetime(2026, 8, 28, 12, 0, tzinfo=UTC)


@pytest.fixture
def database(tmp_path: Path) -> Iterator[Database]:
    value = Database.open(tmp_path / "state.db")
    try:
        yield value
    finally:
        value.close()


def seed_cell(
    database: Database,
    *,
    cell_id: str = "cell-1",
    project_key: str = "demo",
    session_id: UUID = SESSION_ID,
    profile_alias: str = "max-a",
) -> None:
    stamp = NOW.isoformat()
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO project_cells(cell_id, project_key, state, "
            "profile_alias, session_id, created_at, updated_at) VALUES "
            "(?, ?, 'active', ?, ?, ?, ?)",
            (cell_id, project_key, profile_alias, str(session_id), stamp, stamp),
        )


def build_inbox(
    database: Database, *, events: EventStore | None = None
) -> DecisionInbox:
    decisions = OperatorDecisions(database, now=lambda: NOW)
    wakes = LeadTerminalWakes(
        database=database,
        events=EventStore(database),
        now=lambda: NOW,
    )
    return DecisionInbox(
        database,
        decisions=decisions,
        wakes=wakes,
        events=events,
        now=lambda: NOW,
    )


def authority_request(**overrides: object) -> DecisionRequest:
    defaults: dict[str, object] = {
        "issue_id": "INFRA-224",
        "project_key": "demo",
        "cell_id": "cell-1",
        "session_id": str(SESSION_ID),
        "requesting_role": "lead",
        "question": "Should we roll back the schema change?",
        "authority_reason": "Irreversible data migration risk.",
        "facts": ("Migration touched 40k rows.", "No backup taken."),
        "options": (
            DecisionOption(label="roll back", tradeoffs="loses new writes"),
            DecisionOption(label="roll forward", tradeoffs="risk of corruption"),
        ),
        "recommendation": "roll back",
        "delay_impact": "Blocks INFRA-224 until answered.",
        "paused_scope": "issue:INFRA-224",
    }
    defaults.update(overrides)
    return DecisionRequest(**defaults)  # type: ignore[arg-type]


def wakes_for(database: Database, kind: str) -> list[object]:
    return database.execute(
        "SELECT * FROM lead_terminal_wakes WHERE kind = ? ORDER BY rowid",
        (kind,),
    ).fetchall()


class TestRaiseRequest:
    def test_two_projects_raise_independent_decisions(
        self, database: Database
    ) -> None:
        seed_cell(database, cell_id="cell-1", project_key="demo")
        seed_cell(
            database,
            cell_id="cell-2",
            project_key="alpha",
            session_id=OTHER_SESSION_ID,
        )
        inbox = build_inbox(database)

        demo, demo_created = inbox.raise_request(
            authority_request(project_key="demo", question="Demo question?")
        )
        alpha, alpha_created = inbox.raise_request(
            authority_request(
                project_key="alpha",
                cell_id="cell-2",
                session_id=str(OTHER_SESSION_ID),
                question="Alpha question?",
            )
        )

        assert demo_created is True
        assert alpha_created is True
        assert {d.decision_id for d in inbox.list()} == {
            demo.decision_id,
            alpha.decision_id,
        }
        assert [d.decision_id for d in inbox.list("demo")] == [demo.decision_id]
        assert [d.decision_id for d in inbox.list("alpha")] == [alpha.decision_id]

    def test_list_is_global_and_ordered_by_urgency_then_oldest(
        self, database: Database
    ) -> None:
        seed_cell(database)
        inbox = build_inbox(database)

        low, _ = inbox.raise_request(
            authority_request(urgency=3, question="Low urgency question?")
        )
        critical, _ = inbox.raise_request(
            authority_request(urgency=0, question="Critical urgency question?")
        )

        assert [d.decision_id for d in inbox.list()] == [
            critical.decision_id,
            low.decision_id,
        ]
        assert inbox.next() is not None
        assert inbox.next().decision_id == critical.decision_id  # type: ignore[union-attr]
        assert inbox.count() == 2

    def test_a_duplicate_raise_returns_the_same_decision_and_inserts_nothing(
        self, database: Database
    ) -> None:
        seed_cell(database)
        inbox = build_inbox(database)

        first, created_first = inbox.raise_request(authority_request())
        second, created_second = inbox.raise_request(authority_request())

        assert created_first is True
        assert created_second is False
        assert first == second
        count = database.scalar(
            "SELECT COUNT(*) FROM operator_decisions WHERE issue_id = ?",
            ("INFRA-224",),
        )
        assert count == 1

    def test_raise_journals_an_event_only_when_created(
        self, database: Database
    ) -> None:
        seed_cell(database)
        events = EventStore(database)
        inbox = build_inbox(database, events=events)

        decision, created = inbox.raise_request(authority_request())
        inbox.raise_request(authority_request())

        assert created is True
        rows = database.execute(
            "SELECT aggregate_id FROM events "
            "WHERE event_type = 'operator_decision.raised'"
        ).fetchall()
        assert [str(row["aggregate_id"]) for row in rows] == [decision.decision_id]

    def test_an_agent_owned_category_is_refused_and_inserts_nothing(
        self, database: Database
    ) -> None:
        seed_cell(database)
        inbox = build_inbox(database)

        with pytest.raises(DecisionRefused):
            inbox.raise_request(authority_request(category="small_fix"))

        assert database.scalar("SELECT COUNT(*) FROM operator_decisions") == 0

    def test_summary_shape(self, database: Database) -> None:
        seed_cell(database)
        inbox = build_inbox(database)
        decision, _ = inbox.raise_request(
            authority_request(
                urgency=0,
                question=(
                    "Should we roll back the schema change given the "
                    "irreversible migration already touched forty "
                    "thousand rows in production tonight?"
                ),
            )
        )

        line = inbox.summary(decision)

        assert line.startswith("[INFRA-224] (critical) ")
        assert len(line) <= len("[INFRA-224] (critical) ") + 80
        assert "…" in line or "rows" in line


class TestResolve:
    def test_resolve_records_answer_and_commits_exactly_one_wake(
        self, database: Database
    ) -> None:
        seed_cell(database, cell_id="cell-1", session_id=SESSION_ID)
        inbox = build_inbox(database)
        decision, _ = inbox.raise_request(authority_request())

        result = inbox.resolve(
            decision.decision_id,
            status="approved",
            answer="Roll back the migration.",
            source_message="Operator: roll back.",
            next_action="rollback_migration",
        )

        assert isinstance(result, ResolutionResult)
        assert result.decision.status == "approved"
        assert result.decision.answer == "Roll back the migration."
        assert result.decision.next_action == "rollback_migration"
        assert result.woke is True
        assert result.wake_id is not None
        assert result.next is None

        rows = wakes_for(database, "decision_resolved")
        assert len(rows) == 1
        [row] = rows
        assert row["wake_id"] == result.wake_id
        assert row["project_key"] == "demo"
        assert row["cell_id"] == "cell-1"
        assert row["session_id"] == str(SESSION_ID)
        assert row["turn_key"] == f"decision:{decision.decision_id}"
        assert decision.decision_id in row["reason"]
        assert "approved" in row["reason"]
        assert "Roll back the migration." in row["reason"]
        assert "rollback_migration" in row["reason"]

    def test_resolve_returns_the_next_pending_decision(
        self, database: Database
    ) -> None:
        seed_cell(database)
        inbox = build_inbox(database)
        first, _ = inbox.raise_request(
            authority_request(question="First question?", urgency=1)
        )
        second, _ = inbox.raise_request(
            authority_request(question="Second question?", urgency=2)
        )

        result = inbox.resolve(
            first.decision_id,
            status="approved",
            answer="Go ahead.",
            source_message="Operator: go ahead.",
        )

        assert result.next is not None
        assert result.next.decision_id == second.decision_id

    def test_resolving_again_refuses_and_creates_no_second_wake(
        self, database: Database
    ) -> None:
        seed_cell(database)
        inbox = build_inbox(database)
        decision, _ = inbox.raise_request(authority_request())
        inbox.resolve(
            decision.decision_id,
            status="approved",
            answer="Roll back.",
            source_message="Operator: roll back.",
        )

        with pytest.raises(DecisionRefused):
            inbox.resolve(
                decision.decision_id,
                status="rejected",
                answer="Changed my mind.",
                source_message="Operator: nope.",
            )

        rows = wakes_for(database, "decision_resolved")
        assert len(rows) == 1

    def test_reconcile_recommits_a_missing_wake_and_is_idempotent(
        self, database: Database
    ) -> None:
        seed_cell(database)
        inbox = build_inbox(database)
        decision, _ = inbox.raise_request(authority_request())
        result = inbox.resolve(
            decision.decision_id,
            status="approved",
            answer="Roll back.",
            source_message="Operator: roll back.",
        )

        with database.transaction() as connection:
            connection.execute(
                "DELETE FROM lead_terminal_wakes WHERE wake_id = ?",
                (result.wake_id,),
            )
        assert wakes_for(database, "decision_resolved") == []

        first_pass = inbox.reconcile()
        assert first_pass == 1
        rows = wakes_for(database, "decision_resolved")
        assert len(rows) == 1

        second_pass = inbox.reconcile()
        assert second_pass == 0
        assert len(wakes_for(database, "decision_resolved")) == 1

    def test_reconcile_scopes_by_project(self, database: Database) -> None:
        seed_cell(database, cell_id="cell-1", project_key="demo")
        seed_cell(
            database,
            cell_id="cell-2",
            project_key="alpha",
            session_id=OTHER_SESSION_ID,
        )
        inbox = build_inbox(database)
        demo_decision, _ = inbox.raise_request(
            authority_request(project_key="demo", question="Demo question?")
        )
        alpha_decision, _ = inbox.raise_request(
            authority_request(
                project_key="alpha",
                cell_id="cell-2",
                session_id=str(OTHER_SESSION_ID),
                question="Alpha question?",
            )
        )
        demo_result = inbox.resolve(
            demo_decision.decision_id,
            status="approved",
            answer="Demo answer.",
            source_message="Operator: demo.",
        )
        alpha_result = inbox.resolve(
            alpha_decision.decision_id,
            status="approved",
            answer="Alpha answer.",
            source_message="Operator: alpha.",
        )
        with database.transaction() as connection:
            connection.execute(
                "DELETE FROM lead_terminal_wakes WHERE wake_id IN (?, ?)",
                (demo_result.wake_id, alpha_result.wake_id),
            )

        committed = inbox.reconcile("demo")

        assert committed == 1
        rows = wakes_for(database, "decision_resolved")
        assert [str(row["project_key"]) for row in rows] == ["demo"]


class TestBoundedResolutionWakes:
    """INFRA-563 correction e8be1591 packet 1: a watchdog decision's
    resolution wakes nobody, and the rest coalesce per seat."""

    def test_resolving_watchdog_decisions_commits_no_wake(
        self, database: Database
    ) -> None:
        seed_cell(database)
        inbox = build_inbox(database)
        resolved = []
        for index, category in enumerate(
            (
                "response_watchdog_uncertain",
                "response_watchdog_login_expired",
                "response_watchdog_destination_refused",
            )
        ):
            decision, _ = inbox.raise_request(
                authority_request(
                    requesting_role="response_watchdog",
                    category=category,
                    question=f"Watchdog question {index}?",
                )
            )
            resolved.append(
                inbox.resolve(
                    decision.decision_id,
                    status="approved",
                    answer="Look again.",
                    source_message="Operator: look again.",
                )
            )

        assert [(r.woke, r.wake_id) for r in resolved] == [(False, None)] * 3
        assert database.scalar("SELECT COUNT(*) FROM lead_terminal_wakes") == 0
        assert inbox.reconcile() == 0
        assert database.scalar("SELECT COUNT(*) FROM lead_terminal_wakes") == 0

    def test_reconcile_over_rejected_watchdog_rows_commits_no_wake(
        self, database: Database
    ) -> None:
        seed_cell(database)
        decisions = OperatorDecisions(database, now=lambda: NOW)
        inbox = build_inbox(database)
        withdrawn, _ = decisions.raise_request(
            authority_request(
                requesting_role="response_watchdog",
                category="response_watchdog_login_expired",
                question="Seat logged out?",
            )
        )
        with database.transaction() as connection:
            assert decisions.withdraw_request_in(
                connection,
                decision_id=withdrawn.decision_id,
                category="response_watchdog_login_expired",
                answer="the session this decision was raised for ended",
            )
        rejected, _ = decisions.raise_request(
            authority_request(
                requesting_role="response_watchdog",
                category="response_watchdog_uncertain",
                question="Unrecognized pane?",
            )
        )
        decisions.resolve(
            rejected.decision_id,
            status="rejected",
            answer="No automatic recovery.",
            source_message="Operator: no.",
        )

        assert inbox.reconcile() == 0
        assert database.scalar("SELECT COUNT(*) FROM lead_terminal_wakes") == 0

    def test_two_builder_questions_for_one_session_yield_one_undelivered_wake(
        self, database: Database
    ) -> None:
        seed_cell(database)
        events = EventStore(database)
        inbox = build_inbox(database, events=events)
        first, _ = inbox.raise_request(
            authority_request(requesting_role="builder", question="Split it?")
        )
        second, _ = inbox.raise_request(
            authority_request(requesting_role="builder", question="Rename it?")
        )

        one = inbox.resolve(
            first.decision_id,
            status="approved",
            answer="Split into two slices.",
            source_message="Operator: split.",
        )
        two = inbox.resolve(
            second.decision_id,
            status="rejected",
            answer="Keep the name.",
            source_message="Operator: keep.",
            next_action="continue_slice",
        )

        assert one.woke is True and two.woke is True
        undelivered = database.execute(
            "SELECT * FROM lead_terminal_wakes WHERE state = 'pending'"
        ).fetchall()
        assert len(undelivered) == 1
        [summary] = undelivered
        assert summary["wake_id"] == two.wake_id
        assert summary["turn_key"] == f"decision:{second.decision_id}"
        reason = str(summary["reason"])
        assert reason.startswith(
            f"2 decisions resolved [{first.decision_id},{second.decision_id}]: "
        )
        assert "Split into two slices." in reason
        assert "Keep the name." in reason
        assert "(next: continue_slice)" in reason
        superseded = database.execute(
            "SELECT wake_id, state FROM lead_terminal_wakes WHERE wake_id = ?",
            (one.wake_id,),
        ).fetchone()
        assert superseded["state"] == "superseded"
        coalesced = database.execute(
            "SELECT aggregate_id, payload_json FROM events "
            "WHERE event_type = 'lead_wake.coalesced'"
        ).fetchall()
        assert [row["aggregate_id"] for row in coalesced] == [one.wake_id]
        assert two.wake_id in coalesced[0]["payload_json"]

        # A third folds both earlier decisions in, and reconcile never
        # re-mints a coalesced (superseded) row.
        third, _ = inbox.raise_request(
            authority_request(requesting_role="builder", question="Retry CI?")
        )
        three = inbox.resolve(
            third.decision_id,
            status="approved",
            answer="Retry once.",
            source_message="Operator: retry.",
        )
        [latest] = database.execute(
            "SELECT * FROM lead_terminal_wakes WHERE state = 'pending'"
        ).fetchall()
        assert latest["wake_id"] == three.wake_id
        assert str(latest["reason"]).startswith(
            f"3 decisions resolved [{first.decision_id},{second.decision_id},"
            f"{third.decision_id}]: "
        )
        assert inbox.reconcile() == 0
        assert database.scalar("SELECT COUNT(*) FROM lead_terminal_wakes") == 3

    def test_a_delivered_wake_is_never_folded_and_other_seats_stay_apart(
        self, database: Database
    ) -> None:
        seed_cell(database)
        seed_cell(
            database,
            cell_id="cell-2",
            project_key="alpha",
            session_id=OTHER_SESSION_ID,
        )
        inbox = build_inbox(database)
        first, _ = inbox.raise_request(authority_request(question="One?"))
        other, _ = inbox.raise_request(
            authority_request(
                project_key="alpha",
                cell_id="cell-2",
                session_id=str(OTHER_SESSION_ID),
                question="Other seat?",
            )
        )
        one = inbox.resolve(
            first.decision_id,
            status="approved",
            answer="Yes.",
            source_message="Operator: yes.",
        )
        with database.transaction() as connection:
            connection.execute(
                "UPDATE lead_terminal_wakes SET state = 'delivered', "
                "delivered_at = ? WHERE wake_id = ?",
                (NOW.isoformat(), one.wake_id),
            )
        inbox.resolve(
            other.decision_id,
            status="approved",
            answer="Fine.",
            source_message="Operator: fine.",
        )
        second, _ = inbox.raise_request(authority_request(question="Two?"))
        two = inbox.resolve(
            second.decision_id,
            status="approved",
            answer="Also yes.",
            source_message="Operator: yes.",
        )

        states = {
            str(row["turn_key"]): (str(row["state"]), str(row["reason"]))
            for row in wakes_for(database, "decision_resolved")
        }
        assert states[f"decision:{first.decision_id}"][0] == "delivered"
        assert states[f"decision:{other.decision_id}"][0] == "pending"
        state, reason = states[f"decision:{second.decision_id}"]
        assert state == "pending"
        assert reason.startswith(f"decision {second.decision_id} resolved")
        assert two.woke is True

    def test_two_long_answers_coalesce_in_full(self, database: Database) -> None:
        """Critique M1: a Builder coordinator_action answer runs to ~660
        characters and the lead has no command to read a resolved
        decision, so the coalesced reason carries each answer whole."""

        seed_cell(database)
        inbox = build_inbox(database)
        answers = [
            " ".join(
                f"Sentence {n} of answer {which}: keep the slice narrow, "
                "rerun the focused suite, and report the sha."
                for n in range(8)
            )
            for which in ("one", "two")
        ]
        assert all(len(answer) > 600 for answer in answers)
        ids = []
        for index, answer in enumerate(answers):
            decision, _ = inbox.raise_request(
                authority_request(
                    requesting_role="builder",
                    category="coordinator_action",
                    question=f"Long question {index}?",
                )
            )
            inbox.resolve(
                decision.decision_id,
                status="approved",
                answer=answer,
                source_message="Operator: see answer.",
            )
            ids.append(decision.decision_id)

        [pending] = database.execute(
            "SELECT reason FROM lead_terminal_wakes WHERE state = 'pending'"
        ).fetchall()
        reason = str(pending["reason"])
        assert reason.startswith(f"2 decisions resolved [{ids[0]},{ids[1]}]: ")
        for answer in answers:
            assert answer in reason
        assert "earlier resolutions" not in reason

    def test_an_oversized_summary_drops_whole_oldest_entries_by_id(
        self, database: Database
    ) -> None:
        """Critique N2: the summary is bounded (8 KB) by dropping whole
        OLDEST entries and naming them; no answer is cut mid-sentence."""

        seed_cell(database)
        inbox = build_inbox(database)
        ids, answers = [], []
        for index in range(3):
            answer = f"Answer {index}. " + ("Full sentence kept whole. " * 130)
            decision, _ = inbox.raise_request(
                authority_request(
                    requesting_role="builder", question=f"Big question {index}?"
                )
            )
            inbox.resolve(
                decision.decision_id,
                status="approved",
                answer=answer,
                source_message="Operator: big.",
            )
            ids.append(decision.decision_id)
            answers.append(answer)

        [pending] = database.execute(
            "SELECT reason FROM lead_terminal_wakes WHERE state = 'pending'"
        ).fetchall()
        reason = str(pending["reason"])
        assert len(reason) <= 8192
        assert reason.startswith(f"3 decisions resolved [{','.join(ids)}]: ")
        assert f"1 earlier resolutions: see decision ids {ids[0]}; " in reason
        assert answers[0] not in reason
        assert answers[1] in reason and answers[2] in reason

    @pytest.mark.parametrize("seen", ["intake_offered", "channel_published"])
    def test_a_pending_wake_already_offered_or_published_is_never_folded(
        self, database: Database, seen: str
    ) -> None:
        """Critique S1: ``pending`` is not unseen. A wake lead intake has
        offered, or the channel hub has published, stays its own row."""

        seed_cell(database)
        inbox = build_inbox(database)
        first, _ = inbox.raise_request(authority_request(question="One?"))
        one = inbox.resolve(
            first.decision_id,
            status="approved",
            answer="Yes.",
            source_message="Operator: yes.",
        )
        stamp = NOW.isoformat()
        with database.transaction() as connection:
            if seen == "intake_offered":
                connection.execute(
                    "INSERT INTO lead_intake_deliveries(delivery_id, kind, "
                    "packet_id, cell_id, session_id, surface_uuid, state, "
                    "offer_token, offered_at, claimed_at, updated_at) VALUES "
                    "('d-1', 'HERMES_WORK_READY', ?, 'cell-1', ?, 'surface-1', "
                    "'offered', 'token-1', ?, ?, ?)",
                    (one.wake_id, str(SESSION_ID), stamp, stamp, stamp),
                )
            else:
                connection.execute(
                    "INSERT INTO channel_events(event_id, kind, packet_id, "
                    "cell_id, session_id, state, created_at, updated_at, "
                    "published_at) VALUES ('c-1', 'HERMES_WORK_READY', ?, "
                    "'cell-1', ?, 'published', ?, ?, ?)",
                    (one.wake_id, str(SESSION_ID), stamp, stamp, stamp),
                )
        second, _ = inbox.raise_request(authority_request(question="Two?"))
        two = inbox.resolve(
            second.decision_id,
            status="approved",
            answer="Also yes.",
            source_message="Operator: yes.",
        )

        rows = {
            str(row["wake_id"]): (str(row["state"]), str(row["reason"]))
            for row in wakes_for(database, "decision_resolved")
        }
        assert rows[one.wake_id][0] == "pending"
        state, reason = rows[two.wake_id]
        assert state == "pending"
        assert reason.startswith(f"decision {second.decision_id} resolved")
        assert (
            database.scalar(
                "SELECT COUNT(*) FROM events WHERE event_type = 'lead_wake.coalesced'"
            )
            == 0
        )

    def test_a_leftover_watchdog_wake_is_superseded_but_not_carried(
        self, database: Database
    ) -> None:
        """Critique S3: a pending ``decision_resolved`` wake left over for
        a watchdog decision (committed before packet 1a) is folded away
        on the next resolution, but its id and answer are not carried."""

        from hermes_orchestrator.lead_wakes import TerminalWakeInput

        seed_cell(database)
        decisions = OperatorDecisions(database, now=lambda: NOW)
        inbox = build_inbox(database, events=EventStore(database))
        watchdog, _ = decisions.raise_request(
            authority_request(
                requesting_role="response_watchdog",
                category="response_watchdog_uncertain",
                question="Unrecognized pane?",
            )
        )
        decisions.resolve(
            watchdog.decision_id,
            status="approved",
            answer="Watchdog answer.",
            source_message="Operator: look again.",
        )
        legacy = LeadTerminalWakes(
            database=database, events=EventStore(database), now=lambda: NOW
        ).commit(
            TerminalWakeInput(
                project_key="demo",
                issue_id="INFRA-224",
                cell_id="cell-1",
                session_id=SESSION_ID,
                profile_alias="max-a",
                turn_key=f"decision:{watchdog.decision_id}",
                kind="decision_resolved",
                reason=f"decision {watchdog.decision_id} resolved approved: "
                "Watchdog answer. (next: resume)",
            )
        )
        builder, _ = inbox.raise_request(
            authority_request(requesting_role="builder", question="Split?")
        )
        result = inbox.resolve(
            builder.decision_id,
            status="approved",
            answer="Split.",
            source_message="Operator: split.",
        )

        rows = {
            str(row["wake_id"]): (str(row["state"]), str(row["reason"]))
            for row in wakes_for(database, "decision_resolved")
        }
        assert rows[legacy.wake_id][0] == "superseded"
        state, reason = rows[result.wake_id]
        assert state == "pending"
        assert reason.startswith(f"decision {builder.decision_id} resolved")
        assert watchdog.decision_id not in reason
        assert "Watchdog answer." not in reason
