"""INFRA-495: ``start-lane --lane review`` seats a Reviewer that is woken.

Both live projects refused the managed Reviewer launch, one refusal each:

* pr2: ``CmuxBindingConflict: only a resolved Claude lead prompt or a
  materialized role-package instructions file may extend a classic seat``
* AO: ``LaunchPackageError: role 'merger' bound to runtime 'claude-code',
  which this launch boundary cannot drive``

Both came from one root: ``CmuxLeadSeater`` looked the seat's role package
up by the seat cell's WORKER generation, while a Reviewer's merger package
is bound under its reviewer CHANNEL generation. AO's worker generation
happened to name an old merger package (and ``merger`` on ``claude-code``
was not materializable); pr2's named none, so the launch fell back to the
``claude-merger.md`` prompt file, which the classic command grammar does
not admit.

Every test here drives the REAL entry point (``cli.main start-lane``)
through the REAL composition (``_open_rotation_collaborators`` and
``_review_seat_lane_recovery``, the real ``CmuxLeadSeater``, the real
``ChannelLauncher``, the real role-package store and binder). Only the
process seams are doubles: the cmux CLI (``FakePort``), the ``claude auth
status`` probe and the ``ps`` liveness probe. The two project shapes are
the two live ones, built with the real ``reviewer-seat`` commands the
operator ran by hand.
"""

from __future__ import annotations

import asyncio
import json
import re
import tempfile
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

import hermes_orchestrator.cli as cli_module
import hermes_orchestrator.review_seat_lane as lane_module
from hermes_orchestrator.agent_seat_port import SeatPacket, SeatRef
from hermes_orchestrator.channel_hub import (
    ChannelCapabilities,
    ChannelHub,
    ChannelLauncher,
)
from hermes_orchestrator.claude_seat_adapter import ClaudeCodeSeatAdapter
from hermes_orchestrator.cmux import CmuxSurfaceRef
from hermes_orchestrator.cmux_surfaces import CmuxSurfaceBindings
from hermes_orchestrator.config import load_settings
from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventStore
from hermes_orchestrator.hook_install import HookCommandSet, HookInstaller
from hermes_orchestrator.profiles import ProfileHealth
from hermes_orchestrator.project_teams import ProjectTeamService
from hermes_orchestrator.reviewer_seats import (
    ReviewerSeatRegistry,
    reviewer_seat_cell_id,
)
from hermes_orchestrator.role_packages import RolePackageStore
from hermes_orchestrator.runtime import resolve_prompt_file
from hermes_orchestrator.seat_packages import SeatPackageBinder
from tests.test_channel_hub import Sidecar
from tests.test_cli import invoke
from tests.test_cmux_surfaces import (
    FakePort,
    FakeTrustTrigger,
    TrustVerdict,
    _classic_acknowledger,
)

AO = "agent-orchestration"
PR2 = "pr2-reboot"
NOW_ISO = datetime(2026, 9, 23, 0, 1, tzinfo=UTC).isoformat()
MODEL = "opus"

#: project -> (builder cell, builder session, builder alias,
#: hand-launched reviewer alias)
PROJECTS = {
    AO: (
        "cell-ao-builder",
        "b0b0b0b0-0000-4000-8000-00000000a495",
        "max-a",
        "max-e",
    ),
    PR2: (
        "cell-pr2-builder",
        "b0b0b0b0-0000-4000-8000-00000000b495",
        "max-d",
        "max-b",
    ),
}
HAND_SESSION = "5e5510a1-0000-4000-8000-000000000495"
HAND_SESSION_2 = "5e5510a1-0000-4000-8000-000000001495"
PANE = CmuxSurfaceRef(
    workspace_uuid="49549549-5495-4495-8495-495495495495",
    surface_uuid="59559559-5595-4595-8595-595595595595",
)
NEXT_PANE = CmuxSurfaceRef(
    workspace_uuid="49549549-5495-4495-8495-495495495496",
    surface_uuid="59559559-5595-4595-8595-595595595596",
)
REBOOT_PANE = CmuxSurfaceRef(
    workspace_uuid="49549549-5495-4495-8495-495495495497",
    surface_uuid="59559559-5595-4595-8595-595595595597",
)
ALIASES = ("max-a", "max-b", "max-c", "max-d", "max-e")

_ROLES = f"""\
version: 2
templates:
  orchestrator:
    kind: orchestrator
    purpose: Global portfolio orchestrator
    runtime: hermes
    model: gpt-5.6-sol
    visible_panel: true
    role_package: portfolio-orchestrator-v1
    wake_route: orchestrator-surface
  implementer:
    kind: implementer
    purpose: Project lead
    runtime: claude-code
    model: {MODEL}
    visible_panel: true
    role_package: project-implementer-v1
    wake_route: channel
  claude-merger:
    kind: merger
    purpose: Bounded merger/reviewer on Claude Code
    runtime: claude-code
    model: {MODEL}
    visible_panel: true
    role_package: bounded-merger-v1
    wake_route: none
defaults:
  implementer: implementer
  merger: claude-merger
assignments:
  - project: null
    role: orchestrator
    required: true
    lane_role: orchestrator
  - project: {AO}
    role: implementer
    required: true
    lane_role: development
  - project: {AO}
    role: claude-merger
    required: true
    lane_role: merger
  - project: {PR2}
    role: implementer
    required: true
    lane_role: development
  - project: {PR2}
    role: claude-merger
    required: true
    lane_role: merger
"""


