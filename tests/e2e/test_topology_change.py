"""INFRA-580 scenario (c): a topology change (the INFRA-579 acceptance).

The operator edits ``config/roles.yaml`` (the implementer and the
claude-merger move from ``opus`` to ``claude-opus-5-5``) and opts the
project into ``role_drift_reconcile``. The daemon then reconciles EVERY
role on its own:

    roles status                -> both lanes report drift on the model
    daemon role-drift tick      -> merger: drain, start, move, retire, adopt
                                -> development: waits for the lead to go
                                   idle and hand off, then the same steps
    roles status                -> both lanes adopted, identity matches

The operator-facing steps (``roles status``, ``target-issue-ack``, the
lead's Stop hook, ``submit-handoff``) are real ``hermes-orchestrator``
invocations through :meth:`E2EHarness.run_cli`. The daemon's reconcile
pass is composed by :class:`Daemon` with the daemon's own wiring (its
``selected_workers_driven`` gate, one ``_MergerSplitWatch``, the
maintenance tick's ``execution_allowed`` guard): ``daemon --once`` would
also run the Linear/GitHub pollers, which this scenario does not stage.
The scenario writes ``topology-change.e2e.json``; a second run yields
the identical digest.
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

from tests.e2e.harness import PROJECT, E2EHarness
from tests.e2e.seat_boundary import MODEL_AFTER, MODEL_BEFORE, SeatHost
from tests.e2e.test_seat_lifecycle import (  # noqa: F401 -- seat_factory is a fixture
    Seats,
    flag,
    seat_both_lanes,
    seat_factory,
)

LANES = ("development", "merger")


def roles(e2e: E2EHarness) -> dict[str, dict[str, Any]]:
    status = e2e.run_cli("roles", "status", "--json")
    assert status.exit_code == 0, status.output
    return {
        role["lane_role"]: role
        for role in status.json["roles"]
        if role["project_key"] == PROJECT
    }


def change_topology(e2e: E2EHarness, host: SeatHost) -> None:
    host.set_model(MODEL_AFTER)
    policies = e2e.repo_root / "config" / "policies.yaml"
    policies.write_text(
        policies.read_text() + f"role_drift_reconcile: [{PROJECT}]\n",
        encoding="utf-8",
    )
    e2e.mark(
        "edit-roles-yaml",
        detail=f"roles.yaml model {MODEL_AFTER}; role_drift_reconcile opt-in",
    )


class Daemon:
    """One ``hermes-orchestrator daemon`` process's role-drift wiring.

    Composed exactly as the ``daemon`` command composes it (cli.py, the
    ``_run_daemon(...)`` call): the runtime ``open_runtime`` opens for
    this config (``enable_live`` is ``daemon`` and ``mode: active``; the
    e2e config is ``observe``), ONE ``_MergerSplitWatch`` built at start,
    ONE per-lane ``reported`` memory, and the ``role_drift_reconcile``
    collaborator composed behind the SAME ``selected_workers_driven``
    gate (read through ``cli``, the name the daemon resolves). Each tick
    then runs only under ``_run_daemon._maintenance``'s own guard,
    ``execution_allowed``. The one substitution is the seater and
    profile pool: an observe runtime composes none, so the live
    runtime's rotation collaborators (over the fake cmux) stand in.
    """

    def __init__(self, e2e: E2EHarness) -> None:
        from hermes_orchestrator import cli
        from hermes_orchestrator.cells import REVIEW_LANE
        from hermes_orchestrator.config import load_settings
        from hermes_orchestrator.runtime import open_runtime

        self.e2e = e2e
        settings = load_settings(e2e.repo_root, e2e.state_dir)
        enable_live = settings.policy.mode == "active"  # cli.py, ``daemon``
        runtime = open_runtime(settings, enable_live=enable_live)
        # The daemon's gate, on the runtime the daemon opens.
        driven = cli.selected_workers_driven(settings, runtime)
        cells, seater = cli._open_rotation_collaborators(
            settings, runtime, lane_role=REVIEW_LANE
        )
        runtime = dataclasses.replace(
            runtime, cmux_seater=seater, profile_pool=cells.profiles
        )
        self.runtime = runtime
        split_watch = cli._MergerSplitWatch(settings, runtime)
        reported: dict[tuple[str, str], str] = {}
        self.role_drift_reconcile: Callable[[], Any] | None = (
            None
            if not driven
            else lambda: cli._drive_role_drift_reconcile(
                settings, runtime, reported=reported, split_watch=split_watch
            )
        )
        assert self.role_drift_reconcile is not None, (
            "the daemon composes no role-drift reconcile for this config "
            "(selected_workers_driven is False)"
        )

    def tick(self) -> dict[str, Any]:
        """One maintenance tick's role-drift step; outcomes keyed by lane."""

        from hermes_orchestrator.system_winddown import execution_allowed

        assert execution_allowed(self.runtime.database)
        assert self.role_drift_reconcile is not None
        result = asyncio.run(self.role_drift_reconcile())
        assert result != "restart", "the merger split changed mid-scenario"
        outcomes = {o.lane_role: o for o in result if o.project_key == PROJECT}
        self.e2e.mark(
            "daemon-tick",
            detail=" ".join(
                f"{lane}={outcomes[lane].action}/{outcomes[lane].step}"
                for lane in sorted(outcomes)
            ),
        )
        return outcomes

    def close(self) -> None:
        self.runtime.close()


