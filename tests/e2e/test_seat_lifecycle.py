"""INFRA-580 scenario (b): the seat lifecycle.

One project's two managed seats, the development lead and the Reviewer,
driven the way an operator drives them:

    start-lane --lane development      (the gate refuses the FIRST channel
      -> operator presses Enter          dialog; the operator's one manual
                                         trust event pins the anchor)
    reviewer-seat register/bind        (the first Reviewer bind is a
      -> start-lane --lane review        hand-registered, since-stopped
                                         session; start-lane adopts it and
                                         the gate carries the project's
                                         anchor onto it, no Enter needed)
    request-rotation -> lead pushes -> submit-handoff
    runtime-activate generation B      (a deploy)
    rotate-lead                        -> complete
    restore-channel on both seats      (after a cmux crash / hand --resume)
    a hung replacement                 -> rotate-lead relaunches it once
                                          its bounded windows elapse, or
                                          rotate-lead --abandon

Every step is a real ``hermes-orchestrator`` invocation through
:meth:`E2EHarness.run_cli`. The seat-side external boundaries (cmux, the
``claude`` processes and their harness-control sidecars) are faked in
``tests/e2e/seat_boundary.py``; the channel launcher, the trust gate, the
hub's registration decision and every store underneath are production
code.

The 26 Sep breakages this guards: rotation after a runtime-generation
change refusing ``channel_trust.refused`` ``canonical_path``; a stuck
rotation with no abandon; the replacement launching on a stale model;
restore-channel refusing Reviewer seats. INFRA-579 fixed the rotation
ones; the defect still open on this code is a strict xfail naming it.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from tests.e2e.harness import PROJECT, CliRun, E2EHarness
from tests.e2e.seat_boundary import (
    MODEL_AFTER,
    MODEL_BEFORE,
    PROFILE_ALIASES,
    SeatHost,
    install_seat_host,
    record_capacity_evidence,
)

ISSUE = "ENG-7"
GENERATION_A = "a1" * 20
GENERATION_B = "b2" * 20
REVIEWER_CELL = f"reviewer-seat:{PROJECT}"
#: The standing rule generation B's deploy adds to the lead prompt.
NEW_LEAD_RULE = "A new standing rule."
#: The operator's hand-launched Reviewer, registered and bound once and
#: then stopped -- the documented adoption procedure for the review lane.
HAND_REVIEWER = "7a0c0de0-0000-4000-8000-000000000001"
HAND_REVIEWER_PROFILE = "max-c"

#: The defect behind the restore xfail, as reproduced below.
RECEIPT_DEDUP_DEFECT = (
    "INFRA-660: ChannelTrustGate records its completion receipt under the default "
    "control-operation dedup key channel.auto_confirmed:<session>. A "
    "seat whose first auto-confirmation receipt is still published (it "
    "has not ended a turn since, so no Stop settled it) gets None from "
    "ControlOperations.record on the second confirmation, and the gate "
    "reports confirm_outcome_ambiguous after pressing Enter: "
    "restore-channel returns trust_watch_outcome=refused and leaves a "
    "live channel.confirm_ambiguous for the operator"
)


class ReceiptDedupDefect(Exception):
    """Raised only at the defect: the gate's confirmation of a restored
    seat ends ``confirm_outcome_ambiguous``. The xfail expects exactly
    this, so a setup failure or any other outcome fails the test."""


@pytest.fixture
def seat_factory(
    e2e_factory: Callable[[str], E2EHarness], monkeypatch: pytest.MonkeyPatch
) -> Callable[[str], tuple[E2EHarness, SeatHost]]:
    def build(name: str = "run") -> tuple[E2EHarness, SeatHost]:
        e2e = e2e_factory(name)
        host = install_seat_host(
            monkeypatch,
            root=e2e.root,
            repo_root=e2e.repo_root,
            state_dir=e2e.state_dir,
            project=PROJECT,
        )
        host.activate_generation(GENERATION_A)
        e2e.mark("activate-runtime", detail="runtime-activate generation A")
        record_capacity_evidence(e2e.database_path, PROFILE_ALIASES)
        e2e.mark("capacity-probe", detail="provider-probe: every profile available")
        return e2e, host

    return build


@dataclass(frozen=True)
class Seats:
    cell: str
    lead: str
    lead_profile: str
    reviewer: str
    reviewer_profile: str


# -- reads ------------------------------------------------------------------


def control_ops(e2e: E2EHarness, kind: str) -> list[dict[str, Any]]:
    return [
        json.loads(row["result_json"] or "{}")
        for row in e2e.query(
            "SELECT result_json FROM control_operations WHERE kind = ? ORDER BY rowid",
            (kind,),
        )
    ]


def first_failures(e2e: E2EHarness) -> list[str | None]:
    return [
        op.get("first_failure") for op in control_ops(e2e, "channel.approval_required")
    ]


def event_types(e2e: E2EHarness, prefix: str) -> list[str]:
    return [
        row["event_type"]
        for row in e2e.query(
            "SELECT event_type FROM events WHERE event_type LIKE ? ORDER BY rowid",
            (f"{prefix}%",),
        )
    ]


def active_registration(e2e: E2EHarness, session: str) -> dict[str, Any] | None:
    rows = e2e.query(
        "SELECT cell_id, peer_pid FROM channel_registrations "
        "WHERE session_id = ? AND state = 'active'",
        (session,),
    )
    assert len(rows) <= 1, rows
    return rows[0] if rows else None


def active_anchor(e2e: E2EHarness, cell: str) -> dict[str, Any]:
    [anchor] = e2e.query(
        "SELECT session_id, canonical_entry_path FROM channel_trust_anchors "
        "WHERE cell_id = ? AND state = 'active'",
        (cell,),
    )
    return anchor


def flag(command: str, name: str) -> str:
    tokens = command.split()
    return tokens[tokens.index(name) + 1]


# -- the lifecycle ------------------------------------------------------------


def seat_both_lanes(e2e: E2EHarness, host: SeatHost) -> Seats:
    added = e2e.run_cli(
        "queue-add", ISSUE, "--project", PROJECT, "--priority", "2",
        "--operator-instruction", "chat-7", "--json",
    )  # fmt: skip
    assert added.exit_code == 0, added.output

    # -- the development lane: a fresh seat, and the first-dialog refusal --
    started = e2e.run_cli(
        "start-lane", "--project", PROJECT, "--lane", "development",
        "--issue", ISSUE, "--json",
    )  # fmt: skip
    assert started.exit_code == 0, started.output
    assert started.json["status"] == "seated", started.json
    cell = e2e.alias(started.json["cell_id"], "<cell>")
    lead = e2e.alias(started.json["session_id"], "<lead-session>")
    lead_profile = started.json["profile_alias"]
    [launch] = host.cmux.launches
    assert launch["session_id"] == lead
    assert flag(launch["command"], "--model") == MODEL_BEFORE
    assert "--mcp-config" in launch["command"]
    # No anchor exists yet, so the code-owned gate refuses to press Enter
    # on the very first dialog: that one trust event is the operator's.
    assert first_failures(e2e) == ["anchor_present"]
    assert event_types(e2e, "channel_trust.") == ["channel_trust.refused"]
    assert active_registration(e2e, lead) is None

    host.fleet.operator_presses_enter(lead)
    e2e.mark("operator-trusts-lead-dialog", detail="manual Enter; sidecar registers")
    registration = active_registration(e2e, lead)
    assert registration is not None and registration["cell_id"] == cell
    anchor = active_anchor(e2e, cell)
    assert anchor["session_id"] == lead
    assert f"/runtimes/{GENERATION_A}/" in anchor["canonical_entry_path"]

    # -- the review lane: the first bind, then adoption under management --
    registered = e2e.run_cli(
        "reviewer-seat", "register", "--project", PROJECT,
        "--session", HAND_REVIEWER, "--profile", HAND_REVIEWER_PROFILE, "--json",
    )  # fmt: skip
    assert registered.exit_code == 0, registered.output
    assert (registered.json["cell_id"], registered.json["generation"]) == (
        REVIEWER_CELL,
        1,
    )
    bound = e2e.run_cli(
        "reviewer-seat", "bind", "--project", PROJECT,
        "--session", HAND_REVIEWER, "--expected-generation", "1", "--json",
    )  # fmt: skip
    assert bound.exit_code == 0, bound.output
    assert bound.json["state"] == "ready"

    review = e2e.run_cli(
        "start-lane", "--project", PROJECT, "--lane", "review", "--json"
    )
    assert review.exit_code == 0, review.output
    assert review.json["status"] == "relaunched", review.json
    reviewer = e2e.alias(review.json["session"], "<reviewer-session>")
    reviewer_profile = review.json["profile"]
    assert reviewer_profile != lead_profile
    assert host.cmux.launches[-1]["session_id"] == reviewer
    assert host.fleet.one(reviewer).env.get("HARNESS_LANE_ROLE") == "review"
    # The project's anchor is carried onto the adopted Reviewer, so the
    # gate (not the operator) accepts its dialog.
    assert host.fleet.one(reviewer).confirmed_by == "trust_gate"
    assert first_failures(e2e) == ["anchor_present"]
    registration = active_registration(e2e, reviewer)
    assert registration is not None and registration["cell_id"] == REVIEWER_CELL

    # start-lane is idempotent over a live, channel-named Reviewer.
    launches = len(host.cmux.launches)
    again = e2e.run_cli(
        "start-lane", "--project", PROJECT, "--lane", "review", "--json"
    )
    assert again.exit_code == 0, again.output
    assert (again.json["status"], again.json["session"]) == ("seat_alive", reviewer)
    assert len(host.cmux.launches) == launches

    return Seats(cell, lead, lead_profile, reviewer, reviewer_profile)


def hand_off(e2e: E2EHarness, seats: Seats) -> None:
    requested = e2e.run_cli(
        "request-rotation", "--cell", seats.cell, "--kind", "account",
        "--session", seats.lead, "--json",
    )  # fmt: skip
    assert requested.exit_code == 0, requested.output
    assert requested.json["filed"] is True

    [lease] = e2e.query("SELECT path FROM worktree_leases WHERE state = 'active'")
    e2e.lead_commit_and_push(Path(lease["path"]), "lane.py", "value = 1\n")

    handed = e2e.run_cli(
        "submit-handoff", "--cell", seats.cell, "--decision", "keep lane.py",
        "--next-action", f"finish {ISSUE}", "--json",
    )  # fmt: skip
    assert handed.exit_code == 0, handed.output
    assert handed.json["state"] == "submitted"
    e2e.alias(handed.json["handoff_id"], "<handoff>")


def deploy_generation_b(
    e2e: E2EHarness, host: SeatHost, *, new_lead_package: bool
) -> None:
    """``runtime-activate`` generation B. With ``new_lead_package`` the
    deploy also changes what the lead's role package is built from --
    the lead prompt text and the implementer model -- as the 26 Sep
    deploy did; without it the package content is byte-identical."""

    generation = host.activate_generation(GENERATION_B)
    detail = "runtime-activate generation B"
    if new_lead_package:
        prompt = generation / "prompts" / "claude-lead.md"
        prompt.write_text(
            prompt.read_text(encoding="utf-8") + f"\n{NEW_LEAD_RULE}\n",
            encoding="utf-8",
        )
        host.set_model(MODEL_AFTER)
        detail += " with a new lead prompt and implementer model"
    e2e.mark("deploy-generation-b", detail=detail)


def rotate(e2e: E2EHarness, seats: Seats) -> CliRun:
    rotated = e2e.run_cli("rotate-lead", "--cell", seats.cell, "--json")
    assert rotated.exit_code == 0, rotated.output
    if rotated.json.get("replacement_session"):
        e2e.alias(rotated.json["replacement_session"], "<replacement-session>")
    return rotated


def assert_rotation_complete(e2e: E2EHarness, seats: Seats, rotated: CliRun) -> None:
    assert (rotated.json["ok"], rotated.json["phase"], rotated.json["pending"]) == (
        True,
        "complete",
        False,
    ), rotated.json
    replacement = rotated.json["replacement_session"]
    assert replacement != seats.lead
    assert rotated.json["profile"] not in (seats.lead_profile, seats.reviewer_profile)
    assert rotated.json["successor_acknowledged"] is True
    [cell] = e2e.query(
        "SELECT session_id, profile_alias, state FROM project_cells WHERE cell_id = ?",
        (seats.cell,),
    )
    assert cell == {
        "session_id": replacement,
        "profile_alias": rotated.json["profile"],
        "state": "active",
    }
    handoff = e2e.scalar(
        "SELECT state FROM handoffs WHERE handoff_id = ?", (rotated.json["handoff_id"],)
    )
    assert handoff == "acknowledged"
    # The anchor followed the seat onto the replacement and generation B,
    # and the gate never refused again after the operator's first Enter.
    anchor = active_anchor(e2e, seats.cell)
    assert anchor["session_id"] == replacement
    assert f"/runtimes/{GENERATION_B}/" in anchor["canonical_entry_path"]
    assert active_registration(e2e, replacement) is not None
    assert "channel.rebind_refused" not in [
        row["kind"] for row in e2e.query("SELECT kind FROM control_operations")
    ]
    assert first_failures(e2e) == ["anchor_present"]
    # The Reviewer was never touched by the lead's rotation.
    assert active_registration(e2e, seats.reviewer) is not None


# -- tests --------------------------------------------------------------------


def drive_rotation_across_generation(e2e: E2EHarness, host: SeatHost) -> None:
    seats = seat_both_lanes(e2e, host)
    hand_off(e2e, seats)
    deploy_generation_b(e2e, host, new_lead_package=False)
    assert_rotation_complete(e2e, seats, rotate(e2e, seats))


def test_seat_lifecycle_rotates_across_a_generation_change(
    seat_factory: Callable[[str], tuple[E2EHarness, SeatHost]],
) -> None:
    e2e, host = seat_factory("run")
    drive_rotation_across_generation(e2e, host)

    path = e2e.write_artifact("seat-lifecycle")
    written = json.loads(path.read_text(encoding="utf-8"))
    assert [(entry["step"], entry["kind"]) for entry in written["steps"]] == [
        ("activate-runtime", "arrange"),
        ("capacity-probe", "arrange"),
        ("queue-add", "cli"),
        ("start-lane", "cli"),
        ("operator-trusts-lead-dialog", "arrange"),
        ("reviewer-seat", "cli"),
        ("reviewer-seat", "cli"),
        ("start-lane", "cli"),
        ("start-lane", "cli"),
        ("request-rotation", "cli"),
        ("lead-work", "arrange"),
        ("submit-handoff", "cli"),
        ("deploy-generation-b", "arrange"),
        ("rotate-lead", "cli"),
    ]
    assert all(
        entry["exit_code"] == 0 and entry["refusal_code"] is None
        for entry in written["steps"]
        if entry["kind"] == "cli"
    )


def test_seat_lifecycle_artifact_is_deterministic(
    seat_factory: Callable[[str], tuple[E2EHarness, SeatHost]],
) -> None:
    first, first_host = seat_factory("first")
    drive_rotation_across_generation(first, first_host)
    first_path = first.write_artifact("seat-lifecycle")

    second, second_host = seat_factory("second")
    drive_rotation_across_generation(second, second_host)
    second_path = second.write_artifact("seat-lifecycle")

    assert first.artifact()["digest"] == second.artifact()["digest"]
    assert first_path.read_bytes() == second_path.read_bytes()


def reviewer_ends_a_turn(e2e: E2EHarness, seats: Seats) -> None:
    """The Reviewer's Stop hook (``intake-poll``, its payload on stdin as
    Claude Code sends it) settles the seat's maintenance receipts."""

    stopped = e2e.run_cli(
        "intake-poll",
        stdin=json.dumps({"session_id": seats.reviewer, "hook_event_name": "Stop"}),
        step="reviewer-stop",
    )
    assert stopped.exit_code == 0, stopped.output
    assert sorted(
        row["kind"] for _before, row in stopped.diff.updated("control_operations")
    ) == ["channel.auto_confirmed", "channel.confirm_claimed"]