# -- the host --------------------------------------------------------------


class Host:
    """One configured repo root + state dir, the shared fake cmux port,
    and the liveness answers the ``ps`` probe double gives."""

    def __init__(self, tmp_path: Path) -> None:
        self.root = tmp_path / "root"
        self.state_dir = tmp_path / "state"
        self.port = FakePort(next_refs=[PANE])
        self.alive: set[str] = set()
        #: A channel-trust confirmer to compose (``None``: none), so a
        #: test can drive the provider-session receipt path.
        self.trust: object | None = None
        config = self.root / "config"
        config.mkdir(parents=True)
        self.state_dir.mkdir()
        projects = "projects:\n"
        for index, key in enumerate(PROJECTS):
            repo = self.state_dir / f"repo-{index}"
            repo.mkdir()
            projects += (
                f"  {key}:\n"
                "    linear_team: infrastructure\n"
                f"    repo_path: {repo}\n"
                "    integration_branch: main\n"
                f"    github_repo: acme/{key}\n"
                "    ci: none\n"
            )
        (config / "projects.yaml").write_text(projects, encoding="utf-8")
        (config / "policies.yaml").write_text("mode: observe\n", encoding="utf-8")
        (config / "cmux.yaml").write_text(
            "cli:\n  - /usr/bin/false\n", encoding="utf-8"
        )
        (config / "roles.yaml").write_text(_ROLES, encoding="utf-8")
        self.profile_dirs = {alias: tmp_path / f".claude-{alias}" for alias in ALIASES}
        (config / "profiles.yaml").write_text(
            "profiles:\n"
            + "".join(
                f"  - alias: {alias}\n    config_dir: {directory}\n"
                for alias, directory in self.profile_dirs.items()
            ),
            encoding="utf-8",
        )
        for directory in self.profile_dirs.values():
            directory.mkdir(parents=True)
        base = "/state/bin/hermes-orchestrator --repo-root /repo --state-dir /state"
        # The review gate ``start-lane --lane review`` pre-proves: a host
        # that has run ``hooks-install``.
        HookInstaller(
            profiles=self.profile_dirs,
            managed=True,
            commands=HookCommandSet(
                stop=f"{base} stop-callback",
                subagent_stop=f"{base} child-stop",
                child_start=f"{base} child-start",
                subagent_gate=f"{base} subagent-gate --freeze-dir /state/freezes",
                resume_gate=f"{base} resume-gate",
                cmux_hook=base,
            ),
        ).install()
        prompts = self.root / "prompts"
        prompts.mkdir()
        source = Path(__file__).parent.parent / "prompts"
        for name in ("claude-merger.md", "review-contract.md"):
            (prompts / name).write_text(
                (source / name).read_text(encoding="utf-8"), encoding="utf-8"
            )
        (prompts / "claude-lead.md").write_text("# claude-lead.md\n", encoding="utf-8")
        # The harness-control sidecar build and Node binary the REAL
        # ``ChannelLauncher`` requires on disk; nothing ever executes them.
        self.sidecar_entry = tmp_path / "sidecar" / "index.js"
        self.sidecar_entry.parent.mkdir()
        self.sidecar_entry.write_text("// sidecar\n", encoding="utf-8")
        self.node = tmp_path / "node"
        self.node.write_text("", encoding="utf-8")

    def arguments(self, *rest: str) -> list[str]:
        return [
            "--repo-root",
            str(self.root),
            "--state-dir",
            str(self.state_dir),
            *rest,
        ]

    def run(self, *rest: str) -> tuple[int, dict[str, Any], str]:
        result = invoke(self.arguments(*rest, "--json"))
        try:
            payload = json.loads(result.stdout)
        except ValueError:
            payload = {}
        return result.exit_code, payload, result.output + result.stderr

    def open(self) -> Database:
        return Database.open(self.state_dir / "state.db")


def _install_process_seams(monkeypatch: pytest.MonkeyPatch, host: Host) -> None:
    """Fake ONLY the process seams -- the cmux CLI client, the ``claude
    auth status`` probe, the ``ps`` liveness probe -- plus the Node
    binary lookup; never the composition itself."""

    monkeypatch.setattr(cli_module, "CmuxCliAdapter", lambda *a, **k: host.port)

    def _eligible(self: object, alias: str) -> ProfileHealth:
        return ProfileHealth(
            profile_alias=alias,
            eligible=True,
            reason="eligible",
            last_checked_at=datetime.now(UTC),
        )

    monkeypatch.setattr(cli_module.ClaudeProfileProbe, "check", _eligible)

    def _channel_collaborators(**kwargs: Any) -> tuple[ChannelLauncher, Any]:
        # The REAL launcher (config + capability under the state dir);
        # the trust confirmer is a double (``host.trust``), because
        # nothing here drives a real dialog.
        return (
            ChannelLauncher(
                state_dir=host.state_dir,
                capabilities=ChannelCapabilities(
                    database=kwargs["database"], state_dir=host.state_dir
                ),
                sidecar_entry=host.sidecar_entry,
                node_binary=host.node,
            ),
            host.trust,
        )

    monkeypatch.setattr(
        cli_module, "build_channel_collaborators", _channel_collaborators
    )
    monkeypatch.setattr(
        "hermes_orchestrator.attribution_source._active_git_sha", lambda _: "a" * 40
    )
    monkeypatch.setattr(
        lane_module,
        "managed_claude_worker_alive",
        lambda session_id: session_id in host.alive,
    )


