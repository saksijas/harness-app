"""``roles status``' review-lane seat view (INFRA-397 slice B), through
the real entry point.

Every test runs ``hermes_orchestrator.cli.main roles status`` -- the
``--json`` form and the human form -- against the same migrated SQLite
database the seat-flip suite uses (``tests/test_reviewer_seat_flip``):
a READY Codex channel at generation 5 that ``reviewer-seat rotate``
moves onto the interim seat ``reviewer-seat:demo``.

``roles status`` is a READ: every case proves, by whole-database
equality (every row of every table, ``events`` included), that neither
form wrote anything. It probes no process, so no test stubs one -- and
no status it prints says "alive" or "dead".

**Nothing here writes a wake or packet column by hand** (INFRA-397
correction, packet 1). A wake is offered to the seat by the real
``CandidateEmitter`` -> ``ClaudeMergerDelivery`` -> ``ClaudeCodeSeat
Adapter`` path, which writes the dispatch receipt and the ``published``
``seat_packets`` row in one transaction; it is fetched by the adapter
method ``packet-fetch`` calls; it is admitted by a real daemon tick and
stalled by ``MergerTurnService``'s own CAS. The only thing a test sets
directly is ``SeatShapedFlow.clock`` -- the harness clock every one of
those writers already reads -- so each real stamp lands where the test
needs it on the wall clock ``roles status`` reads. The candidate this
correction repairs fabricated ``dispatch_thread_id``/``dispatched_at``
instead, and that is exactly why its tests could not see that the
printed clearing command never cleared the status.
"""

# The seat-flip suite's fixtures are imported by name, so every test
# parameter "redefines" one.
# ruff: noqa: F811

from __future__ import annotations

import asyncio
import json
import shlex
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from hermes_orchestrator.duo_check import probe_merger_seat
from hermes_orchestrator.events import EventStore
from hermes_orchestrator.reviewer_seats import ReviewerSeatRegistry
from hermes_orchestrator.role_reconcile import SEAT_STALE_AFTER
from hermes_orchestrator.seat_remedies import CLI_PREFIX, seat_not_bound_remedy
from tests.integration.test_fable_ready_acceptance import SHA_A
from tests.seat_review_flow import SeatShapedFlow
from tests.test_review_seat_lane import seed_managed_launch
from tests.test_reviewer_seat_flip import (  # noqa: F401 -- fixtures
    CODEX_GENERATION,
    CODEX_THREAD,
    PROJECT,
    REVIEWER_PROFILE,
    REVIEWER_SESSION,
    REVIEWER_SESSION_2,
    SEAT_CELL,
    _admit_through_production,
    _cli,
    _codex_is_gone,
    _emit,
    _everything,
    _json,
    _register,
    _seat,
    _tick,
    _wake,
    flow,
    repo,
    settings,
)