def lead_goes_idle(e2e: E2EHarness, seats: Seats) -> None:
    """The lead acks its published assignment and ends its turn."""

    [assignment] = e2e.query("SELECT assignment_id FROM lead_assignments")
    acked = e2e.run_cli(
        "target-issue-ack", e2e.alias(assignment["assignment_id"], "<assignment>"),
        "--session", seats.lead, "--json",
    )  # fmt: skip
    assert acked.exit_code == 0, acked.output
    stopped = e2e.run_cli(
        "intake-poll",
        stdin=json.dumps({"session_id": seats.lead, "hook_event_name": "Stop"}),
    )
    assert stopped.exit_code == 0, stopped.output


def lead_hands_off(e2e: E2EHarness, seats: Seats) -> None:
    [lease] = e2e.query("SELECT path FROM worktree_leases WHERE state = 'active'")
    e2e.lead_commit_and_push(Path(lease["path"]), "lane.py", "value = 1\n")
    handed = e2e.run_cli(
        "submit-handoff", "--cell", seats.cell, "--decision", "keep lane.py",
        "--next-action", "finish the issue", "--json",
    )  # fmt: skip
    assert handed.exit_code == 0, handed.output
    assert handed.json["state"] == "submitted", handed.json


def drive_topology_change(e2e: E2EHarness, host: SeatHost) -> None:
    seats = seat_both_lanes(e2e, host)
    before = roles(e2e)
    assert {lane: before[lane]["status"] for lane in LANES} == {
        "development": "adopted",
        "merger": "adopted",
    }
    launched = len(host.cmux.launches)

    change_topology(e2e, host)
    drift = roles(e2e)
    for lane in LANES:
        assert drift[lane]["status"] == "drift", drift[lane]
        assert drift[lane]["observed"]["model"] == MODEL_BEFORE
        assert f"desired {MODEL_AFTER}" in drift[lane]["reason"], drift[lane]

    # The merger reconciles on its own. The development lane will not
    # drain a lead that is mid-turn: it waits until the lead has acked
    # its assignment and ended its turn, and then for the lead's handoff.
    trail: dict[str, list[tuple[str, str | None]]] = {lane: [] for lane in LANES}
    idle_lead = handed_off = False
    daemon = Daemon(e2e)
    try:
        for _ in range(12):
            outcomes = daemon.tick()
            for lane in LANES:
                trail[lane].append((outcomes[lane].action, outcomes[lane].step))
            if all(outcomes[lane].action == "idle" for lane in LANES):
                break
            if not idle_lead:
                lead_goes_idle(e2e, seats)
                idle_lead = True
            elif not handed_off and outcomes["development"].reason in (
                "builder_rotation_pending",
                "awaiting_checkpoint",
            ):
                lead_hands_off(e2e, seats)
                handed_off = True
        else:
            raise AssertionError(f"role drift never settled: {trail}")
    finally:
        daemon.close()

    assert handed_off, trail
    for lane in LANES:
        steps = [step for _, step in trail[lane] if step is not None]
        assert steps[-4:] == ["start", "move", "retire", "adopt"], trail[lane]
        assert ("completed", "adopt") in trail[lane], trail[lane]

    after = roles(e2e)
    for lane in LANES:
        assert after[lane]["status"] == "adopted", after[lane]
        assert after[lane]["reason"] == "identity matches", after[lane]
        assert after[lane]["observed"]["model"] == MODEL_AFTER

    # Exactly one replacement per lane, both on the new model; the
    # development replacement is a new session, not the old lead.
    relaunches = host.cmux.launches[launched:]
    assert len(relaunches) == 2, relaunches
    assert [flag(r["command"], "--model") for r in relaunches] == [MODEL_AFTER] * 2
    assert seats.lead not in {r["session_id"] for r in relaunches}
    assert after["development"]["observed"]["session_id"] in {
        r["session_id"] for r in relaunches
    }


def test_roles_yaml_edit_reconciles_every_role(
    seat_factory: Callable[[str], tuple[E2EHarness, SeatHost]],  # noqa: F811
) -> None:
    e2e, host = seat_factory("run")
    drive_topology_change(e2e, host)

    path = e2e.write_artifact("topology-change")
    written = json.loads(path.read_text(encoding="utf-8"))
    assert written == json.loads(json.dumps(e2e.artifact(), default=str))
    steps = [entry["step"] for entry in written["steps"]]
    assert "edit-roles-yaml" in steps
    assert steps.count("daemon-tick") >= 2, steps
    assert all(
        entry["exit_code"] == 0 and entry["refusal_code"] is None
        for entry in written["steps"]
        if entry["kind"] == "cli"
    )


def test_topology_change_artifact_is_deterministic(
    seat_factory: Callable[[str], tuple[E2EHarness, SeatHost]],  # noqa: F811
) -> None:
    first, first_host = seat_factory("first")
    drive_topology_change(first, first_host)
    first_path = first.write_artifact("topology-change")

    second, second_host = seat_factory("second")
    drive_topology_change(second, second_host)
    second_path = second.write_artifact("topology-change")

    assert first.artifact()["digest"] == second.artifact()["digest"]
    assert first_path.read_bytes() == second_path.read_bytes()
