"""INFRA-580 scenario (d): system wind-down, clean, system-resume, fresh seats.

Built on the seat host of scenario (b) (``seat_factory``): a real
``start-lane`` seats a live lead through the fake cmux, and every step
after it is a real ``hermes-orchestrator`` invocation:

    queue-add ENG-9 -> start-lane (a live lead seat on a worktree)
    -> target-issue-ack (the lead takes its assignment)
    system-wind-down          -> winding_down: the lead's worktree has no
                                 checkpoint safety yet
    the lead's Stop hook      -> checkpoint safe; the system settles off
    system-wind-down          -> off, nothing remaining (idempotent)
    the host shuts down       -> the seat's cmux workspace closes
    start-lane (while off)    -> retires the dead seat, launches nothing
    system-status, queue-add ENG-10 while off
    system-resume             -> on
    start-lane --issue ENG-10 -> a FRESH session through the fake cmux

Wind-down itself never retires a seat or a worktree (``system_winddown``:
off is resumable; leases, claims and assignments are preserved). It
brings the live seat to a safe checkpoint; the seat is retired once it
is gone, and the worktree lease survives, checkpoint-safe, for
resumption.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from typing import Any

from tests.e2e.harness import PROJECT, E2EHarness
from tests.e2e.seat_boundary import SeatHost
from tests.e2e.test_seat_lifecycle import (  # noqa: F401 -- seat_factory is a fixture
    event_types,
    seat_factory,
)

ISSUE = "ENG-9"
FOLLOW_UP_ISSUE = "ENG-10"


def cell_row(e2e: E2EHarness, cell: str) -> dict[str, Any]:
    [row] = e2e.query(
        "SELECT session_id, state FROM project_cells WHERE cell_id = ?", (cell,)
    )
    return row


def drive_wind_down_resume(e2e: E2EHarness, host: SeatHost) -> dict[str, Any]:
    """Drive scenario (d), asserting every step; return key identities."""

    # 1. A live lead seat, seated by start-lane, holding a worktree.
    added = e2e.run_cli(
        "queue-add", ISSUE, "--project", PROJECT, "--priority", "2",
        "--operator-instruction", "chat-9", "--json",
    )  # fmt: skip
    assert added.exit_code == 0, added.output
    started = e2e.run_cli(
        "start-lane", "--project", PROJECT, "--lane", "development",
        "--issue", ISSUE, "--json",
    )  # fmt: skip
    assert started.exit_code == 0, started.output
    assert started.json["status"] == "seated", started.json
    cell = e2e.alias(started.json["cell_id"], "<cell>")
    lead = e2e.alias(started.json["session_id"], "<lead-session>")
    [launch] = host.cmux.launches
    assert launch["session_id"] == lead
    host.fleet.operator_presses_enter(lead)
    e2e.mark("operator-trusts-lead-dialog", detail="manual Enter; sidecar registers")
    [assignment] = e2e.query("SELECT assignment_id FROM lead_assignments")
    acked = e2e.run_cli(
        "target-issue-ack", e2e.alias(assignment["assignment_id"], "<assignment>"),
        "--session", lead, "--json",
    )  # fmt: skip
    assert acked.exit_code == 0, acked.output
    assert acked.json["activated"] is True
    [lease] = e2e.query(
        "SELECT lease_id, state FROM worktree_leases WHERE issue_id = ?", (ISSUE,)
    )
    assert lease["state"] == "active"
    e2e.alias(lease["lease_id"], "<lease>")

    # 2. system-wind-down: the live seat's worktree has no checkpoint
    #    safety, so the pass stops at winding_down and names that lease.
    winding = e2e.run_cli(
        "system-wind-down", "--reason", "maintenance window", "--json",
    )  # fmt: skip
    assert winding.exit_code == 0, winding.output
    assert (winding.json["intent"], winding.json["phase"]) == ("off", "winding_down")
    assert winding.json["execution_allowed"] is False
    assert [(item["kind"], item["identity"]) for item in winding.json["remaining"]] == [
        ("worktree", lease["lease_id"])
    ]
    assert winding.json["receipt"]["checkpoint_needed_for"] == [lease["lease_id"]]
    assert winding.diff.event_types() == ["system.wind_down_requested"]
    assert cell_row(e2e, cell) == {"session_id": lead, "state": "active"}

    # 3. The lead ends its turn: its Stop hook records checkpoint safety
    #    for the exact cell/session, and the system settles safely off.
    stopped = e2e.run_cli(
        "intake-poll",
        stdin=json.dumps({"session_id": lead, "hook_event_name": "Stop"}),
        step="lead-stop",
    )
    assert stopped.exit_code == 0, stopped.output
    assert "checkpoint_safety.safe" in stopped.diff.event_types()
    assert "system.safely_off" in stopped.diff.event_types()
    [safety] = e2e.query(
        "SELECT session_id, state FROM checkpoint_safety WHERE cell_id = ?", (cell,)
    )
    assert safety == {"session_id": lead, "state": "safe"}

    # 4. A second wind-down pass is idempotent: off, nothing remaining.
    off = e2e.run_cli("system-wind-down", "--reason", "maintenance window", "--json")
    assert off.exit_code == 0, off.output
    assert (off.json["phase"], off.json["remaining"]) == ("off", [])
    assert "system.safely_off" not in off.diff.event_types()

    # 5. The host shuts down: the seat's cmux workspace closes with it.
    seat = host.fleet.one(lead)
    asyncio.run(host.cmux.close_workspace(seat.ref.workspace_uuid))
    e2e.mark("host-shutdown", detail="the lead's cmux workspace closes")
    assert not host.fleet.of(lead)

    # 6. start-lane while off: the dead seat is retired (a retirement is
    #    safely-off progress, never gated), and nothing is launched.
    launches = len(host.cmux.launches)
    retired = e2e.run_cli(
        "start-lane", "--project", PROJECT, "--lane", "development", "--json",
        step="start-lane-while-off",
    )  # fmt: skip
    assert retired.exit_code == 1, retired.output
    record, outcome = [json.loads(line) for line in retired.stdout.splitlines()]
    assert (record["status"], record["session_id"]) == ("dead_worker_retired", lead)
    assert outcome == {"error": "no live cell in this lane and no --issue to start one"}
    assert cell_row(e2e, cell) == {"session_id": lead, "state": "failed"}
    assert {"project_cell.dead_worker_retired", "cmux_binding.closed"} <= set(
        retired.diff.event_types()
    )
    assert "project_cell.dead_worker_retired" in event_types(e2e, "project_cell.")
    assert len(host.cmux.launches) == launches
    # Off is resumable: the worktree lease survives, checkpoint-safe.
    assert (
        e2e.scalar(
            "SELECT state FROM worktree_leases WHERE lease_id = ?", (lease["lease_id"],)
        )
        == "active"
    )

    # 7. system-status: a side-effect-free read; nothing remains.
    status = e2e.run_cli("system-status", "--json")
    assert status.exit_code == 0, status.output
    assert (status.json["intent"], status.json["phase"]) == ("off", "off")
    assert status.json["remaining_now"] == []
    assert status.diff.empty

    # 8. queue-add while off: explicit admission is not one of the
    #    automatic paths ``execution_allowed`` gates.
    added_while_off = e2e.run_cli(
        "queue-add", FOLLOW_UP_ISSUE, "--project", PROJECT, "--priority", "3",
        "--operator-instruction", "chat-10", "--json", step="queue-add-while-off",
    )  # fmt: skip
    assert added_while_off.exit_code == 0, added_while_off.output
    assert added_while_off.json["state"] == "queued"

    # 9. system-resume: admission reopens.
    resumed = e2e.run_cli("system-resume", "--reason", "back online", "--json")
    assert resumed.exit_code == 0, resumed.output
    assert (resumed.json["intent"], resumed.json["phase"]) == ("on", "on")
    assert resumed.json["execution_allowed"] is True
    assert resumed.diff.event_types() == ["system.resume_requested", "system.resumed"]

    # 10. start-lane again: a fresh session, seated through the fake cmux.
    fresh = e2e.run_cli(
        "start-lane", "--project", PROJECT, "--lane", "development",
        "--issue", FOLLOW_UP_ISSUE, "--json", step="start-lane-after-resume",
    )  # fmt: skip
    assert fresh.exit_code == 0, fresh.output
    assert fresh.json["status"] == "seated", fresh.json
    new_cell = e2e.alias(fresh.json["cell_id"], "<fresh-cell>")
    new_session = e2e.alias(fresh.json["session_id"], "<fresh-session>")
    assert new_session != lead and new_cell != cell
    [relaunch] = host.cmux.launches[launches:]
    assert relaunch["session_id"] == new_session
    assert host.fleet.one(new_session).alive
    assert cell_row(e2e, new_cell) == {"session_id": new_session, "state": "active"}
    assert cell_row(e2e, cell)["state"] == "failed"
    return {"retired": lead, "fresh": new_session}


EXPECTED_STEPS = [
    ("activate-runtime", "arrange"),
    ("capacity-probe", "arrange"),
    ("queue-add", "cli"),
    ("start-lane", "cli"),
    ("operator-trusts-lead-dialog", "arrange"),
    ("target-issue-ack", "cli"),
    ("system-wind-down", "cli"),
    ("lead-stop", "cli"),
    ("system-wind-down", "cli"),
    ("host-shutdown", "arrange"),
    ("start-lane-while-off", "cli"),
    ("system-status", "cli"),
    ("queue-add-while-off", "cli"),
    ("system-resume", "cli"),
    ("start-lane-after-resume", "cli"),
]


def test_wind_down_retires_the_seat_and_resume_seats_a_fresh_one(
    seat_factory: Callable[[str], tuple[E2EHarness, SeatHost]],  # noqa: F811
) -> None:
    e2e, host = seat_factory("run")
    drive_wind_down_resume(e2e, host)

    path = e2e.write_artifact("wind-down-resume")
    written = json.loads(path.read_text(encoding="utf-8"))
    assert written == json.loads(json.dumps(e2e.artifact(), default=str))
    assert [(entry["step"], entry["kind"]) for entry in written["steps"]] == (
        EXPECTED_STEPS
    )
    # Every CLI step succeeds except the retirement pass, whose contract
    # exits 1 with ``dead_worker_retired``.
    assert [
        entry["step"]
        for entry in written["steps"]
        if entry["kind"] == "cli" and entry["exit_code"] != 0
    ] == ["start-lane-while-off"]


def test_wind_down_resume_artifact_is_deterministic(
    seat_factory: Callable[[str], tuple[E2EHarness, SeatHost]],  # noqa: F811
) -> None:
    first, first_host = seat_factory("first")
    drive_wind_down_resume(first, first_host)
    first_path = first.write_artifact("wind-down-resume")

    second, second_host = seat_factory("second")
    drive_wind_down_resume(second, second_host)
    second_path = second.write_artifact("wind-down-resume")

    assert first.artifact()["digest"] == second.artifact()["digest"]
    assert first_path.read_bytes() == second_path.read_bytes()