@pytest.fixture
def host(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Host:
    built = Host(tmp_path)
    _install_process_seams(monkeypatch, built)
    return built


# -- the two live shapes, through the operator's own commands ---------------


def _seed_builder(host: Host, project: str) -> None:
    cell, session, alias, _reviewer = PROJECTS[project]
    database = host.open()
    try:
        with database.transaction() as connection:
            connection.execute(
                "INSERT INTO project_cells(cell_id, project_key, state, "
                "profile_alias, session_id, created_at, updated_at, lane_role) "
                "VALUES (?, ?, 'active', ?, ?, ?, ?, 'development')",
                (cell, project, alias, session, NOW_ISO, NOW_ISO),
            )
            connection.execute(
                "INSERT INTO worker_bindings(binding_id, cell_id, generation, "
                "session_id, profile_alias, state, bound_at) "
                "VALUES (?, ?, 1, ?, ?, 'active', ?)",
                (f"wb-{cell}-1", cell, session, alias, NOW_ISO),
            )
            connection.execute(
                "INSERT INTO profile_leases(profile_alias, project_key, state, "
                "acquired_at, lane_role) VALUES (?, ?, 'active', ?, 'development')",
                (alias, project, NOW_ISO),
            )
            # The durable capacity evidence the pool fails closed on
            # (INFRA-205): every alias is attested available.
            for profile in ALIASES:
                connection.execute(
                    "INSERT INTO profile_capacity_observations(profile_alias, "
                    "model, state, source, observed_at, resets_at) VALUES "
                    "(?, 'fable', 'available', 'operator_attestation', ?, NULL)",
                    (profile, datetime.now(UTC).isoformat()),
                )
        settings = load_settings(host.root, host.state_dir)
        store = RolePackageStore(database)
        teams = ProjectTeamService(
            database,
            merger_binding=lambda key: settings.roles.resolve(key, "merger"),
            package_binder=SeatPackageBinder(
                store, settings=settings, prompt_resolver=resolve_prompt_file
            ),
        )
        team = teams.reserve(project, repo_path="/repo", integration_branch="main")
        teams.bind_fable(
            project,
            expected_generation=team.generation,
            cell_id=cell,
            session_id=session,
            profile_alias=alias,
        )
    finally:
        database.close()


def _reviewer_seat(host: Host, *rest: str) -> None:
    code, payload, output = host.run("reviewer-seat", *rest)
    assert code == 0, output
    assert "error" not in payload, payload


def _register_leaving_channel_stale(
    host: Host,
    project: str,
    *,
    session: str,
    profile: str,
    expected_generation: int,
) -> None:
    """The worker-binding half only of ``reviewer-seat register``,
    through :class:`~hermes_orchestrator.reviewer_seats.
    ReviewerSeatRegistry` directly rather than the ``reviewer-seat``
    CLI.

    INFRA-494 made ``register`` rebind a stale, seat-routed reviewer
    channel onto the newly registered session in the SAME transaction,
    which is the whole point of that fix -- but ``seed_pr2_shape``'s one
    job is a channel that DELIBERATELY stayed on the old session after
    a hand re-registration (the exact pre-INFRA-494 shape both live
    ``reviewer-seat register`` incidents, INFRA-494 and INFRA-495, were
    filed against). The CLI entry point can no longer reach that shape
    -- INFRA-494 closes it -- so this reproduces it the way it can still
    genuinely occur: an operator who re-registers by calling the
    registry directly (a script, a REPL, an older client), never
    through ``reviewer-seat register --project ...``.
    """

    database = host.open()
    try:
        registry = ReviewerSeatRegistry(database, EventStore(database))
        registry.register(
            project,
            session_id=session,
            profile_alias=profile,
            expected_generation=expected_generation,
        )
    finally:
        database.close()


def seed_ao_shape(host: Host) -> None:
    """AO's live shape: a hand-launched Reviewer registered and bound, so
    the seat cell's ACTIVE worker generation is also a key a merger
    package is bound under (``seat_package_bindings`` at (seat, 1))."""

    _seed_builder(host, AO)
    reviewer = PROJECTS[AO][3]
    _reviewer_seat(
        host,
        "register",
        "--project",
        AO,
        "--session",
        HAND_SESSION,
        "--profile",
        reviewer,
    )
    _reviewer_seat(
        host,
        "bind",
        "--project",
        AO,
        "--session",
        HAND_SESSION,
        "--expected-generation",
        "1",
    )


def seed_pr2_shape(host: Host) -> None:
    """pr2's live shape: the hand-launched Reviewer was restarted and
    re-registered (worker generation 2) while the channel -- and so every
    merger package binding -- stayed keyed elsewhere: no package is bound
    at (seat, active worker generation).

    INFRA-494: ``reviewer-seat register`` now rebinds a stale, seat-
    routed channel onto the replacement session itself, so this
    channel-stays-behind shape can no longer be reached through the CLI
    command -- the second registration below goes through
    :class:`ReviewerSeatRegistry` directly instead
    (:func:`_register_leaving_channel_stale`), the one remaining way an
    operator can still produce it (a script or a REPL calling the
    registry, never the CLI)."""

    _seed_builder(host, PR2)
    reviewer = PROJECTS[PR2][3]
    _reviewer_seat(
        host,
        "register",
        "--project",
        PR2,
        "--session",
        HAND_SESSION,
        "--profile",
        reviewer,
    )
    _reviewer_seat(
        host,
        "bind",
        "--project",
        PR2,
        "--session",
        HAND_SESSION,
        "--expected-generation",
        "1",
    )
    _register_leaving_channel_stale(
        host,
        PR2,
        session=HAND_SESSION_2,
        profile=reviewer,
        expected_generation=1,
    )


SHAPES = {AO: seed_ao_shape, PR2: seed_pr2_shape}


def _package_at(database: Database, seat: str, generation: int) -> str | None:
    row = database.execute(
        "SELECT content_hash FROM seat_package_bindings "
        "WHERE seat_id = ? AND generation = ?",
        (seat, generation),
    ).fetchone()
    return None if row is None else str(row["content_hash"])


def _active_worker(database: Database, seat: str) -> tuple[int, str, str]:
    row = database.execute(
        "SELECT generation, session_id, profile_alias FROM worker_bindings "
        "WHERE cell_id = ? AND state = 'active'",
        (seat,),
    ).fetchone()
    return int(row["generation"]), str(row["session_id"]), str(row["profile_alias"])


def everything(database: Database) -> dict[str, list[tuple[Any, ...]]]:
    tables = [
        str(row["name"])
        for row in database.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' "
            "AND name NOT LIKE 'sqlite_%' ORDER BY name"
        ).fetchall()
    ]
    return {
        table: [
            tuple(row)
            for row in database.execute(f'SELECT * FROM "{table}" ORDER BY rowid')
        ]
        for table in tables
    }


