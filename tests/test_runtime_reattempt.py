"""INFRA-506: re-attempting a failed self-host merge activation.

Every case drives the real entry point, ``hermes-orchestrator
runtime-activate --apply --merge-sha SHA``, against a real state
database, real git checkouts and the real journaled applier. Only the
process side is faked: ``_code_checkout_root`` (which checkout the CLI
process runs from), the fleet kickstart (which here journals the
``daemon.started``/``console.started`` health events a supervised
restart would), artifact warming, the sidecar build, and ``time.sleep``
so a timed-out health probe does not wait in real time.
"""

from __future__ import annotations

import json
import os
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import pytest

from hermes_orchestrator import cli
from hermes_orchestrator.activation import RuntimeActivator
from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventStore
from hermes_orchestrator.processes import ProcessLeaseInput, ProcessRegistry
from tests.test_activation import build_checkout, git
from tests.test_cli import base_arguments, invoke

STAMP = "2026-09-23T04:55:46+00:00"


@dataclass
class Fixture:
    repo_root: Path
    state_dir: Path
    checkout: Path
    shas: dict[str, str]
    worktrees: dict[str, Path]
    kicks: list[str]

    def database(self) -> Database:
        # Once ``runtimes/`` exists the state dir reads as a deployment;
        # the test opens it the way the activation entry point does.
        return Database.open(self.state_dir / "state.db", migrate_live=True)

    def run(self, merge_sha: str) -> tuple[int, dict[str, object]]:
        result = invoke(
            [
                *base_arguments((self.repo_root, self.state_dir)),
                "runtime-activate",
                "--apply",
                "--merge-sha",
                merge_sha,
                "--json",
            ]
        )
        return result.exit_code, json.loads(result.stdout)


