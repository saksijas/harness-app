from dataclasses import replace

import pytest

from hermes_orchestrator.channel_restore import RestoreChannelRefused
from tests.test_channel_restore import (
    BEFORE_BOOT,
    NOW,
    PR2,
    Fixture,
    _route_wrapper,
)
from tests.test_channel_restore import (
    bindings as bindings,
)
from tests.test_channel_restore import (
    database as database,
)
from tests.test_lead_restart import FakeChildren


class RehomeFixture(Fixture):
    def operation(self, **options):
        return super().operation(
            rehome=True, repo_root=self.state_dir.parent / "config-repo", **options
        )


@pytest.fixture
def rehome(database, bindings, tmp_path):
    canonical = (tmp_path / "canonical").resolve()
    canonical.mkdir()
    fx = RehomeFixture(database, bindings, tmp_path, replace(PR2, cwd=str(canonical)))
    _route_wrapper(fx)
    former = str((tmp_path / "former").resolve())
    fx.table[0] = replace(fx.table[0], cwd=former)
    with database.transaction() as c:
        c.execute(
            "UPDATE worktree_leases SET path=?, writer_role='sol', acquired_at=?",
            (former, BEFORE_BOOT.isoformat()),
        )
        c.execute("UPDATE work_claims SET state='closed'")
        package = c.execute(
            "SELECT content_hash FROM seat_package_bindings"
        ).fetchone()[0]
        c.execute(
            "INSERT INTO lead_assignments(assignment_id,schema_version,project_key,"
            "issue_id,cell_id,session_id,profile_alias,instruction_id,queue_transition,"
            "state,created_at,updated_at,acknowledged_at,seat_generation,package_hash,"
            "work_claim_id,worktree_lease_id) "
            "VALUES ('former',1,?,'INFRA-315',?,?,?,'instruction',"
            "'queued->in_development','superseded',?,?,?,?,?,"
            "'claim-legacy','lease-legacy')",
            (
                fx.shape.project,
                fx.shape.cell,
                fx.shape.session,
                fx.shape.profile,
                BEFORE_BOOT.isoformat(),
                NOW.isoformat(),
                BEFORE_BOOT.isoformat(),
                fx.shape.worker_generation,
                package,
            ),
        )
        c.execute("UPDATE worktree_leases SET transferred_at=?", (NOW.isoformat(),))
    from hermes_orchestrator.events import EventInput, EventStore

    with database.transaction() as c:
        EventStore(database).append(
            c,
            EventInput(
                event_type="worktree.writer_transferred",
                aggregate_type="worktree_lease",
                aggregate_id="lease-legacy",
                payload={"to_writer_role": "fable"},
                occurred_at=BEFORE_BOOT.isoformat(),
            ),
        )
    return fx


def test_rehome_relaunches_the_seat_in_its_canonical_root(rehome):
    """INFRA-475: the seat runs in a former assignment worktree; rehome-lead
    relaunches the same session in the recorded canonical root with one
    command. Where the old process ran is not a precondition."""

    before = rehome.database.execute("SELECT * FROM worktree_leases").fetchall()
    report = rehome.verified_run()
    assert report.restart.verified and report.sidecar_unique
    assert len(rehome.port.respawn_calls) == 1
    assert "--cwd " + rehome.shape.cwd in rehome.port.respawn_calls[0][1]
    assert before == rehome.database.execute("SELECT * FROM worktree_leases").fetchall()


def test_rehome_without_a_proven_canonical_root_names_restore_channel(rehome):
    with rehome.database.transaction() as c:
        c.execute("UPDATE managed_launches SET launch_cwd=NULL")
    refusal = rehome.refusal()
    assert refusal.reason == "rehome_root_unproven"
    assert refusal.clear is not None
    assert (
        f"restore-channel --project {rehome.shape.project} "
        f"--session {rehome.shape.session}"
    ) in refusal.clear


def test_rehome_refuses_active_child(rehome):
    with pytest.raises(RestoreChannelRefused, match="children_active"):
        rehome.verified_run(children=FakeChildren(active=1))
    assert not rehome.port.respawn_calls


def test_rehome_does_not_confirm_a_replacement_its_surface_does_not_own(rehome):
    rehome.port.surface_pids = [7777]
    report = rehome.verified_run()
    assert not report.restart.verified
    assert not rehome.port.confirmed


def test_rehome_rechecks_custody_immediately_before_respawn(rehome):
    operation = rehome.operation()
    original = operation._restart._before_respawn

    def drift(ref):
        with rehome.database.transaction() as c:
            c.execute(
                "UPDATE worktree_leases SET writer_generation=writer_generation+1"
            )
        original(ref)

    operation._restart._before_respawn = drift
    refusal = rehome.refusal(operation)
    assert refusal.reason == "binding_changed"
    assert "rehome_custody changed" in refusal.detail
    assert not rehome.port.respawn_calls


@pytest.mark.parametrize("drift", [None, "pid", "cwd", "unreadable"])
def test_recorder_keeps_only_frozen_and_verified_launch_location(
    rehome, monkeypatch, drift
):
    from hermes_orchestrator import lead_restart

    proof = lead_restart.ManagedLaunchEvidence(
        settings_sha256=None,
        env={},
        command="actual-command",
        launch_cwd=rehome.shape.cwd,
    )
    candidate = rehome.replacement_seat()
    if drift == "pid":
        candidate = replace(candidate, pid=9999)
    elif drift == "cwd":
        candidate = replace(candidate, cwd="/foreign")
    elif drift == "unreadable":
        candidate = replace(candidate, create_time=None)
    monkeypatch.setattr(lead_restart, "default_root_probe", lambda _: candidate)
    recorder = lead_restart.production_managed_launch_recorder(rehome.database)
    recorder(
        rehome.shape.cell,
        rehome.shape.session,
        rehome.shape.surface_generation,
        9001,
        proof,
    )
    row = rehome.database.execute(
        "SELECT launch_cwd,launch_pid,launch_create_time FROM managed_launches "
        "ORDER BY launched_at DESC LIMIT 1"
    ).fetchone()
    expected = (
        (rehome.shape.cwd, 9001, candidate.create_time)
        if drift is None
        else (None, None, None)
    )
    assert tuple(row) == expected