def restore_both_seats(
    seat_factory: Callable[[str], tuple[E2EHarness, SeatHost]],
    *,
    reviewer_stopped: bool,
) -> None:
    e2e, host = seat_factory("run")
    seats = seat_both_lanes(e2e, host)
    if reviewer_stopped:
        reviewer_ends_a_turn(e2e, seats)
    deploy_generation_b(e2e, host, new_lead_package=True)

    for session, cell in ((seats.reviewer, REVIEWER_CELL), (seats.lead, seats.cell)):
        host.fleet.hand_resume(session)
        e2e.mark("cmux-crash", detail="the seat resumed by hand, without its channel")
        assert active_registration(e2e, session) is None
        restored = e2e.run_cli(
            "restore-channel", "--project", PROJECT, "--session", session,
            "--wait-seconds", "3", "--json",
        )  # fmt: skip
        assert restored.exit_code == 0, restored.output
        assert restored.json["cell_id"] == cell
        assert restored.json["verified"] is True
        assert restored.json["sidecar_unique"] is True
        outcome = (
            restored.json["trust_watch_outcome"],
            restored.json["trust_first_failure"],
        )
        if outcome == ("refused", "confirm_outcome_ambiguous"):
            raise ReceiptDedupDefect(restored.output)
        assert (
            restored.json["trust_watch_outcome"],
            restored.json["trust_first_failure"],
        ) == ("confirmed", None)
        registration = active_registration(e2e, session)
        assert registration is not None
        assert registration["peer_pid"] == restored.json["verified_peer_pid"]
        # The SAME session was respawned in its own surface, and the gate
        # (not the operator) accepted its dialog.
        seat = host.fleet.one(session)
        assert host.cmux.respawns[-1][0] == seat.ref
        assert seat.confirmed_by == "trust_gate"

    assert first_failures(e2e) == ["anchor_present"]
    # The Reviewer's adoption, then one per restored seat.
    assert len(control_ops(e2e, "channel.auto_confirmed")) == 3