START_LANE = f"{CLI_PREFIX}start-lane --project {PROJECT} --lane review"
# What every non-adopted word says when no managed launch is proven:
# never walk an agent into a second Reviewer beside a live hand-run one.
# The alternatives are not restated here -- each word appends
# ``seat_not_bound_remedy``, the text ``duo-check`` prints.
LAUNCH_WARNING = (
    f"confirm it is gone or stop it first -- `{START_LANE}` LAUNCHES a managed "
    "Reviewer and opts the project into managed recovery"
)
HAND_LAUNCHED = f"hand-launched seat (managed=false): {LAUNCH_WARNING}"
CONFIRM_FIRST = (
    "FIRST confirm no hand-launched Reviewer is still running for this "
    "project (stop it first), then "
)
UNBOUND_REMEDY = seat_not_bound_remedy(PROJECT, prefix=CLI_PREFIX)
STALE_MINUTES = int(SEAT_STALE_AFTER.total_seconds() // 60)


def _status(
    repo: tuple[Path, Path], flow: SeatShapedFlow
) -> tuple[dict[str, Any], str, str]:
    """``(merger row, its exact JSON text, human output)`` -- with the
    whole-database zero-write proof around BOTH forms."""

    before = _everything(flow.database)
    result = _cli(repo, "roles", "status", "--project", PROJECT, "--json")
    human = _cli(repo, "roles", "status", "--project", PROJECT)
    assert result.exit_code == 0, result.output
    assert human.exit_code == 0, human.output
    assert _everything(flow.database) == before
    (row,) = [role for role in _json(result)["roles"] if role["kind"] == "merger"]
    return row, json.dumps(row), human.stdout


def _seat_line(human: str) -> str:
    (line,) = [line for line in human.splitlines() if line.startswith("  seat: ")]
    return line


def _on_the_seat(repo: tuple[Path, Path]) -> None:
    assert _register(repo).exit_code == 0
    assert _seat(repo, "rotate").exit_code == 0


def _register_leaving_channel_stale(
    flow: SeatShapedFlow,
    *,
    session: str,
    profile: str = REVIEWER_PROFILE,
    generation: int,
) -> None:
    """The worker-binding half only of ``reviewer-seat register``,
    through :class:`ReviewerSeatRegistry` directly rather than the
    ``reviewer-seat`` CLI.

    INFRA-494 made the CLI command rebind a stale, seat-routed channel
    onto the replacement session in the SAME transaction, so a channel
    left stale behind a re-registered seat can no longer be produced
    through ``reviewer-seat register`` itself -- the exact shape these
    tests below exist to prove a remedy/status for (mirrors
    ``tests/test_duo_check.py``'s ``_register_leaving_channel_stale``).
    Calling the registry directly reproduces it the one way it can
    still occur: an operator or a script re-registering the seat
    without going through the CLI command that now self-heals.
    """

    registry = ReviewerSeatRegistry(flow.database, EventStore(flow.database))
    registry.register(
        PROJECT,
        session_id=session,
        profile_alias=profile,
        expected_generation=generation,
    )


def _clock(flow: SeatShapedFlow, age: timedelta) -> datetime:
    """Move the harness clock every real writer below already reads, so
    the stamps THEY write are ``age`` old on the wall clock ``roles
    status`` reads. The only value any test sets directly."""

    flow.clock = datetime.now(UTC) - age
    return flow.clock


def _offer(
    flow: SeatShapedFlow,
    *,
    age: timedelta,
    issue: str = "ENG-10",
    sha: str = SHA_A,
    pr_number: int = 15,
) -> tuple[str, str]:
    """One candidate REALLY dispatched to the bound seat ``age`` ago.

    ``CandidateEmitter.emit`` registers the wake and hands it to
    ``ClaudeMergerDelivery``, which records the dispatch receipt and
    publishes the ``seat_packets`` row in one transaction and then
    releases the claim back to ``pending`` (``seat_receipt_pending``) --
    the durable shape of "offered to the seat and not yet fetched".

    Returns ``(event id, packet id)``; the packet id IS the first 32
    characters of the dispatch key both rows were written under.
    """

    _clock(flow, age)

    async def _stage() -> Any:
        return await _emit(flow, issue, sha, pr_number)

    emitted = asyncio.run(_stage())
    assert emitted.delivery.reason == "seat_receipt_pending", emitted.delivery
    event_id = str(emitted.event.event_id)
    key = str(
        flow.database.scalar(
            "SELECT dispatch_key FROM wake_deliveries WHERE event_id = ?",
            (event_id,),
        )
    )
    assert (
        flow.database.scalar(
            "SELECT state FROM seat_packets WHERE dispatch_key = ?", (key,)
        )
        == "published"
    )
    return event_id, key[:32]


def _fetch(
    flow: SeatShapedFlow,
    packet_id: str,
    *,
    age: timedelta,
    session: str = REVIEWER_SESSION,
) -> None:
    """The seat's own ``packet-fetch``, ``age`` ago: the very adapter
    method the CLI command runs, on the harness clock."""

    _clock(flow, age)
    flow.seat_port.receive(session, packet_id)


def _admit(flow: SeatShapedFlow, *, age: timedelta) -> None:
    """One real daemon maintenance tick: the delivery pass reads the
    seat's durable receipt and commits the admission
    (``channel_receipt_admitted``), moving the wake to ``delivered``."""

    _clock(flow, age)
    asyncio.run(_tick(flow))


def _stall(flow: SeatShapedFlow, event_id: str) -> None:
    """The real ``delivered -> stalled`` transition:
    ``MergerTurnService``'s own identity-bound CAS, the one writer of
    that state (INFRA-223). Only its trigger -- a provider turn-ended
    notification, which a seat route never receives -- is bypassed; the
    row it leaves is the one a project carries after a flip off Codex,
    and the one this view's requeue command exists for.
    """

    channel = flow.merger.read_channel(PROJECT)
    assert channel is not None
    outstanding = flow.turns.outstanding_wake(PROJECT)
    assert outstanding is not None
    event, state = outstanding
    assert event.event_id == event_id
    outcome = flow.turns._mark_wake_stalled(PROJECT, event, channel, state)
    assert outcome.kind == "stalled", outcome


def test_a_codex_routed_merger_row_is_byte_identical_to_before(
    repo: tuple[Path, Path], flow: SeatShapedFlow
) -> None:
    row, text, human = _status(repo, flow)

    # The exact text the pre-slice ``as_dict`` produced for this row, plus
    # INFRA-474's ``pending_push`` / ``pending_push_total`` (this row's
    # observed session id is None, so there is nothing to report: an
    # empty breakdown and a zero total) -- the same ten keys in order,
    # and no ``seat`` key at all.
    assert list(row) == [
        "project_key",
        "lane_role",
        "role",
        "kind",
        "status",
        "reason",
        "desired",
        "observed",
        "pending_push",
        "pending_push_total",
    ]
    assert text == json.dumps(
        {
            "project_key": PROJECT,
            "lane_role": "merger",
            "role": "claude-merger",
            "kind": "merger",
            "status": row["status"],
            "reason": row["reason"],
            "desired": row["desired"],
            "observed": {
                "cell_or_seat_id": CODEX_THREAD,
                "session_id": None,
                "generation": CODEX_GENERATION,
                "profile_alias": None,
                "runtime": "codex",
                "model": row["observed"]["model"],
                "provider": None,
                "package_id": "bounded-merger-v1",
                "content_hash": row["observed"]["content_hash"],
                "visible_surface": True,
                "surface_state": "ready",
            },
            "pending_push": {},
            "pending_push_total": 0,
        }
    )
    assert row["status"] == "drift"  # desired claude-code, observed codex
    assert "seat" not in human
    assert [line for line in human.splitlines() if line.startswith(" ")] == []


def test_a_hand_launched_bound_seat_is_adopted_and_unmanaged(
    repo: tuple[Path, Path], flow: SeatShapedFlow
) -> None:
    _on_the_seat(repo)

    row, _, human = _status(repo, flow)

    assert (row["status"], row["reason"]) == ("adopted", "identity matches")
    assert row["seat"] == {
        "status": "adopted",
        "detail": "the reviewer channel names the bound seat",
        "clearing_command": None,
        "clearing_precondition": None,
        "cell_id": SEAT_CELL,
        "session_id": REVIEWER_SESSION,
        "worker_generation": 1,
        "profile_alias": REVIEWER_PROFILE,
        "managed": False,
        "channel_generation": CODEX_GENERATION + 1,
        "seat_matches_channel": True,
        "last_sign_of_life_at": None,
        "last_sign_of_life_age_seconds": None,
        "waiting_event_id": None,
        "waiting_state": None,
        "waiting_age_seconds": None,
        "decided_event_id": None,
        "decided_age_seconds": None,
        "admitted_unsettled_event_ids": [],
    }
    assert _seat_line(human) == (
        f"  seat: adopted session={REVIEWER_SESSION} worker_generation=1 "
        f"managed=false channel_generation={CODEX_GENERATION + 1} "
        "seat_matches_channel=true last_sign_of_life_age_seconds=None "
        "waiting_age_seconds=None decided_age_seconds=None "
        "admitted_unsettled=-"
    )


def test_a_managed_bound_seat_is_adopted_and_managed(
    repo: tuple[Path, Path], flow: SeatShapedFlow
) -> None:
    _on_the_seat(repo)
    seed_managed_launch(
        flow.database,
        cell_id=SEAT_CELL,
        session_id=REVIEWER_SESSION,
        profile_alias=REVIEWER_PROFILE,
    )

    row, _, human = _status(repo, flow)

    assert (row["status"], row["reason"]) == ("adopted", "identity matches")
    assert row["seat"]["status"] == "adopted"
    assert row["seat"]["managed"] is True
    assert row["seat"]["session_id"] == REVIEWER_SESSION
    assert " managed=true " in _seat_line(human)


def test_a_managed_launch_of_another_session_does_not_make_the_seat_managed(
    repo: tuple[Path, Path], flow: SeatShapedFlow
) -> None:
    _on_the_seat(repo)
    seed_managed_launch(
        flow.database,
        cell_id=SEAT_CELL,
        session_id=REVIEWER_SESSION_2,
        profile_alias=REVIEWER_PROFILE,
    )

    row, _, _ = _status(repo, flow)

    assert row["seat"]["managed"] is False


def test_no_bound_seat_is_seat_unbound_and_names_the_shared_remedy(
    repo: tuple[Path, Path], flow: SeatShapedFlow
) -> None:
    _on_the_seat(repo)
    with flow.database.transaction() as connection:
        connection.execute(
            "UPDATE worker_bindings SET state = 'retired' WHERE cell_id = ?",
            (SEAT_CELL,),
        )

    row, _, human = _status(repo, flow)

    assert row["status"] == "stale"
    assert row["reason"] == (
        f"seat_unbound: no active Reviewer seat is bound to the ready channel "
        f"(seat cell {SEAT_CELL!r}); {UNBOUND_REMEDY}; if a hand-launched "
        f"Reviewer may still be running, {LAUNCH_WARNING}; "
        f"{CONFIRM_FIRST}clear with `{START_LANE}`"
    )
    assert row["seat"]["status"] == "seat_unbound"
    assert row["seat"]["clearing_precondition"].startswith("confirm no hand-launched")
    assert row["seat"]["clearing_command"] == START_LANE
    assert row["seat"]["session_id"] is None
    assert f"{PROJECT} merger claude-merger stale seat_unbound: " in human
    assert START_LANE in human
    assert _seat_line(human).startswith("  seat: seat_unbound session=None ")


def test_a_channel_that_does_not_name_the_active_seat_is_seat_generation_stale(
    repo: tuple[Path, Path], flow: SeatShapedFlow
) -> None:
    _on_the_seat(repo)
    # The Reviewer session restarted and was re-registered -- through the
    # registry directly (INFRA-494 made the CLI self-heal this, see
    # ``_register_leaving_channel_stale``) -- but the channel was never
    # rotated onto it.
    _register_leaving_channel_stale(flow, session=REVIEWER_SESSION_2, generation=1)

    row, _, human = _status(repo, flow)

    command = (
        f"{CLI_PREFIX}reviewer-seat rotate --project {PROJECT} "
        f"--session {REVIEWER_SESSION_2} --expected-generation 2"
    )
    remedy = seat_not_bound_remedy(
        PROJECT, session_id=REVIEWER_SESSION_2, generation=2, prefix=CLI_PREFIX
    )
    assert row["status"] == "stale"
    assert row["reason"] == (
        f"seat_generation_stale: the active Reviewer seat is not the one "
        f"channel generation {CODEX_GENERATION + 1} was bound to (worker "
        f"generation 2, session {REVIEWER_SESSION_2}); {remedy}; "
        f"{HAND_LAUNCHED}; clear with `{command}`"
    )
    assert row["seat"]["status"] == "seat_generation_stale"
    assert row["seat"]["seat_matches_channel"] is False
    assert row["seat"]["clearing_command"] == command
    assert (row["seat"]["session_id"], row["seat"]["worker_generation"]) == (
        REVIEWER_SESSION_2,
        2,
    )
    assert command in human

    # The named command is the one that clears it.
    rotated = _seat(repo, "rotate", session=REVIEWER_SESSION_2, generation=2)
    assert rotated.exit_code == 0, rotated.output
    row, _, _ = _status(repo, flow)
    assert (row["status"], row["seat"]["status"]) == ("adopted", "adopted")
    assert row["seat"]["seat_matches_channel"] is True


def test_the_seat_words_and_remedies_are_the_ones_duo_check_prints(
    repo: tuple[Path, Path], flow: SeatShapedFlow
) -> None:
    """INFRA-397 correction, packet 2: one derivation, one vocabulary.

    ``roles status`` and ``duo-check`` answer "is this seat the one the
    ready channel was bound to?" from the SAME pair
    (``claude_merger_delivery.active_seat_ref`` +
    ``seat_not_ready_reason``), so the word this view prints is always
    the word ``probe_merger_seat`` reports for the same rows, and the
    remedy is the same text. Asserted for both not-ready states.
    """

    _on_the_seat(repo)
    generation = CODEX_GENERATION + 1

    # seat_generation_stale: re-registered (through the registry directly
    # -- INFRA-494 made the CLI self-heal this, see
    # ``_register_leaving_channel_stale``), never rotated.
    _register_leaving_channel_stale(flow, session=REVIEWER_SESSION_2, generation=1)
    row, _, _ = _status(repo, flow)
    probe = probe_merger_seat(flow.database, PROJECT, SEAT_CELL, generation)
    assert probe.ok is False
    assert row["seat"]["status"] == "seat_generation_stale"
    assert probe.detail.startswith("seat_generation_stale: ")
    remedy = seat_not_bound_remedy(
        PROJECT, session_id=REVIEWER_SESSION_2, generation=2
    )
    assert remedy in probe.detail
    # Same words; the view prefixes the launcher name onto the commands
    # so ``clearing_command`` is a line an agent can run as-is.
    assert (
        seat_not_bound_remedy(
            PROJECT, session_id=REVIEWER_SESSION_2, generation=2, prefix=CLI_PREFIX
        )
        in row["seat"]["detail"]
    )
    assert remedy == seat_not_bound_remedy(
        PROJECT, session_id=REVIEWER_SESSION_2, generation=2, prefix=""
    )

    # seat_unbound: no active binding at all.
    with flow.database.transaction() as connection:
        connection.execute(
            "UPDATE worker_bindings SET state = 'retired' WHERE cell_id = ?",
            (SEAT_CELL,),
        )
    row, _, _ = _status(repo, flow)
    probe = probe_merger_seat(flow.database, PROJECT, SEAT_CELL, generation)
    assert row["seat"]["status"] == "seat_unbound"
    assert probe.ok is False and probe.detail.startswith("seat_unbound: ")
    assert seat_not_bound_remedy(PROJECT) in probe.detail
    assert UNBOUND_REMEDY in row["seat"]["detail"]


def test_an_offered_packet_unfetched_past_the_constant_is_stale(
    repo: tuple[Path, Path], flow: SeatShapedFlow
) -> None:
    _on_the_seat(repo)
    event_id, packet_id = _offer(flow, age=SEAT_STALE_AFTER + timedelta(minutes=15))

    row, _, human = _status(repo, flow)

    assert row["status"] == "stale"
    assert row["reason"] == (
        f"stale: wake {event_id} (pending) was offered to session "
        f"{REVIEWER_SESSION} as packet {packet_id} over {STALE_MINUTES} minutes "
        "ago and is still unfetched, with no packet fetch from that session in "
        f"that time (no process was probed); {HAND_LAUNCHED}; {CONFIRM_FIRST}"
        f"clear with `{START_LANE}`"
    )
    seat = row["seat"]
    assert (seat["status"], seat["clearing_command"]) == ("stale", START_LANE)
    assert seat["clearing_precondition"].startswith("confirm no hand-launched")
    assert (seat["waiting_event_id"], seat["waiting_state"]) == (event_id, "pending")
    assert (seat["decided_event_id"], seat["waiting_event_id"]) == (event_id, event_id)
    assert seat["decided_age_seconds"] >= 45 * 60
    assert seat["last_sign_of_life_at"] is None
    assert "alive" not in json.dumps(row) and "dead" not in json.dumps(row)
    assert _seat_line(human).startswith("  seat: stale ")
    assert f" decided_age_seconds={seat['decided_age_seconds']} " in _seat_line(human)


def test_the_seat_taking_the_packet_clears_the_stale_word(
    repo: tuple[Path, Path], flow: SeatShapedFlow
) -> None:
    _on_the_seat(repo)
    _, packet_id = _offer(flow, age=SEAT_STALE_AFTER + timedelta(minutes=15))
    assert _status(repo, flow)[0]["seat"]["status"] == "stale"

    # The seat's own ``packet-fetch``: the offer is taken, and that fetch
    # is this session's sign of life.
    _fetch(flow, packet_id, age=timedelta(minutes=5))

    row, _, _ = _status(repo, flow)
    assert (row["status"], row["seat"]["status"]) == ("adopted", "adopted")
    assert 5 * 60 <= row["seat"]["last_sign_of_life_age_seconds"] < 6 * 60
    assert row["seat"]["decided_event_id"] is None
    assert row["seat"]["waiting_age_seconds"] >= 45 * 60


def test_work_offered_less_than_the_constant_is_still_adopted(
    repo: tuple[Path, Path], flow: SeatShapedFlow
) -> None:
    _on_the_seat(repo)
    event_id, _ = _offer(flow, age=timedelta(minutes=5))

    row, _, _ = _status(repo, flow)

    assert (row["status"], row["seat"]["status"]) == ("adopted", "adopted")
    assert row["seat"]["waiting_event_id"] == event_id
    assert row["seat"]["decided_event_id"] == event_id
    assert row["seat"]["decided_age_seconds"] < STALE_MINUTES * 60


def test_the_printed_requeue_command_clears_a_stalled_seat(
    repo: tuple[Path, Path], flow: SeatShapedFlow
) -> None:
    """INFRA-397 correction, packet 1: the round trip the candidate
    never ran.

    A stalled wake's dispatch receipt survives every requeue path, and
    the candidate aged its decision from ``COALESCE(dispatched_at,
    updated_at)`` over a state list that included ``pending`` -- so the
    printed ``--requeue-stalled`` moved the row to ``pending`` and left
    the seat reading ``stale`` off the SUPERSEDED receipt, escalating to
    ``start-lane`` against a healthy seat. The decision is now the
    row's own last movement, which is exactly the column the requeue
    writes.
    """

    _on_the_seat(repo)
    old = SEAT_STALE_AFTER + timedelta(hours=2, minutes=30)
    event_id, packet_id = _offer(flow, age=old)
    _fetch(flow, packet_id, age=old)
    _admit(flow, age=old)
    assert _wake(flow.database, event_id)["state"] == "delivered"
    _stall(flow, event_id)

    row, _, _ = _status(repo, flow)
    seat = row["seat"]
    assert (row["status"], seat["status"]) == ("stale", "stale")
    assert seat["waiting_state"] == "stalled"
    assert seat["decided_event_id"] == event_id
    assert seat["decided_age_seconds"] > STALE_MINUTES * 60
    assert seat["detail"].startswith(
        f"wake {event_id} has been stalled for over {STALE_MINUTES} minutes"
    )
    command = seat["clearing_command"]
    assert command == (
        f"{CLI_PREFIX}wake-deliver-administrative --project {PROJECT} "
        f"--event {event_id} --candidate {SHA_A} --requeue-stalled "
        '--reason "<why>"'
    )

    # Run the PRINTED command, exactly as printed.
    before = _wake(flow.database, event_id)
    requeued = _cli(repo, *shlex.split(command)[1:])
    assert requeued.exit_code == 0, requeued.output
    assert "is requeued" in requeued.stdout
    after = _wake(flow.database, event_id)
    assert after["state"] == "pending"
    # The receipt the candidate decided on is untouched: only the row's
    # own ``updated_at`` moved. Nothing else could have cleared this.
    assert after["dispatched_at"] == before["dispatched_at"]
    assert after["dispatch_key"] == before["dispatch_key"]
    assert after["updated_at"] != before["updated_at"]

    row, _, _ = _status(repo, flow)
    assert (row["status"], row["seat"]["status"]) == ("adopted", "adopted")
    assert row["seat"]["clearing_command"] is None
    assert row["seat"]["decided_event_id"] is None
    assert row["seat"]["waiting_age_seconds"] < STALE_MINUTES * 60


def test_a_redispatch_under_the_same_key_is_aged_from_its_current_packet(
    repo: tuple[Path, Path], flow: SeatShapedFlow
) -> None:
    """INFRA-397 correction, packet 1: ``record_wake_dispatch`` REUSES a
    stored ``dispatched_at`` when the redispatch carries the same
    dispatch key, and the seat port dedups on that key -- so the offer
    that is really out is the ORIGINAL packet, and its ``created_at`` is
    the only honest age. A later redispatch must not look like fresh
    work, and must not reset the age either.
    """

    _on_the_seat(repo)
    event_id, packet_id = _offer(flow, age=SEAT_STALE_AFTER + timedelta(minutes=15))
    first = _wake(flow.database, event_id)

    # The ordinary next delivery pass, now: same body, same digest, same
    # dispatch key -- a no-op on both rows.
    _clock(flow, timedelta(0))
    asyncio.run(_tick(flow))

    again = _wake(flow.database, event_id)
    assert (again["state"], again["dispatch_key"]) == ("pending", first["dispatch_key"])
    assert again["dispatched_at"] == first["dispatched_at"]
    packets = flow.database.execute(
        "SELECT packet_id, state, created_at FROM seat_packets"
    ).fetchall()
    assert [(str(p["packet_id"]), str(p["state"])) for p in packets] == [
        (packet_id, "published")
    ]

    row, _, _ = _status(repo, flow)
    seat = row["seat"]
    assert (row["status"], seat["status"]) == ("stale", "stale")
    assert seat["decided_event_id"] == event_id
    # The packet's own age, not "just redispatched" and not reset.
    created = datetime.fromisoformat(str(packets[0]["created_at"]))
    expected = int((datetime.now(UTC) - created).total_seconds())
    assert abs(seat["decided_age_seconds"] - expected) <= 5
    assert seat["decided_age_seconds"] >= 45 * 60
    assert f"as packet {packet_id} " in seat["detail"]


def test_a_review_in_progress_longer_than_the_constant_is_still_adopted(
    repo: tuple[Path, Path], flow: SeatShapedFlow
) -> None:
    # The seat driver dispatches ONE wake at a time, and a review fetches
    # its packet once, at the start: a `delivered` wake IS the review in
    # progress, so its age alone is never evidence of a stopped seat.
    _on_the_seat(repo)
    age = SEAT_STALE_AFTER + timedelta(minutes=15)
    event_id, packet_id = _offer(flow, age=age)
    _fetch(flow, packet_id, age=age)
    _admit(flow, age=age)
    assert _wake(flow.database, event_id)["state"] == "delivered"

    row, _, _ = _status(repo, flow)

    assert (row["status"], row["reason"]) == ("adopted", "identity matches")
    seat = row["seat"]
    assert (seat["status"], seat["clearing_command"]) == ("adopted", None)
    assert (seat["waiting_event_id"], seat["waiting_state"]) == (
        event_id,
        "delivered",
    )
    assert 45 * 60 <= seat["waiting_age_seconds"] < 46 * 60
    assert 45 * 60 <= seat["last_sign_of_life_age_seconds"] < 46 * 60
    # The displayed wake is NOT the decided one: a review in progress
    # decides nothing, whatever its age.
    assert (seat["decided_event_id"], seat["decided_age_seconds"]) == (None, None)


def test_an_admitted_unsettled_wake_is_listed_and_changes_no_status(
    repo: tuple[Path, Path],
    flow: SeatShapedFlow,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    # A genuinely ``admitted`` wake, reached the only way production
    # reaches one (see ``_admit_through_production``).
    event_id = _admit_through_production(repo, flow, monkeypatch, tmp_path)

    row, _, human = _status(repo, flow)

    assert (row["status"], row["seat"]["status"]) == ("adopted", "adopted")
    assert row["seat"]["admitted_unsettled_event_ids"] == [event_id]
    assert row["seat"]["decided_event_id"] is None
    assert _seat_line(human).endswith(f" admitted_unsettled={event_id}")


def test_a_managed_stale_seat_names_the_bare_start_lane_command(
    repo: tuple[Path, Path], flow: SeatShapedFlow
) -> None:
    _on_the_seat(repo)
    seed_managed_launch(
        flow.database,
        cell_id=SEAT_CELL,
        session_id=REVIEWER_SESSION,
        profile_alias=REVIEWER_PROFILE,
    )
    event_id, packet_id = _offer(flow, age=SEAT_STALE_AFTER + timedelta(minutes=15))

    row, _, _ = _status(repo, flow)

    assert row["reason"] == (
        f"stale: wake {event_id} (pending) was offered to session "
        f"{REVIEWER_SESSION} as packet {packet_id} over {STALE_MINUTES} minutes "
        "ago and is still unfetched, with no packet fetch from that session in "
        "that time (no process was probed); if start-lane reports seat_alive, "
        f"nothing needs clearing; clear with `{START_LANE}`"
    )
    assert row["seat"]["managed"] is True
    assert row["seat"]["clearing_command"] == START_LANE
    assert "hand-launched" not in json.dumps(row)