def _snapshot(host: Host) -> dict[str, list[tuple[Any, ...]]]:
    database = host.open()
    try:
        return everything(database)
    finally:
        database.close()


# -- the shapes reproduce the two live refusals -----------------------------


@pytest.mark.parametrize("project", [AO, PR2])
def test_the_seeded_shapes_are_the_live_keys(host: Host, project: str) -> None:
    """The precondition of both refusals, read back from durable state:
    AO's worker generation names a merger package, pr2's names none."""

    SHAPES[project](host)
    seat = reviewer_seat_cell_id(project)
    database = host.open()
    try:
        generation, _session, _alias = _active_worker(database, seat)
        bound = _package_at(database, seat, generation)
    finally:
        database.close()
    if project == AO:
        assert generation == 1 and bound is not None
    else:
        assert generation == 2 and bound is None


# -- state change: a fresh managed Reviewer on its materialized package -----


_COMMAND = re.compile(
    r"^claude --session-id (?P<session>[0-9a-f-]{36}) "
    r"--dangerously-skip-permissions --model (?P<model>\S+) "
    r"--append-system-prompt-file (?P<prompt>\S+) "
    r"--mcp-config (?P<config>\S+) "
    r"--dangerously-load-development-channels server:harness-control$"
)


@pytest.mark.parametrize("project", [AO, PR2])
def test_start_lane_review_launches_the_bound_merger_package(
    host: Host, project: str
) -> None:
    """``start-lane --lane review`` launches a FRESH Reviewer whose pane
    command carries the materialized merger package -- the exact snapshot
    the registration then binds to the new channel generation -- plus the
    harness-control channel, and registers it."""

    SHAPES[project](host)
    seat = reviewer_seat_cell_id(project)

    code, payload, output = host.run(
        "start-lane", "--project", project, "--lane", "review"
    )

    assert code == 0, output
    assert payload["status"] == "relaunched", payload
    session = str(payload["session"])
    assert session not in (HAND_SESSION, HAND_SESSION_2)
    assert payload["profile"] != PROJECTS[project][2]  # never the Builder's
    assert len(host.port.created) == 1
    created = host.port.created[0]
    match = _COMMAND.fullmatch(str(created["command"]))
    assert match is not None, created["command"]
    assert match["session"] == session
    assert match["model"] == MODEL
    database = host.open()
    try:
        generation, active_session, alias = _active_worker(database, seat)
        channel = database.execute(
            "SELECT thread_id, generation, state, model_verified_at "
            "FROM reviewer_channels WHERE project_key = ?",
            (project,),
        ).fetchone()
        bound = _package_at(database, seat, int(channel["generation"]))
        managed = database.execute(
            "SELECT COUNT(*) AS n FROM managed_launches m "
            "JOIN cmux_surface_bindings b ON b.cell_id = m.cell_id "
            "AND b.session_id = m.session_id AND b.generation = m.generation "
            "WHERE b.cell_id = ? AND b.session_id = ? AND b.state = 'active' "
            "AND b.lane_role = 'review'",
            (seat, session),
        ).fetchone()["n"]
    finally:
        database.close()
    assert (active_session, alias) == (session, payload["profile"])
    assert channel["thread_id"] == seat and channel["state"] == "ready"
    assert channel["model_verified_at"] is not None
    # Launched == bound: the instructions file the pane appends is the
    # content-addressed file of the package the channel generation binds.
    assert bound is not None
    prompt = Path(match["prompt"])
    assert prompt == host.state_dir / "packages" / bound / "instructions.md"
    merger_prompt = (host.root / "prompts" / "claude-merger.md").read_text(
        encoding="utf-8"
    )
    assert merger_prompt.strip().splitlines()[0] in prompt.read_text(encoding="utf-8")
    assert Path(match["config"]) == host.state_dir / "channels" / f"{session}.mcp.json"
    assert managed == 1
    assert created["env"]["HARNESS_LANE_ROLE"] == "review"
    assert generation >= 2