def test_restore_channel_restores_both_seats_after_a_deploy(
    seat_factory: Callable[[str], tuple[E2EHarness, SeatHost]],
) -> None:
    """26 Sep: restore-channel refused Reviewer seats. After a cmux crash
    (each seat back as a plain ``claude --resume``, sidecar gone) and a
    deploy that changed the lead's package, the one command gives BOTH
    seats their channel back, the gate confirming by itself."""

    restore_both_seats(seat_factory, reviewer_stopped=True)


@pytest.mark.xfail(strict=True, reason=RECEIPT_DEDUP_DEFECT, raises=ReceiptDedupDefect)
def test_restore_channel_before_the_reviewers_first_stop(
    seat_factory: Callable[[str], tuple[E2EHarness, SeatHost]],
) -> None:
    """cmux crashes before the freshly adopted Reviewer ever ended a turn."""

    restore_both_seats(seat_factory, reviewer_stopped=False)


def test_rotation_replacement_launches_on_the_current_model(
    seat_factory: Callable[[str], tuple[E2EHarness, SeatHost]],
) -> None:
    """26 Sep: the replacement launched on a stale model. The deploy
    changes the implementer model; rotate-lead's replacement launch
    carries the NEW model and a package built from generation B,
    whatever the rotation's outcome after the launch."""

    e2e, host = seat_factory("run")
    seats = seat_both_lanes(e2e, host)
    hand_off(e2e, seats)
    deploy_generation_b(e2e, host, new_lead_package=True)
    launches = len(host.cmux.launches)
    rotated = rotate(e2e, seats)

    [launch] = host.cmux.launches[launches:]
    assert launch["session_id"] == rotated.json["replacement_session"]
    assert flag(launch["command"], "--model") == MODEL_AFTER
    assert host.fleet.one(launch["session_id"]).model == MODEL_AFTER
    before = flag(host.cmux.launches[0]["command"], "--append-system-prompt-file")
    after = flag(launch["command"], "--append-system-prompt-file")
    assert after != before
    # The path is content-addressed and the model changed too, so a new
    # path alone proves nothing: the replacement's instructions must be
    # generation B's lead prompt, carrying the rule the deploy added.
    replacement_text = Path(after).read_text(encoding="utf-8")
    assert NEW_LEAD_RULE in replacement_text
    assert NEW_LEAD_RULE not in Path(before).read_text(encoding="utf-8")