def _head(checkout: Path) -> str:
    import subprocess

    return subprocess.run(
        ("git", "-C", str(checkout), "rev-parse", "HEAD"),
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def _commit(checkout: Path, name: str) -> str:
    (checkout / name).write_text(f"{name}\n", encoding="utf-8")
    git(checkout, "add", name)
    git(checkout, "commit", "-qm", name)
    return _head(checkout)


def _worktree(fixture_checkout: Path, path: Path, sha: str) -> Path:
    git(fixture_checkout, "worktree", "add", "-q", "--detach", str(path), sha)
    # The built sidecar is untracked, exactly like a real checkout.
    entry = path / "channels" / "hermes-control" / "dist" / "src" / "main.js"
    entry.parent.mkdir(parents=True, exist_ok=True)
    entry.write_bytes(b"// sidecar\n")
    (path / "channels" / "hermes-control" / "PROTOCOL.md").write_text(
        "# protocol\n", encoding="utf-8"
    )
    return path


def _confirm_fleet(state_dir: Path) -> None:
    """What a healthy supervised restart journals: both services started."""

    database = Database.open(state_dir / "state.db", migrate_live=True)
    try:
        activator = RuntimeActivator(database, events=EventStore(database))
        active = activator.current()
        assert active is not None
        for pid, service in ((4100, "daemon"), (4101, "console")):
            activator.confirm_startup(
                checkout_root=Path(active.checkout_root),
                binary_path=Path(active.binary_path),
                pid=pid,
                service=service,
                bootstrap=False,
            )
    finally:
        database.close()


@pytest.fixture
def fixture(
    configured_repo: tuple[Path, Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> Fixture:
    repo_root, state_dir = configured_repo
    state_dir.mkdir(parents=True, exist_ok=True)
    database = Database.open(state_dir / "state.db")
    try:
        schema = database.schema_version()
    finally:
        database.close()
    # One history: A (the active runtime) <- B (the merge that rolled
    # back); C branches from A and is NOT a descendant of B.
    checkout = build_checkout(tmp_path / "primary", schema=schema)
    sha_a = _head(checkout)
    sha_b = _commit(checkout, "b.txt")
    git(checkout, "branch", "side", sha_a)
    git(checkout, "checkout", "-q", "side")
    sha_c = _commit(checkout, "c.txt")
    git(checkout, "checkout", "-q", "--detach", sha_b)
    worktrees = {
        name: _worktree(checkout, tmp_path / "checkouts" / name, sha)
        for name, sha in (("a", sha_a), ("b", sha_b), ("c", sha_c))
    }
    kicks: list[str] = []

    def fake_build(sidecar: Path, **_kwargs: object) -> None:
        entry = sidecar / "dist" / "src" / "main.js"
        entry.parent.mkdir(parents=True, exist_ok=True)
        entry.write_bytes(b"// sidecar\n")

    monkeypatch.setattr(
        "hermes_orchestrator.activation._npm_sidecar_build", fake_build
    )
    monkeypatch.setattr(cli, "_warm_artifact", lambda _artifact: None)
    monkeypatch.setattr("time.sleep", lambda _seconds: None)
    return Fixture(
        repo_root=repo_root,
        state_dir=state_dir,
        checkout=checkout,
        shas={"a": sha_a, "b": sha_b, "c": sha_c},
        worktrees=worktrees,
        kicks=kicks,
    )


def _activate(fixture: Fixture, name: str) -> None:
    database = fixture.database()
    try:
        RuntimeActivator(database, events=EventStore(database)).activate_artifact(
            source_checkout=fixture.worktrees[name],
            state_dir=fixture.state_dir,
        )
    finally:
        database.close()


def _intent(fixture: Fixture, name: str, state: str) -> None:
    sha = fixture.shas[name]
    database = fixture.database()
    try:
        with database.transaction() as connection:
            connection.execute(
                "INSERT INTO activation_applies(apply_id, target_checkout, "
                "prior_generation, target_generation, state, reason, "
                "created_at, updated_at) VALUES (?, ?, 1, NULL, ?, ?, ?, ?)",
                (
                    f"activate:{sha}",
                    str(fixture.state_dir / "checkouts" / sha),
                    state,
                    "applier:prior",
                    STAMP,
                    STAMP,
                ),
            )
    finally:
        database.close()


def _run_from(
    fixture: Fixture,
    monkeypatch: pytest.MonkeyPatch,
    name: str,
    kickstart: Callable[[], None],
) -> None:
    monkeypatch.setattr(cli, "_code_checkout_root", lambda: fixture.worktrees[name])
    monkeypatch.setattr(cli, "_fleet_kickstart", kickstart)


def _ledger(fixture: Fixture) -> tuple[object, ...]:
    database = fixture.database()
    try:
        return (
            tuple(
                tuple(row)
                for row in database.execute(
                    "SELECT * FROM activation_applies ORDER BY apply_id"
                ).fetchall()
            ),
            tuple(
                tuple(row)
                for row in database.execute(
                    "SELECT activation_id, state FROM runtime_activations "
                    "ORDER BY generation"
                ).fetchall()
            ),
            database.scalar("SELECT COUNT(*) FROM events"),
        )
    finally:
        database.close()


def _row(fixture: Fixture, apply_id: str) -> tuple[str, str]:
    database = fixture.database()
    try:
        row = database.execute(
            "SELECT state, reason FROM activation_applies WHERE apply_id = ?",
            (apply_id,),
        ).fetchone()
        return str(row["state"]), str(row["reason"])
    finally:
        database.close()


def _active_sha(fixture: Fixture) -> str:
    database = fixture.database()
    try:
        active = RuntimeActivator(database, events=EventStore(database)).current()
        assert active is not None
        return active.git_sha
    finally:
        database.close()


def test_a_healthy_reattempt_activates_and_settles_the_intent_verified(
    fixture: Fixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    _activate(fixture, "a")
    _intent(fixture, "b", "rolled_back")

    def kickstart() -> None:
        fixture.kicks.append("kick")
        _confirm_fleet(fixture.state_dir)

    _run_from(fixture, monkeypatch, "b", kickstart)
    code, payload = fixture.run(fixture.shas["b"])

    assert code == 0, payload
    assert payload["state"] == "verified"
    assert fixture.kicks == ["kick"]
    assert _active_sha(fixture) == fixture.shas["b"]
    state, reason = _row(fixture, f"activate:{fixture.shas['b']}")
    assert state == "verified"
    assert reason == f"reattempt:applier:{payload['apply_id']}"
    assert _row(fixture, str(payload["apply_id"]))[0] == "verified"
    database = fixture.database()
    try:
        event = database.execute(
            "SELECT payload_json FROM events WHERE event_type = "
            "'activation.verified' AND aggregate_id = ?",
            (f"activate:{fixture.shas['b']}",),
        ).fetchone()
    finally:
        database.close()
    assert json.loads(str(event["payload_json"]))["reattempt"] is True

    # Replay of the same input: a no-op that writes nothing.
    before = _ledger(fixture)
    code, payload = fixture.run(fixture.shas["b"])
    assert code == 0
    assert payload["replay"] is True
    assert fixture.kicks == ["kick"]
    assert _ledger(fixture) == before


def test_a_reattempt_that_rolls_back_names_the_failing_probe(
    fixture: Fixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    _activate(fixture, "a")
    _intent(fixture, "b", "rolled_back")

    def kickstart() -> None:
        fixture.kicks.append("kick")
        if len(fixture.kicks) == 1:
            return  # the target never reports healthy
        _confirm_fleet(fixture.state_dir)

    _run_from(fixture, monkeypatch, "b", kickstart)
    code, payload = fixture.run(fixture.shas["b"])

    assert code == 1
    assert payload["state"] == "rolled_back"
    assert _active_sha(fixture) == fixture.shas["a"]
    reason = str(payload["reason"])
    assert reason.startswith("the new runtime never reported healthy: ")
    assert "health probe waited 300s of 300s [floor 300s" in reason
    assert "daemon.started, console.started" in reason
    assert "daemon.started: none since" in reason
    # The journaled applier row carries the same probe detail.
    applier_state, applier_reason = _row(fixture, str(payload["apply_id"]))
    assert applier_state == "rolled_back"
    assert "failed: health probe waited 300s" in applier_reason
    # The intent stays re-attemptable and points at the new applier row.
    state, intent_reason = _row(fixture, f"activate:{fixture.shas['b']}")
    assert state == "rolled_back"
    assert intent_reason == f"reattempt:applier:{payload['apply_id']}"


def test_a_merge_the_active_runtime_contains_settles_without_a_restart(
    fixture: Fixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A later merge already activated past the rolled-back one and its
    fleet is proven started: the intent settles verified with nothing
    restarted."""

    _activate(fixture, "b")
    _confirm_fleet(fixture.state_dir)
    _intent(fixture, "a", "rolled_back")
    _intent(fixture, "b", "ambiguous")
    _run_from(fixture, monkeypatch, "a", lambda: fixture.kicks.append("kick"))

    code, payload = fixture.run(fixture.shas["a"])
    assert code == 0, payload
    assert payload["state"] == "verified"
    assert str(payload["reason"]).startswith("contained in active generation")

    _run_from(fixture, monkeypatch, "b", lambda: fixture.kicks.append("kick"))
    code, payload = fixture.run(fixture.shas["b"])
    assert code == 0, payload
    assert _row(fixture, f"activate:{fixture.shas['b']}")[0] == "verified"
    assert fixture.kicks == []
    assert _active_sha(fixture) == fixture.shas["b"]


@pytest.mark.parametrize(
    ("case", "expected"),
    [
        ("wrong_checkout", "run it from"),
        ("no_intent", "no self-host activation intent"),
        ("daemon_owned", "post-merge advance still owns it"),
        ("not_forward", "does not descend from the active runtime"),
        ("live_applier", "is still running"),
        ("other_intent_in_flight", "another merge activation is in flight"),
    ],
)
def test_a_refused_reattempt_writes_nothing(
    fixture: Fixture,
    monkeypatch: pytest.MonkeyPatch,
    case: str,
    expected: str,
) -> None:
    _activate(fixture, "a")
    target, run_from = "b", "b"
    if case == "wrong_checkout":
        _intent(fixture, "b", "rolled_back")
        run_from = "a"
    elif case == "daemon_owned":
        _intent(fixture, "b", "intended")
    elif case == "not_forward":
        _activate(fixture, "b")
        _intent(fixture, "c", "rolled_back")
        target = run_from = "c"
    elif case == "other_intent_in_flight":
        _intent(fixture, "b", "rolled_back")
        _intent(fixture, "c", "intended")
    elif case == "live_applier":
        _intent(fixture, "b", "rolled_back")
        database = fixture.database()
        try:
            ProcessRegistry(database, EventStore(database)).register(
                ProcessLeaseInput(
                    pid=os.getpid(),
                    pgid=os.getpgid(os.getpid()),
                    project_key="demo",
                    kind="runtime_applier",
                    worker_id="f" * 40,
                )
            )
        finally:
            database.close()
    _run_from(fixture, monkeypatch, run_from, lambda: fixture.kicks.append("k"))
    before = _ledger(fixture)

    code, payload = fixture.run(fixture.shas[target])

    assert code == 1
    assert payload["state"] == "refused"
    assert expected in str(payload["reason"])
    assert fixture.kicks == []
    assert _ledger(fixture) == before


def test_merge_sha_requires_apply(fixture: Fixture) -> None:
    result = invoke(
        [
            *base_arguments((fixture.repo_root, fixture.state_dir)),
            "runtime-activate",
            "--merge-sha",
            fixture.shas["b"],
        ]
    )
    assert result.exit_code == 2
    assert "--merge-sha requires --apply" in result.stderr


def _interrupted_apply(fixture: Fixture, generation: int) -> str:
    """An applier row a crash left between the swap and its health proof."""

    database = fixture.database()
    try:
        with database.transaction() as connection:
            connection.execute(
                "INSERT INTO activation_applies(apply_id, target_checkout, "
                "prior_generation, target_generation, state, reason, "
                "created_at, updated_at) VALUES ('crashed', ?, ?, ?, "
                "'restarted', NULL, '2000-01-01T00:00:00+00:00', "
                "'2000-01-01T00:00:00+00:00')",
                (
                    str(fixture.worktrees["b"]),
                    generation - 1,
                    generation,
                ),
            )
    finally:
        database.close()
    return "crashed"


def _active_generation(fixture: Fixture) -> int:
    database = fixture.database()
    try:
        active = RuntimeActivator(database, events=EventStore(database)).current()
        assert active is not None
        return active.generation
    finally:
        database.close()


def test_a_crash_left_target_settles_only_with_its_startup_proven(
    fixture: Fixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A re-attempt crashed after the swap: the target is ACTIVE and its
    applier row is stuck ``restarted``. Git ancestry alone never settles
    the intent: without the daemon and console starts on that exact
    generation the command refuses (zero writes); with them, the intent
    and the stuck row are journaled verified together."""

    _activate(fixture, "a")
    _activate(fixture, "b")
    generation = _active_generation(fixture)
    _intent(fixture, "b", "ambiguous")
    stuck = _interrupted_apply(fixture, generation)
    _run_from(fixture, monkeypatch, "b", lambda: fixture.kicks.append("kick"))
    before = _ledger(fixture)

    code, payload = fixture.run(fixture.shas["b"])

    assert code == 1
    assert payload["state"] == "refused"
    assert "daemon.started, console.started" in str(payload["reason"])
    assert _ledger(fixture) == before

    _confirm_fleet(fixture.state_dir)
    code, payload = fixture.run(fixture.shas["b"])

    assert code == 0, payload
    assert payload["verified_apply_id"] == stuck
    assert _row(fixture, f"activate:{fixture.shas['b']}")[0] == "verified"
    assert _row(fixture, stuck)[0] == "verified"
    assert fixture.kicks == []


def test_the_restart_hint_is_the_one_supported_restart(
    fixture: Fixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """INFRA-626: with or without a supervised console job the refusal
    names ``restart`` (which restarts the console too), never
    ``launchctl kickstart -k`` or a launchd label."""

    _activate(fixture, "a")
    _activate(fixture, "b")
    generation = _active_generation(fixture)
    _intent(fixture, "b", "ambiguous")
    _interrupted_apply(fixture, generation)
    _run_from(fixture, monkeypatch, "b", lambda: fixture.kicks.append("kick"))

    for console_job in (False, True):
        if console_job:
            (fixture.repo_root / "config" / "jobs.yaml").write_text(
                "console:\n  command: [/bin/harness, serve-console]\n"
            )
        code, payload = fixture.run(fixture.shas["b"])
        assert code == 1
        reason = str(payload["reason"])
        assert "(hermes-orchestrator restart)" in reason
        assert "kickstart" not in reason
        assert "com.josystem.hermes-operations" not in reason


def test_an_activation_landing_mid_reattempt_is_never_swapped_over(
    fixture: Fixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Another activation commits while the re-attempt warms its
    artifact: the swap refuses inside its own transaction, ACTIVE stays
    on the newer identity, the intent keeps its state, and the
    re-attempt's applier lease is released."""

    _activate(fixture, "a")
    _intent(fixture, "b", "rolled_back")
    monkeypatch.setattr(
        cli, "_warm_artifact", lambda _artifact: _activate(fixture, "c")
    )
    _run_from(fixture, monkeypatch, "b", lambda: fixture.kicks.append("kick"))

    code, payload = fixture.run(fixture.shas["b"])

    assert code == 1
    assert "active runtime changed" in str(payload["reason"])
    assert _active_sha(fixture) == fixture.shas["c"]
    assert fixture.kicks == []
    assert _row(fixture, f"activate:{fixture.shas['b']}")[0] == "rolled_back"
    database = fixture.database()
    try:
        assert ProcessRegistry(database, EventStore(database)).active() == ()
    finally:
        database.close()


def test_a_lost_intent_settle_is_reported_not_swallowed(
    fixture: Fixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    _activate(fixture, "a")
    _intent(fixture, "b", "rolled_back")

    def kickstart() -> None:
        _confirm_fleet(fixture.state_dir)
        database = fixture.database()
        try:
            with database.transaction() as connection:
                connection.execute(
                    "UPDATE activation_applies SET state = 'refused' "
                    "WHERE apply_id = ?",
                    (f"activate:{fixture.shas['b']}",),
                )
        finally:
            database.close()

    _run_from(fixture, monkeypatch, "b", kickstart)
    code, payload = fixture.run(fixture.shas["b"])

    assert code == 1
    assert payload["intent_settled"] is False
    assert _row(fixture, f"activate:{fixture.shas['b']}")[0] == "refused"


def test_an_apply_left_ambiguous_on_the_target_needs_its_startup_proven(
    fixture: Fixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Merger correction 39987817 P1: an apply that ended ``ambiguous``
    with ACTIVE left on the target (e.g. the prior no longer validated
    for rollback) is terminal, so no interrupted row exists. Containment
    alone never settles the intent: without the daemon and console
    starts on the active generation it refuses with zero writes, naming
    the fleet restart; after a confirmed start it settles verified."""

    _activate(fixture, "a")
    _activate(fixture, "b")
    generation = _active_generation(fixture)
    database = fixture.database()
    try:
        with database.transaction() as connection:
            connection.execute(
                "INSERT INTO activation_applies(apply_id, target_checkout, "
                "prior_generation, target_generation, state, reason, "
                "created_at, updated_at) VALUES ('left', ?, ?, ?, "
                "'ambiguous', 'rollback target refused revalidation', ?, ?)",
                (str(fixture.worktrees["b"]), generation - 1, generation,
                 STAMP, STAMP),
            )
    finally:
        database.close()
    _intent(fixture, "b", "ambiguous")
    _run_from(fixture, monkeypatch, "b", lambda: fixture.kicks.append("kick"))
    before = _ledger(fixture)

    code, payload = fixture.run(fixture.shas["b"])

    assert code == 1
    assert payload["state"] == "refused"
    reason = str(payload["reason"])
    assert "daemon.started, console.started" in reason
    assert "hermes-orchestrator restart" in reason
    assert _ledger(fixture) == before

    _confirm_fleet(fixture.state_dir)
    code, payload = fixture.run(fixture.shas["b"])

    assert code == 0, payload
    assert payload["state"] == "verified"
    assert _row(fixture, f"activate:{fixture.shas['b']}")[0] == "verified"
    assert _row(fixture, "left")[0] == "ambiguous"
    assert fixture.kicks == []


def test_an_intent_going_in_flight_at_the_claim_refuses_the_reattempt(
    fixture: Fixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Merger correction 39987817 P2: the daemon binds its applier lease
    only after the OS spawn, so an intent can go ``intended`` between
    the pre-checks and the re-attempt's own lease registration. The
    in-flight check re-runs under the claim: the re-attempt refuses,
    ACTIVE and its intent are unchanged, and its lease is exited."""

    _activate(fixture, "a")
    _intent(fixture, "b", "rolled_back")
    original = ProcessRegistry.register

    def register(self: ProcessRegistry, request: ProcessLeaseInput) -> object:
        lease = original(self, request)
        _intent(fixture, "c", "intended")
        return lease

    monkeypatch.setattr(ProcessRegistry, "register", register)
    _run_from(fixture, monkeypatch, "b", lambda: fixture.kicks.append("kick"))

    code, payload = fixture.run(fixture.shas["b"])

    assert code == 1
    assert payload["state"] == "refused"
    reason = str(payload["reason"])
    assert "another merge activation is in flight" in reason
    assert "rerun this same command" in reason
    assert fixture.kicks == []
    assert _active_sha(fixture) == fixture.shas["a"]
    assert _row(fixture, f"activate:{fixture.shas['b']}") == (
        "rolled_back",
        "applier:prior",
    )
    database = fixture.database()
    try:
        registry = ProcessRegistry(database, EventStore(database))
        assert registry.active() == ()
        assert (
            database.scalar(
                "SELECT state FROM process_leases WHERE kind = 'runtime_applier'"
            )
            == "stopped"
        )
        assert (
            database.scalar(
                "SELECT COUNT(*) FROM activation_applies "
                "WHERE apply_id NOT LIKE 'activate:%'"
            )
            == 0
        )
    finally:
        database.close()


def _raise_notice(fixture: Fixture, name: str) -> str | None:
    """What the post-merge advance does as it settles the intent ambiguous."""

    from hermes_orchestrator.activation_notice import raise_ambiguous_activation_in
    from hermes_orchestrator.operator_decisions import OperatorDecisions

    database = fixture.database()
    try:
        with database.transaction() as connection:
            return raise_ambiguous_activation_in(
                connection,
                OperatorDecisions(database),
                EventStore(database),
                merge_sha=fixture.shas[name],
                reason="applier claim never completed",
            )
    finally:
        database.close()


def _notices(fixture: Fixture) -> list[tuple[str, str]]:
    database = fixture.database()
    try:
        return [
            (str(row["request_key"]), str(row["status"]))
            for row in database.execute(
                "SELECT request_key, status FROM operator_decisions "
                "WHERE category = 'activation_ambiguous' ORDER BY recorded_at"
            ).fetchall()
        ]
    finally:
        database.close()



def _ambiguous(fixture: Fixture) -> list[dict[str, object]]:
    from hermes_orchestrator.activation_notice import ambiguous_activations

    database = fixture.database()
    try:
        return ambiguous_activations(database)
    finally:
        database.close()


def test_an_ambiguous_activation_stays_surfaced_until_a_reattempt_verifies(
    fixture: Fixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """INFRA-613: the ambiguous intent is listed (what ``status`` and
    ``explain`` read) with its notice and the one re-attempt; a second
    raise is a no-op; a refused re-attempt leaves both as they are; a
    verified re-attempt withdraws the notice and clears the listing."""

    sha = fixture.shas["b"]
    _activate(fixture, "a")
    _intent(fixture, "b", "ambiguous")
    decision_id = _raise_notice(fixture, "b")
    assert decision_id is not None
    assert _raise_notice(fixture, "b") is None  # raised once, never again
    assert _notices(fixture) == [(f"activation_ambiguous:{sha}", "pending")]
    [item] = _ambiguous(fixture)
    assert item["merge_sha"] == sha
    assert item["reason"] == "applier:prior"
    assert item["decision_id"] == decision_id
    assert str(item["clearing_command"]).endswith(
        f"runtime-activate --apply --merge-sha {sha}"
    )

    # A refused re-attempt (wrong checkout) touches neither.
    _run_from(fixture, monkeypatch, "a", lambda: fixture.kicks.append("kick"))
    code, refused = fixture.run(sha)
    assert code == 1 and refused["state"] == "refused"
    assert _notices(fixture) == [(f"activation_ambiguous:{sha}", "pending")]

    def kickstart() -> None:
        fixture.kicks.append("kick")
        _confirm_fleet(fixture.state_dir)

    _run_from(fixture, monkeypatch, "b", kickstart)
    code, result = fixture.run(sha)
    assert code == 0, result
    assert result["state"] == "verified"
    # Harness-withdrawn: pending -> rejected, actor harness.
    assert _notices(fixture) == [(f"activation_ambiguous:{sha}", "rejected")]
    assert _ambiguous(fixture) == []


def _answer_notice(fixture: Fixture) -> None:
    from hermes_orchestrator.operator_decisions import OperatorDecisions

    database = fixture.database()
    try:
        [decision_id] = [
            str(row["decision_id"])
            for row in database.execute(
                "SELECT decision_id FROM operator_decisions WHERE category = "
                "'activation_ambiguous' AND status = 'pending'"
            ).fetchall()
        ]
        OperatorDecisions(database).resolve(
            decision_id,
            status="approved",
            answer="will re-attempt",
            source_message="operator",
        )
    finally:
        database.close()


def test_an_ambiguous_reattempt_settles_the_intent_and_raises_the_notice(
    fixture: Fixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """INFRA-613 F2: a re-attempt whose own apply ends ``ambiguous``
    (neither the target nor the restored runtime proves healthy) settles
    the intent ``ambiguous`` through the settle CAS, which raises the
    notice. A second ambiguous re-attempt while it is pending adds
    nothing; one after it was answered raises a new one."""

    sha = fixture.shas["b"]
    _activate(fixture, "a")
    _intent(fixture, "b", "rolled_back")
    # Neither restart ever journals a healthy start.
    _run_from(fixture, monkeypatch, "b", lambda: fixture.kicks.append("kick"))

    code, payload = fixture.run(sha)

    assert code == 1
    assert payload["applier_state"] == "ambiguous"
    assert payload["intent_settled"] is True
    state, reason = _row(fixture, f"activate:{sha}")
    assert state == "ambiguous"
    assert reason == f"reattempt:applier:{payload['apply_id']}"
    assert _notices(fixture) == [(f"activation_ambiguous:{sha}", "pending")]
    [item] = _ambiguous(fixture)
    assert item["merge_sha"] == sha

    # Again while the notice is pending: ambiguous -> ambiguous, no new row.
    code, again = fixture.run(sha)
    assert code == 1 and again["intent_settled"] is True
    assert again["apply_id"] != payload["apply_id"]
    assert _notices(fixture) == [(f"activation_ambiguous:{sha}", "pending")]

    # Answered, then ambiguous once more: a new notice for the new outcome.
    _answer_notice(fixture)
    code, third = fixture.run(sha)
    assert code == 1 and third["intent_settled"] is True
    assert _notices(fixture) == [
        (f"activation_ambiguous:{sha}", "approved"),
        (f"activation_ambiguous:{sha}", "pending"),
    ]


def test_a_refused_reattempt_apply_leaves_the_intent_and_raises_nothing(
    fixture: Fixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A rolled-back re-attempt is not ambiguous: no notice is raised."""

    sha = fixture.shas["b"]
    _activate(fixture, "a")
    _intent(fixture, "b", "rolled_back")
    kicks: list[int] = []

    def kickstart() -> None:
        kicks.append(1)
        if len(kicks) == 2:
            _confirm_fleet(fixture.state_dir)

    _run_from(fixture, monkeypatch, "b", kickstart)
    code, payload = fixture.run(sha)
    assert code == 1
    assert payload["state"] == "rolled_back"
    assert _notices(fixture) == []


@pytest.mark.parametrize("failure", ["refused", "integrity"])
def test_a_failing_notice_never_blocks_the_settle(
    fixture: Fixture, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    """INFRA-613 F7: ``settle_merge_intent``'s notice write sits in a
    SAVEPOINT; its failure never undoes the intent's state change."""

    import sqlite3

    from hermes_orchestrator.activation import settle_merge_intent
    from hermes_orchestrator.operator_decisions import (
        DecisionRefused,
        OperatorDecisions,
    )

    def broken(self, connection, request):  # type: ignore[no-untyped-def]
        if failure == "refused":
            raise DecisionRefused("inbox refused")
        raise sqlite3.IntegrityError("UNIQUE constraint failed")

    monkeypatch.setattr(OperatorDecisions, "raise_request_in", broken)
    _intent(fixture, "b", "rolled_back")
    database = fixture.database()
    try:
        assert settle_merge_intent(
            database,
            EventStore(database),
            fixture.shas["b"],
            expected_state="rolled_back",
            state="ambiguous",
            reason="reattempt:applier:x",
        )
    finally:
        database.close()
    assert _row(fixture, f"activate:{fixture.shas['b']}") == (
        "ambiguous",
        "reattempt:applier:x",
    )
    assert _notices(fixture) == []


def test_only_the_active_merge_itself_is_dropped_from_the_listing(
    fixture: Fixture,
) -> None:
    """INFRA-613 F4: the listing (what ``status``/``explain`` read) drops
    only the intent whose merge IS the active generation; an ancestor is
    cleared durably by the verified merge that contains it (see
    ``test_a_verified_reattempt_settles_the_ambiguous_merge_it_contains``),
    never by a read-time git probe."""

    from hermes_orchestrator.activation_notice import ambiguous_activations

    _activate(fixture, "a")
    for name in ("a", "b", "c"):
        _intent(fixture, name, "ambiguous")

    def listed() -> set[str]:
        database = fixture.database()
        try:
            return {str(item["merge_sha"]) for item in ambiguous_activations(database)}
        finally:
            database.close()

    shas = fixture.shas
    assert listed() == {shas["b"], shas["c"]}
    _activate(fixture, "b")
    assert listed() == {shas["a"], shas["c"]}


def _auto_resolved(fixture: Fixture) -> list[dict[str, object]]:
    database = fixture.database()
    try:
        return [
            json.loads(str(row["payload_json"]))
            for row in database.execute(
                "SELECT payload_json FROM events WHERE event_type = "
                "'operator_decision.auto_resolved' ORDER BY sequence"
            ).fetchall()
        ]
    finally:
        database.close()


def test_a_verified_reattempt_settles_the_ambiguous_merge_it_contains(
    fixture: Fixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """INFRA-613 F4: B descends from A. A's intent is ``ambiguous`` with a
    pending notice; a verified re-attempt of B settles A ``verified`` and
    withdraws its notice (with an ``auto_resolved`` receipt) in the same
    transaction. C, a sibling B does not contain, stays ambiguous."""

    shas = fixture.shas
    _activate(fixture, "a")
    _intent(fixture, "a", "ambiguous")
    _intent(fixture, "c", "ambiguous")
    assert _raise_notice(fixture, "a") is not None
    _intent(fixture, "b", "rolled_back")

    def kickstart() -> None:
        fixture.kicks.append("kick")
        _confirm_fleet(fixture.state_dir)

    _run_from(fixture, monkeypatch, "b", kickstart)
    code, payload = fixture.run(shas["b"])
    assert code == 0, payload
    assert payload["state"] == "verified"

    state, reason = _row(fixture, f"activate:{shas['a']}")
    assert state == "verified"
    assert reason == f"contained in verified activation of {shas['b'][:12]}"
    assert _row(fixture, f"activate:{shas['c']}")[0] == "ambiguous"
    assert _notices(fixture) == [(f"activation_ambiguous:{shas['a']}", "rejected")]
    [receipt] = _auto_resolved(fixture)
    assert receipt["reason"] == "contained_in_verified_activation"
    assert receipt["status"] == "rejected"
    assert {str(item["merge_sha"]) for item in _ambiguous(fixture)} == {shas["c"]}