# -- the wake: a dispatched packet reaches the seat over its channel --------


async def _register_and_receive(
    host: Host, project: str, session: str
) -> tuple[dict[str, Any], str]:
    """Stand in for the launched seat's harness-control sidecar: connect
    with EXACTLY the identity and capability the managed launch wrote to
    its channel config, then dispatch a review packet to the seat through
    the real ``ClaudeCodeSeatAdapter`` and let the real hub push it."""

    config = json.loads(
        (host.state_dir / "channels" / f"{session}.mcp.json").read_text(
            encoding="utf-8"
        )
    )
    env = config["mcpServers"]["harness-control"]["env"]
    capability = Path(env["HARNESS_CONTROL_CAPABILITY_FILE"]).read_text(
        encoding="ascii"
    )
    database = host.open()
    try:
        events = EventStore(database)
        with tempfile.TemporaryDirectory() as short:
            hub = ChannelHub(
                database=database,
                bindings=CmuxSurfaceBindings(database=database, events=events),
                capabilities=ChannelCapabilities(
                    database=database, state_dir=host.state_dir
                ),
                socket_path=Path(short) / "hub.sock",
            )
            await hub.start()
            try:
                sidecar = await Sidecar.connect(hub.socket_path)
                await sidecar.send(
                    {
                        "op": "register",
                        "proto": 1,
                        "project": env["HARNESS_CONTROL_PROJECT"],
                        "cell_id": env["HARNESS_CONTROL_CELL"],
                        "session_id": env["HARNESS_CONTROL_SESSION"],
                        "profile": env["HARNESS_CONTROL_PROFILE"],
                        "generation": int(env["HARNESS_CONTROL_GENERATION"]),
                        "capability": capability,
                    }
                )
                assert await sidecar.receive() == {"op": "registered", "proto": 1}
                seat = reviewer_seat_cell_id(project)
                generation, active_session, _alias = _active_worker(database, seat)
                ref = SeatRef(
                    runtime="claude-code",
                    project_key=project,
                    role="merger",
                    seat_id=seat,
                    generation=generation,
                    session_id=active_session,
                )
                packet_id = ClaudeCodeSeatAdapter(database, events).deliver(
                    ref,
                    SeatPacket(
                        packet_type="review",
                        subject_ref=ref,
                        body="review candidate",
                        dispatch_key="4" * 40,
                        subject=f"wake:{project}:evt-495",
                    ),
                )
                published = await hub.publish_pending()
                assert published == (f"HARNESS_PACKET_READY {packet_id}",)
                event = await sidecar.receive()
                await sidecar.close()
            finally:
                await hub.stop()
    finally:
        database.close()
    return event, packet_id


@pytest.mark.parametrize("project", [AO, PR2])
def test_a_managed_reviewer_is_woken_by_its_dispatched_packet(
    host: Host, project: str
) -> None:
    """The acceptance: the Reviewer ``start-lane`` seated receives its
    dispatched packet as a ``HARNESS_PACKET_READY`` channel push -- no
    pane typing by anyone, and no new watcher."""

    SHAPES[project](host)
    code, payload, output = host.run(
        "start-lane", "--project", project, "--lane", "review"
    )
    assert code == 0, output
    session = str(payload["session"])

    event, packet_id = asyncio.run(_register_and_receive(host, project, session))

    assert event["op"] == "event"
    assert event["kind"] == "HARNESS_PACKET_READY"
    assert event["packet_id"] == packet_id
    assert event["session_id"] == session
    # Nothing was typed into the pane: no adoption probe, no envelope.
    assert host.port.probed == []
    assert host.port.probe_nonces == []


# -- refusal: typed reason, zero writes --------------------------------------


@pytest.mark.parametrize("project", [AO, PR2])
def test_an_unlaunchable_merger_package_is_refused_with_zero_writes(
    host: Host, project: str
) -> None:
    """A merger package that cannot be materialized (here: its immutable
    instructions file was rewritten on disk) refuses BEFORE the lease,
    the launch and every row, with the typed ``LaunchPackageError``
    reason in the detail and a nonzero exit."""

    SHAPES[project](host)
    database = host.open()
    try:
        settings = load_settings(host.root, host.state_dir)
        snapshot = SeatPackageBinder(
            RolePackageStore(database),
            settings=settings,
            prompt_resolver=resolve_prompt_file,
        ).preview_snapshot(project, "merger")
    finally:
        database.close()
    assert snapshot is not None
    tampered = host.state_dir / "packages" / snapshot.content_hash / "instructions.md"
    tampered.parent.mkdir(parents=True)
    tampered.write_text("not the merger package\n", encoding="utf-8")
    before = _snapshot(host)

    code, payload, output = host.run(
        "start-lane", "--project", project, "--lane", "review"
    )

    assert code == 1, output
    assert payload["status"] == "launch_package_refused", payload
    assert str(payload["detail"]).startswith("materialized_package_tampered:")
    assert "Traceback" not in output
    assert host.port.created == []
    assert _snapshot(host) == before