def test_rotation_after_a_deploy_that_changes_the_lead_package_completes(
    seat_factory: Callable[[str], tuple[E2EHarness, SeatHost]],
) -> None:
    """26 Sep: a deploy that changed the lead's package (prompt text and
    model) left the rotation refused ``canonical_path``. The anchor now
    follows the seat onto generation B and the new package."""

    e2e, host = seat_factory("run")
    seats = seat_both_lanes(e2e, host)
    hand_off(e2e, seats)
    deploy_generation_b(e2e, host, new_lead_package=True)
    assert_rotation_complete(e2e, seats, rotate(e2e, seats))


def stuck_rotation(
    seat_factory: Callable[[str], tuple[E2EHarness, SeatHost]],
) -> tuple[E2EHarness, SeatHost, Seats, CliRun]:
    """A rotation stuck because its replacement Claude hung before
    rendering anything: no dialog for the gate, no sidecar, so the
    rotation stays pending at channel_registration. Asserted here, so
    the recovery tests below can only fail at their recovery step."""

    e2e, host = seat_factory("run")
    seats = seat_both_lanes(e2e, host)
    hand_off(e2e, seats)
    deploy_generation_b(e2e, host, new_lead_package=True)
    host.fleet.hang_next_launches = 1
    rotated = rotate(e2e, seats)
    assert (rotated.json["ok"], rotated.json["pending"], rotated.json["phase"]) == (
        False,
        True,
        "channel_registration",
    ), rotated.json
    hung = rotated.json["replacement_session"]
    assert host.fleet.one(hung).hung
    assert active_registration(e2e, hung) is None
    # The incumbent still holds the cell.
    [cell] = e2e.query(
        "SELECT session_id FROM project_cells WHERE cell_id = ?", (seats.cell,)
    )
    assert cell["session_id"] == seats.lead
    return e2e, host, seats, rotated