# -- replay and crash mid-launch ---------------------------------------------


@pytest.mark.parametrize("project", [AO, PR2])
def test_a_crash_between_launch_and_registration_converges_on_one_reviewer(
    host: Host, project: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A crash after the workspace launched but before the registration
    transaction: the next ``start-lane`` reuses the SAME launched session
    and pane (no second workspace), registers it and binds the package it
    was launched on; a third run is a zero-write ``seat_alive``."""

    SHAPES[project](host)
    seat = reviewer_seat_cell_id(project)
    real_install = lane_module.ReviewSeatRecovery._install

    def _crash(*_args: Any, **_kwargs: Any) -> Any:
        raise RuntimeError("process died before the registration committed")

    monkeypatch.setattr(lane_module.ReviewSeatRecovery, "_install", _crash)
    with pytest.raises(RuntimeError, match="process died"):
        invoke(host.arguments("start-lane", "--project", project, "--lane", "review"))
    assert len(host.port.created) == 1
    launched = _COMMAND.fullmatch(str(host.port.created[0]["command"]))
    assert launched is not None
    session = launched["session"]
    database = host.open()
    try:
        _generation, registered, _alias = _active_worker(database, seat)
    finally:
        database.close()
    assert registered != session  # the crash left it unregistered

    monkeypatch.setattr(lane_module.ReviewSeatRecovery, "_install", real_install)
    host.alive.add(session)  # the launched Reviewer is still running
    code, payload, output = host.run(
        "start-lane", "--project", project, "--lane", "review"
    )

    assert code == 0, output
    assert payload["status"] == "relaunched", payload
    assert payload["session"] == session
    assert len(host.port.created) == 1  # reused, never a second workspace
    database = host.open()
    try:
        _generation, registered, _alias = _active_worker(database, seat)
        channel_generation = int(
            database.execute(
                "SELECT generation FROM reviewer_channels WHERE project_key = ?",
                (project,),
            ).fetchone()["generation"]
        )
        bound = _package_at(database, seat, channel_generation)
    finally:
        database.close()
    assert registered == session
    assert Path(launched["prompt"]).parent.name == bound

    before = _snapshot(host)
    code, payload, output = host.run(
        "start-lane", "--project", project, "--lane", "review"
    )
    assert code == 0, output
    assert payload["status"] == "seat_alive"
    assert _snapshot(host) == before
    assert len(host.port.created) == 1


# -- the launched package is the bound package (critique 1, 4) -------------


def _edit_merger_prompt(host: Host, marker: str) -> None:
    """Change the merger role's configuration: its prompt file, so the
    configured snapshot (and its content hash) changes."""

    prompt = host.root / "prompts" / "claude-merger.md"
    prompt.write_text(
        prompt.read_text(encoding="utf-8") + f"\n{marker}\n", encoding="utf-8"
    )


def _configured_hash(host: Host, project: str) -> str:
    database = host.open()
    try:
        snapshot = SeatPackageBinder(
            RolePackageStore(database),
            settings=load_settings(host.root, host.state_dir),
            prompt_resolver=resolve_prompt_file,
        ).preview_snapshot(project, "merger")
    finally:
        database.close()
    assert snapshot is not None
    return snapshot.content_hash


def _channel_package(host: Host, project: str) -> str | None:
    seat = reviewer_seat_cell_id(project)
    database = host.open()
    try:
        generation = int(
            database.execute(
                "SELECT generation FROM reviewer_channels WHERE project_key = ?",
                (project,),
            ).fetchone()["generation"]
        )
        return _package_at(database, seat, generation)
    finally:
        database.close()


def _relaunched_payload(host: Host) -> dict[str, Any]:
    database = host.open()
    try:
        row = database.execute(
            "SELECT payload_json FROM events "
            "WHERE event_type = 'review_seat.relaunched' "
            "ORDER BY sequence DESC LIMIT 1"
        ).fetchone()
    finally:
        database.close()
    return dict(json.loads(str(row["payload_json"])))


@pytest.mark.parametrize("project", [AO, PR2])
def test_the_channel_binds_the_launched_package_when_config_changes_mid_launch(
    host: Host, project: str
) -> None:
    """The configuration changes while the pane is being created. The
    registration still binds the package the pane was LAUNCHED under (by
    its frozen hash), never a fresh re-resolution, and the relaunch event
    records that hash."""

    SHAPES[project](host)
    host.port.on_create = lambda _title: _edit_merger_prompt(host, "mid-launch")

    code, payload, output = host.run(
        "start-lane", "--project", project, "--lane", "review"
    )

    assert code == 0, output
    assert payload["status"] == "relaunched", payload
    launched = _COMMAND.fullmatch(str(host.port.created[0]["command"]))
    assert launched is not None
    launched_hash = Path(launched["prompt"]).parent.name
    assert _configured_hash(host, project) != launched_hash  # config moved on
    assert _channel_package(host, project) == launched_hash
    assert _relaunched_payload(host)["package_hash"] == launched_hash


def _crash_after_launch(
    host: Host, project: str, monkeypatch: pytest.MonkeyPatch
) -> str:
    """Launch, then die before the registration transaction. Returns the
    orphan's launched package hash; the orphan stays running."""

    real_install = lane_module.ReviewSeatRecovery._install

    def _crash(*_args: Any, **_kwargs: Any) -> Any:
        raise RuntimeError("process died before the registration committed")

    monkeypatch.setattr(lane_module.ReviewSeatRecovery, "_install", _crash)
    with pytest.raises(RuntimeError, match="process died"):
        invoke(host.arguments("start-lane", "--project", project, "--lane", "review"))
    monkeypatch.setattr(lane_module.ReviewSeatRecovery, "_install", real_install)
    launched = _COMMAND.fullmatch(str(host.port.created[0]["command"]))
    assert launched is not None
    host.alive.add(launched["session"])
    return Path(launched["prompt"]).parent.name


@pytest.mark.parametrize("project", [AO, PR2])
def test_an_orphan_on_a_superseded_package_is_retired_and_relaunched(
    host: Host, project: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Crash mid-launch, then the configuration changes. The orphan runs
    package A; the configuration now resolves B. It is never registered
    under B: its workspace is closed and a fresh Reviewer is launched on
    B, which is what the channel binds."""

    SHAPES[project](host)
    orphan_hash = _crash_after_launch(host, project, monkeypatch)
    orphan_session = _COMMAND.fullmatch(str(host.port.created[0]["command"]))["session"]
    _edit_merger_prompt(host, "after-crash")
    host.port.next_refs.append(NEXT_PANE)

    code, payload, output = host.run(
        "start-lane", "--project", project, "--lane", "review"
    )

    assert code == 0, output
    assert payload["status"] == "relaunched", payload
    assert payload["session"] != orphan_session
    assert len(host.port.created) == 2
    assert PANE.workspace_uuid in host.port.closed
    fresh = _COMMAND.fullmatch(str(host.port.created[1]["command"]))
    assert fresh is not None and fresh["session"] == payload["session"]
    fresh_hash = Path(fresh["prompt"]).parent.name
    assert fresh_hash != orphan_hash
    assert (
        _channel_package(host, project) == fresh_hash == _configured_hash(host, project)
    )


@pytest.mark.parametrize("project", [AO, PR2])
def test_an_orphan_is_adopted_on_its_stored_package_when_config_breaks(
    host: Host, project: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Crash mid-launch, then the merger configuration stops resolving.
    The orphan's launched package is already stored (the hand bind stored
    the same snapshot), so it is adopted and bound on exactly that
    package -- a broken configuration never strands a live pane."""

    SHAPES[project](host)
    orphan_hash = _crash_after_launch(host, project, monkeypatch)
    orphan_session = _COMMAND.fullmatch(str(host.port.created[0]["command"]))["session"]
    real_preview = SeatPackageBinder.preview_snapshot

    def _broken(self: SeatPackageBinder, project_key: str, role: str) -> Any:
        if role == "merger":
            raise RuntimeError("merger configuration unreadable")
        return real_preview(self, project_key, role)

    monkeypatch.setattr(SeatPackageBinder, "preview_snapshot", _broken)

    code, payload, output = host.run(
        "start-lane", "--project", project, "--lane", "review"
    )

    assert code == 0, output
    assert payload["status"] == "relaunched", payload
    assert payload["session"] == orphan_session
    assert len(host.port.created) == 1
    assert _channel_package(host, project) == orphan_hash


# -- the provider-session receipt follows the registration (critique 3) ----


@pytest.mark.parametrize("project", [AO, PR2])
def test_the_launch_receipt_is_reattributed_to_the_registered_generation(
    host: Host, project: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A trust-confirmed, provider-acknowledged Reviewer launch files its
    receipt under the staged aggregate (it has no worker generation yet)
    and the registration carries it onto the generation it registers --
    never onto the predecessor's."""

    from hermes_orchestrator.provider_sessions import (
        STAGED_TAKEOVER_GENERATION,
        ProviderSessionReceipts,
        staged_takeover_seat_id,
    )

    SHAPES[project](host)
    host.trust = FakeTrustTrigger(verdict=TrustVerdict(confirmed=True))
    monkeypatch.setattr(
        cli_module,
        "_classic_session_acknowledger",
        lambda *_: _classic_acknowledger("11111111-2222-4333-8444-555555555555"),
    )
    seat = reviewer_seat_cell_id(project)
    database = host.open()
    try:
        predecessor, _session, _alias = _active_worker(database, seat)
    finally:
        database.close()

    code, payload, output = host.run(
        "start-lane", "--project", project, "--lane", "review"
    )

    assert code == 0, output
    session = str(payload["session"])
    database = host.open()
    try:
        receipts = ProviderSessionReceipts(database, EventStore(database))
        generation, _active_session, _alias = _active_worker(database, seat)
        registered = receipts.for_seat(seat, generation)
        staged = receipts.for_seat(
            staged_takeover_seat_id(seat, session), STAGED_TAKEOVER_GENERATION
        )
        previous = receipts.for_seat(seat, predecessor)
    finally:
        database.close()
    assert len(staged) == 1
    assert len(registered) == 1
    assert registered[0].content_hash == _channel_package(host, project)
    assert previous == []


# -- restart recovery resumes on the channel-keyed package (critique 2) ----


def _reconcile_after_reboot(host: Host) -> Any:
    """The daemon's startup reconciliation, composed as ``open_runtime``
    composes it for the review lane, after cmux lost every surface."""

    from hermes_orchestrator.cmux_surfaces import CmuxSurfaceReconciler
    from hermes_orchestrator.launch_packages import (
        LaunchPackageError,
        LaunchPackageMaterializer,
    )
    from hermes_orchestrator.reviewer_channel_store import review_package_generation
    from hermes_orchestrator.work_claims import WorkerBindings

    database = host.open()
    events = EventStore(database)
    materializer = LaunchPackageMaterializer(
        RolePackageStore(database), root=host.state_dir / "packages"
    )
    workers = WorkerBindings(database, events=events)

    def _resolve(seat_id: str, generation: int) -> Any:
        try:
            return materializer.for_seat(seat_id, generation)
        except LaunchPackageError as error:
            if error.reason == "seat_unbound":
                return None
            raise

    def _worker_generation(cell_id: str) -> int | None:
        binding = workers.active_for_cell(cell_id)
        return None if binding is None else binding.generation

    settings = load_settings(host.root, host.state_dir)
    host.port.live.clear()
    host.port.next_refs.append(REBOOT_PANE)
    try:
        return asyncio.run(
            CmuxSurfaceReconciler(
                bindings=CmuxSurfaceBindings(database=database, events=events),
                port=host.port,
                project_paths={
                    key: project.lead_cwd for key, project in settings.projects.items()
                },
                lane_project_paths={
                    (key, "review"): project.review_lane_cwd
                    for key, project in settings.projects.items()
                },
                profile_dirs=_ProfileDirs(host.profile_dirs),
                environ={},
                channel_launch=ChannelLauncher(
                    state_dir=host.state_dir,
                    capabilities=ChannelCapabilities(
                        database=database, state_dir=host.state_dir
                    ),
                    sidecar_entry=host.sidecar_entry,
                    node_binary=host.node,
                ),
                worker_alive=lambda _session: False,
                launch_packages=_resolve,
                worker_generations=_worker_generation,
                review_package_generations=(
                    lambda cell_id, session_id: review_package_generation(
                        database, cell_id, session_id
                    )
                ),
            ).reconcile()
        )
    finally:
        database.close()


class _ProfileDirs:
    def __init__(self, dirs: dict[str, Path]) -> None:
        self._dirs = dirs

    def config_dir(self, alias: str) -> Path:
        return self._dirs[alias]


@pytest.mark.parametrize("project", [AO, PR2])
def test_a_rebooted_reviewer_resumes_on_its_channel_package_not_a_stale_one(
    host: Host, project: str
) -> None:
    """Worker and channel generations share ``seat_package_bindings``'
    key space. Here the relaunched seat's WORKER generation is also an
    older CHANNEL generation holding a superseded merger package. After
    a reboot the real reconciler resumes the Reviewer on the package its
    CURRENT channel generation binds -- never that stale one."""

    SHAPES[project](host)
    seat = reviewer_seat_cell_id(project)
    database = host.open()
    try:
        worker, _session, _alias = _active_worker(database, seat)
    finally:
        database.close()
    if project == PR2:
        # The live pr2 drift: the worker generation the relaunch will
        # register is ALSO a key an older merger package is bound under
        # (``seat_package_bindings`` is one key space for both).
        _edit_merger_prompt(host, "superseded")
        database = host.open()
        try:
            store = RolePackageStore(database)
            snapshot = SeatPackageBinder(
                store,
                settings=load_settings(host.root, host.state_dir),
                prompt_resolver=resolve_prompt_file,
            ).preview_snapshot(project, "merger")
            assert snapshot is not None
            store.store(snapshot)
            store.bind(seat, worker + 1, snapshot)
        finally:
            database.close()
        _edit_merger_prompt(host, "current")
    code, payload, output = host.run(
        "start-lane", "--project", project, "--lane", "review"
    )
    assert code == 0, output
    database = host.open()
    try:
        new_worker, _session, _alias = _active_worker(database, seat)
        at_worker = _package_at(database, seat, new_worker)
    finally:
        database.close()
    assert new_worker == worker + 1
    current = _channel_package(host, project)
    assert current is not None
    if project == PR2:
        assert at_worker is not None and at_worker != current  # the stale key
    stale = at_worker if at_worker != current else None

    launched_before = len(host.port.created)
    report = _reconcile_after_reboot(host)

    # A resume was composed and launched (a package refusal records the
    # seat lost with NO launch). The successor itself is then recorded
    # lost only because this composition confirms no channel trust.
    assert report.available and report.completed
    assert len(host.port.created) == launched_before + 1
    assert host.port.resumes
    resumed = str(host.port.created[-1]["command"])
    assert f"/packages/{current}/instructions.md" in resumed
    assert stale is None or stale not in resumed
    assert f"--resume {payload['session']}" in resumed