def test_stuck_rotation_relaunches_a_replacement_that_never_came_up(
    seat_factory: Callable[[str], tuple[E2EHarness, SeatHost]],
) -> None:
    """INFRA-579 bounded relaunch: once the hung replacement's pending
    windows are spent, the next rotate-lead retires it, launches a fresh
    replacement and completes the SAME rotation."""

    e2e, host, seats, rotated = stuck_rotation(seat_factory)
    hung = rotated.json["replacement_session"]
    launches = len(host.cmux.launches)
    again = rotate(e2e, seats)
    assert (again.json["pending"], again.json["replacement_session"]) == (True, hung)
    assert len(host.cmux.launches) == launches

    relaunched = rotate(e2e, seats)
    assert "lead_rotation.replacement_abandoned" in relaunched.diff.event_types()
    [launch] = host.cmux.launches[launches:]
    assert launch["session_id"] == relaunched.json["replacement_session"] != hung
    assert flag(launch["command"], "--model") == MODEL_AFTER
    assert not host.fleet.of(hung)
    assert_rotation_complete(e2e, seats, relaunched)


def test_stuck_rotation_can_be_abandoned(
    seat_factory: Callable[[str], tuple[E2EHarness, SeatHost]],
) -> None:
    e2e, host, seats, rotated = stuck_rotation(seat_factory)
    hung = rotated.json["replacement_session"]
    abandoned = e2e.run_cli("rotate-lead", "--cell", seats.cell, "--abandon", "--json")
    assert abandoned.exit_code == 0, abandoned.output
    assert "lead_rotation.abandoned" in abandoned.diff.event_types()
    [cell] = e2e.query(
        "SELECT session_id FROM project_cells WHERE cell_id = ?", (seats.cell,)
    )
    assert cell["session_id"] == seats.lead
    assert active_registration(e2e, seats.lead) is not None
    assert not host.fleet.of(hung)
    # Idempotent: a second abandon finds nothing open and writes nothing.
    again = e2e.run_cli("rotate-lead", "--cell", seats.cell, "--abandon", "--json")
    assert again.exit_code == 0, again.output
    assert again.diff.empty
